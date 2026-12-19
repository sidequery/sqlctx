"""Independent aggregates preserve defaults and private input names when groups combine."""

import pytest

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
                dimensions=[
                    Dimension(name="period", type="categorical"),
                    Dimension(name="revenue", type="categorical"),
                    Dimension(name="sales_revenue", type="categorical"),
                ],
                metrics=[Metric(name="target", agg="sum", sql="target")],
            )
        )
        layer.add_model(
            Model(
                name="sales",
                table="sales",
                primary_key="id",
                relationships=[Relationship(name="periods", type="many_to_one", foreign_key="period_id")],
            )
        )
        layer.adapter.execute("""
            create table periods(id integer, period varchar, target integer, revenue varchar, sales_revenue varchar);
            insert into periods values (1, 'a', 2, 'x', 'p'), (2, 'b', 4, 'x', 'q'), (3, 'c', 8, 'y', 'p');
            create table sales(id integer, period_id integer, amount integer);
            insert into sales values (1, 1, 2), (2, 1, 4), (3, 2, null);
        """)
        yield layer


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("calculation", ["derived", "ratio"])
def test_cross_source_defaults_for_null_and_missing_child_groups(layer, complete, calculation):
    leaf = {"sql": "sum(amount)", "sql_is_complete": True} if complete else {"sql": "amount", "agg": "sum"}
    formula = (
        {"sql": "sales.revenue + periods.target"}
        if calculation == "derived"
        else {"numerator": "sales.revenue", "denominator": "periods.target"}
    )
    layer.graph.models["sales"].metrics.append(Metric(name="revenue", fill_nulls_with=8, **leaf))
    layer.add_metric(Metric(name="result", type=calculation, **formula))
    sql = layer.compile(metrics=["result"], dimensions=["periods.period"], order_by=["periods.period"])
    assert layer.last_engine_selection["engine"] == layer.engine
    expected = [("a", 8), ("b", 12), ("c", 16)] if calculation == "derived" else [("a", 3), ("b", 2), ("c", 1)]
    assert layer.adapter.execute(sql).fetchall() == expected


def test_hidden_metric_owner_prefix_does_not_mask_dimension(layer):
    layer.graph.models["sales"].metrics.append(Metric(name="revenue", agg="sum", sql="amount"))
    layer.add_metric(Metric(name="result", type="derived", sql="sales.revenue + periods.target"))
    dimensions = ["periods.revenue", "periods.sales_revenue"]
    sql = layer.compile(metrics=["result"], dimensions=dimensions, order_by=dimensions)
    assert layer.last_engine_selection["engine"] == layer.engine
    assert layer.adapter.execute(sql).fetchall() == [("x", "p", 8), ("x", "q", None), ("y", "p", None)]


def test_ownerless_graph_metric_keeps_name_beside_colliding_dimension(layer):
    layer.graph.models["sales"].metrics.append(Metric(name="total", agg="sum", sql="amount", fill_nulls_with=0))
    layer.add_metric(Metric(name="revenue", type="derived", sql="sales.total + periods.target"))
    sql = layer.compile(metrics=["revenue"], dimensions=["periods.revenue"], order_by=["periods.revenue"])
    assert layer.last_engine_selection["engine"] == layer.engine
    cursor = layer.adapter.execute(sql)
    assert [column[0] for column in cursor.description] == ["periods_revenue", "revenue"]
    assert cursor.fetchall() == [("x", 12), ("y", 8)]
