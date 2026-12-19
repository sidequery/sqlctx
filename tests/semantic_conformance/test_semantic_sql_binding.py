"""Result contracts for SQL dependency binding, populations and lexical scopes."""

from copy import deepcopy

import pytest

from sqlctx import Dimension, Metric, Model, Relationship, SemanticLayer
from sqlctx.semantic_handoff import graph_to_semantic_input


@pytest.fixture(params=["python", "rust"])
def layer(request):
    if request.param == "rust":
        pytest.importorskip("sqlctx_rs", reason="Requires the built Rust extension")
    layer = SemanticLayer(engine=request.param, fallback=False, auto_register=False)
    layer.add_model(
        Model(
            name="orders",
            table="binding_orders",
            primary_key="id",
            dimensions=[
                Dimension(name="id", type="numeric"),
                Dimension(name="status", type="categorical"),
                Dimension(name="amount", type="numeric", sql="amount * 10"),
            ],
            metrics=[Metric(name="revenue", agg="sum", sql="amount"), Metric(name="count", agg="count")],
            relationships=[Relationship(name="customers", type="many_to_one", foreign_key="customer_id")],
        )
    )
    layer.add_model(
        Model(
            name="customers",
            table="binding_customers",
            primary_key="id",
            dimensions=[Dimension(name="region", type="categorical")],
            metrics=[Metric(name="quota", agg="sum", sql="quota")],
        )
    )
    layer.add_metric(
        Metric(name="revenue_per_quota", type="ratio", numerator="orders.revenue", denominator="customers.quota")
    )
    layer.adapter.execute("""
        create table binding_orders(id integer, customer_id integer, status varchar, amount double);
        insert into binding_orders values (1,1,'done',100),(2,1,'done',150),(3,2,'pending',200);
        create table binding_customers(id integer, region varchar, quota double);
        insert into binding_customers values (1,'west',2),(2,'east',3);
    """)
    try:
        yield layer
    finally:
        layer.adapter.close()


def result(layer, sql):
    before = deepcopy(graph_to_semantic_input(layer.graph))
    cursor = layer.sql(sql)
    assert graph_to_semantic_input(layer.graph) == before
    if layer.engine == "rust":
        assert layer.last_engine_selection["engine"] == "rust"
    return [column[0] for column in cursor.description], cursor.fetchall()


def test_scalar_functions_bind_measure_outputs_before_arithmetic(layer):
    assert result(
        layer,
        "select orders.status, round(orders.revenue / orders.count, 2) as average from orders order by average desc",
    ) == (["status", "average"], [("pending", 200), ("done", 125)])


def test_ad_hoc_aggregate_inputs_are_physical_and_do_not_mutate_model(layer):
    # The declared amount dimension is amount * 10; aggregate inputs retain the
    # source-column meaning used by Python's ad hoc aggregate contract.
    assert result(layer, "select sum(orders.amount) as total, count(*) as n from orders") == (
        ["total", "n"],
        [(450, 3)],
    )
    assert result(layer, "select sum(o.amount) as total from orders o where o.status = 'missing'") == (
        ["total"],
        [(None,)],
    )


@pytest.mark.parametrize(
    "aggregate",
    ["stddev_samp(amount)", "covar_pop(amount, id)", "regr_slope(amount, id)", "quantile_cont(amount, 0.5)"],
)
def test_statistical_aggregates_read_the_same_physical_input_as_sum(layer, aggregate):
    # The semantic amount dimension multiplies the physical amount by ten.
    # Compare with DuckDB reading the actual rows, independently of either planner.
    expected = layer.adapter.execute(f"select {aggregate} from binding_orders").fetchone()[0]
    columns, rows = result(layer, f"select {aggregate} as statistic from orders")
    assert columns == ["statistic"]
    assert rows == [pytest.approx((expected,))]


def test_scalar_graph_metric_keeps_independent_populations(layer):
    assert result(layer, "select round(revenue_per_quota, 2) as ratio from metrics") == (["ratio"], [(90,)])


def test_joined_scalar_measures_keep_independent_populations(layer):
    assert result(layer, "select orders.revenue / customers.quota as ratio from orders") == (["ratio"], [(90,)])


@pytest.mark.parametrize("join,expected", [("join", 450), ("left join", 500)])
def test_explicit_relationship_join_retains_row_existence(layer, join, expected):
    layer.adapter.execute("insert into binding_orders values (4,999,'orphan',50)")
    assert result(
        layer,
        f"select o.revenue as total from orders o {join} customers c on (c.id = o.customer_id)",
    ) == (["total"], [(expected,)])


