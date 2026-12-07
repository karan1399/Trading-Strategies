"""Comprehensive regression tests for Dry-Run Desk, Structured Audit Logs, and Multi-TF Parquet/OI pipeline."""
from __future__ import annotations

import http.client
import json
import threading
from pathlib import Path

import pytest

from liquidation_terminal.engine.liq_fp_live_engine import (
    LiqFpLiveEngine,
    build_expanded_universe,
    fetch_closed_tf_bars_and_oi,
)
from liquidation_terminal.engine.live_trade_store import LiveTradeStore
from liquidation_terminal.server import inhouse_liq_server as server


def test_dry_trade_lifecycle_audit_logs_and_live_isolation(tmp_path: Path) -> None:
    store = LiveTradeStore(tmp_path / "dry_test.db")
    assert store.get_paper_equity_usd() == pytest.approx(10000.0)
    res_eq = store.set_paper_equity_usd(25000.0, actor="pytest")
    assert res_eq["paper_equity_usd"] == pytest.approx(25000.0)
    assert store.get_paper_equity_usd() == pytest.approx(25000.0)
    with pytest.raises(ValueError):
        store.set_paper_equity_usd(50.0)

    # Record one LIVE trade (must remain untouched by all dry actions)
    live_id = store.record_trade_entry(
        trade_key="LIVE:BTCUSDT:4H:WT_LIQ_TREND_CONT:100",
        mode="LIVE", sym="BTCUSDT", mt5_symbol="BTCUSD.pi", tf="4H",
        setup_type="WT_LIQ_TREND_CONT", side="long", lots=0.01,
        entry_price=60000.0, sl_price=58800.0, tp_price=63600.0,
        risk_usd=12.0, expected_r=1.4, opened_ts=1_790_000_000,
    )

    # Stage a LIMIT DRY trade -> fill -> adverse excursion -> Chandelier trail -> manual close
    dry_id = store.record_trade_entry(
        trade_key="DRY:DOTUSDT:1H:WT_LIQ_1H_CONT:200",
        mode="DRY", sym="DOTUSDT", mt5_symbol="DOTUSD.pi", tf="1H",
        setup_type="WT_LIQ_1H_CONT", side="long", lots=0.10,
        entry_price=5.00, sl_price=4.80, tp_price=5.60,
        risk_usd=20.0, expected_r=1.1, opened_ts=1_790_000_100,
        order_type="LIMIT", trail_rule="CHANDELIER_35", closed_atr=0.08,
        opened_bar_cts=1_790_000_000,
    )
    snap0 = store.get_dashboard_snapshot()
    assert snap0["pnl_summary"]["dry_pending"] == 1
    assert snap0["dry_book_risk_usd"] == pytest.approx(20.0)

    # 1. Fill passive limit on dip to 4.95 (MAE -0.25R) and close at 5.05
    store.update_open_marks(
        {"DOTUSDT": {"price": 5.05, "high": 5.08, "low": 4.95, "atr14": 0.08, "bar_close_ts": 1_790_003_600}},
        now_ts=1_790_003_600,
    )
    # 2. Next 1H bar rallies to 5.45 (+2.25R) -> triggers Chandelier stop ratchet + DRY_TRAIL log
    store.update_open_marks(
        {"DOTUSDT": {"price": 5.40, "high": 5.45, "low": 5.04, "atr14": 0.08, "bar_close_ts": 1_790_007_200}},
        now_ts=1_790_007_200,
        tf_quotes={("DOTUSDT", "1H"): {"price": 5.40, "high": 5.45, "low": 5.04, "atr14": 0.08, "bar_close_ts": 1_790_007_200}},
    )
    row_open = [t for t in store.get_trades(mode="DRY") if t["id"] == dry_id][0]
    assert row_open["status"] == "DRY_OPEN"
    assert row_open["mae_r"] <= -0.24
    assert row_open["max_r"] >= 2.20
    assert row_open["trail_sl"] > 5.00

    # 3. Manual close at 5.35 (+1.75R = +$35.00 gross)
    cl_res = store.manual_close_dry_trade(dry_id, exit_price=5.35, actor="pytest")
    assert cl_res["status"] == "DRY_CLOSED"
    assert cl_res["realized_r"] == pytest.approx(1.75, abs=0.01)
    assert cl_res["realized_pnl_usd"] == pytest.approx(35.0, abs=0.2)

    # Refuses closing LIVE trade through dry close helper
    with pytest.raises(ValueError, match="DRY mode"):
        store.manual_close_dry_trade(live_id)

    snap1 = store.get_dashboard_snapshot()
    ev_types = {lg["event_type"] for lg in snap1["trading_logs"]}
    assert {"CONFIG", "DRY_FILL", "DRY_TRAIL", "CLOSE"} <= ev_types
    assert snap1["paper_net_equity_usd"] == pytest.approx(25035.0, abs=0.2)
    assert any(sb["setup_type"] == "WT_LIQ_1H_CONT" and sb["wins"] == 1 for sb in snap1["strategy_breakdown"])

    # Clear dry ledger removes DRY rows only, preserving LIVE row
    clr = store.clear_dry_ledger(actor="pytest")
    assert clr["deleted_dry_trades"] == 1
    assert len(store.get_trades(mode="DRY")) == 0
    assert len(store.get_trades(mode="LIVE")) == 1


