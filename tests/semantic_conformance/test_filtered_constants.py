"""Complete aggregates must apply predicates even when the input is a literal."""

import pytest
import sqlglot
from sqlglot import exp

from sqlctx import Dimension, Metric, Model, Relationship, SemanticLayer


@pytest.fixture(params=["python", "rust"])
def layer(request):
    if request.param == "rust":
        pytest.importorskip("sqlctx_rs")
    layer = SemanticLayer(engine=request.param, fallback=False, auto_register=False)
    layer.add_model(
        Model(
            name="orders",
            table="order_rows",
            primary_key="id",
            dimensions=[Dimension(name="region", type="categorical")],
            metrics=[Metric(name="total", agg="sum", sql="amount")],
        )
    )
    layer.adapter.execute("""
        create table order_rows(id integer primary key, amount integer, region varchar, status varchar);
        insert into order_rows values (1, 10, 'a', 'paid'), (2, null, 'a', 'paid'),
            (3, 100, 'a', 'open'), (4, 200, 'b', null);
    """)
    try:
        yield layer
    finally:
        layer.adapter.close()


def filtered(name, sql):
    return Metric(name=name, sql=sql, sql_is_complete=True, filters=["status = 'paid'"])


@pytest.mark.parametrize(
    "expression, paid, no_matches",
    [
        ("COUNT(2)", 2, 0),
        ("COUNT(1 + 0)", 2, 0),
        ("COUNT(DISTINCT 1)", 1, 0),
        ("COUNT(DISTINCT NULL)", 0, 0),
        ("COUNT(CAST(NULL AS INTEGER))", 0, 0),
        ("SUM(1)", 2, None),
        ("SUM(CAST(3 AS INTEGER))", 6, None),
        ("AVG(5)", 5, None),
        ("MIN(-2)", -2, None),
        ("MAX(7)", 7, None),
    ],
)
def test_filtered_constant_preserves_groups_and_sibling_population(layer, expression, paid, no_matches):
    layer.graph.models["orders"].metrics.append(filtered("selected", expression))
    sql = layer.compile(
        dimensions=["orders.region"], metrics=["orders.selected", "orders.total"], order_by=["orders.region"]
    )
    assert layer.last_engine_selection == {"engine": layer.engine, "reason": None}
    assert layer.adapter.execute(sql).fetchall() == [("a", paid, 110), ("b", no_matches, 200)]
    layer.adapter.execute("delete from order_rows")
    assert layer.adapter.execute(layer.compile(metrics=["orders.selected"])).fetchall() == [(no_matches,)]


@pytest.fixture
def items(layer):
    orders = layer.graph.models["orders"]
    orders.relationships.append(Relationship(name="items", type="one_to_many", foreign_key="order_id"))
    layer.add_model(
        Model(
            name="items",
            table="item_rows",
            primary_key="id",
            dimensions=[Dimension(name="category", type="categorical")],
        )
    )
    layer.adapter.execute("""
        create table item_rows(id integer, order_id integer, category varchar);
        insert into item_rows values (1, 1, 'a'), (2, 1, 'a'), (3, 2, 'a'), (4, 3, 'b'), (5, 4, 'b');
    """)
    return layer


def test_filtered_constant_deduplicates_source_keys(items):
    layer = items
    orders = layer.graph.models["orders"]
    orders.metrics.extend([filtered("paid", "SUM(1)"), filtered("distinct_paid", "COUNT(DISTINCT 1)")])
    sql = layer.compile(
        dimensions=["items.category"], metrics=["orders.paid", "orders.distinct_paid"], order_by=["items.category"]
    )
    assert layer.adapter.execute(sql).fetchall() == [("a", 2, 1), ("b", None, 0)]


@pytest.mark.parametrize("function", ["COUNT", "COUNT_BIG"])
@pytest.mark.parametrize("argument,expected", [("*", 2), ("amount", 1), ("DISTINCT 1", 1), ("NULL", 0)])
def test_tsql_filtered_counts_preserve_width_and_population(layer, function, argument, expected):
    layer.graph.models["orders"].metrics.append(filtered("paid", f"{function}({argument})"))
    sql = layer.compile(metrics=["orders.paid"], dialect="tsql")
    parsed = sqlglot.parse_one(sql, read="tsql")
    assert [node.args.get("big_int", False) for node in parsed.find_all(exp.Count)] == [function == "COUNT_BIG"]
    # DuckDB supplies the row oracle. The original TSQL AST above verifies the width.
    assert layer.adapter.execute(parsed.sql(dialect="duckdb")).fetchall() == [(expected,)]


