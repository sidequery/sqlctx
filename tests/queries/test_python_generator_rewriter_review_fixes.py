"""Run shared SQL regressions on the selected engine and check Python helper contracts."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
import sqlglot

from sqlctx import Dimension, Metric, Model, Relationship, SecurityError, SecurityPolicy, SemanticLayer
from sqlctx.core.relative_date import RelativeDateRange
from sqlctx.core.segment import Segment
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.core.table_calculation import TableCalculation
from sqlctx.core.time_intelligence import TimeComparison, TrailingPeriod, generate_time_comparison_sql
from sqlctx.sql.aggregation_detection import expression_has_aggregate
from sqlctx.sql.cte_references import rename_ctes_in_fragment, rewrite_subqueries
from sqlctx.sql.frozen_time import freeze_current_time
from sqlctx.sql.lookml_expression import (
    fold_lookml_aggregate_filters,
    generator_column_nulling_suffices,
    lookml_expression_has_subquery,
    strip_aggregate_all,
)
from sqlctx.sql.rendering import render_sql
from sqlctx.sql.table_calc_processor import TableCalculationProcessor
from sqlctx.validation import QueryValidationError
from tests.engine_helpers import _use_rust, compile_graph, query_rewriter


def _orders_customers_layer() -> SemanticLayer:
    layer = SemanticLayer(fallback=not _use_rust())
    layer.add_model(
        Model(
            name="customers",
            table="customers",
            primary_key="id",
            dimensions=[
                Dimension(name="id", type="categorical", sql="id"),
                Dimension(name="tier", type="categorical", sql="tier"),
                Dimension(name="name", type="categorical", sql="name"),
            ],
            metrics=[Metric(name="customer_count", agg="count", sql="*")],
        )
    )
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            dimensions=[
                Dimension(name="id", type="categorical", sql="id"),
                Dimension(name="customer_id", type="categorical", sql="customer_id"),
                Dimension(name="status", type="categorical", sql="status"),
                Dimension(name="region", type="categorical", sql="region"),
                Dimension(name="order_date", type="time", granularity="day", sql="order_date"),
            ],
            metrics=[
                Metric(name="revenue", agg="sum", sql="amount"),
                Metric(name="order_count", agg="count", sql="*"),
                Metric(
                    name="filtered_or_rev",
                    agg="sum",
                    sql="amount",
                    filters=["status = 'paid' OR status = 'shipped'", "region = 'US'"],
                ),
            ],
            relationships=[
                Relationship(name="customers", type="many_to_one", foreign_key="customer_id"),
            ],
        )
    )
    layer.adapter.execute(
        """
        CREATE TABLE orders (id INT, customer_id INT, status VARCHAR, region VARCHAR, order_date TIMESTAMP, amount DOUBLE);
        INSERT INTO orders VALUES
            (1, 1, 'paid', 'US', TIMESTAMP '2024-01-10 12:00:00', 50.0),
            (2, 1, 'paid', 'EU', TIMESTAMP '2024-01-10 12:00:00', 100.0),
            (3, 2, 'shipped', 'US', TIMESTAMP '2024-01-11 12:00:00', 70.0),
            (4, 999, 'paid', 'US', TIMESTAMP '2024-01-12 12:00:00', 200.0);
        CREATE TABLE customers (id INT, tier VARCHAR, name VARCHAR);
        INSERT INTO customers VALUES
            (1, 'vip', 'Alice'),
            (2, NULL, 'Bob');
        """
    )
    return layer


# ---------------------------------------------------------------------------
# 1. SQLGenerator security & correctness fixes
# ---------------------------------------------------------------------------


def test_limit_offset_validation_rejects_injection_and_bools():
    layer = _orders_customers_layer()
    for bad in ("1 UNION SELECT 1 --", True, False, -1, 1.5):
        with pytest.raises(QueryValidationError):
            layer.compile(metrics=["orders.revenue"], limit=bad)
        with pytest.raises(QueryValidationError):
            layer.compile(metrics=["orders.revenue"], offset=bad)


def test_tsql_pagination_uses_offset_fetch():
    layer = _orders_customers_layer()
    sql = layer.compile(metrics=["orders.revenue"], dimensions=["orders.region"], limit=5, offset=2, dialect="tsql")
    assert sqlglot.parse_one(sql, read="tsql").args.get("order") is not None
    assert "OFFSET 2 ROWS" in sql
    assert "FETCH " in sql and "5 ROWS ONLY" in sql
    assert "\nLIMIT " not in sql


def test_measure_level_filters_parenthesize_or_precedence():
    layer = _orders_customers_layer()
    rows = layer.query(metrics=["orders.filtered_or_rev"]).fetchall()
    # Paid/shipped AND US = id 1 (50) + id 3 (70) + id 4 (200) = 320; id 2 (EU, 100) must be excluded.
    assert rows == [(320.0,)]


def test_left_join_not_promoted_for_is_null_coalesce_distinct_or_cross_or():
    layer = _orders_customers_layer()
    # Unmatched order id=4 (200) + matched customer id=2 with tier=NULL (70) -> 270
    rows_is_null = layer.query(
        metrics=["orders.revenue"],
        filters=["customers.tier IS NULL"],
    ).fetchall()
    assert rows_is_null == [(270.0,)]

    rows_coalesce = layer.query(
        metrics=["orders.revenue"],
        filters=["COALESCE(customers.tier, 'none') = 'none'"],
    ).fetchall()
    assert rows_coalesce == [(270.0,)]

    rows_distinct = layer.query(
        metrics=["orders.revenue"],
        filters=["customers.tier IS DISTINCT FROM 'vip'"],
    ).fetchall()
    assert rows_distinct == [(270.0,)]

    # Cross-model OR: order status='paid' (50+100+200=350) OR customer tier='vip' (50+100) -> 350
    rows_or = layer.query(
        metrics=["orders.revenue"],
        filters=["orders.status = 'paid' OR customers.tier = 'vip'"],
    ).fetchall()
    assert rows_or == [(350.0,)]


def test_null_filter_preserves_unmatched_rows_in_each_measure_branch():
    layer = _orders_customers_layer()
    # Customer 2 matches order 3 with a NULL tier. Order 4 has no customer,
    # so it contributes revenue but cannot contribute a customer count.
    rows = layer.query(
        metrics=["orders.revenue", "customers.customer_count"],
        dimensions=["orders.status"],
        filters=["customers.tier IS NULL"],
        order_by=["orders.status"],
    ).fetchall()
    assert rows == [("paid", 200.0, 0), ("shipped", 70.0, 1)]


def test_exists_rls_subquery_does_not_corrupt_inner_columns():
    layer = SemanticLayer(fallback=not _use_rust())
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            dimensions=[
                Dimension(name="id", type="categorical", sql="id"),
                Dimension(name="active", type="categorical", sql="TRUE"),
            ],
            metrics=[Metric(name="revenue", agg="sum", sql="amount")],
            security=SecurityPolicy(
                row_filters=[
                    "EXISTS (SELECT 1 FROM allowed_orders ao WHERE ao.order_id = orders.id AND ao.active = TRUE)"
                ]
            ),
        )
    )
    layer.adapter.execute(
        """
        CREATE TABLE orders (id INT, amount DOUBLE);
        INSERT INTO orders VALUES (1, 100.0), (2, 200.0);
        CREATE TABLE allowed_orders (order_id INT, active BOOLEAN);
        INSERT INTO allowed_orders VALUES (1, TRUE), (2, FALSE);
        """
    )
    rows = layer.query(metrics=["orders.revenue"], user_attributes={}).fetchall()
    assert rows == [(100.0,)]


def test_unqualified_model_scoped_cohort_metric_enforces_security():
    layer = SemanticLayer(fallback=not _use_rust())
    layer.add_model(
        Model(
            name="events",
            table="events",
            primary_key="id",
            dimensions=[
                Dimension(name="id", type="categorical", sql="id"),
                Dimension(name="user_id", type="categorical", sql="user_id"),
                Dimension(name="event_date", type="time", granularity="day", sql="event_date"),
            ],
            metrics=[
                Metric(
                    name="power_users",
                    type="cohort",
                    entity="user_id",
                    inner_metrics=[{"name": "event_cnt", "sql": "COUNT(*)"}],
                    having="event_cnt >= 1",
                    agg="count_distinct",
                )
            ],
            security=SecurityPolicy(access="false"),
        )
    )
    with pytest.raises(SecurityError):
        compile_graph(layer.graph, metrics=["power_users"], user_attributes=None)


def test_preagg_disabled_when_security_row_filters_active_and_where_parenthesized():
    from sqlctx.core.pre_aggregation import PreAggregation

    layer = SemanticLayer(fallback=not _use_rust())
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            dimensions=[
                Dimension(name="tenant_id", type="categorical", sql="tenant_id"),
                Dimension(name="status", type="categorical", sql="status"),
            ],
            metrics=[Metric(name="revenue", agg="sum", sql="amount")],
            pre_aggregations=[
                PreAggregation(name="orders_rollup", measures=["revenue"], dimensions=["tenant_id", "status"])
            ],
            security=SecurityPolicy(row_filters=["tenant_id = '{{ user.tenant }}'"]),
        )
    )
    sql = layer.compile(
        metrics=["orders.revenue"],
        filters=["TRUE OR orders.status = 'paid'"],
        use_preaggregations=True,
        user_attributes={"tenant": "acme"},
    )
    assert "orders_rollup" not in sql
    assert "(TRUE OR status = 'paid')" in sql


def test_semi_additive_default_month_granularity_and_with_totals():
    layer = SemanticLayer(fallback=not _use_rust())
    layer.add_model(
        Model(
            name="balances",
            table="balances",
            primary_key="id",
            dimensions=[
                Dimension(name="id", type="categorical", sql="id"),
                Dimension(name="snapshot_date", type="time", granularity="month", sql="snapshot_date"),
            ],
            metrics=[
                Metric(
                    name="balance",
                    agg="sum",
                    sql="amount",
                    non_additive_dimension="snapshot_date",
                    non_additive_window="max",
                )
            ],
        )
    )
    layer.adapter.execute(
        """
        CREATE TABLE balances (id INT, snapshot_date DATE, amount DOUBLE);
        INSERT INTO balances VALUES
            (1, DATE '2024-01-15', 100.0),
            (2, DATE '2024-01-31', 200.0),
            (3, DATE '2024-02-28', 300.0);
        """
    )
    # Grouped by month-granularity snapshot_date: Jan=200 (not 300), Feb=300
    rows = layer.query(
        metrics=["balances.balance"],
        dimensions=["balances.snapshot_date"],
        order_by=["balances.snapshot_date"],
    ).fetchall()
    assert [r[1] for r in rows] == [200.0, 300.0]

    # with_totals=True grand total must pick latest snapshot (300.0), not sum months (500.0)
    total_rows = layer.query(
        metrics=["balances.balance"],
        dimensions=["balances.snapshot_date"],
        with_totals=True,
    ).fetchall()
    totals = [r for r in total_rows if r[2] == 1]
    assert len(totals) == 1
    assert totals[0][1] == 300.0

    layer.graph.add_table_calculation(TableCalculation(name="position", type="rank", field="balance"))
    ranked = layer.query(
        metrics=["balances.balance"],
        dimensions=["balances.snapshot_date"],
        with_totals=True,
        order_by=["balances.snapshot_date ASC NULLS LAST"],
        table_calculations=["position"],
    ).fetchall()
    assert ranked == [
        (date(2024, 1, 1), 200, 0, 3),
        (date(2024, 2, 1), 300, 0, 1),
        (None, 300, 1, 1),
    ]


def _snapshot_layer(groupings) -> SemanticLayer:
    layer = SemanticLayer(fallback=not _use_rust())
    layer.add_model(
        Model(
            name="history",
            table="history",
            primary_key="id",
            dimensions=[
                Dimension(name="snapshot", type="categorical"),
                Dimension(name="account", type="categorical"),
            ],
            metrics=[
                Metric(
                    name="balance",
                    agg="sum",
                    sql="amount",
                    non_additive_dimension="snapshot",
                    non_additive_window_groupings=groupings,
                )
            ],
        )
    )
    return layer


@pytest.mark.parametrize("groupings", [None, ["account"]])
def test_raw_snapshot_detail_survives_totals(groupings):
    layer = _snapshot_layer(groupings)
    layer.adapter.execute(
        "create table history(id int, account int, snapshot date, amount int); "
        "insert into history values (1, 1, '2024-01-01', 10), (2, 1, '2024-01-02', 20), (3, 2, '2024-01-01', 5)"
    )
    rows = layer.query(
        metrics=["history.balance"],
        dimensions=["history.snapshot"],
        with_totals=True,
        order_by=["history.snapshot ASC NULLS LAST"],
    ).fetchall()
    assert rows == [(date(2024, 1, 1), 15, 0), (date(2024, 1, 2), 20, 0), (None, 25 if groupings else 20, 1)]


@pytest.mark.parametrize("groupings", [None, ["account"]])
def test_snapshot_tsql_pagination(groupings):
    layer = _snapshot_layer(groupings)
    query = dict(metrics=["history.balance"], dimensions=["history.account"], dialect="tsql")
    zero = layer.compile(**query, limit=0, offset=3)
    parsed = sqlglot.parse_one(zero, read="tsql")
    assert parsed.args["limit"].expression.this == "0"
    assert parsed.args.get("offset") is None
    assert "TOP" in zero and "FETCH" not in zero
    positive = layer.compile(**query, limit=2, offset=3)
    assert sqlglot.parse_one(positive, read="tsql").args.get("order") is not None
    assert "OFFSET 3 ROWS FETCH NEXT 2 ROWS ONLY" in " ".join(positive.split())


def test_nullable_join_filter_time_fields_do_not_change_grouping_or_precision():
    layer = _orders_customers_layer()
    customers = layer.graph.get_model("customers")
    customers.dimensions.append(Dimension(name="signed_up", type="time", granularity="day", sql="created"))
    layer.adapter.execute("alter table customers add column created timestamp")
    layer.adapter.execute("update customers set created = timestamp '2024-01-10 15:00:00' where id = 1")
    assert layer.query(metrics=["orders.revenue"], filters=["customers.signed_up__month is null"]).fetchall() == [
        (270,)
    ]
    cutoff = "coalesce(customers.signed_up, timestamp '2000-01-01') >= timestamp '2024-01-10 12:00:00'"
    assert layer.query(metrics=["orders.revenue"], filters=[cutoff]).fetchall() == [(150,)]
    assert layer.query(metrics=["orders.revenue"], dimensions=["customers.signed_up"], filters=[cutoff]).fetchall() == [
        (date(2024, 1, 10), 150)
    ]


def test_raw_timestamp_axis_localizes_before_mtd_partition():
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="sales",
            table="sales",
            primary_key="id",
            dimensions=[Dimension(name="ts", type="time")],
            metrics=[
                Metric(name="revenue", agg="sum", sql="amount"),
                Metric(name="mtd", type="cumulative", sql="sales.revenue", grain_to_date="month"),
            ],
        )
    )
    layer = SemanticLayer(fallback=not _use_rust())
    layer.adapter.execute(
        "create table sales(id int, ts timestamp, amount int); "
        "insert into sales values (1,'2024-01-31 23:00:00',100), (2,'2024-02-01 02:00:00',50), (3,'2024-02-01 08:00:00',25)"
    )
    for field in ["sales.ts", "sales.ts__hour"]:
        sql = compile_graph(
            graph, timezone="America/New_York", metrics=["sales.mtd"], dimensions=[field], order_by=[field]
        )
        assert [row[2] for row in layer.adapter.execute(sql).fetchall()] == [100, 150, 25]


def test_cumulative_grain_to_date_no_double_timezone_localization():
    layer = SemanticLayer(fallback=not _use_rust())
    layer.add_model(
        Model(
            name="sales",
            table="sales",
            primary_key="id",
            dimensions=[
                Dimension(name="id", type="categorical", sql="id"),
                Dimension(name="ts", type="time", granularity="day", sql="ts"),
            ],
            metrics=[
                Metric(name="revenue", agg="sum", sql="amount"),
                Metric(name="mtd_revenue", type="cumulative", sql="sales.revenue", grain_to_date="month"),
            ],
        )
    )
    layer.adapter.execute(
        """
        CREATE TABLE sales (id INT, ts TIMESTAMP, amount DOUBLE);
        INSERT INTO sales VALUES
            (1, TIMESTAMP '2024-01-31 15:00:00', 100.0),
            (2, TIMESTAMP '2024-02-01 15:00:00', 50.0),
            (3, TIMESTAMP '2024-02-02 15:00:00', 25.0);
        """
    )
    rows = layer.query(
        metrics=["sales.mtd_revenue"],
        dimensions=["sales.ts"],
        order_by=["sales.ts"],
        timezone="America/New_York",
    ).fetchall()
    # Columns are (ts, revenue, mtd_revenue): Jan 31 -> 100, Feb 1 resets MTD -> 50 (not 150), Feb 2 -> 75
    assert [r[2] for r in rows] == [100.0, 50.0, 75.0]


def test_relative_date_ast_preserves_compound_or_and_non_time_columns():
    layer = SemanticLayer(fallback=not _use_rust())
    layer.add_model(
        Model(
            name="campaigns",
            table="campaigns",
            primary_key="id",
            dimensions=[
                Dimension(name="id", type="categorical", sql="id"),
                Dimension(name="name", type="categorical", sql="name"),
                Dimension(name="created_at", type="time", granularity="day", sql="created_at"),
            ],
            metrics=[Metric(name="cnt", agg="count", sql="*")],
        )
    )
    # Non-time dimension literal must NOT be rewritten
    sql_non_time = layer.compile(metrics=["campaigns.cnt"], filters=["campaigns.name = 'this month'"])
    assert "'this month'" in sql_non_time
    # Compound OR must keep both arms intact
    sql_or = layer.compile(
        metrics=["campaigns.cnt"],
        filters=["campaigns.id = 1 OR campaigns.created_at = 'today'"],
    )
    assert "id = 1 OR" in sql_or
    assert RelativeDateRange.to_range("next 3 months", "d") is not None
    assert "INTERVAL 3 MONTH" in RelativeDateRange.to_range("next 3 months", "d", dialect="bigquery")


def test_postgres_safe_divide_and_prior_period_quarter():
    layer = _orders_customers_layer()
    layer.add_metric(
        Metric(name="rev_per_order", type="ratio", numerator="orders.revenue", denominator="orders.order_count")
    )
    sql_pg = layer.compile(metrics=["rev_per_order"], dialect="postgres")
    assert "DOUBLE PRECISION" in sql_pg
    sql_tsql = layer.compile(metrics=["rev_per_order"], dialect="tsql")
    assert "AS FLOAT" in sql_tsql

    tc = TimeComparison(type="prior_period", metric="revenue", offset=2)
    assert tc.offset_interval == (2, "day")
    lag_sql = generate_time_comparison_sql(tc, "SUM(amount)", "d")
    assert "LAG(SUM(amount), 2)" in lag_sql
    assert TrailingPeriod(amount=2, unit="quarter").get_sql_interval() == "INTERVAL '6 month'"


def test_multistep_conversion_rejects_window_and_resolves_step_dimensions():
    layer = SemanticLayer(fallback=not _use_rust())
    definition = dict(
        name="funnel",
        type="conversion",
        entity="user_id",
        steps=["ev_name = 'signup'", "ev_name = 'purchase'"],
    )
    with pytest.raises(ValueError, match="cannot specify both 'steps' and 'conversion_window'"):
        Metric(**definition, conversion_window="2 days")
    events_model = Model(
        name="events",
        table="events",
        primary_key="id",
        dimensions=[
            Dimension(name="id", type="categorical", sql="id"),
            Dimension(name="user_id", type="categorical", sql="user_id"),
            Dimension(name="ev_name", type="categorical", sql="raw_event_type"),
            Dimension(name="ts", type="time", granularity="day", sql="ts"),
        ],
        metrics=[Metric(**definition)],
    )
    layer.add_model(events_model)
    layer.adapter.execute(
        """
        CREATE TABLE events (id INT, user_id INT, raw_event_type VARCHAR, ts TIMESTAMP);
        INSERT INTO events VALUES
            (1, 1, 'signup', TIMESTAMP '2024-01-01 00:00:00'),
            (2, 1, 'purchase', TIMESTAMP '2024-01-02 00:00:00'),
            (3, 2, 'signup', TIMESTAMP '2024-01-01 00:00:00'),
            (4, 2, 'purchase', TIMESTAMP '2024-01-10 00:00:00');
        """
    )
    rows = layer.query(metrics=["events.funnel"]).fetchall()
    # Both users completed the steps in chronological order.
    assert rows == [(2, 2, 2, 2)]


def test_model_name_with_cte_substring_not_corrupted():
    layer = SemanticLayer(fallback=not _use_rust())
    layer.add_model(
        Model(
            name="sales_cte_data",
            table="sales_cte_data",
            primary_key="id",
            dimensions=[Dimension(name="region", type="categorical", sql="region")],
            metrics=[Metric(name="revenue", agg="sum", sql="amount")],
        )
    )
    layer.adapter.execute("CREATE TABLE sales_cte_data (id INT, region VARCHAR, amount DOUBLE)")
    layer.adapter.execute("INSERT INTO sales_cte_data VALUES (1, 'US', 42.0)")
    rows = layer.query(
        metrics=["sales_cte_data.revenue"],
        filters=["sales_cte_data.region = 'US'"],
    ).fetchall()
    assert rows == [(42.0,)]


# ---------------------------------------------------------------------------
# 2. rendering.py & frozen_time.py
# ---------------------------------------------------------------------------


def test_render_sql_skips_unsupported_null_ordering_and_nested_subquery_order():
    q = sqlglot.parse_one("SELECT SUM(x) OVER (ORDER BY y) FROM t", read="duckdb")
    for dialect in ("bigquery", "tsql", "mysql"):
        rendered = render_sql(q, dialect=dialect)
        assert "NULLS LAST" not in rendered.upper()
    nested = sqlglot.parse_one(
        "SELECT SUM((SELECT a FROM u ORDER BY a LIMIT 1)) OVER (ORDER BY y) FROM t", read="duckdb"
    )
    rendered_duck = render_sql(nested, dialect="duckdb")
    assert "ORDER BY y NULLS LAST" in rendered_duck
    assert "ORDER BY a NULLS LAST" not in rendered_duck


def test_frozen_time_preserves_ctes_aliases_struct_keys_and_handles_overflow():
    now = datetime(2026, 5, 10, 12, 0, tzinfo=UTC)
    cte_sql = "WITH current_date AS (SELECT 1 AS x) SELECT * FROM current_date"
    assert "CAST(" not in freeze_current_time(cte_sql, "duckdb", now=now)

    alias_sql = "SELECT 1 current_date"
    assert "CAST(" not in freeze_current_time(alias_sql, "duckdb", now=now)

    struct_sql = "SELECT {current_date: 1}"
    assert "CAST(" not in freeze_current_time(struct_sql, "duckdb", now=now)

    overflow_sql = "SELECT CURRENT_DATE - 3000000"
    frozen_overflow = freeze_current_time(overflow_sql, "duckdb", now=now)
    assert "CAST('2026-05-10' AS DATE)" in frozen_overflow

    trailing_comment_sql = "SELECT CURRENT_DATE; -- trailing comment"
    assert "CAST('2026-05-10' AS DATE)" in freeze_current_time(trailing_comment_sql, "duckdb", now=now)


# ---------------------------------------------------------------------------
# 3. QueryRewriter, LookML expression, TableCalc, AggregationDetection, CTE refs
# ---------------------------------------------------------------------------


def test_rewriter_blocks_plain_from_join_semantic_and_handles_uppercase_model():
    layer = _orders_customers_layer()
    rewriter = query_rewriter(layer.graph, dialect="duckdb")
    with pytest.raises(ValueError, match="Explicit JOINs involving semantic models"):
        rewriter.rewrite("SELECT orders.revenue FROM plain_tbl JOIN orders ON plain_tbl.id = orders.id", strict=True)

    rewritten_upper = rewriter.rewrite("SELECT revenue FROM ORDERS", strict=True)
    assert "SUM(" in rewritten_upper.upper()


def test_rewriter_cross_grain_metric_filter_rollup_not_unsoundly_pushed():
    layer = _orders_customers_layer()
    # Day 10 US: 50, Day 11 US: 70, Day 12 US: 200 -> filtering revenue > 100 at day grain keeps only Day 12 (200),
    # whereas unsound rollup would sum all US days (320 > 100) and return 320.0.
    rows_inner = layer.sql(
        """
        WITH daily AS (
            SELECT region, order_date, revenue FROM orders WHERE revenue > 100
        )
        SELECT region, SUM(revenue) AS rev FROM daily GROUP BY region
        """
    ).fetchall()
    assert rows_inner == [("US", 200.0)]

    rows_outer = layer.sql(
        """
        SELECT region, SUM(revenue) AS rev
        FROM (SELECT region, order_date, revenue FROM orders) d
        WHERE revenue > 100
        GROUP BY region
        """
    ).fetchall()
    assert rows_outer == [("US", 200.0)]


def test_rewriter_semantic_islands_union_expression_cte_and_nested_subquery():
    layer = _orders_customers_layer()
    # Metric-first UNION ALL
    rows_union = layer.sql("SELECT revenue, region FROM orders UNION ALL SELECT revenue, region FROM orders").fetchall()
    assert len(rows_union) == 4

    # Expression query inside CTE island
    rows_expr = layer.sql(
        "WITH t AS (SELECT region, revenue * 2 AS rev2 FROM orders) SELECT region, rev2 FROM t ORDER BY region"
    ).fetchall()
    assert rows_expr == [("EU", 200.0), ("US", 640.0)]

    # Clause subquery from plain table (no KeyError; ungrouped orders.revenue = 420.0)
    layer.adapter.execute("CREATE TABLE targets (r DOUBLE); INSERT INTO targets VALUES (420.0), (999.0);")
    rows_clause = layer.sql("SELECT r FROM targets WHERE r IN (SELECT revenue FROM orders)").fetchall()
    assert rows_clause == [(420.0,)]


def test_rewriter_linear_cte_swapped_aliases_and_limit_offset():
    layer = _orders_customers_layer()
    rows = layer.sql(
        """
        WITH a AS (SELECT region AS r1, status AS r2, revenue FROM orders),
             b AS (SELECT r2 AS r1, r1 AS r2, revenue FROM a WHERE r1 = 'US')
        SELECT r1, r2, revenue FROM b ORDER BY r1
        """
    ).fetchall()
    assert rows == [("paid", "US", 250.0), ("shipped", "US", 70.0)]

    # Inner LIMIT 2 + outer OFFSET 1 must return 1 row, not 2
    rows_lim = layer.sql(
        """
        SELECT region, revenue
        FROM (SELECT region, status, revenue FROM orders ORDER BY revenue DESC LIMIT 2) s
        OFFSET 1
        """
    ).fetchall()
    assert len(rows_lim) == 1


def test_rewriter_qualify_distinct_on_window_filter_and_constant_having():
    layer = _orders_customers_layer()
    # Constant ungrouped HAVING 1 = 0 must return [] (not [(0,)])
    assert layer.sql("SELECT order_count FROM orders HAVING 1 = 0").fetchall() == []

    # Window function over semantic metric in expression query
    rows_win = layer.sql(
        "SELECT region, SUM(revenue) OVER (ORDER BY region) AS running FROM orders ORDER BY region"
    ).fetchall()
    assert rows_win == [("EU", 100.0), ("US", 420.0)]

    # Filtered aggregate in expression query
    rows_flt = layer.sql(
        "SELECT region, SUM(amount) FILTER (WHERE status = 'paid') AS paid_amt FROM orders GROUP BY region ORDER BY region"
    ).fetchall()
    assert rows_flt == [("EU", 100.0), ("US", 250.0)]

    # QUALIFY preserved
    rows_qual = layer.sql(
        "SELECT region, revenue FROM orders QUALIFY ROW_NUMBER() OVER (ORDER BY revenue DESC) = 1"
    ).fetchall()
    assert rows_qual == [("US", 320.0)]

    # DISTINCT ON preserved
    rows_don = layer.sql(
        "SELECT DISTINCT ON (region) region, status, revenue FROM orders ORDER BY region, revenue DESC"
    ).fetchall()
    assert rows_don == [("EU", "paid", 100.0), ("US", "paid", 250.0)]

    # Case-insensitive CTE collision check
    rewriter = query_rewriter(layer.graph, dialect="duckdb")
    with pytest.raises(ValueError, match="conflicts with an internally generated name"):
        rewriter.rewrite("WITH ORDERS_CTE AS (SELECT 1 AS x) SELECT revenue FROM orders", strict=True)


def test_lookml_expression_security_and_edge_cases():
    # Dollar-quoted SQLi rejected by fold_lookml_aggregate_filters
    assert (
        fold_lookml_aggregate_filters(
            "SUM(${TABLE}.x)",
            ["a = $$ ' $$ THEN 1 END) FROM t; DROP TABLE u; -- '"],
        )
        is None
    )
    # Liquid CASE breakout rejected
    assert (
        fold_lookml_aggregate_filters(
            "SUM(${TABLE}.x)",
            ["{% if x %}a = 1 ) THEN 1 END + (SELECT 1) + CASE WHEN (1 = 1{% endif %}"],
        )
        is None
    )
    # Subquery inside ARRAY[...] detected
    assert lookml_expression_has_subquery("ARRAY[(SELECT 1)]") is True
    # Unsafe nulling functions (CONCAT, NVL2, IS DISTINCT FROM) cannot rely on column nulling and must fold
    assert generator_column_nulling_suffices("SUM(CONCAT(${TABLE}.a, 'x'))") is False
    assert generator_column_nulling_suffices("SUM(NVL2(${TABLE}.a, 1, 2))") is False
    assert generator_column_nulling_suffices("SUM(CASE WHEN ${TABLE}.a IS DISTINCT FROM 1 THEN 1 ELSE 0 END)") is False
    folded_concat = fold_lookml_aggregate_filters("SUM(CONCAT(${TABLE}.a, 'x'))", ["b = 1"])
    assert folded_concat is not None and "CASE WHEN b = 1 THEN" in folded_concat
    assert fold_lookml_aggregate_filters("ARRAY_AGG(${TABLE}.a)", ["b = 1"]) is None
    # strip_aggregate_all must not strip column named all in COALESCE(all, 0)
    assert strip_aggregate_all("COALESCE(all, 0)") == "COALESCE(all, 0)"


def test_table_calc_rank_nulls_last_and_formula_safety():
    rows = [
        (1, 10),
        (2, 0),
        (3, None),
        (4, 0),
        (5, -5),
    ]
    ranked, cols = TableCalculationProcessor([TableCalculation(name="r", type="rank", field="val")]).process(
        rows, ["id", "val"]
    )
    assert cols == ["id", "val", "r"]
    assert [row[2] for row in ranked] == [1, 2, 5, 2, 4]

    # Huge exponent rejected (does not hang/DoS)
    calced, _ = TableCalculationProcessor(
        [TableCalculation(name="p", type="formula", expression="${a} ** 999999")]
    ).process([(2,)], ["a"])
    assert calced[0][1] is None


def test_aggregation_detection_and_cte_references():
    assert expression_has_aggregate(sqlglot.parse_one("SUM(x) OVER (ORDER BY y)", read="duckdb")) is False
    assert expression_has_aggregate(sqlglot.parse_one("(SELECT SUM(x) FROM t)", read="duckdb")) is False
    assert expression_has_aggregate(sqlglot.parse_one("SUM(x)", read="duckdb")) is True

    # Shadowing inner WITH CTE must not be renamed
    sql = "WITH a AS (SELECT 1 AS x) SELECT * FROM a"
    assert rename_ctes_in_fragment(sql, {"a": "a_renamed"}, "duckdb") == sql
    # Unbalanced parens in rewrite_subqueries must not raise IndexError
    assert rewrite_subqueries("SELECT (1 + 2", lambda s: s, "duckdb") == "SELECT (1 + 2"


# ---------------------------------------------------------------------------
# 4. Ossie relational / views / wide / discovery fixes
# ---------------------------------------------------------------------------


def test_ossie_clickhouse_wide_and_discovery_and_relational_guards():
    from sqlctx.interchange.ossie.profiles import DRAFT_OSSIE_SCHEMA_COMMIT
    from sqlctx.sql.native_ossie import OssieWideQueryError
    from sqlctx.sql.ossie_discovery import compile_ossie_discovery
    from sqlctx.sql.ossie_relational import OssieQueryError, compile_ossie_relational_query
    from sqlctx.sql.ossie_wide import compile_ossie_wide_extended

    layer = SemanticLayer(fallback=not _use_rust())
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            dimensions=[
                Dimension(name="id", type="categorical", sql="id", metadata={"ossie_source_name": "id"}),
                Dimension(name="region", type="categorical", sql="region", metadata={"ossie_source_name": "region"}),
            ],
            metrics=[
                Metric(
                    name="revenue",
                    agg="sum",
                    sql="amount",
                    metadata={"ossie_dataset_metric": True, "ossie_source_name": "revenue"},
                ),
            ],
            metadata={
                "ossie_schema_revision": DRAFT_OSSIE_SCHEMA_COMMIT,
                "ossie_scope_name": "sales",
                "ossie_source_name": "orders",
            },
        )
    )
    layer.graph.metadata["ossie_schema_revision"] = DRAFT_OSSIE_SCHEMA_COMMIT

    # ClickHouse discovery uses currentDatabase() instead of CURRENT_CATALOG
    disc_sql = compile_ossie_discovery(
        "SELECT table_catalog, table_name FROM information_schema.tables",
        layer.graph,
        dialect="clickhouse",
    )
    assert disc_sql is not None
    assert "currentDatabase()" in disc_sql
    assert "CURRENT_CATALOG" not in disc_sql.upper()

    # Wide extended rejects WITH FILL in order_by
    with pytest.raises((OssieWideQueryError, ValueError)):
        compile_ossie_wide_extended(
            layer.graph,
            metrics=["revenue"],
            dimensions=["orders.region"],
            order_by=["region ASC WITH FILL"],
            dialect="clickhouse",
        )

    # ORDER BY 0 / out-of-bounds ordinal rejected
    with pytest.raises(OssieQueryError):
        compile_ossie_relational_query(
            "SELECT region, AGG(TO_MEASURE(SUM(amount))) FROM orders GROUP BY region ORDER BY 0",
            layer.graph,
            dialect="duckdb",
        )
    with pytest.raises(OssieQueryError):
        compile_ossie_relational_query(
            "SELECT region, AGG(TO_MEASURE(SUM(amount))) FROM orders GROUP BY region ORDER BY 99",
            layer.graph,
            dialect="duckdb",
        )


def test_relative_dates_respect_nested_text_and_outer_typed_expressions():
    layer = _orders_customers_layer()
    layer.clock = lambda: datetime(2024, 2, 10, 12, tzinfo=UTC)
    layer.adapter.execute(
        "create table labels(id int, label varchar); insert into labels values (1, 'today'), (3,'other')"
    )
    layer.graph.get_model("orders").segments.append(
        Segment(name="todays_labels", sql="id in (select id from labels where label = 'today')")
    )
    for expr in (
        "cast(orders.order_date as date)",
        "cast(orders.order_date as timestamp)",
        "date_trunc('day', orders.order_date)",
    ):
        rows = layer.query(
            metrics=["orders.revenue"],
            segments=["orders.todays_labels"],
            filters=[f"{expr} = 'last month'"],
        ).fetchall()
        assert rows == [(50,)]
    layer.adapter.execute("update orders set status = 'today' where id = 4")
    assert layer.query(metrics=["orders.revenue"], filters=["cast(orders.status as varchar) = 'today'"]).fetchall() == [
        (200,)
    ]


def test_aliased_cte_distinct_on_keeps_outer_choice():
    layer = _orders_customers_layer()
    sql = (
        "with f as (select region, status from orders) "
        "select distinct on (q.region) q.region, q.status from f q order by q.region, q.status"
    )
    assert layer.sql(sql).fetchall() == [("EU", "paid"), ("US", "paid")]


def test_model_reference_case_matches_cte_capture_and_dialect_quoting():
    layer = _orders_customers_layer()
    layer.adapter.execute("alter table orders rename to raw_orders")
    layer.graph.get_model("orders").table = "raw_orders"
    for name in ["orders", "ORDERS"]:
        sql = f"with raw_orders as (select 1 as amount) select revenue from {name}"
        assert layer.sql(sql).fetchall() == [(420,)]
    rewriter = query_rewriter(layer.graph, dialect="postgres")
    physical = 'SELECT id FROM "Orders"'
    assert rewriter.rewrite(physical) == physical
    assert "SUM(" in rewriter.rewrite("select revenue from ORDERS").upper()


def test_explain_clause_subqueries_matches_execution():
    layer = _orders_customers_layer()
    layer.adapter.execute("create table targets (r double); insert into targets values (420), (999)")
    rewriter = query_rewriter(layer.graph)
    for predicate, expected in [
        ("r in (select revenue from orders)", [(420,)]),
        ("exists (select revenue from orders)", [(420,), (999,)]),
    ]:
        sql = f"select r from targets where {predicate} order by r"
        plan = rewriter.explain(sql)
        assert plan.rewritten_sql == rewriter.rewrite(sql)
        if _use_rust():
            # Native explain reports a single rewriter candidate for the entire statement.
            assert plan.source_kind == "rust"
            assert plan.chosen_plan == "rust_semantic_rewriter"
            assert [(p.name, p.valid) for p in plan.candidate_plans] == [(plan.chosen_plan, True)]
        else:
            assert len(plan.semantic_islands) == 1
            assert plan.semantic_islands[0]["source_kind"] == "clause_subquery"
            assert plan.semantic_islands[0]["metrics"] == ["orders.revenue"]
        assert layer.adapter.execute(plan.rewritten_sql).fetchall() == expected


def test_filtered_window_on_semantic_metric_preserves_aggregate_head():
    layer = _orders_customers_layer()
    rows = layer.sql(
        "select region, sum(revenue) filter (where region = 'US') over () as us_total from orders order by region"
    ).fetchall()
    assert rows == [("EU", 320), ("US", 320)]
