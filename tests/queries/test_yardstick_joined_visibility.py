import duckdb
import pytest

from sqlctx import SemanticLayer
from sqlctx.adapters.yardstick import YardstickAdapter
from tests.engine_helpers import _use_rust
from tests.queries.yardstick_replay_runtime import replay_runtime


@pytest.fixture
def context_runtime():
    with SemanticLayer(connection="duckdb:///:memory:") as layer:
        runtime = replay_runtime(layer, YardstickAdapter())
        runtime.execute(
            "CREATE TABLE t(y INTEGER, x INTEGER); INSERT INTO t VALUES (1, 10), (2, 20); "
            "CREATE VIEW v AS SELECT y, SUM(x) AS MEASURE m FROM t; "
            "CREATE VIEW p AS SELECT y+1 AS z, SUM(x) AS MEASURE m FROM t"
        )
        yield runtime


def test_at_where_uses_the_projected_dimension(context_runtime):
    assert context_runtime.execute("SELECT AGGREGATE(m) AT (WHERE z=2) FROM p") == [(10,)]
    assert context_runtime.execute("SELECT z, AGGREGATE(m) AT (WHERE z=CURRENT z-1) FROM p GROUP BY z ORDER BY z") == [
        (2, None),
        (3, 10),
    ]
    assert context_runtime.execute("SELECT z, AGGREGATE(m) AT (SET z=z-1) FROM p GROUP BY z ORDER BY z") == [
        (2, None),
        (3, 10),
    ]


def test_at_restricts_grouped_output_before_recomputing_its_facts(context_runtime):
    context_runtime.execute(
        "INSERT INTO t VALUES (2, 15); "
        "CREATE VIEW grouped_v AS SELECT y, MAX(x) AS peak, SUM(x) AS MEASURE m FROM t GROUP BY y"
    )
    assert context_runtime.execute(
        "SELECT AGGREGATE(m) AT (SET peak=20), AGGREGATE(m) AT (WHERE peak=20) FROM grouped_v"
    ) == [(35, 35)]


def test_at_where_leaves_nested_columns_in_their_scope(context_runtime):
    assert context_runtime.execute("SELECT AGGREGATE(m) AT (WHERE y=(SELECT MAX(y) FROM t)) FROM v") == [(20,)]


def test_joined_group_by_alias_uses_the_projected_expression(context_runtime):
    assert context_runtime.execute(
        "SELECT y+1 AS shifted, AGGREGATE(m) FROM v JOIN (VALUES (1), (2)) d(id) ON d.id=v.y "
        "GROUP BY shifted ORDER BY 1"
    ) == [(2, 10), (3, 20)]


def test_physical_fields_cannot_be_mistaken_for_generated_columns(context_runtime):
    context_runtime.execute(
        "CREATE TABLE named AS SELECT y AS __ysagg_0, 99 AS __ys_fact, x FROM t; "
        "CREATE VIEW named_v AS SELECT *, SUM(x) AS MEASURE m FROM named"
    )
    assert context_runtime.execute(
        "SELECT __ysagg_0, AGGREGATE(m) FROM named_v JOIN (VALUES (1), (2)) d(id) "
        "ON __ysagg_0=d.id GROUP BY __ysagg_0 ORDER BY 1"
    ) == [(1, 10), (2, 20)]


@pytest.mark.parametrize("argument", ["m", "AGGREGATE(m)"])
def test_cannot_reaggregate_a_measure_over_source_rows(context_runtime, argument):
    with pytest.raises(duckdb.BinderException, match="Cannot safely reaggregate measure"):
        context_runtime.execute(f"SELECT SUM({argument}) FROM v")


def test_aggregate_over_grouped_subquery(context_runtime):
    assert context_runtime.execute("SELECT SUM(m) FROM (SELECT y, AGGREGATE(m) AS m FROM v GROUP BY y)") == [(30,)]


