"""BridgeRelayFrame — frozen relay contract (PR0, Q-906 ANSWER Q5).

Degraded-mode determinism path: when outbound exchanges are unreachable (egress-
restricted sandboxes), the operator host relays fused tick/snapshot state through
`client_bridge_cache` and :3057 serves it with `feedMode=BRIDGE_RELAY`. Frames are
fail-closed: relayed TICKS must carry BRIDGE_RELAY-tagged envelopes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional, Tuple

from .freshness import ContractViolationError
from .tick_envelope import FEED_MODES, TickEnvelope

SCHEMA_VERSION = "1.0.0"

FRAME_KINDS: Tuple[str, ...] = ("TICKS", "SNAPSHOT", "HEARTBEAT")


@dataclass(frozen=True)
class BridgeRelayFrame:
    kind: str
    sent_us: int
    relay_seq: int
    ticks: Tuple[TickEnvelope, ...] = ()
    snapshot: Optional[Mapping[str, Any]] = None

    def __post_init__(self) -> None:
        if self.kind not in FRAME_KINDS:
            raise ContractViolationError(f"kind must be one of {FRAME_KINDS}, got {self.kind!r}")
        if type(self.sent_us) is not int or self.sent_us <= 0:
            raise ContractViolationError(f"sent_us must be a positive int, got {self.sent_us!r}")
        if type(self.relay_seq) is not int or self.relay_seq < 0:
            raise ContractViolationError(f"relay_seq must be a non-negative int, got {self.relay_seq!r}")
        for t in self.ticks:
            if not isinstance(t, TickEnvelope):
                raise ContractViolationError("ticks must be TickEnvelope instances")
            if t.feed_mode != "BRIDGE_RELAY":
                raise ContractViolationError(
                    f"relayed ticks must carry feedMode=BRIDGE_RELAY, got {t.feed_mode!r}"
                )
        if self.kind == "TICKS" and len(self.ticks) == 0:
            raise ContractViolationError("TICKS frames require at least one tick envelope")
        if self.kind == "SNAPSHOT" and (self.snapshot is None or not isinstance(self.snapshot, Mapping)):
            raise ContractViolationError("SNAPSHOT frames require a snapshot mapping")

    def to_dict(self) -> dict:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "kind": self.kind,
            "sentUs": self.sent_us,
            "relaySeq": self.relay_seq,
            "ticks": [t.to_dict() for t in self.ticks],
            "snapshot": dict(self.snapshot) if self.snapshot is not None else None,
        }

    @staticmethod
    def from_dict(d: Mapping[str, Any]) -> "BridgeRelayFrame":
        if not isinstance(d, Mapping):
            raise ContractViolationError("BridgeRelayFrame payload must be a mapping")
        if d.get("schemaVersion", SCHEMA_VERSION) != SCHEMA_VERSION:
            raise ContractViolationError(
                f"schema drift: payload {d.get('schemaVersion')!r} != contract {SCHEMA_VERSION}"
            )
        try:
            ticks = tuple(
                TickEnvelope.from_dict(td) for td in (d.get("ticks") or [])
            )
            snap = d.get("snapshot")
            return BridgeRelayFrame(
                kind=d["kind"],
                sent_us=d["sentUs"],
                relay_seq=d["relaySeq"],
                ticks=ticks,
                snapshot=dict(snap) if isinstance(snap, Mapping) else None,
            )
        except ContractViolationError:
            raise
        except (KeyError, TypeError) as exc:
            raise ContractViolationError(f"missing/invalid field: {exc}") from exc


def relay_ticks(tick_dicts: Iterable[Mapping[str, Any]], *, sent_us: int, relay_seq: int) -> "BridgeRelayFrame":
    """Build a TICKS frame from raw relayed tick dicts, tagging feedMode=BRIDGE_RELAY."""
    envelopes = []
    for td in tick_dicts:
        payload = {**td, "feedMode": "BRIDGE_RELAY"}
        envelopes.append(TickEnvelope.from_dict(payload))
    return BridgeRelayFrame(kind="TICKS", sent_us=sent_us, relay_seq=relay_seq, ticks=tuple(envelopes))


assert FEED_MODES[3] == "BRIDGE_RELAY"  # position guard: relay tag must stay last
