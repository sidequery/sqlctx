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
        import ctypes
        import msvcrt

        class _Overlapped(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_void_p),
                ("InternalHigh", ctypes.c_void_p),
                ("Offset", ctypes.c_uint32),
                ("OffsetHigh", ctypes.c_uint32),
                ("hEvent", ctypes.c_void_p),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        lock_file_ex = kernel32.LockFileEx
        lock_file_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.POINTER(_Overlapped),
        ]
        lock_file_ex.restype = ctypes.c_int
        unlock_file_ex = kernel32.UnlockFileEx
        unlock_file_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.POINTER(_Overlapped),
        ]
        unlock_file_ex.restype = ctypes.c_int
        LOCKFILE_EXCLUSIVE_LOCK = 0x00000002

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
            os_handle = msvcrt.get_osfhandle(lock.fileno())
            overlapped = _Overlapped()
            flags = 0 if shared else LOCKFILE_EXCLUSIVE_LOCK
            if not lock_file_ex(os_handle, flags, 0, 1, 0, ctypes.byref(overlapped)):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                yield
            finally:
                unlock_file_ex(os_handle, 0, 1, 0, ctypes.byref(overlapped))
    else:
        import fcntl

        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            # A directory publisher can swap the whole tree while we wait.
            # The old handle no longer protects the path used for writes.
            try:
                dir_stat = directory.stat()
            except FileNotFoundError as exc:
                raise BlockingIOError(errno.EAGAIN, "Directory changed while waiting for lock", directory) from exc
            if not os.path.samestat(os.fstat(fd), dir_stat):
                raise BlockingIOError(errno.EAGAIN, "Directory changed while waiting for lock", directory)
            yield
        finally:
            os.close(fd)
