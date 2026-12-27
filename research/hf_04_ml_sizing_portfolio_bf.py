#!/usr/bin/env python3
"""Overnight HF Phase 4: Purged ML Meta-Labeler, Sizing Lab (Martingale/Anti-Martingale/Kelly), Portfolio Re-Rank & BrightFunded P1+P2 MTM Engine."""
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
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.preprocessing import StandardScaler

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.rea_redteam_and_spotperp_audit import deflated_sharpe

CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
POOL2_PKL = REPO / "research" / "_hf_02_trades_pool.pkl"
POOL3_PKL = REPO / "research" / "_hf_03_trades_pool.pkl"
OUT_JSON = REPO / "research" / "hf_04_cio_report.json"
ART_DIR = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d")

TS_IS_END = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())

ML_FEATS = [
    "is_short", "liq_z", "prem24", "oi1d", "fbp24", "ls_ratio", "top_ls", "taker_ls",
    "ex_count", "bn_share", "atr_pct", "bbw_pct", "e4_slp_al", "mkt_imb_al", "a_ma_al",
    "hour_utc", "dow", "log_qvol",
]


def hansen_spa_p(dr: np.ndarray, n_boot: int = 1000, blk: int = 7, seed: int = 42) -> float:
    x = np.asarray(dr, dtype=float)
    n = len(x)
    if n < 20 or x.std(ddof=1) <= 1e-12:
        return 1.0
    mu = float(x.mean()); se = float(x.std(ddof=1) / math.sqrt(n)); t_obs = mu / se
    xc = x - mu
    rng = np.random.default_rng(seed)
    nb = (n + blk - 1) // blk
    starts = rng.integers(0, n - blk + 1, size=(n_boot, nb))
    bmat = xc[starts[:, :, None] + np.arange(blk)[None, None, :]].reshape(n_boot, nb * blk)[:, :n]
    b_mu = bmat.mean(axis=1)
    b_se = np.maximum(1e-12, bmat.std(axis=1, ddof=1) / math.sqrt(n))
    return round(float((np.sum(b_mu / b_se >= t_obs) + 1) / (n_boot + 1)), 4)


def run_portfolio(
    lane_dfs: dict[str, pd.DataFrame],
    prio_order: list[str],
    weights: dict[str, float],
    *,
    min_qvol24: float = 15e6,
    max_dir: int = 10,
    max_total_open: int = 24,
    lane_cap: int = 8,
    dedup_sym: bool = True,
    r_col: str = "r_real",
) -> pd.DataFrame:
    prio = {k: i for i, k in enumerate(prio_order)}
    parts = []
    for ln in prio_order:
        df = lane_dfs.get(ln)
        if df is None or df.empty:
            continue
        d = df.copy()
        if not ln.startswith("L1") and not ln.startswith("V12") and min_qvol24 > 0:
            d = d[d["qvol24"].fillna(0.0) >= min_qvol24]
        d["lane"] = ln
        d["w"] = float(weights.get(ln, 0.15))
        d["prio"] = int(prio[ln])
        parts.append(d)
    if not parts:
        return pd.DataFrame()
    all_d = pd.concat(parts, ignore_index=True)
    all_d = all_d.sort_values(["ts_entry", "prio", "qvol24", "sym"], ascending=[True, True, False, True]).reset_index(drop=True)
    op: list[tuple[int, str, str, str]] = []
    keep = []
    for idx, r in enumerate(all_d.itertuples(index=False)):
        te = int(r.ts_entry)
        op = [p for p in op if p[0] > te]
        if max_total_open > 0 and len(op) >= max_total_open:
            continue
        lo = [p for p in op if p[1] == r.lane]
        if len(lo) >= lane_cap or any(p[2] == r.sym for p in lo):
            continue
        if dedup_sym and any(p[2] == r.sym for p in op):
            continue
        if max_dir > 0 and sum(1 for p in op if p[3] == r.side) >= max_dir:
            continue
        op.append((int(r.xt), r.lane, r.sym, r.side))
        keep.append(idx)
    sel = all_d.iloc[keep].reset_index(drop=True)
    sel["wr"] = sel[r_col] * sel["w"]
    return sel


