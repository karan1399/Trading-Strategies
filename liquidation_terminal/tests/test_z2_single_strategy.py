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

        # 30M_DUAL_Z2_SQZ DRY trade must remain DRY_OPEN while legacy 30M_LIQ_Z2_SH gets archived cleanly
        store.sync_z2_trades([_seed_z2_signal(sym="ETH", confirm_bar_at=now - 3600)], now_ts=now)

        archived = store.archive_legacy_non_z2_dry_trades(now_ts=now)
        assert archived == 3
        assert store.get_kv("dry_profile") == "DUAL_Z2_SQZ_V2"
        assert store.get_kv("z2_sh_migrated_v1") is True
        assert store.get_kv("active_z2_setup") == "30M_DUAL_Z2_SQZ"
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
        assert db_statuses.get("30M_DUAL_Z2_SQZ") == "DRY_OPEN"

        pnl = store.get_dry_pnl_summary()
        assert pnl["dry_closed_pnl_usd"] == 0.0
        assert pnl["dry_total_pnl_usd"] == 0.0
        assert pnl["dry_open"] == 1
    finally:
        store.close()


def test_archive_pm288_epoch_drops_25r_z2_keeps_sqz_and_35r_z2(tmp_path: Path) -> None:
    store = LiveTradeStore(tmp_path / "pm288_epoch.db")
    try:
        now = 1_797_160_000
        store.set_kv("z2_sh_migrated_v1", True)
        store.set_kv("active_z2_setup", z2_mod.Z2_SETUP_TYPE)
        store.set_kv("dual_z2_sqz_dedup_v3", True)

        # Seed retired 2.5R :Z2: row directly (simulating pre-PM288 w96_win90 trade left in SQLite)
        store._conn.execute(
            """
            INSERT INTO trades(
                trade_key, mode, sym, mt5_symbol, tf, setup_type, side, lots,
                entry_price, sl_price, tp_price, orig_sl_price, risk_usd, expected_r,
                status, opened_ts, filled_ts, trail_rule, confirm_bar_at, z_score, liq_usd
            ) VALUES (?, 'DRY', 'BTC', 'BTC', '30M', ?, 'short', 0.01, 47868.2, 48302.25, 46783.075, 48302.25, 6.0, 2.5, 'DRY_CLOSED', ?, ?, 'Z2', ?, 2.15, 1409534.7)
            """,
            (f"DRY:BTC:30M:{z2_mod.Z2_SETUP_TYPE}:Z2:short:{now - 7200}", z2_mod.Z2_SETUP_TYPE, now - 7200, now - 7200, now - 7200),
        )
        store._conn.commit()

        # Sync valid 3.5R :Z2:, valid 2.5R :SQZ:, and attempt stale 2.5R :Z2: payload via sync_z2_trades
        sync_res = store.sync_z2_trades(
            [
                _seed_z2_signal(sym="ETH", confirm_bar_at=now - 3600, entry=1500.0, sl=1522.5, tp=1421.25),
                {
                    **_seed_z2_signal(sym="SOL", confirm_bar_at=now - 5400, entry=100.0, sl=103.5, tp=91.25, liq_usd=0.0),
                    "setupTag": "SQZ",
                },
                _seed_z2_signal(sym="XRP", confirm_bar_at=now - 1800, entry=1.0, sl=1.04, tp=0.90),
            ],
            setup_type=z2_mod.Z2_SETUP_TYPE,
            now_ts=now,
        )
        assert sync_res["inserted"] == 2

        moved = store.archive_legacy_non_z2_dry_trades(keep_setup=z2_mod.Z2_SETUP_TYPE, now_ts=now)
        assert moved == 1
        assert store.get_kv("pm288_z2_epoch_v1") is True
        assert store.get_kv("pm288_z2_keyfree_v1") is True
        assert store.archive_legacy_non_z2_dry_trades(keep_setup=z2_mod.Z2_SETUP_TYPE, now_ts=now + 60) == 0

        # Valid 3.5R PM288 trade on the same confirm_bar_at as the archived 2.5R row MUST insert without key collision
        reins = store.sync_z2_trades(
            [_seed_z2_signal(sym="BTC", confirm_bar_at=now - 7200, entry=47800.0, sl=48300.0, tp=46050.0)],
            setup_type=z2_mod.Z2_SETUP_TYPE,
            now_ts=now + 60,
        )
        assert reins["inserted"] == 1

        snap = store.get_z2_state_snapshot(limit=50, setup_type=z2_mod.Z2_SETUP_TYPE)
        syms = {(r["sym"], r["setup_tag"], r["expected_r"]) for r in snap["z2_trades"]}
        assert syms == {("BTC", "Z2", 3.5), ("ETH", "Z2", 3.5), ("SOL", "SQZ", 2.5)}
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


def test_z2_cluster_admission_ranks_by_z_score_before_liq_usd(tmp_path: Path) -> None:
    """Patch 0003: Top-3 cluster admission sorts by z_score FIRST (signal quality),
    with liq_usd only as the secondary tiebreak — mirroring the TradeSignalsPanel
    bucket sort `(b.zScore||0)-(a.zScore||0) || (b.liquidationUsd||0)-(a.liquidationUsd||0) || sym ASC`."""
    store = LiveTradeStore(tmp_path / "zrank.db")
    try:
        cb = 1_760_000_400
        # 4 same-bar shorts: the SMALLEST liq_usd row (AVAX $2M) carries the
        # HIGHEST z_score (3.9). Legacy liq_usd-first ranking admitted
        # BTC/ETH/SOL and capped AVAX; z_score-first ranking must admit
        # AVAX/BTC/ETH and cap SOL despite SOL's larger liq_usd.
        s_btc = _seed_z2_signal(sym="BTC", confirm_bar_at=cb, entry=50000.0, sl=51000.0, tp=46500.0, status="RUNNING", liq_usd=25_000_000.0, z_score=2.6)
        s_eth = _seed_z2_signal(sym="ETH", confirm_bar_at=cb, entry=2000.0, sl=2040.0, tp=1860.0, status="RUNNING", liq_usd=15_000_000.0, z_score=2.5)
        s_sol = _seed_z2_signal(sym="SOL", confirm_bar_at=cb, entry=100.0, sl=104.0, tp=86.0, status="RUNNING", liq_usd=10_000_000.0, z_score=2.4)
        s_avax = _seed_z2_signal(sym="AVAX", confirm_bar_at=cb, entry=20.0, sl=20.4, tp=16.6, status="RUNNING", liq_usd=2_000_000.0, z_score=3.9)

        store.sync_z2_trades([s_sol, s_eth, s_btc, s_avax], risk_usd=6.0, now_ts=cb + 1800)

        snap = {r["sym"]: r for r in store.get_z2_state_snapshot()["z2_trades"]}
        assert snap["AVAX"]["cluster_rank"] == 1 and snap["AVAX"]["status"] == "DRY_OPEN" and snap["AVAX"]["risk_usd"] == 2.0
        assert snap["BTC"]["cluster_rank"] == 2 and snap["BTC"]["status"] == "DRY_OPEN" and snap["BTC"]["risk_usd"] == 2.0
        assert snap["ETH"]["cluster_rank"] == 3 and snap["ETH"]["status"] == "DRY_OPEN" and snap["ETH"]["risk_usd"] == 2.0
        assert snap["SOL"]["cluster_rank"] == 4 and snap["SOL"]["status"] == "DRY_CAPPED"
        assert snap["SOL"]["risk_usd"] == 0.0 and snap["SOL"]["exit_reason"] == "CLUSTER_CAPPED"

        # Equal-z_score ties must still fall through to liq_usd then sym ASC
        # (keeps the legacy tie-break ladder intact below the new primary key).
        s_ada = _seed_z2_signal(sym="ADA", confirm_bar_at=cb, entry=0.5, sl=0.51, tp=0.465, status="RUNNING", liq_usd=9_000_000.0, z_score=2.4)
        s_dot = _seed_z2_signal(sym="DOT", confirm_bar_at=cb, entry=5.0, sl=5.1, tp=4.65, status="RUNNING", liq_usd=9_000_000.0, z_score=2.4)
        store.sync_z2_trades([s_ada, s_dot], risk_usd=6.0, now_ts=cb + 1800)
        snap2 = {r["sym"]: r for r in store.get_z2_state_snapshot()["z2_trades"]}
        # z=2.4 tie between SOL/ADA/DOT: liq_usd 10M(SOL) > 9M(ADA=DOT) -> SOL rank 4,
        # then ADA rank 5 above DOT rank 6 via sym ASC.
        assert snap2["SOL"]["cluster_rank"] == 4
        assert snap2["ADA"]["cluster_rank"] == 5 and snap2["ADA"]["status"] == "DRY_CAPPED"
        assert snap2["DOT"]["cluster_rank"] == 6 and snap2["DOT"]["status"] == "DRY_CAPPED"
    finally:
        store.close()


def test_sync_z2_trades_honours_gap_through_sl_realized_r(tmp_path: Path) -> None:
    """F01/F02: finite negative realizedR (gap-through-SL fill) must be persisted on
    SL / SUDO_TP inserts AND on DRY_OPEN -> DRY_CLOSED updates instead of -1.0."""
    store = LiveTradeStore(tmp_path / "gapr.db")
    try:
        cb = 1_760_000_400
        # Gap fill below SL: entry 100, SL 101, gap open 97.8 -> realizedR = -3.2
        sig_sl = _seed_z2_signal(sym="BTC", confirm_bar_at=cb, entry=100.0, sl=101.0, tp=96.5, status="SL", liq_usd=8_000_000.0)
        sig_sl.update({
            "realizedR": -3.2,
            "exitPrice": 97.8,
            "exitAt": cb + 3600,
            "maeR": -3.2,
        })
        store.sync_z2_trades([sig_sl], risk_usd=6.0, now_ts=cb + 3600)
        row = {r["sym"]: r for r in store.get_z2_state_snapshot()["z2_trades"]}["BTC"]
        assert row["status"] == "DRY_CLOSED" and row["exit_reason"] == "SL_HIT"
        assert row["realized_r"] == -3.2
        assert row["realized_pnl_usd"] == round(-3.2 * 6.0, 2)  # -19.2, NOT -6.0
        assert row["exit_price"] == 97.8

        # SUDO_TP gap fill: tracker reports SUDO_TP_HIT with worse-than -1R gap R
        # (own cluster bar cb+1800 so the $6 cap is not split across rows)
        sig_sudo = _seed_z2_signal(sym="ETH", confirm_bar_at=cb + 1800, entry=2000.0, sl=2040.0, tp=1860.0, status="SUDO_TP", liq_usd=9_000_000.0)
        sig_sudo.update({
            "realizedR": -2.11,
            "exitPrice": 1955.6,
            "exitAt": cb + 3600,
            "maxR": 1.4,
            "sudoTpHit": True,
        })
        store.sync_z2_trades([sig_sudo], risk_usd=6.0, now_ts=cb + 3600)
        row_sudo = {r["sym"]: r for r in store.get_z2_state_snapshot()["z2_trades"]}["ETH"]
        assert row_sudo["exit_reason"] == "SUDO_TP_HIT" and row_sudo["realized_r"] == -2.11
        assert row_sudo["realized_pnl_usd"] == round(-2.11 * 6.0, 2)

        # DRY_OPEN -> DRY_CLOSED transition must honour the gap R too
        sig_run = _seed_z2_signal(sym="SOL", confirm_bar_at=cb + 3600, entry=100.0, sl=104.0, tp=86.0, status="RUNNING", liq_usd=7_000_000.0)
        store.sync_z2_trades([sig_run], risk_usd=6.0, now_ts=cb + 5400)
        open_row = {r["sym"]: r for r in store.get_z2_state_snapshot()["z2_trades"]}["SOL"]
        assert open_row["status"] == "DRY_OPEN"
        sig_close = {**sig_run, "tradeStatus": "SL", "realizedR": -1.55, "exitPrice": 106.6, "exitAt": cb + 7200, "maeR": -1.55}
        store.sync_z2_trades([sig_close], risk_usd=6.0, now_ts=cb + 7200)
        closed_row = {r["sym"]: r for r in store.get_z2_state_snapshot()["z2_trades"]}["SOL"]
        assert closed_row["status"] == "DRY_CLOSED" and closed_row["exit_reason"] == "SL_HIT"
        assert closed_row["realized_r"] == -1.55
        assert closed_row["realized_pnl_usd"] == round(-1.55 * 6.0, 2)

        # Absent / non-finite / non-negative realizedR still falls back to hard -1.0
        sig_legacy = _seed_z2_signal(sym="DOGE", confirm_bar_at=cb + 5400, entry=0.2, sl=0.21, tp=0.165, status="SL", liq_usd=5_000_000.0)
        store.sync_z2_trades([sig_legacy], risk_usd=6.0, now_ts=cb + 7200)
        legacy_row = {r["sym"]: r for r in store.get_z2_state_snapshot()["z2_trades"]}["DOGE"]
        assert legacy_row["realized_r"] == -1.0 and legacy_row["realized_pnl_usd"] == -6.0
    finally:
        store.close()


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
    assert len(z2_mod.ALL_Z2_SYMBOLS) == 172
    assert len(z2_mod.DEFAULT_Z2_CRYPTO_SYMS) == 172
    assert z2_mod.Z2_SETUP_TYPE == "30M_DUAL_Z2_SQZ"
    assert z2_mod.Z2_SHORT_ONLY is False
    assert z2_mod.Z2_ALLOWLIST_ENABLED is False
    assert z2_mod.Z2_TREND_EMA_PERIOD == 233
    assert len(z2_mod.Z2_ALLOWLIST_SYMBOLS) == 36
    assert len(z2_mod.Z2_ALLOWLIST_PAIRS) == 36
    assert z2_mod.is_z2_allowlisted("AVAX", "short") is True
    assert z2_mod.is_z2_allowlisted("BTC", "short") is True
    assert z2_mod.is_z2_allowlisted("BTC", "long") is False
    assert z2_mod.is_z2_allowlisted("ZEC", "long") is True
    assert z2_mod.is_z2_allowlisted("USDJPY", "long") is False
    assert z2_mod.is_z2_allowlisted("INJ", "short") is False
    assert z2_mod.Z2_PRIMARY_WIN == 288
    assert z2_mod.Z2_SL_ATR_MULT == 2.25
    assert z2_mod.Z2_TP_R == 3.0
    assert z2_mod.Z2_SHORT_MIN_Z == 1.3
    assert z2_mod.Z2_LONG_MIN_Z == 3.0
    assert z2_mod.Z2_CONFIRMATION_BARS == 12
    assert z2_mod.SQZ_SL_ATR_MULT == 1.75
    assert z2_mod.SQZ_TP_R == 2.5
    assert z2_mod.Z2_USE_FUNDING_GATE is False
    assert z2_mod.Z2_MIN_FUNDING_RATE is None
    assert "PAXG" in z2_mod.ALL_Z2_SYMBOLS
    assert "USDJPY" in z2_mod.ALL_Z2_SYMBOLS
    assert "XAU" in z2_mod.ALL_Z2_SYMBOLS
    assert "NVDA" in z2_mod.ALL_Z2_SYMBOLS
    assert "HYPE" in z2_mod.ALL_Z2_SYMBOLS
    for exp_sym in ("DASH", "YFI", "AAVE", "USDCNH", "GAUUSD", "UKBRENT", "SP500", "HK50", "JP225", "CHINA50", "US30", "GER30", "GBPCAD", "USDDKK", "EURSGD", "MC", "MBG", "ADS", "BAYN"):
        assert exp_sym in z2_mod.ALL_Z2_SYMBOLS

    for ok_sym in ("BTC", "ETHUSDT", "HYPE", "1000PEPE", "PAXG", "EURUSD", "EURUSD.pi", "USDJPY", "XAU", "CL", "SPY", "QQQ", "NVDA", "SPCX", "TEST"):
        assert z2_mod.is_z2_eligible_symbol(ok_sym) is True
        assert z2_mod.is_z2_crypto_symbol(ok_sym) is True
    assert z2_mod.is_z2_eligible_symbol("") is False

    store = LiveTradeStore(tmp_path / "tracker.db")
    try:
        tr = z2_mod.LiqZ2DryTracker(store)
        assert tr.symbols == list(z2_mod.ALL_Z2_SYMBOLS)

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
    n_4h: int = 260,
    n_30m: int = 120,
    seam_split: int | None = None,
) -> tuple[int, list[dict], list[dict]]:
    t0_4h = 1_760_000_000 - (1_760_000_000 % 14400)
    trend_candles = []
    for k in range(n_4h):
        # Strictly bearish or bullish monotonic 4H EMA233 setup within realistic 5-6 ATR proximity
        px = (2000.0 - k * 0.15) if is_bear else (2000.0 + k * 0.15)
        trend_candles.append({"time": t0_4h + k * 14400, "open": px + 1.0, "high": px + 2.0, "low": px - 2.0, "close": px, "qvol": 1e7})

    last_4h_close = float(trend_candles[-1]["close"])
    end_4h_cts = trend_candles[-1]["time"] + 14400
    t_start_30m = end_4h_cts - (n_30m - 10) * 1800
    candles_30m = []
    for i in range(n_30m):
        ts = t_start_30m + i * 1800
        base_px = (last_4h_close - 5.0) if is_bear else (last_4h_close + 5.0)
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
            "qvol": 10_000_000.0 + (i % 5) * 400_000.0,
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

    # ID 04 strict source isolation: 90 synth_mv bars followed by 10 synth_wt bars -> bar 92 has only 2 same-source bars prior
    # Must NOT pool across mismatched sources; only fires once 48+ same-source bars exist in the recent window.
    _, trend_c, c30 = _build_f3_feed_fixture(is_bear=True, n_30m=105, seam_split=90)
    spike_px = float(c30[92]["close"])
    c30[92].update({"high": spike_px + 4.0, "low": spike_px - 1.0, "close": spike_px + 1.0, "qvol": 22_000_000.0, "synthShortLiqUsd": 8_000_000.0})
    c30[93].update({"high": spike_px + 1.0, "low": spike_px - 5.0, "close": spike_px - 3.0, "qvol": 22_000_000.0, "fr": 0.0002})

    cutoff = c30[-1]["time"] + 1800
    monkeypatch.setattr(
        z2_mod,
        "build_spike_feed_payload",
        lambda sym, tf="30m", window="14d": {"ok": True, "sym": sym, "generatedAt": cutoff, "candles": c30, "trendCandles": trend_c},
    )
    assert z2_mod.scan_symbol_z2_signals("BTC", now_ts=cutoff) == []
    for row_b in c30:
        row_b["liqSource"] = "synth_wt"
    sigs = z2_mod.scan_symbol_z2_signals("BTC", now_ts=cutoff)
    assert len(sigs) == 1
    assert sigs[0]["confirmBarAt"] == c30[93]["time"]
    assert sigs[0]["side"] == "short"


