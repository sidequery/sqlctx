"""Regression coverage for Cortex/Ossie interoperability losses."""

import duckdb
import pytest
import yaml

from sqlctx import Dimension, Metric, Model, SemanticLayer
from sqlctx.adapters.snowflake import SnowflakeAdapter
from sqlctx.core.relationship import Relationship
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.fidelity import ConversionFidelityError
from sqlctx.formats import export_semantic_graph
from sqlctx.loaders import load_from_directory


def roundtrip(tmp_path, document):
    source = tmp_path / "source.yaml"
    source.write_text(yaml.safe_dump(document))
    adapter = SnowflakeAdapter()
    graph = adapter.parse(source)
    output = tmp_path / "different_name.yaml"
    adapter.export(graph, output)
    return graph, adapter.parse(output), yaml.safe_load(output.read_text())


def test_snowflake_metric_identity_and_implicit_defaults(tmp_path):
    document = {
        "name": "finance",
        "tables": [
            {
                "name": "bookings",
                "base_table": {"database": "finance", "schema": "public", "table": "bookings"},
                "facts": [{"name": "amount", "expr": "amount", "data_type": "NUMBER(18,2)"}],
                "metrics": [
                    {"name": "total", "expr": "SUM(amount)", "data_type": "NUMBER"},
                    {"name": "n", "expr": "COUNT(*)"},
                ],
            },
            {"name": "calendar", "base_table": {"table": "calendar"}},
        ],
        "relationships": [
            {
                "name": "calendar_join",
                "left_table": "bookings",
                "right_table": "calendar",
                "relationship_columns": [{"left_column": "close_date", "right_column": "fiscal_date"}],
            }
        ],
        "metrics": [{"name": "average", "expr": "bookings.total / bookings.n", "synonyms": ["avg"]}],
        "module_custom_instructions": {"sql_generation": "The fiscal year starts in February."},
    }
    graph, _, exported = roundtrip(tmp_path, document)
    assert exported == document
    graph.models["bookings"].get_metric("amount").agg = "avg"
    graph.models["bookings"].get_metric("total").sql = "net_amount"
    output = tmp_path / "edited.yaml"
    SnowflakeAdapter().export(graph, output)
    edited = yaml.safe_load(output.read_text())["tables"][0]
    assert edited["facts"][0]["default_aggregation"] == "avg"
    assert edited["metrics"][0]["expr"] == "SUM(net_amount)"


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_aggregate_row_expressions_and_distinct_arguments_execute_after_roundtrip(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    table = {
        "name": "orders",
        "base_table": {"table": "orders"},
        "primary_key": {"columns": ["id"]},
        "dimensions": [{"name": "group_id", "expr": "bucket"}],
        "facts": [
            {
                "name": "net",
                "expr": "amount - cost",
                "sample_values": [18, 66],
                "non_additive_dimensions": [{"table": "orders", "dimension": "group_id"}],
            }
        ],
        "metrics": [
            {"name": "total", "expr": "SUM(net)"},
            {"name": "distinct_sum", "expr": "SUM(DISTINCT net)"},
            {"name": "pairs", "expr": "COUNT(DISTINCT group_id, net)"},
            {"name": "commented", "expr": "SUM(net -- price\n)"},
            {"name": "mean", "expr": "SUM(net) / COUNT(*)"},
        ],
    }
    document = {"name": "sales", "tables": [table], "metrics": [{"name": "all_net", "expr": "SUM(ORDERS.NET)"}]}
    before, after, exported = roundtrip(tmp_path, document)
    assert exported == document
    with duckdb.connect() as db:
        db.execute(
            "create table orders as select * from (values (1, 1, 20, 2), (2, 1, 70, 4), "
            "(3, 2, null, 6), (4, 1, 20, 2)) t(id, bucket, amount, cost)"
        )
        for graph in (before, after):
            layer = SemanticLayer(auto_register=False, engine=engine)
            layer.graph = graph
            sql = layer.compile(metrics=[f"orders.{m['name']}" for m in table["metrics"]])
            assert db.execute(sql).fetchall() == [(102, 84, 2, 102, 25.5)]
            assert db.execute(layer.compile(metrics=["all_net"])).fetchone() == (102,)
    before.models["orders"].get_metric("total").sql = "cost"
    output = tmp_path / "edited.yaml"
    SnowflakeAdapter().export(before, output)
    assert yaml.safe_load(output.read_text())["tables"][0]["metrics"][0]["expr"] == "SUM(cost)"


def test_snowflake_array_index_and_dollar_string_in_filtered_metric(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            metrics=[
                Metric(
                    name="total",
                    agg="sum",
                    sql="{model}.prices[{model}.idx]",
                    filters=["orders.label <> $$text {model}.status$$"],
                )
            ],
        )
    )
    output = tmp_path / "model.yaml"
    SnowflakeAdapter().export(graph, output)
    expression = yaml.safe_load(output.read_text())["tables"][0]["metrics"][0]["expr"]
    assert expression == "SUM(CASE WHEN label <> $$text {model}.status$$ THEN prices[idx] END)"


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_calculated_input_chains_shadow_physical_columns_once(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    table = {
        "name": "orders",
        "base_table": {"table": "orders"},
        "primary_key": {"columns": ["id"]},
        "dimensions": [{"name": "cost_adjusted", "expr": "cost + 1"}],
        "facts": [
            {"name": "net", "expr": "gross - cost_adjusted"},
            {"name": "gross", "expr": "amount * 2"},
            {"name": "rebate", "expr": "rebate - cost"},
        ],
        "metrics": [
            {"name": "mean", "expr": "TOTAL / n"},
            {"name": "mixed", "expr": "total / COUNT(*)"},
            {"name": "ratio", "expr": "orders.total / orders.n"},
            {"name": "total", "expr": "SUM(net)"},
            {"name": "n", "expr": "COUNT(*)"},
            {"name": "twice", "expr": "SUM(rebate) * 2"},
        ],
    }
    document = {
        "name": "sales",
        "tables": [table],
        "metrics": [
            {"name": "avg_up", "expr": "ORDERS.TOTAL / ORDERS.N"},
            {"name": "rebates", "expr": "SUM(orders.rebate)"},
        ],
    }
    before, after, exported = roundtrip(tmp_path, document)
    assert exported == document
    with duckdb.connect() as db:
        db.execute(
            "create table orders as select * from (values (1,20,2,100,110), (2,10,4,50,130), "
            "(3,null,5,null,160)) t(id,amount,cost,rebate,gross)"
        )
        for graph in (before, after):
            layer = SemanticLayer(auto_register=False, engine=engine)
            layer.graph = graph
            for name, expected in (
                ("orders.net", 52),
                ("orders.total", 52),
                ("orders.mean", 52 / 3),
                ("orders.ratio", 52 / 3),
                ("orders.mixed", 52 / 3),
                ("avg_up", 52 / 3),
                ("orders.twice", 288),
                ("rebates", 144),
            ):
                assert db.execute(layer.compile(metrics=[name])).fetchone() == (expected,)


def test_editing_a_fact_does_not_rebind_an_existing_metric_on_export(tmp_path):
    table = {
        "name": "orders",
        "base_table": {"table": "orders"},
        "facts": [{"name": "net", "expr": "amount - cost"}],
        "metrics": [{"name": "total", "expr": "SUM(net)"}],
    }
    graph, _, _ = roundtrip(tmp_path, {"name": "sales", "tables": [table]})
    graph.models["orders"].get_metric("net").sql = "amount"
    path = tmp_path / "edited.yaml"
    adapter = SnowflakeAdapter()
    adapter.export(graph, path)
    with duckdb.connect() as db:
        db.execute("create table orders as select 20 as amount, 3 as cost")
        for source in (graph, adapter.parse(path)):
            layer = SemanticLayer(auto_register=False)
            layer.graph = source
            assert db.execute(layer.compile(metrics=["orders.net", "orders.total"])).fetchone() == (20, 17)


@pytest.mark.parametrize("expression", ["net", "net - cost"])
def test_edited_logical_name_cannot_shadow_a_physical_input_on_export(tmp_path, expression):
    table = {
        "name": "orders",
        "base_table": {"table": "orders"},
        "facts": [{"name": "net", "expr": expression}],
        "metrics": [{"name": "total", "expr": "SUM(net)"}],
    }
    graph, _, _ = roundtrip(tmp_path, {"name": "sales", "tables": [table]})
    graph.models["orders"].get_metric("net").sql = "amount"
    with pytest.raises(ValueError, match="rebind the edited input orders.net"):
        SnowflakeAdapter().export(graph, tmp_path / "edited.yaml")


def test_related_fields_without_explicit_path_roundtrip(tmp_path):
    document = {
        "name": "sales",
        "tables": [
            {
                "name": "orders",
                "base_table": {"table": "orders"},
                "facts": [{"name": "amount", "expr": "order_total"}],
                "metrics": [{"name": "discounts", "expr": "SUM(customers.discount)"}],
            },
            {
                "name": "customers",
                "base_table": {"table": "customers"},
                "primary_key": {"columns": ["id"]},
                "facts": [
                    {"name": "discount", "expr": "discount"},
                    {"name": "revenue", "expr": "SUM(orders.amount)"},
                ],
            },
        ],
        "relationships": [
            {
                "name": "buyer",
                "left_table": "orders",
                "right_table": "customers",
                "relationship_columns": [{"left_column": "customer_id", "right_column": "id"}],
            }
        ],
    }
    _, _, exported = roundtrip(tmp_path, document)
    assert exported == document


@pytest.mark.parametrize(
    "fields, message",
    [
        ({"facts": [{"name": "a", "expr": "b + 1"}, {"name": "b", "expr": "a - 1"}]}, "Cyclic"),
        ({"metrics": [{"name": "n", "expr": "COUNT(orders.*)"}]}, "qualified wildcard"),
        ({"metrics": [{"name": "n", "expr": "COUNT(*)"}, {"name": "N", "expr": "SUM(x)"}]}, "Duplicate"),
    ],
)
def test_ambiguous_or_unrepresentable_expressions_fail_import(tmp_path, fields, message):
    table = {"name": "orders", "base_table": {"table": "orders"}, **fields}
    with pytest.raises(ValueError, match=message):
        roundtrip(tmp_path, {"name": "sales", "tables": [table]})


def test_windowed_metric_cannot_export_as_its_raw_input(tmp_path):
    graph = SemanticGraph()
    metric = Metric(name="rolling", type="cumulative", agg="sum", sql="amount", window="7 days")
    graph.add_model(Model(name="orders", table="orders", metrics=[metric]))
    output = tmp_path / "sales.yaml"
    with pytest.raises(ConversionFidelityError, match="rolling"):
        export_semantic_graph(graph, output, target_format="snowflake")
    assert not output.exists()


def test_snowflake_expression_scope_and_protected_sql(tmp_path):
    table = {
        "name": "orders",
        "base_table": {"table": "orders"},
        "metrics": [{"name": "n", "expr": "COUNT_IF(label = '{model}.status')"}],
        "filters": [{"name": "active", "expr": "label <> $$literal {model}.text$$ /* {model}.comment */"}],
    }
    graph, _, exported = roundtrip(tmp_path, {"name": "retail", "tables": [table]})
    assert exported["tables"] == [table]
    orders = graph.models["orders"]
    orders.dimensions = [
        Dimension(name="uid", type="numeric"),
        Dimension(name="created", type="time", sql='{model}."Created"'),
    ]
    orders.metrics = [
        Metric(name="rows", agg="count"),
        Metric(name="qualified_rows", agg="count", sql="{model}.*"),
        Metric(name="qualified_matches", agg="count", sql="orders.*", filters=["active"]),
        Metric(name="total", agg="sum", sql="{model}.amount"),
        Metric(name="region", type="derived", sql='MAX(orders."Region")'),
        Metric(name="spread", agg="variance_pop", sql="amount"),
        Metric(name="matched", agg="count", filters=["{model}.label = '{model}.status'"]),
    ]
    output = tmp_path / "native.yaml"
    SnowflakeAdapter().export(graph, output)
    native = yaml.safe_load(output.read_text())["tables"][0]
    assert native["dimensions"][0]["expr"] == "uid"
    assert native["time_dimensions"][0]["expr"] == '"Created"'
    assert native["facts"][0]["expr"] == "amount"
    assert {m["name"]: m["expr"] for m in native["metrics"]} == {
        "rows": "COUNT(*)",
        "qualified_rows": "COUNT(*)",
        "qualified_matches": "COUNT(CASE WHEN active THEN 1 END)",
        "region": 'MAX("Region")',
        "spread": "VAR_POP(amount)",
        "matched": "COUNT(CASE WHEN label = '{model}.status' THEN 1 END)",
    }
    orders.metrics.append(Metric(name="foreign_sum", type="derived", sql="SUM(other.amount)"))
    with pytest.raises(ValueError, match="other.amount"):
        SnowflakeAdapter().export(graph, tmp_path / "invalid.yaml")


def test_single_column_uniqueness_and_reordered_compound_key(tmp_path):
    table = {
        "name": "orders",
        "base_table": {"table": "orders"},
        "primary_key": {"columns": ["tenant", "order_id"]},
        "unique_keys": [{"columns": ["order_id", "tenant"]}],
        "dimensions": [{"name": "external_id", "expr": "external_id", "data_type": "TEXT", "unique": True}],
    }
    graph, restored, exported = roundtrip(tmp_path, {"name": "retail", "tables": [table]})
    assert ["external_id"] in graph.models["orders"].unique_keys
    assert restored.models["orders"].unique_keys == [["external_id"]]
    assert "unique_keys" not in exported["tables"][0]
    graph.models["orders"].unique_keys = []
    output = tmp_path / "edited.yaml"
    SnowflakeAdapter().export(graph, output)
    assert SnowflakeAdapter().parse(output).models["orders"].unique_keys is None


def test_omitted_types_and_invalid_aggregation(tmp_path):
    table = {
        "name": "orders",
        "base_table": {"table": "orders"},
        "dimensions": [{"name": "id", "expr": "id"}],
        "time_dimensions": [{"name": "quarter_name", "expr": "quarter_name"}],
        "facts": [{"name": "amount", "expr": "amount"}],
    }
    document = {"name": "sales", "tables": [table]}
    _, _, exported = roundtrip(tmp_path, document)
    assert exported == document
    for invalid in ("unsupported", False, 12):
        table["facts"][0]["default_aggregation"] = invalid
        with pytest.raises(ValueError, match="default_aggregation"):
            roundtrip(tmp_path, document)


@pytest.mark.parametrize("scope", ["view", "table", "sidecar"])
def test_duplicate_metrics_rejected_in_own_scope(tmp_path, scope):
    table = {"name": "orders", "base_table": {"table": "orders"}}
    document = {"name": "retail", "tables": [table]}
    metrics = [{"name": "total", "expr": "SUM(amount)"}, {"name": "total", "expr": "MAX(amount)"}]
    if scope == "sidecar":
        table["metrics"] = [metrics[0]]
        document["metrics"] = [{"table": "orders", **metrics[1]}]
    else:
        (table if scope == "table" else document)["metrics"] = metrics
    with pytest.raises(ValueError, match="Duplicate Snowflake"):
        roundtrip(tmp_path, document)


@pytest.mark.parametrize("table", [None, "missing"])
def test_directory_loader_rejects_duplicate_snowflake_view_metrics(tmp_path, table):
    for index in (1, 2):
        metric = {"name": "revenue", "expr": f"orders.net * {index}"}
        if index == 2 and table:
            metric["table"] = table
        (tmp_path / f"view_{index}.yaml").write_text(yaml.safe_dump({"name": "sales", "metrics": [metric]}))
    layer = SemanticLayer(auto_register=False)
    with pytest.raises(ValueError, match="revenue"):
        load_from_directory(layer, tmp_path, strict=True)


def test_project_loader_preserves_sources_and_resolves_native_sidecars(tmp_path):
    tables = tmp_path / "tables.yaml"
    tables.write_text("""
name: store
tables:
  - name: products
    base_table: {table: products}
    primary_key: {columns: [id]}
    facts: [{name: net, expr: price - cost}]
""")
    sidecar = tmp_path / "metrics.yml"
    sidecar.write_text("""
name: store
metrics:
  - {name: revenue, table: products, expr: SUM(net)}
  - {name: revenue, table: orders, expr: SUM(ORDERS.amount)}
  - {name: combined, expr: orders.revenue + products.revenue}
relationships:
  - name: purchase
    left_table: orders
    right_table: products
    relationship_columns: [{left_column: item, right_column: id}]
""")
    (tmp_path / "native.yml").write_text("models: [{name: orders, table: orders, primary_key: id}]")
    graph = SnowflakeAdapter().parse_files(iter([sidecar, tables]))
    assert set(graph.models) == {"products"}
    products = graph.models["products"]
    assert products._source_file == products.get_metric("net")._source_file == str(tables)
    assert products.get_metric("revenue")._source_file == graph.metrics["combined"]._source_file == str(sidecar)
    assert graph._pending_table_metrics[0][1]._source_file == str(sidecar)

    layer = SemanticLayer(auto_register=False)
    load_from_directory(layer, tmp_path, strict=True)
    graph = layer.graph
    assert graph.models["orders"]._source_file == "native.yml"
    assert graph.models["products"]._source_file == tables.name
    assert graph.metrics["combined"]._source_file == sidecar.name
    assert graph.models["orders"].relationships[0].foreign_key == "item"
    with duckdb.connect() as db:
        db.execute("create table products as select 1 as id, 90 as price, 8 as cost")
        db.execute("create table orders as select 1 as id, 1 as item, 22 as amount")
        for model, expected in (("products", 82), ("orders", 22)):
            sql = layer.compile(metrics=[f"{model}.revenue"])
            assert db.execute(sql).fetchone() == (expected,)


@pytest.mark.parametrize("hints", [{}, {"bsl_how": "inner"}])
def test_one_to_many_reverses_every_pair_without_changing_join_semantics(tmp_path, hints):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="customers",
            table="customers",
            primary_key=["tenant", "id"],
            relationships=[
                Relationship(name="orders", type="one_to_many", foreign_key=["org", "customer"], metadata=hints)
            ],
        )
    )
    graph.add_model(Model(name="orders", table="orders"))
    path = tmp_path / "retail.yaml"
    SnowflakeAdapter().export(graph, path)
    rel = yaml.safe_load(path.read_text())["relationships"][0]
    assert (rel["left_table"], rel["right_table"], rel["relationship_type"]) == ("orders", "customers", "many_to_one")
    assert rel.get("join_type") == hints.get("bsl_how")
    assert rel["relationship_columns"] == [
        {"left_column": "org", "right_column": "tenant"},
        {"left_column": "customer", "right_column": "id"},
    ]


