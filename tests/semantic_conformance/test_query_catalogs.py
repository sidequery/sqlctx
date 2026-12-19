"""Named catalogs remain inert until a caller selects their execution contract."""

import json

import pytest

from sqlctx import Dimension, Explore, Metric, Model, SavedQuery, SecurityPolicy, Segment, SemanticLayer
from sqlctx.core.semantic_layer import SecurityError
from sqlctx.core.table_calculation import TableCalculation
from sqlctx.rust_bridge import compile_semantic_input, rewrite_semantic_input
from sqlctx.semantic_handoff import graph_to_semantic_input
from tests.semantic_conformance import test_active_explores

account_layer = test_active_explores.layer


@pytest.fixture(params=["python", "rust"])
def layer(request):
    if request.param == "rust":
        pytest.importorskip("sqlctx_rs", reason="Catalog acceptance requires the real extension")
    layer = SemanticLayer(engine=request.param, fallback=False, auto_register=False, enforce_visibility=True)
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            dimensions=[Dimension(name="status", type="categorical"), Dimension(name="amount", type="numeric")],
            metrics=[Metric(name="revenue", agg="sum", sql="amount")],
            security=SecurityPolicy(row_filters=["tenant = {{ user.tenant }}"]),
            invariant_filters=["not deleted"],
        )
    )
    layer.graph.add_explore(
        Explore(
            name="large_orders",
            model="orders",
            default_metrics=["revenue"],
            allowed_metrics=["revenue"],
            filters=["amount > 15"],
            max_limit=10,
        )
    )
    layer.graph.add_saved_query(
        SavedQuery(name="paid", metrics=["orders.revenue"], filters=["orders.status = 'paid'"], limit=1)
    )
    layer.graph.add_saved_query(SavedQuery(name="large", explore="large_orders", metrics=["revenue"]))
    layer.graph.add_table_calculation(TableCalculation(name="doubled", type="formula", expression="${revenue} * 2"))
    layer.adapter.execute(
        "create table orders(id integer, amount integer, status varchar, tenant varchar, deleted boolean)"
    )
    layer.adapter.execute(
        "insert into orders values (1,10,'paid','a',false), (2,20,'paid','a',false), "
        "(3,50,'paid','a',true), (4,100,'paid','b',false), (5,7,'pending','a',false)"
    )
    try:
        yield layer
    finally:
        layer.adapter.close()


def rows(layer, **query):
    sql = layer.compile(user_attributes={"tenant": "a"}, **query)
    assert layer.last_engine_selection["engine"] == layer.engine
    return layer.adapter.execute(sql).fetchall()


def test_unused_catalogs_do_not_block_strict_query_or_mutate_source(layer):
    before = graph_to_semantic_input(layer.graph)
    assert rows(layer, metrics=["orders.revenue"]) == [(37,)]
    assert graph_to_semantic_input(layer.graph) == before
    assert all(before[name] for name in ("table_calculations", "explores", "saved_queries"))


def test_resolved_saved_query_keeps_filters_and_immutability(layer):
    before = graph_to_semantic_input(layer.graph)
    assert rows(layer, saved_query="paid") == [(30,)]
    with pytest.raises(ValueError, match="immutable"):
        rows(layer, saved_query="paid", filters=[])
    assert graph_to_semantic_input(layer.graph) == before


def test_catalogs_do_not_disable_mandatory_policy(layer):
    with pytest.raises(SecurityError):
        layer.compile(metrics=["orders.revenue"])


def test_saved_query_visibility_is_checked_before_dispatch(layer):
    layer.graph.saved_queries["paid"].visibility = "private"
    with pytest.raises(ValueError, match="not public"):
        rows(layer, saved_query="paid")


def test_invalid_active_saved_query_is_not_treated_as_unused(layer):
    layer.graph.saved_queries["paid"].metrics = ["orders.missing"]
    with pytest.raises(ValueError):
        rows(layer, saved_query="paid")


@pytest.mark.parametrize("query", [{"explore": "large_orders"}, {"saved_query": "large"}])
def test_active_explore_is_enforced(layer, query):
    assert rows(layer, **query) == [(20,)]


