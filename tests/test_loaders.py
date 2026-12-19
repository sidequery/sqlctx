"""Tests for directory loaders."""

import builtins
import sys
from pathlib import Path

import pytest

from sqlctx import Dimension, Model, Relationship, SemanticLayer
from sqlctx.loaders import _infer_relationships, load_from_directory, load_from_file


def test_cube_project_discovers_views_in_separate_files(tmp_path):
    (tmp_path / "first.yaml").write_text("views: [{name: sales, cubes: [{join_path: orders, includes: [count]}]}]")
    (tmp_path / "orders.yml").write_text(
        "cubes: [{name: orders, sql_table: orders, measures: [{name: count, type: count}]}]"
    )
    layer = SemanticLayer(auto_register=False)
    load_from_directory(layer, tmp_path)
    assert layer.graph.models["sales"]._source_file == "first.yaml"
    layer.adapter.execute("create table orders as select * from range(2)")
    assert layer.query(metrics=["sales.count"]).fetchall() == [(2,)]
    layer.adapter.close()


def test_cube_views_keep_projections_and_metadata_without_inferred_joins(tmp_path):
    import yaml

    from sqlctx.adapters.cube import CubeAdapter
    from sqlctx.fidelity import capture_import_report
    from sqlctx.formats import load_semantic_source

    (tmp_path / "cubes.yml").write_text("""
cubes:
  - name: orders
    sql_table: orders
    dimensions: [{name: customer_id, type: number, sql: customer_id}]
  - name: customers
    sql_table: customers
    dimensions:
      - {name: id, type: number, sql: id, primary_key: true}
      - {name: region, type: string, sql: region}
""")
    (tmp_path / "views.yml").write_text("""
views:
  - name: sales
    cubes: [{join_path: orders, includes: [customer_id]}]
  - name: unsupported
    cubes:
      - {join_path: orders, includes: [customer_id]}
      - {join_path: orders.customers, includes: [region]}
""")
    (tmp_path / "groups.yml").write_text("view_groups: [{name: retail, views: [sales]}]")
    with capture_import_report() as report:
        graph = load_semantic_source(tmp_path)
    assert set(graph.models) == {"orders", "customers", "sales"}
    assert graph.models["sales"].relationships == []
    assert [r.name for r in graph.models["customers"].relationships] == ["orders"]
    assert graph._cube_metadata_views["unsupported"]._source_file == "views.yml"
    assert any(note.construct == "view_projection" for note in report.notes)
    assert graph.metadata["cube_view_groups"] == [{"name": "retail", "views": ["sales"]}]
    output = tmp_path / "exported.yml"
    CubeAdapter().export(graph, output)
    assert yaml.safe_load(output.read_text())["views"] == yaml.safe_load((tmp_path / "views.yml").read_text())["views"]


@pytest.mark.parametrize("native_last", [True, False])
def test_project_discovery_preserves_file_order_for_mixed_overrides(tmp_path, native_last):
    native = "z.yml" if native_last else "a.yml"
    (tmp_path / native).write_text("""
models: [{name: orders, table: native_orders}]
metrics: [{name: revenue, agg: sum, sql: orders.native_amount}]
""")
    (tmp_path / "b.yml").write_text("cubes: [{name: orders, sql_table: cube_orders}]")
    (tmp_path / "c.yml").write_text("metrics: [{name: revenue, type: simple, agg: sum, expr: orders.dbt_amount}]")
    layer = SemanticLayer(auto_register=False)
    with pytest.warns(UserWarning, match="orders.*shadowed"):
        load_from_directory(layer, tmp_path)
    assert layer.graph.models["orders"].table == ("native_orders" if native_last else "cube_orders")
    assert layer.graph.metrics["revenue"]._source_file == (native if native_last else "c.yml")
    layer.adapter.execute("create table native_orders as select 10 as native_amount")
    layer.adapter.execute("create table cube_orders as select 20 as dbt_amount")
    assert layer.query(metrics=["revenue"]).fetchone() == ((10,) if native_last else (20,))
    layer.adapter.close()


def test_omni_discovery_respects_nested_projects():
    from sqlctx.formats import load_semantic_source

    root = Path(__file__).parent / "fixtures" / "omni"
    auto = load_semantic_source(root)
    explicit = load_semantic_source(root, source_format="omni")
    assert set(auto.models) == set(explicit.models) == {"customers", "orders"}
    assert auto.metadata["omni"] == explicit.metadata["omni"]


def test_omni_discovery_does_not_consume_other_formats_sidecars(tmp_path):
    from sqlctx.formats import load_semantic_source

    (tmp_path / "omni.view").write_text("table_name: omni")
    (tmp_path / "model.yaml").write_text("models: [{name: orders, table: orders}]")
    (tmp_path / "products.yaml").write_text("tables: [{name: products, base_table: {table: products}}]")
    (tmp_path / "relationships.yaml").write_text("""
relationships:
  - left_table: orders
    right_table: products
    relationship_columns: [{left_column: item, right_column: id}]
""")
    graph = load_semantic_source(tmp_path)
    assert set(graph.models) == {"omni", "orders", "products"}
    assert "model" not in graph.metadata["omni"]
    assert graph.models["orders"].relationships[0].foreign_key == "item"


