"""Publish a DuckDB rollup and its covering view in one transaction."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class DuckDBTarget:
    catalog: str
    schema: str
    name: str

    def sql(self, suffix: str = "") -> str:
        from sqlglot import exp

        return exp.table_(self.name + suffix, db=self.schema, catalog=self.catalog, quoted=True).sql("duckdb")

    def exists(self, connection: Any) -> bool:
        from sqlglot import exp

        catalog, schema, name = (
            exp.Literal.string(value).sql("duckdb") for value in (self.catalog, self.schema, self.name)
        )
        return (
            connection.execute(
                "SELECT 1 FROM information_schema.tables "
                f"WHERE lower(table_catalog) = lower({catalog}) AND lower(table_schema) = lower({schema}) "
                f"AND lower(table_name) = lower({name})"
            ).fetchone()
            is not None
        )


def strict_watermark_predicate(source_sql: str, column: str) -> bool:
    """Recognize an exclusive start in a direct, single-boundary template."""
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
    from sqlglot import exp

    target = exp.to_table(table_name, dialect="duckdb")
    catalog, schema = db.execute("SELECT current_database(), current_schema()").fetchone()
    if target.catalog:
        catalog, schema = target.catalog, target.db
    elif target.db:
        # A two-part DuckDB name may specify either a database or a schema.
        if db.execute("SELECT 1 FROM duckdb_databases() WHERE lower(database_name) = lower(?)", [target.db]).fetchone():
            if db.execute(
                "SELECT 1 FROM duckdb_schemas() WHERE database_name = current_database() AND lower(schema_name) = lower(?)",
                [target.db],
            ).fetchone():
                raise ValueError(
                    f"Ambiguous database or schema '{target.db}'. Qualify the target as database.schema.table."
                )
            catalog, schema = target.db, "main"
        else:
            schema = target.db
    # Use one resolution for the guard, watermark, publication and pruning.
    # Otherwise DROP can destroy a temporary table or another search-path entry.
    return DuckDBTarget(catalog, schema, target.name)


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
