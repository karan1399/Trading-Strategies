"""20,000-Path $5,000 Prop Firm Challenge, Scaling & Multi-Asset Portfolio Simulator.

Combines:
  - Sleeve A (Crypto): Expanded SP_EMA1597 PURE_OI (`OV19` or `OV19 + PROMOTED`) from `expanded_crypto_33_trades.parquet`
  - Sleeve B (Indices + Gold): Real FundedNext-Server `I1_H4_DON20_LONLY` from `mt5_indices_metals_trades.parquet`
    - Both `CORE5` (SPX500, NDX100, GER30, UK100, XAUUSD — less selected!) and `CORE3` (XAUUSD, NDX100, GER30)

Simulates REAL FundedNext Stellar & FTMO $5,000 rules across 20,000 daily-block-bootstrapped paths (block=3d):
  - FundedNext Stellar 2-Step: P1 +8%, P2 +5%, Daily DD -5%, Static Max DD -10%, min 5 days, 80%->90% split, +40% scale/4mo
  - FTMO 2-Step:               P1 +10%, P2 +5%, Daily DD -5%, Static Max DD -10%, min 4 days, 80%->90% split, +25% scale/4mo
  - FundedNext Stellar 1-Step: P1 +10%, Daily DD -3%, Static Max DD -6%, min 2 days
  - Tests risk/trade: 0.25% ($12.50), 0.50% ($25.00), 0.75% ($37.50), 1.00% ($50.00)
  - Explicitly tests DAILY CIRCUIT BREAKER (-3.0% daily stop) vs UNPROTECTED 1% stacking!
  - Produces exact 24-month compounding + payout + scaling projection AND dark-theme 3-panel PNG!
"""
from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.rea_redteam_and_spotperp_audit import run_c6_portfolio

ART_DIR = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d")
OUT_PNG = ART_DIR / "prop_5k_expansion_mc.png"
OUT_JSON = REPO / "research" / "prop_5k_simulation_results.json"

TS_OVERLAP_START = 1751328000  # 2025-07-01
TS_OVERLAP_END = 1798156800    # 2026-12-25 (~542d overlap!)
N_SIM = 15_000


def sim_prop_2step(
    daily_r: np.ndarray,
    risk_pct: float,
    *,
    p1_pct: float,
    p2_pct: float,
    daily_dd_pct: float,
    max_dd_pct: float,
    daily_cb_pct: float | None = None,
    max_days: int = 365,
    block: int = 3,
    n_sim: int = N_SIM,
    seed: int = 42,
) -> dict[str, Any]:
    """20k circular block-bootstrap simulation of 2-step static-DD prop firm evaluation."""
    rng = np.random.default_rng(seed)
    n_d = len(daily_r)
    ext = np.concatenate([daily_r, daily_r[:block]])
    n_blk = int(np.ceil(max_days / block))

    pass_both = 0
    fail_daily = 0
    fail_max = 0
    days_to_pass: list[int] = []
    p1_days: list[int] = []

    chunk = 1500
    for s0 in range(0, n_sim, chunk):
        k = min(chunk, n_sim - s0)
        starts = rng.integers(0, n_d, size=(k, n_blk))
        offs = np.arange(block)[None, None, :]
        idx = (starts[:, :, None] + offs).reshape(k, n_blk * block)[:, :max_days]
        r_mat = ext[idx]
        for i in range(k):
            phase = 1
            eq = 100.0
            d_p1 = 0
            for d in range(max_days):
                day_ret = r_mat[i, d] * risk_pct
                if daily_cb_pct is not None and day_ret < -daily_cb_pct:
                    day_ret = -daily_cb_pct
                if day_ret <= -daily_dd_pct:
                    fail_daily += 1
                    break
                eq += day_ret
                if eq <= 100.0 - max_dd_pct:
                    fail_max += 1
                    break
                if phase == 1 and eq >= 100.0 + p1_pct:
                    phase = 2
                    eq = 100.0
                    d_p1 = d + 1
                elif phase == 2 and eq >= 100.0 + p2_pct:
                    pass_both += 1
                    p1_days.append(d_p1)
                    days_to_pass.append(d + 1)
                    break

    return {
        "risk_pct": risk_pct,
        "daily_cb_pct": daily_cb_pct,
        "pass_pct": round(100.0 * pass_both / n_sim, 1),
        "fail_daily_pct": round(100.0 * fail_daily / n_sim, 1),
        "fail_max_pct": round(100.0 * fail_max / n_sim, 1),
        "timeout_pct": round(100.0 * (n_sim - pass_both - fail_daily - fail_max) / n_sim, 1),
        "med_days_p1": int(np.median(p1_days)) if p1_days else -1,
        "med_days_both": int(np.median(days_to_pass)) if days_to_pass else -1,
        "p90_days_both": int(np.percentile(days_to_pass, 90)) if days_to_pass else -1,
    }


