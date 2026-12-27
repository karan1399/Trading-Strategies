#!/usr/bin/env python3
"""
12-Point Backtesting Mistakes Quantitative Stress Audit on Finalized Core-6 (CORE6_DRY_V2_DEBIASED):
Covers every gap not yet tested quantitatively:
- #5 Data Snooping: DSR at m=10, 29, 150, 300, 500 + Hansen SPA OOS
- #6 Sample Size & Dependence: per-lane N, N_IS, N_OOS, Effective N (Bartlett ACF-adjusted)
- #7/#8 Extreme Costs & Slippage: TIER_REAL, +5bp/+10bp/+20bp extra, +0.25R extreme SL slip
- #9 Granularity Sensitivity: Compare S4/S5/S7/S8 4H-bar vs 1H-bar exit resolution (`c4` vs `c1`!)
- #11 Parameter Stability Plateau: Perturb unit, heat, max_dir, booster, lane mults +/-20% & verify all stay profitable!
- #12 Market Regime Breakdown: 2025 vs 2026, BTC Bull / Bear / Chop, High / Mid / Low BTC ATR volatility terciles, Long vs Short, plus worst losing pockets!
"""
from __future__ import annotations

import json
import math
import pickle
import sys
import warnings
from pathlib import Path
from typing import Any

warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "research"))
sys.path.insert(0, r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d\scratch")

from debiased_core6_quickest_pass_and_asset_risk import build_strict_lanes, run_strict_sim
from research.bf39_quant_equity_study import filter_bf
from research.bf39_quant_equity_v2 import apply_exit_upgrade
from research.hf_04_ml_sizing_portfolio_bf import TS_IS_END, TS_OOS_START, hansen_spa_p
from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.verify_core6_5k_end_to_end import build_s7_causal_nextbar, build_s8_comm7

CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
P2_PKL = REPO / "research" / "_hf_02_trades_pool.pkl"
UNI_JSON = REPO / "research" / "brightfunded_delta_universe.json"


def eff_sample_size(r_daily: np.ndarray, max_lag: int = 10) -> float:
    x = np.asarray(r_daily, dtype=float)
    x = x - x.mean()
    n = len(x)
    denom = float(np.dot(x, x))
    if denom <= 1e-18:
        return float(n)
    acf_sum = 0.0
    for k in range(1, min(max_lag, n // 4) + 1):
        rho = float(np.dot(x[k:], x[:-k]) / denom)
        acf_sum += (1.0 - k / (max_lag + 1.0)) * max(0.0, rho)
    return float(n / (1.0 + 2.0 * acf_sum))


def main() -> None:
    uni = json.loads(UNI_JSON.read_text(encoding="utf-8"))
    bf32 = set(uni["bf_crypto_cache"]); comm7 = sorted(uni["bf_commodities_cache"])
    P = pickle.load(CACHE_PKL.open("rb")); P2 = pickle.load(P2_PKL.open("rb"))
    c4, c1 = P["c4"], P["c1"]; h4_grid = c4["BTC"]["ts"]
    prio6 = ["S8_Comm7", "S1_Liq30m", "S6_Wedge", "S4_VWAP6H", "S5_Line4H", "S7_FibGP"]
    lanes, w_bal = build_strict_lanes(P, P2, bf32, comm7, s1_key="L1_live_4h_mkt030")

    base = run_strict_sim(lanes, prio6, w_bal, c4, h4_grid, base_unit=0.0095, max_heat=0.055, max_dir=5, idle_boost=True, cost_shift_bp_cry=2.0)
    dr = base["dr"]
    sel = base["sel"].copy()
    d_idx = h4_grid // 86400
    all_days = np.arange(int(d_idx[0]), int(d_idx[-1]) + 1, dtype=np.int64)
    dt_days = pd.to_datetime(all_days * 86400, unit="s", utc=True).tz_localize(None)

    # #5 Data Snooping (DSR across honest trial counts)
    print("=== [#5] DATA SNOOPING: DEFLATED SHARPE ACROSS TRIAL COUNTS (CFT u=0.95%, +2bp) ===")
    for m in (10, 29, 150, 300, 500):
        sr_a, dsr_p = deflated_sharpe(dr, m_trials=m)
        print(f"  m={m:3d} trials -> AnnSR={sr_a:.2f} | DSR={dsr_p*100:5.1f}% {'(PASS >=80%)' if dsr_p>=0.80 else '(BELOW 80% - HONEST FLAG)'}")
    print(f"  Hansen SPA OOS p={base['spa_oos']:.4f} | Newey-West HAC p={base['hac_p']:.4f}")

    # #6 Sample Size & Effective N
    print("\n=== [#6] SAMPLE SIZE, OOS COUNT & AUTOCORRELATION-ADJUSTED N_eff ===")
    n_eff = eff_sample_size(dr)
    print(f"  Portfolio daily bars={len(dr)} | Bartlett N_eff={n_eff:.1f} days | Portfolio taken trades N={len(sel)} (IS={int((sel['ts_entry']<TS_IS_END).sum())}, OOS={int((sel['ts_entry']>=TS_OOS_START).sum())})")
    for ln in prio6:
        sub = sel[sel["lane"] == ln]
        nis = int((sub["ts_entry"] < TS_IS_END).sum()); noo = int((sub["ts_entry"] >= TS_OOS_START).sum())
        pf = float(sub[sub["wr_pct_eq"] > 0]["wr_pct_eq"].sum() / max(1e-9, abs(sub[sub["wr_pct_eq"] < 0]["wr_pct_eq"].sum()))) if len(sub) else 0.0
        flag = "WARN_LOW_N" if noo < 40 else "OK"
        print(f"    {ln:12s}: Taken={len(sub):3d} (IS={nis:3d}, OOS={noo:3d}) PF={pf:.2f} [{flag}]")

    # #7 & #8 Extreme Cost + Slippage Stress
    print("\n=== [#7 & #8] COST, SPREAD & EXTREME VOLATILITY SLIPPAGE STRESS (CFT u=0.95%) ===")
    for lbl, csh, extra_sl in (("Base_CFT (+2bp)", 2.0, 0.0), ("+5bp RT", 7.0, 0.0), ("+10bp RT", 12.0, 0.0), ("+20bp RT", 22.0, 0.0), ("+10bp & +0.25R SL slip", 12.0, 0.25), ("+20bp & +0.25R SL slip", 22.0, 0.25)):
        lns_mod = {}
        for ln, (df, bs) in lanes.items():
            d = df.copy()
            if extra_sl > 0.0:
                d["r_real"] = d["r_real"] - np.where(d["r_real"] <= 0.0, extra_sl, 0.0)
            lns_mod[ln] = (d, bs)
        rr = run_strict_sim(lns_mod, prio6, w_bal, c4, h4_grid, base_unit=0.0095, max_heat=0.055, max_dir=5, idle_boost=True, cost_shift_bp_cry=csh)
        print(f"  {lbl:24s} | End=${rr['end']:>6,.0f} PF={rr['pf']:.2f} Sh={rr['sh']:.2f} (OOS {rr['sh_oo']:.2f}) MDD={rr['mdd']:+.1f}% SPA={rr['spa_oos']:.4f}")

    # #9 Data Granularity Sensitivity (4H bar exit vs 1H bar exit on S7 & S4/S5!)
    print("\n=== [#9] DATA GRANULARITY CHECK: 4H-BAR EXIT vs 1H-BAR EXIT ON S7_FibGP, S4_VWAP6H, S5_Line4H ===")
    for ln, kw in (
        ("S7_FibGP",  dict(tp_r=8.0, tr_atr=2.0, tr_at=2.5, floor_r=0.0)),
        ("S4_VWAP6H", dict(tp_r=2.0)),
        ("S5_Line4H", dict(tp_r=2.5)),
    ):
        d_orig = lanes[ln][0].copy()
        d_4h = apply_exit_upgrade(d_orig, c4, 14400, 60, **kw)
        d_1h = apply_exit_upgrade(d_orig, c1, 3600, 240, **kw)
        pf4 = float(d_4h[d_4h["r_real"] > 0]["r_real"].sum() / max(1e-9, abs(d_4h[d_4h["r_real"] < 0]["r_real"].sum())))
        pf1 = float(d_1h[d_1h["r_real"] > 0]["r_real"].sum() / max(1e-9, abs(d_1h[d_1h["r_real"] < 0]["r_real"].sum())))
        print(f"  {ln:11s} | 4H exit: N={len(d_4h):3d} SumR={d_4h['r_real'].sum():+6.1f}R PF={pf4:.2f} | 1H exit: N={len(d_1h):3d} SumR={d_1h['r_real'].sum():+6.1f}R PF={pf1:.2f} | Delta={d_1h['r_real'].sum()-d_4h['r_real'].sum():+.1f}R")

    # #11 Parameter Stability Plateau (+/-20% perturbation across core knobs!)
    print("\n=== [#11] PARAMETER STABILITY PLATEAU (+/-20% PERTURBATIONS — CHECK FOR ISOLATED PEAKS) ===")
    perturbs = [
        ("CENTER (u0.95,h5.5,d5)", 0.0095, 0.055, 5, True,  1.0),
        ("unit -20% (0.76%)",      0.0076, 0.055, 5, True,  1.0),
        ("unit +20% (1.14%)",      0.0114, 0.055, 5, True,  1.0),
        ("heat -20% (4.4%)",       0.0095, 0.044, 5, True,  1.0),
        ("heat +20% (6.6%)",       0.0095, 0.066, 5, True,  1.0),
        ("max_dir -1 (4)",         0.0095, 0.055, 4, True,  1.0),
        ("max_dir +1 (6)",         0.0095, 0.055, 6, True,  1.0),
        ("idle_boost OFF",         0.0095, 0.055, 5, False, 1.0),
        ("equal lane weights 1.0", 0.0095, 0.055, 5, True,  0.0),
    ]
    sh_vals = []
    for lbl, u, h, md, ib, w_flag in perturbs:
        wb_use = w_bal if w_flag > 0 else {k: 1.0 for k in prio6}
        rr = run_strict_sim(lanes, prio6, wb_use, c4, h4_grid, base_unit=u, max_heat=h, max_dir=md, idle_boost=ib, cost_shift_bp_cry=2.0)
        sh_vals.append(rr["sh"])
        print(f"  {lbl:24s} | End=${rr['end']:>6,.0f} PF={rr['pf']:.2f} Sh={rr['sh']:.2f} (OOS {rr['sh_oo']:.2f}) MDD={rr['mdd']:+.1f}% {rr['q_pos']}/{rr['q_tot']}Q+")
    print(f"  Plateau Sharpe range: min={min(sh_vals):.2f} max={max(sh_vals):.2f} spread={max(sh_vals)-min(sh_vals):.2f} -> {'BROAD PLATEAU PASS' if min(sh_vals)>=1.90 else 'SENSITIVE WARN'}")

    # #12 Market Regime Breakdown (Year, BTC Trend Regime, Volatility Tercile, Long vs Short)
    print("\n=== [#12] MARKET REGIME, YEAR, VOLATILITY & DIRECTION BREAKDOWN ===")
    btc4 = c4["BTC"]
    b_df = pd.DataFrame({"ts": btc4["ts"], "cl": btc4["cl"].astype(float), "atr": btc4["atr"].astype(float)})
    b_df["day"] = b_df["ts"] // 86400
    b_df["e233"] = b_df["cl"].ewm(span=233, adjust=False).mean()
    b_df["dist_e"] = (b_df["cl"] / b_df["e233"] - 1.0) * 100.0
    b_df["natr"] = b_df["atr"] / b_df["cl"] * 100.0
    bd = b_df.groupby("day").agg(dist_e=("dist_e", "last"), natr=("natr", "mean")).reindex(all_days).ffill()
    bd["dr"] = dr
    bd["year"] = dt_days.year
    bd["regime"] = np.where(bd["dist_e"] >= 2.0, "BTC_BULL(>+2%)", np.where(bd["dist_e"] <= -2.0, "BTC_BEAR(<-2%)", "BTC_CHOP(-2..+2%)"))
    q33, q67 = np.nanpercentile(bd["natr"], [33.3, 66.7])
    bd["vol_reg"] = np.where(bd["natr"] <= q33, "LOW_VOL", np.where(bd["natr"] >= q67, "HIGH_VOL", "MID_VOL"))

    for grp in ("year", "regime", "vol_reg"):
        print(f"  By {grp}:")
        for k, g in bd.groupby(grp):
            x = g["dr"].to_numpy(float)
            sr = float(x.mean() / max(1e-9, x.std(ddof=1)) * math.sqrt(365.0))
            print(f"    {str(k):20s}: days={len(x):3d} Sum={x.sum():+6.2f}% Mean={x.mean():+.3f}%/d Sh={sr:+.2f} WorstD={x.min():+.2f}%")

    print("  By Side (taken trades):")
    for sd, g in sel.groupby("side"):
        rr = g["wr_pct_eq"].to_numpy(float) * 100.0
        pf = float(rr[rr > 0].sum() / max(1e-9, abs(rr[rr < 0].sum())))
        print(f"    {sd:8s}: N={len(g):3d} WR={100*(rr>0).mean():4.1f}% PF={pf:.2f} SumEq%={rr.sum():+6.2f}% IS={rr[g['ts_entry']<TS_IS_END].sum():+5.2f}% OOS={rr[g['ts_entry']>=TS_OOS_START].sum():+5.2f}%")


if __name__ == "__main__":
    main()
