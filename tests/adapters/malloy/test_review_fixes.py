"""Regression tests for Malloy deep-review fixes."""

from __future__ import annotations

import duckdb
import pytest

from sqlctx import Dimension, Metric, Model, Relationship, SecurityPolicy
from sqlctx.adapters.malloy import MalloyAdapter
from sqlctx.core.semantic_graph import SemanticGraph
from tests.engine_helpers import compile_graph


def _parse(tmp_path, source: str, *, strict: bool = False):
    path = tmp_path / "model.malloy"
    path.write_text(source)
    return MalloyAdapter(strict=strict, warn_on_errors=False).parse(path)


def test_measure_grouped_by_partition_by_order_by_limit_rejected(tmp_path):
    """Measures with grouped_by/partition_by/order_by/limit must fail closed in strict mode."""
    src = """
source: orders is duckdb.table('orders') extend {
  primary_key: id
  measure: bad is amount.sum() { grouped_by: region }
  measure: good is amount.sum()
}
"""
    with pytest.raises(ValueError, match="grouped_by"):
        _parse(tmp_path, src, strict=True)

    graph = _parse(tmp_path, src, strict=False)
    orders = graph.get_model("orders")
    assert orders.get_metric("bad") is None
    assert orders.get_metric("good") is not None


def test_join_scoped_aggregate_with_expression_arg_rejected(tmp_path):
    """items.sum(price * qty) must not silently drop args or emit invalid 2-arg SUM."""
    src = """
source: items is duckdb.table('items') extend { primary_key: id }
source: orders is duckdb.table('orders') extend {
  primary_key: id
  join_many: items on id = items.order_id
  measure: item_rev is items.sum(price * qty)
}
"""
    with pytest.raises(ValueError, match="join-scoped"):
        _parse(tmp_path, src, strict=True)

    graph = _parse(tmp_path, src, strict=False)
    assert graph.get_model("orders").get_metric("item_rev") is None


def test_ungroup_all_and_exclude_rejected_in_strict_mode(tmp_path):
    """all() and exclude() must fail closed in strict mode instead of leaking raw Malloy SQL."""
    src = """
source: orders is duckdb.table('orders') extend {
  primary_key: id
  measure: rev is amount.sum()
  measure: pct_total is rev / all(rev)
}
"""
    with pytest.raises(ValueError, match="ExprUngroupContext"):
        _parse(tmp_path, src, strict=True)


def test_query_where_eq_null_lowers_to_is_null_and_tags_preserve_declared_name(tmp_path):
    """Query `where: status = null` lowers to `IS NULL`, and `# tag` annotations preserve query names."""
    src = """
source: orders is duckdb.table('orders') extend {
  primary_key: id
  dimension: status is status
  measure: cnt is count()
}
# doc = "tagged query"
query: missing_status is orders -> {
  where: status = null
  aggregate: cnt
}
"""
    graph = _parse(tmp_path, src)
    assert "missing_status" in graph.saved_queries
    sq = graph.saved_queries["missing_status"]
    assert any("IS NULL" in f.upper() for f in sq.filters)
    assert not any("= null" in f.lower() for f in sq.filters)


def test_equal_precedence_comparison_with_null_is_parenthesized(tmp_path):
    """(a = b) = null must lower with parentheses around (a = b)."""
    src = """
source: orders is duckdb.table('orders') extend {
  primary_key: id
  dimension: eq_null is (a = b) = null
}
"""
    graph = _parse(tmp_path, src)
    dim = graph.get_model("orders").get_dimension("eq_null")
    assert dim is not None
    assert "(a = b) IS NULL" in (dim.sql or "")


def test_join_source_arguments_rejected(tmp_path):
    """Joins with parameterized source arguments must not silently drop arguments."""
    src = """
source: base is duckdb.table('base') extend { primary_key: id }
source: orders is duckdb.table('orders') extend {
  primary_key: id
  join_one: base(min_val is 10) with base_id
}
"""
    with pytest.raises(ValueError, match="arguments"):
        _parse(tmp_path, src, strict=True)


def test_malloy_export_one_to_many_custom_pk_keywords_and_security(tmp_path):
    """Malloy export emits `on pk = target.fk` for one_to_many, keeps custom-SQL PK dims, quotes keywords, and rejects security."""
    g = SemanticGraph()
    g.add_model(Model(name="items", table="items", primary_key="id"))
    g.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="order_pk",
            dimensions=[
                Dimension(name="order_pk", type="categorical", sql="CAST(id AS VARCHAR)"),
                Dimension(name="source", type="categorical", sql="source_col"),
            ],
            relationships=[Relationship(name="items", type="one_to_many", foreign_key="order_id")],
        )
    )
    out = tmp_path / "exported.malloy"
    MalloyAdapter().export(g, out)
    text = out.read_text()
    assert "join_many: items on order_pk = items.order_id" in text
    assert "order_pk is CAST(id AS VARCHAR)" in text
    assert "`source`" in text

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
        MalloyAdapter().export(g_sec, tmp_path / "sec.malloy")


def test_joined_field_does_not_inherit_local_dimension_type(tmp_path):
    graph = _parse(
        tmp_path,
        """
    source: items is duckdb.table('items') extend {
      primary_key: id
      dimension: code is 1
    }
    source: orders is duckdb.table('orders') extend {
      primary_key: id
      join_one: items with item_id
      dimension: code is 'A'
      dimension: next_code is items.code + 1
    }
    """,
        strict=True,
    )
    assert graph.get_model("orders").get_dimension("next_code").sql == "items.code + 1"


def test_reserved_names_and_qualified_ratio_round_trip(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="source",
            table="orders",
            primary_key=["year"],
            dimensions=[Dimension(name="date", type="categorical", sql="order_date")],
            metrics=[
                Metric(name="count", agg="count"),
                Metric(name="sales", agg="sum", sql="amount"),
                Metric(name="average_price", type="ratio", numerator="source.sales", denominator="source.count"),
            ],
        )
    )
    out = tmp_path / "reserved.malloy"
    adapter = MalloyAdapter(strict=True)
    adapter.export(graph, out)
    emitted = out.read_text()
    assert "average_price is sales / `count`" in emitted
    reparsed = adapter.parse(out)
    orders = reparsed.get_model("source")
    assert orders.primary_key == "year"
    assert orders.get_dimension("date").sql == "order_date"
    assert orders.get_metric("count").agg == "count"
    with duckdb.connect() as con:
        con.execute("create table orders as select * from (values (1, 3), (2, 5)) t(year, amount)")
        assert con.execute(compile_graph(reparsed, metrics=["source.average_price"])).fetchone() == (4,)
    with out.open("a") as f:
        f.write("\nquery: totals is `source` -> { aggregate: `count` }\n")
    assert "totals" in adapter.parse(out).saved_queries


def test_composite_model_key_rejected_before_malloy_output(tmp_path):
    graph = SemanticGraph()
    graph.add_model(Model(name="orders", table="orders", primary_key=["year", "id"]))
    out = tmp_path / "orders.malloy"
    with pytest.raises(ValueError, match="composite primary key"):
        MalloyAdapter().export(graph, out)
    assert not out.exists()
