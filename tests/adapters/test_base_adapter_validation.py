"""Tests for BaseAdapter validation behavior."""

from sqlctx.adapters.base import BaseAdapter, filtered_aggregate_sql
from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.semantic_graph import SemanticGraph


class DummyAdapter(BaseAdapter):
    def parse(self, source):
        raise NotImplementedError


def test_filtered_aggregate_only_strips_executable_model_qualifiers():
    metric = Metric(name="labels", agg="max", sql="""COALESCE({model}."{model}.id", '{model}.label')""")
    assert filtered_aggregate_sql(metric, "orders") == """MAX(COALESCE("{model}.id", '{model}.label'))"""
    metric.filters = ["{model}.status <> '{model}.status'"]
    assert filtered_aggregate_sql(metric, "orders") == (
        """MAX(CASE WHEN status <> '{model}.status' THEN COALESCE("{model}.id", '{model}.label') END)"""
    )


def test_filtered_aggregate_keeps_source_spans_and_rejects_other_schemas():
    metric = Metric(name="total", agg="sum", sql="orders.amount::int", filters=["orders.paid -- cleared"])
    assert filtered_aggregate_sql(metric, "orders") == "SUM(CASE WHEN paid -- cleared\n THEN amount::int END)"
    metric.filters = ["archive.orders.paid"]
    assert filtered_aggregate_sql(metric, "orders") is None


def test_validate_reports_missing_pk_and_table():
    graph = SemanticGraph()
    graph.add_model(Model(name="orders", table=None, sql=None, primary_key=""))

    adapter = DummyAdapter()
    errors = adapter.validate(graph)

    assert "Model orders has no primary key" in errors
    assert "Model orders has neither table nor sql definition" in errors


def test_export_not_supported():
    adapter = DummyAdapter()
    try:
        adapter.export(SemanticGraph(), "out")
    except NotImplementedError as exc:
        assert "does not support export" in str(exc)
    else:
        raise AssertionError("Expected NotImplementedError")
