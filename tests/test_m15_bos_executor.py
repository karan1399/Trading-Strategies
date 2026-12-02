import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import m15_bos_executor as ex  # noqa: E402


def _make_short_setup(entry=3674.4, confirm=3667.5, sl=3732.4, tp1=3555.4, tp2=3499.5):
    return ex.BosSetup(
        setup_id="TEST:XAUUSD:SHORT",
        venue="FUNDEDNEXT_MT5_11808165",
        venue_type="mt5",
        symbol="XAUUSD",
        direction="SHORT",
        grade="A+ INSTITUTIONAL",
        entry_px=entry,
        confirm_px=confirm,
        sl_px=sl,
        tp1_px=tp1,
        tp2_px=tp2,
    )


def test_short_sweep_then_subsequent_bos_close():
    s = _make_short_setup()
    # Bar 1: below entry; Bar 2: sweeps entry (3676 >= 3674.4) but closes above trigger (3670 > 3667.5)
    # Bar 3: closes below bos trigger (3665 <= 3667.5) -> CONFIRMED
    bars = [
        {"time": 1000, "open": 3655, "high": 3665, "low": 3650, "close": 3662},
        {"time": 1900, "open": 3662, "high": 3676, "low": 3661, "close": 3670},
        {"time": 2800, "open": 3670, "high": 3672, "low": 3660, "close": 3665},
    ]
    st, ev = ex.evaluate_m15_state_machine(s, bars)
    assert st["status"] == "CONFIRMED"
    assert ev == "BOS_CONFIRMED"
    assert st["sweep_ts"] == 1900
    assert st["confirm_bar_ts"] == 2800
    assert st["confirm_close"] == 3665


def test_single_candle_wick_sweep_and_bos_close():
    s = _make_short_setup()
    # Same candle sweeps 3675.0 (>= 3674.4) and rejects closing at 3664.0 (<= 3667.5)
    bars = [{"time": 1000, "open": 3666, "high": 3675, "low": 3663, "close": 3664}]
    st, ev = ex.evaluate_m15_state_machine(s, bars)
    assert st["status"] == "CONFIRMED"
    assert ev == "BOS_CONFIRMED"


def test_forming_candle_does_not_confirm_early():
    s = _make_short_setup()
    closed = [{"time": 1000, "open": 3655, "high": 3660, "low": 3650, "close": 3658}]
    live = {"time": 1900, "open": 3658, "high": 3676, "low": 3660, "close": 3662}
    st, ev = ex.evaluate_m15_state_machine(s, closed, live_bar=live)
    assert st["status"] == "ARMED_WAIT_BOS"
    assert ev == "SWEEP_ARMED"


def test_sl_breach_invalidates_before_bos():
    s = _make_short_setup()
    bars = [
        {"time": 1000, "open": 3670, "high": 3678, "low": 3669, "close": 3676},
        {"time": 1900, "open": 3676, "high": 3733, "low": 3675, "close": 3720},
        {"time": 2800, "open": 3720, "high": 3721, "low": 3660, "close": 3661},
    ]
    st, ev = ex.evaluate_m15_state_machine(s, bars)
    assert st["status"] == "INVALIDATED"
    assert ev == "INVALIDATED"


def test_eff_r_auto_tp2_fallback_and_rejection():
    # At close 3665, sl=3732.4 -> sl_dist=67.4; tp1=3555.4 -> 1.63R (<1.95), tp2=3499.5 -> 2.46R (>=1.95)
    ok, tp, r, err = ex.compute_trade_metrics("SHORT", 3665.0, 3732.4, 3555.4, 3499.5, spread=0.38, tp_mode="auto", min_r=1.95)
    assert ok is True
    assert tp == 3499.5
    assert r > 2.4

    ok1, _, _, err1 = ex.compute_trade_metrics("SHORT", 3665.0, 3732.4, 3555.4, 3499.5, spread=0.38, tp_mode="tp1", min_r=1.95)
    assert ok1 is False
    assert "< 1.95" in err1


