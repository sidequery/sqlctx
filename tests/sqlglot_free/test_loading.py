"""Exercise native authoring and the installed CLI without external import adapters."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sqlctx.cli import app

pytest.importorskip("sqlctx_rs")

MODELS = Path(__file__).resolve().parents[2] / "examples/ecommerce/models"


def invoke(*args):
    return CliRunner().invoke(app, [*map(str, args), "--engine", "rust", "--no-fallback"])


def test_mixed_project():
    result = invoke("validate", MODELS, "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["rust_models"] == ["customers", "order_items", "orders", "products"]
    result = invoke(
        "query", "--models", MODELS, "--connection", "duckdb:///:memory:", "--metric", "discount_rate", "--dry-run"
    )
    assert result.exit_code == 0, result.output
    assert "discount_amount" in result.stdout and "quantity" in result.stdout


@pytest.mark.parametrize(
    "source,metric,table",
    [("products.sql", "products.product_count", "products"), ("orders.yml", "orders.revenue", "orders")],
)
def test_single_file(source, metric, table):
    result = invoke("query", "--models", MODELS / source, "--metric", metric, "--dry-run")
    assert result.exit_code == 0, result.output
    assert f"FROM {table}" in result.stdout


@pytest.mark.parametrize(
    "filename,definition",
    [
        (
            "sales.yml",
            """models:
  - name: sales
    sql: select 1 as id, 42 as amount
    primary_key: id
    sql_metrics: |
      METRIC (name revenue, agg sum, sql amount);
""",
        ),
        (
            "sales.sql",
            """---
name: sales
sql: select 1 as id, 42 as amount
primary_key: id
---
METRIC (name revenue, agg sum, sql amount);
""",
        ),
    ],
)
def test_embedded_definitions_execute(tmp_path, filename, definition):
    path = tmp_path / filename
    path.write_text(definition)
    (tmp_path / "invalid.yml").write_text("models: [")
    result = invoke("query", "--models", path, "--metric", "sales.revenue")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip().splitlines() == ["revenue", "42"]


def test_semantic_sql_cli(tmp_path):
    (tmp_path / "sales.yml").write_text(
        """models:
  - name: sales
    sql: select 1 as id, 42 as amount
    primary_key: id
    metrics:
      - name: revenue
        sql: amount
        agg: sum
"""
    )
    sql = "select sales.revenue from sales"
    result = invoke("rewrite", "--models", tmp_path, sql)
    assert result.exit_code == 0, result.output
    assert "amount" in result.stdout
    result = invoke("query", "--models", tmp_path, sql)
    assert result.exit_code == 0, result.output
    assert result.stdout.strip().splitlines() == ["revenue", "42"]


def test_sql_metric_references_sibling_model(tmp_path):
    (tmp_path / "metrics.sql").write_text("METRIC (name doubled, type derived, sql sales.revenue * 2);")
    (tmp_path / "sales.yml").write_text(
        """models:
  - name: sales
    sql: select 1 as id, 21 as amount
    primary_key: id
    metrics:
      - name: revenue
        sql: amount
        agg: sum
"""
    )
    result = invoke("query", "--models", tmp_path, "--metric", "doubled")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip().splitlines() == ["doubled", "42"]


def test_standalone_sql_graph_preserves_model_and_metrics():
    from sqlctx.rust_bridge import load_graph_from_sql_with_rust

    graph = load_graph_from_sql_with_rust((MODELS / "products.sql").read_text())
    products = graph.models["products"]
    assert products.primary_key == "product_id"
    assert products.get_metric("avg_price").sql == "price"


def test_unknown_native_field_fails_validation(tmp_path):
    (tmp_path / "bad.yml").write_text("models: [{name: orders, table: orders, primay_key: id}]")
    result = invoke("validate", tmp_path, "--json")
    assert result.exit_code == 1
    assert "primay_key" in str(json.loads(result.stdout)["errors"])
