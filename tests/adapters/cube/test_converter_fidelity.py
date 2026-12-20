"""Cube converter regressions for compound keys, member bindings, views and measure ownership."""

import pytest
import yaml

from sqlctx import Dimension, Metric, Model, SemanticLayer
from sqlctx.adapters.cube import CubeAdapter
from sqlctx.core.relationship import Relationship
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.fidelity import capture_export_report, capture_import_report


def test_compound_primary_key_and_join_pairs(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="tickets",
            table="tickets",
            primary_key=["item", "ticket"],
            dimensions=[Dimension(name="ticket", type="numeric")],
        )
    )
    graph.add_model(
        Model(
            name="sales",
            table="sales",
            relationships=[Relationship(name="tickets", type="many_to_one", foreign_key=["item_id", "ticket_id"])],
        )
    )
    path = tmp_path / "tickets.yml"
    adapter = CubeAdapter()
    adapter.export(graph, path)
    assert adapter.parse(path).models["tickets"].primary_key == ["item", "ticket"]
    assert yaml.safe_load(path.read_text())["cubes"][1]["joins"][0]["sql"] == (
        "${CUBE}.item_id = ${tickets}.item AND ${CUBE}.ticket_id = ${tickets}.ticket"
    )
    graph.models["sales"].relationships[0].foreign_key = "item_id"
    with pytest.raises(ValueError, match="matching nonempty key lists"):
        adapter.export(graph, path)


@pytest.mark.parametrize("reference, city", [("{users.id}", "Paris"), ("{users}.id", "Rome")])
def test_computed_member_and_raw_join_distinct_in_model_and_projected_view(tmp_path, reference, city):
    path = tmp_path / "sales.yml"
    path.write_text(
        """
cubes:
  - name: orders
    sql_table: orders
    dimensions:
      - {name: id, type: number, sql: id, primary_key: true, public: false}
    measures:
      - {name: count, type: count}
    joins:
      - name: users
        relationship: many_to_one
        sql: "{CUBE}.user_id = TARGET"
  - name: users
    sql_table: users
    dimensions:
      - {name: id, type: string, sql: "LOWER(raw_id)", primary_key: true}
      - {name: city, type: string, sql: city, order: asc}
views:
  - name: sales
    cubes:
      - {join_path: orders, includes: [count]}
      - {join_path: orders.users, includes: [city], prefix: true}
""".replace("TARGET", reference)
    )
    adapter = CubeAdapter()
    graph = adapter.parse(path)
    adapter.export(graph, path)
    orders, users = yaml.safe_load(path.read_text())["cubes"]
    assert orders["dimensions"][0]["public"] is False
    assert orders["joins"][0]["sql"] == "{CUBE}.user_id = " + reference
    assert [d["name"] for d in users["dimensions"]] == ["id", "city"]
    assert users["dimensions"][1]["order"] == "asc"
    layer = SemanticLayer(auto_register=False)
    layer.graph = adapter.parse(path)
    layer.adapter.execute("create table orders as select 1 as id, 'a' as user_id")
    layer.adapter.execute(
        "create table users as select * from (values ('b','A','Paris'), ('a','B','Rome')) t(id, raw_id, city)"
    )
    for metric, dimension in [("orders.count", "users.city"), ("sales.count", "sales.users_city")]:
        assert layer.query(metrics=[metric], dimensions=[dimension]).fetchall() == [(city, 1)]
    layer.adapter.close()


