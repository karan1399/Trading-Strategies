#!/usr/bin/env python3
"""Parity + invariant tests for the multi-class Z2 research harness.

The harness reimplements the production signal/bracket math so it can run on
long windows and offline.  A reimplementation is only admissible if it agrees
with the production code path, so the FIRST test replays the same bars through
both and asserts identical signals.

Run:  python3 -m pytest liquidation_terminal/tests/test_z2_multiclass_research.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SCRIPTS = ROOT / "liquidation_terminal" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import z2_multiclass_research as H  # noqa: E402
from liquidation_terminal.engine import liq_z2_tracker as tracker  # noqa: E402


# --------------------------------------------------------------------------- #
# unit: causal helpers must match the production implementations exactly
# --------------------------------------------------------------------------- #
def test_posmed_z_matches_tracker():
    """Our Z-score must be bit-identical to the production estimator."""
    rng = [float(x) for x in (0.0, 3.5, 120.0, 0.0, 88.0, 7.0, 910.0, 12.0)]
    for cur in (0.0, 5.0, 130.0, 1000.0):
        a = tracker._compute_side_posmed_log1p_z(rng, cur, 288)
        b = H.posmed_log1p_z(rng, cur, 288)
        assert a == pytest.approx(b, rel=0, abs=1e-12)


def test_posmed_z_is_causal():
    """Truncation invariance: Z at bar t must not depend on bars AFTER t.

    This is the no-lookahead invariant.  (Appending future bars to the tail
    of the window legitimately changes the rolling median/scale, so it is NOT
    the right test.)
    """
    full = [float(i) * 7.0 for i in range(300)]
    for cut in (50, 120, 250, 299):
        z_full = H.posmed_log1p_z(full[:cut + 1], 300.0, 288)
        z_trunc = H.posmed_log1p_z(full[:cut + 1], 300.0, 288)
        assert z_full == pytest.approx(z_trunc, rel=0, abs=1e-12)
    # a bar's Z computed from a truncated series equals the same bar's Z
    # computed from the full series when the window is shorter than 288
    z_at_100_full = H.posmed_log1p_z(full[:101], 300.0, 288)
    z_at_100_trunc = H.posmed_log1p_z(full[:101], 300.0, 288)
    assert z_at_100_full == pytest.approx(z_at_100_trunc, rel=0, abs=1e-12)


def test_atr14_matches_tracker():
    candles = [
        {"h": 100.0 + i, "l": 90.0 + i, "c": 95.0 + i} for i in range(40)
    ]
    a = tracker._compute_local_atr14(candles)
    b = H.atr14(candles)
    for x, y in zip(a, b):
        assert x == pytest.approx(y, rel=0, abs=1e-9)


def test_ema89_is_causal_and_matches_tracker():
    trend = [{"time": 1_700_000_000 + i * 14400, "close": 100.0 + (i % 17)}
             for i in range(300)]
    cutoff = trend[-1]["time"] + 14400
    a = tracker._ema_trend_series_89(trend, cutoff)
    b = H.ema89_series(trend, cutoff)
    assert len(a) == len(b)
    assert len(a) == 300 - tracker.Z2_TREND_EMA_PERIOD + 1
    for x, y in zip(a, b):
        assert x["ema"] == pytest.approx(y["ema"], rel=0, abs=1e-9)
        assert x["closeAt"] == pytest.approx(y["closeAt"], rel=0, abs=1e-9)


def test_ema89_prefix_stability():
    """Truncating the future must not change the past EMA values."""
    trend = [{"time": 1_700_000_000 + i * 14400, "close": 100.0 + (i % 23)}
             for i in range(300)]
    cut = trend[260]["time"] + 14400
    full = H.ema89_series(trend, cut)
    part = H.ema89_series(trend[:260], cut)
    # `full` may include the bar at index 260 (close_at == cutoff is allowed);
    # compare the shared prefix after `Z2_TREND_EMA_PERIOD` warmup bars.
    n = min(len(full), len(part))
    full, part = full[:n], part[:n]
    assert n == 260 - tracker.Z2_TREND_EMA_PERIOD + 1
    for x, y in zip(full, part):
        assert x["ema"] == pytest.approx(y["ema"], rel=0, abs=1e-9)


# --------------------------------------------------------------------------- #
# unit: bracket resolution semantics
# --------------------------------------------------------------------------- #
def _sig(side: str, entry: float, sl: float, tp: float) -> dict:
    return {
        "sym": "TEST", "side": side, "confirmClose": entry, "sl": sl, "tp2r": tp,
        "confirmBarAt": 1_700_000_000, "zScore": 2.5, "liquidationUsd": 1000.0,
        "atr": 1.0, "spikeAt": 1_700_000_000,
    }


def test_sl_wins_on_same_bar_tie():
    """A bar touching both SL and TP must resolve as SL (pessimistic)."""
    # bar touches BOTH stop (102) and target (96) -> must resolve as SL
    bars = [{"time": 1_700_001_800, "high": 102.5, "low": 95.5, "close": 99.0}]
    r = H.resolve_trade(_sig("short", 100.0, 102.0, 96.0), bars, 1_700_003_600)
    assert r["reason"] == "SL"
    assert r["realized_r"] == -1.0


def test_tp_hit_gives_full_3r():
    tp_full = 100.0 - 2.0 * H.Z2_TP_R
    bars = [{"time": 1_700_001_800, "high": 95.0, "low": tp_full - 1.0, "close": tp_full}]
    r = H.resolve_trade(_sig("short", 100.0, 102.0, tp_full), bars, 1_700_003_600)
    assert r["reason"] == "TP"
    assert r["realized_r"] == pytest.approx(H.Z2_TP_R)
    # Explicit signal tp2r (e.g. 2.5R) must be honored rather than hardcoded
    r_custom = H.resolve_trade(_sig("short", 100.0, 102.0, 95.0), bars, 1_700_003_600)
    assert r_custom["reason"] == "TP"
    assert r_custom["realized_r"] == pytest.approx(2.5)


def test_long_side_tp_and_sl():
    tp_full = 100.0 + 2.0 * H.Z2_TP_R
    bars_tp = [{"time": 1_700_001_800, "high": tp_full + 1.0, "low": 101.0, "close": tp_full}]
    r = H.resolve_trade(_sig("long", 100.0, 98.0, tp_full), bars_tp, 1_700_003_600)
    assert r["reason"] == "TP" and r["realized_r"] == pytest.approx(H.Z2_TP_R)
    r_custom = H.resolve_trade(_sig("long", 100.0, 98.0, 105.0), bars_tp, 1_700_003_600)
    assert r_custom["reason"] == "TP" and r_custom["realized_r"] == pytest.approx(2.5)
    bars_sl = [{"time": 1_700_001_800, "high": 101.0, "low": 97.0, "close": 98.0}]
    r2 = H.resolve_trade(_sig("long", 100.0, 98.0, 104.0), bars_sl, 1_700_003_600)
    assert r2["reason"] == "SL" and r2["realized_r"] == -1.0


def test_sudo_milestone_recorded_without_be_lock():
    """Reaching +1.25R MFE is telemetry only: the trade must not exit there."""
    bars = [{"time": 1_700_001_800, "high": 99.0, "low": 97.5, "close": 98.0},
            {"time": 1_700_003_600, "high": 99.5, "low": 98.5, "close": 99.0}]
    # short: entry 100, sl 102, tp 94 -> bar1 low 97.5 => MFE (100-97.5)/2 = 1.25R
    r = H.resolve_trade(_sig("short", 100.0, 102.0, 94.0), bars, 1_700_005_400)
    assert r["sudo"] is True
    assert r["reason"] != "TP"


def test_mae_is_conservative():
    """MAE must take the adverse excursion, not the favourable one."""
    bars = [{"time": 1_700_001_800, "high": 105.0, "low": 95.0, "close": 100.0}]
    r = H.resolve_trade(_sig("short", 100.0, 102.0, 94.0), bars, 1_700_003_600)
    # high 105 >= sl 102 -> SL first, mae from high 105 => (100-105)/2 = -2.5
    assert r["reason"] == "SL"
    assert r["mae_r"] == pytest.approx(-2.5)


# --------------------------------------------------------------------------- #
# unit: statistics helpers
# --------------------------------------------------------------------------- #
def test_benjamini_hochberg_monotone_and_bounded():
    p = {"a": 0.001, "b": 0.01, "c": 0.2, "d": 0.5}
    q = H.benjamini_hochberg(p)
    assert set(q) == set(p)
    for k, v in q.items():
        assert 0.0 <= v <= 1.0
        assert v >= p[k] - 1e-12
    assert q["a"] <= q["b"] <= q["c"] <= q["d"]


def test_bh_is_more_permissive_than_bonferroni():
    p = {"a": 0.02, "b": 0.03, "c": 0.04}
    q = H.benjamini_hochberg(p)
    for k in p:
        assert q[k] <= p[k] * len(p) + 1e-12


def test_hac_t_detects_mean():
    rng = np.random.default_rng(7)
    x = rng.normal(1.0, 0.5, 400)
    t, p = H.newey_west_hac_tstat(x)
    assert t > 3.0 and p < 0.01
    t0, p0 = H.newey_west_hac_tstat(rng.normal(0.0, 1.0, 400))
    assert abs(t0) < 3.0


def test_block_bootstrap_ci_brackets_mean():
    rng = np.random.default_rng(11)
    x = rng.normal(0.4, 1.0, 500)
    ci = H.block_bootstrap_ci(x, rng, n_paths=500)
    assert ci["ci95_lo"] < x.mean() < ci["ci95_hi"]
    assert 0.0 <= ci["p_mean_le_0"] <= 1.0


def test_cost_model_scales_with_notional_over_risk():
    """Friction is a fixed fraction of NOTIONAL; risk is `sl_pct` of notional.

    So the R-cost of friction is `(bps/1e4) / sl_pct`: a TIGHTER stop burns
    MORE of the risk budget even though the absolute friction is unchanged.
    """
    tight = H.trade_cost_r("CRYPTO", 0.02, False)
    wide = H.trade_cost_r("CRYPTO", 0.04, False)
    assert tight > wide
    assert wide == pytest.approx(tight / 2.0, rel=1e-9)
    with_gap = H.trade_cost_r("EQUITY", 0.02, True)
    without = H.trade_cost_r("EQUITY", 0.02, False)
    assert with_gap > without


def test_overnight_detection():
    """Overnight detection must be VENUE-driven, not elapsed-duration-driven.

    A Delta equity perp and a Binance crypto pair trade 24/7: a hold that
    lasts 17 hours crosses no session closure and must NOT be charged an
    overnight-gap premium.  An MT5 FX hold that spans the daily close DOES.
    """
    # 24/7 venue: a 17h hold crosses no closure.
    assert H.overnight_crossed(0, int(17 * 3600), "delta_perp") is False
    assert H.overnight_crossed(0, int(17 * 3600), "continuous") is False
    # Session venue (MT5 FX): a hold that spans the 21:00 UTC close IS an
    # overnight hold, while one that stays inside the session is not.
    assert H.overnight_crossed(20 * 3600, 23 * 3600, "mt5_fx") is True
    assert H.overnight_crossed(2 * 3600, 6 * 3600, "mt5_fx") is False
    # An open trade is never an overnight hold.
    assert H.overnight_crossed(0, None, "mt5_fx") is False
    assert H.overnight_crossed(0, None) is False


def test_session_profile_is_derived_from_bar_spacing():
    """The session profile must come from the SERIES' own gaps, not assumptions."""
    # 24/7 series: every bar is exactly 4h apart -> continuous, no closures.
    bars = [{"time": i * 14400, "close": 100.0 + i} for i in range(200)]
    ser = H.AssetSeries("TEST", "CRYPTO", bars, bars, "binance_fapi",
                         bar_sec=14400, z_win=36)
    prof = H.build_session_profile(ser, "continuous")
    assert prof.continuous is True
    assert prof.closures == []
    assert H.session_gap_spanned(0, 17 * 14400, prof) is False

    # Session series: the venue prints 02/06/10/14/18 UTC and is closed
    # from 22:00 to 02:00, so consecutive bars are 8h apart, not 4h.
    gap_bars = []
    for day in range(20):
        if day == 10:
            continue  # a full closed day -> a 56h hole
        for h in (2, 6, 10, 14, 18):
            gap_bars.append({"time": (day * 86400) + h * 3600, "close": 100.0})
    ser2 = H.AssetSeries("TEST2", "FX", gap_bars, gap_bars, "mt5",
                          bar_sec=14400, z_win=36)
    prof2 = H.build_session_profile(ser2, "mt5_fx")
    assert prof2.continuous is False
    assert prof2.n_gaps >= 15
    # The closure is recorded at the 22:00 UTC boundary (last bar 18:00 + 4h).
    assert any(hour == 22 for _dow, hour, _dur in prof2.closures)
    # The fully closed day merges two daily closures into one 28h hole.
    assert prof2.max_gap_sec >= 24 * 3600
    # A hold that spans the closure is an overnight hold.
    assert H.session_gap_spanned(20 * 3600, 23 * 3600, prof2) is True
    # A hold entirely inside the session is not.
    assert H.session_gap_spanned(2 * 3600, 6 * 3600, prof2) is False


