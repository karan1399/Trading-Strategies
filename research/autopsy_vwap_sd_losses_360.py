"""360-Degree Losing-Trade Autopsy & Loss-Avoidance Study: VWAP ± k·SD Liquidation Breakouts (ALL33, 542d).

Answers:
  1. WHEN do trades start losing? (MFE before SL, bars-to-SL, session UTC, weekday/wknd, calendar quarters/months, BTC regime)
  2. IN WHICH CONDITIONS do they lose? (IS vs OOS verified bucketed WR, PF, RawMu, R20Mu across 15+ failure axes:
     VWAP σ extension, ATR percentile, spike close location/rejection, spike range%, breakout vol ratio,
     breakout taker delta, OI change, spot-vs-fut premium, funding, BTC 7d CVD, BTC SMA2200, MA dist, asset bleeders)
  3. HOW can losing trades be avoided WITHOUT curve-fitting?
     Each avoidance filter is tested individually AND combined, showing:
       - Losses avoided vs Winners sacrificed
       - IS / VA / OO / DC deltas, RawMu, R20Mu, C8 DD, Sharpe, DSR
     Only rules with SAME sign in BOTH IS and OOS are promoted!
ZERO mutations to live :3058.
"""
from __future__ import annotations

import math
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

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA_OI_DIR, OV19
from research.opt_4h_breakout_multidim_all33 import pack
from research.rea_vwap_sd_liq_breakout_360 import (
    ALL33, compute_utc_vwap_z, extract_multiwatch_tf, resample_pre_n, resample_tf,
)
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, fetch_pre_30m


def sim_trade_path(op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, ts: np.ndarray, fbp: np.ndarray,
                   ei: int, side: str, sl_px: float, rt_bp: float = 10.0, max_bars: int = 240) -> dict[str, Any]:
    """Trace exact MFE, MAE, bars-to-exit, and instant-stop flag for a FIXED_2R trade."""
    sgn = 1.0 if side == "long" else -1.0
    ep = float(op[ei])
    risk = (ep - sl_px) * sgn
    if risk <= 1e-12:
        return {"r10": np.nan, "mfe_r": 0.0, "mae_r": 0.0, "bars": 0, "reason": "BAD"}
    tp_px = ep + sgn * 2.0 * risk
    end_i = min(len(ts) - 1, ei + max_bars - 1)
    mfe_r = 0.0; mae_r = 0.0; fund_bp = 0.0
    hit_be1 = False; hit_15 = False; hit_05 = False
    reason = "TIME"
    exit_px = float(cl[end_i]); bars = end_i - ei + 1
    for k in range(ei, end_i + 1):
        if int(ts[k]) % 28800 == 0 and np.isfinite(fbp[k]):
            fund_bp += float(fbp[k])
        bh, bl = float(hi[k]), float(lo[k])
        adv_r = ((ep - bh) if sgn < 0 else (bl - ep)) / risk
        fav_r = ((ep - bl) if sgn < 0 else (bh - ep)) / risk
        if adv_r < mae_r: mae_r = adv_r
        if (sgn > 0 and bl <= sl_px) or (sgn < 0 and bh >= sl_px):
            exit_px = sl_px; bars = k - ei + 1; reason = "SL"; break
        if fav_r > mfe_r: mfe_r = fav_r
        if mfe_r >= 0.5: hit_05 = True
        if mfe_r >= 1.0: hit_be1 = True
        if mfe_r >= 1.5: hit_15 = True
        if (sgn > 0 and bh >= tp_px) or (sgn < 0 and bl <= tp_px):
            exit_px = tp_px; bars = k - ei + 1; reason = "TP"; break
    gross_r = (exit_px - ep) * sgn / risk
    fee_r = (rt_bp / 10000.0) * ep / risk
    fund_r = sgn * (fund_bp / 10000.0) * ep / risk
    return {
        "r10": float(gross_r - fee_r - fund_r), "mfe_r": float(mfe_r), "mae_r": float(mae_r),
        "bars": int(bars), "reason": reason,
        "hit_05": hit_05, "hit_10": hit_be1, "hit_15": hit_15,
    }


