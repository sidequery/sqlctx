"""Regression tests for semantic graph, dependency analyzer, pre-aggregation matching, refresh, and management fixes."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from sqlctx.core.dependency_analyzer import extract_metric_dependencies
from sqlctx.core.metric import Metric
from sqlctx.core.model import Dimension, Model, Relationship, Segment
from sqlctx.core.pre_aggregation import Index, PreAggregation, RefreshKey
from sqlctx.core.preagg_management import (
    PreAggregationTargetError,
    apply_recommendations_to_yaml,
)
from sqlctx.core.preagg_matcher import PreAggregationMatcher
from sqlctx.core.preagg_recommender import PreAggRecommendation, PreAggregationRecommender, QueryPattern
from sqlctx.core.refresh_transaction import refresh_transaction, strict_watermark_predicate
from sqlctx.core.security import SecurityPolicy
from sqlctx.core.semantic_graph import SemanticGraph, _normalized_join_condition
from sqlctx.core.semantic_layer import SemanticLayer

# ---------------------------------------------------------------------------
# Group 2: semantic_graph, model, metric, relationship, dependency_analyzer
# ---------------------------------------------------------------------------


def test_blank_and_whitespace_keys_normalize_to_empty():
    model = Model(name="orders", table="orders", primary_key="   ")
    assert model.primary_key_columns == []

    model_list = Model(name="orders2", table="orders", primary_key=["", "  \t "])
    assert model_list.primary_key_columns == []

    rel = Relationship(
        name="r",
        target_model="customers",
        type="many_to_many",
        foreign_key="   ",
        primary_key=" ",
        through_foreign_key=" ",
        related_foreign_key="  ",
        sql="  ",
    )
    assert rel.foreign_key_columns == []
    assert rel.primary_key_columns == []
    assert rel.sql_expr is None
    assert rel.related_key is None
    assert rel.junction_key_columns() == ([], [])


@pytest.mark.parametrize("inner_agg", [None, "", " count "])
def test_metric_approx_count_distinct_and_cohort_null_agg(inner_agg):
    m = Metric(name="approx_users", expr="APPROX_COUNT_DISTINCT(user_id)")
    assert m.agg == "approx_count_distinct"
    assert m.sql == "user_id"

    cohort = Metric(
        name="retention",
        type="cohort",
        agg="count_distinct",
        entity="user_id",
        cohort_by="signup_month",
        having="cnt >= 1",
        inner_metrics=[{"name": "cnt", "agg": inner_agg}],
    )
    assert cohort.inner_metrics == [{"name": "cnt", "agg": "count"}]
    with SemanticLayer(auto_register=False) as layer:
        layer.add_model(
            Model(
                name="events",
                table="events",
                metrics=[cohort],
                dimensions=[Dimension(name="user_id", type="categorical")],
            )
        )
        layer.conn.execute("create table events as select * from (values (1), (1), (2)) t(user_id)")
        assert layer.query(metrics=["events.retention"]).fetchall() == [(2,)]

    with pytest.raises(ValueError, match="agg"):
        Metric(
            name="bad_cohort",
            type="cohort",
            agg="count_distinct",
            entity="user_id",
            cohort_by="signup_month",
            having="cnt >= 1",
            inner_metrics=[{"name": "cnt", "agg": 123}],
        )


def test_dependency_analyzer_float_literals_qualified_refs_and_cumulative_agg():
    graph = SemanticGraph()
    graph.add_model(Model(name="orders", table="orders", metrics=[Metric(name="revenue", agg="sum", sql="amount")]))
    graph.add_model(Model(name="other", table="other", metrics=[Metric(name="revenue", agg="sum", sql="amount")]))

    # Numeric literals like 0.5 / 3.14 must not be treated as model.metric references.
    m_ratio = Metric(name="scaled", type="derived", sql="revenue * 0.5 + 3.14")
    assert extract_metric_dependencies(m_ratio, graph, "orders") == {"orders.revenue"}

    # Qualified refs to nonexistent models must NOT fall back to another model's metric.
    m_missing = Metric(name="bad_ref", type="derived", sql="nonexistent.revenue * 2")
    assert extract_metric_dependencies(m_missing, graph, "orders") == {"nonexistent.revenue"}

    # Qualified refs preserved even when graph is None.
    m_cross = Metric(name="cross", type="derived", sql="other.revenue / revenue")
    assert extract_metric_dependencies(m_cross, None, "orders") == {"other.revenue", "revenue"}

    # Cumulative metric with agg + raw column sql does not treat raw column as a metric dep.
    m_cum = Metric(name="cum_rev", type="cumulative", agg="sum", sql="amount")
    assert extract_metric_dependencies(m_cum, graph, "orders") == set()

    # Cumulative metric referencing another metric via sql (no agg) extracts that dependency.
    m_cum_ref = Metric(name="cum_rev2", type="cumulative", sql="revenue")
    assert extract_metric_dependencies(m_cum_ref, graph, "orders") == {"revenue"}


def test_semantic_graph_concurrent_adjacency_and_path_lookup():
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            relationships=[Relationship(name="customers", type="many_to_one", foreign_key="customer_id")],
        )
    )
    graph.add_model(
        Model(
            name="customers",
            table="customers",
            primary_key="id",
            relationships=[Relationship(name="regions", type="many_to_one", foreign_key="region_id")],
        )
    )
    graph.add_model(Model(name="regions", table="regions", primary_key="id"))

    errors: list[BaseException] = []

    def reader():
        try:
            for _ in range(50):
                path = graph.find_relationship_path("orders", "regions")
                assert path is not None and len(path) == 2
        except BaseException as exc:
            errors.append(exc)

    def writer():
        try:
            for idx in range(25):
                graph.add_metric(Metric(name=f"m_{idx}", agg="sum", sql="orders.id"))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(4)] + [threading.Thread(target=writer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
    assert not errors


def test_semantic_graph_nested_role_cycles_deferred_m2m_and_reverse_type():
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="tags",
            table="tags",
            primary_key="id",
        )
    )
    graph.add_model(
        Model(
            name="item_tags",
            table="item_tags",
            primary_key="id",
        )
    )
    graph.add_model(
        Model(
            name="items",
            table="items",
            primary_key="id",
            relationships=[
                Relationship(
                    name="tags_via_junction",
                    target_model="tags",
                    type="many_to_many",
                    through="item_tags",
                    through_foreign_key="item_id",
                    related_foreign_key="tag_id",
                ),
                Relationship(
                    name="tags_direct",
                    target_model="tags",
                    type="many_to_many",
                    sql="{from}.tag_code = {to}.code",
                ),
                Relationship(
                    name="parent_item",
                    target_model="items",
                    type="many_to_one",
                    foreign_key="parent_id",
                ),
            ],
        )
    )
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            relationships=[
                Relationship(
                    name="primary_item",
                    target_model="items",
                    type="many_to_one",
                    foreign_key="item_id",
                )
            ],
        )
    )

    # build_adjacency() must not crash on nested role cycles or unsupported through M2M on role-playing models.
    graph.build_adjacency()
    assert graph.find_relationship_path("orders", "primary_item")

    # Accessing the unsupported nested M2M-through role raises the deferred ValueError.
    with pytest.raises(ValueError, match="many_to_many"):
        graph.find_relationship_path("orders", "primary_item$tags_via_junction")

    # Direct custom-SQL many_to_many on nested role reverses to one_to_many (not many_to_one).
    nested_direct = "primary_item$tags_direct"
    reverse_edges = [e for e in graph._adjacency.get(nested_direct, []) if e[0] == "primary_item"]
    assert reverse_edges and all(e[3] == "one_to_many" for e in reverse_edges)


def test_semantic_graph_unresolved_through_skipped_and_half_junction_guarded():
    graph = SemanticGraph()
    graph.add_model(Model(name="tags", table="tags", primary_key="id"))
    graph.add_model(
        Model(
            name="articles",
            table="articles",
            primary_key="id",
            relationships=[
                # Unresolved through table must NOT fabricate a direct edge.
                Relationship(
                    name="tags",
                    type="many_to_many",
                    through="nonexistent_junction",
                    through_foreign_key="article_id",
                    related_foreign_key="tag_id",
                ),
            ],
        )
    )
    with pytest.raises(ValueError, match="No join path found"):
        graph.find_relationship_path("articles", "tags")

    # Half-configured junction (missing related_foreign_key and missing target PK) must not add half-edge.
    graph2 = SemanticGraph()
    graph2.add_model(Model(name="tags_no_pk", table="tags_no_pk"))
    graph2.add_model(Model(name="junc", table="junc"))
    graph2.add_model(
        Model(
            name="articles",
            table="articles",
            primary_key="id",
            relationships=[
                Relationship(
                    name="tags_no_pk",
                    type="many_to_many",
                    through="junc",
                    through_foreign_key="article_id",
                )
            ],
        )
    )
    graph2.build_adjacency()
    assert not any(e[0] == "junc" for e in graph2._adjacency.get("articles", []))


def test_semantic_graph_bfs_best_dist_handles_dense_unreachable_graph():
    graph = SemanticGraph()
    # Build a dense 12-node clique (non-role edges) with an isolated target node.
    for i in range(12):
        rels = [
            Relationship(
                name=f"n{j}",
                type="many_to_one",
                foreign_key=f"n{j}_id",
            )
            for j in range(12)
            if j != i
        ]
        graph.add_model(Model(name=f"n{i}", table=f"n{i}", primary_key="id", relationships=rels))
    graph.add_model(Model(name="isolated", table="isolated", primary_key="id"))
    with pytest.raises(ValueError, match="No join path found"):
        graph.find_relationship_path("n0", "isolated")


def test_semantic_graph_normalized_join_condition_preserves_between_and_literals():
    cond1 = _normalized_join_condition("{from}.status = 'A AND B' AND {from}.x BETWEEN 1 AND 5")
    cond2 = _normalized_join_condition("{from}.x BETWEEN 1 AND 5 AND {from}.status = 'A AND B'")
    assert cond1 == cond2


def test_semantic_graph_add_metric_marks_dirty():
    graph = SemanticGraph()
    graph.add_model(Model(name="orders", table="orders", primary_key="id"))
    graph.build_adjacency()
    assert graph._adjacency_dirty is False
    graph.add_metric(Metric(name="m1", agg="count", sql="orders.id"))
    assert graph._adjacency_dirty is True


# ---------------------------------------------------------------------------
# Group 3 & 5: SemanticLayer row filter forwarding + PreAggregationMatcher
# ---------------------------------------------------------------------------


def test_semantic_layer_row_filters_forward_segments_and_base_model():
    layer = SemanticLayer(auto_register=False)
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            dimensions=[Dimension(name="status", type="categorical", sql="status")],
            metrics=[Metric(name="revenue", agg="sum", sql="amount")],
            relationships=[Relationship(name="customers", type="many_to_one", foreign_key="customer_id")],
        )
    )
    layer.add_model(
        Model(
            name="customers",
            table="customers",
            primary_key="id",
            segments=[Segment(name="vip", sql="tier = 'vip'")],
            security=SecurityPolicy(row_filters=["tenant_id = '{{ user.tenant }}'"]),
        )
    )
    # Segment on customers pulls customers into participating models so its row_filters are detected.
    assert layer._query_has_active_row_filters(
        metrics=["orders.revenue"],
        dimensions=[],
        filters=None,
        user_attributes={"tenant": "acme"},
        segments=["customers.vip"],
        base_model="orders",
    )
    # Without the segment (only orders referenced), no row_filters are active.
    assert not layer._query_has_active_row_filters(
        metrics=["orders.revenue"],
        dimensions=[],
        filters=None,
        user_attributes={"tenant": "acme"},
        segments=None,
        base_model="orders",
    )


def test_preagg_matcher_hardening():
    model = Model(
        name="orders",
        table="orders",
        primary_key="id",
        dimensions=[
            Dimension(name="status", type="categorical", sql="status"),
            Dimension(name="created_at", type="time", sql="created_at"),
        ],
        metrics=[
            Metric(name="revenue", agg="sum", sql="amount"),
            Metric(name="non_add_balance", agg="sum", sql="balance", non_additive_dimension="created_at"),
            Metric(name="cum_rev", type="cumulative", agg="sum", sql="amount"),
            Metric(name="derived_filtered", type="derived", sql="revenue * 2", filters=["status = 'paid'"]),
            Metric(name="cross_derived", type="derived", sql="other.revenue + revenue"),
            Metric(name="no_agg", sql="amount"),
        ],
        pre_aggregations=[
            PreAggregation(
                name="partial_window",
                partition_granularity="month",
                measures=["revenue"],
                dimensions=["status"],
                time_dimension="created_at",
                granularity="day",
                build_range_start="2025-01-01",
            ),
            PreAggregation(
                name="partial_end_non_lambda",
                partition_granularity="month",
                measures=["revenue"],
                dimensions=["status"],
                time_dimension="created_at",
                granularity="day",
                build_range_end="2025-12-31",
            ),
            PreAggregation(
                name="rollup_join_pa",
                type="rollup_join",
                rollups=["orders.by_status", "customers.by_status"],
                measures=["revenue"],
                dimensions=["status"],
            ),
            PreAggregation(
                name="full_daily",
                measures=["revenue", "non_add_balance", "cum_rev", "no_agg"],
                dimensions=["status"],
                time_dimension="created_at",
                granularity="day",
            ),
        ],
    )
    conn = duckdb.connect()
    conn.execute("create table orders as select date '2025-03-01' as created_at, 'paid' as status, 5 as amount")
    model.pre_aggregations[0].build_partitions(conn, model, build_range_start="2025-01-01")
    model.pre_aggregations[1].build_partitions(conn, model, build_range_end="2025-12-31")
    matcher = PreAggregationMatcher(model, dialect="duckdb")

    # Partial windows and rollup_join must not match unbounded queries; full_daily does.
    matched = matcher.find_matching_preagg(metrics=["revenue"], dimensions=["status"])
    assert matched is not None and matched.name == "full_daily"

    # Partial-window and rollup_join preaggs never match unbounded queries;
    # time_dimension without granularity is not treated as a materialized time column.
    only_partial = Model(
        name="orders",
        table="orders",
        primary_key="id",
        dimensions=[
            Dimension(name="status", type="categorical", sql="status"),
            Dimension(name="created_at", type="time", sql="created_at"),
        ],
        metrics=[Metric(name="revenue", agg="sum", sql="amount")],
        pre_aggregations=[
            PreAggregation(
                name="partial",
                partition_granularity="month",
                measures=["revenue"],
                dimensions=["status"],
                time_dimension="created_at",
                granularity="day",
                build_range_start="2025-01-01",
            ),
            PreAggregation(
                name="rj",
                type="rollup_join",
                rollups=["orders.by_status", "customers.by_status"],
                measures=["revenue"],
                dimensions=["status"],
            ),
            PreAggregation(
                name="time_without_gran",
                measures=["revenue"],
                dimensions=["status"],
                time_dimension="created_at",
            ),
        ],
    )
    only_partial.pre_aggregations[0].build_partitions(conn, only_partial, build_range_start="2025-01-01")
    m_partial = PreAggregationMatcher(only_partial, dialect="duckdb")
    assert (
        m_partial.find_matching_preagg(metrics=["revenue"], dimensions=["created_at"], time_granularity="day") is None
    )
    assert (
        m_partial.find_matching_preagg(
            metrics=["revenue"], dimensions=["status"], filters=["created_at >= '2025-01-01'"]
        )
        is None
    )

    only_partial.pre_aggregations[0].build_partitions(conn, only_partial, full_rebuild=True)
    assert (
        m_partial.find_matching_preagg(metrics=["revenue"], dimensions=["created_at"], time_granularity="day")
        is only_partial.pre_aggregations[0]
    )
    conn.close()

    # Live lambda WITH union_with_source_data=True and build_range_end IS allowed.
    lambda_model = Model(
        name="orders",
        table="orders",
        primary_key="id",
        dimensions=[Dimension(name="created_at", type="time", sql="created_at")],
        metrics=[Metric(name="revenue", agg="sum", sql="amount")],
        pre_aggregations=[
            PreAggregation(
                name="live_lambda",
                type="lambda",
                measures=["revenue"],
                time_dimension="created_at",
                granularity="day",
                build_range_end="2025-06-01",
                union_with_source_data=True,
            )
        ],
    )
    assert (
        PreAggregationMatcher(lambda_model).find_matching_preagg(
            metrics=["revenue"], dimensions=["created_at"], time_granularity="day"
        )
        is not None
    )

    # Subquery filter and malformed filter fail closed.
    assert (
        matcher.find_matching_preagg(
            metrics=["revenue"],
            dimensions=["status"],
            filters=["EXISTS (SELECT 1 FROM refunds WHERE refunds.order_id = id)"],
        )
        is None
    )
    assert (
        matcher.find_matching_preagg(metrics=["revenue"], dimensions=["status"], filters=["status = ((( invalid"])
        is None
    )

    # Non-additive, cumulative, agg=None, filtered derived, and cross-model derived rejected.
    assert matcher.find_matching_preagg(metrics=["non_add_balance"], dimensions=["status"]) is None
    assert matcher.find_matching_preagg(metrics=["cum_rev"], dimensions=["status"]) is None
    assert matcher.find_matching_preagg(metrics=["no_agg"], dimensions=["status"]) is None
    assert matcher.find_matching_preagg(metrics=["derived_filtered"], dimensions=["status"]) is None
    assert matcher.find_matching_preagg(metrics=["cross_derived"], dimensions=["status"]) is None


def test_preagg_matcher_dialect_week_alignment():
    model = Model(
        name="orders",
        table="orders",
        primary_key="id",
        dimensions=[Dimension(name="created_at", type="time", sql="created_at")],
        metrics=[Metric(name="revenue", agg="sum", sql="amount")],
        pre_aggregations=[
            PreAggregation(
                name="weekly",
                measures=["revenue"],
                time_dimension="created_at",
                granularity="week",
            )
        ],
    )
    # 2025-01-06 is Monday; 2025-01-05 is Sunday.
    monday_filter = ["created_at >= '2025-01-06'"]
    sunday_filter = ["created_at >= '2025-01-05'"]

    # DuckDB / Postgres use Monday week start.
    assert (
        PreAggregationMatcher(model, dialect="duckdb").find_matching_preagg(
            metrics=["revenue"], dimensions=["created_at"], time_granularity="week", filters=monday_filter
        )
        is not None
    )
    assert (
        PreAggregationMatcher(model, dialect="duckdb").find_matching_preagg(
            metrics=["revenue"], dimensions=["created_at"], time_granularity="week", filters=sunday_filter
        )
        is None
    )

    # SQLCtx emits WEEK(MONDAY) for BigQuery.
    assert (
        PreAggregationMatcher(model, dialect="bigquery").find_matching_preagg(
            metrics=["revenue"], dimensions=["created_at"], time_granularity="week", filters=monday_filter
        )
        is not None
    )
    assert (
        PreAggregationMatcher(model, dialect="bigquery").find_matching_preagg(
            metrics=["revenue"], dimensions=["created_at"], time_granularity="week", filters=sunday_filter
        )
        is None
    )
    assert (
        PreAggregationMatcher(model, dialect="clickhouse").find_matching_preagg(
            metrics=["revenue"], dimensions=["created_at"], time_granularity="week", filters=sunday_filter
        )
        is not None
    )

    # Snowflake WEEK_START is session-dependent -> fail closed unless week_start is explicitly set.
    assert (
        PreAggregationMatcher(model, dialect="snowflake").find_matching_preagg(
            metrics=["revenue"], dimensions=["created_at"], time_granularity="week", filters=monday_filter
        )
        is None
    )
    assert (
        PreAggregationMatcher(model, dialect="snowflake").find_matching_preagg(
            metrics=["revenue"], dimensions=["created_at"], time_granularity="week", filters=sunday_filter
        )
        is None
    )
    assert (
        PreAggregationMatcher(model, dialect="snowflake", week_start="monday").find_matching_preagg(
            metrics=["revenue"], dimensions=["created_at"], time_granularity="week", filters=monday_filter
        )
        is not None
    )


# ---------------------------------------------------------------------------
# Group 5 & 8: pre_aggregation.py & refresh_transaction.py
# ---------------------------------------------------------------------------


def test_preagg_materialization_parenthesizes_or_filters_and_handles_count_star():
    conn = duckdb.connect(":memory:")
    conn.execute("""
        CREATE TABLE orders AS SELECT * FROM (VALUES
            (1, 'a', 'us', 10),
            (2, 'b', 'eu', 20),
            (3, 'b', 'us', 30)
        ) AS t(id, status, region, amount)
    """)
    model = Model(
        name="orders",
        table="orders",
        primary_key="id",
        metrics=[
            Metric(
                name="filtered_rev",
                agg="sum",
                sql="amount",
                filters=["status = 'a' OR status = 'b'", "region = 'us'"],
            ),
            Metric(
                name="filtered_count_star",
                agg="count",
                sql="*",
                filters=["status = 'a' OR status = 'b'", "region = 'us'"],
            ),
        ],
    )
    preagg = PreAggregation(name="totals", measures=["filtered_rev", "filtered_count_star"], dimensions=[])
    sql = preagg.generate_materialization_sql(model)
    assert "(status = 'a' OR status = 'b') AND (region = 'us')" in sql
    assert "THEN * ELSE" not in sql
    assert conn.execute(sql).fetchall() == [(40, 2)]


def test_preagg_sqli_defenses_in_refresh_and_partitions():
    conn = duckdb.connect(":memory:")
    conn.execute("CREATE TABLE orders (dt DATE, amount INT)")
    conn.execute("INSERT INTO orders VALUES ('2025-01-01', 10)")

    preagg = PreAggregation(name="daily", measures=["revenue"], time_dimension="dt", granularity="day")

    # Malicious table_name / watermark_column rejected.
    with pytest.raises(ValueError, match="Invalid SQL"):
        preagg.refresh(conn, "SELECT dt, amount FROM orders", "daily; DROP TABLE orders; --", mode="full")
    with pytest.raises(ValueError, match="Invalid SQL"):
        preagg.refresh(
            conn,
            "SELECT dt, amount FROM orders",
            "daily",
            mode="incremental",
            watermark_column="dt) FROM orders; DROP TABLE orders; --",
        )

    # Malicious lookback rejected.
    with pytest.raises(ValueError, match="lookback"):
        preagg.refresh(
            conn,
            "SELECT dt, amount FROM orders WHERE dt >= {WATERMARK}",
            "daily",
            mode="incremental",
            watermark_column="dt",
            lookback="1 day'); DROP TABLE orders; --",
        )

    # Malicious pre-quoted from_watermark is escaped as literal, never executed as SQL.
    with pytest.raises(Exception):
        preagg.refresh(
            conn,
            "SELECT dt, amount FROM orders WHERE dt > {WATERMARK}",
            "daily",
            mode="incremental",
            watermark_column="dt",
            from_watermark="'2025-01-01' OR 1=1; DROP TABLE orders; -- '",
        )
    # orders table must still exist!
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone() == (1,)

    # Malicious Snowflake TARGET_LAG rejected.
    bad_sf = PreAggregation(
        name="daily",
        refresh_key=RefreshKey(every="1 hour'; DROP TABLE orders; --"),
    )
    with pytest.raises(ValueError, match="refresh_key.every"):
        bad_sf.refresh(conn, "SELECT dt, amount FROM orders", "daily", mode="engine", dialect="snowflake")

    # Trailing newline in index name rejected (fullmatch vs match).
    bad_idx = PreAggregation(name="daily", indexes=[Index(name="idx\n", columns=["dt"])])
    with pytest.raises(ValueError, match="Invalid index name"):
        bad_idx.refresh(conn, "SELECT dt, amount FROM orders", "daily", mode="full", dialect="duckdb")


def test_build_partitions_preserves_null_timestamps_and_strips_quotes():
    conn = duckdb.connect(":memory:")
    conn.execute("""
        CREATE TABLE orders AS SELECT * FROM (VALUES
            (1, TIMESTAMP '2025-01-15 00:00:00', 100),
            (2, NULL, 50)
        ) AS t(id, created_at, amount)
    """)
    model = Model(
        name="orders",
        table="orders",
        primary_key="id",
        dimensions=[Dimension(name="created_at", type="time", sql="created_at")],
        metrics=[Metric(name="revenue", agg="sum", sql="amount")],
        invariant_filters=["id = 1 OR id = 2"],
    )
    preagg = PreAggregation(
        name="monthly_part",
        measures=["revenue"],
        time_dimension="created_at",
        granularity="month",
        partition_granularity="month",
    )
    tables = preagg.build_partitions(conn, model)
    assert any(t.endswith("_pnull") for t in tables)
    total = conn.execute("SELECT SUM(revenue_raw) FROM orders_preagg_monthly_part").fetchone()[0]
    assert total == 150


def test_strict_watermark_predicate_rejects_transformed_projection():
    # A transformed projection cannot be classified as a strict output bound.
    sql_truncated = (
        "SELECT DATE_TRUNC('day', created_at) AS created_at, SUM(amount) "
        "FROM orders WHERE created_at > {WATERMARK} GROUP BY 1"
    )
    assert strict_watermark_predicate(sql_truncated, "created_at") is False

    # Untransformed projection returns True.
    sql_direct = "SELECT created_at, SUM(amount) FROM orders WHERE created_at > {WATERMARK} GROUP BY 1"
    assert strict_watermark_predicate(sql_direct, "created_at") is True


def test_non_duckdb_merge_applies_full_where_strict_predicate_and_transaction():
    class _MockResult:
        def __init__(self, row):
            self._row = row

        def fetchone(self):
            return self._row

    class _MockPostgresConn:
        dialect = "postgres"

        def __init__(self):
            self.executed: list[str] = []
            self.committed = 0
            self.rolled_back = 0

        def execute(self, sql: str):
            self.executed.append(sql)
            if "pg_catalog.to_regclass" in sql:
                return _MockResult(("public", "daily_rollup"))
            if "SELECT MAX(" in sql:
                return _MockResult(("2025-01-10",))
            return _MockResult((1,))

        def commit(self):
            self.committed += 1

        def rollback(self):
            self.rolled_back += 1

    mock_conn = _MockPostgresConn()
    preagg = PreAggregation(name="daily")
    preagg.refresh(
        mock_conn,
        "SELECT dt, amount FROM orders WHERE dt > {WATERMARK}",
        "public.daily_rollup",
        mode="merge",
        watermark_column="dt",
        to_watermark="2025-01-15",
        dialect="postgres",
    )
    assert mock_conn.committed == 1
    assert mock_conn.rolled_back == 0
    assert any("pg_catalog.to_regclass" in s for s in mock_conn.executed)
    delete_sql = next(s for s in mock_conn.executed if s.startswith("DELETE FROM"))
    insert_sql = next(s for s in mock_conn.executed if s.startswith('INSERT INTO "public"."daily_rollup" '))
    # Strict '>' evaluated on non-DuckDB AND full WHERE applied to merge INSERT.
    assert "\"dt\" > '2025-01-10'" in delete_sql
    assert "\"dt\" > '2025-01-10'" in insert_sql
    assert "\"dt\" <= '2025-01-15'" in insert_sql

    # Verify rollback on error inside refresh_transaction for non-DuckDB DB-API connections.
    mock_fail = _MockPostgresConn()
    with pytest.raises(RuntimeError, match="boom"):
        with refresh_transaction(mock_fail, "public.daily_rollup"):
            raise RuntimeError("boom")
    assert mock_fail.rolled_back == 1


# ---------------------------------------------------------------------------
# Group 8 & 10: preagg_management.py & preagg_recommender.py
# ---------------------------------------------------------------------------


def test_preagg_management_handles_null_yaml_and_unlinks_journal_on_concurrent_edit(tmp_path: Path):
    # 1. Empty `pre_aggregations:` (YAML null) must not crash.
    model_file = tmp_path / "orders.yml"
    model_file.write_text(
        "models:\n"
        "  - name: orders\n"
        "    table: orders\n"
        "    metrics:\n"
        "      - name: revenue\n"
        "        agg: sum\n"
        "        sql: amount\n"
        "    pre_aggregations:\n",
        encoding="utf-8",
    )
    rec = PreAggRecommendation(
        pattern=QueryPattern(
            model="orders",
            metrics=frozenset({"orders.revenue"}),
            dimensions=frozenset(),
            granularities=frozenset(),
        ),
        query_count=10,
        estimated_benefit_score=0.9,
        suggested_name="orders_revenue",
    )
    res = apply_recommendations_to_yaml(tmp_path, [rec], PreAggregationRecommender())
    assert res.added == 1

    # 2. TLA+ RecommendationApply rollback: file 1 published, file 2 concurrently edited ->
    #    file 1 rolled back to original, file 2 kept at user edit, journal MUST be unlinked!
    dir2 = tmp_path / "two_files"
    dir2.mkdir()
    f1 = dir2 / "a_orders.yml"
    f2 = dir2 / "b_customers.yml"
    orig1 = "models:\n  - name: orders\n    table: orders\n"
    orig2 = "models:\n  - name: customers\n    table: customers\n"
    f1.write_text(orig1, encoding="utf-8")
    f2.write_text(orig2, encoding="utf-8")

    rec1 = PreAggRecommendation(
        pattern=QueryPattern(
            model="orders", metrics=frozenset({"orders.rev"}), dimensions=frozenset(), granularities=frozenset()
        ),
        query_count=5,
        estimated_benefit_score=0.8,
        suggested_name="orders_rev",
    )
    rec2 = PreAggRecommendation(
        pattern=QueryPattern(
            model="customers", metrics=frozenset({"customers.cnt"}), dimensions=frozenset(), granularities=frozenset()
        ),
        query_count=5,
        estimated_benefit_score=0.8,
        suggested_name="customers_cnt",
    )

    from sqlctx.core import preagg_management as pm

    orig_publish = pm._YamlWrite.publish
    user_edit_2 = orig2 + "# concurrent user edit\n"

    def intercept_publish(self):
        if self.path == f2:
            # Simulate concurrent edit landing on file 2 after file 1 published!
            f2.write_text(user_edit_2, encoding="utf-8")
        return orig_publish(self)

    with patch.object(pm._YamlWrite, "publish", intercept_publish):
        with pytest.raises(PreAggregationTargetError):
            apply_recommendations_to_yaml(dir2, [rec1, rec2], PreAggregationRecommender())

    assert f1.read_text(encoding="utf-8") == orig1
    assert f2.read_text(encoding="utf-8") == user_edit_2
    assert not (dir2 / ".sqlctx-apply.pending").exists()


def test_preagg_recommender_deterministic_order_and_sub_hour_grains():
    recommender = PreAggregationRecommender()
    pattern = QueryPattern(
        model="events",
        metrics=frozenset({"events.z_metric", "events.a_metric"}),
        dimensions=frozenset({"events.z_dim", "events.a_dim", "events.created_at"}),
        granularities=frozenset({"day", "minute", "second", "hour"}),
    )
    name = recommender._generate_name(pattern)
    assert name.startswith("events_second_")
    assert "_2metrics_" in name

    rec = PreAggRecommendation(
        pattern=pattern,
        query_count=20,
        estimated_benefit_score=0.9,
        suggested_name=name,
    )
    preagg = recommender.generate_preagg_definition(rec)
    assert preagg.measures == ["a_metric", "z_metric"]
    assert preagg.dimensions == ["a_dim", "z_dim"]
    assert preagg.time_dimension == "created_at"
    assert preagg.granularity == "second"


def test_join_condition_grouping_survives_path_deduplication():
    from sqlctx.core.semantic_graph import AmbiguousJoinPathError

    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="a",
            table="a",
            relationships=[
                Relationship(
                    name="b", type="many_to_one", sql="({from}.left_flag OR {from}.right_flag) AND {to}.enabled"
                )
            ],
        )
    )
    graph.add_model(
        Model(
            name="b",
            table="b",
            relationships=[
                Relationship(name="a", type="one_to_many", sql="{to}.left_flag OR {to}.right_flag AND {from}.enabled")
            ],
        )
    )
    with pytest.raises(AmbiguousJoinPathError):
        graph.find_relationship_path("a", "b")


def test_nested_role_can_join_parent_in_same_table():
    with SemanticLayer(auto_register=False) as layer:
        layer.add_model(
            Model(
                name="items",
                table="items",
                primary_key="id",
                dimensions=[Dimension(name="label", type="categorical")],
                relationships=[
                    Relationship(name="parent_item", target_model="items", type="many_to_one", foreign_key="parent_id")
                ],
            )
        )
        layer.add_model(
            Model(
                name="orders",
                table="orders",
                primary_key="id",
                metrics=[Metric(name="rows", agg="count")],
                relationships=[
                    Relationship(name="primary_item", target_model="items", type="many_to_one", foreign_key="item_id")
                ],
            )
        )
        layer.conn.execute(
            "create table items as select * from (values (1, null, 'parent'), (2, 1, 'child')) t(id,parent_id,label)"
        )
        layer.conn.execute("create table orders as select 1 as id, 2 as item_id")
        assert layer.query(metrics=["orders.rows"], dimensions=["primary_item$parent_item.label"]).fetchall() == [
            ("parent", 1)
        ]


def test_adding_model_during_adjacency_rebuild_publishes_complete_graph():
    from concurrent.futures import ThreadPoolExecutor

    entered = threading.Event()
    release = threading.Event()
    adding = threading.Event()

    class PausedRelationships(list):
        def __iter__(self):
            entered.set()
            assert release.wait(timeout=5)
            return super().__iter__()

    graph = SemanticGraph()
    model = Model(
        name="orders",
        table="orders",
        relationships=[Relationship(name="items", type="many_to_one", foreign_key="item_id")],
    )
    model.relationships = PausedRelationships(model.relationships)
    graph.add_model(model)

    def add_items():
        items = Model(name="items", table="items", primary_key="id")
        adding.set()
        graph.add_model(items)

    with ThreadPoolExecutor(max_workers=2) as workers:
        rebuild = workers.submit(graph.build_adjacency)
        try:
            assert entered.wait(timeout=5)
            write = workers.submit(add_items)
            assert adding.wait(timeout=5)
            assert "items" not in graph.models
        finally:
            release.set()
        rebuild.result(timeout=5)
        write.result(timeout=5)
    assert graph.find_relationship_path("orders", "items")[0].to_columns == ["id"]


@pytest.mark.parametrize(
    "dialect,day,expected",
    [
        ("bigquery", "2025-01-06", True),
        ("bigquery", "2025-01-05", False),
        ("snowflake", "2025-01-06", False),
        ("snowflake", "2025-01-05", False),
        ("duckdb", "2025-01-06", True),
        ("duckdb", "2025-01-05", False),
    ],
)
def test_week_boundary_routing_agrees_with_explain(dialect, day, expected):
    with SemanticLayer(auto_register=False, use_preaggregations=True) as layer:
        model = Model(
            name="orders",
            table="orders",
            primary_key="id",
            dimensions=[Dimension(name="created", type="time", granularity="day")],
            metrics=[Metric(name="revenue", agg="sum", sql="amount")],
            pre_aggregations=[
                PreAggregation(name="weekly", measures=["revenue"], time_dimension="created", granularity="week")
            ],
        )
        layer.add_model(model)
        query = dict(metrics=["orders.revenue"], filters=[f"orders.created >= '{day}'"], dialect=dialect)
        sql = layer.compile(**query)
        plan = layer.explain(**query)
        assert ("orders_preagg_weekly" in sql) is expected
        assert plan.used_preaggregation is expected
        if dialect == "duckdb":
            layer.conn.execute(
                "create table orders as select * from (values (1,date '2025-01-05',2),(2,date '2025-01-06',5)) t(id,created,amount)"
            )
            layer.conn.execute(
                "create table orders_preagg_weekly as " + model.pre_aggregations[0].generate_materialization_sql(model)
            )
            assert layer.conn.execute(sql).fetchall() == [(5 if expected else 7,)]


@pytest.mark.parametrize(
    "interval,minutes",
    [("0.5 hours", 30), ("1.5 hours", 90), ("1 hour 15 minutes", 75), ("90 seconds", None), ("1 month", None)],
)
def test_bigquery_materialized_view_exact_refresh_minutes(interval, minutes):
    statements = []

    class CaptureDDL:
        def execute(self, sql):
            statements.append(sql)

    rollup = PreAggregation(name="daily", refresh_key=RefreshKey(every=interval))

    def refresh():
        return rollup.refresh(
            CaptureDDL(), "select count(*) as n from orders", "daily", mode="engine", dialect="bigquery"
        )

    if minutes is None:
        with pytest.raises(ValueError, match="refresh_key.every"):
            refresh()
        assert not statements
    else:
        refresh()
        assert len(statements) == 1
        assert f"refresh_interval_minutes = {minutes}\n" in statements[0]


@pytest.mark.parametrize(
    "column,expected", [("created_at_day", "CREATED_AT_DAY"), ('"CreatedAt_day"', "CreatedAt_day")]
)
def test_snowflake_refresh_preserves_column_case(column, expected):
    statements = []

    class CaptureSQL:
        def execute(self, sql):
            statements.append(sql)
            return self

        def fetchone(self):
            return (1,)

    PreAggregation(name="daily").refresh(
        CaptureSQL(), f"select 2 as {column}", "daily", mode="incremental", watermark_column=column, dialect="snowflake"
    )
    assert statements[-1] == f'SELECT MAX("{expected}") FROM daily'
