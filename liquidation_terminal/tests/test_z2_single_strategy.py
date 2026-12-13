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
    assert len(z2_mod.ALL_Z2_SYMBOLS) == 112
    assert len(z2_mod.DEFAULT_Z2_CRYPTO_SYMS) == 112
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
    assert z2_mod.Z2_TP_R == 3.5
    assert z2_mod.Z2_SHORT_MIN_Z == 2.0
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
    c30[93].update({"high": spike_px + 1.0, "low": spike_px - 5.0, "close": spike_px - 3.0, "fr": 0.0002})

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
    c30_bull[106].update({"high": b_px - 0.2, "low": b_px - 3.8, "close": b_px - 0.8, "atr": 4.0, "fr": None})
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
    assert bs["tp2r"] == bs["confirmClose"] + 3.5 * abs(bs["confirmClose"] - bs["sl"])

    # 2. Bearish regime: shifts watch to latest valid Z>2 spike (bar 103), confirms with compact 2.0 ATR Close SL & 2.5R TP
    def _run_with_fr(fr_bar104, fr_bar105=0.0003):
        _, trend_bear, c30 = _build_f3_feed_fixture(is_bear=True, n_30m=120)
        s_px = float(c30[102]["close"])
        # Bar 102: huge Z spike ($25M) with spikeLow = s_px - 2.0, high = s_px + 6.0 (range=8.0=2.0 ATR < 2.5 ATR)
        c30[102].update({"high": s_px + 6.0, "low": s_px - 2.0, "close": s_px + 1.0, "qvol": 25_000_000.0, "synthShortLiqUsd": 25_000_000.0})
        # Bar 103: newer Z>2 spike ($2.5M) with spikeLow = s_px - 0.5 -> MUST shift watch to bar 103!
        c30[103].update({"high": s_px + 3.0, "low": s_px - 0.5, "close": s_px + 0.5, "qvol": 25_000_000.0, "synthShortLiqUsd": 2_500_000.0})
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
    assert sg["tp2r"] == float(c30_ok[104]["close"]) - 3.5 * exp_risk
    assert abs(sg["tp2r"] - sg["confirmClose"]) / exp_risk == 3.5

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
    assert res_prog["realized_r"] == 3.5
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
        c30[-2].update({"close": s_px - 5.0, "low": s_px - 6.0})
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
    c30[97].update({"close": base_px - 6.0})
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
        assert z2_mod.Z2_MAX_EMA233_ATR == 25.0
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
    c30[-1].update({"high": s_px, "low": s_px - 4.0, "close": s_px - 2.5, "fr": 0.0001, "isClosed": True})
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
    c30_l[106].update({"high": b_px - 0.2, "low": b_px - 3.8, "close": b_px - 0.8, "atr": 4.0})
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

        def __init__(self, login=5132026, equity=2500.0, margin_free=2000.0, trade_allowed=True):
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
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, per_trade_risk_usd=25.0, max_book_risk_usd=75.0)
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
        assert deals_sent[0]["volume"] == 0.05  # $25.00 / $500 SL dist = 0.05 BTC
        assert deals_sent[0]["sl"] == 48500.0 and deals_sent[0]["tp"] == 46250.0
        assert any(a["sym"] == "SOL" and "PIT-18" in a["status"] for a in out4["recent_actions"])

        # 5. Advance closed 30m bar to +2.10R MFE -> trailing SL ratchets to BE+0.35R (47825.0) via SLTP!
        mt5_f._now = now_i + 1860
        mt5_f.px_by_sym["BTCUSD.pi"] = (47095.0, 47110.0)
        out5 = ex.step(
            signals=[],
            closed_bars_by_sym={"BTC": {"bar_close_ts": now_i + 1800, "high": 47900.0, "low": 46950.0, "close": 47100.0, "atr": 220.0}},
            now_ts=now_i + 1860,
        )
        assert len(out5["trail_edits"]) == 1
        assert out5["trail_edits"][0]["new_sl"] == 47825.0
        assert mt5_f.positions[0].sl == 47825.0

        # 6. Simulate broker closing at TP (+$87.50) -> reconciles CLOSED LIVE row in SQLite!
        mt5_f.positions.clear()
        mt5_f.deals.append(SimpleNamespace(
            position_id=810001, order=810001, entry=1, price=46250.0, profit=87.50,
            commission=-0.25, swap=0.0, time=now_i + 3600, magic=ENGINE_MAGIC, symbol="BTCUSD.pi",
        ))
        mt5_f._now = now_i + 3620
        ex.step(signals=[], closed_bars_by_sym={}, now_ts=now_i + 3620)
        snap = store.get_dashboard_snapshot()
        live_rows = [t for t in snap["db_trades"] if t["mode"] == "LIVE"]
        assert len(live_rows) == 1 and live_rows[0]["status"] == "CLOSED"
        assert abs(snap["pnl_summary"]["live_closed_pnl_usd"] - 87.25) < 1e-6
    finally:
        store.close()
