"""Regression coverage for the file adapter and standalone measure rewriters."""

import pytest

from sqlctx import SemanticLayer
from sqlctx.loaders import load_from_directory


@pytest.fixture
def measure_layer(tmp_path):
    with SemanticLayer(connection="duckdb:///:memory:") as layer:
        layer.adapter.execute("create table f as select * from (values (1,10),(2,20),(3,30)) f(y,x)")

        def load(declaration="select y, sum(x) as measure m from f"):
            (tmp_path / "measures.sql").write_text(f"create view v as {declaration}")
            load_from_directory(layer, tmp_path)
            return layer

        yield load


@pytest.mark.parametrize("key", ["id", "d.id"])
@pytest.mark.parametrize("predicate", ["id=y", "d.id=v.y"])
def test_qualifying_equivalent_keys_does_not_change_grain(measure_layer, key, predicate):
    layer = measure_layer()
    assert layer.sql(
        f"select {key}, aggregate(m) from v join (values (1),(2),(2)) d(id) on {predicate} group by {key} order by 1"
    ).fetchall() == [(1, 10), (2, 20)]


def test_natural_join_uses_only_public_keys(measure_layer):
    layer = measure_layer()
    assert layer.sql(
        "select y, aggregate(m) from v natural join (values (1,0),(2,0)) d(y,x) group by y order by y"
    ).fetchall() == [(1, 10), (2, 20)]


def test_joined_wildcard_does_not_claim_foreign_fields(measure_layer):
    layer = measure_layer("select *, sum(x) as measure m from f")
    layer.adapter.execute("create table d as select * from (values (1,'a'),(2,'b')) d(y,r)")
    assert layer.sql("select r, aggregate(m) from v a join d on d.y=a.y group by r order by r").fetchall() == [
        ("a", 30),
        ("b", 30),
    ]


@pytest.mark.parametrize("grouping", ["rollup(g)", "rollup(1)", "grouping sets ((g),())", "cube(1)"])
def test_grouping_sets_resolve_projection_alias_and_ordinal(measure_layer, grouping):
    layer = measure_layer()
    assert layer.sql(f"select y+1 as g, aggregate(m) from v group by {grouping} order by g nulls last").fetchall() == [
        (2, 10),
        (3, 20),
        (4, 30),
        (None, 60),
    ]


def test_filter_disjunction_cannot_admit_an_unmatched_fact(measure_layer):
    layer = measure_layer("select y, sum(x) filter(where y=1 or y=2) as measure m from f")
    assert layer.sql("select aggregate(m) from v join (values (3)) d(id) on d.id=v.y").fetchall() == [(None,)]
    assert layer.sql("select y, aggregate(m) from v group by y order by y").fetchall() == [(1, 10), (2, 20), (3, None)]


def test_formula_leaves_keep_their_own_scope(measure_layer):
    layer = measure_layer(
        "select y, sum(x) as measure m, m at(all)+(select m from (values (5)) t(m)) as measure nested, "
        "m at(all)+sum(x) as measure combined from f"
    )
    assert layer.sql("select aggregate(nested) from v").fetchall() == [(65,)]
    assert layer.sql(
        "select y, aggregate(combined) from v join (values (1),(1),(2)) d(id) on d.id=v.y group by y order by y"
    ).fetchall() == [(1, 70), (2, 80)]


def test_renamed_shifted_formula_keeps_nested_and_qualified_inputs(tmp_path):
    (tmp_path / "measures.sql").write_text(
        "create view v(yr,total,combined) as select f.y, sum(f.x) as measure m, "
        "m at(all) + sum(m) + sum(d.x) + (select m from other) as measure result "
        "from f join (values(1,4),(2,5)) d(y,x) on d.y=f.y"
    )
    with SemanticLayer(connection="duckdb:///:memory:") as layer:
        layer.adapter.execute("create table f as select * from (values (1,10,1),(2,20,2)) f(y,x,m)")
        layer.adapter.execute("create table other as select 7 as m")
        load_from_directory(layer, tmp_path)
        assert layer.sql("select yr, aggregate(combined) from v group by yr order by yr").fetchall() == [
            (1, 42),
            (2, 44),
        ]


