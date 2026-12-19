"""Check native measure results against the declared projection."""

import pytest
from test_catalog_host import execute


@pytest.fixture(scope="module", autouse=True)
def native_measures():
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2."):
        pytest.skip("Native measure evaluation requires DuckDB 2")


@pytest.mark.parametrize("name", ['"Ä"', '" K "', '"""K"""'])
def test_projected_dimension_shadows_fact_column(name):
    setup = f"""
        create table facts({name} integer, bucket integer, amount integer);
        insert into facts values (0, 0, 10), (1, 0, 30), (0, 1, 60);
        create view sales as select bucket as {name}, sum(amount) as measure revenue from facts;
    """
    grouped, filtered, forwarded = execute(
        f"""
        select {name} as k, aggregate(revenue)::bigint as total from sales group by 1 order by 1;
        select aggregate(revenue)::bigint as total from sales where {name}=0;
        with forwarded as (select {name}, revenue from sales)
        select {name} as k, aggregate(revenue)::bigint as total from forwarded group by 1 order by 1;
        """,
        setup=setup,
    )
    assert grouped == forwarded == [{"k": 0, "total": 40}, {"k": 1, "total": 60}]
    assert filtered == [{"total": 40}]


@pytest.mark.parametrize(
    ("outer", "inner"),
    [("sqlctx", "sqlctx"), ("sqlctx", "yardstick"), ("yardstick", "sqlctx"), ("yardstick", "yardstick")],
)
def test_inline_exported_states(outer, inner):
    setup = """
        create table facts(region varchar, amount integer);
        insert into facts values ('a', 10), ('a', 30), ('b', 80);
        create view sales as select region, sum(amount) as measure revenue,
            sum(amount) / count(*) as measure average_sale from facts;
    """
    results = execute(
        f"""
        select region, {outer}_finalize(aggregate(revenue) export_state)::bigint as total
        from sales group by 1 order by 1;
        select {outer}_finalize({inner}_combine(
            aggregate(average_sale) filter(where region='a') export_state,
            aggregate(average_sale) filter(where region='b') export_state)) as average_sale
        from sales;
        select {outer}_finalize({inner}_state('s0' || ' + 1',
            struct_pack(s0 := aggregate(revenue) export_state)))::bigint as adjusted
        from sales;
        """,
        setup=setup,
    )
    assert results == [
        [{"region": "a", "total": 40}, {"region": "b", "total": 80}],
        [{"average_sale": 40}],
        [{"adjusted": 121}],
    ]


def test_inline_state_formula_must_be_constant():
    execute(
        """
        select sqlctx_finalize(sqlctx_state(aggregate(revenue)::varchar,
            struct_pack(s0 := aggregate(revenue) export_state))) from sales;
        """,
        setup="""
            create table facts(amount integer);
            create view sales as select sum(amount) as measure revenue from facts;
        """,
        error="must be a constant expression",
    )
