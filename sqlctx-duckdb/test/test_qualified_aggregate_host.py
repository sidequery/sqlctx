"""Qualified aggregate functions retain DuckDB's ordinary macro semantics."""

import pytest
from test_catalog_host import execute

FACTS = """
create table facts as select * from (values (1, 10), (2, 20)) t(id, amount);
create schema custom;
create macro custom.aggregate(x) as x + 99;
"""


@pytest.mark.parametrize(
    "function", ["custom.aggregate", "memory.custom.aggregate", '"custom"."aggregate"', "main.aggregate"]
)
def test_qualified_macro_preserves_rows(function):
    (rows,) = execute(
        f"select {function}(id) as n from facts order by n;",
        setup=FACTS + "create macro main.aggregate(x) as x + 99;",
    )
    assert rows == [{"n": 100}, {"n": 101}]


@pytest.mark.parametrize("store", ["", "set yardstick_definition_table='memory.main.definitions';"])
def test_qualified_macro_and_unqualified_measure_in_one_projection(store):
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2."):
        pytest.skip("Native measure parsing requires DuckDB 2")
    setup = FACTS + store + "create view items as select id, sum(amount) as measure revenue from facts;"
    rows, nested = execute(
        """
        select custom.aggregate(id) as n, (aggregate(revenue) at (all))::bigint as total
        from items group by id order by id;
        select custom.aggregate(aggregate(revenue))::bigint as n from items;
        """,
        setup=setup,
    )
    assert rows == [{"n": 100, "total": 30}, {"n": 101, "total": 30}]
    assert nested == [{"n": 129}]
