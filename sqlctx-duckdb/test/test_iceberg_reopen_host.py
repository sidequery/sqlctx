"""Reopen an Iceberg-backed measure definition in a fresh DuckDB process."""

import os
from uuid import uuid4

import pytest
from definition_store import check_conflicting_creates, check_rollback, open_transaction
from test_catalog_host import execute, literal


@pytest.fixture
def iceberg_store():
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

    return setup + store, definitions, f"lake.{namespace}.orders"


def test_second_process_queries_iceberg_measure_view(iceberg_store):
    setup, definitions, _ = iceberg_store
    definitions_found, regional, overall = execute(
        f"""
        select count(*) as n from {definitions} where view_name = 'sales_v';
        select region, aggregate(aov) as aov from sales_v group by region order by region;
        select aggregate(aov) as aov from sales_v;
        """,
        setup=setup,
    )
    assert definitions_found == [{"n": 1}]
    assert regional == [{"region": "east", "aov": 80}, {"region": "west", "aov": 20}]
    assert overall == [{"aov": 40}]


def test_iceberg_definition_rollback(iceberg_store):
    check_rollback(*iceberg_store)


@pytest.mark.parametrize("schedule", ["staged", "stale"])
def test_iceberg_conflicting_creates(iceberg_store, schedule):
    check_conflicting_creates(*iceberg_store, schedule)


@pytest.fixture
def bootstrap(iceberg_store):
    setup, definitions, orders = iceberg_store
    target = definitions + "_new"
    setup += f"set yardstick_definition_table = '{target}';"
    create = f"create view totals as select sum(amount) as measure revenue from {orders};"
    return setup, target, create


def test_iceberg_concurrent_bootstrap(bootstrap):
    setup, target, create = bootstrap
    with open_transaction(setup, create) as proc:
        # STAGE_CREATE_TABLES false makes the table visible before its guard
        # and first definition commit. A competing writer must fail closed.
        execute(create.replace("sum(", "max("), setup=setup, error="has no concurrency guard")
        _, error = proc.communicate("commit;\n", timeout=30)
        assert proc.returncode == 0, error
    rows, result = execute(
        f"select view_name from {target} order by view_name;select aggregate(revenue) as total from totals;",
        setup=setup,
    )
    assert rows == [{"view_name": ""}, {"view_name": "totals"}]
    assert int(result[0]["total"]) == 120


def test_iceberg_bootstrap_writer_loss(bootstrap):
    setup, target, create = bootstrap
    with open_transaction(setup, create) as proc:
        proc.kill()
        proc.wait(timeout=10)
    assert execute(f"select count(*) as n from {target};", setup=setup) == [[{"n": 0}]]
    execute(create, setup=setup, error="has no concurrency guard")
    # The only writer is gone. Recover under exclusive access as directed
    # by the extension, then verify that a fresh process can use the view.
    execute(
        f"insert into {target} values ('', '', '', 'yardstick_guard_v1:' || uuid()::varchar); {create}", setup=setup
    )
    (result,) = execute("select aggregate(revenue) as total from totals;", setup=setup)
    assert int(result[0]["total"]) == 120


def test_iceberg_bootstrap_rollback_and_retry(bootstrap):
    setup, target, create = bootstrap
    execute(f"begin; {create} rollback;", setup=setup)
    rows, result = execute(
        f"{create} select view_name from {target} order by view_name;select aggregate(revenue) as total from totals;",
        setup=setup,
    )
    assert rows == [{"view_name": ""}, {"view_name": "totals"}]
    assert int(result[0]["total"]) == 120


def test_iceberg_repair_requires_exclusive_access(bootstrap):
    setup, target, create = bootstrap
    with open_transaction(setup, create) as proc:
        # The operator inspects an apparently abandoned table during a live bootstrap.
        assert execute(f"select count(*) as n from {target};", setup=setup) == [[{"n": 0}]]
        _, error = proc.communicate("commit;\n", timeout=30)
        assert proc.returncode == 0, error
    # Reproduce the weak TLA+ trace on disposable data. A repair based on
    # that stale observation duplicates the guard. SQLCtx must reject it.
    execute(f"insert into {target} values ('', '', '', 'yardstick_guard_v1:' || uuid()::varchar);", setup=setup)
    execute(
        "select aggregate(revenue) from totals;", setup=setup, error="Invalid or duplicate Yardstick concurrency guard"
    )
