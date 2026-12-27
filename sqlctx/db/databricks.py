"""Databricks/Spark SQL database adapter."""

from contextlib import closing, contextmanager
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from sqlctx.db._deadline import cancel_after, submission_budget
from sqlctx.db.base import (
    BaseDatabaseAdapter,
    redact_url,
    rows_to_arrow_reader,
    validate_identifier,
    validate_query_history_params,
)


def _filter_describe_columns(rows: list[tuple]) -> list[dict]:
    """Extract column definitions from Databricks/Spark DESCRIBE output.

    DESCRIBE appends blank rows and `#`-prefixed metadata sections
    (e.g. `# Partition Information`, `# Detailed Table Information`)
    after the table columns.
    """
    columns: list[dict] = []
    for row in rows:
        if not row or len(row) < 2:
            break
        col_name = str(row[0]).strip() if row[0] is not None else ""
        if not col_name or (
            not str(row[1] or "").strip()
            and col_name
            in {
                "# Partition Information",
                "# Detailed Table Information",
                "# Metadata Columns",
                "# Clustering Information",
            }
        ):
            break
        columns.append({"column_name": row[0], "data_type": row[1]})
    return columns


class DatabricksResult:
    """Wrapper for Databricks cursor to match DuckDB result API."""

    def __init__(self, cursor):
        """Initialize Databricks result wrapper.

        Args:
            cursor: Databricks cursor object
        """
        self.cursor = cursor
        self._description = cursor.description

    def fetchone(self) -> tuple | None:
        """Fetch one row from the result."""
        return self.cursor.fetchone()

    def fetchall(self) -> list[tuple]:
        """Fetch all remaining rows."""
        return self.cursor.fetchall()

    def close(self) -> None:
        """Close the underlying cursor if supported."""
        close_fn = getattr(self.cursor, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    def fetch_record_batch(self) -> Any:
        """Convert result to PyArrow RecordBatchReader.

        Uses native Arrow fetching when available for better performance.
        Falls back to row-by-row conversion when Arrow support is unavailable.
        """
        import pyarrow as pa

        # Try native Arrow fetching first (databricks-sql-connector supports this)
        try:
            arrow_table = self.cursor.fetchall_arrow()
        except (AttributeError, NotImplementedError):
            # Fallback for connections without native Arrow support
            rows = self.cursor.fetchall()
            return rows_to_arrow_reader(rows, self._description)

        if arrow_table is None:
            return rows_to_arrow_reader([], self._description)
        if arrow_table.num_rows == 0:
            return pa.RecordBatchReader.from_batches(arrow_table.schema, [])
        return pa.RecordBatchReader.from_batches(arrow_table.schema, arrow_table.to_batches())

    @property
    def description(self):
        """Get column descriptions."""
        return self._description


class DatabricksAdapter(BaseDatabaseAdapter):
    """Databricks/Spark SQL database adapter.

    Example:
        >>> adapter = DatabricksAdapter(
        ...     server_hostname="your-workspace.cloud.databricks.com",
        ...     http_path="/sql/1.0/warehouses/abc123",
        ...     access_token="dapi..."
        ... )
        >>> result = adapter.execute("SELECT * FROM table")
    """

    def __init__(
        self,
        server_hostname: str,
        http_path: str,
        access_token: str | None = None,
        catalog: str | None = None,
        schema: str | None = None,
        **kwargs,
    ):
        """Initialize Databricks adapter.

        Args:
            server_hostname: Databricks workspace hostname
            http_path: SQL warehouse HTTP path
            access_token: Personal access token or service principal token
            catalog: Unity Catalog name (optional)
            schema: Schema/database name (optional)
            **kwargs: Additional arguments passed to databricks.sql.connect
        """
        try:
            from databricks import sql
        except ImportError as e:
            raise ImportError(
                "Databricks support requires databricks-sql-connector. "
                "Install with: pip install 'sqlctx[databricks] @ git+https://github.com/sidequery/sqlctx' or pip install databricks-sql-connector"
            ) from e

        # Build connection params
        conn_params = {
            "server_hostname": server_hostname,
            "http_path": http_path,
        }

        if access_token:
            conn_params["access_token"] = access_token

        if catalog:
            conn_params["catalog"] = catalog

        if schema:
            conn_params["schema"] = schema

        # Merge with additional kwargs
        conn_params.update(kwargs)

        self.conn = sql.connect(**conn_params)
        self.catalog = catalog
        self.schema = schema

    def execute(self, sql: str) -> DatabricksResult:
        """Execute SQL query."""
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
            return DatabricksResult(cursor)

    @contextmanager
    def bounded_execution(self, sql: str, timeout_seconds: float):
        with (
            self._connection_lock(),
            closing(self.conn.cursor()) as cursor,
            cancel_after(submission_budget(timeout_seconds), cursor.cancel),
        ):
            cursor.execute(sql)
            yield DatabricksResult(cursor)

    def executemany(self, sql: str, params: list) -> DatabricksResult:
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
            return DatabricksResult(cursor)

    def fetchone(self, result: DatabricksResult) -> tuple | None:
        """Fetch one row from result."""
        return result.fetchone()

    def fetch_record_batch(self, result: DatabricksResult) -> Any:
        """Fetch result as PyArrow RecordBatchReader."""
        return result.fetch_record_batch()

    def get_tables(self) -> list[dict]:
        """List all tables in the catalog/schema."""
        catalog = getattr(self, "catalog", None)
        if catalog and self.schema:
            validate_identifier(catalog, "catalog")
            validate_identifier(self.schema, "schema")
            sql = f"SHOW TABLES IN {catalog}.{self.schema}"
        elif self.schema:
            # Validate schema to prevent SQL injection
            validate_identifier(self.schema, "schema")
            sql = f"SHOW TABLES IN {self.schema}"
        elif catalog:
            # Unity Catalog: SHOW TABLES IN expects a schema, not a bare catalog.
            validate_identifier(catalog, "catalog")
            sql = (
                f"SELECT table_schema, table_name "
                f"FROM {catalog}.information_schema.tables "
                f"WHERE table_schema != 'information_schema'"
            )
        else:
            sql = "SHOW TABLES"

        with self._connection_lock():
            result = self.execute(sql)
            try:
                rows = result.fetchall()
            finally:
                close_fn = getattr(result, "close", None)
                if callable(close_fn):
                    close_fn()
        return [{"table_name": row[1], "schema": row[0]} for row in rows]

    def get_columns(self, table_name: str, schema: str | None = None) -> list[dict]:
        """Get column information for a table."""
        # Validate identifiers to prevent SQL injection
        validate_identifier(table_name, "table name")
        catalog = getattr(self, "catalog", None)
        schema = schema or self.schema
        if catalog:
            validate_identifier(catalog, "catalog")
        if schema:
            validate_identifier(schema, "schema")

        if catalog and schema:
            table_ref = f"{catalog}.{schema}.{table_name}"
        elif schema:
            table_ref = f"{schema}.{table_name}"
        else:
            table_ref = table_name

        sql = f"DESCRIBE {table_ref}"
        with self._connection_lock():
            result = self.execute(sql)
            try:
                rows = result.fetchall()
            finally:
                close_fn = getattr(result, "close", None)
                if callable(close_fn):
                    close_fn()
        return _filter_describe_columns(rows)

    def get_query_history(self, days_back: int = 7, limit: int = 1000, *, instrumented_only: bool = True) -> list[str]:
        """Fetch query history from Databricks.

        Queries system.query.history (Unity Catalog) to find queries with sqlctx instrumentation.

        Args:
            days_back: Number of days of history to fetch (default: 7)
            limit: Maximum number of queries to return (default: 1000)
            instrumented_only: Only return queries containing sqlctx instrumentation comments

        Returns:
            List of SQL query strings. By default only sqlctx-instrumented queries are returned.

        Note:
            Requires Unity Catalog and appropriate permissions to query system.query.history
        """
        days_back, limit = validate_query_history_params(days_back, limit)
        instrumentation_filter = "AND statement_text LIKE '%-- sqlctx:%'" if instrumented_only else ""
        sql = f"""
        SELECT statement_text
        FROM system.query.history
        WHERE start_time >= CURRENT_TIMESTAMP() - INTERVAL {days_back} DAYS
          AND execution_status = 'FINISHED'
          AND LOWER(statement_text) NOT LIKE '%system.query.history%'
          {instrumentation_filter}
        ORDER BY start_time DESC
        LIMIT {limit}
        """

        with self._connection_lock():
            result = self.execute(sql)
            try:
                rows = result.fetchall()
            finally:
                close_fn = getattr(result, "close", None)
                if callable(close_fn):
                    close_fn()
        return [row[0] for row in rows if row[0]]

    def close(self) -> None:
        """Close the Databricks connection."""
        with self._connection_lock():
            self.conn.close()

    @property
    def dialect(self) -> str:
        """Return SQL dialect."""
        return "databricks"

    @property
    def raw_connection(self) -> Any:
        """Return raw Databricks connection."""
        return self.conn

    @classmethod
    def from_url(cls, url: str) -> "DatabricksAdapter":
        """Create adapter from connection URL.

        URL format: databricks://token@server-hostname/http-path?catalog=x&schema=y
        or: databricks://token:dapi123@server-hostname/http-path?catalog=x&schema=y
        Example: databricks://dapi123@my-workspace.cloud.databricks.com/sql/1.0/warehouses/abc?catalog=main&schema=default

        Args:
            url: Connection URL

        Returns:
            DatabricksAdapter instance
        """
        if not url.startswith("databricks://"):
            raise ValueError(f"Invalid Databricks URL: {redact_url(url)}")

        parsed = urlparse(url)

        # Parse hostname
        server_hostname = parsed.hostname
        if not server_hostname:
            raise ValueError("Databricks URL must include server hostname")

        # Parse path as http_path (everything after hostname)
        http_path = unquote(parsed.path) if parsed.path else ""

        # Parse token from password (e.g. databricks://token:dapi...@host/path)
        # or fall back to username (databricks://dapi...@host/path).
        if parsed.password is not None:
            access_token = unquote(parsed.password) or None
        elif parsed.username:
            access_token = unquote(parsed.username)
        else:
            access_token = None

        # Parse query parameters for catalog and schema
        params = {}
        if parsed.query:
            params = {k: v[0] if len(v) == 1 else v for k, v in parse_qs(parsed.query).items()}

        catalog = params.pop("catalog", None)
        schema = params.pop("schema", None)

        return cls(
            server_hostname=server_hostname,
            http_path=http_path,
            access_token=access_token,
            catalog=catalog,
            schema=schema,
            **params,
        )
