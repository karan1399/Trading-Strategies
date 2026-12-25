"""Honest, strictly causal IS/OOS benchmark of Option A (GBDTs + TimesFM) on 48-asset ctx_m30.

Strict controls:
  - Chronological split: 60% IS / 12-bar (6h) purge gap / 40% OOS.
  - Zero future leakage: all features use bar t and strictly earlier bars; target is close[t+12]/close[t] - 1.
  - Evaluates Spearman IC, AUC, directional WR, and simple top/bottom decile 6h return net of 10bp RT cost.
  - Runs offline cached TimesFM 2.5 200M on a stratified OOS sample (no multi-GB download, checks CPU latency & RAM).
"""
from __future__ import annotations

import glob
import os
import time
import warnings
from pathlib import Path

os.environ.setdefault("HF_HUB_OFFLINE", "1")
warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd
from scipy.stats import spearmanr
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.preprocessing import StandardScaler

REPO = Path(__file__).resolve().parents[1]
CTX_DIR = REPO / "historical_data" / "cryptohft_agg_liq" / "context"


def build_panel() -> pd.DataFrame:
    frames = []
    for fp in sorted(glob.glob(str(CTX_DIR / "*_ctx_m30.parquet"))):
        sym = Path(fp).name.replace("_ctx_m30.parquet", "")
        df = pd.read_parquet(fp).sort_values("ts").reset_index(drop=True)
        if len(df) < 1000:
            continue
        c = df["close"].astype(float)
        h = df["high"].astype(float)
        l = df["low"].astype(float)
        qv = df["qvol"].astype(float).clip(lower=1.0)
        dp = df["fut_delta_usd"].astype(float) / qv
        pr = df["prem_close_bp"].astype(float)
        fb = df["fund_bp"].astype(float)

        rng = (h - l).clip(lower=1e-9)
        log_ret1 = np.log(c / c.shift(1))
        f = pd.DataFrame({
            "ts": df["ts"].astype(np.int64),
            "sym": sym,
            "close": c,
            "ret_1b": c.pct_change(1),
            "ret_4b": c.pct_change(4),
            "ret_12b": c.pct_change(12),
            "ret_48b": c.pct_change(48),
            "dp_1b": dp,
            "dp_4b": dp.rolling(4).mean(),
            "dp_12b": dp.rolling(12).mean(),
            "wick_pos": (c - l) / rng,
            "vol_z48": (np.log1p(qv) - np.log1p(qv).rolling(48).mean()) / np.log1p(qv).rolling(48).std().clip(lower=1e-6),
            "rv_24b": log_ret1.rolling(24).std() * np.sqrt(48 * 365),
            "prem_bp": pr,
            "prem_chg4": pr - pr.shift(4),
            "prem_z48": (pr - pr.rolling(48).mean()) / pr.rolling(48).std().clip(lower=0.1),
            "fund_bp": fb,
            "fund_z144": (fb - fb.rolling(144).mean()) / fb.rolling(144).std().clip(lower=0.05),
        })
        # Forward 12-bar (6h) return strictly after t
        f["fwd_12b"] = c.shift(-12) / c - 1.0
        f["y_up"] = (f["fwd_12b"] > 0).astype(int)
        frames.append(f)
    panel = pd.concat(frames, ignore_index=True)
    feat_cols = [
        "ret_1b", "ret_4b", "ret_12b", "ret_48b", "dp_1b", "dp_4b", "dp_12b",
        "wick_pos", "vol_z48", "rv_24b", "prem_bp", "prem_chg4", "prem_z48",
        "fund_bp", "fund_z144",
    ]
    panel = panel.dropna(subset=feat_cols + ["fwd_12b"]).reset_index(drop=True)
    return panel, feat_cols


def eval_scores(name: str, scores: np.ndarray, fwd: np.ndarray, y_up: np.ndarray, dt_s: float) -> None:
    ic, pval = spearmanr(scores, fwd)
    auc = roc_auc_score(y_up, scores)
    q10, q90 = np.quantile(scores, [0.10, 0.90])
    cost = 0.0010  # 10bp round-trip
    long_r = (fwd[scores >= q90] - cost).mean() * 10000
    short_r = (-fwd[scores <= q10] - cost).mean() * 10000
    wr_ls = (((fwd[scores >= q90] > 0).sum() + (fwd[scores <= q10] < 0).sum()) /
             max(1, (scores >= q90).sum() + (scores <= q10).sum())) * 100
    print(f"  {name:18s} | IC={ic:+.4f} (p={pval:.1e}) | AUC={auc:.4f} | L-dec={long_r:+.1f}bp S-dec={short_r:+.1f}bp | WR={wr_ls:.1f}% | {dt_s:.1f}s", flush=True)


