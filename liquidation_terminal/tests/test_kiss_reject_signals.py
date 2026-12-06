"""Unit & causal-audit tests for the Recipe 2/2B VWAP/EMA Kiss & Reject (`krj`) signal detector."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from liquidation_terminal.server.inhouse_fp_signals import scan_bos_only


def _bar(
    ts: int,
    o: float,
    h: float,
    l: float,
    c: float,
    qvol: float = 10_000_000.0,
) -> Dict[str, Any]:
    return {
        "time": ts,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "qvol": qvol,
        "cvd": 0.0,
        "sweptLongUsd": 0.0,
        "sweptShortUsd": 0.0,
        "synthLongLiqUsd": 5_000.0,
        "synthShortLiqUsd": 5_000.0,
    }


def _build_1h_kiss_fixture() -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Construct 120 descending 1H bars + 260 descending 4H bars ending in a 2-bar sweep pinbar rejection."""
    t0 = 1_795_824_000  # divisible by 86400
    assert t0 % 86400 == 0

    h4_c: List[Dict[str, Any]] = []
    h4_start = t0 - 220 * 14400
    for k in range(260):
        c = 120.0 - k * 0.08
        h4_c.append({"ts": h4_start + k * 14400, "c": c})

    candles: List[Dict[str, Any]] = []
    # Oscillating downtrend below falling 1H EMA89 & Daily VWAP so RSI sits naturally ~38-45 before bounce
    for k in range(116):
        ts = t0 + k * 3600
        # Day resets at k=96 (1795824000 + 96*3600 = +4 days); bars 96..111 drop from 100.2 down to 98.4 so Daily VWAP slopes down
        osc = 0.14 if (k % 3 == 1) else -0.10
        base = 104.0 - k * 0.05 + osc
        if k < 96:
            o = base + 0.04 if osc < 0 else base - 0.06
            candles.append(_bar(ts, o, max(o, base) + 0.12, min(o, base) - 0.12, base, qvol=10_000_000.0))
        elif k < 109:
            # Morning high near 99.8 followed by drift below falling VWAP & falling 1H EMA89
            drift = 99.80 - (k - 96) * 0.08 + (0.10 if (k % 2 == 1) else 0.0)
            o = drift + 0.03
            candles.append(_bar(ts, o, o + 0.10, drift - 0.10, drift, qvol=10_000_000.0))
        elif k == 109:
            candles.append(_bar(ts, 98.85, 99.05, 98.80, 99.00, qvol=10_000_000.0))
        elif k == 110:
            candles.append(_bar(ts, 99.00, 99.18, 98.95, 99.12, qvol=10_000_000.0))
        elif k == 111:
            candles.append(_bar(ts, 99.12, 99.28, 99.08, 99.24, qvol=10_000_000.0))
        elif k == 112:
            # Sweep pinbar piercing above both Daily VWAP & 1H EMA89 with huge upper wick + Vol climax >= 1.5x
            o = 99.24
            c = 99.42
            h = 100.75  # upper_wick = (100.75 - 99.42)/(100.75 - 99.15) = 0.83 >= 0.40
            l = 99.15
            candles.append(_bar(ts, o, h, l, c, qvol=32_000_000.0))
        elif k == 113:
            # Red confirmation close back below falling Daily VWAP (~99.30) & 1H EMA89 (~100.45)
            candles.append(_bar(ts, 99.42, 99.46, 98.35, 98.45, qvol=24_000_000.0))
        else:
            candles.append(_bar(ts, 98.20, 98.30, 97.60, 97.70, qvol=10_000_000.0))
    return candles, h4_c


def test_krj_4h_ema233_macro_gate_and_2bar_sweep() -> None:
    candles, h4_bear = _build_1h_kiss_fixture()
    res = scan_bos_only("ETH", candles[:115], bar_minutes=60, h4_candles=h4_bear)
    krj_sigs = [s for s in res["signals"] if s["t"] == "krj" and s["i"] == 113]
    assert len(krj_sigs) == 1
    sig = krj_sigs[0]
    assert sig["side"] == "sell"
    assert sig["setupMode"] == "KISS_1H"
    assert sig["signalTf"] == "1h"
    assert sig["grade"] in ("A+", "A")
    assert 48.0 <= float(sig["rsi14"]) <= 68.0
    assert float(sig["volRatio"]) >= 1.5
    assert sig["trailRule"] == "BE@+1R · 2.5x ATR Chand"
    assert sig["sl"] > sig["retestEntry"] > sig["beLevel"] > sig["tp2r"]

    # Bullish 4H macro regime MUST block the short signal cleanly
    h4_bull = [{"ts": x["ts"], "c": 70.0 + idx * 0.25} for idx, x in enumerate(h4_bear)]
    res_bull = scan_bos_only("ETH", candles[:115], bar_minutes=60, h4_candles=h4_bull)
    assert not any(s["t"] == "krj" for s in res_bull["signals"])


