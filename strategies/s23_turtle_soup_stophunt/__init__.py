"""Strategy package entry point for S23 Turtle-Soup Failed-Breakout Stop-Hunt Trap."""
from .strategy import DEFAULT_PARAMS, exit_signal_at, signal_at, vectorized_signals

__all__ = ["DEFAULT_PARAMS", "signal_at", "exit_signal_at", "vectorized_signals"]
