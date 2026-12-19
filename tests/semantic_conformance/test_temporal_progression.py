"""Window progression follows the query's first time axis across model boundaries."""

import pytest
import sqlglot

from sqlctx import Dimension, Metric, Model, Relationship, SemanticLayer


@pytest.fixture(params=["python", "rust"])
def layer(request):
    if request.param == "rust":
        pytest.importorskip("sqlctx_rs")
    with SemanticLayer(engine=request.param, fallback=False, auto_register=False) as layer:
        layer.add_model(
            Model(
                name="periods",
                table="periods",
                primary_key="id",
                dimensions=[Dimension(name="event_at", type="time", granularity="hour")],
            )
        )
        layer.add_model(
            Model(
                name="sales",
                table="sales",
                primary_key="id",
                dimensions=[Dimension(name="cohort", type="time", granularity="day")],
                metrics=[
                    Metric(name="amount", agg="sum", sql="amount"),
                    Metric(name="running", type="cumulative", sql="amount"),
                ],
                relationships=[Relationship(name="periods", type="many_to_one", foreign_key="period_id")],
            )
        )
        layer.adapter.execute("""
            create table periods(id integer, event_at timestamp);
            insert into periods values
                (1, '2025-01-02 01:00:00'), (2, '2025-01-02 02:00:00'), (3, '2025-01-02 04:00:00');
            create table sales(id integer, period_id integer, cohort date, amount integer);
            insert into sales values
                (1, 1, '2024-04-01', 2), (2, 2, '2024-04-01', 6), (3, 3, '2024-04-01', 18),
                (4, 1, '2024-05-01', 5), (5, 2, '2024-05-01', 20), (6, 3, '2024-05-01', 60);
        """)
        yield layer


def values(layer, metric, dimensions, dialect="duckdb"):
    sql = layer.compile(metrics=[metric], dimensions=dimensions, order_by=dimensions, dialect=dialect)
    assert layer.last_engine_selection["engine"] == layer.engine
    if dialect != "duckdb":
        sql = sqlglot.transpile(sql, read=dialect, write="duckdb")[0]
    result = layer.adapter.execute(sql)
    column = [field[0] for field in result.description].index(metric.split(".")[-1])
    return [row[column] for row in result.fetchall()]


def test_cumulative_can_progress_on_related_model(layer):
    assert values(layer, "sales.running", ["periods.event_at"]) == [7, 33, 111]
    assert values(layer, "sales.running", ["periods.event_at", "sales.cohort"]) == [2, 5, 8, 25, 26, 85]


def test_result_filter_binds_caller_alias_before_pagination(layer):
    sql = layer.compile(
        metrics=["sales.running"],
        dimensions=["periods.event_at"],
        aliases={"sales.running": "total"},
        filters=["total > 30"],
        order_by=["periods.event_at"],
        limit=1,
    )
    result = layer.adapter.execute(sql)
    assert [field[0] for field in result.description] == ["event_at", "amount", "total"]
    assert [row[1:] for row in result.fetchall()] == [(26, 33)]


def test_window_disjunction_requires_a_selected_dimension(layer):
    with pytest.raises(ValueError, match="Window-result filters must reference selected output fields"):
        layer.compile(
            metrics=["sales.running"],
            dimensions=["periods.event_at"],
            filters=["sales.running > 30 OR sales.cohort = DATE '2024-04-01'"],
        )


def test_comparison_predicate_filters_after_lag(layer):
    layer.add_metric(
        Metric(
            name="change",
            type="time_comparison",
            base_metric="sales.amount",
            comparison_type="prior_period",
            calculation="difference",
        )
    )
    sql = layer.compile(metrics=["change"], dimensions=["periods.event_at"], filters=["change > 10"])
    assert [row[-1] for row in layer.adapter.execute(sql).fetchall()] == [19]


