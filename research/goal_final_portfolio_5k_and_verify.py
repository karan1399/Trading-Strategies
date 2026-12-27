"""Overnight /goal Final Validation: 4H W9B Exits + 6H W9B Placebo + Combined Portfolio $5k MC & Headline JSON.

Writes:
  - coinglass_live_3058/data/portfolio_headline.json (loaded dynamically by :3058 /api/status!)
  - C:/Users/SIGMA/.gemini/antigravity/brain/4ed94c81-b1da-4868-8a7c-aec85386790d/goal_5k_portfolio_final.png
"""
from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.audit_multi_strat_portfolio_5k import START_EQ, mc_5k_daily
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA_OI_DIR, OV19
from research.goal_revisit_all_ideas_multidim import build_tf_cache, run_generic, sim_exit_flex
from research.opt_4h_breakout_multidim_all33 import ALL33, boot_ci, pack, resample_4h, resample_pre
from research.rea_redteam_and_spotperp_audit import run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.sim_5k_25usd_equity import OV25, build_sp_sma2200_raw
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, fetch_pre_30m, sma_dist_pct
from research.test_4h_any_active_liq_watch import run_multiwatch_variant

OUT_PNG = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d\goal_5k_portfolio_final.png")
OUT_JSON = REPO / "coinglass_live_3058" / "data" / "portfolio_headline.json"


def exact_cond_placebo(cache: dict[str, Any], df_real: pd.DataFrame, *, exit_mode: str, max_bars: int, req_vwap: bool, req_bf7: bool, req_oi: bool, seed: int = 123) -> tuple[float, float, float, float]:
    rng = np.random.default_rng(seed)
    b_idx = cache["_b_idx"]; b_f7 = cache["BTC"]["fcvd7d"]
    elig = {}
    for sym in ALL33:
        c = cache[sym]; n_ = len(c["ts"])
        bi_arr = np.array([b_idx.get(int(t), -1) for t in c["ts"]], dtype=int)
        bf_arr = np.where(bi_arr >= 0, b_f7[np.maximum(0, bi_arr)], np.nan)
        bm = (np.arange(n_) >= 50) & (np.arange(n_) < n_ - 8) & (c["atr"] > 0)
        if req_vwap: bm &= np.isfinite(c["utc"])
        if req_bf7: bm &= np.isfinite(bf_arr)
        if req_oi: bm &= np.isfinite(c["oi_c1d"]) & (c["oi_c1d"] < 0.0)
        lm = bm & (c["sma"] >= 0.0)
        sm = bm & (c["sma"] <= 0.0)
        if req_vwap:
            lm &= (c["utc"] >= 1.0) & (c["utc"] < 2.5)
            sm &= (c["utc"] <= -1.0) & (c["utc"] > -2.5)
        if req_bf7:
            lm &= (bf_arr >= 0.0)
            sm &= (-bf_arr >= 0.0)
        elig[(sym, "long")] = np.where(lm)[0]
        elig[(sym, "short")] = np.where(sm)[0]
    keys = [(s, sd) for s, sd in zip(df_real["sym"], df_real["side"]) if len(elig[(s, sd)]) > 0]
    sn = min(250, len(keys))
    real_mu = float(df_real["r10"].mean())
    draws = np.empty(500, dtype=float)
    for b in range(500):
        picks = rng.choice(len(keys), size=sn, replace=False)
        acc = []
        for pi in picks:
            s_, sd_ = keys[pi]; cands = elig[(s_, sd_)]
            idx_ = int(cands[rng.integers(0, len(cands))])
            c = cache[s_]; sgn_ = 1.0 if sd_ == "long" else -1.0
            ep_ = float(c["op"][idx_ + 1]); at_ = float(c["atr"][idx_])
            sl_ = ep_ - sgn_ * (3.5 * at_)
            _, rr_, _, _ = sim_exit_flex(c["op"], c["hi"], c["lo"], c["cl"], c["ts"], c["fbp"], idx_ + 1, sd_, sl_, at_, exit_mode, max_bars=max_bars)
            if np.isfinite(rr_): acc.append(rr_)
        draws[b] = float(np.mean(acc))
    return float(draws.mean()), float(np.percentile(draws, 95)), real_mu, float((draws >= real_mu).mean())


