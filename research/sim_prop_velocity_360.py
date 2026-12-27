"""360-Degree Prop-Firm Velocity, Equity Utilization & Multi-Window Strategy Combination Simulator.

Tests combinations of:
  - Asset Baskets: Full ALL33 Crypto, Top-18 Alpha Basket, + TradFi (147 Commodity+Index/Equity)
  - Strategies: L1 (30M SP-SMA2200), L2 (4H-S275 CD12), L3 (4H-W9B 3R), L4 (6H-W9B 2R),
                L5 (4H TL_BRK+LIQ6+W9 3R), L6 (4H->1H & 1D->4H TL_BRK), L_TRD (TradFi 4H TL_BRK)
  - Allocation Modes: Fixed Weights vs Dynamic Idle-Capital Reallocator (shifts unused risk budget
    from idle primary lanes into active uncorrelated signals while enforcing <= 2.5%..3.0% Daily Stop)
  - Exact BrightFunded 2-Step Simulator:
      * Measures % Days In-Market (`Util%`), Mean Open Positions, Phase 1+2 Exact Pass Rate & Median DAYS TO PASS!
      * Sweeps Multi-Window Horizons (`30d`, `60d`, `90d`, `180d`) across all rolling 7-day-stride starts + 5,000x MC!
"""
from __future__ import annotations

import concurrent.futures
import json
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.goal_opt_all4_multiclass import _dist_ema, _dist_sma, run_brk
from research.goal_revisit_all_ideas_multidim import build_tf_cache, run_generic
from research.goal_trendline_wedge_audit import DATA_ROOT, extract_causal_pivots, run_pattern_cfg
from research.opt_4h_breakout_multidim_all33 import ALL33, resample_4h, resample_pre
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import resample_pre_n
from research.sim_5k_25usd_equity import OV25, build_sp_sma2200_raw
from research.sweep_multi_ema_plateau_25a import ema_dist_pct, fetch_pre_30m, sma_dist_pct
from research.test_4h_any_active_liq_watch import run_multiwatch_variant
from research.test_l5_all404_mtf import eval_all_assets, load_all_assets
from research.test_l5_mtf_trendlines import build_tl_levels, run_cross_tl

UNI_PATH = DATA_ROOT / "universe.json"
TOP18 = {
    "DOGE", "ZEC", "ETH", "ETC", "LTC", "ADA", "TRX", "SUI", "AAVE",
    "BTC", "NEAR", "XRP", "HBAR", "ARB", "TIA", "BCH", "XLM", "LDO",
}


