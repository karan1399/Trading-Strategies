"""Forensic Reverse-Engineering of >2R Reversal Winners vs -1R Losers + ExtraTrees Inspection."""
from __future__ import annotations

import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import mannwhitneyu, spearmanr
from sklearn.ensemble import ExtraTreesClassifier, RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.inspection import permutation_importance
from sklearn.pipeline import make_pipeline
from sklearn.tree import DecisionTreeClassifier, export_text

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
PARQUET = REPO / "research" / "reversal_events_22a_522d.parquet"

TS_VAL = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS = int(pd.Timestamp("2026-08-01T00:00:00Z").timestamp())
PURGE = 12 * 3600


def mstats(df: pd.DataFrame, col: str = "r_utr") -> str:
    s = df.dropna(subset=[col])
    if len(s) == 0:
        return "n=   0"
    r = s[col].to_numpy(float)
    r2 = s["r_s2r"].dropna().to_numpy(float)
    gw = r[r > 0].sum(); gl = abs(r[r < 0].sum())
    pf = gw / gl if gl > 1e-9 else 99.0
    return f"n={len(r):4d} WR={100*(r>0).mean():4.1f}%(2R:{100*(r2>0).mean():4.1f}%) avg={r.mean():+.3f}R PF={pf:4.2f} tot={r.sum():+6.1f}R"


