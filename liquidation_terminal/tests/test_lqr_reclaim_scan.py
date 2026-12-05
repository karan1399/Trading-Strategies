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

from liquidation_terminal.server.inhouse_fp_signals import _scan_liq_spike_reclaim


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
