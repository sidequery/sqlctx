"""A user's CTE takes precedence over a semantic model or physical table with the same name."""

import pytest

from sqlctx import Dimension, Metric, Model, SemanticLayer
from sqlctx.loaders import load_from_directory


@pytest.fixture(params=["python", "auto"])
def layer(request, tmp_path):
    with SemanticLayer(connection="duckdb:///:memory:", engine=request.param) as layer:
        layer.adapter.execute(
            "create table t as select * from (values (1,'w',10),(2,'w',30),(3,'e',80)) x(id,region,amount)"
        )
        layer.add_model(
            Model(
                name="orders",
                table="t",
                primary_key="id",
                dimensions=[Dimension(name="region", type="categorical")],
                metrics=[Metric(name="revenue", agg="sum", sql="amount")],
            )
        )
        (tmp_path / "v.sql").write_text("create view v as select region, sum(amount) as measure total from t")
        load_from_directory(layer, tmp_path)
        yield layer


@pytest.mark.parametrize(
    "sql, expected",
    [
        ("with orders as (select 17 as revenue) select revenue from orders", [(17,)]),
        ("with orders as (select 17 as revenue) select orders.revenue from orders", [(17,)]),
        ("with orders as (select 17 as revenue), b as (select revenue from orders) select revenue from b", [(17,)]),
        ("select * from (with orders as (select 17 as revenue) select revenue from orders) q", [(17,)]),
        ("with v as (select 17 as total) select total from v", [(17,)]),
        # The CTE's own query still reads the model.
        ("with orders as (select revenue from orders) select revenue from orders", [(120,)]),
        (
            "with recursive orders as (select 1 as revenue union all select revenue + 1 from orders where revenue < 3) "
            "select max(revenue) from orders",
            [(3,)],
        ),
        # A CTE named like the model's table must not replace the model's data.
        ("with t as (select 1 as id, 99 as amount) select revenue from orders", [(120,)]),
        (
            "with t as (select 'w' as region) select aggregate(total) from v where region in (select region from t)",
            [(40,)],
        ),
        (
            "with t as (select 'w' as region) "
            "select aggregate(total) at (where region in (select t.region from t)) from v",
            [(40,)],
        ),
    ],
)
def test_ctes_shadow_models_and_sources(layer, sql, expected):
    assert layer.sql(sql).fetchall() == expected
