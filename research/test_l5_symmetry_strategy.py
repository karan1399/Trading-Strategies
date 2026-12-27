"""5th Strategy (L5) Deep Audit: Chart Symmetry Break & Trendline Liquidity-Sweep Reversal.

Evaluates whether Chart Symmetry strategies earn a real OOS slot alongside our 4 core lanes
(L1 SP-SMA2200, L2 4H-S275 CD12, L3 4H-W9B 3R, L4 6H-W9B 2R) over 542d ALL33 (exact 10bp &
20bp+0.15R costs, exact 8h funding, 30M/ full 100% OI merge, IS < Apr 1 -> 20d Purge -> OOS >= Apr 21):
  - L5A: 4H TL_BREAK < S45d/E233 + LIQ6 + W9 F2R (structural trendline break + cascade confluence)
  - L5B: Symmetry Trendline Liquidity Sweep Reversal (4H & 30M):
         Wick sweeps past 2-pivot upper/lower boundary + forced LiqZ > z_thr + close reclaims inside
         (matches Dec 16 42.5k low sweep & Dec 25 50.6k top rejection), tested w/ CHAND8, FIXED_2R, FIXED_3R
  - L5C: Symmetry Triangle / Channel Break + Sweep Confirmation
  - Runs 500x same-regime random-entry placebo on top L5 candidates AND $5,000 90-Day Prop-Firm
    compounding simulation comparing 4L Baseline vs 5L Portfolios!
"""
from __future__ import annotations

import concurrent.futures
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

from research.goal_final_portfolio_5k_and_verify import cd_dser
from research.goal_revisit_all_ideas_multidim import build_tf_cache, run_generic, sim_exit_flex
from research.goal_trendline_4h_placebo import cond_placebo
from research.goal_trendline_wedge_audit import DATA_ROOT, extract_causal_pivots, run_pattern_cfg
from research.opt_4h_breakout_multidim_all33 import ALL33, pack, resample_4h, resample_pre
from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import resample_pre_n
from research.sim_5k_25usd_equity import OV25, build_sp_sma2200_raw
from research.sim_prop_3m_alpha_basket import simulate_prop_paths
from research.sweep_multi_ema_plateau_25a import ema_dist_pct, fetch_pre_30m, sma_dist_pct
from research.test_4h_any_active_liq_watch import run_multiwatch_variant

TS_TRAIN_END = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())


