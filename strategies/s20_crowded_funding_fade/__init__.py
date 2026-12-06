"""Strategy package entry point for S20 Crowded-Long Positive-Funding Exhaustion Fade."""
from .strategy import DEFAULT_PARAMS, exit_signal_at, signal_at, vectorized_signals

__all__ = ["DEFAULT_PARAMS", "signal_at", "exit_signal_at", "vectorized_signals"]