def test_mirrored_native_edges_share_one_exported_relationship(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="customers",
            table="customers",
            primary_key="id",
            relationships=[
                Relationship(name="orders", type="one_to_many", foreign_key="customer_id"),
            ],
        )
    )
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            relationships=[
                Relationship(name="customers", type="many_to_one", foreign_key="customer_id"),
            ],
        )
    )
    path = tmp_path / "retail.yaml"
    SnowflakeAdapter().export(graph, path)
    assert len(yaml.safe_load(path.read_text())["relationships"]) == 1


def test_conflicting_named_join_in_sidecar_is_rejected(tmp_path):
    rel = {
        "name": "customer",
        "left_table": "orders",
        "right_table": "customers",
        "relationship_columns": [{"left_column": "customer_id", "right_column": "id"}],
    }
    path = tmp_path / "orders.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "name": "sales",
                "tables": [{"name": name, "base_table": {"table": name}} for name in ("orders", "customers")],
                "relationships": [rel],
            }
        )
    )
    adapter = SnowflakeAdapter()
    graph = adapter.parse(path)
    with pytest.raises(ValueError, match="Conflicting Snowflake relationship"):
        adapter.apply_pending_relationships([{**rel, "join_type": "inner"}], graph.models)
    with pytest.raises(ValueError, match="relationship_columns"):
        adapter.apply_pending_relationships(
            [{**rel, "relationship_columns": [*rel["relationship_columns"], {"left_column": "tenant"}]}], graph.models
        )
    assert len(graph.models["orders"].relationships) == 1


