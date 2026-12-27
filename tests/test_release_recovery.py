"""Exercise Python and Docker releases against a local Git remote and offline registry fakes."""

import fnmatch
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/publish.yml"
JOBS = yaml.safe_load(WORKFLOW.read_text())["jobs"]
DOCKER_JOBS = yaml.safe_load(WORKFLOW.with_name("docker.yml").read_text())["jobs"]
TAG = "v1.2.4"


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


@pytest.fixture
def repository(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    git("init", "--bare", "-b", "main", "remote")
    git("init", "-b", "main", "work")
    monkeypatch.chdir("work")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "test")
    git("remote", "add", "origin", str(tmp_path / "remote"))
    for path in (
        "pyproject.toml",
        "sqlctx/__init__.py",
        "sqlctx/man/sqlctx.1",
        "sqlctx-rs/pyproject.toml",
        "crates/dax-pyo3/pyproject.toml",
        "crates/dax-pyo3/Cargo.toml",
        "crates/sqlctx-pyo3/Cargo.toml",
        "Cargo.lock",
        "uv.lock",
    ):
        Path(path).parent.mkdir(exist_ok=True, parents=True)
        Path(path).touch()
    Path("pyproject.toml").write_text('version = "1.2.3"\n')
    git("add", ".")
    git("commit", "-m", "start")
    git("push", "origin", "main")
    git("checkout", "--detach")
    Path("pyproject.toml").write_text('version = "1.2.4"\n')
    return {
        "GITHUB_SHA": git("rev-parse", "HEAD"),
        "GITHUB_RUN_ID": "53",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "GITHUB_ENV": str(tmp_path / "env"),
        "BUMP": "patch",
        "VERSION": "1.2.4",
        "TAG": TAG,
        "GITHUB_REPOSITORY": "test/local",
    }


def run_step(name, env, *, success=True, jobs=JOBS):
    command = next(step["run"] for job in jobs.values() for step in job["steps"] if step.get("name") == name)
    fakes = """
    uv() {
        if [[ "$1 $2 $3" == "run --no-project python" ]]; then
            shift 3
            "$PYTHON" "$@"
            return
        fi
        echo "$*" >> uploads
        [[ "$*" != *"sqlctx_dax"* || -z "$FAIL_DAX" ]] || return 1
    }
    gh() {
        if [[ "$2" == view ]]; then
            [[ -f released ]] || return 1
            cat released
        else
            [[ "$2" == create && ! -f released ]] || return 1
            echo "$3" > released
        fi
    }
    docker() {
        echo "$*" > manifest
    }
    """
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", fakes + command],
        env={"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": "file", **env},
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == success, result.stderr


PUSH = "Commit version bump and create tag"