def test_measure_alias_can_be_a_complete_projection(context_runtime):
    assert context_runtime.execute("SELECT y, AGGREGATE(m) AS total, total FROM v GROUP BY y ORDER BY y") == [
        (1, 10, 10),
        (2, 20, 20),
    ]


def test_subtotal_has_no_current_projected_expression(context_runtime):
    assert context_runtime.execute(
        "SELECT ABS(z), AGGREGATE(m) AT (WHERE z=CURRENT ABS(z)) FROM p GROUP BY ROLLUP(ABS(z)) ORDER BY 1 NULLS LAST"
    ) == [(2, 10), (3, 20), (None, None)]


def test_current_checks_evaluated_range_bounds(context_runtime):
    assert context_runtime.execute(
        "SELECT AGGREGATE(m) AT (WHERE y BETWEEN 2 AND 1+1 SET y=CURRENT y-1), "
        "AGGREGATE(m) AT (WHERE y BETWEEN 1 AND 2 SET y=CURRENT y-1), "
        "AGGREGATE(m) AT (WHERE y BETWEEN 1 AND 3 AND y=2 SET y=CURRENT y-1) FROM v"
    ) == [(10, None, 10)]


def test_current_uses_projected_comparison_semantics():
    with SemanticLayer(connection="duckdb:///:memory:") as layer:
        runtime = replay_runtime(layer, YardstickAdapter())
        runtime.execute(
            "CREATE TABLE t(y INTEGER, r VARCHAR, x INTEGER); "
            "INSERT INTO t VALUES (16777215, 'N', 10), (16777216, 'n', 20), (16777217, 'S', 40); "
            "CREATE VIEW v AS SELECT y, r COLLATE nocase AS r, SUM(x) AS MEASURE m FROM t"
        )
        # Two adjacent integers compare equal to the FLOAT choice, only
        # one compares equal to the DOUBLE. 'n' and 'N' form one key.
        assert runtime.execute(
            "SELECT AGGREGATE(m) AT (SET y=16777216::FLOAT SET y=CURRENT y-1), "
            "AGGREGATE(m) AT (SET y=16777216::DOUBLE SET y=CURRENT y-1), "
            "AGGREGATE(m) AT (SET r IN ('n','N') SET r=CURRENT r) FROM v"
        ) == [(None, 10, 30)]


@pytest.mark.parametrize(
    ("key", "source", "first"),
    [
        ("y", "v l JOIN (VALUES (1), (2)) d(y) USING(y)", 1),
        ("d.id", "v l JOIN (VALUES (1), (2)) d(id) ON d.id=l.y", 1),
        ("z", "p", 2),
    ],
)
def test_visible_rollup_keeps_the_subtotal(context_runtime, key, source, first):
    assert context_runtime.execute(
        f"SELECT {key}, AGGREGATE(m) FROM {source} GROUP BY ROLLUP({key}) ORDER BY 1 NULLS LAST"
    ) == [(first, 10), (first + 1, 20), (None, 30)]


def test_current_uses_the_equivalent_join_key(context_runtime):
    assert context_runtime.execute(
        "SELECT d.id, AGGREGATE(m) AT (SET y=CURRENT y-1) "
        "FROM v l JOIN (VALUES (1), (2)) d(id) ON d.id=l.y GROUP BY d.id ORDER BY d.id"
    ) == [(1, None), (2, 10)]


