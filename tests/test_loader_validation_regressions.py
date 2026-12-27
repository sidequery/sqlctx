"""Regression checks for loading a project through its public entry points."""

import duckdb
import pytest
import yaml

from sqlctx import Metric, Model, SemanticLayer, load_from_directory
from sqlctx.bootstrap import connection_config_example
from sqlctx.config import SqlctxConfig, build_connection_string
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.db.bigquery import BigQueryAdapter
from sqlctx.db.clickhouse import ClickHouseAdapter
from sqlctx.db.postgres import PostgreSQLAdapter
from sqlctx.db.snowflake import SnowflakeAdapter
from sqlctx.db.spark import SparkAdapter
from sqlctx.loaders import load_from_file
from sqlctx.paths import is_within
from sqlctx.project import ProjectContext
from sqlctx.validation import MetricValidationError, validate_metric, validate_query
from sqlctx.validation_runner import validate_directory


def test_configured_and_discovered_duckdb_files_preserve_literal_path(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    path = data / "team résumé %20 #1.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("create table saved as select 42 as answer")
    project = ProjectContext.discover(tmp_path)
    explicit = project.resolve_connection(database=path)
    discovered = project.resolve_connection()
    config = tmp_path / "sqlctx.yaml"
    config.write_text(yaml.safe_dump({"connection": {"type": "duckdb", "path": str(path.relative_to(tmp_path))}}))
    configured = ProjectContext.discover(tmp_path).resolve_connection()
    for url in (
        explicit.connection,
        discovered.connection,
        configured.connection,
        SemanticLayer._connection_dict_to_url({"path": str(path)}),
    ):
        assert "%2520" in url
        assert connection_config_example(url)["path"].endswith(path.name)
        with SemanticLayer(connection=url, auto_register=False) as layer:
            assert layer.conn.execute("select * from saved").fetchone() == (42,)
    assert list(data.iterdir()) == [path]


@pytest.mark.parametrize(
    ("adapter", "config", "expected"),
    [
        (PostgreSQLAdapter, {"type": "postgres", "host": "db", "username": "reader"}, "database"),
        (ClickHouseAdapter, {"type": "clickhouse", "host": "db"}, "database"),
        (SparkAdapter, {"type": "spark", "host": "db"}, "database"),
        (
            SnowflakeAdapter,
            {"type": "snowflake", "account": "org", "username": "reader", "password": "test", "schema": "café %20"},
            "database",
        ),
        (BigQueryAdapter, {"type": "bigquery", "project_id": "team-project"}, "dataset_id"),
    ],
)
def test_connection_builder_round_trips_components_once(adapter, config, expected):
    # Capture driver arguments at the network boundary, using real URL builders and parsers.
    class CaptureConnection(adapter):
        def __init__(self, **kwargs):
            self.arguments = kwargs

    name = "team %20 #café"
    url = build_connection_string(SqlctxConfig(connection={**config, expected: name}))
    received = CaptureConnection.from_url(url).arguments
    assert received[expected] == name
    if "schema" in config:
        assert received["schema"] == config["schema"]


@pytest.mark.parametrize("explicit", [False, True])
def test_broken_python_models_produce_diagnostics(tmp_path, caplog, explicit):
    file = tmp_path / "orders.py"
    file.write_text("from sqlctx import Model\norders = Model(name='orders', table='orders'\n")
    source = file if explicit else tmp_path
    load = load_from_file if explicit else load_from_directory
    with SemanticLayer(auto_register=False) as layer:
        with pytest.raises(ValueError, match="Could not parse .*orders.py"):
            load(layer, source)
        load(layer, source, strict=False)
        assert "Could not parse" in caplog.text and "orders.py" in caplog.text
        load(layer, source, allow_python=False)
        assert not layer.graph.models


def test_unrelated_invalid_python_is_ignored_by_directory_scan(tmp_path):
    file = tmp_path / "draft.py"
    file.write_text("def unfinished(")
    with SemanticLayer(auto_register=False) as layer:
        load_from_directory(layer, tmp_path)
        with pytest.raises(ValueError, match="Could not parse .*draft.py"):
            load_from_file(layer, file)


def test_new_output_under_existing_directory_is_contained(tmp_path):
    assert is_within(tmp_path / "new" / "output.yaml", tmp_path)
    link = tmp_path / "loop"
    link.symlink_to(link)
    assert not is_within(link / "output.yaml", tmp_path)


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_derived_metric_prefers_owning_model_and_ignores_dots_in_literals(order):
    graph = SemanticGraph()
    for name in order:
        metrics = [Metric(name="revenue", agg="sum", sql="amount")]
        if name == "b":
            metrics.extend(
                [
                    Metric(name="cost", agg="sum", sql="cost"),
                    Metric(name="profit", type="derived", sql="revenue - cost"),
                    Metric(
                        name="labeled",
                        type="derived",
                        sql="case when 'a.com' = 'a.com' then profit end /* a.revenue */",
                    ),
                    Metric(name="cross_model", type="derived", sql="a.revenue - cost"),
                ]
            )
        graph.add_model(Model(name=name, table=name, metrics=metrics))
    assert not validate_query(["b.profit", "b.labeled"], [], graph)
    assert any("No join path" in error for error in validate_query(["b.cross_model"], [], graph))


@pytest.mark.parametrize("base_first", [False, True])
def test_graph_metrics_are_registered_in_dependency_order(tmp_path, base_first):
    base, dependent = ("a", "b") if base_first else ("b", "a")
    (tmp_path / f"{base}.yml").write_text("""
models:
  - name: orders
    table: orders
    metrics:
      - {name: revenue, agg: sum, sql: amount}
metrics:
  - {name: adjusted, type: derived, sql: 'orders.revenue + 1'}
""")
    (tmp_path / f"{dependent}.yml").write_text("""
models: []
metrics:
  - {name: change, type: time_comparison, base_metric: share, comparison_type: yoy}
  - {name: share, type: ratio, numerator: adjusted, denominator: orders.revenue}
""")
    with SemanticLayer(auto_register=False) as layer:
        load_from_directory(layer, tmp_path)
        assert {"adjusted", "share", "change"} <= layer.graph.metrics.keys()
        assert not validate_query(["change"], [], layer.graph)


def test_cumulative_sql_reference_cycle_rejected_by_loader_and_validator(tmp_path):
    metrics = [
        {"name": "running", "type": "cumulative", "sql": "adjusted"},
        {"name": "adjusted", "type": "derived", "sql": "running + 1"},
    ]
    graph = SemanticGraph()
    for fields in metrics:
        graph.add_metric(Metric(**fields))
    for metric in graph.metrics.values():
        assert any("circular dependency" in error for error in validate_metric(metric, graph))
    (tmp_path / "calculations.yml").write_text(yaml.safe_dump({"models": [], "metrics": metrics}))
    with SemanticLayer(auto_register=False) as layer:
        with pytest.raises(MetricValidationError, match="circular dependency"):
            load_from_directory(layer, tmp_path)


@pytest.mark.parametrize("mismatch", [None, "source", "target"])
def test_validate_junction_checks_arity_per_endpoint(tmp_path, mismatch):
    relationship = {
        "name": "products",
        "type": "many_to_many",
        "through": "items",
        "foreign_key": ["order_id"] if mismatch == "source" else ["tenant", "order_id"],
        "primary_key": "sku",
        "related_foreign_key_columns": ["tenant", "sku"] if mismatch == "target" else ["sku"],
    }
    models = [
        {"name": "orders", "table": "orders", "primary_key": ["tenant", "id"], "relationships": [relationship]},
        {"name": "products", "table": "products", "primary_key": "sku"},
        {"name": "items", "table": "items"},
    ]
    (tmp_path / "relations.yaml").write_text(yaml.safe_dump({"models": models}))
    report = validate_directory(tmp_path)
    if mismatch:
        assert any(f"{mismatch} junction" in message for message in report.errors)
    else:
        assert report.passed, report.errors
        assert len(report.graph.find_relationship_path("orders", "products")) == 2


@pytest.mark.parametrize("prefix", ["\n  \n", "\ufeff\n"])
def test_public_sql_loader_recognizes_frontmatter_after_whitespace(tmp_path, prefix):
    source = tmp_path / "orders.sql"
    source.write_text(
        prefix + "---\nname: orders\ntable: orders\ndescription: 'Online --- retail'\n---\n"
        "METRIC (name revenue, agg sum, sql amount);\n"
    )
    with SemanticLayer(auto_register=False) as layer:
        load_from_file(layer, source)
        orders = layer.graph.get_model("orders")
        assert orders.description == "Online --- retail"
        assert orders.get_metric("revenue").sql == "amount"
