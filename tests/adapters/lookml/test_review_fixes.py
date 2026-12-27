"""Regression tests for LookML deep-review fixes."""

from __future__ import annotations

import duckdb
import pytest

from sqlctx import Metric, Model, SecurityPolicy
from sqlctx.adapters.lookml import LookMLAdapter
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.core.semantic_layer import SemanticLayer


def test_sum_distinct_and_average_distinct_ignore_null_values(tmp_path):
    """sum_distinct/average_distinct must not subtract 10^18 or count NULL rows."""
    (tmp_path / "orders.view.lkml").write_text(
        """
view: orders {
  sql_table_name: orders ;;
  dimension: id { primary_key: yes  sql: ${TABLE}.id ;; }
  measure: total_distinct {
    type: sum_distinct
    sql_distinct_key: ${TABLE}.id ;;
    sql: ${TABLE}.amount ;;
  }
  measure: avg_distinct {
    type: average_distinct
    sql_distinct_key: ${TABLE}.id ;;
    sql: ${TABLE}.amount ;;
  }
}
"""
    )
    graph = LookMLAdapter().parse(tmp_path)
    layer = SemanticLayer(connection="duckdb://:memory:", auto_register=False)
    for model in graph.models.values():
        layer.add_model(model)
    con = layer.adapter.raw_connection
    con.execute("CREATE TABLE orders (id INT, amount DOUBLE)")
    con.execute("INSERT INTO orders VALUES (1, 10.0), (1, 10.0), (2, NULL), (3, 30.0)")

    row = layer.query(metrics=["orders.total_distinct", "orders.avg_distinct"]).fetchone()
    assert float(row[0]) == pytest.approx(40.0)
    assert float(row[1]) == pytest.approx(20.0)


def test_fiscal_month_and_quarter_are_positive_across_wrap_around(tmp_path):
    """fiscal_month_num and fiscal_quarter_of_year must stay in 1..12 / 1..4 on Jan–Mar."""
    (tmp_path / "orders.view.lkml").write_text(
        """
view: orders {
  sql_table_name: orders ;;
  dimension: id { primary_key: yes  sql: ${TABLE}.id ;; }
  dimension_group: created {
    type: time
    fiscal_month_offset: 3
    timeframes: [fiscal_month_num, fiscal_quarter_of_year]
    sql: ${TABLE}.created_at ;;
  }
}
"""
    )
    graph = LookMLAdapter().parse(tmp_path)
    model = graph.get_model("orders")
    month_dim = model.get_dimension("created_fiscal_month_num")
    quarter_dim = model.get_dimension("created_fiscal_quarter_of_year")
    assert month_dim is not None and quarter_dim is not None

    con = duckdb.connect()
    con.execute("CREATE TABLE orders (id INT, created_at DATE)")
    con.execute("INSERT INTO orders VALUES (1, DATE '2024-01-15'), (2, DATE '2024-03-15'), (3, DATE '2024-04-15')")
    month_sql = month_dim.sql.replace("{model}", "orders")
    quarter_sql = quarter_dim.sql.replace("{model}", "orders")
    rows = con.execute(f"SELECT id, ({month_sql}) AS fm, ({quarter_sql}) AS fq FROM orders ORDER BY id").fetchall()
    # With fiscal_month_offset: 3 (FY starts April): Jan=10/Q4, Mar=12/Q4, Apr=1/Q1.
    assert rows == [(1, 10, 4), (2, 12, 4), (3, 1, 1)]


def test_measure_filters_applied_to_percentile_list_and_distinct_measures(tmp_path):
    """Measure filters must be applied to percentile, list, and *_distinct measures."""
    (tmp_path / "orders.view.lkml").write_text(
        """
view: orders {
  sql_table_name: orders ;;
  dimension: id { primary_key: yes  sql: ${TABLE}.id ;; }
  dimension: status { type: string  sql: ${TABLE}.status ;; }
  measure: p90_completed {
    type: percentile
    percentile: 90
    sql: ${TABLE}.amount ;;
    filters: [status: "completed"]
  }
  measure: tag_list_completed {
    type: list
    sql: ${TABLE}.status ;;
    filters: [status: "completed"]
  }
  measure: sum_dist_completed {
    type: sum_distinct
    sql_distinct_key: ${TABLE}.id ;;
    sql: ${TABLE}.amount ;;
    filters: [status: "completed"]
  }
}
"""
    )
    graph = LookMLAdapter().parse(tmp_path)
    model = graph.get_model("orders")
    for name in ("p90_completed", "tag_list_completed", "sum_dist_completed"):
        metric = model.get_metric(name)
        assert metric is not None, f"Missing metric {name}"
        assert "CASE WHEN" in (metric.sql or ""), f"Filter missing on {name}: {metric.sql}"


