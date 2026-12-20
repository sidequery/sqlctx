"""Exercise aggregate-state operands in the caller's scope."""

import pytest
from test_catalog_host import execute

SETUP = """
    create table facts(region varchar, amount integer);
    insert into facts values ('a', 10), ('a', 20), ('b', 60);
    create view sales as select region, sum(amount) as measure revenue,
        sum(amount) / count(*) as measure average_sale from facts;
"""


@pytest.fixture(scope="module", autouse=True)
def native_states():
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2."):
        pytest.skip("Exported measure states require DuckDB 2")


@pytest.mark.parametrize(("outer", "inner"), [("sqlctx", "yardstick"), ("yardstick", "sqlctx")])
def test_scalar_state_operands(outer, inner):
    results = execute(
        f"""
        select {outer}_finalize((select sum(amount) export_state from facts))::bigint as total;
        select {outer}_finalize({inner}_state('s0 + 1', struct_pack(
            s0 := (select sum(amount) export_state from facts))))::bigint as adjusted;
        select {outer}_finalize({inner}_combine(
            (select aggregate(average_sale) export_state from sales where region='a'),
            (select aggregate(average_sale) export_state from sales where region='b'))) as average_sale;
        select {outer}_finalize(coalesce(
            (select aggregate(average_sale) export_state from sales limit 0),
            (select aggregate(average_sale) export_state from sales))) as fallback;
        select r.region, {outer}_finalize((select aggregate(revenue) export_state
            from sales where sales.region = r.region))::bigint as total
        from (values ('a'), ('b')) r(region) order by 1;
        """,
        setup=SETUP,
    )
    assert results == [
        [{"total": 90}],
        [{"adjusted": 91}],
        [{"average_sale": 30}],
        [{"fallback": 30}],
        [{"region": "a", "total": 30}, {"region": "b", "total": 60}],
    ]


def test_composite_state_choice_is_evaluated_once():
    results = execute(
        """
        with states as (
            select aggregate(average_sale) filter(where region='a') export_state as a,
                   aggregate(average_sale) filter(where region='b') export_state as b from sales
        )
        select sqlctx_finalize(if(nextval('choice') % 2 = 1, a, b)) as average_sale from states;
        select currval('choice') as calls;
        """,
        setup=SETUP + "create sequence choice;",
    )
    assert results == [[{"average_sale": 15}], [{"calls": 1}]]


def test_state_formula_writes_belong_to_the_executing_statement():
    results = execute(
        """
        select sqlctx_finalize(yardstick_state('s0 + nextval(''choice'')',
            struct_pack(s0 := sum(amount) export_state)))::bigint as adjusted from facts;
        select currval('choice') as calls;
        """,
        setup=SETUP + "create sequence choice;",
    )
    assert results == [[{"adjusted": 91}], [{"calls": 1}]]