def run_sym_sweep_rev(
    cache: dict[str, Any],
    pivots: dict[str, tuple[list[tuple[int, int, float]], list[tuple[int, int, float]]]],
    *,
    bar_sec: int,
    ma_key: str,
    trend_mode: str,      # "any" | "with_trend" | "counter_trend"
    z_min: float,         # 0.0=off else req lz[i]>z_min (long) or sz[i]>z_min (short)
    oi_neg: bool,
    bf7_ok: bool,
    sweep_min_pct: float, # e.g. 0.05 -> wick pierces >= 0.05% outside line and closes back inside
    sl_mode: str,         # "atr35" | "wick_atr3"
    exit_mode: str,
    max_bars: int,
    min_sep: int = 4,
    max_age: int = 160,
    slope_req: str = "rising_lo_or_falling_hi",  # "any" | "rising_lo_or_falling_hi"
) -> pd.DataFrame:
    """Strictly causal Trendline Liquidity Sweep + Close Reclaim Reversal."""
    b_idx = cache["_b_idx"]
    b_f7 = cache["BTC"]["fcvd7d"]
    rows: list[dict[str, Any]] = []

    for sym in ALL33:
        c = cache[sym]
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        atr, sz, lz, oi1d = c["atr"], c["sz"], c["lz"], c["oi_c1d"]
        mg = c["mas"][ma_key]
        ph_list, pl_list = pivots[sym]
        n = len(ts)
        hi_ptr, lo_ptr = 0, 0
        known_h: list[tuple[int, float]] = []
        known_l: list[tuple[int, float]] = []
        busy_until = -1

        for i in range(60, n - 4):
            while hi_ptr < len(ph_list) and ph_list[hi_ptr][0] <= i:
                known_h.append((ph_list[hi_ptr][1], ph_list[hi_ptr][2]))
                hi_ptr += 1
            while lo_ptr < len(pl_list) and pl_list[lo_ptr][0] <= i:
                known_l.append((pl_list[lo_ptr][1], pl_list[lo_ptr][2]))
                lo_ptr += 1
            if len(known_h) < 2 or len(known_l) < 2:
                continue

            p_h1, h1 = known_h[-2]; p_h2, h2 = known_h[-1]
            p_l1, l1 = known_l[-2]; p_l2, l2 = known_l[-1]
            if (p_h2 - p_h1) < min_sep or (p_l2 - p_l1) < min_sep:
                continue
            if (i - p_h1) > max_age or (i - p_l1) > max_age:
                continue

            m_hi = (h2 - h1) / (p_h2 - p_h1)
            m_lo = (l2 - l1) / (p_l2 - p_l1)
            u_i = h2 + m_hi * (i - p_h2)
            l_i = l2 + m_lo * (i - p_l2)
            px = float(cl[i])
            if not (np.isfinite(u_i) and np.isfinite(l_i) and l_i < u_i and px > 0):
                continue
            width_pct = (u_i - l_i) / px * 100.0
            if width_pct < 0.8 or width_pct > 30.0:
                continue
            if not (atr[i] > 0 and np.isfinite(atr[i]) and np.isfinite(mg[i])):
                continue

            cur_ts = int(ts[i])
            if cur_ts + bar_sec <= busy_until:
                continue

            # Check sweep past structural line + same-bar reclaim back inside
            fire_side = None
            long_sweep = (lo[i] <= l_i * (1.0 - sweep_min_pct / 100.0)) and (cl[i] >= l_i)
            short_sweep = (hi[i] >= u_i * (1.0 + sweep_min_pct / 100.0)) and (cl[i] <= u_i)

            if slope_req == "rising_lo_or_falling_hi":
                if m_lo <= 0:
                    long_sweep = False
                if m_hi >= 0:
                    short_sweep = False

            if long_sweep and not short_sweep:
                fire_side = "long"
            elif short_sweep and not long_sweep:
                fire_side = "short"
            if fire_side is None:
                continue

            sgn = 1.0 if fire_side == "long" else -1.0
            if trend_mode == "with_trend" and (sgn * float(mg[i])) < 0.0:
                continue
            if trend_mode == "counter_trend" and (sgn * float(mg[i])) >= 0.0:
                continue
            if z_min > 0:
                zv = float(lz[i]) if fire_side == "long" else float(sz[i])
                if not (np.isfinite(zv) and zv > z_min):
                    continue
            if oi_neg and (not np.isfinite(oi1d[i]) or oi1d[i] >= 0.0):
                continue
            if bf7_ok:
                bi = b_idx.get(cur_ts)
                if bi is None or not np.isfinite(b_f7[bi]) or (sgn * float(b_f7[bi])) < 0.0:
                    continue

            ep = float(op[i + 1]); at = float(atr[i])
            if not np.isfinite(ep) or ep <= 0:
                continue
            if sl_mode == "wick_atr3":
                raw_d = (ep - float(lo[i]) + 0.25 * at) if fire_side == "long" else (float(hi[i]) - ep + 0.25 * at)
                d_sl = max(3.0 * at, raw_d)
            else:
                d_sl = 3.5 * at
            slp = ep - sgn * d_sl
            _, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, i + 1, fire_side, slp, at, exit_mode, max_bars=max_bars)
            if np.isfinite(r10):
                busy_until = int(xt)
                rows.append({"sym": sym, "side": fire_side, "ts_entry": cur_ts + bar_sec, "xt": int(xt), "r10": float(r10), "r20": float(r20)})
    return pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True) if rows else pd.DataFrame()