def test_version_bump_keeps_runtime_targets_and_pins(repository):
    root = WORKFLOW.parents[2]
    for path in (
        "pyproject.toml",
        "sqlctx-rs/pyproject.toml",
        "crates/dax-pyo3/pyproject.toml",
        "crates/sqlctx-pyo3/Cargo.toml",
    ):
        shutil.copy(root / path, path)

    def metadata(directory="."):
        return tomllib.loads((Path(directory) / "pyproject.toml").read_text())["project"]

    def runtime_dependencies():
        project = metadata()
        extras = project["optional-dependencies"]
        assert any(req.name == "sqlctx" and "rust" in req.extras for req in map(Requirement, extras["full"]))
        base = [req for req in map(Requirement, project["dependencies"]) if req.name == "sqlctx-rs"]
        opt_in = [req for req in map(Requirement, extras["rust"]) if req.name == "sqlctx-rs"]
        assert len(base) == len(opt_in) == 1
        return base[0], opt_in[0]

    assert metadata()["version"] == metadata("sqlctx-rs")["version"]
    before, opt_in_before = runtime_dependencies()
    assert str(before.specifier) == f"=={metadata()['version']}"
    assert opt_in_before.specifier == before.specifier
    run_step(
        "Update version in pyproject.toml, DAX package, and __init__.py",
        {**repository, "PYTHON": sys.executable, "NEW_VERSION": "42.0.1"},
    )
    assert metadata()["version"] == metadata("sqlctx-rs")["version"] == "42.0.1"
    assert tomllib.loads(Path("crates/sqlctx-pyo3/Cargo.toml").read_text())["package"]["version"] == "42.0.1"
    assert metadata()["optional-dependencies"]["dax"] == ["sqlctx-dax>=42.0.1"]
    after, opt_in_after = runtime_dependencies()
    assert str(after.specifier) == "==42.0.1"
    assert opt_in_after.specifier == after.specifier
    assert before.marker == after.marker
    assert opt_in_before.marker == opt_in_after.marker
    assert after.marker is not None
    assert opt_in_after.marker is not None
    for platform, machine, implementation, supported in [
        ("linux", "x86_64", "cpython", True),
        ("linux", "aarch64", "cpython", True),
        ("darwin", "x86_64", "cpython", True),
        ("darwin", "arm64", "cpython", True),
        ("win32", "AMD64", "cpython", True),
        ("linux", "x86_64", "pypy", False),
        ("linux", "riscv64", "cpython", False),
        ("freebsd14", "x86_64", "cpython", False),
        ("win32", "ARM64", "cpython", False),
        ("emscripten", "wasm32", "cpython", False),
        ("wasi", "wasm32", "cpython", False),
    ]:
        target = {"sys_platform": platform, "platform_machine": machine, "implementation_name": implementation}
        assert after.marker.evaluate(target) is supported
        assert opt_in_after.marker.evaluate(target) is (platform != "emscripten")


def test_tag_rejection_keeps_remote_main_unchanged(repository):
    git("tag", TAG)
    git("push", "origin", TAG)
    git("tag", "-d", TAG)
    run_step(PUSH, repository, success=False)
    assert git("ls-remote", "origin", "refs/heads/main").split()[0] == repository["GITHUB_SHA"]


def test_lost_push_ack_resumes_same_tag_only_for_original_run(repository):
    run_step(PUSH, repository)
    release = git("rev-parse", "HEAD")
    git("checkout", "--detach", repository["GITHUB_SHA"])
    run_step("Calculate new version", {**repository, "GITHUB_RUN_ID": "54"}, success=False)
    run_step("Calculate new version", repository)
    assert git("rev-parse", "HEAD") == release
    assert "bump_required=false" in Path(repository["GITHUB_OUTPUT"]).read_text()


def test_existing_tag_rejects_modified_release_source(repository):
    run_step(PUSH, repository)
    run_step("Calculate new version", {**repository, "RELEASE_TAG": TAG})
    run_step("Record release commit", repository)
    assert f"commit={git('rev-parse', 'HEAD')}" in Path(repository["GITHUB_OUTPUT"]).read_text()
    Path("uv.lock").write_text("# lock drift during validation\n")
    run_step("Record release commit", repository, success=False)


