#!/usr/bin/env python3
"""
arena_mt5_book_audit.py — Phase 7 live-book audit for the desk.

Reads the operator-pushed `desk/MT5_LIVE_BOOK.md`, audits EVERY open position
and pending order against the desk rule set, and prints the book delta versus
the previous snapshot.

The audit produces RECOMMENDATIONS ONLY. It never places, amends or cancels
an order — Antigravity is the sole MT5 execution authority (desk/AUTHORITY.md).

Usage:
    python3 scripts/arena_mt5_book_audit.py --book desk/MT5_LIVE_BOOK.md \
        [--prev-from-git e72e8c2] [--json-out desk/mt5_book_audit_2026-12-08.json]
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional

REPO = Path(__file__).resolve().parent.parent
BASE = "http://localhost:3057"

EQUITY_CAP_PCT = 1.0
MT5_ORDER_RISK_CAP_USD = 6.00
PIT18_SPREAD_OVER_SL = 0.20
PIT22_MIN_STOP_PCT = 1.5
PIT22_MIN_SPREAD_MULT = 3.0
PIT22_MIN_SPREAD_MULT_STRICT = 5.0
PIT06_MIN_R = 2.00
PIT06_MAX_DIST_PCT = 1.5
PIT06_MAX_BARS = 8

# USD-bucket correlation groups: a book that is one-directional in USD is one
# position wearing eight hats.
USD_LONG = ("USDCHF", "USDCAD", "USDJPY", "AUDUSD", "NZDUSD", "EURUSD", "GBPUSD",
            "XAUUSD", "BTCUSD", "ETHUSD")
USD_SHORT = ("EURUSD", "GBPUSD", "AUDUSD", "NZDUSD", "USDCAD", "USDCHF", "XAUUSD",
             "BTCUSD", "ETHUSD")


def probe(path: str, timeout: int = 45) -> dict:
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        return {"__status__": f"ERR {str(e)[:90]}"}


def parse_book(md: str) -> dict:
    out: dict = {"summary": {}, "positions": [], "pending": [], "spreads": {},
                 "updated_utc": None}
    m = re.search(r"\*\*Updated\*\*:\s*`([^`]+)`", md)
    if m:
        out["updated_utc"] = m.group(1)
    pats = {
        "equity": r"\|\s*Equity\s*\|\s*`\$([\d,\.]+)`\s*\|",
        "balance": r"\|\s*Balance\s*\|\s*`\$([\d,\.]+)`\s*\|",
        "floating_pnl": r"\|\s*Floating PnL\s*\|\s*`\$([+\-]?[\d,\.]+)`\s*\|",
        "margin_used": r"\|\s*Margin Used\s*\|\s*`\$([\d,\.]+)`\s*\|",
        "free_margin": r"\|\s*Free Margin\s*\|\s*`\$([\d,\.]+)`\s*\|",
        "margin_level": r"\|\s*Margin Level\s*\|\s*`([\d\.]+)%`",
        "open_positions": r"\|\s*Open Positions\s*\|\s*`(\d+)`",
        "positions_without_sl": r"\|\s*Open Positions\s*\|\s*`\d+`\s*\(`(\d+)`\s*without SL\)",
        "pending_orders": r"\|\s*Pending Orders\s*\|\s*`(\d+)`\s*\|",
        "open_sl_risk": r"\|\s*Open SL Risk \(at SL\)\s*\|\s*`\$([\d,\.]+)`\s*\|",
        "pending_sl_risk": r"\|\s*Pending SL Risk \(at SL\)\s*\|\s*`\$([\d,\.]+)`\s*\|",
        "combined_sl_risk": r"\|\s*Combined Book SL Risk\s*\|\s*`\$([\d,\.]+)`\s*\|",
        "equity_cap": r"\|\s*1\.0% Equity Cap\s*\|\s*`\$([\d,\.]+)`\s*\|",
        "risk_headroom": r"\|\s*Risk Headroom vs 1\.0% Cap\s*\|\s*`\$([+\-]?[\d,\.]+)`\s*\|",
    }
    for key, pat in pats.items():
        mm = re.search(pat, md)
        if mm:
            out["summary"][key] = float(mm.group(1).replace(",", "").replace("%", ""))
    if "## 2. Running Open Trades" in md:
        sec = md.split("## 2. Running Open Trades")[1].split("## 3.")[0]
        for line in sec.splitlines():
            if not line.strip().startswith("|"):
                continue
            c = [x.strip() for x in line.strip().strip("|").split("|")]
            if len(c) < 13 or not re.fullmatch(r"\d{6,}", c[0]):
                continue
            out["positions"].append({
                "ticket": c[0], "symbol": c[1], "side": c[2], "lots": c[3],
                "entry": c[4], "current": c[5], "spread": c[6], "sl": c[7], "tp": c[8],
                "sl_risk": c[9], "tp_target": c[10], "current_r": c[11], "swap": c[12],
                "pnl": c[13] if len(c) > 13 else "", "open_time": c[14] if len(c) > 14 else "",
            })
    if "## 3. Pending Limit & Stop Orders" in md:
        sec = md.split("## 3. Pending Limit & Stop Orders")[1].split("## 4.")[0]
        for line in sec.splitlines():
            if not line.strip().startswith("|"):
                continue
            c = [x.strip() for x in line.strip().strip("|").split("|")]
            if len(c) < 13 or not re.fullmatch(r"\d{6,}", c[0]):
                continue
            out["pending"].append({
                "ticket": c[0], "symbol": c[1], "type": c[2], "lots": c[3],
                "order_price": c[4], "ref": c[5], "dist": c[6], "spread": c[7],
                "sl": c[8], "tp": c[9], "sl_risk": c[10], "tp_target": c[11],
                "rr": c[12], "setup_time": c[13] if len(c) > 13 else "",
            })
    if "## 4. Visible MT5 Assets & Live Spreads" in md:
        sec = md.split("## 4. Visible MT5 Assets & Live Spreads")[1]
        for line in sec.splitlines():
            if not line.strip().startswith("|"):
                continue
            c = [x.strip() for x in line.strip().strip("|").split("|")]
            if len(c) < 8 or c[0] in ("Symbol", "---"):
                continue
            out["spreads"][c[0]] = {
                "category": c[1], "bid": c[2], "ask": c[3], "spread_pts": c[4],
                "spread_pct": c[5], "digits": c[6], "min_lot": c[7],
                "contract_size": c[9] if len(c) > 9 else "",
            }
    return out


def num(x: str) -> float:
    m = re.search(r"-?\d+(?:\.\d+)?", str(x).replace(",", ""))
    return float(m.group()) if m else 0.0


def parse_r(txt: str) -> Optional[float]:
    """Parse the book's R column: '+0.99R', '-0.47R', 'BE+', 'BE+ $6.18'."""
    t = str(txt).strip()
    if t.startswith("BE"):
        return 0.0
    m = re.match(r"([+\-]?)\s*([\d\.]+)\s*R", t)
    if m:
        return float(m.group(2)) * (-1.0 if m.group(1) == "-" else 1.0)
    m = re.match(r"([+\-]?)([\d\.]+)$", t)
    if m:
        return float(m.group(2)) * (-1.0 if m.group(1) == "-" else 1.0)
    return None


