"""DuckDB traces corresponding to formal/PreAggregationRefresh.tla."""

from datetime import date

import duckdb
import pytest

from sqlctx.core.pre_aggregation import Index, PreAggregation


@pytest.fixture
def database():
    with duckdb.connect() as connection:
        connection.execute("create table daily (dt date, amount integer)")
        connection.execute("insert into daily values ('2026-01-01', 10), ('2026-01-02', 20)")
        yield connection


def amounts(connection):
    return connection.execute("select amount from daily order by dt").fetchall()


def test_refresh_targets_permanent_relation_even_with_a_temporary_shadow(database):
    database.execute("create temp table daily as select date '2026-01-02' as dt, 42 as amount")
    PreAggregation(name="daily").refresh(
        database,
        "select date '2026-01-03', 30",
        "daily",
        mode="incremental",
        watermark_column="dt",
    )
    assert amounts(database) == [(42,)]
    with database.cursor() as reader:
        assert amounts(reader) == [(10,), (20,), (30,)]


def test_ambiguous_qualification_cannot_replace_another_catalog(database):
    database.execute("attach ':memory:' as other")
    database.execute("create schema other")
    database.execute("create table other.main.daily as select 42 as amount")
    with pytest.raises(ValueError, match="Ambiguous"):
        PreAggregation(name="daily").refresh(database, "select 1 as amount", "other.daily")
    assert database.execute("select * from other.main.daily").fetchall() == [(42,)]


def test_lazy_adapter_cursor_keeps_old_table_on_failure():
    from sqlctx.db.duckdb import DuckDBAdapter

    adapter = DuckDBAdapter(init_sql=["create table daily as select 42 as amount"])
    try:
        with adapter.cursor() as cursor, pytest.raises(duckdb.CatalogException):
            PreAggregation(name="daily").refresh(cursor, "select * from missing", "daily")
        assert adapter.execute("select * from daily").fetchone() == (42,)
    finally:
        adapter.close()


def test_bad_watermark_does_not_bootstrap_over_an_existing_rollup(database):
    with pytest.raises(duckdb.BinderException):
        PreAggregation(name="daily").refresh(
            database,
            "select date '2026-01-03' as day, 30 as amount",
            "daily",
            mode="incremental",
            watermark_column="day",
            bootstrap_source_sql="select date '2026-01-03' as day, 30 as amount",
        )
    assert amounts(database) == [(10,), (20,)]


@pytest.mark.parametrize("predicate", ["", "where dt >= {WATERMARK}"])
def test_auto_append_bounds_output_on_retry(database, predicate):
    source = f"""
        select * from (values (date '2026-01-02', 20), (date '2026-01-03', 30)) as t(dt, amount) {predicate}
    """
    for _ in range(2):
        PreAggregation(name="daily").refresh(database, source, "daily", mode="incremental", watermark_column="dt")
    assert amounts(database) == [(10,), (20,), (30,)]


@pytest.mark.parametrize("mode", ["incremental", "merge"])
def test_unbounded_bootstrap_retains_pre_epoch_history(database, mode):
    source = "select dt, amount from (values (date '1950-01-01', 1)) t(dt, amount) where dt > {WATERMARK}"
    PreAggregation(name="daily").refresh(database, source, "history", mode=mode, watermark_column="dt")
    assert database.execute("select * from history").fetchone()[1] == 1


def test_merge_respects_exclusive_start_and_inclusive_end(database):
    database.execute("insert into daily values ('2026-01-04', 40)")
    source = """
        select * from (values
            (date '2026-01-01', 99), (date '2026-01-02', 21), (date '2026-01-03', 30), (date '2026-01-04', 41)
        ) as t(dt, amount) where amount > 0 and dt > {WATERMARK}
    """
    for _ in range(2):
        PreAggregation(name="daily").refresh(
            database,
            source,
            "daily",
            mode="merge",
            watermark_column="dt",
            from_watermark="2026-01-01",
            to_watermark="2026-01-03",
        )
    assert amounts(database) == [(10,), (21,), (30,), (40,)]


def test_explicit_append_can_backfill_earlier_than_committed_maximum(database):
    source = "select date '2025-12-31', 5 where date '2025-12-31' >= {WATERMARK}"
    PreAggregation(name="daily").refresh(
        database, source, "daily", mode="incremental", watermark_column="dt", from_watermark="2025-12-31"
    )
    assert amounts(database) == [(5,), (10,), (20,)]


