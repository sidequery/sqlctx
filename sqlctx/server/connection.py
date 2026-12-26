"""PostgreSQL wire protocol connection handler for semantic layer."""

import json
import logging
import re
import secrets
import threading
from time import monotonic

import riffq

from sqlctx.core.semantic_layer import SemanticLayer
from sqlctx.core.transport_security import controls_are_active, rewrite_transport_sql
from sqlctx.server.common import (
    QueryConcurrencyError,
    ServerLimits,
    _acquire_query_slot,
    _execution_deadline,
    bounded_table,
    current_limits,
    execute_bounded,
    native_server_module,
    remaining_execution_time,
    request_limits,
    result_to_record_batch_reader,
    to_json_compatible,
)
from sqlctx.server.pg_catalog import (
    PG_VERSION,
    SEMANTIC_SCHEMA,
    PgCatalog,
    is_catalog_query,
    postgres_column_names,
    wire_tokens,
)

# Transaction and session statements that clients send but that have nothing to
# do on a read-only, autocommit server. They are acknowledged with their tag.
_SESSION_COMMAND = re.compile(
    r"^\s*(begin|start\s+transaction|commit|end|rollback|abort|savepoint|release|discard|deallocate|reset)\b",
    re.IGNORECASE,
)
_SESSION_COMMAND_TAGS = {
    "begin": "BEGIN",
    "start transaction": "START TRANSACTION",
    "commit": "COMMIT",
    "end": "COMMIT",
    "rollback": "ROLLBACK",
    "abort": "ROLLBACK",
    "savepoint": "SAVEPOINT",
    "release": "RELEASE",
    "discard": "DISCARD ALL",
    "deallocate": "DEALLOCATE",
    "reset": "RESET",
}

# Settings drivers read with SHOW while connecting.
_SHOW_STATEMENT = re.compile(r"^\s*show\s+(.+?)\s*;?\s*$", re.IGNORECASE | re.DOTALL)
_SESSION_SETTINGS = {
    "server_version": PG_VERSION,
    "server_encoding": "UTF8",
    "client_encoding": "UTF8",
    "standard_conforming_strings": "on",
    "integer_datetimes": "on",
    "datestyle": "ISO, MDY",
    "max_identifier_length": "63",
    "search_path": SEMANTIC_SCHEMA,
    "transaction_isolation": "read committed",
    "default_transaction_isolation": "read committed",
}
_SESSION_SETTING_ALIASES = {"transaction isolation level": "transaction_isolation"}

# Safe read-only SHOW introspection targets allowed when security controls are inactive.
_ALLOWED_SHOW_TARGETS = frozenset(
    {
        "tables",
        "all tables",
        "databases",
        "schemas",
        "columns",
        *_SESSION_SETTINGS.keys(),
        *_SESSION_SETTING_ALIASES.keys(),
    }
)

# SQLSTATE codes by exception class name, so clients can tell failures apart.
_SQLSTATE_BY_EXCEPTION = {
    "SecurityError": "42501",
    "ReadOnlyError": "25006",
    "ParameterError": "08P01",
    "UnsupportedStatementError": "42601",
    "ParseError": "42601",
    "TokenError": "42601",
    "ParserException": "42601",
    "CatalogException": "42P01",
    "BinderException": "42703",
    "QueryConcurrencyError": "53300",
}


class ReadOnlyError(ValueError):
    """The statement would change data or database state."""


class UnsupportedStatementError(ValueError):
    """The text is not a statement this server recognizes."""


class ParameterError(ValueError):
    """A statement placeholder has no usable bound value."""


def error_response(exc: BaseException) -> tuple[str, str, str]:
    """Describe an exception as a PostgreSQL ``(severity, sqlstate, message)`` error."""
    sqlstate = "XX000"
    for cls in type(exc).__mro__:
        if cls.__name__ in _SQLSTATE_BY_EXCEPTION:
            sqlstate = _SQLSTATE_BY_EXCEPTION[cls.__name__]
            break
    else:
        if isinstance(exc, (ValueError, KeyError)) and "not found" in str(exc):
            sqlstate = "42703"
    return ("ERROR", sqlstate, str(exc) or type(exc).__name__)