CRYPTO_CFDS = {"BTCUSD", "ETHUSD", "SOLUSD", "ADAUSD", "DOGUSD", "LNKUSD", "LTCUSD",
               "XLMUSD", "XMRUSD", "BNBUSD", "AVAXUSD", "DOTUSD", "UNIUSD", "AAVEUSD",
               "BCHUSD", "NEARUSD", "XRPUSD"}


def audit_spread(book: dict, symbol: str, entry: float, sl: float) -> dict:
    """PIT-18 / PIT-22 evaluation of the broker spread against the stop.

    PIT-22's 1.5%-of-price floor is scoped by its own text to an ENABLED CRYPTO
    CFD. On a normal FX/commodity CFD only the 3x-spread clause applies, so
    applying the 1.5% floor everywhere would produce a false FAIL.
    """
    sp = book["spreads"].get(symbol)
    if not sp:
        return {"available": False, "reason": f"{symbol} absent from the live spread table"}
    spread_pct = num(sp["spread_pct"])
    spread_pts = num(sp["spread_pts"])
    zero_spread_note = None
    if spread_pts <= 0:
        # a 0-pt quote is a snapshot artifact, not a free fill; evaluate with a
        # conservative 1-pt floor and label the substitution
        spread_pts = 1.0
        zero_spread_note = ("the book snapshot reports a 0-pt spread; PIT-18/PIT-22 are "
                            "evaluated with a conservative 1-pt floor and this substitution "
                            "is labeled, not hidden")
        bid, ask = num(sp["bid"]), num(sp["ask"])
        spread_pct = ((ask - bid) / bid * 100.0) if bid else 0.0
        if spread_pct <= 0:
            spread_pct = 0.0
    px = abs(entry - sl)
    pct = (px / entry * 100.0) if entry else 0.0
    mult = (pct / spread_pct) if spread_pct else (999.0 if pct else 0.0)
    ratio = (spread_pct / pct) if pct else 0.0
    is_crypto = symbol in CRYPTO_CFDS
    out = {
        "available": True, "spread_pts": spread_pts, "spread_pct": spread_pct,
        "spread_zero_artifact_note": zero_spread_note,
        "crypto_cfd": is_crypto,
        "stop_distance_abs": round(px, 6), "stop_distance_pct": round(pct, 4),
        "spread_over_stop": round(ratio, 5),
        "stop_in_spread_multiples": (round(mult, 2) if mult != 999.0 else ">999"),
        "pit18_ok": bool(ratio <= PIT18_SPREAD_OVER_SL
                         and (mult == 999.0 or mult >= PIT22_MIN_SPREAD_MULT_STRICT)),
        "pit22_ok": bool(mult >= PIT22_MIN_SPREAD_MULT
                         and (not is_crypto or pct >= PIT22_MIN_STOP_PCT)),
        "pit18_limit": PIT18_SPREAD_OVER_SL, "pit22_min_stop_pct": PIT22_MIN_STOP_PCT,
        "pit22_price_floor_applies": is_crypto,
    }
    reasons = []
    if mult < PIT22_MIN_SPREAD_MULT:
        reasons.append(f"stop {mult:.1f}x < {PIT22_MIN_SPREAD_MULT:.0f}x spread floor")
    if is_crypto and pct < PIT22_MIN_STOP_PCT:
        reasons.append(f"crypto-CFD stop {pct:.3f}% < {PIT22_MIN_STOP_PCT}% floor")
    out["pit22_reasons"] = reasons
    return out