def test_project_parse_error_names_file_and_lenient_retry_keeps_joins(tmp_path):
    (tmp_path / "orders.view").write_text("table_name: orders")
    (tmp_path / "customers.view").write_text("table_name: customers")
    (tmp_path / "invalid.view").write_text("query: unsupported")
    (tmp_path / "relationships.yaml").write_text("""
- join_from_view: orders
  join_to_view: customers
  join_to_view_as: buyer
  on_sql: ${orders.owner} = ${buyer.id}
""")
    layer = SemanticLayer(auto_register=False)
    with pytest.raises(ValueError, match="invalid.view"):
        load_from_directory(layer, tmp_path)
    assert not layer.graph.models
    load_from_directory(layer, tmp_path, strict=False)
    assert [r.name for r in layer.graph.models["orders"].relationships] == ["buyer"]
    assert [warning["source_file"] for warning in layer.graph.import_warnings] == ["invalid.view"]


@pytest.mark.parametrize("defined", [True, False])
def test_duplicate_cortex_sidecars_allow_lenient_load_and_keep_provenance(tmp_path, defined):
    if defined:
        (tmp_path / "orders.yml").write_text("models: [{name: orders, table: orders}]")
    for name in ("a", "b"):
        (tmp_path / f"{name}.yml").write_text("metrics: [{name: gross, table: orders, expr: SUM(amount)}]")
    layer = SemanticLayer(auto_register=False)
    with pytest.raises(ValueError, match="b.yml.*gross"):
        load_from_directory(layer, tmp_path)
    load_from_directory(layer, tmp_path, strict=False)
    graph = layer.graph
    metric = graph.models["orders"].get_metric("gross") if defined else graph.metrics["gross"]
    assert metric._source_file == "a.yml"
    assert metric._source_format == "Snowflake"
    assert [warning["source_file"] for warning in graph.import_warnings] == ["b.yml"]


def test_thoughtspot_sources_are_not_edited_by_inference(tmp_path):
    from sqlctx.formats import load_semantic_source

    (tmp_path / "orders.table.tml").write_text("table: {name: orders, columns: [{name: customer_id}]}")
    (tmp_path / "customers.table.tml").write_text("table: {name: customers, columns: [{name: id}]}")
    (tmp_path / "items.yml").write_text("models: [{name: items, table: items, dimensions: [{name: order_id}]}]")
    graph = load_semantic_source(tmp_path)
    assert set(graph.models) == {"orders", "customers", "items"}
    assert not any(model.relationships for model in graph.models.values())


def test_auto_load_aml_dataset_keeps_relationships_without_a_phantom_table(tmp_path):
    from sqlctx.adapters.holistics import HolisticsAdapter
    from sqlctx.formats import load_semantic_source

    root = Path(__file__).parent / "fixtures" / "holistics"
    graph = load_semantic_source(root)
    assert set(graph.models) == {"accounts", "orders", "users"}
    assert graph.models["orders"].relationships[0].name == "users"
    output = tmp_path / "roundtrip"
    HolisticsAdapter().export(graph, output)
    assert "relationships:" in (output / "ecommerce.dataset.aml").read_text()
    assert set(load_semantic_source(output).models) == set(graph.models)


def test_auto_load_omni_views_roles_and_topics(tmp_path):
    from sqlctx.fidelity import capture_import_report
    from sqlctx.formats import load_semantic_source

    (tmp_path / "users.view").write_text("schema: sales\ndimensions: {id: {primary_key: true}}")
    (tmp_path / "orders.view.yaml").write_text("table_name: order_rows\ndimensions: {customer_id: {}}")
    (tmp_path / "relationships.yaml").write_text("""
- join_from_view: orders
  join_to_view: users
  join_to_view_as: buyer
  on_sql: ${orders.customer_id} = ${buyer.id}
  relationship_type: many_to_one
""")
    (tmp_path / "sales.topic").write_text("base_view: orders\njoins: {buyer: {}}")
    with capture_import_report() as report:
        graph = load_semantic_source(tmp_path)
    explicit = load_semantic_source(tmp_path, source_format="omni")
    assert set(graph.models) == set(explicit.models) == {"users", "orders"}
    assert graph.topics == explicit.topics
    assert graph.metadata["omni"] == explicit.metadata["omni"]
    assert [r.name for r in graph.models["orders"].relationships] == ["buyer"]
    assert any(note.construct == "topic_configuration" for note in report.notes)


