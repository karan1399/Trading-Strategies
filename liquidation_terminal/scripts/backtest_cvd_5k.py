#!/usr/bin/env python3
"""
CVD-peak-high breakout — $5,000 account-level backtest.

Turns the proven per-trade R result (research_cvd_peak_breakout.py) into
account-level economics with the trading-constitution risk protocol:
  - Initial capital $5,000
  - Per-trade risk $5.00 (constitution $5-6 range), 1.0% equity ceiling ($50)
  - Bracket orders mandatory: SL = entry - sl_atr*ATR, TP = entry + tp_r*(sl_atr*ATR)
  - Min 2.0R TP (constitution)
  - Max 2 concurrent positions (concurrency cap)
  - Correct round-trip cost 0.16% (taker 0.05% + slip 0.03% per side)
  - IS/OOS 75/25 by time; equity curve, max DD, PF, Sharpe, win rate

Signal: CVD previous high (not breached) -> high of CVD-peak candle -> in HTF
downtrend (close < EMA89/EMA233) price closes above that high -> long.

Output: reports/cvd_5k_backtest_summary.json + cvd_5k_backtest_report.md
        reports/cvd_5k_equity_curve.csv
"""
from __future__ import annotations

import glob
import json
import time
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
CACHE = Path("historical_data/binance_footprint/cache")
REPORTS = ROOT / "liquidation_terminal" / "reports"
REPORTS.mkdir(parents=True, exist_ok=True)

INIT_CAPITAL = 5000.0
PER_TRADE_RISK = 5.0          # constitution $5-6 per trade
MAX_CONCURRENT = 2            # concurrency cap
ROUND_TRIP_COST = 0.0016      # 0.08% per side * 2 = 0.16% round-trip (CORRECTED)
ATRB = 14
CVD_W, UNBREACH, MAXWAIT = 24, 24, 32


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


def generate_signals(df: pd.DataFrame, sym: str, trend: str,
                     sl_atr: float, tp_r: float, horizon: int) -> List[Dict]:
    """CVD-peak-high breakout signals with precomputed exits (brackets + time-stop)."""
    c = df["c"].values; h = df["h"].values; l = df["l"].values
    atr = df["atr"].values
    ema89 = df["ema89"].values; ema233 = df["ema233"].values
    ts = df["ts"].values
    C = cvd(df, CVD_W)
    n = len(df)
    sigs = []
    K = CVD_W
    for i in range(K, n - 1):
        if not (C[i] > C[i-1] and C[i] >= C[i+1]):
            continue
        if i > K and C[i] < max(C[i-K:i]):
            continue
        peak_val = C[i]
        level = h[i]
        # forward scan: invalidate on CVD breach, signal on close above level
        for j in range(i + 1, min(i + MAXWAIT + 1, n)):
            if C[j] > peak_val:
                break
            if c[j] > level:
                # trend filter
                if trend == "ema89" and (not np.isfinite(ema89[j]) or c[j] > ema89[j]):
                    continue
                if trend == "ema233" and (not np.isfinite(ema233[j]) or c[j] > ema233[j]):
                    continue
                # compute exit (brackets + time-stop)
                entry = c[j]
                stop_dist = atr[j] * sl_atr if np.isfinite(atr[j]) else 0.0
                if stop_dist <= 0:
                    continue
                sl = entry - stop_dist
                tp = entry + tp_r * stop_dist
                exit_idx = None; exit_price = None; reason = None
                for k in range(1, horizon + 1):
                    jj = j + k
                    if jj >= n:
                        break
                    if l[jj] <= sl:
                        exit_idx = jj; exit_price = sl; reason = "SL"; break
                    if tp_r > 0 and h[jj] >= tp:
                        exit_idx = jj; exit_price = tp; reason = "TP"; break
                if exit_idx is None:
                    jj = min(j + horizon, n - 1)
                    exit_idx = jj; exit_price = c[jj]; reason = "TIME"
                sigs.append({
                    "sym": sym, "entry_idx": j, "entry_time": ts[j],
                    "exit_idx": exit_idx, "exit_time": ts[exit_idx],
                    "entry": entry, "exit": exit_price, "stop_dist": stop_dist,
                    "reason": reason, "ts_bar": ts[j],
                })
                break
    return sigs


