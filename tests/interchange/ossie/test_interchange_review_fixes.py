"""Regression tests for Python OSSIE interchange review fixes."""

from __future__ import annotations

import pytest

from sqlctx import Dimension, Metric, Model
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.interchange.ossie import (
    OssieLoweringResult,
    OssieParseOptions,
    lower_ossie_document,
    parse_ossie_document,
    validate_ossie_semantics,
)
from sqlctx.interchange.ossie.expression_validation import scalar_sql_expression_error
from sqlctx.interchange.ossie.latest_semantics import expression_variants
from sqlctx.interchange.ossie.portable import lower_ossie_sql
from sqlctx.interchange.ossie.runtime_extension import decode_runtime_extension, encode_runtime_extension


def test_expression_variants_inspects_nonportable_dialects():
    expr = {
        "sql": "amount",
        "nonportable_dialects": [{"dialect": "DUCKDB", "expression": "amount * 2"}],
    }
    variants = [(d, s) for d, s, *_ in expression_variants(expr)]
    assert ("OSSIE_SQL_2026", "amount") in variants
    assert ("DUCKDB", "amount * 2") in variants


def test_runtime_extension_accepts_ossie_sql_2026_clickhouse_and_spark():
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="public.orders",
            primary_key="id",
            dimensions=[Dimension(name="id", type="categorical", sql="id")],
            metrics=[Metric(name="rev", agg="sum", sql="amount")],
        )
    )
    for dialect, target in (("OSSIE_SQL_2026", "duckdb"), ("CLICKHOUSE", "clickhouse"), ("SPARK", "spark")):
        scope = {
            "name": "native",
            "datasets": [{"name": "runtime_required", "source": "SELECT NULL AS required WHERE 1 = 0"}],
        }
        scope["custom_extensions"] = [encode_runtime_extension(graph, scope, expression_dialect=dialect)]
        decoded = decode_runtime_extension(scope, target_dialect=target)
        assert decoded is not None
        assert "orders" in decoded.models


def test_expression_validation_rejects_nested_aggregate_inside_window():
    err = scalar_sql_expression_error(
        "SUM(SUM(amount)) OVER (PARTITION BY region)",
        sqlglot_dialect=None,
        row_level=True,
    )
    assert err is not None

    # Non-nested window aggregate remains allowed
    ok = scalar_sql_expression_error(
        "SUM(amount) OVER (PARTITION BY region)",
        sqlglot_dialect=None,
        row_level=True,
    )
    assert ok is None


def test_portable_ignore_respect_nulls_and_datediff_alignment():
    # FIRST_VALUE(x) IGNORE NULLS OVER (...) should still receive ANSI default value frame on Snowflake
    sql = lower_ossie_sql(
        "FIRST_VALUE(amount) IGNORE NULLS OVER (PARTITION BY region ORDER BY dt)",
        "snowflake",
    )
    assert "RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW" in sql.upper()

    # DAYOFWEEK / DAYOFYEAR rejected in portable DATEDIFF
    with pytest.raises(ValueError):
        lower_ossie_sql("DATEDIFF('dayofweek', start_dt, end_dt)", "postgres")
    with pytest.raises(ValueError):
        lower_ossie_sql("DATEDIFF('dayofyear', start_dt, end_dt)", "duckdb")

    # Postgres WEEK and MILLISECOND and Databricks WEEK lower cleanly
    pg_week = lower_ossie_sql("DATEDIFF('week', start_dt, end_dt)", "postgres")
    assert "7" in pg_week or "WEEK" in pg_week.upper()
    pg_ms = lower_ossie_sql("DATEDIFF('millisecond', start_dt, end_dt)", "postgres")
    assert "1000" in pg_ms
    dbx_week = lower_ossie_sql("DATEDIFF('week', start_dt, end_dt)", "databricks")
    assert "WEEK" in dbx_week.upper() or "7" in dbx_week


def test_lowering_enforces_single_dataset_filter_scope():
    doc_yaml = b"""
version: "0.3.0.dev0"
semantic_model:
  - name: sales
    datasets:
      - name: orders
        source: public.orders
        primary_key: [id]
        fields:
          - name: id
            expression:
              sql: id
          - name: customer_id
            expression:
              sql: customer_id
          - name: amount
            expression:
              sql: amount
      - name: customers
        source: public.customers
        primary_key: [id]
        fields:
          - name: id
            expression:
              sql: id
          - name: region
            expression:
              sql: region
    relationships:
      - name: order_customer
        from: orders
        to: customers
        from_columns: [customer_id]
        to_columns: [id]
    metrics:
      - name: cross_filtered_rev
        expression:
          sql: SUM(orders.amount) FILTER (WHERE customers.region = 'US')
"""
    parsed = parse_ossie_document(doc_yaml, source_identifier="cross_filter.yaml", options=OssieParseOptions())
    semantics = validate_ossie_semantics(parsed.document, profile=parsed.profile)
    lowering: OssieLoweringResult = lower_ossie_document(parsed, target_dialect="duckdb")
    # Either semantic validation or lowering must report an error for cross-dataset FILTER
    all_errors = [d for d in (*semantics.diagnostics, *lowering.diagnostics) if d.severity.value == "error"]
    assert all_errors
