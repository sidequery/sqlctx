"""ClickHouse database adapter."""

import math
from contextlib import contextmanager, nullcontext
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from sqlctx.db._deadline import submission_budget
from sqlctx.db.base import (
    BaseDatabaseAdapter,
    redact_url,
    rows_to_arrow_reader,
    validate_query_history_params,
)


class ClickHouseResult:
    """Wrapper for ClickHouse query result to match DuckDB result API."""

    def __init__(self, result, arrow_table=None):
        """Initialize ClickHouse result wrapper.

        Args:
            result: ClickHouse query result from clickhouse-connect (can be None if arrow_table provided)
            arrow_table: Pre-fetched Arrow table (optional)
        """
        self._result = result
        self._arrow_table = arrow_table
        self._row_index = 0

        # Extract column names from either source
        if arrow_table is not None:
            self._column_names = list(arrow_table.column_names)
        elif result is not None:
            self._column_names = list(result.column_names)
        else:
            self._column_names = []

    def fetchone(self) -> tuple | None:
        """Fetch one row from the result."""
        if self._arrow_table is not None:
            # Convert from Arrow positionally so duplicate column names are preserved.
            if self._row_index >= self._arrow_table.num_rows:
                return None
            row = tuple(
                self._arrow_table.column(i)[self._row_index].as_py() for i in range(self._arrow_table.num_columns)
            )
            self._row_index += 1
            return row

        if self._result is None or self._row_index >= self._result.row_count:
            return None
        row = self._result.result_rows[self._row_index]
        self._row_index += 1
        return row

    def fetchall(self) -> list[tuple]:
        """Fetch all remaining rows."""
        if self._arrow_table is not None:
            remaining = self._arrow_table.slice(self._row_index)
            self._row_index = self._arrow_table.num_rows
            if remaining.num_rows == 0:
                return []
            # Convert positionally so duplicate column names are never collapsed.
            cols = [remaining.column(i).to_pylist() for i in range(remaining.num_columns)]
            return [tuple(col[row_idx] for col in cols) for row_idx in range(remaining.num_rows)]

        if self._result is None:
            return []
        remaining = self._result.result_rows[self._row_index :]
        self._row_index = self._result.row_count
        return remaining

    def close(self) -> None:
        """Release result resources if supported."""
        close_fn = getattr(self._result, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    def fetch_record_batch(self) -> Any:
        """Convert result to PyArrow RecordBatchReader.

        Uses native Arrow data when available for better performance.
        """
        import pyarrow as pa

        if self._arrow_table is not None:
            # Already have an Arrow table decoded from Parquet
            if self._arrow_table.num_rows == 0:
                return pa.RecordBatchReader.from_batches(self._arrow_table.schema, [])
            return pa.RecordBatchReader.from_batches(self._arrow_table.schema, self._arrow_table.to_batches())

        # Fallback: convert from row-based result positionally
        rows = self._result.result_rows if self._result is not None else []
        description = [(name, None) for name in self._column_names]
        return rows_to_arrow_reader(rows, description)

    @property
    def description(self):
        """Get column descriptions."""
        return [(name, None) for name in self._column_names]


class _ClickHouseCursor:
    """Request handle borrowing the adapter's sessionless HTTP client."""

    def __init__(self, adapter: "ClickHouseAdapter"):
        self._adapter = adapter

    def execute(self, sql: str) -> ClickHouseResult:
        return self._adapter.execute(sql)

    def execute_bounded(self, sql: str) -> ClickHouseResult:
        from sqlctx.server.common import remaining_execution_time

        return self._adapter._execute(sql, timeout_seconds=remaining_execution_time())

    def fetchone(self, result: ClickHouseResult) -> tuple | None:
        return result.fetchone()

    def fetch_record_batch(self, result: ClickHouseResult) -> Any:
        return result.fetch_record_batch()

    def close(self) -> None:
        """The shared client belongs to the adapter, not this request."""


class ClickHouseAdapter(BaseDatabaseAdapter):
    """ClickHouse database adapter.

    Example:
        >>> adapter = ClickHouseAdapter(
        ...     host="localhost",
        ...     port=8123,
        ...     database="default",
        ...     user="default",
        ...     password=""
        ... )
        >>> result = adapter.execute("SELECT * FROM table")
    """

    def __init__(
        self,
        host: str = "localhost",
        port: int = 8123,
        database: str = "default",
        user: str | None = None,
        password: str | None = None,
        secure: bool = False,
        **kwargs,
    ):
        """Initialize ClickHouse adapter.

        Args:
            host: ClickHouse host
            port: ClickHouse HTTP port (default: 8123)
            database: Database name
            user: Username
            password: Password
            secure: Use HTTPS instead of HTTP
            **kwargs: Additional arguments passed to clickhouse_connect.get_client
        """
        try:
            import clickhouse_connect
        except ImportError as e:
            raise ImportError(
                "ClickHouse support requires clickhouse-connect. "
                "Install with: pip install 'sqlctx[clickhouse] @ git+https://github.com/sidequery/sqlctx' or pip install clickhouse-connect"
            ) from e

        # A shared HTTP client supports concurrent queries only without a session.
        # Preserve explicit session configuration for callers who need session state.
        kwargs.setdefault("autogenerate_session_id", False)

        # Build connection params
        self.client = clickhouse_connect.get_client(
            host=host,
            port=port,
            database=database,
            username=user,
            password=password,
            secure=secure,
            **kwargs,
        )
        self.database = database

    def _has_explicit_session(self) -> bool:
        params = getattr(self.client, "params", None)
        return bool(params.get("session_id")) if isinstance(params, dict) else False

    def _session_lock(self):
        return self._connection_lock() if self._has_explicit_session() else nullcontext()

    def cursor(self) -> Any:
        """Borrow a concurrent handle, or serialize an explicitly configured session."""
        if self._has_explicit_session():
            return super().cursor()
        return _ClickHouseCursor(self)

    def execute(self, sql: str) -> ClickHouseResult:
        """Execute once, using Parquet when the client and PyArrow support it."""
        return self._execute(sql)

    def executemany(self, sql: str, params: list) -> ClickHouseResult:
        """Execute parameter sets sequentially and return the last result."""
        if not params:
            try:
                import pyarrow as pa

                return ClickHouseResult(result=None, arrow_table=pa.table({}))
            except ImportError:
                return ClickHouseResult(result=None, arrow_table=None)
        for param_set in params:
            result = self._execute(sql, parameters=param_set)
        return result

    @contextmanager
    def bounded_execution(self, sql: str, timeout_seconds: float):
        yield self._execute(sql, timeout_seconds=timeout_seconds)

    def _execute(self, sql: str, parameters=None, *, timeout_seconds: float | None = None) -> ClickHouseResult:
        from io import BytesIO

        options = {}
        if timeout_seconds is not None:
            budget = max(1, math.ceil(submission_budget(timeout_seconds)))
            client_params = getattr(self.client, "params", None)
            configured = (
                float((client_params or {}).get("max_execution_time") or 0) if isinstance(client_params, dict) else 0.0
            )
            if configured > 0:
                budget = min(budget, configured)
            options["settings"] = {"max_execution_time": budget}

        # Only fall back before submitting SQL: a request or decode failure can
        # occur after a mutation has already committed on the server.
        raw_query = getattr(self.client, "raw_query", None)
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError:
            raw_query = None

        with self._session_lock():
            if raw_query is None:
                if parameters is None:
                    return ClickHouseResult(self.client.query(sql, **options))
                return ClickHouseResult(self.client.query(sql, parameters=parameters, **options))

            data = raw_query(sql, parameters=parameters, fmt="Parquet", **options)
            # Successful commands such as CREATE TABLE AS and INSERT SELECT have
            # no result body. They must not be decoded or submitted a second time.
            table = pq.read_table(BytesIO(data)) if data else pa.table({})
            return ClickHouseResult(result=None, arrow_table=table)

    def fetchone(self, result: ClickHouseResult) -> tuple | None:
        """Fetch one row from result."""
        return result.fetchone()

    def fetch_record_batch(self, result: ClickHouseResult) -> Any:
        """Fetch result as PyArrow RecordBatchReader."""
        return result.fetch_record_batch()

    def get_tables(self) -> list[dict]:
        """List all tables in the database."""
        sql = """
            SELECT name as table_name, database as schema
            FROM system.tables
            WHERE database = %(database)s
                AND engine NOT LIKE '%View%'
        """
        with self._session_lock():
            result = self.client.query(sql, parameters={"database": self.database})
        return [{"table_name": row[0], "schema": row[1]} for row in result.result_rows]

    def get_columns(self, table_name: str, schema: str | None = None) -> list[dict]:
        """Get column information for a table."""
        schema = schema or self.database

        sql = """
            SELECT name as column_name, type as data_type
            FROM system.columns
            WHERE database = %(schema)s
                AND table = %(table)s
        """
        with self._session_lock():
            result = self.client.query(sql, parameters={"schema": schema, "table": table_name})
        return [{"column_name": row[0], "data_type": row[1]} for row in result.result_rows]

    def get_query_history(self, days_back: int = 7, limit: int = 1000, *, instrumented_only: bool = True) -> list[str]:
        """Fetch query history from ClickHouse.

        Queries system.query_log to find queries with sqlctx instrumentation.

        Args:
            days_back: Number of days of history to fetch (default: 7)
            limit: Maximum number of queries to return (default: 1000)
            instrumented_only: Only return queries containing sqlctx instrumentation comments

        Returns:
            List of SQL query strings. By default only sqlctx-instrumented queries are returned.
        """
        days_back, limit = validate_query_history_params(days_back, limit)
        instrumentation_filter = "AND query LIKE '%-- sqlctx:%'" if instrumented_only else ""
        sql = f"""
        SELECT query
        FROM system.query_log
        WHERE event_time >= now() - INTERVAL {days_back} DAY
          AND type = 'QueryFinish'
          AND is_initial_query = 1
          AND exception = ''
          AND lower(query) NOT LIKE '%system.query_log%'
          {instrumentation_filter}
        ORDER BY event_time DESC
        LIMIT {limit}
        """

        with self._session_lock():
            result = self.client.query(sql)
        return [row[0] for row in result.result_rows if row[0]]

    def close(self) -> None:
        """Close the ClickHouse client."""
        with self._session_lock():
            self.client.close()

    @property
    def dialect(self) -> str:
        """Return SQL dialect."""
        return "clickhouse"

    @property
    def raw_connection(self) -> Any:
        """Return raw ClickHouse client."""
        return self.client

    @classmethod
    def from_url(cls, url: str) -> "ClickHouseAdapter":
        """Create adapter from connection URL.

        URL format: clickhouse://user:password@host:port/database
        or: clickhouse://host/database  (default user/password)

        Args:
            url: Connection URL

        Returns:
            ClickHouseAdapter instance
        """
        if not url.startswith("clickhouse://"):
            raise ValueError(f"Invalid ClickHouse URL: {redact_url(url)}")

        parsed = urlparse(url)

        # Parse path: /database
        database = unquote(parsed.path.lstrip("/")) if parsed.path else "default"
        if not database:
            database = "default"

        # Parse query parameters
        params = {}
        if parsed.query:
            params = {k: v[0] if len(v) == 1 else v for k, v in parse_qs(parsed.query).items()}

        # Check for secure parameter (handle duplicate ?secure= values gracefully)
        raw_secure = params.pop("secure", "false")
        if isinstance(raw_secure, list):
            raw_secure = raw_secure[-1]
        secure = str(raw_secure).lower() in ("true", "1", "yes")

        return cls(
            host=parsed.hostname or "localhost",
            port=parsed.port or 8123,
            database=database,
            user=unquote(parsed.username) if parsed.username else "default",
            password=unquote(parsed.password) if parsed.password else "",
            secure=secure,
            **params,
        )