def _parameter_literal(value, dialect: str, native=None) -> str:
    """Render one bound parameter as a SQL literal in the executing dialect."""
    import math
    from datetime import date, datetime
    from decimal import Decimal

    def render(text: str, target: str | None = None) -> str:
        if native is not None:
            return native.wire_cast(text, target, dialect) if target else native.catalog_literal(text, dialect)
        from sqlglot import exp

        literal = exp.Literal.string(text)
        return (exp.cast(literal, target) if target else literal).sql(dialect=dialect)

    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        # Parenthesized so "x-$1" cannot turn into a "--" comment.
        return f"({value})" if value < 0 else str(value)
    if isinstance(value, Decimal):
        if value.is_finite():
            return f"({value})" if value < 0 else str(value)
        text = "NaN" if value.is_nan() else str(value)
        return render(text, "double")
    if isinstance(value, float):
        if math.isfinite(value):
            return f"({value})" if value < 0 else str(value)
        return render(str(value), "double")
    if isinstance(value, datetime):
        target = "timestamptz" if value.tzinfo is not None else "timestamp"
        return render(value.isoformat(sep=" "), target)
    if isinstance(value, date):
        return render(value.isoformat(), "date")
    if isinstance(value, str):
        if "\x00" in value:
            # Text never contains NUL: riffq handed over the raw bytes of a binary-format
            # value (date, numeric, uuid, ...) whose type it does not decode.
            raise ParameterError("A parameter was sent in a binary format this server cannot decode; send it as text")
        return render(value)
    raise ParameterError(f"Unsupported parameter type: {type(value).__name__}")


def _tokenizer_dialect_for_parameters(dialect: str, native=None) -> str:
    """Return a tokenizer dialect matching ``dialect``'s string escaping without breaking ``$n``."""
    target = (dialect or "postgres").lower()
    # SQLGlot's ClickHouse tokenizer treats bare `$` as a dollar-quote delimiter and
    # errors on `$1`; MySQL shares ClickHouse's backslash-escaped single-quoted strings
    # while tokenizing `$1` cleanly as a VAR token.
    if native is None and target == "clickhouse":
        return "mysql"
    return target


def inline_parameters(sql: str, query_args, *, dialect: str, describe: bool = False, native=None) -> str:
    """Replace ``$n`` placeholders with the values a client bound to them.

    Extended-protocol clients (JDBC, psycopg, most BI drivers) send the statement
    and its parameters separately. Values are inlined as escaped literals so the
    semantic rewriter and security checks see one ordinary statement. While a
    statement is only being described no values exist yet; NULL stands in.
    """
    if "$" not in sql:
        return sql
    tok_dialect = _tokenizer_dialect_for_parameters(dialect, native=native)
    try:
        tokens = wire_tokens(sql, tok_dialect, native, strict=True)
    except ValueError as exc:
        raise ParameterError(f"Failed to tokenize SQL for parameter binding: {exc}") from exc
    values = list(query_args or [])
    pieces: list[str] = []
    position = 0
    for i, (kind, text, start, end) in enumerate(tokens):
        number: str | None = None
        placeholder_end = end
        if kind == "parameter":
            if native is not None:
                number = text
            elif i + 1 < len(tokens):
                following, next_text, offset, stop = tokens[i + 1]
                if following == "number" and offset == end:
                    number = next_text
                    placeholder_end = stop
        elif native is None and kind == "var" and text.startswith("$") and len(text) > 1 and text[1:].isdigit():
            # Dialects such as MySQL, BigQuery, T-SQL, Trino, and SQLite tokenize $1 as a single VAR.
            number = text[1:]

        if not number or not number.isdigit():
            continue
        index = int(number)
        if 1 <= index <= len(values):
            literal = _parameter_literal(values[index - 1], dialect, native)
        elif describe:
            literal = "NULL"
        else:
            raise ParameterError(f"No value was bound for parameter ${index}")
        pieces.append(sql[position:start])
        pieces.append(literal)
        position = placeholder_end
    pieces.append(sql[position:])
    return "".join(pieces)