@pytest.mark.parametrize("layer", ["rust"], indirect=True)
def test_rewrite_preserves_policies_with_unused_catalogs(layer):
    before = graph_to_semantic_input(layer.graph)
    sql = rewrite_semantic_input(
        layer.graph, "select orders.revenue from metrics", user_attributes={"tenant": "a"}, enforce_visibility=True
    )
    assert layer.adapter.execute(sql).fetchall() == [(37,)]
    assert graph_to_semantic_input(layer.graph) == before


@pytest.mark.parametrize("layer", ["rust"], indirect=True)
@pytest.mark.parametrize(
    "field,value,expected",
    [
        ("explore", "large_orders", [(20,)]),
        ("saved_query", "paid", [(30,)]),
        ("table_calculations", ["doubled"], [(37, 74)]),
    ],
)
def test_raw_active_catalog_requests_are_never_ignored(layer, field, value, expected):
    request = {"user_attributes": {"tenant": "a"}, field: value}
    if field != "saved_query":
        request["metrics"] = ["orders.revenue"]
    sql = compile_semantic_input(layer.graph, request)
    assert layer.adapter.execute(sql).fetchall() == expected
    runtime = pytest.importorskip("sqlctx_rs")
    with pytest.raises(ValueError, match=f"rewrite.context.{field}") as caught:
        runtime.rewrite_with_semantic_input_context(
            json.dumps(graph_to_semantic_input(layer.graph)),
            "select orders.revenue from metrics",
            json.dumps({"user_attributes": {"tenant": "a"}, field: value}),
        )
    assert isinstance(caught.value, runtime.UnsupportedSemanticFeaturesError)
    assert caught.value.capabilities == [f"rewrite.context.{field}"]


def native_rows(layer, **request):
    """Call Rust directly so neither Python resolution nor fallback can satisfy the contract."""
    runtime = pytest.importorskip("sqlctx_rs")
    source = json.dumps(graph_to_semantic_input(layer.graph))
    query = json.dumps({"user_attributes": {"tenant": "a"}, "enforce_visibility": True, **request})
    assert runtime.validate_with_semantic_input(source, query) == []
    return layer.adapter.execute(runtime.compile_with_semantic_input(source, query)).fetchall()


@pytest.mark.parametrize("account_layer", ["rust"], indirect=True)
def test_raw_named_contracts_apply_defaults_and_preserve_the_authorized_base_population(account_layer):
    layer = account_layer
    assert native_rows(layer, explore="account_sales") == [(30,)]
    assert native_rows(layer, explore="account_sales", filters=[]) == [(70,)]
    assert native_rows(layer, explore="account_sales", filters=[], parameter_values={"minimum": 1}) == [(40,)]
    assert native_rows(layer, saved_query="all_sales") == [(70,)]
    layer.graph.saved_queries["all_sales"].parameters = {"minimum": 1}
    assert native_rows(layer, saved_query="all_sales") == [(40,)]
    explore = layer.graph.explores["account_sales"]
    explore.default_order_by = ["orders.revenue desc"]
    explore.default_dimensions = ["tier"]
    explore.default_limit = 1
    assert native_rows(layer, explore="account_sales", filters=[]) == [("retail", 40)]
    assert native_rows(layer, explore="account_sales", filters=["upper(tier) = 'BUSINESS'"]) == [("business", 30)]
    assert native_rows(layer, explore="account_sales", metrics=[], filters=[], order_by=["tier"], limit=2) == [
        ("business",),
        ("empty",),
    ]


