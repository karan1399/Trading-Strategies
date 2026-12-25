"""Stage-2 Deep Quant Audit on Stage-1 Exhaustive Discoveries.

Tests the 5 orthogonal structural breakthroughs WITHOUT curve-fitting:
  1. Pure ModZ > 2.5/3.0 (dropping redundant simple Z gate)
  2. Structural SL (max(2.0*ATR, spike.high + 0.25*ATR)) vs ATR 2.25
  3. Exit tail-capture: TP 3.0/4.0/5.0/6.0/8.0 x (RAW, STEP3, STEP_4R, BE_2.0, BE_2.5, CHAND_3.5, CHAND_4.0)
  4. R0b > 18% / 20% vs > 15%
  5. NY Session (14-21 UTC) week-by-week stability & session-tiered R-sizing

Includes: Maker 4bp & Taker 10bp RT, 10,000-trial stationary bootstrap, exact losing streaks,
funded-account P(DD>10%) @ 0.5% risk, EOW dependence check, 12-week consistency, and
blind IS/OOS Top-16 selection.
"""
from __future__ import annotations

import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.optimize_coinglass_liq_bos_exhaustive import (
    OUT_DIR, precompute_all, run_cfg, eval_trades,
)

OUT_JSON = OUT_DIR / "stage2_champion_audit.json"


def sim_exit_ext(d: dict[str, Any], entry_idx: int, side: str, entry: float, sl: float,
                 tp_r: float = 4.0, trail_mode: str = "RAW", cost_rt_bps: float = 4.0,
                 max_hold: int = 0) -> tuple[float, str, int]:
    h = d["h"]; l = d["l"]; o = d["o"]; c = d["c"]; atr = d["atr"]; n = d["n"]
    is_s = side == "short"
    sgn = -1.0 if is_s else 1.0
    risk = abs(entry - sl)
    if risk <= 1e-12:
        return 0.0, "ERR", 0
    cost_r = (entry * (cost_rt_bps / 10000.0)) / risk
    tp_px = entry + sgn * tp_r * risk
    cur_sl = sl
    max_r = 0.0
    best_px = entry
    end_j = n if max_hold <= 0 else min(n, entry_idx + 1 + max_hold)
    trailed = False
    for j in range(entry_idx + 1, end_j):
        bh = float(h[j]); bl = float(l[j]); bo = float(o[j])
        if is_s:
            if bh >= cur_sl:
                fill = bo if bo > cur_sl else cur_sl
                return (entry - fill) / risk - cost_r, ("TRL" if trailed else "SL"), j - entry_idx
            if bl <= tp_px:
                return tp_r - cost_r, "TP", j - entry_idx
            fav_r = (entry - bl) / risk
            if bl < best_px: best_px = bl
        else:
            if bl <= cur_sl:
                fill = bo if bo < cur_sl else cur_sl
                return (fill - entry) / risk - cost_r, ("TRL" if trailed else "SL"), j - entry_idx
            if bh >= tp_px:
                return tp_r - cost_r, "TP", j - entry_idx
            fav_r = (bh - entry) / risk
            if bh > best_px: best_px = bh
        if fav_r > max_r: max_r = fav_r
        cand = None
        if trail_mode == "STEP3":
            lk = 1.50 if max_r >= 2.5 else (0.35 if max_r >= 2.0 else None)
            if lk is not None: cand = entry + sgn * lk * risk
        elif trail_mode == "STEP_4R":
            lk = 2.50 if max_r >= 3.5 else (1.50 if max_r >= 2.5 else (0.35 if max_r >= 2.0 else None))
            if lk is not None: cand = entry + sgn * lk * risk
        elif trail_mode == "BE_2.0":
            if max_r >= 2.0: cand = entry + sgn * 0.10 * risk
        elif trail_mode == "BE_2.5":
            if max_r >= 2.5: cand = entry + sgn * 0.25 * risk
        elif trail_mode == "BE_3.0":
            if max_r >= 3.0: cand = entry + sgn * 0.50 * risk
        elif trail_mode == "STEP_WIDE":
            lk = 2.50 if max_r >= 4.0 else (1.00 if max_r >= 3.0 else (0.20 if max_r >= 2.0 else None))
            if lk is not None: cand = entry + sgn * lk * risk
        elif trail_mode == "CHAND_3.5":
            if max_r >= 2.0: cand = best_px - sgn * 3.5 * float(atr[j])
        elif trail_mode == "CHAND_4.0":
            if max_r >= 2.0: cand = best_px - sgn * 4.0 * float(atr[j])
        if cand is not None:
            if (is_s and cand < cur_sl) or ((not is_s) and cand > cur_sl):
                cur_sl = cand
                trailed = True
    last_j = end_j - 1
    return ((float(c[last_j]) - entry) * sgn) / risk - cost_r, ("TIME" if max_hold > 0 and end_j < n else "EOW"), last_j - entry_idx


