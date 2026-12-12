# /// script
# dependencies = ["pytest"]
# ///
"""Check native measure populations in the DuckDB catalog and the JSON entrypoint."""

import json

import pytest
from test_catalog_host import execute, literal


def compare(models, seed, query, oracle):
    """Use the same model, filters and data in both routes and ordinary DuckDB SQL."""
    document = literal(json.dumps({"version": 1, "models": models}))
    projection = ", ".join(query["dimensions"] + query["metrics"])
    filters = " and ".join(f"({part})" for part in query.get("filters", []))
    where = f" where {filters}" if filters else ""
    statement = f"select {projection} from orders{where} order by 1 nulls last"
    results = execute(
        f"""
        {oracle} order by 1 nulls last;
        {statement};
        semantic {statement};
        select * from sqlctx_query_semantic_input({document}, {literal(json.dumps(query))})
        order by 1 nulls last;
        """,
        setup=f"{seed}\nselect * from sqlctx_load({document});",
    )
    expected, plain, semantic, structured = results
    assert expected
    assert plain == expected
    assert semantic == expected
    assert structured == expected


def test_uneven_bridge_multiplicity_preserves_formulas_and_statistics():
    models = [
        {
            "name": "orders",
            "table": "raw_orders",
            "primary_key": "id",
            "relationships": [
                {
                    "name": "products",
                    "type": "many_to_many",
                    "through": "items",
                    "through_foreign_key": "order_id",
                    "related_foreign_key": "product_id",
                    "primary_key": "id",
                }
            ],
            "metrics": [
                {"name": "revenue", "agg": "sum", "sql": "amount"},
                {"name": "order_count", "agg": "count"},
                {"name": "mean_amount", "agg": "avg", "sql": "amount"},
                {"name": "aov", "type": "ratio", "numerator": "revenue", "denominator": "order_count"},
                {"name": "doubled", "type": "derived", "sql": "revenue * 2"},
                {"name": "inline_mean", "type": "derived", "sql": "SUM(amount) / NULLIF(COUNT(*), 0)"},
                {"name": "spread", "agg": "stddev", "sql": "amount"},
                {"name": "dispersion", "agg": "variance", "sql": "amount"},
            ],
        },
        {
            "name": "items",
            "table": "raw_items",
            "primary_key": "id",
            "dimensions": [{"name": "order_id", "type": "numeric"}, {"name": "product_id", "type": "numeric"}],
        },
        {
            "name": "products",
            "table": "raw_products",
            "primary_key": "id",
            "dimensions": [{"name": "category", "type": "categorical"}],
        },
    ]
    compare(
        models,
        """
        create table raw_orders(id int, amount int);
        insert into raw_orders values (1, 10), (2, 30), (3, null), (4, 50);
        create table raw_products(id int, category varchar);
        insert into raw_products values (1, 'pens'), (2, 'pens'), (3, 'books');
        create table raw_items(id int, order_id int, product_id int);
        insert into raw_items values (1,1,1), (2,1,1), (3,1,2), (4,2,1), (5,2,3), (6,3,3);
        """,
        {
            "dimensions": ["products.category"],
            "metrics": [f"orders.{metric['name']}" for metric in models[0]["metrics"]],
        },
        """
        with members as (
            select distinct p.category, o.id, o.amount from raw_orders o
            left join raw_items i on i.order_id = o.id left join raw_products p on p.id = i.product_id
        )
        select category, sum(amount) as revenue, count(*) as order_count, avg(amount) as mean_amount,
               sum(amount)/count(*) as aov, sum(amount)*2 as doubled, sum(amount)/count(*) as inline_mean,
               stddev(amount) as spread, variance(amount) as dispersion
        from members group by category
        """,
    )


CUSTOMERS = {
    "name": "customers",
    "table": "raw_customers",
    "primary_key": "id",
    "dimensions": [
        {"name": "region", "type": "categorical"},
        {"name": "label", "type": "categorical", "sql": "coalesce(region, 'unknown')"},
    ],
    "relationships": [
        {"name": "orders", "type": "one_to_many", "foreign_key": "cid"},
        {"name": "refunds", "type": "one_to_many", "foreign_key": "cid"},
    ],
}
ORDERS = {
    "name": "orders",
    "table": "raw_orders",
    "primary_key": "id",
    "dimensions": [{"name": "sku", "type": "categorical"}],
    "metrics": [
        {"name": "revenue", "agg": "sum", "sql": "amount"},
        {"name": "order_count", "agg": "count"},
        {"name": "priced", "agg": "count", "sql": "amount"},
        {"name": "skus", "agg": "count_distinct", "sql": "sku"},
    ],
}
REFUNDS = {
    "name": "refunds",
    "table": "raw_refunds",
    "primary_key": "id",
    "dimensions": [{"name": "reason", "type": "categorical"}],
    "metrics": [{"name": "refund_count", "agg": "count"}],
}
SEED = """
create table raw_customers(id int, region varchar);
insert into raw_customers values (1,'west'), (2,'north'), (3,'east'), (4,null);
create table raw_orders(id varchar, cid int, amount int, sku varchar);
insert into raw_orders values ('a|b',1,10,'c'), ('a',1,20,'b|c'), ('d',3,null,'a'),
                              ('e',4,40,'x'), ('f',null,30,'y');
create table raw_refunds(id int, cid int, reason varchar);
insert into raw_refunds values (1,1,'x'), (2,1,'x'), (3,1,'y'), (4,2,'y');
"""


