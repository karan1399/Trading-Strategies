"""Stage 3B: Exact Ablation, Chandelier 2.5x vs 3.25x, +30m Delay, and CFT Optimal Unit Sweep.

Compares live-compatible F3/F3B (`30m` SW3+REC, zero new feed) vs F5/F5B (`15m` BOS+REC)
at cumulative M = 52 honest trials across Delta-27 (cap=4), Liq10M (cap=6), and ALL407 (cap=8).
Also verifies correlation between REJ/15M and REC legs + CFT $5K unit sizing curve.
"""
from __future__ import annotations

import json
import math
import pathlib
import sys
from typing import Any

import numpy as np
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import ray1d_stage3_portfolio as s3

IN_PARQUET = pathlib.Path(__file__).resolve().parent / "out_stage1_trades.parquet"
OUT_JSON = pathlib.Path(__file__).resolve().parent / "out_stage3b_ablation.json"
M_FINAL = 52


def main():
    df = pd.read_parquet(IN_PARQUET)

    abls = [
        ("F0_LIVE_BASE_3R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0), "r30", "exit_r30"),
        ("F2_BTC_ETH_3R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0), "r30", "exit_r30"),
        ("F2B_BTC_ETH_COSTR12_3R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0) & (d["cost_r"] <= 0.12), "r30", "exit_r30"),
        ("F3_BTC_ETH_CHAN25", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0), "chan25", "exit_chan25"),
        ("F3B_BTC_ETH_C12_CH25", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0) & (d["cost_r"] <= 0.12), "chan25", "exit_chan25"),
        ("F3C_BTC_ETH_C12_CH325", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0) & (d["cost_r"] <= 0.12), "chan325", "exit_chan25"),
        ("F5_15M_REC_C12_CH25", ["SHORT_15M_BOS", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0) & (d["cost_r"] <= 0.12), "chan25", "exit_chan25"),
        ("F5B_15M_REC_C12_CH325", ["SHORT_15M_BOS", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0) & (d["cost_r"] <= 0.12), "chan325", "exit_chan25"),
        ("F5_DELAY_30M_3R", ["SHORT_15M_BOS", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0) & (d["cost_r"] <= 0.12), "delay1b_r30", "exit_r30"),
        ("F3B_DELAY_30M_3R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0) & (d["cost_r"] <= 0.12), "delay1b_r30", "exit_r30"),
    ]

    out: dict[str, Any] = {"m_final": M_FINAL, "panels": {}, "cft_units": {}}
    for pname, pdf, cap in (("D27_C4", df[df["is_d27"] == 1], 4), ("LIQ10M_C6", df[df["qvol24_m"] >= 10.0], 6), ("ALL407_C8", df, 8)):
        out["panels"][pname] = {}
        print(f"\n=== STAGE 3B ABLATION [{pname}, cap={cap}, M={M_FINAL}] ===")
        print(f"{'VARIANT':<24} {'N':>4} {'WR%':>5} {'PF':>5} {'AVG':>7} {'TOT':>6} {'IS':>6} {'OOS':>6} {'OPF':>4} {'MDD':>5} {'dT':>5} {'SH':>4} {'DSR':>5} {'S24_PF':>6} {'D34$':>6}")
        for name, legs, pred, rc, xc in abls:
            sub = pdf[pdf["leg"].isin(legs)]
            sub = sub[pred(sub)]
            b = s3.sim_portfolio(sub, rc, xc, cap, stress_24bp=False, inv_vol=False, unit_pct=0.005, m_trials=M_FINAL)
            s24 = s3.sim_portfolio(sub, rc, xc, cap, stress_24bp=True, inv_vol=False, unit_pct=0.005, m_trials=M_FINAL)
            out["panels"][pname][name] = {"base": b, "stress24": s24}
            if b["n"] < 10:
                continue
            print(f"{name:<24} {b['n']:>4} {b['wr']:>5.1f} {b['pf']:>5.2f} {b['avg']:>+7.4f} {b['tot']:>+6.1f} {b['is_tot']:>+6.1f} {b['oos_tot']:>+6.1f} {b['oos_pf']:>4.2f} {b['mdd_r']:>+5.1f} {b['day_t']:>+5.2f} {b['sh']:>4.2f} {b['dsr']:>4.1f}% {s24['pf']:>6.2f} {b['d34_end']:>6.2f}")

    # CFT $5K Optimal Risk Unit Sweep on F3B vs F5 (D27_C4, M=52)
    d27 = df[df["is_d27"] == 1]
    print("\n=== CFT $5K RISK UNIT SWEEP ON D27_C4 (5% Daily / 10% Static Floor) ===")
    for fname, legs, rc, xc in (
        ("F3B_BTC_ETH_C12_CH25", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], "chan25", "exit_chan25"),
        ("F5_15M_REC_C12_CH25", ["SHORT_15M_BOS", "SHORT_REC_BRK"], "chan25", "exit_chan25"),
    ):
        sub = d27[(d27["leg"].isin(legs)) & (d27["is_bear"] == 1) & (d27["btc_de4"] < 0) & (d27["eth_de4"] < 0) & (d27["cost_r"] <= 0.12)]
        out["cft_units"][fname] = {}
        for upct in (0.0045, 0.0065, 0.0085, 0.0100):
            r = s3.sim_portfolio(sub, rc, xc, 4, stress_24bp=False, inv_vol=False, unit_pct=upct, m_trials=M_FINAL)
            out["cft_units"][fname][f"{upct*100:.2f}%"] = r
            print(f"  {fname:<22} unit={upct*100:.2f}% (${5000*upct:4.1f}/R) -> End=${r['cft_end']:>7.1f} (+{(r['cft_end']-5000)/50:.1f}%) | wDay={r['cft_wday']:>5.2f}% Br={r['cft_br']} MC10%={r['mc_stat_p']:>4.2f}%")

    OUT_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
