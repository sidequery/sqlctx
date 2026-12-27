"""DuckDB results for native Rust source resolution and dialect boundaries."""

import duckdb
import pytest
import yaml

native = pytest.importorskip("sqlctx_rs")


@pytest.mark.parametrize("prefix", ["", "warehouse."])
def test_native_two_word_source_reads_the_whole_name(prefix):
    definitions = yaml.safe_dump(
        {
            "models": [
                {
                    "name": "orders",
                    "table": f"{prefix}sales history",
                    "primary_key": "id",
                    "metrics": [{"name": "revenue", "agg": "sum", "sql": "amount"}],
                }
            ]
        }
    )
    sql = native.compile_with_yaml(definitions, "metrics: [orders.revenue]")
    with duckdb.connect() as db:
        db.execute("create schema warehouse")
        db.execute(f"create table {prefix}sales as select 1 as id, 10 as amount")
        db.execute(f'create table {prefix}"sales history" as select 1 as id, 42 as amount')
        assert db.execute(sql).fetchall() == [(42,)]


@pytest.mark.parametrize("dialect", ["bigquery", "mysql", "tsql"])
@pytest.mark.parametrize("order", ["orders.label", "label_alias", "lower(label)"])
def test_native_order_preserves_source_null_defaults(dialect, order):
    definitions = """
models:
  - name: orders
    table: raw_orders
    primary_key: id
    dimensions: [{name: label, type: categorical}]
    metrics: [{name: revenue, agg: sum, sql: amount}]
"""
    with duckdb.connect() as db:
        db.execute("create table raw_orders(id integer, label varchar, amount integer)")
        db.execute("insert into raw_orders values (1, null, 5), (2, 'a', 10), (3, 'b', 20)")
        ascending = [(None, 5), ("a", 10), ("b", 20)]
        for suffix, expected in [
            ("", ascending),
            (" DESC", ascending[::-1]),
            (" ASC NULLS LAST", ascending[1:] + ascending[:1]),
        ]:
            if suffix == " ASC NULLS LAST" and order == "lower(label)" and dialect != "bigquery":
                continue  # SQL Server and MySQL have no explicit NULLS LAST syntax.
            query = {
                "metrics": ["orders.revenue"],
                "dimensions": ["orders.label"],
                "query_dialect": dialect,
                "order_by": [order + suffix],
            }
            if order == "label_alias":
                query["aliases"] = {"orders.label": order}
            sql = native.compile_with_yaml(definitions, yaml.safe_dump(query))
            assert db.execute(sql).fetchall() == expected


def test_native_cube_lambda_replaces_partial_bucket_and_adds_live_rows():
    definitions = """
cubes:
  - name: orders
    sql_table: raw_orders
    dimensions:
      - {name: id, primary_key: true, sql: id}
      - {name: created, type: time, sql: created}
    measures:
      - {name: revenue, type: sum, sql: amount}
    pre_aggregations:
      - name: live
        type: rollupLambda
        measures: [orders.revenue]
        time_dimension: orders.created
        granularity: day
        build_range_end: {sql: "'2026-01-02 12:00:00'"}
        union_with_source_data: true
"""
    sql = native.compile_with_yaml(definitions, "metrics: [orders.revenue]\nuse_preaggregations: true")
    with duckdb.connect() as db:
        db.execute("create table orders_preagg_live(created_day date, revenue_raw integer)")
        db.execute("insert into orders_preagg_live values ('2026-01-01', 10), ('2026-01-02', 30)")
        db.execute("create table raw_orders(id integer, created timestamp, amount integer)")
        db.execute(
            "insert into raw_orders values (1, '2026-01-02 10:00', 30), (2, '2026-01-02 20:00', 40), (3, '2026-01-03', 50)"
        )
        assert db.execute(sql).fetchall() == [(130,)]
