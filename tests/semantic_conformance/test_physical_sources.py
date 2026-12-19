"""Exercise physical source names retained by imported semantic graphs."""

import pytest

from sqlctx import Metric, Model, SemanticLayer
from sqlctx.core.inheritance import merge_model


@pytest.fixture(params=["python", "rust"])
def source_layer(request):
    if request.param == "rust":
        pytest.importorskip("sqlctx_rs")
    layer = SemanticLayer(engine=request.param, fallback=False, auto_register=False)
    try:
        yield layer
    finally:
        layer.adapter.close()


def _total(layer, **source):
    layer.add_model(Model(name="sales", metrics=[Metric(name="total", agg="sum", sql="amount")], **source))
    result = layer.query(metrics=["sales.total"]).fetchall()
    assert layer.last_engine_selection == {"engine": layer.engine, "reason": None}
    return result


@pytest.mark.parametrize("table", ["raw-data.order details", '"raw-data"."order details"'])
def test_qualified_names_preserve_individual_components(source_layer, table):
    source_layer.conn.execute('create schema "raw-data"')
    source_layer.conn.execute('create table "raw-data"."order details" as select 17 as amount')
    assert _total(source_layer, table=table) == [(17,)]


@pytest.mark.parametrize("expression", ["path", "quoted", "function"])
def test_duckdb_file_sources_keep_literals_and_table_functions(source_layer, tmp_path, expression):
    path = tmp_path / "shop's orders.csv"
    path.write_text("amount\n4\n6\n")
    quoted = "'" + str(path).replace("'", "''") + "'"
    table = {"path": str(path), "quoted": quoted, "function": f"read_csv_auto({quoted})"}[expression]
    assert _total(source_layer, table=table) == [(10,)]


def test_child_table_supersedes_parent_sql(source_layer):
    source_layer.conn.execute("create table physical_orders as select 42 as amount")
    parent = Model(name="parent", sql="select 1 as amount")
    source_layer.add_model(parent)
    assert _total(source_layer, table="physical_orders", extends="parent") == [(42,)]
    merged = merge_model(source_layer.graph.get_model("sales"), parent)
    assert merged.table == "physical_orders"
    assert merged.sql is None


def test_child_source_clear_is_field_specific():
    parent = Model(name="parent", table="orders")
    assert merge_model(Model(name="sales", extends="parent", sql=None), parent).table == "orders"
    assert merge_model(Model(name="sales", extends="parent", table=None), parent).table is None
    assert merge_model(Model(name="sales", extends="parent", sql="select 1"), parent).table is None
