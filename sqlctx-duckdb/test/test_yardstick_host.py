"""Use Yardstick measures and semantic models through a single SQLCtx load."""

import os
from pathlib import Path

import pytest
from test_catalog_host import execute, literal

FACTS = """
create table facts(id int, region varchar, amount int);
insert into facts values (1,'west',10), (2,'west',30), (3,'east',80);
"""
MEASURE = "create view yard_sales as select region, sum(amount) as measure revenue from facts;"
MODEL = """
model sales from facts (
    primary key (id)
    region
    sum(amount) as revenue
);
create semantic view report as select region, revenue from sales;
"""
AVERAGE = "create view ours as select region, avg(amount) as measure aov from facts;"


def load_sqlctx(con):
    extension = Path(os.environ["SQLCTX_DUCKDB_EXTENSION"]).resolve()
    con.execute(f"load {literal(str(extension))}")
    assert con.execute(
        "select extension_name from duckdb_extensions() where loaded and extension_name in ('sqlctx', 'yardstick')"
    ).fetchall() == [("sqlctx",)]
    if con.execute("select version()").fetchone()[0].startswith("v2."):
        con.execute("set active_grammar_extensions=['sqlctx']")


@pytest.mark.parametrize("first, second", [(MEASURE, MODEL), (MODEL, MEASURE)], ids=["measure-first", "model-first"])
def test_models_and_measures_in_one_client(first, second):
    duckdb = pytest.importorskip("duckdb")
    with duckdb.connect(config={"allow_unsigned_extensions": True}) as con:
        load_sqlctx(con)
        con.execute(FACTS)
        con.execute(first)
        con.execute(second)
        regional = [("east", 80), ("west", 40)]
        queries = [
            ("select region, aggregate(revenue) as total from yard_sales order by region", regional),
            ("select region, revenue from report order by region", regional),
            ("select revenue from report", [(120,)]),
            ("select 'AS MEASURE AGGREGATE(revenue)' as words", [("AS MEASURE AGGREGATE(revenue)",)]),
            ("select revenue from report -- AS MEASURE AGGREGATE(revenue)\n", [(120,)]),
            ("select revenue /* AS MEASURE AGGREGATE(revenue) */ from report", [(120,)]),
            ('select revenue as "AS MEASURE" from report', [(120,)]),
            ("select aggregate([1,2,3], 'sum')", [(6,)]),
            ("select aggregate(list(amount), 'sum') from facts", [(120,)]),
            ("select \"aggregate\"([1,2,3], 'sum')", [(6,)]),
            ("semantic select sales.revenue from sales", [(120,)]),
            ("select * from sqlctx_query('select revenue from report')", [(120,)]),
            ("select * from sqlctx_query_scoped('select revenue from report')", [(120,)]),
        ]
        for sql, expected in queries:
            assert con.execute(sql).fetchall() == expected, sql


@pytest.mark.parametrize("shared", [False, True], ids=["local", "shared"])
def test_relation_composition_is_lazy_after_measure_declaration(shared):
    duckdb = pytest.importorskip("duckdb")
    if not duckdb.__version__.startswith("2."):
        pytest.skip("Native measure parser requires DuckDB 2")
    with duckdb.connect(config={"allow_unsigned_extensions": True}) as con:
        load_sqlctx(con)
        con.execute(FACTS)
        if shared:
            con.execute("set yardstick_definition_table='memory.main.definitions'")
        con.execute(MEASURE)
        rows = con.sql("select region, amount from facts").filter("region = 'east'")
        total = con.sql("select revenue from yard_sales")
        total.create_view("saved_total")
        con.sql("select aggregate(revenue) as n from yard_sales").create_view("saved_aggregate")
        con.execute("insert into facts values (4, 'east', 15)")
        assert rows.order("amount").fetchall() == [("east", 15), ("east", 80)]
        assert rows.project("amount * 2 as doubled").order("doubled desc").fetchall() == [(160,), (30,)]
        assert rows.aggregate("region, sum(amount)", "region").fetchall() == [("east", 95)]
        assert total.fetchall() == [(135,)]
        assert con.sql("select * from saved_total").fetchall() == [(135,)]
        assert con.sql("select * from saved_aggregate").fetchall() == [(135,)]
        assert [item[0] for item in con.execute("select amount as x, id as x from facts").description] == ["x", "x"]


def test_measure_declaration_preserves_model_routing_with_native_grammar():
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2."):
        pytest.skip("Explicit grammar selection requires DuckDB 2")
    results = execute(
        """
        select revenue from sales;
        create view yard_sales as select region, sum(amount) as measure gross from facts;
        select revenue from sales;
        select revenue from report;
        """,
        setup="set active_grammar_extensions=['sqlctx'];" + FACTS + MODEL,
    )
    assert [int(rows[0]["revenue"]) for rows in results] == [120, 120, 120]


def test_average_survives_process_restart(tmp_path):
    database = tmp_path / "measures.duckdb"
    execute("select 1;", setup=FACTS + AVERAGE, database=database)
    results = execute(
        """
        select aov from ours;
        select aggregate(aov) as overall from ours;
        select aggregate(aov) as west from ours where region='west';
        """,
        setup="",
        database=database,
    )
    assert results == [[{"aov": 40}], [{"overall": 40}], [{"west": 20}]]


def test_reopened_average_survives_relation_api_and_binder_errors(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    database = str(tmp_path / "measures.duckdb")
    with duckdb.connect(database, config={"allow_unsigned_extensions": True}) as writer:
        load_sqlctx(writer)
        writer.execute(FACTS)
        writer.execute(AVERAGE)
    with duckdb.connect(database, config={"allow_unsigned_extensions": True}) as con:
        load_sqlctx(con)
        assert con.execute("select aov from ours").fetchall() == [(40.0,)]
        for run in (con.sql, con.execute, con.sql):
            assert run("select aggregate(aov) from ours").fetchall() == [(40.0,)]
            assert run("select aggregate(aov) from ours where region='west'").fetchall() == [(20.0,)]
        with pytest.raises(duckdb.BinderException, match="missing_column"):
            con.execute("select missing_column from facts")
        assert con.execute("select aov from ours").fetchall() == [(40.0,)]