def test_upper_bound_filters_bootstrap_and_subsequent_window(database):
    database.execute("delete from daily")
    source = "select * from (values (date '2026-01-01', 10), (date '2026-01-02', 20)) t(dt, amount)"
    for _ in range(2):
        PreAggregation(name="daily").refresh(
            database,
            source,
            "daily",
            mode="incremental",
            watermark_column="dt",
            to_watermark="2026-01-01",
            bootstrap_source_sql=source,
        )
    assert amounts(database) == [(10,)]


def test_null_only_initial_image_preserves_rows_in_append_and_replaces_in_merge(database):
    database.execute("delete from daily")
    database.execute("insert into daily values (null, 5)")
    PreAggregation(name="daily").refresh(
        database, "select date '2026-01-01', 10", "daily", mode="incremental", watermark_column="dt"
    )
    assert sorted(
        database.execute("select dt, amount from daily").fetchall(), key=lambda r: (r[0] is not None, r[1])
    ) == [
        (None, 5),
        (date(2026, 1, 1), 10),
    ]
    database.execute("delete from daily")
    for _ in range(2):
        PreAggregation(name="daily").refresh(
            database, "select null::date, 10", "daily", mode="merge", watermark_column="dt"
        )
    assert amounts(database) == [(10,)]


@pytest.mark.parametrize(
    "source",
    [
        "select dt, 25 from changes where dt > {WATERMARK} or dt = date '2026-01-02'",
        "select dt, case when dt > {WATERMARK} then 1 else 25 end from changes",
        "select dt, 25 from changes where not exists (select 1 from daily where dt > {WATERMARK})",
    ],
)
def test_unrelated_comparison_does_not_exclude_boundary(database, source):
    database.execute("create table changes as select date '2026-01-02' as dt")
    PreAggregation(name="daily").refresh(database, source, "daily", mode="merge", watermark_column="dt")
    assert amounts(database) == [(10,), (25,)]


@pytest.mark.parametrize("mode", ["incremental", "merge"])
def test_failed_window_replacement_preserves_rollup_and_retry_is_idempotent(database, mode):
    preagg = PreAggregation(name="daily")
    source = """
        select dt, amount from (values
            (date '2026-01-01', '10'), (date '2026-01-02', 'bad'), (date '2026-01-03', '30')
        ) orders(dt, amount) where dt >= {WATERMARK}
    """
    options = dict(mode=mode, watermark_column="dt", lookback="1 day")
    with database.cursor() as reader:
        # Staging succeeds, but converting the replacement rows on INSERT fails.
        with pytest.raises(duckdb.ConversionException):
            preagg.refresh(database, source, "daily", **options)
        assert amounts(reader) == [(10,), (20,)]

        for _ in range(2):
            preagg.refresh(database, source.replace("'bad'", "'25'"), "daily", **options)
            assert amounts(reader) == [(10,), (25,), (30,)]


def test_failed_full_refresh_preserves_previous_table(database):
    with pytest.raises(duckdb.CatalogException):
        PreAggregation(name="daily").refresh(database, "select * from missing", "daily", mode="full")
    assert amounts(database) == [(10,), (20,)]


def test_failed_index_creation_rolls_back_replacement(database):
    preagg = PreAggregation(name="daily", indexes=[Index(name="by_dt", columns=["dt"])])
    with pytest.raises(duckdb.BinderException):
        preagg.refresh(database, "select 99 as amount", "daily", mode="full", dialect="duckdb")
    assert amounts(database) == [(10,), (20,)]


def test_full_refresh_preserves_temporary_table_shadowing_guard(database):
    database.execute("create temp table daily__sqlctx_refresh_guard as select 42 as value")
    preagg = PreAggregation(name="daily")
    for _ in range(2):
        preagg.refresh(database, "select date '2026-01-01' as dt, 99 as amount", "daily", mode="full")
        assert amounts(database) == [(99,)]
        assert database.execute("select * from daily__sqlctx_refresh_guard").fetchall() == [(42,)]


def test_merge_does_not_drop_unrelated_staging_name(database):
    database.execute("create table daily_merge_temp as select 42 as value")
    PreAggregation(name="daily").refresh(
        database,
        "select date '2026-01-02', 25",
        "daily",
        mode="merge",
        watermark_column="dt",
    )
    assert amounts(database) == [(10,), (25,)]
    assert database.execute("select * from daily_merge_temp").fetchall() == [(42,)]


def test_refresh_leaves_callers_transaction_open(database):
    with database.cursor() as reader:
        database.begin()
        PreAggregation(name="daily").refresh(database, "select date '2026-01-01' as dt, 99 as amount", "daily")
        assert amounts(database) == [(99,)]
        assert amounts(reader) == [(10,), (20,)]
        database.rollback()
        assert amounts(database) == [(10,), (20,)]


