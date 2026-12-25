"""Regression tests for the 2026-12-06 full-stack audit of liquidation_terminal/."""
from __future__ import annotations

import concurrent.futures
import json
import math
import threading
import time
from typing import Any, Dict
from unittest.mock import patch
import urllib.error
import urllib.request

import numpy as np
import pandas as pd
import pytest

from liquidation_terminal import start_live_terminal as launcher
from liquidation_terminal.engine import (
    liq_fp_features as fp_feat,
    liq_fp_live_engine as live_eng,
    liq_fp_ml as fp_ml,
    synth_liq_orderflow as synth_of,
)
from liquidation_terminal.engine.live_trade_store import LiveTradeStore
from liquidation_terminal.research.harness import BacktestConfig, run_backtest
from liquidation_terminal.research.risk_engine import RiskEngine
from liquidation_terminal.research.validate_edge import vwap2sd_signals
from liquidation_terminal.server import (
    inhouse_fp_signals as fp_srv,
    inhouse_liq_engine as liq_srv_eng,
    inhouse_liq_server as http_srv,
    inhouse_quant_models as quant_srv,
    inhouse_whale_tracker as whale_srv,
)


def _start_test_http_server():
    srv = http_srv.ReusableThreadingHTTPServer(("127.0.0.1", 0), http_srv.LiqHandler)
    srv.execution_control_enabled = False
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    host, port = srv.server_address
    return srv, f"http://{host}:{port}"


def _http_json(url: str) -> tuple[int, Dict[str, Any]]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. Verified Equity, Intraday DD Breaker Protection & Negative-EV Quant Gate
# ---------------------------------------------------------------------------
def test_wrong_account_and_nan_equity_never_poison_dd_breaker(tmp_path):
    """Wrong MT5 login (#9999999 demo) or NaN equity must never anchor peak_eq and trip DD on #12198074."""
    store = LiveTradeStore(tmp_path / "dd_guard.db")
    try:
        store.set_execution_enabled(True, actor="test")
        for bad_eq in (0.0, -25.0, float("nan"), float("inf")):
            exec_on, reason = store.check_and_enforce_breakers(bad_eq, now_ts=1_796_500_000)
            assert exec_on is True
            assert reason is None
            assert store.get_kv("dd_anchor") is None

        class WrongAccountMT5:
            def initialize(self, **kw):
                return True

            def account_info(self):
                return type("Acc", (), {"login": 9999999, "currency": "USD", "equity": 100_000.0, "balance": 100_000.0, "server": "Demo", "company": "Test"})()

            def terminal_info(self):
                return type("Term", (), {"trade_allowed": True})()

            def positions_get(self):
                return []

            def orders_get(self):
                return []

        eng = live_eng.LiqFpLiveEngine(state_path=tmp_path / "st.json", store=store, mt5_mod=WrongAccountMT5())
        st = eng.probe_mt5_status()
        assert st["account_match"] is False
        assert st["equity"] == 0.0
        assert st["reported_equity"] == pytest.approx(100_000.0)

        # Feeding probe_mt5_status()["equity"] (0.0) into breaker must not anchor $100k peak_eq!
        store.check_and_enforce_breakers(st["equity"], now_ts=1_796_500_010)
        assert store.get_kv("dd_anchor") is None

        # Real verified account (#12198074 with $2,466) connects right after: must NOT trip false 97.5% DD!
        exec_real, reason_real = store.check_and_enforce_breakers(2466.0, now_ts=1_796_500_060)
        assert exec_real is True
        assert reason_real is None
        assert store.get_execution_enabled() is True
    finally:
        store.close()


