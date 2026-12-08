#!/usr/bin/env python3
"""Arena Deep Study Engine (v1) — endless multi-asset deep-study loop per operator
mandate (2026-12-08): mandatory parameters on every candidate across the full
universe, pack-cycled, freshness-gated, PROPOSE-ONLY.

Companion to scripts/arena_live_scanner.py (v2 battery stays authoritative for
CONFIRMED_PROPOSAL; this engine adds auction-level, footprint/flow, positioning,
cross-market and macro-blackout layers and publishes ARMED/CANDIDATE verdicts +
pack findings to desk/COUNCIL.md + desk/ARENA_LIVE_SIGNALS.md via the git lock).

Safety: every number from live :3057 + deterministic computation here; stale or
unavailable feeds are hard-labeled UNAVAILABLE, never fabricated; skills/lenses
cite-only; repo authority + PIT gates always win.
"""
from __future__ import annotations

import hashlib
import json
import math
import subprocess
import time
import urllib.error
import urllib.request
import concurrent.futures as cf
from datetime import datetime, timezone
from pathlib import Path

REPO = Path("/home/user/Trading-Strategies")
BASE = "http://localhost:3057"
OUT = Path("/tmp/arena_deep_study")
CBREAK_CONSEC_UNAVAILABLE = 12  # pack-level circuit breaker: N consecutive UNAVAILABLE -> skip rest of pack honestly
LOG = Path("/tmp/arena_deep_study.log")
STATE_PATH = Path("/tmp/arena_deep_state.json")
LOCK = REPO / ".arena_scanner_git.lock"
BRANCH = "arena/a39fe5c1-trading-strategies"
OUT.mkdir(parents=True, exist_ok=True)

FRESH_S = 900.0
PUSH_MIN_GAP_S = 300.0

# ---------------------------------------------------------------- macro calendar (UTC)
# Sources: desk/NARRATIVE_DEBATE_FORMULATION_20261208.md (web-cited).
# (name, epoch_utc, pre_blackout_s, post_blackout_s) — epochs verified 2026-12-08
MACRO_EVENTS = [
    ("FOMC", 1796842800, 2 * 3600, 3 * 3600),          # 2026-12-09 19:00 UTC decision (14:00 ET); presser to 3h
    ("NVDA-10Q", 1796851800, 2 * 3600, 12 * 3600),     # 2026-12-09 21:30 UTC filing window; reaction into next open
    ("CPI", 1796909400, 1 * 3600, 1 * 3600),            # 2026-12-10 13:30 UTC (08:30 ET BLS release)
    ("HUANG-TESTIMONY", 1796914800, 1 * 3600, 3 * 3600),  # 2026-12-10 15:00 UTC approx (closed-door House Intel)
    ("BOJ", 1797562800, 4 * 3600, 5 * 3600),            # 2026-12-18 03:00 UTC decision (12:00 JST); Ueda presser 06:00 UTC
]


def macro_blackout(now: float):
    active = []
    for name, ts, pre_s, post_s in MACRO_EVENTS:
        if -pre_s <= now - ts <= post_s:  # active from (ts - pre) through (ts + post)
            active.append(name)
    return active


# ---------------------------------------------------------------- helpers
def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime())}] {msg}"
    print(line, flush=True)
    with LOG.open("a") as f:
        f.write(line + "\n")


def f(x, d=None):
    try:
        v = float(x)
        return v if math.isfinite(v) else d
    except Exception:
        return d


def get(url, timeout=45):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return json.load(e)
        except Exception:
            return {"ok": False, "http": e.code}
    except Exception as e:
        return {"ok": False, "err": str(e)[:80]}


def ema(vals, n):
    if len(vals) < n:
        return None
    k = 2 / (n + 1)
    e = sum(vals[:n]) / n
    for v in vals[n:]:
        e = v * k + e * (1 - k)
    return e


def atr15(candles, n=48):
    use = candles[-n:] if len(candles) >= n else candles
    return sum(max(c["high"] - c["low"], 1e-12) for c in use) / max(len(use), 1)


def wait_fresh(sym, tf, win, tries=5):
    """Return (payload, age_s) or (payload, None) when no FRESH candles were ever seen.
    A non-None age ALWAYS means the chart passed the freshness gate. Patient backoff
    for upstream rate-limit windows (endless-loop discipline)."""
    bar = {"15m": 900, "1h": 3600, "4h": 14400}[tf]
    d = {"ok": False}
    for a in range(tries):
        d = get(f"{BASE}/api/liq/chart?sym={sym}&tf={tf}&window={win}")
        c = d.get("candles") or []
        if c and time.time() - c[-1]["time"] <= bar * 1.1 + 150:
            return d, int(time.time() - c[-1]["time"])
        time.sleep(3.0 + 3.0 * a)
    return d, None


def session_profile(candles, bw):
    if not candles:
        return None
    lo = min(c["low"] for c in candles)
    hi = max(c["high"] for c in candles)
    if hi <= lo:
        return None
    nb = max(8, min(240, int((hi - lo) / bw) + 1))
    width = (hi - lo) / nb
    vol = [0.0] * nb
    for c in candles:
        q = f(c.get("qvol"), 0.0)
        i0 = max(0, min(nb - 1, int((c["low"] - lo) / width)))
        i1 = max(0, min(nb - 1, int((c["high"] - lo) / width)))
        w = 1.0 / (i1 - i0 + 1)
        for i in range(i0, i1 + 1):
            vol[i] += q * w
    poc_i = max(range(nb), key=lambda i: vol[i])
    tot = sum(vol) or 1.0
    acc = vol[poc_i]
    li = hi_i = poc_i
    while acc < 0.70 * tot and (li > 0 or hi_i < nb - 1):
        dn = vol[li - 1] if li > 0 else -1.0
        up = vol[hi_i + 1] if hi_i < nb - 1 else -1.0
        if up >= dn:
            hi_i += 1
            acc += up
        else:
            li -= 1
            acc += dn
    return dict(poc=lo + (poc_i + 0.5) * width, vah=lo + (hi_i + 1) * width,
                val=lo + li * width, hi=hi, lo=lo)


