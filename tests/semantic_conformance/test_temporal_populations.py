"""Calendar and filtered-window results against direct source queries."""

import pytest

from sqlctx import Dimension, Metric, Model, SemanticLayer


@pytest.fixture(params=["python", "rust"])
def layer(request):
    if request.param == "rust":
        pytest.importorskip("sqlctx_rs")
    layer = SemanticLayer(engine=request.param, auto_register=False, fallback=False)
    layer.add_model(
        Model(
            name="sales",
            table="raw_sales",
            primary_key="id",
            dimensions=[
                Dimension(name="ts", type="time", granularity="day"),
                Dimension(name="paid", type="boolean"),
            ],
            metrics=[Metric(name="total", agg="sum", sql="amount"), Metric(name="orders", agg="count")],
        )
    )
    layer.adapter.execute("""
        set timezone='UTC';
        create table raw_sales(id integer, ts timestamp, paid boolean, amount integer);
        insert into raw_sales values
            (1,'2024-01-30 12:00',true,10),(2,'2024-01-31 12:00',false,35),
            (3,'2024-02-01 02:00',true,20),(4,'2024-02-01 12:00',true,30),
            (5,'2024-02-02 14:00',false,40),(6,'2024-04-01 12:00',true,50);
    """)
    try:
        yield layer
    finally:
        layer.adapter.close()


def test_comparisons_filter_current_and_prior_aggregates_independently(layer):
    layer.add_metric(
        Metric(
            name="paid_change",
            type="time_comparison",
            base_metric="sales.total",
            comparison_type="mom",
            calculation="difference",
            filters=["sales.paid"],
        )
    )
    layer.add_metric(
        Metric(
            name="paid_per_prior_order",
            type="ratio",
            numerator="sales.total",
            denominator="sales.orders",
            offset_window="1 month",
            filters=["sales.paid"],
        )
    )
    expected = layer.adapter.execute("""
        with monthly as (
            select date_trunc('month',ts)::date as m, sum(amount) as total,
                   sum(amount) filter (where paid) as paid_total, count(*) filter (where paid) as paid_count
            from raw_sales group by 1
        )
        select c.m, c.total, c.paid_total - p.paid_total, c.paid_total / p.paid_count
        from monthly c left join monthly p on p.m=c.m-interval '1 month' order by 1
    """).fetchall()
    query = layer.compile(
        dimensions=["sales.ts__month"],
        metrics=["sales.total", "paid_change", "paid_per_prior_order"],
        order_by=["sales.ts__month"],
    )
    assert layer.adapter.execute(query).fetchall() == expected


@pytest.mark.parametrize(
    ("storage", "local_time"),
    [
        ("timestamp", "ts at time zone 'UTC' at time zone 'America/Los_Angeles'"),
        ("timestamptz", "ts at time zone 'America/Los_Angeles'"),
        ("date", "ts"),
    ],
)
def test_month_to_date_uses_already_local_bucket(layer, storage, local_time):
    layer.add_metric(Metric(name="mtd", type="cumulative", sql="sales.total", grain_to_date="month"))
    layer.adapter.execute(f"alter table raw_sales alter ts type {storage}")
    expected = layer.adapter.execute(f"""
        with daily as (select ({local_time})::date as d, sum(amount) as total from raw_sales group by 1)
        select d, total, sum(total) over (partition by year(d),month(d) order by d)
        from daily order by 1
    """).fetchall()
    query = layer.compile(
        dimensions=["sales.ts__day"],
        metrics=["sales.total", "mtd"],
        order_by=["sales.ts__day"],
        timezone="America/Los_Angeles",
    )
    assert layer.adapter.execute(query).fetchall() == expected


def test_explicit_subday_comparison_uses_exact_offset(layer):
    layer.add_metric(
        Metric(
            name="delta",
            type="time_comparison",
            base_metric="sales.total",
            time_offset="10 hours",
            calculation="difference",
        )
    )
    expected = layer.adapter.execute("""
        select c.ts, c.amount, c.amount-p.amount
        from raw_sales c left join raw_sales p on p.ts=c.ts-interval '10 hours' order by 1
    """).fetchall()
    query = layer.compile(dimensions=["sales.ts__hour"], metrics=["sales.total", "delta"], order_by=["sales.ts__hour"])
    assert layer.adapter.execute(query).fetchall() == expected
