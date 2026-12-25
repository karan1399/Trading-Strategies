"""Deep 90-Day 48-Asset SL-Hit Autopsy & Causal SL-Avoidance Experiment Suite for :3058.

Reuses the exact live Champion C simulator (`research/optimize_3058_heatmap.py` parity):
  ModZ>3.0, Wick>=VWAP+1.1s, Close>VWAP, SpkVolZ>=1.0 (0.0 rearm), CfmVolZ>=-0.5,
  R0b<=0.18 (else <1H E233 & CUSUM>=3.0), SL clamp [2.0,4.5]*ATR, TP=6.0R,
  CHAND(3.25ATR, start=2.0R, floor=0.35R, step=0.15R), fee=4bp RT.
"""
from __future__ import annotations

import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.fib360_edge_study import load_all, OIFR_DIR  # noqa: E402
from research.optimize_3058_heatmap import prep_fast  # noqa: E402

OUT_JSON = OIFR_DIR / "sl_avoidance_audit.json"


def build_btc_lookup(fast: list[dict[str, Any]]) -> dict[int, tuple[float, float, float]]:
    """Map bar ts -> (btc_ret_30m_pct, btc_ret_2h_pct, btc_smz)."""
    btc = next((a for a in fast if a["s"] == "BTC"), None)
    if not btc:
        return {}
    out: dict[int, tuple[float, float, float]] = {}
    ts, cl, smz = btc["ts"], btc["cl"], btc["smz"]
    for i in range(len(ts)):
        r30 = ((cl[i] / cl[i - 1]) - 1.0) * 100.0 if i >= 1 and cl[i - 1] > 0 else 0.0
        r2h = ((cl[i] / cl[i - 4]) - 1.0) * 100.0 if i >= 4 and cl[i - 4] > 0 else 0.0
        mz = float(smz[i]) if btc["smz_ok"][i] else 0.0
        out[int(ts[i])] = (r30, r2h, mz)
    return out


