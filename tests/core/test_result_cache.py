"""Tests for the content-keyed Arrow result cache with singleflight dedup."""

# ruff: noqa: E402

from __future__ import annotations

import threading
import time

import pytest

pa = pytest.importorskip("pyarrow")

from sqlctx import Metric, Model, SemanticLayer
from sqlctx.core.result_cache import ResultCache, build_result_key


class _Clock:
    """Manually advanceable monotonic clock for TTL tests (no real sleeps)."""

    def __init__(self, start: float = 0.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _table(nrows: int = 1) -> pa.Table:
    return pa.table({"a": list(range(nrows))})


def _wait_for_two_misses(cache: ResultCache) -> None:
    # stats() takes the cache lock, so the second miss is visible only after
    # that caller has joined the leader's in-flight generation.
    deadline = time.monotonic() + 5.0
    while cache.stats()["misses"] < 2:
        assert time.monotonic() < deadline, "second caller did not join the in-flight computation"
        time.sleep(0.001)


def test_hit_and_miss_counts():
    cache = ResultCache(max_bytes=10 * 1024 * 1024)
    calls = {"n": 0}

    def compute():
        calls["n"] += 1
        return _table()

    first = cache.get_or_compute("k", compute)
    second = cache.get_or_compute("k", compute)

    assert first is second
    assert calls["n"] == 1
    stats = cache.stats()
    assert stats["hits"] == 1
    assert stats["misses"] == 1
    assert stats["entries"] == 1
    assert stats["bytes"] == first.nbytes


def test_lru_eviction_by_bytes():
    one = _table(1)
    entry_bytes = one.nbytes
    # Budget for exactly two entries; the third insert must evict the LRU one.
    cache = ResultCache(max_bytes=entry_bytes * 2)

    cache.get_or_compute("a", lambda: _table(1))
    cache.get_or_compute("b", lambda: _table(1))
    # Touch "a" so "b" becomes least-recently-used.
    cache.get_or_compute("a", lambda: _table(1))
    cache.get_or_compute("c", lambda: _table(1))

    stats = cache.stats()
    assert stats["entries"] == 2
    assert stats["bytes"] <= entry_bytes * 2

    # "b" was evicted (LRU); recomputing it is a miss.
    misses_before = cache.stats()["misses"]
    recomputed = {"n": 0}

    def compute_b():
        recomputed["n"] += 1
        return _table(1)

    cache.get_or_compute("b", compute_b)
    assert recomputed["n"] == 1
    assert cache.stats()["misses"] == misses_before + 1


def test_ttl_expiry_via_injected_clock():
    clock = _Clock()
    cache = ResultCache(max_bytes=10 * 1024 * 1024, ttl_seconds=5.0, clock=clock)
    calls = {"n": 0}

    def compute():
        calls["n"] += 1
        return _table()

    cache.get_or_compute("k", compute)
    # Within TTL: hit.
    clock.advance(4.0)
    cache.get_or_compute("k", compute)
    assert calls["n"] == 1

    # Past TTL: expired -> miss -> recompute.
    clock.advance(2.0)
    cache.get_or_compute("k", compute)
    assert calls["n"] == 2


def test_oversized_result_preserves_other_cached_results_and_byte_budget():
    small = _table()
    cache = ResultCache(max_bytes=small.nbytes)
    cache.get_or_compute("small", lambda: small)
    large = _table(2)
    assert cache.get_or_compute("large", lambda: large) is large
    assert cache.stats()["bytes"] == small.nbytes
    assert cache.get_or_compute("small", _table) is small
    assert cache.get_or_compute("large", lambda: small) is small


def test_recursive_compute_does_not_wait_on_itself():
    cache = ResultCache(max_bytes=1024)
    errors = []

    def recursive():
        try:
            cache.get_or_compute("k", lambda: cache.get_or_compute("k", _table))
        except RuntimeError as error:
            errors.append(error)

    thread = threading.Thread(target=recursive, daemon=True)
    thread.start()
    thread.join(timeout=2)
    assert not thread.is_alive()
    assert len(errors) == 1 and "recursive" in str(errors[0])
    assert cache.get_or_compute("k", _table).num_rows == 1


def test_invalidate_all():
    cache = ResultCache(max_bytes=10 * 1024 * 1024)
    calls = {"n": 0}

    def compute():
        calls["n"] += 1
        return _table()

    cache.get_or_compute("k", compute)
    cache.invalidate_all()
    assert cache.stats()["entries"] == 0
    assert cache.stats()["bytes"] == 0

    cache.get_or_compute("k", compute)
    assert calls["n"] == 2


@pytest.mark.parametrize("invalidate,oversized", [(False, False), (True, False), (False, True)])
def test_singleflight_runs_compute_once(invalidate, oversized):
    cache = ResultCache(max_bytes=1 if oversized else 10 * 1024 * 1024)

    hold = threading.Event()
    entered = threading.Event()
    calls = {"n": 0}

    def compute():
        calls["n"] += 1
        call_num = calls["n"]
        entered.set()
        if call_num == 1:
            # Block so the second thread joins as a waiter (or runs after invalidation).
            assert hold.wait(timeout=10.0)
        return _table()

    results: dict[str, pa.Table] = {}

    def worker(name: str):
        results[name] = cache.get_or_compute("k", compute)

    t1 = threading.Thread(target=worker, args=("t1",))
    t1.start()
    assert entered.wait(timeout=5.0)  # leader is inside compute()
    if invalidate:
        # Invalidation bumps the epoch and detaches in-flight leaders so stale
        # results cannot poison the cache and new callers recompute fresh data.
        cache.invalidate_all()

    t2 = threading.Thread(target=worker, args=("t2",))
    t2.start()
    try:
        if not invalidate:
            _wait_for_two_misses(cache)
        else:
            t2.join(timeout=5.0)
    finally:
        hold.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

    assert not t1.is_alive() and not t2.is_alive()
    if invalidate:
        assert calls["n"] == 2
        assert results["t1"] is not results["t2"]
        assert cache.get_or_compute("k", compute) is results["t2"]
    elif oversized:
        assert calls["n"] == 1
        assert results["t1"] is results["t2"]
        assert cache.stats()["entries"] == 0
    else:
        assert calls["n"] == 1
        assert results["t1"] is results["t2"]
        assert cache.get_or_compute("k", compute) is results["t1"]


@pytest.mark.parametrize("failure", ["compute", "insert"])
def test_singleflight_failure_propagates_without_deadlock(failure):
    hold = threading.Event()
    entered = threading.Event()
    calls = {"n": 0}

    class BoomError(RuntimeError):
        pass

    def clock():
        if failure == "insert" and calls["n"] == 1:
            raise BoomError("insert failed")
        return time.monotonic()

    cache = ResultCache(max_bytes=10 * 1024 * 1024, clock=clock)

    def compute():
        calls["n"] += 1
        entered.set()
        assert hold.wait(timeout=10.0)
        if failure == "compute" and calls["n"] == 1:
            raise BoomError("compute failed")
        return _table()

    errors: dict[str, BaseException] = {}

    def worker(name: str):
        try:
            cache.get_or_compute("k", compute)
        except BaseException as exc:  # noqa: BLE001 - capture for assertion
            errors[name] = exc

    t1 = threading.Thread(target=worker, args=("t1",))
    t1.start()
    assert entered.wait(timeout=5.0)

    # A stranded waiter must not prevent pytest from exiting on regression.
    t2 = threading.Thread(target=worker, args=("t2",), daemon=True)
    t2.start()
    try:
        _wait_for_two_misses(cache)
    finally:
        hold.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

    assert not t1.is_alive() and not t2.is_alive()
    # The in-flight failure propagates to all waiters as isolated exception instances.
    assert calls["n"] == 1
    assert isinstance(errors.get("t1"), BoomError)
    assert isinstance(errors.get("t2"), BoomError)
    assert str(errors["t2"]) == str(errors["t1"])
    assert errors["t2"] is not errors["t1"]
    assert cache.stats()["entries"] == 0

    # No deadlock and no poisoned state: a subsequent call recomputes cleanly.
    ok = cache.get_or_compute("k", compute)
    assert calls["n"] == 2
    assert ok.num_rows == 1


def test_build_result_key_user_attributes_change_key():
    base = dict(
        compiled_sql="select 1",
        dialect="duckdb",
        connection_fingerprint="duckdb|mem",
        generation=0,
    )
    key_none = build_result_key(user_attributes=None, **base)
    key_a = build_result_key(user_attributes={"tenant": "a"}, **base)
    key_b = build_result_key(user_attributes={"tenant": "b"}, **base)

    assert key_none != key_a
    assert key_a != key_b

    # Order-independent for the same attributes.
    key_a2 = build_result_key(
        user_attributes={"tenant": "a", "role": "x"},
        **base,
    )
    key_a3 = build_result_key(
        user_attributes={"role": "x", "tenant": "a"},
        **base,
    )
    assert key_a2 == key_a3


def test_build_result_key_generation_changes_key():
    base = dict(
        compiled_sql="select 1",
        dialect="duckdb",
        connection_fingerprint="duckdb|mem",
        user_attributes=None,
    )
    assert build_result_key(generation=0, **base) != build_result_key(generation=1, **base)


def test_semantic_layer_generation_bump_changes_key():
    layer = SemanticLayer(auto_register=False)
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            metrics=[Metric(name="order_count", agg="count")],
        )
    )
    sql = "SELECT 1"
    key_before = layer.build_result_key(sql)

    # Adding a metric bumps the generation counter, invalidating cached results.
    layer.add_metric(Metric(name="global_count", agg="count", sql="orders.id"))
    key_after = layer.build_result_key(sql)

    assert key_before != key_after


