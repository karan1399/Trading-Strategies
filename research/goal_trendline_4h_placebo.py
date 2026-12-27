"""500x Same-Regime Placebo & $5,000 Portfolio Synergy Check for 4H Trendline/Wedge Winners."""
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

from research.goal_final_portfolio_5k_and_verify import cd_dser, stat_line
from research.goal_multidim_grid_matrix import build_tf_bundle, run_cross_tf_cfg
from research.goal_revisit_all_ideas_multidim import build_tf_cache, sim_exit_flex
from research.goal_trendline_wedge_audit import DATA_ROOT, extract_causal_pivots, run_pattern_cfg
from research.opt_4h_breakout_multidim_all33 import ALL33, pack, resample_4h, resample_pre
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import resample_pre_n
from research.sim_5k_25usd_equity import OV25, build_sp_sma2200_raw
from research.sweep_multi_ema_plateau_25a import ema_dist_pct, fetch_pre_30m, sma_dist_pct
from research.test_4h_any_active_liq_watch import run_multiwatch_variant


def cond_placebo(cache: dict[str, Any], df_real: pd.DataFrame, *, ma_key: str, exit_mode: str, max_bars: int, draws: int = 500, seed: int = 42) -> tuple[float, float, float]:
    rng = np.random.default_rng(seed)
    elig: dict[tuple[str, str], np.ndarray] = {}
    for sym in ALL33:
        c = cache[sym]
        mg = c["mas"][ma_key]
        n = len(c["ts"])
        base = (np.arange(n) >= 60) & (np.arange(n) < n - 8) & (c["atr"] > 0) & np.isfinite(mg)
        elig[(sym, "long")] = np.where(base & (mg >= 0.0))[0]
        elig[(sym, "short")] = np.where(base & (mg <= 0.0))[0]
    pairs = [(str(r.sym), str(r.side)) for r in df_real.itertuples() if len(elig[(str(r.sym), str(r.side))]) > 0]
    sn = min(250, len(pairs))
    real_mu = float(df_real["r10"].mean())
    rand_mus = np.empty(draws, dtype=float)
    for b in range(draws):
        idx_pick = rng.choice(len(pairs), size=sn, replace=False)
        acc = []
        for k in idx_pick:
            sym, sd_ = pairs[k]
            c = cache[sym]
            idx_ = int(elig[(sym, sd_)][rng.integers(0, len(elig[(sym, sd_)]))])
            ep_ = float(c["op"][idx_ + 1]); at_ = float(c["atr"][idx_])
            sgn = 1.0 if sd_ == "long" else -1.0
            _, r10_r, _, _ = sim_exit_flex(c["op"], c["hi"], c["lo"], c["cl"], c["ts"], c["fbp"], idx_ + 1, sd_, ep_ - sgn * 3.5 * at_, at_, exit_mode, max_bars=max_bars)
            if np.isfinite(r10_r):
                acc.append(r10_r)
        rand_mus[b] = float(np.mean(acc)) if acc else 0.0
    return float(rand_mus.mean()), float(np.percentile(rand_mus, 95)), float((rand_mus >= real_mu).mean())


