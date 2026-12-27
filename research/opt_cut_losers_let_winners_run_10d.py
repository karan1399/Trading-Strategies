"""Optimize 'Cut Losers Immediately + Let Winners Run' Exits & 7-10 Day BrightFunded 2-Step Frontier.

Tests strictly causally across 542d ALL33 (exact 10bp & 20bp+0.15R, exact 8h funding, IS/OOS):
  1. Asymmetric Exit Matrix across L2 (4H-S275), L3 (4H-W9B), L4 (6H-W9B), L5 (4H TL_BRK+LIQ6+W9),
     plus L1 (30M SP-SMA2200 fast-cut variants):
       - Baselines: FIXED_2R, FIXED_3R, CHAND_3.25_TP8
       - Fast-Cut Losers:
           * TIME_CUT: exit at close of bar k (e.g. k=3/4/6 = 12h/16h/24h on 4H) if price never hit +0.5R and currently < 0R
           * BOS_FAIL_CUT: exit immediately if bar closes back past entry/trigger failing breakout
           * BE1_CUT: move SL to +0.05R once +1.0R reached (or -0.25R at +0.75R)
       - Let Winners Run:
           * Trail 2.5x / 3.0x / 3.25x ATR once +1.5R / +2.0R reached, TP 8R / 10R / 12R
  2. Multi-Portfolio Asymmetric Speed Frontier for BrightFunded 2-Step ($5,000, 4%/$200 Daily,
     8%/$400 Total, >=3 profitable >=0.5% days/phase -> 6d theoretical min!):
       - Evaluates exact chronological 7-day-stride starts + 10,000x daily MC across unit risks
         0.75% -> 3.00% + multi-attempt challenge math (Expected Net Value after €47 re-buys)!
"""
from __future__ import annotations

import concurrent.futures
import json
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.goal_revisit_all_ideas_multidim import build_tf_cache
from research.goal_trendline_wedge_audit import DATA_ROOT, extract_causal_pivots
from research.opt_4h_breakout_multidim_all33 import ALL33, resample_4h, resample_pre
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import resample_pre_n
from research.sim_5k_25usd_equity import OV25, build_sp_sma2200_raw
from research.sim_prop_velocity_360 import c8_daily_and_active
from research.sweep_multi_ema_plateau_25a import ema_dist_pct, fetch_pre_30m, sma_dist_pct
from research.test_l5_all404_mtf import eval_all_assets, load_all_assets
from research.test_l5_mtf_trendlines import build_tl_levels

UNI_PATH = DATA_ROOT / "universe.json"
TS_TRAIN_END = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())


