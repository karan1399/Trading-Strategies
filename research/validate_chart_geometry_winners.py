#!/usr/bin/env python3
"""
Stage 2 Institutional Validation & Portfolio Integration (V6 + Chart Geometry L7)
on Strict BF32 using Exact Cached Data, TIER_REAL Slippage, 8H Funding,
4H MTM Simulation, DSR (M=250), Hansen SPA, and BrightFunded 2-Step Monte Carlo.
"""
import json, math, pickle, sys
from pathlib import Path
import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "research") not in sys.path:
    sys.path.insert(0, str(REPO / "research"))

from research.bf39_quant_equity_study import OCT10_END, OCT10_START, filter_bf, metrics_pack, run_advanced_portfolio
from research.bf39_quant_equity_v2 import apply_exit_upgrade, cap_per_bar
from research.explore_chart_geometry_gann_elliott import (
    DIR_4H, OOS_TS, atr14, causal_pivots, posmed_z, sim_trade, spa_pvalue
)
from research.hf_04_ml_sizing_portfolio_bf import TS_IS_END, TS_OOS_START, sim_bf_p1_p2
from research.rea_redteam_and_spotperp_audit import deflated_sharpe

CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
P2_PKL = REPO / "research" / "_hf_02_trades_pool.pkl"
P3_PKL = REPO / "research" / "_hf_03_trades_pool.pkl"
UNI_JSON = REPO / "research" / "brightfunded_delta_universe.json"

MIN_QVOL24 = 15_000_000.0


def apply_c8_dedup(rows, max_c=8):
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df = df.sort_values(["ts_entry", "qvol24", "sym"], ascending=[True, False, True]).reset_index(drop=True)
    open_until, open_syms, taken = [], [], []
    for _, r in df.iterrows():
        t = int(r["ts_entry"])
        keep = [(u, s) for u, s in zip(open_until, open_syms) if u > t]
        open_until = [x[0] for x in keep]
        open_syms = [x[1] for x in keep]
        if r["sym"] in open_syms or len(open_until) >= max_c:
            continue
        open_until.append(int(r["xt"]))
        open_syms.append(r["sym"])
        taken.append(r)
    return pd.DataFrame(taken)


