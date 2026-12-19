"""Regression coverage for the 0.3 draft's SQL, synthesis and serialization boundaries."""

import json

import duckdb
import pytest
import sqlglot
from sqlglot import exp

from sqlctx import Model
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.interchange.ossie import (
    DRAFT_OSSIE_SCHEMA_COMMIT,
    OSSIE_CORE_0_3_0_DEV0,
    OssieLogicalDocument,
    OssieParseOptions,
    OssieSerializationError,
    lower_ossie_document,
    parse_ossie_document,
    serialize_ossie_document,
    synthesize_ossie_document,
)
from sqlctx.interchange.ossie.portable import lower_ossie_sql
from sqlctx.interchange.ossie.runtime_extension import decode_runtime_extension
from sqlctx.sql.ossie_wide import compile_ossie_wide_query


def _member(name, sql):
    return {"name": name, "expression": {"sql": sql}}


def _document():
    return {
        "name": "sales",
        "version": "0.3.0.dev0",
        "datasets": [
            {
                "name": "orders",
                "source": "order_rows",
                "fields": [
                    _member("placed", "placed"),
                    _member("shipped", "shipped"),
                    _member("weekday", "2 * EXTRACT(DAYOFWEEK FROM placed)"),
                    _member("weeks", "DATEDIFF(week, placed, shipped)"),
                ],
                "metrics": [
                    _member("longest", "MAX(DATEDIFF(week, placed, shipped))"),
                    _member("raw", "SUM(source.total)"),
                ],
            },
        ],
        "metrics": [
            _member("combined", "AGG(orders.longest) + AGG(orders.raw)"),
            _member("days", "MAX(DATEDIFF(day, orders.placed, orders.shipped))"),
        ],
    }


def _lower(data, target="duckdb"):
    parsed = parse_ossie_document(json.dumps(data).encode(), options=OssieParseOptions(target_dialect=target))
    lowered = lower_ossie_document(parsed)
    assert lowered.valid, lowered.diagnostics
    return lowered.catalog["sales"].graph


def _export(graph):
    result = synthesize_ossie_document(
        graph, expression_dialect="OSSIE_SQL_2026", scope_name="sales", schema_version="0.3.0.dev0", portable_only=True
    )
    assert result.valid, result.diagnostics
    return result.document.to_parsed_data()


def _query(data):
    graph = _lower(data)
    request = {
        "dimensions": ["orders.weekday", "orders.weeks"],
        "metrics": ["orders.longest", "orders.raw", "combined", "days"],
    }
    with duckdb.connect() as db:
        db.execute("create table order_rows as select date '2026-01-04' placed, date '2026-01-05' shipped, 8 total")
        return db.execute(compile_ossie_wide_query(graph, request)).fetchall()


@pytest.mark.parametrize("target", ["bigquery", "databricks", "postgres", "duckdb", "snowflake", "clickhouse"])
def test_portable_date_operations_and_measures_survive_warehouse_projection(target):
    graph = _lower(_document(), target)
    output = _export(graph)
    assert "AGG(orders.raw)" in output["metrics"][0]["expression"]["sql"]
    assert len(output["datasets"][0]["fields"]) == 4
    assert _query(output) == [(14, 1, 1, 8, 9, 1)]


def test_restored_sql_does_not_override_edited_fields_or_change_inlined_measures():
    graph = _lower(_document())
    graph.models["orders"].get_dimension("weekday").sql = "42"
    graph.metrics["orders.longest"].sql = "MAX(orders.weeks) + 10"
    output = _export(graph)
    # Binding expanded the original measure in 'combined' before the edit.
    assert _query(output) == [(42, 1, 11, 8, 9, 1)]


def test_edited_source_binding_is_not_replaced_by_the_original_column():
    graph = _lower(_document())
    graph.models["orders"].get_dimension("__ossie_source").sql = "total * 2"
    assert _query(_export(graph)) == [(14, 1, 1, 16, 17, 1)]


def test_edited_bigquery_week_difference_preserves_monday_boundaries():
    graph = _lower(_document(), "bigquery")
    graph.models["orders"].get_dimension("weeks").sql += " + 1"
    assert _query(_export(graph)) == [(14, 2, 1, 8, 9, 1)]