def main() -> None:
    raw30, pre30 = {}, {}
    for sym in ALL33:
        d = pd.read_parquet(DATA_ROOT / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "oi_usd"):
            if col not in d.columns:
                d[col] = 0.0 if col != "oi_usd" else np.nan
        raw30[sym] = d
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_pre_30m, sym, 10500): sym for sym in ALL33}
        for fut in concurrent.futures.as_completed(futs):
            pre30[futs[fut]] = fut.result()[1]
    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)
    dates = pd.to_datetime(all_days * 86400, unit="s", utc=True)

    c4 = build_tf_cache(raw30, pre30, mult=8, bar_sec=14400, z_win=36, ma_span=275)
    piv4 = {}
    for sym in ALL33:
        p = resample_pre_n(pre30[sym], 8)
        c4[sym]["mas"] = {"S45d": c4[sym]["sma"], "E233": ema_dist_pct(p, c4[sym]["cl"], 233)}
        c4[sym]["medv20"] = pd.Series(c4[sym]["qv"]).rolling(20, min_periods=10).median().to_numpy()
        piv4[sym] = extract_causal_pivots(c4[sym]["hi"], c4[sym]["lo"], k=3)

    specs = [
        ("4H RISING_WEDGE S45w+V1.25 F3R", "RISING_WEDGE", "S45d", "with_trend", 1.25, 0, False, "FIXED_3R"),
        ("4H TL_BREAK with+V1.25 F2R",      "TL_BREAK",     "S45d", "with_trend", 1.25, 0, False, "FIXED_2R"),
        ("4H TL_BREAK with+LIQ+W9 F2R",     "TL_BREAK",     "S45d", "with_trend", 0.0,  6, True,  "FIXED_2R"),
    ]
    d_map: dict[str, pd.Series] = {}
    print("=== 500x SAME-REGIME PLACEBO AUDIT FOR TOP 4H TRENDLINE / WEDGE PATTERNS ===", flush=True)
    for lbl, pat, mak, tm, vm, lw, w9, exm in specs:
        df_, st = run_pattern_cfg(c4, piv4, all_days, pattern=pat, bar_sec=14400, ma_key=mak, trend_mode=tm, vol_mult=vm, liq_win=lw, w9_flow=w9, sl_mode="atr35", exit_mode=exm, max_bars=120, max_age=140)
        pm, pp95, pp = cond_placebo(c4, df_, ma_key=mak, exit_mode=exm, max_bars=120, draws=500, seed=42)
        p8 = pack(df_, all_days, "r10", "r10", "r20", "xt", max_open=8)
        d_map[lbl] = p8["dser"]
        print(f"  {lbl:34s} | N={st['n']:3d} WR={st['wr']:4.1f}% mu10={st['mu10']:+.3f}R PF={st['pf']:.2f} C8={st['c8']:+.1f}R Sh={st['sh']:+.2f} OOS={st['oo_r']:+.1f}R | Plac={pm:+.3f}R p95={pp95:+.3f}R (p={pp:.4f})", flush=True)

    # Compare vs 4L Prop-Safe
    bnds = {tf: build_tf_bundle(raw30, pre30, tf) for tf in ("4h", "6h")}
    r_l3 = run_cross_tf_cfg(bnds, all_days, liq_tf="4h", brk_tf="4h", ma_key="S45d", vwap_mode="utc", exit_nm="FIXED_3R")
    r_l4 = run_cross_tf_cfg(bnds, all_days, liq_tf="6h", brk_tf="6h", ma_key="S45d", vwap_mode="utc", exit_nm="FIXED_2R")
    sp_25 = build_sp_sma2200_raw(raw30, pre30)
    sp_25 = sp_25[sp_25.sym.isin(OV25)].copy()
    d1_10, _ = cd_dser(sp_25, all_days, 0)
    data4, ma4, z4, atr4 = {}, {}, {}, {}
    for sym in ALL33:
        d4 = resample_4h(raw30[sym]); p4 = resample_pre(pre30[sym])
        hi4, lo4, cl4 = d4["high"].to_numpy(float), d4["low"].to_numpy(float), d4["close"].to_numpy(float)
        data4[sym] = d4
        ma4[sym] = {"S275": sma_dist_pct(p4, cl4, 275)}
        z4[sym] = (fast_posmed_z(d4["short_liq_usd"].to_numpy(float), 36), fast_posmed_z(d4["long_liq_usd"].to_numpy(float), 36))
        atr4[sym] = compute_atr14(hi4, lo4, cl4)
    b4, _ = run_multiwatch_variant(data4, ma4, z4, atr4, all_days, ma_name="S275", dist_thr=0.0, z_thr=1.25, ttl=6, max_rng=5.0, sl_mult=3.5, exit_mode="FIXED_2R", consume_weak_break=True, enforce_vol=True)
    d2_10, _ = cd_dser(b4, all_days, 43200)

    cdf = pd.DataFrame({"L1_SP": d1_10, "L2_CD12": d2_10, "L3_4H_3R": r_l3["dser"], "L4_6H_2R": r_l4["dser"], **d_map})
    print("\n  Daily-R Correlation Matrix:\n" + cdf.corr().round(3).to_string(), flush=True)
    stat_line("4L BASE PROP-SAFE ($15+$4+$3+$3)", 15 * d1_10 + 4 * d2_10 + 3 * r_l3["dser"] + 3 * r_l4["dser"], dates)
    for lbl, dser in d_map.items():
        stat_line(f"5L+$2.5 {lbl[:22]}", 14 * d1_10 + 3 * d2_10 + 2.75 * r_l3["dser"] + 2.75 * r_l4["dser"] + 2.5 * dser, dates)


if __name__ == "__main__":
    main()