def test_f3_dual_side_higher_z_reset_causal_fr_gate_and_geometry(monkeypatch) -> None:
    # 1. Bullish regime (> 4H EMA233) with Long Liq Z>3 below Day VWAP + BOS < Day VWAP emits valid LONG signal
    _, trend_bull, c30_bull = _build_f3_feed_fixture(is_bear=False, n_30m=120)
    b_px = float(c30_bull[105]["close"])
    c30_bull[105].update({"high": b_px - 1.5, "low": b_px - 5.5, "close": b_px - 3.5, "qvol": 25_000_000.0, "synthLongLiqUsd": 25_000_000.0})
    c30_bull[106].update({"high": b_px - 0.2, "low": b_px - 3.8, "close": b_px - 0.8, "qvol": 25_000_000.0, "atr": 4.0, "fr": None})
    cutoff_b = c30_bull[-1]["time"] + 1800
    monkeypatch.setattr(
        z2_mod,
        "build_spike_feed_payload",
        lambda sym, tf="30m", window="14d": {"ok": True, "sym": sym, "generatedAt": cutoff_b, "candles": c30_bull, "trendCandles": trend_bull},
    )
    # Default unfiltered dynamic L+S confirms LONG on all 112 assets (USDJPY + ZEC); optional apply_allowlist=True still blocks USDJPY!
    assert z2_mod.scan_symbol_z2_signals("USDJPY", now_ts=cutoff_b, apply_allowlist=True) == []
    zec_sigs = z2_mod.scan_symbol_z2_signals("ZEC", now_ts=cutoff_b)
    assert len(zec_sigs) == 1 and zec_sigs[0]["side"] == "long"

    bull_sigs = z2_mod.scan_symbol_z2_signals("USDJPY", now_ts=cutoff_b)
    assert len(bull_sigs) == 1
    bs = bull_sigs[0]
    assert bs["sym"] == "USDJPY"
    assert bs["side"] == "long"
    assert bs["setupTag"] == "Z2"
    assert bs["confirmClose"] == b_px - 0.8
    assert bs["sl"] == (b_px - 0.8) - 2.25 * 4.0
    assert bs["tp2r"] == bs["confirmClose"] + 3.0 * abs(bs["confirmClose"] - bs["sl"])

    # 2. Bearish regime: shifts watch to latest valid Z>2 spike (bar 103), confirms with compact 2.0 ATR Close SL & 2.5R TP
    def _run_with_fr(fr_bar104, fr_bar105=0.0003):
        _, trend_bear, c30 = _build_f3_feed_fixture(is_bear=True, n_30m=120)
        s_px = float(c30[102]["close"])
        # Bar 102: huge Z spike ($25M) with spikeLow = s_px - 2.0, high = s_px + 6.0 (range=8.0=2.0 ATR < 2.5 ATR)
        c30[102].update({"high": s_px + 6.0, "low": s_px - 2.0, "close": s_px + 1.0, "qvol": 25_000_000.0, "synthShortLiqUsd": 25_000_000.0})
        # Bar 103: newer Z>2 spike ($2.5M) with spikeLow = s_px - 0.5 -> MUST shift watch to bar 103!
        c30[103].update({"high": s_px + 3.0, "low": s_px - 0.5, "close": s_px + 0.5, "qvol": 25_000_000.0, "synthShortLiqUsd": 2_500_000.0})
        # Bar 104: closes at s_px - 1.5 (above bar 102's s_px - 2.0, below bar 103's s_px - 0.5) -> triggers confirm!
        c30[104].update({"high": s_px, "low": s_px - 3.0, "close": s_px - 1.5, "qvol": 25_000_000.0, "atr": 4.0, "fr": fr_bar104})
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

    # Confirms on positive funding (+0.6 bps) too and checks Close + 2.25 ATR SL / 3.5R TP geometry
    sigs_ok, c30_ok = _run_with_fr(0.00006)
    assert len(sigs_ok) == 1
    sg = sigs_ok[0]
    assert sg["spikeAt"] == c30_ok[103]["time"]  # shifted to latest Z>2 bar 103!
    assert sg["confirmBarAt"] == c30_ok[104]["time"]
    assert sg["frBps"] == 0.6
    exp_sl = float(c30_ok[104]["close"]) + 2.25 * 4.0
    assert sg["sl"] == exp_sl
    exp_risk = abs(exp_sl - float(c30_ok[104]["close"]))
    assert sg["tp2r"] == float(c30_ok[104]["close"]) - 3.0 * exp_risk
    assert abs(sg["tp2r"] - sg["confirmClose"]) / exp_risk == 3.0

    # Verify evaluate_bar_bracket_progression uses 3.5R TP and NO BE lock after +1.25R
    cb_t = sg["confirmBarAt"]
    entry_p, sl_p, tp_p = sg["confirmClose"], sg["sl"], sg["tp2r"]
    # Bar 1 hits +1.5R (beyond +1.25R sudo), pulls back past entry (would fail BE lock) without hitting SL, Bar 2 hits 3.5R TP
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


def test_z2_watches_published_and_lagged_wait_retry(tmp_path: Path, monkeypatch) -> None:
    """Backend tracker persists active Wait watches in latest_snapshot and retries lagged Wait symbols within bar."""
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore

    _, trend_bear, c30 = _build_f3_feed_fixture(is_bear=True, n_4h=260, n_30m=108)
    s_px = float(c30[102]["close"])
    c30[102].update({"high": s_px + 3.0, "low": s_px - 3.0, "close": s_px + 0.5, "qvol": 25_000_000.0, "synthShortLiqUsd": 8_000_000.0})
    # Keep bars 103..105 above spike low so the watch stays armed (no breakout confirm yet)
    for k in (103, 104, 105):
        c30[k].update({"high": s_px + 2.0, "low": s_px - 2.0, "close": s_px + 0.4})

    # Initially return candles missing the newest bar so lastClosedAt < expected_close (simulated bar rollover lag)
    cutoff_initial = c30[-1]["time"] + 1800
    call_count = {"n": 0}

    def fake_feed(sym: str, tf: str = "30m", window: str = "14d"):
        call_count["n"] += 1
        sub = c30[:-1] if call_count["n"] == 1 else c30
        return {"ok": True, "sym": sym, "generatedAt": cutoff_initial, "candles": sub, "trendCandles": trend_bear}

    monkeypatch.setattr(z2_mod, "build_spike_feed_payload", fake_feed)
    db_path = tmp_path / "wait_track.db"
    store = LiveTradeStore(db_path)
    try:
        tracker = z2_mod.LiqZ2DryTracker(store=store, symbols=["SOL"])
        snap1 = tracker.step_once(now_ts=cutoff_initial + 5)
        assert snap1["watch_count"] == 1
        assert snap1["watches"][0]["sym"] == "SOL"
        assert snap1["watches"][0]["side"] == "short"
        assert "SOL" in tracker._retry_syms

        # Now add confirm break on c30[-2] and step_once within 300s of bar close (same cur_bar!): retry MUST catch it!
        c30[-2].update({"close": s_px - 5.0, "low": s_px - 6.0, "qvol": 25_000_000.0})
        snap2 = tracker.step_once(now_ts=cutoff_initial + 45)
        assert snap2["symbols_scanned"] == 1
        assert snap2["watch_count"] == 0
        assert len(store.get_z2_state_snapshot()["z2_trades"]) == 1
    finally:
        store.close()


def test_dual_rank_filters_and_sqz_edge_persistence(tmp_path: Path, monkeypatch) -> None:
    """Verify Rank-IC giant-candle/vol/stretch rejection + SQZ compression coil & breakout persistence."""
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore

    _, trend_bear, c30 = _build_f3_feed_fixture(is_bear=True, n_4h=260, n_30m=115)
    base_px = float(c30[96]["close"])
    # 1. Wide spike candle (>= 2.5 ATR = 10.0) must arm & confirm when VolZ and E233 stretch pass
    assert z2_mod.Z2_MAX_SPK_RANGE_ATR is None
    c30[96].update({"high": base_px + 8.0, "low": base_px - 4.0, "close": base_px + 2.5, "qvol": 25_000_000.0, "synthShortLiqUsd": 20_000_000.0})
    c30[97].update({"close": base_px - 6.0, "qvol": 25_000_000.0})
    cutoff = c30[-1]["time"] + 1800
    monkeypatch.setattr(
        z2_mod,
        "build_spike_feed_payload",
        lambda sym, tf="30m", window="14d": {"ok": True, "sym": sym, "generatedAt": cutoff, "candles": c30, "trendCandles": trend_bear},
    )
    wide_sigs = z2_mod.scan_symbol_z2_signals("ETH", now_ts=cutoff)
    assert len(wide_sigs) == 1
    assert wide_sigs[0]["setupTag"] == "Z2"
    assert wide_sigs[0]["spikeAt"] == c30[96]["time"]

    # 2. SQZ compression (ATR60p <= 0.30) + high-volume 8-bar low break -> SQZ signal + SQLite setup_tag='SQZ'
    _, trend_sqz, c30_s = _build_f3_feed_fixture(is_bear=True, n_4h=260, n_30m=115)
    for idx_k, bar_k in enumerate(c30_s):
        bar_k["atr"] = 2.0 if idx_k >= 95 else 4.0
    brk_px = float(c30_s[105]["low"]) - 1.5
    c30_s[106].update({"high": brk_px + 2.0, "low": brk_px - 0.5, "close": brk_px, "qvol": 32_000_000.0})
    cutoff_s = c30_s[-1]["time"] + 1800
    monkeypatch.setattr(
        z2_mod,
        "build_spike_feed_payload",
        lambda sym, tf="30m", window="14d": {"ok": True, "sym": sym, "generatedAt": cutoff_s, "candles": c30_s, "trendCandles": trend_sqz},
    )
    sqz_state = z2_mod.scan_symbol_z2_state("TSLA", now_ts=cutoff_s)
    sqz_sigs = [s for s in sqz_state["signals"] if s.get("setupTag") == "SQZ"]
    assert len(sqz_sigs) == 1
    assert sqz_sigs[0]["sl"] == brk_px + 1.75 * 2.0
    assert sqz_sigs[0]["tp2r"] == brk_px - 2.5 * (1.75 * 2.0)

    store = LiveTradeStore(tmp_path / "dual_sqz.db")
    try:
        assert z2_mod.Z2_MAX_EMA233_ATR == 50.0
        sync_out = store.sync_z2_trades(sqz_sigs, setup_type=z2_mod.Z2_SETUP_TYPE, now_ts=cutoff_s)
        assert sync_out["inserted"] == 1
        snap = store.get_z2_state_snapshot()
        assert snap["z2_trades"][0]["setup_tag"] == "SQZ"
        assert snap["z2_trades"][0]["expected_r"] == 2.5

        # Regression: legacy untagged UI sync payloads or stale 6-part duplicates must not double-count clusters
        store._conn.execute(
            """
            INSERT INTO trades(
                trade_key, mode, sym, mt5_symbol, tf, setup_type, side, lots,
                entry_price, sl_price, tp_price, orig_sl_price, risk_usd, expected_r,
                status, opened_ts, filled_ts, trail_rule, confirm_bar_at, z_score, liq_usd
            ) VALUES (?, 'DRY', 'TSLA', 'TSLA', '30M', ?, 'short', 0.01, ?, ?, ?, ?, 0.0, 2.5, 'DRY_CAPPED', ?, ?, 'Z2', ?, 2.5, 0.0)
            """,
            (
                f"DRY:TSLA:30M:{z2_mod.Z2_SETUP_TYPE}:short:{sqz_sigs[0]['confirmBarAt']}",
                z2_mod.Z2_SETUP_TYPE,
                sqz_sigs[0]["confirmClose"],
                sqz_sigs[0]["sl"],
                sqz_sigs[0]["tp2r"],
                sqz_sigs[0]["sl"],
                cutoff_s,
                cutoff_s,
                sqz_sigs[0]["confirmBarAt"],
            ),
        )
        store._conn.commit()
        archived_dup = store.archive_legacy_non_z2_dry_trades(keep_setup=z2_mod.Z2_SETUP_TYPE, now_ts=cutoff_s + 60)
        assert archived_dup >= 1
        assert store.archive_legacy_non_z2_dry_trades(keep_setup=z2_mod.Z2_SETUP_TYPE, now_ts=cutoff_s + 120) == 0
        after_dedup = store.get_z2_state_snapshot()["z2_trades"]
        assert len(after_dedup) == 1
        assert after_dedup[0]["setup_tag"] == "SQZ"
        assert after_dedup[0]["cluster_size"] == 1
    finally:
        store.close()


def test_p0_gap_stop_fill_closed_tail_and_immutable_settled_ledger(tmp_path: Path) -> None:
    # 1. ID 10: Adverse gap-through stop fill must use bar open, NEVER a phantom stop above bar high
    res_gap = z2_mod.evaluate_bar_bracket_progression(
        side="long",
        entry_px=100.0,
        sl_px=99.0,
        tp_px=103.0,
        candles=[{"time": 1_760_000_000, "open": 90.0, "high": 95.0, "low": 89.0, "close": 94.0}],
        start_after_bar_ts=1_759_998_200,
        now_ts=1_760_003_600,
    )
    assert res_gap["resolved"] is True
    assert res_gap["gap_filled"] is True
    assert res_gap["exit_price"] == 90.0
    assert res_gap["realized_r"] == -10.0

    # 2. ID 09: Closed tail bar (isClosed=True / tail_is_forming=False) confirms immediately without needing a successor
    _, trend_c, c30 = _build_f3_feed_fixture(is_bear=True, n_30m=96)
    s_px = float(c30[-2]["close"])
    c30[-2].update({"high": s_px + 3.0, "low": s_px - 1.0, "close": s_px + 0.5, "qvol": 25_000_000.0, "synthShortLiqUsd": 20_000_000.0})
    c30[-1].update({"high": s_px, "low": s_px - 4.0, "close": s_px - 2.5, "qvol": 25_000_000.0, "fr": 0.0001, "isClosed": True})
    cutoff_f = c30[-1]["time"] + 1800
    closed_tail_out = z2_mod.scan_candles_z2_state("BTC", c30, trend_c, cutoff_f, tail_is_forming=False)
    assert len(closed_tail_out["signals"]) == 1
    assert closed_tail_out["signals"][0]["confirmBarAt"] == c30[-1]["time"]

    # 3. ID 03: Already-settled DRY_CLOSED rows stay immutable when late signals arrive after the admission window
    store = LiveTradeStore(tmp_path / "immutable_closed.db")
    try:
        cb = 1_760_000_400
        s_sol = _seed_z2_signal(sym="SOL", confirm_bar_at=cb, entry=100.0, sl=104.0, tp=88.0, status="TP", liq_usd=2_000_000.0)
        store.sync_z2_trades([s_sol], risk_usd=6.0, now_ts=cb + 1800)
        # Seed 2 more open slots filling Top-3 capacity (SOL, AVAX, XRP)
        s_avax = _seed_z2_signal(sym="AVAX", confirm_bar_at=cb, entry=20.0, sl=20.4, tp=18.8, status="TP", liq_usd=1_500_000.0)
        s_xrp = _seed_z2_signal(sym="XRP", confirm_bar_at=cb, entry=1.0, sl=1.04, tp=0.88, status="TP", liq_usd=1_200_000.0)
        store.sync_z2_trades([s_avax, s_xrp], risk_usd=6.0, now_ts=cb + 1800)
        # Much later (past admission cb+3600), a massive lagged BTC signal arrives for old cb!
        s_btc_late = _seed_z2_signal(sym="BTC", confirm_bar_at=cb, entry=50000.0, sl=51000.0, tp=47000.0, status="TP", liq_usd=99_000_000.0)
        store.sync_z2_trades([s_btc_late], risk_usd=6.0, now_ts=cb + 10800)
        by_s = {r["sym"]: r for r in store.get_z2_state_snapshot()["z2_trades"]}
        assert by_s["SOL"]["status"] == "DRY_CLOSED" and by_s["SOL"]["realized_pnl_usd"] == 6.0
        assert by_s["BTC"]["status"] == "DRY_CAPPED"
    finally:
        store.close()


def test_win90_w96_zscore_catches_post_storm_spikes_vs_posmed288() -> None:
    """Backend defaults to posmed288-source-v4 (W=288) with exact bar/batch parity while keeping win90_log1p_z helper intact."""
    from liquidation_terminal.engine.z2_scores import (
        Z2_SCORE_VERSION,
        posmed_log1p_z,
        score_z2_bar,
        score_z2_batch,
        win90_log1p_z,
    )

    assert Z2_SCORE_VERSION == "posmed288-source-v4"
    base_ts = 1_760_000_000
    rows = []
    for i in range(290):
        liq_s = 140_000.0 + (i % 4) * 30_000.0
        if 100 <= i <= 185:
            liq_s = 6_000_000.0 + (i % 5) * 1_500_000.0
        elif i == 288:
            liq_s = 2_200_000.0
        rows.append({
            "time": base_ts + i * 1800,
            "qvol": 10_000_000.0 + (i % 5) * 400_000.0,
            "synthLongLiqUsd": 90_000.0,
            "synthShortLiqUsd": liq_s,
            "liqSource": "synth_of_runtime",
            "isClosed": True,
        })
    hist_288 = [r["synthShortLiqUsd"] for r in rows[:288]]
    z_pm = posmed_log1p_z(hist_288, rows[288]["synthShortLiqUsd"], win=288)
    z_w90 = win90_log1p_z(hist_288, rows[288]["synthShortLiqUsd"], win=96, win_q=0.90)
    assert z_pm < 2.0
    assert z_w90 > 2.0

    sc_bar = score_z2_bar(rows, 288)
    sc_batch = score_z2_batch(rows)[288]
    assert sc_bar["version"] == Z2_SCORE_VERSION
    assert sc_bar["short"]["eligible"] is True
    assert abs(sc_bar["short"]["z"] - z_pm) < 1e-12
    assert abs(sc_batch["short"]["z"] - sc_bar["short"]["z"]) < 1e-12

    # Clean 288-bar baseline triggers > 2.0σ cleanly under default posmed288-source-v4
    calm_rows = [{**r, "synthShortLiqUsd": 18_000_000.0 if idx == 288 else (140_000.0 + (idx % 4) * 30_000.0)} for idx, r in enumerate(rows)]
    calm_sc = score_z2_bar(calm_rows, 288)
    assert calm_sc["short"]["z"] > 2.0
    assert abs(score_z2_batch(calm_rows)[288]["short"]["z"] - calm_sc["short"]["z"]) < 1e-12


def test_pm288_asymmetric_z_and_causal_day_vwap_gates(monkeypatch) -> None:
    """Verify causal UTC-day VWAP gating, Long Z>3 asymmetric cutoff, forming-bar Day VWAP, and midnight reset."""
    # 1. Exact UTC midnight reset verification
    ts_day1_last = 1_760_054_400 - 1800  # 23:30 UTC
    ts_day2_first = 1_760_054_400        # 00:00 UTC next day
    assert ts_day2_first % 86400 == 0
    d, spv, sv, v1 = z2_mod._advance_utc_day_vwap(None, 0.0, 0.0, {"time": ts_day1_last, "high": 202.0, "low": 198.0, "close": 200.0, "volUsd": 1e6})
    assert abs(v1 - 200.0) < 1e-9
    d2, spv2, sv2, v2 = z2_mod._advance_utc_day_vwap(d, spv, sv, {"time": ts_day2_first, "high": 102.0, "low": 98.0, "close": 100.0, "volUsd": 1e6})
    assert d2 == ts_day2_first // 86400 and abs(v2 - 100.0) < 1e-9  # reset to new day's anchor!

    # 2. Short spike <= Day VWAP must NOT arm Watch or Signal
    _, trend_bear, c30_s = _build_f3_feed_fixture(is_bear=True, n_30m=120)
    s_px = float(c30_s[105]["close"])
    c30_s[105].update({"high": s_px + 2.0, "low": s_px - 2.0, "close": s_px - 0.5, "qvol": 25_000_000.0, "synthShortLiqUsd": 25_000_000.0})
    c30_s[106].update({"close": s_px - 4.0})
    cutoff_s = c30_s[-1]["time"] + 1800
    assert z2_mod.scan_candles_z2_state("BTC", c30_s, trend_bear, cutoff_s)["signals"] == []
    assert z2_mod.scan_candles_z2_state("BTC", c30_s, trend_bear, c30_s[106]["time"])["watches"] == []

    # 3. Long with 2.0 < Z <= 3.0 must NOT arm/confirm, while same Day-VWAP setup with Z > 3.0 confirms;
    #    AND if LONG BOS close >= Day VWAP, watch is consumed without confirming!
    _, trend_bull, c30_l = _build_f3_feed_fixture(is_bear=False, n_30m=120)
    b_px = float(c30_l[105]["close"])
    # Craft moderate Long-Liq (~2.5σ: baseline ~14k, ln(1 + 22k/14k) ~ 0.94, vs baseline ~0.69 -> Δ/0.15 ≈ 2.4σ)
    for k in range(105):
        c30_l[k]["synthLongLiqUsd"] = 12_000.0 if k % 2 == 0 else 16_000.0
    c30_l[105].update({"high": b_px - 1.5, "low": b_px - 5.5, "close": b_px - 3.5, "qvol": 25_000_000.0, "synthLongLiqUsd": 23_500.0})
    sc_mid = z2_mod.score_z2_bar(c30_l, 105)["long"]
    assert 2.0 < sc_mid["z"] <= 3.0
    c30_l[106].update({"high": b_px - 0.2, "low": b_px - 3.8, "close": b_px - 0.8, "qvol": 25_000_000.0, "atr": 4.0})
    cutoff_l = c30_l[-1]["time"] + 1800
    assert z2_mod.scan_candles_z2_state("ETH", c30_l, trend_bull, cutoff_l)["signals"] == []

    # Raising Z > 3.0 while BOS closes >= Day VWAP cancels watch cleanly
    c30_l[105]["synthLongLiqUsd"] = 500_000.0
    assert z2_mod.score_z2_bar(c30_l, 105)["long"]["z"] > 3.0
    c30_l[106]["close"] = b_px + 1.5  # > Day VWAP!
    cross_out = z2_mod.scan_candles_z2_state("ETH", c30_l, trend_bull, cutoff_l)
    assert cross_out["signals"] == [] and cross_out["watches"] == []

    # Keeping BOS close < Day VWAP confirms LONG!
    c30_l[106]["close"] = b_px - 0.8
    ok_out = z2_mod.scan_candles_z2_state("ETH", c30_l, trend_bull, cutoff_l)
    assert len(ok_out["signals"]) == 1
    assert ok_out["signals"][0]["side"] == "long"

    # 4. Forming-bar Day VWAP preview watch blocks spike <= Day VWAP for SHORT
    _, trend_f, c30_f = _build_f3_feed_fixture(is_bear=True, n_30m=106)
    f_px = float(c30_f[-1]["close"])
    c30_f[-1].update({"isClosed": False, "close": f_px - 0.4, "qvol": 20_000_000.0, "synthShortLiqUsd": 20_000_000.0})
    f_cut_bad = int(c30_f[-1]["time"]) + 900
    assert z2_mod.scan_candles_z2_state("BTC", c30_f, trend_f, f_cut_bad, tail_is_forming=True)["watches"] == []
    c30_f[-1]["close"] = f_px + 0.8
    w_ok = z2_mod.scan_candles_z2_state("BTC", c30_f, trend_f, f_cut_bad, tail_is_forming=True)["watches"]
    assert len(w_ok) == 1 and w_ok[0].get("isForming") is True


