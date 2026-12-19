"""Native current-time freezing preserves execution types and the original SQL around calls."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import duckdb
import pytest

from sqlctx import Metric, Model, SemanticLayer
from sqlctx.sql.native_time import freeze_current_time

pytest.importorskip("sqlctx_rs")

NOW = datetime(2026, 3, 8, 10, 30, 0, 123456, tzinfo=UTC)
ZONE = ZoneInfo("America/Los_Angeles")


def freeze(sql, **options):
    return freeze_current_time(sql, "duckdb", now=NOW, timezone=ZONE, **options)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT t.current_date, 'now()', \"now\" FROM t -- current_timestamp",
        "SELECT CURRENT_TIMESTAMP(3)",
        "CREATE VIEW v AS SELECT now()",
        "WITH t AS (SELECT 1) INSERT INTO history SELECT CURRENT_DATE FROM t",
        "SELECT now(); SELECT CURRENT_DATE",
        "SELECT 'unterminated CURRENT_DATE",
    ],
)
def test_only_calls_in_single_query_are_frozen(sql):
    assert freeze(sql) == sql


def test_preserves_unicode_and_comments_and_only_folds_exact_terms():
    sql = "SELECT 'é日本' AS label, current_date - 1 - interval 2 hour * 3, now() - interval 1 day; -- sqlctx: models=t"
    assert freeze(sql) == (
        "SELECT 'é日本' AS label, CAST('2026-03-07' AS DATE) - interval 2 hour * 3, "
        "CAST('2026-03-08 10:30:00.123456+00:00' AS TIMESTAMPTZ) - interval 1 day; -- sqlctx: models=t"
    )
    assert freeze("SELECT x - CURRENT_DATE - 1") == "SELECT x - CAST('2026-03-08' AS DATE) - 1"
    assert freeze("SELECT today() - interval '2 weeks' + interval '1' hour") == (
        "SELECT CAST('2026-02-22 01:00:00' AS TIMESTAMP)"
    )


def test_unknown_session_zone_preserves_dates_but_freezes_instants():
    sql = freeze("SELECT current_date, today(), transaction_timestamp(), get_current_timestamp()", freeze_dates=False)
    assert sql.startswith("SELECT current_date, today(), ")
    assert sql.count("CAST('2026-03-08 10:30:00.123456+00:00' AS TIMESTAMPTZ)") == 2


@pytest.mark.parametrize(
    ("dialect", "data_type"),
    [("postgres", "TIMESTAMPTZ"), ("bigquery", "TIMESTAMP"), ("tsql", "DATETIMEOFFSET")],
)
def test_explicit_freezing_respects_target_dialect(dialect, data_type):
    assert freeze_current_time("SELECT CURRENT_TIMESTAMP", dialect, now=NOW) == (
        f"SELECT CAST('2026-03-08 10:30:00.123456+00:00' AS {data_type})"
    )


def test_calendar_and_elapsed_time_differ_across_dst():
    with duckdb.connect() as connection:
        connection.execute("SET TimeZone = 'America/Los_Angeles'")
        sql = freeze("SELECT now() - interval 1 day, current_timestamp - interval 24 hours")
        day, hours = connection.execute(sql).fetchone()
        assert day.astimezone(UTC) == datetime(2026, 3, 7, 11, 30, 0, 123456, tzinfo=UTC)
        assert hours.astimezone(UTC) == datetime(2026, 3, 7, 10, 30, 0, 123456, tzinfo=UTC)


def test_native_literals_preserve_duckdb_types_and_values():
    sql = "SELECT current_date - 7, today() - interval '2 weeks', now() + interval 90 minutes"
    with duckdb.connect() as connection:
        connection.execute("SET TimeZone = 'America/Los_Angeles'")
        connection.execute("BEGIN")
        instant = connection.execute("SELECT now()").fetchone()[0]
        frozen = freeze_current_time(sql, "duckdb", now=instant, timezone=ZONE)
        assert frozen.count("CAST(") == 3
        expected = connection.execute(sql).fetchone()
        types = [column[1] for column in connection.description]
        assert connection.execute(frozen).fetchone() == expected
        assert [column[1] for column in connection.description] == types


def test_native_compilation_reads_live_clock_and_session_timezone():
    layer = SemanticLayer(auto_register=False, engine="rust", fallback=False)
    try:
        layer.add_model(Model(name="events", table="events", primary_key="id", metrics=[Metric(name="n", agg="count")]))
        layer.conn.execute("CREATE TABLE events(id INTEGER)")
        layer.conn.execute("SET TimeZone = 'America/Los_Angeles'")
        query = {"metrics": ["events.n"], "post_process": "SELECT current_date, now() FROM ({inner})"}
        layer.clock = lambda: datetime(2026, 3, 8, 1, tzinfo=UTC)
        assert layer.query(**query).fetchone()[0] == date(2026, 3, 7)
        layer.conn.execute("SET TimeZone = 'UTC'")
        assert layer.query(**query).fetchone()[0] == date(2026, 3, 8)
        layer.clock = lambda: NOW
        assert layer.query(**query).fetchone()[1] == NOW
        assert layer.last_engine_selection == {"engine": "rust", "reason": None}
    finally:
        layer.adapter.close()
