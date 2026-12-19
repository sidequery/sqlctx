"""CLI engine selection is explicit and does not leak into later invocations."""

import json
import os

import pytest
from typer.testing import CliRunner

import sqlctx.cli as cli_module
from sqlctx.cli import app
from sqlctx.config import RuntimeConfig
from sqlctx.semantic_handoff import RustBackendUnavailableError
from tests.optional_dep_stubs import NativeTransportStub


@pytest.fixture
def models(tmp_path, monkeypatch):
    monkeypatch.setattr("sqlctx.core.semantic_layer.get_rust_module", lambda: NativeTransportStub("orders", "revenue"))
    monkeypatch.setattr(cli_module, "_loaded_config", None)
    monkeypatch.setattr(cli_module, "_project_context", None)
    path = tmp_path / "orders.yml"
    path.write_text(
        "models:\n- name: orders\n  table: orders\n  metrics:\n  - name: revenue\n    agg: sum\n    sql: amount\n"
    )
    return path


@pytest.mark.parametrize("engine", ["auto", "rust", "python"])
def test_runtime_config_fallback_tracks_engine(monkeypatch, engine):
    monkeypatch.setenv("SQLCTX_ENGINE", engine)
    assert RuntimeConfig().fallback is (engine == "auto")
    assert RuntimeConfig(engine=engine).fallback is (engine == "auto")
    assert RuntimeConfig(engine=engine, fallback=False).fallback is False


@pytest.mark.parametrize("command", [["rewrite"], ["query", "--dry-run"], ["explain"]])
def test_cli_native_default_and_python_override(models, monkeypatch, command):
    monkeypatch.delenv("SQLCTX_ENGINE", raising=False)
    monkeypatch.setattr("sqlctx.runtime.native_platform", lambda: True)
    monkeypatch.setattr("sqlctx.sql.native_rewrite.rewrite_semantic_input", lambda *a, **kw: "SELECT 42 AS native")
    arguments = ["--verbose", *command, "SELECT revenue FROM orders", "--models", str(models)]
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 0, result.output
    assert "42 AS native" in result.stdout
    assert "Engine: rust" in result.stderr
    assert "Engine:" not in result.stdout

    monkeypatch.setenv("SQLCTX_ENGINE", "python")
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 0, result.output
    assert "SUM(" in result.stdout
    assert "Engine: python" in result.stderr


@pytest.mark.parametrize(
    "settings,flags,success",
    [
        ({}, [], True),
        ({"fallback": False}, [], False),
        ({"fallback": False}, ["--engine", "auto"], False),
        ({"fallback": False}, ["--fallback"], True),
        ({}, ["--no-fallback"], False),
        ({"fallback": True}, ["--engine", "rust"], False),
    ],
)
def test_config_auto_and_cli_fallback_precedence(models, monkeypatch, settings, flags, success):
    monkeypatch.setenv("SQLCTX_ENGINE", "python")
    config = models.parent / "sqlctx.json"
    config.write_text(json.dumps({"runtime": {"engine": "auto", **settings}}))

    def unavailable(*args, **kwargs):
        raise RustBackendUnavailableError("missing validation entrypoint")

    monkeypatch.setattr("sqlctx.rust_bridge.validate_semantic_input", unavailable)
    result = CliRunner().invoke(app, ["--config", str(config), "validate", "--json", *flags])
    assert (result.exit_code == 0) is success, result.output
    report = json.loads(result.stdout)
    assert report["valid"] is success
    assert "missing validation entrypoint" in str(report)
    assert ("Using Python validation" in result.stderr) is success


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("command", [["validate", "--json"], ["query", "--dry-run", "SELECT revenue FROM orders"]])
def test_native_parser_fallback_is_scoped_to_one_file(models, monkeypatch, strict, command):
    models.unlink()
    (models.parent / "orders.sqlctx.sql").write_text(
        "MODEL (name orders, table orders);\nMETRIC (name revenue, agg sum, sql amount);\n"
    )
    # Replaying the directory would execute the sibling Python model twice.
    marker = models.parent / "loaded"
    (models.parent / "extra.sqlctx.py").write_text(
        f"from sqlctx import Model\nfrom pathlib import Path\nPath({str(marker)!r}).touch(exist_ok=False)\n"
        'Model(name="extra", table="extra", primary_key="id")\n'
    )

    # A previous extension may support transport inspection but lack the file parser.
    monkeypatch.setattr("sqlctx.rust_bridge.get_rust_module", lambda: NativeTransportStub("orders", "revenue"))
    monkeypatch.setattr("sqlctx.rust_bridge.validate_semantic_input", lambda *a, **kw: [])
    monkeypatch.setattr("sqlctx.sql.native_rewrite.rewrite_semantic_input", lambda *a, **kw: "SELECT 42 AS native")
    arguments = [*command, "--engine", "auto"]
    validate = command[0] == "validate"
    if validate:
        arguments.extend(["--quiet", str(models.parent)])
    else:
        arguments.extend(["--models", str(models.parent)])
    if strict:
        arguments.append("--no-fallback")
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == int(strict), result.output
    assert marker.exists()
    assert "parse_sql_file_payload" in result.output
    if validate:
        report = json.loads(result.stdout)
        assert report["valid"] is (not strict)
        assert result.stderr == ""
        if not strict:
            assert report["rust_models"] == ["extra", "orders"]
            assert "Using Python parser" in str(report["warnings"])
    elif not strict:
        assert "Using Python parser" in result.stderr
        assert "42 AS native" in result.stdout