def test_auto_load_thoughtspot_model_with_yaml_table_and_sql_view(tmp_path):
    (tmp_path / "report.model.tml").write_text("""
model:
  name: report
  model_tables: [{name: orders}]
  columns:
    - {name: revenue, formula_id: gross, properties: {column_type: MEASURE}}
  formulas:
    - {id: gross, name: revenue, expr: 'sum([orders::price])'}
""")
    (tmp_path / "orders.table.yaml").write_text(
        "table: {name: orders, columns: [{name: price, db_column_name: amount}]}"
    )
    (tmp_path / "customers.yaml").write_text("""
sql_view:
  name: customers
  sql_query: select 1 as id
  sql_view_columns: [{name: id}]
""")
    layer = SemanticLayer(auto_register=False)
    load_from_directory(layer, tmp_path)
    assert set(layer.graph.models) == {"customers", "report", "orders"}
    assert layer.graph.models["customers"]._source_file == "customers.yaml"
    layer.adapter.execute("create table orders as select 100 as amount, 50 as price")
    assert layer.query(metrics=["report.revenue"]).fetchall() == [(100,)]
    layer.adapter.close()


def test_auto_load_hex_dimension_only_target_and_inline_metricflow(tmp_path):
    (tmp_path / "users.yaml").write_text(
        "id: users\nbase_sql_table: users\ndimensions: [{id: id, type: number, unique: true}]"
    )
    (tmp_path / "orders.yml").write_text("""
models:
  - name: orders
    semantic_model: {enabled: true, primary_entity: order}
    columns: [{name: sales_region, dimension: {name: region}}]
    metrics: [{name: revenue, type: simple, agg: sum, expr: amount}]
""")
    (tmp_path / "calculations.yml").write_text("""
metrics:
  - name: share
    type: ratio
    numerator:
      name: revenue
      filter: "{{ Dimension('order__region') }} = 'EU'"
    denominator: revenue
""")
    layer = SemanticLayer(auto_register=False)
    load_from_directory(layer, tmp_path)
    assert layer.graph.models["users"]._source_format == "Hex"
    assert layer.graph.metrics["share"]._source_file == "calculations.yml"
    layer.adapter.execute("create table orders as select * from (values ('EU',20),('US',80)) t(sales_region,amount)")
    assert layer.query(metrics=["share"]).fetchall() == [(0.2,)]
    layer.adapter.close()


def test_load_from_directory_does_not_require_antlr4_without_antlr_formats(tmp_path, monkeypatch):
    """Cube loading should work even when ANTLR runtime is unavailable."""
    fixture_file = Path(__file__).parent / "fixtures" / "cube" / "orders.yml"
    (tmp_path / "orders.yml").write_text(fixture_file.read_text())

    monkeypatch.delitem(sys.modules, "sqlctx.adapters.holistics", raising=False)
    for module_name in list(sys.modules):
        if module_name == "antlr4" or module_name.startswith("antlr4."):
            monkeypatch.delitem(sys.modules, module_name, raising=False)

    real_import = builtins.__import__

    def blocked_antlr4_import(name, *args, **kwargs):
        if name == "antlr4" or name.startswith("antlr4."):
            raise ImportError("simulated missing antlr4")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked_antlr4_import)

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path)

    assert "orders" in layer.graph.models


def test_inference_respects_reverse_relationship_on_non_primary_key():
    invoices = Model(
        name="invoices",
        table="invoices",
        primary_key="id",
        dimensions=[Dimension(name="account_id", type="categorical")],
    )
    accounts = Model(
        name="accounts",
        table="accounts",
        primary_key="id",
        dimensions=[Dimension(name="external_id", type="categorical")],
        relationships=[
            Relationship(
                name="invoices",
                type="one_to_many",
                foreign_key="account_id",
                primary_key="external_id",
            )
        ],
    )

    _infer_relationships({"invoices": invoices, "accounts": accounts})

    assert invoices.relationships == []
    assert len(accounts.relationships) == 1
    assert accounts.relationships[0].primary_key == "external_id"


def test_inference_respects_aliased_relationship_target_without_duplicates():
    orders = Model(
        name="orders",
        table="orders",
        primary_key="id",
        dimensions=[Dimension(name="customer_id", type="categorical")],
        relationships=[
            Relationship(
                name="billing_customer",
                target_model="customers",
                type="many_to_one",
                foreign_key="customer_id",
            )
        ],
    )
    customers = Model(name="customers", table="customers", primary_key="id")

    _infer_relationships({"orders": orders, "customers": customers})

    assert [(rel.name, rel.related_model) for rel in orders.relationships] == [("billing_customer", "customers")]
    assert customers.relationships == []


def test_directory_loader_does_not_infer_joins_over_malloy_role_alias(tmp_path):
    (tmp_path / "models.malloy").write_text(
        """source: customers is duckdb.table('customers') extend {
  primary_key: id
}
source: orders is duckdb.table('orders') extend {
  primary_key: id
  dimension: customer_id is customer_id
  join_one: buyer is customers on customer_id = buyer.id
}
"""
    )
    layer = SemanticLayer(auto_register=False)
    layer.adapter.execute("create table customers (id integer)")
    layer.adapter.execute("create table orders (id integer, customer_id integer)")

    load_from_directory(layer, tmp_path)

    orders = layer.graph.models["orders"]
    customers = layer.graph.models["customers"]
    assert [(rel.name, rel.related_model) for rel in orders.relationships] == [("buyer", "customers")]
    assert all(rel.related_model != "orders" for rel in customers.relationships)


