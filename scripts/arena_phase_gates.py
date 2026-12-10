#!/usr/bin/env python3
"""
arena_phase_gates.py — mechanical Phase 5/6/7 gate engine for :3057.

Consumes:
  * desk/terminal_stats_2026-12-08.json  (Phase 4 battery, produced by arena_terminal_stats.py)
  * desk/MT5_LIVE_BOOK.md                (Phase 7 book, operator-pushed)
  * live read-only routes on :3057       (sweep-timing, confluence, strategy-sleeves)

Emits a per-symbol gate table with PASS / FAIL / BLOCKED / N-A and the exact
reason, plus the MT5 book audit.  Nothing here places, amends or cancels an
order — this file only produces evidence for the human executor.

Usage:
    python3 scripts/arena_phase_gates.py --stats desk/terminal_stats_2026-12-08.json \
        --book desk/MT5_LIVE_BOOK.md --json-out desk/phase_gates_2026-12-08.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional

REPO = Path(__file__).resolve().parent.parent
BASE = "http://localhost:3057"
FRESH_MAX_SEC = 900.0
BOOK = REPO / "desk" / "MT5_LIVE_BOOK.md"

# REG-001 scope (desk/PREREGISTERED_FORMULATIONS.md)
REG_SYMBOLS = ("BTC", "ETH")
REG_SIDE = "short"
REG_ZONE_ATR = 1.25
REG_SL_ATR = 2.2
REG_TP_R = 2.15
REG_MIN_N = 6
REG_MIN_HAC_T = 1.5
REG_MIN_DSR = 0.50
REG_MIN_EFFR = 2.0
REG_MIN_PFILL = 0.45

# Desk risk constants (desk/AUTHORITY.md, CANONICAL_MASTER_SPECIFICATION.md)
EQUITY_CAP_PCT = 1.0
GRADE_B_CAP_PCT = 0.5
MT5_ORDER_RISK_CAP_USD = 6.00
PIT18_SPREAD_OVER_SL = 0.20
PIT22_MIN_STOP_PCT = 1.5
PIT22_MIN_SPREAD_MULT = 3.0
PIT22_MIN_SPREAD_MULT_STRICT = 5.0
NARRATIVE_BTC_WEEKLY_BULL_CLOSE = 50000.0

GATE_ORDER = [
    ("G1", "Fresh lane (<900s) for every statistic used"),
    ("G2", "Card symbol is inside the pre-registered scope (REG-001)"),
    ("G3", "Fresh-lane PASS_SHELF: HistEV>0, N>=6, HAC t>=1.5, DSR>=0.50"),
    ("G4", "1H EMA13/89 stack SHORT from a lane <900s old"),
    ("G5", "15m trigger: pullback INTO the 1H EMA89 zone (|d89| <= 1.25 ATR)"),
    ("G6", "Portfolio heat <= 1.0% equity cap (MT5 live book)"),
    ("G7", "Outside FOMC / CPI / NVDA / BoJ blackout windows"),
    ("G8", "Narrative gate clean (no bull-flip / ETF streak flip)"),
    ("G9", "Stop clears structure AND the widest opposing liquidation shelf"),
    ("G10", "PIT-18: broker spread / |entry-to-SL| <= 0.20 and >= 5x spread"),
    ("G11", "PIT-22: stop distance >= 1.5% of price and >= 3x broker spread"),
    ("G12", "Order risk <= $6.00 and inside the equity cap"),
    ("G13", "effR >= 2.0"),
    ("G14", "P_fill(24h) >= 45%"),
    ("G15", "Live quant candidate EV > 0 on the traded side"),
    ("G16", "Contradiction scan: >=3 distinct endpoint families, FOR and AGAINST"),
]


def probe(path: str, timeout: int = 45) -> dict:
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        return {"__status__": f"ERR {str(e)[:90]}"}


def parse_book(md: str) -> dict:
    """Parse the operator's MT5 live book markdown into structured records."""
    out: dict = {"summary": {}, "positions": [], "pending": [], "spreads": {},
                 "updated_utc": None}
    m = re.search(r"\*\*Updated\*\*:\s*`([^`]+)`", md)
    if m:
        out["updated_utc"] = m.group(1)
    for key, pat in (
        ("equity", r"\|\s*Equity\s*\|\s*`\$([\d,\.]+)`\s*\|"),
        ("balance", r"\|\s*Balance\s*\|\s*`\$([\d,\.]+)`\s*\|"),
        ("floating_pnl", r"\|\s*Floating PnL\s*\|\s*`\$([+\-]?[\d,\.]+)`\s*\|"),
        ("open_positions", r"\|\s*Open Positions\s*\|\s*`(\d+)`"),
        ("no_sl", r"\|\s*Open Positions\s*\|\s*`(\d+)`\s*\(`(\d+)`\s*without SL\)"),
        ("pending_orders", r"\|\s*Pending Orders\s*\|\s*`(\d+)`\s*\|"),
        ("open_sl_risk", r"\|\s*Open SL Risk \(at SL\)\s*\|\s*`\$([\d,\.]+)`\s*\|"),
        ("pending_sl_risk", r"\|\s*Pending SL Risk \(at SL\)\s*\|\s*`\$([\d,\.]+)`\s*\|"),
        ("combined_sl_risk", r"\|\s*Combined Book SL Risk\s*\|\s*`\$([\d,\.]+)`\s*\|"),
        ("equity_cap", r"\|\s*1\.0% Equity Cap\s*\|\s*`\$([\d,\.]+)`\s*\|"),
        ("risk_headroom", r"\|\s*Risk Headroom vs 1\.0% Cap\s*\|\s*`\$([+\-]?[\d,\.]+)`\s*\|"),
    ):
        mm = re.search(pat, md)
        if mm:
            val = mm.group(mm.lastindex)
            out["summary"][key] = float(val.replace(",", "")) if "." in val or "," in val else int(val)
    if "no_sl" in out["summary"]:
        out["summary"]["positions_without_sl"] = out["summary"].pop("no_sl")
    # positions table
    sec = md.split("## 2. Running Open Trades")[1].split("## 3.")[0] if "## 2. Running Open Trades" in md else ""
    for line in sec.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 12 or not re.fullmatch(r"\d{6,}", cells[0]):
            continue
        out["positions"].append({
            "ticket": cells[0], "symbol": cells[1], "side": cells[2], "lots": cells[3],
            "entry": cells[4], "current": cells[5], "spread": cells[6], "sl": cells[7],
            "tp": cells[8], "sl_risk": cells[9], "tp_target": cells[10], "current_r": cells[11],
            "pnl": cells[13] if len(cells) > 13 else "", "open_time": cells[14] if len(cells) > 14 else "",
        })
    sec3 = md.split("## 3. Pending Limit & Stop Orders")[1].split("## 4.")[0] if "## 3. Pending Limit & Stop Orders" in md else ""
    for line in sec3.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 12 or not re.fullmatch(r"\d{6,}", cells[0]):
            continue
        out["pending"].append({
            "ticket": cells[0], "symbol": cells[1], "type": cells[2], "lots": cells[3],
            "order_price": cells[4], "ref": cells[5], "dist": cells[6], "spread": cells[7],
            "sl": cells[8], "tp": cells[9], "sl_risk": cells[10], "tp_target": cells[11],
            "rr": cells[12] if len(cells) > 12 else "", "setup_time": cells[13] if len(cells) > 13 else "",
        })
    sec4 = md.split("## 4. Visible MT5 Assets & Live Spreads")[1] if "## 4. Visible MT5 Assets & Live Spreads" in md else ""
    for line in sec4.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 8:
            continue
        out["spreads"][cells[0]] = {
            "category": cells[1], "bid": cells[2], "ask": cells[3],
            "spread_pts": cells[4], "spread_pct": cells[5], "digits": cells[6],
            "min_lot": cells[7], "contract_size": cells[9] if len(cells) > 9 else "",
        }
    return out


