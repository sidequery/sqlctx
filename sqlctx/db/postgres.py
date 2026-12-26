"""PostgreSQL database adapter."""

from contextlib import contextmanager
from math import ceil
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from sqlctx.db._deadline import cancel_after, submission_budget
from sqlctx.db.base import (
    BaseDatabaseAdapter,
    redact_url,
    rows_to_arrow_reader,
    validate_identifier,
)


class PostgresResult:
    """Wrapper for PostgreSQL cursor to match DuckDB result API."""

    def __init__(self, cursor):
        """Initialize result wrapper.

        Args:
            cursor: psycopg cursor object
        """
        self.cursor = cursor
        self._description = cursor.description

    def fetchone(self) -> tuple | None:
        """Fetch one row."""
        return self.cursor.fetchone()

    def fetchall(self) -> list[tuple]:
        """Fetch all rows."""
        return self.cursor.fetchall()

    def close(self) -> None:
        """Close underlying cursor."""
        close_fn = getattr(self.cursor, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    @property
    def description(self):
        """Get column descriptions."""
        return self._description

    def fetch_record_batch(self) -> Any:
        """Fetch result as Arrow RecordBatch."""
        try:
            import pyarrow  # noqa: F401
        except ImportError:
            raise ImportError("PyArrow is required for Arrow support. Install with: pip install pyarrow")

        rows = self.cursor.fetchall()
        return rows_to_arrow_reader(rows, self._description)


class PostgreSQLAdapter(BaseDatabaseAdapter):
    """PostgreSQL database adapter.

    Uses psycopg3 for connection management.

    Note:
        psycopg3 does not have native Arrow support, so fetch_record_batch()
        materializes rows to Python and then converts to Arrow. For better
        performance with large datasets, consider using the ADBC adapter
        with the PostgreSQL driver::

            from sqlctx.db.adbc import ADBCAdapter
            adapter = ADBCAdapter("postgresql", uri="postgresql://localhost/mydb")

        Or use the connection URL: ``adbc://postgresql/postgresql://localhost/mydb``

        ADBC provides native Arrow support with zero-copy data transfer.
    """

    def __init__(
        self,
        host: str = "localhost",
        port: int = 5432,
        database: str = "postgres",
        user: str | None = None,
        password: str | None = None,
        **kwargs,
    ):
        """Initialize PostgreSQL adapter.

        Args:
            host: Database host
            port: Database port
            database: Database name
            user: Username
            password: Password
            **kwargs: Additional psycopg connection parameters
        """
        try:
            import psycopg
        except ImportError:
            raise ImportError(
                "psycopg is required for PostgreSQL support. "
                "Install with: pip install 'sqlctx[postgres] @ git+https://github.com/sidequery/sqlctx' or pip install psycopg[binary]"
            )

        # Pass connection parameters as explicit keyword arguments so special
        # characters (spaces, quotes, backslashes) in passwords or database names
        # can never inject libpq conninfo parameters.
        connect_kwargs: dict[str, Any] = {
            "host": host,
            "port": port,
            "dbname": database,
        }
        if user is not None:
            connect_kwargs["user"] = user
        if password is not None:
            connect_kwargs["password"] = password
        connect_kwargs.update(kwargs)

        self.conn = psycopg.connect(**connect_kwargs)
        self.conn.autocommit = True  # Auto-commit for ease of use

    def execute(self, sql: str) -> PostgresResult:
        """Execute SQL and return wrapped cursor."""
        with self._connection_lock():
            cursor = self.conn.cursor()
            try:
                cursor.execute(sql)
            except BaseException:
                close_fn = getattr(cursor, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
                raise
            return PostgresResult(cursor)

    @contextmanager
    def bounded_execution(self, sql: str, timeout_seconds: float):
        """Limit the statement on the server and cancel on local deadline."""
        with self._connection_lock(), self.conn.transaction(), self.conn.cursor() as cursor:
            cursor.execute("select setting::int from pg_settings where name = 'statement_timeout'")
            previous = cursor.fetchone()[0]
            budget = submission_budget(timeout_seconds)
            milliseconds = min(2_147_483_647, max(1, ceil(budget * 1000)))
            change = not previous or previous > milliseconds
            if change:
                cursor.execute("select set_config('statement_timeout', %s, true)", (str(milliseconds),))
            remaining = submission_budget(timeout_seconds)
            cancel_fn = getattr(self.conn, "cancel", None)
            with cancel_after(remaining, cancel_fn if callable(cancel_fn) else None):
                cursor.execute(sql)
                yield PostgresResult(cursor)
            # A savepoint release leaves local settings in an outer transaction.
            # On error the transaction context rolls back the change for us.
            if change:
                cursor.execute("select set_config('statement_timeout', %s, true)", (str(previous),))

    def executemany(self, sql: str, params: list) -> PostgresResult:
        """Execute SQL with multiple parameter sets."""
        with self._connection_lock():
            cursor = self.conn.cursor()
            try:
                cursor.executemany(sql, params)
            except BaseException:
                close_fn = getattr(cursor, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
                raise
            return PostgresResult(cursor)

    def fetchone(self, result: PostgresResult) -> tuple | None:
        """Fetch one row from result."""
        return result.fetchone()

    def fetch_record_batch(self, result: PostgresResult) -> Any:
        """Fetch result as Arrow RecordBatch."""
        return result.fetch_record_batch()

    def get_tables(self) -> list[dict]:
        """Get list of tables in database."""
        with self._connection_lock():
            result = self.execute(
                """
                SELECT table_name, table_schema as schema
                FROM information_schema.tables
                WHERE table_schema NOT IN ('information_schema', 'pg_catalog')
                    AND table_type = 'BASE TABLE'
            """
            )
            try:
                rows = result.fetchall()
            finally:
                result.close()
        return [{"table_name": row[0], "schema": row[1]} for row in rows]

    def get_columns(self, table_name: str, schema: str | None = None) -> list[dict]:
        """Get columns for a table."""
        # Validate identifiers to prevent SQL injection
        validate_identifier(table_name, "table name")
        if schema:
            validate_identifier(schema, "schema")

        schema_filter = f"AND table_schema = '{schema}'" if schema else ""
        with self._connection_lock():
            result = self.execute(
                f"""
                SELECT column_name, data_type
                FROM information_schema.columns
                WHERE table_name = '{table_name}' {schema_filter}
            """
            )
            try:
                rows = result.fetchall()
            finally:
                result.close()
        return [{"column_name": row[0], "data_type": row[1]} for row in rows]

    def close(self) -> None:
        """Close database connection."""
        with self._connection_lock():
            self.conn.close()

    @property
    def dialect(self) -> str:
        """Get SQLGlot dialect name."""
        return "postgres"

    @property
    def raw_connection(self) -> Any:
        """Get underlying psycopg connection."""
        return self.conn

    @classmethod
    def from_url(cls, url: str) -> "PostgreSQLAdapter":
        """Create adapter from connection URL.

        Args:
            url: Connection URL (e.g., "postgres://user:pass@localhost:5432/dbname")

        Returns:
            PostgreSQLAdapter instance
        """
        if not url.startswith(("postgres://", "postgresql://")):
            raise ValueError(f"Invalid PostgreSQL URL: {redact_url(url)}")

        parsed = urlparse(url)

        # Parse query parameters
        params = {}
        if parsed.query:
            params = {k: v[0] if len(v) == 1 else v for k, v in parse_qs(parsed.query).items()}

        database = unquote(parsed.path.lstrip("/")) if parsed.path else "postgres"

        return cls(
            host=parsed.hostname or "localhost",
            port=parsed.port or 5432,
            database=database,
            user=unquote(parsed.username) if parsed.username is not None else None,
            password=unquote(parsed.password) if parsed.password is not None else None,
            **params,
        )