def test_historical_mt5_1h_and_4h_oi_parquet_resolution(tmp_path: Path) -> None:
    # Verify real workspace parquets resolve 1H bars + 4H OI without fallback/missing bars
    bars_4h, oi_4h = fetch_closed_tf_bars_and_oi("DOTUSDT", tf_sec=14400, days=65, use_live_rest=False, now_ts=1_796_428_800)
    bars_1h, oi_1h = fetch_closed_tf_bars_and_oi("DOTUSDT", tf_sec=3600, days=45, use_live_rest=False, now_ts=1_796_428_800)
    assert len(bars_4h) >= 245
    assert len(bars_1h) >= 245
    assert sum(1 for v in oi_4h if v > 0) >= int(0.95 * len(oi_4h))
    assert sum(1 for v in oi_1h if v > 0) >= int(0.90 * len(oi_1h))

    store = LiveTradeStore(tmp_path / "scan.db")
    sub_univ = {k: v for k, v in build_expanded_universe().items() if k in ("BTCUSDT", "DOTUSDT", "LINKUSDT", "XAUUSDT")}
    eng = LiqFpLiveEngine(
        state_path=tmp_path / "state.json",
        live=False,
        universe=sub_univ,
        store=store,
        setup_allowlist={"WT_LIQ_TREND_CONT", "WT_LIQ_1H_CONT", "EMA_SHELF_LIQ_BOUNCE"},
        runner_mode=True,
        live_shelf_fetch=False,
    )
    st = eng.step_once(now_ts=1_796_428_800, dry=True, force_log=True)
    assert st["scan_summary"]["insufficient_bars"] == 0
    scanned_tfs = {(x.get("sym"), x.get("tf")) for x in st["active_setups"]}
    assert scanned_tfs == {
        ("BTCUSDT", "4H"), ("BTCUSDT", "1H"),
        ("DOTUSDT", "4H"), ("DOTUSDT", "1H"),
        ("LINKUSDT", "4H"), ("LINKUSDT", "1H"),
        ("XAUUSDT", "4H"),
    }
    assert st["scan_summary"]["total_slots"] >= 7  # 3 crypto * 2 TFs + XAU 4H (may evaluate >1 candidate per bar)
    snap = store.get_dashboard_snapshot()
    assert not [lg for lg in snap["trading_logs"] if lg["event_type"] == "DRIFT"]
    assert any(lg["event_type"] == "SCAN" for lg in snap["trading_logs"])


def test_dry_action_http_endpoint_security_and_ui_only_compatibility(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = LiveTradeStore(tmp_path / "http_dry.db")
    monkeypatch.setattr(server, "get_live_store", lambda: store)
    monkeypatch.setattr(server.ReusableThreadingHTTPServer, "execution_control_enabled", False)

    srv = server.ReusableThreadingHTTPServer(("127.0.0.1", 0), server.LiqHandler)
    worker = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    worker.start()

    def post_dry(body: dict, headers: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
        hdrs = {"Content-Type": "application/json", "X-Terminal-Token": server.get_csrf_token()}
        if headers:
            hdrs.update(headers)
        try:
            conn.request("POST", "/api/liq/live-engine/dry-action", body=json.dumps(body), headers=hdrs)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    try:
        # 1. Security boundaries: bad CSRF & cross-origin rejected
        assert post_dry({"action": "set_paper_equity", "paper_equity_usd": 15000}, {"X-Terminal-Token": "bad"})[0] == 403
        assert post_dry({"action": "set_paper_equity", "paper_equity_usd": 15000}, {"Origin": "http://evil.example"})[0] == 403

        # 2. Invalid bracket rejected
        code_bad, _ = post_dry({
            "action": "stage_paper", "sym": "DOT", "tf": "1H", "side": "long",
            "entry": 5.0, "sl": 5.2, "tp": 5.8,
        })
        assert code_bad == 400

        # 3. Valid paper staging, equity update, close & clear work cleanly even in UI-only mode
        code_eq, j_eq = post_dry({"action": "set_paper_equity", "paper_equity_usd": 20000})
        assert code_eq == 200 and j_eq["paper_equity_usd"] == pytest.approx(20000.0)
        assert j_eq["execution_enabled"] is False

        code_st, j_st = post_dry({
            "action": "stage_paper", "sym": "DOT", "tf": "1H", "side": "buy",
            "entry": 5.0, "sl": 4.8, "tp": 5.5, "setup_type": "S27_VWAP_MR",
        })
        assert code_st == 200 and j_st["staged_trade_id"] > 0
        tid = j_st["staged_trade_id"]

        code_cl, j_cl = post_dry({"action": "close_trade", "trade_id": tid, "exit_price": 5.4})
        assert code_cl == 200
        assert j_cl["pnl_summary"]["dry_closed_pnl_usd"] > 0

        code_clr, j_clr = post_dry({"action": "clear_dry_trades"})
        assert code_clr == 200 and j_clr["pnl_summary"]["dry_trades"] == 0
    finally:
        srv.shutdown()
        srv.server_close()
        worker.join(timeout=3)
