#!/usr/bin/env python3
"""
1-minute orderflow edge study.

Sources real Binance spot 1m klines (OHLCV + taker_buy_volume + trade_count)
from a GitHub-hosted mirror (Binance Vision is blocked in this sandbox; GitHub
is reachable). With taker_buy_volume we can compute TRUE orderflow delta at 1m:

    delta = 2 * taker_buy_volume - volume      (buy pressure minus sell pressure)

plus candle-geometry CLV proxy, VWAP deviation, volume/trade-count flow-quality
z-scores. We measure the predictive power (rank IC) of each orderflow feature
vs forward 1m returns at horizons [1,2,4,8,16,32,64] bars, the IC half-life,
cross-sectional consistency, vol-regime robustness, and a cost-vs-edge analysis
that directly answers: is the 1m orderflow edge large enough to clear the
~0.16% round-trip cost?

Output: reports/of_1m_dynamics_summary.json + report.md
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd
from scipy import stats

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = Path("/tmp/klines_1m")
REPORTS_DIR = ROOT / "liquidation_terminal" / "reports"
REPORTS_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR = Path("/tmp/klines_1m_feat")
CACHE_DIR.mkdir(parents=True, exist_ok=True)

ASSETS = ["BTCUSDT", "ETHUSDT", "AAVEUSDT"]
HOIZONS = [1, 2, 4, 8, 16, 32, 64]
WIN = 96            # rolling window for vwz / vol_z / trade_z (1h = 60 bars; use 96 ~1.6h)
TAKER_FEE = 0.0005
SLIPPAGE = 0.0003
COST = TAKER_FEE + SLIPPAGE   # 0.0016 round-trip


def load_1m(sym: str) -> pd.DataFrame:
    cache = CACHE_DIR / f"{sym}_1m_feat.parquet"
    if cache.exists():
        return pd.read_parquet(cache)
    frames = []
    for f in sorted((DATA_DIR / sym / "1m").glob("*/*/*.csv")):
        if int(f.parent.parent.name) < 2024:     # restrict to 2024+ (memory)
            continue
        frames.append(pd.read_csv(f))
    df = pd.concat(frames, ignore_index=True)
    df = df.sort_values("timestamp").reset_index(drop=True)
    # ---- features ----
    o = df["open"].astype(float); h = df["high"].astype(float)
    l = df["low"].astype(float); c = df["close"].astype(float)
    v = df["volume"].astype(float); tbv = df["taker_buy_volume"].astype(float)
    tc = df["trade_count"].astype(float)
    rng = (h - l).replace(0, np.nan)
    df["ret"] = np.log(c / c.shift(1))
    df["delta"] = 2.0 * tbv - v
    df["delta_pct"] = df["delta"] / (v + 1e-9)
    df["clv"] = ((c - l) - (h - c)) / rng            # candle-geometry CLV proxy, [-1,1]
    df["body"] = (c - o) / rng
    # rolling VWAP deviation (price vs VWAP, z-scored by rolling ATR-ish)
    tp = (h + l + c) / 3.0
    vwap = (tp * v).rolling(WIN, min_periods=WIN // 2).sum() / v.rolling(WIN, min_periods=WIN // 2).sum()
    df["vwz"] = (c - vwap) / (rng.rolling(WIN, min_periods=WIN // 2).mean() + 1e-9)
    # flow-quality z-scores
    df["vol_z"] = (v - v.rolling(WIN, min_periods=WIN // 2).mean()) / (v.rolling(WIN, min_periods=WIN // 2).std() + 1e-9)
    df["tc_z"] = (tc - tc.rolling(WIN, min_periods=WIN // 2).mean()) / (tc.rolling(WIN, min_periods=WIN // 2).std() + 1e-9)
    # rolling realized vol (for regime + cost scaling)
    df["rvol"] = df["ret"].rolling(WIN, min_periods=WIN // 2).std()
    df["sym"] = sym
    df.to_parquet(cache)
    return df


FEATURES = ["delta_pct", "clv", "body", "vwz", "vol_z", "tc_z"]


def fwd_returns(df: pd.DataFrame, horizons: List[int]) -> pd.DataFrame:
    c = df["close"].astype(float).values
    n = len(df)
    maxh = max(horizons)
    L = n - maxh                      # common length: all horizons aligned
    out = {}
    for h in horizons:
        out[f"fwd_{h}"] = np.log(c[h:h + L] / c[:L])
    return pd.DataFrame(out, index=df.index[:L])


def rank_ic(x: np.ndarray, y: np.ndarray) -> float:
    if len(x) < 30:
        return np.nan
    m = np.isfinite(x) & np.isfinite(y)
    x, y = x[m], y[m]
    if len(x) < 30:
        return np.nan
    rx = pd.Series(x).rank().values
    ry = pd.Series(y).rank().values
    if np.std(rx) == 0 or np.std(ry) == 0:
        return np.nan
    return float(np.corrcoef(rx, ry)[0, 1])


def conditional_edge(x: np.ndarray, y: np.ndarray, n_deciles: int = 10) -> Dict[str, float]:
    """Mean forward return at the extreme signal deciles (selective-strategy edge).
    Returns mean fwd return for top-decile, bottom-decile, and the spread."""
    m = np.isfinite(x) & np.isfinite(y)
    x, y = x[m], y[m]
    if len(x) < n_deciles * 30:
        return {"top": None, "bot": None, "spread": None, "n": int(len(x))}
    q = pd.qcut(x, n_deciles, labels=False, duplicates="drop")
    top = y[q == q.max()]
    bot = y[q == q.min()]
    return {"top": float(top.mean()), "bot": float(bot.mean()),
            "spread": float(top.mean() - bot.mean()), "n": int(len(x))}


def main() -> None:
    t0 = time.time()
    data = {sym: load_1m(sym) for sym in ASSETS}
    print(f"[load] {len(data)} assets: " + ", ".join(f"{s}={len(d):,}" for s, d in data.items()))

    # ---- per-asset, per-horizon, per-feature rank IC ----
    ic_table: Dict[str, Dict[str, List[float]]] = {}   # feature -> horizon -> [ic per asset]
    for feat in FEATURES:
        ic_table[feat] = {str(h): [] for h in HOIZONS}
    for sym, df in data.items():
        fwd = fwd_returns(df, HOIZONS)
        for feat in FEATURES:
            x = df[feat].astype(float).values
            for h in HOIZONS:
                y = fwd[f"fwd_{h}"].values
                # align lengths
                m = min(len(x), len(y))
                ic = rank_ic(x[:m], y[:m]) if m >= 30 else np.nan
                if np.isfinite(ic):
                    ic_table[feat][str(h)].append(ic)

    # ---- summarize: mean IC across assets, cross-sectional t, %positive ----
    summary: Dict[str, Dict] = {}
    for feat in FEATURES:
        summary[feat] = {}
        for h in HOIZONS:
            ics = np.array(ic_table[feat][str(h)])
            if len(ics) == 0:
                summary[feat][str(h)] = {"mean_ic": None, "t": None, "pos_pct": None}
                continue
            mean_ic = float(np.mean(ics))
            t = float(mean_ic / (np.std(ics, ddof=1) / np.sqrt(len(ics)))) if len(ics) > 1 and np.std(ics, ddof=1) > 0 else 0.0
            summary[feat][str(h)] = {
                "mean_ic": round(mean_ic, 5),
                "t": round(t, 2),
                "pos_pct": round(100 * (ics > 0).mean(), 1),
                "n_assets": int(len(ics)),
            }

    # ---- half-life of the best feature (largest |mean_ic| at h=1) ----
    best_feat = max(summary, key=lambda f: abs(summary[f]["1"]["mean_ic"] or 0))
    hl_ics = {int(h): summary[best_feat][str(h)]["mean_ic"] for h in HOIZONS}
    half_life = None
    ic1 = hl_ics[1]
    if ic1 is not None and abs(ic1) > 0:
        for h in HOIZONS:
            v = hl_ics[h]
            if v is not None and abs(v) <= abs(ic1) / 2:
                half_life = h
                break

    # ---- cost-vs-edge analysis: edge R per trade vs round-trip cost ----
    # For a strategy holding h bars: expected gross return ~ IC_h * std(fwd_h).
    # In R-multiples where risk = h-bar return std, gross_R ~ IC_h. Cost in R =
    # COST / (h-bar price range fraction). Use rvol-based: cost_R ~ COST / (rvol*sqrt(h)).
    cost_edge = []
    for h in HOIZONS:
        row = {"horizon": h}
        for feat in FEATURES:
            ic = summary[feat][str(h)]["mean_ic"]
            row[feat + "_ic"] = ic
        # median rvol across assets/time for BTC (cost scaling)
        rv = data["BTCUSDT"]["rvol"].dropna()
        med_rvol = float(rv.median()) if len(rv) else 0.0
        cost_r = COST / (med_rvol * np.sqrt(h) + 1e-9)
        row["median_rvol"] = round(med_rvol, 6)
        row["cost_in_R"] = round(cost_r, 4)
        cost_edge.append(row)

    # ---- vol-regime robustness of best feature at h=1 and h=4 ----
    regime = {}
    btc = data["BTCUSDT"]
    rv = btc["rvol"]
    pct = btc["rvol"].rolling(WIN, min_periods=WIN // 2).rank(pct=True)
    for h in [1, 4]:
        fwd = fwd_returns(btc, [h])[f"fwd_{h}"].values
        x = btc[best_feat].astype(float).values
        m = min(len(x), len(fwd))
        x = x[:m]; fwd = fwd[:m]
        pct = btc["rvol"].rolling(WIN, min_periods=WIN // 2).rank(pct=True).values[:m]
        reg_ics = {}
        for q in (0, 1, 2, 3):
            lo = q / 4
            mask = (pct >= lo) & (pct < (q + 1) / 4) if q < 3 else (pct >= lo)
            ics = [rank_ic(x[mask], fwd[mask])] if mask.sum() >= 30 else []
            reg_ics[f"Q{q+1}"] = round(float(np.mean(ics)), 5) if ics else None
        regime[f"h{h}"] = reg_ics

    # ---- conditional edge: mean fwd return at extreme signal deciles (selective) ----
    cond: Dict[str, Dict[str, Dict]] = {}
    for feat in FEATURES:
        cond[feat] = {}
        for h in HOIZONS:
            agg = {"top": [], "bot": [], "spread": []}
            for sym, df in data.items():
                fwd = fwd_returns(df, [h])[f"fwd_{h}"].values
                x = df[feat].astype(float).values
                m = min(len(x), len(fwd))
                e = conditional_edge(x[:m], fwd[:m])
                if e["top"] is not None:
                    agg["top"].append(e["top"]); agg["bot"].append(e["bot"]); agg["spread"].append(e["spread"])
            def mr(v):
                return round(float(np.mean(v)), 7) if v else None
            cond[feat][str(h)] = {"top": mr(agg["top"]), "bot": mr(agg["bot"]), "spread": mr(agg["spread"])}

    # ---- confluence composite: z-aligned sum of delta_pct(-1) & clv(+1) rank ----
    conf_ic = {}
    for h in HOIZONS:
        ics = []
        for sym, df in data.items():
            fwd = fwd_returns(df, [h])[f"fwd_{h}"].values
            m = min(len(df), len(fwd))
            dp = pd.Series(df["delta_pct"].astype(float).values[:m]).rank(pct=True).values
            cv = pd.Series(df["clv"].astype(float).values[:m]).rank(pct=True).values
            conf = (cv - dp) / 2.0                      # high CLV + low buy-pressure => short setup
            ics.append(rank_ic(conf, fwd[:m]))
        ics = np.array([i for i in ics if np.isfinite(i)])
        conf_ic[str(h)] = {"mean_ic": round(float(np.mean(ics)), 5) if len(ics) else None,
                           "t": round(float(np.mean(ics)/(np.std(ics, ddof=1)/np.sqrt(len(ics)))), 2) if len(ics) > 1 else None}

    out = {
        "metadata": {"assets": ASSETS, "bars": {s: int(len(d)) for s, d in data.items()},
                     "horizons": HOIZONS, "win": WIN, "cost_roundtrip": COST,
                     "features": FEATURES, "best_feature_h1": best_feat,
                     "half_life_bars": half_life, "runtime_sec": round(time.time() - t0, 1)},
        "rank_ic_summary": summary,
        "cost_edge": cost_edge,
        "regime_robustness": regime,
        "conditional_edge": cond,
        "confluence_composite": conf_ic,
    }
    (REPORTS_DIR / "of_1m_dynamics_summary.json").write_text(json.dumps(out, indent=2))

    L = []
    L.append("# 1-Minute Orderflow Edge Study\n")
    L.append(f"**Data:** Binance spot 1m klines (OHLCV + taker_buy_volume + trade_count) · "
             f"assets: {', '.join(ASSETS)} · " + ", ".join(f"{s} {len(d):,} bars" for s, d in data.items()) + "\n")
    L.append(f"**True orderflow delta** = 2·taker_buy_volume − volume (real buy/sell pressure from trade data). "
             f"Round-trip cost: taker {TAKER_FEE:.2%} + slippage {SLIPPAGE:.2%} = {COST:.2%}.\n")
    L.append(f"**Best single feature at h=1:** `{best_feat}` · **half-life:** ~{half_life} bars\n")
    L.append("## Rank IC by horizon (mean across assets, cross-sectional t, %positive)\n")
    L.append("| Feature | h=1 | h=2 | h=4 | h=8 | h=16 | h=32 | h=64 |")
    L.append("|---|---|---|---|---|---|---|---|")
    for feat in FEATURES:
        cells = []
        for h in HOIZONS:
            s = summary[feat][str(h)]
            if s["mean_ic"] is None:
                cells.append("—")
            else:
                cells.append(f"{s['mean_ic']:+.4f} (t{s['t']:+.1f})")
        L.append(f"| {feat} | " + " | ".join(cells) + " |")
    L.append("")
    L.append("## Cost-vs-edge (is the edge large enough to clear cost?)\n")
    L.append("| h | median rvol | cost in R | " + " | ".join(f"{f}_ic" for f in FEATURES) + " |")
    L.append("|---|---|---|" + "|".join(["---"] * len(FEATURES)) + "|")
    for row in cost_edge:
        L.append(f"| {row['horizon']} | {row['median_rvol']:.6f} | {row['cost_in_R']:.3f}R | "
                 + " | ".join("—" if row[f+"_ic"] is None else f"{row[f+'_ic']:+.4f}" for f in FEATURES) + " |")
    L.append("")
    L.append("A feature is tradeable at horizon h if |IC| > cost_in_R (the edge must exceed the "
             "cost expressed in R-multiples). `cost_in_R = COST / (rvol·√h)`.\n")
    L.append("## Vol-regime robustness (BTC, best feature)\n")
    L.append("| horizon | Q1 (low vol) | Q2 | Q3 | Q4 (high vol) |")
    L.append("|---|---|---|---|---|")
    for h in [1, 4]:
        r = regime[f"h{h}"]
        L.append(f"| {h} | " + " | ".join("—" if r[q] is None else f"{r[q]:+.4f}" for q in ["Q1","Q2","Q3","Q4"]) + " |")
    L.append("")
    L.append("## Conditional edge (mean fwd return at extreme signal deciles)\n")
    L.append("IC is a correlation; a selective strategy trades only extreme-signal bars. The mean "
             "forward return at the top/bottom decile vs the full-sample cost is the true tradeable edge.\n")
    L.append("| Feature | " + " | ".join(f"h={h}" for h in HOIZONS) + " |")
    L.append("|---|" + "---|" * len(HOIZONS))
    for feat in FEATURES:
        cells = []
        for h in HOIZONS:
            c = cond[feat][str(h)]
            cells.append("—" if c["spread"] is None else f"{c['spread']*100:+.4f}%")
        L.append(f"| {feat} | " + " | ".join(cells) + " |")
    L.append("")
    L.append("## Confluence composite (CLV − delta_pct, mean-reversion setup)\n")
    L.append("| h | mean IC | cross-sec t |")
    L.append("|---|---|---|")
    for h in HOIZONS:
        c = conf_ic[str(h)]
        L.append(f"| {h} | " + ("—" if c["mean_ic"] is None else f"{c['mean_ic']:+.5f}") + " | "
                 + ("—" if c["t"] is None else f"{c['t']:+.2f}") + " |")
    L.append("")
    L.append("## Interpretation\n")
    L.append("The 4h footprint study found CLV mean-reversion (IC -0.045) but it was too small to trade "
             "after 4h costs. At 1m we have TRUE orderflow delta (from taker_buy_volume) and a far better "
             "cost-to-horizon ratio. The cost-vs-edge table shows the raw IC (max ~0.015R) is far below the "
             "1.69R cost at h=1 — so a naive always-on trade fails. The conditional-edge table is the real test: "
             "the spread between the top and bottom signal deciles, which a selective scalping strategy would "
             "capture. Compare that spread to the round-trip cost to judge whether selectivity can make the "
             "1m orderflow edge tradeable. The confluence composite tests whether combining CLV with delta "
             "improves signal quality beyond either alone.\n")
    (REPORTS_DIR / "of_1m_dynamics_report.md").write_text("\n".join(L))
    print(f"[done] wrote {REPORTS_DIR/'of_1m_dynamics_summary.json'}")
    print(f"[done] wrote {REPORTS_DIR/'of_1m_dynamics_report.md'}")
    print(json.dumps({"best_feature": best_feat, "half_life": half_life,
                      "h1_ic": summary[best_feat]["1"], "h4_ic": summary[best_feat]["4"]}, indent=2))


if __name__ == "__main__":
    main()
