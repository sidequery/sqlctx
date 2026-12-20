"""One fact population per source, including mixed model and measure-view joins."""

import json

import pytest
from test_catalog_host import execute, literal

FACTS = """
create table raw_orders(id int, region varchar, gross int);
insert into raw_orders values (1,'W',100),(2,'E',100),(3,'W',70);
create table raw_lines(id int, order_id int, sku varchar, amount int);
insert into raw_lines values (1,1,'A',5),(2,1,'A',5),(3,1,'B',20),(4,2,'B',9),(5,99,'A',11);
"""
ORDERS = """
model orders from raw_orders (
    primary key (id)
    id
    region
    sum(gross) as revenue
    count(*) as n_orders
);
"""
LINES = """
model lines from raw_lines (
    primary key (id)
    id
    order_id
    sku
    sum(amount) as sales
    count(*) as n_lines
);
"""
ORDER_VIEW = """
create view orders as select id, region, sum(gross) as measure revenue, count(*) as measure n_orders from raw_orders;
"""
LINE_VIEW = """
create view lines as select id, order_id, sku, sum(amount) as measure sales, count(*) as measure n_lines from raw_lines;
"""
TOTALS = """
select aggregate(o.revenue)::bigint as revenue, aggregate(l.sales)::bigint as sales,
       aggregate(o.n_orders) as n_orders, aggregate(l.n_lines) as n_lines, count(*) as pairs
"""
JOIN = " from orders o join lines l on o.id = l.order_id"
STORE = "set yardstick_definition_table='memory.main.definitions';"


@pytest.fixture(scope="module", autouse=True)
def native():
    if not execute("select version() as v", setup="")[0][0]["v"].startswith("v2."):
        pytest.skip("Inline measure declarations require DuckDB 2")


@pytest.mark.parametrize("store", ["", STORE], ids=["local", "shared"])
@pytest.mark.parametrize(
    "definitions",
    [ORDER_VIEW + LINE_VIEW, ORDERS + LINE_VIEW, ORDER_VIEW + LINES, ORDERS + LINES],
    ids=["both-views", "order-model", "line-model", "both-models"],
)
def test_join_membership_at_different_grains(store, definitions):
    # Two equal orders and two identical line amounts rule out SUM(DISTINCT).
    queries = [
        (JOIN, (200, 39, 2, 4, 4)),
        (JOIN + " where l.sku='A'", (100, 10, 1, 2, 2)),
        (JOIN + " where o.region='E'", (100, 9, 1, 1, 1)),
        (" from lines l join orders o on l.order_id=o.id", (200, 39, 2, 4, 4)),
        (JOIN.replace(" join ", " left join "), (270, 39, 3, 4, 5)),
        (JOIN + " where false", (None, None, 0, 0, 0)),
    ]
    rows = execute(";\n".join(TOTALS + suffix for suffix, _ in queries) + ";", setup=FACTS + store + definitions)
    assert [tuple(result[0].values()) for result in rows] == [expected for _, expected in queries]


@pytest.mark.parametrize("store", ["", STORE], ids=["local", "shared"])
@pytest.mark.parametrize("orders", [ORDER_VIEW, ORDERS], ids=["view", "model"])
def test_join_visibility_and_explicit_context_reset(store, orders):
    context = "select (aggregate(o.revenue) at (all))::bigint as revenue, aggregate(l.sales)::bigint as sales"
    grouped = "select l.sku, aggregate(o.revenue)::bigint as revenue, aggregate(l.sales)::bigint as sales"
    reset, groups = execute(
        context + JOIN + " where l.sku='A';" + grouped + JOIN + " group by l.sku order by l.sku;",
        setup=FACTS + store + orders + LINE_VIEW,
    )
    assert reset == [{"revenue": 270, "sales": 10}]
    # SKU is neither an order dimension nor a join key. It groups line sales,
    # while each group sees all matching orders, excluding the unmatched one.
    assert groups == [{"sku": "A", "revenue": 200, "sales": 10}, {"sku": "B", "revenue": 200, "sales": 29}]


@pytest.mark.parametrize("store", ["", STORE], ids=["local", "shared"])
@pytest.mark.parametrize("orders", [ORDERS, ORDER_VIEW], ids=["model", "view"])
def test_dimension_only_model_is_resolved_in_measure_joins(store, orders):
    setup = (
        FACTS
        + store
        + orders
        + """
        create table raw_customers as select * from (values (1,'a'), (3,'b')) c(id, label);
        model customers from raw_customers (
            primary key (id)
            id
            upper(label) as code
        );
        """
    )
    total, filtered, qualified = execute(
        """
        select aggregate(o.revenue)::bigint as total from orders o join customers c on o.id=c.id;
        select aggregate(o.revenue)::bigint as total from customers c join orders o on o.id=c.id where c.code='B';
        with raw_customers as (select 2 as id, 'x' as label)
        select aggregate(o.revenue)::bigint as total from orders o join semantic.customers c on o.id=c.id;
        """,
        setup=setup,
    )
    assert total == qualified == [{"total": 170}]
    assert filtered == [{"total": 70}]