def bucket_table(df: pd.DataFrame, col: str, bins: list[tuple[str, Any]], label: str) -> None:
    print(f"\n  --- {label} ---")
    print(f"  {'Bucket':20s} | {'n':>4} {'WR':>5} {'μ10':>6} {'μ20':>6} {'PF':>4} | {'IS μ':>6} {'OO μ':>6} {'SAME':>4} | {'Loss%':>5}")
    print("  " + "-" * 92)
    is_m = df["ts_entry"] < TS_OOS
    oo_m = df["ts_entry"] >= TS_OOS + PURGE
    tot_losses = max(1, int((df["r10"] <= 0).sum()))
    base_mu = float(df["r10"].mean())
    for bn, mask in bins:
        sub = df[mask]
        if len(sub) < 25:
            continue
        r = sub["r10"].to_numpy(float); r20 = sub["r20"].to_numpy(float)
        pf = r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum()))
        ri = df[mask & is_m]["r10"].mean() if (mask & is_m).sum() >= 10 else np.nan
        ro = df[mask & oo_m]["r10"].mean() if (mask & oo_m).sum() >= 10 else np.nan
        same = "YES" if (np.isfinite(ri) and np.isfinite(ro) and np.sign(ri - base_mu) == np.sign(ro - base_mu)) else "no"
        lshare = 100.0 * (r <= 0).sum() / tot_losses
        print(f"  {bn:20s} | {len(r):4d} {100*(r>0).mean():4.1f}% {r.mean():+6.3f} {r20.mean():+6.3f} {pf:4.2f} | {ri:+6.3f} {ro:+6.3f} {same:>4} | {lshare:4.1f}%")


