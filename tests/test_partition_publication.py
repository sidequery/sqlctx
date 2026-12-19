"""DuckDB publication and retry behavior for partitioned pre-aggregations."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import duckdb
import pytest

from sqlctx import Dimension, Metric, Model
from sqlctx.core.pre_aggregation import PreAggregation


@pytest.fixture
def daily_rollup():
    with duckdb.connect() as conn:
        conn.execute("CREATE TABLE orders(dt DATE, amount VARCHAR)")
        conn.execute("INSERT INTO orders VALUES ('2026-01-01', '10'), ('2026-01-02', '20')")
        model = Model(
            name="orders",
            table="orders",
            dimensions=[Dimension(name="dt", type="time")],
            metrics=[Metric(name="value", agg="sum", sql="CAST(amount AS INTEGER)")],
        )
        rollup = PreAggregation(
            name="daily", measures=["value"], time_dimension="dt", granularity="day", partition_granularity="day"
        )
        rollup.build_partitions(conn, model)
        yield conn, model, rollup


def values(conn):
    return conn.execute("SELECT value_raw FROM orders_preagg_daily ORDER BY dt_day").fetchall()


def test_failed_rebuild_keeps_previous_view_and_can_retry(daily_rollup):
    conn, model, rollup = daily_rollup
    conn.execute("UPDATE orders SET amount = CASE WHEN dt = '2026-01-01' THEN '11' ELSE 'bad' END")
    with pytest.raises(duckdb.ConversionException):
        rollup.build_partitions(conn, model)
    assert values(conn) == [(10,), (20,)]

    conn.execute("DELETE FROM orders WHERE amount = 'bad'")
    conn.execute("INSERT INTO orders VALUES ('2026-01-03', '30')")
    rollup.build_partitions(conn, model)
    assert values(conn) == [(11,), (30,)]


def test_reader_sees_complete_view_during_rebuild(daily_rollup):
    conn, model, rollup = daily_rollup
    conn.execute("UPDATE orders SET amount = CAST(amount AS INTEGER) + 1")
    rebuilding = Event()
    resume = Event()

    def hold_second_bucket(value: int) -> int:
        if value == 21:
            rebuilding.set()
            assert resume.wait(timeout=10)
        return value

    conn.create_function("hold_second_bucket", hold_second_bucket)
    model.get_metric("value").sql = "hold_second_bucket(CAST(amount AS INTEGER))"
    with conn.cursor() as reader, ThreadPoolExecutor(max_workers=1) as pool:
        build = pool.submit(rollup.build_partitions, conn, model)
        try:
            assert rebuilding.wait(timeout=10)
            assert values(reader) == [(10,), (20,)]
        finally:
            resume.set()
        build.result()
        assert values(reader) == [(11,), (21,)]


def test_partition_discovery_ignores_unrelated_tables_and_attached_catalogs(daily_rollup):
    conn, model, rollup = daily_rollup
    conn.execute("ATTACH ':memory:' AS other")
    conn.execute("CREATE TABLE other.orders_preagg_daily_p20260103000000 AS SELECT 42 AS x")
    conn.execute("CREATE TABLE orders_preagg_daily_preview AS SELECT 7 AS x")
    rollup.build_partitions(conn, model)
    assert values(conn) == [(10,), (20,)]
    rollup.build_partitions(conn, model, full_rebuild=True)
    assert conn.execute("SELECT * FROM orders_preagg_daily_preview").fetchall() == [(7,)]


def test_temporaries_shadowing_view_and_partition_are_preserved(daily_rollup):
    conn, model, rollup = daily_rollup
    conn.execute("create temp table orders_preagg_daily as select 42")
    conn.execute("create temp table orders_preagg_daily_p20260101000000 as select 43")
    conn.execute("update orders set amount = '25'")
    rollup.build_partitions(conn, model, full_rebuild=True)
    assert conn.execute("select * from orders_preagg_daily").fetchone() == (42,)
    assert conn.execute("select * from orders_preagg_daily_p20260101000000").fetchone() == (43,)
    with conn.cursor() as reader:
        assert values(reader) == [(25,), (25,)]


@pytest.mark.parametrize("database", ["memory", "other"])
def test_catalog_qualified_target_uses_its_own_schema_for_publication(daily_rollup, database):
    conn, model, rollup = daily_rollup
    conn.execute("ATTACH ':memory:' AS other")
    conn.execute("CREATE SCHEMA local_schema")
    conn.execute("USE local_schema")
    model.table = "memory.main.orders"
    rollup.build_partitions(conn, model, database=database)
    conn.execute("DELETE FROM memory.main.orders WHERE amount = '10'")
    rollup.build_partitions(conn, model, database=database)
    assert conn.execute(f"SELECT value_raw FROM {database}.main.orders_preagg_daily").fetchall() == [(20,)]
    if database == "other":
        assert conn.execute("SELECT count(*) FROM memory.main.orders_preagg_daily").fetchone() == (2,)


def test_converting_nonpartitioned_table_is_part_of_caller_transaction(daily_rollup):
    conn, model, rollup = daily_rollup
    conn.execute("DROP VIEW orders_preagg_daily")
    conn.execute("CREATE TABLE orders_preagg_daily AS SELECT 9 AS x")
    conn.execute("BEGIN")
    rollup.build_partitions(conn, model)
    assert values(conn) == [(10,), (20,)]
    conn.execute("ROLLBACK")
    assert conn.execute("SELECT * FROM orders_preagg_daily").fetchall() == [(9,)]
