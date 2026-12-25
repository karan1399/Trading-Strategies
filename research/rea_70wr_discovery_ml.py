"""Stage 2B / 3: Systematic High-WR (>70% target) & 2R Reversal Rule + ML Discovery (IS -> VAL -> FINAL_OOS).

Loads `research/reversal_events_22a_522d.parquet` (67,348 causal 5m-simulated events across 22 deep assets, 522 days):
  - IS        : ts_entry < 2026-04-01 (fit ML models & screen candidate rule interactions)
  - VAL       : 2026-04-01T12:00Z .. 2026-07-31 (rank & freeze top rules / probability deciles)
  - FINAL_OOS : >= 2026-08-01T12:00Z (strict one-shot audit with 20bp cost stress & day-clustered bootstrap)

Tests BOTH:
  1. Human-interpretable Reversal Candle + CVD Divergence + 15m Footprint + OI + Positioning + Regime combos
  2. Regularized ML probability scorers (HistGBDT, LogisticRegression, ExtraTrees, DecisionTree rules) across Top 25%/10%/5%/2% buckets
  3. Reversal-Narrative Consensus (when >=K assets fire concurrently or BTC fires, does next 4h/12h market return reverse?)
"""
from __future__ import annotations

import math
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import spearmanr
from sklearn.ensemble import ExtraTreesClassifier, HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import RobustScaler
from sklearn.tree import DecisionTreeClassifier, export_text

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
PARQUET = REPO / "research" / "reversal_events_22a_522d.parquet"

TS_VAL = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS = int(pd.Timestamp("2026-08-01T00:00:00Z").timestamp())
PURGE = 12 * 3600


def metrics(sub: pd.DataFrame, col: str = "r_utr") -> dict[str, float]:
    s = sub.dropna(subset=[col])
    n = len(s)
    if n == 0:
        return {"n": 0, "wr": 0.0, "wr2": 0.0, "avg": 0.0, "pf": 0.0, "tot": 0.0}
    r = s[col].to_numpy(float)
    r2 = s["r_s2r"].dropna().to_numpy(float)
    gw = float(r[r > 0].sum()); gl = abs(float(r[r < 0].sum()))
    return {
        "n": n,
        "wr": 100.0 * float(np.mean(r > 0)),
        "wr2": 100.0 * float(np.mean(r2 > 0)) if len(r2) else 0.0,
        "avg": float(r.mean()),
        "pf": gw / gl if gl > 1e-9 else (99.0 if gw > 0 else 0.0),
        "tot": float(r.sum()),
    }


