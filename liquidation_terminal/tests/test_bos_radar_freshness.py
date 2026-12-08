"""HOTFIX regression tests (Q-906-R2/R3): wall-clock freshness for `/api/liq/bos-radar`
+ FreshnessGuard contract + module-global fetch-state isolation.

Verified bug: `_build_bos_radar()` gated confirmed signals solely by bar-index
distance `(total_b - 2 - i) <= max_age` with no wall-clock `sg["ts"]` check — cold
or post-restart responses leaked historical artifacts (Nov-22 spike watches/rows
served on Dec-08; see desk/FOOTPRINT_LADDER_STUDY_20261208.md §0).
"""

from __future__ import annotations

import inspect
import math
import time
from typing import Any, Dict

import pytest

from liquidation_terminal.contracts.freshness import (
    ContractViolationError,
    FreshnessGuard,
    FreshnessVerdict,
)
from liquidation_terminal.server.inhouse_liq_server import (
    bos_signal_is_fresh,
    bos_watch_is_fresh,
    _build_bos_radar,
)

# The actual Nov-22 leak artifact observed live on 2026-12-08 (epoch seconds).
NOV22_SPIKE_TS = 1795374000  # 2026-11-22 19:00:00 UTC
DEC08_NOW = 1796712000.0     # 2026-12-08 ~07:20:00 UTC


# ---------------------------------------------------------------- FreshnessGuard


def test_freshness_guard_accepts_within_window() -> None:
    g = FreshnessGuard()
    v = g.check(DEC08_NOW - 600.0, max_age_s=3600.0, source="unit", now=DEC08_NOW)
    assert v.fresh is True and v.reason is None
    assert v.age_s == pytest.approx(600.0)
    assert v.max_age_s == 3600.0
    assert v.source == "unit"
    assert v.to_dict()["schemaVersion"] == "1.0.0"


def test_freshness_guard_rejects_too_old() -> None:
    g = FreshnessGuard()
    v = g.check(DEC08_NOW - 7200.0, max_age_s=3600.0, now=DEC08_NOW)
    assert v.fresh is False and v.reason == "too_old"
    assert v.age_s == pytest.approx(7200.0)


def test_freshness_guard_auto_detects_millisecond_epochs() -> None:
    g = FreshnessGuard()
    s_verdict = g.check(DEC08_NOW - 60.0, max_age_s=600.0, now=DEC08_NOW)
    ms_verdict = g.check((DEC08_NOW - 60.0) * 1000.0, max_age_s=600.0, now=DEC08_NOW)
    assert s_verdict.fresh and ms_verdict.fresh
    assert s_verdict.age_s == pytest.approx(ms_verdict.age_s)


@pytest.mark.parametrize("bad_ts", [None, 0, -5, "not-a-number", float("nan"), float("inf")])
def test_freshness_guard_fail_closed_on_invalid_ts(bad_ts: Any) -> None:
    g = FreshnessGuard()
    v = g.check(bad_ts, max_age_s=600.0, now=DEC08_NOW)
    assert v.fresh is False
    assert v.reason == "missing_or_invalid_ts"


def test_freshness_guard_rejects_future_beyond_skew_tolerance() -> None:
    g = FreshnessGuard()
    v = g.check(DEC08_NOW + 10000.0, max_age_s=600.0, now=DEC08_NOW)
    assert v.fresh is False and v.reason == "future_ts"
    # Small skew inside tolerance stays fresh.
    v2 = g.check(DEC08_NOW + 30.0, max_age_s=600.0, now=DEC08_NOW)
    assert v2.fresh is True


def test_freshness_guard_rejects_invalid_max_age() -> None:
    g = FreshnessGuard()
    for bad in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ContractViolationError):
            g.check(DEC08_NOW, max_age_s=bad, now=DEC08_NOW)


def test_freshness_verdict_to_dict_shape() -> None:
    d: Dict[str, Any] = FreshnessVerdict(True, 1.0, 2.0, None, "s").to_dict()
    assert set(d.keys()) == {"schemaVersion", "fresh", "ageS", "maxAgeS", "reason", "source"}


# ------------------------------------------------------------ bos-radar gates


def _sig(ts: float, t: str = "lqr", closed: bool = True, i: int = 0, **extra: Any) -> Dict[str, Any]:
    d = {"t": t, "ts": ts, "isClosed": closed, "i": i, "price": 47500.0, "signalTf": "15m"}
    d.update(extra)
    return d


def test_bos_signal_fresh_within_window() -> None:
    ok, reason = bos_signal_is_fresh(_sig(DEC08_NOW - 600.0), bar_minutes=15, max_age=8, now_ts=DEC08_NOW)
    assert ok is True and reason is None


