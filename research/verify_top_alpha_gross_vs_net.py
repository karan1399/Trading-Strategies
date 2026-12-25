"""Round-2 Deep Verification: Separate GROSS alpha from fee drag (cost_r),
isolate NO_PRERUNGS vs STEP4R vs CHAND, test COST_R<=0.10 + BTC_DE233<0 + BUCKET,
and run strict (sym, ts)-aligned 2000x day-clustered CI95 + 20bp stress + monthly win-rate.

CRITICAL CHECK:
  If a feature/ML model only predicts `r_live` (net) and has IC~0 on `r_gross`, it is
  purely measuring fee drag (`cost_r = 10bp / risk_pct`) — still economically real for
  a live filter, NOT directional alpha! We measure BOTH cleanly.
"""
from __future__ import annotations

import math
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import norm, spearmanr
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import RobustScaler

warnings.filterwarnings("ignore")

from study_360_542d_finetune import (
    PURGE, TS_OOS, TS_VAL, extract_dataset, sim_trade, split_mask
)


def dsr_prob(sr: float, n_obs: int, skew: float, kurt: float, n_trials: int) -> float:
    if n_obs < 10 or not np.isfinite(sr): return 0.0
    emc = 0.5772156649
    sr_star = 0.0 if n_trials <= 1 else (
        (1.0 - emc) * norm.ppf(1.0 - 1.0 / n_trials)
        + emc * norm.ppf(1.0 - 1.0 / (n_trials * math.e))
    ) / math.sqrt(n_obs)
    ds = max(1e-9, 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * (sr ** 2))
    return float(norm.cdf((sr - sr_star) * math.sqrt(n_obs - 1) / math.sqrt(ds)))