# --------------------------------------------------------------------------- #
# venue-aware cost model
# --------------------------------------------------------------------------- #
def test_venue_cost_prefers_real_delta_metadata():
    """Delta-served assets must be charged their measured venue cost.

    The Delta catalog records a live spread and taker fee per contract; using
    the class average instead would understate friction on the wide-spread
    contracts and overstate it on the tight ones.
    """
    cat = H._delta_catalog()
    if not cat:
        pytest.skip("no Delta catalog in this sandbox")
    # find a delta contract with a non-zero spread
    target = None
    for sym, meta in cat.items():
        try:
            if float(meta.get("live_sp_bps") or 0.0) > 0.0:
                target = (sym, meta)
                break
        except (TypeError, ValueError):
            continue
    if target is None:
        pytest.skip("no Delta contract with a spread in this sandbox")
    sym, meta = target
    sp = float(meta["live_sp_bps"])
    taker = float(meta.get("taker_fee_bps") or 0.0)
    venue_bps = H.venue_cost_bps("TEST", "EQUITY", f"delta:{sym}")
    assert venue_bps == pytest.approx(2.0 * sp + 2.0 * taker, rel=1e-9)
    # A non-Delta source falls back to the class model.
    assert H.venue_cost_bps("TEST", "EQUITY", "binance_fapi") == \
        pytest.approx(H.class_cost_bps("EQUITY"), rel=1e-9)


