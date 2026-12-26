"""MotherDuck database adapter."""

from contextlib import contextmanager
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import duckdb

from sqlctx.db._deadline import cancel_after
from sqlctx.db._duckdb_compat import fetch_arrow_reader
from sqlctx.db.base import BaseDatabaseAdapter, redact_url, validate_identifier


class MotherDuckAdapter(BaseDatabaseAdapter):
    """MotherDuck database adapter.

    MotherDuck is a cloud-based DuckDB service. This adapter wraps DuckDB
    connections using the MotherDuck extension.

    Example:
        >>> adapter = MotherDuckAdapter(database="my_db", token="...")
        >>> result = adapter.execute("SELECT * FROM table")
    """

    def __init__(self, database: str = "my_db", token: str | None = None, **kwargs):
        """Initialize MotherDuck adapter.

        Args:
            database: MotherDuck database name (default: "my_db")
            token: MotherDuck service token (optional, uses environment if not provided)
            **kwargs: Additional connection parameters
        """
        conn_str = f"md:{database}"

        # Pass token via DuckDB config dict so it is never embedded in connection
        # strings or leaked in exception/diagnostic messages.
        if token:
            config = dict(kwargs.pop("config", None) or {})
            config["motherduck_token"] = token
            kwargs["config"] = config

        self.conn = duckdb.connect(conn_str, **kwargs)
        self.database = database

    def execute(self, sql: str) -> Any:
        """Execute SQL and return DuckDB relation."""
        with self._connection_lock():
            return self.conn.execute(sql)

    @contextmanager
    def bounded_execution(self, sql: str, timeout_seconds: float):
        with self._connection_lock(), cancel_after(timeout_seconds, self.conn.interrupt):
            yield self.conn.execute(sql)

    def executemany(self, sql: str, params: list) -> Any:
        """Execute SQL with multiple parameter sets."""
        with self._connection_lock():
            return self.conn.executemany(sql, params)

    def fetchone(self, result: Any) -> tuple | None:
        """Fetch one row from result."""
        return result.fetchone()

    def fetch_record_batch(self, result: Any) -> Any:
        """Fetch result as Arrow RecordBatch."""
        return fetch_arrow_reader(result)

    def get_tables(self) -> list[dict]:
        """Get list of tables in database."""
        with self._connection_lock():
            result = self.conn.execute(
                """
                SELECT table_name, schema_name as schema
                FROM duckdb_tables()
                WHERE database_name = current_database()
                  AND schema_name NOT IN ('information_schema', 'pg_catalog')
            """
            )
            rows = result.fetchall()
        return [{"table_name": row[0], "schema": row[1]} for row in rows]

    def get_columns(self, table_name: str, schema: str | None = None) -> list[dict]:
        """Get columns for a table."""
        validate_identifier(table_name, "table name")
        if schema:
            validate_identifier(schema, "schema name")
        with self._connection_lock():
            if schema:
                result = self.conn.execute(
                    """
                    SELECT column_name, data_type
                    FROM duckdb_columns()
                    WHERE database_name = current_database()
                      AND table_name = ?
                      AND schema_name = ?
                    """,
                    [table_name, schema],
                )
            else:
                result = self.conn.execute(
                    """
                    SELECT column_name, data_type
                    FROM duckdb_columns()
                    WHERE database_name = current_database()
                      AND table_name = ?
                    """,
                    [table_name],
                )
            rows = result.fetchall()
        return [{"column_name": row[0], "data_type": row[1]} for row in rows]

    def close(self) -> None:
        """Close database connection."""
        with self._connection_lock():
            self.conn.close()

    @property
    def dialect(self) -> str:
        """Get SQLGlot dialect name."""
        return "duckdb"

    @property
    def raw_connection(self) -> Any:
        """Get underlying DuckDB connection."""
        return self.conn

    @classmethod
    def from_url(cls, url: str) -> "MotherDuckAdapter":
        """Create adapter from connection URL.

        URL format: duckdb://md:database_name or duckdb://md:
        Examples:
            - duckdb://md:my_db
            - duckdb://md: (uses default database)

        Args:
            url: Connection URL

        Returns:
            MotherDuckAdapter instance
        """
        if not url.startswith("duckdb://md:"):
            raise ValueError(
                f"Invalid MotherDuck URL: {redact_url(url)} (expected format: duckdb://md:database_name)"
            )

        parsed = urlparse(url)
        # Strip query parameters from the database portion so ?motherduck_token=...
        # never becomes part of self.database.
        raw_after_scheme = url[len("duckdb://") :]
        conn_part = raw_after_scheme.split("?", 1)[0].split("#", 1)[0]

        if conn_part in ("md:", "md"):
            database = "my_db"
        else:
            database = unquote(conn_part[3:]) or "my_db"

        query = parse_qs(parsed.query)
        token = query.get("motherduck_token", [None])[-1]

        return cls(database=database, token=token)