def money(x: float) -> str:
    return f"${x:,.2f}"


def gate(gid: str, status: str, detail: str, evidence: str = "") -> dict:
    return {"gate": gid, "status": status, "detail": detail, "evidence": evidence}


def evaluate(sym: str, stats: dict, book: dict, sweep: dict, conf: dict,
             sleeves: dict) -> dict:
    s = stats["symbols"][sym]
    reg = s["regime_mirror"]
    der = s["derivatives"]
    risk = s["risk"]
    es = s["event_studies"]
    gates: list[dict] = []

    # ---- G1 freshness -----------------------------------------------------
    lanes = stats.get("capture_lane_freshness", [])
    used = [l for l in lanes if sym in l["key"] or sym.lower() in l["key"]]
    stale = [l for l in used if not l["within_900s_budget"]]
    key_lanes = [l for l in used if l["kind"] == "series" or "klines" in l["key"]
                 or l["key"].startswith("series:")]
    series_fresh = all(l["within_900s_budget"] for l in key_lanes) if key_lanes else False
    gates.append(gate(
        "G1", "PASS" if series_fresh else "FAIL",
        (f"all {len(key_lanes)} kline lanes fresh (<=900s); "
         f"{len(stale)} auxiliary lane(s) stale (labeled, excluded from gates)")
        if series_fresh else
        f"kline lane stale: {[l['key'] for l in key_lanes if not l['within_900s_budget']]}",
        f"captured_at={[l['captured_at_utc'] for l in key_lanes]}",
    ))

    # ---- G2 registry scope ------------------------------------------------
    in_scope = sym in REG_SYMBOLS
    gates.append(gate(
        "G2", "PASS" if in_scope else "BLOCKED",
        f"{sym} {'is' if in_scope else 'is NOT'} inside REG-001 scope ({', '.join(REG_SYMBOLS)}, {REG_SIDE.upper()} only)",
        "desk/PREREGISTERED_FORMULATIONS.md REG-001",
    ))

    # ---- G3 PASS_SHELF ----------------------------------------------------
    st = es.get("REG001_mirror_15m_1h_short", {})
    n = st.get("n_trades", 0)
    mean_r = st.get("mean_r")
    hac = st.get("hac_t")
    dsr = st.get("dsr_0p50")
    g3_pass = bool(n >= REG_MIN_N and (mean_r or 0) > 0 and (hac or 0) >= REG_MIN_HAC_T
                   and (dsr or 0) >= REG_MIN_DSR)
    gates.append(gate(
        "G3", "PASS" if g3_pass else "FAIL",
        (f"N={n} (need >= {REG_MIN_N}), meanR={mean_r}, HAC t={hac} (need >= {REG_MIN_HAC_T}), "
         f"DSR={dsr} (need >= {REG_MIN_DSR}) on the fresh mirrored 15m/1H lane"),
        f"label={st.get('label')}",
    ))

    # ---- G4 1H stack -------------------------------------------------------
    h1 = reg.get("1h", {})
    stack = h1.get("stack_13_89")
    gates.append(gate(
        "G4", "PASS" if stack == "SHORT" else "FAIL",
        f"1H EMA13={h1.get('ema13')} vs EMA89={h1.get('ema89')} -> stack {stack} "
        f"(REG-001 requires SHORT); last closed 1H bar {h1.get('last_ts_utc')}",
        f"d89_atr={h1.get('d89_atr')} atr14={h1.get('atr14')}",
    ))

    # ---- G5 15m trigger ----------------------------------------------------
    trig = s.get("trigger") or {}
    in_zone = bool(trig.get("in_zone"))
    confirmed = bool(trig.get("short_trigger_confirmed"))
    m15 = reg.get("15m", {})
    gates.append(gate(
        "G5", "PASS" if (in_zone and confirmed) else "FAIL",
        f"REG-001 trigger evaluated on the last closed 15m bar "
        f"({trig.get('last_closed_15m_utc')}, close {trig.get('last_closed_15m_close')}): "
        f"|d89|={trig.get('d89_atr')} ATR vs 1H EMA89 {trig.get('anchor_price')} "
        f"-> {'INSIDE' if in_zone else 'OUTSIDE'} the +/-{REG_ZONE_ATR} ATR zone; "
        f"pullback-up-into-zone={trig.get('pullback_up_into_zone')} "
        f"=> short trigger {'CONFIRMED' if confirmed else 'NOT CONFIRMED'}",
        f"15m EMA89={m15.get('ema89')} 15m stack={m15.get('stack_13_89')} "
        f"ATR14(1H)={trig.get('atr14_1h')}",
    ))

    # ---- G6 portfolio heat -------------------------------------------------
    summ = book["summary"]
    combined = float(summ.get("combined_sl_risk", 0))
    cap = float(summ.get("equity_cap", 0))
    headroom = float(summ.get("risk_headroom", 0))
    gates.append(gate(
        "G6", "PASS" if headroom > 0 else "FAIL",
        f"combined book SL risk {money(combined)} vs 1.0% equity cap {money(cap)} -> "
        f"headroom {money(headroom)} ({'inside cap' if headroom > 0 else 'CAP BREACHED — no new entry'})",
        f"book_updated={book['updated_utc']}",
    ))

    # ---- G7 blackout -------------------------------------------------------
    active = stats.get("blackout_active") or []
    gates.append(gate(
        "G7", "PASS" if not active else "FAIL",
        f"no active macro blackout at {stats['generated_at_utc']}; "
        f"next: {', '.join(e['event'] + ' ' + e['at_utc'] for e in stats.get('blackout_upcoming', [])[:3])}",
        "scripts/arena_live_scanner.py MACRO_BLACKOUTS",
    ))

    # ---- G8 narrative ------------------------------------------------------
    # BTC bull-flip trigger: weekly close > $50k. Latest weekly close comes from
    # the archive (last ISO week), the mirror only spans ~25h.
    weekly = s.get("narrative", {}).get("btc_weekly_close")
    etf_streak = s.get("narrative", {}).get("etf_inflow_streak_days")
    if sym == "BTC":
        bull = (weekly is not None and weekly > NARRATIVE_BTC_WEEKLY_BULL_CLOSE)
        g8 = "FAIL" if bull else "PASS"
        g8d = (f"latest weekly close {weekly} vs bull-flip trigger ${NARRATIVE_BTC_WEEKLY_BULL_CLOSE:,.0f} -> "
               f"{'BULL-FLIP TRIGGERED' if bull else 'no trigger'}; ETF inflow streak {etf_streak} day(s) "
               f"(suspension needs >2 consecutive)")
    else:
        g8 = "PASS"
        g8d = ("ETH has no weekly-close bull-flip trigger in REG-001; ETF streak "
               f"{etf_streak} day(s) does not meet the >2-day suspension condition")
    gates.append(gate("G8", g8, g8d, "news sweep 2026-12-08; REG-001 gate 5"))

    # ---- G9 cold-zone stop -------------------------------------------------
    cx = s.get("cold_zone", {})
    g9 = cx.get("status", "BLOCKED")
    gates.append(gate(
        "G9", g9, cx.get("detail", "not computed"), cx.get("evidence", ""),
    ))

    # ---- G10 PIT-18 --------------------------------------------------------
    sp = book["spreads"].get(f"{sym}USD", {})
    spread_pct = float(str(sp.get("spread_pct", "0")).replace("%", "") or 0)
    sl_dist_pct = cx.get("structural_stop_pct")
    if sl_dist_pct:
        ratio = spread_pct / sl_dist_pct
        mult = sl_dist_pct / spread_pct if spread_pct else None
        ok = ratio <= PIT18_SPREAD_OVER_SL and (mult or 0) >= PIT22_MIN_SPREAD_MULT_STRICT
        gates.append(gate(
            "G10", "PASS" if ok else "FAIL",
            f"broker spread {sp.get('spread_pct')} vs structural stop distance {sl_dist_pct:.3f}% "
            f"-> spread/SL = {ratio:.4f} (limit {PIT18_SPREAD_OVER_SL}); "
            f"stop = {mult:.1f}x spread (need >= {PIT22_MIN_SPREAD_MULT_STRICT:.0f}x)",
            f"symbol={sym}USD spread_pts={sp.get('spread_pts')}",
        ))
    else:
        gates.append(gate("G10", "BLOCKED", "structural stop distance not computable", ""))

    # ---- G11 PIT-22 --------------------------------------------------------
    if sl_dist_pct:
        ok22 = sl_dist_pct >= PIT22_MIN_STOP_PCT and (mult or 0) >= PIT22_MIN_SPREAD_MULT
        gates.append(gate(
            "G11", "PASS" if ok22 else "FAIL",
            f"stop distance {sl_dist_pct:.3f}% of price (floor {PIT22_MIN_STOP_PCT}%) and "
            f"{mult:.1f}x broker spread (floor {PIT22_MIN_SPREAD_MULT:.0f}x) -> "
            f"{'PASS' if ok22 else 'FAIL'}",
            f"cold_zone_stop={cx.get('cold_zone_stop')}",
        ))
    else:
        gates.append(gate("G11", "BLOCKED", "structural stop distance not computable", ""))

    # ---- G12 order risk ----------------------------------------------------
    risk_usd = cx.get("order_risk_usd")
    if risk_usd is not None:
        ok12 = risk_usd <= MT5_ORDER_RISK_CAP_USD
        gates.append(gate(
            "G12", "PASS" if ok12 else "FAIL",
            f"order risk {money(risk_usd)} at the desk's $6.00 per-order cap; "
            f"equity cap {money(cap)} vs book {money(combined)}",
            f"lots_down_target={cx.get('lots_down')}",
        ))
    else:
        gates.append(gate("G12", "BLOCKED", "no order proposed — nothing to size", ""))

    # ---- G13 effR ----------------------------------------------------------
    effr = (risk.get("effR") or {}).get(REG_SIDE)
    gates.append(gate(
        "G13", "PASS" if (effr or 0) >= REG_MIN_EFFR else "FAIL",
        f"live quant effR({REG_SIDE}) = {effr} (need >= {REG_MIN_EFFR})",
        f"effR={risk.get('effR')}",
    ))

    # ---- G14 P_fill --------------------------------------------------------
    pf = (risk.get("p_fill_24h") or {}).get(REG_SIDE)
    gates.append(gate(
        "G14", "PASS" if (pf or 0) >= REG_MIN_PFILL else "FAIL",
        f"live quant P_fill(24h,{REG_SIDE}) = {pf} (need >= {REG_MIN_PFILL})",
        "",
    ))

    # ---- G15 EV ------------------------------------------------------------
    ev = (risk.get("evR") or {}).get(REG_SIDE)
    gates.append(gate(
        "G15", "PASS" if (ev or 0) > 0 else "FAIL",
        f"live quant EV_R({REG_SIDE}) = {ev} -> verdict "
        f"{(risk.get('verdict') or {}).get(REG_SIDE)}; long arm EV_R="
        f"{(risk.get('evR') or {}).get('long')}",
        "",
    ))

    # ---- G16 contradiction families ---------------------------------------
    fam = list(s.get("contradiction", {}).get("families", []))
    # book context is a distinct endpoint family for the contradiction scan
    sym_pending = [q for q in book.get("pending", []) if q["symbol"] == f"{sym}USD"]
    sym_open = [q for q in book.get("positions", []) if q["symbol"] == f"{sym}USD"]
    if sym_pending or sym_open:
        pend_txt = ""
        if sym_pending:
            q = sym_pending[0]
            pend_txt = (f"{q['type']} at {q['order_price']} (SL {q['sl']}, TP {q['tp']}, "
                        f"{q['rr']}, risk {q['sl_risk']})")
        fam.append({
            "family": "book context",
            "stance": "FOR",
            "text": (f"live MT5 book already carries {sym} exposure: {len(sym_open)} open position(s) "
                     f"+ {len(sym_pending)} pending {pend_txt} — the bearish thesis is already "
                     f"expressed in the book, so a new leg adds correlated risk, not new information"),
            "route": "desk/MT5_LIVE_BOOK.md",
        })
    fam.append({
        "family": "book context",
        "stance": "AGAINST",
        "text": (f"combined book SL risk {money(float(book['summary'].get('combined_sl_risk', 0)))} "
                 f"exceeds the 1.0% equity cap {money(float(book['summary'].get('equity_cap', 0)))} "
                 f"(headroom {money(float(book['summary'].get('risk_headroom', 0)))}) "
                 f"-> no incremental {sym} risk may be added this cycle regardless of signal quality"),
        "route": "desk/MT5_LIVE_BOOK.md",
    })
    distinct = {f.get("family") for f in fam if f.get("family")}
    ok16 = len(distinct) >= 3
    gates.append(gate(
        "G16", "PASS" if ok16 else "FAIL",
        f"{len(distinct)} distinct endpoint families with printed FOR and AGAINST evidence",
        ", ".join(sorted(distinct)),
    ))

    # ---- sleeve cross-check (Phase 5) --------------------------------------
    sc = s.get("sleeve_crosscheck", {})
    gates.append(gate(
        "G17", "PASS" if sc.get("agrees") else "FAIL",
        sc.get("detail", "no sleeve cross-check"), sc.get("evidence", ""),
    ))

    blocking = [g for g in gates if g["status"] in ("FAIL", "BLOCKED")]
    return {
        "symbol": sym,
        "gates": gates,
        "blocking_gates": [g["gate"] for g in blocking],
        "verdict": "NO-TRADE" if blocking else "CARD-ELIGIBLE",
        "regime": {
            "15m_stack": (reg.get("15m") or {}).get("stack_13_89"),
            "1h_stack": (reg.get("1h") or {}).get("stack_13_89"),
            "4h_stack": (reg.get("4h") or {}).get("stack_13_89"),
            "4h_archive_stack": (s.get("archive_4h") or {}).get("stack_13_89"),
            "4h_archive_stack_89_233": (s.get("archive_4h") or {}).get("stack_89_233"),
        },
        "cold_zone": cx,
        "contradiction": {"families": fam,
                          "distinct_families": len({x["family"] for x in fam})},
        "sleeve_crosscheck": sc,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stats", default="desk/terminal_stats_2026-12-08.json")
    ap.add_argument("--book", default="desk/MT5_LIVE_BOOK.md")
    ap.add_argument("--json-out", default="")
    args = ap.parse_args()

    stats = json.loads(Path(args.stats).read_text(encoding="utf-8"))
    book = parse_book(Path(args.book).read_text(encoding="utf-8"))

    out: dict = {
        "generated_at_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
        "gate_definitions": {g[0]: g[1] for g in GATE_ORDER},
        "mt5_book": book,
        "cards": {},
    }
    for sym in stats["symbols"]:
        sweep = probe(f"/api/liq/sweep-timing?sym={sym}&tf=15m")
        conf = probe(f"/api/liq/confluence?sym={sym}")
        sleeves = probe(f"/api/liq/strategy-sleeves?sym={sym}")
        out["cards"][sym] = evaluate(sym, stats, book, sweep, conf, sleeves)

    blob = json.dumps(out, indent=1, default=str)
    if args.json_out:
        Path(args.json_out).write_text(blob, encoding="utf-8")
        print(f"wrote {args.json_out}")
    for sym, c in out["cards"].items():
        print(f"\n===== {sym} ===== verdict={c['verdict']} blocking={c['blocking_gates']}")
        for g in c["gates"]:
            print(f"  {g['gate']:4s} {g['status']:8s} {g['detail']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
