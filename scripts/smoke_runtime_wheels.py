"""Check the default install using an exact local pair of sqlctx and sqlctx-rs wheels."""

import json
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

MODELS = """models:
  - name: sales
    sql: select 1 as id, 17 as amount union all select 2 as id, 25 as amount
    primary_key: id
    metrics:
      - name: revenue
        sql: amount
        agg: sum
"""


def cli(*args: str, diagnostic: str | None = None) -> str:
    executable = Path(sys.executable).with_name("sqlctx.exe" if os.name == "nt" else "sqlctx")
    result = subprocess.run([executable, "--verbose", *args], capture_output=True, text=True)
    if result.returncode or (diagnostic and diagnostic not in result.stderr):
        raise AssertionError(f"{result.args} exited {result.returncode}\n{result.stdout}\n{result.stderr}")
    return result.stdout


def smoke_installed() -> None:
    import duckdb
    import sqlctx_rs

    import sqlctx

    for package in (sqlctx, sqlctx_rs):
        assert Path(package.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()), package.__file__
    assert version("sqlctx-rs") == version("sqlctx") == sqlctx.__version__
    Path("models").mkdir()
    Path("models/sales.yml").write_text(MODELS)
    report = json.loads(cli("validate", "models", "--json"))
    assert report["valid"] and report["engine"] == "auto" and report["rust_models"] == ["sales"], report

    query = ("query", "--models", "models", "--metric", "sales.revenue")
    dry_run = cli(*query, "--dry-run", diagnostic="Engine: rust")
    rewrite = cli("rewrite", "select sales.revenue from sales", "--models", "models", diagnostic="Engine: rust")
    with duckdb.connect() as connection:
        for sql in (dry_run, rewrite):
            assert connection.execute(sql).fetchall() == [(42,)], sql
    assert cli(*query, diagnostic="Engine: rust").splitlines() == ["revenue", "42"]
    assert cli(*query, "--engine", "python", diagnostic="Engine: python").splitlines() == ["revenue", "42"]

    with sqlctx.SemanticLayer() as layer:
        sqlctx.load_from_directory(layer, "models")
        assert layer.query(metrics=["sales.revenue"]).fetchall() == [(42,)]
        assert layer.last_engine_selection == {"engine": "rust", "reason": None}, layer.last_engine_selection


def smoke_missing_runtime() -> None:
    from sqlctx import SemanticLayer, load_from_directory
    from sqlctx.semantic_handoff import RustBackendUnavailableError

    result = cli("query", "--models", "models", "--metric", "sales.revenue", diagnostic="Using Python engine:")
    assert result.splitlines() == ["revenue", "42"], result

    with SemanticLayer() as layer:
        load_from_directory(layer, "models")
        assert layer.query(metrics=["sales.revenue"]).fetchall() == [(42,)]
        selected = layer.last_engine_selection
        assert selected and selected["engine"] == "python" and selected["reason"], selected

    try:
        SemanticLayer(engine="rust")
    except RustBackendUnavailableError:
        return
    raise AssertionError("Strict Rust accepted a missing extension")


def install_and_smoke(base: Path, runtime: Path) -> None:
    script = Path(__file__).resolve()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("SQLCTX_") and key not in {"PYTHONPATH", "VIRTUAL_ENV"}
    }
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        venv = root / "venv"
        python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

        def run(*command: str | Path) -> None:
            subprocess.run(command, cwd=root, env=env, check=True)

        run("uv", "venv", "--python", sys.executable, venv)
        # A constraint supplies the local file only if the base wheel actually
        # requires it. Installing both explicitly would mask a missing dependency.
        constraint = root / "constraints.txt"
        constraint.write_text(f"sqlctx-rs @ {runtime.as_uri()}\n")
        run("uv", "pip", "install", "--python", python, "--constraints", constraint, base)
        run("uv", "pip", "check", "--python", python)
        run(python, "-I", script, "--installed")
        run("uv", "pip", "uninstall", "--python", python, "sqlctx-rs")
        run(python, "-I", script, "--missing")


if __name__ == "__main__":
    if sys.argv[1:] == ["--installed"]:
        smoke_installed()
    elif sys.argv[1:] == ["--missing"]:
        smoke_missing_runtime()
    else:
        base, runtime = sys.argv[1:]
        install_and_smoke(Path(base).resolve(strict=True), Path(runtime).resolve(strict=True))
