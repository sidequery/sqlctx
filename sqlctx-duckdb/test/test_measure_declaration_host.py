"""Define measures from physical rows with SQLCtx as the only loaded extension."""

import pytest
from test_catalog_host import execute

ORDERS = """
create table orders(id integer, region varchar, amount integer);
insert into orders values (1, 'west', 10), (2, 'west', 30), (3, 'east', 80);
"""


@pytest.mark.parametrize("native_grammar", [False, True])
def test_measure_declaration_recomputes_average(native_grammar):
    if native_grammar and not execute("select version() as v", setup="")[0][0]["v"].startswith("v2"):
        pytest.skip("Native grammar requires DuckDB 2")
    grammar = (
        "set active_grammar_extensions=['sqlctx']; set allow_parser_override_extension='default';"
        if native_grammar
        else ""
    )
    results = execute(
        """
        select region, aggregate(aov) as value from yard_sales order by region;
        select aggregate(aov) as value from yard_sales;
        select region, aov from yard_sales order by region;
        select aov from yard_sales;
        show metrics from yard_sales;
        """,
        setup=ORDERS + grammar + "create view yard_sales as select region, avg(amount) as measure aov from orders;",
    )
    assert results[0] == [{"region": "east", "value": 80}, {"region": "west", "value": 20}]
    assert results[1] == [{"value": 40}]
    assert results[2] == [{"region": "east", "aov": 80}, {"region": "west", "aov": 20}]
    assert results[3] == [{"aov": 40}]
    assert any("aov" in row.values() for row in results[4])


def test_plain_window_measures_keep_the_declaring_views_frame():
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2"):
        pytest.skip("Native AT syntax requires DuckDB 2")
    running, grouped, totals = execute(
        """
        select id, running_total from window_sales order by id;
        select region, aggregate(revenue) as amounts, aggregate("Overall sales") as rolled
        from window_sales group by region order by region;
        select aggregate("Overall sales") as rolled, aggregate("Overall sales") at (all) as recomputed
        from window_sales;
        """,
        setup=ORDERS
        + """
        create view window_sales as select id, region,
            sum(amount::double) as measure revenue,
            sum(amount::double) over (order by id) as measure running_total,
            sum(amount::double) over () as measure "Overall sales"
        from orders;
        """,
    )
    assert running == [{"id": 1, "running_total": 10}, {"id": 2, "running_total": 40}, {"id": 3, "running_total": 120}]
    assert grouped == [
        {"region": "east", "amounts": 80, "rolled": 120},
        {"region": "west", "amounts": 40, "rolled": 240},
    ]
    assert totals == [{"rolled": 360, "recomputed": 120}]


def test_descending_discrete_measure_preserves_rank_at_integral_boundary():
    (rows,) = execute(
        "select aggregate(middle_desc) as descending_value, aggregate(middle_asc) as ascending_value from ranks;",
        setup=ORDERS
        + """
        insert into orders values (4, 'east', 100);
        create view ranks as select
            percentile_disc(0.5) within group (order by id desc) as measure middle_desc,
            percentile_disc(0.5) within group (order by id asc) as measure middle_asc
        from orders;
        """,
    )
    assert rows == [{"descending_value": 3, "ascending_value": 2}]


def test_measure_inputs_keep_join_qualifiers_and_filters():
    results = execute(
        """
        select bucket, weighted from priced order by bucket;
        select aggregate(weighted) as total from priced;
        """,
        setup=ORDERS
        + """
        create table adjustments as select * from (values (1, 3), (2, 4), (3, 2)) a(id, amount);
        create view priced as
        select upper(o.region) as bucket, avg(o.amount * a.amount) as /* marker */ measure weighted
        from orders o join adjustments a on o.id = a.id where o.id > 1;
        """,
    )
    assert results[0] == [{"bucket": "EAST", "weighted": 160}, {"bucket": "WEST", "weighted": 120}]
    assert results[1] == [{"total": 140}]


def test_count_star_and_ordinary_measure_aliases():
    results = execute(
        """
        select n from counted;
        select measure, "a/*b" as words from ordinary;
        select aggregate([1,2,3], 'sum')::bigint as total;
        """,
        setup=ORDERS
        + """
        create view counted as select count(*) as measure n from orders;
        create view ordinary as select 'AS MEASURE n' as "a/*b", 5 as measure, from (values (1)) t(i);
        """,
    )
    assert results == [[{"n": 3}], [{"measure": 5, "words": "AS MEASURE n"}], [{"total": 6}]]


