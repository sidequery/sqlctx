"""Coordinate publishers without locking an inode they are about to replace."""

from __future__ import annotations

import errno
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def directory_lock(directory: Path, *, shared: bool = False) -> Iterator[None]:
    """Coordinate local readers and writers. The OS releases locks on process exit."""
    if sys.platform == "emscripten":
        # Pyodide's virtual files are private to the synchronous interpreter.
        yield
    elif os.name == "nt":
        import msvcrt

        # Windows cannot lock a directory handle. Keep the lock file in place
        # so waiters and new arrivals always open the same underlying file.
        path = directory / ".sqlctx.lock"
        if path.is_symlink():
            raise ValueError(f"Refusing symlink at {path}")
        try:
            handle = path.open("rb" if shared else "a+b")
        except FileNotFoundError:
            if not shared:
                raise
            # A read-only project need never contain a lock file. If the
            # first writer arrived during capture, discard the snapshot.
            yield
            if path.exists():
                raise BlockingIOError(errno.EAGAIN, "Project changed while reading, retry", directory)
            return
        with handle as lock:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_RLCK if shared else msvcrt.LK_LOCK, 1)
            yield
    else:
        import fcntl

        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            # A directory publisher can swap the whole tree while we wait.
            # The old handle no longer protects the path used for writes.
            if not os.path.samestat(os.fstat(fd), directory.stat()):
                raise BlockingIOError(errno.EAGAIN, "Directory changed while waiting for lock", directory)
            yield
        finally:
            os.close(fd)
