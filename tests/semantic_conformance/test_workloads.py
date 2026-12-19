"""Replay application queries on changing data against independent physical SQL."""

from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from sqlctx import SemanticLayer, load_from_directory
from sqlctx.codegen import extract_sql_literals
from sqlctx.dashboard import DashboardDocument
from tests.semantic_conformance.differential.harness import rows_equal

ROOT = Path(__file__).resolve().parents[2]
WORKLOADS = Path(__file__).parent / "fixtures" / "workloads"


def workload_cases():
    paths = sorted(WORKLOADS.glob("*.yml"))
    if not paths:
        raise ValueError("No workload fixtures found")
    for path in paths:
        workload = yaml.safe_load(path.read_text())
        if not workload["cases"] or not workload["states"]:
            raise ValueError(f"{path} needs nonempty cases and states")
        for name, case in workload["cases"].items():
            routes = [route for route in ("query", "sql") if route in case]
            if not routes:
                raise ValueError(f"{path}:{name} needs a structured query or semantic SQL")
            for route in routes:
                yield pytest.param(workload, case, route, id=f"{path.stem}-{name}-{route}")


def test_dashboard_workload_covers_client_and_chart_queries():
    """A new example query must acquire a reference result before CI passes."""
    workload = yaml.safe_load((WORKLOADS / "dashboard.yml").read_text())
    source = ROOT / workload["models"]
    cases = workload["cases"].values()
    assert {case["sql"] for case in cases if "sql" in case} == set(extract_sql_literals([source / "queries.ts"]))
    dashboard = DashboardDocument.from_file(source / "dashboard.yml")
    for tab in dashboard.tabs:
        for chart in tab["charts"]:
            query = dict(chart["query"])
            query.pop("interaction_preaggregations", None)  # dashboard UI option
            assert query in [case.get("query") for case in cases], chart["id"]


def fetch(result):
    return [column[0] for column in result.description], result.fetchall()


@pytest.mark.parametrize("workload,case,route", list(workload_cases()))
@pytest.mark.parametrize("engine", ["python", "rust"])
def test_workload(workload, case, route, engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs", reason="Workload parity requires the native extension")
    with SemanticLayer(engine=engine, fallback=False, auto_register=False) as layer:
        load_from_directory(layer, ROOT / workload["models"])
        # Keep the layer alive across changes to exercise repeated requests and cache hits.
        for state, setup in workload["states"].items():
            layer.adapter.execute(setup)
            expected_columns, expected = fetch(layer.adapter.execute(case["reference_sql"]))
            if route == "query":
                compiled = layer.compile(**deepcopy(case["query"]), user_attributes=case.get("user_attributes"))
                result = layer.adapter.execute(compiled)
            else:
                result = layer.sql(case["sql"], user_attributes=case.get("user_attributes"))
            assert layer.last_engine_selection == {"engine": engine, "reason": None}, state
            columns, rows = fetch(result)
            assert columns == expected_columns, state
            assert rows_equal(rows, expected, ordered=case.get("ordered", False)), (state, rows, expected)
            if order_keys := case.get("order_keys"):
                # Partial ordering allows arbitrary permutations only within ties.
                positions = [columns.index(key) for key in order_keys]
                actual_keys = [tuple(row[i] for i in positions) for row in rows]
                expected_keys = [tuple(row[i] for i in positions) for row in expected]
                assert rows_equal(actual_keys, expected_keys, ordered=True), state
