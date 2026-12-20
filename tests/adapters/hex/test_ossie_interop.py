"""Execution and fidelity checks for Hex projects emitted by Apache Ossie."""

import duckdb
import pytest
import yaml

from sqlctx import Dimension, Metric, Model, Relationship, SemanticLayer
from sqlctx.adapters.hex import HexAdapter
from sqlctx.adapters.ossie import OssieAdapter
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.fidelity import capture_export_report, capture_import_report


def test_ossie_hidden_display_hints_map_to_internal_visibility(tmp_path):
    source = tmp_path / "source.yml"
    source.write_text(
        """\
version: 0.3.0.dev0
name: hidden
datasets:
  - name: orders
    source: orders
    fields:
      - name: amount
        datatype: Decimal
        expression: {sql: amount}
      - name: refund
        datatype: Decimal
        display_name: Refunded amount
        expression: {sql: refund}
        extended_metadata: {hidden: true}
metrics:
  - name: total_refunds
    datatype: Decimal
    display_name: Total refunds
    expression: {sql: SUM(orders.refund)}
    extended_metadata: {hidden: true}
"""
    )
    graph = OssieAdapter().parse(source)
    destination = tmp_path / "hex.yml"
    HexAdapter().export(graph, destination)
    model = yaml.safe_load(destination.read_text())
    assert "visibility" not in model["dimensions"][0]
    assert model["dimensions"][1]["visibility"] == "internal"
    assert model["dimensions"][1]["name"] == "Refunded amount"
    assert model["measures"] == [
        {
            "id": "total_refunds",
            "type": "number",
            "name": "Total refunds",
            "visibility": "internal",
            "func_sql": "SUM(${refund})",
        }
    ]
    assert graph.models["orders"].get_dimension("refund").public
    assert graph.metrics["total_refunds"].public


@pytest.fixture
def project(tmp_path):
    source = tmp_path / "project.yml"
    source.write_text(
        """\
id: orders
base_sql_table: orders
dimensions:
  - {id: customer_id, type: number, expr_sql: buyer_fk}
  - {id: net, type: number, expr_sql: '${amount} - 1'}
  - {id: amount, type: number, expr_sql: cents / 100}
measures:
  - {id: total, func_sql: 'SUM(${net})'}
  - {id: weighted, func_sql: 'SUM(${net} * ${buyer.weight})'}
  - {id: simple, func: sum, of: net}
relations:
  - id: buyer
    target: customers
    type: many_to_one
    join_sql: ${customer_id} = ${buyer.id}
---
id: customers
base_sql_table: customers
dimensions:
  - {id: id, type: number, unique: true, expr_sql: pk}
  - {id: email, type: string, unique: true}
  - {id: weight, type: number}
"""
    )
    return HexAdapter().parse(source)


def _result(graph, metric, engine="auto"):
    layer = SemanticLayer(auto_register=False, engine=engine)
    layer.graph = graph
    with duckdb.connect() as db:
        db.execute("create table orders as select * from (values (1, 300), (2, 500)) t(buyer_fk, cents)")
        db.execute("create table customers as select * from (values (1, 7), (2, 3)) t(pk, weight)")
        return db.execute(layer.compile(metrics=[f"orders.{metric}"])).fetchone()


def test_semantic_references_execute_and_roundtrip(project, tmp_path):
    adapter = HexAdapter()
    destination = tmp_path / "output"
    adapter.export(project, destination)
    orders = yaml.safe_load((destination / "orders.yml").read_text())
    assert orders["relations"][0]["join_sql"] == "${customer_id} = ${buyer.id}"
    assert orders["measures"][1]["func_sql"] == "SUM(${net} * ${buyer.weight})"
    assert orders["measures"][2]["of"] == "net"
    assert orders["dimensions"][1]["expr_sql"] == "${amount} - 1"
    for graph in [project, adapter.parse(destination)]:
        assert _result(graph, "total") == (6,)
        assert _result(graph, "weighted") == (26,)
        assert _result(graph, "simple") == (6,)
        assert graph.models["customers"].primary_key == "id"
        assert graph.models["customers"].unique_keys == [["email"]]


