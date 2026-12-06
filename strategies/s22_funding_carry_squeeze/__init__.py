"""Strategy package entry point for S22 Funding-Carry + CVD Squeeze Breakout."""
from .strategy import DEFAULT_PARAMS, exit_signal_at, signal_at, vectorized_signals

__all__ = ["DEFAULT_PARAMS", "signal_at", "exit_signal_at", "vectorized_signals"]
