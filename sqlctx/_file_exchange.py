"""Optional native same-filesystem rename operations for staged writes."""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path


def _rename(left: Path, right: Path, *, exchange: bool) -> bool:
    """Return False only if the platform or filesystem lacks this operation."""
    if sys.platform not in ("darwin", "linux"):
        return False

    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    source, target = os.fsencode(left), os.fsencode(right)
    if b"\0" in source or b"\0" in target:
        raise ValueError("embedded null byte")
    if sys.platform == "darwin":
        # Darwin renamex_np: RENAME_SWAP or RENAME_EXCL.
        result = libc.renamex_np(source, target, 2 if exchange else 4)
    else:
        renameat2 = getattr(libc, "renameat2", None)
        if renameat2 is None:
            return False
        # Linux renameat2: AT_FDCWD with RENAME_EXCHANGE or RENAME_NOREPLACE.
        result = renameat2(-100, source, -100, target, 2 if exchange else 1)
    if result == 0:
        return True
    error = ctypes.get_errno()
    if error in (errno.ENOSYS, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EINVAL):
        return False
    raise OSError(error, os.strerror(error), left, None, right)


def exchange_paths(left: Path, right: Path) -> bool:
    """Atomically swap two existing paths if supported."""
    return _rename(left, right, exchange=True)


def entry_exists(path: Path) -> bool:
    """Count dangling links and never mistake a failed lookup for absence."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def rename_exclusive(source: Path, target: Path) -> None:
    """Install without replacing another publisher. Caller holds directory_lock."""
    if not _rename(source, target, exchange=False):
        if os.name == "posix" and not source.is_dir():
            try:
                os.link(source, target)
            except FileExistsError:
                raise
            except OSError as exc:
                if exc.errno not in (
                    errno.EPERM,
                    errno.EOPNOTSUPP,
                    errno.ENOTSUP,
                    errno.EXDEV,
                    errno.ENOSYS,
                    errno.EMLINK,
                    errno.EACCES,
                ):
                    raise
            else:
                source.unlink()
                return
        if entry_exists(target):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), target)
        source.rename(target)