def test_info_honors_project_engine_without_an_engine_flag(models, monkeypatch):
    def fail():
        raise AssertionError("Python project must not initialize Rust")

    monkeypatch.setenv("SQLCTX_ENGINE", "rust")
    monkeypatch.setattr("sqlctx.core.semantic_layer.get_rust_module", fail)
    config = models.parent / "sqlctx.yaml"
    config.write_text("runtime:\n  engine: python\n")
    result = CliRunner().invoke(app, ["--config", str(config), "info", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["models"][0]["name"] == "orders"


@pytest.mark.parametrize("command", [["rewrite"], ["query", "--dry-run"]])
def test_explicit_cli_engine_is_forwarded_without_environment_mutation(models, monkeypatch, command):
    monkeypatch.setenv("SQLCTX_RS_REWRITER", "0")
    before = dict(os.environ)
    calls = []

    def rewrite(graph, sql, **kwargs):
        calls.append(sql)
        return "SELECT 42 AS rust_result"

    monkeypatch.setattr("sqlctx.sql.native_rewrite.rewrite_semantic_input", rewrite)
    runner = CliRunner()
    arguments = [*command, "SELECT revenue FROM orders", "--models", str(models)]
    result = runner.invoke(app, [*arguments, "--engine", "rust"])
    assert result.exit_code == 0, result.output
    assert "42 AS rust_result" in result.stdout
    assert calls == ["SELECT revenue FROM orders"]
    assert dict(os.environ) == before
    result = runner.invoke(app, [*arguments, "--engine", "python"])
    assert result.exit_code == 0, result.output
    assert "SUM(" in result.stdout
    assert len(calls) == 1
    assert dict(os.environ) == before


@pytest.mark.parametrize("engine,success", [("rust", False), ("auto", True)])
def test_cli_typed_unavailable_respects_engine_fallback(models, monkeypatch, engine, success):
    def unavailable(*args, **kwargs):
        raise RustBackendUnavailableError("semantic entrypoint missing")

    monkeypatch.setattr("sqlctx.sql.query_rewriter.rewrite_semantic_input", unavailable)
    monkeypatch.setattr("sqlctx.sql.native_rewrite.rewrite_semantic_input", unavailable)
    result = CliRunner().invoke(
        app, ["rewrite", "SELECT revenue FROM orders", "--models", str(models), "--engine", engine]
    )
    assert (result.exit_code == 0) is success, result.output
    assert ("SUM(" in result.stdout) is success
    if success:
        assert "Using Python engine" in result.stderr
        assert "semantic entrypoint missing" in result.stderr
        assert "Using Python" not in result.stdout


def test_cli_auto_propagates_unexpected_compiler_failure(models, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("compiler defect")

    monkeypatch.setattr("sqlctx.sql.query_rewriter.rewrite_semantic_input", broken)
    monkeypatch.setattr("sqlctx.sql.native_rewrite.rewrite_semantic_input", broken)
    result = CliRunner().invoke(
        app, ["rewrite", "SELECT revenue FROM orders", "--models", str(models), "--engine", "auto"]
    )
    assert result.exit_code != 0
    assert "compiler defect" in result.output


@pytest.mark.parametrize("source", ["native", "cube"])
def test_validate_uses_source_adapter_and_versioned_input(models, monkeypatch, source):
    if source == "cube":
        models.write_text(
            "cubes:\n- name: orders\n  sql_table: orders\n  measures:\n  - name: revenue\n    type: sum\n    sql: amount\n"
        )
    calls = []

    class RustModule:
        def validate_with_semantic_input(self, payload, query):
            calls.append((json.loads(payload), json.loads(query)))
            return []

    monkeypatch.setattr("sqlctx.rust_bridge.get_rust_module", RustModule)
    result = CliRunner().invoke(app, ["validate", str(models.parent), "--engine", "rust", "--json"])
    assert result.exit_code == 0, result.output
    payload, query = calls[0]
    assert len(calls) == 1
    assert payload["version"] == 1
    assert payload["models"][0]["name"] == "orders"
    assert payload["models"][0]["metrics"][0]["sql"] == "amount"
    assert query == {"metrics": [], "dimensions": []}
    assert json.loads(result.stdout)["rust_models"] == ["orders"]


@pytest.mark.parametrize("engine,success", [("rust", False), ("auto", True)])
def test_validate_carries_unsupported_policy_to_runtime(models, monkeypatch, engine, success):
    from sqlctx.semantic_handoff import UnsupportedSemanticFeaturesError

    models.write_text(
        models.read_text().replace("  table: orders", "  table: orders\n  invariant_filters: [amount > 0]")
    )
    calls = []

    class RustModule:
        def validate_with_semantic_input(self, payload, query):
            semantic_input = json.loads(payload)
            calls.append(semantic_input)
            assert semantic_input["models"][0]["invariant_filters"] == ["amount > 0"]
            assert "model.invariant_filters" in semantic_input["required_capabilities"]
            raise UnsupportedSemanticFeaturesError(["model.invariant_filters"])

    monkeypatch.setattr("sqlctx.rust_bridge.get_rust_module", RustModule)
    result = CliRunner().invoke(app, ["validate", str(models.parent), "--engine", engine, "--json"])
    assert (result.exit_code == 0) is success, result.output
    assert len(calls) == 1
    report = json.loads(result.stdout)
    assert report["rust_models"] is None
    assert "model.invariant_filters" in str(report)
    if success:
        assert "Using Python validation" in result.stderr


def test_validate_auto_does_not_hide_compiler_defect(models, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("compiler defect")

    monkeypatch.setattr("sqlctx.rust_bridge.validate_semantic_input", fail)
    result = CliRunner().invoke(app, ["validate", str(models.parent), "--engine", "auto", "--json"])
    assert result.exit_code == 1
    assert "compiler defect" in result.stdout
    assert "Using Python validation" not in result.stderr


def test_python_validation_ignores_rust_environment(models, monkeypatch):
    monkeypatch.setenv("SQLCTX_ENGINE", "rust")
    monkeypatch.setenv("SQLCTX_RS_SQL_GENERATOR", "1")
    monkeypatch.setenv("SQLCTX_RS_NO_FALLBACK", "1")
    (models.parent / "extra.sqlctx.py").write_text(
        'from sqlctx import Model\nModel(name="extra", table="extra", primary_key="id")\n'
    )

    def fail():
        raise AssertionError("Python authoring validation must not initialize Rust")

    monkeypatch.setattr("sqlctx.core.semantic_layer.get_rust_module", fail)
    result = CliRunner().invoke(app, ["validate", str(models.parent), "--engine", "python", "--json"])
    assert result.exit_code == 0, result.output
    assert "Loaded 2 models" in json.loads(result.stdout)["info"]


def test_validate_runtime_uses_selected_ossie_scope(models, monkeypatch):
    models.unlink()
    (models.parent / "multiple.ossie.yaml").write_text(
        """version: 0.2.0.dev0
semantic_model:
  - name: finance
    datasets:
      - {name: orders, source: finance.orders}
  - name: marketing
    datasets:
      - {name: orders, source: marketing.orders}
"""
    )
    tables = []

    def validate(graph, *args, **kwargs):
        tables.append(graph.models["orders"].table)
        return []

    monkeypatch.setattr("sqlctx.rust_bridge.validate_semantic_input", validate)
    result = CliRunner().invoke(
        app, ["validate", str(models.parent), "--engine", "rust", "--ossie-scope", "marketing", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert tables == ["marketing.orders"]
