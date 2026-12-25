"""Unit tests for CoinGlass Legend live parity overlay and STEP3_PRO50 / DRY-LIVE sync upgrades."""
from __future__ import annotations

from pathlib import Path
import time

import pytest

from liquidation_terminal.engine.cg_legend_live import (
    _parse_liq_rows,
    clear_live_legend_cache,
    fetch_live_legend_liq_map,
    resolve_cg_agg_symbol,
)
from liquidation_terminal.engine.liq_z2_tracker import (
    LiqZ2DryTracker,
    evaluate_bar_bracket_progression,
    scan_candles_z2_state,
)
from liquidation_terminal.engine.live_trade_store import LiveTradeStore
from liquidation_terminal.engine.z2_live_executor import (
    Z2LiveExecutor,
    compute_z2_runner_trail_sl,
)


STEP3_KWARGS = {
    "be_trigger_r": 1.50,
    "be_lock_r": -0.65,
    "mid_trigger_r": 2.00,
    "mid_lock_r": 0.35,
    "runner_trigger_r": 3.00,
    "runner_floor_r": 1.50,
    "runner_atr_mult": 1.50,
}


def test_cg_legend_live_cache_parses_exact_tuple_order_and_skips_fx() -> None:
    clear_live_legend_cache()
    assert resolve_cg_agg_symbol("XAU") == "XAUUSDT"
    assert resolve_cg_agg_symbol("BTC", "BTCUSDT") == "BTCUSDT"
    assert resolve_cg_agg_symbol("EURUSD") is None
    assert resolve_cg_agg_symbol("AUDJPY") is None

    # CoinGlass #aggregated_liq_kline tuple: [ts, short_liq_usd, long_liq_usd]
    parsed = _parse_liq_rows([[1797530400, 982489.14, 100.08], [1797584400000, 43.92, 497377.39]])
    assert parsed[1797530400] == pytest.approx((100.08, 982489.14))
    assert parsed[1797584400] == pytest.approx((497377.39, 43.92))

    calls = {"n": 0}

    def fake_fetch(pair: str, cg_tf: str) -> dict[int, tuple[float, float]]:
        calls["n"] += 1
        assert pair == "XAUUSDT" and cg_tf == "m30"
        return {1797530400: (100.08, 982489.14)}

    m1 = fetch_live_legend_liq_map("XAU", "30m", ttl_sec=120.0, fetcher=fake_fetch)
    m2 = fetch_live_legend_liq_map("XAU", "30m", ttl_sec=120.0, fetcher=fake_fetch)
    assert calls["n"] == 1
    assert m1[1797530400] == (100.08, 982489.14)
    assert m2[1797530400] == (100.08, 982489.14)
    assert fetch_live_legend_liq_map("EURUSD", "30m", fetcher=fake_fetch) == {}


def test_step3_pro50_three_stage_monotonic_trailing_stop() -> None:
    entry, sl0, atr = 100.0, 102.0, 0.80  # short: risk = 2.0
    sl, mr, best, ph = compute_z2_runner_trail_sl("short", entry, sl0, sl0, entry, atr, 98.0, 0.0, **STEP3_KWARGS)
    assert ph == "INITIAL" and sl == pytest.approx(102.0)

    # +1.50R MFE -> -0.65R soft cushion (101.30)
    sl, mr, best, ph = compute_z2_runner_trail_sl("short", entry, sl0, sl, best, atr, 97.0, mr, **STEP3_KWARGS)
    assert ph == "CUSHION_-0.65R" and sl == pytest.approx(101.30)

    # +2.10R MFE -> +0.35R profit lock (99.30)
    sl, mr, best, ph = compute_z2_runner_trail_sl("short", entry, sl0, sl, best, atr, 95.8, mr, **STEP3_KWARGS)
    assert ph == "STEP2_+0.35R" and sl == pytest.approx(99.30)

    # +3.50R MFE -> max(+1.50R=97.00, 93.00 + max(1.5*0.8=1.2, 0.5*2=1.0)=94.20) => 94.20
    sl, mr, best, ph = compute_z2_runner_trail_sl("short", entry, sl0, sl, best, atr, 93.0, mr, **STEP3_KWARGS)
    assert ph == "RUNNER_+1.50R" and sl == pytest.approx(94.20)

    # Price pulls back slightly: stop never widens
    sl2, _, _, _ = compute_z2_runner_trail_sl("short", entry, sl0, sl, best, atr, 95.0, mr, **STEP3_KWARGS)
    assert sl2 == pytest.approx(sl)


