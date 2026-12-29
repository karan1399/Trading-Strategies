"""Causal 407-asset 30M + 5M exact-replay backtest for:
  - Setup A: 1D Naked Ray Break + 30m Liq-Z -> Retest & Rejection (Short & Long)
  - Setup B: Unbreached 1D Naked Ray Sweep + 30m Liq-Z Reject -> 30m BOS (Long & Short)

Exact indicator parity:
  - 1D Naked Rays: completed UTC 1D candles built from 30M bars, detectMode=0
    (Rank% >= 72 OR posmed_Z >= 1.25), dom >= 1.50, lookback=60d, warmup=10d,
    minAge=2d, breachMode=0 (1D close), dedup=0.10% keeping outermost/earliest origin,
    sidePx = last completed 1D close.
  - 30m Liq-Z: exact `posmed_log1p_z(win=288, min_hist=48)` matching
    `scripts/coinglass_legend_agg_liq_zscore.js` (`Z > 1.75` primary, `Z > 1.25` ablation).
  - 4H EMA233 regime: strictly completed 4H closes (`close_ts <= bar_ts`).
  - Point-in-time liquidity gate: trailing 24h (`48` x 30m) quote volume >= $2M.
  - Execution: next 30m bar OPEN (= first 5M open), exact 5M intrabar SL-first replay,
    8h funding accrual from `fund_bp`, 12bp RT baseline + 24bp RT stress.
  - Controls: matched No-Liq controls for BOTH Setup A and B + random 30m drift baselines
    segmented by side x 4H regime.
  - Poison-after-T test (`--poison-check`): overwrites all data > T and asserts 0.0 diff.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import math
import os
import pathlib
import sys
import time
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
DATA_30M = REPO_ROOT / "historical_data" / "cryptohft_agg_liq" / "30M"
DATA_5M = REPO_ROOT / "historical_data" / "cryptohft_agg_liq" / "5M"
OUT_JSON = REPO_ROOT / "research" / "out_30m_retest_bos.json"

SPLIT_TS = int(datetime.datetime(2026, 6, 1, tzinfo=datetime.timezone.utc).timestamp())
MIN_QVOL24 = 2_000_000.0
WIN_30M = 288
MIN_HIST_30M = 48
TOL_PCT = 0.0015       # 0.15% touch/retest tolerance around 1D ray
TTL_BARS = 16          # 8h on 30m
SL_PAD_ATR = 0.25      # wick extreme +/- 0.25 * ATR14_30m
MIN_SL_PCT = 0.0025    # skip impossible micro-stops (<0.25%)
MAX_SL_PCT = 0.0800    # skip ultra-wide stops (>8%)
MAX_HOLD_30M = 192     # 96h (4 days) max hold
FEE_BASE_RT = 0.0012   # 12bp RT
FEE_STR_RT = 0.0024    # 24bp RT
FUND_PERIOD_SEC = 28800


def posmed_z_at(raw: np.ndarray, idx: int, win: int, min_w: int) -> float:
    """Exact parity with `calcZ` in Legend JS (`posmed_log1p_z`)."""
    if idx < min_w:
        return float("nan")
    val = float(raw[idx])
    if not math.isfinite(val) or val <= 0.0:
        return -1.0 if (math.isfinite(val) and val == 0.0) else float("nan")
    st = max(0, idx - win)
    seg = raw[st:idx]
    valid = seg[np.isfinite(seg) & (seg >= 0.0)]
    hc = len(valid)
    if hc < min_w:
        return float("nan")
    pos = valid[valid > 0.0]
    if len(pos) < min(10, min_w):
        return float("nan")
    med_pos = float(np.median(pos))
    inv_s = 1.0 / max(1.0, med_pos)
    y_pos = np.log1p(pos * inv_s)
    s1 = float(np.sum(y_pos))
    s2 = float(np.sum(y_pos * y_pos))
    mu = s1 / hc
    vr = s2 / hc - mu * mu
    sd = max(0.15, math.sqrt(vr if vr > 0.0 else 0.0))
    return (math.log1p(val * inv_s) - mu) / sd


def rank_pct_at(y: np.ndarray, idx: int, win: int, min_w: int) -> float:
    if idx < min_w:
        return float("nan")
    st = max(0, idx - win)
    seg = y[st:idx]
    if len(seg) == 0:
        return float("nan")
    return float(np.sum(seg <= y[idx])) / len(seg) * 100.0


def wilder_atr14(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray) -> np.ndarray:
    n = len(cl)
    out = np.empty(n, dtype=np.float64)
    if n == 0:
        return out
    tr = np.empty(n, dtype=np.float64)
    tr[0] = hi[0] - lo[0]
    if n > 1:
        pc = cl[:-1]
        tr[1:] = np.maximum(hi[1:] - lo[1:], np.maximum(np.abs(hi[1:] - pc), np.abs(lo[1:] - pc)))
    tr = np.where(np.isfinite(tr), tr, 0.0)
    s = 0.0
    for i in range(n):
        if i < 14:
            s += tr[i]
            out[i] = (s / 14.0) if i == 13 else tr[i]
        else:
            out[i] = (out[i - 1] * 13.0 + tr[i]) / 14.0
    return out


def causal_4h_ema233(ts: np.ndarray, cl: np.ndarray) -> np.ndarray:
    """Return 4H EMA233 known at each 30m bar open (strictly completed 4H bars)."""
    n = len(ts)
    out = np.full(n, np.nan, dtype=np.float64)
    k4 = (ts.astype(np.int64) // 14400) * 14400
    alpha = 2.0 / (233.0 + 1.0)
    ema = float("nan")
    cnt = 0
    cur_k = -1
    cur_cl = float("nan")
    for i in range(n):
        b = int(k4[i])
        if cur_k == -1:
            cur_k = b
        elif b != cur_k:
            if math.isfinite(cur_cl):
                if math.isnan(ema):
                    ema = cur_cl
                else:
                    ema = ema + alpha * (cur_cl - ema)
                cnt += 1
            cur_k = b
        if cnt >= 20:
            out[i] = ema
        cur_cl = float(cl[i])
    return out


def _pick_outer_zones(lvls: list[dict[str, Any]], side_px: float, want_above: bool, dedup_frac: float = 0.0010, max_dist_frac: float = 0.35, max_side: int = 4) -> list[dict[str, Any]]:
    if side_px <= 0.0 or not lvls:
        return []
    filt = [
        o for o in lvls
        if abs(o["lvl"] - side_px) / side_px <= max_dist_frac
        and (o["lvl"] >= side_px if want_above else o["lvl"] <= side_px)
    ]
    filt.sort(key=lambda o: abs(o["lvl"] - side_px))
    out: list[dict[str, Any]] = []
    for cand in filt:
        match = -1
        for m, cur in enumerate(out):
            if abs(cur["lvl"] - cand["lvl"]) / max(cand["lvl"], 1e-12) < dedup_frac:
                match = m
                break
        if match >= 0:
            cur = out[match]
            better = (
                (cand["lvl"] > cur["lvl"] or (cand["lvl"] == cur["lvl"] and cand["dk"] < cur["dk"]))
                if want_above
                else (cand["lvl"] < cur["lvl"] or (cand["lvl"] == cur["lvl"] and cand["dk"] < cur["dk"]))
            )
            if better:
                out[match] = cand
        elif len(out) < max_side:
            out.append(cand)
    return out


def build_daily_state_map(ts: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, llq: np.ndarray, slq: np.ndarray) -> dict[int, tuple[list[dict[str, Any]], list[dict[str, Any]], float]]:
    """Precompute active unbreached 1D rays available strictly AT day_key `dk` (using only completed days < dk)."""
    n = len(ts)
    day_keys = (ts.astype(np.int64) // 86400) * 86400
    days: list[tuple[int, float, float, float, float, float]] = []
    cur_d = -1
    d_hi = -1e18
    d_lo = 1e18
    d_cl = float("nan")
    d_llq = 0.0
    d_slq = 0.0
    d_cnt = 0
    for i in range(n):
        dk = int(day_keys[i])
        lv = float(llq[i])
        sv = float(slq[i])
        lv = lv if (math.isfinite(lv) and lv > 0.0) else 0.0
        sv = sv if (math.isfinite(sv) and sv > 0.0) else 0.0
        if dk != cur_d:
            if cur_d != -1 and d_cnt >= 36 and d_hi > d_lo:
                days.append((cur_d, d_hi, d_lo, d_cl, d_llq, d_slq))
            cur_d, d_hi, d_lo, d_cl, d_llq, d_slq, d_cnt = dk, float(hi[i]), float(lo[i]), float(cl[i]), lv, sv, 1
        else:
            if hi[i] > d_hi:
                d_hi = float(hi[i])
            if lo[i] < d_lo:
                d_lo = float(lo[i])
            d_cl = float(cl[i])
            d_llq += lv
            d_slq += sv
            d_cnt += 1
    if cur_d != -1 and d_cnt >= 36 and d_hi > d_lo:
        days.append((cur_d, d_hi, d_lo, d_cl, d_llq, d_slq))

    d_len = len(days)
    if d_len < 15:
        return {}
    raw_l = np.array([x[4] for x in days], dtype=np.float64)
    raw_s = np.array([x[5] for x in days], dtype=np.float64)
    y_l = np.log1p(raw_l)
    y_s = np.log1p(raw_s)

    res_lvls: list[dict[str, Any]] = []
    sup_lvls: list[dict[str, Any]] = []
    pending_res: list[tuple[int, dict[str, Any]]] = []
    pending_sup: list[tuple[int, dict[str, Any]]] = []
    state_by_next_day: dict[int, tuple[list[dict[str, Any]], list[dict[str, Any]], float]] = {}

    for i in range(d_len):
        dk, d_hi, d_lo, d_cl, lv, sv = days[i]
        # Activate rays whose age reaches >= 2 days at end of day i (available starting dk + 86400)
        still_pr = []
        for idx_o, o in pending_res:
            if (i - idx_o) >= 1:  # at start of next day (i+1), age = (i+1)-idx_o >= 2
                if d_cl <= o["lvl"]:
                    res_lvls.append(o)
            else:
                still_pr.append((idx_o, o))
        pending_res = still_pr

        still_ps = []
        for idx_o, o in pending_sup:
            if (i - idx_o) >= 1:
                if d_cl >= o["lvl"]:
                    sup_lvls.append(o)
            else:
                still_ps.append((idx_o, o))
        pending_sup = still_ps

        # Breach existing active rays by completed 1D close
        res_lvls = [o for o in res_lvls if d_cl <= o["lvl"]]
        sup_lvls = [o for o in sup_lvls if d_cl >= o["lvl"]]

        # Detect new 1D spike day (strictly causal over prior 60 days)
        if i >= 10:
            z_l = posmed_z_at(raw_l, i, 60, 10)
            z_s = posmed_z_at(raw_s, i, 60, 10)
            rk_l = rank_pct_at(y_l, i, 60, 10)
            rk_s = rank_pct_at(y_s, i, 60, 10)
            if lv > 0.0 and lv >= sv * 1.50 and ((math.isfinite(rk_l) and rk_l >= 72.0) or (math.isfinite(z_l) and z_l >= 1.25)):
                pending_res.append((i, {"lvl": d_hi, "dk": dk}))
            if sv > 0.0 and sv >= lv * 1.50 and ((math.isfinite(rk_s) and rk_s >= 72.0) or (math.isfinite(z_s) and z_s >= 1.25)):
                pending_sup.append((i, {"lvl": d_lo, "dk": dk}))

        # Snapshot valid for the NEXT UTC day (dk + 86400)
        top_r = _pick_outer_zones(res_lvls, d_cl, True)
        bot_s = _pick_outer_zones(sup_lvls, d_cl, False)
        state_by_next_day[dk + 86400] = (top_r, bot_s, d_cl)

    return state_by_next_day


def replay_5m(
    ts5: np.ndarray,
    op5: np.ndarray,
    hi5: np.ndarray,
    lo5: np.ndarray,
    cl5: np.ndarray,
    fund5: np.ndarray,
    entry_ts: int,
    side: int,        # +1 long, -1 short
    sl_px: float,
    tp_r: float,
    max_hold_sec: int,
) -> tuple[float, float, float, int] | None:
    """Exact 5M intrabar SL-first replay returning (ret_r_base, ret_r_str, funding_r, exit_ts)."""
    i0 = int(np.searchsorted(ts5, entry_ts, side="left"))
    if i0 >= len(ts5) or abs(float(ts5[i0]) - entry_ts) > 600:
        return None
    entry = float(op5[i0])
    if not (math.isfinite(entry) and entry > 0.0):
        return None
    risk = (entry - sl_px) if side == 1 else (sl_px - entry)
    if risk <= 0.0:
        return None
    risk_pct = risk / entry
    if risk_pct < MIN_SL_PCT or risk_pct > MAX_SL_PCT:
        return None
    tp_px = entry + side * tp_r * risk
    end_ts = entry_ts + max_hold_sec
    last_i = i0
    exit_px = float("nan")
    fund_cost_pct = 0.0
    prev_fb = int(ts5[i0] // FUND_PERIOD_SEC)

    for j in range(i0, len(ts5)):
        tj = int(ts5[j])
        if tj >= end_ts:
            exit_px = float(op5[j])
            last_i = j
            break
        fb = tj // FUND_PERIOD_SEC
        if fb > prev_fb:
            # Funding charged at 00/08/16 UTC marks: long pays when fund_bp > 0
            fbp = float(fund5[j]) if math.isfinite(fund5[j]) else 0.0
            fund_cost_pct += side * (fbp / 10000.0)
            prev_fb = fb
        oj, hj, lj = float(op5[j]), float(hi5[j]), float(lo5[j])
        if side == 1:
            if oj <= sl_px:
                exit_px = oj
                last_i = j
                break
            if lj <= sl_px:
                exit_px = sl_px
                last_i = j
                break
            if oj >= tp_px:
                exit_px = oj
                last_i = j
                break
            if hj >= tp_px:
                exit_px = tp_px
                last_i = j
                break
        else:
            if oj >= sl_px:
                exit_px = oj
                last_i = j
                break
            if hj >= sl_px:
                exit_px = sl_px
                last_i = j
                break
            if oj <= tp_px:
                exit_px = oj
                last_i = j
                break
            if lj <= tp_px:
                exit_px = tp_px
                last_i = j
                break
        last_i = j

    if math.isnan(exit_px):
        exit_px = float(cl5[last_i])
    raw_ret = side * (exit_px - entry) / entry
    gross_r = raw_ret / risk_pct
    fund_r = fund_cost_pct / risk_pct
    fee_base_r = FEE_BASE_RT / risk_pct
    fee_str_r = FEE_STR_RT / risk_pct
    return (gross_r - fee_base_r - fund_r, gross_r - fee_str_r - fund_r, fund_r, int(ts5[last_i]))


def _run_symbol_variants(sym: str, df30: pd.DataFrame, df5: pd.DataFrame, max_ts: int | None = None, seed: int = 42) -> list[dict[str, Any]]:
    ts = df30["ts"].values.astype(np.int64)
    if max_ts is not None:
        mask = ts <= max_ts
        df30 = df30.loc[mask]
        ts = df30["ts"].values.astype(np.int64)
    n = len(ts)
    if n < WIN_30M + 500:
        return []

    op = df30["open"].values.astype(np.float64)
    hi = df30["high"].values.astype(np.float64)
    lo = df30["low"].values.astype(np.float64)
    cl = df30["close"].values.astype(np.float64)
    qv = df30["qvol"].values.astype(np.float64)
    llq = np.nan_to_num(df30["long_liq_usd"].values.astype(np.float64), nan=0.0)
    slq = np.nan_to_num(df30["short_liq_usd"].values.astype(np.float64), nan=0.0)

    # Trailing 24h qvol (strictly causal: bars [i-48..i-1])
    qv_cs = np.concatenate(([0.0], np.cumsum(np.nan_to_num(qv, nan=0.0))))
    qvol24 = np.zeros(n, dtype=np.float64)
    qvol24[48:] = qv_cs[48:-1] - qv_cs[:-49]

    atr = wilder_atr14(hi, lo, cl)
    ema4h = causal_4h_ema233(ts, cl)
    daily_states = build_daily_state_map(ts, hi, lo, cl, llq, slq)
    if not daily_states:
        return []

    ts5 = df5["ts"].values.astype(np.int64)
    if max_ts is not None:
        df5 = df5.loc[ts5 <= max_ts]
        ts5 = df5["ts"].values.astype(np.int64)
    op5 = df5["open"].values.astype(np.float64)
    hi5 = df5["high"].values.astype(np.float64)
    lo5 = df5["low"].values.astype(np.float64)
    cl5 = df5["close"].values.astype(np.float64)
    fund5 = df5["fund_bp"].values.astype(np.float64) if "fund_bp" in df5.columns else np.zeros(len(ts5), dtype=np.float64)

    # Lazy cached posmed_z on demand (exact parity with Legend)
    z_l_cache: dict[int, float] = {}
    z_s_cache: dict[int, float] = {}

    def get_zl(idx: int) -> float:
        v = z_l_cache.get(idx)
        if v is None:
            v = posmed_z_at(llq, idx, WIN_30M, MIN_HIST_30M)
            z_l_cache[idx] = v
        return v

    def get_zs(idx: int) -> float:
        v = z_s_cache.get(idx)
        if v is None:
            v = posmed_z_at(slq, idx, WIN_30M, MIN_HIST_30M)
            z_s_cache[idx] = v
        return v

    # Armed watches: key = (variant, side, dk_level) -> dict
    # To keep runtime fast and clean, track active list of watches per variant
    armed_a: dict[str, list[dict[str, Any]]] = {
        "A_Z175_SIMPLE": [],
        "A_Z175_WICK35": [],
        "A_Z125_SIMPLE": [],
        "A_NOLIQ_SIMPLE": [],
        "A_NOLIQ_WICK35": [],
    }
    armed_b: dict[str, list[dict[str, Any]]] = {
        "B_Z175_PREV": [],
        "B_Z175_LIQ": [],
        "B_Z175_SW3": [],
        "B_Z125_PREV": [],
        "B_NOLIQ_PREV": [],
        "B_NOLIQ_SW3": [],
    }
    # Prevent duplicate armed/entry bursts on same (variant, side, lvl_key)
    seen_brk: set[tuple[str, int, int, int]] = set()
    cooldown: dict[tuple[str, int], int] = {}

    trades: list[dict[str, Any]] = []
    day_keys = (ts // 86400) * 86400
    max_hold_sec = MAX_HOLD_30M * 1800

    def record(variant: str, side: int, i: int, sl_px: float, regime: str):
        if i + 1 >= n:
            return
        cd_key = (variant, side)
        if i <= cooldown.get(cd_key, -999):
            return
        entry_ts = int(ts[i + 1])
        r2 = replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, side, sl_px, 2.0, max_hold_sec)
        if r2 is None:
            return
        r3 = replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, side, sl_px, 3.0, max_hold_sec)
        if r3 is None:
            return
        cooldown[cd_key] = i + 8  # 4h per-variant-side cooldown
        trades.append({
            "v": variant,
            "sym": sym,
            "side": "L" if side == 1 else "S",
            "reg": regime,
            "ts": entry_ts,
            "oos": int(entry_ts >= SPLIT_TS),
            "r2": r2[0], "r2s": r2[1],
            "r3": r3[0], "r3s": r3[1],
        })

    # Pre-mark daily ray changes to avoid checking same ray multiple times in Setup A
    for i in range(WIN_30M + 2, n - 2):
        if qvol24[i] < MIN_QVOL24:
            continue
        dk = int(day_keys[i])
        st = daily_states.get(dk)
        if st is None:
            continue
        res_rays, sup_rays, _side_px = st
        e = ema4h[i]
        regime = ("BULL" if cl[i] > e else "BEAR") if math.isfinite(e) else "NA"
        oi, hi_i, lo_i, ci = op[i], hi[i], lo[i], cl[i]
        rng = max(hi_i - lo_i, 1e-12)
        atr_i = atr[i] if math.isfinite(atr[i]) and atr[i] > 0 else rng
        up_wick_frac = (hi_i - max(oi, ci)) / rng
        dn_wick_frac = (min(oi, ci) - lo_i) / rng

        # 1) Check existing Setup A armed retests BEFORE arming new ones
        for vname, wlist in armed_a.items():
            if not wlist:
                continue
            need_wick = "WICK35" in vname
            nxt = []
            for w in wlist:
                if i > w["exp"]:
                    continue
                lvl = w["lvl"]
                side = w["side"]
                # Wait at least 1 bar after break before retest
                if i <= w["brk_i"]:
                    nxt.append(w)
                    continue
                if side == -1:
                    # Short retest of broken SUP from below
                    if hi_i >= lvl * (1.0 - TOL_PCT) and ci < lvl:
                        if (not need_wick) or (up_wick_frac >= 0.35 and ci <= oi):
                            record(vname, -1, i, hi_i + SL_PAD_ATR * atr_i, regime)
                            continue
                else:
                    # Long retest of broken RES from above
                    if lo_i <= lvl * (1.0 + TOL_PCT) and ci > lvl:
                        if (not need_wick) or (dn_wick_frac >= 0.35 and ci >= oi):
                            record(vname, 1, i, lo_i - SL_PAD_ATR * atr_i, regime)
                            continue
                nxt.append(w)
            armed_a[vname] = nxt

        # 2) Check existing Setup B armed BOS BEFORE arming new ones
        for vname, wlist in armed_b.items():
            if not wlist:
                continue
            nxt = []
            for w in wlist:
                if i > w["exp"]:
                    continue
                side = w["side"]
                # Invalidate if price closes through sweep extreme SL anchor before BOS
                if side == 1 and ci < w["inv"]:
                    continue
                if side == -1 and ci > w["inv"]:
                    continue
                if side == 1 and ci > w["bos"]:
                    record(vname, 1, i, w["inv"] - SL_PAD_ATR * atr_i, regime)
                    continue
                if side == -1 and ci < w["bos"]:
                    record(vname, -1, i, w["inv"] + SL_PAD_ATR * atr_i, regime)
                    continue
                nxt.append(w)
            armed_b[vname] = nxt

        # 3) Detect new Setup A breaks & Setup B sweeps on bar i
        prev_cl = cl[i - 1]
        # Broken/swept SUP rays (below prior day close)
        for ray in sup_rays:
            lvl = ray["lvl"]
            rdk = ray["dk"]
            # Setup A SHORT break: first 30m close below lvl (prev_cl >= lvl and ci < lvl)
            if prev_cl >= lvl and ci < lvl:
                zl = get_zl(i)
                for vname, zmin in (("A_Z175_SIMPLE", 1.75), ("A_Z175_WICK35", 1.75), ("A_Z125_SIMPLE", 1.25), ("A_NOLIQ_SIMPLE", -99.0), ("A_NOLIQ_WICK35", -99.0)):
                    skey = (vname, -1, dk, rdk)
                    if skey not in seen_brk and zl > zmin:
                        seen_brk.add(skey)
                        armed_a[vname].append({"side": -1, "lvl": lvl, "brk_i": i, "exp": i + TTL_BARS})

            # Setup B LONG sweep/reject: wicked into/below lvl, closed back above lvl
            if lo_i <= lvl * (1.0 + TOL_PCT) and ci > lvl:
                zl = get_zl(i)
                bos_prev = float(hi[i - 1])
                bos_liq = float(hi_i)
                bos_sw3 = float(max(hi[i - 3], hi[i - 2], hi[i - 1]))
                for vname, zmin, bos in (
                    ("B_Z175_PREV", 1.75, bos_prev),
                    ("B_Z175_LIQ", 1.75, bos_liq),
                    ("B_Z175_SW3", 1.75, bos_sw3),
                    ("B_Z125_PREV", 1.25, bos_prev),
                    ("B_NOLIQ_PREV", -99.0, bos_prev),
                    ("B_NOLIQ_SW3", -99.0, bos_sw3),
                ):
                    if zl > zmin and bos > ci:
                        skey = (vname, 1, dk, rdk)
                        if skey not in seen_brk:
                            seen_brk.add(skey)
                            armed_b[vname].append({"side": 1, "bos": bos, "inv": lo_i, "exp": i + TTL_BARS})

        # Broken/swept RES rays (above prior day close)
        for ray in res_rays:
            lvl = ray["lvl"]
            rdk = ray["dk"]
            # Setup A LONG break: first 30m close above lvl (prev_cl <= lvl and ci > lvl)
            if prev_cl <= lvl and ci > lvl:
                zs = get_zs(i)
                for vname, zmin in (("A_Z175_SIMPLE", 1.75), ("A_Z175_WICK35", 1.75), ("A_Z125_SIMPLE", 1.25), ("A_NOLIQ_SIMPLE", -99.0), ("A_NOLIQ_WICK35", -99.0)):
                    skey = (vname, 1, dk, rdk)
                    if skey not in seen_brk and zs > zmin:
                        seen_brk.add(skey)
                        armed_a[vname].append({"side": 1, "lvl": lvl, "brk_i": i, "exp": i + TTL_BARS})

            # Setup B SHORT sweep/reject: wicked into/above lvl, closed back below lvl
            if hi_i >= lvl * (1.0 - TOL_PCT) and ci < lvl:
                zs = get_zs(i)
                bos_prev = float(lo[i - 1])
                bos_liq = float(lo_i)
                bos_sw3 = float(min(lo[i - 3], lo[i - 2], lo[i - 1]))
                for vname, zmin, bos in (
                    ("B_Z175_PREV", 1.75, bos_prev),
                    ("B_Z175_LIQ", 1.75, bos_liq),
                    ("B_Z175_SW3", 1.75, bos_sw3),
                    ("B_Z125_PREV", 1.25, bos_prev),
                    ("B_NOLIQ_PREV", -99.0, bos_prev),
                    ("B_NOLIQ_SW3", -99.0, bos_sw3),
                ):
                    if zs > zmin and bos < ci:
                        skey = (vname, -1, dk, rdk)
                        if skey not in seen_brk:
                            seen_brk.add(skey)
                            armed_b[vname].append({"side": -1, "bos": bos, "inv": hi_i, "exp": i + TTL_BARS})

    # Random baseline (40 deterministic bars per asset, matching 1.5*ATR14_30m SL & exact 5M replay)
    rng = np.random.default_rng(seed + (sum(ord(c) for c in sym) % 10000))
    elig = np.where((np.arange(n) >= WIN_30M + 48) & (np.arange(n) < n - 10) & (qvol24 >= MIN_QVOL24))[0]
    if len(elig) > 0:
        picks = rng.choice(elig, size=min(40, len(elig)), replace=False)
        for idx in picks:
            i = int(idx)
            e = ema4h[i]
            regime = ("BULL" if cl[i] > e else "BEAR") if math.isfinite(e) else "NA"
            atr_i = atr[i]
            if not (math.isfinite(atr_i) and atr_i > 0):
                continue
            entry_ts = int(ts[i + 1])
            for side, sl_px in ((1, op[i + 1] - 1.5 * atr_i), (-1, op[i + 1] + 1.5 * atr_i)):
                r2 = replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, side, sl_px, 2.0, max_hold_sec)
                r3 = replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, side, sl_px, 3.0, max_hold_sec)
                if r2 is None or r3 is None:
                    continue
                trades.append({
                    "v": "BASE_RAND",
                    "sym": sym,
                    "side": "L" if side == 1 else "S",
                    "reg": regime,
                    "ts": entry_ts,
                    "oos": int(entry_ts >= SPLIT_TS),
                    "r2": r2[0], "r2s": r2[1],
                    "r3": r3[0], "r3s": r3[1],
                })
    return trades


def _worker(sym: str) -> list[dict[str, Any]]:
    p30 = DATA_30M / f"{sym}.parquet"
    p5 = DATA_5M / f"{sym}.parquet"
    if not (p30.exists() and p5.exists()):
        return []
    cols30 = ["ts", "open", "high", "low", "close", "qvol", "long_liq_usd", "short_liq_usd"]
    cols5 = ["ts", "open", "high", "low", "close", "fund_bp"]
    try:
        df30 = pd.read_parquet(p30, columns=cols30)
        df5 = pd.read_parquet(p5, columns=cols5)
    except Exception:
        return []
    return _run_symbol_variants(sym, df30, df5)


def run_poison_check() -> bool:
    syms = ["BTC", "ETH", "SOL", "LINK", "DOGE"]
    cuts = [
        int(datetime.datetime(2025, 12, 1, tzinfo=datetime.timezone.utc).timestamp()),
        int(datetime.datetime(2026, 4, 1, tzinfo=datetime.timezone.utc).timestamp()),
        int(datetime.datetime(2026, 8, 1, tzinfo=datetime.timezone.utc).timestamp()),
    ]
    cols30 = ["ts", "open", "high", "low", "close", "qvol", "long_liq_usd", "short_liq_usd"]
    cols5 = ["ts", "open", "high", "low", "close", "fund_bp"]
    max_diff = 0.0
    for sym in syms:
        df30 = pd.read_parquet(DATA_30M / f"{sym}.parquet", columns=cols30)
        df5 = pd.read_parquet(DATA_5M / f"{sym}.parquet", columns=cols5)
        full = _run_symbol_variants(sym, df30, df5)
        for cut in cuts:
            # Poison every row strictly > cut with extreme garbage
            d30p = df30.copy()
            d5p = df5.copy()
            m30 = d30p["ts"] > cut
            m5 = d5p["ts"] > cut
            for c in ("open", "high", "low", "close", "qvol", "long_liq_usd", "short_liq_usd"):
                d30p.loc[m30, c] = float("nan")
            for c in ("open", "high", "low", "close", "fund_bp"):
                d5p.loc[m5, c] = 999999.0
            pois = _run_symbol_variants(sym, d30p, d5p)
            safe_ts = cut - MAX_HOLD_30M * 1800 - 3600
            a = [(t["v"], t["side"], t["ts"], round(t["r2"], 8), round(t["r3"], 8)) for t in full if t["ts"] <= safe_ts and t["v"] != "BASE_RAND"]
            b = [(t["v"], t["side"], t["ts"], round(t["r2"], 8), round(t["r3"], 8)) for t in pois if t["ts"] <= safe_ts and t["v"] != "BASE_RAND"]
            if a != b:
                print(f"POISON_FAIL sym={sym} cut={cut} len_full={len(a)} len_pois={len(b)}")
                sa, sb = set(a), set(b)
                print("  only_full:", list(sa - sb)[:5])
                print("  only_pois:", list(sb - sa)[:5])
                return False
            for xa, xb in zip(a, b):
                max_diff = max(max_diff, abs(xa[3] - xb[3]), abs(xa[4] - xb[4]))
    print(f"POISON_PASS syms={len(syms)} cuts={len(cuts)} max_diff={max_diff:.6f}")
    return True


def summarize(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    if not rows:
        return {"n": 0}
    vals = np.array([r[key] for r in rows], dtype=np.float64)
    vals_s = np.array([r[key + "s"] for r in rows], dtype=np.float64)
    is_v = np.array([r[key] for r in rows if r["oos"] == 0], dtype=np.float64)
    oos_v = np.array([r[key] for r in rows if r["oos"] == 1], dtype=np.float64)
    pos = float(np.sum(vals[vals > 0]))
    neg = float(-np.sum(vals[vals < 0]))
    pf = pos / neg if neg > 0 else float("inf")
    pos_s = float(np.sum(vals_s[vals_s > 0]))
    neg_s = float(-np.sum(vals_s[vals_s < 0]))
    pf_s = pos_s / neg_s if neg_s > 0 else float("inf")
    return {
        "n": len(vals),
        "wr": round(float(np.mean(vals > 0) * 100.0), 1),
        "pf": round(pf, 2),
        "avg": round(float(np.mean(vals)), 4),
        "tot": round(float(np.sum(vals)), 1),
        "is_tot": round(float(np.sum(is_v)), 1) if len(is_v) else 0.0,
        "is_avg": round(float(np.mean(is_v)), 4) if len(is_v) else 0.0,
        "oos_tot": round(float(np.sum(oos_v)), 1) if len(oos_v) else 0.0,
        "oos_avg": round(float(np.mean(oos_v)), 4) if len(oos_v) else 0.0,
        "str_tot": round(float(np.sum(vals_s)), 1),
        "str_pf": round(pf_s, 2),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--poison-check", action="store_true")
    ap.add_argument("--workers", type=int, default=max(2, min(8, os.cpu_count() or 4)))
    args = ap.parse_args()

    if args.poison_check:
        ok = run_poison_check()
        sys.exit(0 if ok else 1)

    t0 = time.time()
    syms = sorted(p.stem for p in DATA_30M.glob("*.parquet") if (DATA_5M / p.name).exists())
    print(f"Scanning {len(syms)} assets on {args.workers} workers...")
    all_trades: list[dict[str, Any]] = []
    with concurrent.futures.ProcessPoolExecutor(max_workers=args.workers) as ex:
        for res in ex.map(_worker, syms):
            if res:
                all_trades.extend(res)
    dt = time.time() - t0
    print(f"Done in {dt:.1f}s | total trades={len(all_trades)}")

    by_v: dict[str, list[dict[str, Any]]] = {}
    for t in all_trades:
        by_v.setdefault(t["v"], []).append(t)

    variants = [
        "A_Z175_SIMPLE", "A_Z175_WICK35", "A_Z125_SIMPLE", "A_NOLIQ_SIMPLE", "A_NOLIQ_WICK35",
        "B_Z175_PREV", "B_Z175_LIQ", "B_Z175_SW3", "B_Z125_PREV", "B_NOLIQ_PREV", "B_NOLIQ_SW3",
    ]
    out: dict[str, Any] = {"assets": len(syms), "elapsed_sec": round(dt, 1), "split": "2026-06-01", "results": {}}

    for rkey, rlbl in (("r2", "2.0R"), ("r3", "3.0R")):
        print(f"\n=== {rlbl} FIXED TP | 12bp/24bp RT + 8h Funding | 5M SL-First ===")
        print(f"{'VARIANT':<16} {'SIDE':<5} {'REG':<5} {'N':>6} {'WR%':>5} {'PF':>5} {'AVG':>8} {'TOT':>8} {'IS':>8} {'OOS':>8} {'STR24':>8} {'SPF':>5}")
        res_block: dict[str, Any] = {}
        for v in variants:
            rows = by_v.get(v, [])
            for side, reg_f in (("ALL", None), ("S", None), ("L", None), ("S", "BEAR"), ("L", "BULL")):
                sub = [x for x in rows if (side == "ALL" or x["side"] == side) and (reg_f is None or x["reg"] == reg_f)]
                s = summarize(sub, rkey)
                if s["n"] == 0:
                    continue
                lbl = f"{v}|{side}|{reg_f or 'ALL'}"
                res_block[lbl] = s
                print(f"{v:<16} {side:<5} {(reg_f or 'ALL'):<5} {s['n']:>6} {s['wr']:>5.1f} {s['pf']:>5.2f} {s['avg']:>+8.4f} {s['tot']:>+8.1f} {s['is_tot']:>+8.1f} {s['oos_tot']:>+8.1f} {s['str_tot']:>+8.1f} {s['str_pf']:>5.2f}")
        print(f"--- BASELINE RANDOM 30M ({rlbl}) ---")
        brows = by_v.get("BASE_RAND", [])
        for side, reg_f in (("S", None), ("S", "BEAR"), ("S", "BULL"), ("L", None), ("L", "BULL"), ("L", "BEAR")):
            sub = [x for x in brows if x["side"] == side and (reg_f is None or x["reg"] == reg_f)]
            s = summarize(sub, rkey)
            if s["n"] == 0:
                continue
            lbl = f"BASE_RAND|{side}|{reg_f or 'ALL'}"
            res_block[lbl] = s
            print(f"{'BASE_RAND':<16} {side:<5} {(reg_f or 'ALL'):<5} {s['n']:>6} {s['wr']:>5.1f} {s['pf']:>5.2f} {s['avg']:>+8.4f} {s['tot']:>+8.1f} {s['is_tot']:>+8.1f} {s['oos_tot']:>+8.1f} {s['str_tot']:>+8.1f} {s['str_pf']:>5.2f}")
        out["results"][rlbl] = res_block

    OUT_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"\nSaved -> {OUT_JSON}")


if __name__ == "__main__":
    main()