def test_z2_runner_trailing_sl_monotonic() -> None:
    """Z2 late runner trail holds SL undisturbed past +1.25R, locks +0.35R @ 2.0R, and >=+1.50R @ 2.75R."""
    from liquidation_terminal.engine.z2_live_executor import compute_z2_runner_trail_sl

    entry, sl0, atr = 50000.0, 50500.0, 220.0
    # 1. +1.50R MFE -> MUST hold initial stop intact (avoid +1.25R pullback trap)
    sl1, r1, b1, ph1 = compute_z2_runner_trail_sl("short", entry, sl0, sl0, entry, atr, 49250.0, 0.0)
    assert sl1 == sl0 and abs(r1 - 1.50) < 1e-6 and ph1 == "INITIAL"

    # 2. +2.10R MFE -> locks BE + 0.35R (50000 - 175 = 49825)
    sl2, r2, b2, ph2 = compute_z2_runner_trail_sl("short", entry, sl0, sl1, b1, atr, 48950.0, r1)
    assert abs(sl2 - 49825.0) < 1e-6 and abs(r2 - 2.10) < 1e-6 and ph2 == "BE_+0.35R"

    # 3. +3.00R MFE (low=48500) -> locks at least +1.50R (49250) or 1.5*ATR below low (48830)
    sl3, r3, b3, ph3 = compute_z2_runner_trail_sl("short", entry, sl0, sl2, b2, atr, 48500.0, r2)
    assert sl3 <= 48830.0 + 1e-6 and sl3 < sl2 and ph3 == "RUNNER_+1.50R"

    # 4. Adverse retrace -> monotonic invariant NEVER loosens SL
    sl4, r4, _, _ = compute_z2_runner_trail_sl("short", entry, sl0, sl3, b3, atr, 49400.0, r3)
    assert sl4 == sl3 and r4 == r3


def test_z2_live_executor_5132026_sizing_interlocks_trail_and_close(tmp_path: Path, monkeypatch) -> None:
    """Verify MT5 #5132026 $25/trade punch, Algo/margin/spread vetoes, trailing SL, and deal reconciliation."""
    from types import SimpleNamespace
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import ENGINE_MAGIC, Z2LiveExecutor

    class FakeZ2MT5:
        TRADE_ACTION_DEAL = 1
        TRADE_ACTION_SLTP = 6
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def __init__(self, login=12198074, equity=2500.0, margin_free=2000.0, trade_allowed=True):
            self.login = login
            self.equity = equity
            self.balance = equity
            self.margin_free = margin_free
            self.trade_allowed = trade_allowed
            self.positions = []
            self.orders = []
            self.deals = []
            self.sent = []
            self._next_tk = 810001
            self.px_by_sym = {"BTCUSD.pi": (48000.0, 48015.0), "SOLUSD.p": (57.40, 57.70)}

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=self.trade_allowed)
        def account_info(self):
            return SimpleNamespace(
                login=self.login, currency="USD", balance=self.balance, equity=self.equity,
                margin_free=self.margin_free, margin_level=500.0, server="BlueberryMarketsSVG-Live", company="Blueberry",
            )
        def symbol_select(self, sym, enable=True): return sym in self.px_by_sym
        def symbol_info(self, sym):
            if sym not in self.px_by_sym:
                return None
            return SimpleNamespace(
                name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01,
                digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=1.0,
            )
        def symbol_info_tick(self, sym):
            bid, ask = self.px_by_sym[sym]
            return SimpleNamespace(bid=bid, ask=ask, time=int(self._now))
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == self.ORDER_TYPE_BUY else (op - cl)
            cs = 100.0 if sym == "SOLUSD.p" else 1.0
            return round(diff * vol * cs, 4)
        def order_calc_margin(self, otype, sym, vol, op):
            return round(op * vol * 0.50, 2)
        def positions_get(self, **kw): return list(self.positions)
        def orders_get(self, **kw): return list(self.orders)
        def history_deals_get(self, d0, d1, **kw): return list(self.deals)
        def order_send(self, req):
            self.sent.append(dict(req))
            act = req["action"]
            if act == self.TRADE_ACTION_DEAL:
                if "position" in req:
                    pos_tk = int(req["position"])
                    self.positions = [p for p in self.positions if p.ticket != pos_tk]
                    dl_id = self._next_tk
                    self._next_tk += 1
                    self.deals.append(SimpleNamespace(
                        position_id=pos_tk, order=dl_id, entry=1, price=req["price"], profit=-20.0,
                        commission=-0.20, swap=0.0, time=int(self._now), magic=req["magic"], symbol=req["symbol"],
                    ))
                    return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=dl_id, deal=dl_id, price=req["price"], comment="CLOSE")
                tk = self._next_tk
                self._next_tk += 1
                self.positions.append(SimpleNamespace(
                    ticket=tk, symbol=req["symbol"], type=req["type"], volume=req["volume"],
                    price_open=req["price"], sl=req["sl"], tp=req["tp"], profit=0.0,
                    magic=req["magic"], comment=req["comment"],
                ))
                return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=tk, deal=tk, price=req["price"], comment="OK")
            if act == self.TRADE_ACTION_SLTP:
                for p in self.positions:
                    if p.ticket == req["position"]:
                        p.sl = req["sl"]
                        p.tp = req["tp"]
                return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=req["position"], comment="SLTP")
            return SimpleNamespace(retcode=-1, comment="ERR")

    now_i = 1_797_160_000
    now_i -= now_i % 1800
    mt5_f = FakeZ2MT5(equity=2500.0, margin_free=2000.0, trade_allowed=False)
    mt5_f._now = now_i + 60
    store = LiveTradeStore(tmp_path / "live_z2.db")
    try:
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, min_trade_risk_usd=20.0, per_trade_risk_usd=20.0, max_book_risk_usd=60.0)
        cb_fresh = now_i - 1800
        fresh_sig = {
            "sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb_fresh, "confirmedAt": now_i,
            "confirmClose": 48000.0, "sl": 48500.0, "tp2r": 46250.0, "tpRMult": 3.5,
            "atr": 222.22, "zScore": 2.8, "liquidationUsd": 5_000_000.0,
        }
        old_sig = {**fresh_sig, "confirmBarAt": cb_fresh - 7200, "confirmedAt": now_i - 7200}

        # 1. Switch OFF -> DRY only, zero orders even on fresh signal
        out1 = ex.step(signals=[fresh_sig, old_sig], closed_bars_by_sym={}, now_ts=now_i + 60)
        assert out1["mode"] == "DRY" and len(mt5_f.sent) == 0

        # 2. Switch ON with Algo Trading OFF -> INTERLOCK halt, zero orders
        store.set_execution_enabled(True, actor="test", now_ts=now_i + 65)
        out2 = ex.step(signals=[fresh_sig], closed_bars_by_sym={}, now_ts=now_i + 70)
        assert out2["mt5_status"]["reason"] == "ALGO_TRADING_OFF" and len(mt5_f.sent) == 0

        # 3. Algo ON, insufficient margin_free=$10 -> cleanly skipped without order_send
        mt5_f.trade_allowed = True
        mt5_f.margin_free = 10.0
        out3 = ex.step(signals=[fresh_sig], closed_bars_by_sym={}, now_ts=now_i + 80)
        assert out3["recent_actions"][0]["status"] == "INSUFFICIENT_FREE_MARGIN"
        assert len(mt5_f.sent) == 0

        # 4. Margin freed + old backfill ignored + PIT-18 spread veto on SOL + $25 BTC order placed!
        mt5_f.margin_free = 2000.0
        sol_wide_sig = {
            **fresh_sig, "sym": "SOL", "confirmClose": 57.40, "sl": 58.10, "tp2r": 54.95,  # spread 0.30 / SL 0.70 = 42.9% > 20%!
        }
        out4 = ex.step(signals=[old_sig, sol_wide_sig, fresh_sig], closed_bars_by_sym={}, now_ts=now_i + 90)
        deals_sent = [r for r in mt5_f.sent if r["action"] == mt5_f.TRADE_ACTION_DEAL]
        assert len(deals_sent) == 1
        assert deals_sent[0]["symbol"] == "BTCUSD.pi"
        # Terminal logical Bid-SL governs exits; MT5 carries the cushioned catastrophic
        # SL (48500 + 50 = 48550, shield = 0.1R = 50 > 2.5x spread = 37.5), tp=46250.0.
        # 1.00x broker SL sizing: 0.04 lots x $500 = $20.00 <= $20 budget.
        assert deals_sent[0]["volume"] == 0.04
        assert deals_sent[0]["sl"] == 48550.0 and deals_sent[0]["tp"] == 46250.0
        placed_btcs = [a for a in out4["recent_actions"] if a["sym"] == "BTC" and a["status"] == "PLACED"]
        assert len(placed_btcs) == 1 and placed_btcs[0]["logical_sl"] == 48500.0 and placed_btcs[0]["sl"] == 48550.0
        assert out4["open_positions"][0]["sl"] == 48550.0 and out4["open_positions"][0]["sl_mode"] == "BID_LOGICAL"
        assert any(a["sym"] == "SOL" and "PIT-18" in a["status"] for a in out4["recent_actions"])

        # 5. Advance closed 30m bar to +2.10R MFE -> logical ratchets to BE+0.35R (47825.0) and the
        # broker-side catastrophic SL tightens to the cushioned level (47825 + 50 = 47875.0)!
        mt5_f._now = now_i + 1860
        mt5_f.px_by_sym["BTCUSD.pi"] = (47095.0, 47110.0)
        out5 = ex.step(
            signals=[],
            closed_bars_by_sym={"BTC": {"bar_close_ts": now_i + 1800, "high": 47900.0, "low": 46950.0, "close": 47100.0, "atr": 220.0}},
            now_ts=now_i + 1860,
        )
        assert len(out5["trail_edits"]) == 1
        assert out5["trail_edits"][0]["logical_sl"] == 47825.0
        assert out5["trail_edits"][0]["new_sl"] == 47875.0
        assert mt5_f.positions[0].sl == 47875.0
        row_trail = store.get_dashboard_snapshot()["db_trades"][0]
        assert row_trail["trail_sl"] == 47825.0 and row_trail["trail_phase"] == "BE_+0.35R"

        # 6. Simulate broker closing at TP (+$70.00) -> reconciles CLOSED LIVE row in SQLite!
        mt5_f.positions.clear()
        mt5_f.deals.append(SimpleNamespace(
            position_id=810001, order=810001, entry=1, price=46250.0, profit=70.00,
            commission=-0.25, swap=0.0, time=now_i + 3600, magic=ENGINE_MAGIC, symbol="BTCUSD.pi",
        ))
        mt5_f._now = now_i + 3620
        ex.step(signals=[], closed_bars_by_sym={}, now_ts=now_i + 3620)
        snap = store.get_dashboard_snapshot()
        live_rows = [t for t in snap["db_trades"] if t["mode"] == "LIVE"]
        assert len(live_rows) == 1 and live_rows[0]["status"] == "CLOSED"
        assert abs(snap["pnl_summary"]["live_closed_pnl_usd"] - 69.75) < 1e-6
    finally:
        store.close()


