"""Quick Empirical Check: CoinGlass Modified Z-Score (ModZ) + Causal Macro Regime Gate
(Shorts in Bear Breakdown BTC_de233<thr, Longs in Bull Uptrend BTC_de233>0) + Spot-Perp Convergence across IS -> VAL -> FINAL_OOS.
"""
from __future__ import annotations

import math
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.rea_pareto_reversal_frontier import (
    CG_DIR,
    PARQUET,
    PURGE,
    TS_OOS,
    TS_VAL,
    compute_strict_causal_waves,
    enrich_522d_structural_features,
)
from research.rea_redteam_and_spotperp_audit import report_redteam_block
from research.rea_reversal_70wr_lab import sim_5m_exit


def compute_modz_30m(arr: np.ndarray, win: int = 288) -> np.ndarray:
    """Modified Z-score matching CoinGlass Z_Score_Liquidation on causal rolling window."""
    n = len(arr)
    out = np.full(n, np.nan)
    for i in np.flatnonzero(arr > 0):
        if i < win:
            continue
        h = arr[i - win:i]
        med = float(np.median(h))
        mad = float(np.median(np.abs(h - med)))
        if mad > 1e-9:
            out[i] = 0.6745 * (arr[i] - med) / mad
        else:
            p = h[h > 0]
            if len(p) >= 5:
                med_p = float(np.median(p))
                mad_p = max(med_p * 0.5, float(np.median(np.abs(p - med_p))))
                out[i] = 0.6745 * (arr[i] - med_p) / mad_p
    return out


