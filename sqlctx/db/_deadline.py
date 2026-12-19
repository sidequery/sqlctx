"""Cancellation for individual statements on serialized driver connections."""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from threading import Timer


def submission_budget(timeout_seconds: float) -> float:
    """Recheck the request deadline after opening the driver cursor."""
    from sqlctx.server.common import remaining_execution_time

    remaining = remaining_execution_time()
    return timeout_seconds if remaining is None else min(timeout_seconds, remaining)


@contextmanager
def cancel_after(seconds: float, cancel: Callable[[], object] | None) -> Iterator[None]:
    """Keep a late cancel from racing cursor close or the next statement."""
    if cancel is None:
        # Some ADBC driver managers do not expose statement cancellation.
        yield
        return

    def request_cancel() -> None:
        try:
            cancel()
        except Exception as exc:
            # A driver can reject cancellation, including after a concurrent
            # completion. Only the execution thread can release this connection.
            logging.getLogger(__name__).warning("Driver cancellation failed (%s)", type(exc).__name__)

    timer = Timer(seconds, request_cancel)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        timer.join()