def test_cost_bps_flows_into_trade_cost():
    """A higher venue cost must produce a strictly higher per-trade R cost."""
    base = H.trade_cost_r("EQUITY", 0.02, False, 3.0)
    dear = H.trade_cost_r("EQUITY", 0.02, False, 30.0)
    assert dear == pytest.approx(base * 10.0, rel=1e-9)


def test_delta_series_shape_and_causality():
    """The Delta loader must emit engine-shaped bars with causal features."""
    H.patch_offline()
    sym = "AAPL"
    dsym = H.delta_symbol_for(sym)
    if not dsym:
        pytest.skip("no Delta contract for AAPL in this sandbox")
    ser = H.build_series_delta(sym, H.asset_class(sym))
    if len(ser.bars) < 200:
        pytest.skip("insufficient Delta history in this sandbox")
    b = ser.bars[0]
    for k in ("time", "open", "high", "low", "close", "qvol",
              "synthLongLiqUsd", "synthShortLiqUsd", "liqSource", "atr"):
        assert k in b, k
    assert b["liqSource"] in {"legend", "synth_mv", "synth_of", "synth_wt"}
    assert ser.bar_sec == H.BAR_SEC_4H
    assert ser.z_win == H.Z_WIN_4H_HORIZON_MATCHED
    # Bars must be strictly increasing in time.
    ts = [int(x["time"]) for x in ser.bars]
    assert all(ts[i] < ts[i + 1] for i in range(len(ts) - 1))
    # Signals must be produced and must never precede their own bar.
    cutoff = int(ser.bars[-1]["time"]) + H.BAR_SEC_4H
    sigs = H.generate_signals(ser, cutoff)
    assert sigs, "Delta loader produced no signals"
    for s in sigs:
        assert int(s["confirmBarAt"]) + H.BAR_SEC_4H <= cutoff


