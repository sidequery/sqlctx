"""A SELECT can only recompute a measure from a visible relation."""

import pytest
from test_catalog_host import execute

FACTS = """
create table raw_amounts as select 7 as amount;
create view sales as select sum(amount) as measure revenue from raw_amounts;
"""


@pytest.fixture(params=["", "set yardstick_definition_table='memory.main.definitions';"], ids=["local", "shared"])
def setup(request):
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2."):
        pytest.skip("Native measure parsing requires DuckDB 2")
    return request.param + FACTS


def test_cte_shadows_catalog_measure(setup):
    execute(
        "with sales as (select 99 as amount) select aggregate(revenue) from sales;",
        setup=setup,
        error="not exposed by CTE",
    )
    (rows,) = execute(
        "with sales as (select 99 as amount) select aggregate(revenue)::bigint as total from main.sales;",
        setup=setup,
    )
    assert rows == [{"total": 7}]


def test_derived_alias_cannot_import_catalog_measure(setup):
    rows, values = execute(
        """
        select aggregate(sales.revenue)::bigint as total from (select 99 as revenue) sales;
        select aggregate(revenue)::bigint as total from (values (99)) sales(revenue);
        """,
        setup=setup,
    )
    assert rows == values == [{"total": 99}]


def test_missing_relation_cannot_import_catalog_measure(setup):
    execute(
        "select aggregate(sales.revenue) from raw_amounts;",
        setup=setup,
        error="not found",
    )