@pytest.mark.parametrize(
    "operand",
    ["buyer_fk", "{CUBE}.buyer_fk", "COALESCE({orders}.buyer_fk, 0)", '"buyer_fk"', "{key_ref}", "{CUBE.key_ref}"],
)
def test_join_member_binds_shadowed_inputs_to_physical_columns(tmp_path, operand):
    path = tmp_path / "sales.yml"
    path.write_text(
        """
cubes:
  - name: orders
    sql_table: orders
    dimensions:
      - {name: id, type: number, sql: id, primary_key: true}
      - {name: buyer_fk, type: number, sql: fake_fk}
      - {name: buyer, type: number, sql: 'OPERAND'}
      - {name: key_ref, type: number, sql: "{CUBE}.buyer_fk"}
    measures:
      - {name: revenue, type: sum, sql: amount}
    joins:
      - name: customers
        relationship: many_to_one
        sql: "{CUBE.buyer} = {customers.id}"
  - name: customers
    sql_table: customers
    dimensions:
      - {name: id, type: number, sql: id, primary_key: true}
      - {name: city, type: string, sql: city}
views:
  - name: sales
    cubes:
      - {join_path: orders, includes: [revenue]}
      - {join_path: orders.customers, includes: [city]}
""".replace("OPERAND", operand)
    )
    adapter = CubeAdapter()
    adapter.export(adapter.parse(path), path)
    layer = SemanticLayer(auto_register=False)
    layer.graph = adapter.parse(path)
    layer.adapter.execute(
        "create table orders as select 1 as id, 1 as buyer_fk, 2 as fake_fk, 42 as amount, "
        "2 as __cube_raw_buyer_fk, 'Rome' as __cube_view_0"
    )
    layer.adapter.execute("create table customers as select * from (values (1, 'Paris'), (2, 'Rome')) t(id, city)")
    for metric, dimension in [("orders.revenue", "customers.city"), ("sales.revenue", "sales.city")]:
        assert layer.query(metrics=[metric], dimensions=[dimension]).fetchall() == [("Paris", 42)]
    layer.adapter.close()


def test_view_resolves_hidden_measure_and_enforces_default_filter(tmp_path):
    path = tmp_path / "sales.yml"
    path.write_text(
        """
cubes:
  - name: orders
    sql_table: orders
    dimensions:
      - {name: status, type: string, sql: status}
    measures:
      - {name: count, type: count}
      - {name: revenue, type: sum, sql: amount}
      - {name: average, type: number, sql: "{revenue} / {count}"}
views:
  - name: sales
    cubes:
      - join_path: orders
        includes: [status, average, {name: revenue, alias: sales_total}]
    default_filters:
      - {member: status, operator: equals, values: [paid]}
"""
    )
    layer = SemanticLayer(auto_register=False)
    layer.graph = CubeAdapter().parse(path)
    view = layer.graph.models["sales"]
    assert [m.name for m in view.metrics if m.public] == ["average", "sales_total"]
    layer.adapter.execute(
        "create table orders as select * from (values ('paid', 10), ('paid', 20), ('pending', 100)) t(status, amount)"
    )
    assert layer.query(metrics=["sales.average", "sales.sales_total"]).fetchall() == [(15.0, 30)]
    layer.adapter.close()


def test_graph_metric_placement_and_cross_cube_ratio(tmp_path):
    graph = SemanticGraph()
    graph.add_model(Model(name="users", table="users", primary_key="id", metrics=[Metric(name="count", agg="count")]))
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            metrics=[Metric(name="count", agg="count")],
            relationships=[Relationship(name="users", type="many_to_one", foreign_key="user_id")],
        )
    )
    graph.add_metric(Metric(name="per_user", type="ratio", numerator="orders.count", denominator="users.count"))
    graph.add_metric(Metric(name="combined", type="derived", sql="orders.count + users.count"))
    path = tmp_path / "orders.yml"
    adapter = CubeAdapter()
    adapter.export(graph, path)
    assert len(graph.models["orders"].metrics) == 1
    measures = yaml.safe_load(path.read_text())["cubes"][1]["measures"]
    assert measures[1]["sql"] == "${count}::DOUBLE PRECISION / NULLIF(${users.count}, 0)"
    assert measures[2]["sql"] == "${orders.count} + ${users.count}"
    restored = adapter.parse(path)
    assert set(restored.metrics) == {"per_user", "combined"}
    assert restored.metrics["per_user"].type == "ratio"
    assert restored.metrics["per_user"].denominator == "users.count"
    assert len(restored.models["orders"].metrics) == 1
    with capture_export_report() as repeat:
        adapter.export(restored, path)
    assert not repeat.is_blocked
    assert set(adapter.parse(path).metrics) == {"per_user", "combined"}
    graph.models["orders"].relationships.clear()
    with capture_export_report() as report:
        adapter.export(graph, path)
    assert report.is_blocked
    assert [note.construct for note in report.notes] == ["graph_metric", "graph_metric"]