def test_load_setups_filters_open_book_refs_and_grade(tmp_path):
    sample = {
        "setups": [
            {"id": "S1", "venue": "FUNDEDNEXT_MT5_11808165", "symbol": "XAUUSD", "direction": "SHORT", "grade": "A+ INSTITUTIONAL", "entry_px": 3674.4, "bos_15m_trigger": 3667.5, "sl_px": 3732.4, "tp1_px": 3555.4, "tp2_px": 3499.5},
            {"id": "S2", "venue": "FUNDEDNEXT_MT5_11808165", "symbol": "EURUSD", "direction": "SHORT", "grade": "A HIGH-CONFLUENCE", "entry_px": 1.0902, "bos_15m_trigger": 1.0894, "sl_px": 1.0964, "tp1_px": 1.0774, "tp2_px": 1.0715},
            {"id": "S3", "venue": "HYPERLIQUID_AND_MT5_OPEN_BOOK_REF", "symbol": "BTCUSD", "direction": "SHORT", "grade": "A+ INSTITUTIONAL", "entry_px": 61680.0, "bos_15m_trigger": 61420.0, "sl_px": 62760.0, "tp1_px": 59150.0, "tp2_px": 57720.0},
        ]
    }
    html = tmp_path / "c35.html"
    html.write_text(f"<script>const DATA = {json.dumps(sample)};\n</script>", encoding="utf-8")
    aplus = ex.load_setups_from_source(html, min_grade="A+")
    assert [x.symbol for x in aplus] == ["XAUUSD"]
    agrade = ex.load_setups_from_source(html, min_grade="A")
    assert [x.symbol for x in agrade] == ["XAUUSD", "EURUSD"]


def test_parse_args_smoke():
    ns = ex.parse_args(["--source", "dummy.html", "--min-grade", "A+"])
    assert ns.min_grade == "A+"
    assert ns.live is False


def test_delta_xautusd_symbol_resolution_and_sizing_and_post_only():
    import delta_exec

    dl = delta_exec.DeltaLive()
    assert dl.map_symbol("XAUUSD") == "XAUTUSD"
    assert dl.map_symbol("XAU") == "XAUTUSD"
    assert dl.map_symbol("PEPEUSDT") == "1000PEPEUSD"

    dl.product_spec = lambda sym: (
        {"id": 99999, "symbol": "XAUTUSD", "contract_value": "0.001", "tick_size": "0.01", "maintenance_margin": "0.5", "initial_margin": "5.0"}
        if sym == "XAUTUSD"
        else None
    )
    dl.ticker = lambda sym: (
        {"mark_price": "3665.00", "quotes": {"best_bid": "3664.90", "best_ask": "3665.10"}}
        if sym == "XAUTUSD"
        else None
    )

    s_delta = ex.BosSetup(
        setup_id="D1:XAUUSD:SHORT",
        venue="DELTA_INDIA",
        venue_type="delta",
        symbol="XAUUSD",  # Must resolve cleanly to XAUTUSD!
        direction="SHORT",
        grade="A+ INSTITUTIONAL",
        entry_px=3674.4,
        confirm_px=3667.5,
        sl_px=3680.9,  # ~16.00 stop distance -> 0.016 USD risk per 0.001 XAUTUSD contract -> 20 contracts for $0.32!
        tp1_px=3625.0,
        tp2_px=3600.0,
    )
    res_mkt = ex.execute_delta_confirmed(dl, s_delta, delta_risk_usd=0.32, tp_mode="auto", min_r=1.95, live=False, delta_order_mode="market")
    assert res_mkt["ok"] is True
    assert res_mkt["symbol"] == "XAUTUSD"
    assert res_mkt["contract_value"] == 0.001
    assert res_mkt["size"] == 20
    assert res_mkt["est_risk_usd"] <= 0.32 + 1e-6

    res_po = ex.execute_delta_confirmed(dl, s_delta, delta_risk_usd=0.32, tp_mode="auto", min_r=1.95, live=False, delta_order_mode="post_only")
    assert res_po["ok"] is True
    assert res_po["order_mode"] == "post_only"
    assert res_po["fill_px"] >= 3665.10  # Passive maker sell at/above best_ask