def test_semantic_layer_user_attributes_change_key():
    layer = SemanticLayer(auto_register=False)
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            metrics=[Metric(name="order_count", agg="count")],
        )
    )
    sql = "SELECT 1"
    key_user_a = layer.build_result_key(sql, user_attributes={"tenant": "a"})
    key_user_b = layer.build_result_key(sql, user_attributes={"tenant": "b"})
    assert key_user_a != key_user_b


def test_zero_byte_arrow_tables_respect_min_entry_bytes_and_max_entries():
    empty = pa.table({})
    assert empty.nbytes == 0

    cache_by_bytes = ResultCache(max_bytes=128, min_entry_bytes=64)
    for idx in range(10):
        cache_by_bytes.get_or_compute(f"k{idx}", lambda: empty)
    assert cache_by_bytes.stats()["entries"] == 2
    assert cache_by_bytes.stats()["bytes"] == 128

    cache_by_count = ResultCache(max_bytes=10 * 1024 * 1024, max_entries=3)
    for idx in range(10):
        cache_by_count.get_or_compute(f"k{idx}", lambda: empty)
    assert cache_by_count.stats()["entries"] == 3


@pytest.mark.parametrize("kwargs", [{"max_bytes": 0}, {"max_bytes": -10}, {"max_bytes": 1024, "max_entries": 0}])
def test_non_positive_capacity_bypasses_caching(kwargs):
    cache = ResultCache(**kwargs)
    calls = {"n": 0}

    def compute():
        calls["n"] += 1
        return _table()

    cache.get_or_compute("k", compute)
    cache.get_or_compute("k", compute)
    assert calls["n"] == 2
    assert cache.stats()["entries"] == 0


