"""Public measure field names and context-dimension diagnostics."""

import json

import pytest
from test_catalog_host import execute as execute_host
from test_catalog_host import literal

SETUP = """
create table sales(region varchar, amount integer);
insert into sales values ('east', 10), ('west', 20), ('west', 30);
create view sales_v as select region, sum(amount) as measure revenue from sales;
"""


def execute(*args, **kwargs):
    results = execute_host(*args, **kwargs)
    # The legacy CLI serializes HUGEINT sums as strings.
    for rows in results:
        for row in rows:
            for name in ("revenue", "revenue_2", "revenue_3", "Gross revenue"):
                if isinstance(row.get(name), str):
                    row[name] = int(row[name])
    return results


@pytest.fixture(scope="module")
def native_measure_grammar():
    return execute("select version() as v", setup="")[0][0]["v"].startswith("v2")


@pytest.mark.parametrize(
    ("target", "error"),
    [
        ("nope", "Unknown dimension 'nope'"),
        ("s.nope", "measure view sales_v has no field 'nope'. Did you mean region? Fields: region, revenue"),
        ("upper(nope)", "Unknown dimension 'nope'"),
    ],
)
def test_unknown_all_dimension_is_an_error(target, error, native_measure_grammar):
    if not native_measure_grammar:
        pytest.skip("Native AT syntax requires DuckDB 2")
    execute(
        f"select region, aggregate(revenue) at (all {target}) from sales_v s group by region;",
        setup=SETUP,
        error=error,
        error_excludes=("__sqlctx_view_",),
    )


@pytest.mark.parametrize("reference", ["sales_v.nope", "s.nope"])
def test_unknown_qualified_measure_fields_use_public_relation_names(reference):
    alias = " s" if reference.startswith("s.") else ""
    execute(
        f"select {reference} from sales_v{alias};",
        setup=SETUP,
        error="measure view sales_v has no field 'nope'. Did you mean region? Fields: region, revenue",
        error_excludes=("__sqlctx_view_",),
    )


def test_all_dimension_accepts_group_alias_and_formula(native_measure_grammar):
    if not native_measure_grammar:
        pytest.skip("Native AT syntax requires DuckDB 2")
    results = execute(
        """
        select region as area, aggregate(revenue) at (all area) from sales_v order by area;
        select upper(region) as area, aggregate(revenue) at (all upper(region)) from sales_v order by area;
        with scoped as (select * from sales_v)
        select region, aggregate(revenue) at (all region) from scoped order by region;
        """,
        setup=SETUP,
    )
    assert results == [
        [{"area": "east", "revenue": 60}, {"area": "west", "revenue": 60}],
        [{"area": "EAST", "revenue": 60}, {"area": "WEST", "revenue": 60}],
        [{"region": "east", "revenue": 60}, {"region": "west", "revenue": 60}],
    ]


def test_direct_measure_names_are_short_and_explicit_aliases_survive(native_measure_grammar):
    repeated = "aggregate(revenue) at (all)" if native_measure_grammar else "aggregate(revenue)"
    results = execute(
        f"""
        select aggregate(revenue) from sales_v;
        select aggregate(revenue), {repeated}, aggregate(revenue) as revenue from sales_v;
        select aggregate(revenue) as "Gross revenue" from sales_v;
        """,
        setup=SETUP,
    )
    assert results == [
        [{"revenue": 60}],
        [{"revenue_2": 60, "revenue_3": 60, "revenue": 60}],
        [{"Gross revenue": 60}],
    ]


def test_at_support_matches_the_host_grammar(native_measure_grammar):
    sql = "select aggregate(revenue) at (all) from sales_v"
    for query in (sql + ";", f"select * from yardstick({literal(sql)});"):
        if native_measure_grammar:
            assert execute(query, setup=SETUP) == [[{"revenue": 60}]]
        else:
            execute(query, setup=SETUP, error="Parser Error: syntax error at or near")


def test_window_measure_names_and_unknown_context_dimension(native_measure_grammar):
    if not native_measure_grammar:
        pytest.skip("Native measure windows require DuckDB 2")
    assert execute("select distinct aggregate(revenue) over () from sales_v;", setup=SETUP) == [[{"revenue": 60}]]
    execute(
        "select aggregate(revenue) over () at (all nope) from sales_v;",
        setup=SETUP,
        error="Unknown dimension 'nope'",
    )


@pytest.mark.parametrize(("choices", "total"), [("'west'", 50), ("'east', 'west'", 60), ("'west', 'west'", 50)])
def test_sqlctx_grammar_window_set_in(choices, total, native_measure_grammar):
    if not native_measure_grammar:
        pytest.skip("Native measure windows require DuckDB 2")
    setup = SETUP + "set active_grammar_extensions = ['sqlctx']; set allow_parser_override_extension = 'default';"
    assert execute(
        f"select distinct aggregate(revenue) over () at (set region in ({choices})) as revenue from sales_v;",
        setup=setup,
    ) == [[{"revenue": total}]]


@pytest.mark.parametrize("modifier", ["all nope", "set nope = 1", "set nope in (1, 2)"])
def test_sqlctx_grammar_window_validates_context_targets(modifier, native_measure_grammar):
    if not native_measure_grammar:
        pytest.skip("Native measure windows require DuckDB 2")
    execute(
        f"select distinct aggregate(revenue) over () at ({modifier}) from sales_v;",
        setup=SETUP + "set active_grammar_extensions = ['sqlctx']; set allow_parser_override_extension = 'default';",
        error="Unknown dimension 'nope'",
    )


def test_current_remembers_set_choice_without_matching_rows(native_measure_grammar):
    if not native_measure_grammar:
        pytest.skip("Native measure windows require DuckDB 2")
    query = """
        select distinct aggregate(revenue) over () at (
            set region in ('missing')
            set region = if(current region = 'missing', 'west', 'east')
        ) as revenue from sales_v;
    """
    for grammar in ("", "set active_grammar_extensions = ['sqlctx']; set allow_parser_override_extension = 'default';"):
        assert execute(query, setup=SETUP + grammar) == [[{"revenue": 50}]]


@pytest.mark.parametrize("route", ["direct", "yardstick", "rewrite", "explain"])
def test_native_measure_helper_capability_matches_host(route, native_measure_grammar):
    # Route through the compiler on both pins. The legacy binder checks FILTER
    # on the physical view before SQLCtx can handle its unqualified name.
    query = "select aggregate(revenue) filter (where region = 'west') as revenue from semantic.sales_v"
    if route == "yardstick":
        query = f"select * from yardstick({literal(query)})"
    elif route == "rewrite":
        query = f"select sqlctx_rewrite_sql({literal(query)}) as sql"
    elif route == "explain":
        query = f"select sqlctx_explain({literal(query)}) as plan"
    if not native_measure_grammar:
        execute(query, setup=SETUP, error="requires a DuckDB host with native measure helpers enabled")
    else:
        result = execute(query, setup=SETUP)
        if route in ("direct", "yardstick"):
            assert result == [[{"revenue": 50}]]
        else:
            sql = result[0][0]["sql"] if route == "rewrite" else json.loads(result[0][0]["plan"])["sql"]
            assert "__sqlctx_decorated_measure" not in sql.lower()
