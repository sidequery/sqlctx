"""Composite GoodData keys must constrain joins, not just survive metadata export."""

import json

import duckdb
import pytest

from sqlctx import Dimension, Metric, Model, Relationship
from sqlctx.adapters.gooddata import GoodDataAdapter, GoodDataParseError
from sqlctx.adapters.ossie import OssieAdapter
from sqlctx.core.semantic_graph import SemanticGraph
from tests.engine_helpers import compile_graph


def model_payload():
    return {
        "ldm": {
            "datasets": [
                {
                    "id": "customers",
                    "dataSourceTableId": "customers",
                    "grain": [{"id": "region", "type": "attribute"}, {"id": "code", "type": "attribute"}],
                    "attributes": [
                        {"id": "region", "sourceColumn": "pk_region"},
                        {"id": "code", "sourceColumn": "pk_code"},
                        {"id": "customer_name", "sourceColumn": "display_name"},
                    ],
                },
                {
                    "id": "orders",
                    "dataSourceTableId": "orders",
                    "grain": [{"id": "order_id", "type": "attribute"}],
                    "attributes": [{"id": "order_id", "sourceColumn": "id"}],
                    "facts": [{"id": "revenue", "sourceColumn": "amount", "sourceColumnDataType": "NUMERIC"}],
                    "references": [
                        {
                            "identifier": {"id": "customers", "type": "dataset"},
                            "sources": [
                                {"column": "fk_code", "target": {"id": "code", "type": "attribute"}},
                                {"column": "fk_region", "target": {"id": "region", "type": "attribute"}},
                            ],
                        }
                    ],
                },
            ]
        }
    }


def test_compound_grain_and_reordered_targets_execute_correct_join(tmp_path):
    source = tmp_path / "ldm.json"
    source.write_text(json.dumps(model_payload()))
    adapter = GoodDataAdapter()
    graph = adapter.parse(source)
    assert graph.models["customers"].primary_key == ["pk_region", "pk_code"]
    relationship = graph.models["orders"].relationships[0]
    assert relationship.foreign_key == ["fk_code", "fk_region"]
    assert relationship.primary_key == ["pk_code", "pk_region"]
    sql = compile_graph(graph, metrics=["orders.revenue"], dimensions=["customers.customer_name"])
    with duckdb.connect() as conn:
        conn.execute(
            "CREATE TABLE customers AS SELECT * FROM (VALUES ('north', 1, 'Alice'), ('south', 1, 'Bob'), ('north', 2, 'Carol')) t(pk_region, pk_code, display_name)"
        )
        conn.execute(
            "CREATE TABLE orders AS SELECT * FROM (VALUES (1, 'north', 1, 10), (2, 'south', 1, 20), (3, 'north', 2, 30)) t(id, fk_region, fk_code, amount)"
        )
        assert sorted(conn.execute(sql).fetchall()) == [("Alice", 10), ("Bob", 20), ("Carol", 30)]
    output = tmp_path / "exported.json"
    adapter.export(graph, output)
    exported = json.loads(output.read_text())["ldm"]["datasets"]
    assert [item["id"] for item in exported[0]["grain"]] == ["region", "code"]
    assert exported[1]["references"][0]["sources"] == model_payload()["ldm"]["datasets"][1]["references"][0]["sources"]


def test_unknown_explicit_target_is_rejected_instead_of_using_default_key(tmp_path):
    payload = model_payload()
    payload["ldm"]["datasets"][1]["references"][0]["sources"][0]["target"]["id"] = "missing"
    source = tmp_path / "ldm.json"
    source.write_text(json.dumps(payload))
    with pytest.raises(GoodDataParseError, match="target attribute 'missing' does not exist"):
        GoodDataAdapter().parse(source)


def test_key_uses_attribute_column_not_display_label_column(tmp_path):
    payload = model_payload()
    attribute = payload["ldm"]["datasets"][0]["attributes"][0]
    attribute["labels"] = [{"id": "region_label", "sourceColumn": "region_description"}]
    attribute["defaultView"] = {"id": "region_label", "type": "label"}
    source = tmp_path / "labels.json"
    source.write_text(json.dumps(payload))
    adapter = GoodDataAdapter()
    graph = adapter.parse(source)
    assert graph.models["customers"].get_dimension("region").sql == "region_description"
    assert graph.models["customers"].primary_key_columns == ["pk_region", "pk_code"]
    assert graph.models["orders"].relationships[0].primary_key_columns == ["pk_code", "pk_region"]
    output = tmp_path / "out.json"
    adapter.export(graph, output)
    exported = json.loads(output.read_text())["ldm"]["datasets"][0]["attributes"][0]
    assert exported["sourceColumn"] == "pk_region"
    assert exported["labels"][0]["sourceColumn"] == "region_description"
    graph.models["customers"].get_dimension("region").sql = "new_description"
    graph.models["customers"].primary_key = ["new_key", "pk_code"]
    adapter.export(graph, output)
    restored = adapter.parse(output)
    assert restored.models["customers"].get_dimension("region").sql == "new_description"
    assert restored.models["orders"].relationships[0].primary_key_columns == ["pk_code", "new_key"]


