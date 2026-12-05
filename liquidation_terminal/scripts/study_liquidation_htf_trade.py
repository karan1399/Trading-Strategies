#!/usr/bin/env python3
"""
Liquidation x HTF relation + trade formulation.

Uses the synthetic 4h liquidation series (generate_synthetic_liquidations.py)
aligned with the 4h footprint HTF data (EMA89/233, OHLCV, ATR). Studies the
relation between liquidation cascades and the HTF trend, then formulates and
backtests trades.

Cascade event: a 4h bar whose total synthetic liquidation notional is in the
top decile (rolling trailing 90th pct, no look-ahead). Cascade direction =
dominant side (long-liq dump vs short-liq spike).

HTF regime (TC-09 macro gate): close > EMA233 = uptrend, < = downtrend.

Formulations (enter at cascade-bar close, ATR stop + time-stop, cost-loaded,
IS/OOS 75/25):
  FADE       : long-liq -> long,  short-liq -> short   (washout reversal)
  RIDE       : long-liq -> short, short-liq -> long    (cascade continuation)
  C1 fade-vs-trend  : fade only when cascade is AGAINST HTF trend (capitulation)
  C2 ride-w-trend   : ride only when cascade is WITH HTF trend (continuation)
  C4 fade-w-trend   : fade only when cascade is WITH HTF trend (exhaustion)

Output: reports/liq_htf_trade_summary.json + liq_htf_trade_report.md
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
FOOT = ROOT / "historical_data" / "binance_footprint" / "cache"
LIQ = ROOT / "historical_data" / "liquidations" / "synthetic"
REPORTS = ROOT / "liquidation_terminal" / "reports"
REPORTS.mkdir(parents=True, exist_ok=True)

SYMS = ["BTCUSDT", "ETHUSDT"]
COST = 0.0016                 # 0.16% round-trip (corrected)
ATRB = 14
HORIZONS = [4, 8, 16]
CASCADE_PCT = 90              # top decile of total_liq
ROLL_WIN = 252                # ~42 days trailing window for the pct (no look-ahead)


def load_merged(sym: str) -> pd.DataFrame:
    fp = pd.read_parquet(FOOT / f"{sym}_4h.parquet")
    liq = pd.read_parquet(LIQ / f"{sym}_4h_liq.parquet")
    # align on ts: footprint ts is in SECONDS, synthetic liq ts is in MILLISECONDS
    fp = fp.copy()
    fp["ts_s"] = fp["ts"].astype("int64")
    liq = liq.copy()
    liq["ts_s"] = liq["ts"].astype("int64") // 1000   # ms -> s
    df = fp.merge(liq[["ts_s", "long_liq_usd", "short_liq_usd", "total_liq_usd"]],
                  on="ts_s", how="inner")
    df = df.sort_values("ts").reset_index(drop=True)
    # rolling 90th pct of total_liq (trailing, no look-ahead)
    df["liq_p90"] = df["total_liq_usd"].rolling(ROLL_WIN, min_periods=60).quantile(CASCADE_PCT / 100)
    df["is_cascade"] = df["total_liq_usd"] >= df["liq_p90"]
    df["cascade_dir"] = np.where(df["long_liq_usd"] >= df["short_liq_usd"], "long", "short")
    df["htf"] = np.where(df["c"] > df["ema233"], "up", "down")
    return df


def backtest_formulation(df: pd.DataFrame, direction_map: Dict[str, int],
                        horizon: int, sl_atr: float) -> Dict:
    """direction_map: (cascade_dir, htf) -> +1 long / -1 short / 0 no trade."""
    c = df["c"].values; h = df["h"].values; l = df["l"].values
    atr = df["atr"].values
    is_casc = df["is_cascade"].values
    casc_dir = df["cascade_dir"].values
    htf = df["htf"].values
    n = len(df)
    rs = []
    for i in range(n):
        if not is_casc[i]:
            continue
        key = (casc_dir[i], htf[i])
        d = direction_map.get(key, 0)
        if d == 0:
            continue
        entry = c[i]
        risk = atr[i] * sl_atr if (sl_atr > 0 and np.isfinite(atr[i])) else atr[i] * 0.002
        if risk <= 0:
            continue
        sl = entry + risk if d == -1 else entry - risk
        tp = entry - 2 * risk if d == -1 else entry + 2 * risk   # 2R TP
        exit_price = None
        for k in range(1, horizon + 1):
            j = i + k
            if j >= n:
                break
            if d == 1 and l[j] <= sl:
                exit_price = sl; break
            if d == -1 and h[j] >= sl:
                exit_price = sl; break
            if d == 1 and h[j] >= tp:
                exit_price = tp; break
            if d == -1 and l[j] <= tp:
                exit_price = tp; break
        if exit_price is None:
            j = min(i + horizon, n - 1)
            exit_price = c[j]
        r = (exit_price - entry) / risk * d - COST
        rs.append((i, r))
    if not rs:
        return {"n": 0, "meanR": 0.0, "win": 0.0, "pf": 0.0, "t": 0.0, "events": []}
    idx = np.array([x[0] for x in rs]); r = np.array([x[1] for x in rs])
    win = float((r > 0).mean())
    pf = float(r[r > 0].sum() / abs(r[r < 0].sum())) if (r < 0).any() else float("inf")
    t = float(r.mean() / (r.std(ddof=1) / np.sqrt(len(r)))) if len(r) > 1 and r.std(ddof=1) > 0 else 0.0
    return {"n": len(r), "meanR": float(r.mean()), "win": win, "pf": pf, "t": t,
            "events": idx.tolist()}


def agg_is_oos(events_per_sym: List[Dict], split_frac: float = 0.75) -> Dict:
    """Aggregate IS/OOS across symbols by event bar-index split."""
    all_r_is, all_r_oos = [], []
    # use the split time from BTC (representative)
    return {"IS": None, "OOS": None}


def main() -> None:
    t0 = time.time()
    data = {sym: load_merged(sym) for sym in SYMS}
    for sym, df in data.items():
        print(f"[{sym}] bars={len(df)} cascades={df['is_cascade'].sum()} "
              f"({100*df['is_cascade'].mean():.1f}%)")

    formulations = {
        "FADE":        {("long", "up"): +1, ("long", "down"): +1,
                        ("short", "up"): -1, ("short", "down"): -1},
        "RIDE":        {("long", "up"): -1, ("long", "down"): -1,
                        ("short", "up"): +1, ("short", "down"): +1},
        "C1_fade_vs_trend": {("long", "up"): +1, ("short", "down"): -1},   # capitulation
        "C2_ride_w_trend":  {("long", "down"): -1, ("short", "up"): +1},   # continuation
        "C4_fade_w_trend":  {("long", "down"): +1, ("short", "up"): -1},   # exhaustion
    }

    # ---- descriptive: forward return after cascade by (dir x htf) ----
    desc = {}
    for sym, df in data.items():
        c = df["c"].values
        n = len(df)
        for hz in HORIZONS:
            fwd = np.full(n, np.nan)
            if hz < n:
                fwd[:-hz] = np.log(c[hz:] / c[:-hz])
            for cdir in ("long", "short"):
                for htf in ("up", "down"):
                    mask = df["is_cascade"].values & (df["cascade_dir"] == cdir).values & (df["htf"] == htf).values
                    vals = fwd[mask]
                    if len(vals) >= 5:
                        desc.setdefault(f"{sym}_h{hz}", {})[f"{cdir}/{htf}"] = {
                            "n": int(len(vals)), "mean_ret": float(np.nanmean(vals))}

    results = {}
    for fname, dmap in formulations.items():
        results[fname] = {}
        for hz in HORIZONS:
            # collect per-event (idx, r) then split IS/OOS by bar index
            ev_is, r_is, ev_oos, r_oos = [], [], [], []
            for sym, df in data.items():
                split_idx = int(len(df) * 0.75)
                bt = backtest_formulation(df, dmap, hz, sl_atr=2.0)
                if bt["n"] == 0:
                    continue
                ev = np.array(bt["events"])
                # recompute r array
                c = df["c"].values; h = df["h"].values; l = df["l"].values; atr = df["atr"].values
                rs = []
                for i in ev:
                    casc_dir = df["cascade_dir"].values[i]; htf = df["htf"].values[i]
                    d = dmap.get((casc_dir, htf), 0)
                    entry = c[i]; risk = atr[i] * 2.0
                    sl = entry + risk if d == -1 else entry - risk
                    tp = entry - 2 * risk if d == -1 else entry + 2 * risk
                    exit_price = None
                    for k in range(1, hz + 1):
                        j = i + k
                        if j >= len(df): break
                        if d == 1 and l[j] <= sl: exit_price = sl; break
                        if d == -1 and h[j] >= sl: exit_price = sl; break
                        if d == 1 and h[j] >= tp: exit_price = tp; break
                        if d == -1 and l[j] <= tp: exit_price = tp; break
                    if exit_price is None: exit_price = c[min(i + hz, len(df) - 1)]
                    rs.append((exit_price - entry) / risk * d - COST)
                rs = np.array(rs)
                for i, r in zip(ev, rs):
                    if i < split_idx: ev_is.append(r)
                    else: ev_oos.append(r)
            def st(arr):
                if not arr: return {"n": 0, "meanR": 0.0, "win": 0.0, "pf": 0.0, "t": 0.0}
                a = np.array(arr)
                pf = float(a[a > 0].sum() / abs(a[a < 0].sum())) if (a < 0).any() else float("inf")
                t = float(a.mean() / (a.std(ddof=1) / np.sqrt(len(a)))) if len(a) > 1 and a.std(ddof=1) > 0 else 0.0
                return {"n": len(a), "meanR": float(a.mean()), "win": float((a > 0).mean()), "pf": pf, "t": t}
            results[fname][f"h{hz}"] = {"IS": st(ev_is), "OOS": st(ev_oos)}

    out = {"metadata": {"symbols": SYMS, "cost": COST, "cascade": f"top {CASCADE_PCT}% rolling ({ROLL_WIN} bars)",
                         "htf": "close vs EMA233 (TC-09 macro gate)", "horizons": HORIZONS,
                         "sl_atr": 2.0, "tp_r": 2.0, "runtime_sec": round(time.time() - t0, 1)},
           "descriptive": desc, "results": results}
    (REPORTS / "liq_htf_trade_summary.json").write_text(json.dumps(out, indent=2))

    L = ["# Liquidation x HTF — Relation & Trade Formulation\n"]
    L.append(f"**Data:** synthetic 4h liquidations (1m cascade detector) × 4h footprint HTF "
             f"(EMA89/233) · {SYMS} · 2024→2026 · cascade = top {CASCADE_PCT}% of total liquidation "
             f"notional (rolling {ROLL_WIN} bars) · cost {COST:.2%} · ATR stop + 2R TP · IS/OOS 75/25\n")
    L.append("## Descriptive relation: forward return after a cascade, by direction × HTF regime\n")
    L.append("Mean log forward return after a cascade bar (h=4,8,16 4h bars). "
             "Positive = price rose after the event.\n")
    for sym in SYMS:
        for hz in HORIZONS:
            key = f"{sym}_h{hz}"
            if key not in desc: continue
            L.append(f"### {sym} h={hz}")
            L.append("| cascade dir / HTF | n | mean fwd ret |")
            L.append("|---|---|---|")
            for combo in ("long/up", "long/down", "short/up", "short/down"):
                if combo in desc[key]:
                    d = desc[key][combo]
                    L.append(f"| {combo} | {d['n']} | {d['mean_ret']*100:+.3f}% |")
            L.append("")
    L.append("## Trade formulations (OOS)\n")
    L.append("| Formulation | h4 OOS R | h4 t | h8 OOS R | h8 t | h16 OOS R | h16 t |")
    L.append("|---|---|---|---|---|---|---|")
    for fname in formulations:
        cells = []
        for hz in HORIZONS:
            o = results[fname][f"h{hz}"]["OOS"]
            cells.append(f"{o['meanR']:+.3f} (t{o['t']:+.1f})")
        L.append(f"| {fname} | " + " | ".join(cells) + " |")
    L.append("")
    # find best OOS
    best_f, best_h, best_o = None, None, -9
    for fname in formulations:
        for hz in HORIZONS:
            o = results[fname][f"h{hz}"]["OOS"]
            if o["n"] > 0 and o["meanR"] > best_o:
                best_o, best_f, best_h = o["meanR"], fname, hz
    L.append("## Interpretation\n")
    if best_f:
        bo = results[best_f][f"h{best_h}"]["OOS"]
        L.append(f"**Best formulation: {best_f} at h={best_h}** — OOS meanR **{bo['meanR']:+.3f}R**, "
                 f"t **{bo['t']:+.2f}**, n={bo['n']}, PF {bo['pf']:.2f}, win {bo['win']*100:.0f}%. "
                 "A tradeable formulation needs positive OOS R with |t|>2.\n")
    L.append("The descriptive table shows the liquidation→HTF relation: how forward returns after a "
             "cascade depend on whether the cascade is a long-liq dump or short-liq spike, and whether "
             "the HTF is up or down. The formulations test whether conditioning the trade on that "
             "relation (fade vs ride, trend-filtered) produces an edge.\n")
    (REPORTS / "liq_htf_trade_report.md").write_text("\n".join(L))
    print(f"[done] wrote reports/liq_htf_trade_* ({time.time()-t0:.1f}s)")
    for fname in formulations:
        for hz in HORIZONS:
            o = results[fname][f"h{hz}"]["OOS"]
            print(f"  {fname} h{hz}: OOS {o['meanR']:+.3f}R t{o['t']:+.2f} n{o['n']} PF{o['pf']:.2f}")


if __name__ == "__main__":
    main()
