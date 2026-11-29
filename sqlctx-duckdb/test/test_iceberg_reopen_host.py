"""Reopen an Iceberg-backed measure definition in a fresh DuckDB process."""

import os
from uuid import uuid4

from test_catalog_host import execute, literal


def test_second_process_queries_iceberg_measure_view():
    uri = literal(os.environ["SQLCTX_ICEBERG_REST_URI"])
    namespace = f"sqlctx_{uuid4().hex}"
    definitions = f"lake.{namespace}.definitions"
    setup = f"""
        load iceberg;
        attach 'warehouse' as lake (
            type iceberg, uri {uri}, authorization_type 'none', stage_create_tables false
        );
    """
    store = f"set yardstick_definition_table = '{definitions}';"

    # execute() runs the CLI against :memory: and waits for it to exit.
    execute(
        f"""
        create schema lake.{namespace};
        create table lake.{namespace}.orders (region varchar, amount integer);
        insert into lake.{namespace}.orders values ('west', 10), ('west', 30), ('east', 80);
        {store}
        create view sales_v as
          select region, avg(amount) as measure aov from lake.{namespace}.orders;
        """,
        setup=setup,
    )

    definitions_found, regional, overall = execute(
        f"""
        select count(*) as n from {definitions} where view_name = 'sales_v';
        select region, aggregate(aov) as aov from sales_v group by region order by region;
        select aggregate(aov) as aov from sales_v;
        """,
        setup=setup + store,
    )
    assert definitions_found == [{"n": 1}]
    assert regional == [{"region": "east", "aov": 80}, {"region": "west", "aov": 20}]
    assert overall == [{"aov": 40}]
