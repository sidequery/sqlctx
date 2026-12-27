"""Regression tests for Python OSSIE interchange review fixes."""

from __future__ import annotations

import duckdb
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
name: sales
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
    assert lowering.schema_validation.valid, lowering.diagnostics
    errors = [d.code for d in semantics.diagnostics if d.severity.value == "error"]
    assert errors == ["ossie.semantic.metric.filter_scope_invalid"]
    assert not lowering.valid

    # A legal predicate must bind and execute. Exercise the binder separately
    # since strict lowering short-circuits when semantic validation has failed.
    local = doc_yaml.replace(b"customers.region = 'US'", b"orders.amount > 0")
    valid = lower_ossie_document(parse_ossie_document(local, options=OssieParseOptions()), target_dialect="duckdb")
    assert valid.valid, valid.diagnostics
    graph = valid.catalog["sales"].graph
    assert "cross_filtered_rev" in graph.metrics
    expression = graph.metrics["cross_filtered_rev"].sql
    with duckdb.connect() as db:
        assert db.execute(f"select {expression} from (values (-5), (3)) orders(amount)").fetchone() == (3,)

    from sqlctx.interchange.ossie.lowering import _bind_metric_expression

    kwargs = dict(
        models={name.upper(): model for name, model in graph.models.items()},
        metric_expressions={},
        target_dialect="duckdb",
        expression_dialect="OSSIE_SQL_2026",
        active_metrics=(),
        dataset_metrics={},
    )
    with pytest.raises(ValueError, match="must refer to the same dataset"):
        _bind_metric_expression("SUM(orders.amount) FILTER (WHERE customers.region = 'US')", **kwargs)
    assert _bind_metric_expression("SUM(orders.amount) FILTER (WHERE orders.amount > 0)", **kwargs)


def test_runtime_portable_extension_lowers_warehouse_expressions():
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            dimensions=[
                Dimension(name="weeks", type="numeric", sql="DATEDIFF('week', {model}.placed, {model}.shipped)")
            ],
            metrics=[Metric(name="days", agg="sum", sql="DATEDIFF('day', placed, shipped)")],
            invariant_filters=["DATEDIFF('day', placed, shipped) > 0"],
        )
    )
    scope = {
        "version": "0.3.0.dev0",
        "name": "native",
        "datasets": [{"name": "runtime_required", "source": "SELECT NULL AS required WHERE 1 = 0"}],
    }
    scope["nonportable_extensions"] = [encode_runtime_extension(graph, scope, expression_dialect="OSSIE_SQL_2026")]
    restored = decode_runtime_extension(scope, target_dialect="postgresql")
    orders = restored.models["orders"]
    weeks = orders.get_dimension("weeks").sql.replace("{model}", "orders")
    days = orders.get_metric("days").to_sql()
    (predicate,) = orders.invariant_filters
    assert "DATEDIFF" not in (weeks + days + predicate).upper()
    assert "orders.placed" in weeks
    with duckdb.connect() as db:
        db.execute("create table orders as select date '2026-01-04' placed, date '2026-01-05' shipped")
        assert db.execute(f"select {weeks}, {days} from orders where {predicate} group by 1").fetchone() == (1, 1)
    with pytest.raises(ValueError, match="Unsupported OSSIE_SQL_2026 target"):
        decode_runtime_extension(scope, target_dialect="spark")
