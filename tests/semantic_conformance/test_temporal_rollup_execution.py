"""Temporal wrappers preserve rollup execution and fallback semantics."""

from datetime import date

import pytest

from sqlctx import Dimension, Metric, Model, PreAggregation, SemanticLayer
from sqlctx.core.semantic_layer import PreaggregationStrictError


@pytest.fixture(params=["python", "rust"])
def layer(request):
    if request.param == "rust":
        pytest.importorskip("sqlctx_rs")
    with SemanticLayer(
        engine=request.param, fallback=False, auto_register=False, use_preaggregations=True, preagg_schema="summary"
    ) as layer:
        layer.add_model(
            Model(
                name="sales",
                table="sales",
                primary_key="id",
                dimensions=[Dimension(name="day", type="time", granularity="day")],
                metrics=[Metric(name="total", agg="sum", sql="amount"), Metric(name="n", agg="count")],
                pre_aggregations=[
                    PreAggregation(name="daily", measures=["total", "n"], time_dimension="day", granularity="day")
                ],
            )
        )
        layer.add_metric(Metric(name="running", type="cumulative", sql="sales.total"))
        layer.add_metric(Metric(name="visits", type="cumulative", sql="sales.n"))
        layer.add_metric(Metric(name="average", type="ratio", numerator="running", denominator="visits"))
        layer.add_metric(Metric(name="weighted", type="derived", sql="average + running - visits + length('visits')"))
        layer.add_metric(
            Metric(
                name="delta",
                type="time_comparison",
                base_metric="average",
                comparison_type="dod",
                calculation="difference",
            )
        )
        layer.add_metric(
            Metric(
                name="weighted_delta",
                type="time_comparison",
                base_metric="weighted",
                comparison_type="dod",
                calculation="difference",
            )
        )
        layer.adapter.execute("""
            create schema summary;
            create table sales(id integer, day date, amount integer);
            insert into sales values (1, '2024-01-01', 4), (2, '2024-01-02', 8)
        """)
        yield layer


@pytest.mark.parametrize(
    "metric, raw, materialized",
    [
        ("running", [(4, 4), (8, 12)], [(6, 6), (18, 24)]),
        ("delta", [(4, 1, 4, None), (12, 2, 6, 2)], [(6, 2, 3, None), (24, 3, 8, 5)]),
        ("weighted_delta", [(4, 1, 13, None), (12, 2, 22, 9)], [(6, 2, 13, None), (24, 3, 35, 22)]),
    ],
)
def test_window_over_qualified_rollup(layer, metric, raw, materialized):
    query = dict(metrics=[metric], dimensions=["sales.day__day"], order_by=["sales.day__day"])
    dates = [date(2024, 1, 1), date(2024, 1, 2)]
    assert layer.query(**query).fetchall() == [(day, *row) for day, row in zip(dates, raw)]
    with pytest.raises(PreaggregationStrictError, match="not built"):
        layer.query(**query, preagg_strict=True)

    # Distinct values establish that strict execution actually reads the stored states.
    layer.adapter.execute("""
        create table summary.sales_preagg_daily(day_day date, total_raw integer, n_raw integer);
        insert into summary.sales_preagg_daily values ('2024-01-01', 6, 2), ('2024-01-02', 18, 1)
    """)
    assert layer.query(**query, preagg_strict=True).fetchall() == [(day, *row) for day, row in zip(dates, materialized)]


def test_fill_ratio_before_comparing_periods(layer):
    layer.add_metric(Metric(name="zero", type="derived", sql="running - running"))
    layer.add_metric(Metric(name="rate", type="ratio", numerator="running", denominator="zero", fill_nulls_with=50))
    layer.add_metric(
        Metric(
            name="growth",
            type="time_comparison",
            base_metric="rate",
            comparison_type="dod",
            calculation="difference",
            fill_nulls_with=-1,
        )
    )
    result = layer.query(metrics=["growth"], dimensions=["sales.day__day"], order_by=["sales.day__day"])
    assert [row[1:] for row in result.fetchall()] == [(4, 50, -1), (12, 50, 0)]
