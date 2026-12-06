from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from liquidation_terminal.server.cache import TTLCache


def test_cache_refresh_stale_and_recovery_do_not_mutate_original():
    cache = TTLCache()
    key = ("chart", "BTC")
    original = {"ok": True, "candles": [1]}
    assert cache.get_or_build(key, 10, lambda: original) is original
    stamp = cache._data[key][0]

    def fail():
        raise RuntimeError("upstream offline")

    stale = cache.get_or_build(key, 0, fail)
    assert stale["stale"] is True and stale["staleAgeSec"] >= 0
    assert "stale" not in original
    assert cache._data[key][0] == stamp
    assert cache.get_or_build(key, 0, lambda: {"ok": True, "candles": [2]})["candles"] == [2]


def test_internal_list_payload_survives_failed_refresh():
    cache = TTLCache()
    bars = [{"ts": 123, "c": 10}]
    cache.get_or_build(("bars",), 10, lambda: bars)
    def fail():
        raise ValueError("offline")
    assert cache.get_or_build(("bars",), 0, fail) is bars


def test_waiting_requests_share_failed_refresh_without_retry_storm():
    cache = TTLCache(wait_timeout_s=2)
    entered, release = threading.Event(), threading.Event()
    calls = []
    all_waiting = threading.Event()
    class TrackingEvent:
        def __init__(self, event):
            self.event = event
            self.count = 0
            self.lock = threading.Lock()
        def wait(self, timeout):
            with self.lock:
                self.count += 1
                if self.count == 5:
                    all_waiting.set()
            return self.event.wait(timeout)
        def set(self):
            self.event.set()
    def build():
        calls.append(1)
        entered.set()
        assert release.wait(2)
        raise RuntimeError("offline")
    with ThreadPoolExecutor(max_workers=6) as pool:
        owner = pool.submit(cache.get_or_build, ("k",), 0, build)
        assert entered.wait(2)
        flight = cache._inflight[("k",)]
        flight.done = TrackingEvent(flight.done)
        followers = [pool.submit(cache.get_or_build, ("k",), 0, build) for _ in range(5)]
        assert all_waiting.wait(2)
        release.set()
        for future in [owner, *followers]:
            with pytest.raises(RuntimeError, match="offline"):
                future.result(timeout=2)
    assert len(calls) == 1
    assert not cache._inflight


def test_follower_timeout_never_duplicates_upstream_work():
    cache = TTLCache(wait_timeout_s=0.01)
    entered, release = threading.Event(), threading.Event()
    calls = []
    def build():
        calls.append(1)
        entered.set()
        assert release.wait(2)
        return [1]
    with ThreadPoolExecutor(max_workers=1) as pool:
        owner = pool.submit(cache.get_or_build, ("slow",), 0, build)
        assert entered.wait(2)
        try:
            with pytest.raises(TimeoutError, match="in progress"):
                cache.get_or_build(("slow",), 0, build)
        finally:
            release.set()
        assert owner.result(timeout=2) == [1]
    assert len(calls) == 1


def test_stale_and_error_payloads_are_not_promoted_to_fresh_cache_entries():
    cache = TTLCache(max_items=1)
    for value in ({"ok": True, "stale": True}, {"ok": False}):
        assert cache.get_or_build(("k",), 10, lambda: value) == value
        assert cache.count() == 0
    cache.get_or_build(("k",), 10, lambda: 1)
    cache.get_or_build(("k",), 0, lambda: 2)
    assert cache.count() == 1
    cache.get_or_build(("other",), 10, lambda: 3)
    assert ("k",) not in cache._data


def test_source_unavailable_response_cannot_replace_a_successful_snapshot():
    cache = TTLCache()
    good = {"ok": True, "available": True, "sourceHealth": {"venue": {"available": True}}}
    unavailable = {"ok": True, "available": False, "sourceHealth": {"venue": {"available": False}}}
    cache.get_or_build(("flow",), 0, lambda: good)
    assert cache.get_or_build(("flow",), 0, lambda: unavailable) == unavailable
    assert cache._data[("flow",)][1] == good
    empty = TTLCache()
    empty.get_or_build(("flow",), 0, lambda: unavailable)
    assert empty.count() == 0