def test_cross_cube_ratio_roundtrip_keeps_double_precision(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(name="users", table="users", primary_key="id", metrics=[Metric(name="qty", agg="sum", sql="qty")])
    )
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            metrics=[Metric(name="gross", agg="sum", sql="amount")],
            relationships=[Relationship(name="users", type="many_to_one", foreign_key="user_id")],
        )
    )
    graph.add_metric(Metric(name="per_user", type="ratio", numerator="orders.gross", denominator="users.qty"))
    path = tmp_path / "orders.yml"
    CubeAdapter().export(graph, path)
    layer = SemanticLayer(auto_register=False)
    layer.adapter.execute("create table orders as select 1 as id, 1 as user_id, 16777217 as amount")
    layer.adapter.execute("create table users as select 1 as id, 1 as qty")
    for current in (graph, CubeAdapter().parse(path)):
        layer.graph = current
        assert layer.query(metrics=["per_user"]).fetchall() == [(16777217.0,)]
    layer.adapter.close()


@pytest.mark.parametrize(
    "modifier",
    [
        {"fill_nulls_with": 99},
        {"fill_nulls_with": 0},
        {"offset_window": "1 month"},
        {"non_additive_dimension": "ordered_at"},
        {"public": False},
        {"filters": ["status = 'paid'"]},
    ],
)
def test_graph_metric_with_unrepresentable_modifier_blocks_export(tmp_path, modifier):
    graph = SemanticGraph()
    graph.add_model(Model(name="orders", table="orders", metrics=[Metric(name="total", agg="sum", sql="amount")]))
    graph.add_metric(Metric(name="value", type="derived", sql="orders.total * 2", **modifier))
    with capture_export_report() as report:
        CubeAdapter().export(graph, tmp_path / "orders.yml")
    assert report.is_blocked
    assert report.notes[0].construct == "graph_metric"
    assert "value" in report.notes[0].detail


def test_native_computed_keys_retain_declared_member_semantics(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            dimensions=[Dimension(name="buyer", type="numeric", sql="buyer_fk + 1")],
            metrics=[Metric(name="revenue", agg="sum", sql="amount")],
            relationships=[Relationship(name="customers", type="many_to_one", foreign_key="buyer")],
        )
    )
    graph.add_model(
        Model(
            name="customers",
            table="customers",
            primary_key="id",
            dimensions=[
                Dimension(name="id", type="numeric", sql="customer_key + 1"),
                Dimension(name="city", type="categorical"),
            ],
        )
    )
    path = tmp_path / "sales.yml"
    CubeAdapter().export(graph, path)
    layer = SemanticLayer(auto_register=False)
    layer.adapter.execute("create table orders as select 1 as id, 1 as buyer_fk, 3 as buyer, 42 as amount")
    layer.adapter.execute(
        "create table customers as select * from (values (2, 1, 'Paris'), (3, 2, 'Rome')) t(id, customer_key, city)"
    )
    for current in (graph, CubeAdapter().parse(path)):
        layer.graph = current
        assert layer.query(metrics=["orders.revenue"], dimensions=["customers.city"]).fetchall() == [("Paris", 42)]
    layer.adapter.close()


def test_nested_view_preserves_filters_and_rebinds_aliased_operands(tmp_path):
    path = tmp_path / "sales.yml"
    path.write_text(
        """
cubes:
  - name: orders
    sql_table: orders
    dimensions:
      - {name: status, type: string, sql: status}
    measures:
      - {name: amount, type: sum}
      - {name: twice, type: number, sql: "{amount} * 2"}
views:
  - name: paid
    cubes:
      - {join_path: orders, includes: [status, twice, {name: amount, alias: total}]}
    default_filters:
      - {member: status, operator: equals, values: [paid]}
  - name: summary
    cubes:
      - {join_path: paid, includes: [twice]}
"""
    )
    layer = SemanticLayer(auto_register=False)
    layer.graph = CubeAdapter().parse(path)
    layer.adapter.execute(
        "create table orders as select * from (values ('paid', 10, 5), ('other', 70, 20)) t(status, amount, total)"
    )
    for name in ("paid", "summary"):
        assert layer.query(metrics=[f"{name}.twice"]).fetchall() == [(20,)]
    layer.adapter.close()