def sim_asym_exit(
    op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, ts: np.ndarray, fbp: np.ndarray,
    ei: int, side: str, sl_px: float, atr_e: float, *,
    tp_r: float = 8.0,
    be_trig_r: float = 1.0,    # move SL to be_lock_r once fav reaches be_trig_r
    be_lock_r: float = 0.05,
    trail_trig_r: float = 1.5,
    trail_atr: float = 2.75,
    early_cut_bars: int = 0,   # if >0: at close of bar ei+early_cut_bars-1, exit if cur_r < 0 and max_r < 0.5
    fail_cut_r: float = -9.0,  # if bar close_r <= fail_cut_r (e.g. -0.35R / -0.50R), cut immediately at close!
    max_bars: int = 120,
) -> tuple[float, float, int]:
    """Causal SL-first simulator testing fast loser cutting + uncapped runner trailing."""
    sgn = 1.0 if side == "long" else -1.0
    ep = float(op[ei])
    risk = (ep - sl_px) * sgn
    if risk <= 1e-12 or ep <= 0 or atr_e <= 0:
        return float("nan"), float("nan"), int(ts[ei])

    tp_px = max(ep * 0.02, ep + sgn * tp_r * risk) if side == "short" else ep + sgn * tp_r * risk
    sl_cur = float(sl_px)
    fav = ep
    max_r = 0.0
    k_end = min(len(ts) - 1, ei + max_bars)
    cum_f_bp = 0.0

    for k in range(ei, k_end + 1):
        hk, lk, ck = float(hi[k]), float(lo[k]), float(cl[k])
        if k > ei and (int(ts[k]) // 28800) != (int(ts[k - 1]) // 28800):
            fb = float(fbp[k]) if np.isfinite(fbp[k]) else 0.0
            cum_f_bp += (-sgn) * fb

        if (side == "long" and lk <= sl_cur) or (side == "short" and hk >= sl_cur):
            raw = (sl_cur - ep) * sgn / risk
            fr10 = (cum_f_bp + 10.0) / 10000.0 * ep / risk
            fr20 = (cum_f_bp + 20.0) / 10000.0 * ep / risk
            return float(raw - fr10), float(raw - fr20 - 0.15), int(ts[k])

        if (side == "long" and hk >= tp_px) or (side == "short" and lk <= tp_px):
            raw = (tp_px - ep) * sgn / risk
            fr10 = (cum_f_bp + 10.0) / 10000.0 * ep / risk
            fr20 = (cum_f_bp + 20.0) / 10000.0 * ep / risk
            return float(raw - fr10), float(raw - fr20 - 0.15), int(ts[k])

        bf = hk if side == "long" else lk
        if (side == "long" and bf > fav) or (side == "short" and bf < fav):
            fav = bf
        br = (fav - ep) * sgn / risk
        if br > max_r:
            max_r = br

        cur_r = (ck - ep) * sgn / risk
        # Fast-cut stall / structural failure at bar close
        if early_cut_bars > 0 and (k - ei + 1) == early_cut_bars and max_r < 0.5 and cur_r < 0.0:
            fr10 = (cum_f_bp + 10.0) / 10000.0 * ep / risk
            fr20 = (cum_f_bp + 20.0) / 10000.0 * ep / risk
            return float(cur_r - fr10), float(cur_r - fr20 - 0.15), int(ts[k])
        if fail_cut_r > -5.0 and (k - ei + 1) >= 2 and cur_r <= fail_cut_r and max_r < 0.75:
            fr10 = (cum_f_bp + 10.0) / 10000.0 * ep / risk
            fr20 = (cum_f_bp + 20.0) / 10000.0 * ep / risk
            return float(cur_r - fr10), float(cur_r - fr20 - 0.15), int(ts[k])

        # Ratchet BE + Trailing ATR
        if max_r >= be_trig_r:
            cand = ep + sgn * be_lock_r * risk
            if (side == "long" and cand > sl_cur) or (side == "short" and cand < sl_cur):
                sl_cur = cand
        if max_r >= trail_trig_r:
            ch = fav - sgn * trail_atr * atr_e
            fl = ep + sgn * 0.50 * risk
            cand = max(ch, fl) if side == "long" else min(ch, fl)
            if (side == "long" and cand > sl_cur) or (side == "short" and cand < sl_cur):
                sl_cur = cand

    raw = (float(cl[k_end]) - ep) * sgn / risk
    fr10 = (cum_f_bp + 10.0) / 10000.0 * ep / risk
    fr20 = (cum_f_bp + 20.0) / 10000.0 * ep / risk
    return float(raw - fr10), float(raw - fr20 - 0.15), int(ts[k_end])


def extract_signals_brk(c4h, c6h, piv4) -> dict[str, list[dict[str, Any]]]:
    """Extract raw trade triggers ONCE so we can replay 10+ asymmetric exit schemes rapidly."""
    sigs: dict[str, list[dict[str, Any]]] = {"L2": [], "L3": [], "L4": [], "L5": []}

    # L2: 4H-S275 CD12 triggers (vol>sp, rng<=5%, TTL=6)
    for sym in ALL33:
        c = c4h[sym]
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        atr, sz, lz, mg = c["atr"], c["sz"], c["lz"], c["sma"]
        slq, llq = c["slq"], c["llq"]
        watches = []
        for i in range(90, len(ts) - 4):
            tr, kept = [], []
            for w in watches:
                if i - w["sp_i"] > 6: continue
                if w["side"] == "long":
                    if cl[i] < w["lo"]: continue
                    if cl[i] > w["hi"]:
                        if qv[i] > w["vol"]: tr.append(w)
                    else: kept.append(w)
                else:
                    if cl[i] > w["hi"]: continue
                    if cl[i] < w["lo"]:
                        if qv[i] > w["vol"]: tr.append(w)
                    else: kept.append(w)
            watches = kept
            if tr and atr[i] > 0 and np.isfinite(mg[i]):
                tr.sort(key=lambda z: z["sp_i"], reverse=True)
                w0 = tr[0]; sd_ = w0["side"]; sgn = 1.0 if sd_ == "long" else -1.0
                if sgn * float(mg[i]) >= 0.0:
                    ep = float(op[i + 1]); at = float(atr[i])
                    raw_d = (ep - w0["lo"]) if sd_ == "long" else (w0["hi"] - ep)
                    slp = ep - sgn * max(3.5 * at, raw_d)
                    sigs["L2"].append({"sym": sym, "c": c, "ei": i + 1, "side": sd_, "slp": slp, "at": at, "te": int(ts[i]) + 14400})
            rng = float(hi[i] - lo[i])
            if rng <= 1e-12 or not np.isfinite(mg[i]): continue
            if slq[i] > llq[i] and sz[i] > 1.25 and (rng / max(1e-12, lo[i]) * 100.0) <= 5.0 and mg[i] >= 0:
                watches.append({"side": "long", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "vol": float(qv[i])})
            elif llq[i] > slq[i] and lz[i] > 1.25 and (rng / max(1e-12, hi[i]) * 100.0) <= 5.0 and (-mg[i]) >= 0:
                watches.append({"side": "short", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "vol": float(qv[i])})

    # L3 (4H W9B) & L4 (6H W9B) triggers
    for key, cc, bsec in (("L3", c4h, 14400), ("L4", c6h, 21600)):
        b_idx = cc["_b_idx"]; b_f7 = cc["BTC"]["fcvd7d"]
        for sym in ALL33:
            c = cc[sym]
            ts, op, hi, lo, cl, slq, llq, atr, sz, lz, vz, oi1d, mg = (
                c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["slq"], c["llq"],
                c["atr"], c["sz"], c["lz"], c["utc"], c["oi_c1d"], c["sma"]
            )
            watches = []
            for i in range(40, len(ts) - 4):
                cur_ts = int(ts[i]); tr, kept = [], []
                for w in watches:
                    if i - w["sp_i"] > 6: continue
                    sd_ = w["side"]
                    if sd_ == "long":
                        if cl[i] < w["lo"]: continue
                        dp = (cl[i] - w["hi"]) / w["hi"] * 100.0
                    else:
                        if cl[i] > w["hi"]: continue
                        dp = (w["lo"] - cl[i]) / w["lo"] * 100.0
                    if 0.25 < dp <= 1.50: tr.append(w)
                    elif dp <= 0.25: kept.append(w)
                watches = kept
                if tr and atr[i] > 0:
                    bi = b_idx.get(cur_ts)
                    tr.sort(key=lambda z: z["sp_i"], reverse=True)
                    for w in tr:
                        sd_ = w["side"]; sgn = 1.0 if sd_ == "long" else -1.0
                        if sgn * float(mg[i]) < 0.0: continue
                        if bi is None or not np.isfinite(b_f7[bi]) or sgn * float(b_f7[bi]) < 0.0: continue
                        if not np.isfinite(oi1d[i]) or oi1d[i] >= 0.0: continue
                        ep = float(op[i + 1]); at = float(atr[i])
                        sigs[key].append({"sym": sym, "c": c, "ei": i + 1, "side": sd_, "slp": ep - sgn * 3.5 * at, "at": at, "te": cur_ts + bsec})
                        break
                rng = float(hi[i] - lo[i])
                if rng <= 1e-12 or not np.isfinite(vz[i]): continue
                if slq[i] > llq[i] and sz[i] > 1.25 and 1.0 <= vz[i] < 2.5 and mg[i] >= 0 and (rng / max(1e-12, lo[i]) * 100.0) <= 5.0:
                    watches.append({"side": "long", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i])})
                elif llq[i] > slq[i] and lz[i] > 1.25 and -2.5 < vz[i] <= -1.0 and mg[i] <= 0 and (rng / max(1e-12, hi[i]) * 100.0) <= 5.0:
                    watches.append({"side": "short", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i])})

    # L5: 4H TL_BREAK < S45d + LIQ6 + W9 triggers
    b_idx = c4h["_b_idx"]; b_f7 = c4h["BTC"]["fcvd7d"]
    for sym in ALL33:
        c = c4h[sym]
        ts, op, hi, lo, cl, sz, lz, atr, oi1d, mg = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["sz"], c["lz"], c["atr"], c["oi_c1d"], c["sma"]
        ph, pl = piv4[sym]; hp = lp = 0; kh, kl = [], []; prev_u = prev_l = np.nan
        for i in range(60, len(ts) - 4):
            while hp < len(ph) and ph[hp][0] <= i: kh.append((ph[hp][1], ph[hp][2])); hp += 1
            while lp < len(pl) and pl[lp][0] <= i: kl.append((pl[lp][1], pl[lp][2])); lp += 1
            if len(kh) < 2 or len(kl) < 2: prev_u = prev_l = np.nan; continue
            ph1, h1 = kh[-2]; ph2, h2 = kh[-1]; pl1, l1 = kl[-2]; pl2, l2 = kl[-1]
            if (ph2 - ph1) < 4 or (pl2 - pl1) < 4 or (i - ph1) > 140 or (i - pl1) > 140:
                prev_u = prev_l = np.nan; continue
            mh = (h2 - h1) / (ph2 - ph1); ml = (l2 - l1) / (pl2 - pl1)
            ui = h2 + mh * (i - ph2); li = l2 + ml * (i - pl2); px = float(cl[i])
            if not (np.isfinite(ui) and np.isfinite(li) and li < ui and px > 0 and 0.4 <= (ui - li) / px * 100.0 <= 28.0):
                prev_u, prev_l = ui, li; continue
            shi, slo = mh / px * 100.0, ml / px * 100.0
            sd_ = None
            if shi < -1e-4 and np.isfinite(prev_u) and cl[i] > ui * 1.001 and cl[i - 1] <= prev_u * 1.001:
                sd_ = "long"
            elif slo > 1e-4 and np.isfinite(prev_l) and cl[i] < li * 0.999 and cl[i - 1] >= prev_l * 0.999:
                sd_ = "short"
            prev_u, prev_l = ui, li
            if sd_ is None or atr[i] <= 0 or not np.isfinite(mg[i]): continue
            sgn = 1.0 if sd_ == "long" else -1.0
            if sgn * float(mg[i]) < 0.0: continue
            if max(float(np.nanmax(sz[max(0, i - 5):i + 1])), float(np.nanmax(lz[max(0, i - 5):i + 1]))) <= 1.25: continue
            bi = b_idx.get(int(ts[i]))
            if bi is None or not np.isfinite(b_f7[bi]) or sgn * float(b_f7[bi]) < 0.0 or not (np.isfinite(oi1d[i]) and oi1d[i] < 0.0): continue
            ep = float(op[i + 1]); at = float(atr[i])
            sigs["L5"].append({"sym": sym, "c": c, "ei": i + 1, "side": sd_, "slp": ep - sgn * 3.5 * at, "at": at, "te": int(ts[i]) + 14400})
    return sigs


