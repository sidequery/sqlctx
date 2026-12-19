"""LookML emitted by the Apache Ossie BigQuery converter and native equivalents."""

import duckdb
import lkml
import pytest
import yaml

from sqlctx import Dimension, Metric, Model, SemanticLayer
from sqlctx.adapters.lookml import LookMLAdapter
from sqlctx.adapters.ossie import OssieAdapter
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.fidelity import capture_import_report


@pytest.mark.parametrize("frames", ["raw, time, date, week", "raw"])
def test_raw_timeframe_retained_and_resolved_at_source_precision(tmp_path, frames):
    path = tmp_path / "orders.lkml"
    path.write_text(
        """
        view: orders {
          dimension_group: placed {
            type: time datatype: datetime convert_tz: no
            timeframes: [FRAMES]
            sql: ${TABLE}.ordered_at ;;
          }
          measure: last_order { type: max sql: ${orders.placed_raw} ;; }
        }
    """.replace("FRAMES", frames)
    )
    adapter = LookMLAdapter()
    layer = SemanticLayer()
    layer.graph = adapter.parse(path)
    with duckdb.connect() as db:
        db.execute("create table orders as select timestamp '2025-01-01 12:34:56.123456' ordered_at")
        assert db.execute(layer.compile(metrics=["orders.last_order"])).fetchone()[0].microsecond == 123456
    adapter.export(layer.graph, path)
    group = lkml.load(path.read_text())["views"][0]["dimension_groups"][0]
    assert group["timeframes"] == frames.split(", ")
    assert group["datatype"] == "datetime"
    assert group["convert_tz"] == "no"


def test_derived_refs_survive_export_with_literal_and_function_names(tmp_path):
    path = tmp_path / "orders.lkml"
    path.write_text("""
        view: orders {
          measure: gross { type: sum sql: ${TABLE}.price ;; }
          measure: qty { type: sum sql: ${TABLE}.units ;; }
          measure: ratio { type: number sql: ${gross} / NULLIF(${qty}, 0) + LENGTH('gross') ;; }
        }
    """)
    adapter = LookMLAdapter()
    adapter.export(adapter.parse(path), path)
    measures = lkml.load(path.read_text())["views"][0]["measures"]
    assert measures[-1]["sql"] == "${gross} / NULLIF(${qty}, 0) + LENGTH('gross')"


def test_cross_view_helpers_retained_without_claiming_execution(tmp_path):
    path = tmp_path / "sales.lkml"
    path.write_text("""
        view: sales {
          dimension: store_id { type: number }
          measure: gross { type: sum hidden: yes sql: ${TABLE}.price ;; }
          measure: productivity { type: number sql: ${gross} / NULLIF(${stores.staff}, 0) ;; }
        }
        view: stores {
          dimension: id { type: number primary_key: yes }
          measure: staff { type: sum hidden: yes sql: ${TABLE}.employees ;; }
        }
        explore: sales {
          join: stores { relationship: many_to_one sql_on: ${sales.store_id} = ${stores.id} ;; }
        }
    """)
    adapter = LookMLAdapter()
    with capture_import_report() as report:
        graph = adapter.parse(path)
    assert report.is_blocked and any(note.construct == "cross_view_measure" for note in report.notes)
    assert not graph.models["sales"].get_metric("productivity")
    adapter.export(graph, path)
    restored = lkml.load(path.read_text())["views"][0]["measures"]
    assert restored[-1]["sql"] == "${gross} / NULLIF(${stores.staff}, 0)"
    graph.add_metric(Metric(name="productivity", sql="SUM(sales.price)"))
    with pytest.raises(ValueError, match="collides with an exported field"):
        adapter.export(graph, path)
    del graph.metrics["productivity"]
    graph.models["stores"].metrics.clear()
    with pytest.raises(ValueError, match="missing measure stores.staff"):
        adapter.export(graph, path)