@pytest.mark.parametrize("source_columns", ["*", "year, region, amount, s"])
def test_join_keeps_only_matching_facts_without_multiplying_duplicates(source_columns):
    layer = SemanticLayer(connection="duckdb:///:memory:")
    try:
        runtime = replay_runtime(layer, YardstickAdapter())
        # The physical column s also matches the source alias. A bare s in
        # DuckDB would bind to the column, not to the whole source row.
        runtime.execute(
            "CREATE TABLE sales(year INT, region VARCHAR, amount INT, s INT); "
            "INSERT INTO sales VALUES (2023,'North',10,1), (2023,'North',10,1), "
            "(2023,'South',20,1), (2024,'North',30,1), (2024,NULL,40,1), (2024,'East',5,1)"
        )
        runtime.execute(
            f"CREATE VIEW sales_v AS SELECT {source_columns}, COUNT(*) AS MEASURE tally, "
            "SUM(amount) AS MEASURE revenue FROM sales"
        )
        query = (
            "WITH thresholds AS (SELECT 'North' AS region, 8 AS cutoff UNION ALL "
            "SELECT 'North', 9) "
            "SELECT year, AGGREGATE(tally), AGGREGATE(revenue) FROM sales_v s "
            "JOIN (SELECT region, cutoff FROM thresholds) r "
            "ON r.region = s.region WHERE {predicate} GROUP BY year ORDER BY year"
        )
        # Only North survives the inner join. Equal-valued facts remain
        # distinct, but two matching thresholds cannot multiply either one.
        assert runtime.execute(query.format(predicate="amount > 7")) == [(2023, 2, 20), (2024, 1, 30)]
        assert runtime.execute(query.format(predicate="s.amount > r.cutoff")) == [(2023, 2, 20), (2024, 1, 30)]
    finally:
        layer.adapter.close()


@pytest.mark.parametrize("alias", ["_inner", "_INNER", "__ys_visible", "__ys_facts_0", "__ys_source_0"])
def test_single_source_grouping_keeps_caller_alias_distinct_from_generated_names(alias):
    with SemanticLayer(connection="duckdb:///:memory:") as layer:
        runtime = replay_runtime(layer, YardstickAdapter())
        runtime.execute(
            "CREATE TABLE facts(y INT, x INT); INSERT INTO facts VALUES (1,10),(2,20); "
            "CREATE VIEW v AS SELECT y, SUM(x) AS MEASURE n FROM facts"
        )
        assert runtime.execute(
            f"SELECT {alias}.y, AGGREGATE({alias}.n) FROM v {alias} GROUP BY {alias}.y ORDER BY 1"
        ) == [(1, 10), (2, 20)]


def test_projected_measures_share_one_fact_scan():
    with SemanticLayer(connection="duckdb:///:memory:") as layer:
        runtime = replay_runtime(layer, YardstickAdapter())
        runtime.execute(
            "CREATE SEQUENCE fact_seq; CREATE TABLE raw_facts(y INT); "
            "INSERT INTO raw_facts VALUES (1), (2), (3); "
            "CREATE VIEW numbered_v AS SELECT y, SUM(x) AS MEASURE total "
            "FROM (SELECT y, nextval('fact_seq') AS x FROM raw_facts) t ORDER BY y LIMIT 2"
        )
        # The view's row selection precedes ALL. Both measures must see
        # the same two facts even when the source values change on rescan.
        [(count, visible, full)] = runtime.execute(
            "SELECT COUNT(*), AGGREGATE(total), AGGREGATE(total) AT (ALL) FROM numbered_v"
        )
        assert count == 2
        assert visible == full
        assert runtime.execute("SELECT nextval('fact_seq')") == [(4,)]


@pytest.mark.parametrize("join,expected", [("left join", (1, 0)), ("join", (0, 0))])
def test_unmatched_join_does_not_expose_a_real_null_fact(join, expected):
    with SemanticLayer(connection="duckdb:///:memory:") as layer:
        runtime = replay_runtime(layer, YardstickAdapter())
        runtime.execute(
            "CREATE TABLE facts(y INT); INSERT INTO facts VALUES (NULL), (NULL), (2); "
            "CREATE VIEW fact_v AS SELECT y, COUNT(*) AS MEASURE n FROM facts"
        )
        assert runtime.execute(f"SELECT COUNT(*), AGGREGATE(n) FROM (VALUES (1)) d(k) {join} fact_v s ON d.k=s.y") == [
            expected
        ]


