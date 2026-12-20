"""Test derived metrics with formula parsing.

Derived metrics combine other metrics using formulas like:
revenue_per_order = total_revenue / total_orders
"""

import duckdb
import pytest
import sqlglot
from sqlglot import exp

from sqlctx import Dimension, Metric, Model, Relationship, SemanticLayer
from tests.utils import fetch_columns, fetch_dicts


@pytest.fixture
def orders_db():
    """Create test database with orders."""
    conn = duckdb.connect(":memory:")

    conn.execute("""
        CREATE TABLE orders (
            order_id INTEGER,
            customer_id INTEGER,
            order_amount DECIMAL(10, 2),
            created_at DATE
        )
    """)

    conn.execute("""
        INSERT INTO orders VALUES
            (1, 101, 100.00, '2024-01-15'),
            (2, 102, 200.00, '2024-01-20'),
            (3, 101, 150.00, '2024-02-01'),
            (4, 103, 300.00, '2024-02-10')
    """)

    return conn


def test_simple_derived_metric(layer, orders_db):
    """Test basic derived metric formula."""
    layer.conn = orders_db

    orders = Model(
        name="orders",
        table="orders",
        primary_key="order_id",
        metrics=[
            Metric(name="revenue", agg="sum", sql="order_amount"),
            Metric(name="order_count", agg="count"),
        ],
    )

    layer.add_model(orders)

    # Create a graph-level derived metric using ratio type
    # (derived metrics with sql expressions need to reference raw table columns)
    revenue_per_order = Metric(
        name="revenue_per_order",
        type="ratio",
        numerator="orders.revenue",
        denominator="orders.order_count",
    )
    layer.add_metric(revenue_per_order)

    result = layer.query(metrics=["revenue_per_order"])
    records = fetch_dicts(result)

    # Total revenue: 100+200+150+300 = 750
    # Total orders: 4
    # revenue_per_order = 750/4 = 187.5
    assert len(records) == 1
    assert records[0]["revenue_per_order"] == 187.5


@pytest.mark.parametrize("path", ["simple", "fanout", "snapshot"])
@pytest.mark.parametrize("engine", ["python", "rust"])
def test_derived_metric_names_inside_literals_are_data(path, orders_db, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    layer = SemanticLayer(engine=engine, fallback=False, auto_register=False)
    layer.conn = orders_db
    revenue = Metric(name="revenue", agg="sum", sql="order_amount")
    if path == "snapshot":
        revenue.non_additive_dimension = "created_at"
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="order_id",
            dimensions=[Dimension(name="created_at", type="time", granularity="day")],
            metrics=[
                revenue,
                Metric(name="order_count", agg="count"),
                Metric(
                    name="checked",
                    type="derived",
                    sql="CASE WHEN 'orders.revenue' LIKE 'orders.%' THEN revenue ELSE 0 END",
                ),
                Metric(name="missing", type="derived", sql="revenue - revenue + NULL", fill_nulls_with=7),
                Metric(name="nested", type="derived", sql="missing + 1"),
            ],
            relationships=[Relationship(name="items", type="one_to_many", foreign_key="order_id")],
        )
    )
    orders_db.execute("CREATE TABLE items AS SELECT 1 AS order_id, 'A' AS category FROM range(2)")
    layer.add_model(Model(name="items", table="items", dimensions=[Dimension(name="category", type="categorical")]))
    dimensions = ["items.category"] if path == "fanout" else []
    rows = layer.query(metrics=["orders.checked", "orders.nested"], dimensions=dimensions).fetchall()
    if path == "fanout":
        assert set(rows) == {("A", 100, 8), (None, 650, 8)}
    else:
        assert rows == [(300 if path == "snapshot" else 750, 8)]
    if path == "snapshot":
        # Hidden measures participate in snapshot selection and HAVING,
        # while the selected sibling keeps its own row population.
        assert layer.query(metrics=["orders.order_count"], filters=["orders.checked = 300"]).fetchall() == [(4,)]
        assert layer.query(metrics=["orders.checked"], filters=["orders.order_count = 4"]).fetchall() == [(300,)]
        assert (
            layer.query(
                metrics=["orders.checked"],
                filters=["orders.checked > 100", "orders.checked < 300 OR 'orders.checked' = 'literal'"],
            ).fetchall()
            == []
        )


