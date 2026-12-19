"""Native EXPLAIN retains DuckDB's plans and shows each metric's filter context."""

import json

import pytest
from test_catalog_host import execute
from test_yardstick_host import FACTS, MEASURE, MODEL


@pytest.fixture(scope="module", autouse=True)
def native_parser():
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2."):
        pytest.skip("Native metric EXPLAIN requires DuckDB 2")


@pytest.fixture(scope="module", params=["local", "shared"])
def setup(request):
    store = "set yardstick_definition_table='memory.main.definitions';" if request.param == "shared" else ""
    return FACTS + MODEL + store + MEASURE


@pytest.mark.parametrize(
    ("source", "field", "expected"),
    [
        ("sales", "s.revenue", "sales.revenue (bare) = caller"),
        ("sales", "aggregate(s.revenue)", "sales.revenue (aggregate) = caller"),
        ("yard_sales", "s.revenue", "yard_sales.revenue (bare) = declared"),
        ("yard_sales", "aggregate(s.revenue)", "yard_sales.revenue (aggregate) = caller"),
    ],
)
def test_explain_retains_physical_plan_and_marks_context(setup, source, field, expected):
    query = f"select {field} as total from {source} s where s.region = 'west'"
    rows, analyzed = execute(f"explain {query};\nexplain (analyze, format json) {query};", setup=setup)
    assert [row["explain_key"] for row in rows] == ["physical_plan"]
    plan = rows[0]["explain_value"]
    assert "facts" in plan
    assert expected in plan
    assert plan.count("SQLCtx filter context") == 1
    assert [row["explain_key"] for row in analyzed] == ["analyzed_plan"]
    profile = json.loads(analyzed[0]["explain_value"])
    assert profile["query"]["total_rows_scanned"] > 0
    assert profile["operator"]


def test_metric_explain_stays_with_its_statement_and_preserves_other_formats(setup):
    query = "select aggregate(revenue) as total from yard_sales"
    rows, structured, physical = execute(
        f"""
        explain /* source */ (format text) {query};
        explain (format json) {query};
        explain select amount as revenue from facts;
        """,
        setup=setup + "set explain_output = 'all';",
    )
    assert [row["explain_key"] for row in rows] == ["logical_plan", "logical_opt", "physical_plan"]
    for row in rows:
        assert row["explain_value"].count("yard_sales.revenue (aggregate) = caller") == 1
    for row in structured:
        assert isinstance(json.loads(row["explain_value"]), list)
    for row in physical:
        assert "SQLCtx filter context" not in row["explain_value"]


def test_native_explain_does_not_require_a_valid_semantic_catalog():
    rows = execute(
        "select count(*) as n from facts;",
        setup=FACTS + "create macro __sqlctx_catalog() as 42;\nexplain select id from facts;",
    )
    assert rows == [[{"n": 3}]]


def test_analyze_preserves_temporary_measure_batch_cleanup():
    analyzed, remaining = execute(
        "create temp view m as select sum(amount) as measure total from facts; "
        "explain analyze select aggregate(total) from m;\n"
        "select count(*) as n from duckdb_views() where view_name='m';",
        setup=FACTS,
    )
    assert "facts" in analyzed[0]["explain_value"]
    assert "SQLCtx filter context" not in analyzed[0]["explain_value"]
    assert remaining == [{"n": 0}]
