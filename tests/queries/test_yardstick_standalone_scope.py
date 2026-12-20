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
