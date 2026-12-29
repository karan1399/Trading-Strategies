"""Read-only 4H audit: verify all running & recent closed :3058/Delta/MT5 trades match Champion C setup rules."""
from __future__ import annotations

import json
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DB_PATH = REPO_ROOT / "coinglass_live_3058" / "data" / "cg3058.db"
NARR_PATH = REPO_ROOT / "data" / "macro_narrative.json"
LEGACY_TP3_CUTOFF = 1797675000  # 2026-12-19 10:10 UTC (prior to Champion C 6.0R upgrade)
LEGACY_MODZ_CUTOFF = 1798097607  # 2026-12-24 07:33 UTC (prior to Pure Z>3.0 switchover; ModZ disabled)


def _expected_step4r_lock(max_r: float) -> float | None:
    if max_r >= 3.5:
        return 2.50
    if max_r >= 2.5:
        return 1.50
    if max_r >= 2.0:
        return 0.35
    return None


def _iso(ts: Any) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%m-%d %H:%M") if ts else "-"


def audit_db(violations: list[str], warnings: list[str], *, trail_rule: str = "CHAND_3.25ATR") -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not DB_PATH.exists():
        violations.append(f"DB_MISSING:{DB_PATH}")
        return [], []
    narr_map = {}
    if NARR_PATH.exists():
        try:
            narr_map = (json.loads(NARR_PATH.read_text(encoding="utf-8")).get("assets") or {})
        except Exception:
            warnings.append("NARRATIVE_FILE_UNREADABLE")

    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=3.0)
    con.row_factory = sqlite3.Row
    try:
        sigs = {r["signal_key"]: dict(r) for r in con.execute("SELECT * FROM signals").fetchall()}
        open_trades = [dict(r) for r in con.execute("SELECT * FROM trades WHERE status='OPEN' ORDER BY id").fetchall()]
        recent_closed = [dict(r) for r in con.execute("SELECT * FROM trades WHERE status='CLOSED' ORDER BY COALESCE(closed_ts, opened_ts) DESC LIMIT 20").fetchall()]
        all_live_closed = [dict(r) for r in con.execute("SELECT id, sym, venue, risk_usd, realized_r, realized_usd, exit_px, exit_reason FROM trades WHERE mode='LIVE' AND status='CLOSED'").fetchall()]
    finally:
        con.close()
    funded_live = [
        x for x in all_live_closed
        if not (str(x.get("exit_reason") or "").upper().startswith("CANCELLED") or str(x.get("exit_reason") or "").upper() == "LIMIT_EXPIRED")
    ]
    tot_risk = sum(float(x.get("risk_usd") or 0.0) for x in funded_live)
    tot_usd = sum(float(x.get("realized_usd") or 0.0) for x in funded_live)
    tot_flat_r = sum(float(x.get("realized_r") or 0.0) for x in funded_live)
    unrec_rows = [x for x in funded_live if x.get("exit_px") is None]
    unrec = len(unrec_rows)
    audit_db.break_traces = [  # type: ignore[attr-defined]
        {
            "key": f"{x.get('venue')}:{x.get('sym')}:#{x.get('id')}",
            "root_cause": f"Live closed trade {x.get('sym')} #{x.get('id')} on {x.get('venue')} has exit_px=NULL because exit_reason={x.get('exit_reason')!r} lacked venue fill price readback.",
            "owner": "upstream-system",
            "expected_clear_date": None,
            "action": "raise-ticket",
        }
        for x in unrec_rows
    ]
    by_v: dict[str, dict[str, Any]] = {}
    for x in funded_live:
        v = str(x.get("venue") or "UNKNOWN")
        b = by_v.setdefault(v, {"n": 0, "flat_r": 0.0, "usd": 0.0, "risk": 0.0})
        b["n"] += 1
        b["flat_r"] += float(x.get("realized_r") or 0.0)
        b["usd"] += float(x.get("realized_usd") or 0.0)
        b["risk"] += float(x.get("risk_usd") or 0.0)
    audit_db.last_live_ledger = {  # type: ignore[attr-defined]
        "n_funded": len(funded_live),
        "flat_r": round(tot_flat_r, 4),
        "usd": round(tot_usd, 2),
        "risk_usd": round(tot_risk, 2),
        "weighted_r": round(tot_usd / tot_risk, 4) if tot_risk > 1e-9 else 0.0,
        "unreconciled": unrec,
        "by_venue": {
            k: {
                "n": v["n"],
                "flat_r": round(v["flat_r"], 4),
                "usd": round(v["usd"], 2),
                "mean_risk": round(v["risk"] / v["n"], 2) if v["n"] else 0.0,
                "weighted_r": round(v["usd"] / v["risk"], 4) if v["risk"] > 1e-9 else 0.0,
            }
            for k, v in sorted(by_v.items())
        },
    }

    # Check every open and recent-closed signal against Champion C invariants
    dry_only_syms = set()
    bs_path = REPO_ROOT / "historical_data" / "coinglass_real_90d" / "backtest_summary.json"
    if bs_path.exists():
        try:
            for x in (json.loads(bs_path.read_text(encoding="utf-8")).get("per_asset") or []):
                if x.get("dry_only"):
                    dry_only_syms.add(str(x.get("sym") or "").upper())
        except Exception:
            pass
    checked_sigs: set[str] = set()
    ct_open_cnt = sum(1 for x in open_trades if str(x.get("venue") or "") == "CT_LONG_DRY")
    if ct_open_cnt > 3:
        violations.append(f"CT_LONG_CAP_EXCEEDED({ct_open_cnt}>3)")
    fz_open_cnt = sum(1 for x in open_trades if str(x.get("venue") or "") == "FUND_Z_DRY")
    if fz_open_cnt > 6:
        violations.append(f"FUND_Z_CAP_EXCEEDED({fz_open_cnt}>6)")
    for t in open_trades + recent_closed:
        if t.get("mode") == "LIVE" and str(t.get("sym") or "").upper() in dry_only_syms:
            violations.append(f"DRY_ONLY_LIVE_TRADE:{t['venue']}:{t['sym']}(id={t['id']})")
        is_ct = str(t.get("venue") or "") == "CT_LONG_DRY" or str(t.get("signal_key") or "").startswith("CT_LONG:")
        is_fz = str(t.get("venue") or "") == "FUND_Z_DRY" or str(t.get("signal_key") or "").startswith("FUND_Z:")
        sk = str(t["signal_key"]).replace("DELTA:", "").replace("MT5:", "")
        vn = str(t.get("venue") or "")
        # Identify active sleeve rule set (each lane carries its own validated Z-gate, TP R, and exit mechanic)
        lane_tag = (
            "SP" if (vn == "SP_EMA1597_DRY" or sk.startswith("SP_EMA1597:"))
            else "RAY1D" if (vn == "RAY1D_DRY" or sk.startswith("RAY1D:"))
            else "BOS5M" if sk.startswith("BOS5M:")
            else "ORB1230" if (vn == "ORB1230_DRY" or sk.startswith("ORB1230:"))
            else "BRK4H" if (vn == "BRK4H_DRY" or sk.startswith("BRK4H:"))
            else "VWAP4H" if (vn == "VWAP4H_DRY" or sk.startswith("VWAP4H:"))
            else "VWAP6H" if (vn == "VWAP6H_DRY" or sk.startswith("VWAP6H:"))
            else "TL4H" if (vn == "TL4H_DRY" or sk.startswith("TL4H:"))
            else "NEST4H1H" if (vn == "NEST4H1H_DRY" or sk.startswith("NEST4H1H:"))
            else "FIB_GP" if (vn == "FIB_GP_DRY" or sk.startswith("FIB_GP:"))
            else "COMM7" if (vn == "COMM7_DRY" or sk.startswith("COMM7:"))
            else "PB_SHORT" if (vn == "PB_SHORT_DRY" or sk.startswith("PB_SHORT:"))
            else "BTC_LAG" if (vn == "BTC_LAG_DRY" or sk.startswith("BTC_LAG:"))
            else "VOLEXP" if (vn == "VOLEXP_DRY" or sk.startswith("VOLEXP:"))
            else "CHAMP"
        )
        if sk not in checked_sigs:
            checked_sigs.add(sk)
            sg = sigs.get(sk)
            if not sg:
                warnings.append(f"MISSING_SIGNAL_ROW:{t['sym']}:{sk}")
            else:
                mz = float(sg.get("short_modz") or 0.0)
                sz = float(sg.get("short_z") or 0.0)
                lz = float(sg.get("long_z") or 0.0)
                liq_z_dir = sz if sg["side"] == "short" else lz
                if is_fz:
                    fz6 = float(sg.get("fund_z_6d") or 0.0)
                    if fz6 < 1.50:
                        violations.append(f"SIG_FUND_Z_LT_1.5:{t['sym']}@{_iso(sg['confirm_bar_ts'])}(FZ6={fz6:.2f})")
                elif lane_tag in ("SP", "BOS5M", "ORB1230"):
                    # Note: SQLite signals table stores directional liquidation Z in `short_z` only for short/sym signals;
                    # LONG ORB1230 signals prior to Short-in-Bear upgrade have no `long_z` column (stored 0.0).
                    if sg["side"] == "short" and liq_z_dir < 1.75:
                        violations.append(f"SIG_Z_LT_1.75:{lane_tag}:{t['sym']}@{_iso(sg['confirm_bar_ts'])}(Z={liq_z_dir:.2f})")
                elif lane_tag in ("RAY1D", "BRK4H", "TL4H", "NEST4H1H"):
                    if sg["side"] == "short" and liq_z_dir > 0.0 and liq_z_dir < 1.25:
                        violations.append(f"SIG_Z_LT_1.25:{lane_tag}:{t['sym']}@{_iso(sg['confirm_bar_ts'])}(Z={liq_z_dir:.2f})")
                elif lane_tag in ("VWAP4H", "VWAP6H", "FIB_GP", "COMM7", "PB_SHORT", "BTC_LAG", "VOLEXP", "CT_LONG") or is_ct:
                    pass  # VZ / structural Fib / EMA89 / BTC-lag sleeves do not gate on 1.75 liq Z
                elif int(sg["confirm_bar_ts"]) >= LEGACY_MODZ_CUTOFF:
                    if sz < 1.75:
                        violations.append(f"SIG_Z_LT_1.75:{t['sym']}@{_iso(sg['confirm_bar_ts'])}(Z={sz:.2f})")
                else:
                    if mz <= 3.0:
                        violations.append(f"SIG_MODZ_LE_3:{t['sym']}@{_iso(sg['confirm_bar_ts'])}(M={mz:.2f})")
                    elif sz <= 2.0:
                        warnings.append(f"LEGACY_MODZ_RULE:{t['sym']}@{_iso(sg['confirm_bar_ts'])}(Z={sz:.2f},M={mz:.2f})")
                ent, sl, tp = float(sg["entry_px"]), float(sg["sl_px"]), float(sg["tp_px"])
                risk = abs(ent - sl)
                sgn = -1.0 if sg["side"] == "short" else 1.0
                tp_r = ((tp - ent) * sgn / risk) if risk > 1e-12 else 0.0
                exp_tp = {
                    "SP": 8.0, "FIB_GP": 8.0, "BOS5M": 8.0, "ORB1230": 8.0,
                    "RAY1D": 5.0, "NEST4H1H": 3.5, "VWAP4H": 3.0, "COMM7": 3.0,
                    "BTC_LAG": 3.0, "VOLEXP": 3.0, "TL4H": 2.5, "PB_SHORT": 2.5,
                    "BRK4H": 2.0, "VWAP6H": 2.0,
                }.get(lane_tag, 2.0 if is_ct else 6.0)
                legacy_ok = (
                    (lane_tag == "ORB1230" and abs(tp_r - 2.0) < 0.1)
                    or (lane_tag == "BOS5M" and abs(tp_r - 3.0) < 0.1)
                )
                if abs(tp_r - exp_tp) > 0.1 and not legacy_ok:
                    if lane_tag == "CHAMP" and (not is_ct) and (not is_fz) and int(sg["confirm_bar_ts"]) < LEGACY_TP3_CUTOFF and abs(tp_r - 3.0) < 0.05:
                        warnings.append(f"LEGACY_TP3:{t['sym']}@{_iso(sg['confirm_bar_ts'])}")
                    else:
                        violations.append(f"SIG_TP_R_MISMATCH:{lane_tag}:{t['sym']}({tp_r:.2f}R!={exp_tp:.1f}R)")
        # Flag any open trade whose current narrative flipped away from its side (skip intentional CT-Long & FUND_Z shadow lanes)
        if t["status"] == "OPEN":
            if not is_ct:
                if not is_fz:
                    cur_n = str((narr_map.get(str(t["sym"]).upper()) or {}).get("narrative") or "MISSING").upper()
                    if (t["side"] == "short" and cur_n == "LONG") or (t["side"] == "long" and cur_n == "SHORT"):
                        warnings.append(f"NARRATIVE_OPPOSED:{t['venue']}:{t['sym']}({t['side']} vs {cur_n})")
                    elif cur_n == "MIXED":
                        warnings.append(f"NARRATIVE_MIXED_OPEN:{t['venue']}:{t['sym']}")
                # Active trail parity check on open filled positions (skip unfilled LIMIT_OPEN)
                if t.get("trail_phase") != "LIMIT_OPEN":
                    mr_v = float(t.get("max_r") or 0.0)
                    exp_lock: float | None = None
                    tag = "MISSED_TRAIL"
                    if lane_tag in ("BRK4H", "VWAP4H", "VWAP6H", "TL4H", "NEST4H1H", "COMM7", "BTC_LAG", "VOLEXP"):
                        exp_lock = None  # Fixed target/SL sleeve (no trailing SL ratchets)
                    elif lane_tag in ("SP", "RAY1D", "ORB1230"):
                        tag = "MISSED_CHAND_FLOOR"
                        floor_v = 0.35 if lane_tag == "SP" else 0.50
                        if mr_v >= 2.0:
                            exp_lock = floor_v
                    elif lane_tag == "FIB_GP":
                        tag = "MISSED_CHAND_FLOOR"
                        if mr_v >= 2.5:
                            exp_lock = 0.0
                    elif lane_tag == "PB_SHORT":
                        tag = "MISSED_PB_CHAND_PRE_RUNG"
                        exp_lock = 0.35 if mr_v >= 2.0 else (0.05 if mr_v >= 1.75 else (-0.50 if mr_v >= 1.50 else None))
                    elif lane_tag == "BOS5M":
                        tag = "MISSED_STEP4R_TRAIL"
                        exp_lock = _expected_step4r_lock(mr_v)
                    else:
                        is_chand = str(trail_rule).upper().startswith("CHAND_")
                        exp_lock = (0.35 if mr_v >= 2.0 else (0.05 if mr_v >= 1.75 else (-0.50 if mr_v >= 1.50 else None))) if is_chand else _expected_step4r_lock(mr_v)
                        tag = "MISSED_CHAND_FLOOR" if is_chand else "MISSED_STEP4R_TRAIL"
                    if exp_lock is not None:
                        ent, sl0, slc = float(t["entry_px"]), float(t["sl_orig"]), float(t["sl_cur"])
                        risk = abs(ent - sl0)
                        sgn = -1.0 if t["side"] == "short" else 1.0
                        cur_lock = ((slc - ent) * sgn / risk) if risk > 1e-12 else -1.0
                        if cur_lock + 0.05 < exp_lock:
                            violations.append(f"{tag}:{t['venue']}:{t['sym']}(maxR={mr_v:.2f},curLock={cur_lock:+.2f}R<exp+{exp_lock:.2f}R)")
            elif float(t.get("max_r") or 0.0) >= 1.0:
                ent, sl0, slc = float(t["entry_px"]), float(t["sl_orig"]), float(t["sl_cur"])
                risk = abs(ent - sl0)
                cur_lock = ((slc - ent) / risk) if risk > 1e-12 else -1.0
                if cur_lock + 0.02 < 0.05:
                    violations.append(f"MISSED_CT_BE_LOCK:{t['sym']}(maxR={t['max_r']:.2f},curLock={cur_lock:+.2f}R<exp+0.05R)")
        elif str(t.get("exit_reason") or "").startswith("CLOSED_ON_VENUE") and t.get("exit_px") is None:
            warnings.append(f"CLOSED_ON_VENUE_NO_FILL:{t['sym']}(id={t['id']})")

    return open_trades, recent_closed