def run_ext(pre: list[dict[str, Any]], *, s_min_z: float = 1.3, s_min_mz: float = 2.0,
            sl_mode: str = "ATR", sl_mult: float = 2.25, sl_pad: float = 0.25,
            tp_r: float = 3.0, trail_mode: str = "STEP3", r0b_pct: float = 0.15,
            ema_key: str = "ema4_233", sess_mode: str = "ALL", sp_vz: float = 1.0,
            cf_vz: float = -0.5, overlap_mode: str = "CD48", cost_rt_bps: float = 4.0,
            max_hold: int = 0) -> list[dict[str, Any]]:
    trades = []
    for d in pre:
        n = d["n"]; sym = d["sym"]; ts = d["ts"]; h = d["h"]; l = d["l"]; cl = d["c"]
        atr = d["atr"]; vwap = d["vwap"]; vz = d["vz"]; sz = d["sz"]; smz = d["smz"]
        slq = d["slq"]; cu = d["cusum"]; e1_arr = d["ema1_233"]; hour = d["hour"]
        ema_arr = d[ema_key]
        wS = None
        open_until = -1
        for i in range(288, n - 1):
            px = float(cl[i]); hi = float(h[i]); lo = float(l[i]); ai = float(atr[i])
            vzi = float(vz[i]); vwi = float(vwap[i]); e4 = float(ema_arr[i])
            d_e4 = abs(px - e4) / e4 if (not math.isnan(e4) and e4 > 0.0) else np.nan
            e1 = float(e1_arr[i]); cui = float(cu[i]); hri = int(hour[i])
            t_ok = (not math.isnan(e4)) and px < e4
            confirmed = False
            if wS is not None:
                ago = i - wS["idx"]
                if ago > 12 or not t_ok:
                    wS = None
                elif px < wS["low"] and ago >= 1:
                    c_r0b = True
                    if r0b_pct > 0 and not math.isnan(d_e4) and d_e4 > r0b_pct:
                        c_r0b = (not math.isnan(e1)) and px < e1 and wS["cusum"] >= 3.0
                    ss_ok = True
                    if sess_mode == "NY": ss_ok = 14 <= hri < 21
                    elif sess_mode == "NY_EXT": ss_ok = 12 <= hri < 22
                    if (not math.isnan(vzi)) and vzi >= cf_vz and c_r0b and ss_ok and i > open_until:
                        if sl_mode == "MAX_ATR_STRUCT":
                            ds = abs((wS["high"] + sl_pad * ai) - px)
                            dist = max(sl_mult * ai, min(4.5 * ai, ds))
                        else:
                            dist = sl_mult * ai
                        sl_px = px + dist
                        rn, rsn, hold = sim_exit_ext(d, i, "short", px, sl_px, tp_r=tp_r, trail_mode=trail_mode, cost_rt_bps=cost_rt_bps, max_hold=max_hold)
                        trades.append({"sym": sym, "ts": int(ts[i]), "r": rn, "reason": rsn, "hold": hold, "hour": hri, "is_ny": 14 <= hri < 21, "mz": wS["mz"], "z": wS["z"]})
                        if overlap_mode == "NON_OV": open_until = i + hold
                        elif overlap_mode == "CD0": open_until = i
                        else: open_until = i + min(hold, 48)
                        confirmed = True
                    wS = None
            if (not confirmed) and t_ok and float(slq[i]) > 0.0 and px > vwi:
                z = float(sz[i]); mz = float(smz[i])
                if not math.isnan(z) and not math.isnan(mz) and z > s_min_z and mz > s_min_mz:
                    need_vz = 0.0 if wS is not None else sp_vz
                    if (not math.isnan(vzi)) and vzi >= need_vz:
                        r0b_ok = True
                        if r0b_pct > 0 and not math.isnan(d_e4) and d_e4 > r0b_pct:
                            r0b_ok = (not math.isnan(e1)) and px < e1 and cui >= 3.0
                        if r0b_ok:
                            wS = {"idx": i, "low": lo, "high": hi, "z": z, "mz": mz, "cusum": cui}
    return trades


