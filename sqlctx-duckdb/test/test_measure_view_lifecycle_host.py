"""Native VIEW lifecycle for models declared with standalone AS MEASURE."""

import os
from pathlib import Path

import pytest
from test_catalog_host import execute, literal

ROWS = """
create table raw_sales(id integer, region varchar, amount integer);
insert into raw_sales values (1, 'west', 10), (2, 'west', 30), (3, 'east', 80);
"""
VIEW = "create view sales as select region, avg(amount) as measure aov from raw_sales;"
SETUP = ROWS + VIEW


def test_shared_definition_store_rejects_stale_writer():
    """Exercise the backend conflict check required by DefinitionStore.tla."""
    duckdb = pytest.importorskip("duckdb")
    store = "set yardstick_definition_table = 'memory.main.definitions';"
    with duckdb.connect(config={"allow_unsigned_extensions": "true", "threads": "2"}) as first:
        first.execute(f"load {literal(str(Path(os.environ['SQLCTX_DUCKDB_EXTENSION']).resolve()))}")
        first.execute(ROWS + store + VIEW)
        with first.cursor() as second:
            second.execute(store)
            second.begin()
            second.execute("select * from definitions").fetchall()
            first.execute("create view totals as select sum(amount) as measure revenue from raw_sales")
            with pytest.raises(duckdb.TransactionException, match="(?i)conflict"):
                second.execute("create view totals as select max(amount) as measure revenue from raw_sales")
            second.rollback()
            assert second.execute("select aggregate(revenue) from totals").fetchall() == [(120,)]


def test_explain_analyze_replaces_only_the_stored_definition(tmp_path):
    store = f"attach {literal(str(tmp_path / 'definitions.duckdb'))} as store; set yardstick_definition_table='store.main.definitions';"
    setup = """
        create table store.main.facts as select 7 as amount;
        create view sales as select sum(amount) as measure revenue from store.main.facts;
    """
    replacement = "create or replace view sales as select 17 as value;"
    (original,) = execute(
        "select aggregate(revenue)::integer as revenue from sales;",
        setup=store + setup + "explain " + replacement,
    )
    assert original == [{"revenue": 7}]
    replaced, native = execute(
        "select value from sales; select count(*)::integer as n from duckdb_views() where view_name='sales';",
        setup=store + "explain analyze " + replacement,
    )
    assert replaced == [{"value": 17}]
    assert native == [{"n": 0}]


def test_shared_definition_and_guard_roll_back_together_on_reopen(tmp_path):
    database = tmp_path / "shared.duckdb"
    store = "set yardstick_definition_table = 'shared.main.definitions';"
    read_guard = "select definition_sql as token from definitions where view_name = '';"
    (original,) = execute(read_guard, setup=ROWS + store + VIEW, database=database)
    assert len(original) == 1
    replacement = "create or replace view sales as select sum(amount) as measure revenue from raw_sales;"
    changed, revenue, dropped = execute(
        f"begin; {replacement} {read_guard} select aggregate(revenue) as total from sales;"
        "drop view sales; select view_name from definitions; rollback;",
        setup=store,
        database=database,
    )
    assert len(changed) == 1 and changed != original
    assert int(revenue[0]["total"]) == 120
    assert dropped == [{"view_name": ""}]
    reopened, average = execute(
        read_guard + "select aggregate(aov) as average from sales;", setup=store, database=database
    )
    assert reopened == original
    assert average == [{"average": 40}]


def test_measure_view_aggregate_routing():
    grouped, total, direct, native = execute(
        """
        select region, aggregate(aov) as aov from sales group by region order by region;
        select aggregate(aov) as aov from sales;
        select aov from sales;
        select aggregate([1, 2, 3], 'sum') as total;
        """,
        setup=SETUP,
    )
    assert grouped == [{"region": "east", "aov": 80}, {"region": "west", "aov": 20}]
    assert total == direct == [{"aov": 40}]
    assert int(native[0]["total"]) == 6


