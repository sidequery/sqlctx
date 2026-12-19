"""Execute the existing Yardstick result contract through the strict Rust route."""

import inspect
from itertools import product

import pytest

from sqlctx.sql.query_rewriter import QueryRewriter
from tests.queries import test_yardstick_query_rewriter as contracts
from tests.queries import test_yardstick_warnings as warning_contracts
from tests.queries.test_yardstick_query_rewriter import yardstick_paper_layer  # noqa: F401
from tests.queries.test_yardstick_warnings import warning_layer  # noqa: F401

yardstick_layer = contracts.yardstick_layer


def contract_cases():
    for module in (contracts, warning_contracts):
        for name, function in vars(module).items():
            if not name.startswith("test_") or not inspect.isfunction(function):
                continue
            parameter_groups = []
            for mark in getattr(function, "pytestmark", []):
                if mark.name != "parametrize":
                    continue
                names, values = mark.args[:2]
                names = [name.strip() for name in names.split(",")] if isinstance(names, str) else names
                parameter_groups.append(
                    [dict(zip(names, (value,) if len(names) == 1 else value, strict=True)) for value in values]
                )
            for index, combination in enumerate(product(*parameter_groups)):
                parameters = {key: value for group in combination for key, value in group.items()}
                yield pytest.param(function, parameters, id=f"{name}-{index}" if parameters else name)


@pytest.fixture(autouse=True)
def strict_rust(monkeypatch):
    runtime = pytest.importorskip("sqlctx_rs", reason="Requires the built Rust extension")
    assert callable(runtime.rewrite_with_semantic_input_context)
    assert callable(runtime.rewrite_with_semantic_input_context_diagnostics)
    original_init = QueryRewriter.__init__

    def initialize(self, *args, **kwargs):
        kwargs.update(use_rust_rewriter=True, rust_no_fallback=True)
        original_init(self, *args, **kwargs)

    def reject_python(*args, **kwargs):
        raise AssertionError("Yardstick result parity must not enter the Python rewriter")

    monkeypatch.setattr(QueryRewriter, "__init__", initialize)
    monkeypatch.setattr(QueryRewriter, "_rewrite_python", reject_python)
    monkeypatch.setattr(QueryRewriter, "_rewrite_yardstick_query", reject_python)


def test_inner_schema_and_correlated_alias_are_distinct(request):
    layer = request.getfixturevalue("yardstick_layer")
    layer.adapter.execute("CREATE SCHEMA _inner")
    layer.adapter.execute("CREATE TABLE _inner.rates(y INTEGER, rate INTEGER)")
    layer.adapter.execute("INSERT INTO _inner.rates VALUES (2022, 7), (2023, 9)")
    assert layer.sql(
        "SELECT _inner.year, AGGREGATE(_inner.revenue), "
        "(SELECT MAX(r.rate) FROM _inner.rates AS r WHERE r.y = _inner.year) "
        "FROM sales_yearly AS _inner GROUP BY _inner.year ORDER BY 1"
    ).fetchall() == [(2022, 150, 7), (2023, 225, 9)]


@pytest.mark.parametrize("contract,parameters", list(contract_cases()))
def test_yardstick_result_contract(contract, parameters, request):
    """Keep original result/error assertions, including nested and AT contexts."""
    arguments = {
        name: parameters[name] if name in parameters else request.getfixturevalue(name)
        for name in inspect.signature(contract).parameters
    }
    contract(**arguments)


def test_current_respects_the_group_and_the_dimension_type(yardstick_layer):
    assert yardstick_layer.sql(
        "SELECT year, AGGREGATE(revenue) AT (SET year=CURRENT year-1), "
        "SUM(AGGREGATE(revenue)) OVER () FROM sales_yearly "
        "WHERE year IN (2022,2023) GROUP BY year ORDER BY year"
    ).fetchall() == [(2022, None, 375), (2023, 150, 375)]
    assert yardstick_layer.sql(
        "SELECT AGGREGATE(revenue) AT (SET year=CURRENT year-1), "
        "AGGREGATE(revenue) AT (SET year=CAST('2023' AS VARCHAR) SET year=CURRENT year-1) "
        "FROM sales_yearly WHERE year=CAST('2023' AS VARCHAR)"
    ).fetchall() == [(150, 150)]


@pytest.mark.parametrize("predicate", ["abs(year) IN (2023)", "year=2023 OR year IS NOT DISTINCT FROM (1+NULL)"])
def test_ambiguous_predicates_do_not_prove_current(yardstick_layer, predicate):
    assert yardstick_layer.sql(
        f"SELECT AGGREGATE(revenue) AT (SET year=CURRENT year-1) FROM sales_yearly WHERE {predicate}"
    ).fetchall() == [(None,)]


def test_current_does_not_replay_volatile_predicates(yardstick_layer):
    yardstick_layer.adapter.execute("CREATE SEQUENCE years START 3000")
    assert yardstick_layer.sql(
        "SELECT COUNT(*), AGGREGATE(revenue) AT (SET year=CURRENT year-1) FROM sales_yearly WHERE year=nextval('years')"
    ).fetchall() == [(0, None)]
    assert yardstick_layer.adapter.execute("SELECT currval('years')").fetchall() == [(3003,)]


def test_view_named_inner_keeps_the_outer_group_key(yardstick_layer):
    model = yardstick_layer.graph.get_model("sales_yearly")
    yardstick_layer.add_model(model.model_copy(update={"name": "_inner"}))
    assert yardstick_layer.sql(
        "SELECT _inner.year, AGGREGATE(_inner.revenue) FROM _inner GROUP BY _inner.year ORDER BY 1"
    ).fetchall() == [(2022, 150), (2023, 225)]