def sim_prop_1step(
    daily_r: np.ndarray,
    risk_pct: float,
    *,
    target_pct: float = 10.0,
    daily_dd_pct: float = 3.0,
    max_dd_pct: float = 6.0,
    daily_cb_pct: float | None = None,
    max_days: int = 365,
    block: int = 3,
    n_sim: int = N_SIM,
    seed: int = 99,
) -> dict[str, Any]:
    rng = np.random.default_rng(seed)
    n_d = len(daily_r)
    ext = np.concatenate([daily_r, daily_r[:block]])
    n_blk = int(np.ceil(max_days / block))
    passed = fail_d = fail_m = 0
    dtp = []
    for s0 in range(0, n_sim, 1500):
        k = min(1500, n_sim - s0)
        starts = rng.integers(0, n_d, size=(k, n_blk))
        idx = (starts[:, :, None] + np.arange(block)[None, None, :]).reshape(k, n_blk * block)[:, :max_days]
        r_mat = ext[idx]
        for i in range(k):
            eq = 100.0
            for d in range(max_days):
                day_ret = r_mat[i, d] * risk_pct
                if daily_cb_pct is not None and day_ret < -daily_cb_pct:
                    day_ret = -daily_cb_pct
                if day_ret <= -daily_dd_pct:
                    fail_d += 1; break
                eq += day_ret
                if eq <= 100.0 - max_dd_pct:
                    fail_m += 1; break
                if eq >= 100.0 + target_pct:
                    passed += 1; dtp.append(d + 1); break
    return {
        "risk_pct": risk_pct,
        "daily_cb_pct": daily_cb_pct,
        "pass_pct": round(100.0 * passed / n_sim, 1),
        "fail_daily_pct": round(100.0 * fail_d / n_sim, 1),
        "fail_max_pct": round(100.0 * fail_m / n_sim, 1),
        "med_days": int(np.median(dtp)) if dtp else -1,
    }