@pytest.mark.parametrize(
    "relationship, reference, warning",
    [
        ("many_to_one", "{other.customer}", "Could not parse Cube join"),
        ("unknown", "{CUBE}.customer_id", "Unknown Cube join relationship"),
    ],
)
def test_view_projection_rejects_external_measure_dependencies_and_approximate_joins(
    tmp_path, relationship, reference, warning
):
    path = tmp_path / "sales.yml"
    path.write_text(
        """
cubes:
  - name: orders
    sql_table: orders
    measures:
      - {name: count, type: count}
      - {name: combined, type: number, sql: "{count} + {customers.count}"}
    joins:
      - {name: customers, relationship: CARDINALITY, sql: "REFERENCE = {customers.id}"}
  - name: customers
    sql_table: customers
    dimensions:
      - {name: id, type: number, primary_key: true}
      - {name: city, type: string}
    measures:
      - {name: count, type: count}
views:
  - name: summary
    cubes:
      - {join_path: orders, includes: [combined]}
  - name: by_city
    cubes:
      - {join_path: orders, includes: [count]}
      - {join_path: orders.customers, includes: [city]}
""".replace("CARDINALITY", relationship).replace("REFERENCE", reference)
    )
    for _ in range(2):
        with capture_import_report() as report, pytest.warns(UserWarning, match=warning):
            graph = CubeAdapter().parse(path)
        for name in ("summary", "by_city"):
            assert not graph.models[name].table and not graph.models[name].sql
            assert any(note.construct == "view_projection" and name in note.detail for note in report.notes)
        CubeAdapter().export(graph, path)


def test_aliased_filter_does_not_bind_to_shadowing_dimension(tmp_path):
    path = tmp_path / "orders.yml"
    path.write_text(
        """
cubes:
  - name: orders
    sql_table: orders
    dimensions:
      - {name: code, sql: "{CUBE}.status", type: string}
      - {name: status, sql: alternate_status, type: string}
    measures:
      - {name: count, type: count}
views:
  - name: paid
    cubes:
      - {join_path: orders, includes: [status, count, {name: code, alias: state}]}
    default_filters:
      - {member: state, operator: equals, values: [paid]}
"""
    )
    layer = SemanticLayer(auto_register=False)
    layer.graph = CubeAdapter().parse(path)
    layer.adapter.execute(
        "create table orders as select * from (values ('paid', 'open'), ('open', 'paid')) t(status, alternate_status)"
    )
    assert layer.query(metrics=["paid.count"], dimensions=["paid.status"]).fetchall() == [("open", 1)]
    layer.adapter.close()


def test_graph_addressable_model_measure_survives_without_copying_or_changing_its_owner(tmp_path):
    graph = SemanticGraph()
    for name in ("orders", "returns"):
        graph.add_model(Model(name=name, table=name, metrics=[Metric(name="count", agg="count")]))
    graph.add_metric(graph.models["orders"].metrics[0], model_name="orders")
    graph.add_metric(Metric(name="double_count", type="derived", sql="orders.count * 2"), model_name="orders")
    path = tmp_path / "orders.yml"
    CubeAdapter().export(graph, path)
    assert graph.metrics["count"].meta is None
    layer = SemanticLayer(auto_register=False)
    layer.graph = CubeAdapter().parse(path)
    assert layer.graph.metric_owners == {"count": "orders", "double_count": "orders"}
    assert layer.graph.metrics["count"] is layer.graph.models["orders"].metrics[0]
    assert layer.graph.models["orders"].get_metric("double_count") is None
    layer.adapter.execute("create table orders as select 1 as id")
    layer.adapter.execute("create table returns as select * from range(3)")
    assert layer.query(metrics=["count"]).fetchall() == [(1,)]
    assert layer.query(metrics=["double_count"]).fetchall() == [(2,)]
    layer.adapter.close()


@pytest.mark.parametrize("sql", ["SUM(orders.total) + orders.total", "orders.total + (SELECT COUNT(*) FROM audit)"])
def test_graph_metric_with_non_scalar_calculation_blocks_export(tmp_path, sql):
    graph = SemanticGraph()
    graph.add_model(Model(name="orders", table="orders", metrics=[Metric(name="total", agg="sum", sql="amount")]))
    graph.add_metric(Metric(name="value", type="derived", sql=sql))
    with capture_export_report() as report:
        CubeAdapter().export(graph, tmp_path / "orders.yml")
    assert report.is_blocked