def vwap_bands(candles):
    """Session VWAP ±1/2/3 sigma (volume-weighted, per UTC day) + Z of last close."""
    if not candles:
        return None
    day = datetime.fromtimestamp(candles[-1]["time"], tz=timezone.utc).strftime("%Y-%m-%d")
    seg = [c for c in candles
           if datetime.fromtimestamp(c["time"], tz=timezone.utc).strftime("%Y-%m-%d") == day]
    if len(seg) < 4:
        return None
    pv = qv = 0.0
    for c in seg:
        tp = (c["high"] + c["low"] + c["close"]) / 3.0
        q = f(c.get("qvol"), 0.0) or 0.0
        pv += tp * q
        qv += q
    if qv <= 0:
        return None
    vwap = pv / qv
    var = sum(f(c.get("qvol"), 0.0) * ((c["high"] + c["low"] + c["close"]) / 3.0 - vwap) ** 2 for c in seg) / qv
    sd = math.sqrt(max(var, 1e-18))
    last = candles[-1]["close"]
    return dict(vwap=vwap, sd=sd, z=(last - vwap) / sd, day=day,
                bands={f"+{k}": vwap + k * sd for k in (1, 2, 3)}
                      | {f"-{k}": vwap - k * sd for k in (1, 2, 3)})


def footprint_metrics(candles, hours=6):
    """Deterministic kline footprint: delta, cum-delta, taker%, absorption, imbalance bins."""
    use = [c for c in candles if c["time"] >= candles[-1]["time"] - hours * 3600]
    if len(use) < 8:
        return None
    tot_buy = tot_sell = 0.0
    deltas, bars_poc_step = [], []
    imb_bull = imb_bear = 0
    for c in use:
        q = f(c.get("qvol"), 0.0) or 0.0
        tb = f(c.get("takerBuyQvol"), 0.0) or 0.0
        buy, sell = tb, max(q - tb, 0.0)
        tot_buy += buy
        tot_sell += sell
        deltas.append(buy - sell)
        # 300%-imbalance proxy inside the bar: single-bar taker dominance
        if q > 0:
            ratio = buy / max(sell, 1e-12)
            if ratio >= 3.0:
                imb_bull += 1
            elif sell / max(buy, 1e-12) >= 3.0:
                imb_bear += 1
    cum = 0.0
    cum_series = []
    for d in deltas:
        cum += d
        cum_series.append(cum)
    last3 = sum(deltas[-3:])
    # absorption: high volume at bar extreme with small body (stalling) in last 6 bars
    absorb_up = absorb_dn = 0
    for c in use[-6:]:
        q = f(c.get("qvol"), 0.0) or 0.0
        rng = max(c["high"] - c["low"], 1e-12)
        body = abs(c["close"] - c["open"])
        if q > 1.5 * (sum(f(x.get("qvol"), 0.0) or 0.0 for x in use[-20:]) / 20) and body / rng < 0.35:
            if c["close"] >= c["open"]:
                absorb_up += 1
            else:
                absorb_dn += 1
    d24 = deltas and sum(deltas) or 0.0
    return dict(vol_buy=tot_buy, vol_sell=tot_sell,
                delta_pct=100 * (tot_buy - tot_sell) / max(tot_buy + tot_sell, 1e-12),
                cum_delta_last=cum_series[-1] if cum_series else 0.0,
                cum_delta_slope3=last3, imb_bull=imb_bull, imb_bear=imb_bear,
                absorb_up=absorb_up, absorb_dn=absorb_dn,
                taker_buy_pct=100 * tot_buy / max(tot_buy + tot_sell, 1e-12))


def rejection_scan(candles, levels, eps, hours=72):
    cut = candles[-1]["time"] - hours * 3600
    agg = {}
    consec = {px: 0 for px in levels}
    accepted = {}
    for x in (c for c in candles if c["time"] >= cut):
        cl = f(x["close"], 0.0)
        for px, names in levels.items():
            if x["high"] >= px + eps and cl < px:
                for nm in names:
                    a = agg.setdefault((px, nm, "REJ_UP"), dict(n=0, exc=0.0, last=0))
                    a["n"] += 1
                    a["exc"] = max(a["exc"], x["high"] - px)
                    a["last"] = max(a["last"], x["time"])
            elif x["low"] <= px - eps and cl > px:
                for nm in names:
                    a = agg.setdefault((px, nm, "REJ_DOWN"), dict(n=0, exc=0.0, last=0))
                    a["n"] += 1
                    a["exc"] = max(a["exc"], px - x["low"])
                    a["last"] = max(a["last"], x["time"])
            consec[px] = consec[px] + 1 if cl > px else (consec[px] - 1 if cl < px else 0)
            if abs(consec[px]) >= 3 and px not in accepted:
                accepted[px] = ("ABOVE" if consec[px] > 0 else "BELOW", x["time"])
    out = []
    for (px, nm, dirn), a in sorted(agg.items(), key=lambda kv: -kv[1]["last"]):
        acc = accepted.get(px)
        if acc and acc[1] > a["last"]:
            continue
        out.append(dict(level=nm, px=px, dirn=dirn, n=a["n"], age_h=round((time.time() - a["last"]) / 3600, 1)))
    return out[:12], sorted([dict(px=px, side=s, age_h=round((time.time() - t) / 3600, 1))
                             for px, (s, t) in accepted.items()], key=lambda a: a["age_h"])[:6]


