"""Quant research harness — Citadel-desk rigor for the liquidation terminal.

Modules:
    harness      — standardized backtest engine, metrics, OOS splits, walk-forward,
                  Monte Carlo, capacity analysis, parameter sensitivity.
    risk_engine  — signal-level position sizing, circuit-breakers, exposure caps.
    validate_edge— edge validation suite: deflated P&L, per-signal stats,
                  sensitivity heatmaps, desk-grade reports.
"""
from .harness import (
    BacktestConfig,
    BacktestResult,
    Trade,
    run_backtest,
    compute_metrics,
    split_oos,
    walk_forward,
    monte_carlo,
    capacity_analysis,
    parameter_sensitivity,
)
from .risk_engine import RiskEngine, SignalRisk, sized_trades

__all__ = [
    "BacktestConfig",
    "BacktestResult",
    "Trade",
    "run_backtest",
    "compute_metrics",
    "split_oos",
    "walk_forward",
    "monte_carlo",
    "capacity_analysis",
    "parameter_sensitivity",
    "RiskEngine",
    "SignalRisk",
    "sized_trades",
]
