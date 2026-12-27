"""Base database adapter interface."""

import re
import threading
from abc import ABC, abstractmethod
from typing import Any

# Pattern for valid SQL identifiers: starts with letter or underscore,
# followed by letters, digits, or underscores. Also allows dots for
# qualified names (schema.table). Anchored with \A/\Z so trailing newlines fail.
_IDENTIFIER_PATTERN = re.compile(r"\A[a-zA-Z_][a-zA-Z0-9_]*(\.[a-zA-Z_][a-zA-Z0-9_]*)*\Z")

# Guards lazy creation of each adapter's shared-connection lock so two threads
# calling cursor() concurrently cannot end up with two different locks.
_SHARED_LOCK_INIT_GUARD = threading.Lock()

_SENSITIVE_URL_PARAMS = frozenset(
    {
        "password",
        "pass",
        "pwd",
        "token",
        "access_token",
        "motherduck_token",
        "secret",
        "api_key",
        "apikey",
        "auth",
        "jwt",
        "sig",
        "signature",
        "key",
        "private_key",
        "private_key_file_pwd",
        "client_secret",
    }
)


def redact_url(url: str) -> str:
    """Redact credentials and sensitive query parameters from a database URL for error messages."""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return "<redacted-url>"
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, hostpart = netloc.rsplit("@", 1)
        if ":" in userinfo:
            user, _ = userinfo.split(":", 1)
            netloc = f"{user}:***@{hostpart}"
        else:
            netloc = f"***@{hostpart}"
    query = parts.query
    if query:
        redacted_pairs = [
            (k, "***" if k.lower() in _SENSITIVE_URL_PARAMS else v) for k, v in parse_qsl(query, keep_blank_values=True)
        ]
        query = urlencode(redacted_pairs)
    return urlunsplit((parts.scheme, netloc, parts.path, query, ""))


def rows_to_arrow_reader(rows: list[tuple] | list[Any], description: Any) -> Any:
    """Build a PyArrow RecordBatchReader positionally, preserving duplicate columns and exotic types.

    - Handles ``description is None`` (e.g. DDL/DML statements with no result set).
    - Preserves duplicate column names via ``pa.Table.from_arrays(arrays, names=...)``.
    - Falls back to string arrays per column when values contain types PyArrow cannot
      infer directly (e.g. UUID, IP address, psycopg Range, mixed types, or Decimal('NaN')).
    """
    import pyarrow as pa

    if not description:
        return pa.RecordBatchReader.from_batches(pa.schema([]), [])

    col_names: list[str] = []
    for desc in description:
        if isinstance(desc, str):
            col_names.append(desc)
        elif hasattr(desc, "name"):
            col_names.append(str(desc.name))
        else:
            col_names.append(str(desc[0]))

    if not rows:
        schema = pa.schema([(name, pa.string()) for name in col_names])
        return pa.RecordBatchReader.from_batches(schema, [])

    arrays = []
    for idx in range(len(col_names)):
        col_values = [row[idx] for row in rows]
        try:
            arrays.append(pa.array(col_values))
        except (pa.ArrowInvalid, pa.ArrowTypeError, pa.ArrowNotImplementedError, TypeError, ValueError, OverflowError):
            arrays.append(pa.array([None if v is None else str(v) for v in col_values], type=pa.string()))

    table = pa.Table.from_arrays(arrays, names=col_names)
    return pa.RecordBatchReader.from_batches(table.schema, table.to_batches())


def validate_identifier(value: str, name: str = "identifier") -> str:
    """Validate that a value is a safe SQL identifier.

    Prevents SQL injection by ensuring identifiers only contain safe characters.
    Allows: letters, digits, underscores, and dots (for qualified names).
    Must start with a letter or underscore.

    Args:
        value: The identifier value to validate
        name: Human-readable name for error messages (e.g., "table name", "schema")

    Returns:
        The validated identifier (unchanged if valid)

    Raises:
        ValueError: If the identifier contains invalid characters
    """
    if not value:
        raise ValueError(f"Invalid {name}: cannot be empty")

    if not _IDENTIFIER_PATTERN.match(value):
        raise ValueError(
            f"Invalid {name}: '{value}'. "
            f"Identifiers must start with a letter or underscore and contain only "
            f"letters, digits, underscores, and dots."
        )

    return value