def test_joined_grouping_does_not_assign_a_right_hand_column_to_the_measure_source():
    layer = SemanticLayer(connection="duckdb:///:memory:")
    try:
        runtime = replay_runtime(layer, YardstickAdapter())
        runtime.execute(
            "CREATE TABLE raw_sales(region VARCHAR, amount INT); "
            "INSERT INTO raw_sales VALUES ('North',10), ('North',11), ('South',20); "
            "CREATE VIEW raw_sales_v AS SELECT *, COUNT(*) AS MEASURE tally FROM raw_sales"
        )
        assert runtime.execute(
            "SELECT report_year, AGGREGATE(tally) FROM raw_sales_v s "
            "JOIN (SELECT 2026 AS report_year, 'North' AS region) r ON r.region = s.region "
            "WHERE s.amount > 0 GROUP BY report_year"
        ) == [(2026, 2)]
    finally:
        layer.adapter.close()


@pytest.mark.parametrize(
    ("year", "join", "where", "expected"),
    [
        ("y", "JOIN (VALUES (2024,'N')) allowed(y,r) USING(y,r)", "y=2024", 10),
        ("s.y", "JOIN (VALUES (2024,'N')) allowed(y,r) ON s.y=allowed.y AND s.r=allowed.r", "s.y=2024", 10),
        ("y", "JOIN (VALUES ('N',1),('N',1),('S',0)) allowed(r,keep) USING(r)", "y=2024 AND keep=1", 10),
    ],
)
def test_joined_visible_set_releases_year_and_preserves_region(year, join, where, expected):
    layer = SemanticLayer(connection="duckdb:///:memory:")
    try:
        runtime = replay_runtime(layer, YardstickAdapter())
        runtime.execute(
            "CREATE TABLE sales(y INT, r VARCHAR, amount INT); "
            "INSERT INTO sales VALUES (2023,'N',10), (2023,'S',20), (2024,'N',40), (2024,'S',80); "
            "CREATE VIEW sales_v AS SELECT y, r, SUM(amount) AS MEASURE revenue FROM sales"
        )
        assert runtime.execute(
            f"SELECT {year}, AGGREGATE(revenue) AT (VISIBLE SET y=y-1) FROM sales_v s {join} WHERE {where}"
        ) == [(2024, expected)]
    finally:
        layer.adapter.close()


def test_using_key_owned_by_physical_table_before_measure_view(context_runtime):
    context_runtime.execute(
        "create table join_keys(y int); insert into join_keys values (1), (1), (3); "
        "create view join_metrics as select y, sum(x) as measure m, count(*) as measure n from t"
    )
    # The physical table has no declared model schema. Its duplicated key
    # multiplies joined rows, but each defining fact contributes only once.
    assert context_runtime.execute(
        "select y, count(*), aggregate(v.m) from join_keys d join join_metrics v using(y) group by y"
    ) == [(1, 2, 10)]
    assert context_runtime.execute(
        "select y, count(*), aggregate(v.m), aggregate(v.n) from join_keys d "
        "full join join_metrics v using(y) group by y order by y"
    ) == [(1, 2, 10, 1), (2, 1, 20, 1), (3, 1, None, 0)]


def test_using_key_inferred_from_intermediate_physical_relation():
    with SemanticLayer(fallback=not _use_rust()) as layer:
        runtime = replay_runtime(layer, YardstickAdapter())
        runtime.execute(
            "create table join_keys(y int); insert into join_keys values (1), (3); "
            "create table facts(y int, x int); insert into facts values (1, 10), (2, 20); "
            "create view join_metrics as select y, sum(x) as measure m from facts"
        )
        assert runtime.execute(
            "select y, aggregate(v.m) from (values (0)) a(i) cross join join_keys d "
            "join join_metrics v using(y) group by y"
        ) == [(1, 10)]
