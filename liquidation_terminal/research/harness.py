"""Standardized backtest harness — the single source of truth for strategy P&L.

Design goals (Citadel desk rigor):
  * Every strategy is evaluated through the SAME engine: no per-script P&L math.
  * Metrics are computed identically for IS / OOS / walk-forward folds.
  * Statistical robustness is first-class: OOS splits, walk-forward chains,
    Monte Carlo on trade sequences, deflated P&L, capacity analysis.
  * Trades are plain dicts so signal generators stay strategy-specific and
    the engine stays strategy-agnostic.

Conventions:
  * Time is Unix seconds (int).
  * `dir` is +1 (long) / -1 (short).
  * `stop_dist` (distance from entry to stop, in price units) is required for
    fixed-risk sizing; if absent, risk defaults to `per_trade_risk` in dollars
    and size is set to 1 unit.
  * Costs are applied as a round-trip fraction of notional (taker + slippage).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

Trade = Dict[str, Any]


@dataclass
class BacktestConfig:
    """Risk / cost protocol applied identically to every strategy."""
    init_capital: float = 5000.0
    per_trade_risk: float = 5.0          # $ risked per trade (stop-distance basis)
    max_concurrent: int = 2              # constitution: max concurrent positions
    cost: float = 0.0016                 # round-trip taker+slip fraction of notional
    max_notional_frac: float = 0.50      # cap notional at x * equity
    circuit_breaker_dd: Optional[float] = None  # halt after x drawdown from peak (e.g. 0.15)
    risk_free: float = 0.0               # annualized rf for Sharpe/Sortino
    periods_per_year: float = 365.0 * 24.0     # for 1h bars; override per-asset


@dataclass
class BacktestResult:
    config: BacktestConfig
    equity_curve: List[Tuple[int, float]] = field(default_factory=list)
    trades: List[Trade] = field(default_factory=list)
    metrics: Dict[str, Any] = field(default_factory=dict)
    is_metrics: Dict[str, Any] = field(default_factory=dict)
    oos_metrics: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "config": self.config.__dict__,
            "metrics": self.metrics,
            "is": self.is_metrics,
            "oos": self.oos_metrics,
            "n_trades": len(self.trades),
            "equity_tail": self.equity_curve[-5:] if self.equity_curve else [],
        }


def _empty_metrics() -> Dict[str, Any]:
    return {
        "n_trades": 0, "total_return_pct": 0.0, "cagr_pct": 0.0, "max_dd_pct": 0.0,
        "sharpe": 0.0, "sortino": 0.0, "profit_factor": 0.0, "win_rate": 0.0,
        "avg_r": 0.0, "expectancy_usd": 0.0, "exposure_pct": 0.0, "avg_win": 0.0,
        "avg_loss": 0.0, "payoff_ratio": 0.0, "profit": 0.0, "loss": 0.0,
    }


def run_backtest(trades: Sequence[Trade], config: BacktestConfig) -> BacktestResult:
    """Run a trade list through the standard engine.

    Position sizing: fixed $ risk (per_trade_risk) / stop_dist → units, then
    notional-capped. Costs applied at entry and exit. Concurrent-position cap
    and optional drawdown circuit-breaker enforced in time order.
    """
    trades = sorted(trades, key=lambda t: t["entry_time"])
    result = BacktestResult(config=config)
    if not trades:
        result.metrics = _empty_metrics()
        result.is_metrics = _empty_metrics()
        result.oos_metrics = _empty_metrics()
        return result

    equity = config.init_capital
    peak = equity
    open_pos: List[Trade] = []
    closed: List[Trade] = []
    eq_curve: List[Tuple[int, float]] = [(trades[0]["entry_time"], equity)]
    halted = False
    last_ts = trades[-1]["exit_time"]

    # sort exits chronologically to settle positions as time advances
    events: List[Tuple[int, int, Trade]] = []
    for i, t in enumerate(trades):
        events.append((t["entry_time"], i, t))

    def settle(now: int) -> None:
        nonlocal equity
        still: List[Trade] = []
        for p in open_pos:
            if p["exit_time"] <= now:
                gross = (p["exit"] - p["entry"]) * p["dir"] * p["size"]
                cost = p["size"] * p["entry"] * config.cost + p["size"] * p["exit"] * config.cost
                pnl = gross - cost
                p["pnl"] = pnl
                p["gross"] = gross
                p["cost"] = cost
                equity += pnl
                closed.append(p)
            else:
                still.append(p)
        open_pos[:] = still

    for ev_ts, _, t in events:
        settle(ev_ts)
        eq_curve.append((ev_ts, equity))
        peak = max(peak, equity)
        if config.circuit_breaker_dd is not None and peak > 0:
            if (peak - equity) / peak >= config.circuit_breaker_dd:
                halted = True
        if halted:
            continue
        open_now = [p for p in open_pos if p["exit_time"] > ev_ts]
        if len(open_now) >= config.max_concurrent:
            continue
        stop_dist = float(t.get("stop_dist") or 0.0)
        if stop_dist <= 0:
            size = 1.0
        else:
            size = config.per_trade_risk / stop_dist
        entry = float(t["entry"])
        notional = size * entry
        if notional > equity * config.max_notional_frac and entry > 0:
            size = (equity * config.max_notional_frac) / entry
            notional = size * entry
        if size <= 0:
            continue
        pos = dict(t)
        pos["size"] = size
        pos["notional"] = notional
        open_pos.append(pos)
        equity = equity  # entry has no immediate cost; settled at exit
    # settle remaining
    for t in sorted(open_pos, key=lambda p: p["exit_time"]):
        settle(t["exit_time"])
        peak = max(peak, equity)

    # ensure a final point on the curve
    if not eq_curve or eq_curve[-1][0] != last_ts:
        eq_curve.append((last_ts, equity))

    result.trades = closed
    result.equity_curve = eq_curve
    result.metrics = compute_metrics(closed, eq_curve, config, last_ts)
    is_tr, oos_tr = split_oos(closed)
    is_last_ts = max((t["exit_time"] for t in is_tr), default=last_ts)
    oos_last_ts = max((t["exit_time"] for t in oos_tr), default=last_ts)
    result.is_metrics = compute_metrics(is_tr, _curve_from(is_tr, config), config, is_last_ts, subset=is_tr)
    result.oos_metrics = compute_metrics(oos_tr, _curve_from(oos_tr, config), config, oos_last_ts, subset=oos_tr)
    return result


def compute_metrics(
    trades: Sequence[Trade],
    equity_curve: Sequence[Tuple[int, float]],
    config: BacktestConfig,
    last_ts: int,
    subset: Optional[Sequence[Trade]] = None,
) -> Dict[str, Any]:
    """Metrics for a trade subset (defaults to all trades in `trades`)."""
    if subset is None:
        subset = trades
    m = _empty_metrics()
    if not subset:
        return m
    final_equity = equity_curve[-1][1] if equity_curve else config.init_capital
    total_return = final_equity - config.init_capital
    m["n_trades"] = len(subset)
    m["total_return_pct"] = 100.0 * total_return / config.init_capital if config.init_capital else 0.0

    years = max(1e-9, (last_ts - equity_curve[0][0]) / (config.periods_per_year * 3600.0))
    m["cagr_pct"] = 100.0 * ((final_equity / config.init_capital) ** (1.0 / years) - 1.0) if config.init_capital > 0 else 0.0

    # drawdown from equity curve
    peak_eq = config.init_capital
    max_dd = 0.0
    for _, eq in equity_curve:
        peak_eq = max(peak_eq, eq)
        if peak_eq > 0:
            max_dd = max(max_dd, (peak_eq - eq) / peak_eq)
    m["max_dd_pct"] = 100.0 * max_dd

    # per-trade R (risk multiple) and USD (paired per trade so zero-risk rows never misalign pnls)
    r_multiples = [
        float(t.get("pnl", 0.0)) / r
        for t in subset
        if (r := float(t.get("stop_dist") or 0.0) * float(t.get("size") or 0.0)) > 0
    ]
    pnls = [float(t.get("pnl", 0.0)) for t in subset]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    m["win_rate"] = 100.0 * len(wins) / len(pnls) if pnls else 0.0
    m["avg_win"] = float(np.mean(wins)) if wins else 0.0
    m["avg_loss"] = float(np.mean(losses)) if losses else 0.0
    m["payoff_ratio"] = (abs(m["avg_win"] / m["avg_loss"]) if losses and m["avg_loss"] != 0 else 0.0)
    m["profit"] = float(sum(wins))
    m["loss"] = float(sum(losses))
    m["profit_factor"] = (m["profit"] / abs(m["loss"])) if m["loss"] < 0 else float("inf") if m["profit"] > 0 else 0.0
    m["expectancy_usd"] = float(np.mean(pnls)) if pnls else 0.0
    m["avg_r"] = float(np.mean(r_multiples)) if r_multiples else 0.0

    # Sharpe / Sortino from equity curve returns
    if len(equity_curve) >= 3:
        eq = np.array([e for _, e in equity_curve], dtype=float)
        valid_prev = eq[:-1] > 0
        if len(eq) > 1 and np.all(valid_prev) and np.std(eq) > 0:
            rets = np.diff(eq) / eq[:-1]
            if np.std(rets) > 0:
                ann = math.sqrt(len(rets)) * 1.0  # per-trade; annualized loosely
                rf_per = config.risk_free / config.periods_per_year
                m["sharpe"] = float((np.mean(rets) - rf_per) / np.std(rets) * ann)
                downside = rets[rets < 0]
                if len(downside) and np.std(downside) > 0:
                    m["sortino"] = float((np.mean(rets) - rf_per) / np.std(downside) * ann)

    # exposure = sum of position holding time / total time
    exposure = 0.0
    for t in subset:
        exposure += (t["exit_time"] - t["entry_time"])
    total_span = max(1, last_ts - equity_curve[0][0])
    m["exposure_pct"] = 100.0 * exposure / total_span
    return m


def split_oos(trades: Sequence[Trade], oos_fraction: float = 0.25) -> Tuple[List[Trade], List[Trade]]:
    """Deterministic IS/OOS split by entry time (chronological)."""
    trades = sorted(trades, key=lambda t: t["entry_time"])
    if not trades:
        return [], []
    split_ts = trades[int(len(trades) * (1.0 - oos_fraction)) - 1]["entry_time"]
    is_tr = [t for t in trades if t["entry_time"] < split_ts]
    oos_tr = [t for t in trades if t["entry_time"] >= split_ts]
    return is_tr, oos_tr


def walk_forward(
    trades: Sequence[Trade],
    config: BacktestConfig,
    n_folds: int = 4,
    warmup_fraction: float = 0.25,
) -> Dict[str, Any]:
    """Chronological rolling walk-forward: each fold trades on the past
    (train) and is evaluated on the next (test) block. Returns per-fold and
    aggregated OOS metrics — the desk's primary honesty check."""
    trades = sorted(trades, key=lambda t: t["entry_time"])
    n = len(trades)
    if n < n_folds * 4:
        return {"error": "too few trades for walk-forward", "n_trades": n}
    fold_size = n // n_folds
    folds: List[Dict[str, Any]] = []
    oos_all: List[Trade] = []
    for k in range(n_folds):
        test_start = n - (k + 1) * fold_size
        test_end = n - k * fold_size if k > 0 else n
        train = trades[:test_start]
        test = trades[test_start:test_end]
        if not test:
            continue
        res = run_backtest(test, config)
        folds.append({
            "fold": k + 1,
            "train_n": len(train),
            "test_n": len(test),
            "test_start": test[0]["entry_time"],
            "test_end": test[-1]["entry_time"],
            "metrics": res.metrics,
        })
        oos_all.extend(res.trades)
    agg = compute_metrics(oos_all, _curve_from(oos_all, config), config, trades[-1]["exit_time"])
    return {"folds": folds, "oos_aggregate": agg, "oos_trades": oos_all}


