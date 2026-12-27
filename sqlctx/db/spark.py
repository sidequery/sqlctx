"""Spark SQL database adapter using PyHive."""

from contextlib import closing, contextmanager
from time import monotonic, sleep
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from sqlctx.db._deadline import submission_budget
from sqlctx.db.base import (
    BaseDatabaseAdapter,
    redact_url,
    rows_to_arrow_reader,
    validate_identifier,
)


def _filter_describe_columns(rows: list[tuple]) -> list[dict]:
    """Extract column definitions from Spark/Hive DESCRIBE output.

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


class SparkResult:
    """Wrapper for PyHive cursor to match DuckDB result API."""

    def __init__(self, cursor):
        """Initialize Spark result wrapper.

        Args:
            cursor: PyHive cursor object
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
        """Convert result to PyArrow RecordBatchReader."""
        rows = self.cursor.fetchall()
        return rows_to_arrow_reader(rows, self._description)

    @property
    def description(self):
        """Get column descriptions."""
        return self._description


class SparkAdapter(BaseDatabaseAdapter):
    """Spark SQL database adapter using PyHive for Thrift server connections.

    Note:
        PyHive connects via the Thrift protocol and does not support native Arrow
        data transfer. fetch_record_batch() materializes rows to Python and then
        converts to Arrow. For Arrow optimization with Spark, consider:

        1. **Spark Connect (Spark 3.4+)**: Use the databricks-sql-connector or
           Spark Connect client which supports Arrow natively.
        2. **Direct PySpark**: Use PySpark's DataFrame API with Arrow optimization
           enabled via ``spark.sql.execution.arrow.pyspark.enabled``.

        This adapter is best suited for light queries against remote Spark clusters
        where the Thrift interface is the primary connection method.

    Example:
        >>> adapter = SparkAdapter(
        ...     host="localhost",
        ...     port=10000,
        ...     database="default"
        ... )
        >>> result = adapter.execute("SELECT * FROM table")
    """

    def __init__(
        self,
        host: str = "localhost",
        port: int = 10000,
        database: str = "default",
        username: str | None = None,
        password: str | None = None,
        **kwargs,
    ):
        """Initialize Spark adapter.

        Args:
            host: Spark Thrift server hostname
            port: Thrift server port (default: 10000)
            database: Database name (default: "default")
            username: Username (optional)
            password: Password (optional)
            **kwargs: Additional arguments passed to pyhive.hive.connect
        """
        try:
            from pyhive import hive
        except ImportError as e:
            raise ImportError(
                "Spark support requires PyHive. "
                "Install with: pip install 'sqlctx[spark] @ git+https://github.com/sidequery/sqlctx' or pip install 'PyHive[hive]'"
            ) from e

        # Build connection params
        conn_params = {
            "host": host,
            "port": port,
            "database": database,
        }

        if username:
            conn_params["username"] = username
        if password:
            conn_params["password"] = password

        # Merge with additional kwargs
        conn_params.update(kwargs)

        self.conn = hive.connect(**conn_params)
        self.database = database

    def execute(self, sql: str) -> SparkResult:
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
            return SparkResult(cursor)

    @contextmanager
    def bounded_execution(self, sql: str, timeout_seconds: float):
        # Thrift has one transport. Cancel on the same thread between polls,
        # never from a timer that might interleave two RPCs on that transport.
        from TCLIService.ttypes import TOperationState

        with self._connection_lock(), closing(self.conn.cursor()) as cursor:
            deadline = monotonic() + submission_budget(timeout_seconds)
            cursor.execute(sql, async_=True)
            finished = False
            try:
                while True:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise ValueError("Query exceeded server execution deadline")
                    status = cursor.poll()
                    if status.operationState == TOperationState.FINISHED_STATE:
                        finished = True
                        break
                    if status.operationState not in (
                        TOperationState.INITIALIZED_STATE,
                        TOperationState.PENDING_STATE,
                        TOperationState.RUNNING_STATE,
                    ):
                        finished = True
                        raise RuntimeError(status.errorMessage or "Spark query did not complete")
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise ValueError("Query exceeded server execution deadline")
                    sleep(min(0.05, remaining))
                yield SparkResult(cursor)
            finally:
                if not finished:
                    cancel_fn = getattr(cursor, "cancel", None)
                    if callable(cancel_fn):
                        try:
                            cancel_fn()
                        except Exception:
                            pass

    def executemany(self, sql: str, params: list) -> SparkResult:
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
            return SparkResult(cursor)

    def fetchone(self, result: SparkResult) -> tuple | None:
        """Fetch one row from result."""
        return result.fetchone()

    def fetch_record_batch(self, result: SparkResult) -> Any:
        """Fetch result as PyArrow RecordBatchReader."""
        return result.fetch_record_batch()

    def get_tables(self) -> list[dict]:
        """List all tables in the database."""
        # Validate database to prevent SQL injection
        validate_identifier(self.database, "database")
        sql = f"SHOW TABLES IN {self.database}"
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
        schema = schema or self.database
        if schema:
            validate_identifier(schema, "schema")

        table_ref = f"{schema}.{table_name}" if schema else table_name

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

    def close(self) -> None:
        """Close the Spark connection."""
        with self._connection_lock():
            self.conn.close()

    @property
    def dialect(self) -> str:
        """Return SQL dialect."""
        return "spark"

    @property
    def raw_connection(self) -> Any:
        """Return raw PyHive connection."""
        return self.conn

    @classmethod
    def from_url(cls, url: str) -> "SparkAdapter":
        """Create adapter from connection URL.

        URL format: spark://host:port/database
        Example: spark://localhost:10000/default

        Args:
            url: Connection URL

        Returns:
            SparkAdapter instance
        """
        if not url.startswith("spark://"):
            raise ValueError(f"Invalid Spark URL: {redact_url(url)}")

        parsed = urlparse(url)

        # Parse hostname and port
        host = parsed.hostname or "localhost"
        port = parsed.port or 10000

        # Parse database from path
        database = unquote(parsed.path.lstrip("/")) if parsed.path else "default"
        if not database:
            database = "default"

        # Parse username
        username = unquote(parsed.username) if parsed.username else None
        password = unquote(parsed.password) if parsed.password else None

        # Parse query parameters
        params = {}
        if parsed.query:
            params = {k: v[0] if len(v) == 1 else v for k, v in parse_qs(parsed.query).items()}

        return cls(
            host=host,
            port=port,
            database=database,
            username=username,
            password=password,
            **params,
        )
