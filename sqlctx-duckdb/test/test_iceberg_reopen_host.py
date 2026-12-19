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


def check_winner(setup, target, expected):
    rows, result = execute(
        f"select view_name from {target} order by view_name;select aggregate(revenue) as total from totals;",
        setup=setup,
    )
    assert rows == [{"view_name": ""}, {"view_name": "totals"}]
    assert int(result[0]["total"]) == expected


def abandon_bootstrap(bootstrap):
    setup, target, create = bootstrap
    with open_transaction(setup, create) as proc:
        proc.kill()
        proc.wait(timeout=10)
    assert execute(f"select count(*) as n from {target};", setup=setup) == [[{"n": 0}]]


@pytest.mark.parametrize("abandoned", [False, True], ids=["creator-vs-repair", "two-repairs"])
@pytest.mark.parametrize("first_wins", [True, False])
def test_iceberg_concurrent_bootstrap(bootstrap, abandoned, first_wins):
    setup, target, create = bootstrap
    if abandoned:
        abandon_bootstrap(bootstrap)
    with open_transaction(setup, create) as first, open_transaction(setup, create.replace("sum(", "max(")) as second:
        # Both writers have staged a guard and definition against the same
        # empty snapshot. Neither statement has published anything yet.
        assert execute(f"select count(*) as n from {target};", setup=setup) == [[{"n": 0}]]
        winner, loser = (first, second) if first_wins else (second, first)
        _, error = winner.communicate("commit;\n", timeout=30)
        assert winner.returncode == 0, error
        _, error = loser.communicate("commit;\n", timeout=30)
        assert loser.returncode > 0 and "Conflict_409" in error, error
    check_winner(setup, target, 120 if first_wins else 80)
    # A subsequent mutation can acquire the sole surviving guard.
    execute(create.replace("create view", "create or replace view"), setup=setup)
    check_winner(setup, target, 120)


def test_iceberg_creator_rollback_preserves_repair(bootstrap):
    setup, target, create = bootstrap
    with open_transaction(setup, create) as proc:
        execute(create.replace("sum(", "max("), setup=setup)
        _, error = proc.communicate("rollback;\n", timeout=30)
        assert proc.returncode == 0, error
    check_winner(setup, target, 80)


@pytest.mark.parametrize("outcome", ["committed", "removed", "recreated"])
def test_iceberg_stale_repair_cannot_overwrite_current_table(bootstrap, outcome):
    setup, target, create = bootstrap
    with open_transaction(setup, create) as creator, open_transaction(setup, f"select * from {target};") as stale:
        # The second writer has taken an empty snapshot but has not staged
        # its view yet. Both a changed branch and a new table UUID fence it.
        _, error = creator.communicate("commit;\n" if outcome == "committed" else "rollback;\n", timeout=30)
        assert creator.returncode == 0, error
        if outcome == "recreated":
            execute(create, setup=setup)
        _, error = stale.communicate(create.replace("sum(", "max(") + "commit;\n", timeout=30)
        expected_error = "NotFound_404" if outcome == "removed" else "Conflict_409"
        assert stale.returncode > 0 and expected_error in error, error
    if outcome == "removed":
        execute(create, setup=setup)
    check_winner(setup, target, 120)


def test_iceberg_bootstrap_writer_loss(bootstrap):
    setup, target, create = bootstrap
    abandon_bootstrap(bootstrap)
    execute(f"begin; {create} rollback;", setup=setup)
    assert execute(f"select count(*) as n from {target};", setup=setup) == [[{"n": 0}]]
    execute(create, setup=setup)
    check_winner(setup, target, 120)


def test_iceberg_unguarded_nonempty_table_is_not_bootstrapped(iceberg_store):
    setup, definitions, orders = iceberg_store
    execute(f"delete from {definitions} where view_name = '';", setup=setup)
    execute(
        f"create view totals as select sum(amount) as measure revenue from {orders};",
        setup=setup,
        error="has no concurrency guard",
    )
    assert execute(f"select view_name from {definitions};", setup=setup) == [[{"view_name": "sales_v"}]]


def test_iceberg_bootstrap_rollback_and_retry(bootstrap):
    setup, target, create = bootstrap
    execute(f"begin; {create} rollback;", setup=setup)
    rows, result = execute(
        f"{create} select view_name from {target} order by view_name;select aggregate(revenue) as total from totals;",
        setup=setup,
    )
    assert rows == [{"view_name": ""}, {"view_name": "totals"}]
    assert int(result[0]["total"]) == 120


def test_iceberg_rejects_unfenced_manual_repair(bootstrap):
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