def test_labelled_native_key_edit_survives_export_and_conflicts_are_rejected(tmp_path):
    payload = model_payload()
    payload["ldm"]["datasets"][0]["attributes"][0]["labels"] = [
        {"id": "region_label", "sourceColumn": "region_description"}
    ]
    path = tmp_path / "ldm.json"
    path.write_text(json.dumps(payload))
    adapter = GoodDataAdapter()
    graph = adapter.parse(path)
    customers = graph.models["customers"]
    customers.get_dimension("region").metadata["gooddata"]["key_source_column"] = "new_pk_region"
    graph.models["orders"].relationships[0].primary_key = ["pk_code", "new_pk_region"]
    adapter.export(graph, path)
    restored = adapter.parse(path)
    assert restored.models["customers"].get_dimension("region").sql == "region_description"
    assert restored.models["customers"].primary_key == ["new_pk_region", "pk_code"]
    assert restored.models["orders"].relationships[0].primary_key == ["pk_code", "new_pk_region"]

    customers.primary_key = ["different_region", "pk_code"]
    with pytest.raises(ValueError, match="conflicting key edits"):
        adapter.export(graph, tmp_path / "conflict.json")


def test_legacy_flat_reference_to_grainless_target_does_not_invent_a_key(tmp_path):
    payload = model_payload()
    customers, orders = payload["ldm"]["datasets"]
    customers.pop("grain")
    ref = orders["references"][0]
    ref.pop("sources")
    ref.update(sourceColumns=["fk_code"], sourceColumnDataTypes=["INT"])
    path = tmp_path / "ldm.json"
    path.write_text(json.dumps(payload))
    adapter = GoodDataAdapter()
    adapter.export(adapter.parse(path), path)
    exported = json.loads(path.read_text())["ldm"]["datasets"][1]["references"][0]
    assert exported["sourceColumns"] == ["fk_code"]
    assert exported["sourceColumnDataTypes"] == ["INT"]
    assert adapter.parse(path).models["orders"].relationships[0].primary_key is None


def test_raw_fact_survives_ossie_and_returns_unaggregated_rows(tmp_path):
    events = {"id": "events", "dataSourceTableId": "events", "facts": [{"id": "raw_value", "sourceColumn": "v"}]}
    path = tmp_path / "events.json"
    path.write_text(json.dumps({"ldm": {"datasets": [events]}}))
    adapter = GoodDataAdapter()
    ossie = OssieAdapter()
    output = tmp_path / "events.yaml"
    with pytest.warns(UserWarning, match="runtime extension"):
        ossie.export(
            adapter.parse(path), output, scope_name="events", expression_dialect="ANSI_SQL", schema_version="0.3.0.dev0"
        )
    adapter.export(ossie.parse(output), path)
    restored = adapter.parse(path)
    assert restored.models["events"].get_metric("raw_value").agg is None
    with duckdb.connect() as conn:
        conn.execute("create table events as select * from (values (1), (2), (2)) t(v)")
        sql = compile_graph(restored, metrics=["events.raw_value"])
        assert sorted(conn.execute(sql).fetchall()) == [(1,), (2,), (2,)]


def test_graph_level_metrics_are_not_silently_dropped(tmp_path):
    graph = SemanticGraph()
    graph.add_metric(Metric(name="Total", agg="count"))
    with pytest.raises(ValueError, match="graph-level metrics"):
        GoodDataAdapter().export(graph, tmp_path / "out.json")


