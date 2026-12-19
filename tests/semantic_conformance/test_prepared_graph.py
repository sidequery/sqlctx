"""Repeated native compilation must see both live edits and fresh request state."""

from datetime import UTC, datetime

import pytest

from sqlctx import Dimension, Metric, Model, Parameter, PreAggregation, SecurityPolicy, Segment, SemanticLayer
from sqlctx.core.semantic_layer import SecurityError
from sqlctx.validation import QueryValidationError


@pytest.fixture
def layer():
    pytest.importorskip("sqlctx_rs")
    result = SemanticLayer(engine="rust", fallback=False, auto_register=False)
    result.add_model(
        Model(
            name="sales",
            table="sales",
            primary_key="id",
            dimensions=[Dimension(name="tenant", type="numeric")],
            metrics=[Metric(name="total", agg="sum", sql="amount")],
        )
    )
    result.conn.execute("create table sales as select * from (values (1, 1, 10), (2, 2, 30)) t(id, tenant, amount)")
    try:
        yield result
    finally:
        result.adapter.close()


def total(layer, **options):
    sql = layer.compile(metrics=["sales.total"], **options)
    assert layer.last_engine_selection == {"engine": "rust", "reason": None}
    return layer.conn.execute(sql).fetchall()


def test_nested_edits_and_replacements(layer):
    model = layer.graph.models["sales"]
    assert total(layer) == [(40,)]
    model.metrics[0].sql = "amount * 2"
    assert total(layer) == [(80,)]
    model.metrics[:] = [Metric(name="total", agg="max", sql="amount")]
    assert total(layer) == [(30,)]
    model.metrics.clear()
    with pytest.raises(QueryValidationError, match="total"):
        total(layer)
    model.metrics.append(Metric(name="total", agg="min", sql="amount"))
    assert total(layer) == [(10,)]
    model.invariant_filters.append("tenant = 2")
    assert total(layer) == [(30,)]


def test_policy_changes_and_alternating_callers(layer):
    model = layer.graph.models["sales"]
    assert total(layer) == [(40,)]
    model.security = SecurityPolicy(row_filters=["tenant = {{ user.tenant }}"])
    attributes = {"tenant": 1}
    assert total(layer, user_attributes=attributes) == [(10,)]
    attributes["tenant"] = 2
    assert total(layer, user_attributes=attributes) == [(30,)]
    with pytest.raises(SecurityError):
        total(layer)
    model.security.row_filters[0] = "tenant <> {{ user.tenant }}"
    assert total(layer, user_attributes=attributes) == [(10,)]
    model.security.access = False
    with pytest.raises(SecurityError):
        total(layer, user_attributes=attributes)


def test_segments_are_bound_on_a_request_copy(layer):
    layer.graph.add_parameter(Parameter(name="minimum", type="number", default_value=5))
    layer.graph.models["sales"].segments.append(Segment(name="large", sql="amount >= {{ minimum }}"))
    for params, expected in [({"minimum": 20}, 30), ({}, 40), ({"minimum": 50}, None), ({"minimum": 20}, 30)]:
        assert total(layer, segments=["sales.large"], parameters=params) == [(expected,)]
    assert total(layer) == [(40,)]


def test_freeze_uses_each_requests_clock(layer):
    layer.clock = lambda: datetime(2025, 1, 1, tzinfo=UTC)
    query = {"metrics": ["sales.total"], "post_process": "select now(), total from ({inner})"}
    first = layer.conn.execute(layer.compile(**query)).fetchone()
    layer.clock = lambda: datetime(2026, 1, 1, tzinfo=UTC)
    second = layer.conn.execute(layer.compile(**query)).fetchone()
    assert first[0] == datetime(2025, 1, 1, tzinfo=UTC)
    assert second[0] == datetime(2026, 1, 1, tzinfo=UTC)


def test_rollup_edit_and_parameter_changes_replan_the_same_graph(layer):
    model = layer.graph.models["sales"]
    model.pre_aggregations.append(PreAggregation(name="by_tenant", dimensions=["tenant"], measures=["total"]))
    layer.conn.execute("create table sales_preagg_by_tenant as select tenant, amount as total_raw from sales")
    query = {"metrics": ["sales.total"], "dimensions": ["sales.tenant"], "use_preaggregations": True}
    for limit in (1, 2, 0, 1):
        sql = layer.compile(**query, limit=limit)
        assert "sales_preagg_by_tenant" in sql
        assert len(layer.conn.execute(sql).fetchall()) == limit
    model.security = SecurityPolicy(row_filters=["tenant = {{ user.tenant }}"])
    sql = layer.compile(**query, user_attributes={"tenant": 2})
    assert "sales_preagg_by_tenant" not in sql
    assert layer.conn.execute(sql).fetchall() == [(2, 30)]
    model.security = None
    assert "sales_preagg_by_tenant" in layer.compile(**query)
    model.pre_aggregations.clear()
    assert "sales_preagg_by_tenant" not in layer.compile(**query)


def test_graph_and_definition_replacements(layer):
    assert total(layer) == [(40,)]
    layer.graph.models = {"sales": layer.graph.models["sales"].model_copy(deep=True)}
    model = layer.graph.models["sales"]
    model.metrics[0].sql = "amount + 1"
    assert total(layer) == [(42,)]
    model.metrics[0].filters = ["tenant = 2"]
    assert total(layer) == [(31,)]
    model.required_filters.append("tenant")
    with pytest.raises(ValueError, match="must filter"):
        total(layer)
    assert total(layer, filters=["sales.tenant = 1"]) == [(None,)]


def test_joined_filters_preserve_boolean_groups_and_aggregate_scope():
    pytest.importorskip("sqlctx_rs")
    from scripts.benchmark_semantic_sql_planner import _build_layer

    with _build_layer(1000, engine="rust") as layer:
        for tier in ("premium", "standard", "premium"):
            rows = layer.query(
                metrics=["orders.revenue"],
                dimensions=["customers.region"],
                filters=[
                    f"customers.tier = '{tier}' AND (orders.status = 'completed' OR orders.status = 'pending')",
                    "orders.revenue > 20000",
                ],
                use_preaggregations=False,
            ).fetchall()
            expected = layer.conn.execute(
                "select c.region, sum(o.amount) from orders o join customers c on o.customer_id = c.id "
                "where c.tier = ? and o.status in ('completed', 'pending') group by c.region having sum(o.amount) > 20000",
                [tier],
            ).fetchall()
            assert expected and sorted(rows) == sorted(expected)
            assert layer.last_engine_selection == {"engine": "rust", "reason": None}


def test_query_log_tracks_native_population_and_grains():
    pytest.importorskip("sqlctx_rs")
    from scripts.benchmark_semantic_sql_planner import _build_layer

    layer = _build_layer(None, engine="rust")
    try:
        for filters, models in [([], "orders"), (["customers.tier = 'premium'"], "customers,orders"), ([], "orders")]:
            sql = layer.compile(
                metrics=["orders.revenue"],
                dimensions=["orders.status", "orders.order_date__month"],
                filters=filters,
                use_preaggregations=False,
            )
            assert sql.splitlines()[-1] == (
                f"-- sqlctx: models={models} metrics=orders.revenue "
                "dimensions=orders.order_date,orders.status granularities=month"
            )
            assert layer.last_engine_selection == {"engine": "rust", "reason": None}
    finally:
        layer.adapter.close()
