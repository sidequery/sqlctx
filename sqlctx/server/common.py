"""Shared helpers for server-facing sqlctx interfaces."""

from __future__ import annotations

import base64
import threading
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from time import monotonic
from typing import Any

from sqlctx.db.base import BaseDatabaseAdapter

ARROW_STREAM_MEDIA_TYPE = "application/vnd.apache.arrow.stream"


def to_json_compatible(value: Any) -> Any:
    """Convert values to JSON-safe Python types."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.isoformat()
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, tuple):
        return [to_json_compatible(item) for item in value]
    if isinstance(value, list):
        return [to_json_compatible(item) for item in value]
    if isinstance(value, dict):
        return {key: to_json_compatible(item) for key, item in value.items()}
    return value


def native_server_module(layer: Any) -> Any:
    """An explicit layer takes precedence over the default for standalone calls."""
    if hasattr(layer, "_native_active"):
        return layer._rust_module if layer._native_active else None

    from sqlctx.runtime import current_authoring_engine

    engine = current_authoring_engine()
    if engine == "python":
        return None
    from sqlctx.rust_bridge import get_rust_module
    from sqlctx.semantic_handoff import RustBackendUnavailableError

    try:
        module = get_rust_module()
    except RustBackendUnavailableError:
        if engine == "rust":
            raise
        return None
    if engine == "auto" and not callable(getattr(module, "inspect_transport_sql", None)):
        return None
    return module


def validate_filter_expression(filter_str: str, dialect: str | None = None, *, layer=None) -> None:
    """Validate a filter string to prevent SQL injection."""
    native = native_server_module(layer)
    if native is not None:
        native.validate_server_filter(filter_str, dialect or "duckdb")
        return

    import sqlglot
    from sqlglot.errors import SqlglotError

    from sqlctx.sql.fragment import parse_query_fragment

    try:
        statements = sqlglot.parse(f"SELECT 1 WHERE {filter_str}", read=dialect)
    except SqlglotError as exc:
        raise ValueError(f"Invalid filter expression: {filter_str}") from exc
    if len(statements) > 1:
        raise ValueError("Filter contains disallowed SQL: multi-statement input")
    try:
        parse_query_fragment(filter_str, dialect=dialect)
    except ValueError as exc:
        raise ValueError(f"Invalid filter expression: {exc}") from exc


_DISALLOWED_STATEMENT_TYPES: tuple[type, ...] | None = None


def _disallowed_statement_types() -> tuple[type, ...]:
    global _DISALLOWED_STATEMENT_TYPES
    if _DISALLOWED_STATEMENT_TYPES is None:
        from sqlglot import exp

        candidate_names = (
            "DML",
            "DDL",
            "Insert",
            "Update",
            "Delete",
            "Drop",
            "Create",
            "Alter",
            "Into",
            "Merge",
            "Copy",
            "TruncateTable",
            "Command",
        )
        _DISALLOWED_STATEMENT_TYPES = tuple(
            node_type for name in candidate_names if (node_type := getattr(exp, name, None)) is not None
        )
    return _DISALLOWED_STATEMENT_TYPES


def require_select_statement(query: str, dialect: str | None = None) -> None:
    """Reject non-SELECT statements and nested DML/DDL/Into/Command nodes."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import SqlglotError

    try:
        parsed = sqlglot.parse_one(query, dialect=dialect)
    except SqlglotError as exc:
        raise ValueError(f"Failed to parse SQL: {exc}") from exc
    query_types = (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery, exp.Values)
    if not isinstance(parsed, query_types):
        raise ValueError("Only SELECT statements are allowed")
    disallowed = _disallowed_statement_types()
    for node in parsed.walk():
        if isinstance(node, disallowed):
            raise ValueError("Only SELECT statements are allowed")


def normalize_sql_query(query: str, dialect: str | None = None, *, native=None, raw: bool = False) -> str:
    """Validate single-statement SQL and optionally enforce read-only SELECT."""
    normalized = query.strip()
    if not normalized:
        raise ValueError("Query cannot be empty")
    if native is not None:
        return native.server_query_sql(normalized, dialect or "duckdb", raw)
    if normalized.endswith(";"):
        normalized = normalized[:-1].strip()
    if not normalized:
        raise ValueError("Query cannot be empty")

    import sqlglot
    from sqlglot.errors import SqlglotError

    try:
        statements = [stmt for stmt in sqlglot.parse(normalized, dialect=dialect) if stmt is not None]
    except SqlglotError as exc:
        raise ValueError(f"Failed to parse SQL: {exc}") from exc
    if not statements:
        raise ValueError("Query cannot be empty")
    if len(statements) > 1:
        raise ValueError("Multiple SQL statements are not supported")
    if raw:
        require_select_statement(normalized, dialect)
    return normalized