@pytest.mark.parametrize("edited_bindings", [("sql",), ("native_key",), ("model_key",), ("sql", "model_key")])
def test_unlabelled_attribute_rebinding_updates_key_and_generated_label(tmp_path, edited_bindings):
    source = tmp_path / "ldm.json"
    source.write_text(json.dumps(model_payload()))
    adapter = GoodDataAdapter()
    graph = adapter.parse(source)
    model = graph.models["customers"]
    dimension = model.get_dimension("region")
    if "sql" in edited_bindings:
        dimension.sql = "new_region"
    if "native_key" in edited_bindings:
        dimension.metadata["gooddata"]["key_source_column"] = "new_region"
    if "model_key" in edited_bindings:
        model.primary_key = ["new_region", "pk_code"]
    destination = tmp_path / "rebound.json"
    adapter.export(graph, destination)
    attribute = json.loads(destination.read_text())["ldm"]["datasets"][0]["attributes"][0]
    assert attribute["sourceColumn"] == "new_region"
    assert attribute["labels"][0]["sourceColumn"] == "new_region"
    imported = adapter.parse(destination)
    assert imported.models["customers"].get_dimension("region").sql == "new_region"
    assert imported.models["customers"].primary_key == ["new_region", "pk_code"]
    assert imported.models["orders"].relationships[0].primary_key == ["pk_code", "new_region"]


def test_unlabelled_attribute_rejects_conflicting_binding_edits_before_writing(tmp_path):
    source = tmp_path / "ldm.json"
    source.write_text(json.dumps(model_payload()))
    adapter = GoodDataAdapter()
    graph = adapter.parse(source)
    model = graph.models["customers"]
    model.get_dimension("region").sql = "new_region"
    model.primary_key = ["another_region", "pk_code"]
    destination = tmp_path / "output"
    with pytest.raises(ValueError, match="conflicting SQL and key source edits"):
        adapter.export(graph, destination)
    assert not destination.exists()


def test_native_export_resolves_reordered_target_columns_to_attribute_ids(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="customers",
            table="customers",
            primary_key=["pk_region", "pk_code"],
            dimensions=[
                Dimension(name="region", type="numeric", sql="pk_region"),
                Dimension(name="code", type="numeric", sql="pk_code"),
                Dimension(name="customer_name", type="categorical"),
            ],
        )
    )
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            metrics=[Metric(name="revenue", agg="sum", sql="amount")],
            relationships=[
                Relationship(
                    name="customers",
                    type="many_to_one",
                    foreign_key=["fk_code", "fk_region"],
                    primary_key=["pk_code", "pk_region"],
                )
            ],
        )
    )
    adapter = GoodDataAdapter()
    output = tmp_path / "ldm.json"
    adapter.export(graph, output)
    customers, orders = json.loads(output.read_text())["ldm"]["datasets"]
    assert [item["id"] for item in customers["grain"]] == ["region", "code"]
    assert orders["references"][0]["sources"] == model_payload()["ldm"]["datasets"][1]["references"][0]["sources"]
    with duckdb.connect() as conn:
        conn.execute(
            "create table customers as select * from (values (1, 2, 'Alice'), (2, 1, 'Bob')) t(pk_region, pk_code, customer_name)"
        )
        conn.execute("create table orders as select 2 as fk_code, 1 as fk_region, 50 as amount")
        for current in (graph, adapter.parse(output)):
            sql = compile_graph(current, metrics=["orders.revenue"], dimensions=["customers.customer_name"])
            assert conn.execute(sql).fetchall() == [("Alice", 50)]


def test_reference_and_table_edits_override_imported_bindings(tmp_path):
    payload = model_payload()
    orders = payload["ldm"]["datasets"][1]
    orders["dataSourceTableId"] = {"id": "orders", "dataSourceId": "prod", "path": ["public", "orders"]}
    orders["references"][0]["sources"][1]["dataType"] = "STRING"
    source = tmp_path / "input.json"
    source.write_text(json.dumps(payload))
    adapter = GoodDataAdapter()
    graph = adapter.parse(source)
    model = graph.models["orders"]
    model.table = "sales.transactions"
    model.relationships[0].foreign_key = ["fk_region", "new_code"]
    model.relationships[0].primary_key = ["pk_region", "pk_code"]
    output = tmp_path / "output.json"
    adapter.export(graph, output)
    exported = json.loads(output.read_text())["ldm"]["datasets"][1]
    assert exported["dataSourceTableId"] == {
        "id": "transactions",
        "dataSourceId": "prod",
        "path": ["sales", "transactions"],
        "type": "dataSource",
    }
    assert exported["references"][0]["sources"] == [
        {"column": "fk_region", "dataType": "STRING", "target": {"id": "region", "type": "attribute"}},
        {"column": "new_code", "target": {"id": "code", "type": "attribute"}},
    ]
    restored = adapter.parse(output).models["orders"]
    assert restored.table == model.table
    assert restored.relationships[0].foreign_key == ["fk_region", "new_code"]
    assert restored.relationships[0].primary_key == ["pk_region", "pk_code"]