def test_graph_aggregates_bound_to_unique_view_and_renamed_columns(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            dimensions=[
                Dimension(name="price", type="numeric", sql="{model}.amount * 2"),
                Dimension(name="id", type="numeric"),
            ],
        )
    )
    graph.add_model(Model(name="customers", table="customers"))
    graph.add_metric(Metric(name="gross", sql="SUM(orders.price)"))
    graph.add_metric(Metric(name="orders.qty", sql="COUNT(*)", sql_is_complete=True), model_name="orders")
    graph.add_metric(
        Metric(name="completed", sql="SUM(orders.price) FILTER (WHERE orders.id > 1)", sql_is_complete=True)
    )
    path = tmp_path / "orders.lkml"
    adapter = LookMLAdapter()
    adapter.export(graph, path)
    measures = lkml.load(path.read_text())["views"][0]["measures"]
    assert measures == [
        {"name": "gross", "type": "sum", "sql": "${price}"},
        {"name": "qty", "type": "count"},
        {"name": "completed", "type": "sum", "sql": "CASE WHEN ${id} > 1 THEN ${price} END"},
    ]
    layer = SemanticLayer()
    layer.graph = adapter.parse(path)
    with duckdb.connect() as db:
        db.execute("create table orders as from (values (1, 20), (2, 5)) t(id, amount)")
        assert db.execute(layer.compile(metrics=["orders.gross", "orders.qty", "orders.completed"])).fetchall() == [
            (50, 2, 10)
        ]
    graph.add_metric(Metric(name="ambiguous", sql="SUM(orders.price) + SUM(customers.price)"))
    with pytest.raises(ValueError, match="graph-level metrics"):
        adapter.export(graph, path)


def test_owned_native_aggregates_use_physical_columns_and_owned_count_needs_no_sql(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            dimensions=[Dimension(name="amount", type="numeric", sql="raw_value + 3")],
        )
    )
    graph.add_metric(Metric(name="total", sql="SUM(orders.amount)"), model_name="orders")
    graph.add_metric(Metric(name="filled", sql="COUNT(amount)", sql_is_complete=True), model_name="orders")
    graph.add_metric(Metric(name="qty", agg="count"), model_name="orders")
    graph.add_metric(Metric(name="projected", sql="SUM(orders.amount)"))
    graph.add_metric(Metric(name="formula", sql="SUM({model}.amount) + MAX({model}.amount)"), model_name="orders")
    path = tmp_path / "orders.lkml"
    adapter = LookMLAdapter()
    adapter.export(graph, path)
    with duckdb.connect() as db:
        db.execute("create table orders as from (values (NULL, 2), (3, 5)) t(amount, raw_value)")
        for candidate, prefix in [(graph, ""), (adapter.parse(path), "orders.")]:
            layer = SemanticLayer(auto_register=False)
            layer.graph = candidate
            for name, expected in [("total", 3), ("filled", 1), ("qty", 2), ("projected", 13), ("formula", 21)]:
                assert db.execute(layer.compile(metrics=[prefix + name])).fetchall() == [(expected,)]


@pytest.mark.parametrize(
    "sql", ["SUM(orders.amount) AS total", "SUM(orders.amount) FILTER (WHERE AVG(orders.amount) > 1)"]
)
def test_graph_placement_rejects_invalid_aggregate_modifiers(tmp_path, sql):
    graph = SemanticGraph()
    graph.add_model(Model(name="orders", table="orders"))
    graph.add_metric(Metric(name="total", sql=sql, sql_is_complete=True))
    with pytest.raises(ValueError, match="graph-level metrics"):
        LookMLAdapter().export(graph, tmp_path / "unsupported.lkml")


def test_native_nullable_count_compound_and_filtered_aggregates(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            metrics=[
                Metric(name="cnt", agg="count", sql="amount"),
                Metric(name="ratio", sql="SUM(amount) / NULLIF(COUNT(DISTINCT id), 0)"),
                Metric(name="paid", sql="SUM(amount) FILTER (WHERE id > 1)"),
                Metric(name="paid_count", agg="count", sql="amount", filters=["id > 1"]),
                Metric(name="matching", agg="count", sql="*", filters=["id IN (2, 3)"]),
            ],
        )
    )
    path = tmp_path / "orders.lkml"
    adapter = LookMLAdapter()
    adapter.export(graph, path)
    measures = {m["name"]: m for m in lkml.load(path.read_text())["views"][0]["measures"]}
    assert measures["_ratio_sum_1"]["hidden"] == "yes"
    assert measures["_ratio_sum_1"]["sql"] == "${TABLE}.amount"
    assert measures["_ratio_count_distinct_2"]["type"] == "count_distinct"
    assert measures["paid"]["type"] == "sum"
    assert measures["_paid_count_sum_1"]["type"] == "sum"
    assert "THEN *" not in measures["_matching_sum_1"]["sql"]
    layer = SemanticLayer()
    layer.graph = adapter.parse(path)
    with duckdb.connect() as db:
        db.execute("create table orders as from (values (1, 10), (2, 20), (2, null)) t(id, amount)")
        assert db.execute(layer.compile(metrics=["orders.cnt", "orders.ratio", "orders.paid"])).fetchall() == [
            (2, 15, 20)
        ]
        assert db.execute(layer.compile(metrics=["orders.paid_count", "orders.matching"])).fetchall() == [(1, 2)]
        db.execute("delete from orders")
        assert db.execute(layer.compile(metrics=["orders.cnt", "orders.paid_count"])).fetchall() == [(0, 0)]