def summarize(lbl: str, df: pd.DataFrame, all_days: np.ndarray, *, place_cache=None, ma_key="S45d", ex_mode="FIXED_2R", mb=120) -> tuple[dict[str, Any], pd.Series]:
    if df.empty or len(df) < 20:
        print(f"  {lbl:42s} | N={len(df):3d} (too sparse)", flush=True)
        return {"ok": False}, pd.Series(0.0, index=all_days)
    p8 = pack(df, all_days, "r10", "r10", "r20", "xt", max_open=8)
    tr = df[df["xt"] < TS_TRAIN_END]
    oo = df[df["ts_entry"] >= TS_OOS_START]
    tr_days = all_days[all_days < (TS_TRAIN_END // 86400)]
    oo_days = all_days[all_days >= (TS_OOS_START // 86400)]
    p_tr = pack(tr, tr_days, "r10", "r10", "r20", "xt", max_open=8) if len(tr) >= 10 else {"t10": 0.0, "sh": 0.0}
    p_oo = pack(oo, oo_days, "r10", "r10", "r20", "xt", max_open=8) if len(oo) >= 10 else {"t10": 0.0, "sh": 0.0}
    r10 = df["r10"].to_numpy(float)
    wr = 100.0 * float((r10 > 0).mean())
    pf = float(r10[r10 > 0].sum() / max(1e-9, abs(r10[r10 < 0].sum())))
    _, dsr = deflated_sharpe(p8["dser"], m_trials=40)
    plac_s = ""
    if place_cache is not None and p8["t10"] > 15.0:
        pm, pp95, pp = cond_placebo(place_cache, df, ma_key=ma_key, exit_mode=ex_mode, max_bars=mb, draws=500, seed=42)
        plac_s = f"| Plac={pm:+.3f}R p95={pp95:+.3f}R (p={pp:.4f})"
    print(
        f"  {lbl:42s} | N={len(df):3d} WR={wr:4.1f}% PF={pf:4.2f} C8={p8['t10']:+6.1f}R 20bp={p8['t20']:+6.1f}R DD={p8['dd']:+5.1f}R Sh={p8['sh']:+4.2f} DSR={100*dsr:4.1f}% | IS={p_tr['t10']:+5.1f}R OOS={p_oo['t10']:+5.1f}R(Sh={p_oo['sh']:+.2f}) {plac_s}",
        flush=True,
    )
    return {"ok": True, "p8": p8, "oo_r": p_oo["t10"]}, p8["dser"]


def main() -> None:
    print("Loading 542d ALL33 parquets + 30M/ 100% OI merge...", flush=True)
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

    c4 = build_tf_cache(raw30, pre30, mult=8, bar_sec=14400, z_win=36, ma_span=275)
    c6 = build_tf_cache(raw30, pre30, mult=12, bar_sec=21600, z_win=24, ma_span=183)
    piv4 = {}
    for sym in ALL33:
        p = resample_pre_n(pre30[sym], 8)
        c4[sym]["mas"] = {"S45d": c4[sym]["sma"], "E233": ema_dist_pct(p, c4[sym]["cl"], 233)}
        c4[sym]["medv20"] = pd.Series(c4[sym]["qv"]).rolling(20, min_periods=10).median().to_numpy()
        piv4[sym] = extract_causal_pivots(c4[sym]["hi"], c4[sym]["lo"], k=3)

    c30 = build_tf_cache(raw30, pre30, mult=1, bar_sec=1800, z_win=288, ma_span=2200)
    piv30 = {}
    for sym in ALL33:
        c30[sym]["mas"] = {"S45d": c30[sym]["sma"], "E233": ema_dist_pct(pre30[sym], c30[sym]["cl"], 233)}
        piv30[sym] = extract_causal_pivots(c30[sym]["hi"], c30[sym]["lo"], k=4)

    print("\n=== L5 CANDIDATES: SYMMETRY BREAKOUT vs SYMMETRY LIQUIDITY SWEEP REVERSAL (542d ALL33) ===", flush=True)
    df_tl, _ = run_pattern_cfg(c4, piv4, all_days, pattern="TL_BREAK", bar_sec=14400, ma_key="S45d", trend_mode="with_trend", vol_mult=0.0, liq_win=6, w9_flow=True, sl_mode="atr35", exit_mode="FIXED_2R", max_bars=120, max_age=140)
    _, d_tl = summarize("L5A: 4H TL_BREAK <S45d + LIQ6 + W9 F2R", df_tl, all_days, place_cache=c4, ex_mode="FIXED_2R", mb=120)

    df_tl3, _ = run_pattern_cfg(c4, piv4, all_days, pattern="TL_BREAK", bar_sec=14400, ma_key="S45d", trend_mode="with_trend", vol_mult=0.0, liq_win=6, w9_flow=True, sl_mode="atr35", exit_mode="FIXED_3R", max_bars=120, max_age=140)
    _, d_tl3 = summarize("L5A2: 4H TL_BREAK <S45d + LIQ6 + W9 F3R", df_tl3, all_days, place_cache=c4, ex_mode="FIXED_3R", mb=120)

    cands = []
    for lbl, cc, pv, bsec, mak, tm, zm, oin, bf7, swp, sr, slm, exm, mb in [
        ("L5B1: 4H SWEEP_REV any LiqZ>1.25 F2R",       c4, piv4, 14400, "S45d", "any",        1.25, False, False, 0.05, "any", "wick_atr3", "FIXED_2R", 120),
        ("L5B2: 4H SWEEP_REV withTrend LiqZ>1.25 F2R", c4, piv4, 14400, "S45d", "with_trend", 1.25, False, False, 0.05, "any", "wick_atr3", "FIXED_2R", 120),
        ("L5B3: 4H SWEEP_REV withTrend LiqZ>1.25 CH8", c4, piv4, 14400, "S45d", "with_trend", 1.25, False, False, 0.05, "any", "wick_atr3", "CHAND_3.25_TP8", 120),
        ("L5B4: 4H SWEEP_REV withTrend+W9 Z>1.0 F2R",  c4, piv4, 14400, "S45d", "with_trend", 1.00, True,  True,  0.05, "any", "atr35", "FIXED_2R", 120),
        ("L5B5: 4H SWEEP_REV slopefilt Z>1.25 F2R",    c4, piv4, 14400, "E233", "with_trend", 1.25, False, False, 0.05, "rising_lo_or_falling_hi", "wick_atr3", "FIXED_2R", 120),
        ("L5C1: 30M SWEEP_REV withTrend Z>1.75 CH8",   c30, piv30, 1800, "S45d", "with_trend", 1.75, False, False, 0.05, "any", "wick_atr3", "CHAND_3.25_TP8", 240),
        ("L5C2: 30M SWEEP_REV any E233 Z>1.75 CH8",    c30, piv30, 1800, "E233", "any",        1.75, False, False, 0.05, "any", "wick_atr3", "CHAND_3.25_TP8", 240),
    ]:
        df_s = run_sym_sweep_rev(cc, pv, bar_sec=bsec, ma_key=mak, trend_mode=tm, z_min=zm, oi_neg=oin, bf7_ok=bf7, sweep_min_pct=swp, slope_req=sr, sl_mode=slm, exit_mode=exm, max_bars=mb)
        st_s, ds_s = summarize(lbl, df_s, all_days, place_cache=cc, ma_key=mak, ex_mode=exm, mb=mb)
        cands.append((lbl, df_s, st_s, ds_s))

    # Compare 4L Baseline vs 5L Prop-Firm 90-Day Compounding!
    sp_all = build_sp_sma2200_raw(raw30, pre30)
    sp_25 = sp_all[sp_all.sym.isin(OV25)].copy()
    d1, _ = cd_dser(sp_25, all_days, 0)
    b4, _ = run_multiwatch_variant(data4, ma4, z4, atr4, all_days, ma_name="S275", dist_thr=0.0, z_thr=1.25, ttl=6, max_rng=5.0, sl_mult=3.5, exit_mode="FIXED_2R", consume_weak_break=True, enforce_vol=True)
    d2, _ = cd_dser(b4, all_days, 43200)
    w4_3r = run_generic(c4, bar_sec=14400, exit_mode="FIXED_3R")
    w6_2r = run_generic(c6, bar_sec=21600, exit_mode="FIXED_2R", max_bars=80)
    d3, _ = cd_dser(w4_3r, all_days, 0)
    d4, _ = cd_dser(w6_2r, all_days, 0)

    best_sweep = max(cands, key=lambda x: x[2]["p8"]["t10"] if x[2].get("ok") else -999.0)
    print("\n=== CORRELATION & 3-MONTH PROP COMPARISON (4L vs 5L WITH TOP SYMMETRY CANDIDATES) ===", flush=True)
    cdf = pd.DataFrame({
        "L1_SP": np.asarray(d1, float), "L2_4H_CD12": np.asarray(d2, float), "L3_4H_W9B3": np.asarray(d3, float), "L4_6H_W9B2": np.asarray(d4, float),
        "L5A_TL_F3R": np.asarray(d_tl3, float),
        "L5B_BEST_SWEEP": np.asarray(best_sweep[3], float),
    })
    print(cdf.corr().round(3).to_string(), flush=True)

    r_4l = np.column_stack([d1, d2, d3, d4])
    r_5a = np.column_stack([d1, d2, d3, d4, np.asarray(d_tl3, float)])
    r_5b = np.column_stack([d1, d2, d3, d4, np.asarray(best_sweep[3], float)])
    r_6l = np.column_stack([d1, d2, d3, d4, np.asarray(d_tl3, float), np.asarray(best_sweep[3], float)])

    print("\n  Profile (10,000x MC 90d $5k Prop)               |  RollMed      RollRng |  MC_Med | Pass+8% | Br5d  BrS10 BrT10", flush=True)
    for nm, mat, w, up, ds, dth in [
        ("4L BASE PROP (.45/.25/.15/.15 @0.75% BrightSafe)", r_4l, (0.45, 0.25, 0.15, 0.15), 0.0075, -0.025, -0.04),
        ("5L+TL_BRK (.40/.22/.13/.13/.12 @0.75% Bright)",    r_5a, (0.40, 0.22, 0.13, 0.13, 0.12), 0.0075, -0.025, -0.04),
        ("5L+TL_BRK (.40/.20/.13/.13/.14 @1.00% Comp)",      r_5a, (0.40, 0.20, 0.13, 0.13, 0.14), 0.0100, -0.035, -0.05),
        ("4L BASE (.45/.25/.15/.15 @1.00% Comp)",            r_4l, (0.45, 0.25, 0.15, 0.15), 0.0100, -0.035, -0.05),
        ("5L+BEST_SWEEP (.40/.22/.13/.13/.12 @0.75%)",       r_5b, (0.40, 0.22, 0.13, 0.13, 0.12), 0.0075, -0.025, -0.04),
        ("6L+TL+SWEEP (.36/.20/.12/.12/.10/.10 @0.75%)",     r_6l, (0.36, 0.20, 0.12, 0.12, 0.10, 0.10), 0.0075, -0.025, -0.04),
    ]:
        rs = simulate_prop_paths(mat, w, unit_pct=up, compounding=True, daily_stop_pct=ds, dd_throttle_pct=dth)
        print(f"  {nm:50s} | ${rs['roll_med']:6,.0f} ${rs['roll_min']/1e3:3.1f}-{rs['roll_max']/1e3:4.1f}k | ${rs['mc_med']:6,.0f} | {rs['pass8']:5.1f}%  | {rs['p_5d']:4.1f}% {rs['p_stat10']:4.1f}% {rs['p_trail10']:4.1f}%", flush=True)


if __name__ == "__main__":
    main()