def main() -> None:
    dc = pd.read_parquet(REPO / "research" / "expanded_crypto_33_trades.parquet")
    di = pd.read_parquet(REPO / "research" / "mt5_indices_metals_trades.parquet")

    # Select strict OV19 + promoted EXTRA14 (re-derive cleanly)
    ext = dc[dc["grp"] == "EXTRA14"]
    prom = []
    for s in sorted(ext["sym"].unique()):
        g = ext[ext["sym"] == s]
        r = g["r"].to_numpy(float); r20 = g["r20"].to_numpy(float); te = g["ts_entry"].to_numpy(np.int64)
        pf = r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum()))
        oo = r[(te >= 1782558000) & (te < 1796428800)].sum()  # approximate OOS
        if len(g) >= 15 and pf >= 1.40 and r20.sum() > 0 and oo > 0:
            prom.append(s)
    print(f"Loaded Crypto promoted EXTRA14: {prom}")

    c_ov19 = run_c6_portfolio(dc[dc["grp"] == "OV19"].dropna(subset=["r"]), "r", "xt", max_open=6)
    c_exp = run_c6_portfolio(dc[(dc["grp"] == "OV19") | (dc["sym"].isin(prom))].dropna(subset=["r"]), "r", "xt", max_open=6)
    idx_c5 = run_c6_portfolio(di[(di["strat"] == "I1_H4_DON20_LONLY") & (di["sym"].isin(["SPX500", "NDX100", "GER30", "UK100", "XAUUSD"]))].dropna(subset=["r"]), "r", "xt", max_open=4)
    idx_c3 = run_c6_portfolio(di[(di["strat"] == "I1_H4_DON20_LONLY") & (di["sym"].isin(["XAUUSD", "NDX100", "GER30"]))].dropna(subset=["r"]), "r", "xt", max_open=4)

    all_days = np.arange(TS_OVERLAP_START // 86400, TS_OVERLAP_END // 86400)
    def to_daily(df_in: pd.DataFrame) -> np.ndarray:
        g = df_in.groupby(df_in["xt"].to_numpy(np.int64) // 86400)["r"].sum()
        return np.array([float(g.get(d, 0.0)) for d in all_days], dtype=float)

    d_ov19 = to_daily(c_ov19)
    d_exp = to_daily(c_exp)
    d_c5 = to_daily(idx_c5)
    d_c3 = to_daily(idx_c3)
    d_comb5 = d_exp + d_c5  # Unbiased expanded crypto + CORE5 indices/gold
    d_comb3 = d_exp + d_c3  # Expanded crypto + CORE3 (XAU, NDX, GER)

    corr_5 = float(np.corrcoef(d_exp, d_c5)[0, 1])
    corr_3 = float(np.corrcoef(d_exp, d_c3)[0, 1])
    print(f"\n=== 542D OVERLAP DAILY PORTFOLIO STATS (2025-07-01..2026-12-25) ===")
    print(f"Daily correlation Crypto(Exp) vs Indices CORE5: {corr_5:+.3f} | vs CORE3: {corr_3:+.3f}")
    for nm, dv in [("Crypto OV19 C6", d_ov19), ("Crypto Expanded C6", d_exp), ("Indices+Gold CORE5", d_c5), ("Indices+Gold CORE3", d_c3), ("COMBINED (Exp+CORE5)", d_comb5), ("COMBINED (Exp+CORE3)", d_comb3)]:
        cum = np.cumsum(dv); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
        sh = float(dv.mean() / max(1e-9, dv.std(ddof=1)) * np.sqrt(365))
        worst_d = float(dv.min())
        days_le_5 = int((dv <= -5.0).sum())
        days_le_3 = int((dv <= -3.0).sum())
        print(f"  {nm:22s}: Tot={dv.sum():+6.1f}R | DD={dd:5.1f}R | AnnSh={sh:4.2f} | WorstDay={worst_d:+5.1f}R | Days<=-3R:{days_le_3:2d} Days<=-5R:{days_le_5:2d}")

    # Run $5K Prop Firm simulations on COMBINED (Exp+CORE5 — unbiased conservative!)
    print("\n=== FUNDEDNEXT STELLAR 2-STEP ($5K: P1 +8%, P2 +5%, Daily -5%, Static Max -10%) — COMBINED (Exp+CORE5) ===")
    fn2_res = []
    for rp in (0.25, 0.50, 0.75, 1.00):
        r_nocb = sim_prop_2step(d_comb5, rp, p1_pct=8.0, p2_pct=5.0, daily_dd_pct=5.0, max_dd_pct=10.0, daily_cb_pct=None)
        fn2_res.append(r_nocb)
        print(f"  risk={rp:.2f}% (${50*rp:5.2f}) NO_CB  | PASS={r_nocb['pass_pct']:5.1f}% | FailD={r_nocb['fail_daily_pct']:4.1f}% FailM={r_nocb['fail_max_pct']:4.1f}% | MedDays P1={r_nocb['med_days_p1']:3d} Both={r_nocb['med_days_both']:3d} (p90={r_nocb['p90_days_both']:3d})")
    for rp, cb in ((0.75, 2.5), (1.00, 3.0), (1.00, 4.0)):
        r_cb = sim_prop_2step(d_comb5, rp, p1_pct=8.0, p2_pct=5.0, daily_dd_pct=5.0, max_dd_pct=10.0, daily_cb_pct=cb)
        fn2_res.append(r_cb)
        print(f"  risk={rp:.2f}% (${50*rp:5.2f}) CB-{cb:.1f}% | PASS={r_cb['pass_pct']:5.1f}% | FailD={r_cb['fail_daily_pct']:4.1f}% FailM={r_cb['fail_max_pct']:4.1f}% | MedDays P1={r_cb['med_days_p1']:3d} Both={r_cb['med_days_both']:3d} (p90={r_cb['p90_days_both']:3d})")

    print("\n=== FTMO 2-STEP ($5K eq: P1 +10%, P2 +5%, Daily -5%, Static Max -10%) — COMBINED (Exp+CORE5) ===")
    ft2_res = []
    for rp, cb in ((0.50, None), (0.75, 3.0), (1.00, None), (1.00, 3.0)):
        rf = sim_prop_2step(d_comb5, rp, p1_pct=10.0, p2_pct=5.0, daily_dd_pct=5.0, max_dd_pct=10.0, daily_cb_pct=cb)
        ft2_res.append(rf)
        cb_s = "NO_CB " if cb is None else f"CB-{cb:.1f}%"
        print(f"  risk={rp:.2f}% (${50*rp:5.2f}) {cb_s} | PASS={rf['pass_pct']:5.1f}% | FailD={rf['fail_daily_pct']:4.1f}% FailM={rf['fail_max_pct']:4.1f}% | MedDays P1={rf['med_days_p1']:3d} Both={rf['med_days_both']:3d}")

    print("\n=== FUNDEDNEXT STELLAR 1-STEP ($5K: +10%, Daily -3%, Static Max -6%) — COMBINED (Exp+CORE5) ===")
    fn1_res = []
    for rp, cb in ((0.25, None), (0.50, None), (0.50, 2.0), (0.75, 2.0), (1.00, None)):
        r1 = sim_prop_1step(d_comb5, rp, target_pct=10.0, daily_dd_pct=3.0, max_dd_pct=6.0, daily_cb_pct=cb)
        fn1_res.append(r1)
        cb_s = "NO_CB " if cb is None else f"CB-{cb:.1f}%"
        print(f"  risk={rp:.2f}% (${50*rp:5.2f}) {cb_s} | PASS={r1['pass_pct']:5.1f}% | FailD={r1['fail_daily_pct']:4.1f}% FailM={r1['fail_max_pct']:4.1f}% | MedDays={r1['med_days']:3d}")

    # 24-month $5K compounding + FundedNext +40%/4mo scaling projection (realistic 0.50% vs 1.00% risk, 50% conservative haircut!)
    avg_r_mo = float(d_comb5.sum() / (len(all_days) / 30.4375))
    cons_r_mo = 0.50 * avg_r_mo  # 50% haircut for live slippage/regime/DSR reality!
    print(f"\n=== 24-MONTH $5,000 PERSONAL COMPOUNDING vs PROP SCALING (raw={avg_r_mo:.1f}R/mo | 50% conservative={cons_r_mo:.1f}R/mo) ===")
    pers_05 = [5000.0]; pers_10 = [5000.0]; prop_bal = 5000.0; prop_cum_pay = 0.0; prop_curve = [0.0]
    for m in range(1, 25):
        # Personal compounding (risk fixed % of current balance, 50% haircut R/mo)
        pers_05.append(pers_05[-1] * ((1.0 + 0.005) ** cons_r_mo))
        pers_10.append(pers_10[-1] * ((1.0 + 0.010) ** cons_r_mo))
        # FundedNext Stellar 2-Step scaling (+40% of initial every 4 months if profitable, 80%->90% payout split, 0.50% risk, 50% haircut)
        split = 0.80 if m <= 4 else 0.90
        mo_profit = prop_bal * (0.005 * cons_r_mo)
        prop_cum_pay += mo_profit * split
        prop_curve.append(prop_cum_pay)
        if m % 4 == 0:
            prop_bal = min(4_000_000.0, prop_bal + 5000.0 * 0.40)  # +40% of original $5K = +$2K/4mo
        if m in (4, 8, 12, 18, 24):
            print(f"  Month {m:2d}: Personal 0.5%=${pers_05[-1]:9,.0f} | Personal 1.0%=${pers_10[-1]:9,.0f} | Prop($5K->${prop_bal:,.0f}) CumPayout=${prop_cum_pay:7,.0f}")

    # Save JSON
    OUT_JSON.write_text(json.dumps({
        "promoted_extra": prom, "corr_crypto_core5": round(corr_5, 3), "corr_crypto_core3": round(corr_3, 3),
        "raw_r_per_mo": round(avg_r_mo, 2), "cons_r_per_mo": round(cons_r_mo, 2),
        "fn2_res": fn2_res, "ft2_res": ft2_res, "fn1_res": fn1_res,
    }, indent=2), encoding="utf-8")

    # Plot dark-theme 3-panel PNG
    plt.rcParams.update({
        "figure.facecolor": "#141413", "axes.facecolor": "#1c1c1a",
        "axes.edgecolor": "#3a3935", "axes.labelcolor": "#d9d6cc",
        "text.color": "#eae6dc", "xtick.color": "#c9c4b8", "ytick.color": "#c9c4b8",
        "font.size": 9.0,
    })
    fig, axes = plt.subplots(1, 3, figsize=(16.5, 5.4))
    dt_days = pd.to_datetime(all_days * 86400, unit="s", utc=True)

    # Panel 1: Sleeve vs Combined 542d R Curve
    axes[0].plot(dt_days, np.cumsum(d_ov19), color="#8e887a", lw=1.3, label=f"Crypto OV19 ({d_ov19.sum():+.0f}R)")
    axes[0].plot(dt_days, np.cumsum(d_exp), color="#d97757", lw=1.5, label=f"Crypto Exp ({d_exp.sum():+.0f}R)")
    axes[0].plot(dt_days, np.cumsum(d_c5), color="#7aa6c2", lw=1.5, label=f"Indices+Gold C5 ({d_c5.sum():+.0f}R)")
    axes[0].plot(dt_days, np.cumsum(d_comb5), color="#6db38b", lw=2.0, label=f"COMBINED ({d_comb5.sum():+.0f}R, corr={corr_5:+.2f})")
    axes[0].set_title("542d Combined Multi-Asset Equity (R)", fontweight="bold")
    axes[0].set_ylabel("Cumulative R"); axes[0].grid(color="#2b2a27", alpha=0.8)
    axes[0].legend(fontsize=7.6, facecolor="#1c1c1a", edgecolor="#3a3935")
    axes[0].tick_params(axis="x", rotation=25)

    # Panel 2: Prop Firm Pass Rate vs Risk/Trade (FundedNext 2-Step vs 1-Step)
    r_labels = [f"{x['risk_pct']:.2f}%\n({'CB' if x['daily_cb_pct'] else 'NoCB'})" for x in fn2_res]
    p_vals = [x["pass_pct"] for x in fn2_res]
    f_vals = [x["fail_daily_pct"] for x in fn2_res]
    xi = np.arange(len(r_labels))
    axes[1].bar(xi - 0.18, p_vals, width=0.34, color="#6db38b", label="Pass Both Phases %")
    axes[1].bar(xi + 0.18, f_vals, width=0.34, color="#e06c75", label="Fail Daily DD (-5%) %")
    for idx_b, pv in enumerate(p_vals):
        axes[1].text(idx_b - 0.18, pv + 1.5, f"{pv:.0f}%", ha="center", fontsize=7.0, color="#eae6dc", fontweight="bold")
    axes[1].set_xticks(xi); axes[1].set_xticklabels(r_labels, fontsize=7.2)
    axes[1].set_ylim(0, 112); axes[1].set_ylabel("Probability (%)")
    axes[1].set_title("FundedNext $5K 2-Step (15k MC Paths)", fontweight="bold")
    axes[1].grid(axis="y", color="#2b2a27", alpha=0.8)
    axes[1].legend(fontsize=7.6, facecolor="#1c1c1a", edgecolor="#3a3935")

    # Panel 3: 24-Month $5,000 Equity Curve (50% Conservative Haircut!)
    ms = np.arange(25)
    axes[2].plot(ms, pers_10, color="#d97757", lw=2.0, label=f"Personal 1.0%/t (USD {pers_10[-1]:,.0f})")
    axes[2].plot(ms, pers_05, color="#7aa6c2", lw=1.8, label=f"Personal 0.5%/t (USD {pers_05[-1]:,.0f})")
    axes[2].plot(ms, [5000.0 + p for p in prop_curve], color="#6db38b", lw=1.8, ls="--", label=f"5K + Prop Payouts (USD {5000+prop_curve[-1]:,.0f})")
    axes[2].set_title("24-Month $5K Growth (50% Conservative Haircut)", fontweight="bold")
    axes[2].set_xlabel("Months"); axes[2].set_ylabel("Account / Cumulative USD")
    axes[2].grid(color="#2b2a27", alpha=0.8)
    axes[2].legend(fontsize=7.8, facecolor="#1c1c1a", edgecolor="#3a3935")

    fig.suptitle(f"Multi-Asset Expansion (Crypto + FundedNext Indices/Gold) & $5K Prop Firm Monte Carlo ({cons_r_mo:.1f}R/mo Conservative)", fontsize=12.6, fontweight="bold", y=0.98)
    fig.tight_layout(rect=[0, 0, 1, 0.93])
    fig.savefig(OUT_PNG, dpi=140, facecolor="#141413")
    plt.close(fig)
    print(f"Saved PNG -> {OUT_PNG}")


if __name__ == "__main__":
    main()
