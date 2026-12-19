"""Ownership of complete aggregates created inside a layer context."""

import pytest

from sqlctx import Metric, Model, SemanticLayer
from sqlctx.semantic_handoff import graph_to_semantic_input


def paid_rows():
    return Metric(name="paid", sql="COUNT(*)", sql_is_complete=True, filters=["status = 'paid'"])


@pytest.mark.parametrize("engine", ["python", "rust"])
@pytest.mark.parametrize("attach", ["constructor", "append", "owned_graph"])
def test_filtered_complete_metric_has_exactly_one_owner(engine, attach):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    with SemanticLayer(engine=engine, fallback=False, auto_register=False) as layer:
        orders = Model(
            name="orders",
            table="order_rows",
            primary_key="id",
            metrics=[paid_rows()] if attach == "constructor" else [],
        )
        if attach == "append":
            orders.metrics.append(paid_rows())
        if attach == "owned_graph":
            layer.graph.add_metric(paid_rows(), model_name="orders")

        snapshot = graph_to_semantic_input(layer.graph)
        if attach == "owned_graph":
            assert snapshot["metric_owners"] == {"paid": "orders"}
            assert [metric["name"] for metric in snapshot["metrics"]] == ["paid"]
            reference = "paid"
        else:
            assert snapshot["metric_owners"] == {}
            assert snapshot["metrics"] == []
            assert [metric["name"] for metric in snapshot["models"][0]["metrics"]] == ["paid"]
            reference = "orders.paid"

        layer.adapter.execute("""
            create table order_rows(id integer, status varchar);
            insert into order_rows values (1, 'paid'), (2, 'other'), (3, 'paid'), (4, null)
        """)
        sql = layer.compile(metrics=[reference])
        assert layer.last_engine_selection == {"engine": engine, "reason": None}
        assert layer.adapter.execute(sql).fetchall() == [(2,)]


def test_model_filter_does_not_claim_same_named_standalone_metric():
    with SemanticLayer(auto_register=False) as layer:
        standalone = Metric(name="paid", sql="SUM(orders.amount)", sql_is_complete=True)
        orders = Model(name="orders", table="order_rows", primary_key="id", metrics=[paid_rows()])
        assert layer.graph.get_metric("paid") is standalone
        assert orders.get_metric("paid") is not standalone
        assert layer.graph.metric_owners == {}


def test_model_filter_does_not_block_later_standalone_registration():
    with SemanticLayer(auto_register=False) as layer:
        Model(name="orders", table="order_rows", primary_key="id", metrics=[paid_rows()])
        standalone = Metric(name="paid", type="derived", sql="orders.paid * 2")
        assert layer.graph.get_metric("paid") is standalone
