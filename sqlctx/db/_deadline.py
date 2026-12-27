"""Cancellation for individual statements on serialized driver connections."""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from threading import Event, Thread


def submission_budget(timeout_seconds: float) -> float:
    """Recheck the request deadline after opening the driver cursor."""
    from sqlctx.server.common import remaining_execution_time

    remaining = remaining_execution_time()
    return timeout_seconds if remaining is None else min(timeout_seconds, remaining)


@contextmanager
def cancel_after(
    seconds: float,
    cancel: Callable[[], object] | None,
    *,
    retry_interval: float = 0.05,
    join_timeout: float | None = None,
) -> Iterator[None]:
    """Cancel an active statement after ``seconds`` and retry until completion.

    Retries cancel calls while the statement is still active so a cancel that
    races before ``execute()`` enters the driver is not lost. On a shared
    connection the execution worker must retain its lock until cancellation
    finishes, even after the caller has timed out. Only job-specific cancel
    callbacks independent of the connection may opt into a bounded join.
    """
    if cancel is None:
        # Some ADBC driver managers do not expose statement cancellation.
        yield
        return

    finished = Event()

    def request_cancel() -> None:
        if finished.wait(max(0.0, seconds)):
            return
        warned = False
        while not finished.is_set():
            try:
                cancel()
            except Exception as exc:
                # A driver can reject cancellation, including after a concurrent
                # completion or before execution begins. Only the execution
                # thread can release this connection.
                if not warned:
                    logging.getLogger(__name__).warning("Driver cancellation failed (%s)", type(exc).__name__)
                    warned = True
            if finished.wait(retry_interval):
                return

    watchdog = Thread(target=request_cancel, name="sqlctx-cancel-watchdog", daemon=True)
    watchdog.start()
    try:
        yield
    finally:
        finished.set()
        watchdog.join(timeout=join_timeout)
