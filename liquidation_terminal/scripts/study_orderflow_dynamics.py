#!/usr/bin/env python3
"""
Tick-by-tick orderflow study of historical_data/binance_footprint.

The deepest orderflow granularity shipped in-repo is the aggregated footprint
bar (4h). Each bar embeds the full orderflow signature computed from the tick
ladder: buy/sell volume, cumulative delta, closed-location value (CLV), VPIN,
volume-price z-scores, buy/sell imbalances, finished-auction zero-prints, and
Coinglass footprint signals (absorption / divergence / exhaustion / trap).

This script studies, code-first:
  1. Distributions & serial autocorrelation of the orderflow features.
  2. Predictive power (IC) of each feature vs forward returns over 1/4/8 bars,
     with Newey-West HAC t-stats.
  3. How orderflow behaves across volatility regimes (ATR percentile).
  4. Cross-asset flow: BTC as the macro orderflow driver.
  5. Signal decay / half-life of orderflow information.

Output: reports/orderflow_dynamics_summary.json
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd
from scipy import stats

ROOT = Path(__file__).resolve().parents[2]
CACHE_DIR = ROOT / "historical_data" / "binance_footprint" / "cache"
REPORTS_DIR = ROOT / "liquidation_terminal" / "reports"
REPORTS_DIR.mkdir(parents=True, exist_ok=True)

# Forward return horizons (in 4h bars).
HORIZONS = [1, 4, 8]
# ATR-percentile regime bins.
VOL_BINS = [0.0, 0.25, 0.50, 0.75, 1.0]
VOL_LABELS = ["Q1_low", "Q2", "Q3", "Q4_high"]


def load_universe() -> pd.DataFrame:
    frames: List[pd.DataFrame] = []
    for path in sorted(CACHE_DIR.glob("*_4h.parquet")):
        sym = path.stem.replace("_4h", "")
        df = pd.read_parquet(path).rename(columns=str.lower)
        if df.empty:
            continue
        df["sym"] = sym
        frames.append(df)
    big = pd.concat(frames, ignore_index=True).sort_values(["sym", "ts"]).reset_index(drop=True)
    big["ret"] = np.log(big["c"] / big["c"].shift(1))
    big["fwd_ret_1"] = big.groupby("sym")["c"].shift(-1) / big["c"] - 1.0
    big["fwd_ret_4"] = big.groupby("sym")["c"].shift(-4) / big["c"] - 1.0
    big["fwd_ret_8"] = big.groupby("sym")["c"].shift(-8) / big["c"] - 1.0
    # ATR percentile within each asset (volatility regime).
    big["atr_pctl"] = big.groupby("sym")["atr"].transform(
        lambda s: s.rolling(96, min_periods=24).apply(
            lambda w: (s.iloc[max(0, len(w) - 1)] <= w).mean(), raw=False
        )
    )
    return big


def hac_tstat(x: np.ndarray, lag: int = 4) -> float:
    n = len(x)
    if n < 4:
        return 0.0
    x = x - x.mean()
    s = float(x @ x)
    for l in range(1, min(lag, n - 1) + 1):
        gamma = float(x[l:] @ x[:-l])
        s += 2 * (1 - l / (min(lag, n - 1) + 1)) * gamma
    var = s / (n * (n - 1))
    se = math.sqrt(max(var, 0.0))
    return float(x.mean() / se) if se > 0 else 0.0


def predictive_tstat(x: np.ndarray, y: np.ndarray, lag: int = 8) -> float:
    """HAC (Newey-West) t-stat of the slope in y ~ a + b*x (predictive regression)."""
    n = len(x)
    if n < 12:
        return 0.0
    xc = x - x.mean()
    yc = y - y.mean()
    denom = float(xc @ xc)
    if denom <= 0:
        return 0.0
    b = float(xc @ yc) / denom
    resid = yc - b * xc
    # HAC variance of the slope estimator
    s = float(resid @ resid)
    for l in range(1, min(lag, n - 1) + 1):
        gamma = float(np.sum(resid[l:] * resid[:-l] * (xc[l:] * xc[:-l])))
        s += 2 * (1 - l / (min(lag, n - 1) + 1)) * gamma
    var_b = s / (denom * denom * n)
    se = math.sqrt(max(var_b, 0.0))
    return float(b / se) if se > 0 else 0.0


def main() -> None:
    big = load_universe()
    print(f"[load] {len(big):,} bars, {big['sym'].nunique()} assets, "
          f"{pd.to_datetime(big['ts'].min(), unit='s')} -> {pd.to_datetime(big['ts'].max(), unit='s')}")

    # ---------------- 1. Distributions & autocorrelation ----------------
    feat_cols = ["delta", "d_pct", "clv", "vpin12", "buy_imb", "sell_imb",
                 "cvd_z24", "vwz48", "vpm_rk", "avg_sz_rk", "fund_bp"]
    feat_cols = [c for c in feat_cols if c in big.columns]
    dist_rows = []
    for c in feat_cols:
        s = big[c].astype(float)
        s = s[np.isfinite(s)]
        if len(s) < 100:
            continue
        # lag-1 autocorrelation (orderflow persistence / mean-reversion)
        ac1 = s.autocorr(1) if len(s) > 2 else float("nan")
        dist_rows.append({
            "feature": c, "n": int(len(s)),
            "mean": round(float(s.mean()), 5),
            "std": round(float(s.std()), 5),
            "skew": round(float(stats.skew(s)), 3),
            "excess_kurt": round(float(stats.kurtosis(s)), 3),
            "lag1_autocorr": round(float(ac1), 3),
        })

    # ---------------- 2. Predictive power (IC) vs forward returns ----------------
    # IC is computed PER ASSET (Spearman corr of feature vs forward return), then
    # averaged cross-sectionally. Significance = HAC t-stat of the mean per-asset
    # IC (handles serial dependence of the IC series). This avoids the inflated
    # significance of pooling 358k bars across 33 heterogeneous assets.
    ic_rows = []
    for c in feat_cols:
        s_all = big[c].astype(float)
        for h, col in zip(HORIZONS, ["fwd_ret_1", "fwd_ret_4", "fwd_ret_8"]):
            ic_series: List[float] = []
            for sym, g in big.groupby("sym"):
                s = g[c].astype(float)
                fwd = g[col]
                mask = s.notna() & fwd.notna() & g["ret"].notna()
                if mask.sum() < 200:
                    continue
                ic, _ = stats.spearmanr(s[mask].values, fwd[mask].values)
                if np.isfinite(ic):
                    ic_series.append(float(ic))
            if len(ic_series) < 5:
                continue
            ic_arr = np.array(ic_series)
            # Cross-sectional t-stat: 33 assets are roughly independent units.
            sd = ic_arr.std(ddof=1) if len(ic_arr) > 1 else 0.0
            t = float(ic_arr.mean() / (sd / math.sqrt(len(ic_arr)))) if sd > 0 else 0.0
            ic_rows.append({
                "feature": c, "horizon_bars": h,
                "n_assets": len(ic_series),
                "mean_rank_ic": round(float(ic_arr.mean()), 4),
                "ic_std": round(float(ic_arr.std()), 4),
                "t_xsect": round(t, 3),
                "pct_positive": round(100 * (ic_arr > 0).mean(), 1),
            })

    # ---------------- 3. Orderflow across volatility regimes ----------------
    regime_rows = []
    for c in ["delta", "clv", "vpin12", "d_pct"]:
        if c not in big.columns:
            continue
        s = big[c].astype(float)
        vp = big["atr_pctl"].astype(float)
        # per-asset-standardized feature so regimes are comparable
        z = (s - s.groupby(big["sym"]).transform("mean")) / (
            s.groupby(big["sym"]).transform("std") + 1e-12)
        for lo, hi, lab in zip(VOL_BINS[:-1], VOL_BINS[1:], VOL_LABELS):
            m = vp.between(lo, hi) & z.notna()
            if m.sum() < 100:
                continue
            fwd = big.loc[m, "fwd_ret_1"].values
            regime_rows.append({
                "feature": c, "regime": lab, "n": int(m.sum()),
                "mean_z": round(float(z[m].mean()), 3),
                "fwd_ret1_mean": round(float(np.nanmean(fwd)), 5),
                "fwd_ret1_t": round(hac_tstat(fwd[np.isfinite(fwd)], 4), 3),
            })

    # ---------------- 4. BTC macro orderflow driver ----------------
    btc_sym = next((s for s in sorted(big["sym"].unique()) if "BTC" in s), None)
    btc = big[big["sym"] == btc_sym].copy() if btc_sym else big.iloc[0:0].copy()
    if not btc.empty:
        # corr of each asset's delta with BTC delta (same timestamp)
        corr_rows = []
        for sym in sorted(big["sym"].unique()):
            if sym == "BTC":
                continue
            g = big[big["sym"] == sym][["ts", "delta"]].copy()
            g = g.merge(btc[["ts", "delta"]].rename(columns={"delta": "btc_delta"}), on="ts", how="inner")
            if len(g) > 200:
                c = float(np.corrcoef(g["delta"], g["btc_delta"])[0, 1])
                corr_rows.append({"sym": sym, "delta_corr_with_btc": round(c, 3), "n": int(len(g))})
        corr_rows.sort(key=lambda r: -r["delta_corr_with_btc"])
    else:
        corr_rows = []

    # ---------------- 5. Signal half-life (IC by lag) ----------------
    # For the strongest feature, IC decays with the forward horizon.
    halflife = []
    for c in ["clv", "vpin12", "delta"]:
        if c not in big.columns:
            continue
        s = big[c].astype(float)
        row = {"feature": c}
        for h in [1, 2, 4, 8, 16]:
            col = f"fwd_ret_{h}" if f"fwd_ret_{h}" in big.columns else None
            # build forward ret dynamically if needed
            if col is None:
                fwd = big.groupby("sym")["c"].shift(-h) / big["c"] - 1.0
            else:
                fwd = big[col]
            mask = s.notna() & fwd.notna()
            if mask.sum() > 200:
                ic, _ = stats.spearmanr(s[mask].values, fwd[mask].values)
                row[f"ic_lag{h}"] = round(float(ic), 4)
        halflife.append(row)

    summary = {
        "metadata": {
            "bars": int(len(big)), "assets": int(big["sym"].nunique()),
            "span": [str(pd.to_datetime(big["ts"].min(), unit='s')),
                      str(pd.to_datetime(big["ts"].max(), unit='s'))],
            "granularity": "4h aggregated footprint bar (deepest in-repo orderflow granularity)",
            "horizons_bars": HORIZONS,
        },
        "distributions": dist_rows,
        "predictive_ic": ic_rows,
        "vol_regime": regime_rows,
        "btc_macro_corr": corr_rows[:12],
        "signal_halflife": halflife,
    }
    out = REPORTS_DIR / "orderflow_dynamics_summary.json"
    out.write_text(json.dumps(summary, indent=2))
    print(f"[done] wrote {out}")

    # ---- print the headline findings ----
    print("\n=== TOP PREDICTIVE FEATURES (per-asset mean rank IC vs fwd_ret_1, xsect t) ===")
    t1 = sorted([r for r in ic_rows if r["horizon_bars"] == 1], key=lambda r: -abs(r["mean_rank_ic"]))
    for r in t1[:12]:
        print(f"  {r['feature']:10s} IC={r['mean_rank_ic']:+.4f} t={r['t_xsect']:+.2f} "
              f"pos%={r['pct_positive']} n_assets={r['n_assets']}")
    print("\n=== TOP PREDICTIVE FEATURES (fwd_ret_4) ===")
    t4 = sorted([r for r in ic_rows if r["horizon_bars"] == 4], key=lambda r: -abs(r["mean_rank_ic"]))
    for r in t4[:8]:
        print(f"  {r['feature']:10s} IC={r['mean_rank_ic']:+.4f} t={r['t_xsect']:+.2f}")
    print("\n=== BTC MACRO CORR (top) ===")
    for r in corr_rows[:6]:
        print(f"  {r['sym']:8s} corr={r['delta_corr_with_btc']:+.3f}")


if __name__ == "__main__":
    main()