def test_load_from_directory_strict_raises_on_detected_parse_error(tmp_path):
    """Strict loading fails instead of returning a partial graph."""
    (tmp_path / "good.yml").write_text(
        """
models:
  - name: orders
    table: orders
    primary_key: id
"""
    )
    (tmp_path / "bad.yml").write_text(
        """
models:
  - name: broken
    table: [
"""
    )

    layer = SemanticLayer()
    with pytest.raises(ValueError, match="Could not parse .*bad.yml"):
        load_from_directory(layer, tmp_path)

    assert not layer.graph.models


def test_load_from_directory_lenient_mode_skips_detected_parse_error(tmp_path):
    """Lenient loading remains available as an explicit opt-in."""
    (tmp_path / "good.yml").write_text(
        """
models:
  - name: orders
    table: orders
    primary_key: id
"""
    )
    (tmp_path / "bad.yml").write_text(
        """
models:
  - name: broken
    table: [
"""
    )

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path, strict=False)

    assert set(layer.graph.models) == {"orders"}


def test_load_from_directory_strict_raises_on_malloy_syntax_error(tmp_path):
    """Strict directory loading must propagate Malloy syntax failures."""
    fixture = Path(__file__).parent / "fixtures" / "malloy" / "syntax_error.malloy"
    malformed = fixture.read_text().replace("source: broken_source is table('legacy')", "not valid")
    (tmp_path / fixture.name).write_text(malformed)

    layer = SemanticLayer()
    with pytest.raises(ValueError, match=r"Could not parse .*syntax_error\.malloy.*Malloy syntax error"):
        load_from_directory(layer, tmp_path)

    assert not layer.graph.models


def test_load_from_directory_lenient_malloy_recovers_with_warning(tmp_path):
    """Lenient Malloy loading remains an explicit recovery path."""
    fixture = Path(__file__).parent / "fixtures" / "malloy" / "syntax_error.malloy"
    malformed = fixture.read_text().replace("source: broken_source is table('legacy')", "not valid")
    (tmp_path / fixture.name).write_text(malformed)

    layer = SemanticLayer()
    with pytest.warns(UserWarning, match="Malloy syntax error"):
        load_from_directory(layer, tmp_path, strict=False)

    # ANTLR recovery retains the valid source despite the malformed statement.
    assert "ok_source" in layer.graph.models


def _malloy_source(name: str, table: str | None = None) -> str:
    return f"source: {name} is duckdb.table('{table or name}') extend {{ dimension: id is id }}\n"


def _malloy_layer() -> SemanticLayer:
    layer = SemanticLayer()
    layer.adapter.get_columns = lambda *args, **kwargs: [{"column_name": "id", "data_type": "INTEGER"}]
    return layer


def test_load_from_directory_resolves_malloy_project_once_with_defining_provenance(tmp_path, monkeypatch):
    from sqlctx.adapters.malloy import MalloyAdapter

    base = tmp_path / "base.malloy"
    base.write_text(_malloy_source("customers"))
    root = tmp_path / "root.malloy"
    root.write_text("import { customer_copy is customers } from 'base.malloy'\n" + _malloy_source("orders"))

    calls = []
    original = MalloyAdapter._parse_module

    def counting_parse(self, path):
        calls.append(path)
        return original(self, path)

    monkeypatch.setattr(MalloyAdapter, "_parse_module", counting_parse)
    layer = _malloy_layer()
    load_from_directory(layer, tmp_path)

    assert calls.count(base.resolve()) == 1
    assert calls.count(root.resolve()) == 1
    assert layer.graph.get_model("customer_copy")._source_file == str(base.resolve())
    assert set(layer.graph.models) == {"customers", "customer_copy", "orders"}


def test_load_from_directory_uses_deterministic_sorted_malloy_roots(tmp_path, monkeypatch):
    from sqlctx.adapters.malloy import MalloyAdapter

    (tmp_path / "z.malloy").write_text(_malloy_source("z_model"))
    (tmp_path / "a.malloy").write_text(_malloy_source("a_model"))
    calls = []
    original = MalloyAdapter._parse_module

    def recording_parse(self, path):
        calls.append(path.name)
        return original(self, path)

    monkeypatch.setattr(MalloyAdapter, "_parse_module", recording_parse)
    load_from_directory(_malloy_layer(), tmp_path)

    assert calls == ["a.malloy", "z.malloy"]