def test_placement_follows_unique_role_without_mutating_graph(project, tmp_path):
    project.add_metric(Metric(name="sales", type="derived", sql="SUM(orders.net)"))
    project.add_metric(Metric(name="value", type="derived", sql="SUM(orders.net * customers.weight)"))
    adapter = HexAdapter()
    destination = tmp_path / "output"
    adapter.export(project, destination)
    assert project.models["orders"].get_metric("value") is None
    converted = adapter.parse(destination)
    assert _result(converted, "sales") == (6,)
    assert _result(converted, "value") == (26,)
    relations = project.models["orders"].relationships
    relations.append(relations[0].model_copy(update={"name": "seller"}))
    with pytest.raises(ValueError, match="no hex model placement: value"):
        adapter.export(project, tmp_path / "ambiguous")


def test_extracted_aggregate_binds_calculated_dimension(project, tmp_path):
    project.add_metric(Metric(name="value", sql="SUM(orders.amount)"))
    project.add_metric(Metric(name="secret", sql="SUM(orders.amount)", visibility="private"))
    destination = tmp_path / "output"
    HexAdapter().export(project, destination)
    restored = HexAdapter().parse(destination)
    assert _result(restored, "value") == (8,)
    assert not restored.models["orders"].get_metric("secret").public
    assert restored.models["orders"].get_metric("secret").meta["visibility"] == "private"


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_cross_model_placement_preserves_root_and_qualifies_local_dimensions(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            dimensions=[Dimension(name="id", type="numeric"), Dimension(name="amount", type="numeric")],
            relationships=[Relationship(name="customers", type="many_to_one", foreign_key="cid", primary_key="id")],
        )
    )
    graph.add_model(
        Model(
            name="customers",
            table="customers",
            primary_key="id",
            dimensions=[Dimension(name="id", type="numeric"), Dimension(name="qty", type="numeric")],
        )
    )
    graph.add_metric(Metric(name="product", type="derived", sql="SUM(orders.id * customers.id)"))
    adapter = HexAdapter()
    adapter.export(graph, tmp_path / "output")
    # Compare the graph-level metric against its relocated model-level form.
    layer = SemanticLayer(auto_register=False, engine=engine, fallback=False)
    with duckdb.connect() as db:
        db.execute("create table orders as select * from (values (3, 1, 4), (7, 1, 6)) t(id, cid, amount)")
        db.execute("create table customers as select * from (values (1, 5), (2, 25)) t(id, qty)")
        layer.graph = graph
        assert db.execute(layer.compile(metrics=["product"])).fetchone() == (10,)
        layer.graph = adapter.parse(tmp_path / "output")
        assert db.execute(layer.compile(metrics=["orders.product"])).fetchone() == (10,)
        graph.add_metric(Metric(name="difference", type="derived", sql="SUM(orders.amount) - SUM(customers.qty)"))
        layer.graph = graph
        assert db.execute(layer.compile(metrics=["difference"])).fetchone() == (-20,)
        with pytest.raises(ValueError, match="no hex model placement: difference"):
            adapter.export(graph, tmp_path / "independent")
        assert not (tmp_path / "independent").exists()
        graph.add_metric(Metric(name="rate", type="derived", sql="SUM(customers.qty) - SUM(orders.amount)"))
        layer.graph = graph
        # Each SUM reads its own population. Joining the two order rows first
        # would count customer 1 twice and change (5 + 25) - (4 + 6) to 25.
        assert db.execute(layer.compile(metrics=["rate"])).fetchone() == (20,)
    with pytest.raises(ValueError, match="no hex model placement: difference, rate"):
        adapter.export(graph, tmp_path / "reversed")
    assert not (tmp_path / "reversed").exists()


