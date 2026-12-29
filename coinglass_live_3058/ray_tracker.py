"""1D Naked Unbreached Liquidation Ray Tracker & Touch Alert Engine for :3058.

Exact parity with `scripts/coinglass_legend_1d_naked_lines.js`:
  - Completed UTC 1D candles built from 4H cache (`research/_hf_cache_407.pkl` `c4`)
    plus live Binance `fapi` completed 1D close breach-checking.
  - `detectMode=0` (`Rank% >= 72% OR posmed_Z >= 1.25`), `dom >= 1.50`, `lookbackDays=60`,
    `minWarmupDays=10`, `minAgeDays=2`, `breachMode=0` (1D close breach), `maxPerSide=4`,
    `dedupPct=0.35%`, `maxDistPct=35%`.
  - Evaluates all active CFT/BrightFunded assets in `:3058` using live `engine` prices
    and emits deduplicated touch/cross alerts for browser Web Audio sound alerts.
  - Strictly read-only relative to broker execution & `cg3058.db` (alerts stored in
    `data/runtime/ray_alerts.json` atomically).
"""
from __future__ import annotations

import bisect
import concurrent.futures
import datetime
import json
import math
import os
import pickle
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CACHE_PATH = REPO_ROOT / "research" / "_hf_cache_407.pkl"
DEFAULT_ALERTS_PATH = Path(__file__).resolve().parent / "data" / "runtime" / "ray_alerts.json"
DEFAULT_BOS5M_PATH = Path(__file__).resolve().parent / "data" / "runtime" / "ray_bos5m_state.json"

# Exact Legend `Day_Pivot_Levels` defaults
LOOKBACK_DAYS = 60
MIN_WARMUP_DAYS = 10
MIN_RANK_PCT = 72.0
MIN_LIQ_Z = 1.25
MIN_DOM_RATIO = 1.50
MIN_AGE_DAYS = 2
MAX_PER_SIDE = 4
MAX_DIST_PCT = 35.0
DEDUP_PCT = 0.35

# Bidirectional 30m 1D-Ray Rejection + Liq-Z -> 5M BOS Watch & Shadow Dry Paper defaults
# Empirically anchored on 407-asset replay (`research/out_30m_ray_5m_bos.json`):
#   SHORT | 4H BEAR (M5_Z175_T24, 3.0R): N=1613, WR=34.5%, PF=1.25, Avg=+0.1707R, IS=+152.4 OOS=+123.0
#   LONG & SHORT | 4H BULL are negative OOS and tagged WATCH_ONLY cleanly in shadow telemetry.
BOS5M_TOL_FRAC = 0.0015
BOS5M_LIQ_Z_MIN = 1.75
BOS5M_LIQ_WIN = 288
BOS5M_TTL_BARS = 24          # 24 x 5m = 2h watch lifetime
BOS5M_SL_ATR_PAD = 0.25      # 0.25 * ATR14_30m beyond sweep wick extreme
BOS5M_TP_R = 8.0
BOS5M_MAX_HOLD_SEC = 48 * 3600
BOS5M_COOLDOWN_SEC = 4 * 3600
ORB1230_TP_R = 8.0
ORB1230_MIN_SL_PCT = 0.01

# 1D Blue-High / Yellow-Low Liquidation Markov State + Intraday H1_2/H4_1 Early Shift Detector
# Empirically validated across 56k+ daily obs (`27` Crypto IS 2021-24 -> OOS 2025-26):
#   - BEAR_HOLD (C <= BlueHi @ Z>=1.75): OOS 5d -0.608% (WR 57.2%, HAC t=+3.65, p_fdr=2.03e-3)
#   - 6-state Markov transition: P(stay Bull after SHIFT_BULL)=93.9%, P(stay Bear after SHIFT_BEAR)=95.4%, OOS dir acc=94.9%
#   - Intraday early triggers: H1_2 (72.3%-73.2% 1D confirm, ~10.6h lead), H4_1 (71.4%-73.5%, ~10.7h lead) vs M30_1 (58.4%)
LIQ_MARKOV_WIN_DAYS = 60
LIQ_MARKOV_MIN_HIST = 20
LIQ_MARKOV_Z_MIN = 1.25
LIQ_MARKOV_STAY_PROB: dict[str, float] = {
    "BEAR_HOLD": 0.963,
    "BEAR_CHALLENGE": 0.945,
    "SHIFT_BEAR": 0.954,
    "BULL_HOLD": 0.953,
    "BULL_CHALLENGE": 0.914,
    "SHIFT_BULL": 0.939,
    "NEUTRAL": 0.500,
}

# Commodities in :3058 (checked via :3058 price/ATR; no Binance USDT-M perp for breach fetch)
COMM_SYMS = frozenset({"BZ", "CL", "NATGAS", "XAG", "XAU", "XPD", "XPT"})


def posmed_z(raw: np.ndarray, idx: int, win: int = LOOKBACK_DAYS, min_w: int = MIN_WARMUP_DAYS) -> float:
    """Exact parity with `calcZ` in `coinglass_legend_1d_naked_lines.js`."""
    if idx < min_w:
        return float("nan")
    st = max(0, idx - win)
    seg = raw[st:idx]
    hc = 0
    pos: list[float] = []
    for v in seg:
        fv = float(v)
        if math.isfinite(fv) and fv >= 0.0:
            hc += 1
            if fv > 0.0:
                pos.append(fv)
    if hc < min_w or len(pos) < min(10, min_w):
        return float("nan")
    pos.sort()
    pm = len(pos) >> 1
    med = pos[pm] if (len(pos) & 1) else 0.5 * (pos[pm - 1] + pos[pm])
    inv_s = 1.0 / max(1.0, med)
    s1 = 0.0
    s2 = 0.0
    for pv in pos:
        y = math.log1p(pv * inv_s)
        s1 += y
        s2 += y * y
    mu = s1 / hc
    vr = s2 / hc - mu * mu
    sd = max(0.15, math.sqrt(vr if vr > 0.0 else 0.0))
    return (math.log1p(float(raw[idx]) * inv_s) - mu) / sd


def calc_rank_pct(y: np.ndarray, idx: int, win: int = LOOKBACK_DAYS, min_w: int = MIN_WARMUP_DAYS) -> float:
    if idx < min_w:
        return float("nan")
    st = max(0, idx - win)
    seg = y[st:idx]
    if len(seg) == 0:
        return float("nan")
    return float(np.sum(seg <= y[idx])) / len(seg) * 100.0


def compute_liq_day_markov_state(
    dk_arr: np.ndarray,
    hi_arr: np.ndarray,
    lo_arr: np.ndarray,
    cl_arr: np.ndarray,
    llq_arr: np.ndarray,
    slq_arr: np.ndarray,
    *,
    now_dk: int | None = None,
    z_min: float = LIQ_MARKOV_Z_MIN,
    win_days: int = LIQ_MARKOV_WIN_DAYS,
    min_hist: int = LIQ_MARKOV_MIN_HIST,
) -> dict[str, Any]:
    """Compute causal 1D Blue-High (Long Liq) / Yellow-Low (Short Liq) Markov regime state."""
    if now_dk is None:
        nt = int(time.time())
        now_dk = nt - (nt % 86400)
    mask = dk_arr < now_dk
    dk = np.asarray(dk_arr[mask], dtype=np.int64)
    hi = np.asarray(hi_arr[mask], dtype=np.float64)
    lo = np.asarray(lo_arr[mask], dtype=np.float64)
    cl = np.asarray(cl_arr[mask], dtype=np.float64)
    llq = np.asarray(llq_arr[mask], dtype=np.float64)
    slq = np.asarray(slq_arr[mask], dtype=np.float64)
    n = len(dk)
    state = "NEUTRAL"
    mstate = "NEUTRAL"
    last_event = "NONE"
    blue_hi: float | None = None
    blue_day: str | None = None
    yel_lo: float | None = None
    yel_day: str | None = None
    streak_days = 0
    last_dk = int(dk[-1]) if n > 0 else 0
    last_cl = float(cl[-1]) if n > 0 else 0.0
    last_zl = float("nan")
    last_zs = float("nan")

    for i in range(n):
        zl = posmed_z(llq, i, win=win_days, min_w=min_hist) if i >= min_hist else float("nan")
        zs = posmed_z(slq, i, win=win_days, min_w=min_hist) if i >= min_hist else float("nan")
        if math.isfinite(zl):
            last_zl = zl
        if math.isfinite(zs):
            last_zs = zs
        is_blue = math.isfinite(zl) and zl >= z_min
        is_yel = math.isfinite(zs) and zs >= z_min
        day_s = datetime.datetime.fromtimestamp(int(dk[i]), tz=datetime.timezone.utc).strftime("%m-%d")
        prev_side = "BULL" if state == "BULL_HOLD" else ("BEAR" if state == "BEAR_HOLD" else "NEUTRAL")
        event = "NONE"

        if state in ("BEAR_HOLD", "NEUTRAL") and blue_hi is not None and cl[i] > blue_hi:
            state = "BULL_HOLD"
            event = "SHIFT_BULL"
            blue_hi = None
            blue_day = None
        elif state in ("BULL_HOLD", "NEUTRAL") and yel_lo is not None and cl[i] < yel_lo:
            state = "BEAR_HOLD"
            event = "SHIFT_BEAR"
            yel_lo = None
            yel_day = None

        if is_blue:
            if state != "BULL_HOLD":
                state = "BEAR_HOLD"
            blue_hi = float(hi[i])
            blue_day = day_s
        if is_yel:
            if state != "BEAR_HOLD":
                state = "BULL_HOLD"
            yel_lo = float(lo[i])
            yel_day = day_s

        cur_side = "BULL" if state == "BULL_HOLD" else ("BEAR" if state == "BEAR_HOLD" else "NEUTRAL")
        if cur_side != "NEUTRAL":
            streak_days = (streak_days + 1) if cur_side == prev_side else 1
        else:
            streak_days = 0
        if event != "NONE":
            last_event = event

        if event == "SHIFT_BULL":
            mstate = "SHIFT_BULL"
        elif event == "SHIFT_BEAR":
            mstate = "SHIFT_BEAR"
        elif state == "BULL_HOLD" and blue_hi is not None:
            mstate = "BULL_CHALLENGE"
        elif state == "BEAR_HOLD" and yel_lo is not None:
            mstate = "BEAR_CHALLENGE"
        else:
            mstate = state

    base_side = "BULL" if state == "BULL_HOLD" else ("BEAR" if state == "BEAR_HOLD" else "NEUTRAL")
    return {
        "state": state,
        "mstate": mstate,
        "side": base_side,
        "last_event": last_event,
        "blue_hi": round(blue_hi, 8) if blue_hi is not None else None,
        "blue_day": blue_day,
        "yel_lo": round(yel_lo, 8) if yel_lo is not None else None,
        "yel_day": yel_day,
        "streak_days": streak_days,
        "p_persist": LIQ_MARKOV_STAY_PROB.get(mstate, 0.5),
        "last_dk": last_dk,
        "last_cl": round(last_cl, 8) if last_cl > 0 else None,
        "last_zl": round(last_zl, 2) if math.isfinite(last_zl) else None,
        "last_zs": round(last_zs, 2) if math.isfinite(last_zs) else None,
    }


