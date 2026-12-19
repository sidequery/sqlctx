"""Native YAML declarations and queries exercise the actual Rust runtime."""

import json
from pathlib import Path

import duckdb
import pytest
import yaml

from sqlctx.core.table_calculation import TableCalculation
from sqlctx.sql.table_calc_processor import TableCalculationProcessor

native = pytest.importorskip("sqlctx_rs")
DATA = json.loads((Path(__file__).parents[2] / "sqlctx-rs/tests/fixtures/selected_calculations.json").read_text())
SOURCE = {key: value for key, value in DATA["source"].items() if key != "input_dialect"}


@pytest.mark.parametrize("page", [{}, {"limit": 4, "offset": 2}, {"filters": ["samples.id < 0"]}])
def test_native_yaml_calculations_use_finalized_result(page):
    declarations = [TableCalculation(**value) for value in SOURCE["table_calculations"]]
    models = yaml.safe_dump(SOURCE)
    query = {**DATA["query"], **page}
    names = query.pop("table_calculations")
    with duckdb.connect() as conn:
        conn.execute(DATA["seed"])
        base = conn.execute(native.compile_with_yaml(models, yaml.safe_dump(query)))
        columns = [column[0] for column in base.description]
        expected, _ = TableCalculationProcessor(declarations).process(base.fetchall(), columns)
        query_yaml = yaml.safe_dump({**query, "table_calculations": names})
        assert native.validate_query_with_yaml(models, query_yaml) == []
        result = conn.execute(native.compile_with_yaml(models, query_yaml))
        assert [col[0] for col in result.description] == columns + names
        for row, reference in zip(result.fetchall(), expected, strict=True):
            for value, wanted in zip(row, reference, strict=True):
                if isinstance(wanted, (float, int)):
                    assert value == pytest.approx(wanted)
                else:
                    assert value == wanted


@pytest.mark.parametrize("names", [["absent"], ["running", "running"], ["dependent", "running"]])
def test_native_yaml_invalid_selections(names):
    query = yaml.safe_dump({**DATA["query"], "table_calculations": names})
    for operation in (native.validate_query_with_yaml, native.compile_with_yaml):
        with pytest.raises((ValueError, RuntimeError), match="calculation"):
            operation(yaml.safe_dump(SOURCE), query)


def test_mixed_sources_load_calculations_and_reject_duplicates(tmp_path):
    (tmp_path / "models.yml").write_text(yaml.safe_dump({"models": SOURCE["models"]}))
    catalog = "table_calculations: [{name: median, type: percentile, percentile: 0.5, field: value}]"
    (tmp_path / "extra.sql").write_text(f"---\n{catalog}\n---\n")
    payload = json.loads(native.load_graph_from_directory(str(tmp_path)))
    assert payload["table_calculations"][0]["percentile"] == 0.5
    (tmp_path / "duplicate.yml").write_text(catalog)
    with pytest.raises(ValueError, match="already exists"):
        native.load_graph_from_directory(str(tmp_path))


@pytest.mark.parametrize(
    "formula", ["-2**2", "2 ** -2", "2 ** 3 ** 2", "-5 % 3", "5 % -3", "1.0 // 0.1", "0.1e-3 * 2E4"]
)
def test_native_arithmetic_matches_python_processor(formula):
    calc = TableCalculation(name="expr", type="formula", expression=formula)
    [(expected,)], _ = TableCalculationProcessor([calc]).process([()], [])
    assert native.evaluate_table_calculation_expression(formula) == pytest.approx(expected)


def test_native_syntax_validation_does_not_evaluate_placeholder_values():
    assert native.validate_table_formula_expression("1 / (${value} - 1)")
    with pytest.raises(ValueError):
        native.evaluate_table_calculation_expression("1 / 0")