def result_to_record_batch_reader(result: Any, adapter: BaseDatabaseAdapter) -> Any:
    """Return a RecordBatchReader for any adapter result."""
    if hasattr(result, "fetch_record_batch"):
        return result.fetch_record_batch()
    return adapter.fetch_record_batch(result)


def record_batch_reader_to_table(reader: Any) -> Any:
    """Materialize a RecordBatchReader into a PyArrow table."""
    return reader.read_all()


def table_to_json_rows(table: Any) -> list[dict[str, Any]]:
    """Convert a PyArrow table to JSON-safe rows."""
    return [to_json_compatible(row) for row in table.to_pylist()]


def reader_to_arrow_bytes(reader: Any) -> tuple[bytes, int]:
    """Stream a RecordBatchReader to Arrow IPC bytes without full table materialization.

    Returns ``(ipc_bytes, row_count)``.
    """
    import pyarrow as pa

    sink = pa.BufferOutputStream()
    row_count = 0
    with pa.ipc.new_stream(sink, reader.schema) as writer:
        for batch in reader:
            row_count += batch.num_rows
            writer.write_batch(batch)
    return sink.getvalue().to_pybytes(), row_count


def table_to_arrow_bytes(table: Any) -> bytes:
    """Serialize a PyArrow table to Arrow IPC stream bytes."""
    import pyarrow as pa

    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return sink.getvalue().to_pybytes()


# Transport limits do not change SemanticLayer's CLI/Python execution defaults.
MAX_RESULT_ROWS = 10_000
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
QUERY_TIMEOUT_SECONDS = 30.0


@dataclass
class ServerLimits:
    max_rows: int = MAX_RESULT_ROWS
    max_bytes: int = MAX_RESPONSE_BYTES
    timeout_seconds: float = QUERY_TIMEOUT_SECONDS
    max_concurrency: int = 4
    queue_timeout_seconds: float = 30.0
    slots: Any = field(init=False, repr=False)

    def __post_init__(self):
        import math

        if any(
            isinstance(value, bool) or not isinstance(value, int) or value <= 0
            for value in (self.max_rows, self.max_bytes, self.max_concurrency)
        ):
            raise ValueError("Server row, byte and concurrency limits must be positive integers")
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("Server timeout must be positive and finite")
        if not math.isfinite(self.queue_timeout_seconds) or self.queue_timeout_seconds < 0:
            raise ValueError("Server queue timeout must be nonnegative and finite")
        self.slots = threading.BoundedSemaphore(self.max_concurrency)


_default_limits = ServerLimits()
request_limits: ContextVar[ServerLimits | None] = ContextVar("server_limits", default=None)
_query_queue_deadline: ContextVar[float | None] = ContextVar("query_queue_deadline", default=None)
_execution_deadline: ContextVar[float | None] = ContextVar("execution_deadline", default=None)


def current_limits() -> ServerLimits:
    return request_limits.get() or _default_limits


def remaining_execution_time() -> float | None:
    """Seconds left for this driver call, or None outside bounded execution."""
    deadline = _execution_deadline.get()
    if deadline is None:
        return None
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise ValueError("Query exceeded server execution deadline")
    return remaining


def bounded_sql(sql: str, dialect: str, *, layer=None) -> str:
    """Bound returned rows, including raw SQL; the extra row detects overflow."""
    maximum = current_limits().max_rows + 1
    native = native_server_module(layer)
    if native is not None:
        return native.server_query_sql(sql, dialect, True, maximum)

    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import SqlglotError

    try:
        statements = [stmt for stmt in sqlglot.parse(sql, dialect=dialect) if stmt is not None]
    except SqlglotError as exc:
        raise ValueError(f"Failed to parse SQL: {exc}") from exc
    if not statements:
        raise ValueError("Query cannot be empty")
    if len(statements) > 1:
        raise ValueError("Multiple SQL statements are not supported")

    query = statements[0]
    if not isinstance(query, (exp.Select, exp.SetOperation, exp.Subquery, exp.Values)):
        raise ValueError("Only SELECT statements are allowed")
    disallowed = _disallowed_statement_types()
    for node in query.walk():
        if isinstance(node, disallowed):
            raise ValueError("Only SELECT statements are allowed")

    limit = query.args.get("limit")
    fetch = query.args.get("fetch")
    limit_by = query.args.get("limit_by")
    limit_options = limit.args.get("limit_options") if limit is not None else None
    has_special_limit = (
        fetch is not None
        or limit_by is not None
        or isinstance(limit, exp.Fetch)
        or (limit is not None and bool(limit.expressions))
        or (limit is not None and bool(limit.args.get("percent") or limit.args.get("with_ties")))
        or (
            limit_options is not None and bool(limit_options.args.get("percent") or limit_options.args.get("with_ties"))
        )
    )
    dialect_lower = (dialect or "").lower()
    if (
        has_special_limit
        or isinstance(query, (exp.Values, exp.Subquery))
        or (isinstance(query, exp.SetOperation) and dialect_lower == "clickhouse")
    ):
        return exp.select("*").from_(query.subquery("_sqlctx_result")).limit(maximum).sql(dialect=dialect)

    expression = limit.expression if limit is not None else None
    if expression is None:
        return query.limit(maximum).sql(dialect=dialect)
    if isinstance(expression, exp.Literal) and expression.is_int:
        try:
            limit_val = int(expression.this)
        except ValueError:
            return exp.select("*").from_(query.subquery("_sqlctx_result")).limit(maximum).sql(dialect=dialect)
        if limit_val >= 0:
            return query.limit(min(limit_val, maximum)).sql(dialect=dialect)
    return exp.select("*").from_(query.subquery("_sqlctx_result")).limit(maximum).sql(dialect=dialect)


