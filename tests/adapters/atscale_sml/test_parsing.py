"""Tests for AtScale SML adapter parsing."""

from pathlib import Path

import pytest
import yaml

from sqlctx import SemanticLayer
from sqlctx.adapters.atscale_sml import AtScaleSMLAdapter
from sqlctx.adapters.ossie import OssieAdapter


@pytest.fixture
def adapter():
    return AtScaleSMLAdapter()


@pytest.fixture
def fixtures_dir():
    return Path(__file__).parent.parent.parent / "fixtures" / "atscale_sml"


class TestAtScaleSMLParsing:
    def test_rollup_key_does_not_replace_a_declared_field(self, adapter, fixtures_dir, tmp_path):
        for source in fixtures_dir.glob("*.yml"):
            content = source.read_text()
            if source.name == "dataset_fact_sales.yml":
                content = content.replace("name: customer_id", "name: buyer_fk")
            if source.name == "model_sales.yml":
                content = content.replace("- customer_id", "- buyer_fk")
            (tmp_path / source.name).write_text(content)
        (tmp_path / "local.yml").write_text(
            """
object_type: dimension
unique_name: local
level_attributes:
  - unique_name: customer_id
    dataset: fact_sales
    name_column: sale_id
    key_columns: [sale_id]
"""
        )
        graph = adapter.parse(tmp_path)
        sales = graph.models["sales_model"]
        assert sales.get_dimension("customer_id").sql == "sale_id"
        rollup = sales.pre_aggregations[0]
        assert sales.get_dimension(rollup.dimensions[0]).sql == "buyer_fk"

        # The remote display level cannot be materialized directly from the
        # join key. A same-named local field is not a substitute.
        for source in tmp_path.glob("*.yml"):
            content = source.read_text()
            if "name_column: customer_id" in content:
                source.write_text(content.replace("name_column: customer_id", "name_column: customer_name"))
        with pytest.raises(ValueError, match="Cannot bind remote SML rollup level"):
            adapter.parse(tmp_path)

        output = tmp_path / "output"
        adapter.export(graph, output)
        restored = adapter.parse(output).models["sales_model"]
        assert restored.get_dimension(rollup.dimensions[0]).type == "numeric"
        layer = SemanticLayer(connection="duckdb:///:memory:")
        layer.adapter.execute(
            "create table sales as select *, date '2024-01-01' sale_date "
            "from (values (1, 100, 10), (2, 100, 20)) t(sale_id, buyer_fk, amount)"
        )
        materialized = rollup.generate_materialization_sql(sales.model_copy(update={"table": "sales"}))
        rows = layer.adapter.execute(materialized).fetchall()
        assert len(rows) == 1
        assert (rows[0][0], *rows[0][2:]) == (100, 30, 2)

    def test_reserved_measure_name_executes_and_roundtrips_mdx(self, adapter, fixtures_dir, tmp_path):
        for source in fixtures_dir.glob("*.yml"):
            (tmp_path / source.name).write_text(source.read_text().replace("total_sales", "order"))
        graph = adapter.parse(tmp_path)
        output = tmp_path / "output"
        adapter.export(graph, output)
        calculation = yaml.safe_load((output / "metrics" / "avg_order_value.yml").read_text())
        assert calculation["expression"] == "[Measures].[order] / [Measures].[order_count]"
        layer = SemanticLayer(connection="duckdb:///:memory:")
        layer.adapter.execute("create table sales as select * from (values (1, 10), (2, 20)) t(sale_id, amount)")
        layer.add_model(graph.models["sales_model"].model_copy(update={"table": "sales"}))
        assert layer.query(metrics=["sales_model.avg_order_value"]).fetchall() == [(15,)]

    def test_temporal_foreign_rollup_key_has_grain(self, adapter, fixtures_dir, tmp_path):
        for source in fixtures_dir.glob("*.yml"):
            content = source.read_text().replace(
                "name: customer_id\n    data_type: int", "name: customer_id\n    data_type: date"
            )
            (tmp_path / source.name).write_text(content)
        sales = adapter.parse(tmp_path).models["sales_model"]
        assert sales.get_dimension("customer_id").granularity == "day"

    def test_rollup_and_measure_arithmetic_survive_ossie(self, adapter, fixtures_dir, tmp_path):
        graph = adapter.parse(fixtures_dir)
        path = tmp_path / "sales.yaml"
        ossie = OssieAdapter()
        with pytest.warns(UserWarning, match="runtime extension"):
            ossie.export(graph, path, scope_name="sales", expression_dialect="ANSI_SQL", schema_version="0.3.0.dev0")
        restored = ossie.parse(path)
        sales = restored.models["sales_model"]
        assert sales.get_dimension("customer_id").sql == "customer_id"
        assert sales.pre_aggregations[0].dimensions == ["customer_id", "order_date"]
        average = sales.get_metric("avg_order_value")
        assert average.sql == "total_sales / order_count"

        output = tmp_path / "sml"
        adapter.export(restored, output)
        calculation = output / "metrics" / "avg_order_value.yml"
        assert (
            yaml.safe_load(calculation.read_text())["expression"]
            == "[Measures].[total_sales] / [Measures].[order_count]"
        )
        reimported = adapter.parse(output)
        assert not reimported.models["dim_regions"].metrics
        assert reimported.models["sales_model"].get_metric("avg_order_value").format == "standard"
        adapter.export(reimported, tmp_path / "export_again")
        layer = SemanticLayer(connection="duckdb:///:memory:")
        layer.adapter.execute("CREATE TABLE sales AS SELECT * FROM (VALUES (1, 10), (2, 20)) AS t(sale_id, amount)")
        layer.add_model(sales.model_copy(update={"table": "sales"}))
        assert layer.query(metrics=["sales_model.avg_order_value"]).fetchall() == [(15,)]

        average.sql = "total_sales + order_count"
        adapter.export(restored, output)
        assert yaml.safe_load(calculation.read_text())["expression"] == "total_sales + order_count"

    def test_parse_repository(self, adapter, fixtures_dir):
        graph = adapter.parse(fixtures_dir)

        assert "sales_model" in graph.models
        assert "dim_customers" in graph.models
        assert "dim_regions" in graph.models

        fact_sales = graph.models["sales_model"]
        dim_customers = graph.models["dim_customers"]
        dim_regions = graph.models["dim_regions"]

        assert fact_sales.table == "analytics.public.sales"
        assert dim_customers.table == "analytics.public.customers"
        assert dim_regions.table == "analytics.public.regions"

    def test_parse_dimensions(self, adapter, fixtures_dir):
        graph = adapter.parse(fixtures_dir)

        fact_sales = graph.models["sales_model"]
        dim_customers = graph.models["dim_customers"]
        dim_regions = graph.models["dim_regions"]

        order_date = fact_sales.get_dimension("order_date")
        assert order_date is not None
        assert order_date.type == "time"
        assert order_date.granularity == "day"

        customer_id = dim_customers.get_dimension("customer_id")
        assert customer_id is not None
        assert customer_id.type == "numeric"

        customer_name = dim_customers.get_dimension("customer_name")
        assert customer_name is not None
        assert customer_name.type == "categorical"
        assert customer_name.parent == "customer_id"

        region_name = dim_regions.get_dimension("region_name")
        assert region_name is not None
        assert region_name.type == "categorical"

    def test_parse_metrics(self, adapter, fixtures_dir):
        graph = adapter.parse(fixtures_dir)
        fact_sales = graph.models["sales_model"]
        dim_customers = graph.models["dim_customers"]

        total_sales = fact_sales.get_metric("total_sales")
        assert total_sales is not None
        assert total_sales.agg == "sum"
        assert total_sales.sql == "amount"
        assert total_sales.format == "standard"

        order_count = fact_sales.get_metric("order_count")
        assert order_count is not None
        assert order_count.agg == "count"
        assert order_count.sql == "sale_id"

        sales_stddev = fact_sales.get_metric("sales_stddev")
        assert sales_stddev is not None
        assert sales_stddev.type == "derived"
        assert sales_stddev.sql == "STDDEV_POP(amount)"

        sales_median = fact_sales.get_metric("sales_median")
        assert sales_median is not None
        assert sales_median.agg == "median"
        assert sales_median.sql == "amount"

        avg_order_value = fact_sales.get_metric("avg_order_value")
        assert avg_order_value is not None
        assert avg_order_value.type == "derived"
        assert "total_sales" in avg_order_value.sql

        customer_count = dim_customers.get_metric("customer_count")
        assert customer_count is not None
        assert customer_count.agg == "count_distinct"

    def test_parse_relationships(self, adapter, fixtures_dir):
        graph = adapter.parse(fixtures_dir)
        fact_sales = graph.models["sales_model"]
        dim_customers = graph.models["dim_customers"]

        rel_names = [rel.name for rel in fact_sales.relationships]
        assert "dim_customers" in rel_names

        customer_rel = next(rel for rel in fact_sales.relationships if rel.name == "dim_customers")
        assert customer_rel.type == "many_to_one"
        assert customer_rel.foreign_key == "customer_id"
        assert customer_rel.primary_key == "customer_id"

        customer_rel_names = [rel.name for rel in dim_customers.relationships]
        assert "dim_regions" in customer_rel_names

    def test_parse_aggregates_and_drillthroughs(self, adapter, fixtures_dir):
        graph = adapter.parse(fixtures_dir)
        fact_sales = graph.models["sales_model"]

        assert len(fact_sales.pre_aggregations) == 1
        preagg = fact_sales.pre_aggregations[0]
        assert preagg.name == "sales_rollup"
        assert "total_sales" in preagg.measures
        assert "order_count" in preagg.measures

        total_sales = fact_sales.get_metric("total_sales")
        assert total_sales.drill_fields is not None
        assert "customer_name" in total_sales.drill_fields
        assert "region_name" in total_sales.drill_fields


class TestAtScaleSMLEdgeCases:
    def test_parse_empty_file(self, adapter, tmp_path):
        empty_file = tmp_path / "empty.yml"
        empty_file.write_text("")

        graph = adapter.parse(empty_file)
        assert len(graph.models) == 0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