def audit_delta(open_trades: list[dict[str, Any]], violations: list[str], warnings: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "bal_usd": 0.0, "avail_usd": 0.0, "positions": 0, "liq_before_sl": 0, "sl_missing": 0, "non_mark_trigger": 0}
    try:
        from liquidation_terminal.engine import delta_z2_executor as dz2
        d_mod = dz2.load_delta_pa_helpers()
        cfg = d_mod.load_env_config()
        if not cfg.get("DELTA_API_KEY") or not cfg.get("DELTA_API_SECRET"):
            violations.append("DELTA_KEYS_MISSING")
            return out
        client = d_mod.DeltaClient(cfg["DELTA_API_KEY"], cfg["DELTA_API_SECRET"])
        wb_r = client.request("GET", "/v2/wallet/balances")
        if not wb_r.get("success"):
            violations.append(f"DELTA_API_ERR:{wb_r.get('status')}:{str(wb_r.get('error'))[:120]}")
            return out
        usd = next((b for b in (wb_r.get("result") or []) if b.get("asset_symbol") == "USD"), {})
        out["bal_usd"] = round(float(usd.get("balance") or 0.0), 4)
        out["avail_usd"] = round(float(usd.get("available_balance") or 0.0), 4)
        pos_r = client.request("GET", "/v2/positions/margined")
        ord_r = client.request("GET", "/v2/orders", query="?states=open,pending&page_size=100")
        if not pos_r.get("success") or not ord_r.get("success"):
            violations.append("DELTA_POS_OR_ORD_READ_FAILED")
            return out
        poss = [p for p in (pos_r.get("result") or []) if abs(float(p.get("size") or 0.0)) > 0.0]
        ords = ord_r.get("result") or []
        out["positions"] = len(poss)
        db_syms = {
            (str(t["venue_pos_id"]).split(":", 1)[1] if (t.get("venue_pos_id") and ":" in str(t["venue_pos_id"])) else dz2.DELTA_SYMBOL_MAP.get(str(t["sym"]).upper(), f"{str(t['sym']).upper()}USD"))
            for t in open_trades if t["venue"] == "DELTA"
        }
        for p in sorted(poss, key=lambda x: x["product_symbol"]):
            ds = str(p["product_symbol"])
            is_s = float(p["size"]) < 0
            liq = float(p.get("liquidation_price") or 0.0)
            close_side = "buy" if is_s else "sell"
            sl_o = next(
                (o for o in ords if o.get("product_symbol") == ds and str(o.get("stop_order_type") or "").lower() == "stop_loss_order" and bool(o.get("reduce_only")) and str(o.get("side") or "").lower() == close_side),
                None,
            )
            if sl_o is None:
                out["sl_missing"] += 1
                violations.append(f"DELTA_SL_MISSING:{ds}")
                continue
            sl = float(sl_o.get("stop_price") or 0.0)
            trig = str(sl_o.get("stop_trigger_method") or "").lower()
            if trig != "mark_price":
                out["non_mark_trigger"] += 1
                violations.append(f"DELTA_NON_MARK_TRIGGER:{ds}({trig})")
            if liq > 0.0 and ((is_s and liq <= sl) or ((not is_s) and liq >= sl)):
                out["liq_before_sl"] += 1
                violations.append(f"DELTA_LIQ_BEFORE_SL:{ds}(liq={liq},sl={sl})")
            if ds not in db_syms:
                warnings.append(f"DELTA_UNMANAGED_POS:{ds}")
        out["ok"] = True
    except Exception as exc:
        violations.append(f"DELTA_AUDIT_EXC:{exc}")
    return out