def _command_expression_text(statement) -> str:
    expr = getattr(statement, "expression", None)
    if expr is None:
        return ""
    if isinstance(expr, str):
        return expr
    return getattr(expr, "name", "") or str(expr)


def _is_safe_show_target(statement) -> bool:
    raw_target = _command_expression_text(statement)
    normalized = " ".join(raw_target.strip().rstrip(";").lower().split())
    return normalized in _ALLOWED_SHOW_TARGETS


def _is_read_statement(statement, dialect: str | None = None) -> bool:
    from sqlglot import exp

    if isinstance(statement, exp.Command):
        keyword = statement.name.upper()
        if keyword == "SHOW":
            return _is_safe_show_target(statement)
        if keyword == "EXPLAIN":
            import sqlglot
            from sqlglot.errors import SqlglotError

            explained = re.sub(r"^\s*analyze\b", "", _command_expression_text(statement), flags=re.IGNORECASE)
            try:
                inner = [parsed for parsed in sqlglot.parse(explained, dialect=dialect) if parsed is not None]
            except SqlglotError:
                return False
            return len(inner) == 1 and isinstance(inner[0], exp.Query) and _is_read_statement(inner[0], dialect=dialect)
        return False
    if isinstance(statement, exp.Show):
        # Allow structured read-only SHOW forms (SHOW TABLES, SHOW ALL TABLES, session settings, etc.)
        # while still checking there are no embedded DML/DDL/Command nodes.
        show_kind = " ".join((statement.name or "").strip().lower().split())
        if show_kind and show_kind not in _ALLOWED_SHOW_TARGETS and show_kind != "terse tables":
            return False
        return not any(isinstance(node, (exp.DML, exp.DDL, exp.Into, exp.Command)) for node in statement.walk())
    if not isinstance(statement, (exp.Query, exp.Values, exp.Describe, exp.Summarize)):
        return False
    return not any(isinstance(node, (exp.DML, exp.DDL, exp.Into, exp.Command)) for node in statement.walk())


def _is_select_query(sql: str, dialect: str) -> bool:
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import SqlglotError

    try:
        statements = [stmt for stmt in sqlglot.parse(sql, dialect=dialect) if stmt is not None]
    except SqlglotError:
        return False
    return len(statements) == 1 and isinstance(statements[0], (exp.Select, exp.SetOperation, exp.Subquery, exp.Values))


def _native_statement(sql: str, dialect: str, native, *, secured: bool) -> dict:
    """Classify one statement before it can reach either database."""
    from sqlctx.core.semantic_layer import SecurityError

    try:
        statement = json.loads(native.inspect_wire_sql(sql, dialect))
    except ValueError as exc:
        if secured:
            raise SecurityError(
                "PostgreSQL requires a single supported SELECT while security controls are active."
            ) from exc
        raise UnsupportedStatementError(str(exc)) from exc
    if not statement["read"]:
        if secured:
            raise SecurityError("PostgreSQL refused a non-read query while security controls are active.")
        keyword = sql.split(None, 1)[0].upper()
        raise ReadOnlyError(
            f"cannot execute {keyword}: the sqlctx PostgreSQL server is read-only and only runs SELECT queries"
        )
    return statement