def _coerce_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")

    if isinstance(value, int):
        coerced = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{name} must be a positive integer")
        try:
            coerced = int(stripped, 10)
        except ValueError:
            raise ValueError(f"{name} must be a positive integer")
    else:
        raise ValueError(f"{name} must be a positive integer")

    if coerced < 1:
        raise ValueError(f"{name} must be a positive integer")
    return coerced


def validate_query_history_params(
    days_back: int,
    limit: int,
    *,
    max_days_back: int = 365,
    max_limit: int = 10_000,
) -> tuple[int, int]:
    """Validate query-history lookback and row limit values for SQL interpolation."""
    days_back_int = _coerce_positive_int(days_back, "days_back")
    limit_int = _coerce_positive_int(limit, "limit")

    if days_back_int > max_days_back:
        raise ValueError(f"days_back must be <= {max_days_back}")
    if limit_int > max_limit:
        raise ValueError(f"limit must be <= {max_limit}")

    return days_back_int, limit_int


class _MaterializedResult:
    """A fully-materialized query result served entirely from memory.

    Produced by :class:`_SerializedCursor` so that ALL shared-connection access (execute
    plus the fetch/drain) happens while the lock is held; downstream consumers then read
    from the in-memory Arrow table and never touch the shared connection concurrently.
    """

    __slots__ = ("_table", "_columns", "_pos")

    def __init__(self, table: Any):
        self._table = table
        self._columns: list[list[Any]] | None = None
        self._pos = 0

    def fetch_record_batch(self) -> Any:
        """Return a RecordBatchReader over the materialized table (no connection access).

        ``result_to_record_batch_reader`` prefers this no-arg method over the adapter path.
        """
        return self._table.to_reader()

    @property
    def description(self):
        return [(name,) for name in self._table.column_names]

    def _ensure_columns(self) -> list[list[Any]]:
        if self._columns is None:
            # Extract positionally per column so duplicate column names are never collapsed.
            self._columns = [self._table.column(i).to_pylist() for i in range(self._table.num_columns)]
        return self._columns

    def fetchone(self) -> tuple | None:
        if self._pos >= self._table.num_rows:
            return None
        cols = self._ensure_columns()
        idx = self._pos
        self._pos += 1
        return tuple(col[idx] for col in cols)

    def fetchall(self) -> list[tuple]:
        if self._pos >= self._table.num_rows:
            return []
        cols = self._ensure_columns()
        start = self._pos
        self._pos = self._table.num_rows
        return [tuple(col[i] for col in cols) for i in range(start, self._table.num_rows)]

    def close(self) -> None:
        """No-op: data is already materialized in memory."""
        return None


class _SerializedCursor:
    """Fallback cursor that guards the shared adapter connection with a lock.

    Adapters that do not expose an independent concurrent handle fall back to this
    wrapper. It preserves the pre-existing serialized single-connection behavior: the
    query AND its full result materialization run under a per-adapter lock, so callers
    that switch to ``adapter.cursor()`` for concurrency cannot interleave fetches on a
    driver that does not support concurrent handles. The result is returned already
    materialized so no connection access happens after the lock is released.
    """

    def __init__(self, adapter: "BaseDatabaseAdapter", lock: Any):
        self._adapter = adapter
        self._lock = lock

    def _close_result(self, result: Any) -> None:
        # Some drivers (notably MotherDuck) return the connection itself.
        close = getattr(result, "close", None)
        if callable(close) and result is not getattr(self._adapter, "raw_connection", None):
            close()

    def execute(self, sql: str) -> Any:
        """Execute SQL and fully materialize the result under the shared-connection lock."""
        with self._lock:
            result = self._adapter.execute(sql)
            try:
                # Drain to an in-memory Arrow table WHILE the lock is held so a concurrent
                # request's execute cannot interleave with this result's fetch on the shared
                # connection (which would corrupt driver state / stale the cursor).
                reader = self._adapter.fetch_record_batch(result)
                table = reader.read_all()
            finally:
                self._close_result(result)
        return _MaterializedResult(table)

    def execute_bounded(self, sql: str) -> Any:
        """Transport-only bounded drain; ordinary library execution is unchanged."""
        from contextlib import nullcontext

        from sqlctx.server.common import bounded_table, remaining_execution_time

        remaining = remaining_execution_time()
        if not self._lock.acquire(timeout=remaining if remaining is not None else -1):
            raise ValueError("Query exceeded server execution deadline")
        try:
            # Recheck after waiting so a timed-out client never leaves queued
            # work that starts when the previous statement eventually returns.
            remaining = remaining_execution_time()
            bounded = getattr(self._adapter, "bounded_execution", None)
            use_bounded = remaining is not None and callable(bounded)
            execution = bounded(sql, remaining) if use_bounded else nullcontext(self._adapter.execute(sql))
            with execution as result:
                try:
                    remaining_execution_time()
                    reader = self._adapter.fetch_record_batch(result)
                    return _MaterializedResult(bounded_table(reader))
                finally:
                    if not use_bounded:
                        self._close_result(result)
        finally:
            self._lock.release()

    def fetch_record_batch(self, result: Any) -> Any:
        """Return a RecordBatchReader; results from ``execute`` are already materialized."""
        if isinstance(result, _MaterializedResult):
            return result.fetch_record_batch()
        return self._adapter.fetch_record_batch(result)

    def fetchone(self, result: Any) -> tuple | None:
        if isinstance(result, _MaterializedResult):
            return result.fetchone()
        return self._adapter.fetchone(result)

    def close(self) -> None:
        """No-op: the shared connection is owned by the adapter, not the cursor."""
        return None