def oi_quadrant(state, sym, oi_now, px_now):
    """ΔOI × Δpx quadrant from engine-owned per-cycle memory."""
    prev = state.get("oi", {}).get(sym)
    state.setdefault("oi", {})[sym] = [oi_now, px_now, time.time()]
    if not prev or (time.time() - prev[2]) > 6 * 3600:
        return None
    d_oi = oi_now - prev[0]
    d_px = px_now - prev[1]
    if abs(d_oi) < 1e-12 or abs(d_px) < 1e-12:
        return "FLAT"
    if d_oi > 0 and d_px > 0:
        return "NEW_LONGS"
    if d_oi > 0 and d_px < 0:
        return "NEW_SHORTS"
    if d_oi < 0 and d_px > 0:
        return "SHORT_COVERING"
    return "LONG_LIQUIDATION"


# ---------------------------------------------------------------- pack definitions
def load_universe():
    """Parse (sym, assetClass) from ASSET_GROUPS items + curated extras."""
    import re
    txt = (REPO / "liquidation_terminal/ui/src/types/terminal.ts").read_text()
    start = txt.index("export const ASSET_GROUPS")
    end = txt.index("ASSET_GROUPS.flatMap")
    block = txt[start:end]
    pairs = re.findall(r'\{\s*sym:\s*"([A-Z0-9+\-=]+)"[^}]*assetClass:\s*"([a-z]+)"', block)
    by_class = {}
    for sym, cls in pairs:
        by_class.setdefault(cls, []).append(sym)
    curated = []
    cpath = REPO / "src/lib/universe/curated.ts"
    if cpath.exists():
        cblock = cpath.read_text()
        m = re.search(r"export const CURATED[^=]*=\s*\[(.*?)\n\]", cblock, re.S)
        if m:
            curated = re.findall(r'\{\s*sym:\s*"([A-Z0-9+\-=]+)"', m.group(1))
    return by_class, curated


CRYPTO_CORE = ["BTC", "ETH", "SOL", "XRP", "BNB", "DOGE"]
CRYPTO_EXT_EXTRA = ["LINK", "ADA", "AVAX"]
_CURATED_SYMS_CACHE = None


def _curated_syms() -> set:
    global _CURATED_SYMS_CACHE
    if _CURATED_SYMS_CACHE is None:
        try:
            _, cur = load_universe()
            _CURATED_SYMS_CACHE = set(cur)
        except Exception:
            _CURATED_SYMS_CACHE = set()
    return _CURATED_SYMS_CACHE


# Crypto-derivative probes (GEX/DOM/tape/whales/icebergs) for core + extras + curated perps.
# Curated index/macro composites are excluded -> honest non-crypto lanes (no fabricated GEX/DOM).
_CURATED_NONPERP = {"SPX500", "UKO", "NDX100", "JP225", "DE40", "US30", "UK100", "FRA40", "NAS100"}
CRYPTO_SET = (set(CRYPTO_CORE) | set(CRYPTO_EXT_EXTRA) | _curated_syms()) - _CURATED_NONPERP


def build_packs():
    by_class, curated = load_universe()
    core = set(by_class.get("crypto", []))
    # ENTIRE-universe mandate: full curated list (231) + full asset classes, no caps.
    curated_extra = [s for s in curated if s not in core]
    packs = {
        "CRYPTO_CORE": CRYPTO_CORE,
        "CRYPTO_EXT": list(dict.fromkeys(
            [s for s in by_class.get("crypto", []) if s not in CRYPTO_CORE] + CRYPTO_EXT_EXTRA + curated_extra
        )),
        "COMMODITIES": by_class.get("commodity", []),
        "INDICES": by_class.get("index", []),
        "EQUITIES": list(dict.fromkeys(by_class.get("equity", [])
            + [s for s in ("NVDA", "TSLA", "MSTR", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "AMD", "AVGO") if s not in by_class.get("equity", [])])),
        "FX": by_class.get("forex", []),
    }
    return {k: v for k, v in packs.items() if v}


