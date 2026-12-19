"""Omni project and measure shapes exercised by Apache's converter."""

import duckdb
import pytest
import yaml

from sqlctx import Metric, Model, Relationship, SemanticLayer
from sqlctx.adapters.omni import OmniAdapter
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.fidelity import capture_import_report
from sqlctx.validation import QueryValidationError


def test_native_view_identity_sources_and_keys(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "order_items.view.yaml").write_text(
        """catalog: samples
schema: sales
table_name: ORDER_ITEMS
custom_compound_primary_key_sql: ["${order_items.order_id}", line]
dimensions:
  order_id: {}
  line: {}
  created: {timeframes: [raw, date, month]}
"""
    )
    (src / "users.view").write_text("schema: sales\ndimensions: {id: {}}\n")
    (src / "sales.topic").write_text("base_view: order_items\njoins: {buyer: {}}\n")
    (src / "relationships.yaml").write_text(
        """- join_from_view: order_items
  join_to_view: users
  join_to_view_as: buyer
  on_sql: ${order_items.user_id} = ${buyer.id}
  relationship_type: assumed_many_to_one
"""
    )
    adapter = OmniAdapter()
    graph = adapter.parse(src)
    out = tmp_path / "out"
    adapter.export(graph, out)
    for candidate in (graph, adapter.parse(out)):
        model = candidate.models["order_items"]
        assert model.table == "samples.sales.ORDER_ITEMS"
        assert model.primary_key == ["order_id", "line"]
        assert candidate.models["users"].primary_key is None
        assert model.get_dimension("created").supported_granularities == ["day", "month"]
        assert len(model.relationships) == 1
        rel = model.relationships[0]
        assert (rel.name, rel.related_model, rel.foreign_key, rel.primary_key) == ("buyer", "users", "user_id", "id")
        assert rel.metadata["assumed"] is True
    assert yaml.safe_load((out / "order_items.view.yaml").read_text())["dimensions"]["created"]["timeframes"] == [
        "raw",
        "date",
        "month",
    ]


def test_multiple_flagged_keys_and_edited_qualified_table(tmp_path):
    src = tmp_path / "fact.view"
    src.write_text("schema: public\ndimensions: {item: {primary_key: true}, ticket: {primary_key: true}}\n")
    adapter = OmniAdapter()
    graph = adapter.parse(src)
    fact = graph.models["fact"]
    assert fact.primary_key == ["item", "ticket"]
    fact.table = 'warehouse."my.schema".fact'
    out = tmp_path / "export"
    adapter.export(graph, out)
    view = yaml.safe_load((out / src.name).read_text())
    assert (view["catalog"], view["schema"], view["table_name"]) == ("warehouse", "my.schema", "fact")
    reread = adapter.parse(out).models["fact"]
    assert reread.table == fact.table
    assert reread.primary_key == fact.primary_key
    fact.primary_key = None
    adapter.export(graph, out)
    assert adapter.parse(out).models["fact"].primary_key is None


def test_old_relationship_names_and_qualified_table_shorthand(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "orders.view.yaml").write_text(
        """schema: main
table_name: orders
measures: {revenue: {aggregate_type: sum, sql: '${main__orders.amount} /* ${external.bad} */'}}
"""
    )
    (src / "customers.view").write_text("table: main.customers")
    (src / "model.yml").write_text(
        """relationships:
  - join_from_view: main__orders
    join_to_view: customers
    on_sql: ${main__orders.buyer_id} = ${customers.id}
"""
    )
    adapter = OmniAdapter()
    graph = adapter.parse(src)
    out = tmp_path / "out"
    adapter.export(graph, out)
    for candidate in (graph, adapter.parse(out)):
        assert candidate.models["customers"].table == "main.customers"
        model = candidate.models["main__orders"]
        assert model.relationships[0].foreign_key == "buyer_id"
        assert model.get_metric("revenue").sql == "amount /* ${external.bad} */"


