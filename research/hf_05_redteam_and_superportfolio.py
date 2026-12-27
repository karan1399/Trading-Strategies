#!/usr/bin/env python3
"""Overnight HF Phase 5: Ruthless Red-Team of V10/V7/V9/L5/L6 (ex-2025-10-10, 1000x placebo, causality) + Grand HF-ALPHA-v2 Super-Portfolio."""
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

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.hf_02_micro_opt_l1_l6 import sim_exit_micro
from research.hf_04_ml_sizing_portfolio_bf import (
    ART_DIR,
    TS_IS_END,
    TS_OOS_START,
    build_4h_mtm,
    hansen_spa_p,
    run_portfolio,
    sim_bf_p1_p2,
)
from research.rea_redteam_and_spotperp_audit import deflated_sharpe

CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
P2_PKL = REPO / "research" / "_hf_02_trades_pool.pkl"
P3_PKL = REPO / "research" / "_hf_03_trades_pool.pkl"
OUT_JSON = REPO / "research" / "hf_05_superportfolio_report.json"
OUT_POOLS_JSON = REPO / "research" / "hf_05_superportfolio_spec.json"

OCT10_START = int(pd.Timestamp("2025-10-10T00:00:00Z").timestamp())
OCT10_END = int(pd.Timestamp("2025-10-11T00:00:00Z").timestamp())


def c8_take(df: pd.DataFrame, *, cap: int = 8, min_q: float = 15e6, max_per_bar: int = 0) -> pd.DataFrame:
    if df.empty:
        return df.copy()
    d = df.copy()
    if min_q > 0 and "qvol24" in d.columns:
        d = d[d["qvol24"].fillna(0.0) >= min_q]
    d = d.sort_values(["ts_entry", "qvol24", "sym"], ascending=[True, False, True]).reset_index(drop=True)
    op: list[tuple[int, str]] = []
    bar_cnt: dict[int, int] = {}
    keep = []
    for idx, r in enumerate(d.itertuples(index=False)):
        te = int(r.ts_entry)
        op = [p for p in op if p[0] > te]
        if len(op) >= cap or any(p[1] == r.sym for p in op):
            continue
        if max_per_bar > 0 and bar_cnt.get(te, 0) >= max_per_bar:
            continue
        op.append((int(r.xt), r.sym))
        bar_cnt[te] = bar_cnt.get(te, 0) + 1
        keep.append(idx)
    return d.iloc[keep].reset_index(drop=True)


