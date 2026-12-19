"""Run SQL through the public strict-Rust boundary with SQLGlot absent."""

import pytest

from sqlctx import Dimension, Metric, Model, SecurityPolicy, SemanticLayer
from sqlctx.core.semantic_layer import SecurityError
from sqlctx.core.transport_security import rewrite_transport_sql
from sqlctx.sql.query_rewriter import QueryRewriter

pytest.importorskip("sqlctx_rs")


@pytest.fixture
def layer():
    with SemanticLayer(engine="rust", fallback=False, auto_register=False) as layer:
        layer.add_model(
            Model(
                name="orders",
                table="raw_orders",
                primary_key="id",
                dimensions=[Dimension(name="tenant", type="numeric")],
                metrics=[Metric(name="revenue", agg="sum", sql="amount")],
            )
        )
        layer.adapter.execute("create table raw_orders as select * from (values (1,1,42),(2,2,7)) t(id,tenant,amount)")
        yield layer


def test_semantic_query_explanation_and_plain_sql(layer):
    query = "with totals as (select tenant, revenue from orders) select sum(revenue) from totals"
    assert layer.explain_sql(query).chosen_plan == "rust_semantic_rewriter"
    assert layer.sql(query).fetchone() == (49,)
    assert layer.last_engine_selection == {"engine": "rust", "reason": None}
    plain = "select '; aggregate(x)' as label, sum(amount) from raw_orders; -- comment"
    report = layer.explain_sql(plain)
    assert report.chosen_plan == "passthrough_plain_sql"
    assert report.rewritten_sql == plain
    assert layer.sql(plain).fetchone() == ("; aggregate(x)", 49)


def test_direct_native_rewriter_keeps_user_cte_scope(layer):
    rewriter = QueryRewriter(layer.graph, use_rust_rewriter=True, rust_no_fallback=True)
    sql = "with orders_cte as (select orders.revenue from metrics) select revenue from orders_cte"
    assert not rewriter.would_use_yardstick_rewrite(sql)
    assert rewriter.would_use_yardstick_rewrite("select aggregate(revenue) from orders")
    plan = rewriter.explain(sql)
    assert plan.chosen_plan == "rust_semantic_rewriter"
    assert plan.rewritten_sql == rewriter.rewrite(sql)
    assert layer.adapter.execute(plan.rewritten_sql).fetchall() == [(49,)]


def test_tenant_attributes_reach_compiler(layer):
    layer.graph.models["orders"].security = SecurityPolicy(row_filters=["tenant = {{ user.tenant }}"])
    query = "select revenue from orders"
    assert layer.sql(query, user_attributes={"tenant": 1}).fetchone() == (42,)
    assert layer.sql(query, user_attributes={"tenant": 2}).fetchone() == (7,)
    assert layer.sql("select 1 as ok union all select 2 as ok").fetchall() == [(1,), (2,)]


@pytest.mark.parametrize(
    ("query", "error"),
    [
        ("select * from raw_orders", "non-semantic source"),
        ("with scoped as (select amount from raw_orders) select * from scoped", "non-semantic source"),
        ("select * from range(3)", "non-semantic source"),
        ("select revenue from orders where exists (select 1 from orders)", "predicate subquery"),
        ("select (select 1 from orders limit 1), revenue from orders", "projection subquery"),
        ("select 1 into raw_orders", "non-read"),
        ("delete from raw_orders", "SELECT"),
        ("select 1; select 2", "SELECT"),
        ("select aggregate(revenue) from orders", "Yardstick"),
    ],
)
def test_controls_still_apply_to_nonstrict_transports(layer, query, error):
    layer.enforce_visibility = True
    with pytest.raises(SecurityError, match=error):
        rewrite_transport_sql(layer, query, transport="test", user_attributes=None, strict=False)


def test_implicit_yardstick_measure(layer):
    layer.graph.models["orders"].metadata = {"yardstick": {}}
    query = "select revenue from orders"
    assert layer.explain_sql(query).chosen_plan == "yardstick_semantic_sql"
    assert layer.sql(query).fetchone() == (49,)
    layer.enforce_visibility = True
    with pytest.raises(SecurityError, match="Yardstick"):
        layer.sql(query)


@pytest.mark.parametrize(
    ("query", "error"),
    [
        ("select *", "requires a FROM"),
        ("select from orders", "at least one"),
        ("select 1; select 2", "Multiple statements"),
        ("delete from raw_orders", "Only SELECT"),
    ],
)
def test_query_framing(layer, query, error):
    with pytest.raises(ValueError, match=error):
        layer.explain_sql(query)
    assert layer.explain_sql(query, strict=False).rewritten_sql == query