# ---------------------------------------------------------------- per-symbol deep eval
def deep_eval(sym, state):
    p = {}
    p["c15"], a15 = wait_fresh(sym, "15m", "7d", tries=3)
    if a15 is None:
        return dict(sym=sym, available=False, reason="15m stale/unavailable")
    p["c15_age"] = a15
    p["quant"] = get(f"{BASE}/api/liq/quant?sym={sym}&tf=15m&window=7d")
    time.sleep(0.15)
    p["sweept"] = get(f"{BASE}/api/liq/sweep-timing?sym={sym}")
    time.sleep(0.15)
    p["live"] = get(f"{BASE}/api/liq/live?sym={sym}")
    time.sleep(0.15)
    p["confl"] = get(f"{BASE}/api/liq/confluence?sym={sym}")
    time.sleep(0.15)
    if sym in CRYPTO_SET:
        p["gex"] = get(f"{BASE}/api/liq/gex?sym={sym}")
        p["dom"] = get(f"{BASE}/api/liq/dom?sym={sym}&levels=10")
        p["tape"] = get(f"{BASE}/api/liq/tape?sym={sym}&limit=120&min_usd=5000")
        p["whales"] = get(f"{BASE}/api/liq/whales?sym={sym}&limit=20&min_usd=25000")
        p["icebergs"] = get(f"{BASE}/api/liq/icebergs?sym={sym}&limit=20&min_usd=5000")
        time.sleep(0.15)
    p["c1h"], p["c1h_age"] = wait_fresh(sym, "1h", "30d", tries=2)
    p["c4h"], p["c4h_age"] = wait_fresh(sym, "4h", "30d", tries=2)

    c = (p["c15"]).get("candles") or []
    closes = [f(x["close"], 0.0) for x in c]
    last = closes[-1]
    A = atr15(c)
    bw = max(A * 0.15, 1e-12)

    e15 = {n: ema(closes, n) for n in (13, 89, 233)}
    st15 = "UP" if (e15[13] and e15[89] and e15[233] and e15[13] > e15[89] > e15[233]) else (
        "DOWN" if (e15[13] and e15[89] and e15[233] and e15[13] < e15[89] < e15[233]) else "MIXED")
    c1 = (p.get("c1h") or {}).get("candles") or []
    c1_age = p.get("c1h_age")
    cl1 = [f(x["close"], 0.0) for x in c1] if (c1 and c1_age is not None and c1_age <= 4110) else []
    if len(cl1) >= 240:
        e1 = {n: ema(cl1, n) for n in (13, 89, 233)}
        st1 = "UP" if e1[13] > e1[89] > e1[233] else ("DOWN" if e1[13] < e1[89] < e1[233] else "MIXED")
        h1_src = "30d-fresh"
    else:
        rs = [closes[i:i + 4][-1] for i in range(0, len(closes) - 3, 4)]
        e1 = {n: ema(rs, n) for n in (13, 89)}
        st1 = "DERIVED" if (e1.get(13) and e1.get(89)) else "UNAVAILABLE"
        h1_src = "derived-15m"

    # 4H stack (30d window = 180 bars; EMA13/89 only, EMA233 UNAVAILABLE at this depth)
    c4 = (p.get("c4h") or {}).get("candles") or []
    c4_age = p.get("c4h_age")
    cl4 = [f(x["close"], 0.0) for x in c4] if (c4 and c4_age is not None and c4_age <= 14400 * 1.1 + 150) else []
    if len(cl4) >= 90:
        e4 = {n: ema(cl4, n) for n in (13, 89)}
        st4 = "UP" if e4[13] > e4[89] else ("DOWN" if e4[13] < e4[89] else "MIXED")
        h4_src = "4h-fresh"
    else:
        st4, h4_src, e4 = "UNAVAILABLE", None, {}

    q = p.get("quant") or {}
    reg = q.get("regime") or {}
    vol = q.get("volatility") or {}
    mic = q.get("microstructure") or {}
    ou = reg.get("ouHalfLife") or {}

    # auction profiles
    sessions = {}
    for x in c:
        k = datetime.fromtimestamp(x["time"], tz=timezone.utc).strftime("%Y-%m-%d")
        sessions.setdefault(k, []).append(x)
    keys = sorted(sessions.keys())
    profs = {k: session_profile(sessions[k], bw) for k in keys if len(sessions[k]) >= 4}
    profs = {k: v for k, v in profs.items() if v}
    tk = keys[-1] if keys and keys[-1] in profs else None
    prior = [k for k in keys if k in profs and k != tk][-5:]
    today = profs.get(tk)
    prior_sess = profs.get(prior[-1]) if prior else None
    weekly = session_profile([x for k in prior for x in sessions[k]], bw) if prior else None
    # IB (first 2 session bars), poor extremes / single-print proxy, dPOC migration
    ib = poor = spx = migr = None
    if tk and tk in sessions:
        seg = sessions[tk]
        ib_bars = seg[:2]
        if ib_bars:
            ib = dict(h=max(x["high"] for x in ib_bars), l=min(x["low"] for x in ib_bars))
        if seg and today:
            tol = 0.10 * A
            hi_n = sum(1 for x in seg if x["high"] >= today["hi"] - tol)
            lo_n = sum(1 for x in seg if x["low"] <= today["lo"] + tol)
            poor = dict(poor_high=hi_n <= 2, poor_low=lo_n <= 2, hi_touch=hi_n, lo_touch=lo_n)
            spx = dict(sp_top=hi_n, sp_bot=lo_n, unfinished=poor["poor_high"] or poor["poor_low"])
        if today and prior_sess:
            d = today["poc"] - prior_sess["poc"]
            migr = "UP" if d > 0.25 * bw * 10 else ("DOWN" if d < -0.25 * bw * 10 else "FLAT")
    monthly = session_profile([x for k in keys for x in sessions[k]], bw) if keys else None
    naked = []
    for i, k in enumerate(prior):
        poc = profs[k]["poc"]
        later = [sessions[j] for j in prior[i + 1:] + ([tk] if tk else [])]
        if not any(min(x["low"] for x in seg) <= poc <= max(x["high"] for x in seg) for seg in later if seg):
            naked.append((k[-5:], poc))
    levels = {}
    def add(nm, px):
        if px and math.isfinite(px) and px > 0:
            levels.setdefault(round(px, 10), []).append(nm)
    for k in prior:
        pr = profs[k]
        t = k[-5:]
        add(f"PD{t}-POC", pr["poc"]); add(f"PD{t}-VAH", pr["vah"]); add(f"PD{t}-VAL", pr["val"])
        add(f"PD{t}-HIGH", pr["hi"]); add(f"PD{t}-LOW", pr["lo"])
    if weekly:
        add("wPOC", weekly["poc"]); add("wVAH", weekly["vah"]); add("wVAL", weekly["val"])
    if monthly:
        add("mPOC", monthly["poc"]); add("mVAH", monthly["vah"]); add("mVAL", monthly["val"])
    for t, poc in naked:
        add(f"nPOC({t})", poc)
    if today:
        add("dPOC", today["poc"]); add("dVAH", today["vah"]); add("dVAL", today["val"])
    st = p.get("sweept") or {}
    for w2 in (st.get("short_walls_above") or [])[:3]:
        add("LIQ-WALL-S", f(w2.get("wall_price")))
    for w2 in (st.get("long_walls_below") or [])[:3]:
        add("LIQ-WALL-L", f(w2.get("wall_price")))
    gex = p.get("gex") or {}
    gex_ok = bool(gex.get("available"))
    if gex_ok:
        for key, fld in (("GEX-FLIP", "gammaFlipPrice"), ("MAX-PAIN", "maxPain"),
                         ("N1", "n1Price"), ("N2", "n2Price"), ("P1", "p1Price"),
                         ("1D-MAX", "oneDMax"), ("1D-MIN", "oneDMin")):
            add(key, f(gex.get(fld)))
    lm = ((p.get("confl") or {}).get("timeframes") or {}).get("15m") or {}
    ov = lm.get("overview") or {}
    add("LIQ-MAX-SHORT", f(ov.get("maxShortPrice")))
    add("LIQ-MAX-LONG", f(ov.get("maxLongPrice")))
    rejs, accepts = rejection_scan(c, levels, max(A * 0.03, 1e-12))
    vb = vwap_bands(c)
    fp = footprint_metrics(c, hours=6)

    # derivatives / positioning
    lv = p.get("live") or {}
    oi = f(lv.get("liveOiCoin"))
    quad = oi_quadrant(state, sym, oi, last) if oi else None
    tp = p.get("tape") or {}
    evs = tp.get("events") or []
    liq_spike = None
    if evs:
        long_usd = sum(e["usd"] for e in evs if e.get("side") == "long")
        short_usd = sum(e["usd"] for e in evs if e.get("side") == "short")
        liq_spike = dict(n=len(evs), long_usd=long_usd, short_usd=short_usd,
                         dominant="SHORT" if short_usd > long_usd else ("LONG" if long_usd > short_usd else None))
    dom = p.get("dom") or {}
    race = st.get("dual_wall_first_passage_race") or {}
    cands = []
    for cc in (q.get("candidates") or []):
        if isinstance(cc, dict):
            eff = f(cc.get("effR"))
            if eff is not None and eff <= 3.0:
                cands.append(dict(side=cc.get("side"), entry=f(cc.get("entry")), effR=eff))
    sigs = get(f"{BASE}/api/liq/signals?sym={sym}&tf=15m&window=3d") if len(c) > 100 else {"ok": False}
    sig_n = len((sigs or {}).get("signals") or []) if sigs.get("ok") else None

    cvd = [f(x.get("cvd"), 0.0) for x in c]
    d24 = cvd[-1] - cvd[-25] if len(cvd) > 25 else 0.0
    p24 = last - closes[-25] if len(closes) > 25 else 0.0
    cvd_div = "BULL" if (p24 < 0 and d24 > 0) else ("BEAR" if (p24 > 0 and d24 < 0) else "ALIGNED" if p24 * d24 > 0 else "FLAT")

    # confluence scoring for the two directional theses
    def score(side):
        want = "UP" if side == "LONG" else "DOWN"
        layers = []
        if st15 == want:
            layers.append("T15")
        if st4 == want:
            layers.append("T4H")
        if st1 == want:
            layers.append("T1H")
        elif st1 == "DERIVED" and e1.get(13) and e1.get(89) and (
                (e1[13] > e1[89]) if want == "UP" else (e1[13] < e1[89])):
            layers.append("T1H~")
        reg_label = reg.get("label") or ""
        if want == "UP" and reg_label in ("PERSISTENT_TREND", "MEAN_REVERTING") and (f(reg.get("hurst")) or 1) < 0.55:
            pass
        if want == "DOWN" and reg_label == "PERSISTENT_TREND" and (f(reg.get("hurst")) or 0) > 0.55:
            layers.append("REGIME")
        if fp:
            if (want == "UP" and fp["delta_pct"] > 2 and fp["absorb_up"] >= 1) or (
                    want == "DOWN" and fp["delta_pct"] < -2 and fp["absorb_dn"] >= 1):
                layers.append("FLOW")
            if (want == "UP" and fp["imb_bull"] >= 2) or (want == "DOWN" and fp["imb_bear"] >= 2):
                layers.append("IMB")
        if cvd_div == ("BULL" if want == "UP" else "BEAR"):
            layers.append("CVDDIV")
        if quad in (("NEW_LONGS", "SHORT_COVERING") if want == "UP" else ("NEW_SHORTS", "LONG_LIQUIDATION")):
            layers.append("OIQ")
        if liq_spike and liq_spike["dominant"] == ("SHORT" if want == "UP" else "LONG"):
            layers.append("LIQSPIKE")
        fresh_rej = [r for r in rejs if r["age_h"] <= 8 and r["n"] >= 4]
        if side == "SHORT" and any(r["dirn"] == "REJ_UP" and r["px"] > last for r in fresh_rej):
            layers.append("AREJ")
        if side == "LONG" and any(r["dirn"] == "REJ_DOWN" and r["px"] < last for r in fresh_rej):
            layers.append("AREJ")
        if vb and ((want == "UP" and vb["z"] < -1.5) or (want == "DOWN" and vb["z"] > 1.5)):
            layers.append("VWAPZ")
        race_fav = race.get("favored_first_sweep")
        if race_fav == ("SHORT_WALL_ABOVE" if want == "DOWN" else "LONG_WALL_BELOW"):
            layers.append("RACE")
        if dom and dom.get("available"):
            imb = f(dom.get("imbalancePct")) or 0.0
            if (want == "UP" and imb > 15) or (want == "DOWN" and imb < -15):
                layers.append("DOM")
        if gex_ok:
            flip = f(gex.get("gammaFlipPrice"))
            if flip and ((want == "DOWN" and last < flip) or (want == "UP" and last > flip)):
                layers.append("GEX")
        return layers

    long_layers = score("LONG")
    short_layers = score("SHORT")
    blackout = macro_blackout(time.time())

    # sweep-timing forensic quality gate: endpoint can return walls computed on STALE
    # price references (observed: BTC walls 58-64k vs live 47.8k post-crash, degraded:true)
    # -> silently wrong forensics. Wall-vs-spot divergence >25% or degraded flag => RACE off.
    _sw = p.get("sweept") or {}
    _walls_px = [w.get("wall_price") for w in ((_sw.get("short_walls_above") or []) + (_sw.get("long_walls_below") or []))[:4]]
    st_race_ok = (not _sw.get("degraded")) and bool(_walls_px) and all(
        wp is None or not last or abs(float(wp) / float(last) - 1.0) <= 0.25 for wp in _walls_px)
    return dict(
        sym=sym, available=True, spot=last,
        cut=time.strftime("%H:%M", time.gmtime(c[-1]["time"])), c15_age=a15,
        ema15=st15, ema1h=st1, h1_src=h1_src,
        regime=reg.get("label"), hurst=f(reg.get("hurst")), vr4=f(reg.get("vr4")),
        ou_hl=f(ou.get("halfLifeHours") or ou.get("hours")),
        annV=f(vol.get("annVolPct")), atrPct=f(vol.get("atrPercentile60")),
        vpin=f(mic.get("vpinToxicity")), vpin_reg=mic.get("vpinRegime"),
        kyle=f(mic.get("kyleLambdaBpsPer100k")),
        ema4h=st4, h4_src=h4_src,
        ib=ib, poor=poor, sp=spx, dPocMigration=migr,
        micro=dict(whales=bool((p.get("whales") or {}).get("available")),
                   whales_n=len(((p.get("whales") or {}).get("orders") or [])),
                   icebergs=bool((p.get("icebergs") or {}).get("available")),
                   icebergs_n=len(((p.get("icebergs") or {}).get("events") or []))),
        unavailable=(["perp-vs-spot CVD", "25delta skew", "COT net positioning", "trade count/avg size (kline-based)"]
                     + (["sweep-timing walls stale/degraded"] if not st_race_ok else [])
                     + (["GEX"] if not gex_ok else [])),
        today={k: today[k] for k in ("poc", "vah", "val", "hi", "lo")} if today else None,
        weekly={k: weekly[k] for k in ("poc", "vah", "val")} if weekly else None,
        monthly={k: monthly[k] for k in ("poc", "vah", "val")} if monthly else None,
        naked=naked[:4], rejections=rejs, accepts=accepts,
        vwap=vb, fp=fp, quad=quad, funding=f(lv.get("fundingRatePct")),
        liq_spike=liq_spike, dom=dict(imb=f(dom.get("imbalancePct")), avail=bool(dom.get("available"))) if dom else None,
        race=dict(fav=(race.get("favored_first_sweep") if st_race_ok else None),
                  s=(f(race.get("forensic_short_first_prob")) if st_race_ok else None),
                  l=(f(race.get("forensic_long_first_prob")) if st_race_ok else None)),
        barrier=dict(
            P_win=race.get("forensic_short_first_prob"),
            walls=[dict(p=f(w.get("wall_price")), p24=f((w.get("sweep_prob") or {}).get("24h")),
                        urg=f(w.get("urgency_score")), eta_s=f(w.get("eta_countdown_sec")),
                        hazard=f(w.get("hazard_multiplier_vs_physics"))) for w in (st.get("short_walls_above") or [])[:2]]
            + [dict(p=f(w.get("wall_price")), p24=f((w.get("sweep_prob") or {}).get("24h")),
                    urg=f(w.get("urgency_score")), eta_s=f(w.get("eta_countdown_sec")),
                    hazard=f(w.get("hazard_multiplier_vs_physics"))) for w in (st.get("long_walls_below") or [])[:2]],
            EV_0="UNAVAILABLE", EV_drift="UNAVAILABLE"),
        walls_a=[dict(p=f(w.get("wall_price")), usd=f(w.get("zone_usd")), p24=f((w.get("sweep_prob") or {}).get("24h"))) for w in (st.get("short_walls_above") or [])[:2]],
        walls_b=[dict(p=f(w.get("wall_price")), usd=f(w.get("zone_usd")), p24=f((w.get("sweep_prob") or {}).get("24h"))) for w in (st.get("long_walls_below") or [])[:2]],
        gex=dict(regime=gex.get("regime"), flip=f(gex.get("gammaFlipPrice")), net=f(gex.get("netGexUsdPer1Pct")),
                 n1=f(gex.get("n1Price")), n2=f(gex.get("n2Price"))) if gex_ok else dict(avail=False),
        server_cands=cands[:3], sig_n=sig_n, cvd=dict(d24=d24, p24=p24, div=cvd_div),
        long_layers=long_layers, short_layers=short_layers,
        blackout=blackout,
    )


