"""Explicit SQLLogicTest batch execution for the Yardstick compatibility suite.

The public query API remains single-statement. This runner owns the setup catalog,
transaction, and temporary measure metadata needed to replay native test records.
Query expansion itself always uses sqlctx's production rewriter.
"""

from __future__ import annotations

import warnings
from copy import copy
from dataclasses import dataclass

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope
from sqlglot.tokens import TokenType

from sqlctx import SemanticLayer
from sqlctx.adapters.yardstick import YardstickAdapter
from sqlctx.core.registry import reset_current_layer, set_current_layer
from sqlctx.sql.query_rewriter import QueryRewriter, YardstickBindingError, YardstickWarning

_VIEW_COMMENT_PREFIX = "sqlctx-yardstick: "


@dataclass
class ReplayStatement:
    sql: str
    parsed: exp.Expression | None
    has_aggregate: bool


def _drop_target(drop: exp.Drop) -> exp.Table:
    # sqlglot >= 30.23 parses DROP targets into `tables`; earlier versions use `this`.
    return drop.this or drop.args["tables"][0]


def split_replay_sql(sql: str, dialect: str) -> list[str]:
    """Split SQLLogicTest batches without splitting comments or quoted literals."""
    tokens = sqlglot.tokenize(sql, read=dialect)
    ends = [token.end + 1 for token in tokens if token.token_type == TokenType.SEMICOLON]
    if not ends or ends[-1] < len(sql):
        ends.append(len(sql))
    statements = []
    start = 0
    for end in ends:
        text = sql[start:end].strip()
        start = end
        statement_tokens = sqlglot.tokenize(text, read=dialect)
        if not statement_tokens:
            continue
        if statement_tokens[0].text.upper() == "SEMANTIC":
            text = text[statement_tokens[0].end + 1 :].strip()
        statements.append(text)
    return statements


