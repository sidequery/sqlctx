"""Native EXPLAIN retains DuckDB's plans and shows each metric's filter context."""

import json

import pytest
from test_catalog_host import execute, literal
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


@pytest.mark.parametrize(
    "query",
    [
        "from yard_sales select aggregate(revenue)",
        "(select aggregate(revenue) from yard_sales)",
        "table yard_sales",
        "create table results as select aggregate(revenue) as total from yard_sales",
    ],
)
def test_explain_profile_preserves_the_complete_statement(setup, query):
    plan, analyzed = execute(f"explain {query};\nexplain (analyze, format json) {query};", setup=setup)
    assert "facts" in plan[0]["explain_value"]
    profile = json.loads(analyzed[0]["explain_value"])
    assert profile["query"]["total_rows_scanned"] > 0
    assert profile["operator"]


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


def assert_contexts(setup, query, expected):
    rows, plan, inspection = execute(
        f"{query};\nexplain {query};\nselect sqlctx_explain({literal(query)}) as report;", setup=setup
    )
    events = json.loads(inspection[0]["report"])["events"]
    assert {
        (e["metric"], e["form"], e["filter_context"]) for e in events if e["kind"] == "metric_filter_context"
    } == expected
    text = plan[0]["explain_value"]
    assert text.count("SQLCtx filter context") == int(bool(expected))
    for metric, form, context in expected:
        assert text.count(f"{metric} ({form}) = {context}") == 1
    return rows


def test_window_uses_filtered_population(setup):
    rows = assert_contexts(
        setup,
        "select aggregate(revenue) over () as total from yard_sales where region = 'west'",
        {("yard_sales.revenue", "aggregate", "caller")},
    )
    assert [int(row["total"]) for row in rows] == [40, 40]


def test_qualified_measures_keep_discovery_names(setup):
    setup += """
        create schema reports;
        create view reports.yard_sales as select region, avg(amount) as measure revenue from facts;
    """
    (metrics,) = execute("show metrics from reports.yard_sales;", setup=setup)
    qualified = metrics[0]["qualified_name"]
    assert "reports" in qualified
    rows = assert_contexts(
        setup,
        "select aggregate(r.revenue) as a, aggregate(m.revenue) as b "
        "from reports.yard_sales r join main.yard_sales m using (region)",
        {(qualified, "aggregate", "caller"), ("yard_sales.revenue", "aggregate", "caller")},
    )
    assert (rows[0]["a"], int(rows[0]["b"])) == (40, 120)


def test_metric_context_uses_each_select_scope(setup):
    assert_contexts(
        setup,
        "with report as (select aggregate(revenue) as revenue from yard_sales) "
        "select revenue from report union all select revenue from (select * from sales) r",
        {("yard_sales.revenue", "aggregate", "caller"), ("sales.revenue", "bare", "caller")},
    )
    assert_contexts(setup, "select * exclude(revenue) from sales", set())
    assert_contexts(
        setup,
        "select region from yard_sales group by region having aggregate(revenue) > 10",
        {("yard_sales.revenue", "aggregate", "caller")},
    )
    assert_contexts(
        setup,
        "select aggregate(revenue) as revenue from yard_sales order by revenue",
        {("yard_sales.revenue", "aggregate", "caller")},
    )
    (plan,) = execute("explain(select aggregate(revenue) from yard_sales);", setup=setup)
    assert "yard_sales.revenue (aggregate) = caller" in plan[0]["explain_value"]