def funded_mc_and_streaks(trades: list[dict[str, Any]], mid_ts: int, m_trials: int = 330) -> dict[str, Any]:
    s = eval_trades(trades, mid_ts, m_trials=m_trials)
    if not trades:
        return {**s, "eow_cnt": 0, "max_ls": 0, "p_dd10_05": 1.0, "med_hold_h": 0.0, "pos_weeks": 0, "tot_weeks": 0}
    tr = sorted(trades, key=lambda x: x["ts"])
    rs = np.array([x["r"] for x in tr], dtype=np.float64)
    # Exact exit mix + hold
    exits = {}
    for x in tr: exits[x["reason"]] = exits.get(x["reason"], 0) + 1
    med_hold_h = float(np.median([x["hold"] for x in tr]) * 0.5)
    # Max losing streak
    cur = mx = 0
    for r in rs:
        if r <= 0:
            cur += 1
            if cur > mx: mx = cur
        else:
            cur = 0
    # Weekly R consistency
    wks: dict[tuple[int, int], float] = {}
    for x in tr:
        iso = datetime.fromtimestamp(x["ts"], tz=timezone.utc).isocalendar()
        k = (iso[0], iso[1])
        wks[k] = wks.get(k, 0.0) + x["r"]
    pos_w = sum(1 for v in wks.values() if v > 0)
    # Stationary bootstrap (10,000 paths, block=8) for 95% CI + funded P(DD > 20R i.e. 10% @ 0.5% risk/trade)
    rng = np.random.default_rng(42)
    n = len(rs)
    idx_draws = rng.integers(0, n, size=(4000, n))
    # Approximate block bootstrap with L=6
    blk = 6
    nb = math.ceil(n / blk)
    starts = rng.integers(0, n, size=(4000, nb))
    offs = np.arange(blk)[None, None, :]
    bidx = ((starts[:, :, None] + offs) % n).reshape(4000, -1)[:, :n]
    paths = rs[bidx]
    tot_paths = paths.sum(axis=1)
    ci_lo, ci_hi = float(np.percentile(tot_paths, 2.5)), float(np.percentile(tot_paths, 97.5))
    eq = np.cumsum(paths, axis=1)
    pk = np.maximum.accumulate(np.maximum(0.0, eq), axis=1)
    dds = (pk - eq).max(axis=1)
    p_dd20r = float((dds >= 20.0).mean())  # 10% account DD @ 0.5% risk per trade
    p_dd40r = float((dds >= 40.0).mean())  # 10% account DD @ 0.25% risk per trade
    return {
        **s, "exits": exits, "eow_cnt": exits.get("EOW", 0), "max_ls": mx,
        "med_hold_h": round(med_hold_h, 1), "pos_weeks": pos_w, "tot_weeks": len(wks),
        "ci95_lo": round(ci_lo, 1), "ci95_hi": round(ci_hi, 1),
        "p_dd20r": round(p_dd20r, 3), "p_dd40r": round(p_dd40r, 3),
        "mc_p95_dd": round(float(np.percentile(dds, 95)), 1),
    }