@pytest.mark.parametrize("predicate", ["flag > 10", "{model}.flag > 10", "orders.flag > 10", "flag IN (20)"])
def test_filtered_nullable_count_reads_physical_filter_column(tmp_path, predicate):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            dimensions=[Dimension(name="flag", type="numeric", sql="other_flag")],
            metrics=[
                Metric(name="matched", agg="count", sql="amount", filters=[predicate]),
                Metric(name="rows_matched", agg="count", sql="*", filters=["flag IN (20)"]),
            ],
        )
    )
    path = tmp_path / "orders.lkml"
    adapter = LookMLAdapter()
    adapter.export(graph, path)
    with duckdb.connect() as db:
        db.execute("create table orders as from (values (12, 20, 4), (null, 20, 4)) t(amount, flag, other_flag)")
        for candidate in (graph, adapter.parse(path)):
            layer = SemanticLayer(auto_register=False)
            layer.graph = candidate
            assert db.execute(layer.compile(metrics=["orders.matched", "orders.rows_matched"])).fetchall() == [(1, 2)]


@pytest.mark.parametrize("field", ["amount", "{model}.amount", "orders.amount"])
def test_compound_aggregates_and_filter_bind_projected_dimensions(tmp_path, field):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            dimensions=[Dimension(name="amount", type="numeric", sql="raw_amount + 1")],
            metrics=[
                Metric(name="combined", sql=f"SUM({field}) + MAX({field})"),
                Metric(name="matched", sql=f"SUM({field}) FILTER (WHERE {field} >= 5)"),
                Metric(name="physical", agg="sum", sql="amount"),
            ],
        )
    )
    path = tmp_path / "orders.lkml"
    adapter = LookMLAdapter()
    adapter.export(graph, path)
    with duckdb.connect() as db:
        db.execute("create table orders as select 3 amount, 9 raw_amount")
        for candidate in (graph, adapter.parse(path)):
            layer = SemanticLayer()
            layer.graph = candidate
            for metric, expected in [("combined", 20), ("matched", 10), ("physical", 3)]:
                assert db.execute(layer.compile(metrics=[f"orders.{metric}"])).fetchall() == [(expected,)]


@pytest.mark.parametrize("modifier", [{"fill_nulls_with": 99}, {"visibility": "private"}, {"offset_window": "1 month"}])
def test_graph_placement_rejects_unrepresentable_metric_modifiers(tmp_path, modifier):
    graph = SemanticGraph()
    graph.add_model(Model(name="orders", table="orders", dimensions=[Dimension(name="amount", type="numeric")]))
    graph.add_metric(Metric(name="value", sql="SUM(orders.amount)", **modifier))
    with pytest.raises(ValueError, match="graph-level metrics"):
        LookMLAdapter().export(graph, tmp_path / "unsafe.lkml")