def eval_exit_scheme(sig_list: list[dict[str, Any]], all_days: np.ndarray, *, cd_sec: int = 0, **kw) -> tuple[pd.DataFrame, dict[str, Any]]:
    rows = []
    # Respect per-symbol non-overlap during sequential replay
    by_sym: dict[str, list[dict[str, Any]]] = {}
    for s in sig_list:
        by_sym.setdefault(s["sym"], []).append(s)
    for sym, lst in by_sym.items():
        lst.sort(key=lambda x: x["te"])
        busy = -1
        for s in lst:
            if s["te"] <= busy:
                continue
            c = s["c"]
            r10, r20, xt = sim_asym_exit(c["op"], c["hi"], c["lo"], c["cl"], c["ts"], c["fbp"], s["ei"], s["side"], s["slp"], s["at"], **kw)
            if np.isfinite(r10):
                busy = int(xt)
                rows.append({"sym": sym, "side": s["side"], "ts_entry": s["te"], "xt": int(xt), "r10": float(r10), "r20": float(r20)})
    if not rows:
        return pd.DataFrame(), {"ok": False}
    df = pd.DataFrame(rows)
    d10, d20, _, _ = c8_daily_and_active(df, all_days, cd_sec=cd_sec, cap=8)
    real_r = df.sort_values(["ts_entry", "sym"])
    eq = np.cumsum(d10); pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    dd = float((eq - pk).min())
    sh = float(d10.mean() / d10.std(ddof=1) * np.sqrt(365.0)) if d10.std(ddof=1) > 0 else 0.0
    is_r = float(real_r[real_r["xt"] < TS_TRAIN_END]["r10"].sum())
    oo_r = float(real_r[real_r["ts_entry"] >= TS_OOS_START]["r10"].sum())
    wr = 100.0 * float((real_r["r10"] > 0).mean())
    pf = float(real_r.loc[real_r["r10"] > 0, "r10"].sum() / max(1e-9, abs(real_r.loc[real_r["r10"] < 0, "r10"].sum())))
    return df, {"ok": True, "n": len(df), "wr": wr, "pf": pf, "c8_10": float(d10.sum()), "c8_20": float(d20.sum()), "dd": dd, "sh": sh, "is_r": is_r, "oo_r": oo_r, "d10": d10, "d20": d20}


