"""Names in the caller's session must not redirect shared view lookups."""

import pytest
from test_catalog_host import execute

SETUP = """
    create table facts as select * from (values (1, 10), (2, 20)) t(id, amount);
    set yardstick_definition_table = 'memory.main.definitions';
    create view sales as select id, sum(amount) as measure revenue from facts;
"""


@pytest.fixture
def native_store():
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2."):
        pytest.skip("Shared native measure resolution requires DuckDB 2")
    return SETUP


@pytest.mark.parametrize(
    ("source", "expr", "dependency"),
    [
        ("staging", "amount", "table staging"),
        ("query_table('staging')", "amount", "table staging"),
        ("facts", "scale(amount)", "macro scale"),
    ],
)
def test_prepared_shared_view_rejects_temp_inputs(native_store, source, expr, dependency):
    execute(
        f"""
        create temp table staging as from facts;
        create temp macro scale(x) as x * 2;
        prepare stmt as create view report as select sum({expr}) as measure revenue from {source};
        execute stmt;
        """,
        setup=native_store,
        error=f"A persistent Yardstick definition cannot reference temporary {dependency}",
    )


def test_prepared_shared_view_pins_macro_and_rechecks_store(native_store):
    rows = execute(
        """
        create macro scale(x) as x * 2;
        prepare stmt as create view report as select sum(scale(amount)) as measure revenue from facts;
        set yardstick_definition_table = 'memory.main.other_definitions';
        execute stmt;
        create temp macro scale(x) as x * 10;
        select aggregate(revenue)::int as n from report;
        select view_name from definitions where view_name <> '';
        select view_name from other_definitions where view_name <> '';
        """,
        setup=native_store,
    )
    assert rows == [[{"n": 60}], [{"view_name": "sales"}], [{"view_name": "report"}]]


def test_shared_store_scan_uses_builtin_lower():
    rows = execute(
        """
        create macro lower(x, y) as least(x, y);
        select aggregate(revenue)::int as n from sales;
        drop view sales;
        select count(*) as n from definitions where view_name <> '';
        """,
        setup=SETUP,
    )
    assert rows == [[{"n": 30}], [{"n": 0}]]


@pytest.mark.parametrize(
    ("shadow", "expected"),
    [
        ("select 101 as id, 999 as revenue", 999),
        ("select id + 100 as id, sum(amount * 10) as measure revenue from facts", 300),
    ],
    ids=["ordinary", "measure"],
)
def test_shared_main_under_temp_shadow(native_store, shadow, expected):
    rows = execute(
        f"""
        prepare total as select aggregate(revenue)::int as n from main.sales;
        create temp view sales(id, revenue) as {shadow};
        select aggregate(revenue)::int as n from sales;
        select id from main.sales order by id;
        select aggregate(revenue)::int as n from main.sales;
        execute total;
        select * from sqlctx_query('select aggregate(revenue)::int as n from main.sales');
        create view doubled as select id, revenue * 2 as measure twice from main.sales;
        select aggregate(twice)::int as n from doubled;
        drop view main.sales;
        select view_name from definitions where view_name <> '';
        select aggregate(revenue)::int as n from sales;
        """,
        setup=native_store,
    )
    assert rows == [
        [{"n": expected}],
        [{"id": 1}, {"id": 2}],
        [{"n": 30}],
        [{"n": 30}],
        [{"n": 30}],
        [{"n": 60}],
        [{"view_name": "doubled"}],
        [{"n": expected}],
    ]
