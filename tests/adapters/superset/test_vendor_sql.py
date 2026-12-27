from pathlib import Path

import yaml

from sqlctx.adapters.superset import SupersetAdapter


def test_video_game_sales_sized_numeric_columns_roundtrip(tmp_path):
    adapter = SupersetAdapter()
    graph = adapter.parse(Path(__file__).parents[2] / "fixtures/superset/video_game_sales.yaml")
    output = tmp_path / "export.yaml"
    adapter.export(graph, output)
    for version in (graph, adapter.parse(output)):
        model = version.models["video_game_sales"]
        for region in ("eu", "global", "jp", "na", "other"):
            assert model.get_dimension(f"{region}_sales").type == "numeric"


def test_bigquery_aggregate_and_int64_roundtrip(tmp_path):
    source = tmp_path / "orders.yaml"
    source.write_text("""
table_name: orders
columns:
  - {column_name: quantity, type: INT64}
  - {column_name: location, type: POINT}
metrics:
  - metric_name: total
    metric_type: sum
    expression: SUM(`order amount`)
""")
    adapter = SupersetAdapter()
    graph = adapter.parse(source)
    output = tmp_path / "export.yaml"
    adapter.export(graph, output)
    assert yaml.safe_load(output.read_text())["metrics"][0]["expression"] == "SUM(`order amount`)"
    model = adapter.parse(output).models["orders"]
    assert model.get_dimension("quantity").type == "numeric"
    assert model.get_dimension("location").type == "categorical"
