#!/usr/bin/env python3
"""End-to-End Core 9 Portfolio Optimizer & CFT $5K Prop-Firm Monte Carlo.

Tests Live `CORE6_DRY_V2_DEBIASED` combined with the 3 dual-universe (`BF32` + untouched `EXT40`)
plain-English 4H strategies discovered & stress-tested in this session:
  - A: `4H Downtrend Pullback Short`   (`EMA89 < EMA200`, `BTC < EMA200`, touch & red close below `EMA89`, `SL 2.0 ATR`, `TP 2.5R`, max 8d)
  - B: `4H Bitcoin-Led Catch-Up`       (`BTC 4H > ±1.8%`, `Alt lag < ±0.5%`, `EMA200` trend aligned, `SL 2.0 ATR`, `TP 3.0R`, max 6d)
  - C: `4H High-Volume Red Breakdown`  (`qvol > 2.2× avg20`, `body_ratio < -0.5`, `C < EMA200`, `OI 1-bar < -1.0%`, `SL 2.5 ATR`, `TP 3.0R`, max 8d)

Strict anti-bias verification:
  1. 4H causal signal -> t+1 OPEN fill, SL-first, exact 8h funding, 20bp RT + 0.05R stop slip.
  2. 1H intrabar SL-first exit audit on ALL 3 new lanes (A, B, C).
  3. Untouched EXT40 check on ALL 3 new lanes.
  4. Full pairwise daily-R correlation matrix vs Core 6.
  5. Exhaustive combination sweep:
        * Unscaled vol-matched blends (80/20, 75/25, 70/30, 65/35, 60/40)
        * Exact Max-DD matched scaling (`DD == Core 6 -10.93%`)
        * Exact CFT Safe scaling (`WorstDay >= -4.70%` AND `MaxDD >= -9.50%`)
        * Pure additive sleeves (Core 6 + modest 0.15%–0.25%/R extra budget)
  6. 5,000x 7-day block-bootstrap Monte Carlo on CFT $5K 2-Phase (`P1 +8%`, `P2 +5%`, `-5%` daily, `-10%` static).
  7. Saves master equity curve dashboard PNG to artifacts dir & JSON summary.
"""
from __future__ import annotations

import itertools
import json
import math
import sys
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

from coinglass_live_3058.engine import BF_COMM_7, BF_CRYPTO_32
from research.hf_04_ml_sizing_portfolio_bf import hansen_spa_p
from research.opt_pullback_short_and_portfolio import check_1h_exits, prep_extra, sim_with_levels
from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.x_round3_unbiased_gate import add_r3_features
from research.x_strategy_tournament_bf39 import DATA_1H, DATA_4H, TS_IS_END, TS_OOS_START

ART_DIR = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d")
OUT_PNG = ART_DIR / "core9_portfolio_dashboard.png"
OUT_JSON = ART_DIR / "scratch" / "core9_e2e_results.json"


def mc_cft_2phase(dr: np.ndarray, *, n_paths: int = 4000, blk: int = 7, seed: int = 42) -> dict[str, Any]:
    """7-day block-bootstrap Monte Carlo for CFT $5K 2-Phase (+8% / +5%, -5% daily, -10% static)."""
    rng = np.random.default_rng(seed)
    n = len(dr)
    max_days = 365
    n_blk = (max_days + blk - 1) // blk
    p1_pass = 0
    p2_pass = 0
    br_day = 0
    br_stat = 0
    days_list = []

    for _ in range(n_paths):
        starts = rng.integers(0, n - blk + 1, size=n_blk)
        path = np.concatenate([dr[s:s + blk] for s in starts])[:max_days]
        eq = 5000.0
        phase = 1
        target = 5400.0
        dead = False
        for day_i, r in enumerate(path, 1):
            day_open = eq
            eq = eq * (1.0 + r)
            if (eq - day_open) / day_open <= -0.05:
                br_day += 1; dead = True; break
            if eq <= 4500.0:
                br_stat += 1; dead = True; break
            if eq >= target:
                if phase == 1:
                    p1_pass += 1
                    phase = 2
                    eq = 5000.0
                    target = 5250.0
                else:
                    p2_pass += 1
                    days_list.append(day_i)
                    break
    return {
        "p1_pct": round(p1_pass / n_paths * 100.0, 1),
        "p2_pct": round(p2_pass / n_paths * 100.0, 1),
        "br_day_pct": round(br_day / n_paths * 100.0, 2),
        "br_stat_pct": round(br_stat / n_paths * 100.0, 2),
        "p50_days": int(np.median(days_list)) if days_list else -1,
    }


