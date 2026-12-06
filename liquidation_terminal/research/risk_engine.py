"""Risk & portfolio layer — signal-level sizing, circuit-breakers, exposure.

The constitution (.agents/rules/02-trading-constitution.md):
  * 1.0% equity risk ceiling per trade
  * $5–6/trade fixed dollar risk
  * brackets mandatory (SL / TP>=2R)
  * max 2 concurrent positions
  * min 2.0R expected TP

This module turns those rules into a *quantified* position for every signal:
expected-R, position size in units, notional, and a portfolio-level state
machine (equity risk %, drawdown circuit-breaker, exposure caps).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Dict, List, Optional, Sequence

import numpy as np


@dataclass
class SignalRisk:
    """Risk quantification for a single signal — what the desk needs before
    committing capital."""
    direction: int              # +1 long / -1 short
    entry: float
    stop: float
    target: float
    risk_pct: float = 0.0       # equity fraction risked (capped by ceiling)
    risk_usd: float = 0.0       # absolute $ risked
    size: float = 0.0           # units
    notional: float = 0.0       # units * entry
    expected_r: float = 0.0     # expected R multiple (win_prob*TP_R - loss_prob*1)
    win_prob: float = 0.0
    kelly_fraction: float = 0.0
    approved: bool = False      # passes all hard gates
    reject_reason: str = ""


@dataclass
class RiskEngine:
    """Stateful risk manager for a trading account.

    Parameters mirror the constitution; defaults are the desk standard.
    """
    equity: float = 5000.0
    equity_risk_ceiling: float = 0.01      # 1.0% of equity per trade
    per_trade_risk_usd: float = 5.0        # $5–6 fixed risk
    min_expected_r: float = 2.0            # min 2R expected TP
    max_concurrent: int = 2
    exposure_cap_pct: float = 1.0          # total exposure <= 100% of equity
    max_dd_circuit_breaker: float = 0.15   # halt at 15% DD from peak
    win_prob_default: float = 0.55         # prior when no model probability

    peak_equity: float = 0.0
    open_positions: List[Dict[str, Any]] = field(default_factory=list)
    halted: bool = False
    realized_pnl: float = 0.0

    def __post_init__(self) -> None:
        self.peak_equity = self.equity

    # ------------------------------------------------------------------ #
    # Position sizing
    # ------------------------------------------------------------------ #
    def size_signal(
        self,
        direction: int,
        entry: float,
        stop: float,
        target: float,
        win_prob: Optional[float] = None,
        stop_dist: Optional[float] = None,
    ) -> SignalRisk:
        """Compute the risk quantification for a candidate signal.

        Size = min(equity risk ceiling, per-trade $ risk) / stop distance,
        notional-capped. Kelly fraction is informational (fractional Kelly
        is NOT used to size — the desk caps at the hard risk limits).
        """
        wp_raw = float(win_prob) if win_prob is not None else float(self.win_prob_default)
        if not math.isfinite(wp_raw):
            return SignalRisk(direction, entry, stop, target,
                              approved=False, reject_reason="invalid win_prob")
        wp = float(np.clip(wp_raw, 0.0, 0.999))
        if not (math.isfinite(self.equity) and self.equity > 0):
            return SignalRisk(direction, entry, stop, target,
                              approved=False, reject_reason="invalid equity")
        if not (math.isfinite(entry) and math.isfinite(stop) and math.isfinite(target)):
            return SignalRisk(direction, entry, stop, target,
                              approved=False, reject_reason="non-finite entry/stop/target")
        if direction not in (1, -1):
            return SignalRisk(direction, entry, stop, target,
                              approved=False, reject_reason="invalid direction")
        if direction == 1 and not (stop < entry < target):
            return SignalRisk(direction, entry, stop, target,
                              approved=False, reject_reason="wrong-side stop/target for long")
        if direction == -1 and not (target < entry < stop):
            return SignalRisk(direction, entry, stop, target,
                              approved=False, reject_reason="wrong-side stop/target for short")
        stop_dist = stop_dist if stop_dist is not None else abs(entry - stop)
        if entry <= 0 or not math.isfinite(stop_dist) or stop_dist <= 0:
            return SignalRisk(direction, entry, stop, target,
                              approved=False, reject_reason="invalid entry/stop")
        tp_r = abs(target - entry) / stop_dist
        exp_r = wp * tp_r - (1.0 - wp) * 1.0

        risk_usd = max(0.0, min(self.equity * self.equity_risk_ceiling, self.per_trade_risk_usd))
        # risk_usd is in dollars; risk_pct is the fraction of equity
        risk_pct = risk_usd / self.equity if self.equity > 0 else 0.0

        size = risk_usd / stop_dist
        notional = size * entry

        kelly = (wp * tp_r - (1.0 - wp)) / tp_r if tp_r > 0 else 0.0

        sr = SignalRisk(
            direction=direction, entry=entry, stop=stop, target=target,
            risk_pct=risk_pct, risk_usd=risk_usd, size=size, notional=notional,
            expected_r=exp_r, win_prob=wp, kelly_fraction=float(np.clip(kelly, 0.0, 1.0)),
        )

        # Hard gates
        reasons: List[str] = []
        if exp_r < self.min_expected_r:
            reasons.append(f"expected_r {exp_r:.2f}R < {self.min_expected_r:.1f}R")
        if risk_pct > self.equity_risk_ceiling + 1e-12:
            reasons.append(f"risk {risk_pct*100:.2f}% > ceiling {self.equity_risk_ceiling*100:.2f}%")
        if len(self.open_positions) >= self.max_concurrent:
            reasons.append(f"max_concurrent {self.max_concurrent} reached")
        if self.halted:
            reasons.append("circuit-breaker halted")
        cur_notional = sum(float(p["sr"].notional) for p in self.open_positions)
        if (cur_notional + notional) > self.equity * self.exposure_cap_pct:
            reasons.append("notional > exposure cap")
        if reasons:
            sr.approved = False
            sr.reject_reason = "; ".join(reasons)
        else:
            sr.approved = True
        return sr

    # ------------------------------------------------------------------ #
    # Portfolio state machine
    # ------------------------------------------------------------------ #
    def open_position(self, sr: SignalRisk, exit_time: int, entry_time: Optional[int] = None) -> None:
        if not sr.approved:
            raise ValueError(f"signal rejected: {sr.reject_reason}")
        self.open_positions.append({
            "entry_time": exit_time if entry_time is None else entry_time,
            "exit_time": exit_time,
            "sr": sr,
        })

    def settle(self, now: int, pnl: float) -> None:
        self.realized_pnl += pnl
        self.equity += pnl
        self.peak_equity = max(self.peak_equity, self.equity)
        if (self.peak_equity - self.equity) / max(1e-9, self.peak_equity) >= self.max_dd_circuit_breaker:
            self.halted = True

    @property
    def drawdown_pct(self) -> float:
        if self.peak_equity <= 0:
            return 0.0
        return (self.peak_equity - self.equity) / self.peak_equity

    @property
    def exposure_pct(self) -> float:
        if self.equity <= 0:
            return 0.0
        total = sum(p["sr"].notional for p in self.open_positions)
        return total / self.equity

    def state(self) -> Dict[str, Any]:
        return {
            "equity": self.equity,
            "peak_equity": self.peak_equity,
            "drawdown_pct": self.drawdown_pct,
            "realized_pnl": self.realized_pnl,
            "open_positions": len(self.open_positions),
            "exposure_pct": self.exposure_pct,
            "halted": self.halted,
        }


def sized_trades(trades: Sequence[Dict[str, Any]], engine: RiskEngine) -> List[Dict[str, Any]]:
    """Attach risk quantification to a trade list (for display / backtest).

    Expected-R and position size are stamped onto each trade; trades that
    fail the gates are flagged (not dropped) so the desk can audit rejects.
    """
    out: List[Dict[str, Any]] = []
    for t in trades:
        sr = engine.size_signal(
            direction=int(t["dir"]),
            entry=float(t["entry"]),
            stop=float(t.get("sl", t["entry"] - float(t.get("stop_dist") or 1.0) * int(t["dir"]))),
            target=float(t.get("tp", t["entry"] + float(t.get("stop_dist") or 1.0) * 2.0 * int(t["dir"]))),
            win_prob=t.get("win_prob"),
            stop_dist=float(t.get("stop_dist") or 1.0),
        )
        out.append({**t, "risk": sr})
    return out