def test_none_key_bypasses_result_cache():
    cache = ResultCache(max_bytes=1024 * 1024)
    calls = {"n": 0}

    def compute():
        calls["n"] += 1
        return _table()

    cache.get_or_compute(None, compute)
    cache.get_or_compute(None, compute)
    assert calls["n"] == 2
    assert cache.stats()["entries"] == 0


def test_build_result_key_distinguishes_none_vs_empty_and_normalizes_nested_values():
    base = dict(compiled_sql="SELECT 1", dialect="duckdb", connection_fingerprint="fp", generation=0)
    k_none = build_result_key(user_attributes=None, **base)
    k_empty = build_result_key(user_attributes={}, **base)
    assert k_none != k_empty

    k_nested_a = build_result_key(user_attributes={"roles": {"b", "a"}, "meta": {"y": 2, "x": 1}}, **base)
    k_nested_b = build_result_key(user_attributes={"meta": {"x": 1, "y": 2}, "roles": {"a", "b"}}, **base)
    assert k_nested_a == k_nested_b

    assert build_result_key(user_attributes=None, scope_key="scope-a", **base) != build_result_key(
        user_attributes=None, scope_key="scope-b", **base
    )


def test_semantic_layer_connection_fingerprints_are_isolated():
    import duckdb

    layer_a = SemanticLayer(auto_register=False)
    layer_a.conn = duckdb.connect(":memory:")
    layer_b = SemanticLayer(auto_register=False)
    layer_b.conn = duckdb.connect(":memory:")
    assert layer_a.connection_fingerprint != layer_b.connection_fingerprint

    from sqlctx.db.base import BaseDatabaseAdapter

    class _FakeAdapter(BaseDatabaseAdapter):
        def __init__(self, dialect_name: str):
            self._dialect_name = dialect_name

        @property
        def dialect(self) -> str:
            return self._dialect_name

        def execute(self, sql: str, params=None):
            raise NotImplementedError

        def executemany(self, sql: str, params_list):
            raise NotImplementedError

        def fetchone(self, sql: str, params=None):
            raise NotImplementedError

        def fetch_arrow(self, sql: str, params=None):
            raise NotImplementedError

        def fetch_record_batch(self, sql: str, params=None):
            raise NotImplementedError

        def get_tables(self, schema=None):
            return []

        def get_columns(self, table: str, schema=None):
            return []

        @property
        def raw_connection(self):
            return None

        def close(self) -> None:
            pass

    a1 = SemanticLayer(connection=_FakeAdapter("postgres"), auto_register=False)
    a2 = SemanticLayer(connection=_FakeAdapter("postgres"), auto_register=False)
    assert a1.connection_string is None
    assert a1.connection_fingerprint != a2.connection_fingerprint

    fp_before = a1.connection_fingerprint
    a1.adapter = _FakeAdapter("snowflake")
    assert a1.dialect == "snowflake"
    assert a1.connection_string is None
    assert a1.connection_fingerprint != fp_before