def test_compound_keys_types_sources_and_context(tmp_path):
    document = {
        "name": "retail",
        "description": "Original model",
        "tables": [
            {
                "name": "orders",
                "base_table": {"definition": "SELECT * FROM raw_orders"},
                "primary_key": {"columns": ["tenant", "id"]},
                "unique_keys": [{"columns": ["tenant", "external_id"]}],
                "synonyms": ["purchases"],
                "dimensions": [
                    {"name": "tenant", "expr": "tenant", "data_type": "NUMBER(38,0)"},
                    {"name": "id", "expr": "id", "data_type": "DECIMAL(12, 2)"},
                ],
                "time_dimensions": [{"name": "created", "expr": "created", "data_type": "TIMESTAMP_TZ(9)"}],
                "facts": [
                    {"name": "amount", "expr": "amount", "data_type": "NUMBER(12,2)", "default_aggregation": "sum"}
                ],
            }
        ],
    }
    before, after, exported = roundtrip(tmp_path, document)
    model = after.models["orders"]
    assert model.primary_key == ["tenant", "id"]
    assert model.unique_keys == [["tenant", "external_id"]]
    assert model.sql == "SELECT * FROM raw_orders"
    assert model.table is None
    assert [d.type for d in model.dimensions] == ["numeric", "numeric", "time"]
    assert exported["name"] == "retail"
    assert exported["description"] == "Original model"
    assert exported["tables"] == document["tables"]
    # Native edits must supersede retained type metadata.
    before.models["orders"].dimensions[0].type = "boolean"
    SnowflakeAdapter().export(before, tmp_path / "edited.yaml")
    assert (
        yaml.safe_load((tmp_path / "edited.yaml").read_text())["tables"][0]["dimensions"][0]["data_type"] == "BOOLEAN"
    )


