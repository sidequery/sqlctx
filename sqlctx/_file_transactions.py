"""Coordinate publishers without locking an inode they are about to replace."""

from __future__ import annotations

import errno
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def directory_lock(directory: Path) -> Iterator[None]:
    """Serialize cooperating local writers. The OS releases locks on process exit."""
    if sys.platform == "emscripten":
        # Pyodide's virtual files are private to the synchronous interpreter.
        yield
    elif os.name == "nt":
        import msvcrt

        # Windows cannot lock a directory handle. Keep the lock file in place
        # so waiters and new arrivals always open the same underlying file.
        with (directory / ".sqlctx.lock").open("a+b") as lock:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            yield
    else:
        import fcntl

        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            # A directory publisher can swap the whole tree while we wait.
            # The old handle no longer protects the path used for writes.
            if not os.path.samestat(os.fstat(fd), directory.stat()):
                raise BlockingIOError(errno.EAGAIN, "Directory changed while waiting for lock", directory)
            yield
        finally:
            os.close(fd)