@pytest.mark.parametrize("scenario", ["fresh", "resume", "retry-release", "older-tag"])
def test_docker_uses_released_commit_after_main_moves(repository, tmp_path, scenario):
    run_step(PUSH, repository)
    release = git("rev-parse", "HEAD")
    if scenario == "resume":
        git("checkout", "--detach", repository["GITHUB_SHA"])
        run_step("Calculate new version", repository)
    elif scenario == "older-tag":
        run_step("Calculate new version", {**repository, "RELEASE_TAG": TAG})
    run_step("Record release commit", repository)
    outputs = dict(line.split("=", 1) for line in Path(repository["GITHUB_OUTPUT"]).read_text().splitlines())

    # Only the final release job may have rerun. Transfer its artifact from
    # the successful attempt even if the wheel jobs ran in an earlier one.
    env = {**repository, "SOURCE_COMMIT": outputs["commit"], "RUNNER_TEMP": str(tmp_path)}
    run_step("Record Docker release source", env)
    upload = next(
        step["with"] for step in JOBS["release"]["steps"] if step.get("name") == "Upload Docker release source"
    )
    download = next(
        step["with"]
        for step in DOCKER_JOBS["source"]["steps"]
        if step.get("name") == "Download published source identity"
    )
    assert download["run-id"] == "${{ github.event.workflow_run.id }}"
    attempt = "2" if scenario in ("resume", "retry-release") else "1"
    expected_name = download["name"].replace("${{ github.event.workflow_run.run_attempt }}", attempt)
    assert upload["name"].replace("${{ github.run_attempt }}", attempt) == expected_name
    if scenario == "retry-release":
        assert upload["name"].replace("${{ github.run_attempt }}", "1") != expected_name
    destination = Path(download["path"].replace("${{ runner.temp }}", str(tmp_path)))
    destination.mkdir()
    shutil.copy(upload["path"].replace("${{ runner.temp }}", str(tmp_path)), destination)

    if scenario == "older-tag":
        Path("pyproject.toml").write_text('version = "1.2.5"\n')
    git("commit", "--allow-empty", "-am", "main advances")
    git("push", "origin", "HEAD:main")
    assert git("rev-parse", "HEAD") != release
    env.update(GITHUB_EVENT_NAME="workflow_run", GITHUB_OUTPUT=str(tmp_path / "docker-outputs"))
    run_step("Resolve commit and version", env, jobs=DOCKER_JOBS)
    source = dict(line.split("=", 1) for line in Path(env["GITHUB_OUTPUT"]).read_text().splitlines())
    assert source["sha"] == release
    assert source["version"] == "1.2.4"

    digests = tmp_path / "digests"
    digests.mkdir()
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(digests)
        env.update(IMAGE="test/sqlctx", VERSION=source["version"], LATEST=source["latest"])
        Path("a" * 64).touch()
        run_step("Push manifest list", env, jobs=DOCKER_JOBS, success=False)
        Path("b" * 64).touch()
        run_step("Push manifest list", env, jobs=DOCKER_JOBS)
        manifest = Path("manifest").read_text().split()
        assert "test/sqlctx:1.2.4" in manifest
        assert ("test/sqlctx:latest" in manifest) is (scenario != "older-tag")


def test_docker_manual_and_invalid_release_sources(repository, tmp_path):
    run_step(PUSH, repository)
    sha = git("rev-parse", "HEAD")
    env = {**repository, "RUNNER_TEMP": str(tmp_path), "GITHUB_EVENT_NAME": "workflow_run"}
    source = tmp_path / "docker-release/docker-source.txt"
    source.parent.mkdir()
    run_step("Resolve commit and version", env, jobs=DOCKER_JOBS, success=False)
    git("tag", "v1.2.5")
    git("push", "origin", "v1.2.5")
    for invalid in [
        sha,
        f"{sha} main",
        f"{sha} {TAG}\n{sha} {TAG}",
        f"{sha} v1.2.5",
        f"{repository['GITHUB_SHA']} {TAG}",
        f"{sha} v9.9.9",
    ]:
        source.write_text(invalid + "\n")
        run_step("Resolve commit and version", env, jobs=DOCKER_JOBS, success=False)
    assert not Path(env["GITHUB_OUTPUT"]).exists()
    manual = {**env, "GITHUB_EVENT_NAME": "workflow_dispatch"}
    for tag in (None, "", "main", "v1.2.5", "v9.9.9"):
        inputs = {"INPUT_TAG": tag} if tag is not None else {}
        run_step("Resolve commit and version", {**manual, **inputs}, jobs=DOCKER_JOBS, success=False)
    assert not Path(env["GITHUB_OUTPUT"]).exists()
    run_step("Resolve commit and version", {**manual, "INPUT_TAG": TAG}, jobs=DOCKER_JOBS)
    assert set(Path(env["GITHUB_OUTPUT"]).read_text().splitlines()) == {f"sha={sha}", "version=1.2.4", "latest=true"}

    Path("pyproject.toml").write_text('version = "1.2.6"\n')
    git("commit", "-am", "advance main")
    manual.update(INPUT_TAG=TAG, GITHUB_OUTPUT=str(tmp_path / "older-release"))
    run_step("Resolve commit and version", manual, jobs=DOCKER_JOBS)
    assert set(Path(manual["GITHUB_OUTPUT"]).read_text().splitlines()) == {
        f"sha={sha}",
        "version=1.2.4",
        "latest=false",
    }