def require_read_only(sql: str, dialect: str, *, native=None) -> None:
    """Reject statements that could change the database behind the semantic layer.

    The server exposes a semantic layer for querying. Like the HTTP API it does
    not run DDL, DML, or administrative statements against the user's database.
    """
    if native is not None:
        _native_statement(sql, dialect, native, secured=False)
        return

    import sqlglot
    from sqlglot import exp

    statements = [statement for statement in sqlglot.parse(sql, dialect=dialect) if statement is not None]
    for statement in statements:
        if _is_read_statement(statement, dialect=dialect):
            continue
        words = statement.sql(dialect=dialect).split(None, 1)
        keyword = words[0].upper() if words else "statement"
        if isinstance(statement, (exp.Condition, exp.Alias)):
            # sqlglot found an expression rather than a statement: a typo or a command it does not know.
            raise UnsupportedStatementError(
                f'syntax error or unsupported statement at "{keyword}": '
                "the sqlctx PostgreSQL server only runs SELECT queries"
            )
        raise ReadOnlyError(
            f"cannot execute {keyword}: the sqlctx PostgreSQL server is read-only and only runs SELECT queries"
        )


def split_statements(sql: str, dialect: str, *, native=None) -> list[str]:
    """Split one message into the statements it carries.

    riffq splits a simple-protocol batch and calls the handler once per
    statement, so a batch only arrives here through the extended protocol,
    where the handler can return a single result. The text is tokenized as
    PostgreSQL (what the client wrote) and in the backend dialect (what will
    run it); the reading that finds more statements wins, so a separator is
    never missed. Semicolons in strings and comments do not separate.
    """
    if ";" not in sql:
        return [sql]
    best: list[str] = []
    tokenized_any = False
    last_error: ValueError | None = None
    target_reading = _tokenizer_dialect_for_parameters(dialect, native=native)
    for reading in dict.fromkeys(("postgres", target_reading)):
        try:
            tokens = wire_tokens(sql, reading, native, strict=True)
        except ValueError as exc:
            last_error = exc
            continue
        tokenized_any = True
        statements: list[str] = []
        start = 0
        has_content = False
        for kind, _, offset, stop in tokens:
            if kind != "semicolon":
                has_content = True
                continue
            if has_content:
                statements.append(sql[start:offset])
            start = stop
            has_content = False
        if has_content:
            statements.append(sql[start:])
        if len(statements) > len(best):
            best = statements
    if not tokenized_any and last_error is not None:
        raise UnsupportedStatementError(f"Failed to tokenize SQL statement: {last_error}") from last_error
    # Nothing but separators stays one message.
    return best or [sql]


def _is_session_statement(statement: str) -> bool:
    """Whether a statement is acknowledged without running anything."""
    return statement.lstrip().lower().startswith("set ") or _SESSION_COMMAND.match(statement) is not None


def _execute_non_select_bounded(layer: SemanticLayer, sql: str):
    """Execute a read-only non-SELECT statement (SHOW/EXPLAIN/DESCRIBE) under ServerLimits."""
    import duckdb

    limits = current_limits()
    if not _acquire_query_slot(limits):
        raise QueryConcurrencyError("Server query concurrency limit reached")
    deadline = monotonic() + limits.timeout_seconds
    token = _execution_deadline.set(deadline)
    cursor = None
    watchdog = None
    finished = threading.Event()
    try:
        cursor = layer.adapter.cursor()

        def interrupt():
            if finished.wait(max(0.0, deadline - monotonic())):
                return
            while not finished.is_set():
                try:
                    cursor.interrupt()
                except (duckdb.Error, RuntimeError, OSError):
                    pass
                finished.wait(0.01)

        if callable(getattr(cursor, "interrupt", None)):
            watchdog = threading.Thread(target=interrupt, name="sqlctx-pg-watchdog", daemon=True)
            watchdog.start()

        remaining_execution_time()
        result = cursor.execute(sql)
        remaining_execution_time()
        reader = result_to_record_batch_reader(result, layer.adapter)
        return bounded_table(reader)
    finally:
        try:
            if watchdog is not None:
                finished.set()
                watchdog.join(timeout=1.0)
        finally:
            try:
                if cursor is not None:
                    cursor.close()
            finally:
                _execution_deadline.reset(token)
                limits.slots.release()