def c8_daily_and_active(df: pd.DataFrame, all_days: np.ndarray, cd_sec: int = 0, cap: int = 8) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Return (d10, d20, active_pos_per_day, active_flag_per_day) using exact C8 causal fill tracking."""
    n_d = len(all_days)
    d0 = int(all_days[0])
    act_cnt = np.zeros(n_d, dtype=float)
    if df.empty:
        z = np.zeros(n_d, dtype=float)
        return z, z, act_cnt, act_cnt

    d = df.sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    op_t: list[tuple[int, str, float]] = []
    cd_m: dict[str, int] = {}
    taken: list[tuple[int, int, float, float]] = []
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
        if len(op_t) >= cap or any(os == row.sym for _, os, _ in op_t) or te < cd_m.get(row.sym, -1):
            continue
        r10 = float(row.r10)
        r20 = float(row.r20) if hasattr(row, "r20") else r10
        xt = int(row.xt)
        op_t.append((xt, row.sym, r10))
        taken.append((te, xt, r10, r20))

    d10 = np.zeros(n_d, dtype=float)
    d20 = np.zeros(n_d, dtype=float)
    for te, xt, r10, r20 in taken:
        i0 = max(0, int(te // 86400) - d0)
        i1 = min(n_d - 1, int(xt // 86400) - d0)
        act_cnt[i0: i1 + 1] += 1.0
        d10[i1] += r10
        d20[i1] += r20
    return d10, d20, act_cnt, (act_cnt > 0).astype(float)


def sim_brightfunded_challenge_and_growth(
    r_cols: np.ndarray,          # shape (days, K) realized daily R per lane
    act_cols: np.ndarray,        # shape (days, K) binary active open-position flag per lane
    weights: np.ndarray,         # base weights summing to 1.0 across K lanes
    *,
    unit_pct: float,             # base 1-unit risk fraction (e.g. 0.0085 = 0.85%)
    dynamic_redeploy: bool,      # if True, scale active lanes up (capped 1.5x) when other lanes are idle
    daily_cap_pct: float,        # intraday soft daily stop (e.g. -0.028)
    dd_throttle_pct: float,      # half-risk trigger from HWM (e.g. -0.04)
    horizons: tuple[int, ...] = (30, 60, 90, 180),
) -> dict[str, Any]:
    n_days, k_lanes = r_cols.shape
    eff_r = np.zeros(n_days, dtype=float)
    in_mkt = (act_cols.sum(axis=1) > 0)
    mean_active_lanes = float(act_cols.sum(axis=1).mean())

    for t in range(n_days):
        if dynamic_redeploy:
            act = act_cols[t]
            w_act = float((weights * act).sum())
            # Boost active weights up to 1.45x max when part of portfolio sits idle, preserving bounded risk
            mult = min(1.45, 1.0 / w_act) if w_act > 0.10 else 1.0
            eff_r[t] = float((r_cols[t] * weights * mult).sum())
        else:
            eff_r[t] = float((r_cols[t] * weights).sum())

    # 1. Exact chronological 2-Step BrightFunded Challenge Progression across weekly starts:
    #    Phase 1: +8% ($5,400) + >=3 days w/ >= +0.5% (+$25)
    #    Phase 2: +5% (from start of Ph2, +$250 net equity in Ph2) + >=3 days w/ >= +0.5%
    #    Fails if day_ret <= -4% or total DD <= -8% (in either phase)
    p1_pass_days, full_pass_days = [], []
    ch_outcomes = {"pass_2step": 0, "fail_dd": 0, "timeout_180d": 0}
    starts = list(range(0, n_days - 90, 7))
    for st in starts:
        # Run up to 180d max to measure quickest pass time
        phase = 1
        eq = 5000.0
        ph_start_eq = 5000.0
        hw = 5000.0
        prof_days = 0
        p1_d = None
        passed_both = False
        failed = False
        end_lim = min(n_days, st + 180)
        for idx, t in enumerate(range(st, end_lim), 1):
            sc = 0.5 if (dd_throttle_pct < 0 and (eq - hw) / hw <= dd_throttle_pct) else 1.0
            pnl = eff_r[t] * max(3.0, eq * unit_pct * sc)
            if daily_cap_pct > -0.04:
                pnl = max(pnl, eq * daily_cap_pct)
            day_ret = pnl / eq
            if day_ret <= -0.04:
                failed = True; break
            eq += pnl; hw = max(hw, eq)
            if (eq - ph_start_eq) / ph_start_eq <= -0.08:
                failed = True; break
            if day_ret >= 0.005:
                prof_days += 1
            if phase == 1 and eq >= 5400.0 and prof_days >= 3:
                p1_d = idx
                phase = 2
                eq = 5000.0; ph_start_eq = 5000.0; hw = 5000.0; prof_days = 0
            elif phase == 2 and eq >= 5250.0 and prof_days >= 3:
                p1_pass_days.append(p1_d)
                full_pass_days.append(idx)
                passed_both = True
                break
        if failed:
            ch_outcomes["fail_dd"] += 1
        elif passed_both:
            ch_outcomes["pass_2step"] += 1
        else:
            ch_outcomes["timeout_180d"] += 1

    # 2. Multi-Window Continuous Funded Returns (30d / 60d / 90d / 180d) + Breach Rate
    win_stats = {}
    for H in horizons:
        eqs, br_cnt = [], 0
        for st in range(0, n_days - H + 1, 7):
            eq, hw, br = 5000.0, 5000.0, False
            for dr in eff_r[st: st + H]:
                sc = 0.5 if (dd_throttle_pct < 0 and (eq - hw) / hw <= dd_throttle_pct) else 1.0
                pnl = float(dr) * max(3.0, eq * unit_pct * sc)
                if daily_cap_pct > -0.04:
                    pnl = max(pnl, eq * daily_cap_pct)
                if (pnl / eq) <= -0.04:
                    br = True
                eq += pnl; hw = max(hw, eq)
                if (eq - 5000.0) / 5000.0 <= -0.08:
                    br = True
            eqs.append(eq); br_cnt += int(br)
        win_stats[H] = {
            "med_eq": round(float(np.median(eqs)), 0),
            "p75_eq": round(float(np.percentile(eqs, 75)), 0),
            "ret_med": round(100.0 * (float(np.median(eqs)) / 5000.0 - 1.0), 1),
            "br_pct": round(100.0 * br_cnt / max(1, len(eqs)), 1),
        }

    # 3. 5,000x Block-Bootstrap 90d BrightFunded Funded Growth MC
    rng = np.random.default_rng(2026)
    blk = 7; nb = (90 + blk - 1) // blk; nmc = 5000
    starts_mc = rng.integers(0, n_days - blk + 1, size=(nmc, nb))
    paths = eff_r[starts_mc[:, :, None] + np.arange(blk)[None, None, :]].reshape(nmc, nb * blk)[:, :90]
    eq = np.full(nmc, 5000.0); hw = np.full(nmc, 5000.0); br_tot = np.zeros(nmc, dtype=bool)
    for d in range(90):
        sc = np.where((dd_throttle_pct < 0) & ((eq - hw) / hw <= dd_throttle_pct), 0.5, 1.0)
        pnl = paths[:, d] * np.maximum(3.0, eq * unit_pct * sc)
        if daily_cap_pct > -0.04:
            pnl = np.maximum(pnl, eq * daily_cap_pct)
        br_tot |= (pnl / eq) <= -0.04
        eq += pnl; hw = np.maximum(hw, eq)
        br_tot |= ((eq - 5000.0) / 5000.0) <= -0.08

    n_tot = max(1, len(starts))
    return {
        "in_mkt_pct": round(100.0 * float(in_mkt.mean()), 1),
        "avg_active_lanes": round(mean_active_lanes, 2),
        "pass2_rate": round(100.0 * ch_outcomes["pass_2step"] / n_tot, 1),
        "fail_dd_rate": round(100.0 * ch_outcomes["fail_dd"] / n_tot, 1),
        "med_p1_days": int(np.median(p1_pass_days)) if p1_pass_days else 999,
        "med_2step_days": int(np.median(full_pass_days)) if full_pass_days else 999,
        "p25_2step_days": int(np.percentile(full_pass_days, 25)) if full_pass_days else 999,
        "wins": win_stats,
        "mc90_med": round(float(np.median(eq)), 0),
        "mc90_p90": round(float(np.percentile(eq, 90)), 0),
        "mc90_br": round(100.0 * float(br_tot.mean()), 1),
    }


def main() -> None:
    print("Loading 542d ALL33 + 30M/ 100% OI merge & 404-Asset TradFi cache for Prop Velocity 360 Audit...", flush=True)
    raw30, pre30, data4, ma4, z4, atr4 = {}, {}, {}, {}, {}, {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_pre_30m, sym, 10500): sym for sym in ALL33}
        for fut in concurrent.futures.as_completed(futs):
            pre30[futs[fut]] = fut.result()[1]
    for sym in ALL33:
        df = pd.read_parquet(
            DATA_ROOT / f"{sym}_m30.parquet",
            columns=["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd", "fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "oi_usd"],
        ).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        p30 = DATA_ROOT / "30M" / f"{sym}.parquet"
        if p30.exists():
            d30 = pd.read_parquet(p30, columns=["ts", "oi_usd", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "fund_bp"]).drop_duplicates("ts")
            df = df.merge(d30, on="ts", how="left", suffixes=("", "__30"))
            for col in ("oi_usd", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "fund_bp"):
                c30 = f"{col}__30"
                if c30 in df.columns:
                    df[col] = df[col].combine_first(df[c30])
                    df = df.drop(columns=[c30])
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp"):
            df[col] = df[col].fillna(0.0)
        raw30[sym] = df
        d4 = resample_4h(df); p4 = resample_pre(pre30[sym])
        data4[sym] = d4; cl4 = d4["close"].to_numpy(float); hi4 = d4["high"].to_numpy(float); lo4 = d4["low"].to_numpy(float)
        ma4[sym] = {"S275": sma_dist_pct(p4, cl4, 275)}
        z4[sym] = (fast_posmed_z(d4["short_liq_usd"].to_numpy(float), 36), fast_posmed_z(d4["long_liq_usd"].to_numpy(float), 36))
        atr4[sym] = compute_atr14(hi4, lo4, cl4)

    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)
    c1h = build_tf_cache(raw30, pre30, mult=2, bar_sec=3600, z_win=144, ma_span=1100)
    c4h = build_tf_cache(raw30, pre30, mult=8, bar_sec=14400, z_win=36, ma_span=275)
    c6h = build_tf_cache(raw30, pre30, mult=12, bar_sec=21600, z_win=24, ma_span=183)
    c1d = build_tf_cache(raw30, pre30, mult=48, bar_sec=86400, z_win=14, ma_span=46)
    piv4 = {}
    for sym in ALL33:
        p4 = resample_pre_n(pre30[sym], 8)
        c4h[sym]["mas"] = {"S45d": c4h[sym]["sma"], "E233": ema_dist_pct(p4, c4h[sym]["cl"], 233)}
        c4h[sym]["medv20"] = pd.Series(c4h[sym]["qv"]).rolling(20, min_periods=10).median().to_numpy()
        piv4[sym] = extract_causal_pivots(c4h[sym]["hi"], c4h[sym]["lo"], k=3)
    for cc in (c1h, c4h, c6h, c1d):
        for sym in ALL33:
            if "mas" not in cc[sym]:
                cc[sym]["mas"] = {"S45d": cc[sym]["sma"]}
    tl4 = build_tl_levels(c4h, piv_k=3, min_sep=4, max_age=140)
    tl1d = build_tl_levels(c1d, piv_k=2, min_sep=3, max_age=60)

    # Generate all Crypto Strategy Lanes (full ALL33 + Top18 Alpha Basket)
    sp_all = build_sp_sma2200_raw(raw30, pre30)
    df_l1_ov = sp_all[sp_all.sym.isin(OV25)].copy()
    df_l1_all = sp_all.copy()
    df_l2, _ = run_multiwatch_variant(data4, ma4, z4, atr4, all_days, ma_name="S275", dist_thr=0.0, z_thr=1.25, ttl=6, max_rng=5.0, sl_mult=3.5, exit_mode="FIXED_2R", consume_weak_break=True, enforce_vol=True)
    df_l3 = run_generic(c4h, bar_sec=14400, exit_mode="FIXED_3R")
    df_l4 = run_generic(c6h, bar_sec=21600, exit_mode="FIXED_2R", max_bars=80)
    df_l5, _ = run_pattern_cfg(c4h, piv4, all_days, pattern="TL_BREAK", bar_sec=14400, ma_key="S45d", trend_mode="with_trend", vol_mult=0.0, liq_win=6, w9_flow=True, sl_mode="atr35", exit_mode="FIXED_3R", max_bars=120, max_age=140)
    df_l6_1h = run_cross_tl(tl4, 14400, c1h, 3600, mode="TL_BREAK", ma_key="S45d", trend_mode="with_trend", req_liq=True, liq_win_bars=24, z_min=1.25, w9_flow=True, brk_tol=0.001, exit_mode="FIXED_2R", max_bars=240)
    df_l7_1d = run_cross_tl(tl1d, 86400, c4h, 14400, mode="TL_BREAK", ma_key="S45d", trend_mode="with_trend", req_liq=True, liq_win_bars=6, z_min=1.25, w9_flow=True, brk_tol=0.001, exit_mode="FIXED_2R", max_bars=120)

    # Load Uncorrelated TradFi Sleeve (147 COMMODITY + INDEX_EQUITY from full 546d store!)
    uni = json.loads(UNI_PATH.read_text(encoding="utf-8"))["assets"]
    all404 = load_all_assets(uni)
    df_trd = eval_all_assets(
        all404, tl_key="tl_4h", tl_sec=14400, ent_key="e_4h", ent_sec=14400,
        mode="TL_BREAK", ac_filter={"COMMODITY", "INDEX_EQUITY"}, trend_mode="with_trend",
        vol_mult=1.25, oi_neg=True, bf7_ok=False, req_liq=False, liq_win=0, t_start=int(all_days[0] * 86400), max_bars=120, exit_mode="FIXED_2R",
    )

    # Convert each lane to daily realized R & daily open-position activity
    def _pack_lane(df_: pd.DataFrame, cd: int = 0, cap: int = 8) -> dict[str, np.ndarray]:
        d10, d20, cnt, flg = c8_daily_and_active(df_, all_days, cd_sec=cd, cap=cap)
        return {"d10": d10, "d20": d20, "cnt": cnt, "flg": flg}

    L = {
        "L1_OV25": _pack_lane(df_l1_ov),
        "L1_33":   _pack_lane(df_l1_all),
        "L1_T18":  _pack_lane(df_l1_all[df_l1_all.sym.isin(TOP18)]),
        "L2":      _pack_lane(df_l2, cd=43200),
        "L2_T18":  _pack_lane(df_l2[df_l2.sym.isin(TOP18)], cd=43200),
        "L3":      _pack_lane(df_l3),
        "L3_T18":  _pack_lane(df_l3[df_l3.sym.isin(TOP18)]),
        "L4":      _pack_lane(df_l4),
        "L5_TL":   _pack_lane(df_l5),
        "L6_4to1": _pack_lane(df_l6_1h),
        "L7_1dto4":_pack_lane(df_l7_1d),
        "TRD_TL":  _pack_lane(df_trd, cd=43200, cap=6),
    }

    print("\n=== 1. INDIVIDUAL LANE UTILIZATION (% DAYS ACTIVE), SUM R & CORRELATION vs L1 ===", flush=True)
    for k, v in L.items():
        corr_l1 = float(np.corrcoef(v["d10"], L["L1_OV25"]["d10"])[0, 1]) if v["d10"].std() > 0 else 0.0
        print(f"  {k:10s} | InMkt={100*v['flg'].mean():5.1f}% AvgOpen={v['cnt'].mean():4.2f} | Sum10={v['d10'].sum():+6.1f}R Sum20={v['d20'].sum():+6.1f}R | Corr_L1={corr_l1:+.3f}", flush=True)

    print("\n=== 2. MULTI-STRATEGY x MULTI-ASSET x MULTI-WINDOW VELOCITY (BRIGHTFUNDED 2-STEP: 4% DAY / 8% TOTAL) ===", flush=True)
    hdr = (
        f"  {'Portfolio Strategy + Asset + Alloc':44s} | {'InMkt':>5} {'AvgL':>4} | {'Pass2S':>6} {'FailDD':>6} {'P1_d':>4} {'2S_d':>4} {'P25d':>4} | "
        f"{'30d':>10} {'60d':>10} {'90d':>10} {'180d':>10} | {'MC90(Br%)':>12}"
    )
    print(hdr, flush=True)
    print("  " + "-" * 145, flush=True)

    combos = [
        ("C1: L1 Only (OV25) @0.75%",               ["L1_OV25"],                                      (1.00,),                      0.0075, False, -0.025, -0.04, "d10"),
        ("C2: 4L Base (.45/.25/.15/.15) @0.70%",     ["L1_OV25", "L2", "L3", "L4"],                    (0.45, 0.25, 0.15, 0.15),     0.0070, False, -0.025, -0.04, "d10"),
        ("C3: 5L+L5_TL (.36/.22/.14/.14/.14) @0.75%",["L1_OV25", "L2", "L3", "L4", "L5_TL"],           (0.36, 0.22, 0.14, 0.14, 0.14), 0.0075, False, -0.025, -0.04, "d10"),
        ("C4: 5L+L5_TL + DYN_REDEPLOY @0.75%",       ["L1_OV25", "L2", "L3", "L4", "L5_TL"],           (0.36, 0.22, 0.14, 0.14, 0.14), 0.0075, True,  -0.028, -0.04, "d10"),
        ("C5: 6L+TradFi (.32/.20/.12/.12/.12/.12)",  ["L1_OV25", "L2", "L3", "L4", "L5_TL", "TRD_TL"], (0.32, 0.20, 0.12, 0.12, 0.12, 0.12), 0.0080, True, -0.028, -0.04, "d10"),
        ("C6: 6L+TradFi AGGR (.32/.20/.12..) @0.95%",["L1_OV25", "L2", "L3", "L4", "L5_TL", "TRD_TL"], (0.32, 0.20, 0.12, 0.12, 0.12, 0.12), 0.0095, True, -0.030, -0.04, "d10"),
        ("C7: 8L MAX-VEL (+4to1 +1dto4 +TRD) @0.85%",["L1_OV25", "L2", "L3", "L4", "L5_TL", "L6_4to1", "L7_1dto4", "TRD_TL"], (0.28, 0.16, 0.10, 0.10, 0.12, 0.08, 0.08, 0.08), 0.0085, True, -0.028, -0.04, "d10"),
        ("C8: TOP18 ALPHA + TradFi DYN @0.85%",      ["L1_T18", "L2_T18", "L3_T18", "L4", "L5_TL", "TRD_TL"], (0.32, 0.20, 0.12, 0.12, 0.12, 0.12), 0.0085, True, -0.028, -0.04, "d10"),
        ("C9: ALL33-L1 + 5L + TradFi DYN @0.85%",    ["L1_33", "L2", "L3", "L4", "L5_TL", "TRD_TL"],   (0.32, 0.20, 0.12, 0.12, 0.12, 0.12), 0.0085, True,  -0.028, -0.04, "d10"),
        ("C10: STRESS 20BP -> C5 6L+TradFi @0.80%",  ["L1_OV25", "L2", "L3", "L4", "L5_TL", "TRD_TL"], (0.32, 0.20, 0.12, 0.12, 0.12, 0.12), 0.0080, True, -0.028, -0.04, "d20"),
    ]
    for lbl, keys, ws, up, dyn, dcap, dth, rkey in combos:
        rmat = np.column_stack([L[k][rkey] for k in keys])
        amat = np.column_stack([L[k]["flg"] for k in keys])
        res = sim_brightfunded_challenge_and_growth(
            rmat, amat, np.asarray(ws, float), unit_pct=up, dynamic_redeploy=dyn, daily_cap_pct=dcap, dd_throttle_pct=dth,
        )
        w = res["wins"]
        w30 = f"+{w[30]['ret_med']:4.1f}%({w[30]['br_pct']:3.0f})"
        w60 = f"+{w[60]['ret_med']:4.1f}%({w[60]['br_pct']:3.0f})"
        w90 = f"+{w[90]['ret_med']:4.1f}%({w[90]['br_pct']:3.0f})"
        w180 = f"+{w[180]['ret_med']:4.1f}%({w[180]['br_pct']:3.0f})"
        print(
            f"  {lbl:44s} | {res['in_mkt_pct']:4.1f}% {res['avg_active_lanes']:4.2f} | {res['pass2_rate']:5.1f}% {res['fail_dd_rate']:5.1f}% {res['med_p1_days']:4d} {res['med_2step_days']:4d} {res['p25_2step_days']:4d} | "
            f"{w30:>10s} {w60:>10s} {w90:>10s} {w180:>10s} | ${res['mc90_med']:6,.0f}({res['mc90_br']:3.1f}%)",
            flush=True,
        )


if __name__ == "__main__":
    main()
