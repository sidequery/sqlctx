"""Default runtime dispatch, with the native boundary supplied by a test double."""

import sys
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

import sqlctx.core.semantic_layer as semantic_layer_module
import sqlctx.runtime as runtime
import sqlctx.rust_bridge as rust_bridge
from sqlctx import Dimension, Explore, Metric, Model, PreAggregation, SavedQuery, SecurityPolicy, SemanticLayer
from sqlctx.config import RuntimeConfig
from sqlctx.core.semantic_layer import SecurityError
from sqlctx.semantic_handoff import RustBackendUnavailableError, UnsupportedSemanticFeaturesError
from tests.optional_dep_stubs import NativeTransportStub


@pytest.fixture(autouse=True)
def normal_runtime_environment(monkeypatch):
    monkeypatch.delenv("SQLCTX_ENGINE", raising=False)
    for key in list(runtime.os.environ):
        if key.startswith("SQLCTX_RS_"):
            monkeypatch.delenv(key)


class Runtime(NativeTransportStub):
    def __init__(self):
        super().__init__("orders", "count")

    def validate_with_semantic_input(self, *_args):
        return []

    def compile_with_semantic_input(self, *_args):
        return "SELECT 42 AS count"

    def rewrite_with_semantic_input(self, *_args):
        return "SELECT 42 AS count"

    def rewrite_with_semantic_input_context(self, *_args):
        return "SELECT 42 AS count"


def _count_layer(**kwargs):
    layer = SemanticLayer(auto_register=False, **kwargs)
    layer.add_model(Model(name="orders", table="orders", metrics=[Metric(name="count", agg="count")]))
    layer.adapter.execute("create table orders(id integer); insert into orders values (1), (2)")
    return layer


@pytest.mark.parametrize(
    "system,machine,expected",
    [
        ("linux", "x86_64", "auto"),
        ("linux", "aarch64", "auto"),
        ("darwin", "x86_64", "auto"),
        ("darwin", "arm64", "auto"),
        ("win32", "AMD64", "auto"),
        ("win32", "ARM64", "python"),
        ("linux", "riscv64", "python"),
        ("emscripten", "wasm32", "python"),
    ],
)
def test_default_matches_wheel_platforms(monkeypatch, system, machine, expected):
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(runtime.platform, "machine", lambda: machine)
    assert runtime.default_engine() == RuntimeConfig().engine == expected


def test_unsupported_platform_compiles_with_python_without_native_import(monkeypatch):
    monkeypatch.setattr(runtime, "native_platform", lambda: False)

    def unexpected_native_import():
        raise AssertionError("The Python default must not initialize Rust")

    monkeypatch.setattr(semantic_layer_module, "get_rust_module", unexpected_native_import)
    monkeypatch.setattr(rust_bridge, "get_rust_module", unexpected_native_import)
    with _count_layer() as layer:
        assert layer.adapter.execute(layer.compile(metrics=["orders.count"])).fetchall() == [(2,)]
        assert layer.last_engine_selection == {"engine": "python", "reason": None}
    assert RuntimeConfig().engine == "python"


def test_explicit_rust_compiles_with_native_runtime(monkeypatch):
    native = Runtime()
    monkeypatch.setattr(semantic_layer_module, "get_rust_module", lambda: native)
    monkeypatch.setattr(rust_bridge, "get_rust_module", lambda: native)
    with _count_layer(engine="rust") as layer:
        assert layer.adapter.execute(layer.compile(metrics=["orders.count"])).fetchall() == [(42,)]
        assert layer.last_engine_selection == {"engine": "rust", "reason": None}


def test_missing_explicit_rust_runtime_does_not_silently_fall_back(monkeypatch):
    def unavailable():
        raise RustBackendUnavailableError("missing native package")

    monkeypatch.setattr(semantic_layer_module, "get_rust_module", unavailable)
    with pytest.raises(RustBackendUnavailableError, match="missing native package"):
        SemanticLayer(engine="rust")
    assert SemanticLayer(engine="python").engine == "python"
    assert SemanticLayer(engine="auto")._rust_unavailable_reason == "missing native package"


def test_missing_runtime_reports_install_advice_and_default_executes_with_python(monkeypatch):
    monkeypatch.setattr(runtime, "native_platform", lambda: True)
    monkeypatch.setitem(sys.modules, "sqlctx_rs", None)
    with pytest.raises(RustBackendUnavailableError, match="sqlctx-rs"):
        SemanticLayer(engine="rust")
    with _count_layer() as layer:
        assert layer.sql("select count from orders").fetchall() == [(2,)]
        assert layer.last_engine_selection["engine"] == "python"
        assert "sqlctx-rs" in layer.last_engine_selection["reason"]