def wire_safe_table(table):
    """Convert columns riffq cannot encode into text.

    riffq sends NULL for Arrow types it has no PostgreSQL encoding for (time,
    interval, enum/dictionary, struct, map, UUID). Text keeps the value visible.
    """
    import json

    import pyarrow as pa
    import pyarrow.types as pat

    def encodable(data_type) -> bool:
        if isinstance(data_type, pa.ExtensionType):
            return False
        if pat.is_list(data_type) or pat.is_large_list(data_type) or pat.is_fixed_size_list(data_type):
            return encodable(data_type.value_type)
        return (
            pat.is_null(data_type)
            or pat.is_boolean(data_type)
            or pat.is_integer(data_type)
            or pat.is_float32(data_type)
            or pat.is_float64(data_type)
            or pat.is_decimal(data_type)
            or pat.is_string(data_type)
            or pat.is_large_string(data_type)
            or pat.is_binary(data_type)
            or pat.is_large_binary(data_type)
            or pat.is_fixed_size_binary(data_type)
            or pat.is_date(data_type)
            or pat.is_timestamp(data_type)
        )

    def as_text(value):
        if value is None:
            return None
        # Exact types only: named tuples such as Arrow intervals read better as str().
        if type(value) in (dict, list, tuple):
            return json.dumps(to_json_compatible(value), default=str)
        return str(value)

    for index, field in enumerate(table.schema):
        if encodable(field.type):
            continue
        column = table.column(index)
        if pat.is_dictionary(field.type) and encodable(field.type.value_type):
            converted = column.cast(field.type.value_type)
        else:
            converted = pa.array([as_text(value) for value in column.to_pylist()], type=pa.string())
        table = table.set_column(index, pa.field(field.name, converted.type, field.nullable), converted)
    return table