def placebo_oos_exact(tk: pd.DataFrame, cache: dict[str, Any], ent_sec: int, *, tp_r: float = 3.0, sl_mult: float = 3.0, n_perm: int = 1000, seed: int = 99) -> float:
    oo = tk[tk["ts_entry"] >= TS_OOS_START]
    if len(oo) < 15:
        return 1.0
    obs = float(oo["r_real"].mean())
    rng = np.random.default_rng(seed)
    ps, pl = [], []
    for sym in list(oo["sym"].unique())[:35]:
        c = cache.get(sym)
        if not c:
            continue
        ts, op, hi, lo, cl, fbp, atr = c["ts"], c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float), c["fbp"].astype(float), c["atr"]
        idxs = np.where((ts >= TS_OOS_START) & (np.arange(len(ts)) < len(ts) - 30) & np.isfinite(atr) & (atr > 0))[0]
        if len(idxs) == 0:
            continue
        for k in idxs[::max(1, len(idxs) // 25)]:
            ep = float(op[k + 1]); at = float(atr[k])
            if ep <= 0 or at <= 0:
                continue
            for sd_, sgn, tgt in (("short", -1.0, ps), ("long", 1.0, pl)):
                r10, _, _, _ = sim_exit_micro(op, hi, lo, cl, ts, fbp, int(k + 1), sd_, ep - sgn * sl_mult * at, at, tp_r=tp_r, max_bars=80, bar_sec=ent_sec)
                if math.isfinite(r10):
                    rf = max(0.002, (sl_mult * at) / ep)
                    tgt.append(r10 - (10.0 / 10000.0) / rf - (0.12 if r10 <= 0 else 0.0))
    ps_a = np.asarray(ps if ps else [0.0]); pl_a = np.asarray(pl if pl else [0.0])
    ns = int((oo["side"] == "short").sum()); nl = int((oo["side"] == "long").sum())
    ge = 0
    for _ in range(n_perm):
        m = ((ps_a[rng.integers(0, len(ps_a), ns)].sum() if ns else 0.0) + (pl_a[rng.integers(0, len(pl_a), nl)].sum() if nl else 0.0)) / len(oo)
        if m >= obs:
            ge += 1
    return round(float((ge + 1) / (n_perm + 1)), 4)


def lane_redteam(nm: str, df_raw: pd.DataFrame, cache: dict[str, Any], ent_sec: int, all_days: np.ndarray, *, min_q: float = 15e6, tp_r: float = 3.0, sl_mult: float = 3.0, max_per_bar: int = 0) -> dict[str, Any]:
    tk = c8_take(df_raw, cap=8, min_q=min_q, max_per_bar=max_per_bar)
    if tk.empty:
        return {"ok": False}
    # Ex-2025-10-10 version
    tk_ex = tk[~((tk["xt"] >= OCT10_START) & (tk["xt"] < OCT10_END))].reset_index(drop=True)
    ra = tk["r_real"].to_numpy(float); ta = tk["xt"].to_numpy(np.int64)
    dr = pd.Series(ra).groupby(ta // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    oo = tk[tk["ts_entry"] >= TS_OOS_START]
    ora = oo["r_real"].to_numpy(float)
    oo_days = all_days[all_days >= (TS_OOS_START // 86400)]
    odr = pd.Series(ora).groupby(oo["xt"].to_numpy(np.int64) // 86400).sum().reindex(oo_days, fill_value=0.0).to_numpy(float)
    oo_sh = float(odr.mean() / odr.std(ddof=1) * math.sqrt(365.0)) if len(odr) > 5 and odr.std(ddof=1) > 0 else 0.0
    oo_pf = float(ora[ora > 0].sum() / max(1e-9, abs(ora[ora < 0].sum()))) if len(ora) else 0.0
    sh = float(dr.mean() / dr.std(ddof=1) * math.sqrt(365.0)) if dr.std(ddof=1) > 0 else 0.0
    _, dsr = deflated_sharpe(pd.Series(dr, index=all_days), m_trials=450)
    # Winsorized / clipped daily-R DSR (sanity check for positive crash skew!)
    dr_w = np.clip(dr, -10.0, 10.0)
    _, dsr_clip = deflated_sharpe(pd.Series(dr_w, index=all_days), m_trials=450)
    dt = pd.to_datetime(ta, unit="s", utc=True)
    qm = {str(k): round(float(v), 1) for k, v in tk.assign(q=dt.year.astype(str) + "Q" + dt.quarter.astype(str)).groupby("q")["r_real"].sum().items()}
    st_ra = tk["r_stress"].to_numpy(float)
    st_pf = float(st_ra[st_ra > 0].sum() / max(1e-9, abs(st_ra[st_ra < 0].sum())))
    plac_p = placebo_oos_exact(tk, cache, ent_sec, tp_r=tp_r, sl_mult=sl_mult, n_perm=1000)
    # Also check strict OOS top-3-days share
    o_s = pd.Series(ora).groupby(oo["xt"].to_numpy(np.int64) // 86400).sum().sort_values(ascending=False)
    o_ex3 = float(ora.sum() - o_s.head(3).sum())
    return {
        "n": len(tk), "n_oos": len(oo),
        "wr": round(100.0 * float((ra > 0).mean()), 1),
        "pf": round(float(ra[ra > 0].sum() / max(1e-9, abs(ra[ra < 0].sum()))), 2),
        "tot_r": round(float(ra.sum()), 1),
        "ex_oct10_r": round(float(tk_ex["r_real"].sum()), 1),
        "oos_r": round(float(ora.sum()), 1),
        "oos_ex_top3d": round(o_ex3, 1),
        "oos_pf": round(oo_pf, 2),
        "oos_sh": round(oo_sh, 2),
        "sh": round(sh, 2),
        "dsr_raw": round(100.0 * float(dsr), 1),
        "dsr_clip10": round(100.0 * float(dsr_clip), 1),
        "spa_oos_p": hansen_spa_p(odr),
        "spa_all_p": hansen_spa_p(dr),
        "placebo_oos_p": plac_p,
        "st_pf": round(st_pf, 2),
        "q_pos": int(sum(1 for v in qm.values() if v > 0)),
        "q_tot": len(qm),
        "quarters": qm,
    }


def main() -> None:
    t0 = time.time()
    P = pickle.load(CACHE_PKL.open("rb"))
    P2 = pickle.load(P2_PKL.open("rb"))
    P3 = pickle.load(P3_PKL.open("rb"))
    c30, c1, c4, c6 = P["c30"], P["c1"], P["c4"], P["c6"]
    h4_grid = c4["BTC"]["ts"]
    all_days = np.arange(int(h4_grid[0] // 86400), int(h4_grid[-1] // 86400) + 1, dtype=np.int64)
    dts_h4 = pd.to_datetime(h4_grid, unit="s", utc=True)

    # ── 1. Red-Team Every Top Candidate (incl. exact 1,000x OOS placebo + ex-Oct-10 + OOS ex-top-3d + clipped DSR) ──
    print("=== 1. RUTHLESS RED-TEAM AUDIT (TIER_REAL, OOS 1,000x PLACEBO, EX-2025-10-10) ===", flush=True)
    candidates = [
        ("L1_live4h_CH8",   P2["L1_live_4h_CH8"],     c30, 1800,  0.0,  3.5, 3.0, 0),
        ("L1_live4h_mkt",   P2["L1_live_4h_mkt030"],  c30, 1800,  0.0,  3.5, 3.0, 0),
        ("L4_A33_S183",     P2["L4_A33_S183_base"],   c6,  21600, 15e6, 2.0, 3.5, 0),
        ("L4_CRY_noBF7_e4", P2["L4_CRY_S183_noBF7_e4"], c6, 21600, 15e6, 2.5, 3.5, 0),
        ("L5_CRY_6H_e4_p2", P2["L5_CRY_6H_e4_p2"],    c6,  21600, 15e6, 2.5, 3.5, 0),
        ("L5_CRY_4H_noBF7", P2["L5_CRY_4H_noBF7_e4"], c4,  14400, 15e6, 3.0, 3.5, 0),
        ("L6_UPG_6x_q25M",  P2["L6_UPG_6x_q25M_F3R"], c1,  3600,  25e6, 3.0, 3.5, 0),
        ("L6_UPG_6x_BF7",   P2["L6_UPG_6x_BF7_e4"],   c1,  3600,  15e6, 3.0, 3.5, 0),
        ("V7_4H_E233_oiN",  P3["V7_4H_E233_oiN"],     c4,  14400, 15e6, 3.0, 3.0, 0),
        ("V9_6H1H_E233",    P3["V9_6H1H_E233_F3R"],   c1,  3600,  15e6, 3.0, 3.5, 0),
        ("V9_1D1H_E233",    P3["V9_1D1H_E233_F3R"],   c1,  3600,  15e6, 3.0, 3.5, 0),
        ("V10_4H_both_csc", P3["V10_4H_both_csc"],    c4,  14400, 15e6, 3.0, 3.0, 0),
        ("V10_4H_b_cap2",   P3["V10_4H_both_csc"],    c4,  14400, 15e6, 3.0, 3.0, 2),
        ("V10_4H_crowd_S",  P3["V10_4H_crowd_S"],     c4,  14400, 15e6, 3.0, 3.0, 0),
    ]
    rt_res = {}
    for nm, df_, cc, sec, mq, tpr, slm, mpb in candidates:
        r = lane_redteam(nm, df_, cc, sec, all_days, min_q=mq, tp_r=tpr, sl_mult=slm, max_per_bar=mpb)
        rt_res[nm] = r
        print(f"  {nm:17s} | N={r['n']:3d}({r['n_oos']:3d}) PF={r['pf']:.2f} R={r['tot_r']:+5.1f} exO10={r['ex_oct10_r']:+5.1f} | OOS={r['oos_r']:+5.1f}(ex3d={r['oos_ex_top3d']:+5.1f},Sh={r['oos_sh']:+.2f},PF={r['oos_pf']:.2f}) | DSRc={r['dsr_clip10']:4.1f}% SPA={r['spa_oos_p']:.3f} PLC={r['placebo_oos_p']:.3f} stPF={r['st_pf']:.2f} Q+={r['q_pos']}/6", flush=True)

    # ── 2. Build Super-Portfolio HF-ALPHA-v2 (Best Orthogonal Non-Redundant Lanes!) ──
    print("\n=== 2. SUPER-PORTFOLIO COMPARISON (HF-ALPHA-v2, TRUE 4H MTM, DEDUP) ===", flush=True)
    lanes = {
        "L1_4h_mkt": P2["L1_live_4h_mkt030"],
        "L4_6H_W9B": P2["L4_A33_S183_base"],
        "L5_6H_TL":  P2["L5_CRY_6H_e4_p2"],
        "L6_NEST":   P2["L6_UPG_6x_BF7_e4"],
        "V9_6H1H":   P3["V9_6H1H_E233_F3R"],
        "V10_CSC":   P3["V10_4H_both_csc"],
        "V10_CSC2":  P3["V10_4H_both_csc"],
    }
    # Check daily correlation across the 6 elite lanes!
    dmat = {}
    for ln in ("L1_4h_mkt", "L4_6H_W9B", "L5_6H_TL", "L6_NEST", "V9_6H1H", "V10_CSC"):
        tk = c8_take(lanes[ln], cap=8, min_q=0.0 if ln.startswith("L1") else 15e6)
        dmat[ln] = pd.Series(tk["r_real"].to_numpy(float)).groupby(tk["xt"].to_numpy(np.int64) // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    corr_df = pd.DataFrame(dmat).corr().round(3)
    print("\nPAIRWISE DAILY-R CORRELATION MATRIX (ELITE 6):")
    print(corr_df.to_string())

    # Build 4 candidate super-portfolios
    sps = [
        ("SP1_ELITE_4L_NO_V10", ["L6_NEST", "L4_6H_W9B", "L1_4h_mkt", "L5_6H_TL"], {"L6_NEST":0.30,"L4_6H_W9B":0.25,"L1_4h_mkt":0.25,"L5_6H_TL":0.20}, 10, 20),
        ("SP2_ELITE_5L_PLUS_V10", ["V10_CSC", "L6_NEST", "L4_6H_W9B", "L1_4h_mkt", "L5_6H_TL"], {"V10_CSC":0.24,"L6_NEST":0.22,"L4_6H_W9B":0.18,"L1_4h_mkt":0.20,"L5_6H_TL":0.16}, 10, 24),
        ("SP3_ELITE_6L_ALL", ["V10_CSC", "L6_NEST", "L4_6H_W9B", "L1_4h_mkt", "L5_6H_TL", "V9_6H1H"], {"V10_CSC":0.22,"L6_NEST":0.20,"L4_6H_W9B":0.16,"L1_4h_mkt":0.18,"L5_6H_TL":0.14,"V9_6H1H":0.10}, 10, 24),
        ("SP4_EX_OCT10_V10", ["V10_CSC", "L6_NEST", "L4_6H_W9B", "L1_4h_mkt", "L5_6H_TL", "V9_6H1H"], {"V10_CSC":0.22,"L6_NEST":0.20,"L4_6H_W9B":0.16,"L1_4h_mkt":0.18,"L5_6H_TL":0.14,"V9_6H1H":0.10}, 8, 16),
    ]
    sp_res = {}; curves = {}; sel_best = pd.DataFrame(); inc_best = np.zeros(len(h4_grid)); best_sp = ""
    best_score = -999.0
    for nm, prio, wt, md, mto in sps:
        sel = run_portfolio(lanes, prio, wt, min_qvol24=15e6, max_dir=md, max_total_open=mto, dedup_sym=True, r_col="r_real")
        sel_s = run_portfolio(lanes, prio, wt, min_qvol24=15e6, max_dir=md, max_total_open=mto, dedup_sym=True, r_col="r_stress")
        sel_ex = sel[~((sel["xt"] >= OCT10_START) & (sel["xt"] < OCT10_END))].reset_index(drop=True)
        ra = sel["wr"].to_numpy(float); ta = sel["xt"].to_numpy(np.int64)
        dr = pd.Series(ra).groupby(ta // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
        dr_ex = pd.Series(sel_ex["wr"].to_numpy(float)).groupby(sel_ex["xt"].to_numpy(np.int64) // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
        oo = sel[sel["ts_entry"] >= TS_OOS_START]
        ora = oo["wr"].to_numpy(float)
        oo_days = all_days[all_days >= (TS_OOS_START // 86400)]
        odr = pd.Series(ora).groupby(oo["xt"].to_numpy(np.int64) // 86400).sum().reindex(oo_days, fill_value=0.0).to_numpy(float)
        sh = float(dr.mean() / dr.std(ddof=1) * math.sqrt(365.0)) if dr.std(ddof=1) > 0 else 0.0
        sh_ex = float(dr_ex.mean() / dr_ex.std(ddof=1) * math.sqrt(365.0)) if dr_ex.std(ddof=1) > 0 else 0.0
        oo_sh = float(odr.mean() / odr.std(ddof=1) * math.sqrt(365.0)) if len(odr) > 5 and odr.std(ddof=1) > 0 else 0.0
        _, dsr_ex = deflated_sharpe(pd.Series(dr_ex, index=all_days), m_trials=450)
        _, dsr_oo = deflated_sharpe(pd.Series(odr, index=oo_days), m_trials=450)
        pf = float(ra[ra > 0].sum() / max(1e-9, abs(ra[ra < 0].sum())))
        st_pf = float(sel_s["wr"][sel_s["wr"] > 0].sum() / max(1e-9, abs(sel_s["wr"][sel_s["wr"] < 0].sum())))
        dt = pd.to_datetime(ta, unit="s", utc=True)
        qm = {str(k): round(float(v), 2) for k, v in sel.assign(q=dt.year.astype(str) + "Q" + dt.quarter.astype(str)).groupby("q")["wr"].sum().items()}
        inc4 = build_4h_mtm(sel, c4, h4_grid, r_col="r_real")
        inc4_ex = build_4h_mtm(sel_ex, c4, h4_grid, r_col="r_real")
        bf12 = sim_bf_p1_p2(inc4_ex, unit_pct=0.012, n_mc=10000, seed=42, dd_throttle=-0.03, daily_cb=-0.02)
        bf15 = sim_bf_p1_p2(inc4_ex, unit_pct=0.015, n_mc=10000, seed=42, dd_throttle=-0.03, daily_cb=-0.02)
        bf18 = sim_bf_p1_p2(inc4_ex, unit_pct=0.018, n_mc=10000, seed=42, dd_throttle=-0.03, daily_cb=-0.02)
        sp_res[nm] = {
            "n": len(sel), "n_oos": len(oo), "pf": round(pf, 2), "st_pf": round(st_pf, 2),
            "tot_wR": round(float(ra.sum()), 2), "ex_oct10_wR": round(float(sel_ex["wr"].sum()), 2),
            "oos_wR": round(float(ora.sum()), 2), "sh": round(sh, 2), "sh_ex_oct10": round(sh_ex, 2),
            "oos_sh": round(oo_sh, 2), "dsr_ex_pct": round(100.0 * float(dsr_ex), 1),
            "dsr_oo_pct": round(100.0 * float(dsr_oo), 1), "spa_oos_p": hansen_spa_p(odr),
            "spa_ex_p": hansen_spa_p(dr_ex), "q_pos": int(sum(1 for v in qm.values() if v > 0)),
            "quarters": qm, "bf_exO10_120": bf12, "bf_exO10_150": bf15, "bf_exO10_180": bf18,
        }
        curves[nm] = (dts_h4, np.cumsum(inc4_ex))
        print(f"  {nm:22s} | N={len(sel):3d} PF={pf:.2f} stPF={st_pf:.2f} Tot={ra.sum():+5.2f}wR exO10={sel_ex['wr'].sum():+5.2f}wR OOS={ora.sum():+5.2f}wR(Sh={oo_sh:+.2f}) | Sh_ex={sh_ex:+.2f} DSR_ex={100*dsr_ex:4.1f}% SPA_oo={sp_res[nm]['spa_oos_p']:.3f} Q+={sp_res[nm]['q_pos']}/6 | BF@1.5%(exO10,DD3+CB2): P1={bf15['p1_pass_pct']:4.1f}%({bf15['p1_med_days']}d) P2={bf15['p2_pass_pct']:4.1f}%({bf15['p2_med_days']}d) BrD={bf15['br_day_pct']:.2f}% BrS={bf15['br_stat_pct']:.2f}%", flush=True)
        sc = sh_ex + 0.5 * oo_sh
        if sc > best_score:
            best_score = sc; best_sp = nm; sel_best = sel_ex; inc_best = inc4_ex

    # ── 3. Test Hybrid Anti-Martingale + DD3 Throttle on BEST EX-OCT10 Super-Portfolio ──
    print(f"\n=== 3. HYBRID DEFENDER SIZING ON {best_sp} (EX-2025-10-10!) ===", flush=True)
    hyb_res = {}
    for lbl, base_u, win_m, max_m, dd_thr in [
        ("fixed_1.0%",           0.010, 1.0,  1.0,  0.0),
        ("fixed_1.5%",           0.015, 1.0,  1.0,  0.0),
        ("DD3_fixed_1.5%",       0.015, 1.0,  1.0, -0.03),
        ("AM_1.25x_cap1.56_DD3", 0.010, 1.25, 1.56,-0.03),
        ("AM_1.35x_cap1.82_DD3", 0.010, 1.35, 1.82,-0.03),
        ("AM_1.35x_cap2.0_DD3",  0.012, 1.35, 2.00,-0.03),
        ("Martingale_2x_NEVER",  0.010, 2.00, 8.00, 0.0),
    ]:
        eq = 5000.0; hw = 5000.0; mdd = 0.0; streak = 0; mult = 1.0
        for row in sel_best.sort_values("xt").itertuples(index=False):
            if eq <= 2000.0:
                break
            if "Martingale" in lbl:
                mult = min(max_m, 2.0 ** min(streak, 3))
            else:
                mult = min(max_m, win_m ** min(streak, 2))
            sc_dd = 0.5 if (dd_thr < 0 and (eq - hw) / hw <= dd_thr) else 1.0
            eq += float(row.wr) * (eq * base_u * mult * sc_dd)
            hw = max(hw, eq); mdd = min(mdd, (eq - hw) / hw)
            if "Martingale" in lbl:
                streak = (streak + 1) if row.wr <= 0 else 0
            else:
                streak = (streak + 1) if row.wr > 0 else 0
        hyb_res[lbl] = {"final_eq": round(eq, 0), "ret_pct": round((eq / 5000.0 - 1.0) * 100.0, 1), "mdd_pct": round(mdd * 100.0, 2), "bf8_ok": bool(mdd > -0.08)}
        print(f"  {lbl:22s} | Final=${eq:8.0f} ({(eq/5000-1)*100:+6.1f}%) MDD={mdd*100:+6.2f}% BF8%_OK={mdd > -0.08}", flush=True)

    # Chart: Super-portfolio ex-Oct-10 equity curves + correlation heatmap
    plt.style.use("dark_background")
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13, 5), gridspec_kw={"width_ratios": [1.8, 1]})
    for lbl, (dts, eqc) in curves.items():
        ax1.plot(dts, eqc, lw=1.8, label=lbl)
    ax1.axvline(pd.Timestamp("2026-04-21"), color="#f59e0b", ls="--", lw=1.1, label="OOS Start")
    ax1.set_title("HF-ALPHA-v2 Super-Portfolio (EX-2025-10-10 Crash, TIER_REAL 4H MTM)")
    ax1.set_ylabel("Cumulative wR"); ax1.legend(fontsize=7.5); ax1.grid(alpha=0.2)
    im = ax2.imshow(corr_df.values, cmap="RdYlGn", vmin=-0.5, vmax=0.8)
    ax2.set_xticks(range(len(corr_df))); ax2.set_xticklabels(corr_df.columns, rotation=35, ha="right", fontsize=7.5)
    ax2.set_yticks(range(len(corr_df))); ax2.set_yticklabels(corr_df.index, fontsize=7.5)
    for i in range(len(corr_df)):
        for j in range(len(corr_df)):
            ax2.text(j, i, f"{corr_df.values[i, j]:.2f}", ha="center", va="center", color="black", fontsize=7.5, fontweight="bold")
    ax2.set_title("Elite 6 Daily-R Correlation")
    fig.colorbar(im, ax=ax2, fraction=0.046)
    fig.tight_layout(); fig.savefig(ART_DIR / "hf_v2_superportfolio_ex_oct10.png", dpi=140); plt.close(fig)

    rep = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_sec": round(time.time() - t0, 1),
        "best_superportfolio": best_sp,
        "redteam_lanes": rt_res,
        "elite6_corr": corr_df.to_dict(),
        "superportfolios": sp_res,
        "hybrid_defender_sizing_ex_oct10": hyb_res,
    }
    OUT_JSON.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    print(f"\nDONE hf_05 in {time.time()-t0:.1f}s -> {OUT_JSON} + hf_v2_superportfolio_ex_oct10.png", flush=True)


if __name__ == "__main__":
    main()
