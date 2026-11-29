"""SQLCtx helper names execute the same catalog-aware paths as compatibility names."""

import pytest
from test_catalog_host import execute, literal

SETUP = """
create table facts(region varchar, amount integer);
insert into facts values ('east', 10), ('west', 20), ('west', 30);
create view sales_v as select region, sum(amount) as measure revenue from facts;
"""


@pytest.mark.parametrize("function", ["sqlctx_query", "sqlctx_query_scoped"])
def test_public_query_helpers_compile_measure_sql_in_the_current_transaction(function):
    query = literal("select region, aggregate(revenue)::bigint as total from sales_v order by region")
    results = execute(
        f"""
        begin;
        insert into facts values ('east', 5);
        select * from {function}({query});
        rollback;
        select * from {function}({query});
        """,
        setup=SETUP,
    )
    assert results == [
        [{"region": "east", "total": 15}, {"region": "west", "total": 50}],
        [{"region": "east", "total": 10}, {"region": "west", "total": 50}],
    ]


def test_query_and_warning_aliases_preserve_warning_policy():
    assert execute("select sqlctx_warning('') as ok;", setup="") == [[{"ok": True}]]
    execute(
        "set warnings_as_errors=true; select sqlctx_warning('public warning');",
        setup="",
        error="public warning",
    )
    execute(
        "set warnings_as_errors=true; select * from sqlctx_query('select 1 as value', 'query warning');",
        setup="",
        error="query warning",
    )


def test_state_aliases_interoperate_with_compatibility_states():
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2"):
        pytest.skip("Exported measure states require DuckDB 2")
    results = execute(
        """
        create table states as
        select region, sqlctx_state('s0 / s1', struct_pack(
            s0 := sum(amount) export_state, s1 := count(*) export_state)) as state
        from facts group by region;
        select sqlctx_finalize(sqlctx_combine(a.state, b.state)) as average
        from states a, states b where a.region='east' and b.region='west';
        select yardstick_finalize(state) as average from states where region='west';
        select sqlctx_finalize(yardstick_state('s0', struct_pack(s0 := sum(amount) export_state)))::bigint as total from facts;
        """,
        setup=SETUP,
    )
    assert results[-3:] == [[{"average": 20}], [{"average": 25}], [{"total": 60}]]


def test_public_helper_metadata_exposes_named_arguments_and_examples():
    native = execute("select version() as v", setup="")[0][0]["v"].startswith("v2")
    names = ["sqlctx_query", "sqlctx_query_scoped", "sqlctx_warning"]
    if native:
        names += ["sqlctx_state", "sqlctx_finalize", "sqlctx_combine"]
    rows = execute(
        f"""
        select function_name, parameters = ['sql'] as sql_only,
               parameters = ['sql', 'warnings'] as sql_with_warnings,
               len(parameters) as parameter_count, description, len(examples) as example_count
        from duckdb_functions() where function_name in ({",".join(literal(name) for name in names)})
        order by function_name, array_length(parameters);
        """,
        setup="",
    )[0]
    assert {row["function_name"] for row in rows} == set(names)
    assert [(row["sql_only"], row["sql_with_warnings"]) for row in rows if row["function_name"] == "sqlctx_query"] == [
        (True, False),
        (False, True),
    ]
    assert all(row["description"] and row["example_count"] > 0 and row["parameter_count"] > 0 for row in rows)