def test_z2_live_executor_spread_gate_max_4_positions_and_10_to_15_risk(tmp_path: Path) -> None:
    """Verify default $15-$20 per-trade risk, bps + PIT-18 spread gate, and max 4 running MT5 positions."""
    from types import SimpleNamespace
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    class FakeSpreadCapMT5:
        TRADE_ACTION_DEAL = 1
        TRADE_ACTION_SLTP = 6
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def __init__(self) -> None:
            self._now = 1_797_160_090
            self._next_tk = 910001
            self.sent: list[dict[str, object]] = []
            self.px_by_sym = {
                "BTCUSD.pi": (48000.0, 48100.0, 2, 0.01, 1.0),     # 20.8 bps > 10.0 bps BTC ceiling (<= 20% of 750 SL!)
                "ETHUSD.pi": (1500.0, 1502.0, 2, 0.01, 1.0),       # 13.3 bps <= 30.0 bps ETH ceiling
                "AUDUSD.pi": (0.65000, 0.65001, 5, 0.00001, 100000.0),  # 0.15 bps <= 5.0 bps FX ceiling
                "NZDUSD.pi": (0.54000, 0.54001, 5, 0.00001, 100000.0),  # 0.19 bps <= 5.0 bps FX ceiling
                "USDCHF.pi": (0.86000, 0.86080, 5, 0.00001, 100000.0),  # 9.3 bps > 5.0 bps FX ceiling (<= 20% of 0.005 SL!)
                "XAUUSD.pi": (3700.0, 3700.5, 2, 0.01, 100.0),     # 1.35 bps, min 0.01 lot on $25 SL = $25 > $15 cap!
            }
            # Seed 2 existing manual open positions (magic=0) on #5132026
            self.positions = [
                SimpleNamespace(ticket=21073644, symbol="BTCUSD.pi", type=1, volume=0.01, price_open=47820.0, sl=48370.0, tp=45600.0, profit=3.0, magic=0, comment="manual"),
                SimpleNamespace(ticket=21073649, symbol="BTCUSD.pi", type=1, volume=0.03, price_open=47806.66, sl=48370.0, tp=45600.0, profit=8.5, magic=0, comment="manual"),
            ]

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=2460.0, equity=2471.5,
                margin_free=1515.0, margin_level=258.5, server="BlueberryMarketsSVG-Live", company="Blueberry",
            )
        def symbol_select(self, sym, enable=True): return sym in self.px_by_sym
        def symbol_info(self, sym):
            row = self.px_by_sym.get(sym)
            if row is None:
                return None
            return SimpleNamespace(
                name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01,
                digits=row[2], point=row[3], trade_stops_level=0, filling_mode=3, trade_contract_size=row[4],
            )
        def symbol_info_tick(self, sym):
            row = self.px_by_sym[sym]
            return SimpleNamespace(bid=row[0], ask=row[1], time=int(self._now))
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == self.ORDER_TYPE_BUY else (op - cl)
            cs = self.px_by_sym[sym][4]
            return round(diff * vol * cs, 4)
        def order_calc_margin(self, otype, sym, vol, op):
            return 35.0 * vol
        def positions_get(self, **kw): return list(self.positions)
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return []
        def order_send(self, req):
            self.sent.append(dict(req))
            if req["action"] == self.TRADE_ACTION_SLTP:
                for p in self.positions:
                    if p.ticket == req["position"]:
                        p.sl = req["sl"]
                        p.tp = req["tp"]
                return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=req["position"], comment="SLTP")
            tk = self._next_tk
            self._next_tk += 1
            self.positions.append(SimpleNamespace(
                ticket=tk, symbol=req["symbol"], type=req["type"], volume=req["volume"],
                price_open=req["price"], sl=req["sl"], tp=req["tp"], profit=0.0,
                magic=req["magic"], comment=req["comment"],
            ))
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=tk, deal=tk, price=req["price"], comment="OK")

    now_i = 1_797_160_000
    now_i -= now_i % 1800
    cb_fresh = now_i - 1800
    mt5_f = FakeSpreadCapMT5()
    mt5_f._now = now_i + 60
    store = LiveTradeStore(tmp_path / "live_spread_cap.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i + 10)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, adopt_manual_sls=True)
        assert ex.min_trade_risk_usd == 15.0
        assert ex.per_trade_risk_usd == 20.0
        assert ex.max_book_risk_usd == 120.0
        assert ex.max_open_positions == 4

        sigs_gate = [
            # Vetoed by live bps spread gate: 20.8 bps > 10.0 bps BTC ceiling (even though 100/750 = 13.3% <= 20% SL)
            {"sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 48000.0, "sl": 48750.0, "tp2r": 45375.0, "tpRMult": 3.5, "atr": 333.3, "zScore": 4.0, "liquidationUsd": 9_000_000.0},
            # Vetoed by FX spread gate: 9.3 bps > 5.0 bps FX ceiling (even though 0.0008/0.0050 = 16% <= 20% SL)
            {"sym": "USDCHF", "side": "long", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 0.86080, "sl": 0.85580, "tp2r": 0.87830, "tpRMult": 3.5, "atr": 0.0022, "zScore": 3.9, "liquidationUsd": 8_000_000.0},
            # Vetoed by Gate 11: min 0.01 XAU lot on $35 SL risks $35 > $25 max risk cap
            {"sym": "XAU", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 3700.0, "sl": 3735.0, "tp2r": 3577.5, "tpRMult": 3.5, "atr": 15.5, "zScore": 3.8, "liquidationUsd": 7_000_000.0},
            # Punched slot #3 (z=3.5 -> $25.00 target on AUDUSD SL=0.0025 -> 1.0x sizing -> 0.10 lots = $25.00)
            {"sym": "AUDUSD", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 0.65000, "sl": 0.65250, "tp2r": 0.64125, "tpRMult": 3.5, "atr": 0.0011, "zScore": 3.5, "liquidationUsd": 5_000_000.0},
            # Punched slot #4 (low z=2.0 -> $15.00 target on ETH SL=$25 -> 1.0x sizing -> 0.60 lots = $15.00)
            {"sym": "ETH", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 1500.0, "sl": 1525.0, "tp2r": 1412.5, "tpRMult": 3.5, "atr": 11.1, "zScore": 2.0, "liquidationUsd": 6_000_000.0},
            # Rejected by max 4 running positions cap (2 manual + 2 auto = 4/4)
            {"sym": "NZDUSD", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 0.54000, "sl": 0.54250, "tp2r": 0.53125, "tpRMult": 3.5, "atr": 0.0011, "zScore": 1.5, "liquidationUsd": 4_000_000.0},
        ]

        out = ex.step(signals=sigs_gate, closed_bars_by_sym={}, now_ts=now_i + 60)
        assert out["min_trade_risk_usd"] == 15.0
        assert out["per_trade_risk_usd"] == 20.0
        assert out["max_open_positions"] == 4
        assert len(mt5_f.positions) == 4  # 2 manual + 2 auto = strict max 4 running positions
        placed = [a for a in out["recent_actions"] if a["status"] == "PLACED"]
        # Punch order is z-first (Patch 0003 parity): AUDUSD (z=3.5) before ETH (z=2.0).
        assert [(a["sym"], a["risk_usd"]) for a in placed] == [("AUDUSD", 20.0), ("ETH", 15.0)]
        assert all(a["sl"] > 0.0 and a["logical_sl"] > 0.0 for a in placed)
        assert len(out["open_positions"]) == 4
        assert all(p["sl"] > 0.0 and p["sl_mode"] == "BID_LOGICAL" and p["logical_sl"] > 0.0 for p in out["open_positions"])
        assert round(out["book_risk_usd"], 2) == 57.40  # $22.40 manual + $20.00 AUDUSD + $15.00 ETH (1R to logical)
        assert out["sl_monitor"]["tracked_positions"] == 4
        assert any(a["sym"] == "BTC" and "SPREAD_GATE_VETO" in a["status"] for a in out["recent_actions"])
        assert any(a["sym"] == "USDCHF" and "SPREAD_GATE_VETO" in a["status"] for a in out["recent_actions"])
        assert any(a["sym"] == "XAU" and "Gate 11 veto" in a["status"] for a in out["recent_actions"])
        assert any(a["sym"] == "NZDUSD" and "MAX_OPEN_POSITIONS_REACHED(4/4)" in a["status"] for a in out["recent_actions"])
    finally:
        store.close()


def test_z2_live_executor_20_to_25_band_step_up_xmr_btc_and_margin_decimal_grid(tmp_path: Path) -> None:
    """Discrete-step sizing lands XMR/BTC cleanly inside $20-$25 without false 1.2x Gate 11 veto, and margin downscale stays on exact Decimal step."""
    from types import SimpleNamespace
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    class FakeStepMT5:
        TRADE_ACTION_DEAL = 1
        TRADE_ACTION_SLTP = 6
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def __init__(self, margin_free: float = 2286.63) -> None:
            self._now = 1_797_310_000
            self._next_tk = 960001
            self.margin_free = margin_free
            self.sent: list[dict[str, object]] = []
            self.positions: list[object] = []
            # (bid, ask, digits, point, cs, vmin, vstep, margin_per_lot)
            self.specs = {
                "XMRUSD.p": (353.0, 353.55, 2, 0.01, 100.0, 0.01, 0.01, 17715.0),
                "BTCUSD.pi": (48000.0, 48005.0, 2, 0.01, 1.0, 0.01, 0.01, 480.0),
                "BCHUSD.p": (250.0, 250.2, 2, 0.01, 1.0, 0.1, 0.1, 500.0),
            }

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=2621.70, equity=2648.16,
                margin_free=self.margin_free, margin_level=900.0, server="BlueberryMarketsSVG-Live", company="Blueberry",
            )
        def symbol_select(self, sym, enable=True): return sym in self.specs
        def symbol_info(self, sym):
            row = self.specs.get(sym)
            if row is None:
                return None
            return SimpleNamespace(
                name=sym, visible=True, trade_mode=4, volume_min=row[5], volume_max=100.0, volume_step=row[6],
                digits=row[2], point=row[3], trade_stops_level=0, filling_mode=3, trade_contract_size=row[4],
            )
        def symbol_info_tick(self, sym):
            row = self.specs[sym]
            return SimpleNamespace(bid=row[0], ask=row[1], time=int(self._now))
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == self.ORDER_TYPE_BUY else (op - cl)
            return round(diff * vol * self.specs[sym][4], 4)
        def order_calc_margin(self, otype, sym, vol, op):
            return round(vol * self.specs[sym][7], 2)
        def positions_get(self, **kw): return list(self.positions)
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return []
        def order_send(self, req):
            self.sent.append(dict(req))
            tk = self._next_tk
            self._next_tk += 1
            self.positions.append(SimpleNamespace(
                ticket=tk, symbol=req["symbol"], type=req["type"], volume=req["volume"],
                price_open=req["price"], sl=req["sl"], tp=req["tp"], profit=0.0,
                magic=req["magic"], comment=req["comment"],
            ))
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=tk, deal=tk, price=req["price"], comment="OK")

    now_i = 1_797_310_000
    now_i -= now_i % 1800
    cb_fresh = now_i - 1800
    mt5_f = FakeStepMT5(margin_free=2286.63)
    mt5_f._now = now_i + 30
    store = LiveTradeStore(tmp_path / "band_25_30.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, min_trade_risk_usd=15.0, max_open_positions=0, max_book_risk_usd=0.0)
        sigs = [
            # XMR raw SL=8.00 ($8.00 per 0.01 lot): 0.01=$8.00 < $15.00 -> steps up cleanly to 0.02 lots = $16.00 within [$15, $20]!
            {"sym": "XMR", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
             "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 353.0, "sl": 361.0, "tp2r": 325.0, "tpRMult": 3.5,
             "atr": 3.56, "zScore": 2.0, "liquidationUsd": 150_000.0},
            # BTC raw SL=550 ($5.50 per 0.01 lot): z=2.1 targets ~$15.33; 0.02=$11.00 < $15 -> steps up to 0.03=$16.50 within [$15, $20]!
            {"sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
             "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 48000.0, "sl": 48550.0, "tp2r": 46075.0, "tpRMult": 3.5,
             "atr": 244.44, "zScore": 2.1, "liquidationUsd": 2_000_000.0},
        ]
        out = ex.step(signals=sigs, closed_bars_by_sym={}, now_ts=now_i + 30)
        placed = {a["sym"]: a for a in out["recent_actions"] if a["status"] == "PLACED"}
        assert placed["XMR"]["lots"] == 0.02 and 15.0 <= placed["XMR"]["risk_usd"] <= 20.0
        assert placed["BTC"]["lots"] == 0.03 and 15.0 <= placed["BTC"]["risk_usd"] <= 20.0

        # Margin-constrained BCH (vstep=0.1, cs=1.0): free=$300 -> max_usable=270 -> max 0.5 lots.
        # P1-5 / Z2-009: SL=25 ($12.50 at 0.5 lots) is below the $15.00 floor and MUST veto;
        # raising SL=36 ($3.60/0.1 lot) fits inside [$15, $20] at exact Decimal 0.5 lots -> $18.00!
        mt5_f.margin_free = 300.0
        bch_veto_sig = {
            "sym": "BCH", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb_fresh, "confirmedAt": now_i,
            "confirmClose": 250.0, "sl": 275.0, "tp2r": 162.5, "tpRMult": 3.5,
            "atr": 11.11, "zScore": 3.2, "liquidationUsd": 400_000.0,
        }
        out_bch_veto = ex.step(signals=[bch_veto_sig], closed_bars_by_sym={}, now_ts=now_i + 60)
        assert not [a for a in out_bch_veto["recent_actions"] if a["sym"] == "BCH" and a["status"] == "PLACED"]
        assert any(a["sym"] == "BCH" and a["status"] == "MARGIN_BELOW_MIN_RISK" for a in out_bch_veto["recent_actions"])

        bch_ok_sig = {
            **bch_veto_sig,
            "confirmBarAt": cb_fresh + 1800, "confirmedAt": now_i + 30,
            "sl": 286.0, "tp2r": 124.0, "atr": 16.0,
        }
        out_bch_ok = ex.step(signals=[bch_ok_sig], closed_bars_by_sym={}, now_ts=now_i + 75)
        bch_placed = [a for a in out_bch_ok["recent_actions"] if a["sym"] == "BCH" and a["status"] == "PLACED"]
        assert len(bch_placed) == 1 and bch_placed[0]["lots"] == 0.5 and bch_placed[0]["risk_usd"] == 18.0
    finally:
        store.close()


def test_z2_live_executor_eet_clock_offset_and_genuine_stale_veto(tmp_path: Path) -> None:
    """UTC+2 EET broker ticks (+7220s) punch normally while genuinely stale lagging feeds still veto."""
    from types import SimpleNamespace
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    now_i = 1_797_231_660

    class FakeEetMT5:
        TRADE_ACTION_DEAL = 1
        TRADE_ACTION_SLTP = 6
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def __init__(self) -> None:
            self.sent: list[dict[str, object]] = []
            self.positions: list[object] = []
            self._next_tk = 920001
            self.ticks = {
                "BTCUSD.pi": (47500.0, 47510.0, now_i + 7220),   # live UTC+2 EET
                "EURUSD.pi": (1.07850, 1.07852, now_i + 7220),   # live UTC+2 EET
                "ETHUSD.pi": (1480.0, 1482.0, now_i + 3600),     # frozen 1h behind broker clock!
            }

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=2500.0, equity=2500.0,
                margin_free=2000.0, margin_level=500.0, server="BlueberryMarketsSVG-Live", company="Blueberry",
            )
        def symbol_select(self, sym, enable=True): return sym in self.ticks
        def symbol_info(self, sym):
            if sym not in self.ticks:
                return None
            return SimpleNamespace(
                name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01,
                digits=5 if "EUR" in sym else 2, point=1e-5 if "EUR" in sym else 0.01,
                trade_stops_level=0, filling_mode=3, trade_contract_size=100000.0 if "EUR" in sym else 1.0,
            )
        def symbol_info_tick(self, sym):
            row = self.ticks.get(sym)
            return SimpleNamespace(bid=row[0], ask=row[1], time=row[2]) if row else None
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == self.ORDER_TYPE_BUY else (op - cl)
            cs = 100000.0 if "EUR" in sym else 1.0
            return round(diff * vol * cs, 4)
        def order_calc_margin(self, otype, sym, vol, op): return 25.0 * vol
        def positions_get(self, **kw): return list(self.positions)
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return []
        def order_send(self, req):
            self.sent.append(dict(req))
            if req["action"] == self.TRADE_ACTION_SLTP:
                for p in self.positions:
                    if p.ticket == req["position"]:
                        p.sl = req["sl"]
                        p.tp = req["tp"]
                return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=req["position"], comment="SLTP")
            tk = self._next_tk
            self._next_tk += 1
            self.positions.append(SimpleNamespace(
                ticket=tk, symbol=req["symbol"], type=req["type"], volume=req["volume"],
                price_open=req["price"], sl=req["sl"], tp=req["tp"], profit=0.0,
                magic=req["magic"], comment=req["comment"],
            ))
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=tk, deal=tk, price=req["price"], comment="OK")

    mt5_f = FakeEetMT5()
    store = LiveTradeStore(tmp_path / "live_eet.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i - 60)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f)
        cb_fresh = now_i - 1860
        sigs = [
            {"sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i - 60,
             "confirmClose": 47500.0, "sl": 48200.0, "tp2r": 45050.0, "tpRMult": 3.5, "atr": 311.0, "zScore": 3.0, "liquidationUsd": 8_000_000.0},
            {"sym": "ETH", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i - 60,
             "confirmClose": 1480.0, "sl": 1505.0, "tp2r": 1392.5, "tpRMult": 3.5, "atr": 11.1, "zScore": 3.0, "liquidationUsd": 6_000_000.0},
        ]
        out = ex.step(signals=sigs, closed_bars_by_sym={}, now_ts=now_i)
        placed = [a["sym"] for a in out["recent_actions"] if a["status"] == "PLACED"]
        assert placed == ["BTC"]
        assert all(a["sym"] != "ETH" for a in out["recent_actions"])
        logs = store.get_dashboard_snapshot()["trading_logs"]
        assert any(l["sym"] == "ETH" and "LIVE_SKIP_STALE_TICK" in l["message"] and "tz=+2h" in l["message"] for l in logs)
    finally:
        store.close()


def test_z2_live_executor_spread_spike_shield_and_logical_sl_close(tmp_path: Path) -> None:
    """Ask spike above SHORT logical_sl must hold; Bid touching logical_sl closes immediately; LONG ignores Bid rollover spike."""
    from types import SimpleNamespace
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import ENGINE_MAGIC, Z2LiveExecutor

    now_i = 1_797_231_660

    class FakeShieldMT5:
        TRADE_ACTION_DEAL = 1
        TRADE_ACTION_SLTP = 6
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def __init__(self) -> None:
            self._now = now_i
            self._next_tk = 930001
            self.sent: list[dict[str, object]] = []
            self.positions: list[object] = []
            self.deals: list[object] = []
            self.px = {
                "ETHUSD.pi": (1475.0, 1478.0),    # spread = 3.0 (20.3 bps)
                "USDCHF.pi": (0.86300, 0.86305),  # spread = 0.00005 (0.58 bps)
            }

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=2500.0, equity=2500.0,
                margin_free=2000.0, margin_level=500.0, server="BlueberryMarketsSVG-Live", company="Blueberry",
            )
        def symbol_select(self, sym, enable=True): return sym in self.px
        def symbol_info(self, sym):
            d, pt, cs = (5, 1e-5, 100000.0) if "CHF" in sym else (2, 0.01, 1.0)
            return SimpleNamespace(
                name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01,
                digits=d, point=pt, trade_stops_level=0, filling_mode=3, trade_contract_size=cs,
            )
        def symbol_info_tick(self, sym):
            b, a = self.px[sym]
            return SimpleNamespace(bid=b, ask=a, time=int(self._now))
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == self.ORDER_TYPE_BUY else (op - cl)
            cs = 100000.0 if "CHF" in sym else 1.0
            return round(diff * vol * cs, 4)
        def order_calc_margin(self, otype, sym, vol, op): return 20.0 * vol
        def positions_get(self, **kw): return list(self.positions)
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return list(self.deals)
        def order_send(self, req):
            self.sent.append(dict(req))
            if "position" in req:
                tk = int(req["position"])
                pos = next((p for p in self.positions if p.ticket == tk), None)
                self.positions = [p for p in self.positions if p.ticket != tk]
                dl_id = self._next_tk
                self._next_tk += 1
                if pos is not None:
                    self.deals.append(SimpleNamespace(
                        position_id=tk, order=dl_id, entry=1, price=req["price"], profit=-10.0,
                        commission=0.0, swap=0.0, time=int(self._now), magic=ENGINE_MAGIC, symbol=pos.symbol,
                    ))
                return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=dl_id, deal=dl_id, price=req["price"], comment="CLOSE")
            tk = self._next_tk
            self._next_tk += 1
            self.positions.append(SimpleNamespace(
                ticket=tk, symbol=req["symbol"], type=req["type"], volume=req["volume"],
                price_open=req["price"], sl=req["sl"], tp=req["tp"], profit=0.0,
                magic=req["magic"], comment=req["comment"],
            ))
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=tk, deal=tk, price=req["price"], comment="OK")

    mt5_f = FakeShieldMT5()
    store = LiveTradeStore(tmp_path / "live_shield.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i - 30)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, max_spread_bps_by_sym={"ETH": 30.0})
        cb_fresh = now_i - 1800
        sigs = [
            # ETH SHORT: entry=1475.0, sl_dist=25.0 -> logical_sl=1500.0, server_sl=1507.50 (shield=2.5*3=7.50)
            {"sym": "ETH", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 1475.0, "sl": 1500.0, "tp2r": 1387.5, "tpRMult": 3.5, "atr": 11.1, "zScore": 3.0, "liquidationUsd": 5_000_000.0},
            # USDCHF LONG: entry=0.86305, sl_dist=0.00200 -> logical_sl=0.86105, server_sl=0.86085
            {"sym": "USDCHF", "side": "long", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 0.86305, "sl": 0.86105, "tp2r": 0.87005, "tpRMult": 3.5, "atr": 0.00089, "zScore": 3.0, "liquidationUsd": 4_000_000.0},
        ]
        out = ex.step(signals=sigs, closed_bars_by_sym={}, now_ts=now_i)
        assert len(mt5_f.positions) == 2
        eth_act = next(a for a in out["recent_actions"] if a["sym"] == "ETH")
        assert eth_act["logical_sl"] == 1500.0 and eth_act["sl"] == 1507.50  # cushioned: 2.5x spread shield
        assert {p.sl for p in mt5_f.positions} == {1507.50, 0.86085}
        assert all(p.tp != 0.0 for p in mt5_f.positions)

        # 1. Ask spread blows out on ETH (Bid=1497.0 < 1500, Ask=1503.5 > 1500); Bid rollover spike on USDCHF (Bid=0.86095, Ask=0.86295, wide!)
        mt5_f._now = now_i + 30
        mt5_f.px["ETHUSD.pi"] = (1497.0, 1503.5)
        mt5_f.px["USDCHF.pi"] = (0.86095, 0.86295)
        hits1 = ex.monitor_logical_stops(now_i + 30)
        assert hits1 == [] and len(mt5_f.positions) == 2  # BOTH survived spread blowout!

        # 2. Genuine chart Bid touches ETH logical SL (1500.2 >= 1500.0) & USDCHF drops cleanly under normal spread (0.86100, 0.86105)
        mt5_f._now = now_i + 60
        mt5_f.px["ETHUSD.pi"] = (1500.2, 1503.2)
        mt5_f.px["USDCHF.pi"] = (0.86100, 0.86105)
        hits2 = ex.monitor_logical_stops(now_i + 60)
        assert {h["sym"] for h in hits2} == {"ETH", "USDCHF"}
        assert len(mt5_f.positions) == 0
    finally:
        store.close()


def test_z2_tracker_midbar_signal_cache_punches_on_late_toggle(tmp_path: Path, monkeypatch) -> None:
    """If LIVE is enabled mid-bar (<900s after confirm), cached fresh signals still auto-punch."""
    from types import SimpleNamespace
    import liquidation_terminal.engine.liq_z2_tracker as zt
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore

    now_i = 1_797_231_660
    bar_c = (now_i // 1800) * 1800
    cb = bar_c - 1800

    class FakeLateToggleMT5:
        TRADE_ACTION_DEAL = 1
        TRADE_ACTION_SLTP = 6
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def __init__(self) -> None:
            self.sent: list[dict[str, object]] = []
            self.positions: list[object] = []

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=2500.0, equity=2500.0,
                margin_free=2000.0, margin_level=500.0, server="BlueberryMarketsSVG-Live", company="Blueberry",
            )
        def symbol_select(self, sym, enable=True): return sym == "BTCUSD.pi"
        def symbol_info(self, sym):
            if sym != "BTCUSD.pi":
                return None
            return SimpleNamespace(
                name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01,
                digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=1.0,
            )
        def symbol_info_tick(self, sym):
            return SimpleNamespace(bid=47500.0, ask=47510.0, time=now_i + 120 + 7200)
        def order_calc_profit(self, otype, sym, vol, op, cl):
            return round((op - cl) * vol, 4)
        def order_calc_margin(self, otype, sym, vol, op): return 20.0 * vol
        def positions_get(self, **kw): return list(self.positions)
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return []
        def order_send(self, req):
            self.sent.append(dict(req))
            self.positions.append(SimpleNamespace(
                ticket=940001, symbol=req["symbol"], type=req["type"], volume=req["volume"],
                price_open=req["price"], sl=req["sl"], tp=req["tp"], profit=0.0,
                magic=req["magic"], comment=req["comment"],
            ))
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=940001, deal=940001, price=req["price"], comment="OK")

    monkeypatch.setattr(
        zt,
        "_safe_scan_z2_state",
        lambda sym, now_ts, **kw: {
            "sym": "BTC", "signals": [{
                "sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
                "confirmBarAt": cb, "confirmedAt": bar_c, "confirmClose": 47500.0,
                "sl": 48200.0, "tp2r": 45050.0, "tpRMult": 3.5, "atr": 311.0,
                "zScore": 3.0, "liquidationUsd": 8_000_000.0,
            }], "watches": [], "lastClosedAt": bar_c, "lastClosedBar": None, "dataUnavailable": False,
        },
    )
    monkeypatch.setattr(zt, "reconcile_open_z2_trades", lambda *a, **kw: {"checked": 0, "closed": 0, "sudo_latched": 0, "still_open": 0})
    monkeypatch.setattr(zt, "is_narrative_json_mode", lambda *a: False)

    mt5_f = FakeLateToggleMT5()
    store = LiveTradeStore(tmp_path / "tracker_cache.db")
    try:
        tr = zt.LiqZ2DryTracker(store, symbols=["BTC"], enable_live_execution=True, mt5_mod=mt5_f)
        # 1. Bar flips while DRY (execution OFF): scans, caches signal, 0 MT5 sends
        tr.step_once(now_ts=bar_c + 10, force_scan=True)
        assert len(mt5_f.sent) == 0

        # 2. User turns LIVE ON 120s later (same bar, no full rescan!) -> cached signal punches!
        store.set_execution_enabled(True, actor="test", now_ts=bar_c + 100)
        out2 = tr.step_once(now_ts=bar_c + 120, force_scan=False)
        assert len(mt5_f.sent) == 1 and out2["recent_actions"][0]["status"] == "PLACED"
    finally:
        store.close()