def test_filter_cte_scope_preserves_nested_qualifiers_and_literal_text(layer):
    assert result(
        layer,
        """
        with allowed(status, note) as (select 'done', 'orders.status AND orders.revenue')
        select orders.revenue from orders
        where orders.status in (select status from allowed where note = 'orders.status AND orders.revenue')
        """,
    ) == (["revenue"], [(250,)])


@pytest.mark.parametrize(
    "operation,expected", [("union all", [(250,), (450,)]), ("intersect", []), ("except", [(450,)])]
)
def test_set_operations_compile_both_semantic_operands(layer, operation, expected):
    assert result(
        layer,
        f"select orders.revenue as total from orders {operation} "
        "select orders.revenue as total from orders where orders.status = 'done' order by total",
    ) == (["total"], expected)


def test_semantic_query_in_join_source_is_compiled_without_binding_outer_columns(layer):
    layer.adapter.execute("create table labels(status varchar); insert into labels values ('done'),('pending')")
    assert result(
        layer,
        "select l.status, q.total from labels l join "
        "(select orders.status, orders.revenue as total from orders) q on l.status = q.status order by l.status",
    ) == (["status", "total"], [("done", 250), ("pending", 200)])


def test_expression_dependencies_do_not_escape_requested_projection(layer):
    assert result(layer, "select orders.status, orders.revenue * 2 as doubled from orders order by doubled desc") == (
        ["status", "doubled"],
        [("done", 500), ("pending", 400)],
    )


@pytest.mark.parametrize(
    ("suffix", "expected"),
    [
        ("fetch first 1 row only", [("done", 250)]),
        ("offset 1 row fetch next 1 row only", [("pending", 200)]),
        ("fetch first 0 rows only", []),
    ],
)
def test_fetch_limits_final_ordered_result(layer, suffix, expected):
    query = f"select status, revenue from orders order by revenue desc {suffix}"
    assert result(layer, query) == (["status", "revenue"], expected)


@pytest.mark.parametrize("ordering", ["total + 1 desc", "-total", "revenue desc", "lower(label)"])
def test_ordering_uses_projected_fields_and_aliases(layer, ordering):
    sql = f"select orders.status as label, orders.revenue as total from metrics order by {ordering}"
    assert result(layer, sql) == (["label", "total"], [("done", 250), ("pending", 200)])


def test_from_metrics_filters_bind_only_selected_dimensions(layer):
    assert result(layer, "select orders.revenue, customers.region from metrics where region = 'west'") == (
        ["revenue", "region"],
        [(250, "west")],
    )


def test_joined_star_projects_only_the_base_semantic_model(layer):
    assert result(
        layer,
        "select * from orders o join customers c on c.id = o.customer_id where c.region = 'west' order by o.id",
    ) == (["id", "status", "amount", "revenue", "count"], [(1, "done", 1000, 100, 1), (2, "done", 1500, 150, 1)])


def test_star_exclude_sets_the_semantic_grain(layer):
    sql = "select * exclude (id, amount) from orders order by status"
    assert result(layer, sql) == (["status", "revenue", "count"], [("done", 250, 2), ("pending", 200, 1)])
    assert result(layer, "select * exclude (id, amount, status, count) from orders") == (["revenue"], [(450,)])


@pytest.mark.parametrize("wrapper", ["{}", "with s as ({}) select * from s", "select * from ({}) s"])
def test_star_replace_binds_metrics_and_keeps_projection_order(layer, wrapper):
    sql = (
        wrapper.format(
            "select o.* exclude (id, amount) replace (upper(o.status) as status, revenue / o.count as revenue) from orders o"
        )
        + " order by status"
    )
    expected = [("DONE", 125, 2), ("PENDING", 200, 1)]
    assert result(layer, sql) == (["status", "revenue", "count"], expected)
    assert layer.adapter.execute(layer.explain_sql(sql).rewritten_sql).fetchall() == expected


def test_star_replace_uses_declared_dimensions_and_respects_filters(layer):
    layer.graph.models["orders"].invariant_filters = ["status = 'done'"]
    sql = "select * exclude (id, status) replace (amount + 1 as amount, revenue as count) from orders order by amount"
    assert result(layer, sql) == (["amount", "revenue", "count"], [(1001, 100, 100), (1501, 150, 150)])


def test_star_modifiers_on_sql_wrapper_do_not_change_inner_grain(layer):
    sql = "select * exclude (id) replace (revenue * 2 as revenue) from (select id, revenue from orders) s order by revenue"
    assert result(layer, sql) == (["revenue"], [(200,), (300,), (400,)])