def test_krj_zero_lookahead_and_15m_dual_tf_mapping() -> None:
    h1_candles, h4_bear = _build_1h_kiss_fixture()
    # Build 15m chart ending right after h1[113] closes (plus 1 forming bar)
    t_start = int(h1_candles[80]["time"])
    m15 = [_bar(t_start + k * 900, 97.5, 97.6, 97.4, 97.5, qvol=2_000_000.0) for k in range(140)]

    # While bar 113 is still unclosed (h1_candles[:114] where index 113 == last bar, unclosed), MUST NOT emit 113
    res_unclosed = scan_bos_only("ETH", m15, bar_minutes=15, h1_candles=h1_candles[:114], h4_candles=h4_bear)
    assert not any(s["t"] == "krj" and s.get("confirmTs1h") == h1_candles[113]["time"] for s in res_unclosed["signals"])

    # Once h1[113] is closed (h1_candles[:115]), MUST emit cleanly onto the closing 15m sub-bar (+2700s)
    res_closed = scan_bos_only("ETH", m15, bar_minutes=15, h1_candles=h1_candles[:115], h4_candles=h4_bear)
    mapped = [s for s in res_closed["signals"] if s["t"] == "krj" and s.get("confirmTs1h") == h1_candles[113]["time"]]
    assert len(mapped) == 1
    assert mapped[0]["ts"] == int(h1_candles[113]["time"]) + 2700
    assert mapped[0]["causalConfirmTs"] == int(h1_candles[113]["time"]) + 3600


def test_krj_forming_bar_emits_live_active_watch() -> None:
    candles, h4_bear = _build_1h_kiss_fixture()
    # Feed candles[:114] so bar 113 is currently the live forming rejection bar after sweep bar 112
    res_forming = scan_bos_only("ETH", candles[:114], bar_minutes=60, h4_candles=h4_bear)
    watches = [w for w in res_forming["activeBosWatches"] if w.get("t") == "krj"]
    assert len(watches) == 1
    w = watches[0]
    assert w["side"] == "sell"
    assert w["setupMode"] == "KISS_1H"
    assert w["grade"] in ("A+", "A")
    assert w["formingBreaksWatch"] is True
    assert w["trailRule"] == "BE@+1R · 2.5x ATR Chand"
    assert isinstance(w["linesHit"], list) and len(w["linesHit"]) >= 1


def test_krj_1h_ema89_233_bullish_shelf_long() -> None:
    """Bidirectional KRJ: mirror-image uptrend (1H Close > 1H EMA89 > 1H EMA233) fires buy on lower-wick sweep of rising shelf."""
    bear_candles, h4_bear = _build_1h_kiss_fixture()
    bull_candles = [
        _bar(c["time"], 200.0 - c["open"], 200.0 - c["low"], 200.0 - c["high"], 200.0 - c["close"], qvol=c["qvol"])
        for c in bear_candles
    ]
    h4_bull = [{"ts": x["ts"], "c": 200.0 - x["c"]} for x in h4_bear]

    res = scan_bos_only("ETH", bull_candles[:115], bar_minutes=60, h4_candles=h4_bull)
    krj_longs = [s for s in res["signals"] if s["t"] == "krj" and s["i"] == 113]
    assert len(krj_longs) == 1
    sig = krj_longs[0]
    assert sig["side"] == "buy"
    assert sig["setupMode"] == "KISS_1H"
    assert sig["ema89Aligned"] is True
    assert sig["htfAligned"] is True
    assert 32.0 <= float(sig["rsi14"]) <= 52.0
    assert sig["sl"] < sig["retestEntry"] < sig["beLevel"] < sig["tp2r"]

    # Bearish 4H macro regime MUST block the long signal cleanly
    res_blocked = scan_bos_only("ETH", bull_candles[:115], bar_minutes=60, h4_candles=h4_bear)
    assert not any(s["t"] == "krj" and s["side"] == "buy" for s in res_blocked["signals"])