def test_unverified_or_replay_equity_is_zeroed_in_live_engine_and_quant_payloads(tmp_path):
    """Simulation/DRY $2500 fallback or wrong-account MT5 state must expose equity_usd=0.0 to /api/liq/quant."""
    store = LiveTradeStore(tmp_path / "unverified_eq.db")
    try:
        store.set_kv(
            "latest_snapshot",
            {
                "mode": "SIMULATE_REPLAY",
                "equity_usd": 2500.0,
                "sizing_equity_usd": 2500.0,
                "mt5_status": {"connected": True, "account_match": True},
            },
        )
        p_sim = http_srv.build_live_engine_payload(store=store)
        assert p_sim["equity_usd"] == 0.0
        assert p_sim["equity_verified"] is False
        assert p_sim["sizing_equity_usd"] == 2500.0

        store.set_kv(
            "latest_snapshot",
            {
                "mode": "DRY",
                "equity_usd": 2500.0,
                "mt5_status": {"connected": True, "account_match": False},
            },
        )
        p_wrong = http_srv.build_live_engine_payload(store=store)
        assert p_wrong["equity_usd"] == 0.0
        assert p_wrong["equity_verified"] is False

        store.set_kv(
            "latest_snapshot",
            {
                "mode": "LIVE",
                "equity_usd": 2466.25,
                "mt5_status": {"connected": True, "account_match": True},
            },
        )
        p_ok = http_srv.build_live_engine_payload(store=store)
        assert p_ok["equity_usd"] == pytest.approx(2466.25)
        assert p_ok["equity_verified"] is True
    finally:
        store.close()


def test_quant_telemetry_returns_zero_risk_on_negative_ev_reject_candidates():
    """build_quant_telemetry must never floor recommendedRiskUsd to $2.50 when both candidates have evR <= 0."""
    candles = [
        {"ts": 1_796_000_000 + i * 900, "o": 100.0, "h": 100.2, "l": 99.8, "c": 100.0, "qvol": 50_000.0}
        for i in range(80)
    ]
    mock_chart = {
        "lastPrice": 100.0,
        "keyLevels": {"above": [{"price": 100.5, "usd": 100_000.0}], "below": [{"price": 99.5, "usd": 100_000.0}]},
    }
    neg_cand = lambda side, *a, **kw: {
        "ok": True, "side": side, "entry": 100.0, "sl": 99.0, "tp": 102.0,
        "rawR": 2.0, "effR": 1.8, "pWinBlend": 0.25, "evR": -0.30, "verdict": "REJECT", "failReasons": ["EV_R<=0"],
    }
    with patch("liquidation_terminal.server.inhouse_liq_engine.load_hybrid_klines_and_oi", return_value=(candles, {}, {})), patch(
        "liquidation_terminal.server.inhouse_liq_engine.fetch_live_dom_snapshot", return_value={"ok": True, "spreadBps": 2.0}
    ), patch.object(quant_srv, "evaluate_barrier_candidate", side_effect=neg_cand):
        res = quant_srv.build_quant_telemetry(
            "BTC", tf="15m", window="7d", equity_usd=4882.70, max_book_risk_usd=25.0, preloaded_chart=mock_chart,
        )
    assert res["sizing"]["halfKellyPct"] == 0.0
    assert res["sizing"]["recommendedRiskUsd"] == 0.0
    assert res["candidates"]["preferredSide"] is None