# ---------------------------------------------------------------- verdict + publish
_NARR_CACHE = {"t": 0.0, "bias": {}}


def narrative_bias() -> dict:
    """Load BIAS: lines from desk/NARRATIVE_BRIEF_LATEST.md (operator/agent-refreshed
    news+narrative layer; EMA trend is delayed, narrative leads). 60s TTL cache."""
    now = time.time()
    if now - _NARR_CACHE["t"] > 60:
        b = {}
        try:
            for ln in (REPO / "desk" / "NARRATIVE_BRIEF_LATEST.md").read_text().splitlines():
                if ln.startswith("BIAS:") and "=" in ln:
                    k, v = ln[5:].strip().split("=", 1)
                    b[k.strip().upper()] = v.strip().upper()
        except Exception:
            pass
        _NARR_CACHE.update(t=now, bias=b)
    return _NARR_CACHE["bias"]


def verdict(ev):
    if not ev.get("available"):
        return None
    has_t1 = "T1H" in ev["long_layers"] or "T1H~" in ev["long_layers"] or "T1H" in ev["short_layers"] or "T1H~" in ev["short_layers"]
    best_side = "LONG" if len(ev["long_layers"]) >= len(ev["short_layers"]) else "SHORT"
    layers = ev["long_layers"] if best_side == "LONG" else ev["short_layers"]
    n = len(layers)
    core = {"T15", "T1H", "T1H~", "T4H", "AREJ", "FLOW", "RACE", "OIQ"}
    has_core = len(core & set(layers)) >= 2
    status = None
    if n >= 5 and has_core and has_t1 and not ev["blackout"]:
        status = "CONFIRMED_CANDIDATE"  # pending scanner-v2 battery for CONFIRMED_PROPOSAL
    elif n >= 4 and has_core:
        status = "ARMED"
    elif n >= 3:
        status = "WATCH"
    if status is None:
        return None
    # narrative gate: EMA trend is DELAYED — the news/narrative layer leads. A setup
    # contradicting the asset's narrative bias (e.g. BTC LONG during a documented
    # short-covering rebound) needs one EXTRA layer for CONFIRMED_CANDIDATE.
    bias = narrative_bias().get(str(ev.get("sym") or "").upper(), "")
    bias_side = "SHORT" if ("BEAR" in bias or "SELL" in bias) else ("LONG" if ("BULL" in bias or "BUY" in bias) else None)
    contra = bool(bias_side and bias_side != best_side)
    if status == "CONFIRMED_CANDIDATE" and contra and n < 6:
        status = "ARMED"  # degraded: narrative-contradicting candidates need 6 layers
    return dict(side=best_side, status=status, layers=layers, n_layers=n,
                narr=bias or None, narr_contra=contra)