def test_distinct_and_filtered_measures_share_live_source():
    results = execute(
        """
        select regions, west from summary;
        insert into orders values (4, 'west', 20);
        select regions, west from summary;
        """,
        setup=ORDERS
        + """
        create view summary as select count(distinct region) as measure regions,
            sum(amount) filter (where region = 'west') as measure west from orders;
        """,
    )
    assert [[int(row["regions"]), int(row["west"])] for rows in results for row in rows] == [[2, 40], [2, 60]]


def test_formula_can_reference_other_measures():
    results = execute(
        "select aggregate(aov) as value from sales;",
        setup=ORDERS
        + """
        create view sales as select sum(amount) as measure amount, count(*) as measure orders,
            amount / nullif(orders, 0) as measure aov from orders;
        """,
    )
    assert results == [[{"value": 40}]]


def test_grouped_measure_declaration_preserves_its_grain():
    results = execute(
        "select region, aggregate(aov) as value from grouped order by region;",
        setup=ORDERS + "create view grouped as select region, avg(amount) as measure aov from orders group by region;",
    )
    assert results == [[{"region": "east", "value": 80}, {"region": "west", "value": 20}]]


def test_scalar_export_state_preserves_type_and_grouped_view_visibility():
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2"):
        pytest.skip("Exported measure states require DuckDB 2")
    results = execute(
        """
        select finalize(state)::bigint as total
        from (select aggregate(revenue) export_state as state from sales);
        select sqlctx_finalize(state) as n
        from (select aggregate(n) filter (where false) export_state as state from sales);
        delete from orders;
        select finalize(state) as n
        from (select aggregate(n) export_state as state from sales);
        """,
        setup=ORDERS
        + """
        create view sales as select region, sum(amount) as measure revenue, count(*) as measure n from orders;
        """,
    )
    # The global group exists on empty input, so its COUNT state finalizes to zero.
    assert results == [[{"total": 120}], [{"n": 0}], [{"n": 0}]]


def test_star_preserves_interleaved_view_fields():
    rows = execute(
        "select * from summary order by region;",
        setup=ORDERS
        + """
        create view summary as select avg(amount) as measure aov, region, count(*) as measure n from orders;
        """,
    )[0]
    assert list(rows[0]) == ["aov", "region", "n"]
    assert rows == [{"aov": 80, "region": "east", "n": 1}, {"aov": 20, "region": "west", "n": 2}]


@pytest.mark.parametrize(
    ("projection", "expected"),
    [
        (
            "o.*",
            [
                {"id": 1, "region": "west", "amount": 10},
                {"id": 2, "region": "west", "amount": 30},
                {"id": 3, "region": "east", "amount": 80},
            ],
        ),
        (
            "o.* replace (upper(o.region) as region)",
            [
                {"id": 1, "region": "WEST", "amount": 10},
                {"id": 2, "region": "WEST", "amount": 30},
                {"id": 3, "region": "EAST", "amount": 80},
            ],
        ),
        (
            "o.* rename (region as area)",
            [
                {"id": 1, "area": "west", "amount": 10},
                {"id": 2, "area": "west", "amount": 30},
                {"id": 3, "area": "east", "amount": 80},
            ],
        ),
    ],
)
@pytest.mark.parametrize("joined", [False, True])
def test_declaration_wildcards_preserve_expressions_and_qualifiers(tmp_path, projection, expected, joined):
    database = tmp_path / "wildcards.duckdb"
    columns = ", ".join(expected[0])
    query = f"select {columns} from summary order by id; select aov, n from summary;"
    source = "orders o join adjustments a on o.id = a.id" if joined else "orders o"
    results = execute(
        query,
        database=database,
        setup=ORDERS
        + f"""
        create table adjustments as select id, 999 as amount from orders;
        create view summary as select avg(o.amount) as measure aov, {projection}, count(*) as measure n
            from {source};
        """,
    )
    assert results == [expected, [{"aov": 40, "n": 3}]]
    # Expanded expressions, aliases and measure positions must also survive storage.
    assert execute(query, setup="", database=database, readonly=True) == results


