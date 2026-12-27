#!/usr/bin/env python3
"""BF39 Quantitative Equity-Curve V3: Tangency Markowitz IS Weights + L5/V9 Allocation + Dedup + Iso-Risk BrightFunded Frontier."""
from __future__ import annotations

import json
import math
import pickle
import sys
import time
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.bf39_quant_equity_study import OCT10_END, OCT10_START, filter_bf, metrics_pack, run_advanced_portfolio
from research.bf39_quant_equity_v2 import apply_exit_upgrade, cap_per_bar
from research.hf_04_ml_sizing_portfolio_bf import ART_DIR, TS_IS_END, TS_OOS_START, sim_bf_p1_p2

CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
P2_PKL = REPO / "research" / "_hf_02_trades_pool.pkl"
P3_PKL = REPO / "research" / "_hf_03_trades_pool.pkl"
UNI_JSON = REPO / "research" / "brightfunded_delta_universe.json"
OUT_JSON = REPO / "research" / "bf39_quant_equity_v3_report.json"


def main() -> None:
    t0 = time.time()
    uni = json.loads(UNI_JSON.read_text(encoding="utf-8"))
    bf32 = set(uni["bf_crypto_cache"])

    P = pickle.load(CACHE_PKL.open("rb"))
    P2 = pickle.load(P2_PKL.open("rb"))
    P3 = pickle.load(P3_PKL.open("rb"))
    c4, c1, c6, c30 = P["c4"], P["c1"], P["c6"], P["c30"]
    h4_grid = c4["BTC"]["ts"]
    all_days = np.arange(int(h4_grid[0] // 86400), int(h4_grid[-1] // 86400) + 1, dtype=np.int64)
    is_days = all_days[all_days < (TS_IS_END // 86400)]

    lanes = {
        "V10_cap2":     cap_per_bar(filter_bf(P3["V10_4H_both_csc"], bf32), 2),
        "V9_6H1H":      filter_bf(P3["V9_6H1H_E233_F3R"], bf32),
        "L6_BF7_F3R":   filter_bf(P2["L6_UPG_6x_BF7_e4"], bf32),
        "L6_BF7_CUT24": apply_exit_upgrade(filter_bf(P2["L6_UPG_6x_BF7_e4"], bf32), c1, 3600, 240, tp_r=3.5, early_cut_hours=24, early_cut_mfe=0.25),
        "L4_A33_BASE":  filter_bf(P2["L4_A33_S183_base"], bf32),
        "L4_A33_CH2":   apply_exit_upgrade(filter_bf(P2["L4_A33_S183_base"], bf32), c6, 21600, 80, tp_r=8.0, tr_atr=2.0, tr_at=2.5, floor_r=0.0),
        "L1_4H_BASE":   filter_bf(P2["L1_live_4h_mkt030"], bf32),
        "L1_4H_CH4":    apply_exit_upgrade(filter_bf(P2["L1_live_4h_mkt030"], bf32), c30, 1800, 192, tp_r=8.0, tr_atr=4.0, tr_at=2.5, floor_r=1.0),
        "L5_6H_BASE":   filter_bf(P2["L5_CRY_6H_e4_p2"], bf32),
        "L5_6H_CH2":    apply_exit_upgrade(filter_bf(P2["L5_CRY_6H_e4_p2"], bf32), c6, 21600, 80, tp_r=8.0, tr_atr=2.0, tr_at=2.5, floor_r=0.0),
    }

    # Solve strict IS-only Markowitz Tangency weights (inv @ mu_is) with shrinkage 0.35 on 6 lanes
    six = ["V9_6H1H", "L6_BF7_CUT24", "L4_A33_CH2", "L1_4H_CH4", "L5_6H_CH2", "V10_cap2"]
    d_is = {}
    for ln in six:
        s = lanes[ln]
        s_is = s[s["xt"] < TS_IS_END]
        d_is[ln] = pd.Series(s_is["r_real"].to_numpy(float)).groupby(s_is["xt"].to_numpy(np.int64) // 86400).sum().reindex(is_days, fill_value=0.0).to_numpy(float)
    mat = np.column_stack([d_is[n] for n in six])
    cov = np.cov(mat, rowvar=False, ddof=1)
    cov_s = 0.65 * cov + 0.35 * np.diag(np.diag(cov))
    mu = np.maximum(0.001, mat.mean(axis=0))
    raw_t = np.maximum(0.0, np.linalg.pinv(cov_s) @ mu)
    w_t = np.clip(raw_t / max(1e-9, raw_t.sum()), 0.08, 0.28)
    w_t = w_t / w_t.sum()
    w_tang = {n: round(float(v), 4) for n, v in zip(six, w_t)}
    print("Strict IS Tangency Weights:", w_tang, flush=True)

    cands = [
        ("V0_OLD_BASE",
         ["V10_cap2", "L6_BF7_F3R", "L4_A33_BASE", "L1_4H_BASE", "L5_6H_BASE"],
         {"V10_cap2": 0.24, "L6_BF7_F3R": 0.22, "L4_A33_BASE": 0.18, "L1_4H_BASE": 0.20, "L5_6H_BASE": 0.16},
         {"max_dir": 10, "max_total_open": 24, "max_per_bar": 0, "dedup_sym": True}),

        ("V1_UPG5_DIR5",
         ["V10_cap2", "L6_BF7_CUT24", "L4_A33_CH2", "L1_4H_CH4", "L5_6H_CH2"],
         {"V10_cap2": 0.24, "L6_BF7_CUT24": 0.22, "L4_A33_CH2": 0.18, "L1_4H_CH4": 0.20, "L5_6H_CH2": 0.16},
         {"max_dir": 5, "max_total_open": 10, "max_per_bar": 2, "dedup_sym": True}),

        ("V2_ELITE6_EQ_DIR5",
         ["V9_6H1H", "L6_BF7_CUT24", "L4_A33_CH2", "L1_4H_CH4", "L5_6H_CH2", "V10_cap2"],
         {k: 0.1667 for k in six},
         {"max_dir": 5, "max_total_open": 12, "max_per_bar": 2, "dedup_sym": True}),

        ("V3_ELITE6_TANG_DIR5",
         six, w_tang,
         {"max_dir": 5, "max_total_open": 12, "max_per_bar": 2, "dedup_sym": True}),

        ("V4_ELITE6_L5BAL_DIR5",
         ["V9_6H1H", "L6_BF7_CUT24", "L5_6H_CH2", "L4_A33_CH2", "L1_4H_CH4", "V10_cap2"],
         {"V9_6H1H": 0.18, "L6_BF7_CUT24": 0.16, "L5_6H_CH2": 0.18, "L4_A33_CH2": 0.14, "L1_4H_CH4": 0.20, "V10_cap2": 0.14},
         {"max_dir": 5, "max_total_open": 12, "max_per_bar": 2, "dedup_sym": True}),

        ("V5_ELITE6_L5BAL_DIR6",
         ["V9_6H1H", "L6_BF7_CUT24", "L5_6H_CH2", "L4_A33_CH2", "L1_4H_CH4", "V10_cap2"],
         {"V9_6H1H": 0.18, "L6_BF7_CUT24": 0.16, "L5_6H_CH2": 0.18, "L4_A33_CH2": 0.14, "L1_4H_CH4": 0.20, "V10_cap2": 0.14},
         {"max_dir": 6, "max_total_open": 12, "max_per_bar": 2, "dedup_sym": True}),

        ("V6_ELITE6_NODEDUP_D5",
         ["V9_6H1H", "L6_BF7_CUT24", "L5_6H_CH2", "L4_A33_CH2", "L1_4H_CH4", "V10_cap2"],
         {"V9_6H1H": 0.18, "L6_BF7_CUT24": 0.16, "L5_6H_CH2": 0.18, "L4_A33_CH2": 0.14, "L1_4H_CH4": 0.20, "V10_cap2": 0.14},
         {"max_dir": 5, "max_total_open": 12, "max_per_bar": 2, "dedup_sym": False}),
    ]

    print("\n=== V3 STRICT BF32 COMPARISON (TRUE 4H MTM) ===", flush=True)
    print(f"  {'Model':21s} | {'N':>3s} {'PF':>4s} {'stPF':>4s} {'Tot':>5s} {'exO10':>5s} {'OOS':>5s} {'ex3d':>5s} {'IS_Sh':>5s} {'Sh_ex':>5s} {'OO_Sh':>5s} {'Calm':>4s} {'WrstD':>5s} {'MDD_M':>5s} {'DSRx':>4s} {'SPAo':>5s}")
    res = {}; curves = {}
    for nm, prio, wt, kw in cands:
        sel, inc4 = run_advanced_portfolio(lanes, prio, wt, c4=c4, h4_grid=h4_grid, **kw)
        pk = metrics_pack(nm, sel, inc4, all_days, skip_mc=True)
        # Strict IS Sharpe
        s_is = sel[sel["xt"] < TS_IS_END]
        dr_is = pd.Series(s_is["wr"].to_numpy(float)).groupby(s_is["xt"].to_numpy(np.int64) // 86400).sum().reindex(is_days, fill_value=0.0).to_numpy(float)
        sh_is = float(dr_is.mean() / dr_is.std(ddof=1) * math.sqrt(365.0)) if dr_is.std(ddof=1) > 0 else 0.0
        pk["is_sh"] = round(sh_is, 2); pk["weights"] = wt; pk["params"] = kw
        # Sweep BF units 1.2% .. 3.5% to find MAX SAFE UNIT (BrStat <= 1.0% & BrDay == 0.0%)!
        front = {}
        best_safe = None
        for up in (1.2, 1.5, 1.8, 2.0, 2.2, 2.5, 2.8, 3.0, 3.5):
            bf = sim_bf_p1_p2(inc4, unit_pct=up / 100.0, dd_throttle=-0.03, n_mc=6000)
            front[f"u{up:.1f}"] = bf
            if bf["br_day_pct"] <= 0.1 and bf["br_stat_pct"] <= 1.0:
                best_safe = bf
        pk["bf_frontier"] = front
        pk["best_safe_bf"] = best_safe or front["u1.2"]
        res[nm] = pk
        sel_ex = sel[~((sel["xt"] >= OCT10_START) & (sel["xt"] < OCT10_END))].sort_values("xt")
        curves[nm] = (pd.to_datetime(sel_ex["xt"], unit="s", utc=True), np.cumsum(sel_ex["wr"].to_numpy(float)))
        print(f"  {nm:21s} | {pk['n']:3d} {pk['pf']:4.2f} {pk['st_pf']:4.2f} {pk['tot_wR']:+5.1f} {pk['exO10_wR']:+5.1f} {pk['oos_wR']:+5.1f} {pk['oos_ex3d_wR']:+5.1f} {sh_is:5.2f} {pk['sh_ex']:5.2f} {pk['oos_sh']:+5.2f} {pk['calmar']:4.1f} {pk['worst_day_wR']:+5.2f} {pk['mdd_mtm_wR']:+5.2f} {pk['dsr_ex_pct']:4.0f} {pk['spa_oos']:5.3f}", flush=True)

    print("\n=== ISO-RISK BRIGHTFUNDED 2-STEP PASS (MAX SAFE UNIT WITH BrD<=0.1% & BrStat<=1.0%) ===", flush=True)
    for nm, pk in res.items():
        b = pk["best_safe_bf"]
        # Calculate hybrid AM $5k ex-Oct-10 at safe unit with 0.015 or scaled unit
        print(f"  {nm:21s} | SafeUnit={b['unit_pct']:4.2f}% -> P1={b['p1_pass_pct']:4.1f}%({b['p1_med_days']:2d}d, <10d {b['p1_in10d_pct']:.1f}%) P2={b['p2_pass_pct']:4.1f}%({b['p2_med_days']:2d}d) WrstD={b['worst_day_pct']:+5.2f}% MDD={b['mdd_mtm_pct']:+6.2f}% BrD={b['br_day_pct']:.2f}% BrS={b['br_stat_pct']:.2f}%")

    # Save crisp dark-mode equity-curve chart for user visual proof
    plt.style.use("dark_background")
    fig, ax = plt.subplots(figsize=(11, 4.8))
    for nm, col, lw, ls in [
        ("V0_OLD_BASE", "#94a3b8", 1.5, "--"),
        ("V1_UPG5_DIR5", "#60a5fa", 2.0, "-"),
        ("V3_ELITE6_TANG_DIR5", "#fbbf24", 2.0, "-"),
        ("V4_ELITE6_L5BAL_DIR5", "#34d399", 2.4, "-"),
        ("V5_ELITE6_L5BAL_DIR6", "#f472b6", 1.8, ":"),
    ]:
        if nm in curves:
            dt_, y_ = curves[nm]
            pk = res[nm]
            ax.plot(dt_, y_, color=col, lw=lw, ls=ls, label=f"{nm}: {pk['exO10_wR']:+.1f}wR | Sh_ex {pk['sh_ex']:.2f} | MDD {pk['mdd_mtm_wR']:.1f}wR")
    ax.axvline(pd.Timestamp("2026-04-21"), color="#ef4444", ls="--", lw=1.0, label="OOS Start (2026-04-21)")
    ax.set_title("BF32 Strict Equity Curve Improvement (Ex-2025-10-10, TIER_REAL Slippage + Prorated Funding)")
    ax.set_ylabel("Cumulative Portfolio R (wR)")
    ax.legend(fontsize=8.5, loc="upper left"); ax.grid(alpha=0.2)
    fig.tight_layout()
    chart_p = ART_DIR / "bf39_equity_upgrade.png"
    fig.savefig(chart_p, dpi=140); plt.close(fig)

    OUT_JSON.write_text(json.dumps({"elapsed_sec": round(time.time() - t0, 1), "tangency_weights": w_tang, "models": res}, indent=2), encoding="utf-8")
    print(f"\nDONE v3 in {time.time()-t0:.1f}s -> {OUT_JSON} + {chart_p}", flush=True)


if __name__ == "__main__":
    main()
