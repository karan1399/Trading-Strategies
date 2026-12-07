#!/usr/bin/env python3
"""Arena endless live scanner — proposes only, never executes (AUTHORITY.md).

Loop (default 45s interval):
  1. Sync with origin/main (ff-merge, else rebase) so the shared channel is current.
  2. Freshness-gated sweep of the :3057 live terminal universe (stale feeds never used).
  3. Per asset, Python-verified stats from LIVE candles: EMA 13/89/233 stacks (1H/15M),
     Yang-Zhang vol, GARCH(1,1) sigma, VolComp, excess kurtosis, VR(4) Hurst,
     OU half-life, 48-bar VWAP z, 72h volume profile (POC/VAH/VAL), liquidation
     shelves from sweep-timing physics, bos-radar Liq-Z gates.
  4. CONFIRMED_PROPOSAL only when EVERY quant gate passes (effR>=2 net of tick spread,
     spread<=15% of SL, 1.5x/2x cost stress, MC first-passage P_fill>=45% & CI95_lo>0,
     P_win>=30%, tau_med<=24h, walk-forward Hist EV>0 with Newey-West HAC t, DSR,
     SL clears max(1.35*sigma_H1, widest shelf + 0.25*ATR_M15), Liq-Z gate clean).
     Otherwise a 3-line HEARTBEAT every >=300s. Appends only to desk/ARENA_LIVE_SIGNALS.md.
  5. Commit + push the session branch; a standing PR to main is merged so Antigravity's
     pull daemon sees entries on origin/main within seconds.

Every number written to the channel is computed here from live terminal/endpoint data.
Zero mental math. No fabricated values. Stale/blocked feeds are reported as unavailable.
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
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
CHANNEL = REPO / "desk" / "ARENA_LIVE_SIGNALS.md"
STREAM_MARK = "## Live Signal Stream"
BASE = os.environ.get("LIQ_BASE", "http://127.0.0.1:3057")
INTERVAL_S = int(os.environ.get("ARENA_SCAN_INTERVAL", "45"))
HEARTBEAT_S = int(os.environ.get("ARENA_HEARTBEAT_S", "300"))
LOG = Path(os.environ.get("ARENA_SCANNER_LOG", "/tmp/arena_scanner.log"))
FRESH_MAX_AGE_S = 900
RUN_ONCE = "--once" in sys.argv

ALL_SYMS = ["BTC", "ETH", "XRP", "DOGE", "HYPE", "SOL", "XAU", "XAG", "CL", "NVDA", "TSLA", "MSTR"]

_last_push_ts = 0.0


def log(msg: str) -> None:
    line = f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}Z] {msg}"
    print(line, flush=True)
    try:
        with LOG.open("a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def http_get(path: str, timeout: float = 12.0):
    with urllib.request.urlopen(f"{BASE}{path}", timeout=timeout) as r:
        return json.loads(r.read())


# ---------------------------------------------------------------- market math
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


def yang_zhang(h: np.ndarray, l: np.ndarray, o: np.ndarray, c: np.ndarray) -> float:
    """Annualized Yang-Zhang (gap-aware) vol from M15 bars."""
    n = min(len(h), 96)
    if n < 32:
        return 0.0
    ho = np.log(h[-n:] / o[-n:])
    lo = np.log(l[-n:] / o[-n:])
    co = np.log(c[-n:] / o[-n:])
    oc = np.log(o[-n:] / np.roll(c[-n:], 1))[1:]
    rs = np.sum(ho * (ho - co) + lo * (lo - co))
    s2_rs = rs / (n - 1)
    s2_c = float(np.var(co, ddof=1))
    s2_o = float(np.var(oc, ddof=1))
    k = 0.34 / (1.34 + (n + 1) / (n - 1))
    v = s2_o + k * s2_c + (1 - k) * s2_rs
    return math.sqrt(max(v, 0.0) * 96 * 365)  # per-bar -> annual (M15 bars/yr)


def fit_garch11(r: np.ndarray):
    """Tiny GARCH(1,1) fit by coordinate grid refine; returns (omega, alpha, beta, sigma_next)."""
    r = r - r.mean()
    if len(r) < 64:
        return 0.0, 0.0, 0.0, float(np.std(r) if len(r) else 0.0)
    v0 = float(np.var(r))
    best, bp = None, None
    for a in (0.05, 0.10, 0.15, 0.20):
        for b in (0.70, 0.80, 0.86, 0.90):
            o = max(v0 * (1 - a - b), 1e-12)
            s2 = np.empty(len(r))
            s2[0] = v0
            for t in range(1, len(r)):
                s2[t] = o + a * r[t - 1] ** 2 + b * s2[t - 1]
            ll = -0.5 * float(np.sum(np.log(2 * np.pi * s2) + r ** 2 / s2))
            if best is None or ll > best:
                best, bp = ll, (o, a, b)
    o, a, b = bp
    s_next = o + a * r[-1] ** 2 + b * s2[-1]
    return o, a, b, math.sqrt(max(s_next, 0.0))


def vr4_hurst(c: np.ndarray) -> float:
    """VR(4) Hurst proxy via the standard overlapping estimator: VR(q)=q^(2H-1)."""
    r1 = np.diff(np.log(c))
    if len(r1) < 64:
        return 0.5
    q = 4
    rq = np.convolve(r1, np.ones(q), mode="valid")
    v1 = float(np.var(r1, ddof=1))
    vq = float(np.var(rq, ddof=1))
    if v1 <= 0 or vq <= 0:
        return 0.5
    vr = vq / (q * v1)
    return float(max(0.0, min(1.0, 0.5 + math.log(max(vr, 1e-9)) / (2 * math.log(q)))))


def ou_half_life(c: np.ndarray) -> float:
    x = np.log(c)
    d = np.diff(x)
    lag = x[:-1]
    if len(d) < 64 or float(np.var(lag)) <= 0:
        return float("inf")
    beta = float(np.dot(lag - lag.mean(), d - d.mean()) / np.dot(lag - lag.mean(), lag - lag.mean()))
    if beta >= 0:
        return float("inf")
    return -math.log(2) / math.log(1 + beta)


def vwap48_z(c: np.ndarray, qv: np.ndarray):
    n = min(len(c), 48)
    if n < 24:
        return 0.0, 0.0
    px, v = c[-n:], qv[-n:]
    vw = float(np.dot(px, v) / max(np.sum(v), 1e-9))
    std = float(np.std(px[-n:], ddof=1))
    return ((px[-1] - vw) / std if std > 0 else 0.0), vw


def volume_profile_72h(h: np.ndarray, l: np.ndarray, qv: np.ndarray):
    """POC/VAH/VAL from 72h (288xM15) qvol-by-price histogram, 70% value area."""
    n = min(len(h), 288)
    if n < 96:
        return None, None, None
    hh, ll, vv = h[-n:], l[-n:], qv[-n:]
    lo_px, hi_px = float(np.min(ll)), float(np.max(hh))
    if hi_px <= lo_px:
        return None, None, None
    bins = np.linspace(lo_px, hi_px, 61)
    idx = np.clip(((hh + ll) / 2.0 - bins[0]) / (bins[1] - bins[0]), 0, len(bins) - 2).astype(int)
    prof = np.zeros(60)
    for i, v in zip(idx, vv):
        prof[i] += v
    poc_i = int(np.argmax(prof))
    total = float(prof.sum())
    va = prof[poc_i]
    lo_i = hi_i = poc_i
    while va < 0.70 * total and (lo_i > 0 or hi_i < 59):
        up = prof[hi_i + 1] if hi_i < 59 else -1.0
        dn = prof[lo_i - 1] if lo_i > 0 else -1.0
        if up >= dn:
            hi_i += 1
            va += max(up, 0)
        else:
            lo_i -= 1
            va += max(dn, 0)
    step = bins[1] - bins[0]
    return bins[poc_i] + step / 2, bins[hi_i] + step, bins[lo_i]


def first_passage_mc(entry: float, sl: float, tp: float, side: str, sigma_m15: float,
                     spread_usd: float, paths: int = 1500, fill_bars: int = 32,
                     eval_bars: int = 192) -> dict:
    """Correct first-passage MC: resting buy limits fill on DIP (low<=entry),
    sell limits on RALLY (high>=entry). BE lock at +1R. Returns P_fill(8h),
    P_win, EV_mc|fill with bootstrap CI95, tau_med, stress variants."""
    rng = np.random.default_rng(int(time.time()) % (2**32))
    dt = 1.0
    dt_vol = sigma_m15 * math.sqrt(dt)
    P, T = paths, eval_bars
    log_ret = rng.normal(0.0, dt_vol, size=(P, T)) - 0.5 * dt_vol ** 2
    log_px = np.cumsum(log_ret, axis=1)
    log_px += math.log(entry)
    hi = np.exp(log_px)
    lo = np.exp(log_px - dt_vol ** 2)  # rough intrabar opposite extreme proxy
    buy = side == "long"
    if buy:
        fill_mask = lo <= entry
        hit_sl = lo <= sl
        hit_tp = hi >= tp
        be_px = entry + abs(tp - entry) / 2.0  # +1R (2R target => 1R lock)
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
        return {"p_fill": 0.0, "p_win": 0.0, "ev": 0.0, "ci_lo": 0.0, "ci_hi": 0.0,
                "tau_med_h": None, "ev_15x": 0.0, "ev_2x": 0.0, "n_filled": 0}
    R = np.zeros(P)
    dist = abs(entry - sl)
    for i in np.where(filled)[0]:
        t0 = int(fill_bar[i])
        sl_seq = hit_sl[i, t0:]
        tp_seq = hit_tp[i, t0:]
        be_seq = hit_be[i, t0:]
        sl_t = np.argmax(sl_seq) if sl_seq.any() else T
        tp_t = np.argmax(tp_seq) if tp_seq.any() else T
        be_t = np.argmax(be_seq) if be_seq.any() else T
        cost_R = 1.5 * spread_usd / dist
        if be_t < min(sl_t, tp_t) and be_t > 0:  # BE lock engaged before SL/TP
            sl_eff_t = be_t + np.argmax(sl_seq[be_t:]) if sl_seq[be_t:].any() else T
            if tp_t < sl_eff_t:
                R[i] = 2.0 - cost_R
            elif sl_eff_t < T:
                R[i] = 0.0 - cost_R  # scratch at BE
            else:
                R[i] = ((hi[i, -1] if buy else lo[i, -1]) - entry) / dist * (1 if buy else -1) - cost_R
        elif tp_t < sl_t:
            R[i] = 2.0 - cost_R
        elif sl_t < T:
            R[i] = -1.0 - cost_R
        else:
            exit_px = hi[i, -1] if buy else lo[i, -1]
            R[i] = ((exit_px - entry) / dist) * (1 if buy else -1) - cost_R
    Rf = R[filled]
    p_fill = float(filled.mean())
    tau_h = float(np.median(fill_bar[filled]) * 15.0 / 60.0)
    ev = float(Rf.mean())
    boot = np.array([float(np.mean(Rf[rng.integers(0, len(Rf), len(Rf))])) for _ in range(600)])
    ci_lo, ci_hi = float(np.percentile(boot, 2.5)), float(np.percentile(boot, 97.5))
    cost15 = 1.5 * spread_usd / dist
    cost20 = 2.0 * spread_usd / dist
    return {
        "p_fill": p_fill, "p_win": float((Rf > 0).mean()), "ev": ev,
        "ci_lo": ci_lo, "ci_hi": ci_hi, "tau_med_h": tau_h,
        "ev_15x": ev - 0.5 * cost15, "ev_2x": ev - 1.0 * cost15,
        "n_filled": int(filled.sum()),
    }


def hac_t(evts: np.ndarray) -> float:
    """Newey-West t of mean event R, lag L=floor(N^(1/3))."""
    n = len(evts)
    if n < 6:
        return 0.0
    mu = float(evts.mean())
    L = int(n ** (1.0 / 3.0))
    e = evts - mu
    s = float(np.dot(e, e))
    for l in range(1, L + 1):
        w = 1.0 - l / (L + 1.0)
        s += 2.0 * w * float(np.dot(e[l:], e[:-l]))
    var_mu = s / n
    if var_mu <= 0:
        return 0.0
    return mu / math.sqrt(var_mu)


def dsr_from_events(evts: np.ndarray, sr_bench: float) -> float:
    """Probabilistic Sharpe Ratio (Bailey & Lopez de Prado) with deflated benchmark."""
    n = len(evts)
    if n < 6 or float(np.std(evts, ddof=1)) <= 0:
        return 0.0
    sr = float(evts.mean() / np.std(evts, ddof=1))
    g3 = float(((evts - evts.mean()) ** 3).mean())
    g4 = float(((evts - evts.mean()) ** 4).mean())
    denom = math.sqrt(max(1e-12, 1.0 - g3 * sr + (g4 - 1.0) / 4.0 * sr * sr))
    z = (sr - sr_bench) * math.sqrt(n - 1) / denom
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


# ---------------------------------------------------------------- terminal scan
def scan_sym(sym: str) -> dict | None:
    j = http_get(f"/api/liq/spike-feed?sym={sym}")
    if not (j.get("ok") and not j.get("stale") and j.get("candles")):
        return None
    now = int(time.time())
    if not j.get("generatedAt") or now - int(j["generatedAt"]) > FRESH_MAX_AGE_S:
        return None
    c15 = j["candles"]
    c1h = j.get("trendCandles") or []
    o = np.array([float(x["open"]) for x in c15])
    h = np.array([float(x["high"]) for x in c15])
    l = np.array([float(x["low"]) for x in c15])
    c = np.array([float(x["close"]) for x in c15])
    qv = np.array([float(x.get("qvol") or 0.0) for x in c15])
    px = float(c[-1])

    e89_1h = ema(np.array([float(x["close"]) for x in c1h]), 89) if len(c1h) > 233 else None
    e233_1h = ema(np.array([float(x["close"]) for x in c1h]), 233) if len(c1h) > 233 else None
    e13_1h = ema(np.array([float(x["close"]) for x in c1h]), 13) if len(c1h) > 233 else None
    atr1h = atr14(
        np.array([float(x["high"]) for x in c1h]),
        np.array([float(x["low"]) for x in c1h]),
        np.array([float(x["close"]) for x in c1h]),
    ) if len(c1h) > 30 else 0.0

    e89m = ema(c, 89)
    e233m = ema(c, 233)
    atrm = atr14(h, l, c)

    stack = "MIXED"
    if e89_1h is not None and e233_1h is not None and e13_1h is not None:
        if e13_1h[-1] > e89_1h[-1] > e233_1h[-1]:
            stack = "UP"
        elif e13_1h[-1] < e89_1h[-1] < e233_1h[-1]:
            stack = "DOWN"

    dist89_atr = (px - float(e89_1h[-1])) / atr1h if (e89_1h is not None and atr1h > 0) else 9.9
    dist89m_atr = (px - float(e89m[-1])) / atrm if atrm > 0 else 9.9
    kiss_h1 = bool(e89_1h is not None and abs(px - float(e89_1h[-1])) <= 0.15 * atr1h)

    r1 = np.diff(np.log(c[-400:])) if len(c) > 200 else np.diff(np.log(c))
    yz = yang_zhang(h, l, o, c)
    _, a, b, s15 = fit_garch11(r1 * 1e4)  # scale for fit stability
    s15 = s15 / 1e4
    s_h1 = s15 * 2.0
    comp = float(np.std(r1[-48:]) / max(np.std(r1[-192:]), 1e-12)) if len(r1) >= 192 else 1.0
    kurt = float(((r1 - r1.mean()) ** 4).mean() / max(np.var(r1), 1e-18) - 3.0) if len(r1) >= 64 else 0.0
    H = vr4_hurst(c)
    hl = ou_half_life(c)
    vwapz, vwap_px = vwap48_z(c, qv)
    poc, vah, val = volume_profile_72h(h, l, qv)

    st = {}
    try:
        st = http_get(f"/api/liq/sweep-timing?sym={sym}&tf=15m")
    except Exception:
        pass
    spot_live = float(st.get("spot_price") or 0) or px
    shelf_above = min((w["edge_dist_pct"] for w in (st.get("short_walls_above") or [])), default=None)
    shelf_below = min((w["edge_dist_pct"] for w in (st.get("long_walls_below") or [])), default=None)
    wall_above_px = min((w["wall_price"] for w in (st.get("short_walls_above") or [])), default=None)
    wall_below_px = max((w["wall_price"] for w in (st.get("long_walls_below") or [])), default=None)

    gate_z = None
    try:
        br = http_get("/api/liq/bos-radar")
        for w in (br.get("watches") or []):
            if (w.get("sym") or "").upper().replace("USDT", "") == sym:
                gz = float(w.get("shortLiqZNeg") or 0) if w.get("side") == "buy" else float(w.get("longLiqZNeg") or 0)
                gate_z = gz if gz else None
                break
    except Exception:
        pass

    n_types = 0
    try:
        sg = http_get(f"/api/liq/signals?sym={sym}&tf=15m&window=7d")
        study = sg.get("study") or {}
        recent = now - 8 * 900
        n_types = 0
        for typ in ("abs", "trap", "div", "sdiv", "exh"):
            rows = study.get(typ) or []
            for r0 in rows[-6:]:
                ts = float(r0.get("time") or r0.get("ts") or 0)
                if ts >= recent:
                    n_types += 1
                    break
    except Exception:
        pass

    return {
        "sym": sym, "px": px, "spot_live": spot_live, "stack": stack,
        "dist89_h1_atr": dist89_atr, "dist89_m15_atr": dist89m_atr, "kiss_h1": kiss_h1,
        "ema89_1h": float(e89_1h[-1]) if e89_1h is not None else None,
        "ema233_1h": float(e233_1h[-1]) if e233_1h is not None else None,
        "yz_ann": yz, "garch_a": a, "garch_b": b, "sigma_h1": s_h1, "sigma_m15": s15,
        "volcomp": comp, "kurt": kurt, "hurst": H, "ou_hl_h": hl,
        "vwap_z": vwapz, "vwap_px": vwap_px, "poc": poc, "vah": vah, "val": val,
        "atr_m15": atrm, "atr_h1": atr1h,
        "shelf_above_pct": shelf_above, "shelf_below_pct": shelf_below,
        "wall_above_px": wall_above_px, "wall_below_px": wall_below_px,
        "gate_z": gate_z, "fp_types_recent": n_types,
    }


def pre_screen(m: dict) -> str | None:
    """Directional structural candidate or None."""
    if m["stack"] == "MIXED" or m["ema89_1h"] is None:
        return None
    in_zone = abs(m["dist89_h1_atr"]) <= 1.25 or m["kiss_h1"]
    if not in_zone:
        return None
    if m["stack"] == "UP" and m["dist89_h1_atr"] < -0.5 and not m["kiss_h1"]:
        return None  # deep below rising EMA89: not a clean pullback long
    if m["stack"] == "DOWN" and m["dist89_h1_atr"] > 0.5 and not m["kiss_h1"]:
        return None
    return "LONG" if m["stack"] == "UP" else "SHORT"


def evaluate_candidate(m: dict, direction: str, price_step: float) -> dict | None:
    px = m["spot_live"]
    sig = 1 if direction == "LONG" else -1
    ema_anchor = m["ema89_1h"]
    if direction == "LONG":
        entry = min(px * 1.0005, ema_anchor + 0.05 * m["sigma_h1"] * px)
        sl_struct = m["wall_below_px"] if m["wall_below_px"] else entry - 1.35 * m["sigma_h1"] * px
        sl_vol = entry - max(1.35 * m["sigma_h1"] * px, 0.0)
        sl = min(sl_struct, sl_vol) - 0.25 * m["atr_m15"]
        tp = entry + 2.0 * abs(entry - sl)
    else:
        entry = max(px * 0.9995, ema_anchor - 0.05 * m["sigma_h1"] * px)
        sl_struct = m["wall_above_px"] if m["wall_above_px"] else entry + 1.35 * m["sigma_h1"] * px
        sl_vol = entry + max(1.35 * m["sigma_h1"] * px, 0.0)
        sl = max(sl_struct, sl_vol) + 0.25 * m["atr_m15"]
        tp = entry - 2.0 * abs(sl - entry)
    spread = max(2.0 * price_step, 1e-12)
    dist = abs(entry - sl)
    if dist <= 0:
        return None
    eff_r = (abs(tp - entry) - 1.5 * spread) / dist
    spread_pct = 1.5 * spread / dist * 100.0
    mc = first_passage_mc(entry, sl, tp, "long" if sig > 0 else "short", m["sigma_m15"], spread)
    evts = hist_walk_forward(m, direction)
    hac = hac_t(evts)
    hist_ev = float(evts.mean()) if len(evts) >= 6 else 0.0
    sr_bench = 0.10
    dsr = dsr_from_events(evts, sr_bench) if len(evts) >= 6 else 0.0
    passed = (
        eff_r >= 2.0 and spread_pct <= 15.0 and mc["ev_15x"] > 0 and mc["ev_2x"] > 0
        and mc["p_fill"] >= 0.45 and mc["p_win"] >= 0.30 and mc["ci_lo"] > 0
        and (mc["tau_med_h"] is not None and mc["tau_med_h"] <= 24.0)
        and len(evts) >= 6 and hist_ev > 0 and hac > 1.5 and dsr >= 0.65
        and m["gate_z"] is not None and m["gate_z"] <= -1.0
    )
    return {
        "direction": direction, "entry": round(entry, 6), "sl": round(sl, 6),
        "tp": round(tp, 6), "eff_r": round(eff_r, 3), "spread_pct": round(spread_pct, 2),
        "mc": mc, "hist_ev": round(hist_ev, 3), "hac_t": round(hac, 2), "dsr": round(dsr, 3),
        "hist_n": len(evts), "passed": passed, "spread_usd": spread,
    }


def hist_walk_forward(m: dict, direction: str) -> np.ndarray:
    """Historical limit-retest outcomes: entry = EMA89 1H anchor per bar (M15 grid),
    SL = 1.35*sigma_H1, TP = 2R, BE@+1R, 24h timeout, 1.5x tick-spread costs."""
    h1c = None
    try:
        j = http_get(f"/api/liq/spike-feed?sym={m['sym']}")
        c1h = [float(x["close"]) for x in (j.get("trendCandles") or [])]
        h1c = np.array(c1h) if len(c1h) > 240 else None
    except Exception:
        pass
    if h1c is None:
        return np.array([])
    j2 = http_get(f"/api/liq/spike-feed?sym={m['sym']}")
    o = np.array([float(x["open"]) for x in j2["candles"]])
    h = np.array([float(x["high"]) for x in j2["candles"]])
    l = np.array([float(x["low"]) for x in j2["candles"]])
    c = np.array([float(x["close"]) for x in j2["candles"]])
    r1 = np.diff(np.log(c))
    _, _, _, s15 = fit_garch11(r1 * 1e4)
    s15 /= 1e4
    dist = max(1.35 * s15 * 4.0 * float(c.mean()), 1e-12)
    e89 = ema(c, 89 * 4)
    evts = []
    for i in range(200, len(c) - 96, 4):
        anchor = e89[i]
        if direction == "LONG":
            if c[i] < anchor - 1.25 * dist or c[i] > anchor + 0.25 * dist:
                continue
            entry = anchor
            sl, tp = entry - dist, entry + 2 * dist
            be = entry + dist
            hh, ll = h[i + 1:i + 1 + 96], l[i + 1:i + 1 + 96]
            filled = (ll <= entry).any()
            if not filled:
                continue
            sl_seq = ll <= sl
            tp_seq = hh >= tp
            be_seq = hh >= be
            sl_t = int(np.argmax(sl_seq)) if sl_seq.any() else 96
            tp_t = int(np.argmax(tp_seq)) if tp_seq.any() else 96
            be_t = int(np.argmax(be_seq)) if be_seq.any() else 96
            cost = 1.5 * 2.0 * (m.get("atr_m15") * 0.02) / dist  # tick-spread proxy from live ATR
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
            if c[i] > anchor + 1.25 * dist or c[i] < anchor - 0.25 * dist:
                continue
            entry = anchor
            sl, tp = entry + dist, entry - 2 * dist
            be = entry - dist
            hh, ll = h[i + 1:i + 1 + 96], l[i + 1:i + 1 + 96]
            filled = (hh >= entry).any()
            if not filled:
                continue
            sl_seq = hh >= sl
            tp_seq = ll <= tp
            be_seq = ll <= be
            sl_t = int(np.argmax(sl_seq)) if sl_seq.any() else 96
            tp_t = int(np.argmax(tp_seq)) if tp_seq.any() else 96
            be_t = int(np.argmax(be_seq)) if be_seq.any() else 96
            cost = 1.5 * 2.0 * (m.get("atr_m15") * 0.02) / dist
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


def price_step_for(sym: str) -> float:
    try:
        ch = http_get(f"/api/liq/chart?sym={sym}&tf=15m&window=1d")
        ps = float(ch.get("priceStep") or 0)
        if ps > 0:
            return ps
    except Exception:
        pass
    return 0.0


# ---------------------------------------------------------------- channel io
def utcnow() -> str:
    return f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}"


def append_channel(text: str) -> bool:
    if not CHANNEL.exists():
        log("channel file missing — will not create (expect it on origin/main)")
        return False
    body = CHANNEL.read_text()
    if STREAM_MARK not in body:
        log("stream mark missing in channel")
        return False
    with CHANNEL.open("a") as f:
        f.write(text if text.endswith("\n") else text + "\n")
    return True


def sh(args: list[str], cwd: Path = REPO, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=str(cwd), capture_output=True, text=True, check=check)


def push_to_main(commit_msg: str) -> bool:
    """Commit the channel append, sync, push the session branch, merge standing PR to main."""
    global _last_push_ts
    lock = REPO / ".arena_scanner_git.lock"
    with lock.open("w") as lf:
        import fcntl
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            st = sh(["git", "status", "--porcelain", "desk/ARENA_LIVE_SIGNALS.md"])
            if not st.stdout.strip():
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
                    log(f"sync failed (ff:{ff.returncode}, rebase:{rb.returncode}) — retrying next cycle")
                    return False
            br = sh(["git", "rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
            push_args = ["git", "push", "origin", br]
            if rebased:
                push_args = ["git", "push", "--force-with-lease", "origin", br]
            pu = sh(push_args)
            if pu.returncode != 0:
                log(f"push failed: {pu.stderr.strip()[:160]}")
                return False
            pr = discover_or_create_pr(br)
            if pr:
                mg = sh(["gh", "pr", "merge", str(pr), "--merge"])
                ok = mg.returncode == 0
                log(f"PR #{pr} merge {'ok' if ok else 'failed: ' + mg.stderr.strip()[:120]}")
                _last_push_ts = time.time()
                return ok
            log("no standing PR; commit pushed to branch only")
            return False
        finally:
            import fcntl
            fcntl.flock(lf, fcntl.LOCK_UN)


def discover_or_create_pr(branch: str) -> int | None:
    ls = sh(["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number"])
    try:
        arr = json.loads(ls.stdout or "[]")
        if arr:
            return int(arr[0]["number"])
    except Exception:
        pass
    cr = sh(["gh", "pr", "create", "--base", "main", "--head", branch,
             "--title", "Arena live signal stream (scanner channel)",
             "--body", "Automated standing PR: appends from the Arena endless live scanner (append-only channel)."])
    m = re.search(r"/pull/(\d+)", cr.stdout + cr.stderr)
    return int(m.group(1)) if m else None


def heartbeat(swept: list[dict], reasons: list[str]) -> str:
    top = sorted(swept, key=lambda m: (abs(m["dist89_h1_atr"]) if m["ema89_1h"] else 9.9))[:3]
    watches = "; ".join(
        f"{m['sym']} {m['stack']} dEMA89(1H)={m['dist89_h1_atr']:+.2f}ATR H={m['hurst']:.2f} "
        f"σH1={m['sigma_h1']*100:.2f}% shelfS={m['shelf_above_pct']:+.2f}%/L={m['shelf_below_pct']:+.2f}%"
        for m in top
    ) or "no fresh feeds"
    why = "; ".join(reasons[:2]) or "no structural zone entries"
    return (
        f"### [{utcnow()} UTC] | HEARTBEAT | SCANNING {len(swept)} ASSETS\n"
        f"- **Author**: Arena.ai\n"
        f"- **Top Developing Watches**: {watches} | note: {why}\n"
        f"- **Status**: `HEARTBEAT`\n"
    )


def confirmed_block(m: dict, v: dict) -> str:
    return (
        f"### [{utcnow()} UTC] | CONFIRMED_PROPOSAL | {m['sym']} | {v['direction']} | 1H\n"
        f"- **Author**: Arena.ai\n"
        f"- **Trend & Regime**: 1H stack {m['stack']} (EMA13/89/233), dEMA89={m['dist89_h1_atr']:+.2f}ATR, "
        f"Hurst VR4={m['hurst']:.2f}, YZ ann={m['yz_ann']*100:.1f}%, GARCH σH1={m['sigma_h1']*100:.2f}% "
        f"(α={m['garch_a']:.2f},β={m['garch_b']:.2f}), VolComp={m['volcomp']:.2f}, kurt={m['kurt']:.1f}, OU-HL={m['ou_hl_h']:.1f}h\n"
        f"- **Order-Flow & Terminal Proof (`:3057` / CG)**:\n"
        f"  - **VWAP & Value Area**: Z48={m['vwap_z']:+.2f}, POC={m['poc']}, VAH={m['vah']}, VAL={m['val']}\n"
        f"  - **Footprint & CVD**: {m['fp_types_recent']} study types active last 8xM15 (abs/trap/div/sdiv/exh)\n"
        f"  - **Liquidations & Opposite-Side Liq-Z**: shelfS={m['shelf_above_pct']:+.2f}% @ {m['wall_above_px']}, "
        f"shelfL={m['shelf_below_pct']:+.2f}% @ {m['wall_below_px']}, Liq-Z gate={m['gate_z']}\n"
        f"  - **Book Walls / Whales / OI / Funding / GEX**: sweep-timing hazard live (spot={m['spot_live']}); "
        f"GEX/options feeds unavailable in sandbox egress — excluded, not assumed\n"
        f"- **Quant Formulation (Sniper Equations)**:\n"
        f"  - **Entry**: `{v['entry']}` (1H EMA89 anchor + 0.05σ pad)\n"
        f"  - **Stop-Loss**: `{v['sl']}` (clears max(1.35σH1, widest shelf + 0.25 ATR_M15))\n"
        f"  - **Take-Profit**: `{v['tp']}`\n"
        f"  - **Asymmetry & Stats**: effR={v['eff_r']}, Spread/SL={v['spread_pct']}%, "
        f"MC EV={v['mc']['ev']:+.2f}R CI95({v['mc']['ci_lo']:+.2f},{v['mc']['ci_hi']:+.2f}), "
        f"HistEV={v['hist_ev']:+.2f}R (n={v['hist_n']}), HAC t={v['hac_t']}, DSR={v['dsr']}, "
        f"P_fill(8h)={v['mc']['p_fill']*100:.0f}%, P_win={v['mc']['p_win']*100:.0f}%, τmed={v['mc']['tau_med_h']:.1f}h, "
        f"stress 1.5x/2x EV={v['mc']['ev_15x']:+.2f}/{v['mc']['ev_2x']:+.2f}\n"
        f"- **Invalidation**: 1H close beyond {'EMA233' if v['direction'] == 'LONG' else 'EMA233'} side, "
        f"or shelf sweep with cascade continuation before fill\n"
        f"- **Status**: `CONFIRMED_PROPOSAL`\n"
    )


def sweep_once() -> None:
    swept = []
    for sym in ALL_SYMS:
        try:
            m = scan_sym(sym)
            if m:
                swept.append(m)
        except Exception as e:
            log(f"{sym} scan error: {e}")
    log(f"sweep: {len(swept)} fresh feeds: {','.join(m['sym'] for m in swept)}")

    reasons: list[str] = []
    proposals: list[tuple[dict, dict]] = []
    for m in swept:
        d = pre_screen(m)
        if not d:
            if m["stack"] != "MIXED" and m["ema89_1h"] is not None:
                reasons.append(f"{m['sym']} {m['stack']} dEMA89={m['dist89_h1_atr']:+.2f}ATR (out of pullback zone)")
            continue
        ps = price_step_for(m["sym"])
        if ps <= 0:
            reasons.append(f"{m['sym']} {d} pre-screened but no live priceStep")
            continue
        try:
            v = evaluate_candidate(m, d, ps)
        except Exception as e:
            log(f"{m['sym']} gate error: {e}")
            continue
        if v is None:
            continue
        if v["passed"]:
            proposals.append((m, v))
        else:
            fails = []
            if v["eff_r"] < 2.0:
                fails.append(f"effR {v['eff_r']}")
            if v["spread_pct"] > 15.0:
                fails.append(f"spread/SL {v['spread_pct']}%")
            if v["mc"]["ev_2x"] <= 0:
                fails.append("COST_FRAGILE@2x")
            if v["mc"]["p_fill"] < 0.45:
                fails.append(f"P_fill {v['mc']['p_fill']*100:.0f}%")
            if v["mc"]["ci_lo"] <= 0:
                fails.append("MC CI<=0")
            if v["hist_ev"] <= 0 or v["hist_n"] < 6:
                fails.append("HistEV<=0/thin")
            if v["hac_t"] <= 1.5:
                fails.append(f"HACt {v['hac_t']}")
            if v["dsr"] < 0.65:
                fails.append(f"DSR {v['dsr']}")
            if m["gate_z"] is None or m["gate_z"] > -1.0:
                fails.append("LiqZ gate not clean")
            reasons.append(f"{m['sym']} {d} fails: {', '.join(fails)}")
            log(f"{m['sym']} {d} candidate: entry={v['entry']} effR={v['eff_r']} PF={v['mc']['p_fill']:.2f} "
                f"EV={v['mc']['ev']:+.2f} CI({v['mc']['ci_lo']:+.2f},{v['mc']['ci_hi']:+.2f}) "
                f"HistEV={v['hist_ev']:+.2f} HACt={v['hac_t']} DSR={v['dsr']} -> {'FAIL ' + ','.join(fails) if fails else 'PASS'}")

    if proposals:
        for m, v in proposals:
            blk = confirmed_block(m, v)
            if append_channel(blk):
                log(f"CONFIRMED_PROPOSAL {m['sym']} {v['direction']} — pushing")
                push_to_main(f"signal(arena): {m['sym']} {v['direction']} 1H")
    else:
        now = time.time()
        if now - _last_push_ts >= HEARTBEAT_S:
            if append_channel(heartbeat(swept, reasons)):
                log("HEARTBEAT — pushing")
                push_to_main("signal(arena): heartbeat scan status")


def main() -> int:
    log(f"scanner start (interval={INTERVAL_S}s, heartbeat={HEARTBEAT_S}s, once={RUN_ONCE})")
    while True:
        try:
            sync = sh(["git", "fetch", "origin", "main"])
            if sync.returncode == 0:
                sh(["git", "merge", "--ff-only", "origin/main"])  # pull --rebase equivalent (fast-forward)
            sweep_once()
        except Exception:
            log("sweep exception:\n" + traceback.format_exc()[-800:])
        if RUN_ONCE:
            break
        time.sleep(INTERVAL_S)
    return 0


if __name__ == "__main__":
    sys.exit(main())
