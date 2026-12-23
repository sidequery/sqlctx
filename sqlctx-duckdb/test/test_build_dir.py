"""The build folder has one meaning, wherever make is running."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]


@pytest.fixture
def project(tmp_path):
    """The build files alone, with a target that reports where it runs."""
    project = tmp_path / "checkout" / "sqlctx-duckdb"
    (project / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "Makefile", project)
    shutil.copy(ROOT / "scripts/build_dir.sh", project / "scripts")
    rules = project / "extension-ci-tools/makefiles/duckdb_extension.Makefile"
    rules.parent.mkdir(parents=True)
    rules.write_text(".PHONY: where\nwhere:\n\t@echo ran in $(CURDIR)\n")
    return project


def run(project, *arguments, **environment):
    settings = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": os.environ["HOME"], **environment}
    command = ["make", "-C", str(project), "where", *arguments]
    result = subprocess.run(command, env=settings, capture_output=True, text=True, timeout=30)
    return [line for line in result.stdout.splitlines() if line.startswith("ran in")], result


@pytest.mark.parametrize("folder", ["out", "./out", "absolute"])
@pytest.mark.parametrize("from_command_line", [False, True])
def test_chosen_folder_is_entered_once(project, folder, from_command_line):
    chosen = str(project / "out") if folder == "absolute" else folder
    if from_command_line:
        ran, result = run(project, f"SQLCTX_DUCKDB_BUILD_DIR={chosen}")
    else:
        ran, result = run(project, SQLCTX_DUCKDB_BUILD_DIR=chosen)
    assert ran == [f"ran in {(project / 'out').resolve()}"], result.stderr
    assert not (project / "out/out").exists()


def test_builds_in_the_checkout_without_mbx(project):
    ran, result = run(project)
    assert ran == [f"ran in {project.resolve()}"], result.stderr


def test_missing_drive_stops_the_build(project):
    ran, result = run(project, SQLCTX_DUCKDB_BUILD_DIR="/Volumes/NotMounted/build")
    assert not ran and result.returncode
    assert "not mounted" in result.stderr