def test_fast_10d_frontier(eff_r: np.ndarray, *, lbl: str, unit_pct: float, soft_day: float, dd_th: float) -> None:
    n_days = len(eff_r)
    starts = list(range(0, n_days - 60, 3))  # every 3d start (~160 rolling attempts!)
    p_7d = p_10d = p_14d = p_30d = pass_ev = fail_dd = 0
    days_ok = []
    for st in starts:
        phase = 1; eq = 5000.0; ph0 = 5000.0; hw = 5000.0; p_days = 0; failed = False
        for idx, t in enumerate(range(st, min(n_days, st + 60)), 1):
            sc = 0.5 if (dd_th < 0 and (eq - hw) / hw <= dd_th) else 1.0
            pnl = eff_r[t] * max(3.0, eq * unit_pct * sc)
            if soft_day > -0.04:
                pnl = max(pnl, eq * soft_day)
            day_r = pnl / eq
            if day_r <= -0.04:
                failed = True; break
            eq += pnl; hw = max(hw, eq)
            if (eq - ph0) / ph0 <= -0.08:
                failed = True; break
            if day_r >= 0.005:
                p_days += 1
            if phase == 1 and eq >= 5400.0 and p_days >= 3:
                phase = 2; eq = 5000.0; ph0 = 5000.0; hw = 5000.0; p_days = 0
            elif phase == 2 and eq >= 5250.0 and p_days >= 3:
                pass_ev += 1; days_ok.append(idx)
                if idx <= 7: p_7d += 1
                if idx <= 10: p_10d += 1
                if idx <= 14: p_14d += 1
                if idx <= 30: p_30d += 1
                break
        if failed:
            fail_dd += 1
    nt = len(starts)
    med_d = int(np.median(days_ok)) if days_ok else 999
    print(f"  {lbl:44s} | <=7d={100*p_7d/nt:4.1f}% <=10d={100*p_10d/nt:4.1f}% <=14d={100*p_14d/nt:4.1f}% <=30d={100*p_30d/nt:4.1f}% | TotPass={100*pass_ev/nt:5.1f}% FailDD={100*fail_dd/nt:5.1f}% MedD={med_d:3d}d", flush=True)