# ---------------------------------------------------------------- book awareness + diversification (propose-only)
BOOK_POS = {  # terminal sym -> open MT5 book direction (published desk book, 2026-12-08); None = direction not published
    "BTC": "SHORT", "ETH": "SHORT", "EURUSD": "SHORT", "XAU": "LONG_POSTFOMC",
    "GBPUSD": None, "AUDUSD": None, "USDCHF": None, "CADCHF": None, "CHFJPY": None, "FRA40": None, "UK100": None,
}
BOOK_OUTSIDE_UNIVERSE = ["CADCHF", "CHFJPY", "FRA40", "UK100"]  # not in :3057 ASSET_GROUPS - no live eval possible
NONUSD_X = {"EURGBP", "EURJPY", "GBPJPY", "AUDJPY", "EURCHF", "CADJPY", "NZDJPY", "EURAUD",
            "XAG", "XPT", "XPD", "NATGAS", "COPPER"}


def div_tag(sym: str) -> str:
    if sym in NONUSD_X:
        return "NONUSD_X"
    return "CRYPTO_BETA" if sym in globals().get("CRYPTO_SET", set()) else "USD_BETA"


def book_lines(verdicts: dict) -> list:
    out = []
    for sym, ev in verdicts.items():
        bd = BOOK_POS.get(sym)
        v = (ev or {}).get("verdict") if isinstance(ev, dict) else None
        if sym == "XAU":
            if v and v.get("side") == "LONG" and ev.get("blackout"):
                out.append("`BOOK` XAU LONG candidate exists but post-FOMC gate active - no action until blackout clears.")
            continue
        if not bd or not v or v.get("status") not in ("CONFIRMED_CANDIDATE", "ARMED"):
            continue
        if v["side"] != bd:
            out.append(f"`BOOK RISK WARNING` {sym} open {bd} vs engine {v['status']} {v['side']} "
                       f"(layers {'+'.join(v['layers'])}) - hedge/management decision for Antigravity (propose-only)")
        else:
            out.append(f"`BOOK` {sym} engine {v['status']} {v['side']} ALIGNED with open {bd} risk - add/hold zone only; invalidation stands.")
    return out

