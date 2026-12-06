"""End-to-end integration & zero-lookahead tests for the 12-Sleeve Strategy Engine in Liquidation Terminal."""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import threading
import urllib.request

import numpy as np
import pandas as pd
import pytest

from liquidation_terminal.server import inhouse_strategy_sleeves as slv_mod
from liquidation_terminal.server.inhouse_liq_server import LiqHandler, ReusableThreadingHTTPServer
from liquidation_terminal.server.inhouse_strategy_sleeves import (
    SLEEVE_SPECS,
    _build_features,
    scan_profitable_strategy_sleeves,
)

EXPECTED_12_SLEEVES = {
    "s04_vc_squeeze_breakout",
    "s17_kl_triple_rsi",
    "s19_cs_carry_momentum",
    "s20_crowded_funding_fade",
    "s21_smart_money_ls_breakout",
    "s22_funding_carry_squeeze",
    "s23_turtle_soup_stophunt",
    "s24_tdseq_cci_exhaustion",
    "s25_ema_hysteresis_cvd",
    "s26_dualthrust_orderflow_1d",
    "s27_vpin_toxicity_reclaim",
    "s28_cs_lowvol_quality",
}

SYNTH_SYMS = (
    "BTC", "ETH", "SOL", "DOGE", "XRP", "ADA", "APT", "AAVE",
    "LINK", "AVAX", "NEAR", "SUI", "INJ", "ARB", "OP",
)


def _write_synthetic_4h_universe(target_dir: Path) -> Path:
    """Create a deterministic 15-asset closed-4H Parquet universe for CI environments without historical_data."""
    target_dir.mkdir(parents=True, exist_ok=True)
    n = 620  # >100 daily bars for S19 / S28 / S17
    ts = np.arange(1_730_000_000, 1_730_000_000 + n * 14400, 14400, dtype=np.int64)
    for idx, sym in enumerate(SYNTH_SYMS):
        rng = np.random.default_rng(1000 + idx)
        drift = 0.0012 if idx < 7 else -0.0012
        rets = rng.normal(drift, 0.014 + 0.001 * (idx % 4), size=n)
        c = (40000.0 / (idx + 1)) * np.cumprod(1.0 + rets)
        o = np.roll(c, 1); o[0] = c[0]
        h = np.maximum(o, c) * 1.009
        l = np.minimum(o, c) * 0.991
        v = rng.uniform(800.0, 4000.0, size=n)
        dp = rng.uniform(-10.0, 10.0, size=n)
        clv = ((c - l) - (h - c)) / np.maximum(h - l, 1e-12)
        fb = rng.normal(0.8 if idx >= 10 else 0.05, 0.25, size=n)
        vpin = rng.uniform(0.15, 0.92, size=n)
        # Deterministic S20 crowded-funding bear rally fade trigger on trailing bar for late-index symbol
        if idx == 12:
            c[-1] = o[-1] * 0.994
            h[-1] = o[-1] * 1.018
            l[-1] = c[-1] * 0.999
            clv[-1] = -0.75
            dp[-1] = -8.5
            fb[-25:] = 1.45
        # Deterministic S27 VPIN toxicity exhaustion reclaim on BTC[-2]
        if sym == "BTC":
            vpin[-2] = 0.94
            c[-2] = h[-2] * 0.998
            l[-2] = c[-2] * 0.94
            clv[-2] = 0.80
            dp[-2] = 9.0
        df = pd.DataFrame({
            "ts": ts, "o": o, "h": h, "l": l, "c": c, "v": v,
            "delta": v * (dp / 100.0), "d_pct": dp, "clv": clv, "fund_bp": fb,
            "vwz48": np.where(np.arange(n) == n - 2, -1.85 if sym == "BTC" else 1.55, rng.normal(0.0, 0.8, size=n)),
            "cvd_z24": rng.normal(0.4 if idx < 7 else -0.4, 0.9, size=n),
            "vpm_rk": rng.uniform(0.2, 0.95, size=n),
            "vpin_rank": vpin,
            "top_ls": rng.uniform(0.85, 1.35, size=n),
            "global_ls": rng.uniform(0.85, 1.35, size=n),
            "taker_ls": rng.uniform(0.88, 1.18, size=n),
        })
        df.to_parquet(target_dir / f"{sym}USDT.parquet", index=False)
    return target_dir


@pytest.fixture(autouse=True)
def _ensure_4h_parquet_universe(tmp_path_factory, monkeypatch):
    if any(slv_mod.FP_4H_DIR.glob("*.parquet")):
        yield
        return
    synth_dir = _write_synthetic_4h_universe(tmp_path_factory.mktemp("fp_4h_ci"))
    monkeypatch.setattr(slv_mod, "FP_4H_DIR", synth_dir)
    with slv_mod._PANEL_LOCK:
        slv_mod._PANEL_CACHE.update({"built_at": 0.0, "snap": None})
    yield
    with slv_mod._PANEL_LOCK:
        slv_mod._PANEL_CACHE.update({"built_at": 0.0, "snap": None})


