"""Regression & Point-in-Time (PIT) integrity tests for FX research & positioning tools."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from research.fx_model_lab import _lookup_series_pit, load_pit_cot, load_pit_rates


def test_pit_cot_units_and_4d_lag() -> None:
    cot = load_pit_cot()
    assert {"EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD"}.issubset(cot.keys())
    for ccy, df in cot.items():
        pts = df["pub_ts"].to_numpy(dtype=np.int64)
        assert pts.min() > 1_400_000_000, f"{ccy} pub_ts too small (datetime unit bug?): {pts.min()}"
        assert pts.max() < 2_000_000_000, f"{ccy} pub_ts too large: {pts.max()}"
        assert np.all(np.diff(pts) >= 0), f"{ccy} pub_ts not monotonic"
        # Verify publication date is strictly report_date + 4 days
        rd = pd.to_datetime(df["report_date"], utc=True)
        pd_ = pd.to_datetime(df["pub_ts"], unit="s", utc=True)
        deltas = (pd_ - rd).dt.total_seconds()
        assert np.all(deltas >= 4 * 86400), f"{ccy} COT lag < 4d!"


def test_pit_rates_units_and_all_g8() -> None:
    rates = load_pit_rates()
    assert set(rates.keys()) == {"USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD"}
    for ccy, df in rates.items():
        pts = df["pub_ts"].to_numpy(dtype=np.int64)
        assert pts.min() > 1_400_000_000, f"{ccy} rate pub_ts too small: {pts.min()}"
        assert pts.max() < 2_000_000_000, f"{ccy} rate pub_ts too large: {pts.max()}"
        assert len(df) >= 100, f"{ccy} rate history unexpectedly short: {len(df)}"


def test_lookup_series_pit_no_lookahead() -> None:
    pit = pd.DataFrame({
        "pub_ts": np.array([1_700_000_000, 1_700_604_800], dtype=np.int64),
        "val": np.array([1.0, 99.0], dtype=np.float64),
    })
    query_ts = np.array([1_699_999_999, 1_700_000_000, 1_700_604_799, 1_700_604_800], dtype=np.int64)
    got = _lookup_series_pit(query_ts, pit, "val")
    assert list(got) == [0.0, 1.0, 1.0, 99.0]


def test_shadow_scanner_polarity_and_swap_block() -> None:
    from scripts.fx_cot_am_shadow_scanner import evaluate_pair_signal

    # Construct 50 closed D1 bars ending 10 days ago, breaking above 20d high on bar -1
    base_ts = int(pd.Timestamp("2025-01-01", tz="UTC").timestamp())
    ts = [base_ts + i * 86400 for i in range(50)]
    closes = [1.0000] * 49 + [1.0150]
    highs = [1.0050] * 49 + [1.0160]
    lows = [0.9950] * 49 + [1.0000]
    df = pd.DataFrame({"time": ts, "open": closes, "high": highs, "low": lows, "close": closes})
    cot_map = {
        "EUR": pd.DataFrame({
            "pub_ts": np.array([base_ts], dtype=np.int64),
            "report_date": ["2024-12-24"],
            "am_z52": [1.50],
        })
    }
    # Low swap -> SHADOW_SHORT (fade breakout against crowded AM longs)
    ok = evaluate_pair_signal("EURUSD", df, cot_map, swap_long_pts=-1.0, swap_short_pts=-1.0, spread_pips=0.5)
    assert ok["state"] == "SHADOW_SHORT" and ok["signal"] == "SHORT" and ok["sl_px"] > ok["close"] > ok["tp_px"]
    # Brutal negative short swap -> BLOCKED_SWAP
    blk = evaluate_pair_signal("EURUSD", df, cot_map, swap_long_pts=-1.0, swap_short_pts=-50.0, spread_pips=0.5)
    assert blk["state"] == "BLOCKED_SWAP" and blk["signal"] == "SHORT"
    # Neutral AM Z -> IDLE
    cot_flat = {"EUR": pd.DataFrame({"pub_ts": np.array([base_ts], dtype=np.int64), "report_date": ["2024-12-24"], "am_z52": [0.10]})}
    idl = evaluate_pair_signal("EURUSD", df, cot_flat, swap_long_pts=-1.0, swap_short_pts=-1.0, spread_pips=0.5)
    assert idl["state"] == "IDLE" and idl["signal"] is None
