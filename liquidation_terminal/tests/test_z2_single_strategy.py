from __future__ import annotations

import http.client
import json
import math
import threading
import time
import urllib.request
from pathlib import Path

from liquidation_terminal.engine import liq_z2_tracker as z2_mod
from liquidation_terminal.engine.live_trade_store import LiveTradeStore
from liquidation_terminal.server import inhouse_liq_engine as eng_mod
from liquidation_terminal.server import inhouse_liq_server as srv_mod
from liquidation_terminal.server.inhouse_liq_server import LiqHandler, ReusableThreadingHTTPServer


def _seed_z2_signal(
    sym: str = "ETH",
    side: str = "short",
    confirm_bar_at: int = 1_760_000_400,
    entry: float = 2000.0,
    sl: float = 2040.0,
    tp: float = 1880.0,
    status: str = "RUNNING",
    liq_usd: float = 12_500_000.0,
    fr_bps: float | None = 1.2,
    z_score: float = 2.4,
) -> dict:
    out = {
        "sym": sym,
        "side": side,
        "spikeAt": confirm_bar_at - 1800,
        "confirmBarAt": confirm_bar_at,
        "confirmedAt": confirm_bar_at + 1800,
        "confirmClose": entry,
        "sl": sl,
        "tp2r": tp,
        "atr": 20.0,
        "zScore": z_score,
        "liquidationUsd": liq_usd,
        "tradeStatus": status,
        "risk_usd": 6.0,
    }
    if fr_bps is not None:
        out["frBps"] = fr_bps
    return out


def test_archive_legacy_non_z2_dry_trades_keeps_live_and_z2_untouched(tmp_path: Path) -> None:
    store = LiveTradeStore(tmp_path / "trades.db")
    try:
        now = 1_760_100_000
        # Simulate prior v1 migration flag already set on legacy 30M_LIQ_Z2_4H_E89 ledger
        store.set_kv("z2_exclusive_migrated_v1", True)
        store.set_kv("dry_profile", "Z2_30M_ONLY")

        # Legacy OPEN & CLOSED DRY P3 + old Z2_4H_E89 trades
        store.record_trade_entry(
            trade_key="DRY:BTC:15M:PILLAR_CASCADE_MOM:short:100",
            mode="DRY",
            sym="BTC",
            mt5_symbol="BTCUSD",
            tf="15M",
            setup_type="PILLAR_CASCADE_MOM",
            side="short",
            lots=0.01,
            entry_price=50000.0,
            sl_price=50500.0,
            tp_price=48500.0,
            risk_usd=6.0,
            expected_r=2.5,
            opened_ts=now - 3600,
        )
        store.record_trade_entry(
            trade_key="DRY:ETH:30M:30M_LIQ_Z2_4H_E89:long:150",
            mode="DRY",
            sym="ETH",
            mt5_symbol="ETHUSD",
            tf="30M",
            setup_type="30M_LIQ_Z2_4H_E89",
            side="long",
            lots=0.01,
            entry_price=2000.0,
            sl_price=1960.0,
            tp_price=2100.0,
            risk_usd=6.0,
            expected_r=2.5,
            opened_ts=now - 3000,
        )
        closed_id = store.record_trade_entry(
            trade_key="DRY:SOL:1H:WT_LIQ_1H_CONT:long:200",
            mode="DRY",
            sym="SOL",
            mt5_symbol="SOLUSD",
            tf="1H",
            setup_type="WT_LIQ_1H_CONT",
            side="long",
            lots=0.01,
            entry_price=100.0,
            sl_price=95.0,
            tp_price=112.5,
            risk_usd=6.0,
            expected_r=2.5,
            opened_ts=now - 7200,
        )
        store.manual_close_dry_trade(closed_id, exit_price=105.0, now_ts=now - 3000)

        # Active LIVE trade must NEVER be touched
        live_id = store.record_trade_entry(
            trade_key="LIVE:EURUSD:H1:MANUAL:long:300",
            mode="LIVE",
            sym="EURUSD",
            mt5_symbol="EURUSD",
            tf="H1",
            setup_type="MANUAL",
            side="long",
            lots=0.01,
            entry_price=1.1000,
            sl_price=1.0950,
            tp_price=1.1125,
            risk_usd=5.0,
            expected_r=2.5,
            opened_ts=now - 1800,
        )

        # 30M_LIQ_Z2_SH DRY trade must remain DRY_OPEN
        store.sync_z2_trades([_seed_z2_signal(sym="ETH", confirm_bar_at=now - 3600)], now_ts=now)

        archived = store.archive_legacy_non_z2_dry_trades(now_ts=now)
        assert archived == 3
        assert store.get_kv("dry_profile") == "Z2_SH_CRYPTO_4HE89"
        assert store.get_kv("z2_sh_migrated_v1") is True
        assert store.get_kv("active_z2_setup") == "30M_LIQ_Z2_SH"
        # Idempotent second run returns 0
        assert store.archive_legacy_non_z2_dry_trades(now_ts=now + 60) == 0

        all_live = store.get_trades(limit=50, mode="LIVE")
        assert len(all_live) == 1 and int(all_live[0]["id"]) == live_id
        assert all_live[0]["status"] == "OPEN"

        snap = store.get_dashboard_snapshot()
        db_statuses = {r["setup_type"]: r["status"] for r in snap["db_trades"]}
        assert "PILLAR_CASCADE_MOM" not in db_statuses
        assert "WT_LIQ_1H_CONT" not in db_statuses
        assert "30M_LIQ_Z2_4H_E89" not in db_statuses
        assert db_statuses.get("30M_LIQ_Z2_SH") == "DRY_OPEN"

        pnl = store.get_dry_pnl_summary()
        assert pnl["dry_closed_pnl_usd"] == 0.0
        assert pnl["dry_total_pnl_usd"] == 0.0
        assert pnl["dry_open"] == 1
    finally:
        store.close()


