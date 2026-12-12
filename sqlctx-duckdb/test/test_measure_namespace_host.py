"""Native measure views obey DuckDB's catalog, schema and session lifetime."""

import os
from pathlib import Path

import pytest
from test_catalog_host import execute

ROWS = """
create table raw_sales(id integer, amount integer);
insert into raw_sales values (1, 10), (2, 30);
create view sales as select sum(amount) as measure revenue from raw_sales;
"""


def test_measure_snapshot_observes_local_rollback_and_concurrent_reader():
    duckdb = pytest.importorskip("duckdb")
    extension = str(Path(os.environ["SQLCTX_DUCKDB_EXTENSION"]).resolve()).replace("'", "''")
    with duckdb.connect(config={"allow_unsigned_extensions": "true", "threads": "2"}) as writer:
        writer.execute(f"load '{extension}'")
        writer.execute(ROWS)
        total = "select aggregate(revenue) from sales"
        replace = "create or replace view sales as select sum(amount * {}) as measure revenue from raw_sales"
        with writer.cursor() as reader:
            reader.execute("begin")
            assert reader.execute(total).fetchall() == [(40,)]
            assert reader.execute(total).fetchall() == [(40,)]
            writer.execute(replace.format(10))
            assert writer.execute(total).fetchall() == [(400,)]
            assert reader.execute(total).fetchall() == [(40,)]
            reader.execute("commit")
            assert reader.execute(total).fetchall() == [(400,)]
            reader.execute("begin")
            reader.execute(replace.format(100))
            assert reader.execute(total).fetchall() == [(4000,)]
            assert writer.execute(total).fetchall() == [(400,)]
            reader.execute("rollback")
            assert reader.execute(total).fetchall() == [(400,)]


def test_measure_cache_tracks_native_model_changes_without_replacing_view():
    rows = execute(
        """
        select aggregate(revenue) as total from sales;
        model counts from raw_sales (
            primary key(id)
            sum(amount) as gross
        );
        select gross from semantic.counts;
        begin;
        create or replace metric counts.gross as sum(amount * 2);
        select gross from semantic.counts;
        rollback;
        select gross from semantic.counts;
        select aggregate(revenue) as total from sales;
        """,
        setup=ROWS,
    )
    assert [int(row[0]["gross"]) for row in rows if row and "gross" in row[0]] == [40, 80, 40]
    assert [int(row[0]["total"]) for row in rows if row and "total" in row[0]] == [40, 40]


def test_temporary_measure_shadowing_qualified_lookup_and_rollback():
    results = execute(
        """
        begin;
        create temp view sales(revenue) as select sum(amount * 10) as measure revenue from raw_sales;
        select aggregate(revenue) as total from sales;
        select aggregate(revenue) as total from main.sales;
        select count(*) as views, count(*) filter (where temporary) as temps
        from duckdb_views() where view_name = 'sales';
        rollback;
        select aggregate(revenue) as total from sales;
        select count(*) as views from duckdb_views() where view_name = 'sales';
        """,
        setup=ROWS,
    )
    assert [int(rows[0]["total"]) for rows in results if "total" in rows[0]] == [400, 40, 40]
    assert [{"views": 2, "temps": 1}] in results
    assert results[-1] == [{"views": 1}]


def test_temporary_plain_replacement_and_drop_reveal_permanent_measure():
    results = execute(
        """
        create temp view sales(revenue) as select sum(amount * 10) as measure revenue from raw_sales;
        create or replace temp view sales as select 17 as revenue;
        select revenue from sales;
        select aggregate(revenue) as revenue from main.sales;
        drop view sales;
        select aggregate(revenue) as revenue from sales;
        select count(*) as temps from duckdb_views() where view_name = 'sales' and temporary;
        """,
        setup=ROWS,
    )
    assert [{"revenue": 17}] in results
    assert [int(rows[0]["revenue"]) for rows in results if "revenue" in rows[0]] == [17, 40, 40]
    assert results[-1] == [{"temps": 0}]


def test_explicit_main_drop_leaves_temporary_measure_view():
    results = execute(
        """
        create temp view sales(revenue) as select sum(amount * 10) as measure revenue from raw_sales;
        begin;
        drop view main.sales;
        select aggregate(revenue) as total from sales;
        select count(*) as persistent from duckdb_views() where view_name = 'sales' and not temporary;
        rollback;
        select aggregate(revenue) as total from main.sales;
        select aggregate(revenue) as total from temp.main.sales;
        """,
        setup=ROWS,
    )
    assert [int(rows[0]["total"]) for rows in results if "total" in rows[0]] == [400, 40, 400]
    assert [{"persistent": 0}] in results


