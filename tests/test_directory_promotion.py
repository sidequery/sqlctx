"""Process interruptions and competing publication during conversion."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from sqlctx import _file_exchange
from sqlctx.formats import convert_semantic_source, promote_converted_output


@pytest.fixture
def trees(tmp_path):
    staged, destination = tmp_path / "staged", tmp_path / "out"
    for tree, value in ((staged, "new"), (destination, "original")):
        tree.mkdir()
        (tree / "data").write_text(value)
    return staged, destination


def test_interrupt_after_move_restores_previous_tree(trees, monkeypatch):
    staged, output = trees
    monkeypatch.setattr(_file_exchange, "exchange_paths", lambda *_: False)
    replace = Path.replace

    def interrupt(source, target):
        result = replace(source, target)
        if source == output:
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(Path, "replace", interrupt)
    with pytest.raises(KeyboardInterrupt):
        promote_converted_output(staged, output)
    assert (output / "data").read_text() == "original"
    assert not list(output.parent.glob(".sqlctx-promote-*"))


def interrupt_publication(staged, output):
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, sys
from pathlib import Path
from sqlctx import _file_exchange
from sqlctx.formats import promote_converted_output

_file_exchange.exchange_paths = lambda *_: False
replace = Path.replace
def terminate(source, target):
    result = replace(source, target)
    if source == Path(sys.argv[2]):
        os._exit(73)
    return result
Path.replace = terminate
promote_converted_output(Path(sys.argv[1]), Path(sys.argv[2]))
""",
            str(staged),
            str(output),
        ],
        timeout=20,
    )
    assert child.returncode == 73
    assert not output.exists()


def test_process_death_restores_before_rechecking_overwrite(trees):
    staged, output = trees
    interrupt_publication(staged, output)
    with pytest.raises(ValueError, match="--force"):
        promote_converted_output(staged, output, overwrite=False)
    assert (output / "data").read_text() == "original"
    promote_converted_output(staged, output)
    assert (output / "data").read_text() == "new"
    assert not list(output.parent.glob(".sqlctx-promote-*"))


@pytest.mark.parametrize("entrypoint", ["cli", "api"])
@pytest.mark.parametrize("in_place", [False, True])
def test_retry_recovers_suffixed_directory_before_export(trees, entrypoint, in_place):
    staged, directory = trees
    output = directory.rename(directory.with_suffix(".v1"))
    source = (output if in_place else output.parent) / "source.yml"
    source.write_text("models:\n  - name: orders\n    table: orders\n  - name: customers\n    table: customers\n")
    interrupt_publication(staged, output)
    if entrypoint == "cli":
        from typer.testing import CliRunner

        from sqlctx.cli import app

        result = CliRunner().invoke(app, ["convert", str(source), "--output", str(output), "--to", "bsl", "--force"])
        assert result.exit_code == 0, result.output
    else:
        convert_semantic_source(source, output, target_format="bsl")
    assert {path.name for path in output.iterdir()} == {"customers.yml", "orders.yml"}
    assert not list(output.parent.glob(".sqlctx-promote-*"))


@pytest.mark.skipif(os.name != "posix" or sys.platform == "emscripten", reason="POSIX directory handles")
def test_waiter_rejects_directory_replaced_while_locking(trees, monkeypatch):
    import fcntl

    from sqlctx._file_transactions import directory_lock

    staged, output = trees
    flock = fcntl.flock

    def replace_then_lock(fd, operation):
        output.rename(output.with_suffix(".old"))
        staged.rename(output)
        flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", replace_then_lock)
    with pytest.raises(BlockingIOError, match="changed"):
        with directory_lock(output):
            pytest.fail("writer entered the replacement directory with the old lock")


def test_rollback_never_overwrites_a_new_destination(trees, monkeypatch):
    staged, output = trees
    monkeypatch.setattr(_file_exchange, "exchange_paths", lambda *_: False)
    replace = Path.replace

    def race(source, target):
        result = replace(source, target)
        if source == output:
            output.mkdir()
            raise OSError("another process created output")
        return result

    monkeypatch.setattr(Path, "replace", race)
    with pytest.raises(RuntimeError, match="preserved"):
        promote_converted_output(staged, output)
    assert list(output.iterdir()) == []
    (previous,) = output.parent.glob(".sqlctx-promote-*/previous/data")
    assert previous.read_text() == "original"


def test_failed_stat_during_recovery_preserves_backup(trees, monkeypatch):
    staged, output = trees
    monkeypatch.setattr(_file_exchange, "exchange_paths", lambda *_: False)
    replace = Path.replace
    lstat = os.lstat

    def fail_backup_stat(path, *args, **kwargs):
        if isinstance(path, Path) and path.name == "previous":
            raise PermissionError("unreadable backup")
        return lstat(path, *args, **kwargs)

    def interrupt(source, target):
        result = replace(source, target)
        if source == output:
            patch.setattr(os, "lstat", fail_backup_stat)
            raise OSError("publication interrupted")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        with pytest.raises(RuntimeError, match="preserved"):
            promote_converted_output(staged, output)
    (previous,) = output.parent.glob(".sqlctx-promote-*/previous/data")
    assert previous.read_text() == "original"
    with pytest.raises(ValueError, match="--force"):
        promote_converted_output(staged, output, overwrite=False)
    assert (output / "data").read_text() == "original"