def test_compound_inner_join_keeps_results(tmp_path):
    document = {
        "name": "retail",
        "tables": [
            {
                "name": "orders",
                "base_table": {"table": "orders"},
                "primary_key": {"columns": ["tenant", "id"]},
                "facts": [{"name": "amount", "expr": "amount", "default_aggregation": "sum"}],
            },
            {
                "name": "customers",
                "base_table": {"table": "customers"},
                "primary_key": {"columns": ["tenant", "id"]},
                "dimensions": [{"name": "region", "expr": "region", "data_type": "TEXT"}],
            },
        ],
        "relationships": [
            {
                "name": "customer",
                "left_table": "orders",
                "right_table": "customers",
                "relationship_type": "many_to_one",
                "join_type": "inner",
                "relationship_columns": [
                    {"left_column": "tenant", "right_column": "tenant"},
                    {"left_column": "customer_id", "right_column": "id"},
                ],
            }
        ],
    }
    before, after, exported = roundtrip(tmp_path, document)
    assert exported["relationships"] == document["relationships"]
    with duckdb.connect() as db:
        db.execute(
            "CREATE TABLE orders AS SELECT * FROM (VALUES (1,1,1,10), (2,1,1,20), (3,1,1,7)) t(tenant,id,customer_id,amount)"
        )
        db.execute("CREATE TABLE customers AS SELECT * FROM (VALUES (1,1,'north'), (2,1,'south')) t(tenant,id,region)")
        for graph in (before, after):
            layer = SemanticLayer()
            layer.graph = graph
            sql = layer.compile(dimensions=["customers.region"], metrics=["orders.amount"])
            assert sorted(db.execute(sql).fetchall()) == [("north", 10), ("south", 20)]