def test_quoted_and_parenthesized_shifted_reference(measure_layer):
    layer = measure_layer('select y, sum(x) as measure "Net Sales", ("Net Sales") at(all) as measure total from f')
    assert layer.sql('select aggregate(total), "Net Sales" at(all) from v group by y').fetchall() == [(60, 60)] * 3


def test_distinct_combines_input_groups_before_limit(measure_layer):
    layer = measure_layer(
        "select distinct y%2 as parity, sum(x) as measure m from f group by y order by parity desc limit 1"
    )
    assert layer.sql("select parity, count(*), aggregate(m) from v group by parity").fetchall() == [(1, 1, 40)]


@pytest.mark.parametrize("group", ["2", "rollup(2)", "grouping sets ((2), ())"])
def test_imported_group_ordinal_uses_declared_projection(measure_layer, group):
    layer = measure_layer(f"select sum(x) as measure m, y from f group by {group}")
    expected = [(1, 10), (2, 20), (3, 30)]
    if group != "2":
        expected.append((None, 60))
    assert layer.sql("select y, aggregate(m) from v group by y order by y nulls last").fetchall() == expected


@pytest.mark.parametrize("group", ["", "group by 2"])
def test_imported_order_ordinal_selects_the_intended_facts(measure_layer, group):
    layer = measure_layer(f"select sum(x) as measure m, -y as k from f {group} order by 2 limit 1")
    assert layer.sql("select k, aggregate(m) from v group by k").fetchall() == [(-3, 30)]


@pytest.mark.parametrize("ordering", ["m", "1"])
@pytest.mark.parametrize("distinct", ["", "distinct"])
def test_imported_measure_order_uses_the_group_value(measure_layer, ordering, distinct):
    layer = measure_layer(
        f"select {distinct} sum(x) as measure m, y from f group by y order by {ordering} desc limit 1"
    )
    layer.adapter.execute("insert into f values (1, 25)")
    assert layer.sql("select y, aggregate(m) from v group by y").fetchall() == [(1, 35)]


def test_imported_having_measure_alias_filters_whole_groups(measure_layer):
    layer = measure_layer("select y, sum(x) as measure m from f group by y having m > 10")
    assert layer.sql("select count(*), aggregate(m), aggregate(m) at(all) from v").fetchall() == [(2, 50, 50)]
    layer.adapter.execute("insert into f values (1, 1)")
    assert layer.sql("select count(*), aggregate(m) from v").fetchall() == [(3, 61)]


def test_imported_having_preserves_subquery_and_aggregate_input_names(measure_layer):
    layer = measure_layer(
        "select y, sum(x) as measure m, m + 5 as measure boosted from (select *, 1 as m from f) t "
        "group by y having boosted * 2 > (select m from (values (45)) a(m)) and sum(m) = 1"
    )
    assert layer.sql("select y, aggregate(m) from v group by y order by y").fetchall() == [(2, 20), (3, 30)]


def test_imported_having_without_group_uses_global_aggregate(measure_layer):
    layer = measure_layer("select sum(x) as measure m from f having m > 60")
    assert layer.sql("select count(*), aggregate(m) from v").fetchall() == [(0, None)]
    layer.adapter.execute("insert into f values (4, 1)")
    assert layer.sql("select count(*), aggregate(m) from v").fetchall() == [(1, 61)]


@pytest.mark.parametrize("projection", ["*", "v.*"])
def test_projected_star_does_not_expose_private_membership(measure_layer, projection):
    layer = measure_layer("select y%2 as parity, sum(x) as measure m from f")
    assert layer.sql(f"select {projection}, aggregate(m) from v group by all order by 1").fetchall() == [
        (0, 20),
        (1, 40),
    ]