def run_autopsy_tf(name: str, df: pd.DataFrame, cache_tf: dict[str, Any], all_days: np.ndarray,
                   bar_sec: int, sl_mult: float, max_bars: int) -> None:
    print(f"\n==========================================================================================")
    print(f"AUTOPSY: {name} (RawN={len(df):,}, 10bp WR={100*(df.r10>0).mean():.1f}%, μ10={df.r10.mean():+.3f}R, μ20={df.r20.mean():+.3f}R)")
    print(f"==========================================================================================")

    # Trace path metrics (MFE, bars-to-SL, instant fakeouts)
    paths = []
    for rw in df.itertuples(index=False):
        c = cache_tf[rw.sym]
        k_entry = int(np.searchsorted(c["ts"], rw.ts_entry))
        if k_entry >= len(c["ts"]) - 1 or k_entry < 1:
            paths.append({"mfe_r": np.nan, "mae_r": np.nan, "bars": 0, "reason": "BAD", "hit_05": False, "hit_10": False, "hit_15": False})
            continue
        sgn = 1.0 if rw.side == "long" else -1.0
        ep = float(c["op"][k_entry])
        sl_px = ep - sgn * (rw.risk_pct / 100.0 * ep)
        paths.append(sim_trade_path(c["op"], c["hi"], c["lo"], c["cl"], c["ts"], c["fbp"], k_entry, rw.side, sl_px, rt_bp=10.0, max_bars=max_bars))
    P = pd.DataFrame(paths)
    X = pd.concat([df.reset_index(drop=True), P.drop(columns=["r10"])], axis=1)
    X["hr"] = (X["ts_entry"] % 86400) // 3600
    X["dow"] = pd.to_datetime(X["ts_entry"], unit="s", utc=True).dt.dayofweek
    X["qtr"] = pd.to_datetime(X["xt"], unit="s", utc=True).dt.to_period("Q").astype(str)

    losses = X[X["r10"] <= 0]
    wins = X[X["r10"] > 0]
    print("\n=== A. LOSS ANATOMY (WHEN & HOW TRADES FAIL) ===")
    print(f"  Wins: {len(wins):,} (avg {wins['bars'].mean():.1f}b = {wins['bars'].mean()*bar_sec/3600:.1f}h) | Losses: {len(losses):,} (avg {losses['bars'].mean():.1f}b = {losses['bars'].mean()*bar_sec/3600:.1f}h)")
    print(f"  Exit reasons: {X['reason'].value_counts().to_dict()}")
    print(f"  Instant SL (<=2b): {100*(losses['bars']<=2).mean():.1f}% of losses | <=4b: {100*(losses['bars']<=4).mean():.1f}% | <=8b: {100*(losses['bars']<=8).mean():.1f}%")
    print(f"  Giveback losses (hit MFE BEFORE SL):")
    print(f"    Reached +0.5R then stopped: {int(losses['hit_05'].sum()):4d} ({100*losses['hit_05'].mean():.1f}% of losses)")
    print(f"    Reached +1.0R then stopped: {int(losses['hit_10'].sum()):4d} ({100*losses['hit_10'].mean():.1f}% of losses) -> BE@1R risk check!")
    print(f"    Reached +1.5R then stopped: {int(losses['hit_15'].sum()):4d} ({100*losses['hit_15'].mean():.1f}% of losses) -> BE@1.5R risk check!")
    print(f"  Median MFE on losses: {losses['mfe_r'].median():.2f}R | Winners MAE p90: {wins['mae_r'].quantile(0.10):.2f}R")

    # Side & Quarter check
    print("\n  --- Side & Quarters ---")
    for sd_ in ("long", "short"):
        xs = X[X.side == sd_]
        print(f"    {sd_.upper():5s}: n={len(xs):4d} WR={100*(xs.r10>0).mean():4.1f}% μ10={xs.r10.mean():+.3f}R μ20={xs.r20.mean():+.3f}R Tot={xs.r10.sum():+6.1f}R")
    for q in sorted(X["qtr"].unique()):
        xq = X[X.qtr == q]
        print(f"    {q}: n={len(xq):4d} WR={100*(xq.r10>0).mean():4.1f}% μ10={xq.r10.mean():+.3f}R Tot={xq.r10.sum():+6.1f}R")

    # B. Multi-axis failure buckets (IS vs OO same sign check!)
    print("\n=== B. CONDITION BUCKETS (IS vs OO CONSISTENCY) ===")
    bucket_table(X, "hr", [
        ("Asia  00-06Z", X.hr.between(0, 6)),
        ("EU    07-13Z", X.hr.between(7, 13)),
        ("NY    14-20Z", X.hr.between(14, 20)),
        ("Late  21-23Z", X.hr.between(21, 23)),
        ("Weekend",      X.dow >= 5),
        ("Weekday",      X.dow < 5),
    ], "Session UTC & Weekend")

    bucket_table(X, "sp_vz_al", [
        ("VWAP [1.0, 1.5)σ", (X.sp_vz_al >= 1.0) & (X.sp_vz_al < 1.5)),
        ("VWAP [1.5, 2.0)σ", (X.sp_vz_al >= 1.5) & (X.sp_vz_al < 2.0)),
        ("VWAP [2.0, 2.5)σ", (X.sp_vz_al >= 2.0) & (X.sp_vz_al < 2.5)),
        ("VWAP >= 2.5σ",     X.sp_vz_al >= 2.5),
    ], "Spike VWAP σ Extension")

    bucket_table(X, "atrp_60", [
        ("ATRp <= 0.25 (low)", X.atrp_60 <= 0.25),
        ("ATRp (0.25, 0.50]",  (X.atrp_60 > 0.25) & (X.atrp_60 <= 0.50)),
        ("ATRp (0.50, 0.75]",  (X.atrp_60 > 0.50) & (X.atrp_60 <= 0.75)),
        ("ATRp > 0.75 (hot)",  X.atrp_60 > 0.75),
    ], "Volatility Regime (ATR Percentile 60b)")

    bucket_table(X, "vol_rat", [
        ("vol <= 1.0x (weak)", X.vol_rat <= 1.0),
        ("vol (1.0, 1.25]x",   (X.vol_rat > 1.0) & (X.vol_rat <= 1.25)),
        ("vol (1.25, 1.75]x",  (X.vol_rat > 1.25) & (X.vol_rat <= 1.75)),
        ("vol > 1.75x (surge)", X.vol_rat > 1.75),
    ], "Breakout Vol / Spike Vol")

    bucket_table(X, "d_cf_al", [
        ("Delta < -5% (trap!)", X.d_cf_al < -5.0),
        ("Delta [-5, 0)%",      (X.d_cf_al >= -5.0) & (X.d_cf_al < 0.0)),
        ("Delta [0, +10)%",     (X.d_cf_al >= 0.0) & (X.d_cf_al < 10.0)),
        ("Delta >= +10%",       X.d_cf_al >= 10.0),
    ], "Breakout Bar Aligned Taker Delta %")

    bucket_table(X, "sp_cl_loc_al", [
        ("ClLoc < 0.35 (rej!)", X.sp_cl_loc_al < 0.35),
        ("ClLoc [0.35, 0.65)",  (X.sp_cl_loc_al >= 0.35) & (X.sp_cl_loc_al < 0.65)),
        ("ClLoc >= 0.65 (str)", X.sp_cl_loc_al >= 0.65),
    ], "Spike Candle Close Location (Aligned)")

    bucket_table(X, "oi_c4_cf", [
        ("OI4 < -1.0% (flush)", X.oi_c4_cf < -1.0),
        ("OI4 [-1.0, 0.0)%",    (X.oi_c4_cf >= -1.0) & (X.oi_c4_cf < 0.0)),
        ("OI4 [0.0, +1.0)%",    (X.oi_c4_cf >= 0.0) & (X.oi_c4_cf < 1.0)),
        ("OI4 >= +1.0% (build)", X.oi_c4_cf >= 1.0),
    ], "Breakout 4-Bar OI Change %")

    bucket_table(X, "oi_c1d", [
        ("OI1d < 0% (delev)",   X.oi_c1d < 0.0),
        ("OI1d [0, +5)%",       (X.oi_c1d >= 0.0) & (X.oi_c1d < 5.0)),
        ("OI1d >= +5% (crowded)", X.oi_c1d >= 5.0),
    ], "Breakout 24h OI Change %")

    bucket_table(X, "b_fcvd7d_al", [
        ("BTC FCVD7D < -1%",    X.b_fcvd7d_al < -1.0),
        ("BTC FCVD7D [-1, 0)%", (X.b_fcvd7d_al >= -1.0) & (X.b_fcvd7d_al < 0.0)),
        ("BTC FCVD7D [0, +1)%", (X.b_fcvd7d_al >= 0.0) & (X.b_fcvd7d_al < 1.0)),
        ("BTC FCVD7D >= +1%",   X.b_fcvd7d_al >= 1.0),
    ], "BTC 7d Futures CVD Alignment")

    ma_k = "a_S2200" if "a_S2200" in X.columns else "a_S275"
    bma_k = "b_S2200" if "b_S2200" in X.columns else "b_S275"
    bucket_table(X, ma_k, [
        ("COUNTER macro SMA!", X[ma_k] < 0.0),
        ("Macro SMA [0, 5)%",  (X[ma_k] >= 0.0) & (X[ma_k] < 5.0)),
        ("Macro SMA [5, 12)%", (X[ma_k] >= 5.0) & (X[ma_k] < 12.0)),
        ("Macro SMA >= 12%",   X[ma_k] >= 12.0),
    ], f"Asset vs Macro {ma_k[2:]} (45.8d)")

    bucket_table(X, bma_k, [
        ("BTC COUNTER SMA!",   X[bma_k] < 0.0),
        ("BTC SMA [0, 5)%",    (X[bma_k] >= 0.0) & (X[bma_k] < 5.0)),
        ("BTC SMA >= 5%",      X[bma_k] >= 5.0),
    ], f"BTC vs Macro {bma_k[2:]} (45.8d)")

    bucket_table(X, "rng_pct", [
        ("rng <= 1.0%",        X.rng_pct <= 1.0),
        ("rng (1.0, 2.0]%",    (X.rng_pct > 1.0) & (X.rng_pct <= 2.0)),
        ("rng (2.0, 3.5]%",    (X.rng_pct > 2.0) & (X.rng_pct <= 3.5)),
        ("rng (3.5, 5.0]%",    (X.rng_pct > 3.5) & (X.rng_pct <= 5.0)),
    ], "Spike Candle Range %")

    bucket_table(X, "age", [
        ("age = 1 bar",        X.age == 1),
        ("age = 2 bars",       X.age == 2),
        ("age = 3-4 bars",     X.age.between(3, 4)),
        ("age = 5-6 bars",     X.age.between(5, 6)),
    ], "Bars From Spike To Breakout")

    # Asset bleeders (top 5 & bottom 5)
    sym_st = []
    for sym in sorted(X["sym"].unique()):
        xs = X[X.sym == sym]
        if len(xs) >= 10:
            sym_st.append((sym, len(xs), 100*(xs.r10>0).mean(), xs.r10.mean(), xs.r10.sum()))
    sym_st.sort(key=lambda z: z[4])
    print("\n  --- Asset Bleeders (Worst 6) & Leaders (Best 6) ---")
    print("    WORST: " + ", ".join(f"{s}({n}t {wr:.0f}% {t:+.1f}R)" for s, n, wr, m, t in sym_st[:6]))
    print("    BEST : " + ", ".join(f"{s}({n}t {wr:.0f}% {t:+.1f}R)" for s, n, wr, m, t in sym_st[-6:][::-1]))

    # C. Causal Loss-Avoidance Ablation
    print("\n=== C. CAUSAL LOSS-AVOIDANCE ABLATION (LOSSES CUT vs WINS LOST) ===")
    print(f"  {'Avoidance Rule':34s} | {'n':>4} {'CutL':>4} {'CutW':>4} {'μ10':>6} {'μ20':>6} {'C8':>6} {'DD8':>5} {'Sh8':>5} {'Q+':>3} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4}")
    print("  " + "-" * 130)
    tot_l = int((X.r10 <= 0).sum()); tot_w = int((X.r10 > 0).sum())
    rules = [
        ("BASE (no filter)",                   pd.Series(True, index=X.index)),
        ("+ Avoid COUNTER macro SMA (AST>=0)", X[ma_k] >= 0.0),
        ("+ Avoid COUNTER BTC SMA   (BTC>=0)", X[bma_k] >= 0.0),
        ("+ Avoid BTC FCVD7D < 0 (aligned)",   X.b_fcvd7d_al >= 0.0),
        ("+ Avoid NY session (14-20Z)",        X.is_ny == 0),
        ("+ Avoid Weak Vol (vol_cf <= vol_sp)", X.vol_rat > 1.0),
        ("+ Avoid Neg Delta (d_cf_al < 0)",    X.d_cf_al >= 0.0),
        ("+ Avoid Rej Spike (ClLoc < 0.35)",   X.sp_cl_loc_al >= 0.35),
        ("+ Avoid Cold ATR (ATRp <= 0.25)",    X.atrp_60 > 0.25),
        ("+ Avoid Hot ATR  (ATRp > 0.75)",     X.atrp_60 <= 0.75),
        ("+ Avoid Extreme VWAP (>= 2.5σ)",     X.sp_vz_al < 2.5),
        ("+ Avoid Deep OI Flush (oi_c4<-1%)",  X.oi_c4_cf >= -1.0),
        ("+ Avoid Late Age (age <= 3)",        X.age <= 3),
        ("+ SHORT only",                       X.side == "short"),
        ("+ COMBO1: SMA>=0 + B_F7>=0 + noNY",  (X[ma_k] >= 0.0) & (X.b_fcvd7d_al >= 0.0) & (X.is_ny == 0)),
        ("+ COMBO2: COMBO1 + vol>sp + d_al>=0",(X[ma_k] >= 0.0) & (X.b_fcvd7d_al >= 0.0) & (X.is_ny == 0) & (X.vol_rat > 1.0) & (X.d_cf_al >= 0.0)),
        ("+ COMBO3: COMBO1 + ClLoc>=.35 + <2.5σ",(X[ma_k] >= 0.0) & (X.b_fcvd7d_al >= 0.0) & (X.is_ny == 0) & (X.sp_cl_loc_al >= 0.35) & (X.sp_vz_al < 2.5)),
        ("+ COMBO4: SHORT + SMA>=0 + vol>sp",  (X.side == "short") & (X[ma_k] >= 0.0) & (X.vol_rat > 1.0)),
        ("+ COMBO5: SHORT + BTC_SMA>=0 + B_F7", (X.side == "short") & (X[bma_k] >= 0.0) & (X.b_fcvd7d_al >= 0.0)),
    ]
    for rn, m in rules:
        sub = X[m]
        if len(sub) < 20:
            continue
        cut_l = tot_l - int((sub.r10 <= 0).sum())
        cut_w = tot_w - int((sub.r10 > 0).sum())
        p8 = pack(sub, all_days, "r10", "r4", "r20", "xt", max_open=8)
        print(f"  {rn:34s} | {len(sub):4d} {cut_l:4d} {cut_w:4d} {sub.r10.mean():+6.3f} {sub.r20.mean():+6.3f} {p8['t10']:+6.1f} {p8['dd']:5.1f} {p8['sh']:+5.2f} {p8['qp']:>3} | {p8['is']:+5.1f} {p8['va']:+5.1f} {p8['oo']:+5.1f} {p8['dc']:+4.1f}")