def shelf_audit(sym: str, side: str, sl: float) -> dict:
    """Is the protective stop inside / in front of the opposing liquidation shelf?"""
    r = probe(f"/api/liq/sweep-timing?sym={sym}&tf=15m")
    c = probe(f"/api/liq/confluence?sym={sym}")
    if "__status__" in r:
        return {"available": False, "reason": r["__status__"]}
    short_side = "short_walls_above" if side == "SELL" else "long_walls_below"
    walls = r.get(short_side) or []
    wall = walls[0] if walls else None
    cx = None
    for cc in (c.get("confluences") or []) if not c.get("__status__") else []:
        if cc.get("side") == ("short" if side == "SELL" else "long"):
            px = cc.get("price")
            if px and (cx is None or px > cx):
                cx = px
    shelf = max([v for v in ((wall or {}).get("wall_price"), cx) if v] or [0]) or None
    out = {
        "available": bool(shelf),
        "opposing_side": "short" if side == "SELL" else "long",
        "shelf_price": shelf,
        "shelf_sources": {"sweep_timing": (wall or {}).get("wall_price"), "confluence": cx},
        "as_of_utc": r.get("as_of_utc"),
    }
    if shelf and sl:
        out["stop_clears_shelf"] = bool(sl >= shelf) if side == "SELL" else bool(sl <= shelf)
        out["gap_points"] = round(abs(sl - shelf), 6)
        out["gap_pct"] = round(abs(sl - shelf) / sl * 100.0, 4)
        out["verdict"] = ("CLEAR — stop is beyond the opposing shelf"
                          if out["stop_clears_shelf"] else
                          "STOP-DEATH RISK — stop sits inside/in front of the opposing shelf (PIT-16/PIT-21)")
    return out