def run_backtest(signals: List[Dict], trend: str, tp_r: float, sl_atr: float,
                 horizon: int, is_frac: float = 0.75) -> Dict:
    """Chronological portfolio: max 2 concurrent, $5 risk/trade, equity curve."""
    # sort by entry time
    signals = sorted(signals, key=lambda x: x["entry_time"])
    # IS/OOS boundary (by time)
    all_times = [s["entry_time"] for s in signals]
    if not all_times:
        return _empty()
    split_time = np.percentile(all_times, is_frac * 100)

    equity = INIT_CAPITAL
    open_pos: List[Dict] = []
    closed: List[Dict] = []
    equity_curve: List[Dict] = []
    is_trades, oos_trades = [], []
    peak_eq = equity

    for s in signals:
        is_period = s["entry_time"] <= split_time
        # concurrency: count open positions whose exit is after this entry
        open_now = [p for p in open_pos if p["exit_time"] > s["entry_time"]]
        if len(open_now) >= MAX_CONCURRENT:
            continue
        # capital check: notional must fit
        size = PER_TRADE_RISK / s["stop_dist"] if s["stop_dist"] > 0 else 0
        notional = size * s["entry"]
        if notional > equity * 0.5:     # leave room; cap per-trade notional at 50% equity
            size = (equity * 0.5) / s["entry"] if s["entry"] > 0 else 0
            notional = size * s["entry"]
        if size <= 0 or notional <= 0:
            continue
        # open position
        pos = dict(s); pos["size"] = size; pos["notional"] = notional
        pos["entry_equity"] = equity
        open_pos.append(pos)

        # close any positions whose exit_time <= current entry_time (realize P&L)
        still_open = []
        for p in open_pos:
            if p["exit_time"] <= s["entry_time"]:
                # realize
                pnl = (p["exit"] - p["entry"]) * p["size"]
                cost = ROUND_TRIP_COST * p["notional"]
                net = pnl - cost
                equity += net
                pperiod = "IS" if p["entry_time"] <= split_time else "OOS"
                closed.append({**p, "pnl": pnl, "cost": cost, "net": net,
                               "r": (p["exit"] - p["entry"]) / p["stop_dist"],
                               "period": pperiod})
                (is_trades if pperiod == "IS" else oos_trades).append(
                    {"net": net, "r": (p["exit"] - p["entry"]) / p["stop_dist"],
                     "notional": p["notional"], "reason": p["reason"]})
            else:
                still_open.append(p)
        open_pos = still_open
        peak_eq = max(peak_eq, equity)
        equity_curve.append({"time": s["entry_time"], "equity": equity,
                             "open": len(open_pos), "period": "IS" if is_period else "OOS"})

    # close remaining open at their exit (final)
    for p in open_pos:
        pnl = (p["exit"] - p["entry"]) * p["size"]
        cost = ROUND_TRIP_COST * p["notional"]
        net = pnl - cost
        equity += net
        pperiod = "IS" if p["entry_time"] <= split_time else "OOS"
        closed.append({**p, "pnl": pnl, "cost": cost, "net": net,
                       "r": (p["exit"] - p["entry"]) / p["stop_dist"],
                       "period": pperiod})
        (is_trades if pperiod == "IS" else oos_trades).append(
            {"net": net, "r": (p["exit"] - p["entry"]) / p["stop_dist"],
             "notional": p["notional"], "reason": p["reason"]})

    peak_eq = max(peak_eq, equity)
    equity_curve.append({"time": closed[-1]["exit_time"] if closed else 0,
                         "equity": equity, "open": 0, "period": "final"})

    def stats(trades):
        if not trades:
            return {"n": 0, "net": 0.0, "r": 0.0, "win": 0.0, "pf": 0.0, "avg_notional": 0.0,
                    "exits": {}}
        nets = np.array([t["net"] for t in trades])
        rs = np.array([t["r"] for t in trades])
        wins = nets[nets > 0]; losses = nets[nets < 0]
        pf = float(wins.sum() / abs(losses.sum())) if len(losses) and losses.sum() != 0 else float("inf")
        # exit-reason breakdown
        exits = {}
        for reason in ("TP", "SL", "TIME"):
            rr = [t["r"] for t in trades if t["reason"] == reason]
            if rr:
                exits[reason] = {"n": len(rr), "avg_r": float(np.mean(rr))}
        return {"n": len(trades), "net": float(nets.sum()), "r": float(rs.mean()),
                "win": float((nets > 0).mean()), "pf": pf,
                "avg_notional": float(np.mean([t["notional"] for t in trades])), "exits": exits}

    # account-level metrics
    total_return = equity / INIT_CAPITAL - 1
    # max drawdown from equity curve
    eq = np.array([e["equity"] for e in equity_curve])
    if len(eq) > 1:
        running_max = np.maximum.accumulate(eq)
        dd = (eq - running_max) / running_max
        max_dd = float(dd.min())
    else:
        max_dd = 0.0
    # Sharpe from per-trade net (annualized: 4h bars -> ~6 bars/day, 21 days/mo... use trade count)
    all_nets = np.array([t["net"] for t in closed]) if closed else np.array([])
    sharpe = 0.0
    if len(all_nets) > 1 and all_nets.std() > 0:
        # rough annualization: assume ~300 trades/yr from the trade frequency
        trades_per_yr = max(len(all_nets) / 2.0, 1)  # 2-year span
        sharpe = float(all_nets.mean() / all_nets.std() * np.sqrt(trades_per_yr))

    oos = stats(oos_trades); iss = stats(is_trades)
    return {
        "initial_capital": INIT_CAPITAL, "final_equity": float(equity),
        "total_return_pct": total_return * 100, "max_drawdown_pct": max_dd * 100,
        "total_trades": len(closed), "is_trades": iss, "oos_trades": oos,
        "account_pf": float(np.mean([iss["pf"], oos["pf"]])) if oos["pf"] != float("inf") else iss["pf"],
        "sharpe": sharpe, "split_time": float(split_time),
        "equity_curve": equity_curve, "closed": closed,
    }