def audit_mt5(open_trades: list[dict[str, Any]], violations: list[str], warnings: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "login": None, "equity": 0.0, "trade_allowed": None, "positions": 0, "orders": 0, "clock_off_s": 0}
    try:
        import MetaTrader5 as mt5  # type: ignore
        from liquidation_terminal.engine.z2_live_executor import _detect_broker_clock_offset_sec
        if not mt5.initialize():
            warnings.append("MT5_NOT_INITIALIZED")
            return out
        try:
            ai = mt5.account_info()
            ti = mt5.terminal_info()
            out["login"] = int(getattr(ai, "login", 0) or 0) if ai else None
            out["equity"] = round(float(getattr(ai, "equity", 0.0) or 0.0), 2) if ai else 0.0
            out["trade_allowed"] = bool(getattr(ti, "trade_allowed", False)) if ti else False
            out["clock_off_s"] = _detect_broker_clock_offset_sec(mt5, int(time.time()), ("BTCUSD", "ETHUSD", "XAUUSD", "XAGUSD"))
            poss = list(mt5.positions_get() or [])
            ords = list(mt5.orders_get() or [])
            out["positions"] = len(poss)
            out["orders"] = len(ords)
            db_mt5 = [t for t in open_trades if t["venue"] == "MT5_GUI"]
            pos_by_tk = {int(p.ticket): p for p in poss}
            for t in db_mt5:
                vpid = str(t.get("venue_pos_id") or "")
                p = pos_by_tk.get(int(vpid)) if vpid.isdigit() else None
                if p is None:
                    warnings.append(f"MT5_DB_POS_NOT_FOUND:{t['sym']}(vpid={vpid})")
                    continue
                srv_sl = float(getattr(p, "sl", 0.0) or 0.0)
                if srv_sl <= 0.0:
                    violations.append(f"MT5_NO_SERVER_SL:{p.symbol}(tk={p.ticket})")
                is_s = t["side"] == "short"
                log_sl = float(t["sl_cur"])
                if srv_sl > 0.0 and ((is_s and srv_sl <= log_sl) or ((not is_s) and srv_sl >= log_sl)):
                    warnings.append(f"MT5_SRV_SL_NOT_CUSHIONED:{p.symbol}(srv={srv_sl},log={log_sl})")
                rusd = float(t["risk_usd"])
                if rusd > 45.0:
                    violations.append(f"MT5_RISK_OVER_45:{p.symbol}(${rusd:.2f})")
            for p in poss:
                if float(getattr(p, "sl", 0.0) or 0.0) <= 0.0:
                    violations.append(f"MT5_NAKED_POS:{p.symbol}(tk={p.ticket})")
            if not out["trade_allowed"] and poss:
                warnings.append("MT5_AUTOTRADING_OFF_WITH_OPEN_POS")
            out["ok"] = True
        finally:
            mt5.shutdown()
    except Exception as exc:
        warnings.append(f"MT5_AUDIT_EXC:{exc}")
    return out