def test_load_from_file_malloy_loads_only_entry_and_reachable_imports(tmp_path):
    dependency = tmp_path / "dependency.malloy"
    dependency.write_text(_malloy_source("customers"))
    entry = tmp_path / "entry.malloy"
    entry.write_text("import { customers } from 'dependency.malloy'\n" + _malloy_source("orders"))
    (tmp_path / "unrelated.malloy").write_text(_malloy_source("unrelated"))

    layer = _malloy_layer()
    load_from_file(layer, entry)

    assert set(layer.graph.models) == {"customers", "orders"}
    assert layer.graph.get_model("customers")._source_file == str(dependency.resolve())


def test_load_from_directory_strict_malloy_missing_import_reports_location(tmp_path):
    root = tmp_path / "root.malloy"
    root.write_text("import { missing } from 'missing.malloy'\n" + _malloy_source("orders"))

    with pytest.raises(ValueError, match=r"root\.malloy:1:\d+: imported Malloy file does not exist"):
        load_from_directory(SemanticLayer(), tmp_path)


def test_load_from_directory_lenient_malloy_missing_import_preserves_diagnostic(tmp_path):
    root = tmp_path / "root.malloy"
    root.write_text("import { missing } from 'missing.malloy'\n" + _malloy_source("orders"))

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path, strict=False)

    assert set(layer.graph.models) == {"orders"}
    warning = next(w for w in layer.graph.import_warnings if w["code"] == "malloy_import_missing")
    assert warning["source_file"] == str(root.resolve())
    assert warning["location"].startswith("1:")


def test_load_from_directory_malloy_duplicate_is_resolver_error_not_shadowing(tmp_path):
    (tmp_path / "a.malloy").write_text(_malloy_source("same", "first"))
    (tmp_path / "b.malloy").write_text(_malloy_source("same", "second"))

    with pytest.raises(ValueError, match="distinct Malloy sources both require graph name 'same'"):
        load_from_directory(SemanticLayer(), tmp_path)

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path, strict=False)
    assert "same" not in layer.graph.models
    assert any(w["code"] == "malloy_flat_name_conflict" for w in layer.graph.import_warnings)


def test_load_from_directory_resolves_native_inheritance_across_files(tmp_path):
    (tmp_path / "base.yml").write_text(
        """
version: 1
models:
  - name: base_orders
    table: orders
    primary_key: id
    dimensions:
      - name: status
        type: categorical
    metrics:
      - name: revenue
        agg: sum
        sql: amount
"""
    )
    (tmp_path / "child.yml").write_text(
        """
version: 1
models:
  - name: paid_orders
    extends: base_orders
    dimensions:
      - name: paid_at
        type: time
        sql: paid_at
        granularity: day
"""
    )

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path)

    paid_orders = layer.graph.models["paid_orders"]
    assert paid_orders.table == "orders"
    assert paid_orders.primary_key == "id"
    assert paid_orders.extends is None
    assert paid_orders.get_dimension("status") is not None
    assert paid_orders.get_dimension("paid_at") is not None
    assert paid_orders.get_metric("revenue") is not None


def test_load_from_directory_resolves_native_metric_inheritance_after_model_merge(tmp_path):
    (tmp_path / "base.yml").write_text(
        """
version: 1
models:
  - name: base_orders
    table: orders
    primary_key: id
    metrics:
      - name: revenue
        agg: sum
        sql: amount
"""
    )
    (tmp_path / "child.yml").write_text(
        """
version: 1
models:
  - name: paid_orders
    extends: base_orders
    metrics:
      - name: paid_revenue
        extends: revenue
        filters:
          - status = 'paid'
"""
    )

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path)

    paid_revenue = layer.graph.models["paid_orders"].get_metric("paid_revenue")
    assert paid_revenue is not None
    assert paid_revenue.extends is None
    assert paid_revenue.agg == "sum"
    assert paid_revenue.sql == "amount"
    assert paid_revenue.filters == ["status = 'paid'"]


def test_load_from_directory_detects_native_metrics_only_file(tmp_path):
    (tmp_path / "models.yml").write_text(
        """
version: 1
models:
  - name: orders
    table: orders
    primary_key: id
    metrics:
      - name: revenue
        agg: sum
        sql: amount
      - name: order_count
        agg: count
"""
    )
    (tmp_path / "metrics.yml").write_text(
        """
version: 1
metrics:
  - name: finance.revenue_per_order
    type: ratio
    numerator: orders.revenue
    denominator: orders.order_count
"""
    )

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path)

    metric = layer.graph.metrics["finance.revenue_per_order"]
    assert metric.numerator == "orders.revenue"
    assert metric.denominator == "orders.order_count"


