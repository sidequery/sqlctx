"""Compile validated Explore and saved-query contracts with the native parser."""

import pytest

from sqlctx import Dimension, Explore, Metric, Model, Parameter, SavedQuery, Segment, SemanticLayer
from sqlctx.core.consumption import expression_field_references, qualify_order_by_fields
from sqlctx.runtime import authoring_engine

pytest.importorskip("sqlctx_rs")


def test_catalog_binds_correlated_fields_and_preserves_order_modifiers():
    with authoring_engine("rust"):
        assert expression_field_references(
            ["exists (select 1 from regions as r where r.code = orders.region)"], "orders"
        ) == {"orders.region"}
        assert qualify_order_by_fields(["region DESC, revenue ASC NULLS FIRST"], "orders") == [
            "orders.region DESC",
            "orders.revenue ASC NULLS FIRST",
        ]


def test_explore_and_saved_query_validate_and_execute():
    layer = SemanticLayer(engine="rust", fallback=False, auto_register=False)
    try:
        layer.adapter.execute("create table orders (id integer, region varchar, amount integer, active boolean)")
        layer.adapter.execute(
            "insert into orders values (1, 'O''Brien', 5, true), (2, 'O''Brien', 10, false), "
            "(3, 'O''Brien', -1, true), (4, 'West', 30, true)"
        )
        layer.add_model(
            Model(
                name="orders",
                table="orders",
                primary_key="id",
                dimensions=[Dimension(name="region", type="categorical"), Dimension(name="amount", type="numeric")],
                metrics=[Metric(name="revenue", agg="sum", sql="amount")],
                segments=[Segment(name="active", sql="{% if area %}{model}.active{% else %}false{% endif %}")],
            )
        )
        with pytest.warns(DeprecationWarning):
            layer.graph.add_parameter(Parameter(name="area", type="string"))
        layer.add_explore(
            Explore(
                name="sales",
                model="orders",
                default_metrics=["revenue"],
                default_dimensions=["region"],
                allowed_filter_fields=["region"],
                allowed_order_by=["revenue"],
                default_order_by=["revenue DESC"],
                filters=["amount > 0"],
            )
        )
        layer.add_saved_query(
            SavedQuery(
                name="active_sales",
                explore="sales",
                metrics=["revenue"],
                dimensions=["region"],
                order_by=["revenue DESC"],
                segments=["active"],
                filters=["{% if area %}region = '{{ area }}'{% endif %}"],
                parameters={"area": "O'Brien"},
            )
        )
        assert layer.adapter.execute(layer.compile(explore="sales")).fetchall() == [("West", 30), ("O'Brien", 15)]
        assert layer.adapter.execute(layer.compile(saved_query="active_sales")).fetchall() == [("O'Brien", 5)]
        with pytest.raises(ValueError, match="does not allow filter field"):
            layer.compile(explore="sales", filters=["amount > 1"])
        with pytest.raises(ValueError, match="does not allow ordering"):
            layer.compile(explore="sales", order_by=["region DESC"])
        with pytest.raises(ValueError, match="invalid filter expression"):
            layer.add_saved_query(
                SavedQuery(name="invalid", explore="sales", metrics=["revenue"], filters=["region = 'West' LIMIT 1"])
            )
        layer.add_model(Model(name="customers", table="customers", segments=[Segment(name="vip", sql="vip")]))
        with pytest.raises(ValueError, match="no join path from base model 'orders' to selected model 'customers'"):
            layer.add_saved_query(
                SavedQuery(name="unjoined", explore="sales", metrics=["revenue"], segments=["customers.vip"])
            )
    finally:
        layer.adapter.close()