@pytest.mark.parametrize("store", ["", STORE], ids=["local", "shared"])
def test_model_and_measure_filter_contexts(store):
    setup = FACTS + store + ORDERS + LINE_VIEW
    query = (
        "select o.revenue::bigint as bare_model, aggregate(o.revenue)::bigint as filtered_model, "
        "l.sales::bigint as bare_view, aggregate(l.sales)::bigint as filtered_view" + JOIN + " where l.sku='A'"
    )
    actual, inspection = execute(
        f"{query}; select sqlctx_explain({literal(query)}) as report, sqlctx_rewrite_sql({literal(query)}) as sql;",
        setup=setup,
    )
    assert actual == [{"bare_model": 100, "filtered_model": 100, "bare_view": 50, "filtered_view": 10}]
    report = json.loads(inspection[0]["report"])
    assert report["sql"] == inspection[0]["sql"]
    assert {
        (e["metric"], e["form"], e["filter_context"]) for e in report["events"] if e["kind"] == "metric_filter_context"
    } == {
        ("orders.revenue", "bare", "caller"),
        ("orders.revenue", "aggregate", "caller"),
        ("lines.sales", "bare", "declared"),
        ("lines.sales", "aggregate", "caller"),
    }
    assert execute(report["sql"], setup=setup) == [actual]


@pytest.mark.parametrize("store", ["", STORE], ids=["local", "shared"])
def test_mixed_join_groups_by_connected_keys_and_rebinds(store):
    query = (
        "select o.id, aggregate(o.revenue)::bigint as revenue, aggregate(l.sales)::bigint as sales"
        + JOIN
        + " where l.sku = $1 group by o.id order by o.id"
    )
    first, second = execute(
        f"prepare totals as {query}; execute totals('A'); execute totals('B');",
        setup=FACTS + store + ORDERS + LINE_VIEW,
    )
    assert first == [{"id": 1, "revenue": 100, "sales": 10}]
    assert second == [{"id": 1, "revenue": 100, "sales": 20}, {"id": 2, "revenue": 100, "sales": 9}]


@pytest.mark.parametrize("store", ["", STORE], ids=["local", "shared"])
@pytest.mark.parametrize("shadow", ["", "create table orders as from raw_orders;"], ids=["model", "same-name-table"])
def test_bare_model_metric_keeps_its_name_and_join_filter(store, shadow):
    query = "select revenue, aggregate(l.sales) " + JOIN + " where l.sku = 'A'"
    actual, inspection = execute(
        f"{query}; select sqlctx_rewrite_sql({literal(query)}) as sql;",
        setup=FACTS + store + ORDERS + LINE_VIEW + shadow,
    )
    assert list(actual[0]) == ["revenue", "sales"]
    assert tuple(map(int, actual[0].values())) == (100, 10)
    assert execute(inspection[0]["sql"], setup=FACTS + store + ORDERS + LINE_VIEW + shadow) == [actual]


def test_explain_uses_the_same_physical_shadowing_as_execution():
    physical, cte, semantic = execute(
        """
        explain select revenue from orders;
        explain with orders as (select 1 as revenue) select revenue from orders;
        explain select revenue from semantic.orders;
        """,
        setup=FACTS + ORDERS + LINE_VIEW + "create table orders(revenue int);",
    )
    for plan in (physical, cte):
        assert "SQLCtx filter context" not in plan[0]["explain_value"]
    assert "orders.revenue (bare) = caller" in semantic[0]["explain_value"]


FILTERED = "select aggregate(o.revenue), aggregate(l.sales)" + JOIN + " where l.sku = 'A'"


@pytest.mark.parametrize("store", ["", STORE], ids=["local", "shared"])
def test_mixed_join_preserves_membership_and_names_in_statement_containers(store):
    results = execute(
        f"""
        select revenue, sales from ({FILTERED}) s;
        with s as ({FILTERED.replace("aggregate(o.revenue)", "o.revenue")}) select revenue, sales from s;
        create view totals as {FILTERED};
        select revenue, sales from totals;
        create table persisted as {FILTERED};
        insert into persisted {FILTERED};
        select revenue, sales from persisted;
        {FILTERED} union all {FILTERED};
        """,
        setup=FACTS + store + ORDERS + LINE_VIEW,
    )
    assert [[tuple(map(int, row.values())) for row in rows] for rows in results] == [
        [(100, 10)] * n for n in (1, 1, 1, 2, 2)
    ]


@pytest.mark.parametrize("store", ["", STORE], ids=["local", "shared"])
def test_mixed_join_bare_having_uses_caller_context(store):
    rejected, accepted, named = execute(
        f"""
        {FILTERED} having o.revenue > 150;
        {FILTERED} having revenue between 90 and 150;
        {FILTERED.replace("aggregate(o.revenue)", "o.revenue as total")} having total > 150;
        """,
        setup=FACTS + store + ORDERS + LINE_VIEW,
    )
    assert rejected == named == []
    assert tuple(map(int, accepted[0].values())) == (100, 10)


