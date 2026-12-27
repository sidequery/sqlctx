"""Content-keyed Arrow result cache with singleflight deduplication.

This module intentionally imports pyarrow lazily (only inside methods that need
``table.nbytes``) so it stays importable in Pyodide/WASM environments where
pyarrow is not installed. The public surface never requires pyarrow at import
time; callers that actually cache Arrow tables must have pyarrow available.
"""

from __future__ import annotations

import copy
import datetime
import decimal
import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import asdict, is_dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pyarrow as pa


def _canonicalize_value(value: Any) -> Any:
    """Convert arbitrary nested Python values into a canonical JSON-serializable structure."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, decimal.Decimal):
        return {"__type__": "decimal", "value": str(value)}
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return {"__type__": type(value).__name__, "value": value.isoformat()}
    if isinstance(value, bytes):
        return {"__type__": "bytes", "value": value.hex()}
    if is_dataclass(value) and not isinstance(value, type):
        return {"__type__": type(value).__qualname__, "value": _canonicalize_value(asdict(value))}
    if isinstance(value, Mapping):
        items = sorted(
            ((str(k), type(k).__qualname__, _canonicalize_value(v)) for k, v in value.items()),
            key=lambda item: (item[0], item[1]),
        )
        return {"__type__": "mapping", "items": items}
    if isinstance(value, (set, frozenset)):
        rendered = sorted(
            json.dumps(_canonicalize_value(item), sort_keys=True, separators=(",", ":")) for item in value
        )
        return {"__type__": "set", "items": rendered}
    if isinstance(value, tuple):
        return {"__type__": "tuple", "items": [_canonicalize_value(item) for item in value]}
    if isinstance(value, list):
        return [_canonicalize_value(item) for item in value]
    return {"__type__": type(value).__qualname__, "repr": repr(value)}


def _canonical_json(value: Any) -> str:
    return json.dumps(_canonicalize_value(value), sort_keys=True, separators=(",", ":"), allow_nan=True)


def _clone_exception(exc: BaseException) -> BaseException:
    """Return a fresh exception copy so concurrent waiters do not mutate one traceback."""
    try:
        cloned = copy.copy(exc)
        cloned.__traceback__ = None
        return cloned
    except Exception:
        return RuntimeError(f"{type(exc).__name__}: {exc}")


def build_result_key(
    *,
    compiled_sql: str,
    dialect: str,
    connection_fingerprint: str,
    generation: int,
    user_attributes: dict | None,
    scope_key: Any = None,
) -> str:
    """Build a stable content-addressed cache key.

    The key hashes, in order:
    - the compiled SQL (already routed through pre-aggregation selection),
    - the adapter dialect,
    - a connection fingerprint (so results from different databases never collide),
    - the layer generation counter (bumped on any model/metric/config mutation),
    - the user's security attributes (canonical sorted JSON, distinguishing
      ``None`` from ``{}``), so security-scoped results never collide across users,
    - optional compiled scope cache key.

    Returns a hex sha256 digest.
    """
    hasher = hashlib.sha256()

    def _feed(part: str) -> None:
        # Length-prefix each field so concatenation is unambiguous and two
        # different field splits can never produce the same digest.
        encoded = part.encode("utf-8")
        hasher.update(len(encoded).to_bytes(8, "big"))
        hasher.update(encoded)

    _feed(compiled_sql)
    _feed(dialect)
    _feed(connection_fingerprint)
    _feed(str(generation))

    if user_attributes is None:
        _feed("<user-attributes:none>")
    else:
        _feed("<user-attributes:present>")
        _feed(_canonical_json(user_attributes))

    if scope_key is not None:
        _feed("<scope-key>")
        _feed(_canonical_json(scope_key))

    return hasher.hexdigest()


class _CacheEntry:
    """A cached Arrow table plus its insertion time and byte size."""

    __slots__ = ("table", "nbytes", "created_at")

    def __init__(self, table: pa.Table, nbytes: int, created_at: float):
        self.table = table
        self.nbytes = nbytes
        self.created_at = created_at


class _InFlight:
    """Coordination record for a single in-flight computation generation."""

    __slots__ = ("event", "result", "error", "owner", "epoch")

    def __init__(self, epoch: int):
        self.event = threading.Event()
        self.owner = threading.get_ident()
        self.epoch = epoch
        self.result: pa.Table | None = None
        self.error: BaseException | None = None


class ResultCache:
    """LRU-by-bytes Arrow result cache with TTL, entry cap, and singleflight dedup.

    - Entries are evicted in least-recently-used order once the total cached
      bytes exceeds ``max_bytes`` or entry count exceeds ``max_entries``. Every
      cached entry is charged at least ``min_entry_bytes`` (default 1 byte) so
      0-row Arrow tables (``nbytes == 0``) cannot accumulate unboundedly.
    - ``max_bytes <= 0`` (or ``max_entries <= 0``) disables caching and runs
      ``compute`` directly.
    - Entries older than ``ttl_seconds`` (per the injectable ``clock``) are
      treated as misses and purged.
    - ``invalidate_all()`` bumps a monotonic epoch and detaches pre-invalidation
      in-flight leaders so stale computations never repopulate the cache.
    - Concurrent ``get_or_compute`` calls for the same key run ``compute``
      exactly once; waiters receive independent exception copies on failure.
    """

    def __init__(
        self,
        max_bytes: int,
        ttl_seconds: float | None = None,
        clock: Callable[[], float] | None = None,
        *,
        max_entries: int | None = 10_000,
        min_entry_bytes: int = 1,
    ):
        self._max_bytes = max_bytes
        self._ttl_seconds = ttl_seconds
        self._clock = clock if clock is not None else time.monotonic
        self._max_entries = max_entries
        self._min_entry_bytes = max(1, int(min_entry_bytes))

        # Global lock guards the LRU store, byte accounting, stats, epoch, and
        # the in-flight map. It is only ever held for O(1) bookkeeping, never
        # across a compute() call.
        self._lock = threading.Lock()
        self._store: OrderedDict[str, _CacheEntry] = OrderedDict()
        self._total_bytes = 0
        self._inflight: dict[str, _InFlight] = {}
        self._epoch = 0

        self._hits = 0
        self._misses = 0

    def get_or_compute(self, key: str | None, compute: Callable[[], pa.Table]) -> pa.Table:
        """Return the cached table for ``key`` or compute (once) and cache it.

        When ``key is None`` (e.g. an unfrozen current-time query) or the cache
        budget is ``<= 0``, caching is bypassed and ``compute()`` runs directly.
        """
        if key is None or self._max_bytes <= 0 or (self._max_entries is not None and self._max_entries <= 0):
            with self._lock:
                self._misses += 1
            return compute()

        with self._lock:
            entry = self._get_live_entry_locked(key)
            if entry is not None:
                self._hits += 1
                return entry.table

            # Miss. Either join an in-flight compute or become the leader.
            inflight = self._inflight.get(key)
            if inflight is not None:
                if inflight.owner == threading.get_ident():
                    raise RuntimeError("A recursive cache computation cannot wait on its own result")
                self._misses += 1
                leader = False
            else:
                start_epoch = self._epoch
                inflight = _InFlight(start_epoch)
                self._inflight[key] = inflight
                self._misses += 1
                leader = True

        if not leader:
            # Wait for the leader of this generation, then share its outcome.
            inflight.event.wait()
            if inflight.error is not None:
                raise _clone_exception(inflight.error)
            return inflight.result

        # Leader path: run compute outside the lock so other keys are unblocked.
        # Always signal inflight.event in finally so waiters can never deadlock.
        try:
            table = compute()
            with self._lock:
                # Only populate the cache if no invalidate_all() happened while
                # this computation was in flight.
                if self._epoch == inflight.epoch:
                    self._insert_locked(key, table)
                inflight.result = table
                if self._inflight.get(key) is inflight:
                    del self._inflight[key]
        except BaseException as exc:  # noqa: BLE001 - propagate to all waiters
            inflight.error = exc
            with self._lock:
                # Only remove if still the current in-flight record for this key.
                if self._inflight.get(key) is inflight:
                    del self._inflight[key]
            raise
        finally:
            inflight.event.set()

        return table

    def invalidate_all(self) -> None:
        """Drop every cached entry and detach in-flight computations so stale leaders cannot repopulate."""
        with self._lock:
            self._epoch += 1
            self._store.clear()
            self._total_bytes = 0
            self._inflight.clear()

    def stats(self) -> dict:
        """Return counters: hits, misses, entries, bytes."""
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "entries": len(self._store),
                "bytes": self._total_bytes,
            }

    def _get_live_entry_locked(self, key: str) -> _CacheEntry | None:
        """Return a non-expired entry, refreshing LRU order; purge if expired."""
        entry = self._store.get(key)
        if entry is None:
            return None
        if self._is_expired_locked(entry):
            del self._store[key]
            self._total_bytes -= entry.nbytes
            return None
        # Mark as most-recently-used.
        self._store.move_to_end(key)
        return entry

    def _is_expired_locked(self, entry: _CacheEntry) -> bool:
        if self._ttl_seconds is None:
            return False
        return (self._clock() - entry.created_at) >= self._ttl_seconds

    def _insert_locked(self, key: str, table: pa.Table) -> None:
        if self._max_bytes <= 0 or (self._max_entries is not None and self._max_entries <= 0):
            return
        nbytes = max(int(table.nbytes), self._min_entry_bytes)
        if nbytes > self._max_bytes:
            return

        # Replace any existing entry (e.g. re-inserted after expiry).
        existing = self._store.pop(key, None)
        if existing is not None:
            self._total_bytes -= existing.nbytes

        entry = _CacheEntry(table=table, nbytes=nbytes, created_at=self._clock())
        self._store[key] = entry
        self._total_bytes += nbytes

        self._evict_locked()

    def _evict_locked(self) -> None:
        while self._store and (
            self._total_bytes > self._max_bytes
            or (self._max_entries is not None and len(self._store) > self._max_entries)
        ):
            _evicted_key, evicted = self._store.popitem(last=False)
            self._total_bytes -= evicted.nbytes