def audit_3058(violations: list[str], warnings: list[str]) -> dict[str, Any]:
    try:
        st = json.loads(urllib.request.urlopen("http://127.0.0.1:3058/api/status", timeout=8).read().decode("utf-8"))
        ts = st.get("trail_status") or {}
        rs = st.get("rules_status") or {}
        if int(st.get("assets_live") or 0) != int(st.get("assets_total") or 36):
            warnings.append(f"3058_LIVE_LT_TOTAL:{st.get('assets_live')}/{st.get('assets_total')}")
        if int(st.get("gap_total") or 0) > 0:
            warnings.append(f"3058_GAPS:{st.get('gap_total')}")
        if rs.get("fapi_5m_breaker_active"):
            warnings.append(f"3058_FAPI_5M_BREAKER:{rs.get('fapi_5m_last_err')}")
        smz_gate = rs.get("short_min_z")
        if smz_gate is None or float(smz_gate) < 1.75:
            warnings.append(f"3058_SHORT_MIN_Z_LT_1.75:{smz_gate}")
        if ts.get("delta_liq_risk"):
            violations.append(f"3058_DELTA_LIQ_RISK:{ts['delta_liq_risk']}")
        if ts.get("delta_sl_missing"):
            violations.append(f"3058_DELTA_SL_MISSING:{ts['delta_sl_missing']}")
        return {
            "ok": bool(st.get("ok")),
            "cycle": st.get("cycle_count"),
            "assets": f"{st.get('assets_live')}/{st.get('assets_total')}",
            "bos_confirm_tf": str(rs.get("bos_confirm_tf") or "30m"),
            "short_min_z": smz_gate,
            "short_min_modz": rs.get("short_min_modz"),
            "fapi_5m_polls": int(rs.get("fapi_5m_polls") or 0),
            "fapi_5m_breaker": bool(rs.get("fapi_5m_breaker_active", False)),
            "trail_rule": str(ts.get("rule") or "STEP_4R"),
            "delta_exec": st.get("delta_exec_enabled"),
            "mt5_exec": st.get("mt5_exec_enabled"),
            "summary": st.get("summary"),
        }
    except Exception as exc:
        violations.append(f"3058_HTTP_ERR:{exc}")
        return {"ok": False}


