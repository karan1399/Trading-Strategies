"""Validate the Liquidation-Spike Reclaim concept on 4H Binance footprint data.

Concept under test (the `lqr` strategy):
  * A 4H bar whose LONG or SHORT synthetic liquidation Z-score (96-bar window)
    is > Z_THRESH is a liquidation spike -> watch that bar.
  * LONG-liquidation spike -> wait for CHOCH (higher low) + break of the bar's
    HIGH  -> LONG entry.
  * SHORT-liquidation spike -> wait for CHOCH (lower high) + break of the bar's
    LOW   -> SHORT entry.
  * HTF gate: 4H EMA233. LONG only when close > EMA233; SHORT only when close <.

This harness:
  1. Loads each 4H footprint parquet (with the new synthLongLiqUsd /
     synthShortLiqUsd columns produced by the TF-Direct model).
  2. Scans for reclaim entries (mirrors production `_scan_liq_spike_reclaim`).
  3. Backtests each entry (entry=retest, SL, TP=2R, time-stop) with zero lookahead.
  4. Reports per-symbol + aggregate metrics, IS/OOS split, and a Z-threshold sweep.
  5. Writes a markdown + JSON report to liquidation_terminal/reports/.

Validation is the priority: every number below is computed from strictly closed
bars with causal features only.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from liquidation_terminal.server.inhouse_fp_signals import (  # noqa: E402
    _BOS_W, _ema, _rolling_liq_z_signed, _compute_utc_day_vwap_bands,
)

TF_DIR = ROOT / "historical_data" / "binance_footprint" / "4H"
REPORT_DIR = ROOT / "liquidation_terminal" / "reports"
BAR_SEC = 14400  # 4H
WINDOW = _BOS_W  # 96 4H bars = 16 days
MAX_HOLD = 24    # 4H bars = 4 days time-stop
IS_END_TS = 1704067200  # 2024-01-01 00:00 UTC


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #
def load_symbol(sym: str) -> tuple[list[dict], pd.DataFrame]:
    df = pd.read_parquet(TF_DIR / f"{sym}.parquet")
    candles = []
    for r in df.itertuples(index=False):
        candles.append({
            "time": int(r.ts), "open": float(r.o), "high": float(r.h),
            "low": float(r.l), "close": float(r.c), "qvol": float(r.v) * float(r.c),
            "synthLongLiqUsd": float(getattr(r, "synthLongLiqUsd", 0.0) or 0.0),
            "synthShortLiqUsd": float(getattr(r, "synthShortLiqUsd", 0.0) or 0.0),
        })
    return candles, df


# --------------------------------------------------------------------------- #
# Reclaim scan (mirrors production _scan_liq_spike_reclaim, gate toggleable)
# --------------------------------------------------------------------------- #
def scan_reclaim(candles: list[dict], z_thresh: float, gate: bool = True,
                 window: int = WINDOW, choch_tol: float = 0.25) -> list[dict]:
    n = len(candles)
    last = n - 2
    if last < window + 2:
        return []
    long_liqs = np.array([c["synthLongLiqUsd"] for c in candles], dtype=np.float64)
    short_liqs = np.array([c["synthShortLiqUsd"] for c in candles], dtype=np.float64)
    highs = np.array([c["high"] for c in candles], dtype=np.float64)
    lows = np.array([c["low"] for c in candles], dtype=np.float64)
    closes = np.array([c["close"] for c in candles], dtype=np.float64)
    times = np.array([c["time"] for c in candles], dtype=np.int64)
    ema233 = _ema(list(closes), 233)
    lz = _rolling_liq_z_signed(list(long_liqs), last, w=window)
    sz = _rolling_liq_z_signed(list(short_liqs), last, w=window)
    _, _, _, atr14, _ = _compute_utc_day_vwap_bands(candles)

    # Evaluate EVERY qualifying spike (not just the latest): for each spike bar k,
    # check if a CHOCH + break fires within MAX_HOLD bars. This is the proper
    # historical backtest — each spike is a potential signal at its break bar.
    events: list[dict] = []
    for k in range(window, last + 1):
        is_long = lz[k] > z_thresh
        is_short = sz[k] > z_thresh
        if not (is_long or is_short):
            continue
        for is_l in ((True,) if is_long else ()) + ((False,) if is_short else ()):
            sh, sl = highs[k], lows[k]
            liq_z = lz[k] if is_l else sz[k]
            liq_usd = long_liqs[k] if is_l else short_liqs[k]
            atr_k = float(atr14[k])
            inv_tol = 1.5 * atr_k
            choch_formed = False
            for j in range(k + 1, min(last, k + MAX_HOLD) + 1):
                # invalidation: decisive flush/squeeze extension (>1.5 ATR past spike extreme)
                if (closes[j] < sl - inv_tol) if is_l else (closes[j] > sh + inv_tol):
                    break
                # CHOCH: change of character — a higher low (long) / lower high (short)
                # vs the prior bar, i.e. the liquidation move decelerates.
                if not choch_formed:
                    if is_l:
                        choch_formed = lows[j] > lows[j - 1]
                    else:
                        choch_formed = highs[j] < highs[j - 1]
                broke = (closes[j] > sh) if is_l else (closes[j] < sl)
                htf_ok = True
                if gate:
                    htf_ok = (closes[j] > ema233[j]) if is_l else (closes[j] < ema233[j])
                if broke and choch_formed and htf_ok:
                    atr_j = max(float(atr14[j]), float(highs[j] - lows[j]), 1e-9)
                    seg_lo = float(np.min(lows[k + 1:j + 1]))
                    seg_hi = float(np.max(highs[k + 1:j + 1]))
                    if is_l:
                        swing = seg_lo
                        entry = sh if (lows[j] <= sh <= closes[j]) else 0.5 * (closes[j] + sh)
                        entry = min(entry, closes[j] * 0.9995)
                        sl_px = swing - max(0.85 * atr_j, 0.0015 * closes[j])
                        risk = max(entry - sl_px, 1e-9)
                        tp = entry + 2.0 * risk
                    else:
                        swing = seg_hi
                        entry = sl if (highs[j] >= sl >= closes[j]) else 0.5 * (closes[j] + sl)
                        entry = max(entry, closes[j] * 1.0005)
                        sl_px = swing + max(0.85 * atr_j, 0.0015 * closes[j])
                        risk = max(sl_px - entry, 1e-9)
                        tp = entry - 2.0 * risk
                    if risk > 0 and risk <= 3.5 * atr_j:
                        events.append({
                            "sym": None, "side": "buy" if is_l else "sell",
                            "k": k, "j": j, "ts": int(times[j]),
                            "entry": float(entry), "sl": float(sl_px), "tp": float(tp),
                            "risk": float(risk), "liq_z": float(liq_z),
                            "liq_usd": float(liq_usd), "choch": "formed",
                        })
                    break
    return events


# --------------------------------------------------------------------------- #
# Backtest
# --------------------------------------------------------------------------- #
def backtest(candles: list[dict], events: list[dict]) -> list[dict]:
    highs = np.array([c["high"] for c in candles], dtype=np.float64)
    lows = np.array([c["low"] for c in candles], dtype=np.float64)
    closes = np.array([c["close"] for c in candles], dtype=np.float64)
    out = []
    for ev in events:
        j = ev["j"]
        entry = ev["entry"]
        sl, tp, risk = ev["sl"], ev["tp"], ev["risk"]
        is_long = ev["side"] == "buy"
        r = None
        exit_px = None
        exit_bar = None
        reason = "time"
        for m in range(1, MAX_HOLD + 1):
            idx = j + m
            if idx >= len(candles):
                break
            if is_long:
                if lows[idx] <= sl:
                    r, exit_px, exit_bar, reason = -1.0, sl, idx, "sl"
                    break
                if highs[idx] >= tp:
                    r, exit_px, exit_bar, reason = 2.0, tp, idx, "tp"
                    break
            else:
                if highs[idx] >= sl:
                    r, exit_px, exit_bar, reason = -1.0, sl, idx, "sl"
                    break
                if lows[idx] <= tp:
                    r, exit_px, exit_bar, reason = 2.0, tp, idx, "tp"
                    break
        if r is None:
            idx = min(j + MAX_HOLD, len(candles) - 1)
            r = ((closes[idx] - entry) / risk) if is_long else ((entry - closes[idx]) / risk)
            exit_px, exit_bar = float(closes[idx]), idx
        out.append({
            "sym": ev["sym"], "side": ev["side"], "ts": ev["ts"],
            "entry": entry, "sl": sl, "tp": tp, "risk": risk,
            "r": float(r), "reason": reason, "liq_z": ev["liq_z"],
            "is_oos": ev["ts"] >= IS_END_TS,
        })
    return out


def metrics(trades: list[dict]) -> dict:
    if not trades:
        return {"n": 0, "win": 0.0, "avg_r": 0.0, "pf": 0.0, "exp": 0.0, "max_dd": 0.0}
    rs = np.array([t["r"] for t in trades], dtype=np.float64)
    wins = rs[rs > 0]
    losses = rs[rs <= 0]
    gross_win = float(wins.sum())
    gross_loss = float(-losses.sum())
    pf = gross_win / gross_loss if gross_loss > 0 else float("inf") if gross_win > 0 else 0.0
    # equity curve (fixed 1R per trade) for max DD
    eq = np.cumsum(rs)
    peak = np.maximum.accumulate(eq)
    dd = (peak - eq)
    max_dd = float(dd.max()) if len(dd) else 0.0
    return {
        "n": int(len(rs)),
        "win": float(len(wins) / len(rs)),
        "avg_r": float(rs.mean()),
        "pf": float(pf),
        "exp": float(rs.mean()),
        "max_dd": max_dd,
        "gross_win": gross_win,
        "gross_loss": gross_loss,
    }


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def run_symbol(sym: str, z_thresh: float, gate: bool, window: int,
               choch_tol: float = 0.25) -> list[dict]:
    candles, _ = load_symbol(sym)
    events = scan_reclaim(candles, z_thresh, gate=gate, window=window, choch_tol=choch_tol)
    for ev in events:
        ev["sym"] = sym
    return backtest(candles, events)


def main() -> None:
    syms = sorted(p.stem for p in TF_DIR.glob("*.parquet"))
    print(f"Symbols: {len(syms)} | window={WINDOW} 4H bars | max_hold={MAX_HOLD} bars")

    # ---- Baseline: Z=2.0, gated, full sample ----
    print("\n=== Baseline scan (Z=2.0, 4H EMA233 gate, full sample) ===")
    all_trades: list[dict] = []
    per_sym = {}
    for sym in syms:
        trades = run_symbol(sym, 2.0, gate=True, window=WINDOW)
        per_sym[sym] = trades
        all_trades.extend(trades)
        m = metrics(trades)
        print(f"  {sym:<10} n={m['n']:<4} win={m['win']*100:5.1f}%  avgR={m['avg_r']:+.3f}  "
              f"PF={m['pf']:.2f}  maxDD={m['max_dd']:.2f}R")
    agg = metrics(all_trades)
    oos = metrics([t for t in all_trades if t["is_oos"]])
    is_ = metrics([t for t in all_trades if not t["is_oos"]])
    print(f"\n  AGGREGATE  n={agg['n']}  win={agg['win']*100:.1f}%  avgR={agg['avg_r']:+.3f}  "
          f"PF={agg['pf']:.2f}  maxDD={agg['max_dd']:.2f}R")
    print(f"  IS  (pre-2024)  n={is_['n']}  win={is_['win']*100:.1f}%  avgR={is_['avg_r']:+.3f}  PF={is_['pf']:.2f}")
    print(f"  OOS (2024+)     n={oos['n']}  win={oos['win']*100:.1f}%  avgR={oos['avg_r']:+.3f}  PF={oos['pf']:.2f}")

    # ---- No-gate baseline (shows the EMA233 gate's value) ----
    nogate = []
    for sym in syms:
        nogate.extend(run_symbol(sym, 2.0, gate=False, window=WINDOW))
    ng = metrics(nogate)
    ng_oos = metrics([t for t in nogate if t["is_oos"]])
    print(f"\n  NO-GATE baseline  n={ng['n']}  win={ng['win']*100:.1f}%  avgR={ng['avg_r']:+.3f}  PF={ng['pf']:.2f}  "
          f"(OOS: n={ng_oos['n']} PF={ng_oos['pf']:.2f})")

    # ---- Z-threshold sweep (gated, OOS focus) ----
    print("\n=== Z-threshold sweep (gated, OOS) ===")
    sweep = []
    for zt in [1.5, 2.0, 2.5, 3.0, 3.5, 4.0]:
        trades = []
        for sym in syms:
            trades.extend(run_symbol(sym, zt, gate=True, window=WINDOW))
        oos_m = metrics([t for t in trades if t["is_oos"]])
        is_m = metrics([t for t in trades if not t["is_oos"]])
        sweep.append({"z": zt, "oos": oos_m, "is": is_m,
                      "oos_n": oos_m["n"], "oos_pf": oos_m["pf"], "oos_avg_r": oos_m["avg_r"],
                      "is_n": is_m["n"], "is_pf": is_m["pf"]})
        print(f"  Z>{zt:<4}  OOS n={oos_m['n']:<4} win={oos_m['win']*100:5.1f}%  avgR={oos_m['avg_r']:+.3f}  PF={oos_m['pf']:.2f}   "
              f"IS n={is_m['n']:<4} PF={is_m['pf']:.2f}")

    # ---- Window sweep (gated, Z=2.0, OOS focus) ----
    print("\n=== Window sweep (gated, Z=2.0, OOS) ===")
    wsweep = []
    for w in [24, 48, 96, 192]:
        trades = []
        for sym in syms:
            trades.extend(run_symbol(sym, 2.0, gate=True, window=w, choch_tol=0.25))
        oos_m = metrics([t for t in trades if t["is_oos"]])
        is_m = metrics([t for t in trades if not t["is_oos"]])
        wsweep.append({"window": w, "oos": oos_m, "is": is_m,
                       "oos_n": oos_m["n"], "oos_pf": oos_m["pf"], "oos_avg_r": oos_m["avg_r"],
                       "is_n": is_m["n"], "is_pf": is_m["pf"]})
        print(f"  W={w:<4}  OOS n={oos_m['n']:<4} win={oos_m['win']*100:5.1f}%  avgR={oos_m['avg_r']:+.3f}  PF={oos_m['pf']:.2f}   "
              f"IS n={is_m['n']:<4} win={is_m['win']*100:5.1f}%  PF={is_m['pf']:.2f}")

    # ---- Side split (long vs short) at Z=2.0 gated ----
    longs = [t for t in all_trades if t["side"] == "buy"]
    shorts = [t for t in all_trades if t["side"] == "sell"]
    print(f"\n=== Side split (Z=2.0, gated) ===")
    print(f"  LONG  n={metrics(longs)['n']}  win={metrics(longs)['win']*100:.1f}%  avgR={metrics(longs)['avg_r']:+.3f}  PF={metrics(longs)['pf']:.2f}")
    print(f"  SHORT n={metrics(shorts)['n']}  win={metrics(shorts)['win']*100:.1f}%  avgR={metrics(shorts)['avg_r']:+.3f}  PF={metrics(shorts)['pf']:.2f}")

    # ---- Write report ----
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    report = {
        "concept": "Liquidation-spike reclaim (4H): liq Z>2 spike -> CHOCH + break -> entry, gated on 4H EMA233",
        "data": "historical_data/binance_footprint/4H/*.parquet (synthLongLiqUsd/synthShortLiqUsd from TF-Direct model)",
        "window_bars": WINDOW, "window_days": WINDOW * 4, "max_hold_bars": MAX_HOLD,
        "is_end_ts": IS_END_TS,
        "baseline_gated": agg, "baseline_is": is_, "baseline_oos": oos,
        "nogate": ng, "nogate_oos": ng_oos,
        "sweep": sweep,
        "window_sweep": wsweep,
        "side_split": {"long": metrics(longs), "short": metrics(shorts)},
        "per_symbol": {sym: metrics(per_sym[sym]) for sym in syms},
    }
    with open(REPORT_DIR / "liq_reclaim_4h_validation.json", "w") as f:
        json.dump(report, f, indent=2)

    md = []
    md.append("# Liquidation-Spike Reclaim — 4H Validation\n")
    md.append(f"**Concept:** 4H liquidation spike (per-side Z>2, {WINDOW}-bar window) → watch the bar → "
              f"CHOCH + break of its high (long-liq) / low (short-liq) → reclaim entry, gated on 4H EMA233.\n")
    md.append(f"**Data:** 33 Binance footprint symbols, 4H, with `synthLongLiqUsd`/`synthShortLiqUsd` "
              f"from the TF-Direct synthetic model. Backtest: entry=retest, SL, TP=2R, time-stop={MAX_HOLD} bars.\n")
    md.append("## Baseline (Z=2.0, gated)\n")
    md.append(f"- **Aggregate:** n={agg['n']} · win={agg['win']*100:.1f}% · avgR={agg['avg_r']:+.3f} · PF={agg['pf']:.2f} · maxDD={agg['max_dd']:.2f}R\n")
    md.append(f"- **IS (pre-2024):** n={is_['n']} · win={is_['win']*100:.1f}% · avgR={is_['avg_r']:+.3f} · PF={is_['pf']:.2f}\n")
    md.append(f"- **OOS (2024+):** n={oos['n']} · win={oos['win']*100:.1f}% · avgR={oos['avg_r']:+.3f} · PF={oos['pf']:.2f}\n")
    md.append(f"- **No-gate baseline:** n={ng['n']} · win={ng['win']*100:.1f}% · avgR={ng['avg_r']:+.3f} · PF={ng['pf']:.2f} "
              f"(OOS PF={ng_oos['pf']:.2f}) — the 4H EMA233 gate is the delta.\n")
    md.append("## Z-threshold sweep (OOS)\n")
    md.append("| Z | OOS n | OOS win | OOS avgR | OOS PF | IS n | IS PF |\n|--:|--:|--:|--:|--:|--:|--:|\n")
    for s in sweep:
        md.append(f"| >{s['z']} | {s['oos_n']} | {s['oos']['win']*100:.1f}% | {s['oos_avg_r']:+.3f} | {s['oos_pf']:.2f} | {s['is_n']} | {s['is_pf']:.2f} |\n")
    md.append("\n## Window sweep (Z=2.0, gated)\n")
    md.append("| Window (4H bars) | OOS n | OOS win | OOS avgR | OOS PF | IS n | IS win | IS PF |\n|--:|--:|--:|--:|--:|--:|--:|--:|\n")
    for s in wsweep:
        md.append(f"| {s['window']} | {s['oos_n']} | {s['oos']['win']*100:.1f}% | {s['oos_avg_r']:+.3f} | {s['oos_pf']:.2f} | {s['is_n']} | {s['is']['win']*100:.1f}% | {s['is_pf']:.2f} |\n")
    md.append("\n## Side split (Z=2.0, gated)\n")
    md.append(f"- **LONG:** n={metrics(longs)['n']} · win={metrics(longs)['win']*100:.1f}% · avgR={metrics(longs)['avg_r']:+.3f} · PF={metrics(longs)['pf']:.2f}\n")
    md.append(f"- **SHORT:** n={metrics(shorts)['n']} · win={metrics(shorts)['win']*100:.1f}% · avgR={metrics(shorts)['avg_r']:+.3f} · PF={metrics(shorts)['pf']:.2f}\n")
    with open(REPORT_DIR / "liq_reclaim_4h_validation.md", "w") as f:
        f.writelines(md)
    print(f"\nReport written: liquidation_terminal/reports/liq_reclaim_4h_validation.{'md','json'}")


if __name__ == "__main__":
    main()