def test_semantic_layer_build_result_key_dialect_scope_graph_and_unfrozen_time():
    layer = SemanticLayer(auto_register=False)
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            metrics=[Metric(name="order_count", agg="count")],
        )
    )
    k_duck = layer.build_result_key("SELECT 1", dialect="duckdb")
    k_pg = layer.build_result_key("SELECT 1", dialect="postgres")
    assert k_duck is not None and k_pg is not None and k_duck != k_pg

    from sqlctx.core.semantic_graph import SemanticGraph

    gen_before = layer._generation
    layer.graph = SemanticGraph()
    assert layer._generation == gen_before + 1

    # Unfrozen current-time expressions must bypass result caching (return None).
    assert layer.build_result_key("SELECT CURRENT_DATE") is None
    assert layer.build_result_key("SELECT NOW()") is None
    assert layer.build_result_key("SELECT 'CURRENT_DATE' AS label") is not None


def test_semantic_layer_sql_rewrite_cache_separates_preagg_and_security_options():
    import duckdb

    from sqlctx.core.model import Dimension
    from sqlctx.core.pre_aggregation import PreAggregation

    conn = duckdb.connect(":memory:")
    conn.execute("CREATE TABLE orders (id INT, status VARCHAR, amount DOUBLE)")
    conn.execute("INSERT INTO orders VALUES (1, 'ok', 10.0), (2, 'bad', 20.0)")
    conn.execute(
        "CREATE TABLE orders_preagg_by_status AS SELECT status, SUM(amount) AS revenue_raw FROM orders GROUP BY status"
    )

    layer = SemanticLayer(auto_register=False)
    layer.conn = conn
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            dimensions=[Dimension(name="status", type="categorical", sql="status")],
            metrics=[Metric(name="revenue", agg="sum", sql="amount")],
            pre_aggregations=[PreAggregation(name="by_status", measures=["revenue"], dimensions=["status"])],
        )
    )

    sql_default = layer.compile(metrics=["orders.revenue"], dimensions=["orders.status"], use_preaggregations=True)
    layer.preagg_schema = "analytics"
    sql_schema = layer.compile(metrics=["orders.revenue"], dimensions=["orders.status"], use_preaggregations=True)
    assert "orders_preagg_by_status" in sql_default
    assert "analytics.orders_preagg_by_status" in sql_schema

    # Pre-aggregation refresh bumps live SemanticLayer generation sharing the connection.
    gen_before = layer._generation
    preagg = PreAggregation(name="by_status", measures=["revenue"], dimensions=["status"])
    preagg.refresh(
        conn,
        "SELECT status, SUM(amount) AS revenue_raw FROM orders GROUP BY status",
        "orders_preagg_by_status",
        mode="full",
    )
    assert layer._generation > gen_before