def test_star_rename_and_qualified_join_source(layer):
    sql = """
        select c.* exclude (quota) rename (region as area), o.revenue
        from orders o join customers c on c.id = o.customer_id order by area
    """
    assert result(layer, sql) == (["area", "revenue"], [("east", 200), ("west", 250)])


@pytest.mark.parametrize(
    "modifier",
    [
        "exclude (typo)",
        "exclude (id, id)",
        "exclude (id, status, amount, revenue, count)",
        "replace (1 as typo)",
        "replace (1 as amount, 2 as amount)",
        "exclude id replace (2 as id)",
    ],
)
def test_star_modifiers_reject_invalid_targets(layer, modifier):
    with pytest.raises(ValueError, match="(?i)star"):
        layer.sql(f"select * {modifier} from orders")


@pytest.mark.parametrize("group", ["2", "all"])
def test_aggregate_expression_groups_by_original_projection(layer, group):
    sql = f"select count(*) as n, status as label from orders group by {group} order by n desc"
    assert result(layer, sql) == (["n", "label"], [(2, "done"), (1, "pending")])


@pytest.mark.parametrize("group", ["1", "label", "upper(status)", "all"])
def test_grouped_scalar_expression_keeps_dimension_dependencies(layer, group):
    layer.adapter.execute("insert into binding_orders values (4,1,'DONE',99)")
    sql = f"select upper(status) as label, count(*) as n from orders group by {group} order by label"
    assert result(layer, sql) == (["label", "n"], [("DONE", 3), ("PENDING", 1)])


def test_group_by_prefers_input_over_same_named_scalar_alias(layer):
    layer.adapter.execute("insert into binding_orders values (4,1,'DONE',99)")
    sql = "select upper(status) as status, count(*) as n from orders group by status order by status, n"
    assert result(layer, sql) == (["status", "n"], [("DONE", 1), ("DONE", 2), ("PENDING", 1)])


def test_grouped_expression_uses_the_declared_dimension_before_aggregating(layer):
    sql = "select o.amount >= 1500 as large, o.revenue from orders o group by large order by large"
    assert result(layer, sql) == (["large", "revenue"], [(False, 100), (True, 350)])


@pytest.mark.parametrize("key", ["id", "id + 1"])
def test_hidden_sort_dimension_cannot_change_explicit_groups(layer, key):
    with pytest.raises(ValueError, match="GROUP BY"):
        layer.sql(f"select status, revenue from orders group by status order by {key}")
    assert result(layer, "select status from orders group by status order by revenue desc") == (
        ["status"],
        [("done",), ("pending",)],
    )


@pytest.mark.parametrize("predicate", ["count(*) > 1", "n > 1", "sum(amount) > 200"])
def test_having_uses_grouped_outputs(layer, predicate):
    sql = f"select status, count(*) as n from orders group by status having {predicate}"
    assert result(layer, sql) == (["status", "n"], [("done", 2)])


def test_having_uses_computed_alias_before_pagination(layer):
    sql = "select status, revenue * 2 as total from orders having total > 400 order by total limit 1"
    assert result(layer, sql) == (["status", "total"], [("done", 500)])


@pytest.mark.parametrize("restricted", [False, True])
def test_having_identity_alias_in_semantic_cte(layer, restricted):
    if restricted:
        layer.graph.models["orders"].invariant_filters = ["status = 'done'"]
    layer.add_metric(Metric(name="net", type="derived", sql="orders.revenue - orders.count"))
    sql = """
        with summary as (select net as "net" from metrics having net > 200)
        select summary.net from summary
    """
    assert result(layer, sql) == (["net"], [(248 if restricted else 447,)])


def test_distinct_applies_after_hidden_sort_key_projection(layer):
    assert result(layer, "select distinct status from orders order by id") == (
        ["status"],
        [("done",), ("pending",)],
    )


def test_simple_metric_group_by_still_requires_explicit_dimensions(layer):
    with pytest.raises(ValueError, match="GROUP BY"):
        layer.sql("select status, revenue from orders group by 1")


def test_list_aggregate_preserves_duplicate_physical_rows(layer):
    columns, rows = result(layer, "select list(status) from orders")
    assert columns == ["arrayagg"]
    assert len(rows) == 1
    assert sorted(rows[0][0]) == ["done", "done", "pending"]


def test_implicit_aggregate_aliases(layer):
    sql = "select count_if(id > 1), var_pop(id), stddev_pop(id), approx_count_distinct(status) from orders"
    columns, rows = result(layer, sql)
    assert columns == ["countif", "variancepop", "stddevpop", "approxdistinct"]
    assert rows == [pytest.approx((2, 2 / 3, (2 / 3) ** 0.5, 2))]
