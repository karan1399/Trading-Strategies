"""PR0 contract tests (Q-906-R4 operator GO): frozen schemas + determinism.

Covers: TickEnvelope, FeatureVector (semver + hash), FSM envelopes + transition
table, Clock DI (replay determinism), BridgeRelayFrame, FreshnessGuard, and the
frozen semver registry. Every validation path is fail-closed (Q-906 ANSWER Q5).
"""

from __future__ import annotations

import hashlib
import json

import pytest

from liquidation_terminal.contracts import (
    CONTRACTS_SEMVER,
    ALLOWED_TRANSITIONS,
    BridgeRelayFrame,
    ContractViolationError,
    FSMState,
    FreshnessGuard,
    FeatureVector,
    LiveClock,
    ReplayClock,
    ScriptedClock,
    StateTransitionEnvelope,
    TickEnvelope,
    assert_transition,
    relay_ticks,
)


# ------------------------------------------------------------------ TickEnvelope


def _tick(**over):
    base = dict(
        ts_us=1_700_000_000_000_000,
        venue="BINANCE_FUT",
        feed_mode="CRYPTO_NATIVE",
        sym="BTCUSDT",
        price=47500.5,
        qty=1.25,
        side="BUY",
        agg_id=2718281,
        liq_flag=False,
    )
    base.update(over)
    return TickEnvelope(**base)


def test_tick_envelope_roundtrip_and_dedup_key() -> None:
    t = _tick()
    t2 = TickEnvelope.from_dict(t.to_dict())
    assert t == t2
    assert t.dedup_key == ("BINANCE_FUT", "BTCUSDT", 2718281)
    # No exchange id -> full identity tuple dedup key.
    t3 = _tick(agg_id=None)
    assert t3.dedup_key == ("BINANCE_FUT", "BTCUSDT", t3.ts_us, 47500.5, 1.25, "BUY")


def test_tick_envelope_rejects_bad_schemas() -> None:
    with pytest.raises(ContractViolationError):
        _tick(ts_us=1_700_000_000_000_000.0)  # float ts (bool-of-int trap)
    with pytest.raises(ContractViolationError):
        _tick(ts_us=-1)
    with pytest.raises(ContractViolationError):
        _tick(feed_mode="SOME_OTHER")
    with pytest.raises(ContractViolationError):
        _tick(side="LONG")
    with pytest.raises(ContractViolationError):
        _tick(price=float("nan"))
    with pytest.raises(ContractViolationError):
        _tick(qty=0.0)
    with pytest.raises(ContractViolationError):
        _tick(liq_flag=1)  # bool is not int in this contract
    with pytest.raises(ContractViolationError):
        TickEnvelope.from_dict({**_tick().to_dict(), "schemaVersion": "9.9.9"})


# ------------------------------------------------------------------ FeatureVector


