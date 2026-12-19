"""Execute count round trips and reject unsupported SQL before emitting a project."""

import duckdb
import pytest

from sqlctx.adapters.tmdl import TMDLAdapter
from sqlctx.core.dimension import Dimension
from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.semantic_graph import SemanticGraph
from tests.engine_helpers import compile_graph


def graph_with_metrics(metrics):
    graph = SemanticGraph()
    graph.add_model(
        Model(name="Sales", table="Sales", dimensions=[Dimension(name="flag", type="boolean")], metrics=metrics)
    )
    return graph


@pytest.mark.parametrize(
    "values,expected", [([True, False, None, True], (3, 2, 4)), ([None, None], (0, 0, 2)), ([], (0, 0, 0))]
)
def test_exported_counts_preserve_boolean_null_and_empty_semantics(tmp_path, values, expected):
    graph = graph_with_metrics(
        [
            Metric(name="NonNull", agg="count", sql="flag"),
            Metric(name="Unique", agg="count_distinct", sql="flag"),
            Metric(name="Rows", agg="count", sql="*"),
        ]
    )
    adapter = TMDLAdapter()
    destination = tmp_path / "counts.tmdl"
    adapter.export(graph, destination)
    content = destination.read_text()
    assert "COALESCE(COUNTA(Sales[flag]), 0)" in content
    assert "COALESCE(DISTINCTCOUNTNOBLANK(Sales[flag]), 0)" in content
    assert "COALESCE(COUNTROWS(Sales), 0)" in content
    # The native DAX parser validates generated syntax; execute its imported
    # semantics against NULL, Boolean and empty populations (no live engine).
    imported = adapter.parse(destination)
    assert imported.import_warnings == []
    sql = compile_graph(imported, metrics=["Sales.NonNull", "Sales.Unique", "Sales.Rows"])
    with duckdb.connect() as conn:
        conn.execute("CREATE TABLE Sales(flag BOOLEAN)")
        if values:
            conn.executemany("INSERT INTO Sales VALUES (?)", [(value,) for value in values])
        assert conn.execute(sql).fetchone() == expected


@pytest.mark.parametrize(
    "metric",
    [
        Metric(name="Derived", type="derived", sql="COALESCE(SUM(amount), 0)"),
        Metric(name="Expression", agg="sum", sql="amount * quantity"),
        Metric(name="Foreign", agg="sum", sql="other.amount"),
        Metric(name="Approximate", agg="approx_count_distinct", sql="flag"),
        Metric(name="BooleanDeviation", agg="stddev", sql="flag"),
        Metric(name="Filtered", agg="sum", sql="flag", filters=["flag IS NOT NULL"]),
        Metric(name="Filled", agg="sum", sql="flag", fill_nulls_with=0),
        Metric(name="Snapshot", agg="sum", sql="flag", non_additive_dimension="date"),
        Metric(name="Running", type="cumulative", agg="sum", sql="flag"),
    ],
)
def test_untranslated_sql_and_modifiers_fail_before_writing(tmp_path, metric):
    destination = tmp_path / "project"
    with pytest.raises(ValueError, match="TMDL export cannot"):
        TMDLAdapter().export(graph_with_metrics([metric]), destination)
    assert not destination.exists()


def test_preserved_dax_requires_unchanged_sql_and_explicit_dax_edits_win(tmp_path):
    source = tmp_path / "native.tmdl"
    source.write_text(
        "table Sales\n    column flag\n        dataType: boolean\n    measure Unique = DISTINCTCOUNT(Sales[flag])\n"
    )
    adapter = TMDLAdapter()
    graph = adapter.parse(source)
    metric = graph.models["Sales"].get_metric("Unique")
    destination = tmp_path / "output.tmdl"
    adapter.export(graph, destination)
    assert "DISTINCTCOUNT(Sales[flag])" in destination.read_text()
    metric.sql = "other_column"
    with pytest.raises(ValueError, match="edited SQL semantics"):
        adapter.export(graph, destination)
    metric.dax = "COUNTROWS(Sales)"
    adapter.export(graph, destination)
    assert "measure Unique = COUNTROWS(Sales)" in destination.read_text()


def test_sql_column_resolves_to_dax_display_name(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="Sales",
            table="Sales",
            dimensions=[Dimension(name="Revenue", type="numeric", sql="amount")],
            metrics=[Metric(name="Total", agg="sum", sql="amount")],
        )
    )
    destination = tmp_path / "aliased.tmdl"
    adapter = TMDLAdapter()
    adapter.export(graph, destination)
    assert "SUM(Sales[Revenue])" in destination.read_text()
    imported = adapter.parse(destination)
    sql = compile_graph(imported, metrics=["Sales.Total"])
    with duckdb.connect() as conn:
        conn.execute("CREATE TABLE Sales AS SELECT * FROM (VALUES (3), (5), (NULL)) t(amount)")
        assert conn.execute(sql).fetchone() == (8,)


def test_missing_column_is_not_exported_as_a_dangling_dax_reference(tmp_path):
    with pytest.raises(ValueError, match="cannot translate SQL"):
        TMDLAdapter().export(
            graph_with_metrics([Metric(name="Missing", agg="sum", sql="amount")]), tmp_path / "invalid.tmdl"
        )


def test_multiple_sql_fragments_are_rejected(tmp_path):
    with pytest.raises(ValueError, match="cannot translate SQL"):
        TMDLAdapter().export(
            graph_with_metrics([Metric(name="Extra", agg="sum", sql="flag; amount")]), tmp_path / "invalid.tmdl"
        )


