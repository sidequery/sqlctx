"""Regression tests for Holistics AML deep-review fixes."""

from __future__ import annotations

import duckdb
import pytest

from sqlctx import Dimension, Model, SecurityPolicy
from sqlctx.adapters.holistics import HolisticsAdapter
from sqlctx.core.semantic_graph import SemanticGraph
from tests.engine_helpers import compile_graph


def test_unquote_preserves_utf8_and_escape_single_quotes_escapes_backslash(tmp_path):
    """Non-ASCII UTF-8 strings must not become mojibake, and exported backslashes are escaped."""
    aml = tmp_path / "orders.model.aml"
    aml.write_text(
        """
Model orders {
  type: 'table'
  table_name: 'orders'
  label: 'Café € Orders'
  description: 'Path C:\\\\data and café'
  dimension id {
    type: 'number'
    definition: @sql {{ #SOURCE.id }};;
    primary_key: true
  }
}
""",
        encoding="utf-8",
    )
    graph = HolisticsAdapter().parse(aml)
    model = graph.get_model("orders")
    assert model.metadata["holistics"]["label"] == "Café € Orders"
    assert "café" in (model.description or "")

    out = tmp_path / "exported.aml"
    HolisticsAdapter().export(graph, out)
    reparsed = HolisticsAdapter().parse(out)
    assert reparsed.get_model("orders").description == model.description


def test_aql_concat_pipe_and_table_count_and_one_to_many_shorthand(tmp_path):
    """AQL || stays SQL concat, orders | count() becomes COUNT(*), and rel(a.id < b.a_id) parses as one_to_many."""
    (tmp_path / "orders.model.aml").write_text(
        """
Model orders {
  type: 'table'
  table_name: 'orders'
  dimension id { type: 'number'  definition: @sql {{ #SOURCE.id }};;  primary_key: true }
  dimension full_label { type: 'text'  definition: @aql first_name || ' ' || last_name;; }
  dimension a { type: 'number'  definition: @sql raw_a;; }
  measure approx_a { type: 'number'  definition: @sql approx_count({{ a }});;  aggregation_type: 'custom' }
  measure literal_not_agg { type: 'text'  definition: @sql 'sum(x)';;  aggregation_type: 'custom' }
}
"""
    )
    (tmp_path / "items.model.aml").write_text(
        """
Model items {
  type: 'table'
  table_name: 'items'
  dimension id { type: 'number'  definition: @sql {{ #SOURCE.id }};;  primary_key: true }
  dimension order_id { type: 'number'  definition: @sql {{ #SOURCE.order_id }};; }
}
"""
    )
    (tmp_path / "sales.dataset.aml").write_text(
        """
Dataset sales {
  models: [orders, items]
  relationships: [
    rel(orders.id < items.order_id, true)
  ]
  metric order_rows {
    type: 'number'
    definition: @aql orders | count();;
  }
}
"""
    )
    graph = HolisticsAdapter().parse(tmp_path)
    orders = graph.get_model("orders")
    assert orders.get_dimension("full_label").sql == "first_name || ' ' || last_name"
    # _bind_model_fields must not turn `approx_count(a)` into `(raw_a)pprox_count(a)`.
    assert orders.get_metric("approx_a").sql == "approx_count((raw_a))"
    # one_to_many shorthand `orders.id < items.order_id` produces a relationship on orders -> items.
    assert any(r.name == "items" and r.type == "one_to_many" for r in orders.relationships)

    sales = graph.get_model("sales")
    assert sales.get_metric("order_rows").sql == "COUNT(*)"


def test_holistics_unspaced_subtraction_and_export_guards(tmp_path):
    """Unspaced subtraction `10-5` parses, and export rejects `;;` breakout and model.security."""
    aml = tmp_path / "calc.model.aml"
    aml.write_text(
        """
Const offset = 10-5
Model orders {
  type: 'table'
  table_name: 'orders'
  dimension id { type: 'number'  definition: @sql {{ #SOURCE.id }};;  primary_key: true }
}
"""
    )
    graph = HolisticsAdapter().parse(aml)
    assert "orders" in graph.models

    g_semi = SemanticGraph()
    g_semi.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            dimensions=[Dimension(name="bad", type="categorical", sql="SELECT ';;' ")],
        )
    )
    with pytest.raises(ValueError, match=";;"):
        HolisticsAdapter().export(g_semi, tmp_path / "bad.aml")

    g_sec = SemanticGraph()
    g_sec.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            security=SecurityPolicy(row_filters=["tenant = 'a'"]),
        )
    )
    with pytest.raises(ValueError, match="security"):
        HolisticsAdapter().export(g_sec, tmp_path / "sec.aml")


def test_row_counts_keep_model_and_protect_string_data(tmp_path):
    source = tmp_path / "counts.aml"
    source.write_text("""
    Model orders {
      type: 'table'
      table_name: 'orders'
      dimension id { type: 'number' primary_key: true }
      dimension label { type: 'text' }
    }
    Model items {
      type: 'table'
      table_name: 'items'
      dimension id { type: 'number' primary_key: true }
    }
    Metric standalone_rows { type: 'number' definition: @aql count(orders);; }
    Dataset sales {
      models: [orders, items]
      metric order_rows { type: 'number' definition: @aql orders | count();; }
      metric item_rows { type: 'number' definition: @aql items | count_all();; }
      metric matches { type: 'number' definition: @aql count_if(orders.label = 'count(orders)');; }
    }
    """)
    graph = HolisticsAdapter().parse(source)
    with duckdb.connect() as con:
        con.execute("create table orders as select * from (values (1, 'count(orders)'), (2, 'other')) t(id, label)")
        con.execute("create table items as select 1 as id")
        for name, expected in (("order_rows", 2), ("item_rows", 1), ("standalone_rows", 2), ("matches", 1)):
            assert con.execute(compile_graph(graph, metrics=[name])).fetchone() == (expected,)


def test_counts_with_different_owners_require_separate_metrics(tmp_path):
    source = tmp_path / "counts.aml"
    source.write_text("""
    Model orders { table_name: 'orders' }
    Model items { table_name: 'items' }
    Dataset sales {
      models: [orders, items]
      metric rows { type: 'number' definition: @aql count(orders) + count(items);; }
    }
    """)
    with pytest.raises(ValueError, match="different model grains"):
        HolisticsAdapter().parse(source)
