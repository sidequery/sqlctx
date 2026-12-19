"""Exercise the standalone PyO3 refresh entry point against a live DuckDB."""

import duckdb
import pytest
import sqlctx_rs


@pytest.fixture
def connection():
    with duckdb.connect() as db:
        db.execute("create table daily as select date '2026-01-01' dt, 10 as amount")
        yield db


def amounts(db):
    return db.execute("select amount from daily order by dt").fetchall()


@pytest.mark.parametrize("mode", ["full", "merge", "incremental"])
def test_rollback_and_retry(connection, mode):
    connection.execute("create temp table daily__sqlctx_refresh_guard as select 42 as v")
    connection.execute("create table daily__refresh_tmp as select 43 as v")
    source = "select date '2026-01-01' as dt, 'bad' as amount"
    options = dict(mode=mode, watermark_column="dt", lookback="1 day")
    with pytest.raises(duckdb.ConversionException):
        sqlctx_rs.refresh_preaggregation(connection, source, "daily", **options)
    assert amounts(connection) == [(10,)]
    for _ in range(2):
        sqlctx_rs.refresh_preaggregation(connection, source.replace("bad", "20"), "daily", **options)
        assert amounts(connection) == [(20,)]
    assert connection.execute("select * from daily__sqlctx_refresh_guard").fetchall() == [(42,)]
    assert connection.execute("select * from daily__refresh_tmp").fetchall() == [(43,)]


def test_caller_owned_transaction_and_stale_writer(connection):
    def append(db):
        sqlctx_rs.refresh_preaggregation(
            db, "select date '2026-01-02' as dt, 20 as amount", "daily", mode="incremental", watermark_column="dt"
        )

    with connection.cursor() as reader:
        connection.begin()
        reader.begin()
        append(connection)
        assert amounts(connection) == [(10,), (20,)]
        assert amounts(reader) == [(10,)]
        connection.commit()
        with pytest.raises(duckdb.TransactionException):
            append(reader)
        reader.rollback()
        append(reader)
        assert amounts(reader) == [(10,), (20,)]


@pytest.mark.parametrize("mode", ["full", "merge", "incremental"])
def test_native_refresh_uses_guarded_target_even_when_shadowed(connection, mode):
    connection.execute('alter table daily rename to "daily.sales"')
    connection.execute('create temp table "daily.sales" as select 77 as value')
    result = sqlctx_rs.refresh_preaggregation(
        connection,
        "select date '2026-01-02' as dt, 20 as amount",
        '"daily.sales"',
        mode=mode,
        watermark_column="dt",
    )
    assert result["mode"] == mode
    assert connection.execute('select * from temp.main."daily.sales"').fetchall() == [(77,)]
    expected = [(10,), (20,)] if mode == "incremental" else [(20,)]
    assert connection.execute('select amount from memory.main."daily.sales" order by dt').fetchall() == expected


@pytest.mark.parametrize("predicate", ["dt >= {WATERMARK}", "{WATERMARK} <= dt"])
def test_native_retry_with_inclusive_template_and_numeric_key(connection, predicate):
    source = f"select * from (values (-1),(2)) o(dt) where {predicate}"
    for _ in range(2):
        sqlctx_rs.refresh_preaggregation(connection, source, "history", mode="incremental", watermark_column="dt")
        assert connection.execute("select * from history order by dt").fetchall() == [(-1,), (2,)]


def test_native_null_only_append_does_not_repeat_bootstrap(connection):
    for _ in range(2):
        sqlctx_rs.refresh_preaggregation(
            connection, "select null::date as dt", "undated", mode="incremental", watermark_column="dt"
        )
        assert connection.execute("select * from undated").fetchall() == [(None,)]


@pytest.mark.parametrize("scope", ["", "temp"])
def test_native_merge_does_not_shadow_stage_named_source(connection, scope):
    connection.execute(f"create {scope} table sqlctx_refresh_stage as select date '2026-01-01' dt, 20 as amount")
    source = "select * from sqlctx_refresh_stage where dt >= {WATERMARK}"
    sqlctx_rs.refresh_preaggregation(connection, source, "daily", mode="merge", watermark_column="dt")
    assert amounts(connection) == [(20,)]
    assert connection.execute("select amount from sqlctx_refresh_stage").fetchall() == [(20,)]


def test_native_merge_preserves_exclusive_boundary(connection):
    source = "select dt, 20 from (values (date '2026-01-01'), (date '2026-01-02')) o(dt) where dt > {WATERMARK}"
    for _ in range(2):
        sqlctx_rs.refresh_preaggregation(connection, source, "daily", mode="merge", watermark_column="dt")
        assert amounts(connection) == [(10,), (20,)]


def test_native_merge_does_not_infer_exclusive_boundary_from_alternative(connection):
    source = "select dt, 20 from (values (date '2026-01-01')) o(dt) where dt > {WATERMARK} or dt is not null"
    sqlctx_rs.refresh_preaggregation(connection, source, "daily", mode="merge", watermark_column="dt")
    assert amounts(connection) == [(20,)]


def test_native_ambiguous_schema_does_not_publish_to_attached_database(connection):
    connection.execute("create schema reporting")
    connection.execute("attach ':memory:' as reporting")
    with pytest.raises(ValueError, match="Ambiguous"):
        sqlctx_rs.refresh_preaggregation(connection, "select 1 as amount", "reporting.daily")
    assert connection.execute("select count(*) from duckdb_tables() where database_name = 'reporting'").fetchone() == (
        0,
    )


@pytest.mark.parametrize("mode", ["incremental", "merge"])
def test_native_replaces_only_the_explicit_window(connection, mode):
    connection.execute("insert into daily values ('2026-01-03', 30)")
    for _ in range(2):
        sqlctx_rs.refresh_preaggregation(
            connection,
            "select * from (values (date '2026-01-01', 15), (date '2026-01-02', 20), (date '2026-01-03', 35)) o(dt, amount)",
            "daily",
            mode=mode,
            watermark_column="dt",
            from_watermark="2026-01-02",
            to_watermark="2026-01-02",
            lookback="1 day",
        )
        assert amounts(connection) == [(15,), (20,), (30,)]