# ---------------------------------------------------------------------------
# 2. Footprint Column Preservation & 1% Equity Cap on Conviction Boost
# ---------------------------------------------------------------------------
def test_live_rest_kline_overlay_preserves_cached_footprint_columns(tmp_path, monkeypatch):
    """Refreshing overlapping 4H bars from Binance REST must not wipe cached CoinGlass Footprint columns."""
    import duckdb

    fp_dir = tmp_path / "binance_footprint"
    cache_dir = fp_dir / "cache"
    cache_dir.mkdir(parents=True)
    cache_pq = cache_dir / "BTCUSDT_4h.parquet"

    base_ts = (int(time.time()) // 14400) * 14400 - 14400 * 6
    con = duckdb.connect()
    try:
        con.execute(
            """
            CREATE TABLE fp_t (
                ts BIGINT, end_ts BIGINT, o DOUBLE, h DOUBLE, l DOUBLE, c DOUBLE, v DOUBLE, bv DOUBLE,
                poc DOUBLE, zero_top BOOLEAN, zero_bot BOOLEAN, buy_imb INTEGER, sell_imb INTEGER,
                cg_abs_b BOOLEAN, cg_abs_s BOOLEAN, cg_div_b BOOLEAN, cg_div_s BOOLEAN,
                cg_exh_b BOOLEAN, cg_exh_s BOOLEAN, cg_trap_b BOOLEAN, cg_trap_s BOOLEAN,
                cg_sdiv_b BOOLEAN, cg_sdiv_s BOOLEAN, vpin_rank DOUBLE, vwz48 DOUBLE, fund_bp DOUBLE
            )
            """
        )
        for i in range(5):
            bt = base_ts + i * 14400
            con.execute(
                """
                INSERT INTO fp_t VALUES (
                    ?, ?, 100, 102, 99, 101, 10, 6,
                    100.75, TRUE, FALSE, 4, 1,
                    FALSE, FALSE, FALSE, FALSE,
                    FALSE, FALSE, FALSE, FALSE,
                    FALSE, FALSE, 0.82, 1.45, 1.0
                )
                """,
                [bt, bt + 14400],
            )
        con.execute(f"COPY fp_t TO '{cache_pq}' (FORMAT PARQUET)")
    finally:
        con.close()

    target_bt = base_ts + 4 * 14400
    raw_kline = [
        target_bt * 1000, "100.0", "104.0", "99.0", "103.25", "15.0",
        (target_bt + 14400) * 1000 - 1, "1548.75", 100, "9.0", "929.25", "0",
    ]
    monkeypatch.setattr(live_eng, "BINANCE_FP_DIR", fp_dir)
    monkeypatch.setattr(
        live_eng,
        "_http_get_json",
        lambda url, timeout=8.0: [raw_kline] if "/fapi/v1/klines" in url else [],
    )

    bars, _oi = live_eng.fetch_closed_tf_bars_and_oi("BTCUSDT", 14400, now_ts=base_ts + 6 * 14400, use_live_rest=True)
    merged = [b for b in bars if b["ts"] == target_bt][0]
    assert merged["c"] == pytest.approx(103.25)
    assert merged["poc"] == pytest.approx(100.75)
    assert merged["buy_imb"] == 4
    assert merged["zero_top"] is True
    assert merged["vpin_rank"] == pytest.approx(0.82)


def test_sizing_guards_nan_equity_and_caps_conviction_at_one_percent():
    """Sizing helpers must return (0.0, 0.0, 0.0) on non-finite equity and enforce <= 1% equity ceiling."""
    for bad in (0.0, -100.0, float("nan"), float("inf")):
        assert fp_ml.compute_target_risk_usd(bad, 0.70, 0.55, 0.0)[0] == 0.0
        assert fp_ml.compute_er_target_risk_usd(bad, 0.25, 0.05, 0.0)[0] == 0.0
    # On $1,200 equity, 1% ceiling is $12.00 even at maximal expected_r
    r_usd, _rem, _mult = fp_ml.compute_er_target_risk_usd(1200.0, 0.90, 0.05, 0.0)
    assert 0.0 < r_usd <= 12.00


def test_mt5_external_comment_mapping_preserves_liq_4h_closed():
    """Manual/external MT5 positions without a `liq_` prefix must not be misattributed as WALL_LIM."""
    assert live_eng._infer_setup_from_mt5_comment("liq_4h_closed") == "WALL_LIM"
    assert live_eng._infer_setup_from_mt5_comment("liq_P3_1H_x") == "WT_LIQ_1H_CONT"
    assert live_eng._infer_setup_from_mt5_comment("manual_scalp") == "EXTERNAL"
    assert live_eng._infer_setup_from_mt5_comment("") == "EXTERNAL"


# ---------------------------------------------------------------------------
# 3. DRY_PENDING Limit Order Fill Realism
# ---------------------------------------------------------------------------
def test_dry_limit_orders_wait_for_price_touch_before_filling(tmp_path):
    """DRY LIMIT setups must open as DRY_PENDING, fill only when bar range touches entry, and expire after 96h."""
    store = LiveTradeStore(tmp_path / "dry_limit.db")
    try:
        t0 = 1_796_000_000
        tid = store.record_trade_entry(
            trade_key="DRY:BTCUSDT:1H:WT_LIQ_1H_CONT:1796000000",
            mode="DRY",
            sym="BTCUSDT",
            mt5_symbol="BTCUSD",
            tf="1H",
            setup_type="WT_LIQ_1H_CONT",
            side="long",
            lots=0.5,
            entry_price=100.0,
            sl_price=98.0,
            tp_price=105.0,
            risk_usd=5.0,
            expected_r=0.2,
            opened_ts=t0,
            order_type="LIMIT",
            opened_bar_cts=t0,
        )
        assert tid > 0
        snap0 = store.get_dashboard_snapshot()
        assert snap0["pnl_summary"]["dry_pending"] == 1
        assert snap0["pnl_summary"]["dry_open"] == 0
        assert snap0["db_trades"][0]["status"] == "DRY_PENDING"

        # Bar above limit (101..104): must NOT fill!
        ev0 = store.update_open_marks(
            tf_quotes={("BTCUSDT", "1H"): {"price": 103.0, "high": 104.0, "low": 101.0, "bar_close_ts": t0 + 3600, "ts": t0 + 3600}},
            now_ts=t0 + 3600,
        )
        assert ev0 == []
        assert store.get_dashboard_snapshot()["db_trades"][0]["status"] == "DRY_PENDING"

        # Bar dips to 99.5 (touches 100.0 without hitting SL 98.0): transitions to DRY_OPEN!
        ev1 = store.update_open_marks(
            tf_quotes={("BTCUSDT", "1H"): {"price": 101.5, "high": 102.0, "low": 99.5, "bar_close_ts": t0 + 7200, "ts": t0 + 7200}},
            now_ts=t0 + 7200,
        )
        assert ev1 == []
        snap1 = store.get_dashboard_snapshot()
        assert snap1["db_trades"][0]["status"] == "DRY_OPEN"
        assert snap1["pnl_summary"]["dry_open"] == 1
        assert snap1["pnl_summary"]["dry_pending"] == 0

        # Subsequent bar reaches TP 105.0: closes as DRY_CLOSED with +2.5R = +$12.50
        ev2 = store.update_open_marks(
            tf_quotes={("BTCUSDT", "1H"): {"price": 105.2, "high": 105.5, "low": 101.0, "bar_close_ts": t0 + 10800, "ts": t0 + 10800}},
            now_ts=t0 + 10800,
        )
        assert len(ev2) == 1
        assert ev2[0]["pnl"] == pytest.approx(12.5)

        # Untouched limit order expires cleanly after 96h
        store.record_trade_entry(
            trade_key="DRY:ETHUSDT:4H:WT_LIQ_TREND_CONT:1796000000",
            mode="DRY",
            sym="ETHUSDT",
            mt5_symbol="ETHUSD",
            tf="4H",
            setup_type="WT_LIQ_TREND_CONT",
            side="short",
            lots=0.1,
            entry_price=2100.0,
            sl_price=2150.0,
            tp_price=1980.0,
            risk_usd=5.0,
            expected_r=0.2,
            opened_ts=t0,
            order_type="LIMIT",
            opened_bar_cts=t0,
        )
        store.update_open_marks(
            tf_quotes={("ETHUSDT", "4H"): {"price": 2020.0, "high": 2050.0, "low": 2000.0, "bar_close_ts": t0 + 97 * 3600, "ts": t0 + 97 * 3600}},
            now_ts=t0 + 97 * 3600,
        )
        eth_row = [r for r in store.get_dashboard_snapshot()["db_trades"] if r["sym"] == "ETHUSDT"][0]
        assert eth_row["status"] == "DRY_EXPIRED"
        assert eth_row["realized_pnl_usd"] == pytest.approx(0.0)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. Stale Parquet Fallback, Cache `refresh=1`, Footprint `imb` & Auto Tick
# ---------------------------------------------------------------------------
def test_stale_parquet_fallback_propagates_across_chart_payload(tmp_path, monkeypatch):
    """When live REST fails and parquet fallback serves historical bars, stale=True must propagate end-to-end."""
    import duckdb

    pq_dir = tmp_path / "pq"
    pq_dir.mkdir()
    pq_k = pq_dir / "BTCUSDT_klines_1m.parquet"
    now_m = (int(time.time()) // 60) * 60
    con = duckdb.connect()
    try:
        con.execute("CREATE TABLE t (bar_1m BIGINT, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE, taker_buy_vol DOUBLE)")
        for i in range(180):
            ts = now_m - (240 - i) * 60
            con.execute("INSERT INTO t VALUES (?, 40000, 40050, 39950, 40010, 5.0, 2.6)", [ts])
        con.execute(f"COPY t TO '{pq_k}' (FORMAT PARQUET)")
    finally:
        con.close()

    monkeypatch.setattr(liq_srv_eng, "HIST_FOOTPRINT_DIR", str(pq_dir))
    monkeypatch.setattr(liq_srv_eng, "fetch_binance_klines", lambda *a, **kw: (_ for _ in ()).throw(OSError("REST down")))
    monkeypatch.setattr(liq_srv_eng, "fetch_binance_oi", lambda *a, **kw: {})
    monkeypatch.setattr(liq_srv_eng, "fetch_binance_live_stats", lambda *a, **kw: (_ for _ in ()).throw(OSError("REST down")))
    monkeypatch.setattr(liq_srv_eng, "_lookup_orderflow_liq_overlay", lambda sym, tf, rows, **kw: ([None] * len(rows), [None] * len(rows), ["synth_tf"] * len(rows)))

    kl, _oi, meta = liq_srv_eng.load_hybrid_klines_and_oi("BTC", "15m", "12h")
    assert len(kl) > 0
    assert meta["stale"] is True
    assert meta["degraded"] is True
    assert meta["liveFetchFailed"] is True

    chart = liq_srv_eng.build_chart_payload("BTC", tf="15m", window="12h")
    assert chart["stale"] is True
    assert chart["degraded"] is True


def test_http_refresh_bypass_fp_imb_param_auto_tick_and_missing_static_404(tmp_path, monkeypatch):
    """Verify ?refresh=1 bypasses TTLCache, /api/liq/fp honors &imb= and tick_mult=0->1.0, and missing asset returns 404."""
    calls = {"chart": 0, "fp_imb": [], "fp_tick": []}
    monkeypatch.setattr(http_srv, "CACHE", http_srv.TTLCache(max_items=64))

    def fake_chart(sym, tf="15m", window="7d", model_id=1, mode="coin"):
        calls["chart"] += 1
        return {"ok": True, "sym": sym, "barMinutes": 15, "candles": [{"time": 1_796_000_000, "open": 100, "high": 101, "low": 99, "close": 100.5}], "version": calls["chart"]}

    def fake_fp(sym, candles, bar_minutes, start_ts=None, end_ts=None, max_bars=180, tick_mult=1.0, imb_ratio=3.0):
        calls["fp_imb"].append(imb_ratio)
        calls["fp_tick"].append(tick_mult)
        return {"ok": True, "sym": sym, "fpTick": 0.5 * tick_mult, "baseFpTick": 0.5, "tickMult": tick_mult, "bars": {}}

    monkeypatch.setattr(http_srv, "build_chart_payload", fake_chart)
    monkeypatch.setattr(http_srv, "build_footprint_bars", fake_fp)
    monkeypatch.setattr(
        liq_srv_eng,
        "load_hybrid_klines_and_oi",
        lambda sym, tf, win, **kw: ([{"ts": 1_796_000_000, "o": 100, "h": 101, "l": 99, "c": 100.5}], {}, {}),
    )
    monkeypatch.setattr(http_srv, "UI_DIR", tmp_path / "missing_ui")

    srv, base = _start_test_http_server()
    try:
        # Cold /api/liq/fp must NOT trigger build_chart_payload, must map tick_mult=0 -> 1.0, and honor &imb=4.5
        code_fp, data_fp = _http_json(f"{base}/api/liq/fp?sym=BTC&tf=15m&window=7d&tick_mult=0&imb=4.5")
        assert code_fp == 200 and data_fp["ok"] is True
        assert calls["chart"] == 0
        assert calls["fp_tick"][-1] == pytest.approx(1.0)
        assert calls["fp_imb"][-1] == pytest.approx(4.5)

        # Warm chart cache vs ?refresh=1 force rebuild
        _, c1 = _http_json(f"{base}/api/liq/chart?sym=BTC&tf=15m&window=7d")
        _, c2 = _http_json(f"{base}/api/liq/chart?sym=BTC&tf=15m&window=7d")
        _, c3 = _http_json(f"{base}/api/liq/chart?sym=BTC&tf=15m&window=7d&refresh=1")
        assert c1["version"] == 1
        assert c2["version"] == 1
        assert c3["version"] == 2

        # Missing static asset returns clean HTTP 404 JSON instead of socket reset
        code_css, err_css = _http_json(f"{base}/assets/app.css")
        assert code_css == 404
        assert err_css["ok"] is False
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 5. GEX Outage 502 vs Unsupported 200, Whale Empty Filter 200, & Thread Safety
# ---------------------------------------------------------------------------
def test_gex_upstream_outage_is_unavailable_with_source_health_while_unsupported_is_clean(monkeypatch):
    """Deribit+Bybit failure on BTC must report sourceHealth (HTTP 502), while unsupported symbols stay clean."""
    monkeypatch.setattr(liq_srv_eng, "_http_get_json", lambda *a, **kw: (_ for _ in ()).throw(OSError("timeout")))
    btc = liq_srv_eng.fetch_live_gex_levels("BTC")
    assert btc["available"] is False
    assert "sourceHealth" in btc

    avax = liq_srv_eng.fetch_live_gex_levels("AVAX")
    assert avax["available"] is False
    assert "sourceHealth" not in avax


def test_whale_strict_filter_with_zero_matches_stays_available_when_hyperliquid_online(monkeypatch):
    """Filtering out all unnamed wallets must return available=True (HTTP 200), not a false 502 outage."""
    monkeypatch.setattr(
        whale_srv,
        "get_tracked_wallets",
        lambda **kw: ([{"address": "0xabc", "hasName": False, "allTimePnlUsd": -10.0}], 0.0),
    )
    monkeypatch.setattr(whale_srv, "_fetch_dex_mids", lambda d: {"BTC": 90000.0})
    res = whale_srv.fetch_live_whale_orders("BTC", named_only=True)
    assert res["available"] is True
    assert res["orders"] == []

    monkeypatch.setattr(whale_srv, "_fetch_dex_mids", lambda d: (_ for _ in ()).throw(OSError("HL offline")))
    res_off = whale_srv.fetch_live_whale_orders("BTC", named_only=True)
    assert res_off["available"] is False


def test_live_fp_cache_concurrent_incremental_reads_never_double_count_trades(tmp_path, monkeypatch):
    """Concurrent /api/liq/fp and /api/liq/signals calls must serialize incremental aggTrades ingestion."""
    now_ms = int(time.time() * 1000)
    bar_sec = 900
    b0 = ((now_ms // 1000) // bar_sec) * bar_sec
    monkeypatch.setattr(fp_srv, "HIST_FOOTPRINT_DIR", str(tmp_path))
    monkeypatch.setattr(fp_srv, "_LIVE_FP_CACHE", {})
    monkeypatch.setattr(fp_srv, "_fetch_live_1m_klines", lambda *a, **kw: [])

    def fake_agg(bsym, start_ms, end_ms, max_batches=14, after_agg_id=None):
        time.sleep(0.02)
        if after_agg_id is None:
            return [{"a": 1, "T": b0 * 1000 + 1000, "p": "100.0", "q": "2.5", "m": False}]
        if after_agg_id == 1:
            return [{"a": 2, "T": b0 * 1000 + 2000, "p": "100.0", "q": "1.5", "m": False}]
        return []

    monkeypatch.setattr(fp_srv, "_fetch_live_agg_trades", fake_agg)
    fp_srv._load_parquet_fp_buckets_ex("TESTFPUSDT", bar_sec, b0 - bar_sec, b0, 0.5)
    ck = ("TESTFPUSDT", bar_sec, 0.5)
    fp_srv._LIVE_FP_CACHE[ck]["ts"] = time.time() - 3.0

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(
            pool.map(lambda _: fp_srv._load_parquet_fp_buckets_ex("TESTFPUSDT", bar_sec, b0 - bar_sec, b0, 0.5), range(6))
        )
    for buckets, _src, _meta in results:
        buy_qty, sell_qty = buckets[b0][100.0]
        assert buy_qty == pytest.approx(4.0)
        assert sell_qty == pytest.approx(0.0)


def test_paired_liq_divergence_ignores_unmatched_synth_bars():
    """_compute_liq_divergence must compare synth vs orderflow on identical bar indices."""
    kl = [{"ts": i} for i in range(30)]
    synth = {"synth_l": [1_000_000.0 if i < 15 else 500.0 for i in range(30)], "synth_s": [0.0] * 30}
    of_l = [None if i < 15 else 500.0 for i in range(30)]
    of_s = [None if i < 15 else 0.0 for i in range(30)]
    div = liq_srv_eng._compute_liq_divergence(kl, synth, of_l, of_s, window=30)
    assert div["ok"] is True
    assert div["window"] == 15
    assert div["divergenceZ"] == pytest.approx(0.0)
    assert div["flagged"] is False


# ---------------------------------------------------------------------------
# 6. Zero-Lookahead Prefix Invariance & Research Harness / Risk Engine
# ---------------------------------------------------------------------------
def test_zero_lookahead_prefix_invariance_across_orderflow_features_and_validate_edge():
    """Appending extreme future bars must not alter historical feature rows or research signals."""
    rng = np.random.default_rng(42)
    n_pre = 70
    ts = [1_790_000_000 + i * 3600 for i in range(n_pre + 10)]
    px = 100.0 + np.cumsum(rng.normal(0.0, 0.4, size=n_pre + 10))
    px[n_pre:] += np.linspace(20.0, 120.0, 10)

    def _make_df(k: int) -> pd.DataFrame:
        p = px[:k]
        return pd.DataFrame(
            {
                "ts": ts[:k],
                "open": p,
                "high": p + 0.8,
                "low": p - 0.8,
                "close": p + 0.1,
                "qvol": np.full(k, 100_000.0),
                "taker_buy_qvol": np.full(k, 55_000.0),
                "oi_usd": np.linspace(1e7, 1.2e7 if k == n_pre else 9e8, k),
            }
        )

    f_short = synth_of.compute_orderflow_liq_features(_make_df(n_pre), 3600)
    f_long = synth_of.compute_orderflow_liq_features(_make_df(n_pre + 10), 3600)
    for key in ("atr", "doi_neg_usd", "qvol_ratio", "break_lo_atr", "break_hi_atr"):
        if key in f_short:
            np.testing.assert_allclose(f_short[key], f_long[key][:n_pre], rtol=1e-9, atol=1e-9)

    bars_all = [
        {"ts": ts[i], "o": float(px[i]), "h": float(px[i] + 1.2), "l": float(px[i] - 1.2), "c": float(px[i] + 0.1), "qvol": 50_000.0, "taker_buy_qvol": 28_000.0}
        for i in range(n_pre + 10)
    ]
    a_short = fp_feat.compute_unified_arrays(bars_all[:n_pre], {})
    a_long = fp_feat.compute_unified_arrays(bars_all, {})
    np.testing.assert_allclose(a_short["atrp_med"], a_long["atrp_med"][:n_pre], rtol=1e-9, atol=1e-9)

    m_short = fp_ml.compute_tf_arrays(bars_all[:n_pre], {})
    m_long = fp_ml.compute_tf_arrays(bars_all, {})
    np.testing.assert_allclose(m_short["atrp_med"], m_long["atrp_med"][:n_pre], rtol=1e-9, atol=1e-9)

    # validate_edge.vwap2sd_signals must not peek at future liq_z[i + 3] when liq_win=3
    vdf = pd.DataFrame(
        {
            "idx": np.arange(20) * 3600,
            "c": [100.0] * 5 + [100.5, 102.0] + [102.0] * 13,
            "h": [101.0] * 5 + [101.0, 102.5] + [102.5] * 13,
            "l": [99.0] * 20,
            "ema89": [99.0] * 20,
            "ema233": [98.0] * 20,
            "hit_lo": [False] * 5 + [True] + [False] * 14,
            "hit_hi": [False] * 20,
            "liq_z": [0.2] * 8 + [5.0] + [0.2] * 11,
            "atr": [1.0] * 20,
            "rv_pct_w": [0.2] * 20,
        }
    )
    sigs = vwap2sd_signals(vdf, "BTCUSDT", z_thr=2.0, liq_win=3, tp_r=2.0, horizon=4)
    assert all(s["entry_idx"] != 6 for s in sigs)


def test_research_harness_isolates_is_and_oos_curves_and_risk_engine_rejects_bad_stops():
    """OOS drawdown/return must never leak into IS metrics; RiskEngine must reject wrong-side stops."""
    cfg = BacktestConfig(init_capital=5000.0, cost=0.0, max_concurrent=2)
    raw_signals = []
    for i in range(6):
        t = 1_700_000_000 + i * 7200
        raw_signals.append(
            {"sym": "BTC", "entry_time": t, "exit_time": t + 3600, "dir": 1, "entry": 100.0, "exit": 110.0, "stop_dist": 5.0, "reason": "TP"}
        )
    for i in range(6, 8):
        t = 1_700_000_000 + i * 7200
        raw_signals.append(
            {"sym": "BTC", "entry_time": t, "exit_time": t + 3600, "dir": 1, "entry": 100.0, "exit": 60.0, "stop_dist": 20.0, "reason": "SL"}
        )
    res = run_backtest(raw_signals, cfg)
    assert res.is_metrics["total_return_pct"] > 0.0
    assert res.is_metrics["max_dd_pct"] == pytest.approx(0.0)
    assert res.oos_metrics["total_return_pct"] < 0.0
    assert res.oos_metrics["max_dd_pct"] > 0.0

    re_eng = RiskEngine(equity=5000.0)
    bad_long = re_eng.size_signal(direction=1, entry=100.0, stop=102.0, target=110.0, win_prob=0.7)
    assert bad_long.approved is False
    bad_nan = re_eng.size_signal(direction=1, entry=100.0, stop=98.0, target=float("nan"), win_prob=0.7)
    assert bad_nan.approved is False
    good = re_eng.size_signal(direction=1, entry=100.0, stop=99.0, target=105.0, win_prob=0.65)
    assert good.approved is True
    assert good.risk_usd <= 5000.0 * 0.01


def test_launcher_companion_state_and_owned_lock_unlink(tmp_path):
    """Custom --db-path uses companion .state.json without touching DEFAULT_STATE_PATH; foreign PID lock stays intact."""
    db_p = tmp_path / "isolated_sim.db"
    st_p = db_p.with_suffix(".state.json")
    st_p.write_text(json.dumps({"mode": "DRY", "updated_at": "2026-12-06T00:00:00Z", "active_setups": [{"sym": "SOLUSDT"}]}), encoding="utf-8")
    store = LiveTradeStore(db_p)
    try:
        payload = http_srv.build_live_engine_payload(store=store)
        assert payload["active_setups"][0]["sym"] == "SOLUSDT"
    finally:
        store.close()

    foreign_lock = tmp_path / "foreign.lock"
    foreign_lock.write_text("99999999\n", encoding="utf-8")
    launcher._unlink_lock_if_owned(foreign_lock)
    assert foreign_lock.exists()
    own_lock = tmp_path / "own.lock"
    own_lock.write_text(f"{launcher.os.getpid()}\n", encoding="utf-8")
    launcher._unlink_lock_if_owned(own_lock)
    assert not own_lock.exists()


def test_z2_executor_never_auto_switches_to_dry_on_dd_or_ttl_and_rearm_clears_anchor(tmp_path):
    """Z2LiveExecutor keeps MT5 LIVE execution enabled across drawdown/TTL unless manually toggled off."""
    from types import SimpleNamespace
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    store = LiveTradeStore(tmp_path / "no_auto_dry.db")
    try:
        store.enable_execution_on_boot(now_ts=1_800_000_000)
        assert store.get_execution_enabled() is True

        # Old DD peak + 6% drawdown + >12h TTL must NOT flip execution_enabled to DRY in Z2LiveExecutor
        store.check_and_enforce_breakers(2700.0, now_ts=1_800_000_010, dd_limit_pct=3.5, auto_disarm=False)
        armed, reason = store.check_and_enforce_breakers(
            2530.0, now_ts=1_800_050_000, dd_limit_pct=3.5, auto_disarm=False
        )
        assert armed is True and reason is None
        assert store.get_execution_enabled() is True

        # Re-arming clears stale dd_anchor so even auto_disarm=True starts fresh at current equity
        store.set_execution_enabled(False, actor="op", now_ts=1_800_050_010)
        store.set_execution_enabled(True, actor="op", now_ts=1_800_050_020)
        assert store.get_kv("dd_anchor") is None
        armed2, reason2 = store.check_and_enforce_breakers(2530.0, now_ts=1_800_050_030, dd_limit_pct=3.5, auto_disarm=True)
        assert armed2 is True and reason2 is None

        # Z2LiveExecutor default auto_disarm_breakers is False
        class DummyMT5:
            TRADE_RETCODE_DONE = 10009
            TRADE_RETCODE_PLACED = 10008
            def initialize(self, **kw): return True
            def account_info(self):
                return SimpleNamespace(login=12198074, currency="USD", equity=2530.0, balance=2600.0, margin_free=100.0, margin_level=200.0, trade_allowed=True)
            def terminal_info(self): return SimpleNamespace(trade_allowed=True)
            def positions_get(self): return []
            def orders_get(self): return []
            def history_deals_get(self, *a, **kw): return []
        exe = Z2LiveExecutor(store=store, mt5_mod=DummyMT5())
        assert exe.auto_disarm_breakers is False
        store.set_kv("dd_anchor", {"day": "2027-01-15", "peak_eq": 2700.0, "last_eq": 2530.0})
        res = exe.step(signals=[], closed_bars_by_sym={}, now_ts=1_800_050_040)
        assert res["execution_enabled"] is True
        assert res["mode"] == "LIVE"
        assert store.get_execution_enabled() is True
    finally:
        store.close()