def test_all_12_profitable_sleeves_evaluated_and_brackets_valid():
    payload = scan_profitable_strategy_sleeves("BTC", lookback_bars_4h=48, lookback_bars_1d=20)
    assert payload["ok"] is True
    assert payload["sleeveCount"] == 12
    assert set(SLEEVE_SPECS.keys()) == EXPECTED_12_SLEEVES

    matrix_ids = {row["strategyId"] for row in payload["symbolCriteriaMatrix"]}
    assert matrix_ids == EXPECTED_12_SLEEVES

    baskets = {b["shortCode"]: b for b in payload["crossSectionalBaskets"]}
    assert {"S19", "S28"} <= set(baskets.keys())
    for code in ("S19", "S28"):
        bk = baskets[code]
        assert len(bk["longLegs"]) == 5
        assert len(bk["shortLegs"]) == 5
        assert abs(float(bk["netExposurePct"])) <= 0.25
        assert 99.0 <= float(bk["grossExposurePct"]) <= 101.0

    assert len(payload["confirmedSignals"]) > 0
    for sg in payload["confirmedSignals"]:
        ep = float(sg["entryPrice"])
        sl = float(sg["sl"])
        tp1 = float(sg["tp1"])
        tp2 = float(sg["tp2r"])
        assert ep > 0
        if sg["side"] == "buy":
            assert sl < ep < tp1 <= tp2
        else:
            assert sl > ep > tp1 >= tp2
        assert len(sg["criteriaChecks"]) >= 1


def test_ci_synthetic_universe_parity_without_local_parquets(tmp_path, monkeypatch):
    synth_dir = _write_synthetic_4h_universe(tmp_path / "synth_4h")
    monkeypatch.setattr(slv_mod, "FP_4H_DIR", synth_dir)
    with slv_mod._PANEL_LOCK:
        slv_mod._PANEL_CACHE.update({"built_at": 0.0, "snap": None})
    try:
        payload = scan_profitable_strategy_sleeves("BTC", lookback_bars_4h=48, lookback_bars_1d=20)
        assert payload["ok"] is True
        assert payload["universeCount"] == len(SYNTH_SYMS)
        assert len(payload["symbolCriteriaMatrix"]) == 12
        assert len(payload["crossSectionalBaskets"]) == 2
        assert len(payload["confirmedSignals"]) >= 1
    finally:
        with slv_mod._PANEL_LOCK:
            slv_mod._PANEL_CACHE.update({"built_at": 0.0, "snap": None})


def test_prefix_zero_lookahead_invariance_on_feature_builder():
    rng = np.random.default_rng(42)
    n = 260
    ts = np.arange(1_750_000_000, 1_750_000_000 + n * 14400, 14400, dtype=np.int64)
    rets = rng.normal(0.0005, 0.015, size=n)
    c = 50000.0 * np.cumprod(1.0 + rets)
    o = np.roll(c, 1); o[0] = c[0]
    h = np.maximum(o, c) * 1.008
    l = np.minimum(o, c) * 0.992
    v = rng.uniform(500, 3000, size=n)
    dp = rng.uniform(-12.0, 12.0, size=n)
    delta = v * (dp / 100.0)
    clv = ((c - l) - (h - c)) / np.maximum(h - l, 1e-12)
    df_full = pd.DataFrame({
        "ts": ts, "o": o, "h": h, "l": l, "c": c, "v": v,
        "delta": delta, "d_pct": dp, "clv": clv, "fund_bp": rng.normal(0.3, 0.4, size=n),
        "top_ls": rng.uniform(0.8, 1.4, size=n), "global_ls": rng.uniform(0.8, 1.4, size=n),
        "taker_ls": rng.uniform(0.85, 1.20, size=n), "vpin_rank": rng.uniform(0.1, 0.95, size=n),
    })

    cut = 210
    df_prefix = df_full.iloc[:cut].copy()
    df_mutated = df_full.copy()
    df_mutated.loc[cut:, "c"] *= 4.0
    df_mutated.loc[cut:, "h"] *= 5.0
    df_mutated.loc[cut:, "d_pct"] = -99.0
    df_mutated.loc[cut:, "fund_bp"] = 50.0

    f_pref = _build_features({"BTC": df_prefix}, is_daily=False)["BTC"]
    f_mut = _build_features({"BTC": df_mutated}, is_daily=False)["BTC"]

    for key in ("ema89", "ema200", "atr14", "rsi5", "adx14", "vwz", "cvd_z", "cci14", "smart_ls_z", "fund_ma"):
        np.testing.assert_allclose(f_pref[key], f_mut[key][:cut], rtol=1e-10, atol=1e-10)


def test_http_strategy_sleeves_and_offline_safety(monkeypatch):
    def _no_net(*_a, **_kw):
        raise RuntimeError("Offline test: external HTTP forbidden")

    monkeypatch.setattr(urllib.request, "urlopen", _no_net)
    with slv_mod._PANEL_LOCK:
        slv_mod._PANEL_CACHE.update({"built_at": 0.0, "snap": None})

    srv = ReusableThreadingHTTPServer(("127.0.0.1", 0), LiqHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        conn.request("GET", "/api/liq/strategy-sleeves?sym=ETH&lookback_bars=36", headers={"Host": "3057-arena.e2b.app"})
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        assert body["ok"] is True
        assert body["sym"] == "ETH"
        assert body["sleeveCount"] == 12
        assert len(body["symbolCriteriaMatrix"]) == 12
        assert not body.get("degraded")
        assert not body.get("stale")

        conn.request("GET", "/api/liq/strategy-sleeves?sym=ETH&lookback_bars=9999", headers={"Host": "127.0.0.1"})
        r_bad = conn.getresponse()
        _ = r_bad.read()
        assert r_bad.status == 400

        conn.request("GET", "/api/liq/live-engine", headers={"Host": "127.0.0.1"})
        r_eng = conn.getresponse()
        b_eng = json.loads(r_eng.read().decode("utf-8"))
        assert r_eng.status == 200
        assert b_eng["ok"] is True
        assert "strategy_sleeves" in b_eng
        assert b_eng["strategy_sleeves"]["confirmedCount"] > 0
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