@pytest.mark.parametrize("label", ['"placed"', '"date placed"'])
def test_quoted_logical_references_follow_runtime_aliases(label):
    data = _document()
    orders = data["datasets"][0]
    orders["fields"][0]["name"] = label
    orders["metrics"][0]["expression"]["sql"] = f"MAX(DATEDIFF(week, {label}, shipped))"
    data["metrics"][1]["expression"]["sql"] = f"MAX(DATEDIFF(day, orders.{label}, orders.shipped))"
    assert _query(_export(_lower(data))) == [(14, 1, 1, 8, 9, 1)]


@pytest.mark.parametrize("target", ["bigquery", "databricks"])
def test_quoted_physical_references_restore_portable_identifiers(target):
    data = _document()
    data["datasets"][0]["metrics"][1]["expression"]["sql"] = 'SUM(source."raw total")'
    dataset = _export(_lower(data, target))["datasets"][0]
    assert dataset["metrics"][1]["expression"]["sql"] == 'SUM(source."raw total")'
    assert len(dataset["fields"]) == 4


@pytest.mark.parametrize("target", ["bigquery", "databricks"])
@pytest.mark.parametrize("part", ["DATE_PART('DAYOFWEEK', d)", "EXTRACT(DAYOFWEEK FROM d)", "DAYOFWEEK(d)"])
def test_iso_weekday_inside_arithmetic_is_a_single_operand(target, part):
    sql = lower_ossie_sql(f"2 * {part}", target, draft=True)
    tree = sqlglot.parse_one(sql, read=target)
    assert isinstance(tree, exp.Mul)
    assert "EXTRACT('DAYOFWEEK'" not in sql


@pytest.mark.parametrize("target", ["postgres", "databricks"])
def test_week_difference_as_denominator(target):
    sql = lower_ossie_sql("2 / DATEDIFF(week, DATE '2026-01-04', DATE '2026-01-05')", target, draft=True)
    tree = sqlglot.parse_one(sql, read=target)
    assert isinstance(tree, exp.Div) and isinstance(tree.expression, exp.Paren)
    if target == "postgres":
        # DuckDB can execute this PostgreSQL arithmetic directly.
        with duckdb.connect() as db:
            assert db.execute(f"select {sql}").fetchone() == (2,)


@pytest.mark.parametrize("profile", [None, OSSIE_CORE_0_3_0_DEV0])
def test_serialization_refuses_same_prefix_wrong_revision(profile):
    document = OssieLogicalDocument(
        canonical_data=_document(), serialization="json", schema_revision=DRAFT_OSSIE_SCHEMA_COMMIT[:7] + "0" * 33
    )
    with pytest.raises(OssieSerializationError, match="revision"):
        serialize_ossie_document(document, "json", profile=profile)


def test_runtime_extension_decodes_immutable_draft_and_postgres_alias():
    graph = SemanticGraph()
    graph.add_model(Model(name="orders", table="orders", invariant_filters=["total > 0"]))
    result = synthesize_ossie_document(
        graph, expression_dialect="POSTGRES", scope_name="sales", schema_version="0.3.0.dev0"
    )
    assert result.valid, result.diagnostics
    restored = decode_runtime_extension(result.document.canonical_data, target_dialect="postgresql")
    assert restored.models["orders"].invariant_filters == ["total > 0"]
    with pytest.raises(ValueError, match="target dialect"):
        decode_runtime_extension(result.document.canonical_data, target_dialect="duckdb")


def test_runtime_extension_rejects_non_json_state_with_structured_error():
    graph = SemanticGraph()
    graph.add_model(Model(name="orders", table="orders"))
    graph.metadata["non_json"] = float("nan")
    result = synthesize_ossie_document(
        graph, expression_dialect="DUCKDB", scope_name="sales", schema_version="0.3.0.dev0"
    )
    assert not result.valid
    assert any(diagnostic.code == "ossie.synthesis.runtime_extension_invalid" for diagnostic in result.diagnostics)