@pytest.mark.parametrize("kind", ["many_to_one", "one_to_one"])
def test_native_relationship_key_defaults_and_direction(tmp_path, kind):
    graph = SemanticGraph()
    customers = Model(
        name="customers",
        table="customers",
        primary_key=["tenant", "id"],
        dimensions=[Dimension(name="region", type="categorical")],
    )
    orders = Model(
        name="orders",
        table="orders",
        primary_key=["tenant", "id"],
        metrics=[Metric(name="amount", agg="sum", sql="amount")],
    )
    if kind == "many_to_one":
        orders.relationships = [Relationship(name="customers", type=kind, foreign_key=["tenant", "customer_id"])]
    else:
        customers.relationships = [Relationship(name="orders", type=kind, foreign_key=["tenant", "customer_id"])]
    graph.add_model(customers)
    graph.add_model(orders)
    adapter = SnowflakeAdapter()
    adapter.export(graph, tmp_path / "native.yaml")
    restored = adapter.parse(tmp_path / "native.yaml")
    source = "orders" if kind == "many_to_one" else "customers"
    rel = restored.models[source].relationships[0]
    assert rel.foreign_key_columns == ["tenant", "customer_id"]
    assert rel.primary_key_columns == ["tenant", "id"]


def test_native_implicit_join_keeps_unmatched_rows_on_reverse_traversal(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(name="customers", table="customers", primary_key="id", metrics=[Metric(name="credits", agg="sum")])
    )
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            dimensions=[Dimension(name="region", type="categorical")],
            relationships=[Relationship(name="customers", type="many_to_one", foreign_key="customer_id")],
        )
    )
    output = tmp_path / "native.yaml"
    adapter = SnowflakeAdapter()
    adapter.export(graph, output)
    with duckdb.connect() as db:
        db.execute("create table customers as select * from (values (1, 20), (2, 70)) t(id, credits)")
        db.execute(
            "create table orders as select * from (values (1, 1, 'NZ'), (2, 3, 'US')) t(id, customer_id, region)"
        )
        for source in (graph, adapter.parse(output)):
            layer = SemanticLayer()
            layer.graph = source
            sql = layer.compile(metrics=["customers.credits"], dimensions=["orders.region"])
            assert set(db.execute(sql).fetchall()) == {("NZ", 20), (None, 70)}