def update_liq_markov_intraday(
    base: dict[str, Any] | None,
    candles_30m: list[dict[str, Any]] | None,
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Overlay live closed 1H (`H1_2`, 72–73% confirm) & 4H (`H4_1`, 71–74% confirm) early shift status."""
    if not base:
        return {
            "state": "NEUTRAL", "mstate": "NEUTRAL", "side": "NEUTRAL",
            "early_shift": "NONE", "early_conf": None, "p_persist": 0.5,
            "blue_hi": None, "blue_day": None, "yel_lo": None, "yel_day": None,
            "streak_days": 0,
        }
    out = dict(base)
    out["early_shift"] = "NONE"
    out["early_conf"] = None
    out["eff_side"] = out.get("side") or "NEUTRAL"
    base_state = str(out.get("state") or "NEUTRAL")
    bh = out.get("blue_hi")
    yl = out.get("yel_lo")
    last_dk = int(out.get("last_dk") or 0)
    if base_state == "NEUTRAL" or not candles_30m:
        return out

    if now_ts is None:
        now_ts = time.time()
    cur_30m_open = (int(now_ts) // 1800) * 1800
    day_start = last_dk + 86400 if last_dk > 0 else (cur_30m_open - (cur_30m_open % 86400))

    # Build strictly closed 1H & 4H closes within the post-daily-close intraday window
    h1_bars: dict[int, tuple[int, float]] = {}
    h4_bars: dict[int, tuple[int, float]] = {}
    cur_h1_open = (int(now_ts) // 3600) * 3600
    cur_h4_open = (int(now_ts) // 14400) * 14400
    for c in sorted(candles_30m, key=lambda x: int(x.get("time") or 0)):
        t_c = int(c.get("time") or 0)
        if t_c > 10**12:
            t_c //= 1000
        if t_c < day_start or t_c >= cur_30m_open:
            continue
        cl_c = float(c.get("close") or 0.0)
        if cl_c <= 0.0:
            continue
        k1 = t_c - (t_c % 3600)
        if k1 < cur_h1_open:
            h1_bars[k1] = (t_c, cl_c)
        k4 = t_c - (t_c % 14400)
        if k4 < cur_h4_open:
            h4_bars[k4] = (t_c, cl_c)

    if base_state == "BEAR_HOLD" and bh is not None and float(bh) > 0.0:
        bh_f = float(bh)
        h4_hit = any(cl_v > bh_f for _t, cl_v in sorted(h4_bars.values()))
        con1 = 0
        h1_2_hit = False
        for _k1, (_t, cl_v) in sorted(h1_bars.items()):
            con1 = (con1 + 1) if cl_v > bh_f else 0
            if con1 >= 2:
                h1_2_hit = True
        if h4_hit:
            out["early_shift"] = "EARLY_BULL_H4_1"
            out["early_conf"] = 0.735
            out["eff_side"] = "BULL"
        elif h1_2_hit:
            out["early_shift"] = "EARLY_BULL_H1_2"
            out["early_conf"] = 0.732
            out["eff_side"] = "BULL"
    elif base_state == "BULL_HOLD" and yl is not None and float(yl) > 0.0:
        yl_f = float(yl)
        h4_hit = any(cl_v < yl_f for _t, cl_v in sorted(h4_bars.values()))
        con1 = 0
        h1_2_hit = False
        for _k1, (_t, cl_v) in sorted(h1_bars.items()):
            con1 = (con1 + 1) if cl_v < yl_f else 0
            if con1 >= 2:
                h1_2_hit = True
        if h1_2_hit:
            out["early_shift"] = "EARLY_BEAR_H1_2"
            out["early_conf"] = 0.723
            out["eff_side"] = "BEAR"
        elif h4_hit:
            out["early_shift"] = "EARLY_BEAR_H4_1"
            out["early_conf"] = 0.714
            out["eff_side"] = "BEAR"
    return out


def compute_1d_naked_rays(
    dk_arr: np.ndarray,
    hi_arr: np.ndarray,
    lo_arr: np.ndarray,
    cl_arr: np.ndarray,
    llq_arr: np.ndarray,
    slq_arr: np.ndarray,
    *,
    now_dk: int | None = None,
    min_age_days: int = MIN_AGE_DAYS,
    lookback_days: int = LOOKBACK_DAYS,
    min_warmup_days: int = MIN_WARMUP_DAYS,
    min_rank_pct: float = MIN_RANK_PCT,
    min_liq_z: float = MIN_LIQ_Z,
    min_dom_ratio: float = MIN_DOM_RATIO,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build unbreached 1D Resistance (L-Liq High) & Support (S-Liq Low) rays from daily arrays."""
    d_len = len(dk_arr)
    if d_len < min_warmup_days + 2:
        return [], []
    if now_dk is None:
        now_dk = int(dk_arr[-1]) + 86400

    raw_l = np.nan_to_num(np.asarray(llq_arr, dtype=np.float64), nan=0.0)
    raw_s = np.nan_to_num(np.asarray(slq_arr, dtype=np.float64), nan=0.0)
    y_l = np.log1p(np.maximum(0.0, raw_l))
    y_s = np.log1p(np.maximum(0.0, raw_s))

    res_lvls: list[dict[str, Any]] = []
    sup_lvls: list[dict[str, Any]] = []
    for i in range(d_len):
        dk_i = int(dk_arr[i])
        hi_i = float(hi_arr[i])
        lo_i = float(lo_arr[i])
        cl_i = float(cl_arr[i])

        next_res = []
        for o in res_lvls:
            if cl_i <= o["lvl"]:
                if hi_i >= o["lvl"]:
                    o["tested"] = True
                next_res.append(o)
        res_lvls = next_res

        next_sup = []
        for o in sup_lvls:
            if cl_i >= o["lvl"]:
                if lo_i <= o["lvl"]:
                    o["tested"] = True
                next_sup.append(o)
        sup_lvls = next_sup

        if (now_dk - dk_i) < min_age_days * 86400:
            continue

        day_str = datetime.datetime.fromtimestamp(dk_i, tz=datetime.timezone.utc).strftime("%m-%d")
        if raw_l[i] > 0.0 and raw_l[i] >= raw_s[i] * min_dom_ratio:
            rk_l = calc_rank_pct(y_l, i, lookback_days, min_warmup_days)
            z_l = posmed_z(raw_l, i, lookback_days, min_warmup_days)
            if (math.isfinite(rk_l) and rk_l >= min_rank_pct) or (math.isfinite(z_l) and z_l >= min_liq_z):
                dom_l = round(float(raw_l[i] / raw_s[i]), 2) if raw_s[i] > 0.0 else None
                res_lvls.append({
                    "lvl": hi_i, "dk": dk_i, "day": day_str, "tested": False,
                    "rk": round(rk_l, 1) if math.isfinite(rk_l) else None,
                    "z": round(z_l, 2) if math.isfinite(z_l) else None,
                    "dom": dom_l,
                })

        if raw_s[i] > 0.0 and raw_s[i] >= raw_l[i] * min_dom_ratio:
            rk_s = calc_rank_pct(y_s, i, lookback_days, min_warmup_days)
            z_s = posmed_z(raw_s, i, lookback_days, min_warmup_days)
            if (math.isfinite(rk_s) and rk_s >= min_rank_pct) or (math.isfinite(z_s) and z_s >= min_liq_z):
                dom_s = round(float(raw_s[i] / raw_l[i]), 2) if raw_l[i] > 0.0 else None
                sup_lvls.append({
                    "lvl": lo_i, "dk": dk_i, "day": day_str, "tested": False,
                    "rk": round(rk_s, 1) if math.isfinite(rk_s) else None,
                    "z": round(z_s, 2) if math.isfinite(z_s) else None,
                    "dom": dom_s,
                })

    return res_lvls, sup_lvls


def pick_clean_rays(
    lvls: list[dict[str, Any]],
    px: float,
    want_above: bool,
    *,
    side_px: float | None = None,
) -> list[dict[str, Any]]:
    ref = float(side_px) if (side_px is not None and float(side_px) > 0.0) else float(px or 0.0)
    if ref <= 0.0:
        return []
    max_frac = MAX_DIST_PCT / 100.0
    dedup_frac = DEDUP_PCT / 100.0
    filt = [
        o for o in lvls
        if abs(o["lvl"] - ref) / ref <= max_frac
        and (o["lvl"] >= ref if want_above else o["lvl"] <= ref)
    ]
    filt.sort(key=lambda o: abs(o["lvl"] - ref))
    out: list[dict[str, Any]] = []
    for cand in filt:
        match_idx = -1
        for idx, cur in enumerate(out):
            if abs(cur["lvl"] - cand["lvl"]) / max(cand["lvl"], 1e-12) < dedup_frac:
                match_idx = idx
                break
        if match_idx >= 0:
            cur = out[match_idx]
            cand_dk = int(cand.get("dk", 0) or 0)
            cur_dk = int(cur.get("dk", 0) or 0)
            better = (
                (cand["lvl"] > cur["lvl"] or (cand["lvl"] == cur["lvl"] and cand_dk < cur_dk))
                if want_above
                else (cand["lvl"] < cur["lvl"] or (cand["lvl"] == cur["lvl"] and cand_dk < cur_dk))
            )
            if better:
                out[match_idx] = cand
        elif len(out) < MAX_PER_SIDE:
            out.append(cand)
    return out


def compute_atr14_30m(candles: list[dict[str, Any]]) -> float:
    """Wilder ATR(14) over chronological closed 30m candles."""
    if not candles:
        return 0.0
    trs: list[float] = []
    prev_cl: float | None = None
    for c in candles[-60:]:
        hi = float(c.get("high") or 0.0)
        lo = float(c.get("low") or 0.0)
        cl = float(c.get("close") or 0.0)
        if prev_cl is None:
            tr = max(hi - lo, 0.0)
        else:
            tr = max(hi - lo, abs(hi - prev_cl), abs(lo - prev_cl))
        trs.append(tr)
        prev_cl = cl
    if not trs:
        return 0.0
    if len(trs) < 14:
        return sum(trs) / len(trs)
    atr = sum(trs[:14]) / 14.0
    for tr in trs[14:]:
        atr = (atr * 13.0 + tr) / 14.0
    return atr


def _bos5m_edge_meta(side: str, regime: str) -> tuple[str, str]:
    """Return empirical 407-asset backtest gate tag and concise note."""
    if side == "SHORT" and regime == "BEAR":
        return "EDGE_PASS", "407a S|BEAR: +0.1707R PF1.25 (IS+152 OOS+123)"
    if side == "SHORT":
        return "WATCH_ONLY_BULL_NEG", "407a S|BULL: -0.0419R PF0.94 (watch only)"
    if regime == "BULL":
        return "WATCH_ONLY_LONG_NEG", "407a L|BULL: -0.1018R PF0.87 (watch only)"
    return "WATCH_ONLY_LONG_NEG", "407a L|ALL: -0.1720R PF0.78 (watch only)"


def eval_30m_ray_rejection(
    candles_30m: list[dict[str, Any]],
    res_rays: list[dict[str, Any]],
    sup_rays: list[dict[str, Any]],
    *,
    ema233_4h: float | None = None,
    now_ts: float | None = None,
    tol_frac: float = BOS5M_TOL_FRAC,
    z_min: float = BOS5M_LIQ_Z_MIN,
    win: int = BOS5M_LIQ_WIN,
    ttl_bars_5m: int = BOS5M_TTL_BARS,
    lookback_closed_bars: int = 2,
) -> list[dict[str, Any]]:
    """Detect completed 30m 1D-Ray Rejection + Liq-Z > z_min candles to arm 5M BOS Watches.

    LONG Watch  : 30m low <= sup*(1+tol) AND 30m close > sup AND long_liq Z > z_min -> bos=30m Hi, inv=30m Lo.
    SHORT Watch : 30m high >= res*(1-tol) AND 30m close < res AND short_liq Z > z_min -> bos=30m Lo, inv=30m Hi.
    """
    if not candles_30m or (not res_rays and not sup_rays):
        return []
    if now_ts is None:
        now_ts = time.time()
    cur_30m_open = (int(now_ts) // 1800) * 1800
    closed = [c for c in sorted(candles_30m, key=lambda c: int(c.get("time") or 0)) if int(c.get("time") or 0) < cur_30m_open]
    if len(closed) < 12:
        return []

    llq = np.asarray([max(0.0, float(c.get("long_liq") or 0.0)) for c in closed], dtype=np.float64)
    slq = np.asarray([max(0.0, float(c.get("short_liq") or 0.0)) for c in closed], dtype=np.float64)
    n_c = len(closed)
    start_idx = max(10, n_c - max(1, int(lookback_closed_bars)))
    ttl_sec = ttl_bars_5m * 300
    out: list[dict[str, Any]] = []

    for i in range(start_idx, n_c):
        bar = closed[i]
        bar_ts = int(bar["time"])
        close_ts = bar_ts + 1800
        if (float(now_ts) - close_ts) >= ttl_sec:
            continue
        hi = float(bar.get("high") or 0.0)
        lo = float(bar.get("low") or 0.0)
        cl = float(bar.get("close") or 0.0)
        if hi <= 0.0 or lo <= 0.0 or cl <= 0.0 or hi <= lo:
            continue

        atr30 = compute_atr14_30m(closed[: i + 1])
        atr_use = atr30 if atr30 > 0.0 else max(hi - lo, 1e-12)
        regime = ("BULL" if cl > float(ema233_4h) else "BEAR") if (ema233_4h and float(ema233_4h) > 0.0) else "N/A"

        best_sup: dict[str, Any] | None = None
        for r in sup_rays:
            lvl = float(r["lvl"])
            if lo <= lvl * (1.0 + tol_frac) and cl > lvl:
                if best_sup is None or abs(lvl - lo) < abs(float(best_sup["lvl"]) - lo):
                    best_sup = r
        if best_sup is not None:
            zl = posmed_z(llq, i, win=win, min_w=10)
            if math.isfinite(zl) and zl > z_min:
                edge_gate, edge_note = _bos5m_edge_meta("LONG", regime)
                out.append({
                    "side": "LONG",
                    "ray_lvl": float(best_sup["lvl"]),
                    "ray_day": str(best_sup.get("day") or ""),
                    "ray_dk": int(best_sup.get("dk") or 0),
                    "bar_ts": bar_ts,
                    "close_ts": close_ts,
                    "ttl_end_ts": close_ts + ttl_sec,
                    "bos_lvl": hi,
                    "inv_lvl": lo,
                    "atr30": round(atr_use, 8),
                    "z_val": round(float(zl), 2),
                    "liq_usd": round(float(llq[i]), 2),
                    "regime": regime,
                    "edge_gate": edge_gate,
                    "edge_note": edge_note,
                })

        best_res: dict[str, Any] | None = None
        for r in res_rays:
            lvl = float(r["lvl"])
            if hi >= lvl * (1.0 - tol_frac) and cl < lvl:
                if best_res is None or abs(lvl - hi) < abs(float(best_res["lvl"]) - hi):
                    best_res = r
        if best_res is not None:
            zs = posmed_z(slq, i, win=win, min_w=10)
            if math.isfinite(zs) and zs > z_min:
                edge_gate, edge_note = _bos5m_edge_meta("SHORT", regime)
                out.append({
                    "side": "SHORT",
                    "ray_lvl": float(best_res["lvl"]),
                    "ray_day": str(best_res.get("day") or ""),
                    "ray_dk": int(best_res.get("dk") or 0),
                    "bar_ts": bar_ts,
                    "close_ts": close_ts,
                    "ttl_end_ts": close_ts + ttl_sec,
                    "bos_lvl": lo,
                    "inv_lvl": hi,
                    "atr30": round(atr_use, 8),
                    "z_val": round(float(zs), 2),
                    "liq_usd": round(float(slq[i]), 2),
                    "regime": regime,
                    "edge_gate": edge_gate,
                    "edge_note": edge_note,
                })

    return out


def eval_5m_bos_step(
    watch: dict[str, Any],
    bars_5m: list[tuple[int, float, float, float, float, bool]],
    *,
    now_ts: float | None = None,
    sl_pad_atr: float = BOS5M_SL_ATR_PAD,
    tp_r: float = BOS5M_TP_R,
) -> dict[str, Any]:
    """Advance an ARMED 5M BOS Watch across Binance 5m bars `(ts, o, h, l, c, is_closed)`.

    Matches `research/backtest_30m_ray_5m_bos.py`:
      - Checks completed 5m closes `ts >= close_ts` (bars starting at or after the 30m close).
      - LONG : invalidate on `close < inv_lvl`; confirm on `close > bos_lvl`; entry = next 5m open.
      - SHORT: invalidate on `close > inv_lvl`; confirm on `close < bos_lvl`; entry = next 5m open.
      - Expires cleanly once a completed 5m bar finishes beyond `ttl_end_ts`.
    """
    if not watch or str(watch.get("status")) != "ARMED":
        return {"event": "NOOP"}
    if now_ts is None:
        now_ts = time.time()

    side = str(watch["side"]).upper()
    close_ts = int(watch["close_ts"])
    ttl_end_ts = int(watch["ttl_end_ts"])
    bos_lvl = float(watch["bos_lvl"])
    inv_lvl = float(watch["inv_lvl"])
    atr30 = float(watch.get("atr30") or 0.0)
    last_checked = int(watch.get("last_5m_ts") or 0)

    bars_sorted = sorted(bars_5m, key=lambda b: int(b[0]))
    newest_closed_ts = last_checked

    for idx, (ts5, _op5, _hi5, _lo5, cl5, is_closed) in enumerate(bars_sorted):
        if not is_closed:
            continue
        if ts5 < close_ts or ts5 <= last_checked:
            continue
        newest_closed_ts = max(newest_closed_ts, ts5)
        if ts5 + 300 > ttl_end_ts:
            return {"event": "EXPIRED", "reason": "ttl_24_5m", "bar_ts": ts5, "last_5m_ts": newest_closed_ts}

        if side == "LONG":
            if cl5 < inv_lvl:
                return {"event": "INVALIDATED", "reason": "5m_close_below_inv", "bar_ts": ts5, "close_px": cl5, "last_5m_ts": newest_closed_ts}
            if cl5 > bos_lvl:
                entry_bar = bars_sorted[idx + 1] if (idx + 1) < len(bars_sorted) else None
                entry_ts = int(entry_bar[0]) if entry_bar else int(ts5 + 300)
                entry_px = float(entry_bar[1]) if entry_bar else float(cl5)
                sl_px = inv_lvl - sl_pad_atr * atr30
                risk = entry_px - sl_px
                if risk <= 0.0:
                    return {"event": "INVALIDATED", "reason": "non_positive_risk", "bar_ts": ts5, "close_px": cl5, "last_5m_ts": newest_closed_ts}
                tp_px = entry_px + tp_r * risk
                return {
                    "event": "CONFIRMED",
                    "confirm_bar_ts": ts5,
                    "confirm_close_px": cl5,
                    "entry_ts": entry_ts,
                    "entry_px": round(entry_px, 8),
                    "sl_px": round(sl_px, 8),
                    "tp_px": round(tp_px, 8),
                    "risk_px": round(risk, 8),
                    "trailing_bars": bars_sorted[idx + 1 :],
                    "last_5m_ts": newest_closed_ts,
                }
        else:
            if cl5 > inv_lvl:
                return {"event": "INVALIDATED", "reason": "5m_close_above_inv", "bar_ts": ts5, "close_px": cl5, "last_5m_ts": newest_closed_ts}
            if cl5 < bos_lvl:
                entry_bar = bars_sorted[idx + 1] if (idx + 1) < len(bars_sorted) else None
                entry_ts = int(entry_bar[0]) if entry_bar else int(ts5 + 300)
                entry_px = float(entry_bar[1]) if entry_bar else float(cl5)
                sl_px = inv_lvl + sl_pad_atr * atr30
                risk = sl_px - entry_px
                if risk <= 0.0:
                    return {"event": "INVALIDATED", "reason": "non_positive_risk", "bar_ts": ts5, "close_px": cl5, "last_5m_ts": newest_closed_ts}
                tp_px = entry_px - tp_r * risk
                return {
                    "event": "CONFIRMED",
                    "confirm_bar_ts": ts5,
                    "confirm_close_px": cl5,
                    "entry_ts": entry_ts,
                    "entry_px": round(entry_px, 8),
                    "sl_px": round(sl_px, 8),
                    "tp_px": round(tp_px, 8),
                    "risk_px": round(risk, 8),
                    "trailing_bars": bars_sorted[idx + 1 :],
                    "last_5m_ts": newest_closed_ts,
                }

    if float(now_ts) > ttl_end_ts + 30:
        return {"event": "EXPIRED", "reason": "ttl_wall_clock", "bar_ts": newest_closed_ts, "last_5m_ts": newest_closed_ts}
    return {"event": "ARMED", "last_5m_ts": newest_closed_ts}


def update_shadow_position_5m(
    pos: dict[str, Any],
    bars_5m: list[tuple[int, float, float, float, float, bool]],
    *,
    live_px: float | None = None,
    max_hold_sec: int = BOS5M_MAX_HOLD_SEC,
) -> dict[str, Any] | None:
    """Update an OPEN shadow dry trade on completed 5m bars using gap-aware SL-first + causal STEP4R trail."""
    side = str(pos["side"]).upper()
    entry_ts = int(pos["entry_ts"])
    entry_px = float(pos["entry_px"])
    sl_px = float(pos["sl_px"])
    tp_px = float(pos["tp_px"])
    risk = float(pos["risk_px"])
    last_ts = int(pos.get("last_5m_ts") or (entry_ts - 300))

    if risk <= 0.0:
        return {"exit_reason": "INVALID_RISK", "exit_px": entry_px, "r_mult": 0.0, "exit_ts": entry_ts}

    for ts5, op5, hi5, lo5, cl5, is_closed in sorted(bars_5m, key=lambda b: int(b[0])):
        if not is_closed or ts5 < entry_ts or ts5 <= last_ts:
            continue
        last_ts = ts5
        pos["last_5m_ts"] = ts5
        if side == "LONG":
            pos["mfe_r"] = round(max(float(pos.get("mfe_r") or 0.0), (hi5 - entry_px) / risk), 3)
            pos["mae_r"] = round(min(float(pos.get("mae_r") or 0.0), (lo5 - entry_px) / risk), 3)
            if op5 <= sl_px:
                r = round((op5 - entry_px) / risk, 3)
                rsn = "TRAIL_LOCK" if sl_px > entry_px + 1e-12 else "SL_GAP"
                return {"exit_reason": rsn, "exit_px": round(op5, 8), "r_mult": r, "exit_ts": ts5 + 300}
            if lo5 <= sl_px:
                r = round((sl_px - entry_px) / risk, 3)
                rsn = "TRAIL_LOCK" if r > 0.0 else "SL"
                return {"exit_reason": rsn, "exit_px": round(sl_px, 8), "r_mult": r, "exit_ts": ts5 + 300}
            if op5 >= tp_px:
                r = round((op5 - entry_px) / risk, 3)
                return {"exit_reason": "TP_GAP", "exit_px": round(op5, 8), "r_mult": r, "exit_ts": ts5 + 300}
            if hi5 >= tp_px:
                r = round((tp_px - entry_px) / risk, 3)
                return {"exit_reason": "TP", "exit_px": round(tp_px, 8), "r_mult": r, "exit_ts": ts5 + 300}
        else:
            pos["mfe_r"] = round(max(float(pos.get("mfe_r") or 0.0), (entry_px - lo5) / risk), 3)
            pos["mae_r"] = round(min(float(pos.get("mae_r") or 0.0), (entry_px - hi5) / risk), 3)
            if op5 >= sl_px:
                r = round((entry_px - op5) / risk, 3)
                rsn = "TRAIL_LOCK" if sl_px < entry_px - 1e-12 else "SL_GAP"
                return {"exit_reason": rsn, "exit_px": round(op5, 8), "r_mult": r, "exit_ts": ts5 + 300}
            if hi5 >= sl_px:
                r = round((entry_px - sl_px) / risk, 3)
                rsn = "TRAIL_LOCK" if r > 0.0 else "SL"
                return {"exit_reason": rsn, "exit_px": round(sl_px, 8), "r_mult": r, "exit_ts": ts5 + 300}
            if op5 <= tp_px:
                r = round((entry_px - op5) / risk, 3)
                return {"exit_reason": "TP_GAP", "exit_px": round(op5, 8), "r_mult": r, "exit_ts": ts5 + 300}
            if lo5 <= tp_px:
                r = round((entry_px - tp_px) / risk, 3)
                return {"exit_reason": "TP", "exit_px": round(tp_px, 8), "r_mult": r, "exit_ts": ts5 + 300}

        if (ts5 + 300 - entry_ts) >= max_hold_sec:
            r = round(((cl5 - entry_px) if side == "LONG" else (entry_px - cl5)) / risk, 3)
            return {"exit_reason": "TIMEOUT", "exit_px": round(cl5, 8), "r_mult": r, "exit_ts": ts5 + 300}

        # Post-bar causal STEP4R_8R ratchet for bar j+1 (+2.0R->+0.35R, +2.5R->+1.50R, +3.5R->+2.50R)
        mr = float(pos.get("mfe_r") or 0.0)
        for trig_r, lock_r in ((3.5, 2.50), (2.5, 1.50), (2.0, 0.35)):
            if mr >= trig_r:
                if side == "LONG":
                    cand = round(entry_px + lock_r * risk, 8)
                    if cand > sl_px + 1e-12 and cand < cl5:
                        sl_px = cand
                        pos["sl_px"] = cand
                        pos["trail_phase"] = f"LOCK_{lock_r:.2f}R"
                else:
                    cand = round(entry_px - lock_r * risk, 8)
                    if cand < sl_px - 1e-12 and cand > cl5:
                        sl_px = cand
                        pos["sl_px"] = cand
                        pos["trail_phase"] = f"LOCK_{lock_r:.2f}R"
                break

        pos["mark_px"] = round(cl5, 8)
        pos["cur_r"] = round(((cl5 - entry_px) if side == "LONG" else (entry_px - cl5)) / risk, 3)

    if live_px is not None and live_px > 0.0:
        px = float(live_px)
        pos["mark_px"] = round(px, 8)
        pos["cur_r"] = round(((px - entry_px) if side == "LONG" else (entry_px - px)) / risk, 3)
    return None


def _ema_at_bar(
    h4_ts: list[int] | None,
    h4_ema: list[float] | None,
    bar_close_ts: int,
    fallback_ema: float | None = None,
) -> float | None:
    if h4_ts and h4_ema:
        pos = bisect.bisect_right(h4_ts, int(bar_close_ts)) - 1
        if 0 <= pos < len(h4_ema):
            val = float(h4_ema[pos])
            if math.isfinite(val) and val > 0.0:
                return val
    if fallback_ema is not None and math.isfinite(float(fallback_ema)) and float(fallback_ema) > 0.0:
        return float(fallback_ema)
    return None


def aggregate_5m_to_15m(
    bars_5m: list[Any],
    *,
    now_ts: float | None = None,
) -> list[dict[str, float | int]]:
    """Aggregate closed 5m bars (`tuple` or `dict`) into strictly completed 15m OHLC bars."""
    if not bars_5m:
        return []
    if now_ts is None:
        now_ts = time.time()
    cur_15m_open = (int(now_ts) // 900) * 900
    buckets: dict[int, dict[int, tuple[int, float, float, float, float]]] = {}
    for b in bars_5m:
        if isinstance(b, dict):
            t5 = int(b.get("time") or b.get("ts") or 0)
            o, h, l, c = float(b.get("open") or 0.0), float(b.get("high") or 0.0), float(b.get("low") or 0.0), float(b.get("close") or 0.0)
            closed = bool(b.get("closed", True))
        else:
            t5 = int(b[0])
            o, h, l, c = float(b[1]), float(b[2]), float(b[3]), float(b[4])
            closed = bool(b[5]) if len(b) > 5 else True
        if not closed or t5 <= 0 or h <= 0.0 or l <= 0.0 or c <= 0.0:
            continue
        b15 = (t5 // 900) * 900
        if b15 >= cur_15m_open:
            continue
        buckets.setdefault(b15, {})[t5] = (t5, o, h, l, c)

    out: list[dict[str, float | int]] = []
    for b15 in sorted(buckets.keys()):
        grp = sorted(buckets[b15].values(), key=lambda x: x[0])
        if len(grp) < 3:
            continue
        out.append({
            "time": b15,
            "open": grp[0][1],
            "high": max(x[2] for x in grp),
            "low": min(x[3] for x in grp),
            "close": grp[-1][4],
        })
    return out


def eval_30m_ray1d_basket(
    sym: str,
    candles_30m: list[dict[str, Any]],
    res_rays: list[dict[str, Any]],
    *,
    h4_ts: list[int] | None = None,
    h4_ema: list[float] | None = None,
    ema233_4h: float | None = None,
    btc_bear: bool | None = None,
    eth_bear: bool | None = None,
    bars_15m: list[dict[str, Any]] | None = None,
    now_ts: float | None = None,
    tol_frac: float = BOS5M_TOL_FRAC,
    z_min: float = BOS5M_LIQ_Z_MIN,
    win: int = BOS5M_LIQ_WIN,
    tp_r: float = 5.0,
    min_sl_pct: float = 0.01,
    use_15m_bos: bool = True,
) -> dict[str, Any]:
    """Evaluate upgraded `F5` 1D-Ray Resistance BEAR Basket (`REJ_15M_BOS` + `REC_30M_BRK`, 2.5ATR Chan / 5.0R TP).

    Exact causal parity with Stage 3B champion `F5_15M_REC_C12_CH25`:
      - REJ_15M_BOS : 30m Resistance sweep (hi >= lvl*(1-tol) & cl < lvl) w/ Short-Liq Z > 1.75;
                      arms 24x15m (6h) watch at min(lo_15m[j1-3:j1]) strictly before sweep close;
                      fires SHORT on first closed 15m close < bos_lvl in 4H BEAR + BTC<E233 + ETH<E233
                      with structural stop >= 1.0% (`min_sl_pct=0.01`, cost_r <= 0.12).
      - REC_30M_BRK : 30m Resistance breach up (prev_cl <= lvl < cl) w/ Short-Liq Z > 1.75;
                      arms 32x30m (16h) box [brk_lo, brk_hi]; once reclaimed (cl < lvl),
                      fires SHORT on first 30m close < brk_lo in 4H BEAR + BTC<E233 + ETH<E233
                      with structural stop >= 1.0%.
    """
    out: dict[str, Any] = {"watches": [], "confirmed": [], "need_15m": False}
    if not candles_30m or not res_rays:
        return out
    if now_ts is None:
        now_ts = time.time()
    cur_30m_open = (int(now_ts) // 1800) * 1800
    closed = [c for c in sorted(candles_30m, key=lambda c: int(c.get("time") or 0)) if int(c.get("time") or 0) < cur_30m_open]
    n_c = len(closed)
    if n_c < 14:
        return out

    hi = [float(c.get("high") or 0.0) for c in closed]
    lo = [float(c.get("low") or 0.0) for c in closed]
    cl = [float(c.get("close") or 0.0) for c in closed]
    ts_l = [int(c.get("time") or 0) for c in closed]
    slq = np.asarray([max(0.0, float(c.get("short_liq") or 0.0)) for c in closed], dtype=np.float64)

    last_idx = n_c - 1
    rej_start = max(10, n_c - 16)
    rec_start = max(10, n_c - 36)
    scan_start = min(rej_start, rec_start)

    rej_watches: list[dict[str, Any]] = []
    rec_watches: list[dict[str, Any]] = []
    seen_rej: set[tuple[int, int]] = set()
    seen_rec: set[tuple[int, int]] = set()
    last_emit_ts = -999999999
    macro_ok = (btc_bear is not False) and (eth_bear is not False)

    for i in range(scan_start, n_c):
        bar_ts = ts_l[i]
        close_ts = bar_ts + 1800
        ci = cl[i]
        hi_i = hi[i]
        lo_i = lo[i]
        if hi_i <= 0.0 or lo_i <= 0.0 or ci <= 0.0:
            continue
        atr_i = compute_atr14_30m(closed[: i + 1])
        atr_use = atr_i if atr_i > 0.0 else max(hi_i - lo_i, 1e-12)
        e4 = _ema_at_bar(h4_ts, h4_ema, close_ts, fallback_ema=ema233_4h if i == last_idx else None)
        is_bear = (e4 is not None and ci < e4)

        # 1) Advance existing REJ watches (legacy SW3 mode if use_15m_bos=False; otherwise swept watches track 15m below)
        if not use_15m_bos:
            nxt_rej: list[dict[str, Any]] = []
            for w in rej_watches:
                if i > w["exp_idx"]:
                    continue
                if ci < w["bos_lvl"]:
                    sl_px = w["inv_lvl"] + BOS5M_SL_ATR_PAD * atr_use
                    risk = sl_px - ci
                    if (
                        i == last_idx
                        and is_bear
                        and macro_ok
                        and risk > 0.0
                        and (risk / ci) >= min_sl_pct
                        and (bar_ts - last_emit_ts) >= 4 * 3600
                    ):
                        last_emit_ts = bar_ts
                        out["confirmed"].append({
                            "sym": sym, "leg": "REJ_30M_SW3", "side": "short", "regime": "BEAR",
                            "confirm_bar_ts": bar_ts, "sweep_bar_ts": w["sweep_ts"],
                            "age_bars": i - w["sweep_idx"],
                            "entry_px": round(ci, 8), "sl_px": round(sl_px, 8),
                            "tp_px": round(ci - float(tp_r) * risk, 8), "atr": round(atr_use, 8),
                            "ema233_4h": e4, "z_val": w["z_val"],
                            "ray_lvl": w["ray_lvl"], "ray_day": w["ray_day"],
                        })
                    continue
                nxt_rej.append(w)
            rej_watches = nxt_rej

        # 2) Advance existing REC_30M_BRK watches
        nxt_rec: list[dict[str, Any]] = []
        for w in rec_watches:
            if i > w["exp_idx"]:
                continue
            if ci < w["ray_lvl"]:
                w["reclaimed"] = True
            if w["reclaimed"] and ci < w["brk_lo"]:
                sl_px = w["brk_hi"] + BOS5M_SL_ATR_PAD * w["atr0"]
                risk = sl_px - ci
                if (
                    i == last_idx
                    and is_bear
                    and macro_ok
                    and risk > 0.0
                    and (risk / ci) >= min_sl_pct
                    and (bar_ts - last_emit_ts) >= 4 * 3600
                ):
                    last_emit_ts = bar_ts
                    out["confirmed"].append({
                        "sym": sym, "leg": "REC_30M_BRK", "side": "short", "regime": "BEAR",
                        "confirm_bar_ts": bar_ts, "sweep_bar_ts": w["sweep_ts"],
                        "age_bars": i - w["sweep_idx"],
                        "entry_px": round(ci, 8), "sl_px": round(sl_px, 8),
                        "tp_px": round(ci - float(tp_r) * risk, 8), "atr": round(w["atr0"], 8),
                        "ema233_4h": e4, "z_val": w["z_val"],
                        "ray_lvl": w["ray_lvl"], "ray_day": w["ray_day"],
                    })
                continue
            nxt_rec.append(w)
        rec_watches = nxt_rec

        dk_i = bar_ts - (bar_ts % 86400)
        zs_val: float | None = None

        # 3) Arm or shift active REJ watches (`REJ_15M_BOS` shifts to latest 30m sweep on same ray; legacy SW3 freezes per day*ray)
        if i >= rej_start and i >= 3:
            bos_sw3 = min(lo[i - 3], lo[i - 2], lo[i - 1])
            for r in res_rays:
                lvl = float(r["lvl"])
                rdk = int(r.get("dk") or 0)
                cond_rej = (hi_i >= lvl * (1.0 - tol_frac) and ci < lvl) if use_15m_bos else (hi_i >= lvl * (1.0 - tol_frac) and ci < lvl and bos_sw3 < ci)
                if cond_rej and (use_15m_bos or (dk_i, rdk) not in seen_rej):
                    if zs_val is None:
                        zs_val = posmed_z(slq, i, win=win, min_w=10)
                    if math.isfinite(zs_val) and zs_val > z_min:
                        seen_rej.add((dk_i, rdk))
                        if use_15m_bos:
                            rej_watches = [w for w in rej_watches if int(w.get("ray_dk") or 0) != rdk]
                        rej_watches.append({
                            "sym": sym, "leg": ("REJ_15M_BOS" if use_15m_bos else "REJ_30M_SW3"),
                            "ray_lvl": lvl, "ray_day": str(r.get("day") or ""),
                            "ray_dk": rdk, "sweep_idx": i, "sweep_ts": bar_ts,
                            "sweep_close_ts": close_ts, "atr0": atr_use,
                            "bos_lvl": bos_sw3, "inv_lvl": hi_i, "z_val": round(float(zs_val), 2),
                            "exp_idx": i + 12, "exp_ts": close_ts + 24 * 900,
                        })

        # 4) Arm new REC_30M_BRK watches
        if i >= rec_start and i >= 1:
            prev_c = cl[i - 1]
            for r in res_rays:
                lvl = float(r["lvl"])
                rdk = int(r.get("dk") or 0)
                if prev_c <= lvl < ci and (dk_i, rdk) not in seen_rec:
                    if zs_val is None:
                        zs_val = posmed_z(slq, i, win=win, min_w=10)
                    if math.isfinite(zs_val) and zs_val > z_min:
                        seen_rec.add((dk_i, rdk))
                        rec_watches.append({
                            "sym": sym, "leg": "REC_30M_BRK", "ray_lvl": lvl, "ray_day": str(r.get("day") or ""),
                            "ray_dk": rdk, "sweep_idx": i, "sweep_ts": bar_ts,
                            "brk_lo": lo_i, "brk_hi": hi_i, "atr0": atr_use, "reclaimed": False,
                            "z_val": round(float(zs_val), 2), "exp_idx": i + 32,
                        })

    last_e4 = _ema_at_bar(h4_ts, h4_ema, ts_l[last_idx] + 1800, fallback_ema=ema233_4h)
    last_reg = ("BEAR" if cl[last_idx] < last_e4 else "BULL") if last_e4 is not None else "N/A"
    cur_15m_open = (int(now_ts) // 900) * 900

    # 5) Evaluate 15M BOS triggers on active 6h sweep watches (strictly closed 15m bars)
    if use_15m_bos and rej_watches:
        active_sw = [w for w in rej_watches if int(now_ts) < int(w["exp_ts"])]
        if active_sw and bars_15m is None:
            out["need_15m"] = True
        b15 = [
            c for c in sorted(bars_15m or [], key=lambda x: int(x.get("time") or 0))
            if int(c.get("time") or 0) < cur_15m_open
        ]
        n15 = len(b15)
        ts15 = [int(c["time"]) for c in b15]
        lo15 = [float(c["low"]) for c in b15]
        cl15 = [float(c["close"]) for c in b15]
        for w in active_sw:
            sw_end = int(w["sweep_close_ts"])
            if n15 < 4:
                out["watches"].append({
                    "sym": sym, "leg": "REJ_15M_BOS", "regime": last_reg,
                    "ray_lvl": w["ray_lvl"], "ray_day": w["ray_day"], "z_val": w["z_val"],
                    "trig_lvl": round(w["bos_lvl"], 8), "sl_ref": round(w["inv_lvl"], 8),
                    "rem_bars_30m": max(1, (int(w["exp_ts"]) - int(now_ts) + 1799) // 1800),
                    "state": "WAIT_15M_DATA",
                })
                continue
            j1 = 0
            while j1 < n15 and ts15[j1] < sw_end:
                j1 += 1
            if j1 < 3:
                continue
            bos_15 = min(lo15[j1 - 3], lo15[j1 - 2], lo15[j1 - 1])
            trig_j: int | None = None
            max_j = min(j1 + 24, n15)
            for j in range(j1, max_j):
                if cl15[j] < bos_15:
                    trig_j = j
                    break
            if trig_j is not None:
                if trig_j == n15 - 1:
                    t15 = ts15[trig_j]
                    c15 = cl15[trig_j]
                    e4_15 = _ema_at_bar(h4_ts, h4_ema, t15 + 900, fallback_ema=ema233_4h)
                    sl_px = w["inv_lvl"] + BOS5M_SL_ATR_PAD * w["atr0"]
                    risk = sl_px - c15
                    if (
                        e4_15 is not None
                        and c15 < e4_15
                        and macro_ok
                        and risk > 0.0
                        and (risk / c15) >= min_sl_pct
                        and (t15 - last_emit_ts) >= 4 * 3600
                    ):
                        last_emit_ts = t15
                        out["confirmed"].append({
                            "sym": sym, "leg": "REJ_15M_BOS", "side": "short", "regime": "BEAR",
                            "confirm_bar_ts": t15, "sweep_bar_ts": w["sweep_ts"],
                            "age_bars": int(trig_j - j1 + 1),
                            "entry_px": round(c15, 8), "sl_px": round(sl_px, 8),
                            "tp_px": round(c15 - float(tp_r) * risk, 8), "atr": round(w["atr0"], 8),
                            "ema233_4h": e4_15, "z_val": w["z_val"],
                            "ray_lvl": w["ray_lvl"], "ray_day": w["ray_day"],
                        })
                continue
            rem_30 = max(1, (int(w["exp_ts"]) - int(now_ts) + 1799) // 1800)
            st_lbl = ("ARMED_15M" if macro_ok else "WAIT_BTC_ETH_BEAR") if last_reg == "BEAR" else "WAIT_BEAR"
            out["watches"].append({
                "sym": sym, "leg": "REJ_15M_BOS", "regime": last_reg,
                "ray_lvl": w["ray_lvl"], "ray_day": w["ray_day"], "z_val": w["z_val"],
                "trig_lvl": round(bos_15, 8), "sl_ref": round(w["inv_lvl"], 8),
                "rem_bars_30m": rem_30, "state": st_lbl,
            })
    elif not use_15m_bos:
        for w in rej_watches:
            rem = w["exp_idx"] - last_idx
            if rem > 0:
                st_lbl = ("ARMED" if macro_ok else "WAIT_BTC_ETH_BEAR") if last_reg == "BEAR" else "WAIT_BEAR"
                out["watches"].append({
                    "sym": sym, "leg": "REJ_30M_SW3", "regime": last_reg,
                    "ray_lvl": w["ray_lvl"], "ray_day": w["ray_day"], "z_val": w["z_val"],
                    "trig_lvl": round(w["bos_lvl"], 8), "sl_ref": round(w["inv_lvl"], 8),
                    "rem_bars_30m": rem, "state": st_lbl,
                })

    for w in rec_watches:
        rem = w["exp_idx"] - last_idx
        if rem > 0:
            st_lbl = (("ARMED_RECL" if w["reclaimed"] else "WAIT_RECL") if macro_ok else "WAIT_BTC_ETH_BEAR") if last_reg == "BEAR" else "WAIT_BEAR"
            out["watches"].append({
                "sym": sym, "leg": "REC_30M_BRK", "regime": last_reg,
                "ray_lvl": w["ray_lvl"], "ray_day": w["ray_day"], "z_val": w["z_val"],
                "trig_lvl": round(w["brk_lo"], 8), "sl_ref": round(w["brk_hi"], 8),
                "reclaimed": w["reclaimed"], "rem_bars_30m": rem,
                "state": st_lbl,
            })
    return out


def eval_30m_liq_orb1230(
    sym: str,
    candles_30m: list[dict[str, Any]],
    res_rays: list[dict[str, Any]],
    sup_rays: list[dict[str, Any]],
    *,
    h4_ts: list[int] | None = None,
    h4_ema: list[float] | None = None,
    ema233_4h: float | None = None,
    z_min: float = BOS5M_LIQ_Z_MIN,
    tol_frac: float = BOS5M_TOL_FRAC,
    win: int = BOS5M_LIQ_WIN,
    ttl_bars: int = 24,
    tp_r: float = ORB1230_TP_R,
    min_sl_pct: float = ORB1230_MIN_SL_PCT,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Evaluate `12:30`-type Liquidation-Ray ORB BOS (Short-in-Bear + SL>=1.0% + CHAND 2.5x ATR / 8.0R TP).

    Shifts active unbroken ORB box on the same `(ray_dk, touched_kind)` to the latest consecutive Z>1.75 bar.
    Leaves `BTC 23:00` complete rejection (`REJ_15M_BOS` / `BOS5M`) untouched.
    """
    out: dict[str, Any] = {"watches": [], "confirmed": []}
    if not candles_30m or (not res_rays and not sup_rays):
        return out
    if now_ts is None:
        now_ts = time.time()
    cur_30m_open = (int(now_ts) // 1800) * 1800
    closed = [c for c in sorted(candles_30m, key=lambda c: int(c.get("time") or 0)) if int(c.get("time") or 0) < cur_30m_open]
    n_c = len(closed)
    if n_c < 14:
        return out

    hi = [float(c.get("high") or 0.0) for c in closed]
    lo = [float(c.get("low") or 0.0) for c in closed]
    cl = [float(c.get("close") or 0.0) for c in closed]
    ts_l = [int(c.get("time") or 0) for c in closed]
    llq = np.asarray([max(0.0, float(c.get("long_liq") or 0.0)) for c in closed], dtype=np.float64)
    slq = np.asarray([max(0.0, float(c.get("short_liq") or 0.0)) for c in closed], dtype=np.float64)

    last_idx = n_c - 1
    scan_start = max(10, n_c - (ttl_bars + 4))
    watches: list[dict[str, Any]] = []
    last_emit_ts = -999999999

    for i in range(scan_start, n_c):
        bar_ts = ts_l[i]
        ci, hi_i, lo_i = cl[i], hi[i], lo[i]
        if hi_i <= 0.0 or lo_i <= 0.0 or ci <= 0.0:
            continue
        atr_i = compute_atr14_30m(closed[: i + 1])
        atr_use = atr_i if atr_i > 0.0 else max(hi_i - lo_i, 1e-12)
        e4 = _ema_at_bar(h4_ts, h4_ema, bar_ts + 1800, fallback_ema=ema233_4h if i == last_idx else None)
        regime = ("BEAR" if ci < e4 else "BULL") if e4 is not None else "N/A"

        nxt: list[dict[str, Any]] = []
        for w in watches:
            if i > w["exp_idx"]:
                continue
            fire_side = None
            sl_px = 0.0
            if ci > w["orb_hi"]:
                fire_side = "long"
                sl_px = w["orb_lo"] - 0.15 * atr_use
            elif ci < w["orb_lo"]:
                fire_side = "short"
                sl_px = w["orb_hi"] + 0.15 * atr_use
            if fire_side is not None:
                risk = (ci - sl_px) if fire_side == "long" else (sl_px - ci)
                if i == last_idx and risk > 0.0 and (bar_ts - last_emit_ts) >= 4 * 3600:
                    last_emit_ts = bar_ts
                    sl_pct = risk / ci
                    tp_px = ci + float(tp_r) * risk if fire_side == "long" else ci - float(tp_r) * risk
                    if fire_side == "long":
                        edge_tag = "WATCH_SHADOW_NEG"
                    elif regime != "BEAR":
                        edge_tag = "WATCH_SHADOW_FLAT"
                    elif sl_pct < ORB1230_MIN_SL_PCT:
                        edge_tag = "WATCH_SHADOW_SL1"
                    else:
                        edge_tag = "POS_SHADOW"
                    out["confirmed"].append({
                        "sym": sym,
                        "leg": "ORB1230_BOS",
                        "side": fire_side,
                        "regime": regime,
                        "edge_tag": edge_tag,
                        "liq_dir": w["liq_dir"],
                        "touched_kind": w["kind"],
                        "confirm_bar_ts": bar_ts,
                        "sweep_bar_ts": w["sweep_ts"],
                        "age_bars": i - w["sweep_idx"],
                        "entry_px": round(ci, 8),
                        "sl_px": round(sl_px, 8),
                        "tp_px": round(tp_px, 8),
                        "tp_r": float(tp_r),
                        "atr": round(atr_use, 8),
                        "ema233_4h": e4,
                        "z_val": w["z_val"],
                        "ray_lvl": w["ray_lvl"],
                        "ray_day": w["ray_day"],
                    })
                continue
            nxt.append(w)
        watches = nxt

        # Arm or shift active ORB watch when any 30m Z>z_min bar touches or crosses a 1D Ray
        zl = posmed_z(llq, i, win=win, min_w=10)
        zs = posmed_z(slq, i, win=win, min_w=10)
        zl_ok = math.isfinite(zl) and zl > z_min
        zs_ok = math.isfinite(zs) and zs > z_min
        if not (zl_ok or zs_ok):
            continue
        matched: list[tuple[str, dict[str, Any]]] = []
        for r in sup_rays:
            lv = float(r["lvl"])
            if lo_i <= lv * (1.0 + tol_frac) and hi_i >= lv * (1.0 - tol_frac):
                matched.append(("SUP", r))
                break
        for r in res_rays:
            lv = float(r["lvl"])
            if hi_i >= lv * (1.0 - tol_frac) and lo_i <= lv * (1.0 + tol_frac):
                matched.append(("RES", r))
                break
        for kind, r in matched:
            rdk = int(r.get("dk") or 0)
            watches = [w for w in watches if not (int(w["ray_dk"]) == rdk and w["kind"] == kind)]
            liq_dir = "LLQ" if (zl_ok and (not zs_ok or zl >= zs)) else "SLQ"
            z_use = float(zl if liq_dir == "LLQ" else zs)
            watches.append({
                "sym": sym, "kind": kind, "liq_dir": liq_dir,
                "ray_lvl": float(r["lvl"]), "ray_day": str(r.get("day") or ""), "ray_dk": rdk,
                "sweep_idx": i, "sweep_ts": bar_ts, "orb_hi": hi_i, "orb_lo": lo_i,
                "z_val": round(z_use, 2), "exp_idx": i + ttl_bars,
            })

    last_e4 = _ema_at_bar(h4_ts, h4_ema, ts_l[last_idx] + 1800, fallback_ema=ema233_4h)
    last_reg = ("BEAR" if cl[last_idx] < last_e4 else "BULL") if last_e4 is not None else "N/A"
    for w in watches:
        rem = w["exp_idx"] - last_idx
        if rem > 0:
            out["watches"].append({
                "sym": sym, "leg": "ORB1230_BOS", "regime": last_reg,
                "kind": w["kind"], "liq_dir": w["liq_dir"],
                "ray_lvl": w["ray_lvl"], "ray_day": w["ray_day"], "z_val": w["z_val"],
                "orb_hi": round(w["orb_hi"], 8), "orb_lo": round(w["orb_lo"], 8),
                "rem_bars_30m": rem, "state": "ARMED_BIDIR",
            })
    return out


class RayTracker:
    """Tracks 1D Naked Rays across active `:3058` assets and emits deduplicated touch alerts."""

    def __init__(
        self,
        engine: Any,
        *,
        cache_path: Path = DEFAULT_CACHE_PATH,
        alerts_path: Path = DEFAULT_ALERTS_PATH,
        bos5m_path: Path = DEFAULT_BOS5M_PATH,
        touch_pct: float = 0.25,
        near_pct: float = 1.00,
        reset_pct: float = 0.60,
        cooldown_sec: float = 1800.0,
        refresh_sec: float = 900.0,
        max_alerts: int = 50,
    ) -> None:
        self.engine = engine
        self.cache_path = Path(cache_path)
        self.alerts_path = Path(alerts_path)
        self.bos5m_path = Path(bos5m_path)
        self.touch_pct = float(touch_pct)
        self.near_pct = float(near_pct)
        self.reset_pct = float(reset_pct)
        self.cooldown_sec = float(cooldown_sec)
        self.refresh_sec = float(refresh_sec)
        self.max_alerts = int(max_alerts)

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._refresh_evt = threading.Event()
        self._thread: threading.Thread | None = None

        self._ready = False
        self._loading = False
        self._rebuilt_live_syms = 0
        self._last_error: str | None = None
        self._updated_utc: str | None = None
        self._cache_last_day: str | None = None
        self._rays: dict[str, dict[str, Any]] = {}
        self._prev_px: dict[str, float] = {}
        self._cooldowns: dict[tuple[str, str, str], float] = {}
        self._armed_outside: dict[tuple[str, str, str], bool] = {}

        self._seq = 0
        self._alerts: list[dict[str, Any]] = []
        self._bos_seq = 0
        self._bos_watches: dict[str, dict[str, Any]] = {}
        self._bos_open: dict[str, dict[str, Any]] = {}
        self._bos_closed: list[dict[str, Any]] = []
        self._bos_alerts: list[dict[str, Any]] = []
        self._bos_seen_bars: dict[str, float] = {}
        self._bos_cooldowns: dict[str, float] = {}
        self._last_5m_poll: dict[str, float] = {}
        self._fapi_backoff_until: float = 0.0
        self._cg_1d_enabled: bool = (self.cache_path == DEFAULT_CACHE_PATH)
        self._cg_1d_cache: dict[str, tuple[float, pd.DataFrame]] = {}
        self._ray1d_watches: list[dict[str, Any]] = []
        self._ray1d_recent_confirmed: list[dict[str, Any]] = []
        self._ray1d_seen_sigs: dict[str, float] = {}
        self._orb1230_watches: list[dict[str, Any]] = []
        self._orb1230_recent_confirmed: list[dict[str, Any]] = []
        self._orb1230_seen_sigs: dict[str, float] = {}
        self._load_alerts()
        self._load_bos5m()

    def _load_bos5m(self) -> None:
        try:
            if not self.bos5m_path.exists():
                return
            raw = json.loads(self.bos5m_path.read_text(encoding="utf-8"))
            self._bos_seq = int(raw.get("seq") or 0)
            watches = raw.get("watches") or {}
            open_pos = raw.get("open_positions") or {}
            closed = raw.get("closed_trades") or []
            alerts = raw.get("alerts") or []
            seen = raw.get("seen_bars") or {}
            cds = raw.get("cooldowns") or {}
            if isinstance(watches, dict):
                self._bos_watches = watches
            if isinstance(open_pos, dict):
                self._bos_open = open_pos
            if isinstance(closed, list):
                self._bos_closed = closed[:200]
            if isinstance(alerts, list):
                self._bos_alerts = alerts[: self.max_alerts]
            if isinstance(seen, dict):
                self._bos_seen_bars = {str(k): float(v) for k, v in seen.items()}
            if isinstance(cds, dict):
                self._bos_cooldowns = {str(k): float(v) for k, v in cds.items()}
        except Exception:
            return

    def _save_bos5m(self) -> None:
        try:
            self.bos5m_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.bos5m_path.with_suffix(".tmp")
            payload = {
                "seq": self._bos_seq,
                "watches": self._bos_watches,
                "open_positions": self._bos_open,
                "closed_trades": self._bos_closed[:200],
                "alerts": self._bos_alerts[: self.max_alerts],
                "seen_bars": dict(list(self._bos_seen_bars.items())[-400:]),
                "cooldowns": dict(list(self._bos_cooldowns.items())[-200:]),
            }
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, self.bos5m_path)
        except Exception:
            return

    def _load_alerts(self) -> None:
        try:
            if self.alerts_path.exists():
                raw = json.loads(self.alerts_path.read_text(encoding="utf-8"))
                self._seq = int(raw.get("seq") or 0)
                alerts = raw.get("alerts") or []
                if isinstance(alerts, list):
                    self._alerts = alerts[: self.max_alerts]
        except Exception:
            self._seq = 0
            self._alerts = []

    def _save_alerts(self) -> None:
        try:
            self.alerts_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.alerts_path.with_suffix(".tmp")
            payload = {"seq": self._seq, "alerts": self._alerts[: self.max_alerts]}
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, self.alerts_path)
        except Exception:
            return

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="ray-tracker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._refresh_evt.set()
        if self._thread:
            self._thread.join(timeout=3.0)

    def request_refresh(self) -> None:
        self._refresh_evt.set()

    def _loop(self) -> None:
        last_refresh = 0.0
        rebuilt_dk = 0
        caught_up = False
        while not self._stop.is_set():
            now = time.time()
            cur_dk = int(now) - (int(now) % 86400)
            if rebuilt_dk and cur_dk > rebuilt_dk and (now - cur_dk) >= 20.0:
                self._refresh_evt.set()
            if not caught_up and (now - last_refresh) >= 15.0:
                live_ready = sum(1 for v in self._engine_30m_snapshot().values() if v.get("candles"))
                active_cnt = len(self._active_syms())
                target_ready = max(10, int(0.8 * active_cnt)) if active_cnt else 10
                if live_ready > self._rebuilt_live_syms and (self._rebuilt_live_syms < target_ready or live_ready >= target_ready):
                    if live_ready >= target_ready:
                        caught_up = True
                    self._refresh_evt.set()
            if self._refresh_evt.is_set() or (now - last_refresh) >= self.refresh_sec:
                self._refresh_evt.clear()
                self._rebuild_rays()
                last_refresh = time.time()
                rebuilt_dk = int(last_refresh) - (int(last_refresh) % 86400)
            try:
                self.evaluate_live_prices()
                self.evaluate_bos5m()
                self.evaluate_ray1d_basket()
                self.evaluate_orb1230()
            except Exception as exc:
                with self._lock:
                    self._last_error = f"eval:{exc}"
            self._stop.wait(timeout=3.0)

    def _fetch_binance_5m_bars(self, sym: str, limit: int = 40) -> list[tuple[int, float, float, float, float, bool]]:
        now = time.time()
        if now < self._fapi_backoff_until:
            return []
        url = f"https://fapi.binance.com/fapi/v1/klines?symbol={sym}USDT&interval=5m&limit={int(limit)}"
        try:
            rows = json.loads(urllib.request.urlopen(url, timeout=8).read())
            out: list[tuple[int, float, float, float, float, bool]] = []
            last_idx = len(rows) - 1
            for idx, r in enumerate(rows):
                ts5 = int(r[0] // 1000)
                close_ms = int(r[6]) if len(r) > 6 else (int(r[0]) + 300_000 - 1)
                is_closed = (idx < last_idx) or (now * 1000.0 > close_ms)
                out.append((ts5, float(r[1]), float(r[2]), float(r[3]), float(r[4]), is_closed))
            return out
        except Exception as exc:
            msg = str(exc)
            if "429" in msg or "418" in msg:
                self._fapi_backoff_until = time.time() + 60.0
            return []

    def _engine_30m_snapshot(self) -> dict[str, dict[str, Any]]:
        """Read closed 30m CoinGlass candles + 4H EMA233 safely from `self.engine`."""
        snap: dict[str, dict[str, Any]] = {}
        eng_lock = getattr(self.engine, "_lock", None)
        caches = getattr(self.engine, "_caches", None)
        if not isinstance(caches, dict):
            return snap
        ctx_items: list[tuple[str, list[dict[str, Any]], list[int], list[float], float | None]] = []
        if eng_lock is not None:
            with eng_lock:
                for sym, cdict in caches.items():
                    if not isinstance(cdict, dict):
                        continue
                    cs = list(cdict.get("candles") or [])
                    h4t = [int(t) for t in (cdict.get("h4_ts") or [])]
                    h4e = [float(v) for v in (cdict.get("h4_ema") or [])]
                    ema4 = h4e[-1] if h4e else None
                    ctx_items.append((str(sym).upper(), cs, h4t, h4e, ema4))
        else:
            for sym, cdict in caches.items():
                if not isinstance(cdict, dict):
                    continue
                cs = list(cdict.get("candles") or [])
                h4t = [int(t) for t in (cdict.get("h4_ts") or [])]
                h4e = [float(v) for v in (cdict.get("h4_ema") or [])]
                ema4 = h4e[-1] if h4e else None
                ctx_items.append((str(sym).upper(), cs, h4t, h4e, ema4))
        for sym, cs, h4t, h4e, ema4 in ctx_items:
            snap[sym] = {"candles": cs, "h4_ts": h4t, "h4_ema": h4e, "ema233_4h": ema4}
        return snap

    def evaluate_ray1d_basket(
        self,
        *,
        candles_by_sym: dict[str, dict[str, Any]] | None = None,
        bars_15m_by_sym: dict[str, list[dict[str, Any]]] | None = None,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """Scan upgraded F5 1D-Ray Resistance BEAR basket (`REJ_15M_BOS` + `REC_30M_BRK`, 2.5ATR Chan) and dispatch."""
        if now_ts is None:
            now_ts = time.time()
        if candles_by_sym is None:
            candles_by_sym = self._engine_30m_snapshot()

        all_watches: list[dict[str, Any]] = []
        new_confirmed: list[dict[str, Any]] = []

        cur_30m_open = (int(now_ts) // 1800) * 1800

        def _is_sym_bear(rsym: str) -> bool:
            info = candles_by_sym.get(rsym)
            if not (isinstance(info, dict) and info.get("candles")):
                return False
            cl_list = [c for c in sorted(info["candles"], key=lambda c: int(c.get("time") or 0)) if int(c.get("time") or 0) < cur_30m_open]
            if not cl_list:
                return False
            last_c = cl_list[-1]
            e4 = _ema_at_bar(info.get("h4_ts"), info.get("h4_ema"), int(last_c["time"]) + 1800, fallback_ema=info.get("ema233_4h"))
            px = float(last_c.get("close") or 0.0)
            return e4 is not None and px > 0.0 and px < e4

        btc_bear = _is_sym_bear("BTC")
        eth_bear = _is_sym_bear("ETH")

        with self._lock:
            rays_copy = dict(self._rays)
            self._ray1d_seen_sigs = {k: v for k, v in self._ray1d_seen_sigs.items() if (now_ts - v) < 12 * 3600}

        # Pass 1: discover which symbols actually have an active 1D Resistance sweep watch needing 15m bars
        need_15m_syms: list[str] = []
        if bars_15m_by_sym is None:
            for sym, entry in rays_copy.items():
                if sym in COMM_SYMS:
                    continue
                cinfo = candles_by_sym.get(sym)
                if not cinfo:
                    continue
                pre = eval_30m_ray1d_basket(
                    sym,
                    cinfo.get("candles") or [],
                    entry.get("res") or [],
                    h4_ts=cinfo.get("h4_ts"),
                    h4_ema=cinfo.get("h4_ema"),
                    ema233_4h=cinfo.get("ema233_4h"),
                    btc_bear=btc_bear,
                    eth_bear=eth_bear,
                    bars_15m=None,
                    now_ts=now_ts,
                )
                if pre.get("need_15m"):
                    need_15m_syms.append(sym)
            fetched_15m: dict[str, list[dict[str, Any]]] = {}
            if need_15m_syms:
                with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                    for sym, b5 in ex.map(lambda s: (s, self._fetch_binance_5m_bars(s, limit=96)), need_15m_syms):
                        if b5:
                            fetched_15m[sym] = aggregate_5m_to_15m(b5, now_ts=now_ts)
            b15_map = fetched_15m
        else:
            b15_map = bars_15m_by_sym

        with self._lock:
            for sym, entry in rays_copy.items():
                if sym in COMM_SYMS:
                    continue
                cinfo = candles_by_sym.get(sym)
                if not cinfo:
                    continue
                res = eval_30m_ray1d_basket(
                    sym,
                    cinfo.get("candles") or [],
                    entry.get("res") or [],
                    h4_ts=cinfo.get("h4_ts"),
                    h4_ema=cinfo.get("h4_ema"),
                    ema233_4h=cinfo.get("ema233_4h"),
                    btc_bear=btc_bear,
                    eth_bear=eth_bear,
                    bars_15m=b15_map.get(sym, []),
                    now_ts=now_ts,
                )
                all_watches.extend(res["watches"])
                for sig in res["confirmed"]:
                    sk = f"{sig['sym']}:{sig['leg']}:{sig['confirm_bar_ts']}"
                    if sk in self._ray1d_seen_sigs:
                        continue
                    self._ray1d_seen_sigs[sk] = now_ts
                    new_confirmed.append(sig)
                    self._ray1d_recent_confirmed.insert(0, {
                        **sig,
                        "confirm_utc": datetime.datetime.fromtimestamp(sig["confirm_bar_ts"], tz=datetime.timezone.utc).strftime("%m-%d %H:%M"),
                    })
            self._ray1d_recent_confirmed = self._ray1d_recent_confirmed[:30]
            all_watches.sort(key=lambda w: (0 if str(w.get("state", "")).startswith("ARMED") else 1, -float(w.get("z_val") or 0.0), w["sym"]))
            self._ray1d_watches = all_watches

        if new_confirmed and hasattr(self.engine, "dispatch_ray1d_basket"):
            try:
                self.engine.dispatch_ray1d_basket(new_confirmed)
            except Exception as exc:
                with self._lock:
                    self._last_error = f"ray1d_dispatch:{exc}"
        return new_confirmed

    def evaluate_orb1230(
        self,
        *,
        candles_by_sym: dict[str, dict[str, Any]] | None = None,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """Scan 12:30-type Liq-Ray ORB watches & 30m BOS breaks (1:2 RR + trail, SHADOW_DRY_ONLY)."""
        if now_ts is None:
            now_ts = time.time()
        if candles_by_sym is None:
            candles_by_sym = self._engine_30m_snapshot()

        all_watches: list[dict[str, Any]] = []
        new_confirmed: list[dict[str, Any]] = []
        with self._lock:
            rays_copy = dict(self._rays)
            self._orb1230_seen_sigs = {k: v for k, v in self._orb1230_seen_sigs.items() if (now_ts - v) < 12 * 3600}
            for sym, entry in rays_copy.items():
                if sym in COMM_SYMS:
                    continue
                cinfo = candles_by_sym.get(sym)
                if not cinfo:
                    continue
                res = eval_30m_liq_orb1230(
                    sym,
                    cinfo.get("candles") or [],
                    entry.get("res") or [],
                    entry.get("sup") or [],
                    h4_ts=cinfo.get("h4_ts"),
                    h4_ema=cinfo.get("h4_ema"),
                    ema233_4h=cinfo.get("ema233_4h"),
                    tp_r=ORB1230_TP_R,
                    now_ts=now_ts,
                )
                all_watches.extend(res["watches"])
                for sig in res["confirmed"]:
                    sk = f"{sig['sym']}:{sig['side']}:{sig['confirm_bar_ts']}"
                    if sk in self._orb1230_seen_sigs:
                        continue
                    self._orb1230_seen_sigs[sk] = now_ts
                    new_confirmed.append(sig)
                    self._orb1230_recent_confirmed.insert(0, {
                        **sig,
                        "confirm_utc": datetime.datetime.fromtimestamp(sig["confirm_bar_ts"], tz=datetime.timezone.utc).strftime("%m-%d %H:%M"),
                    })
            self._orb1230_recent_confirmed = self._orb1230_recent_confirmed[:30]
            all_watches.sort(key=lambda w: (-float(w.get("z_val") or 0.0), w["sym"]))
            self._orb1230_watches = all_watches

        if new_confirmed and hasattr(self.engine, "dispatch_orb1230_basket"):
            try:
                self.engine.dispatch_orb1230_basket(new_confirmed)
            except Exception as exc:
                with self._lock:
                    self._last_error = f"orb1230_dispatch:{exc}"
        return new_confirmed

    def _push_bos_alert(self, kind: str, obj: dict[str, Any], now_ts: float) -> dict[str, Any]:
        self._bos_seq += 1
        alert = {
            "seq": self._bos_seq,
            "kind": kind,
            "ts": now_ts,
            "ts_utc": datetime.datetime.fromtimestamp(now_ts, tz=datetime.timezone.utc).strftime("%H:%M:%SZ"),
            "sym": obj["sym"],
            "side": obj["side"],
            "regime": obj.get("regime", "N/A"),
            "edge_gate": obj.get("edge_gate", ""),
            "ray_lvl": obj.get("ray_lvl"),
            "ray_day": obj.get("ray_day"),
            "bos_lvl": obj.get("bos_lvl"),
            "inv_lvl": obj.get("inv_lvl"),
            "entry_px": obj.get("entry_px"),
            "sl_px": obj.get("sl_px"),
            "tp_px": obj.get("tp_px"),
            "z_val": obj.get("z_val"),
        }
        self._bos_alerts.insert(0, alert)
        self._bos_alerts = self._bos_alerts[: self.max_alerts]
        return alert

    def evaluate_bos5m(
        self,
        *,
        candles_by_sym: dict[str, dict[str, Any]] | None = None,
        bars_5m_by_sym: dict[str, list[tuple[int, float, float, float, float, bool]]] | None = None,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """Scan 30m 1D-Ray Reject + Liq-Z watches and step active 5M BOS / shadow trades."""
        if now_ts is None:
            now_ts = time.time()
        if candles_by_sym is None:
            candles_by_sym = self._engine_30m_snapshot()

        dirty = False
        new_events: list[dict[str, Any]] = []
        live_edge_cands: list[dict[str, Any]] = []

        with self._lock:
            rays_copy = dict(self._rays)
            live_px_map = dict(self._prev_px)
            self._bos_seen_bars = {k: v for k, v in self._bos_seen_bars.items() if (now_ts - v) < 12 * 3600}
            self._bos_cooldowns = {k: v for k, v in self._bos_cooldowns.items() if v > now_ts}

            for sym, entry in rays_copy.items():
                if sym in COMM_SYMS:
                    continue
                cinfo = candles_by_sym.get(sym)
                if not cinfo:
                    continue
                cands = eval_30m_ray_rejection(
                    cinfo.get("candles") or [],
                    entry.get("res") or [],
                    entry.get("sup") or [],
                    ema233_4h=cinfo.get("ema233_4h"),
                    now_ts=now_ts,
                )
                for cand in cands:
                    side = cand["side"]
                    seen_k = f"{sym}:{side}:{cand['bar_ts']}:{cand['ray_dk']}"
                    if seen_k in self._bos_seen_bars:
                        continue
                    self._bos_seen_bars[seen_k] = now_ts
                    dirty = True
                    w_key = f"{sym}:{side}"
                    if w_key in self._bos_open:
                        continue
                    if self._bos_cooldowns.get(w_key, 0.0) > now_ts:
                        continue
                    prev_w = self._bos_watches.get(w_key)
                    if prev_w is not None and int(cand["bar_ts"]) <= int(prev_w.get("bar_ts") or 0):
                        continue
                    watch = {
                        "key": w_key,
                        "sym": sym,
                        "side": side,
                        "status": "ARMED",
                        "armed_ts": now_ts,
                        "armed_utc": datetime.datetime.fromtimestamp(now_ts, tz=datetime.timezone.utc).strftime("%m-%d %H:%M"),
                        "bar_utc": datetime.datetime.fromtimestamp(cand["bar_ts"], tz=datetime.timezone.utc).strftime("%m-%d %H:%M"),
                        "last_5m_ts": cand["close_ts"] - 300,
                        "ema233_4h": cinfo.get("ema233_4h"),
                        **cand,
                    }
                    self._bos_watches[w_key] = watch
                    new_events.append(self._push_bos_alert("WATCH_SHIFTED" if prev_w is not None else "WATCH_ARMED", watch, now_ts))

            needed_syms = sorted(
                {w["sym"] for w in self._bos_watches.values()} | {p["sym"] for p in self._bos_open.values()}
            )
            poll_syms: list[str] = []
            for sym in needed_syms:
                if bars_5m_by_sym is not None:
                    if sym in bars_5m_by_sym:
                        poll_syms.append(sym)
                elif (now_ts - self._last_5m_poll.get(sym, 0.0)) >= 12.0:
                    poll_syms.append(sym)
                    self._last_5m_poll[sym] = now_ts

        fetched_5m: dict[str, list[tuple[int, float, float, float, float, bool]]] = {}
        if bars_5m_by_sym is not None:
            for sym in poll_syms:
                fetched_5m[sym] = bars_5m_by_sym.get(sym) or []
        elif poll_syms:
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                for sym, rows in ex.map(lambda s: (s, self._fetch_binance_5m_bars(s, 120)), poll_syms):
                    if rows:
                        fetched_5m[sym] = rows

        with self._lock:
            for w_key in list(self._bos_watches.keys()):
                w = self._bos_watches[w_key]
                sym = w["sym"]
                bars = fetched_5m.get(sym)
                if bars is None:
                    if float(now_ts) > float(w.get("ttl_end_ts") or 0) + 30.0:
                        res = {"event": "EXPIRED", "reason": "ttl_wall_clock", "last_5m_ts": w.get("last_5m_ts")}
                    else:
                        continue
                else:
                    res = eval_5m_bos_step(w, bars, now_ts=now_ts)
                ev = res.get("event")
                if res.get("last_5m_ts") and int(res["last_5m_ts"]) != int(w.get("last_5m_ts") or 0):
                    w["last_5m_ts"] = int(res["last_5m_ts"])
                    dirty = True
                if ev == "CONFIRMED":
                    self._bos_watches.pop(w_key, None)
                    self._bos_cooldowns[w_key] = now_ts + BOS5M_COOLDOWN_SEC
                    pos = {
                        "key": w_key,
                        "sym": sym,
                        "side": w["side"],
                        "regime": w["regime"],
                        "edge_gate": w["edge_gate"],
                        "edge_note": w["edge_note"],
                        "ray_lvl": w["ray_lvl"],
                        "ray_day": w["ray_day"],
                        "bos_lvl": w["bos_lvl"],
                        "inv_lvl": w["inv_lvl"],
                        "z_val": w["z_val"],
                        "atr30": w["atr30"],
                        "confirm_bar_ts": res["confirm_bar_ts"],
                        "entry_ts": res["entry_ts"],
                        "entry_utc": datetime.datetime.fromtimestamp(res["entry_ts"], tz=datetime.timezone.utc).strftime("%m-%d %H:%M"),
                        "entry_px": res["entry_px"],
                        "sl_px": res["sl_px"],
                        "tp_px": res["tp_px"],
                        "risk_px": res["risk_px"],
                        "mark_px": res["entry_px"],
                        "trail_phase": "INITIAL",
                        "cur_r": 0.0,
                        "mfe_r": 0.0,
                        "mae_r": 0.0,
                        "last_5m_ts": int(res["entry_ts"]) - 300,
                    }
                    exit_info = update_shadow_position_5m(
                        pos, res.get("trailing_bars") or [], live_px=live_px_map.get(sym)
                    )
                    if exit_info:
                        pos.update(exit_info)
                        pos["exit_utc"] = datetime.datetime.fromtimestamp(exit_info["exit_ts"], tz=datetime.timezone.utc).strftime("%m-%d %H:%M")
                        self._bos_closed.insert(0, pos)
                        self._bos_closed = self._bos_closed[:200]
                        new_events.append(self._push_bos_alert("SHADOW_CLOSED", pos, now_ts))
                    else:
                        self._bos_open[w_key] = pos
                        new_events.append(self._push_bos_alert("BOS_CONFIRMED", pos, now_ts))
                        if (
                            str(w.get("edge_gate") or "") == "EDGE_PASS"
                            and str(w.get("side") or "").upper() == "SHORT"
                            and str(w.get("regime") or "").upper() == "BEAR"
                        ):
                            live_edge_cands.append({
                                "sym": sym,
                                "side": "short",
                                "regime": str(w["regime"]),
                                "edge_gate": str(w["edge_gate"]),
                                "confirm_bar_ts": int(res["confirm_bar_ts"]),
                                "sweep_bar_ts": int(w["bar_ts"]),
                                "entry_px": float(res["entry_px"]),
                                "sl_px": float(res["sl_px"]),
                                "tp_px": float(res["tp_px"]),
                                "atr": float(w["atr30"]),
                                "z_val": float(w["z_val"]),
                                "ray_day": str(w.get("ray_day") or ""),
                                "ema233_4h": w.get("ema233_4h"),
                            })
                    dirty = True
                elif ev in ("INVALIDATED", "EXPIRED"):
                    self._bos_watches.pop(w_key, None)
                    new_events.append(self._push_bos_alert(f"WATCH_{ev}", w, now_ts))
                    dirty = True

            for p_key in list(self._bos_open.keys()):
                pos = self._bos_open[p_key]
                sym = pos["sym"]
                bars = fetched_5m.get(sym) or []
                lpx = live_px_map.get(sym)
                exit_info = update_shadow_position_5m(pos, bars, live_px=lpx)
                if exit_info:
                    self._bos_open.pop(p_key, None)
                    pos.update(exit_info)
                    pos["exit_utc"] = datetime.datetime.fromtimestamp(exit_info["exit_ts"], tz=datetime.timezone.utc).strftime("%m-%d %H:%M")
                    self._bos_closed.insert(0, pos)
                    self._bos_closed = self._bos_closed[:200]
                    new_events.append(self._push_bos_alert("SHADOW_CLOSED", pos, now_ts))
                    dirty = True
                elif bars or lpx:
                    dirty = True

            if dirty:
                self._save_bos5m()
        if live_edge_cands and hasattr(self.engine, "dispatch_bos5m_basket"):
            try:
                self.engine.dispatch_bos5m_basket(live_edge_cands)
            except Exception as exc:
                with self._lock:
                    self._last_error = f"bos5m_dispatch:{exc}"
        return new_events

    def _active_syms(self) -> list[str]:
        try:
            st = self.engine.status_payload()
            syms = [str(a.get("sym") or "").upper() for a in (st.get("assets") or []) if a.get("sym")]
            if syms:
                return sorted(set(syms))
        except Exception:
            pass
        return sorted(str(s).upper() for s in (getattr(self.engine, "assets", []) or []))

    def _fetch_binance_closed_1d(self, sym: str) -> list[tuple[int, float, float, float]]:
        url = f"https://fapi.binance.com/fapi/v1/klines?symbol={sym}USDT&interval=1d&limit=15"
        rows = json.loads(urllib.request.urlopen(url, timeout=8).read())
        return [(int(r[0] // 1000), float(r[2]), float(r[3]), float(r[4])) for r in rows[:-1]]

    def _fetch_coinglass_1d_df(self, sym: str, pair: str, now_dk: int) -> pd.DataFrame:
        now_t = time.time()
        cached = self._cg_1d_cache.get(sym)
        if cached is not None and (now_t - cached[0]) < 3600.0 and not cached[1].empty:
            return cached[1]
        from scripts.cg_legend_cdp_pull import fetch_coinglass_series
        kl = fetch_coinglass_series(f"{pair}#kline", "d1", pages=1, sleep_sec=0.02)
        lq = fetch_coinglass_series(f"{pair}#aggregated_liq_kline", "d1", pages=1, sleep_sec=0.02)
        if not kl or not lq:
            return cached[1] if cached is not None else pd.DataFrame()
        lq_map: dict[int, tuple[float, float]] = {}
        for r in lq:
            if len(r) < 3 or r[0] is None:
                continue
            t = int(r[0])
            t = t // 1000 if t > 10**12 else t
            lq_map[t - (t % 86400)] = (max(0.0, float(r[1] or 0.0)), max(0.0, float(r[2] or 0.0)))
        rows_1d = []
        for r in kl:
            if len(r) < 5 or r[0] is None:
                continue
            t = int(r[0])
            t = t // 1000 if t > 10**12 else t
            dk = t - (t % 86400)
            if dk >= now_dk:
                continue
            slq, llq = lq_map.get(dk, (0.0, 0.0))
            rows_1d.append((dk, float(r[2]), float(r[3]), float(r[4]), llq, slq))
        if not rows_1d:
            return pd.DataFrame()
        out = pd.DataFrame(rows_1d, columns=["dk", "hi", "lo", "cl", "llq", "slq"]).sort_values("dk").drop_duplicates("dk", keep="last").reset_index(drop=True)
        out["cnt"] = 6
        self._cg_1d_cache[sym] = (now_t, out)
        return out

    def _rebuild_rays(self) -> None:
        with self._lock:
            self._loading = True
        try:
            snap_30m = self._engine_30m_snapshot() if self.engine is not None else {}
            if not self.cache_path.exists() and not snap_30m:
                with self._lock:
                    self._last_error = f"missing_cache:{self.cache_path.name}"
                    self._loading = False
                return

            active = set(self._active_syms())
            c4: dict[str, Any] = {}
            if self.cache_path.exists():
                with open(self.cache_path, "rb") as f:
                    cache = pickle.load(f)
                c4 = cache.get("c4") or {}
            now_sec = int(time.time())
            now_dk = now_sec - (now_sec % 86400)

            pair_map: dict[str, str] = {}
            for a in (getattr(self.engine, "assets", []) or []):
                if isinstance(a, dict) and a.get("sym") and a.get("cg_pair"):
                    pair_map[str(a["sym"]).upper()] = str(a["cg_pair"])

            cg_1d_frames: dict[str, pd.DataFrame] = {}
            if self._cg_1d_enabled:
                cg_targets = sorted(active)
                def _cg_worker(s: str):
                    try:
                        return s, self._fetch_coinglass_1d_df(s, pair_map.get(s, f"Binance_{s}USDT"), now_dk)
                    except Exception:
                        return s, pd.DataFrame()
                if cg_targets:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
                        for s, df_cg in ex.map(_cg_worker, cg_targets):
                            if df_cg is not None and len(df_cg) >= MIN_WARMUP_DAYS + 2:
                                cg_1d_frames[s] = df_cg

            built: dict[str, dict[str, Any]] = {}
            max_last_dk = 0
            for sym in sorted(active):
                cg_used = sym in cg_1d_frames
                d_c4 = cg_1d_frames.get(sym, pd.DataFrame())
                val = c4.get(sym) if not cg_used else None
                if isinstance(val, dict):
                    ts_raw = val.get("ts")
                    ts = np.asarray([] if ts_raw is None else ts_raw, dtype=np.int64)
                    if len(ts) > 0:
                        if ts[-1] > 10**12:
                            ts = ts // 1000
                        dk = ts - (ts % 86400)
                        df = pd.DataFrame({
                            "ts": ts,
                            "dk": dk,
                            "hi": np.asarray(val["hi"], dtype=np.float64),
                            "lo": np.asarray(val["lo"], dtype=np.float64),
                            "cl": np.asarray(val["cl"], dtype=np.float64),
                            "llq": np.nan_to_num(np.asarray(val["llq"], dtype=np.float64), nan=0.0),
                            "slq": np.nan_to_num(np.asarray(val["slq"], dtype=np.float64), nan=0.0),
                        }).sort_values("ts").drop_duplicates("ts", keep="last")
                        d_c4 = df.groupby("dk", sort=True).agg(
                            hi=("hi", "max"), lo=("lo", "min"), cl=("cl", "last"),
                            llq=("llq", "sum"), slq=("slq", "sum"), cnt=("cl", "count"),
                        ).reset_index()
                        d_c4 = d_c4[d_c4["cnt"] >= 5].reset_index(drop=True)

                # Merge completed UTC daily candles built from live closed 30m engine bars
                # so frozen _hf_cache_407 trailing/missing days (e.g. 12-26 5-bar / 12-27+) roll forward automatically.
                d_live = pd.DataFrame()
                live_cs = (snap_30m.get(sym) or {}).get("candles") or []
                if live_cs:
                    rows_30m = []
                    for c in live_cs:
                        t_c = int(c.get("time") or 0)
                        if t_c > 10**12:
                            t_c //= 1000
                        if t_c <= 0 or (t_c + 1800) > now_sec:
                            continue
                        dk_c = t_c - (t_c % 86400)
                        if dk_c >= now_dk:
                            continue
                        hi_c = float(c.get("high") or 0.0)
                        lo_c = float(c.get("low") or 0.0)
                        cl_c = float(c.get("close") or 0.0)
                        if hi_c <= 0.0 or lo_c <= 0.0 or cl_c <= 0.0:
                            continue
                        rows_30m.append((
                            t_c,
                            dk_c,
                            hi_c,
                            lo_c,
                            cl_c,
                            float(c.get("long_liq") or 0.0),
                            float(c.get("short_liq") or 0.0),
                        ))
                    if rows_30m:
                        df_live = pd.DataFrame(rows_30m, columns=["ts", "dk", "hi", "lo", "cl", "llq", "slq"]).sort_values("ts").drop_duplicates("ts", keep="last")
                        d_live = df_live.groupby("dk", sort=True).agg(
                            hi=("hi", "max"), lo=("lo", "min"), cl=("cl", "last"),
                            llq=("llq", "sum"), slq=("slq", "sum"), cnt=("cl", "count"),
                        ).reset_index()
                        d_live = d_live[d_live["cnt"] >= 40].reset_index(drop=True)

                if not d_live.empty and not d_c4.empty:
                    if cg_used:
                        max_cg_dk = int(d_c4["dk"].max())
                        d_tail = d_live[d_live["dk"] > max_cg_dk]
                        d = pd.concat([d_c4, d_tail], ignore_index=True).sort_values("dk").reset_index(drop=True) if not d_tail.empty else d_c4
                    else:
                        live_dks = set(d_live["dk"].astype(int).tolist())
                        d = pd.concat([d_c4[~d_c4["dk"].isin(live_dks)], d_live], ignore_index=True).sort_values("dk").reset_index(drop=True)
                elif not d_live.empty:
                    d = d_live
                else:
                    d = d_c4

                if len(d) < MIN_WARMUP_DAYS + 2:
                    continue
                last_dk = int(d["dk"].iloc[-1])
                if last_dk > max_last_dk:
                    max_last_dk = last_dk
                res_lvls, sup_lvls = compute_1d_naked_rays(
                    d["dk"].values, d["hi"].values, d["lo"].values, d["cl"].values,
                    d["llq"].values, d["slq"].values, now_dk=now_dk,
                )
                built[sym] = {
                    "last_dk": last_dk,
                    "last_cl": float(d["cl"].iloc[-1]),
                    "res": res_lvls,
                    "sup": sup_lvls,
                    "d_markov_base": (
                        d["dk"].values, d["hi"].values, d["lo"].values, d["cl"].values,
                        d["llq"].values, d["slq"].values,
                    ),
                }

            # Live breach check against completed Binance UTC 1D closes after cache/CG last_dk
            breach_syms = list(built.keys())
            closed_map: dict[str, list[tuple[int, float, float, float]]] = {}

            def _worker(sym: str):
                try:
                    return sym, self._fetch_binance_closed_1d(sym)
                except Exception:
                    return sym, None

            if breach_syms:
                with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
                    for sym, rows in ex.map(_worker, breach_syms):
                        if rows:
                            closed_map[sym] = rows

            for sym, entry in built.items():
                dk_b, hi_b, lo_b, cl_b, ll_b, sl_b = entry.pop("d_markov_base")
                live_closed = closed_map.get(sym)
                if live_closed:
                    last_dk = entry["last_dk"]
                    res_ok = []
                    for o in entry["res"]:
                        breached = False
                        tested = o["tested"]
                        for dk1, h1, _l1, c1 in live_closed:
                            if dk1 <= last_dk:
                                continue
                            if c1 > o["lvl"]:
                                breached = True
                                break
                            if h1 >= o["lvl"]:
                                tested = True
                        if not breached:
                            o["tested"] = tested
                            res_ok.append(o)
                    sup_ok = []
                    for o in entry["sup"]:
                        breached = False
                        tested = o["tested"]
                        for dk1, _h1, l1, c1 in live_closed:
                            if dk1 <= last_dk:
                                continue
                            if c1 < o["lvl"]:
                                breached = True
                                break
                            if l1 <= o["lvl"]:
                                tested = True
                        if not breached:
                            o["tested"] = tested
                            sup_ok.append(o)
                    entry["res"] = res_ok
                    entry["sup"] = sup_ok
                    newest_closed = [r for r in live_closed if r[0] > last_dk]
                    if newest_closed:
                        newest_sorted = sorted(newest_closed, key=lambda r: r[0])
                        entry["last_cl"] = float(newest_sorted[-1][3])
                        dk_b = np.concatenate([dk_b, np.asarray([int(r[0]) for r in newest_sorted], dtype=np.int64)])
                        hi_b = np.concatenate([hi_b, np.asarray([float(r[1]) for r in newest_sorted], dtype=np.float64)])
                        lo_b = np.concatenate([lo_b, np.asarray([float(r[2]) for r in newest_sorted], dtype=np.float64)])
                        cl_b = np.concatenate([cl_b, np.asarray([float(r[3]) for r in newest_sorted], dtype=np.float64)])
                        zeros_add = np.zeros(len(newest_sorted), dtype=np.float64)
                        ll_b = np.concatenate([ll_b, zeros_add])
                        sl_b = np.concatenate([sl_b, zeros_add])
                entry["liq_markov"] = compute_liq_day_markov_state(
                    dk_b, hi_b, lo_b, cl_b, ll_b, sl_b, now_dk=now_dk,
                )

            with self._lock:
                self._rays = built
                self._rebuilt_live_syms = sum(1 for v in snap_30m.values() if v.get("candles"))
                self._ready = True
                self._loading = False
                self._last_error = None
                self._updated_utc = datetime.datetime.now(tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
                if max_last_dk > 0:
                    self._cache_last_day = datetime.datetime.fromtimestamp(max_last_dk, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
        except Exception as exc:
            with self._lock:
                self._last_error = f"rebuild:{exc}"
                self._loading = False

    def evaluate_live_prices(
        self,
        price_snapshot: dict[str, dict[str, Any]] | None = None,
        *,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """Check live prices against all unbreached rays; emit deduplicated touch alerts."""
        if now_ts is None:
            now_ts = time.time()
        if price_snapshot is None:
            st = self.engine.status_payload()
            price_snapshot = {}
            for a in st.get("assets") or []:
                sym = str(a.get("sym") or "").upper()
                px = a.get("price")
                if sym and px is not None:
                    price_snapshot[sym] = {
                        "price": float(px),
                        "ema233_4h": a.get("ema233_4h"),
                        "h4_atr": a.get("h4_atr"),
                        "atr": a.get("atr"),
                        "d_ema233_pct": a.get("d_ema233_pct"),
                        "delta_sym": a.get("delta_sym"),
                        "mt5_sym": a.get("mt5_sym"),
                    }

        new_alerts: list[dict[str, Any]] = []
        with self._lock:
            rays_copy = self._rays
            for sym, entry in rays_copy.items():
                info = price_snapshot.get(sym)
                if not info:
                    continue
                px = float(info["price"])
                if px <= 0.0:
                    continue
                prev = self._prev_px.get(sym)
                self._prev_px[sym] = px
                e233 = info.get("ema233_4h")
                regime = ("BULL" if px > float(e233) else "BEAR") if e233 else "N/A"

                for side, lvls in (("RES", entry["res"]), ("SUP", entry["sup"])):
                    for o in lvls:
                        lvl = float(o["lvl"])
                        dist_pct = abs(lvl - px) / px * 100.0
                        key = (sym, side, str(o["day"]))
                        crossed = (
                            prev is not None
                            and (
                                (side == "RES" and prev < lvl <= px)
                                or (side == "SUP" and prev > lvl >= px)
                            )
                        )
                        is_touch = (dist_pct <= self.touch_pct) or crossed

                        if dist_pct >= self.reset_pct:
                            self._armed_outside[key] = True
                        if not is_touch:
                            continue

                        last_t = self._cooldowns.get(key, 0.0)
                        re_armed = self._armed_outside.get(key, True)
                        if (now_ts - last_t) < self.cooldown_sec and not (re_armed and (now_ts - last_t) >= 60.0):
                            continue

                        self._cooldowns[key] = now_ts
                        self._armed_outside[key] = False
                        self._seq += 1
                        alert = {
                            "seq": self._seq,
                            "ts": now_ts,
                            "ts_utc": datetime.datetime.fromtimestamp(now_ts, tz=datetime.timezone.utc).strftime("%H:%M:%SZ"),
                            "sym": sym,
                            "side": side,
                            "ray": lvl,
                            "origin_day": o["day"],
                            "price": px,
                            "dist_pct": round(dist_pct, 3),
                            "crossed": bool(crossed),
                            "tested": bool(o.get("tested")),
                            "regime": regime,
                            "rk": o.get("rk"),
                            "z": o.get("z"),
                        }
                        self._alerts.insert(0, alert)
                        new_alerts.append(alert)

            if new_alerts:
                self._alerts = self._alerts[: self.max_alerts]
                self._save_alerts()
        return new_alerts

    def payload(self) -> dict[str, Any]:
        """Return compact JSON payload for `GET /api/rays`."""
        st: dict[str, Any] | None = None
        try:
            st = self.engine.status_payload()
            live_assets = {str(a.get("sym") or "").upper(): a for a in (st.get("assets") or []) if a.get("sym")}
        except Exception:
            live_assets = {}

        snap_30m = self._engine_30m_snapshot() if self.engine is not None else {}
        now_f = time.time()
        rows: list[dict[str, Any]] = []
        touch_cnt = 0
        near_cnt = 0
        mk_counts: dict[str, int] = {
            "BEAR_HOLD": 0, "BEAR_CHALLENGE": 0, "BULL_HOLD": 0, "BULL_CHALLENGE": 0,
            "EARLY_BULL": 0, "EARLY_BEAR": 0, "NEUTRAL": 0,
        }
        with self._lock:
            for sym in sorted(live_assets.keys()):
                a = live_assets[sym]
                px_raw = a.get("price")
                if px_raw is None or float(px_raw) <= 0.0:
                    continue
                px = float(px_raw)
                e233 = a.get("ema233_4h")
                atr4 = a.get("h4_atr") or a.get("atr")
                regime = ("BULL" if px > float(e233) else "BEAR") if e233 else "N/A"
                entry = self._rays.get(sym)
                res_pick = pick_clean_rays(entry["res"], px, True, side_px=entry.get("last_cl")) if entry else []
                sup_pick = pick_clean_rays(entry["sup"], px, False, side_px=entry.get("last_cl")) if entry else []
                nr = res_pick[0] if res_pick else None
                ns = sup_pick[0] if sup_pick else None
                nr_pct = round(abs(nr["lvl"] - px) / px * 100.0, 2) if nr else None
                ns_pct = round(abs(ns["lvl"] - px) / px * 100.0, 2) if ns else None
                nr_atr = round(abs(nr["lvl"] - px) / float(atr4), 2) if (nr and atr4 and float(atr4) > 0) else None
                ns_atr = round(abs(ns["lvl"] - px) / float(atr4), 2) if (ns and atr4 and float(atr4) > 0) else None
                mk = update_liq_markov_intraday(
                    entry.get("liq_markov") if entry else None,
                    (snap_30m.get(sym) or {}).get("candles"),
                    now_ts=now_f,
                )
                ms_key = str(mk.get("mstate") or "NEUTRAL")
                if ms_key in ("SHIFT_BULL", "BULL_HOLD"):
                    mk_counts["BULL_HOLD"] += 1
                elif ms_key == "BULL_CHALLENGE":
                    mk_counts["BULL_CHALLENGE"] += 1
                elif ms_key in ("SHIFT_BEAR", "BEAR_HOLD"):
                    mk_counts["BEAR_HOLD"] += 1
                elif ms_key == "BEAR_CHALLENGE":
                    mk_counts["BEAR_CHALLENGE"] += 1
                else:
                    mk_counts["NEUTRAL"] += 1
                if str(mk.get("early_shift") or "").startswith("EARLY_BULL"):
                    mk_counts["EARLY_BULL"] += 1
                elif str(mk.get("early_shift") or "").startswith("EARLY_BEAR"):
                    mk_counts["EARLY_BEAR"] += 1

                watch_l = self._bos_watches.get(f"{sym}:LONG")
                watch_s = self._bos_watches.get(f"{sym}:SHORT")
                watch_tag = None
                if watch_s or watch_l:
                    w = watch_s or watch_l
                    watch_tag = f"WATCH_{w['side']}@{w['bos_lvl']}"

                status = "CLEAR"
                best_pct = 999.0
                if nr_pct is not None and nr_pct <= self.touch_pct:
                    status = "TOUCH_RES"
                    best_pct = nr_pct
                elif ns_pct is not None and ns_pct <= self.touch_pct:
                    status = "TOUCH_SUP"
                    best_pct = ns_pct
                elif watch_l:
                    status = "WATCH_5M_L"
                    best_pct = ns_pct if ns_pct is not None else 0.5
                elif watch_s:
                    status = "WATCH_5M_S"
                    best_pct = nr_pct if nr_pct is not None else 0.5
                elif nr_pct is not None and nr_pct <= self.near_pct:
                    status = "NEAR_RES"
                    best_pct = nr_pct
                elif ns_pct is not None and ns_pct <= self.near_pct:
                    status = "NEAR_SUP"
                    best_pct = ns_pct
                else:
                    vals = [v for v in (nr_pct, ns_pct) if v is not None]
                    if vals:
                        best_pct = min(vals)

                if status.startswith("TOUCH_"):
                    touch_cnt += 1
                elif status.startswith("NEAR_") or status.startswith("WATCH_5M_"):
                    near_cnt += 1

                rows.append({
                    "sym": sym,
                    "is_comm": sym in COMM_SYMS,
                    "regime": regime,
                    "price": px,
                    "status": status,
                    "watch_tag": watch_tag,
                    "best_pct": None if best_pct >= 999.0 else round(best_pct, 2),
                    "nearest_res": {**nr, "dist_pct": nr_pct, "dist_atr": nr_atr} if nr else None,
                    "nearest_sup": {**ns, "dist_pct": ns_pct, "dist_atr": ns_atr} if ns else None,
                    "res_rays": res_pick,
                    "sup_rays": sup_pick,
                    "markov": mk,
                })

            rows.sort(key=lambda r: (
                0 if r["status"].startswith("TOUCH_") else (1 if r["status"].startswith("WATCH_5M_") else (2 if r["status"].startswith("NEAR_") else 3)),
                r["best_pct"] if r["best_pct"] is not None else 999.0,
                r["sym"],
            ))
            now_f = time.time()
            watches_out = []
            for w in sorted(self._bos_watches.values(), key=lambda x: x["armed_ts"], reverse=True):
                rem_sec = max(0, int(float(w["ttl_end_ts"]) - now_f))
                rem_bars = max(0, int(math.ceil(rem_sec / 300.0)))
                watches_out.append({
                    **w,
                    "live_px": self._prev_px.get(w["sym"]),
                    "rem_min": round(rem_sec / 60.0, 1),
                    "rem_bars_5m": rem_bars,
                })
            open_out = sorted(self._bos_open.values(), key=lambda x: x["entry_ts"], reverse=True)
            closed_out = list(self._bos_closed[:50])
            edge_closed = [t for t in self._bos_closed if t.get("edge_gate") == "EDGE_PASS"]
            tot_r = round(sum(float(t.get("r_mult") or 0.0) for t in self._bos_closed), 2)
            edge_r = round(sum(float(t.get("r_mult") or 0.0) for t in edge_closed), 2)
            wins_all = sum(1 for t in self._bos_closed if float(t.get("r_mult") or 0.0) > 0.0)
            wins_edge = sum(1 for t in edge_closed if float(t.get("r_mult") or 0.0) > 0.0)
            open_r = round(sum(float(p.get("cur_r") or 0.0) for p in open_out), 2)

            return {
                "ok": True,
                "ready": self._ready,
                "loading": self._loading,
                "error": self._last_error,
                "updated_utc": self._updated_utc,
                "cache_last_day": self._cache_last_day,
                "touch_pct": self.touch_pct,
                "near_pct": self.near_pct,
                "active_count": len(rows),
                "tracked_count": len(self._rays),
                "touch_count": touch_cnt,
                "near_count": near_cnt,
                "latest_seq": self._seq,
                "alerts": list(self._alerts[:25]),
                "markov_summary": mk_counts,
                "rows": rows,
                "bos5m": {
                    "dry_only": not bool(
                        isinstance(st, dict)
                        and st.get("delta_exec_enabled")
                        and (st.get("bos5m_status") or {}).get("live_enabled")
                    ),
                    "live_enabled": bool(isinstance(st, dict) and (st.get("bos5m_status") or {}).get("live_enabled")),
                    "mode": (st.get("bos5m_status", {}).get("mode") if isinstance(st, dict) else None) or "SHADOW_DRY_ONLY",
                    "latest_seq": self._bos_seq,
                    "armed_count": len(watches_out),
                    "open_count": len(open_out),
                    "closed_count": len(self._bos_closed),
                    "summary": {
                        "total_r": tot_r,
                        "open_r": open_r,
                        "win_rate_pct": round((wins_all / len(self._bos_closed)) * 100.0, 1) if self._bos_closed else 0.0,
                        "edge_pass_n": len(edge_closed),
                        "edge_pass_r": edge_r,
                        "edge_pass_wr_pct": round((wins_edge / len(edge_closed)) * 100.0, 1) if edge_closed else 0.0,
                        "bt_short_bear": "N=1613 WR=34.5% PF=1.25 Avg=+0.1707R (IS+152.4 / OOS+123.0)",
                        "bt_long_warning": "N=3454 WR=24.8% PF=0.78 Avg=-0.1720R (WATCH_ONLY)",
                    },
                    "watches": watches_out,
                    "open_positions": open_out,
                    "closed_trades": closed_out,
                    "alerts": list(self._bos_alerts[:20]),
                },
                "ray_day": {
                    "model": "RAY1D_BEAR_F6_SYNC2",
                    "legs": ["REJ_15M_BOS", "REC_30M_BRK"],
                    "live_enabled": bool(st.get("ray1d_status", {}).get("live_enabled")) if isinstance(st, dict) else False,
                    "mode": (st.get("ray1d_status", {}).get("mode") if isinstance(st, dict) else None) or "SHADOW_DRY_ONLY",
                    "watches": list(self._ray1d_watches[:30]),
                    "recent_confirmed": list(self._ray1d_recent_confirmed[:15]),
                    "verdict": "F6_D60_SYNC2_CLM125_N225_WR54_PF255_NET178R_OOS63R_OPF215_MDD18R_SH305_DSR85",
                },
                "orb1230": {
                    "model": "ORB1230_BOS_2R_TRAIL",
                    "dry_only": True,
                    "watches": list(self._orb1230_watches[:30]),
                    "recent_confirmed": list(self._orb1230_recent_confirmed[:15]),
                    "verdict": "SHADOW_S_BEAR_PF108_NET220R_L_WATCH_NEG_PF077",
                },
            }