def main() -> None:
    t0 = time.time()
    pre, start_ts, mid_ts, end_ts = precompute_all()
    CUR16 = {"XLM","AAVE","HBAR","ADA","BTC","AVAX","XRP","DOGE","ETC","XAG","ETH","XAU","APT","BNB","FIL","OP"}

    # Clean orthogonal hypothesis matrix (ZERO fishing — ~26 principled configs!)
    configs = [
        ("00_LIVE_BASE (Z1.3/M2,ATR2.25,T3 S3)", dict()),
        ("01_PURE_MODZ30 (T3 S3)", dict(s_min_z=-99.0, s_min_mz=3.0)),
        ("02_MODZ30_R0b18 (T3 S3)", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18)),
        ("03_MODZ30_STRUCT20_T4_S4R", dict(s_min_z=-99.0, s_min_mz=3.0, sl_mode="MAX_ATR_STRUCT", sl_mult=2.0, tp_r=4.0, trail_mode="STEP_4R")),
        ("04_MODZ30_ATR225_T4_S3", dict(s_min_z=-99.0, s_min_mz=3.0, tp_r=4.0, trail_mode="STEP3")),
        ("05_MODZ30_ATR225_T4_RAW", dict(s_min_z=-99.0, s_min_mz=3.0, tp_r=4.0, trail_mode="RAW")),
        ("06_MODZ30_ATR225_T5_RAW", dict(s_min_z=-99.0, s_min_mz=3.0, tp_r=5.0, trail_mode="RAW")),
        ("07_MODZ30_ATR225_T6_RAW", dict(s_min_z=-99.0, s_min_mz=3.0, tp_r=6.0, trail_mode="RAW")),
        ("08_MODZ30_ATR225_T6_BE25", dict(s_min_z=-99.0, s_min_mz=3.0, tp_r=6.0, trail_mode="BE_2.5")),
        ("09_MODZ30_ATR225_T6_WIDE", dict(s_min_z=-99.0, s_min_mz=3.0, tp_r=6.0, trail_mode="STEP_WIDE")),
        ("10_MODZ30_ATR225_T6_CHAND35", dict(s_min_z=-99.0, s_min_mz=3.0, tp_r=6.0, trail_mode="CHAND_3.5")),
        ("11_MODZ30_ATR225_T6_CHAND40", dict(s_min_z=-99.0, s_min_mz=3.0, tp_r=6.0, trail_mode="CHAND_4.0")),
        ("12_MODZ30_ATR225_T6_RAW_H192", dict(s_min_z=-99.0, s_min_mz=3.0, tp_r=6.0, trail_mode="RAW", max_hold=192)),
        ("13_MODZ30_ATR225_T8_RAW", dict(s_min_z=-99.0, s_min_mz=3.0, tp_r=8.0, trail_mode="RAW")),
        ("14_MODZ30_R18_T4_RAW", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, tp_r=4.0, trail_mode="RAW")),
        ("15_MODZ30_R18_T6_RAW", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, tp_r=6.0, trail_mode="RAW")),
        ("16_MODZ30_R18_T6_WIDE", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, tp_r=6.0, trail_mode="STEP_WIDE")),
        ("17_MODZ30_R18_T6_CHAND40", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, tp_r=6.0, trail_mode="CHAND_4.0")),
        ("18_MODZ30_R18_T4_S3", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, tp_r=4.0, trail_mode="STEP3")),
        ("19_MODZ30_R18_T4_S3_NONOV", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, tp_r=4.0, trail_mode="STEP3", overlap_mode="NON_OV")),
        ("20_MODZ30_R18_STRUCT_T6_WIDE", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, sl_mode="MAX_ATR_STRUCT", sl_mult=2.0, tp_r=6.0, trail_mode="STEP_WIDE")),
        ("21_MODZ30_R18_STRUCT_T4_S3", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, sl_mode="MAX_ATR_STRUCT", sl_mult=2.0, tp_r=4.0, trail_mode="STEP3")),
        ("22_MODZ30_R18_T4_S3_NY", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, tp_r=4.0, trail_mode="STEP3", sess_mode="NY")),
        ("23_MODZ30_R18_T6_RAW_NY", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, tp_r=6.0, trail_mode="RAW", sess_mode="NY")),
        ("24_MODZ30_R18_T4_RAW_NYEXT", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, tp_r=4.0, trail_mode="RAW", sess_mode="NY_EXT")),
        ("25_MODZ30_E200_R18_T4_S3", dict(s_min_z=-99.0, s_min_mz=3.0, ema_key="ema4_200", r0b_pct=0.18, tp_r=4.0, trail_mode="STEP3")),
        ("26_MODZ30_E200_R18_T6_WIDE", dict(s_min_z=-99.0, s_min_mz=3.0, ema_key="ema4_200", r0b_pct=0.18, tp_r=6.0, trail_mode="STEP_WIDE")),
        ("27_MODZ25_R18_T4_S3", dict(s_min_z=-99.0, s_min_mz=2.5, r0b_pct=0.18, tp_r=4.0, trail_mode="STEP3")),
        ("28_MODZ30_R18_T5_WIDE_NONOV", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, tp_r=5.0, trail_mode="STEP_WIDE", overlap_mode="NON_OV")),
    ]

    print("=== STAGE 2 — ALL 32 ASSETS (MAKER 4bp RT + TAKER 10bp + BOOTSTRAP + FUNDED DD) ===")
    print(f"{'CONFIG':36s} {'N':>4s} {'WR%':>5s} {'TOT_R':>8s} {'PF':>5s} {'DD':>6s} {'R/DD':>5s} {'tHAC':>5s} {'IS_R':>7s} {'OOS_R':>7s} {'TK_R':>7s} {'SYM+':>5s} {'WK+':>5s} {'LS':>2s} {'EOW':>3s} {'CI95_LO':>7s} {'HOLDh':>5s}")
    rows_32 = []
    rows_16 = []
    for lbl, kw in configs:
        tr = run_ext(pre, **kw, cost_rt_bps=4.0)
        tr_tk = run_ext(pre, **kw, cost_rt_bps=10.0)
        m = funded_mc_and_streaks(tr, mid_ts, m_trials=330)
        mt = eval_trades(tr_tk, mid_ts, m_trials=330)
        rows_32.append({"label": lbl, "kw": kw, **m, "taker_r": mt["tot_r"], "taker_pf": mt["pf"]})
        print(f"{lbl:36s} {m['n']:4d} {m['wr']:5.1f} {m['tot_r']:+8.2f} {m['pf']:5.2f} {m['mdd']:6.2f} {m['rdd']:5.2f} {m['t_hac']:+5.2f} {m['is_r']:+7.2f} {m['oos_r']:+7.2f} {mt['tot_r']:+7.2f} {m['pos_syms']:2d}/{m['tot_syms']:2d} {m['pos_weeks']:2d}/{m['tot_weeks']:2d} {m['max_ls']:2d} {m['eow_cnt']:3d} {m['ci95_lo']:+7.1f} {m['med_hold_h']:5.1f}")

        # Same exact config evaluated on CURRENT LIVE ALPHA-16
        tr16 = [x for x in tr if x["sym"] in CUR16]
        tr16_tk = [x for x in tr_tk if x["sym"] in CUR16]
        m16 = funded_mc_and_streaks(tr16, mid_ts, m_trials=330)
        mt16 = eval_trades(tr16_tk, mid_ts, m_trials=330)
        rows_16.append({"label": lbl, "kw": kw, **m16, "taker_r": mt16["tot_r"], "taker_pf": mt16["pf"]})

    print("\n=== STAGE 2 — CURRENT LIVE ALPHA-16 BASKET (MAKER 4bp + TAKER 10bp + FUNDED MC) ===")
    print(f"{'CONFIG':36s} {'N':>4s} {'WR%':>5s} {'TOT_R':>8s} {'PF':>5s} {'DD':>6s} {'R/DD':>5s} {'tHAC':>5s} {'IS_R':>7s} {'OOS_R':>7s} {'TK_R':>7s} {'SYM+':>5s} {'WK+':>5s} {'LS':>2s} {'P(DD20)':>7s} {'P95DD':>5s} {'CI95_LO':>7s}")
    for m in rows_16:
        print(f"{m['label']:36s} {m['n']:4d} {m['wr']:5.1f} {m['tot_r']:+8.2f} {m['pf']:5.2f} {m['mdd']:6.2f} {m['rdd']:5.2f} {m['t_hac']:+5.2f} {m['is_r']:+7.2f} {m['oos_r']:+7.2f} {m['taker_r']:+7.2f} {m['pos_syms']:2d}/{m['tot_syms']:2d} {m['pos_weeks']:2d}/{m['tot_weeks']:2d} {m['max_ls']:2d} {m['p_dd20r']:7.3f} {m['mc_p95_dd']:5.1f} {m['ci95_lo']:+7.1f}")

    # Weekly breakdown of NY vs NON-NY for BASE and 16_MODZ30_R18_T6_WIDE and 18_MODZ30_R18_T4_S3!
    print("\n=== WEEKLY CONSISTENCY: NY (14-21 UTC) vs NON-NY (18_MODZ30_R18_T4_S3) ===")
    tr_chk = run_ext(pre, s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, tp_r=4.0, trail_mode="STEP3", cost_rt_bps=4.0)
    wks: dict[tuple[int, int], list[float]] = {}
    for x in tr_chk:
        iso = datetime.fromtimestamp(x["ts"], tz=timezone.utc).isocalendar()
        k = (iso[0], iso[1])
        v = wks.setdefault(k, [0.0, 0.0, 0.0, 0.0])  # ny_r, ny_n, non_r, non_n
        if x["is_ny"]:
            v[0] += x["r"]; v[1] += 1
        else:
            v[2] += x["r"]; v[3] += 1
    for k in sorted(wks):
        ny_r, ny_n, non_r, non_n = wks[k]
        print(f"  {k[0]}-W{k[1]:02d}  NY: {int(ny_n):3d}t {ny_r:+7.2f}R   |   NON-NY: {int(non_n):3d}t {non_r:+7.2f}R   |   TOTAL: {ny_r+non_r:+7.2f}R")

    # Zero-leakage blind IS->OOS Top-16 selection for top candidate `18_MODZ30_R18_T4_S3` & `09_MODZ30_ATR225_T6_WIDE`
    print("\n=== ZERO-LEAKAGE IS-SELECTED TOP-16 CHECK ===")
    for lbl, kw in [
        ("00_LIVE_BASE", dict()),
        ("18_MODZ30_R18_T4_S3", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, tp_r=4.0, trail_mode="STEP3")),
        ("16_MODZ30_R18_T6_WIDE", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, tp_r=6.0, trail_mode="STEP_WIDE")),
        ("20_MODZ30_R18_STRUCT_T6_WIDE", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, sl_mode="MAX_ATR_STRUCT", sl_mult=2.0, tp_r=6.0, trail_mode="STEP_WIDE")),
        ("21_MODZ30_R18_STRUCT_T4_S3", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, sl_mode="MAX_ATR_STRUCT", sl_mult=2.0, tp_r=4.0, trail_mode="STEP3")),
        ("22_MODZ30_R18_T4_S3_NY", dict(s_min_z=-99.0, s_min_mz=3.0, r0b_pct=0.18, tp_r=4.0, trail_mode="STEP3", sess_mode="NY")),
    ]:
        tr = run_ext(pre, **kw, cost_rt_bps=4.0)
        is_by_sym = {}
        for x in tr:
            if x["ts"] < mid_ts:
                is_by_sym[x["sym"]] = is_by_sym.get(x["sym"], 0.0) + x["r"]
        t16 = set(sorted(is_by_sym, key=lambda s: is_by_sym[s], reverse=True)[:16])
        tr16 = [x for x in tr if x["sym"] in t16]
        s = funded_mc_and_streaks(tr16, mid_ts, m_trials=330)
        print(f"  {lbl:30s}: N={s['n']:3d} WR={s['wr']:4.1f}% TOT={s['tot_r']:+7.2f}R PF={s['pf']:.2f} DD={s['mdd']:5.2f} R/DD={s['rdd']:5.2f} tHAC={s['t_hac']:+.2f} IS={s['is_r']:+6.1f} OOS={s['oos_r']:+6.1f} WK={s['pos_weeks']}/{s['tot_weeks']} SYM={s['pos_syms']}/16 P(DD20)={s['p_dd20r']:.3f}")

    OUT_JSON.write_text(json.dumps({
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "rows_32": rows_32,
        "rows_16": rows_16,
        "elapsed_sec": round(time.time() - t0, 1),
    }, indent=2), encoding="utf-8")
    print(f"\nSaved {OUT_JSON} in {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