def test_temporal_dimension_role_and_quoted_source_survive(tmp_path):
    document = {
        "name": "quoted",
        "tables": [
            {
                "name": "audit",
                "base_table": {"database": '"warehouse.db"', "schema": '"Public"', "table": '"Audit.Events"'},
                "dimensions": [{"name": "recorded", "expr": "recorded", "data_type": "TIMESTAMP_NTZ(6)"}],
                "time_dimensions": [{"name": "year", "expr": "year", "data_type": "NUMBER(38,0)"}],
            }
        ],
    }
    before, after, exported = roundtrip(tmp_path, document)
    assert exported["tables"] == document["tables"]
    assert before.models["audit"].dimensions[0].type == "time"
    assert after.models["audit"].primary_key is None


def test_temporal_labels_group_on_their_values_without_date_truncation(tmp_path):
    table = {
        "name": "periods",
        "base_table": {"table": "periods"},
        "time_dimensions": [
            {"name": "year_number", "expr": "yr", "data_type": "NUMBER(38,0)"},
            {"name": "quarter_name", "expr": "qtr", "data_type": "TEXT"},
            {"name": "period_label", "expr": "label"},
        ],
        "metrics": [{"name": "n", "expr": "COUNT(*)"}],
    }
    before, after, exported = roundtrip(tmp_path, {"name": "calendar", "tables": [table]})
    assert exported["tables"] == [table]
    with duckdb.connect() as db:
        db.execute("create table periods as select 2026 as yr, 'Q1' as qtr, 'Spring' as label")
        for graph in (before, after):
            layer = SemanticLayer(auto_register=False)
            layer.graph = graph
            sql = layer.compile(
                dimensions=[f"periods.{d['name']}" for d in table["time_dimensions"]], metrics=["periods.n"]
            )
            assert db.execute(sql).fetchall() == [(2026, "Q1", "Spring", 1)]


