"""FSM states, legal-transition table, and event envelopes (PR0, Q-906 ANSWER Q1/Q5).

The 6-stage order-flow FSM from RFC v2 §2.4:
DORMANT -> STALKING -> SWEEP_ARMED -> ABSORPTION_CONFIRMED -> TRIGGERED -> MANAGED.
`UNDETERMINED` (Q1 participation floors) is an EVIDENCE qualifier, not a state:
the FSM holds SWEEP_ARMED with a decay timer when evidence is undetermined.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Optional

from .freshness import ContractViolationError

SCHEMA_VERSION = "1.0.0"


class FSMState(str, Enum):
    DORMANT = "DORMANT"
    STALKING = "STALKING"
    SWEEP_ARMED = "SWEEP_ARMED"
    ABSORPTION_CONFIRMED = "ABSORPTION_CONFIRMED"
    TRIGGERED = "TRIGGERED"
    MANAGED = "MANAGED"


class FSMEventKind(str, Enum):
    STATE_TRANSITION = "STATE_TRANSITION"
    EVIDENCE = "EVIDENCE"
    VETO = "VETO"
    KILL_SWITCH = "KILL_SWITCH"


# Frozen legal-transition table (fail-closed: anything else raises).
ALLOWED_TRANSITIONS: Mapping[FSMState, frozenset] = {
    FSMState.DORMANT: frozenset({FSMState.STALKING}),
    FSMState.STALKING: frozenset({FSMState.SWEEP_ARMED, FSMState.DORMANT}),
    FSMState.SWEEP_ARMED: frozenset({FSMState.ABSORPTION_CONFIRMED, FSMState.STALKING, FSMState.DORMANT}),
    FSMState.ABSORPTION_CONFIRMED: frozenset({FSMState.TRIGGERED, FSMState.STALKING, FSMState.DORMANT}),
    FSMState.TRIGGERED: frozenset({FSMState.MANAGED, FSMState.DORMANT}),
    FSMState.MANAGED: frozenset({FSMState.DORMANT}),
}


def assert_transition(prev: FSMState, new: FSMState) -> None:
    if not isinstance(prev, FSMState) or not isinstance(new, FSMState):
        raise ContractViolationError(f"states must be FSMState, got {prev!r} -> {new!r}")
    if new not in ALLOWED_TRANSITIONS[prev]:
        raise ContractViolationError(f"illegal FSM transition {prev.value} -> {new.value}")


@dataclass(frozen=True)
class StateTransitionEnvelope:
    """Immutable record of one FSM transition (wire + replay ledger unit)."""

    sym: str
    prev_state: FSMState
    new_state: FSMState
    ts_us: int
    reason: str
    evidence_hash: Optional[str] = None
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.sym, str) or not self.sym.strip():
            raise ContractViolationError("sym must be a non-empty string")
        if type(self.ts_us) is not int or self.ts_us <= 0:
            raise ContractViolationError(f"ts_us must be a positive int, got {self.ts_us!r}")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ContractViolationError("reason must be a non-empty string")
        assert_transition(self.prev_state, self.new_state)

    def to_dict(self) -> dict:
        return {
            "schemaVersion": self.schema_version,
            "sym": self.sym,
            "prevState": self.prev_state.value,
            "newState": self.new_state.value,
            "tsUs": self.ts_us,
            "reason": self.reason,
            "evidenceHash": self.evidence_hash,
        }

    @staticmethod
    def from_dict(d: Mapping[str, Any]) -> "StateTransitionEnvelope":
        if not isinstance(d, Mapping):
            raise ContractViolationError("StateTransitionEnvelope payload must be a mapping")
        if d.get("schemaVersion", SCHEMA_VERSION) != SCHEMA_VERSION:
            raise ContractViolationError(
                f"schema drift: payload {d.get('schemaVersion')!r} != contract {SCHEMA_VERSION}"
            )
        try:
            return StateTransitionEnvelope(
                sym=d["sym"],
                prev_state=FSMState(d["prevState"]),
                new_state=FSMState(d["newState"]),
                ts_us=d["tsUs"],
                reason=d["reason"],
                evidence_hash=d.get("evidenceHash"),
            )
        except ContractViolationError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise ContractViolationError(f"missing/invalid field: {exc}") from exc