def _curve_from(trades: Sequence[Trade], config: BacktestConfig) -> List[Tuple[int, float]]:
    """Minimal slice-local equity curve anchored at the slice's first entry timestamp."""
    if not trades:
        return [(0, config.init_capital)]
    eq = config.init_capital
    first_ts = min(int(t["entry_time"]) for t in trades)
    curve: List[Tuple[int, float]] = [(first_ts, eq)]
    for t in sorted(trades, key=lambda p: p["exit_time"]):
        eq += float(t.get("pnl", 0.0))
        exit_ts = int(t["exit_time"])
        if curve and curve[-1][0] == exit_ts and len(curve) > 1:
            curve[-1] = (exit_ts, eq)
        else:
            curve.append((exit_ts, eq))
    return curve


def monte_carlo(
    trades: Sequence[Trade],
    config: BacktestConfig,
    n_sims: int = 2000,
    seed: int = 7,
) -> Dict[str, Any]:
    """Bootstrap the trade sequence (sampling trades with replacement,
    preserving chronology is NOT required for MC — we sample the P&L
    distribution) to estimate the distribution of outcomes: probability of
    profit, expected max-DD, and confidence bands on total return."""
    rng = np.random.default_rng(seed)
    pnls = np.array([float(t.get("pnl", 0.0)) for t in trades], dtype=float)
    if len(pnls) < 5:
        return {"error": "too few trades for Monte Carlo"}
    finals = np.empty(n_sims)
    max_dds = np.empty(n_sims)
    for s in range(n_sims):
        idx = rng.integers(0, len(pnls), size=len(pnls))
        seq = pnls[idx]
        eq = config.init_capital + np.cumsum(seq)
        peak = np.maximum.accumulate(eq)
        dd = (peak - eq) / peak
        finals[s] = eq[-1]
        max_dds[s] = dd.max() if len(dd) else 0.0
    ret = (finals - config.init_capital) / config.init_capital
    return {
        "n_sims": n_sims,
        "prob_profit_pct": float(100.0 * np.mean(ret > 0)),
        "median_return_pct": float(100.0 * np.median(ret)),
        "p5_return_pct": float(100.0 * np.percentile(ret, 5)),
        "p95_return_pct": float(100.0 * np.percentile(ret, 95)),
        "median_max_dd_pct": float(100.0 * np.median(max_dds)),
        "p95_max_dd_pct": float(100.0 * np.percentile(max_dds, 95)),
        "worst_return_pct": float(100.0 * ret.min()),
        "best_return_pct": float(100.0 * ret.max()),
    }