def check_response_size(value: Any) -> None:
    import json

    size = len(value) if isinstance(value, bytes) else len(json.dumps(value, default=str).encode())
    if size > current_limits().max_bytes:
        raise ValueError(f"Response exceeds {current_limits().max_bytes} bytes")


def bounded_table(reader: Any) -> Any:
    """Drain Arrow batches with cumulative row and byte limits."""
    import pyarrow as pa

    batches = []
    rows = size = 0
    for batch in reader:
        remaining_execution_time()
        rows += batch.num_rows
        size += batch.nbytes
        if rows > current_limits().max_rows or size > current_limits().max_bytes:
            raise ValueError("Query result exceeds server row or byte limit")
        batches.append(batch)
    return pa.Table.from_batches(batches, schema=reader.schema)


class QueryConcurrencyError(ValueError):
    """No query slot became available within the server's queue deadline."""


async def run_query_in_worker(fn, *args, **kwargs):
    """Share one admission deadline between the worker pool and query slots."""
    from functools import partial

    import anyio

    timeout = current_limits().queue_timeout_seconds
    deadline = monotonic() + timeout
    limiter = anyio.to_thread.current_default_thread_limiter()
    try:
        limiter.acquire_nowait()
    except anyio.WouldBlock:
        if not timeout:
            raise QueryConcurrencyError("Server query concurrency limit reached") from None
        try:
            with anyio.fail_after(max(0, deadline - monotonic())):
                await limiter.acquire()
        except TimeoutError:
            raise QueryConcurrencyError("Server query concurrency limit reached") from None

    result: Any = None
    error: BaseException | None = None

    # A direct asyncio.Task.cancel() bypasses run_sync's AnyIO cancel shield.
    # Dispatch in a child so the parent joins active work before returning the
    # shared token. Forward the original failure for HTTP error mapping and
    # worker-raised cancellation, which the task group would otherwise absorb.
    async def dispatch():
        nonlocal result, error
        try:
            result = await anyio.to_thread.run_sync(partial(fn, *args, **kwargs), limiter=anyio.CapacityLimiter(1))
        except BaseException as exc:
            error = exc

    token = _query_queue_deadline.set(deadline if timeout else None)
    try:
        # If the event loop was stalled, the limiter can notify us before
        # the timeout callback runs, even though the deadline already passed.
        if timeout and monotonic() >= deadline:
            raise QueryConcurrencyError("Server query concurrency limit reached")
        async with anyio.create_task_group() as group:
            group.start_soon(dispatch)
        if error is not None:
            raise error
        return result
    finally:
        _query_queue_deadline.reset(token)
        limiter.release()


def _acquire_query_slot(limits: ServerLimits) -> bool:
    import asyncio

    timeout = limits.queue_timeout_seconds
    deadline = _query_queue_deadline.get()
    if deadline is not None:
        # Only initial admission includes the worker wait. A later fallback
        # query gets its own queue budget, independent of prior execution time.
        _query_queue_deadline.set(None)
    elif timeout:
        deadline = monotonic() + timeout
    if deadline is None:
        return limits.slots.acquire(blocking=False)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        timeout = deadline - monotonic()
        if timeout <= 0 or not limits.slots.acquire(timeout=timeout):
            return False
    else:
        # Synchronous callers on an event loop must never wait there for a slot.
        if not limits.slots.acquire(blocking=False):
            return False
    # A timed semaphore wait can return successfully after its timeout if
    # the waiting thread resumes late. Return that grant without executing.
    if monotonic() >= deadline:
        limits.slots.release()
        return False
    return True


