"""Check calendar and metric populations using independent DuckDB queries."""

import json

import pytest
from test_catalog_host import execute, literal
from test_semantic_input_host import relation

SOURCE = {
    "version": 1,
    "models": [
        {
            "name": "sales",
            "table": "raw_sales",
            "primary_key": "id",
            "dimensions": [{"name": "ts", "type": "time"}, {"name": "paid", "type": "boolean"}],
            "metrics": [
                {"name": "total", "agg": "sum", "sql": "amount"},
                {"name": "mtd", "type": "cumulative", "sql": "total", "grain_to_date": "month"},
                {
                    "name": "paid_change",
                    "type": "time_comparison",
                    "base_metric": "total",
                    "comparison_type": "mom",
                    "calculation": "difference",
                    "filters": ["paid"],
                },
                {
                    "name": "paid_ratio",
                    "type": "ratio",
                    "numerator": "total",
                    "denominator": "total",
                    "offset_window": "1 month",
                    "filters": ["paid"],
                },
                {
                    "name": "change",
                    "type": "time_comparison",
                    "base_metric": "total",
                    "comparison_type": "prior_period",
                    "calculation": "difference",
                },
            ],
        }
    ],
}

SETUP = f"""
set timezone='UTC';
create table raw_sales(id integer, ts timestamp, paid boolean, amount integer);
insert into raw_sales values
    (1,'2024-01-31 12:00',true,10),(2,'2024-02-01 12:00',true,20),
    (3,'2024-02-02 12:00',true,30),(4,'2024-02-02 13:00',false,40),
    (5,'2024-04-01 12:00',true,50);
select * from sqlctx_load({literal(json.dumps(SOURCE))});
"""


def test_temporal_filters_apply_to_both_periods_without_affecting_total():
    query = {
        "metrics": ["sales.total", "sales.paid_change", "sales.paid_ratio"],
        "dimensions": ["sales.ts__month"],
    }
    expected, catalog, structured = execute(
        f"""
        with monthly as (
            select date_trunc('month',ts)::date as ts__month, sum(amount) as total,
                   sum(amount) filter (where paid) as paid_total
            from raw_sales group by 1
        )
        select m.ts__month, m.total, m.paid_total - p.paid_total as paid_change,
               m.paid_total / p.paid_total as paid_ratio
        from monthly m left join monthly p on p.ts__month=m.ts__month-interval '1 month' order by 1;
        semantic select sales.ts__month, sales.total, sales.paid_change, sales.paid_ratio
        from sales order by sales.ts__month;
        select * from {relation(query, SOURCE)} order by 1;
        """,
        setup=SETUP,
    )
    assert catalog == structured == expected


@pytest.mark.parametrize("grain", ["minute", "hour"])
def test_prior_period_at_subday_grain_respects_gaps(grain):
    field = f"ts__{grain}"
    query = {"metrics": ["sales.total", "sales.change"], "dimensions": [f"sales.{field}"]}
    expected, catalog, structured = execute(
        f"""
        with buckets as (
            select date_trunc('{grain}',ts) as bucket, sum(amount) as total from raw_sales group by 1
        )
        select b.bucket as {field}, b.total, b.total - p.total as change
        from buckets b left join buckets p on p.bucket=b.bucket-interval '1 {grain}' order by 1;
        semantic select sales.{field}, sales.total, sales.change from sales order by sales.{field};
        select * from {relation(query, SOURCE)} order by 1;
        """,
        setup=SETUP + "insert into raw_sales values (6, '2024-02-02 12:01', true, 1);",
    )
    assert catalog == structured == expected


@pytest.mark.parametrize(
    ("storage", "local_time"),
    [
        ("timestamp", "ts at time zone 'UTC' at time zone 'America/Los_Angeles'"),
        ("timestamptz", "ts at time zone 'America/Los_Angeles'"),
        ("date", "ts"),
    ],
)
def test_local_month_to_date_resets_on_first_local_day(storage, local_time):
    query = {
        "metrics": ["sales.total", "sales.mtd"],
        "dimensions": ["sales.ts__day"],
        "timezone": "America/Los_Angeles",
    }
    expected, structured = execute(
        f"""
        with days as (select ({local_time})::date as d, sum(amount) as total from raw_sales group by 1)
        select d as ts__day, total, sum(total) over (partition by year(d),month(d) order by d) as mtd
        from days order by 1;
        select * from {relation(query, SOURCE)} order by 1;
        """,
        setup=SETUP
        + "insert into raw_sales values (6, '2024-02-01 01:00', true, 1);"
        + f"alter table raw_sales alter ts type {storage};",
    )
    assert structured == expected
