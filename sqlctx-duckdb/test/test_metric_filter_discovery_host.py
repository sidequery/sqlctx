"""SHOW METRICS describes the filter context for each projection form."""

import pytest
from test_catalog_host import execute
from test_yardstick_host import FACTS, MEASURE, MODEL


def contexts(rows):
    return {
        (row["model_name"], row["name"]): (row["bare_filter_context"], row["aggregate_filter_context"]) for row in rows
    }


@pytest.mark.parametrize("shared", [False, True], ids=["catalog", "shared"])
def test_metric_filter_contexts_survive_reopen(tmp_path, shared):
    database = tmp_path / "shop.duckdb"
    store = "set yardstick_definition_table='shop.main.definitions';" if shared else ""
    expected = {
        ("sales", "revenue"): ("caller", "caller"),
        ("yard_sales", "revenue"): ("declared", "caller"),
    }
    (initial,) = execute("show metrics;", setup=FACTS + MODEL + store + MEASURE, database=database)
    assert expected.items() <= contexts(initial).items()
    model, measure, dimensions, description = execute(
        """
        show metrics from sales;
        prepare inspect_measure as show metrics from yard_sales;
        execute inspect_measure;
        show dimensions from sales;
        describe model sales;
        """,
        setup=store,
        database=database,
    )
    assert contexts(model + measure) == expected
    for row in dimensions + description:
        assert "bare_filter_context" not in row
        assert "aggregate_filter_context" not in row


def test_metric_filter_context_uses_qualified_measure_identity():
    model, measure = execute(
        """
        show metrics from sales;
        show metrics from reports.sales;
        """,
        setup=FACTS
        + MODEL
        + """
        create schema reports;
        create view reports.sales as select region, sum(amount) as measure revenue from facts;
        """,
    )
    assert list(contexts(model).values()) == [("caller", "caller")]
    assert list(contexts(measure).values()) == [("declared", "caller")]
