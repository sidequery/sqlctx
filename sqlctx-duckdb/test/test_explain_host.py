# /// script
# dependencies = ["pytest"]
# ///
"""Check compiler explanations against real SQL compiled by the extension."""

import json

import pytest
from test_catalog_host import execute, literal
from test_semantic_views_host import SETUP as VIEW_SETUP

MEASURE_SETUP = """
create table raw_sales(region varchar, amount integer);
insert into raw_sales values ('west', 10), ('west', 30), ('east', 80);
create schema analytics;
create view analytics.sales as select region, avg(amount) as measure aov from raw_sales;
"""


def test_explain_matches_rewrite_and_reports_selected_join_population():
    sql = "select customers.country, orders.revenue from orders where customers.country = 'US'"
    rows = execute(f"select sqlctx_explain({literal(sql)}) as report, sqlctx_rewrite_sql({literal(sql)}) as sql")
    report = json.loads(rows[0][0]["report"])
    assert report["sql"] == rows[0][0]["sql"]
    assert any(event["kind"] == "grain" and event["dimensions"] == ["customers.country"] for event in report["events"])
    joins = [event for event in report["events"] if event["kind"] == "join"]
    assert [(event["from"], event["to"], event["join_type"]) for event in joins] == [
        ("orders", "customers", "INNER JOIN")
    ]
    assert "matching" in joins[0]["population_effect"]
    assert not any(event["kind"] == "fanout_guard" for event in report["events"])


def test_explain_fanout_guard_and_physical_passthrough():
    rows = execute("""
        metric customers.customer_count as count(*);
        select sqlctx_explain('select orders.status, customers.customer_count from customers') as report;
        select sqlctx_explain('select * from main.raw_orders') as report;
    """)
    reports = [json.loads(result[0]["report"]) for result in rows if "report" in result[0]]
    events = reports[0]["events"]
    guards = [event for event in events if event["kind"] == "fanout_guard"]
    assert any(
        event["model"] == "customers" and event["strategy"] == "distinct_entity_rows" and event["entity_keys"] == ["id"]
        for event in guards
    )
    assert reports[1]["events"] == []


def test_explain_invalid_query_errors_instead_of_guessing():
    execute("select sqlctx_explain('select orders.missing from orders')", error="missing")


def test_explain_view_expands_filtered_ratio_and_aliases_like_rewrite():
    sql = "select country, aov, paid from sales order by country"
    setup = VIEW_SETUP.replace("numerator: revenue", "numerator: paid")
    rows = execute(
        f"select sqlctx_explain({literal(sql)}) as report, sqlctx_rewrite_sql({literal(sql)}) as sql; {sql};",
        setup=setup,
    )
    report = json.loads(rows[0][0]["report"])
    assert report["sql"] == rows[0][0]["sql"]
    compiled = execute(report["sql"], setup=setup)[0]
    assert compiled == rows[1]
    assert [{**row, "paid": int(row["paid"])} for row in compiled] == [
        {"country": "CA", "aov": 80, "paid": 80},
        {"country": "US", "aov": 5, "paid": 10},
    ]
    assert report["events"]


@pytest.mark.parametrize(
    "sql",
    [
        "select aov from analytics.sales",
        "select s.region, aggregate(s.aov) as mean_amount from analytics.sales s group by s.region order by s.region",
        "select region, aov from analytics.sales order by region",
    ],
)
def test_public_helpers_use_native_measure_view_routing(sql):
    results = execute(
        f"{sql}; select sqlctx_explain({literal(sql)}) as report, sqlctx_rewrite_sql({literal(sql)}) as sql;",
        setup=MEASURE_SETUP,
    )
    actual, inspection = results
    report = json.loads(inspection[0]["report"])
    assert report["sql"] == inspection[0]["sql"]
    assert execute(report["sql"], setup=MEASURE_SETUP) == [actual]
    assert "avg(" in report["sql"].lower()


def test_public_helpers_respect_temporary_physical_shadow_and_explicit_schema():
    setup = (
        MEASURE_SETUP
        + """
        create view sales as select region, avg(amount) as measure aov from raw_sales;
        create temp table sales as select 7 as aov;
    """
    )
    results = execute(
        """
        select sqlctx_explain('select aov from sales') as report;
        select sqlctx_explain('select aov from main.sales') as report;
        """,
        setup=setup,
    )
    reports = [json.loads(rows[0]["report"]) for rows in results]
    assert reports[0]["events"] == []
    assert execute(reports[0]["sql"], setup=setup) == [[{"aov": 7}]]
    assert execute(reports[1]["sql"], setup=setup) == [[{"aov": 40}]]


def test_public_helpers_resolve_attached_measure_view_alias():
    setup = """
        attach ':memory:' as warehouse;
        create table warehouse.main.raw_sales(region varchar, amount integer);
        insert into warehouse.main.raw_sales values ('west', 10), ('west', 30), ('east', 80);
        create view warehouse.main.sales as
        select region, avg(amount) as measure aov from warehouse.main.raw_sales;
    """
    sql = "select s.region, aggregate(s.aov) as aov from warehouse.main.sales s group by s.region order by s.region"
    results = execute(
        f"{sql}; select sqlctx_explain({literal(sql)}) as report, sqlctx_rewrite_sql({literal(sql)}) as sql;",
        setup=setup,
    )
    actual, inspection = results
    report = json.loads(inspection[0]["report"])
    assert report["sql"] == inspection[0]["sql"]
    assert execute(report["sql"], setup=setup) == [actual]


def test_public_function_metadata_names_arguments_and_documents_behavior():
    parameters = {
        "sqlctx_load": ["yaml"],
        "sqlctx_load_file": ["path"],
        "sqlctx_models": [],
        "sqlctx_rewrite_sql": ["sql"],
        "sqlctx_explain": ["sql"],
        "sqlctx_compile_semantic_input": ["input_json", "query_json"],
        "sqlctx_rewrite_semantic_input": ["input_json", "sql", "context_json"],
        "sqlctx_query_semantic_input": ["input_json", "query_json"],
    }
    expected = ", ".join(
        f"({literal(name)}, [{', '.join(literal(parameter) for parameter in names)}]::varchar[])"
        for name, names in parameters.items()
    )
    # Hosts built without the JSON extension emit LIST columns using DuckDB's
    # SQL display syntax in -json mode. Compare the complete lists in SQL.
    rows = execute(
        f"select function_name, actual.parameters = expected.parameters as parameters_match, "
        f"description, len(examples) as example_count from duckdb_functions() actual "
        f"join (values {expected}) expected(name, parameters) on function_name = expected.name "
        f"order by function_name",
        setup="",
    )[0]
    assert {row["function_name"] for row in rows} == set(parameters)
    for row in rows:
        assert row["parameters_match"], row["function_name"]
        assert row["description"] and row["example_count"] > 0