def test_dry_bracket_progression_with_step3_locks_profit_on_pullback() -> None:
    t0 = 1_790_000_000
    candles = [
        {"time": t0 + 1800, "open": 100.0, "high": 100.5, "low": 95.5, "close": 96.2, "atr": 0.8},   # +2.25R -> locks +0.35R (99.30)
        {"time": t0 + 3600, "open": 96.2, "high": 99.6, "low": 96.0, "close": 99.4, "atr": 0.8},   # stops at stepped SL 99.30 (+0.35R)
    ]
    res = evaluate_bar_bracket_progression(
        side="short",
        entry_px=100.0,
        sl_px=102.0,
        tp_px=90.0,
        candles=candles,
        start_after_bar_ts=t0,
        now_ts=t0 + 7200,
        trail_kwargs=STEP3_KWARGS,
    )
    assert res["resolved"] is True
    assert res["exit_reason"] == "SUDO_TP_HIT"
    assert res["realized_r"] == pytest.approx(0.35)


def test_dry_cost_bps_by_class_and_executor_tp_r_override(tmp_path: Path) -> None:
    store = LiveTradeStore(tmp_path / "sync_test.db")
    try:
        cb = int(time.time()) - 3600
        sig_fx = {
            "sym": "EURUSD", "side": "short", "setupTag": "Z2", "confirmBarAt": cb,
            "confirmedAt": cb + 1800, "confirmClose": 1.0000, "sl": 1.0020, "tp2r": 0.9900,
            "tpRMult": 5.0, "atr": 0.00088, "zScore": 2.4, "liquidationUsd": 100000.0, "tradeStatus": "RUNNING",
        }
        # Default 10 bps preserved when omitted; 4.0 bps applied when dry_cost_bps_by_class passed (non-halfway exact $3.00)
        store.sync_z2_trades(
            [sig_fx],
            risk_usd=15.0,
            now_ts=cb + 1800,
            dry_cost_bps_by_class={"FX": 4.0},
        )
        rows = store.get_z2_state_snapshot()["z2_trades"]
        assert len(rows) == 1
        assert rows[0]["est_cost_usd"] == pytest.approx(3.00)
        assert rows[0]["expected_r"] == pytest.approx(5.0)
        assert rows[0]["trail_sl"] == pytest.approx(1.0020)
    finally:
        store.close()


def test_sync_future_max_r_guard_and_blocked_class_archive(tmp_path: Path) -> None:
    """Regressions:
    1. A freshly-inserted DRY_OPEN trade without chronological trail_sl/lastTfCts never
       leaks end-of-window future max_r into reconcile_open_z2_trades (XAU id=6250 bug).
    2. archive_disallowed_z2_trades archives blocked EQUITY/FX classes (including BABA).
    3. Trailed +0.35R / +1.50R exits are preserved verbatim via _trailed_or_gap_realized_r.
    """
    from liquidation_terminal.engine.z2_live_executor import _symbol_asset_class

    assert _symbol_asset_class("BABA") == "EQUITY"
    assert _symbol_asset_class("NBIS") == "EQUITY"
    assert _symbol_asset_class("SOXL") == "INDEX_ETF"

    store = LiveTradeStore(tmp_path / "future_maxr_test.db")
    try:
        cb = int(time.time()) - 7200
        # Raw payload WITHOUT trailSl/lastTfCts carrying an inflated end-of-window maxR=2.23
        store.sync_z2_trades(
            [
                {
                    "sym": "XAU", "side": "short", "setupTag": "Z2", "confirmBarAt": cb,
                    "confirmedAt": cb + 1800, "confirmClose": 3704.98, "sl": 3729.58,
                    "tp2r": 3581.98, "tpRMult": 5.0, "atr": 10.93, "zScore": 2.9,
                    "liquidationUsd": 120000.0, "tradeStatus": "RUNNING",
                    "maxR": 2.2329, "maeR": -0.30, "sudoTpHit": True,
                },
                {
                    "sym": "BABA", "side": "short", "setupTag": "Z2", "confirmBarAt": cb,
                    "confirmedAt": cb + 1800, "confirmClose": 100.0, "sl": 102.0,
                    "tp2r": 90.0, "tpRMult": 5.0, "atr": 0.89, "zScore": 2.5,
                    "liquidationUsd": 90000.0, "tradeStatus": "RUNNING",
                },
                {
                    "sym": "BTC", "side": "short", "setupTag": "Z2", "confirmBarAt": cb,
                    "confirmedAt": cb + 1800, "confirmClose": 45601.5, "sl": 46349.1,
                    "tp2r": 41863.5, "tpRMult": 5.0, "atr": 332.0, "zScore": 2.6,
                    "liquidationUsd": 500000.0, "tradeStatus": "SUDO_TP",
                    "exitAt": cb + 5400, "exitPrice": 45339.84, "realizedR": 0.35,
                    "maxR": 2.15, "sudoTpHit": True, "trailSl": 45339.84,
                    "bestPx": 43994.16, "lastTfCts": cb + 5400, "trailActive": True,
                },
            ],
            risk_usd=15.0,
            now_ts=cb + 5400,
        )
        store.archive_disallowed_z2_trades(None, now_ts=cb + 5400, blocked_classes=("EQUITY", "FX"))
        rows = {r["sym"]: r for r in store.get_z2_state_snapshot()["z2_trades"]}
        assert "BABA" not in rows
        assert rows["XAU"]["status"] == "DRY_OPEN"
        assert rows["XAU"]["max_r"] == pytest.approx(0.0)
        assert rows["XAU"]["trail_sl"] == pytest.approx(3729.58)
        assert rows["BTC"]["status"] == "DRY_CLOSED"
        assert rows["BTC"]["exit_reason"] == "SUDO_TP_HIT"
        assert rows["BTC"]["realized_r"] == pytest.approx(0.35)
    finally:
        store.close()


