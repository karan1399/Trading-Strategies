#!/usr/bin/env python3
"""
scripts/m15_bos_executor.py — Deterministic M15 Sweep + Closed-Candle BOS Auto-Executor.

Loads setups from a Cycle HTML report (`const DATA = {...};`) or JSON file, filters
by grade (default: A+), and runs a two-stage state machine per setup:
  1. WAIT_SWEEP:     Price tags `entry_px` on venue-native M15 bars/ticks (`>= entry` for SHORT,
                     `<= entry` for LONG) without first breaching `sl_px`.
  2. ARMED_WAIT_BOS: A strictly CLOSED M15 candle closes through confirmation (`<= confirm_px`
                     for SHORT, `>= confirm_px` for LONG) before `sl_px` is breached.
  3. EXECUTE:        Re-validates live spread, effR >= min_r, true venue contract/lot risk sizing,
                     non-duplication, and portfolio risk caps, then punches (or logs in dry-run).

Defaults to --dry-run. Live execution requires `--live --i-understand-live-risk`.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.request
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import delta_direct  # noqa: E402
import delta_exec  # noqa: E402

try:
    import MetaTrader5 as mt5
except ImportError:  # pragma: no cover - optional on non-Windows test hosts
    mt5 = None


BAR_SEC = 900
DEFAULT_STATE_PATH = ROOT / "data" / "m15_bos_state.json"
DEFAULT_LOG_PATH = ROOT / "desk" / "log.md"
REFERENCE_VENUE_TAGS = ("OPEN_BOOK_REF", "OPEN_REF")


@dataclass
class BosSetup:
    setup_id: str
    venue: str
    venue_type: str  # "mt5" | "delta"
    symbol: str
    direction: str  # "SHORT" | "LONG"
    grade: str
    entry_px: float
    confirm_px: float
    sl_px: float
    tp1_px: float
    tp2_px: float
    bin_sym: str = ""
    raw_risk_usd: float = 0.0


def _grade_matches(grade: str, min_grade: str) -> bool:
    g = (grade or "").upper().strip()
    mg = (min_grade or "A+").upper().strip()
    if mg == "ALL":
        return True
    if mg == "A+":
        return g.startswith("A+")
    if mg == "A":
        return g.startswith("A")
    if mg == "B":
        return g.startswith("A") or g.startswith("B")
    return g.startswith(mg)


def load_setups_from_source(
    source_path: str | Path,
    min_grade: str = "A+",
    confirm_mode: str = "bos_trigger",
    symbols_filter: set[str] | None = None,
    venue_filter: str = "all",
) -> list[BosSetup]:
    """Extract and validate setups from a Cycle HTML file (`const DATA = ...`) or JSON."""
    p = Path(source_path)
    raw_text = p.read_text(encoding="utf-8", errors="replace")
    if p.suffix.lower() in (".html", ".htm"):
        marker = "const DATA = "
        idx = raw_text.find(marker)
        if idx < 0:
            raise ValueError(f"Could not find `{marker}` JSON payload in {p}")
        sub = raw_text[idx + len(marker) :]
        end = sub.find(";\n")
        if end < 0:
            end = sub.find(";")
        data = json.loads(sub[:end])
    else:
        data = json.loads(raw_text)

    items = data.get("setups") or data.get("combined_ranked") or data.get("proposals") or []
    out: list[BosSetup] = []
    for i, it in enumerate(items):
        venue = str(it.get("venue") or "")
        if any(tag in venue.upper() for tag in REFERENCE_VENUE_TAGS):
            continue
        if "MT5" in venue.upper():
            vtype = "mt5"
        elif "DELTA" in venue.upper():
            vtype = "delta"
        else:
            continue
        if venue_filter != "all" and vtype != venue_filter:
            continue

        grade = str(it.get("grade") or "")
        if not _grade_matches(grade, min_grade):
            continue

        sym = str(it.get("symbol") or "").upper().strip()
        if symbols_filter and sym not in symbols_filter:
            continue

        direction = str(it.get("direction") or it.get("side") or "").upper().strip()
        if direction not in ("SHORT", "LONG"):
            continue

        entry_px = float(it.get("entry_px") or 0)
        sl_px = float(it.get("sl_px") or 0)
        tp1_px = float(it.get("tp1_px") or 0)
        tp2_px = float(it.get("tp2_px") or 0)
        bos_trig = float(it.get("bos_15m_trigger") or 0)
        if confirm_mode == "bos_trigger" and bos_trig > 0:
            confirm_px = bos_trig
        else:
            confirm_px = entry_px

        if entry_px <= 0 or sl_px <= 0 or tp1_px <= 0:
            continue
        if direction == "SHORT" and not (tp1_px < entry_px < sl_px):
            continue
        if direction == "LONG" and not (sl_px < entry_px < tp1_px):
            continue

        sid = str(it.get("id") or f"{vtype}_{sym}_{direction}_{i}")
        out.append(
            BosSetup(
                setup_id=f"{sid}:{sym}:{direction}",
                venue=venue,
                venue_type=vtype,
                symbol=sym,
                direction=direction,
                grade=grade,
                entry_px=entry_px,
                confirm_px=confirm_px,
                sl_px=sl_px,
                tp1_px=tp1_px,
                tp2_px=tp2_px,
                bin_sym=str(it.get("bin_sym") or ""),
                raw_risk_usd=float(it.get("risk_usd") or it.get("slot_risk_usd") or 0.0),
            )
        )
    return out


def evaluate_m15_state_machine(
    setup: BosSetup,
    closed_bars: list[dict[str, float]],
    prior_state: dict[str, Any] | None = None,
    live_bar: dict[str, float] | None = None,
    max_arm_hours: float = 12.0,
) -> tuple[dict[str, Any], str]:
    """
    Pure state machine for 2-stage M15 Sweep + Closed-Candle BOS confirmation.

    States: WAIT_SWEEP -> ARMED_WAIT_BOS -> CONFIRMED | INVALIDATED | EXECUTED | SKIPPED
    Returns `(updated_state, event)` where event is `""`, `"SWEEP_ARMED"`,
    `"BOS_CONFIRMED"`, or `"INVALIDATED"`.
    """
    st: dict[str, Any] = dict(prior_state or {})
    status = st.get("status", "WAIT_SWEEP")
    if status in ("EXECUTED", "INVALIDATED", "SKIPPED"):
        return st, ""

    last_ts = int(st.get("last_bar_ts") or 0)
    sweep_ts = int(st.get("sweep_ts") or 0)
    sweep_ext = st.get("sweep_extreme")
    is_short = setup.direction == "SHORT"
    max_arm_sec = max(BAR_SEC, int(max_arm_hours * 3600))
    event = ""

    # Process chronological closed bars newer than last_ts (or from sweep_ts if already armed)
    bars_sorted = sorted(closed_bars, key=lambda b: int(b["time"]))
    for b in bars_sorted:
        bts = int(b["time"])
        if bts <= last_ts:
            continue
        hi = float(b["high"])
        lo = float(b["low"])
        cl = float(b["close"])

        if status == "WAIT_SWEEP":
            touched = (hi >= setup.entry_px) if is_short else (lo <= setup.entry_px)
            if touched:
                sl_hit = (hi >= setup.sl_px) if is_short else (lo <= setup.sl_px)
                if sl_hit:
                    status = "INVALIDATED"
                    st["invalid_reason"] = f"SL {setup.sl_px} breached during sweep bar @ {bts}"
                    st["last_bar_ts"] = bts
                    event = "INVALIDATED"
                    break
                status = "ARMED_WAIT_BOS"
                sweep_ts = bts
                sweep_ext = hi if is_short else lo
                event = "SWEEP_ARMED"

        if status == "ARMED_WAIT_BOS":
            # Track excursion while waiting for BOS close
            if sweep_ext is None:
                sweep_ext = hi if is_short else lo
            else:
                sweep_ext = max(float(sweep_ext), hi) if is_short else min(float(sweep_ext), lo)

            sl_hit = (hi >= setup.sl_px) if is_short else (lo <= setup.sl_px)
            if sl_hit:
                status = "INVALIDATED"
                st["invalid_reason"] = f"SL {setup.sl_px} breached before M15 BOS close @ {bts}"
                st["last_bar_ts"] = bts
                event = "INVALIDATED"
                break

            if (bts - sweep_ts) > max_arm_sec:
                status = "WAIT_SWEEP"
                sweep_ts = 0
                sweep_ext = None
                st["expired_count"] = int(st.get("expired_count") or 0) + 1
                st["last_bar_ts"] = bts
                continue

            bos_ok = (cl <= setup.confirm_px) if is_short else (cl >= setup.confirm_px)
            if bos_ok:
                status = "CONFIRMED"
                st["confirm_bar_ts"] = bts
                st["confirm_close"] = cl
                st["sweep_ts"] = sweep_ts
                st["sweep_extreme"] = sweep_ext
                st["last_bar_ts"] = bts
                event = "BOS_CONFIRMED"
                break

        st["last_bar_ts"] = bts

    # Check live/forming bar only for intrabar sweep arming or pre-confirm SL invalidation
    if live_bar and status in ("WAIT_SWEEP", "ARMED_WAIT_BOS"):
        lhi = float(live_bar["high"])
        llo = float(live_bar["low"])
        lts = int(live_bar["time"])
        if status == "WAIT_SWEEP":
            touched = (lhi >= setup.entry_px) if is_short else (llo <= setup.entry_px)
            if touched:
                if (lhi >= setup.sl_px) if is_short else (llo <= setup.sl_px):
                    status = "INVALIDATED"
                    st["invalid_reason"] = f"SL {setup.sl_px} breached live before M15 close"
                    event = "INVALIDATED"
                else:
                    status = "ARMED_WAIT_BOS"
                    sweep_ts = lts
                    sweep_ext = lhi if is_short else llo
                    event = "SWEEP_ARMED"
        elif status == "ARMED_WAIT_BOS":
            sweep_ext = max(float(sweep_ext or lhi), lhi) if is_short else min(float(sweep_ext or llo), llo)
            if (lhi >= setup.sl_px) if is_short else (llo <= setup.sl_px):
                status = "INVALIDATED"
                st["invalid_reason"] = f"SL {setup.sl_px} breached intrabar before BOS close"
                event = "INVALIDATED"

    st["status"] = status
    st["sweep_ts"] = sweep_ts
    st["sweep_extreme"] = sweep_ext
    return st, event


def compute_trade_metrics(
    direction: str,
    fill_px: float,
    sl_px: float,
    tp1_px: float,
    tp2_px: float,
    spread: float,
    tp_mode: str = "auto",
    min_r: float = 1.95,
) -> tuple[bool, float, float, str]:
    """Select valid TP target (`tp1` or `tp2` in `auto` mode) and verify `effR >= min_r`."""
    is_short = direction == "SHORT"
    if (is_short and sl_px <= fill_px) or (not is_short and sl_px >= fill_px):
        return False, 0.0, 0.0, f"fill {fill_px} already past SL {sl_px}"
    sl_dist = abs(sl_px - fill_px)
    if sl_dist <= 0:
        return False, 0.0, 0.0, "zero stop distance"
    if spread > 0 and (spread / sl_dist) > 0.20:
        return False, 0.0, 0.0, f"PIT-18 spread/SL {spread/sl_dist*100:.1f}% > 20%"

    def calc_r(tp: float) -> float:
        if tp <= 0:
            return 0.0
        if (is_short and tp >= fill_px) or (not is_short and tp <= fill_px):
            return 0.0
        tp_dist = abs(fill_px - tp)
        return max(0.0, (tp_dist - spread)) / (sl_dist + spread)

    r1 = calc_r(tp1_px)
    r2 = calc_r(tp2_px)
    if tp_mode == "tp1":
        ok = r1 >= min_r
        return ok, tp1_px, r1, "" if ok else f"effR(TP1)={r1:.2f} < {min_r}"
    if tp_mode == "tp2":
        ok = r2 >= min_r
        return ok, tp2_px, r2, "" if ok else f"effR(TP2)={r2:.2f} < {min_r}"

    # auto: prefer TP1 when >= min_r, else TP2 when >= min_r
    if r1 >= min_r:
        return True, tp1_px, r1, ""
    if r2 >= min_r:
        return True, tp2_px, r2, ""
    return False, tp1_px, max(r1, r2), f"effR(TP1={r1:.2f}, TP2={r2:.2f}) < {min_r}"


def fetch_delta_m15_bars(delta_sym: str, limit: int = 24) -> tuple[list[dict[str, float]], dict[str, float] | None]:
    """Fetch Delta MARK:<sym> M15 candles sorted ascending, separating strictly closed from forming."""
    offset = delta_direct.get_server_time_offset() if delta_direct._server_time_offset == 0.0 else delta_direct._server_time_offset
    now_utc = int(time.time() + offset)
    start_ts = now_utc - (limit + 2) * BAR_SEC
    url = (
        f"{delta_direct.BASE_URL}/v2/history/candles"
        f"?resolution=15m&symbol=MARK:{delta_sym}&start={start_ts}&end={now_utc + 60}"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=8) as r:
        rows = json.load(r).get("result") or []
    rows_sorted = sorted(rows, key=lambda x: int(x["time"]))
    closed: list[dict[str, float]] = []
    live: dict[str, float] | None = None
    for x in rows_sorted:
        bar = {
            "time": int(x["time"]),
            "open": float(x["open"]),
            "high": float(x["high"]),
            "low": float(x["low"]),
            "close": float(x["close"]),
        }
        if bar["time"] + BAR_SEC <= now_utc:
            closed.append(bar)
        else:
            live = bar
    return closed, live


def resolve_mt5_symbol(raw_sym: str) -> str | None:
    if mt5 is None:
        return None
    for cand in (raw_sym, f"{raw_sym}.p", f"{raw_sym}.pi"):
        if mt5.symbol_info(cand) is not None and mt5.symbol_select(cand, True):
            return cand
    return None


def fetch_mt5_m15_bars(mt5_sym: str, limit: int = 24) -> tuple[list[dict[str, float]], dict[str, float] | None]:
    """Fetch strictly closed MT5 M15 candles (pos=1..limit) + forming candle (pos=0)."""
    closed_rates = mt5.copy_rates_from_pos(mt5_sym, mt5.TIMEFRAME_M15, 1, limit)
    live_rates = mt5.copy_rates_from_pos(mt5_sym, mt5.TIMEFRAME_M15, 0, 1)
    closed = []
    if closed_rates is not None:
        for r in closed_rates:
            closed.append({
                "time": int(r["time"]),
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
            })
    live = None
    if live_rates is not None and len(live_rates) > 0:
        r = live_rates[0]
        live = {
            "time": int(r["time"]),
            "open": float(r["open"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "close": float(r["close"]),
        }
    return closed, live


def mt5_book_risk_and_symbols() -> tuple[float, float, set[str], list[str]]:
    """Return (equity, total_open_plus_pending_risk, active_symbols, warnings)."""
    acc = mt5.account_info()
    equity = float(acc.equity) if acc else 0.0
    total_risk = 0.0
    active_syms: set[str] = set()
    warnings: list[str] = []

    for p in (mt5.positions_get() or ()):
        active_syms.add(p.symbol)
        if p.sl <= 0:
            warnings.append(f"OPEN POS #{p.ticket} {p.symbol} has SL=0 (unbounded risk)")
            continue
        si = mt5.symbol_info(p.symbol)
        if si and si.trade_tick_size > 0:
            dist = abs(p.sl - p.price_open)
            total_risk += (dist / si.trade_tick_size) * si.trade_tick_value_loss * p.volume

    for o in (mt5.orders_get() or ()):
        active_syms.add(o.symbol)
        if o.sl > 0:
            si = mt5.symbol_info(o.symbol)
            if si and si.trade_tick_size > 0:
                dist = abs(o.sl - o.price_open)
                total_risk += (dist / si.trade_tick_size) * si.trade_tick_value_loss * o.volume_initial

    return equity, round(total_risk, 2), active_syms, warnings


def size_mt5_lots(
    mt5_sym: str,
    direction: str,
    fill_px: float,
    sl_px: float,
    risk_cap_usd: float,
) -> tuple[float, float, str]:
    """Compute valid MT5 volume grid size keeping exact loss <= risk_cap_usd."""
    si = mt5.symbol_info(mt5_sym)
    if si is None or si.trade_mode != 4:
        return 0.0, 0.0, f"{mt5_sym} unavailable or not full trade_mode=4"
    vmin = Decimal(str(si.volume_min))
    vmax = Decimal(str(si.volume_max))
    vstep = Decimal(str(si.volume_step))
    otype = mt5.ORDER_TYPE_SELL if direction == "SHORT" else mt5.ORDER_TYPE_BUY

    def calc_loss(vol: float) -> float:
        pnl = mt5.order_calc_profit(otype, mt5_sym, vol, fill_px, sl_px)
        if pnl is None or not math.isfinite(pnl) or pnl >= 0:
            dist = abs(sl_px - fill_px)
            return (dist / si.trade_tick_size) * si.trade_tick_value_loss * vol
        return abs(float(pnl))

    min_loss = calc_loss(float(vmin))
    if min_loss > risk_cap_usd + 1e-6:
        return 0.0, round(min_loss, 2), f"min lot {vmin} risks ${min_loss:.2f} > cap ${risk_cap_usd:.2f}"

    steps = int((vmax - vmin) // vstep)
    lo, hi = 0, steps
    best_vol, best_loss = float(vmin), min_loss
    while lo <= hi:
        mid = (lo + hi) // 2
        vol = float(vmin + vstep * mid)
        loss = calc_loss(vol)
        if loss <= risk_cap_usd + 1e-6:
            best_vol, best_loss = vol, loss
            lo = mid + 1
        else:
            hi = mid - 1
    return best_vol, round(best_loss, 2), ""


def execute_mt5_confirmed(
    setup: BosSetup,
    mt5_risk_usd: float,
    max_book_risk_pct: float,
    tp_mode: str,
    min_r: float,
    live: bool,
) -> dict[str, Any]:
    if mt5 is None or not mt5.initialize():
        return {"ok": False, "status": "SKIPPED", "why": "MT5 unavailable"}
    ti = mt5.terminal_info()
    if not ti or not ti.trade_allowed:
        return {"ok": False, "status": "HALT", "why": "MT5 AutoTrading disabled (trade_allowed=False)"}

    sym = resolve_mt5_symbol(setup.symbol)
    if not sym:
        return {"ok": False, "status": "SKIPPED", "why": f"MT5 symbol {setup.symbol} not found"}

    equity, book_risk, active_syms, warns = mt5_book_risk_and_symbols()
    if sym in active_syms:
        return {"ok": False, "status": "SKIPPED", "why": f"{sym} already open/pending on MT5"}

    tk = mt5.symbol_info_tick(sym)
    si = mt5.symbol_info(sym)
    if not tk or not si:
        return {"ok": False, "status": "SKIPPED", "why": f"no live tick/info for {sym}"}

    spread = abs(tk.ask - tk.bid)
    fill_px = tk.bid if setup.direction == "SHORT" else tk.ask
    ok_r, chosen_tp, eff_r, r_err = compute_trade_metrics(
        setup.direction, fill_px, setup.sl_px, setup.tp1_px, setup.tp2_px, spread, tp_mode, min_r
    )
    if not ok_r:
        return {"ok": False, "status": "SKIPPED", "why": f"{sym} @ {fill_px}: {r_err}"}

    cap_total = equity * (max_book_risk_pct / 100.0)
    headroom = max(0.0, cap_total - book_risk)
    trade_cap = min(mt5_risk_usd, headroom)
    lots, est_risk, sz_err = size_mt5_lots(sym, setup.direction, fill_px, setup.sl_px, trade_cap)
    if lots <= 0:
        return {"ok": False, "status": "SKIPPED", "why": f"{sym}: {sz_err} (headroom=${headroom:.2f}, warns={warns})"}

    digits = si.digits
    req = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": sym,
        "volume": lots,
        "type": mt5.ORDER_TYPE_SELL if setup.direction == "SHORT" else mt5.ORDER_TYPE_BUY,
        "price": round(fill_px, digits),
        "sl": round(setup.sl_px, digits),
        "tp": round(chosen_tp, digits),
        "deviation": 25,
        "magic": 43501,
        "comment": "m15_bos_auto",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }
    if not live:
        return {"ok": True, "status": "DRY_RUN_PUNCH", "request": req, "est_risk_usd": est_risk, "eff_r": round(eff_r, 2)}

    res = mt5.order_send(req)
    if res and res.retcode == 10030:
        req["type_filling"] = mt5.ORDER_FILLING_FOK
        res = mt5.order_send(req)
    if res and res.retcode == 10030:
        req["type_filling"] = mt5.ORDER_FILLING_RETURN
        res = mt5.order_send(req)
    if res and res.retcode in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_PLACED):
        return {
            "ok": True,
            "status": "EXECUTED",
            "ticket": res.order,
            "price": res.price,
            "lots": lots,
            "est_risk_usd": est_risk,
            "eff_r": round(eff_r, 2),
        }
    return {"ok": False, "status": "REJECTED", "why": f"retcode={getattr(res,'retcode',None)} {getattr(res,'comment',mt5.last_error())}"}


def execute_delta_confirmed(
    dl: delta_exec.DeltaLive,
    setup: BosSetup,
    delta_risk_usd: float,
    tp_mode: str,
    min_r: float,
    live: bool,
) -> dict[str, Any]:
    spec = dl.product_spec(setup.symbol)
    if not spec:
        return {"ok": False, "status": "SKIPPED", "why": f"{setup.symbol} not live on Delta"}
    tk = dl.ticker(setup.symbol)
    if not tk:
        return {"ok": False, "status": "SKIPPED", "why": f"no Delta ticker for {setup.symbol}"}

    q = tk.get("quotes") or {}
    bid = float(q.get("best_bid") or tk.get("mark_price") or 0)
    ask = float(q.get("best_ask") or tk.get("mark_price") or 0)
    spread = max(0.0, ask - bid)
    fill_px = bid if setup.direction == "SHORT" else ask

    ok_r, chosen_tp, eff_r, r_err = compute_trade_metrics(
        setup.direction, fill_px, setup.sl_px, setup.tp1_px, setup.tp2_px, spread, tp_mode, min_r
    )
    if not ok_r:
        return {"ok": False, "status": "SKIPPED", "why": f"{setup.symbol} @ {fill_px}: {r_err}"}

    cv = float(spec.get("contract_value") or 0)
    tk_sz = float(spec.get("tick_size") or 0.01)
    size, est_risk, sz_err = delta_exec.delta_contracts_for_risk(
        fill_px, setup.sl_px, delta_risk_usd, delta_risk_usd, cv
    )
    if size < 1:
        return {"ok": False, "status": "SKIPPED", "why": f"{setup.symbol}: {sz_err}"}

    if not live:
        return {
            "ok": True,
            "status": "DRY_RUN_PUNCH",
            "symbol": setup.symbol,
            "side": setup.direction,
            "fill_px": fill_px,
            "sl": delta_exec.snap_tick(setup.sl_px, tk_sz),
            "tp": delta_exec.snap_tick(chosen_tp, tk_sz),
            "size": size,
            "est_risk_usd": est_risk,
            "eff_r": round(eff_r, 2),
        }

    ok_ilk, equity, avail, err = dl.interlock_check([setup.setup_id])
    if not ok_ilk:
        return {"ok": False, "status": "HALT_ILK01", "why": err}

    pos_resp = delta_direct.request_delta("GET", "/v2/positions/margined")
    ord_resp = delta_direct.request_delta("GET", "/v2/orders", query="?state=open")
    open_syms = {p.get("product_symbol") for p in (pos_resp.get("result") or []) if abs(float(p.get("size") or 0)) > 0}
    open_syms |= {o.get("product_symbol") for o in (ord_resp.get("result") or []) if not o.get("reduce_only")}
    if setup.symbol in open_syms:
        return {"ok": False, "status": "SKIPPED", "why": f"{setup.symbol} already active/resting on Delta"}

    # Check isolated leverage safety before sending order
    sl_frac = abs(setup.sl_px - fill_px) / fill_px
    mm_frac = float(spec.get("maintenance_margin") or 0.5) / 100.0
    max_lev = int(round(100.0 / float(spec.get("initial_margin") or 5.0)))
    safe_lev = max(1, min(max_lev, int(math.floor(1.0 / max(1e-6, mm_frac + sl_frac * 1.25 + 0.002)))))
    req_margin = (size * cv * fill_px) / safe_lev
    if req_margin > avail * 0.95:
        return {"ok": False, "status": "SKIPPED", "why": f"{setup.symbol} req_margin=${req_margin:.2f} > avail=${avail:.2f}"}

    pid = int(spec["id"])
    delta_direct.request_delta(
        "POST",
        f"/v2/products/{pid}/orders/leverage",
        body=json.dumps({"leverage": str(safe_lev)}),
    )
    body = {
        "product_id": pid,
        "product_symbol": setup.symbol,
        "size": size,
        "side": "sell" if setup.direction == "SHORT" else "buy",
        "order_type": "market_order",
        "bracket_stop_loss_price": delta_exec.snap_tick(setup.sl_px, tk_sz),
        "bracket_take_profit_price": delta_exec.snap_tick(chosen_tp, tk_sz),
        "bracket_stop_trigger_method": "mark_price",
        "client_order_id": f"bos_{setup.symbol}_{int(time.time())}"[:32],
    }
    resp = delta_direct.request_delta("POST", "/v2/orders", body=json.dumps(body))
    if resp.get("success"):
        res = resp.get("result") or {}
        return {
            "ok": True,
            "status": "EXECUTED",
            "order_id": res.get("id"),
            "symbol": setup.symbol,
            "size": size,
            "est_risk_usd": est_risk,
            "eff_r": round(eff_r, 2),
        }
    return {"ok": False, "status": "REJECTED", "why": str(resp.get("error") or resp)[:240]}


def _load_state(path: Path) -> dict[str, Any]:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _append_log(log_path: Path, line: str) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(line.rstrip() + "\n")


def run_cycle(args: argparse.Namespace) -> list[dict[str, Any]]:
    syms_filter = {s.strip().upper() for s in args.symbols.split(",") if s.strip()} if args.symbols else None
    setups = load_setups_from_source(
        args.source,
        min_grade=args.min_grade,
        confirm_mode=args.confirm_mode,
        symbols_filter=syms_filter,
        venue_filter=args.venue,
    )
    state_path = Path(args.state_file)
    all_state = _load_state(state_path)
    dl = delta_exec.DeltaLive()
    results: list[dict[str, Any]] = []

    if args.venue in ("all", "mt5") and mt5 is not None:
        mt5.initialize()

    try:
        for s in setups:
            prior = all_state.get(s.setup_id) or {}
            try:
                if s.venue_type == "mt5":
                    msym = resolve_mt5_symbol(s.symbol)
                    if not msym:
                        print(f"[SKIP] {s.venue_type.upper():5s} {s.symbol:8s} | symbol unavailable on MT5")
                        continue
                    closed, live_bar = fetch_mt5_m15_bars(msym, limit=args.lookback_bars + 4)
                    # On initial discovery with lookback=0, ignore bars strictly older than latest closed bar
                    if not prior and args.lookback_bars == 0 and closed:
                        prior = {"status": "WAIT_SWEEP", "last_bar_ts": int(closed[-1]["time"])}
                else:
                    closed, live_bar = fetch_delta_m15_bars(s.symbol, limit=args.lookback_bars + 4)
                    if not prior and args.lookback_bars == 0 and closed:
                        prior = {"status": "WAIT_SWEEP", "last_bar_ts": int(closed[-1]["time"])}
                if not closed:
                    print(f"[WARN] {s.venue_type.upper():5s} {s.symbol:8s} | no M15 bars")
                    continue

                # Trim initial scan window cleanly if fresh state
                if not prior and args.lookback_bars > 0 and len(closed) > args.lookback_bars:
                    prior = {"status": "WAIT_SWEEP", "last_bar_ts": int(closed[-args.lookback_bars - 1]["time"])}

                nxt, event = evaluate_m15_state_machine(
                    s, closed, prior_state=prior, live_bar=live_bar, max_arm_hours=args.max_arm_hours
                )
                last_c = closed[-1]
                cur_px = live_bar["close"] if live_bar else last_c["close"]
                msg = (
                    f"[{nxt['status']:14s}] {s.venue_type.upper():5s} {s.symbol:8s} {s.direction:5s} "
                    f"({s.grade.split()[0]}) | px={cur_px:.5g} ent={s.entry_px} bos={s.confirm_px} sl={s.sl_px} tp1={s.tp1_px}"
                )
                if event:
                    msg += f" | EVENT={event}"
                print(msg)

                if nxt["status"] == "CONFIRMED":
                    if s.venue_type == "mt5":
                        res = execute_mt5_confirmed(
                            s, args.mt5_risk_usd, args.mt5_max_book_pct, args.tp_target, args.min_r, args.live
                        )
                    else:
                        res = execute_delta_confirmed(
                            dl, s, args.delta_risk_usd, args.tp_target, args.min_r, args.live
                        )
                    print(f"   -> EXEC RESULT: {json.dumps(res)}")
                    if res.get("status") == "EXECUTED":
                        nxt["status"] = "EXECUTED"
                        nxt["exec_result"] = res
                        ts_z = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                        _append_log(
                            DEFAULT_LOG_PATH,
                            f"[{ts_z}] M15_BOS_AUTO | {s.venue_type.upper()} {s.symbol} {s.direction} -> {json.dumps(res)}",
                        )
                    elif res.get("status") in ("SKIPPED", "REJECTED"):
                        nxt["last_exec_note"] = res
                        if args.live and res.get("status") == "SKIPPED":
                            nxt["status"] = "SKIPPED"
                    results.append({"setup": s.setup_id, "state": nxt, "exec": res})
                else:
                    results.append({"setup": s.setup_id, "state": nxt})

                all_state[s.setup_id] = nxt
            except Exception as exc:
                print(f"[ERR] {s.symbol}: {exc}")
    finally:
        if args.venue in ("all", "mt5") and mt5 is not None:
            mt5.shutdown()

    _save_state(state_path, all_state)
    return results


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="M15 Sweep + Closed-Candle BOS Auto-Executor")
    ap.add_argument("--source", required=True, help="Path to Cycle HTML (`const DATA = ...`) or JSON")
    ap.add_argument("--min-grade", default="A+", choices=["A+", "A", "B", "ALL"], help="Setup grade filter")
    ap.add_argument("--confirm-mode", default="bos_trigger", choices=["bos_trigger", "entry"], help="Close <= bos_15m_trigger or entry_px")
    ap.add_argument("--venue", default="all", choices=["all", "mt5", "delta"])
    ap.add_argument("--symbols", default="", help="Comma-separated symbol filter, e.g. XAUUSD,ONDOUSD")
    ap.add_argument("--lookback-bars", type=int, default=2, help="Initial closed M15 bars to scan for active sweeps")
    ap.add_argument("--max-arm-hours", type=float, default=12.0, help="Hours a sweep stays armed awaiting BOS")
    ap.add_argument("--mt5-risk-usd", type=float, default=12.0, help="Max USD risk per MT5 trade")
    ap.add_argument("--mt5-max-book-pct", type=float, default=1.0, help="Total MT5 book risk percent cap")
    ap.add_argument("--delta-risk-usd", type=float, default=0.32, help="Max USD risk per Delta trade (~₹29)")
    ap.add_argument("--tp-target", default="auto", choices=["auto", "tp1", "tp2"])
    ap.add_argument("--min-r", type=float, default=1.95, help="Minimum spread-adjusted effR at fill")
    ap.add_argument("--state-file", default=str(DEFAULT_STATE_PATH))
    ap.add_argument("--loop", action="store_true", help="Run continuously polling M15 closes")
    ap.add_argument("--poll-sec", type=int, default=20)
    ap.add_argument("--live", action="store_true", help="Enable live order submission")
    ap.add_argument("--i-understand-live-risk", action="store_true", help="Required safety flag for --live")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.live and not args.i_understand_live_risk:
        print("REFUSING --live without --i-understand-live-risk safety confirmation.", file=sys.stderr)
        return 2
    args.live = bool(args.live and args.i_understand_live_risk)
    mode_lbl = "LIVE" if args.live else "DRY-RUN"
    print(f"M15 Sweep+BOS Executor [{mode_lbl}] | source={args.source} | grade>={args.min_grade} | confirm={args.confirm_mode}")
    if not args.loop:
        run_cycle(args)
        return 0
    while True:
        run_cycle(args)
        time.sleep(max(5, args.poll_sec))


if __name__ == "__main__":
    raise SystemExit(main())
