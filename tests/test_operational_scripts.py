"""Exercise the DNS and TLA+ runners without a network or Java runtime."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.mark.parametrize(
    "properties, error",
    [
        ("PROPERTY Different", "Expected exactly one temporal property"),
        ("PROPERTIES Done Other", "Expected exactly one temporal property"),
        ("PROPERTIES\n    Done\n    Other", "Expected exactly one temporal property"),
        ("\\* EXPECT: Invariant\nPROPERTY Done", "only on the first line"),
    ],
)
def test_tla_rejects_ambiguous_or_mismatched_properties(tmp_path, properties, error):
    formal = tmp_path / "formal"
    formal.mkdir()
    (formal / "Model.tla").touch()
    # This valid control must pass validation before the invalid one below.
    (formal / "Model.first.cfg").write_text("\\* EXPECT_PROPERTY: Done\nPROPERTY Done\nINVARIANT Safe\n")
    (formal / "Model.negative.cfg").write_text(f"\\* EXPECT_PROPERTY: Done\n{properties}\n")
    (tmp_path / "scripts").mkdir()
    script = shutil.copy(SCRIPTS / "check_tla.sh", tmp_path / "scripts")
    result = subprocess.run(
        ["bash", script],
        env={**os.environ, "TLA2TOOLS_JAR": str(tmp_path / "missing.jar")},
        text=True,
        capture_output=True,
    )
    assert result.returncode != 0
    assert error in result.stderr
    assert "Model.negative.cfg" in result.stderr


@pytest.mark.skipif(not shutil.which("jq"), reason="DNS setup requires jq")
def test_setup_dns_recovers_partial_records_and_reports_conflicts(tmp_path):
    curl = tmp_path / "curl"
    curl.write_text(
        f"#!{sys.executable}\n"
        + """
import json, sys
from pathlib import Path
args = sys.argv[1:]
state = Path("records.json")
records = json.loads(state.read_text())
if "--data" in args:
    record = json.loads(args[args.index("--data") + 1])
    record["name"] = "example.com" if record["name"] == "@" else record["name"] + ".example.com"
    records.append(record)
    state.write_text(json.dumps(records))
    result = record
elif any(arg.endswith("/dns_records") for arg in args):
    name = next(arg.split("=", 1)[1] for arg in args if arg.startswith("name="))
    result = [r for r in records if r["name"] == name]
else:
    result = [{"id": "zone"}]
print(json.dumps({"success": True, "result": result}))
"""
    )
    curl.chmod(0o755)
    state = tmp_path / "records.json"
    original = {"name": "example.com", "type": "A", "content": "185.199.108.153", "proxied": False, "ttl": 1}
    state.write_text(json.dumps([original]))
    env = dict(os.environ, PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}", CLOUDFLARE_API_TOKEN="offline-fixture")
    cmd = ["bash", str(SCRIPTS / "setup-dns.sh"), "example.com", "pages.example.net"]
    for _ in range(2):
        subprocess.run(cmd, cwd=tmp_path, env=env, check=True)
        records = json.loads(state.read_text())
        assert records[0] == original
        assert [r["content"] for r in records] == [f"185.199.{i}.153" for i in range(108, 112)] + ["pages.example.net"]
    before = state.read_bytes()
    result = subprocess.run([*cmd[:-1], "different.example.net"], cwd=tmp_path, env=env, text=True, capture_output=True)
    assert result.returncode != 0
    assert "conflict" in result.stderr
    assert state.read_bytes() == before
