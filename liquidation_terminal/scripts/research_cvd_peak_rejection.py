#!/usr/bin/env python3
"""
CVD-peak-high REJECTION test — the mirror of the breakout.

Pattern (as described): along the HTF trend gate (downtrend), mark the previous
CVD high (the high of the CVD-peak candle) as a level. Price TESTS that level
but NO candle closes above it (rejection / failed breakout) -> SHORT.

This is the complement of the long-breakout test. Key advantage: it is a SHORT
in a downtrend = TC-09-compliant (trend-aligned), unlike the counter-trend long.

Test: CVD peak -> level = h[peak] -> scan forward; signal = a bar whose HIGH
reaches the level (high >= level) but CLOSE rejects (close < level), with HTF
downtrend gate. Backtested SHORT with ATR stop / time-stop, cost-loaded, IS/OOS,
plus a CONTROL using a random prior candle high (same rejection logic) to prove
the CVD-peak level is special for rejection.

Output: reports/cvd_rejection_summary.json + cvd_rejection_report.md
"""
from __future__ import annotations

import glob
import json
import time
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
CACHE = Path("historical_data/binance_footprint/cache")
REPORTS = ROOT / "liquidation_terminal" / "reports"
REPORTS.mkdir(parents=True, exist_ok=True)

TAKER_FEE = 0.0005
SLIPPAGE = 0.0003
COST = TAKER_FEE + SLIPPAGE * 2   # 0.16% corrected round-trip
CVD_W, UNBREACH, MAXWAIT = 24, 24, 32
ATRB = 14


def load_universe(min_bars: int = 4000) -> Dict[str, pd.DataFrame]:
    out = {}
    for f in sorted(CACHE.glob("*_4h.parquet")):
        sym = f.stem.replace("_4h", "")
        df = pd.read_parquet(f)
        if len(df) >= min_bars and "delta" in df.columns:
            out[sym] = df
    return out