def test_load_from_directory_detects_unversioned_native_metrics_only_file(tmp_path):
    """Native metrics-only files without a version key must not route to MetricFlow."""
    (tmp_path / "models.yml").write_text(
        """
models:
  - name: orders
    table: orders
    primary_key: id
    metrics:
      - name: revenue
        agg: sum
        sql: amount
      - name: order_count
        agg: count
"""
    )
    (tmp_path / "metrics.yml").write_text(
        """
metrics:
  - name: total_revenue
    sql: orders.revenue

  - name: completion_rate
    type: ratio
    numerator: orders.revenue
    denominator: orders.order_count

  - name: revenue_per_order
    type: derived
    sql: total_revenue / order_count
"""
    )

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path)

    metric = layer.graph.metrics["completion_rate"]
    assert metric._source_format == "sqlctx"
    assert metric.numerator == "orders.revenue"
    assert metric.denominator == "orders.order_count"
    assert layer.graph.metrics["total_revenue"].sql == "orders.revenue"
    assert layer.graph.metrics["revenue_per_order"].type == "derived"


def test_load_from_directory_loads_ecommerce_example():
    """The ecommerce example uses unversioned native metric files and must load."""
    examples_dir = Path(__file__).parent.parent / "examples" / "ecommerce" / "models"

    layer = SemanticLayer()
    load_from_directory(layer, examples_dir)

    assert "orders" in layer.graph.models
    metric = layer.graph.metrics["completion_rate"]
    assert metric.numerator == "orders.completed_orders"
    assert metric.denominator == "orders.order_count"


def test_load_from_directory_routes_metricflow_metrics_only_file_to_metricflow(tmp_path):
    """MetricFlow metrics files keep routing to MetricFlow via type_params."""
    (tmp_path / "metrics.yml").write_text(
        """
metrics:
  - name: revenue_per_order
    type: ratio
    type_params:
      numerator:
        name: revenue
      denominator:
        name: order_count
"""
    )

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path)

    metric = layer.graph.metrics["revenue_per_order"]
    assert metric._source_format == "MetricFlow"
    assert metric.numerator == "revenue"
    assert metric.denominator == "order_count"


def test_load_from_directory_resolves_native_graph_metric_inheritance_across_files(tmp_path):
    (tmp_path / "base_metrics.yml").write_text(
        """
version: 1
metrics:
  - name: gross_revenue
    agg: sum
    sql: orders.amount
"""
    )
    (tmp_path / "child_metrics.yml").write_text(
        """
version: 1
metrics:
  - name: paid_revenue
    extends: gross_revenue
    filters:
      - orders.status = 'paid'
"""
    )

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path)

    metric = layer.graph.metrics["paid_revenue"]
    assert metric.extends is None
    assert metric.agg == "sum"
    assert metric.sql == "orders.amount"
    assert metric.filters == ["orders.status = 'paid'"]


def test_load_from_directory_strict_raises_on_missing_native_graph_metric_parent(tmp_path):
    (tmp_path / "metrics.yml").write_text(
        """
version: 1
metrics:
  - name: paid_revenue
    extends: missing_revenue
    filters:
      - orders.status = 'paid'
"""
    )

    layer = SemanticLayer()
    with pytest.raises(ValueError, match="Native metric 'paid_revenue' extends unknown metric 'missing_revenue'"):
        load_from_directory(layer, tmp_path)


def test_load_from_directory_strict_raises_on_missing_native_parent(tmp_path):
    (tmp_path / "child.yml").write_text(
        """
version: 1
models:
  - name: paid_orders
    extends: missing_base
    table: orders
"""
    )

    layer = SemanticLayer()
    with pytest.raises(ValueError, match="Native model 'paid_orders' extends unknown model 'missing_base'"):
        load_from_directory(layer, tmp_path)

    assert not layer.graph.models


def test_native_inheritance_does_not_register_model_metrics_globally(tmp_path):
    (tmp_path / "models.yml").write_text(
        """
models:
  - name: base_orders
    table: orders
    primary_key: order_id
    metrics:
      - name: margin_label
        type: derived
        sql: "'margin'"

  - name: orders
    extends: base_orders
    table: orders
    primary_key: order_id
"""
    )

    layer = SemanticLayer(auto_register=True)
    load_from_directory(layer, tmp_path)

    assert "orders" in layer.graph.models
    assert layer.graph.models["orders"].get_metric("margin_label") is not None
    assert "margin_label" not in layer.graph.metrics


def test_load_from_directory_lenient_surfaces_adapter_parse_failures(tmp_path, monkeypatch):
    from sqlctx.adapters.sqlctx import SqlctxAdapter

    (tmp_path / "broken.yml").write_text("models:\n  - name: broken\n")

    def _raise_parse_failure(self, path):
        raise ValueError("simulated native yaml failure")

    monkeypatch.setattr(SqlctxAdapter, "parse", _raise_parse_failure)

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path, strict=False)

    warnings = layer.describe_models()["import_warnings"]
    assert warnings == [
        {
            "code": "adapter_parse_error",
            "context": "loader",
            "source_format": "sqlctx",
            "source_file": "broken.yml",
            "message": "simulated native yaml failure",
        }
    ]