def run_sim(
    fast: list[dict[str, Any]],
    btc_map: dict[int, tuple[float, float, float]],
    *,
    fee_bps: float = 4.0,
    # Exit / protection knobs
    be_rules: tuple[tuple[float, float], ...] = (),  # e.g. ((1.0, 0.05),) or ((1.0, -0.5), (1.5, 0.05))
    ch_start: float = 2.0,
    ch_mult: float = 3.25,
    ch_floor: float = 0.35,
    ch_step: float = 0.15,
    part_r: float = 0.0,       # e.g. 1.5 -> take part_frac at 1.5R and lock BE/part_lock
    part_frac: float = 0.5,
    part_lock_r: float = 0.05,
    time_stop_bars: int = 0,   # exit at close if bars_held >= K and mxr < ts_max_r (or pnl < 0 if ts_only_red)
    ts_max_r: float = 0.5,
    ts_only_red: bool = False,
    sl_pad_atr: float = 0.25,
    sl_min: float = 2.0,
    sl_max: float = 4.5,
    # Entry / pullback limit knobs
    limit_pb_r: float = 0.0,   # >0 -> wait up to limit_ttl bars for high >= close + limit_pb_r * sd
    limit_ttl: int = 6,
    # Entry filters
    max_watch_bars: int = 12,
    min_fr_z: float | None = None,
    max_d_e4: float | None = None,
    max_sl_atr: float | None = None,
    max_cfm_body_atr: float | None = None,
    max_btc_r30: float | None = None,
    max_btc_r2h: float | None = None,
    max_btc_smz: float | None = None,
    min_cfm_close_pos: float | None = None,  # (hi-cl)/(hi-lo) >= x (lower close)
    # Cooldown / portfolio burst controls
    sym_sl_cd_bars: int = 0,
    max_per_bar: int = 0,
    max_open: int = 0,
    sqz_pause_n: int = 0,      # pause all new entries for sqz_pause_bars if >= sqz_pause_n SLs in last 4 bars (2h)
    sqz_pause_bars: int = 0,
    capture_feats: bool = False,
) -> list[dict[str, Any]]:
    """Causal, synchronized bar-by-bar 48-asset Champion C simulator (supports portfolio burst caps & cooldowns)."""
    fee_f = fee_bps / 10000.0
    # Build unified sorted timeline of bar timestamps
    all_ts = sorted({int(t) for a in fast for t in a["ts"][288:]})
    # Pre-index each asset's ts -> bar idx
    a_idx = [{int(t): i for i, t in enumerate(a["ts"])} for a in fast]
    na = len(fast)
    watches: list[tuple[int, float, float, float, float, float] | None] = [None] * na  # (wi, whi, wlvl, wcu, wsmz, wvz)
    positions: list[dict[str, Any] | None] = [None] * na
    pendings: list[dict[str, Any] | None] = [None] * na
    last_sl_ts: list[int] = [-10**12] * na
    recent_sl_times: list[int] = []
    pause_until_ts = -1
    trades: list[dict[str, Any]] = []

    for cur_ts in all_ts:
        # 1. Manage open positions & pending limits first (SL-first pessimistic tie-break)
        n_open = 0
        for ai, a in enumerate(fast):
            i = a_idx[ai].get(cur_ts)
            if i is None or i < 288:
                if positions[ai] is not None:
                    n_open += 1
                continue
            px = a["cl"][i]; h = a["hi"][i]; l = a["lo"][i]
            at = a["atr"][i] if a["atr"][i] > 0.0 else max(h - l, px * 0.002)

            pos = positions[ai]
            if pos is not None:
                ent = pos["ent"]; slc = pos["slc"]; tp = pos["tp"]; risk = pos["risk"]
                mxr = pos["mxr"]; rem = pos["rem"]; bank = pos["bank"]
                fee_r = fee_f * ent / risk
                closed = False
                exit_r = 0.0
                reason = ""
                if h >= slc:
                    exit_r = bank + rem * ((ent - slc) / risk - fee_r)
                    reason = "SL" if ((ent - slc) / risk) < -0.05 else ("BE" if abs((ent - slc) / risk) <= 0.15 else "TRAIL")
                    closed = True
                elif l <= tp:
                    exit_r = bank + rem * ((ent - tp) / risk - fee_r)
                    reason = "TP"
                    closed = True
                elif time_stop_bars > 0 and (i - pos["ei"]) >= time_stop_bars:
                    cur_r = (ent - px) / risk
                    cond = (cur_r < 0.0) if ts_only_red else (mxr < ts_max_r)
                    if cond:
                        exit_r = bank + rem * (cur_r - fee_r)
                        reason = "TIME"
                        closed = True
                if closed:
                    pos["et_exit"] = cur_ts
                    pos["exit_r"] = exit_r
                    pos["reason"] = reason
                    pos["bars_held"] = i - pos["ei"]
                    pos["max_r"] = mxr
                    trades.append(pos)
                    positions[ai] = None
                    if exit_r < -0.5:
                        last_sl_ts[ai] = cur_ts
                        recent_sl_times.append(cur_ts)
                else:
                    fav_r = (ent - l) / risk
                    if fav_r > mxr:
                        mxr = fav_r
                    # Partial TP
                    if part_r > 0.0 and (not pos["part_done"]) and mxr >= part_r:
                        bank += part_frac * (part_r - fee_r)
                        rem -= part_frac
                        pos["part_done"] = True
                        pos["bank"] = bank
                        pos["rem"] = rem
                        lk = ent - part_lock_r * risk
                        if lk < slc - 1e-12 and lk > px:
                            slc = lk
                    # BE / step risk-cut rules
                    for trig_r, lock_r in be_rules:
                        if mxr >= trig_r:
                            cand = ent - lock_r * risk
                            if cand < slc - 1e-12 and cand > px:
                                slc = cand
                    # Chandelier trail
                    if mxr >= ch_start:
                        cur_lk = (ent - slc) / risk
                        best_fav = ent - mxr * risk
                        fl_sl = ent - ch_floor * risk
                        ch_sl = best_fav + ch_mult * at
                        cand = ch_sl if ch_sl < fl_sl else fl_sl
                        if cand < slc - 1e-12 and cand > px:
                            if (cur_lk < ch_floor - 1e-6) or (((slc - cand) / risk) >= ch_step - 1e-9):
                                slc = cand
                    pos["mxr"] = mxr
                    pos["slc"] = slc
                    n_open += 1
                continue

            # Check pending pullback limit fill
            pend = pendings[ai]
            if pend is not None:
                if (i - pend["pi"]) > limit_ttl or h >= pend["sl_px"]:
                    pendings[ai] = None
                elif h >= pend["lim_px"]:
                    ent = pend["lim_px"]
                    sd = max(1e-9, pend["sl_px"] - ent)
                    positions[ai] = {
                        "sym": a["s"], "et": cur_ts, "ei": i, "ent": ent,
                        "slo": pend["sl_px"], "slc": pend["sl_px"], "tp": ent - 6.0 * sd,
                        "risk": sd, "mxr": 0.0, "rem": 1.0, "bank": 0.0, "part_done": False,
                        **pend["meta"],
                    }
                    pendings[ai] = None
                    n_open += 1

        # Update squeeze pause trigger
        if sqz_pause_n > 0:
            recent_sl_times = [t for t in recent_sl_times if (cur_ts - t) <= 7200]
            if len(recent_sl_times) >= sqz_pause_n:
                pause_until_ts = max(pause_until_ts, cur_ts + sqz_pause_bars * 1800)

        # 2. Collect candidate confirm entries on this bar (rank by ModZ * max(0.5, VolZ))
        cands: list[tuple[float, int, dict[str, Any]]] = []
        btc_r30, btc_r2h, btc_mz = btc_map.get(cur_ts, (0.0, 0.0, 0.0))

        for ai, a in enumerate(fast):
            if positions[ai] is not None or pendings[ai] is not None:
                continue
            i = a_idx[ai].get(cur_ts)
            if i is None or i < 288:
                continue
            px = a["cl"][i]; h = a["hi"][i]; l = a["lo"][i]; op = a["o"][i]
            at = a["atr"][i] if a["atr"][i] > 0.0 else max(h - l, px * 0.002)
            if not (a["d_ok"][i] and px < a["e4"][i]):
                watches[ai] = None
                continue
            d_e4 = (a["e4"][i] - px) / a["e4"][i]
            w = watches[ai]
            cfm = False
            if w is not None:
                wi, whi, wlvl, wcu, wsmz, wvz = w
                if (i - wi) > 12:
                    watches[ai] = None
                elif px < wlvl and (i - wi) >= 1:
                    r0b = True if d_e4 <= 0.18 else (a["h1_ok"][i] and px < a["h1e"][i] and wcu >= 3.0)
                    if a["vz_ok"][i] and a["vz"][i] >= -0.5 and r0b:
                        wbars = i - wi
                        sd_raw = abs((whi + sl_pad_atr * at) - px)
                        sd = max(sl_min * at, min(sl_max * at, sd_raw))
                        sl_atr = sd / at
                        body_atr = abs(px - op) / at
                        cpos = (h - px) / max(1e-9, h - l)
                        frz = float(a["fr_z"][i]) if math.isfinite(a["fr_z"][i]) else None
                        oiz = float(a["oi_z4"][i]) if math.isfinite(a["oi_z4"][i]) else None
                        # Check filters
                        ok = True
                        if cur_ts < pause_until_ts: ok = False
                        if sym_sl_cd_bars > 0 and (cur_ts - last_sl_ts[ai]) < sym_sl_cd_bars * 1800: ok = False
                        if wbars > max_watch_bars: ok = False
                        if min_fr_z is not None and (frz is None or frz < min_fr_z): ok = False
                        if max_d_e4 is not None and d_e4 > max_d_e4: ok = False
                        if max_sl_atr is not None and sl_atr > max_sl_atr: ok = False
                        if max_cfm_body_atr is not None and body_atr > max_cfm_body_atr: ok = False
                        if max_btc_r30 is not None and btc_r30 > max_btc_r30: ok = False
                        if max_btc_r2h is not None and btc_r2h > max_btc_r2h: ok = False
                        if max_btc_smz is not None and btc_mz > max_btc_smz: ok = False
                        if min_cfm_close_pos is not None and cpos < min_cfm_close_pos: ok = False
                        if ok:
                            meta = {}
                            if capture_feats:
                                meta = {
                                    "smz": round(wsmz, 2), "spk_vz": round(wvz, 2), "cfm_vz": round(a["vz"][i], 2),
                                    "cu": round(wcu, 2), "d_e4": round(d_e4 * 100.0, 2), "sl_atr": round(sl_atr, 2),
                                    "sl_pct": round(sd / px * 100.0, 2), "wbars": wbars, "body_atr": round(body_atr, 2),
                                    "cpos": round(cpos, 2), "fr_z": round(frz, 2) if frz is not None else None,
                                    "oi_z4": round(oiz, 2) if oiz is not None else None,
                                    "hr": int(a["hr"][i]), "btc_r30": round(btc_r30, 2), "btc_r2h": round(btc_r2h, 2),
                                    "btc_mz": round(btc_mz, 2), "n_open_at_ent": n_open,
                                }
                            score = wsmz * max(0.5, wvz)
                            cands.append((score, ai, {"i": i, "px": px, "sd": sd, "at": at, "meta": meta}))
                        cfm = True
                    watches[ai] = None
            if (not cfm) and positions[ai] is None:
                r0b = True if d_e4 <= 0.18 else ((not (a["h1_ok"][i] and px >= a["h1e"][i])) and a["cu"][i] >= 3.0)
                vz_req = 0.0 if watches[ai] is not None else 1.0
                if a["smz_ok"][i] and a["smz"][i] > 3.0 and px > a["vw"][i] and h >= a["vw"][i] + 1.1 * a["vsd"][i] and a["vz_ok"][i] and a["vz"][i] >= vz_req and r0b:
                    watches[ai] = (i, h, l, a["cu"][i], a["smz"][i], a["vz"][i])

        # 3. Execute ranked candidates subject to burst/concurrency caps
        if cands:
            cands.sort(key=lambda x: x[0], reverse=True)
            entered_bar = 0
            for _, ai, info in cands:
                if max_per_bar > 0 and entered_bar >= max_per_bar:
                    break
                if max_open > 0 and n_open >= max_open:
                    break
                px = info["px"]; sd = info["sd"]
                if limit_pb_r > 0.0:
                    lim_px = px + limit_pb_r * sd
                    pendings[ai] = {"pi": info["i"], "lim_px": lim_px, "sl_px": px + sd, "meta": info["meta"]}
                else:
                    positions[ai] = {
                        "sym": fast[ai]["s"], "et": cur_ts, "ei": info["i"], "ent": px,
                        "slo": px + sd, "slc": px + sd, "tp": px - 6.0 * sd,
                        "risk": sd, "mxr": 0.0, "rem": 1.0, "bank": 0.0, "part_done": False,
                        **info["meta"],
                    }
                    n_open += 1
                entered_bar += 1

    return trades