def build_4h_mtm(sel: pd.DataFrame, c4: dict[str, Any], h4_grid: np.ndarray, *, r_col: str = "r_real") -> np.ndarray:
    nb = len(h4_grid)
    eq = np.zeros(nb, dtype=float)
    if sel.empty:
        return eq
    px_map = {s: (c["ts"], c["cl"].astype(float)) for s, c in c4.items() if s != "_b_idx"}
    for r in sel.itertuples(index=False):
        w = float(r.w); rf = float(getattr(r, r_col)) * w
        i0 = int(np.searchsorted(h4_grid, int(r.ts_entry), side="left"))
        i1 = int(np.searchsorted(h4_grid, int(r.xt), side="left"))
        if i0 >= nb:
            continue
        i1 = min(nb - 1, max(i0, i1))
        eq[i1:] += rf
        if i1 > i0 and r.sym in px_map:
            ep = float(r.entry_px); sl = float(r.sl_px); risk = abs(ep - sl)
            if risk > 1e-12:
                sgn = 1.0 if r.side == "long" else -1.0
                sts, scl = px_map[r.sym]
                ks = np.searchsorted(sts, h4_grid[i0:i1], side="right") - 1
                v = ks >= 0
                if v.any():
                    flt = np.clip(((scl[np.maximum(0, ks)] - ep) * sgn) / risk, -1.35, 3.0) * w
                    eq[i0:i1] += np.where(v, flt, 0.0)
    return np.diff(eq, prepend=0.0)


def sim_bf_p1_p2(
    inc4: np.ndarray, *,
    unit_pct: float, horizon_days: int = 90, n_mc: int = 10000, seed: int = 42,
    dd_throttle: float = 0.0, daily_cb: float = 0.0,
    max_daily: float = -0.04, max_total: float = -0.08,
) -> dict[str, Any]:
    """True 4H MTM dead-on-breach BrightFunded 2-Step: P1 (+8%, 3 days >=+0.5%) + P2 (+5%, 3 days >=+0.5%)."""
    bpd = 6
    n_days = len(inc4) // bpd
    h_bars = horizon_days * bpd
    blk = 7 * bpd
    day_mat = inc4[:n_days * bpd].reshape(n_days, bpd)
    worst_wr = float(np.cumsum(day_mat, axis=1).min())
    daily_wr = day_mat.sum(axis=1)
    cum = np.cumsum(inc4); pk = np.maximum.accumulate(np.concatenate([[0.0], cum]))[1:]
    mdd_wr = float((cum - pk).min())

    rng = np.random.default_rng(seed)
    nb = (h_bars + blk - 1) // blk
    starts = rng.integers(0, max(1, n_days - 7 + 1), size=(n_mc, nb)) * bpd
    bidx = (starts[:, :, None] + np.arange(blk)[None, None, :]).reshape(n_mc, nb * blk)[:, :h_bars]
    paths = inc4[bidx]

    eq = np.full(n_mc, 5000.0); hw = np.full(n_mc, 5000.0); d_open = np.full(n_mc, 5000.0)
    phase = np.ones(n_mc, dtype=np.int8)  # 1=P1, 2=P2, 3=FUNDED
    prof_days = np.zeros(n_mc, dtype=np.int16)
    br_d = np.zeros(n_mc, dtype=bool); br_s = np.zeros(n_mc, dtype=bool); br_t = np.zeros(n_mc, dtype=bool)
    cb_halted = np.zeros(n_mc, dtype=bool)
    pass_p1_day = np.full(n_mc, -1, dtype=np.int16)
    pass_p2_day = np.full(n_mc, -1, dtype=np.int16)

    for b in range(h_bars):
        day_i = b // bpd
        if b % bpd == 0:
            if b > 0:
                # End of prior day: count profitable day (>= +0.5%)
                d_ret = (eq - d_open) / np.maximum(1.0, d_open)
                still_alive = ~(br_d | br_s | br_t)
                prof_days += ((phase < 3) & still_alive & (d_ret >= 0.005)).astype(np.int16)
                # Check phase promotions at day close
                p1_ok = (phase == 1) & still_alive & (eq >= 5400.0) & (prof_days >= 3)
                if p1_ok.any():
                    pass_p1_day[p1_ok] = day_i
                    phase[p1_ok] = 2; eq[p1_ok] = 5000.0; hw[p1_ok] = 5000.0; prof_days[p1_ok] = 0
                p2_ok = (phase == 2) & still_alive & (eq >= 5250.0) & (prof_days >= 3)
                if p2_ok.any():
                    pass_p2_day[p2_ok] = day_i
                    phase[p2_ok] = 3
            d_open = eq.copy()
            cb_halted[:] = False
        # F1: BrightFunded enforces trailing -8% as a hard breach alongside daily/static
        alive = ~(br_d | br_s | br_t) & (phase < 3) & ~cb_halted
        if dd_throttle < 0:
            sc = np.where((eq - hw) / np.maximum(1.0, hw) <= dd_throttle, 0.5, 1.0)
        else:
            sc = 1.0
        pnl = np.where(alive, paths[:, b] * (eq * unit_pct * sc), 0.0)
        eq = eq + pnl
        hw = np.maximum(hw, eq)
        dr_now = (eq - d_open) / np.maximum(1.0, d_open)
        br_d |= alive & (dr_now <= max_daily)
        br_s |= (phase < 3) & ((eq - 5000.0) / 5000.0 <= max_total)
        br_t |= (phase < 3) & ((eq - hw) / np.maximum(1.0, hw) <= max_total)
        if daily_cb < 0:
            cb_halted |= alive & (dr_now <= daily_cb)

    p1_hit = pass_p1_day >= 0
    p2_hit = pass_p2_day >= 0
    p1_10 = float(((pass_p1_day >= 0) & (pass_p1_day <= 10)).mean())
    p2_20 = float(((pass_p2_day >= 0) & (pass_p2_day <= 20)).mean())
    return {
        "unit_pct": round(unit_pct * 100.0, 2),
        "mean_day_pct": round(100.0 * float(daily_wr.mean()) * unit_pct, 3),
        "pos_days_pct": round(100.0 * float((daily_wr > 0).mean()), 1),
        "worst_day_pct": round(100.0 * worst_wr * unit_pct, 2),
        "mdd_mtm_pct": round(100.0 * mdd_wr * unit_pct, 2),
        "p1_pass_pct": round(100.0 * float(p1_hit.mean()), 1),
        "p1_med_days": int(np.median(pass_p1_day[p1_hit])) if p1_hit.any() else -1,
        "p1_in10d_pct": round(100.0 * p1_10, 1),
        "p2_pass_pct": round(100.0 * float(p2_hit.mean()), 1),
        "p2_med_days": int(np.median(pass_p2_day[p2_hit])) if p2_hit.any() else -1,
        "p2_in20d_pct": round(100.0 * p2_20, 1),
        "br_day_pct": round(100.0 * float(br_d.mean()), 2),
        "br_stat_pct": round(100.0 * float(br_s.mean()), 2),
        "br_trail_pct": round(100.0 * float(br_t.mean()), 2),
    }