def test_activated_assets_only_pnl_filtering(tmp_path: Path) -> None:
    """Header DRY PnL, z2_asset_stats, and dashboard snapshot exclude disabled/non-activated assets."""
    store = LiveTradeStore(tmp_path / "activated_only.db")
    try:
        cb = int(time.time()) - 7200
        store.sync_z2_trades(
            [
                {
                    "sym": "BTC", "side": "short", "setupTag": "Z2", "confirmBarAt": cb,
                    "confirmedAt": cb + 1800, "confirmClose": 50000.0, "sl": 50500.0,
                    "tp2r": 47500.0, "tpRMult": 5.0, "atr": 220.0, "zScore": 2.6,
                    "liquidationUsd": 400000.0, "tradeStatus": "SUDO_TP",
                    "exitAt": cb + 5400, "exitPrice": 49250.0, "realizedR": 1.5,
                    "maxR": 3.1, "sudoTpHit": True, "trailSl": 49250.0,
                    "bestPx": 48450.0, "lastTfCts": cb + 5400, "trailActive": True,
                },
                {
                    "sym": "DASH", "side": "short", "setupTag": "Z2", "confirmBarAt": cb + 1800,
                    "confirmedAt": cb + 3600, "confirmClose": 40.0, "sl": 41.0,
                    "tp2r": 35.0, "tpRMult": 5.0, "atr": 0.45, "zScore": 2.8,
                    "liquidationUsd": 200000.0, "tradeStatus": "TP",
                    "exitAt": cb + 7200, "exitPrice": 35.0, "realizedR": 5.0,
                    "maxR": 5.0, "sudoTpHit": True,
                },
            ],
            risk_usd=15.0,
            now_ts=cb + 7200,
        )
        # Unfiltered preserves both BTC (+22.50) and DASH (+75.00)
        unfiltered = store.get_dry_pnl_summary()
        assert unfiltered["dry_total_pnl_usd"] == pytest.approx(97.50)

        # Activated-only (BTC only) strictly excludes disabled DASH
        act = frozenset({"BTC"})
        act_sum = store.get_dry_pnl_summary(active_syms=act)
        assert act_sum["dry_total_pnl_usd"] == pytest.approx(22.50)
        assert act_sum["dry_closed"] == 1

        z2_snap = store.get_z2_state_snapshot(active_syms=act)
        assert [r["sym"] for r in z2_snap["z2_trades"]] == ["BTC"]
        assert [s["sym"] for s in z2_snap["z2_asset_stats"]] == ["BTC"]
        assert z2_snap["z2_asset_stats"][0]["sudo_only_sl"] == 1
        assert z2_snap["z2_asset_stats"][0]["full_tp"] == 0

        dash_snap = store.get_dashboard_snapshot(active_dry_syms=act)
        assert dash_snap["pnl_summary"]["dry_total_pnl_usd"] == pytest.approx(22.50)
    finally:
        store.close()