def test_reconcile_open_z2_trades_downtime_catchup(tmp_path: Path, monkeypatch) -> None:
    store = LiveTradeStore(tmp_path / "z2_catchup.db")
    try:
        cb = 1_760_000_400
        # Top-3 Crypto Short cluster on bar `cb` ($2.00 each) + 1 Crypto Short on next bar `cb + 1800` ($6.00)
        sigs = [
            _seed_z2_signal(sym="BTC", side="short", confirm_bar_at=cb, entry=50000.0, sl=51000.0, tp=47000.0, liq_usd=30_000_000.0),
            _seed_z2_signal(sym="ETH", side="short", confirm_bar_at=cb, entry=2000.0, sl=2040.0, tp=1880.0, liq_usd=20_000_000.0),
            _seed_z2_signal(sym="SOL", side="short", confirm_bar_at=cb, entry=100.0, sl=104.0, tp=88.0, liq_usd=10_000_000.0),
            _seed_z2_signal(sym="XRP", side="short", confirm_bar_at=cb + 1800, entry=1.0, sl=1.1, tp=0.7, liq_usd=8_000_000.0),
        ]
        sync_res = store.sync_z2_trades(sigs, risk_usd=6.0, now_ts=cb + 1800)
        assert sync_res["inserted"] == 4

        now_after_downtime = cb + 5 * 1800 + 60
        kline_map = {
            # BTC short: bar 1 reaches 3.0R TP (47000) -> FULL_TP_HIT (+$6.00 on $2.00 risk)
            "BTC": [
                {"time": cb + 1800, "open": 49900.0, "high": 50100.0, "low": 46900.0, "close": 47100.0},
            ],
            # ETH short: bar 1 hits +1.35R (1946 <= 1950), bar 2 reverses through SL (2040) -> SUDO_TP_HIT (-$2.00, NO BE lock!)
            "ETH": [
                {"time": cb + 1800, "open": 2000.0, "high": 2008.0, "low": 1946.0, "close": 1960.0},
                {"time": cb + 3600, "open": 1960.0, "high": 2045.0, "low": 1958.0, "close": 2042.0},
            ],
            # SOL short: bar 1 hits SL directly (104.5 >= 104) -> SL_HIT without SUDO_TP
            "SOL": [
                {"time": cb + 1800, "open": 100.0, "high": 104.5, "low": 99.0, "close": 104.2},
            ],
            # XRP short (opened at cb + 1800): bar at cb+3600 touches +1.4R (0.86), bar at cb+5400 pulls back to 0.96 -> stays DRY_OPEN w/ sudo_tp_hit=1
            "XRP": [
                {"time": cb + 3600, "open": 1.0, "high": 1.01, "low": 0.86, "close": 0.90},
                {"time": cb + 5400, "open": 0.90, "high": 0.99, "low": 0.89, "close": 0.96},
            ],
        }

        monkeypatch.setattr(
            z2_mod,
            "load_hybrid_klines_and_oi",
            lambda sym, tf, win, include_live_stats=False: (kline_map[sym], [], {}),
        )
        res = z2_mod.reconcile_open_z2_trades(store, now_ts=now_after_downtime, max_workers=1)
        assert res["checked"] == 4
        assert res["closed"] == 3

        snap = store.get_z2_state_snapshot(limit=50)
        by_sym = {r["sym"]: r for r in snap["z2_trades"]}
        assert by_sym["BTC"]["status"] == "DRY_CLOSED"
        assert by_sym["BTC"]["exit_reason"] == "FULL_TP_HIT"
        assert by_sym["BTC"]["realized_r"] == 3.0
        assert by_sym["BTC"]["risk_usd"] == 2.0
        assert by_sym["BTC"]["realized_pnl_usd"] == 6.0
        assert by_sym["BTC"]["sudo_tp_hit"] == 1

        assert by_sym["ETH"]["status"] == "DRY_CLOSED"
        assert by_sym["ETH"]["exit_reason"] == "SUDO_TP_HIT"
        assert by_sym["ETH"]["realized_r"] == -1.0
        assert by_sym["ETH"]["realized_pnl_usd"] == -2.0
        assert by_sym["ETH"]["sudo_tp_hit"] == 1
        assert by_sym["ETH"]["max_r"] >= 1.25

        assert by_sym["SOL"]["status"] == "DRY_CLOSED"
        assert by_sym["SOL"]["exit_reason"] == "SL_HIT"
        assert by_sym["SOL"]["realized_r"] == -1.0
        assert by_sym["SOL"]["sudo_tp_hit"] == 0

        assert by_sym["XRP"]["status"] == "DRY_OPEN"
        assert by_sym["XRP"]["risk_usd"] == 6.0
        assert by_sym["XRP"]["sudo_tp_hit"] == 1
        assert by_sym["XRP"]["max_r"] >= 1.25

        stats = {r["sym"]: r for r in snap["z2_asset_stats"]}
        assert stats["BTC"]["full_tp"] == 1 and stats["BTC"]["wr_pct"] == 100.0
        assert stats["ETH"]["sudo_only_sl"] == 1 and stats["ETH"]["sudo_rate_pct"] == 100.0
        assert stats["SOL"]["sl"] == 1 and stats["SOL"]["sudo_rate_pct"] == 0.0
        assert stats["XRP"]["running"] == 1 and stats["XRP"]["sudo_tp"] == 1
        assert all("BE @" not in s["hint"] for s in snap["z2_asset_stats"])
        assert "cost_usd" in stats["BTC"]
    finally:
        store.close()