@pytest.mark.parametrize("url", ["duckdb:///", "duckdb://", "duckdb://:memory:", "duckdb:///:memory:"])
def test_memory_connection_url_variants_are_isolated(url):
    with (
        SemanticLayer(connection=url, auto_register=False) as first,
        SemanticLayer(connection=url, auto_register=False) as second,
    ):
        assert first.build_result_key("select 1") != second.build_result_key("select 1")


def test_graph_replacement_cannot_reuse_retired_version_key():
    from sqlctx.core.semantic_graph import SemanticGraph

    with SemanticLayer(auto_register=False) as layer:
        layer.add_model(Model(name="orders", table="orders"))
        old = layer.build_result_key("select 1")
        layer.graph = SemanticGraph()
        assert old != layer.build_result_key("select 1")


def test_refresh_alongside_compile_only_layer():
    from sqlctx.core.pre_aggregation import PreAggregation
    from sqlctx.db.unavailable import UnavailableDatabaseAdapter

    unavailable = UnavailableDatabaseAdapter(dialect="duckdb", package="duckdb", install_hint="compile only")
    with (
        SemanticLayer(connection=unavailable, auto_register=False) as other,
        SemanticLayer(auto_register=False) as layer,
    ):
        initial = other.result_generation
        before = layer.result_generation
        PreAggregation(name="daily").refresh(layer.conn, "select 1 as amount", "daily")
        assert layer.conn.execute("select amount from daily").fetchone() == (1,)
        assert layer.result_generation > before
        assert other.result_generation == initial


@pytest.mark.parametrize("commit", [True, False])
def test_cache_bypassed_until_rollup_transaction_finishes(commit):
    from sqlctx.core.pre_aggregation import PreAggregation

    cache = ResultCache(max_bytes=1024)
    with SemanticLayer(auto_register=False) as layer, layer.conn.cursor() as reader:
        layer.conn.execute("create table daily as select 1 as amount")
        query = "select amount from daily"

        def cached_amount():
            return cache.get_or_compute(
                layer.build_result_key(query), lambda: pa.table({"amount": [reader.execute(query).fetchone()[0]]})
            )["amount"][0].as_py()

        assert cached_amount() == 1
        layer.conn.begin()
        PreAggregation(name="daily").refresh(layer.conn, "select 2 as amount", "daily")
        assert layer.build_result_key(query) is None
        assert cached_amount() == 1
        if commit:
            layer.conn.commit()
        else:
            layer.conn.rollback()
        assert layer.build_result_key(query) is not None
        assert cached_amount() == (2 if commit else 1)
