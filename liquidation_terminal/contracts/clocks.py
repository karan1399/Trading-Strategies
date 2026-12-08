"""Clock dependency-injection contracts (PR0, Q-906 ANSWER Q5 — Replay Parity).

Every plane consumes time only through a Clock. `LiveClock` wraps wall time;
`ScriptedClock`/`ReplayClock` are deterministic, enabling byte-identical historical
replay for walk-forward OOS, HAC t, and DSR calibration (RFC v2 §2.4).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import List, Sequence, Tuple

from .freshness import ContractViolationError

SCHEMA_VERSION = "1.0.0"


class LiveClock:
    """Wall-clock time source (microsecond epoch ints). Production planes only."""

    def now_us(self) -> int:
        return time.time_ns() // 1000


@dataclass
class ScriptedClock:
    """Deterministic clock replaying an explicit microsecond timeline in order.

    Same construction + same call sequence => byte-identical outputs (contract test).
    """

    times_us: Sequence[int]

    def __post_init__(self) -> None:
        if len(self.times_us) == 0:
            raise ContractViolationError("ScriptedClock requires a non-empty timeline")
        vals: List[int] = list(self.times_us)
        for t in vals:
            if type(t) is not int or t <= 0:
                raise ContractViolationError(f"timeline entries must be positive ints, got {t!r}")
        if any(b <= a for a, b in zip(vals, vals[1:])):
            raise ContractViolationError("ScriptedClock timeline must be strictly increasing")
        self._timeline: Tuple[int, ...] = tuple(vals)
        self._idx: int = 0

    def now_us(self) -> int:
        if self._idx >= len(self._timeline):
            raise ContractViolationError("ScriptedClock timeline exhausted (replay overrun)")
        t = self._timeline[self._idx]
        self._idx += 1
        return t


@dataclass
class ReplayClock:
    """Deterministic clock anchored at a fixed start, advanced explicitly.

    For replay loops that need wall-clock-shaped polling: `advance_us(dt)` then
    `now_us()`. Two instances driven by identical operation sequences return
    identical outputs.
    """

    start_us: int
    _current_us: int = field(default=0, init=False, repr=False)

    def __post_init__(self) -> None:
        if type(self.start_us) is not int or self.start_us <= 0:
            raise ContractViolationError(f"start_us must be a positive int, got {self.start_us!r}")
        self._current_us = self.start_us

    def now_us(self) -> int:
        return self._current_us

    def advance_us(self, dt: int) -> int:
        if type(dt) is not int or dt <= 0:
            raise ContractViolationError(f"advance_us requires a positive int dt, got {dt!r}")
        self._current_us += dt
        return self._current_us
