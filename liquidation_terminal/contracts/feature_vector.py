"""FeatureVector — frozen pre-launch contract (PR0, Q-906 ANSWER Q4/Q5).

The evidence unit consumed by the regime-conditional Bayesian log-odds engine.
Hash-pinned into every model_card (PR3b) and into the PR3b ledger parity audit:
`calibrate_bayesian_weights.py` fails closed on schema drift against this contract.
Feature-set changes are semver bumps by definition.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Mapping

from .freshness import ContractViolationError

SCHEMA_VERSION = "0.1.0"  # pre-Tier-2 launch version; bump on any feature-set change

FEED_CLASSES: tuple = (
    "CRYPTO_NATIVE",
    "SYNTHETIC_BBO_FX_METALS",
    "EQUITY_CFD",
)


def _canonical_json(obj: Any) -> str:
    """Deterministic serialization: sorted keys, compact separators, shortest float repr."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class FeatureVector:
    sym: str
    feed_class: str
    ts_us: int
    regime: str
    features: Mapping[str, float] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.sym, str) or not self.sym.strip():
            raise ContractViolationError("sym must be a non-empty string")
        if self.feed_class not in FEED_CLASSES:
            raise ContractViolationError(f"feed_class must be one of {FEED_CLASSES}, got {self.feed_class!r}")
        if type(self.ts_us) is not int or self.ts_us <= 0:
            raise ContractViolationError(f"ts_us must be a positive int, got {self.ts_us!r}")
        if not isinstance(self.regime, str) or not self.regime.strip():
            raise ContractViolationError("regime must be a non-empty string")
        if self.schema_version != SCHEMA_VERSION:
            raise ContractViolationError(
                f"schema drift: {self.schema_version!r} != contract {SCHEMA_VERSION}"
            )
        if not isinstance(self.features, Mapping):
            raise ContractViolationError("features must be a mapping of str -> finite float")
        for k, v in self.features.items():
            if not isinstance(k, str) or not k.strip():
                raise ContractViolationError(f"feature keys must be non-empty strings, got {k!r}")
            # bool is an int subclass — reject it explicitly; require exact float or int.
            if type(v) not in (float, int):
                raise ContractViolationError(f"feature {k!r} must be float/int, got {type(v).__name__}")
            fv = float(v)
            if not math.isfinite(fv):
                raise ContractViolationError(f"feature {k!r} must be finite, got {v!r}")

    @property
    def feature_hash(self) -> str:
        """SHA256 of the canonical serialization (order-independent)."""
        payload = {
            "schemaVersion": self.schema_version,
            "sym": self.sym,
            "feedClass": self.feed_class,
            "tsUs": self.ts_us,
            "regime": self.regime,
            "features": {k: float(v) for k, v in self.features.items()},
        }
        return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()

    def to_dict(self) -> dict:
        return {
            "schemaVersion": self.schema_version,
            "sym": self.sym,
            "feedClass": self.feed_class,
            "tsUs": self.ts_us,
            "regime": self.regime,
            "features": {k: float(v) for k, v in self.features.items()},
            "featureHash": self.feature_hash,
        }

    @staticmethod
    def from_dict(d: Mapping[str, Any]) -> "FeatureVector":
        if not isinstance(d, Mapping):
            raise ContractViolationError("FeatureVector payload must be a mapping")
        if d.get("schemaVersion", SCHEMA_VERSION) != SCHEMA_VERSION:
            raise ContractViolationError(
                f"schema drift: payload {d.get('schemaVersion')!r} != contract {SCHEMA_VERSION}"
            )
        try:
            return FeatureVector(
                sym=d["sym"],
                feed_class=d["feedClass"],
                ts_us=d["tsUs"],
                regime=d["regime"],
                features=dict(d["features"]),
                schema_version=d.get("schemaVersion", SCHEMA_VERSION),
            )
        except ContractViolationError:
            raise
        except (KeyError, TypeError) as exc:
            raise ContractViolationError(f"missing/invalid field: {exc}") from exc
