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


def strict_watermark_predicate(source_sql: str, column: str) -> bool:
    """Recognize an exclusive start in a direct, single-boundary template."""
    if native_authoring():
        from sqlctx_rs import rollup_strict_watermark

        return rollup_strict_watermark(source_sql, column)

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
        if (
            isinstance(left, exp.Column)
            and left.name.lower() == column.lower()
            and isinstance(right, exp.Column)
            and right.name == marker
        ):
            return True
    return False


def _resolve_target(db: Any, table_name: str) -> DuckDBTarget:
    if native_authoring():
        from sqlctx_rs import duckdb_table_parts

        target_catalog, target_schema, name = duckdb_table_parts(table_name)
    else:
        from sqlglot import exp

        target = exp.to_table(table_name, dialect="duckdb")
        target_catalog, target_schema, name = target.catalog, target.db, target.name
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


@contextmanager
def refresh_transaction(connection: Any, table_name: str) -> Iterator[DuckDBTarget | None]:
    """Join a caller's DuckDB transaction or own one for the whole refresh.

    The caller must roll back a transaction it owns if refresh fails. Other
    drivers retain their existing transaction policy.
    """
    import duckdb

    from sqlctx.db.duckdb import DuckDBAdapter, _SessionCursor

    db = connection.raw_connection if isinstance(connection, DuckDBAdapter) else connection
    if isinstance(db, _SessionCursor):
        # Run the lazy initialization on this handle before resolving names.
        db = db.execute("SELECT 1")
    if not isinstance(db, duckdb.DuckDBPyConnection):
        yield None
        return

    # DuckDB has no Python in_transaction flag. A nested BEGIN would abort
    # the caller's transaction. Only autocommit changes IDs between statements.
    def transaction_id():
        return db.execute("SELECT current_transaction_id()").fetchone()[0]

    owns_transaction = transaction_id() != transaction_id()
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