def test_graph_level_metrics_are_not_silently_dropped(tmp_path):
    graph = graph_with_metrics([])
    graph.add_metric(Metric(name="Total", agg="count"))
    with pytest.raises(ValueError, match="graph-level metrics"):
        TMDLAdapter().export(graph, tmp_path / "out.tmdl")


@pytest.mark.parametrize("destination", ["out.tmdl", "project"])
def test_standard_calculated_columns_and_physical_edits_survive_export(tmp_path, destination):
    source = tmp_path / "sales.tmdl"
    source.write_text(
        "table Sales\n"
        "    column Amount\n        dataType: double\n        sourceColumn: amount\n"
        "    column Tax = Sales[Amount] * 1.2\n        dataType: double\n"
        "    column Gross =\n        Sales[Amount] + Sales[Tax]\n        dataType: double\n"
        "    measure Invalid = SUM(Sales[Tax])\n"
    )
    adapter = TMDLAdapter()
    graph = adapter.parse(source)
    sales = graph.models["Sales"]
    assert sales.get_metric("Invalid").has_untranslated_dax
    sales.get_dimension("Amount").sql = "new_amount"
    target = tmp_path / destination
    adapter.export(graph, target)
    reparsed = adapter.parse(target).models["Sales"]
    assert reparsed.get_dimension("Amount").sql == "new_amount"
    assert reparsed.get_dimension("Tax").dax == "Sales[Amount] * 1.2"
    assert reparsed.get_dimension("Gross").dax == "Sales[Amount] + Sales[Tax]"

    tax = sales.get_dimension("Tax")
    tax.sql = "amount * 3"
    with pytest.raises(ValueError, match="edited SQL"):
        adapter.export(graph, target)
    tax.dax = "Sales[Amount] * 3"
    adapter.export(graph, target)
    assert adapter.parse(target).models["Sales"].get_dimension("Tax").dax == tax.dax
    tax.dax = None
    with pytest.raises(ValueError, match="cannot translate SQL for column"):
        adapter.export(graph, tmp_path / "rejected")
    assert not (tmp_path / "rejected").exists()


def test_native_computed_dimension_requires_dax(tmp_path):
    graph = graph_with_metrics([])
    graph.models["Sales"].dimensions.append(
        Dimension(name="Label", type="categorical", sql="CASE WHEN flag THEN 'Yes' ELSE 'No' END")
    )
    with pytest.raises(ValueError, match="cannot translate SQL for column"):
        TMDLAdapter().export(graph, tmp_path / "out.tmdl")
    assert not (tmp_path / "out.tmdl").exists()


@pytest.mark.parametrize("suffix", [".pbip", ".PBIP", ".pbir", ".bim"])
def test_script_export_does_not_overwrite_project_metadata(tmp_path, suffix):
    target = tmp_path / f"Sales{suffix}"
    target.write_text('{"version":"1.0"}')
    with pytest.raises(ValueError, match="TMDL export cannot write"):
        TMDLAdapter().export(graph_with_metrics([]), target)
    assert target.read_text() == '{"version":"1.0"}'


@pytest.mark.parametrize("name", ["Sales.SemanticModel", "some.folder"])
def test_dotted_definition_directories_roundtrip(tmp_path, name):
    target = tmp_path / name
    if name == "some.folder":
        target.mkdir()
    adapter = TMDLAdapter()
    adapter.export(graph_with_metrics([]), target)
    assert (target / "definition" / "tables" / "Sales.tmdl").is_file()
    assert list(adapter.parse(target).models) == ["Sales"]


def test_implicit_physical_name_is_quoted_exactly_once(tmp_path):
    source = tmp_path / "input.tmdl"
    source.write_text("table Sales\n    column 'Unit Price'\n        dataType: double\n")
    adapter = TMDLAdapter()
    target = tmp_path / "output.tmdl"
    adapter.export(adapter.parse(source), target)
    assert 'sourceColumn: "Unit Price"' in target.read_text()
    assert adapter.parse(target).models["Sales"].get_dimension("Unit Price").sql == '"Unit Price"'


@pytest.mark.parametrize("column", ["Amount", "'Unit Price'"])
def test_renaming_an_implicit_column_keeps_its_physical_binding(tmp_path, column):
    source = tmp_path / "input.tmdl"
    source.write_text(f"table Sales\n    column {column}\n        dataType: double\n")
    adapter = TMDLAdapter()
    graph = adapter.parse(source)
    dim = graph.models["Sales"].dimensions[0]
    original_sql = dim.sql
    dim.name = "Renamed"
    target = tmp_path / "output.tmdl"
    adapter.export(graph, target)
    assert adapter.parse(target).models["Sales"].get_dimension("Renamed").sql == original_sql


def test_sample_statistic_uses_implicit_physical_name_and_skips_dax_columns(tmp_path):
    adapter = TMDLAdapter()
    graph = graph_with_metrics([Metric(name="Deviation", agg="stddev", sql='"Unit Price"')])
    sales = graph.models["Sales"]
    sales.dimensions.append(Dimension(name="Unit Price", type="numeric"))
    target = tmp_path / "sample.tmdl"
    adapter.export(graph, target)
    assert adapter.parse(target).models["Sales"].get_metric("Deviation").sql == '"Unit Price"'
    sales.get_dimension("Unit Price").dax = "1"
    with pytest.raises(ValueError, match="cannot translate SQL"):
        adapter.export(graph, target)