def test_comma_filter_list_handles_null_empty_yes_no_and_numeric_range_requires_digits(tmp_path):
    """Comma lists must not turn NULL/EMPTY/yes/no into string literals, and range bounds require digits."""
    (tmp_path / "orders.view.lkml").write_text(
        """
view: orders {
  sql_table_name: orders ;;
  dimension: id { primary_key: yes  sql: ${TABLE}.id ;; }
  dimension: status { type: string  sql: ${TABLE}.status ;; }
  dimension: amount { type: number  sql: ${TABLE}.amount ;; }
  measure: status_or_null {
    type: count
    filters: [status: "active, NULL"]
  }
  measure: dash_only {
    type: count
    filters: [amount: "-"]
  }
}
"""
    )
    graph = LookMLAdapter().parse(tmp_path)
    model = graph.get_model("orders")
    m = model.get_metric("status_or_null")
    assert m is not None
    filter_sql = " ".join(m.filters or [])
    assert "IS NULL" in filter_sql
    assert "'NULL'" not in filter_sql

    m2 = model.get_metric("dash_only")
    assert m2 is not None
    assert ">= -" not in " ".join(m2.filters or [])


def test_lookml_dollar_expansion_preserves_literals_and_duration_uses_duckdb_date_diff(tmp_path):
    """${...} inside string literals/comments must stay untouched, and duration_group uses DuckDB DATE_DIFF order."""
    (tmp_path / "orders.view.lkml").write_text(
        """
view: orders {
  sql_table_name: orders ;;
  dimension: id { primary_key: yes  sql: ${TABLE}.id ;; }
  dimension: note {
    type: string
    sql: '${orders.id}' || ' -- ${TABLE}.id' ;;
  }
  dimension_group: delivery {
    type: duration
    intervals: [day]
    sql_start: ${TABLE}.ordered_at ;;
    sql_end: ${TABLE}.delivered_at ;;
  }
}
"""
    )
    graph = LookMLAdapter().parse(tmp_path)
    model = graph.get_model("orders")
    note = model.get_dimension("note")
    assert note is not None
    assert "'${orders.id}'" in (note.sql or "")
    days = model.get_dimension("delivery_days")
    assert days is not None
    assert days.sql == "DATE_DIFF('day', {model}.ordered_at, {model}.delivered_at)"


def test_lookml_export_rejects_model_security_and_unescapes_apostrophes(tmp_path):
    """LookML export rejects model.security and avoids doubling escaped apostrophes."""
    g_sec = SemanticGraph()
    g_sec.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            security=SecurityPolicy(row_filters=["tenant_id = '{{ user.tenant }}'"]),
        )
    )
    with pytest.raises(ValueError, match="security"):
        LookMLAdapter().export(g_sec, tmp_path / "sec.lkml")

    g = SemanticGraph()
    g.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            metrics=[
                Metric(name="special", agg="count", filters=["status = '-cancelled'"]),
                Metric(name="apos", agg="count", filters=["note = 'O''Brien'"]),
            ],
        )
    )
    out = tmp_path / "orders.lkml"
    LookMLAdapter().export(g, out)
    view_text = out.read_text()
    # Special Looker negation prefix '-cancelled' must not be emitted as shorthand filter.
    assert 'filters: [status: "-cancelled"]' not in view_text
    assert "O''''Brien" not in view_text


def test_lookml_rglob_skips_symlink_escaping_root(tmp_path):
    """Symlinked .lkml files pointing outside source root must not be read."""
    outside = tmp_path / "outside.view.lkml"
    outside.write_text("view: secret { sql_table_name: secret ;; dimension: id { primary_key: yes } }")
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "orders.view.lkml").write_text(
        "view: orders { sql_table_name: orders ;; dimension: id { primary_key: yes } }"
    )
    (proj / "escape.view.lkml").symlink_to(outside)

    graph = LookMLAdapter().parse(proj)
    assert "orders" in graph.models
    assert "secret" not in graph.models


def test_number_measure_dependencies_ignore_quoted_and_commented_placeholders(tmp_path):
    (tmp_path / "orders.view.lkml").write_text("""
    view: orders {
      sql_table_name: orders ;;
      dimension: id { primary_key: yes sql: ${TABLE}.id ;; }
      dimension: amount { type: number sql: ${TABLE}.amount ;; }
      measure: total {
        type: number
        sql: SUM(${amount}) /* ${orders.id} */ ;;
      }
      measure: twice {
        type: number
        sql: ${total} + SUM(${amount}) + LENGTH('${missing}') ;;
      }
    }
    """)
    graph = LookMLAdapter().parse(tmp_path)
    layer = SemanticLayer(connection="duckdb://:memory:", auto_register=False)
    layer.add_model(graph.get_model("orders"))
    layer.adapter.raw_connection.execute("create table orders as select 1 as id, 12 as amount")
    assert layer.query(metrics=["orders.total", "orders.twice"]).fetchone() == (12, 34)
