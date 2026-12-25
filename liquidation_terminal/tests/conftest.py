"""Shared pytest fixtures — module-global state isolation (HOTFIX, Q-906-R2/R3).

Root cause of the order-dependent `test_fetch_live_agg_trades_deduplicates_and_
supports_incremental_after_agg_id` suite failure: `inhouse_fp_signals` keeps
module-global fetch state (`_FP_COOLDOWN_UNTIL`, `_FP_FAPI_GEO_BLOCKED_UNTIL`,
live/pq caches) and `inhouse_liq_engine` keeps an outbound transport breaker
(`_OUTBOUND_FAILED_HOSTS`, `_OUTBOUND_FIREWALLED_UNTIL`). Any test (or real
upstream response) that trips a 429/451 path leaves that state behind and
short-circuits later fetch-based assertions in the same process.

This autouse fixture snapshots nothing — it deterministically resets the
documented state surface before AND after every test, making order-dependent
pollution structurally impossible (verified additionally by
`scripts/run_pytest_shuffled.py` seeded-order CI runs).
"""

from __future__ import annotations

import pytest


def reset_fp_fetch_state() -> None:
    """Reset all module-global fetch state in `inhouse_fp_signals`."""
    from liquidation_terminal.server import inhouse_fp_signals as fps

    fps._FP_COOLDOWN_UNTIL = 0.0
    fps._FP_FAPI_GEO_BLOCKED_UNTIL = 0.0
    fps._PQ_FP_CACHE.clear()
    fps._LIVE_FP_CACHE.clear()
    fps._LIVE_1M_KLINE_CACHE.clear()
    with fps._LIVE_FP_LOCK:
        fps._LIVE_FP_KEY_LOCKS.clear()


def reset_engine_transport_state() -> None:
    """Reset the outbound transport breaker and pinned closed-bar caches in `inhouse_liq_engine`."""
    from liquidation_terminal.server import inhouse_liq_engine as eng

    eng._OUTBOUND_FAILED_HOSTS.clear()
    eng._OUTBOUND_FIREWALLED_UNTIL = 0.0
    eng._PINNED_FAPI_KLINES.clear()
    eng._HTTP_CACHE.clear()
    eng._FAPI_BACKOFF_UNTIL = 0.0
    eng._FAPI_DATA_BACKOFF_UNTIL = 0.0
    eng._FAPI_GEO_BLOCKED_UNTIL = 0.0
    eng.clear_last_kline_fetch_meta()


def reset_all_module_state() -> None:
    """Best-effort reset of every documented stateful module surface."""
    for fn in (reset_fp_fetch_state, reset_engine_transport_state):
        try:
            fn()
        except Exception:
            # Module not installed/importable in this environment; nothing to reset.
            pass


@pytest.fixture(autouse=True)
def _isolated_macro_narrative(tmp_path_factory, monkeypatch):
    """Autouse: unit tests never read or write the operator's live data/macro_narrative.json.

    The 4h cron rewrites that file (narratives, toggles, `markov_bidir`), so any test that fell
    through to the default path passed or failed with the macro regime.  Every test starts from
    the clean-clone state (file absent); tests that need a narrative install their own path.
    """
    from liquidation_terminal.engine import macro_narrative as narr

    absent = tmp_path_factory.mktemp("narrative") / "macro_narrative.json"
    monkeypatch.setattr(narr, "MACRO_NARRATIVE_PATH", absent)
    try:
        import scripts.ff_news_narrative_cron as cron
        if hasattr(cron, "MACRO_NARRATIVE_PATH"):
            monkeypatch.setattr(cron, "MACRO_NARRATIVE_PATH", absent)
    except Exception:
        pass
    narr.invalidate_macro_narrative_cache()
    yield
    narr.invalidate_macro_narrative_cache()


@pytest.fixture(autouse=True)
def _isolated_module_state():
    """Autouse: reset documented module-global state before and after each test."""
    reset_all_module_state()
    yield
    reset_all_module_state()
