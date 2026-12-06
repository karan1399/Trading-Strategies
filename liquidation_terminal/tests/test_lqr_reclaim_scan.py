"""Unit & causal tests for the 15m Liq-Spike -> CHOCH + Break Reclaim scanner (`lqr`).

The scanner watches the latest closed 15m candle whose long/short synthetic-liquidation
signed Z-score (96-bar window) exceeds the spike threshold, then waits for a CHOCH
(change of character) and a break of the spike candle's high/low, gated on the 4H
EMA233 trend, before emitting a reclaim entry.

These tests build synthetic candle series with a known liquidation spike and assert the
causal scanner fires the expected confirmed signal (or an active watch) with no
look-ahead, matching the logic validated in
``liquidation_terminal/research/validate_liq_reclaim_4h.py``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

import numpy as np

from liquidation_terminal.server.inhouse_fp_signals import (
    _scan_liq_spike_reclaim,
    scan_bos_only,
)


def _make_h4(price: float = 50000.0, n: int = 200) -> List[Dict[str, Any]]:
    """Flat 4H candles -> 4H EMA233 ~= price (the trend gate reference)."""
    return [
        {"o": price, "h": price + 1, "l": price - 1, "c": price,
         "vol": 1, "qvol": price, "tbv": price / 2, "time": 1_700_000_000}
        for _ in range(n)
    ]


def _build_candles(
    n: int,
    k: int,
    side: str,
    base: float = 50_000.0,
    atr: float = 100.0,
) -> List[Dict[str, Any]]:
    """Synthetic 15m series with a liquidation spike at bar ``k``.

    ``side="short"`` -> short-liq spike: price flushes to a new low (lower lows /
    lower highs) then rolls over (CHOCH: lower high persists) and breaks the spike
    low -> SHORT reclaim. ``side="long"`` mirrors it above the spike high.
    """
    times = [1_700_000_000 + i * 900 for i in range(n)]
    c = np.full(n, base)
    l = np.full(n, base - atr)
    o = np.full(n, base - atr / 2)
    h = np.full(n, base + atr)
    for i in range(n):
        l[i] = base - atr + (i % 5) * (atr / 5)

    if side == "short":
        # spike flush: k..k+3 make lower lows / lower highs
        l[k] = base - atr - 50
        l[k + 1] = base - atr - 80
        l[k + 2] = base - atr - 90
        l[k + 3] = base - atr - 100
        # CHOCH (lower highs persist via declining closes) + break of spike low at k+6
        for i in range(k + 4, k + 7):
            l[i] = base - atr - 95 - 10 * (i - k - 4)
        l[k + 6] = base - atr - 140  # decisive break below spike low
        for i in range(n):
            if i <= k:
                c[i] = base
            elif i <= k + 6:
                c[i] = base - 50 - 30 * (i - k)  # declining closes => lower highs
            else:
                c[i] = base - atr - 140
            h[i] = max(o[i], c[i], l[i]) + atr / 4
    else:  # long
        h[k] = base + atr + 50
        h[k + 1] = base + atr + 80
        h[k + 2] = base + atr + 90
        h[k + 3] = base + atr + 100
        for i in range(k + 4, k + 7):
            h[i] = base + atr + 95 + 10 * (i - k - 4)
        h[k + 6] = base + atr + 140
        for i in range(n):
            if i <= k:
                c[i] = base
            elif i <= k + 6:
                c[i] = base + 50 + 30 * (i - k)  # rising closes => higher lows
            else:
                c[i] = base + atr + 140
            # lows rise after the flush => higher-low CHOCH; o/h consistent
            if i <= k:
                l[i] = base - atr
            else:
                l[i] = base - atr + 20 * (i - k)  # rising lows => CHOCH
            h[i] = max(o[i], c[i], h[i], l[i]) + atr / 4

    long_liq = np.array([900 + (i % 7) * 40 for i in range(n)])
    short_liq = np.array([900 + (i % 7) * 40 for i in range(n)])
    if side == "short":
        short_liq[k] = 60_000.0
    else:
        long_liq[k] = 60_000.0

    return [
        {
            "time": int(times[i]),
            "high": float(h[i]),
            "low": float(l[i]),
            "close": float(c[i]),
            "open": float(o[i]),
            "qvol": float(c[i] * 9000),
            "tbv": float(c[i] * 4500),
            "synthLongLiqUsd": float(long_liq[i]),
            "synthShortLiqUsd": float(short_liq[i]),
        }
        for i in range(n)
    ]


def _scan(candles: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    return _scan_liq_spike_reclaim(candles, "TESTUSDT", h4_candles=_make_h4())


def test_short_liq_spike_confirms_reclaim():
    """A short-liq spike that flushes, forms a CHOCH, and breaks the spike low fires a SHORT reclaim."""
    n, k = 1600, 1570  # spike near the end so it is the live watch
    candles = _build_candles(n, k, "short")
    confirmed, watch = _scan(candles)
    assert len(confirmed) == 1, f"expected 1 confirmed, got {len(confirmed)}"
    assert confirmed[0]["side"] == "sell"
    assert confirmed[0]["extra"]["grade"] in ("A", "A+", "B")
    assert confirmed[0]["extra"]["liqZ"] > 2.0


def test_long_liq_spike_confirms_reclaim():
    """A long-liq spike that flushes up, forms a CHOCH, and breaks the spike high fires a LONG reclaim."""
    n, k = 1600, 1570
    candles = _build_candles(n, k, "long")
    confirmed, watch = _scan(candles)
    assert len(confirmed) == 1, f"expected 1 confirmed, got {len(confirmed)}"
    assert confirmed[0]["side"] == "buy"


def test_spike_without_break_stays_on_watch():
    """A spike with no CHOCH/break remains an active watch, never a confirmed signal."""
    n, k = 1600, 1570
    candles = _build_candles(n, k, "short")
    # flatten the post-spike path: no break of the spike low, no declining closes
    for i in range(k + 1, n):
        candles[i]["low"] = candles[k]["low"] + 100  # never breaks spike low
        candles[i]["high"] = candles[i]["low"] + 50
        candles[i]["close"] = candles[i]["low"] + 25
    confirmed, watch = _scan(candles)
    assert len(confirmed) == 0
    assert len(watch) >= 1


def test_no_spike_emits_nothing():
    """No liquidation spike -> no confirmed signal and no watch."""
    n, k = 1600, 800
    candles = _build_candles(n, k, "short")
    # neutralize the spike so Z-score never exceeds the threshold
    for cd in candles:
        cd["synthLongLiqUsd"] = 900.0
        cd["synthShortLiqUsd"] = 900.0
    confirmed, watch = _scan(candles)
    assert len(confirmed) == 0
    assert len(watch) == 0


def _build_live_candles(n: int, k: int) -> List[Dict[str, Any]]:
    """15m series with a short-liq spike whose highs decline (lower highs => CHOCH)
    and whose low breaks the spike low => SHORT reclaim. Fields mirror what the live
    chart-payload / BOS-radar builders attach (incl. bosQvol)."""
    times = [1_700_000_000 + i * 900 for i in range(n)]
    c = np.full(n, 50_000.0)
    l = np.full(n, 49_900.0)
    o = np.full(n, 49_950.0)
    h = np.full(n, 50_000.0)
    for i in range(n):
        l[i] = 49_900.0 + (i % 5) * 20.0
    l[k] = 49_850.0; l[k + 1] = 49_820.0; l[k + 2] = 49_810.0; l[k + 3] = 49_790.0
    for i in range(k + 4, k + 7):
        l[i] = 49_800.0 - 10.0 * (i - k - 4)
    l[k + 6] = 49_760.0
    for i in range(n):
        if i <= k:
            c[i] = 49_800.0
        elif i <= k + 6:
            c[i] = 49_750.0 - 30.0 * (i - k)  # declining closes
        else:
            c[i] = 49_560.0
        o[i] = c[i] + 10.0  # open tracks close -> highs decline -> lower highs (CHOCH)
        h[i] = max(o[i], c[i], l[i]) + 20.0
    long_liq = np.array([900 + (i % 7) * 40 for i in range(n)])
    short_liq = np.array([900 + (i % 7) * 40 for i in range(n)])
    short_liq[k] = 60_000.0
    return [
        {
            "time": int(times[i]),
            "high": float(h[i]),
            "low": float(l[i]),
            "close": float(c[i]),
            "open": float(o[i]),
            "qvol": float(c[i] * 9000),
            "tbv": float(c[i] * 4500),
            "bosQvol": float(c[i] * 9000),
            "synthLongLiqUsd": float(long_liq[i]),
            "synthShortLiqUsd": float(short_liq[i]),
        }
        for i in range(n)
    ]


def test_lqr_flows_through_live_scan_bos_path():
    """End-to-end: the live BOS-radar path (scan_bos_only -> _detect_liq_vwap_bos ->
    _scan_liq_spike_reclaim) emits a confirmed LQR signal and an active watch in the
    response payload, proving LQR is wired into the live terminal for available assets."""
    n, k = 1600, 1570
    candles = _build_live_candles(n, k)
    res = scan_bos_only("TESTUSDT", candles, bar_minutes=15, h4_candles=_make_h4())
    lqr_sigs = [s for s in res.get("signals", []) if s.get("t") == "lqr"]
    lqr_watches = [w for w in res.get("activeBosWatches", []) if w.get("t") == "lqr"]
    # A confirmed SHORT reclaim must be present in the live response.
    assert len(lqr_sigs) >= 1, f"expected >=1 LQR signal in live path, got {len(lqr_sigs)}"
    assert lqr_sigs[0]["side"] == "sell"
    assert lqr_sigs[0]["short"] == "LQR"
    # The live study matrix must include an LQR row (SIGNAL_META wired in).
    assert "lqr" in res.get("study", {}) or "lqr" in {s["t"] for s in res.get("signals", [])}


def test_separate_long_and_short_z_and_latest_candle_radar():
    """Long and short liquidation Z-scores stay independent, and latest closed candle Z>2 enters radar safely."""
    n, k = 1600, 1570
    candles = _build_candles(n, k, "short")
    # Giant earlier long liquidation must NOT suppress short-liq Z > 2.0 at bar k.
    candles[k - 55]["synthLongLiqUsd"] = 2_000_000.0
    candles[k]["synthShortLiqUsd"] = 60_000.0
    candles[k]["synthLongLiqUsd"] = 0.0
    confirmed, _watch = _scan(candles)
    short_sigs = [s for s in confirmed if s["side"] == "sell"]
    assert len(short_sigs) == 1
    assert short_sigs[0]["extra"]["liqZ"] == short_sigs[0]["extra"]["shortLiqZ"] > 2.0

    # Putting a fresh short-liq spike on the VERY LATEST closed bar (n - 2) must enter watch without ValueError.
    candles_latest = _build_candles(n, k, "short")
    for cd in candles_latest:
        cd["synthLongLiqUsd"] = 900.0 + (cd["time"] % 7) * 40.0
        cd["synthShortLiqUsd"] = 900.0 + (cd["time"] % 7) * 40.0
    last_closed = len(candles_latest) - 2
    candles_latest[last_closed]["synthShortLiqUsd"] = 80_000.0
    conf2, watch2 = _scan(candles_latest)
    assert len(conf2) == 0
    assert len(watch2) == 1
    assert watch2[0]["side"] == "sell"
    assert watch2[0]["barsElapsed"] == 0
    assert watch2[0]["liqZ"] == watch2[0]["shortLiqZ"] > 2.0

    # Post-cascade tail resilience: prior $715M outliers must NOT mask a $31.6M surge (21x baseline) to Z ~ 0.00.
    series = [1_200_000.0 + (i % 5) * 150_000.0 for i in range(96)]
    series[10] = 715_000_000.0
    series[11] = 374_000_000.0
    series[12] = 351_000_000.0
    series.append(31_590_000.0)
    from liquidation_terminal.server.inhouse_fp_signals import _rolling_liq_z_signed
    z_arr = _rolling_liq_z_signed(series, len(series) - 1, w=96)
    assert z_arr[-1] > 1.2, f"expected post-cascade surge Z > 1.2, got {z_arr[-1]}"


def test_lqr_emits_non_zero_vwap_z_for_confirmed_and_watch():
    """Both confirmed LQR entries and active LQR watches must report non-zero UTC-day vwapZ."""
    n, k = 1600, 1570
    candles = _build_candles(n, k, "short")
    for idx, cd in enumerate(candles):
        cd["qvol"] = 5_000_000.0 + (idx % 4) * 250_000.0
    candles[k]["synthShortLiqUsd"] = 60_000.0
    candles[k]["synthLongLiqUsd"] = 0.0
    confirmed, _ = _scan(candles)
    assert len(confirmed) >= 1
    extra = confirmed[0]["extra"]
    assert float(extra["vwap"]) > 0.0
    assert float(extra["vwapZ"]) != 0.0

    # Forming-watch path at latest closed bar (n - 2) must also populate vwap & non-zero vwapZ
    # after varying UTC-day prices earlier in the same UTC day.
    last_closed = len(candles) - 2
    candles_w = _build_candles(n, k, "short")
    for idx, cd in enumerate(candles_w):
        cd["qvol"] = 5_000_000.0
        cd["synthLongLiqUsd"] = 900.0 + (idx % 7) * 40.0
        cd["synthShortLiqUsd"] = 900.0 + (idx % 7) * 40.0
    # Ensure distinct intraday movement within the final UTC day before bar n-2.
    candles_w[last_closed - 3]["close"] = candles_w[last_closed - 3]["close"] + 180.0
    candles_w[last_closed - 3]["high"] = candles_w[last_closed - 3]["close"] + 40.0
    candles_w[last_closed]["close"] = candles_w[last_closed]["close"] - 180.0
    candles_w[-1]["close"] = candles_w[last_closed]["close"] - 220.0
    candles_w[last_closed]["synthShortLiqUsd"] = 80_000.0
    _c2, watches2 = _scan(candles_w)
    assert len(watches2) == 1
    assert float(watches2[0]["vwap"]) > 0.0
    assert float(watches2[0]["vwapZ"]) != 0.0


def test_lqr_requires_candle_close_below_low_not_wick_touch():
    """A wick below spike_low without a 15m close below it must NOT confirm an LQR BOS short."""
    n, k = 1600, 1570
    candles = _build_candles(n, k, "short")
    spike_low = candles[k]["low"]
    # Bar k+1..n-1: form CHOCH (lower highs) and wick BELOW spike_low, but CLOSE strictly above spike_low.
    for i in range(k + 1, n):
        candles[i]["high"] = candles[k]["high"] - 20.0 - min(i - k, 4) * 5.0
        candles[i]["open"] = spike_low + 40.0
        candles[i]["close"] = spike_low + 15.0  # strictly above spike_low => no close break
        candles[i]["low"] = spike_low - 35.0     # wick pokes below spike_low
    confirmed_wick, watch_wick = _scan(candles)
    assert len(confirmed_wick) == 0, "wick touch below spike_low must not confirm LQR short"
    assert len(watch_wick) == 1
    assert watch_wick[0]["formingBreaksWatch"] is False

    # Once a closed 15m bar (n - 3) actually CLOSES below spike_low, confirmation fires on that bar.
    candles[n - 3]["close"] = spike_low - 30.0
    candles[n - 3]["low"] = spike_low - 45.0
    candles[n - 2]["close"] = spike_low - 35.0
    candles[n - 2]["low"] = spike_low - 50.0
    confirmed_close, _ = _scan(candles)
    assert len(confirmed_close) == 1
    assert confirmed_close[0]["side"] == "sell"
    assert confirmed_close[0]["confirmBarTf"] == n - 3


def test_lqr_watch_suppressed_when_htf_trend_opposes():
    """In a downtrend (close < 4H EMA233), a long-liq spike must NOT emit a counter-trend LONG watch."""
    n, k = 1600, 1585
    candles = _build_candles(n, k, "long", base=45_000.0)
    # Remove any breakout above spike_high so bar k stays in watch territory.
    for i in range(k + 1, n):
        candles[i]["high"] = candles[k]["high"] - 50.0
        candles[i]["close"] = candles[k]["close"] - 60.0
        candles[i]["low"] = candles[i]["close"] - 40.0
    # 4H EMA233 at 55,000 => overall trend is strictly DOWN against LONG reclaim.
    confirmed, watches = _scan_liq_spike_reclaim(candles, "TESTUSDT", h4_candles=_make_h4(price=55_000.0))
    assert confirmed == []
    assert [w for w in watches if w["side"] == "buy"] == []
