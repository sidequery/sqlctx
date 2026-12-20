"""SQLCtx model and Yardstick measure dispatch on the shared DuckDB 2 parser."""

import pytest
from test_catalog_host import execute

FACTS = """
create table facts as select * from (values (1,2,99), (2,3,99)) v(id,amount,total);
"""
MODEL = """
model sales from facts (
    primary key (id)
    id
    sum(amount) as total
);
"""
MEASURE = "create view measured as select id, sum(amount * 10) as measure total from facts;"


@pytest.fixture(scope="module", autouse=True)
def native_parser():
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2."):
        pytest.skip("Shared native Yardstick parser requires DuckDB 2")


@pytest.mark.parametrize("grammar", ["", "set active_grammar_extensions=['sqlctx'];"])
@pytest.mark.parametrize("store", ["", "set yardstick_definition_table='memory.main.definitions';"])
def test_explicit_model_still_wins_over_same_named_table_after_measure_declaration(grammar, store):
    rows = execute(
        f"""
        semantic select total from facts;
        {MEASURE}
        semantic select total from facts;
        semantic select aggregate(total) as total from facts;
        select aggregate(total) as total from facts;
        select total from facts order by id;
        """,
        setup=grammar + store + FACTS + MODEL.replace("model sales", "model facts"),
    )
    assert [[int(row["total"]) for row in result] for result in rows] == [[5], [5], [5], [198], [99, 99]]


@pytest.mark.parametrize("store", ["", "set yardstick_definition_table='memory.main.definitions';"])
@pytest.mark.parametrize("helper", ["sqlctx_query", "sqlctx_query_scoped", "yardstick", "yardstick_scoped"])
def test_query_helpers_preserve_explicit_model_selection(store, helper):
    rows = execute(
        f"""
        select * from {helper}('semantic select total as n from facts');
        select * from {helper}('semantic select aggregate(total) as n from facts');
        select * from {helper}('select aggregate(total) as n from facts');
        select * from {helper}('semantic select aggregate(total) as n from measured');
        """,
        setup=store + FACTS + MODEL.replace("model sales", "model facts") + MEASURE,
    )
    assert [[int(row["n"]) for row in result] for result in rows] == [[5], [5], [198], [50]]


def test_aggregate_routes_by_model_source_and_rebinds_after_metric_change():
    rows = execute(
        """
        select aggregate(total) as n from sales;
        prepare by_id as select aggregate(total) as n from sales where id=$1;
        execute by_id(1);
        create or replace metric sales.total as count(*);
        execute by_id(1);
        select aggregate(total) as n from measured;
        with sales as (select * from measured) select aggregate(total) as n from sales;
        """,
        setup=FACTS + MODEL + MEASURE,
    )
    assert [int(row["n"]) for result in rows for row in result if "n" in row] == [5, 2, 1, 50, 50]


def test_mixed_scopes_preserve_model_with_same_name_as_source():
    setup = FACTS + MODEL.replace("model sales", "model facts") + MEASURE
    rows = execute(
        """
        select aggregate(total) as n from semantic.facts
        union all select aggregate(total) as n from measured order by n;
        select (select aggregate(total) from semantic.facts) as a,
               (select aggregate(total) from measured) as b;
        """,
        setup=setup,
    )
    assert [int(row["n"]) for row in rows[0]] == [5, 50]
    assert (int(rows[1][0]["a"]), int(rows[1][0]["b"])) == (5, 50)


@pytest.mark.parametrize("store", ["", "set yardstick_definition_table='memory.main.definitions';"])
def test_temporary_batch_preserves_explicit_semantic_source(store):
    rows = execute(
        "create temp view interim as select sum(amount) as measure t from facts; "
        "create table materialized as select aggregate(t) as n from interim; "
        "semantic select aggregate(total) as n from facts;",
        setup=store + FACTS + MODEL.replace("model sales", "model facts"),
    )
    assert int(rows[-1][0]["n"]) == 5


def test_model_aggregate_preserves_qualified_source_and_context():
    rows = execute(
        """
        select aggregate(total) as n from semantic.sales;
        select aggregate(s.total) at (where id = 2) as n from semantic.sales s;
        select sum(total) as n from semantic.sales where id = 1;
        """,
        setup=FACTS + MODEL + MEASURE,
    )
    assert [int(result[0]["n"]) for result in rows] == [5, 3, 2]


@pytest.mark.parametrize(("middle", "alias"), [("show models;", "n"), ("", "model"), ("model sales;", "n")])
def test_temp_scope_covers_model_statements_and_aliases(middle, alias):
    # Keep this SQL on one line so the shell submits the entire batch at once.
    batch = (
        "create temp view interim as select sum(amount) as measure total from facts; "
        f"{middle} alter view interim rename to renamed; "
        f"create table materialized as select aggregate(total) as {alias} from renamed;"
    )
    rows = execute(
        f"select {alias} as n from materialized;\n"
        "select count(*) as n from duckdb_views() where view_name in ('interim','renamed');",
        setup=FACTS + MODEL + batch,
    )
    assert [int(result[0]["n"]) for result in rows] == [5, 0]


@pytest.mark.parametrize("kind", ["view", "table"])
def test_model_aggregate_context_in_create_as(kind):
    rows = execute(
        f"create {kind} filtered as select aggregate(total) at (where id=1) as n from sales;\nselect n from filtered;",
        setup=FACTS + MODEL + MEASURE,
    )
    assert int(rows[0][0]["n"]) == 2
