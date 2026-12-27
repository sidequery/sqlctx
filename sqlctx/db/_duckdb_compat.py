"""DuckDB result API compatibility without eager optional dependencies."""

from typing import Any


def fetch_arrow_reader(result: Any) -> Any:
    """Read Arrow results across DuckDB versions without importing PyArrow eagerly."""
    # DuckDB 2 removed the connection's fetch_record_batch alias. Older
    # supported versions and adapter result wrappers still expose that method.
    fetch = getattr(result, "fetch_record_batch", None)
    if fetch is not None:
        return fetch()
    return result.to_arrow_reader()


def list_tables(conn: Any) -> list[dict]:
    """Preserve the catalog prefix for attached databases and temporary tables."""
    rows = conn.execute("""
        select table_name,
               case when database_name = current_database() then schema_name
                    else database_name || '.' || schema_name end
        from duckdb_tables()
        where schema_name not in ('information_schema', 'pg_catalog')
    """).fetchall()
    return [{"table_name": table, "schema": schema} for table, schema in rows]


def table_columns(conn: Any, table_name: str, schema: str | None) -> list[dict]:
    """Look up a catalog-qualified table or respect DuckDB's temporary table precedence."""
    from sqlctx.db.base import validate_identifier

    validate_identifier(table_name, "table name")
    catalog = None
    if schema:
        validate_identifier(schema, "schema name")
        if "." in schema:
            catalog, schema = schema.rsplit(".", 1)

    conditions = ["table_name = ?"]
    params = [table_name]
    if schema:
        conditions.append("schema_name = ?")
        params.append(schema)
    else:
        conditions.append("schema_name in (current_schema(), 'main')")
    if catalog:
        conditions.append("database_name = ?")
        params.append(catalog)
    else:
        conditions.append("database_name in ('temp', current_database())")
    rows = conn.execute(
        f"""
        select column_name, data_type
        from duckdb_columns()
        where {" and ".join(conditions)}
        qualify dense_rank() over (
            order by (database_name = 'temp') desc, (schema_name = current_schema()) desc
        ) = 1
        order by column_index
        """,
        params,
    ).fetchall()
    return [{"column_name": name, "data_type": dtype} for name, dtype in rows]
