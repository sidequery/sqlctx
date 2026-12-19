"""Required-filter policies apply to derived graph metrics without Python SQL parsing."""

from unittest.mock import Mock

import pytest

from sqlctx import Dimension, Metric, Model, SemanticLayer

native = pytest.importorskip("sqlctx_rs")


@pytest.mark.parametrize(
    "formula",
    [
        "{events.count} * 2",
        "${events.count} * 2",
        "case when 'é{events.count}' = 'éevents.count' then 0 else {events.count} * 2 end",
    ],
)
def test_required_filters_precede_compilation_for_derived_metrics(monkeypatch, formula):
    layer = SemanticLayer(engine="rust", fallback=False, auto_register=False)
    try:
        layer.add_model(
            Model(
                name="events",
                table="event_rows",
                primary_key="id",
                dimensions=[Dimension(name="event_date", type="time", granularity="day")],
                metrics=[Metric(name="count", agg="count")],
                required_filters=["event_date"],
                invariant_filters=["event_date is not null"],
            )
        )
        layer.add_metric(Metric(name="total", type="derived", sql=formula))
        layer.adapter.execute("create table event_rows (id int, event_date date)")
        layer.adapter.execute("insert into event_rows values (1, '2024-01-01'), (2, '2023-01-01')")
        compiler = Mock(wraps=native.compile_with_semantic_input)
        monkeypatch.setattr(native, "compile_with_semantic_input", compiler)
        with pytest.raises(ValueError, match="must filter events.event_date"):
            layer.compile(metrics=["total"])
        compiler.assert_not_called()
        with pytest.raises(ValueError, match="must filter events.event_date"):
            layer.sql("select total from metrics")
        sql = layer.compile(metrics=["total"], filters=["events.event_date >= '2024-01-01'"])
        compiler.assert_called_once()
        assert layer.adapter.execute(sql).fetchall() == [(2,)]
        assert layer.graph.metrics["total"].sql == formula
    finally:
        layer.adapter.close()
