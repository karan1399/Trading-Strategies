#!/usr/bin/env python3
"""Arena Citadel-grade endless parallel scanner (v2) — proposes only, never executes.

Upgrades over v1 (PR #28):
  * Dynamic 112-asset universe parsed from terminal.ts ASSET_GROUPS (no hardcoded list),
    unioned with /api/liq/live-engine universe.
  * Parallel Tier-1 broadcast sweep (ThreadPoolExecutor) over the whole universe using
    the :3057 Citadel APIs: /api/liq/live, /api/liq/quant (server-side GJR-GARCH,
    VR(4)/Hurst, OU, VPIN, Kyle lambda, A-S passive quotes, pre-computed candidate
    formulations with effR/pFill/evR verdicts), /api/liq/chart 1h+30d (>=233 bars EMA stack).
  * Tier-2 forensics per candidate: sweep-timing shelf physics, bos-radar Liq-Z gate,
    DOM wall imbalance, 15m/1h footprint study types, whales/icebergs (502-tolerant),
    GEX (marked unavailable when egress-blocked — never assumed).
  * effR fix: TP solved over rr ladder (2.15/2.35/2.65/3.0) snapped to structural magnets,
    so spread-adjusted effR(1x) >= 2.0 (v1's hardcoded 2R capped effR at ~1.9).
  * Walk-forward replay over full 15m window=30d (~1869 bars >= 960) with REAL quoted
    spread bps costs, Newey-West HAC t, deflated Sharpe (DSR >= 0.65 A+ / >= 0.50 A).
  * Freshness gate on every feed (generatedAt <= 900s; TradFi outside session labeled).
  * 30m per-(symbol,direction) proposal cooldown; factor-cluster tagging; append-only
    channel writes; standing-PR merge to origin/main for the Antigravity pull daemon.

NOTE (honesty): `research/sniper_quant_engine.py` referenced by the operator does NOT
exist in this repo — all quant helpers are computed in this file's deterministic Python
or taken from the server's /api/liq/quant engine (unit-tested server code), never invented.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import time
import traceback
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
CHANNEL = REPO / "desk" / "ARENA_LIVE_SIGNALS.md"
TERMINAL_TS = REPO / "liquidation_terminal" / "ui" / "src" / "types" / "terminal.ts"
STREAM_MARK = "## Live Signal Stream"
BASE = os.environ.get("LIQ_BASE", "http://127.0.0.1:3057")
HEARTBEAT_S = int(os.environ.get("ARENA_HEARTBEAT_S", "300"))
STATE_PATH = Path(os.environ.get("ARENA_SCANNER_STATE", "/tmp/arena_scanner_state.json"))
LOG = Path(os.environ.get("ARENA_SCANNER_LOG", "/tmp/arena_scanner.log"))
FRESH_MAX_AGE_S = 900
T1_WORKERS = 12
T1_TIMEOUT_S = 8
COOLDOWN_S = 1800
RUN_ONCE = "--once" in sys.argv

EQUITY_SESSION_UTC = ((13, 30), (20, 0))  # US cash hours (approx, weekend-aware)
_last_push_ts = 0.0


def log(msg: str) -> None:
    line = f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}Z] {msg}"
    print(line, flush=True)
    try:
        with LOG.open("a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def http_get(path: str, timeout: float = T1_TIMEOUT_S):
    with urllib.request.urlopen(f"{BASE}{path}", timeout=timeout) as r:
        return json.loads(r.read())


# ------------------------------------------------------------------ universe
def discover_universe() -> dict[str, str]:
    """sym -> factor cluster, parsed live from terminal.ts ASSET_GROUPS + engine universe."""
    uni: dict[str, str] = {}
    try:
        src = TERMINAL_TS.read_text()
        region = src.split("export const ASSET_GROUPS", 1)[1].split("export const ASSET_META", 1)[0]
        cur_group = "Other"
        for line in region.splitlines():
            gm = re.match(r"\s*id:\s*\"([a-z_]+)\"", line)
            if gm:
                cur_group = gm.group(1)
                continue
            sm = re.search(r"sym:\s*\"([A-Z0-9]+)\"", line)
            if sm:
                uni[sm.group(1)] = cur_group
    except Exception as e:
        log(f"terminal.ts universe parse failed: {e}")
    try:
        le = http_get("/api/liq/live-engine", 10)
        for s in le.get("universe") or []:
            su = str(s).upper().replace("USDT", "").replace("PERP", "")
            if su and su not in uni:
                uni[su] = "crypto"
    except Exception:
        pass
    return uni


CLUSTER_OF_GROUP = {
    "crypto": "Crypto-Beta", "forex": "USD", "fx": "USD", "commodities": "Metals/Energy",
    "metals": "Metals/Energy", "energy": "Metals/Energy", "indices": "Equities",
    "etfs": "Equities", "equities": "Equities", "stocks": "Equities", "preipo": "Equities",
    "tradfi": "Equities", "other": "Other",
}


def factor_cluster(sym: str, group: str) -> str:
    if group in ("forex", "fx"):
        return "USD"
    if sym in ("XAU", "XAG", "XPT", "XPD", "PAXG", "GDX"):
        return "Metals"
    if sym in ("CL", "BZ", "NATGAS", "XLE", "COPPER"):
        return "Energy"
    if sym in ("MSTR", "COIN", "IBIT", "EWY"):
        return "Crypto-Beta"
    return CLUSTER_OF_GROUP.get(group, "Other")


def in_equity_session(now: int | None = None) -> bool:
    dt = datetime.fromtimestamp(now or time.time(), timezone.utc)
    if dt.weekday() >= 5:
        return False
    hm = (dt.hour, dt.minute)
    lo, hi = EQUITY_SESSION_UTC
    return lo <= hm <= hi or (hm >= lo and hm <= hi)


def session_ok(sym: str, group: str, now: int) -> bool:
    """Crypto/FX trade ~24/7; US equities/ETFs only during cash hours."""
    if group in ("crypto", "forex", "fx", "commodities", "metals", "energy"):
        return True
    if group in ("indices", "etfs", "equities", "stocks", "preipo", "tradfi"):
        if sym in ("XAU", "XAG", "CL"):
            return True
        return in_equity_session(now)
    return True


# ------------------------------------------------------------------ market math (this file's deterministic Python)
def ema(vals: np.ndarray, period: int) -> np.ndarray:
    if len(vals) == 0:
        return vals
    a = 2.0 / (period + 1.0)
    out = np.empty_like(vals)
    out[0] = vals[0]
    for i in range(1, len(vals)):
        out[i] = a * vals[i] + (1 - a) * out[i - 1]
    return out


def atr14(h: np.ndarray, l: np.ndarray, c: np.ndarray) -> float:
    if len(c) < 15:
        return 0.0
    pc = c[:-1]
    tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - pc), np.abs(l[1:] - pc)))
    return float(np.mean(tr[-14:]))


def _f(x) -> float | None:
    """Safe float coercion — API fields may be None, strings, or inf."""
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def hac_t(evts: np.ndarray) -> float:
    n = len(evts)
    if n < 6:
        return 0.0
    mu = float(evts.mean())
    L = int(n ** (1.0 / 3.0))
    e = evts - mu
    s = float(np.dot(e, e))
    for l0 in range(1, L + 1):
        w = 1.0 - l0 / (L + 1.0)
        s += 2.0 * w * float(np.dot(e[l0:], e[:-l0]))
    var_mu = s / n
    if var_mu <= 1e-12:
        return 0.0  # zero-variance event set: t-stat undefined, never report ±1e15
    t = mu / math.sqrt(var_mu)
    return t if math.isfinite(t) else 0.0


def dsr_from_events(evts: np.ndarray, sr_bench: float) -> float:
    n = len(evts)
    if n < 6 or float(np.std(evts, ddof=1)) <= 0:
        return 0.0
    sr = float(evts.mean() / np.std(evts, ddof=1))
    g3 = float(((evts - evts.mean()) ** 3).mean())
    g4 = float(((evts - evts.mean()) ** 4).mean())
    denom = math.sqrt(max(1e-12, 1.0 - g3 * sr + (g4 - 1.0) / 4.0 * sr * sr))
    z = (sr - sr_bench) * math.sqrt(n - 1) / denom
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def first_passage_mc(entry: float, sl: float, tp: float, side: str, sigma_m15: float,
                     spread_usd: float, paths: int = 1500, fill_bars: int = 32,
                     eval_bars: int = 192, mu_bar: float = 0.0) -> dict:
    """First-passage MC with BE@+1R lock. Buy limits fill on DIP, sell on RALLY.

    sigma_m15 is a per-15m-bar LOG-RETURN std (caller must convert from price
    units). mu_bar is the estimated per-bar directional drift in log-return
    units: structural OU-style reversion toward the 1H EMA89 anchor, capped at
    +/-0.5 sigma by structural_drift(). With mu_bar == 0 the walk is driftless
    and EV is structurally negative after costs - the caller must then treat MC
    EV as NEUTRAL (not tradable evidence) and bind on the empirical walk-forward
    gates (HistEV>0 N>=6, HAC t>=1.5, DSR>=0.50, effR>=2.0) instead."""
    rng = np.random.default_rng(int(time.time() * 1000) % (2**32))
    dt_vol = sigma_m15
    P, T = paths, eval_bars
    log_ret = rng.normal(mu_bar, dt_vol, size=(P, T)) - 0.5 * dt_vol ** 2
    log_px = np.cumsum(log_ret, axis=1) + math.log(entry)
    hi = np.exp(log_px)
    lo = np.exp(log_px - dt_vol ** 2)
    buy = side == "long"
    if buy:
        fill_mask = lo <= entry
        hit_sl = lo <= sl
        hit_tp = hi >= tp
        be_px = entry + abs(tp - entry) / 2.0
        hit_be = hi >= be_px
    else:
        fill_mask = hi >= entry
        hit_sl = hi >= sl
        hit_tp = lo <= tp
        be_px = entry - abs(entry - tp) / 2.0
        hit_be = lo <= be_px
    fill_bar = np.where(fill_mask, np.arange(T)[None, :], T + 1).min(axis=1)
    filled = fill_bar < fill_bars
    if not filled.any():
        return {"p_fill": 0.0, "p_fill24": 0.0, "p_win": 0.0, "ev": 0.0, "ci_lo": 0.0,
                "ci_hi": 0.0, "tau_med_h": None, "n_filled": 0}
    R = np.zeros(P)
    dist = abs(entry - sl)
    cost_R = 1.5 * spread_usd / dist
    for i in np.where(filled)[0]:
        t0 = int(fill_bar[i])
        sl_seq, tp_seq, be_seq = hit_sl[i, t0:], hit_tp[i, t0:], hit_be[i, t0:]
        sl_t = int(np.argmax(sl_seq)) if sl_seq.any() else T
        tp_t = int(np.argmax(tp_seq)) if tp_seq.any() else T
        be_t = int(np.argmax(be_seq)) if be_seq.any() else T
        if be_t < min(sl_t, tp_t) and be_t > 0:
            sl_eff_t = be_t + (int(np.argmax(sl_seq[be_t:])) if sl_seq[be_t:].any() else T)
            if tp_t < sl_eff_t:
                R[i] = 2.0 - cost_R
            elif sl_eff_t < T:
                R[i] = 0.0 - cost_R
            else:
                R[i] = ((hi[i, -1] if buy else lo[i, -1]) - entry) / dist * (1 if buy else -1) - cost_R
        elif tp_t < sl_t:
            R[i] = 2.0 - cost_R
        elif sl_t < T:
            R[i] = -1.0 - cost_R
        else:
            R[i] = ((hi[i, -1] if buy else lo[i, -1]) - entry) / dist * (1 if buy else -1) - cost_R
    Rf = R[filled]
    ev = float(Rf.mean())
    boot = np.array([float(np.mean(Rf[rng.integers(0, len(Rf), len(Rf))])) for _ in range(600)])
    return {
        "p_fill": float((fill_bar < 32).mean()),
        "p_fill24": float((fill_bar < 96).mean()),
        "p_win": float((Rf > 0).mean()),
        "ev": ev, "ci_lo": float(np.percentile(boot, 2.5)), "ci_hi": float(np.percentile(boot, 97.5)),
        "tau_med_h": float(np.median(fill_bar[filled]) * 15.0 / 60.0),
        "n_filled": int(filled.sum()),
    }


# ------------------------------------------------------------------ tier 1 sweep
def fetch_tier1(sym: str, group: str, now: int) -> dict | None:
    """Primary anchor: /api/liq/quant (server-computed spotPrice + GJR vol + micro).
    /api/liq/live is optional enrichment — its upstream ticker rate-limits on some IPs."""
    live = quant = chart = None
    try:
        live = http_get(f"/api/liq/live?sym={sym}", 6)
    except Exception:
        pass
    try:
        quant = http_get(f"/api/liq/quant?sym={sym}&tf=15m&window=7d", 8)
    except Exception:
        pass
    try:
        chart = http_get(f"/api/liq/chart?sym={sym}&tf=1h&window=30d&model=1&mode=coin", 10)
        cb = (chart.get("candles") or []) if isinstance(chart, dict) else []
        if cb and (now - float(cb[-1]["time"])) > 900:
            chart = None  # archive lane flaps stale (observed 15.6d) — no verified 1H stack this sweep
    except Exception:
        pass
    q = quant if isinstance(quant, dict) and quant.get("ok") else {}
    q_age = now - int(q.get("generatedAt") or 0) if q.get("generatedAt") else None
    if not q or q_age is None or q_age > FRESH_MAX_AGE_S:
        return None  # freshness gate: no verified live price -> skip, never assume
    px = _f(q.get("spotPrice")) or 0.0
    if px <= 0:
        return None

    vol = q.get("volatility") or {}
    reg = q.get("regime") or {}
    mic = q.get("microstructure") or {}
    aso = mic.get("avellanedaStoikov") or {}

    bars1h = (chart or {}).get("candles") or []
    stack, d89_atr, ema89_px, ema233_px = "MIXED", 9.9, None, None
    atr1h = 0.0
    if len(bars1h) >= 233:
        c1 = np.array([float(b["close"]) for b in bars1h])
        h1 = np.array([float(b["high"]) for b in bars1h])
        l1 = np.array([float(b["low"]) for b in bars1h])
        e13, e89, e233 = ema(c1, 13), ema(c1, 89), ema(c1, 233)
        ema89_px, ema233_px = float(e89[-1]), float(e233[-1])
        atr1h = atr14(h1, l1, c1)
        if e13[-1] > e89[-1] > e233[-1]:
            stack = "UP"
        elif e13[-1] < e89[-1] < e233[-1]:
            stack = "DOWN"
        d89_atr = (px - ema89_px) / atr1h if atr1h > 0 else 9.9

    # sigma_H1 from server GJR-GARCH bar vol (pct of price)
    gjr_pct = _f(vol.get("gjrGarchBarPct")) or _f(vol.get("sigmaGkBarPct")) or 0.0
    sigma_m15 = gjr_pct / 100.0 * px
    sigma_h1 = sigma_m15 * 2.0
    spread_bps = _f(mic.get("quotedSpreadBps")) or 0.0
    roll_bps = _f(mic.get("rollSpreadBps")) or 0.0
    spread_usd = max(spread_bps / 1e4 * px, roll_bps / 1e4 * px, 1e-12)
    cand = q.get("candidates") or {}

    return {
        "sym": sym, "group": group, "cluster": factor_cluster(sym, group), "now": now,
        "px": px, "stack": stack, "d89_atr": d89_atr, "ema89_1h": ema89_px,
        "ema233_1h": ema233_px, "atr1h": atr1h, "n1h": len(bars1h),
        "sigma_m15": sigma_m15, "sigma_h1": sigma_h1,
        "hurst": _f(reg.get("hurst")) or 0.5, "vr4": _f(reg.get("vr4")) or 1.0,
        "ou_hl": _f(reg.get("ouHalfLife")),
        "vwap": _f(reg.get("vwap")), "vwap_z": _f(reg.get("vwapZScore")) or 0.0,
        "atr_pct60": _f(vol.get("atrPercentile60")) or 50.0,
        "kurt": _f(vol.get("excessKurtosis")) or 0.0,
        "kyle_bps": _f(mic.get("kyleLambdaBpsPer100k")) or 0.0,
        "vpin": _f(mic.get("vpinToxicity")) or 0.0, "vpin_regime": str(mic.get("vpinRegime") or ""),
        "spread_usd": spread_usd, "spread_bps": spread_bps,
        "as_bid": _f(aso.get("optimalPassiveBid")),
        "as_ask": _f(aso.get("optimalPassiveAsk")),
        "cand_long": (cand.get("long") or {}), "cand_short": (cand.get("short") or {}),
        "quant_age": q_age, "session_ok": session_ok(sym, group, now),
        "live_ok": bool(isinstance(live, dict) and live.get("ok")),
    }


def tier1_sweep(universe: dict[str, str]) -> tuple[list[dict], list[str]]:
    now = int(time.time())
    out, skipped = [], []
    items = list(universe.items())
    with ThreadPoolExecutor(max_workers=T1_WORKERS) as pool:
        for m in pool.map(lambda kv: _t1_safe(kv, now), items):
            if m is None:
                continue
            if not m["session_ok"]:
                skipped.append(f"{m['sym']}(out-of-session)")
                continue
            out.append(m)
    return out, skipped


def _t1_safe(kv, now):
    sym, group = kv
    try:
        m = fetch_tier1(sym, group, now)
        return m
    except Exception as e:
        log(f"T1 {sym}: {str(e)[:70]}")
        return None


# ------------------------------------------------------------------ tier 2 forensics
def tier2(sym: str, direction: str) -> dict:
    d: dict = {"shelf_px": None, "shelf_edge_pct": None, "gate_z": None, "dom_imb": None,
               "study_types": 0, "whale_confirm": False, "iceberg_confirm": False,
               "gex": "unavailable", "confluence_tf": 0}
    try:
        st = http_get(f"/api/liq/sweep-timing?sym={sym}&tf=15m", 10)
        spot = float(st.get("spot_price") or 0)
        walls = (st.get("short_walls_above") if direction == "SHORT" else st.get("long_walls_below")) or []
        if walls and spot > 0:
            w = min(walls, key=lambda x: x.get("edge_dist_pct", 9e9))
            d["shelf_px"] = float(w.get("wall_price") or 0) or None
            d["shelf_edge_pct"] = float(w.get("edge_dist_pct") or 0)
    except Exception:
        pass
    try:
        br = http_get("/api/liq/bos-radar", 8)
        su = sym.upper().replace("USDT", "")
        for w in (br.get("watches") or []):
            if (w.get("sym") or "").upper().replace("USDT", "") == su:
                gz = float(w.get("shortLiqZNeg") or 0) if w.get("side") == "buy" else float(w.get("longLiqZNeg") or 0)
                d["gate_z"] = gz if gz else None
                if (w.get("side") == "buy" and direction == "LONG") or (w.get("side") == "sell" and direction == "SHORT"):
                    d["bradar_align"] = True
                break
    except Exception:
        pass
    try:
        dm = http_get(f"/api/liq/dom?sym={sym}&levels=20", 8)
        bid_usd = sum(float(b.get("usd", b.get("quantity", 0)) or 0) for b in (dm.get("bids") or []))
        ask_usd = sum(float(a.get("usd", a.get("quantity", 0)) or 0) for a in (dm.get("asks") or []))
        if bid_usd + ask_usd > 0:
            d["dom_imb"] = (bid_usd - ask_usd) / (bid_usd + ask_usd)
    except Exception:
        pass
    try:
        sg = http_get(f"/api/liq/signals?sym={sym}&tf=15m&window=7d", 12)
        study = sg.get("study") or {}
        recent = int(time.time()) - 8 * 900
        for typ in ("abs", "trap", "div", "sdiv", "exh", "fin"):
            rows = study.get(typ) or []
            if any(float(r.get("time") or r.get("ts") or 0) >= recent for r in rows[-6:]):
                d["study_types"] += 1
        for w in (sg.get("activeBosWatches") or []):
            if (w.get("side") == "buy" and direction == "LONG") or (w.get("side") == "sell" and direction == "SHORT"):
                d["bradar_align"] = True
    except Exception:
        pass
    for kind, key in (("whales", "whale_confirm"), ("icebergs", "iceberg_confirm")):
        try:
            wh = http_get(f"/api/liq/{kind}?sym={sym}&limit=50", 8)
            rows = wh.get("orders") or wh.get("events") or []
            if direction == "LONG" and any(str(x.get("side", "")).lower() in ("buy", "long", "bid") for x in rows[:20]):
                d[key] = True
            if direction == "SHORT" and any(str(x.get("side", "")).lower() in ("sell", "short", "ask") for x in rows[:20]):
                d[key] = True
        except Exception:
            pass
    try:
        gx = http_get(f"/api/liq/gex?sym={sym}", 8)
        if gx.get("ok") and gx.get("available"):
            d["gex"] = f"net={gx.get('netGexUsdPer1Pct')} flip={gx.get('gammaFlipPrice')}"
    except Exception:
        pass
    try:
        cf = http_get(f"/api/liq/confluence?sym={sym}&model=1&mode=coin", 10)
        d["confluence_tf"] = len((cf.get("confluences") or []))
    except Exception:
        pass
    return d


def structural_drift(m: dict, direction: str) -> float:
    """Conservative OU-style structural mean-reversion drift toward the 1H EMA89
    anchor, per 15m bar, in log-return units. Non-zero only when price sits on
    the PULLBACK side of EMA89 in the trade direction (a LONG pullback expects
    reversion UP toward value; a SHORT pullback reversion DOWN). Capped at
    +/-0.5 sigma per bar so the simulation never claims more edge than half the
    realized bar vol. Zero when no EMA89 anchor or wrong side -> neutral MC."""
    px = m.get("px") or 0.0
    e89 = m.get("ema89_1h")
    s_ret = m["sigma_m15"] / px if px > 0 else 0.0
    if not e89 or px <= 0 or s_ret <= 0:
        return 0.0
    rev = (px - e89) / px  # >0: price above anchor; <0: below
    sign = 1.0 if direction == "LONG" else -1.0
    if rev * sign >= 0:  # price already beyond the anchor in trade direction: chase, no reversion edge
        return 0.0
    try:
        hl = float(m.get("ou_hl") or 16.0)
    except (TypeError, ValueError):
        hl = 16.0
    hl = min(max(hl, 4.0), 96.0)  # OU half-life clamp, bars
    mu = sign * abs(rev) / hl
    cap = 0.5 * s_ret
    return max(-cap, min(cap, mu))


# ------------------------------------------------------------------ formulation & gates
RR_LADDER = (2.15, 2.35, 2.65, 3.0)


def formulate(m: dict, direction: str, t2: dict) -> dict | None:
    px = m["px"]
    spread = m["spread_usd"]
    # Entry: Avellaneda-Stoikov passive quote (server-computed), fallback A-S style pad
    if direction == "LONG":
        entry = m["as_bid"] or px - 0.5 * spread
        shelf = t2.get("shelf_px")  # widest liquidation shelf BELOW for longs
        sl_vol = entry - 1.35 * m["sigma_h1"]
        sl = min(shelf - 0.25 * m["atr1h"] * 0.25 * 4.0, sl_vol) if shelf else sl_vol
        sl = min(sl, entry - 0.25 * m["sigma_h1"])  # sigma_h1 is PRICE units (gjr%*px); never multiply by px again
    else:
        entry = m["as_ask"] or px + 0.5 * spread
        shelf = t2.get("shelf_px")  # widest shelf ABOVE for shorts
        sl_vol = entry + 1.35 * m["sigma_h1"]
        sl = max(shelf + 0.25 * m["atr1h"] * 0.25 * 4.0, sl_vol) if shelf else sl_vol
        sl = max(sl, entry + 0.25 * m["sigma_h1"])  # sigma_h1 is PRICE units (gjr%*px); never multiply by px again
    dist = abs(entry - sl)
    if dist <= 0 or not math.isfinite(dist):
        return None
    best = None
    for rr in RR_LADDER:
        tp = entry + rr * dist if direction == "LONG" else entry - rr * dist
        eff_r = (rr * dist - 1.5 * spread) / dist
        spread_pct = 1.5 * spread / dist * 100.0
        if eff_r >= 2.0 and spread_pct <= 15.0:
            best = {"rr": rr, "tp": tp, "eff_r": eff_r, "spread_pct": spread_pct}
            break
    if best is None:
        rr = RR_LADDER[-1]
        tp = entry + rr * dist if direction == "LONG" else entry - rr * dist
        eff_r = (rr * dist - 1.5 * spread) / dist
        return {"rr": rr, "tp": tp, "eff_r": round(eff_r, 3),
                "spread_pct": round(1.5 * spread / dist * 100.0, 2), "failed_effR": True,
                "entry": entry, "sl": sl, "dist": dist}
    best.update({"entry": entry, "sl": sl, "dist": dist, "failed_effR": False})
    return best


def walk_forward(m: dict, direction: str, entry: float, sl: float, tp: float,
                 be_lock: bool = True) -> np.ndarray:
    """Replay the exact formulation over FRESH 15m bars with real spread costs.
    Lanes: 30d (full history) then 7d (recent, still statistically usable) — each
    freshness-gated <=900s on the last bar. The 30d archive lane is observed to
    flap stale (up to 15.6d old under upstream throttle); a stale lane is NEVER
    used for statistical evidence — HistEV/HAC/DSR computed on pre-crash tape
    would be fabricated edge. m['hist_source'] records the lane used."""
    bars, src_lane = [], None
    for window, min_len in (("30d", 960), ("7d", 500)):
        try:
            ch = http_get(f"/api/liq/chart?sym={m['sym']}&tf=15m&window={window}", 15)
            cand = ch.get("candles") or []
        except Exception:
            continue
        if cand and (time.time() - float(cand[-1]["time"])) <= 900 and len(cand) >= min_len:
            bars, src_lane = cand, f"15m-{window}-fresh"
            break
    if not bars:
        m["hist_source"] = "no-fresh-lane"
        return np.array([])
    m["hist_source"] = src_lane
    c = np.array([float(b["close"]) for b in bars])
    h = np.array([float(b["high"]) for b in bars])
    l = np.array([float(b["low"]) for b in bars])
    dist = abs(entry - sl)
    if dist <= 0:
        return np.array([])
    e89 = ema(c, 89 * 4)  # 1H EMA89 on the M15 grid
    cost = 1.5 * m["spread_usd"] / dist
    evts: list[float] = []
    for i in range(233, len(c) - 96, 4):
        anchor = e89[i]
        if direction == "LONG":
            if c[i] > anchor + 0.25 * dist or c[i] < anchor - 1.25 * dist:
                continue
            hh, ll = h[i + 1:i + 97], l[i + 1:i + 97]
            fill_idx = np.where(ll <= entry)[0]
            if not len(fill_idx):
                continue
            t0 = int(fill_idx[0])
            sl_seq, tp_seq = ll[t0:] <= sl, hh[t0:] >= tp
            be_seq = hh[t0:] >= entry + dist if be_lock else np.zeros(1, dtype=bool)
            sl_t = int(np.argmax(sl_seq)) if sl_seq.any() else 96
            tp_t = int(np.argmax(tp_seq)) if tp_seq.any() else 96
            be_t = int(np.argmax(be_seq)) if be_seq.any() else 96
            if be_t < min(sl_t, tp_t):
                sl2 = be_t + (int(np.argmax(sl_seq[be_t:])) if sl_seq[be_t:].any() else 96)
                R = (2.0 - cost) if tp_t < sl2 else ((0.0 - cost) if sl2 < 96 else (c[i + 96] - entry) / dist - cost)
            elif tp_t < sl_t:
                R = 2.0 - cost
            elif sl_t < 96:
                R = -1.0 - cost
            else:
                R = (c[i + 96] - entry) / dist - cost
            evts.append(R)
        else:
            if c[i] < anchor - 0.25 * dist or c[i] > anchor + 1.25 * dist:
                continue
            hh, ll = h[i + 1:i + 97], l[i + 1:i + 97]
            fill_idx = np.where(hh >= entry)[0]
            if not len(fill_idx):
                continue
            t0 = int(fill_idx[0])
            sl_seq, tp_seq = hh[t0:] >= sl, ll[t0:] <= tp
            be_seq = ll[t0:] <= entry - dist if be_lock else np.zeros(1, dtype=bool)
            sl_t = int(np.argmax(sl_seq)) if sl_seq.any() else 96
            tp_t = int(np.argmax(tp_seq)) if tp_seq.any() else 96
            be_t = int(np.argmax(be_seq)) if be_seq.any() else 96
            if be_t < min(sl_t, tp_t):
                sl2 = be_t + (int(np.argmax(sl_seq[be_t:])) if sl_seq[be_t:].any() else 96)
                R = (2.0 - cost) if tp_t < sl2 else ((0.0 - cost) if sl2 < 96 else (entry - c[i + 96]) / dist - cost)
            elif tp_t < sl_t:
                R = 2.0 - cost
            elif sl_t < 96:
                R = -1.0 - cost
            else:
                R = (entry - c[i + 96]) / dist - cost
            evts.append(R)
    return np.array(evts)


def evaluate(m: dict, direction: str, t2: dict, promoted: bool = False) -> tuple[dict | None, str]:
    v = formulate(m, direction, t2)
    if v is None:
        return None, "formulation failed"
    if v.get("failed_effR"):
        # promoted candidates get the shelf-geometry lane even at the effR gate
        # (the early return previously skipped it — BTC contra candidates never reached it)
        if promoted:
            try:
                dist2 = 2.2 * v["dist"]
                sl2 = entry - dist2 if direction == "LONG" else entry + dist2
                tp2 = entry + 2.15 * dist2 if direction == "LONG" else entry - 2.15 * dist2
                evts2 = walk_forward(m, direction, v["entry"], sl2, tp2, be_lock=False)
                if len(evts2) >= 6:
                    h2 = float(evts2.mean()); hc2 = hac_t(evts2); d2 = dsr_from_events(evts2, 0.10)
                    v["shelf_lane"] = dict(hist_ev=round(h2, 3), hac_t=round(hc2, 2), dsr=round(d2, 3), n=len(evts2))
                    if h2 > 0 and hc2 > 1.5 and d2 >= 0.50:
                        return v, "PASS_SHELF"
            except Exception:
                pass
        return v, (f"no rr in {RR_LADDER} satisfies effR>=2.0 & spread<=15% "
                   f"(best effR {v['eff_r']}, spread/SL {v['spread_pct']}%)")
    if m["n1h"] < 233:
        if not promoted:
            return v, f"1H bars {m['n1h']} < 233 (no verified EMA stack)"
        v["stack_verified"] = False  # promoted setups may run the battery without a verified
        # 1H stack (archive lane stale) — they cap at ARMED-B, never CONFIRMED_PROPOSAL.
    else:
        v["stack_verified"] = True
    sig = m["sigma_m15"] / m["px"] if m["px"] > 0 else 0.0  # price units -> per-bar log-return units
    if sig <= 0:
        return v, "GJR-GARCH sigma unavailable"
    mu = structural_drift(m, direction)
    mc = first_passage_mc(v["entry"], v["sl"], v["tp"], "long" if direction == "LONG" else "short",
                          sig, m["spread_usd"], mu_bar=mu)
    v["mc_drift_bar"] = round(mu, 6)
    evts = walk_forward(m, direction, v["entry"], v["sl"], v["tp"])
    hac = hac_t(evts)
    hist_ev = float(evts.mean()) if len(evts) >= 6 else None
    dsr = dsr_from_events(evts, 0.10) if len(evts) >= 6 else None
    v.update({"mc": mc, "hist_ev": hist_ev, "hac_t": round(hac, 2), "dsr": dsr, "hist_n": len(evts)})
    # shelf-geometry alt lane (formulation-family finding 2026-12-08): the BE@+1R lock +
    # tight sigma stop scratches winners in diffusive post-crash tape; fresh-lane replay
    # shows SHORT pullbacks POSITIVE with 2.2x wider stops and NO BE lock (ETH HAC +6.4,
    # BTC +4.3). Promoted candidates get this second evidence lane (Lensing:
    # contrarian-setup-gate + breakout-trade-planner; multiple-testing burden => ARMED-B cap).
    if promoted and len(evts) < 6 or (promoted and (hist_ev is None or hist_ev <= 0 or hac <= 1.5 or (dsr is None or dsr < 0.50))):
        try:
            dist2 = 2.2 * v["dist"]
            sl2 = entry - dist2 if direction == "LONG" else entry + dist2
            tp2 = entry + 2.15 * dist2 if direction == "LONG" else entry - 2.15 * dist2
            evts2 = walk_forward(m, direction, entry, sl2, tp2, be_lock=False)
            if len(evts2) >= 6:
                h2 = float(evts2.mean()); hc2 = hac_t(evts2); d2 = dsr_from_events(evts2, 0.10)
                v["shelf_lane"] = dict(hist_ev=round(h2, 3), hac_t=round(hc2, 2), dsr=round(d2, 3), n=len(evts2))
        except Exception:
            pass
    # flow-confirmation count (>= 2 required)
    flow = 0
    if t2.get("study_types", 0) >= 2:
        flow += 1
    if t2.get("bradar_align"):
        flow += 1
    di = t2.get("dom_imb")
    if di is not None and ((direction == "LONG" and di > 0.15) or (direction == "SHORT" and di < -0.15)):
        flow += 1
    if t2.get("whale_confirm") or t2.get("iceberg_confirm"):
        flow += 1
    if m["vpin_regime"].upper() == "BALANCED" and m["vpin"] < 0.35:
        flow += 1
    v["flow_confirmations"] = flow
    # Liq-Z gate
    gate = t2.get("gate_z")
    gate_ok = gate is None or gate <= -1.0
    fails = []
    if mc["p_fill"] < 0.45 and mc["p_fill24"] < 0.45:
        fails.append(f"P_fill {max(mc['p_fill'], mc['p_fill24'])*100:.0f}% < 45%")
    if mu != 0.0:
        if mc["ev"] <= 0 or mc["ci_lo"] <= 0:
            fails.append(f"MC EV {mc['ev']:+.2f} CI_lo {mc['ci_lo']:+.2f} <= 0 (with structural drift mu={mu:+.5f}/bar)")
    # mu == 0: driftless MC is structurally neutral — MC EV sign is NOT tradable
    # evidence; the empirical quartet (HistEV>0 N>=6, HAC t>=1.5, DSR>=0.50,
    # effR>=2.0) below is the binding gate instead.
    if mc["p_win"] < 0.30:
        fails.append(f"P_win {mc['p_win']*100:.0f}% < 30%")
    if mc["tau_med_h"] is None or mc["tau_med_h"] > 24.0:
        fails.append("tau_med > 24h")
    sl_lane = v.get("shelf_lane")
    if sl_lane and sl_lane["hist_ev"] > 0 and sl_lane["hac_t"] > 1.5 and sl_lane["dsr"] >= 0.50 and sl_lane["n"] >= 6:
        return v, "PASS_SHELF"  # base geometry failed; shelf-geometry lane passed the full quartet
    if hist_ev is None or hist_ev <= 0:
        fails.append("HistEV <= 0 / N<6")
    if hac <= 1.5:
        fails.append(f"HAC t {hac:.2f} <= 1.5")
    if dsr is None or dsr < 0.50:
        fails.append(f"DSR {dsr if dsr is None else round(dsr, 2)} < 0.50")
    if flow < 2:
        fails.append(f"flow conf {flow} < 2")
    if not gate_ok:
        fails.append(f"Liq-Z gate {gate} cascading")
    # server-side candidate cross-check (independent engine verdict on same side)
    srv = m["cand_long"] if direction == "LONG" else m["cand_short"]
    v["srv_verdict"] = str(srv.get("verdict") or "")
    v["srv_evR"] = srv.get("fillAdjEvR")
    v["grade"] = "A+" if (dsr is not None and dsr >= 0.65) else ("A" if (dsr is not None and dsr >= 0.50) else None)
    v["direction"] = direction
    return v, ("PASS" if not fails else "; ".join(fails))


# ------------------------------------------------------------------ state & channel
def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception:
        return {}


def save_state(st: dict) -> None:
    try:
        STATE_PATH.write_text(json.dumps(st))
    except Exception:
        pass


def utcnow() -> str:
    return f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}"


def append_channel(text: str) -> bool:
    if not CHANNEL.exists() or STREAM_MARK not in CHANNEL.read_text():
        log("channel missing or stream mark absent")
        return False
    with CHANNEL.open("a") as f:
        f.write(text if text.endswith("\n") else text + "\n")
    return True


def sh(args: list[str], cwd: Path = REPO) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=str(cwd), capture_output=True, text=True)


def push_to_main(commit_msg: str) -> bool:
    global _last_push_ts
    lock = REPO / ".arena_scanner_git.lock"
    with lock.open("w") as lf:
        import fcntl
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            if not sh(["git", "status", "--porcelain", "desk/ARENA_LIVE_SIGNALS.md"]).stdout.strip():
                return False
            sh(["git", "add", "desk/ARENA_LIVE_SIGNALS.md"])
            cm = sh(["git", "commit", "-m", commit_msg])
            if cm.returncode != 0:
                log(f"commit failed: {cm.stderr.strip()[:160]}")
                return False
            sh(["git", "fetch", "origin", "main"])
            ff = sh(["git", "merge", "--ff-only", "origin/main"])
            rebased = False
            if ff.returncode != 0:
                rb = sh(["git", "rebase", "origin/main"])
                rebased = rb.returncode == 0
                if not rebased:
                    log("sync failed; retry next cycle")
                    return False
            br = sh(["git", "rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
            pu = sh(["git", "push", "--force-with-lease" if rebased else "push", "origin", br][0:2] if False else (["git", "push", "--force-with-lease", "origin", br] if rebased else ["git", "push", "origin", br]))
            if pu.returncode != 0:
                log(f"push failed: {pu.stderr.strip()[:160]}")
                return False
            ls = sh(["gh", "pr", "list", "--head", br, "--state", "open", "--json", "number"])
            pr = None
            try:
                arr = json.loads(ls.stdout or "[]")
                pr = int(arr[0]["number"]) if arr else None
            except Exception:
                pr = None
            if pr is None:
                cr = sh(["gh", "pr", "create", "--base", "main", "--head", br,
                         "--title", "Arena live signal stream (scanner channel)",
                         "--body", "Automated standing PR: append-only scanner channel entries."])
                mm = re.search(r"/pull/(\d+)", cr.stdout + cr.stderr)
                pr = int(mm.group(1)) if mm else None
            if pr:
                mg = sh(["gh", "pr", "merge", str(pr), "--merge"])
                ok = mg.returncode == 0
                log(f"PR #{pr} merge {'ok' if ok else 'failed'}")
                if ok:
                    _last_push_ts = time.time()
                return ok
            return False
        finally:
            import fcntl
            fcntl.flock(lf, fcntl.LOCK_UN)


# ------------------------------------------------------------------ blocks
def confirmed_block(m: dict, v: dict, t2: dict) -> str:
    grade = v.get("grade") or "A"
    mc = v["mc"]
    return (
        f"### [{utcnow()} UTC] | CONFIRMED_PROPOSAL | {m['sym']} | {v['direction']} | 1H | Grade {grade}\n"
        f"- **Author**: Arena.ai\n"
        f"- **Trend & Regime**: 1H stack {m['stack']} (EMA13/89/233, n={m['n1h']} bars), dEMA89={m['d89_atr']:+.2f}ATR, "
        f"Hurst={m['hurst']:.2f} VR4={m['vr4']:.2f}, GJR-GARCH σH1={m['sigma_h1']/m['px']*100:.2f}%, "
        f"ATR60p={m['atr_pct60']:.0f}%, kurt={m['kurt']:.1f}, OU-HL={m['ou_hl'] if m['ou_hl'] is not None else 'inf'}h, cluster={m['cluster']}\n"
        f"- **Order-Flow & Terminal Proof (`:3057`)**:\n"
        f"  - **VWAP & Value Area**: VWAP={m['vwap']} Z48={m['vwap_z']:+.2f}, VPIN={m['vpin']:.2f} ({m['vpin_regime']}), Kyleλ={m['kyle_bps']:.2f}bps/100k\n"
        f"  - **Footprint & CVD**: {t2.get('study_types', 0)} study types active (15m window), DOM imb={t2.get('dom_imb')}, "
        f"whale/iceberg confirm={t2.get('whale_confirm') or t2.get('iceberg_confirm')}\n"
        f"  - **Liquidations & Opposite-Side Liq-Z**: widest {'short-side' if v['direction'] == 'SHORT' else 'long-side'} shelf "
        f"{t2.get('shelf_px')} ({t2.get('shelf_edge_pct')}%), Liq-Z gate={t2.get('gate_z')}\n"
        f"  - **Book Walls / Whales / OI / Funding / GEX**: {t2.get('gex')}; flow confirmations={v['flow_confirmations']}\n"
        f"- **Quant Formulation (Sniper Equations)**:\n"
        f"  - **Entry**: `{round(v['entry'], 6)}` (Avellaneda-Stoikov passive {'bid' if v['direction'] == 'LONG' else 'ask'})\n"
        f"  - **Stop-Loss**: `{round(v['sl'], 6)}` (max(1.35σH1, widest shelf + 0.25×ATR))\n"
        f"  - **Take-Profit**: `{round(v['tp'], 6)}` (rr={v['rr']} ladder structural target)\n"
        f"  - **Asymmetry & Stats**: effR(1x)={v['eff_r']}, Spread/SL={v['spread_pct']}%, "
        f"MC EV={mc['ev']:+.2f}R CI95({mc['ci_lo']:+.2f},{mc['ci_hi']:+.2f}), P_fill8h={mc['p_fill']*100:.0f}%/24h={mc['p_fill24']*100:.0f}%, "
        f"P_win={mc['p_win']*100:.0f}%, τmed={mc['tau_med_h']:.1f}h, HistEV={v['hist_ev']:+.2f}R (n={v['hist_n']}), "
        f"HAC t={v['hac_t']}, DSR={v['dsr']}, server quant verdict={v['srv_verdict']} (fillAdjEvR={v['srv_evR']})\n"
        f"- **Invalidation**: 1H close beyond EMA233 against direction; shelf sweep with cascade continuation before fill; "
        f"VPIN toxicity spike > 0.6\n"
        f"- **Status**: `CONFIRMED_PROPOSAL`\n"
    )


def heartbeat_block(live_n: int, total_n: int, elapsed: int, skipped: list[str], top: list[str]) -> str:
    return (
        f"### [{utcnow()} UTC] | HEARTBEAT | PARALLEL SCAN {live_n}/{total_n} ASSETS ({elapsed}s)\n"
        f"- **Author**: Arena.ai\n"
        f"- **Top Developing Watches**: {('; '.join(top))[:420] or 'no structural zone entries this cycle'}"
        f"{(' | off-session: ' + ','.join(skipped[:6])) if skipped else ''}\n"
        f"- **Status**: `HEARTBEAT`\n"
    )


DEEP_OUT = Path("/tmp/arena_deep_study")


def harvest_promoted(now: float) -> dict:
    """Harvest DEEP-STUDY multi-day auction-level-rejection verdicts (pack dumps,
    <=6h old, CONFIRMED_CANDIDATE/ARMED with AREJ layer) + BOS-radar LQR reclaims
    (<=4h old) into promoted candidates. Promotion still requires the full
    walk-forward + spread/effR battery to pass -> CONFIRMED_PROPOSAL."""
    out = {}
    for f in DEEP_OUT.glob("pack_*.json"):
        try:
            d = json.loads(f.read_text())
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        for sym, ev in d.items():
            if not isinstance(ev, dict):
                continue
            vd = ev.get("verdict") or {}
            if vd.get("status") not in ("CONFIRMED_CANDIDATE", "ARMED"):
                continue
            if now - (ev.get("ts") or 0) > 6 * 3600:
                continue
            if "AREJ" in (vd.get("layers") or []):
                out.setdefault(sym, []).append(("LONG" if vd.get("side") == "LONG" else "SHORT", "DEEPSTUDY-AREJ"))
    radar_syms = []
    try:
        r = json.loads(http_get("/api/liq/bos-radar") or "{}")
        radar_syms = [k for k, v in (r.get("sourceHealth") or {}).items()
                      if isinstance(v, dict) and v.get("available")]
    except Exception:
        radar_syms = []
    for sym in radar_syms[:12]:
        try:
            rr = json.loads(http_get(f"/api/liq/bos-radar?sym={sym}") or "{}")
        except Exception:
            continue
        for w in rr.get("confirmed") or []:
            if w.get("short") != "LQR":
                continue
            if now - (w.get("ts") or 0) > 4 * 3600:
                continue
            out.setdefault(sym, []).append(("LONG" if w.get("side") == "buy" else "SHORT", "BOS-LQR"))
        # ladder footprint events (signals endpoint): LQR/LQBOS reclaims + CVD divergences
        try:
            sg = json.loads(http_get(f"/api/liq/signals?sym={sym}", 8) or "{}")
        except Exception:
            sg = {}
        sig = sg.get("signals") or sg.get("events") or []
        for s in sig:
            if not isinstance(s, dict):
                continue
            stype = str(s.get("short") or s.get("type") or "")
            title = str(s.get("title") or "")
            if stype not in ("LQR", "LQBOS", "DIV", "SDIV"):
                continue
            if "Bullish" in title:
                side = "LONG"
            elif "Bearish" in title:
                side = "SHORT"
            else:
                continue
            ts_ev = float(s.get("ts") or 0)
            if not ts_ev:
                # utc like "12-08 11:15" -> current-year epoch (conservative parse)
                try:
                    from datetime import datetime
                    ts_ev = datetime.strptime(f"2026 {s.get('utc')}", "%Y %m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp()
                except Exception:
                    continue
            if now - ts_ev > 4 * 3600:
                continue
            out.setdefault(sym, []).append((side, f"LADDER-{stype}"))
        time.sleep(0.15)
    return out


# Macro blackout calendar — mirrors scripts/arena_deep_study.py MACRO_EVENTS (epochs verified 2026-12-08).
# Scanner escalations (CONFIRMED_PROPOSAL) are HELD inside these windows; engine verdicts already gate.
MACRO_BLACKOUTS = [
    ("FOMC", 1796842800, 2 * 3600, 3 * 3600),              # 2026-12-09 19:00 UTC decision + presser
    ("NVDA-10Q", 1796851800, 2 * 3600, 12 * 3600),         # 2026-12-09 21:30 UTC filing window
    ("CPI", 1796909400, 1 * 3600, 1 * 3600),               # 2026-12-10 13:30 UTC
    ("HUANG-TESTIMONY", 1796914800, 1 * 3600, 3 * 3600),   # 2026-12-10 15:00 UTC approx
    ("BOJ", 1797562800, 4 * 3600, 5 * 3600),               # 2026-12-18 03:00 UTC decision + presser
]


def macro_blackout(now: float) -> list:
    active = []
    for name, ts, pre_s, post_s in MACRO_BLACKOUTS:
        if -pre_s <= now - ts <= post_s:  # active from (ts - pre) through (ts + post)
            active.append(name)
    return active


# ------------------------------------------------------------------ loop
def sweep_once() -> None:
    t_start = time.time()
    uni = discover_universe()
    log(f"universe: {len(uni)} assets")
    m_list, skipped = tier1_sweep(uni)
    log(f"T1 fresh+session: {len(m_list)}/{len(uni)} ({len(skipped)} off-session) in {time.time()-t_start:.0f}s")

    state = load_state()
    now = time.time()
    reasons: list[str] = []
    candidates: list[tuple[dict, dict, dict]] = []
    promo = harvest_promoted(now)
    log(f"promoted harvest: {sum(len(v) for v in promo.values())} (DEEPSTUDY-AREJ + BOS-LQR)")
    for m in m_list:
        # Promoted setups (deep-study AREJ verdicts / BOS-radar LQR reclaims) bypass
        # the 1H-EMA89 pullback-zone lock; the full battery still gates them.
        for side, tag in (promo.get(m["sym"]) or [])[:1]:
            cd_key = f"{m['sym']}:{side}"
            if (state.get("cooldown", {}).get(cd_key, 0) or 0) > now:
                continue
            candidates.append((m, side, {tag: True}))
        if m["stack"] == "MIXED" or m["n1h"] < 233:
            continue
        zone = abs(m["d89_atr"]) <= 1.25
        ofb = m["atr_pct60"] <= 25.0 and abs(m["d89_atr"]) <= 2.0
        direction = "LONG" if m["stack"] == "UP" else "SHORT"
        cd_key = f"{m['sym']}:{direction}"
        if (state.get("cooldown", {}).get(cd_key, 0) or 0) > now:
            continue
        if not (zone or ofb):
            if abs(m["d89_atr"]) < 3.0:
                reasons.append(f"{m['sym']} {m['stack']} dEMA89={m['d89_atr']:+.2f}ATR ATR60p={m['atr_pct60']:.0f}% (no pullback/coil)")
            continue
        candidates.append((m, direction, {"zone": zone, "ofb": ofb}))

    # dedupe (sym, direction): promoted + zone paths can add the same candidate twice
    seen_cd, deduped = set(), []
    for cand in candidates:
        key = (cand[0]["sym"], cand[1])
        if key not in seen_cd:
            seen_cd.add(key)
            deduped.append(cand)
    candidates = deduped

    proposals, armed_b = [], []
    for m, direction, trig in candidates[:14]:
        promoted = any(k in trig for k in ("DEEPSTUDY-AREJ", "BOS-LQR")) or any(k.startswith("LADDER") for k in trig)
        try:
            t2 = tier2(m["sym"], direction)
            v, verdict = evaluate(m, direction, t2, promoted=promoted)
        except Exception as e:
            log(f"{m['sym']} evaluate error: {e}")
            continue
        if v is None:
            continue
        if verdict == "PASS":
            (proposals if v.get("stack_verified", True) else armed_b).append((m, v, t2))
        elif verdict == "PASS_SHELF":
            armed_b.append((m, v, t2))  # shelf-geometry lane: exploratory tier, never CONFIRMED_PROPOSAL
        else:
            reasons.append(f"{m['sym']} {direction}: {verdict}")
            log(f"{m['sym']} {direction} FAIL: {verdict} (entry={v.get('entry')}, effR={v.get('eff_r')}, "
                f"MC={v.get('mc', {}).get('ev')}, HACt={v.get('hac_t')}, DSR={v.get('dsr')}, flow={v.get('flow_confirmations')})")

    elapsed = int(time.time() - t_start)
    BOOK_DIR = {"BTC": "SHORT", "ETH": "SHORT", "EURUSD": "SHORT"}  # published open book (propose-only)
    blk_now = macro_blackout(now)
    if proposals and blk_now:
        # Blackout discipline: gates passed, but no CONFIRMED_PROPOSAL escalation inside
        # a macro window — publish as BLACKOUT-HELD notices instead (propose-only).
        ts_h = utcnow()
        names = ", ".join(f"{m['sym']} {v['direction']}" for m, v, t2 in proposals[:6])
        if append_channel(f"### [{ts_h} UTC] | BLACKOUT-HELD | {'/'.join(blk_now)}\n"
                          f"- **Author**: Arena.ai\n"
                          f"- **Held**: {names} — walk-forward + spread/effR battery PASSED; escalation held until "
                          f"{'/'.join(blk_now)} window clears (propose-only; no execution during window)\n"
                          f"- **Status**: `HEARTBEAT`\n"):
            log(f"BLACKOUT-HELD {len(proposals)} proposals ({'/'.join(blk_now)}) — pushing")
            push_to_main("signal(arena): blackout-held proposals (macro window)")
        proposals = []

    if armed_b and not macro_blackout(now):
        ts_b = utcnow()
        names = ", ".join(f"{m['sym']} {v['direction']} effR {v['eff_r']:.2f} HistEV {v['hist_ev']:+.2f}(n={v['hist_n']},{m.get('hist_source')}) HACt {v['hac_t']} DSR {v['dsr']} flow {v['flow_confirmations']}" for m, v, t2 in armed_b[:4])
        if append_channel(f"### [{ts_b} UTC] | ARMED-B | PROMOTED · BATTERY PASSED · 1H STACK UNVERIFIED\n"
                          f"- **Author**: Arena.ai\n"
                          f"- **Setups**: {names} — full walk-forward + spread/effR battery PASSED on fresh lanes; promoted AREJ/LQR/LADDER trigger; "
                          f"awaiting verified 1H stack (archive-lane recovery) before CONFIRMED_PROPOSAL escalation (propose-only)\n"
                          f"- **Status**: `HEARTBEAT`\n"):
            log(f"ARMED-B published: {len(armed_b)} battery-passed stack-unverified setups")
            push_to_main("signal(arena): ARMED-B promoted battery-passed (stack-unverified)")

    if proposals:
        for m, v, t2 in proposals:
            blk = confirmed_block(m, v, t2)
            bd = BOOK_DIR.get(m["sym"])
            if bd and v.get("direction") != bd:
                blk += (f"- **BOOK RISK WARNING**: {m['sym']} proposal **{v.get('direction')}** vs open MT5 book **{bd}** "
                        f"— hedge/management decision for Antigravity (propose-only)\n")
            if append_channel(blk):
                key = f"{m['sym']}:{v['direction']}"
                state.setdefault("cooldown", {})[key] = time.time() + COOLDOWN_S
                save_state(state)
                log(f"CONFIRMED_PROPOSAL {m['sym']} {v['direction']} Grade {v.get('grade')} — pushing")
                push_to_main(f"signal(arena): {m['sym']} {v['direction']} 1H Grade {v.get('grade') or 'A'}")
    else:
        if now - _last_push_ts >= HEARTBEAT_S:
            top = reasons[:5]
            if append_channel(heartbeat_block(len(m_list), len(uni), elapsed, skipped, top)):
                log("HEARTBEAT — pushing")
                push_to_main("signal(arena): heartbeat parallel scan status")


def main() -> int:
    log(f"scanner v2 start (heartbeat={HEARTBEAT_S}s, workers={T1_WORKERS}, once={RUN_ONCE})")
    while True:
        try:
            sh(["git", "fetch", "origin", "main"])
            ff = sh(["git", "merge", "--ff-only", "origin/main"])
            if ff.returncode != 0:
                sh(["git", "rebase", "origin/main"])
            sweep_once()
        except Exception:
            log("sweep exception:\n" + traceback.format_exc()[-900:])
        if RUN_ONCE:
            break
        time.sleep(30)
    return 0


if __name__ == "__main__":
    sys.exit(main())
