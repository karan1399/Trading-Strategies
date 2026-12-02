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
