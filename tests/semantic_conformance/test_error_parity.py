"""Compare rejection at the reference, compile and execution boundaries.

The public validation list is ordered and shared verbatim. Planner diagnostics
may include engine-specific locations or parser detail but must identify the
same failing field or constraint before the database receives any SQL.
"""

from contextlib import ExitStack

import pytest

from sqlctx import Dimension, Explore, Metric, Model, Relationship, SavedQuery, SecurityPolicy, SemanticLayer
from sqlctx.core.semantic_layer import SecurityError
from sqlctx.core.table_calculation import TableCalculation
from sqlctx.rust_bridge import validate_semantic_input
from sqlctx.validation import QueryValidationError, validate_query


@pytest.fixture(scope="module")
def layers():
    pytest.importorskip("sqlctx_rs", reason="Error parity compares both real compilers")
    with ExitStack() as stack:
        pair = []
        for engine in ("python", "rust"):
            layer = SemanticLayer(engine=engine, auto_register=False, fallback=False)
            stack.callback(layer.adapter.close)
            for name in ("orders", "customers"):
                layer.add_model(
                    Model(
                        name=name,
                        table=name,
                        primary_key="id",
                        dimensions=[
                            Dimension(name="status", type="categorical"),
                            Dimension(
                                name="created_at",
                                type="time",
                                granularity="day",
                                supported_granularities=["day", "month"],
                            ),
                        ],
                        metrics=[
                            Metric(name="revenue", agg="sum", sql="amount"),
                            Metric(name="count", agg="count"),
                            Metric(name="retained", type="retention", entity="id", cohort_event="status = 'new'"),
                        ],
                    )
                )
                layer.adapter.execute(
                    f"create table {name} as select 1 as id, 12 as amount, 'new' as status, date '2024-01-01' as created_at"
                )
            layer.add_metric(Metric(name="running_revenue", type="cumulative", sql="orders.revenue"))
            layer.graph.add_table_calculation(TableCalculation(name="running", type="running_total", field="revenue"))
            layer.graph.add_explore(
                Explore(
                    name="sales", model="orders", allowed_metrics=["revenue"], default_metrics=["revenue"], max_limit=10
                )
            )
            layer.graph.add_saved_query(SavedQuery(name="paid", metrics=["orders.revenue"]))
            # Prove the fixture actually executes on the requested engine before
            # testing rejection. An unavailable backend is never a passing case.
            assert layer.query(metrics=["orders.revenue"], dimensions=["orders.status"]).fetchall() == [("new", 12)]
            assert layer.last_engine_selection == {"engine": engine, "reason": None}
            pair.append(layer)
        yield pair


@pytest.fixture
def rejecting_layers(layers, monkeypatch):
    def unexpected_execution(sql, *args, **kwargs):
        pytest.fail(f"Invalid request reached database execution: {sql}")

    for layer in layers:
        monkeypatch.setattr(layer.adapter, "execute", unexpected_execution)
    return layers


@pytest.mark.parametrize(
    "metric",
    ["orders.revenue", "unknown", "revenue", "absent.revenue", "orders.status", "orders.bad.field", "customers.bad"],
)
@pytest.mark.parametrize(
    "dimension,diagnostics",
    [
        ("status", ["Dimension reference 'status'"]),
        ("orders.id", ["Dimension 'id' not found"]),
        ("orders.revenue", ["Dimension 'revenue' not found"]),
        ("absent.status", ["Model 'absent' not found"]),
        ("orders.status__day", ["Cannot apply granularity to non-time dimension 'status'"]),
        ("orders.created_at__hour", ["Invalid time granularity 'hour' for dimension 'created_at'"]),
        ("orders.created_at__fortnight", ["Invalid time granularity 'fortnight'"]),
        ("orders.missing__fortnight", ["Invalid time granularity 'fortnight'", "Dimension 'missing' not found"]),
        ("customers.status", []),
    ],
)
def test_ordered_reference_diagnostics(rejecting_layers, metric, dimension, diagnostics):
    python, rust = rejecting_layers
    metrics, dimensions = [metric], [dimension]
    errors = validate_query(metrics, dimensions, python.graph)
    assert errors == validate_semantic_input(rust.graph, metrics, dimensions)
    remaining = errors
    if metric != "orders.revenue":
        assert metric in errors[0]
        remaining = errors[1:]
    elif dimension == "customers.status":
        # Only a resolved metric adds its model to the join check.
        diagnostics = ["No join path found between models 'customers' and 'orders'"]
    assert len(remaining) == len(diagnostics)
    for error, prefix in zip(remaining, diagnostics, strict=True):
        assert error.startswith(prefix)
    expected = "Query validation failed:\n" + "\n".join(f"  - {error}" for error in errors)
    for layer in rejecting_layers:
        for operation in (layer.compile, layer.query):
            with pytest.raises(QueryValidationError) as caught:
                operation(metrics=metrics, dimensions=dimensions)
            assert str(caught.value) == expected


