#!/usr/bin/env python3
"""BF39 Quantitative Equity-Curve V2: Upgraded Exits + V9_6H1H + L1 Higher Priority/Weight + CAP_DIR5/4 + Inv-ATR + Purged ML Audit."""
from __future__ import annotations

import json
import math
import pickle
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.preprocessing import StandardScaler

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.bf39_quant_equity_study import (
    OCT10_END,
    OCT10_START,
    filter_bf,
    metrics_pack,
    run_advanced_portfolio,
)
from research.hf_02_micro_opt_l1_l6 import sim_exit_micro
from research.hf_04_ml_sizing_portfolio_bf import (
    TS_IS_END,
    TS_OOS_START,
    build_4h_mtm,
    hansen_spa_p,
    sim_bf_p1_p2,
)
from research.rea_redteam_and_spotperp_audit import deflated_sharpe

CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
P2_PKL = REPO / "research" / "_hf_02_trades_pool.pkl"
P3_PKL = REPO / "research" / "_hf_03_trades_pool.pkl"
UNI_JSON = REPO / "research" / "brightfunded_delta_universe.json"
OUT_JSON = REPO / "research" / "bf39_quant_equity_v2_report.json"


def apply_exit_upgrade(
    df_trades: pd.DataFrame, cache: dict[str, Any], bar_sec: int, max_bars: int, **exit_kw: Any
) -> pd.DataFrame:
    """Re-simulate exact signal set under upgraded causal exit rule with TIER_REAL + stress slippage."""
    if df_trades.empty:
        return df_trades.copy()
    kw = dict(exit_kw)
    if "early_cut_hours" in kw:
        h = kw.pop("early_cut_hours")
        kw["early_cut_bars"] = max(2, int(round(h * 3600 / bar_sec)))
    out_rows = []
    for r in df_trades.to_dict("records"):
        c = cache.get(r["sym"])
        if not c:
            continue
        ts = c["ts"]
        ei = int(np.searchsorted(ts, int(r["ts_entry"]), side="left"))
        if ei >= len(ts) - 2:
            continue
        qv = float(r.get("qvol24") or 0.0)
        fee_bp = 12.0 if qv >= 50e6 else (20.0 if qv >= 15e6 else (35.0 if qv >= 5e6 else 60.0))
        sl_slip = 0.08 if qv >= 50e6 else (0.12 if qv >= 15e6 else (0.18 if qv >= 5e6 else 0.25))
        ep = float(r["entry_px"]); slp = float(r["sl_px"]); at = float(r["atr"])
        rf = max(0.002, abs(ep - slp) / max(1e-12, ep))
        # Base simulation at 10bp for identical normalization formula
        r10, xt, mfe, hb = sim_exit_micro(
            c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float),
            ts, c["fbp"].astype(float), ei, str(r["side"]), slp, at,
            bar_sec=bar_sec, max_bars=max_bars, fee_bp=10.0, **kw,
        )
        if not math.isfinite(r10):
            continue
        neg = r10 <= 0.0
        r_real = r10 - ((fee_bp - 10.0) / 10000.0) / rf - (sl_slip if neg else 0.0)
        r_stress = r10 - (fee_bp / 10000.0) / rf - ((sl_slip + 0.15) if neg else 0.0)
        rr = dict(r)
        rr["xt"] = int(xt); rr["r10"] = float(r10); rr["mfe"] = float(mfe); rr["hb"] = int(hb)
        rr["r_real"] = float(r_real); rr["r_stress"] = float(r_stress)
        if not np.isfinite(rr.get("atr_pct", np.nan)) or rr.get("atr_pct", 0) <= 0:
            rr["atr_pct"] = (at / max(1e-9, ep)) * 100.0
        out_rows.append(rr)
    return pd.DataFrame(out_rows)


def cap_per_bar(df: pd.DataFrame, max_per_bar: int = 2) -> pd.DataFrame:
    if df.empty:
        return df.copy()
    d = df[df["qvol24"].fillna(0.0) >= 15e6].sort_values(
        ["ts_entry", "qvol24", "sym"], ascending=[True, False, True]
    ).copy()
    d["_rk"] = d.groupby("ts_entry").cumcount()
    return d[d["_rk"] < max_per_bar].drop(columns=["_rk"]).reset_index(drop=True)


