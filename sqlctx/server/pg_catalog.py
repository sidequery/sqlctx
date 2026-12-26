"""PostgreSQL catalog emulation for the wire server.

Clients discover tables by querying ``information_schema`` and ``pg_catalog``.
Those queries are answered by running the client's own SQL against a private
in-memory DuckDB database that contains one empty table per relation the
session may see: every semantic model the session can access (schema
``semantic_layer``) and, when no security control is active, the physical
source tables. Requested columns, filters, joins and bound parameters are
therefore honored instead of being replaced by a fixed answer.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from sqlctx.server.common import native_server_module

CATALOG_DATABASE = "sqlctx"
SEMANTIC_SCHEMA = "semantic_layer"
# The PostgreSQL version reported to clients. Drivers parse it to pick features.
PG_VERSION = "17.4"

logger = logging.getLogger(__name__)

SourceTable = tuple[str, str, list[tuple[str, str]]]

# Functions and types clients use that DuckDB does not provide, or that must not
# report DuckDB's own identity. Each statement is attempted independently.
_COMPATIBILITY_OBJECTS = (
    "CREATE TYPE regclass AS VARCHAR",
    "CREATE TYPE regtype AS VARCHAR",
    "CREATE TYPE regproc AS VARCHAR",
    "CREATE TYPE regnamespace AS VARCHAR",
    "CREATE OR REPLACE MACRO pg_backend_pid() AS 1",
    "CREATE OR REPLACE MACRO pg_get_userbyid(role_oid) AS 'sqlctx'",
    "CREATE OR REPLACE MACRO pg_is_in_recovery() AS false",
    "CREATE OR REPLACE MACRO pg_encoding_to_char(encoding) AS 'UTF8'",
    "CREATE OR REPLACE MACRO pg_get_keywords() AS TABLE "
    "SELECT keyword_name AS word, 'U' AS catcode, 'unreserved' AS catdesc FROM duckdb_keywords()",
    # DuckDB's pg_attribute.atttypid holds DuckDB type ids, not PostgreSQL type OIDs,
    # so drivers that join it to pg_type (JDBC getColumns) lose or mistype columns.
    # A table macro, unlike a view, does not show up in the catalog it serves.
    """
    CREATE OR REPLACE MACRO pg_attribute_compat() AS TABLE
    SELECT a.* REPLACE (
        CASE
            WHEN c.data_type = 'BOOLEAN' THEN 16
            WHEN c.data_type IN ('TINYINT', 'SMALLINT', 'UTINYINT') THEN 21
            WHEN c.data_type IN ('INTEGER', 'USMALLINT') THEN 23
            WHEN c.data_type IN ('BIGINT', 'UINTEGER') THEN 20
            WHEN c.data_type = 'FLOAT' THEN 700
            WHEN c.data_type = 'DOUBLE' THEN 701
            WHEN c.data_type LIKE 'DECIMAL%' OR c.data_type IN ('HUGEINT', 'UBIGINT', 'UHUGEINT') THEN 1700
            WHEN c.data_type = 'DATE' THEN 1082
            WHEN c.data_type = 'TIME' THEN 1083
            WHEN c.data_type = 'TIMESTAMP WITH TIME ZONE' THEN 1184
            WHEN c.data_type LIKE 'TIMESTAMP%' THEN 1114
            WHEN c.data_type = 'UUID' THEN 2950
            WHEN c.data_type = 'BLOB' THEN 17
            ELSE 1043
        END AS atttypid)
    FROM pg_catalog.pg_attribute a
    JOIN duckdb_columns() c ON c.table_oid = a.attrelid AND c.column_index = a.attnum
    """,
    """
    CREATE OR REPLACE MACRO format_type(type_oid, typemod) AS CASE type_oid
        WHEN 16 THEN 'boolean' WHEN 21 THEN 'smallint' WHEN 23 THEN 'integer' WHEN 20 THEN 'bigint'
        WHEN 700 THEN 'real' WHEN 701 THEN 'double precision' WHEN 1082 THEN 'date'
        WHEN 1083 THEN 'time without time zone' WHEN 1114 THEN 'timestamp without time zone'
        WHEN 1184 THEN 'timestamp with time zone' WHEN 2950 THEN 'uuid' WHEN 17 THEN 'bytea'
        WHEN 1700 THEN CASE WHEN typemod > 4
            THEN 'numeric(' || ((typemod - 4) >> 16) || ',' || ((typemod - 4) & 65535) || ')' ELSE 'numeric' END
        ELSE 'character varying' END
    """,
)

# Catalog relations read through a "<name>_compat()" table macro defined above.
_OVERRIDDEN_RELATIONS = frozenset({"pg_attribute"})

# pg_catalog relations clients read without the schema qualifier.
_PG_CATALOG_RELATIONS = frozenset(
    {
        "pg_am",
        "pg_attrdef",
        "pg_attribute",
        "pg_class",
        "pg_constraint",
        "pg_database",
        "pg_depend",
        "pg_description",
        "pg_enum",
        "pg_index",
        "pg_indexes",
        "pg_namespace",
        "pg_proc",
        "pg_sequence",
        "pg_sequences",
        "pg_settings",
        "pg_tables",
        "pg_tablespace",
        "pg_type",
        "pg_views",
    }
)

# Table-free queries are answered by the catalog only when they call one of
# these session functions (or any pg_*/has_*_privilege function).
_SESSION_FUNCTIONS = frozenset(
    {
        "version",
        "current_version",
        "current_database",
        "current_catalog",
        "current_schema",
        "current_schemas",
        "current_user",
        "current_role",
        "session_user",
        "obj_description",
        "col_description",
        "shobj_description",
        "format_type",
        "txid_current",
    }
)


def semantic_column_type(field_type: str | None) -> str:
    """Map a semantic dimension type to the DuckDB type advertised in the catalog."""
    if field_type == "time":
        return "TIMESTAMP"
    if field_type in ("numeric", "number"):
        return "DOUBLE"
    if field_type == "boolean":
        return "BOOLEAN"
    return "VARCHAR"


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def is_catalog_query(statement: Any, semantic_names: set[str]) -> bool:
    """Return whether a parsed SELECT reads only the PostgreSQL catalog.

    A query qualifies when every relation it reads is a catalog relation, or
    when it reads no relation at all and calls a session/catalog function.
    Anything touching a semantic model or a physical table is not a catalog
    query and must go through semantic authorization.
    """
    if isinstance(statement, dict):
        if not statement["catalog_candidate"]:
            return False
        for table, schema, _ in statement["tables"]:
            name = table.lower()
            if (schema or "").lower() in ("pg_catalog", "information_schema"):
                continue
            if schema or name not in _PG_CATALOG_RELATIONS or name in semantic_names:
                return False
        return bool(statement["tables"]) or any(_session_function(name) for name in statement["functions"])

    from sqlglot import exp

    cte_names = {cte.alias_or_name.lower() for cte in statement.find_all(exp.CTE)}
    saw_catalog_relation = False
    for table in statement.find_all(exp.Table):
        if isinstance(table.this, exp.Func):
            name = table.this.name.lower()
            if not name.startswith("pg_"):
                return False
            saw_catalog_relation = True
            continue
        name = table.name.lower()
        schema = table.db.lower()
        if not schema and name in cte_names:
            continue
        if schema in ("pg_catalog", "information_schema"):
            saw_catalog_relation = True
        elif not schema and name in _PG_CATALOG_RELATIONS and name not in semantic_names:
            saw_catalog_relation = True
        else:
            return False
    if saw_catalog_relation:
        return True

    for function in statement.find_all(exp.Func):
        name = (function.name if isinstance(function, exp.Anonymous) else function.sql_name()).lower()
        if _session_function(name):
            return True
    return False


def _session_function(name: str) -> bool:
    return name in _SESSION_FUNCTIONS or name.startswith("pg_") or (name.startswith("has_") and "privilege" in name)


def postgres_column_names(statement: Any, table: Any) -> Any:
    """Name unaliased function columns the way PostgreSQL does (``version``, not ``"version"()``)."""
    if isinstance(statement, dict):
        labels = statement["labels"]
        if len(labels) != table.num_columns:
            return table
        return table.rename_columns([label or name for label, name in zip(labels, table.column_names)])

    from sqlglot import exp

    if not isinstance(statement, exp.Select) or len(statement.expressions) != table.num_columns:
        return table
    names = list(table.column_names)
    for index, projection in enumerate(statement.expressions):
        while isinstance(projection, exp.Dot):  # pg_catalog.version()
            projection = projection.expression
        if isinstance(projection, exp.Func) and not isinstance(projection, exp.Cast):
            names[index] = projection.sql(dialect="duckdb").split("(")[0].split(".")[-1].strip('"').lower()
    return table.rename_columns(names)


def wire_tokens(sql: str, dialect: str, native=None, *, strict: bool = False) -> list[tuple[str, str, int, int]]:
    """Normalize SQL tokens to kind, text and half-open source offsets."""
    if native is not None:
        try:
            return native.wire_tokens(sql, dialect)
        except ValueError:
            if strict:
                raise
            return []
    import sqlglot
    from sqlglot.errors import SqlglotError

    try:
        tokens = sqlglot.tokenize(sql, read=dialect)
    except SqlglotError as exc:
        if strict:
            raise ValueError(f"Failed to tokenize SQL: {exc}") from exc
        return []
    return [(t.token_type.name.lower(), t.text, t.start, t.end + 1) for t in tokens]


def use_compatibility_objects(sql: str, *, native=None) -> str:
    """Point a client's catalog SQL at the compatibility objects.

    Drivers schema-qualify builtin functions: ``pg_catalog.func(...)`` becomes
    ``func(...)``, which resolves to a compatibility macro first and to DuckDB's
    own builtin otherwise. A reference to an overridden relation becomes a call
    to its table macro, keeping the relation's name as the alias. The SQL is
    edited by token so PostgreSQL syntax DuckDB accepts is left untouched.
    """
    lowered_sql = sql.lower()
    if "pg_catalog" not in lowered_sql and not any(name in lowered_sql for name in _OVERRIDDEN_RELATIONS):
        return sql
    tokens = wire_tokens(sql, "postgres", native)

    def token_type(index: int):
        return tokens[index][0] if index < len(tokens) else None

    pieces: list[str] = []
    position = 0
    for index, (kind, text, start, end) in enumerate(tokens):
        if kind not in ("var", "identifier"):
            continue
        name = text.lower()
        if name == "pg_catalog" and token_type(index + 1) == "dot" and index + 2 < len(tokens):
            is_call = token_type(index + 3) == "l_paren"
            if is_call or tokens[index + 2][1].lower() in _OVERRIDDEN_RELATIONS:
                pieces.append(sql[position:start])
                position = tokens[index + 2][2]
        elif name in _OVERRIDDEN_RELATIONS and token_type(index + 1) not in ("dot", "l_paren"):
            # A relation reference; "pg_attribute.attname" (a column qualifier) is left alone.
            pieces.append(sql[position:start])
            pieces.append(f"{name}_compat()")
            if token_type(index + 1) not in ("var", "identifier", "alias"):
                pieces.append(f" AS {name}")
            position = end
    pieces.append(sql[position:])
    return "".join(pieces)


import re as _re

_SAFE_CATALOG_DATA_TYPE = _re.compile(
    r"^[A-Za-z][A-Za-z0-9_ ]*(?:\(\s*\d+(?:\s*,\s*\d+)?\s*\))?(?:\s*\[\s*\])*$"
)
_DISALLOWED_TYPE_KEYWORDS = frozenset(
    {
        "SELECT",
        "FROM",
        "WHERE",
        "UNION",
        "JOIN",
        "COPY",
        "ATTACH",
        "DETACH",
        "INSTALL",
        "LOAD",
        "DROP",
        "CREATE",
        "ALTER",
        "INSERT",
        "UPDATE",
        "DELETE",
        "MERGE",
        "TRUNCATE",
        "SET",
        "PRAGMA",
        "CALL",
        "EXECUTE",
        "PREPARE",
        "INTO",
        "VALUES",
    }
)


def _is_safe_catalog_data_type(data_type: str) -> bool:
    """Allowlist simple SQL type declarations before executing CAST/CREATE TABLE."""
    stripped = data_type.strip()
    if not stripped or len(stripped) > 128:
        return False
    if not _SAFE_CATALOG_DATA_TYPE.fullmatch(stripped):
        return False
    words = _re.findall(r"[A-Za-z_][A-Za-z0-9_]*", stripped)
    return not any(word.upper() in _DISALLOWED_TYPE_KEYWORDS for word in words)


class PgCatalog:
    """Builds and queries the per-visibility catalog databases."""

    def __init__(self, layer: Any, source_tables: list[SourceTable] | None = None):
        self.layer = layer
        self._source_tables = source_tables
        self._databases: dict[tuple[frozenset[str], bool, int, bool], Any] = {}
        self._lock = threading.Lock()

    def query(self, sql: str, visible_models: list[str], *, include_sources: bool) -> Any:
        """Run a catalog query for a session under ServerLimits and return a PyArrow table."""
        from time import monotonic

        import duckdb

        from sqlctx.db._duckdb_compat import fetch_arrow_reader
        from sqlctx.server.common import (
            QueryConcurrencyError,
            _acquire_query_slot,
            _execution_deadline,
            bounded_table,
            current_limits,
            remaining_execution_time,
        )

        limits = current_limits()
        if not _acquire_query_slot(limits):
            raise QueryConcurrencyError("Server query concurrency limit reached")
        deadline = monotonic() + limits.timeout_seconds
        token = _execution_deadline.set(deadline)
        cursor = None
        watchdog = None
        finished = threading.Event()
        try:
            cursor = self._database(frozenset(visible_models), include_sources).cursor()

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
                watchdog = threading.Thread(target=interrupt, name="sqlctx-pgcat-watchdog", daemon=True)
                watchdog.start()

            remaining_execution_time()
            cursor.execute(f"USE {CATALOG_DATABASE}")
            native = native_server_module(self.layer)
            remaining_execution_time()
            result = cursor.execute(use_compatibility_objects(sql, native=native))
            remaining_execution_time()
            return bounded_table(fetch_arrow_reader(result))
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

    def _database(self, visible_models: frozenset[str], include_sources: bool) -> Any:
        generation = int(getattr(self.layer, "result_generation", 0))
        enforce_visibility = bool(getattr(self.layer, "enforce_visibility", False))
        key = (visible_models, include_sources, generation, enforce_visibility)
        with self._lock:
            # Evict stale-generation databases so schema/visibility updates never serve stale metadata.
            stale_keys = [k for k in self._databases if k[2] != generation or k[3] != enforce_visibility]
            for stale_key in stale_keys:
                stale_db = self._databases.pop(stale_key, None)
                if stale_db is not None:
                    try:
                        stale_db.close()
                    except Exception:
                        pass
            database = self._databases.get(key)
            if database is None:
                database = self._build(visible_models, include_sources)
                self._databases[key] = database
            return database

    def _load_source_tables(self) -> list[SourceTable]:
        """Snapshot physical tables once; the catalog does not track later DDL."""
        if self._source_tables is None:
            tables: dict[tuple[str, str], list[tuple[str, str]]] = {}
            rows = self.layer.adapter.execute(
                "SELECT table_schema, table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_schema NOT IN ('pg_catalog', 'information_schema') "
                "ORDER BY table_schema, table_name, ordinal_position"
            ).fetchall()
            for schema_name, table_name, column_name, data_type in rows:
                tables.setdefault((schema_name, table_name), []).append((column_name, data_type))
            self._source_tables = [(schema, table, columns) for (schema, table), columns in tables.items()]
        return self._source_tables

    def _build(self, visible_models: frozenset[str], include_sources: bool) -> Any:
        import duckdb

        import sqlctx

        database = duckdb.connect(":memory:")
        database.execute(f"ATTACH ':memory:' AS {CATALOG_DATABASE}")
        database.execute(f"USE {CATALOG_DATABASE}")
        # Disable external access immediately — BEFORE executing any compatibility
        # statements, CAST probes, or CREATE TABLE DDL over remote schema metadata.
        database.execute("SET enable_external_access = false")
        version = f"PostgreSQL {PG_VERSION} (sqlctx {sqlctx.__version__})"
        for statement in (
            f"CREATE OR REPLACE MACRO version() AS '{version}'",
            *_COMPATIBILITY_OBJECTS,
        ):
            try:
                database.execute(statement)
            except duckdb.Error:
                logger.debug("Skipped catalog compatibility object: %s", statement, exc_info=True)

        known_types: dict[str, str] = {}

        def column_type(data_type: str) -> str:
            # Source types come from any backend; allowlist syntax before probing DuckDB
            # and advertise unrecognized or unsafe types as VARCHAR.
            if data_type not in known_types:
                stripped = data_type.strip()
                if not _is_safe_catalog_data_type(stripped):
                    known_types[data_type] = "VARCHAR"
                else:
                    try:
                        database.execute(f"SELECT CAST(NULL AS {stripped})")
                        known_types[data_type] = stripped
                    except duckdb.Error:
                        known_types[data_type] = "VARCHAR"
            return known_types[data_type]

        def create_table(schema_name: str, table_name: str, columns: list[tuple[str, str]]) -> None:
            if not columns:
                return
            columns = _unique_columns(columns)
            definitions = ", ".join(f"{_quote_identifier(name)} {data_type}" for name, data_type in columns)
            try:
                database.execute(f"CREATE SCHEMA IF NOT EXISTS {_quote_identifier(schema_name)}")
                database.execute(
                    f"CREATE TABLE {_quote_identifier(schema_name)}.{_quote_identifier(table_name)} ({definitions})"
                )
            except duckdb.Error:
                logger.warning("Could not expose %s.%s in the PostgreSQL catalog", schema_name, table_name)

        database.execute(f"CREATE SCHEMA {SEMANTIC_SCHEMA}")
        if include_sources:
            for schema_name, table_name, columns in self._load_source_tables():
                if schema_name == SEMANTIC_SCHEMA:
                    continue
                create_table(
                    schema_name, table_name, [(name, column_type(str(data_type))) for name, data_type in columns]
                )

        enforce_visibility = bool(getattr(self.layer, "enforce_visibility", False))

        def is_listed(field: Any) -> bool:
            return not enforce_visibility or getattr(field, "public", True)

        graph = self.layer.graph
        for model_name, model in graph.models.items():
            if model_name not in visible_models:
                continue
            columns = [(dim.name, semantic_column_type(dim.type)) for dim in model.dimensions if is_listed(dim)]
            columns += [(metric.name, "DOUBLE") for metric in model.metrics if is_listed(metric)]
            create_table(SEMANTIC_SCHEMA, model_name, columns)

        # The synthetic metrics relation spans the entire graph; do not advertise
        # its global field list to a partially authorized session.
        graph_metrics = getattr(graph, "metrics", None)
        if graph_metrics and len(visible_models) == len(graph.models) and "metrics" not in graph.models:
            columns = [(metric.name, "DOUBLE") for metric in graph_metrics.values() if is_listed(metric)]
            for model in graph.models.values():
                columns += [(dim.name, semantic_column_type(dim.type)) for dim in model.dimensions if is_listed(dim)]
            create_table(SEMANTIC_SCHEMA, "metrics", columns)

        return database


def _unique_columns(columns: list[tuple[str, str]]) -> list[tuple[str, str]]:
    seen: set[str] = set()
    unique = []
    for name, data_type in columns:
        if name.lower() not in seen:
            seen.add(name.lower())
            unique.append((name, data_type))
    return unique
