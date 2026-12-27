"""Exercise driver cancellation through the server's bounded cursor path."""

import sys
from threading import Event
from types import SimpleNamespace

import pytest

from sqlctx.db.adbc import ADBCAdapter
from sqlctx.db.bigquery import BigQueryAdapter
from sqlctx.db.databricks import DatabricksAdapter
from sqlctx.db.motherduck import MotherDuckAdapter
from sqlctx.db.snowflake import SnowflakeAdapter
from sqlctx.db.spark import SparkAdapter
from sqlctx.server import common


@pytest.fixture
def limits(monkeypatch):
    limits = common.ServerLimits(timeout_seconds=0.1, max_concurrency=1, queue_timeout_seconds=0)
    monkeypatch.setattr(common, "_default_limits", limits)
    return limits


@pytest.mark.parametrize("adapter_type", [ADBCAdapter, DatabricksAdapter, BigQueryAdapter, SparkAdapter])
def test_deadline_cancels_only_the_active_statement(adapter_type, limits, monkeypatch):
    cancelled = Event()
    allow_cleanup = Event()
    closed = Event()
    running = SimpleNamespace(INITIALIZED_STATE=0, PENDING_STATE=1, RUNNING_STATE=2, FINISHED_STATE=3)
    monkeypatch.setitem(sys.modules, "TCLIService.ttypes", SimpleNamespace(TOperationState=running))

    def cancel():
        cancelled.set()
        assert allow_cleanup.wait(3)

    def wait_for_cancel(timeout=None):
        assert cancelled.wait(3)
        raise RuntimeError("statement cancelled")

    def execute(sql, **kwargs):
        if adapter_type is SparkAdapter:
            assert kwargs == {"async_": True}
        else:
            wait_for_cancel()

    statement = SimpleNamespace(
        cancel=cancel,
        adbc_cancel=cancel,
        result=wait_for_cancel,
        execute=execute,
        close=closed.set,
        poll=lambda: SimpleNamespace(operationState=running.RUNNING_STATE),
    )
    adapter = adapter_type.__new__(adapter_type)
    adapter.conn = SimpleNamespace(cursor=lambda: statement)
    adapter.client = SimpleNamespace(query=lambda sql, timeout: statement)
    layer = SimpleNamespace(adapter=adapter, dialect="duckdb")
    try:
        with pytest.raises(ValueError, match="deadline"):
            common.execute_bounded(layer, "select 42")
        assert cancelled.wait(2)
        assert not closed.is_set()
        with pytest.raises(common.QueryConcurrencyError):
            common.execute_bounded(layer, "select 43")
    finally:
        allow_cleanup.set()
    assert limits.slots.acquire(timeout=2)
    limits.slots.release()
    assert closed.is_set() == (adapter_type is not BigQueryAdapter)


def test_motherduck_interrupts_only_bounded_execution(limits):
    import duckdb

    adapter = MotherDuckAdapter.__new__(MotherDuckAdapter)
    with duckdb.connect() as adapter.conn:
        layer = SimpleNamespace(adapter=adapter, dialect="duckdb")
        with pytest.raises(ValueError, match="deadline"):
            common.execute_bounded(layer, "select sum(a.range*b.range) from range(1000000) a, range(1000000) b")
        assert limits.slots.acquire(timeout=2)
        limits.slots.release()
        assert adapter.execute("select 42").fetchone() == (42,)


def test_snowflake_forwards_remaining_budget_and_closes_cursor(limits):
    received = []
    closed = Event()
    cursor = SimpleNamespace(
        description=[("n",)],
        execute=lambda sql, timeout: received.append(timeout),
        fetchall=lambda: [(42,)],
        close=closed.set,
    )
    limits.timeout_seconds = 5
    adapter = SnowflakeAdapter.__new__(SnowflakeAdapter)
    adapter.conn = SimpleNamespace(cursor=lambda: cursor)
    layer = SimpleNamespace(adapter=adapter, dialect="snowflake")
    assert common.execute_bounded(layer, "select 42 as n") == [{"n": 42}]
    assert 0 < received[0] <= limits.timeout_seconds
    assert closed.is_set()


def test_snowflake_cursor_open_consumes_deadline(limits):
    opened, resume, closed = Event(), Event(), Event()
    received = []

    def slow_open():
        opened.set()
        assert resume.wait(3)
        return SimpleNamespace(execute=lambda *args, **kwargs: received.append(args), close=closed.set)

    adapter = SnowflakeAdapter.__new__(SnowflakeAdapter)
    adapter.conn = SimpleNamespace(cursor=slow_open)
    try:
        with pytest.raises(ValueError, match="deadline"):
            common.execute_bounded(SimpleNamespace(adapter=adapter, dialect="snowflake"), "select 42")
        assert opened.is_set()
    finally:
        resume.set()
    assert closed.wait(2)
    assert received == []


def test_serialized_connection_held_until_cancel_finishes():
    import threading

    from sqlctx.db._deadline import cancel_after
    from sqlctx.db.motherduck import MotherDuckAdapter

    started, release, submitted = Event(), Event(), Event()
    adapter = MotherDuckAdapter.__new__(MotherDuckAdapter)
    adapter.conn = SimpleNamespace(execute=lambda sql: submitted.set())

    def cancel():
        started.set()
        release.wait(3)

    def first_request():
        with adapter._connection_lock(), cancel_after(0, cancel):
            started.wait(2)

    first = threading.Thread(target=first_request)
    second = threading.Thread(target=adapter.execute, args=("select 2",))
    first.start()
    try:
        assert started.wait(2)
        second.start()
        assert not submitted.wait(0.1)
    finally:
        release.set()
        first.join(2)
        second.join(2)
    assert submitted.is_set()
