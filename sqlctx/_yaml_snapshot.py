"""One logical version of native YAML across a recommendation publication.

The Rust loader uses the same lock order and journal format. The journal
exists from before the first replacement until the batch commit (unlink).
Readers never run recovery or modify an input directory.
"""

from __future__ import annotations

import json
import stat
from collections.abc import Iterable
from contextlib import ExitStack
from pathlib import Path

from sqlctx._file_transactions import directory_lock

JOURNAL = ".sqlctx-apply.pending"


def pending_batch(root: Path) -> dict[Path, tuple[bytes, bytes]]:
    """Read only local relative YAML names. Never replay writes from a journal."""
    path = root / JOURNAL
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError(f"Invalid recommendation journal at {path}")
        data = path.read_bytes()
    except FileNotFoundError:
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


def read_yaml_snapshot(paths: Iterable[Path], *, retry_root: Path | None = None) -> dict[Path, bytes]:
    """Capture bytes under ordered shared locks, then parse without the locks."""
    paths = list(paths)
    if not paths:
        return {}
    resolved = {path: path.resolve() for path in paths}
    retry_root = retry_root.resolve() if retry_root is not None else None
    with ExitStack() as locks:
        for folder in sorted({path.parent for path in resolved.values()}):
            locks.enter_context(directory_lock(folder, shared=True))
        journals = {root: pending_batch(root) for root in {root for path in resolved.values() for root in path.parents}}
        snapshot = {}
        for path, target in resolved.items():
            content = target.read_bytes()
            seen = False
            for root in target.parents:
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
