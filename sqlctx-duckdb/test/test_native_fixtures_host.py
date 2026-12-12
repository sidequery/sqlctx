"""Replay the shared native manifest through the loaded DuckDB extension."""

import json
import os
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2] / "tests/native-fixtures"
FIXTURES = yaml.safe_load((ROOT / "manifest.yml").read_text())["fixtures"]


@pytest.fixture
def connection():
    extension = Path(os.environ["SQLCTX_DUCKDB_EXTENSION"]).resolve()
    with duckdb.connect(config={"allow_unsigned_extensions": "true", "threads": "2"}) as con:
        con.execute("load '" + str(extension).replace("'", "''") + "'")
        yield con


def load_models(connection, root):
    for path in sorted((root / "models").iterdir()):
        connection.execute("select * from sqlctx_load_file(?)", [str(path)]).fetchall()


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda fixture: fixture["name"])
def test_native_validation(connection, fixture):
    root = ROOT / fixture["name"]
    expected = json.loads((root / fixture["expected_validation"]).read_text())
    assert expected["valid"] is fixture["valid"]
    if fixture["valid"]:
        load_models(connection, root)
        assert json.loads(connection.execute("export semantic catalog").fetchone()[0])["models"]
    else:
        with pytest.raises((duckdb.InvalidInputException, duckdb.BinderException)) as error:
            load_models(connection, root)
        for token in fixture["error_contains"]:
            assert token in str(error.value)


def omit_null_options(value):
    if isinstance(value, dict):
        return {key: omit_null_options(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [omit_null_options(item) for item in value]
    return value


def semantic_input(connection, query):
    # The catalog snapshot stores composite key parts separately. SemanticInput
    # takes one scalar or list per key and expects absent options to be omitted.
    source = omit_null_options(json.loads(connection.execute("export semantic catalog").fetchone()[0]))
    for model in source["models"]:
        columns = model.pop("primary_key_columns", [])
        if len(columns) > 1:
            model["primary_key"] = columns
        for relationship in model.get("relationships", []):
            for key in ("foreign_key", "primary_key", "through_foreign_key", "related_foreign_key"):
                columns = relationship.pop(key + "_columns", [])
                if columns:
                    relationship[key] = columns
    if "table_calculations" in query:
        source["table_calculations"] = query["table_calculations"]
        query["table_calculations"] = [calc["name"] for calc in source["table_calculations"]]
    return [json.dumps(source), json.dumps(query)]


def cases(key):
    for fixture in FIXTURES:
        for case in fixture.get(key, []):
            yield pytest.param(fixture, case, id=f"{fixture['name']}/{case['name']}")


def normalize(value):
    if isinstance(value, datetime) and value.time() == time.min:
        value = value.date()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


@pytest.mark.parametrize(("fixture", "case"), cases("queries"))
def test_native_results(connection, fixture, case):
    root = ROOT / fixture["name"]
    connection.execute((root / fixture["seed"]).read_text())
    load_models(connection, root)
    query = yaml.safe_load((root / case["file"]).read_text())
    args = semantic_input(connection, query)
    compiled = connection.execute("select sqlctx_compile_semantic_input(?, ?)", args).fetchone()[0]
    # rust_sql_contains describes the direct Rust generator, whose legacy
    # fanout plan differs from the SemanticInput aggregate planner.
    for token in case["sql_contains"]:
        assert token.lower() in compiled.lower()
    if query.get("use_preaggregations"):
        # The raw data happens to agree with the materialized result. A fallback
        # to scanning raw orders must fail even if the SQL mentions the rollup.
        connection.execute("delete from orders")
    result = connection.execute("select * from sqlctx_query_semantic_input(?, ?)", args)
    # The fixture uses a qualified key for this local comparison metric.
    # The native structured projection exposes the short model-local name.
    columns = case["result_columns"]
    labels = ["revenue_mom" if name == "events.revenue_mom" else name for name in columns]
    assert [column[0] for column in result.description] == labels
    check_rows(result, root, case)


def check_rows(result, root, case):
    columns = case["result_columns"]
    assert len(result.description) == len(columns)
    expected = json.loads((root / case["expected_result"]).read_text())
    for row, wanted in zip(result.fetchall(), expected, strict=True):
        for name, value in zip(columns, row, strict=True):
            target = wanted[name]
            if isinstance(target, float):
                target = pytest.approx(target, rel=1e-10, abs=1e-8)
            assert normalize(value) == target, name


def catalog_cases():
    for fixture in FIXTURES:
        for case in fixture.get("queries", []):
            query = yaml.safe_load((ROOT / fixture["name"] / case["file"]).read_text())
            # Retention returns a table, and table calculations are selected
            # through the structured interface rather than a metric projection.
            if "table_calculations" in query or query["metrics"] == ["events.signup_retention"]:
                continue
            yield pytest.param(fixture, case, query, id=f"{fixture['name']}/{case['name']}")


@pytest.mark.parametrize(("fixture", "case", "query"), catalog_cases())
def test_native_catalog_results(connection, fixture, case, query):
    root = ROOT / fixture["name"]
    connection.execute((root / fixture["seed"]).read_text())
    load_models(connection, root)
    # SQL needs explicit projections for dimensions and companion metrics
    # included automatically in the structured result.
    dimensions = query.get("dimensions", [])
    metrics = query["metrics"]
    if case["name"] == "revenue_by_default_month":
        dimensions = ["orders.created_at__month"]
    if case["name"] == "multi_platform_users":
        dimensions = ["events.region"]
    if metrics[0] in {"events.cumulative_revenue", "events.revenue_mom"}:
        metrics = ["events.total_revenue", *metrics]
    source = "metrics" if fixture["name"] == "top_level_metric_contract" else metrics[0].split(".")[0]
    sql = f"semantic select {', '.join(dimensions + metrics)} from {source}"
    predicates = query.get("filters", []) + query.get("segments", [])
    if predicates:
        sql += " where " + " and ".join(f"({predicate})" for predicate in predicates)
    parameters = query.get("parameter_values", {})
    for name in parameters:
        sql = sql.replace("{{ " + name + " }}", "$" + name)
    if query.get("order_by"):
        sql += " order by " + ", ".join(query["order_by"])
    if "limit" in query:
        sql += f" limit {query['limit']}"
    check_rows(connection.execute(sql, parameters), root, case)


@pytest.mark.parametrize(("fixture", "case"), cases("rewrite_queries"))
def test_native_rewrite(connection, fixture, case):
    root = ROOT / fixture["name"]
    connection.execute((root / fixture["seed"]).read_text())
    load_models(connection, root)
    rewritten = connection.execute("select sqlctx_rewrite_sql(?)", [case["sql"]]).fetchone()[0]
    for token in case["sql_contains"]:
        assert token.lower() in rewritten.lower()
    # Both rewrite examples project the corresponding manifest answer in a
    # different column order. Check both public routes against that answer.
    expected = json.loads((root / fixture["queries"][0]["expected_result"]).read_text())
    for sql in (case["sql"], rewritten):
        result = connection.execute(sql)
        labels = [column[0] for column in result.description]
        assert [dict(zip(labels, row, strict=True)) for row in result.fetchall()] == expected