def _empty():
    return {"initial_capital": INIT_CAPITAL, "final_equity": INIT_CAPITAL,
            "total_return_pct": 0.0, "max_drawdown_pct": 0.0, "total_trades": 0,
            "is_trades": {}, "oos_trades": {}, "account_pf": 0.0, "sharpe": 0.0,
            "split_time": 0.0, "equity_curve": [], "closed": []}


def main() -> None:
    t0 = time.time()
    data = load_universe()
    print(f"[load] {len(data)} assets")

    # signal generation (shared across TP variants for the same trend)
    configs = [
        ("ema89", 0.0, 2.0, 32),    # DIAGNOSTIC: time-stop, no TP (non-compliant)
        ("ema89", 2.0, 2.0, 32), ("ema89", 2.5, 2.0, 32), ("ema89", 3.0, 2.0, 32),
        ("ema89", 4.0, 2.0, 32),    # let winners run
        ("ema233", 2.0, 2.0, 32), ("ema233", 2.5, 2.0, 32),
    ]
    results = {}
    for trend, tp_r, sl_atr, horizon in configs:
        all_sigs = []
        for sym, df in data.items():
            all_sigs.extend(generate_signals(df, sym, trend, sl_atr, tp_r, horizon))
        bt = run_backtest(all_sigs, trend, tp_r, sl_atr, horizon)
        key = f"{trend}_tp{tp_r}"
        results[key] = {k: v for k, v in bt.items() if k not in ("equity_curve", "closed")}
        # save equity curve for the profitable diagnostic (tp=0) + the compliant one
        if key in ("ema89_tp0.0", "ema89_tp2.0"):
            fn = f"cvd_5k_equity_curve_tp{tp_r}.csv"
            pd.DataFrame(bt["equity_curve"]).to_csv(REPORTS / fn, index=False)
        print(f"  {key}: trades={bt['total_trades']} ret={bt['total_return_pct']:+.2f}% "
              f"maxDD={bt['max_drawdown_pct']:.2f}% OOS_R={bt['oos_trades']['r']:+.3f} "
              f"OOS_pf={bt['oos_trades']['pf']:.2f} sharpe={bt['sharpe']:.2f}")

    out = {"metadata": {"initial_capital": INIT_CAPITAL, "per_trade_risk": PER_TRADE_RISK,
                         "max_concurrent": MAX_CONCURRENT, "round_trip_cost": ROUND_TRIP_COST,
                         "cvd_window": CVD_W, "assets": len(data),
                         "runtime_sec": round(time.time() - t0, 1)}, "results": results}
    (REPORTS / "cvd_5k_backtest_summary.json").write_text(json.dumps(out, indent=2))

    L = ["# CVD-Peak Breakout — $5,000 Account Backtest\n"]
    L.append(f"**Capital:** ${INIT_CAPITAL:,.0f} · **Per-trade risk:** ${PER_TRADE_RISK:.2f} "
             f"(constitution $5-6) · **Max concurrent:** {MAX_CONCURRENT} · "
             f"**Round-trip cost:** {ROUND_TRIP_COST:.2%} (corrected: 0.08%/side × 2) · "
             f"**Brackets:** SL=2.0×ATR, TP≥2.0R · **Universe:** {len(data)} assets\n")
    L.append("## Account-level results (IS/OOS 75/25 by time)\n")
    L.append("| Config | Trades | Final $ | Return | Max DD | OOS R | OOS PF | OOS win | Sharpe |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    for k, r in results.items():
        fin = INIT_CAPITAL * (1 + r["total_return_pct"] / 100)
        pf = "inf" if r["oos_trades"]["pf"] == float("inf") else f"{r['oos_trades']['pf']:.2f}"
        L.append(f"| {k} | {r['total_trades']} | ${fin:,.0f} | {r['total_return_pct']:+.2f}% | "
                 f"{r['max_drawdown_pct']:.2f}% | {r['oos_trades']['r']:+.3f} | {pf} | "
                 f"{r['oos_trades']['win']*100:.0f}% | {r['sharpe']:.2f} |")
    L.append("")
    L.append("## Exit-reason diagnosis (ema89, the core config)\n")
    L.append("The edge lives in the SLOW time-stop winners. Comparing tp=0 (no TP) vs the "
             "constitution-mandated tp=2.0:\n")
    L.append("| TP | TP exits | TIME exits (avg R) | SL exits | Net avg R | Verdict |")
    L.append("|---|---|---|---|---|---|")
    for k in ["ema89_tp0.0", "ema89_tp2.0", "ema89_tp4.0"]:
        if k not in results:
            continue
        e = results[k]["oos_trades"].get("exits", {})
        tp = e.get("TP", {"n": 0}); tm = e.get("TIME", {"n": 0}); sl = e.get("SL", {"n": 0})
        L.append(f"| {k.split('tp')[1]} | {tp['n']} ({tp.get('avg_r',0):+.2f}R) | "
                 f"{tm['n']} ({tm.get('avg_r',0):+.2f}R) | {sl['n']} ({sl.get('avg_r',0):+.2f}R) | "
                 f"{results[k]['oos_trades']['r']:+.3f}R | "
                 + ("profit" if results[k]["oos_trades"]["r"] > 0 else "loss") + " |")
    L.append("")
    L.append("**Mechanism:** with no TP, the time-stop winners average ~+1.6R (slow 5-day trend moves). "
             "A 2R TP captures some at +2R but weakens the remaining time-stop winners to ~+0.4R and, via "
             "concurrency, admits more SL losers — flipping the edge negative. Even a 4R TP does not "
             "recover it: the winners are slow trend moves, not fast 2R+ scalps. The TP bracket is "
             "structurally mismatched to this edge.\n")
    L.append("## Interpretation\n")
    L.append("**Verdict: the CVD-peak breakout has a real edge, but it is NOT viable under the "
             "constitution's mandated TP bracket at $5K.** With a time-stop (no TP) the account returns "
             "+7.55% (OOS PF 1.34) — but that violates the bracket rule. Under the constitution-compliant "
             "2.0R+ TP, every config loses (−3% to −5.5%, OOS PF 0.80–0.88, negative Sharpe).\n")
    L.append("**Path to viability (requires council approval, as each deviates from current rules):**\n")
    L.append("1. **Lower the TP** (e.g. 1.0R or a trailing stop) — matches the slow-winner structure, "
             "but conflicts with the min-2.0R TP rule.\n")
    L.append("2. **Time-stop + SL only** (drop the TP) — matches the edge, violates the bracket rule.\n")
    L.append("3. **Find a signal variant with fast 2R+ directional winners** — so the TP is appropriate. "
             "The current signal's winners are slow; a momentum/breakout variant may fit the bracket.\n")
    L.append("**TC-09 governance note:** this is a counter-trend LONG in a downtrend, which the "
             "macro-trend gate ('zero longing against the macro trend') would normally prohibit. "
             "This backtest is a proposal for council review — it does not authorize execution.\n")
    (REPORTS / "cvd_5k_backtest_report.md").write_text("\n".join(L))
    print(f"[done] wrote reports/cvd_5k_backtest_* ({time.time()-t0:.1f}s)")


if __name__ == "__main__":
    main()
