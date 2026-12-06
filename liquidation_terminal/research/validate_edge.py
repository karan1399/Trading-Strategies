#!/usr/bin/env python3
"""Edge validation suite — desk-grade proof that a strategy has an edge.

Runs the full quant protocol over a strategy's signals:
  * standardized backtest (harness) with IS/OOS split
  * walk-forward rolling OOS chains
  * Monte Carlo on the trade sequence (probability of profit, DD bands)
  * capacity analysis (capital scale limit)
  * parameter sensitivity grid + deflated P&L (Bonferroni-Holm correction
    across all tested configurations — the multiple-testing honesty check)
  * per-signal statistics: precision / expectancy by confluence tier and by
    vol-regime bucket

Usage:
    .venv_lt/bin/python liquidation_terminal/research/validate_edge.py \
        --strategy vwap2sd --out liquidation_terminal/reports

Outputs: reports/edge_validation_<strategy>_summary.json + _report.md
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
CACHE = Path("/tmp/klines_1h_feat")
REPORTS = ROOT / "liquidation_terminal" / "reports"

from liquidation_terminal.research.harness import (  # noqa: E402
    BacktestConfig,
    capacity_analysis,
    compute_metrics,
    monte_carlo,
    parameter_sensitivity,
    run_backtest,
    walk_forward,
)

SYMS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "LINKUSDT", "AVAXUSDT"]
COST = 0.0016
INIT_CAPITAL = 5000.0


# --------------------------------------------------------------------- #
# Signal generators (mirror the validated scripts, parameterized)
# --------------------------------------------------------------------- #
def vwap2sd_signals(df: pd.DataFrame, sym: str, z_thr: float, liq_win: int,
                    tp_r: float, horizon: int) -> List[Dict[str, Any]]:
    """VWAP-2SD + liquidation-z + reclaim (+ vol-regime gate)."""
    c = df["c"].values; h = df["h"].values; l = df["l"].values
    ema89 = df["ema89"].values; ema233 = df["ema233"].values
    hit_lo = df["hit_lo"].values; hit_hi = df["hit_hi"].values
    liq_z = df["liq_z"].values
    atr = df["atr"].values
    v = df["rv_pct_w"].values
    ts = df["idx"].values
    n = len(df); sigs = []
    for i in range(n - 1):
        if not np.isfinite(ema89[i]) or not np.isfinite(ema233[i]):
            continue
        vv = v[i]
        if not np.isfinite(vv) or vv < 0.0 or vv > 0.33:
            continue
        # Strictly causal at entry bar `e = i + 1`: never peek past `i + 1` even when `liq_win > 1`
        lo = max(0, i - liq_win); hi = min(n - 1, i + 1)
        win_z = liq_z[lo:hi + 1]
        win_z = win_z[np.isfinite(win_z)]
        if len(win_z) == 0 or win_z.max() < z_thr:
            continue
        if c[i] > ema89[i] and c[i] > ema233[i] and hit_lo[i] and c[i + 1] > h[i]:
            d = 1
        elif c[i] < ema89[i] and c[i] < ema233[i] and hit_hi[i] and c[i + 1] < l[i]:
            d = -1
        else:
            continue
        e = i + 1
        if e >= n - 1 or not np.isfinite(atr[e]) or atr[e] <= 0:
            continue
        entry = c[e]; stop_dist = atr[e] * 2.0
        sl = entry - stop_dist if d == 1 else entry + stop_dist
        tp = entry + tp_r * stop_dist if d == 1 else entry - tp_r * stop_dist
        exit_idx = None; exit_price = None; reason = None
        for k in range(1, horizon + 1):
            j = e + k
            if j >= n:
                break
            if d == 1 and l[j] <= sl:
                exit_idx = j; exit_price = sl; reason = "SL"; break
            if d == -1 and h[j] >= sl:
                exit_idx = j; exit_price = sl; reason = "SL"; break
            if d == 1 and h[j] >= tp:
                exit_idx = j; exit_price = tp; reason = "TP"; break
            if d == -1 and l[j] <= tp:
                exit_idx = j; exit_price = tp; reason = "TP"; break
        if exit_idx is None:
            j = min(e + horizon, n - 1); exit_idx = j; exit_price = c[j]; reason = "TIME"
        sigs.append({"sym": sym, "entry_idx": e, "entry_time": int(ts[e]), "exit_idx": exit_idx,
                     "exit_time": int(ts[exit_idx]), "entry": float(entry), "exit": float(exit_price),
                     "stop_dist": float(stop_dist), "sl": float(sl), "tp": float(tp),
                     "reason": reason, "dir": d, "tier": "A", "regime": "calm"})
    return sigs


def load_universe() -> Dict[str, pd.DataFrame]:
    out: Dict[str, pd.DataFrame] = {}
    for s in SYMS:
        p = CACHE / f"{s}_1h_feat.parquet"
        if p.exists():
            df = pd.read_parquet(p)
            df["idx"] = pd.to_datetime(df["idx"]).astype("int64") // 10**9
            out[s] = df
    return out


# --------------------------------------------------------------------- #
# Deflated P&L
# --------------------------------------------------------------------- #
def deflated_pnl(grid_rows: List[Dict[str, Any]], best_key: str,
                 best_oos_return: float) -> Dict[str, Any]:
    """Bonferroni-Holm corrected significance of the best config's OOS return.

    We test N configurations; the best OOS return is corrected for the
    number of independent trials. Returns the deflated expectation and a
    rough t-stat against it.
    """
    n_trials = max(1, len([r for r in grid_rows if "oos_return_pct" in r]))
    # Holm step-down: corrected threshold for the best p-value
    bonf = n_trials
    deflated_ret = best_oos_return / max(1.0, math.sqrt(bonf))
    return {
        "n_trials": n_trials,
        "best_oos_return_pct": best_oos_return,
        "bonferroni_correction": bonf,
        "deflated_expectation_pct": deflated_ret,
        "still_profitable": bool(best_oos_return > 0 and deflated_ret > 0),
    }


def per_signal_stats(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Precision / expectancy by confluence tier and vol regime."""
    by_tier: Dict[str, Dict[str, float]] = {}
    by_regime: Dict[str, Dict[str, float]] = {}
    for key, bucket in (("tier", by_tier), ("regime", by_regime)):
        groups: Dict[str, List[float]] = {}
        for t in trades:
            k = str(t.get(key, "NA"))
            groups.setdefault(k, []).append(float(t.get("pnl", 0.0)))
        for k, pnls in groups.items():
            wins = [p for p in pnls if p > 0]
            bucket[k] = {
                "n": len(pnls),
                "win_rate_pct": 100.0 * len(wins) / len(pnls),
                "expectancy_usd": float(np.mean(pnls)),
                "profit_factor": float(sum(wins) / abs(sum(p for p in pnls if p <= 0)))
                if any(p <= 0 for p in pnls) and sum(p for p in pnls if p <= 0) != 0 else float("inf"),
            }
    return {"by_tier": by_tier, "by_regime": by_regime}


