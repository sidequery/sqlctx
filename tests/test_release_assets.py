"""Exercise native release qualification against an offline repository and asset list."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("family", "workflow", "prefix", "manifest"),
    [
        ("runtime", "rust-runtime-release", "rust-runtime-v", "Cargo.toml"),
        ("wheels", "sqlctx-rs-wheels", "sqlctx-rs-v", "pyproject.toml"),
    ],
)
def test_release_tag_ownership_and_preflight(tmp_path, family, workflow, prefix, manifest):
    import tomllib

    metadata = tomllib.loads((ROOT / "sqlctx-rs" / manifest).read_text())
    tag = prefix + metadata["package" if family == "runtime" else "project"]["version"]
    triggers = yaml.safe_load((ROOT / ".github/workflows" / f"{workflow}.yml").read_text())[True]
    assert triggers["push"]["tags"] == [prefix + "*"]
    env = dict(
        os.environ,
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ALLOW_PROTOCOL="file",
        GITHUB_OUTPUT=str(tmp_path / "output"),
        GITHUB_REF="refs/heads/main",
        CREATE_GITHUB_RELEASE="true",
    )

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, env=env, text=True).strip()

    def verify(success):
        result = subprocess.run(
            ["bash", "scripts/verify_release_tag.sh", family], cwd=tmp_path, env=env, capture_output=True, text=True
        )
        assert (result.returncode == 0) is success, result.stderr

    (tmp_path / "scripts").mkdir()
    (tmp_path / "sqlctx-rs").mkdir()
    shutil.copy(ROOT / "scripts/verify_release_tag.sh", tmp_path / "scripts")
    shutil.copy(ROOT / "sqlctx-rs" / manifest, tmp_path / "sqlctx-rs")
    git("init", "-b", "main")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    git("remote", "add", "origin", str(tmp_path))
    git("add", ".")
    git("commit", "-m", "initial")
    env["GITHUB_SHA"] = git("rev-parse", "HEAD")
    verify(False)  # requested GitHub release has no tag
    git("tag", "-a", tag, "-m", "release")
    verify(True)
    assert Path(env["GITHUB_OUTPUT"]).read_text() == f"tag={tag}\n"
    env["GITHUB_REF"] = f"refs/tags/{tag}"
    verify(True)
    env["GITHUB_REF"] = "refs/tags/wrong-v1.2.3"
    verify(False)
    git("commit", "--allow-empty", "-m", "advance main")
    env["GITHUB_REF"] = "refs/heads/main"
    env["GITHUB_SHA"] = git("rev-parse", "HEAD")
    verify(False)  # existing tag belongs to another commit
    env["CREATE_GITHUB_RELEASE"] = "false"
    verify(True)  # registry-only dispatch from the verified main commit


def test_asset_retry_outside_checkout(tmp_path):
    if not shutil.which("jq") or not shutil.which("shasum"):
        pytest.skip("release runner requires jq and shasum")
    gh = tmp_path / "gh"
    gh.write_text("""#!/bin/sh
set -eu
case "$1 $2" in
    "api repos/test/local/releases/tags/rust-runtime-v0.1.0") cat assets ;;
    "release upload") shift 3; printf '%s\\n' "$@" >> uploads ;;
    *) exit 1 ;;
esac
""")
    gh.chmod(0o755)
    env = dict(os.environ, GH_REPO="test/local", PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    existing = tmp_path / "existing.zip"
    existing.write_bytes(b"original")
    (tmp_path / "new.zip").write_bytes(b"new")
    (tmp_path / "assets").write_text(
        json.dumps([{"name": existing.name, "digest": "sha256:" + hashlib.sha256(existing.read_bytes()).hexdigest()}])
    )
    command = ["bash", str(ROOT / "scripts/upload_release_assets.sh"), "rust-runtime-v0.1.0", "new.zip", existing.name]
    subprocess.run(command, cwd=tmp_path, env=env, check=True)
    assert (tmp_path / "uploads").read_text().splitlines() == ["new.zip"]
    existing.write_bytes(b"different")
    assert subprocess.run(command, cwd=tmp_path, env=env).returncode != 0
    assert (tmp_path / "uploads").read_text().splitlines() == ["new.zip"]