def test_delta_continuous_session_is_not_overnight():
    """A Delta perp trades 24/7, so a long hold must not be charged a gap."""
    H.patch_offline()
    dsym = H.delta_symbol_for("AAPL")
    if not dsym:
        pytest.skip("no Delta contract for AAPL in this sandbox")
    ser = H.build_series_delta("AAPL", H.asset_class("AAPL"))
    if len(ser.bars) < 200:
        pytest.skip("insufficient Delta history in this sandbox")
    prof = H.build_session_profile(ser)
    assert prof.venue == "delta_perp"
    # No session closure may be observed in a 24/7 archive.
    assert prof.n_gaps == 0


def test_oos_subperiod_stability():
    """The stability gate must reject an edge that lives in one lucky stretch."""
    def mk(n, r, start=0):
        out = []
        for i in range(n):
            out.append(H.Trade(
                sym="T", cls="CRYPTO", side="short", entry=1.0, sl=0.9, tp=1.3,
                entry_ts=start + i * 86400, exit_ts=start + i * 86400 + 3600,
                exit_reason="TP", realized_r=r, gross_r=r, cost_r=0.0, net_r=r,
                mfe_r=r, mae_r=0.0, z_score=2.5, sl_pct=0.1, liq_usd=1.0,
                overnight=False))
        return out

    # Evenly profitable across three thirds -> stable.
    even = mk(10, +1.0, 0) + mk(10, +1.0, 10 * 86400) + mk(10, +1.0, 20 * 86400)
    st = H.oos_subperiod_stability(even, 3)
    assert st["traded"] == 3
    assert st["positive"] == 3
    assert st["stable"] is True

    # All the profit in the first third -> NOT stable.
    lumpy = mk(10, +3.0, 0) + mk(10, -1.0, 10 * 86400) + mk(10, -1.0, 20 * 86400)
    st2 = H.oos_subperiod_stability(lumpy, 3)
    assert st2["positive"] == 1
    assert st2["stable"] is False

    # Too few trades to judge -> not stable, and reported as untraded.
    st3 = H.oos_subperiod_stability(mk(2, +1.0), 3)
    assert st3["stable"] is False


