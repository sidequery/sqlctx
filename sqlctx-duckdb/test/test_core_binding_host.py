"""Regression coverage for the SQLCtx host binder on both DuckDB pins."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from test_catalog_host import execute, literal
from test_yardstick_host import FACTS, MEASURE, MODEL, load_sqlctx

CORE_GRAMMAR = "set active_grammar_extensions=['sqlctx']; set allow_parser_override_extension='default';"


@pytest.fixture(scope="module")
def grammar():
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2."):
        pytest.skip("Native SQLCtx grammar requires DuckDB 2")
    return CORE_GRAMMAR


def test_quoted_shared_definition_table_allows_discovery():
    models, rows = execute(
        """
        select model_name from sqlctx_models() order by 1;
        select revenue::bigint as total from semantic.sales;
        """,
        setup=FACTS + MODEL + """set yardstick_definition_table = '"memory"."main"."shared definitions"';""",
    )
    assert models == [{"model_name": "report"}, {"model_name": "sales"}]
    assert rows == [{"total": 120}]


def test_concurrent_measure_projection_refresh_after_type_change(grammar):
    duckdb = pytest.importorskip("duckdb")
    with duckdb.connect(config={"allow_unsigned_extensions": True, "threads": 2}) as writer:
        load_sqlctx(writer)
        writer.execute(FACTS)
        writer.execute(MEASURE)
        ready = Barrier(2)

        def read_projection():
            with writer.cursor() as reader:
                reader.execute(grammar)
                ready.wait(timeout=10)
                return reader.execute("select revenue from semantic.yard_sales").fetchall(), reader.description[0][1]

        with ThreadPoolExecutor(max_workers=2) as pool:
            for expected in ("HUGEINT", "DECIMAL(38,2)"):
                if expected.startswith("DECIMAL"):
                    writer.execute("alter table facts alter amount type decimal(12,2)")
                readers = [pool.submit(read_projection) for _ in range(2)]
                for reader in readers:
                    rows, data_type = reader.result(timeout=20)
                    assert rows == [(120,)]
                    assert str(data_type) == expected


def test_nested_derived_tables_without_measures(grammar):
    # Host execute() bounds the runtime. Rewalking every FROM subtree at
    # each level makes even a small generated query exceed that bound.
    sql = "select 42 as answer"
    for _ in range(28):
        sql = f"select answer from ({sql}) t"
    assert execute(sql + ";", setup=grammar) == [[{"answer": 42}]]


@pytest.mark.parametrize("sibling", ["(values (1)) t(i)", "raw_customers", "(select 1 as unrelated) t"])
def test_unambiguous_filter_does_not_add_join_grain(sibling):
    results = execute(
        f"""
        select revenue::bigint as total from semantic.orders o cross join {sibling}
        where status in ('complete','pending');
        select revenue::bigint as total from semantic.orders o cross join {sibling}
        where o.status in ('complete','pending');
        """
    )
    expected = [{"total": 45}] * (2 if sibling == "raw_customers" else 1)
    assert results == [expected, expected]


def test_ambiguous_filter_stays_in_join():
    execute(
        """
        select revenue from semantic.orders o cross join (values ('complete')) t(status)
        where status = 'complete';
        """,
        error="Ambiguous reference",
    )


@pytest.mark.parametrize("lateral", ["", "lateral"])
def test_derived_table_can_correlate_to_same_name_physical_source(lateral):
    rows = execute(
        f"""
        select x.amount from sales cross join {lateral} (select sales.amount as amount) x order by 1;
        select x.amount from sales cross join {lateral}
            (select sales.amount from (values (7)) sales(amount)) x order by 1;
        """,
        setup=FACTS + MODEL + "create table sales as select * from facts;",
    )
    assert rows == [[{"amount": 10}, {"amount": 30}, {"amount": 80}], [{"amount": 7}] * 3]


def test_measure_window_with_earlier_cte(grammar):
    rows = execute(
        """
        with marker as (select 1 as i),
             totals as (select distinct aggregate(revenue) over () as total from yard_sales)
        select i, total::bigint as total from totals cross join marker;
        """,
        setup=grammar + FACTS + MEASURE,
    )
    assert rows == [[{"i": 1, "total": 120}]]


def test_pivot_exported_measure_groups_by_cell(grammar):
    pivot, grouped = execute(
        """
        select yr, sqlctx_finalize(east)::bigint as east, sqlctx_finalize(west)::bigint as west
        from (pivot sales_v on region in ('east','west') using aggregate(revenue) export_state group by yr)
        order by yr;
        select yr, sum(amount) filter (where region='east')::bigint as east,
               sum(amount) filter (where region='west')::bigint as west
        from raw_sales group by yr order by yr;
        """,
        setup=grammar
        + """
        create table raw_sales(yr integer, region varchar, amount integer);
        insert into raw_sales values (1,'east',7),(1,'east',3),(1,'west',20),(2,'east',4),(2,'west',9);
        create view sales_v as select yr, region, sum(amount) as measure revenue from raw_sales;
        """,
    )
    assert pivot == grouped == [{"yr": 1, "east": 10, "west": 20}, {"yr": 2, "east": 4, "west": 9}]


def test_decorations_preserve_explicit_model_qualifier(grammar):
    results = execute(
        """
        select aggregate(revenue order by region) filter (where region='west')::bigint as total
        from semantic.sales;
        """,
        setup=grammar
        + FACTS
        + """
        select * from sqlctx_load('
models:
  - name: sales
    table: facts
    primary_key: id
    dimensions:
      - {name: region, type: categorical, sql: "{model}.region"}
    metrics:
      - {name: revenue, agg: sum, sql: amount}
');
        """,
    )
    assert results == [[{"total": 40}]]


@pytest.mark.parametrize(
    "predicate", ["region = current region", "(region = current region)", "not (region <> current region)"]
)
def test_current_in_at_where(grammar, predicate):
    rows = execute(
        f"""
        select region, aggregate(revenue) at (where {predicate}) as total
        from yard_sales group by region order by region;
        """,
        setup=grammar + FACTS + MEASURE,
    )
    assert [(row["region"], int(row["total"])) for row in rows[0]] == [("east", 80), ("west", 40)]


def test_relocation_distinguishes_catalog_table_collision_from_struct(tmp_path):
    database = tmp_path / "sales.duckdb"
    execute(
        "select 1;",
        database=database,
        setup="""
        create table sales as select 42 as amount, {'nested': {'value': 7}} as metadata;
        create view by_catalog as select sum(sales.main.sales.amount) as measure revenue from sales.main.sales;
        create view by_struct as select sum(sales.metadata.nested.value) as measure revenue from sales.main.sales sales;
        create view by_both as select sum(sales.main.sales.amount + sales.metadata.nested.value)
            as measure revenue from sales.main.sales;
        """,
    )
    rows = execute(
        """
        select revenue::bigint as total from renamed.main.by_catalog;
        select revenue::bigint as total from renamed.main.by_struct;
        select revenue::bigint as total from renamed.main.by_both;
        """,
        setup=f"attach {literal(str(database))} as renamed;",
    )
    assert rows == [[{"total": 42}], [{"total": 7}], [{"total": 49}]]


def test_typed_semantic_prepare_applies_each_declared_type():
    results = execute(
        """
        prepare filtered(integer, decimal(8,2)) as semantic select revenue from sales
            where id = $1 and id <= $2;
        execute filtered(1.3, 1.01);
        execute filtered(2.1, 2.01);
        """,
        setup=FACTS + MODEL.replace("    region", "    id\n    region"),
    )
    assert [int(rows[0]["revenue"]) for rows in results] == [10, 30]


def test_typed_semantic_prepare_rejects_wrong_arity():
    execute(
        "prepare filtered(integer, varchar) as semantic select revenue from sales where region=$1;",
        setup=FACTS + MODEL,
        error="PREPARE type count must match",
    )


@pytest.mark.parametrize("parser_setup", ["", CORE_GRAMMAR], ids=["override", "explicit"])
def test_prepare_rejects_temporary_measure_view_before_binding(grammar, parser_setup):
    execute(
        "prepare shadow as create temporary view sales(id, total) as "
        "select id, sum(amount) as measure revenue from facts;",
        setup=parser_setup + FACTS,
        error="not a preparable statement",
    )