def test_artifact_selection_reuses_successful_targets_across_attempts():
    # A failed matrix job can be retried independently of the successful ones.
    # Exercise the actual upload names against the release download pattern.
    import re

    def expand(template, commit, attempt, **matrix):
        values = {
            "steps.source.outputs.commit": commit,
            "needs.publish.outputs.commit": commit,
            "github.run_attempt": str(attempt),
            **{f"matrix.{key}": value for key, value in matrix.items()},
        }
        return re.sub(r"\$\{\{ (.*?) \}\}", lambda match: values[match[1]], template)

    def artifacts(commit):
        for job in JOBS.values():
            for step in job["steps"]:
                if step.get("uses", "").startswith("actions/upload-artifact@"):
                    targets = job.get("strategy", {}).get("matrix", {}).get("include", [{}])
                    for target in targets:
                        attempt = 2 if target.get("os") == "windows-latest" else 1
                        yield expand(step["with"]["name"], commit, attempt, **target)

    download = next(step for step in JOBS["release"]["steps"] if step.get("name") == "Download distributions")
    pattern = expand(download["with"]["pattern"], "a" * 40, 3)
    assert len(set(fnmatch.filter(artifacts("a" * 40), pattern))) == 13
    assert not fnmatch.filter(artifacts("b" * 40), pattern)


def test_recovery_checks_complete_matrix_and_release_identity(repository):
    run_step(PUSH, repository)
    env = {**repository, "SOURCE_COMMIT": git("rev-parse", "HEAD")}
    Path("dist").mkdir()
    for package in ["sqlctx_rs", "sqlctx_dax", "sqlctx"]:
        Path(f"dist/{package}-1.2.4.tar.gz").write_bytes(b"sdist")
    Path("dist/sqlctx-1.2.4-py3-none-any.whl").write_bytes(b"wheel")
    for package in ["sqlctx_rs", "sqlctx_dax"]:
        for platform in [
            "win_amd64",
            "manylinux2014_x86_64.manylinux_2_17_x86_64",
            "manylinux2014_aarch64.manylinux_2_17_aarch64",
            "macosx_11_0_arm64",
            "macosx_10_12_x86_64",
        ]:
            Path(f"dist/{package}-1.2.4-cp311-abi3-{platform}.whl").write_bytes(b"wheel")
    run_step("Publish to PyPI", env, success=False)
    for arch in ("x86_64", "aarch64"):
        Path(f"dist/sqlctx_rs-1.2.4-cp311-abi3-musllinux_1_2_{arch}.whl").write_bytes(b"wheel")
    missing = Path("dist/sqlctx_dax-1.2.4-cp311-abi3-win_amd64.whl")
    duplicate = missing.rename("dist/sqlctx_dax-1.2.4-cp311-abi3-macosx_12_0_arm64.whl")
    run_step("Publish to PyPI", env, success=False)
    duplicate.unlink()
    run_step("Publish to PyPI", env, success=False)
    missing.write_bytes(b"wheel")
    run_step("Publish to PyPI", {**env, "SOURCE_COMMIT": repository["GITHUB_SHA"]}, success=False)
    assert not Path("uploads").exists()
    run_step("Publish to PyPI", {**env, "FAIL_DAX": "1"}, success=False)
    assert "dist/sqlctx-1.2.4" not in Path("uploads").read_text()
    run_step("Publish to PyPI", env)
    assert "dist/sqlctx-1.2.4" in Path("uploads").read_text().splitlines()[-1]
    run_step("Create GitHub Release", env)
    run_step("Create GitHub Release", env)
    assert Path("released").read_text().strip() == TAG
