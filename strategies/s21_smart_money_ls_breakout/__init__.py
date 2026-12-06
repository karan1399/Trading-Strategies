"""Strategy package entry point for S21 Smart-Money Top-Trader vs Global L/S Breakout."""
from .strategy import DEFAULT_PARAMS, exit_signal_at, signal_at, vectorized_signals

__all__ = ["DEFAULT_PARAMS", "signal_at", "exit_signal_at", "vectorized_signals"]