@pytest.mark.parametrize(
    "relationship",
    [
        Relationship(name="customers", type="many_to_one", active=False),
        Relationship(name="customers", type="cross"),
        Relationship(name="customers", type="many_to_many", through="orders_customers"),
    ],
)
def test_export_does_not_turn_unsupported_relationship_into_an_active_join(tmp_path, relationship):
    graph = SemanticGraph()
    graph.add_model(Model(name="orders", table="orders", relationships=[relationship]))
    graph.add_model(Model(name="customers", table="customers"))
    with pytest.raises(ValueError, match="Unsupported Omni relationship"):
        OmniAdapter().export(graph, tmp_path / "out")
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_role_resolves_canonical_and_alias_in_compound_join(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    src = tmp_path / "src"
    src.mkdir()
    (src / "orders.view").write_text("dimensions: {seq: {}, buyer_id: {}, tenant: {}}")
    (src / "customers.view").write_text(
        """custom_compound_primary_key_sql: ['"ID"', '"TENANT"']
dimensions: {id: {}, tenant: {}, region: {}}
"""
    )
    (src / "regions.view").write_text("dimensions: {id: {}}")
    (src / "sales.topic").write_text("base_view: orders\njoins: {buyer: {regions: {}}}")
    (src / "relationships.yaml").write_text(
        """- join_from_view: orders
  join_to_view: customers
  join_to_view_as: buyer
  on_sql: ${customers.id} = ${orders.buyer_id} AND ${orders.tenant} = ${buyer.tenant}
"""
    )
    adapter = OmniAdapter()
    graph = adapter.parse(src)
    out = tmp_path / "out"
    adapter.export(graph, out)
    assert yaml.safe_load((out / "customers.view").read_text())["custom_compound_primary_key_sql"] == [
        '"ID"',
        '"TENANT"',
    ]
    layer = SemanticLayer(auto_register=False, engine=engine, fallback=False)
    with duckdb.connect() as db:
        db.execute("create table orders as select 1 seq, 42 buyer_id, 2 tenant")
        db.execute("create table customers as select * from (values (42,1,'A'),(42,2,'B')) t(id,tenant,region)")
        for candidate in (graph, adapter.parse(out)):
            layer.graph = candidate
            assert candidate.models["customers"].primary_key == ["id", "tenant"]
            assert candidate.models["customers"].relationships[0].name == "regions"
            join = candidate.models["orders"].relationships[0]
            assert (join.foreign_key, join.primary_key) == (["buyer_id", "tenant"], ["id", "tenant"])
            sql = layer.compile(dimensions=["orders.seq", "buyer.region"])
            assert db.execute(sql).fetchall() == [(1, "B")]
    layer.adapter.close()


def test_omni_calculated_fields_and_windows_execute_before_and_after_export(tmp_path):
    src = tmp_path / "items.view"
    src.write_text(
        """schema: main
dimensions:
  seq: {}
  region: {}
  amount: {sql: raw_price}
  net: {sql: '${amount} - discount'}
measures:
  revenue: {sql: '${net}', aggregate_type: sum}
  rolling:
    sql: AVG(${items.revenue})
    window:
      partition_by: [items.region]
      order_by: [{field: items.seq, null_sort: nulls_first}]
      offset_start: -1
      offset_end: 0
  ranking:
    sql: RANK()
    window:
      order_by: [{field: revenue, desc: true}]
"""
    )
    adapter = OmniAdapter()
    graph = adapter.parse(src)
    out = tmp_path / "export"
    adapter.export(graph, out)
    assert yaml.safe_load((out / src.name).read_text())["measures"] == yaml.safe_load(src.read_text())["measures"]
    layer = SemanticLayer(auto_register=False)
    with duckdb.connect() as db:
        db.execute(
            "create table items as select * from (values (1,'a',6,2),(1,'a',3,1),(2,'a',12,2),(1,'b',10,2)) "
            "as t(seq,region,raw_price,discount)"
        )
        for candidate in (graph, adapter.parse(out)):
            layer.graph = candidate
            sql = layer.compile(
                metrics=["items.revenue", "items.rolling", "items.ranking"], dimensions=["items.region", "items.seq"]
            )
            assert sorted(db.execute(sql).fetchall()) == [("a", 1, 6, 6, 3), ("a", 2, 10, 8, 1), ("b", 1, 8, 8, 2)]
    layer.adapter.close()
    graph.models["items"].get_metric("rolling").sql = "MAX(raw_price)"
    adapter.export(graph, out)
    assert yaml.safe_load((out / src.name).read_text())["measures"]["rolling"] == {"sql": "MAX(raw_price)"}


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_window_dimension_sharing_a_physical_name_with_measure(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    src = tmp_path / "orders.view"
    src.write_text(
        """dimensions:
  seq: {}
  plan: {sql: revenue}
measures:
  revenue: {aggregate_type: sum, sql: amount}
  prior_plan:
    sql: LAG(${plan})
    window: {order_by: [seq]}
  rolling:
    sql: SUM(${revenue})
    window: {order_by: [seq], offset_start: -1}
"""
    )
    adapter = OmniAdapter()
    graph = adapter.parse(src)
    graph.models["orders"].get_metric("revenue").agg = "max"
    out = tmp_path / "out"
    adapter.export(graph, out)
    layer = SemanticLayer(auto_register=False, engine=engine, fallback=False)
    with duckdb.connect() as db:
        db.execute("create table orders as select * from (values (1,'A',3),(1,'A',4),(2,'B',7)) t(seq,revenue,amount)")
        for candidate in (graph, adapter.parse(out)):
            layer.graph = candidate
            sql = layer.compile(
                metrics=["orders.prior_plan", "orders.rolling"], dimensions=["orders.seq", "orders.plan"]
            )
            assert sorted(db.execute(sql).fetchall()) == [(1, "A", None, 7), (2, "B", "A", 14)]
    layer.adapter.close()


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_projected_aggregates_apply_calculated_dimension_once(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    src = tmp_path / "orders.view"
    src.write_text(
        """dimensions:
  seq: {}
  amount: {sql: 'amount * 2'}
measures:
  revenue: {aggregate_type: sum, sql: '${amount}'}
  total: {sql: 'SUM(${orders.amount})'}
  median_price: {aggregate_type: percentile, percentile: 50, sql: '${amount}'}
  running:
    sql: SUM(${revenue})
    window: {order_by: [seq]}
"""
    )
    adapter = OmniAdapter()
    graph = adapter.parse(src)
    out = tmp_path / "out"
    adapter.export(graph, out)
    layer = SemanticLayer(auto_register=False, engine=engine, fallback=False)
    with duckdb.connect() as db:
        db.execute("create table orders as select * from (values (1,4),(2,8),(3,16)) t(seq,amount)")
        for candidate in (graph, adapter.parse(out)):
            layer.graph = candidate
            sql = layer.compile(
                metrics=["orders.revenue", "orders.total", "orders.median_price", "orders.running"],
                dimensions=["orders.seq"],
            )
            assert sorted(db.execute(sql).fetchall()) == [(1, 8, 8, 8, 8), (2, 16, 16, 16, 24), (3, 32, 32, 32, 56)]
        graph.models["orders"].get_metric("revenue").agg = "max"
        adapter.export(graph, out)
        layer.graph = adapter.parse(out)
        sql = layer.compile(metrics=["orders.running"], dimensions=["orders.seq"])
        assert sorted(db.execute(sql).fetchall()) == [(1, 8), (2, 24), (3, 56)]
    layer.adapter.close()
    src.write_text(src.read_text().replace("SUM(${orders.amount})", "SUM(${TABLE}.amount)"))
    with pytest.raises(ValueError, match="shadows physical input"):
        adapter.parse(src)


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_custom_role_predicate_resolves_dimensions_and_preserves_cross_view_fields(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    src = tmp_path / "src"
    src.mkdir()
    (src / "orders.view").write_text(
        """dimensions:
  seq: {}
  buyer_id: {sql: raw_id}
  label: {sql: '${buyer.region}'}
"""
    )
    (src / "users.view").write_text("dimensions: {id: {sql: raw_id}, region: {}}")
    predicate = "${orders.buyer_id} = ${buyer.id} AND ${buyer.region} <> 'B'"
    (src / "relationships.yaml").write_text(
        f"- join_from_view: orders\n  join_to_view: users\n  join_to_view_as: buyer\n  on_sql: {predicate}\n"
    )
    adapter = OmniAdapter()
    with capture_import_report() as report:
        graph = adapter.parse(src)
    assert report.is_blocked
    assert [note.construct for note in report.notes] == ["cross_view_dimension"]
    out = tmp_path / "out"
    adapter.export(graph, out)
    assert yaml.safe_load((out / "relationships.yaml").read_text())[0]["on_sql"] == predicate
    assert yaml.safe_load((out / "orders.view").read_text())["dimensions"]["label"]["sql"] == "${buyer.region}"
    layer = SemanticLayer(auto_register=False, engine=engine, fallback=False)
    with duckdb.connect() as db:
        db.execute("create table orders as select * from (values (1,1,2),(2,1,3),(3,1,1)) t(seq,buyer_id,raw_id)")
        db.execute("create table users as select * from (values (1,'A',3),(2,'B',1),(3,'C',2)) t(id,region,raw_id)")
        for candidate in (graph, adapter.parse(out)):
            layer.graph = candidate
            sql = layer.compile(dimensions=["orders.seq", "buyer.region"])
            assert sorted(db.execute(sql).fetchall()) == [(1, "C"), (2, "A"), (3, None)]
            with pytest.raises(QueryValidationError, match="Omni cross-view dimension orders.label"):
                layer.compile(dimensions=["orders.label"])
            with pytest.raises(QueryValidationError, match="Omni cross-view dimension orders.label"):
                layer.compile(dimensions=["orders.seq"], filters=["orders.label = 'A'"])
            with pytest.raises(QueryValidationError, match="Omni cross-view dimension orders.label"):
                layer.compile(dimensions=["orders.seq"], order_by=["orders.label DESC"])
            candidate.models["orders"].get_dimension("label").sql = "seq"
            assert sorted(db.execute(layer.compile(dimensions=["orders.label"])).fetchall()) == [(1,), (2,), (3,)]
    layer.adapter.close()


def test_edited_dimension_does_not_rebind_expanded_sql_or_filters(tmp_path):
    src = tmp_path / "orders.view"
    src.write_text(
        """dimensions:
  amount: {sql: raw_amount}
  status: {sql: raw_status}
  net: {sql: '${amount} - 1'}
measures:
  revenue: {aggregate_type: sum, sql: '${amount}', filters: {status: {is: paid}}}
"""
    )
    adapter = OmniAdapter()
    graph = adapter.parse(src)
    graph.models["orders"].get_dimension("amount").sql = "amount"
    graph.models["orders"].get_dimension("status").sql = "status"
    out = tmp_path / "out"
    adapter.export(graph, out)
    layer = SemanticLayer(auto_register=False)
    with duckdb.connect() as db:
        db.execute("create table orders as select 7 as raw_amount, 1 as amount, 'paid' as raw_status, 'due' as status")
        for candidate in (graph, adapter.parse(out)):
            layer.graph = candidate
            sql = layer.compile(metrics=["orders.revenue"], dimensions=["orders.amount", "orders.net"])
            assert db.execute(sql).fetchall() == [(1, 6, 7)]
    layer.adapter.close()


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_qualified_references_and_literals_survive_native_round_trip(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    sql = "SUM(${sales.amount}) / COUNT(DISTINCT ${customer.id})"
    src = tmp_path / "src"
    src.mkdir()
    source = src / "sales.view"
    source.write_text(
        yaml.safe_dump(
            {
                "schema": "main",
                "dimensions": {"label": {"sql": "COALESCE(${sales.name}, '${missing}')"}, "amount": {}, "buyer": {}},
                "measures": {
                    "value": {"sql": sql},
                    "buyers": {"sql": "${customer.id}", "aggregate_type": "count_distinct"},
                },
            }
        )
    )
    (src / "customer.view").write_text("schema: main\ndimensions: {id: {primary_key: true}}\n")
    (src / "relationships.yaml").write_text(
        "- join_from_view: sales\n  join_to_view: customer\n  on_sql: ${sales.buyer} = ${customer.id}\n"
    )
    adapter = OmniAdapter()
    graph = adapter.parse(src)
    model = graph.models["sales"]
    assert model.get_metric("value").sql == "SUM(amount) / COUNT(DISTINCT customer.id)"
    assert model.get_dimension("label").sql == "COALESCE(name, '${missing}')"
    adapter.export(graph, tmp_path / "out")
    assert yaml.safe_load((tmp_path / "out/sales.view").read_text())["measures"]["value"]["sql"] == sql
    layer = SemanticLayer(auto_register=False, engine=engine, fallback=False)
    with duckdb.connect() as db:
        db.execute("create table sales as select 1 as buyer, 7 as amount")
        db.execute("create table customer as select * from (values (1), (2)) t(id)")
        for candidate in (graph, adapter.parse(tmp_path / "out")):
            layer.graph = candidate
            assert db.execute(layer.compile(metrics=["sales.value"])).fetchall() == [(7.0,)]
            assert db.execute(layer.compile(metrics=["sales.buyers"])).fetchall() == [(1,)]
    layer.adapter.close()


@pytest.mark.parametrize("field", ["status", "orders.status", "${orders.status}"])
def test_filtered_measure_uses_logical_field_and_preserves_native_filter(tmp_path, field):
    src = tmp_path / "orders.view"
    filters = {field: {"is": "O'Brien"}}
    src.write_text(
        yaml.safe_dump(
            {
                "schema": "main",
                "dimensions": {"status": {"sql": "raw_status"}, "amount": {}},
                "measures": {
                    "paid": {"aggregate_type": "sum", "sql": "${amount}", "filters": filters},
                    "paid_raw": {"sql": "SUM(${amount})", "filters": filters},
                    "p95": {"aggregate_type": "percentile", "sql": "${amount}", "percentile": 95},
                },
            }
        )
    )
    adapter = OmniAdapter()
    graph = adapter.parse(src)
    out = tmp_path / "out"
    adapter.export(graph, out)
    assert yaml.safe_load((out / src.name).read_text())["measures"] == yaml.safe_load(src.read_text())["measures"]
    layer = SemanticLayer(auto_register=False)
    with duckdb.connect() as db:
        db.execute(
            "create table orders as select * from (values ('x', 'O''Brien', 42), ('O''Brien', 'x', 2)) "
            "as t(status,raw_status,amount)"
        )
        for candidate in (graph, adapter.parse(out)):
            layer.graph = candidate
            sql = layer.compile(metrics=["orders.paid", "orders.paid_raw", "orders.p95"])
            assert db.execute(sql).fetchall() == [(42, 42, 40.0)]
    layer.adapter.close()


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_filters_match_array_members_and_literal_wildcards(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    src = tmp_path / "orders.view"
    src.write_text(
        """measures:
  selected: {aggregate_type: count, filters: {region: {is: [NJ, NY]}}}
  others: {aggregate_type: count, filters: {region: {is_not: [NJ, NY]}}}
  literal_match: {aggregate_type: count, filters: {product: {contains: '10%_'}}}
"""
    )
    adapter = OmniAdapter()
    graph = adapter.parse(src)
    out = tmp_path / "out"
    adapter.export(graph, out)
    layer = SemanticLayer(auto_register=False, engine=engine, fallback=False)
    with duckdb.connect() as db:
        db.execute(
            "create table orders as select * from (values ('NJ','10%_x'), ('NY','103'), ('WA','10%A')) t(region,product)"
        )
        for candidate in (graph, adapter.parse(out)):
            layer.graph = candidate
            sql = layer.compile(metrics=["orders.selected", "orders.others", "orders.literal_match"])
            assert db.execute(sql).fetchall() == [(2, 1, 1)]
    layer.adapter.close()


@pytest.mark.parametrize(
    "measure,error",
    [
        ({"sql": "amount", "aggregate_type": "unknown"}, "aggregate_type"),
        ({"sql": "amount", "aggregate_type": "percentile"}, "percentile"),
        ({"aggregate_type": "count", "filters": {"customer.id": {"is": 1}}}, "cross-view filter"),
        ({"sql": "SUM(${customer.amount})", "filters": {"id": {"is": 1}}}, "cross-view aggregate"),
        ({"sql": "ABS(amount)", "window": {}}, "single SQL function"),
        ({"sql": "SUM(amount)", "window": {"offset_type": "unknown"}}, "offset_type"),
        ({"sql": "SUM(amount)", "window": {"offset_type": "range", "offset_start": -1}}, "single order_by"),
        ({"sql": "SUM(amount)", "window": {"offset_start": 2, "offset_end": -2}}, "Reversed"),
        ({"sql": "SUM(amount)", "window": {"offset_start": False}}, "offsets"),
        ({"sql": "SUM(amount)", "window": {"order_by": [{"field": "seq", "null_sort": "unknown"}]}}, "null_sort"),
        ({"sql": "SUM(amount) + 1", "window": {}}, "single SQL function"),
        ({"aggregate_type": "count", "filters": {"name": {"invalid": 1}}}, "Unsupported Omni filter"),
        ({"sql": "SUM(amount) + 1", "filters": {"status": {"is": "paid"}}}, "filter on derived"),
    ],
)
def test_unsupported_measures_are_not_silently_simplified(tmp_path, measure, error):
    src = tmp_path / "events.view"
    src.write_text(yaml.safe_dump({"schema": "main", "measures": {"n": measure}}))
    with pytest.raises(ValueError, match=error):
        OmniAdapter().parse(src)


def test_reject_join_filters_instead_of_losing_them(tmp_path):
    (tmp_path / "orders.view").write_text("schema: main")
    (tmp_path / "users.view").write_text("schema: main")
    (tmp_path / "relationships.yaml").write_text(
        "- join_from_view: orders\n  join_to_view: users\n  on_sql: ${orders.user_id} = ${users.id}\n"
        "  where_sql: ${users.active} = TRUE\n"
    )
    with pytest.raises(ValueError, match="where_sql"):
        OmniAdapter().parse(tmp_path)


def test_graph_measure_uses_live_omni_expression(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="main.orders",
            metrics=[
                Metric(name="sales", agg="sum", sql="amount"),
                Metric(name="n", agg="count"),
            ],
        )
    )
    graph.add_metric(Metric(name="avg_order", type="ratio", numerator="orders.sales", denominator="orders.n"))
    adapter = OmniAdapter()
    adapter.export(graph, tmp_path)
    path = tmp_path / "views/orders.view.yaml"
    definition = yaml.safe_load(path.read_text())
    placed = definition["measures"]["avg_order"]
    assert placed["sql"] == "${orders.sales} / NULLIF(${orders.n}, 0)"
    assert graph.models["orders"].get_metric("avg_order") is None
    placed["sql"] = "2 * ${orders.sales} / NULLIF(${orders.n}, 0)"
    path.write_text(yaml.safe_dump(definition))
    restored = adapter.parse(tmp_path)
    assert restored.get_metric("avg_order").sql == "2 * orders.sales / NULLIF(orders.n, 0)"
    placed["filters"] = {"state": {"is": "paid"}}
    path.write_text(yaml.safe_dump(definition))
    with pytest.raises(ValueError, match="Unsupported properties on Omni graph metric"):
        adapter.parse(tmp_path)


def test_model_ratio_over_qualified_filtered_input_is_executable(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            metrics=[
                Metric(name="all_sales", agg="sum", sql="amount"),
                Metric(name="paid_sales", agg="sum", sql="amount", filters=["orders.status = 'paid'"]),
                Metric(name="paid_share", type="ratio", numerator="orders.paid_sales", denominator="all_sales"),
            ],
        )
    )
    adapter = OmniAdapter()
    adapter.export(graph, tmp_path)
    layer = SemanticLayer(auto_register=False)
    layer.graph = adapter.parse(tmp_path)
    with duckdb.connect() as db:
        db.execute("create table orders as select * from (values (2,'paid'),(8,'due')) t(amount,status)")
        assert db.execute(layer.compile(metrics=["orders.paid_share"])).fetchall() == [(0.2,)]
        db.execute("delete from orders")
        assert db.execute(layer.compile(metrics=["orders.paid_share"])).fetchall() == [(None,)]
    layer.adapter.close()


@pytest.mark.parametrize(
    "changes",
    [
        {"filters": ["state = 'paid'"]},
        {"sql": "sales / n"},
        {"sql": "orders.sales / orders.missing"},
        {"sql": "orders.sales / users.n"},
        {"sql": "SUM(orders.sales)"},
        {"name": "sales"},
    ],
)
def test_unsafe_graph_placement_is_rejected_before_writing(tmp_path, changes):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            metrics=[
                Metric(name="sales", agg="sum", sql="amount"),
                Metric(name="n", agg="count"),
            ],
        )
    )
    graph.add_model(Model(name="users", table="users", metrics=[Metric(name="n", agg="count")]))
    graph.add_metric(Metric(**{"name": "avg_order", "type": "derived", "sql": "orders.sales / orders.n", **changes}))
    with pytest.raises(ValueError, match="model placement"):
        OmniAdapter().export(graph, tmp_path / "out")
    assert not (tmp_path / "out").exists()