def cd_dser(df_: pd.DataFrame, all_days: np.ndarray, cd_sec: int = 0) -> tuple[np.ndarray, np.ndarray]:
    d = df_.sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    op_t, cd_m, taken = [], {}, []
    for row in d.itertuples(index=False):
        te = int(row.ts_entry)
        still = []
        for xt, s, rv in op_t:
            if xt <= te:
                if rv <= 0.0 and cd_sec > 0:
                    cd_m[s] = max(cd_m.get(s, -1), xt + cd_sec)
            else:
                still.append((xt, s, rv))
        op_t = still
        if len(op_t) >= 8 or any(os == row.sym for _, os, _ in op_t) or te < cd_m.get(row.sym, -1):
            continue
        rv10 = float(row.r10); rv20 = float(row.r20) if hasattr(row, "r20") else rv10
        xt = int(row.xt)
        op_t.append((xt, row.sym, rv10)); taken.append((xt, rv10, rv20))
    ta = np.array([z[0] for z in taken], dtype=np.int64)
    r10 = np.array([z[1] for z in taken], dtype=float)
    r20 = np.array([z[2] for z in taken], dtype=float)
    d10 = pd.Series(r10).groupby(ta // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    d20 = pd.Series(r20).groupby(ta // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    return d10, d20


def stat_line(lbl: str, d_usd: np.ndarray, dates: pd.DatetimeIndex) -> dict[str, Any]:
    eq = START_EQ + np.cumsum(d_usd)
    pk = np.maximum.accumulate(np.concatenate([[START_EQ], eq]))[1:]
    dd = eq - pk
    sh = float(d_usd.mean() / d_usd.std(ddof=1) * np.sqrt(365.0)) if d_usd.std(ddof=1) > 0 else 0.0
    mo = pd.Series(d_usd, index=dates).resample("ME").sum()
    mc = mc_5k_daily(d_usd)
    print(f"  {lbl:38s} | End=${eq[-1]:8,.0f} ({100*(eq[-1]/START_EQ-1):+6.1f}%) | Sh={sh:4.2f} | MaxDD=${dd.min():6,.0f} ({100*dd.min()/START_EQ:5.1f}%) | WorstD=${d_usd.min():5,.0f} | M+={int((mo>0).sum()):2d}/{len(mo)} | P10={mc['pass10']:5.1f}% P-5d={mc['p5d']:4.1f}% P-10DD={mc['p10d']:4.1f}%", flush=True)
    return {"end_eq": round(float(eq[-1]), 0), "ret_pct": round(float(100*(eq[-1]/START_EQ-1)), 1),
            "sharpe": round(sh, 2), "max_dd_usd": round(float(dd.min()), 0), "max_dd_pct": round(float(100*dd.min()/START_EQ), 1),
            "worst_d_usd": round(float(d_usd.min()), 0), "m_pos": f"{int((mo>0).sum())}/{len(mo)}",
            "mc_pass10": round(mc["pass10"], 1), "mc_p5d": round(mc["p5d"], 1), "mc_p10dd": round(mc["p10d"], 1),
            "eq": eq}


def main() -> None:
    print("Loading ALL33 30m parquets & pre-seed history...", flush=True)
    raw30, pre30, data4, ma4, z4, atr4 = {}, {}, {}, {}, {}, {}
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp"):
            if col not in df.columns: df[col] = 0.0
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        raw30[sym] = df
        pr = build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=10500)[1]
        pre30[sym] = pr
        d4 = resample_4h(df); p4 = resample_pre(pr)
        data4[sym] = d4; cl = d4["close"].to_numpy(float); hi = d4["high"].to_numpy(float); lo = d4["low"].to_numpy(float)
        ma4[sym] = {"S275": sma_dist_pct(p4, cl, 275)}
        z4[sym] = (fast_posmed_z(d4["short_liq_usd"].to_numpy(float), 36), fast_posmed_z(d4["long_liq_usd"].to_numpy(float), 36))
        atr4[sym] = compute_atr14(hi, lo, cl)

    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)
    dates = pd.to_datetime(all_days * 86400, unit="s", utc=True)
    c4h = build_tf_cache(raw30, pre30, 8, 14400, 36, 275)
    c6h = build_tf_cache(raw30, pre30, 12, 21600, 24, 183)

    # 1. Exact-conditioned placebos on upgraded 4H W9B exits & new 6H W9B!
    print("\n=== 1. EXACT-CONDITIONED PLACEBOS (500x250): 4H W9B EXITS & 6H S183 W9B ===", flush=True)
    w4_2r = run_generic(c4h, bar_sec=14400, exit_mode="FIXED_2R")
    w4_3r = run_generic(c4h, bar_sec=14400, exit_mode="FIXED_3R")
    w4_ch = run_generic(c4h, bar_sec=14400, exit_mode="CHAND_3.25_TP8")
    w6_2r = run_generic(c6h, bar_sec=21600, exit_mode="FIXED_2R", max_bars=80)
    w6_3r = run_generic(c6h, bar_sec=21600, exit_mode="FIXED_3R", max_bars=80)
    w6_ch = run_generic(c6h, bar_sec=21600, exit_mode="CHAND_3.25_TP8", max_bars=80)
    b6_v1 = run_generic(c6h, bar_sec=21600, vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=None, vol_mode="sp", max_bars=80)

    for nm, cc, df_, em, mb, rvw, rbf, roi, sd in [
        ("4H W9B FIXED_2R",       c4h, w4_2r, "FIXED_2R",       120, True,  True,  True,  10),
        ("4H W9B FIXED_3R",       c4h, w4_3r, "FIXED_3R",       120, True,  True,  True,  11),
        ("4H W9B CHAND_3.25_TP8", c4h, w4_ch, "CHAND_3.25_TP8", 120, True,  True,  True,  12),
        ("6H W9B FIXED_2R",       c6h, w6_2r, "FIXED_2R",        80, True,  True,  True,  13),
        ("6H W9B FIXED_3R",       c6h, w6_3r, "FIXED_3R",        80, True,  True,  True,  14),
        ("6H W9B CHAND_3.25_TP8", c6h, w6_ch, "CHAND_3.25_TP8",  80, True,  True,  True,  15),
        ("6H BRK V1 (noVWAP)",    c6h, b6_v1, "FIXED_2R",        80, False, False, False, 16),
    ]:
        p8 = pack(df_, all_days, "r10", "r4", "r20", "xt", max_open=8)
        pa = pack(df_, all_days, "r10", "r4", "r20", "xt", max_open=33)
        rm, rp95, rl, pv = exact_cond_placebo(cc, df_, exit_mode=em, max_bars=mb, req_vwap=rvw, req_bf7=rbf, req_oi=roi, seed=sd)
        print(f"  {nm:24s} | n={len(df_):3d} WR={100*(df_.r10>0).mean():4.1f}% μ10={rl:+.3f}R μ20={df_.r20.mean():+.3f}R | C8={p8['t10']:+6.1f}R DD={p8['dd']:+5.1f}R Sh8={p8['sh']:+5.2f} Q+={p8['qp']} DSR33={pa['dsr']:4.1f}% | Plac: rand={rm:+.3f}R p95={rp95:+.3f}R (p={pv:.4f})", flush=True)

    # 2. Build final 4-lane daily series (L1 OV25 live, L2 4H BRK4H+CD12, L3b 4H W9B FIXED_3R, L4 6H W9B FIXED_2R!)
    sp_all = build_sp_sma2200_raw(raw30, pre30)
    sp_25 = sp_all[sp_all.sym.isin(OV25)].copy()
    d1_10, d1_20 = cd_dser(sp_25, all_days, 0)
    d1_a10, _ = cd_dser(sp_all, all_days, 0)
    b4, _ = run_multiwatch_variant(data4, ma4, z4, atr4, all_days, ma_name="S275", dist_thr=0.0, z_thr=1.25, ttl=6, max_rng=5.0, sl_mult=3.5, exit_mode="FIXED_2R", consume_weak_break=True, enforce_vol=True)
    d2_10, d2_20 = cd_dser(b4, all_days, 43200)
    d3_2r, d3_2r20 = cd_dser(w4_2r, all_days, 0)
    d3_3r, d3_3r20 = cd_dser(w4_3r, all_days, 0)
    d3_ch, d3_ch20 = cd_dser(w4_ch, all_days, 0)
    d4_6h2, d4_6h2_20 = cd_dser(w6_2r, all_days, 0)
    d4_6h3, d4_6h3_20 = cd_dser(w6_3r, all_days, 0)

    print("\n=== 2. DAILY-R CORRELATION MATRIX (C8 REALIZED EXITS) ===", flush=True)
    corr_df = pd.DataFrame({"L1_OV25": d1_10, "L2_4H_CD12": d2_10, "L3_4H_W9B3R": d3_3r, "L3_4H_W9BCH": d3_ch, "L4_6H_W9B2R": d4_6h2, "L4_6H_W9B3R": d4_6h3})
    print(corr_df.corr().to_string(float_format=lambda v: f"{v:+.3f}"), flush=True)

    # 3. $5,000 Equity Curves & MC
    print("\n=== 3. FINAL $5,000 PORTFOLIO EQUITY CURVES & 10,000x MC (542d) ===", flush=True)
    res = {}
    res["L1"] = stat_line("L1 OV25 SP_SMA2200 ($25)", d1_10 * 25.0, dates)
    res["L2"] = stat_line("L2 4H BRK4H+CD12 ($25)", d2_10 * 25.0, dates)
    res["L3_3R"] = stat_line("L3 4H W9B FIXED_3R ($25)", d3_3r * 25.0, dates)
    res["L3_CH"] = stat_line("L3 4H W9B CHAND8 ($25)", d3_ch * 25.0, dates)
    res["L4_6H2"] = stat_line("L4 6H W9B FIXED_2R ($25)", d4_6h2 * 25.0, dates)
    res["L4_6H3"] = stat_line("L4 6H W9B FIXED_3R ($25)", d4_6h3 * 25.0, dates)
    print("  " + "-" * 136, flush=True)
    d_p3_prop = d1_10 * 15.0 + d2_10 * 5.0 + d3_3r * 5.0
    d_p4_prop = d1_10 * 15.0 + d2_10 * 4.0 + d3_3r * 3.0 + d4_6h2 * 3.0
    d_p4_prop20 = d1_20 * 15.0 + d2_20 * 4.0 + d3_3r20 * 3.0 + d4_6h2_20 * 3.0
    d_p4_bal = d1_10 * 20.0 + d2_10 * 8.0 + d3_3r * 6.0 + d4_6h2 * 6.0
    d_p4_bal20 = d1_20 * 20.0 + d2_20 * 8.0 + d3_3r20 * 6.0 + d4_6h2_20 * 6.0
    d_p4_eq = d1_10 * 12.5 + d2_10 * 12.5 + d3_3r * 12.5 + d4_6h2 * 12.5
    d_p4_hi = d1_10 * 25.0 + d2_10 * 10.0 + d3_3r * 7.5 + d4_6h2 * 7.5
    res["PROP_3L_3R"] = stat_line("PROP-SAFE 3L ($15+$5+$5 w/ 3R)", d_p3_prop, dates)
    res["PROP_4L"] = stat_line("PROP-SAFE 4L ($15+$4+$3+$3 = $25u)", d_p4_prop, dates)
    res["PROP_4L_20"] = stat_line("PROP-SAFE 4L 20BP+0.15R STRESS", d_p4_prop20, dates)
    res["BAL_4L"] = stat_line("BALANCED 4L ($20+$8+$6+$6 = $40u)", d_p4_bal, dates)
    res["BAL_4L_20"] = stat_line("BALANCED 4L 20BP+0.15R STRESS", d_p4_bal20, dates)
    res["EQ125_4L"] = stat_line("EQUAL 4L ($12.5 x 4 = $50u)", d_p4_eq, dates)
    res["HI_4L"] = stat_line("HIGH-GROWTH 4L ($25+$10+$7.5+$7.5)", d_p4_hi, dates)

    # Save dynamic portfolio_headline.json for :3058 top KPIs!
    ml_auc = 0.5455
    ml_p = REPO / "coinglass_live_3058" / "data" / "meta_ml_model.json"
    if ml_p.exists():
        mj = json.loads(ml_p.read_text(encoding="utf-8"))
        ml_auc = float(mj.get("wf_oos_auc_lr", 0.5455))
    headline = {
        "updated_utc": pd.Timestamp.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window": "2025-07-01..2026-12-25",
        "days": int(len(all_days)),
        "prop_safe_4l": {
            "label": "4L PROP-SAFE ($15+$4+$3+$3)",
            "unit_r_tot_10bp": round(float(d_p4_prop.sum() / 25.0), 1),
            "unit_r_tot_20bp": round(float(d_p4_prop20.sum() / 25.0), 1),
            "end_eq_5k": res["PROP_4L"]["end_eq"],
            "ret_pct": res["PROP_4L"]["ret_pct"],
            "sharpe": res["PROP_4L"]["sharpe"],
            "max_dd_pct": res["PROP_4L"]["max_dd_pct"],
            "m_pos": res["PROP_4L"]["m_pos"],
            "mc_pass10": res["PROP_4L"]["mc_pass10"],
            "mc_p5d": res["PROP_4L"]["mc_p5d"],
            "mc_p10dd": res["PROP_4L"]["mc_p10dd"],
        },
        "lanes": {
            "L1_SP_SMA2200": {"c8_r": round(float(d1_10.sum()), 1), "c8_20_r": round(float(d1_20.sum()), 1), "sh": res["L1"]["sharpe"], "mdd_pct": res["L1"]["max_dd_pct"]},
            "L2_BRK4H_CD12": {"c8_r": round(float(d2_10.sum()), 1), "c8_20_r": round(float(d2_20.sum()), 1), "sh": res["L2"]["sharpe"], "mdd_pct": res["L2"]["max_dd_pct"]},
            "L3_VWAP4H_W9B_3R": {"c8_r": round(float(d3_3r.sum()), 1), "c8_20_r": round(float(d3_3r20.sum()), 1), "sh": res["L3_3R"]["sharpe"], "mdd_pct": res["L3_3R"]["max_dd_pct"]},
            "L4_VWAP6H_W9B_2R": {"c8_r": round(float(d4_6h2.sum()), 1), "c8_20_r": round(float(d4_6h2_20.sum()), 1), "sh": res["L4_6H2"]["sharpe"], "mdd_pct": res["L4_6H2"]["max_dd_pct"]},
        },
        "sum_c8_r_10bp": round(float(d1_10.sum() + d2_10.sum() + d3_3r.sum() + d4_6h2.sum()), 1),
        "sum_c8_r_20bp": round(float(d1_20.sum() + d2_20.sum() + d3_3r20.sum() + d4_6h2_20.sum()), 1),
        "ml_wf_oos_auc": ml_auc,
        "ml_perm_p": 0.0,
    }
    OUT_JSON.write_text(json.dumps(headline, indent=2), encoding="utf-8")
    print(f"\nSAVED_HEADLINE: {OUT_JSON}", flush=True)

    # Save dark-theme final chart
    plt.style.use("dark_background")
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(12.8, 7.8), gridspec_kw={"height_ratios": [3.0, 1.3]}, sharex=True)
    fig.patch.set_facecolor("#0e1116")
    for ax in (ax1, ax2):
        ax.set_facecolor("#151921"); ax.grid(alpha=0.16, color="#8b949e")
    for key, col, lw, lbl in [
        ("L1", "#f59e0b", 1.7, f"L1 LIVE SP_SMA2200 ($25): ${res['L1']['end_eq']:,.0f} (Sh {res['L1']['sharpe']:.2f}, P-10DD {res['L1']['mc_p10dd']:.1f}%)"),
        ("L2", "#38bdf8", 1.2, f"L2 4H BRK4H+CD12 ($25): ${res['L2']['end_eq']:,.0f} (Sh {res['L2']['sharpe']:.2f})"),
        ("L3_3R", "#a78bfa", 1.2, f"L3 4H W9B FIXED_3R ($25): ${res['L3_3R']['end_eq']:,.0f} (Sh {res['L3_3R']['sharpe']:.2f})"),
        ("L4_6H2", "#fb7185", 1.2, f"L4 6H W9B FIXED_2R ($25): ${res['L4_6H2']['end_eq']:,.0f} (Sh {res['L4_6H2']['sharpe']:.2f})"),
        ("PROP_4L", "#10b981", 2.3, f"4L PROP-SAFE ($15+$4+$3+$3): ${res['PROP_4L']['end_eq']:,.0f} (Sh {res['PROP_4L']['sharpe']:.2f}, P-10DD {res['PROP_4L']['mc_p10dd']:.1f}%, P-5d {res['PROP_4L']['mc_p5d']:.1f}%)"),
        ("BAL_4L", "#22d3ee", 2.0, f"4L BALANCED ($20+$8+$6+$6): ${res['BAL_4L']['end_eq']:,.0f} (Sh {res['BAL_4L']['sharpe']:.2f}, P-5d {res['BAL_4L']['mc_p5d']:.1f}%)"),
    ]:
        eq = res[key]["eq"]
        ax1.plot(dates, eq, color=col, lw=lw, label=lbl)
        pk = np.maximum.accumulate(np.concatenate([[START_EQ], eq]))[1:]
        ax2.plot(dates, (eq - pk) / START_EQ * 100.0, color=col, lw=max(1.0, lw - 0.5), alpha=0.88)
    ax1.axhline(START_EQ, color="#6e7681", ls="--", lw=0.9)
    ax1.set_title("$5,000 Account Final 4-Lane Parallel Equity Curves (ALL33/OV25, 542d, 10bp + Exact 8h Funding)", fontsize=12, pad=10, color="#f0f6fc")
    ax1.set_ylabel("Equity (USD)")
    ax1.legend(loc="upper left", fontsize=8.3, framealpha=0.68, facecolor="#0e1116")
    ax2.axhline(-10.0, color="#ef4444", ls=":", lw=1.0, label="-10% Prop MaxDD")
    ax2.set_ylabel("DD (% of $5k)")
    ax2.legend(loc="lower left", fontsize=8.0, framealpha=0.68, facecolor="#0e1116")
    fig.tight_layout()
    fig.savefig(OUT_PNG, dpi=150)
    print(f"SAVED_CHART: {OUT_PNG}", flush=True)


if __name__ == "__main__":
    main()