@pytest.mark.parametrize("engine", ["python", "rust"])
@pytest.mark.parametrize("metric_type", [None, "derived"])
def test_inline_aggregates_preserve_their_source_when_paired_with_other_grains(orders_db, metric_type, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    layer = SemanticLayer(engine=engine, fallback=False, auto_register=False)
    layer.conn = orders_db
    # Customer 103 has orders but no matching customer row. Customer 105 has
    # no orders. Each source must retain its own unmatched rows.
    orders_db.execute("create table customers as select * from (values (101), (102), (105)) t(id)")
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="order_id",
            dimensions=[Dimension(name="order_amount", type="numeric")],
            metrics=[
                Metric(
                    name="per_buyer",
                    type=metric_type,
                    sql="SUM(order_amount) / COUNT(DISTINCT customers.id)",
                ),
                Metric(name="buyers", type=metric_type, sql="COUNT(DISTINCT customers.id)"),
                Metric(name="adjusted_buyers", type=metric_type, sql="NULLIF(COUNT(DISTINCT customers.id), 1) + 1"),
                Metric(
                    name="first_buyer", type=metric_type, sql="COUNT(DISTINCT customers.id)", filters=["order_id = 1"]
                ),
                Metric(name="first_order", type=metric_type, sql="SUM(order_amount)", filters=["order_id = 1"]),
                Metric(name="revenue", agg="sum", sql="order_amount"),
                Metric(name="adjusted", type="derived", sql="customers.n + revenue"),
            ],
            relationships=[
                Relationship(name="customers", type="many_to_one", foreign_key="customer_id"),
                Relationship(name="items", type="one_to_many", foreign_key="order_id"),
            ],
        )
    )
    layer.add_model(
        Model(
            name="customers",
            table="customers",
            primary_key="id",
            dimensions=[Dimension(name="id", type="numeric")],
            metrics=[Metric(name="n", agg="count")],
        )
    )
    orders_db.execute("CREATE TABLE items AS SELECT 1 AS order_id, 'A' AS category FROM range(2)")
    layer.add_model(Model(name="items", table="items", dimensions=[Dimension(name="category", type="categorical")]))
    assert layer.query(metrics=["orders.per_buyer"]).fetchall() == [(375,)]
    assert layer.query(metrics=["orders.per_buyer", "customers.n"]).fetchall() == [(375, 3)]
    assert layer.query(metrics=["orders.per_buyer", "orders.adjusted"]).fetchall() == [(375, 753)]
    assert layer.query(metrics=["orders.per_buyer"], filters=["customers.n = 3"]).fetchall() == [(375,)]
    assert layer.query(metrics=["orders.per_buyer"], filters=["customers.n > 3"]).fetchall() == []
    rows = layer.query(metrics=["orders.buyers", "customers.n"], dimensions=["customers.id"]).fetchall()
    assert set(rows) == {(101, 1, 1), (102, 1, 1), (105, 0, 1), (None, 0, 0)}
    rows = layer.query(
        metrics=["orders.adjusted_buyers", "orders.first_buyer", "customers.n"], dimensions=["customers.id"]
    ).fetchall()
    assert set(rows) == {(101, None, 1, 1), (102, None, 0, 1), (105, 1, 0, 1), (None, 1, 0, 0)}
    rows = layer.query(metrics=["orders.first_order", "orders.per_buyer"], dimensions=["items.category"]).fetchall()
    assert set(rows) == {("A", 100, 100), (None, None, 325)}
    rows = layer.query(metrics=["orders.first_order"], dimensions=["items.category"]).fetchall()
    assert dict(rows) == {"A": 100, None: None}
    # The first input is a lookup, but each order contributes exactly once.
    weighted = "SUM(COALESCE(customers.id, 1) * orders.order_amount)"
    layer.add_metric(Metric(name="weighted", type=metric_type, sql=weighted))
    layer.add_metric(Metric(name="offset_total", type=metric_type, sql=f"{weighted} + 1"))
    layer.add_metric(Metric(name="per_customer", type=metric_type, sql=f"{weighted} / COUNT(customers.id)"))
    assert layer.query(metrics=["weighted", "customers.n"]).fetchall() == [(45950, 3)]
    assert layer.query(metrics=["offset_total"]).fetchall() == [(45951,)]
    assert layer.query(metrics=["per_customer"]).fetchall() == [(45950 / 3,)]
    assert layer.query(metrics=["orders.revenue"], filters=["orders.first_order = 100"]).fetchall() == [(750,)]
    assert layer.query(metrics=["orders.revenue"], filters=["orders.first_order > 100"]).fetchall() == []
    assert layer.query(metrics=["orders.revenue"], filters=["orders.buyers = 2"]).fetchall() == [(750,)]
    assert layer.query(
        metrics=["orders.revenue"], dimensions=["items.category"], filters=["orders.first_order = 100"]
    ).fetchall() == [("A", 100)]
    with pytest.raises(ValueError, match="Cannot combine row-level fields"):
        layer.compile(metrics=["orders.revenue"], filters=["customers.n = 1 OR customers.id IS NULL"])


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_joined_aggregate_retains_both_relationship_roles(engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    with SemanticLayer(engine=engine, fallback=False, auto_register=False) as layer:
        layer.add_model(
            Model(
                name="sales",
                table="sales",
                primary_key="id",
                relationships=[
                    Relationship(name="buyer", target_model="customers", type="many_to_one", foreign_key="buyer_id"),
                    Relationship(name="seller", target_model="customers", type="many_to_one", foreign_key="seller_id"),
                ],
                metrics=[Metric(name="weighted", type="derived", sql="SUM(buyer.weight * seller.weight)")],
            )
        )
        layer.add_model(
            Model(
                name="customers",
                table="customers",
                primary_key="id",
                dimensions=[Dimension(name="weight", type="numeric", sql="qty")],
            )
        )
        layer.adapter.execute("create table sales as select * from (values (1,1,2),(2,1,2)) t(id,buyer_id,seller_id)")
        layer.adapter.execute("create table customers as select * from (values (1,5),(2,25)) t(id,qty)")
        assert layer.query(metrics=["sales.weighted"]).fetchall() == [(250,)]


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_independent_one_to_one_aggregates_keep_unmatched_rows_and_totals(engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    with SemanticLayer(engine=engine, fallback=False, auto_register=False) as layer:
        layer.add_model(
            Model(
                name="sales",
                table="sales",
                primary_key="id",
                dimensions=[Dimension(name="id", type="numeric")],
                metrics=[Metric(name="revenue", agg="sum", sql="amount")],
                relationships=[Relationship(name="labels", type="one_to_one", foreign_key="id")],
            )
        )
        layer.add_model(
            Model(
                name="labels",
                table="labels",
                primary_key="id",
                metrics=[Metric(name="label_cost", agg="sum", sql="cost")],
            )
        )
        layer.adapter.execute("create table sales as select * from (values (1,10),(2,20)) t(id,amount)")
        layer.adapter.execute("create table labels as select * from (values (1,10),(3,35)) t(id,cost)")
        metrics = ["sales.revenue", "labels.label_cost"]
        assert layer.query(metrics=metrics).fetchall() == [(30, 45)]
        rows = layer.query(metrics=metrics, dimensions=["sales.id"], with_totals=True).fetchall()
        assert set(rows) == {(1, 10, 10, 0), (2, 20, None, 0), (None, None, 35, 0), (None, 30, 45, 1)}

        layer.add_metric(Metric(name="population", type="derived", sql="COUNT_BIG(sales.id) + COUNT(labels.id)"))
        sql = layer.compile(metrics=["population"], dialect="tsql")
        parsed = sqlglot.parse_one(sql, read="tsql")
        assert sorted(node.args.get("big_int", False) for node in parsed.find_all(exp.Count)) == [False, True]
        assert layer.adapter.execute(parsed.sql(dialect="duckdb")).fetchall() == [(4,)]


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_joined_inline_graph_aggregate_requires_an_unambiguous_grain(engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    with SemanticLayer(engine=engine, fallback=False, auto_register=False) as layer:
        layer.add_model(
            Model(
                name="orders",
                table="orders",
                primary_key="id",
                relationships=[Relationship(name="totals", type="one_to_one", foreign_key="id")],
            )
        )
        layer.add_model(Model(name="totals", table="totals", primary_key="id"))
        layer.add_metric(Metric(name="weighted", type="derived", sql="SUM(totals.amount * orders.weight)"))
        with pytest.raises(ValueError, match="Ambiguous aggregate grain"):
            layer.compile(metrics=["weighted"])


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_inline_aggregate_input_can_share_its_metric_name(orders_db, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    layer = SemanticLayer(engine=engine, fallback=False, auto_register=False)
    layer.conn = orders_db
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="order_id",
            metrics=[Metric(name="order_amount", type="derived", sql="SUM(order_amount)")],
        )
    )
    assert layer.query(metrics=["orders.order_amount"]).fetchall() == [(750,)]


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_graph_operand_defaults_apply_before_ratios_and_derived_sql(orders_db, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    layer = SemanticLayer(engine=engine, fallback=False, auto_register=False)
    layer.conn = orders_db
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="order_id",
            relationships=[Relationship(name="customers", type="many_to_one", foreign_key="customer_id")],
        )
    )
    orders_db.execute("create table customers as select * from (values (101), (102), (105)) t(id)")
    layer.add_model(
        Model(name="customers", table="customers", primary_key="id", metrics=[Metric(name="n", agg="count")])
    )
    layer.add_metric(
        Metric(name="missing", agg="sum", sql="orders.order_amount", filters=["order_id < 0"], fill_nulls_with=3)
    )
    layer.add_metric(Metric(name="total", agg="sum", sql="orders.order_amount"))
    layer.add_metric(Metric(name="share", type="ratio", numerator="missing", denominator="total"))
    layer.add_metric(Metric(name="adjusted", type="derived", sql="missing + 1", fill_nulls_with=99))
    assert layer.query(metrics=["missing", "share", "adjusted"]).fetchall() == [(3, 3 / 750, 4)]
    assert layer.query(metrics=["share"]).fetchall() == [(3 / 750,)]
    assert layer.query(metrics=["share", "customers.n"]).fetchall() == [(3 / 750, 3)]


def test_derived_metric_by_dimension(layer, orders_db):
    """Test derived metric grouped by dimension."""
    layer.conn = orders_db

    orders = Model(
        name="orders",
        table="orders",
        primary_key="order_id",
        dimensions=[Dimension(name="created_at", type="time", granularity="month")],
        metrics=[
            Metric(name="revenue", agg="sum", sql="order_amount"),
            Metric(name="order_count", agg="count"),
        ],
    )

    layer.add_model(orders)

    revenue_per_order = Metric(
        name="revenue_per_order",
        type="ratio",
        numerator="orders.revenue",
        denominator="orders.order_count",
    )
    layer.add_metric(revenue_per_order)

    result = layer.query(metrics=["revenue_per_order"], dimensions=["orders.created_at__month"])
    records = fetch_dicts(result)

    # January: (100+200)/2 = 150
    # February: (150+300)/2 = 225
    assert len(records) == 2

    def month_key(value):
        if hasattr(value, "strftime"):
            return value.strftime("%Y-%m")
        return str(value)[:7]

    monthly_avg = {month_key(row["created_at__month"]): row["revenue_per_order"] for row in records}
    assert monthly_avg["2024-01"] == 150.0
    assert monthly_avg["2024-02"] == 225.0


def test_nested_derived_metrics(layer, orders_db):
    """Test derived metrics referencing other derived metrics."""
    layer.conn = orders_db

    orders = Model(
        name="orders",
        table="orders",
        primary_key="order_id",
        metrics=[
            Metric(name="revenue", agg="sum", sql="order_amount"),
            Metric(name="order_count", agg="count"),
        ],
    )

    layer.add_model(orders)

    # First level ratio metric
    revenue_per_order = Metric(
        name="revenue_per_order",
        type="ratio",
        numerator="orders.revenue",
        denominator="orders.order_count",
    )
    layer.add_metric(revenue_per_order)

    # Second level: derived from another derived metric
    double_avg = Metric(
        name="double_avg",
        type="derived",
        sql="revenue_per_order * 2",
    )
    layer.add_metric(double_avg)

    result = layer.query(metrics=["double_avg"])
    records = fetch_dicts(result)

    # revenue_per_order = 750/4 = 187.5
    # double_avg = 187.5 * 2 = 375
    assert len(records) == 1
    assert records[0]["double_avg"] == 375.0


def test_all_metrics_together(layer, orders_db):
    """Test querying base + derived metrics together."""
    layer.conn = orders_db

    orders = Model(
        name="orders",
        table="orders",
        primary_key="order_id",
        metrics=[
            Metric(name="revenue", agg="sum", sql="order_amount"),
            Metric(name="order_count", agg="count"),
        ],
    )

    layer.add_model(orders)

    revenue_per_order = Metric(
        name="revenue_per_order",
        type="ratio",
        numerator="orders.revenue",
        denominator="orders.order_count",
    )
    layer.add_metric(revenue_per_order)

    result = layer.query(metrics=["orders.revenue", "orders.order_count", "revenue_per_order"])
    columns = fetch_columns(result)
    records = fetch_dicts(result)

    # All metrics in same result set
    assert len(records) == 1
    assert "revenue" in columns
    assert "order_count" in columns
    assert "revenue_per_order" in columns
    row = records[0]
    assert row["revenue"] == 750.0
    assert row["order_count"] == 4
    assert row["revenue_per_order"] == 187.5


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