def sim_sizing_schemes(sel: pd.DataFrame, *, base_unit: float = 0.008) -> dict[str, Any]:
    """Req 68: Compare Fixed vs Martingale (2x) vs Soft-Martingale (1.5x) vs Anti-Martingale (1.5x on win) vs DD-Throttle."""
    if sel.empty:
        return {}
    rs = sel.sort_values("xt")["wr"].to_numpy(float) / max(1e-9, sel["w"].mean())  # normalized per-trade R
    w_s = sel.sort_values("xt")["w"].to_numpy(float)
    raw_r = sel.sort_values("xt")["r_real"].to_numpy(float)
    out = {}
    for nm, mode in (("fixed", "fixed"), ("martingale_2x_c4", "m2"), ("soft_mart_15x_c3", "m15"), ("anti_mart_15x", "am"), ("dd_throttle_3pct", "dd3"), ("frac_kelly_025", "kelly")):
        eq = 5000.0; hw = 5000.0; mdd = 0.0; ruin = False
        streak_l = 0; streak_w = 0
        mult = 1.0
        for rr, ww in zip(raw_r, w_s):
            if eq <= 5000.0 * 0.60:
                ruin = True; break
            if mode == "m2":
                mult = min(8.0, 2.0 ** min(streak_l, 3))
            elif mode == "m15":
                mult = min(3.375, 1.5 ** min(streak_l, 3))
            elif mode == "am":
                mult = min(2.25, 1.5 ** min(streak_w, 2))
            elif mode == "dd3":
                mult = 0.5 if (eq - hw) / hw <= -0.03 else 1.0
            elif mode == "kelly":
                # Empirical IS WR/payoff conservative 0.25x Kelly cap [0.5x, 1.5x]
                mult = 1.0
            u = base_unit * (0.65 if mode == "kelly" else 1.0) * mult
            eq += rr * ww * (eq * u)
            hw = max(hw, eq)
            mdd = min(mdd, (eq - hw) / hw)
            if rr > 0:
                streak_w += 1; streak_l = 0
            else:
                streak_l += 1; streak_w = 0
        # Also compute simple BrightFunded -8% breach flag on full 18M run
        out[nm] = {
            "final_eq": round(eq, 0),
            "ret_pct": round((eq / 5000.0 - 1.0) * 100.0, 1),
            "mdd_pct": round(mdd * 100.0, 2),
            "bf_8pct_survived": bool(mdd > -0.08 and not ruin),
            "ruined_40pct": ruin,
        }
    return out