def test_mark_dry_ticks_latches_sudo_tp_and_closes_live_z2_outcomes(tmp_path: Path) -> None:
    store = LiveTradeStore(tmp_path / "ticks.db")
    try:
        cb = int(time.time()) - 3600
        store.sync_z2_trades(
            [
                _seed_z2_signal(sym="ETH", side="short", confirm_bar_at=cb, entry=2000.0, sl=2040.0, tp=1880.0),
                _seed_z2_signal(sym="SOL", side="short", confirm_bar_at=cb, entry=100.0, sl=104.0, tp=88.0),
                _seed_z2_signal(sym="BTC", side="short", confirm_bar_at=cb, entry=50000.0, sl=51000.0, tp=47000.0),
            ],
            risk_usd=6.0,
            now_ts=cb + 1800,
        )
        # Tick 1: ETH reaches +1.35R (latches sudo_tp_hit), SOL pulls adverse, BTC hits 3.0R TP
        t1 = store.mark_dry_ticks({"ETH": 1946.0, "SOL": 101.0, "BTC": 46900.0})
        by_sym_t1 = {t["sym"]: t for t in t1}
        assert by_sym_t1["ETH"]["status"] == "DRY_OPEN"
        assert by_sym_t1["ETH"]["sudo_tp_hit"] is True
        assert by_sym_t1["ETH"]["max_r"] >= 1.3
        assert by_sym_t1["BTC"]["status"] == "DRY_CLOSED"
        assert by_sym_t1["BTC"]["exit_reason"] == "FULL_TP_HIT"
        assert by_sym_t1["BTC"]["realized_r"] == 3.0

        # Tick 2: ETH crosses SL after sudo latch -> SUDO_TP_HIT; SOL crosses SL without latch -> SL_HIT
        t2 = store.mark_dry_ticks({"ETH": 2042.0, "SOL": 105.0})
        by_sym_t2 = {t["sym"]: t for t in t2}
        assert by_sym_t2["ETH"]["status"] == "DRY_CLOSED"
        assert by_sym_t2["ETH"]["exit_reason"] == "SUDO_TP_HIT"
        assert by_sym_t2["SOL"]["status"] == "DRY_CLOSED"
        assert by_sym_t2["SOL"]["exit_reason"] == "SL_HIT"
    finally:
        store.close()


def test_http_z2_sync_and_live_engine_z2_payload(tmp_path: Path, monkeypatch) -> None:
    store = LiveTradeStore(tmp_path / "http_z2.db")
    monkeypatch.setattr(srv_mod, "get_live_store", lambda: store)
    monkeypatch.setattr(srv_mod, "_resolve_dry_marks", lambda _st: {"ETH": 1950.0})
    srv_mod.invalidate_live_engine_cache()

    srv = ReusableThreadingHTTPServer(("127.0.0.1", 0), LiqHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        cb = int(time.time()) - 3600
        body_bytes = json.dumps({"signals": [_seed_z2_signal(sym="ETH", confirm_bar_at=cb)]}).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        conn.request(
            "POST",
            "/api/liq/z2-sync",
            body=body_bytes,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Type": "application/json",
                "X-Terminal-Token": srv_mod._SESSION_CSRF_TOKEN,
            },
        )
        r_sync = conn.getresponse()
        sync_payload = json.loads(r_sync.read().decode("utf-8"))
        assert r_sync.status == 200
        assert sync_payload["ok"] is True
        assert sync_payload["sync"]["inserted"] == 1
        assert len(sync_payload["z2_trades"]) == 1
        assert sync_payload["z2_trades"][0]["sudo_tp_hit"] == 1
        assert len(sync_payload["z2_asset_stats"]) == 1
        assert sync_payload["summary"]["dry_open"] == 1

        conn.request("GET", "/api/liq/live-engine", headers={"Host": "127.0.0.1"})
        r_eng = conn.getresponse()
        eng_payload = json.loads(r_eng.read().decode("utf-8"))
        assert r_eng.status == 200
        assert len(eng_payload["z2_trades"]) == 1
        assert len(eng_payload["z2_asset_stats"]) == 1
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
        srv_mod.invalidate_live_engine_cache()
        store.close()