def git_publish(pack_name, lines, force=False):
    state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
    last_push = state.get("last_push", 0)
    now = time.time()
    if not lines and not force:
        return False
    if now - last_push < PUSH_MIN_GAP_S and not force:
        return False
    with LOCK.open("w") as lf:
        import fcntl
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
            ch = REPO / "desk" / "ARENA_LIVE_SIGNALS.md"
            with ch.open("a") as fch:
                if lines:
                    fch.write(f"### [{ts} UTC] | DEEP-STUDY | {pack_name} | " + " ; ".join(lines[:4]) + "\n")
                    fch.write("- **Author**: Arena.ai\n- **Status**: `HEARTBEAT`\n")
                else:
                    fch.write(f"- **[{ts} UTC] DEEP-STUDY HEARTBEAT**: {pack_name} cycle complete, no new candidates (gates honest). Status: `HEARTBEAT`\n")
            co = REPO / "desk" / "COUNCIL.md"
            with co.open("a") as fco:
                fco.write(f"\n### [{ts} UTC] · Arena.ai · DEEP-STUDY-PACK · {pack_name}\n")
                for ln in lines:
                    fco.write(f"- {ln}\n")
                if not lines:
                    fco.write(f"- Cycle complete; no new candidates passed gates (honest no-trade).\n")

            def sh(*a):
                return subprocess.run(a, cwd=REPO, capture_output=True, text=True)
            sh("git", "add", "desk/ARENA_LIVE_SIGNALS.md", "desk/COUNCIL.md")
            c = sh("git", "commit", "-m", f"signal(arena): deep-study pack {pack_name} — {len(lines)} findings")
            sh("git", "fetch", "origin", "main")
            ff = sh("git", "merge", "--ff-only", "origin/main")
            if ff.returncode != 0:
                sh("git", "rebase", "origin/main")
            pu = sh("git", "push", "origin", BRANCH)
            if pu.returncode == 0:
                pr = sh("gh", "pr", "create", "--base", "main", "--head", BRANCH,
                        "--title", f"Deep-study pack {pack_name} ({ts} UTC)",
                        "--body", f"Endless deep-study cycle output (operator mandate 2026-12-08). Pack: {pack_name}. Findings: {len(lines)}. PROPOSE-ONLY; freshness-gated; unavailable feeds labeled.")
                pr_url = (pr.stdout or "").strip().splitlines()[-1] if pr.stdout else ""
                mg = sh("gh", "pr", "merge", pr_url.rsplit("/", 1)[-1], "--merge") if pr_url else sh("true")
                log(f"push {pack_name}: commit={c.returncode} pr={pr_url.rsplit('/', 1)[-1] if pr_url else '-'} merge={mg.returncode}")
                state["last_push"] = now
            else:
                log(f"push {pack_name}: commit={c.returncode} push_failed")
        except Exception as e:
            log(f"git_publish error: {e}")
        finally:
            import fcntl
            fcntl.flock(lf, fcntl.LOCK_UN)
    STATE_PATH.write_text(json.dumps(state, indent=1))
    return True


