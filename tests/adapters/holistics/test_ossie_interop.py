"""AML conventions exercised by Apache's Holistics converter."""

import duckdb
import pytest

from sqlctx import SemanticLayer
from sqlctx.adapters.holistics import HolisticsAdapter


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_dataset_relationships_and_definitions_round_trip(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    source = tmp_path / "commerce.aml"
    source.write_text("""
    Model items {
      type: 'table'
      table_name: 'items'
      dimension merchant_id { type: 'number' }
      dimension region { type: 'text' }
      dimension quantity { type: 'number' }
    }
    Model merchants {
      type: 'table'
      table_name: 'merchants'
      dimension id { type: 'number' primary_key: true }
      dimension region { type: 'text' primary_key: true }
      dimension price { type: 'number' }
    }
    Dataset commerce {
      data_source_name: 'warehouse'
      models: [items, merchants, // legal trailing separator
      ]
      relationships: [
        RelationshipConfig {
          rel: EqualityRelationship {
            type: 'many_to_one'
            from: ref('items', 'merchant_id')
            to: ref('merchants', 'id')
            on {
              from: FieldRef { model: 'items', field: 'region' }
              to: FieldRef { model: 'merchants', field: 'region' }
            }
          },
          active: true
        },
      ]
      dimension item_value {
        model: items
        type: 'number'
        definition: @aql items.quantity * merchants.price;;
      }
      metric revenue { definition: @aql sum(items.item_value);; }
      metric half { definition: @aql revenue / 2;; }
      metric special { definition: @aql sql_number('WAREHOUSE_UDF', count(merchants.id), 3);; }
    }
    """)
    adapter = HolisticsAdapter()
    graph = adapter.parse(source)
    destination = tmp_path / "out"
    adapter.export(graph, destination)
    dataset = (destination / "commerce.dataset.aml").read_text()
    assert "Dataset commerce" in dataset
    assert "data_source_name: 'warehouse'" in dataset
    assert "model: items" in dataset
    assert "definition: @aql sql_number('WAREHOUSE_UDF', count(merchants.id), 3);;" in dataset
    assert "dimension item_value" not in (destination / "items.model.aml").read_text()
    for result in (graph, adapter.parse(destination)):
        items = result.models["items"]
        (edge,) = items.relationships
        assert edge.foreign_key == ["merchant_id", "region"]
        assert edge.primary_key == ["id", "region"]
        assert result.models["merchants"].primary_key == ["id", "region"]
        assert items.get_dimension("item_value").sql == "items.quantity * merchants.price"
        assert result.metrics["revenue"].sql == "SUM((items.quantity * merchants.price))"
        assert result.metrics["half"].sql == "revenue / 2"
        assert result.metrics["special"].sql == "WAREHOUSE_UDF(COUNT(merchants.id), 3)"
        layer = SemanticLayer(auto_register=False, engine=engine)
        layer.graph = result
        with duckdb.connect() as db:
            db.execute("create table items as select 1 merchant_id, 'A' region, 5 quantity")
            db.execute("create table merchants as select * from (values (1,'A',6),(1,'B',7)) m(id,region,price)")
            assert db.execute(layer.compile(metrics=["revenue"])).fetchone() == (30,)
            assert db.execute(layer.compile(metrics=["half"])).fetchone() == (15,)
        with pytest.raises(ValueError, match="cross-model Holistics dataset dimension"):
            layer.compile(metrics=["revenue"], dimensions=["items.item_value"])
    graph.models["commerce"].get_metric("half").sql = "revenue / 3"
    with pytest.raises(ValueError, match="requires an AQL definition"):
        adapter.export(graph, tmp_path / "edited")
    assert not (tmp_path / "edited").exists()


@pytest.mark.parametrize("config", ["relationship(link, false)", "RelationshipConfig { rel: link, active: false }"])
def test_named_relationship_respects_dataset_activation(tmp_path, config):
    source = tmp_path / "commerce.aml"
    source.write_text(
        """
    Model items { table_name: 'items' }
    Model orders { table_name: 'orders' }
    Relationship link {
      type: 'many_to_one'
      from: ref('items', 'order_id')
      to: ref('orders', 'id')
    }
    """
        + f"Dataset commerce {{ models: [items, orders] relationships: [{config}] }}"
    )
    assert not HolisticsAdapter().parse(source).models["items"].relationships
    source.write_text(source.read_text().replace("false", "true"))
    assert HolisticsAdapter().parse(source).models["items"].relationships[0].foreign_key == "order_id"


@pytest.mark.parametrize(
    "clause, error",
    [
        ("where { from: @aql items.quantity > 1 ;; }", "where filters"),
        ("on { from: r(items.region) to: r(orders.region) where: @aql items.qty > 1;; }", "where filters"),
        ("on: [r(items.region), r(orders.region)]", "on block"),
        ("on { from: r(items.region) to: r(merchants.region) }", "same pair"),
    ],
)
def test_incomplete_join_rejected(tmp_path, clause, error):
    source = tmp_path / "commerce.aml"
    source.write_text(
        """
    Model items { table_name: 'items' }
    Model orders { table_name: 'orders' }
    Relationship link {
      type: 'many_to_one'
      from: r(items.order_id)
      to: r(orders.id)
    """
        + clause
        + "}"
    )
    with pytest.raises(ValueError, match=error):
        HolisticsAdapter().parse(source)


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_model_metadata_and_interpolation_respect_edits(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    source = tmp_path / "users.aml"
    source.write_text("""
    Model users {
      label: 'Users,]'
      data_source_name: 'warehouse'
      table_name: 'users'
      param age_limit { type: 'number' }
      persistence: FullPersistence { on_cascade: 'rebuild' }
      dimension age { type: 'number' definition: @sql {{ #SOURCE.raw_age }};; }
      dimension bucket { type: 'number' hidden: true definition: @sql FLOOR({{ age }} / 10);; }
      measure oldest { aggregation_type: 'max' definition: @sql {{ age }};; }
    }
    """)
    adapter = HolisticsAdapter()
    graph = adapter.parse(source)
    out = tmp_path / "out.aml"
    adapter.export(graph, out)
    text = out.read_text()
    for snippet in (
        "label: 'Users,]'",
        "data_source_name: 'warehouse'",
        "param age_limit { type: 'number' }",
        "persistence: FullPersistence { on_cascade: 'rebuild' }",
        "hidden: true",
        "@sql FLOOR({{ age }} / 10);;",
        "@sql {{ #SOURCE.raw_age }};;",
        "@sql {{ age }};;",
    ):
        assert snippet in text
    users = graph.models["users"]
    layer = SemanticLayer(auto_register=False, engine=engine, fallback=False)
    layer.graph = graph
    with duckdb.connect() as db:
        db.execute("create table users as select 42 raw_age, 99 age")
        assert db.execute(layer.compile(metrics=["users.oldest"], dimensions=["users.bucket"])).fetchone() == (4, 42)
    users.get_dimension("bucket").sql = "FLOOR(raw_age / 5)"
    users.get_metric("oldest").sql = "verified_age"
    adapter.export(graph, out)
    assert "{{ age }}" not in out.read_text()
    parsed = adapter.parse(out).models["users"]
    assert parsed.get_dimension("bucket").sql == "FLOOR(raw_age / 5)"
    assert parsed.get_metric("oldest").sql == "verified_age"


def test_dataset_only_relationships_remain_scoped_across_modules(tmp_path):
    project = tmp_path / "project"
    finance = project / "modules" / "finance"
    finance.mkdir(parents=True)
    (finance / "commerce.aml").write_text("""
    Model items { table_name: 'items' }
    Model orders { table_name: 'orders' }
    Relationship link {
      type: 'many_to_one'
      from: r(items.order_id)
      to: r(orders.id)
    }
    Dataset commerce { models: [items, orders] relationships: [relationship(link, true)] }
    """)
    adapter = HolisticsAdapter()
    graph = adapter.parse(project)
    destination = tmp_path / "out"
    adapter.export(graph, destination)
    assert "relationships:" in (destination / "modules/finance/commerce.dataset.aml").read_text()
    for candidate in (graph, adapter.parse(destination)):
        (edge,) = candidate.models["finance.items"].relationships
        assert edge.metadata["holistics"]["datasets"] == ["finance.commerce"]
        assert candidate.models["finance.commerce"].metadata["holistics"]["models"] == [
            "finance.items",
            "finance.orders",
        ]


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_local_dataset_dimension_binds_aliases_and_preserves_source(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    source = tmp_path / "commerce.aml"
    source.write_text("""
    Model items {
      table_name: 'order_items'
      dimension price { type: 'number' definition: @sql {{ #SOURCE.cents }} / 100;; }
    }
    Dataset commerce {
      models: [items]
      dimension discount { model: items type: 'number' definition: @aql items.price * 0.1;; }
      metric savings { definition: @aql sum(items.discount);; }
    }
    """)
    adapter = HolisticsAdapter()
    graph = adapter.parse(source)
    destination = tmp_path / "out"
    adapter.export(graph, destination)
    assert "@aql items.price * 0.1;;" in (destination / "commerce.dataset.aml").read_text()
    for candidate in (graph, adapter.parse(destination)):
        layer = SemanticLayer(auto_register=False, engine=engine, fallback=False)
        layer.graph = candidate
        with duckdb.connect() as db:
            db.execute("create table order_items as select 5000 cents, 200 price")
            assert db.execute(layer.compile(metrics=["savings"], dimensions=["items.discount"])).fetchone() == (5, 5)
    graph.models["items"].get_dimension("discount").sql = None
    with pytest.raises(ValueError, match="requires an AQL definition"):
        adapter.export(graph, tmp_path / "edited")


def test_constant_aggregation_and_literal_placeholders_survive_roundtrip(tmp_path):
    source = tmp_path / "source.aml"
    source.write_text("""
    const aggregate = 'max'
    const expression = @sql {{ age }};;
    Model users {
       table_name: 'users'
       dimension age { type: 'number' definition: @sql {{ #SOURCE.raw_age }};; }
       measure oldest { aggregation_type: aggregate definition: expression }
       measure literal { definition: @aql sql_number ('MAX', '@today {{ age }}');; }
    }
    """)
    adapter = HolisticsAdapter()
    original = adapter.parse(source)
    destination = tmp_path / "out.aml"
    adapter.export(original, destination)
    for graph in (original, adapter.parse(destination)):
        metric = graph.models["users"].get_metric("oldest")
        assert metric.agg == "max"
        assert metric.sql == "(raw_age)"
        assert graph.models["users"].get_metric("literal").sql == "MAX('@today {{ age }}')"


def test_colliding_dataset_cannot_silently_drop_bound_fields(tmp_path):
    source = tmp_path / "commerce.aml"
    source.write_text("""
    Model orders { table_name: 'orders' }
    Dataset orders {
      models: [orders]
      dimension tax { model: orders type: 'number' definition: @aql orders.amount * 0.1;; }
    }
    """)
    with pytest.raises(ValueError, match="conflict with existing model orders"):
        HolisticsAdapter().parse(source)


@pytest.mark.parametrize("engine", ["python", "rust"])
@pytest.mark.parametrize("via_alias", [False, True])
def test_dataset_aql_resolves_module_before_root(tmp_path, engine, via_alias):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    project = tmp_path / "project"
    finance = project / "modules" / "finance"
    finance.mkdir(parents=True)
    (project / "root.aml").write_text("""
    Model items { table_name: 'root_items' dimension discount { type: 'number' } }
    """)
    (finance / "items.aml").write_text("""
    Model items {
      table_name: 'order_items'
      dimension price { type: 'number' definition: @sql {{ #SOURCE.cents }} / 100;; }
    }
    """)
    dataset = """
    Dataset commerce {
      models: [items]
      dimension discount { model: items type: 'number' definition: @aql items.price * 0.1;; }
      metric savings { definition: @aql sum(items.discount);; }
    }
    """
    if via_alias:
        (project / "commerce.aml").write_text("use finance { items: stock }\n" + dataset.replace("items", "stock"))
    else:
        (finance / "commerce.aml").write_text(dataset)
    adapter = HolisticsAdapter()
    graph = adapter.parse(project)
    adapter.export(graph, tmp_path / "out")
    if not via_alias:
        text = (tmp_path / "out/modules/finance/commerce.dataset.aml").read_text()
        assert "definition: @aql sum(items.discount);;" in text
    for candidate in (graph, adapter.parse(tmp_path / "out")):
        layer = SemanticLayer(auto_register=False, engine=engine)
        layer.graph = candidate
        with duckdb.connect() as db:
            db.execute("create table root_items as select 999 discount")
            db.execute("create table order_items as select 5000 cents")
            assert db.execute(layer.compile(metrics=["savings"])).fetchone() == (5,)


@pytest.mark.parametrize("second", ["relationship(bill, false)", "relationship(ship, true)"])
def test_conflicting_dataset_joins_do_not_use_first_active_edge(tmp_path, second):
    source = tmp_path / "commerce.aml"
    source.write_text(
        """
    Model items { table_name: 'items' }
    Model customers { table_name: 'customers' }
    Relationship bill { type: 'many_to_one' from: r(items.billing) to: r(customers.id) }
    Relationship ship { type: 'many_to_one' from: r(items.shipping) to: r(customers.id) }
    Dataset billing { models: [items, customers] relationships: [relationship(bill, true)] }
    Dataset shipping {
      models: [items, customers]
      relationships: [SECOND]
      dimension cost { model: items type: 'number' definition: @aql items.qty * customers.rate;; }
      metric total { definition: @aql sum(items.cost);; }
    }
    """.replace("SECOND", second)
    )
    with pytest.raises(ValueError, match="Conflicting Holistics dataset"):
        HolisticsAdapter().parse(source)


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_expansion_keeps_dataset_dimension_grain(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    source = tmp_path / "commerce.aml"
    source.write_text("""
    Model items { table_name: 'items' dimension customer { type: 'number' } }
    Model customers {
      table_name: 'customers'
      dimension id { type: 'number' primary_key: true }
      dimension rate { type: 'number' }
    }
    Dataset commerce {
      models: [items, customers]
      relationships: [rel(items.customer > customers.id, true)]
      dimension fee { model: items type: 'number' definition: @aql customers.rate;; }
      metric total { definition: @aql sum(items.fee + customers.rate);; }
    }
    """)
    layer = SemanticLayer(auto_register=False, engine=engine)
    layer.graph = HolisticsAdapter().parse(source)
    with duckdb.connect() as db:
        db.execute("create table items as select 1 customer union all select 1")
        db.execute("create table customers as select 1 id, 3 rate union all select 2, 5")
        assert db.execute(layer.compile(metrics=["total"])).fetchone() == (12,)


def test_expansion_rejects_competing_dataset_dimension_grains(tmp_path):
    source = tmp_path / "commerce.aml"
    source.write_text("""
    Model items { table_name: 'items' }
    Model refunds { table_name: 'refunds' }
    Model customers { table_name: 'customers' }
    Dataset commerce {
      models: [items, refunds, customers]
      relationships: [rel(items.customer > customers.id), rel(refunds.customer > customers.id)]
      dimension fee { model: items type: 'number' definition: @aql customers.rate;; }
      dimension credit { model: refunds type: 'number' definition: @aql customers.rate;; }
      metric total { definition: @aql sum(items.fee + refunds.credit);; }
    }
    """)
    with pytest.raises(ValueError, match="different grains"):
        HolisticsAdapter().parse(source)


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_sibling_edits_cannot_change_inlined_expressions_on_export(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    source = tmp_path / "users.aml"
    source.write_text("""
    Model users {
      table_name: 'users'
      dimension age { type: 'number' definition: @sql {{ #SOURCE.raw_age }};; }
      dimension bucket { type: 'number' definition: @sql floor({{ age }} / 10);; }
      measure oldest { aggregation_type: 'max' definition: @sql {{ age }};; }
    }
    """)
    adapter = HolisticsAdapter()
    graph = adapter.parse(source)
    graph.models["users"].get_dimension("age").sql = "corrected"
    destination = tmp_path / "out.aml"
    adapter.export(graph, destination)
    for candidate in (graph, adapter.parse(destination)):
        layer = SemanticLayer(auto_register=False, engine=engine, fallback=False)
        layer.graph = candidate
        with duckdb.connect() as db:
            db.execute("create table users as select 42 raw_age, 90 corrected")
            sql = layer.compile(metrics=["users.oldest"], dimensions=["users.bucket"])
            assert db.execute(sql).fetchone() == (4, 42)


@pytest.mark.parametrize("owner", ["", "model: items"])
def test_dataset_dimension_rejects_edits_without_replaying_stale_aql(tmp_path, owner):
    source = tmp_path / "commerce.aml"
    source.write_text(
        """
    Model items {
      table_name: 'items'
      dimension price { type: 'number' definition: @sql cents / 100;; }
    }
    Dataset commerce {
      models: [items]
      dimension discount { OWNER type: 'number' definition: @aql items.price * 0.1;; }
    }
    """.replace("OWNER", owner)
    )
    adapter = HolisticsAdapter()
    graph = adapter.parse(source)
    if owner:
        graph.models["items"].get_dimension("price").sql = "cents / 1000"
    else:
        graph.models["commerce"].get_dimension("discount").sql = "items.price * 0.5"
    with pytest.raises(ValueError, match="requires an AQL definition"):
        adapter.export(graph, tmp_path / "out")
    assert not (tmp_path / "out").exists()
