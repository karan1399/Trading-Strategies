"""Deterministic unit tests for coinglass_live_3058."""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from coinglass_live_3058.engine import CG3058Engine, evaluate_cg_asset_state
from coinglass_live_3058.server import make_handler
from coinglass_live_3058.store import CG3058Store


def test_store_fail_closed_defaults_and_dedup(tmp_path: Path) -> None:
    st = CG3058Store(tmp_path / "cg.db")
    try:
        assert st.get_kv("delta_exec_enabled") is False
        assert st.get_kv("mt5_exec_enabled") is False
        sig = {
            "sym": "BTC", "side": "short", "confirm_bar_ts": 1797643800,
            "spike_bar_ts": 1797642000, "entry_px": 47000.0, "sl_px": 47800.0, "tp_px": 44600.0,
            "short_z": 2.5, "short_modz": 4.1, "short_liq_usd": 14663381.0, "cusum_up": 3.5,
        }
        assert st.record_signal_if_new(sig) is True
        assert st.record_signal_if_new(sig) is False
        assert st.open_trade(
            signal_key="BTC:short:1797643800", sym="BTC", side="short",
            venue="DRY", mode="DRY", entry_px=47000.0, sl_px=47800.0, tp_px=44600.0, risk_usd=15.0,
        ) is True
        # Duplicate trade open must be ignored
        assert st.open_trade(
            signal_key="BTC:short:1797643800", sym="BTC", side="short",
            venue="DRY", mode="DRY", entry_px=47000.0, sl_px=47800.0, tp_px=44600.0, risk_usd=15.0,
        ) is False
    finally:
        st.close()


def test_cross_terminal_3057_double_fire_guard(tmp_path: Path) -> None:
    st = CG3058Store(tmp_path / "cg.db")
    try:
        ds = tmp_path / "delta_state.json"
        ds.write_text(json.dumps({"last_signals": {"BTCUSD": 1797643800}}), encoding="utf-8")
        hit = st.check_3057_already_fired("BTC", "BTCUSD", 1797643800, db_3057=tmp_path / "missing.db", delta_state_3057=ds)
        assert hit is not None and "3057_DELTA_ALREADY_FIRED" in hit
        miss = st.check_3057_already_fired("BTC", "BTCUSD", 1797650000, db_3057=tmp_path / "missing.db", delta_state_3057=ds)
        assert miss is None
    finally:
        st.close()


def test_step3_trailing_and_sl_first(tmp_path: Path) -> None:
    st = CG3058Store(tmp_path / "cg.db")
    try:
        st.open_trade(
            signal_key="ETH:short:1", sym="ETH", side="short",
            venue="DRY", mode="DRY", entry_px=1500.0, sl_px=1550.0, tp_px=1350.0, risk_usd=15.0,
        )
        # +2.1R favorable move -> SL locks to +0.35R = 1500 - 17.5 = 1482.5
        n = st.update_open_trades_step3({"ETH": {"high": 1510.0, "low": 1395.0, "close": 1410.0}})
        assert n == 1
        tr = st.snapshot_tables()["trades"][0]
        assert tr["status"] == "OPEN"
        assert abs(tr["sl_cur"] - 1482.5) < 1e-6
        # Next bar touches locked SL -> closes TRAIL_LOCK with +0.35R
        st.update_open_trades_step3({"ETH": {"high": 1485.0, "low": 1440.0, "close": 1460.0}})
        tr2 = st.snapshot_tables()["trades"][0]
        assert tr2["status"] == "CLOSED" and tr2["exit_reason"] == "TRAIL_LOCK"
        assert abs(tr2["realized_r"] - 0.35) < 1e-4
    finally:
        st.close()


def test_open_trade_floating_pnl_moves_both_directions(tmp_path: Path) -> None:
    st = CG3058Store(tmp_path / "cg_move.db")
    try:
        st.open_trade(
            signal_key="XRP:short:1", sym="XRP", side="short",
            venue="DRY", mode="DRY", entry_px=0.80, sl_px=0.82, tp_px=0.74, risk_usd=15.0,
        )
        # Favorable move: 0.79 -> +0.50R (+$7.50)
        st.update_open_trades_step3({"XRP": {"high": 0.801, "low": 0.788, "close": 0.79}})
        s1 = st.snapshot_tables()["summary"]
        assert abs(s1["open_r"] - 0.50) < 1e-3 and abs(s1["open_usd"] - 7.50) < 0.05
        # Retrace against position: 0.804 -> -0.20R (-$3.00) MUST update even without new max_r!
        st.update_open_trades_step3({"XRP": {"high": 0.805, "low": 0.799, "close": 0.804}})
        s2 = st.snapshot_tables()["summary"]
        assert abs(s2["open_r"] - (-0.20)) < 1e-3 and abs(s2["open_usd"] - (-3.00)) < 0.05
    finally:
        st.close()


def test_evaluate_cg_asset_state_r0b_and_warmup() -> None:
    now_i = 1797669000
    short_cs = [{"time": now_i - (100 - i) * 1800, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "qvol": 1e6, "short_liq": 1000.0, "long_liq": 1000.0} for i in range(50)]
    out = evaluate_cg_asset_state("BTC", short_cs, [], [], now_ts=now_i)
    assert out["state"] == "WARMUP"


def test_http_endpoints_and_toggle_confirm(tmp_path: Path) -> None:
    st = CG3058Store(tmp_path / "cg.db")
    eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng, st))
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
            assert r.status == 200 and b"Quant Trading Desk" in r.read()
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5) as r:
            js = json.loads(r.read().decode("utf-8"))
            assert js["ok"] is True and js["delta_exec_enabled"] is False and js["mt5_exec_enabled"] is False
        # Enabling without confirm=true MUST fail 400
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/toggle",
            data=json.dumps({"venue": "delta", "enabled": True}).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(req, timeout=5)
        assert ei.value.code == 400
        # With confirm=true succeeds
        req2 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/toggle",
            data=json.dumps({"venue": "delta", "enabled": True, "confirm": True}).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(req2, timeout=5) as r:
            assert json.loads(r.read().decode("utf-8"))["enabled"] is True
        assert st.get_kv("delta_exec_enabled") is True
    finally:
        srv.shutdown()
        st.close()


def test_forming_bar_live_telemetry_and_no_unclosed_bos() -> None:
    now_i = 1797671500  # midway through bar starting 1797670800
    base = 1797670800 - 320 * 1800
    cs = [
        {"time": base + i * 1800, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "qvol": 1e6, "short_liq": 5000.0 + (i % 7) * 500.0, "long_liq": 4000.0}
        for i in range(320)
    ]
    # Append live forming bar with huge short liq spike
    cs.append({"time": 1797670800, "open": 100.0, "high": 105.0, "low": 98.0, "close": 103.5, "qvol": 5e6, "short_liq": 950000.0, "long_liq": 100.0})
    out = evaluate_cg_asset_state("BTC", cs, [base + i * 1800 for i in range(320)], [110.0] * 320, now_ts=now_i)
    assert out["is_forming"] is True
    assert out["price"] == 103.5
    assert out["short_liq_usd"] == 950000.0
    assert out["short_z"] is not None and out["short_z"] > 2.0
    assert out["long_modz"] is not None
    # Forming bar MUST NOT confirm a BOS trade before closing
    assert out["confirmed"] is None


def test_gap_detection_prune_events_and_open_sym_guard(tmp_path: Path) -> None:
    from coinglass_live_3058.engine import _count_bar_gaps, _step_decimals
    assert _count_bar_gaps([{"time": 0}, {"time": 1800}, {"time": 5400}, {"time": 7200}], 1800) == 1
    assert _step_decimals(0.01) == 2
    assert _step_decimals(0.001) == 3
    assert _step_decimals(1.0) == 0

    st = CG3058Store(tmp_path / "cg2.db")
    try:
        assert st.has_open_trade_for_sym("ETH", venue="DELTA") is False
        st.open_trade(
            signal_key="DELTA:ETH:short:1", sym="ETH", side="short", venue="DELTA", mode="LIVE",
            entry_px=1500.0, sl_px=1550.0, tp_px=1350.0, risk_usd=0.65,
        )
        assert st.has_open_trade_for_sym("ETH", venue="DELTA") is True
        assert st.has_open_trade_for_sym("ETH", venue="MT5_GUI") is False
        for k in range(130):
            st.log("TEST", f"msg {k}")
        deleted = st.prune_old_events(keep=100)
        assert deleted >= 30
    finally:
        st.close()


def test_narrative_decisive_gating_short_long_mixed_stale(tmp_path: Path) -> None:
    from coinglass_live_3058.engine import load_macro_narrative_map
    now_i = 1797671500
    base = 1797670800 - 320 * 1800
    cs = [
        {"time": base + i * 1800, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "qvol": 1e6, "short_liq": 5000.0 + (i % 5) * 300.0, "long_liq": 4000.0}
        for i in range(320)
    ]
    h4_ts = [base + i * 1800 for i in range(320)]
    out_mixed = evaluate_cg_asset_state("BTC", cs, h4_ts, [110.0] * 320, now_ts=now_i, narrative_info={"narrative": "MIXED", "stale": False, "age_h": 1.0, "reason": "conflict"})
    assert out_mixed["state"] == "NARR_MIXED" and out_mixed["watch"] is None and out_mixed["confirmed"] is None
    out_stale = evaluate_cg_asset_state("BTC", cs, h4_ts, [110.0] * 320, now_ts=now_i, narrative_info={"narrative": "SHORT", "stale": True, "age_h": 12.0, "reason": "expired"})
    assert out_stale["state"] == "NARR_STALE" and out_stale["watch"] is None and out_stale["confirmed"] is None
    out_long = evaluate_cg_asset_state("BTC", cs, h4_ts, [110.0] * 320, now_ts=now_i, narrative_info={"narrative": "LONG", "stale": False, "age_h": 0.5, "reason": "bull"})
    assert out_long["state"] == "BELOW_4H_E233" and out_long["narrative"] == "LONG"
    # Verify load_macro_narrative_map marks expired evidence_valid_until as stale
    nf = tmp_path / "mn.json"
    nf.write_text(json.dumps({"updated_at_utc": "2026-12-19T09:00:00+00:00", "assets": {"BTC": {"narrative": "SHORT", "updated_at_utc": "2026-12-19T09:00:00+00:00", "evidence_valid_until": now_i - 60}}}), encoding="utf-8")
    mp = load_macro_narrative_map(nf, now_ts=now_i)
    assert mp["BTC"]["stale"] is True and mp["BTC"]["evu_expired"] is True


def test_champion_b_modz_struct_sl_tp4_and_session_mult() -> None:
    # Construct 320 closed bars below 4H EMA233=110 with Day VWAP=100; spike bar at index 317 (NY 16:00 UTC) wicks >= VWAP+1.1SD & closes > VWAP, BOS at 318
    ny_bos_ts = 1797696000  # 2026-12-19 16:00 UTC (NY session)
    base = ny_bos_ts - 318 * 1800
    cs = []
    for i in range(319):
        t = base + i * 1800
        if i == 317:
            cs.append({"time": t, "open": 100.0, "high": 109.0, "low": 100.5, "close": 102.0, "qvol": 5e6, "short_liq": 950000.0, "long_liq": 100.0})
        elif i == 318:
            cs.append({"time": t, "open": 102.0, "high": 102.2, "low": 98.8, "close": 99.2, "qvol": 2.5e6, "short_liq": 1000.0, "long_liq": 100.0})
        else:
            cs.append({"time": t, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "qvol": 1e6 + (i % 5) * 1.5e5, "short_liq": 4000.0 + (i % 7) * 400.0, "long_liq": 2000.0})
    out = evaluate_cg_asset_state("ETH", cs, [base + i * 1800 for i in range(319)], [110.0] * 319, now_ts=ny_bos_ts + 1850, narrative_info={"narrative": "SHORT", "stale": False})
    cfm = out["confirmed"]
    assert cfm is not None and cfm["side"] == "short"
    # Structural SL must clear spike high (109.0 + 0.25*ATR) capped at 4.5*ATR
    assert cfm["sl_px"] > cfm["entry_px"] + 2.0 * cfm["atr"]
    # Champion C: TP must be exactly 6.0R from entry to SL
    assert abs((cfm["entry_px"] - cfm["tp_px"]) / (cfm["sl_px"] - cfm["entry_px"]) - 6.0) < 1e-6
    assert cfm["is_ny_session"] is True and cfm["session_mult"] == 1.0
    assert out["vwap_up"] > out["day_vwap"] and out["vwap_dn"] < out["day_vwap"]


def test_delta_tp_r_6_and_champion_c_vwap_wick_and_step4r(tmp_path: Path) -> None:
    src = Path(__file__).resolve().parents[1] / "engine.py"
    assert 'tp_r=float(cfm.get("tp_r") or 6.0)' in src.read_text(encoding="utf-8")
    idx_html = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")
    assert "a.short_z > 1.75" in idx_html and "Champion C" in idx_html and "Pure Z&gt;1.75" in idx_html
    ec_p = Path(__file__).resolve().parents[1] / "data" / "runtime" / "equity_curve.json"
    ec = json.loads(ec_p.read_text(encoding="utf-8"))
    assert len(ec.get("points") or []) >= 70 and "eq_m" in ec["points"][0] and "eq_t" in ec["points"][0]
    assert ec["top16_maker"]["tot_r"] == 354.12
    assert ec["all32_maker"]["tot_r"] == 598.16
    assert ec["all36_maker"]["sym_pos"] == 36 and ec["all36_maker"]["sym_tot"] == 36
    assert ec["points"][-1]["eq_m"] == ec["all36_maker"]["tot_r"]


def test_dual_layout_32_assets_and_merged_panes(tmp_path: Path) -> None:
    tx = [f"T{i}" for i in range(16)]
    vj = [f"V{i}" for i in range(16)]
    bs = {
        "all32_syms": tx + vj,
        "tx16_syms": tx,
        "vj16_syms": vj,
        "per_asset": [{"sym": s, "cg_pair": f"Binance_{s}USDT", "delta_sym": f"{s}USD", "mt5_sym": None} for s in tx + vj],
    }
    sp = tmp_path / "bs.json"
    sp.write_text(json.dumps(bs), encoding="utf-8")
    st = CG3058Store(tmp_path / "cg32.db")
    try:
        eng = CG3058Engine(st, summary_path=sp)
        assert len(eng.assets) == 32
        assert sum(1 for a in eng.assets if a["layout_tag"] == "TX") == 16
        assert sum(1 for a in eng.assets if a["layout_tag"] == "VJ") == 16
    finally:
        st.close()
    # STEP_4R 3rd rung check: max_r >= 3.5R locks +2.50R
    st = CG3058Store(tmp_path / "cg_s4r.db")
    try:
        st.open_trade(
            signal_key="ETH:short:s4r", sym="ETH", side="short",
            venue="DRY", mode="DRY", entry_px=1500.0, sl_px=1550.0, tp_px=1200.0, risk_usd=15.0,
        )
        st.update_open_trades_step3({"ETH": {"high": 1505.0, "low": 1315.0, "close": 1330.0}})  # fav_r = 3.7R
        tr = st.snapshot_tables()["trades"][0]
        assert tr["status"] == "OPEN" and abs(tr["sl_cur"] - 1375.0) < 1e-6  # 1500 - 2.5*50
    finally:
        st.close()
    # Non-sweep wick (< VWAP + 1.1 SD) MUST be vetoed in HIGH_GE_CW mode
    ts0 = 1797696000
    base = ts0 - 318 * 1800
    cs = []
    for i in range(319):
        t = base + i * 1800
        if i == 317:
            # Tiny close above VWAP (100.1) with high=100.2 < 100 + 1.1*SD (SD~1.4 => up~101.5)
            cs.append({"time": t, "open": 100.0, "high": 100.2, "low": 99.8, "close": 100.1, "qvol": 5e6, "short_liq": 950000.0, "long_liq": 100.0})
        elif i == 318:
            cs.append({"time": t, "open": 100.1, "high": 100.2, "low": 99.0, "close": 99.2, "qvol": 2.5e6, "short_liq": 1000.0, "long_liq": 100.0})
        else:
            px_v = 102.0 if i % 2 == 0 else 98.0
            cs.append({"time": t, "open": px_v, "high": px_v + 1.0, "low": px_v - 1.0, "close": px_v, "qvol": 1e6 + (i % 5) * 1e5, "short_liq": 4000.0 + (i % 7) * 400.0, "long_liq": 2000.0})
    out_veto = evaluate_cg_asset_state("ETH", cs, [base + i * 1800 for i in range(319)], [110.0] * 319, now_ts=ts0 + 1850)
    assert out_veto["confirmed"] is None


def test_chand325_trail_monotonic_floor_step_and_delta_sync(tmp_path: Path) -> None:
    from coinglass_live_3058.store import compute_chand_trail

    # Below 1.50R -> stays INITIAL; at 1.8R -> pre-Chandelier guard locks +0.05R BE (99.5)
    sl_i, mr_i, ph_i, imp_i = compute_chand_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=110.0, fav_px=86.0, atr=2.0, cur_px=86.0)
    assert imp_i is False and ph_i == "INITIAL" and abs(sl_i - 110.0) < 1e-9 and abs(mr_i - 1.4) < 1e-9
    sl0, mr0, ph0, imp0 = compute_chand_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=110.0, fav_px=82.0, atr=2.0, cur_px=82.0)
    assert imp0 is True and ph0 == "LOCK_0.05R" and abs(sl0 - 99.5) < 1e-9 and abs(mr0 - 1.8) < 1e-9

    # At 2.1R with atr=2.0: best_fav=79, ch=79+6.5=85.5 (+1.45R tighter than +0.35R floor 96.5) -> locks immediately
    sl1, mr1, ph1, imp1 = compute_chand_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=110.0, fav_px=79.0, atr=2.0, cur_px=80.0)
    assert imp1 is True and abs(sl1 - 85.5) < 1e-9 and ph1 == "LOCK_1.45R" and abs(mr1 - 2.1) < 1e-9

    # Tiny <0.15R improvement (best_fav=78 -> ch=84.5, delta=0.10R) suppressed (anti-spam)
    sl2, _, _, imp2 = compute_chand_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=85.5, fav_px=78.0, atr=2.0, max_r_seen=2.1, cur_px=79.0)
    assert imp2 is False and abs(sl2 - 85.5) < 1e-9

    # >=0.15R improvement (best_fav=77 -> ch=83.5, delta=0.20R) ratchets cleanly
    sl3, _, ph3, imp3 = compute_chand_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=85.5, fav_px=77.0, atr=2.0, max_r_seen=2.1, cur_px=78.0)
    assert imp3 is True and abs(sl3 - 83.5) < 1e-9 and ph3 == "LOCK_1.65R"

    # Wide ATR spike (atr=8.0 -> ch=106.0) still protects +0.35R floor (96.5) on first lock and NEVER widens locked SL
    sl_fl, _, ph_fl, imp_fl = compute_chand_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=110.0, fav_px=80.0, atr=8.0, cur_px=85.0)
    assert imp_fl is True and abs(sl_fl - 96.5) < 1e-9 and ph_fl == "LOCK_0.35R"
    sl_nw, _, _, imp_nw = compute_chand_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=83.5, fav_px=90.0, atr=8.0, max_r_seen=2.3, cur_px=90.0)
    assert imp_nw is False and abs(sl_nw - 83.5) < 1e-9

    # Long side symmetry
    sl_l, _, ph_l, imp_l = compute_chand_trail(side="long", entry_px=100.0, sl_orig=90.0, sl_cur=90.0, fav_px=125.0, atr=2.0, cur_px=124.0)
    assert imp_l is True and abs(sl_l - 118.5) < 1e-9 and ph_l == "LOCK_1.85R"

    # Fallback to STEP_4R when atr missing
    sl_fb, _, ph_fb, imp_fb = compute_chand_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=110.0, fav_px=74.0, atr=None, cur_px=76.0)
    assert imp_fb is True and abs(sl_fb - 85.0) < 1e-9 and ph_fb == "LOCK_1.50R"


def test_step4r_helper_and_legacy_db_migration(tmp_path: Path) -> None:
    import sqlite3
    from coinglass_live_3058.store import compute_step4r_trail

    # Short rungs: +2.0R->+0.35R, +2.5R->+1.50R, +3.5R->+2.50R
    sl, mr, ph, imp = compute_step4r_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=110.0, fav_px=79.0, cur_px=82.0)
    assert imp is True and ph == "LOCK_0.35R" and abs(sl - 96.5) < 1e-9 and abs(mr - 2.1) < 1e-9
    sl2, _, ph2, imp2 = compute_step4r_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=96.5, fav_px=70.0, max_r_seen=2.1, cur_px=74.0)
    assert imp2 is True and ph2 == "LOCK_1.50R" and abs(sl2 - 85.0) < 1e-9
    # Never widen on retrace
    sl3, mr3, ph3, imp3 = compute_step4r_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=85.0, fav_px=95.0, max_r_seen=3.0, cur_px=95.0)
    assert imp3 is False and abs(sl3 - 85.0) < 1e-9 and mr3 == 3.0 and ph3 == "LOCK_1.50R"
    # Long rung +3.6R -> +2.50R, falls through to +1.50R if cur_px < +2.50R, blocked below +0.35R
    sl4, _, ph4, imp4 = compute_step4r_trail(side="long", entry_px=100.0, sl_orig=90.0, sl_cur=90.0, fav_px=136.0, cur_px=130.0)
    assert imp4 is True and ph4 == "LOCK_2.50R" and abs(sl4 - 125.0) < 1e-9
    sl5, _, ph5, imp5 = compute_step4r_trail(side="long", entry_px=100.0, sl_orig=90.0, sl_cur=90.0, fav_px=136.0, cur_px=120.0)
    assert imp5 is True and ph5 == "LOCK_1.50R" and abs(sl5 - 115.0) < 1e-9
    sl6, _, _, imp6 = compute_step4r_trail(side="long", entry_px=100.0, sl_orig=90.0, sl_cur=90.0, fav_px=136.0, cur_px=100.2)
    assert imp6 is False and abs(sl6 - 90.0) < 1e-9

    # Legacy DB without new trailing columns must migrate idempotently
    dbp = tmp_path / "legacy.db"
    con = sqlite3.connect(str(dbp))
    con.execute(
        "CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT, signal_key TEXT UNIQUE NOT NULL, "
        "sym TEXT NOT NULL, side TEXT NOT NULL, venue TEXT NOT NULL, mode TEXT NOT NULL, "
        "entry_px REAL NOT NULL, sl_orig REAL NOT NULL, sl_cur REAL NOT NULL, tp_px REAL NOT NULL, "
        "risk_usd REAL NOT NULL, max_r REAL NOT NULL DEFAULT 0.0, status TEXT NOT NULL, "
        "exit_px REAL, exit_reason TEXT, realized_r REAL NOT NULL DEFAULT 0.0, "
        "realized_usd REAL NOT NULL DEFAULT 0.0, opened_ts INTEGER NOT NULL, closed_ts INTEGER)"
    )
    con.execute(
        "INSERT INTO trades(signal_key,sym,side,venue,mode,entry_px,sl_orig,sl_cur,tp_px,risk_usd,status,opened_ts) "
        "VALUES('DELTA:TRX:short:1','TRX','short','DELTA','LIVE',0.28292,0.28379,0.28379,0.27770,0.28,'OPEN',100)"
    )
    con.commit()
    con.close()
    st = CG3058Store(dbp)
    try:
        rows = st.get_open_live_trades(venue="DELTA")
        assert len(rows) == 1 and rows[0]["sym"] == "TRX" and rows[0]["trail_phase"] == "INITIAL"
    finally:
        st.close()


def test_delta_live_trail_sync_ratchet_missing_limit_and_close(tmp_path: Path) -> None:
    from coinglass_live_3058.engine import _fetch_all_delta_open_orders

    class FakeDelta:
        def __init__(self, *, put_ok: bool = True, paginate: bool = False) -> None:
            self.put_ok = put_ok
            self.paginate = paginate
            self.puts: list[dict] = []
            self.queries: list[str] = []

        def request(self, method: str, path: str, query: str = "", body_obj: dict | None = None):
            if method == "GET" and path == "/v2/positions/margined":
                return {
                    "success": True,
                    "result": [
                        {"product_id": 20193, "product_symbol": "TRXUSD", "size": -319, "mark_price": "0.28028", "unrealized_pnl": "0.82"},
                        {"product_id": 17328, "product_symbol": "SUIUSD", "size": -46, "mark_price": "0.5940", "unrealized_pnl": "0.05"},
                        {"product_id": 3136, "product_symbol": "ETHUSD", "size": -2, "mark_price": "1530.0", "unrealized_pnl": "0.75"},
                    ],
                }
            if method == "GET" and path == "/v2/orders":
                self.queries.append(query)
                if self.paginate and "after=" not in query:
                    return {
                        "success": True,
                        "meta": {"after": "p2"},
                        "result": [
                            {"id": 1001, "product_id": 20193, "product_symbol": "TRXUSD", "side": "buy", "order_type": "market_order", "stop_order_type": "stop_loss_order", "stop_price": "0.28379", "reduce_only": True, "state": "pending", "meta_data": {"parent_type": "position"}},
                        ],
                    }
                return {
                    "success": True,
                    "meta": {"after": None},
                    "result": (
                        []
                        if self.paginate
                        else [
                            {"id": 1001, "product_id": 20193, "product_symbol": "TRXUSD", "side": "buy", "order_type": "market_order", "stop_order_type": "stop_loss_order", "stop_price": "0.28379", "reduce_only": True, "state": "pending", "meta_data": {"parent_type": "position"}},
                        ]
                    )
                    + [
                        {"id": 1002, "product_id": 20193, "product_symbol": "TRXUSD", "side": "buy", "order_type": "market_order", "stop_order_type": "take_profit_order", "stop_price": "0.27770", "reduce_only": True, "state": "pending", "meta_data": {"parent_type": "position"}},
                        {"id": 2001, "product_id": 16615, "product_symbol": "NEARUSD", "side": "sell", "order_type": "limit_order", "stop_order_type": None, "stop_price": None, "limit_price": "2.357", "reduce_only": False, "state": "open"},
                    ],
                }
            if method == "PUT" and path == "/v2/orders":
                self.puts.append(dict(body_obj or {}))
                return {"success": self.put_ok, "result": body_obj}
            return {"success": False}

    st = CG3058Store(tmp_path / "cg_delta.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        now_i = 1797780000
        st.open_trade(signal_key="D:TRX", sym="TRX", side="short", venue="DELTA", mode="LIVE", entry_px=0.28292, sl_px=0.2837907, tp_px=0.27770, risk_usd=0.28, opened_ts=now_i - 300)
        st.open_trade(signal_key="D:SUI", sym="SUI", side="short", venue="DELTA", mode="LIVE", entry_px=0.595, sl_px=0.6085, tp_px=0.5138, risk_usd=0.62, opened_ts=now_i - 300)
        st.open_trade(signal_key="D:NEAR", sym="NEAR", side="short", venue="DELTA", mode="LIVE", entry_px=2.357, sl_px=2.4325, tp_px=1.9041, risk_usd=0.60, opened_ts=now_i - 300)
        st.open_trade(signal_key="D:ARB", sym="ARB", side="short", venue="DELTA", mode="LIVE", entry_px=0.11356, sl_px=0.11615, tp_px=0.09803, risk_usd=0.32, opened_ts=now_i - 300)

        # Verify PUT failure does NOT falsely update DB sl_cur
        fc_fail = FakeDelta(put_ok=False)
        prods = {"TRXUSD": {"tick_size": 0.00001}}
        r_fail = eng.sync_live_delta_trails(client_override=fc_fail, prod_map_override=prods, now_ts=now_i)
        assert r_fail["ok"] is True and r_fail["trailed"] == 0 and len(fc_fail.puts) == 1
        assert fc_fail.queries[0].startswith("?states=open,pending")
        trx_fail = [t for t in st.snapshot_tables()["trades"] if t["sym"] == "TRX"][0]
        assert abs(trx_fail["sl_cur"] - 0.28379) < 1e-6 and trx_fail["trail_phase"] == "INITIAL"

        # Now PUT succeeds + pagination across 2 pages works
        fc_ok = FakeDelta(put_ok=True, paginate=True)
        r_ok = eng.sync_live_delta_trails(client_override=fc_ok, prod_map_override=prods, now_ts=now_i + 30)
        assert r_ok["ok"] is True and r_ok["trailed"] == 1
        assert r_ok["sl_missing"] == ["SUIUSD"] and r_ok["unmanaged"] == ["ETHUSD"]
        assert fc_ok.puts[0] == {"id": 1001, "product_id": 20193, "stop_price": "0.28161"}
        by_sym = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert abs(by_sym["TRX"]["sl_cur"] - 0.28161) < 1e-6 and by_sym["TRX"]["trail_phase"] == "LOCK_1.50R"
        assert by_sym["TRX"]["sl_order_id"] == "1001" and by_sym["TRX"]["tp_order_id"] == "1002"
        assert by_sym["SUI"]["trail_phase"] == "SL_MISSING"
        assert by_sym["NEAR"]["status"] == "OPEN" and by_sym["NEAR"]["trail_phase"] == "LIMIT_OPEN"
        assert by_sym["ARB"]["status"] == "OPEN" and by_sym["ARB"]["trail_phase"] == "PENDING_RECONCILE"
        # Verify pagination helper fetched both pages
        ok_p, all_p, _ = _fetch_all_delta_open_orders(fc_ok)
        assert ok_p is True and len(all_p) == 3
    finally:
        st.close()


def test_mt5_live_trail_sync_sltp_algo_off_and_close(tmp_path: Path) -> None:
    from types import SimpleNamespace

    class FakeMT5:
        TRADE_ACTION_SLTP = 6

        def __init__(self, *, trade_allowed: bool = True) -> None:
            self.trade_allowed = trade_allowed
            self.sent: list[dict] = []
            self.sl_map = {501: 1.1050}

        def initialize(self) -> bool:
            return True

        def terminal_info(self):
            return SimpleNamespace(trade_allowed=self.trade_allowed)

        def positions_get(self, ticket: int | None = None):
            p = SimpleNamespace(ticket=501, symbol="EURUSD", comment="CG3058_Z2", sl=self.sl_map[501], tp=1.0700, price_current=1.0870, profit=6.5)
            if ticket is not None:
                return [p] if ticket == 501 else []
            return [p]

        def orders_get(self):
            return []

        def symbol_info(self, sym: str):
            return SimpleNamespace(digits=4, point=0.0001, trade_stops_level=2)

        def symbol_info_tick(self, sym: str):
            return SimpleNamespace(bid=1.0869, ask=1.0870)

        def order_send(self, req: dict):
            self.sent.append(dict(req))
            self.sl_map[int(req["position"])] = float(req["sl"])
            return SimpleNamespace(retcode=10009)

        def history_deals_get(self, position: int):
            if position == 999:
                return [SimpleNamespace(entry=1, price=1.2010, profit=12.0, commission=-0.5, swap=0.0)]
            return []

    st = CG3058Store(tmp_path / "cg_mt5.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        now_i = 1797780000
        # Entry 1.1000, SL 1.1050 (risk=0.0050); price 1.0870 => +2.60R => locks +1.50R = 1.0925
        st.open_trade(signal_key="M:EUR", sym="EUR", side="short", venue="MT5_GUI", mode="LIVE", entry_px=1.1000, sl_px=1.1050, tp_px=1.0700, risk_usd=5.0, venue_pos_id="501", opened_ts=now_i - 300)
        st.open_trade(signal_key="M:GBP", sym="GBP", side="short", venue="MT5_GUI", mode="LIVE", entry_px=1.2100, sl_px=1.2150, tp_px=1.1800, risk_usd=5.0, venue_pos_id="999", opened_ts=now_i - 300)

        # Algo OFF blocks order_send honestly and closes vanished ticket via deal history
        fm_off = FakeMT5(trade_allowed=False)
        r_off = eng.sync_live_mt5_trails(mt5_override=fm_off, now_ts=now_i)
        assert r_off["ok"] is True and r_off["trailed"] == 0 and r_off["closed"] == 1 and fm_off.sent == []
        by_sym = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert by_sym["EUR"]["trail_phase"] == "ALGO_OFF" and abs(by_sym["EUR"]["sl_cur"] - 1.1050) < 1e-6
        assert by_sym["GBP"]["status"] == "CLOSED" and by_sym["GBP"]["exit_reason"] == "MT5_DEAL_CLOSE" and abs(by_sym["GBP"]["realized_usd"] - 11.5) < 1e-6

        # Algo ON sends TRADE_ACTION_SLTP with CUSHIONED server SL (1.0930 = logSL 1.0925 + 0.0005 shield)
        fm_on = FakeMT5(trade_allowed=True)
        r_on = eng.sync_live_mt5_trails(mt5_override=fm_on, now_ts=now_i + 30)
        assert r_on["ok"] is True and r_on["trailed"] == 1 and len(fm_on.sent) == 1
        assert fm_on.sent[0]["action"] == 6 and abs(fm_on.sent[0]["sl"] - 1.0930) < 1e-6
        eur = [t for t in st.snapshot_tables()["trades"] if t["sym"] == "EUR"][0]
        assert abs(eur["sl_cur"] - 1.0925) < 1e-6 and abs(eur["server_sl"] - 1.0930) < 1e-6 and eur["trail_phase"] == "LOCK_1.50R"

        # Verify engine.py fixed the 404 query bug and exposes trail_status
        eng_src = (Path(__file__).resolve().parents[1] / "engine.py").read_text(encoding="utf-8")
        assert 'query="state=open"' not in eng_src and '"?states=open,pending&page_size=100"' in eng_src
        assert eng.status_payload()["trail_status"]["rule"] == "CHAND_3.25ATR"
    finally:
        st.close()


def test_mt5_sizing_20_25_band_min_lot_and_delta_60_70_inr() -> None:
    from types import SimpleNamespace
    from coinglass_live_3058.engine import DELTA_MAX_RISK_INR, DELTA_MIN_RISK_INR, compute_mt5_order_lots

    assert DELTA_MIN_RISK_INR == 50.0 and DELTA_MAX_RISK_INR == 60.0

    class FakeMT5Profit:
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1

        def __init__(self, loss_per_lot: float) -> None:
            self.loss_per_lot = loss_per_lot

        def order_calc_profit(self, ot: int, sym: str, lots: float, opx: float, sl: float) -> float:
            return -self.loss_per_lot * lots

    # LTCUSD bug regression: tick_value=1.0/0.01 (100x wrong) MUST be ignored in favor of order_calc_profit ($0.854/lot)
    ltc_inf = SimpleNamespace(volume_min=0.01, volume_max=1000.0, volume_step=0.01, trade_contract_size=1.0, trade_tick_value=1.0, trade_tick_size=0.01)
    lots, loss, mode = compute_mt5_order_lots(mt5_mod=FakeMT5Profit(0.854), mt5_sym="LTCUSD", side="short", fill_px=42.7, sl_px=43.554, inf=ltc_inf, session_mult=1.0)
    assert mode == "BAND_20_25" and 20.0 <= loss <= 25.0 and lots > 25.0
    # Off-NY session (0.5x) MUST stay inside [$20, $25], never drop to $10
    lots_off, loss_off, mode_off = compute_mt5_order_lots(mt5_mod=FakeMT5Profit(0.854), mt5_sym="LTCUSD", side="short", fill_px=42.7, sl_px=43.554, inf=ltc_inf, session_mult=0.5)
    assert mode_off == "BAND_20_25" and 20.0 <= loss_off <= 25.0 and lots_off < lots
    # BTCUSD ($684/lot -> 0.03=$20.52): Off-NY fits cleanly inside [$20, $25]
    btc_inf = SimpleNamespace(volume_min=0.01, volume_max=40.0, volume_step=0.01, trade_contract_size=1.0, trade_tick_value=0.01, trade_tick_size=0.01)
    lots_b, loss_b, mode_b = compute_mt5_order_lots(mt5_mod=FakeMT5Profit(684.0), mt5_sym="BTCUSD", side="short", fill_px=44942.0, sl_px=45626.0, inf=btc_inf, session_mult=0.5)
    assert lots_b == 0.03 and mode_b == "BAND_20_25" and abs(loss_b - 20.52) < 0.05
    # XAGUSD ($2800/lot -> min lot 0.01=$28.00 > $25, <= $45): falls back to MIN_LOT_OVER_25
    xag_inf = SimpleNamespace(volume_min=0.01, volume_max=50.0, volume_step=0.01, trade_contract_size=5000.0, trade_tick_value=5.0, trade_tick_size=0.001)
    lots_s, loss_s, mode_s = compute_mt5_order_lots(mt5_mod=FakeMT5Profit(2800.0), mt5_sym="XAGUSD", side="short", fill_px=42.9, sl_px=43.46, inf=xag_inf, session_mult=1.0)
    assert lots_s == 0.01 and mode_s == "MIN_LOT_OVER_25" and abs(loss_s - 28.0) < 0.05
    # XAUUSD 2% SL ($7316/lot -> min lot 0.01=$73.16 > $45): vetoed honestly
    xau_inf = SimpleNamespace(volume_min=0.01, volume_max=50.0, volume_step=0.01, trade_contract_size=100.0, trade_tick_value=1.0, trade_tick_size=0.01)
    lots_g, loss_g, mode_g = compute_mt5_order_lots(mt5_mod=FakeMT5Profit(7316.0), mt5_sym="XAUUSD", side="short", fill_px=3658.0, sl_px=3731.0, inf=xau_inf, session_mult=1.0)
    assert lots_g == 0.0 and mode_g.startswith("MIN_LOT_OVER_CAP") and abs(loss_g - 73.16) < 0.05
    # Step too coarse: 0.01 lot=$15, 0.02 lot=$30 -> picks 0.01 (never breaches $25)
    lots_c, loss_c, mode_c = compute_mt5_order_lots(mt5_mod=FakeMT5Profit(1500.0), mt5_sym="BTCUSD", side="short", fill_px=60000.0, sl_px=61500.0, inf=btc_inf, session_mult=1.0)
    assert lots_c == 0.01 and mode_c == "MIN_LOT_UNDER_20" and abs(loss_c - 15.0) < 0.05


def test_mt5_spread_immune_bid_sl_short_long_and_intrabar_ticks(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from coinglass_live_3058.engine import evaluate_bid_touch

    # Unit checks on evaluate_bid_touch
    assert evaluate_bid_touch(True, 46490.0, 46540.0, 46500.0, 25.0, 20.0) is False  # Ask spike NEVER stops SHORT
    assert evaluate_bid_touch(True, 46500.0, 46525.0, 46500.0, 25.0, 20.0) is True   # Actual Bid hit stops SHORT
    assert evaluate_bid_touch(False, 99.8, 101.5, 100.0, 25.0, 0.1) is False         # Wide-spread spike NEVER stops LONG
    assert evaluate_bid_touch(False, 99.9, 100.05, 100.0, 25.0, 0.1) is True         # Normal-spread Bid hit stops LONG

    class FakeBidMT5:
        TRADE_ACTION_DEAL = 1
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_IOC = 1
        COPY_TICKS_ALL = 0

        def __init__(self, positions, ticks_by_sym, hist_ticks=None) -> None:
            self.positions = positions
            self.ticks_by_sym = ticks_by_sym
            self.hist_ticks = hist_ticks or {}
            self.deals: list[dict] = []

        def initialize(self) -> bool:
            return True

        def terminal_info(self):
            return SimpleNamespace(trade_allowed=True)

        def positions_get(self):
            return self.positions

        def symbol_info(self, sym: str):
            return SimpleNamespace(digits=2, point=0.01, filling_mode=2)

        def symbol_info_tick(self, sym: str):
            return self.ticks_by_sym[sym]

        def copy_ticks_from(self, sym: str, since_sec: int, count: int, flags: int):
            return self.hist_ticks.get(sym, [])

        def order_send(self, req: dict):
            self.deals.append(dict(req))
            return SimpleNamespace(retcode=10009, price=req["price"])

    st = CG3058Store(tmp_path / "cg_bidsl.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        now_i = 1797785000
        # SHORT BTC: entry 46000, logical SL 46500, cushioned server SL 46600
        st.open_trade(
            signal_key="M:BTC", sym="BTC", side="short", venue="MT5_GUI", mode="LIVE",
            entry_px=46000.0, sl_px=46500.0, tp_px=43000.0, risk_usd=18.0,
            venue_pos_id="701", server_sl=46600.0, entry_spread=20.0, entry_sp_bps=4.3,
            sl_armed_tick_msc=100000, opened_ts=now_i - 300,
        )
        p_btc = SimpleNamespace(ticket=701, symbol="BTCUSD", comment="CG3058_Z2", volume=0.02, profit=-10.0, time_msc=100000)

        # 1. Huge spread spike pushes ASK to 46540 (>46500) while BID is only 46490 (<46500) -> MUST NOT CLOSE!
        fm_sp = FakeBidMT5(
            [p_btc],
            {"BTCUSD": SimpleNamespace(bid=46490.0, ask=46540.0, time=now_i, time_msc=105000)},
            hist_ticks={"BTCUSD": [{"time_msc": 99000, "bid": 46550.0, "ask": 46570.0}]},  # pre-entry tick MUST be ignored
        )
        assert eng.monitor_mt5_logical_stops(mt5_override=fm_sp, now_ts=now_i) == []
        assert fm_sp.deals == []

        # 2. Intrabar actual BID tick after armed_msc hits 46502 -> MUST CLOSE via TRADE_ACTION_DEAL!
        fm_hit = FakeBidMT5(
            [p_btc],
            {"BTCUSD": SimpleNamespace(bid=46480.0, ask=46505.0, time=now_i + 1, time_msc=110000)},
            hist_ticks={"BTCUSD": [{"time_msc": 108000, "bid": 46502.0, "ask": 46522.0}]},
        )
        evs = eng.monitor_mt5_logical_stops(mt5_override=fm_hit, now_ts=now_i + 1)
        assert len(evs) == 1 and evs[0]["src"] == "INTRABAR_TICK"
        assert len(fm_hit.deals) == 1 and fm_hit.deals[0]["action"] == 1 and fm_hit.deals[0]["type"] == 0
        btc = [t for t in st.snapshot_tables()["trades"] if t["sym"] == "BTC"][0]
        assert btc["status"] == "CLOSED" and btc["exit_reason"] == "LOGICAL_SL_BID_INTRABAR_TICK_PROVISIONAL"
        assert eng.status_payload()["trail_status"]["sl_mode"] == "BID_LOGICAL+MARK_PRICE"
    finally:
        st.close()


def test_delta_leverage_endpoint_fix_liq_guard_and_history_pnl(tmp_path: Path) -> None:
    from coinglass_live_3058.engine import _lookup_delta_close_fill

    root = Path(__file__).resolve().parents[2]
    for rel in (
        "coinglass_live_3058/engine.py",
        "liquidation_terminal/engine/delta_z2_executor.py",
        "liquidation_terminal/engine/delta_pa_live_trader.py",
    ):
        txt = (root / rel).read_text(encoding="utf-8")
        assert '"/v2/orders/leverage"' not in txt, f"legacy broken leverage endpoint remains in {rel}"
        assert "/orders/leverage" in txt and "/v2/products/" in txt

    class FakeHistDelta:
        def request(self, method: str, path: str, query: str = "", body_obj=None):
            if path == "/v2/orders/history":
                return {
                    "success": True,
                    "result": [
                        {
                            "product_symbol": "LINKUSD", "state": "closed", "stop_order_type": "liquidation_order",
                            "average_fill_price": "7.962", "reduce_only": True,
                            "updated_at": "2026-12-20T17:27:09Z", "meta_data": {"net_pnl": "-0.1988"},
                        }
                    ],
                }
            if path == "/v2/positions/margined":
                return {
                    "success": True,
                    "result": [
                        {"product_id": 15001, "product_symbol": "BCHUSD", "size": -17, "mark_price": "185.4", "liquidation_price": "186.35", "unrealized_pnl": "0.0"}
                    ],
                }
            if path == "/v2/orders":
                return {
                    "success": True, "meta": {"after": None},
                    "result": [
                        {"id": 99, "product_id": 15001, "product_symbol": "BCHUSD", "side": "buy", "order_type": "market_order", "stop_order_type": "stop_loss_order", "stop_price": "189.0", "stop_trigger_method": "mark_price", "reduce_only": True, "state": "pending"}
                    ],
                }
            return {"success": False}

    px, rsn, pnl = _lookup_delta_close_fill(FakeHistDelta(), "LINKUSD", 1797775200)
    assert px == 7.962 and rsn == "LIQUIDATION" and abs(pnl - (-0.1988)) < 1e-6

    st = CG3058Store(tmp_path / "cg_liq.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        st.open_trade(signal_key="D:BCH", sym="BCH", side="short", venue="DELTA", mode="LIVE", entry_px=185.4, sl_px=189.0, tp_px=163.8, risk_usd=0.61, opened_ts=1797775200)
        st.open_trade(signal_key="D:LINK", sym="LINK", side="short", venue="DELTA", mode="LIVE", entry_px=7.917, sl_px=8.073, tp_px=6.983, risk_usd=0.62, opened_ts=1797775200)
        res = eng.sync_live_delta_trails(client_override=FakeHistDelta(), prod_map_override={"BCHUSD": {"tick_size": 0.1}}, now_ts=1797786000)
        assert res["ok"] is True and eng.status_payload()["trail_status"]["delta_liq_risk"] == ["BCHUSD"]
        by_sym = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert by_sym["LINK"]["status"] == "CLOSED" and by_sym["LINK"]["exit_reason"] == "LIQUIDATION" and abs(by_sym["LINK"]["exit_px"] - 7.962) < 1e-6
    finally:
        st.close()


def test_delta_l1_post_only_retry_and_mt5_clock_offset_xau_basis() -> None:
    from coinglass_live_3058.engine import _fetch_delta_l1_quotes

    class FakeTickerClient:
        def get_public(self, path: str):
            assert path == "/v2/tickers/XAUTUSD"
            return {"success": True, "result": {"quotes": {"best_bid": "3645.84", "best_ask": "3645.86"}}}

    bb, ba = _fetch_delta_l1_quotes(FakeTickerClient(), "XAUTUSD")
    assert bb == 3645.84 and ba == 3645.86

    eng_src = (Path(__file__).resolve().parents[1] / "engine.py").read_text(encoding="utf-8")
    assert "_detect_broker_clock_offset_sec(" in eng_src
    assert 'immediate_execution_post_only' in eng_src
    assert '0.006 * mt5_mid' in eng_src
    assert 'entry_px=float(plan["entry_px"])' in eng_src


def test_store_summary_ignores_limit_100(tmp_path: Path) -> None:
    """snapshot_tables() summary must aggregate ALL trades/signals via SQL, not LIMIT 100 / LIMIT 60."""
    st = CG3058Store(tmp_path / "cg_lim.db")
    try:
        # Insert 1 old OPEN trade older than 105 newer CLOSED trades
        st.open_trade(
            signal_key="OLD:BTC:1", sym="BTC", side="short", venue="DRY", mode="LIVE",
            entry_px=50000.0, sl_px=51000.0, tp_px=44000.0, risk_usd=18.50, opened_ts=1000,
        )
        for i in range(105):
            st.open_trade(
                signal_key=f"C:ETH:{i}", sym="ETH", side="short", venue="DRY", mode="DRY",
                entry_px=1500.0, sl_px=1550.0, tp_px=1200.0, risk_usd=15.0, opened_ts=2000 + i,
            )
            with st._lock:
                st._conn.execute(
                    "UPDATE trades SET status='CLOSED', exit_px=1450.0, exit_reason='TP', realized_r=1.0, realized_usd=15.0, closed_ts=? WHERE signal_key=?",
                    (3000 + i, f"C:ETH:{i}"),
                )
                st._conn.commit()
        for j in range(65):
            st.record_signal_if_new({
                "sym": "BTC", "side": "short", "confirm_bar_ts": 100000 + j * 1800,
                "entry_px": 50000.0, "sl_px": 51000.0, "tp_px": 44000.0,
            })
        snap = st.snapshot_tables()
        # Display lists stay bounded (trades LIMIT 100, signals LIMIT min(lim, 200))
        assert len(snap["trades"]) == 100 and len(snap["signals"]) == 65
        # Summary totals reflect FULL DB, including the old open trade #106 and all 105 closed trades
        sm = snap["summary"]
        assert sm["open_count"] == 1 and sm["live_open_count"] == 1
        assert abs(sm["live_open_risk_usd"] - 18.50) < 1e-6
        assert abs(sm["closed_r"] - 105.0) < 1e-6 and abs(sm["closed_usd"] - 1575.0) < 1e-6
        assert sm["signals_total"] == 65
    finally:
        st.close()


def test_server_favicon_and_h1_and_l3_ui(tmp_path: Path) -> None:
    st = CG3058Store(tmp_path / "cg_ui.db")
    eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng, st))
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/favicon.ico", timeout=5) as r:
            assert r.status == 204
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
            html = r.read().decode("utf-8")
        assert '<h1 class="brand">' in html
        assert "IOrW8ObS" in html and "L3 ${zL3}" in html and "const totZ = zTx + zVj + zL3;" in html
        assert "const escHtml =" in html
        assert "escHtml(l.message)" in html and "escHtml(a.narrative_reason" in html
        assert "escHtml(a.r0b_blocked)" in html and "escHtml(t.exit_reason" in html
        assert "bh.all36_maker" in html and "ec.all36_maker" in html
    finally:
        srv.shutdown()
        st.close()


def test_bz_basis_and_dry_only_guards(tmp_path: Path) -> None:
    from coinglass_live_3058.engine import mt5_basis_cap_and_sl_dist

    # BZ structural Brent cash-vs-perp offset (+3.1%) must be allowed under 4% cap with scaled SL distance
    max_b_bz, sl_bz = mt5_basis_cap_and_sl_dist("BZ", mt5_mid=90.35, cg_entry_px=87.66, cg_sl_dist=1.7532, atr=0.8)
    max_b_intc, sl_intc = mt5_basis_cap_and_sl_dist("INTC", mt5_mid=59.2, cg_entry_px=57.2, cg_sl_dist=1.14, atr=0.6)
    assert max_b_intc >= abs(59.2 - 57.2) and sl_intc > 1.14
    assert max_b_bz >= 0.04 * 90.35 - 1e-9
    assert abs(sl_bz - 1.7532 * (90.35 / 87.66)) < 1e-6
    # XAU uses 0.6% cap; ordinary asset uses 0.6 * ATR without scaling when offset <= 0.5%
    max_b_xau, _ = mt5_basis_cap_and_sl_dist("XAU", mt5_mid=3650.0, cg_entry_px=3645.0, cg_sl_dist=20.0, atr=10.0)
    assert abs(max_b_xau - 0.006 * 3650.0) < 1e-6
    max_b_eth, sl_eth = mt5_basis_cap_and_sl_dist("ETH", mt5_mid=1551.0, cg_entry_px=1550.0, cg_sl_dist=30.0, atr=12.0)
    assert abs(max_b_eth - 7.2) < 1e-6 and sl_eth == 30.0

    # Explicit delta_sym=None must remain None (MT5-only CL/BZ), and dry_only=True blocks both venues
    bs = {
        "all36_syms": ["CL", "TQQQ"],
        "tx16_syms": [], "vj16_syms": [], "l3_syms": ["CL", "TQQQ"],
        "per_asset": [
            {"sym": "CL", "cg_pair": "Binance_CLUSDT", "delta_sym": None, "mt5_sym": "USOUSD"},
            {"sym": "TQQQ", "cg_pair": "Binance_TQQQUSDT", "delta_sym": "TQQQBUSD", "mt5_sym": "NDX100", "dry_only": True},
        ],
    }
    sp = tmp_path / "bs36.json"
    sp.write_text(json.dumps(bs), encoding="utf-8")
    st = CG3058Store(tmp_path / "cg_dry.db")
    try:
        st.set_kv("delta_exec_enabled", True)
        st.set_kv("mt5_exec_enabled", True)
        eng = CG3058Engine(st, summary_path=sp)
        by_s = {a["sym"]: a for a in eng.assets}
        assert by_s["CL"]["delta_sym"] is None and by_s["CL"]["mt5_sym"] == "USOUSD"
        assert by_s["TQQQ"]["dry_only"] is True
        called: list[str] = []
        eng._dispatch_delta = lambda *a, **kw: called.append("DELTA")  # type: ignore[method-assign]
        eng._dispatch_mt5_gui = lambda *a, **kw: called.append("MT5")  # type: ignore[method-assign]
        now_i = int(time.time())
        cfm = {
            "sym": "TQQQ", "side": "short", "confirm_bar_ts": now_i - 1800, "bars_ago_from_now": 0,
            "spike_bar_ts": now_i - 3600, "entry_px": 55.0, "sl_px": 56.0, "tp_px": 49.0,
            "short_z": 3.2, "short_modz": 4.1, "short_liq_usd": 50000.0, "cusum_up": 1.0,
        }
        ev = {"confirmed": cfm, "narrative": "SHORT", "narrative_stale": False}
        eng._maybe_dispatch_signal(ev, by_s["TQQQ"])
        assert called == []
        logs = [l["event_type"] for l in st.snapshot_tables()["logs"]]
        assert "DRY_ONLY_SKIP" in logs
    finally:
        st.close()


def test_mt5_trail_does_not_skip_ticks_on_algo_off(tmp_path: Path) -> None:
    """When AutoTrading is OFF or SLTP fails, sl_armed_tick_msc must NOT advance past unverified ticks."""
    from types import SimpleNamespace

    class FakeMT5Tick:
        TRADE_ACTION_SLTP = 6

        def __init__(self, trade_allowed: bool, retcode: int = 10009) -> None:
            self.trade_allowed = trade_allowed
            self.retcode = retcode

        def initialize(self) -> bool:
            return True

        def terminal_info(self):
            return SimpleNamespace(trade_allowed=self.trade_allowed)

        def positions_get(self, ticket: int | None = None):
            return [SimpleNamespace(ticket=801, symbol="EURUSD", comment="CG3058_Z2", sl=1.1060, tp=1.0700, price_current=1.0870, profit=6.5)]

        def orders_get(self):
            return []

        def symbol_info(self, sym: str):
            return SimpleNamespace(digits=4, point=0.0001, trade_stops_level=2)

        def symbol_info_tick(self, sym: str):
            return SimpleNamespace(bid=1.0869, ask=1.0870, time=1797780100, time_msc=555555)

        def order_send(self, req: dict):
            return SimpleNamespace(retcode=self.retcode)

    st = CG3058Store(tmp_path / "cg_msc.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        st.open_trade(
            signal_key="M:EUR:MSC", sym="EUR", side="short", venue="MT5_GUI", mode="LIVE",
            entry_px=1.1000, sl_px=1.1050, tp_px=1.0700, risk_usd=5.0,
            venue_pos_id="801", server_sl=1.1060, sl_armed_tick_msc=123456, opened_ts=1797779000,
        )
        eng.sync_live_mt5_trails(mt5_override=FakeMT5Tick(trade_allowed=False), now_ts=1797780100)
        row1 = st.get_open_live_trades(venue="MT5_GUI")[0]
        assert row1["trail_phase"] == "ALGO_OFF" and int(row1["sl_armed_tick_msc"]) == 123456
        eng.sync_live_mt5_trails(mt5_override=FakeMT5Tick(trade_allowed=True, retcode=10016), now_ts=1797780130)
        row2 = st.get_open_live_trades(venue="MT5_GUI")[0]
        assert int(row2["sl_armed_tick_msc"]) == 123456
    finally:
        st.close()


def test_ct_long_bounce_gate_be_lock_12h_timestop_and_summary_isolation(tmp_path: Path) -> None:
    from coinglass_live_3058.engine import CT_LONG_MAX_CONC, evaluate_ct_long_bounce, extract_btc_flush_ts
    from coinglass_live_3058.store import CT_LONG_MAX_HOLD_SEC

    # 1. BTC flush detector + VWAP -2.0SD + BTC-flush gate
    bos_ts = 1797696000
    base = bos_ts - 318 * 1800
    cs_l = []
    for i in range(319):
        t = base + i * 1800
        if i == 317:
            # Deep dump wick below Day VWAP - 2.0 SD (VWAP~100, SD~1.5 -> -2SD~97.0; low=94.0, close=98.2 < VWAP)
            cs_l.append({"time": t, "open": 100.0, "high": 100.0, "low": 94.0, "close": 98.2, "qvol": 5e6, "short_liq": 100.0, "long_liq": 950000.0})
        elif i == 318:
            # BOS close above spike high (100.0)
            cs_l.append({"time": t, "open": 98.2, "high": 101.0, "low": 98.0, "close": 100.6, "qvol": 2.5e6, "short_liq": 100.0, "long_liq": 1000.0})
        else:
            px_v = 101.5 if i % 2 == 0 else 98.5
            cs_l.append({"time": t, "open": px_v, "high": px_v + 0.5, "low": px_v - 0.5, "close": px_v, "qvol": 1e6 + (i % 5) * 1.5e5, "short_liq": 2000.0, "long_liq": 4000.0 + (i % 7) * 400.0})
    h4_ts = [base + i * 1800 for i in range(319)]
    # Without BTC flush -> MUST NOT fire
    r_no_btc = evaluate_ct_long_bounce("ETH", cs_l, h4_ts, [120.0] * 319, set(), now_ts=bos_ts + 1850)
    assert r_no_btc["ct_confirmed"] is None and r_no_btc["ct_watch"] is None
    # With BTC flush at spike bar -> MUST confirm TP=2.0R LONG
    btc_fl = extract_btc_flush_ts(cs_l, now_ts=bos_ts + 1850)
    assert (base + 317 * 1800) in btc_fl
    r_ok = evaluate_ct_long_bounce("ETH", cs_l, h4_ts, [120.0] * 319, btc_fl, now_ts=bos_ts + 1850)
    c = r_ok["ct_confirmed"]
    assert c is not None and c["side"] == "long" and c["cfm_bars"] == 1 and abs((c["tp_px"] - c["entry_px"]) / (c["entry_px"] - c["sl_px"]) - 2.0) < 1e-6

    # 1b. Factor-twin dedup in CT_LONG_DRY (XAU open blocks PAXG, does NOT block BTC)
    st_tw = CG3058Store(tmp_path / "cg_ct_twin.db")
    try:
        eng_tw = CG3058Engine(st_tw, summary_path=tmp_path / "none_tw.json")
        now_t = int(time.time())
        eng_tw._maybe_dispatch_ct_long({"ct_confirmed": {**c, "sym": "XAU", "confirm_bar_ts": now_t - 1800, "bars_ago_from_now": 0}}, {"sym": "XAU"})
        eng_tw._maybe_dispatch_ct_long({"ct_confirmed": {**c, "sym": "PAXG", "confirm_bar_ts": now_t - 1800, "bars_ago_from_now": 0}}, {"sym": "PAXG"})
        eng_tw._maybe_dispatch_ct_long({"ct_confirmed": {**c, "sym": "BTC", "confirm_bar_ts": now_t - 1800, "bars_ago_from_now": 0}}, {"sym": "BTC"})
        open_syms = sorted(t["sym"] for t in st_tw.snapshot_tables()["trades"] if t["status"] == "OPEN" and t["venue"] == "CT_LONG_DRY")
        assert open_syms == ["BTC", "XAU"], f"Expected ['BTC', 'XAU'], got {open_syms}"
        ev_types = [e["event_type"] for e in st_tw.snapshot_tables()["logs"]]
        assert "CT_LONG_TWIN_SKIP" in ev_types
    finally:
        st_tw.close()

    # 2. Store BE@+1.0R -> +0.05R, 12h time-stop, summary isolation, max_conc=3 cap, fail-closed default
    st = CG3058Store(tmp_path / "cg_ct.db")
    try:
        assert st.get_kv("ct_long_exec_enabled") is False
        st.open_trade(signal_key="ETH:short:1", sym="ETH", side="short", venue="DRY", mode="DRY", entry_px=1500.0, sl_px=1550.0, tp_px=1200.0, risk_usd=15.0, opened_ts=1000)
        st.open_trade(signal_key="CT_LONG:ADA:long:1", sym="ADA", side="long", venue="CT_LONG_DRY", mode="DRY", entry_px=100.0, sl_px=90.0, tp_px=120.0, risk_usd=7.50, opened_ts=1000)
        st.open_trade(signal_key="CT_LONG:SOL:long:2", sym="SOL", side="long", venue="CT_LONG_DRY", mode="DRY", entry_px=100.0, sl_px=90.0, tp_px=120.0, risk_usd=7.50, opened_ts=1000)
        st.open_trade(signal_key="CT_LONG:XRP:long:3", sym="XRP", side="long", venue="CT_LONG_DRY", mode="DRY", entry_px=100.0, sl_px=90.0, tp_px=120.0, risk_usd=7.50, opened_ts=1000)
        assert st.count_open_ct_long() == CT_LONG_MAX_CONC
        # Champion C summary MUST isolate CT_LONG_DRY completely
        sm0 = st.snapshot_tables()["summary"]
        assert sm0["open_count"] == 1 and sm0["dry_open_count"] == 1 and sm0["ct_long_open_count"] == 3
        # +1.05R locks SL to +0.05R = 100.5 on ADA
        st.update_open_trades_step3({"ADA": {"high": 110.5, "low": 100.0, "close": 108.0}}, now_ts=2000)
        ada = [t for t in st.snapshot_tables()["trades"] if t["sym"] == "ADA"][0]
        assert ada["status"] == "OPEN" and abs(ada["sl_cur"] - 100.5) < 1e-6 and ada["trail_phase"] == "LOCK_0.05R"
        # 12h time-stop closes SOL at close price with exit_reason=CT_TIME_12H
        st.update_open_trades_step3({"SOL": {"high": 106.0, "low": 99.0, "close": 104.0}}, now_ts=1000 + CT_LONG_MAX_HOLD_SEC + 5)
        sol = [t for t in st.snapshot_tables()["trades"] if t["sym"] == "SOL"][0]
        assert sol["status"] == "CLOSED" and sol["exit_reason"] == "CT_TIME_12H" and abs(sol["realized_r"] - 0.4) < 1e-6
        # Verify engine cap + never calls Delta/MT5 when dispatching CT long
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        dispatched: list[str] = []
        eng._dispatch_delta = lambda *a, **kw: dispatched.append("D")  # type: ignore[method-assign]
        eng._dispatch_mt5_gui = lambda *a, **kw: dispatched.append("M")  # type: ignore[method-assign]
        now_i = int(time.time())
        eng._maybe_dispatch_ct_long({"ct_confirmed": {**c, "sym": "LINK", "confirm_bar_ts": now_i - 1800, "bars_ago_from_now": 0}}, {"sym": "LINK"})
        assert dispatched == []
        # Test /api/toggle accepts ct_long with confirm=true
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng, st))
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/toggle", data=json.dumps({"venue": "ct_long", "enabled": True}).encode(), headers={"Content-Type": "application/json"}, method="POST")
            with pytest.raises(urllib.error.HTTPError) as ei:
                urllib.request.urlopen(req, timeout=5)
            assert ei.value.code == 400
            req2 = urllib.request.Request(f"http://127.0.0.1:{port}/api/toggle", data=json.dumps({"venue": "ct_long", "enabled": True, "confirm": True}).encode(), headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req2, timeout=5) as r:
                assert json.loads(r.read().decode("utf-8"))["enabled"] is True
        finally:
            srv.shutdown()
    finally:
        st.close()


def test_delta_err_formatting_remaining_risk_tp_label_and_fast_endpoints(tmp_path: Path) -> None:
    from coinglass_live_3058.engine import _fmt_delta_err, _lookup_delta_close_fill

    # 1. _fmt_delta_err extracts HTTP status + code + client_ip cleanly
    msg = _fmt_delta_err({"success": False, "status": 401, "error": {"error": {"code": "ip_not_whitelisted_for_api_key", "context": {"client_ip": "116.50.84.118"}}}})
    assert "401" in msg and "ip_not_whitelisted_for_api_key" in msg and "116.50.84.118" in msg

    # 2. Profitable stop_loss_order exit classifies as TRAIL_LOCK (not SL_HIT)
    class FakeHistClient:
        def request(self, m: str, p: str, query: str = "") -> dict:
            return {"success": True, "result": [
                {"product_symbol": "TAOUSD", "state": "closed", "stop_order_type": "stop_loss_order", "reduce_only": True, "average_fill_price": "168.0", "meta_data": {"net_pnl": "0.80"}}
            ]}

    px, rsn, pnl = _lookup_delta_close_fill(FakeHistClient(), "TAOUSD", 100)
    assert px == 168.0 and rsn == "TRAIL_LOCK" and pnl == 0.80

    # 3. Dynamic TP label (3R vs 6R), live_remaining_risk_usd, indexes, and lightweight query helpers
    st = CG3058Store(tmp_path / "fast.db")
    try:
        st.open_trade(signal_key="ETH:short:tp3", sym="ETH", side="short", venue="DRY", mode="DRY", entry_px=1500.0, sl_px=1550.0, tp_px=1350.0, risk_usd=15.0)
        st.update_open_trades_step3({"ETH": {"high": 1490.0, "low": 1340.0, "close": 1350.0}})
        eth_c = st.snapshot_signals_trades()["trades"][0]
        assert eth_c["status"] == "CLOSED" and eth_c["exit_reason"] == "TP_3R_HIT"

        # Locked profitable LIVE short contributes $0 remaining downside; INITIAL contributes full risk_usd
        st.open_trade(signal_key="DELTA:ADA:1", sym="ADA", side="short", venue="DELTA", mode="LIVE", entry_px=0.130, sl_px=0.135, tp_px=0.100, risk_usd=0.60, trail_phase="LOCK_1.50R")
        st.update_live_trade_state(2, sl_cur=0.1225)
        st.open_trade(signal_key="DELTA:INJ:1", sym="INJ", side="short", venue="DELTA", mode="LIVE", entry_px=5.00, sl_px=5.10, tp_px=4.40, risk_usd=0.30, trail_phase="INITIAL")
        sm = st.snapshot_summary()
        assert abs(sm["live_open_risk_usd"] - 0.90) < 1e-6
        assert abs(sm["live_remaining_risk_usd"] - 0.30) < 1e-6
        assert sm["live_trailed_count"] == 1
        st.log("TEST_EVT", "hello")
        assert len(st.recent_logs(10)) == 1 and st.recent_logs(10)[0]["event_type"] == "TEST_EVT"
    finally:
        st.close()


def test_weekly_fib_shadow_tag_strictly_causal() -> None:
    from coinglass_live_3058.engine import _compute_weekly_fib_levels, _nearest_wfib_tag
    t0 = 1797206400  # 2026-12-14T00:00:00Z (Monday)
    cs = [{"time": t0 + k * 1800, "high": 110.0, "low": 90.0, "close": 100.0} for k in range(30)]
    lv = _compute_weekly_fib_levels(cs, t0 + 7 * 86400)
    assert lv is not None and abs(lv["P"] - 100.0) < 1e-9 and abs(lv["R1"] - 107.64) < 1e-6 and abs(lv["S1"] - 92.36) < 1e-6
    lbl, px, d_atr = _nearest_wfib_tag(lv, high=101.0, close=99.5, atr=2.0)
    assert lbl == "REJ:P" and px == 100.0 and d_atr is not None and d_atr >= 0.0


def test_delta_basis_anchor_and_cap() -> None:
    from coinglass_live_3058.engine import delta_basis_cap_pct
    from liquidation_terminal.engine import delta_z2_executor as dz2

    prod_xau = {"id": 131253, "contract_value": 0.001, "tick_size": 0.01, "initial_margin": 5.0}
    sig_xau = {"side": "short", "confirmClose": 3609.46, "sl": 3633.81, "atr": 12.17, "confirmedAt": 1797953400}

    # Exact XAUTUSD vs XAUUSDT basis (-0.51%): anchors to Delta best_ask (3591.08), NOT Binance 3609.46!
    cap_xau = delta_basis_cap_pct("XAU", 3609.46, 12.17)
    assert abs(cap_xau - 0.015) < 1e-9
    plan, rsn = dz2.compute_order_plan(
        base_sym="XAU", delta_sym="XAUTUSD", signal=sig_xau, prod=prod_xau,
        equity_usd=36.0, free_margin_usd=20.0, order_mode="maker",
        best_bid=3591.05, best_ask=3591.08, target_risk_usd=0.82, max_risk_usd=0.82,
        max_equity_pct=0.03, tp_r=6.0, anchor_to_venue=True, max_basis_pct=cap_xau,
    )
    assert rsn == "OK" and plan is not None
    assert float(plan["payload"]["limit_price"]) == 3591.08
    assert plan["payload"]["post_only"] is True
    exp_dist = abs(3609.46 - 3633.81) * (3591.08 / 3609.46)
    assert abs((plan["sl_px"] - 3591.08) - exp_dist) < 0.02
    assert abs((3591.08 - plan["tp_px"]) - 6.0 * exp_dist) < 0.05

    # Missing L1 quotes fail closed when anchor_to_venue=True
    p_miss, r_miss = dz2.compute_order_plan(
        base_sym="XAU", delta_sym="XAUTUSD", signal=sig_xau, prod=prod_xau,
        equity_usd=36.0, free_margin_usd=20.0, order_mode="maker",
        best_bid=None, best_ask=None, target_risk_usd=0.82, max_risk_usd=0.82,
        max_equity_pct=0.03, tp_r=6.0, anchor_to_venue=True, max_basis_pct=cap_xau,
    )
    assert p_miss is None and r_miss == "DELTA_QUOTE_MISSING"

    # Wild/broken feed (>1.5% XAU basis) vetoed cleanly
    p_bad, r_bad = dz2.compute_order_plan(
        base_sym="XAU", delta_sym="XAUTUSD", signal=sig_xau, prod=prod_xau,
        equity_usd=36.0, free_margin_usd=20.0, order_mode="maker",
        best_bid=3400.0, best_ask=3400.1, target_risk_usd=0.82, max_risk_usd=0.82,
        max_equity_pct=0.03, tp_r=6.0, anchor_to_venue=True, max_basis_pct=cap_xau,
    )
    assert p_bad is None and r_bad.startswith("DELTA_BASIS_REJECT")


def test_delta_limit_repeg_expire_and_fill_sync(tmp_path: Path) -> None:
    class FakeRepegDelta:
        def __init__(self, bb: float, ba: float, *, pos_fill: dict | None = None) -> None:
            self.bb, self.ba = bb, ba
            self.pos_fill = pos_fill
            self.deleted: list[dict] = []
            self.posted: list[dict] = []
            self.open_ord = {
                "id": 9001, "product_id": 131253, "product_symbol": "XAUTUSD",
                "size": 31, "unfilled_size": 31, "state": "open", "reduce_only": False,
                "limit_price": "3593.00", "side": "sell",
            }

        def get_public(self, path: str) -> dict:
            return {"success": True, "result": {"quotes": {"best_bid": str(self.bb), "best_ask": str(self.ba)}}}

        def request(self, method: str, path: str, query: str = "", body_obj: dict | None = None) -> dict:
            if method == "GET" and path == "/v2/positions/margined":
                return {"success": True, "result": ([self.pos_fill] if self.pos_fill else [])}
            if method == "GET" and path == "/v2/orders":
                if self.pos_fill:
                    return {"success": True, "result": [
                        {"id": 9101, "product_id": 131253, "product_symbol": "XAUTUSD", "state": "open", "reduce_only": True, "stop_order_type": "stop_loss_order", "side": "buy", "stop_price": "3615.00", "stop_trigger_method": "mark_price"},
                        {"id": 9102, "product_id": 131253, "product_symbol": "XAUTUSD", "state": "open", "reduce_only": True, "stop_order_type": "take_profit_order", "side": "buy", "stop_price": "3446.00", "stop_trigger_method": "mark_price"},
                    ], "meta": {"after": None}}
                return {"success": True, "result": [self.open_ord], "meta": {"after": None}}
            if method == "DELETE" and path == "/v2/orders":
                self.deleted.append(dict(body_obj or {}))
                return {"success": True, "result": {"unfilled_size": 31}}
            if method == "POST" and path == "/v2/orders":
                self.posted.append(dict(body_obj or {}))
                return {"success": True, "result": {"id": 9002}}
            return {"success": False}

    st = CG3058Store(tmp_path / "cg_repeg.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        st.set_kv("delta_exec_enabled", True)
        st.set_kv("ray_day_exec_enabled", True)
        now_i = int(time.time())
        # 1. Repeg inside 180s when L1 moves -2.00 (~0.08R <= 0.35R)
        st.open_trade(signal_key="DELTA:RAY1D:XAU:short:1", sym="XAU", side="short", venue="DELTA", mode="LIVE",
                      entry_px=3593.00, sl_px=3617.00, tp_px=3449.00, risk_usd=0.74, opened_ts=now_i - 60,
                      venue_pos_id="131253:XAUTUSD", sl_order_id="9001", trail_phase="LIMIT_OPEN")
        fc = FakeRepegDelta(bb=3590.95, ba=3591.00)
        eng.sync_live_delta_trails(client_override=fc, prod_map_override={"XAUTUSD": {"tick_size": 0.01}}, now_ts=now_i)
        assert fc.deleted == [{"id": 9001, "product_id": 131253}]
        assert len(fc.posted) == 1 and fc.posted[0]["limit_price"] == "3591.00" and fc.posted[0]["post_only"] is True
        assert fc.posted[0]["bracket_stop_loss_price"] == "3615.00" and fc.posted[0]["bracket_take_profit_price"] == "3447.00"
        t1 = st.snapshot_tables()["trades"][0]
        assert t1["entry_px"] == 3591.00 and t1["sl_orig"] == 3615.00 and t1["sl_order_id"] == "9002"

        # 2. Fill sync updates exact DB entry_px
        fc_fill = FakeRepegDelta(bb=3590.95, ba=3591.00, pos_fill={
            "product_id": 131253, "product_symbol": "XAUTUSD", "size": -31, "entry_price": "3591.25", "mark_price": "3590.50", "unrealized_pnl": "0.02",
        })
        eng.sync_live_delta_trails(client_override=fc_fill, prod_map_override={"XAUTUSD": {"tick_size": 0.01}}, now_ts=now_i + 15)
        t2 = st.snapshot_tables()["trades"][0]
        assert abs(t2["entry_px"] - 3591.25) < 1e-6 and t2["trail_phase"] == "INITIAL"

        # 3. Stale LIMIT_OPEN >= 1800s auto-cancels and unlocks DB row
        st.open_trade(signal_key="D:XAU:2", sym="XAU", side="short", venue="DELTA", mode="LIVE",
                      entry_px=3593.00, sl_px=3617.00, tp_px=3449.00, risk_usd=0.74, opened_ts=now_i - 1900,
                      venue_pos_id="131253:XAUTUSD", sl_order_id="9001", trail_phase="LIMIT_OPEN")
        with st._lock:
            st._conn.execute("UPDATE trades SET status='CLOSED' WHERE signal_key='D:XAU:1'")
            st._conn.commit()
        fc_exp = FakeRepegDelta(bb=3560.0, ba=3560.1)
        r_exp = eng.sync_live_delta_trails(client_override=fc_exp, prod_map_override={"XAUTUSD": {"tick_size": 0.01}}, now_ts=now_i)
        assert fc_exp.deleted == [{"id": 9001, "product_id": 131253}] and r_exp["closed"] == 1
        t3 = [x for x in st.snapshot_tables()["trades"] if x["signal_key"] == "D:XAU:2"][0]
        assert t3["status"] == "CLOSED" and t3["exit_reason"] == "LIMIT_EXPIRED"
    finally:
        st.close()


def test_transient_retry_queue_bars_ago_1_and_mt5_basis_caps(tmp_path: Path) -> None:
    from coinglass_live_3058.engine import mt5_basis_cap_and_sl_dist

    # 1. GOOGL (2.5%) and CL (1.5%) structural basis caps prevent false MT5_VETO_BASIS
    g_cap, g_sl = mt5_basis_cap_and_sl_dist("GOOGL", 284.3, 288.6, 2.0, 1.35)
    assert abs(284.3 - 288.6) <= g_cap and g_sl < 2.0
    cl_cap, _ = mt5_basis_cap_and_sl_dist("CL", 84.88, 84.58, 0.9, 0.45)
    assert abs(84.88 - 84.58) <= cl_cap

    # 2. _maybe_dispatch_signal accepts bars_ago_from_now==1 (recovers bar missed across DNS/restart)
    st = CG3058Store(tmp_path / "cg_retry.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        eng._caches.clear()
        now_i = int(time.time())
        bar_ts = now_i - 2000  # closed 200s ago (<= 2400s fresh)
        ev = {
            "narrative": "SHORT", "narrative_stale": False,
            "confirmed": {
                "sym": "BTC", "side": "short", "confirm_bar_ts": bar_ts, "spike_bar_ts": bar_ts - 1800,
                "entry_px": 45000.0, "sl_px": 45600.0, "tp_px": 41400.0, "atr": 300.0,
                "short_z": 2.0, "short_modz": 3.5, "short_liq_usd": 5e6, "cusum_up": 1.0,
                "session_mult": 1.0, "tp_r": 6.0, "bars_ago_from_now": 1,
            },
        }
        eng._maybe_dispatch_signal(ev, {"sym": "BTC", "delta_sym": None, "mt5_sym": None, "dry_only": True})
        assert len(st.snapshot_tables()["trades"]) == 1

        # 3. Transient retry queue stores and expires cleanly (>10m past bar close)
        eng._queue_retry("DELTA", "BTC:short:1", "BTC", "BTCUSD", ev["confirmed"], "pos_readback:timeout")
        assert "DELTA:BTC:short:1" in eng._pending_retries
        eng._pending_retries["DELTA:BTC:short:1"]["next_ts"] = now_i - 1
        eng._pending_retries["DELTA:BTC:short:1"]["cfm"]["confirm_bar_ts"] = now_i - 3000
        assert eng._flush_pending_retries(now_ts=now_i) == 0
        assert "DELTA:BTC:short:1" not in eng._pending_retries
    finally:
        st.close()


def test_delta_ipv4_preference() -> None:
    from liquidation_terminal.engine import delta_z2_executor as dz2
    d_mod = dz2.load_delta_pa_helpers()
    assert hasattr(d_mod, "_delta_ipv4_getaddrinfo")
    assert d_mod.socket.getaddrinfo is d_mod._delta_ipv4_getaddrinfo


def test_factor_twin_guard_signal_rank_and_snapshot(tmp_path: Path) -> None:
    from coinglass_live_3058.engine import factor_twin_siblings, signal_rank_score

    assert factor_twin_siblings("XAU") == ("PAXG", "XAUT")
    assert factor_twin_siblings("PAXG") == ("XAU", "XAUT")
    assert factor_twin_siblings("XAUT") == ("XAU", "PAXG")
    assert factor_twin_siblings("CL") == ("BZ",)
    assert factor_twin_siblings("BTC") == ()

    # Ranking uses pure Z * max(0.5, VolZ) so collapsed ModZ dust cannot outrank stronger Z (e.g. DOT Z=3.89 vs XAU Z=3.50)
    s_hi = signal_rank_score({"short_z": 3.89, "short_modz": 15.53, "cusum_up": 1.2}, {"vol_z": 1.4})
    s_lo = signal_rank_score({"short_z": 3.50, "short_modz": 33.88, "cusum_up": 2.5}, {"vol_z": 1.33})
    assert s_hi > s_lo

    st = CG3058Store(tmp_path / "cg_twin.db")
    try:
        st.set_kv("delta_exec_enabled", True)
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        st.open_trade(
            signal_key="DELTA:XAU:1", sym="XAU", side="short", venue="DELTA", mode="LIVE",
            entry_px=3583.5, sl_px=3607.7, tp_px=3438.3, risk_usd=0.77,
        )
        assert eng._has_open_factor_twin("PAXG", "DELTA") == "XAU"
        assert eng._has_open_factor_twin("BTC", "DELTA") is None
        eng._dispatch_delta("PAXG:short:1", "PAXG", "PAXGUSD", {"side": "short", "entry_px": 3575.0, "sl_px": 3600.0, "atr": 12.0, "confirm_bar_ts": 1797955200})
        assert any(e["event_type"] == "DELTA_TWIN_SKIP" for e in st.recent_logs(5))
    finally:
        st.close()


def test_mt5_free_margin_mode_bypasses_1pct_cap_with_audit_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When mt5_enforce_equity_cap=False (operator directive), MT5 punches on free margin and logs MT5_CAP_BYPASSED."""
    import sys
    import types
    from types import SimpleNamespace

    placed: list[dict] = []

    class FakeMT5:
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1

        def initialize(self) -> bool:
            return True

        def account_info(self):
            return SimpleNamespace(login=12345, equity=4700.0, margin_free=4500.0)

        def symbol_info(self, sym: str):
            return SimpleNamespace(digits=2, point=0.01, trade_tick_size=0.01, volume_min=0.01, volume_max=100.0, volume_step=0.01)

        def symbol_info_tick(self, sym: str):
            return SimpleNamespace(bid=45000.0, ask=45005.0, time=int(time.time()), time_msc=int(time.time() * 1000))

        def order_calc_profit(self, ot: int, sym: str, lots: float, px1: float, px2: float) -> float:
            return -abs(px1 - px2) * lots

        def order_calc_margin(self, ot: int, sym: str, lots: float, px: float) -> float:
            return 200.0

        def positions_get(self):
            # Existing manual position with $30 SL risk -> +$22 new > $47 (1% cap)
            return [SimpleNamespace(ticket=111, symbol="XAUUSD", type=1, price_open=3600.0, sl=3630.0, volume=1.0)]

        def orders_get(self):
            return []

    fake_gui = types.ModuleType("liquidation_terminal.engine.mt5_gui_executor")

    def _fake_place(**kw):
        placed.append(kw)
        return SimpleNamespace(retcode=10009, comment="GUI_F9", position=999, order=999)

    fake_gui.place_market_order_via_gui = _fake_place  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "MetaTrader5", FakeMT5())
    monkeypatch.setitem(sys.modules, "liquidation_terminal.engine.mt5_gui_executor", fake_gui)

    st = CG3058Store(tmp_path / "cg_fm.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        eng._mt5_clock_off_sec = 0
        eng._mt5_clock_ts = int(time.time())
        cfm = {"side": "short", "entry_px": 45002.0, "sl_px": 45550.0, "tp_r": 6.0, "atr": 250.0, "session_mult": 1.0}
        # Default True -> blocked by 1% cap
        eng._dispatch_mt5_gui("BTC:short:1", "BTC", "BTCUSD", cfm)
        assert len(placed) == 0
        assert any(e["event_type"] == "MT5_VETO_CAP" for e in st.recent_logs(10))
        # Operator override False -> free margin OK -> punches & logs MT5_CAP_BYPASSED
        st.set_kv("mt5_enforce_equity_cap", False)
        eng._dispatch_mt5_gui("BTC:short:2", "BTC", "BTCUSD", cfm)
        assert len(placed) == 1
        logs = [e["event_type"] for e in st.recent_logs(10)]
        assert "MT5_CAP_BYPASSED" in logs and "MT5_GUI_ORDER" in logs
    finally:
        st.close()


def test_chand_pre_rungs_btc_sqz_veto_and_spk_vz_sizing(tmp_path: Path) -> None:
    """Verify CUT_-0.50R @ 1.50R, LOCK_0.05R @ 1.75R, CHAND @ 2.0R, BTC_SQZ_VETO, and SPK_VZ sizing."""
    from coinglass_live_3058.store import compute_chand_trail

    # 1. Pre-Chandelier guard progression (SHORT: entry=100, sl=110, risk=10, atr=3)
    sl0, mr0, ph0, imp0 = compute_chand_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=110.0, fav_px=86.0, atr=3.0, cur_px=88.0)
    assert (sl0, ph0, imp0) == (110.0, "INITIAL", False) and abs(mr0 - 1.4) < 1e-9

    sl1, mr1, ph1, imp1 = compute_chand_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=110.0, fav_px=84.5, atr=3.0, cur_px=87.0)
    assert imp1 is True and abs(sl1 - 105.0) < 1e-9 and ph1 == "CUT_-0.50R"

    sl2, mr2, ph2, imp2 = compute_chand_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=105.0, fav_px=82.0, atr=3.0, cur_px=86.0)
    assert imp2 is True and abs(sl2 - 99.5) < 1e-9 and ph2 == "LOCK_0.05R"

    # Never widens SL on smaller max_r_seen
    sl2b, _, ph2b, imp2b = compute_chand_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=99.5, fav_px=84.0, atr=3.0, max_r_seen=1.80, cur_px=86.0)
    assert imp2b is False and abs(sl2b - 99.5) < 1e-9 and ph2b == "LOCK_0.05R"

    # Full CHAND kicks in at 2.0R (floor +0.35R = 96.5)
    sl3, _, ph3, imp3 = compute_chand_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=99.5, fav_px=79.5, atr=3.0, max_r_seen=1.80, cur_px=82.0)
    assert imp3 is True and sl3 <= 96.5 + 1e-9 and ph3.startswith("LOCK_")

    # 2. BTC macro-squeeze veto (+1.0% BTC bar > +0.8%) blocks alt short dispatch
    st = CG3058Store(tmp_path / "cg_sqz.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        eng._caches.clear()
        now_i = int(time.time())
        t0 = now_i - 3600
        t1 = now_i - 1800
        eng._caches["BTC"] = {"candles": [{"time": t0, "close": 45000.0}, {"time": t1, "close": 45450.0}]}
        assert abs(eng._btc_last_closed_ret30_pct(t1) - 1.0) < 1e-6
        cfm = {
            "sym": "ETH", "side": "short", "confirm_bar_ts": t1, "bars_ago_from_now": 0,
            "spike_bar_ts": t0, "entry_px": 1500.0, "sl_px": 1530.0, "tp_px": 1320.0,
            "short_z": 3.5, "short_modz": 5.0, "short_liq_usd": 100000.0, "cusum_up": 1.0,
            "spike_vz": 1.8, "session_mult": 1.0,
        }
        eng._maybe_dispatch_signal({"confirmed": cfm, "narrative": "SHORT", "narrative_stale": False}, {"sym": "ETH", "delta_sym": "ETHUSD", "mt5_sym": "ETHUSD"})
        assert any(e["event_type"] == "BTC_SQZ_VETO" for e in st.recent_logs(5))
        assert st.snapshot_tables()["summary"]["open_count"] == 0

        # Calm BTC (+0.2%) allows dispatch & applies 1.25x DRY sizing on spike_vz=1.8 >= 1.5;
        # bos_bars==1 triggers SOFT3 BOS_1B (0.5x -> $9.38); bos_bars>=2 gets full $18.75.
        eng._caches["BTC"] = {"candles": [{"time": t0, "close": 45000.0}, {"time": t1, "close": 45090.0}]}
        cfm2 = {**cfm, "sym": "SOL"}
        eng._maybe_dispatch_signal({"confirmed": cfm2, "narrative": "SHORT", "narrative_stale": False}, {"sym": "SOL", "delta_sym": None, "mt5_sym": None})
        tr = st.snapshot_tables()["trades"][0]
        assert abs(tr["risk_usd"] - 9.38) < 1e-6 and tr["size_mult"] == 0.5 and tr["filter_tags"] == "BOS_1B"

        cfm3 = {**cfm, "sym": "ADA", "spike_bar_ts": t0 - 1800}
        eng._maybe_dispatch_signal({"confirmed": cfm3, "narrative": "SHORT", "narrative_stale": False}, {"sym": "ADA", "delta_sym": None, "mt5_sym": None})
        tr3 = [x for x in st.snapshot_tables()["trades"] if x["sym"] == "ADA"][0]
        assert abs(tr3["risk_usd"] - 18.75) < 1e-6 and tr3["size_mult"] == 1.0 and tr3["filter_tags"] is None  # 15.0 * 1.0 * 1.25
    finally:
        st.close()


def test_enforce_risk_caps_false_allows_min_unit_over_cap_on_delta_and_mt5() -> None:
    """When allow_min_over_risk / allow_min_lot_over_cap is True, min unit executes if free margin covers collateral."""
    from types import SimpleNamespace
    from coinglass_live_3058.engine import compute_mt5_order_lots
    from liquidation_terminal.engine import delta_z2_executor as dz2

    d_mod = dz2.load_delta_pa_helpers()
    # Delta BTC wide SL: 1ct risk = $2.15 > $0.71 budget
    cts_blk, rsn_blk = d_mod.compute_safe_contracts(
        equity_usd=35.0, free_margin_usd=10.0, entry_px=47584.0, sl_dist=2130.7,
        contract_value=0.001, initial_margin_pct=10.0, risk_pct=3.0, max_risk_usd=0.71,
        max_margin_usd=28.0, stress_bps=5.0, max_risk_pct=3.0, allow_min_over_risk=False,
    )
    assert cts_blk == 0 and "exceeds budget" in rsn_blk

    cts_ok, rsn_ok = d_mod.compute_safe_contracts(
        equity_usd=35.0, free_margin_usd=10.0, entry_px=47584.0, sl_dist=2130.7,
        contract_value=0.001, initial_margin_pct=10.0, risk_pct=3.0, max_risk_usd=0.71,
        max_margin_usd=28.0, stress_bps=5.0, max_risk_pct=3.0, allow_min_over_risk=True,
    )
    assert cts_ok == 1 and rsn_ok.startswith("min_ct_over_risk")

    # Still blocks physically if free margin cannot even cover 1 contract margin (~$4.76)
    cts_fm, rsn_fm = d_mod.compute_safe_contracts(
        equity_usd=35.0, free_margin_usd=1.0, entry_px=47584.0, sl_dist=2130.7,
        contract_value=0.001, initial_margin_pct=10.0, risk_pct=3.0, max_risk_usd=0.71,
        max_margin_usd=28.0, stress_bps=5.0, max_risk_pct=3.0, allow_min_over_risk=True,
    )
    assert cts_fm == 0 and "insufficient_free_margin" in rsn_fm

    # MT5 XAU min lot loss=$73.16 > $45 hard cap
    class FakeMT5:
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1

        def order_calc_profit(self, ot: int, sym: str, lots: float, px1: float, px2: float) -> float:
            return -7316.0 * lots

    xau_inf = SimpleNamespace(volume_min=0.01, volume_max=100.0, volume_step=0.01, digits=2)
    l_blk, _, m_blk = compute_mt5_order_lots(mt5_mod=FakeMT5(), mt5_sym="XAUUSD", side="short", fill_px=3658.0, sl_px=3731.0, inf=xau_inf, allow_min_lot_over_cap=False)
    assert l_blk == 0.0 and m_blk.startswith("MIN_LOT_OVER_CAP(")
    l_ok, loss_ok, m_ok = compute_mt5_order_lots(mt5_mod=FakeMT5(), mt5_sym="XAUUSD", side="short", fill_px=3658.0, sl_px=3731.0, inf=xau_inf, allow_min_lot_over_cap=True)
    assert l_ok == 0.01 and abs(loss_ok - 73.16) < 0.05 and m_ok.startswith("MIN_LOT_OVER_CAP_ALLOWED")


def test_mt5_fail_closed_margin_zero_none_and_readback_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail-closed: margin_free=0.0 never falls back to equity; order_calc_margin=None & positions_get=None veto."""
    import sys
    import types
    from types import SimpleNamespace

    placed: list[dict] = []

    class FakeMT5:
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1

        def __init__(self, mf, m_req, poss):
            self._mf, self._m_req, self._poss = mf, m_req, poss

        def initialize(self) -> bool:
            return True

        def account_info(self):
            return SimpleNamespace(login=12345, equity=4700.0, margin_free=self._mf)

        def symbol_info(self, sym: str):
            return SimpleNamespace(digits=2, point=0.01, trade_tick_size=0.01, volume_min=0.01, volume_max=100.0, volume_step=0.01)

        def symbol_info_tick(self, sym: str):
            return SimpleNamespace(bid=45000.0, ask=45005.0, time=int(time.time()), time_msc=int(time.time() * 1000))

        def order_calc_profit(self, ot: int, sym: str, lots: float, px1: float, px2: float) -> float:
            return -abs(px1 - px2) * lots

        def order_calc_margin(self, ot: int, sym: str, lots: float, px: float):
            return self._m_req

        def positions_get(self):
            return self._poss

        def orders_get(self):
            return []

    fake_gui = types.ModuleType("liquidation_terminal.engine.mt5_gui_executor")
    fake_gui.place_market_order_via_gui = lambda **kw: (placed.append(kw), SimpleNamespace(retcode=10009, comment="GUI_F9", position=999, order=999))[1]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "liquidation_terminal.engine.mt5_gui_executor", fake_gui)

    st = CG3058Store(tmp_path / "cg_fc.db")
    try:
        st.set_kv("mt5_enforce_equity_cap", False)
        st.set_kv("enforce_risk_caps", False)
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        eng._mt5_clock_off_sec = 0
        eng._mt5_clock_ts = int(time.time())
        cfm = {"side": "short", "entry_px": 45002.0, "sl_px": 45550.0, "tp_r": 6.0, "atr": 250.0, "session_mult": 1.0}

        # 1. Literal zero free margin -> must veto (never fallback to equity=4700)
        monkeypatch.setitem(sys.modules, "MetaTrader5", FakeMT5(0.0, 200.0, []))
        eng._dispatch_mt5_gui("BTC:short:fc1", "BTC", "BTCUSD", cfm)
        assert len(placed) == 0 and any("200.00 > free=$0.00" in e["message"] for e in st.recent_logs(5))

        # 2. order_calc_margin returns None -> must veto
        monkeypatch.setitem(sys.modules, "MetaTrader5", FakeMT5(4500.0, None, []))
        eng._dispatch_mt5_gui("BTC:short:fc2", "BTC", "BTCUSD", cfm)
        assert len(placed) == 0 and any("order_calc_margin unavailable" in e["message"] for e in st.recent_logs(5))

        # 3. positions_get returns None -> must veto MT5_VETO_READBACK
        monkeypatch.setitem(sys.modules, "MetaTrader5", FakeMT5(4500.0, 200.0, None))
        eng._dispatch_mt5_gui("BTC:short:fc3", "BTC", "BTCUSD", cfm)
        assert len(placed) == 0 and any(e["event_type"] == "MT5_VETO_READBACK" for e in st.recent_logs(5))

        # 4. Healthy readback + free_margin OK (with cap overrides False) -> punches normally!
        monkeypatch.setitem(sys.modules, "MetaTrader5", FakeMT5(4500.0, 200.0, []))
        eng._dispatch_mt5_gui("BTC:short:fc4", "BTC", "BTCUSD", cfm)
        assert len(placed) == 1

        # 5. Headless MT5 API order_send when trade_expert=True (no GUI dialog unless retcode=10026/10027)
        api_sent: list[dict] = []

        class FakeExpertMT5(FakeMT5):
            TRADE_ACTION_DEAL = 1
            ORDER_TYPE_BUY = 0
            ORDER_TYPE_SELL = 1
            ORDER_TIME_GTC = 0

            def __init__(self, rc: int = 10009):
                super().__init__(4500.0, 200.0, [])
                self._rc = rc

            def account_info(self):
                return SimpleNamespace(login=12345, equity=4700.0, margin_free=4500.0, trade_expert=True)

            def order_send(self, req: dict):
                api_sent.append(req)
                return SimpleNamespace(retcode=self._rc, order=777, comment="API_OK" if self._rc == 10009 else "AUTO_OFF")

        placed.clear()
        with st._lock:
            st._conn.execute("UPDATE trades SET status='CLOSED' WHERE venue='MT5_GUI'")
            st._conn.commit()
        monkeypatch.setitem(sys.modules, "MetaTrader5", FakeExpertMT5(10009))
        eng._dispatch_mt5_gui("BTC:short:fc5", "BTC", "BTCUSD", cfm)
        assert len(api_sent) == 1 and len(placed) == 0 and api_sent[0]["symbol"] == "BTCUSD"

        # If API returns 10027 (AutoTrading OFF), fails over cleanly to GUI F9
        with st._lock:
            st._conn.execute("UPDATE trades SET status='CLOSED' WHERE venue='MT5_GUI'")
            st._conn.commit()
        monkeypatch.setitem(sys.modules, "MetaTrader5", FakeExpertMT5(10027))
        eng._dispatch_mt5_gui("BTC:short:fc6", "BTC", "BTCUSD", cfm)
        assert len(api_sent) == 2 and len(placed) == 1
    finally:
        st.close()


def test_delta_missing_fill_pending_reconcile_and_mt5_entry_exit_fees(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Delta missing fill never books stale mark; MT5 history sums entry+exit commissions; Bid-SL avoids stale pos.profit."""
    from types import SimpleNamespace
    import coinglass_live_3058.engine as eng_mod

    st = CG3058Store(tmp_path / "cg_rec.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        # 1. Delta missing fill -> holds PENDING_RECONCILE, then closes UNRECONCILED (0.0 / 0.0) after 600s
        monkeypatch.setattr(eng_mod, "_lookup_delta_close_fill", lambda *_a, **_kw: (None, "CLOSED_ON_VENUE", None))

        class FakeDeltaClient:
            def request(self, method: str, path: str, query: str = "", body_obj=None):
                if "positions" in path:
                    return {"success": True, "result": []}
                if "orders" in path:
                    return {"success": True, "result": []}
                return {"success": True, "result": {}}

        t0 = 1798000000
        st.open_trade(
            signal_key="DELTA:AVAX:short:1", sym="AVAX", side="short", venue="DELTA", mode="LIVE",
            entry_px=6.0, sl_px=6.2, tp_px=4.8, risk_usd=0.60, venue_pos_id="1:AVAXUSD", trail_phase="INITIAL", opened_ts=t0,
        )
        tid = st.snapshot_tables()["trades"][0]["id"]
        st.update_live_trade_state(tid, realized_r=2.5, realized_usd=1.50, last_sync_ts=t0 + 10)
        # First miss (t0+100): enters PENDING_RECONCILE (stays OPEN, does not book stale +$1.50)
        eng.sync_live_delta_trails(client_override=FakeDeltaClient(), prod_map_override={"AVAXUSD": {"tick_size": "0.001"}}, now_ts=t0 + 100)
        tr1 = st.snapshot_tables()["trades"][0]
        assert tr1["status"] == "OPEN" and tr1["trail_phase"] == "PENDING_RECONCILE"
        # Still inside 600s window (t0+400): stays PENDING_RECONCILE
        eng.sync_live_delta_trails(client_override=FakeDeltaClient(), prod_map_override={"AVAXUSD": {"tick_size": "0.001"}}, now_ts=t0 + 400)
        tr2 = st.snapshot_tables()["trades"][0]
        assert tr2["status"] == "OPEN" and tr2["trail_phase"] == "PENDING_RECONCILE"
        # Past 600s (t0+705): closes UNRECONCILED with 0.0 / 0.0 (never stale +$1.50!)
        eng.sync_live_delta_trails(client_override=FakeDeltaClient(), prod_map_override={"AVAXUSD": {"tick_size": "0.001"}}, now_ts=t0 + 705)
        tr3 = st.snapshot_tables()["trades"][0]
        assert tr3["status"] == "CLOSED" and tr3["exit_reason"] == "CLOSED_ON_VENUE_UNRECONCILED"
        assert tr3["realized_r"] == 0.0 and tr3["realized_usd"] == 0.0

        # 2. MT5 history reconciliation includes entry==0 commission + entry==1 profit/commission/swap
        st.open_trade(
            signal_key="MT5:BTC:short:1", sym="BTC", side="short", venue="MT5_GUI", mode="LIVE",
            entry_px=45000.0, sl_px=45500.0, tp_px=42000.0, risk_usd=20.0, venue_pos_id="555", trail_phase="INITIAL", opened_ts=t0,
        )

        class FakeMT5Rec:
            def initialize(self) -> bool:
                return True

            def terminal_info(self):
                return SimpleNamespace(trade_allowed=True)

            def positions_get(self):
                return []

            def orders_get(self):
                return []

            def history_deals_get(self, position: int):
                return [
                    SimpleNamespace(entry=0, profit=0.0, commission=-1.50, swap=0.0, price=45000.0),
                    SimpleNamespace(entry=1, profit=-20.0, commission=-1.50, swap=-0.50, price=45500.0),
                ]

        eng.sync_live_mt5_trails(mt5_override=FakeMT5Rec(), now_ts=t0 + 120)
        mt5_tr = next(t for t in st.snapshot_tables()["trades"] if t["venue"] == "MT5_GUI")
        assert mt5_tr["status"] == "CLOSED" and mt5_tr["exit_reason"] == "MT5_DEAL_CLOSE"
        assert abs(mt5_tr["realized_usd"] - (-23.50)) < 1e-6  # -20 - 1.5 - 1.5 - 0.5
        assert abs(mt5_tr["realized_r"] - (-1.175)) < 1e-6

        # 3. status_payload exposes rules_status + live_ledger; UI renders VolZ gate & pre-rungs
        sp = eng.status_payload()
        assert sp["rules_status"]["vol_z_new_min"] == 1.5
        assert sp["rules_status"]["spk_vz_hi_thr"] == 1.5
        assert sp["rules_status"]["btc_max_ret30_pct"] == 0.8
        assert sp["rules_status"]["bos_confirm_tf"] == "5m"
        assert sp["live_ledger"]["n_funded"] == 2
        assert sp["live_ledger"]["unrec"] == 1
        assert abs(sp["live_ledger"]["usd"] - (-23.50)) < 1e-6
        html = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")
        assert "VolZ≥1.5" in html and "Fund≥0bp" in html and "PreRung" in html and "BTC30≤+0.8%" in html and "capBadge" in html
    finally:
        st.close()


def test_5m_bos_confirmation_dedup_fallback_and_ui(tmp_path: Path) -> None:
    """Verify 30M_LIQ_5M_LOW closed-bar BOS, struct_hi/lo sweep tracking, causal BTC veto, restart-safe spike dedup, and 30m fallback."""
    from coinglass_live_3058.engine import check_5m_bos_confirmation

    spike_ts = 1798041600  # 16:00 UTC 30m spike (closes 16:30 UTC)
    h4_ts = [spike_ts - 3600, spike_ts + 3600]
    ev_s = {
        "sym": "ETH", "narrative": "SHORT", "narrative_stale": False,
        "atr": 10.0, "ema233_1h": 1550.0, "confirmed": None,
        "watch": {
            "side": "short", "spike_ts": spike_ts, "spike_utc": "16:00",
            "trigger_px": 1500.0, "spike_low": 1500.0, "spike_high": 1520.0,
            "usd": 1_200_000.0, "cusum": 3.5, "vz": 1.6, "z": 3.2, "modz": 5.4, "bars_left": 12,
        },
    }
    bars_5m = [
        # Closed 16:30..16:35 sweeps higher to 1526 (updates struct_hi!) without breaking 1500
        {"time": spike_ts + 1800, "open": 1510.0, "high": 1526.0, "low": 1502.0, "close": 1508.0},
        # Closed 16:35..16:40 breaks below 1500 cleanly
        {"time": spike_ts + 2100, "open": 1508.0, "high": 1509.0, "low": 1495.0, "close": 1497.0},
        # Forming 16:40..16:45 (MUST be ignored!)
        {"time": spike_ts + 2400, "open": 1497.0, "high": 1500.0, "low": 1480.0, "close": 1485.0},
    ]
    # 1. Forming bar at 16:40..16:45 ignored; closed 16:35..16:40 confirms early
    now_i = spike_ts + 2450
    c_s = check_5m_bos_confirmation("ETH", ev_s, bars_5m, h4_ts, [1600.0, 1600.0], now_ts=now_i)
    assert c_s is not None and c_s["confirm_tf"] == "5m" and c_s["confirm_bar_ts"] == spike_ts + 2100
    assert c_s["bars_ago_from_now"] == 0 and c_s["struct_hi"] == 1526.0
    # SL clears swept 1526 + 0.25*10 = 1528.5 (dist 31.5, >= 2*10 and <= 4.5*10)
    assert abs(c_s["sl_px"] - 1528.5) < 1e-6
    assert abs((c_s["entry_px"] - c_s["tp_px"]) / (c_s["sl_px"] - c_s["entry_px"]) - 6.0) < 1e-6

    # 2. Only forming bar below trigger -> MUST NOT confirm
    assert check_5m_bos_confirmation("ETH", ev_s, [bars_5m[2]], h4_ts, [1600.0, 1600.0], now_ts=now_i) is None
    # 3. Empty 5m feed -> clean None (30m fallback)
    assert check_5m_bos_confirmation("ETH", ev_s, [], h4_ts, [1600.0, 1600.0], now_ts=now_i) is None

    # 4. Long symmetry (GOOGL-style) tracks intermediate 5m sweep lower (struct_lo)
    ev_l = {
        "sym": "GOOGL", "narrative": "LONG", "narrative_stale": False,
        "atr": 1.5, "ema233_1h": 280.0, "confirmed": None,
        "watch": {
            "side": "long", "spike_ts": spike_ts, "spike_utc": "16:00",
            "trigger_px": 290.0, "spike_low": 286.0, "spike_high": 290.0,
            "usd": 500_000.0, "cusum": 0.5, "vz": 1.2, "z": 4.8, "modz": 13.0, "bars_left": 10,
        },
    }
    bars_l = [
        {"time": spike_ts + 1800, "open": 288.0, "high": 289.5, "low": 285.0, "close": 289.0},
        {"time": spike_ts + 2100, "open": 289.0, "high": 291.5, "low": 288.5, "close": 291.0},
    ]
    c_l = check_5m_bos_confirmation("GOOGL", ev_l, bars_l, h4_ts, [275.0, 275.0], now_ts=now_i)
    assert c_l is not None and c_l["confirm_tf"] == "5m" and c_l["struct_lo"] == 285.0
    assert abs(c_l["sl_px"] - (285.0 - 0.25 * 1.5)) < 1e-6

    # 5. Restart-safe spike dedup blocks 30m confirm for SAME (sym, side, spike_ts) + causal BTC 30m veto check
    st = CG3058Store(tmp_path / "cg_5m_dedup.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        eng._caches.clear()
        # BTC 30m bar at spike_ts (closed 16:30) was +0.1%, forming bar at spike_ts+1800 (closes 17:00) ripped +5%
        eng._caches["BTC"] = {
            "candles": [
                {"time": spike_ts - 1800, "close": 45000.0},
                {"time": spike_ts, "close": 45045.0},
                {"time": spike_ts + 1800, "close": 47297.25},
            ]
        }
        # For 5m confirm at 16:35..16:40, MUST read closed spike_ts bar (+0.1%), NOT unclosed spike_ts+1800 bar (+5.0%)!
        r_5m = eng._btc_last_closed_ret30_pct(spike_ts + 2100, bar_sec=300)
        assert r_5m is not None and abs(r_5m - 0.1) < 1e-6

        eng._maybe_dispatch_signal({"confirmed": c_s, "narrative": "SHORT", "narrative_stale": False}, {"sym": "ETH", "delta_sym": None, "mt5_sym": None, "dry_only": True})
        assert len(st.snapshot_tables()["trades"]) == 1
        assert any("5M BOS" in e["message"] for e in st.recent_logs(10))

        # Simulate restart with fresh engine instance; later 30m confirm on SAME spike_ts MUST be blocked!
        eng2 = CG3058Engine(st, summary_path=tmp_path / "none.json")
        assert ("ETH", "short", spike_ts) in eng2._confirmed_spikes
        c_30_dup = {**c_s, "confirm_tf": "30m", "confirm_bar_ts": spike_ts + 3600}
        eng2._maybe_dispatch_signal({"confirmed": c_30_dup, "narrative": "SHORT", "narrative_stale": False}, {"sym": "ETH", "delta_sym": None, "mt5_sym": None, "dry_only": True})
        assert len(st.snapshot_tables()["trades"]) == 1

        # UI strings + status payload checks
        sp = eng2.status_payload()
        assert sp["rules_status"]["bos_confirm_tf"] == "5m" and sp["rules_status"]["bos_fallback_tf"] == "30m"
        assert sp["rules_status"]["short_min_z"] == 1.75 and sp["rules_status"]["short_min_modz"] == -99.0
        assert sp["rules_status"]["long_min_z"] == 1.75 and sp["rules_status"]["long_min_modz"] == -99.0
        html = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")
        assert "BOS 5m&lt;SpikeLow (30m fb)" in html and "a.confirmed.confirm_tf" in html and "a.watch.confirm_tf" in html
        assert "STALE " in html and "sAge > 180" in html and "all48_maker_chand_z3" in html
    finally:
        st.close()


def test_z3_blocks_collapsed_modz_dust_spike() -> None:
    """Verify sparse zero-inflated dust bars (XAU-style MAD<=0.15 -> ModZ>4, Z<3) NEVER arm or confirm, while true Z>3 arms cleanly."""
    ny_bos_ts = 1797696000
    base = ny_bos_ts - 318 * 1800
    # 70% zeros + 30% small dust + periodic real outliers ($5k-$20k) so MAD hits 0.15 floor while SD stays wide!
    cs = []
    for i in range(319):
        t = base + i * 1800
        if i == 317:
            # Dust spike ($331 vs pos_med ~ $189): ModZ > 4.0, Z < 3.0
            cs.append({"time": t, "open": 100.0, "high": 109.0, "low": 100.5, "close": 102.0, "qvol": 5e6, "short_liq": 331.0, "long_liq": 0.0})
        elif i == 318:
            cs.append({"time": t, "open": 102.0, "high": 102.2, "low": 98.8, "close": 99.2, "qvol": 2.5e6, "short_liq": 0.0, "long_liq": 0.0})
        else:
            if i % 29 == 0:
                s_liq = 18000.0
            elif i % 3 == 0:
                s_liq = 189.0
            else:
                s_liq = 0.0
            cs.append({"time": t, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "qvol": 1e6 + (i % 5) * 1.5e5, "short_liq": s_liq, "long_liq": 0.0})
    out_dust = evaluate_cg_asset_state("XAU", cs, [base + i * 1800 for i in range(319)], [110.0] * 319, now_ts=ny_bos_ts + 1850, narrative_info={"narrative": "SHORT", "stale": False})
    # Confirm our fixture reproduces the exact bug: ModZ > 4 on $331 dust while Z < 2
    from liquidation_terminal.engine.z2_scores import posmed_log1p_z, posmed_modz_log1p
    hist = [float(c["short_liq"]) for c in cs[317 - 288:317]]
    z_dust = posmed_log1p_z(hist, 331.0, win=288)
    mz_dust = posmed_modz_log1p(hist, 331.0, win=288)
    assert mz_dust is not None and mz_dust > 4.0 and z_dust is not None and z_dust < 2.0
    assert out_dust["watch"] is None and out_dust["confirmed"] is None

    # Also verify a mid-range Z>2.0 spike ($2,500) arms and confirms under Pure Z>2.0
    cs_mid = [dict(c) for c in cs]
    cs_mid[317]["short_liq"] = 2500.0
    z_mid = posmed_log1p_z(hist, 2500.0, win=288)
    assert z_mid is not None and 2.0 < z_mid < 3.0
    out_mid = evaluate_cg_asset_state("XAU", cs_mid, [base + i * 1800 for i in range(319)], [110.0] * 319, now_ts=ny_bos_ts + 1850, narrative_info={"narrative": "SHORT", "stale": False})
    assert out_mid["confirmed"] is not None and out_mid["confirmed"]["short_z"] > 2.0

    # Same fixture with a true Z>3.0 spike ($25,000) MUST arm and confirm cleanly
    cs_real = [dict(c) for c in cs]
    cs_real[317]["short_liq"] = 25000.0
    z_real = posmed_log1p_z(hist, 25000.0, win=288)
    assert z_real is not None and z_real > 3.0
    out_real = evaluate_cg_asset_state("XAU", cs_real, [base + i * 1800 for i in range(319)], [110.0] * 319, now_ts=ny_bos_ts + 1850, narrative_info={"narrative": "SHORT", "stale": False})
    assert out_real["confirmed"] is not None and out_real["confirmed"]["short_z"] > 3.0

    # Symmetric LONG check: pure Z>3.0 arms/confirms even if ModZ threshold disabled
    cs_long = [dict(c) for c in cs]
    for c in cs_long:
        c["long_liq"], c["short_liq"] = c["short_liq"], 0.0
    cs_long[317].update({"open": 100.0, "high": 99.5, "low": 91.0, "close": 98.0, "long_liq": 25000.0})
    cs_long[318].update({"open": 98.0, "high": 101.2, "low": 97.8, "close": 100.8})
    out_long = evaluate_cg_asset_state("XAU", cs_long, [base + i * 1800 for i in range(319)], [90.0] * 319, now_ts=ny_bos_ts + 1850, narrative_info={"narrative": "LONG", "stale": False})
    assert out_long["confirmed"] is not None and out_long["confirmed"]["side"] == "long" and out_long["confirmed"]["short_z"] > 3.0


def test_post_only_retry_honors_enforce_risk_caps_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When post_only rejects on 1st attempt with enforce_risk_caps=False, retry loop MUST preserve allow_min_over_risk=True."""
    from types import SimpleNamespace
    from liquidation_terminal.engine import delta_z2_executor as dz2

    d_real = dz2.load_delta_pa_helpers()
    posts: list[dict] = []

    class FakeClient:
        def __init__(self, k: str, s: str) -> None:
            pass

        def get_public(self, path: str, query: str = "") -> dict:
            if path == "/v2/products":
                return {"success": True, "result": [{"id": 27, "symbol": "BTCUSD", "trading_status": "operational", "contract_value": 0.001, "tick_size": 0.5, "initial_margin": 10.0}]}
            if path.startswith("/v2/tickers/"):
                return {"success": True, "result": {"quotes": {"best_bid": "47580.0", "best_ask": "47585.0"}}}
            return {"success": True, "result": {}}

        def request(self, method: str, path: str, query: str = "", body_obj=None) -> dict:
            if method == "GET" and path == "/v2/positions/margined":
                return {"success": True, "result": []}
            if method == "GET" and path == "/v2/orders":
                return {"success": True, "result": [], "meta": {}}
            if method == "GET" and path == "/v2/wallet/balances":
                return {"success": True, "result": [{"asset_symbol": "USD", "balance": "35.0", "available_balance": "20.0"}]}
            if method == "POST" and path.endswith("/orders/leverage"):
                return {"success": True, "result": {}}
            if method == "POST" and path == "/v2/orders":
                posts.append(dict(body_obj))
                if len(posts) == 1:
                    return {"success": False, "status": 400, "error": "immediate_execution_post_only"}
                return {"success": True, "result": {"id": 987654}}
            return {"success": True, "result": {}}

    fake_dmod = SimpleNamespace(
        load_env_config=lambda: {"DELTA_API_KEY": "k", "DELTA_API_SECRET": "s"},
        DeltaClient=FakeClient,
        compute_safe_contracts=d_real.compute_safe_contracts,
        round_to_tick=d_real.round_to_tick,
    )
    monkeypatch.setattr(dz2, "load_delta_pa_helpers", lambda: fake_dmod)

    st = CG3058Store(tmp_path / "cg_retry_caps.db")
    try:
        st.set_kv("enforce_risk_caps", False)
        st.set_kv("delta_exec_enabled", True)
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        # 1ct BTC sl_dist=$2000 -> risk=$2.00 > $0.71 target cap; requires allow_min_over_risk=True on retry!
        cfm = {"side": "short", "entry_px": 47585.0, "sl_px": 49585.0, "atr": 400.0, "confirm_bar_ts": int(time.time()) - 60, "tp_r": 6.0, "session_mult": 1.0}
        eng._dispatch_delta("BTC:short:1", "BTC", "BTCUSD", cfm)
        assert len(posts) == 2
        assert posts[0]["size"] == 1 and posts[1]["size"] == 1
        assert float(posts[1]["limit_price"]) > float(posts[0]["limit_price"])
        trs = st.snapshot_tables()["trades"]
        assert len(trs) == 1 and trs[0]["venue"] == "DELTA" and trs[0]["sl_order_id"] == "987654"
    finally:
        st.close()


def test_ct_long_pure_z3_snapshot_and_subcent_precision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify CT_LONG uses Pure Z>3, bar snapshots include s_z/l_z, and sub-cent USD closes preserve 4-decimal precision."""
    import coinglass_live_3058.engine as eng_mod
    from coinglass_live_3058.engine import evaluate_ct_long_bounce

    bos_ts = 1797696000
    base = bos_ts - 318 * 1800
    # Sparse long_liq history so $331 dust gives ModZ>4 but Z<3
    cs_l = []
    for i in range(319):
        t = base + i * 1800
        if i == 317:
            cs_l.append({"time": t, "open": 100.0, "high": 100.0, "low": 94.0, "close": 98.2, "qvol": 5e6, "short_liq": 0.0, "long_liq": 331.0})
        elif i == 318:
            cs_l.append({"time": t, "open": 98.2, "high": 101.0, "low": 98.0, "close": 100.6, "qvol": 2.5e6, "short_liq": 0.0, "long_liq": 0.0})
        else:
            ll = 18000.0 if i % 29 == 0 else (189.0 if i % 3 == 0 else 0.0)
            px_v = 101.5 if i % 2 == 0 else 98.5
            cs_l.append({"time": t, "open": px_v, "high": px_v + 0.5, "low": px_v - 0.5, "close": px_v, "qvol": 1e6 + (i % 5) * 1.5e5, "short_liq": 0.0, "long_liq": ll})
    h4_ts = [base + i * 1800 for i in range(319)]
    btc_fl = {base + 317 * 1800}
    # Dust ($331): ModZ>4, Z<3 -> MUST NOT arm or confirm CT_LONG
    r_dust = evaluate_ct_long_bounce("ETH", cs_l, h4_ts, [120.0] * 319, btc_fl, now_ts=bos_ts + 1850)
    assert r_dust["ct_confirmed"] is None and r_dust["ct_watch"] is None
    # Real Z>3 ($25,000) -> MUST confirm CT_LONG
    cs_real = [dict(c) for c in cs_l]
    cs_real[317]["long_liq"] = 25000.0
    r_real = evaluate_ct_long_bounce("ETH", cs_real, h4_ts, [120.0] * 319, btc_fl, now_ts=bos_ts + 1850)
    assert r_real["ct_confirmed"] is not None and r_real["ct_confirmed"]["short_z"] > 3.0

    # Bar snapshot includes s_z & l_z + store sub-cent USD preserves 4 decimals
    snap_dir = tmp_path / "snaps"
    monkeypatch.setattr(eng_mod, "SNAPSHOT_DIR", snap_dir)
    st = CG3058Store(tmp_path / "cg_subcent.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        eng._record_bar_snapshot({
            "sym": "ARB", "last_bar_ts": 1798099200, "closed_price": 0.11, "high": 0.112, "low": 0.109,
            "atr": 0.002, "closed_short_liq_usd": 17000.0, "closed_long_liq_usd": 0.0,
            "short_z": 3.45, "long_z": -0.2, "short_modz": 12.1, "long_modz": 0.0, "vol_z": 1.3,
        })
        fp = snap_dir / "2026-12-24.jsonl"
        row = json.loads(fp.read_text(encoding="utf-8").strip())
        assert row["s_z"] == 3.45 and row["l_z"] == -0.2
        st.open_trade(signal_key="DELTA:ARB:1", sym="ARB", side="short", venue="DELTA", mode="LIVE", entry_px=0.108, sl_px=0.112, tp_px=0.084, risk_usd=0.004)
        tid = st.snapshot_tables()["trades"][0]["id"]
        st.close_trade(tid, exit_px=0.112, exit_reason="SL_HIT", realized_r=-1.0, realized_usd=-0.0042)
        closed_arb = st.snapshot_tables()["trades"][0]
        assert abs(closed_arb["realized_usd"] - (-0.0042)) < 1e-6
    finally:
        st.close()


def test_fund_z_shadow_causal_isolation_toggle_snapshot_and_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end check for FUND_Z15_VW11_5MBOS shadow lane (DRY-only, causal, isolated, auditable)."""
    import sqlite3
    import threading
    import urllib.request
    import coinglass_live_3058.engine as eng_mod
    import scripts.audit_running_trades_3058 as aud_mod
    from coinglass_live_3058.engine import (
        FUND_Z_MAX_CONC,
        FUND_Z_MODEL,
        compute_funding_z_metrics,
        evaluate_fund_z_short,
    )
    from coinglass_live_3058.server import make_handler
    from http.server import ThreadingHTTPServer

    bos_ts = 1797696000
    base = bos_ts - 318 * 1800
    # 1. Causal Funding Z computation (ignores future rows, scores latest vs strictly prior settlements)
    f_rows = [{"fundingTime": (bos_ts - (22 - k) * 28800) * 1000, "fundingRate": "0.0001"} for k in range(21)]
    f_rows.append({"fundingTime": (bos_ts - 1000) * 1000, "fundingRate": "0.0005"})  # settled before spike bar 317 closes
    f_rows.append({"fundingTime": (bos_ts + 99999) * 1000, "fundingRate": "0.01"})   # future -> MUST be ignored
    fm = compute_funding_z_metrics(f_rows, now_ts=bos_ts + 1850)
    assert fm["fund_bp"] == 5.0
    assert fm["fund_z_6d"] is not None and fm["fund_z_6d"] >= 1.50
    assert fm["fund_z_14d"] is not None and fm["fund_z_14d"] >= 1.50
    assert all(ts <= bos_ts + 1850 for ts, *_ in fm["history"])

    # 2. Evaluates short setup with ZERO liquidation (short_liq=0), rejects low FZ and close>=4H E233
    cs_s = []
    for i in range(319):
        t = base + i * 1800
        if i == 317:
            cs_s.append({"time": t, "open": 100.0, "high": 106.0, "low": 99.5, "close": 101.8, "qvol": 5e6, "short_liq": 0.0, "long_liq": 0.0})
        elif i == 318:
            cs_s.append({"time": t, "open": 101.8, "high": 102.0, "low": 98.5, "close": 99.0, "qvol": 2.5e6, "short_liq": 0.0, "long_liq": 0.0})
        else:
            px_v = 101.0 if i % 2 == 0 else 99.0
            cs_s.append({"time": t, "open": px_v, "high": px_v + 0.5, "low": px_v - 0.5, "close": px_v, "qvol": 1e6 + (i % 5) * 1.5e5, "short_liq": 0.0, "long_liq": 0.0})
    h4_ts = [base + i * 1800 for i in range(319)]
    # Low funding history -> rejected
    low_hist = [(base + k * 1800, 1.0, 0.5, 0.5) for k in range(319)]
    assert evaluate_fund_z_short("ETH", cs_s, h4_ts, [115.0] * 319, low_hist, now_ts=bos_ts + 1850)["fz_confirmed"] is None
    # Above 4H E233 -> rejected
    assert evaluate_fund_z_short("ETH", cs_s, h4_ts, [90.0] * 319, fm["history"], now_ts=bos_ts + 1850)["fz_confirmed"] is None
    # Valid <4H E233 + de4<=18% + FZ>=1.50 + zero liq -> CONFIRMS!
    r_ok = evaluate_fund_z_short("ETH", cs_s, h4_ts, [115.0] * 319, fm["history"], now_ts=bos_ts + 1850)
    cfm = r_ok["fz_confirmed"]
    assert cfm is not None and cfm["model"] == FUND_Z_MODEL and cfm["fund_z_6d"] >= 1.50 and cfm["tp_r"] == 6.0

    # 3. Store isolation, cap=6, hard DRY-only gate, restart spike dedup, JSONL fields & /api/toggle
    snap_dir = tmp_path / "snaps"
    monkeypatch.setattr(eng_mod, "SNAPSHOT_DIR", snap_dir)
    db_fp = tmp_path / "cg_fz.db"
    st = CG3058Store(db_fp)
    try:
        assert st.get_kv("fund_z_exec_enabled") is False
        st.open_trade(signal_key="CORE:BTC:1", sym="BTC", side="short", venue="DRY", mode="DRY", entry_px=50000.0, sl_px=51000.0, tp_px=44000.0, risk_usd=15.0)
        for k in range(FUND_Z_MAX_CONC):
            st.open_trade(signal_key=f"FUND_Z:S{k}:short:{k}", sym=f"S{k}", side="short", venue="FUND_Z_DRY", mode="DRY", entry_px=100.0, sl_px=105.0, tp_px=70.0, risk_usd=15.0)
        assert st.count_open_fund_z() == FUND_Z_MAX_CONC
        sm = st.snapshot_summary()
        assert sm["open_count"] == 1 and sm["dry_open_count"] == 1 and sm["fund_z_open_count"] == FUND_Z_MAX_CONC
        ll = st.snapshot_live_ledger()
        assert ll["n_funded"] == 0 and ll["usd"] == 0.0

        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        now_i = int(time.time())
        st.set_kv("fund_z_exec_enabled", True)
        eng._maybe_dispatch_fund_z(
            {"narrative": "MIXED", "fz_confirmed": {**cfm, "sym": "LINK", "confirm_bar_ts": now_i, "spike_bar_ts": now_i - 1800, "bars_ago_from_now": 0}},
            {"sym": "LINK"},
        )
        assert any(e["event_type"] == "FUND_Z_CAP" for e in st.recent_logs(20))
        # Close one slot and verify fresh dispatch opens DRY-only even with fund_z_exec_enabled=True
        tid0 = next(t["id"] for t in st.snapshot_tables()["trades"] if t["venue"] == "FUND_Z_DRY")
        st.close_trade(tid0, exit_px=70.0, exit_reason="TP_6R_HIT", realized_r=6.0, realized_usd=90.0)
        eng._maybe_dispatch_fund_z(
            {"narrative": "LONG", "fz_confirmed": {**cfm, "sym": "DOT", "confirm_bar_ts": now_i + 1, "spike_bar_ts": now_i - 900, "bars_ago_from_now": 0}},
            {"sym": "DOT"},
        )
        dot_t = [t for t in st.snapshot_tables()["trades"] if t["sym"] == "DOT"]
        assert len(dot_t) == 1 and dot_t[0]["venue"] == "FUND_Z_DRY" and dot_t[0]["mode"] == "DRY"
        assert any(e["event_type"] == "FUND_Z_LIVE_GATE" for e in st.recent_logs(20))
        # Restart dedup: fresh engine loads _confirmed_fz_spikes from DB
        eng2 = CG3058Engine(st, summary_path=tmp_path / "none.json")
        assert ("DOT", "short", now_i - 900) in eng2._confirmed_fz_spikes
        # JSONL snapshot records fb, fz6, fz14
        eng2._record_bar_snapshot({
            "sym": "DOT", "last_bar_ts": 1798101000, "closed_price": 0.55, "high": 0.56, "low": 0.54,
            "atr": 0.01, "closed_short_liq_usd": 0.0, "closed_long_liq_usd": 0.0,
            "short_z": 0.1, "long_z": 0.0, "short_modz": 0.0, "long_modz": 0.0, "vol_z": 1.2,
            "fund_bp": 5.0, "fund_z_6d": 2.4, "fund_z_14d": 1.9,
        })
        jrow = json.loads((snap_dir / "2026-12-24.jsonl").read_text(encoding="utf-8").strip())
        assert jrow["fb"] == 5.0 and jrow["fz6"] == 2.4 and jrow["fz14"] == 1.9
        # /api/toggle supports fund_z
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng2, st))
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/toggle",
                data=json.dumps({"venue": "fund_z", "enabled": False, "confirm": True}).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                assert body == {"ok": True, "venue": "fund_z", "enabled": False}
            sp = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5).read().decode("utf-8"))
            assert sp["fund_z_status"]["model"] == FUND_Z_MODEL and sp["fund_z_status"]["mode"] == "SHADOW_DRY_ONLY"
        finally:
            srv.shutdown()
            srv.server_close()

        # 4. audit_running_trades_3058 passes FUND_Z_DRY signal (short_z=0, fund_z_6d>=1.50, TP=6R)
        old_db = aud_mod.DB_PATH
        aud_mod.DB_PATH = db_fp
        try:
            vs: list[str] = []
            ws: list[str] = []
            aud_mod.audit_db(vs, ws, trail_rule="CHAND_3.25ATR")
            assert not any("SIG_Z_LE_3" in v or "FUND_Z" in v for v in vs), f"Unexpected violations: {vs}"
            assert not any("NARRATIVE_OPPOSED" in w and "DOT" in w for w in ws)
        finally:
            aud_mod.DB_PATH = old_db
    finally:
        st.close()


def test_watch_max_bars_eq_tradfi_vs_crypto_metals():
    from coinglass_live_3058.engine import (
        WATCH_MAX_BARS_DEFAULT,
        WATCH_MAX_BARS_EQ_TRADFI,
        check_5m_bos_confirmation,
        watch_max_bars_for,
    )

    assert watch_max_bars_for("BTC") == WATCH_MAX_BARS_DEFAULT == 12
    assert watch_max_bars_for("XAU") == 12
    assert watch_max_bars_for("XAG") == 12
    assert watch_max_bars_for("CL") == 12
    assert watch_max_bars_for("BZ") == 12
    for eq in ("NVDA", "QQQ", "TQQQ", "MSTR", "GOOGL", "INTC", "SPCX"):
        assert watch_max_bars_for(eq) == WATCH_MAX_BARS_EQ_TRADFI == 6

    # 5m BOS bar strictly at +4.0h (spike_ts + 8*1800) must confirm BTC (6h TTL) and expire NVDA (3h TTL)
    spike_ts = 1_798_000_000
    bos_ts = spike_ts + 8 * 1800
    bars_5m = [
        {"time": bos_ts, "open": 100.0, "high": 100.5, "low": 98.5, "close": 98.8},
    ]
    h4_close_ts = [spike_ts]
    h4_ema = [110.0]
    base_ev = {
        "narrative": "SHORT",
        "narrative_stale": False,
        "confirmed": None,
        "atr": 1.0,
        "ema233_1h": 105.0,
        "watch": {
            "side": "short",
            "spike_ts": spike_ts,
            "trigger_px": 99.5,
            "spike_high": 101.0,
            "spike_low": 99.5,
            "z": 2.6,
            "modz": 4.0,
            "usd": 500_000.0,
            "cusum": 3.5,
            "vz": 1.4,
        },
    }
    now_ts = bos_ts + 600
    assert check_5m_bos_confirmation("BTC", base_ev, bars_5m, h4_close_ts, h4_ema, now_ts=now_ts) is not None
    assert check_5m_bos_confirmation("XAU", base_ev, bars_5m, h4_close_ts, h4_ema, now_ts=now_ts) is not None
    assert check_5m_bos_confirmation("NVDA", base_ev, bars_5m, h4_close_ts, h4_ema, now_ts=now_ts) is None
    # Inside 3h window (at +2.5h), NVDA still confirms
    bos_early = spike_ts + 5 * 1800
    bars_early = [{"time": bos_early, "open": 100.0, "high": 100.5, "low": 98.5, "close": 98.8}]
    assert check_5m_bos_confirmation("NVDA", base_ev, bars_early, h4_close_ts, h4_ema, now_ts=bos_early + 600) is not None


def test_neg_fund_veto_and_volz_15_gate(tmp_path: Path):
    from coinglass_live_3058.engine import CG3058Engine, NO_NEG_FUND_SHORT, VOL_Z_NEW_MIN
    from coinglass_live_3058.store import CG3058Store

    assert VOL_Z_NEW_MIN == 1.5
    assert NO_NEG_FUND_SHORT is True

    db_fp = tmp_path / "cg3058_nf.db"
    st = CG3058Store(db_fp)
    try:
        eng = CG3058Engine(st)
        eng._caches.clear()
        sp = eng.status_payload()
        assert sp["rules_status"]["vol_z_new_min"] == 1.5
        assert sp["rules_status"]["no_neg_fund_short"] is True

        now_i = int(time.time())
        bar_ts = now_i - (now_i % 1800) - 1800
        meta = {"sym": "BTC", "delta_sym": None, "mt5_sym": None, "dry_only": True}

        def _mk_ev(sym: str, spk_off: int, fbp):
            cts = bar_ts + spk_off
            return {
                "sym": sym, "narrative": "SHORT", "narrative_stale": False, "fund_bp": fbp,
                "confirmed": {
                    "sym": sym, "side": "short", "confirm_tf": "5m",
                    "confirm_bar_ts": cts, "spike_bar_ts": cts - 1800,
                    "entry_px": 50000.0, "sl_px": 51000.0, "tp_px": 44000.0,
                    "atr": 400.0, "short_z": 2.4, "short_modz": 3.8, "short_liq_usd": 5_000_000.0,
                    "cusum_up": 2.0, "spike_vz": 1.8, "is_ny_session": True, "session_mult": 1.0,
                    "tp_r": 6.0, "bars_ago_from_now": 0,
                },
            }

        # 1. Negative funding vetoes SHORT (zero trade rows opened, NEG_FUND_VETO event logged)
        eng._maybe_dispatch_signal(_mk_ev("BTC", 0, -0.5), meta)
        assert len(st.snapshot_tables()["trades"]) == 0
        evs = st.recent_logs(limit=10)
        assert any(e["event_type"] == "NEG_FUND_VETO" for e in evs)

        # 2. Zero funding passes
        eng._maybe_dispatch_signal(_mk_ev("ETH", -3600, 0.0), {**meta, "sym": "ETH"})
        assert len(st.snapshot_tables()["trades"]) == 1

        # 3. Missing (None) funding fails open
        eng._maybe_dispatch_signal(_mk_ev("SOL", -7200, None), {**meta, "sym": "SOL"})
        assert len(st.snapshot_tables()["trades"]) == 2
    finally:
        st.close()


def test_live_z_consistency_and_live_rule_headline(tmp_path: Path) -> None:
    """Verify autoretry single-source live_z, UI self-consistent legendZ & Cur VZ, and live-rule backtest headline."""
    from coinglass_live_3058.engine import CG3058Engine
    from coinglass_live_3058.store import CG3058Store

    ar_src = (Path(__file__).resolve().parents[2] / "scripts" / "cg_legend_autoretry.py").read_text(encoding="utf-8")
    assert 'res["live_z"] = sum(1 for v in res["panes"].values() if v.get("status") == "LIVE")' in ar_src
    assert r"Short Z\\s*[+-]?[0-9]" in ar_src

    html = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")
    assert "const totZ = zTx + zVj + zL3;" in html
    assert ">Cur VZ</th>" in html
    assert "90D Live Rule (C6)" in html
    assert "all48_live_z175_cap6" in html

    st = CG3058Store(tmp_path / "cg3058_hl.db")
    try:
        eng = CG3058Engine(st)
        eng._caches.clear()
        bh = eng.status_payload()["backtest_headline"]
        assert bh["all48_live_z175_cap6"]["tot_r"] == 150.8
        assert bh["all48_live_z175_unlim"]["tot_r"] == 364.1
        assert bh["all22_5m_z175_cap6"]["tot_r"] == 164.4
    finally:
        st.close()


def test_mt5_trail_no_redundant_sltp_modify_on_subtick_rounding(tmp_path: Path) -> None:
    """XAU #133 regression: 3660.805 rounding to 3660.81 with srv_sl already at 3662.42 must NOT spam SLTP modify."""
    from types import SimpleNamespace
    from coinglass_live_3058.engine import CG3058Engine
    from coinglass_live_3058.store import CG3058Store

    st = CG3058Store(tmp_path / "cg3058_noop.db")
    try:
        eng = CG3058Engine(st)
        eng._caches.clear()
        now_i = int(time.time())
        st.open_trade(
            signal_key="MT5:XAU:short:1", sym="XAU", side="short", venue="MT5_GUI", mode="LIVE",
            entry_px=3652.79, sl_px=3668.82, tp_px=3556.59, risk_usd=16.03,
            venue_pos_id="218370228", trail_phase="CUT_-0.50R", server_sl=3662.42, entry_spread=1.61,
        )
        tid = st.snapshot_tables()["trades"][0]["id"]
        st.update_live_trade_state(tid, sl_cur=3660.81, server_sl=3662.42, max_r=1.5028, trail_phase="CUT_-0.50R")
        sent: list[dict] = []

        class FakeMT5Noop:
            TRADE_ACTION_SLTP = 6
            TRADE_RETCODE_DONE = 10009
            def initialize(self): return True
            def shutdown(self): pass
            def account_info(self): return SimpleNamespace(login=12198074, trade_allowed=True, trade_expert=True)
            def terminal_info(self): return SimpleNamespace(trade_allowed=True)
            def positions_get(self, **kw):
                return [SimpleNamespace(ticket=218370228, symbol="XAUUSD", type=1, sl=3662.42, tp=3556.59, profit=18.0, price_current=3634.0, comment="CG3058_Z2")]
            def symbol_info(self, sym):
                return SimpleNamespace(digits=2, point=0.01, trade_tick_size=0.01, trade_stops_level=0)
            def symbol_info_tick(self, sym):
                return SimpleNamespace(bid=3634.0, ask=3634.44, time=now_i, time_msc=now_i * 1000)
            def order_send(self, req):
                sent.append(req)
                return SimpleNamespace(retcode=10009)

        eng.sync_live_mt5_trails(mt5_override=FakeMT5Noop(), now_ts=now_i)
        assert sent == []
    finally:
        st.close()


def test_strategy_perf_separates_live_and_dry_and_excludes_void(tmp_path: Path) -> None:
    st = CG3058Store(tmp_path / "cg_perf.db")
    try:
        st.open_trade(signal_key="L1", sym="BTC", side="short", venue="DELTA", mode="LIVE", entry_px=100.0, sl_px=110.0, tp_px=40.0, risk_usd=10.0, opened_ts=1000)
        st.open_trade(signal_key="L2", sym="ETH", side="short", venue="MT5_GUI", mode="LIVE", entry_px=100.0, sl_px=110.0, tp_px=40.0, risk_usd=20.0, opened_ts=1010)
        st.open_trade(signal_key="L3", sym="ADA", side="short", venue="DELTA", mode="LIVE", entry_px=100.0, sl_px=110.0, tp_px=40.0, risk_usd=10.0, opened_ts=1020)
        st.open_trade(signal_key="D1", sym="SOL", side="short", venue="DRY", mode="DRY", entry_px=100.0, sl_px=110.0, tp_px=40.0, risk_usd=15.0, opened_ts=1030)
        st.open_trade(signal_key="CT1", sym="XAU", side="long", venue="CT_LONG_DRY", mode="DRY", entry_px=100.0, sl_px=90.0, tp_px=120.0, risk_usd=7.5, opened_ts=1040)
        st.open_trade(signal_key="FZ1", sym="DOGE", side="short", venue="FUND_Z_DRY", mode="DRY", entry_px=100.0, sl_px=110.0, tp_px=40.0, risk_usd=15.0, opened_ts=1050)
        with st._lock:
            st._conn.execute("UPDATE trades SET status='CLOSED', exit_px=80.0, exit_reason='TP_HIT', realized_r=2.0, realized_usd=20.0, closed_ts=2000 WHERE signal_key='L1'")
            st._conn.execute("UPDATE trades SET status='CLOSED', exit_px=110.0, exit_reason='SL_HIT', realized_r=-1.0, realized_usd=-20.0, closed_ts=2100 WHERE signal_key='L2'")
            st._conn.execute("UPDATE trades SET status='CLOSED', exit_px=NULL, exit_reason='LIMIT_EXPIRED', realized_r=0.0, realized_usd=0.0, closed_ts=2200 WHERE signal_key='L3'")
            st._conn.execute("UPDATE trades SET status='CLOSED', exit_px=70.0, exit_reason='TP_HIT', realized_r=3.0, realized_usd=45.0, closed_ts=2300 WHERE signal_key='D1'")
            st._conn.commit()
        perf = st.snapshot_strategy_perf()["lanes"]
        assert perf["LIVE_TOTAL"]["closed_cnt"] == 2 and perf["LIVE_TOTAL"]["expired_cnt"] == 1
        assert perf["LIVE_TOTAL"]["flat_r"] == 1.0 and perf["LIVE_TOTAL"]["closed_usd"] == 0.0
        assert perf["LIVE_DELTA"]["closed_cnt"] == 1 and perf["LIVE_DELTA"]["flat_r"] == 2.0
        assert perf["LIVE_MT5"]["closed_cnt"] == 1 and perf["LIVE_MT5"]["flat_r"] == -1.0
        assert perf["DRY_TOTAL"]["open_cnt"] == 2 and perf["DRY_TOTAL"]["closed_cnt"] == 1
        assert perf["DRY_CHAMP"]["closed_cnt"] == 1 and perf["DRY_CHAMP"]["flat_r"] == 3.0
        assert perf["DRY_CT"]["open_cnt"] == 1 and perf["DRY_FZ"]["open_cnt"] == 1
        ll = st.snapshot_live_ledger()
        assert ll["n_funded"] == 2 and ll["unrec"] == 0, f"Expected LIMIT_EXPIRED excluded, got {ll}"
    finally:
        st.close()


def test_delta_partial_fill_remainder_cleanup_and_close_reconcile(tmp_path: Path) -> None:
    """Partial fills must cancel stale remainders once >=30m/trailed and reconcile closes instead of reverting to LIMIT_OPEN."""
    class FakePartialDelta:
        def __init__(self, *, pos_open: bool, rem_present: bool = True) -> None:
            self.pos_open = pos_open
            self.rem_present = rem_present
            self.deleted: list[dict] = []

        def get_public(self, path: str) -> dict:
            return {"success": True, "result": {}}

        def request(self, method: str, path: str, query: str = "", body_obj: dict | None = None) -> dict:
            if method == "GET" and path == "/v2/wallet/balances":
                return {"success": True, "result": [{"asset_symbol": "USD", "available_balance": "11.0"}]}
            if method == "GET" and path == "/v2/positions/margined":
                return {"success": True, "result": ([{"product_id": 19618, "product_symbol": "OPUSD", "size": -3200, "entry_price": "0.067", "mark_price": "0.0652", "liquidation_price": "0.072", "unrealized_pnl": "0.576"}] if self.pos_open else [])}
            if method == "GET" and path == "/v2/orders":
                ords: list[dict] = []
                if self.rem_present:
                    ords.append({
                        "id": 1810264811, "product_id": 19618, "product_symbol": "OPUSD",
                        "order_type": "limit_order", "stop_order_type": None, "side": "sell",
                        "size": 6000, "unfilled_size": 2800, "limit_price": "0.067",
                        "reduce_only": False, "state": "open", "client_order_id": "z2d_OP_1798134300",
                    })
                if self.pos_open:
                    ords.extend([
                        {"id": 1810264815, "product_id": 19618, "product_symbol": "OPUSD", "side": "buy", "order_type": "market_order", "stop_order_type": "stop_loss_order", "stop_price": "0.0659", "reduce_only": True, "state": "pending", "stop_trigger_method": "mark_price", "meta_data": {"parent_type": "position"}},
                        {"id": 1810264816, "product_id": 19618, "product_symbol": "OPUSD", "side": "buy", "order_type": "market_order", "stop_order_type": "take_profit_order", "stop_price": "0.0601", "reduce_only": True, "state": "pending", "stop_trigger_method": "mark_price", "meta_data": {"parent_type": "position"}},
                    ])
                return {"success": True, "result": ords, "meta": {"after": None}}
            if method == "GET" and path == "/v2/orders/history":
                return {"success": True, "result": [
                    {"id": 1810264815, "product_symbol": "OPUSD", "state": "closed", "stop_order_type": "stop_loss_order", "reduce_only": True, "average_fill_price": "0.0659", "updated_at": "2026-12-25T06:40:00Z", "meta_data": {"net_pnl": "0.33955808"}},
                ]}
            if method == "DELETE" and path == "/v2/orders":
                self.deleted.append(dict(body_obj or {}))
                self.rem_present = False
                return {"success": True, "result": {}}
            return {"success": False}

    st = CG3058Store(tmp_path / "cg_partial.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        now_i = 1798182000
        # 1. Open partial fill past expiry cancels stale remainder without closing position
        st.open_trade(
            signal_key="DELTA:OP:1", sym="OP", side="short", venue="DELTA", mode="LIVE",
            entry_px=0.067, sl_px=0.0681, tp_px=0.0601, risk_usd=0.6857, opened_ts=now_i - 3600,
            venue_pos_id="19618:OPUSD", sl_order_id="1810264811", trail_phase="LIMIT_OPEN",
        )
        fc1 = FakePartialDelta(pos_open=True, rem_present=True)
        r1 = eng.sync_live_delta_trails(client_override=fc1, prod_map_override={"OPUSD": {"tick_size": 0.0001}}, now_ts=now_i)
        assert r1["ok"] is True and fc1.deleted == [{"id": 1810264811, "product_id": 19618}]
        t1 = st.snapshot_tables()["trades"][0]
        assert t1["status"] == "OPEN" and t1["trail_phase"] == "LOCK_1.00R"

        # 2. If position closed earlier while unfilled remainder lingered, cancel remainder & reconcile close cleanly
        st.open_trade(
            signal_key="DELTA:OP:2", sym="OP", side="short", venue="DELTA", mode="LIVE",
            entry_px=0.067, sl_px=0.0681, tp_px=0.0601, risk_usd=0.6857, opened_ts=now_i - 3600,
            venue_pos_id="19618:OPUSD", sl_order_id="1810264811", trail_phase="LIMIT_OPEN",
        )
        with st._lock:
            st._conn.execute("UPDATE trades SET status='CLOSED' WHERE signal_key='DELTA:OP:1'")
            st._conn.commit()
        fc2 = FakePartialDelta(pos_open=False, rem_present=True)
        r2 = eng.sync_live_delta_trails(client_override=fc2, prod_map_override={"OPUSD": {"tick_size": 0.0001}}, now_ts=now_i)
        assert r2["closed"] == 1 and fc2.deleted == [{"id": 1810264811, "product_id": 19618}]
        t2 = [x for x in st.snapshot_tables()["trades"] if x["signal_key"] == "DELTA:OP:2"][0]
        assert t2["status"] == "CLOSED" and t2["exit_reason"] == "TRAIL_LOCK" and abs(t2["exit_px"] - 0.0659) < 1e-6
        assert abs(t2["realized_usd"] - 0.34) < 0.01 and t2["realized_r"] > 0.45
    finally:
        st.close()


def test_store_entry_telemetry_columns_and_migration(tmp_path: Path) -> None:
    """Legacy DBs migrate cleanly and persist all 8 entry telemetry columns."""
    import sqlite3

    dbp = tmp_path / "legacy.db"
    con = sqlite3.connect(str(dbp))
    con.execute(
        """CREATE TABLE trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signal_key TEXT UNIQUE NOT NULL,
            sym TEXT NOT NULL, side TEXT NOT NULL, venue TEXT NOT NULL, mode TEXT NOT NULL,
            entry_px REAL NOT NULL, sl_orig REAL NOT NULL, sl_cur REAL NOT NULL, tp_px REAL NOT NULL,
            risk_usd REAL NOT NULL, max_r REAL NOT NULL DEFAULT 0.0,
            realized_r REAL NOT NULL DEFAULT 0.0, realized_usd REAL NOT NULL DEFAULT 0.0,
            status TEXT NOT NULL DEFAULT 'OPEN', exit_px REAL, exit_reason TEXT,
            opened_ts INTEGER NOT NULL, closed_ts INTEGER
        )"""
    )
    con.commit()
    con.close()

    st = CG3058Store(dbp)
    try:
        cols = {r[1] for r in st._conn.execute("PRAGMA table_info(trades)").fetchall()}
        for col in ("bos_tf", "bos_bars", "risk_pct", "cost_r", "btc_r24h", "btc_de233", "size_mult", "filter_tags"):
            assert col in cols, f"Missing migrated column: {col}"
        assert st.open_trade(
            signal_key="TEL:1", sym="ETH", side="short", venue="DRY", mode="DRY",
            entry_px=1500.0, sl_px=1530.0, tp_px=1320.0, risk_usd=7.5,
            bos_tf="5m", bos_bars=1.0, risk_pct=2.0, cost_r=0.05,
            btc_r24h=1.45, btc_de233=0.62, size_mult=0.25,
            filter_tags="BTC_E233_UP,BTC_R24H_GT1,BOS_1B",
        )
        row = st.snapshot_tables()["trades"][0]
        assert row["bos_tf"] == "5m" and row["bos_bars"] == 1.0
        assert abs(row["risk_pct"] - 2.0) < 1e-6 and abs(row["cost_r"] - 0.05) < 1e-6
        assert abs(row["btc_r24h"] - 1.45) < 1e-6 and abs(row["btc_de233"] - 0.62) < 1e-6
        assert abs(row["size_mult"] - 0.25) < 1e-6
        assert row["filter_tags"] == "BTC_E233_UP,BTC_R24H_GT1,BOS_1B"
    finally:
        st.close()


def test_soft3_regime_throttle_and_btc_telemetry(tmp_path: Path) -> None:
    """SOFT3_FL25 scales shorts by 0.5x per flag (floor 0.25x), fails open on None, ignores longs, and logs telemetry."""
    from coinglass_live_3058.engine import compute_soft_regime_mult

    assert compute_soft_regime_mult(None, None, None, side="short") == (1.0, [])
    assert compute_soft_regime_mult(-1.2, 0.4, 2.0, side="short") == (1.0, [])
    assert compute_soft_regime_mult(0.5, 0.4, 2.0, side="short") == (0.5, ["BTC_E233_UP"])
    assert compute_soft_regime_mult(0.5, 1.8, 2.0, side="short") == (0.25, ["BTC_E233_UP", "BTC_R24H_GT1"])
    assert compute_soft_regime_mult(0.5, 1.8, 1.0, side="short") == (0.25, ["BTC_E233_UP", "BTC_R24H_GT1", "BOS_1B"])
    assert compute_soft_regime_mult(1.0, 3.0, 1.0, side="long") == (1.0, [])

    st = CG3058Store(tmp_path / "cg_soft3.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        eng._caches.clear()
        # Build 60 causal BTC 30m candles: 24h return +2.0% (50000 -> 51000), H4 EMA233 = 50500 (+0.99% above)
        t0 = 1798100000 - (1798100000 % 1800)
        btc_cs = []
        for i in range(60):
            px = 50000.0 + (1000.0 * max(0, i - 10) / 48.0) if i < 58 else 51000.0
            if i == 59:
                px = 51000.0
            btc_cs.append({"time": t0 + i * 1800, "open": px, "high": px + 50, "low": px - 50, "close": px, "qvol": 1e6})
        confirm_ts = t0 + 59 * 1800
        eng._caches["BTC"] = {"candles": btc_cs, "h4_ts": [confirm_ts], "h4_ema": [50500.0]}
        tel = eng._btc_regime_telemetry(confirm_ts, bar_sec=1800)
        assert tel["btc_r30"] is not None and abs(tel["btc_r30"]) < 0.01
        assert tel["btc_r24h"] is not None and tel["btc_r24h"] > 1.5
        assert tel["btc_de233"] is not None and tel["btc_de233"] > 0.5

        ev = {
            "narrative": "SHORT", "narrative_stale": False, "fund_bp": 1.0,
            "confirmed": {
                "sym": "ETH", "side": "short", "confirm_tf": "5m",
                "confirm_bar_ts": confirm_ts + 300, "spike_bar_ts": confirm_ts - 1800,
                "entry_px": 1500.0, "sl_px": 1530.0, "tp_px": 1320.0, "atr": 12.0,
                "short_z": 2.2, "short_modz": 3.0, "short_liq_usd": 1e6, "cusum_up": 0.5,
                "spike_vz": 1.8, "session_mult": 1.0, "tp_r": 6.0, "bars_ago_from_now": 0,
            },
        }
        eng._maybe_dispatch_signal(ev, {"sym": "ETH", "dry_only": True})
        t_row = st.snapshot_tables()["trades"][0]
        assert t_row["bos_tf"] == "5m" and t_row["bos_bars"] == 1.0
        assert abs(t_row["risk_pct"] - 2.0) < 1e-4 and abs(t_row["cost_r"] - 0.05) < 1e-4
        assert abs(t_row["size_mult"] - 0.25) < 1e-6
        assert "BTC_E233_UP" in t_row["filter_tags"] and "BTC_R24H_GT1" in t_row["filter_tags"] and "BOS_1B" in t_row["filter_tags"]
        # DRY base 15.0 * NY 1.0 * vz 1.25 * SOFT3 0.25 = 4.69
        assert abs(t_row["risk_usd"] - 4.69) < 1e-6
    finally:
        st.close()


def test_market_liq_imbalance_and_sqz_veto_gate(tmp_path: Path) -> None:
    """MKT_IMB_24H > +0.30 (>=12 active assets) vetoes new shorts; <=+0.30 allows and persists mkt_imb_24h."""
    from coinglass_live_3058.engine import compute_market_liq_imbalance

    now_i = int(time.time())
    t0 = now_i - (now_i % 1800) - 52 * 1800
    confirm_ts = t0 + 50 * 1800

    def _mk_cache(s_val: float, l_val: float, future_s: float = 0.0) -> dict:
        cs = [
            {"time": t0 + i * 1800, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "qvol": 1e6, "short_liq": s_val, "long_liq": l_val}
            for i in range(51)
        ]
        # Future unclosed bar must be ignored causally
        cs.append({"time": t0 + 51 * 1800, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "qvol": 1e6, "short_liq": future_s, "long_liq": 0.0})
        return {"candles": cs, "h4_ts": [], "h4_ema": []}

    # Warmup (<12 assets) fails open
    small = {"BTC": _mk_cache(1000.0, 100.0)}
    w_res = compute_market_liq_imbalance(small, confirm_ts=confirm_ts, bar_sec=1800)
    assert w_res["regime"] == "WARMUP" and w_res["assets_with_liq_24h"] == 1

    # 14 assets: short liq dominates (+0.60) -> SHORT_SQZ_VETO
    syms = ["BTC", "ETH"] + [f"A{i}" for i in range(12)]
    sqz_caches = {s: _mk_cache(800.0, 200.0, future_s=1e9) for s in syms}
    r_sqz = compute_market_liq_imbalance(sqz_caches, confirm_ts=confirm_ts, bar_sec=1800)
    assert r_sqz["regime"] == "SHORT_SQZ_VETO"
    assert abs(r_sqz["imb_24h"] - 0.6) < 1e-4 and abs(r_sqz["imb_12h"] - 0.6) < 1e-4
    assert abs(r_sqz["alt_imb_24h"] - 0.6) < 1e-4 and r_sqz["sdom_24h"] == 1.0
    assert r_sqz["assets_with_liq_24h"] == 14

    st = CG3058Store(tmp_path / "cg_mktsqz.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        eng._caches = sqz_caches
        ev = {
            "narrative": "SHORT", "narrative_stale": False, "fund_bp": 1.0,
            "confirmed": {
                "sym": "SOL", "side": "short", "confirm_tf": "30m",
                "confirm_bar_ts": confirm_ts, "spike_bar_ts": confirm_ts - 3600,
                "entry_px": 60.0, "sl_px": 61.5, "tp_px": 51.0, "atr": 0.5,
                "short_z": 2.4, "short_modz": 4.0, "short_liq_usd": 5e5, "cusum_up": 1.0,
                "spike_vz": 1.8, "session_mult": 1.0, "tp_r": 6.0, "bars_ago_from_now": 0,
            },
        }
        eng._maybe_dispatch_signal(ev, {"sym": "SOL", "dry_only": True})
        assert st.snapshot_tables()["summary"]["open_count"] == 0
        assert any(e["event_type"] == "MKT_SQZ_VETO" for e in st.recent_logs(5))

        # Flip to balanced/bear flow (-0.20) -> trade allowed and mkt_imb_24h persisted!
        eng._caches = {s: _mk_cache(400.0, 600.0) for s in syms}
        ev2 = {**ev, "confirmed": {**ev["confirmed"], "sym": "AVAX"}}
        eng._maybe_dispatch_signal(ev2, {"sym": "AVAX", "dry_only": True})
        rows = st.snapshot_tables()["trades"]
        assert len(rows) == 1 and rows[0]["sym"] == "AVAX"
        assert rows[0]["mkt_imb_24h"] is not None and abs(rows[0]["mkt_imb_24h"] - (-0.2)) < 1e-4
    finally:
        st.close()


def test_h4_bidir_and_perpdisc_bidirectional_shadow_sleeves(tmp_path: Path) -> None:
    """Zero-lookahead H4-Bidir (Long VOLT no-BE + Short BE) & PerpDisc (EX_OIL narrative-free) + UI/store isolation."""
    from coinglass_live_3058.engine import (
        evaluate_h4_donchian_bidir,
        evaluate_perpdisc_pre,
        evaluate_perpdisc_short,
        extract_btc_h4_bull_ts,
        check_5m_bos_confirmation,
    )
    from coinglass_live_3058.store import H4_BIDIR_MAX_HOLD_SEC

    # 1. Build 220 deterministic closed 4H bars with BTC uptrend -> Long Donchian20 breakout on ETH + VOLT
    h4_now = 1800000000 - (1800000000 % 14400) + 1800  # inside next 4h bar
    cur_closed_open = (h4_now // 14400) * 14400 - 14400
    base4 = cur_closed_open - 219 * 14400
    btc_h4 = [
        {"time": base4 + k * 14400, "open": 40000.0 + k * 25.0, "high": 40100.0 + k * 25.0, "low": 39900.0 + k * 25.0, "close": 40050.0 + k * 25.0}
        for k in range(220)
    ]
    # Append future unclosed bar that MUST be ignored
    btc_h4.append({"time": cur_closed_open + 14400, "open": 1000.0, "high": 1000.0, "low": 1000.0, "close": 1000.0})
    btc_bull = extract_btc_h4_bull_ts(btc_h4, now_ts=h4_now)
    assert cur_closed_open in btc_bull and (cur_closed_open + 14400) not in btc_bull

    eth_h4 = [
        {"time": base4 + k * 14400, "open": 1500.0 + k * 1.0, "high": 1510.0 + k * 1.0, "low": 1490.0 + k * 1.0, "close": 1505.0 + k * 1.0}
        for k in range(219)
    ]
    eth_h4.append({"time": cur_closed_open, "open": 1720.0, "high": 1785.0, "low": 1715.0, "close": 1775.0})
    res_l = evaluate_h4_donchian_bidir("ETH", eth_h4, btc_bull, now_ts=h4_now)
    c_l = res_l["h4_confirmed"]
    assert c_l is not None and c_l["side"] == "long" and c_l["model"] == "4H_DON20_MAJ_L_VOLT"
    assert abs((c_l["tp_px"] - c_l["entry_px"]) / (c_l["entry_px"] - c_l["sl_px"]) - 8.0) < 1e-6
    assert 7.5 <= c_l["risk_usd"] <= 22.5
    # Non-major asset (UNI) MUST NOT fire H4_DON20 Long breakout
    assert evaluate_h4_donchian_bidir("UNI", eth_h4, btc_bull, now_ts=h4_now)["h4_confirmed"] is None

    # Short Donchian40 breakdown fires on ANY asset regardless of BTC bull
    alt_down = [
        {"time": base4 + k * 14400, "open": 100.0 - k * 0.1, "high": 101.0 - k * 0.1, "low": 99.0 - k * 0.1, "close": 100.0 - k * 0.1}
        for k in range(219)
    ]
    alt_down.append({"time": cur_closed_open, "open": 78.0, "high": 78.5, "low": 73.0, "close": 74.0})
    res_s = evaluate_h4_donchian_bidir("ONDO", alt_down, set(), now_ts=h4_now)
    c_s = res_s["h4_confirmed"]
    assert c_s is not None and c_s["side"] == "short" and c_s["model"] == "4H_DON40_S_BE"

    # 2. PerpDisc pre-screen excludes CL/BZ, catches perp-discount wick exhaustion & confirms via causal 5m BOS above EMA233
    m30_now = 1797696000 + 600
    base30 = (m30_now // 1800) * 1800 - 65 * 1800
    cs_pd = []
    for k in range(65):
        t30 = base30 + k * 1800
        if k == 63:
            # +4% rally in 48 bars, new 6-bar high, upper wick >= 0.45
            cs_pd.append({"time": t30, "open": 103.0, "high": 108.0, "low": 102.5, "close": 103.5, "qvol": 4e6, "short_liq": 0.0, "long_liq": 0.0})
        elif k == 64:
            # BOS breakdown below spike low 102.5
            cs_pd.append({"time": t30, "open": 103.4, "high": 103.6, "low": 101.5, "close": 101.9, "qvol": 3e6, "short_liq": 0.0, "long_liq": 0.0})
        else:
            cs_pd.append({"time": t30, "open": 99.0 + (k % 3) * 0.2, "high": 99.5 + (k % 3) * 0.2, "low": 98.5, "close": 99.2 + (k % 3) * 0.1, "qvol": 1e6 + (k % 4) * 1e5, "short_liq": 0.0, "long_liq": 0.0})
    assert evaluate_perpdisc_pre("CL", cs_pd, now_ts=m30_now) == []
    hits = evaluate_perpdisc_pre("SOL", cs_pd, now_ts=m30_now)
    spike30_ts = base30 + 63 * 1800
    assert spike30_ts in hits
    pd_res = evaluate_perpdisc_short("SOL", cs_pd, {spike30_ts: (1_200_000.0, -7.5)}, now_ts=m30_now)
    c_pd = pd_res["pd_confirmed"]
    assert c_pd is not None and c_pd["side"] == "short" and abs((c_pd["entry_px"] - c_pd["tp_px"]) / (c_pd["sl_px"] - c_pd["entry_px"]) - 4.0) < 1e-6

    # Also verify check_5m_bos_confirmation allows bull-regime PerpDisc when narrative_gate=False & require_ema233_trend=False
    cs_pd_watch_only = cs_pd[:-1]
    w_res = evaluate_perpdisc_short("SOL", cs_pd_watch_only, {spike30_ts: (1_200_000.0, -7.5)}, now_ts=m30_now)
    assert w_res["pd_watch"] is not None
    bars_5m = [{"time": spike30_ts + 1800 + b * 300, "open": 103.0, "high": 103.2, "low": 101.8, "close": 102.0} for b in range(2)]
    cfm5_pd = check_5m_bos_confirmation(
        "SOL", {"watch": w_res["pd_watch"], "confirmed": None, "narrative": "MIXED", "narrative_stale": False, "atr": 1.0},
        bars_5m, [base30 + 63 * 1800], [80.0],  # close 102 > EMA233 80 must still pass!
        r0b_pct=0.0, tp_r=4.0, narrative_gate=False, require_ema233_trend=False, now_ts=spike30_ts + 2500,
    )
    assert cfm5_pd is not None and cfm5_pd["confirm_tf"] == "5m" and cfm5_pd["entry_px"] == 102.0

    # 3. Store isolation + fail-closed KV defaults + H4 Long no-1.5R BE vs Short 1.5R BE + /api/toggle & /api/performance
    st = CG3058Store(tmp_path / "cg_bidir.db")
    try:
        assert st.get_kv("h4_bidir_exec_enabled") is False
        assert st.get_kv("perpdisc_exec_enabled") is False
        eng = CG3058Engine(st, summary_path=tmp_path / "none_bd.json")
        dispatched: list[str] = []
        eng._dispatch_delta = lambda *a, **kw: dispatched.append("D")  # type: ignore[method-assign]
        eng._dispatch_mt5_gui = lambda *a, **kw: dispatched.append("M")  # type: ignore[method-assign]

        st.open_trade(signal_key="CHAMP:BTC:short:1", sym="BTC", side="short", venue="DRY", mode="DRY", entry_px=50000.0, sl_px=51000.0, tp_px=44000.0, risk_usd=15.0, opened_ts=1000)
        st.open_trade(signal_key="H4_BIDIR:ETH:long:1", sym="ETH", side="long", venue="H4_BIDIR_DRY", mode="DRY", entry_px=100.0, sl_px=90.0, tp_px=180.0, risk_usd=15.0, opened_ts=1000)
        st.open_trade(signal_key="H4_BIDIR:ONDO:short:1", sym="ONDO", side="short", venue="H4_BIDIR_DRY", mode="DRY", entry_px=100.0, sl_px=110.0, tp_px=20.0, risk_usd=15.0, opened_ts=1000)
        st.open_trade(signal_key="PERPDISC:SOL:short:1", sym="SOL", side="short", venue="PERPDISC_DRY", mode="DRY", entry_px=100.0, sl_px=110.0, tp_px=60.0, risk_usd=15.0, opened_ts=1000)

        # At +1.6R, H4 Long has NO BE choke (INITIAL), whereas H4 Short locks +0.05R (99.5) via H4_SHORT_PRE_RUNGS!
        st.update_open_trades_step3({
            "ETH": {"high": 116.0, "low": 99.0, "close": 115.0, "atr": 1.0, "atr_h4": 3.0},
            "ONDO": {"high": 101.0, "low": 84.0, "close": 85.0, "atr": 1.0, "atr_h4": 3.0},
        }, now_ts=5000)
        by_sym = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert by_sym["ETH"]["trail_phase"] == "INITIAL" and by_sym["ETH"]["sl_cur"] == 90.0
        assert by_sym["ONDO"]["trail_phase"] == "LOCK_0.05R" and abs(by_sym["ONDO"]["sl_cur"] - 99.5) < 1e-6

        # H4 Long at +3.0R trails using atr_h4=3.0 (best 130 - 3.25*3 = 120.25 -> +2.025R!), NOT m30 atr=1.0
        st.update_open_trades_step3({"ETH": {"high": 130.0, "low": 115.0, "close": 128.0, "atr": 1.0, "atr_h4": 3.0}}, now_ts=9000)
        by_sym = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert abs(by_sym["ETH"]["sl_cur"] - 120.25) < 1e-6

        # 30d time-stop closes H4_BIDIR_DRY cleanly
        st.update_open_trades_step3({"ONDO": {"high": 90.0, "low": 82.0, "close": 86.0, "atr_h4": 3.0}}, now_ts=1000 + H4_BIDIR_MAX_HOLD_SEC + 10)
        by_sym = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert by_sym["ONDO"]["status"] == "CLOSED" and by_sym["ONDO"]["exit_reason"] == "H4_TIME_30D"

        # Champion C DRY summary completely isolates H4_BIDIR_DRY and PERPDISC_DRY
        sm = st.snapshot_summary()
        assert sm["open_count"] == 1 and sm["dry_open_count"] == 1
        assert sm["h4_bidir_open_count"] == 1 and sm["h4_bidir_closed_count"] == 1
        assert sm["perpdisc_open_count"] == 1
        perf = st.snapshot_strategy_perf()
        assert "DRY_H4" in perf["lanes"] and "DRY_PD" in perf["lanes"]
        assert perf["lanes"]["DRY_H4"]["open_cnt"] == 1 and perf["lanes"]["DRY_H4"]["closed_cnt"] == 1

        # Status + toggle endpoints expose new fields & require confirm=true
        st_pay = eng.status_payload()
        assert "h4_bidir_status" in st_pay and "perpdisc_status" in st_pay
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng, st))
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            for vn in ("h4_bidir", "perpdisc"):
                req_ok = urllib.request.Request(f"http://127.0.0.1:{port}/api/toggle", data=json.dumps({"venue": vn, "enabled": True, "confirm": True}).encode(), headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req_ok, timeout=5) as r:
                    assert json.loads(r.read().decode("utf-8"))["enabled"] is True
        finally:
            srv.shutdown()
        assert dispatched == []
    finally:
        st.close()


def test_sp_ema1597_dry_shadow_lane(tmp_path: Path) -> None:
    """Zero-lookahead SP_EMA1597_30M_BOS (19 validated crypto only), USER_TRAIL, store/API isolation."""
    from coinglass_live_3058.engine import (
        SP_EMA1597_MODEL,
        SP_EMA1597_SYMS_19,
        compute_ema1597_seeded,
        evaluate_sp_ema1597_pre,
        evaluate_sp_ema1597_30m,
    )
    from coinglass_live_3058.store import SP_EMA1597_MAX_HOLD_SEC, compute_user_trail

    # 1. USER_TRAIL exact math (long & short, monotonic, safe-side)
    sl, mr, ph, imp = compute_user_trail(side="long", entry_px=100.0, sl_orig=90.0, sl_cur=90.0, fav_px=114.0, cur_px=113.0)
    assert sl == 90.0 and ph == "INITIAL" and imp is False and abs(mr - 1.4) < 1e-6
    sl, mr, ph, imp = compute_user_trail(side="long", entry_px=100.0, sl_orig=90.0, sl_cur=90.0, fav_px=116.0, max_r_seen=mr, cur_px=115.0)
    assert abs(sl - 105.0) < 1e-6 and ph == "LOCK_0.50R" and imp is True
    sl, mr, ph, imp = compute_user_trail(side="long", entry_px=100.0, sl_orig=90.0, sl_cur=sl, fav_px=126.0, max_r_seen=mr, cur_px=125.0)
    assert abs(sl - 121.0) < 1e-6 and ph == "LOCK_2.10R" and imp is True
    # Pullback must NEVER widen SL
    sl2, mr2, _, imp2 = compute_user_trail(side="long", entry_px=100.0, sl_orig=90.0, sl_cur=sl, fav_px=118.0, max_r_seen=mr, cur_px=117.0)
    assert sl2 == sl and imp2 is False and abs(mr2 - 2.6) < 1e-6
    # Short symmetry + safe-side guard
    sls, _, phs, imps = compute_user_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=110.0, fav_px=84.0, cur_px=85.0)
    assert abs(sls - 95.0) < 1e-6 and phs == "LOCK_0.50R" and imps is True
    sls_blk, _, _, imps_blk = compute_user_trail(side="short", entry_px=100.0, sl_orig=110.0, sl_cur=110.0, fav_px=84.0, cur_px=96.0)
    assert sls_blk == 110.0 and imps_blk is False

    # 2. Universe guard: exact verified L1 SP_21 crypto assets (AVAX/BCH/ETC/ZEC/APT/CL/XAU excluded)
    assert len(SP_EMA1597_SYMS_19) == 21
    assert "BTC" in SP_EMA1597_SYMS_19 and "ETH" in SP_EMA1597_SYMS_19
    for ns in ("SUI", "ARB", "INJ", "SEI", "OP", "XLM"):
        assert ns in SP_EMA1597_SYMS_19
    for ex in ("AVAX", "BCH", "APT", "CL", "XAU"):
        assert ex not in SP_EMA1597_SYMS_19

    # Build 60 closed 30m bars with valid liquidation baseline
    now_ts = 1798210000
    last_open = (now_ts // 1800) * 1800 - 1800
    base = last_open - 59 * 1800

    # 2a. SHORT setup (downtrend so confirm RSI<48; spike at bar 58 with oi_chg4>0, BOS below spike low at bar 59)
    cs_s = []
    for k in range(60):
        t = base + k * 1800
        px = 120.0 - k * 0.4
        if k == 58:
            # Upper wick = (px+3 - (px-1)) / (px+3 - (px-3)) = 4/6 = 0.667 >= 0.35
            cs_s.append({"time": t, "open": px - 2.0, "high": px + 3.0, "low": px - 3.0, "close": px - 1.0, "short_liq": 5_000_000.0, "long_liq": 1000.0})
        elif k == 59:
            cs_s.append({"time": t, "open": px - 2.0, "high": px - 1.5, "low": px - 5.0, "close": px - 4.5, "short_liq": 50_000.0, "long_liq": 1000.0})
        else:
            cs_s.append({"time": t, "open": px + 0.3, "high": px + 0.6, "low": px - 0.5, "close": px, "short_liq": 100_000.0 + (k % 5) * 10_000.0, "long_liq": 100_000.0 + (k % 5) * 10_000.0})
    t_sp = base + 58 * 1800
    t_cf = base + 59 * 1800
    assert evaluate_sp_ema1597_pre("APT", cs_s, now_ts=now_ts) == []
    assert evaluate_sp_ema1597_pre("CL", cs_s, now_ts=now_ts) == []
    assert t_sp in evaluate_sp_ema1597_pre("BTC", cs_s, now_ts=now_ts)

    ctx_s = {t_sp: {"oi_chg4": 0.9}, t_cf: {"oi_chg4": -0.8}}
    ema_s = compute_ema1597_seeded(cs_s, seed_ts=base - 1800, seed_ema=115.0)
    res_s = evaluate_sp_ema1597_30m("BTC", cs_s, ctx_s, ema_s, {t_cf: -6.0}, now_ts=now_ts)
    cs_ok = res_s["sp_confirmed"]
    assert cs_ok is not None and cs_ok["side"] == "short" and cs_ok["model"] == SP_EMA1597_MODEL
    assert cs_ok["bars_ago_from_now"] == 0 and cs_ok["tp_r"] == 6.0 and cs_ok["oi_chg4_cf"] == -0.8
    assert abs((cs_ok["entry_px"] - cs_ok["tp_px"]) / (cs_ok["sl_px"] - cs_ok["entry_px"]) - 6.0) < 1e-6

    # Reject short if confirm-bar OI is NOT flushing (oi_chg4 > -0.5%) or BTC > -5%
    ctx_s_bad_oi = {t_sp: {"oi_chg4": 0.9}, t_cf: {"oi_chg4": 0.2}}
    assert evaluate_sp_ema1597_30m("BTC", cs_s, ctx_s_bad_oi, ema_s, {t_cf: -6.0}, now_ts=now_ts)["sp_confirmed"] is None
    res_s_blk = evaluate_sp_ema1597_30m("BTC", cs_s, ctx_s, ema_s, {t_cf: -4.2}, now_ts=now_ts)
    assert res_s_blk["sp_confirmed"] is None

    # 2b. LONG setup (uptrend so confirm RSI>52; spike oi_chg4>0 at bar 58, BOS + OI flush <=0 at bar 59)
    cs_l = []
    for k in range(60):
        t = base + k * 1800
        px = 100.0 + k * 0.6
        if k == 58:
            cs_l.append({"time": t, "open": px, "high": px + 1.0, "low": px - 3.0, "close": px - 0.5, "short_liq": 10_000.0, "long_liq": 5_000_000.0})
        elif k == 59:
            cs_l.append({"time": t, "open": px, "high": px + 2.5, "low": px - 0.5, "close": px + 2.0, "short_liq": 10_000.0, "long_liq": 50_000.0})
        else:
            cs_l.append({"time": t, "open": px - 0.3, "high": px + 0.5, "low": px - 0.6, "close": px, "short_liq": 100_000.0 + (k % 5) * 10_000.0, "long_liq": 100_000.0 + (k % 5) * 10_000.0})
    ema_l = compute_ema1597_seeded(cs_l, seed_ts=base - 1800, seed_ema=90.0)
    ctx_l_ok = {t_sp: {"oi_chg4": 1.2}, t_cf: {"oi_chg4": -0.4}}
    res_l = evaluate_sp_ema1597_30m("ETH", cs_l, ctx_l_ok, ema_l, {t_cf: 2.0}, now_ts=now_ts)
    assert res_l["sp_confirmed"] is not None and res_l["sp_confirmed"]["side"] == "long" and res_l["sp_confirmed"]["oi_chg4_cf"] == -0.4
    # Reject neg oi_chg4 at spike, positive oi_chg4 (>0) at confirm, or BTC below EMA1597
    ctx_l_bad_oi = {t_sp: {"oi_chg4": -0.5}, t_cf: {"oi_chg4": -0.4}}
    ctx_l_bad_cf_oi = {t_sp: {"oi_chg4": 1.2}, t_cf: {"oi_chg4": 0.4}}
    assert evaluate_sp_ema1597_30m("ETH", cs_l, ctx_l_bad_oi, ema_l, {t_cf: 2.0}, now_ts=now_ts)["sp_confirmed"] is None
    assert evaluate_sp_ema1597_30m("ETH", cs_l, ctx_l_bad_cf_oi, ema_l, {t_cf: 2.0}, now_ts=now_ts)["sp_confirmed"] is None
    assert evaluate_sp_ema1597_30m("ETH", cs_l, ctx_l_ok, ema_l, {t_cf: -4.4}, now_ts=now_ts)["sp_confirmed"] is None

    # 3. Store isolation + fail-closed KV + USER_TRAIL + SP_TIME_5D + /api/toggle confirm
    st = CG3058Store(tmp_path / "cg_sp1597.db")
    try:
        assert st.get_kv("sp_ema1597_exec_enabled") is False
        assert st.get_kv("sp_ema1597_only_mode") is False
        eng = CG3058Engine(st, summary_path=tmp_path / "none_sp.json")
        dispatched: list[str] = []
        eng._dispatch_delta = lambda *a, **kw: dispatched.append("D")  # type: ignore[method-assign]
        eng._dispatch_mt5_gui = lambda *a, **kw: dispatched.append("M")  # type: ignore[method-assign]

        st.open_trade(signal_key="CHAMP:BTC:short:1", sym="BTC", side="short", venue="DRY", mode="DRY", entry_px=50000.0, sl_px=51000.0, tp_px=44000.0, risk_usd=15.0, opened_ts=1000)
        st.open_trade(signal_key="SP_EMA1597:ETH:long:1", sym="ETH", side="long", venue="SP_EMA1597_DRY", mode="DRY", entry_px=100.0, sl_px=90.0, tp_px=180.0, risk_usd=15.0, opened_ts=1000)
        st.open_trade(signal_key="SP_EMA1597:SOL:short:1", sym="SOL", side="short", venue="SP_EMA1597_DRY", mode="DRY", entry_px=100.0, sl_px=110.0, tp_px=20.0, risk_usd=15.0, opened_ts=1000)

        # CHAND_3.25_TP8: NO early 1.5R choke! At +1.6R, stays INITIAL (sl=90.0)
        st.update_open_trades_step3({"ETH": {"high": 116.0, "low": 99.0, "close": 115.0, "atr": 2.0}}, now_ts=5000)
        by_sym = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert by_sym["ETH"]["trail_phase"] == "INITIAL" and abs(by_sym["ETH"]["sl_cur"] - 90.0) < 1e-6

        # At +2.8R (best=128.0, atr=2.0 -> 128 - 3.25*2 = 121.5 = +2.15R > floor +0.50R)
        st.update_open_trades_step3({"ETH": {"high": 128.0, "low": 114.0, "close": 127.0, "atr": 2.0}}, now_ts=9000)
        by_sym = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert by_sym["ETH"]["trail_phase"] == "LOCK_2.15R" and abs(by_sym["ETH"]["sl_cur"] - 121.5) < 1e-6

        # Floor +0.35R check (aligned with L1_live_4h_mkt030 backtest floor_r=0.35) on wide ATR short: best=78.0 (+2.2R), atr=6.0 -> 78+19.5=97.5 > floor 96.5 -> locks 96.5!
        st.update_open_trades_step3({"SOL": {"high": 102.0, "low": 78.0, "close": 80.0, "atr": 6.0}}, now_ts=9500)
        by_sym = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert by_sym["SOL"]["trail_phase"] == "LOCK_0.35R" and abs(by_sym["SOL"]["sl_cur"] - 96.5) < 1e-6

        st.update_open_trades_step3({"SOL": {"high": 94.0, "low": 82.0, "close": 86.0, "atr": 6.0}}, now_ts=1000 + SP_EMA1597_MAX_HOLD_SEC + 10)
        by_sym = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert by_sym["SOL"]["status"] == "CLOSED" and by_sym["SOL"]["exit_reason"] == "SP_TIME_5D"

        sm = st.snapshot_summary()
        assert sm["open_count"] == 1 and sm["dry_open_count"] == 1
        assert sm["sp_ema1597_open_count"] == 1 and sm["sp_ema1597_closed_count"] == 1
        perf = st.snapshot_strategy_perf()
        assert "DRY_SP" in perf["lanes"] and perf["lanes"]["DRY_SP"]["open_cnt"] == 1 and perf["lanes"]["DRY_SP"]["closed_cnt"] == 1
        assert "sp_ema1597_status" in eng.status_payload()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng, st))
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            req_no = urllib.request.Request(f"http://127.0.0.1:{port}/api/toggle", data=json.dumps({"venue": "sp_ema1597", "enabled": True}).encode(), headers={"Content-Type": "application/json"}, method="POST")
            try:
                urllib.request.urlopen(req_no, timeout=5)
                raise AssertionError("expected HTTP 400 without confirm=true")
            except urllib.error.HTTPError as e:
                assert e.code == 400
            req_ok = urllib.request.Request(f"http://127.0.0.1:{port}/api/toggle", data=json.dumps({"venue": "sp_ema1597", "enabled": True, "confirm": True}).encode(), headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req_ok, timeout=5) as r:
                assert json.loads(r.read().decode("utf-8"))["enabled"] is True
            # sp_ema1597_only toggles WITHOUT confirm and reflects in status_payload
            req_only = urllib.request.Request(f"http://127.0.0.1:{port}/api/toggle", data=json.dumps({"venue": "sp_ema1597_only", "enabled": True}).encode(), headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req_only, timeout=5) as r:
                assert json.loads(r.read().decode("utf-8"))["enabled"] is True
            assert eng.status_payload()["rules_status"]["sp_ema1597_only_mode"] is True
            sp_hd = eng.status_payload()["backtest_headline"]["sp_ema1597_522d"]
            assert sp_hd["span"] == 2200 and sp_hd["trend_filter"] == "SMA2200 (45.8d)"
            assert sp_hd["tot_r"] == 316.5 and sp_hd["pf"] == 1.94 and sp_hd["tot_r_20bp"] == 200.1
            assert sp_hd["universe"] == 25 and sp_hd["max_conc"] == 8
            assert sp_hd["mc_p_gt0"] == 100.0 and sp_hd["mc_dd_p95"] == -18.6
            assert sp_hd["all33_funded_tot_r"] == 309.5 and sp_hd["all33_dsr_m400"] == 85.2
            # Verify compute_sma_seeded exact arithmetic mean, live override, and fail-closed < span
            from coinglass_live_3058.engine import compute_sma_seeded
            assert compute_sma_seeded([{"time": 1800, "close": 100.0}], span=5) == {}
            sma_out = compute_sma_seeded(
                [{"time": 7200, "close": 20.0}, {"time": 9000, "close": 30.0}],
                span=4,
                hist_closes={1800: 10.0, 3600: 10.0, 5400: 10.0, 7200: 999.0},
            )
            assert abs(sma_out[7200] - 12.5) < 1e-9 and abs(sma_out[9000] - 17.5) < 1e-9
            req_only_off = urllib.request.Request(f"http://127.0.0.1:{port}/api/toggle", data=json.dumps({"venue": "sp_ema1597_only", "enabled": False}).encode(), headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req_only_off, timeout=5) as r:
                assert json.loads(r.read().decode("utf-8"))["enabled"] is False
            assert eng.status_payload()["rules_status"]["sp_ema1597_only_mode"] is False
        finally:
            srv.shutdown()
        assert dispatched == []
        # Verify live routing fires ONLY when BOTH sp_ema1597_exec_enabled AND venue exec flag are True,
        # and MT5 excludes wide-spread crypto (e.g., ADA/LTC/XRP) while allowing BTC/ETH/XLM!
        st.set_kv("sp_ema1597_exec_enabled", True)
        st.set_kv("delta_exec_enabled", True)
        st.set_kv("mt5_exec_enabled", True)
        ev_live_btc = {"sp_confirmed": {**cs_ok, "bars_ago_from_now": 0, "confirm_bar_ts": t_cf + 3600, "spike_bar_ts": t_sp + 3600}}
        eng._maybe_dispatch_sp_ema1597(ev_live_btc, {"sym": "BTC", "delta_sym": "BTCUSD", "mt5_sym": "BTCUSD"})
        assert dispatched == ["D", "M"]
        ev_live_ada = {"sp_confirmed": {**cs_ok, "sym": "ADA", "bars_ago_from_now": 0, "confirm_bar_ts": t_cf + 7200, "spike_bar_ts": t_sp + 7200}}
        eng._maybe_dispatch_sp_ema1597(ev_live_ada, {"sym": "ADA", "delta_sym": "ADAUSD", "mt5_sym": "ADAUSD"})
        assert dispatched == ["D", "M", "D"]  # ADA blocked on MT5 (293bp spread)
    finally:
        st.close()


def test_brk4h_s275_multiwatch_store_and_dual_gate(tmp_path: Path) -> None:
    """BRK4H_S275_4H_MULTIWATCH: consT drops weak-vol break, fires vol>sp with 3.5xATR/FIXED_2R, dual-gate live."""
    from coinglass_live_3058.engine import (
        BRK4H_BAR_SEC,
        BRK4H_SYMS_33,
        evaluate_brk4h_s275,
    )
    from coinglass_live_3058.store import BRK4H_MAX_HOLD_SEC

    assert len(BRK4H_SYMS_33) == 33
    assert "BTC" in BRK4H_SYMS_33 and "TAO" in BRK4H_SYMS_33 and "TIA" in BRK4H_SYMS_33

    # Build 45 closed 4H bars (360 closed 30m bars) on BTC: gentle downtrend <= SMA275
    t0 = 1760000000 - (1760000000 % BRK4H_BAR_SEC)
    candles_m30 = []
    hist_m30 = {}
    # Seed 280 prior 4H bars at close=200.0 so SMA275 ~ 200.0 while price trades near 100.0 (short ready!)
    for k in range(280):
        tb = t0 - (280 - k) * BRK4H_BAR_SEC
        for s_i in range(8):
            hist_m30[tb + s_i * 1800] = 200.0

    def _add_h4(b_idx: int, o: float, h: float, lo: float, c: float, qv: float, slq: float, llq: float) -> None:
        tb = t0 + b_idx * BRK4H_BAR_SEC
        for s_i in range(8):
            candles_m30.append({
                "time": tb + s_i * 1800,
                "open": o if s_i == 0 else c,
                "high": h if s_i == 0 else max(o, c),
                "low": lo if s_i == 0 else min(o, c),
                "close": c,
                "qvol": qv / 8.0,
                "short_liq": slq / 8.0,
                "long_liq": llq / 8.0,
            })

    for b in range(42):
        # Moderate baseline long liquidations so z36 has nonzero MAD
        ll_base = 100_000.0 + (b % 5) * 20_000.0
        _add_h4(b, 100.0, 101.0, 99.0, 100.0, 1_000_000.0, 10_000.0, ll_base)

    # Bar 42: blue spike (long_liq huge, range=2% <=5%, vol=2M)
    _add_h4(42, 100.0, 100.5, 98.5, 99.0, 2_000_000.0, 10_000.0, 5_000_000.0)
    # Bar 43: breaks BELOW 98.5 BUT with WEAK volume (1.5M <= 2.0M) -> consT MUST consume & NOT fire!
    _add_h4(43, 99.0, 99.2, 97.5, 98.0, 1_500_000.0, 10_000.0, 120_000.0)
    now_43 = t0 + 44 * BRK4H_BAR_SEC
    res_weak = evaluate_brk4h_s275("BTC", candles_m30, hist_m30, now_ts=now_43)
    assert res_weak["brk4h_confirmed"] is None
    assert res_weak["brk4h_watch"] is None  # consT dropped the weak-broken watch!

    # Bar 44: second blue spike (range=2%, vol=2M), Bar 45: breaks BELOW 97.0 with HIGHER volume (3.0M > 2.0M)!
    _add_h4(44, 98.0, 98.5, 96.5, 97.0, 2_000_000.0, 10_000.0, 6_000_000.0)
    _add_h4(45, 97.0, 97.2, 95.5, 96.0, 3_000_000.0, 10_000.0, 150_000.0)
    now_45 = t0 + 46 * BRK4H_BAR_SEC
    res_ok = evaluate_brk4h_s275("BTC", candles_m30, hist_m30, now_ts=now_45)
    cfm = res_ok["brk4h_confirmed"]
    assert cfm is not None and cfm["side"] == "short" and cfm["vol_ratio"] == 1.5
    assert cfm["s275_dist_pct"] < 0.0 and cfm["tp_r"] == 2.0
    # Risk >= 3.5 * ATR14_4H and TP is exact 2.0R
    risk = cfm["sl_px"] - cfm["entry_px"]
    assert risk >= 3.5 * cfm["atr_h4"] - 1e-6
    assert abs((cfm["entry_px"] - cfm["tp_px"]) - 2.0 * risk) < 1e-6

    # Verify Store: FIXED_2R (NO Chandelier trail!), TP hit, 20d time-stop, summary/perf lanes, dual-gate live
    st = CG3058Store(db_path=tmp_path / "b4.db")
    eng = CG3058Engine(st)
    dispatched: list[str] = []
    eng._dispatch_delta = lambda *a, **k: dispatched.append("D")  # type: ignore[method-assign]
    eng._dispatch_mt5_gui = lambda *a, **k: dispatched.append("M")  # type: ignore[method-assign]
    try:
        assert st.get_kv("brk4h_exec_enabled") is False
        st.open_trade(
            signal_key="BRK4H:ETH:long:1000", sym="ETH", side="long", venue="BRK4H_DRY", mode="DRY",
            entry_px=100.0, sl_px=90.0, tp_px=120.0, risk_usd=15.0, opened_ts=1000, bos_tf="4h",
        )
        st.open_trade(
            signal_key="BRK4H:SOL:short:1000", sym="SOL", side="short", venue="BRK4H_DRY", mode="DRY",
            entry_px=100.0, sl_px=110.0, tp_px=80.0, risk_usd=15.0, opened_ts=1000, bos_tf="4h",
        )
        # Move ETH to +1.8R (118.0) -> FIXED_2R must NOT trail SL above 90.0!
        st.update_open_trades_step3({"ETH": {"high": 118.0, "low": 98.0, "close": 116.0, "atr": 1.0}}, now_ts=5000)
        by_s = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert by_s["ETH"]["sl_cur"] == 90.0 and by_s["ETH"]["trail_phase"] == "FIXED_2R"
        # Hit exact TP 2.0R (120.0)
        st.update_open_trades_step3({"ETH": {"high": 120.5, "low": 115.0, "close": 120.0, "atr": 1.0}}, now_ts=6000)
        by_s = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert by_s["ETH"]["status"] == "CLOSED" and abs(by_s["ETH"]["realized_r"] - 2.0) < 1e-6
        # Time-stop SOL at >=20d
        st.update_open_trades_step3({"SOL": {"high": 102.0, "low": 95.0, "close": 96.0, "atr": 2.0}}, now_ts=1000 + BRK4H_MAX_HOLD_SEC + 5)
        by_s = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert by_s["SOL"]["status"] == "CLOSED" and by_s["SOL"]["exit_reason"] == "BRK4H_TIME_20D"
        sm = st.snapshot_summary()
        assert sm["brk4h_open_count"] == 0 and sm["brk4h_closed_count"] == 2
        assert "DRY_BRK4H" in st.snapshot_strategy_perf()["lanes"]
        assert "brk4h_status" in eng.status_payload()

        # Shadow dispatch does NOT fire live when brk4h_exec_enabled is False
        st.set_kv("delta_exec_enabled", True)
        st.set_kv("mt5_exec_enabled", True)
        eng._maybe_dispatch_brk4h({"qvol24_usd": 50_000_000.0, "brk4h_confirmed": cfm}, {"sym": "BTC", "delta_sym": "BTCUSD", "mt5_sym": "BTCUSD"})
        assert dispatched == [] and st.count_open_brk4h() == 1

        # Toggle via HTTP API requires confirm=true
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng, st))
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            req_no = urllib.request.Request(f"http://127.0.0.1:{port}/api/toggle", data=json.dumps({"venue": "brk4h", "enabled": True}).encode(), headers={"Content-Type": "application/json"}, method="POST")
            try:
                urllib.request.urlopen(req_no, timeout=5)
                raise AssertionError("expected 400 without confirm=true")
            except urllib.error.HTTPError as e:
                assert e.code == 400
            req_ok = urllib.request.Request(f"http://127.0.0.1:{port}/api/toggle", data=json.dumps({"venue": "brk4h", "enabled": True, "confirm": True}).encode(), headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req_ok, timeout=5) as r:
                assert json.loads(r.read().decode("utf-8"))["enabled"] is True
        finally:
            srv.shutdown()

        # Armed live dispatches D+M for BTC, D-only for ADA
        cfm2 = {**cfm, "confirm_bar_ts": cfm["confirm_bar_ts"] + BRK4H_BAR_SEC, "spike_bar_ts": cfm["spike_bar_ts"] + BRK4H_BAR_SEC}
        eng._maybe_dispatch_brk4h({"brk4h_confirmed": cfm2}, {"sym": "BTC", "delta_sym": "BTCUSD", "mt5_sym": "BTCUSD"})
        assert dispatched == ["D", "M"]
        cfm3 = {**cfm, "sym": "ADA", "confirm_bar_ts": cfm["confirm_bar_ts"] + 2 * BRK4H_BAR_SEC, "spike_bar_ts": cfm["spike_bar_ts"] + 2 * BRK4H_BAR_SEC}
        eng._maybe_dispatch_brk4h({"qvol24_usd": 50_000_000.0, "brk4h_confirmed": cfm3}, {"sym": "ADA", "delta_sym": "ADAUSD", "mt5_sym": "ADAUSD"})
        assert dispatched == ["D", "M", "D"]
    finally:
        st.close()


def test_vwap4h_w9b_and_brk4h_cd12_cooldown(tmp_path: Path) -> None:
    """VWAP4H_S275_W9_BAND: UTC VWAP[1,2.5)SD + BAND[0.25,1.50]% + BF7>=0 + OI1d<0 + FIXED_2R + BRK4H CD12."""
    from coinglass_live_3058.engine import (
        BRK4H_BAR_SEC,
        BRK4H_LOSS_COOLDOWN_SEC,
        _compute_h4_utc_vwap_z,
        evaluate_vwap4h_w9b,
    )
    from coinglass_live_3058.store import VWAP4H_MAX_HOLD_SEC

    # Day-aligned timestamp (00:00 UTC) so UTC VWAP resets cleanly on day boundaries
    t0 = (1760000000 // 86400) * 86400
    candles_m30 = []
    hist_m30 = {}
    for k in range(280):
        tb = t0 - (280 - k) * BRK4H_BAR_SEC
        for s_i in range(8):
            hist_m30[tb + s_i * 1800] = 200.0  # SMA275 ~ 200 -> price ~100 is short-eligible

    def _add_h4(b_idx: int, o: float, h: float, lo: float, c: float, qv: float, slq: float, llq: float) -> None:
        tb = t0 + b_idx * BRK4H_BAR_SEC
        for s_i in range(8):
            candles_m30.append({
                "time": tb + s_i * 1800,
                "open": o if s_i == 0 else c,
                "high": h if s_i == 0 else max(o, c),
                "low": lo if s_i == 0 else min(o, c),
                "close": c,
                "qvol": qv / 8.0,
                "short_liq": slq / 8.0,
                "long_liq": llq / 8.0,
            })

    # 7 full days = 42 bars near 100.0
    for b in range(42):
        ll_base = 100_000.0 + (b % 5) * 20_000.0
        _add_h4(b, 100.0, 101.0, 99.0, 100.0, 1_000_000.0, 10_000.0, ll_base)
    # Day 7 (b=42..45): build UTC VWAP around 100, then b=43 drops to 98.0 (vz in (-2.5,-1.0]!) with huge blue liq
    _add_h4(42, 100.0, 100.5, 99.5, 100.0, 1_000_000.0, 10_000.0, 100_000.0)
    _add_h4(43, 100.0, 100.2, 98.0, 98.1, 1_000_000.0, 10_000.0, 5_000_000.0)
    # Check UTC VWAP z at b=43
    h4_tmp = [{"time": t0 + i * BRK4H_BAR_SEC, "high": 100.5 if i == 42 else 100.2, "low": 99.5 if i == 42 else 98.0, "close": 100.0 if i == 42 else 98.1, "qvol": 1_000_000.0} for i in (42, 43)]
    vz_check = _compute_h4_utc_vwap_z(h4_tmp)
    assert -2.5 < vz_check[-1] <= -1.0

    # b=44: shallow poke close=97.90 (0.10% < 0.25%) -> MUST NOT fire & MUST keep watch alive!
    _add_h4(44, 98.1, 98.3, 97.7, 97.9, 1_000_000.0, 10_000.0, 100_000.0)
    now_44 = t0 + 45 * BRK4H_BAR_SEC
    r_poke = evaluate_vwap4h_w9b("BTC", candles_m30, hist_m30, btc_fcvd7d_pct=-1.5, oi_c1d_pct=-2.0, now_ts=now_44)
    assert r_poke["vwap4h_raw_trigger"] is None and r_poke["vwap4h_watch"] is not None

    # b=45: clean breakdown close=97.40 (0.61% in (0.25%, 1.50%])
    _add_h4(45, 97.9, 98.0, 97.2, 97.4, 1_000_000.0, 10_000.0, 100_000.0)
    now_45 = t0 + 46 * BRK4H_BAR_SEC
    # Without macro/OI gates -> raw trigger present, confirmed None (fail-closed!)
    r_nogate = evaluate_vwap4h_w9b("BTC", candles_m30, hist_m30, now_ts=now_45)
    assert r_nogate["vwap4h_raw_trigger"] is not None and r_nogate["vwap4h_confirmed"] is None
    # Misaligned BF7 (+0.5% on short) -> blocked!
    r_badbf = evaluate_vwap4h_w9b("BTC", candles_m30, hist_m30, btc_fcvd7d_pct=0.5, oi_c1d_pct=-2.0, now_ts=now_45)
    assert r_badbf["vwap4h_confirmed"] is None
    # Rising OI (+1.0%) -> blocked!
    r_badoi = evaluate_vwap4h_w9b("BTC", candles_m30, hist_m30, btc_fcvd7d_pct=-1.5, oi_c1d_pct=1.0, now_ts=now_45)
    assert r_badoi["vwap4h_confirmed"] is None
    # Valid BF7<0 (aligned short) & OI1d<0 -> CONFIRMED!
    r_ok = evaluate_vwap4h_w9b("BTC", candles_m30, hist_m30, btc_fcvd7d_pct=-1.5, oi_c1d_pct=-2.0, now_ts=now_45)
    cfm = r_ok["vwap4h_confirmed"]
    assert cfm is not None and cfm["side"] == "short" and cfm["tp_r"] == 3.0
    assert 0.25 < cfm["brk_pct"] <= 1.50

    # Overshoot drop parity: if b=44 closes at 96.0 (2.04% > 1.50%), watch MUST be dropped (no stale trigger on b=45!)
    cs_ovr = [dict(c) for c in candles_m30]
    b44_t0 = t0 + 44 * BRK4H_BAR_SEC
    for c_ in cs_ovr:
        if b44_t0 <= c_["time"] < b44_t0 + BRK4H_BAR_SEC:
            c_["close"] = 96.0
            c_["low"] = 95.8
    r_ovr = evaluate_vwap4h_w9b("BTC", cs_ovr, hist_m30, btc_fcvd7d_pct=-1.5, oi_c1d_pct=-2.0, now_ts=now_45)
    assert r_ovr["vwap4h_raw_trigger"] is None and r_ovr["vwap4h_confirmed"] is None

    st = CG3058Store(db_path=tmp_path / "w9.db")
    eng = CG3058Engine(st)
    dispatched: list[str] = []
    eng._dispatch_delta = lambda *a, **k: dispatched.append("D")  # type: ignore[method-assign]
    try:
        assert st.get_kv("vwap4h_exec_enabled") is False
        # Test VWAP4H_DRY FIXED_3R & 20d time-stop
        st.open_trade(
            signal_key="VWAP4H:ETH:short:1000", sym="ETH", side="short", venue="VWAP4H_DRY", mode="DRY",
            entry_px=100.0, sl_px=110.0, tp_px=70.0, risk_usd=15.0, opened_ts=1000, bos_tf="4h",
        )
        st.update_open_trades_step3({"ETH": {"high": 101.0, "low": 82.0, "close": 84.0, "atr": 1.0}}, now_ts=2000)
        by_s = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert by_s["ETH"]["sl_cur"] == 110.0 and by_s["ETH"]["trail_phase"] == "FIXED_3R"
        st.update_open_trades_step3({"ETH": {"high": 101.0, "low": 82.0, "close": 85.0, "atr": 1.0}}, now_ts=1000 + VWAP4H_MAX_HOLD_SEC + 5)
        by_s = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert by_s["ETH"]["exit_reason"] == "VWAP4H_TIME_20D"
        assert "DRY_VWAP4H" in st.snapshot_strategy_perf()["lanes"]
        assert st.snapshot_summary()["vwap4h_closed_count"] == 1
        assert "vwap4h_status" in eng.status_payload()

        # Dual-gate live check (legacy fixture disables new EWMA94/SQZ gates to test original macro dual-gate)
        st.set_kv("delta_exec_enabled", True)
        st.set_kv("ewma94_gate_enabled", False)
        st.set_kv("vwap4h_sqz_gate_enabled", False)
        eng._maybe_dispatch_vwap4h({"qvol24_usd": 50_000_000.0, "vwap4h_confirmed": cfm}, {"sym": "BTC", "delta_sym": "BTCUSD", "mt5_sym": "BTCUSD"})
        assert dispatched == [] and st.count_open_vwap4h() == 1

        # Toggle via HTTP API requires confirm=true
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng, st))
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            req_no = urllib.request.Request(f"http://127.0.0.1:{port}/api/toggle", data=json.dumps({"venue": "vwap4h", "enabled": True}).encode(), headers={"Content-Type": "application/json"}, method="POST")
            try:
                urllib.request.urlopen(req_no, timeout=5)
                raise AssertionError("expected 400 without confirm=true")
            except urllib.error.HTTPError as e:
                assert e.code == 400
            req_ok = urllib.request.Request(f"http://127.0.0.1:{port}/api/toggle", data=json.dumps({"venue": "vwap4h", "enabled": True, "confirm": True}).encode(), headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req_ok, timeout=5) as r:
                assert json.loads(r.read().decode("utf-8"))["enabled"] is True
        finally:
            srv.shutdown()

        # BRK4H Sym LOSS 12h cooldown: record a closed loss 1h ago -> MUST skip!
        now_i = int(time.time())
        st.open_trade(
            signal_key="BRK4H:SOL:short:900", sym="SOL", side="short", venue="BRK4H_DRY", mode="DRY",
            entry_px=100.0, sl_px=110.0, tp_px=80.0, risk_usd=15.0, opened_ts=now_i - 7200, bos_tf="4h",
        )
        st.update_open_trades_step3({"SOL": {"high": 111.0, "low": 99.0, "close": 110.0, "atr": 1.0}}, now_ts=now_i - 3600)
        assert st.last_closed_loss_ts("SOL", "BRK4H_DRY") is not None
        assert (now_i - st.last_closed_loss_ts("SOL", "BRK4H_DRY")) < BRK4H_LOSS_COOLDOWN_SEC
        eng._maybe_dispatch_brk4h(
            {"brk4h_confirmed": {**cfm, "sym": "SOL", "confirm_bar_ts": now_i, "spike_bar_ts": now_i - BRK4H_BAR_SEC}},
            {"sym": "SOL", "delta_sym": "SOLUSD", "mt5_sym": None},
        )
        assert not st.has_open_trade_for_sym("SOL", venue="BRK4H_DRY")
    finally:
        st.close()


def test_vwap6h_w9b_and_meta_ml_and_headline(tmp_path: Path) -> None:
    """VWAP6H_S183_W9_BAND store/toggle + pure-Python META_LR_V1 scorer + dynamic portfolio_headline.json."""
    from coinglass_live_3058.engine import META_ML_PATH, PORTFOLIO_HEADLINE_PATH, _load_json_safe, _score_meta_lr
    from coinglass_live_3058.store import VWAP6H_MAX_HOLD_SEC

    ml_m = _load_json_safe(META_ML_PATH)
    assert ml_m.get("features") and ml_m.get("wf_oos_auc_lr", 0.0) >= 0.54
    p, mult = _score_meta_lr(ml_m, {"is_short": 1.0, "z6": 2.5, "z3": 0.5, "dp7_al": 0.2, "fcvd7d_al": 2.0, "brk_pct": 0.6})
    assert p is not None and 0.0 < p < 1.0 and 0.25 <= mult <= 1.50

    ph = _load_json_safe(PORTFOLIO_HEADLINE_PATH)
    assert ph.get("audit_status") == "ZERO_LOOKAHEAD_VERIFIED"
    assert ph.get("debiased_core6_cft", {}).get("sh", 0.0) >= 2.2
    assert ph.get("debiased_core6_cft", {}).get("br_d_intrabar_pct", 99.0) <= 1.0

    st = CG3058Store(db_path=tmp_path / "w6.db")
    eng = CG3058Engine(st)
    try:
        assert st.get_kv("vwap6h_exec_enabled") is False
        st.open_trade(
            signal_key="VWAP6H:BTC:short:1000", sym="BTC", side="short", venue="VWAP6H_DRY", mode="DRY",
            entry_px=100.0, sl_px=110.0, tp_px=80.0, risk_usd=15.0, opened_ts=1000, bos_tf="6h",
        )
        st.update_open_trades_step3({"BTC": {"high": 101.0, "low": 82.0, "close": 85.0, "atr": 1.0}}, now_ts=1000 + VWAP6H_MAX_HOLD_SEC + 5)
        by_s = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert by_s["BTC"]["exit_reason"] == "VWAP6H_TIME_20D"
        assert "DRY_VWAP6H" in st.snapshot_strategy_perf()["lanes"]
        sp = eng.status_payload()
        assert "vwap6h_status" in sp and sp["meta_ml_status"]["loaded"] is True
        assert sp["portfolio_headline"]["debiased_core6_cft"]["end_eq_5k"] > 10000
    finally:
        st.close()


def test_tl4h_and_nest4h1h_shadow_lanes_and_ui(tmp_path: Path) -> None:
    """Strategies 5 (4H-TL-BRK) & 6 (NEST-4H1H): causal triggers, fail-closed W9, store isolation & UI inspector."""
    from coinglass_live_3058.engine import evaluate_nest4h1h_brk, evaluate_tl4h_brk
    from coinglass_live_3058.store import NEST4H1H_MAX_HOLD_SEC, TL4H_MAX_HOLD_SEC

    # Synthetic 6H bars forming two true piv_k=3 rising swing lows (p=10: 95.0, p=20: 98.0 -> slope +0.3/bar -> i=43: 104.9, i=44: 105.2)
    base_t = 1700000000 - (1700000000 % 21600)
    h4_bars = []
    hist_m30 = {}
    for idx in range(45):
        t = base_t + idx * 21600
        for s30 in range(12):
            hist_m30[t + s30 * 1800] = 200.0
        cl = 107.0 if idx < 44 else 95.0  # idx=43 close 107.0 >= 104.9*0.999, idx=44 close 95.0 < 105.2*0.999
        hi = 109.0 if idx < 44 else 96.0
        lo = 104.0 if idx < 44 else 94.0
        if idx == 8:
            hi = 122.0
        elif idx == 18:
            hi = 119.0
        elif idx == 10:
            lo = 95.0
        elif idx == 20:
            lo = 98.0
        llq = 5_000_000.0 if idx == 44 else (100_000.0 + (idx % 5) * 10_000.0)
        h4_bars.append({"time": t, "open": cl + 0.5, "high": hi, "low": lo, "close": cl, "qvol": 1e7, "short_liq": 50_000.0, "long_liq": llq})
    # Extend synthetic hist back >183 bars so SMA183 computes cleanly on 6H
    for pre in range(1, 200):
        t_pre = base_t - pre * 21600
        hist_m30[t_pre] = 200.0
    now_4h = base_t + 44 * 21600 + 21605

    tl_raw = evaluate_tl4h_brk("ETH", [], hist_m30, h4_bars_override=h4_bars, now_ts=now_4h)
    assert tl_raw["tl4h_raw_trigger"] is not None
    assert tl_raw["tl4h_confirmed"] is None  # fail-closed without OI1d + E4_SLP
    # Positive E4_SLP must block short breakdown (fail-closed)
    assert evaluate_tl4h_brk("ETH", [], hist_m30, h4_bars_override=h4_bars, oi_c1d_pct=-0.8, e4_slp_pct=0.05, now_ts=now_4h)["tl4h_confirmed"] is None
    tl_ok = evaluate_tl4h_brk("ETH", [], hist_m30, h4_bars_override=h4_bars, oi_c1d_pct=-0.8, e4_slp_pct=-0.12, now_ts=now_4h)
    assert tl_ok["tl4h_confirmed"] is not None
    assert tl_ok["tl4h_confirmed"]["side"] == "short" and tl_ok["tl4h_confirmed"]["tp_r"] == 2.5 and tl_ok["tl4h_confirmed"]["confirm_tf"] == "6h"

    # Synthetic Nested 4H outer (width ~22% in [0.6,35]%) + 1H steep rising inner wedge breakdown
    h4_out = []
    for j in range(40):
        t4 = base_t + j * 14400
        lo4 = 90.0
        hi4 = 114.0
        if j == 6:
            hi4 = 118.0
        elif j == 16:
            hi4 = 117.0
        elif j == 8:
            lo4 = 87.0
        elif j == 18:
            lo4 = 87.5
        h4_out.append({"time": t4, "open": 100.0, "high": hi4, "low": lo4, "close": 100.0, "qvol": 1e7, "short_liq": 1e4, "long_liq": 1e4})

    h1_base = base_t + 24 * 14400
    h1_inn = []
    hist_1h = {h1_base - p * 3600: 200.0 for p in range(1, 1150)}
    for j in range(60):
        t1 = h1_base + j * 3600
        hist_1h[t1] = 200.0
        # p=10:92, p=20:96 => slope=+0.4/bar => j=58: 111.2, j=59: 111.6; cl=113 < uo & j=59 cl=95
        cl1 = 113.0 if j < 59 else 95.0
        hi1 = 113.5 if j < 59 else 96.0
        lo1 = 109.0 if j < 59 else 94.0
        if j == 8:
            hi1 = 116.5
        elif j == 18:
            hi1 = 115.8
        elif j == 10:
            lo1 = 92.0
        elif j == 20:
            lo1 = 96.0
        llq1 = 4_000_000.0 if j == 59 else (50_000.0 + (j % 7) * 5_000.0)
        h1_inn.append({"time": t1, "open": cl1 + 0.3, "high": hi1, "low": lo1, "close": cl1, "qvol": 5e6, "short_liq": 2e4, "long_liq": llq1})
    now_1h = h1_base + 59 * 3600 + 3605
    nst_raw = evaluate_nest4h1h_brk("ETH", [], None, h4_bars_override=h4_out, h1_bars_override=h1_inn, hist_1h_closes=hist_1h, now_ts=now_1h)
    assert nst_raw["nest_raw_trigger"] is not None
    assert nst_raw["nest_confirmed"] is None
    nst_ok = evaluate_nest4h1h_brk("ETH", [], None, h4_bars_override=h4_out, h1_bars_override=h1_inn, hist_1h_closes=hist_1h, btc_fcvd7d_pct=-1.5, oi_c1d_pct=-0.6, now_ts=now_1h)
    assert nst_ok["nest_confirmed"] is not None
    assert nst_ok["nest_confirmed"]["side"] == "short" and nst_ok["nest_confirmed"]["tp_r"] == 3.5

    st = CG3058Store(db_path=tmp_path / "tl_nest.db")
    eng = CG3058Engine(st)
    try:
        assert st.get_kv("tl4h_exec_enabled") is False
        assert st.get_kv("nest4h1h_exec_enabled") is False
        st.open_trade(signal_key="TL4H:ETH:short:1000", sym="ETH", side="short", venue="TL4H_DRY", mode="DRY", entry_px=100.0, sl_px=110.0, tp_px=70.0, risk_usd=15.0, opened_ts=1000, bos_tf="4h")
        st.open_trade(signal_key="NEST4H1H:SOL:short:1000", sym="SOL", side="short", venue="NEST4H1H_DRY", mode="DRY", entry_px=100.0, sl_px=110.0, tp_px=65.0, risk_usd=15.0, opened_ts=1000, bos_tf="1h")
        st.open_trade(signal_key="NEST4H1H:ADA:short:1000", sym="ADA", side="short", venue="NEST4H1H_DRY", mode="DRY", entry_px=100.0, sl_px=110.0, tp_px=65.0, risk_usd=15.0, opened_ts=1000, bos_tf="1h")
        # ADA fails to reach +0.25R MFE within 24h -> closes on NEST4H1H_EARLY_CUT_24H; SOL has low=88 (1.2R >= 0.25R) -> stays until 10D
        st.update_open_trades_step3({"ADA": {"high": 102.0, "low": 98.5, "close": 101.0, "atr": 1.0}}, now_ts=1000 + 25 * 3600)
        st.update_open_trades_step3({"SOL": {"high": 102.0, "low": 88.0, "close": 90.0, "atr": 1.0}}, now_ts=1000 + NEST4H1H_MAX_HOLD_SEC + 5)
        st.update_open_trades_step3({"ETH": {"high": 102.0, "low": 88.0, "close": 90.0, "atr": 1.0}}, now_ts=1000 + TL4H_MAX_HOLD_SEC + 5)
        by_s = {t["sym"]: t for t in st.snapshot_tables()["trades"]}
        assert by_s["ADA"]["exit_reason"] == "NEST4H1H_EARLY_CUT_24H"
        assert by_s["ETH"]["exit_reason"] == "TL4H_TIME_20D"
        assert by_s["SOL"]["exit_reason"] == "NEST4H1H_TIME_10D"
        perf = st.snapshot_strategy_perf()
        assert "DRY_TL4H" in perf["lanes"] and "DRY_NEST" in perf["lanes"]
        sp = eng.status_payload()
        assert sp["tl4h_status"]["mode"] == "SHADOW_DRY_ONLY"
        assert sp["nest4h1h_status"]["mode"] == "SHADOW_DRY_ONLY"
    finally:
        st.close()

    html = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")
    for tok in ("CORE6_DRY_V2_DEBIASED", "DRY_TL4H", "DRY_NEST", "DRY_FIB_GP", "DRY_COMM7", "strategyInspector", "Strategy Performance", "Strategy Rules", "Active Alpha Basket", "Live Paper"):
        assert tok in html

    # Verify L6 EMA233 upgrade math parity (`2/(span+1)` recursion), strict BF32 shadow guard (HYPE/RIVER excluded), and L5/L6 live routing
    from coinglass_live_3058.engine import BF_CRYPTO_32, BRK4H_SHADOW_SYMS, NEST_SHADOW_SYMS, NEST_SYMS_37, _build_htf_ema_map
    assert "HYPE" in NEST_SYMS_37 and "NVDA" not in NEST_SYMS_37 and "XAU" not in NEST_SYMS_37
    assert BRK4H_SHADOW_SYMS == BF_CRYPTO_32 and NEST_SHADOW_SYMS == BF_CRYPTO_32
    assert "HYPE" not in NEST_SHADOW_SYMS and "RIVER" not in NEST_SHADOW_SYMS
    h1_bars_p = [{"time": h1_base + idx * 3600, "close": 100.0 + 0.5 * idx} for idx in range(300)]
    ema_live = _build_htf_ema_map(h1_bars_p, bar_sec=3600, ema_span=233, now_ts=h1_base + 301 * 3600)
    a_ref = 2.0 / (233 + 1.0)
    e_ref = float(h1_bars_p[0]["close"])
    for b_p in h1_bars_p[1:]:
        e_ref = a_ref * float(b_p["close"]) + (1.0 - a_ref) * e_ref
    last_ts_p = int(h1_bars_p[-1]["time"])
    assert last_ts_p in ema_live
    assert abs(ema_live[last_ts_p] - e_ref) < 1e-9

    nst_xau = evaluate_nest4h1h_brk("XAU", [], None, h4_bars_override=h4_out, h1_bars_override=h1_inn, hist_1h_closes=hist_1h, btc_fcvd7d_pct=-1.5, oi_c1d_pct=-0.6, now_ts=now_1h)
    assert nst_xau["nest_confirmed"] is None
    nst_hype = evaluate_nest4h1h_brk("HYPE", [], None, h4_bars_override=h4_out, h1_bars_override=h1_inn, hist_1h_closes=hist_1h, btc_fcvd7d_pct=-1.5, oi_c1d_pct=-0.6, now_ts=now_1h)
    assert nst_hype["nest_confirmed"] is None
    nst_sol = evaluate_nest4h1h_brk("SOL", [], None, h4_bars_override=h4_out, h1_bars_override=h1_inn, hist_1h_closes=hist_1h, btc_fcvd7d_pct=-1.5, oi_c1d_pct=-0.6, now_ts=now_1h)
    assert nst_sol["nest_confirmed"] is not None

    st2 = CG3058Store(db_path=tmp_path / "tl_nest_live.db")
    eng2 = CG3058Engine(st2)
    try:
        st2.set_kv("delta_exec_enabled", True)
        st2.set_kv("mt5_exec_enabled", True)
        st2.set_kv("tl4h_exec_enabled", True)
        st2.set_kv("nest4h1h_exec_enabled", True)
        sp2 = eng2.status_payload()
        assert sp2["tl4h_status"]["mode"] == "LIVE_DELTA+MT5"
        assert sp2["nest4h1h_status"]["mode"] == "LIVE_DELTA+MT5"
        calls = []
        eng2._dispatch_delta = lambda sk, sym, dsym, cfm: calls.append(("DELTA", sk, sym, dsym, cfm["tp_r"]))
        eng2._dispatch_mt5_gui = lambda sk, sym, msym, cfm: calls.append(("MT5", sk, sym, msym, cfm["tp_r"]))
        meta_eth = {"sym": "ETH", "delta_sym": "ETHUSD", "mt5_sym": "ETHUSD"}
        ev_mock = {"qvol24_usd": 50_000_000.0, "tl4h_confirmed": dict(tl_ok["tl4h_confirmed"]), "nest_confirmed": dict(nst_ok["nest_confirmed"])}
        eng2._maybe_dispatch_tl4h(ev_mock, meta_eth)
        # Cross-lane dedup blocks NEST4H1H on ETH while TL4H_DRY holds ETH open -> dispatch NEST4H1H on BTC (MT5-eligible)
        ev_btc = {"qvol24_usd": 50_000_000.0, "nest_confirmed": {**nst_ok["nest_confirmed"], "sym": "BTC"}}
        eng2._maybe_dispatch_nest4h1h(ev_btc, {"sym": "BTC", "delta_sym": "BTCUSD", "mt5_sym": "BTCUSD"})
        assert len(calls) == 4
        assert {c[0] for c in calls} == {"DELTA", "MT5"}
    finally:
        st2.close()


def test_phase1_phase2_parity_and_anti_squeeze_veto(tmp_path: Path) -> None:
    """Golden-fixture parity tests: dp>1.5% overshoot drop, min_pos=10, CHAND8/6H funding, norm_slope_4x, dedup, MAX_DIR=10, qvol24>=$15M."""
    import ast
    import math
    import numpy as np
    repo_root = Path(__file__).resolve().parents[2]
    from coinglass_live_3058.engine import (
        CORE_LANE_MIN_QVOL24_USD,
        PORTFOLIO_MAX_DIR,
        VWAP6H_BAR_SEC,
        VWAP6H_MULT,
        VWAP6H_SMA_SPAN,
        VWAP6H_TP_R,
        VWAP6H_Z_WIN,
        evaluate_nest4h1h_brk,
        evaluate_vwap4h_w9b,
        evaluate_vwap_htf_w9b,
    )
    gr_src = (repo_root / "research" / "goal_revisit_all_ideas_multidim.py").read_text(encoding="utf-8")
    gr_tree = ast.parse(gr_src)
    fn_node = next(n for n in gr_tree.body if isinstance(n, ast.FunctionDef) and n.name == "sim_exit_flex")
    ns_gr: dict[str, object] = {"np": np, "math": math}
    exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "goal_revisit_all_ideas_multidim.py", "exec"), ns_gr)
    sim_exit_flex = ns_gr["sim_exit_flex"]  # type: ignore[assignment]

    # 1. CHAND8 alias parsing & 6H exact prorated funding (00/08/16Z = 3 events per 24h, not 1)
    n_b = 12
    ts_6h = np.array([1704067200 + i * 21600 for i in range(n_b)], dtype=np.int64)  # starts 2024-01-01 00:00Z
    op = np.full(n_b, 100.0); hi = np.full(n_b, 102.0); lo = np.full(n_b, 99.0); cl = np.full(n_b, 101.0)
    fbp = np.full(n_b, 10.0)  # +10bp per 8h funding event
    _, r_c8, _, _ = sim_exit_flex(op, hi, lo, cl, ts_6h, fbp, 0, "long", 90.0, 2.0, "CHAND8", max_bars=8)
    _, r_c8_exp, _, _ = sim_exit_flex(op, hi, lo, cl, ts_6h, fbp, 0, "long", 90.0, 2.0, "CHAND_3.25_TP8", max_bars=8)
    assert np.isfinite(r_c8) and abs(r_c8 - r_c8_exp) < 1e-9
    # Over 8 x 6h bars (48h = 6 funding events at 10bp = 60bp = 0.06R drag on 10% risk vs 0bp funding)
    fbp0 = np.zeros(n_b, dtype=float)
    _, r_f0, _, _ = sim_exit_flex(op, hi, lo, cl, ts_6h, fbp0, 0, "long", 90.0, 2.0, "FIXED_3R", max_bars=8)
    _, r_f10, _, _ = sim_exit_flex(op, hi, lo, cl, ts_6h, fbp, 0, "long", 90.0, 2.0, "FIXED_3R", max_bars=8)
    assert abs((r_f0 - r_f10) - 0.06) < 0.015  # 6 funding events (~0.06R) vs old 2-event undercount (~0.02R)

    # 2. min_pos=10 enforced in evaluate_vwap4h_w9b & evaluate_vwap_htf_w9b (only 7 positive liq bars -> NO watch/trigger)
    t0 = 1798000000 - (1798000000 % 14400)
    cs_m30 = []
    for h_i in range(40):
        px = 100.0 - 0.05 * h_i
        # Only 7 bars have nonzero long_liq before spike bar (must fail min_pos=10!)
        liq_ok = 100_000.0 if (30 <= h_i <= 36) else 0.0
        for m in range(8):
            cs_m30.append({
                "time": t0 + h_i * 14400 + m * 1800,
                "open": px + 0.1, "high": px + 0.5, "low": px - 0.5, "close": px,
                "qvol": 1_000_000.0, "short_liq": 0.0, "long_liq": (2_500_000.0 if h_i == 38 else liq_ok) / 8.0,
            })
    r_mp = evaluate_vwap4h_w9b("BTC", cs_m30, None, now_ts=t0 + 40 * 14400 + 10)
    assert r_mp["vwap4h_raw_trigger"] is None and r_mp["vwap4h_watch"] is None
    r_mp6 = evaluate_vwap_htf_w9b(
        "BTC", cs_m30, None,
        bar_sec=VWAP6H_BAR_SEC, cnt_req=VWAP6H_MULT, sma_span=VWAP6H_SMA_SPAN,
        z_win=VWAP6H_Z_WIN, tp_r=VWAP6H_TP_R, key_prefix="vwap6h",
        now_ts=t0 + 40 * 14400 + 10,
    )
    assert r_mp6["vwap6h_raw_trigger"] is None and r_mp6["vwap6h_watch"] is None

    # 3. Cross-lane same-symbol dedup, global MAX_DIR=10, and qvol24 >= $15M veto in engine
    st = CG3058Store(db_path=tmp_path / "anti_sq.db")
    eng = CG3058Engine(st)
    try:
        assert PORTFOLIO_MAX_DIR == 10
        assert CORE_LANE_MIN_QVOL24_USD == 15_000_000.0
        # Low qvol veto for L2-L6
        v_qv = eng._core_anti_squeeze_veto("BRK4H_DRY", "BTC", "short", {"qvol24_usd": 5_000_000.0}, min_qvol24=CORE_LANE_MIN_QVOL24_USD)
        assert v_qv is not None and "qvol24" in v_qv
        # Open BTC short on L1 -> L2 cross-lane dedup must veto BTC
        st.open_trade(signal_key="SP_EMA1597:BTC:short:1", sym="BTC", side="short", venue="SP_EMA1597_DRY", mode="DRY", entry_px=100.0, sl_px=105.0, tp_px=80.0, risk_usd=15.0, opened_ts=1000)
        assert st.has_open_core_sym("BTC", exclude_venue="BRK4H_DRY") == "SP_EMA1597_DRY"
        v_dup = eng._core_anti_squeeze_veto("BRK4H_DRY", "BTC", "short", {"qvol24_usd": 80_000_000.0}, min_qvol24=CORE_LANE_MIN_QVOL24_USD)
        assert v_dup is not None and "cross-lane dedup" in v_dup
        # Fill 9 more shorts across active CORE9_PROP_VENUES (total 10) -> 11th short on new sym vetoed by MAX_DIR=10
        for idx, s in enumerate(("ETH", "SOL", "XRP", "BNB", "LINK", "ADA", "DOGE", "AVAX", "SUI")):
            st.open_trade(signal_key=f"VWAP6H:{s}:short:{idx+2}", sym=s, side="short", venue="VWAP6H_DRY", mode="DRY", entry_px=100.0, sl_px=105.0, tp_px=80.0, risk_usd=15.0, opened_ts=1000 + idx)
        assert st.count_open_core_side("short", for_venue="TL4H_DRY") == 10
        v_dir = eng._core_anti_squeeze_veto("TL4H_DRY", "LTC", "short", {"qvol24_usd": 80_000_000.0}, min_qvol24=CORE_LANE_MIN_QVOL24_USD)
        assert v_dir is not None and "MAX_DIR" in v_dir
        # Opposite side (long) has 0 open -> allowed!
        assert eng._core_anti_squeeze_veto("TL4H_DRY", "LTC", "long", {"qvol24_usd": 80_000_000.0}, min_qvol24=CORE_LANE_MIN_QVOL24_USD) is None
    finally:
        st.close()

    # 4. L6 overshoot/norm_slope_4x toggle callable & parity-clean
    assert evaluate_nest4h1h_brk("ETH", [], None, norm_slope_4x=True, now_ts=t0)["nest_confirmed"] is None


def test_e2_funding_tighten_chandelier_runner() -> None:
    """E2_FUND_TIGHT1ATR: when 24h funding crowds against open trade at >=1.25R, tighten to 1.0xATR floor +0.50R monotonically."""
    from coinglass_live_3058.store import compute_chand_trail

    # Baseline without crowding (fund_bp_24h=None or mild) at +1.6R stays INITIAL with pre_rungs=()
    sl0, mr0, ph0, imp0 = compute_chand_trail(
        side="short", entry_px=100.0, sl_orig=105.0, sl_cur=105.0,
        fav_px=92.0, atr=2.0, max_r_seen=0.0, cur_px=93.0, floor_r=0.50, pre_rungs=(), fund_bp_24h=None,
    )
    assert not imp0 and ph0 == "INITIAL" and abs(sl0 - 105.0) < 1e-9 and abs(mr0 - 1.6) < 1e-9

    # Short + crowded negative 24h funding (-1.5bp < -1.0bp) at +1.6R -> tightens to min(92 + 1.0*2, 100 - 0.5*5 = 97.5) = 94.0 (+1.20R!)
    sl1, mr1, ph1, imp1 = compute_chand_trail(
        side="short", entry_px=100.0, sl_orig=105.0, sl_cur=105.0,
        fav_px=92.0, atr=2.0, max_r_seen=0.0, cur_px=93.0, floor_r=0.50, pre_rungs=(), fund_bp_24h=-1.5,
    )
    assert imp1 and ph1 == "LOCK_1.20R" and abs(sl1 - 94.0) < 1e-9 and abs(mr1 - 1.6) < 1e-9

    # Long + crowded positive 24h funding (+2.2bp > +1.8bp) at +1.6R -> max(108 - 2, 102.5) = 106.0 (+1.20R!)
    sl2, _, ph2, imp2 = compute_chand_trail(
        side="long", entry_px=100.0, sl_orig=95.0, sl_cur=95.0,
        fav_px=108.0, atr=2.0, max_r_seen=0.0, cur_px=107.0, floor_r=0.50, pre_rungs=(), fund_bp_24h=2.2,
    )
    assert imp2 and ph2 == "LOCK_1.20R" and abs(sl2 - 106.0) < 1e-9

    # Monotonic: if sl_cur is already tighter (93.5 < 94.0), never loosen!
    sl3, _, _, imp3 = compute_chand_trail(
        side="short", entry_px=100.0, sl_orig=105.0, sl_cur=93.5,
        fav_px=92.0, atr=2.0, max_r_seen=1.6, cur_px=92.5, floor_r=0.50, pre_rungs=(), fund_bp_24h=-1.5,
    )
    assert not imp3 and abs(sl3 - 93.5) < 1e-9


def test_bf39_v8_safeguards_fib_comm7_and_endpoints(tmp_path: Path) -> None:
    """Verify F5 stale-funding guard, F3 distinct LIVE+DRY cap, CSRF Origin check, /api/alpha-baskets, and S7/S8 evaluators."""
    from coinglass_live_3058.engine import (
        BF_COMM_7,
        evaluate_comm7_bn_liq,
        evaluate_fib_gp_short,
    )
    from coinglass_live_3058.store import FUND_STALE_MAX_SEC, compute_chand_trail

    # 1. F5: stale funding (> FUND_STALE_MAX_SEC) must disable E2_FUND_TIGHT1ATR tighten
    sl_st, _, ph_st, imp_st = compute_chand_trail(
        side="short", entry_px=100.0, sl_orig=105.0, sl_cur=105.0,
        fav_px=92.0, atr=2.0, max_r_seen=0.0, cur_px=93.0, floor_r=0.50,
        pre_rungs=(), fund_bp_24h=-2.0, fund_age_s=FUND_STALE_MAX_SEC + 60,
    )
    assert not imp_st and ph_st == "INITIAL" and abs(sl_st - 105.0) < 1e-9
    sl_fr, _, ph_fr, imp_fr = compute_chand_trail(
        side="short", entry_px=100.0, sl_orig=105.0, sl_cur=105.0,
        fav_px=92.0, atr=2.0, max_r_seen=0.0, cur_px=93.0, floor_r=0.50,
        pre_rungs=(), fund_bp_24h=-2.0, fund_age_s=3600,
    )
    assert imp_fr and ph_fr == "LOCK_1.20R" and abs(sl_fr - 94.0) < 1e-9

    # 2. F3: count_open_core_side includes LIVE DELTA/MT5_GUI uniquely via DISTINCT UPPER(sym)
    st = CG3058Store(db_path=tmp_path / "f3_s7_s8.db")
    eng = CG3058Engine(st)
    try:
        st.open_trade(signal_key="D:BTC:s:1", sym="BTC", side="short", venue="DELTA", mode="LIVE", entry_px=100.0, sl_px=105.0, tp_px=80.0, risk_usd=1.0, opened_ts=1000)
        st.open_trade(signal_key="SP:BTC:s:1", sym="BTC", side="short", venue="SP_EMA1597_DRY", mode="DRY", entry_px=100.0, sl_px=105.0, tp_px=80.0, risk_usd=15.0, opened_ts=1001)
        st.open_trade(signal_key="M:ETH:s:1", sym="ETH", side="short", venue="MT5_GUI", mode="LIVE", entry_px=100.0, sl_px=105.0, tp_px=80.0, risk_usd=10.0, opened_ts=1002)
        assert st.count_open_core_side("short") == 2  # BTC counted once + ETH once
        assert st.has_open_core_sym("ETH", exclude_venue="FIB_GP_DRY") == "MT5_GUI"

        # S7/S8 DRY time-stops & store summary/performance lanes
        st.open_trade(signal_key="FIB_GP:SOL:short:1", sym="SOL", side="short", venue="FIB_GP_DRY", mode="DRY", entry_px=100.0, sl_px=110.0, tp_px=20.0, risk_usd=15.0, opened_ts=1000)
        st.open_trade(signal_key="COMM7:XPD:long:1", sym="XPD", side="long", venue="COMM7_DRY", mode="DRY", entry_px=100.0, sl_px=90.0, tp_px=130.0, risk_usd=15.0, opened_ts=1000)
        st.update_open_trades_step3({"SOL": {"high": 100.0, "low": 98.0, "close": 99.0}, "XPD": {"high": 102.0, "low": 99.0, "close": 101.0}}, now_ts=1000 + 61 * 14400)
        by_v = {t["venue"]: t for t in st.snapshot_tables()["trades"]}
        assert by_v["FIB_GP_DRY"]["exit_reason"] == "FIB_GP_TIME_7D"
        assert by_v["COMM7_DRY"]["exit_reason"] == "COMM7_TIME_10D"
        perf = st.snapshot_strategy_perf()
        assert "DRY_FIB_GP" in perf["lanes"] and "DRY_COMM7" in perf["lanes"]
        sp = eng.status_payload()
        assert sp["fib_gp_status"]["mode"] == "SHADOW_DRY_ONLY"
        assert sp["comm7_status"]["mode"] == "SHADOW_DRY_ONLY"
        assert sp["comm7_status"]["universe_size"] == len(BF_COMM_7)

        # 3. S7 FIB_GP causal Golden Pocket trigger on BF_CRYPTO_32 (blocked on XAU / RIVER)
        t0 = 1790000000 - (1790000000 % 14400)
        h4 = []
        for i in range(70):
            # Mild downtrend from 200 down to 130 so EMA233 slopes down & close < EMA233
            px = 200.0 - 0.8 * i
            h4.append({"time": t0 + i * 14400, "open": px + 0.3, "high": px + 1.0, "low": px - 1.0, "close": px})
        # Clear pivot high at idx 55 (180), pivot low at idx 63 (100), swing=80, gp=[149.44, 162.88]
        for idx_p, (hi_v, lo_v, cl_v) in (
            (54, (165.0, 158.0, 162.0)), (55, (180.0, 160.0, 170.0)), (56, (165.0, 155.0, 158.0)),
            (57, (158.0, 150.0, 152.0)), (58, (152.0, 140.0, 142.0)), (59, (142.0, 128.0, 130.0)),
            (60, (130.0, 118.0, 120.0)), (61, (122.0, 112.0, 114.0)), (62, (116.0, 106.0, 108.0)),
            (63, (112.0, 100.0, 106.0)), (64, (120.0, 105.0, 118.0)), (65, (132.0, 116.0, 130.0)),
            (66, (145.0, 128.0, 142.0)), (67, (150.0, 140.0, 148.0)), (68, (158.0, 147.0, 156.0)),
            (69, (157.0, 150.0, 151.0)),  # touches gp_lo (149.44), closes <= gp_hi (162.88), red close (<156)
        ):
            h4[idx_p] = {"time": t0 + idx_p * 14400, "open": cl_v + 1.0, "high": hi_v, "low": lo_v, "close": cl_v}
        now_f = t0 + 70 * 14400 + 10
        assert evaluate_fib_gp_short("RIVER", h4, now_ts=now_f)["fib_gp_confirmed"] is None
        assert evaluate_fib_gp_short("XAU", h4, now_ts=now_f)["fib_gp_confirmed"] is None
        fib_ok = evaluate_fib_gp_short("SOL", h4, now_ts=now_f)
        assert fib_ok["fib_gp_confirmed"] is not None and fib_ok["fib_gp_confirmed"]["side"] == "short"

        # 4. S8 COMM7 Binance-only trigger (blocked on BTC, fires on XPD after z36>1.5 spike + EMA233-aligned breakout)
        c7_bars = []
        bn_lq = {}
        for i in range(65):
            px = 100.0 + 0.4 * i
            t_b = t0 + i * 14400
            hi_b = px + 0.6
            if i == 63:
                bn_lq[t_b] = (500_000.0, 10.0)  # massive short liquidation spike
                hi_b = px + 1.0
            else:
                bn_lq[t_b] = (100.0 + (i % 5) * 20.0, 50.0)
            cl_b = (hi_b + 0.8) if i == 64 else px
            c7_bars.append({"time": t_b, "open": px - 0.1, "high": hi_b if i != 64 else cl_b + 0.2, "low": px - 0.5, "close": cl_b})
        now_c7 = t0 + 65 * 14400 + 10
        assert evaluate_comm7_bn_liq("BTC", c7_bars, bn_lq, now_ts=now_c7)["comm7_confirmed"] is None
        c7_ok = evaluate_comm7_bn_liq("XPD", c7_bars, bn_lq, now_ts=now_c7)
        assert c7_ok["comm7_confirmed"] is not None and c7_ok["comm7_confirmed"]["side"] == "long"

        # 5. HTTP /api/alpha-baskets + F11 CSRF Origin host-boundary protection
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng, st))
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/alpha-baskets", timeout=5) as r:
                ab = json.loads(r.read().decode("utf-8"))
                assert ab["ok"] is True and "DRY_FIB_GP" in ab["baskets"] and "DRY_COMM7" in ab["baskets"]
            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/toggle",
                data=json.dumps({"venue": "fib_gp", "enabled": True, "confirm": True}).encode(),
                headers={"Content-Type": "application/json", "Origin": "http://127.0.0.1.evil.com"},
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as ei:
                urllib.request.urlopen(bad_req, timeout=5)
            assert ei.value.code == 403
            ok_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/toggle",
                data=json.dumps({"venue": "fib_gp", "enabled": False}).encode(),
                headers={"Content-Type": "application/json", "Origin": "http://127.0.0.1:3058"},
                method="POST",
            )
            with urllib.request.urlopen(ok_req, timeout=5) as r:
                assert json.loads(r.read().decode("utf-8"))["ok"] is True
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/equity-curve-5k", timeout=5) as r:
                ec5 = json.loads(r.read().decode("utf-8"))
                assert ec5["ok"] is True and float(ec5["start_balance"]) == 5000.0
                assert len(ec5["points"]) > 100
        finally:
            srv.shutdown()
    finally:
        st.close()


def test_core6_paper5k_priority_be_recycling_and_demotion(tmp_path):
    """Verify $5K CFT Core-6 DRY engine: 0.95% unit, 5.5% heat, 5% daily eq, 10% static $4,500 floor, Quiet booster, +1.5R BE recycling, and S2/S3 demotion."""
    from pathlib import Path
    from coinglass_live_3058.store import CORE6_VENUES, CG3058Store, SP_EMA1597_FLOOR_R

    assert SP_EMA1597_FLOOR_R == pytest.approx(0.35, abs=1e-9)
    st = CG3058Store(db_path=tmp_path / "p5k.db")
    try:
        # 1. Fresh $5,000 CFT paper account -> Opus P0-1 feasible envelope: 0.45% unit, 3.5% heat, 12 max open, 4 max dir
        snap0 = st.paper_5k_snapshot(now_ts=1_790_000_000)
        assert snap0["start_usd"] == 5000.0
        assert snap0["equity_usd"] == 5000.0
        assert snap0["booster_mult"] == pytest.approx(1.50, abs=1e-6)
        assert snap0["recycled_be_cnt"] == 0
        assert snap0["batch_id"] == "CORE9_CAP3_045_5K"
        assert snap0["execution_mode"] == "CORE9_PROP_DRY_RUN"
        assert snap0["base_unit_pct"] == pytest.approx(0.45, abs=1e-6)
        assert snap0["max_open"] == 12 and snap0["max_dir"] == 4 and snap0["max_crypto_dir"] == 3
        assert len(snap0["prop_venues"]) == 9
        assert {"PB_SHORT_DRY", "BTC_LAG_DRY", "VOLEXP_DRY"}.issubset(set(snap0["prop_venues"]))
        r_pb, m_pb, v_pb = st.allocate_core6_paper_risk("PB_SHORT_DRY", "DOGE", "short", now_ts=1_790_000_005)
        assert v_pb is None and m_pb == pytest.approx(1.50 * 1.15, abs=0.02) and r_pb == pytest.approx(38.81, abs=0.25)
        r_lag, m_lag, v_lag = st.allocate_core6_paper_risk("BTC_LAG_DRY", "ETH", "long", now_ts=1_790_000_006)
        assert v_lag is None and m_lag == pytest.approx(1.50 * 0.55, abs=0.02)
        r_vx, m_vx, v_vx = st.allocate_core6_paper_risk("VOLEXP_DRY", "SOL", "short", now_ts=1_790_000_007)
        assert v_vx is None and m_vx == pytest.approx(1.50 * 0.50, abs=0.02)
        assert snap0["static_floor_usd"] == pytest.approx(4500.0, abs=1e-6)
        assert snap0["daily_lim_pct"] == pytest.approx(5.0, abs=1e-6)
        assert snap0["max_heat_pct"] == pytest.approx(3.5, abs=1e-6)
        assert snap0["phase1_target_usd"] == pytest.approx(5400.0, abs=1e-6)
        assert snap0["phase2_target_usd"] == pytest.approx(5250.0, abs=1e-6)

        risk1, mult1, veto1 = st.allocate_core6_paper_risk("COMM7_DRY", "XAU", "short", now_ts=1_790_000_010)
        assert veto1 is None
        assert risk1 == pytest.approx(38.81, abs=0.25)
        assert mult1 == pytest.approx(1.50 * 1.15, abs=0.02)

        # Open 2 Core-6 trades in same 4H bar -> hits 2/bar cap on 3rd
        st.open_trade(signal_key="SIG_C1", mode="DRY", venue="COMM7_DRY", sym="XAU", side="short", entry_px=2600.0, sl_px=2650.0, tp_px=2450.0, risk_usd=risk1, size_mult=1.725, opened_ts=1_790_000_020)
        risk2, _, veto2 = st.allocate_core6_paper_risk("SP_EMA1597_DRY", "BTC", "short", now_ts=1_790_000_030)
        assert veto2 is None
        st.open_trade(signal_key="SIG_C2", mode="DRY", venue="SP_EMA1597_DRY", sym="BTC", side="short", entry_px=50000.0, sl_px=51000.0, tp_px=46000.0, risk_usd=risk2, size_mult=1.725, opened_ts=1_790_000_040)
        risk3, _, veto3 = st.allocate_core6_paper_risk("NEST4H1H_DRY", "ETH", "short", now_ts=1_790_000_050)
        assert risk3 == 0.0 and "4H bar cap" in str(veto3)

        # 2. Demoted S2 (BRK4H_DRY) and S3 (VWAP4H_DRY) NEVER block Core-6 same-symbol dedup
        st.open_trade(signal_key="SIG_S2", mode="DRY", venue="BRK4H_DRY", sym="SOL", side="short", entry_px=150.0, sl_px=155.0, tp_px=140.0, risk_usd=15.0, opened_ts=1_790_000_060)
        st.open_trade(signal_key="SIG_S3", mode="DRY", venue="VWAP4H_DRY", sym="ETH", side="short", entry_px=3000.0, sl_px=3100.0, tp_px=2800.0, risk_usd=15.0, opened_ts=1_790_000_070)
        assert st.has_open_core_sym("SOL", venues_override=CORE6_VENUES) is None
        assert st.has_open_core_sym("BTC", venues_override=CORE6_VENUES) == "SP_EMA1597_DRY"

        # Next 4H bar: advance clock by 14,400s
        next_bar = 1_790_000_010 + 14400
        # Open 2 more trades in next bar (ETH, SOL) -> active risk count = 2 -> booster drops to 1.20x -> ETH allowed even though VWAP4H holds ETH
        r_eth, m_eth, v_eth = st.allocate_core6_paper_risk("NEST4H1H_DRY", "ETH", "short", now_ts=next_bar)
        assert v_eth is None and m_eth == pytest.approx(1.20 * 1.10, abs=0.02)
        st.open_trade(signal_key="SIG_C3", mode="DRY", venue="NEST4H1H_DRY", sym="ETH", side="short", entry_px=3000.0, sl_px=3100.0, tp_px=2700.0, risk_usd=r_eth, size_mult=m_eth, opened_ts=next_bar + 5)

        # Mark XAU (COMM7_DRY) as moved to break-even (max_r=1.6, sl_cur <= entry_px) -> recycled free slot!
        with st._lock:
            st._conn.execute("UPDATE trades SET max_r=1.65, sl_cur=2600.0, trail_phase='LOCK_BE' WHERE signal_key='SIG_C1'")
            st._conn.commit()
        snap_be = st.paper_5k_snapshot(now_ts=next_bar + 10)
        assert snap_be["recycled_be_cnt"] == 1
        assert snap_be["active_risk_cnt"] == 2  # only BTC and ETH count toward heat (XAU is risk-free)
        # F8: total open_cnt=3 (XAU+BTC+ETH) sets booster=1.20x so BE-recycled slots cannot trigger 1.50x late-trend over-betting
        assert snap_be["open_cnt"] == 3 and snap_be["booster_mult"] == pytest.approx(1.20, abs=1e-6)

        # Crypto-beta SHORT cap (3/3): BTC + ETH + LINK already active crypto shorts -> 4th crypto short vetoed!
        st.open_trade(signal_key="SIG_H1", mode="DRY", venue="VWAP6H_DRY", sym="LINK", side="short", entry_px=20.0, sl_px=21.0, tp_px=18.0, risk_usd=130.0, opened_ts=next_bar + 20)
        r_cb, _, v_cb = st.allocate_core6_paper_risk("TL4H_DRY", "ADA", "short", now_ts=next_bar + 14400)
        assert r_cb == 0.0 and "Crypto-beta SHORT cap (3/3)" in str(v_cb)
        # Heat cap guard: opposite-side crypto LONG bypasses crypto-beta SHORT cap and hits 3.5% ($175) heat cap!
        r_cap, _, v_cap = st.allocate_core6_paper_risk("TL4H_DRY", "ADA", "long", now_ts=next_bar + 14400)
        assert r_cap == 0.0 and "heat cap" in str(v_cap)

        # F9: PAPER_5K_MAX_OPEN=12 total open cap blocks new dispatch cleanly (4 open + 8 = 12)
        for k_fill in range(8):
            st.open_trade(signal_key=f"SIG_MO_{k_fill}", mode="DRY", venue="VWAP6H_DRY", sym=f"SYM{k_fill}", side="short", entry_px=10.0, sl_px=10.5, tp_px=9.0, risk_usd=1.0, opened_ts=next_bar + 30 + k_fill)
        r_mo, _, v_mo = st.allocate_core6_paper_risk("TL4H_DRY", "XRP", "short", now_ts=next_bar + 28800)
        assert r_mo == 0.0 and "max open cap (12/12)" in str(v_mo)

        # Check cross-lane dedup covers PB_SHORT_DRY inside CORE9_PROP_VENUES
        st.open_trade(signal_key="SIG_PB_DED", mode="DRY", venue="PB_SHORT_DRY", sym="AVAX", side="short", entry_px=30.0, sl_px=32.0, tp_px=25.0, risk_usd=15.0, opened_ts=1_790_000_015)
        assert st.has_open_core_sym("AVAX", exclude_venue="SP_EMA1597_DRY") == "PB_SHORT_DRY"
        assert st.has_open_core_sym("AVAX", exclude_venue="PB_SHORT_DRY") is None
        with st._lock:
            st._conn.execute("DELETE FROM trades WHERE signal_key='SIG_PB_DED'")
            st._conn.commit()
        # Verify UI HTML contains Paper $5K dashboard hooks, batch label, and proper strategy names
        html = Path("coinglass_live_3058/static/index.html").read_text(encoding="utf-8")
        for tok in ("paper5kBadge", "k5kEq", "k5kHeat", "k5kBoost", "SIM_5K", "/api/equity-curve-5k", "Watch Only", "Priority #1", "CORE6_DRY_V2_DEBIASED", "6H Trendline Breakout"):
            assert tok in html
    finally:
        st.close()


def test_core6_v2_debiased_parity_fixes(tmp_path):
    """Regression test locking S1 4h OI, L5 6-bar (24h) slope, S7 SMA14 ATR, S1 mkt_imb<=0.30 veto, and CFT UTC day rollover."""
    from pathlib import Path
    from coinglass_live_3058.engine import _sma_atr14
    from coinglass_live_3058.store import CG3058Store

    hi = [10.0 + i for i in range(20)]
    lo = [8.0 + i for i in range(20)]
    cl = [9.0 + i for i in range(20)]
    atr_s = _sma_atr14(hi, lo, cl)
    assert atr_s[12] == 0.0 and atr_s[13] == pytest.approx(2.0, abs=1e-9) and atr_s[19] == pytest.approx(2.0, abs=1e-9)

    eng_src = Path("coinglass_live_3058/engine.py").read_text(encoding="utf-8")
    assert "oi_map.get(t - 8 * 1800)" in eng_src
    assert "float(h4_ema[-7])" in eng_src
    assert "SP_EMA1597_MKT_VETO" in eng_src
    assert "atr = _sma_atr14(hi, lo, cl)" in eng_src

    st = CG3058Store(db_path=tmp_path / "cft_roll.db")
    try:
        s_d1 = st.paper_5k_snapshot(now_ts=1_790_000_000)
        assert s_d1["daily_open_eq_usd"] == 5000.0
        st.open_trade(signal_key="SIG_DAY", mode="DRY", venue="COMM7_DRY", sym="XAU", side="long", entry_px=2500.0, sl_px=2450.0, tp_px=2650.0, risk_usd=50.0, opened_ts=1_790_000_010)
        with st._lock:
            st._conn.execute("UPDATE trades SET status='CLOSED', realized_usd=150.0, realized_r=3.0, closed_ts=1790000050 WHERE signal_key='SIG_DAY'")
            st._conn.commit()
        s_same = st.paper_5k_snapshot(now_ts=1_790_000_100)
        assert s_same["daily_open_eq_usd"] == 5000.0 and s_same["daily_dd_pct"] == pytest.approx(3.0, abs=1e-6)
        # Advance +1 full UTC day -> daily baseline rolls forward to $5,150.00!
        s_next = st.paper_5k_snapshot(now_ts=1_790_086_400)
        assert s_next["daily_open_eq_usd"] == pytest.approx(5150.0, abs=1e-6) and s_next["daily_dd_pct"] == pytest.approx(0.0, abs=1e-6)
    finally:
        st.close()


def test_production_readiness_guards_and_parity(tmp_path: Path) -> None:
    """Lock BF39<->alpha_baskets 100% parity, orphan-trade detector, CFT opposite-side MT5 guard, and CG_BAR_REVISION filter."""
    from types import SimpleNamespace
    from coinglass_live_3058 import engine as eng_mod

    ab_path = Path(__file__).resolve().parents[1] / "data" / "runtime" / "alpha_baskets.json"
    ab = json.loads(ab_path.read_text(encoding="utf-8"))["baskets"]

    def _bset(k: str) -> set[str]:
        raw = ab[k].get("assets") if isinstance(ab[k], dict) else ab[k]
        return {(x.get("sym") if isinstance(x, dict) else str(x)).upper() for x in raw}

    bf39 = set(eng_mod.BF_CRYPTO_32) | set(eng_mod.BF_COMM_7)
    assert len(bf39) == 39
    expected_map = {
        "DRY_COMM7": set(eng_mod.BF_COMM_7),
        "DRY_SP": set(eng_mod.SP_EMA1597_SYMS_21),
        "LIVE_DELTA": set(eng_mod.SP_EMA1597_SYMS_21),
        "LIVE_MT5": set(eng_mod.SP_LIVE_MT5_SYMS),
        "DRY_NEST": set(eng_mod.NEST_SHADOW_SYMS),
        "DRY_VWAP6H": set(eng_mod.BRK4H_SHADOW_SYMS),
        "DRY_TL4H": set(eng_mod.BRK4H_SHADOW_SYMS),
        "DRY_FIB_GP": set(eng_mod.BRK4H_SHADOW_SYMS),
        "DRY_BRK4H": set(eng_mod.BRK4H_SHADOW_SYMS),
        "DRY_VWAP4H": set(eng_mod.BRK4H_SHADOW_SYMS),
    }
    covered: set[str] = set()
    for bk, eset in expected_map.items():
        bs = _bset(bk)
        assert bs == eset, f"{bk} mismatch: basket-only={sorted(bs-eset)} engine-only={sorted(eset-bs)}"
        assert not (bs - bf39), f"{bk} has non-BF39 symbols: {sorted(bs - bf39)}"
        covered |= bs
    assert bf39 - covered == set(), f"Unmapped BF39 assets: {sorted(bf39 - covered)}"

    # CFT opposite-side MT5 net-exposure guard
    p_sell_xau = SimpleNamespace(ticket=101, symbol="XAUUSD", type=1)
    p_buy_btc = SimpleNamespace(ticket=102, symbol="BTCUSD", type=0)
    assert eng_mod._find_opposite_mt5_pos([p_sell_xau, p_buy_btc], "XAUUSD", "long") is p_sell_xau
    assert eng_mod._find_opposite_mt5_pos([p_sell_xau, p_buy_btc], "XAUUSD", "short") is None
    assert eng_mod._find_opposite_mt5_pos([p_sell_xau, p_buy_btc], "BTCUSD", "short") is p_buy_btc
    assert eng_mod._find_opposite_mt5_pos([p_sell_xau, p_buy_btc], "ETHUSD", "short") is None

    # Orphan-trade detector on temp DB + live cg3058.db has 0 orphans
    st = CG3058Store(db_path=tmp_path / "orphan.db")
    try:
        st.open_trade(signal_key="S1", mode="DRY", venue="DRY", sym="BTC", side="short", entry_px=100.0, sl_px=105.0, tp_px=80.0, risk_usd=10.0, opened_ts=1000)
        st.open_trade(signal_key="S2", mode="DRY", venue="DRY", sym="RIVER", side="long", entry_px=1.0, sl_px=0.9, tp_px=1.3, risk_usd=10.0, opened_ts=1000)
        orphs = st.get_orphan_open_trades(bf39)
        assert [o["sym"] for o in orphs] == ["RIVER"]
    finally:
        st.close()

    live_db = Path(__file__).resolve().parents[1] / "data" / "cg3058.db"
    if live_db.exists():
        import sqlite3
        con = sqlite3.connect(f"file:{live_db}?mode=ro", uri=True)
        try:
            active_universe = bf39 | {str(s).upper() for s in getattr(eng_mod, "DELTA_TOP60_EXTRA_SYMS", ())}
            open_syms = [r[0] for r in con.execute("SELECT sym FROM trades WHERE status='OPEN'").fetchall()]
            assert not [s for s in open_syms if str(s).upper() not in active_universe], f"Orphan open trades in live DB: {open_syms}"
        finally:
            con.close()

    # CG_BAR_REVISION 24h & material threshold present in engine.py
    eng_src = Path("coinglass_live_3058/engine.py").read_text(encoding="utf-8")
    assert "(now_i - t) <= 86400" in eng_src and "MT5_VETO_OPPOSITE" in eng_src


def test_core9_new_shadow_lanes_and_baskets(tmp_path: Path) -> None:
    """Verify 9 Pullback Short, 10 BTC Catch-Up, and 11 Vol Breakdown evaluators, baskets, and time-stops."""
    from coinglass_live_3058 import engine as eng_mod
    from coinglass_live_3058 import store as st_mod

    # Exact basket parity for 3 new Core-9 Upgrade lanes
    ab = json.loads((Path(__file__).resolve().parents[1] / "data" / "runtime" / "alpha_baskets.json").read_text(encoding="utf-8"))["baskets"]
    def _bset(k: str) -> set[str]:
        return {str(x["sym"]).upper() for x in ab[k]}
    assert _bset("DRY_PB_SHORT") == set(eng_mod.BF_CRYPTO_32)
    assert _bset("DRY_BTC_LAG") == set(eng_mod.BF_CRYPTO_32) - {"BTC"}
    assert _bset("DRY_VOLEXP") == set(eng_mod.BF_CRYPTO_32)

    # Synthetic 4H bars for deterministic causal trigger tests
    t0 = 1790000000 - (1790000000 % 14400)
    # 1. Downtrend series for PB_SHORT: steady drop then bounce touching EMA89 with red close below
    bars_dn = []
    for i in range(220):
        px = 200.0 - i * 0.4
        bars_dn.append({"time": t0 + i * 14400, "open": px + 0.5, "high": px + 1.0, "low": px - 1.0, "close": px, "qvol": 1_000_000.0})
    # Last bar wicks up above EMA89 (~130) and closes red below EMA89
    e89_est = eng_mod._ewm_series([b["close"] for b in bars_dn[:-1]], span=89)[-1]
    last_c = e89_est - 1.0
    bars_dn[-1] = {"time": bars_dn[-1]["time"], "open": e89_est - 0.1, "high": e89_est + 0.8, "low": last_c - 0.5, "close": last_c, "qvol": 1_000_000.0}
    now_t = bars_dn[-1]["time"] + 14410
    r_pb = eng_mod.evaluate_pb_short("ETH", bars_dn, btc_below_ema200=True, now_ts=now_t)
    assert r_pb["pb_short_confirmed"] is not None and r_pb["pb_short_confirmed"]["side"] == "short"
    assert eng_mod.evaluate_pb_short("ETH", bars_dn, btc_below_ema200=False, now_ts=now_t)["pb_short_confirmed"] is None

    # 2. BTC Catch-Up LONG: uptrend alt lagging (+0.1%) while BTC jumped (+2.5%)
    bars_up = [{"time": t0 + i * 14400, "open": 100.0 + i * 0.3, "high": 101.0 + i * 0.3, "low": 99.0 + i * 0.3, "close": 100.0 + i * 0.3, "qvol": 1_000_000.0} for i in range(220)]
    bars_up[-1]["close"] = bars_up[-2]["close"] * 1.001
    now_u = bars_up[-1]["time"] + 14410
    r_lg = eng_mod.evaluate_btc_lag("SOL", bars_up, btc_bar_ts=bars_up[-1]["time"], btc_ret1=0.025, now_ts=now_u)
    assert r_lg["btc_lag_confirmed"] is not None and r_lg["btc_lag_confirmed"]["side"] == "long"
    assert eng_mod.evaluate_btc_lag("BTC", bars_up, btc_bar_ts=bars_up[-1]["time"], btc_ret1=0.025, now_ts=now_u)["btc_lag_confirmed"] is None

    # 3. High-Volume Red Breakdown: qvol > 2.2x avg20, strong red body, C < EMA200, OI < -1%
    bars_vx = list(bars_dn)
    bars_vx[-1] = {"time": bars_dn[-1]["time"], "open": 115.0, "high": 115.2, "low": 109.0, "close": 109.2, "qvol": 3_500_000.0}
    assert eng_mod.evaluate_volexp_short("ETH", bars_vx, oi_chg_1_pct=-0.5, now_ts=now_t)["volexp_confirmed"] is None
    r_vx = eng_mod.evaluate_volexp_short("ETH", bars_vx, oi_chg_1_pct=-1.8, now_ts=now_t)
    assert r_vx["volexp_confirmed"] is not None and r_vx["volexp_confirmed"]["side"] == "short"

    # 4. Store hold timeouts & UI markers
    st = CG3058Store(db_path=tmp_path / "core9.db")
    try:
        for ven, key in (("PB_SHORT_DRY", "PB1"), ("BTC_LAG_DRY", "LG1"), ("VOLEXP_DRY", "VX1")):
            st.open_trade(signal_key=key, mode="DRY", venue=ven, sym="ETH", side="short", entry_px=100.0, sl_px=110.0, tp_px=70.0, risk_usd=15.0, opened_ts=1000)
        st.update_open_trades_step3({"ETH": {"high": 101.0, "low": 99.0, "close": 95.0}}, now_ts=1000 + st_mod.PB_SHORT_MAX_HOLD_SEC + 10)
        perf = st.snapshot_strategy_perf()["lanes"]
        assert perf["DRY_PB_SHORT"]["closed_cnt"] == 1
        assert perf["DRY_BTC_LAG"]["closed_cnt"] == 1
        assert perf["DRY_VOLEXP"]["closed_cnt"] == 1
    finally:
        st.close()

    html = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")
    for tok in ("DRY_PB_SHORT", "DRY_BTC_LAG", "DRY_VOLEXP", "4H EMA89 Pullback Short", "BTC Lead-Lag Catch-Up", "4H Volume Breakdown"):
        assert tok in html


def test_codex_audit_p0_p1_fixes(tmp_path: Path) -> None:
    """Golden-fixture regression suite locking every P0/P1 finding from the Codex audit."""
    from types import SimpleNamespace
    from coinglass_live_3058 import engine as eng_mod
    from coinglass_live_3058.store import CG3058Store

    # 1) Stale LOCK_0R / LOCK_1R phase MUST NOT clear active heat when sl_cur still risks 0.5R
    assert CG3058Store.is_trade_risk_free({"entry_px": 100.0, "sl_cur": 105.0, "side": "short", "trail_phase": "LOCK_0R"}) is False
    assert CG3058Store.is_trade_risk_free({"entry_px": 100.0, "sl_cur": 95.0, "side": "long", "trail_phase": "LOCK_1R"}) is False
    assert CG3058Store.is_trade_risk_free({"entry_px": 100.0, "sl_cur": 100.0, "side": "short", "trail_phase": "INITIAL"}) is True
    assert CG3058Store.is_trade_risk_free({"entry_px": 100.0, "sl_cur": 100.0, "side": "long", "trail_phase": "INITIAL"}) is True

    # 2) Persistent daily (-5%) & static (-10% $4,500) breaches + 00:05 UTC BALANCE baseline + headroom clamp + read-only persist=False
    st = CG3058Store(db_path=tmp_path / "breach.db")
    try:
        t0 = 1_790_000_000
        # persist=False MUST NOT write KV keys
        _ = st.paper_5k_snapshot(now_ts=t0, persist=False)
        assert st.get_kv("paper_5k_day_key", None) is None

        # Balance baseline ignores unrealized open PnL at rollover
        st.open_trade(signal_key="OPEN_U", mode="DRY", venue="COMM7_DRY", sym="XAU", side="short", entry_px=2500.0, sl_px=2550.0, tp_px=2350.0, risk_usd=50.0, opened_ts=t0)
        with st._lock:
            st._conn.execute("UPDATE trades SET realized_usd=-100.0 WHERE signal_key='OPEN_U'")
            st._conn.commit()
        s_roll = st.paper_5k_snapshot(now_ts=t0 + 86400, persist=True)
        assert s_roll["balance_usd"] == pytest.approx(5000.0, abs=1e-6)
        assert s_roll["daily_open_bal_usd"] == pytest.approx(5000.0, abs=1e-6)
        assert s_roll["equity_usd"] == pytest.approx(4900.0, abs=1e-6)

        # -6% daily breach latches & blocks admission, then clears on next UTC 00:05 rollover (if above static floor)
        with st._lock:
            st._conn.execute("UPDATE trades SET realized_usd=-300.0 WHERE signal_key='OPEN_U'")
            st._conn.commit()
        r_d, _, v_d = st.allocate_core6_paper_risk("PB_SHORT_DRY", "BTC", "short", now_ts=t0 + 86500)
        assert r_d == 0.0 and "DAILY BREACHED" in str(v_d)
        # Recover unrealized loss to -$100 and advance past next 00:05 UTC -> daily breach clears
        with st._lock:
            st._conn.execute("UPDATE trades SET realized_usd=-100.0 WHERE signal_key='OPEN_U'")
            st._conn.commit()
        r_ok, _, v_ok = st.allocate_core6_paper_risk("PB_SHORT_DRY", "BTC", "short", now_ts=t0 + 2 * 86400)
        assert v_ok is None and r_ok > 0.0

        # Static headroom clamps allocation when near $4,500 floor (include valid closed_ts per R3!)
        with st._lock:
            st._conn.execute("UPDATE trades SET status='CLOSED', realized_usd=-460.0, closed_ts=? WHERE signal_key='OPEN_U'", (t0 + 2 * 86400,))
            st._conn.commit()
        r_hr, _, v_hr = st.allocate_core6_paper_risk("PB_SHORT_DRY", "ETH", "short", now_ts=t0 + 3 * 86400)
        assert v_hr is None and r_hr <= 40.0 + 1e-6

        # $4,450 static breach latches PERMANENTLY even across daily rollover!
        with st._lock:
            st._conn.execute("UPDATE trades SET realized_usd=-550.0, closed_ts=? WHERE signal_key='OPEN_U'", (t0 + 3 * 86400 + 30,))
            st._conn.commit()
        r_s1, _, v_s1 = st.allocate_core6_paper_risk("PB_SHORT_DRY", "SOL", "short", now_ts=t0 + 3 * 86400 + 60)
        assert r_s1 == 0.0 and "STATIC BREACHED" in str(v_s1)
        r_s2, _, v_s2 = st.allocate_core6_paper_risk("PB_SHORT_DRY", "SOL", "short", now_ts=t0 + 5 * 86400)
        assert r_s2 == 0.0 and "STATIC BREACHED" in str(v_s2)
    finally:
        st.close()

    # 3) evaluate_pb_short rejects mismatched BTC closed-bar timestamp (zero stale BTC regime leak)
    bars = [
        {"time": 1_700_000_000 + i * 14400, "open": 100.0 - i * 0.1, "high": 100.5 - i * 0.1, "low": 99.0 - i * 0.1, "close": 99.5 - i * 0.1, "qvol": 1e6}
        for i in range(220)
    ]
    last_ts = int(bars[-1]["time"])
    mismatch = eng_mod.evaluate_pb_short("ETH", bars, btc_bar_ts=last_ts - 14400, btc_below_ema200=True, now_ts=last_ts + 14500)
    assert mismatch["pb_short_confirmed"] is None

    # 4) R6: _fetch_binance_4h_oi1 uses SINGLE frozen bar_open_ts convention (rejects close_ts AND future rows!)
    fake_eng = eng_mod.CG3058Engine.__new__(eng_mod.CG3058Engine)
    fake_eng._lock = __import__("threading").RLock()
    fake_eng._fapi_oi1_cache = {}
    sig_ts = 1_790_000_000
    # Future bucket + close_ts ONLY -> MUST return None (no fallback to close_ts!)
    fake_eng._http_json = lambda url, timeout=6.0: [
        {"timestamp": sig_ts * 1000, "sumOpenInterestValue": "1000000"},
        {"timestamp": (sig_ts + 14400) * 1000, "sumOpenInterestValue": "960000"},
    ]
    assert fake_eng._fetch_binance_4h_oi1("BTCUSDT", signal_bar_ts=sig_ts, now_ts=sig_ts + 20000) is None
    # Exact (prev_ts, sig_ts) computes exact -4.0%, even with poisoned future bucket present!
    fake_eng._fapi_oi1_cache.clear()
    fake_eng._http_json = lambda url, timeout=6.0: [
        {"timestamp": sig_ts * 1000, "sumOpenInterestValue": "960000"},
        {"timestamp": (sig_ts - 14400) * 1000, "sumOpenInterestValue": "1000000"},
        {"timestamp": (sig_ts + 14400) * 1000, "sumOpenInterestValue": "500000"},
    ]
    assert fake_eng._fetch_binance_4h_oi1("BTCUSDT", signal_bar_ts=sig_ts, now_ts=sig_ts + 20000) == pytest.approx(-4.0, abs=1e-6)
    _ = SimpleNamespace


def test_opus_r1_r3_r4_atomic_baseline_and_staleness(tmp_path: Path) -> None:
    """Lock Opus 5.6 defects R1 (atomic admission), R3 (00:05 UTC balance reconstruction & BASELINE_UNKNOWN), and R4 (UNRESOLVED_MARK)."""
    from datetime import datetime, timezone
    from coinglass_live_3058.store import CG3058Store

    st = CG3058Store(db_path=tmp_path / "opus.db")
    try:
        # R3: Trade closed at 00:03 UTC (BEFORE 00:05 UTC boundary) must be inside the 00:05 baseline when restarting at 03:00 UTC!
        b_0005 = int(datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc).timestamp())
        t_0003 = b_0005 - 120
        t_0300 = b_0005 + 3 * 3600
        st.open_trade(signal_key="R3_PRE", mode="DRY", venue="COMM7_DRY", sym="XAU", side="short", entry_px=2500.0, sl_px=2550.0, tp_px=2350.0, risk_usd=25.0, opened_ts=t_0003 - 3600)
        with st._lock:
            st._conn.execute("UPDATE trades SET status='CLOSED', realized_usd=-125.0, closed_ts=? WHERE signal_key='R3_PRE'", (t_0003,))
            st._conn.commit()
        # Close another loss at 00:10 UTC (AFTER 00:05 UTC boundary) -> must NOT shift the 00:05 UTC baseline!
        st.open_trade(signal_key="R3_POST", mode="DRY", venue="PB_SHORT_DRY", sym="BTC", side="short", entry_px=50000.0, sl_px=51000.0, tp_px=47000.0, risk_usd=25.0, opened_ts=b_0005 + 60)
        with st._lock:
            st._conn.execute("UPDATE trades SET status='CLOSED', realized_usd=-100.0, closed_ts=? WHERE signal_key='R3_POST'", (b_0005 + 300,))
            st._conn.commit()
        snap_0300 = st.paper_5k_snapshot(now_ts=t_0300, persist=True)
        assert snap_0300["daily_open_bal_usd"] == pytest.approx(4875.0, abs=1e-6)  # 5000 - 125 only!
        assert snap_0300["balance_usd"] == pytest.approx(4775.0, abs=1e-6)

        # R3 fail-closed: closed trade missing closed_ts triggers BASELINE_UNKNOWN veto
        st.open_trade(signal_key="R3_BAD", mode="DRY", venue="TL4H_DRY", sym="ETH", side="short", entry_px=2000.0, sl_px=2100.0, tp_px=1800.0, risk_usd=20.0, opened_ts=b_0005 + 100)
        with st._lock:
            st._conn.execute("UPDATE trades SET status='CLOSED', realized_usd=-10.0, closed_ts=NULL WHERE signal_key='R3_BAD'")
            st._conn.commit()
        ok_b, _, _, v_b = st.admit_and_open_paper_trade(signal_key="R3_TRY", venue="PB_SHORT_DRY", sym="SOL", side="short", entry_px=100.0, sl_px=105.0, tp_px=90.0, now_ts=t_0300, check_stale_marks=False)
        assert not ok_b and "BASELINE_UNKNOWN" in str(v_b)
        with st._lock:
            st._conn.execute("UPDATE trades SET closed_ts=? WHERE signal_key='R3_BAD'", (b_0005 + 600,))
            st._conn.commit()

        # R4: Frozen mark older than 180s vetoes admission with UNRESOLVED_MARK (fresh 4H bar so bar_entries==0)
        t_r4 = t_0300 + 14400
        ok_m, _, _, _ = st.admit_and_open_paper_trade(signal_key="R4_OPEN", venue="PB_SHORT_DRY", sym="ADA", side="short", entry_px=1.0, sl_px=1.05, tp_px=0.9, now_ts=t_r4, check_stale_marks=False)
        assert ok_m is True
        ok_s, _, _, v_s = st.admit_and_open_paper_trade(signal_key="R4_NEXT", venue="BTC_LAG_DRY", sym="LINK", side="short", entry_px=10.0, sl_px=10.5, tp_px=9.0, now_ts=t_r4 + 600, check_stale_marks=True)
        assert not ok_s and "UNRESOLVED_MARK" in str(v_s) and "ADA" in str(v_s)

        # R1: Atomic admit enforces 2/4H bar cap cleanly (1 already open in same 4H bar -> only 1 more allowed!)
        ok_a1, _, _, v_a1 = st.admit_and_open_paper_trade(signal_key="R1_1", venue="BTC_LAG_DRY", sym="LINK", side="short", entry_px=10.0, sl_px=10.5, tp_px=9.0, now_ts=t_r4 + 30, check_stale_marks=True)
        ok_a2, _, _, v_a2 = st.admit_and_open_paper_trade(signal_key="R1_2", venue="VOLEXP_DRY", sym="DOT", side="short", entry_px=5.0, sl_px=5.2, tp_px=4.4, now_ts=t_r4 + 40, check_stale_marks=True)
        assert ok_a1 is True and v_a1 is None
        assert ok_a2 is False and "4H bar cap" in str(v_a2)
    finally:
        st.close()


def test_core9_rules_pure_and_store_sync() -> None:
    """Verify core9_rules is zero-IO single source of truth synced with store.py, incl. max_crypto_dir."""
    from coinglass_live_3058 import core9_rules as c9r
    from coinglass_live_3058 import store as st_mod

    assert st_mod.CORE9_PROP_VENUES == c9r.CORE9_PROP_VENUES
    assert st_mod.CORE9_PROP_MULTS == c9r.CORE9_PROP_MULTS
    assert st_mod.PAPER_5K_BASE_UNIT_PCT == c9r.DEFAULT_BASE_UNIT_PCT
    assert st_mod.PAPER_5K_MAX_HEAT_PCT == c9r.DEFAULT_MAX_HEAT_PCT
    assert st_mod.PAPER_5K_MAX_OPEN == c9r.DEFAULT_MAX_OPEN
    assert st_mod.PAPER_5K_MAX_DIR == c9r.DEFAULT_MAX_DIR
    assert st_mod.PAPER_5K_MAX_CRYPTO_DIR == c9r.DEFAULT_MAX_CRYPTO_DIR == 3
    assert c9r.is_stop_risk_free("short", 100.0, 100.0) is True
    assert c9r.is_stop_risk_free("short", 100.0, 101.0) is False
    assert c9r.is_stop_risk_free("long", 100.0, 99.0) is False
    assert c9r.is_stop_risk_free("long", 100.0, 100.5) is True

    cfg = c9r.RulesConfig(max_crypto_dir=3)
    ps = c9r.PaperState(
        balance_usd=5000.0, equity_usd=5000.0, peak_equity_usd=5000.0, day_key="2026-12-27",
        day_open_ref_usd=5000.0, daily_breached=False, static_breached=False, breach_reason="",
        open_cnt=3, active_risk_cnt=3, active_heat_usd=60.0, short_risk_cnt=3, long_risk_cnt=0,
        crypto_short_cnt=3, crypto_long_cnt=0, bar_entries_4h=0, open_syms={"BTC": "PB_SHORT_DRY"},
    )
    a_c, _, v_c = c9r.admit(ps, c9r.AdmitIntent(venue="TL4H_DRY", sym="ETH", side="short", is_crypto=True), cfg)
    assert a_c == 0.0 and "Crypto-beta SHORT cap" in str(v_c)
    # Commodity lane bypasses crypto-beta cap cleanly
    a_m, _, v_m = c9r.admit(ps, c9r.AdmitIntent(venue="COMM7_DRY", sym="XAU", side="short", is_crypto=False), cfg)
    assert a_m > 0.0 and v_m is None


def test_opus_r1_two_process_concurrency(tmp_path: Path) -> None:
    """R1: Two real OS processes hammering admit_and_open_paper_trade simultaneously cannot exceed bar/heat/open caps."""
    import sqlite3
    import subprocess
    import sys

    db_path = tmp_path / "r1_2proc.db"
    from coinglass_live_3058.store import CG3058Store
    init_st = CG3058Store(db_path=db_path)
    init_st.close()

    worker_script = tmp_path / "r1_worker.py"
    worker_script.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "from coinglass_live_3058.store import CG3058Store\n"
        "db = Path(sys.argv[1])\n"
        "wid = sys.argv[2]\n"
        "st = CG3058Store(db_path=db)\n"
        "t0 = 1798329600\n"
        "try:\n"
        "    for b in range(10):\n"
        "        for j in range(4):\n"
        "            sym = f'S{b}_{wid}_{j}'\n"
        "            sd = 'short' if (b + j) % 2 == 0 else 'long'\n"
        "            st.admit_and_open_paper_trade(\n"
        "                signal_key=f'K_{wid}_{b}_{j}', venue='PB_SHORT_DRY', sym=sym,\n"
        "                side=sd, entry_px=100.0, sl_px=(105.0 if sd == 'short' else 95.0),\n"
        "                tp_px=(90.0 if sd == 'short' else 110.0), now_ts=t0 + b * 14400 + j * 10,\n"
        "                check_stale_marks=False,\n"
        "            )\n"
        "finally:\n"
        "    st.close()\n",
        encoding="utf-8",
    )
    import os
    repo_root = str(Path(__file__).resolve().parents[2])
    env = {**os.environ, "PYTHONPATH": repo_root}
    p1 = subprocess.Popen([sys.executable, str(worker_script), str(db_path), "A"], env=env, cwd=repo_root)
    p2 = subprocess.Popen([sys.executable, str(worker_script), str(db_path), "B"], env=env, cwd=repo_root)
    assert p1.wait(timeout=30) == 0
    assert p2.wait(timeout=30) == 0

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT opened_ts, risk_usd FROM trades WHERE status='OPEN'").fetchall()
        assert len(rows) <= 12, f"open cap violated: {len(rows)}"
        tot_heat = sum(float(r[1]) for r in rows)
        assert tot_heat <= 5000.0 * 0.035 + 0.05, f"heat cap violated: {tot_heat}"
        by_bar: dict[int, int] = {}
        for ts_o, _ in rows:
            bk = (int(ts_o) // 14400) * 14400
            by_bar[bk] = by_bar.get(bk, 0) + 1
        assert all(c <= 2 for c in by_bar.values()), f"4H bar cap violated: {by_bar}"
    finally:
        conn.close()


def test_opus_r2_atomic_rollover_kv_rollback(tmp_path: Path) -> None:
    """R2: Simulated crash mid-rollover rolls back ALL KV writes (never half-written day_key / baseline)."""
    from datetime import datetime, timezone
    from coinglass_live_3058.store import CG3058Store

    st = CG3058Store(db_path=tmp_path / "r2_atomic.db")
    try:
        b_0005 = int(datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc).timestamp())
        # Inject trigger aborting the 3rd KV key ('paper_5k_day_open_eq')
        with st._lock:
            st._conn.execute(
                "CREATE TRIGGER fail_rollover BEFORE INSERT ON kv "
                "WHEN NEW.key = 'paper_5k_day_open_eq' "
                "BEGIN SELECT RAISE(ABORT, 'simulated_crash'); END"
            )
            st._conn.commit()
        with pytest.raises(Exception, match="simulated_crash"):
            st.paper_5k_snapshot(now_ts=b_0005 + 60, persist=True)
        # Neither day_key nor day_open_bal may be persisted!
        assert st.get_kv("paper_5k_day_key", None) is None
        assert st.get_kv("paper_5k_day_open_bal", None) is None
    finally:
        st.close()


def test_opus_r5_btc_hoisted_order_invariance(tmp_path: Path) -> None:
    """R5: run_one_cycle() produces identical ETH/SOL BTC-regime context whether BTC is first or last in self.assets."""
    import threading
    from coinglass_live_3058 import engine as eng_mod
    from coinglass_live_3058.store import CG3058Store

    def _run_with_order(syms: list[str]) -> dict[str, Any]:
        st = CG3058Store(db_path=tmp_path / f"r5_{'_'.join(syms)}.db")
        try:
            eng = eng_mod.CG3058Engine.__new__(eng_mod.CG3058Engine)
            eng._lock = threading.RLock()
            eng._stop = threading.Event()
            eng.store = st
            eng.assets = [{"sym": s} for s in syms]
            eng.asset_rows = {}
            eng.cycle_count = 0
            eng.last_cycle_ms = 0
            eng.last_poll_err_count = 0
            eng.last_cycle_utc = ""
            eng._pending_retries = {}
            eng._last_delta_sync_ts = 10**12
            eng._last_mt5_sync_ts = 10**12
            eng._trail_status = {}
            eng._btc_h4_by_ts = {}
            eng._record_bar_snapshot = lambda ev: None
            for nm in (
                "_maybe_dispatch_signal", "_maybe_dispatch_ct_long", "_maybe_dispatch_fund_z",
                "_maybe_dispatch_h4_bidir", "_maybe_dispatch_perpdisc", "_maybe_dispatch_comm7",
                "_maybe_dispatch_sp_ema1597", "_maybe_dispatch_nest4h1h", "_maybe_dispatch_vwap6h",
                "_maybe_dispatch_tl4h", "_maybe_dispatch_fib_gp", "_maybe_dispatch_vwap4h",
                "_maybe_dispatch_brk4h", "_maybe_dispatch_pb_short", "_maybe_dispatch_btc_lag",
                "_maybe_dispatch_volexp",
            ):
                setattr(eng, nm, lambda ev, meta: None)
            eng._flush_pending_retries = lambda now_ts=None: None
            eng.sync_live_delta_trails = lambda now_ts=None: None
            eng.sync_live_mt5_trails = lambda now_ts=None: None
            seen_by_alt: dict[str, bool | None] = {}

            def _fake_refresh(meta: dict[str, Any]) -> dict[str, Any]:
                s = meta["sym"]
                if s == "BTC":
                    with eng._lock:
                        eng._btc_h4_by_ts[1798329600] = True
                else:
                    with eng._lock:
                        seen_by_alt[s] = eng._btc_h4_by_ts.get(1798329600)
                return {"sym": s, "price": 100.0, "high": 101.0, "low": 99.0, "confirmed": None}

            eng._refresh_asset_live = _fake_refresh
            eng.run_one_cycle()
            return dict(sorted(seen_by_alt.items()))
        finally:
            st.close()

    r_first = _run_with_order(["BTC", "ETH", "SOL"])
    r_last = _run_with_order(["ETH", "SOL", "BTC"])
    assert r_first == {"ETH": True, "SOL": True}
    assert r_last == {"ETH": True, "SOL": True}
    assert r_first == r_last


def test_opus_r7_ticketless_fill_pending_reconcile_and_sl0_hard_veto(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R7: (a) SL=0 unknown risk vetoes even in free-margin mode; (b) ticket-less fill stays PENDING_RECONCILE."""
    import sys
    import threading
    import time
    from types import SimpleNamespace
    from coinglass_live_3058 import engine as eng_mod
    from coinglass_live_3058.store import CG3058Store

    st = CG3058Store(db_path=tmp_path / "r7.db")
    try:
        eng = eng_mod.CG3058Engine.__new__(eng_mod.CG3058Engine)
        eng._lock = threading.RLock()
        eng._mt5_lock = threading.RLock()
        eng.store = st
        eng._mt5_clock_ts = int(time.time())
        eng._mt5_clock_off_sec = 0
        eng._has_open_factor_twin = lambda sym, venue: None
        eng._queue_retry = lambda *a, **k: None

        now_i = int(time.time())
        old_pos = SimpleNamespace(ticket=111, symbol="BTCUSD", type=1, volume=0.01, price_open=95000.0, sl=96000.0, magic=42010, time=now_i - 3600, time_msc=(now_i - 3600) * 1000)
        sl0_pos = SimpleNamespace(ticket=222, symbol="ETHUSD", type=1, volume=0.01, price_open=3000.0, sl=0.0, magic=0, time=now_i - 3600, time_msc=(now_i - 3600) * 1000)
        send_calls = []

        def _make_mt5(poss):
            return SimpleNamespace(
                TRADE_ACTION_DEAL=1, ORDER_TYPE_SELL=1, ORDER_TYPE_BUY=0, ORDER_TIME_GTC=0,
                ORDER_FILLING_IOC=1, ORDER_FILLING_FOK=0, ORDER_FILLING_RETURN=2,
                initialize=lambda: True,
                account_info=lambda: SimpleNamespace(login=1, equity=5000.0, margin_free=4000.0, trade_expert=True, trade_allowed=True),
                symbol_info=lambda s: SimpleNamespace(digits=2, point=0.01, trade_tick_size=0.01, trade_tick_value=0.01, volume_min=0.01, volume_max=10.0, volume_step=0.01, filling_mode=2),
                symbol_info_tick=lambda s: SimpleNamespace(bid=95000.0, ask=95010.0, time=now_i, time_msc=now_i * 1000),
                order_calc_margin=lambda *a: 100.0,
                order_calc_profit=lambda ot, sym, vol, p1, p2: -abs(p2 - p1) * vol,
                positions_get=lambda symbol=None: [p for p in poss if symbol is None or p.symbol == symbol],
                orders_get=lambda: [],
                order_send=lambda req: (send_calls.append(req) or SimpleNamespace(retcode=10009, position=0, order=0, comment="ok")),
            )

        cfm = {"side": "short", "entry_px": 95000.0, "sl_px": 96000.0, "atr": 500.0, "tp_r": 3.0}

        # (a) Free-margin mode (mt5_enforce_equity_cap=False) must STILL hard-veto SL=0!
        st.set_kv("mt5_enforce_equity_cap", False)
        monkeypatch.setitem(sys.modules, "MetaTrader5", _make_mt5([sl0_pos]))
        eng._dispatch_mt5_gui("SIG_R7_SL0", "BTC", "BTCUSD", cfm)
        assert len(send_calls) == 0
        with st._lock:
            ev_types = [r[0] for r in st._conn.execute("SELECT event_type FROM events ORDER BY id DESC LIMIT 5").fetchall()]
        assert "MT5_VETO_UNKNOWN_RISK" in ev_types

        # (b) Pre-existing position 111 on BTCUSD + ticket-less fill -> PENDING_RECONCILE, venue_pos_id=None!
        monkeypatch.setitem(sys.modules, "MetaTrader5", _make_mt5([old_pos]))
        eng._dispatch_mt5_gui("SIG_R7_TICKETLESS", "BTC", "BTCUSD", cfm)
        assert len(send_calls) == 1
        with st._lock:
            row = st._conn.execute("SELECT venue_pos_id, trail_phase FROM trades WHERE signal_key='MT5:SIG_R7_TICKETLESS'").fetchone()
        assert row is not None and row[0] is None and row[1] == "PENDING_RECONCILE"
    finally:
        st.close()


def test_forensic_sp_mkt_veto_maxr_tp_bos5m_step4r_and_live_link(tmp_path: Path, monkeypatch) -> None:
    """Lock 4 audit bug fixes: (1) SP_EMA1597_MKT_VETO blocks LIVE dispatch too, (2) sp_watch tags counter-trend, (3) max_r updates on TP_HIT, (4) BOS5M live uses STEP4R + DRY_SP live_open link."""
    import time as _time
    from coinglass_live_3058.engine import CG3058Engine, evaluate_sp_ema1597_30m
    from coinglass_live_3058.store import CG3058Store

    st = CG3058Store(db_path=tmp_path / "forensic.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        now_i = int(_time.time())
        t_bar = ((now_i - 1800) // 1800) * 1800
        # 1. SP_EMA1597_MKT_VETO must return BEFORE live Delta dispatch
        st.set_kv("sp_ema1597_exec_enabled", True)
        st.set_kv("delta_exec_enabled", True)
        live_calls: list[Any] = []
        monkeypatch.setattr(eng, "_market_liq_regime", lambda **kw: {"imb_24h": 0.45})
        monkeypatch.setattr(eng, "_dispatch_delta", lambda *a, **kw: live_calls.append(a))
        ev = {
            "sym": "ADA", "qvol24_usd": 50_000_000.0,
            "sp_confirmed": {
                "side": "short", "confirm_bar_ts": t_bar, "spike_bar_ts": t_bar - 1800,
                "entry_px": 0.12, "sl_px": 0.125, "tp_px": 0.08, "tp_r": 8.0, "atr": 0.002,
                "short_z": 3.0, "short_liq_usd": 10000.0, "bars_ago_from_now": 0,
            },
        }
        eng._maybe_dispatch_sp_ema1597(ev, {"sym": "ADA", "delta_sym": "ADAUSD"})
        assert len(live_calls) == 0

        # 2. evaluate_sp_ema1597_30m tags Long sp_watch in Bear regime as macro_aligned=False
        t0 = 1798000000
        candles = []
        ctx = {}
        ema_m = {}
        btc_d = {}
        for k in range(36):
            tk = t0 + k * 1800
            cl = 48000.0 - k * 10.0
            candles.append({
                "time": tk, "open": cl + 20.0, "high": cl + 50.0, "low": cl - 50.0, "close": cl,
                "short_liq": 0.0, "long_liq": 500000.0 if k == 34 else (1000.0 + k * 10.0),
            })
            ctx[tk] = {"oi_chg4": 1.2}
            ema_m[tk] = 52000.0
            btc_d[tk] = -8.5
        sp_out = evaluate_sp_ema1597_30m("BTC", candles, ctx, ema_m, btc_d, now_ts=t0 + 36 * 1800 + 60)
        assert sp_out["sp_watch"] is not None
        assert sp_out["sp_watch"]["side"] == "long"
        assert sp_out["sp_watch"]["macro_aligned"] is False

        # 3. store.update_open_trades_step3 updates max_r BEFORE closing on TP_HIT (#200 PUMP parity)
        st.open_trade(
            signal_key="SIG_TP_MAXR", sym="PUMP", side="long", venue="ORB1230_DRY", mode="DRY",
            entry_px=100.0, sl_px=98.0, tp_px=104.0, risk_usd=15.0, opened_ts=now_i - 600,
        )
        st.update_open_trades_step3({"PUMP": {"close": 104.5, "high": 105.0, "low": 99.5, "atr": 0.5}}, now_ts=now_i)
        closed_pump = [r for r in st.snapshot_signals_trades(limit=10)["trades"] if r["signal_key"] == "SIG_TP_MAXR"]
        assert len(closed_pump) == 1 and closed_pump[0]["status"] == "CLOSED"
        assert float(closed_pump[0]["max_r"]) >= 2.0

        # 4. snapshot_strategy_perf reports live_open_cnt on DRY_SP for DELTA:SP_EMA1597 trades
        st.open_trade(
            signal_key="DELTA:SP_EMA1597:ADA:short:1798529400", sym="ADA", side="short", venue="DELTA", mode="LIVE",
            entry_px=0.1231, sl_px=0.1260, tp_px=0.0999, risk_usd=0.80, server_sl=0.1260, opened_ts=now_i - 60,
        )
        perf = st.snapshot_strategy_perf()
        assert perf["lanes"]["DRY_SP"]["live_open_cnt"] == 1
        assert perf["lanes"]["DRY_SP"]["open_cnt"] == 0
    finally:
        st.close()


def test_delta_be_slot_recycling_and_hard_cap_12(tmp_path: Path) -> None:
    """BE/profit-locked DELTA trades release at-risk slots (8 at-risk), bounded cleanly by 12 hard slots."""
    from coinglass_live_3058.engine import CG3058Engine, DELTA_GLOBAL_MAX_CONC, DELTA_MAX_HARD_SLOTS
    from coinglass_live_3058.store import CG3058Store

    assert DELTA_GLOBAL_MAX_CONC == 8 and DELTA_MAX_HARD_SLOTS == 12
    st = CG3058Store(db_path=tmp_path / "be_slots.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        assert eng._is_delta_trade_at_risk({"side": "short", "entry_px": 100.0, "sl_cur": 102.0, "trail_phase": "INITIAL"}) is True
        assert eng._is_delta_trade_at_risk({"side": "short", "entry_px": 100.0, "sl_cur": 99.5, "trail_phase": "LOCK_0.50R"}) is False
        assert eng._is_delta_trade_at_risk({"side": "short", "entry_px": 100.0, "sl_cur": 99.5, "trail_phase": "LIMIT_OPEN"}) is True
        assert eng._is_delta_trade_at_risk({"side": "long", "entry_px": 100.0, "sl_cur": 100.5, "trail_phase": "LOCK_0.50R"}) is False

        # Open 12 trades all BE-locked -> hits DELTA_HARD_CAP cleanly on 13th
        for i in range(DELTA_MAX_HARD_SLOTS):
            st.open_trade(
                signal_key=f"DELTA:RAY1D:SYM{i}:short:{1000+i}",
                sym=f"SYM{i}", side="short", venue="DELTA", mode="LIVE",
                entry_px=100.0, sl_px=102.0, tp_px=90.0, risk_usd=0.60, trail_phase="LOCK_0.35R",
            )
            with st._lock:
                st._conn.execute("UPDATE trades SET sl_cur=99.3 WHERE signal_key=?", (f"DELTA:RAY1D:SYM{i}:short:{1000+i}",))
                st._conn.commit()
        assert sum(1 for r in st.get_open_live_trades(venue="DELTA") if eng._is_delta_trade_at_risk(r)) == 0
        st.set_kv("delta_exec_enabled", True)
        st.set_kv("ray_day_exec_enabled", True)
        eng._dispatch_delta("RAY1D:ADA:short:9999", "ADA", "ADAUSD", {"side": "short", "entry_px": 1.0, "sl_px": 1.02, "tp_px": 0.90, "atr": 0.01})
        assert any(l["event_type"] == "DELTA_HARD_CAP" for l in st.recent_logs(10))
    finally:
        st.close()


def test_sol_audit_all_nine_regression_guards(tmp_path: Path) -> None:
    """Comprehensive deterministic regression suite covering all 9 SOL adversarial audit findings."""
    from unittest.mock import Mock, patch
    from coinglass_live_3058.engine import (
        CG3058Engine, DELTA_GLOBAL_MAX_CONC, RAY1D_LIVE_MIN_LOT_MAX_EQ_PCT, RAY1D_RESERVED_SLOTS,
    )
    from coinglass_live_3058.ray_tracker import RayTracker
    from coinglass_live_3058.store import CG3058Store, _qrisk
    from liquidation_terminal.engine import delta_z2_executor as dz2
    import importlib.util, sys, types
    _repo_root = Path(__file__).resolve().parents[2]
    _old_res_mods = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "research" or k.startswith("research.")}
    _res_pkg = types.ModuleType("research")
    _res_pkg.__path__ = [str(_repo_root / "research")]
    sys.modules["research"] = _res_pkg
    try:
        _cms_spec = importlib.util.spec_from_file_location("research.canonical_mtm_simulator", _repo_root / "research" / "canonical_mtm_simulator.py")
        assert _cms_spec is not None and _cms_spec.loader is not None
        cms = importlib.util.module_from_spec(_cms_spec)
        sys.modules["research.canonical_mtm_simulator"] = cms
        _cms_spec.loader.exec_module(cms)
    finally:
        for k in list(sys.modules):
            if k == "research" or k.startswith("research."):
                sys.modules.pop(k, None)
        sys.modules.update(_old_res_mods)
    import numpy as np
    import pickle

    assert RAY1D_LIVE_MIN_LOT_MAX_EQ_PCT == 0.05
    assert RAY1D_RESERVED_SLOTS >= 1

    # 1. Retry queue honors ALL sleeve switches (never dispatches when sleeve toggle is off)
    st = CG3058Store(db_path=tmp_path / "audit9.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
        st.set_kv("delta_exec_enabled", True)
        now_i = int(time.time())
        called: list[str] = []
        eng._dispatch_delta = lambda sk, *a, **k: called.append(sk)  # type: ignore[method-assign]
        for pref in ("RAY1D", "BOS5M", "SP_EMA1597", "VWAP6H", "TL4H", "NEST4H1H", "PB_SHORT"):
            sk = f"{pref}:SOL:short:{now_i - 300}"
            eng._pending_retries[f"DELTA:{sk}"] = {
                "venue": "DELTA", "next_ts": now_i - 1, "sig_key": sk, "sym": "SOL", "venue_sym": "SOLUSD",
                "cfm": {"confirm_bar_ts": now_i - 300, "bos_tf": "5m", "side": "short", "entry_px": 100.0, "sl_px": 102.0, "atr": 1.0},
            }
        assert eng._flush_pending_retries(now_ts=now_i) == 0
        assert called == []
        del eng._dispatch_delta

        # 2. Pending non-reduce-only orders count toward global slots & RAY1D reserves >=1 slot of 8
        real_d_mod = dz2.load_delta_pa_helpers()

        class _FakeAuditClient:
            def __init__(self, positions: list[dict], orders: list[dict], wallet: float = 30.0) -> None:
                self.positions = positions
                self.orders = orders
                self.wallet = wallet
                self.posts: list[tuple[str, dict]] = []

            def get_public(self, path: str) -> dict:
                if path == "/v2/products":
                    return {"success": True, "result": [{"id": 27, "symbol": "SOLUSD", "contract_value": "1", "tick_size": "0.01", "trading_status": "operational", "impact_size": 100}]}
                if path == "/v2/tickers/SOLUSD":
                    return {"success": True, "result": {"quotes": {"best_bid": "99.90", "best_ask": "100.00"}}}
                return {"success": False}

            def request(self, method: str, path: str, query=None, body_obj=None) -> dict:
                if method == "POST":
                    self.posts.append((path, dict(body_obj or {})))
                    return {"success": False, "status": 400}
                if path == "/v2/positions/margined":
                    return {"success": True, "result": self.positions}
                if path == "/v2/orders":
                    return {"success": True, "result": self.orders}
                if path == "/v2/wallet/balances":
                    return {"success": True, "result": [{"asset_symbol": "USD", "balance": str(self.wallet), "available_balance": "20.0"}]}
                return {"success": False}

        pos_5 = [{"product_symbol": f"{s}USD", "size": -1} for s in ("BTC", "ETH", "AVAX", "DOGE", "LINK")]
        ord_3_pend = [{"product_symbol": f"{s}USD", "state": "pending", "reduce_only": False} for s in ("XRP", "BNB", "ADA")]
        fc_slots = _FakeAuditClient(pos_5, ord_3_pend, wallet=100.0)
        st.set_kv("ray_day_exec_enabled", True)
        st.set_kv("vwap6h_exec_enabled", True)
        with patch.object(real_d_mod, "load_env_config", lambda: {"DELTA_API_KEY": "k", "DELTA_API_SECRET": "s"}), \
             patch.object(real_d_mod, "DeltaClient", lambda k, s: fc_slots), \
             patch("coinglass_live_3058.engine._fetch_delta_l1_depth", return_value={"best_bid": 99.9, "best_ask": 100.0}):
            eng._dispatch_delta("RAY1D:SOL:short:1000", "SOL", "SOLUSD", {"side": "short", "entry_px": 100.0, "sl_px": 101.0, "atr": 1.0, "confirm_bar_ts": now_i})
        assert fc_slots.posts == []
        assert any(l["event_type"] == "DELTA_GLOBAL_CAP" for l in st.recent_logs(5))

        # 7 non-RAY1D positions (0 RAY1D) -> non-RAY1D blocked cleanly at eff_cap = 7 (1 reserved for RAY1D)
        pos_7 = [{"product_symbol": f"SYM{i}USD", "size": 1} for i in range(DELTA_GLOBAL_MAX_CONC - RAY1D_RESERVED_SLOTS)]
        fc_resv = _FakeAuditClient(pos_7, [], wallet=100.0)
        with patch.object(real_d_mod, "load_env_config", lambda: {"DELTA_API_KEY": "k", "DELTA_API_SECRET": "s"}), \
             patch.object(real_d_mod, "DeltaClient", lambda k, s: fc_resv):
            eng._dispatch_delta("VWAP6H:SOL:short:1001", "SOL", "SOLUSD", {"side": "short", "entry_px": 100.0, "sl_px": 101.0, "atr": 1.0, "confirm_bar_ts": now_i})
        assert fc_resv.posts == []

        # 3. 5% stressed single-lot catastrophe guard blocks $1.48 nominal / $1.62 stressed on $30 wallet & $0.68 on $12
        h = dz2.load_delta_pa_helpers()
        p_plan, _ = dz2.compute_order_plan(
            base_sym="SOL", delta_sym="SOLUSD",
            signal={"side": "short", "confirmClose": 60.0, "sl": 61.4, "atr": 0.5, "confirmedAt": 1},
            prod={"id": 1, "contract_value": 1.0, "tick_size": 0.0001, "initial_margin": 1.0},
            equity_usd=30.0, free_margin_usd=20.0, best_bid=59.99, best_ask=60.0,
            target_risk_usd=0.8, max_risk_usd=0.9, max_equity_pct=0.03,
            anchor_to_venue=True, max_basis_pct=0.02, allow_min_over_risk=True,
        )
        assert p_plan is not None and p_plan["stressed_risk_usd"] > p_plan["risk_usd"]
        for eq_w, nom_w, str_w in ((30.0, 1.48, 1.62), (12.0, 0.65, 0.68)):
            fc_cap = _FakeAuditClient([], [], wallet=eq_w)
            plan_w = {"leverage": 10, "risk_usd": nom_w, "stressed_risk_usd": str_w, "entry_px": 100.0, "sl_px": 101.0, "tp_px": 95.0, "payload": {}}
            with patch.object(real_d_mod, "load_env_config", lambda: {"DELTA_API_KEY": "k", "DELTA_API_SECRET": "s"}), \
                 patch.object(real_d_mod, "DeltaClient", lambda k, s: fc_cap), \
                 patch.object(dz2, "compute_order_plan", return_value=(plan_w, "OK")), \
                 patch("coinglass_live_3058.engine._fetch_delta_l1_depth", return_value={"best_bid": 99.0, "best_ask": 100.0}):
                eng._dispatch_delta("RAY1D:SOL:short:1002", "SOL", "SOLUSD", {"side": "short", "entry_px": 100.0, "sl_px": 101.0, "atr": 1.0, "confirm_bar_ts": now_i})
            assert fc_cap.posts == []

        # 4. Re-peg 0.35R bound measured from immutable arrival_px & enforced on post_only retry fallback
        class _FakeDriftRepeg:
            def __init__(self) -> None:
                self.quotes = iter([(99.78, 99.80), (96.98, 97.00)])
                self.posts: list[float] = []
                self.deleted: list[dict] = []

            def get_public(self, path: str) -> dict:
                bb, ba = next(self.quotes)
                return {"success": True, "result": {"quotes": {"best_bid": str(bb), "best_ask": str(ba)}}}

            def request(self, method: str, path: str, query=None, body_obj=None) -> dict:
                if method == "GET" and path == "/v2/positions/margined":
                    return {"success": True, "result": []}
                if method == "GET" and path == "/v2/orders":
                    return {"success": True, "result": [{
                        "id": 3, "product_id": 4, "product_symbol": "SOLUSD",
                        "size": 1, "unfilled_size": 1, "state": "open", "reduce_only": False, "limit_price": "100.00", "side": "sell",
                    }], "meta": {"after": None}}
                if method == "DELETE":
                    self.deleted.append(dict(body_obj or {}))
                    return {"success": True, "result": {"unfilled_size": 1}}
                if method == "POST":
                    self.posts.append(float((body_obj or {})["limit_price"]))
                    return {"success": False, "error": "immediate_execution_post_only"}
                return {"success": False}

        st.set_kv("delta_exec_enabled", True)
        st.set_kv("ray_day_exec_enabled", True)
        st.open_trade(
            signal_key="DELTA:RAY1D:SOL:short:REPEG_BOUND", sym="SOL", side="short", venue="DELTA", mode="LIVE",
            entry_px=100.0, sl_px=101.0, tp_px=95.0, risk_usd=1.0, opened_ts=now_i - 20,
            venue_pos_id="4:SOLUSD", sl_order_id="3", trail_phase="LIMIT_OPEN",
        )
        fdr = _FakeDriftRepeg()
        eng.sync_live_delta_trails(client_override=fdr, prod_map_override={"SOLUSD": {"tick_size": 0.01}}, now_ts=now_i)
        assert fdr.posts == [99.8]  # Second chasing POST at 97.01 (2.99R drift) MUST NOT fire!
        row_rp = [r for r in st.snapshot_tables()["trades"] if r["signal_key"] == "DELTA:RAY1D:SOL:short:REPEG_BOUND"][0]
        assert row_rp["status"] == "CLOSED" and row_rp["exit_reason"] == "REPEG_ABORTED"
        assert float(row_rp["arrival_px"]) == 100.0 and float(row_rp["initial_sl"]) == 101.0

        # 5. DRY interval identity & pre-entry bar isolation
        st.open_trade(signal_key="DRY:ORB:DUP", sym="X", side="short", venue="ORB1230_DRY", mode="DRY",
                      entry_px=100.0, sl_px=110.0, tp_px=20.0, risk_usd=1.0, opened_ts=1700000000)
        st.update_open_trades_step3({"X": {"high": 105.0, "low": 78.0, "close": 90.0, "atr": 6.0}}, now_ts=1700000002)
        st.update_open_trades_step3({"X": {"high": 105.0, "low": 78.0, "close": 90.0, "atr": 6.0}}, now_ts=1700000004)
        row_dup = [r for r in st.snapshot_tables()["trades"] if r["signal_key"] == "DRY:ORB:DUP"][0]
        assert row_dup["status"] == "OPEN" and float(row_dup["sl_cur"]) == 93.0

        st.open_trade(signal_key="DRY:ORB:PRE", sym="Y", side="short", venue="ORB1230_DRY", mode="DRY",
                      entry_px=100.0, sl_px=110.0, tp_px=80.0, risk_usd=1.0, opened_ts=1700001800, opened_bar_ts=1700000000)
        st.update_open_trades_step3({"Y": {"high": 112.0, "low": 98.0, "close": 100.0, "atr": 2.0, "bar_ts": 1700000000}}, now_ts=1700001802)
        row_pre = [r for r in st.snapshot_tables()["trades"] if r["signal_key"] == "DRY:ORB:PRE"][0]
        assert row_pre["status"] == "OPEN"  # Pre-entry/entry-bar high=112 MUST NOT stop out newly opened trade!
        st.update_open_trades_step3({"Y": {"high": 112.0, "low": 98.0, "close": 100.0, "atr": 2.0, "bar_ts": 1700001800}}, now_ts=1700001805)
        row_post = [r for r in st.snapshot_tables()["trades"] if r["signal_key"] == "DRY:ORB:PRE"][0]
        assert row_post["status"] == "CLOSED" and float(row_post["realized_r"]) == -1.0

        # 6. SP_EMA1597 Long quarantined DRY-only & CVaR95 uses lower-tail 0.05 (+18.0 expected loss)
        st.set_kv("sp_ema1597_exec_enabled", True)
        sp_calls: list[str] = []
        eng._dispatch_delta = lambda sk, *a, **k: sp_calls.append(sk)  # type: ignore[method-assign]
        eng._maybe_dispatch_sp_ema1597(
            {"last_bar_ts": now_i - 1800, "qvol24_usd": 50_000_000.0, "sp_confirmed": {
                "sym": "BTC", "side": "long", "confirm_bar_ts": now_i - 1800, "spike_bar_ts": now_i - 3600,
                "bars_ago_from_now": 0, "entry_px": 50000.0, "sl_px": 49000.0, "tp_px": 58000.0, "atr": 300.0,
            }},
            {"sym": "BTC", "delta_sym": "BTCUSD", "mt5_sym": "BTCUSD"},
        )
        assert sp_calls == []
        assert any(l["event_type"] == "SP_EMA1597_LONG_DRY_ONLY" for l in st.recent_logs(10))
        assert float(_qrisk.cvar(list(range(-20, 0)) + list(range(1, 81)), 0.05)) == 18.0
    finally:
        st.close()

    # 7. Canonical MTM simulator captures pre-exit low-first intrabar breach
    cfg_m = cms.c9r.RulesConfig(start_usd=5000.0, static_dd_pct=0.10, daily_lim_pct=0.05)
    grid_m = np.array([1700002800, 1700006400], dtype=np.int64)
    cand_m = cms.Candidate("PB_SHORT_DRY", "X", "long", True, int(grid_m[0]), 0, 80.0, 1.0, 0.0, 99.0, 0.0, 2.0, 0, 0.0, 48, 2e7, 0.0, 0.0, 0.0, 1, 100.0)
    hist_m = {"op": np.array([100.0, 120.0]), "hi": np.array([120.0, 121.0]), "lo": np.array([81.0, 119.0]), "cl": np.array([120.0, 120.0]), "fb": np.array([0.0, 0.0])}
    with patch.object(cms.c9r, "admit", return_value=(600.0, 600.0, None)):
        rm = cms.simulate(grid_m, {"X": hist_m}, [cand_m], cfg_m, reset_on_breach=True)
    assert float(rm["eq_worst"][0]) == 4430.0
    assert rm["br_day_ib_cnt"] >= 1 and rm["static_breached_ib"] is True

    # 8. RayTracker waits for engine cycle 1 startup refresh & rejects incomplete <48-bar live 30m days
    from types import SimpleNamespace
    import threading
    t_seq = [1800000100, 1800000116, 1800000122, 1800000140]
    idx_s = [0]
    rebuild_ts: list[int] = []

    class _LoopH:
        engine = SimpleNamespace(cycle_count=0)
        _stop = SimpleNamespace(
            is_set=lambda: idx_s[0] >= len(t_seq),
            wait=lambda timeout: (idx_s.__setitem__(0, idx_s[0] + 1), setattr(_LoopH.engine, "cycle_count", 1) if idx_s[0] >= 2 else None),
        )
        _refresh_evt = threading.Event()
        refresh_sec = 900
        def _rebuild_rays(self): rebuild_ts.append(t_seq[idx_s[0]])
        evaluate_live_prices = Mock()
        evaluate_bos5m = Mock()
        evaluate_ray1d_basket = Mock()
        evaluate_orb1230 = Mock()

    with patch("coinglass_live_3058.ray_tracker.time.time", side_effect=lambda: t_seq[min(idx_s[0], len(t_seq) - 1)]):
        RayTracker._loop(_LoopH())  # type: ignore[arg-type]
    assert rebuild_ts == [t_seq[0], t_seq[2]]

    now_dk = (int(time.time()) // 86400) * 86400
    d_inc = now_dk - 86400
    cs_40 = [{"time": d_inc + b * 1800, "open": 100.0, "high": 101.0, "low": 95.0, "close": 100.0, "long_liq": 10.0, "short_liq": 5e6} for b in range(40)]
    class _IncEng:
        _lock = threading.Lock()
        _caches = {"BTC": {"candles": cs_40}}
        def status_payload(self): return {"assets": [{"sym": "BTC", "price": 100.0, "delta_sym": "BTCUSD"}]}
    pkl_inc = tmp_path / "inc.pkl"
    c4_ts, c4_hi, c4_lo, c4_cl, c4_llq, c4_slq = [], [], [], [], [], []
    for d_off in range(15):
        dk = now_dk - (16 - d_off) * 86400
        for b in range(6):
            c4_ts.append(dk + b * 14400); c4_hi.append(101.0); c4_lo.append(99.0); c4_cl.append(100.0); c4_llq.append(10.0); c4_slq.append(10.0)
    with open(pkl_inc, "wb") as f_p:
        pickle.dump({"c4": {"BTC": {"ts": np.array(c4_ts), "hi": np.array(c4_hi), "lo": np.array(c4_lo), "cl": np.array(c4_cl), "llq": np.array(c4_llq), "slq": np.array(c4_slq)}}}, f_p)
    rt_inc = RayTracker(_IncEng(), cache_path=pkl_inc, alerts_path=tmp_path / "a.json", bos5m_path=tmp_path / "b.json")
    with patch.object(rt_inc, "_fetch_binance_closed_1d", return_value=[]):
        rt_inc._rebuild_rays()
    assert int(rt_inc._rays["BTC"]["last_dk"]) < d_inc  # 40/48 incomplete 30m day MUST NOT be admitted!


def test_sonnet_deepseek_regression_guards(tmp_path: Path) -> None:
    """Verify F1 fixed-TP exemption (live+DRY), F2 5m STEP4R fall-through, F3 net-of-heat prop guard, F4 min-lot guard, F6 EMA200 1000-bar load."""
    from types import SimpleNamespace
    import numpy as np
    import pandas as pd
    from coinglass_live_3058 import core9_rules as c9r
    from coinglass_live_3058.engine import CG3058Engine, min_lot_risk_exceeds_guard
    from coinglass_live_3058.ray_tracker import RayTracker
    from coinglass_live_3058.store import CG3058Store, FIXED_EXIT_LANE_PREFIXES, is_fixed_exit_signal_key

    # F1a: Pure fixed-TP prefixes must NEVER trigger Delta trailing PUTs (including D5_IV_WIRED_6 TL4H/NEST4H1H/PB_SHORT)
    st = CG3058Store(tmp_path / "f1.db")
    eng = CG3058Engine(store=st)
    for idx_f, pref in enumerate(FIXED_EXIT_LANE_PREFIXES):
        assert is_fixed_exit_signal_key(f"DELTA:{pref}ETH:short:1") is True
        st.open_trade(
            signal_key=f"DELTA:{pref}ETH:short:{idx_f}", sym="ETH", side="short", venue="DELTA", mode="LIVE",
            entry_px=100.0, sl_px=110.0, tp_px=75.0, risk_usd=1.0,
            venue_pos_id="99:ETHUSD", sl_order_id=f"e{idx_f}", trail_phase="OPEN", server_sl=110.0, opened_ts=1000,
        )
    # Trailing SP control at +2.5R MUST emit trailing bracket PUT
    st.open_trade(
        signal_key="DELTA:SP_EMA1597:BTC:short:2", sym="BTC", side="short", venue="DELTA", mode="LIVE",
        entry_px=100.0, sl_px=110.0, tp_px=40.0, risk_usd=1.0,
        venue_pos_id="100:BTCUSD", sl_order_id="e_sp", trail_phase="OPEN", server_sl=110.0, opened_ts=1000,
    )
    with eng._lock:
        eng.asset_rows["ETH"] = {"price": 75.0, "atr": 1.0}
        eng.asset_rows["BTC"] = {"price": 75.0, "atr": 1.0}
    puts: list[str] = []

    class _FakeDeltaClient:
        def request(self, method: str, path: str, query: str = "", body_obj=None):
            if path == "/v2/wallet/balances":
                return {"success": True, "result": []}
            if path == "/v2/positions/margined":
                return {
                    "success": True,
                    "result": [
                        {"product_id": 99, "product_symbol": "ETHUSD", "size": -1, "entry_price": "100.0", "mark_price": "75.0"},
                        {"product_id": 100, "product_symbol": "BTCUSD", "size": -1, "entry_price": "100.0", "mark_price": "75.0"},
                    ],
                }
            if path == "/v2/orders" and method == "GET":
                return {
                    "success": True,
                    "result": [
                        {"id": 101, "product_id": 99, "product_symbol": "ETHUSD", "side": "buy", "state": "open", "reduce_only": True, "stop_order_type": "stop_loss_order", "stop_price": "110.0"},
                        {"id": 102, "product_id": 100, "product_symbol": "BTCUSD", "side": "buy", "state": "open", "reduce_only": True, "stop_order_type": "stop_loss_order", "stop_price": "110.0"},
                    ],
                    "meta": {},
                }
            if method == "PUT" and path == "/v2/orders":
                puts.append(str((body_obj or {}).get("product_id") or ""))
                return {"success": True}
            return {"success": True}

    prods = {
        "ETHUSD": {"id": 99, "symbol": "ETHUSD", "tick_size": "0.01"},
        "BTCUSD": {"id": 100, "symbol": "BTCUSD", "tick_size": "0.01"},
    }
    eng.sync_live_delta_trails(client_override=_FakeDeltaClient(), prod_map_override=prods, now_ts=5000)
    assert puts == ["100"]  # Only SP_EMA1597 trailing control (100=BTCUSD) trails; ZERO PUTs on all 9 fixed-exit lanes (99=ETHUSD)

    # F1b: DRY fixed-TP lanes (PB_SHORT_DRY, BTC_LAG_DRY, VOLEXP_DRY) keep INITIAL phase without Chandelier sl tightening
    st.open_trade(signal_key="PB_SHORT_DRY:SOL:1", sym="SOL", side="short", venue="PB_SHORT_DRY", mode="DRY", entry_px=100.0, sl_px=110.0, tp_px=75.0, risk_usd=1.0, opened_ts=1000)
    st.open_trade(signal_key="BTC_LAG_DRY:AVAX:1", sym="AVAX", side="long", venue="BTC_LAG_DRY", mode="DRY", entry_px=100.0, sl_px=90.0, tp_px=130.0, risk_usd=1.0, opened_ts=1000)
    st.open_trade(signal_key="VOLEXP_DRY:LINK:1", sym="LINK", side="short", venue="VOLEXP_DRY", mode="DRY", entry_px=100.0, sl_px=110.0, tp_px=70.0, risk_usd=1.0, opened_ts=1000)
    st.update_open_trades_step3(
        {
            "SOL": {"high": 80.0, "low": 78.0, "close": 79.0, "atr": 1.0, "bar_ts": 3600},
            "AVAX": {"high": 124.0, "low": 120.0, "close": 123.0, "atr": 1.0, "bar_ts": 3600},
            "LINK": {"high": 78.0, "low": 74.0, "close": 76.0, "atr": 1.0, "bar_ts": 3600},
        },
        now_ts=3650,
    )
    for sk, sl0 in (("PB_SHORT_DRY:SOL:1", 110.0), ("BTC_LAG_DRY:AVAX:1", 90.0), ("VOLEXP_DRY:LINK:1", 110.0)):
        row = st._conn.execute("SELECT sl_cur, trail_phase FROM trades WHERE signal_key=?", (sk,)).fetchone()
        assert abs(float(row["sl_cur"]) - sl0) < 1e-9 and str(row["trail_phase"]).startswith("FIXED_")

    # F2: Shadow 5m STEP4R falls through +2.50R to +1.50R when close retraced past +2.50R
    from coinglass_live_3058.ray_tracker import update_shadow_position_5m
    pos5 = {"sym": "BTC", "side": "LONG", "entry_ts": 1000, "entry_px": 100.0, "sl_px": 90.0, "risk_px": 10.0, "tp_px": 180.0, "mfe_r": 0.0, "last_5m_ts": 900}
    c5 = [(1300, 102.0, 136.0, 101.0, 120.0, True)]
    res5 = update_shadow_position_5m(pos5, c5)
    assert res5 is None and pos5["trail_phase"] == "LOCK_1.50R" and abs(float(pos5["sl_px"]) - 115.0) < 1e-9

    # F3: core9_rules.admit enforces daily & static headroom NET of open active_heat_usd
    cfg = c9r.RulesConfig(max_heat_pct=0.06)  # Raise heat cap so net daily headroom (5%) isolates active_heat_usd deduction
    ps_full = c9r.PaperState(
        balance_usd=5000.0, equity_usd=5000.0, peak_equity_usd=5000.0,
        day_key="2026-12-29", day_open_ref_usd=5000.0, daily_breached=False, static_breached=False, breach_reason="",
        open_cnt=0, active_risk_cnt=4, active_heat_usd=250.0,
        short_risk_cnt=0, long_risk_cnt=0, crypto_short_cnt=0, crypto_long_cnt=0, bar_entries_4h=0, open_syms={},
    )
    a_full, _, v_full = c9r.admit(ps_full, c9r.AdmitIntent(venue="TL4H_DRY", sym="ETH", side="short", is_crypto=True), cfg)
    assert a_full == 0.0 and ("headroom" in str(v_full).lower() or "heat cap" in str(v_full).lower())
    cfg_d = c9r.RulesConfig()
    ps_cap = c9r.PaperState(
        balance_usd=4800.0, equity_usd=4800.0, peak_equity_usd=5000.0,
        day_key="2026-12-29", day_open_ref_usd=5000.0, daily_breached=False, static_breached=False, breach_reason="",
        open_cnt=0, active_risk_cnt=1, active_heat_usd=30.0,
        short_risk_cnt=0, long_risk_cnt=0, crypto_short_cnt=0, crypto_long_cnt=0, bar_entries_4h=0, open_syms={},
    )
    a_cap, _, v_cap = c9r.admit(ps_cap, c9r.AdmitIntent(venue="COMM7_DRY", sym="XAU", side="short", is_crypto=False), cfg_d)
    assert v_cap is None and a_cap <= 20.0001  # 4800 - 4750 - 30 = $20 net daily headroom clamps below $24.84 target

    # F4: min_lot_risk_exceeds_guard enforces min(5% eq, 1.35 * 60 / inr_rate)
    assert min_lot_risk_exceeds_guard(1.50, 33.30, 85.0) is True
    assert min_lot_risk_exceeds_guard(0.80, 33.30, 85.0) is False
    assert min_lot_risk_exceeds_guard(0.50, 3.00, 85.0) is True
    assert min_lot_risk_exceeds_guard(0.10, 0.00, 85.0) is True

    # F6: _load_tl_htf_bars loads up to 1000 4H bars instead of truncating at 220 (prevents EMA200 warmup drift)
    p4_dir = tmp_path / "hft" / "4H"
    p4_dir.mkdir(parents=True)
    ts_arr = [1_700_000_000 + i * 14400 for i in range(1100)]
    pd.DataFrame({
        "ts": ts_arr, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
        "qvol": 1e6, "short_liq_usd": 10.0, "long_liq_usd": 10.0,
    }).to_parquet(p4_dir / "BTC.parquet", index=False)
    import coinglass_live_3058.engine as eng_mod
    old_chft = eng_mod.CRYPTOHFT_DIR
    try:
        eng_mod.CRYPTOHFT_DIR = tmp_path / "hft"
        h4_loaded, _, _ = eng._load_tl_htf_bars("BTC", [], now_ts=ts_arr[-1] + 20000)
    finally:
        eng_mod.CRYPTOHFT_DIR = old_chft
    assert len(h4_loaded) == 1000

    # F7 (1D Ray close-only breach & 0.10% dedup): wick-tested ray 0.331% above outer ray (XAU 12-02 3576.81 vs 11-27 3565.0)
    # must stay unbreached across wick dips and appear alongside 3565.0 until a completed 1D close breaks below.
    from coinglass_live_3058.ray_tracker import compute_1d_naked_rays, pick_clean_rays
    base_dk = 1794700800
    n_days = 22
    dk_arr = np.array([base_dk + i * 86400 for i in range(n_days)], dtype=np.int64)
    hi_arr = np.full(n_days, 3680.0)
    lo_arr = np.full(n_days, 3600.0)
    cl_arr = np.full(n_days, 3640.0)
    llq_arr = np.full(n_days, 1000.0)
    slq_arr = np.full(n_days, 1000.0)
    # Day 11: 11-27 origin 3565.0; Day 14: 12-02 origin 3576.81; Day 18: wick to 3574.01, close 3612.51 (must NOT breach 3576.81)
    lo_arr[11] = 3565.0; slq_arr[11] = 1e6; llq_arr[11] = 1e5
    lo_arr[14] = 3576.81; slq_arr[14] = 1e6; llq_arr[14] = 1e5
    lo_arr[18] = 3574.01; cl_arr[18] = 3612.51
    _, sup_w = compute_1d_naked_rays(dk_arr, hi_arr, lo_arr, cl_arr, llq_arr, slq_arr, now_dk=int(dk_arr[-1]) + 86400)
    sup_pick = pick_clean_rays(sup_w, 3556.0, False, side_px=float(cl_arr[-1]))
    lvls_pick = [round(float(x["lvl"]), 2) for x in sup_pick]
    assert 3576.81 in lvls_pick and 3565.0 in lvls_pick
    # Only a 1D CLOSE below 3576.81 breaches it while leaving 3565.0 intact
    cl_close_brk = cl_arr.copy()
    cl_close_brk[19] = 3570.0
    _, sup_c = compute_1d_naked_rays(dk_arr, hi_arr, lo_arr, cl_close_brk, llq_arr, slq_arr, now_dk=int(dk_arr[-1]) + 86400)
    sup_pick2 = pick_clean_rays(sup_c, 3556.0, False, side_px=float(cl_close_brk[-1]))
    assert [round(float(x["lvl"]), 2) for x in sup_pick2] == [3565.0]


def test_sol_504815_adversarial_blocks_all_six(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Adversarial regression suite verifying all 6 SOL 504815bda audit findings are closed."""
    from types import SimpleNamespace
    import numpy as np
    from liquidation_terminal.engine import delta_z2_executor as dz2
    from coinglass_live_3058 import core9_rules as c9r
    from coinglass_live_3058.engine import CG3058Engine, evaluate_cg_asset_state
    from coinglass_live_3058.store import CG3058Store
    import importlib.util, sys, types
    _repo_root = Path(__file__).resolve().parents[2]
    _old_res_mods = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "research" or k.startswith("research.")}
    _res_pkg = types.ModuleType("research")
    _res_pkg.__path__ = [str(_repo_root / "research")]
    sys.modules["research"] = _res_pkg
    try:
        _cms_spec = importlib.util.spec_from_file_location("research.canonical_mtm_simulator", _repo_root / "research" / "canonical_mtm_simulator.py")
        assert _cms_spec is not None and _cms_spec.loader is not None
        cms = importlib.util.module_from_spec(_cms_spec)
        sys.modules["research.canonical_mtm_simulator"] = cms
        _cms_spec.loader.exec_module(cms)
    finally:
        for k in list(sys.modules):
            if k == "research" or k.startswith("research."):
                sys.modules.pop(k, None)
        sys.modules.update(_old_res_mods)

    now_i = int(time.time())
    bar_ts = now_i - 1860  # 60s past 30m bar close (inside 10m retry window)

    # 1. Retry & quarantine fail-closed: ORB1230, SP_EMA1597 long, and mid-readback global switch flip MUST block
    st = CG3058Store(tmp_path / "sol_6.db")
    st.set_kv("delta_exec_enabled", True)
    st.set_kv("sp_ema1597_exec_enabled", True)
    st.set_kv("ray_day_exec_enabled", True)
    eng = CG3058Engine(store=st)
    dispatched: list[str] = []
    monkeypatch.setattr(eng, "_dispatch_delta", lambda sk, s, ds, c: dispatched.append(sk))
    cfm_s = {"side": "short", "entry_px": 100.0, "sl_px": 102.0, "atr": 1.0, "confirm_bar_ts": bar_ts, "confirm_tf": "30m"}
    cfm_l = {"side": "long", "entry_px": 100.0, "sl_px": 98.0, "atr": 1.0, "confirm_bar_ts": bar_ts, "confirm_tf": "30m"}
    eng._queue_retry("DELTA", "ORB1230:BTC:short:1", "BTC", "BTCUSD", cfm_s, "q")
    eng._queue_retry("DELTA", "SP_EMA1597:ETH:long:1", "ETH", "ETHUSD", cfm_l, "q")
    eng._queue_retry("DELTA", "SP_EMA1597:ETH:short:2", "ETH", "ETHUSD", cfm_s, "q")
    for v in eng._pending_retries.values():
        v["next_ts"] = now_i - 1
    eng._flush_pending_retries(now_ts=now_i)
    assert dispatched == ["SP_EMA1597:ETH:short:2"]

    # Mid-readback switch flip aborts BEFORE /v2/orders/leverage or /v2/orders
    posted_paths: list[str] = []
    class _FlipClient:
        def request(self, method: str, path: str, query: str = "", body_obj=None):
            if path == "/v2/positions/margined":
                return {"success": True, "result": []}
            if path == "/v2/orders" and method == "GET":
                return {"success": True, "result": [], "meta": {}}
            if path == "/v2/products":
                return {"success": True, "result": [{"id": 1, "symbol": "BTCUSD", "trading_status": "operational", "tick_size": "0.1", "contract_value": "0.001"}]}
            if path == "/v2/wallet/balances":
                st.set_kv("delta_exec_enabled", False)  # Global switch flipped OFF during readback!
                return {"success": True, "result": [{"asset_symbol": "USD", "balance": "100.0", "available_balance": "100.0"}]}
            posted_paths.append(f"{method} {path}")
            return {"success": True, "result": {"id": "o1"}}

    eng2 = CG3058Engine(store=CG3058Store(tmp_path / "sol_6b.db"))
    eng2.store.set_kv("delta_exec_enabled", True)
    eng2.store.set_kv("ray_day_exec_enabled", True)
    # Use _FlipClient directly against st's store on eng:
    monkeypatch.undo()
    d_mod_fake = SimpleNamespace(
        load_env_config=lambda: {"DELTA_API_KEY": "k", "DELTA_API_SECRET": "s"},
        DeltaClient=lambda k, s: _FlipClient(),
        round_to_tick=lambda px, tk: f"{round(px / tk) * tk:.1f}",
    )
    monkeypatch.setattr(dz2, "load_delta_pa_helpers", lambda: d_mod_fake)
    monkeypatch.setattr("coinglass_live_3058.engine._fetch_delta_l1_depth", lambda c, ds: {"best_bid": 99.9, "best_ask": 100.0, "microprice": 99.95, "obi": 0.0})
    monkeypatch.setattr("coinglass_live_3058.engine.delta_basis_cap_pct", lambda *a, **kw: 0.5)
    st.set_kv("delta_exec_enabled", True)
    eng._dispatch_delta_locked("RAY1D:BTC:short:99", "BTC", "BTCUSD", cfm_s)
    assert posted_paths == []  # Aborted mid-flight when delta_exec_enabled turned False!

    # 2. Same-dir pending orders: 5 pending non-reduce-only sells + 0 positions MUST block 6th crypto short
    st2 = CG3058Store(tmp_path / "sol_6c.db")
    st2.set_kv("delta_exec_enabled", True)
    st2.set_kv("ray_day_exec_enabled", True)
    eng_cap = CG3058Engine(store=st2)
    pend5 = [
        {"id": i + 1, "product_symbol": sym_p, "side": "sell", "state": "pending", "reduce_only": False}
        for i, sym_p in enumerate(("ETHUSD", "SOLUSD", "XRPUSD", "ADAUSD", "DOGEUSD"))
    ]
    cap_posts: list[str] = []
    class _Cap5Client:
        def request(self, method: str, path: str, query: str = "", body_obj=None):
            if path == "/v2/positions/margined":
                return {"success": True, "result": []}
            if path == "/v2/orders" and method == "GET":
                return {"success": True, "result": pend5, "meta": {}}
            cap_posts.append(path)
            return {"success": True}
    monkeypatch.setattr(dz2, "load_delta_pa_helpers", lambda: SimpleNamespace(load_env_config=lambda: {"DELTA_API_KEY": "k", "DELTA_API_SECRET": "s"}, DeltaClient=lambda k, s: _Cap5Client()))
    eng_cap._dispatch_delta_locked("RAY1D:BTC:short:100", "BTC", "BTCUSD", cfm_s)
    assert cap_posts == [] and any(r["event_type"] == "DELTA_CRYPTO_DIR_CAP" for r in st2.recent_logs(20))

    # 2b. Planner stressed_risk_usd includes 0.15R adverse slip
    monkeypatch.undo()
    p_plan, p_rsn = dz2.compute_order_plan(
        base_sym="BTC", delta_sym="BTCUSD",
        signal={"side": "short", "confirmClose": 100.0, "sl": 101.0, "atr": 0.5, "confirmedAt": bar_ts},
        prod={"id": 1, "symbol": "BTCUSD", "tick_size": "0.1", "contract_value": "1.0", "trading_status": "operational"},
        equity_usd=100.0, free_margin_usd=100.0, order_mode="maker", best_bid=99.9, best_ask=100.0,
        target_risk_usd=2.0, max_risk_usd=4.0, max_equity_pct=0.05, anchor_to_venue=True,
    )
    assert p_rsn == "OK" and p_plan is not None and p_plan["stressed_risk_usd"] >= p_plan["risk_usd"] * 1.15

    # 3 & 4. Re-peg partial-fill size reconciliation (3 unfilled of 4 -> repost size 3) AND missing SL auto-restore
    st3 = CG3058Store(tmp_path / "sol_6d.db")
    st3.set_kv("delta_exec_enabled", True)
    st3.set_kv("ray_day_exec_enabled", True)
    eng3 = CG3058Engine(store=st3)
    # 3a: Partial cancel->replace posts remaining unfilled_size=3 (not original 4)
    st3.open_trade(
        signal_key="DELTA:RAY1D:ETH:short:50", sym="ETH", side="short", venue="DELTA", mode="LIVE",
        entry_px=100.0, sl_px=102.0, tp_px=88.0, risk_usd=2.0,
        venue_pos_id="2:ETHUSD", sl_order_id="501", trail_phase="LIMIT_OPEN", server_sl=102.0, opened_ts=now_i - 30,
    )
    # 4: Open position missing SL auto-restores stop_loss_order
    st3.open_trade(
        signal_key="DELTA:RAY1D:SOL:short:51", sym="SOL", side="short", venue="DELTA", mode="LIVE",
        entry_px=50.0, sl_px=51.0, tp_px=44.0, risk_usd=1.0,
        venue_pos_id="3:SOLUSD", sl_order_id="502", trail_phase="OPEN", server_sl=51.0, opened_ts=now_i - 300,
    )
    repeg_posts: list[tuple[str, dict]] = []
    class _ReconcileClient:
        get_public = True
        def request(self, method: str, path: str, query: str = "", body_obj=None):
            if path == "/v2/wallet/balances":
                return {"success": True, "result": []}
            if path == "/v2/positions/margined":
                return {"success": True, "result": [{"product_id": 3, "product_symbol": "SOLUSD", "size": -2, "entry_price": "50.0", "mark_price": "49.5"}]}
            if path == "/v2/orders" and method == "GET":
                return {"success": True, "result": [{"id": 501, "product_id": 2, "product_symbol": "ETHUSD", "side": "sell", "state": "open", "reduce_only": False, "size": 4, "unfilled_size": 4, "limit_price": "100.0"}], "meta": {}}
            if path == "/v2/orders" and method == "DELETE":
                return {"success": True, "result": {"id": 501, "size": 4, "unfilled_size": 3, "filled_size": 1}}
            if path == "/v2/orders" and method == "POST":
                repeg_posts.append((path, dict(body_obj or {})))
                return {"success": True, "result": {"id": 601}}
            return {"success": True}
    prods3 = {"ETHUSD": {"id": 2, "symbol": "ETHUSD", "tick_size": "0.01"}, "SOLUSD": {"id": 3, "symbol": "SOLUSD", "tick_size": "0.01"}}
    monkeypatch.setattr("coinglass_live_3058.engine._fetch_delta_l1_quotes", lambda c, ds: (99.80, 99.85))
    out_sync = eng3.sync_live_delta_trails(client_override=_ReconcileClient(), prod_map_override=prods3, now_ts=now_i)
    assert out_sync["sl_missing"] == []  # Missing SOL SL auto-restored cleanly!
    eth_posts = [b for _, b in repeg_posts if b.get("product_symbol") == "ETHUSD"]
    sol_sl_posts = [b for _, b in repeg_posts if b.get("product_symbol") == "SOLUSD"]
    assert len(eth_posts) == 1 and eth_posts[0]["size"] == 3  # Re-pegged ONLY remaining unfilled size=3!
    assert len(sol_sl_posts) == 1 and sol_sl_posts[0]["stop_order_type"] == "stop_loss_order" and sol_sl_posts[0]["reduce_only"] is True

    # 5. Closed-bar vs forming-bar OHLC separation in evaluate_cg_asset_state
    t0 = (now_i // 1800) * 1800 - 305 * 1800
    c_30 = [{"time": t0 + k * 1800, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "short_liq": 100.0, "long_liq": 100.0} for k in range(305)]
    c_30.append({"time": (now_i // 1800) * 1800, "open": 100.0, "high": 115.0, "low": 88.0, "close": 102.0, "short_liq": 0.0, "long_liq": 0.0})
    m30 = evaluate_cg_asset_state("BTC", c_30, [], [], now_ts=now_i)
    assert m30["last_bar_ts"] == c_30[-2]["time"] and abs(m30["closed_high"] - 101.0) < 1e-9 and abs(m30["closed_low"] - 99.0) < 1e-9

    # 6. Canonical simulator halts permanently on first daily OR static breach (both default and reset_on_breach=True)
    from unittest.mock import patch
    g0 = 1_780_000_000
    grid2 = np.array([g0, g0 + 3600, g0 + 86400 + 3600], dtype=np.int64)
    c_a = cms.Candidate("PB_SHORT_DRY", "X", "long", True, int(grid2[0]), 0, 80.0, 1.0, 0.0, 99.0, 0.0, 2.0, 0, 0.0, 48, 2e7, 0.0, 0.0, 0.0, 1, 100.0)
    c_b = cms.Candidate("TL4H_DRY", "Y", "long", True, int(grid2[2]), 2, 100.0, 1.0, 0.0, 99.0, 0.0, 2.0, 0, 0.0, 48, 2e7, 0.0, 0.0, 0.0, 1, 100.0)
    p_x = {"op": np.array([100.0, 120.0, 120.0]), "hi": np.array([120.0, 121.0, 121.0]), "lo": np.array([81.0, 119.0, 119.0]), "cl": np.array([120.0, 120.0, 120.0]), "fb": np.array([0.0, 0.0, 0.0])}
    p_y = {"op": np.array([100.0, 100.0, 100.0]), "hi": np.array([100.0, 100.0, 102.0]), "lo": np.array([100.0, 100.0, 100.0]), "cl": np.array([100.0, 100.0, 102.0]), "fb": np.array([0.0, 0.0, 0.0])}
    cfg2 = c9r.RulesConfig(start_usd=5000.0, base_unit_pct=0.0045, max_heat_pct=0.035, daily_lim_pct=0.04, static_dd_pct=0.08, max_crypto_dir=3)
    with patch.object(cms.c9r, "admit", return_value=(600.0, 600.0, None)):
        r_def = cms.simulate(grid2, {"X": p_x, "Y": p_y}, [c_a, c_b], cfg2)
    assert len(r_def["closed_trades"]) == 1  # Post-breach trade Y on next day MUST NOT be admitted!
    # Also test pure daily breach across midnight with reset_on_breach=True -> still halts permanently!
    c_ad = cms.Candidate("PB_SHORT_DRY", "X", "long", True, int(grid2[0]), 0, 99.0, 1.0, 0.0, 99.0, 0.0, 2.0, 0, 0.0, 48, 2e7, 0.0, 0.0, 0.0, 1, 100.0)
    p_xd = {"op": np.array([100.0, 100.0, 100.0]), "hi": np.array([100.0, 100.0, 100.0]), "lo": np.array([98.5, 99.5, 99.5]), "cl": np.array([100.0, 100.0, 100.0]), "fb": np.array([0.0, 0.0, 0.0])}
    cfg_d = c9r.RulesConfig(start_usd=5000.0, base_unit_pct=0.0045, max_heat_pct=0.035, daily_lim_pct=0.04, static_dd_pct=0.10, max_crypto_dir=3)
    with patch.object(cms.c9r, "admit", return_value=(300.0, 300.0, None)):
        r_daily = cms.simulate(grid2, {"X": p_xd, "Y": p_y}, [c_ad, c_b], cfg_d, reset_on_breach=True)
    assert r_daily["br_day_ib_cnt"] == 1 and r_daily["static_breached_ib"] is False and len(r_daily["closed_trades"]) == 1  # Daily intrabar breach (-$300 -> $4700 < $4800) permanently blocks Y tomorrow!


def test_ewma94_sqzmom_and_inflight_cleanup(tmp_path: Path, monkeypatch) -> None:
    """Verify LazyBear SQZMOM squeeze-on math, causal D-1 BTC EWMA94 gate, VWAP4H/6H routing, and stale inflight cleanup."""
    from coinglass_live_3058.engine import (
        CG3058Engine,
        _compute_bar_offset_vwap_z,
        _compute_btc_ewma94_prev_day_pct,
        _sqzmom_sqz_on_series,
    )
    from coinglass_live_3058.store import CG3058Store

    # 1. SQZMOM squeeze-on: warmup None (<20), tight oscillation -> True, wide spike -> False
    hi_t = [100.5 if i % 2 == 0 else 100.4 for i in range(25)]
    lo_t = [99.5 if i % 2 == 0 else 99.6 for i in range(25)]
    cl_t = [100.0 for _ in range(25)]
    sq_t = _sqzmom_sqz_on_series(hi_t, lo_t, cl_t)
    assert all(v is None for v in sq_t[:19]) and sq_t[19] is True and sq_t[-1] is True
    # Single breakout jump pushes BB(2.0*sd) outside KC(1.5*TR) -> False
    cl_w = [100.0] * 24 + [115.0]
    hi_w = [c + 0.5 for c in cl_w]
    lo_w = [c - 0.5 for c in cl_w]
    assert _sqzmom_sqz_on_series(hi_w, lo_w, cl_w)[-1] is False

    # 2. Strictly causal D-1 BTC EWMA_94 (today/future mutation cannot alter output)
    base_days = {20000 + d: 50000.0 * (1.01 if d % 2 == 0 else 0.99) for d in range(45)}
    v1 = _compute_btc_ewma94_prev_day_pct(base_days, today_day=20045)
    assert v1 is not None and v1 > 0.0
    perturbed = {**base_days, 20045: 10000.0, 20046: 200000.0}
    assert _compute_btc_ewma94_prev_day_pct(perturbed, today_day=20045) == v1
    assert _compute_btc_ewma94_prev_day_pct({k: v for k, v in base_days.items() if k < 20020}, today_day=20045) is None

    # 3. Non-gating 15:00 UTC offset VWAP Z runs cleanly without NaN/crash
    bars_o = [{"time": 1_780_000_000 + i * 14400, "high": 101.0 + i * 0.1, "low": 99.0 + i * 0.1, "close": 100.0 + i * 0.1, "qvol": 1e6} for i in range(12)]
    vz15 = _compute_bar_offset_vwap_z(bars_o, 15 * 3600)
    assert len(vz15) == 12 and all(x is not None for x in vz15)

    # 4. VWAP4H vetoes sp_sqz_on=False and high BTC D-1 EWMA94; VWAP6H vetoes EWMA94 only (NOT sp_sqz_on=False)
    st = CG3058Store(tmp_path / "ewma_sqz.db")
    try:
        eng = CG3058Engine(st, summary_path=tmp_path / "none_es.json")
        now_i = 1_780_000_000
        ev_ok = {"qvol24_usd": 50_000_000.0, "last_bar_ts": now_i, "narrative": "BEAR", "narrative_stale": False, "fund_bp_24h": 0.0, "fund_age_s": 0}
        meta_ada = {"sym": "ADA", "delta_sym": None, "mt5_sym": None}
        base_cfm = {
            "side": "short", "confirm_bar_ts": now_i, "spike_bar_ts": now_i - 14400, "bars_ago_from_now": 0,
            "entry_px": 100.0, "sl_px": 105.0, "tp_px": 85.0, "tp_r": 3.0, "age_bars": 1, "brk_pct": 0.5,
            "sp_vwap_z": -1.5, "btc_fcvd7d_pct": -0.5, "oi_c1d_pct": -1.0, "s275_dist_pct": -2.0, "long_z": 1.8,
            "sp_sqz_on": False,
        }
        # High vol blocks VWAP4H
        monkeypatch.setattr(eng, "_get_btc_ewma94_pct", lambda now_ts=None: 3.10)
        eng._maybe_dispatch_vwap4h({**ev_ok, "vwap4h_confirmed": {**base_cfm, "sp_sqz_on": True, "spike_bar_ts": now_i - 14400}}, meta_ada)
        assert st.count_open_vwap4h() == 0
        # Normal vol + sp_sqz_on=False blocks VWAP4H
        monkeypatch.setattr(eng, "_get_btc_ewma94_pct", lambda now_ts=None: 1.80)
        eng._maybe_dispatch_vwap4h({**ev_ok, "vwap4h_confirmed": {**base_cfm, "sp_sqz_on": False, "confirm_bar_ts": now_i + 1, "spike_bar_ts": now_i - 28800}}, meta_ada)
        assert st.count_open_vwap4h() == 0
        # Normal vol + sp_sqz_on=True opens VWAP4H
        eng._maybe_dispatch_vwap4h({**ev_ok, "vwap4h_confirmed": {**base_cfm, "sp_sqz_on": True, "confirm_bar_ts": now_i + 2, "spike_bar_ts": now_i - 43200}}, meta_ada)
        assert st.count_open_vwap4h() == 1

        # VWAP6H blocks high EWMA94, allows sp_sqz_on=False under normal EWMA94
        monkeypatch.setattr(eng, "_get_btc_ewma94_pct", lambda now_ts=None: 3.10)
        eng._maybe_dispatch_vwap6h({**ev_ok, "vwap6h_confirmed": {**base_cfm, "sp_sqz_on": True, "confirm_bar_ts": now_i + 3, "spike_bar_ts": now_i - 57600}}, meta_ada)
        assert st.count_open_vwap6h() == 0
        monkeypatch.setattr(eng, "_get_btc_ewma94_pct", lambda now_ts=None: 1.80)
        eng._maybe_dispatch_vwap6h({**ev_ok, "vwap6h_confirmed": {**base_cfm, "sp_sqz_on": False, "confirm_bar_ts": now_i + 4, "spike_bar_ts": now_i - 72000}}, meta_ada)
        assert st.count_open_vwap6h() == 1

        # 5. Stale >90s inflight cleanup removes BOTH _inflight_delta_syms and _inflight_delta_sides
        st.set_kv("delta_exec_enabled", True)
        st.set_kv("ray_day_exec_enabled", True)
        eng._inflight_delta_syms["OLDUSD"] = 1
        eng._inflight_delta_sides["OLDUSD"] = "short"
        eng._dispatch_delta_locked("RAY1D:ADA:short:1", "ADA", "OLDUSD", {"side": "short", "entry_px": 1.0, "sl_px": 1.1, "tp_px": 0.8})
        assert "OLDUSD" not in eng._inflight_delta_syms and "OLDUSD" not in eng._inflight_delta_sides
    finally:
        st.close()


def test_kimi_muse_audit_regressions(tmp_path: Path, monkeypatch) -> None:
    """Verify F-01 ambiguous re-peg fail-closed, F-02 DRY gap open fill, F-03 trail slip, F-04 GK fallback, F-05 unrec perf isolation, F-06 partial-fill risk_usd sync, F-10 next_risk_usd headroom."""
    import importlib.util
    import numpy as np
    import sys
    import types
    import coinglass_live_3058.engine as eng_mod
    from coinglass_live_3058 import core9_rules as c9r
    from coinglass_live_3058.engine import CG3058Engine, RAY1D_D60_SYMS, _garman_klass_vol_fallback, _qvol
    from coinglass_live_3058.store import CG3058Store

    now_i = int(time.time())

    # 1. F-01: Ambiguous DELETE /v2/orders without unfilled_size/filled_size MUST NOT repost duplicate order
    st1 = CG3058Store(tmp_path / "f01.db")
    try:
        eng1 = CG3058Engine(st1, summary_path=tmp_path / "none.json")
        st1.open_trade(
            signal_key="DELTA:SP_EMA1597:SOL:short:1", sym="SOL", side="short", venue="DELTA", mode="LIVE",
            entry_px=100.0, sl_px=105.0, tp_px=85.0, risk_usd=1.0,
            venue_pos_id="27:SOLUSD", sl_order_id="1", trail_phase="LIMIT_OPEN", opened_ts=now_i - 30,
        )
        repeg_posts: list[dict] = []

        class _AmbiguousDeleteClient:
            def get_public(self, path: str) -> dict:
                return {"success": True, "result": {"quotes": {"best_bid": "98.90", "best_ask": "99.00"}}}

            def request(self, method: str, path: str, query: str = "", body_obj=None) -> dict:
                if method == "GET" and path == "/v2/positions/margined":
                    return {"success": True, "result": []}
                if method == "GET" and path == "/v2/orders":
                    return {"success": True, "result": [{
                        "id": 1, "product_id": 27, "product_symbol": "SOLUSD", "size": "10",
                        "unfilled_size": "10", "limit_price": "100.0", "side": "sell", "state": "open",
                        "reduce_only": False, "client_order_id": "z2d_SOL_1",
                    }], "meta": {}}
                if method == "DELETE":
                    return {"success": True, "result": {}}
                if method == "POST" and path == "/v2/orders":
                    repeg_posts.append(dict(body_obj or {}))
                    return {"success": True, "result": {"id": 2}}
                return {"success": True, "result": []}

        eng1.sync_live_delta_trails(
            client_override=_AmbiguousDeleteClient(),
            prod_map_override={"SOLUSD": {"id": 27, "tick_size": 0.01}},
            now_ts=now_i,
        )
        assert repeg_posts == []
        assert any(ev["event_type"] == "DELTA_REPEG_CANCEL_UNCONFIRMED" for ev in st1.recent_logs(10))
    finally:
        st1.close()

    # 2. F-02: Fresh closed bar gap-through-stop fills at open; pre-entry bar does NOT leak pre-entry open
    st2 = CG3058Store(tmp_path / "f02.db")
    try:
        st2.open_trade(
            signal_key="SP_EMA1597:BTC:long:1", sym="BTC", side="long", venue="SP_EMA1597_DRY", mode="DRY",
            entry_px=100.0, sl_px=95.0, tp_px=140.0, risk_usd=25.0,
            opened_ts=now_i - 7200, opened_bar_ts=1700000000,
        )
        st2.update_open_trades_step3(
            {"BTC": {"open": 90.0, "high": 91.0, "low": 89.0, "close": 90.0, "bar_ts": 1700003600, "obs_ts": now_i, "atr": 1.0}},
            now_ts=now_i,
        )
        r_gap = [r for r in st2.snapshot_signals_trades(limit=5)["trades"] if r["sym"] == "BTC"][0]
        assert r_gap["exit_px"] == 90.0 and r_gap["realized_r"] == -2.0

        st2.open_trade(
            signal_key="SP_EMA1597:ETH:long:2", sym="ETH", side="long", venue="SP_EMA1597_DRY", mode="DRY",
            entry_px=100.0, sl_px=95.0, tp_px=140.0, risk_usd=25.0,
            opened_ts=1700000900, opened_bar_ts=1700000000,
        )
        st2.update_open_trades_step3(
            {"ETH": {"open": 88.0, "high": 101.0, "low": 88.0, "close": 94.0, "bar_ts": 1700000000, "obs_ts": 1700001000, "atr": 1.0}},
            now_ts=1700001000,
        )
        r_pre = [r for r in st2.snapshot_signals_trades(limit=5)["trades"] if r["sym"] == "ETH"][0]
        assert r_pre["status"] == "CLOSED" and r_pre["exit_px"] == 95.0 and r_pre["realized_r"] == -1.0
    finally:
        st2.close()

    # 3. F-03: Canonical simulator charges configured sl_slip_r even when TRAIL_LOCK SL is profitable
    _repo_root = Path(__file__).resolve().parents[2]
    _old_res_mods = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "research" or k.startswith("research.")}
    _res_pkg = types.ModuleType("research")
    _res_pkg.__path__ = [str(_repo_root / "research")]
    sys.modules["research"] = _res_pkg
    try:
        _cms_spec = importlib.util.spec_from_file_location("research.canonical_mtm_simulator", _repo_root / "research" / "canonical_mtm_simulator.py")
        assert _cms_spec is not None and _cms_spec.loader is not None
        cms = importlib.util.module_from_spec(_cms_spec)
        sys.modules["research.canonical_mtm_simulator"] = cms
        _cms_spec.loader.exec_module(cms)
    finally:
        for k in list(sys.modules):
            if k == "research" or k.startswith("research."):
                sys.modules.pop(k, None)
        sys.modules.update(_old_res_mods)
    grid_f3 = np.array([1700000000, 1700003600, 1700007200], dtype=np.int64)
    cand_f3 = cms.Candidate("SP_EMA1597_DRY", "X", "long", True, int(grid_f3[0]), 0, 99.0, 8.0, 1.0, 2.0, 0.5,
                            1.0, 0, 0.0, 48, 1e8, 0.0, 0.15, 0.0, 1, 100.0)
    panel_f3 = {"X": {"op": np.array([100.0, 100.0, 101.9]), "hi": np.array([100.1, 103.0, 102.0]),
                      "lo": np.array([99.9, 100.0, 101.5]), "cl": np.array([100.0, 103.0, 101.8]), "fb": np.zeros(3)}}
    res_f3 = cms.simulate(grid_f3, panel_f3, [cand_f3], c9r.RulesConfig(start_usd=5000.0))
    assert res_f3["closed_trades"][0]["reason"] == "SL" and res_f3["closed_trades"][0]["r_net"] == 1.75

    # 4. F-04: Vendored GK fallback matches quantdesk exactly when _qvol is unavailable
    if _qvol is not None:
        seq_o = [100.0 + 0.5 * i for i in range(24)]
        seq_h = [o + 2.0 + 0.1 * (i % 3) for i, o in enumerate(seq_o)]
        seq_l = [o - 1.5 - 0.1 * (i % 2) for i, o in enumerate(seq_o)]
        seq_c = [o + 0.3 for o in seq_o]
        assert abs(_garman_klass_vol_fallback(seq_o, seq_h, seq_l, seq_c, periods=2190) - float(_qvol.garman_klass_vol(seq_o, seq_h, seq_l, seq_c, periods=2190))) < 1e-12
    st4 = CG3058Store(tmp_path / "f04.db")
    try:
        eng4 = CG3058Engine(st4, summary_path=tmp_path / "none.json")
        t_gk0 = 1790000000
        for idx_s, s_gk in enumerate(sorted(RAY1D_D60_SYMS)[:14]):
            scale = 0.004 if s_gk == "BTC" else 0.025 + 0.001 * idx_s
            bars = [
                {"time": t_gk0 + k * 14400, "open": 100.0, "high": 100.0 * (1.0 + scale), "low": 100.0 * (1.0 - scale), "close": 100.0}
                for k in range(20)
            ]
            eng4._caches[s_gk] = {"h4_candles": bars}
        m_with, g_with = eng4._quantdesk_gk_invvol_mult("BTC", t_gk0 + 25 * 14400)
        monkeypatch.setattr(eng_mod, "_qvol", None)
        m_no, g_no = eng4._quantdesk_gk_invvol_mult("BTC", t_gk0 + 25 * 14400)
        assert m_with == m_no == 1.35 and g_with == g_no
    finally:
        monkeypatch.undo()
        st4.close()

    # 5 & 6 & 10: F-05 unrec excluded from perf stats (still counted in unrec ledger), F-06 partial-fill risk_usd sync, F-10 next_risk_usd headroom
    st5 = CG3058Store(tmp_path / "f05610.db")
    try:
        eng5 = CG3058Engine(st5, summary_path=tmp_path / "none.json")
        st5.open_trade(
            signal_key="DELTA:RAY1D:BTC:short:1", sym="BTC", side="short", venue="DELTA", mode="LIVE",
            entry_px=100.0, sl_px=102.0, tp_px=90.0, risk_usd=4.0,
            venue_pos_id="1:BTCUSD", sl_order_id="10", trail_phase="LIMIT_OPEN", opened_ts=now_i - 40,
        )
        # F-06: Partial fill of 1 contract (vs planned 4) at exact limit price -> risk_usd drops from $4.00 to $2.00 (1 * 1.0 * |100-102|)
        class _PartialSyncClient:
            def request(self, method: str, path: str, query: str = "", body_obj=None) -> dict:
                if method == "GET" and path == "/v2/positions/margined":
                    return {"success": True, "result": [{"product_id": 1, "product_symbol": "BTCUSD", "size": -1, "entry_price": "100.0", "mark_price": "99.0"}]}
                if method == "GET" and path == "/v2/orders":
                    return {"success": True, "result": [{"id": 91, "product_id": 1, "product_symbol": "BTCUSD", "state": "open", "reduce_only": True, "stop_order_type": "stop_loss_order", "side": "buy", "stop_price": "102.0", "stop_trigger_method": "mark_price"}], "meta": {}}
                return {"success": True, "result": []}

        eng5.sync_live_delta_trails(
            client_override=_PartialSyncClient(),
            prod_map_override={"BTCUSD": {"id": 1, "tick_size": 0.1, "contract_value": "1.0"}},
            now_ts=now_i,
        )
        tr_pf = [r for r in st5.snapshot_tables()["trades"] if r["sym"] == "BTC"][0]
        assert float(tr_pf["risk_usd"]) == 2.0 and float(tr_pf["realized_r"]) == 0.5

        # F-05: Unreconciled close flagged in snapshot_live_ledger().unrec, excluded from perf closed_cnt/wr_pct
        st5.open_trade(
            signal_key="DELTA:SP_EMA1597:SOL:short:2", sym="SOL", side="short", venue="DELTA", mode="LIVE",
            entry_px=50.0, sl_px=52.0, tp_px=40.0, risk_usd=1.0, opened_ts=now_i - 100,
        )
        sol_id = [r["id"] for r in st5.snapshot_tables()["trades"] if r["sym"] == "SOL"][0]
        st5.close_trade(sol_id, exit_px=None, exit_reason="CLOSED_ON_VENUE_UNRECONCILED", realized_r=0.0, realized_usd=0.0, closed_ts=now_i)
        assert st5.snapshot_live_ledger()["unrec"] == 1
        assert st5.snapshot_strategy_perf()["lanes"]["LIVE_DELTA"]["closed_cnt"] == 0

        # F-10: Paper 5K next_risk_usd subtracts active_heat_usd from daily/static headroom cleanly
        st5.open_trade(
            signal_key="SP_EMA1597:ADA:short:5", sym="ADA", side="short", venue="SP_EMA1597_DRY", mode="DRY",
            entry_px=1.0, sl_px=1.1, tp_px=0.5, risk_usd=160.0, opened_ts=now_i - 10,
        )
        p5k = st5.paper_5k_snapshot(persist=False, now_ts=now_i)
        assert p5k["next_risk_usd"] <= max(0.0, round(p5k["daily_headroom_usd"] - p5k["active_heat_usd"], 2) + 0.01)

        # SOL c0b939202 hardening checks: unknown prefix fails closed, EWMA None fails closed on V4/V6, static breach freezes close equity
        st5.set_kv("delta_exec_enabled", True)
        ok_unk, rsn_unk = eng5._is_delta_entry_allowed("MYSTERY:BTC:short:1", "short")
        assert ok_unk is False and "UNKNOWN_DELTA_PREFIX" in rsn_unk
        st5.set_kv("vwap4h_exec_enabled", True)
        st5.set_kv("vwap6h_exec_enabled", True)
        st5.set_kv("ewma94_gate_enabled", True)
        monkeypatch.setattr(eng5, "_get_btc_ewma94_pct", lambda now_ts=None: None)
        live_calls: list[str] = []
        eng5._dispatch_delta = lambda sk, *a, **k: live_calls.append(sk)  # type: ignore[method-assign]
        st5.open_trade(signal_key="VWAP4H:ADA:short:99", sym="ADA", side="short", venue="VWAP4H_DRY", mode="DRY", entry_px=1.0, sl_px=1.05, tp_px=0.9, risk_usd=15.0)
        st5.open_trade(signal_key="VWAP6H:ADA:short:99", sym="ADA", side="short", venue="VWAP6H_DRY", mode="DRY", entry_px=1.0, sl_px=1.05, tp_px=0.9, risk_usd=15.0)
        cfm_vw = {"side": "short", "confirm_bar_ts": now_i, "spike_bar_ts": now_i - 14400, "bars_ago_from_now": 0, "entry_px": 1.0, "sl_px": 1.05, "tp_px": 0.9, "tp_r": 2.0, "sp_sqz_on": True}
        eng5._maybe_dispatch_vwap4h({"qvol24_usd": 50_000_000.0, "last_bar_ts": now_i, "vwap4h_confirmed": cfm_vw}, {"sym": "ADA", "delta_sym": "ADAUSD"})
        eng5._maybe_dispatch_vwap6h({"qvol24_usd": 50_000_000.0, "last_bar_ts": now_i, "vwap6h_confirmed": {**cfm_vw, "confirm_bar_ts": now_i + 1}}, {"sym": "ADA", "delta_sym": "ADAUSD"})
        assert live_calls == []
    finally:
        st5.close()

    # SOL #4: halt_on_breach=True freezes terminal close equity at first breach mark (cannot recover to $5,600)
    from unittest.mock import patch as _patch
    cfg_frz = c9r.RulesConfig(start_usd=5000.0, static_dd_pct=0.10, daily_lim_pct=0.05)
    grid_frz = np.array([1700002800, 1700006400], dtype=np.int64)
    cand_frz = cms.Candidate("PB_SHORT_DRY", "X", "long", True, int(grid_frz[0]), 0, 80.0, 1.0, 0.0, 99.0, 0.0, 2.0, 0, 0.0, 48, 2e7, 0.0, 0.0, 0.0, 1, 100.0)
    hist_frz = {"op": np.array([100.0, 120.0]), "hi": np.array([120.0, 121.0]), "lo": np.array([81.0, 119.0]), "cl": np.array([120.0, 120.0]), "fb": np.array([0.0, 0.0])}
    with _patch.object(cms.c9r, "admit", return_value=(600.0, 600.0, None)):
        rm_frz = cms.simulate(grid_frz, {"X": hist_frz}, [cand_frz], cfg_frz, halt_on_breach=True, reset_on_breach=False)
    assert float(rm_frz["eq_close"][-1]) == 4430.0 and rm_frz["static_breached_ib"] is True


def test_status_ewma_label_and_ou_poc_shadow_lifecycle(tmp_path: Path, monkeypatch) -> None:
    """Verify vwap6h_status mode/EWMA parity and isolated OU_POC_DRY causal evaluation/lifecycle."""
    import coinglass_live_3058.engine as eng_mod
    from coinglass_live_3058.engine import CG3058Engine, evaluate_ou_poc_short
    from coinglass_live_3058.store import CG3058Store, OU_POC_MAX_HOLD_SEC

    st = CG3058Store(tmp_path / "ou_poc.db")
    try:
        eng = CG3058Engine(st)
        st.set_kv("delta_exec_enabled", True)
        st.set_kv("vwap6h_exec_enabled", True)
        monkeypatch.setattr(eng, "_get_btc_ewma94_pct", lambda now_ts=None: 1.92)
        sp = eng.status_payload()
        assert sp["vwap6h_status"]["mode"] == "LIVE_DELTA"
        assert sp["vwap6h_status"]["btc_ewma94_pct"] == 1.92
        assert sp["vwap6h_status"]["btc_ewma94_regime"] == "NORMAL"
        assert sp["ou_poc_status"]["mode"] == "SHADOW_DRY_ONLY"

        # OU_POC must fail closed in live Delta gateway
        ok_ou, rsn_ou = eng._is_delta_entry_allowed("OU_POC:BTC:short:1", "short")
        assert ok_ou is False and "UNKNOWN_DELTA_PREFIX" in rsn_ou

        # Craft deterministic anti-persistent bear trend with 72h VAH overshoot & crowded long funding
        base_ts = 1790006400
        h4_bars = []
        for idx in range(255):
            # 4-bar period mean-reverting cycle (0 < phi < 0.995, H < 0.48) inside falling bear trend
            drift = 100.0 - 0.15 * idx
            op_v = drift + (0.5 if (idx % 4) in (1, 2) else -0.5)
            cl_v = drift + (1.0 if (idx % 4) in (1, 2) else -1.0)
            if idx == 254:
                cl_v = drift + 4.2
                op_v = cl_v + 0.5
            hi_v = max(op_v, cl_v) + 0.4
            lo_v = min(op_v, cl_v) - 0.4
            h4_bars.append({"time": base_ts + idx * 14400, "open": op_v, "high": hi_v, "low": lo_v, "close": cl_v, "qvol": 5_000_000.0 if idx < 254 else 100_000.0})
        now_closed = base_ts + 254 * 14400 + 14400
        # Add an unclosed future bar that must be ignored
        h4_with_fut = h4_bars + [{"time": base_ts + 255 * 14400, "open": 500.0, "high": 510.0, "low": 490.0, "close": 505.0, "qvol": 99_000_000.0}]

        res_ok = evaluate_ou_poc_short("SOL", h4_with_fut, fund_bp=1.2, fund_age_s=60.0, qvol24_usd=30_000_000.0, now_ts=now_closed)
        cfm = res_ok["ou_poc_confirmed"]
        assert cfm is not None and cfm["confirm_bar_ts"] == h4_bars[-1]["time"]
        assert cfm["sl_px"] > cfm["entry_px"] and cfm["tp_px"] < cfm["entry_px"]
        assert round((cfm["entry_px"] - cfm["tp_px"]) / (cfm["sl_px"] - cfm["entry_px"]), 2) == 4.0

        # Gates: low funding (<0.5bp) or low qvol24 or stale funding must reject
        assert evaluate_ou_poc_short("SOL", h4_bars, fund_bp=0.2, qvol24_usd=30_000_000.0, now_ts=now_closed)["ou_poc_confirmed"] is None
        assert evaluate_ou_poc_short("SOL", h4_bars, fund_bp=1.2, qvol24_usd=5_000_000.0, now_ts=now_closed)["ou_poc_confirmed"] is None

        # Dispatch into OU_POC_DRY leaves Core9 / Paper $5K open count untouched
        eng._maybe_dispatch_ou_poc({"ou_poc_confirmed": cfm, "last_bar_ts": h4_bars[-1]["time"] + 12600}, {"sym": "SOL"})
        assert st.count_open_ou_poc() == 1
        assert st.paper_5k_snapshot(persist=False, now_ts=now_closed)["open_cnt"] == 0
        assert "DRY_OU_POC" in st.snapshot_strategy_perf()["lanes"]

        # Step through non-closing update -> FIXED_4R phase, then past 10d time-stop -> OU_POC_TIME_10D
        tr_open = [t for t in st.snapshot_tables()["trades"] if t["venue"] == "OU_POC_DRY"][0]
        t0_open = int(tr_open["opened_ts"])
        st.update_open_trades_step3({"SOL": {"high": cfm["entry_px"] + 0.1, "low": cfm["entry_px"] - 0.1, "close": cfm["entry_px"], "bar_ts": t0_open + 3600}}, now_ts=t0_open + 3600)
        tr_mid = [t for t in st.snapshot_tables()["trades"] if t["venue"] == "OU_POC_DRY"][0]
        assert tr_mid["trail_phase"] == "FIXED_4R" and tr_mid["status"] == "OPEN"
        st.update_open_trades_step3({"SOL": {"high": cfm["entry_px"], "low": cfm["entry_px"], "close": cfm["entry_px"], "bar_ts": t0_open + OU_POC_MAX_HOLD_SEC}}, now_ts=t0_open + OU_POC_MAX_HOLD_SEC)
        tr_end = [t for t in st.snapshot_tables()["trades"] if t["venue"] == "OU_POC_DRY"][0]
        assert tr_end["status"] == "CLOSED" and tr_end["exit_reason"] == "OU_POC_TIME_10D"
    finally:
        st.close()