def test_transport_failure_requires_4_hosts_and_recovers_in_8s() -> None:
    if urllib.request.urlopen is not eng_mod._ORIG_ENG_URLOPEN:
        return
    eng_mod._record_transport_success()
    try:
        # 3 distinct hosts stay below the 4-host cooldown trigger
        for h in ("https://h1.example.com/a", "https://h2.example.com/b", "https://h3.example.com/c"):
            eng_mod._record_transport_failure(h)
        assert eng_mod.is_outbound_exchange_reachable() is True

        # 4th distinct failing host within 10s triggers <= 8s cooldown
        t_before = time.time()
        eng_mod._record_transport_failure("https://h4.example.com/d")
        assert eng_mod.is_outbound_exchange_reachable() is False
        cooldown_span = eng_mod._OUTBOUND_FIREWALLED_UNTIL - t_before
        assert 5.0 <= cooldown_span <= 9.0

        # Transport recovery clears firewall lock immediately
        eng_mod._record_transport_success()
        assert eng_mod.is_outbound_exchange_reachable() is True
    finally:
        eng_mod._record_transport_success()


def test_z2_cluster_cap_top3_and_order_independence(tmp_path: Path) -> None:
    store_inc = LiveTradeStore(tmp_path / "inc.db")
    store_batch = LiveTradeStore(tmp_path / "batch.db")
    try:
        cb = 1_760_000_400
        # 5 same-bar shorts; AVAX & SOL tie on liq_usd -> AVAX ranks above SOL via sym ASC!
        s_btc = _seed_z2_signal(sym="BTC", confirm_bar_at=cb, entry=50000.0, sl=51000.0, tp=47000.0, status="TP", liq_usd=25_000_000.0)
        s_eth = _seed_z2_signal(sym="ETH", confirm_bar_at=cb, entry=2000.0, sl=2040.0, tp=1880.0, status="RUNNING", liq_usd=15_000_000.0)
        s_avax = _seed_z2_signal(sym="AVAX", confirm_bar_at=cb, entry=20.0, sl=20.4, tp=18.8, status="SL", liq_usd=5_000_000.0)
        s_sol = _seed_z2_signal(sym="SOL", confirm_bar_at=cb, entry=100.0, sl=104.0, tp=88.0, status="TP", liq_usd=5_000_000.0)
        s_doge = _seed_z2_signal(sym="DOGE", confirm_bar_at=cb, entry=0.2, sl=0.21, tp=0.17, status="RUNNING", liq_usd=2_000_000.0)

        # Incremental arrivals: DOGE + SOL ($3 each) -> AVAX ($2 each) -> ETH + BTC (BTC/ETH/AVAX Top-3, SOL/DOGE capped)
        store_inc.sync_z2_trades([s_doge, s_sol], risk_usd=6.0, now_ts=cb + 1800)
        store_inc.sync_z2_trades([s_avax], risk_usd=6.0, now_ts=cb + 1800)
        store_inc.sync_z2_trades([s_eth, s_btc], risk_usd=6.0, now_ts=cb + 1800)

        # Single-batch in canonical order
        store_batch.sync_z2_trades([s_btc, s_eth, s_avax, s_sol, s_doge], risk_usd=6.0, now_ts=cb + 1800)

        snap_inc = {r["sym"]: r for r in store_inc.get_z2_state_snapshot()["z2_trades"]}
        snap_batch = {r["sym"]: r for r in store_batch.get_z2_state_snapshot()["z2_trades"]}
        assert set(snap_inc.keys()) == set(snap_batch.keys()) == {"BTC", "ETH", "AVAX", "SOL", "DOGE"}
        for sym in snap_inc:
            for col in ("status", "risk_usd", "realized_pnl_usd", "unrealized_pnl_usd", "est_cost_usd", "exit_reason", "cluster_rank", "cluster_size"):
                assert snap_inc[sym][col] == snap_batch[sym][col], f"{sym}.{col} mismatch"

        assert snap_inc["BTC"]["cluster_rank"] == 1 and snap_inc["BTC"]["risk_usd"] == 2.0 and snap_inc["BTC"]["realized_pnl_usd"] == 6.0
        assert snap_inc["ETH"]["cluster_rank"] == 2 and snap_inc["ETH"]["risk_usd"] == 2.0 and snap_inc["ETH"]["status"] == "DRY_OPEN"
        assert snap_inc["AVAX"]["cluster_rank"] == 3 and snap_inc["AVAX"]["risk_usd"] == 2.0 and snap_inc["AVAX"]["realized_pnl_usd"] == -2.0
        assert snap_inc["SOL"]["cluster_rank"] == 4 and snap_inc["SOL"]["status"] == "DRY_CAPPED"
        assert snap_inc["SOL"]["risk_usd"] == 0.0 and snap_inc["SOL"]["realized_pnl_usd"] == 0.0 and snap_inc["SOL"]["est_cost_usd"] == 0.0
        assert snap_inc["SOL"]["exit_reason"] == "CLUSTER_CAPPED"
        assert snap_inc["DOGE"]["cluster_rank"] == 5 and snap_inc["DOGE"]["status"] == "DRY_CAPPED"

        # Asset stats and summary exclude DRY_CAPPED rows cleanly
        pnl_sum = store_inc.get_dry_pnl_summary()
        assert pnl_sum["dry_open"] == 1
        assert pnl_sum["dry_closed"] == 2
        assert pnl_sum["dry_closed_pnl_usd"] == 4.0  # +6.0 BTC - 2.0 AVAX
        stats_by_sym = {s["sym"]: s for s in store_inc.get_z2_state_snapshot()["z2_asset_stats"]}
        assert "SOL" not in stats_by_sym and "DOGE" not in stats_by_sym
    finally:
        store_inc.close()
        store_batch.close()