@pytest.mark.parametrize("account_layer", ["rust"], indirect=True)
@pytest.mark.parametrize(
    "request_fields,match",
    [
        ({"metrics": []}, "must select at least one"),
        ({"metrics": ["missing"]}, "does not allow metric"),
        ({"dimensions": ["id"]}, "does not allow dimension"),
        ({"filters": ["coalesce(id, 0) > 1"]}, "does not allow filter"),
        ({"filters": ["EXISTS (SELECT 1 WHERE accounts.id = 1)"]}, "does not allow filter"),
        ({"order_by": ["abs(id) desc"]}, "does not allow ordering"),
        ({"order_by": ["tier"]}, "must be selected"),
        ({"limit": 21}, "exceeds max_limit"),
        ({"consumption_base_model": "orders"}, "supply their own base"),
        ({"saved_query": "all_sales"}, "immutable"),
    ],
)
def test_raw_explore_contract_rejections_apply_to_validation_and_compilation(account_layer, request_fields, match):
    runtime = pytest.importorskip("sqlctx_rs")
    source = json.dumps(graph_to_semantic_input(account_layer.graph))
    query = json.dumps({"explore": "account_sales", "user_attributes": {"tenant": "a"}, **request_fields})
    for entrypoint in (runtime.validate_with_semantic_input, runtime.compile_with_semantic_input):
        with pytest.raises(ValueError, match=match):
            entrypoint(source, query)


@pytest.mark.parametrize("layer", ["rust"], indirect=True)
@pytest.mark.parametrize("override", [{"filters": []}, {"limit": 0}, {"parameter_values": {}}, {"ungrouped": True}])
def test_raw_saved_query_cannot_be_overridden(layer, override):
    with pytest.raises(ValueError, match="immutable"):
        native_rows(layer, saved_query="paid", **override)


@pytest.mark.parametrize("layer", ["rust"], indirect=True)
@pytest.mark.parametrize(
    "catalog,entry", [("saved_queries", "large"), ("explores", "large_orders"), ("models", "orders")]
)
def test_raw_saved_query_checks_visibility_along_the_named_path(layer, catalog, entry):
    getattr(layer.graph, catalog)[entry].visibility = "private"
    error = pytest.importorskip("sqlctx_rs").SecurityError if catalog == "models" else ValueError
    with pytest.raises(error, match="not public"):
        native_rows(layer, saved_query="large")
    assert native_rows(layer, saved_query="large", enforce_visibility=False) == [(20,)]


@pytest.mark.parametrize("layer", ["rust"], indirect=True)
def test_raw_saved_query_honors_inactive_source_and_missing_references(layer):
    layer.graph.saved_queries["paid"].metadata = {
        "metricflow": {"executable": False, "compatibility_message": "unsupported source"}
    }
    with pytest.raises(ValueError, match="unsupported source"):
        native_rows(layer, saved_query="paid")
    with pytest.raises(ValueError, match="missing"):
        native_rows(layer, explore="missing")


@pytest.mark.parametrize("layer", ["rust"], indirect=True)
def test_raw_explore_qualifies_segments_and_applies_calculations_to_final_output(layer):
    layer.graph.models["orders"].segments.append(Segment(name="pending", sql="{model}.status = 'pending'"))
    layer.graph.explores["large_orders"].filters = ["amount > 5"]
    assert native_rows(layer, explore="large_orders", segments=["pending"], table_calculations=["doubled"]) == [(7, 14)]


@pytest.mark.parametrize("layer", ["rust"], indirect=True)
def test_raw_explore_preserves_graph_metric_names(layer):
    layer.graph.add_metric(Metric(name="grand_total", type="derived", sql="orders.revenue * 2"))
    explore = layer.graph.explores["large_orders"]
    explore.default_metrics = ["grand_total"]
    explore.allowed_metrics = ["grand_total"]
    explore.allowed_order_by = ["grand_total"]
    assert native_rows(layer, explore="large_orders", order_by=["grand_total desc"]) == [(40,)]


@pytest.mark.parametrize("layer", ["rust"], indirect=True)
def test_stored_catalog_sql_keeps_source_dialect_when_caller_uses_another(layer):
    explore = layer.graph.explores["large_orders"]
    explore.filters = ["`amount` > 5"]
    explore.default_filters = ["`status` = 'paid'"]
    explore.default_order_by = ["`orders`.`revenue` DESC"]
    explore.allowed_filter_fields = ["status"]
    layer.graph.saved_queries["paid"].filters = ["`orders`.`status` = 'paid'"]
    runtime = pytest.importorskip("sqlctx_rs")
    source = json.dumps(graph_to_semantic_input(layer.graph, input_dialect="bigquery"))
    for request, expected in [
        ({"explore": "large_orders"}, [(30,)]),
        ({"saved_query": "paid"}, [(30,)]),
        ({"explore": "large_orders", "filters": ["[status] = 'pending'"], "order_by": ["[revenue] DESC"]}, [(7,)]),
    ]:
        query = json.dumps({"user_attributes": {"tenant": "a"}, "query_dialect": "tsql", **request})
        assert runtime.validate_with_semantic_input(source, query) == []
        assert layer.adapter.execute(runtime.compile_with_semantic_input(source, query)).fetchall() == expected