def test_schema_search_path_and_qualified_discovery():
    results = execute(
        """
        create schema first;
        create schema second;
        create view first.sales as select sum(amount * 2) as measure double_revenue from raw_sales;
        create view second.sales as select sum(amount * 3) as measure triple_revenue from raw_sales;
        set search_path = 'second,first,main';
        select aggregate(triple_revenue) as total from sales;
        select aggregate(double_revenue) as total from first.sales;
        show metrics from first.sales;
        describe model second.sales;
        drop view sales;
        select aggregate(double_revenue) as total from sales;
        """,
        setup=ROWS,
    )
    assert [int(rows[0]["total"]) for rows in results if "total" in rows[0]] == [120, 80, 80]
    assert any(any(row.get("name") == "double_revenue" for row in rows) for rows in results)
    assert any(any(row.get("name") == "triple_revenue" for row in rows) for rows in results)


def test_ignored_measure_declaration_does_not_bind_body():
    results = execute(
        """
        create view if not exists sales as select sum(missing) as measure revenue from missing_table;
        select aggregate(revenue) as total from sales;
        """,
        setup=ROWS,
    )
    assert int(results[-1][0]["total"]) == 40


def test_native_measure_metadata_never_leaks_into_ordinary_model_snapshot(tmp_path):
    database = tmp_path / "catalog.duckdb"
    execute(
        """
        create temp view ephemeral(revenue) as select sum(amount * 10) as measure revenue from raw_sales;
        model (name ordinary, table raw_sales, primary_key id);
        dimension (name amount, type categorical);
        create or replace view sales as select 17 as revenue;
        """,
        setup=ROWS,
        database=database,
    )
    rows, models, views = execute(
        """
        select revenue from sales;
        select model_name from sqlctx_models() order by model_name;
        select count(*) as views from duckdb_views() where view_name = 'ephemeral';
        """,
        setup="",
        database=database,
    )
    assert rows == [{"revenue": 17}]
    assert models == [{"model_name": "ordinary"}]
    assert views == [{"views": 0}]


def test_native_temporary_measure_view_is_connection_local(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    extension = str(Path(os.environ["SQLCTX_DUCKDB_EXTENSION"]).resolve()).replace("'", "''")
    database = str(tmp_path / "sessions.duckdb")
    with duckdb.connect(database, config={"allow_unsigned_extensions": "true", "threads": "2"}) as first:
        first.execute(f"load '{extension}'")
        first.execute(ROWS)
        with first.cursor() as second:
            first.execute(
                "create temp view sales(revenue) as select sum(amount * 10) as measure revenue from raw_sales"
            )
            assert first.sql("select aggregate(revenue) from sales").fetchall() == [(400,)]
            assert second.sql("select aggregate(revenue) from sales").fetchall() == [(40,)]
            first.execute("drop view sales")
            assert first.sql("select aggregate(revenue) from sales").fetchall() == [(40,)]


def test_failed_temporary_batch_does_not_leave_shadowing_metadata():
    duckdb = pytest.importorskip("duckdb")
    extension = str(Path(os.environ["SQLCTX_DUCKDB_EXTENSION"]).resolve()).replace("'", "''")
    with duckdb.connect(config={"allow_unsigned_extensions": "true", "threads": "2"}) as connection:
        connection.execute(f"load '{extension}'")
        connection.execute(ROWS)
        with pytest.raises(duckdb.Error, match="missing_column"):
            connection.execute("""
                create temp view sales as select sum(amount * 10) as measure revenue from raw_sales;
                create table failed_result as select aggregate(revenue), missing_column from sales;
            """)
        assert connection.sql("select aggregate(revenue) from sales").fetchall() == [(40,)]
        assert connection.sql(
            "select count(*) from duckdb_views() where view_name = 'sales' and temporary"
        ).fetchall() == [(0,)]


def test_temporary_batch_materializes_then_restores_permanent_view():
    duckdb = pytest.importorskip("duckdb")
    extension = str(Path(os.environ["SQLCTX_DUCKDB_EXTENSION"]).resolve()).replace("'", "''")
    with duckdb.connect(config={"allow_unsigned_extensions": "true", "threads": "2"}) as connection:
        connection.execute(f"load '{extension}'")
        connection.execute(ROWS)
        connection.execute("""
            create temp view sales as select sum(amount * 10) as measure revenue from raw_sales;
            create table batch_result as select aggregate(revenue) as revenue from sales;
        """)
        assert connection.sql("select revenue from batch_result").fetchall() == [(400,)]
        assert connection.sql("select aggregate(revenue) from sales").fetchall() == [(40,)]


def test_native_measure_relocates_when_database_is_attached_under_another_name(tmp_path):
    database = tmp_path / "original.duckdb"
    execute("select aggregate(revenue) from sales;", setup=ROWS, database=database)
    path = str(database).replace("'", "''")
    results = execute(
        f"""
        attach '{path}' as renamed;
        select aggregate(revenue) as revenue from renamed.main.sales;
        use renamed;
        select aggregate(revenue) as revenue from sales;
        show metrics from renamed.main.sales;
        """,
        setup="",
    )
    assert [int(rows[0]["revenue"]) for rows in results[:2]] == [40, 40]
    assert any(row.get("name") == "revenue" for row in results[2])
