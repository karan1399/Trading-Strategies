"""Comprehensive tests for $100K+ threshold gating, Forex real-data adapter & Institutional Quant models."""

from __future__ import annotations

import math
from typing import Any, Dict, List
from unittest.mock import patch

import numpy as np
import pytest

from liquidation_terminal.server import inhouse_fx_engine as fx_eng
from liquidation_terminal.server import inhouse_quant_models as qm
from liquidation_terminal.server.inhouse_liq_engine import (
    fetch_live_gex_levels,
    fetch_live_liq_tape,
)
from liquidation_terminal.server.inhouse_whale_tracker import resolve_hl_coin


def _make_fx_candles(n: int = 120, base_px: float = 1.0850, step: float = 0.0004, mean_revert: bool = False) -> List[Dict[str, float]]:
    rng = np.random.default_rng(42)
    candles: List[Dict[str, float]] = []
    px = base_px
    t0 = 1_760_000_000
    for i in range(n):
        ts = t0 + i * 900
        if mean_revert:
            # Stationary Ornstein-Uhlenbeck oscillation around base_px
            shock = (base_px - px) * 0.35 + float(rng.normal(0.0, step))
        else:
            shock = float(rng.normal(step * 0.25, step))
        o = px
        c = max(0.5, o + shock)
        h = max(o, c) + abs(float(rng.normal(0.0, step * 0.6)))
        l = min(o, c) - abs(float(rng.normal(0.0, step * 0.6)))
        qvol = 120_000.0 + float(rng.uniform(10_000.0, 90_000.0))
        clv = ((c - l) - (h - c)) / max(h - l, 1e-9)
        tb = qvol * min(0.85, max(0.15, 0.5 + 0.25 * clv))
        candles.append({
            "ts": ts,
            "o": round(o, 5),
            "h": round(h, 5),
            "l": round(l, 5),
            "c": round(c, 5),
            "vol_base": 500.0 + i,
            "qvol": qvol,
            "taker_buy_qvol": tb,
        })
        px = c
    return candles


def test_fx_symbol_normalization_and_honest_gex_na() -> None:
    """Verify FX ticker aliases map accurately and crypto assets remain separate; GEX is honestly N/A."""
    assert fx_eng.normalize_fx_symbol("EUR") == "EURUSD"
    assert fx_eng.normalize_fx_symbol("6E") == "EURUSD"
    assert fx_eng.normalize_fx_symbol("eurusd.pi") == "EURUSD"
    assert fx_eng.normalize_fx_symbol("EURUSDUSDT") == "EURUSD"
    assert fx_eng.normalize_fx_symbol("jpy") == "USDJPY"
    assert fx_eng.normalize_fx_symbol("GBPJPY") == "GBPJPY"
    assert fx_eng.normalize_fx_symbol("BTC") == ""
    assert fx_eng.normalize_fx_symbol("XAU") == ""
    assert fx_eng.is_fx_symbol("EURUSD") is True
    assert fx_eng.is_fx_symbol("BTC") is False

    # Hyperliquid HIP-3 FX coin mapping
    assert resolve_hl_coin("EURUSD") == ("xyz:EUR", "xyz")
    assert resolve_hl_coin("USDJPY") == ("xyz:JPY", "xyz")
    assert resolve_hl_coin("GBPUSD") == ("xyz:GBP", "xyz")

    # Honest GEX N/A for FX
    gex = fetch_live_gex_levels("EURUSD")
    assert gex["available"] is False
    assert "N/A" in gex["reason"]
    assert gex["levels"] == []


