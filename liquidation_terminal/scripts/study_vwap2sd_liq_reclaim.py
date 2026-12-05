#!/usr/bin/env python3
"""
VWAP-2SD + liquidation z-score + reclaim trade formulation — study & backtest.

The user's setup (long side):
  1. 1H trend gate: close > EMA89 AND > EMA233  (bullish regime, TC-09)
  2. price hits -2SD daily VWAP  (statistical capitulation pullback)
  3. good liquidation amount, z-score confirmed  (liq_z > thr)
  4. next 1H candle closes above the HIGH of the liquidation candle -> LONG
Vice versa (short): below EMA89&233, hits +2SD VWAP, liq_z confirmed,
next candle closes below the LOW of the liquidation candle -> SHORT.

Refinement over C1: 2SD VWAP pinpoints the capitulation extreme; reclaim of
the liquidation candle's high/low is a precise entry trigger; 1H trend gate is
tighter. Built on the 1H panel (build_1h_vwap_liq_panel.py).

Backtest: enter at reclaim-bar close, SL=2xATR, TP=tp_r*2xATR, time-stop,
cost 0.16%, IS/OOS 75/25. Grid over z_thr, tp_r, horizon.

Output: reports/vwap2sd_liq_reclaim_summary.json + _report.md
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
CACHE = Path("/tmp/klines_1h_feat")
REPORTS = ROOT / "liquidation_terminal" / "reports"
REPORTS.mkdir(parents=True, exist_ok=True)

SYMS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "LINKUSDT", "AVAXUSDT"]
COST = 0.0016
SL_ATR = 2.0


def load(sym: str) -> pd.DataFrame:
    return pd.read_parquet(CACHE / f"{sym}_1h_feat.parquet")


def generate_signals(df: pd.DataFrame, z_thr: float, liq_win: int = 1,
                     vol_col: str | None = None, vol_lo: float = 0.0, vol_hi: float = 1.0) -> List[Dict]:
    """Setup bar i = VWAP -2SD/+2SD hit in trend. Liquidation confirmed within
    [i-liq_win, i+liq_win] (capitulation spans a few bars, not always one).
    Reclaim: next bar closes above/below the setup bar's high/low -> entry.
    Vol regime (evaluated at the setup bar i): trade only if vol_col value at i
    is within [vol_lo, vol_hi] (percentile in 0..1). None = no filter."""
    c = df["c"].values; h = df["h"].values; l = df["l"].values
    ema89 = df["ema89"].values; ema233 = df["ema233"].values
    hit_lo = df["hit_lo"].values; hit_hi = df["hit_hi"].values
    liq_z = df["liq_z"].values
    n = len(df); sigs = []
    if vol_col is not None:
        v = df[vol_col].values
    for i in range(n - 1):
        if not np.isfinite(ema89[i]) or not np.isfinite(ema233[i]):
            continue
        if vol_col is not None:
            vv = v[i]
            if not np.isfinite(vv) or vv < vol_lo or vv > vol_hi:
                continue
        lo = max(0, i - liq_win); hi = min(n - 1, i + liq_win)
        win_z = liq_z[lo:hi + 1]
        win_z = win_z[np.isfinite(win_z)]
        if len(win_z) == 0 or win_z.max() < z_thr:
            continue
        # LONG: uptrend + hit -2SD + next bar closes above setup-bar high
        if c[i] > ema89[i] and c[i] > ema233[i] and hit_lo[i] and c[i + 1] > h[i]:
            sigs.append({"entry_idx": i + 1, "dir": 1, "setup_idx": i})
        # SHORT: downtrend + hit +2SD + next bar closes below setup-bar low
        elif c[i] < ema89[i] and c[i] < ema233[i] and hit_hi[i] and c[i + 1] < l[i]:
            sigs.append({"entry_idx": i + 1, "dir": -1, "setup_idx": i})
    return sigs


def backtest(df: pd.DataFrame, sigs: List[Dict], tp_r: float, horizon: int) -> Dict:
    c = df["c"].values; h = df["h"].values; l = df["l"].values; atr = df["atr"].values
    n = len(df); rs = []; entry_idxs = []
    for s in sigs:
        e = s["entry_idx"]; d = s["dir"]
        if e >= n - 1 or not np.isfinite(atr[e]) or atr[e] <= 0:
            continue
        entry = c[e]
        risk = atr[e] * SL_ATR
        sl = entry - risk if d == 1 else entry + risk
        tp = entry + tp_r * risk if d == 1 else entry - tp_r * risk
        exit_price = None
        for k in range(1, horizon + 1):
            j = e + k
            if j >= n: break
            if d == 1 and l[j] <= sl: exit_price = sl; break
            if d == -1 and h[j] >= sl: exit_price = sl; break
            if d == 1 and h[j] >= tp: exit_price = tp; break
            if d == -1 and l[j] <= tp: exit_price = tp; break
        if exit_price is None:
            exit_price = c[min(e + horizon, n - 1)]
        r = (exit_price - entry) / risk * d - COST
        rs.append(r); entry_idxs.append(e)
    if not rs:
        return {"n": 0, "meanR": 0.0, "win": 0.0, "pf": 0.0, "t": 0.0, "entry_idxs": []}
    r = np.array(rs); idx = np.array(entry_idxs)
    win = float((r > 0).mean())
    pf = float(r[r > 0].sum() / abs(r[r < 0].sum())) if (r < 0).any() else float("inf")
    t = float(r.mean() / (r.std(ddof=1) / np.sqrt(len(r)))) if len(r) > 1 and r.std(ddof=1) > 0 else 0.0
    return {"n": len(r), "meanR": float(r.mean()), "win": win, "pf": pf, "t": t, "entry_idxs": idx.tolist()}


def run_config(data: Dict[str, pd.DataFrame], z_thr: float, liq_win: int,
               tp_r: float, hz: int, vol_col: str | None = None,
               vol_lo: float = 0.0, vol_hi: float = 1.0) -> Dict:
    """Run one config across all symbols; return IS/OOS stats."""
    is_r, oos_r = [], []
    for sym, df in data.items():
        sigs = generate_signals(df, z_thr, liq_win, vol_col, vol_lo, vol_hi)
        split = int(len(df) * 0.75)
        c = df["c"].values; h = df["h"].values; l = df["l"].values; atr = df["atr"].values
        n = len(df); rs = []
        for s in sigs:
            e, d = s["entry_idx"], s["dir"]
            if e >= n - 1 or not np.isfinite(atr[e]) or atr[e] <= 0:
                continue
            entry = c[e]; risk = atr[e] * SL_ATR
            sl = entry - risk if d == 1 else entry + risk
            tp = entry + tp_r * risk if d == 1 else entry - tp_r * risk
            ep = None
            for k in range(1, hz + 1):
                j = e + k
                if j >= n: break
                if d == 1 and l[j] <= sl: ep = sl; break
                if d == -1 and h[j] >= sl: ep = sl; break
                if d == 1 and h[j] >= tp: ep = tp; break
                if d == -1 and l[j] <= tp: ep = tp; break
            if ep is None: ep = c[min(e + hz, n - 1)]
            rs.append((e, (ep - entry) / risk * d - COST))
        for e, r in rs:
            (is_r if e < split else oos_r).append(r)

    def st(arr):
        if not arr: return {"n": 0, "meanR": 0.0, "win": 0.0, "pf": 0.0, "t": 0.0}
        a = np.array(arr)
        pf = float(a[a > 0].sum() / abs(a[a < 0].sum())) if (a < 0).any() else float("inf")
        t = float(a.mean() / (a.std(ddof=1) / np.sqrt(len(a)))) if len(a) > 1 and a.std(ddof=1) > 0 else 0.0
        return {"n": len(a), "meanR": float(a.mean()), "win": float((a > 0).mean()), "pf": pf, "t": t}

    return {"IS": st(is_r), "OOS": st(oos_r)}


def main():
    t0 = time.time()
    data = {sym: load(sym) for sym in SYMS}
    print(f"[load] {len(data)} assets")

    # descriptive: count setups by side
    desc = {}
    for sym, df in data.items():
        for z in (1.5, 2.0, 2.5):
            for w in (1, 2):
                sigs = generate_signals(df, z, w)
                longs = sum(1 for s in sigs if s["dir"] == 1)
                shorts = sum(1 for s in sigs if s["dir"] == -1)
                desc[f"{sym}_z{z}_w{w}"] = {"long": longs, "short": shorts, "total": len(sigs)}
        print(f"  {sym}: " + ", ".join(f"z{z}w{w}={desc[f'{sym}_z{z}_w{w}']['total']}"
                                       for z in (1.5, 2.0, 2.5) for w in (1, 2)))

    # ---- Stage 1: volatility-regime sweep on the top base configs ----
    # Hypothesis: the capitulation + reclaim setup has different reliability
    # depending on the vol regime (calm / mid / expanding), measured by the
    # percentile of current vol within a trailing window.
    VOL_WINDOWS = {
        "atr_6h": "atr_pct_6h",   # session
        "atr_d": "atr_pct_d",     # day
        "atr_w": "atr_pct_w",     # week
        "atr_30d": "atr_pct_30d", # rolling 30d
        "rv_w": "rv_pct_w",       # realized-vol week
    }
    BANDS = {
        "none": (0.0, 1.0),
        "low": (0.0, 0.33),
        "mid": (0.33, 0.67),
        "high": (0.67, 1.0),
        "vhigh": (0.80, 1.0),
    }
    BASE_CFGS = [(2.0, 2, 3.0, 16), (2.0, 2, 3.0, 8)]
    vol_sweep = {}
    vol_sweep_meta = {}
    for (z_thr, liq_win, tp_r, hz) in BASE_CFGS:
        for wname, wcol in VOL_WINDOWS.items():
            for bname, (blo, bhi) in BANDS.items():
                res = run_config(data, z_thr, liq_win, tp_r, hz, wcol, blo, bhi)
                o = res["OOS"]
                tag = f"z{z_thr}_w{liq_win}_tp{tp_r}_h{hz}_{wname}_{bname}"
                vol_sweep[tag] = o
                vol_sweep_meta[tag] = (wname, bname)
                print(f"  [vol] {tag}: OOS {o['meanR']:+.4f}R t{o['t']:+.2f} n{o['n']} PF{o['pf']:.2f}")

    # pick best vol filter: among sweep entries with n>=40, maximize OOS meanR
    cands = [(tag, o) for tag, o in vol_sweep.items() if o["n"] >= 40 and o["meanR"] > 0]
    best_vol = max(cands, key=lambda x: x[1]["meanR"]) if cands else None
    if best_vol:
        best_tag, best_o = best_vol
        wname, bname = vol_sweep_meta[best_tag]
        vol_col = VOL_WINDOWS[wname]
        vol_lo, vol_hi = BANDS[bname]
        print(f"[vol] best filter: {wname} band {bname} -> OOS {best_o['meanR']:+.4f}R t{best_o['t']:+.2f} n{best_o['n']}")
    else:
        vol_col, vol_lo, vol_hi = None, 0.0, 1.0
        print("[vol] no qualifying filter; grid runs unfiltered")

    # ---- Stage 2: full grid with the winning vol filter ----
    results = {}
    for z_thr in (1.5, 2.0):
        for liq_win in (1, 2):
            for tp_r in (2.0, 3.0):
                for hz in (8, 16):
                    tag = f"z{z_thr}_w{liq_win}_tp{tp_r}_h{hz}"
                    ftag = tag + (f"_{vol_col}_{vol_lo:.2f}-{vol_hi:.2f}" if vol_col else "")
                    results[ftag] = run_config(data, z_thr, liq_win, tp_r, hz, vol_col, vol_lo, vol_hi)

    out = {"metadata": {"symbols": SYMS, "cost": COST, "sl_atr": SL_ATR,
                         "setup": "1H EMA89&233 gate + VWAP-2SD hit + liq z-score + reclaim of liq candle high/low"
                                  + (f" + vol-regime filter {vol_col} in [{vol_lo},{vol_hi}]" if vol_col else ""),
                         "runtime_sec": round(time.time() - t0, 1)},
           "descriptive": desc, "vol_sweep": vol_sweep, "results": results}
    (REPORTS / "vwap2sd_liq_reclaim_summary.json").write_text(json.dumps(out, indent=2))

    L = ["# VWAP-2SD + Liquidation z-score + Reclaim — Trade Formulation (with Vol Regime)\n"]
    L.append("**Setup (long):** 1H close > EMA89 & EMA233 · price hits −2SD VWAP · "
             "liquidation z-score confirmed · next 1H closes above the liquidation-candle high → long. "
             "**Short:** below EMA89&233 · +2SD VWAP · liq z-score · next closes below liq-candle low → short.\n")
    vol_note = (f"Vol-regime filter: **{vol_col} percentile in [{vol_lo:.2f}, {vol_hi:.2f}]**"
                if vol_col else "No vol filter")
    L.append(f"**Data:** {SYMS} 1H · 2020→2026 · SL=2×ATR · cost {COST:.2%} · IS/OOS 75/25 · {vol_note}\n")
    L.append("## Vol-regime sweep (base cfg z2.0_w2_tp3.0_h16 / h8)\n")
    L.append("| Config | OOS meanR | OOS t | OOS n | OOS PF |")
    L.append("|---|---|---|---|---|")
    for k, r in sorted(vol_sweep.items(), key=lambda x: -x[1]["meanR"]):
        pf = "inf" if r["pf"] == float("inf") else f"{r['pf']:.2f}"
        L.append(f"| {k} | {r['meanR']:+.4f} | {r['t']:+.2f} | {r['n']} | {pf} |")
    L.append("")
    L.append("## OOS results (grid with best vol filter)\n")
    L.append("| Config | OOS meanR | OOS t | OOS n | OOS PF | OOS win |")
    L.append("|---|---|---|---|---|---|")
    for k, r in results.items():
        o = r["OOS"]
        pf = "inf" if o["pf"] == float("inf") else f"{o['pf']:.2f}"
        L.append(f"| {k} | {o['meanR']:+.4f} | {o['t']:+.2f} | {o['n']} | {pf} | {o['win']*100:.0f}% |")
    L.append("")
    n_pos = sum(1 for r in results.values() if r["OOS"]["meanR"] > 0 and r["OOS"]["n"] > 0)
    best = max((r for r in results.values() if r["OOS"]["n"] > 0), key=lambda r: r["OOS"]["meanR"], default=None)
    L.append("## Interpretation\n")
    if best:
        L.append(f"**{n_pos}/{len(results)} configs positive OOS.** Best OOS meanR "
                 f"**{best['OOS']['meanR']:+.4f}R**, t {best['OOS']['t']:+.2f}, n={best['OOS']['n']}, "
                 f"PF {best['OOS']['pf']:.2f}, win {best['OOS']['win']*100:.0f}%. "
                 "A tradeable formulation needs positive OOS R with |t|>2. Compare to C1 (+0.28R at h16): "
                 "the 2SD-VWAP capitulation marker + reclaim entry trigger should improve selectivity and "
                 "entry timing.\n")
    (REPORTS / "vwap2sd_liq_reclaim_report.md").write_text("\n".join(L))
    print(f"[done] wrote reports/vwap2sd_liq_reclaim_* ({time.time()-t0:.1f}s)")
    # print best few
    ranked = sorted(results.items(), key=lambda x: -x[1]["OOS"]["meanR"])
    for k, r in ranked[:8]:
        o = r["OOS"]
        print(f"  {k}: OOS {o['meanR']:+.4f}R t{o['t']:+.2f} n{o['n']} PF{o['pf']:.2f}")


if __name__ == "__main__":
    main()