def test_z2_notional_10bps_cost_and_sudo_exit_reason_heal(tmp_path: Path) -> None:
    store = LiveTradeStore(tmp_path / "cost_and_bug3.db")
    try:
        cb = 1_760_000_400
        # 2.0% SL on $6.00 risk => $300 notional => 10 bps RT = $0.30 (NOT flat $0.21)
        sig = _seed_z2_signal(sym="ETH", confirm_bar_at=cb, entry=2000.0, sl=2040.0, tp=1880.0, status="SL", fr_bps=1.45)
        store.sync_z2_trades([sig], risk_usd=6.0, now_ts=cb + 1800)

        snap = store.get_z2_state_snapshot()
        row = snap["z2_trades"][0]
        assert row["est_cost_usd"] == 0.30
        assert row["fr_bps"] == 1.45
        assert row["expected_r"] == 3.0
        assert snap["z2_asset_stats"][0]["cost_usd"] == 0.30

        # Simulate Bug 3b: closed SL_HIT row later acquires sudo_tp_hit=1 (or already had stale SL_HIT w/ sudo_tp_hit=1)
        with store._lock:
            store._conn.execute(
                "UPDATE trades SET exit_reason='SL_HIT', trail_phase='SL_HIT', sudo_tp_hit=1, max_r=1.45 WHERE id=?",
                (int(row["id"]),),
            )
            store._conn.commit()
        res_heal = store.sync_z2_trades([sig], risk_usd=6.0, now_ts=cb + 3600)
        assert res_heal["updated"] >= 1
        healed = store.get_z2_state_snapshot()["z2_trades"][0]
        assert healed["exit_reason"] == "SUDO_TP_HIT"
    finally:
        store.close()


