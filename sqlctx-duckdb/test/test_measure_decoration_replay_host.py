"""A call's filter and ordering must agree across all its aggregate inputs."""

import pytest
from test_catalog_host import execute

SETUP = """
    create table facts(id integer, amount integer);
    insert into facts values (1, 10), (2, 20), (3, 60);
    create sequence choice;
    create macro choose(k) as nextval('choice') <= k;
    create view sales as select id, sum(amount) as measure revenue, count(*) as measure n,
        sum(amount)/count(*) as measure average_sale, revenue/n as measure mean_sale,
        revenue/(n at(all)) as measure shifted, first(amount)-last(amount) as measure delta
    from facts;
"""


@pytest.fixture(scope="module", autouse=True)
def native_decorations():
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2."):
        pytest.skip("Native measure decorations require DuckDB 2")


@pytest.mark.parametrize(
    "expression",
    [
        "aggregate(average_sale) filter(where nextval('choice') <= 2)",
        "aggregate(mean_sale) filter(where choose(id))",
        "aggregate(shifted) filter(where choose(id))",
        "aggregate(shifted) filter(where choose(id)) over()",
        "aggregate(delta order by nextval('choice'))",
        "aggregate(delta order by nextval('choice')) over()",
    ],
)
def test_reject_repeated_volatile_decorations(expression):
    execute(f"select {expression} from sales;", setup=SETUP, error="Cannot repeat a volatile AGGREGATE")


@pytest.mark.parametrize(
    "projection", ["aggregate(revenue), count(*)", "id, aggregate(revenue)", "aggregate(revenue), aggregate(n)"]
)
def test_visible_predicate_cannot_choose_different_rows(projection):
    execute(f"select {projection} from sales where choose(2);", setup=SETUP, error="volatile AGGREGATE")


def test_single_scan_and_reset_context_preserve_volatile_where():
    rows = execute(
        """
        select aggregate(revenue)::bigint as total from sales where choose(2);
        select (aggregate(revenue) at (all))::bigint as total, count(*) as n from sales where choose(5);
        select currval('choice') as calls;
        """,
        setup=SETUP,
    )
    assert rows == [[{"total": 30}], [{"total": 90, "n": 2}], [{"calls": 6}]]


def test_decorated_sibling_formula():
    execute(
        """
        create view decorated as select id, sum(amount) as measure revenue, count(*) as measure n,
            aggregate(revenue/n) filter(where choose(id)) as measure sampled from facts;
        select aggregate(sampled) from decorated;
        """,
        setup=SETUP,
        error="Cannot repeat a volatile AGGREGATE",
    )


def test_single_evaluation_and_repeatable_decorations():
    results = execute(
        """
        create macro selected(k) as k < 3;
        select aggregate(average_sale) filter(where selected(id)) as average_sale,
            aggregate(mean_sale) filter(where exists (select 1 where id < 3)) as mean_sale from sales;
        select aggregate(revenue) filter(where nextval('choice') <= 2)::bigint as revenue from sales;
        select distinct aggregate(average_sale) filter(where nextval('choice') <= 5) over() as average_sale from sales;
        select currval('choice') as calls;
        """,
        setup=SETUP,
    )
    assert results == [
        [{"average_sale": 15, "mean_sale": 15}],
        [{"revenue": 30}],
        [{"average_sale": 15}],
        [{"calls": 6}],
    ]
