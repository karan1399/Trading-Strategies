"""Unit tests for research/sniper_quant_engine.py (offline deterministic verification)."""

import numpy as np
from research.sniper_quant_engine import (
    decompose_fx_factors,
    deflated_sharpe_ratio,
    eval_cost_stress_2x,
    garch11_forecast_vol,
    garman_klass_ewma_vol,
    hurst_vr,
    market_profile_and_swings,
    newey_west_hac_tstat,
    ou_halflife_hours,
    pca_and_euler_mrc,
    snap_sniper_levels,
    yang_zhang_vol,
)


def test_volatility_estimators_consistent_and_positive() -> None:
    rng = np.random.default_rng(123)
    rets = rng.normal(0.0, 0.0015, size=400)
    c = 100.0 * np.exp(np.cumsum(rets))
    o = np.concatenate([[100.0], c[:-1] * np.exp(rng.normal(0, 0.0005, size=399))])
    h = np.maximum(o, c) * (1.0 + np.abs(rng.normal(0, 0.001, size=400)))
    l = np.minimum(o, c) * (1.0 - np.abs(rng.normal(0, 0.001, size=400)))

    gk = garman_klass_ewma_vol(o, h, l, c)
    yz = yang_zhang_vol(o, h, l, c, window=96)
    garch = garch11_forecast_vol(rets, horizon_bars=4)

    assert np.all(np.isfinite(gk)) and gk[-1] > 0.0
    assert np.isfinite(yz) and yz > 0.0
    assert 0.0 < garch["persistence"] < 1.0
    assert garch["sigma_horizon_bar"] > 0.0


def test_statistical_inference_hac_and_dsr() -> None:
    rng = np.random.default_rng(7)
    strong_edge = rng.normal(0.45, 0.85, size=80)
    noise_edge = rng.normal(0.02, 1.0, size=20)

    t_s, p_s = newey_west_hac_tstat(strong_edge)
    t_n, p_n = newey_west_hac_tstat(noise_edge)
    assert t_s > 2.5 and p_s < 0.02
    assert abs(t_n) < 1.5 and p_n > 0.1

    dsr_s = deflated_sharpe_ratio(strong_edge, n_trials=48)
    dsr_n = deflated_sharpe_ratio(noise_edge, n_trials=48)
    assert dsr_s > 0.70
    assert dsr_n < 0.25


def test_market_profile_snap_and_cost_stress() -> None:
    n = 120
    x = np.linspace(0.0, 4.0 * np.pi, n)
    c = 100.0 + 0.35 * np.sin(x)
    h = c + 0.12
    l = c - 0.12
    v = np.ones(n) * 100.0
    profile, swings = market_profile_and_swings(h, l, c, v, lookback=100, bins=20)
    assert profile["val"] <= profile["poc"] <= profile["vah"]

    e, sl, tp, note = snap_sniper_levels(
        p0=100.0, direction=-1, raw_entry=100.12, raw_sl=100.55,
        rr_nom=2.35, spr=0.03, sig_m15=0.001, sig_h1=0.003,
        profile=profile, swings=swings,
    )
    assert sl > e > tp
    assert abs(tp - e) / abs(sl - e) >= 2.0

    fragile = eval_cost_stress_2x(0.05, 0.20, 2.10, spr=0.035, p_win=0.35, p_fill=0.95)
    clean = eval_cost_stress_2x(0.05, 0.50, 2.35, spr=0.02, p_win=0.42, p_fill=0.95)
    assert fragile["cost_fragile"] is True
    assert clean["cost_fragile"] is False


def test_currency_ledger_and_euler_mrc() -> None:
    items = [
        {"sym": "GBPCAD", "dir": -1, "cluster": "FX_EURGBP"},
        {"sym": "CHFJPY", "dir": -1, "cluster": "FX_JPY"},
        {"sym": "EURAUD", "dir": 1, "cluster": "FX_EURGBP"},
    ]
    w = np.array([4.0, 2.0, 5.0])
    ccy = decompose_fx_factors(items, w)
    assert ccy["EUR"] == 5.0
    assert ccy["GBP"] == -4.0
    assert ccy["CAD"] == 4.0
    assert ccy["CHF"] == -2.0
    assert ccy["JPY"] == 2.0
    assert ccy["AUD"] == -5.0

    cov = np.array([[1.0, 0.2, 0.0], [0.2, 1.0, 0.1], [0.0, 0.1, 1.5]])
    pca = pca_and_euler_mrc(cov, np.array([1.0, 1.0, 1.0]))
    assert abs(sum(pca["mrc_pct"]) - 100.0) < 1e-6
    assert 0.0 < pca["pc1_share"] <= 1.0
    assert 0.1 <= hurst_vr(np.random.default_rng(1).normal(0, 0.01, 200)) <= 0.9
    assert ou_halflife_hours(np.linspace(100, 101, 50), np.linspace(100, 100.8, 50)) > 0.0