@pytest.mark.parametrize("store", ["", STORE], ids=["local", "shared"])
def test_caller_ctes_qualifiers_and_trivia_cannot_change_model_inputs(store):
    results = execute(
        f"""
        with raw_orders as (select 1 as id, 'W' as region, 555 as gross) {FILTERED};
        {FILTERED} /* AS MEASURE here */;
        {FILTERED} and ' AS MEASURE ' is not null;
        {FILTERED.replace("orders o", "memory.semantic.orders o")};
        select aggregate(semantic.orders.revenue), aggregate(semantic.lines.sales)
        from semantic.orders join semantic.lines on semantic.orders.id = semantic.lines.order_id
        where semantic.lines.sku = 'A';
        select aggregate(SEMANTIC.orders.revenue), aggregate(SEMANTIC.lines.sales)
        from SEMANTIC.orders join SEMANTIC.lines on SEMANTIC.orders.id = SEMANTIC.lines.order_id
        where SEMANTIC.lines.sku = 'A';
        """,
        setup=FACTS + store + ORDERS + LINE_VIEW,
    )
    assert [tuple(map(int, rows[0].values())) for rows in results] == [(100, 10)] * 6


@pytest.mark.parametrize("store", ["", STORE], ids=["local", "shared"])
def test_mixed_join_only_needs_referenced_metrics_and_dependencies(store):
    setup = (
        FACTS
        + store
        + ORDERS.replace("count(*) as n_orders", "count(*) as n_orders\n    revenue / n_orders as aov")
        + LINE_VIEW
        + """
        metric (name other, model orders, agg sum, sql gross, public false);
        metric (name rolling, model orders, type cumulative, sql gross, window '7 days');
        """
    )
    simple, derived = execute(f"{FILTERED}; {FILTERED.replace('o.revenue', 'o.aov')};", setup=setup)
    assert tuple(map(int, simple[0].values())) == tuple(map(int, derived[0].values())) == (100, 10)
    # USING / CROSS JOIN with no metrics referenced on orders must not pull in
    # unrelated private or cumulative metrics.
    using_setup = (
        setup + "create view lines_by_id as select order_id as id, sku, sum(amount) as measure sales from raw_lines;"
    )
    using_rows, cross_rows = execute(
        """
        select aggregate(l.sales)::bigint as sales
        from orders o join lines_by_id l using (id)
        where l.sku = 'A';
        select aggregate(l.sales)::bigint as sales
        from orders o cross join lines l
        where l.sku = 'A';
        """,
        setup=using_setup,
    )
    assert using_rows == [{"sales": 10}]
    assert cross_rows == [{"sales": 21}]
    # SELECT * on a model with private metrics omits the private metric instead
    # of failing the measure-source translation.
    (star_rows,) = execute(
        "select o.* exclude (revenue, n_orders), aggregate(o.revenue)::bigint as rev, "
        "aggregate(l.sales)::bigint as sales" + JOIN + " where o.region = 'E' group by o.id, o.region;",
        setup=FACTS
        + store
        + ORDERS
        + LINE_VIEW
        + "metric (name other, model orders, agg sum, sql gross, public false);",
    )
    assert star_rows == [{"id": 2, "region": "E", "rev": 100, "sales": 9}]
    execute(FILTERED.replace("o.revenue", "o.rolling"), setup=setup, error="cannot be evaluated over input rows")


@pytest.mark.parametrize("store", ["", STORE], ids=["local", "shared"])
def test_measure_view_as_membership_filter_without_projecting_its_measures(store):
    (rows,) = execute(
        "select o.revenue, o.n_orders" + JOIN + " where l.sku = 'A';",
        setup=FACTS + store + ORDERS + LINE_VIEW,
    )
    assert tuple(map(int, rows[0].values())) == (100, 1)


@pytest.mark.parametrize("store", ["", STORE], ids=["local", "shared"])
def test_quoted_model_metric_uses_caller_context(store):
    (rows,) = execute(
        'select o."Gross Sales", aggregate(l.sales)' + JOIN + " where l.sku = 'A';",
        setup=FACTS + store + ORDERS.replace("as revenue", 'as "Gross Sales"') + LINE_VIEW,
    )
    assert list(rows[0]) == ["Gross Sales", "sales"]
    assert tuple(map(int, rows[0].values())) == (100, 10)


def test_three_part_struct_access_not_wrapped_as_model_metric():
    (rows,) = execute(
        "select t.o.revenue as nested, aggregate(o.revenue) as metric "
        "from orders o join (select 1 as id, {'revenue': 7} as o) t on o.id = t.id;",
        setup=FACTS + ORDERS + LINE_VIEW,
    )
    assert [(int(r["nested"]), int(r["metric"])) for r in rows] == [(7, 100)]


def test_yardstick_table_function_rejects_null_sql():
    execute("select * from yardstick(NULL);", error="cannot be NULL")
