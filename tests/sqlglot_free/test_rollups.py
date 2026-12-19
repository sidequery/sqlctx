"""Exercise rollup planning, validation, materialization and refresh through the Rust engine."""

import pytest

from sqlctx import Dimension, Metric, Model, PreAggregation, Segment, SemanticLayer

pytest.importorskip("sqlctx_rs")


def test_native_explain_uses_compiler_selection_and_materialized_state():
    with SemanticLayer(engine="rust", fallback=False, use_preaggregations=True) as layer:
        layer.conn.execute("""
            CREATE TABLE orders AS
            SELECT * FROM (VALUES
                (1, TIMESTAMP '2026-01-01 03:00', 10, 'paid'),
                (2, TIMESTAMP '2026-01-02 04:00', NULL, 'paid'),
                (3, TIMESTAMP '2026-01-02 09:00', 20, 'pending')
            ) t(id, created, amount, status)
        """)
        rollup = PreAggregation(
            name="daily", measures=["avg_amount", "count_amount"], time_dimension="created", granularity="day"
        )
        model = Model(
            name="orders",
            table="orders",
            primary_key="id",
            dimensions=[
                Dimension(name="created", type="time", granularity="day"),
                Dimension(name="status", type="categorical"),
            ],
            metrics=[
                Metric(name="avg_amount", agg="avg", sql="{model}.amount"),
                Metric(name="count_amount", agg="count", sql="amount"),
            ],
            segments=[Segment(name="paid", sql="{model}.status = 'paid'")],
            pre_aggregations=[rollup],
        )
        rollup.refresh(layer.adapter, rollup.generate_materialization_sql(model), rollup.get_table_name("orders"))
        metrics = ["orders.avg_amount"]
        filters = ["orders.created >= '2026-01-01'"]
        plan = layer.explain(metrics=metrics, filters=filters)
        assert plan.sql == layer.compile(metrics=metrics, filters=filters)
        assert plan.used_preaggregation and plan.selected_preagg == "daily"
        assert plan.candidates[0].selected and all(check.passed for check in plan.candidates[0].checks)
        assert layer.conn.execute(plan.sql).fetchall() == [(15,)]
        assert layer.query(metrics=metrics, filters=filters, use_preaggregations=False).fetchall() == [(15,)]

        for options in ({"segments": ["orders.paid"]}, {"filters": ["orders.created >= '2026-01-01 12:00:00'"]}):
            plan = layer.explain(metrics=metrics, **options)
            assert not plan.used_preaggregation
            assert not plan.candidates[0].selected
            assert any(check.name == "filters" and not check.passed for check in plan.candidates[0].checks)
            assert layer.conn.execute(plan.sql).fetchall() == ([(10,)] if "segments" in options else [(20,)])


def test_native_quoted_refresh_merges_only_after_exclusive_boundary():
    with SemanticLayer(engine="rust", fallback=False) as layer:
        rollup = PreAggregation(name="daily")
        target = """main."roll'up.with""quotes" """
        rollup.refresh(layer.adapter, "SELECT DATE '2026-01-01' AS dt, 10 AS amount", target)
        source = """
            SELECT * FROM (VALUES (DATE '2026-01-01', 99), (DATE '2026-01-02', 20))
                t(dt, amount) WHERE amount > 0 AND dt > {WATERMARK}
        """
        for _ in range(2):
            rollup.refresh(
                layer.adapter, source, target, mode="merge", watermark_column="dt", from_watermark="2026-01-01"
            )
        assert layer.conn.execute(f"SELECT amount FROM {target} ORDER BY dt").fetchall() == [(10,), (20,)]
        with pytest.raises(ValueError, match="table name"):
            rollup.refresh(layer.adapter, "SELECT 1", f"{target} WHERE true")


def test_original_sql_distinguishes_source_from_literal_and_comment():
    with SemanticLayer(engine="rust", fallback=False) as layer:
        layer.conn.execute("CREATE TABLE entries AS SELECT * FROM (VALUES (1, true), (2, false)) t(id, active)")
        model = Model(name="entries", table="entries", primary_key="id", invariant_filters=["{model}.active"])
        rollup = PreAggregation(
            name="base", type="original_sql", sql="SELECT {model}.id, '{model}' AS label FROM {model}"
        )
        assert layer.conn.execute(rollup.generate_materialization_sql(model)).fetchall() == [(1, "{model}")]
        rollup.sql = "SELECT id, '{model}' AS label FROM entries -- {model}"
        with pytest.raises(ValueError, match="source placeholder"):
            rollup.generate_materialization_sql(model)


@pytest.mark.parametrize(
    ("dialect", "sql", "error"),
    [
        ("bigquery", "SELECT 'cross join' AS label, SUM(amount) FROM orders", None),
        ("snowflake", "SELECT 'over (', ' (select 1)' FROM orders", None),
        ("snowflake", "SELECT sum(amount) OVER (ORDER BY id) FROM orders", "Window functions"),
        ("snowflake", "SELECT row_number() OVER w FROM orders WINDOW w AS (ORDER BY id)", "Window functions"),
        ("snowflake", "SELECT (SELECT max(amount) FROM orders) AS amount", "Scalar subqueries"),
        ("bigquery", "SELECT sum(amount) FROM orders CROSS JOIN regions", "CROSS joins"),
    ],
)
def test_native_materialized_view_validation(dialect, sql, error):
    with SemanticLayer(engine="rust", fallback=False):
        valid, reason = PreAggregation(name="daily")._validate_sql_for_engine(sql, dialect)
        assert valid == (error is None)
        if error:
            assert error in reason
