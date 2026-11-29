"""Native catalog metadata and unloaded readers must not misrepresent measures."""

import re

import duckdb
import pytest
from test_catalog_host import execute

SETUP = """
create table raw_sales(region varchar, amount integer);
insert into raw_sales values ('west', 10), ('west', 30), ('east', 80);
create view sales as select region, avg(amount) as measure aov,
    sum(amount) as measure revenue, count(*) as measure orders from raw_sales;
create view distinct_sales as select region, count(distinct amount) as measure amounts
    from raw_sales group by region;
"""


def without_extension(database, sql, *, error=None):
    # CI's shell statically links SQLCtx, and DuckDB 1.5 loads linked extensions
    # at startup. The matching Python wheel provides a genuinely unloaded host.
    with duckdb.connect(
        str(database), config={"autoload_known_extensions": "false", "autoinstall_known_extensions": "false"}
    ) as connection:
        assert connection.execute(
            "select count(*) from duckdb_extensions() where extension_name = 'sqlctx' and loaded"
        ).fetchone() == (0,)
        if error:
            with pytest.raises(duckdb.Error, match=re.escape(error)):
                connection.execute(sql).fetchall()
            return None
        result = connection.execute(sql)
        names = [column[0] for column in result.description]
        return [dict(zip(names, row)) for row in result.fetchall()]


def test_native_measure_column_types_match_describe_and_survive_reopen(tmp_path):
    database = tmp_path / "types.duckdb"
    query = """
        select column_name, data_type from information_schema.columns
        where table_name = 'sales' order by ordinal_position;
    """
    types, described = execute(query + "describe sales;", setup=SETUP, database=database)
    expected = [
        {"column_name": "region", "data_type": "VARCHAR"},
        {"column_name": "aov", "data_type": "DOUBLE"},
        {"column_name": "revenue", "data_type": "HUGEINT"},
        {"column_name": "orders", "data_type": "BIGINT"},
    ]
    assert types == expected
    assert [(row["column_name"], row["column_type"]) for row in described] == [
        (row["column_name"], row["data_type"]) for row in expected
    ]
    assert without_extension(database, query) == expected
    assert execute(query, setup="", database=database) == [expected]


def test_unloaded_virtual_measure_fails_and_materialized_measure_stays_readable(tmp_path):
    database = tmp_path / "readers.duckdb"
    execute("select aov from sales;", setup=SETUP, database=database)
    without_extension(database, "select aov from sales;", error="requires LOAD sqlctx")
    assert without_extension(database, "select region from sales order by region;") == [
        {"region": "east"},
        {"region": "west"},
        {"region": "west"},
    ]
    assert without_extension(database, "select region, amounts from distinct_sales order by region;") == [
        {"region": "east", "amounts": 1},
        {"region": "west", "amounts": 2},
    ]
    assert execute("select aov from sales;", setup="", database=database) == [[{"aov": 40}]]


def test_loaded_star_preserves_semantic_projection_and_cardinality():
    rows = execute("select * from sales order by region;", setup=SETUP)[0]
    assert [(row["region"], row["aov"], int(row["revenue"]), row["orders"]) for row in rows] == [
        ("east", 80, 80, 1),
        ("west", 20, 40, 2),
    ]


def test_native_measure_metadata_replacement_rolls_back(tmp_path):
    database = tmp_path / "rollback.duckdb"
    execute(
        """
        begin;
        create or replace view sales as select min(region) as measure first_region from raw_sales;
        rollback;
        """,
        setup=SETUP,
        database=database,
    )
    assert without_extension(
        database,
        "select data_type from information_schema.columns where table_name='sales' and column_name='aov';",
    ) == [{"data_type": "DOUBLE"}]
    without_extension(database, "select aov from sales;", error="requires LOAD sqlctx")


def test_attached_measure_metadata_and_loaded_reads(tmp_path):
    database = tmp_path / "original.duckdb"
    execute("select aov from sales;", setup=SETUP, database=database)
    path = str(database).replace("'", "''")
    metadata, values = execute(
        f"""
        attach '{path}' as renamed;
        select data_type from information_schema.columns
        where table_catalog='renamed' and table_name='sales' and column_name='aov';
        select aov from renamed.main.sales;
        """,
        setup="",
    )
    assert metadata == [{"data_type": "DOUBLE"}]
    assert values == [{"aov": 40}]
    without_extension(
        ":memory:",
        f"attach '{path}' as renamed; select aov from renamed.main.sales;",
        error="requires LOAD sqlctx",
    )


def test_measure_metadata_rebinds_after_source_type_changes():
    ordinary, semantic, metadata = execute(
        """
        alter table raw_sales alter amount type decimal(12,2);
        describe ordinary_sum;
        describe semantic_sum;
        select table_name, data_type from information_schema.columns
        where table_name in ('ordinary_sum', 'semantic_sum') order by table_name;
        """,
        setup=SETUP
        + """
        create view ordinary_sum as select sum(amount) as revenue from raw_sales;
        create view semantic_sum as select sum(amount) as measure revenue from raw_sales;
        """,
    )
    assert ordinary[0]["column_type"] == semantic[0]["column_type"] == "DECIMAL(38,2)"
    assert metadata == [
        {"table_name": "ordinary_sum", "data_type": "DECIMAL(38,2)"},
        {"table_name": "semantic_sum", "data_type": "DECIMAL(38,2)"},
    ]