@pytest.mark.parametrize("layer", ["rust"], indirect=True)
@pytest.mark.parametrize("definitions", [[42], [{}], [{"name": ""}], [{"name": "same"}, {"name": "same"}]])
def test_invalid_catalog_identity_is_rejected(layer, definitions):
    runtime = pytest.importorskip("sqlctx_rs")
    source = graph_to_semantic_input(layer.graph)
    source["explores"] = definitions
    with pytest.raises(ValueError):
        runtime.compile_with_semantic_input(
            json.dumps(source), json.dumps({"metrics": ["orders.revenue"], "user_attributes": {"tenant": "a"}})
        )


NATIVE_MODELS = """
models:
  - name: orders
    table: orders
    primary_key: id
    dimensions: [{name: status, type: categorical}, {name: amount, type: numeric}]
    metrics: [{name: revenue, agg: sum, sql: amount}]
    required_filters: [amount]
parameters:
  - {name: minimum, type: number, default_value: 15}
"""
NATIVE_CATALOG = """
explores:
  - name: sales
    model: orders
    allowed_metrics: [revenue]
    allowed_filter_fields: [status]
    default_metrics: [revenue]
    default_filters: ["status = 'paid'"]
    filters: ["amount > {{ minimum }}"]
    max_limit: 10
saved_queries:
  - name: all_sales
    explore: sales
    parameters: {minimum: 0}
    metrics: [revenue]
"""


@pytest.mark.parametrize("layer", ["rust"], indirect=True)
def test_native_yaml_consumption_contracts_enforce_required_filters_after_resolution(layer):
    native = pytest.importorskip("sqlctx_rs")
    source = NATIVE_MODELS + NATIVE_CATALOG
    for query, expected in [("explore: sales", [(170,)]), ("saved_query: all_sales", [(187,)])]:
        assert native.validate_query_with_yaml(source, query) == []
        assert layer.adapter.execute(native.compile_with_yaml(source, query)).fetchall() == expected
    for operation in (native.validate_query_with_yaml, native.compile_with_yaml):
        with pytest.raises(ValueError, match="immutable"):
            operation(source, "saved_query: all_sales\nfilters: []")
        with pytest.raises(ValueError, match="not public"):
            operation(
                source.replace("table: orders", "table: orders\n    visibility: private"),
                "explore: sales\nenforce_visibility: true",
            )
        with pytest.raises(ValueError, match="does not allow filter"):
            operation(source, "explore: sales\nfilters: ['amount > 100']")


def test_mixed_native_sources_preserve_named_catalogs_and_reject_duplicates(tmp_path):
    from sqlctx.rust_bridge import load_graph_from_directory_with_rust

    native = pytest.importorskip("sqlctx_rs")
    (tmp_path / "orders.yml").write_text(NATIVE_MODELS)
    (tmp_path / "catalog.sql").write_text(f"---\n{NATIVE_CATALOG}\n---\n")
    document = json.loads(native.load_graph_from_directory(str(tmp_path)))
    assert document["explores"][0]["name"] == "sales"
    assert document["saved_queries"][0]["parameters"] == {"minimum": 0}
    graph = load_graph_from_directory_with_rust(tmp_path)
    assert graph.explores["sales"].default_metrics == ["revenue"]
    assert graph.saved_queries["all_sales"].parameters == {"minimum": 0}
    (tmp_path / "other.yml").write_text(NATIVE_CATALOG)
    with pytest.raises(ValueError, match="Duplicate explores"):
        native.load_graph_from_directory(str(tmp_path))