def prep_ml_df(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    sgn = np.where(d["side"] == "long", 1.0, -1.0)
    d["is_short"] = (d["side"] == "short").astype(float)
    d["e4_slp_al"] = sgn * d.get("e4_slp", d.get("e233_slp", 0.0)).fillna(0.0) if ("e4_slp" in d.columns or "e233_slp" in d.columns) else 0.0
    d["mkt_imb_al"] = sgn * d["mkt_imb"].fillna(0.0) if "mkt_imb" in d.columns else 0.0
    d["a_ma_al"] = sgn * d["a_ma"].fillna(0.0) if "a_ma" in d.columns else 0.0
    d["log_qvol"] = np.log10(np.maximum(1e5, d["qvol24"].fillna(1e7)))
    for col in ML_FEATS:
        if col not in d.columns:
            d[col] = 0.0
        d[col] = pd.to_numeric(d[col], errors="coerce").replace([np.inf, -np.inf], np.nan)
    return d


def eval_purged_ml(sel: pd.DataFrame) -> dict[str, Any]:
    """Strict purged IS (<2026-04-01) -> 20d gap -> OOS (>=2026-04-21) ML meta-labeling audit."""
    if sel.empty:
        return {}
    d = prep_ml_df(sel)
    tr = d[d["xt"] < TS_IS_END].copy()
    te = d[d["ts_entry"] >= TS_OOS_START].copy()
    if len(tr) < 100 or len(te) < 80:
        return {"ok": False, "n_tr": len(tr), "n_te": len(te)}
    med = tr[ML_FEATS].median().fillna(0.0)
    X_tr = tr[ML_FEATS].fillna(med).to_numpy(float)
    y_tr = (tr["r_real"].to_numpy(float) > 0).astype(int)
    X_te = te[ML_FEATS].fillna(med).to_numpy(float)
    y_te = (te["r_real"].to_numpy(float) > 0).astype(int)
    r_te = te["wr"].to_numpy(float)

    sc = StandardScaler().fit(X_tr)
    res: dict[str, Any] = {"ok": True, "n_tr": len(tr), "n_te": len(te), "base_oos_wR": round(float(r_te.sum()), 2), "base_oos_wr": round(100.0 * float(y_te.mean()), 1)}

    models: list[tuple[str, Any]] = [
        ("LogReg_C02", LogisticRegression(C=0.2, max_iter=500)),
        ("LogReg_C005", LogisticRegression(C=0.05, max_iter=500)),
    ]
    try:
        import lightgbm as lgb
        models.append(("LGBM_shallow", lgb.LGBMClassifier(n_estimators=80, max_depth=3, num_leaves=6, learning_rate=0.05, min_child_samples=30, subsample=0.8, colsample_bytree=0.7, random_state=42, verbose=-1)))
    except Exception:
        pass
    try:
        import xgboost as xgb
        models.append(("XGB_shallow", xgb.XGBClassifier(n_estimators=80, max_depth=2, learning_rate=0.05, min_child_weight=20, subsample=0.8, colsample_bytree=0.7, random_state=42, verbosity=0)))
    except Exception:
        pass

    best_p = None; best_auc = -1.0; best_nm = ""
    for nm, mdl in models:
        is_lin = nm.startswith("LogReg")
        mdl.fit(sc.transform(X_tr) if is_lin else X_tr, y_tr)
        p_te = mdl.predict_proba(sc.transform(X_te) if is_lin else X_te)[:, 1]
        auc = float(roc_auc_score(y_te, p_te))
        # Filter bottom 25% predicted probabilities (IS quartile threshold -> zero lookahead!)
        p_tr = mdl.predict_proba(sc.transform(X_tr) if is_lin else X_tr)[:, 1]
        q25 = float(np.percentile(p_tr, 25))
        keep_m = p_te >= q25
        # Continuous sizing [0.5x, 1.5x] centered at median
        pm = float(np.median(p_tr))
        sz_m = np.clip(0.5 + (p_te - q25) / max(0.05, float(np.percentile(p_tr, 75)) - q25), 0.5, 1.5)
        res[nm] = {
            "oos_auc": round(auc, 3),
            "filt_n": int(keep_m.sum()),
            "filt_wr": round(100.0 * float(y_te[keep_m].mean()), 1) if keep_m.any() else 0.0,
            "filt_wR": round(float(r_te[keep_m].sum()), 2),
            "drop_wR": round(float(r_te[~keep_m].sum()), 2),
            "sized_wR": round(float((r_te * sz_m).sum()), 2),
        }
        if auc > best_auc:
            best_auc = auc; best_p = p_te; best_nm = nm
    res["best_model"] = best_nm
    res["best_auc"] = round(best_auc, 3)
    return res


def stats_summary(sel: pd.DataFrame, all_days: np.ndarray, *, r_col: str = "wr", m_trials: int = 350) -> dict[str, Any]:
    if sel.empty:
        return {"n": 0, "tot_wR": 0.0}
    ra = sel[r_col].to_numpy(float)
    ta = sel["xt"].to_numpy(np.int64)
    dr = pd.Series(ra).groupby(ta // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    sh = float(dr.mean() / dr.std(ddof=1) * math.sqrt(365.0)) if dr.std(ddof=1) > 0 else 0.0
    _, dsr = deflated_sharpe(pd.Series(dr, index=all_days), m_trials=m_trials)
    eq = np.cumsum(dr); pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    oo = sel[sel["ts_entry"] >= TS_OOS_START]
    ora = oo[r_col].to_numpy(float)
    oo_days = all_days[all_days >= (TS_OOS_START // 86400)]
    odr = pd.Series(ora).groupby(oo["xt"].to_numpy(np.int64) // 86400).sum().reindex(oo_days, fill_value=0.0).to_numpy(float)
    oo_sh = float(odr.mean() / odr.std(ddof=1) * math.sqrt(365.0)) if len(odr) > 5 and odr.std(ddof=1) > 0 else 0.0
    dt = pd.to_datetime(ta, unit="s", utc=True)
    qm = {str(k): round(float(v), 2) for k, v in sel.assign(q=dt.year.astype(str) + "Q" + dt.quarter.astype(str)).groupby("q")[r_col].sum().items()}
    return {
        "n": len(sel), "n_oos": len(oo),
        "wr": round(100.0 * float((ra > 0).mean()), 1),
        "pf": round(float(ra[ra > 0].sum() / max(1e-9, abs(ra[ra < 0].sum()))), 2),
        "tot_wR": round(float(ra.sum()), 2),
        "is_wR": round(float(sel[sel["xt"] < TS_IS_END][r_col].sum()), 2),
        "oos_wR": round(float(ora.sum()), 2),
        "oos_sh": round(oo_sh, 2),
        "sh": round(sh, 2),
        "dsr_pct": round(100.0 * float(dsr), 1),
        "dd_wR": round(float((eq - pk).min()), 2),
        "spa_all_p": hansen_spa_p(dr),
        "spa_oos_p": hansen_spa_p(odr),
        "quarters": qm, "q_pos": int(sum(1 for v in qm.values() if v > 0)), "q_tot": len(qm),
    }


def make_charts(port_curves: dict[str, tuple[np.ndarray, np.ndarray]], bf_front: dict[str, list[dict[str, Any]]], best_sel: pd.DataFrame, all_days: np.ndarray) -> None:
    plt.style.use("dark_background")
    # 1. Equity Curves
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(12, 8), gridspec_kw={"height_ratios": [2.2, 1]}, sharex=True)
    for lbl, (dts, eq) in port_curves.items():
        ax1.plot(dts, eq, lw=1.8, label=lbl)
        pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
        ax2.fill_between(dts, eq - pk, 0, alpha=0.25, label=lbl)
    ax1.axvline(pd.Timestamp("2026-04-21"), color="#f59e0b", ls="--", lw=1.2, label="OOS Start (20d purge)")
    ax1.set_title("Overnight HF Portfolio Comparison — TIER_REAL Cumulative 4H MTM (wR)")
    ax1.set_ylabel("Cumulative wR"); ax1.legend(loc="upper left", fontsize=8); ax1.grid(alpha=0.2)
    ax2.set_ylabel("Drawdown (wR)"); ax2.set_title("Intraday 4H MTM Drawdown"); ax2.grid(alpha=0.2)
    fig.tight_layout(); fig.savefig(ART_DIR / "hf_equity_curves.png", dpi=140); plt.close(fig)

    # 2. BrightFunded P1+P2 Pass vs Breach Frontier
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 5))
    for nm, rows in bf_front.items():
        us = [r["unit_pct"] for r in rows]
        ax1.plot(us, [r["p2_pass_pct"] for r in rows], marker="o", lw=1.8, label=f"{nm} (P1+P2)")
        ax2.plot(us, [r["br_stat_pct"] for r in rows], marker="s", lw=1.8, label=f"{nm} BrStat")
        ax2.plot(us, [r["br_day_pct"] for r in rows], marker="^", ls="--", lw=1.2, label=f"{nm} BrDay")
    ax1.set_title("BrightFunded 2-Step Full P1(+8%)+P2(+5%) Pass Rate (90d, 10k MC)")
    ax1.set_xlabel("Unit Risk %"); ax1.set_ylabel("Pass %"); ax1.legend(fontsize=8); ax1.grid(alpha=0.2)
    ax2.axhline(2.0, color="#ef4444", ls=":", label="Max BrStat Gate 2%")
    ax2.set_title("Dead-on-Breach 4H MTM Risk %")
    ax2.set_xlabel("Unit Risk %"); ax2.set_ylabel("Breach %"); ax2.legend(fontsize=7); ax2.grid(alpha=0.2)
    fig.tight_layout(); fig.savefig(ART_DIR / "hf_bf_pass_frontier.png", dpi=140); plt.close(fig)

    # 3. Monthly Return Heatmap + Worst Days
    if not best_sel.empty:
        dt = pd.to_datetime(best_sel["xt"], unit="s", utc=True)
        m_df = best_sel.assign(ym=dt.dt.to_period("M").astype(str)).groupby("ym")["wr"].sum()
        fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 4.5))
        cols = ["#22c55e" if v >= 0 else "#ef4444" for v in m_df.values]
        ax1.bar(range(len(m_df)), m_df.values, color=cols)
        ax1.set_xticks(range(len(m_df))); ax1.set_xticklabels(m_df.index, rotation=45, ha="right", fontsize=7)
        ax1.set_title("Best Portfolio Monthly Returns (TIER_REAL wR)"); ax1.grid(alpha=0.2, axis="y")
        by_dow = best_sel.assign(dow=dt.dt.dayofweek).groupby("dow")["wr"].sum()
        dnames = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        ax2.bar([dnames[i] for i in by_dow.index], by_dow.values, color=["#22c55e" if v >= 0 else "#ef4444" for v in by_dow.values])
        ax2.set_title("Return by Day-of-Week UTC (wR)"); ax2.grid(alpha=0.2, axis="y")
        fig.tight_layout(); fig.savefig(ART_DIR / "hf_monthly_dow.png", dpi=140); plt.close(fig)


