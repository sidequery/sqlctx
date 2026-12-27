"""Publish a DuckDB rollup and its covering view in one transaction."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from sqlctx.runtime import native_authoring


@dataclass(frozen=True)
class DuckDBTarget:
    catalog: str
    schema: str
    name: str

    def sql(self, suffix: str = "") -> str:
        from sqlctx.db.duckdb import _quote_identifier

        return ".".join(_quote_identifier(part) for part in (self.catalog, self.schema, self.name + suffix))

    def exists(self, connection: Any) -> bool:
        from sqlctx.db.duckdb import DuckDBAdapter

        db = connection.raw_connection if isinstance(connection, DuckDBAdapter) else connection
        return (
            db.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE lower(table_catalog) = lower(?) AND lower(table_schema) = lower(?) "
                "AND lower(table_name) = lower(?)",
                [self.catalog, self.schema, self.name],
            ).fetchone()
            is not None
        )


def _projects_untransformed_column(query: Any, column: str, source: str) -> bool:
    """Return True iff ``column`` is projected untransformed in the outer SELECT list."""
    from sqlglot import exp

    col_lower = column.lower()
    saw_star = False
    matched_explicit = False
    for projection in query.expressions:
        if isinstance(projection, exp.Star):
            saw_star = col_lower == source.lower()
            continue
        if isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star):
            saw_star = col_lower == source.lower()
            continue
        if isinstance(projection, exp.Alias):
            alias_name = (projection.alias or "").lower()
            inner = projection.this.unnest()
            if alias_name == col_lower:
                matched_explicit = True
                if not (isinstance(inner, exp.Column) and inner.name.lower() == source.lower()):
                    return False
        else:
            inner = projection.unnest()
            if isinstance(inner, exp.Column) and inner.name.lower() == col_lower == source.lower():
                matched_explicit = True
    return matched_explicit or saw_star


def strict_watermark_predicate(source_sql: str, column: str, *, reject_partial: bool = False) -> bool:
    """Recognize an exclusive start in a direct, single-boundary template.

    Requires BOTH a mandatory outer ``WHERE column > {WATERMARK}`` conjunct AND
    an untransformed projection of ``column`` in the outer ``SELECT`` list so
    truncated-bucket templates (e.g. ``DATE_TRUNC('day', ts) AS ts``) never drop
    same-bucket rows during incremental replacement.
    """
    if native_authoring():
        from sqlctx_rs import rollup_replacement_watermark, rollup_strict_watermark

        classify = rollup_replacement_watermark if reject_partial else rollup_strict_watermark
        return classify(source_sql, column)

    import sqlglot
    from sqlglot import exp

    if source_sql.count("{WATERMARK}") != 1:
        return False
    marker = "__sqlctx_watermark_marker"
    while marker in source_sql:
        marker += "_"
    try:
        query = sqlglot.parse_one(source_sql.replace("{WATERMARK}", marker), dialect="duckdb")
    except sqlglot.errors.SqlglotError:
        # A valid backend expression may be outside sqlglot's grammar.
        return False
    if not isinstance(query, exp.Select) or not (where := query.args.get("where")):
        return False
    # Only a mandatory outer conjunct constrains all emitted rows. Inner
    # subqueries, OR alternatives and projected comparisons need not do so.
    predicate = where.this.unnest()
    for comparison in predicate.flatten() if isinstance(predicate, exp.And) else [predicate]:
        if not isinstance(comparison, (exp.GT, exp.LT)):
            continue
        left, right = comparison.this.unnest(), comparison.expression.unnest()
        if isinstance(comparison, exp.LT):
            left, right = right, left
        if isinstance(left, exp.Column) and isinstance(right, exp.Column) and right.name == marker:
            if not _projects_untransformed_column(query, column, left.name):
                if reject_partial:
                    raise ValueError(
                        "An exclusive watermark on a transformed column cannot replace a complete bucket. "
                        "Use an inclusive source bound aligned to the rollup grain."
                    )
                return False
            return True
    return False


def _resolve_target(db: Any, table_name: str) -> DuckDBTarget:
    from sqlctx.core.pre_aggregation import _parse_table_identifier_parts

    parts = _parse_table_identifier_parts(table_name)
    if len(parts) == 3:
        target_catalog, target_schema, name = parts[0][0], parts[1][0], parts[2][0]
    elif len(parts) == 2:
        target_catalog, target_schema, name = "", parts[0][0], parts[1][0]
    else:
        target_catalog, target_schema, name = "", "", parts[0][0]
    catalog, schema = db.execute("SELECT current_database(), current_schema()").fetchone()
    if target_catalog:
        catalog, schema = target_catalog, target_schema
    elif target_schema:
        # A two-part DuckDB name may specify either a database or a schema.
        if db.execute(
            "SELECT 1 FROM duckdb_databases() WHERE lower(database_name) = lower(?)", [target_schema]
        ).fetchone():
            if db.execute(
                "SELECT 1 FROM duckdb_schemas() WHERE database_name = current_database() AND lower(schema_name) = lower(?)",
                [target_schema],
            ).fetchone():
                raise ValueError(
                    f"Ambiguous database or schema '{target_schema}'. Qualify the target as database.schema.table."
                )
            catalog, schema = target_schema, "main"
        else:
            schema = target_schema
    # Use one resolution for the guard, watermark, publication and pruning.
    # Otherwise DROP can destroy a temporary table or another search-path entry.
    return DuckDBTarget(catalog, schema, name)


def _dbapi_owns_transaction(db: Any) -> bool:
    """Return True if ``db`` is idle (not currently inside a caller-owned transaction)."""
    if hasattr(db, "in_transaction"):
        return not bool(db.in_transaction)
    info = getattr(db, "info", None)
    if info is not None and hasattr(info, "transaction_status"):
        # psycopg3 TransactionStatus.IDLE == 0
        return int(info.transaction_status) == 0
    if hasattr(db, "status") and isinstance(db.status, int):
        # psycopg2 STATUS_READY == 1
        return db.status == 1
    return True


@contextmanager
def refresh_transaction(connection: Any, table_name: str) -> Iterator[DuckDBTarget | None]:
    """Join a caller's transaction or own one for the whole refresh.

    On DuckDB, uses a guard-table catalog touch so concurrent appends conflict
    cleanly. On other DB-API connections (e.g. PostgreSQL, SQLite), wraps the
    refresh in a transaction when the caller is not already inside one.
    """
    import duckdb

    from sqlctx.core.semantic_layer import notify_connection_mutated
    from sqlctx.db.duckdb import _SessionCursor

    db = getattr(connection, "raw_connection", connection)
    if isinstance(db, _SessionCursor):
        # Run the lazy initialization on this handle before resolving names.
        db = db.execute("SELECT 1")
    if not isinstance(db, duckdb.DuckDBPyConnection):
        owns_tx = _dbapi_owns_transaction(db)
        has_tx_api = callable(getattr(db, "commit", None)) and callable(getattr(db, "rollback", None))
        if not has_tx_api:
            yield None
        elif callable(getattr(db, "transaction", None)) and hasattr(getattr(db, "info", None), "transaction_status"):
            # psycopg opens a transaction when idle or a savepoint when the
            # caller already has one, including on autocommit connections.
            with db.transaction():
                yield None
        elif not owns_tx:
            yield None
        else:
            # Legacy sqlite3 implicitly starts transactions only for DML.
            # Explicit autocommit also requires SQL-level commit/rollback.
            explicit = bool(getattr(db, "autocommit", False)) or hasattr(db, "in_transaction")
            if explicit:
                connection.execute("BEGIN")
            try:
                yield None
                if explicit:
                    connection.execute("COMMIT")
                else:
                    db.commit()
            except BaseException:
                if explicit:
                    connection.execute("ROLLBACK")
                else:
                    db.rollback()
                raise
        notify_connection_mutated(connection, pending=None if owns_tx else lambda: not _dbapi_owns_transaction(db))
        return

    # DuckDB has no Python in_transaction flag. A nested BEGIN would abort
    # the caller's transaction. Only autocommit changes IDs between statements.
    def transaction_id():
        return db.execute("SELECT current_transaction_id()").fetchone()[0]

    initial_id = transaction_id()
    owns_transaction = initial_id != transaction_id()
    if owns_transaction:
        db.begin()
    try:
        # Concurrent appends can both succeed under snapshot isolation. Touch
        # one catalog entry per target before reading its watermark so stale
        # writers conflict, without leaving a lock table behind after commit.
        target = _resolve_target(db, table_name)
        guard = target.sql("__sqlctx_refresh_guard")
        db.execute(f"CREATE TABLE {guard} AS SELECT 1")
        db.execute(f"DROP TABLE {guard}")
        yield target
    except BaseException:
        if owns_transaction:
            db.rollback()
        raise
    else:
        if owns_transaction:
            db.commit()

    def caller_transaction_pending() -> bool:
        # A separate cursor cannot see the writer's transaction. Use a
        # relation so checking its ID does not consume the writer's result.
        return db.sql("SELECT current_transaction_id()").fetchall()[0][0] == initial_id

    notify_connection_mutated(connection, pending=None if owns_transaction else caller_transaction_pending)