def test_absent_sibling_restores_counts_but_preserves_null_sums():
    compare(
        [CUSTOMERS, ORDERS, REFUNDS],
        SEED,
        {
            "dimensions": ["customers.region"],
            "metrics": ["orders.revenue", "orders.order_count", "orders.priced", "orders.skus", "refunds.refund_count"],
        },
        """
        with facts as (
            select c.region, o.amount, o.sku, 1 as sale, 0 as refund
            from raw_orders o left join raw_customers c on c.id = o.cid
            union all
            select c.region, null, null, 0, 1 from raw_refunds r left join raw_customers c on c.id = r.cid
        )
        select region, sum(amount) as revenue, count(*) filter (where sale=1) as order_count,
               count(amount) as priced, count(distinct sku) as skus, count(*) filter (where refund=1) as refund_count
        from facts group by region
        """,
    )


def test_sibling_fanout_uses_tuple_identity_even_when_strings_contain_delimiters():
    compare(
        [CUSTOMERS, {**ORDERS, "primary_key": ["id", "sku"]}, REFUNDS],
        SEED,
        {"dimensions": ["refunds.reason"], "metrics": ["orders.revenue", "orders.order_count", "orders.skus"]},
        """
        with reasons as (select distinct cid, reason from raw_refunds)
        select r.reason, sum(o.amount) as revenue, count(*) as order_count, count(distinct sku) as skus
        from raw_orders o left join reasons r on o.cid = r.cid group by r.reason
        """,
    )


def test_distinct_identity_uses_the_typed_tuple_without_fanout():
    orders = {
        **ORDERS,
        "primary_key": ["id", "sku"],
        "metrics": [{"name": "identities", "agg": "count_distinct"}],
    }
    compare(
        [CUSTOMERS, orders, REFUNDS],
        SEED,
        {"dimensions": ["customers.region"], "metrics": ["orders.identities"]},
        """
        select c.region, count(distinct (o.id, o.sku)) as identities
        from raw_orders o left join raw_customers c on c.id = o.cid group by c.region
        """,
    )


@pytest.mark.parametrize("metric", ["revenue", "order_count"])
def test_unknown_identity_refuses_fanout(metric):
    orders = {key: value for key, value in ORDERS.items() if key != "primary_key"}
    document = literal(json.dumps({"version": 1, "models": [CUSTOMERS, orders, REFUNDS]}))
    query = literal(json.dumps({"dimensions": ["refunds.reason"], "metrics": [f"orders.{metric}"]}))
    for statement in [
        f"select refunds.reason, orders.{metric} from orders",
        f"semantic select refunds.reason, orders.{metric} from orders",
        f"select * from sqlctx_query_semantic_input({document}, {query})",
    ]:
        execute(
            statement,
            setup=f"{SEED}\nselect * from sqlctx_load({document});",
            error="no primary key",
            error_excludes=["SQL parse error"],
        )


@pytest.mark.parametrize(
    "predicate",
    [
        "customers.region is null",
        "customers.region is null or (orders.sku is null and orders.sku is not null)",
        "coalesce(customers.region, 'missing') = 'missing'",
        "customers.region is null or customers.region = 'east'",
        "(customers.region is null or customers.region = 'west') and customers.label is null",
        "customers.label is null",
        "customers.region = 'west'",
    ],
)
def test_join_filter_preserves_null_extended_rows(predicate):
    compare(
        [CUSTOMERS, ORDERS, REFUNDS],
        SEED,
        {"dimensions": ["customers.region"], "metrics": ["orders.revenue"], "filters": [predicate]},
        f"""
        with customers as (select id, region, coalesce(region, 'unknown') as label from raw_customers)
        select customers.region, sum(orders.amount) as revenue
        from raw_orders orders left join customers on customers.id=orders.cid
        where {predicate} group by customers.region
        """,
    )


@pytest.mark.parametrize(
    ("kind", "predicate"),
    [
        ("left", "customers.region = 'west'"),
        ("right", "orders.sku = 'x'"),
        ("full", "customers.region = 'west'"),
    ],
)
def test_explicit_outer_join_does_not_turn_where_into_on(kind, predicate):
    customer = {**CUSTOMERS, "relationships": []}
    relationship = {"name": "customers", "type": "many_to_one", "foreign_key": "cid", "metadata": {"bsl_how": kind}}
    orders = {**ORDERS, "relationships": [relationship]}
    compare(
        [orders, customer],
        SEED,
        {"dimensions": ["customers.region"], "metrics": ["orders.revenue"], "filters": [predicate]},
        f"""
        select customers.region, sum(orders.amount) as revenue
        from raw_orders orders {kind} join raw_customers customers on customers.id=orders.cid
        where {predicate} group by customers.region
        """,
    )
