"""One logical version of native YAML across a recommendation publication.

The Rust loader uses the same lock order and journal format. The journal
exists from before the first replacement until the batch commit (unlink).
Readers never run recovery or modify an input directory.
"""

from __future__ import annotations

import errno
import json
import os
import stat
from collections.abc import Iterable
from contextlib import ExitStack
from pathlib import Path

from sqlctx._file_transactions import directory_lock

JOURNAL = ".sqlctx-apply.pending"


def _is_trusted_journal_dir(directory: Path, *, expected_dev: int | None = None) -> bool:
    """Return True when directory is owned by the current user and not world-writable."""
    try:
        st = directory.stat()
    except OSError:
        return False
    if expected_dev is not None and st.st_dev != expected_dev:
        return False
    if hasattr(os, "getuid"):
        if st.st_uid != os.getuid():
            return False
        if bool(st.st_mode & stat.S_IWOTH):
            return False
    return True


def _ancestor_roots(target: Path, project_root: Path | None) -> list[Path]:
    """Return bounded ancestor directories for journal lookup."""
    roots: list[Path] = []
    try:
        start_dev = target.parent.stat().st_dev
    except OSError:
        start_dev = None
    for parent in target.parents:
        if project_root is not None:
            if not (parent == project_root or parent.is_relative_to(project_root)):
                break
        if not _is_trusted_journal_dir(parent, expected_dev=start_dev):
            break
        roots.append(parent)
        if project_root is not None and parent == project_root:
            break
    return roots


def pending_batch(root: Path) -> dict[Path, tuple[bytes, bytes]]:
    """Read only local relative YAML names. Never replay writes from a journal."""
    if not _is_trusted_journal_dir(root):
        return {}
    path = root / JOURNAL
    if os.name == "posix":
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except (FileNotFoundError, PermissionError, NotADirectoryError):
            return {}
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"Invalid recommendation journal at {path}") from exc
            return {}
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Invalid recommendation journal at {path}")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                return {}
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                data = handle.read()
        finally:
            if fd >= 0:
                os.close(fd)
    else:
        try:
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Invalid recommendation journal at {path}")
            data = path.read_bytes()
        except (FileNotFoundError, PermissionError):
            return {}
    result: dict[Path, tuple[bytes, bytes]] = {}
    try:
        payload = json.loads(data)
        if payload["version"] != 1 or not isinstance(payload["files"], list) or not payload["files"]:
            raise ValueError
        for item in payload["files"]:
            name = Path(item["path"])
            target = root / name
            if name.anchor or ".." in name.parts or name.suffix.lower() not in (".yaml", ".yml") or target in result:
                raise ValueError
            result[target] = item["original"].encode(), item["rendered"].encode()
    except (TypeError, ValueError, KeyError, AttributeError) as error:
        raise ValueError(f"Invalid recommendation journal at {path}. Review the interrupted batch.") from error
    return result


def read_yaml_snapshot(
    paths: Iterable[Path],
    *,
    retry_root: Path | None = None,
    project_root: Path | None = None,
) -> dict[Path, bytes]:
    """Capture bytes under ordered shared locks, then parse without the locks."""
    paths = list(paths)
    if not paths:
        return {}
    resolved = {path: path.resolve() for path in paths}
    retry_root = retry_root.resolve() if retry_root is not None else None
    resolved_project_root = project_root.resolve() if project_root is not None else None
    with ExitStack() as locks:
        for folder in sorted({path.parent for path in resolved.values()}):
            locks.enter_context(directory_lock(folder, shared=True))
        ancestors_by_target = {
            target: _ancestor_roots(target, resolved_project_root) for target in resolved.values()
        }
        journals = {
            root: pending_batch(root)
            for root in {root for roots in ancestors_by_target.values() for root in roots}
        }
        snapshot = {}
        for path, target in resolved.items():
            content = target.read_bytes()
            seen = False
            for root in ancestors_by_target[target]:
                entry = journals[root].get(target)
                if entry is None or root == retry_root:
                    continue
                if seen or retry_root is not None or content not in entry:
                    raise ValueError(
                        f"Interrupted recommendation batch. Review edits and retry preagg apply in {root}."
                    )
                content = entry[0]
                seen = True
            snapshot[path] = content
        return snapshot