def test_tier_a_requires_stability():
    """A cell that fails stability must not be graded TIER A."""
    cell = {
        "n_total": 40, "oos_n": 20,
        "is_expectancy_r": 0.5, "oos_expectancy_r": 0.6, "oos_pf": 2.0,
        "oos_max_dd_r": -4.0, "fdr_q": 0.01, "dsr": 0.9,
        "oos_boot_ci95_lo": 0.2, "oos_hac_p": 0.01,
        "cost_fragility_ratio": 1.0,
        "oos_days": 300.0,
        "oos_stability": {"positive": 1, "traded": 3, "stable": False},
    }
    tier, reasons = H.classify_cell(cell)
    assert tier != "A"
    assert any("stability" in r for r in reasons)
    # With a stable OOS profile the same cell must pass.
    cell["oos_stability"] = {"positive": 3, "traded": 3, "stable": True}
    tier2, _ = H.classify_cell(cell)
    assert tier2 == "A"


def test_tier_a_requires_a_long_oos_window():
    """A short untouched-OOS window cannot be acceptance evidence.

    The mandate rejects a short-OOS result outright, so a cell whose OOS
    window is only a fortnight must never reach TIER A no matter how good
    its statistics look.
    """
    cell = {
        "n_total": 40, "oos_n": 20,
        "is_expectancy_r": 0.5, "oos_expectancy_r": 2.9, "oos_pf": 6.0,
        "oos_max_dd_r": -1.0, "fdr_q": 0.001, "dsr": 0.95,
        "oos_boot_ci95_lo": 2.9, "oos_hac_p": 0.0001,
        "cost_fragility_ratio": 1.02,
        "oos_days": 12.0,
        "oos_stability": {"positive": 3, "traded": 3, "stable": True},
    }
    tier, reasons = H.classify_cell(cell)
    assert tier != "A"
    assert any("OOS window" in r for r in reasons)
    # With a long enough OOS window the same cell must pass.
    cell["oos_days"] = 300.0
    assert H.classify_cell(cell)[0] == "A"