@pytest.mark.parametrize("commit_first", [True, False])
def test_concurrent_append_requires_fresh_watermark_on_retry(database, commit_first):
    preagg = PreAggregation(name="daily")

    def append(connection):
        preagg.refresh(
            connection,
            "select date '2026-01-03', 30 where date '2026-01-03' > {WATERMARK}",
            "daily",
            mode="incremental",
            watermark_column="dt",
        )

    with database.cursor() as other:
        for writer in (database, other):
            writer.begin()
            assert amounts(writer) == [(10,), (20,)]
        append(database)
        if commit_first:
            database.commit()
        with pytest.raises(duckdb.TransactionException):
            append(other)
        other.rollback()
        if not commit_first:
            database.commit()
        append(other)
        assert amounts(other) == [(10,), (20,), (30,)]


def test_transformed_exclusive_watermark_preserves_complete_boundary(database):
    database.execute("create table source(dt timestamp, amount integer)")
    database.execute("insert into source values ('2026-01-02 00:00', 20), ('2026-01-02 12:00', 8)")
    rollup = PreAggregation(name="daily")
    template = "select date_trunc('day', dt) as dt, sum(amount) from source where dt > {WATERMARK} group by 1"
    with pytest.raises(ValueError, match="inclusive"):
        rollup.refresh(database, template, "daily", mode="merge", watermark_column="dt")
    assert amounts(database) == [(10,), (20,)]
    rollup.refresh(database, template.replace(" > ", " >= "), "daily", mode="merge", watermark_column="dt")
    assert amounts(database) == [(10,), (28,)]


def test_null_only_initial_image_does_not_accumulate_on_retry(database):
    database.execute("delete from daily")
    for _ in range(2):
        PreAggregation(name="daily").refresh(
            database, "select null::date, 10", "daily", mode="incremental", watermark_column="dt"
        )
    assert amounts(database) == [(10,)]


@pytest.mark.parametrize("reject_begin", [False, True])
def test_sqlite_atomic_refresh_keeps_original_on_error(reject_begin):
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("create table daily as select 1 as amount")
        if reject_begin:

            def authorize(action, arg, *_):
                if action == sqlite3.SQLITE_TRANSACTION and arg == "BEGIN":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(authorize)
        sql = "select 5 as amount" if reject_begin else "select * from missing"
        with pytest.raises(sqlite3.DatabaseError):
            PreAggregation(name="daily").refresh(conn, sql, "daily")
        assert conn.execute("select amount from daily").fetchall() == [(1,)]


@pytest.mark.parametrize("has_null", [False, True])
def test_null_partition_never_claims_another_rollup(database, has_null):
    from sqlctx import Dimension, Metric, Model

    database.execute("create table orders(dt timestamp, amount integer)")
    database.execute("insert into orders values ('2026-01-01', 5)")
    if has_null:
        database.execute("insert into orders values (null, 2)")
    rollup = PreAggregation(
        name="daily", measures=["revenue"], time_dimension="dt", granularity="day", partition_granularity="day"
    )
    neighbor = PreAggregation(name="daily_pnull", measures=["revenue"])
    model = Model(
        name="orders",
        table="orders",
        dimensions=[Dimension(name="dt", type="time")],
        metrics=[Metric(name="revenue", agg="sum", sql="amount")],
        pre_aggregations=[rollup, neighbor],
    )
    neighbor.refresh(database, "select 99 as revenue_raw", neighbor.get_table_name("orders"))
    for full in [True, False]:
        rollup.build_partitions(database, model, full_rebuild=full)
        assert database.execute("select revenue_raw from orders_preagg_daily_pnull").fetchall() == [(99,)]
        assert database.execute("select sum(revenue_raw) from orders_preagg_daily").fetchone() == (
            7 if full and has_null else 5,
        )
        database.execute("delete from orders where dt is null")


def test_sqlite_replayed_null_image_then_dated_append():
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("create table daily(dt date, amount int)")
        for source in ["select null, 10", "select null, 10", "select '2026-01-01', 20"]:
            PreAggregation(name="daily").refresh(conn, source, "daily", mode="incremental", watermark_column="dt")
        assert conn.execute("select amount from daily order by amount").fetchall() == [(10,), (20,)]


def test_direct_watermark_alias_keeps_exclusive_start(database):
    source = (
        "select source_dt as dt, 30 from (values (date '2026-01-03')) events(source_dt) where source_dt > {WATERMARK}"
    )
    PreAggregation(name="daily").refresh(database, source, "daily", mode="merge", watermark_column="dt")
    assert amounts(database) == [(10,), (20,), (30,)]