def test_z2_all_asset_universe_and_tracker_defaults(tmp_path: Path, monkeypatch) -> None:
    assert len(z2_mod.ALL_Z2_SYMBOLS) == 112
    assert len(z2_mod.DEFAULT_Z2_CRYPTO_SYMS) == 112
    assert z2_mod.Z2_SETUP_TYPE == "30M_LIQ_Z2_SH"
    assert z2_mod.Z2_SHORT_ONLY is False
    assert z2_mod.Z2_ALLOWLIST_ENABLED is True
    assert len(z2_mod.Z2_ALLOWLIST_SYMBOLS) == 36
    assert len(z2_mod.Z2_ALLOWLIST_PAIRS) == 36
    assert z2_mod.is_z2_allowlisted("AVAX", "short") is True
    assert z2_mod.is_z2_allowlisted("BTC", "short") is True
    assert z2_mod.is_z2_allowlisted("BTC", "long") is False
    assert z2_mod.is_z2_allowlisted("ZEC", "long") is True
    assert z2_mod.is_z2_allowlisted("USDJPY", "long") is False
    assert z2_mod.is_z2_allowlisted("INJ", "short") is False
    assert z2_mod.Z2_SL_ATR_MULT == 1.25
    assert z2_mod.Z2_TP_R == 3.0
    assert z2_mod.Z2_USE_FUNDING_GATE is False
    assert z2_mod.Z2_MIN_FUNDING_RATE is None
    assert "PAXG" in z2_mod.ALL_Z2_SYMBOLS
    assert "USDJPY" in z2_mod.ALL_Z2_SYMBOLS
    assert "XAU" in z2_mod.ALL_Z2_SYMBOLS
    assert "NVDA" in z2_mod.ALL_Z2_SYMBOLS
    assert "HYPE" in z2_mod.ALL_Z2_SYMBOLS

    for ok_sym in ("BTC", "ETHUSDT", "HYPE", "1000PEPE", "PAXG", "EURUSD", "EURUSD.pi", "USDJPY", "XAU", "CL", "SPY", "QQQ", "NVDA", "SPCX", "TEST"):
        assert z2_mod.is_z2_eligible_symbol(ok_sym) is True
        assert z2_mod.is_z2_crypto_symbol(ok_sym) is True
    assert z2_mod.is_z2_eligible_symbol("") is False

    store = LiveTradeStore(tmp_path / "tracker.db")
    try:
        tr = z2_mod.LiqZ2DryTracker(store)
        assert tr.symbols == list(z2_mod.Z2_ALLOWLIST_SYMBOLS)

        # Verify sync_z2_trades(allowed_pairs) & archive_disallowed_z2_trades enforce the curated 36-pair allowlist
        t_bar = 1_760_000_000 - (1_760_000_000 % 1800)
        raw_sigs = [
            {"sym": "AVAX", "side": "short", "spikeAt": t_bar, "confirmBarAt": t_bar + 1800, "confirmedAt": t_bar + 3600, "confirmClose": 25.0, "sl": 26.0, "tp2r": 22.0, "liquidationUsd": 1e6},
            {"sym": "ZEC", "side": "long", "spikeAt": t_bar, "confirmBarAt": t_bar + 1800, "confirmedAt": t_bar + 3600, "confirmClose": 50.0, "sl": 48.0, "tp2r": 56.0, "liquidationUsd": 8e5},
            {"sym": "EURUSD", "side": "long", "spikeAt": t_bar, "confirmBarAt": t_bar + 1800, "confirmedAt": t_bar + 3600, "confirmClose": 1.05, "sl": 1.04, "tp2r": 1.08, "liquidationUsd": 5e5},
            {"sym": "BTC", "side": "long", "spikeAt": t_bar, "confirmBarAt": t_bar + 1800, "confirmedAt": t_bar + 3600, "confirmClose": 50000.0, "sl": 49000.0, "tp2r": 53000.0, "liquidationUsd": 9e5},
        ]
        # Insert all 4 unfiltered first, then apply archive_disallowed_z2_trades
        store.sync_z2_trades(raw_sigs, setup_type=z2_mod.Z2_SETUP_TYPE, now_ts=t_bar + 4000)
        assert len(store.get_z2_state_snapshot()["z2_trades"]) == 4
        archived = store.archive_disallowed_z2_trades(z2_mod.Z2_ALLOWLIST_PAIRS, keep_setup=z2_mod.Z2_SETUP_TYPE, now_ts=t_bar + 4100)
        assert archived == 2
        kept = {(r["sym"], r["side"]) for r in store.get_z2_state_snapshot()["z2_trades"]}
        assert kept == {("AVAX", "short"), ("ZEC", "long")}

        # Subsequent allowlisted sync ignores disallowed signals
        store.sync_z2_trades(raw_sigs, setup_type=z2_mod.Z2_SETUP_TYPE, allowed_pairs=z2_mod.Z2_ALLOWLIST_PAIRS, now_ts=t_bar + 4200)
        assert {(r["sym"], r["side"]) for r in store.get_z2_state_snapshot()["z2_trades"]} == {("AVAX", "short"), ("ZEC", "long")}
    finally:
        store.close()


def _build_f3_feed_fixture(
    *,
    is_bear: bool = True,
    n_4h: int = 110,
    n_30m: int = 120,
    seam_split: int | None = None,
) -> tuple[int, list[dict], list[dict]]:
    t0_4h = 1_760_000_000 - (1_760_000_000 % 14400)
    trend_candles = []
    for k in range(n_4h):
        # Strictly bearish or bullish monotonic 4H EMA89 setup
        px = (2000.0 - k * 2.5) if is_bear else (2000.0 + k * 2.5)
        trend_candles.append({"time": t0_4h + k * 14400, "open": px + 1.0, "high": px + 2.0, "low": px - 2.0, "close": px, "qvol": 1e7})

    last_4h_close = float(trend_candles[-1]["close"])
    end_4h_cts = trend_candles[-1]["time"] + 14400
    t_start_30m = end_4h_cts - (n_30m - 10) * 1800
    candles_30m = []
    for i in range(n_30m):
        ts = t_start_30m + i * 1800
        base_px = (last_4h_close - 15.0) if is_bear else (last_4h_close + 15.0)
        src = "synth_mv" if (seam_split is not None and i < seam_split) else "synth_wt"
        # Alternate slightly non-zero liq values so recent96 >= 10 positive vals
        liq_s = 12_000.0 + (i % 5) * 1500.0
        liq_l = 12_000.0 + (i % 5) * 1500.0
        candles_30m.append({
            "time": ts,
            "open": base_px + 0.5,
            "high": base_px + 2.0,
            "low": base_px - 2.0,
            "close": base_px,
            "qvol": 20_000_000.0,
            "atr": 4.0,
            "synthShortLiqUsd": liq_s,
            "synthLongLiqUsd": liq_l,
            "liqSource": src,
            "fr": 0.0001,
        })
    return end_4h_cts, trend_candles, candles_30m