def test_z2_live_executor_index_cfd_routing_and_scaled_proxy_sl_trail(tmp_path: Path) -> None:
    """Index ETFs (SPY->SP500.p, QQQ->NAS100.p) resolve `.p` CFDs, scale SL/ATR, and trail accurately."""
    from types import SimpleNamespace
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor, _resolve_mt5_symbol

    now_i = 1_797_240_600
    cb = (now_i // 1800) * 1800 - 1800

    class FakeIndexMT5:
        TRADE_ACTION_DEAL = 1
        TRADE_ACTION_SLTP = 6
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008
        TIMEFRAME_M30 = 30

        def __init__(self) -> None:
            self.sent: list[dict[str, object]] = []
            self.positions: list[object] = []
            self.bid = 7105.00
            self.ask = 7105.83
            self.bar_low = 7080.0
            self.bar_high = 7112.0

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=2500.0, equity=2500.0,
                margin_free=2000.0, margin_level=500.0, server="BlueberryMarketsSVG-Live", company="Blueberry",
            )
        def symbol_select(self, sym, enable=True): return sym in ("SP500.p", "NAS100.p")
        def symbol_info(self, sym):
            if sym not in ("SP500.p", "NAS100.p"):
                return None
            return SimpleNamespace(
                name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01,
                digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=10.0,
            )
        def symbol_info_tick(self, sym):
            if sym == "SP500.p":
                return SimpleNamespace(bid=self.bid, ask=self.ask, time=now_i + 7200)
            if sym == "NAS100.p":
                return SimpleNamespace(bid=26438.0, ask=26439.2, time=now_i + 7200)
            return None
        def copy_rates_from_pos(self, sym, tf, start, count):
            if sym != "SP500.p":
                return None
            return [
                {"time": cb + 7200 - 1800, "open": 7100.0, "high": 7110.0, "low": 7095.0, "close": 7106.0},
                {"time": cb + 7200, "open": 7106.0, "high": self.bar_high, "low": self.bar_low, "close": 7105.0},
                {"time": cb + 7200 + 1800, "open": 7105.0, "high": 7108.0, "low": 7102.0, "close": 7105.0},
            ]
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == self.ORDER_TYPE_BUY else (op - cl)
            return round(diff * vol * 10.0, 4)
        def order_calc_margin(self, otype, sym, vol, op): return 71.05 * vol * 100.0
        def positions_get(self, **kw): return list(self.positions)
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return []
        def order_send(self, req):
            self.sent.append(dict(req))
            if req["action"] == self.TRADE_ACTION_SLTP:
                for p in self.positions:
                    if p.ticket == req["position"]:
                        p.sl = req["sl"]
                        p.tp = req["tp"]
                return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, comment="MOD")
            self.positions.append(SimpleNamespace(
                ticket=950001, symbol=req["symbol"], type=req["type"], volume=req["volume"],
                price_open=req["price"], sl=req["sl"], tp=req["tp"], profit=0.0,
                magic=req["magic"], comment=req["comment"],
            ))
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=950001, deal=950001, price=req["price"], comment="OK")

    mt5_f = FakeIndexMT5()
    assert _resolve_mt5_symbol(mt5_f, "SPY") == "SP500.p"
    assert _resolve_mt5_symbol(mt5_f, "SP500") == "SP500.p"
    assert _resolve_mt5_symbol(mt5_f, "QQQ") == "NAS100.p"
    assert _resolve_mt5_symbol(mt5_f, "NDX100") == "NAS100.p"

    store = LiveTradeStore(tmp_path / "idx.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f)
        # SPY short @ 710.50 with sl=713.50 (dist=3.00 -> ~30.0 pts scaled on SP500.p)
        sigs = [{
            "sym": "SPY", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb, "confirmedAt": cb + 1800, "confirmClose": 710.50,
            "sl": 713.50, "tp2r": 700.00, "tpRMult": 3.5, "atr": 1.3333,
            "zScore": 3.0, "liquidationUsd": 5_000_000.0,
        }]
        out = ex.step(signals=sigs, closed_bars_by_sym={}, now_ts=now_i)
        act = out["recent_actions"][0]
        assert act["status"] == "PLACED" and act["msym"] == "SP500.p" and act["sl"] == 7138.0  # cushioned catastrophic SL (+3.0)
        # Scaled SL ~ 7105 + 30.0 = 7135.0 (terminal logical); z=3.0 sizing ($18.33 target) -> 0.06 lots ($18.00)
        assert 7134.0 <= act["logical_sl"] <= 7136.0
        assert act["lots"] == 0.06 and 15.0 <= act["risk_usd"] <= 20.0

        # Mild M30 close on SPY (708.0 = ~+0.83R) must NOT trigger phantom +100R BE lock!
        edits = ex._manage_trailing_stops(
            mt5_f,
            {"SPY": {"bar_close_ts": cb + 3600, "low": 708.0, "high": 711.2, "atr": 1.33}},
            out["open_positions"],
            now_i + 1800,
        )
        assert edits == [] and mt5_f.positions[0].sl == 7138.0
        assert ex.store.get_kv("pos_trail")["950001"]["logical_sl"] == act["logical_sl"]
    finally:
        store.close()


def test_z2_live_executor_intrabar_bid_touch_and_wide_pit18_shield(tmp_path: Path) -> None:
    """Wide PIT-18 spread gets full 2.5x shield (<=0.65x), and intrabar Bid touches trigger immediate close while ignoring pre-entry/pre-trail ticks."""
    from types import SimpleNamespace
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import ENGINE_MAGIC, Z2LiveExecutor, compute_spread_safe_server_sl

    assert abs(compute_spread_safe_server_sl("short", 100.0, 0.18, 1.0, 2) - 100.45) < 1e-9

    now_i = 1_797_240_000
    now_msc = now_i * 1000
    cb = ((now_i - 1800) // 1800) * 1800

    class FakeIntrabarMT5:
        TRADE_ACTION_DEAL = 1
        TRADE_ACTION_SLTP = 6
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008
        COPY_TICKS_ALL = 0

        def __init__(self) -> None:
            self.now_msc = now_msc
            self.sent: list[dict[str, object]] = []
            self.positions: list[object] = []
            self.deals: list[object] = []
            self.bid = 57.00
            self.ask = 57.18  # spread = 0.18 (18% of 1.00 SL dist -> PIT-18 valid)
            # Include a pre-entry tick above logical SL (58.20) that MUST be ignored
            self.ticks: list[dict[str, float | int]] = [
                {"time": now_i - 5, "time_msc": now_msc - 5000, "bid": 58.20, "ask": 58.38},
                {"time": now_i, "time_msc": now_msc, "bid": 57.00, "ask": 57.18},
            ]

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=2500.0, equity=2500.0,
                margin_free=2000.0, margin_level=500.0, server="BlueberryMarketsSVG-Live", company="Blueberry",
            )
        def symbol_select(self, sym, enable=True): return sym == "SOLUSD.p"
        def symbol_info(self, sym):
            return SimpleNamespace(
                name="SOLUSD.p", visible=True, trade_mode=4, volume_min=0.1, volume_max=100.0, volume_step=0.1,
                digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=1.0,
            )
        def symbol_info_tick(self, sym):
            return SimpleNamespace(bid=self.bid, ask=self.ask, time=int(self.now_msc // 1000), time_msc=self.now_msc)
        def copy_ticks_from(self, sym, since_sec, count, flags):
            return [t for t in self.ticks if int(t["time"]) >= int(since_sec)][:count]
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == self.ORDER_TYPE_BUY else (op - cl)
            return round(diff * vol * 1.0, 4)
        def order_calc_margin(self, otype, sym, vol, op): return 15.0 * vol
        def positions_get(self, **kw): return list(self.positions)
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return list(self.deals)
        def order_send(self, req):
            self.sent.append(dict(req))
            if "position" in req:
                tk = int(req["position"])
                self.positions = [p for p in self.positions if p.ticket != tk]
                self.deals.append(SimpleNamespace(
                    position_id=tk, order=990001, entry=1, price=req["price"], profit=-10.0,
                    commission=0.0, swap=0.0, time=int(self.now_msc // 1000), magic=ENGINE_MAGIC, symbol="SOLUSD.p",
                ))
                return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=990001, deal=990001, price=req["price"], comment="CLOSE")
            self.positions.append(SimpleNamespace(
                ticket=960001, symbol=req["symbol"], type=req["type"], volume=req["volume"],
                price_open=req["price"], sl=req["sl"], tp=req["tp"], profit=0.0,
                time=int(self.now_msc // 1000), time_msc=self.now_msc,
                magic=req["magic"], comment=req["comment"],
            ))
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=960001, deal=960001, price=req["price"], comment="OK")

    mt5_f = FakeIntrabarMT5()
    store = LiveTradeStore(tmp_path / "intrabar.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i - 5)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, adopt_manual_sls=True, max_spread_bps_by_sym={"SOL": 35.0})
        # 2.5R SQZ-like setup with 18% PIT-18 spread -> shield=0.45 must NOT trigger false <2.0R rejection
        sigs = [{
            "sym": "SOL", "side": "short", "setupTag": "SQZ", "tradeStatus": "RUNNING",
            "confirmBarAt": cb, "confirmedAt": now_i, "confirmClose": 57.00,
            "sl": 58.00, "tp2r": 54.50, "tpRMult": 2.5, "atr": 0.57,
            "zScore": 2.2, "liquidationUsd": 1_000_000.0,
        }]
        out = ex.step(signals=sigs, closed_bars_by_sym={}, now_ts=now_i)
        act = out["recent_actions"][0]
        assert act["status"] == "PLACED"
        assert act["logical_sl"] == 58.00 and act["sl"] == 58.45  # full 2.5x-spread shield (0.45)
        assert out["open_positions"][0]["sl_mode"] == "BID_LOGICAL"
        assert mt5_f.positions[0].sl == 58.45 and mt5_f.positions[0].tp == 54.50
        assert out["open_positions"][0]["sym"] == "SOL"

        # Poll 1: live Bid still 57.10, no intrabar touch since armed_msc (pre-entry 58.20 tick ignored!)
        mt5_f.now_msc = now_msc + 400
        mt5_f.bid, mt5_f.ask = 57.10, 57.28
        mt5_f.ticks.append({"time": now_i, "time_msc": now_msc + 400, "bid": 57.10, "ask": 57.28})
        assert ex.monitor_logical_stops(now_i + 1) == []
        assert len(mt5_f.positions) == 1

        # Poll 2: Bid briefly touches 58.02 at +650ms then drops back to 57.70 by +900ms poll!
        mt5_f.now_msc = now_msc + 900
        mt5_f.bid, mt5_f.ask = 57.70, 57.88
        mt5_f.ticks.append({"time": now_i, "time_msc": now_msc + 650, "bid": 58.02, "ask": 58.20})
        mt5_f.ticks.append({"time": now_i + 1, "time_msc": now_msc + 900, "bid": 57.70, "ask": 57.88})
        hits = ex.monitor_logical_stops(now_i + 1)
        assert len(hits) == 1
        assert hits[0]["trigger_source"] == "INTRABAR_TICK"
        assert hits[0]["bid"] == 58.02 and hits[0]["logical_sl"] == 58.00
        assert len(mt5_f.positions) == 0
        mon = ex.get_sl_monitor_status()
        assert mon["hits_closed"] == 1 and mon["last_hit"]["sym"] == "SOL"
    finally:
        store.close()


def test_run_logical_sl_watcher_refreshes_snapshot_and_cache(tmp_path: Path, monkeypatch) -> None:
    """Dedicated watcher closes logical SL hit and immediately updates latest_snapshot + server cache."""
    import threading
    from types import SimpleNamespace
    from liquidation_terminal import start_live_terminal as launcher
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore

    store = LiveTradeStore(tmp_path / "watcher.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=1_797_240_000)
        store.set_kv("latest_snapshot", {"open_positions": [{"ticket": 1}], "book_risk_usd": 15.0})
        inv_calls: list[bool] = []
        monkeypatch.setattr(launcher.srv_mod, "invalidate_live_engine_cache", lambda: inv_calls.append(True))

        stop_ev = threading.Event()
        calls = {"n": 0}

        class FakeEx:
            def monitor_logical_stops(self):
                calls["n"] += 1
                if calls["n"] == 1:
                    return [{"ticket": 1, "sym": "BTC"}]
                stop_ev.set()
                return []
            def probe_and_snapshot_book(self, now_i):
                return ({"account_match": True, "trade_allowed": True}, 2505.0, 0.0, 2500.0, 999.0, [], [], [])
            def get_sl_monitor_status(self):
                return {"active": True, "interval_ms": 500, "hits_closed": 1}

        tracker = SimpleNamespace(live_executor=FakeEx(), store=store)
        launcher.run_logical_sl_watcher(tracker, stop_ev, interval_sec=0.25)
        snap = store.get_kv("latest_snapshot")
        assert len(inv_calls) == 1
        assert snap["open_positions"] == [] and snap["book_risk_usd"] == 0.0
        assert snap["sl_monitor"]["hits_closed"] == 1
    finally:
        store.close()


def test_fx_tradfi_weekend_gap_preserves_open_trades_and_resolves_catchup(tmp_path: Path, monkeypatch) -> None:
    """Weekend/session gaps <= 72h must not orphan open trades in scan_candles_z2_state or stall reconcile_open_z2_trades."""
    from types import SimpleNamespace
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import _SCALED_MT5_PROXY_SYMS, _resolve_mt5_symbol

    t0 = 1_760_000_000 - (1_760_000_000 % 1800)
    rows: list[dict] = []
    for i in range(105):
        # Insert a realistic 48h weekend gap right after confirm bar 97 (between bar 97 close and bar 98 open)
        ts_bar = t0 + i * 1800 + (48 * 3600 if i >= 98 else 0)
        rows.append({
            "time": ts_bar,
            "open": 100.5,
            "high": 101.5,
            "low": 99.5,
            "close": 100.0,
            "qvol": 10_000_000.0 + (i % 5) * 350_000.0,
            "atr": 4.0,
            "synthShortLiqUsd": 10_000.0 + (i % 5) * 1500.0,
            "synthLongLiqUsd": 10_000.0 + (i % 5) * 1500.0,
            "liqSource": "synth_wt",
            "fr": 0.0001,
            "isClosed": True,
        })
    rows[96].update({"high": 102.0, "low": 98.0, "close": 100.4, "qvol": 28_000_000.0, "synthShortLiqUsd": 15_000_000.0})
    rows[97].update({"high": 100.5, "low": 96.0, "close": 97.0, "qvol": 28_000_000.0})
    # Monday open bar 98 hits TP cleanly at 65.5 (100 - 3.5*9) -> even after 48h gap!
    tp_hit_px = 97.0 - 3.5 * (2.25 * 4.0) - 1.0
    rows[98].update({"open": 96.5, "high": 97.2, "low": tp_hit_px, "close": tp_hit_px + 0.5})

    trend_t0 = rows[97]["time"] - 255 * 14400
    trend = [{"time": trend_t0 + k * 14400, "close": 112.0 - 0.02 * k} for k in range(260)]
    cutoff = rows[-1]["time"] + 1800
    res_scan = z2_mod.scan_candles_z2_state(
        "AUDUSD", rows, trend, cutoff, tail_is_forming=False, narrative_bias="SHORT", allow_sqz=False
    )
    assert len(res_scan["signals"]) == 1
    assert res_scan["signals"][0]["tradeStatus"] == "TP"
    assert res_scan["signals"][0]["realizedR"] == 3.0

    # Verify DB reconcile_open_z2_trades resolves a FRIDAY->MONDAY weekend gap cleanly instead of setting gap_unresolved=True
    store = LiveTradeStore(tmp_path / "fx_gap.db")
    try:
        sig = res_scan["signals"][0]
        # Seed pre-weekend open trade prior to bar 98
        pre_weekend_sig = {
            **sig,
            "tradeStatus": "RUNNING",
            "exitAt": None,
            "exitPrice": None,
            "realizedR": None,
        }
        store.sync_z2_trades([pre_weekend_sig], risk_usd=15.0, now_ts=rows[97]["time"] + 1800)
        kl_hybrid = [{"ts": r["time"], "o": r["open"], "h": r["high"], "l": r["low"], "c": r["close"]} for r in rows]
        monkeypatch.setattr(z2_mod, "load_hybrid_klines_and_oi", lambda *a, **kw: (kl_hybrid, {}, {"stale": False, "klineFallback": False}))
        rec = z2_mod.reconcile_open_z2_trades(store, now_ts=cutoff)
        assert rec["closed"] == 1
        assert rec["gap_unresolved"] == 0
        row_db = store.get_z2_state_snapshot()["z2_trades"][0]
        assert row_db["status"] == "DRY_CLOSED" and row_db["exit_reason"] == "FULL_TP_HIT"
    finally:
        store.close()

    # Verify scaled Gold XAU -> GAUUSD.pi proxy + expanded MT5 special symbols
    assert "XAU" in _SCALED_MT5_PROXY_SYMS
    class _StubMT5:
        def __init__(self, syms): self._s = syms
        def symbol_info(self, s): return SimpleNamespace(name=s) if s in self._s else None
        def symbol_select(self, s, on): return True
        def symbol_info_tick(self, s): return SimpleNamespace(bid=self._s[s], ask=self._s[s] + 0.01) if s in self._s else None

    assert _resolve_mt5_symbol(_StubMT5({"GAUUSD.pi": 119.0, "XAUUSD.pi": 3705.0}), "XAU") == "GAUUSD.pi"
    assert _resolve_mt5_symbol(_StubMT5({"XAUUSD.pi": 3705.0}), "XAU") == "XAUUSD.pi"
    assert _resolve_mt5_symbol(_StubMT5({"DSHUSD.p": 28.2}), "DASH") == "DSHUSD.p"
    assert _resolve_mt5_symbol(_StubMT5({"UKBRENT.p": 86.8}), "BZ") == "UKBRENT.p"


def test_z2_live_executor_adopts_manual_positions_to_pure_bid_sl(tmp_path: Path) -> None:
    """Manual magic=0 positions are adopted onto terminal Bid-SL with a cushioned catastrophic
    broker SL (TP kept), preserve risk, ignore Ask blowouts, and close on real Bid touch."""
    from types import SimpleNamespace
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    now_i = 1_797_250_000
    now_msc = now_i * 1000

    class FakeManualAdoptMT5:
        TRADE_ACTION_DEAL = 1
        TRADE_ACTION_SLTP = 6
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def __init__(self) -> None:
            self.now_msc = now_msc
            self.sent: list[dict[str, object]] = []
            self.positions = [
                SimpleNamespace(
                    ticket=21073644, symbol="BTCUSD.pi", type=1, volume=0.01,
                    price_open=47820.0, sl=48370.0, tp=45600.0, profit=2.0,
                    time=now_i - 3600, time_msc=now_msc - 3_600_000, magic=0, comment="manual",
                ),
                SimpleNamespace(
                    ticket=21087045, symbol="SOLUSD.p", type=1, volume=0.3,
                    price_open=57.62, sl=58.45, tp=54.50, profit=-1.5,
                    time=now_i - 1800, time_msc=now_msc - 1_800_000, magic=0, comment="manual",
                ),
            ]
            self.px = {
                "BTCUSD.pi": (47700.0, 47715.0),
                "SOLUSD.p": (57.45, 57.70),  # 43 bps spread!
            }

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=2500.0, equity=2500.5,
                margin_free=700.0, margin_level=200.0, server="BlueberryMarketsSVG-Live", company="Blueberry",
            )
        def symbol_select(self, sym, enable=True): return sym in self.px
        def symbol_info(self, sym):
            cs = 100.0 if "SOL" in sym else 1.0
            return SimpleNamespace(
                name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01,
                digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=cs,
            )
        def symbol_info_tick(self, sym):
            b, a = self.px[sym]
            return SimpleNamespace(bid=b, ask=a, time=int(self.now_msc // 1000), time_msc=self.now_msc)
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == self.ORDER_TYPE_BUY else (op - cl)
            cs = 100.0 if "SOL" in sym else 1.0
            return round(diff * vol * cs, 4)
        def order_calc_margin(self, otype, sym, vol, op): return 50.0
        def positions_get(self, **kw): return list(self.positions)
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return []
        def order_send(self, req):
            self.sent.append(dict(req))
            if req["action"] == self.TRADE_ACTION_SLTP:
                for p in self.positions:
                    if p.ticket == req["position"]:
                        p.sl = req["sl"]
                        p.tp = req["tp"]
                return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=req["position"], comment="SLTP")
            if "position" in req:
                tk = int(req["position"])
                self.positions = [p for p in self.positions if p.ticket != tk]
                return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=990101, deal=990101, price=req["price"], comment="CLOSE")
            return SimpleNamespace(retcode=-1, comment="UNEXPECTED")

    mt5_f = FakeManualAdoptMT5()
    store = LiveTradeStore(tmp_path / "manual_adopt.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i - 5)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, adopt_manual_sls=True)
        out = ex.step(signals=[], closed_bars_by_sym={"SOL": {"bar_close_ts": now_i, "low": 51.0, "high": 57.5, "atr": 0.4}}, now_ts=now_i)

        # Both manual positions adopted: cushioned catastrophic MT5 SL (never naked 0.0),
        # TP untouched, logical_sl exact, risk_usd preserved
        assert len(mt5_f.positions) == 2
        assert all(p.sl > 0.0 and p.tp > 0.0 for p in mt5_f.positions)
        assert {p.sl for p in mt5_f.positions} == {48425.00, 58.99}  # logical + min(0.65R, 2.5x spread) cushions
        assert out["sl_monitor"]["tracked_positions"] == 2
        assert out["trail_edits"] == []  # manual trailing=False untouched by closed-bar trail
        assert round(out["book_risk_usd"], 2) == 30.4  # $5.50 BTC + $24.90 SOL (1R to logical)
        assert all(p["sl_mode"] == "BID_LOGICAL" and p["sl"] > 0.0 for p in out["open_positions"])

        # Wide Ask blowout on SOL (Bid=58.25 < 58.45, Ask=58.65 > 58.45) must hold!
        mt5_f.now_msc = now_msc + 500
        mt5_f.px["SOLUSD.p"] = (58.25, 58.65)
        assert ex.monitor_logical_stops(now_i + 1) == []
        assert len(mt5_f.positions) == 2

        # Actual chart Bid touches SOL logical_sl (58.46 >= 58.45) -> immediate market close!
        mt5_f.now_msc = now_msc + 1000
        mt5_f.px["SOLUSD.p"] = (58.46, 58.72)
        hits = ex.monitor_logical_stops(now_i + 1)
        assert len(hits) == 1 and hits[0]["ticket"] == 21087045 and hits[0]["logical_sl"] == 58.45
        assert [p.ticket for p in mt5_f.positions] == [21073644]
    finally:
        store.close()


def test_z2_live_executor_uncapped_dry_parity(tmp_path: Path) -> None:
    """When max_open_positions=0 and max_book_risk_usd=0.0, 5th/6th signals punch uncapped like DRY mode."""
    from types import SimpleNamespace
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    now_i = 1_797_267_660
    cb_fresh = (now_i - (now_i % 1800)) - 1800

    class FakeUncappedMT5:
        TRADE_ACTION_DEAL = 1
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008
        TIMEFRAME_M30 = 30

        def __init__(self) -> None:
            self._next_tk = 90001
            self.positions = [
                SimpleNamespace(ticket=21073644, symbol="BTCUSD.pi", type=1, volume=0.01, price_open=47820.0, sl=48370.0, tp=45600.0, profit=12.0, magic=0, comment=""),
                SimpleNamespace(ticket=21073649, symbol="BTCUSD.pi", type=1, volume=0.03, price_open=47806.66, sl=48370.0, tp=45600.0, profit=36.0, magic=0, comment=""),
                SimpleNamespace(ticket=21087045, symbol="SOLUSD.p", type=1, volume=0.30, price_open=57.62, sl=58.45, tp=54.50, profit=22.0, magic=0, comment=""),
                SimpleNamespace(ticket=21107071, symbol="ETHUSD.pi", type=1, volume=0.30, price_open=1462.91, sl=1520.0, tp=1400.0, profit=6.0, magic=0, comment=""),
            ]
            self.quotes = {
                "BTCUSD.pi": (46555.0, 46570.0, 1.0, 0.01),
                "SOLUSD.p": (56.64, 56.88, 100.0, 0.1),
                "ETHUSD.pi": (1439.2, 1442.5, 1.0, 0.01),
                "SP500.p": (7020.0, 7020.77, 10.0, 0.01),
                "JP225.p": (58250.0, 58256.0, 0.06, 0.01),
            }

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=2500.0, equity=2576.0,
                margin_free=900.0, margin_level=220.0, server="BlueberryMarketsSVG-Live", company="Blueberry",
            )
        def symbol_select(self, sym, enable=True): return sym in self.quotes
        def symbol_info(self, sym):
            if sym not in self.quotes:
                return None
            _, _, cs, vmin = self.quotes[sym]
            return SimpleNamespace(
                name=sym, visible=True, trade_mode=4, volume_min=vmin, volume_max=100.0, volume_step=vmin,
                digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=cs,
            )
        def symbol_info_tick(self, sym):
            b, a, _, _ = self.quotes[sym]
            return SimpleNamespace(bid=b, ask=a, time=now_i, time_msc=now_i * 1000)
        def copy_rates_from_pos(self, sym, tf, start, count):
            if sym == "SP500.p":
                return [
                    {"time": cb_fresh - 1800, "open": 7040.0, "high": 7045.0, "low": 7035.0, "close": 7042.3},
                    {"time": cb_fresh, "open": 7042.3, "high": 7046.0, "low": 7030.0, "close": 7042.3},
                    {"time": now_i - (now_i % 1800), "open": 7030.0, "high": 7032.0, "low": 7018.0, "close": 7020.0},
                ]
            return None
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == self.ORDER_TYPE_BUY else (op - cl)
            _, _, cs, _ = self.quotes[sym]
            return round(diff * vol * cs, 4)
        def order_calc_margin(self, otype, sym, vol, op): return round(50.0 * vol, 2)
        def positions_get(self, **kw): return list(self.positions)
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return []
        def order_send(self, req):
            if req["action"] == 6:
                return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=req["position"], comment="SLTP")
            tk = self._next_tk
            self._next_tk += 1
            self.positions.append(SimpleNamespace(
                ticket=tk, symbol=req["symbol"], type=req["type"], volume=req["volume"],
                price_open=req["price"], sl=req["sl"], tp=req["tp"], profit=0.0,
                magic=req["magic"], comment=req["comment"],
            ))
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=tk, deal=tk, price=req["price"], comment="OK")

    mt5_f = FakeUncappedMT5()
    store = LiveTradeStore(tmp_path / "uncapped_dry_parity.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i - 5)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, max_book_risk_usd=0.0, max_open_positions=0)
        assert ex.max_open_positions == 0
        assert ex.max_book_risk_usd == 0.0
        sigs = [
            {"sym": "SPY", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": cb_fresh + 1800,
             "confirmClose": 704.23, "sl": 708.91, "tp2r": 687.84, "tpRMult": 3.5, "atr": 2.08, "zScore": 3.78, "liquidationUsd": 331_549.0},
            {"sym": "JP225", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": cb_fresh + 1800,
             "confirmClose": 58461.0, "sl": 58889.46, "tp2r": 56961.38, "tpRMult": 3.5, "atr": 190.43, "zScore": 3.08, "liquidationUsd": 210_000.0},
        ]
        out = ex.step(signals=sigs, closed_bars_by_sym={}, now_ts=now_i)
        assert out["max_open_positions"] == 0
        assert out["max_book_risk_usd"] == 0.0
        placed = [a for a in out["recent_actions"] if a["status"] == "PLACED"]
        assert {a["sym"] for a in placed} == {"SPY", "JP225"}
        assert len(mt5_f.positions) == 6
    finally:
        store.close()


def test_mt5_server_offset_probes_blueberry_crypto_and_ignores_stale_cfd_ticks(monkeypatch) -> None:
    """_detect_mt5_server_offset_sec must probe BTCUSD.pi and never drift +1800/+3600s on paused CFD ticks."""
    import time as _time
    from types import SimpleNamespace
    from liquidation_terminal.server import inhouse_fx_engine as fx

    now_i = 1_797_320_000
    monkeypatch.setattr(_time, "time", lambda: float(now_i))
    fx._MT5_SERVER_OFFSET_CACHE.update({"ts": 0.0, "offset": 0, "verified_live": False})

    class FakeMT5:
        def __init__(self, *, crypto_live: bool = True) -> None:
            self.crypto_live = crypto_live

        def symbol_info(self, sym: str):
            if sym in ("BTCUSD", "BTCUSD.a", "BTCUSDT"):
                return None
            if sym in ("BTCUSD.pi", "ETHUSD.pi", "SOLUSD.p") and self.crypto_live:
                return SimpleNamespace(name=sym, select=True)
            return None

        def symbol_select(self, sym: str, enable: bool = True) -> bool:
            return True

        def symbol_info_tick(self, sym: str):
            if sym in ("BTCUSD.pi", "ETHUSD.pi", "SOLUSD.p") and self.crypto_live:
                return SimpleNamespace(time=now_i + 7200)
            return None

    fake = FakeMT5(crypto_live=True)
    # Paused CHINA50.p tick is 35 min stale (+7200 - 2100 = +5100); must still detect exact +7200s.
    off1 = fx._detect_mt5_server_offset_sec(fake, ref_tick_time=now_i + 5100)
    assert off1 == 7200
    assert fx._MT5_SERVER_OFFSET_CACHE["verified_live"] is True

    # Expire cache TTL and drop live crypto feed temporarily: must keep verified +7200 instead of 3600/5400.
    now_i += 360
    fake.crypto_live = False
    off2 = fx._detect_mt5_server_offset_sec(fake, ref_tick_time=now_i + 3600)
    assert off2 == 7200


def test_archive_and_sync_dedup_mt5_timezone_offset_clones(tmp_path: Path) -> None:
    """archive_legacy_non_z2_dry_trades + sync_z2_trades must eliminate and block +1800/+3600s offset clones."""
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore

    cb0 = 1_796_976_000  # 2026-12-11 08:00Z true UTC for CHINA50
    store = LiveTradeStore(tmp_path / "mt5_clone_dedup.db")
    try:
        for idx, off_s in enumerate((0, 1800, 3600)):
            cb = cb0 + off_s
            store._conn.execute(
                """
                INSERT INTO trades(
                    trade_key, mode, sym, mt5_symbol, tf, setup_type, side, lots,
                    entry_price, sl_price, tp_price, orig_sl_price, risk_usd, expected_r,
                    status, opened_ts, filled_ts, trail_rule, spike_at, confirm_bar_at,
                    z_score, liq_usd
                )
                VALUES(?, 'DRY', 'CHINA50', 'CHINA50', '30M', '30M_DUAL_Z2_SQZ', 'short', 0.01,
                       12636.56, 12740.130715, 12274.0625, 12740.130715, 15.0, 3.5,
                       'DRY_OPEN', ?, ?, 'Z2', ?, ?, 2.99, 3504251.3)
                """,
                (
                    f"DRY:CHINA50:30M:30M_DUAL_Z2_SQZ:Z2:short:{cb}",
                    cb + 1800,
                    cb + 1800,
                    1_796_967_000 + off_s,
                    cb,
                ),
            )
        store._conn.commit()
        store.set_kv("z2_sh_migrated_v1", True)
        store.set_kv("active_z2_setup", "30M_DUAL_Z2_SQZ")
        store.set_kv("dual_z2_sqz_dedup_v3", True)
        store.set_kv("pm288_z2_epoch_v1", True)
        store.set_kv("pm288_z2_keyfree_v1", True)

        moved = store.archive_legacy_non_z2_dry_trades(keep_setup="30M_DUAL_Z2_SQZ", now_ts=cb0 + 10_000)
        assert moved == 2
        active = store._conn.execute(
            "SELECT confirm_bar_at, status FROM trades WHERE sym='CHINA50' AND status != 'DRY_ARCHIVED'"
        ).fetchall()
        assert len(active) == 1
        assert int(active[0]["confirm_bar_at"]) == cb0

        # A stale client re-syncing cb0+1800 or cb0+3600 must be silently ignored.
        re_sync = store.sync_z2_trades(
            [
                {
                    "sym": "CHINA50",
                    "side": "short",
                    "setupTag": "Z2",
                    "tradeStatus": "RUNNING",
                    "spikeAt": 1_796_967_000 + 1800,
                    "confirmBarAt": cb0 + 1800,
                    "confirmedAt": cb0 + 3600,
                    "confirmClose": 12636.56,
                    "sl": 12740.130715,
                    "tp2r": 12274.0625,
                    "zScore": 2.99,
                    "liquidationUsd": 3504251.3,
                },
            ],
            risk_usd=15.0,
            now_ts=cb0 + 12_000,
        )
        assert re_sync["inserted"] == 0

        # A legitimately distinct signal on another bar must still insert cleanly.
        legit = store.sync_z2_trades(
            [
                {
                    "sym": "CHINA50",
                    "side": "short",
                    "setupTag": "Z2",
                    "tradeStatus": "RUNNING",
                    "spikeAt": cb0 + 3600,
                    "confirmBarAt": cb0 + 7200,
                    "confirmedAt": cb0 + 9000,
                    "confirmClose": 12612.0,
                    "sl": 12710.0,
                    "tp2r": 12269.0,
                    "zScore": 3.15,
                    "liquidationUsd": 4100000.0,
                },
            ],
            risk_usd=15.0,
            now_ts=cb0 + 12_000,
        )
        assert legit["inserted"] == 1
    finally:
        store.close()


def test_archive_disallowed_frees_trade_key_and_migration_restores_re_enabled_asset(tmp_path) -> None:
    from liquidation_terminal.engine import liq_z2_tracker as z2_mod
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore

    store = LiveTradeStore(tmp_path / "archdis.db")
    try:
        cb0 = 1_796_913_000
        sig_xau = {
            "sym": "XAU",
            "side": "short",
            "setupTag": "Z2",
            "tradeStatus": "RUNNING",
            "spikeAt": cb0 - 1800,
            "confirmBarAt": cb0,
            "confirmedAt": cb0 + 1800,
            "confirmClose": 3770.37,
            "sl": 3817.61,
            "tp2r": 3605.03,
            "zScore": 2.61,
            "liquidationUsd": 9.2e6,
        }
        ins1 = store.sync_z2_trades([sig_xau], setup_type=z2_mod.Z2_SETUP_TYPE, risk_usd=15.0, now_ts=cb0 + 2000)
        assert ins1["inserted"] == 1

        moved = store.archive_disallowed_z2_trades(frozenset({("BTC", "short")}), keep_setup=z2_mod.Z2_SETUP_TYPE, now_ts=cb0 + 2100)
        assert moved == 1
        with store._lock:
            row_arch = store._conn.execute("SELECT status, trade_key FROM trades").fetchone()
        assert row_arch["status"] == "DRY_ARCHIVED"
        assert ":ARCHDIS:" in row_arch["trade_key"]

        # Once XAU is re-enabled, sync_z2_trades must cleanly insert under the freed canonical key.
        ins2 = store.sync_z2_trades([sig_xau], setup_type=z2_mod.Z2_SETUP_TYPE, risk_usd=15.0, now_ts=cb0 + 2200)
        assert ins2["inserted"] == 1

        # Simulate a legacy DB containing a pre-fix poisoned DRY_ARCHIVED key lacking :ARCH suffix.
        with store._lock:
            canon_k = f"DRY:XAU:30M:{z2_mod.Z2_SETUP_TYPE}:Z2:short:{cb0 + 7200}"
            store._conn.execute(
                """
                INSERT INTO trades(
                    trade_key, mode, sym, mt5_symbol, tf, setup_type, side, lots,
                    entry_price, sl_price, tp_price, orig_sl_price, risk_usd, expected_r,
                    status, opened_ts, filled_ts, confirm_bar_at, spike_at
                ) VALUES(?, 'DRY', 'XAU', 'XAU', '30M', ?, 'short', 0.01, 3750.0, 3800.0, 3575.0, 3800.0, 15.0, 3.5, 'DRY_ARCHIVED', ?, ?, ?, ?)
                """,
                (canon_k, z2_mod.Z2_SETUP_TYPE, cb0 + 9000, cb0 + 9000, cb0 + 7200, cb0 + 5400),
            )
            store._conn.commit()
        store.set_kv("disallowed_arch_keyfree_v1", False)
        store.archive_legacy_non_z2_dry_trades(keep_setup=z2_mod.Z2_SETUP_TYPE, now_ts=cb0 + 9500)
        assert store.get_kv("disallowed_arch_keyfree_v1") is True
        ins3 = store.sync_z2_trades(
            [{**sig_xau, "spikeAt": cb0 + 5400, "confirmBarAt": cb0 + 7200, "confirmedAt": cb0 + 9000, "confirmClose": 3750.0}],
            setup_type=z2_mod.Z2_SETUP_TYPE,
            risk_usd=15.0,
            now_ts=cb0 + 9600,
        )
        assert ins3["inserted"] == 1
    finally:
        store.close()


def test_mt5_non_binance_4h_klines_resamples_from_h1_without_premature_close_shift(monkeypatch) -> None:
    import sys
    import types
    import liquidation_terminal.server.inhouse_liq_engine as le
    import liquidation_terminal.server.inhouse_fx_engine as fx

    off_s = 7200  # EET UTC+2 broker server clock
    # UTC 00:00..07:00 => 8 hourly bars (spanning full 00:00-04:00Z + partial 04:00-07:00Z)
    t_utc_00 = 1_797_292_800  # 2026-12-15 00:00Z (multiple of 14400)
    assert t_utc_00 % 14400 == 0
    h1_rates = [
        {"time": t_utc_00 + k * 3600 + off_s, "open": 12570.0 + k, "high": 12580.0 + k, "low": 12565.0 + k, "close": 12572.0 + k, "tick_volume": 100, "real_volume": 0}
        for k in range(8)
    ]

    class _StubMT5:
        TIMEFRAME_H1 = 16385
        TIMEFRAME_H4 = 16388
        TIMEFRAME_M30 = 30
        def initialize(self):
            return True
        def symbol_info(self, sym):
            return types.SimpleNamespace(name=sym, visible=True, trade_mode=4)
        def symbol_select(self, sym, _flag):
            return True
        def symbol_info_tick(self, sym):
            return types.SimpleNamespace(time=t_utc_00 + 7 * 3600 + 300 + off_s, bid=12579.0, ask=12580.0)
        def copy_rates_from_pos(self, _sym, tf_c, _start, _cnt):
            assert tf_c == self.TIMEFRAME_H1
            return h1_rates

    stub_mt5 = _StubMT5()
    monkeypatch.setitem(sys.modules, "MetaTrader5", stub_mt5)
    monkeypatch.setattr(fx, "_MT5_SERVER_OFFSET_CACHE", {"ts": 9e18, "offset": off_s, "verified_live": True})
    monkeypatch.setattr(le, "_resolve_mt5_cfd_symbol", lambda _m, _b: "CHINA50.p")

    bars = le._fetch_mt5_non_binance_klines("CHINA50", "4h", 10)
    assert len(bars) == 2
    assert [b["ts"] for b in bars] == [t_utc_00, t_utc_00 + 14400]
    assert bars[0]["o"] == 12570.0
    assert bars[0]["c"] == 12575.0  # genuine 03:00Z H1 close, NEVER 05:00Z premature close
    assert bars[1]["o"] == 12574.0
    assert bars[1]["c"] == 12579.0


def test_load_fx_klines_and_context_sets_honest_kline_venue(monkeypatch) -> None:
    import liquidation_terminal.server.inhouse_fx_engine as fx

    t0 = 1_797_300_000 - (1_797_300_000 % 1800)
    sample = [{"ts": t0 - 1800, "o": 0.645, "h": 0.646, "l": 0.644, "c": 0.6452, "vol_base": 100.0, "qvol": 10000.0, "taker_buy_qvol": 5000.0}]
    monkeypatch.setattr(fx, "fetch_mt5_fx_bars", lambda _p, _t, _n: (sample, {"bid": 0.6452, "ask": 0.6453, "mid": 0.64525}))
    monkeypatch.setattr(fx, "fetch_yahoo_series", lambda *a, **k: [])
    monkeypatch.setattr(fx, "fetch_hl_fx_context", lambda *a, **k: None)
    monkeypatch.setattr(fx, "fetch_fx_live_stats", lambda _p: {"lastPrice": 0.64525, "markPrice": 0.64525})

    _kl, _oi, meta = fx.load_fx_klines_and_context("AUDUSD", "30m", "3d")
    assert meta["klineVenue"] == "mt5_fx"
    assert meta["klineFallback"] is False


def test_adopt_server_sl_respects_tick_size_tolerance_and_negative_offset(tmp_path) -> None:
    import types
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor, _detect_broker_clock_offset_sec

    t_utc = 1_797_300_000
    class _NegTzMt5:
        def symbol_info_tick(self, _sym):
            return types.SimpleNamespace(time=t_utc - 14400)  # UTC-4 New York
    assert _detect_broker_clock_offset_sec(_NegTzMt5(), t_utc) == -14400

    store = LiveTradeStore(tmp_path / "ticktol.db")
    try:
        ex = Z2LiveExecutor(store, adopt_manual_sls=True)
        send_calls: list[dict] = []
        class _SnapMt5:
            TRADE_ACTION_SLTP = 6
            TRADE_RETCODE_DONE = 10009
            TRADE_RETCODE_PLACED = 10008
            def symbol_info(self, sym):
                return types.SimpleNamespace(name=sym, digits=2, point=0.01, trade_tick_size=0.5, trade_mode=4)
            def symbol_info_tick(self, _sym):
                return types.SimpleNamespace(bid=58300.0, ask=58307.0, time=t_utc + 7200, time_msc=(t_utc + 7200) * 1000)
            def order_send(self, req):
                send_calls.append(req)
                return types.SimpleNamespace(retcode=10009)

        store.set_kv("pos_trail", {
            "21110385": {"logical_sl": 58907.88, "server_sl": 58949.32, "trailing": False}
        })
        # Broker reports tick-snapped 58949.50 (delta 0.18 > point=0.01, but <= tick_size=0.5): must NOT re-cushion!
        changed = ex._adopt_server_sls_to_logical(
            _SnapMt5(),
            [{"ticket": 21110385, "symbol": "JP225.p", "sym": "JP225", "side": "short", "entry": 58493.5, "sl": 58949.50, "tp": 57093.45, "magic": 0}],
            t_utc,
        )
        assert changed is False
        assert len(send_calls) == 0

        # Also verify atomic update_kv_dict preserves concurrent sibling fields
        store.set_kv("latest_snapshot", {"watches": [{"sym": "BTC"}], "equity_usd": 2500.0})
        store.update_kv_dict("latest_snapshot", {"equity_usd": 2632.82, "mode": "LIVE"})
        snap_after = store.get_kv("latest_snapshot")
        assert snap_after["watches"] == [{"sym": "BTC"}]
        assert snap_after["equity_usd"] == 2632.82
        assert snap_after["mode"] == "LIVE"
    finally:
        store.close()


def test_audit_z2_001_002_003_004_p0_regressions(tmp_path: Path) -> None:
    """P0-1..P0-4: cross-poll Top-3 DB cap, all-closed tail causality, proxy drift fail-closed, and Bid-SL protection when OFF."""
    import threading
    from types import SimpleNamespace
    from liquidation_terminal.engine.liq_z2_tracker import scan_candles_z2_state
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor
    from liquidation_terminal.start_live_terminal import run_logical_sl_watcher

    now_i = 1_797_300_000
    cb = (now_i - (now_i % 1800)) - 1800

    # --- P0-1 (Z2-001): 6 same-bar signals across 2 polls + executor restart -> only 3 DEALs ---
    class FakeClusterMT5:
        TRADE_ACTION_DEAL = 1
        TRADE_ACTION_SLTP = 6
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008
        TIMEFRAME_M30 = 30

        def __init__(self) -> None:
            self.deals_sent = []
            self.positions = []
            self._next = 50001
            self.trade_allowed = True

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=self.trade_allowed)
        def account_info(self):
            return SimpleNamespace(login=12198074, currency="USD", balance=5000.0, equity=5000.0, margin_free=4500.0, margin_level=500.0, server="BlueberryMarketsSVG-Live", company="Blueberry")
        def symbol_select(self, sym, enable=True): return True
        def symbol_info(self, sym):
            return SimpleNamespace(name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01, digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=1.0)
        def symbol_info_tick(self, sym):
            return SimpleNamespace(bid=99.9, ask=100.1, time=now_i, time_msc=now_i * 1000)
        def order_calc_profit(self, otype, sym, vol, op, cl):
            return round(((cl - op) if otype == 0 else (op - cl)) * vol * 1.0, 4)
        def order_calc_margin(self, otype, sym, vol, op): return round(5.0 * vol, 2)
        def positions_get(self, **kw): return list(self.positions)
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return []
        def order_send(self, req):
            if req["action"] == self.TRADE_ACTION_SLTP:
                return SimpleNamespace(retcode=10009, comment="SLTP")
            self.deals_sent.append(dict(req))
            tk = self._next
            self._next += 1
            self.positions.append(SimpleNamespace(ticket=tk, identifier=tk, symbol=req["symbol"], type=req["type"], volume=req["volume"], price_open=req["price"], sl=req["sl"], tp=req["tp"], profit=0.0, magic=req["magic"], comment=req["comment"]))
            return SimpleNamespace(retcode=10009, order=tk, deal=tk, price=req["price"], comment="OK")

    db1 = tmp_path / "p0_cluster.db"
    mt5_c = FakeClusterMT5()
    st1 = LiveTradeStore(db1)
    try:
        st1.set_execution_enabled(True, actor="test", now_ts=now_i - 5)
        ex1 = Z2LiveExecutor(st1, mt5_mod=mt5_c, max_book_risk_usd=0.0, max_open_positions=0)
        syms = ["BTC", "ETH", "SOL", "ADA", "AVAX", "DOGE"]
        six_sigs = [
            {
                "sym": s, "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
                "confirmBarAt": cb, "confirmedAt": now_i,
                "confirmClose": 100.0, "sl": 110.0, "tp2r": 65.0, "tpRMult": 3.5,
                "atr": 4.44, "zScore": 4.0 - 0.1 * idx, "liquidationUsd": 1_000_000.0 - 10_000.0 * idx,
            }
            for idx, s in enumerate(syms)
        ]
        ex1.step(signals=six_sigs, closed_bars_by_sym={}, now_ts=now_i + 5)
        assert len(mt5_c.deals_sent) == 3
        ex1.step(signals=six_sigs, closed_bars_by_sym={}, now_ts=now_i + 15)
        assert len(mt5_c.deals_sent) == 3
    finally:
        st1.close()

    st1_restarted = LiveTradeStore(db1)
    try:
        ex1_restarted = Z2LiveExecutor(st1_restarted, mt5_mod=mt5_c, max_book_risk_usd=0.0, max_open_positions=0)
        out_r = ex1_restarted.step(signals=six_sigs, closed_bars_by_sym={}, now_ts=now_i + 25)
        assert len(mt5_c.deals_sent) == 3
        assert any(a["status"] == "CLUSTER_CAP_3_REACHED" for a in out_r["recent_actions"])
    finally:
        st1_restarted.close()

    # --- P0-2 (Z2-002): All-closed confirmation candle must remain RUNNING, never settle on self ---
    t0 = 1_700_000_000 - (1_700_000_000 % 1800)
    trend_up = [{"time": t0 - (400 - i) * 14400, "close": 50.0 + 0.12 * i} for i in range(420)]
    candles = [
        {
            "time": t0 + i * 1800,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "qvol": 10_000_000.0 + (i % 5) * 300_000.0,
            "bvol": 100_000.0,
            "atr": 4.0,
            "synthLongLiqUsd": 100_000.0,
            "synthShortLiqUsd": 100_000.0,
            "liqSource": "synth_wt",
            "isClosed": True,
        }
        for i in range(99)
    ]
    candles[96].update({"high": 99.2, "low": 97.2, "close": 97.8, "qvol": 22_000_000.0, "synthLongLiqUsd": 2_000_000.0})
    candles[97].update({"high": 99.0, "low": 98.0, "close": 98.5})
    # Confirmation candle itself reaches high=140 (> TP 131.5) and low=85 (< SL 91) while still confirming at close=100.0
    candles[98].update({"high": 140.0, "low": 85.0, "close": 100.0, "qvol": 22_000_000.0})
    res_p02 = scan_candles_z2_state("BTC", candles, trend_up, candles[98]["time"] + 1800, tail_is_forming=False)
    assert len(res_p02["signals"]) == 1
    assert res_p02["signals"][0]["tradeStatus"] == "RUNNING"
    assert res_p02["signals"][0]["exitAt"] is None

    # --- P0-3 (Z2-003): Proxy history missing/stale/DST-shifted -> PROXY_DRIFT_UNKNOWN ---
    class FakeProxyMt5(FakeClusterMT5):
        def __init__(self, mode: str) -> None:
            super().__init__()
            self.mode = mode
        def symbol_info(self, sym):
            cs = 10.0 if sym in ("SP500.p", "US2000.p") else (100.0 if sym == "GAUUSD.pi" else 1.0)
            return SimpleNamespace(name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01, digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=cs)
        def symbol_info_tick(self, sym):
            px_map = {"SP500.p": (7080.0, 7080.5), "NAS100.p": (26450.0, 26451.0), "US2000.p": (2510.0, 2510.5), "GAUUSD.pi": (415.0, 415.2)}
            b, a = px_map.get(sym, (100.0, 100.1))
            return SimpleNamespace(bid=b, ask=a, time=now_i, time_msc=now_i * 1000)
        def copy_rates_from_pos(self, sym, tf, start, count):
            if self.mode == "missing":
                return None
            if self.mode == "stale":
                return [{"time": cb - 86400, "close": 100.0}, {"time": cb - 84600, "close": 100.0}]
            # DST-shifted by +3600 so cb (0 offset) is skipped even though last > cb
            return [{"time": cb - 3600, "close": 100.0}, {"time": cb + 3600, "close": 100.0}]

    proxy_sigs = [
        {"sym": "SPY", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb, "confirmedAt": now_i, "confirmClose": 700.0, "sl": 705.0, "tp2r": 682.5, "tpRMult": 3.5, "atr": 2.22, "zScore": 3.2, "liquidationUsd": 300_000.0},
        {"sym": "QQQ", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb, "confirmedAt": now_i, "confirmClose": 620.0, "sl": 625.0, "tp2r": 602.5, "tpRMult": 3.5, "atr": 2.22, "zScore": 3.2, "liquidationUsd": 300_000.0},
        {"sym": "IWM", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb, "confirmedAt": now_i, "confirmClose": 250.0, "sl": 253.0, "tp2r": 239.5, "tpRMult": 3.5, "atr": 1.33, "zScore": 3.2, "liquidationUsd": 300_000.0},
        {"sym": "XAU", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb, "confirmedAt": now_i, "confirmClose": 4100.0, "sl": 4120.0, "tp2r": 4030.0, "tpRMult": 3.5, "atr": 8.88, "zScore": 3.2, "liquidationUsd": 300_000.0},
    ]
    for m_mode in ("missing", "stale", "dst_shift"):
        st_p = LiveTradeStore(tmp_path / f"p03_{m_mode}.db")
        try:
            st_p.set_execution_enabled(True, actor="test", now_ts=now_i - 5)
            mt5_p = FakeProxyMt5(m_mode)
            ex_p = Z2LiveExecutor(st_p, mt5_mod=mt5_p)
            out_p = ex_p.step(signals=proxy_sigs, closed_bars_by_sym={}, now_ts=now_i + 5)
            assert len(mt5_p.deals_sent) == 0
            assert all(a["status"] == "PROXY_DRIFT_UNKNOWN" for a in out_p["recent_actions"])
        finally:
            st_p.close()

    # --- P0-4 (Z2-004): Execution OFF stops new entries (even at final send gate), still triggers Bid-SL close ---
    class FakeToggleMT5(FakeClusterMT5):
        def __init__(self) -> None:
            super().__init__()
            self.bid = 112.0  # Breaches short SL=110.0!
            self.positions = [
                SimpleNamespace(ticket=88001, identifier=88001, symbol="BTCUSD.pi", type=1, volume=0.5, price_open=100.0, sl=125.0, tp=65.0, profit=-60.0, magic=260322, comment="Z2")
            ]
        def symbol_info_tick(self, sym):
            return SimpleNamespace(bid=self.bid, ask=self.bid + 0.05, time=now_i, time_msc=now_i * 1000)
        def order_send(self, req):
            if req.get("position") and req.get("action") == self.TRADE_ACTION_DEAL:
                self.deals_sent.append(dict(req))
                self.positions = [p for p in self.positions if p.ticket != req["position"]]
                return SimpleNamespace(retcode=10009, order=99001, deal=99001, price=req.get("price", self.bid), comment="CLOSE")
            return super().order_send(req)

    st_off = LiveTradeStore(tmp_path / "p04_off.db")
    try:
        st_off.set_kv("pos_trail", {"88001": {"logical_sl": 110.0, "orig_sl": 110.0, "server_sl": 125.0, "trailing": False}})
        mt5_off = FakeToggleMT5()
        ex_off = Z2LiveExecutor(st_off, mt5_mod=mt5_off)
        st_off.set_execution_enabled(False, actor="test", now_ts=now_i)
        # Watcher runs continuous Bid-SL closes even with LIVE execution OFF and records zero new entries
        ev = threading.Event()
        fake_tracker = SimpleNamespace(live_executor=ex_off, store=st_off)
        watcher_t = threading.Thread(target=run_logical_sl_watcher, args=(fake_tracker, ev, 0.25, 1.0), daemon=True)
        watcher_t.start()
        for _ in range(20):
            if not mt5_off.positions:
                break
            import time as _w_t
            _w_t.sleep(0.05)
        ev.set()
        watcher_t.join(timeout=2.0)
        assert len(mt5_off.positions) == 0

        # Barrier test: toggle OFF mid-poll (right inside order_calc_profit before order_send) -> zero new DEALs!
        mt5_off.bid = 99.9
        mt5_off.deals_sent.clear()
        orig_calc = mt5_off.order_calc_profit
        def toggle_mid_poll(*args, **kwargs):
            st_off.set_execution_enabled(False, actor="mid_poll_toggle", now_ts=now_i + 2)
            return orig_calc(*args, **kwargs)
        mt5_off.order_calc_profit = toggle_mid_poll
        st_off.set_execution_enabled(True, actor="test", now_ts=now_i + 1)
        out_gate = ex_off.step(signals=six_sigs[:1], closed_bars_by_sym={}, now_ts=now_i + 10)
        assert len(mt5_off.deals_sent) == 0
        assert any(a["status"] == "EXECUTION_DISABLED" for a in out_gate["recent_actions"])
    finally:
        st_off.close()


def test_audit_z2_005_006_007_008_011_012_014_p1_p2_regressions(tmp_path: Path) -> None:
    """P1-1..P1-4, P1-7, P1-8, P2-2: FX/CFD UTC bucketing + DST + 96h/10d holidays + distinct position_id + SQZ clone parity + USDCNH + MT5 lock stress."""
    import concurrent.futures
    import threading
    import time as _t
    from types import SimpleNamespace
    from liquidation_terminal.engine.liq_z2_tracker import evaluate_bar_bracket_progression, scan_candles_z2_state
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor
    from liquidation_terminal.server import inhouse_fx_engine as fx_eng
    from liquidation_terminal.server import inhouse_liq_engine as liq_eng

    # --- P1-8 (Z2-012): USDCNH routing & FX metadata ---
    assert fx_eng.normalize_fx_symbol("USDCNH") == "USDCNH"
    assert fx_eng.normalize_fx_symbol("USDCNH.pi") == "USDCNH"
    assert fx_eng.is_fx_symbol("USDCNH") is True
    assert fx_eng.get_fx_spec("USDCNH")["decimals"] == 4
    assert "USDCNH" in liq_eng._NON_BINANCE_PERP_BASES

    # --- P1-1 & P1-2 (Z2-005 & Z2-006): FX H1->H4 UTC bucketing, Yahoo H4 resampling, EU DST historical stability & 4000-row edge drop ---
    # Pick timestamps strictly inside Winter (+7200 EET) vs Summer (+10800 EEST) for EU DST boundary in 2026
    # Last Sunday of Oct 2026 = Oct 25 01:00 UTC -> before Oct 25 is +10800 (EEST), after is +7200 (EET).
    import datetime as _dt
    winter_utc0 = int(_dt.datetime(2026, 11, 2, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
    summer_utc0 = int(_dt.datetime(2026, 10, 19, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
    # Verify EU DST helper switches cleanly
    assert fx_eng._eu_dst_offset_utc(summer_utc0) == 10800
    assert fx_eng._eu_dst_offset_utc(winter_utc0) == 7200

    # Verify MT5 FX fetch resamples 1h -> 4h into exact UTC 00:00/04:00 buckets & drops oldest partial boundary when hitting count_need cap
    assert fx_eng._broker_bar_offset_sec(summer_utc0, 7200, use_eu_dst=True) == 10800
    assert fx_eng._broker_bar_offset_sec(winter_utc0, 7200, use_eu_dst=True) == 7200

    # Verify Yahoo fallback uses 1h->4h resampler instead of returning raw 1h bars labeled 4h
    orig_yf = fx_eng.fetch_yahoo_series
    orig_mt5_fx = fx_eng.fetch_mt5_fx_bars
    try:
        yh_1h = [
            {
                "ts": winter_utc0 + i * 3600,
                "o": 1.1000 + 0.0001 * i,
                "h": 1.1010 + 0.0001 * i,
                "l": 1.0990 + 0.0001 * i,
                "c": 1.1005 + 0.0001 * i,
                "vol": 10.0,
            }
            for i in range(16)
        ]
        fx_eng.fetch_mt5_fx_bars = lambda *a, **kw: ([], None)
        fx_eng.fetch_yahoo_series = lambda s, *a, **kw: yh_1h if str(s).endswith("=X") else []
        bars_4h, _, fx_meta = fx_eng.load_fx_klines_and_context("EURUSD", "4h", "7d")
        assert len(bars_4h) == 4
        assert fx_meta["klineSource"] == "yahoo-fx-fallback"
        assert all(int(b["ts"]) % 14400 == 0 for b in bars_4h)
        assert bars_4h[0]["o"] == yh_1h[0]["o"] and bars_4h[0]["c"] == yh_1h[3]["c"]
    finally:
        fx_eng.fetch_yahoo_series = orig_yf
        fx_eng.fetch_mt5_fx_bars = orig_mt5_fx

    # --- P1-3 (Z2-007): 96-hour & 10-day holiday closures evaluate reopened gap-through SL & TP cleanly ---
    t_open = 1_700_000_000 - (1_700_000_000 % 1800)
    reopen_10d = [
        {
            "time": t_open + 10 * 86400,
            "open": 90.0,  # 10d closure + gap below SL 95.0 -> must book gap open -2.0R!
            "high": 96.0,
            "low": 89.0,
            "close": 91.0,
            "isClosed": True,
        }
    ]
    res_gap = evaluate_bar_bracket_progression(
        side="long", entry_px=100.0, sl_px=95.0, tp_px=117.5,
        candles=reopen_10d, start_after_bar_ts=t_open,
    )
    assert res_gap["resolved"] is True and res_gap["exit_reason"] == "SL_HIT" and res_gap["exit_price"] == 90.0
    assert res_gap["realized_r"] == -2.0
    # Genuinely missing continuous-venue bar with require_contiguous=True, max_gap_sec=0 must remain unresolved
    res_missing = evaluate_bar_bracket_progression(
        side="long", entry_px=100.0, sl_px=95.0, tp_px=117.5,
        candles=reopen_10d, start_after_bar_ts=t_open, require_contiguous=True, max_gap_sec=0,
    )
    assert res_missing["resolved"] is False

    # Zero-gap same scanner with 96h holiday closure keeps active trade alive and realizes gap TP on reopen!
    t_hol = 1_700_000_000 - (1_700_000_000 % 14400)
    trend_sh = [{"time": t_hol - (420 - i) * 14400, "close": 140.0 - 0.1 * i} for i in range(470)]
    c_hol = [
        {
            "time": t_hol + i * 1800,
            "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
            "qvol": 10_000_000.0 + (i % 5) * 200_000.0, "bvol": 100_000.0, "atr": 2.0,
            "synthLongLiqUsd": 100_000.0, "synthShortLiqUsd": 100_000.0, "liqSource": "synth_wt", "isClosed": True,
        }
        for i in range(99)
    ]
    c_hol[96].update({"high": 101.0, "low": 99.0, "close": 100.4, "qvol": 22_000_000.0, "synthShortLiqUsd": 2_000_000.0})
    c_hol[97].update({"close": 98.75, "qvol": 22_000_000.0})
    c_hol.append({
        "time": c_hol[98]["time"] + 96 * 3600 + 1800,
        "open": 80.0, "high": 82.0, "low": 79.0, "close": 80.5,
        "qvol": 12_000_000.0, "bvol": 100_000.0, "atr": 2.0,
        "synthLongLiqUsd": 100_000.0, "synthShortLiqUsd": 100_000.0, "liqSource": "synth_wt", "isClosed": True,
    })
    res_hol = scan_candles_z2_state("CHINA50", c_hol, trend_sh, c_hol[-1]["time"] + 1800, tail_is_forming=False)
    assert len(res_hol["signals"]) == 1 and res_hol["signals"][0]["tradeStatus"] == "TP"

    # --- P1-4 (Z2-008): Distinct order=9001, deal=9002, position_id=7001 + PLACED PENDING->OPEN->CLOSED ---
    now_i = 1_797_320_000
    cb_l = (now_i - (now_i % 1800)) - 1800
    class FakeSplitIdsMT5:
        TRADE_ACTION_DEAL = 1
        TRADE_ACTION_SLTP = 6
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008
        TIMEFRAME_M30 = 30
        def __init__(self) -> None:
            self.positions = []
            self.orders = []
            self.deals = []
            self.bid = 100.0
            self.ask = 100.1
            self.sent = []
        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)
        def account_info(self):
            return SimpleNamespace(login=12198074, currency="USD", balance=5000.0, equity=5000.0, margin_free=4500.0, margin_level=500.0, server="BlueberryMarketsSVG-Live", company="Blueberry")
        def symbol_select(self, sym, enable=True): return True
        def symbol_info(self, sym):
            return SimpleNamespace(name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01, digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=1.0)
        def symbol_info_tick(self, sym):
            return SimpleNamespace(bid=self.bid, ask=self.ask, time=now_i, time_msc=now_i * 1000)
        def order_calc_profit(self, otype, sym, vol, op, cl):
            return round(((cl - op) if otype == 0 else (op - cl)) * vol, 4)
        def order_calc_margin(self, otype, sym, vol, op): return round(5.0 * vol, 2)
        def positions_get(self, **kw): return list(self.positions)
        def orders_get(self, **kw): return list(self.orders)
        def history_deals_get(self, d0, d1, **kw): return list(self.deals)
        def order_send(self, req):
            self.sent.append(dict(req))
            if req["action"] == 6:
                for p in self.positions:
                    if p.ticket == req["position"]:
                        p.sl = req["sl"]
                return SimpleNamespace(retcode=10009, comment="SLTP")
            self.deals.append(SimpleNamespace(ticket=9002, position_id=7001, order=9001, entry=0, price=req["price"], profit=0.0, commission=0.0, swap=0.0, time=now_i, magic=req["magic"], symbol=req["symbol"]))
            self.positions.append(SimpleNamespace(ticket=7001, identifier=7001, symbol=req["symbol"], type=req["type"], volume=req["volume"], price_open=req["price"], sl=req["sl"], tp=req["tp"], profit=0.0, magic=req["magic"], comment=req["comment"]))
            return SimpleNamespace(retcode=10009, order=9001, deal=9002, price=req["price"], comment="OK")

    st_id = LiveTradeStore(tmp_path / "p14_split_ids.db")
    try:
        st_id.set_execution_enabled(True, actor="test", now_ts=now_i - 5)
        mt5_id = FakeSplitIdsMT5()
        ex_id = Z2LiveExecutor(st_id, mt5_mod=mt5_id)
        sig_id = {"sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_l, "confirmedAt": now_i, "confirmClose": 100.0, "sl": 110.0, "tp2r": 65.0, "tpRMult": 3.5, "atr": 4.44, "zScore": 3.2, "liquidationUsd": 500_000.0}
        ex_id.step(signals=[sig_id], closed_bars_by_sym={}, now_ts=now_i + 1)
        pos_trail = st_id.get_kv("pos_trail", {})
        assert "7001" in pos_trail and "9001" not in pos_trail and "9002" not in pos_trail
        live_row = st_id.get_dashboard_snapshot()["db_trades"][0]
        assert live_row["position_id"] == 7001
        # Simulate close deal keyed ONLY by position_id=7001
        mt5_id.positions.clear()
        mt5_id.deals.append(SimpleNamespace(ticket=9099, position_id=7001, order=9098, entry=1, price=65.0, profit=87.5, commission=-0.5, swap=0.0, time=now_i + 120, magic=260322, symbol="BTCUSD.pi"))
        ex_id.step(signals=[], closed_bars_by_sym={}, now_ts=now_i + 130)
        closed_row = st_id.get_dashboard_snapshot()["db_trades"][0]
        assert closed_row["status"] == "CLOSED" and abs(closed_row["realized_pnl_usd"] - 87.0) < 1e-6
    finally:
        st_id.close()

    # --- P1-7 (Z2-011): Back-to-back SQZ (+0/+30/+60/+90m) with identical entry/SL/liq=0 ALL insert ---
    st_sqz = LiveTradeStore(tmp_path / "p17_sqz.db")
    try:
        base_cb = 1_797_100_800
        sqz_rows = [
            {
                "sym": "BTC", "side": "short", "setupTag": "SQZ", "tradeStatus": "RUNNING",
                "spikeAt": base_cb + k * 1800, "confirmBarAt": base_cb + k * 1800, "confirmedAt": base_cb + (k + 1) * 1800,
                "confirmClose": 50000.0, "sl": 50500.0, "tp2r": 48250.0, "tpRMult": 3.5,
                "atr": 250.0, "zScore": 91.0, "liquidationUsd": 0.0, "riskUsd": 25.0,
            }
            for k in range(4)
        ]
        rev0 = st_sqz.get_ledger_revision()
        sync_res = st_sqz.sync_z2_trades(sqz_rows, risk_usd=25.0, cluster_max_trades=3, now_ts=base_cb + 7200)
        assert sync_res["inserted"] == 4
        assert st_sqz.get_ledger_revision() > rev0
        snap_sqz = st_sqz.get_z2_state_snapshot()
        assert len(snap_sqz["z2_trades"]) == 4 and snap_sqz["ledger_revision"] == st_sqz.get_ledger_revision()
    finally:
        st_sqz.close()

    # --- P2-2 (Z2-014): Process-wide RLock serializes watcher, executor, and FX bars concurrently ---
    st_lk = LiveTradeStore(tmp_path / "p22_lock.db")
    try:
        assert Z2LiveExecutor(st_lk)._exec_lock is fx_eng._MT5_CALL_LOCK
        active_calls = 0
        max_concurrent = 0
        cnt_guard = threading.Lock()
        class TimedMT5(FakeSplitIdsMT5):
            def positions_get(self, **kw):
                nonlocal active_calls, max_concurrent
                with cnt_guard:
                    active_calls += 1
                    max_concurrent = max(max_concurrent, active_calls)
                _t.sleep(0.01)
                with cnt_guard:
                    active_calls -= 1
                return []
        ex_lk = Z2LiveExecutor(st_lk, mt5_mod=TimedMT5())
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(ex_lk.probe_and_snapshot_book, now_i + i) for i in range(12)]
            for f in futs:
                f.result()
        assert max_concurrent == 1
    finally:
        st_lk.close()


def test_mt5_live_book_full_pnl_reconciliation_and_eet_deals_window(tmp_path: Path) -> None:
    """Running MT5 float includes engine + manual positions + swaps, closed MT5 deals clear EET +86400s, and SQLite live metrics stay exact."""
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import ENGINE_MAGIC, Z2LiveExecutor

    now_i = 1_797_340_000
    eet_deal_ts = now_i + 7200  # 2h ahead in EET UTC+2 (would be dropped by old +3600 cutoff)

    class FakeFullBookMT5:
        TRADE_ACTION_DEAL = 1
        TRADE_ACTION_SLTP = 6
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=2621.70, equity=2656.94,
                profit=35.24, margin_free=877.63, margin_level=149.32,
                server="BlueberryMarketsSVG-Live", company="Blueberry",
            )
        def symbol_info(self, sym):
            return SimpleNamespace(name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01, digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=1.0)
        def symbol_info_tick(self, sym):
            if sym == "JP225.p":
                return SimpleNamespace(bid=58017.0, ask=58023.0, time=now_i + 7200, time_msc=(now_i + 7200) * 1000)
            return SimpleNamespace(bid=351.08, ask=351.29, time=now_i + 7200, time_msc=(now_i + 7200) * 1000)
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == 0 else (op - cl)
            return round(diff * vol * (0.062 if "JP225" in sym else 1.0), 4)
        def positions_get(self, **kw):
            return [
                SimpleNamespace(ticket=21110385, identifier=21110385, symbol="JP225.p", type=1, volume=1.0, price_open=58493.5, sl=58949.32, tp=57093.45, profit=29.06, swap=-0.15, commission=0.0, magic=0, comment="", time=now_i - 60000),
                SimpleNamespace(ticket=21129094, identifier=21129094, symbol="XMRUSD.p", type=1, volume=0.03, price_open=353.47, sl=366.92, tp=307.0, profit=6.54, swap=0.0, commission=0.0, magic=0, comment="", time=now_i - 8000),
                SimpleNamespace(ticket=21131852, identifier=21131852, symbol="XMRUSD.p", type=1, volume=0.02, price_open=352.98, sl=364.94, tp=315.07, profit=-0.21, swap=0.0, commission=0.0, magic=ENGINE_MAGIC, comment="z2_bos_30m", time=now_i - 500),
            ]
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw):
            # Deposit + Closed out deals including an EET-stamped deal within +24h future window
            all_d = [
                SimpleNamespace(ticket=1, order=0, position_id=0, entry=0, type=2, price=0.0, profit=2500.0, commission=0.0, swap=0.0, time=now_i - 200000, magic=0, symbol=""),
                SimpleNamespace(ticket=2, order=101, position_id=101, entry=1, type=0, price=45600.0, profit=100.0, commission=0.0, swap=-0.50, time=now_i - 50000, magic=0, symbol="BTCUSD.pi"),
                SimpleNamespace(ticket=3, order=102, position_id=102, entry=1, type=0, price=55.0, profit=22.20, commission=0.0, swap=0.0, time=eet_deal_ts, magic=ENGINE_MAGIC, symbol="SOLUSD.p"),
            ]
            t0 = int(d0.timestamp()) if hasattr(d0, "timestamp") else int(d0)
            t1 = int(d1.timestamp()) if hasattr(d1, "timestamp") else int(d1)
            return [d for d in all_d if t0 <= d.time <= t1]

    store = LiveTradeStore(tmp_path / "full_mt5_book.db")
    try:
        store.set_kv(
            "pos_trail",
            {
                "21110385": {"logical_sl": 58907.88, "server_sl": 58949.32, "trailing": False, "sym": "JP225", "symbol": "JP225.p"},
                "21129094": {"logical_sl": 365.70, "server_sl": 366.92, "trailing": False, "sym": "XMR", "symbol": "XMRUSD.p"},
                "21131852": {"logical_sl": 363.86, "server_sl": 364.94, "trailing": True, "phase": "INITIAL", "sym": "XMR", "symbol": "XMRUSD.p"},
            },
        )
        store.record_trade_entry(
            trade_key="LIVE:XMR:30M:30M_DUAL_Z2_SQZ:Z2:short:1797330600",
            mode="LIVE", sym="XMR", mt5_symbol="XMRUSD.p", tf="30M",
            setup_type="30M_DUAL_Z2_SQZ", side="short", lots=0.02,
            entry_price=352.98, sl_price=363.86, tp_price=315.07,
            risk_usd=21.76, expected_r=3.5, opened_ts=now_i - 500,
            ticket=21131852, position_id=21131852, order_type="MARKET",
        )
        ex = Z2LiveExecutor(store, mt5_mod=FakeFullBookMT5(), max_open_positions=0, max_book_risk_usd=0.0)
        out = ex.step(signals=[], closed_bars_by_sym={}, now_ts=now_i)
        store.update_kv_dict("latest_snapshot", out)

        mt5_st = out["mt5_status"]
        assert abs(mt5_st["floating_profit"] - 35.24) < 1e-6
        assert abs(mt5_st["closed_pnl"] - 121.70) < 1e-6  # EET +7200s deal INCLUDED!
        assert mt5_st["open_count"] == 3

        dry_sum = store.get_dry_pnl_summary()
        dash_sum = store.get_dashboard_snapshot()["pnl_summary"]
        for s in (dry_sum, dash_sum):
            assert s["mt5_connected"] is True
            assert s["mt5_open_count"] == 3
            assert abs(s["mt5_floating_pnl_usd"] - 35.24) < 1e-6
            assert abs(s["mt5_closed_pnl_usd"] - 121.70) < 1e-6
            assert abs(s["mt5_total_pnl_usd"] - 156.94) < 1e-6
            assert abs(s["mt5_engine_floating_pnl_usd"] - (-0.21)) < 1e-6
            assert abs(s["mt5_manual_floating_pnl_usd"] - 35.45) < 1e-6
            # Legacy SQLite LIVE ledger fields keep exact engine accounting
            assert abs(s["live_floating_pnl_usd"] - (-0.21)) < 1e-6
    finally:
        store.close()


def test_z2_live_executor_12198074_preserves_manual_sls_and_resolves_fundednext_symbols(tmp_path: Path) -> None:
    """FundedNext #12198074 binding leaves existing manual S/L untouched and resolves plain FundedNext aliases."""
    from types import SimpleNamespace
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import (
        Z2LiveExecutor,
        _detect_broker_clock_offset_sec,
        _resolve_mt5_symbol,
    )

    now_i = 1_797_403_600

    class FakeFundedNextMT5:
        TRADE_ACTION_DEAL = 1
        TRADE_ACTION_SLTP = 6
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def __init__(self) -> None:
            self.sent: list[dict[str, object]] = []
            self.syms = {
                "BTCUSD": (44448.10, 44471.22, 2, 0.01, 1.0),
                "XAUUSD": (3683.05, 3683.58, 2, 0.01, 100.0),
                "EURUSD": (1.07371, 1.07372, 5, 1e-5, 100000.0),
                "SPX500": (6930.0, 6931.0, 1, 0.1, 1.0),
                "NDX100": (21000.0, 21002.0, 1, 0.1, 1.0),
                "GER30": (20100.0, 20102.0, 1, 0.1, 1.0),
                "AUS200": (8200.0, 8201.0, 1, 0.1, 1.0),
                "FRA40": (7400.0, 7401.0, 1, 0.1, 1.0),
                "EUSTX50": (4950.0, 4951.0, 1, 0.1, 1.0),
                "SWI20": (11800.0, 11801.0, 1, 0.1, 1.0),
                "NTH25": (890.0, 890.2, 1, 0.1, 1.0),
                "US30": (43800.0, 43802.0, 1, 0.1, 1.0),
                "GOOG": (195.0, 195.1, 2, 0.01, 1.0),
            }
            self.positions = [
                SimpleNamespace(ticket=216629095, symbol="BTCUSD", type=1, volume=0.02, price_open=45702.40, sl=46453.00, tp=42220.00, profit=25.70, magic=0, comment="", time=now_i - 50000),
                SimpleNamespace(ticket=216707970, symbol="XAUUSD", type=1, volume=0.02, price_open=3690.06, sl=3729.63, tp=3630.84, profit=16.06, magic=0, comment="", time=now_i - 20000),
                SimpleNamespace(ticket=216771126, symbol="XAUUSD", type=1, volume=0.01, price_open=3716.09, sl=0.0, tp=0.0, profit=34.06, magic=0, comment="", time=now_i - 10000),
            ]

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=5213.80, equity=5287.37, profit=73.57,
                margin_free=3929.47, margin_level=389.38, server="FundedNext-Server", company="FundedNext Ltd",
            )
        def symbol_select(self, sym, enable=True): return sym in self.syms
        def symbol_info(self, sym):
            row = self.syms.get(sym)
            if row is None:
                return None
            return SimpleNamespace(
                name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01,
                digits=row[2], point=row[3], trade_stops_level=0, filling_mode=3, trade_contract_size=row[4],
            )
        def symbol_info_tick(self, sym):
            row = self.syms.get(sym)
            if row is None:
                return None
            return SimpleNamespace(bid=row[0], ask=row[1], time=now_i + 7200, time_msc=(now_i + 7200) * 1000)
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == self.ORDER_TYPE_BUY else (op - cl)
            return round(diff * vol * self.syms[sym][4], 4)
        def positions_get(self, **kw): return list(self.positions)
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return []
        def order_send(self, req):
            self.sent.append(dict(req))
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=1, comment="OK")

    mt5_f = FakeFundedNextMT5()
    assert _detect_broker_clock_offset_sec(mt5_f, now_i) == 7200
    assert _resolve_mt5_symbol(mt5_f, "SP500") == "SPX500"
    assert _resolve_mt5_symbol(mt5_f, "NAS100") == "NDX100"
    assert _resolve_mt5_symbol(mt5_f, "GER40") == "GER30"
    assert _resolve_mt5_symbol(mt5_f, "AU200") == "AUS200"
    assert _resolve_mt5_symbol(mt5_f, "FR40") == "FRA40"
    assert _resolve_mt5_symbol(mt5_f, "STOXX50") == "EUSTX50"
    assert _resolve_mt5_symbol(mt5_f, "SWISS20") == "SWI20"
    assert _resolve_mt5_symbol(mt5_f, "NETH25") == "NTH25"
    assert _resolve_mt5_symbol(mt5_f, "DJ30") == "US30"
    assert _resolve_mt5_symbol(mt5_f, "GOOGL") == "GOOG"

    store = LiveTradeStore(tmp_path / "fundednext_12198074.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f)
        assert ex.adopt_manual_sls is False
        out = ex.step(signals=[], closed_bars_by_sym={}, now_ts=now_i)
        assert out["mt5_status"]["account_match"] is True
        assert out["mt5_status"]["login"] == 12198074
        assert out["mt5_status"]["reason"] == "READY"
        assert len(mt5_f.sent) == 0  # Existing manual S/Ls MUST NOT be modified!
        assert store.get_kv("pos_trail") in (None, {})
        assert [p.sl for p in mt5_f.positions] == [46453.00, 3729.63, 0.0]
        assert out["open_positions"][0]["sl_mode"] == "MT5_SERVER"
        assert out["open_positions"][2]["sl_mode"] == "NAKED"
    finally:
        store.close()


def test_fundednext_low_spread_ceilings_and_added_symbols() -> None:
    from liquidation_terminal.engine.z2_live_executor import spread_ceiling_bps_for_symbol, Z2_LIVE_DEFAULT_SPREAD_CEILING_BPS
    from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol, get_fx_spec
    from liquidation_terminal.server import inhouse_liq_engine as eng

    assert Z2_LIVE_DEFAULT_SPREAD_CEILING_BPS == 20.0
    assert spread_ceiling_bps_for_symbol("NVDA") == 20.0
    assert spread_ceiling_bps_for_symbol("XMR") == 20.0
    assert spread_ceiling_bps_for_symbol("XRP") == 20.0
    assert spread_ceiling_bps_for_symbol("BTC") == 10.0
    assert spread_ceiling_bps_for_symbol("US30") == 8.0
    assert spread_ceiling_bps_for_symbol("GER30") == 8.0
    assert spread_ceiling_bps_for_symbol("GBPCAD") == 5.0
    assert spread_ceiling_bps_for_symbol("EURSGD") == 5.0

    for fx_s in ("GBPCAD", "CHFJPY", "USDDKK", "EURHKD", "EURSGD", "USDMXN", "USDHUF"):
        assert is_fx_symbol(fx_s) is True, fx_s
    assert get_fx_spec("USDHUF")["decimals"] == 3

    for sym_u in ("US30", "GER30", "MC", "MBG", "ADS", "BAYN", "BMW", "VOW3", "NKE", "KO"):
        assert sym_u in eng._NON_BINANCE_PERP_BASES
        assert sym_u in eng._INDEX_CFD_ONLY_BASES
    assert eng._INDEX_YAHOO_TICKERS["MC"] == "MC.PA"
    assert eng._INDEX_YAHOO_TICKERS["GER30"] == "^GDAXI"
    assert eng._INDEX_YAHOO_TICKERS["US30"] == "^DJI"


def test_z2_executor_model1_shelf_snap_and_veto_and_tracker_enrichment(tmp_path: Path, monkeypatch) -> None:
    """Executor snaps SL (<=1.25x) to clear grazing Model 1 shelf and vetoes trapped shelves cleanly."""
    from types import SimpleNamespace
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor
    from liquidation_terminal.engine.liq_z2_tracker import LiqZ2DryTracker

    class MiniMt5:
        TRADE_ACTION_DEAL = 1
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def __init__(self, now_ts: int):
            self.now_ts = now_ts
            self.sent = []
            self.positions = []
            self._tk = 910001

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)
        def account_info(self):
            return SimpleNamespace(login=12198074, currency="USD", balance=2500.0, equity=2500.0, margin_free=2000.0, margin_level=500.0, server="BlueberryMarketsSVG-Live", company="Blueberry")
        def symbol_select(self, sym, enable=True): return sym == "BTCUSD.pi"
        def symbol_info(self, sym):
            return SimpleNamespace(name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01, digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=1.0)
        def symbol_info_tick(self, sym): return SimpleNamespace(bid=48000.0, ask=48005.0, time=self.now_ts)
        def order_calc_profit(self, otype, sym, vol, op, cl): return round((op - cl if otype == 1 else cl - op) * vol, 4)
        def order_calc_margin(self, otype, sym, vol, op): return round(op * vol * 0.5, 2)
        def positions_get(self, **kw): return list(self.positions)
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return []
        def order_send(self, req):
            self.sent.append(dict(req))
            tk = self._tk; self._tk += 1
            return SimpleNamespace(retcode=10009, order=tk, deal=tk, price=req["price"], comment="OK")

    now_i = 1_797_160_000 - (1_797_160_000 % 1800) + 60
    cb = (now_i // 1800 - 1) * 1800
    mt5_f = MiniMt5(now_i)
    store = LiveTradeStore(tmp_path / "m1_z2.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, gui_fallback=False, hold_bracket=True, min_trade_risk_usd=10.0, per_trade_risk_usd=20.0, max_book_risk_usd=60.0)
        # 1. Grazing short shelf right at initial SL (48505): buf = 0.25*222.22 = 55.56 -> snaps SL outward <=1.15x (>48560)
        sig_snap = {
            "sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb, "confirmedAt": now_i - 60,
            "confirmClose": 48000.0, "sl": 48500.0, "tp2r": 46250.0, "tpRMult": 3.5,
            "atr": 222.22, "zScore": 3.1, "liquidationUsd": 8_000_000.0,
            "m1Walls": [{"price": 48505.0, "side": "short", "status": "ACTIVE", "norm": 0.92, "peak_usd": 20_000_000.0}],
        }
        out1 = ex.step(signals=[sig_snap], closed_bars_by_sym={}, now_ts=now_i)
        assert len(mt5_f.sent) == 1
        assert mt5_f.sent[0]["sl"] > 48560.0  # Snapped safely beyond shelf + spread/ATR buffer

        # 2. Shelf at 48540 requires >1.15x SL widening (48595.56 = 1.19x) -> vetoes trade cleanly
        cb2 = cb - 3600
        sig_veto = {
            "sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb2, "confirmedAt": now_i - 60,
            "confirmClose": 48000.0, "sl": 48500.0, "tp2r": 46250.0, "tpRMult": 3.5,
            "atr": 222.22, "zScore": 3.2, "liquidationUsd": 8_000_000.0,
            "m1Walls": [{"price": 48540.0, "side": "short", "status": "ACTIVE", "norm": 0.95, "peak_usd": 30_000_000.0}],
        }
        out2 = ex.step(signals=[sig_veto], closed_bars_by_sym={}, now_ts=now_i)
        assert any("PIT21_M1_SHELF_VETO" in str(a.get("status")) for a in out2["recent_actions"])

        # 3. Tracker Model 1 enrichment populates m1TotalUsd, m1ShelfCleared, m1MagnetAligned cleanly
        tr = LiqZ2DryTracker(store, symbols=["BTC"], mt5_mod=None, narrative_only=False)
        sig_raw = {
            "sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb, "confirmedAt": now_i - 30,
            "confirmClose": 48000.0, "sl": 48500.0, "tp2r": 46250.0, "atr": 222.0,
        }
        monkeypatch.setattr(
            "liquidation_terminal.engine.liq_z2_tracker.load_hybrid_klines_and_oi",
            lambda *a, **k: ([{"ts": now_i - 900 * i, "o": 48000.0, "h": 48050.0, "l": 47950.0, "c": 48000.0} for i in range(10)], {}, {}),
        )
        monkeypatch.setattr(
            "liquidation_terminal.engine.liq_z2_tracker.build_liq_heatmap",
            lambda *a, **k: {
                "overview": {"total": 900_000_000.0, "maxShortPrice": 49100.0, "maxLongPrice": 47100.0},
                "walls": [
                    {"price": 47200.0, "side": "long", "status": "ACTIVE", "norm": 0.85, "peak_usd": 25_000_000.0, "tier": "25x"},
                    {"price": 49100.0, "side": "short", "status": "ACTIVE", "norm": 0.70, "peak_usd": 18_000_000.0, "tier": "50x"},
                ],
            },
        )
        tr._enrich_signals_with_model1([sig_raw], now_i)
        assert sig_raw["m1TotalUsd"] == 900_000_000.0
        assert sig_raw["m1ShelfCleared"] is True
        assert sig_raw["m1MagnetAligned"] is True
    finally:
        store.close()