@pytest.mark.parametrize("expression,expected", [("COUNT(2)", 2), ("SUM({model}.amount) + COUNT(*)", 12)])
def test_constant_branches_resolve_model_qualified_filters(layer, expression, expected):
    metric = filtered("qualified", expression)
    metric.filters = ["{model}.status = 'paid'"]
    layer.graph.models["orders"].metrics.append(metric)
    assert layer.query(metrics=["orders.qualified"]).fetchall() == [(expected,)]


@pytest.mark.parametrize("dimension", ["orders.region", "items.category"])
def test_tsql_grouped_counts_preserve_both_widths_and_deduplicate_fanout(items, dimension):
    layer = items
    layer.graph.models["orders"].metrics.extend([filtered("small_n", "COUNT(*)"), filtered("big_n", "COUNT_BIG(*)")])
    sql = layer.compile(
        metrics=["orders.small_n", "orders.big_n"], dimensions=[dimension], order_by=[dimension], dialect="tsql"
    )
    parsed = sqlglot.parse_one(sql, read="tsql")
    assert sorted(node.args.get("big_int", False) for node in parsed.find_all(exp.Count)) == [False, True]
    assert not any(isinstance(key, exp.Literal) for group in parsed.find_all(exp.Group) for key in group.expressions)
    assert layer.adapter.execute(parsed.sql(dialect="duckdb")).fetchall() == [("a", 2, 2), ("b", 0, 0)]


@pytest.mark.parametrize(
    "expression,paid,unmatched",
    [
        ("SUM(amount) + COUNT(*)", 12, None),
        ("SUM(amount) + SUM(1)", 12, None),
        ("SUM({model}.amount) / COUNT(*)", 5, None),
        ("COUNT(orders.amount) + COUNT(DISTINCT 1)", 2, 0),
        ("COUNT(*) + COUNT(2)", 4, 0),
        ("COALESCE(SUM(COALESCE(amount, 7)), 0)", 17, 0),
        ("AVG(COALESCE(amount, 7)) + COUNT(amount)", 9.5, None),
        ("COUNT(*) FILTER (WHERE amount IS NULL)", 1, 0),
        ("AVG(DISTINCT COALESCE(amount, 7))", 8.5, None),
    ],
)
@pytest.mark.parametrize("dimension", ["orders.region", "items.category"])
def test_mixed_formula_masks_every_aggregate_input(items, expression, paid, unmatched, dimension):
    metric = filtered("mixed", expression)
    items.graph.models["orders"].metrics.append(metric)
    sql = items.compile(metrics=["orders.mixed"], dimensions=[dimension], order_by=[dimension])
    assert items.adapter.execute(sql).fetchall() == [("a", paid), ("b", unmatched)]
    assert metric.sql == expression
    assert metric.filters == ["status = 'paid'"]


@pytest.mark.parametrize("predicate", ["orders.status LIKE 'paid'", "lower(status) = 'paid'"])
def test_row_predicate_masks_whole_complete_argument(layer, predicate):
    metric = filtered("selected", "SUM(COALESCE(amount, 7))")
    metric.filters = [predicate]
    layer.graph.models["orders"].metrics.append(metric)
    sql = layer.compile(
        metrics=["orders.selected", "orders.total"], dimensions=["orders.region"], order_by=["orders.region"]
    )
    assert layer.adapter.execute(sql).fetchall() == [("a", 17, 110), ("b", None, 200)]


@pytest.mark.parametrize("expression", ["COUNT(*) OVER ()", "COUNT(DISTINCT *)"])
def test_opaque_formula_cannot_silently_lose_its_filter(layer, expression):
    layer.graph.models["orders"].metrics.append(filtered("unbound", expression))
    with pytest.raises(ValueError, match="metric.complete_filters"):
        layer.compile(metrics=["orders.unbound"])


@pytest.mark.parametrize("reference", ["paid", "twice"])
def test_unowned_filtered_complete_graph_metric_rejected_only_when_needed(layer, reference):
    layer.add_metric(filtered("paid", "SUM(orders.amount)"))
    layer.add_metric(Metric(name="twice", type="derived", sql="paid * 2"))
    assert layer.adapter.execute(layer.compile(metrics=["orders.total"])).fetchall() == [(310,)]
    with pytest.raises(ValueError, match="metric.complete_filters"):
        layer.compile(metrics=[reference])


def test_owned_filtered_graph_formula_uses_only_matching_inputs(layer):
    layer.graph.add_metric(filtered("paid", "SUM(orders.amount) + COUNT(orders.amount)"), model_name="orders")
    layer.graph.add_metric(filtered("mixed", "SUM(orders.amount) + COUNT(*)"), model_name="orders")
    assert layer.adapter.execute(layer.compile(metrics=["paid"])).fetchall() == [(11,)]
    assert layer.adapter.execute(layer.compile(metrics=["mixed"])).fetchall() == [(12,)]
