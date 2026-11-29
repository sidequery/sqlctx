"""The upstream gate must never turn an omitted test into a pass."""

import importlib.util
import json
from pathlib import Path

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