def main() -> None:
    df = pd.read_parquet(PARQUET)
    df["spk_2h"] = df["ts_spk"] // 7200
    df["wave_cnt"] = df.groupby(["bos_tf", "side", "spk_2h"])["sym"].transform("nunique")
    df["conf_flip_s"] = np.where(df["side"] == "short", -df["conf_d_imb"], df["conf_d_imb"])
    df["vwap_ext"] = np.where(df["side"] == "short", df["hi_vwz"], -df["lo_vwz"])

    feat_cols = [
        "liq_z", "opp_liq_z", "s_vs_l", "ex_cnt", "vol_z", "d_e233", "rsi",
        "vwap_z_spk", "hi_vwz", "lo_vwz", "vwap_ext", "spk_wick", "spk_body_eff", "spk_clv",
        "spk_rev_color", "spk_rng_atr", "sweep24", "sweep12", "new_ext24", "new_ext48",
        "ret4", "ret16", "ret48", "fund_bp", "d_imb_spk", "cvd_div12", "cvd_div24",
        "cvd_div48", "intra_cvd_div", "cvd_z24_15", "poc_trapped", "fp_any", "fp_div",
        "fp_abs", "fp_trap", "fp_imb_rev", "vpin_rk", "avg_sz_rk", "oi_chg1", "oi_chg4",
        "oi_chg8", "top_ls", "glob_ls", "tkr_ls", "smart_div4", "btc_r30", "btc_r4h",
        "btc_de233", "mkt_imb24", "bos_bars", "risk_pct", "cost_r", "conf_d_imb",
        "conf_flip_s", "conf_oi1", "conf_tkr", "conf_be", "conf_r0b", "wave_cnt", "is_maj", "is_tradfi",
    ]
    feat_cols = [c for c in feat_cols if c in df.columns]

    is_df = df[df["ts_entry"] < TS_VAL]
    va_df = df[(df["ts_entry"] >= TS_VAL + PURGE) & (df["ts_entry"] < TS_OOS)]
    oo_df = df[df["ts_entry"] >= TS_OOS + PURGE]

    # 1. Inspect ExtraT_d4 on 30M SHORT and 5M SHORT -> Permutation importance on VAL + Frozen OOS test!
    for btf, sd in [("30m", "short"), ("5m", "short")]:
        tr = is_df[(is_df["bos_tf"] == btf) & (is_df["side"] == sd)].dropna(subset=["r_utr", "r_s2r"])
        va = va_df[(va_df["bos_tf"] == btf) & (va_df["side"] == sd)].dropna(subset=["r_utr", "r_s2r"])
        oo = oo_df[(oo_df["bos_tf"] == btf) & (oo_df["side"] == sd)].dropna(subset=["r_utr", "r_s2r"])

        X_tr, y_tr = tr[feat_cols].to_numpy(float), (tr["r_utr"].to_numpy(float) > 0).astype(int)
        X_va, y_va = va[feat_cols].to_numpy(float), (va["r_utr"].to_numpy(float) > 0).astype(int)
        X_oo = oo[feat_cols].to_numpy(float)

        et = make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True), ExtraTreesClassifier(n_estimators=200, max_depth=4, min_samples_leaf=60, random_state=42, n_jobs=-1))
        et.fit(X_tr, y_tr)
        p_va = et.predict_proba(X_va)[:, 1]
        p_oo = et.predict_proba(X_oo)[:, 1]
        ic_va = float(spearmanr(p_va, va["r_utr"].to_numpy(float)).statistic)
        ic_oo = float(spearmanr(p_oo, oo["r_utr"].to_numpy(float)).statistic)

        print(f"\n=== ExtraT_d4 ({btf.upper()} {sd.upper()}) | VAL IC={ic_va:+.4f} | UNTOUCHED FINAL_OOS IC={ic_oo:+.4f} ===")
        for pct in (80, 90, 95, 98, 99):
            thr = float(np.percentile(p_va, pct))
            sv = va[p_va >= thr]
            so = oo[p_oo >= thr]
            so20 = so.dropna(subset=["r_utr20"])
            print(f"  Top {100-pct:2d}% (thr={thr:.3f}) | VAL: {mstats(sv)} | OOS: {mstats(so)} | 20bp OOS avg={so20['r_utr20'].mean():+.3f}R WR={100*(so20['r_utr20']>0).mean():.1f}%")

        # Check what top features drive ExtraT_d4 on VAL via permutation importance
        imp = permutation_importance(et, X_va, y_va, n_repeats=5, random_state=42, n_jobs=-1)
        order = np.argsort(imp.importances_mean)[::-1][:15]
        print("  Top 15 Permutation Importances on VAL:")
        for idx in order:
            fc = feat_cols[idx]
            rho = float(spearmanr(va[fc], p_va, nan_policy="omit").statistic)
            print(f"    {fc:15s}: perm={imp.importances_mean[idx]:+.5f} | corr_with_pred={rho:+.3f}")

        # Show DecisionTree path for both 30m and 5m
        dt = make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True), DecisionTreeClassifier(max_depth=3, min_samples_leaf=120, random_state=42))
        dt.fit(X_tr, y_tr)
        print(f"\n  {btf.upper()} SHORT DecisionTree (IS-fit, depth=3):")
        print(export_text(dt.named_steps["decisiontreeclassifier"], feature_names=feat_cols, max_depth=3))

    # 2. Direct Winner (>=2R) vs Loser (-1R) Forensic Comparison in IS+VAL (30m & 5m)
    iv = pd.concat([is_df, va_df], ignore_index=True)
    for btf, sd in [("30m", "short"), ("30m", "long"), ("5m", "short")]:
        sub = iv[(iv["bos_tf"] == btf) & (iv["side"] == sd)].dropna(subset=["r_s2r"])
        win = sub[sub["r_s2r"] > 0]
        los = sub[sub["r_utr"] < 0]
        print(f"\n=== FORENSIC ANATOMY: {btf.upper()} {sd.upper()} (IS+VAL: WIN_2R n={len(win)} vs LOSS_UTR n={len(los)}) ===")
        diffs = []
        for fc in feat_cols:
            w = win[fc].dropna().to_numpy(float)
            l = los[fc].dropna().to_numpy(float)
            if len(w) < 100 or len(l) < 100: continue
            sd_pool = math.sqrt(0.5 * (np.var(w) + np.var(l)))
            if sd_pool <= 1e-12: continue
            d_cohen = (np.mean(w) - np.mean(l)) / sd_pool
            diffs.append((abs(d_cohen), fc, d_cohen, float(np.median(w)), float(np.median(l))))
        for _, fc, dc, mw, ml in sorted(diffs, reverse=True)[:15]:
            print(f"  {fc:15s}: Cohen_d={dc:+.3f} | med_WIN2R={mw:+.4f} vs med_LOSS={ml:+.4f}")


if __name__ == "__main__":
    main()