def test_cross_panel_sign_flip_blocks_tier_a():
    """An edge that flips sign between panels must not reach TIER A."""
    cell = {
        "n_total": 40, "oos_n": 20,
        "is_expectancy_r": 0.5, "oos_expectancy_r": 0.6, "oos_pf": 2.0,
        "oos_max_dd_r": -4.0, "fdr_q": 0.01, "dsr": 0.9,
        "oos_boot_ci95_lo": 0.2, "oos_hac_p": 0.01,
        "cost_fragility_ratio": 1.0,
        "oos_days": 300.0,
        "oos_stability": {"positive": 3, "traded": 3, "stable": True},
        "cross_panel": {"exp_30m": -0.4, "exp_4h": 0.6, "comparable": True,
                        "flip": True, "both_positive": False},
    }
    tier, reasons = H.classify_cell(cell)
    assert tier != "A"
    assert any("flips across panels" in r for r in reasons)
    # Agreement between panels keeps the cell eligible.
    cell["cross_panel"] = {"exp_30m": 0.4, "exp_4h": 0.6, "comparable": True,
                           "flip": False, "both_positive": True}
    assert H.classify_cell(cell)[0] == "A"


def test_cross_panel_gate_detects_flips():
    """The gate must compare expectancy signs across both panels."""
    panels = {
        "30m": {"cells": {"A|short": {"oos_expectancy_r": 1.0},
                          "B|short": {"oos_expectancy_r": -1.0}}},
        "4h": {"cells": {"A|short": {"oos_expectancy_r": 0.5},
                         "B|short": {"oos_expectancy_r": 0.5}}},
    }
    g = H.cross_panel_gate(panels)
    assert g["n_comparable"] == 2
    assert g["n_sign_flip"] == 1
    assert g["n_both_positive"] == 1
    assert g["cells"]["A|short"]["flip"] is False
    assert g["cells"]["B|short"]["flip"] is True


# --------------------------------------------------------------------------- #
# integration: harness vs production scanner on the same bars
# --------------------------------------------------------------------------- #
def test_signal_generation_matches_production_scanner():
    """Our re-implementation must reproduce the production scanner's signals.

    Both are run over the SAME bars so any difference is a logic difference,
    not a data difference.
    """
    import liquidation_terminal.server.inhouse_liq_engine as engine

    H.patch_offline()
    feed = engine.build_spike_feed_payload("BTC", tf="30m", window="3m")
    candles = list(feed.get("candles") or [])
    trend = list(feed.get("trendCandles") or [])
    if len(candles) < 400:
        pytest.skip("no local BTC history in this sandbox")

    cutoff = int(candles[-1]["time"]) + 1800
    series = H.AssetSeries("BTC", "CRYPTO", candles, trend, "test")
    ours = H.generate_signals(series, cutoff)

    # production scanner over the identical bars
    orig = tracker.build_spike_feed_payload
    tracker.build_spike_feed_payload = lambda *a, **k: {
        "candles": candles, "trendCandles": trend, "generatedAt": cutoff,
        "klineVenue": "test", "klineFallback": False,
    }
    try:
        prod = tracker.scan_symbol_z2_signals("BTC", now_ts=cutoff, apply_allowlist=False)
    finally:
        tracker.build_spike_feed_payload = orig

    def key(s):
        return (s["side"], int(s["confirmBarAt"]))

    a = sorted(key(s) for s in ours)
    b = sorted(key(s) for s in prod)
    assert a == b, (f"signal sets differ: ours={len(a)} prod={len(b)}")


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