def cvd(df: pd.DataFrame, W: int) -> np.ndarray:
    return df["delta"].rolling(W, min_periods=W // 2).sum().values


def find_rejection_signals(df: pd.DataFrame, trend: str, control: bool = False,
                           rng: np.random.Generator = None) -> Tuple[np.ndarray, np.ndarray]:
    """CVD-peak-high rejection -> short. Returns (signal_bar_idx, level).
    control=True: level = random prior candle high (not CVD-derived)."""
    c = df["c"].values; h = df["h"].values
    ema89 = df["ema89"].values; ema233 = df["ema233"].values
    C = cvd(df, CVD_W)
    n = len(df)
    sigs, lvls = [], []
    K = CVD_W
    for i in range(K, n - 1):
        if not (C[i] > C[i-1] and C[i] >= C[i+1]):
            continue
        if i > K and C[i] < max(C[i-K:i]):
            continue
        peak_val = C[i]
        if control:
            r = rng.integers(max(0, i - K), i)
            level = h[r]
        else:
            level = h[i]
        # scan forward: invalidate on CVD breach; signal on test+reject
        for j in range(i + 1, min(i + MAXWAIT + 1, n)):
            if C[j] > peak_val:
                break
            if h[j] >= level and c[j] < level:        # TEST + REJECT (no close above)
                if trend == "ema89" and (not np.isfinite(ema89[j]) or c[j] > ema89[j]):
                    continue
                if trend == "ema233" and (not np.isfinite(ema233[j]) or c[j] > ema233[j]):
                    continue
                sigs.append(j); lvls.append(level)
                break
    return np.array(sigs), np.array(lvls)


def trade_returns_short(c, h, l, atr, sigs, horizon, sl_atr, cost):
    """Short at close of signal bar; exit at ATR stop (above) or time-stop."""
    if len(sigs) == 0:
        return {"n": 0, "meanR": 0.0, "win": 0.0, "pf": 0.0, "t": 0.0}
    rs = []
    for s in sigs:
        entry = c[s]
        risk = atr[s] * (sl_atr if sl_atr > 0 else 1.0)
        if risk <= 0 or not np.isfinite(risk):
            continue
        sl = entry + risk            # short stop above
        exit_price = None
        for k in range(1, horizon + 1):
            j = s + k
            if j >= len(c):
                break
            if sl_atr > 0 and h[j] >= sl:
                exit_price = sl; break
        if exit_price is None:
            j = min(s + horizon, len(c) - 1)
            exit_price = c[j]
        r = (entry - exit_price) / risk - cost     # + if short profits
        rs.append(r)
    if not rs:
        return {"n": 0, "meanR": 0.0, "win": 0.0, "pf": 0.0, "t": 0.0}
    r = np.array(rs)
    win = float((r > 0).mean())
    pf = float(r[r > 0].sum() / abs(r[r < 0].sum())) if (r < 0).any() else float("inf")
    t = float(r.mean() / (r.std(ddof=1) / np.sqrt(len(r)))) if len(r) > 1 and r.std(ddof=1) > 0 else 0.0
    return {"n": len(r), "meanR": float(r.mean()), "win": win, "pf": pf, "t": t}


def agg(trs):
    if not trs:
        return {"n": 0, "meanR": 0.0, "win": 0.0, "pf": 0.0, "t": 0.0}
    ns = np.array([t["n"] for t in trs], dtype=float)
    rs = np.array([t["meanR"] for t in trs]); tc = np.array([t["t"] for t in trs])
    tot_n = ns.sum(); meanR = float((rs * ns).sum() / tot_n)
    std_i = np.where(np.abs(tc) > 0, np.abs(rs) * np.sqrt(ns) / np.abs(tc), np.abs(rs))
    var_pool = (std_i ** 2 * (ns - 1)).sum(); dof = max(tot_n - len(trs), 1)
    pooled_std = np.sqrt(var_pool / dof)
    t = float(meanR / (pooled_std / np.sqrt(tot_n))) if pooled_std > 0 else 0.0
    return {"n": int(tot_n), "meanR": meanR, "win": float(np.mean([t['win'] for t in trs])),
            "pf": float(np.mean([t['pf'] for t in trs])), "t": t}


def main() -> None:
    t0 = time.time()
    data = load_universe()
    print(f"[load] {len(data)} assets")
    trends = ["none", "ema89", "ema233"]
    horizons = [8, 16, 32]
    stops = [0.0, 2.0]
    results = {}
    for trend in trends:
        for horizon in horizons:
            for sl in stops:
                is_cvd, oos_cvd, is_rnd, oos_rnd = [], [], [], []
                rng = np.random.default_rng(42)
                for sym, df in data.items():
                    c = df["c"].values; h = df["h"].values; l = df["l"].values
                    atr = df["atr"].values
                    n = len(df); split = int(n * 0.75)
                    sigs, lvls = find_rejection_signals(df, trend, control=False)
                    m_is = trade_returns_short(c[:split], h[:split], l[:split], atr[:split],
                                               sigs[sigs < split], horizon, sl, COST)
                    if m_is["n"]: is_cvd.append(m_is)
                    m_oos = trade_returns_short(c[split:], h[split:], l[split:], atr[split:],
                                                sigs[sigs >= split] - split, horizon, sl, COST)
                    if m_oos["n"]: oos_cvd.append(m_oos)
                    rsigs, rlvls = find_rejection_signals(df, trend, control=True, rng=rng)
                    m_is_r = trade_returns_short(c[:split], h[:split], l[:split], atr[:split],
                                                 rsigs[rsigs < split], horizon, sl, COST)
                    if m_is_r["n"]: is_rnd.append(m_is_r)
                    m_oos_r = trade_returns_short(c[split:], h[split:], l[split:], atr[split:],
                                                  rsigs[rsigs >= split] - split, horizon, sl, COST)
                    if m_oos_r["n"]: oos_rnd.append(m_oos_r)
                key = f"cvd_t{trend}_h{horizon}_sl{sl}"
                results[key] = {"trend": trend, "horizon": horizon, "sl_atr": sl,
                                "CVD": {"IS": agg(is_cvd), "OOS": agg(oos_cvd)},
                                "CONTROL_random": {"IS": agg(is_rnd), "OOS": agg(oos_rnd)}}

    out = {"metadata": {"assets": len(data), "cvd_window": CVD_W, "maxwait": MAXWAIT,
                         "cost_roundtrip": COST, "signal": "CVD-peak-high rejection -> short",
                         "runtime_sec": round(time.time() - t0, 1)}, "results": results}
    (REPORTS / "cvd_rejection_summary.json").write_text(json.dumps(out, indent=2))

    L = ["# CVD-Peak-High Rejection Test (short)\n"]
    L.append("**Pattern:** HTF downtrend → mark previous CVD high (high of CVD-peak candle) → "
             "price TESTS the level but NO candle closes above it (rejection) → SHORT. "
             "Trend-aligned (short in downtrend) = TC-09-compliant.\n")
    L.append(f"**Universe:** {len(data)} 4h assets · CVD = rolling sum of delta ({CVD_W} bars) · "
             f"maxwait={MAXWAIT} · cost {COST:.2%} · IS/OOS 75/25 · SHORT with ATR stop/time-stop\n")
    L.append("**Control:** identical rejection logic but level = a *random* prior candle high. "
             "If CVD-peak level is special for rejection, CVD OOS R > control OOS R.\n")
    L.append("## OOS results\n")
    L.append("| Config | CVD meanR | CVD t | CVD n | Control meanR | Ctrl t | Ctrl n |")
    L.append("|---|---|---|---|---|---|---|")
    for k, r in results.items():
        cv, rn = r["CVD"]["OOS"], r["CONTROL_random"]["OOS"]
        L.append(f"| {k} | {cv['meanR']:+.4f} | {cv['t']:+.2f} | {cv['n']} | "
                 f"{rn['meanR']:+.4f} | {rn['t']:+.2f} | {rn['n']} |")
    L.append("")
    n_pos = sum(1 for r in results.values() if r["CVD"]["OOS"]["meanR"] > 0)
    n_beat = sum(1 for r in results.values()
                 if r["CVD"]["OOS"]["meanR"] > r["CONTROL_random"]["OOS"]["meanR"]
                 and r["CVD"]["OOS"]["n"] > 0)
    L.append("## Interpretation\n")
    L.append(f"**{len(results)} configs tested. {n_pos} positive CVD OOS. {n_beat}/{len(results)} "
             f"CVD configs beat their random-high control.** "
             "A real rejection edge must show (1) positive OOS meanR after cost, and "
             "(2) CVD-peak level outperforming the random-high control for rejection. "
             "If CVD ≈ control, the rejection is just 'any resistance holding', not orderflow-specific.\n")
    (REPORTS / "cvd_rejection_report.md").write_text("\n".join(L))
    print(f"[done] wrote reports/cvd_rejection_* ({time.time()-t0:.1f}s)")
    for k, r in list(results.items())[:12]:
        cv, rn = r["CVD"]["OOS"], r["CONTROL_random"]["OOS"]
        print(f"  {k}: CVD {cv['meanR']:+.4f} t{cv['t']:+.2f} n{cv['n']}  |  ctrl {rn['meanR']:+.4f} t{rn['t']:+.2f} n{rn['n']}")


if __name__ == "__main__":
    main()