def main() -> int:
    violations: list[str] = []
    warnings: list[str] = []
    srv_info = audit_3058(violations, warnings)
    open_trades, recent_closed = audit_db(violations, warnings, trail_rule=str(srv_info.get("trail_rule") or "STEP_4R"))
    delta_info = audit_delta(open_trades, violations, warnings)
    mt5_info = audit_mt5(open_trades, violations, warnings)

    print(f"=== 4H RUNNING & CLOSED TRADES SETUP AUDIT ({datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}) ===")
    print(f"  DB     : open={len(open_trades)} (LIVE={sum(t['mode']=='LIVE' for t in open_trades)}, DRY={sum(t['mode']=='DRY' for t in open_trades)}) recent_closed={len(recent_closed)}")
    ll = getattr(audit_db, "last_live_ledger", None)
    if ll:
        print(f"  LEDGER : n={ll['n_funded']} flatR={ll['flat_r']:+.4f} weightedR={ll['weighted_r']:+.4f} usd=${ll['usd']:+.2f} risk=${ll['risk_usd']:.2f} unrec={ll['unreconciled']} venues={ll['by_venue']}")
    bts = getattr(audit_db, "break_traces", None) or []
    if bts:
        print(f"  BREAK_TRACE ({len(bts)}): {json.dumps(bts)}")
    print(f"  DELTA  : {delta_info}")
    print(f"  MT5    : {mt5_info}")
    print(f"  :3058  : {srv_info}")
    if warnings:
        print(f"  WARNS  ({len(warnings)}): {warnings}")
    if violations:
        print(f"  AUDIT_FAIL ({len(violations)}): {violations}")
        return 1
    print("  AUDIT_OK: 0 violations")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