def test_explicit_measure_view_aggregate_routing():
    grouped, total = execute(
        """
        select region, aggregate(aov) as aov from semantic.sales order by region;
        select aggregate(aov) as aov from semantic.sales;
        """,
        setup=SETUP,
    )
    assert grouped == [{"region": "east", "aov": 80}, {"region": "west", "aov": 20}]
    assert total == [{"aov": 40}]


def test_direct_measure_survives_prepare_and_ordinary_view_reopen(tmp_path):
    database = tmp_path / "direct-view.duckdb"
    assert execute(
        """
        prepare mean_sales as select aov from sales;
        execute mean_sales;
        create view totals as select aov from sales;
        select * from totals;
        """,
        setup=SETUP,
        database=database,
    ) == [[{"aov": 40}], [{"aov": 40}]]
    assert execute("select * from totals;", setup="", database=database) == [[{"aov": 40}]]


def test_ordinary_view_does_not_replay_definition_warnings(tmp_path):
    database = tmp_path / "warnings.duckdb"
    version = execute("select version() as version", setup="")[0][0]["version"]
    definition = """
        create view totals as
        select region, aggregate(revenue) at (all region) as total
        from sales where year = 2023 group by region;
    """
    if version.startswith("v1."):
        # The legacy host has no native AT grammar. Its supported warning
        # transport must have the same definition-time persistence boundary.
        definition = """
            create view totals as select * from yardstick(
                'select region, aggregate(revenue) as total from sales group by region',
                'measure definition warning'
            );
        """
    execute(
        definition,
        setup="""
        set enable_logging = false;
        create table raw_sales(year integer, region varchar, amount integer);
        insert into raw_sales values (2023, 'west', 10), (2023, 'east', 30), (2024, 'west', 80);
        create view sales as select year, region, sum(amount) as measure revenue from raw_sales;
        """,
        database=database,
    )
    assert execute(
        "set warnings_as_errors = true; select count(*) as rows from totals;", setup="", database=database
    ) == [[{"rows": 2}]]


@pytest.mark.parametrize("reference", ["aov", "plain.aov"])
def test_projected_measure_lineage_matches_host_grammar(reference):
    if execute("select version() as v", setup="")[0][0]["v"].startswith("v2"):
        # The native binder tracks the source and original facts through SELECT *.
        assert execute(
            f"select aggregate({reference}) as total from sales_rows plain;",
            setup=SETUP + "create view sales_rows as select * from sales;",
        ) == [[{"total": 40}]]
        return
    execute(
        f"select aggregate({reference}) from sales_rows plain;",
        setup=SETUP + "create view sales_rows as select * from sales;",
        error="is read through plain, which does not define it",
    )


@pytest.mark.parametrize("drop", ["drop view sales", "drop view if exists sales", "drop view main.sales"])
def test_measure_view_drop_rollback(drop):
    results = execute(
        f"""
        begin;
        {drop};
        select count(*) as models from sqlctx_models() where model_name = 'sales';
        rollback;
        select aov from sales;
        {drop};
        drop view if exists sales;
        select count(*) as models from sqlctx_models() where model_name = 'sales';
        """,
        setup=SETUP,
    )
    assert results[-1] == [{"models": 0}]
    assert [{"models": 0}] in results
    assert [{"aov": 40}] in results


def test_measure_view_replace_then_drop():
    results = execute(
        """
        select aov from sales;
        create or replace view sales as select region, sum(amount) as measure revenue from raw_sales;
        select revenue from sales;
        drop view sales;
        select count(*) as models from sqlctx_models() where model_name = 'sales';
        """,
        setup=SETUP,
    )
    assert [{"aov": 40}] in results
    assert any("revenue" in rows[0] and int(rows[0]["revenue"]) == 120 for rows in results if rows)
    assert results[-1] == [{"models": 0}]


