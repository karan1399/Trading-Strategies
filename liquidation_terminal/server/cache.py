"""Bounded single-flight cache for the terminal's threaded HTTP handlers.

A timed-out follower never starts a second upstream request. Failed refreshes
serve a *copy* of dictionary payloads marked stale; internal list payloads keep
their original type. Neither fallback renews the successful-fetch timestamp.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import threading
import time
from typing import Any, Callable


@dataclass
class _Flight:
    done: threading.Event = field(default_factory=threading.Event)
    value: Any = None
    error: BaseException | None = None


class TTLCache:
    def __init__(self, max_items: int = 128, wait_timeout_s: float = 30.0) -> None:
        if max_items < 1 or wait_timeout_s <= 0:
            raise ValueError("Cache capacity and wait timeout must be positive")
        self._lock = threading.Lock()
        self._data: dict[tuple[Any, ...], tuple[float, Any]] = {}
        self._inflight: dict[tuple[Any, ...], _Flight] = {}
        self._max = max_items
        self._wait_timeout_s = wait_timeout_s

    @staticmethod
    def _stale(entry: tuple[float, Any]) -> Any:
        stamp, value = entry
        if isinstance(value, dict):
            return {**value, "stale": True, "staleAgeSec": round(max(0, time.time() - stamp), 1)}
        return value

    def peek(self, key: tuple[Any, ...], ttl_s: float) -> Any | None:
        with self._lock:
            entry = self._data.get(key)
            if entry and time.time() - entry[0] < ttl_s:
                return entry[1]
            return None

    def get_or_build(
        self,
        key: tuple[Any, ...],
        ttl_s: float,
        builder: Callable[[], Any],
        *,
        force: bool = False,
        cache_if: Callable[[Any], bool] | None = None,
    ) -> Any:
        with self._lock:
            entry = self._data.get(key)
            if not force and entry and time.time() - entry[0] < ttl_s:
                return entry[1]
            flight = self._inflight.get(key)
            owner = flight is None
            if flight is None:
                flight = _Flight()
                self._inflight[key] = flight

        if not owner:
            if not flight.done.wait(timeout=self._wait_timeout_s):
                with self._lock:
                    stale = self._data.get(key)
                if stale is not None:
                    return self._stale(stale)
                raise TimeoutError("Upstream refresh is still in progress; retry shortly")
            if flight.error is not None:
                raise flight.error
            return flight.value

        try:
            value = builder()
            # Never cache a stale/error or transient fallback payload as a fresh primary fetch.
            skip_cache = isinstance(value, dict) and (
                value.get("stale")
                or value.get("klineFallback")
                or value.get("ok") is False
                or (value.get("available") is False and "sourceHealth" in value)
            )
            if not skip_cache and cache_if is not None and not cache_if(value):
                skip_cache = True
            if not skip_cache:
                with self._lock:
                    if key not in self._data and len(self._data) >= self._max:
                        oldest = min(self._data, key=lambda k: self._data[k][0])
                        del self._data[oldest]
                    self._data[key] = (time.time(), value)
            flight.value = value
            return value
        except Exception as exc:
            with self._lock:
                stale = self._data.get(key)
            if stale is not None:
                flight.value = self._stale(stale)
                return flight.value
            flight.error = exc
            raise
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._lock:
                self._inflight.pop(key, None)
                flight.done.set()

    def count(self) -> int:
        with self._lock:
            return len(self._data)

    def invalidate_degraded(self) -> int:
        with self._lock:
            drop = [
                k for k, (_ts, val) in self._data.items()
                if isinstance(val, dict) and (val.get("degraded") or val.get("stale") or val.get("liveFetchFailed"))
            ]
            for k in drop:
                self._data.pop(k, None)
            return len(drop)