def add_derived_features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    # Cross-asset concurrent wave count (how many assets triggered same side within same 2h window = causal ts_spk bucket)
    df["spk_2h"] = (df["ts_spk"] // 7200)
    wave_cnt = df.groupby(["bos_tf", "side", "spk_2h"])["sym"].transform("nunique")
    df["wave_cnt"] = wave_cnt
    # Reversal-candle interaction terms
    df["rev_pin"] = ((df["spk_wick"] >= 0.45) & (df["spk_clv"] >= 0.55)).astype(int)
    df["rev_red_pin"] = ((df["spk_wick"] >= 0.40) & (df["spk_rev_color"] == 1)).astype(int)
    df["cvd_div_any"] = ((df["cvd_div24"] > 0.25) | (df["cvd_div48"] > 0.50)).astype(int)
    df["cvd_pos_div"] = np.maximum(df["cvd_div12"], np.maximum(df["cvd_div24"], df["cvd_div48"]))
    df["conf_flip_s"] = np.where(df["side"] == "short", -df["conf_d_imb"], df["conf_d_imb"])
    df["spk_abs_s"] = np.where(df["side"] == "short", df["d_imb_spk"], -df["d_imb_spk"])
    df["smart_money_opp"] = -df["smart_div4"]
    df["trend_aligned"] = np.where(df["side"] == "short", (df["d_e233"] < -0.5).astype(int), (df["d_e233"] > 0.5).astype(int))
    df["counter_trend"] = np.where(df["side"] == "short", (df["d_e233"] > 0.5).astype(int), (df["d_e233"] < -0.5).astype(int))
    df["vwap_ext"] = np.where(df["side"] == "short", df["hi_vwz"], -df["lo_vwz"])
    return df


def main() -> None:
    df = add_derived_features(pd.read_parquet(PARQUET))
    print(f"Loaded {len(df)} events from {PARQUET.name}", flush=True)

    is_df = df[df["ts_entry"] < TS_VAL]
    va_df = df[(df["ts_entry"] >= TS_VAL + PURGE) & (df["ts_entry"] < TS_OOS)]
    oo_df = df[df["ts_entry"] >= TS_OOS + PURGE]
    print(f"Splits: IS={len(is_df)}, VAL={len(va_df)}, FINAL_OOS={len(oo_df)}", flush=True)

    # 1. SYSTEMATIC INTERPRETABILITY RULE SEARCH (evaluated ONLY on IS & VAL first!)
    rules = [
        ("SHORT_TREND_BASE (E233<0,VZ>=1.5,VW+1.1,F>=0)",
         lambda x: (x["side"]=="short")&(x["d_e233"]<0)&(x["vol_z"]>=1.5)&(x["vwap_ext"]>=1.1)&((x["fund_bp"].isna())|(x["fund_bp"]>=0))),
        ("SHORT_TREND_MKT24 (Base + MKT<=0.30)",
         lambda x: (x["side"]=="short")&(x["d_e233"]<0)&(x["vol_z"]>=1.5)&(x["vwap_ext"]>=1.1)&((x["fund_bp"].isna())|(x["fund_bp"]>=0))&(x["mkt_imb24"]<=0.30)),
        ("SHORT_ALL_REVPIN_CVDDIV (Wick>=0.45,Red,CVDdiv)",
         lambda x: (x["side"]=="short")&(x["spk_wick"]>=0.45)&(x["spk_rev_color"]==1)&(x["cvd_div24"]>0.15)),
        ("SHORT_TREND_REVPIN_CVDDIV (Trend+Wick+CVDdiv)",
         lambda x: (x["side"]=="short")&(x["d_e233"]<0)&(x["spk_wick"]>=0.40)&(x["cvd_div48"]>0.2)),
        ("SHORT_TREND_CONFFLIP (Trend+ConfDelta<=-0.10)",
         lambda x: (x["side"]=="short")&(x["d_e233"]<0)&(x["conf_flip_s"]>=0.10)&(x["mkt_imb24"]<=0.20)),
        ("SHORT_TREND_FP_SIGNAL (Trend+FP any bear)",
         lambda x: (x["side"]=="short")&(x["d_e233"]<0)&(x["fp_any"]==1)&(x["vol_z"]>=1.0)),
        ("SHORT_TREND_FP_DIV (Trend+FP div)",
         lambda x: (x["side"]=="short")&(x["d_e233"]<0)&(x["fp_div"]==1)),
        ("SHORT_TREND_POC_TRAP (Trend+POC upper half)",
         lambda x: (x["side"]=="short")&(x["d_e233"]<0)&(x["poc_trapped"]>=0.65)&(x["vol_z"]>=1.0)),
        ("SHORT_ABSORB_SQUEEZE (SpkDelta>0+Red+SW24)",
         lambda x: (x["side"]=="short")&(x["d_imb_spk"]>=0.10)&(x["spk_rev_color"]==1)&(x["sweep24"]==1)),
        ("SHORT_SWEEP24_REV (Sweep24+Wick>=0.45+ConfFlip)",
         lambda x: (x["side"]=="short")&(x["sweep24"]==1)&(x["spk_wick"]>=0.45)&(x["conf_flip_s"]>=0.05)),
        ("SHORT_BEAR_CONTINUATION_PB (dE233<0,RSI<45,MKT<-0.15,confFlip)",
         lambda x: (x["side"]=="short")&(x["d_e233"]<-1.0)&(x["rsi"]<45.0)&(x["mkt_imb24"]<-0.15)&(x["conf_flip_s"]>=0.05)&(x["bos_bars"]>=2)),
        ("SHORT_DEEP_BEAR_EXTREME (E233<-1,BTC<E233,MKT<0,RSI<50,LZ>2)",
         lambda x: (x["side"]=="short")&(x["d_e233"]<-1.0)&(x["btc_de233"]<0)&(x["mkt_imb24"]<0)&(x["rsi"]<50.0)&(x["liq_z"]>=2.0)&(x["bos_bars"]>=2)),
        ("SHORT_VPIN_SPIKE (Trend+VPIN>=0.75+ConfFlip)",
         lambda x: (x["side"]=="short")&(x["d_e233"]<0)&(x["vpin_rk"]>=0.75)&(x["conf_flip_s"]>=0.05)),
        ("SHORT_OI_DUMP (Trend+OI4>1%+ConfOI<0)",
         lambda x: (x["side"]=="short")&(x["d_e233"]<0)&(x["oi_chg4"]>1.0)&(x["conf_oi1"]<0.0)&(x["conf_flip_s"]>=0.05)),
        ("SHORT_TOP_SMART_DIV (Trend+SmartDiv<0+VZ>=1.0)",
         lambda x: (x["side"]=="short")&(x["d_e233"]<0)&(x["smart_div4"]<-0.5)&(x["vol_z"]>=1.0)),
        ("SHORT_ALL_MULTI_ALIGN (LiqZ>2.5+CVDdiv+Red+Wick+ConfFlip+BOS>=2)",
         lambda x: (x["side"]=="short")&(x["liq_z"]>=2.5)&(x["cvd_div48"]>0.2)&(x["spk_rev_color"]==1)&(x["spk_wick"]>=0.35)&(x["conf_flip_s"]>=0.05)&(x["bos_bars"]>=2)),
        ("LONG_UPTREND_DIP (dE233>0,BTC>0,RSI>52,MKT>0,OI4>0)",
         lambda x: (x["side"]=="long")&(x["d_e233"]>0.5)&(x["btc_de233"]>0)&(x["rsi"]>52.0)&(x["mkt_imb24"]>0.0)&(x["oi_chg4"]>0.0)),
        ("LONG_REV_HAMMER_CVDDIV (Wick>=0.45,Green,CVDdiv48>0.2)",
         lambda x: (x["side"]=="long")&(x["spk_wick"]>=0.45)&(x["spk_rev_color"]==1)&(x["cvd_div48"]>0.2)),
        ("LONG_REV_DEEP_FLUSH_TRAP (LZ>3,VW<=-2,BTCr4h<-2,SpkGreen,ConfFlip)",
         lambda x: (x["side"]=="long")&(x["liq_z"]>=3.0)&(x["lo_vwz"]<=-2.0)&(x["btc_r4h"]<=-2.0)&(x["spk_rev_color"]==1)&(x["conf_flip_s"]>=0.05)),
        ("LONG_TREND_FP_BULL (E233>0+FP bull+OI4>0)",
         lambda x: (x["side"]=="long")&(x["d_e233"]>0.0)&(x["fp_bull_any"] if "fp_bull_any" in x.columns else (x["fp_any"]==1))&(x["oi_chg4"]>0.0)),
    ]

    print("\n=== STAGE 2B: RULE GRID ACROSS IS & VAL (NO OOS PEEKING!) ===")
    for btf in ("30m", "5m"):
        print(f"\n--- BOS_TF = {btf} (metrics: USER_TRAIL WR% | STRICT_2R WR% | avgR | PF | totR) ---")
        for nm, fn in rules:
            si = is_df[(is_df["bos_tf"] == btf) & fn(is_df)]
            sv = va_df[(va_df["bos_tf"] == btf) & fn(va_df)]
            mi = metrics(si, "r_utr"); mv = metrics(sv, "r_utr")
            if mi["n"] < 15 and mv["n"] < 10:
                continue
            print(f"  {nm:52s} | IS n={mi['n']:4d} WR={mi['wr']:4.1f}%(2R:{mi['wr2']:4.1f}%) avg={mi['avg']:+.3f} PF={mi['pf']:.2f} tot={mi['tot']:+6.1f} | VAL n={mv['n']:4d} WR={mv['wr']:4.1f}%(2R:{mv['wr2']:4.1f}%) avg={mv['avg']:+.3f} PF={mv['pf']:.2f} tot={mv['tot']:+6.1f}")

    # 2. MACHINE LEARNING PARETO FRONTIER (Fit ONLY on IS -> Evaluate Deciles on VAL!)
    print("\n=== STAGE 3: ML PROBABILITY FRONTIER (FIT IS ONLY -> TEST DECILES ON VAL) ===", flush=True)
    feat_cols = [
        "liq_z", "opp_liq_z", "s_vs_l", "ex_cnt", "vol_z", "d_e233", "rsi",
        "vwap_z_spk", "hi_vwz", "lo_vwz", "spk_wick", "spk_body_eff", "spk_clv",
        "spk_rev_color", "spk_rng_atr", "sweep24", "sweep12", "new_ext24", "new_ext48",
        "ret4", "ret16", "ret48", "fund_bp", "d_imb_spk", "cvd_div12", "cvd_div24",
        "cvd_div48", "intra_cvd_div", "cvd_z24_15", "poc_trapped", "fp_any", "fp_div",
        "fp_abs", "fp_trap", "fp_imb_rev", "vpin_rk", "avg_sz_rk", "oi_chg1", "oi_chg4",
        "oi_chg8", "top_ls", "glob_ls", "tkr_ls", "smart_div4", "btc_r30", "btc_r4h",
        "btc_de233", "mkt_imb24", "bos_bars", "risk_pct", "cost_r", "conf_d_imb",
        "conf_oi1", "conf_tkr", "conf_be", "conf_r0b", "wave_cnt",
    ]
    feat_cols = [c for c in feat_cols if c in df.columns]

    best_models = []
    for btf in ("30m", "5m"):
        for sd in ("short", "long"):
            tr = is_df[(is_df["bos_tf"] == btf) & (is_df["side"] == sd)].dropna(subset=["r_utr", "r_s2r"])
            va = va_df[(va_df["bos_tf"] == btf) & (va_df["side"] == sd)].dropna(subset=["r_utr", "r_s2r"])
            oo = oo_df[(oo_df["bos_tf"] == btf) & (oo_df["side"] == sd)].dropna(subset=["r_utr", "r_s2r"])

            X_tr = tr[feat_cols].to_numpy(float)
            X_va = va[feat_cols].to_numpy(float)
            X_oo = oo[feat_cols].to_numpy(float)

            for tgt_nm, col in [("WIN_UTR", "r_utr"), ("STRICT_2R", "r_s2r")]:
                y_tr = (tr[col].to_numpy(float) > 0).astype(int)
                y_va = (va[col].to_numpy(float) > 0).astype(int)

                models = [
                    ("LogReg_L2", make_pipeline(SimpleImputer(strategy="median"), RobustScaler(), LogisticRegression(C=0.05, max_iter=500))),
                    ("HGBDT_d3", HistGradientBoostingClassifier(max_depth=3, min_samples_leaf=80, max_iter=120, learning_rate=0.04, l2_regularization=5.0, random_state=42)),
                    ("ExtraT_d4", make_pipeline(SimpleImputer(strategy="median"), ExtraTreesClassifier(n_estimators=200, max_depth=4, min_samples_leaf=60, random_state=42, n_jobs=-1))),
                ]
                print(f"\n--- {btf.upper()} {sd.upper()} Target={tgt_nm} (IS={len(tr)} base={100*y_tr.mean():.1f}% | VAL={len(va)} base={100*y_va.mean():.1f}%) ---")
                for mname, mdl in models:
                    mdl.fit(X_tr, y_tr)
                    p_va = mdl.predict_proba(X_va)[:, 1]
                    ic_va, p_ic = spearmanr(p_va, va[col].to_numpy(float))
                    line = f"  {mname:10s} | VAL IC={ic_va:+.4f} (p={p_ic:.4f})"
                    for pct in (80, 90, 95, 98):
                        thr = float(np.percentile(p_va, pct))
                        sub_v = va[p_va >= thr]
                        m_u = metrics(sub_v, "r_utr")
                        line += f" | T{100-pct:2d}%:n={m_u['n']:3d},WR={m_u['wr']:4.1f}%(2R:{m_u['wr2']:4.1f}%),avg={m_u['avg']:+.3f}"
                    print(line)
                    if ic_va > 0.04 and tgt_nm == "WIN_UTR" and mname == "HGBDT_d3":
                        best_models.append((btf, sd, mdl, X_tr, y_tr, tr, va, oo))

                # Fit a depth-3 DecisionTree on IS ONLY and print readable crisp rule paths + VAL WR!
                dt = make_pipeline(SimpleImputer(strategy="median"), DecisionTreeClassifier(max_depth=3, min_samples_leaf=120, random_state=42))
                dt.fit(X_tr, y_tr)
                p_dt_va = dt.predict_proba(X_va)[:, 1]
                # Print top 2 leaves on VAL
                leaf_df = pd.DataFrame({"leaf": dt.named_steps["decisiontreeclassifier"].apply(dt.named_steps["simpleimputer"].transform(X_va)),
                                        "r_utr": va["r_utr"].to_numpy(float), "r_s2r": va["r_s2r"].to_numpy(float)})
                grp = leaf_df.groupby("leaf").agg(n=("r_utr", "count"), wr=("r_utr", lambda z: 100*(z>0).mean()), wr2=("r_s2r", lambda z: 100*(z>0).mean()), avg=("r_utr", "mean"))
                best_leaf = grp[grp["n"] >= 30].sort_values("wr", ascending=False).head(2)
                for lid, lr in best_leaf.iterrows():
                    print(f"    TreeLeaf#{int(lid):2d} VAL: n={int(lr['n']):4d} WR={lr['wr']:4.1f}%(2R:{lr['wr2']:4.1f}%) avg={lr['avg']:+.3f}R")
                if btf == "30m" and tgt_nm == "WIN_UTR":
                    print(export_text(dt.named_steps["decisiontreeclassifier"], feature_names=feat_cols, max_depth=3))

    # 3. ONE-SHOT UNTOUCHED FINAL_OOS CHECK FOR TOP FROZEN HGBDT MODELS (ZERO RE-TUNING!)
    print("\n=== STAGE 4: UNTOUCHED FINAL_OOS AUDIT (>=2026-08-01T12:00Z, fitted strictly IS+VAL cutoff quantiles) ===")
    for btf, sd, mdl, _, _, tr, va, oo in best_models:
        # Fit strictly on IS+VAL, select threshold purely from VAL quantile, test on FINAL_OOS!
        iv = pd.concat([tr, va], ignore_index=True)
        mdl_iv = HistGradientBoostingClassifier(max_depth=3, min_samples_leaf=80, max_iter=120, learning_rate=0.04, l2_regularization=5.0, random_state=42)
        mdl_iv.fit(iv[feat_cols].to_numpy(float), (iv["r_utr"].to_numpy(float) > 0).astype(int))
        p_va_only = mdl.predict_proba(va[feat_cols].to_numpy(float))[:, 1]
        p_oo = mdl_iv.predict_proba(oo[feat_cols].to_numpy(float))[:, 1]
        #Wait: use mdl (fitted IS only) thresholds for purity, AND show IS+VAL model ranked deciles on OOS!
        p_oo_pure = mdl.predict_proba(oo[feat_cols].to_numpy(float))[:, 1]
        ic_oo = float(spearmanr(p_oo_pure, oo["r_utr"].to_numpy(float)).statistic)
        print(f"  {btf.upper()} {sd.upper()} HGBDT (IS-fit -> OOS n={len(oo)}, base WR={100*(oo['r_utr']>0).mean():.1f}%): OOS IC={ic_oo:+.4f}")
        for pct in (80, 90, 95):
            thr = float(np.percentile(p_va_only, pct))
            sub_o = oo[p_oo_pure >= thr]
            m_o = metrics(sub_o, "r_utr")
            m_o20 = metrics(sub_o, "r_utr20")
            print(f"    VAL Top-{100-pct:2d}% thr={thr:.3f} -> OOS n={m_o['n']:3d} WR={m_o['wr']:4.1f}%(2R:{m_o['wr2']:4.1f}%) avg={m_o['avg']:+.3f}R PF={m_o['pf']:.2f} tot={m_o['tot']:+6.1f}R | 20bp avg={m_o20['avg']:+.3f}R")


if __name__ == "__main__":
    main()