def test_bare_sum_requires_explicit_measure_evaluation_after_reopen(tmp_path):
    database = tmp_path / "sales.duckdb"
    execute(
        "select sum(revenue) from sales;",
        setup=ORDERS + "create view sales as select region, sum(amount) as measure revenue from orders;",
        database=database,
        error="Use AGGREGATE(",
    )
    execute("select sum(revenue) from sales;", setup="", database=database, readonly=True, error="Use AGGREGATE(")
    assert (
        int(execute("select aggregate(revenue) as total from sales;", setup="", database=database)[0][0]["total"])
        == 120
    )


def test_aggregate_recomputes_measures_at_requested_grain():
    results = execute(
        """
        select region, aggregate(revenue) as total from sales group by region order by region;
        select aggregate(revenue) as total from sales;
        select region, aggregate(revenue) as total from sales where region='west' group by region;
        select region, aggregate(revenue) as total from sales group by rollup(region) order by region nulls last;
        select aggregate(revenue)/aggregate(units) as average from sales;
        """,
        setup=ORDERS
        + "create view sales as select region, sum(amount) as measure revenue, sum(1) as measure units from orders;",
    )
    for rows in results:
        for row in rows:
            if "total" in row:
                row["total"] = int(row["total"])
    assert results == [
        [{"region": "east", "total": 80}, {"region": "west", "total": 40}],
        [{"total": 120}],
        [{"region": "west", "total": 40}],
        [{"region": "east", "total": 80}, {"region": "west", "total": 40}, {"region": None, "total": 120}],
        [{"average": 40}],
    ]


@pytest.mark.parametrize(
    "expression",
    [
        "sum(aov)",
        "avg(revenue)",
        "count(revenue)",
        "sum(distinct revenue)",
        "sum(revenue + 1)",
        "sum(aggregate(revenue))",
        "sum(revenue) over ()",
        "sum(revenue) filter (where region='west')",
    ],
)
def test_ambiguous_measure_reaggregation_has_actionable_error(expression):
    execute(
        f"select {expression} from sales;",
        setup=ORDERS
        + "create view sales as select region, sum(amount) as measure revenue, avg(amount) as measure aov from orders;",
        error="Use AGGREGATE(",
    )


def test_ordinary_aggregates_over_explicit_result_grain_remain_composable():
    results = execute(
        """
        select sum(total) as total from (select region, aggregate(revenue) as total from sales group by region);
        select avg(value) as average_of_regions from (select region, aggregate(aov) as value from sales group by region);
        select aggregate(revenue) as total from regional_sales;
        select sum(amount) as total from orders;
        """,
        setup=ORDERS
        + """
        create view sales as select region, sum(amount) as measure revenue, avg(amount) as measure aov from orders;
        create view regional_sales as select region, sum(amount) as measure revenue from orders group by region;
        """,
    )
    for rows in results:
        for row in rows:
            if "total" in row:
                row["total"] = int(row["total"])
    assert results == [[{"total": 120}], [{"average_of_regions": 50}], [{"total": 120}], [{"total": 120}]]


SEMANTIC_ORDERS = (
    ORDERS
    + """
MODEL order_model FROM orders (
    primary key(id)
    region
    sum(amount) AS revenue
    count(*) AS n
    revenue / n AS aov
);
"""
)


@pytest.mark.parametrize("grouping", ["region", "1", "grouping sets ((1))"])
def test_semantic_ratio_reaggregation_accepts_one_row_per_group(grouping):
    rows = execute(
        f"select region, sum(aov) as average from semantic.order_model group by {grouping} order by region;",
        setup=SEMANTIC_ORDERS,
    )[0]
    assert rows == [{"region": "east", "average": 80}, {"region": "west", "average": 20}]


@pytest.mark.parametrize("grouping", ["rollup(region)", "rollup(1)", "grouping sets ((1), ())"])
def test_semantic_ratio_reaggregation_rejects_grain_reducing_groups(grouping):
    execute(
        f"select region, sum(aov) as average from semantic.order_model group by {grouping};",
        setup=SEMANTIC_ORDERS,
        error="re-aggregates metric",
    )