def test_valid_boundary_values_and_empty_reference_list(layers):
    python, rust = layers
    # Reference checks also run on catalogs with no explicit field restrictions.
    assert validate_query([], [], python.graph) == validate_semantic_input(rust.graph, [], []) == []
    for layer in layers:
        query = {"metrics": ["orders.count"], "dimensions": ["orders.created_at__month"]}
        assert layer.query(**query, limit=0, offset=0).fetchall() == []
        assert layer.query(**query, limit=1, offset=0).fetchone()[1] == 1


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_directed_joins_need_a_selected_anchor_not_a_path_between_every_pair(engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    layer = SemanticLayer(engine=engine, auto_register=False, fallback=False)
    try:
        outgoing = [
            Relationship(name=target, type="many_to_one", foreign_key=key, metadata={"reversible": False})
            for target, key in [("customers", "customer_id"), ("categories", "category_id")]
        ]
        for name in ("orders", "customers", "categories"):
            layer.add_model(
                Model(
                    name=name,
                    table=name,
                    primary_key="id",
                    dimensions=[Dimension(name="status", type="categorical")],
                    metrics=[Metric(name="revenue", agg="sum", sql="amount")],
                    relationships=outgoing if name == "orders" else [],
                )
            )
            layer.adapter.execute(
                f"create table {name} as select 1 as id, 1 as customer_id, 1 as category_id, "
                f"12 as amount, '{name}' as status"
            )
        # Alphabetical order and metric ownership both prefer a leaf here.
        assert layer.query(metrics=["customers.revenue"], dimensions=["orders.status"]).fetchall() == [("orders", 12)]
        branches = layer.query(metrics=["orders.revenue"], dimensions=["customers.status", "categories.status"])
        assert branches.fetchall() == [("customers", "categories", 12)]
        # Neither leaf can reach the other when orders isn't selected.
        with pytest.raises(
            QueryValidationError, match="No join path found between models 'categories' and 'customers'"
        ):
            layer.compile(metrics=["customers.revenue"], dimensions=["categories.status"])
    finally:
        layer.adapter.close()


def _assert_rejected(layers, query, *details, error=ValueError):
    for layer in layers:
        for operation in (layer.compile, layer.query):
            with pytest.raises(error) as caught:
                operation(**query)
            message = str(caught.value).lower()
            for detail in details:
                assert detail.lower() in message, (layer.engine, query, message)


@pytest.mark.parametrize("field", ["limit", "offset"])
@pytest.mark.parametrize("value", [-1, True, 1.5, "2"])
def test_invalid_pagination(rejecting_layers, field, value):
    _assert_rejected(rejecting_layers, {"metrics": ["orders.count"], field: value}, field)


@pytest.mark.parametrize("field", ["filters", "order_by"])
@pytest.mark.parametrize(
    "expression,details",
    [
        ("", ("invalid query expression",)),
        ("orders.status +", ("invalid query expression",)),
        ("'unfinished", ("invalid query expression",)),
        ("absent.status", ("model", "absent")),
        ("absent.orders.id", ("model", "absent")),
        ("customers.status", ("no join path", "orders", "customers")),
    ],
)
def test_invalid_expressions(rejecting_layers, field, expression, details):
    _assert_rejected(rejecting_layers, {"metrics": ["orders.count"], field: [expression]}, *details)


@pytest.mark.parametrize(
    "options,details",
    [
        ({"segments": ["missing"]}, ("segment", "missing")),
        ({"segments": ["orders.missing"]}, ("segment", "orders", "missing")),
        ({"segments": ["customers.missing"]}, ("segment", "customers", "missing")),
        ({"segments": ["absent.paid"]}, ("model", "absent")),
        ({"with_totals": True, "ungrouped": True}, ("with_totals", "ungrouped")),
        ({"with_totals": True, "limit": 1}, ("with_totals", "limit")),
        ({"with_totals": True, "offset": 0}, ("with_totals", "offset")),
        ({"post_process": "select 1"}, ("post_process", "{inner}")),
        ({"timezone": "bad zone"}, ("invalid timezone", "bad zone")),
        ({"table_calculations": ["missing"]}, ("unknown", "calculation", "missing")),
        ({"table_calculations": ["running"]}, ("running", "order_by")),
        ({"table_calculations": ["running"], "order_by": ["missing"]}, ("result column", "missing")),
        ({"table_calculations": ["running", "running"], "order_by": ["status"]}, ("duplicate", "calculation")),
    ],
)
def test_invalid_options(rejecting_layers, options, details):
    query = {"metrics": ["orders.revenue"], "dimensions": ["orders.status"], **options}
    _assert_rejected(rejecting_layers, query, *details)


@pytest.mark.parametrize(
    "query,details",
    [
        ({}, ("metric", "dimension")),
        ({"metrics": ["running_revenue"]}, ("time dimension",)),
        ({"metrics": ["orders.retained", "orders.count"]}, ("retention", "cannot be combined")),
        ({"metrics": ["orders.retained"], "dimensions": ["orders.status"]}, ("metric.retention_query_shape",)),
        ({"explore": "sales", "metrics": ["orders.count"]}, ("sales", "does not allow", "orders.count")),
        ({"explore": "sales", "limit": 11}, ("sales", "max_limit", "10")),
        ({"saved_query": "paid", "metrics": ["unknown"]}, ("paid", "immutable", "metrics")),
        ({"metrics": ["orders.missing"], "filters": ["status ="]}, ("metric", "orders.missing")),
    ],
)
def test_invalid_shapes_and_error_precedence(rejecting_layers, query, details):
    _assert_rejected(rejecting_layers, query, *details)


def test_policy_and_required_filter_precedence(rejecting_layers, monkeypatch):
    for layer in rejecting_layers:
        model = layer.graph.models["orders"]
        monkeypatch.setattr(model, "security", SecurityPolicy(row_filters=["tenant = {{ user.tenant }}"]))
        monkeypatch.setattr(model, "required_filters", ["status"])
    query = {"metrics": ["orders.revenue"], "table_calculations": ["missing"]}
    _assert_rejected(rejecting_layers, query, "must filter orders.status")
    filtered = {**query, "filters": ["orders.status = 'new'"]}
    _assert_rejected(rejecting_layers, filtered, "orders", "user_attributes", error=SecurityError)
    _assert_rejected(rejecting_layers, {**filtered, "user_attributes": {}}, "tenant", "undefined", error=SecurityError)
    _assert_rejected(rejecting_layers, {**filtered, "user_attributes": {"tenant": 1}}, "calculation", "missing")


@pytest.mark.parametrize(
    "sql,details",
    [
        ("select orders.revenue + from metrics", ("parse",)),
        ("select absent.revenue from metrics", ("model", "absent")),
        ("select orders.missing from metrics", ("orders.missing", "not found")),
        ("select orders.created_at__fortnight from metrics", ("fortnight",)),
        ("select orders.revenue, orders.status__day from metrics", ("granularity", "status")),
        ("select orders.revenue, orders.created_at__hour from metrics", ("hour", "created_at")),
        ("select orders.revenue, customers.status from metrics", ("no join path", "customers", "orders")),
        ("select orders.revenue from metrics where absent.status = 1", ("model", "absent")),
        ("select orders.revenue, orders.status from metrics order by absent.status", ("model", "absent")),
        ("select orders.revenue, orders.status from metrics order by customers.status", ("no join path", "customers")),
    ],
)
def test_semantic_sql_rejected_before_execution(rejecting_layers, sql, details):
    for layer in rejecting_layers:
        with pytest.raises(ValueError) as caught:
            layer.sql(sql)
        for detail in details:
            assert detail in str(caught.value).lower(), (layer.engine, sql, caught.value)
