"""The upstream gate must never turn an omitted test into a pass."""

import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/yardstick_upstream.py"
SPEC = importlib.util.spec_from_file_location("yardstick_gate", SCRIPT)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)


def events(path, **terminal):
    begin = {"event": "begin", "version": 2, "name": str(path)}
    end = {"event": "end", "name": str(path), "status": "ok", "passes": 3, "fails": 0, "skip-mode": 0}
    end.update(terminal)
    return "\n".join("[TEST_EVENT] " + json.dumps(event) for event in (begin, end))


@pytest.mark.parametrize(
    "terminal",
    [
        {"status": "skip-requirement", "passes": 0, "data": "missing extension"},
        {"passes": 2, "skip-mode": 1},
        {"passes": 2},
        {"partial-skip-reasons": ["test excluded"]},
        {"passes": 2, "fails": 1, "status": "error"},
    ],
)
def test_native_skips_and_partial_execution_are_failures(tmp_path, terminal):
    fixture = tmp_path / "case.test"
    assert gate.native_verdict(events(fixture, **terminal), 0, 3, fixture)["status"] == "failed"


def test_native_success_requires_matching_artifact_and_all_records(tmp_path):
    fixture = tmp_path / "case.test"
    assert gate.native_verdict(events(fixture), 0, 3, fixture)["status"] == "passed"
    assert gate.native_verdict("No tests ran", 0, 3, fixture)["status"] == "error"
    assert gate.native_verdict(events(tmp_path / "different.test"), 0, 3, fixture)["status"] == "error"


def test_manifest_rejects_missing_modified_and_extra_tests(tmp_path):
    fixture = tmp_path / "test/sql/case.test"
    fixture.parent.mkdir(parents=True)
    original = b"# unchanged fixture\nstatement ok\nselect 1;\n\nquery I\nselect 2;\n----\n2\n"
    fixture.write_bytes(original)
    specification = {"files": {"test/sql/case.test": {"sha256": gate.sha256(fixture), "records": 2}}}
    assert gate.verify_fixtures(tmp_path, specification) == {}
    fixture.write_bytes(original.replace(b"select 2", b"select 3"))
    assert "checksum" in gate.verify_fixtures(tmp_path, specification)["test/sql/case.test"]
    fixture.unlink()
    assert "missing" in gate.verify_fixtures(tmp_path, specification)["test/sql/case.test"]
    fixture.write_bytes(original)
    (fixture.parent / "extra.test").write_bytes(original)
    assert "unmanifested" in gate.verify_fixtures(tmp_path, specification)["test/sql/extra.test"]
    helper = tmp_path / "test/extension/new_grammar.cpp"
    helper.parent.mkdir()
    helper.touch()
    assert "unmanifested" in gate.verify_fixtures(tmp_path, specification)["test/extension/new_grammar.cpp"]


def test_runner_repository_requires_exactly_the_combined_extension(tmp_path):
    runner = tmp_path / "test/unittest"
    extension = tmp_path / "sqlctx.duckdb_extension"
    extension.write_bytes(b"combined")
    repository = tmp_path / "repository"
    installed = repository / "v2.0.1/platform" / extension.name
    installed.parent.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="SQLCtx extension"):
        gate.verify_extension(runner, repository, extension)

    installed.write_bytes(b"other build")
    with pytest.raises(RuntimeError, match="SQLCtx extension"):
        gate.verify_extension(runner, repository, extension)
    installed.write_bytes(extension.read_bytes())
    gate.verify_extension(runner, repository, extension)
    with pytest.raises(RuntimeError, match="runner build"):
        gate.verify_extension(tmp_path / "other/test/unittest", repository, extension)
    standalone = installed.with_name("yardstick.duckdb_extension")
    standalone.touch()
    with pytest.raises(RuntimeError, match="standalone Yardstick"):
        gate.verify_extension(runner, repository, extension)
    standalone.unlink()
    duplicate = repository / "v2.0.0/platform" / extension.name
    duplicate.parent.mkdir(parents=True)
    duplicate.write_bytes(extension.read_bytes())
    with pytest.raises(RuntimeError, match="SQLCtx extension"):
        gate.verify_extension(runner, repository, extension)


def test_python_gate_imports_verified_siblings_and_enforces_counts(tmp_path, monkeypatch):
    helper = tmp_path / "test/python/fuzz_measures.py"
    helper.parent.mkdir(parents=True)
    helper.write_text("def generate():\n    return 42\n")
    module = helper.with_name("test_fuzz_measures.py")
    module.write_text(
        "import unittest\n"
        "from fuzz_measures import generate\n"
        "class MeasureTests(unittest.TestCase):\n"
        "    def test_generate(self):\n"
        "        self.assertEqual(generate(), 42)\n"
    )
    files = {
        "test/python/fuzz_measures.py": {"sha256": gate.sha256(helper), "helper": True},
        "test/python/test_fuzz_measures.py": {"sha256": gate.sha256(module), "tests": 1},
    }
    manifest = tmp_path / "manifest.json"
    monkeypatch.setattr(gate, "MANIFEST", manifest)
    manifest.write_text(json.dumps({"revision": "fixture", "files": files}))
    repository = tmp_path / "repository"
    repository.mkdir()
    extension = repository / "sqlctx.duckdb_extension"
    extension.touch()
    args = SimpleNamespace(
        upstream=tmp_path,
        runner_repository=repository,
        extension=extension,
        output_dir=tmp_path / "results",
        runner=tmp_path / "test/unittest",
        binary=None,
        ducklake_extension=None,
        grammar_extension=None,
        timeout=10,
    )
    assert gate.run(args) == 0
    [artifact] = json.loads((args.output_dir / "summary.json").read_text())["artifacts"]
    assert artifact["file"] == "test/python/test_fuzz_measures.py"
    assert artifact["tests_run"] == 1
    files["test/python/test_fuzz_measures.py"]["tests"] = 2
    manifest.write_text(json.dumps({"revision": "fixture", "files": files}))
    assert gate.run(args) == 1
    helper.write_text("raise AssertionError('unchecked helper executed')\n")
    assert gate.run(args) == 1
    summary = json.loads((args.output_dir / "summary.json").read_text())
    assert "checksum" in summary["fixture_errors"]["test/python/fuzz_measures.py"]
    assert summary["artifacts"][0]["reason"] == "Python fixture verification failed"


@pytest.mark.parametrize("succeeds", [True, False])
def test_python_gate_requires_real_passes_for_expected_failures(tmp_path, succeeds):
    module = tmp_path / "test_known_issue.py"
    module.write_text(
        "import unittest\n"
        "class Regression(unittest.TestCase):\n"
        "    @unittest.expectedFailure\n"
        "    def test_result(self):\n"
        f"        self.assertTrue({succeeds})\n"
    )
    args = SimpleNamespace(upstream=tmp_path, output_dir=tmp_path, timeout=10)
    result = gate.run_python_file(args, module.name, {"tests": 1}, os.environ.copy(), tmp_path)
    assert result["returncode"] == 1
    assert result["status"] == "failed"
    assert result["failed"] == 1
    assert result["records"][0]["status"] == ("unexpected success" if succeeds else "expected failure")
