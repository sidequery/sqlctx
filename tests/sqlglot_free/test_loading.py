"""Exercise native authoring and the installed CLI without external import adapters."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sqlctx import SemanticLayer, load_from_directory
from sqlctx.cli import app

pytest.importorskip("sqlctx_rs")

MODELS = Path(__file__).resolve().parents[2] / "examples/ecommerce/models"


def invoke(*args):
    return CliRunner().invoke(app, [*map(str, args), "--engine", "rust", "--no-fallback"])


def test_mixed_project():
    result = invoke("validate", MODELS, "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["rust_models"] == ["customers", "order_items", "orders", "products"]
    result = invoke(
        "query", "--models", MODELS, "--connection", "duckdb:///:memory:", "--metric", "discount_rate", "--dry-run"
    )
    assert result.exit_code == 0, result.output
    assert "discount_amount" in result.stdout and "quantity" in result.stdout


@pytest.mark.parametrize(
    "source,metric,table",
    [("products.sql", "products.product_count", "products"), ("orders.yml", "orders.revenue", "orders")],
)
def test_single_file(source, metric, table):
    result = invoke("query", "--models", MODELS / source, "--metric", metric, "--dry-run")
    assert result.exit_code == 0, result.output
    assert f"FROM {table}" in result.stdout


@pytest.mark.parametrize(
    "filename,definition",
    [
        (
            "sales.yml",
            """models:
  - name: sales
    sql: select 1 as id, 42 as amount
    primary_key: id
    sql_metrics: |
      METRIC (name revenue, agg sum, sql amount);
""",
        ),
        (
            "sales.sql",
            """---
name: sales
sql: select 1 as id, 42 as amount
primary_key: id
---
METRIC (name revenue, agg sum, sql amount);
""",
        ),
    ],
)
def test_embedded_definitions_execute(tmp_path, filename, definition):
    path = tmp_path / filename
    path.write_text(definition)
    (tmp_path / "invalid.yml").write_text("models: [")
    result = invoke("query", "--models", path, "--metric", "sales.revenue")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip().splitlines() == ["revenue", "42"]


def test_semantic_sql_cli(tmp_path):
    (tmp_path / "sales.yml").write_text(
        """models:
  - name: sales
    sql: select 1 as id, 42 as amount
    primary_key: id
    metrics:
      - name: revenue
        sql: amount
        agg: sum
"""
    )
    sql = "select sales.revenue from sales"
    result = invoke("rewrite", "--models", tmp_path, sql)
    assert result.exit_code == 0, result.output
    assert "amount" in result.stdout
    result = invoke("query", "--models", tmp_path, sql)
    assert result.exit_code == 0, result.output
    assert result.stdout.strip().splitlines() == ["revenue", "42"]


def test_sql_metric_references_sibling_model(tmp_path):
    (tmp_path / "metrics.sql").write_text("METRIC (name doubled, type derived, sql sales.revenue * 2);")
    (tmp_path / "sales.yml").write_text(
        """models:
  - name: sales
    sql: select 1 as id, 21 as amount
    primary_key: id
    metrics:
      - name: revenue
        sql: amount
        agg: sum
