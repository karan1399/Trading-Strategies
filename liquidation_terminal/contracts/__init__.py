"""Frozen cross-plane contracts for the Smart Real-Time Decision Engine.

Scope: RFC v2 (desk/SMART_REALTIME_ENGINE_RFC.md) + Q-906 consensus (desk/COUNCIL.md).
HOTFIX ships `freshness.py` (needed by the `_build_bos_radar` wall-clock fix);
PR0 freezes the remaining schemas (`tick_envelope`, `feature_vector`, `fsm_envelopes`,
`clocks`, `bridge_relay`) with CI schema/determinism tests.

Rules for every module in this package:
- stdlib only; no third-party imports.
- fail-closed validation: malformed input raises `ContractViolationError`, never coerces.
- every schema carries an explicit semver `SCHEMA_VERSION`; bumps are breaking by definition.
- deterministic serialization: canonical JSON (sorted keys) for hashing.
"""