def test_load_quant360_armed_triggers_and_mt5_cb_review_gate(tmp_path):
    q360_feed = {
        "schema": "quant360.armed_triggers.v1",
        "setups": [
            {
                "sym": "BTC",
                "delta_symbol": "BTCUSD",
                "mt5_symbol": "BTCUSD",
                "direction": "SHORT",
                "confluence_score": 84.0,
                "entry_px": 92000.0,
                "sl_px": 92900.0,
                "mt5_sl_px": 92950.0,
                "tp1_px": 89900.0,
                "tp2_px": 88500.0,
                "slot_risk_usd": 0.31,
                "mt5_slot_risk_usd": 6.25,
                "mt5_proposal_eligible": True,
                "venue_route": "DELTA_INDIA_EXEC_PLUS_MT5_PROPOSAL",
            }
        ],
    }
    p_feed = tmp_path / "quant360_armed_triggers.json"
    p_feed.write_text(json.dumps(q360_feed), encoding="utf-8")
    loaded = ex.load_setups_from_source(p_feed, min_grade="A+")
    assert {s.venue_type for s in loaded} == {"delta", "mt5"}

    # Review-only MT5 proposals when MT5 -3.0R circuit breaker is tripped must never auto-execute
    p_mt5_cb = tmp_path / "antigravity_mt5_proposals.json"
    p_mt5_cb.write_text(
        json.dumps(
            {
                "proposals": [
                    {
                        "authority": "ARENA_PROPOSES_ANTIGRAVITY_EXECUTES_MT5",
                        "execution_gate": "REVIEW_ONLY_MT5_CB_TRIPPED",
                        "mt5_symbol": "BTCUSD",
                        "direction": "SHORT",
                        "confluence_score": 88.0,
                        "entry_px": 92000.0,
                        "sl_px": 92950.0,
                        "tp1_px": 89900.0,
                        "tp2_px": 88500.0,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert ex.load_setups_from_source(p_mt5_cb, min_grade="ALL") == []


def test_tp1_exhaustion_before_bos_invalidates_and_dry_run_loop_idempotent(monkeypatch, tmp_path):
    s = _make_short_setup(entry=3674.4, confirm=3667.5, sl=3732.4, tp1=3555.4, tp2=3499.5)
    # Bar 1 sweeps 3676 (ARMED_WAIT_BOS); Bar 2 wicks all the way through TP1 (3550 <= 3555.4) and snaps back above confirm (3670 > 3667.5)
    bars = [
        {"time": 1000, "open": 3662, "high": 3676, "low": 3661, "close": 3670},
        {"time": 1900, "open": 3670, "high": 3671, "low": 3550, "close": 3670},
    ]
    st, ev = ex.evaluate_m15_state_machine(s, bars)
    assert st["status"] == "INVALIDATED"
    assert ev == "INVALIDATED"
    assert "TP1" in st["invalid_reason"]

    # Dry-run loop idempotency: second poll on the exact same confirm_bar_ts must not re-invoke execute_delta_confirmed
    src = tmp_path / "delta_card.json"
    src.write_text(
        json.dumps(
            {
                "setups": [
                    {
                        "id": "D_IDEM",
                        "venue": "DELTA_INDIA",
                        "symbol": "XAUUSD",
                        "direction": "SHORT",
                        "grade": "A+ INSTITUTIONAL",
                        "entry_px": 3674.4,
                        "bos_15m_trigger": 3667.5,
                        "sl_px": 3685.0,
                        "tp1_px": 3640.0,
                        "tp2_px": 3620.0,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    state_f = tmp_path / "state.json"
    monkeypatch.setattr(
        ex,
        "fetch_delta_m15_bars",
        lambda sym, limit=24: (
            [
                {"time": 1000, "open": 3662, "high": 3676, "low": 3661, "close": 3670},
                {"time": 1900, "open": 3670, "high": 3671, "low": 3660, "close": 3664},
            ],
            None,
        ),
    )
    punch_calls = []

    def fake_exec_delta(*a, **kw):
        punch_calls.append(1)
        return {"ok": True, "status": "DRY_RUN_PUNCH", "symbol": "XAUTUSD", "size": 15}

    monkeypatch.setattr(ex, "execute_delta_confirmed", fake_exec_delta)
    ns = ex.parse_args(["--source", str(src), "--venue", "delta", "--state-file", str(state_f), "--lookback-bars", "2"])
    ex.run_cycle(ns)
    ex.run_cycle(ns)
    assert len(punch_calls) == 1

