#!/usr/bin/env python3
"""Causal Microstructure-Aware Trailing & Profit-Run Exit Study on BF32 (IS < 2026-04-01 -> OOS >= 2026-04-21).

Tests whether Spot-vs-Perp Delta, Funding Rate, Opposite Liquidations, OI flush completion,
or Spot Book-Wall / RSI extremes improve trailing stops & exit timing along the trade path!
"""
from __future__ import annotations

import json
import math
import pickle
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.bf39_quant_equity_study import OCT10_END, OCT10_START, filter_bf
from research.bf39_quant_equity_v2 import cap_per_bar
from research.hf_04_ml_sizing_portfolio_bf import TS_IS_END, TS_OOS_START

CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
P2_PKL = REPO / "research" / "_hf_02_trades_pool.pkl"
P3_PKL = REPO / "research" / "_hf_03_trades_pool.pkl"
UNI_JSON = REPO / "research" / "brightfunded_delta_universe.json"
OUT_JSON = REPO / "research" / "bf32_dynamic_exit_micro_report.json"


def sim_dynamic_micro_exit(
    c: dict[str, Any],
    c4_sym: dict[str, Any],
    ei: int,
    side: str,
    sl_px: float,
    atr_e: float,
    bar_sec: int,
    *,
    base_tp: float = 8.0,
    base_tr_atr: float = 2.5,
    base_tr_at: float = 2.5,
    base_fl: float = 0.0,
    max_bars: int = 80,
    fee_bp: float = 12.0,
    exit_mode: str = "BASE",       # BASE | E1_SPOT_D | E2_FUND | E3_OPPLIQ | E4_OI_END | E5_WALL_RSI | E6_ADAPT_TIGHT
    tight_mode: str = "TIGHT_1ATR", # CLOSE | TIGHT_1ATR
) -> tuple[float, int, float, int]:
    """Causal bar-by-bar simulator checking 4H microstructure flags ONLY on bars already closed at tick tk."""
    ts = c["ts"]; op = c["op"].astype(float); hi = c["hi"].astype(float)
    lo = c["lo"].astype(float); cl = c["cl"].astype(float); fbp = c["fbp"].astype(float)

    sgn = 1.0 if side == "long" else -1.0
    ep = float(op[ei])
    risk = (ep - sl_px) * sgn
    if risk <= 1e-12 or ep <= 0 or ei >= len(ts) - 2:
        return float("nan"), int(ts[min(ei, len(ts) - 1)]), 0.0, 0

    cur_sl = float(sl_px)
    tp_px = ep + sgn * base_tp * risk
    best_px = ep
    mfe_r = 0.0
    fsum = 0.0
    end_i = min(len(ts) - 1, ei + max_bars - 1)
    exit_px = float(cl[end_i]); xt = int(ts[end_i]); hb = end_i - ei + 1

    ts4 = c4_sym["ts"] + 14400  # close time of 4H bar -> strictly causal!
    sd4 = c4_sym["sd4h"]; fd4 = c4_sym["fd4h"]; prem = c4_sym["prem_c"]
    fbp24 = c4_sym["fbp24"]; sz4 = c4_sym["sz"]; lz4 = c4_sym["lz"]
    oi4 = c4_sym["oi4h"]; sp_imb = c4_sym["sp_imb1"]; rsi4 = c4_sym["rsi"]

    tightened = False
    for k in range(ei, end_i + 1):
        tk = int(ts[k])
        n_fev = ((tk + bar_sec - 1) // 28800) - ((tk - 1) // 28800)
        if n_fev > 0:
            fv = float(fbp[k])
            if math.isfinite(fv):
                fsum += fv * float(n_fev)

        bh, bl = float(hi[k]), float(lo[k])
        if (sgn > 0 and bl <= cur_sl) or (sgn < 0 and bh >= cur_sl):
            exit_px = cur_sl; xt = tk; hb = k - ei + 1; break
        if (sgn > 0 and bh >= tp_px) or (sgn < 0 and bl <= tp_px):
            exit_px = tp_px; xt = tk; hb = k - ei + 1; break

        if sgn > 0:
            if bh > best_px: best_px = bh
        else:
            if bl < best_px: best_px = bl
        mfe_r = max(mfe_r, ((best_px - ep) * sgn) / risk)

        # Standard Chandelier base update
        tr_now = 1.0 * atr_e if tightened else base_tr_atr * atr_e
        if mfe_r >= base_tr_at:
            fl_px = ep + sgn * base_fl * risk
            cand = (best_px - tr_now) if sgn > 0 else (best_px + tr_now)
            cur_sl = max(cur_sl, fl_px, cand) if sgn > 0 else min(cur_sl, fl_px, cand)

        # Dynamic microstructure signal evaluated on CLOSED 4H bar at close of bar k (tk + bar_sec)
        if exit_mode != "BASE" and mfe_r >= 1.25:
            j = int(np.searchsorted(ts4, tk + bar_sec, side="right")) - 1
            if j >= 0:
                trig = False
                # Spot vs Perp Divergence: spot absorbing against your side while perp chases!
                sp_f = (
                    (side == "long" and sd4[j] < 0 and fd4[j] > 0 and np.isfinite(prem[j]) and prem[j] > 2.0) or
                    (side == "short" and sd4[j] > 0 and fd4[j] < 0 and np.isfinite(prem[j]) and prem[j] < -2.0)
                )
                # Funding crowd extreme against your trade (high positive on long, deeply negative on short)
                fu_f = np.isfinite(fbp24[j]) and (
                    (side == "long" and fbp24[j] > 1.8) or
                    (side == "short" and fbp24[j] < -1.0)
                )
                # Opposite liquidation ignition while in profit
                ol_f = (
                    (side == "long" and np.isfinite(lz4[j]) and lz4[j] > 1.75) or
                    (side == "short" and np.isfinite(sz4[j]) and sz4[j] > 1.75)
                )
                # OI cascade burned out (< -2.5% in 4h after squeeze)
                oi_f = np.isfinite(oi4[j]) and (oi4[j] < -2.5)
                # Spot bid/ask wall absorption + extreme RSI
                wr_f = np.isfinite(sp_imb[j]) and np.isfinite(rsi4[j]) and (
                    (side == "short" and rsi4[j] <= 26.0 and sp_imb[j] > 0.15) or
                    (side == "long" and rsi4[j] >= 74.0 and sp_imb[j] < -0.15)
                )

                if exit_mode == "E1_SPOT_D": trig = sp_f
                elif exit_mode == "E2_FUND": trig = fu_f
                elif exit_mode == "E3_OPPLIQ": trig = ol_f
                elif exit_mode == "E4_OI_END": trig = oi_f
                elif exit_mode == "E5_WALL_RSI": trig = wr_f
                elif exit_mode == "E6_ANY_CROWD": trig = (sp_f or fu_f or ol_f)

                if trig:
                    if tight_mode == "CLOSE":
                        # Exit at close of bar k (causal)
                        cur_pnl = ((float(cl[k]) - ep) * sgn) / risk
                        if cur_pnl > 0.25:
                            exit_px = float(cl[k]); xt = tk; hb = k - ei + 1; break
                    else:
                        tightened = True
                        fl_px = ep + sgn * 0.5 * risk
                        cand = (best_px - 1.0 * atr_e) if sgn > 0 else (best_px + 1.0 * atr_e)
                        cur_sl = max(cur_sl, fl_px, cand) if sgn > 0 else min(cur_sl, fl_px, cand)

    rf = max(0.002, risk / ep)
    r_net = ((exit_px - ep) * sgn) / risk - (fee_bp / 10000.0) / rf - (sgn * (fsum / 10000.0) / rf)
    return float(r_net), xt, float(mfe_r), hb


def eval_lane_exits(
    name: str, df_trades: pd.DataFrame, cache_tf: dict[str, Any], c4: dict[str, Any], bar_sec: int, max_bars: int,
    base_tp: float, base_tr: float, base_at: float, base_fl: float,
) -> list[dict[str, Any]]:
    modes = [
        ("BASE_RUNNER",          "BASE",        "TIGHT_1ATR"),
        ("E1_SPOT_D_TIGHT1ATR",  "E1_SPOT_D",   "TIGHT_1ATR"),
        ("E1_SPOT_D_CLOSE",      "E1_SPOT_D",   "CLOSE"),
        ("E2_FUND_TIGHT1ATR",    "E2_FUND",     "TIGHT_1ATR"),
        ("E2_FUND_CLOSE",        "E2_FUND",     "CLOSE"),
        ("E3_OPPLIQ_TIGHT1ATR",  "E3_OPPLIQ",   "TIGHT_1ATR"),
        ("E3_OPPLIQ_CLOSE",      "E3_OPPLIQ",   "CLOSE"),
        ("E4_OI_END_TIGHT1ATR",  "E4_OI_END",   "TIGHT_1ATR"),
        ("E5_WALL_RSI_TIGHT",    "E5_WALL_RSI", "TIGHT_1ATR"),
        ("E6_COMBO_TIGHT1ATR",   "E6_ANY_CROWD","TIGHT_1ATR"),
        ("E6_COMBO_CLOSE",       "E6_ANY_CROWD","CLOSE"),
    ]
    out = []
    recs = df_trades.to_dict("records")
    for tag, em, tm in modes:
        rs, ex_rs, is_rs, oo_rs, hbars = [], [], [], [], []
        for r in recs:
            c = cache_tf.get(r["sym"]); c4s = c4.get(r["sym"])
            if not c or not c4s: continue
            ei = int(np.searchsorted(c["ts"], int(r["ts_entry"]), side="left"))
            qv = float(r.get("qvol24") or 0.0)
            fee_bp = 12.0 if qv >= 50e6 else 20.0
            sl_slip = 0.08 if qv >= 50e6 else 0.12
            rn, xt, _, hb = sim_dynamic_micro_exit(
                c, c4s, ei, str(r["side"]), float(r["sl_px"]), float(r["atr"]), bar_sec,
                base_tp=base_tp, base_tr_atr=base_tr, base_tr_at=base_at, base_fl=base_fl,
                max_bars=max_bars, fee_bp=fee_bp, exit_mode=em, tight_mode=tm,
            )
            if not math.isfinite(rn): continue
            rr = rn - (sl_slip if rn <= 0 else 0.0)
            rs.append(rr); hbars.append(hb)
            if not (OCT10_START <= xt < OCT10_END): ex_rs.append(rr)
            if xt < TS_IS_END: is_rs.append(rr)
            elif int(r["ts_entry"]) >= TS_OOS_START: oo_rs.append(rr)
        ra = np.asarray(rs); ea = np.asarray(ex_rs); ia = np.asarray(is_rs); oa = np.asarray(oo_rs)
        pf = float(ra[ra > 0].sum() / max(1e-9, abs(ra[ra < 0].sum())))
        oo_pf = float(oa[oa > 0].sum() / max(1e-9, abs(oa[oa < 0].sum()))) if len(oa) else 0.0
        out.append({
            "lane": name, "tag": tag, "n": len(ra), "wr": round(100 * float((ra > 0).mean()), 1),
            "pf": round(pf, 2), "tot_r": round(float(ra.sum()), 1), "exO10": round(float(ea.sum()), 1),
            "is_r": round(float(ia.sum()), 1), "oos_r": round(float(oa.sum()), 1), "oos_pf": round(oo_pf, 2),
            "avg_hb": round(float(np.mean(hbars)), 1),
        })
    return out


def main() -> None:
    t0 = time.time()
    uni = json.loads(UNI_JSON.read_text(encoding="utf-8"))
    bf32 = set(uni["bf_crypto_cache"])
    P = pickle.load(CACHE_PKL.open("rb"))
    P2 = pickle.load(P2_PKL.open("rb"))
    P3 = pickle.load(P3_PKL.open("rb"))
    c30, c4, c6 = P["c30"], P["c4"], P["c6"]

    specs = [
        ("L1_30m_Trend", filter_bf(P2["L1_live_4h_mkt030"], bf32),                                           c30, 1800,  192, 8.0, 4.0, 2.5, 1.0),
        ("L5_6H_Line",   filter_bf(P2["L5_CRY_6H_e4_p2"][P2["L5_CRY_6H_e4_p2"]["qvol24"] >= 15e6], bf32),    c6, 21600,  80, 8.0, 2.0, 2.5, 0.0),
        ("L4_4H_VWAP",   filter_bf(P2["L4_A33_S183_base"][P2["L4_A33_S183_base"]["qvol24"] >= 15e6], bf32),  c6, 21600,  80, 8.0, 2.0, 2.5, 0.0),
        ("V10_CrowdSqz", cap_per_bar(filter_bf(P3["V10_4H_both_csc"], bf32), 2),                             c4, 14400, 120, 8.0, 2.75, 2.0, 0.5),
    ]
    all_res = {}
    for nm, df_, cc, bs, mb, tp, tr, ta, fl in specs:
        res = eval_lane_exits(nm, df_, cc, c4, bs, mb, tp, tr, ta, fl)
        all_res[nm] = res
        print(f"\n=== {nm} (N={res[0]['n']}) DYNAMIC MICROSTRUCTURE EXIT COMPARISON ===", flush=True)
        print(f"  {'Exit Rule':22s} | {'WR%':>5s} {'PF':>4s} {'TotR':>6s} {'exO10':>6s} | {'IS_R':>6s} {'OOS_R':>6s}({'PF':>4s}) | {'AvgBars':>7s}")
        for r in res:
            print(f"  {r['tag']:22s} | {r['wr']:5.1f} {r['pf']:4.2f} {r['tot_r']:+6.1f} {r['exO10']:+6.1f} | {r['is_r']:+6.1f} {r['oos_r']:+6.1f}({r['oos_pf']:4.2f}) | {r['avg_hb']:7.1f}", flush=True)

    OUT_JSON.write_text(json.dumps({"elapsed_sec": round(time.time() - t0, 1), "results": all_res}, indent=2), encoding="utf-8")
    print(f"\nDONE in {time.time()-t0:.1f}s -> {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()