@pytest.mark.parametrize(
    ("target_keys", "error"),
    [(["pk_region"], "one target key per source"), (["missing", "pk_code"], "No GoodData attribute")],
)
def test_export_rejects_unresolvable_target_edits(tmp_path, target_keys, error):
    source = tmp_path / "source.json"
    source.write_text(json.dumps(model_payload()))
    adapter = GoodDataAdapter()
    graph = adapter.parse(source)
    graph.models["orders"].relationships[0].primary_key = target_keys
    output = tmp_path / "output.json"
    with pytest.raises(ValueError, match=error):
        adapter.export(graph, output)
    assert not output.exists()


def test_reorder_and_rename_composite_grain_without_changing_reference_order(tmp_path):
    path = tmp_path / "ldm.json"
    path.write_text(json.dumps(model_payload()))
    adapter = GoodDataAdapter()
    graph = adapter.parse(path)
    graph.models["customers"].primary_key = ["pk_code", "new_region"]
    adapter.export(graph, path)
    restored = adapter.parse(path)
    assert restored.models["customers"].metadata["gooddata"]["grain"] == ["code", "region"]
    assert restored.models["customers"].get_dimension("region").sql == "new_region"
    assert restored.models["orders"].relationships[0].primary_key == ["pk_code", "new_region"]


def test_grain_only_attribute_rebinding_survives_ossie(tmp_path):
    payload = model_payload()
    payload["ldm"]["datasets"][0]["attributes"].pop(0)
    path = tmp_path / "ldm.json"
    path.write_text(json.dumps(payload))
    adapter = GoodDataAdapter()
    graph = adapter.parse(path)
    ossie = OssieAdapter()
    output = tmp_path / "orders.yaml"
    with pytest.warns(UserWarning, match="runtime extension"):
        ossie.export(graph, output, scope_name="orders", expression_dialect="ANSI_SQL", schema_version="0.3.0.dev0")
    restored = ossie.parse(output)
    restored.models["customers"].primary_key = ["new_region", "pk_code"]
    adapter.export(restored, path)
    rebound = adapter.parse(path)
    assert rebound.models["customers"].get_dimension("region").sql == "new_region"
    assert rebound.models["orders"].relationships[0].primary_key == ["pk_code", "new_region"]


def test_resolve_explicit_source_when_attributes_share_a_column(tmp_path):
    payload = model_payload()
    customers, orders = payload["ldm"]["datasets"]
    customers["attributes"].append({"id": "alt_code", "sourceColumn": "pk_code"})
    orders["references"][0]["sources"][0]["target"]["id"] = "alt_code"
    path = tmp_path / "ldm.json"
    path.write_text(json.dumps(payload))
    adapter = GoodDataAdapter()
    adapter.export(adapter.parse(path), path)
    restored = json.loads(path.read_text())["ldm"]["datasets"]
    assert restored[0]["grain"] == customers["grain"]
    assert restored[1]["references"][0]["sources"] == orders["references"][0]["sources"]


def test_flat_date_reference_without_granularities_keeps_its_key(tmp_path):
    payload = model_payload()
    payload["ldm"]["dateInstances"] = [{"id": "calendar"}]
    payload["ldm"]["datasets"][1]["references"] = [
        {"identifier": {"id": "calendar", "type": "dataset"}, "sourceColumns": ["order_date"]}
    ]
    path = tmp_path / "ldm.json"
    path.write_text(json.dumps(payload))
    adapter = GoodDataAdapter()
    graph = adapter.parse(path)
    adapter.export(graph, path)
    restored = adapter.parse(path)
    assert restored.models["calendar"].primary_key == graph.models["calendar"].primary_key
    assert restored.models["orders"].relationships[0].primary_key == graph.models["calendar"].primary_key
    graph.models["orders"].relationships[0].foreign_key = None
    with pytest.raises(ValueError, match="lost its source columns"):
        adapter.export(graph, path)


def test_custom_predicate_cannot_be_replaced_with_plain_column_pairs(tmp_path):
    path = tmp_path / "ldm.json"
    path.write_text(json.dumps(model_payload()))
    adapter = GoodDataAdapter()
    graph = adapter.parse(path)
    graph.models["orders"].relationships[0].sql = "{from}.fk_code = {to}.pk_code AND {to}.active"
    output = tmp_path / "out.json"
    with pytest.raises(ValueError, match="custom join predicate"):
        adapter.export(graph, output)
    assert not output.exists()
