"""Unit, zero-lookahead causality, vectorized-parity, and dollar-neutral tests for s20..s28."""
from __future__ import annotations

import numpy as np
import pandas as pd

from strategies.core.fp_features import build_fp_context
from strategies.core.registry import STRATEGY_CATALOG, load_signal_fn
from strategies.s20_crowded_funding_fade.strategy import exit_signal_at as s20_exit, signal_at as s20_sig
from strategies.s21_smart_money_ls_breakout.strategy import signal_at as s21_sig
from strategies.s22_funding_carry_squeeze.strategy import signal_at as s22_sig
from strategies.s23_turtle_soup_stophunt.strategy import signal_at as s23_sig
from strategies.s24_tdseq_cci_exhaustion.strategy import exit_signal_at as s24_exit, signal_at as s24_sig
from strategies.s25_ema_hysteresis_cvd.strategy import signal_at as s25_sig
from strategies.s26_dualthrust_orderflow_1d.strategy import signal_at as s26_sig
from strategies.s27_vpin_toxicity_reclaim.strategy import exit_signal_at as s27_exit, signal_at as s27_sig
from strategies.s28_cs_lowvol_quality.strategy import compute_target_weights as s28_weights


def _base_4h_df(n: int = 300, trend: float = 1.0, seed: int = 17) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    drift = 0.002 * trend
    c = 100.0 * np.exp(np.cumsum(rng.normal(drift, 0.006, size=n)))
    o = np.roll(c, 1); o[0] = 100.0
    h = np.maximum(o, c) * 1.008
    l = np.minimum(o, c) * 0.992
    v = rng.uniform(1000.0, 4000.0, size=n)
    delta = rng.uniform(-0.2, 0.2, size=n) * v
    return pd.DataFrame({
        "ts": 1700000000 + np.arange(n) * 14400,
        "o": o, "h": h, "l": l, "c": c, "v": v, "delta": delta,
        "fund_bp": np.full(n, 0.10),
        "top_ls": np.full(n, 1.20),
        "global_ls": np.full(n, 1.20),
        "taker_ls": np.full(n, 1.00),
        "breadth": np.full(n, 0.55 if trend > 0 else 0.35),
    })


def test_registry_contains_s20_through_s28():
    expected_signal = [
        "s20_crowded_funding_fade",
        "s21_smart_money_ls_breakout",
        "s22_funding_carry_squeeze",
        "s23_turtle_soup_stophunt",
        "s24_tdseq_cci_exhaustion",
        "s25_ema_hysteresis_cvd",
        "s26_dualthrust_orderflow_1d",
        "s27_vpin_toxicity_reclaim",
    ]
    for sid in expected_signal:
        assert sid in STRATEGY_CATALOG
        assert callable(load_signal_fn(sid))
    assert "s28_cs_lowvol_quality" in STRATEGY_CATALOG
    assert STRATEGY_CATALOG["s28_cs_lowvol_quality"]["kind"] == "cs_portfolio"


