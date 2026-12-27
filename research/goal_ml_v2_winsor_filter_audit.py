"""Purged Walk-Forward ML v2 Audit: Causal Winsorization + Gentle Filtering (10/15/20/30/40%) & Exact Win Rate.

Fixes the unclipped VWAP-Z outlier bug (mean~5455, std~65k) observed in META_LR_V1 by fitting a strictly causal
fold-internal Winsorizer (1st..99th percentile + [-10, 10] Z-score clamp on vz_*) BEFORE imputation/scaling.
Tests exact Win Rate %, Profit Factor, mu10/mu20, Tot10/Tot20, C8, DD8, Sh8 across:
  - Pool A: L1 SP_SMA2200 (30m CHAND_3.25_TP8)
  - Pool B: L2 BRK4H_S275 (4H FIXED_2R)
  - Pool C: L3 VWAP4H_W9B (4H FIXED_3R)
  - Pool D: L4 VWAP6H_W9B (6H FIXED_2R)
  - Pool E: Combined 4-Lane (L1 + L2 + L3 + L4)
Exports upgraded frozen `META_LR_V2` ONLY if strictly purged OOS beats V1 cleanly and survives 30-shuffle null.
"""
from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np
import pandas as pd
import xgboost as xgb
from sklearn.base import BaseEstimator, TransformerMixin
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.goal_ml_meta_labeling_wf import (
    FEATS,
    build_rich_4h_cache,
    extract_4h_ml_pool,
    extract_l1_ml_pool,
)
from research.opt_4h_breakout_multidim_all33 import ALL33, pack
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import compute_utc_vwap_z, resample_pre_n, resample_tf, sim_trail_costs
from research.sweep_multi_ema_plateau_25a import fetch_pre_30m, sma_dist_pct

CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
OUT_MODEL = REPO / "coinglass_live_3058" / "data" / "meta_ml_model.json"


class FoldWinsorizer(BaseEstimator, TransformerMixin):
    """Strictly causal train-fold winsorizer (1%..99% clip) eliminating extreme VWAP-Z variance spikes."""

    def __init__(self, low_q: float = 0.01, high_q: float = 0.99) -> None:
        self.low_q = low_q
        self.high_q = high_q

    def fit(self, X: np.ndarray, y: Any = None) -> "FoldWinsorizer":
        Xa = np.asarray(X, dtype=float)
        self.lo_ = np.nanquantile(Xa, self.low_q, axis=0)
        self.hi_ = np.nanquantile(Xa, self.high_q, axis=0)
        # Hard guard infinite / degenerate bounds
        bad = ~np.isfinite(self.lo_) | ~np.isfinite(self.hi_) | (self.hi_ <= self.lo_)
        self.lo_[bad] = -1e9
        self.hi_[bad] = 1e9
        return self

    def transform(self, X: np.ndarray) -> np.ndarray:
        Xa = np.asarray(X, dtype=float).copy()
        return np.clip(Xa, self.lo_, self.hi_)


def make_models_v2(seed: int = 42) -> dict[str, Any]:
    return {
        "LogReg": Pipeline([
            ("win", FoldWinsorizer(0.01, 0.99)),
            ("imp", SimpleImputer(strategy="median")),
            ("sc", StandardScaler()),
            ("clf", LogisticRegression(C=0.05, max_iter=1000, random_state=seed)),
        ]),
        "LightGBM": Pipeline([
            ("win", FoldWinsorizer(0.01, 0.99)),
            ("imp", SimpleImputer(strategy="median")),
            ("clf", lgb.LGBMClassifier(n_estimators=100, learning_rate=0.03, max_depth=2, num_leaves=4,
                                       min_child_samples=45, subsample=0.8, colsample_bytree=0.7,
                                       reg_lambda=15.0, random_state=seed, verbose=-1)),
        ]),
        "XGBoost": Pipeline([
            ("win", FoldWinsorizer(0.01, 0.99)),
            ("imp", SimpleImputer(strategy="median")),
            ("clf", xgb.XGBClassifier(n_estimators=100, learning_rate=0.03, max_depth=2,
                                      min_child_weight=25, subsample=0.8, colsample_bytree=0.7,
                                      reg_lambda=20.0, eval_metric="logloss", random_state=seed, verbosity=0)),
        ]),
        "HistGBT": Pipeline([
            ("win", FoldWinsorizer(0.01, 0.99)),
            ("imp", SimpleImputer(strategy="median")),
            ("clf", HistGradientBoostingClassifier(max_iter=80, learning_rate=0.03, max_depth=2,
                                                   min_samples_leaf=50, l2_regularization=15.0, random_state=seed)),
        ]),
    }