class YardstickReplayRuntime:
    def __init__(self, layer: SemanticLayer, adapter: YardstickAdapter):
        self.layer = layer
        self.adapter = adapter
        self.sessions = {}
        self.in_transaction = False
        self.store = None
        self.initial_models = layer.graph.models.copy()
        self.definitions = {}
        self.warnings_as_errors = False
        self.prepared = {}

    def session(self, header: str):
        """SQLLogicTest's connection name follows the status or column types."""
        names = [word for word in header.split()[2:] if word not in {"rowsort", "nosort", "valuesort"}]
        if not names:
            return self
        name = names[0]
        if name not in self.sessions:
            adapter = copy(self.layer.adapter)
            adapter.conn = self.layer.adapter.raw_connection.cursor()
            layer = SemanticLayer(connection=adapter, engine=self.layer.engine, auto_register=False)
            self.sessions[name] = YardstickReplayRuntime(layer, self.adapter)
        return self.sessions[name]

    def close_sessions(self):
        for session in self.sessions.values():
            session.layer.adapter.close()
        self.sessions.clear()

    def _store_exists(self):
        return (
            self.store
            and self.layer.adapter.raw_connection.execute(
                "select count(*) from duckdb_tables() where database_name=? and schema_name=? and table_name=?",
                [self.store.catalog, self.store.db, self.store.name],
            ).fetchone()[0]
        )

    def _stored_views(self):
        if not self._store_exists():
            return {}
        rows = self._execute(
            f"select db, namespace, view_name, definition_sql from {self.store.sql()} where view_name <> ''"
        )
        return {(db, schema, name.lower()): (name, definition) for db, schema, name, definition in rows}

    def _catalog(self):
        # Keep the declaration on its physical view so DuckDB owns visibility,
        # rollback, rename and concurrent snapshots. Stores use real rows instead.
        views = self._execute(
            "select database_name, schema_name, view_name, comment from duckdb_views() where not internal"
        )
        native = {}
        for db, schema, name, comment in views:
            definition = (
                comment.removeprefix(_VIEW_COMMENT_PREFIX)
                if comment and comment.startswith(_VIEW_COMMENT_PREFIX)
                else None
            )
            native[db, schema, name.lower()] = name, definition
        return native | self._stored_views()

    def _search_path(self):
        database, schemas = self._execute("select current_database(), current_schemas(false)")[0]
        return [("temp", "main"), *((database, schema) for schema in schemas), (database, "main")]

    def _view_key(self, table, temporary=False):
        database, schema = self._execute("select current_database(), current_schema()")[0]
        if temporary:
            return "temp", "main", table.name.lower()
        if (
            table.db
            and not table.catalog
            and self.layer.adapter.raw_connection.execute(
                "select count(*) from duckdb_databases() where database_name=?", [table.db]
            ).fetchone()[0]
        ):
            return table.db, "main", table.name.lower()
        return table.catalog or database, table.db or schema, table.name.lower()

    def _install_models(self, parsed: exp.Expression | None = None):
        catalog = self._catalog()
        visible = {}
        for db, schema in reversed(self._search_path()):
            for (view_db, view_schema, key), entry in catalog.items():
                if (db, schema) == (view_db, view_schema):
                    visible[key] = entry
        if parsed is not None:
            for table in parsed.find_all(exp.Table):
                if table.db:
                    visible[table.name.lower()] = catalog.get(self._view_key(table))
        models = self.initial_models.copy()
        self.plain_views = {}
        for entry in visible.values():
            if entry is None:
                continue
            name, definition = entry
            if not definition:
                continue
            model = self._definition_model(definition)
            if model:
                models[name] = model if name == model.name else model.model_copy(update={"name": name})
            else:
                self.plain_views[name] = self.adapter._parse_statements(definition)[0].expression
        self.layer.graph.models = models
        self.layer.graph._mark_dirty()

    def _definition_model(self, definition):
        if definition not in self.definitions:
            parsed = self.adapter._parse_statements(definition)[0]
            token = set_current_layer(None)
            try:
                self.definitions[definition] = self.adapter._model_from_create_view(parsed, parsed.expression)
            finally:
                reset_current_layer(token)
        return self.definitions[definition]

    def _write_store(self, key, definition):
        table = self.store.sql()
        conn = self.layer.adapter.raw_connection
        if not self._store_exists():
            temp = "temporary" if self.store.catalog == "temp" else ""
            self._execute(
                f"create {temp} table {table} (db varchar, namespace varchar, view_name varchar, definition_sql varchar)"
            )
            self._execute(f"insert into {table} values ('', '', '', uuid()::varchar)")
        # Competing writers (including stale snapshots) must contend for the
        # same row before either can insert an otherwise absent definition.
        self._execute(f"update {table} set definition_sql = uuid()::varchar where view_name = ''")
        conn.execute(f"delete from {table} where db=? and namespace=? and lower(view_name)=?", key)
        if definition is not None:
            conn.execute(f"insert into {table} values (?, ?, ?, ?)", [*key, definition])

    def _resolve_sources(self, statement):
        # The adapter preserves token offsets when parsing AS MEASURE. Insert
        # the resolved namespace at each unqualified physical table's offset
        # so another session can import the same declaration from DuckDB.
        prefixes = {}
        search_path = self._search_path()
        for scope in traverse_scope(statement.parsed.expression):
            for source in scope.sources.values():
                if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier) and not source.db:
                    locations = self.layer.adapter.raw_connection.execute(
                        "select table_catalog, table_schema from information_schema.tables where lower(table_name)=lower(?)",
                        [source.name],
                    ).fetchall()
                    for db, schema in search_path:
                        if (db, schema) in locations:
                            prefixes[source.this.meta["start"]] = (
                                f"{exp.to_identifier(db).sql()}.{exp.to_identifier(schema).sql()}."
                            )
                            break
        sql = statement.sql
        for offset, prefix in sorted(prefixes.items(), reverse=True):
            sql = sql[:offset] + prefix + sql[offset:]
        return sql

    def _create_view(self, statement, pending_temporary, explain=""):
        parsed = statement.parsed
        if not isinstance(parsed.expression, exp.Select):
            return False
        temporary = bool(parsed.find(exp.TemporaryProperty))
        key = self._view_key(parsed.this, temporary)
        stored = self.store and not temporary
        exists = key in (self._stored_views() if stored else self._catalog())
        if exists and parsed.args.get("exists"):
            return True
        measure = any(item.args.get("yardstick_measure") for item in parsed.expression.expressions)
        if not measure and not (stored and exists and parsed.args.get("replace")):
            return False
        definition = self._resolve_sources(statement)
        model = self._definition_model(definition)
        validation = parsed.expression.copy()
        if measure and not validation.args.get("group"):
            # DISTINCT, QUALIFY and window expressions operate on the declared
            # rows. Forcing GROUP BY ALL here changes their binding, so check
            # row projections and aggregate formulas independently.
            row_items = [item for item in validation.expressions if not item.args.get("yardstick_measure")]
            if row_items and (validation.args.get("distinct") or validation.find(exp.Window)):
                formulas = validation.copy()
                formulas.set(
                    "expressions", [item for item in formulas.expressions if item.args.get("yardstick_measure")]
                )
                for clause in ("distinct", "order", "qualify", "limit", "offset"):
                    formulas.set(clause, None)
                self._execute("EXPLAIN " + formulas.sql(dialect=self.adapter.dialect))
                validation.set("expressions", row_items)
            elif not validation.find(exp.Window):
                validation.set("group", exp.Group(all=True))
        self._execute("EXPLAIN " + validation.sql(dialect=self.adapter.dialect))
        if stored:
            if exists and not parsed.args.get("replace"):
                raise duckdb.CatalogException(f"View {parsed.this.name} already exists")
            if explain != "EXPLAIN ":
                self._write_store(key, definition)
        else:
            create = parsed.copy()
            source = model.sql or (f"SELECT * FROM {model.table}" if model.table != model.name else "SELECT 1")
            create.set("expression", sqlglot.parse_one(source, read=self.adapter.dialect))
            self._execute(explain + create.sql(dialect=self.adapter.dialect))
            if explain == "EXPLAIN ":
                return True
            view_name = parsed.this.sql(dialect=self.adapter.dialect)
            comment = exp.Literal.string(_VIEW_COMMENT_PREFIX + definition)
            self._execute(f"COMMENT ON VIEW {view_name} IS {comment.sql(dialect=self.adapter.dialect)}")
        if temporary:
            pending_temporary.add(key[2])
        return True

    def _statements(self, sql: str) -> list[ReplayStatement]:
        statements = []
        for text in split_replay_sql(sql, self.adapter.dialect):
            statement_tokens = sqlglot.tokenize(text, read=self.adapter.dialect)
            has_aggregate = any(
                token.text.upper() == "AGGREGATE" and following.token_type == TokenType.L_PAREN
                for token, following in zip(statement_tokens, statement_tokens[1:])
            )
            first = statement_tokens[0].token_type
            declares_inline = first in (TokenType.SELECT, TokenType.WITH) and any(
                alias.token_type == TokenType.ALIAS and keyword.text.upper() == "MEASURE"
                for alias, keyword in zip(statement_tokens, statement_tokens[1:])
            )
            pivots = has_aggregate and any(token.token_type == TokenType.PIVOT for token in statement_tokens)
            if declares_inline or pivots:
                # Only the rewriter knows these forms, so give it the original text.
                statements.append(ReplayStatement(text, None, True))
                continue
            try:
                parsed = self.adapter._parse_statements(text)[0]
            except SqlglotError as exc:
                has_modifier = any(
                    token.text.upper() == "AT" and following.token_type == TokenType.L_PAREN
                    for token, following in zip(statement_tokens, statement_tokens[1:])
                )
                if not has_aggregate and not has_modifier:
                    raise duckdb.ParserException(f"Parser Error: {exc}") from exc
                transformed, _calls = QueryRewriter(
                    self.layer.graph, dialect=self.adapter.dialect
                )._replace_yardstick_aggregate_calls(text)
                try:
                    parsed = sqlglot.parse_one(transformed, read=self.adapter.dialect)
                except SqlglotError as exc:
                    # A DuckDB macro can overload a built-in with a different
                    # arity. Let the selected rewriter parse the original query.
                    if not has_aggregate or statement_tokens[0].token_type != TokenType.SELECT:
                        raise duckdb.ParserException(f"Parser Error: {exc}") from exc
                    parsed = None
            if has_aggregate and isinstance(parsed, exp.Command):
                transformed, _calls = QueryRewriter(
                    self.layer.graph, dialect=self.adapter.dialect
                )._replace_yardstick_aggregate_calls(text)
                parsed = sqlglot.parse_one(transformed, read=self.adapter.dialect)
            statements.append(ReplayStatement(text, parsed, has_aggregate))
        return statements

    def _rewrite(self, statement: ReplayStatement) -> tuple[str, list[warnings.WarningMessage]]:
        self._install_models(statement.parsed)
        self.layer._validate_yardstick_join(statement.sql)
        if self.plain_views and isinstance(statement.parsed, exp.Query):
            parsed = statement.parsed.copy()
            for scope in traverse_scope(parsed):
                for source in scope.sources.values():
                    if isinstance(source, exp.Table) and source.name in self.plain_views:
                        source.replace(self.plain_views[source.name].copy().subquery(source.alias_or_name))
            statement = ReplayStatement(parsed.sql(dialect=self.adapter.dialect), parsed, statement.has_aggregate)
        if statement.has_aggregate and statement.parsed is not None:
            for scope in traverse_scope(statement.parsed):
                for source in scope.sources.values():
                    if isinstance(source, exp.Table) and source.name.lower() not in {
                        name.lower() for name in self.layer.graph.models
                    }:
                        self.layer.adapter.execute(f"SELECT * FROM {source.sql(dialect=self.adapter.dialect)} LIMIT 0")
        with warnings.catch_warnings(record=True) as emitted:
            warnings.simplefilter("always")
            try:
                rewriter = QueryRewriter(
                    self.layer.graph,
                    dialect=self.adapter.dialect,
                    model_columns=self.layer._get_model_columns,
                    use_rust_rewriter=self.layer._rust_module is not None,
                    rust_no_fallback=True,
                )
                parsed = statement.parsed
                if not statement.has_aggregate and isinstance(parsed, (exp.Create, exp.Insert)):
                    # The transport accepts SELECT. Bind its implicit measures
                    # separately from DuckDB's CTAS or INSERT envelope.
                    if not isinstance(parsed.expression, exp.Query):
                        return statement.sql, []
                    wrapper = parsed.copy()
                    query = rewriter.rewrite(parsed.expression.sql(dialect=self.adapter.dialect))
                    wrapper.set("expression", sqlglot.parse_one(query, read=self.adapter.dialect))
                    sql = wrapper.sql(dialect=self.adapter.dialect)
                else:
                    sql = rewriter.rewrite(statement.sql)
                self.layer.last_engine_selection = rewriter.last_engine_selection
            except YardstickBindingError as exc:
                raise duckdb.BinderException(f"Binder Error: {exc}") from exc
        return sql, [warning for warning in emitted if issubclass(warning.category, YardstickWarning)]

    def _execute(self, sql: str, emitted: list[warnings.WarningMessage] | None = None):
        if self.warnings_as_errors and emitted:
            raise RuntimeError("\n".join(str(warning.message) for warning in emitted))
        result = self.layer.adapter.execute(sql)
        return result.fetchall() if result.description is not None else []

    def _temporary_reads(self, statement: ReplayStatement, names: set[str]) -> set[str]:
        if statement.parsed is None or not names:
            return set()
        return {
            source.name.lower()
            for scope in traverse_scope(statement.parsed)
            for source in scope.sources.values()
            if isinstance(source, exp.Table) and not source.db and source.name.lower() in names
        }

    def _prepare(self, name, sql):
        # Lowering may duplicate a filter. Register positional parameters
        # before expansion so both copies bind the same supplied argument.
        placeholders = [
            t for t in sqlglot.tokenize(sql, read=self.adapter.dialect) if t.token_type == TokenType.PLACEHOLDER
        ]
        for index, token in reversed(list(enumerate(placeholders, 1))):
            sql = sql[: token.start] + f"${index}" + sql[token.end + 1 :]
        body = self._statements(sql)[0]
        if isinstance(body.parsed, (exp.Select, exp.SetOperation, exp.Insert)):
            rewritten, emitted = self._rewrite(body)
        else:
            rewritten, emitted = sql, []
        self._execute(f"PREPARE {name} AS {rewritten}")
        return emitted

    def execute(self, sql: str) -> list[tuple]:
        statements = self._statements(sql)
        start = 0
        rows = []
        for index, statement in enumerate(statements):
            if not isinstance(statement.parsed, (exp.Transaction, exp.Commit, exp.Rollback)):
                continue
            if index > start:
                rows = self._batch(statements[start:index])
            self._execute(statement.sql)
            self.in_transaction = isinstance(statement.parsed, exp.Transaction)
            if not self.in_transaction:
                self._install_models()
            start = index + 1
        if start < len(statements):
            rows = self._batch(statements[start:])
        return rows

    def _batch(self, statements):
        prepared_before = self.prepared.copy()
        warning_setting_before = self.warnings_as_errors
        pending_temporary = set()
        used_temporary = set()
        if not self.in_transaction:
            self._execute("BEGIN TRANSACTION")
        rows = []
        try:
            for statement_index, statement in enumerate(statements):
                tokens = sqlglot.tokenize(statement.sql, read=self.adapter.dialect)
                command = tokens[0].text.upper()
                explain = ""
                if command == "EXPLAIN":
                    sql = statement.sql[tokens[0].end + 1 :].strip()
                    explain = "EXPLAIN "
                    if sql.upper().startswith("ANALYZE "):
                        explain += "ANALYZE "
                        sql = sql[len("ANALYZE ") :]
                    statement = self._statements(sql)[0]
                parsed = statement.parsed
                if isinstance(parsed, exp.Create) and parsed.kind == "VIEW":
                    if self._create_view(statement, pending_temporary, explain):
                        continue
                if explain == "EXPLAIN " and isinstance(parsed, (exp.Drop, exp.Alter)):
                    self._execute(explain + statement.sql)
                    continue
                if isinstance(parsed, exp.Drop) and parsed.kind == "VIEW":
                    table = _drop_target(parsed)
                    name = table.name.lower()
                    if not table.db and name in pending_temporary:
                        pending_temporary.discard(name)
                        self._execute(statement.sql)
                    elif self.store and self._view_key(table) in self._stored_views():
                        self._write_store(self._view_key(table), None)
                    elif table.db.lower() == "main" and not table.catalog:
                        drop = parsed.copy()
                        catalog = self._execute("SELECT current_database()")[0][0]
                        _drop_target(drop).set("catalog", exp.to_identifier(catalog, quoted=True))
                        self._execute(drop.sql(dialect=self.adapter.dialect))
                    else:
                        self._execute(statement.sql)
                    continue
                if isinstance(parsed, exp.Alter) and parsed.args.get("kind") == "VIEW":
                    self._execute(statement.sql)
                    for rename in parsed.find_all(exp.AlterRename):
                        name = parsed.this.name.lower()
                        if name in pending_temporary:
                            pending_temporary.remove(name)
                            pending_temporary.add(rename.this.name.lower())
                            if name in used_temporary:
                                used_temporary.add(rename.this.name.lower())
                    continue
                if command in {"PREPARE", "EXECUTE", "DEALLOCATE"}:
                    arguments = statement.sql[tokens[0].end + 1 :].strip()
                    prepare_tokens = sqlglot.tokenize(arguments, read=self.adapter.dialect)
                    name = prepare_tokens[0].text.lower()
                    if command == "PREPARE":
                        if len(prepare_tokens) < 3 or prepare_tokens[1].text.upper() != "AS":
                            raise duckdb.ParserException("PREPARE requires AS before its statement")
                        body = arguments[prepare_tokens[1].end + 1 :]
                        name_sql = arguments[prepare_tokens[0].start : prepare_tokens[0].end + 1]
                        self._prepare(name_sql, body)
                        self.prepared[name] = (name_sql, body)
                    elif command == "EXECUTE":
                        # Rebind to the declaration in this transaction's snapshot.
                        emitted = self._prepare(*self.prepared[name]) if name in self.prepared else []
                        rows = self._execute(statement.sql, emitted)
                    else:
                        self._execute(statement.sql)
                        self.prepared.pop(name, None)
                    continue
                if command in {"SET", "RESET"} and tokens[1].text.lower() == "yardstick_definition_table":
                    if command == "RESET":
                        self.store = None
                    else:
                        table = sqlglot.to_table(tokens[3].text, dialect=self.adapter.dialect)
                        if not table.catalog or not table.db:
                            raise ValueError("Expected catalog.schema.table")
                        self.store = table
                    continue
                if command == "SET" and any(t.text.lower() == "warnings_as_errors" for t in tokens):
                    self.warnings_as_errors = any(t.text.lower() == "true" for t in tokens)
                    continue
                reads_temporary = self._temporary_reads(statement, pending_temporary)
                remaining_uses = used_temporary.copy()
                for remaining in statements[statement_index:]:
                    remaining_uses.update(self._temporary_reads(remaining, pending_temporary))
                    if isinstance(remaining.parsed, exp.Drop) and not _drop_target(remaining.parsed).db:
                        remaining_uses.add(_drop_target(remaining.parsed).name.lower())
                if pending_temporary - remaining_uses:
                    raise RuntimeError(
                        "TEMPORARY AS MEASURE views must be used in the same statement batch as AGGREGATE()"
                    )
                if reads_temporary and isinstance(parsed, (exp.Select, exp.SetOperation)):
                    raise RuntimeError(
                        "TEMPORARY AS MEASURE views must be used in the same statement batch as AGGREGATE() and cannot be returned directly"
                    )
                if (
                    statement.has_aggregate
                    or isinstance(parsed, (exp.Select, exp.SetOperation))
                    or (isinstance(parsed, (exp.Create, exp.Insert)) and isinstance(parsed.expression, exp.Query))
                ):
                    rewritten, emitted = self._rewrite(statement)
                    rows = self._execute(explain + rewritten, emitted)
                    used_temporary.update(reads_temporary)
                else:
                    rows = self._execute(explain + statement.sql)
            if pending_temporary - used_temporary:
                raise RuntimeError("TEMPORARY AS MEASURE views must be used in the same statement batch as AGGREGATE()")
            for name in pending_temporary:
                self._execute(f"DROP VIEW temp.{exp.to_identifier(name, quoted=True).sql()}")
            self._install_models()
            if not self.in_transaction:
                self._execute("COMMIT")
            return rows
        except Exception:
            if not self.in_transaction:
                self._execute("ROLLBACK")
                self._install_models()
            self.prepared = prepared_before
            self.warnings_as_errors = warning_setting_before
            raise


def replay_runtime(layer: SemanticLayer, adapter: YardstickAdapter) -> YardstickReplayRuntime:
    runtime = getattr(layer, "_yardstick_replay_runtime", None)
    if runtime is None:
        runtime = YardstickReplayRuntime(layer, adapter)
        layer._yardstick_replay_runtime = runtime
    return runtime
