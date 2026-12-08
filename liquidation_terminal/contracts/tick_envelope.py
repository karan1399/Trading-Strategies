"""TickEnvelope — frozen v1 tick contract (PR0, Q-906 ANSWER Q5).

The canonical unit of tick evidence crossing plane boundaries (tick_stream_hub ->
market_profile/decision_engine, and client_bridge relay). Fail-closed: malformed
input raises ContractViolationError, never coerces.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Tuple

from .freshness import ContractViolationError

SCHEMA_VERSION = "1.0.0"

FEED_MODES: Tuple[str, ...] = (
    "CRYPTO_NATIVE",
    "SYNTHETIC_BBO_FX_METALS",
    "EQUITY_CFD",
    "BRIDGE_RELAY",
)
SIDES: Tuple[str, ...] = ("BUY", "SELL")


@dataclass(frozen=True)
class TickEnvelope:
    """One de-duplicated trade/tick event on a venue, tagged with its feed class."""

    ts_us: int
    venue: str
    feed_mode: str
    sym: str
    price: float
    qty: float
    side: Optional[str]
    agg_id: Optional[int]
    liq_flag: bool = False

    def __post_init__(self) -> None:
        if type(self.ts_us) is not int or self.ts_us <= 0:
            raise ContractViolationError(f"ts_us must be a positive int, got {self.ts_us!r}")
        if not isinstance(self.venue, str) or not self.venue.strip():
            raise ContractViolationError("venue must be a non-empty string")
        if self.feed_mode not in FEED_MODES:
            raise ContractViolationError(f"feed_mode must be one of {FEED_MODES}, got {self.feed_mode!r}")
        if not isinstance(self.sym, str) or not self.sym.strip():
            raise ContractViolationError("sym must be a non-empty string")
        if type(self.price) is not float or not math.isfinite(self.price) or self.price <= 0.0:
            raise ContractViolationError(f"price must be a finite positive float, got {self.price!r}")
        if type(self.qty) is not float or not math.isfinite(self.qty) or self.qty <= 0.0:
            raise ContractViolationError(f"qty must be a finite positive float, got {self.qty!r}")
        if self.side is not None and self.side not in SIDES:
            raise ContractViolationError(f"side must be one of {SIDES} or None, got {self.side!r}")
        if self.agg_id is not None and type(self.agg_id) is not int:
            raise ContractViolationError(f"agg_id must be an int or None, got {self.agg_id!r}")
        if type(self.liq_flag) is not bool:
            raise ContractViolationError(f"liq_flag must be a bool, got {self.liq_flag!r}")

    @property
    def dedup_key(self) -> Tuple[Any, ...]:
        """Idempotent de-duplication key (Q-906 PR0 contract).

        Exchange-native ticks dedup on (venue, sym, agg_id); synthetic/relay ticks
        without an exchange id dedup on the full identity tuple.
        """
        if self.agg_id is not None:
            return (self.venue, self.sym, self.agg_id)
        return (self.venue, self.sym, self.ts_us, self.price, self.qty, self.side)

    def to_dict(self) -> dict:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "tsUs": self.ts_us,
            "venue": self.venue,
            "feedMode": self.feed_mode,
            "sym": self.sym,
            "price": self.price,
            "qty": self.qty,
            "side": self.side,
            "aggId": self.agg_id,
            "liqFlag": self.liq_flag,
        }

    @staticmethod
    def from_dict(d: Mapping[str, Any]) -> "TickEnvelope":
        if not isinstance(d, Mapping):
            raise ContractViolationError("TickEnvelope payload must be a mapping")
        if d.get("schemaVersion", SCHEMA_VERSION) != SCHEMA_VERSION:
            raise ContractViolationError(
                f"schema drift: payload {d.get('schemaVersion')!r} != contract {SCHEMA_VERSION}"
            )
        try:
            return TickEnvelope(
                ts_us=d["tsUs"],
                venue=d["venue"],
                feed_mode=d["feedMode"],
                sym=d["sym"],
                price=d["price"],
                qty=d["qty"],
                side=d.get("side"),
                agg_id=d.get("aggId"),
                liq_flag=bool(d.get("liqFlag", False)),
            )
        except ContractViolationError:
            raise
        except (KeyError, TypeError) as exc:
            raise ContractViolationError(f"missing/invalid field: {exc}") from exc