def test_posmed_log1p_zscore_and_bug4_seam_fallback(monkeypatch) -> None:
    # E0_POSMED_W288: when all history is zero, falls back cleanly to scale=1.0
    hist_zeros = [0.0] * 100
    z_zero_hist = z2_mod._compute_side_posmed_log1p_z(hist_zeros, 200.0)
    assert abs(z_zero_hist - (math.log1p(200.0) / 0.15)) < 1e-6

    # Small values (< $1000) scale by positive median without $1,000 floor distortion
    small_hist = [10.0 + (i % 3) * 0.1 for i in range(20)]
    pos_med = 10.1
    y_small = [math.log1p(v / pos_med) for v in small_hist]
    mu_s = sum(y_small) / len(y_small)
    exp_small_z = (math.log1p(30.0 / pos_med) - mu_s) / 0.15
    assert abs(z2_mod._compute_side_posmed_log1p_z(small_hist, 30.0) - exp_small_z) < 1e-12

    # High-volume BTC regime: dust bars would inflate unscaled log1p SD so $14.98M falls < 2.0σ,
    # whereas E0_POSMED_W288 (scaled by positive median) clears Z > 2.0σ
    btc_hist = ([100.0] * 18) + [721_000.0 * (0.4 + 0.15 * (i % 9)) for i in range(270)]
    z_btc = z2_mod._compute_side_posmed_log1p_z(btc_hist, 14_980_000.0, win=288)
    assert z_btc > 2.0, f"expected BTC $14.98M wave to clear Z>2.0 under E0_POSMED_W288, got {z_btc:.3f}"

    # Bug 4 seam fallback: 90 synth_mv bars followed by 10 synth_wt bars -> bar 92 has only 2 synth_wt bars prior
    _, trend_c, c30 = _build_f3_feed_fixture(is_bear=True, n_30m=105, seam_split=90)
    spike_px = float(c30[92]["close"])
    c30[92].update({"high": spike_px + 4.0, "low": spike_px - 1.0, "close": spike_px + 1.0, "synthShortLiqUsd": 8_000_000.0})
    c30[93].update({"high": spike_px + 1.0, "low": spike_px - 5.0, "close": spike_px - 3.0, "fr": 0.0002})

    cutoff = c30[-1]["time"] + 1800
    monkeypatch.setattr(
        z2_mod,
        "build_spike_feed_payload",
        lambda sym, tf="30m", window="14d": {"ok": True, "sym": sym, "generatedAt": cutoff, "candles": c30, "trendCandles": trend_c},
    )
    sigs = z2_mod.scan_symbol_z2_signals("BTC", now_ts=cutoff)
    assert len(sigs) == 1
    assert sigs[0]["confirmBarAt"] == c30[93]["time"]
    assert sigs[0]["side"] == "short"


