"""Tests for Hyperdash-parity Stops & Asset-Capped Liquidation Ladders + Domino Engine."""
from __future__ import annotations

import numpy as np
import pytest

from liquidation_terminal.server.inhouse_liq_engine import build_liq_heatmap, resolve_leverage_tiers
from liquidation_terminal.server.inhouse_stops_ladder import (
    apply_hold_moves_hysteresis,
    build_causal_structural_stops,
    build_unified_ladders_payload,
    compute_cumulative_ladder,
    detect_stop_liq_dominoes,
    evaluate_z2_domino_confluence,
    fetch_asset_max_leverage,
    quantize_ladder_bands,
)


def _sample_candles(n: int = 80, base: float = 3700.0) -> list[dict[str, float]]:
    candles = []
    px = base
    for i in range(n):
        wave = 18.0 * np.sin(i * 0.35) + (i * 0.25)
        o = base + wave
        c = o + (6.0 if i % 2 == 0 else -5.0)
        h = max(o, c) + 9.0
        l = min(o, c) - 9.0
        candles.append({
            "ts": 1_796_800_000 + i * 1800,
            "o": float(o),
            "h": float(h),
            "l": float(l),
            "c": float(c),
            "qvol": float(2_500_000.0 + (i % 5) * 400_000.0),
            "taker_buy_qvol": float(1_250_000.0),
        })
    return candles


def test_asset_max_leverage_caps_prevent_phantom_tiers() -> None:
    """XAU (25x) and NVDA (10x) must cap tiers; unset sym preserves legacy 100x specs."""
    base_tiers, base_cap = resolve_leverage_tiers(1, sym="", max_leverage=None)
    assert base_cap is None
    assert base_tiers[0][0] == 100

    assert fetch_asset_max_leverage("XAU", allow_network=False) == 25.0
    assert fetch_asset_max_leverage("NVDA", allow_network=False) == 10.0

    gold_tiers, gold_cap = resolve_leverage_tiers(1, sym="XAU", max_leverage=25.0)
    assert gold_cap == 25.0
    assert all(lv <= 25 for lv, _off, _w in gold_tiers)
    assert gold_tiers[0][0] == 25

    nvda_tiers, nvda_cap = resolve_leverage_tiers(1, sym="NVDA", max_leverage=10.0)
    assert nvda_cap == 10.0
    assert all(lv <= 10 for lv, _off, _w in nvda_tiers)

    kl = _sample_candles(40, base=3700.0)
    oi = {c["ts"]: 10_000.0 + idx * 450.0 for idx, c in enumerate(kl)}
    hm_gold = build_liq_heatmap(kl, oi, bar_minutes=30, model_id=1, sym="XAU", max_leverage=25.0)
    assert hm_gold["maxLeverage"] == 25.0
    # Nearest clusters above/below spot must not be hallucinated at +-0.15% (100x)
    above = hm_gold["keyLevels"]["above"]
    if above:
        assert min(abs(lv["distPct"]) for lv in above) >= 2.5


def test_causal_stops_swept_cleanup_and_zero_future_peek() -> None:
    """Swing stop pools must form causally without future lookahead and pop when swept."""
    kl = _sample_candles(50, base=3700.0)
    stops_prefix = build_causal_structural_stops(kl[:35], mark=kl[34]["c"], step_size=10.0)
    assert isinstance(stops_prefix, dict)

    # Create a clean unswept high at index 20, then sweep above it on last candle
    kl_sweep = _sample_candles(30, base=100.0)
    for k in kl_sweep:
        k["o"], k["h"], k["l"], k["c"] = 100.0, 102.0, 98.0, 100.0
    kl_sweep[10]["h"] = 115.0  # L=3/R=2 confirmed high around 115
    stops_before = build_causal_structural_stops(kl_sweep[:20], mark=100.0, step_size=1.0)
    assert any(b["maxPrice"] >= 114.0 and b["above"] > 0 for b in stops_before.values())

    kl_sweep[-1]["h"] = 120.0  # Sweep right through 115
    stops_after = build_causal_structural_stops(kl_sweep, mark=105.0, step_size=1.0)
    assert not any(114 <= slot <= 116 and b["above"] > 0 for slot, b in stops_after.items())


