"""Unit tests for Narrative Engine v2, policy gating, PIT JSONL ledger, and shadow evaluator."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.engine import macro_narrative as mn
from liquidation_terminal.engine import narrative_v2 as nv2
from liquidation_terminal.scripts import narrative_shadow_eval as nse


def test_scale_invariance_and_no_hardcoded_levels() -> None:
    s1 = nv2.rolling_zscore_last([100 + i for i in range(20)] + [150])
    s2 = nv2.rolling_zscore_last([(100 + i) * 1000 for i in range(20)] + [150 * 1000])
    assert s1 is not None and s2 is not None and abs(s1 - s2) < 1e-12


def test_decay_half_lives() -> None:
    assert abs(nv2.decay_weight(nv2.HALF_LIFE_SEC["slow"], nv2.HALF_LIFE_SEC["slow"]) - 0.5) < 1e-12
    assert abs(nv2.decay_weight(nv2.HALF_LIFE_SEC["event"], nv2.HALF_LIFE_SEC["event"]) - 0.5) < 1e-12
    assert abs(nv2.decay_weight(nv2.HALF_LIFE_SEC["fast"], nv2.HALF_LIFE_SEC["fast"]) - 0.5) < 1e-12


def test_event_blackout_plus_minus_20m() -> None:
    now = 1_800_000_000.0
    evs = [{"dateline": now + 600, "impact": "high", "ccy": "USD", "name": "CPI m/m"}]
    blk, rsn = nv2.check_event_blackout(evs, now)
    assert blk is True and "CPI" in rsn
    blk2, _ = nv2.check_event_blackout(evs, now - 1500)
    assert blk2 is False


def test_layer_degradation_and_flash_reversal() -> None:
    now = 1_800_000_000.0
    res = nv2.compute_asset_narrative_v2(
        "BTC",
        now_ts=now,
        slow_inputs={"etf_5d_aum_z": 2.0, "cb_prem_3d_z": 2.0},
        slow_age_sec=10 * 3600,  # stale (>8h TTL) -> dropped honestly
        event_inputs={"ff_surprise_z": -2.5, "x_wire_score": -1.0},
        event_age_sec=60.0,
        fast_inputs={"cvd_div_z": -2.5, "oi_quadrant": -1.0, "funding_z": -2.0, "fast_slope_atr": -2.0},
        fast_age_sec=30.0,
        ema233_dir="LONG",
    )
    assert res["layer_health"]["slow"] == "STALE"
    assert res["s_slow"] is None
    assert res["layer_health"]["event"] == "OK" and res["layer_health"]["fast"] == "OK"
    assert res["narrative"] == "SHORT"
    assert res["flash_reversal"] is True
    assert 0.0 < res["confidence"] < 1.0


def test_policy_shadow_vs_tilt_vs_veto() -> None:
    v2_long = {"narrative": "LONG", "score": 0.70, "event_blackout": False}
    assert nv2.apply_narrative_policy(("short",), v2_long, policy="shadow") == (("short",), 1.0, "SHADOW")
    assert nv2.apply_narrative_policy(("short",), v2_long, policy="tilt")[1] == 0.60
    assert nv2.apply_narrative_policy(("short",), v2_long, policy="veto")[0] == ()

    v2_blk = {"narrative": "SHORT", "score": -0.80, "event_blackout": True, "event_blackout_reason": "USD FOMC (+5m)"}
    assert nv2.apply_narrative_policy(("short",), v2_blk, policy="shadow")[0] == ()


def test_append_only_jsonl_and_shadow_eval(tmp_path: Path) -> None:
    hp = tmp_path / "narrative_history.jsonl"
    recs = [
        {"sym": "BTC", "evaluated_ts": 1000.0 + i * 1800, "score": (-0.6 if i % 2 == 0 else 0.5),
         "narrative": ("SHORT" if i % 2 == 0 else "LONG"), "flash_reversal": False, "event_blackout": False}
        for i in range(6)
    ]
    assert nv2.append_narrative_history(recs, hp) == 6
    assert nv2.append_narrative_history(recs, hp) == 6
    lines = [json.loads(x) for x in hp.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 12

    hdf = pd.DataFrame(lines[:6])
    tdf = pd.DataFrame([
        {"sym": "BTC", "entry_ts": 1200.0 + i * 1800, "side": "short", "realized_r": (2.0 if i % 2 == 0 else -1.0)}
        for i in range(6)
    ])
    ev = nse.evaluate_shadow(hdf, tdf)
    assert ev["ok"] is True and ev["matched_trades"] == 6 and ev["spearman_ic"] == 1.0


def test_macro_narrative_v2_fields_backward_compat(tmp_path: Path) -> None:
    p = tmp_path / "macro_narrative.json"
    p.write_text(json.dumps({
        "version": "macro-news-narrative-v2",
        "mode": "NARRATIVE_JSON_Z2_BOS_ONLY",
        "narrative_policy": "shadow",
        "markov_bidir": True,
        "last_check_utc": "2026-12-18T17:00:00+00:00",
        "assets": {
            "BTC": {
                "narrative": "LONG",
                "enabled": True,
                "score": 0.62,
                "confidence": 0.81,
                "conflict": 0.12,
                "s_slow": 0.5,
                "s_event": 0.3,
                "s_fast": 0.8,
                "flash_reversal": True,
                "event_blackout": False,
                "layer_health": {"slow": "OK", "event": "OK", "fast": "OK"},
            }
        },
    }), encoding="utf-8")
    out = mn.get_asset_narrative("BTC", path=p)
    assert out["narrativeVersion"] == "v2"
    assert out["narrativePolicy"] == "shadow"
    assert out["narrativeScore"] == 0.62
    assert out["flashReversal"] is True
    assert out["allowedSides"] == ("short",)


def test_event_blackout_blocks_macro_narrative_entry(tmp_path: Path) -> None:
    p = tmp_path / "macro_narrative.json"
    p.write_text(json.dumps({
        "version": "macro-news-narrative-v2",
        "mode": "NARRATIVE_JSON_Z2_BOS_ONLY",
        "narrative_policy": "shadow",
        "markov_bidir": True,
        "last_check_utc": "2026-12-18T17:00:00+00:00",
        "assets": {
            "BTC": {
                "narrative": "SHORT",
                "enabled": True,
                "score": -0.5,
                "event_blackout": True,
                "event_blackout_reason": "USD FOMC (+5m)",
            }
        },
    }), encoding="utf-8")
    out = mn.get_asset_narrative("BTC", path=p)
    assert out["eventBlackout"] is True
    assert out["tradeable"] is False
    assert out["allowedSides"] == ()
    assert "FOMC" in out["reason"]


def test_dynamic_event_blackout_and_allowed_pairs_and_markov_toggle(tmp_path: Path) -> None:
    import time
    now = time.time()
    p = tmp_path / "macro_narrative.json"
    # Stored event_blackout is False, yet FOMC is 5 min away in upcoming_events -> MUST block dynamically
    p.write_text(json.dumps({
        "version": "macro-news-narrative-v2",
        "mode": "NARRATIVE_JSON_Z2_BOS_ONLY",
        "narrative_policy": "shadow",
        "markov_bidir": True,
        "last_check_utc": "2026-12-18T17:00:00+00:00",
        "macro_state": {"upcoming_events": [{"dateline": now + 300, "impact": "high", "ccy": "USD", "name": "FOMC Statement"}]},
        "assets": {"BTC": {"narrative": "MIXED", "enabled": True, "event_blackout": False}},
    }), encoding="utf-8")
    out = mn.get_asset_narrative("BTC", path=p)
    assert out["eventBlackout"] is True and out["allowedSides"] == ()
    assert mn.narrative_allowed_pairs(path=p) == frozenset()

    # Once FOMC is >20m in the past, stuck stored event_blackout=True clears dynamically
    p2 = tmp_path / "macro_narrative_clear.json"
    p2.write_text(json.dumps({
        "version": "macro-news-narrative-v2",
        "mode": "NARRATIVE_JSON_Z2_BOS_ONLY",
        "narrative_policy": "shadow",
        "markov_bidir": True,
        "last_check_utc": "2026-12-18T17:00:00+00:00",
        "macro_state": {"upcoming_events": [{"dateline": now - 3600, "impact": "high", "ccy": "USD", "name": "FOMC Statement"}]},
        "assets": {"BTC": {"narrative": "MIXED", "enabled": True, "event_blackout": True, "event_blackout_reason": "stale"}},
    }), encoding="utf-8")
    out2 = mn.get_asset_narrative("BTC", path=p2)
    assert out2["eventBlackout"] is False and out2["allowedSides"] == ("short",)
    assert ("BTC", "short") in mn.narrative_allowed_pairs(path=p2)

    # Toggling a MIXED asset OFF->ON under markov_bidir=True must keep tradeable=True
    mn.set_asset_enabled("BTC", False, path=p2)
    cfg_on = mn.set_asset_enabled("BTC", True, path=p2)
    assert cfg_on["assets"]["BTC"]["tradeable"] is True


def test_estimate_daily_adverse_swap_usd_converts_non_usd_profit_ccy() -> None:
    from types import SimpleNamespace
    from liquidation_terminal.engine.z2_live_executor import estimate_daily_adverse_swap_usd

    chfjpy = SimpleNamespace(
        swap_mode=1, swap_long=-6.1206, swap_short=-17.37,
        trade_contract_size=100000.0, point=0.001,
        trade_tick_value=0.6188769858, trade_tick_size=0.001,
        currency_profit="JPY",
    )
    sw_jpy = estimate_daily_adverse_swap_usd(chfjpy, lots=0.06, is_buy=False, mid_px=185.98)
    assert 0.50 <= sw_jpy <= 0.80, f"expected ~$0.645/day, got {sw_jpy}"

    eurgbp = SimpleNamespace(
        swap_mode=1, swap_long=-7.16, swap_short=0.056,
        trade_contract_size=100000.0, point=1e-5,
        trade_tick_value=1.27858, trade_tick_size=1e-5,
        currency_profit="GBP",
    )
    sw_gbp = estimate_daily_adverse_swap_usd(eurgbp, lots=1.0, is_buy=True, mid_px=0.83)
    assert abs(sw_gbp - (7.16 * 1.27858)) < 1e-3

    # Favorable short swap returns 0.0
    assert estimate_daily_adverse_swap_usd(eurgbp, lots=1.0, is_buy=False, mid_px=0.83) == 0.0

    # Without tick_value on non-USD quote currency, fail safe to 0.0 instead of mislabeling JPY as USD
    chfjpy_no_tv = SimpleNamespace(
        swap_mode=1, swap_long=-6.12, swap_short=-17.37,
        trade_contract_size=100000.0, point=0.001,
        trade_tick_value=0.0, trade_tick_size=0.0,
        currency_profit="JPY",
    )
    assert estimate_daily_adverse_swap_usd(chfjpy_no_tv, lots=0.06, is_buy=False, mid_px=185.98) == 0.0

    # USD-quoted instrument works identically with or without tick_value
    eurusd = SimpleNamespace(
        swap_mode=1, swap_long=-13.472, swap_short=0.107,
        trade_contract_size=100000.0, point=1e-5,
        trade_tick_value=1.0, trade_tick_size=1e-5,
        currency_profit="USD",
    )
    assert abs(estimate_daily_adverse_swap_usd(eurusd, lots=1.0, is_buy=True, mid_px=1.07) - 13.472) < 1e-3