def test_load_from_directory_strict_raises_tmdl_project_parse_failures(tmp_path, monkeypatch):
    from sqlctx.adapters.tmdl import TMDLAdapter

    tmdl_file = tmp_path / "definition" / "tables" / "Sales.tmdl"
    tmdl_file.parent.mkdir(parents=True)
    tmdl_file.write_text("table Sales\n")

    def _raise_parse_failure(self, path):
        raise ValueError("simulated tmdl failure")

    monkeypatch.setattr(TMDLAdapter, "parse", _raise_parse_failure)

    layer = SemanticLayer()
    with pytest.raises(ValueError, match="Could not parse .*definition"):
        load_from_directory(layer, tmp_path)


def test_load_from_directory_lenient_does_not_partially_parse_tmdl_project_after_project_failure(tmp_path, monkeypatch):
    from sqlctx.adapters.tmdl import TMDLAdapter
    from sqlctx.core.model import Model
    from sqlctx.core.semantic_graph import SemanticGraph

    definition_dir = tmp_path / "definition"
    tmdl_file = definition_dir / "tables" / "Sales.tmdl"
    tmdl_file.parent.mkdir(parents=True)
    tmdl_file.write_text("table Sales\n")

    calls: list[Path] = []

    def _parse_project_only(self, path):
        source = Path(path)
        calls.append(source)
        if source.is_dir():
            raise ValueError("simulated project-level failure")
        graph = SemanticGraph()
        graph.add_model(Model(name="PartialSales", table="sales", primary_key="id"))
        return graph

    monkeypatch.setattr(TMDLAdapter, "parse", _parse_project_only)

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path, strict=False)

    assert calls == [definition_dir]
    assert layer.graph.models == {}
    assert layer.describe_models()["import_warnings"] == [
        {
            "code": "tmdl_parse_error",
            "context": "loader",
            "source_format": "TMDL",
            "source_file": "definition",
            "message": "simulated project-level failure",
        }
    ]


def test_load_from_directory_strips_template_join_after_native_overwrite(tmp_path):
    """A LookML explore join to an `extension: required` template must be stripped even when a later
    native model of the same name overwrites the template (so the join does not silently retarget it)."""
    (tmp_path / "a.model.lkml").write_text(
        "view: base {\n"
        "  extension: required\n"
        "  dimension: id { primary_key: yes  type: number  sql: ${TABLE}.id ;; }\n"
        "}\n"
        "view: orders {\n"
        "  sql_table_name: orders ;;\n"
        "  dimension: id { primary_key: yes  type: number  sql: ${TABLE}.id ;; }\n"
        "  dimension: ref_col { type: number  sql: ${TABLE}.ref_col ;; }\n"
        "}\n"
        "explore: orders {\n"
        "  join: base { sql_on: ${orders.ref_col} = ${base.id} ;; relationship: many_to_one }\n"
        "}\n"
    )
    (tmp_path / "native.py").write_text(
        "from sqlctx import Model, Dimension\n"
        "base = Model(name='base', table='real_base', primary_key='id',\n"
        "             dimensions=[Dimension(name='id', type='numeric', sql='id')])\n"
    )

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path, strict=False)

    orders = layer.graph.models.get("orders")
    assert orders is not None
    # The template-defined explore join is stripped; it must not point at the overwriting real model.
    assert "base" not in {r.name for r in (orders.relationships or [])}
    # The real model still loads.
    assert layer.graph.models["base"].table == "real_base"


def test_load_from_directory_preserves_native_join_to_overwritten_template_name(tmp_path):
    """A NATIVE relationship authored for the replacement model must survive, only LookML template
    joins to the overwritten name are stripped."""
    (tmp_path / "a.model.lkml").write_text(
        "view: customer {\n"
        "  extension: required\n"
        "  dimension: id { primary_key: yes  type: number  sql: ${TABLE}.id ;; }\n"
        "}\n"
    )
    (tmp_path / "native.py").write_text(
        "from sqlctx import Model, Dimension, Relationship\n"
        "customer = Model(name='customer', table='real_customer', primary_key='id',\n"
        "                 dimensions=[Dimension(name='id', type='numeric', sql='id')])\n"
        "orders = Model(name='orders', table='orders', primary_key='id',\n"
        "  dimensions=[Dimension(name='id', type='numeric', sql='id'), Dimension(name='cust_ref', type='numeric', sql='cust_ref')],\n"
        "  relationships=[Relationship(name='customer', type='many_to_one', foreign_key='cust_ref')])\n"
    )

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path, strict=False)

    orders = layer.graph.models.get("orders")
    assert orders is not None
    # The native-authored relationship to the real customer is preserved, not stripped as a template join.
    assert "customer" in {r.name for r in (orders.relationships or [])}
    assert layer.graph.models["customer"].table == "real_customer"