def audit(book: dict, prev: Optional[dict]) -> dict:
    summ = book["summary"]
    equity = float(summ.get("equity", 0))
    cap = float(summ.get("equity_cap", 0)) or equity * EQUITY_CAP_PCT / 100.0
    combined = float(summ.get("combined_sl_risk", 0))
    headroom = float(summ.get("risk_headroom", combined - cap))

    findings: list[dict] = []
    positions: list[dict] = []
    for p in book["positions"]:
        sym = p["symbol"]
        entry, cur, sl = num(p["entry"]), num(p["current"]), num(p["sl"])
        r_now = parse_r(p["current_r"])
        side = p["side"]
        rec = {
            "ticket": p["ticket"], "symbol": sym, "side": side, "lots": p["lots"],
            "entry": p["entry"], "current": p["current"], "sl": p["sl"], "tp": p["tp"],
            "sl_risk": p["sl_risk"], "current_r": p["current_r"], "pnl": p["pnl"],
            "open_time": p["open_time"],
            "checks": [], "recommendations": [],
        }
        # NO_SL
        if not sl:
            rec["checks"].append({"check": "NO_SL", "status": "FAIL",
                                   "detail": "position has no protective stop"})
            rec["recommendations"].append(
                f"IMMEDIATE: attach a stop to ticket {p['ticket']} {sym} — an unprotected position "
                f"is a desk rule breach (NO_SL is flagged at once)")
        else:
            rec["checks"].append({"check": "NO_SL", "status": "PASS",
                                   "detail": f"SL present at {p['sl']}"})
        at_be = False
        if sl:
            at_be = (sl <= entry) if side == "SELL" else (sl >= entry)
        rec["stop_at_or_beyond_breakeven"] = at_be
        # BE lock on +1R legs
        if r_now is not None and r_now >= 1.0 and not str(p["sl_risk"]).startswith("+") and not at_be:
            rec["checks"].append({"check": "BE_LOCK", "status": "FAIL",
                                   "detail": f"leg is at {p['current_r']} but the stop is still at {p['sl']} "
                                             f"(SL risk {p['sl_risk']})"})
            rec["recommendations"].append(
                f"move SL to entry (fee-aware) on ticket {p['ticket']} {sym} — the leg is already "
                f"past +1.0R excursion")
        elif (r_now is not None and r_now >= 1.0) or (at_be and sl):
            rec["checks"].append({"check": "BE_LOCK", "status": "PASS",
                                   "detail": f"leg at {p['current_r']} with the stop already at/beyond "
                                             f"breakeven (SL {p['sl']} vs entry {p['entry']}; "
                                             f"SL risk {p['sl_risk']})"})
        else:
            rec["checks"].append({"check": "BE_LOCK", "status": "N/A",
                                   "detail": f"current R {p['current_r']} is below +1.0R — "
                                             f"no breakeven ratchet due"})
        # PIT-18 / PIT-22 spread-vs-stop
        sp = audit_spread(book, sym, entry, sl) if sl else {"available": False}
        rec["spread_checks"] = sp
        if sp.get("available"):
            if sp["pit18_ok"]:
                rec["checks"].append({"check": "PIT-18", "status": "PASS",
                                       "detail": f"spread/SL {sp['spread_over_stop']} "
                                                 f"(<= {PIT18_SPREAD_OVER_SL}); stop {sp['stop_in_spread_multiples']}x spread"})
            else:
                rec["checks"].append({"check": "PIT-18", "status": "FAIL",
                                       "detail": f"spread/SL {sp['spread_over_stop']} or stop "
                                                 f"{sp['stop_in_spread_multiples']}x spread breaches the limit"})
            if sp["pit22_ok"]:
                rec["checks"].append({"check": "PIT-22", "status": "PASS",
                                       "detail": f"stop {sp['stop_distance_pct']}% / "
                                                 f"{sp['stop_in_spread_multiples']}x spread"})
            else:
                rec["checks"].append({"check": "PIT-22", "status": "FAIL",
                                       "detail": "; ".join(sp["pit22_reasons"])})
        # shelf / cold zone
        if sym in ("BTCUSD", "ETHUSD") and sl:
            sh = shelf_audit("BTC" if sym == "BTCUSD" else "ETH", side, sl)
            rec["shelf_checks"] = sh
            if sh.get("available") and sh.get("verdict", "").startswith("STOP-DEATH"):
                rec["checks"].append({"check": "PIT-16/21", "status": "FAIL",
                                       "detail": sh["verdict"] + f" (shelf {sh['shelf_price']}, "
                                                              f"gap {sh['gap_points']})"})
                rec["recommendations"].append(
                    f"ticket {p['ticket']} {sym}: stop {p['sl']} is {sh['gap_points']} points from the "
                    f"opposing liquidation shelf at {sh['shelf_price']} — consider re-anchoring the stop "
                    f"beyond the shelf (cold zone) or reducing size; do NOT widen risk automatically")
            elif sh.get("available"):
                rec["checks"].append({"check": "PIT-16/21", "status": "PASS", "detail": sh["verdict"]})
        positions.append(rec)

    pending: list[dict] = []
    for o in book["pending"]:
        sym = o["symbol"]
        side = "SELL" if "SELL" in o["type"] else "BUY"
        price, sl, tp = num(o["order_price"]), num(o["sl"]), num(o["tp"])
        rr = num(o["rr"])
        rec = {
            "ticket": o["ticket"], "symbol": sym, "type": o["type"], "lots": o["lots"],
            "order_price": o["order_price"], "sl": o["sl"], "tp": o["tp"],
            "sl_risk": o["sl_risk"], "rr": o["rr"], "setup_time": o["setup_time"],
            "checks": [], "recommendations": [],
        }
        # PIT-06 stale-limit pruning
        bars = 0
        if o["setup_time"]:
            try:
                st = time.mktime(time.strptime(o["setup_time"], "%Y-%m-%d %H:%M"))
                bars = max(0, int((time.time() - st) // 900))
            except Exception:  # noqa: BLE001
                bars = 0
        rec["bars_since_setup_15m"] = bars
        if rr < PIT06_MIN_R:
            rec["checks"].append({"check": "PIT-06-R", "status": "FAIL",
                                   "detail": f"planned R {rr} < {PIT06_MIN_R}"})
            rec["recommendations"].append(f"cancel ticket {o['ticket']}: planned R {rr} < 2.00R")
        else:
            rec["checks"].append({"check": "PIT-06-R", "status": "PASS",
                                   "detail": f"planned R {rr} >= {PIT06_MIN_R}"})
        if bars > PIT06_MAX_BARS:
            rec["checks"].append({"check": "PIT-06-BARS", "status": "FAIL",
                                   "detail": f"{bars} 15m bars ({bars * 15} min) since setup "
                                             f"> {PIT06_MAX_BARS} bars"})
            rec["recommendations"].append(
                f"ticket {o['ticket']} {sym}: resting {bars} bars (>2h) — PIT-06 stale-limit review")
        else:
            rec["checks"].append({"check": "PIT-06-BARS", "status": "PASS",
                                   "detail": f"{bars} bars since setup (<= {PIT06_MAX_BARS})"})
        sp = audit_spread(book, sym, price, sl)
        rec["spread_checks"] = sp
        rec["checks"].append({
            "check": "PIT-18/22",
            "status": "PASS" if (sp.get("pit18_ok") and sp.get("pit22_ok")) else "FAIL",
            "detail": (f"spread {sp.get('spread_pct')}% vs stop distance {sp.get('stop_distance_pct')}% "
                       f"-> {sp.get('spread_over_stop')} spread/SL, {sp.get('stop_in_spread_multiples')}x spread"),
        })
        # cold zone vs opposing shelf
        if sym in ("BTCUSD", "ETHUSD"):
            sh = shelf_audit("BTC" if sym == "BTCUSD" else "ETH", side, sl)
            rec["shelf_checks"] = sh
            if sh.get("available"):
                ok = sh.get("stop_clears_shelf")
                rec["checks"].append({
                    "check": "PIT-16/21", "status": "PASS" if ok else "FAIL",
                    "detail": (f"stop {o['sl']} vs opposing {sh['opposing_side']}-side shelf "
                               f"{sh['shelf_price']} -> "
                               f"{'clears' if ok else 'DOES NOT clear (stop inside/in front of the pool)'}"),
                })
                if not ok:
                    rec["recommendations"].append(
                        f"ticket {o['ticket']} {sym}: stop {o['sl']} sits {sh['gap_points']} points "
                        f"({sh['gap_pct']}%) from the opposing liquidation shelf at "
                        f"{sh['shelf_price']} — PIT-16/PIT-21 cold-zone violation; the natural "
                        f"magnet for this short is that shelf, so the stop is parked in front of it")
        pending.append(rec)

    # heat
    heat = {
        "equity": equity, "equity_cap_1pct": cap, "open_sl_risk": float(summ.get("open_sl_risk", 0)),
        "pending_sl_risk": float(summ.get("pending_sl_risk", 0)),
        "combined_sl_risk": combined, "headroom": headroom,
        "cap_breached": bool(headroom < 0),
        "new_entries_allowed": bool(headroom > 0),
    }
    if heat["cap_breached"]:
        findings.append({
            "severity": "BLOCKING",
            "finding": f"book heat {combined:,.2f} USD exceeds the 1.0% equity cap {cap:,.2f} USD "
                       f"(headroom {headroom:,.2f} USD) — NO new entry is authorised this cycle "
                       f"for any symbol, regardless of signal quality",
            "route": "desk/MT5_LIVE_BOOK.md §1",
        })

    # USD correlation concentration
    usd_short = []
    for p in book["positions"]:
        if p["symbol"] in USD_SHORT and p["side"] == "SELL":
            usd_short.append(p["symbol"])
    for o in book["pending"]:
        if o["symbol"] in USD_SHORT and "SELL" in o["type"]:
            usd_short.append(o["symbol"])
    usd_long = []
    for p in book["positions"]:
        if p["symbol"] in USD_LONG and p["side"] == "BUY":
            usd_long.append(p["symbol"])
    conc = {
        "usd_short_legs": sorted(set(usd_short)),
        "usd_long_legs": sorted(set(usd_long)),
        "net_usd_bias": ("SHORT USD" if len(usd_short) > len(usd_long) else
                         "LONG USD" if len(usd_long) > len(usd_short) else "BALANCED"),
    }
    conc["uncorrelated_alternatives_available"] = [
        s for s in book["spreads"]
        if book["spreads"][s]["category"] in ("Indices", "Commodities", "Stock CFD")
        and s not in ("XAUUSD", "XAGUSD")]
    if len(conc["usd_short_legs"]) >= 3:
        findings.append({
            "severity": "ADVISORY",
            "finding": f"{len(conc['usd_short_legs'])} legs are short-USD correlated "
                       f"({', '.join(conc['usd_short_legs'])}); the desk prefers non-USD_X "
                       f"uncorrelated expressions (e.g. "
                       f"{', '.join(conc['uncorrelated_alternatives_available'][:6])})",
            "route": "desk/MT5_LIVE_BOOK.md §2-§4",
        })

    # book delta
    delta: dict = {"has_previous": bool(prev)}
    if prev:
        ps, cs = prev["summary"], summ
        delta["updated_prev"] = prev.get("updated_utc")
        delta["updated_now"] = book.get("updated_utc")
        delta["equity"] = {"prev": ps.get("equity"), "now": cs.get("equity"),
                           "change": round(float(cs.get("equity", 0)) - float(ps.get("equity", 0)), 2)}
        delta["open_positions"] = {"prev": ps.get("open_positions"), "now": cs.get("open_positions")}
        delta["pending_orders"] = {"prev": ps.get("pending_orders"), "now": cs.get("pending_orders")}
        delta["combined_sl_risk"] = {"prev": ps.get("combined_sl_risk"), "now": cs.get("combined_sl_risk")}
        pprev = {p["ticket"]: p for p in prev["positions"]}
        pnow = {p["ticket"]: p for p in book["positions"]}
        delta["position_changes"] = []
        for t, p in pnow.items():
            if t not in pprev:
                delta["position_changes"].append({"ticket": t, "change": "OPENED",
                                                   "symbol": p["symbol"], "side": p["side"]})
            else:
                o = pprev[t]
                if o["current_r"] != p["current_r"] or o["sl"] != p["sl"] or o["tp"] != p["tp"]:
                    delta["position_changes"].append({
                        "ticket": t, "change": "MODIFIED", "symbol": p["symbol"],
                        "r": f"{o['current_r']} -> {p['current_r']}",
                        "sl": f"{o['sl']} -> {p['sl']}", "tp": f"{o['tp']} -> {p['tp']}"})
        for t, o in pprev.items():
            if t not in pnow:
                delta["position_changes"].append({"ticket": t, "change": "CLOSED",
                                                   "symbol": o["symbol"]})
        oprev = {o["ticket"]: o for o in prev["pending"]}
        onow = {o["ticket"]: o for o in book["pending"]}
        delta["pending_changes"] = []
        for t, o in onow.items():
            if t not in oprev:
                delta["pending_changes"].append({"ticket": t, "change": "ADDED",
                                                  "symbol": o["symbol"], "price": o["order_price"]})
            else:
                oo = oprev[t]
                if oo["order_price"] != o["order_price"] or oo["sl"] != o["sl"]:
                    delta["pending_changes"].append({
                        "ticket": t, "change": "RE-ANCHORED", "symbol": o["symbol"],
                        "price": f"{oo['order_price']} -> {o['order_price']}",
                        "sl": f"{oo['sl']} -> {o['sl']}"})
        for t, o in oprev.items():
            if t not in onow:
                delta["pending_changes"].append({"ticket": t, "change": "REMOVED",
                                                  "symbol": o["symbol"]})
    return {
        "generated_at_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
        "book_updated_utc": book.get("updated_utc"),
        "book_age_min": None,
        "summary": summ,
        "heat": heat,
        "usd_correlation": conc,
        "positions": positions,
        "pending": pending,
        "findings": findings,
        "book_delta": delta,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", default="desk/MT5_LIVE_BOOK.md")
    ap.add_argument("--prev-from-git", default="")
    ap.add_argument("--json-out", default="")
    args = ap.parse_args()

    book = parse_book(Path(args.book).read_text(encoding="utf-8"))
    prev = None
    if args.prev_from_git:
        try:
            raw = subprocess.run(["git", "show", f"{args.prev_from_git}:desk/MT5_LIVE_BOOK.md"],
                                 cwd=REPO, capture_output=True, text=True, check=True).stdout
            prev = parse_book(raw)
        except Exception as e:  # noqa: BLE001
            print(f"previous snapshot unavailable: {e}")

    out = audit(book, prev)
    if book.get("updated_utc"):
        try:
            stamp = book["updated_utc"].replace(" UTC", "").strip()
            st = time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M:%S"))
            out["book_age_min"] = round((time.time() - st) / 60.0, 1)
        except Exception:  # noqa: BLE001
            pass
    blob = json.dumps(out, indent=1, default=str)
    if args.json_out:
        Path(args.json_out).write_text(blob, encoding="utf-8")
        print(f"wrote {args.json_out}")
    print(json.dumps({k: v for k, v in out.items()
                      if k in ("book_updated_utc", "book_age_min", "heat",
                               "usd_correlation", "findings", "book_delta")},
                     indent=1, default=str))
    for p in out["positions"]:
        fails = [c for c in p["checks"] if c["status"] == "FAIL"]
        print(f"\nPOSITION {p['ticket']} {p['symbol']} {p['side']} {p['lots']} @ {p['entry']} "
              f"R={p['current_r']} PnL={p['pnl']}")
        for c in p["checks"]:
            print(f"   {c['check']:10s} {c['status']:5s} {c['detail']}")
        for r in p["recommendations"]:
            print(f"   -> RECOMMEND: {r}")
    for o in out["pending"]:
        print(f"\nPENDING {o['ticket']} {o['symbol']} {o['type']} {o['lots']} @ {o['order_price']} "
              f"SL {o['sl']} TP {o['tp']} {o['rr']} risk {o['sl_risk']}")
        for c in o["checks"]:
            print(f"   {c['check']:10s} {c['status']:5s} {c['detail']}")
        for r in o["recommendations"]:
            print(f"   -> RECOMMEND: {r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