def execute_bounded(layer: Any, sql: str, *, arrow: bool = False) -> Any:
    """Stop waiting at the deadline, even for a driver that cannot be interrupted."""
    from concurrent.futures import Future, wait
    from contextvars import copy_context

    limits = current_limits()
    outcome: Future[Any] = Future()

    def run():
        # The database thread owns the slot through cursor cleanup, even
        # after the HTTP/MCP worker has returned its timeout response.
        try:
            try:
                request_limits.set(limits)
                _execution_deadline.set(deadline)
                result = _execute_and_drain(layer, query, arrow, deadline)
            finally:
                limits.slots.release()
        except BaseException as exc:
            # Forward the original worker failure, including cancellation.
            outcome.set_exception(exc)
        else:
            outcome.set_result(result)

    if not _acquire_query_slot(limits):
        raise QueryConcurrencyError("Server query concurrency limit reached")
    started = False
    try:
        query = bounded_sql(sql, layer.dialect, layer=layer)
        deadline = monotonic() + limits.timeout_seconds
        # A hung database call must not prevent interpreter shutdown. The
        # semaphore bounds these threads independently of the HTTP worker pool.
        worker = threading.Thread(target=copy_context().run, args=(run,), name="sqlctx-query", daemon=True)
        worker.start()
        started = True
    finally:
        if not started:
            limits.slots.release()

    # Distinguish the wait deadline from a driver raising its own TimeoutError.
    done, _ = wait([outcome], timeout=max(0, deadline - monotonic()))
    if not done or monotonic() >= deadline:
        raise ValueError("Query exceeded server execution deadline")
    return outcome.result()


def run_bounded_task(fn, *args, **kwargs) -> Any:
    """Execute a blocking server task (e.g. chart PNG rendering) inside slot + deadline limits."""
    from concurrent.futures import Future, wait
    from contextvars import copy_context

    limits = current_limits()
    outcome: Future[Any] = Future()

    def run():
        try:
            try:
                request_limits.set(limits)
                _execution_deadline.set(deadline)
                result = fn(*args, **kwargs)
            finally:
                limits.slots.release()
        except BaseException as exc:
            outcome.set_exception(exc)
        else:
            outcome.set_result(result)

    if not _acquire_query_slot(limits):
        raise QueryConcurrencyError("Server query concurrency limit reached")
    started = False
    try:
        deadline = monotonic() + limits.timeout_seconds
        worker = threading.Thread(target=copy_context().run, args=(run,), name="sqlctx-task", daemon=True)
        worker.start()
        started = True
    finally:
        if not started:
            limits.slots.release()

    done, _ = wait([outcome], timeout=max(0, deadline - monotonic()))
    if not done or monotonic() >= deadline:
        raise ValueError("Task exceeded server execution deadline")
    return outcome.result()


def execute_bounded_wire_read(layer: Any, sql: str) -> Any:
    """Drain a validated wire read whose syntax does not admit a SELECT limit."""

    def run():
        deadline = _execution_deadline.get()
        assert deadline is not None
        return _execute_and_drain(layer, sql, True, deadline)

    return run_bounded_task(run)


def _execute_and_drain(layer: Any, query: str, arrow: bool, deadline: float) -> Any:
    import duckdb

    limits = current_limits()
    cursor = None
    timer = None
    finished = threading.Event()
    try:
        remaining_execution_time()
        cursor = layer.adapter.cursor()
        remaining_execution_time()

        def interrupt():
            if finished.wait(max(0, deadline - monotonic())):
                return
            # An idle driver can ignore or reject an early interrupt.
            while not finished.is_set():
                try:
                    cursor.interrupt()
                except (duckdb.Error, RuntimeError, OSError):
                    pass
                finished.wait(0.01)

        if callable(getattr(cursor, "interrupt", None)):
            watchdog = threading.Thread(target=interrupt, name="sqlctx-watchdog", daemon=True)
            watchdog.start()
            timer = watchdog
        execute = cursor.execute_bounded if callable(getattr(type(cursor), "execute_bounded", None)) else cursor.execute
        remaining_execution_time()
        result = execute(query)
        remaining_execution_time()
        if arrow:
            output = bounded_table(result_to_record_batch_reader(result, layer.adapter))
        else:
            # Fetch incrementally; no pyarrow dependency for stdio MCP on DuckDB.
            columns = [desc[0] for desc in result.description]
            output = []
            size = 0
            import json

            while (row := result.fetchone()) is not None:
                remaining_execution_time()
                item = {col: to_json_compatible(value) for col, value in zip(columns, row)}
                size += len(json.dumps(item).encode())
                if len(output) >= limits.max_rows or size > current_limits().max_bytes:
                    raise ValueError("Query result exceeds server row or byte limit")
                output.append(item)
        return output
    finally:
        try:
            if timer is not None:
                finished.set()
                timer.join()
        finally:
            if cursor is not None:
                cursor.close()