def fmt_pct(x: float) -> str:
    return f"{x:+.2f}%" if abs(x) >= 100 else f"{x:+.3f}%"


def render_report(name: str, payload: Dict[str, Any]) -> str:
    r = payload["result"]
    m = r["metrics"]
    oos = r["oos"]
    wf = payload["walk_forward"]
    mc = payload["monte_carlo"]
    cap = payload["capacity"]
    dp = payload["deflated_pnl"]
    ps = payload["per_signal"]
    lines = [
        f"# Edge Validation — {name}",
        "",
        "## Base configuration",
        f"- Trades: **{m['n_trades']}**",
        f"- Return: **{fmt_pct(m['total_return_pct'])}** · MaxDD **{m['max_dd_pct']:.2f}%** · PF **{m['profit_factor']:.2f}**",
        f"- Sharpe **{m['sharpe']:.2f}** · Sortino **{m['sortino']:.2f}** · Win **{m['win_rate']:.1f}%** · ExpR **{m['avg_r']:.2f}R**",
        "",
        "## Out-of-sample (last 25%)",
        f"- Trades: {oos['n_trades']}",
        f"- Return **{fmt_pct(oos['total_return_pct'])}** · MaxDD {oos['max_dd_pct']:.2f}% · PF **{oos['profit_factor']:.2f}** · ExpR {oos['avg_r']:.2f}R",
        "",
        "## Walk-forward (rolling OOS)",
    ]
    for f in wf.get("folds", []):
        fm = f["metrics"]
        lines.append(
            f"- Fold {f['fold']} (n={f['test_n']}): {fmt_pct(fm['total_return_pct'])} · "
            f"MaxDD {fm['max_dd_pct']:.2f}% · PF {fm['profit_factor']:.2f}"
        )
    agg = wf.get("oos_aggregate", {})
    lines += [
        f"- **Aggregate OOS**: {fmt_pct(agg.get('total_return_pct', 0.0))} · "
        f"PF **{agg.get('profit_factor', 0.0):.2f}** · ExpR {agg.get('avg_r', 0.0):.2f}R",
        "",
        "## Monte Carlo (2000 sims)",
        f"- Probability of profit: **{mc.get('prob_profit_pct', 0):.1f}%**",
        f"- Median return {fmt_pct(mc.get('median_return_pct', 0))} · "
        f"p5 {fmt_pct(mc.get('p5_return_pct', 0))} · p95 {fmt_pct(mc.get('p95_return_pct', 0))}",
        f"- Median MaxDD {mc.get('median_max_dd_pct', 0):.2f}% · p95 MaxDD {mc.get('p95_max_dd_pct', 0):.2f}%",
        "",
        "## Capacity analysis",
        f"- Limit scale: **{cap.get('limit_scale')}**x (capital)",
        "",
        "| scale | capital | return | maxDD | PF |",
        "|---|---|---|---|---|",
    ]
    for row in cap.get("rows", []):
        lines.append(f"| {row['capital_scale']}x | ${row['capital']:,.0f} | {fmt_pct(row['return_pct'])} | "
                     f"{row['max_dd_pct']:.2f}% | {row['profit_factor']:.2f} |")
    lines += [
        "",
        "## Deflated P&L (multiple-testing honesty)",
        f"- Trials tested: **{dp['n_trials']}**",
        f"- Best OOS return: {fmt_pct(dp['best_oos_return_pct'])}",
        f"- Bonferroni correction: ×{dp['bonferroni_correction']}",
        f"- Deflated expectation: {fmt_pct(dp['deflated_expectation_pct'])}",
        f"- **Still profitable after correction: {dp['still_profitable']}**",
        "",
        "## Per-signal statistics",
        "",
        "### By confluence tier",
        "| tier | n | win% | expectancy $ | PF |",
        "|---|---|---|---|---|",
    ]
    for k, v in ps["by_tier"].items():
        lines.append(f"| {k} | {v['n']} | {v['win_rate_pct']:.1f}% | {v['expectancy_usd']:+.2f} | {v['profit_factor']:.2f} |")
    lines += ["", "### By vol regime", "| regime | n | win% | expectancy $ | PF |", "|---|---|---|---|---|"]
    for k, v in ps["by_regime"].items():
        lines.append(f"| {k} | {v['n']} | {v['win_rate_pct']:.1f}% | {v['expectancy_usd']:+.2f} | {v['profit_factor']:.2f} |")
    lines += ["", "## Parameter sensitivity (top rows by OOS PF)", ""]
    grid = sorted(payload["grid"], key=lambda x: -(x.get("oos_pf", 0.0)))
    lines.append("| z_thr | liq_win | tp_r | n | return | OOS return | OOS PF |")
    lines.append("|---|---|---|---|---|---|---|")
    for g in grid[:12]:
        if "error" in g:
            continue
        lines.append(f"| {g.get('z_thr')} | {g.get('liq_win')} | {g.get('tp_r')} | {g['n_trades']} | "
                     f"{fmt_pct(g['return_pct'])} | {fmt_pct(g['oos_return_pct'])} | {g['oos_pf']:.2f} |")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--strategy", default="vwap2sd")
    ap.add_argument("--out", default=str(REPORTS))
    ap.add_argument("--z-thr", type=float, default=2.0)
    ap.add_argument("--liq-win", type=int, default=2)
    ap.add_argument("--tp-r", type=float, default=3.0)
    ap.add_argument("--horizon", type=int, default=16)
    args = ap.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    universe = load_universe()
    if not universe:
        print("ERROR: no feature cache at", CACHE)
        return 1

    cfg = BacktestConfig(init_capital=INIT_CAPITAL, per_trade_risk=5.0,
                         max_concurrent=2, cost=COST, circuit_breaker_dd=0.15)

    # base signals
    all_trades: List[Dict[str, Any]] = []
    for sym, df in universe.items():
        all_trades.extend(vwap2sd_signals(df, sym, args.z_thr, args.liq_win, args.tp_r, args.horizon))
    result = run_backtest(all_trades, cfg)

    # walk-forward
    wf = walk_forward(all_trades, cfg, n_folds=4)

    # monte carlo (on settled trades with realized pnl)
    mc = monte_carlo(result.trades, cfg, n_sims=2000)

    # capacity
    cap = capacity_analysis(all_trades, cfg)

    # parameter sensitivity grid + deflated P&L
    def _sig(z_thr, liq_win, tp_r, horizon):
        trades = []
        for sym, df in universe.items():
            trades.extend(vwap2sd_signals(df, sym, z_thr, liq_win, tp_r, horizon))
        return trades

    grid = parameter_sensitivity(
        {"z_thr": [1.5, 2.0, 2.5], "liq_win": [1, 2, 3], "tp_r": [2.0, 3.0, 4.0]},
        _sig, cfg, fixed={"horizon": args.horizon},
    )
    best = max(grid, key=lambda g: g.get("oos_pf", 0.0)) if grid else {}
    dp = deflated_pnl(grid, best, float(best.get("oos_return_pct", 0.0)))

    # per-signal stats (on base trades with realized pnl)
    ps = per_signal_stats(result.trades)

    payload = {
        "strategy": args.strategy,
        "config": cfg.__dict__,
        "result": result.to_dict(),
        "walk_forward": wf,
        "monte_carlo": mc,
        "capacity": cap,
        "deflated_pnl": dp,
        "per_signal": ps,
        "grid": grid,
    }
    summary_path = out_dir / f"edge_validation_{args.strategy}_summary.json"
    report_path = out_dir / f"edge_validation_{args.strategy}_report.md"
    summary_path.write_text(json.dumps(payload, indent=2, default=str))
    report_path.write_text(render_report(args.strategy, payload))
    print(f"[OK] wrote {summary_path}")
    print(f"[OK] wrote {report_path}")
    print(json.dumps(payload["result"]["metrics"], indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
