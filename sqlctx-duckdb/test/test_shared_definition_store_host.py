"""Stored Yardstick views coexist with SQLCtx models in the caller's transaction."""

import pytest
from test_catalog_host import execute
from test_yardstick_host import FACTS, MEASURE, MODEL, load_sqlctx

STORE = "set yardstick_definition_table = 'memory.main.definitions';"


@pytest.mark.parametrize("store", ["", STORE], ids=["local", "shared"])
def test_models_and_measures_in_independent_query_scopes(store):
    query = """
        select revenue from report where region = 'west'
        union all
        select aggregate(revenue) as revenue from yard_sales
        order by revenue;
    """
    setup = FACTS + MODEL + store + MEASURE
    union, nested, joined = execute(
        query
        + """
        select (select revenue from report where region='east') as east,
               (select aggregate(revenue) from yard_sales) as total;
        with m as (select region, revenue from sales),
             y as (select region, aggregate(revenue) as gross from yard_sales)
        select m.region, revenue, gross from m join y using(region) order by 1;
        """,
        setup=setup,
    )
    assert [int(row["revenue"]) for row in union] == [40, 120]
    assert [int(nested[0][column]) for column in ("east", "total")] == [80, 120]
    assert [(row["region"], int(row["revenue"]), int(row["gross"])) for row in joined] == [
        ("east", 80, 80),
        ("west", 40, 40),
    ]


def test_shared_store_preserves_model_discovery_and_queries():
    models, direct, prepared, wrapper, measured = execute(
        """
        select model_name from sqlctx_models() order by model_name;
        select revenue from sales;
        prepare total as select revenue from report;
        execute total;
        select * from sqlctx_query('select revenue from report');
        select aggregate(revenue) as revenue from yard_sales;
        """,
        setup=FACTS + MODEL + STORE + MEASURE,
    )
    assert [row["model_name"] for row in models] == ["report", "sales", "yard_sales"]
    for rows in (direct, prepared, wrapper, measured):
        assert int(rows[0]["revenue"]) == 120


def test_shared_store_does_not_leak_into_model_writes():
    models, measured, local, direct = execute(
        """
        select model_name from sqlctx_models() order by model_name;
        select aggregate(revenue) as revenue from yard_sales;
        reset yardstick_definition_table;
        select model_name from sqlctx_models() order by model_name;
        select revenue from report;
        """,
        setup=FACTS + STORE + MEASURE + MODEL,
    )
    assert [row["model_name"] for row in models] == ["report", "sales", "yard_sales"]
    assert [row["model_name"] for row in local] == ["report", "sales"]
    assert int(measured[0]["revenue"]) == int(direct[0]["revenue"]) == 120


def test_shared_store_discovery_expands_wildcards():
    models, metrics, measured = execute(
        """
        select model_name from sqlctx_models() order by model_name;
        show metrics from all_fields;
        select aggregate(total) as revenue from all_fields;
        """,
        setup=FACTS + STORE + "create view all_fields as select *, sum(amount) as measure total from facts;",
    )
    assert models == [{"model_name": "all_fields"}]
    assert [row["name"] for row in metrics] == ["total"]
    assert int(measured[0]["revenue"]) == 120


def test_shared_store_inline_measure_does_not_disable_discovery():
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2."):
        pytest.skip("Inline measure declarations require DuckDB 2")
    setup = (
        FACTS
        + STORE
        + MEASURE
        + """
        create view counts as
        with per_region as (select region, count(*) as measure n from facts)
        select * from per_region;
        """
    )
    metrics, measured, rewritten = execute(
        """
        show metrics from yard_sales;
        select aggregate(n) as num_sales from counts;
        select sqlctx_rewrite_sql('select aggregate(n) as num_sales from counts') as sql;
        """,
        setup=setup,
    )
    assert [row["name"] for row in metrics] == ["revenue"]
    assert int(measured[0]["num_sales"]) == 3
    assert execute(rewritten[0]["sql"], setup=setup) == [measured]


def test_shared_store_rebinds_prepared_queries_after_reset():
    rows = execute(
        """
        prepare total as select revenue from sales;
        execute total;
        reset yardstick_definition_table;
        execute total;
        """,
        setup=FACTS + MODEL + STORE + "create view sales as select sum(amount * 2) as measure revenue from facts;",
    )
    assert [int(result[0]["revenue"]) for result in rows] == [240, 120]


def test_shared_store_shadows_only_the_matching_model_in_a_union():
    (rows,) = execute(
        """
        select revenue from report
        union all
        select aggregate(revenue) from sales
        order by 1;
        """,
        setup=FACTS + MODEL + STORE + "create view sales as select sum(amount * 2) as measure revenue from facts;",
    )
    assert [int(row["revenue"]) for row in rows] == [120, 240]


def test_shared_store_reads_follow_the_connection_and_transaction():
    duckdb = pytest.importorskip("duckdb")
    with duckdb.connect(config={"allow_unsigned_extensions": True, "threads": "2"}) as writer:
        load_sqlctx(writer)
        writer.execute(FACTS)
        writer.execute(MODEL)
        writer.execute(STORE)
        writer.execute("create view sales as select sum(amount * 2) as measure revenue from facts")
        with writer.cursor() as reader:
            reader.execute("prepare total as select revenue from sales")
            assert reader.execute("execute total").fetchall() == [(120,)]
            reader.execute(STORE)
            reader.begin()
            assert reader.execute("execute total").fetchall() == [(240,)]
            writer.execute("create or replace view sales as select sum(amount * 3) as measure revenue from facts")
            assert reader.execute("execute total").fetchall() == [(240,)]
            reader.commit()
            assert reader.execute("execute total").fetchall() == [(360,)]
            assert reader.execute("select revenue from report").fetchall() == [(120,)]


def test_shared_store_inspects_and_compiles_qualified_aggregates():
    setup = (
        FACTS
        + STORE
        + """
        create view yard_sales as
        select region, sum(amount) as measure revenue,
               sum(amount) filter (where region='west') as measure west,
               count(distinct id) as measure num_sales
        from facts;
    """
    )
    query = "select aggregate(revenue) as total, aggregate(west) as west, aggregate(num_sales) as n from yard_sales"
    metrics, rewritten = execute(
        f"show metrics from yard_sales; select sqlctx_rewrite_sql('{query}') as sql;",
        setup=setup,
    )
    assert {row["name"]: row["data_type"] for row in metrics} == {
        "revenue": "HUGEINT",
        "west": "HUGEINT",
        "num_sales": "BIGINT",
    }
    (result,) = execute(rewritten[0]["sql"], setup=setup)
    assert [int(result[0][column]) for column in ("total", "west", "n")] == [120, 40, 3]


def test_shared_store_preserves_qualified_functions_in_query_wrappers():
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2."):
        pytest.skip("Native shared views pin function names on DuckDB 2")
    setup = FACTS + STORE + MEASURE + "create macro sum(x) as -123;"
    direct, scoped, rewritten = execute(
        """
        select * from sqlctx_query('select aggregate(revenue) as total from yard_sales');
        select * from sqlctx_query_scoped('select revenue as total from yard_sales');
        select sqlctx_rewrite_sql('select aggregate(revenue) as total from yard_sales') as sql;
        """,
        setup=setup,
    )
    assert int(direct[0]["total"]) == int(scoped[0]["total"]) == 120
    assert execute(rewritten[0]["sql"], setup=setup) == [direct]