@pytest.mark.parametrize("other_frame, source", [("date", "${TABLE}.ordered_at"), ("day_of_week", "${ts}")])
def test_raw_time_join_uses_source_key_and_retains_explore(tmp_path, other_frame, source):
    path = tmp_path / "orders.lkml"
    path.write_text(
        """
        view: orders {
          dimension: ts { sql: ${TABLE}.ordered_at ;; }
          dimension_group: placed { type: time timeframes: [raw, FRAME] sql: SOURCE ;; }
          measure: gross { type: sum sql: ${TABLE}.amount ;; }
        }
        view: calendar {
          dimension: day { primary_key: yes }
          dimension: season { type: string }
        }
        explore: orders {
          join: calendar { relationship: many_to_one sql_on: ${orders.placed_raw} = ${calendar.day} ;; }
        }
    """.replace("FRAME", other_frame).replace("SOURCE", source)
    )
    adapter = LookMLAdapter()
    layer = SemanticLayer(auto_register=False)
    layer.graph = adapter.parse(path)
    with duckdb.connect() as db:
        db.execute("create table orders as select date '2025-01-01' ordered_at, 10 amount")
        db.execute("create table calendar as select date '2025-01-01' as day, 'winter' season")
        sql = layer.compile(metrics=["orders.gross"], dimensions=["calendar.season"])
        assert db.execute(sql).fetchall() == [("winter", 10)]
    adapter.export(layer.graph, path)
    assert "${orders.placed_raw} = ${calendar.day}" in path.read_text()
    assert "raw" in lkml.load(path.read_text())["views"][0]["dimension_groups"][0]["timeframes"]
    assert adapter.parse(path).models["orders"].relationships
    if other_frame == "date":
        model = layer.graph.models["orders"]
        model.dimensions = [d for d in model.dimensions if d.name != "placed_date"]
        with pytest.raises(ValueError, match="missing raw timeframe orders.placed_raw"):
            adapter.export(layer.graph, path)


@pytest.mark.parametrize("source", ["${TABLE}.sold_at + INTERVAL '1 day'", "${TABLE}.sold_at"])
def test_raw_join_refuses_computed_or_shadowed_source_column(tmp_path, source):
    path = tmp_path / "orders.lkml"
    path.write_text(
        """
        view: orders {
          dimension: sold_at { sql: ${TABLE}.different_column ;; }
          dimension_group: placed { type: time timeframes: [raw] sql: SOURCE ;; }
        }
        view: calendar { dimension: day { primary_key: yes } }
        explore: orders {
          join: calendar { relationship: many_to_one sql_on: ${orders.placed_raw} = ${calendar.day} ;; }
        }
    """.replace("SOURCE", source)
    )
    with capture_import_report() as report:
        graph = LookMLAdapter().parse(path)
    assert not graph.models["orders"].relationships
    assert any(note.construct == "join_predicate" for note in report.notes)


def test_ossie_bigquery_export_preserves_types_and_compound_key(tmp_path):
    source = tmp_path / "orders.yaml"
    fields = [
        {"name": name, "datatype": datatype, "expression": {"sql": column}}
        for name, datatype, column in [
            ("id", "Integer", "id"),
            ("tenant", "Integer", "tenant"),
            ("ordered", "DateTime", "placed_at"),
        ]
    ]
    source.write_text(
        yaml.safe_dump(
            {
                "version": "0.3.0.dev0",
                "name": "orders_example",
                "datasets": [
                    {
                        "name": "orders",
                        "source": "my_project.sales.orders",
                        "primary_key": ["id", "tenant"],
                        "fields": fields,
                        "metrics": [{"name": "row_count", "expression": {"sql": "COUNT(*)"}}],
                    }
                ],
                "metrics": [{"name": "latest", "expression": {"sql": "MAX(orders.ordered)"}}],
            }
        )
    )
    graph = OssieAdapter(target_dialect="bigquery").parse(source)
    path = tmp_path / "orders.lkml"
    adapter = LookMLAdapter()
    adapter.export(graph, path)
    view = lkml.load(path.read_text())["views"][0]
    assert view["sql_table_name"] == "`my_project.sales.orders`"
    group = view["dimension_groups"][0]
    assert group["datatype"] == "datetime" and group["convert_tz"] == "no"
    assert group["sql"] == "${TABLE}.placed_at"
    assert next(m for m in view["measures"] if m["name"] == "latest")["sql"] == "${ordered_raw}"
    assert next(d for d in view["dimensions"] if d["name"] == "__ossie_row")["hidden"] == "yes"
    assert group["hidden"] == "yes"
    assert "AS STRING" in view["dimensions"][-1]["sql"]
    restored = adapter.parse(path)
    assert restored.models["orders"].primary_key == ["id", "tenant"]
    adapter.export(restored, path)
    view = lkml.load(path.read_text())["views"][0]
    assert "AS STRING" in view["dimensions"][-1]["sql"]
    assert view["dimension_groups"][0]["hidden"] == "yes"
