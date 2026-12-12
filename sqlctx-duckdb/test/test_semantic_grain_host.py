"""DuckDB predicates and local aliases must not change the aggregate grain."""

import pytest
from test_catalog_host import execute

SALES = """
create table facts(id integer, region varchar, amount integer);
insert into facts values (1, 'east', 80), (2, 'west', 10), (3, 'west', 30);
create table allowed_regions(r varchar);
insert into allowed_regions values ('east'), ('west');
model sales from facts (
    primary key(id)
    region
    sum(amount) as revenue
    avg(amount) as aov
);
"""


@pytest.mark.parametrize(
    ("predicate", "expected"),
    [
        ("s.region in (select r from allowed_regions)", 120),
        ("s.region in (select r from allowed_regions where r = 'east')", 80),
        ("s.region = (select max(r) from allowed_regions)", 40),
        ("exists (select 1 from (values ('east')) s(region) where s.region = 'east')", 120),
        ("exists (select 1 from allowed_regions s where s.r = 'east')", 120),
        ("exists (select 1 from allowed_regions s where exists (select 1 where s.r = 'east'))", 120),
    ],
)
def test_predicate_subquery_preserves_grand_total(predicate, expected):
    rows = execute(f"select s.revenue::bigint as total from semantic.sales s where {predicate};", setup=SALES)
    assert rows == [[{"total": expected}]]


def test_correlated_filter_cannot_add_a_grouping_key():
    source = "from semantic.sales s where exists (select 1 from allowed_regions a where a.r = s.region)"
    execute(f"select s.revenue {source};", setup=SALES, error="without changing the query grain")
    rows = execute(f"select s.region, s.revenue::bigint as total {source} order by s.region;", setup=SALES)
    assert rows == [[{"region": "east", "total": 80}, {"region": "west", "total": 40}]]


def test_pushed_filter_uses_caller_ctes_temporary_tables_and_nested_semantic_grains():
    rows = execute(
        """
        with allowed_regions as (select 'east' as r)
        select revenue::bigint as total from semantic.sales where region in (select r from allowed_regions);
        create temp table allowed_regions as select 'west' as r;
        select revenue::bigint as total from semantic.sales where region in (select r from allowed_regions);
        select revenue::bigint as total from semantic.sales
        where region in (select t.region from semantic.sales t where t.revenue > 60);
        select s.region, s.revenue::bigint as total from semantic.sales s
        where s.region in (select r from allowed_regions where r = s.region);
        """,
        setup=SALES,
    )
    assert rows == [[{"total": 80}], [{"total": 40}], [{"total": 80}], [{"region": "west", "total": 40}]]


def test_mixed_join_predicate_preserves_column_ownership():
    source = "from semantic.sales s cross join (values ('east')) p(region)"
    execute(f"select s.revenue {source} where region = 'west';", setup=SALES, error="ambiguous")
    rows = execute(
        f"""
        select s.revenue::bigint as total {source} where s.region = 'west';
        select s.revenue::bigint as total {source} where p.region = 'east';
        select s.revenue::bigint as total from semantic.sales s cross join allowed_regions
        where region = 'west' and r = 'west';
        """,
        setup=SALES,
    )
    assert rows == [[{"total": 40}], [{"total": 120}], [{"total": 40}]]


@pytest.mark.parametrize(
    "projection",
    ["count(region), regr_avgx(1, aov)", "region, sum(aov) over ()", "region, avg(aov) over (partition by 1)"],
)
def test_non_composable_reaggregation_cannot_reduce_grain(projection):
    execute(f"select {projection} from semantic.sales;", setup=SALES, error="re-aggregates metric")


def test_window_grain_uses_partition_keys_and_aggregate_composition():
    rows = execute(
        """
        select region, avg(aov) over (partition by region) as regional,
               (sum(revenue) over ())::bigint as total
        from semantic.sales order by region;
        """,
        setup=SALES,
    )
    assert rows == [
        [{"region": "east", "regional": 80, "total": 120}, {"region": "west", "regional": 20, "total": 120}]
    ]