def cycle(pack_name, syms, state):
    log(f"pack {pack_name}: {len(syms)} symbols")
    findings, armed, confirmed = [], [], []
    verdicts = {}
    consec_unavail = 0
    for sym in syms:
        try:
            ev = deep_eval(sym, state)
        except Exception as e:
            log(f"  {sym}: eval error {str(e)[:80]}")
            continue
        verdicts[sym] = ev
        (OUT / f"deep_{sym}.json").write_text(json.dumps(ev, indent=1, default=str))
        if not ev.get("available"):
            findings.append(f"`{sym}` UNAVAILABLE ({ev.get('reason')}) — labeled, not assumed.")
            consec_unavail += 1
            if consec_unavail >= CBREAK_CONSEC_UNAVAILABLE:
                remaining = len(syms) - len(verdicts)
                findings.append(f"**PACK DEGRADED EARLY**: {consec_unavail} consecutive UNAVAILABLE (upstream throttle window) — "
                                f"skipping remaining {remaining} symbols this round (NOT evaluated, honest); round-robin advances, re-poll next round.")
                log(f"pack {pack_name}: CIRCUIT BREAKER {consec_unavail}x UNAVAILABLE — {remaining} skipped")
                break
            continue
        consec_unavail = 0
        v = verdict(ev)
        ev["verdict"] = dict(v) if v else None
        ev["ts"] = time.time()
        tag = (f"`{sym}` {ev['spot']} [{ev['cut']}] e15={ev['ema15']} e1h={ev['ema1h']}({ev['h1_src']}) e4h={ev['ema4h']} "
               f"{ev['regime']} H={ev['hurst']} dPOC={(ev['today'] or {}).get('poc')} migr={ev.get('dPocMigration')} "
               f"poorH={(ev.get('poor') or {}).get('poor_high')} poorL={(ev.get('poor') or {}).get('poor_low')} "
               f"IB={(ev.get('ib') or {}).get('h')} vwapZ={(ev['vwap'] or {}).get('z')} dPct={(ev['fp'] or {}).get('delta_pct')} "
               f"OIQ={ev['quad']} wh={ev.get('micro',{}).get('whales')} race={ev['race']['fav']} div={div_tag(sym)} narr={(ev['verdict'] or {}).get('narr') or '-'}")
        if v:
            line = (f"{tag} -> **{v['status']} {v['side']}** layers={'+'.join(v['layers'])}"
                    f"{' [BLACKOUT ' + ','.join(ev['blackout']) + ']' if ev['blackout'] else ''}")
            findings.append(line)
            (confirmed if v["status"] == "CONFIRMED_CANDIDATE" else armed if v["status"] == "ARMED" else []).append(line)
            if v["status"] == "WATCH":
                armed.append(line.replace("**WATCH", "WATCH"))
        else:
            findings.append(tag + " -> no-trade (gates honest)")
        time.sleep(0.2)
    (OUT / f"pack_{pack_name}.json").write_text(json.dumps(verdicts, indent=1, default=str))
    findings.sort(key=lambda ln: 0 if "NONUSD_X" in ln else 1)  # prioritize uncorrelated setups
    warns = book_lines(verdicts)
    log(f"pack {pack_name}: findings={len(findings)} armed={len(armed)} confirmed={len(confirmed)} warns={len(warns)}")
    return findings, armed, confirmed, warns


def main():
    log("deep-study engine v1 start (endless)")
    packs = build_packs()
    log(f"packs: { {k: len(v) for k, v in packs.items()} }")
    state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
    names = list(packs.keys())
    i = int(state.get("pack_i", 0))  # strict round-robin cursor, persists across restarts
    while True:
        pk = names[i % len(names)]
        i += 1
        state["pack_i"] = i  # cursor advances BEFORE the pack runs: throttle/degraded/exception
        # on one pack can never trap the worker re-running pack 0.
        try:
            findings, armed, confirmed, warns = cycle(pk, packs[pk], state)
            force = bool(confirmed)
            lines = confirmed + armed + warns + findings[:6]
            n_unavail = sum(1 for ln in findings if "UNAVAILABLE" in ln)
            breaker = [ln for ln in findings if "PACK DEGRADED EARLY" in ln]
            degraded = n_unavail >= max(1, len(findings) - 1) or bool(breaker)
            # CONFIRMED/ARMED/BOOK-WARNING findings always publish, degraded window or not.
            priority = confirmed + armed + warns
            if priority:
                # Book warnings surface FIRST in the SIGNALS headline — most
                # action-critical for Antigravity; confirmed/armed follow.
                git_publish(pk, (warns + breaker + confirmed + armed + findings[:6])[:12], force=True)
                state["last_heartbeat"] = time.time()
            elif degraded:
                log(f"pack {pk}: DEGRADED WINDOW ({n_unavail}/{len(findings)} unavailable) - backing off 120s, round-robin advances")
                lines_dg = (breaker + findings[:4]) if breaker else []
                if lines_dg or time.time() - state.get("last_heartbeat", 0) > 1500:
                    git_publish(pk, lines_dg, force=True)
                    state["last_heartbeat"] = time.time()
                time.sleep(120)
            else:
                git_publish(pk, lines[:10], force=force)
                state["last_heartbeat"] = time.time()
        except Exception as e:
            log(f"cycle {pk} error: {str(e)[:160]}")
        STATE_PATH.write_text(json.dumps(state, indent=1))
        time.sleep(20)


if __name__ == "__main__":
    main()