@pytest.mark.parametrize(
    "kind,join_type",
    [
        ("one_to_many", "left_outer"),
        ("many_to_many", "left_outer"),
        ("many_to_one", "right_outer"),
        ("many_to_one", "full_outer"),
    ],
)
def test_unsupported_vendor_relationships_reject_before_write(tmp_path, kind, join_type):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="a",
            table="a",
            primary_key="id",
            relationships=[
                Relationship(name="b", type=kind, foreign_key="id", primary_key="id", metadata={"join_type": join_type})
            ],
        )
    )
    graph.add_model(Model(name="b", table="b", primary_key="id"))
    output = tmp_path / "invalid.yaml"
    with pytest.raises(ValueError, match="[Uu]nsupported"):
        SnowflakeAdapter().export(graph, output)
    assert not output.exists()


def test_native_ossie_logical_types_export_precisely(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            dimensions=[
                Dimension(name="id", type="numeric", logical_data_type="Integer"),
                Dimension(name="date", type="time", logical_data_type="Date"),
                Dimension(name="ts", type="time", logical_data_type="DateTimeTz"),
                Dimension(name="year", type="time", logical_data_type="Integer", declared_is_time=True),
            ],
        )
    )
    output = tmp_path / "typed.yaml"
    SnowflakeAdapter().export(graph, output)
    table = yaml.safe_load(output.read_text())["tables"][0]
    assert table["dimensions"][0]["data_type"] == "NUMBER(38,0)"
    assert [field["data_type"] for field in table["time_dimensions"]] == ["DATE", "TIMESTAMP_TZ", "NUMBER(38,0)"]