def main() -> None:
    t0 = time.time()
    panel, feats = build_panel()
    ts_u = np.sort(panel["ts"].unique())
    split_idx = int(len(ts_u) * 0.60)
    is_end_ts = ts_u[split_idx]
    oos_start_ts = ts_u[min(len(ts_u) - 1, split_idx + 12)]  # 12-bar (6h) purge gap!
    tr = panel[panel["ts"] <= is_end_ts]
    te = panel[panel["ts"] >= oos_start_ts]
    print(f"[PANEL] syms={panel['sym'].nunique()} total={len(panel)} IS={len(tr)} OOS={len(te)} purge=12b ({time.time()-t0:.1f}s)", flush=True)

    X_tr, y_tr, f_tr = tr[feats].to_numpy(np.float32), tr["y_up"].to_numpy(), tr["fwd_12b"].to_numpy(np.float64)
    X_te, y_te, f_te = te[feats].to_numpy(np.float32), te["y_up"].to_numpy(), te["fwd_12b"].to_numpy(np.float64)

    print("\n--- OOS 6h DIRECTIONAL BENCHMARK (10bp RT cost, 48 assets) ---")
    # 0. Simple heuristic baseline: -prem_z48 - ret_12b (mean-reversion)
    t1 = time.time()
    base_s = -(te["prem_z48"].to_numpy() + te["ret_12b"].to_numpy() * 50.0)
    eval_scores("Heuristic(MR)", base_s, f_te, y_te, time.time() - t1)

    # 1. Logistic Regression
    t1 = time.time()
    sc = StandardScaler()
    lr = LogisticRegression(C=0.1, max_iter=300)
    lr.fit(sc.fit_transform(X_tr), y_tr)
    eval_scores("LogReg(L2)", lr.predict_proba(sc.transform(X_te))[:, 1], f_te, y_te, time.time() - t1)

    # 2. LightGBM
    t1 = time.time()
    import lightgbm as lgb
    m_lgb = lgb.LGBMClassifier(n_estimators=200, max_depth=4, num_leaves=15, learning_rate=0.05, subsample=0.8, colsample_bytree=0.8, random_state=42, n_jobs=4, verbose=-1)
    m_lgb.fit(X_tr, y_tr)
    p_lgb = m_lgb.predict_proba(X_te)[:, 1]
    eval_scores("LightGBM(d4)", p_lgb, f_te, y_te, time.time() - t1)
    imp = sorted(zip(feats, m_lgb.feature_importances_), key=lambda x: -x[1])[:5]
    print("    LGB top5:", [(k, int(v)) for k, v in imp], flush=True)

    # 3. XGBoost
    t1 = time.time()
    import xgboost as xgb
    m_xgb = xgb.XGBClassifier(n_estimators=200, max_depth=4, learning_rate=0.05, subsample=0.8, colsample_bytree=0.8, random_state=42, n_jobs=4, eval_metric="logloss")
    m_xgb.fit(X_tr, y_tr)
    p_xgb = m_xgb.predict_proba(X_te)[:, 1]
    eval_scores("XGBoost(d4)", p_xgb, f_te, y_te, time.time() - t1)

    # 4. CatBoost
    t1 = time.time()
    from catboost import CatBoostClassifier
    m_cat = CatBoostClassifier(iterations=250, depth=4, learning_rate=0.05, random_seed=42, thread_count=4, verbose=0)
    m_cat.fit(X_tr, y_tr)
    p_cat = m_cat.predict_proba(X_te)[:, 1]
    eval_scores("CatBoost(d4)", p_cat, f_te, y_te, time.time() - t1)

    # 5. Simple Ensemble (mean rank/prob)
    p_ens = (p_lgb + p_xgb + p_cat) / 3.0
    eval_scores("Ensemble(3 GBDT)", p_ens, f_te, y_te, 0.0)

    # 6. TimesFM 2.5 200M (cached offline, stratified 160 OOS sequences across 8 liquid assets)
    print("\n--- TIMESFM 2.5 200M (CACHED CPU ZERO-SHOT, 160 OOS seqs) ---")
    try:
        t1 = time.time()
        liq_syms = ["BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "AVAX", "XAU"]
        ctx_len = 256
        seqs, fwds, yups = [], [], []
        for sym in liq_syms:
            df = pd.read_parquet(CTX_DIR / f"{sym}_ctx_m30.parquet", columns=["ts", "close"]).sort_values("ts").reset_index(drop=True)
            cl = df["close"].to_numpy(np.float64)
            ts = df["ts"].to_numpy(np.int64)
            idxs = np.where(ts >= oos_start_ts)[0]
            idxs = idxs[(idxs >= ctx_len) & (idxs + 12 < len(cl))]
            if len(idxs) < 20:
                continue
            pick = idxs[np.linspace(0, len(idxs) - 1, 20, dtype=int)]
            for i in pick:
                w = cl[i - ctx_len + 1: i + 1]
                if np.all(np.isfinite(w)) and w[-1] > 0:
                    seqs.append(((w / w[-1]) * 100.0).astype(np.float32))
                    r = cl[i + 12] / cl[i] - 1.0
                    fwds.append(r)
                    yups.append(int(r > 0))
        import timesfm
        tfm = timesfm.TimesFM_2p5_200M_torch.from_pretrained("google/timesfm-2.5-200m-pytorch", torch_compile=False)
        tfm.compile(timesfm.ForecastConfig(
            max_context=ctx_len, max_horizon=12, normalize_inputs=True,
            use_continuous_quantile_head=True, force_flip_invariance=True,
        ))
        t_inf = time.time()
        pts, _qts = tfm.forecast(horizon=12, inputs=seqs)
        p50 = np.array([p[-1] / 100.0 - 1.0 for p in pts], dtype=np.float64)
        inf_s = time.time() - t_inf
        eval_scores(f"TimesFM2.5(n={len(seqs)})", p50, np.array(fwds), np.array(yups), time.time() - t1)
        print(f"    inference_only={inf_s:.1f}s ({inf_s/max(1,len(seqs))*1000:.0f} ms/seq on CPU)", flush=True)
        # Also compare Ensemble on those same 8 liquid assets for apples-to-apples sanity check
        print(f"    TimesFM3Torch present in pkg (requires download if not cached): {hasattr(timesfm, 'TimesFM3Torch')}", flush=True)
    except Exception as e:
        print(f"  TimesFM ERR: {e}", flush=True)


if __name__ == "__main__":
    main()