def test_explicit_fallback_can_author_aggregates_without_native_extension(monkeypatch):
    monkeypatch.setitem(sys.modules, "sqlctx_rs", None)
    with SemanticLayer(engine="rust", fallback=True) as layer:
        Model(
            name="orders",
            sql="SELECT 10 AS amount UNION ALL SELECT 20",
            metrics=[Metric(name="total", sql="SUM(amount)")],
        )
        assert layer.query(metrics=["orders.total"]).fetchall() == [(30,)]
        assert layer.last_engine_selection["engine"] == "python"
        assert "sqlctx-rs" in layer.last_engine_selection["reason"]


def test_pyodide_defaults_to_python_without_native_import(monkeypatch):
    monkeypatch.setattr(sys, "platform", "emscripten")
    assert RuntimeConfig().engine == "python"
    assert SemanticLayer().engine == "python"


@pytest.mark.parametrize("engine", ["python", "rust", "auto"])
@pytest.mark.parametrize("legacy_value", ["0", "1"])
def test_process_override_takes_precedence_over_legacy_flags(monkeypatch, engine, legacy_value):
    monkeypatch.setenv("SQLCTX_ENGINE", engine)
    for flag in ("SQL_GENERATOR", "QUERY_VALIDATION", "REWRITER", "SQL_GENERATOR_VERIFY", "NO_FALLBACK"):
        monkeypatch.setenv(f"SQLCTX_RS_{flag}", legacy_value)
    native = Runtime()
    monkeypatch.setattr(semantic_layer_module, "get_rust_module", lambda: native)
    monkeypatch.setattr(rust_bridge, "get_rust_module", lambda: native)
    expected_engine = "python" if engine == "python" else "rust"
    expected_rows = [(2,)] if engine == "python" else [(42,)]
    with _count_layer() as layer:
        assert layer.engine == engine
        assert layer.adapter.execute(layer.compile(metrics=["orders.count"])).fetchall() == expected_rows
        assert layer.last_engine_selection == {"engine": expected_engine, "reason": None}
        assert layer.sql("select count from orders").fetchall() == expected_rows
        assert layer.last_engine_selection == {"engine": expected_engine, "reason": None}
        assert layer._rust_no_fallback is (engine == "rust")


@pytest.mark.parametrize("process_engine,explicit_engine", [("python", "rust"), ("rust", "python")])
def test_explicit_selection_overrides_process_engine(monkeypatch, process_engine, explicit_engine):
    monkeypatch.setenv("SQLCTX_ENGINE", process_engine)
    monkeypatch.setattr(semantic_layer_module, "get_rust_module", Runtime)
    with _count_layer(engine=explicit_engine) as layer:
        assert layer.engine == explicit_engine


def test_invalid_process_override_is_not_hidden_by_legacy_flags(monkeypatch):
    monkeypatch.setenv("SQLCTX_ENGINE", "sideways")
    monkeypatch.setenv("SQLCTX_RS_SQL_GENERATOR", "0")
    with pytest.raises(ValueError, match="SQLCTX_ENGINE must be one of"):
        SemanticLayer()


def test_cli_default_and_fallback_override(monkeypatch):
    import sqlctx.cli as cli

    monkeypatch.setattr(cli, "_loaded_config", None)
    monkeypatch.setattr(runtime, "native_platform", lambda: True)
    assert cli._resolve_engine_options(None, None) == ("auto", True)
    with pytest.raises(typer.BadParameter, match="only meaningful with the rust or auto engine"):
        cli._resolve_engine_options("python", True)
    assert cli._resolve_engine_options("rust", True) == ("rust", True)
    assert cli._resolve_engine_options("auto", None) == ("auto", True)
    monkeypatch.setattr(runtime, "native_platform", lambda: False)
    assert cli._resolve_engine_options(None, None) == ("python", False)


def test_explicit_python_rewrite_without_native_import(monkeypatch):
    def unexpected_native_import():
        raise AssertionError("The Python default must not initialize Rust")

    monkeypatch.setattr(semantic_layer_module, "get_rust_module", unexpected_native_import)
    monkeypatch.setattr(rust_bridge, "get_rust_module", unexpected_native_import)
    with _count_layer(engine="python") as layer:
        assert layer.sql("select count from orders").fetchall() == [(2,)]
        assert layer.last_engine_selection == {"engine": "python", "reason": None}


def test_unforced_default_uses_installed_runtime_for_public_queries(monkeypatch):
    pytest.importorskip("sqlctx_rs")
    monkeypatch.setattr(runtime, "native_platform", lambda: True)
    assert runtime.native_authoring()
    with _count_layer() as layer:
        assert layer.engine == "auto"
        assert layer.query(metrics=["orders.count"]).fetchall() == [(2,)]
        assert layer.last_engine_selection == {"engine": "rust", "reason": None}
        assert layer.sql("select count from orders").fetchall() == [(2,)]
        assert layer.last_engine_selection == {"engine": "rust", "reason": None}


