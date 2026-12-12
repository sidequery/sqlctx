# /// script
# dependencies = ["pytest"]
# ///
"""Deferred catalog binding and live physical source changes."""

import os

import pytest
from test_catalog_host import execute, literal


def test_prepared_discovery_rebinds_physical_types_and_missing_sources():
    results = execute("""
        prepare field_types as select column_name, data_type from information_schema.columns
          where table_schema = 'semantic' and table_name = 'orders' order by ordinal_position;
        prepare metric_types as show metrics from orders;
        execute field_types;
        execute metric_types;
        begin;
        alter table raw_orders alter amount type double;
        execute field_types;
        execute metric_types;
        rollback;
        execute field_types;
        drop table raw_orders;
        execute field_types;
        select is_bound from duckdb_views() where schema_name = 'semantic' and view_name = 'orders';
        create table raw_orders(id integer, status varchar, amount bigint);
        execute field_types;
        select is_bound from duckdb_views() where schema_name = 'semantic' and view_name = 'orders';
    """)
    fields = [rows for rows in results if rows and "column_name" in rows[0]]
    assert [rows[1]["data_type"] for rows in fields] == ["DECIMAL(38,2)", "DOUBLE", "DECIMAL(38,2)", None, "HUGEINT"]
    metrics = [rows for rows in results if rows and "kind" in rows[0]]
    assert [rows[0]["data_type"] for rows in metrics] == ["DECIMAL(38,2)", "DOUBLE"]
    assert [rows[0]["is_bound"] for rows in results if rows and "is_bound" in rows[0]] == [False, True]


def test_discovery_projection_and_restrictions_preserve_results():
    results = execute("""
        select count(*) as n from duckdb_columns() where schema_name = 'semantic';
        select column_name from duckdb_columns()
          where schema_name = 'semantic' and table_name = 'orders' and column_name = 'revenue';
        select table_name, column_name, data_type from duckdb_columns()
          where schema_name = 'semantic' and (table_name = 'orders' or table_name = 'unrelated')
          order by table_name, column_index;
        select view_name from duckdb_views() where schema_name = 'semantic' and view_name = 'unrelated';
        select data_type from duckdb_columns()
          where schema_name = 'semantic' and table_name = 'orders' and data_type = 'VARCHAR';
        select count(*) as n from duckdb_columns()
          where schema_name = 'not_semantic' and table_name = 'orders';
    """)
    assert results == [
        [{"n": 4}],
        [{"column_name": "revenue"}],
        [
            {"table_name": "orders", "column_name": "status", "data_type": "VARCHAR"},
            {"table_name": "orders", "column_name": "revenue", "data_type": "DECIMAL(38,2)"},
            {"table_name": "unrelated", "column_name": "name", "data_type": None},
        ],
        [{"view_name": "unrelated"}],
        [{"data_type": "VARCHAR"}],
        [{"n": 0}],
    ]


def test_semantic_view_standard_discovery_preserves_projection_and_physical_shadowing():
    results = execute("""
        create semantic view report as select revenue as total, status from orders;
        select table_name from information_schema.tables where table_schema = 'semantic' and table_name = 'report';
        select column_name, data_type from information_schema.columns
          where table_schema = 'semantic' and table_name = 'report' order by ordinal_position;
        select a.attname from pg_catalog.pg_attribute a
          join pg_catalog.pg_class c on c.oid = a.attrelid
          join pg_catalog.pg_namespace n on n.oid = c.relnamespace
          where n.nspname = 'semantic' and c.relname = 'report' order by a.attnum;
        begin;
        create schema semantic;
        create table semantic.report(marker integer);
        select column_name from information_schema.columns where table_schema = 'semantic' and table_name = 'report';
        rollback;
        select column_name from information_schema.columns
          where table_schema = 'semantic' and table_name = 'report' order by ordinal_position;
    """)
    assert results[1:] == [
        [{"table_name": "report"}],
        [{"column_name": "total", "data_type": "DECIMAL(38,2)"}, {"column_name": "status", "data_type": "VARCHAR"}],
        [{"attname": "total"}, {"attname": "status"}],
        [{"column_name": "marker"}],
        [{"column_name": "total"}, {"column_name": "status"}],
    ]


OSSIE_MODEL = """
version: 0.3.0.dev0
name: finance_model
datasets:
  - name: payments
    source: main.raw_payments
    primary_key: [id]
    fields:
      - {name: id, datatype: Integer, expression: {sql: id}}
      - {name: amount, datatype: Integer, expression: {sql: amount}}
    metrics:
      - {name: total, datatype: Integer, expression: {sql: SUM(amount)}}
      - {name: n, datatype: Integer, expression: {sql: COUNT(*)}}
"""
OSSIE_SETUP = f"""
create table raw_payments as select 1 as id, 20 as amount;
select * from sqlctx_load({literal(OSSIE_MODEL)});
"""


def test_ossie_dataset_discovery_exposes_measures_in_declaration_order_without_internal_fields():
    tables, columns, dimensions, dataset, unqualified, projection, shadowed, physical = execute(
        """
        select table_name from information_schema.tables where table_schema = 'finance_model';
        select column_name, data_type from information_schema.columns
          where table_schema = 'finance_model' and table_name = 'payments' order by ordinal_position;
        show dimensions from payments;
        describe finance_model.payments;
        describe payments;
        describe select amount, total as gross from finance_model.payments;
        create schema finance_model;
        create table finance_model.payments(marker integer);
        describe finance_model.payments;
        select column_name from information_schema.columns
          where table_schema = 'finance_model' and table_name = 'payments';
        """,
        setup=OSSIE_SETUP,
    )
    assert tables == [{"table_name": "payments"}]
    assert [row["column_name"] for row in columns] == ["id", "amount", "total", "n"]
    assert [row["data_type"].endswith(" MEASURE") for row in columns] == [False, False, True, True]
    assert {row["name"] for row in dimensions} == {"id", "amount"}
    assert dataset == unqualified
    assert [row["column_name"] for row in dataset] == ["id", "amount", "total", "n"]
    assert [row["column_type"].endswith(" MEASURE") for row in dataset] == [False, False, True, True]
    assert [(row["column_name"], row["column_type"]) for row in projection] == [
        ("amount", "INTEGER"),
        ("gross", "INTEGER MEASURE"),
    ]
    assert [row["column_name"] for row in shadowed] == ["marker"]
    assert physical == [{"column_name": "marker"}]


def test_ossie_zero_row_projection_reports_driver_measure_type():
    duckdb = pytest.importorskip("duckdb")
    with duckdb.connect(config={"allow_unsigned_extensions": "true", "threads": "2"}) as connection:
        connection.execute(f"load {literal(os.environ['SQLCTX_DUCKDB_EXTENSION'])}")
        # Finish the streaming sqlctx_load result before starting another statement.
        connection.execute(OSSIE_SETUP).fetchall()
        for query in [
            "select * from finance_model.payments limit 0",
            "select * from payments where false",
        ]:
            result = connection.execute(query)
            assert result.fetchall() == []
            assert [col[0] for col in result.description] == ["id", "amount", "total", "n"]
            assert ["MEASURE" in str(col[1]).upper() for col in result.description] == [False, False, True, True]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "-o", "addopts="]))