"""
    )
    result = invoke("query", "--models", tmp_path, "--metric", "doubled")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip().splitlines() == ["doubled", "42"]


def test_standalone_sql_graph_preserves_model_and_metrics():
    from sqlctx.rust_bridge import load_graph_from_sql_with_rust

    graph = load_graph_from_sql_with_rust((MODELS / "products.sql").read_text())
    products = graph.models["products"]
    assert products.primary_key == "product_id"
    assert products.get_metric("avg_price").sql == "price"


def test_unknown_native_field_fails_validation(tmp_path):
    (tmp_path / "bad.yml").write_text("models: [{name: orders, table: orders, primay_key: id}]")
    result = invoke("validate", tmp_path, "--json")
    assert result.exit_code == 1
    assert "primay_key" in str(json.loads(result.stdout)["errors"])


def test_sql_model_policies_survive_loading_and_execution(tmp_path):
    from sqlctx.rust_bridge import load_graph_from_sql_with_rust

    source = """MODEL (name orders, table raw_orders, primary_key order_id,
      invariant_filters ['active'], required_filters ['orders.status'],
      required_filters_or_groups ['region'], security {row_filters: ['tenant = {{ user.tenant }}']});
    DIMENSION (name status, type categorical);
    DIMENSION (name region, type categorical);
    METRIC (name revenue, sql SUM(amount));
    METRIC (name internal_revenue, visibility internal, sql SUM(amount));
    MODEL (name internal_orders, table raw_orders, visibility private);
    """
    # The standalone Rust loader resolves the whole project in Rust.
    standalone = load_graph_from_sql_with_rust(source + "MODEL (name copied, extends orders);")
    copied = standalone.models["copied"]
    assert (copied.table, copied.primary_key) == ("raw_orders", "order_id")
    assert copied.required_filters == ["status"]
    assert copied.required_filters_or_groups == ["region"]
    assert copied.invariant_filters == ["active"]
    assert copied.security.row_filters == ["tenant = {{ user.tenant }}"]
    assert copied.get_metric("internal_revenue").public is False

    (tmp_path / "orders.sql").write_text(source)
    with SemanticLayer(engine="rust", fallback=False, auto_register=False) as layer:
        load_from_directory(layer, tmp_path)
        assert layer.graph.models["internal_orders"].visibility == "private"
        orders = layer.graph.models["orders"]
        assert orders.get_metric("internal_revenue").visibility == "internal"
        layer.adapter.execute(
            """create table raw_orders as select * from (values
            (1, true, 1, 'paid', 'east', 10), (2, false, 1, 'paid', 'east', 20),
            (3, true, 2, 'paid', 'east', 40)) t(order_id, active, tenant, status, region, amount)"""
        )
        query = dict(metrics=["orders.revenue"], dimensions=["orders.region"], user_attributes={"tenant": 1})
        with pytest.raises(ValueError, match="must filter orders.status"):
            layer.compile(**query)
        assert layer.query(**query, filters=["orders.status = 'paid'"]).fetchall() == [("east", 10)]


def test_sql_project_inherits_only_omitted_fields(tmp_path):
    (tmp_path / "orders.sql").write_text(
        """MODEL (name orders, table raw_orders, primary_key order_id, default_grain month);
        METRIC (name revenue, sql SUM(amount), filters ['active']);
        """
    )
    (tmp_path / "paid.sql").write_text(
        """MODEL (name paid, extends orders, default_grain null);
        METRIC (name paid_revenue, extends revenue, filters ['paid']);
        """
    )
    with SemanticLayer(engine="rust", fallback=False, auto_register=False) as layer:
        load_from_directory(layer, tmp_path)
        paid = layer.graph.models["paid"]
        assert (paid.table, paid.primary_key, paid.default_grain) == ("raw_orders", "order_id", None)
        layer.adapter.execute(
            """create table raw_orders as select * from (values
            (1, true, true, 10), (2, true, false, 20), (3, false, true, 40)) t(order_id, active, paid, amount)"""
        )
        assert layer.query(metrics=["paid.revenue", "paid.paid_revenue"]).fetchall() == [(30, 10)]


@pytest.mark.parametrize(
    "filename,header",
    [
        ("orders.sql", "MODEL (name orders, table orders, primary_key id);"),
        ("orders.sql", "---\nname: orders\ntable: orders\nprimary_key: id\n---"),
        ("orders.yml", "models:\n- name: orders\n  table: orders\n  primary_key: id\n  sql_metrics: |"),
    ],
)
def test_sql_metric_inheritance_across_authoring_forms(tmp_path, filename, header):
    (tmp_path / filename).write_text(
        f"""{header}
        METRIC (name revenue, sql SUM(amount), visibility private);
        METRIC (name active_revenue, extends revenue, filters ['active']);
        """
    )
    with SemanticLayer(engine="rust", fallback=False, auto_register=False) as layer:
        load_from_directory(layer, tmp_path)
        child = layer.graph.models["orders"].get_metric("active_revenue")
        assert (child.agg, child.sql, child.filters, child.visibility) == ("sum", "amount", ["active"], "private")


def test_compact_sql_classifies_aggregate_expressions_and_transitive_references(tmp_path):
    (tmp_path / "orders.sql").write_text(
        """model orders from raw_orders (
          primary key (order_id)
          sum(amount) / count(*) as average
          sum(amount) filter (where active) as active_revenue
          triple * 2 as six
          revenue * 3 as triple
          sum(amount) as revenue
          'revenue' as label
        )"""
    )
    with SemanticLayer(engine="rust", fallback=False, auto_register=False) as layer:
        load_from_directory(layer, tmp_path)
        orders = layer.graph.models["orders"]
        assert [field.name for field in orders.dimensions] == ["label"]
        assert [field.name for field in orders.metrics] == ["average", "active_revenue", "six", "triple", "revenue"]
        layer.adapter.execute(
            "create table raw_orders as select * from (values (1, true, 10), (2, false, 20)) t(order_id,active,amount)"
        )
        assert layer.query(metrics=["orders.average", "orders.active_revenue", "orders.six"]).fetchall() == [
            (15, 10, 180)
        ]


def test_sql_property_quotes_preserve_expressions_and_escaped_literals(tmp_path):
    (tmp_path / "orders.sql").write_text(
        """MODEL (name orders, table raw_orders, primary_key id, description 'Mary''s orders');
        METRIC (name revenue, agg sum, sql "gross amount" - "discount", filter 'status = ''paid''');"""
    )
    with SemanticLayer(engine="rust", fallback=False, auto_register=False) as layer:
        load_from_directory(layer, tmp_path)
        assert layer.graph.models["orders"].description == "Mary's orders"
        layer.adapter.execute(
            """create table raw_orders as select * from (values (1, 'paid', 22, 5), (2, 'new', 10, 0))
            t(id, status, "gross amount", discount)"""
        )
        assert layer.query(metrics=["orders.revenue"]).fetchall() == [(17,)]


def test_project_validation_checks_unused_catalogs_without_blocking_unrelated_queries(tmp_path):
    (tmp_path / "orders.yml").write_text(
        """models:
  - name: orders
    sql: select 1 as id, 10 as amount
    primary_key: id
    metrics: [{name: revenue, agg: sum, sql: amount}]