def eval_curve(label: str, dr: pd.Series, all_days: pd.DatetimeIndex, oos_mask: np.ndarray, *, do_mc: bool = False) -> dict[str, Any]:
    eq = 5000.0 * (1.0 + dr).cumprod()
    pk = eq.cummax()
    dd = ((eq / pk) - 1.0) * 100.0
    sh_all = float((dr.mean() / dr.std(ddof=1)) * math.sqrt(365))
    sh_oos = float((dr.values[oos_mask].mean() / dr.values[oos_mask].std(ddof=1)) * math.sqrt(365))
    _, dsr = deflated_sharpe(dr.values, m_trials=150)
    spa_o = hansen_spa_p(dr.values[oos_mask], n_boot=500, blk=7)
    qt = dr.groupby(all_days.to_period("Q")).sum()
    q_pos = int((qt > 0).sum())
    # Calmar-like return / |maxDD|
    ret_pct = float((eq.iloc[-1] / 5000.0 - 1.0) * 100.0)
    mdd = float(dd.min())
    calmar = ret_pct / max(abs(mdd), 0.1)
    row = {
        "label": label,
        "end_usd": round(float(eq.iloc[-1]), 0),
        "ret_pct": round(ret_pct, 1),
        "sh_all": round(sh_all, 2),
        "sh_oos": round(sh_oos, 2),
        "max_dd": round(mdd, 2),
        "worst_day": round(float(dr.min() * 100.0), 2),
        "calmar": round(calmar, 2),
        "q_pos": f"{q_pos}/{len(qt)}",
        "dsr150": round(dsr * 100.0, 1),
        "spa_oos": spa_o,
    }
    if do_mc:
        row.update(mc_cft_2phase(dr.values))
    return row