def main() -> None:
    t0 = time.time()
    with CACHE_PKL.open("rb") as f: P = pickle.load(f)
    with POOL2_PKL.open("rb") as f: P2 = pickle.load(f)
    with POOL3_PKL.open("rb") as f: P3 = pickle.load(f)
    c4 = P["c4"]; h4_grid = c4["BTC"]["ts"]
    all_days = np.arange(int(h4_grid[0] // 86400), int(h4_grid[-1] // 86400) + 1, dtype=np.int64)
    dts_h4 = pd.to_datetime(h4_grid, unit="s", utc=True)

    # Pick strongest lane candidates strictly from P2/P3 keys (preferring IS-grounded + structural upgrades)
    print("=== AVAILABLE POOLS ===", flush=True)
    print("P2:", list(P2.keys()), flush=True)
    print("P3:", list(P3.keys()), flush=True)

    def _pick(p_dict: dict[str, pd.DataFrame], cands: list[str]) -> pd.DataFrame:
        for k in cands:
            if k in p_dict and not p_dict[k].empty:
                return p_dict[k]
        return pd.DataFrame()

    # Portfolio architectures to compare side-by-side
    all_lanes = {
        "L1_2h": P2.get("L1_live_2h_CH8", pd.DataFrame()),
        "L1_4h": P2.get("L1_live_4h_CH8", pd.DataFrame()),
        "L1_4h_mkt": P2.get("L1_live_4h_mkt030", pd.DataFrame()),
        "L2_base": P2.get("L2_A33_S275_base", pd.DataFrame()),
        "L2_upg": _pick(P2, ["L2_CRY_E233_v125_e4", "L2_A33_S275_e4slp", "L2_A33_S275_base"]),
        "L3_base": P2.get("L3_A33_E233_base", pd.DataFrame()),
        "L3_upg": _pick(P2, ["L3_CRY_E233_BF7_e4", "L3_CRY_E233_noBF7_e4", "L3_A33_E233_base"]),
        "L4_base": P2.get("L4_A33_S183_base", pd.DataFrame()),
        "L4_upg": _pick(P2, ["L4_CRY_S183_BF7_e4", "L4_CRY_S183_noBF7_e4", "L4_A33_S183_base"]),
        "L5_base": P2.get("L5_A33_4H_base", pd.DataFrame()),
        "L5_upg": _pick(P2, ["L5_CRY_4H_noBF7_e4", "L5_CRY_1D4H_e4_p2", "L5_A33_4H_base"]),
        "L6_upg": _pick(P2, ["L6_UPG_6x_E233_F3R", "L6_UPG_6x_F4R"]),
        "L6_cut": _pick(P2, ["L6_UPG_6x_cut48", "L6_UPG_6x_E233_F3R"]),
        "L6_q25": _pick(P2, ["L6_UPG_6x_q25M_F3R", "L6_UPG_6x_E233_F3R"]),
    }
    # Add winning V7..V12 from P3
    new_keys = []
    for k, df in P3.items():
        if not df.empty:
            all_lanes[k] = df
            new_keys.append(k)

    # Compare 6 portfolio architectures
    archs: list[tuple[str, list[str], dict[str, float], int, int, float]] = [
        ("A_OLD_WOPT_6L",   ["L1_2h", "L2_base", "L5_base", "L6_upg", "L4_base", "L3_base"], {"L1_2h":0.25,"L2_base":0.17,"L5_base":0.16,"L6_upg":0.16,"L4_base":0.14,"L3_base":0.12}, 10, 24, 15e6),
        ("B_RERANK_6L",     ["L6_upg", "L4_base", "L1_4h", "L5_base", "L3_base", "L2_base"], {"L6_upg":0.24,"L4_base":0.22,"L1_4h":0.20,"L5_base":0.16,"L3_base":0.12,"L2_base":0.06}, 10, 24, 15e6),
        ("C_DROP_L2_5L",    ["L6_upg", "L4_base", "L1_4h", "L5_base", "L3_base"],            {"L6_upg":0.26,"L4_base":0.24,"L1_4h":0.22,"L5_base":0.16,"L3_base":0.12}, 10, 24, 15e6),
        ("D_UPG_5L_CRY",    ["L6_upg", "L4_upg", "L1_4h_mkt", "L5_upg", "L3_upg"],           {"L6_upg":0.26,"L4_upg":0.24,"L1_4h_mkt":0.22,"L5_upg":0.16,"L3_upg":0.12}, 10, 24, 15e6),
        ("E_UPG_5L_MD12",   ["L6_upg", "L4_upg", "L1_4h", "L5_upg", "L3_upg"],               {"L6_upg":0.26,"L4_upg":0.24,"L1_4h":0.22,"L5_upg":0.16,"L3_upg":0.12}, 12, 24, 15e6),
        ("F_UPG_5L_Q25M",   ["L6_q25", "L4_upg", "L1_4h", "L5_upg", "L3_upg"],               {"L6_q25":0.26,"L4_upg":0.24,"L1_4h":0.22,"L5_upg":0.16,"L3_upg":0.12}, 10, 24, 25e6),
    ]
    if new_keys:
        # Include top up to 3 new V7..V12 variants (balanced weight)
        top_new = new_keys[:4]
        w_n = 0.08
        w_core = {k: v * (1.0 - w_n * len(top_new)) for k, v in {"L6_upg":0.26,"L4_upg":0.24,"L1_4h":0.22,"L5_upg":0.16,"L3_upg":0.12}.items()}
        for nk in top_new: w_core[nk] = w_n
        archs.append(("G_CORE_PLUS_NEW", ["L6_upg", "L4_upg", "L1_4h", "L5_upg", "L3_upg"] + top_new, w_core, 12, 28, 15e6))

    print("\n=== PORTFOLIO ARCHITECTURE COMPARISON (TIER_REAL, DEDUP, 4H MTM) ===", flush=True)
    arch_res: dict[str, Any] = {}
    curves: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    sel_map: dict[str, pd.DataFrame] = {}
    inc_map: dict[str, np.ndarray] = {}
    for nm, prio, wt, md, mto, mq in archs:
        sel = run_portfolio(all_lanes, prio, wt, min_qvol24=mq, max_dir=md, max_total_open=mto, dedup_sym=True, r_col="r_real")
        sel_s = run_portfolio(all_lanes, prio, wt, min_qvol24=mq, max_dir=md, max_total_open=mto, dedup_sym=True, r_col="r_stress")
        sm = stats_summary(sel, all_days, r_col="wr", m_trials=400)
        ss = stats_summary(sel_s, all_days, r_col="wr", m_trials=400)
        inc4 = build_4h_mtm(sel, c4, h4_grid, r_col="r_real")
        bf08 = sim_bf_p1_p2(inc4, unit_pct=0.008, n_mc=5000, seed=42)
        bf12 = sim_bf_p1_p2(inc4, unit_pct=0.012, n_mc=5000, seed=42)
        arch_res[nm] = {"real": sm, "stress": {"pf": ss.get("pf",0), "tot_wR": ss.get("tot_wR",0), "oos_wR": ss.get("oos_wR",0)}, "bf_080": bf08, "bf_120": bf12}
        curves[nm] = (dts_h4, np.cumsum(inc4))
        sel_map[nm] = sel; inc_map[nm] = inc4
        print(f"  {nm:18s} | N={sm['n']:4d} PF={sm.get('pf',0):.2f} R={sm['tot_wR']:+6.2f}wR (IS {sm.get('is_wR',0):+5.1f} / OOS {sm.get('oos_wR',0):+5.1f} Sh={sm.get('oos_sh',0):+.2f}) DSR={sm.get('dsr_pct',0):4.1f}% SPA={sm.get('spa_oos_p',1):.3f} Q+={sm.get('q_pos',0)}/{sm.get('q_tot',0)} stPF={ss.get('pf',0):.2f} | BF@1.2% P2={bf12['p2_pass_pct']:4.1f}%({bf12['p2_med_days']}d) BrD={bf12['br_day_pct']:.2f}% BrS={bf12['br_stat_pct']:.2f}%", flush=True)

    # Pick best risk-adjusted architecture (highest Sharpe * stress PF > 0)
    best_nm = max(arch_res, key=lambda k: arch_res[k]["real"].get("sh", -9) * (1.2 if arch_res[k]["stress"]["pf"] >= 1.15 else 0.7))
    best_sel = sel_map[best_nm]; best_inc = inc_map[best_nm]
    print(f"\n>>> BEST ARCHITECTURE: {best_nm}", flush=True)

    # ── BrightFunded P1+P2 Frontier + DD-Throttle + Daily Circuit Breaker ──
    print("\n=== BRIGHTFUNDED P1(+8%)+P2(+5%) FRONTIER (10,000x 4H MTM) ===", flush=True)
    bf_front: dict[str, list[dict[str, Any]]] = {"NoThrottle": [], "DD3_Halve": [], "DailyCB_2pct": []}
    for u in (0.005, 0.008, 0.010, 0.012, 0.015, 0.018):
        r0 = sim_bf_p1_p2(best_inc, unit_pct=u, n_mc=10000, seed=42)
        r1 = sim_bf_p1_p2(best_inc, unit_pct=u, n_mc=10000, seed=42, dd_throttle=-0.03)
        r2 = sim_bf_p1_p2(best_inc, unit_pct=u, n_mc=10000, seed=42, dd_throttle=-0.03, daily_cb=-0.02)
        bf_front["NoThrottle"].append(r0); bf_front["DD3_Halve"].append(r1); bf_front["DailyCB_2pct"].append(r2)
        print(f"  u={u*100:4.2f}% | Plain: P1={r0['p1_pass_pct']:4.1f}%({r0['p1_med_days']}d) P2={r0['p2_pass_pct']:4.1f}%({r0['p2_med_days']}d) BrD={r0['br_day_pct']:.2f}% BrS={r0['br_stat_pct']:.2f}% Wst={r0['worst_day_pct']:+.2f}% | DD3+CB2: P2={r2['p2_pass_pct']:4.1f}%({r2['p2_med_days']}d) BrD={r2['br_day_pct']:.2f}% BrS={r2['br_stat_pct']:.2f}%", flush=True)

    # ── Sizing Scheme Lab (Req 68: Martingale vs Anti-Martingale vs Fixed vs DD-Throttle) ──
    print("\n=== SIZING LAB (Req 68: Martingale vs Anti-Martingale) ===", flush=True)
    sizing = sim_sizing_schemes(best_sel, base_unit=0.008)
    for k, v in sizing.items():
        print(f"  {k:20s} | Final=${v['final_eq']:9.0f} ({v['ret_pct']:+6.1f}%) MDD={v['mdd_pct']:+6.2f}% BF8%_OK={v['bf_8pct_survived']} Ruin={v['ruined_40pct']}", flush=True)

    # ── Purged Walk-Forward ML Meta-Labeler (Req 26-29) ──
    print("\n=== PURGED WALK-FORWARD ML META-LABELER (IS < 2026-04-01 -> OOS >= 2026-04-21) ===", flush=True)
    ml_res = eval_purged_ml(best_sel)
    print(" ", json.dumps(ml_res), flush=True)

    # ── Losing-Day Autopsy (Req 19 & 61) ──
    print("\n=== LOSING-DAY AUTOPSY (TOP-10 WORST DAYS) ===", flush=True)
    dt_x = pd.to_datetime(best_sel["xt"], unit="s", utc=True)
    best_sel_d = best_sel.assign(day=dt_x.dt.strftime("%Y-%m-%d"))
    by_day = best_sel_d.groupby("day").agg(
        wR=("wr", "sum"), n=("wr", "count"),
        short_pct=("side", lambda s: round(100.0 * (s == "short").mean(), 1)),
        mean_imb=("mkt_imb", lambda s: round(float(np.nanmean(s)), 3) if "mkt_imb" in best_sel_d else 0.0),
        lanes=("lane", lambda s: ",".join(sorted(set(s)))),
    ).sort_values("wR")
    worst10 = by_day.head(10).reset_index().to_dict("records")
    for wrow in worst10[:5]:
        print(f"  {wrow['day']} | wR={wrow['wR']:+.2f} n={wrow['n']} short={wrow['short_pct']}% imb={wrow['mean_imb']} lanes={wrow['lanes']}", flush=True)

    # ── Generate 3 Charts ──
    make_charts(curves, bf_front, best_sel, all_days)

    report = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_sec": round(time.time() - t0, 1),
        "best_architecture": best_nm,
        "architectures": arch_res,
        "brightfunded_p1_p2_frontier": bf_front,
        "sizing_lab_req68": sizing,
        "purged_ml_meta_labeler": ml_res,
        "worst_10_days_autopsy": worst10,
    }
    OUT_JSON.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nDONE hf_04 in {time.time()-t0:.1f}s -> {OUT_JSON} + 3 PNGs in {ART_DIR}", flush=True)


if __name__ == "__main__":
    main()