def test_quantize_cumulative_and_hold_moves_hysteresis() -> None:
    """Quantization, outward cumulative curves, and 10s holdMoves behave cleanly."""
    bands = [
        {"minPrice": 3600.0, "maxPrice": 3610.0, "below": 100_000.0, "above": 0.0, "belowCount": 2, "aboveCount": 0, "sources": ["test"]},
        {"minPrice": 3650.0, "maxPrice": 3660.0, "below": 250_000.0, "above": 50_000.0, "belowCount": 3, "aboveCount": 1, "sources": ["test"]},
        {"minPrice": 3710.0, "maxPrice": 3720.0, "below": 0.0, "above": 150_000.0, "belowCount": 0, "aboveCount": 2, "sources": ["test"]},
        {"minPrice": 3990.0, "maxPrice": 4000.0, "below": 0.0, "above": 1_000_000.0, "belowCount": 0, "aboveCount": 5, "sources": ["test"]},
    ]
    q_fine, step_f = quantize_ladder_bands(bands, mark=3715.0, granularity="fine")
    q_coarse, step_c = quantize_ladder_bands(bands, mark=3715.0, granularity="coarse")
    assert step_c > step_f

    cum_stops = compute_cumulative_ladder(q_fine, mark=3715.0, step_size=step_f, partition_around_mark=False)
    assert cum_stops["cumAbove"][-1] > cum_stops["cumAbove"][cum_stops["currentIndex"]] or len(cum_stops["levels"]) <= 2
    assert cum_stops["cumBelow"][0] >= cum_stops["cumBelow"][cum_stops["currentIndex"]]

    cum_liqs = compute_cumulative_ladder(q_fine, mark=3715.0, step_size=step_f, partition_around_mark=True)
    for row in cum_liqs["levels"]:
        if row["maxPrice"] <= 3715.0:
            assert row["aboveUsd"] == 0.0
        if row["minPrice"] >= 3715.0:
            assert row["belowUsd"] == 0.0

    # HoldMoves hysteresis holds a ±1-slot move for <10s and releases after 10s
    b1 = [
        {"minPrice": 99.0, "maxPrice": 100.0, "price": 99.5, "below": 0.0, "above": 500_000.0, "belowCount": 0, "aboveCount": 1, "sources": []},
        {"minPrice": 100.0, "maxPrice": 101.0, "price": 100.5, "below": 0.0, "above": 10_000.0, "belowCount": 0, "aboveCount": 1, "sources": []},
    ]
    b2 = [
        {"minPrice": 99.0, "maxPrice": 100.0, "price": 99.5, "below": 0.0, "above": 10_000.0, "belowCount": 0, "aboveCount": 1, "sources": []},
        {"minPrice": 100.0, "maxPrice": 101.0, "price": 100.5, "below": 0.0, "above": 500_000.0, "belowCount": 0, "aboveCount": 1, "sources": []},
    ]
    apply_hold_moves_hysteresis("test:hold:1", b1, 1.0, now_ms=1_000_000)
    held = apply_hold_moves_hysteresis("test:hold:1", b2, 1.0, now_ms=1_002_000)
    by_px = {round(r["price"], 1): r["above"] for r in held}
    assert by_px[99.5] > 400_000.0  # Held at origin within 10s window

    released = apply_hold_moves_hysteresis("test:hold:1", b2, 1.0, now_ms=1_015_000)
    by_px2 = {round(r["price"], 1): r["above"] for r in released}
    assert by_px2[100.5] >= 500_000.0


def test_unified_ladders_domino_detection_and_z2_sl_clearance() -> None:
    """Detect Stop->Liq Domino pairs and warn when Z2 SL sits inside an active cluster."""
    kl = _sample_candles(60, base=3700.0)
    whale_snap = {
        "orders": [
            {"sym": "XAU", "side": "buy", "price": 3990.0, "triggerPx": 3990.0, "usd": 11_200_000.0, "isTrigger": True, "displayName": "TestWhale", "orderType": "Stop Market"},
            {"sym": "XAU", "side": "sell", "price": 3640.0, "triggerPx": 3640.0, "usd": 4_500_000.0, "isTrigger": True, "displayName": "TestWhale", "orderType": "Stop Market"},
        ],
        "wallets": [
            {
                "displayName": "TestWhale",
                "positions": [
                    {"sym": "XAU", "side": "short", "liqPx": 4020.0, "usd": 16_000_000.0, "leverage": 20.0},
                    {"sym": "XAU", "side": "long", "liqPx": 3620.0, "usd": 8_000_000.0, "leverage": 20.0},
                ],
            }
        ],
    }
    mark = float(kl[-1]["c"])
    liq_y = np.array([3620.0, 4020.0], dtype=float)
    liq_tail = np.array([8_000_000.0, 16_000_000.0], dtype=float)
    payload = build_unified_ladders_payload(
        sym="XAU",
        candles=kl,
        liq_y=liq_y,
        liq_tail=liq_tail,
        granularity="fine",
        max_leverage=25.0,
        whale_snapshot=whale_snap,
        apply_hold=False,
    )
    assert payload["ok"] and payload["available"]
    assert payload["maxLeverage"] == 25.0
    assert len(payload["dominoes"]["above"]) >= 1
    assert any(3980.0 <= d["ignitionStopPx"] <= 4000.0 and d["liqWallPx"] >= 4010.0 for d in payload["dominoes"]["above"])

    # Short entry at 3970 with tight SL=4000 (right inside 3990 Buy Stop!) must flag INSIDE_CLUSTER
    trap_eval = evaluate_z2_domino_confluence("short", entry=3970.0, sl=4000.0, tp=3600.0, atr=15.0, ladders_payload=payload)
    assert trap_eval is not None and trap_eval["slStatus"] == "INSIDE_CLUSTER"

    # Short entry at 3910 with SL=3930 clears 3950/3990 clusters cleanly
    clear_eval = evaluate_z2_domino_confluence("short", entry=3910.0, sl=3930.0, tp=3600.0, atr=15.0, ladders_payload=payload)
    assert clear_eval is not None and clear_eval["slStatus"] == "CLEAR"