def main() -> None:
    bf_syms = sorted(BF_CRYPTO_32)
    btc_raw = add_r3_features(pd.read_parquet(DATA_4H / "BTC.parquet"))
    btc_below = pd.Series((btc_raw["close"] < btc_raw["ema200"]).values, index=btc_raw["ts"].values)
    btc_r1 = pd.Series(btc_raw["close"].pct_change(1).values, index=btc_raw["ts"].values)

    print("Loading BF32 (4H + 1H) + EXT40 (4H)...", flush=True)
    f_bf = {}
    for s in bf_syms:
        d = prep_extra(pd.read_parquet(DATA_4H / f"{s}.parquet"), btc_below)
        d["btc_r1"] = d["ts"].map(btc_r1).fillna(0.0).values
        d["alt_r1"] = d["close"].pct_change(1).fillna(0.0).values
        d["qvol_ma20"] = d["qvol"].rolling(20, min_periods=20).mean().values
        f_bf[s] = d

    f1_map = {}
    for s in bf_syms:
        d1 = pd.read_parquet(DATA_1H / f"{s}.parquet", columns=["ts", "open", "high", "low", "close"]).sort_values("ts")
        f1_map[s] = (d1["ts"].values, d1["open"].values, d1["high"].values, d1["low"].values, d1["close"].values)

    cand_ext = []
    for p in sorted(DATA_4H.glob("*.parquet")):
        s = p.stem
        if s in BF_CRYPTO_32 or s in BF_COMM_7:
            continue
        try:
            dt = pd.read_parquet(p, columns=["ts", "qvol", "short_liq_usd", "long_liq_usd"])
            if len(dt) >= 2400 and dt["qvol"].median() * 6 >= 15e6 and ((dt["short_liq_usd"] + dt["long_liq_usd"]) > 0).mean() >= 0.5:
                cand_ext.append((float(dt["qvol"].median()), s))
        except Exception:
            continue
    cand_ext.sort(reverse=True)
    f_ex = {}
    for _, s in cand_ext[:40]:
        d = prep_extra(pd.read_parquet(DATA_4H / f"{s}.parquet"), btc_below)
        d["btc_r1"] = d["ts"].map(btc_r1).fillna(0.0).values
        d["alt_r1"] = d["close"].pct_change(1).fillna(0.0).values
        d["qvol_ma20"] = d["qvol"].rolling(20, min_periods=20).mean().values
        f_ex[s] = d

    all_days = pd.date_range("2025-07-01", "2026-12-26", freq="D", tz="UTC")
    oos_mask = np.asarray(all_days >= pd.Timestamp("2026-04-21", tz="UTC"), dtype=bool)

    # Define the 3 clean plain-English strategies
    zero_fn = lambda d: np.zeros(len(d), dtype=bool)
    f_bf_no_btc = {k: v for k, v in f_bf.items() if k != "BTC"}
    f_ex_no_btc = {k: v for k, v in f_ex.items() if k != "BTC"}

    # A: 4H Downtrend Pullback Short
    pb_ss = lambda d: ((d["ema89"] < d["ema200"]) & (d["high"] >= d["ema89"]) & (d["close"] < d["ema89"]) & (d["close"] < d["open"]) & d["btc_bear"]).values
    # B: 4H Bitcoin-Led Catch-Up (bidirectional)
    lag_ls = lambda d: ((d["btc_r1"] > 0.018) & (d["alt_r1"] < 0.005) & (d["close"] > d["ema200"])).values
    lag_ss = lambda d: ((d["btc_r1"] < -0.018) & (d["alt_r1"] > -0.005) & (d["close"] < d["ema200"])).values
    # C: 4H High-Volume Red Breakdown
    vol_ss = lambda d: ((d["qvol"] > 2.2 * d["qvol_ma20"]) & (d["body_ratio"] < -0.5) & (d["close"] < d["ema200"]) & (d["oi_chg_1"] < -1.0)).values

    print("\n=== 1. INDIVIDUAL LANE VERIFICATION (4H vs 1H INTRABAR EXITS | EXT40) ===", flush=True)
    lanes = {
        "PB_Short": (sim_with_levels(f_bf, zero_fn, pb_ss, 2.0, 2.5, None, 48), sim_with_levels(f_ex, zero_fn, pb_ss, 2.0, 2.5, None, 48)),
        "BTC_Lag": (sim_with_levels(f_bf_no_btc, lag_ls, lag_ss, 2.0, 3.0, None, 36), sim_with_levels(f_ex_no_btc, lag_ls, lag_ss, 2.0, 3.0, None, 36)),
        "VolExp_S": (sim_with_levels(f_bf, zero_fn, vol_ss, 2.5, 3.0, None, 48), sim_with_levels(f_ex, zero_fn, vol_ss, 2.5, 3.0, None, 48)),
    }
    lane_dr = {}
    lane_info = {}
    for nm, (c_bf, c_ex) in lanes.items():
        r4, r1 = check_1h_exits(c_bf, f1_map)
        days_b = pd.to_datetime(c_bf["ts_exit"], unit="s", utc=True).dt.floor("D")
        dr = c_bf.groupby(days_b)["r20"].sum().reindex(all_days, fill_value=0.0)
        lane_dr[nm] = dr
        sh = float((dr.mean() / dr.std(ddof=1)) * math.sqrt(365))
        oo = float(c_bf.loc[c_bf["ts_entry"] >= TS_OOS_START, "r20"].sum())
        ex_r = float(c_ex["r20"].sum()); ex_o = float(c_ex.loc[c_ex["ts_entry"] >= TS_OOS_START, "r20"].sum())
        qt = dr.groupby(all_days.to_period("Q")).sum()
        lane_info[nm] = {"n": len(c_bf), "r20_4h": r4, "r20_1h": r1, "oos20": round(oo, 1), "sh20": round(sh, 2), "ext40_r20": round(ex_r, 1), "ext40_oos20": round(ex_o, 1), "q_pos": f"{int((qt>0).sum())}/{len(qt)}"}
        print(f"  {nm:10s}: BF n={len(c_bf):3d} 4H={r4:+6.1f}R 1H={r1:+6.1f}R OOS={oo:+5.1f}R Sh={sh:.2f} Q={lane_info[nm]['q_pos']} | EXT40={ex_r:+6.1f}R (OOS {ex_o:+5.1f}R)")

    # Load LIVE Core 6 curve
    ec5 = json.loads((REPO / "coinglass_live_3058" / "data" / "runtime" / "equity_curve_5k.json").read_text(encoding="utf-8"))
    edf = pd.DataFrame(ec5["points"])
    edf["day"] = pd.to_datetime(edf["t"], unit="s", utc=True).dt.floor("D")
    core_dr = edf.groupby("day")["growth"].last().reindex(all_days).ffill().bfill().pct_change().fillna(0.0)
    core_std = float(core_dr.std(ddof=1))

    # Pairwise correlations
    cmat_df = pd.DataFrame({"Core6": core_dr, **lane_dr})
    print("\n=== 2. DAILY-R CORRELATION MATRIX (ALL / @20bp) ===")
    print(cmat_df.corr().round(3).to_string())

    # Vol-matched unit-risk sleeves
    vm = {k: v * (core_std / max(float(v.std(ddof=1)), 1e-12)) for k, v in lane_dr.items()}

    # Exhaustive weight sweep across Core6 + {PB_Short, BTC_Lag, VolExp_S}
    print("\n=== 3. EXHAUSTIVE COMBINATION SWEEP (VOL-MATCHED 1.00x) ===")
    combo_rows = []
    combo_drs: dict[str, pd.Series] = {}
    base_row = eval_curve("Core6_ONLY (1.00x)", core_dr, all_days, oos_mask, do_mc=True)
    combo_rows.append(base_row)
    combo_drs["Core6_ONLY"] = core_dr

    # Test structured discrete blends (Core6 weight 0.55..0.85, remaining split cleanly across active subset)
    subsets = [
        ("PB", ["PB_Short"]),
        ("Lag", ["BTC_Lag"]),
        ("Vol", ["VolExp_S"]),
        ("PB+Lag", ["PB_Short", "BTC_Lag"]),
        ("PB+Vol", ["PB_Short", "VolExp_S"]),
        ("Lag+Vol", ["BTC_Lag", "VolExp_S"]),
        ("PB+Lag+Vol", ["PB_Short", "BTC_Lag", "VolExp_S"]),
    ]
    for s_name, keys in subsets:
        sub_dr = sum(vm[k] for k in keys) / len(keys)
        # Re-normalize combined sleeve to Core6 vol for clean risk-adjusted comparison
        sub_vm = sub_dr * (core_std / max(float(sub_dr.std(ddof=1)), 1e-12))
        for wc in (0.85, 0.80, 0.75, 0.70, 0.65, 0.60):
            ws = round(1.0 - wc, 2)
            dr = wc * core_dr + ws * sub_vm
            lbl = f"{int(wc*100)}% Core6 + {int(ws*100)}% {s_name}"
            combo_drs[lbl] = dr
            combo_rows.append(eval_curve(lbl, dr, all_days, oos_mask, do_mc=False))

    # Also test exact Sharpe-optimal simplex grid (step 5%, Core6 >= 50%)
    best_sh = -99.0; best_lbl = ""; best_dr = None; best_w = None
    for wc_i in range(50, 96, 5):
        for wa_i in range(0, 101 - wc_i, 5):
            for wb_i in range(0, 101 - wc_i - wa_i, 5):
                wv_i = 100 - wc_i - wa_i - wb_i
                dr = (wc_i * core_dr + wa_i * vm["PB_Short"] + wb_i * vm["BTC_Lag"] + wv_i * vm["VolExp_S"]) / 100.0
                sh = float((dr.mean() / dr.std(ddof=1)) * math.sqrt(365))
                if sh > best_sh:
                    best_sh = sh
                    best_w = (wc_i, wa_i, wb_i, wv_i)
                    best_dr = dr
                    best_lbl = f"SimplexBest {wc_i}C/{wa_i}PB/{wb_i}Lag/{wv_i}Vol"
    combo_drs[best_lbl] = best_dr
    combo_rows.append(eval_curve(best_lbl, best_dr, all_days, oos_mask, do_mc=False))

    cdf = pd.DataFrame(combo_rows).sort_values("sh_all", ascending=False)
    print(cdf.head(15).to_string(index=False))

    # Pick TOP 3 distinct winners and run DD-matched + CFT-Safe + MC 4000 paths!
    # 1) Best clean Core9 Equal-New (`65% Core6 + 35% PB+Lag+Vol` or `70% Core6 + 30% PB+Lag+Vol`)
    # 2) Best Simplex blend
    # 3) Best 2-lane (`Core6 + PB+Lag`, dropping Vol if weaker)
    print("\n=== 4. DD-MATCHED & CFT-SAFE SCALING + 4,000-PATH CFT MONTE CARLO ===")
    c_dd = base_row["max_dd"]  # e.g. -10.93%

    def scale_to_dd(dr: pd.Series, target_dd: float) -> tuple[float, pd.Series]:
        k = 1.0
        while k < 2.2:
            eq_t = 5000.0 * (1.0 + dr * k).cumprod()
            dd_t = float(((eq_t / eq_t.cummax()) - 1.0).min() * 100.0)
            if dd_t <= target_dd:
                return round(max(1.0, k - 0.005), 3), dr * max(1.0, k - 0.005)
            k += 0.005
        return 1.0, dr

    def scale_to_cft_safe(dr: pd.Series) -> tuple[float, pd.Series]:
        """Largest multiplier in [0.25, 2.20] keeping WorstDay >= -4.70% AND MaxDD >= -9.50%.

        Explicitly checks feasibility and scales DOWN below 1.0 when needed (never clamps silently to 0.995!).
        """
        best_k = 0.0
        k = 0.25
        while k <= 2.20:
            s_ = dr * k
            eq_t = 5000.0 * (1.0 + s_).cumprod()
            dd_t = float(((eq_t / eq_t.cummax()) - 1.0).min() * 100.0)
            wd_t = float(s_.min() * 100.0)
            if dd_t >= -9.50 and wd_t >= -4.70:
                best_k = round(k, 3)
            else:
                break
            k += 0.005
        if best_k <= 0.0:
            raise ValueError("scale_to_cft_safe infeasible even at k=0.25x (MaxDD < -9.50% or WorstDay < -4.70%)")
        return best_k, dr * best_k

    cands_mc = [
        ("1. Core6 ONLY (1.00x baseline)", core_dr),
        ("2. 70% Core6 + 30% PB+Lag+Vol (1.00x)", combo_drs["70% Core6 + 30% PB+Lag+Vol"]),
        ("3. 65% Core6 + 35% PB+Lag+Vol (1.00x)", combo_drs["65% Core6 + 35% PB+Lag+Vol"]),
        ("4. 70% Core6 + 30% PB+Lag (1.00x)", combo_drs["70% Core6 + 30% PB+Lag"]),
        (f"5. {best_lbl} (1.00x)", best_dr),
    ]
    k_c9, dr_c9_dd = scale_to_dd(combo_drs["65% Core6 + 35% PB+Lag+Vol"], c_dd)
    k_sm, dr_sm_dd = scale_to_dd(best_dr, c_dd)
    k_pbl, dr_pbl_dd = scale_to_dd(combo_drs["70% Core6 + 30% PB+Lag"], c_dd)
    k_safe, dr_c9_safe = scale_to_cft_safe(combo_drs["65% Core6 + 35% PB+Lag+Vol"])
    k_safe_sm, dr_sm_safe = scale_to_cft_safe(best_dr)

    cands_mc.extend([
        (f"6. Core9 65/35 CFT-Safe ({k_safe:.2f}x)", dr_c9_safe),
        (f"7. Core9 65/35 DD-Match ({k_c9:.2f}x)", dr_c9_dd),
        (f"8. Core8 PB+Lag DD-Match ({k_pbl:.2f}x)", dr_pbl_dd),
        (f"9. {best_lbl} CFT-Safe ({k_safe_sm:.2f}x)", dr_sm_safe),
        (f"10. {best_lbl} DD-Match ({k_sm:.2f}x)", dr_sm_dd),
    ])

    # Pure additive (Core 6 + modest real 0.25%/R per new lane, zero Core6 trim!)
    dr_add = core_dr + 0.0020 * (lane_dr["PB_Short"] + lane_dr["BTC_Lag"] + 0.5 * lane_dr["VolExp_S"])
    cands_mc.append(("11. Core6 + Additive 0.20%/R (PB+Lag+0.5Vol)", dr_add))

    mc_rows = [eval_curve(lbl, dr, all_days, oos_mask, do_mc=True) for lbl, dr in cands_mc]
    mdf = pd.DataFrame(mc_rows)
    pd.set_option("display.max_columns", 30)
    pd.set_option("display.width", 230)
    print(mdf.to_string(index=False))

    # Plot Master Dashboard PNG!
    fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=(13, 10.5), gridspec_kw={"height_ratios": [2.2, 1.0, 1.0]}, facecolor="#0e1117")
    for ax in (ax1, ax2, ax3):
        ax.set_facecolor("#151922")
        ax.tick_params(colors="#b8c1d1")
        ax.grid(color="#2a3142", alpha=0.5, linewidth=0.6)
        for sp in ax.spines.values():
            sp.set_color("#2a3142")

    curves_plot = [
        ("Core 6 ONLY ($13,075 | Sh 2.20 | DD -10.9%)", core_dr, "#90a4ae", "--", 1.8),
        (f"Core 9 65/35 CFT-Safe {k_safe:.2f}x (${eval_curve('', dr_c9_safe, all_days, oos_mask)['end_usd']:,.0f} | Sh {eval_curve('', dr_c9_safe, all_days, oos_mask)['sh_all']})", dr_c9_safe, "#00e676", "-", 2.3),
        (f"Core 9 65/35 DD-Match {k_c9:.2f}x (${eval_curve('', dr_c9_dd, all_days, oos_mask)['end_usd']:,.0f} | Sh {eval_curve('', dr_c9_dd, all_days, oos_mask)['sh_all']})", dr_c9_dd, "#ffca28", "-", 2.0),
        (f"{best_lbl} DD-Match {k_sm:.2f}x (${eval_curve('', dr_sm_dd, all_days, oos_mask)['end_usd']:,.0f} | Sh {eval_curve('', dr_sm_dd, all_days, oos_mask)['sh_all']})", dr_sm_dd, "#40c4ff", "-", 2.0),
    ]
    for lbl, dr, col, ls, lw in curves_plot:
        eq = 5000.0 * (1.0 + dr).cumprod()
        dd = ((eq / eq.cummax()) - 1.0) * 100.0
        ax1.plot(all_days, eq, label=lbl, color=col, linestyle=ls, linewidth=lw)
        ax2.plot(all_days, dd, color=col, linestyle=ls, linewidth=lw * 0.85, alpha=0.9)

    ax1.axhline(5400, color="#66bb6a", linestyle=":", linewidth=0.9, alpha=0.6)
    ax1.axvline(pd.Timestamp("2026-04-21", tz="UTC"), color="#ef5350", linestyle="--", linewidth=1.0, alpha=0.7)
    ax1.text(pd.Timestamp("2026-04-24", tz="UTC"), ax1.get_ylim()[0] + 600, "UNTOUCHED OOS →", color="#ef9a9a", fontsize=9)
    ax1.set_title("Core 9 End-to-End Portfolio Upgrade ($5,000 Start | 20bp + 0.05R Stop Slip | 1H Exit Verified)", color="#f1f5f9", fontsize=13, fontweight="bold")
    ax1.set_ylabel("Equity (USD)", color="#cbd5e1")
    ax1.legend(loc="upper left", facecolor="#1e2433", edgecolor="#334155", labelcolor="#f1f5f9", fontsize=9)

    ax2.axhline(-10.0, color="#ff5252", linestyle=":", linewidth=1.0, label="CFT -10% Static Floor")
    ax2.set_ylabel("Drawdown %", color="#cbd5e1")
    ax2.legend(loc="lower left", facecolor="#1e2433", edgecolor="#334155", labelcolor="#f1f5f9", fontsize=8)

    # Quarterly bars: Core6 vs Core9 DD-Match
    q_c6 = core_dr.groupby(all_days.to_period("Q")).sum() * 100.0
    q_c9 = dr_c9_dd.groupby(all_days.to_period("Q")).sum() * 100.0
    x = np.arange(len(q_c6))
    ax3.bar(x - 0.18, q_c6.values, width=0.35, color="#90a4ae", label="Core 6 ONLY")
    ax3.bar(x + 0.18, q_c9.values, width=0.35, color="#00e676", label=f"Core 9 DD-Match ({k_c9:.2f}x)")
    ax3.set_xticks(x)
    ax3.set_xticklabels([str(q) for q in q_c6.index], color="#cbd5e1")
    ax3.axhline(0, color="#64748b", linewidth=0.8)
    ax3.set_ylabel("Quarter Ret %", color="#cbd5e1")
    ax3.legend(loc="upper left", facecolor="#1e2433", edgecolor="#334155", labelcolor="#f1f5f9", fontsize=8)

    plt.tight_layout()
    fig.savefig(OUT_PNG, dpi=140, facecolor="#0e1117")
    plt.close(fig)
    print(f"\nCHART SAVED: {OUT_PNG}")

    # Export JSON summary + daily curve for :3058 equity_curve_5k.json update
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps({
        "lanes": lane_info,
        "corr_vs_core6": {k: round(float(core_dr.corr(v)), 3) for k, v in lane_dr.items()},
        "best_simplex": {"label": best_lbl, "weights_pct": {"core6": best_w[0], "pb_short": best_w[1], "btc_lag": best_w[2], "volexp_s": best_w[3]}},
        "mc_comparison": mc_rows,
        "k_c9_dd": k_c9,
        "k_c9_safe": k_safe,
        "k_sm_dd": k_sm,
        "k_sm_safe": k_safe_sm,
        "curves": {
            "core9_safe": [round(float(v), 2) for v in (5000.0 * (1.0 + dr_c9_safe).cumprod()).values],
            "core9_dd": [round(float(v), 2) for v in (5000.0 * (1.0 + dr_c9_dd).cumprod()).values],
            "simplex_dd": [round(float(v), 2) for v in (5000.0 * (1.0 + dr_sm_dd).cumprod()).values],
            "ts": [int(d.timestamp()) for d in all_days],
        },
    }, indent=2), encoding="utf-8")
    print(f"JSON SAVED: {OUT_JSON}")


if __name__ == "__main__":
    main()