@pytest.mark.parametrize("source_type", [None, "left_outer", "inner"])
@pytest.mark.parametrize("edited_field", ["join_type", "bsl_how", "both"])
def test_edited_join_type_overrides_imported_default(tmp_path, source_type, edited_field):
    relationship = {
        "left_table": "orders",
        "right_table": "customers",
        "relationship_type": "many_to_one",
        "relationship_columns": [{"left_column": "customer_id", "right_column": "id"}],
    }
    if source_type:
        relationship["join_type"] = source_type
    document = {
        "name": "retail",
        "tables": [{"name": name, "base_table": {"table": name}} for name in ("orders", "customers")],
        "relationships": [relationship],
    }
    graph, _, untouched = roundtrip(tmp_path, document)
    assert untouched["relationships"] == [relationship]
    rel = graph.models["orders"].relationships[0]
    expected = "left_outer" if source_type == "inner" else "inner"
    for field in ("join_type", "bsl_how") if edited_field == "both" else [edited_field]:
        rel.metadata[field] = expected.removesuffix("_outer") if field == "bsl_how" else expected
    output = tmp_path / "edited.yaml"
    adapter = SnowflakeAdapter()
    adapter.export(graph, output)
    assert yaml.safe_load(output.read_text())["relationships"][0]["join_type"] == expected
    assert adapter.parse(output).models["orders"].relationships[0].metadata["bsl_how"] == expected.removesuffix(
        "_outer"
    )