class SemanticLayerConnection(riffq.BaseConnection):
    """Connection handler that translates PostgreSQL queries to semantic layer queries."""

    def __init__(
        self,
        connection_id,
        executor,
        layer: SemanticLayer,
        username: str | None = None,
        password: str | None = None,
        user_attrs_map: dict[str, dict] | None = None,
        server_limits: ServerLimits | None = None,
    ):
        super().__init__(connection_id, executor)
        self.layer = layer
        self.username = username
        self.password = password
        # Maps the Postgres startup ``user`` to a security ``user_attributes``
        # dict (loaded from --user-attrs-file at startup). riffq does not cleanly
        # expose the full per-session startup parameters to the query handler, so
        # we key security attributes off the authenticated username only. The
        # connecting username is captured in handle_auth once auth succeeds.
        self.user_attrs_map = user_attrs_map or {}
        self.session_user: str | None = None
        # start_server replaces this with one catalog shared by all connections.
        self.catalog: PgCatalog | None = None
        self.server_limits: ServerLimits | None = server_limits

    def _user_attributes(self) -> dict | None:
        """Resolve security user attributes for the current session.

        Looks up the connecting Postgres username in the startup-loaded
        user-attrs map. Returns None when no mapping is configured for the user
        (the semantic layer then denies any query touching a secured model).
        """
        user_attrs_map = getattr(self, "user_attrs_map", None)
        session_user = getattr(self, "session_user", None)
        if not user_attrs_map or session_user is None:
            return None
        return user_attrs_map.get(session_user)

    def handle_auth(self, user, pwd, host, database=None, callback=callable):
        """Handle authentication using constant-time comparison and deferred session capture."""
        if self.username is None and self.password is None:
            # No auth required
            self.session_user = user
            callback(True)
        elif self.username is not None and self.password is not None:
            authenticated = (
                isinstance(user, str)
                and isinstance(pwd, str)
                and secrets.compare_digest(user, self.username)
                and secrets.compare_digest(pwd, self.password)
            )
            self.session_user = user if authenticated else None
            callback(authenticated)
        else:
            # Partial auth config must fail closed.
            self.session_user = None
            callback(False)

    def handle_connect(self, ip, port, callback=callable, **kwargs):
        """Handle connection.

        riffq adds keyword arguments here across releases (``server_name``,
        ``metadata``); accept and ignore the ones this server does not use.
        """
        callback(True)

    def handle_disconnect(self, ip, port, callback=callable, **kwargs):
        """Handle disconnection."""
        callback(True)

    def _send_table(self, table, callback):
        """Send a fully fetched result, so late execution errors reach the client."""
        import pyarrow as pa

        table = wire_safe_table(table)
        self.send_reader(pa.RecordBatchReader.from_batches(table.schema, table.to_batches()), callback)

    def _send_result(self, result, callback):
        reader = result_to_record_batch_reader(result, self.layer.adapter)
        self._send_table(bounded_table(reader), callback)

    def _handle_query(self, sql, callback, **kwargs):
        """Handle a SQL query."""
        limits_token = request_limits.set(self.server_limits) if getattr(self, "server_limits", None) is not None else None
        try:
            query_args = kwargs.get("query_args")
            describe = bool(kwargs.get("do_describe"))
            sql_lower = sql.lower().strip()

            user_attributes = self._user_attributes()

            # The shortcuts below match a statement by its first keyword, so they
            # apply only when the message is that one statement. Acknowledging
            # "BEGIN; SELECT 1" as BEGIN would silently drop the query.
            native = native_server_module(self.layer)
            statements = split_statements(sql, self.layer.dialect, native=native)
            batch = len(statements) > 1

            # Session configuration is acknowledged without touching the database.
            if sql_lower.startswith("set ") and not batch:
                import pyarrow as pa

                self._send_table(pa.table({"ok": pa.array([], type=pa.int32())}), callback)
                return

            session_command = None if batch else _SESSION_COMMAND.match(sql)
            if session_command:
                keyword = " ".join(session_command.group(1).lower().split())
                callback(_SESSION_COMMAND_TAGS[keyword], is_tag=True)
                return

            show_statement = None if batch else _SHOW_STATEMENT.match(sql)
            if show_statement:
                setting = " ".join(show_statement.group(1).lower().split())
                setting = _SESSION_SETTING_ALIASES.get(setting, setting)
                if setting in _SESSION_SETTINGS:
                    import pyarrow as pa

                    self._send_table(pa.table({setting: [_SESSION_SETTINGS[setting]]}), callback)
                    return

            # Only parsed single statements qualify for compatibility responses.
            if batch and controls_are_active(self.layer):
                from sqlctx.core.semantic_layer import SecurityError

                raise SecurityError("PostgreSQL requires a single statement while security controls are active.")
            if not batch and self._try_handle_system_query(
                sql, sql_lower, callback, None, query_args=query_args, describe=describe
            ):
                return

            original_sql = sql
            sql = inline_parameters(sql, query_args, dialect=self.layer.dialect, describe=describe, native=native)

            # Active controls already restrict the transport to one SELECT.
            if not controls_are_active(self.layer):
                if batch:
                    # Each statement of a batch is held to the rule it would meet
                    # on its own, so a batch hiding a write is reported as a write.
                    for statement in statements:
                        if not _is_session_statement(statement):
                            require_read_only(statement, self.layer.dialect, native=native)
                elif native is None or sql != original_sql:
                    # The native catalog inspection already checked the original statement.
                    require_read_only(sql, self.layer.dialect, native=native)

            # One handler call returns one result, so a batch cannot be answered
            # in full; nothing of it runs. PostgreSQL likewise refuses several
            # commands in one prepared statement.
            if batch:
                raise UnsupportedStatementError(
                    "cannot run multiple statements in one extended-protocol message; send each statement separately"
                )

            rendered_sql = rewrite_transport_sql(
                self.layer,
                sql,
                strict=False,
                user_attributes=user_attributes,
                transport="PostgreSQL",
            )

            # Execute under ServerLimits on an isolated cursor that is always closed.
            if _is_select_query(rendered_sql, self.layer.dialect):
                table = execute_bounded(self.layer, rendered_sql, arrow=True)
            else:
                table = _execute_non_select_bounded(self.layer, rendered_sql)

            # Convert to Arrow and send
            self._send_table(table, callback)

        except Exception:
            logging.exception("Error executing query")
            # Raise so _run_query reports a PG ErrorResponse to the client.
            # Returning errors as data rows confuses BI tools that expect PG protocol errors.
            raise
        finally:
            if limits_token is not None:
                request_limits.reset(limits_token)

    def _enforce_pg_access(self, rendered_sql: str, user_attributes: dict | None) -> None:
        """Validate SQL using the same parsed policy boundary as execution."""
        rewrite_transport_sql(
            self.layer,
            rendered_sql,
            strict=False,
            user_attributes=user_attributes,
            transport="PostgreSQL",
        )

    def _visible_model_names(self) -> list[str]:
        """Expose semantic names only when the session passes their access gate."""
        from sqlctx.core.security import evaluate_access
        from sqlctx.core.semantic_layer import SecurityError

        attrs = self._user_attributes()
        visible: list[str] = []
        for name, model in self.layer.graph.models.items():
            if model.security is None:
                visible.append(name)
                continue
            if attrs is None:
                continue
            try:
                if evaluate_access(model.security.access, attrs):
                    visible.append(name)
            except SecurityError:
                continue
        return visible

    def _catalog(self) -> PgCatalog:
        catalog = getattr(self, "catalog", None)
        if catalog is None:
            catalog = self.catalog = PgCatalog(self.layer)
        return catalog

    def _try_handle_system_query(
        self, sql: str, sql_lower: str, callback, cursor, query_args=None, describe: bool = False
    ) -> bool:
        """Answer PostgreSQL catalog queries from the session's catalog. Returns True if handled."""

        # Dispatch on parsed references, never on strings or comments in caller SQL.
        native = native_server_module(self.layer)
        if native is not None:
            statement = _native_statement(sql, self.layer.dialect, native, secured=controls_are_active(self.layer))
        else:
            import sqlglot
            from sqlglot import exp

            statements = [statement for statement in sqlglot.parse(sql, dialect=self.layer.dialect) if statement]
            if len(statements) != 1:
                if controls_are_active(self.layer):
                    from sqlctx.core.semantic_layer import SecurityError

                    raise SecurityError("PostgreSQL requires a single statement while security controls are active.")
                return False
            statement = statements[0]
            if not isinstance(statement, (exp.Select, exp.SetOperation)):
                return False
        semantic_names = {name.lower() for name in self.layer.graph.models}
        if not is_catalog_query(statement, semantic_names):
            return False

        # The catalog holds only what this session may discover: its accessible
        # semantic models, plus physical tables when no control is active.
        table = self._catalog().query(
            inline_parameters(sql, query_args, dialect="duckdb", describe=describe, native=native),
            self._visible_model_names(),
            include_sources=not controls_are_active(self.layer),
        )
        self._send_table(postgres_column_names(statement, table), callback)
        return True

    def _run_query(self, sql, callback, **kwargs):
        """Run a query on a worker thread and report failures as PostgreSQL errors.

        An exception raised on the executor thread never reaches riffq, which
        would then answer with an empty result. The callback carries the error.
        """
        try:
            self._handle_query(sql, callback, **kwargs)
        except Exception as exc:
            callback(error_response(exc), is_error=True)

    def handle_query(self, sql, callback=callable, **kwargs):
        """Handle query in executor thread pool."""
        self.executor.submit(self._run_query, sql, callback, **kwargs)
