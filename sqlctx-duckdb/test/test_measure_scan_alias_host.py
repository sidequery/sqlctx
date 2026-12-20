"""Measure recomputation must keep caller and candidate bindings distinct."""

import pytest
from test_catalog_host import execute

SETUP = """
    create table facts(id integer, region varchar, amount double);
    insert into facts values (1, 'a', 10), (2, 'a', 20), (3, 'b', 40);
    create view sales as select id, region, sum(amount) as measure revenue from facts;
"""


@pytest.fixture(scope="module", autouse=True)
def native_measures():
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2."):
        pytest.skip("Native measure evaluation requires DuckDB 2")


@pytest.mark.parametrize("alias", ["_inner", '"_InNeR"'])
def test_grouped_measure_alias(alias):
    grouped, shifted, joined = execute(
        f"""
        select {alias}.region, revenue as declared, aggregate(revenue) as total,
               aggregate(revenue) at (visible) as visible_total,
               aggregate(revenue) filter(where {alias}.id = 2) as filtered
        from sales {alias} where {alias}.id > 1 group by 1 order by 1;
        select {alias}.id, aggregate(revenue) at (set id = id - 1) as prior
        from sales {alias} group by 1 order by 1;
        select {alias}.region, aggregate({alias}.revenue) as total, {alias}.revenue as declared
        from sales {alias} join sales _inner_ using(id) group by 1 order by 1;
        """,
        setup=SETUP,
    )
    assert grouped == [
        {"region": "a", "declared": 30, "total": 20, "visible_total": 20, "filtered": 20},
        {"region": "b", "declared": 40, "total": 40, "visible_total": 40, "filtered": None},
    ]
    assert shifted == [{"id": 1, "prior": None}, {"id": 2, "prior": 10}, {"id": 3, "prior": 20}]
    assert joined == [
        {"region": "a", "total": 30, "declared": 30},
        {"region": "b", "total": 40, "declared": 40},
    ]


def test_scan_alias_preserves_correlated_and_shadowed_filters():
    correlated, shadowed = execute(
        """
        select region, aggregate(revenue) as total from sales _inner
        where exists (select 1 from facts _inner_ where _inner_.id = _inner.id and _inner_.id = 1)
        group by 1;
        select region, aggregate(revenue) filter(
            where exists (select 1 from facts j where j.id = _inner.id and j.id = 1)
        ) as filtered, aggregate(revenue) as total from sales _inner
        where exists (select 1 from facts _inner where _inner.id = 1)
        group by 1 order by 1;
        """,
        setup=SETUP,
    )
    assert correlated == [{"region": "a", "total": 10}]
    assert shadowed == [{"region": "a", "filtered": 10, "total": 30}, {"region": "b", "filtered": None, "total": 40}]