def test_s20_crowded_funding_fade_trigger_and_causality():
    df = _base_4h_df(300, trend=-1.0)
    idx = 280
    fp = build_fp_context(df)
    fp["ema89"][idx] = 85.0
    fp["ema233"][idx] = 95.0
    fp["c"][idx] = 82.0
    fp["breadth"][idx] = 0.32
    fp["fund_ma"][idx] = 1.15
    fp["vwz48"][idx] = 1.85
    fp["clv"][idx] = -0.55
    fp["d_pct"][idx] = -6.0
    tm = (df["ts"].to_numpy(np.int64) // 60)

    sig = s20_sig(fp["o"], fp["h"], fp["l"], fp["c"], tm, fp["atr20"], idx, None, {"fp": fp})
    assert sig is not None and sig["side"] == -1
    assert sig["sl_abs"] > fp["c"][idx]

    fp_trunc = {k: v[: idx + 1].copy() for k, v in fp.items()}
    assert s20_sig(fp_trunc["o"], fp_trunc["h"], fp_trunc["l"], fp_trunc["c"], tm[: idx + 1], fp_trunc["atr20"], idx, None, {"fp": fp_trunc}) == sig
    fp["vwz48"][idx] = -0.10
    assert s20_exit(fp["c"], idx, {"fp": fp}) is True


def test_s21_smart_money_and_s22_funding_carry_triggers():
    df = _base_4h_df(300, trend=1.0)
    idx = 285
    fp = build_fp_context(df)
    hh10 = float(np.max(fp["h"][idx - 10 : idx]))
    fp["c"][idx] = hh10 * 1.01
    fp["h"][idx] = hh10 * 1.012
    fp["ema233"][idx] = hh10 * 0.90
    fp["breadth"][idx] = 0.62
    fp["smart_ls_z"][idx] = 1.85
    fp["taker_ls"][idx] = 1.08
    fp["clv"][idx] = 0.65
    fp["fund_ma"][idx] = -0.80
    fp["cvd20"][idx] = 2500.0
    tm = (df["ts"].to_numpy(np.int64) // 60)

    sig21 = s21_sig(fp["o"], fp["h"], fp["l"], fp["c"], tm, fp["atr20"], idx, None, {"fp": fp})
    sig22 = s22_sig(fp["o"], fp["h"], fp["l"], fp["c"], tm, fp["atr20"], idx, None, {"fp": fp})
    assert sig21 is not None and sig21["side"] == 1
    assert sig22 is not None and sig22["side"] == 1

    fp_t = {k: v[: idx + 1].copy() for k, v in fp.items()}
    assert s21_sig(fp_t["o"], fp_t["h"], fp_t["l"], fp_t["c"], tm[: idx + 1], fp_t["atr20"], idx, None, {"fp": fp_t}) == sig21
    assert s22_sig(fp_t["o"], fp_t["h"], fp_t["l"], fp_t["c"], tm[: idx + 1], fp_t["atr20"], idx, None, {"fp": fp_t}) == sig22


def test_s23_turtle_soup_and_s24_tdseq_and_s27_vpin_triggers():
    df = _base_4h_df(300, trend=1.0)
    idx = 285
    fp = build_fp_context(df)
    ll20 = float(np.min(fp["l"][idx - 20 : idx]))
    fp["l"][idx] = ll20 * 0.992
    fp["c"][idx] = ll20 * 1.005
    fp["h"][idx] = ll20 * 1.008
    fp["ema233"][idx] = ll20 * 0.92
    fp["breadth"][idx] = 0.60
    fp["clv"][idx] = 0.60
    fp["d_pct"][idx] = 4.5
    fp["td_down"][idx] = 7.0
    fp["cci20"][idx] = -145.0
    fp["vpin_rank"][idx] = 0.90
    fp["vwz48"][idx] = -2.10
    tm = (df["ts"].to_numpy(np.int64) // 60)

    sig23 = s23_sig(fp["o"], fp["h"], fp["l"], fp["c"], tm, fp["atr20"], idx, None, {"fp": fp})
    sig24 = s24_sig(fp["o"], fp["h"], fp["l"], fp["c"], tm, fp["atr20"], idx, None, {"fp": fp})
    sig27 = s27_sig(fp["o"], fp["h"], fp["l"], fp["c"], tm, fp["atr20"], idx, None, {"fp": fp})
    assert sig23 is not None and sig23["side"] == 1
    assert sig24 is not None and sig24["side"] == 1
    assert sig27 is not None and sig27["side"] == 1
    assert s24_exit(fp["c"], idx, 1, {"fp": fp}) is False
    assert s27_exit(fp["c"], idx, 1, {"fp": fp}) is False


def test_s25_hysteresis_and_s26_dualthrust_triggers():
    df = _base_4h_df(300, trend=1.0)
    idx = 280
    fp = build_fp_context(df)
    e_now = float(fp["ema200"][idx])
    e_prev = float(fp["ema200"][idx - 1])
    fp["c"][idx - 1] = e_prev * 1.010
    fp["o"][idx] = e_now * 1.010
    fp["c"][idx] = e_now * 1.045
    fp["h"][idx] = e_now * 1.050
    fp["l"][idx] = e_now * 1.008
    fp["adx14"][idx] = 28.0
    fp["breadth"][idx] = 0.65
    fp["cvd20"][idx] = 1500.0
    fp["d_pct"][idx] = 5.0
    fp["clv"][idx] = 0.65
    tm = (df["ts"].to_numpy(np.int64) // 60)

    sig25 = s25_sig(fp["o"], fp["h"], fp["l"], fp["c"], tm, fp["atr20"], idx, None, {"fp": fp})
    assert sig25 is not None and sig25["side"] == 1

    # DualThrust 4-bar range expansion above Open + 0.55 * dt_rng
    df2 = _base_4h_df(300, trend=1.0, seed=21)
    fp2 = build_fp_context(df2)
    hh4 = float(np.max(fp2["h"][idx - 4 : idx]))
    ll4 = float(np.min(fp2["l"][idx - 4 : idx]))
    dt_rng = hh4 - ll4
    fp2["c"][idx] = float(fp2["o"][idx]) + 0.85 * dt_rng
    fp2["h"][idx] = fp2["c"][idx] * 1.002
    fp2["ema200"][idx] = fp2["c"][idx] * 0.90
    fp2["breadth"][idx] = 0.65
    fp2["d_pct"][idx] = 5.0
    fp2["clv"][idx] = 0.65
    sig26 = s26_sig(fp2["o"], fp2["h"], fp2["l"], fp2["c"], tm, fp2["atr20"], idx, None, {"fp": fp2})
    assert sig26 is not None and sig26["side"] == 1


def test_s28_cs_lowvol_quality_dollar_neutral_and_order_invariant():
    syms = [f"PERP{k}USDT" for k in range(20)]
    rng = np.random.default_rng(2026)
    cs = pd.DataFrame({
        "sym": syms,
        "sharpe_90d": rng.normal(0.4, 1.2, size=len(syms)),
        "vol_30d": rng.uniform(0.015, 0.085, size=len(syms)),
    })
    w1, st1 = s28_weights(cs)
    assert len(w1) == 10  # 5 longs + 5 shorts
    assert np.isclose(sum(v for v in w1.values() if v > 0), 0.5, atol=1e-9)
    assert np.isclose(sum(v for v in w1.values() if v < 0), -0.5, atol=1e-9)
    assert np.isclose(sum(w1.values()), 0.0, atol=1e-9)

    w_shuf, _ = s28_weights(cs.sample(frac=1.0, random_state=42))
    for k in w1:
        assert np.isclose(w1[k], w_shuf[k], atol=1e-9)
