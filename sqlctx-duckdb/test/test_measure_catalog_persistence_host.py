"""Public field names and source bindings survive native catalog serialization."""

import pytest
from test_catalog_host import execute, literal
from test_measure_metadata_host import without_extension


@pytest.fixture
def native_database(tmp_path):
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2"):
        pytest.skip("Native measure projections require DuckDB 2")
    database = tmp_path / "source.duckdb"
    execute(
        "select 1;",
        setup="""
        create table facts(yr int, kind int, amount int);
        insert into facts values (1, 1, 10), (1, 2, 20), (2, 1, 40);
        create view sales as select yr, kind, sum(amount) as measure revenue from facts;
        """,
        database=database,
    )
    return database


def test_reopened_filtered_forwarder_replays_visible_facts(native_database):
    query = """
        select aggregate(total)::int as total from filtered;
        select y, total::int as total from filtered order by y;
        select aggregate(r)::int as total from filtered as f(y,r);
    """
    expected = [[{"total": 50}], [{"y": 1, "total": 10}, {"y": 2, "total": 40}], [{"total": 50}]]
    assert (
        execute(
            query,
            setup="create view filtered(y,total) as select yr,revenue from sales where kind=1;",
            database=native_database,
        )
        == expected
    )
    assert execute(query, setup="", database=native_database, readonly=True) == expected


def test_forwarded_main_measure_stays_pinned_under_temp_shadow(native_database):
    shadow = """
        create temp view sales(yr,kind,revenue) as
        select yr+100 as yr, kind, sum(amount*10) as measure revenue from facts;
    """
    pin = "create view pinned as select yr, revenue as total from main.sales;"
    query = """
        select yr, total::int as total from pinned order by yr;
        select aggregate(total)::int as total from pinned;
        select yr from pinned order by yr;
    """
    expected = [
        [{"yr": 1, "total": 30}, {"yr": 2, "total": 40}],
        [{"total": 70}],
        [{"yr": 1}, {"yr": 1}, {"yr": 2}],
    ]
    assert execute(query, setup=shadow + pin, database=native_database) == expected
    assert execute(query, setup=shadow, database=native_database) == expected


def test_reopened_inherited_measure_uses_transaction_visible_formula(native_database):
    query = "select aggregate(total)::int as total, aggregate(twice)::int as twice from derived;"
    setup = "create view derived as select yr,revenue as total,revenue*2 as measure twice from sales where kind=1;"
    expected = [{"total": 50, "twice": 100}]
    assert execute(query, setup=setup, database=native_database) == [expected]
    assert execute(
        f"""
        {query}
        begin;
        create or replace view sales as select yr, kind, sum(amount*10) as measure revenue from facts;
        {query}
        rollback;
        {query}
        """,
        setup="",
        database=native_database,
    ) == [expected, [{"total": 500, "twice": 1000}], expected]


def test_reopened_native_formula_and_inline_measure_keep_their_grain(native_database):
    setup = """
        create view prior as select yr, sum(amount) as measure revenue,
            revenue at (set yr=current yr-1) as measure previous from facts;
        create view projected as select yr, r from (select yr,sum(amount) as measure r from facts) t;
    """
    query = """
        select yr, previous::int as previous from prior order by yr;
        select aggregate(r)::int as total from projected;
    """
    expected = [[{"yr": 1, "previous": None}, {"yr": 2, "previous": 30}], [{"total": 70}]]
    assert execute(query, setup=setup, database=native_database) == expected
    assert execute(query, setup="", database=native_database, readonly=True) == expected


def test_attached_forwarded_and_consumed_views_follow_their_own_catalog(native_database):
    execute(
        "select 1;",
        setup="""
        create view forwarded as select * from sales where kind=1;
        create view totals as select yr, aggregate(revenue) as total from sales group by yr;
        create view mixed as select yr, revenue, aggregate(revenue) as total from sales group by yr;
        """,
        database=native_database,
    )
    results = execute(
        """
        select aggregate(revenue)::int as total from renamed.main.forwarded;
        select yr, total::int as total from renamed.main.totals order by yr;
        select aggregate(revenue)::int as total from renamed.main.mixed;
        """,
        setup=f"""
        attach {literal(str(native_database))} as renamed (read_only);
        attach ':memory:' as source;
        create table source.main.sales as select 1 as yr, 1 as kind, 999 as revenue;
        """,
    )
    assert results == [[{"total": 50}], [{"yr": 1, "total": 30}, {"yr": 2, "total": 40}], [{"total": 70}]]


def test_inherited_measure_metadata_and_unloaded_guard(native_database):
    execute(
        "select 1;",
        setup="create view derived(y, doubled) as select yr,revenue*2 as measure twice from sales;",
        database=native_database,
    )
    metadata = """
        select column_name, data_type from information_schema.columns
        where table_name = 'derived' order by ordinal_position;
    """
    expected = [{"column_name": "y", "data_type": "INTEGER"}, {"column_name": "doubled", "data_type": "HUGEINT"}]
    assert execute(metadata, setup="", database=native_database) == [expected]
    assert without_extension(native_database, metadata) == expected
    without_extension(native_database, "select doubled from derived;", error="requires LOAD sqlctx")


def test_renamed_measure_fields_reopen_against_the_attached_source(tmp_path):
    database = tmp_path / "original.duckdb"
    execute(
        "select 1;",
        setup="""
        create table sales(region varchar, amount integer);
        insert into sales values ('east', 10), ('west', 20), ('west', 40);
        create view report(area, mean_amount) as
        select region, avg(amount) as measure aov from sales;
        """,
        database=database,
    )
    columns, values = execute(
        """
        select column_name, data_type from information_schema.columns
        where table_catalog = 'renamed' and table_name = 'report' order by ordinal_position;
        select area, aggregate(mean_amount) as value from renamed.main.report group by area order by area;
        """,
        setup=f"""
        create table sales as select 'other' as region, 999 as amount;
        attach {literal(str(database))} as renamed;
        """,
    )
    assert columns == [
        {"column_name": "area", "data_type": "VARCHAR"},
        {"column_name": "mean_amount", "data_type": "DOUBLE"},
    ]
    assert values == [{"area": "east", "value": 10}, {"area": "west", "value": 30}]