def main() -> None:
    print("Loading 542d x 48-asset dataset...")
    sdf, _, bars = extract_dataset()
    base = sdf[(sdf["sz288"] > 1.75) & (sdf["vol_z"] >= 1.5) & ((sdf["fund_bp"].isna()) | (sdf["fund_bp"] >= 0.0)) & (sdf["conf_r0b"] > 0.18) & (sdf["btc_r30"] <= 0.8)].copy().reset_index(drop=True)

    PRE = ((1.75, 0.05), (1.50, -0.50))
    STEP4 = ((3.5, 2.50), (2.5, 1.50), (2.0, 0.35))
    # Simulate clean GROSS (0bp, 0 slip) + isolated exit matrix!
    specs = {
        "LIVE_PRE_CHAND":   dict(pre_rungs=PRE,   use_chand=True,  chand_floor_r=0.35, tp_r=6.0),
        "NOPRE_CHAND_035":  dict(pre_rungs=(),    use_chand=True,  chand_floor_r=0.35, tp_r=6.0),
        "NOPRE_CHAND_005":  dict(pre_rungs=(),    use_chand=True,  chand_floor_r=0.05, tp_r=6.0),
        "PRE_STEP4":        dict(pre_rungs=PRE + STEP4, use_chand=False, tp_r=6.0),
        "NOPRE_STEP4":      dict(pre_rungs=STEP4, use_chand=False, tp_r=6.0),
        "NOPRE_PURE_6R":    dict(pre_rungs=(),    use_chand=False, tp_r=6.0),
        "PRE_PURE_6R":      dict(pre_rungs=PRE,   use_chand=False, tp_r=6.0),
    }

    for k, kw in specs.items():
        rg = []; rn10 = []; rn20 = []; xts = []
        for _, row in base.iterrows():
            ts, hi, lo, cl, atr = bars[row["sym"]]
            g, xt = sim_trade(hi, lo, cl, atr, ts, int(row["idx"]), float(row["ep"]), float(row["risk"]), -1, rt_bp=0.0, slip_r=0.0, **kw)
            n10, _ = sim_trade(hi, lo, cl, atr, ts, int(row["idx"]), float(row["ep"]), float(row["risk"]), -1, rt_bp=10.0, slip_r=0.10, **kw)
            n20, _ = sim_trade(hi, lo, cl, atr, ts, int(row["idx"]), float(row["ep"]), float(row["risk"]), -1, rt_bp=20.0, slip_r=0.10, **kw)
            rg.append(g); rn10.append(n10); rn20.append(n20); xts.append(xt)
        base[f"g_{k}"] = rg
        base[f"n10_{k}"] = rn10
        base[f"n20_{k}"] = rn20
        base[f"x_{k}"] = xts

    # Also compute gross for broad pool sdf to test real GROSS vs NET factor ICs!
    g_broad = []
    for _, row in sdf.iterrows():
        ts, hi, lo, cl, atr = bars[row["sym"]]
        g, _ = sim_trade(hi, lo, cl, atr, ts, int(row["idx"]), float(row["ep"]), float(row["risk"]), -1, rt_bp=0.0, slip_r=0.0, pre_rungs=PRE, use_chand=True, chand_floor_r=0.35, tp_r=6.0)
        g_broad.append(g)
    sdf["g_live"] = g_broad

    # 1. GROSS vs NET Factor IC Audit
    print("\n=== 1. GROSS (0bp, 0 slip) vs NET (10bp+0.1R) FACTOR IC ON BROAD POOL (IS+VAL vs FINAL_OOS) ===")
    iv = sdf[sdf["ts"] < TS_OOS]; oo = sdf[split_mask(sdf, "OOS")]
    print(f"{'Factor':15s} | {'NET IC_iv':>9s} {'NET IC_oo':>9s} | {'GROSS IC_iv':>11s} {'GROSS p_iv':>10s} {'GROSS IC_oo':>11s}")
    for f in ["risk_pct", "cost_r", "atr_pct", "conf_ret", "e233_slope", "spk_ret", "d_e233", "btc_de233", "risk_atr", "ret16", "vol_z", "s_vs_l", "bos_bars", "is_wknd"]:
        s_iv = iv[[f, "r_live", "g_live"]].dropna()
        s_oo = oo[[f, "r_live", "g_live"]].dropna()
        ni, _ = spearmanr(s_iv[f], s_iv["r_live"])
        no, _ = spearmanr(s_oo[f], s_oo["r_live"])
        gi, gp = spearmanr(s_iv[f], s_iv["g_live"])
        go, _ = spearmanr(s_oo[f], s_oo["g_live"])
        print(f"{f:15s} | {ni:+9.4f} {no:+9.4f} | {gi:+11.4f} {gp:10.4f} {go:+11.4f}")

    # Test Ridge STRICTLY on GROSS target (no fee-drag shortcut!)
    ml_feats = ["risk_pct", "atr_pct", "conf_ret", "e233_slope", "spk_ret", "d_e233", "btc_de233", "risk_atr", "ret16", "vol_z", "s_vs_l", "bos_bars", "btc_r24h", "ex_act", "liq_qvol_bp", "fund_bp", "is_wknd", "is_ny"]
    def run_ridge(ycol: str, lbl: str):
        Xtr = sdf[split_mask(sdf, "IS")][ml_feats].copy(); med = Xtr.median(); Xtr = Xtr.fillna(med)
        ytr = sdf[split_mask(sdf, "IS")][ycol].to_numpy(float)
        Xva = sdf[split_mask(sdf, "VAL")][ml_feats].fillna(med)
        yva = sdf[split_mask(sdf, "VAL")][ycol].to_numpy(float)
        m = make_pipeline(RobustScaler(), Ridge(alpha=1000.0)).fit(Xtr, ytr)
        pva = m.predict(Xva)
        Xiv = iv[ml_feats].copy(); med2 = Xiv.median(); Xiv = Xiv.fillna(med2)
        yiv = iv[ycol].to_numpy(float)
        Xoo = oo[ml_feats].fillna(med2); yoo = oo[ycol].to_numpy(float)
        m2 = make_pipeline(RobustScaler(), Ridge(alpha=1000.0)).fit(Xiv, yiv)
        poo = m2.predict(Xoo)
        print(f"  Ridge({lbl:5s}) | VAL IC={spearmanr(pva, yva).statistic:+.4f} (top={yva[pva>=np.median(pva)].mean():+.3f}R bot={yva[pva<np.median(pva)].mean():+.3f}R) | OOS IC={spearmanr(poo, yoo).statistic:+.4f} (top={yoo[poo>=np.median(poo)].mean():+.3f}R bot={yoo[poo<np.median(poo)].mean():+.3f}R)")
    print("\n--- Ridge(a=1000) NET vs PURE GROSS TARGET ---")
    run_ridge("r_live", "NET")
    run_ridge("g_live", "GROSS")

    # 2. Isolate NO_PRE vs STEP4 vs CHAND (raw n=1212, exact aligned!)
    print("\n=== 2. ISOLATED EXIT DECOMPOSITION (Champion C base n=1212, 10bp & 20bp RT + 0.10R slip) ===")
    rng = np.random.default_rng(42)
    b_col = "n10_LIVE_PRE_CHAND"
    for k in specs:
        a10 = base[f"n10_{k}"].to_numpy(float)
        a20 = base[f"n20_{k}"].to_numpy(float)
        ag = base[f"g_{k}"].to_numpy(float)
        is_a = base[split_mask(base, "IS")][f"n10_{k}"].to_numpy(float)
        va_a = base[split_mask(base, "VAL")][f"n10_{k}"].to_numpy(float)
        oo_a = base[split_mask(base, "OOS")][f"n10_{k}"].to_numpy(float)
        eq = np.cumsum(a10); mdd = float(np.max(np.maximum.accumulate(np.concatenate([[0.0], eq])) - np.concatenate([[0.0], eq])))
        wr = 100.0 * float(np.mean(a10 > 0))
        d_diff = (base[f"n10_{k}"] - base[b_col]).groupby(base["day"]).sum().to_numpy(float)
        boots = d_diff[rng.integers(0, len(d_diff), size=(2000, len(d_diff)))].sum(axis=1)
        lo, hi = np.percentile(boots, [2.5, 97.5])
        print(f"  {k:17s} | WR={wr:4.1f}% | G={ag.sum():+6.1f}R | N10={a10.sum():+6.1f}R MDD={mdd:5.1f}R | N20={a20.sum():+6.1f}R | IS={is_a.sum():+5.1f} VAL={va_a.sum():+5.1f} OOS={oo_a.sum():+6.1f} | dN10={d_diff.sum():+5.1f} [{lo:+5.1f},{hi:+5.1f}] P={np.mean(boots>0):.3f}")

    # 3. C6 PORTFOLIO CHECK ON ISOLATED EXITS + TOP FILTERS (10bp & 20bp!)
    print("\n=== 3. C6 PORTFOLIO (cap=6, twin dedup) — REALISTIC LIVE CANDIDATES (n_trials=30 DSR) ===")
    def run_c6(df_sub: pd.DataFrame, exit_key: str, lbl: str, cost_lbl: str = "n10"):
        col = f"{cost_lbl}_{exit_key}"; xcol = f"x_{exit_key}"
        open_p = []; keep = []
        for idx, r in df_sub.iterrows():
            open_p = [p for p in open_p if p[0] > r["ts"]]
            if any(p[1] == r["twin"] for p in open_p) or len(open_p) >= 6: continue
            open_p.append((r[xcol], r["twin"])); keep.append(idx)
        p = df_sub.loc[keep].copy()
        a = p[col].to_numpy(float)
        is_a = p[split_mask(p, "IS")][col].to_numpy(float)
        va_a = p[split_mask(p, "VAL")][col].to_numpy(float)
        oo_a = p[split_mask(p, "OOS")][col].to_numpy(float)
        eq = np.cumsum(a); mdd = float(np.max(np.maximum.accumulate(np.concatenate([[0.0], eq])) - np.concatenate([[0.0], eq])))
        pf = float(a[a > 0].sum() / max(1e-9, abs(a[a < 0].sum())))
        dser = p.groupby("day")[col].sum()
        sr = float(dser.mean() / max(1e-9, dser.std(ddof=1)))
        dsr = dsr_prob(sr, len(dser), float(dser.skew()), float(dser.kurtosis() + 3.0), 30)
        # Monthly positive count
        p["ym"] = pd.to_datetime(p["ts"], unit="s", utc=True).dt.strftime("%Y-%m")
        m_pos = int((p.groupby("ym")[col].sum() > 0).sum())
        m_tot = int(p["ym"].nunique())
        print(f"  {lbl:32s} | n={len(a):3d} WR={100*(a>0).mean():4.1f}% tot={a.sum():+6.1f}R PF={pf:4.2f} MDD={mdd:5.1f}R DSR={dsr:.2f} M+={m_pos}/{m_tot} | IS={is_a.sum():+5.1f} VAL={va_a.sum():+5.1f} OOS={oo_a.sum():+5.1f}")
        return dser

    base_c6 = run_c6(base, "LIVE_PRE_CHAND", "C6_LIVE_PRE_CHAND (10bp)")
    s4_c6   = run_c6(base, "NOPRE_STEP4",    "C6_NOPRE_STEP4 (10bp)")
    ps4_c6  = run_c6(base, "PRE_STEP4",      "C6_PRE_STEP4 (10bp)")
    npch_c6 = run_c6(base, "NOPRE_CHAND_035","C6_NOPRE_CHAND_035 (10bp)")
    l2_c6   = run_c6(base, "NOPRE_CHAND_005","C6_NOPRE_CHAND_005 (10bp)")
    cr_c6   = run_c6(base[base["risk_pct"] >= 1.0], "LIVE_PRE_CHAND", "C6_LIVE + RISK>=1% (10bp)")
    crs4_c6 = run_c6(base[base["risk_pct"] >= 1.0], "NOPRE_STEP4",    "C6_NOPRE_STEP4 + RISK>=1% (10bp)")
    mjeq_l  = run_c6(base[base["bucket"].isin(("CRYPTO_MAJ", "EQUITY"))], "LIVE_PRE_CHAND", "C6_LIVE + MAJ/EQ (10bp)")
    mjeq_s4 = run_c6(base[base["bucket"].isin(("CRYPTO_MAJ", "EQUITY"))], "NOPRE_STEP4",    "C6_NOPRE_STEP4 + MAJ/EQ (10bp)")
    combo_b = run_c6(base[(base["risk_pct"] >= 1.0) & (~base["bucket"].isin(("GOLD_MET", "OIL")))], "NOPRE_STEP4", "C6_STEP4+R>=1%+EX_GOIL (10bp)")
    # 20bp stress on top 3
    run_c6(base, "LIVE_PRE_CHAND", "STRESS20: C6_LIVE", "n20")
    run_c6(base, "NOPRE_STEP4",    "STRESS20: C6_NOPRE_STEP4", "n20")
    run_c6(base[base["risk_pct"] >= 1.0], "NOPRE_STEP4", "STRESS20: C6_STEP4+R>=1%", "n20")

    print("\n--- C6 DAILY PAIRED BOOTSTRAP vs C6_LIVE_PRE_CHAND (2000x, 10bp) ---")
    for lbl, sb in [
        ("NOPRE_STEP4 - LIVE", s4_c6),
        ("PRE_STEP4 - LIVE", ps4_c6),
        ("NOPRE_CHAND_035 - LIVE", npch_c6),
        ("NOPRE_CHAND_005 - LIVE", l2_c6),
        ("LIVE+RISK>=1% - LIVE", cr_c6),
        ("STEP4+RISK>=1% - LIVE", crs4_c6),
        ("STEP4+RISK>=1%+EX_GOIL - LIVE", combo_b),
        ("LIVE+MAJ/EQ - LIVE", mjeq_l),
        ("STEP4+MAJ/EQ - LIVE", mjeq_s4),
    ]:
        idx = sorted(set(base_c6.index) | set(sb.index))
        diff = (sb.reindex(idx, fill_value=0.0) - base_c6.reindex(idx, fill_value=0.0)).to_numpy(float)
        boots = diff[rng.integers(0, len(diff), size=(2000, len(diff)))].sum(axis=1)
        lo, hi = np.percentile(boots, [2.5, 97.5])
        print(f"  {lbl:32s} | dR={diff.sum():+6.1f}R | CI95=[{lo:+6.1f}R, {hi:+6.1f}R] | P(dR>0)={np.mean(boots>0):.3f}")

    # 4. Also check 2.0R..6.0R exact difference between PRE_STEP4 and NOPRE_STEP4 + verify risk_pct distribution!
    print("\n=== 4. RISK_PCT < 1.0% BUCKET DIAGNOSTIC (why dropping tight-stop trades helps!) ===")
    for lbl, sub in [("risk_pct < 0.8%", base[base["risk_pct"] < 0.8]),
                     ("0.8% <= risk_pct < 1.0%", base[(base["risk_pct"] >= 0.8) & (base["risk_pct"] < 1.0)]),
                     ("1.0% <= risk_pct < 1.5%", base[(base["risk_pct"] >= 1.0) & (base["risk_pct"] < 1.5)]),
                     ("risk_pct >= 1.5%", base[base["risk_pct"] >= 1.5])]:
        print(f"  {lbl:26s} | n={len(sub):4d} | med_costR={sub['cost_r'].median():.3f} | GROSS={sub['g_LIVE_PRE_CHAND'].sum():+6.1f}R (avg={sub['g_LIVE_PRE_CHAND'].mean():+.3f}) | N10={sub['n10_LIVE_PRE_CHAND'].sum():+6.1f}R (avg={sub['n10_LIVE_PRE_CHAND'].mean():+.3f}) | N20={sub['n20_LIVE_PRE_CHAND'].sum():+6.1f}R")


if __name__ == "__main__":
    main()