def test_one_to_many_join_cannot_repeat_an_independent_owner_aggregate(project, tmp_path):
    project.models["orders"].relationships.clear()
    project.models["customers"].relationships.append(
        Relationship(name="orders", type="one_to_many", foreign_key="buyer_fk", primary_key="pk")
    )
    project.add_metric(
        Metric(name="value", type="derived", sql="SUM(customers.weight) + SUM(customers.weight * orders.net)")
    )
    with pytest.raises(ValueError, match="no hex model placement: value"):
        HexAdapter().export(project, tmp_path / "output")
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_physical_aggregate_does_not_bind_to_calculated_dimension_with_same_name(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    graph = SemanticGraph()
    orders = Model(
        name="orders",
        table="orders",
        dimensions=[Dimension(name="cents", type="numeric", sql="cents * 2")],
        metrics=[Metric(name="total", agg="sum", sql="cents")],
    )
    graph.add_model(orders)
    adapter = HexAdapter()
    destination = tmp_path / "output"
    assert _result(graph, "total", engine) == (800,)
    with pytest.raises(ValueError, match="shadowed column 'cents'"):
        adapter.export(graph, destination)
    assert not destination.exists()

    orders.dimensions.append(Dimension(name="raw_cents", type="numeric", sql="cents"))
    adapter.export(graph, destination)
    assert yaml.safe_load((destination / "orders.yml").read_text())["measures"][0]["of"] == "raw_cents"
    assert _result(adapter.parse(destination), "total", engine) == (800,)


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_filter_uses_semantic_dimension_and_custom_filter_cannot_disappear(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    source = tmp_path / "source.yml"
    model = {
        "id": "orders",
        "base_sql_table": "orders",
        "dimensions": [{"id": "amount", "type": "number"}, {"id": "status", "expr_sql": "raw_status"}],
        "measures": [{"id": "value", "func": "sum", "of": "amount", "filters": [{"expr_sql": "${status} = 'y'"}]}],
    }
    source.write_text(yaml.safe_dump(model))
    adapter = HexAdapter()
    graph = adapter.parse(source)
    destination = tmp_path / "output"
    adapter.export(graph, destination)
    with duckdb.connect() as db:
        db.execute("create table orders as select * from (values (4,'x','y'),(7,'y','x')) t(amount,raw_status,status)")
        for candidate in (graph, adapter.parse(destination)):
            layer = SemanticLayer(auto_register=False, engine=engine, fallback=False)
            layer.graph = candidate
            assert db.execute(layer.compile(metrics=["orders.value"])).fetchone() == (7,)
    measure = model["measures"][0]
    del measure["func"], measure["of"]
    measure["func_sql"] = "SUM(${amount})"
    source.write_text(yaml.safe_dump(model))
    with pytest.raises(ValueError, match="Cannot apply Hex filters to custom measure orders.value"):
        adapter.parse(source)


def test_join_refuses_a_physical_key_shadowed_by_another_dimension(tmp_path):
    source = tmp_path / "source.yml"
    source.write_text(
        """\
id: orders
base_sql_table: orders
dimensions:
  - {id: buyer_fk, expr_sql: fake_fk}
  - {id: buyer, expr_sql: buyer_fk}
relations:
  - id: customers
    join_sql: ${buyer} = ${customers.id}
"""
    )
    with pytest.raises(ValueError, match="shadowed column 'buyer_fk'"):
        HexAdapter().parse(source)


@pytest.mark.parametrize(
    "modifier", [{"fill_nulls_with": 0}, {"time_offset": "1 month"}, {"non_additive_dimension": "net"}]
)
def test_unrepresentable_graph_metric_modifiers_block_export(project, tmp_path, modifier):
    project.add_metric(Metric(name="value", sql="SUM(orders.amount)", **modifier))
    with pytest.raises(ValueError, match="no hex model placement: value"):
        HexAdapter().export(project, tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_composite_key_diagnostic(project, tmp_path):
    project.models["orders"].primary_key = ["customer_id", "amount"]
    with capture_export_report() as report:
        HexAdapter().export(project, tmp_path / "output")
    assert any(note.construct == "composite_key" and "customer_id, amount" in note.detail for note in report.notes)
    orders = yaml.safe_load((tmp_path / "output/orders.yml").read_text())
    assert not any(dim.get("unique") for dim in orders["dimensions"])


def test_placed_metric_reserves_existing_names_and_suffixes(project, tmp_path):
    project.add_metric(Metric(name="amount", sql="SUM(orders.net)", sql_is_complete=True))
    project.add_metric(Metric(name="amount_2", sql="SUM(orders.amount)", sql_is_complete=True))
    project.add_metric(Metric(name="orders.latest", sql="MAX(orders.net)", sql_is_complete=True), model_name="orders")
    destination = tmp_path / "output"
    with capture_export_report() as report:
        HexAdapter().export(project, destination)
    assert any(note.construct == "identifier_collision" and "amount_3" in note.detail for note in report.notes)
    restored = HexAdapter().parse(destination)
    assert _result(restored, "amount_3") == (6,)
    assert _result(restored, "amount_2") == (8,)
    assert _result(restored, "latest") == (4,)


def test_chained_join_retained_without_fabricating_two_table_predicate(tmp_path):
    adapter = HexAdapter()
    with capture_import_report() as report:
        graph = adapter.parse("tests/fixtures/hex/support_tickets.yml")
    assert any(note.construct == "relationship" and note.location == "organizations" for note in report.notes)
    assert "organizations" not in {rel.name for rel in graph.models["support_tickets"].relationships}
    destination = tmp_path / "export.yml"
    adapter.export(graph, destination)
    relations = yaml.safe_load(destination.read_text())["relations"]
    assert next(rel["join_sql"] for rel in relations if rel["id"] == "organizations") == (
        "customer_id = ${customers}.id AND ${customers}.org_id = ${organizations}.id"
    )


def test_calc_language_result_type_and_native_edits(tmp_path):
    source = tmp_path / "source.yml"
    source.write_text(
        """\
id: orders
base_sql_table: orders
dimensions:
  - {id: sold, expr_calc: 'DATE(created_at)', type: date}
measures:
  - {id: last_sale, type: date, func_calc: 'MAX(${sold})'}
  - {id: literal, func_sql: "MAX('${unknown}')"}
  - {id: counted, func: count, filters: [{expr_calc: '${sold} IS NOT NULL'}]}
"""
    )
    adapter = HexAdapter()
    graph = adapter.parse(source)
    destination = tmp_path / "export.yml"
    adapter.export(graph, destination)
    result = yaml.safe_load(destination.read_text())
    assert result["dimensions"][0]["expr_calc"] == "DATE(created_at)"
    assert result["measures"][0] == {"id": "last_sale", "type": "date", "func_calc": "MAX(${sold})"}
    assert result["measures"][1]["func_sql"] == "MAX('${unknown}')"
    assert result["measures"][2]["filters"] == [{"expr_calc": "${sold} IS NOT NULL"}]
    model = graph.models["orders"]
    model.get_metric("last_sale").sql = "MIN(sold)"
    model.get_dimension("sold").sql = "DATE(paid_at)"
    adapter.export(graph, destination)
    result = yaml.safe_load(destination.read_text())
    assert result["measures"][0]["func_sql"] == "MIN(sold)"
    assert "func_calc" not in result["measures"][0]
    assert result["dimensions"][0]["expr_sql"] == "DATE(paid_at)"


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_mixed_aggregate_expands_forward_measure_reference(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    source = tmp_path / "source.yml"
    source.write_text("""
id: orders
base_sql_table: orders
dimensions:
  - {id: amount, type: number, expr_sql: 'cents / 100'}
measures:
  - {id: average, func_sql: '${total} / COUNT(*)'}
  - {id: total, func: sum, of: amount}
""")
    adapter = HexAdapter()
    graph = adapter.parse(source)
    destination = tmp_path / "out"
    adapter.export(graph, destination)
    assert yaml.safe_load((destination / "orders.yml").read_text())["measures"][0]["func_sql"] == "${total} / COUNT(*)"
    for candidate in (graph, adapter.parse(destination)):
        assert _result(candidate, "average", engine) == (4,)

    graph.models["orders"].get_metric("total").agg = "max"
    adapter.export(graph, destination)
    assert _result(adapter.parse(destination), "average", engine) == (4,)


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_edits_to_source_dimensions_do_not_rebind_physical_expressions(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    source = tmp_path / "source.yml"
    source.write_text("""
id: orders
base_sql_table: orders
dimensions:
  - {id: amount, type: number, expr_sql: cents}
  - {id: net, type: number, expr_calc: '${amount} - 1'}
  - {id: large, type: boolean, expr_sql: 'cents > 400'}
measures:
  - {id: total, func: sum, of: amount}
  - {id: net_total, func_sql: 'SUM(${net})'}
  - {id: count_large, func: count, filters: [large]}
  - {id: inline_count, func: count, filters: [{expr_calc: '${amount} > 400'}]}
""")
    adapter = HexAdapter()
    graph = adapter.parse(source)
    orders = graph.models["orders"]
    orders.get_dimension("amount").sql = "buyer_fk"
    orders.get_dimension("large").sql = "buyer_fk > 400"
    destination = tmp_path / "out"
    adapter.export(graph, destination)
    for candidate in (graph, adapter.parse(destination)):
        assert _result(candidate, "total", engine) == (800,)
        assert _result(candidate, "net_total", engine) == (798,)
        assert _result(candidate, "count_large", engine) == (1,)
        assert _result(candidate, "inline_count", engine) == (1,)


@pytest.mark.parametrize("expr", ["${unknown}", "${amount} + 1"])
def test_unbound_and_cyclic_dimensions_fail(tmp_path, expr):
    source = tmp_path / "source.yml"
    source.write_text(yaml.safe_dump({"id": "orders", "dimensions": [{"id": "amount", "expr_sql": expr}]}))
    with pytest.raises(ValueError, match="Unknown or cyclic Hex dimension"):
        HexAdapter().parse(source)


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_related_simple_aggregate_executes_and_keeps_original_form(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    source = tmp_path / "source.yml"
    source.write_text("""
id: orders
base_sql_table: orders
dimensions:
  - {id: buyer, type: number, expr_sql: buyer_fk}
relations:
  - {id: buyer, target: customers, join_sql: '${buyer} = ${buyer.id}'}
measures:
  - {id: total, func: sum, of: buyer.weight}
---
id: customers
base_sql_table: customers
dimensions:
  - {id: id, type: number, expr_sql: pk, unique: true}
  - {id: weight, type: number, expr_sql: weight * 2}
""")
    adapter = HexAdapter()
    graph = adapter.parse(source)
    destination = tmp_path / "out"
    adapter.export(graph, destination)
    orders = yaml.safe_load((destination / "orders.yml").read_text())
    assert orders["measures"] == [{"id": "total", "func": "sum", "of": "buyer.weight"}]
    for candidate in (graph, adapter.parse(destination)):
        assert _result(candidate, "total", engine) == (20,)


def test_primary_key_precedes_other_unique_dimensions_and_legacy_relation_is_unambiguous(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="pk",
            unique_keys=[["email"]],
            dimensions=[Dimension(name="email", type="categorical"), Dimension(name="buyer", type="numeric")],
            relationships=[
                Relationship(
                    name="buyer", target_model="customers", type="many_to_one", foreign_key="buyer", primary_key="id"
                )
            ],
        )
    )
    adapter = HexAdapter()
    destination = tmp_path / "orders.yml"
    adapter.export(graph, destination)
    orders = adapter.parse(destination).models["orders"]
    assert orders.primary_key == "pk"
    assert orders.unique_keys == [["email"]]
    assert orders.relationships[0].foreign_key == "buyer"
    assert orders.relationships[0].primary_key == "id"


def test_composite_key_id_does_not_become_unique_on_reimport(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key=["id", "tenant"],
            dimensions=[Dimension(name="id", type="numeric"), Dimension(name="tenant", type="numeric")],
        )
    )
    destination = tmp_path / "orders.yml"
    adapter = HexAdapter()
    adapter.export(graph, destination)
    assert adapter.parse(destination).models["orders"].primary_key is None


def test_file_set_excludes_unrelated_yaml_and_preserves_sources(tmp_path):
    orders = tmp_path / "orders.yaml"
    buyers = tmp_path / "customers.yml"
    orders.write_text("""
id: orders
base_sql_table: orders
dimensions:
  - {id: buyer_id, type: number, expr_sql: buyer_fk}
relations:
  - {id: buyer, target: customers, join_sql: '${buyer_id} = ${buyer.id}'}
measures:
  - {id: total, func_sql: 'SUM(${buyer.weight})'}
""")
    buyers.write_text("""
id: customers
base_sql_table: customers
dimensions:
  - {id: id, type: number, unique: true, expr_sql: pk}
  - {id: weight, type: number}
""")
    (tmp_path / "unrelated.yml").write_text("not: [yaml")
    graph = HexAdapter().parse_files(iter([orders, buyers]))
    assert graph.models["orders"]._source_file == str(orders)
    assert graph.models["customers"]._source_file == str(buyers)
    assert _result(graph, "total") == (10,)


def test_inactive_relationship_does_not_make_a_placed_aggregate_ambiguous(project, tmp_path):
    edges = project.models["orders"].relationships
    edges.append(edges[0].model_copy(update={"name": "former_buyer", "active": False}))
    project.add_metric(Metric(name="value", type="derived", sql="SUM(orders.net * customers.weight)"))
    with capture_export_report() as report:
        HexAdapter().export(project, tmp_path / "out")
    assert any(note.location == "orders.former_buyer" for note in report.notes)
    assert _result(HexAdapter().parse(tmp_path / "out"), "value") == (26,)