@pytest.mark.parametrize("window", ["1 hour", "60 minutes", "3600 seconds"])
def test_subday_rolling_range_respects_gaps(layer, window):
    layer.graph.models["sales"].get_metric("running").window = window
    assert values(layer, "sales.running", ["periods.event_at"]) == [7, 33, 78]


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "snowflake"])
def test_prior_period_preserves_other_time_groups(layer, dialect):
    layer.add_metric(
        Metric(
            name="change",
            type="time_comparison",
            base_metric="sales.amount",
            comparison_type="prior_period",
            calculation="difference",
            fill_nulls_with=-1,
        )
    )
    expected = [-1, -1, 4, 15, 12, 40] if dialect == "snowflake" else [-1, -1, 4, 15, -1, -1]
    assert values(layer, "change", ["periods.event_at", "sales.cohort"], dialect) == expected


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "snowflake"])
@pytest.mark.parametrize("offset", ["2 hours", "120 minutes", "7200 seconds"])
def test_explicit_subday_offsets_preserve_other_time_groups(layer, dialect, offset):
    layer.add_metric(
        Metric(name="growth", type="ratio", numerator="sales.amount", denominator="sales.amount", offset_window=offset)
    )
    layer.add_metric(
        Metric(
            name="change",
            type="time_comparison",
            base_metric="sales.amount",
            comparison_type="prior_period",
            calculation="difference",
            time_offset=offset,
        )
    )
    dimensions = ["periods.event_at", "sales.cohort"]
    # At 04:00 an exact two-hour lookup sees 02:00. Row-based LAG sees 01:00.
    ratios, changes = ([9, 12], [16, 55]) if dialect == "snowflake" else ([3, 3], [12, 40])
    assert values(layer, "growth", dimensions, dialect) == [None, None, None, None, *ratios]
    assert values(layer, "change", dimensions, dialect) == [None, None, None, None, *changes]


def test_ratio_day_offset_on_hourly_lag_requires_24_rows(layer):
    layer.add_metric(
        Metric(name="growth", type="ratio", numerator="sales.amount", denominator="sales.amount", offset_window="1 day")
    )
    assert values(layer, "growth", ["periods.event_at", "sales.cohort"], "snowflake") == [None] * 6


def test_fractional_row_lag_rejected_on_hourly_axis(layer):
    layer.add_metric(
        Metric(
            name="growth",
            type="ratio",
            numerator="sales.amount",
            denominator="sales.amount",
            offset_window="90 minutes",
        )
    )
    with pytest.raises(ValueError, match="whole number of time buckets"):
        layer.compile(metrics=["growth"], dimensions=["periods.event_at"], dialect="snowflake")


@pytest.mark.parametrize("owner", ["periods", "sales"])
def test_cross_source_grouping_uses_window_dimension_before_join(layer, owner):
    layer.graph.models["periods"].metrics.append(Metric(name="period_count", agg="count"))
    layer.graph.models[owner].dimensions.append(
        Dimension(name="bucket", type="numeric", window="NTILE(2) OVER (ORDER BY id)")
    )
    dimension = f"{owner}.bucket"
    sql = layer.compile(
        metrics=["sales.amount", "periods.period_count"],
        dimensions=[dimension],
        order_by=[dimension],
    )
    assert layer.last_engine_selection["engine"] == layer.engine
    expected = [(1, 33, 2), (2, 78, 1)] if owner == "periods" else [(1, 26, 3), (2, 85, 3)]
    assert layer.adapter.execute(sql).fetchall() == expected


@pytest.mark.parametrize("ordering", ["sales_amount DESC", "periods_amount DESC", "event_at DESC"])
def test_cross_source_ordering_recognizes_public_names(layer, ordering):
    layer.graph.models["periods"].metrics.append(Metric(name="amount", agg="sum", sql="id"))
    sql = layer.compile(
        metrics=["sales.amount", "periods.amount"],
        dimensions=["periods.event_at__hour"],
        order_by=[ordering],
    )
    assert layer.last_engine_selection["engine"] == layer.engine
    cursor = layer.adapter.execute(sql)
    assert [column[0] for column in cursor.description] == ["event_at__hour", "sales_amount", "periods_amount"]
    assert [row[1:] for row in cursor.fetchall()] == [(78, 3), (26, 2), (7, 1)]