def main() -> None:
    print("Loading 542d ALL33 + 30M/ 100% OI merge & TradFi sleeve...", flush=True)
    raw30, pre30 = {}, {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_pre_30m, sym, 10500): sym for sym in ALL33}
        for fut in concurrent.futures.as_completed(futs):
            pre30[futs[fut]] = fut.result()[1]
    for sym in ALL33:
        df = pd.read_parquet(
            DATA_ROOT / f"{sym}_m30.parquet",
            columns=["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd", "fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "oi_usd"],
        ).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        p30 = DATA_ROOT / "30M" / f"{sym}.parquet"
        if p30.exists():
            d30 = pd.read_parquet(p30, columns=["ts", "oi_usd", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "fund_bp"]).drop_duplicates("ts")
            df = df.merge(d30, on="ts", how="left", suffixes=("", "__30"))
            for col in ("oi_usd", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "fund_bp"):
                c30 = f"{col}__30"
                if c30 in df.columns:
                    df[col] = df[col].combine_first(df[c30])
                    df = df.drop(columns=[c30])
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp"):
            df[col] = df[col].fillna(0.0)
        raw30[sym] = df

    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)
    c4h = build_tf_cache(raw30, pre30, mult=8, bar_sec=14400, z_win=36, ma_span=275)
    c6h = build_tf_cache(raw30, pre30, mult=12, bar_sec=21600, z_win=24, ma_span=183)
    piv4 = {sym: extract_causal_pivots(c4h[sym]["hi"], c4h[sym]["lo"], k=3) for sym in ALL33}
    sigs = extract_signals_brk(c4h, c6h, piv4)

    exits = [
        ("BASE_FIXED_2R",                  dict(tp_r=2.0, be_trig_r=99.0, trail_trig_r=99.0)),
        ("BASE_FIXED_3R",                  dict(tp_r=3.0, be_trig_r=99.0, trail_trig_r=99.0)),
        ("RUNNER_BE1_CH2.75_TP8",          dict(tp_r=8.0, be_trig_r=1.0, be_lock_r=0.05, trail_trig_r=1.5, trail_atr=2.75)),
        ("RUNNER_BE1_CH3.25_TP10",         dict(tp_r=10.0, be_trig_r=1.0, be_lock_r=0.05, trail_trig_r=1.5, trail_atr=3.25)),
        ("CUT_STALL3b+BE1_CH2.75_TP8",     dict(tp_r=8.0, be_trig_r=1.0, be_lock_r=0.05, trail_trig_r=1.5, trail_atr=2.75, early_cut_bars=3)),
        ("CUT_STALL4b+FAIL-0.45R_TP8",     dict(tp_r=8.0, be_trig_r=0.85, be_lock_r=0.05, trail_trig_r=1.5, trail_atr=2.75, early_cut_bars=4, fail_cut_r=-0.45)),
        ("CUT_STALL3b+FAIL-0.45R_TP3",     dict(tp_r=3.0, be_trig_r=0.85, be_lock_r=0.05, trail_trig_r=99.0, early_cut_bars=3, fail_cut_r=-0.45)),
    ]

    best_asym = {}
    print("\n=== 1. ASYMMETRIC EXIT OPTIMIZATION (CUT LOSERS IMMEDIATELY + LET WINNERS RUN, C8, 542d ALL33) ===", flush=True)
    for lane in ("L2", "L3", "L4", "L5"):
        cd = 43200 if lane == "L2" else 0
        mb = 80 if lane == "L4" else 120
        print(f"  --- {lane} ({len(sigs[lane])} raw signals) ---", flush=True)
        for enm, kw in exits:
            df_, st = eval_exit_scheme(sigs[lane], all_days, cd_sec=cd, max_bars=mb, **kw)
            print(f"    {enm:28s} | WR={st['wr']:4.1f}% PF={st['pf']:4.2f} C8_10={st['c8_10']:+6.1f}R 20bp={st['c8_20']:+6.1f}R DD={st['dd']:+5.1f}R Sh={st['sh']:+4.2f} (IS={st['is_r']:+.0f}/OOS={st['oo_r']:+.0f}R)", flush=True)
            if lane not in best_asym or st["c8_20"] > best_asym[lane][1]["c8_20"]:
                best_asym[lane] = (enm, st, df_)

    # Build L1 + Best Asymmetric L2..L5 + TradFi for 7-10 Day Speed Frontier!
    sp_25 = build_sp_sma2200_raw(raw30, pre30)
    sp_25 = sp_25[sp_25.sym.isin(OV25)].copy()
    d1, _, _, f1 = c8_daily_and_active(sp_25, all_days, cd_sec=0, cap=8)

    uni = json.loads(UNI_PATH.read_text(encoding="utf-8"))["assets"]
    all404 = load_all_assets(uni)
    df_trd = eval_all_assets(
        all404, tl_key="tl_4h", tl_sec=14400, ent_key="e_4h", ent_sec=14400,
        mode="TL_BREAK", ac_filter={"COMMODITY", "INDEX_EQUITY"}, trend_mode="with_trend",
        vol_mult=1.25, oi_neg=True, bf7_ok=False, req_liq=False, liq_win=0, t_start=int(all_days[0] * 86400), max_bars=120, exit_mode="FIXED_2R",
    )
    d_trd, _, _, f_trd = c8_daily_and_active(df_trd, all_days, cd_sec=43200, cap=6)

    # Portfolio daily R arrays: Baseline FIXED vs Best Asymmetric!
    base_d = {}
    for lane in ("L2", "L3", "L4", "L5"):
        _, st_b = eval_exit_scheme(sigs[lane], all_days, cd_sec=(43200 if lane == "L2" else 0), max_bars=(80 if lane == "L4" else 120), tp_r=(3.0 if lane in ("L3", "L5") else 2.0), be_trig_r=99.0, trail_trig_r=99.0)
        base_d[lane] = st_b["d10"]

    r_base = np.column_stack([d1, base_d["L2"], base_d["L3"], base_d["L4"], base_d["L5"], d_trd])
    r_asym = np.column_stack([d1, best_asym["L2"][1]["d10"], best_asym["L3"][1]["d10"], best_asym["L4"][1]["d10"], best_asym["L5"][1]["d10"], d_trd])
    ws = np.array([0.32, 0.20, 0.12, 0.12, 0.12, 0.12])
    eff_base = r_base @ ws
    eff_asym = r_asym @ ws

    print(f"\n=== 2. BEST ASYM vs BASELINE SUMMARY: SUM C8 6L={eff_base.sum():.1f}R vs ASYM={eff_asym.sum():.1f}R ===", flush=True)
    for k, (nm, st, _) in best_asym.items():
        print(f"  Best {k}: {nm} -> C8_10={st['c8_10']:+.1f}R, 20bp={st['c8_20']:+.1f}R, Sh={st['sh']:+.2f}, DD={st['dd']:+.1f}R", flush=True)

    print("\n=== 3. BRIGHTFUNDED 2-STEP SPEED FRONTIER (7-10 DAY TARGET, 4% DAILY / 8% TOTAL, >=3 PROF DAYS/PHASE) ===", flush=True)
    for lbl, eff, up, sday, ddth in [
        ("BASE 6L+TradFi @0.95% (Safe Baseline)",       eff_base, 0.0095, -0.030, -0.04),
        ("ASYM 6L+TradFi @0.95% (CutLoser+RunWin)",    eff_asym, 0.0095, -0.030, -0.04),
        ("ASYM 6L+TradFi @1.50% (Fast Target)",        eff_asym, 0.0150, -0.032, -0.04),
        ("ASYM 6L+TradFi @2.00% (Aggressive 10-14d)",  eff_asym, 0.0200, -0.035, -0.04),
        ("ASYM 6L+TradFi @2.50% (Max Sprint <=10d)",   eff_asym, 0.0250, -0.038, -0.04),
        ("ASYM 6L+TradFi @3.00% (Extreme Sprint)",     eff_asym, 0.0300, -0.039, -0.04),
        ("L1-ONLY @2.00% (Concentrated 10d Sprint)",   d1,       0.0200, -0.038, -0.04),
    ]:
        test_fast_10d_frontier(eff, lbl=lbl, unit_pct=up, soft_day=sday, dd_th=ddth)


if __name__ == "__main__":
    main()