def test_selected_cube_files_resolve_inherited_joins_and_nested_views_in_dependency_order(tmp_path):
    base = tmp_path / "base.yml"
    base.write_text(
        """
cubes:
  - name: purchases
    sql_table: purchases
    dimensions:
      - {name: buyer, type: number, sql: buyer_fk}
    measures:
      - {name: count, type: count}
    joins:
      - {name: customers, relationship: many_to_one, sql: "{purchases.buyer} = {customers.id}"}
  - name: customers
    sql_table: customers
    dimensions:
      - {name: id, type: number, sql: id, primary_key: true}
      - {name: city, type: string, sql: city}
"""
    )
    child = tmp_path / "child.yaml"
    child.write_text(
        """
cubes:
  - name: orders
    sql_table: orders
    extends: purchases
    dimensions:
      - {name: buyer, type: number, sql: actual_fk}
views:
  - name: by_city
    cubes:
      - {join_path: orders, includes: [count]}
      - {join_path: orders.customers, includes: [city]}
"""
    )
    summary = tmp_path / "summary.yml"
    summary.write_text(
        """
views:
  - name: summary
    cubes:
      - {join_path: by_city, includes: "*"}
"""
    )
    adapter = CubeAdapter()
    graph = adapter.parse_files(iter([summary, child, base]))
    assert graph.models["summary"]._source_file == str(summary)
    assert graph.models["by_city"]._source_file == graph.models["orders"]._source_file == str(child)
    assert graph.models["purchases"]._source_file == str(base)
    exported = tmp_path / "combined.yml"
    adapter.export(graph, exported)
    layer = SemanticLayer(auto_register=False)
    layer.adapter.execute("create table orders as select 1 as actual_fk")
    layer.adapter.execute("create table customers as select 1 as id, 'Paris' as city")
    for current in (graph, adapter.parse(exported)):
        layer.graph = current
        assert layer.query(metrics=["summary.count"], dimensions=["summary.city"]).fetchall() == [("Paris", 1)]
    layer.adapter.close()


def test_view_alias_overrides_do_not_redirect_hidden_measure_inputs(tmp_path):
    path = tmp_path / "orders.yml"
    path.write_text(
        """
cubes:
  - name: orders
    sql_table: orders
    measures:
      - {name: revenue, type: sum, sql: amount}
      - {name: cost, type: sum, sql: cost}
      - {name: margin, type: number, sql: "{revenue} - {cost}"}
views:
  - name: summary
    cubes:
      - {join_path: orders, includes: [margin, revenue]}
      - {join_path: orders, includes: [{name: cost, alias: revenue}]}
"""
    )
    layer = SemanticLayer(auto_register=False)
    layer.graph = CubeAdapter().parse(path)
    layer.adapter.execute("create table orders as select 42 as amount, 12 as cost")
    assert layer.query(metrics=["summary.margin", "summary.revenue"]).fetchall() == [(30, 12)]
    layer.adapter.close()


def test_graph_calculation_ignores_aggregates_in_comments_and_strings(tmp_path):
    graph = SemanticGraph()
    graph.add_model(Model(name="orders", table="orders", metrics=[Metric(name="total", agg="sum", sql="amount")]))
    graph.add_metric(Metric(name="adjusted", type="derived", sql="orders.total + LENGTH('COUNT(') /* SUM(amount) */"))
    path = tmp_path / "orders.yml"
    CubeAdapter().export(graph, path)
    layer = SemanticLayer(auto_register=False)
    layer.graph = CubeAdapter().parse(path)
    layer.adapter.execute("create table orders as select 10 as amount")
    assert layer.query(metrics=["adjusted"]).fetchall() == [(16,)]
    layer.adapter.close()


def test_export_retains_unregistered_cube_views(tmp_path):
    path = tmp_path / "orders.yml"
    path.write_text("""
cubes:
  - name: orders
    sql_table: orders
    measures: [{name: count, type: count}]
views:
  - name: summary
    cubes: [{join_path: orders, includes: [count]}]
    default_filters: [{member: unknown, operator: equals, values: [paid]}]
""")
    graph = CubeAdapter().parse(path)
    graph._cube_metadata_views = {"summary": graph.models.pop("summary")}
    CubeAdapter().export(graph, path)
    assert yaml.safe_load(path.read_text())["views"][0]["name"] == "summary"
    assert "summary" not in graph.models