def test_liq_tape_strict_min_usd_filter_before_slice() -> None:
    """
    When min_usd=100000 is requested and recent prints contain dozens of $5K-$80K liqs
    plus older $120K-$350K liqs, the filter MUST run BEFORE max_rows slicing and leak ZERO <$100K rows.
    """
    now_ms = 1_760_100_000_000
    # Gate returns 60 fresh tiny fills (<$80K) + 2 slightly older >=$100K fills
    gate_rows = []
    for k in range(60):
        gate_rows.append({
            "contract": "BTC_USDT",
            "fill_price": "100000",
            "order_size": "-5000",  # qty = 0.5 BTC = $50K
            "time": (now_ms // 1000) - k,
        })
    gate_rows.append({
        "contract": "ETH_USDT",
        "fill_price": "3000",
        "order_size": "5000",  # 50 ETH = $150K
        "time": (now_ms // 1000) - 200,
    })
    gate_rows.append({
        "contract": "SOL_USDT",
        "fill_price": "200",
        "order_size": "-1250",  # 1250 SOL = $250K
        "time": (now_ms // 1000) - 250,
    })

    def fake_http(url: str, ttl_s: float = 5.0, timeout: float = 3.0) -> Any:
        if "gateio.ws" in url:
            return gate_rows
        return []

    def fake_cg(url: str, ttl_s: float = 4.0) -> Any:
        if "Binance" in url:
            return {
                "list": [
                    {"symbol": "BTCUSDT", "turnoverTime": now_ms - 500, "price": "100000", "volUsd": "45000", "side": 1},
                    {"symbol": "BTCUSDT", "turnoverTime": now_ms - 300000, "price": "100000", "volUsd": "185000", "side": 2},
                ]
            }
        return {"list": []}

    with patch("liquidation_terminal.server.inhouse_liq_engine._get_okx_swap_ctvals", return_value={}), patch(
        "liquidation_terminal.server.inhouse_liq_engine._get_gate_quanto_multipliers",
        return_value={"BTC_USDT": 0.0001, "ETH_USDT": 0.01, "SOL_USDT": 1.0},
    ), patch("liquidation_terminal.server.inhouse_liq_engine._http_get_json", side_effect=fake_http), patch(
        "liquidation_terminal.server.inhouse_liq_engine._cg_fetch_decrypted", side_effect=fake_cg
    ):
        res = fetch_live_liq_tape(sym="ALL", limit=20, min_usd=100_000.0)

    assert res["ok"] is True
    assert res["minUsd"] == pytest.approx(100_000.0)
    assert res["count"] == 3
    assert all(ev["usd"] >= 100_000.0 for ev in res["events"])
    assert res["longUsd"] == pytest.approx(250_000.0)
    assert res["shortUsd"] == pytest.approx(150_000.0 + 185_000.0)

    # OTC Spot FX must return clean unsupported metadata and 0 events
    fx_res = fetch_live_liq_tape(sym="EURUSD", min_usd=100_000.0)
    assert fx_res["ok"] is True
    assert fx_res["supported"] is False
    assert fx_res["events"] == []


def test_hl_fx_oi_usd_multiplication_and_kraken_drift_guard() -> None:
    """HL JPY openInterest (contracts/coin * markPx) -> USD; stale Kraken pair >50bps away is rejected."""
    fx_eng._FX_CACHE.clear()
    hl_meta = [
        {"universe": [{"name": "xyz:JPY", "szDecimals": 2}, {"name": "xyz:EUR", "szDecimals": 2}]},
        [
            {"markPx": "160.50", "openInterest": "200000", "dayNtlVlm": "4100000", "funding": "0.0000125", "midPx": "160.51"},
            {"markPx": "1.0850", "openInterest": "30000000", "dayNtlVlm": "7000000", "funding": "0.0000100", "midPx": "1.0850"},
        ],
    ]

    with patch("liquidation_terminal.server.inhouse_fx_engine._http_get_json", return_value=hl_meta):
        ctx_jpy = fx_eng.fetch_hl_fx_context("xyz:JPY")
        ctx_eur = fx_eng.fetch_hl_fx_context("xyz:EUR")

    assert ctx_jpy is not None
    assert ctx_jpy["oiUsd"] == pytest.approx(200_000.0 * 160.50, rel=1e-4)
    assert ctx_eur is not None
    assert ctx_eur["oiUsd"] == pytest.approx(30_000_000.0 * 1.0850, rel=1e-4)

    # Kraken drift guard: MT5 USDJPY is 160.50, Kraken returns stale 163.90 (>2% away) -> rejected!
    mt5_snap = {"ok": True, "mid": 160.50, "bid": 160.49, "ask": 160.51, "mt5Symbol": "USDJPY.pi"}
    stale_kraken_depth = {"result": {"ZUSDZJPY": {"bids": [["163.80", "100000", 1760000000]], "asks": [["163.95", "100000", 1760000000]]}}}
    stale_kraken_trades = {"result": {"ZUSDZJPY": [["163.90", "50000", 1760000000, "b", "m", ""]], "last": "1"}}

    def fake_krk_http(url: str, ttl_s: float = 2.0, post_body: Any = None) -> Any:
        if "Depth" in url:
            return stale_kraken_depth
        if "Trades" in url:
            return stale_kraken_trades
        return {}

    fx_eng._FX_CACHE.clear()
    with patch("liquidation_terminal.server.inhouse_fx_engine.fetch_mt5_fx_snapshot", return_value=mt5_snap), patch(
        "liquidation_terminal.server.inhouse_fx_engine._http_get_json", side_effect=fake_krk_http
    ):
        mdata = fx_eng.fetch_fx_venue_market_data("USDJPY", need_trades=True, need_depth=True)

    assert mdata["rawBooks"]["kraken"]["buy"] == []
    assert mdata["rawBooks"]["kraken"]["sell"] == []
    assert mdata["venueTrades"]["kraken"] == []


def test_fx_structural_liq_heatmap_causal_sweep_and_precision() -> None:
    """FX structural heatmap produces valid causal pools, rounds EURUSD to 5 decimals, and clears swept rows."""
    candles = _make_fx_candles(100, base_px=1.0850, step=0.0005)
    # Force an explicit large sweep bar at the very end spanning [1.078, 1.092]
    candles[-1]["l"] = min(c["l"] for c in candles[:-1]) - 0.001
    candles[-1]["h"] = max(c["h"] for c in candles[:-1]) + 0.001

    fx_eng._FX_CACHE.clear()
    with patch("liquidation_terminal.server.inhouse_fx_engine.fetch_hl_fx_context", return_value=None), patch(
        "liquidation_terminal.server.inhouse_fx_engine.fetch_fx_venue_market_data",
        return_value={"rawBooks": {"kraken": {"buy": [], "sell": []}, "hyperliquid": {"buy": [], "sell": []}, "mt5": {"buy": [], "sell": []}}, "venueTrades": {}, "depthMaps": {}, "binStep": 0.0002, "midPrice": 1.085, "isFx": True, "sources": ["mt5"]},
    ):
        hm = fx_eng.build_fx_liq_heatmap("EURUSD", candles, bar_minutes=15, model_id=1, mode="coin")

    assert hm["marketMode"] == "FX_STRUCTURAL_LIQ"
    assert hm["rows"] >= 85
    assert hm["cols"] == len(candles)
    assert hm["overview"]["total"] >= 0.0
    # Final sweeping candle cleared prior structural levels within its [l, h]
    assert (hm["_swept_long"][-1] + hm["_swept_short"][-1]) > 0.0
    for grp in ("above", "below"):
        for lv in hm["keyLevels"][grp]:
            # Check 5-decimal precision
            assert round(lv["price"], 5) == pytest.approx(lv["price"], abs=1e-9)


def test_quant_models_equations_and_double_barrier_reproducibility() -> None:
    """Verify Hurst, VR(q), OU half-life, GK, GJR-GARCH, AS quote offset, VPIN, and deterministic barrier EV."""
    mr_candles = _make_fx_candles(180, base_px=1.0900, step=0.0006, mean_revert=True)
    mr_closes = np.array([c["c"] for c in mr_candles], dtype=np.float64)

    vol = qm.compute_volatility_suite(mr_candles, bar_minutes=15, trading_days_year=252.0)
    assert vol["sigmaGkBarPct"] > 0.0
    assert vol["gjrGarchBarPct"] > 0.0
    assert 0.0 <= vol["atrPercentile60"] <= 100.0

    hurst = qm.compute_hurst_rs(mr_closes)
    assert hurst is not None and 0.05 <= hurst <= 0.95
    vr4, vr4_z = qm.compute_variance_ratio(mr_closes, q=4)
    assert vr4 is not None and vr4_z is not None
    ou = qm.compute_ou_half_life(mr_closes, bar_minutes=15)
    assert ou["stationary"] is True
    assert ou["halfLifeBars"] is not None and ou["halfLifeBars"] > 0.0

    micro = qm.compute_microstructure_metrics(
        mr_candles,
        last_px=float(mr_closes[-1]),
        eff_bar_vol=vol["effBarVolPct"] / 100.0,
        spread_bps=0.8,
        depth_imbalance_pct=15.0,
        decimals=5,
    )
    as_q = micro["avellanedaStoikov"]
    assert as_q["optimalPassiveBid"] < as_q["optimalPassiveAsk"]
    assert 0.0 <= micro["vpinToxicity"] <= 1.0

    log_ret = np.diff(np.log(mr_closes))
    c1 = qm.evaluate_barrier_candidate(
        side="long",
        spot=1.0900,
        entry=1.0890,
        sl=1.0860,
        tp=1.0980,
        spread_px=0.0001,
        sigma_bar=0.0010,
        mu_bar=0.0,
        bar_minutes=15,
        log_returns=log_ret,
        seed_ts=1760000000,
        decimals=5,
    )
    c2 = qm.evaluate_barrier_candidate(
        side="long",
        spot=1.0900,
        entry=1.0890,
        sl=1.0860,
        tp=1.0980,
        spread_px=0.0001,
        sigma_bar=0.0010,
        mu_bar=0.0,
        bar_minutes=15,
        log_returns=log_ret,
        seed_ts=1760000000,
        decimals=5,
    )
    # Deterministic RNG seeded from seed_ts -> identical outputs
    assert c1 == c2
    assert c1["rawR"] == pytest.approx(3.0, abs=0.01)
    assert c1["effR"] < c1["rawR"]
    assert 0.0 <= c1["pFill8h"] <= c1["pFill24h"] <= 1.0
    assert 0.0 < c1["pWinBlend"] < 1.0

    # Low-R setup (< 2.0) must be flagged
    bad_r = qm.evaluate_barrier_candidate(
        side="short",
        spot=1.0900,
        entry=1.0910,
        sl=1.0940,
        tp=1.0870,  # rawR = 1.33 < 2.0
        spread_px=0.0001,
        sigma_bar=0.0010,
        mu_bar=0.0,
        bar_minutes=15,
        log_returns=log_ret,
        seed_ts=1760000001,
        decimals=5,
    )
    assert any("effR=" in r for r in bad_r["failReasons"])
    assert bad_r["verdict"] != "PASS"


@pytest.mark.parametrize("equity", [4882.70, 0.0, 10.0, -1.0, float("nan"), float("inf")])
def test_build_quant_telemetry_fx_end_to_end(equity) -> None:
    """Verify full build_quant_telemetry pipeline for FX produces valid bounded risk, COT, and BIS carry."""
    candles = _make_fx_candles(140, base_px=1.0850, step=0.0005)
    mock_chart = {
        "lastPrice": candles[-1]["c"],
        "keyLevels": {
            "above": [{"price": candles[-1]["c"] + 0.0012, "usd": 450000.0}, {"price": candles[-1]["c"] + 0.0045, "usd": 900000.0}],
            "below": [{"price": candles[-1]["c"] - 0.0012, "usd": 480000.0}, {"price": candles[-1]["c"] - 0.0042, "usd": 850000.0}],
        },
    }
    mock_dom = {"ok": True, "spreadBps": 0.65, "imbalancePct": 12.0, "bidTotalUsd": 500000.0, "askTotalUsd": 420000.0}
    mock_bis = {"XM": {"rate": 2.5}, "US": {"rate": 3.875}, "JP": {"rate": 1.25}}
    mock_cot = {"contract": "EURO FX", "asOf": "2026-12-01", "openInterest": 700000, "levFundsNet": -25000, "levFundsChgWk": 1200, "levFundsZ3y": -0.85, "assetMgrNet": 310000, "assetMgrZ3y": 1.4, "noncommNet": 50000, "noncommZ3y": 0.5, "source": "CFTC TFF"}

    with patch("liquidation_terminal.server.inhouse_liq_engine.load_hybrid_klines_and_oi", return_value=(candles, [], {"liveStats": {"spreadBps": 0.6}})), patch(
        "liquidation_terminal.server.inhouse_liq_engine.build_chart_payload", return_value=mock_chart
    ), patch("liquidation_terminal.server.inhouse_liq_engine.fetch_live_dom_snapshot", return_value=mock_dom), patch(
        "liquidation_terminal.server.inhouse_fx_engine.fetch_yahoo_series", return_value=[]
    ), patch("liquidation_terminal.server.inhouse_fx_engine.fetch_bis_policy_rates", return_value=mock_bis), patch(
        "liquidation_terminal.server.inhouse_fx_engine.fetch_mt5_fx_snapshot", return_value={"mid": candles[-1]["c"], "swapLong": -3.1, "swapShort": 1.4}
    ), patch("liquidation_terminal.server.inhouse_fx_engine.fetch_fx_cot_positioning", return_value=mock_cot):
        res = qm.build_quant_telemetry("EURUSD", tf="15m", window="7d", equity_usd=equity, max_book_risk_usd=25.0)

    assert res["ok"] is True
    assert res["sym"] == "EURUSD"
    assert res["assetClass"] == "forex"
    assert res["priceDecimals"] == 5
    assert res["fxMacro"]["supported"] is True
    assert res["fxMacro"]["policyDiffPct"] == pytest.approx(-1.375)
    assert res["fxMacro"]["cmeBasisBps"] is None
    assert res["fxMacro"]["cot"]["levFundsZ3y"] == pytest.approx(-0.85)
    known_equity = equity if math.isfinite(equity) and equity > 0 else 0
    assert 0 <= res["sizing"]["recommendedRiskUsd"] <= min(6.00, known_equity * .01)
    if equity == 4882.70:
        assert res["sizing"]["recommendedRiskUsd"] >= 2.50
    assert res["sizing"]["cvar99BarPct"] >= res["sizing"]["var95BarPct"]


def test_fx_signals_bar_sec_and_cme_vpin_preservation() -> None:
    """FX compute_signals_and_study must not raise bar_sec NameError; CME qvol enrichment must preserve taker_buy_qvol ratio."""
    from liquidation_terminal.server.inhouse_fp_signals import compute_signals_and_study

    raw_c = _make_fx_candles(80, base_px=1.0850, step=0.0005)
    chart_c = [
        {"time": c["ts"], "open": c["o"], "high": c["h"], "low": c["l"], "close": c["c"], "qvol": c["qvol"], "taker_buy_qvol": c["taker_buy_qvol"]}
        for c in raw_c
    ]
    fake_fp = {"ok": True, "sym": "EURUSD", "fpTick": 0.0001, "fpSource": "mt5-m5", "bars": {}}
    with patch("liquidation_terminal.server.inhouse_fx_engine.build_fx_footprint_bars", return_value=fake_fp):
        sig_res = compute_signals_and_study("EURUSD", chart_c, 15, walls=[{"start_ts": raw_c[0]["ts"], "hit_ts": None, "price": 1.085, "peak_usd": 500000.0, "side": "short"}])
    assert sig_res["ok"] is True

    # CME volume enrichment must keep taker_buy_qvol proportional so VPIN != 1.000
    fut_rows = [{"ts": c["ts"], "o": 1.085, "h": 1.086, "l": 1.084, "c": 1.085, "vol": 250.0} for c in raw_c[-30:]]
    fx_eng._FX_CACHE.clear()
    with patch("liquidation_terminal.server.inhouse_fx_engine.fetch_mt5_fx_bars", return_value=(raw_c, {"mid": 1.085})), patch(
        "liquidation_terminal.server.inhouse_fx_engine.fetch_yahoo_series", return_value=fut_rows
    ), patch("liquidation_terminal.server.inhouse_fx_engine.fetch_hl_fx_context", return_value=None), patch(
        "liquidation_terminal.server.inhouse_fx_engine.fetch_fx_live_stats", return_value={"ok": True, "lastPrice": 1.085}
    ):
        kl, _, _ = fx_eng.load_fx_klines_and_context("EURUSD", "15m", "7d")
    micro = qm.compute_microstructure_metrics(kl, last_px=1.085, eff_bar_vol=0.0006, decimals=5)
    assert micro["vpinToxicity"] < 0.80
