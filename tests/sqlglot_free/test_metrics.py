"""Native metric authoring must retain aggregate semantics at execution."""

import pytest

from sqlctx import Metric, Model, SemanticLayer


def test_native_aggregate_inference_and_execution():
    native = pytest.importorskip("sqlctx_rs")
    distinct = "SUM(DISTINCT amount)"
    conditional = "SUM(CASE WHEN status = ')' THEN amount END)"
    assert native.parse_simple_metric_aggregation(distinct) is None
    with SemanticLayer(engine="rust", fallback=False) as layer:
        unique = Metric(name="unique_amount", sql=distinct)
        selected = Metric(name="selected", sql=conditional)
        assert unique.sql_is_complete and unique.agg is None and unique.sql == distinct
        assert selected.agg == "sum"
        assert selected.sql == "CASE WHEN status = ')' THEN amount END"
        Model(
            name="orders",
            sql="SELECT * FROM (VALUES (1, ')', 10), (2, ')', 10), (3, '(', 20)) t(id, status, amount)",
            primary_key="id",
            metrics=[unique, selected, Metric(name="kinds", sql="COUNT(DISTINCT status)")],
        )
        result = layer.query(metrics=["orders.unique_amount", "orders.selected", "orders.kinds"])
        assert result.fetchall() == [(30, 20, 2)]
        assert layer.last_engine_selection == {"engine": "rust", "reason": None}


def test_native_metric_dependencies():
    pytest.importorskip("sqlctx_rs")
    with SemanticLayer(engine="rust", fallback=False) as layer:
        Model(name="orders", table="orders", primary_key="id", metrics=[Metric(name="total", sql="SUM(price)")])
        metric = Metric(name="double_total", type="derived", sql="orders.total * 2")
        assert metric.get_dependencies(layer.graph) == {"orders.total"}