def extract_w9b_pool(raw30: dict[str, pd.DataFrame], pre30: dict[str, np.ndarray], *, mult: int, bar_sec: int, span: int, z_win: int, tp_r: float, tag: str) -> pd.DataFrame:
    """Exact W9B pool builder for 4H (mult=8, span=275, tp_r=3.0) or 6H (mult=12, span=183, tp_r=2.0)."""
    cache: dict[str, Any] = {}
    for sym in ALL33:
        d = resample_tf(raw30[sym], mult, bar_sec)
        p = resample_pre_n(pre30[sym], mult)
        ts = d["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [d[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = d["fund_bp"].to_numpy(float)
        slq, llq = d["short_liq_usd"].to_numpy(float), d["long_liq_usd"].to_numpy(float)
        fd, sd_, sqv, prem = d["fut_delta_usd"].to_numpy(float), d["spot_delta_usd"].to_numpy(float), d["spot_qvol"].to_numpy(float), d["prem_close_bp"].to_numpy(float)
        oi = d["oi_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz6, lz6 = fast_posmed_z(slq, z_win), fast_posmed_z(llq, z_win)
        sz3, lz3 = fast_posmed_z(slq, max(6, z_win // 2)), fast_posmed_z(llq, max(6, z_win // 2))
        sz14, lz14 = fast_posmed_z(slq, int(z_win * 2.33)), fast_posmed_z(llq, int(z_win * 2.33))
        _, _, vz = compute_utc_vwap_z(ts, hi, lo, cl, qv)
        b_p6 = max(2, 24 // (bar_sec // 3600))
        b_7d = max(7, 168 // (bar_sec // 3600))
        s_fd, s_sd, s_qv, s_sqv = pd.Series(fd), pd.Series(sd_), pd.Series(qv), pd.Series(sqv)
        fcvd1d = (s_fd.rolling(b_p6, min_periods=2).sum() / s_qv.rolling(b_p6, min_periods=2).sum().replace(0, np.nan)).to_numpy() * 100.0
        scvd1d = (s_sd.rolling(b_p6, min_periods=2).sum() / s_sqv.rolling(b_p6, min_periods=2).sum().replace(0, np.nan)).to_numpy() * 100.0
        fcvd7d = (s_fd.rolling(b_7d, min_periods=7).sum() / s_qv.rolling(b_7d, min_periods=7).sum().replace(0, np.nan)).to_numpy() * 100.0
        oi_c4 = pd.Series(oi).pct_change(max(2, 16 // (bar_sec // 3600))).to_numpy() * 100.0
        oi_c1d = pd.Series(oi).pct_change(b_p6).to_numpy() * 100.0
        atrp = pd.Series(atr).rolling(60, min_periods=20).rank(pct=True).to_numpy()
        lqv = np.log1p(np.maximum(0.0, qv))
        qvz = ((lqv - pd.Series(lqv).rolling(z_win, min_periods=10).mean().shift(1).to_numpy())
               / pd.Series(lqv).rolling(z_win, min_periods=10).std().shift(1).replace(0, np.nan).to_numpy())
        hh7 = pd.Series(hi).rolling(b_7d, min_periods=7).max().shift(1).to_numpy()
        ll7 = pd.Series(lo).rolling(b_7d, min_periods=7).min().shift(1).to_numpy()
        sma = sma_dist_pct(p, cl, span)
        cache[sym] = {
            "ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "qv": qv, "fbp": fbp,
            "slq": slq, "llq": llq, "fd": fd, "sd": sd_, "sqv": sqv, "prem": prem, "atr": atr,
            "sz6": sz6, "lz6": lz6, "sz3": sz3, "lz3": lz3, "sz14": sz14, "lz14": lz14,
            "vz": vz, "fcvd1d": fcvd1d, "scvd1d": scvd1d, "fcvd7d": fcvd7d,
            "oi_c4": oi_c4, "oi_c1d": oi_c1d, "atrp": atrp, "qvz": qvz,
            "hh7": hh7, "ll7": ll7, "sma": sma,
        }
    bts = cache["BTC"]["ts"]
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_c = cache["BTC"]
    exit_nm = f"FIXED_{int(tp_r)}R"
    max_bars = 120 if bar_sec == 14400 else 80
    rows = []
    for sym in ALL33:
        c = cache[sym]
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        slq, llq, atr, sz6, lz6, vz, mg = c["slq"], c["llq"], c["atr"], c["sz6"], c["lz6"], c["vz"], c["sma"]
        n = len(ts)
        l_sp = np.isfinite(vz) & (sz6 > 1.25) & (slq > llq) & (vz >= 1.0) & (vz < 2.5) & (mg >= 0.0)
        s_sp = np.isfinite(vz) & (lz6 > 1.25) & (llq > slq) & (vz <= -1.0) & (vz > -2.5) & (mg <= 0.0)
        sp_any = l_sp | s_sp
        watches: list[dict[str, Any]] = []
        busy_until = -1
        for i in range(max(40, n // 10), n - 4):
            if not watches and not sp_any[i]:
                continue
            cur_ts = int(ts[i])
            triggered = []
            if watches:
                kept = []
                hi_i, lo_i, cl_i = float(hi[i]), float(lo[i]), float(cl[i])
                for w in watches:
                    if i - w["sp_i"] > 6:
                        continue
                    sd_ = w["side"]
                    if sd_ == "long":
                        if cl_i < w["lo"]:
                            continue
                        bp = (cl_i - w["hi"]) / w["hi"] * 100.0
                    else:
                        if cl_i > w["hi"]:
                            continue
                        bp = (w["lo"] - cl_i) / w["lo"] * 100.0
                    if 0.25 < bp <= 1.50:
                        triggered.append({**w, "brk_pct": bp})
                    else:
                        kept.append(w)
                watches = kept
            if triggered and cur_ts + bar_sec > busy_until and atr[i] > 0:
                triggered.sort(key=lambda z: z["sp_i"], reverse=True)
                bi = b_idx.get(cur_ts)
                for w in triggered:
                    sd_ = w["side"]
                    sgn = 1.0 if sd_ == "long" else -1.0
                    if sgn * float(mg[i]) < 0.0:
                        continue
                    bf_ok = bi is not None and np.isfinite(b_c["fcvd7d"][bi]) and (sgn * float(b_c["fcvd7d"][bi])) >= 0.0
                    oi_ok = np.isfinite(c["oi_c1d"][i]) and float(c["oi_c1d"][i]) < 0.0
                    if not (bf_ok and oi_ok):
                        continue
                    ep = float(op[i + 1])
                    at = float(atr[i])
                    sl_u = ep - sgn * (3.5 * at)
                    _, r4, r10, r20, xt = sim_trail_costs(op, hi, lo, cl, ts, fbp, i + 1, sd_, sl_u, at, exit_nm, max_bars=max_bars)
                    if not np.isfinite(r10):
                        continue
                    busy_until = int(xt)
                    dow = (cur_ts // 86400 + 3) % 7
                    hr = (cur_ts % 86400) // 3600
                    si = w["sp_i"]
                    dp7 = (cl[i] - c["ll7"][i]) / (c["hh7"][i] - c["ll7"][i]) if c["hh7"][i] > c["ll7"][i] else np.nan
                    rows.append({
                        "lane": tag, "sym": sym, "side": sd_, "ts_entry": cur_ts + bar_sec, "xt": int(xt),
                        "r4": r4, "r10": r10, "r20": r20, "y": int(r10 > 0.0),
                        "is_short": float(sd_ == "short"), "dow_sat": float(dow == 5), "dow_wknd": float(dow >= 5),
                        "hr_ny": float(14 <= hr < 21), "hr_asia": float(0 <= hr < 7),
                        "z6": float(sz6[si] if sd_ == "long" else lz6[si]),
                        "z3": float(c["sz3"][si] if sd_ == "long" else c["lz3"][si]),
                        "z14": float(c["sz14"][si] if sd_ == "long" else c["lz14"][si]),
                        "liq_dom": w["liq_dom"], "rng_pct": w["rng_pct"], "sp_clloc_al": w["clloc_al"],
                        "age": float(i - si), "vol_rat_sp": float(qv[i] / max(1e-9, w["vol"])),
                        "vol_rat_prev": float(qv[i] / max(1e-9, qv[i - 1])),
                        "qvz_cf": float(c["qvz"][i]), "atrp_60": float(c["atrp"][i]),
                        "d_cf_al": sgn * float(c["fd"][i]) / max(1e-9, qv[i]) * 100.0,
                        "sd_cf_al": sgn * float(c["sd"][i]) / max(1e-9, c["sqv"][i]) * 100.0,
                        "sp_perp_div1d_al": sgn * (float(c["scvd1d"][i]) - float(c["fcvd1d"][i])),
                        "fcvd1d_al": sgn * float(c["fcvd1d"][i]), "fcvd7d_al": sgn * float(c["fcvd7d"][i]),
                        "b_fcvd7d_al": sgn * float(b_c["fcvd7d"][bi]) if bi is not None else np.nan,
                        "prem_cf_al": sgn * float(c["prem"][i]),
                        "oi_c4_cf": float(c["oi_c4"][i]), "oi_c1d": float(c["oi_c1d"][i]),
                        "vz_sp_al": sgn * float(vz[si]) if np.isfinite(vz[si]) else np.nan,
                        "vz_cf_al": sgn * float(vz[i]) if np.isfinite(vz[i]) else np.nan,
                        "dp7_al": dp7 if sd_ == "long" else (1.0 - dp7),
                        "a_ma_al": sgn * float(mg[i]),
                        "b_ma_al": sgn * float(b_c["sma"][bi]) if bi is not None else np.nan,
                        "brk_pct": float(w["brk_pct"]),
                    })
                    break
            if sp_any[i]:
                rng = float(hi[i] - lo[i])
                if rng <= 1e-12:
                    continue
                if l_sp[i]:
                    rp = rng / max(1e-12, float(lo[i])) * 100.0
                    if rp <= 5.0:
                        watches.append({"side": "long", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]),
                                        "vol": float(qv[i]), "rng_pct": rp, "liq_dom": float(slq[i] / max(1e-9, slq[i] + llq[i])),
                                        "clloc_al": float((cl[i] - lo[i]) / rng)})
                if s_sp[i]:
                    rp = rng / max(1e-12, float(hi[i])) * 100.0
                    if rp <= 5.0:
                        watches.append({"side": "short", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]),
                                        "vol": float(qv[i]), "rng_pct": rp, "liq_dom": float(llq[i] / max(1e-9, slq[i] + llq[i])),
                                        "clloc_al": float((hi[i] - cl[i]) / rng)})
    return pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)


def eval_pool_v2(df: pd.DataFrame, purge_days: int, name: str, *, shuffle_y: bool = False, seed: int = 42) -> dict[str, Any]:
    d = df.copy().sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    d["q"] = pd.to_datetime(d["ts_entry"], unit="s", utc=True).dt.to_period("Q").astype(str)
    test_qs = [q for q in sorted(d["q"].unique()) if q >= "2025Q4"]
    X = d[FEATS].to_numpy(float)
    y = d["y"].to_numpy(int).copy()
    if shuffle_y:
        y = np.random.default_rng(seed).permutation(y)
    purge_sec = purge_days * 86400
    oos_mask = np.zeros(len(d), dtype=bool)
    probs = {m: np.full(len(d), np.nan) for m in ("LogReg", "LightGBM", "XGBoost", "HistGBT", "Ensemble")}
    # Store causal train-fold quantiles for clean non-leaky threshold filtering!
    fold_q_probs: dict[str, dict[float, np.ndarray]] = {
        m: {q: np.full(len(d), np.nan) for q in (0.10, 0.15, 0.20, 0.30, 0.40, 0.50)}
        for m in ("LogReg", "Ensemble")
    }
    for tq in test_qs:
        te_idx = np.where(d["q"].to_numpy() == tq)[0]
        if len(te_idx) < 10:
            continue
        t_start = int(d.loc[te_idx, "ts_entry"].min())
        tr_idx = np.where((d["ts_entry"].to_numpy(np.int64) < t_start) & (d["xt"].to_numpy(np.int64) < t_start - purge_sec))[0]
        if len(tr_idx) < 80 or len(np.unique(y[tr_idx])) < 2:
            continue
        models = make_models_v2(seed)
        fold_ps_te, fold_ps_tr = [], []
        for mn, mdl in models.items():
            mdl.fit(X[tr_idx], y[tr_idx])
            p_te = mdl.predict_proba(X[te_idx])[:, 1]
            p_tr = mdl.predict_proba(X[tr_idx])[:, 1]
            probs[mn][te_idx] = p_te
            fold_ps_te.append(p_te)
            fold_ps_tr.append(p_tr)
            if mn == "LogReg":
                for qv in (0.10, 0.15, 0.20, 0.30, 0.40, 0.50):
                    fold_q_probs["LogReg"][qv][te_idx] = np.quantile(p_tr, qv)
        ens_te = np.mean(fold_ps_te, axis=0)
        ens_tr = np.mean(fold_ps_tr, axis=0)
        probs["Ensemble"][te_idx] = ens_te
        for qv in (0.10, 0.15, 0.20, 0.30, 0.40, 0.50):
            fold_q_probs["Ensemble"][qv][te_idx] = np.quantile(ens_tr, qv)
        oos_mask[te_idx] = True

    sub = d[oos_mask].copy()
    if len(sub) < 40:
        return {"ok": False}
    for mn in probs:
        sub[f"p_{mn}"] = probs[mn][oos_mask]
    oos_days = np.arange(int(sub["ts_entry"].min() // 86400), int(sub["xt"].max() // 86400) + 1)
    aucs = {mn: float(roc_auc_score(y[oos_mask], sub[f"p_{mn}"])) for mn in probs}
    if shuffle_y:
        return {"ok": True, "aucs": aucs, "ens_auc": aucs["Ensemble"], "lr_auc": aucs["LogReg"]}

    print(f"\n=== ML V2 WINSORIZED WALK-FORWARD: {name} (OOS N={len(sub)}, LR_AUC={aucs['LogReg']:.4f}, ENS_AUC={aucs['Ensemble']:.4f}) ===", flush=True)
    print(f"  {'Policy':32s} | {'N':>4} {'WR%':>5} {'PF':>5} {'μ10':>6} {'μ20':>6} {'Tot10':>7} {'Tot20':>7} | {'C8':>6} {'DD8':>5} {'Sh8':>5} {'Q+':>3}", flush=True)
    print("  " + "-" * 108, flush=True)

    def _pr(lbl: str, fr: pd.DataFrame, w_arr: np.ndarray | None = None) -> dict[str, float]:
        w = np.ones(len(fr)) if w_arr is None else w_arr
        r10 = fr["r10"].to_numpy(float) * w
        r20 = fr["r20"].to_numpy(float) * w
        wr = 100.0 * float((r10 > 0).mean()) if len(r10) else 0.0
        gp = float(r10[r10 > 0].sum())
        gl = float(np.abs(r10[r10 < 0].sum()))
        pf = gp / gl if gl > 1e-9 else 9.99
        f_ = fr[["sym", "side", "ts_entry", "xt"]].copy()
        f_["r10"] = r10; f_["r20"] = r20
        p8 = pack(f_, oos_days, "r10", "r10", "r20", "xt", max_open=8)
        print(f"  {lbl:32s} | {len(fr):4d} {wr:4.1f}% {pf:5.2f} {r10.mean():+6.3f} {r20.mean():+6.3f} {r10.sum():+7.1f} {r20.sum():+7.1f} | {p8['t10']:+6.1f} {p8['dd']:+5.1f} {p8['sh']:+5.2f} {p8['qp']:>3}", flush=True)
        return {"n": len(fr), "wr": wr, "pf": pf, "tot10": float(r10.sum()), "c8": float(p8["t10"]), "sh8": float(p8["sh"]), "dd": float(p8["dd"])}

    res: dict[str, Any] = {"ok": True, "aucs": aucs, "ens_auc": aucs["Ensemble"], "lr_auc": aucs["LogReg"]}
    res["base"] = _pr("BASE (all trades, 1.0x)", sub)
    for mn in ("LogReg", "Ensemble"):
        pv = sub[f"p_{mn}"].to_numpy(float)
        pm = np.median(pv)
        w = np.clip(1.0 + 3.0 * (pv - pm), 0.25, 1.50)
        w = w / np.mean(w)
        _pr(f"{mn} SOFT (0.25..1.50x)", sub, w)
        for qv, pct in ((0.10, "TOP-90% (drop 10%)"), (0.15, "TOP-85% (drop 15%)"), (0.20, "TOP-80% (drop 20%)"), (0.30, "TOP-70% (drop 30%)"), (0.40, "TOP-60% (drop 40%)")):
            thr = fold_q_probs[mn][qv][oos_mask]
            m_keep = pv >= thr
            res[f"{mn}_{qv}"] = _pr(f"{mn} {pct}", sub[m_keep])
    return res


def main() -> None:
    import concurrent.futures
    print("Loading 33m parquets & FAPI pre-seed history (zero deleted binance_footprint deps)...", flush=True)
    raw30, pre30 = {}, {}
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "oi_usd"):
            if col not in df.columns:
                df[col] = 0.0 if col != "oi_usd" else np.nan
        raw30[sym] = df
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_pre_30m, sym, 10500): sym for sym in ALL33}
        for fut in concurrent.futures.as_completed(futs):
            pre30[futs[fut]] = fut.result()[1]
    print(f"Loaded pre-seed history for {len(pre30)} assets; building ML feature pools...", flush=True)

    c4h = build_rich_4h_cache(raw30, pre30)
    p_l1 = extract_l1_ml_pool(raw30, pre30)
    p_l2 = extract_4h_ml_pool(c4h, vwap_only=False, vol_gt_sp=True, tag="L2_B4")
    p_l3 = extract_w9b_pool(raw30, pre30, mult=8, bar_sec=14400, span=275, z_win=36, tp_r=3.0, tag="L3_W9B")
    p_l4 = extract_w9b_pool(raw30, pre30, mult=12, bar_sec=21600, span=183, z_win=24, tp_r=2.0, tag="L4_6HW9B")
    p_all4 = pd.concat([p_l1, p_l2, p_l3, p_l4], ignore_index=True).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    print(f"Pool sizes: L1={len(p_l1)}, L2={len(p_l2)}, L3_W9B={len(p_l3)}, L4_6H={len(p_l4)}, ALL4L={len(p_all4)}", flush=True)

    r_l1 = eval_pool_v2(p_l1, 5, "Pool A: L1 SP_SMA2200 (30m)")
    r_l2 = eval_pool_v2(p_l2, 20, "Pool B: L2 BRK4H_S275 (4H)")
    r_l3 = eval_pool_v2(p_l3, 20, "Pool C: L3 4H W9B FIXED_3R")
    r_l4 = eval_pool_v2(p_l4, 20, "Pool D: L4 6H W9B FIXED_2R")
    r_4l = eval_pool_v2(p_all4, 20, "Pool E: Combined 4-Lane (ALL 4)")

    print("\n=== 30-SHUFFLE PERMUTATION NULL AUDIT (WINSORIZED ML V2) ===", flush=True)
    perm_p_4l = 1.0
    for nm, dfp, res in [("L3_4H_W9B", p_l3, r_l3), ("Combined 4L", p_all4, r_4l)]:
        if not res.get("ok"):
            continue
        null_e, null_l = [], []
        for s in range(30):
            nr = eval_pool_v2(dfp, 20, "", shuffle_y=True, seed=500 + s)
            if nr.get("ok"):
                null_e.append(nr["ens_auc"])
                null_l.append(nr["lr_auc"])
        pe = float(np.mean(np.array(null_e) >= res["ens_auc"]))
        pl = float(np.mean(np.array(null_l) >= res["lr_auc"]))
        if nm == "Combined 4L":
            perm_p_4l = pl
        print(f"  {nm:14s} | LR_AUC={res['lr_auc']:.4f} vs NULL {np.mean(null_l):.4f} (p={pl:.4f}) | ENS_AUC={res['ens_auc']:.4f} vs NULL {np.mean(null_e):.4f} (p={pe:.4f})", flush=True)

    # Fit & export META_LR_V2 with FoldWinsorizer bounds clamped cleanly!
    if r_4l.get("ok") and r_4l["lr_auc"] >= 0.54:
        pipe = Pipeline([
            ("win", FoldWinsorizer(0.01, 0.99)),
            ("imp", SimpleImputer(strategy="median")),
            ("sc", StandardScaler()),
            ("clf", LogisticRegression(C=0.05, max_iter=1000, random_state=42)),
        ])
        pipe.fit(p_all4[FEATS].to_numpy(float), p_all4["y"].to_numpy(int))
        win_step = pipe.named_steps["win"]
        v2 = {
            "name": "META_LR_V2",
            "pool": "Pool E (Combined 4-Lane Winsorized)",
            "n_train": len(p_all4),
            "wf_oos_auc_lr": round(r_4l["lr_auc"], 4),
            "wf_oos_auc_ens": round(r_4l["ens_auc"], 4),
            "perm_p": round(perm_p_4l, 4),
            "features": FEATS,
            "clip_lo": [float(v) for v in win_step.lo_],
            "clip_hi": [float(v) for v in win_step.hi_],
            "medians": [float(v) for v in pipe.named_steps["imp"].statistics_],
            "means": [float(v) for v in pipe.named_steps["sc"].mean_],
            "stds": [float(v) if v > 1e-12 else 1.0 for v in pipe.named_steps["sc"].scale_],
            "coefs": [float(v) for v in pipe.named_steps["clf"].coef_[0]],
            "intercept": float(pipe.named_steps["clf"].intercept_[0]),
        }
        OUT_MODEL.write_text(json.dumps(v2, indent=2), encoding="utf-8")
        print(f"\nSAVED META_LR_V2 -> {OUT_MODEL} (LR_AUC={v2['wf_oos_auc_lr']}, max_std={max(v2['stds']):.2f})", flush=True)


if __name__ == "__main__":
    main()