@pytest.mark.parametrize("replace", ["", "or replace "])
def test_measure_view_rejects_physical_table_collision(replace, tmp_path):
    database = tmp_path / "collision.duckdb"
    execute("select 1;", setup=ROWS + "create table sales as select 7 as amount;", database=database)
    execute(
        f"create {replace}view sales as select avg(amount) as measure aov from raw_sales;",
        setup="",
        database=database,
        error="physical table already exists",
    )
    assert execute("select amount from sales;", setup="", database=database) == [[{"amount": 7}]]


def test_ordinary_view_rejects_measure_collision_without_replace(tmp_path):
    database = tmp_path / "measure.duckdb"
    execute("select aov from sales;", setup=SETUP, database=database)
    execute(
        "create view sales as select 7 as amount;",
        setup="",
        database=database,
        error="already exists",
    )
    assert execute("select aov from sales;", setup="", database=database) == [[{"aov": 40}]]


def test_measure_and_ordinary_views_replace_each_other_transactionally():
    results = execute(
        """
        begin;
        create or replace view sales as select 7 as amount;
        select amount from sales;
        rollback;
        select aggregate(aov) as aov from sales;
        create or replace view sales as select 9 as amount;
        select amount from sales;
        create or replace view sales as select avg(amount) as measure aov from raw_sales;
        select aggregate(aov) as aov from sales;
        """,
        setup=SETUP,
    )
    assert [{"amount": 7}] in results
    assert [{"amount": 9}] in results
    assert results.count([{"aov": 40}]) == 2


def test_failed_plain_replacement_preserves_measure_metadata(tmp_path):
    database = tmp_path / "replace.duckdb"
    execute("select aov from sales;", setup=SETUP, database=database)
    execute(
        "create or replace view sales as select missing_column;", setup="", database=database, error="missing_column"
    )
    assert execute("select aggregate(aov) as aov from sales;", setup="", database=database) == [[{"aov": 40}]]


def test_prepared_measure_creation_rechecks_physical_collision(tmp_path):
    database = tmp_path / "prepared.duckdb"
    execute(
        """
        prepare define_sales as create view sales as select avg(amount) as measure aov from raw_sales;
        create table sales as select 7 as amount;
        execute define_sales;
        """,
        setup=ROWS,
        database=database,
        error="physical table already exists",
    )
    rows, models = execute(
        "select amount from sales; select count(*) as models from sqlctx_models() where model_name = 'sales';",
        setup="",
        database=database,
    )
    assert rows == [{"amount": 7}]
    assert models == [{"models": 0}]


def test_native_views_and_models_keep_their_drop_semantics():
    results = execute(
        """
        create view ordinary as select 7 as amount;
        create or replace view ordinary as select 9 as amount;
        select amount from ordinary;
        drop view ordinary;
        model (name facts, table raw_sales, primary_key id);
        drop view if exists facts;
        select model_name as name from sqlctx_models() where model_name = 'facts';
        """,
        setup=ROWS,
    )
    assert [{"amount": 9}] in results
    assert results[-1] == [{"name": "facts"}]


def test_physical_table_shadow_does_not_drop_measure_model(tmp_path):
    database = tmp_path / "shadow.duckdb"
    execute(
        "create temp table sales as select 7 as aov; drop view sales;",
        setup=SETUP,
        database=database,
        error="sales",
    )
    rows, models = execute(
        "select aov from sales; select model_name as name from sqlctx_models() where model_name = 'sales';",
        setup="",
        database=database,
    )
    assert rows == [{"aov": 40}]
    assert models == [{"name": "sales"}]


def test_measure_view_reopens_and_readonly_drop_is_rejected(tmp_path):
    database = tmp_path / "persistent.duckdb"
    execute("select aov from sales;", setup=SETUP, database=database)
    assert execute("select aov from sales;", setup="", database=database) == [[{"aov": 40}]]
    execute("drop view sales;", setup="", database=database, readonly=True, error="read-only")
    results = execute(
        "drop view sales; select count(*) as models from sqlctx_models() where model_name = 'sales';",
        setup="",
        database=database,
    )
    assert results[-1] == [{"models": 0}]
