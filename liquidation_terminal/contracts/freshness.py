"""FreshnessGuard — shared wall-clock freshness gate (HOTFIX + PR0 frozen contract).

Replaces bar-index-distance-only freshness checks repo-wide (Q-906 ANSWER Q3).
Verified root cause: `_build_bos_radar()` gated signals solely by
`(total_b - 2 - i) <= max_age`, so cold/post-restart responses leaked historical
spike artifacts (e.g. Nov-22 watches served on Dec-08; see
desk/FOOTPRINT_LADDER_STUDY_20261208.md §0 and desk/COUNCIL.md Q-906).
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

SCHEMA_VERSION = "1.0.0"

# Accepted wall-clock skew tolerance (seconds). A timestamp this far in the
# future is treated as malformed, not fresh.
FUTURE_SKEW_TOLERANCE_S = 120.0

# Epoch-ms heuristic threshold: valid second-based epochs are < 1e12 until the
# year 33658; millisecond epochs for 2001-09-09+ exceed 1e12.
_MS_EPOCH_THRESHOLD = 1e12


class ContractViolationError(ValueError):
    """Raised when input violates a frozen contract schema (fail-closed)."""


def _normalize_epoch_s(ts: Any) -> Optional[float]:
    """Coerce a timestamp to epoch seconds; return None if unusable.

    Accepts int/float epoch seconds or epoch milliseconds (auto-detected).
    Strings that parse as finite floats are accepted (server JSON edge).
    NaN/inf/None/<=0 are unusable -> None.
    """
    if ts is None:
        return None
    try:
        v = float(ts)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v) or v <= 0.0:
        return None
    if v >= _MS_EPOCH_THRESHOLD:
        v = v / 1000.0
    return v


@dataclass(frozen=True)
class FreshnessVerdict:
    """Immutable result of a freshness check (wire-friendly via to_dict)."""

    fresh: bool
    age_s: Optional[float]
    max_age_s: float
    reason: Optional[str]
    source: Optional[str]
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict:
        return {
            "schemaVersion": self.schema_version,
            "fresh": bool(self.fresh),
            "ageS": self.age_s,
            "maxAgeS": float(self.max_age_s),
            "reason": self.reason,
            "source": self.source,
        }


class FreshnessGuard:
    """Wall-clock freshness gate. Fail-closed: unusable timestamps are never fresh."""

    def __init__(self, now_fn: Optional[Callable[[], float]] = None) -> None:
        self._now_fn = now_fn if now_fn is not None else time.time

    def now(self) -> float:
        return float(self._now_fn())

    def check(
        self,
        ts: Any,
        *,
        max_age_s: float,
        source: Optional[str] = None,
        now: Optional[float] = None,
    ) -> FreshnessVerdict:
        if not math.isfinite(float(max_age_s)) or max_age_s <= 0.0:
            raise ContractViolationError(f"max_age_s must be a finite positive float, got {max_age_s!r}")
        now_s = float(now) if now is not None else self.now()
        norm = _normalize_epoch_s(ts)
        if norm is None:
            return FreshnessVerdict(False, None, float(max_age_s), "missing_or_invalid_ts", source)
        age = now_s - norm
        if age < -FUTURE_SKEW_TOLERANCE_S:
            return FreshnessVerdict(False, age, float(max_age_s), "future_ts", source)
        if age > float(max_age_s):
            return FreshnessVerdict(False, age, float(max_age_s), "too_old", source)
        return FreshnessVerdict(True, age, float(max_age_s), None, source)

    def is_fresh(
        self,
        ts: Any,
        *,
        max_age_s: float,
        source: Optional[str] = None,
        now: Optional[float] = None,
    ) -> bool:
        return self.check(ts, max_age_s=max_age_s, source=source, now=now).fresh


DEFAULT_GUARD = FreshnessGuard()