def main() -> None:
    print("Loading ALL33 30m parquets & pre-seed history...", flush=True)
    raw30: dict[str, pd.DataFrame] = {}
    pre30: dict[str, np.ndarray] = {}
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp"):
            if col not in df.columns: df[col] = 0.0
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        raw30[sym] = df
        pre30[sym] = build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=4000)[1]

    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)
    ma30 = [("E233", "e", 233), ("S2200", "s", 2200)]
    ma4h = [("E144", "e", 144), ("S275", "s", 275)]

    # 1. User's 30m EMA233 VWAP ±1.0 SD (V0 so we can inspect weak-vol vs strong-vol losses!)
    df30, c30 = extract_multiwatch_tf(
        raw30, pre30, mult=1, bar_sec=1800, z_win=288, z_min=1.25, vwap_k=1.0, vwap_kind="utc",
        ma_specs=ma30, ttl=6, max_rng=5.0, consume_weak_break=True, enforce_vol=False,
        sl_mult=3.0, exit_mode="FIXED_2R", ma_gate_col="a_E233", max_bars_hold=240, collect_feats=True,
    )
    run_autopsy_tf("30m EMA233 · UTC VWAP ±1.0σ · z>1.25 · 3.0A_2R (V0)", df30, c30, all_days, 1800, 3.0, 240)

    # 2. 4H S275 VWAP ±1.0 SD (also inspect HTF losses cleanly!)
    df4h, c4h = extract_multiwatch_tf(
        raw30, pre30, mult=8, bar_sec=14400, z_win=36, z_min=1.25, vwap_k=1.0, vwap_kind="utc",
        ma_specs=ma4h, ttl=6, max_rng=5.0, consume_weak_break=True, enforce_vol=False,
        sl_mult=3.5, exit_mode="FIXED_2R", ma_gate_col="a_S275", max_bars_hold=120, collect_feats=True,
    )
    run_autopsy_tf("4H SMA275 · UTC VWAP ±1.0σ · z>1.25 · 3.5A_2R (V0)", df4h, c4h, all_days, 14400, 3.5, 120)


if __name__ == "__main__":
    main()
