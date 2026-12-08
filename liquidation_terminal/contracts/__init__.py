"""Frozen cross-plane contracts for the Smart Real-Time Decision Engine.

Scope: RFC v2 (desk/SMART_REALTIME_ENGINE_RFC.md) + Q-906 consensus + Q-906-R4
plan-lock (desk/COUNCIL.md). HOTFIX shipped `freshness.py`; PR0 freezes the full
schema set below with CI schema/determinism tests
(`liquidation_terminal/tests/test_contracts_pr0.py`).

Rules for every module in this package:
- stdlib only; no third-party imports.
- fail-closed validation: malformed input raises `ContractViolationError`, never coerces.
- every schema carries an explicit semver `SCHEMA_VERSION`; bumps are breaking by definition.
- deterministic serialization: canonical JSON (sorted keys) for hashing.
- PR3b ledger parity: `calibrate_bayesian_weights.py` must validate host payloads
  against `FeatureVector` and fail closed on drift (Q-906-R4).
"""

from .bridge_relay import FRAME_KINDS, BridgeRelayFrame, relay_ticks
from .clocks import LiveClock, ReplayClock, ScriptedClock
from .feature_vector import FEED_CLASSES, FeatureVector
from .freshness import (
    ContractViolationError,
    FreshnessGuard,
    FreshnessVerdict,
)
from .fsm_envelopes import (
    ALLOWED_TRANSITIONS,
    FSMEventKind,
    FSMState,
    StateTransitionEnvelope,
    assert_transition,
)
from .tick_envelope import FEED_MODES, SIDES, TickEnvelope

# Semver registry — pinned by test_contracts_pr0.py::test_contracts_semver_registry_frozen.
CONTRACTS_SEMVER = {
    "contracts_package": "1.0.0",
    "freshness": "1.0.0",
    "tick_envelope": "1.0.0",
    "feature_vector": "0.1.0",
    "fsm_envelopes": "1.0.0",
    "clocks": "1.0.0",
    "bridge_relay": "1.0.0",
}

__all__ = [
    "CONTRACTS_SEMVER",
    "ALLOWED_TRANSITIONS",
    "BridgeRelayFrame",
    "ContractViolationError",
    "FEED_CLASSES",
    "FEED_MODES",
    "FSMEventKind",
    "FSMState",
    "FreshnessGuard",
    "FreshnessVerdict",
    "FeatureVector",
    "LiveClock",
    "ReplayClock",
    "SIDES",
    "ScriptedClock",
    "StateTransitionEnvelope",
    "TickEnvelope",
    "assert_transition",
    "relay_ticks",
]