def test_concurrent_rewrite_cannot_change_strict_compile_dispatch(monkeypatch):
    pytest.importorskip("sqlctx_rs")
    with _count_layer(engine="rust") as layer, ThreadPoolExecutor(max_workers=1) as pool:
        expected = layer.compile(metrics=["orders.count"])
        validate = rust_bridge.validate_semantic_input

        def interleaved_validation(*args, **kwargs):
            errors = validate(*args, **kwargs)
            # A passthrough has a non-empty reason. It must not be mistaken
            # for a validation fallback in the structured request.
            plan = pool.submit(layer.explain_sql, "SELECT 1").result(timeout=10)
            assert plan.chosen_plan == "passthrough_plain_sql"
            return errors

        monkeypatch.setattr(rust_bridge, "validate_semantic_input", interleaved_validation)
        assert layer.compile(metrics=["orders.count"]) == expected
        assert layer.last_engine_selection == {"engine": "rust", "reason": None}
        other = copy_context()
        other.run(layer.explain_sql, "SELECT 1")
        assert other.run(lambda: layer.last_engine_selection)["engine"] == "passthrough"
        assert layer.last_engine_selection == {"engine": "rust", "reason": None}


@pytest.mark.parametrize("stage", ["validate_semantic_input", "compile_semantic_input"])
def test_default_fallback_preserves_query_controls(monkeypatch, stage):
    pytest.importorskip("sqlctx_rs")
    monkeypatch.setattr(runtime, "native_platform", lambda: True)

    def unsupported(*args, **kwargs):
        raise UnsupportedSemanticFeaturesError(["unavailable.query.shape"])

    monkeypatch.setattr(rust_bridge, stage, unsupported)
    with SemanticLayer(enforce_visibility=True, use_preaggregations=True) as layer:
        Model(
            name="sales",
            table="sales",
            primary_key="id",
            dimensions=[
                Dimension(name="tenant", type="numeric"),
                Dimension(name="internal", type="numeric", public=False),
            ],
            metrics=[Metric(name="total", agg="sum", sql="amount")],
            security=SecurityPolicy(row_filters=["tenant = {{ user.tenant }}"]),
            pre_aggregations=[PreAggregation(name="all", measures=["total"])],
        )
        layer.conn.execute("create table sales as select * from (values (1,1,5),(2,2,7)) t(id,tenant,amount)")
        layer.conn.execute("create table sales_preagg_all as select 12 as total_raw")
        options = {"metrics": ["sales.total"], "user_attributes": {"tenant": 1}}
        assert layer.query(**options).fetchone() == (5,)
        assert layer.last_engine_selection["engine"] == "python"
        assert "unavailable.query.shape" in layer.last_engine_selection["reason"]
        with pytest.raises(SecurityError, match="not public"):
            layer.compile(**options, dimensions=["sales.internal"])
        layer.graph.models["sales"].required_filters.append("tenant")
        with pytest.raises(ValueError, match="must filter"):
            layer.compile(**options)
        assert layer.query(**options, filters=["sales.tenant = 2"]).fetchone() == (None,)


@pytest.mark.parametrize("engine,fallback", [("auto", None), ("rust", True), ("auto", False), ("rust", None)])
def test_consumption_validation_obeys_fallback_for_unrelated_dax(engine, fallback):
    pytest.importorskip("sqlctx_rs")
    with SemanticLayer(engine=engine, fallback=fallback) as layer:
        Model(
            name="orders",
            table="orders",
            metrics=[
                Metric(name="total", agg="sum", sql="amount"),
                Metric(name="other", type="derived", dax="SUM(x)", expression_language="dax"),
            ],
        )
        explore = Explore(name="shop", model="orders", default_metrics=["total"])
        saved = SavedQuery(name="summary", explore="shop", metrics=["total"])
        if fallback is False or (engine == "rust" and fallback is None):
            with pytest.raises(UnsupportedSemanticFeaturesError, match="metric.dax"):
                layer.add_explore(explore)
            layer.graph.add_explore(explore)
            with pytest.raises(UnsupportedSemanticFeaturesError, match="metric.dax"):
                layer.add_saved_query(saved)
            return

        layer.add_explore(explore)
        layer.add_saved_query(saved)
        layer.conn.execute("create table orders as select 42 as amount")
        for selection in ({"explore": "shop"}, {"saved_query": "summary"}):
            assert layer.query(**selection).fetchall() == [(42,)]
            assert layer.last_engine_selection["engine"] == "python"
            assert "metric.dax" in layer.last_engine_selection["reason"]
        with pytest.raises(ValueError, match="missing"):
            layer.add_saved_query(SavedQuery(name="invalid", explore="shop", metrics=["missing"]))


@pytest.mark.parametrize("command", [["query", "--dry-run"], ["rewrite"]])
def test_cli_default_compiles_supported_tmdl_metric(monkeypatch, command):
    import sqlctx.cli as cli

    monkeypatch.setattr(cli, "_loaded_config", None)
    monkeypatch.setattr(cli, "_project_context", None)
    models = Path(__file__).parents[1] / "fixtures" / "tmdl"
    result = CliRunner().invoke(cli.app, [*command, 'SELECT Sales."Total Sales" FROM Sales', "--models", str(models)])
    assert result.exit_code == 0, result.output
    assert "SUM(" in result.stdout