"""
    )
    (tmp_path / "catalog.yml").write_text(
        """explores:
  - {name: shop, model: orders, default_metrics: [missing]}
saved_queries:
  - {name: dangling, metrics: [orders.unknown]}
"""
    )
    result = invoke("validate", tmp_path, "--json")
    assert result.exit_code == 1, result.output
    errors = json.loads(result.stdout)["errors"]
    assert any("Explore 'shop'" in error and "orders.missing" in error for error in errors)
    assert any("Saved query 'dangling'" in error and "orders.unknown" in error for error in errors)
    result = invoke("query", "--models", tmp_path, "--metric", "orders.revenue")
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == ["revenue", "10"]


def test_validate_explore_binds_defaults_before_checking_filter_fields(tmp_path):
    (tmp_path / "orders.yml").write_text(
        """models:
  - name: orders
    table: orders
    primary_key: id
    dimensions: [{name: amount, type: numeric}, {name: discount, type: numeric}]
    metrics: [{name: revenue, agg: sum, sql: amount}]
    required_filters: [amount]
parameters:
  - {name: minimum, type: number, default_value: 10}
"""
    )
    catalog = tmp_path / "sales.yml"
    definition = """explores:
  - name: sales
    model: orders
    default_metrics: [revenue]
    allowed_filter_fields: [amount]
    filters: ["discount < {{ minimum }}"]
    default_filters: ["amount > {{ minimum }}"]
"""
    catalog.write_text(definition)
    result = invoke("validate", tmp_path, "--json")
    assert result.exit_code == 0, result.output
    result = invoke("query", "--models", tmp_path, "--metric", "orders.revenue", "--dry-run")
    assert result.exit_code == 1, result.output
    assert "must filter orders.amount" in result.output
    catalog.write_text(definition.replace("amount >", "discount >"))
    result = invoke("validate", tmp_path, "--json")
    assert result.exit_code == 1, result.output
    assert any("not allowed" in error and "orders.discount" in error for error in json.loads(result.stdout)["errors"])