def test_load_from_directory_no_fk_inference_to_unincluded_lookml_view(tmp_path):
    """FK inference must not join to a LookML view outside every model's include closure.

    An archived `customers` view no model includes is kept (so an imperfect include never silently
    drops a view), but Looker cannot see it, so `orders.customer_id -> customers` must NOT be
    inferred against it. An INCLUDED customers view is still inferred normally."""
    (tmp_path / "views").mkdir()
    (tmp_path / "archive").mkdir()
    (tmp_path / "orders.model.lkml").write_text('include: "/views/orders.view.lkml"\n')
    (tmp_path / "views" / "orders.view.lkml").write_text(
        "view: orders {\n  sql_table_name: orders ;;\n"
        "  dimension: id { primary_key: yes  type: number  sql: ${TABLE}.id ;; }\n"
        "  dimension: customer_id { type: number  sql: ${TABLE}.customer_id ;; }\n}\n"
    )
    (tmp_path / "archive" / "customers.view.lkml").write_text(
        "view: customers { dimension: id { primary_key: yes  type: number  sql: ${TABLE}.id ;; } }\n"
    )

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path, strict=False)

    orders = layer.graph.models.get("orders")
    assert orders is not None
    # No inferred join to the unincluded archived customers view.
    assert "customers" not in {r.name for r in (orders.relationships or [])}


def test_load_from_directory_hides_extension_required_view_with_table(tmp_path):
    """An `extension: required` base that declares a sql_table_name is still hidden (not queryable).

    Looker uses such a reusable base only through `extends`, so the loader must not register it as
    a CLI model even though it has a table. Its child still inherits its fields."""
    (tmp_path / "m.model.lkml").write_text(
        'include: "*.view.lkml"\n'
        "view: base {\n  extension: required\n  sql_table_name: real_base ;;\n"
        "  dimension: id { primary_key: yes  type: number  sql: ${TABLE}.id ;; }\n"
        "  dimension: shared { type: string  sql: ${TABLE}.shared ;; }\n}\n"
        "view: child {\n  extends: [base]\n  sql_table_name: child_t ;;\n"
        "  dimension: cid { primary_key: yes  type: number  sql: ${TABLE}.cid ;; }\n}\n"
    )

    layer = SemanticLayer()
    load_from_directory(layer, tmp_path, strict=False)

    assert "base" not in layer.graph.models  # abstract base hidden despite its table
    child = layer.graph.models.get("child")
    assert child is not None
    assert child.get_dimension("shared") is not None  # child still inherited the base's fields


def test_duplicate_model_name_records_fidelity_note_and_warns(tmp_path):
    """Two files defining the same model name shadow one another: note + warning."""
    import warnings

    from sqlctx.fidelity import capture_import_report

    (tmp_path / "a.yml").write_text(
        """
models:
  - name: orders
    table: orders_a
    primary_key: id
"""
    )
    (tmp_path / "b.yml").write_text(
        """
models:
  - name: orders
    table: orders_b
    primary_key: id
"""
    )

    layer = SemanticLayer()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with capture_import_report() as report:
            load_from_directory(layer, tmp_path)

    dup_notes = [n for n in report.notes if n.construct == "duplicate_model"]
    assert len(dup_notes) == 1
    note = dup_notes[0]
    assert note.severity == "dropped"
    # Detail names both the shadowed and the surviving file.
    assert "a.yml" in note.detail and "b.yml" in note.detail

    shadow_warnings = [w for w in caught if "shadowed" in str(w.message)]
    assert shadow_warnings, "expected a stdlib warning about the shadowed model"


def test_parse_error_formats_pydantic_validation_error_one_line(tmp_path):
    """A bad pydantic field yields a compact ``loc: message`` line, not a raw dump."""
    (tmp_path / "orders.yml").write_text(
        """
models:
  - name: orders
    table: orders
    primary_key: id
    metrics:
      - name: total
        agg: notavalidagg
"""
    )

    layer = SemanticLayer()
    with pytest.raises(ValueError) as exc_info:
        load_from_directory(layer, tmp_path, strict=True)

    message = str(exc_info.value)
    # Existing "Could not parse <path>:" prefix is preserved.
    assert "Could not parse" in message and "orders.yml" in message
    # Dotted loc + message, not the multi-line pydantic banner.
    assert "agg:" in message
    assert "Input should be" in message
    assert "validation error" not in message.lower()


def test_unsupported_derived_table_records_fidelity_note(tmp_path):
    """A LookML derived_table with no extractable SQL is dropped with a note."""
    from sqlctx.fidelity import capture_import_report

    (tmp_path / "pdt.view.lkml").write_text(
        "view: pdt_summary {\n"
        "  derived_table: {\n"
        "    datagroup_trigger: my_datagroup\n"
        "  }\n"
        "  dimension: id {\n"
        "    type: number\n"
        "    primary_key: yes\n"
        "    sql: ${TABLE}.id ;;\n"
        "  }\n"
        "}\n"
    )

    layer = SemanticLayer(auto_register=False)
    with capture_import_report() as report:
        load_from_directory(layer, tmp_path, strict=False)

    notes = [n for n in report.notes if n.construct == "derived_table"]
    assert len(notes) == 1
    assert notes[0].severity == "dropped"
    assert "pdt_summary" in notes[0].detail
    # The unsupported derived table is not registered as a queryable model.
    assert "pdt_summary" not in layer.graph.models
