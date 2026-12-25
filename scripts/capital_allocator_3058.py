"""Read-only Stage E Capital & Fund Allocation Auditor for :3058 / Delta Exchange India / MT5.

Computes margin utilization, unhedged vs locked risk-free positions, factor-bucket concentration,
Return-on-Margin (RoM), and top-ranked eligible allocation candidates without modifying any
live orders, toggles, or hard risk caps.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from coinglass_live_3058.engine import (
    DELTA_LOW_MARGIN_ALERT_USD,
    DELTA_MAX_RISK_INR,
    DELTA_MIN_RISK_INR,
    FACTOR_TWIN_GROUPS,
    MT5_MAX_RISK_USD,
    MT5_MIN_LOT_MAX_RISK_USD,
    MT5_MIN_RISK_USD,
)
from liquidation_terminal.engine import delta_z2_executor as dz2

DB_PATH = REPO_ROOT / "coinglass_live_3058" / "data" / "cg3058.db"
BS_PATH = REPO_ROOT / "historical_data" / "coinglass_real_90d" / "backtest_summary.json"
NARR_PATH = REPO_ROOT / "data" / "macro_narrative.json"

GOLD_SYMS = {"XAU", "XAUT", "XAUTUSD", "PAXG", "PAXGUSD", "GOLD", "XAUUSD"}
SILVER_SYMS = {"XAG", "XAGUSD", "SILVER", "SILVERUSD"}
OIL_SYMS = {"CL", "CLUSD", "BZ", "BZUSD", "WTI", "BRENT", "UKO", "USO", "UKOIL", "USOIL", "BZUSDT", "CLUSDT"}
US_EQ_SYMS = {
    "NVDA", "GOOGL", "AAPL", "TSLA", "AMZN", "MSFT", "META", "INTC", "SNDK", "AMD",
    "MSTR", "COIN", "CRCL", "QQQ", "SPX", "SPX500", "NDX", "NDX100", "AVGO", "TSM", "MU", "NFLX", "SOXL",
}
CRYPTO_MAJ_SYMS = {"BTC", "ETH", "SOL", "BNB", "XRP", "LTC", "BCH", "TRX", "DOGE", "ADA", "AVAX", "LINK"}


def _base_sym(raw: str) -> str:
    s = str(raw or "").upper().strip()
    for suf in ("USDT", "USD", ".R", "M"):
        if s.endswith(suf) and len(s) > len(suf) + 1:
            s = s[: -len(suf)]
            break
    if s in ("XAUT", "PAXG"):
        return "XAU" if s == "XAUT" else "PAXG"
    if s == "SILVER":
        return "XAG"
    return s


def _factor_bucket(sym: str) -> str:
    s = str(sym or "").upper().strip()
    b = _base_sym(s)
    if s in GOLD_SYMS or b in GOLD_SYMS:
        return "GOLD"
    if s in SILVER_SYMS or b in SILVER_SYMS:
        return "SILVER"
    if s in OIL_SYMS or b in OIL_SYMS:
        return "OIL"
    if s in US_EQ_SYMS or b in US_EQ_SYMS:
        return "US_EQ"
    if s in CRYPTO_MAJ_SYMS or b in CRYPTO_MAJ_SYMS:
        return "CRYPTO_MAJ"
    return "CRYPTO_ALTS"


def _twin_group(sym: str) -> str | None:
    b = _base_sym(sym)
    for grp, members in FACTOR_TWIN_GROUPS.items():
        if b in members:
            return grp
    return None


def _load_db_open() -> list[dict[str, Any]]:
    if not DB_PATH.exists():
        return []
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=3.0)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("SELECT * FROM trades WHERE status='OPEN' ORDER BY id").fetchall()]
    finally:
        con.close()


def _load_status_3058() -> dict[str, Any]:
    try:
        return json.loads(urllib.request.urlopen("http://127.0.0.1:3058/api/status", timeout=6).read().decode("utf-8"))
    except Exception:
        return {}


def _load_backtest_assets() -> list[dict[str, Any]]:
    if not BS_PATH.exists():
        return []
    try:
        js = json.loads(BS_PATH.read_text(encoding="utf-8"))
        return list(js.get("per_asset_z3") or js.get("per_asset") or [])
    except Exception:
        return []


def _load_narratives() -> dict[str, dict[str, Any]]:
    if not NARR_PATH.exists():
        return {}
    try:
        return dict(json.loads(NARR_PATH.read_text(encoding="utf-8")).get("assets") or {})
    except Exception:
        return {}


def analyze_delta(db_open: list[dict[str, Any]]) -> dict[str, Any]:
    res: dict[str, Any] = {
        "ok": False,
        "bal_usd": 0.0,
        "avail_usd": 0.0,
        "locked_margin_usd": 0.0,
        "util_pct": 0.0,
        "unrealized_pnl_usd": 0.0,
        "open_risk_usd": 0.0,
        "risk_free_count": 0,
        "positions": [],
        "open_orders": 0,
        "bucket_margin": {},
        "twin_groups_open": {},
        "alerts": [],
        "open_syms": set(),
    }
    try:
        d_mod = dz2.load_delta_pa_helpers()
        cfg = d_mod.load_env_config()
        if not cfg.get("DELTA_API_KEY") or not cfg.get("DELTA_API_SECRET"):
            res["alerts"].append("DELTA_KEYS_MISSING")
            return res
        client = d_mod.DeltaClient(cfg["DELTA_API_KEY"], cfg["DELTA_API_SECRET"])
        wb = client.request("GET", "/v2/wallet/balances")
        pr = client.request("GET", "/v2/positions/margined")
        od = client.request("GET", "/v2/orders", query="?states=open,pending&page_size=100")
        if not (wb.get("success") and pr.get("success") and od.get("success")):
            res["alerts"].append(f"DELTA_READ_ERR:wb={wb.get('status')},pr={pr.get('status')},od={od.get('status')}")
            return res
        usd = next((b for b in (wb.get("result") or []) if b.get("asset_symbol") == "USD"), {})
        bal = float(usd.get("balance") or 0.0)
        avail = float(usd.get("available_balance") or 0.0)
        ords = list(od.get("result") or [])
        poss = [p for p in (pr.get("result") or []) if abs(float(p.get("size") or 0.0)) > 0.0]

        db_by_dsym: dict[str, dict[str, Any]] = {}
        for t in db_open:
            if t.get("venue") != "DELTA":
                continue
            vpid = str(t.get("venue_pos_id") or "")
            ds = vpid.split(":", 1)[1] if ":" in vpid else dz2.DELTA_SYMBOL_MAP.get(str(t["sym"]).upper(), f"{str(t['sym']).upper()}USD")
            db_by_dsym[ds] = t

        bucket_m: dict[str, float] = defaultdict(float)
        twin_map: dict[str, list[str]] = defaultdict(list)
        tot_margin = 0.0
        tot_upnl = 0.0
        tot_unhedged_risk = 0.0
        rf_cnt = 0
        rows: list[dict[str, Any]] = []

        for p in sorted(poss, key=lambda x: float(x.get("margin") or 0.0), reverse=True):
            ds = str(p.get("product_symbol") or "")
            sz = float(p.get("size") or 0.0)
            is_s = sz < 0
            ent = float(p.get("entry_price") or 0.0)
            margin = float(p.get("margin") or 0.0)
            upnl = float(p.get("unrealized_pnl") or 0.0)
            tot_margin += margin
            tot_upnl += upnl
            res["open_syms"].add(_base_sym(ds))
            close_side = "buy" if is_s else "sell"
            sl_o = next(
                (
                    o for o in ords
                    if o.get("product_symbol") == ds
                    and str(o.get("stop_order_type") or "").lower() == "stop_loss_order"
                    and bool(o.get("reduce_only"))
                    and str(o.get("side") or "").lower() == close_side
                ),
                None,
            )
            sl_px = float(sl_o.get("stop_price") or 0.0) if sl_o else 0.0
            db_t = db_by_dsym.get(ds) or {}
            risk_usd = float(db_t.get("risk_usd") or 0.0)
            sl_locked = False
            if sl_px > 0 and ent > 0:
                sl_locked = (is_s and sl_px <= ent) or ((not is_s) and sl_px >= ent)
            if sl_locked:
                rf_cnt += 1
            else:
                tot_unhedged_risk += risk_usd
            bkt = _factor_bucket(ds)
            bucket_m[bkt] += margin
            tg = _twin_group(ds)
            if tg:
                twin_map[tg].append(ds)
            rows.append({
                "sym": ds,
                "side": "SHORT" if is_s else "LONG",
                "size": sz,
                "margin_usd": round(margin, 4),
                "margin_share_pct": 0.0,
                "upnl_usd": round(upnl, 4),
                "rom_pct": round((upnl / margin * 100.0) if margin > 1e-9 else 0.0, 2),
                "sl_px": sl_px,
                "lock_state": "RISK_FREE" if sl_locked else ("INITIAL" if sl_px > 0 else "NO_SL"),
                "max_r": round(float(db_t.get("max_r") or 0.0), 2),
                "bucket": bkt,
                "twin_group": tg,
            })

        for r in rows:
            r["margin_share_pct"] = round((r["margin_usd"] / tot_margin * 100.0) if tot_margin > 1e-9 else 0.0, 1)

        if avail < DELTA_LOW_MARGIN_ALERT_USD:
            res["alerts"].append(f"DELTA_LOW_FREE_MARGIN(${avail:.2f}<${DELTA_LOW_MARGIN_ALERT_USD:.2f})")
        for tg, members in twin_map.items():
            if len(members) > 1:
                res["alerts"].append(f"DELTA_DUPLICATE_TWIN_EXPOSURE:{tg}={members}")
        for bkt, mval in bucket_m.items():
            pct = (mval / tot_margin * 100.0) if tot_margin > 1e-9 else 0.0
            if pct > 35.0:
                res["alerts"].append(f"DELTA_BUCKET_OVER_35PCT:{bkt}={pct:.1f}% (${mval:.2f})")

        res.update({
            "ok": True,
            "bal_usd": round(bal, 4),
            "avail_usd": round(avail, 4),
            "locked_margin_usd": round(tot_margin, 4),
            "util_pct": round((tot_margin / bal * 100.0) if bal > 1e-9 else 0.0, 1),
            "unrealized_pnl_usd": round(tot_upnl, 4),
            "open_risk_usd": round(tot_unhedged_risk, 4),
            "risk_free_count": rf_cnt,
            "positions": rows,
            "open_orders": len(ords),
            "bucket_margin": {k: round(v, 4) for k, v in sorted(bucket_m.items(), key=lambda kv: kv[1], reverse=True)},
            "twin_groups_open": dict(twin_map),
        })
    except Exception as exc:
        res["alerts"].append(f"DELTA_EXC:{exc}")
    return res


def analyze_mt5() -> dict[str, Any]:
    res: dict[str, Any] = {
        "ok": False,
        "login": None,
        "equity": 0.0,
        "balance": 0.0,
        "margin_used": 0.0,
        "free_margin": 0.0,
        "cap_1pct_usd": 0.0,
        "open_risk_total_usd": 0.0,
        "open_risk_managed_usd": 0.0,
        "open_risk_manual_usd": 0.0,
        "headroom_usd": 0.0,
        "trade_allowed": None,
        "positions": [],
        "open_orders": 0,
        "bucket_risk": {},
        "alerts": [],
        "open_syms": set(),
    }
    try:
        import MetaTrader5 as mt5  # type: ignore

        if not mt5.initialize():
            res["alerts"].append("MT5_NOT_INITIALIZED")
            return res
        try:
            ai = mt5.account_info()
            ti = mt5.terminal_info()
            if not ai:
                res["alerts"].append("MT5_ACCOUNT_INFO_NONE")
                return res
            eq = float(getattr(ai, "equity", 0.0) or 0.0)
            bal = float(getattr(ai, "balance", 0.0) or 0.0)
            m_used = float(getattr(ai, "margin", 0.0) or 0.0)
            m_free = float(getattr(ai, "margin_free", 0.0) or 0.0)
            cap = round(eq * 0.01, 2)
            poss = list(mt5.positions_get() or [])
            ords = list(mt5.orders_get() or [])
            cg_mt5_tks: set[int] = set()
            if DB_PATH.exists():
                con_m = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=3.0)
                try:
                    for (vpid,) in con_m.execute("SELECT venue_pos_id FROM trades WHERE venue='MT5_GUI' AND status='OPEN'").fetchall():
                        if vpid is not None and str(vpid).isdigit():
                            cg_mt5_tks.add(int(vpid))
                except Exception:
                    pass
                finally:
                    con_m.close()
            bucket_r: dict[str, float] = defaultdict(float)
            tot_r = 0.0
            man_r = 0.0
            mng_r = 0.0
            rows: list[dict[str, Any]] = []
            for p in poss:
                sym = str(p.symbol)
                res["open_syms"].add(_base_sym(sym))
                is_s = int(p.type) == int(mt5.ORDER_TYPE_SELL)
                open_px = float(p.price_open)
                sl_px = float(p.sl or 0.0)
                vol = float(p.volume)
                upnl = float(p.profit or 0.0)
                magic = int(getattr(p, "magic", 0) or 0)
                sl_risk = 0.0
                sl_locked = False
                if sl_px > 0:
                    sl_locked = (is_s and sl_px <= open_px) or ((not is_s) and sl_px >= open_px)
                    if not sl_locked:
                        ot = mt5.ORDER_TYPE_SELL if is_s else mt5.ORDER_TYPE_BUY
                        pnl_sl = mt5.order_calc_profit(ot, sym, vol, open_px, sl_px)
                        sl_risk = abs(float(pnl_sl)) if pnl_sl is not None else 0.0
                else:
                    res["alerts"].append(f"MT5_NAKED_POS:{sym}(tk={p.ticket})")
                tot_r += sl_risk
                cmt = str(getattr(p, "comment", "") or "")
                is_cg3058 = (int(p.ticket) in cg_mt5_tks) or cmt.startswith("CG3058")
                is_manual = (magic == 0 and not is_cg3058)
                if is_manual:
                    man_r += sl_risk
                else:
                    mng_r += sl_risk
                bkt = _factor_bucket(sym)
                bucket_r[bkt] += sl_risk
                src_lbl = "CG3058_GUI(magic=0)" if is_cg3058 else ("MANUAL(magic=0)" if magic == 0 else f"BOT(magic={magic})")
                rows.append({
                    "ticket": int(p.ticket),
                    "sym": sym,
                    "side": "SHORT" if is_s else "LONG",
                    "lots": vol,
                    "magic": magic,
                    "source": src_lbl,
                    "open_px": open_px,
                    "sl_px": sl_px,
                    "upnl_usd": round(upnl, 2),
                    "open_sl_risk_usd": round(sl_risk, 2),
                    "lock_state": "RISK_FREE" if sl_locked else ("INITIAL" if sl_px > 0 else "NO_SL"),
                    "bucket": bkt,
                })
            headroom = round(cap - tot_r, 2)
            if headroom < 0:
                res["alerts"].append(f"MT5_OVER_1PCT_CAP(risk=${tot_r:.2f}>cap=${cap:.2f}; manual_magic0=${man_r:.2f})")
            elif headroom < MT5_MIN_RISK_USD:
                res["alerts"].append(f"MT5_HEADROOM_BELOW_20USD(${headroom:.2f})")
            for bkt, rval in bucket_r.items():
                if cap > 0 and rval > 0.35 * cap:
                    res["alerts"].append(f"MT5_BUCKET_OVER_35PCT_CAP:{bkt}=${rval:.2f} ({rval/cap*100:.1f}% of cap)")
            res.update({
                "ok": True,
                "login": int(getattr(ai, "login", 0) or 0),
                "equity": round(eq, 2),
                "balance": round(bal, 2),
                "margin_used": round(m_used, 2),
                "free_margin": round(m_free, 2),
                "cap_1pct_usd": cap,
                "open_risk_total_usd": round(tot_r, 2),
                "open_risk_managed_usd": round(mng_r, 2),
                "open_risk_manual_usd": round(man_r, 2),
                "headroom_usd": headroom,
                "trade_allowed": bool(getattr(ti, "trade_allowed", False)) if ti else False,
                "positions": rows,
                "open_orders": len(ords),
                "bucket_risk": {k: round(v, 2) for k, v in sorted(bucket_r.items(), key=lambda kv: kv[1], reverse=True)},
            })
        finally:
            mt5.shutdown()
    except Exception as exc:
        res["alerts"].append(f"MT5_EXC:{exc}")
    return res


def _load_mt5_enforce_cap() -> bool:
    if not DB_PATH.exists():
        return True
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=3.0)
    try:
        row = con.execute("SELECT value_json FROM kv WHERE key='mt5_enforce_equity_cap'").fetchone()
        if row is None:
            return True
        return bool(json.loads(row[0]))
    except Exception:
        return True
    finally:
        con.close()


def rank_allocation_candidates(
    assets: list[dict[str, Any]],
    narratives: dict[str, dict[str, Any]],
    delta_res: dict[str, Any],
    mt5_res: dict[str, Any],
    *,
    top_n: int = 12,
    mt5_enforce_cap: bool = True,
) -> list[dict[str, Any]]:
    open_delta_twins = set(delta_res.get("twin_groups_open", {}).keys())
    open_delta_syms = set(delta_res.get("open_syms") or set())
    open_mt5_syms = set(mt5_res.get("open_syms") or set())
    cands: list[dict[str, Any]] = []
    for a in assets:
        sym = str(a.get("sym") or "").upper()
        if not sym:
            continue
        narr = str((narratives.get(sym) or {}).get("narrative") or "MIXED").upper()
        if narr not in ("SHORT", "LONG"):
            continue
        mk = a.get("maker") or {}
        oos = a.get("oos") or {}
        is_m = a.get("is") or {}
        if float(oos.get("tot_r") or 0.0) <= 0 or float(mk.get("avg_r") or 0.0) <= 0:
            continue
        tg = _twin_group(sym)
        bkt = _factor_bucket(sym)
        d_avail = bool(a.get("delta_sym"))
        m_avail = bool(a.get("mt5_sym"))
        if d_avail and sym in open_delta_syms:
            d_state = "OPEN_SAME"
        elif d_avail and tg and tg in open_delta_twins:
            d_state = f"BLOCKED_TWIN({tg})"
        elif d_avail and delta_res.get("avail_usd", 0.0) < DELTA_LOW_MARGIN_ALERT_USD:
            d_state = "WAIT_FREE_MARGIN"
        elif d_avail:
            d_state = "ELIGIBLE"
        else:
            d_state = "NO_VENUE"

        if m_avail and sym in open_mt5_syms:
            m_state = "OPEN_SAME"
        elif m_avail and mt5_enforce_cap and mt5_res.get("headroom_usd", 0.0) < MT5_MIN_RISK_USD:
            m_state = "WAIT_RISK_HEADROOM"
        elif m_avail and (not mt5_enforce_cap) and mt5_res.get("free_margin", 0.0) <= 0.0:
            m_state = "WAIT_FREE_MARGIN"
        elif m_avail:
            m_state = "ELIGIBLE" if mt5_enforce_cap else "ELIGIBLE(FREE_M)"
        else:
            m_state = "NO_VENUE"

        # Capital-efficiency score: risk-adjusted OOS expectancy * PF capped, bonus for positive IS
        oos_avg = float(oos.get("avg_r") or 0.0)
        oos_pf = min(float(oos.get("pf") or 0.0), 8.0)
        oos_t = float(oos.get("t") or 0.0)
        is_ok = 1.15 if float(is_m.get("tot_r") or 0.0) > 0 else 0.85
        eff_score = round(oos_avg * oos_pf * is_ok * (1.0 + max(0.0, oos_t) / 10.0), 2)
        cands.append({
            "sym": sym,
            "narr": narr,
            "bucket": bkt,
            "eff_score": eff_score,
            "mk_tot_r": round(float(mk.get("tot_r") or 0.0), 2),
            "mk_pf": round(float(mk.get("pf") or 0.0), 2),
            "oos_tot_r": round(float(oos.get("tot_r") or 0.0), 2),
            "oos_avg_r": round(oos_avg, 3),
            "oos_t": round(oos_t, 2),
            "delta_state": d_state,
            "mt5_state": m_state,
        })
    cands.sort(key=lambda x: x["eff_score"], reverse=True)
    return cands[:top_n]


def build_report() -> dict[str, Any]:
    db_open = _load_db_open()
    st = _load_status_3058()
    assets = _load_backtest_assets()
    narratives = _load_narratives()
    delta_res = analyze_delta(db_open)
    mt5_res = analyze_mt5()
    mt5_enforce_cap = _load_mt5_enforce_cap()
    top_cands = rank_allocation_candidates(assets, narratives, delta_res, mt5_res, top_n=12, mt5_enforce_cap=mt5_enforce_cap)

    # Convert sets to sorted lists for JSON serialization
    delta_res["open_syms"] = sorted(delta_res["open_syms"])
    mt5_res["open_syms"] = sorted(mt5_res["open_syms"])

    alerts = list(delta_res["alerts"]) + list(mt5_res["alerts"])
    if not st:
        alerts.append("3058_STATUS_UNAVAILABLE")

    # Cross-venue duplicate factor visibility (e.g. MT5 XAUUSD + Delta XAUTUSD/PAXGUSD)
    cross_gold_delta = [p for p in delta_res.get("positions", []) if p.get("bucket") == "GOLD"]
    cross_gold_mt5 = [p for p in mt5_res.get("positions", []) if p.get("bucket") == "GOLD"]
    if cross_gold_delta and cross_gold_mt5:
        d_syms = [p["sym"] for p in cross_gold_delta]
        m_syms = [p["sym"] for p in cross_gold_mt5]
        d_mgn = sum(float(p.get("margin_usd") or 0.0) for p in cross_gold_delta)
        m_rsk = sum(float(p.get("open_sl_risk_usd") or 0.0) for p in cross_gold_mt5)
        alerts.append(f"CROSS_VENUE_GOLD:DELTA={d_syms}(m=${d_mgn:.2f})+MT5={m_syms}(slRisk=${m_rsk:.2f})")

    recs: list[str] = []
    if delta_res.get("twin_groups_open"):
        for tg, members in delta_res["twin_groups_open"].items():
            if len(members) > 1:
                m_sum = sum(p["margin_usd"] for p in delta_res["positions"] if p["sym"] in members)
                pct = (m_sum / delta_res["locked_margin_usd"] * 100.0) if delta_res["locked_margin_usd"] > 0 else 0.0
                recs.append(f"Consolidate duplicate Delta {tg} exposure ({', '.join(members)} = ${m_sum:.2f} / {pct:.1f}% of locked margin) on exit or operator trim to free capital for uncorrelated top-ranked setups.")
    if delta_res.get("avail_usd", 0.0) < DELTA_LOW_MARGIN_ALERT_USD:
        recs.append(f"Delta free margin is ${delta_res['avail_usd']:.2f} (< ${DELTA_LOW_MARGIN_ALERT_USD:.2f}). New entries wait until a position closes or stops recycle margin; do not raise risk caps blindly.")
    if mt5_res.get("headroom_usd", 0.0) < 0:
        cause = (
            f"bot risk (${mt5_res['open_risk_managed_usd']:.2f}, mt5_enforce_equity_cap override active)"
            if mt5_res['open_risk_manual_usd'] <= 0.01
            else f"bot (${mt5_res['open_risk_managed_usd']:.2f}) + manual magic=0 (${mt5_res['open_risk_manual_usd']:.2f})"
        )
        recs.append(f"MT5 open SL risk (${mt5_res['open_risk_total_usd']:.2f}) exceeds 1% equity cap (${mt5_res['cap_1pct_usd']:.2f}) due to {cause}. Manual magic=0 orders untouched.")
    elif mt5_res.get("headroom_usd", 0.0) >= MT5_MIN_RISK_USD:
        recs.append(f"MT5 has ${mt5_res['headroom_usd']:.2f} risk headroom inside 1% cap (${mt5_res['cap_1pct_usd']:.2f}); prioritize top-ranked ELIGIBLE setups.")
    if delta_res.get("risk_free_count", 0) > 0:
        recs.append(f"{delta_res['risk_free_count']} Delta position(s) have SL locked at/beyond breakeven (RISK_FREE) — zero residual SL risk, though margin remains tied until TP/trail exit.")
    if not recs:
        recs.append("Capital allocation within policy caps on both venues.")

    return {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "policy": {
            "delta_risk_inr_range": [DELTA_MIN_RISK_INR, DELTA_MAX_RISK_INR],
            "mt5_risk_usd_range": [MT5_MIN_RISK_USD, MT5_MAX_RISK_USD],
            "mt5_min_lot_hard_max_usd": MT5_MIN_LOT_MAX_RISK_USD,
            "mt5_equity_cap_pct": 1.0,
            "mt5_enforce_equity_cap": mt5_enforce_cap,
            "factor_twins": {k: list(v) for k, v in FACTOR_TWIN_GROUPS.items()},
        },
        "terminal_3058": {
            "ok": bool(st.get("ok")),
            "assets": f"{st.get('assets_live')}/{st.get('assets_total')}" if st else "DOWN",
            "delta_exec": st.get("delta_exec_enabled"),
            "mt5_exec": st.get("mt5_exec_enabled"),
            "ct_long_exec": bool((st.get("ct_long_status") or {}).get("live_enabled", False)) if st else None,
        },
        "delta": delta_res,
        "mt5": mt5_res,
        "top_allocation_candidates": top_cands,
        "alerts": alerts,
        "recommendations": recs,
    }


def print_text(rep: dict[str, Any]) -> None:
    d = rep["delta"]
    m = rep["mt5"]
    t = rep["terminal_3058"]
    print(f"STAGE E CAPITAL ALLOCATION AUDIT @ {rep['generated_at_utc']}")
    print(f"  3058={t['assets']} ok={t['ok']} delta_exec={t['delta_exec']} mt5_exec={t['mt5_exec']} ct_long={t['ct_long_exec']}")
    print(f"  DELTA: bal=${d['bal_usd']:.2f} locked=${d['locked_margin_usd']:.2f} ({d['util_pct']:.1f}%) avail=${d['avail_usd']:.2f} uPnL=${d['unrealized_pnl_usd']:+.2f} open_pos={len(d['positions'])} RF={d['risk_free_count']} open_ord={d['open_orders']}")
    if d["bucket_margin"]:
        print("    Buckets(margin):", ", ".join(f"{k}=${v:.2f}" for k, v in d["bucket_margin"].items()))
    for p in d["positions"]:
        print(f"    - {p['sym']:10s} {p['side']:5s} m=${p['margin_usd']:6.2f} ({p['margin_share_pct']:4.1f}%) uPnL=${p['upnl_usd']:+6.2f} RoM={p['rom_pct']:+6.1f}% [{p['lock_state']} maxR={p['max_r']:.2f}] {p['bucket']}")
    print(f"  MT5  : login={m['login']} eq=${m['equity']:.2f} cap1%=${m['cap_1pct_usd']:.2f} open_risk=${m['open_risk_total_usd']:.2f} (bot=${m['open_risk_managed_usd']:.2f}, manual=${m['open_risk_manual_usd']:.2f}) headroom=${m['headroom_usd']:+.2f} m_free=${m['free_margin']:.2f} trade_allowed={m['trade_allowed']}")
    for p in m["positions"]:
        print(f"    - {p['sym']:10s} {p['side']:5s} {p['lots']:5.2f} lots {p['source']:16s} slRisk=${p['open_sl_risk_usd']:5.2f} uPnL=${p['upnl_usd']:+6.2f} [{p['lock_state']}] {p['bucket']}")
    print("  TOP ALLOCATION CANDIDATES (OOS-ranked, 90d CoinGlass backtest estimate):")
    for c in rep["top_allocation_candidates"]:
        print(f"    - {c['sym']:6s} {c['narr']:5s} {c['bucket']:11s} eff={c['eff_score']:5.2f} mk={c['mk_tot_r']:+6.1f}R(PF {c['mk_pf']:.2f}) oos={c['oos_tot_r']:+6.1f}R(t={c['oos_t']:+.2f}) | D:{c['delta_state']} | M:{c['mt5_state']}")
    if rep["alerts"]:
        print("  ALERTS:", " | ".join(rep["alerts"]))
    print("  RECOMMENDATIONS:")
    for r in rep["recommendations"]:
        print(f"    * {r}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Read-only Stage E Capital & Fund Allocation Auditor")
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    args = ap.parse_args()
    rep = build_report()
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        print_text(rep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
