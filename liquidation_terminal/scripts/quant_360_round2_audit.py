#!/usr/bin/env python3
"""Round 2 — 360° Quant Research Causal Audit, Ablation, Expanding WF & Combo Stress.

Loads cached <ARTIFACT_SCRATCH>/q360_panel.parquet (221,433 causal 30M->1m BOS trades,
ALL33 Binance 2021-09..2026-12). Zero lookahead, zero live terminal mutation.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
import warnings
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import norm, spearmanr

warnings.filterwarnings("ignore")

ROOT = Path(__file__).resolve().parents[2]
ART_DIR = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d")
CACHE_PATH = ART_DIR / "scratch" / "q360_panel.parquet"
REP_JSON = ROOT / "liquidation_terminal" / "reports" / "quant_360_round2_2026-12-19.json"
REP_MD = ROOT / "liquidation_terminal" / "reports" / "quant_360_round2_2026-12-19.md"
OUT_PNG = ART_DIR / "quant_360_round2_walkforward.png"

TRAIN_END = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp())
VAL_END = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())
OOS1_END = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
EMBARGO_SEC = 48 * 3600  # 48h purge/embargo between train & eval windows

MAJORS = ["BTC", "ETH", "SOL", "XRP", "XAU", "XAG", "LINK"]

RAW_FEATS = [
    "bos_delay", "day_bn", "is_metal",
    "z_pm288", "z_w90_288", "z_mad_288", "z_rnk_288", "z_ewma48", "liq_dom", "liq_decay", "hawkes_r", "log_liq_usd",
    "ema_aligned", "d_e233_atr", "spk_close_vwz", "spk_wick_vwz", "cfm_vwz", "mv1h_atr", "spk_above_vwap",
    "atr_pct", "atrp_60", "vol_comp", "vol_z", "vol_z_cfm", "yz_ratio", "garch_z", "hurst48", "kurt48", "skew48",
    "ou_phi", "ou_hl", "ou_z", "kal_iz", "kal_vel_atr", "ker16", "flip_rate24",
    "delta_n", "delta_n_cfm", "delta_n_z", "kyle_z", "amihud_z", "roll_neg", "vpin_rnk",
    "clv_spk", "rej_wick_spk", "abs_ratio_spk",
    "opp_trap", "aln_trap", "aln_abs", "aln_div", "aln_exh", "aln_sdiv",
    "oi_chg1", "oi_chg4", "oi_chg1_z", "oi_chg1_cfm", "fund_bp", "fund_z", "top_ls_z", "ls_spread", "taker_ls_z",
    "ret4_dir", "ret16_dir", "ret48_dir", "btc_ret4_dir", "btc_ret16_dir", "btc_delta_dir",
    "btc_e233_aligned", "btc_same_z", "resid_ret4_dir",
    "br_e89_dir", "br_e233_dir", "br_storm_same", "br_ret4_dir",
    "hour_utc", "dow",
]
DROP_CAL = {"is_metal", "hour_utc", "dow", "day_bn"}
DROP_VOL_CAL = DROP_CAL | {"atr_pct", "atrp_60"}
DROP_PURE_ALPHA = DROP_VOL_CAL | {"vol_comp", "yz_ratio", "log_liq_usd"}

FEAT_FULL = [c for c in RAW_FEATS if c not in DROP_CAL]
FEAT_NO_VOL = [c for c in RAW_FEATS if c not in DROP_VOL_CAL]
FEAT_PURE = [c for c in RAW_FEATS if c not in DROP_PURE_ALPHA]


def _stats(r: np.ndarray, years: float = 5.26, n_trials: int = 30) -> dict[str, Any]:
    r = np.asarray(r, dtype=np.float64)
    r = r[np.isfinite(r)]
    n = len(r)
    if n == 0:
        return {"n": 0, "wr": 0.0, "pf": 0.0, "net_r": 0.0, "avg_r": 0.0, "dd": 0.0, "cal": 0.0, "t": 0.0, "dsr": 0.0}
    wr = float(np.mean(r > 0) * 100.0)
    gp = float(r[r > 0].sum())
    gl = float(-r[r < 0].sum())
    pf = gp / gl if gl > 1e-9 else (99.0 if gp > 0 else 0.0)
    net = float(r.sum())
    avg = float(r.mean())
    eq = np.cumsum(r)
    dd = float(np.max(np.maximum.accumulate(np.insert(eq, 0, 0.0))[1:] - eq))
    cal = (net / max(years, 0.1)) / max(dd, 1e-6) if dd > 0 else 0.0
    sd = float(r.std(ddof=1)) if n > 1 else 0.0
    L = max(1, int(round(n ** (1.0 / 3.0))))
    xc = r - avg
    var = float(np.dot(xc, xc) / n)
    for lag in range(1, min(L + 1, n)):
        var += 2.0 * (1.0 - lag / (L + 1.0)) * float(np.dot(xc[lag:], xc[:-lag]) / n)
    ht = avg / math.sqrt(max(var, 1e-12) / n)
    sr_t = avg / sd if sd > 1e-9 else 0.0
    if n >= 15 and sd > 1e-9:
        z_s = xc / sd
        sk = float(np.mean(z_s ** 3))
        ku = float(np.mean(z_s ** 4))
        em = 0.5772156649
        M = max(2, n_trials)
        sr0 = ((1.0 - em) * norm.ppf(1.0 - 1.0 / M) + em * norm.ppf(1.0 - 1.0 / (M * math.e))) / math.sqrt(n)
        den = math.sqrt(max(1e-9, 1.0 - sk * sr_t + ((ku - 1.0) / 4.0) * sr_t * sr_t))
        dsr = float(norm.cdf((sr_t - sr0) * math.sqrt(n - 1.0) / den))
    else:
        dsr = 0.0
    return {
        "n": int(n), "wr": round(wr, 1), "pf": round(pf, 3), "net_r": round(net, 1),
        "avg_r": round(avg, 4), "dd": round(dd, 1), "cal": round(cal, 2), "t": round(ht, 2), "dsr": round(dsr, 3),
    }


def _non_overlap(df: pd.DataFrame) -> pd.DataFrame:
    if len(df) == 0:
        return df
    # Fast numpy scan instead of slow iterrows
    d = df.sort_values(["sym", "confirm_ts", "z_pm288"], ascending=[True, True, False], kind="mergesort")
    syms = d["sym"].to_numpy()
    cts = d["confirm_ts"].to_numpy(np.int64)
    exs = d["exit_ts"].to_numpy(np.int64)
    keep = np.zeros(len(d), dtype=bool)
    prev_sym = None
    last_ex = 0
    for i in range(len(d)):
        s = syms[i]
        if s != prev_sym:
            prev_sym = s
            last_ex = 0
        if cts[i] > last_ex:
            keep[i] = True
            last_ex = exs[i]
    return d.loc[keep].sort_values("confirm_ts", kind="mergesort").reset_index(drop=True)


def _cap_portfolio(df: pd.DataFrame, max_crypto: int = 2, max_metal: int = 1, max_per_sym: int = 1) -> pd.DataFrame:
    """Strictly causal portfolio concurrency cap (2C+1M default)."""
    if len(df) == 0:
        return df
    d = df.sort_values(["confirm_ts", "z_pm288"], ascending=[True, False], kind="mergesort")
    syms = d["sym"].to_numpy()
    mets = d["is_metal"].to_numpy(np.int64)
    cts = d["confirm_ts"].to_numpy(np.int64)
    exs = d["exit_ts"].to_numpy(np.int64)
    active: list[tuple[int, str, int]] = []  # (exit_ts, sym, is_metal)
    keep = np.zeros(len(d), dtype=bool)
    for i in range(len(d)):
        ct = int(cts[i])
        if active:
            active = [a for a in active if a[0] > ct]
        s = syms[i]
        m = int(mets[i])
        if sum(1 for a in active if a[1] == s) >= max_per_sym:
            continue
        if m == 1:
            if sum(1 for a in active if a[2] == 1) >= max_metal:
                continue
        else:
            if sum(1 for a in active if a[2] == 0) >= max_crypto:
                continue
        keep[i] = True
        active.append((int(exs[i]), s, m))
    return d.loc[keep].reset_index(drop=True)


def _block_boot_ci(r: np.ndarray, n_boot: int = 5000, blk: int = 12) -> tuple[float, float]:
    n = len(r)
    if n < 30:
        return (0.0, 0.0)
    rng = np.random.default_rng(42)
    nb = max(1, (n + blk - 1) // blk)
    sums = np.empty(n_boot, np.float64)
    for b in range(n_boot):
        starts = rng.integers(0, max(1, n - blk + 1), size=nb)
        idx = np.concatenate([np.arange(s, s + blk) for s in starts])[:n]
        sums[b] = r[idx].sum()
    return (round(float(np.quantile(sums, 0.025)), 1), round(float(np.quantile(sums, 0.975)), 1))


def _eigen_risk(df: pd.DataFrame, col: str = "r_step3") -> dict[str, Any]:
    if len(df) < 50:
        return {"n_assets": 0, "pc1_pct": 0.0, "n_eff": 0.0}
    tmp = df[["confirm_ts", "sym", col]].copy()
    tmp["day"] = tmp["confirm_ts"] // 86400
    piv = tmp.pivot_table(index="day", columns="sym", values=col, aggfunc="sum").fillna(0.0)
    keep = piv.columns[piv.std(axis=0) > 1e-9]
    piv = piv[keep]
    if piv.shape[1] < 2:
        return {"n_assets": int(piv.shape[1]), "pc1_pct": 100.0, "n_eff": 1.0}
    corr = np.nan_to_num(np.corrcoef(piv.to_numpy().T), nan=0.0)
    vals = np.maximum(np.linalg.eigvalsh(corr), 0.0)
    tot = float(vals.sum())
    if tot <= 1e-12:
        return {"n_assets": int(piv.shape[1]), "pc1_pct": 0.0, "n_eff": 0.0}
    p = vals / tot
    n_eff = float(1.0 / np.sum(p * p))
    return {"n_assets": int(piv.shape[1]), "pc1_pct": round(float(vals.max() / tot * 100.0), 1), "n_eff": round(n_eff, 2)}


def _rank01(a: np.ndarray) -> np.ndarray:
    return pd.Series(a).rank(pct=True).to_numpy(np.float64)


def _fit_predict_models(tr: pd.DataFrame, te: pd.DataFrame, feats: list[str], mode: str = "cls") -> dict[str, np.ndarray]:
    """Fit 4 diverse families strictly on purged `tr` and predict on `te`."""
    import lightgbm as lgb
    import xgboost as xgb
    from catboost import CatBoostClassifier, CatBoostRegressor
    from sklearn.linear_model import LogisticRegression, Ridge
    from sklearn.preprocessing import StandardScaler

    med = tr[feats].median().fillna(0.0)
    X_tr = tr[feats].fillna(med).replace([np.inf, -np.inf], 0.0).to_numpy(np.float64)
    X_te = te[feats].fillna(med).replace([np.inf, -np.inf], 0.0).to_numpy(np.float64)
    # Remove zero-variance columns on train
    keep_c = X_tr.std(axis=0) > 1e-9
    X_tr = X_tr[:, keep_c]
    X_te = X_te[:, keep_c]

    sc = StandardScaler().fit(X_tr)
    X_trs = np.clip(sc.transform(X_tr), -6.0, 6.0)
    X_tes = np.clip(sc.transform(X_te), -6.0, 6.0)

    y_raw = tr["r_step3"].to_numpy(np.float64)
    preds: dict[str, np.ndarray] = {}

    if mode == "cls":
        y = (y_raw > 0.0).astype(np.int32)
        lr = LogisticRegression(C=0.05, max_iter=300, random_state=42)
        lr.fit(X_trs, y)
        preds["lin"] = lr.predict_proba(X_tes)[:, 1]

        m_lgb = lgb.LGBMClassifier(
            n_estimators=180, learning_rate=0.03, num_leaves=15, min_child_samples=60,
            subsample=0.8, colsample_bytree=0.7, reg_alpha=2.0, reg_lambda=5.0,
            random_state=42, n_jobs=-1, verbose=-1,
        )
        m_lgb.fit(X_tr, y)
        preds["lgb"] = m_lgb.predict_proba(X_te)[:, 1]

        m_xgb = xgb.XGBClassifier(
            n_estimators=180, learning_rate=0.03, max_depth=3, min_child_weight=30,
            subsample=0.8, colsample_bytree=0.7, reg_alpha=2.0, reg_lambda=5.0,
            random_state=42, n_jobs=-1, verbosity=0, eval_metric="logloss",
        )
        m_xgb.fit(X_tr, y)
        preds["xgb"] = m_xgb.predict_proba(X_te)[:, 1]

        m_cb = CatBoostClassifier(
            iterations=220, learning_rate=0.035, depth=4, l2_leaf_reg=10.0,
            random_seed=42, verbose=0, thread_count=-1,
        )
        m_cb.fit(X_tr, y)
        preds["cb"] = m_cb.predict_proba(X_te)[:, 1]
    else:
        # Clipped continuous R target captures fat right-tail winners without outlier hijacking
        y = np.clip(y_raw, -1.5, 5.0)
        rg = Ridge(alpha=50.0, random_state=42)
        rg.fit(X_trs, y)
        preds["lin"] = rg.predict(X_tes)

        m_lgb = lgb.LGBMRegressor(
            objective="huber", alpha=1.5,
            n_estimators=180, learning_rate=0.03, num_leaves=15, min_child_samples=60,
            subsample=0.8, colsample_bytree=0.7, reg_alpha=2.0, reg_lambda=8.0,
            random_state=42, n_jobs=-1, verbose=-1,
        )
        m_lgb.fit(X_tr, y)
        preds["lgb"] = m_lgb.predict(X_te)

        m_xgb = xgb.XGBRegressor(
            objective="reg:pseudohubererror",
            n_estimators=180, learning_rate=0.03, max_depth=3, min_child_weight=35,
            subsample=0.8, colsample_bytree=0.7, reg_alpha=2.0, reg_lambda=8.0,
            random_state=42, n_jobs=-1, verbosity=0,
        )
        m_xgb.fit(X_tr, y)
        preds["xgb"] = m_xgb.predict(X_te)

        m_cb = CatBoostRegressor(
            loss_function="Huber:delta=1.5",
            iterations=220, learning_rate=0.035, depth=4, l2_leaf_reg=12.0,
            random_seed=42, verbose=0, thread_count=-1,
        )
        m_cb.fit(X_tr, y)
        preds["cb"] = m_cb.predict(X_te)

    preds["ens"] = 0.25 * (_rank01(preds["lin"]) + _rank01(preds["lgb"]) + _rank01(preds["xgb"]) + _rank01(preds["cb"]))
    return preds


def main():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates

    t0 = time.time()
    df = pd.read_parquet(CACHE_PATH)
    df["r_step3_gross"] = df["r_step3"] + df["cost_mk"]
    df["r_rr2_gross"] = df["r_rr2"] + df["cost_mk"]
    df["r_step3_mk2x"] = df["r_step3"] - df["cost_mk"]          # 2x maker cost stress
    df["r_step3_tk2x"] = df["r_step3_tk"] - df["cost_tk"]       # 2x taker cost stress
    df["mfe_mae"] = df["mfe_24"] - df["mae_24"]
    df["split"] = np.where(df["confirm_ts"] < TRAIN_END, "IS",
                  np.where(df["confirm_ts"] < VAL_END, "VAL",
                  np.where(df["confirm_ts"] < OOS1_END, "OOS1", "OOS2")))
    df["is_oos"] = df["confirm_ts"] >= VAL_END
    print(f"Loaded {len(df)} rows ({time.time()-t0:.1f}s) | SHORT={(df['side']=='short').sum()} LONG={(df['side']=='long').sum()}")

    out: dict[str, Any] = {"panel_rows": int(len(df)), "generated_utc": datetime.now(timezone.utc).isoformat()}

    # -----------------------------------------------------------------------
    # STAGE A: Causal / Artifact Audit on Top Stage-2 ICs
    # -----------------------------------------------------------------------
    print("\n=== [STAGE A] ARTIFACT vs REAL ALPHA AUDIT (IS 21-23 / OOS 25-26) ===")
    audit_feats = [
        "atr_pct", "atrp_60", "vol_comp", "yz_ratio", "liq_dom", "liq_decay",
        "kal_iz", "oi_chg1", "oi_chg1_cfm", "oi_chg4", "vpin_rnk", "delta_n",
        "delta_n_cfm", "btc_ret16_dir", "ret4_dir", "z_mad_288", "br_e89_dir",
        "br_e233_dir", "spk_wick_vwz", "z_ewma48", "rej_wick_spk", "hurst48", "ker16", "garch_z",
    ]
    stage_a: dict[str, list[dict[str, Any]]] = {"short": [], "long": []}
    for side in ("short", "long"):
        sub = df[df["side"] == side]
        s_is = sub[sub["split"] == "IS"]
        s_oo = sub[sub["is_oos"]]
        print(f"\n  [{side.upper()}] feat             | NetS3(IS/OO)     | GrossS3(IS/OO)   | NetRR2(IS/OO)    | GrossRR2(IS/OO)  | c(cost) c(atr) nz%")
        for fc in audit_feats:
            def _ic(d, ycol):
                x = d[[fc, ycol]].dropna()
                if len(x) < 100 or x[fc].std() < 1e-12:
                    return 0.0
                v = spearmanr(x[fc], x[ycol]).statistic
                return float(v) if v is not None and math.isfinite(v) else 0.0
            ni, no = _ic(s_is, "r_step3"), _ic(s_oo, "r_step3")
            gi, go = _ic(s_is, "r_step3_gross"), _ic(s_oo, "r_step3_gross")
            ri, ro = _ic(s_is, "r_rr2"), _ic(s_oo, "r_rr2")
            gri, gro = _ic(s_is, "r_rr2_gross"), _ic(s_oo, "r_rr2_gross")
            mm_o = _ic(s_oo, "mfe_mae")
            cc = float(spearmanr(sub[fc].fillna(0), sub["cost_mk"]).statistic or 0.0)
            ca = float(spearmanr(sub[fc].fillna(0), sub["atr_pct"]).statistic or 0.0)
            nz = float((sub[fc].notna() & (sub[fc].abs() > 1e-12)).mean() * 100.0)
            rec = {
                "feat": fc, "net_s3_is": round(ni, 4), "net_s3_oos": round(no, 4),
                "gross_s3_is": round(gi, 4), "gross_s3_oos": round(go, 4),
                "net_rr2_is": round(ri, 4), "net_rr2_oos": round(ro, 4),
                "gross_rr2_is": round(gri, 4), "gross_rr2_oos": round(gro, 4),
                "mfe_mae_oos": round(mm_o, 4), "corr_cost": round(cc, 3), "corr_atr": round(ca, 3), "nz_pct": round(nz, 1),
            }
            stage_a[side].append(rec)
            print(f"    {fc:16s} | {ni:+.3f}/{no:+.3f}    | {gi:+.3f}/{go:+.3f}    | {ri:+.3f}/{ro:+.3f}    | {gri:+.3f}/{gro:+.3f}    | {cc:+.2f}   {ca:+.2f}  {nz:4.0f}%")
    # Verify oi_chg1_cfm coverage by year (is it zero-filled in 2021-2023?)
    oi_cov = {}
    for yr, grp in df.groupby("year"):
        oi_cov[int(yr)] = round(float((grp["oi_chg1_cfm"].abs() > 1e-9).mean() * 100.0), 1)
    print(f"  oi_chg1_cfm non-zero % by year: {oi_cov}")
    # Also check directional breakdown of oi_chg1_cfm!
    print("  oi_chg1_cfm bucket check (OOS 2025-2026):")
    for side in ("short", "long"):
        s_oo = df[(df["side"] == side) & (df["is_oos"])]
        for bname, mask in [("< -0.5%", s_oo["oi_chg1_cfm"] < -0.5), ("[-0.5, 0)", (s_oo["oi_chg1_cfm"] >= -0.5) & (s_oo["oi_chg1_cfm"] < 0)),
                            ("== 0", s_oo["oi_chg1_cfm"].abs() <= 1e-9), ("(0, 0.5]", (s_oo["oi_chg1_cfm"] > 0) & (s_oo["oi_chg1_cfm"] <= 0.5)),
                            ("> 0.5%", s_oo["oi_chg1_cfm"] > 0.5)]:
            g = s_oo[mask]
            st = _stats(g["r_step3"].to_numpy(), 1.92, 10)
            sg = _stats(g["r_step3_gross"].to_numpy(), 1.92, 10)
            print(f"    {side:5s} {bname:10s}: N={st['n']:5d} NetPF={st['pf']:.3f} NetAvg={st['avg_r']:+.4f} GrossAvg={sg['avg_r']:+.4f} t={st['t']:+.2f}")
    out["stage_a_audit"] = stage_a
    out["oi_chg1_cfm_nonzero_by_year"] = oi_cov

    # -----------------------------------------------------------------------
    # STAGE B: Feature Ablation + CLS vs Huber-REG Meta-Models (Train 21-23 -> OOS 25-26)
    # -----------------------------------------------------------------------
    print("\n=== [STAGE B] FEATURE ABLATION & CLS vs HUBER-REG META-MODELS (Train 21-23 | VAL24 | OOS 25-26) ===")
    sh = df[df["side"] == "short"]
    lo = df[df["side"] == "long"]
    base_s_mask = (sh["ema_aligned"] == 1) & (sh["spk_above_vwap"] == 1) & (sh["mv1h_atr"] <= 1.5) & (sh["cfm_vwz"] >= -2.25) & (sh["opp_trap"] == 0) & (sh["d_e233_atr"].abs() <= 30.0) & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0)
    short_step3 = _non_overlap(sh[base_s_mask])
    short_all = _non_overlap(sh[(sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 0.5)])
    long_all = _non_overlap(lo[(lo["z_pm288"] > 1.3) & (lo["vol_z"] >= 0.5)])

    datasets = {
        "SHORT_STEP3": (short_step3, 0.50),
        "SHORT_ALL_NOEMA": (short_all, 0.20),
        "LONG_ALL_NOEMA": (long_all, 0.20),
    }
    stage_b: dict[str, Any] = {}
    saved_oos_preds: dict[str, pd.DataFrame] = {}

    for dname, (ds_df, top_q) in datasets.items():
        tr = ds_df[ds_df["confirm_ts"] < TRAIN_END - EMBARGO_SEC]
        va = ds_df[(ds_df["confirm_ts"] >= TRAIN_END) & (ds_df["confirm_ts"] < VAL_END - EMBARGO_SEC)]
        oo = ds_df[ds_df["confirm_ts"] >= VAL_END].copy()
        s_base = _stats(oo["r_step3"].to_numpy(), 1.92, 20)
        s_base_tk = _stats(oo["r_step3_tk"].to_numpy(), 1.92, 20)
        print(f"\n  [{dname}] OOS BASELINE: N={s_base['n']} WR={s_base['wr']}% PF={s_base['pf']:.3f} {s_base['net_r']:+.1f}R DD={s_base['dd']} t={s_base['t']:+.2f} Tk={s_base_tk['net_r']:+.1f}R")
        stage_b[dname] = {"baseline": s_base, "baseline_tk": s_base_tk, "runs": {}}

        for fname, fcols in [("FULL", FEAT_FULL), ("NO_VOL_CAL", FEAT_NO_VOL), ("PURE_ALPHA", FEAT_PURE)]:
            for mode in ("cls", "reg"):
                p_va = _fit_predict_models(tr, va, fcols, mode=mode)
                p_oo = _fit_predict_models(tr, oo, fcols, mode=mode)
                thr = float(np.quantile(p_va["ens"], 1.0 - top_q))
                ic_oo = float(spearmanr(p_oo["ens"], oo["r_step3"]).statistic or 0.0)
                sel = oo[p_oo["ens"] >= thr]
                st = _stats(sel["r_step3"].to_numpy(), 1.92, 20)
                stk = _stats(sel["r_step3_tk"].to_numpy(), 1.92, 20)
                key = f"{fname}_{mode.upper()}"
                stage_b[dname]["runs"][key] = {"ic_oos": round(ic_oo, 4), "top_q": top_q, "thr": round(thr, 4), "maker": st, "taker": stk}
                print(f"    {key:16s} | IC={ic_oo:+.4f} | Top{int(top_q*100):2d}%: N={st['n']:4d} WR={st['wr']:4.1f}% PF={st['pf']:.3f} {st['net_r']:+7.1f}R DD={st['dd']:5.1f} t={st['t']:+.2f} Tk={stk['net_r']:+7.1f}R")
                if fname == "FULL":
                    oo[f"p_{mode}_ens"] = p_oo["ens"]
                    if mode == "reg":
                        for m in ("lin", "lgb", "xgb", "cb"):
                            oo[f"p_reg_{m}"] = p_oo[m]
                if fname == "NO_VOL_CAL":
                    oo[f"p_{mode}_novol"] = p_oo["ens"]
        # Decile calibration check on FULL CLS vs REG
        decs = {}
        for mode in ("cls", "reg"):
            col = f"p_{mode}_ens"
            oo["dec"] = pd.qcut(oo[col], 5, labels=["Q1(bot)", "Q2", "Q3", "Q4", "Q5(top)"], duplicates="drop")
            drow = []
            for ql, grp in oo.groupby("dec", observed=True):
                sq = _stats(grp["r_step3"].to_numpy(), 1.92, 5)
                drow.append({"q": str(ql), "n": sq["n"], "pf": sq["pf"], "avg_r": sq["avg_r"], "net_r": sq["net_r"], "wr": sq["wr"]})
            decs[mode] = drow
            print(f"    {dname} {mode.upper()} quintiles: " + " | ".join(f"{x['q']}:{x['pf']:.2f}({x['net_r']:+.0f}R)" for x in drow))
        stage_b[dname]["quintiles"] = decs
        saved_oos_preds[dname] = oo

    out["stage_b_ablation_reg"] = stage_b

    # -----------------------------------------------------------------------
    # STAGE C: Expanding-Window Yearly Walk-Forward (2023, 2024, 2025, 2026)
    # -----------------------------------------------------------------------
    print("\n=== [STAGE C] EXPANDING-WINDOW YEARLY WALK-FORWARD (2023 -> 2026, 48h embargo) ===")
    stage_c: dict[str, Any] = {}
    wf_curves: dict[str, pd.DataFrame] = {}

    for dname, (ds_df, top_q, feat_set) in [
        ("SHORT_STEP3_NOVOL", (short_step3, 0.50, FEAT_NO_VOL)),
        ("SHORT_ALL_NOVOL", (short_all, 0.20, FEAT_NO_VOL)),
        ("LONG_ALL_NOVOL", (long_all, 0.20, FEAT_NO_VOL)),
        ("LONG_ALL_TOP10", (long_all, 0.10, FEAT_FULL)),
    ]:
        rows_wf = []
        yr_tbl = []
        for yr in (2023, 2024, 2025, 2026):
            y0 = int(datetime(yr, 1, 1, tzinfo=timezone.utc).timestamp())
            y1 = int(datetime(yr + 1, 1, 1, tzinfo=timezone.utc).timestamp())
            tr = ds_df[ds_df["confirm_ts"] < y0 - EMBARGO_SEC]
            te = ds_df[(ds_df["confirm_ts"] >= y0) & (ds_df["confirm_ts"] < y1)].copy()
            if len(tr) < 400 or len(te) < 50:
                continue
            p_cls = _fit_predict_models(tr, te, feat_set, mode="cls")
            p_reg = _fit_predict_models(tr, te, feat_set, mode="reg")
            te["score_cls"] = p_cls["ens"]
            te["score_reg"] = p_reg["ens"]
            te["score_mix"] = 0.5 * _rank01(p_cls["ens"]) + 0.5 * _rank01(p_reg["ens"])
            # Threshold strictly causal: use quantile on te's own rolling-free score?
            # NO — to avoid any batch-rank leakage, freeze cutoff against train-OOB or prior-year!
            # Even cleaner: use fixed last-90d calibration or split tr 80/20 chronologically for cutoff.
            cut_ts = y0 - 180 * 86400
            tr_a = tr[tr["confirm_ts"] < cut_ts - EMBARGO_SEC]
            tr_b = tr[tr["confirm_ts"] >= cut_ts]
            if len(tr_a) > 300 and len(tr_b) > 100:
                pb_reg = _fit_predict_models(tr_a, tr_b, feat_set, mode="reg")
                # Freeze percentile rank via empirical CDF of train-end raw score (no future peeking!)
                raw_reg_te = 0.25 * (p_reg["lin"] + p_reg["lgb"] + p_reg["xgb"] + p_reg["cb"])
                raw_reg_b = 0.25 * (pb_reg["lin"] + pb_reg["lgb"] + pb_reg["xgb"] + pb_reg["cb"])
                thr_raw = float(np.quantile(raw_reg_b, 1.0 - top_q))
                te["sel_reg_causal"] = raw_reg_te >= thr_raw
            else:
                te["sel_reg_causal"] = False
            te["sel_mix_rank"] = te["score_mix"] >= (1.0 - top_q)
            s_base = _stats(te["r_step3"].to_numpy(), 1.0, 10)
            s_sel = _stats(te[te["sel_reg_causal"]]["r_step3"].to_numpy(), 1.0, 10)
            s_stk = _stats(te[te["sel_reg_causal"]]["r_step3_tk"].to_numpy(), 1.0, 10)
            s_mix = _stats(te[te["sel_mix_rank"]]["r_step3"].to_numpy(), 1.0, 10)
            ic_c = float(spearmanr(te["score_cls"], te["r_step3"]).statistic or 0.0)
            ic_r = float(spearmanr(te["score_reg"], te["r_step3"]).statistic or 0.0)
            yr_tbl.append({
                "year": yr, "base": s_base, "reg_causal": s_sel, "reg_causal_tk": s_stk,
                "mix_rank": s_mix, "ic_cls": round(ic_c, 4), "ic_reg": round(ic_r, 4),
            })
            rows_wf.append(te)
        all_wf = pd.concat(rows_wf, ignore_index=True) if rows_wf else pd.DataFrame()
        wf_curves[dname] = all_wf
        if len(all_wf):
            sb = _stats(all_wf["r_step3"].to_numpy(), 3.96, 20)
            sr = _stats(all_wf[all_wf["sel_reg_causal"]]["r_step3"].to_numpy(), 3.96, 20)
            srt = _stats(all_wf[all_wf["sel_reg_causal"]]["r_step3_tk"].to_numpy(), 3.96, 20)
            sm = _stats(all_wf[all_wf["sel_mix_rank"]]["r_step3"].to_numpy(), 3.96, 20)
            ci = _block_boot_ci(all_wf[all_wf["sel_reg_causal"]]["r_step3"].to_numpy())
            pos_yrs = sum(1 for x in yr_tbl if x["reg_causal"]["net_r"] > 0)
            print(f"\n  [{dname}] WF 2023-2026: BASE={sb['net_r']:+.1f}R(PF {sb['pf']:.3f}, t={sb['t']:+.2f}) | CAUSAL-REG={sr['net_r']:+.1f}R(N={sr['n']}, WR={sr['wr']}%, PF={sr['pf']:.3f}, DD={sr['dd']}, t={sr['t']:+.2f}, Tk={srt['net_r']:+.1f}R, CI95={ci}, {pos_yrs}/4 yrs+)")
            for x in yr_tbl:
                print(f"    {x['year']} | IC(cls/reg)={x['ic_cls']:+.3f}/{x['ic_reg']:+.3f} | Base={x['base']['net_r']:+6.1f}R(PF {x['base']['pf']:.2f}) | CausalReg={x['reg_causal']['net_r']:+6.1f}R(N={x['reg_causal']['n']:4d}, PF {x['reg_causal']['pf']:.2f}, Tk {x['reg_causal_tk']['net_r']:+6.1f}R) | MixQ={x['mix_rank']['net_r']:+6.1f}R({x['mix_rank']['pf']:.2f})")
            stage_c[dname] = {"years": yr_tbl, "full_base": sb, "full_reg_causal": sr, "full_reg_causal_tk": srt, "full_mix_rank": sm, "ci95": list(ci), "pos_yrs": pos_yrs}

    out["stage_c_expanding_wf"] = stage_c

    # -----------------------------------------------------------------------
    # STAGE D: Multi-Factor Citadel Rule Combos + D11 2C+1M + UNSEEN22 + 2x Stress + Majors
    # -----------------------------------------------------------------------
    print("\n=== [STAGE D] CITADEL RULE COMBOS (ALL33 / UNSEEN22 / DELTA11 2C+1M / 2x COST STRESS) ===")
    bs = (sh["ema_aligned"] == 1) & (sh["spk_above_vwap"] == 1) & (sh["mv1h_atr"] <= 1.5) & (sh["cfm_vwz"] >= -2.25) & (sh["opp_trap"] == 0) & (sh["d_e233_atr"].abs() <= 30.0)
    cal = bs & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0)
    combos = [
        ("C0_LIVE_Z2_V05",               sh[bs & (sh["z_pm288"] > 2.0) & (sh["vol_z"] >= 0.5)]),
        ("C1_CAL_Z13_V10",               sh[cal]),
        ("C2_CAL_OICfmNeg",              sh[cal & (sh["oi_chg1_cfm"] < 0.0)]),
        ("C3_CAL_OINoFlush",             sh[cal & (sh["oi_chg1"] > -0.35)]),
        ("C4_CAL_OINoFlush_OICfmNeg",    sh[cal & (sh["oi_chg1"] > -0.35) & (sh["oi_chg1_cfm"] <= 0.0)]),
        ("C5_CAL_OINoFlush_KER30",       sh[cal & (sh["oi_chg1"] > -0.35) & (sh["ker16"] > 0.30)]),
        ("C6_CAL_OINoFlush_Hurst50",     sh[cal & (sh["oi_chg1"] > -0.35) & (sh["hurst48"] > 0.50)]),
        ("C7_CAL_OINoFlush_GarchZ10",    sh[cal & (sh["oi_chg1"] > -0.35) & (sh["garch_z"] > 1.0)]),
        ("C8_CAL_OINoFlush_VolComp85",   sh[cal & (sh["oi_chg1"] > -0.35) & (sh["vol_comp"] <= 0.85)]),
        ("C9_CAL_OINoFlush_LiqDom60",    sh[cal & (sh["oi_chg1"] > -0.35) & (sh["liq_dom"] >= 0.60)]),
        ("C10_CAL_OINoFlush_KalIZNeg",   sh[cal & (sh["oi_chg1"] > -0.35) & (sh["kal_iz"] < 0.0)]),
        ("C11_CAL_TREND_2of3_HKG",       sh[cal & (sh["oi_chg1"] > -0.35) & (((sh["hurst48"] > 0.50).astype(int) + (sh["ker16"] > 0.30).astype(int) + (sh["garch_z"] > 1.0).astype(int)) >= 2)]),
        ("C12_CAL_TREND_Score_Ge2",      sh[cal & (sh["oi_chg1"] > -0.35) & (((sh["ker16"] > 0.30).astype(int) + (sh["hurst48"] > 0.50).astype(int) + (sh["vol_comp"] <= 0.85).astype(int) + (sh["resid_ret4_dir"] > 0).astype(int)) >= 2)]),
        ("C13_NOEMA_ShortLiq_KalNeg_OI", sh[(sh["z_pm288"] > 1.5) & (sh["vol_z"] >= 1.0) & (sh["opp_trap"] == 0) & (sh["kal_iz"] < 0.0) & (sh["oi_chg1_cfm"] < 0.0)]),
        ("C14_NOEMA_Br60_KalNeg_OICfm",  sh[(sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["opp_trap"] == 0) & (sh["br_e233_dir"] >= 0.60) & (sh["kal_iz"] < 0.0) & (sh["oi_chg1_cfm"] < 0.0)]),
        # Definitive LONG Bottom tests
        ("L_BASE_E233_Z2",               lo[(lo["ema_aligned"] == 1) & (lo["z_pm288"] > 2.0) & (lo["vol_z"] >= 1.0)]),
        ("L_T1_OICfmPos_KalNeg",         lo[(lo["z_pm288"] > 1.5) & (lo["vol_z"] >= 1.0) & (lo["oi_chg1_cfm"] > 0.25) & (lo["kal_iz"] < -1.0)]),
        ("L_T2_Br65_OICfmPos",           lo[(lo["ema_aligned"] == 1) & (lo["br_e233_dir"] >= 0.65) & (lo["oi_chg1_cfm"] > 0.0) & (lo["z_pm288"] > 1.5)]),
        ("L_T3_Br65_KalNeg_OICfmPos",    lo[(lo["br_e233_dir"] >= 0.65) & (lo["oi_chg1_cfm"] > 0.25) & (lo["kal_iz"] < -1.0) & (lo["z_pm288"] > 1.3)]),
        ("L_T4_Br65_LiqDom80_OICfmPos",  lo[(lo["br_e233_dir"] >= 0.65) & (lo["oi_chg1_cfm"] > 0.0) & (lo["liq_dom"] >= 0.80) & (lo["z_pm288"] > 1.5)]),
        ("L_T5_BTCBull_OICfmPos_E233",   lo[(lo["btc_e233_aligned"] == 1) & (lo["ema_aligned"] == 1) & (lo["oi_chg1_cfm"] > 0.25) & (lo["z_pm288"] > 1.5)]),
    ]
    stage_d: dict[str, Any] = {}
    for name, raw_sub in combos:
        no = _non_overlap(raw_sub)
        u22 = no[no["in_d11"] == 0]
        d11c = _cap_portfolio(no[no["in_d11"] == 1], 2, 1, 1)
        sa = _stats(no["r_step3"].to_numpy(), 5.26, 25)
        stk = _stats(no["r_step3_tk"].to_numpy(), 5.26, 25)
        s2x = _stats(no["r_step3_mk2x"].to_numpy(), 5.26, 25)
        su = _stats(u22["r_step3"].to_numpy(), 5.26, 25)
        sd = _stats(d11c["r_step3"].to_numpy(), 5.26, 25)
        sdt = _stats(d11c["r_step3_tk"].to_numpy(), 5.26, 25)
        si = _stats(no[no["split"] == "IS"]["r_step3"].to_numpy(), 2.33, 25)
        so = _stats(no[no["is_oos"]]["r_step3"].to_numpy(), 1.92, 25)
        yr_pos = int(sum(1 for _, yg in no.groupby("year") if yg["r_step3"].sum() > 0))
        yr_tot = int(no["year"].nunique())
        eg = _eigen_risk(no)
        stage_d[name] = {
            "all33": sa, "taker": stk, "mk2x": s2x, "unseen22": su,
            "d11_cap": sd, "d11_cap_tk": sdt, "is": si, "oos": so,
            "yr_pos": f"{yr_pos}/{yr_tot}", "eigen": eg,
        }
        print(f"  {name:28s} | N={sa['n']:5d} PF={sa['pf']:.3f} {sa['net_r']:+7.1f}R t={sa['t']:+.2f} DD={sa['dd']:5.1f} {yr_pos}/{yr_tot}y | Mk2x={s2x['net_r']:+6.1f} Tk={stk['net_r']:+6.1f} | U22={su['net_r']:+6.1f}({su['pf']:.2f}) | D11c={sd['net_r']:+6.1f}({sd['pf']:.2f},t={sd['t']:+.2f},Tk={sdt['net_r']:+5.1f}) | PC1={eg['pc1_pct']}% Neff={eg['n_eff']}")

    # Per-major breakdown comparing C0, C1, C3, C11, C12
    print("\n=== [STAGE D2] MAJOR ASSETS BREAKDOWN (BTC/ETH/SOL/XRP/XAU/XAG/LINK, non-overlap maker) ===")
    maj_tbl: dict[str, dict[str, Any]] = {}
    c_map = {n: _non_overlap(r) for n, r in combos if n in ("C0_LIVE_Z2_V05", "C1_CAL_Z13_V10", "C3_CAL_OINoFlush", "C11_CAL_TREND_2of3_HKG", "C12_CAL_TREND_Score_Ge2", "C14_NOEMA_Br60_KalNeg_OICfm")}
    for sym in MAJORS:
        maj_tbl[sym] = {}
        line = []
        for cname, cdf in c_map.items():
            g = cdf[cdf["sym"] == sym]
            st = _stats(g["r_step3"].to_numpy(), 5.26, 6)
            maj_tbl[sym][cname] = st
            line.append(f"{cname[:3]}:{st['net_r']:+.1f}({st['pf']:.2f},n={st['n']})")
        print(f"  {sym:5s} | " + " | ".join(line))
    out["stage_d_combos"] = stage_d
    out["stage_d2_majors"] = maj_tbl

    # Combined L+S check (Best Short C12/C3 vs Best Short + Best Long L_T3/L_T2)
    best_s = _cap_portfolio(_non_overlap(sh[cal & (sh["oi_chg1"] > -0.35)]), 2, 1, 1)
    best_l = _cap_portfolio(_non_overlap(lo[(lo["br_e233_dir"] >= 0.65) & (lo["oi_chg1_cfm"] > 0.25) & (lo["kal_iz"] < -1.0) & (lo["z_pm288"] > 1.3)]), 2, 1, 1)
    comb_ls = _cap_portfolio(pd.concat([best_s, best_l], ignore_index=True), 2, 1, 1)
    comb_d11 = _cap_portfolio(pd.concat([best_s[best_s["in_d11"] == 1], best_l[best_l["in_d11"] == 1]], ignore_index=True), 2, 1, 1)
    out["combined_ls"] = {
        "short_only_2c1m": _stats(best_s["r_step3"].to_numpy(), 5.26, 10),
        "long_only_2c1m": _stats(best_l["r_step3"].to_numpy(), 5.26, 10),
        "combined_all33_2c1m": _stats(comb_ls["r_step3"].to_numpy(), 5.26, 10),
        "combined_d11_2c1m": _stats(comb_d11["r_step3"].to_numpy(), 5.26, 10),
    }
    print("\n=== [STAGE D3] SHORT-ONLY vs LONG-ONLY vs COMBINED L+S (2C+1M capped) ===")
    for k, v in out["combined_ls"].items():
        print(f"  {k:24s} | N={v['n']:4d} WR={v['wr']:4.1f}% PF={v['pf']:.3f} {v['net_r']:+7.1f}R DD={v['dd']:5.1f} t={v['t']:+.2f}")

    # Save JSON
    REP_JSON.parent.mkdir(parents=True, exist_ok=True)
    REP_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"\nSaved JSON: {REP_JSON}")

    # -----------------------------------------------------------------------
    # STAGE E: Crisp 6-Panel Publication Chart
    # -----------------------------------------------------------------------
    plt.rcParams.update({"figure.facecolor": "#0b0f19", "axes.facecolor": "#111827", "axes.edgecolor": "#374151",
                         "text.color": "#e5e7eb", "axes.labelcolor": "#d1d5db", "xtick.color": "#9ca3af",
                         "ytick.color": "#9ca3af", "grid.color": "#1f2937", "font.size": 8.5})
    fig, axes = plt.subplots(3, 2, figsize=(15, 13.5))
    fig.suptitle("360° Quant Research Round 2 — Causal Audit, Feature Ablation, Expanding WF (2023–2026) & Portfolio Stress",
                 fontsize=13, fontweight="bold", y=0.985, color="#f9fafb")

    # P1: Artifact Audit — Net vs Gross vs Fixed RR2 OOS IC (SHORT)
    ax = axes[0, 0]
    a_sh = pd.DataFrame(stage_a["short"]).head(12)
    y_pos = np.arange(len(a_sh))
    h = 0.25
    ax.barh(y_pos - h, a_sh["net_s3_oos"], h, color="#38bdf8", label="Net STEP3 (OOS)")
    ax.barh(y_pos, a_sh["gross_s3_oos"], h, color="#10b981", label="Gross STEP3 (cost-free)")
    ax.barh(y_pos + h, a_sh["gross_rr2_oos"], h, color="#f59e0b", label="Gross RR2 (cost-free)")
    ax.axvline(0, color="#6b7280", lw=0.8)
    ax.set_yticks(y_pos)
    ax.set_yticklabels(a_sh["feat"], fontsize=7.5)
    ax.invert_yaxis()
    ax.set_title("1. Artifact vs Real Alpha Audit (SHORT OOS Spearman IC)")
    ax.legend(fontsize=7, loc="lower right")
    ax.grid(True, axis="x", alpha=0.4)

    # P2: Expanding WF 2023-2026 — SHORT_STEP3_NOVOL
    ax = axes[0, 1]
    wf_s = wf_curves.get("SHORT_STEP3_NOVOL", pd.DataFrame())
    if len(wf_s):
        dt_b = pd.to_datetime(wf_s["confirm_ts"], unit="s", utc=True)
        ax.plot(dt_b, wf_s["r_step3"].cumsum(), color="#94a3b8", lw=1.2, alpha=0.8, label=f"Base ALL33 ({wf_s['r_step3'].sum():+.0f}R)")
        sel = wf_s[wf_s["sel_reg_causal"]]
        if len(sel):
            ax.plot(pd.to_datetime(sel["confirm_ts"], unit="s", utc=True), sel["r_step3"].cumsum(),
                    color="#10b981", lw=2.0, label=f"Causal Huber-Reg Top50% ({sel['r_step3'].sum():+.0f}R)")
            ax.plot(pd.to_datetime(sel["confirm_ts"], unit="s", utc=True), sel["r_step3_tk"].cumsum(),
                    color="#f59e0b", lw=1.3, ls="--", label=f"Causal Reg TAKER ({sel['r_step3_tk'].sum():+.0f}R)")
    ax.set_title("2. Expanding WF 2023–2026: SHORT_STEP3 (No Vol/Cal Proxies)")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%y-%m"))
    ax.legend(fontsize=7, loc="upper left")
    ax.grid(True, alpha=0.4)

    # P3: Expanding WF 2023-2026 — SHORT_ALL_NOVOL vs LONG_ALL_NOVOL
    ax = axes[1, 0]
    wf_sa = wf_curves.get("SHORT_ALL_NOVOL", pd.DataFrame())
    wf_la = wf_curves.get("LONG_ALL_NOVOL", pd.DataFrame())
    if len(wf_sa):
        sel = wf_sa[wf_sa["sel_reg_causal"]]
        ax.plot(pd.to_datetime(wf_sa["confirm_ts"], unit="s", utc=True), wf_sa["r_step3"].cumsum(), color="#475569", lw=1.0, alpha=0.7, label=f"SHORT_ALL Base ({wf_sa['r_step3'].sum():+.0f}R)")
        if len(sel):
            ax.plot(pd.to_datetime(sel["confirm_ts"], unit="s", utc=True), sel["r_step3"].cumsum(), color="#22d3ee", lw=2.0, label=f"SHORT_ALL CausalReg Top20% ({sel['r_step3'].sum():+.0f}R)")
            ax.plot(pd.to_datetime(sel["confirm_ts"], unit="s", utc=True), sel["r_step3_tk"].cumsum(), color="#06b6d4", lw=1.2, ls=":", label=f"SHORT_ALL Taker ({sel['r_step3_tk'].sum():+.0f}R)")
    if len(wf_la):
        sel_l = wf_la[wf_la["sel_reg_causal"]]
        if len(sel_l):
            ax.plot(pd.to_datetime(sel_l["confirm_ts"], unit="s", utc=True), sel_l["r_step3"].cumsum(), color="#f43f5e", lw=1.6, label=f"LONG_ALL CausalReg Top20% ({sel_l['r_step3'].sum():+.0f}R)")
    ax.axhline(0, color="#6b7280", lw=0.8)
    ax.set_title("3. Expanding WF: NO-EMA Top (SHORT) vs Bottom (LONG) Top 20%")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%y-%m"))
    ax.legend(fontsize=7, loc="upper left")
    ax.grid(True, alpha=0.4)

    # P4: Feature Ablation Bar Chart (OOS 2025-2026 PF: FULL vs NO_VOL_CAL vs PURE_ALPHA)
    ax = axes[1, 1]
    run_keys = ["FULL_CLS", "FULL_REG", "NO_VOL_CAL_CLS", "NO_VOL_CAL_REG", "PURE_ALPHA_CLS", "PURE_ALPHA_REG"]
    x = np.arange(len(run_keys))
    w = 0.27
    pfs_ss = [stage_b["SHORT_STEP3"]["runs"][k]["maker"]["pf"] for k in run_keys]
    pfs_sa = [stage_b["SHORT_ALL_NOEMA"]["runs"][k]["maker"]["pf"] for k in run_keys]
    pfs_la = [stage_b["LONG_ALL_NOEMA"]["runs"][k]["maker"]["pf"] for k in run_keys]
    ax.bar(x - w, pfs_ss, w, color="#10b981", label="SHORT_STEP3 Top50%")
    ax.bar(x, pfs_sa, w, color="#38bdf8", label="SHORT_ALL Top20%")
    ax.bar(x + w, pfs_la, w, color="#f43f5e", label="LONG_ALL Top20%")
    ax.axhline(1.0, color="#e5e7eb", lw=0.9, ls="--")
    ax.set_xticks(x)
    ax.set_xticklabels(run_keys, rotation=20, ha="right", fontsize=7.5)
    ax.set_ylim(0.75, 1.55)
    ax.set_title("4. Feature Ablation: OOS 2025–2026 Profit Factor (CLS vs Huber-REG)")
    ax.legend(fontsize=7)
    ax.grid(True, axis="y", alpha=0.4)

    # P5: Citadel Rule Combos (ALL33 vs D11 2C+1M Net R)
    ax = axes[2, 0]
    plot_c = ["C0_LIVE_Z2_V05", "C1_CAL_Z13_V10", "C2_CAL_OICfmNeg", "C3_CAL_OINoFlush",
              "C4_CAL_OINoFlush_OICfmNeg", "C5_CAL_OINoFlush_KER30", "C6_CAL_OINoFlush_Hurst50",
              "C7_CAL_OINoFlush_GarchZ10", "C11_CAL_TREND_2of3_HKG", "C14_NOEMA_Br60_KalNeg_OICfm",
              "L_BASE_E233_Z2", "L_T3_Br65_KalNeg_OICfmPos"]
    yc = np.arange(len(plot_c))
    vals_a = [stage_d[k]["all33"]["net_r"] for k in plot_c]
    vals_t = [stage_d[k]["taker"]["net_r"] for k in plot_c]
    ax.barh(yc - 0.18, vals_a, 0.35, color=["#f43f5e" if v < 0 else "#10b981" for v in vals_a], label="Maker Net R")
    ax.barh(yc + 0.18, vals_t, 0.35, color=["#fb7185" if v < 0 else "#38bdf8" for v in vals_t], alpha=0.85, label="Taker Net R")
    ax.axvline(0, color="#9ca3af", lw=0.8)
    ax.set_yticks(yc)
    ax.set_yticklabels([k[:22] for k in plot_c], fontsize=7)
    ax.invert_yaxis()
    ax.set_title("5. Citadel Rule-Stacking Combos (ALL33 Net R: Maker vs Taker)")
    ax.legend(fontsize=7, loc="lower right")
    ax.grid(True, axis="x", alpha=0.4)

    # P6: DELTA11 2C+1M Capped Equity Curves (C0 vs C1 vs C3 vs C11 vs L_T3)
    ax = axes[2, 1]
    curve_defs = [
        ("C0 LIVE (Z>2)", sh[bs & (sh["z_pm288"] > 2.0) & (sh["vol_z"] >= 0.5)], "#94a3b8", 1.3),
        ("C1 CAL (Z>1.3)", sh[cal], "#38bdf8", 1.5),
        ("C3 CAL+OINoFlush", sh[cal & (sh["oi_chg1"] > -0.35)], "#10b981", 2.0),
        ("C11 +2of3 HKG", sh[cal & (sh["oi_chg1"] > -0.35) & (((sh["hurst48"] > 0.50).astype(int) + (sh["ker16"] > 0.30).astype(int) + (sh["garch_z"] > 1.0).astype(int)) >= 2)], "#f59e0b", 1.6),
        ("L_T3 Best LONG", lo[(lo["br_e233_dir"] >= 0.65) & (lo["oi_chg1_cfm"] > 0.25) & (lo["kal_iz"] < -1.0) & (lo["z_pm288"] > 1.3)], "#f43f5e", 1.3),
    ]
    for lbl, sub_c, col, lw in curve_defs:
        dc = _cap_portfolio(_non_overlap(sub_c[sub_c["in_d11"] == 1]), 2, 1, 1)
        if len(dc):
            ax.plot(pd.to_datetime(dc["confirm_ts"], unit="s", utc=True), dc["r_step3"].cumsum(),
                    color=col, lw=lw, label=f"{lbl} ({dc['r_step3'].sum():+.0f}R, n={len(dc)})")
    ax.axhline(0, color="#6b7280", lw=0.8)
    ax.set_title("6. DELTA11 2C+1M Capped Portfolio Equity Curves (2021–2026)")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%y-%m"))
    ax.legend(fontsize=7, loc="upper left")
    ax.grid(True, alpha=0.4)

    fig.tight_layout(rect=[0, 0, 1, 0.968])
    fig.savefig(OUT_PNG, dpi=150)
    plt.close(fig)
    print(f"Saved PNG: {OUT_PNG} (elapsed {time.time()-t0:.1f}s)")


if __name__ == "__main__":
    main()