def test_f3_dual_side_higher_z_reset_causal_fr_gate_and_geometry(monkeypatch) -> None:
    # 1. Bullish regime (> 4H EMA89) with Long Liq Z>2 + upward close > spikeHigh emits valid LONG signal across FX/TradFi/Crypto!
    _, trend_bull, c30_bull = _build_f3_feed_fixture(is_bear=False, n_30m=120)
    b_px = float(c30_bull[105]["close"])
    c30_bull[105].update({"high": b_px + 2.0, "low": b_px - 5.0, "close": b_px, "synthLongLiqUsd": 25_000_000.0})
    c30_bull[106].update({"high": b_px + 10.0, "low": b_px, "close": b_px + 8.0, "atr": 4.0, "fr": None})
    cutoff_b = c30_bull[-1]["time"] + 1800
    monkeypatch.setattr(
        z2_mod,
        "build_spike_feed_payload",
        lambda sym, tf="30m", window="14d": {"ok": True, "sym": sym, "generatedAt": cutoff_b, "candles": c30_bull, "trendCandles": trend_bull},
    )
    # Unfiltered scan confirms LONG on USDJPY when allowlist disabled; default allowlist blocks USDJPY and permits curated Long ZEC!
    assert z2_mod.scan_symbol_z2_signals("USDJPY", now_ts=cutoff_b) == []
    zec_sigs = z2_mod.scan_symbol_z2_signals("ZEC", now_ts=cutoff_b)
    assert len(zec_sigs) == 1 and zec_sigs[0]["side"] == "long"

    bull_sigs = z2_mod.scan_symbol_z2_signals("USDJPY", now_ts=cutoff_b, apply_allowlist=False)
    assert len(bull_sigs) == 1
    bs = bull_sigs[0]
    assert bs["sym"] == "USDJPY"
    assert bs["side"] == "long"
    assert bs["confirmClose"] == b_px + 8.0
    assert bs["sl"] == (b_px - 5.0) - 1.25 * 4.0
    assert bs["tp2r"] == bs["confirmClose"] + 3.0 * abs(bs["confirmClose"] - bs["sl"])

    # 2. Bearish regime: shifts watch to latest Z>2 spike (bar 103) even when weaker than bar 102,
    # confirms immediately on close below bar 103's spikeLow regardless of negative/None/low funding,
    # and consumes watch cleanly on break.
    def _run_with_fr(fr_bar104, fr_bar105=0.0003):
        _, trend_bear, c30 = _build_f3_feed_fixture(is_bear=True, n_30m=120)
        s_px = float(c30[102]["close"])
        # Bar 102: huge Z spike ($25M) with spikeLow = s_px - 2.0, high = s_px + 6.0
        c30[102].update({"high": s_px + 6.0, "low": s_px - 2.0, "close": s_px + 1.0, "synthShortLiqUsd": 25_000_000.0})
        # Bar 103: newer Z>2 spike ($2.5M) with spikeLow = s_px - 0.5 -> MUST shift watch to bar 103!
        c30[103].update({"high": s_px + 3.0, "low": s_px - 0.5, "close": s_px + 0.5, "synthShortLiqUsd": 2_500_000.0})
        # Bar 104: closes at s_px - 1.5 (above bar 102's s_px - 2.0, below bar 103's s_px - 0.5) -> triggers confirm!
        c30[104].update({"high": s_px, "low": s_px - 3.0, "close": s_px - 1.5, "atr": 4.0, "fr": fr_bar104})
        # Bar 105: closes even lower; must NOT fire duplicate signal after bar 104 consumed watch
        c30[105].update({"high": s_px - 1.0, "low": s_px - 7.0, "close": s_px - 6.0, "atr": 4.0, "fr": fr_bar105})
        cutoff = c30[-1]["time"] + 1800
        monkeypatch.setattr(
            z2_mod,
            "build_spike_feed_payload",
            lambda sym, tf="30m", window="14d": {"ok": True, "sym": sym, "generatedAt": cutoff, "candles": c30, "trendCandles": trend_bear},
        )
        return z2_mod.scan_symbol_z2_signals("SOL", now_ts=cutoff), c30

    # Confirms even when funding is None or negative (-1.2 bps), and consumes watch cleanly
    sigs_none, c30_n = _run_with_fr(None)
    assert len(sigs_none) == 1
    assert sigs_none[0]["spikeAt"] == c30_n[103]["time"]
    assert sigs_none[0]["frBps"] is None
    sigs_neg, c30_neg = _run_with_fr(-0.00012)
    assert len(sigs_neg) == 1
    assert sigs_neg[0]["spikeAt"] == c30_neg[103]["time"]
    assert sigs_neg[0]["frBps"] == -1.2

    # Confirms on positive funding (+0.6 bps) too and checks SL/TP geometry
    sigs_ok, c30_ok = _run_with_fr(0.00006)
    assert len(sigs_ok) == 1
    sg = sigs_ok[0]
    assert sg["spikeAt"] == c30_ok[103]["time"]  # shifted to latest Z>2 bar 103!
    assert sg["confirmBarAt"] == c30_ok[104]["time"]
    assert sg["frBps"] == 0.6
    # latest_z2 on bar 103 had high = s_px + 3.0, atr = 4.0 => SL = (s_px + 3.0) + 1.25 * 4.0
    exp_sl = float(c30_ok[103]["high"]) + 1.25 * 4.0
    assert sg["sl"] == exp_sl
    exp_risk = abs(exp_sl - float(c30_ok[104]["close"]))
    assert sg["tp2r"] == float(c30_ok[104]["close"]) - 3.0 * exp_risk
    assert abs(sg["tp2r"] - sg["confirmClose"]) / exp_risk == 3.0

    # Verify evaluate_bar_bracket_progression uses 3.0R TP and NO BE lock after +1.25R
    cb_t = sg["confirmBarAt"]
    entry_p, sl_p, tp_p = sg["confirmClose"], sg["sl"], sg["tp2r"]
    # Bar 1 hits +1.5R (beyond +1.25R sudo), pulls back past entry (would fail BE lock) without hitting SL, Bar 2 hits 3.0R TP
    bars_replay = [
        {"time": cb_t + 1800, "high": entry_p + 0.1 * exp_risk, "low": entry_p - 1.5 * exp_risk, "close": entry_p},
        {"time": cb_t + 3600, "high": entry_p, "low": tp_p - 0.1, "close": tp_p},
    ]
    res_prog = z2_mod.evaluate_bar_bracket_progression(
        side="short", entry_px=entry_p, sl_px=sl_p, tp_px=tp_p,
        candles=bars_replay, start_after_bar_ts=cb_t, now_ts=cb_t + 7200,
    )
    assert res_prog["exit_reason"] == "FULL_TP_HIT"
    assert res_prog["realized_r"] == 3.0
    assert res_prog["sudo_tp_hit"] is True