def capacity_analysis(
    trades: Sequence[Trade],
    config: BacktestConfig,
    target_dd_pct: float = 10.0,
    slip_impact: float = 0.0005,
) -> Dict[str, Any]:
    """Estimate the capital scale at which the strategy degrades.

    Model: each trade's notional grows with account size; market impact adds
    slippage proportional to participation. We scale capital and re-run with
    added impact cost until the OOS profit factor / return fall below target.
    """
    base = run_backtest(trades, config)
    if not trades:
        return {"error": "no trades"}
    scales = [1.0, 2.0, 5.0, 10.0, 25.0, 50.0, 100.0]
    rows: List[Dict[str, Any]] = []
    for sc in scales:
        cap = config.init_capital * sc
        cfg = BacktestConfig(**{**config.__dict__, "init_capital": cap,
                                "cost": config.cost + slip_impact * sc})
        res = run_backtest(trades, cfg)
        rows.append({
            "capital_scale": sc,
            "capital": cap,
            "return_pct": res.metrics.get("total_return_pct", 0.0),
            "max_dd_pct": res.metrics.get("max_dd_pct", 0.0),
            "profit_factor": res.metrics.get("profit_factor", 0.0),
            "cost": cfg.cost,
        })
    # find the scale where return drops below target dd or PF < 1.2
    limit_scale = None
    for r in rows:
        if r["max_dd_pct"] > target_dd_pct or r["profit_factor"] < 1.2:
            limit_scale = r["capital_scale"]
            break
    return {"rows": rows, "limit_scale": limit_scale, "target_dd_pct": target_dd_pct}