def test_bos_signal_nov22_leak_is_filtered() -> None:
    # The verified live leak: Nov-22 spike ts served post-restart on Dec-08.
    ok, reason = bos_signal_is_fresh(_sig(NOV22_SPIKE_TS), bar_minutes=15, max_age=8, now_ts=DEC08_NOW)
    assert ok is False
    assert reason is not None and reason.startswith("stale_signal_ts:too_old")


@pytest.mark.parametrize("mutate, expected", [
    ({"ts": None}, "stale_signal_ts:missing_or_invalid_ts"),
    ({"isClosed": False}, "not_closed"),
    ({"t": "ema"}, "type_not_radar_eligible"),
])
def test_bos_signal_fail_closed_paths(mutate: Dict[str, Any], expected: str) -> None:
    sg = _sig(DEC08_NOW - 600.0)
    sg.update(mutate)
    ok, reason = bos_signal_is_fresh(sg, bar_minutes=15, max_age=8, now_ts=DEC08_NOW)
    assert ok is False and reason == expected


def test_bos_signal_1h_signal_window_is_wider() -> None:
    # krj/ofb on 1h: max_age=16 -> max_age_s = 16*3600*1.5 = 86400s.
    ts_20h_old = DEC08_NOW - 20 * 3600.0
    ok, _ = bos_signal_is_fresh(_sig(ts_20h_old, t="krj", signalTf="1h"), bar_minutes=60, max_age=16, now_ts=DEC08_NOW)
    assert ok is True
    ts_40h_old = DEC08_NOW - 40 * 3600.0
    ok2, reason2 = bos_signal_is_fresh(_sig(ts_40h_old, t="krj", signalTf="1h"), bar_minutes=60, max_age=16, now_ts=DEC08_NOW)
    assert ok2 is False and reason2 is not None and "too_old" in reason2


def test_bos_watch_fresh_and_nov22_filtered() -> None:
    watch = {"t": "lqr", "spikeTs": DEC08_NOW - 1800.0, "grade": "A+", "liqUsd": 1200000.0}
    ok, reason = bos_watch_is_fresh(watch, bar_minutes=15, now_ts=DEC08_NOW)
    assert ok is True and reason is None
    stale_watch = {"t": "lqr", "spikeTs": NOV22_SPIKE_TS, "grade": "A+", "liqUsd": 1200000.0}
    ok2, reason2 = bos_watch_is_fresh(stale_watch, bar_minutes=15, now_ts=DEC08_NOW)
    assert ok2 is False and reason2 is not None and "too_old" in reason2


def test_bos_watch_fail_closed_on_missing_ts() -> None:
    ok, reason = bos_watch_is_fresh({"t": "lqr", "grade": "A"}, bar_minutes=15, now_ts=DEC08_NOW)
    assert ok is False and reason is not None and "missing_or_invalid_ts" in reason


def test_bos_radar_wiring_uses_wall_clock_gates() -> None:
    """Wiring guard: _build_bos_radar must call both gates and report staleFiltered."""
    src = inspect.getsource(_build_bos_radar)
    assert "bos_signal_is_fresh" in src
    assert "bos_watch_is_fresh" in src
    assert '"staleFiltered"' in src or "'staleFiltered'" in src


# ------------------------------------ module-global fetch-state isolation (Q-906-R2)


def test_fp_fetch_state_reset_helper_restores_pristine_surface() -> None:
    from liquidation_terminal.server import inhouse_fp_signals as fps
    from liquidation_terminal.tests.conftest import reset_fp_fetch_state

    fps._FP_COOLDOWN_UNTIL = time.time() + 999.0
    fps._mark_fp_fapi_geo_blocked()
    fps._LIVE_FP_CACHE[("SOLUSDT", 60, 1.0)] = {"ok": True}
    reset_fp_fetch_state()
    assert fps._FP_COOLDOWN_UNTIL == 0.0
    assert fps._is_fp_fapi_geo_blocked() is False
    assert len(fps._LIVE_FP_CACHE) == 0
    assert len(fps._LIVE_1M_KLINE_CACHE) == 0


def test_engine_transport_state_reset_helper() -> None:
    from liquidation_terminal.server import inhouse_liq_engine as eng
    from liquidation_terminal.tests.conftest import reset_engine_transport_state

    eng._OUTBOUND_FIREWALLED_UNTIL = time.time() + 999.0
    eng._OUTBOUND_FAILED_HOSTS["fapi.binance.com"] = time.time()
    reset_engine_transport_state()
    assert eng._OUTBOUND_FIREWALLED_UNTIL == 0.0
    assert len(eng._OUTBOUND_FAILED_HOSTS) == 0