def run_purged_ml_audit(sel: pd.DataFrame, c4: dict[str, Any]) -> dict[str, Any]:
    """Enrich selected trades purely from causal cache features at entry_bar-1, test purged IS->OOS ML + permutation p."""
    feats_data = []
    for r in sel.itertuples(index=False):
        c = c4.get(r.sym)
        if not c:
            continue
        k = int(np.searchsorted(c["ts"], int(r.ts_entry), side="right")) - 1
        if k < 1:
            continue
        sgn = 1.0 if r.side == "long" else -1.0
        ap = float(c["atr_pct"][k]) if np.isfinite(c["atr_pct"][k]) else 3.0
        bp = float(c["bbw_pct"][k]) if np.isfinite(c["bbw_pct"][k]) else 50.0
        e4 = sgn * (float(c["e233_slp"][k]) if np.isfinite(c["e233_slp"][k]) else 0.0)
        oi1 = float(c["oi1d"][k]) if np.isfinite(c["oi1d"][k]) else 0.0
        pr = sgn * (float(c["prem24"][k]) if np.isfinite(c["prem24"][k]) else 0.0)
        ls = float(c["ls_ratio"][k]) if np.isfinite(c["ls_ratio"][k]) else 1.0
        mi = sgn * float(getattr(r, "mkt_imb", 0.0) or 0.0)
        lq = float(c["sz"][k] if r.side == "long" else c["lz"][k])
        lq = lq if np.isfinite(lq) else 1.5
        qv = math.log10(max(1e6, float(r.qvol24 or 15e6)))
        feats_data.append({
            "ts_entry": int(r.ts_entry), "xt": int(r.xt), "wr": float(r.wr), "r_real": float(r.r_real),
            "is_short": float(r.side == "short"), "atr_pct": ap, "bbw_pct": bp, "e4_al": e4,
            "oi1d": oi1, "prem_al": pr, "ls_ratio": ls, "mkt_al": mi, "liq_z": lq, "log_q": qv,
        })
    df = pd.DataFrame(feats_data)
    fcols = ["is_short", "atr_pct", "bbw_pct", "e4_al", "oi1d", "prem_al", "ls_ratio", "mkt_al", "liq_z", "log_q"]
    tr = df[df["xt"] < TS_IS_END].copy()
    te = df[df["ts_entry"] >= TS_OOS_START].copy()
    if len(tr) < 80 or len(te) < 60:
        return {"ok": False, "n_tr": len(tr), "n_te": len(te)}

    # Fold winsorize strictly from IS quantiles [1%, 99%]
    for fc in fcols:
        ql, qh = float(tr[fc].quantile(0.01)), float(tr[fc].quantile(0.99))
        tr[fc] = tr[fc].clip(ql, qh)
        te[fc] = te[fc].clip(ql, qh)

    sc = StandardScaler().fit(tr[fcols].to_numpy(float))
    X_tr = sc.transform(tr[fcols].to_numpy(float))
    y_tr = (tr["r_real"].to_numpy(float) > 0).astype(int)
    X_te = sc.transform(te[fcols].to_numpy(float))
    y_te = (te["r_real"].to_numpy(float) > 0).astype(int)
    r_te = te["wr"].to_numpy(float)

    clf = LogisticRegression(C=0.05, max_iter=500).fit(X_tr, y_tr)
    prob = clf.predict_proba(X_te)[:, 1]
    auc = float(roc_auc_score(y_te, prob))

    # 200x permutation test
    rng = np.random.default_rng(7)
    perms = []
    for _ in range(200):
        c_p = LogisticRegression(C=0.05, max_iter=300).fit(X_tr, rng.permutation(y_tr))
        perms.append(float(roc_auc_score(y_te, c_p.predict_proba(X_te)[:, 1])))
    perm_p = float((np.sum(np.array(perms) >= auc) + 1) / 201.0)

    # Check bottom-quartile drop vs top-half boost strictly calibrated from IS prob quantiles
    p_tr = clf.predict_proba(X_tr)[:, 1]
    q25 = float(np.quantile(p_tr, 0.25))
    q50 = float(np.quantile(p_tr, 0.50))
    keep_75 = r_te[prob >= q25]
    top_50 = r_te[prob >= q50]
    w_scaled = r_te * np.clip(0.5 + (prob - q50) * 3.0, 0.5, 1.5)
    return {
        "ok": True, "n_tr": len(tr), "n_te": len(te),
        "oos_auc": round(auc, 4), "perm_p": round(perm_p, 4),
        "base_oos_wR": round(float(r_te.sum()), 2), "base_pf": round(float(r_te[r_te > 0].sum() / max(1e-9, abs(r_te[r_te < 0].sum()))), 2),
        "keep75_oos_wR": round(float(keep_75.sum()), 2), "keep75_n": int(len(keep_75)),
        "keep75_pf": round(float(keep_75[keep_75 > 0].sum() / max(1e-9, abs(keep_75[keep_75 < 0].sum()))), 2) if len(keep_75) else 0.0,
        "top50_oos_wR": round(float(top_50.sum()), 2),
        "scaled_oos_wR": round(float(w_scaled.sum()), 2),
        "coefs": {fc: round(float(co), 3) for fc, co in zip(fcols, clf.coef_[0])},
    }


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

    print("=== 1. RE-SIMULATING UPGRADED IS-VERIFIED EXITS ON BF32 ONLY ===", flush=True)
    # Apply strict IS->OOS hf_06 winning exit upgrades inside BF32
    lanes = {
        "V10_cap2":      cap_per_bar(filter_bf(P3["V10_4H_both_csc"], bf32), 2),
        "V9_6H1H":       filter_bf(P3["V9_6H1H_E233_F3R"], bf32),
        "L6_BF7_F3R":    filter_bf(P2["L6_UPG_6x_BF7_e4"], bf32),
        "L6_BF7_CUT24":  apply_exit_upgrade(filter_bf(P2["L6_UPG_6x_BF7_e4"], bf32), c1, 3600, 240, tp_r=3.5, early_cut_hours=24, early_cut_mfe=0.25),
        "L6_BF7_CH2":    apply_exit_upgrade(filter_bf(P2["L6_UPG_6x_BF7_e4"], bf32), c1, 3600, 240, tp_r=8.0, tr_atr=2.75, tr_at=2.0, floor_r=0.5),
        "L4_A33_BASE":   filter_bf(P2["L4_A33_S183_base"], bf32),
        "L4_BF7_CH2":    apply_exit_upgrade(filter_bf(P2["L4_CRY_S183_BF7_e4"], bf32), c6, 21600, 80, tp_r=8.0, tr_atr=2.0, tr_at=2.5, floor_r=0.0),
        "L4_A33_CH2":    apply_exit_upgrade(filter_bf(P2["L4_A33_S183_base"], bf32), c6, 21600, 80, tp_r=8.0, tr_atr=2.0, tr_at=2.5, floor_r=0.0),
        "L1_4H_BASE":    filter_bf(P2["L1_live_4h_mkt030"], bf32),
        "L1_4H_CH4":     apply_exit_upgrade(filter_bf(P2["L1_live_4h_mkt030"], bf32), c30, 1800, 192, tp_r=8.0, tr_atr=4.0, tr_at=2.5, floor_r=1.0),
        "L5_6H_BASE":    filter_bf(P2["L5_CRY_6H_e4_p2"], bf32),
        "L5_6H_CH2":     apply_exit_upgrade(filter_bf(P2["L5_CRY_6H_e4_p2"], bf32), c6, 21600, 80, tp_r=8.0, tr_atr=2.0, tr_at=2.5, floor_r=0.0),
    }

    lane_stats = {}
    print(f"  {'Lane (BF32)':15s} | {'N':>3s} {'PF':>4s} {'stPF':>4s} {'TotR':>6s} {'exO10':>6s} {'IS':>5s} {'OOS':>5s} {'WrPct':>5s}")
    for nm, df_ in lanes.items():
        d_u = df_ if nm.startswith("L1") else df_[df_["qvol24"].fillna(0) >= 15e6]
        ra = d_u["r_real"].to_numpy(float); rs = d_u["r_stress"].to_numpy(float)
        xt = d_u["xt"].to_numpy(np.int64); te = d_u["ts_entry"].to_numpy(np.int64)
        pf = float(ra[ra > 0].sum() / max(1e-9, abs(ra[ra < 0].sum())))
        st_pf = float(rs[rs > 0].sum() / max(1e-9, abs(rs[rs < 0].sum())))
        ex_o10 = float(ra[~((xt >= OCT10_START) & (xt < OCT10_END))].sum())
        is_r = float(ra[xt < TS_IS_END].sum())
        oos_r = float(ra[te >= TS_OOS_START].sum())
        wr = 100.0 * float((ra > 0).mean())
        lane_stats[nm] = {"n": len(d_u), "pf": round(pf, 2), "st_pf": round(st_pf, 2), "tot_r": round(float(ra.sum()), 1), "exO10": round(ex_o10, 1), "is_r": round(is_r, 1), "oos_r": round(oos_r, 1), "wr": round(wr, 1)}
        print(f"  {nm:15s} | {len(d_u):3d} {pf:4.2f} {st_pf:4.2f} {ra.sum():+6.1f} {ex_o10:+6.1f} {is_r:+5.1f} {oos_r:+5.1f} {wr:5.1f}%")

    # Compute IS median ATR% for bounded Inv-ATR parity
    atr_med_is = float(pd.concat([
        (d["atr_pct"] if "atr_pct" in d.columns else (d["atr"] / d["entry_px"] * 100.0))
        for k in ("V10_cap2", "L6_BF7_CUT24", "L4_BF7_CH2", "L1_4H_CH4", "L5_6H_CH2")
        for d in [lanes[k][lanes[k]["xt"] < TS_IS_END]] if not d.empty
    ]).median())

    # Candidate BF32 Equity-Curve Architectures
    archs = [
        ("A0_OLD_BASE_MD10",
         ["V10_cap2", "L6_BF7_F3R", "L4_A33_BASE", "L1_4H_BASE", "L5_6H_BASE"],
         {"V10_cap2": 0.24, "L6_BF7_F3R": 0.22, "L4_A33_BASE": 0.18, "L1_4H_BASE": 0.20, "L5_6H_BASE": 0.16},
         {"max_dir": 10, "max_total_open": 24, "max_per_bar": 0, "vol_parity": False}),

        ("A1_UPG5_DIR5_CAP2",
         ["V10_cap2", "L6_BF7_CUT24", "L4_A33_CH2", "L1_4H_CH4", "L5_6H_CH2"],
         {"V10_cap2": 0.24, "L6_BF7_CUT24": 0.22, "L4_A33_CH2": 0.18, "L1_4H_CH4": 0.20, "L5_6H_CH2": 0.16},
         {"max_dir": 5, "max_total_open": 10, "max_per_bar": 2, "vol_parity": False}),

        ("A2_UPG5_INVATR_DIR5",
         ["V10_cap2", "L6_BF7_CUT24", "L4_A33_CH2", "L1_4H_CH4", "L5_6H_CH2"],
         {"V10_cap2": 0.24, "L6_BF7_CUT24": 0.22, "L4_A33_CH2": 0.18, "L1_4H_CH4": 0.20, "L5_6H_CH2": 0.16},
         {"max_dir": 5, "max_total_open": 10, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is}),

        ("A3_ELITE6_ADD_V9_DIR5",
         ["V9_6H1H", "L6_BF7_CUT24", "L4_BF7_CH2", "L1_4H_CH4", "V10_cap2", "L5_6H_CH2"],
         {"V9_6H1H": 0.22, "L6_BF7_CUT24": 0.20, "L4_BF7_CH2": 0.16, "L1_4H_CH4": 0.22, "V10_cap2": 0.12, "L5_6H_CH2": 0.08},
         {"max_dir": 5, "max_total_open": 12, "max_per_bar": 2, "vol_parity": False}),

        ("A4_ELITE6_ADD_V9_INVATR",
         ["V9_6H1H", "L6_BF7_CUT24", "L4_BF7_CH2", "L1_4H_CH4", "V10_cap2", "L5_6H_CH2"],
         {"V9_6H1H": 0.22, "L6_BF7_CUT24": 0.20, "L4_BF7_CH2": 0.16, "L1_4H_CH4": 0.22, "V10_cap2": 0.12, "L5_6H_CH2": 0.08},
         {"max_dir": 5, "max_total_open": 12, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is}),

        ("A5_L1_ANCHOR_V9_DIR5",
         ["V9_6H1H", "L6_BF7_CUT24", "L4_A33_CH2", "L1_4H_CH4", "V10_cap2", "L5_6H_CH2"],
         {"V9_6H1H": 0.20, "L6_BF7_CUT24": 0.18, "L4_A33_CH2": 0.15, "L1_4H_CH4": 0.27, "V10_cap2": 0.12, "L5_6H_CH2": 0.08},
         {"max_dir": 5, "max_total_open": 12, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is}),

        ("A6_SNIPER5_NOL5_V9",
         ["V9_6H1H", "L6_BF7_CUT24", "L4_BF7_CH2", "L1_4H_CH4", "V10_cap2"],
         {"V9_6H1H": 0.22, "L6_BF7_CUT24": 0.20, "L4_BF7_CH2": 0.18, "L1_4H_CH4": 0.24, "V10_cap2": 0.16},
         {"max_dir": 5, "max_total_open": 10, "max_per_bar": 2, "vol_parity": False}),

        ("A7_SNIPER5_NOL5_V9_ATR",
         ["V9_6H1H", "L6_BF7_CUT24", "L4_BF7_CH2", "L1_4H_CH4", "V10_cap2"],
         {"V9_6H1H": 0.22, "L6_BF7_CUT24": 0.20, "L4_BF7_CH2": 0.18, "L1_4H_CH4": 0.24, "V10_cap2": 0.16},
         {"max_dir": 5, "max_total_open": 10, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is}),

        ("A8_SNIPER5_DIR4_ATR",
         ["V9_6H1H", "L6_BF7_CUT24", "L4_BF7_CH2", "L1_4H_CH4", "V10_cap2"],
         {"V9_6H1H": 0.22, "L6_BF7_CUT24": 0.20, "L4_BF7_CH2": 0.18, "L1_4H_CH4": 0.24, "V10_cap2": 0.16},
         {"max_dir": 4, "max_total_open": 8, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is}),

        ("A9_ALL6_CHAND_STACK",
         ["V9_6H1H", "L6_BF7_CH2", "L4_A33_CH2", "L1_4H_CH4", "V10_cap2", "L5_6H_CH2"],
         {"V9_6H1H": 0.22, "L6_BF7_CH2": 0.20, "L4_A33_CH2": 0.16, "L1_4H_CH4": 0.22, "V10_cap2": 0.12, "L5_6H_CH2": 0.08},
         {"max_dir": 5, "max_total_open": 12, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is}),
    ]

    print("\n=== 2. BF32 PORTFOLIO V2 BENCHMARK (TRUE 4H MTM, STRICT IS->OOS EXITS) ===", flush=True)
    print(f"  {'Model':22s} | {'N':>3s} {'PF':>4s} {'stPF':>4s} {'Tot':>5s} {'exO10':>5s} {'OOS':>5s} {'ex3d':>5s} {'Sh_ex':>5s} {'OO_Sh':>5s} {'Sort':>5s} {'Calm':>4s} {'WrstD':>5s} {'MDD_M':>5s} {'DSRx':>4s} {'SPAo':>5s} | {'AM$ exO10':>9s}")
    results = {}
    sels = {}
    inc4s = {}
    for nm, prio, wt, kw in archs:
        sel, inc4 = run_advanced_portfolio(lanes, prio, wt, c4=c4, h4_grid=h4_grid, **kw)
        pk = metrics_pack(nm, sel, inc4, all_days, skip_mc=False)
        pk["weights"] = wt; pk["params"] = kw
        # Add BrightFunded 2.5% and 2.2% frontier check cleanly
        pk["bf_frontier"]["u25bp"] = sim_bf_p1_p2(inc4, unit_pct=0.025, dd_throttle=-0.03, n_mc=6000)
        results[nm] = pk; sels[nm] = sel; inc4s[nm] = inc4
        print(f"  {nm:22s} | {pk['n']:3d} {pk['pf']:4.2f} {pk['st_pf']:4.2f} {pk['tot_wR']:+5.1f} {pk['exO10_wR']:+5.1f} {pk['oos_wR']:+5.1f} {pk['oos_ex3d_wR']:+5.1f} {pk['sh_ex']:5.2f} {pk['oos_sh']:+5.2f} {pk['sortino']:5.2f} {pk['calmar']:4.1f} {pk['worst_day_wR']:+5.2f} {pk['mdd_mtm_wR']:+5.2f} {pk['dsr_ex_pct']:4.0f} {pk['spa_oos']:5.3f} | ${pk['am15_exO10_eq']:8.0f}", flush=True)

    # Pick winner strictly on IS Sharpe + IS PF * balance (NO OOS peeking), then report full BF frontier + Purged ML Audit!
    # Wait: compute IS-only metrics for strict selection verification!
    print("\n=== 3. STRICT IS-ONLY RANKING & BRIGHTFUNDED FULL FRONTIER (ZERO OOS PEEKING) ===", flush=True)
    is_rank = []
    for nm, sel in sels.items():
        s_is = sel[sel["xt"] < TS_IS_END]
        ra_is = s_is["wr"].to_numpy(float)
        is_days = all_days[all_days < (TS_IS_END // 86400)]
        dr_is = pd.Series(ra_is).groupby(s_is["xt"].to_numpy(np.int64) // 86400).sum().reindex(is_days, fill_value=0.0).to_numpy(float)
        sh_is = float(dr_is.mean() / dr_is.std(ddof=1) * math.sqrt(365.0)) if dr_is.std(ddof=1) > 0 else 0.0
        pf_is = float(ra_is[ra_is > 0].sum() / max(1e-9, abs(ra_is[ra_is < 0].sum())))
        r_is_ex = float(s_is[~((s_is["xt"] >= OCT10_START) & (s_is["xt"] < OCT10_END))]["wr"].sum())
        is_rank.append((nm, round(sh_is, 2), round(pf_is, 2), round(float(ra_is.sum()), 2), round(r_is_ex, 2)))
    is_rank.sort(key=lambda x: x[1], reverse=True)
    for nm, sh_is, pf_is, r_is, r_ix in is_rank:
        print(f"  IS RANK {nm:22s}: IS_Sh={sh_is:.2f}, IS_PF={pf_is:.2f}, IS_wR={r_is:+.1f} (exO10 {r_ix:+.1f}) | OOS_wR={results[nm]['oos_wR']:+.1f} OOS_Sh={results[nm]['oos_sh']:.2f}")

    best_nm = is_rank[0][0]
    print(f"\n=== 4. BRIGHTFUNDED 2-STEP FRONTIER FOR IS-SELECTED WINNER ({best_nm}) & A4 & A1 ===", flush=True)
    for chk_nm in sorted({best_nm, "A0_OLD_BASE_MD10", "A4_ELITE6_ADD_V9_INVATR", "A7_SNIPER5_NOL5_V9_ATR", "A1_UPG5_DIR5_CAP2"}):
        print(f"  [{chk_nm}]")
        for uk, bf in results[chk_nm]["bf_frontier"].items():
            print(f"    {uk:6s} (u={bf['unit_pct']:4.2f}%): P1={bf['p1_pass_pct']:4.1f}%({bf['p1_med_days']:2d}d) P2={bf['p2_pass_pct']:4.1f}%({bf['p2_med_days']:2d}d) WrstD={bf['worst_day_pct']:+5.2f}% MDD={bf['mdd_mtm_pct']:+6.2f}% BrD={bf['br_day_pct']:4.2f}% BrS={bf['br_stat_pct']:4.2f}% BrT={bf['br_trail_pct']:4.2f}%")

    print(f"\n=== 5. PURGED IS->OOS ML META-FILTER AUDIT ON {best_nm} ===", flush=True)
    ml_audit = run_purged_ml_audit(sels[best_nm], c4)
    print(" ", json.dumps(ml_audit, indent=2))

    rep = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_sec": round(time.time() - t0, 1),
        "atr_med_is_pct": round(atr_med_is, 3),
        "lane_stats_bf32": lane_stats,
        "is_selection_ranking": is_rank,
        "is_selected_winner": best_nm,
        "architectures": results,
        "purged_ml_audit_winner": ml_audit,
    }
    OUT_JSON.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    print(f"\nDONE v2 in {time.time()-t0:.1f}s -> {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()