def test_feature_vector_hash_is_order_independent_and_deterministic() -> None:
    f1 = FeatureVector(
        sym="BTCUSDT", feed_class="CRYPTO_NATIVE", ts_us=1_700_000_000_000_000,
        regime="COMPRESSION_COIL",
        features={"delta_z": 1.5, "absorption_z": -0.25, "vwap_dist": 0.75},
    )
    f2 = FeatureVector(
        sym="BTCUSDT", feed_class="CRYPTO_NATIVE", ts_us=1_700_000_000_000_000,
        regime="COMPRESSION_COIL",
        features={"vwap_dist": 0.75, "delta_z": 1.5, "absorption_z": -0.25},
    )
    assert f1.feature_hash == f2.feature_hash
    assert f1.feature_hash == f1.feature_hash  # stable within process
    expected = hashlib.sha256(
        json.dumps(
            {
                "schemaVersion": "0.1.0", "sym": "BTCUSDT", "feedClass": "CRYPTO_NATIVE",
                "tsUs": 1_700_000_000_000_000, "regime": "COMPRESSION_COIL",
                "features": {"absorption_z": -0.25, "delta_z": 1.5, "vwap_dist": 0.75},
            },
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()
    assert f1.feature_hash == expected


def test_feature_vector_rejects_non_finite_and_wrong_types() -> None:
    with pytest.raises(ContractViolationError):
        FeatureVector(sym="S", feed_class="CRYPTO_NATIVE", ts_us=1, regime="R",
                      features={"bad": float("nan")})
    with pytest.raises(ContractViolationError):
        FeatureVector(sym="S", feed_class="CRYPTO_NATIVE", ts_us=1, regime="R",
                      features={"bad": float("inf")})
    with pytest.raises(ContractViolationError):
        FeatureVector(sym="S", feed_class="CRYPTO_NATIVE", ts_us=1, regime="R",
                      features={"bad": "0.5"})
    with pytest.raises(ContractViolationError):
        FeatureVector(sym="S", feed_class="CRYPTO_NATIVE", ts_us=1, regime="R",
                      features={"bad": True})
    with pytest.raises(ContractViolationError):
        FeatureVector(sym="S", feed_class="HYPOTHETICAL_CLASS", ts_us=1, regime="R")  # unknown feed class


def test_feature_vector_schema_drift_fails_closed() -> None:
    fv = FeatureVector(sym="S", feed_class="EQUITY_CFD", ts_us=1, regime="R", features={"x": 1.0})
    d = fv.to_dict()
    assert FeatureVector.from_dict(d).feature_hash == fv.feature_hash
    drifted = {**d, "schemaVersion": "0.2.0"}
    with pytest.raises(ContractViolationError, match="schema drift"):
        FeatureVector.from_dict(drifted)
    with pytest.raises(ContractViolationError, match="schema drift"):
        FeatureVector(sym="S", feed_class="EQUITY_CFD", ts_us=1, regime="R",
                      features={"x": 1.0}, schema_version="0.2.0")


# ------------------------------------------------------------------ FSM contracts


def test_fsm_transition_table_is_exactly_frozen() -> None:
    table = {s: frozenset(t) for s, t in ALLOWED_TRANSITIONS.items()}
    assert table == {
        FSMState.DORMANT: frozenset({FSMState.STALKING}),
        FSMState.STALKING: frozenset({FSMState.SWEEP_ARMED, FSMState.DORMANT}),
        FSMState.SWEEP_ARMED: frozenset({FSMState.ABSORPTION_CONFIRMED, FSMState.STALKING, FSMState.DORMANT}),
        FSMState.ABSORPTION_CONFIRMED: frozenset({FSMState.TRIGGERED, FSMState.STALKING, FSMState.DORMANT}),
        FSMState.TRIGGERED: frozenset({FSMState.MANAGED, FSMState.DORMANT}),
        FSMState.MANAGED: frozenset({FSMState.DORMANT}),
    }
    # Full legal path walks cleanly.
    path = [FSMState.DORMANT, FSMState.STALKING, FSMState.SWEEP_ARMED,
            FSMState.ABSORPTION_CONFIRMED, FSMState.TRIGGERED, FSMState.MANAGED, FSMState.DORMANT]
    for a, b in zip(path, path[1:]):
        assert_transition(a, b)  # must not raise


@pytest.mark.parametrize("prev,new", [
    (FSMState.DORMANT, FSMState.TRIGGERED),
    (FSMState.SWEEP_ARMED, FSMState.MANAGED),
    (FSMState.STALKING, FSMState.STALKING),  # self-transitions prohibited
    (FSMState.MANAGED, FSMState.TRIGGERED),
    (FSMState.TRIGGERED, FSMState.SWEEP_ARMED),
])
def test_fsm_rejects_illegal_transitions(prev, new) -> None:
    with pytest.raises(ContractViolationError):
        assert_transition(prev, new)


def test_state_transition_envelope_roundtrip_and_rejection() -> None:
    env = StateTransitionEnvelope(
        sym="ETHUSDT", prev_state=FSMState.SWEEP_ARMED,
        new_state=FSMState.ABSORPTION_CONFIRMED, ts_us=1_700_000_000_000_000,
        reason="reclaim+micro-bos", evidence_hash="ab" * 32,
    )
    env2 = StateTransitionEnvelope.from_dict(env.to_dict())
    assert env == env2
    with pytest.raises(ContractViolationError):
        StateTransitionEnvelope(
            sym="ETHUSDT", prev_state=FSMState.DORMANT, new_state=FSMState.MANAGED,
            ts_us=1, reason="illegal",
        )
    with pytest.raises(ContractViolationError):
        StateTransitionEnvelope.from_dict({**env.to_dict(), "prevState": "NOPE"})


# ------------------------------------------------------------------ Clock DI


def test_live_clock_is_int_and_monotonic() -> None:
    clk = LiveClock()
    a, b = clk.now_us(), clk.now_us()
    assert type(a) is int and a > 0
    assert b >= a


def test_scripted_clock_is_deterministic_and_fail_closed() -> None:
    timeline = [1_000_000, 1_500_000, 2_500_000]
    c1, c2 = ScriptedClock(timeline), ScriptedClock(timeline)
    outs1 = [c1.now_us() for _ in range(3)]
    outs2 = [c2.now_us() for _ in range(3)]
    assert outs1 == outs2 == timeline
    with pytest.raises(ContractViolationError):
        c1.now_us()  # overrun
    for bad in ([], [5, 5], [3, 2], [1.5, 2]):
        with pytest.raises(ContractViolationError):
            ScriptedClock(bad)


def test_replay_clock_two_instances_identical_operation_sequences() -> None:
    a, b = ReplayClock(start_us=1_700_000_000_000_000), ReplayClock(start_us=1_700_000_000_000_000)
    seq = [500_000, 250_000, 1_000_000]
    out_a = [a.advance_us(d) for d in seq]
    out_b = [b.advance_us(d) for d in seq]
    assert out_a == out_b == [1_700_000_000_500_000, 1_700_000_000_750_000, 1_700_000_001_750_000]
    with pytest.raises(ContractViolationError):
        a.advance_us(0)


# ------------------------------------------------------------------ BridgeRelay


def test_bridge_relay_ticks_roundtrip_and_feed_mode_tagging() -> None:
    raw = [dict(tsUs=1_700_000_000_000_000, venue="BRIDGE", sym="BTCUSDT",
                price=47500.0, qty=0.5, side="SELL", aggId=7)]
    frame = relay_ticks(raw, sent_us=1_700_000_000_001_000, relay_seq=3)
    assert frame.ticks[0].feed_mode == "BRIDGE_RELAY"
    rt = BridgeRelayFrame.from_dict(frame.to_dict())
    assert rt == frame
    # Native-feed ticks are rejected on relay frames (fail-closed).
    native = TickEnvelope.from_dict({**frame.ticks[0].to_dict(), "feedMode": "CRYPTO_NATIVE"})
    with pytest.raises(ContractViolationError):
        BridgeRelayFrame(kind="TICKS", sent_us=1, relay_seq=0, ticks=(native,))


def test_bridge_relay_snapshot_heartbeat_and_rejections() -> None:
    snap = BridgeRelayFrame(kind="SNAPSHOT", sent_us=1_700_000_000_000_000, relay_seq=1,
                            snapshot={"sym": "BTCUSDT", "poc": 47530.0})
    assert BridgeRelayFrame.from_dict(snap.to_dict()).snapshot["poc"] == 47530.0
    hb = BridgeRelayFrame(kind="HEARTBEAT", sent_us=1_700_000_000_000_001, relay_seq=2)
    assert hb.ticks == () and hb.snapshot is None
    with pytest.raises(ContractViolationError):
        BridgeRelayFrame(kind="TICKS", sent_us=1, relay_seq=0)  # TICKS without ticks
    with pytest.raises(ContractViolationError):
        BridgeRelayFrame(kind="SNAPSHOT", sent_us=1, relay_seq=0)  # SNAPSHOT without snapshot
    with pytest.raises(ContractViolationError):
        BridgeRelayFrame(kind="GOSSIP", sent_us=1, relay_seq=0)


# ------------------------------------------------------------------ Freshness + registry


def test_freshness_guard_contract_surface() -> None:
    g = FreshnessGuard(now_fn=lambda: 1_800_000_000.0)
    assert g.is_fresh(1_799_999_950.0, max_age_s=100.0) is True
    assert g.is_fresh(1_799_999_850.0, max_age_s=100.0) is False
    v = g.check(1_799_999_950_000, max_age_s=100.0)  # ms auto-detect (>= 1e12)
    assert v.fresh is True and v.age_s == pytest.approx(50.0)


def test_contracts_semver_registry_frozen() -> None:
    """Pin the registry: any schema change must bump here AND update this test (review gate)."""
    assert CONTRACTS_SEMVER == {
        "contracts_package": "1.0.0",
        "freshness": "1.0.0",
        "tick_envelope": "1.0.0",
        "feature_vector": "0.1.0",
        "fsm_envelopes": "1.0.0",
        "clocks": "1.0.0",
        "bridge_relay": "1.0.0",
    }