def main() -> None:
    raw = pd.read_parquet(PARQUET)
    df = compute_strict_causal_waves(raw)
    df, aux = enrich_522d_structural_features(df)
    cache5 = aux["cache5"]

    # Compute causal ModZ per sym & attach onto ts_spk
    modz_map: dict[tuple[str, str, int], float] = {}
    for sym in sorted(df["sym"].unique()):
        cg = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet", columns=["ts", "short_liq_usd", "long_liq_usd"]).sort_values("ts").drop_duplicates("ts")
        ts = cg["ts"].to_numpy(np.int64)
        ms = compute_modz_30m(cg["short_liq_usd"].to_numpy(float), 288)
        ml = compute_modz_30m(cg["long_liq_usd"].to_numpy(float), 288)
        for idx_k in range(len(ts)):
            if np.isfinite(ms[idx_k]): modz_map[(sym, "short", int(ts[idx_k]))] = float(ms[idx_k])
            if np.isfinite(ml[idx_k]): modz_map[(sym, "long", int(ts[idx_k]))] = float(ml[idx_k])

    sub30 = df[df["bos_tf"] == "30m"].copy().reset_index(drop=True)
    sub30["mod_z"] = [modz_map.get((str(r["sym"]), str(r["side"]), int(r["ts_spk"])), np.nan) for _, r in sub30.iterrows()]
    sub30["vwap_ext"] = np.where(sub30["side"] == "short", sub30["hi_vwz"], -sub30["lo_vwz"])

    # Compute WIDE_3A + 20bp stress + xt
    xt_std = np.zeros(len(sub30), dtype=np.int64)
    ru20_15 = np.full(len(sub30), np.nan)
    rw3 = np.full(len(sub30), np.nan); rw3_s2 = np.full(len(sub30), np.nan); rw3_20 = np.full(len(sub30), np.nan); xt_w3 = np.zeros(len(sub30), dtype=np.int64)
    for idx, ev in sub30.iterrows():
        c5 = cache5[str(ev["sym"])]; k0 = int(ev["k0_5m"]); at = float(ev["atr30_s"])
        if k0 < 0 or not (at > 0): continue
        ep = float(c5["op5"][k0]); side = str(ev["side"]); is_s = side == "short"
        raw_d = ((ev["hi_spk"] + 0.25 * at) - ep) if is_s else (ep - (ev["lo_spk"] - 0.25 * at))
        d2 = max(2.0 * at, min(4.5 * at, raw_d))
        d3 = max(3.0 * at, raw_d)
        _, xt, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, side, ep + (d2 if is_s else -d2), mode="USER_TRAIL")
        r20, _, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, side, ep + (d2 if is_s else -d2), mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
        w3u, xtw, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, side, ep + (d3 if is_s else -d3), mode="USER_TRAIL")
        w3s, _, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, side, ep + (d3 if is_s else -d3), mode="STRICT_2R")
        w320, _, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, side, ep + (d3 if is_s else -d3), mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
        xt_std[idx] = xt; ru20_15[idx] = r20
        rw3[idx] = w3u; rw3_s2[idx] = w3s; rw3_20[idx] = w320; xt_w3[idx] = xtw
    sub30["xt_std"] = xt_std; sub30["ru20_15"] = ru20_15
    sub30["rw3"] = rw3; sub30["rw3_s2"] = rw3_s2; sub30["rw3_20"] = rw3_20; sub30["xt_w3"] = xt_w3

    print("=== CHECK 1: ULTRA-EXTREME LIQUIDATION (ModZ >= 3/5/10 & LiqZ >= 3.0/3.5/4.0) ON 522D ===", flush=True)
    for sd in ("short", "long"):
        s = sub30[sub30["side"] == sd]
        for lbl, m in [
            (f"{sd.upper()} LiqZ>=3.0", s["liq_z"] >= 3.0),
            (f"{sd.upper()} LiqZ>=3.5", s["liq_z"] >= 3.5),
            (f"{sd.upper()} LiqZ>=4.0", s["liq_z"] >= 4.0),
            (f"{sd.upper()} ModZ>=5.0", s["mod_z"] >= 5.0),
            (f"{sd.upper()} ModZ>=10.0", s["mod_z"] >= 10.0),
            (f"{sd.upper()} TREND + ModZ>=5.0", ((s["d_e233"]<0) if sd=="short" else (s["d_e233"]>0)) & (s["mod_z"] >= 5.0)),
            (f"{sd.upper()} TREND + LiqZ>=3.0 + Wick>=0.4", ((s["d_e233"]<0) if sd=="short" else (s["d_e233"]>0)) & (s["liq_z"] >= 3.0) & (s["spk_wick"] >= 0.40)),
        ]:
            for sp_n, sp_m in [("IS", s["ts_entry"] < TS_VAL), ("VAL+OOS", s["ts_entry"] >= TS_VAL + PURGE)]:
                report_redteam_block(f"{lbl} [{sp_n}]", s[m & sp_m].copy(), r_col="rw3", r2_col="rw3_s2", r20_col="rw3_20", exit_ts_col="xt_w3", m_trials=65)

    print("\n=== CHECK 2: CAUSAL MACRO-REGIME GATED BIDIRECTIONAL ENGINE (SHORTS ONLY IN BEAR BREAKDOWN, LONGS ONLY IN BULL UPTREND, CASH IN CHOP) ===", flush=True)
    # Test non-tuned regime thresholds strictly anchored to BTC_de233 & Asset_EMA233:
    for b_bear in (-3.0, -5.0):
        s_mask = (sub30["side"] == "short") & (sub30["btc_de233"] <= b_bear) & (sub30["d_e233"] < 0) & (sub30["vol_z"] >= 1.0)
        l_mask = (sub30["side"] == "long") & (sub30["btc_de233"] > 0.5) & (sub30["d_e233"] > 0.5) & (sub30["rsi"] > 52.0) & (sub30["oi_chg4"] > 0.0)
        comb = sub30[s_mask | l_mask].copy()
        print(f"\n--- BIDIR_REGIME (Short if BTC_de233<={b_bear:.1f}%+E233<0+V1 | Long if BTC_de233>0.5%+E233>0.5%+RSI52+OI4>0) [WIDE_3A] ---")
        for sp_n, sp_m in [
            ("IS", comb["ts_entry"] < TS_VAL),
            ("VAL", (comb["ts_entry"] >= TS_VAL + PURGE) & (comb["ts_entry"] < TS_OOS)),
            ("FINAL_OOS", comb["ts_entry"] >= TS_OOS + PURGE),
            ("VAL+OOS (NON-IS)", comb["ts_entry"] >= TS_VAL + PURGE),
            ("FULL_522D", np.ones(len(comb), bool)),
        ]:
            report_redteam_block(f"  {sp_n}", comb[sp_m].copy(), r_col="rw3", r2_col="rw3_s2", r20_col="rw3_20", exit_ts_col="xt_w3", m_trials=65)


if __name__ == "__main__":
    main()