def test_extract_and_distinct_from_do_not_trigger_join_replay_errors(measure_layer):
    from sqlctx.sql.yardstick_catalog import _references, _tokens

    # Single-table query with EXTRACT(... FROM ...) and a volatile SELECT expression
    # is not a join and must not be rejected by join replay validation.
    layer = measure_layer("select date '2025-01-01' + interval (y) day as dt, sum(x) as measure m from f")
    rows = layer.sql("select extract(year from dt) as yr, random() * 0, aggregate(m) from v group by 1").fetchall()
    assert rows == [(2025, 0.0, 60)]

    _, relations, joined = _references(
        _tokens("select extract(year from dt), aggregate(m) from v where dt is distinct from date '2020-01-01'"),
        replay_only=True,
    )
    assert not joined
    assert relations == {"v"}

    functions, relations, joined = _references(
        _tokens("with c as (select random() as r, 1 as y) select aggregate(m) from v join c on v.y = c.y"),
        replay_only=True,
    )
    assert joined
    assert "random" in functions
    assert {"v", "c"}.issubset(relations)


def test_mixed_case_join_alias_releases_excluded_keys(measure_layer):
    layer = measure_layer("select y, sum(x) as measure m from f")
    rows = layer.sql(
        "select s.y, aggregate(s.m), aggregate(s.m) at (all y) "
        "from v as S join (values (1), (2)) d(id) on s.y = d.id "
        "group by s.y order by s.y"
    ).fetchall()
    assert rows == [(1, 10, 60), (2, 20, 60)]


def test_plain_aggregate_on_model_uses_structured_planner(request):
    from sqlctx import Dimension, Metric, Model, PreAggregation, Relationship, SemanticLayer

    engine = request.config.getoption("--test-engine")
    layer = SemanticLayer(engine=engine, fallback=False, use_preaggregations=True)
    try:
        layer.adapter.execute(
            """
            create table raw_customers(id int, tier varchar);
            insert into raw_customers values (1, 'pro'), (2, 'free');
            create table raw_orders(id int, customer_id int, region varchar, order_date date, status varchar, amount int);
            insert into raw_orders values
                (1, 1, 'W', date '2025-01-15', 'paid', 100),
                (2, 1, 'E', date '2025-01-20', 'void', 50),
                (3, 2, 'W', date '2025-02-05', 'paid', 70);
            create table orders_preagg_by_region as
                select 'W' as region, 999 as revenue_raw union all select 'E', 888;
            """
        )
        layer.add_model(
            Model(
                name="customers",
                table="raw_customers",
                primary_key="id",
                dimensions=[
                    Dimension(name="id", type="categorical"),
                    Dimension(name="tier", type="categorical"),
                ],
            )
        )
        layer.add_model(
            Model(
                name="orders",
                table="raw_orders",
                primary_key="id",
                dimensions=[
                    Dimension(name="id", type="categorical"),
                    Dimension(name="customer_id", type="categorical"),
                    Dimension(name="region", type="categorical"),
                    Dimension(name="order_date", type="time", granularity="day"),
                ],
                metrics=[Metric(name="revenue", agg="sum", sql="amount")],
                relationships=[
                    Relationship(name="customers", type="many_to_one", foreign_key="customer_id", primary_key="id")
                ],
                pre_aggregations=[
                    PreAggregation(name="by_region", measures=["revenue"], dimensions=["region"]),
                ],
            )
        )

        # Implicit relationship join (grouping + filtering on related model)
        by_tier = layer.sql(
            "select customers.tier, aggregate(orders.revenue) as rev from orders group by 1 order by 1"
        ).fetchall()
        assert by_tier == [("free", 70), ("pro", 150)]
        pro_only = layer.sql("select aggregate(revenue) as rev from orders where customers.tier = 'pro'").fetchall()
        assert pro_only == [(150,)]

        # Time grain suffix
        by_month = layer.sql(
            "select order_date__month, aggregate(revenue) as rev from orders group by 1 order by 1"
        ).fetchall()
        assert [(str(m)[:10], r) for m, r in by_month] == [("2025-01-01", 150), ("2025-02-01", 70)]

        # Pre-aggregation rollup routing (reads seeded rollup table values)
        rolled = layer.sql("select region, aggregate(revenue) as rev from orders group by 1 order by region").fetchall()
        assert rolled == [("E", 888), ("W", 999)]

        # AT modifier still stays on the Yardstick evaluation path over raw rows
        with_at = layer.sql(
            "select region, aggregate(revenue) as rev, aggregate(revenue) at (all) as total "
            "from orders group by 1 order by 1"
        ).fetchall()
        assert with_at == [("E", 50, 220), ("W", 170, 220)]

        # HAVING-only AGGREGATE stays on Yardstick and evaluates over raw rows
        having_ord = layer.sql(
            "select region from orders group by 1 having aggregate(revenue) > 100 order by region"
        ).fetchall()
        assert having_ord == [("W",)]

        # Windowed AGGREGATE(...) must NOT be unwrapped into SUM(revenue) OVER ()
        windowed = layer.sql(
            "select region, sum(aggregate(revenue)) over () as grand_total from orders group by region order by region"
        ).fetchall()
        assert windowed == [("E", 220), ("W", 220)]

        # GROUP BY ALL stays off the plain unwrap path and still produces valid results
        group_all = layer.sql(
            "select region, aggregate(revenue) as rev from orders group by all order by region"
        ).fetchall()
        assert group_all == [("E", 50), ("W", 170)]

        # CTE shadowing a model name must NOT hijack the plain MODEL unwrap or Yardstick path
        with pytest.raises(Exception, match="known semantic model"):
            layer.sql(
                "with orders as (select 'X' as region, 42 as revenue) "
                "select region, aggregate(revenue) as rev from orders group by 1"
            ).fetchall()
    finally:
        layer.adapter.close()