class BaseDatabaseAdapter(ABC):
    """Abstract base class for database adapters.

    Adapters provide a unified interface for different database backends,
    allowing sqlctx to work with DuckDB, PostgreSQL, and other databases.
    """

    def _connection_lock(self) -> threading.RLock:
        """Return a reentrant lock guarding this adapter's shared connection."""
        lock = getattr(self, "_shared_connection_lock", None)
        if lock is None:
            # Double-checked under a global init guard so concurrent first calls
            # settle on a single lock instance for this adapter.
            with _SHARED_LOCK_INIT_GUARD:
                lock = getattr(self, "_shared_connection_lock", None)
                if lock is None:
                    lock = threading.RLock()
                    # Store so all direct calls and fallback cursors share one lock.
                    self._shared_connection_lock = lock
        return lock

    def cursor(self) -> Any:
        """Return a per-call handle for executing a query.

        The returned object exposes ``execute(sql)`` returning a result object
        compatible with :meth:`fetch_record_batch` / :meth:`fetchone`.

        The default implementation returns a wrapper that serializes execution
        on the shared connection behind a per-adapter lock, matching the
        historical single-connection behavior. Adapters whose driver supports
        independent concurrent handles (e.g. DuckDB via ``conn.cursor()``)
        override this to return a truly independent cursor so concurrent reads
        do not serialize.
        """
        return _SerializedCursor(self, BaseDatabaseAdapter._connection_lock(self))

    @abstractmethod
    def execute(self, sql: str) -> Any:
        """Execute SQL and return result object.

        Args:
            sql: SQL query to execute

        Returns:
            Database-specific result object
        """
        raise NotImplementedError

    @abstractmethod
    def executemany(self, sql: str, params: list) -> Any:
        """Execute SQL with multiple parameter sets.

        Args:
            sql: SQL query with placeholders
            params: List of parameter tuples

        Returns:
            Database-specific result object
        """
        raise NotImplementedError

    @abstractmethod
    def fetchone(self, result: Any) -> tuple | None:
        """Fetch one row from result.

        Args:
            result: Result object from execute()

        Returns:
            Single row tuple or None
        """
        raise NotImplementedError

    @abstractmethod
    def fetch_record_batch(self, result: Any) -> Any:
        """Fetch result as Arrow RecordBatch for server.

        Args:
            result: Result object from execute()

        Returns:
            PyArrow RecordBatchReader or similar
        """
        raise NotImplementedError

    @abstractmethod
    def get_tables(self) -> list[dict]:
        """Get list of tables in database.

        Returns:
            List of dicts with 'table_name' and 'schema' keys
        """
        raise NotImplementedError

    @abstractmethod
    def get_columns(self, table_name: str, schema: str | None = None) -> list[dict]:
        """Get columns for a table.

        Args:
            table_name: Name of table
            schema: Schema name (optional)

        Returns:
            List of dicts with 'column_name' and 'data_type' keys
        """
        raise NotImplementedError

    @abstractmethod
    def close(self) -> None:
        """Close database connection."""
        raise NotImplementedError

    @property
    @abstractmethod
    def dialect(self) -> str:
        """Get SQLGlot dialect name.

        Returns:
            Dialect name (e.g., 'duckdb', 'postgres')
        """
        raise NotImplementedError

    @property
    @abstractmethod
    def raw_connection(self) -> Any:
        """Get underlying database connection object.

        Returns:
            Raw connection (DuckDBPyConnection, psycopg.Connection, etc.)
        """
        raise NotImplementedError