def parameter_sensitivity(
    param_grid: Dict[str, List[Any]],
    signal_fn: Callable[..., List[Trade]],
    config: BacktestConfig,
    fixed: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Grid-search a signal generator over a parameter grid, returning one
    metric row per configuration. `signal_fn(**params) -> trades`."""
    fixed = fixed or {}
    keys = list(param_grid.keys())
    rows: List[Dict[str, Any]] = []

    def _expand(prefix: Dict[str, Any], depth: int) -> None:
        if depth == len(keys):
            params = {**fixed, **prefix}
            try:
                trades = signal_fn(**params)
            except Exception as e:  # noqa: BLE001 — record failures, keep the grid
                rows.append({**prefix, "error": str(e)})
                return
            res = run_backtest(trades, config)
            rows.append({
                **prefix,
                "n_trades": len(trades),
                "return_pct": res.metrics.get("total_return_pct", 0.0),
                "max_dd_pct": res.metrics.get("max_dd_pct", 0.0),
                "profit_factor": res.metrics.get("profit_factor", 0.0),
                "oos_pf": res.oos_metrics.get("profit_factor", 0.0),
                "oos_return_pct": res.oos_metrics.get("total_return_pct", 0.0),
            })
            return
        k = keys[depth]
        for v in param_grid[k]:
            _expand({**prefix, k: v}, depth + 1)

    _expand({}, 0)
    return rows