def test_yardstick_current_foreign_table_and_multiple_between(request):
    from sqlctx import Dimension, Metric, Model

    engine = request.config.getoption("--test-engine")
    layer = SemanticLayer(connection="duckdb:///:memory:", engine=engine, fallback=False)
    try:
        layer.adapter.execute(
            """
            create table sales_facts(yr int, grp int, amount int);
            insert into sales_facts values
                (2023, 1, 10),
                (2024, 1, 20),
                (2024, 2, 30),
                (2025, 1, 40);
            create table dim_years(yr int, grp int);
            insert into dim_years values (2024, 1), (2025, 1);
            """
        )
        layer.add_model(
            Model(
                name="sales_m",
                table="sales_facts",
                metadata={"yardstick": {"view_name": "sales_m"}},
                dimensions=[
                    Dimension(name="yr", type="categorical"),
                    Dimension(name="grp", type="categorical"),
                ],
                metrics=[Metric(name="rev", agg="sum", sql="amount")],
            )
        )

        # Multiple BETWEEN clauses whose intersection is a singleton prove CURRENT(yr)
        kissing = layer.sql(
            "select aggregate(rev) at (set yr = current(yr) - 1) as prev_rev "
            "from sales_m where yr between 2020 and 2024 and yr between 2024 and 2025"
        ).fetchall()
        assert kissing == [(10,)]

        narrower_second = layer.sql(
            "select aggregate(rev) at (set yr = current(yr) - 1) as prev_rev "
            "from sales_m where yr between 2020 and 2025 and yr between 2024 and 2024"
        ).fetchall()
        assert narrower_second == [(10,)]

        # Foreign-table predicate (d.yr = 2024) must NOT prove CURRENT(s.yr) when s.yr is unconstrained
        foreign = layer.sql(
            "select aggregate(s.rev) at (all grp set yr = current(yr)) as scoped "
            "from sales_m s join dim_years d on s.grp = d.grp where d.yr = 2024"
        ).fetchall()
        assert foreign == [(None,)]
    finally:
        layer.adapter.close()


def test_yardstick_catalog_nested_subquery_volatile_join_rejected():
    from sqlctx import Dimension, Metric, Model
    from sqlctx.sql.yardstick_catalog import validate_join_replay

    layer = SemanticLayer(connection="duckdb:///:memory:")
    try:
        layer.adapter.execute(
            """
            create table facts(id int, amount int);
            insert into facts values (1, 10);
            create view volatile_v as select id, random() as r from facts;
            """
        )
        layer.add_model(
            Model(
                name="m",
                table="facts",
                metadata={"yardstick": {"view_name": "m"}},
                dimensions=[Dimension(name="id", type="categorical")],
                metrics=[Metric(name="rev", agg="sum", sql="amount")],
            )
        )
        with pytest.raises(Exception, match="volatile|random"):
            validate_join_replay(
                layer.adapter,
                layer.graph,
                "select (select aggregate(m.rev) from m join volatile_v v on m.id = v.id) as x",
            )
    finally:
        layer.adapter.close()