def main():
    uni = json.loads(UNI_JSON.read_text(encoding="utf-8"))
    bf32 = set(uni["bf_crypto_cache"])

    P = pickle.load(CACHE_PKL.open("rb"))
    P2 = pickle.load(P2_PKL.open("rb"))
    P3 = pickle.load(P3_PKL.open("rb"))
    c4, c1, c6, c30 = P["c4"], P["c1"], P["c6"], P["c30"]
    h4_grid = c4["BTC"]["ts"]
    all_days = np.arange(int(h4_grid[0] // 86400), int(h4_grid[-1] // 86400) + 1, dtype=np.int64)
    oct10_d = int(OCT10_START // 86400)
    oos_days = np.arange(int(OOS_TS // 86400), int(h4_grid[-1] // 86400) + 1, dtype=np.int64)

    # 1. Exact V6 Baseline Portfolio
    lanes = {
        "V10_cap2":     cap_per_bar(filter_bf(P3["V10_4H_both_csc"], bf32), 2),
        "V9_6H1H":      filter_bf(P3["V9_6H1H_E233_F3R"], bf32),
        "L6_BF7_CUT24": apply_exit_upgrade(filter_bf(P2["L6_UPG_6x_BF7_e4"], bf32), c1, 3600, 240, tp_r=3.5, early_cut_hours=24, early_cut_mfe=0.25),
        "L4_A33_CH2":   apply_exit_upgrade(filter_bf(P2["L4_A33_S183_base"], bf32), c6, 21600, 80, tp_r=8.0, tr_atr=2.0, tr_at=2.5, floor_r=0.0),
        "L1_4H_CH4":    apply_exit_upgrade(filter_bf(P2["L1_live_4h_mkt030"], bf32), c30, 1800, 192, tp_r=8.0, tr_atr=4.0, tr_at=2.5, floor_r=1.0),
        "L5_6H_CH2":    apply_exit_upgrade(filter_bf(P2["L5_CRY_6H_e4_p2"], bf32), c6, 21600, 80, tp_r=8.0, tr_atr=2.0, tr_at=2.5, floor_r=0.0),
    }
    prio_v6 = ["V9_6H1H", "L6_BF7_CUT24", "L5_6H_CH2", "L4_A33_CH2", "L1_4H_CH4", "V10_cap2"]
    w_v6 = {"V9_6H1H": 0.18, "L6_BF7_CUT24": 0.16, "L5_6H_CH2": 0.18, "L4_A33_CH2": 0.14, "L1_4H_CH4": 0.20, "V10_cap2": 0.14}
    sel_v6, inc4_v6 = run_advanced_portfolio(lanes, prio_v6, w_v6, c4=c4, h4_grid=h4_grid, max_dir=5, max_total_open=12, max_per_bar=2, dedup_sym=False)
    v6_day_s = pd.Series(sel_v6["wr"].to_numpy(float)).groupby(sel_v6["xt"].to_numpy(np.int64) // 86400).sum()
    v6_vec = v6_day_s.reindex(all_days, fill_value=0.0).to_numpy(float)

    # 2. Build causal Geometry candidate pools formatted identically to P2/P3 DataFrames
    geom_pools = {k: [] for k in [
        "HS_RAW_SHORT", "HS_BEAR_SHORT", "HS_FLOW_SHORT", "INV_HS_BULL_LONG",
        "FIB_GP_BEAR", "FIB_SF0618_BEAR", "ABCD_BEAR_SQZ"
    ]}

    for f in sorted(DIR_4H.glob("*.parquet")):
        sym = f.stem
        if sym not in bf32:
            continue
        df = pd.read_parquet(f).sort_values("ts").reset_index(drop=True)
        ts = df["ts"].to_numpy("int64")
        if ts.max() > 1e12: ts = ts // 1000
        op = df["open"].to_numpy(float); hi = df["high"].to_numpy(float); lo = df["low"].to_numpy(float); cl = df["close"].to_numpy(float)
        qv = df["qvol"].to_numpy(float)
        fbp = df["fund_bp"].fillna(0.0).to_numpy(float)
        ll = df["long_liq_usd"].fillna(0.0).to_numpy(float)
        ls = df["short_liq_usd"].fillna(0.0).to_numpy(float)
        oi = df["oi_usd"].ffill().fillna(0.0).to_numpy(float)
        prem = df["prem_close_bp"].fillna(0.0).to_numpy(float) if "prem_close_bp" in df else np.zeros(len(df))
        n = len(df)
        if n < 300: continue

        e233 = pd.Series(cl).ewm(span=233, adjust=False).mean().to_numpy(float)
        a14 = atr14(hi, lo, cl)
        lzl = posmed_z(ll, 36, 6); lzs = posmed_z(ls, 36, 6)
        oi24 = pd.Series(oi).pct_change(6).fillna(0.0).to_numpy(float)
        qv24 = pd.Series(qv).rolling(6).sum().fillna(0.0).to_numpy(float)
        piv_hi, piv_lo = causal_pivots(hi, lo, k=3)
        hi_pivs, lo_pivs = [], []
        busy = {}

        def add_row(tag, side, i_sig, ep, sl_px, tp_r=2.5):
            if i_sig <= busy.get(tag, -1) or qv24[i_sig] < MIN_QVOL24:
                return
            qval = float(qv24[i_sig])
            fee_bp = 12.0 if qval >= 50e6 else 20.0
            sl_slip = 0.08 if qval >= 50e6 else 0.12
            r_b = sim_trade(op, hi, lo, cl, ts, fbp, i_sig, side, ep, sl_px, tp_r, 42, cost_bp=fee_bp, slip_sl_r=sl_slip)
            r_s = sim_trade(op, hi, lo, cl, ts, fbp, i_sig, side, ep, sl_px, tp_r, 42, cost_bp=fee_bp + 10.0, slip_sl_r=sl_slip + 0.15)
            r10 = sim_trade(op, hi, lo, cl, ts, fbp, i_sig, side, ep, sl_px, tp_r, 42, cost_bp=10.0, slip_sl_r=0.0)
            if r_b is None or r_s is None or r10 is None:
                return
            ex_i = r_b[1]
            busy[tag] = ex_i
            geom_pools[tag].append({
                "sym": sym, "side": side,
                "ts_entry": int(ts[i_sig]), "xt": int(ts[ex_i]),
                "entry_px": float(ep), "sl_px": float(sl_px), "atr": float(a14[i_sig]),
                "atr_pct": float(a14[i_sig] / max(1e-9, ep) * 100.0),
                "qvol24": qval, "r10": float(r10[0]), "r_real": float(r_b[0]), "r_stress": float(r_s[0]),
                "mkt_imb": 0.0,
            })

        for i in range(6, n - 45):
            p = i - 3
            if piv_hi[p]: hi_pivs.append((p, hi[p]))
            if piv_lo[p]: lo_pivs.append((p, lo[p]))
            if i < 245 or np.isnan(a14[i]) or a14[i] <= 0: continue
            if len(hi_pivs) < 3 or len(lo_pivs) < 3: continue

            ph1, ph1_v = hi_pivs[-1]; ph2, ph2_v = hi_pivs[-2]; ph3, ph3_v = hi_pivs[-3]
            pl1, pl1_v = lo_pivs[-1]; pl2, pl2_v = lo_pivs[-2]; pl3, pl3_v = lo_pivs[-3]
            slp = e233[i] - e233[i - 5]
            bear = (cl[i] < e233[i]) and (slp < 0)
            bull = (cl[i] > e233[i]) and (slp > 0)
            zs = np.nanmax(lzs[max(0, i-2):i+1]) if np.any(np.isfinite(lzs[max(0, i-2):i+1])) else -9.0
            zl = np.nanmax(lzl[max(0, i-2):i+1]) if np.any(np.isfinite(lzl[max(0, i-2):i+1])) else -9.0

            if ph3 < ph2 < ph1 and pl2 < pl1 and (ph2 - ph3) >= 4 and (ph1 - ph2) >= 4 and ph2_v > ph3_v * 1.008 and ph2_v > ph1_v * 1.008 and (i - ph1) <= 24:
                nk_slope = (pl1_v - pl2_v) / max(1, pl1 - pl2)
                if cl[i] < (pl1_v + nk_slope * (i - pl1)) and cl[i - 1] >= (pl1_v + nk_slope * (i - 1 - pl1)):
                    sl_hs = max(ph1_v, cl[i] + 2.5 * a14[i])
                    add_row("HS_RAW_SHORT", "short", i, cl[i], sl_hs, tp_r=2.5)
                    if bear:
                        add_row("HS_BEAR_SHORT", "short", i, cl[i], sl_hs, tp_r=2.5)
                        if oi24[i] < 0 or zl >= 1.0 or zs >= 1.0:
                            add_row("HS_FLOW_SHORT", "short", i, cl[i], sl_hs, tp_r=2.5)

            if pl3 < pl2 < pl1 and ph2 < ph1 and (pl2 - pl3) >= 4 and (pl1 - pl2) >= 4 and pl2_v < pl3_v * 0.992 and pl2_v < pl1_v * 0.992 and (i - pl1) <= 24:
                if bull and prem[i] >= -2.0:
                    nk_slope = (ph1_v - ph2_v) / max(1, ph1 - ph2)
                    if cl[i] > (ph1_v + nk_slope * (i - ph1)) and cl[i - 1] <= (ph1_v + nk_slope * (i - 1 - ph1)):
                        add_row("INV_HS_BULL_LONG", "long", i, cl[i], min(pl1_v, cl[i] - 2.5 * a14[i]), tp_r=2.5)

            if ph1 < pl1 and (ph1_v - pl1_v) >= 3.0 * a14[i] and (i - pl1) <= 36 and bear:
                swing = ph1_v - pl1_v
                gp_lo = pl1_v + 0.618 * swing; gp_hi = pl1_v + 0.786 * swing
                if hi[i] >= gp_lo and cl[i] <= gp_hi * 1.005 and cl[i] < cl[i - 1]:
                    add_row("FIB_GP_BEAR", "short", i, cl[i], gp_hi + 1.5 * a14[i], tp_r=2.5)

            if ph2 < pl1 and (pl1 - ph2) >= 6 and (i - pl1) <= 45 and bear:
                dp = ph2_v - pl1_v
                if dp >= 3.0 * a14[i]:
                    ray = pl1_v + 0.618 * (dp / float(pl1 - ph2)) * (i - pl1)
                    if hi[i] >= ray * 0.996 and cl[i] < ray and cl[i] < op[i]:
                        add_row("FIB_SF0618_BEAR", "short", i, cl[i], cl[i] + 3.0 * a14[i], tp_r=2.5)

            if pl2 < ph1 < pl1 and pl1_v > pl2_v and (i - pl1) <= 24 and zs >= 1.25:
                ab = ph1_v - pl2_v
                d1 = pl1_v + ab; d2 = pl1_v + 1.272 * ab
                if ab >= 2.0 * a14[i] and hi[i] >= d1 * 0.996 and hi[i] <= d2 * 1.015 and cl[i] < op[i]:
                    add_row("ABCD_BEAR_SQZ", "short", i, cl[i], d2 + 1.5 * a14[i], tp_r=2.5)

    print("\n=== PART A: STANDALONE C8 GEOMETRY EDGE & CORRELATION VS V6 (TIER_REAL, M=250) ===")
    print(f"{'NAME':18s} | {'N':>3s} | {'WR%':>5s} | {'PF':>4s} | {'stPF':>4s} | {'TotR':>6s} | {'exO10':>6s} | {'OOS_N':>5s} | {'OOS_R':>6s} | {'OOS_PF':>6s} | {'Sh':>4s} | {'ShOOS':>5s} | {'DSR%':>4s} | {'SPA_O':>5s} | {'Q+':>3s} | {'r_V6':>5s}")
    print("-" * 124)

    geom_dfs = {}
    for tag, rows in geom_pools.items():
        cdf = apply_c8_dedup(rows, max_c=8)
        geom_dfs[tag] = pd.DataFrame(rows) if rows else pd.DataFrame()
        if cdf.empty:
            print(f"{tag:18s} |   0")
            continue
        rb = cdf["r_real"].to_numpy(float)
        rs = cdf["r_stress"].to_numpy(float)
        days = cdf["xt"].to_numpy(np.int64) // 86400
        ex_o10 = cdf[days != oct10_d]["r_real"].sum()
        co = cdf[cdf["ts_entry"] >= OOS_TS]
        ro = co["r_real"].to_numpy(float)
        wb = rb[rb > 0].sum(); lb = abs(rb[rb <= 0].sum()) + 1e-9
        ws = rs[rs > 0].sum(); ls = abs(rs[rs <= 0].sum()) + 1e-9
        wo = ro[ro > 0].sum(); lo_s = abs(ro[ro <= 0].sum()) + 1e-9

        ds = pd.Series(rb).groupby(days).sum()
        d_vec = ds.reindex(all_days, fill_value=0.0).to_numpy(float)
        do_vec = ds.reindex(oos_days, fill_value=0.0).to_numpy(float)
        sh = (d_vec.mean() / max(1e-9, d_vec.std(ddof=1))) * math.sqrt(365) if d_vec.std() > 0 else 0.0
        sh_oos = (do_vec.mean() / max(1e-9, do_vec.std(ddof=1))) * math.sqrt(365) if do_vec.std() > 0 else 0.0
        dsr_v = deflated_sharpe(d_vec, m_trials=250)[0] * 100.0
        spa_o = spa_pvalue(do_vec)
        qtr_s = pd.Series(rb).groupby(pd.to_datetime(cdf["ts_entry"], unit="s", utc=True).dt.tz_localize(None).dt.to_period("Q")).sum()
        q_pos = int((qtr_s > 0).sum()); q_tot = int(len(qtr_s))
        corr = float(np.corrcoef(d_vec, v6_vec)[0, 1]) if (d_vec.std() > 0 and v6_vec.std() > 0) else 0.0
        print(f"{tag:18s} | {len(cdf):3d} | {100*(rb>0).mean():5.1f} | {wb/lb:4.2f} | {ws/ls:4.2f} | {rb.sum():+6.1f} | {ex_o10:+6.1f} | {len(co):5d} | {ro.sum():+6.1f} | {wo/lo_s:6.2f} | {sh:4.2f} | {sh_oos:5.2f} | {dsr_v:4.0f} | {spa_o:5.3f} | {q_pos}/{q_tot} | {corr:+5.2f}")

    # 3. Part B: Portfolio Integration (V6 Baseline vs V6 + Geometry L7 under True 4H MTM)
    print("\n=== PART B: V6 BASELINE VS V6 + GEOMETRY L7 PORTFOLIO INTEGRATION (TRUE 4H MTM) ===")
    print(f"{'Portfolio':24s} | {'N':>3s} {'PF':>4s} {'stPF':>4s} {'Tot':>5s} {'exO10':>5s} {'OOS':>5s} {'Sh_ex':>5s} {'OO_Sh':>5s} {'MDD_M':>5s} {'WrstD':>5s} {'DSR%':>4s} {'SPAo':>5s} | {'BF@2.5% P1/P2/BrS'}")
    print("-" * 124)

    tests = [("V6_BASELINE", None, 0.0)]
    for tag in ["HS_BEAR_SHORT", "HS_RAW_SHORT", "FIB_GP_BEAR", "FIB_SF0618_BEAR", "ABCD_BEAR_SQZ", "HS_FLOW_SHORT"]:
        if not geom_dfs[tag].empty:
            tests.append((f"V6+{tag[:12]}", tag, 0.14))

    for name, extra_tag, ew in tests:
        lmap = dict(lanes)
        if extra_tag:
            lmap[extra_tag] = geom_dfs[extra_tag]
            prio = ["V9_6H1H", "L6_BF7_CUT24", "L5_6H_CH2", extra_tag, "L4_A33_CH2", "L1_4H_CH4", "V10_cap2"]
            scale = 1.0 - ew
            wt = {k: v * scale for k, v in w_v6.items()}
            wt[extra_tag] = ew
        else:
            prio = prio_v6
            wt = w_v6
        sel, inc4 = run_advanced_portfolio(lmap, prio, wt, c4=c4, h4_grid=h4_grid, max_dir=5, max_total_open=12, max_per_bar=2, dedup_sym=False)
        pk = metrics_pack(name, sel, inc4, all_days, skip_mc=True)
        bf = sim_bf_p1_p2(inc4, unit_pct=0.025, dd_throttle=-0.03, n_mc=4000)
        print(f"{name:24s} | {pk['n']:3d} {pk['pf']:4.2f} {pk['st_pf']:4.2f} {pk['tot_wR']:+5.1f} {pk['exO10_wR']:+5.1f} {pk['oos_wR']:+5.1f} {pk['sh_ex']:5.2f} {pk['oos_sh']:+5.2f} {pk['mdd_mtm_wR']:+5.2f} {pk['worst_day_wR']:+5.2f} {pk['dsr_ex_pct']:4.0f} {pk['spa_oos']:5.3f} | {bf['p1_pass_pct']:4.1f}%/{bf['p2_pass_pct']:4.1f}%/BrS={bf['br_stat_pct']:.2f}%")


if __name__ == "__main__":
    main()