def eval_trades(trades: list[dict[str, Any]], days: list[int], dimap: dict[int, int], tq1: int, tq2: int, base_dr: np.ndarray | None = None) -> dict[str, Any]:
    nd = len(days)
    dr = np.zeros(nd, float)
    rs = np.array([t["exit_r"] for t in trades], float) if trades else np.zeros(0)
    t1 = t2 = t3 = 0.0
    sl_n = 0
    loss_rs = []
    for t in trades:
        r = t["exit_r"]
        dr[dimap[t["et"] // 86400]] += r
        if t["et"] <= tq1: t1 += r
        elif t["et"] <= tq2: t2 += r
        else: t3 += r
        if r < -0.5:
            sl_n += 1
            loss_rs.append(r)
    eq = np.cumsum(dr)
    pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    mdd = float(np.max(pk - eq)) if nd else 0.0
    tot = float(dr.sum())
    gw = float(rs[rs > 0].sum()) if len(rs) else 0.0
    gl = float(-rs[rs <= 0].sum()) if len(rs) else 1e-9
    sd = float(dr.std(ddof=1)) if nd > 1 else 0.0
    sh = float(dr.mean() / sd * math.sqrt(365)) if sd > 0 else 0.0
    # Paired 5-day block bootstrap vs base_dr (2000 trials)
    ci_lo = ci_hi = p_pos = 0.0
    if base_dr is not None:
        rng = np.random.default_rng(42)
        bl = 5
        nb = max(1, nd // bl)
        diffs = np.empty(2000, float)
        for k in range(2000):
            idx = np.concatenate([np.arange(s, min(nd, s + bl)) for s in rng.integers(0, max(1, nd - bl + 1), nb)])[:nd]
            a_s, b_s = dr[idx], base_dr[idx]
            sa = (a_s.mean() / a_s.std(ddof=1) * math.sqrt(365)) if a_s.std(ddof=1) > 0 else 0.0
            sb = (b_s.mean() / b_s.std(ddof=1) * math.sqrt(365)) if b_s.std(ddof=1) > 0 else 0.0
            diffs[k] = sa - sb
        ci_lo, ci_hi = float(np.percentile(diffs, 2.5)), float(np.percentile(diffs, 97.5))
        p_pos = float(np.mean(diffs > 0))
    return {
        "N": len(trades), "WR": round(float(np.mean(rs > 0) * 100.0) if len(rs) else 0.0, 1),
        "SL%": round(sl_n / max(len(trades), 1) * 100.0, 1),
        "TotR": round(tot, 1), "meanR": round(tot / max(len(trades), 1), 3),
        "PF": round(gw / max(gl, 1e-9), 2), "MDD": round(mdd, 1),
        "RoDD": round(tot / max(mdd, 1e-6), 2),
        "T1": round(t1, 1), "T2": round(t2, 1), "T3": round(t3, 1),
        "Sh": round(sh, 2), "avgSL": round(float(np.mean(loss_rs)) if loss_rs else 0.0, 2),
        "dSh_lo": round(ci_lo, 2), "dSh_hi": round(ci_hi, 2), "p_dSh": round(p_pos, 3),
        "_dr": dr,
    }


def main() -> int:
    assets = load_all()
    fast = prep_fast(assets)
    btc_map = build_btc_lookup(fast)
    all_days = sorted({int(t) // 86400 for a in fast for t in a["ts"][288:]})
    dimap = {d: i for i, d in enumerate(all_days)}
    all_t = sorted({int(t) for a in fast for t in a["ts"][288:]})
    tq1 = all_t[len(all_t) // 3]
    tq2 = all_t[2 * len(all_t) // 3]

    print(f"Loaded {len(fast)} assets | {len(all_days)} days")
    base_tr = run_sim(fast, btc_map, capture_feats=True)
    base_m = eval_trades(base_tr, all_days, dimap, tq1, tq2)
    base_dr = base_m["_dr"]
    print(f"\n=== BASELINE LIVE CHAMPION C (4bp) ===\n  N={base_m['N']} WR={base_m['WR']}% SL%={base_m['SL%']}% TotR={base_m['TotR']:+.1f}R meanR={base_m['meanR']:+.3f} PF={base_m['PF']} MDD={base_m['MDD']} R/DD={base_m['RoDD']} T1/T2/T3={base_m['T1']:+.1f}/{base_m['T2']:+.1f}/{base_m['T3']:+.1f} Sh={base_m['Sh']}")

    # --- PART 1: EXACT SL ANATOMY ---
    losers = [t for t in base_tr if t["exit_r"] < -0.5]
    winners = [t for t in base_tr if t["exit_r"] > 0]
    mx_l = np.array([t["max_r"] for t in losers])
    bh_l = np.array([t["bars_held"] for t in losers])
    print(f"\n=== 90D SL-HIT ANATOMY (Losers={len(losers)}, Winners={len(winners)}) ===")
    print(f"  Loser MFE (max_r) buckets: <0.25R={np.sum(mx_l<0.25)} ({np.mean(mx_l<0.25)*100:.1f}%) | 0.25-0.5={np.sum((mx_l>=0.25)&(mx_l<0.5))} ({np.mean((mx_l>=0.25)&(mx_l<0.5))*100:.1f}%) | 0.5-1.0={np.sum((mx_l>=0.5)&(mx_l<1.0))} ({np.mean((mx_l>=0.5)&(mx_l<1.0))*100:.1f}%) | 1.0-1.5={np.sum((mx_l>=1.0)&(mx_l<1.5))} ({np.mean((mx_l>=1.0)&(mx_l<1.5))*100:.1f}%) | 1.5-2.0={np.sum(mx_l>=1.5)} ({np.mean(mx_l>=1.5)*100:.1f}%)")
    print(f"  Loser hold bars (30m): med={np.median(bh_l):.0f} ({np.median(bh_l)*0.5:.1f}h) | <=6b(3h)={np.mean(bh_l<=6)*100:.1f}% | <=16b(8h)={np.mean(bh_l<=16)*100:.1f}% | >=48b(24h)={np.mean(bh_l>=48)*100:.1f}%")
    # Simultaneous SL clustering by day
    sl_by_day = Counter(t["et_exit"] // 86400 for t in losers)
    top_sl_days = sl_by_day.most_common(6)
    print(f"  Worst SL-cluster days (top 6 of {len(sl_by_day)} days): {top_sl_days} -> account for {sum(c for _,c in top_sl_days)}/{len(losers)} ({sum(c for _,c in top_sl_days)/len(losers)*100:.1f}%) of ALL SL hits!")
    # Exit-hour clustering (same 30m bar)
    sl_by_bar = Counter(t["et_exit"] for t in losers)
    ge3_bars = sum(c for _, c in sl_by_bar.items() if c >= 3)
    print(f"  Same-30m-bar SL bursts (>=3 simultaneous SLs): {ge3_bars}/{len(losers)} ({ge3_bars/len(losers)*100:.1f}%) of all SL hits")

    print("\n  Feature Comparison (Winners vs Losers, Mann-Whitney p):")
    for fk in ("smz", "spk_vz", "cfm_vz", "cu", "d_e4", "sl_atr", "sl_pct", "wbars", "body_atr", "cpos", "fr_z", "oi_z4", "btc_r30", "btc_r2h", "btc_mz", "n_open_at_ent"):
        wv = np.array([t[fk] for t in winners if t.get(fk) is not None], float)
        lv = np.array([t[fk] for t in losers if t.get(fk) is not None], float)
        if len(wv) >= 20 and len(lv) >= 20:
            _, pv = stats.mannwhitneyu(wv, lv, alternative="two-sided")
            flag = " <-- SIG" if pv < 0.01 else (" *" if pv < 0.05 else "")
            print(f"    {fk:14s}: Win med={np.median(wv):+6.2f} (mu={wv.mean():+6.2f}) | Loss med={np.median(lv):+6.2f} (mu={lv.mean():+6.2f}) | p={pv:.4f}{flag}")

    # --- PART 2: HEAD-TO-HEAD CAUSAL SL-AVOIDANCE TESTS ---
    variants: list[tuple[str, dict[str, Any]]] = [
        ("BASE_LIVE", {}),
        # F1: Earlier protection / BE / risk-cuts
        ("F1_BE_1.0R", {"be_rules": ((1.0, 0.05),)}),
        ("F1_BE_1.25R", {"be_rules": ((1.25, 0.05),)}),
        ("F1_BE_1.5R", {"be_rules": ((1.5, 0.05),)}),
        ("F1_BE_1.75R", {"be_rules": ((1.75, 0.05),)}),
        ("F1_CUT_1.0R_-0.5", {"be_rules": ((1.0, -0.50),)}),
        ("F1_CUT_1.5R_-0.5", {"be_rules": ((1.5, -0.50),)}),
        ("F1_CUT_1.5R_-0.25", {"be_rules": ((1.5, -0.25),)}),
        ("F1_DUAL_1>-0.5_1.5>BE", {"be_rules": ((1.0, -0.50), (1.5, 0.05))}),
        ("F1_CH_START_1.5R", {"ch_start": 1.5}),
        ("F1_CH_START_1.75R", {"ch_start": 1.75}),
        ("F1_PART50_1.5R_BE", {"part_r": 1.5, "part_frac": 0.5, "part_lock_r": 0.05}),
        ("F1_PART50_2.0R_CH", {"part_r": 2.0, "part_frac": 0.5, "part_lock_r": 0.35}),
        # F2: Stale-trade time stops
        ("F2_TS_24b_mx<0.5", {"time_stop_bars": 24, "ts_max_r": 0.5}),
        ("F2_TS_36b_mx<0.5", {"time_stop_bars": 36, "ts_max_r": 0.5}),
        ("F2_TS_48b_mx<0.5", {"time_stop_bars": 48, "ts_max_r": 0.5}),
        ("F2_TS_48b_mx<1.0", {"time_stop_bars": 48, "ts_max_r": 1.0}),
        ("F2_TS_72b_mx<0.5", {"time_stop_bars": 72, "ts_max_r": 0.5}),
        ("F2_TS_48b_RED", {"time_stop_bars": 48, "ts_only_red": True}),
        # F3: Stop geometry
        ("F3_SL_PAD_0.50A", {"sl_pad_atr": 0.50}),
        ("F3_SL_MIN_2.5A", {"sl_min": 2.5}),
        ("F3_SL_MAX_3.5A", {"sl_max": 3.5}),
        # F4: Pullback limit retest entry
        ("F4_LIM_PB_0.25R_6b", {"limit_pb_r": 0.25, "limit_ttl": 6}),
        ("F4_LIM_PB_0.35R_6b", {"limit_pb_r": 0.35, "limit_ttl": 6}),
        ("F4_LIM_PB_0.50R_8b", {"limit_pb_r": 0.50, "limit_ttl": 8}),
        # F5: Entry / regime filters
        ("F5_WATCH<=4b", {"max_watch_bars": 4}),
        ("F5_WATCH<=6b", {"max_watch_bars": 6}),
        ("F5_FRZ>0.0", {"min_fr_z": 0.0}),
        ("F5_FRZ>0.5", {"min_fr_z": 0.5}),
        ("F5_dE4<=12%", {"max_d_e4": 0.12}),
        ("F5_SLATR<=3.5", {"max_sl_atr": 3.5}),
        ("F5_BODY<=1.8A", {"max_cfm_body_atr": 1.8}),
        ("F5_BTC_R30<=0.8%", {"max_btc_r30": 0.8}),
        ("F5_BTC_R2H<=1.5%", {"max_btc_r2h": 1.5}),
        ("F5_BTC_SMZ<=2.5", {"max_btc_smz": 2.5}),
        ("F5_CPOS>=0.5", {"min_cfm_close_pos": 0.5}),
        # F6: Post-SL cooldown & portfolio burst caps
        ("F6_SYM_CD_12b", {"sym_sl_cd_bars": 12}),
        ("F6_SYM_CD_24b", {"sym_sl_cd_bars": 24}),
        ("F6_SQZ_PAU_3SL_4b", {"sqz_pause_n": 3, "sqz_pause_bars": 4}),
        ("F6_SQZ_PAU_4SL_8b", {"sqz_pause_n": 4, "sqz_pause_bars": 8}),
        ("F6_MAX_PER_BAR_3", {"max_per_bar": 3}),
        ("F6_MAX_PER_BAR_5", {"max_per_bar": 5}),
        ("F6_MAX_OPEN_10", {"max_open": 10}),
        ("F6_MAX_OPEN_15", {"max_open": 15}),
    ]

    print("\n=== HEAD-TO-HEAD CAUSAL SL-AVOIDANCE TESTS (4bp, 2000-trial 5d block-bootstrap vs BASE) ===")
    print(f"{'VARIANT':22s} | {'N':>4s} | {'WR%':>4s} | {'SL%':>4s} | {'TotR':>6s} | {'avgR':>5s} | {'PF':>4s} | {'MDD':>4s} | {'R/DD':>5s} | {'T1/T2/T3':>17s} | {'Sh':>5s} | {'dSh CI95 [P>0]':>20s}")
    print("-" * 130)
    results = []
    for name, kw in variants:
        tr = run_sim(fast, btc_map, **kw)
        m = eval_trades(tr, all_days, dimap, tq1, tq2, base_dr=None if name == "BASE_LIVE" else base_dr)
        ci_s = "baseline" if name == "BASE_LIVE" else f"[{m['dSh_lo']:+.2f},{m['dSh_hi']:+.2f}] ({m['p_dSh']:.2f})"
        print(f"{name:22s} | {m['N']:4d} | {m['WR']:4.1f} | {m['SL%']:4.1f} | {m['TotR']:+6.1f} | {m['meanR']:+.2f} | {m['PF']:4.2f} | {m['MDD']:4.1f} | {m['RoDD']:5.2f} | {m['T1']:+5.0f}/{m['T2']:+5.0f}/{m['T3']:+5.0f} | {m['Sh']:+5.2f} | {ci_s:>20s}")
        m_clean = {k: v for k, v in m.items() if k != "_dr"}
        m_clean["name"] = name
        results.append(m_clean)

    # Cost-stress top 4 by Sharpe + R/DD among variants with N >= 300
    top = sorted([r for r in results if r["name"] != "BASE_LIVE" and r["N"] >= 300], key=lambda x: (x["Sh"], x["RoDD"]), reverse=True)[:4]
    print("\n=== 8bp & 12bp COST STRESS ON TOP 4 (N>=300) ===")
    vmap = dict(variants)
    for t_r in top + [results[0]]:
        nm = t_r["name"]
        for fb in (8.0, 12.0):
            mm = eval_trades(run_sim(fast, btc_map, fee_bps=fb, **vmap[nm]), all_days, dimap, tq1, tq2)
            print(f"  {nm:22s} @ {fb:2.0f}bp: N={mm['N']} TotR={mm['TotR']:+.1f}R PF={mm['PF']:.2f} MDD={mm['MDD']} R/DD={mm['RoDD']:.2f} Sh={mm['Sh']:+.2f}")

    OUT_JSON.write_text(json.dumps({"baseline": results[0], "results": results}, indent=2), encoding="utf-8")
    print(f"\nSaved: {OUT_JSON}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
