from __future__ import annotations

from pathlib import Path
from typing import Any

from liquidation_terminal.engine.live_trade_store import LiveTradeStore
from liquidation_terminal.engine.per_asset_sl_audit import (
    PerAssetSlGuard,
    audit_all_assets,
    compute_asset_sl_profile,
)
from liquidation_terminal.engine.z2_live_executor import (
    Z2LiveExecutor,
    _symbol_asset_class,
)


def _mk_row(
    sym: str,
    side: str,
    realized_r: float,
    opened_ts: int,
    *,
    closed_ts: int | None = None,
    z_score: float = 2.6,
    max_r: float = 0.3,
    status: str = "DRY_CLOSED",
    setup_type: str = "30M_DUAL_Z2_SQZ",
    mode: str = "DRY",
    exit_reason: str = "SL_HIT",
) -> dict[str, Any]:
    return {
        "sym": sym,
        "side": side,
        "realized_r": realized_r,
        "realized_pnl_usd": realized_r * 10.0,
        "opened_ts": opened_ts,
        "closed_ts": closed_ts if closed_ts is not None else opened_ts + 3600,
        "z_score": z_score,
        "max_r": max_r,
        "mae_r": -1.0 if realized_r < 0 else -0.2,
        "fr_bps": 0.1,
        "status": status,
        "setup_type": setup_type,
        "mode": mode,
        "exit_reason": exit_reason if realized_r < 0 else "FULL_TP_HIT",
    }


def test_shrinkage_protects_small_samples_from_false_quarantine() -> None:
    rows = [_mk_row("SUI", "short", -1.0, 1_797_000_000 + i * 86400) for i in range(3)]
    prof = compute_asset_sl_profile("SUI", rows, asset_class="CRYPTO")
    assert prof["quarantine"] is False
    assert prof["cooldown_hours"] == 0
    assert prof["max_z"] is None
    assert prof["rules"] == ["PASS"]


def test_persistent_bleeder_triggers_quarantine() -> None:
    rows = [_mk_row("XAU", "short", -1.0, 1_797_000_000 + i * 43200) for i in range(10)]
    prof = compute_asset_sl_profile("XAU", rows, asset_class="COMMODITY")
    assert prof["quarantine"] is True
    assert prof["risk_scale"] == 0.0
    assert prof["dominant_leak"] == "PERSISTENT_BLEEDER"
    assert "QUARANTINE" in prof["rules"]


def test_asset_specific_climax_z_and_cooldown_rules() -> None:
    base_ts = 1_797_000_000
    # ETH pattern: Z < 3.5 wins cleanly, Z >= 3.5 blows up (0/4)
    eth_rows = [
        _mk_row("ETH", "short", 3.5, base_ts + i * 86400, z_score=2.7) for i in range(5)
    ] + [
        _mk_row("ETH", "short", -1.0, base_ts + (10 + i) * 86400, z_score=3.8) for i in range(4)
    ]
    eth_prof = compute_asset_sl_profile("ETH", eth_rows, asset_class="CRYPTO")
    assert eth_prof["quarantine"] is False
    assert eth_prof["max_z"] == 3.5
    assert "MAXZ_3.5" in eth_prof["rules"]

    # NZDUSD pattern: Z >= 3.5 trends smoothly (4/5 wins), stays uncapped
    nzd_rows = [
        _mk_row("NZDUSD", "short", 3.5, base_ts + i * 86400, z_score=3.9) for i in range(4)
    ] + [_mk_row("NZDUSD", "short", -1.0, base_ts + 5 * 86400, z_score=3.9)]
    nzd_prof = compute_asset_sl_profile("NZDUSD", nzd_rows, asset_class="FX")
    assert nzd_prof["max_z"] is None

    # DASH pattern: < 12h rapid re-entries after SL fail (0/3), spaced entries win cleanly
    dash_rows = [
        _mk_row("DASH", "short", 3.5, base_ts + i * 86400, z_score=2.5) for i in range(5)
    ]
    for j in range(3):
        t0 = base_ts + (20 + j * 2) * 86400
        dash_rows.append(_mk_row("DASH", "short", -1.0, t0, closed_ts=t0 + 1800))
        dash_rows.append(_mk_row("DASH", "short", -1.0, t0 + 3600, closed_ts=t0 + 7200))
    dash_prof = compute_asset_sl_profile("DASH", dash_rows, asset_class="CRYPTO")
    assert dash_prof["cooldown_hours"] == 12
    assert "CD12H" in dash_prof["rules"]


def test_directional_skew_blocks_losing_side_only() -> None:
    base_ts = 1_797_000_000
    rows = [
        _mk_row("AUDCHF", "long", -1.0, base_ts + i * 43200, z_score=2.4) for i in range(5)
    ] + [
        _mk_row("AUDCHF", "short", 3.5, base_ts + (10 + i) * 43200, z_score=2.4) for i in range(4)
    ]
    prof = compute_asset_sl_profile("AUDCHF", rows, asset_class="FX")
    assert prof["quarantine"] is False
    assert "long" in prof["blocked_sides"]
    assert "short" not in prof["blocked_sides"]


def test_paxg_and_xaut_mapped_to_commodity_asset_class() -> None:
    assert _symbol_asset_class("PAXG") == "COMMODITY"
    assert _symbol_asset_class("PAXGUSDT") == "COMMODITY"
    assert _symbol_asset_class("XAUT") == "COMMODITY"


def test_store_last_sl_ts_and_executor_sl_guard(tmp_path: Path) -> None:
    db_path = tmp_path / "sl_guard_test.db"
    store = LiveTradeStore(db_path)
    now_ts = 1_797_480_000

    with store._lock:
        # Insert 10 XAU losses (quarantined), latest closed 1h ago
        for i in range(10):
            ot = (now_ts - 7200) if i == 9 else (now_ts - (20 - i) * 43200)
            ct = (now_ts - 3600) if i == 9 else (ot + 3600)
            store._conn.execute(
                """
                INSERT INTO trades(trade_key, mode, sym, mt5_symbol, tf, setup_type, side, lots, entry_price, sl_price, orig_sl_price, tp_price,
                                   risk_usd, expected_r, status, opened_ts, closed_ts, exit_price, realized_pnl_usd,
                                   realized_r, z_score, exit_reason, max_r, mae_r)
                VALUES(?, 'DRY', 'XAU', 'XAUUSD.p', '30m', '30M_DUAL_Z2_SQZ', 'short', 0.01, 3680, 3705, 3705, 3592, 6.0, 3.5,
                       'DRY_CLOSED', ?, ?, 3705, -6.0, -1.0, 3.0, 'SL_HIT', 0.2, -1.0)
                """,
                (f"DRY:XAU:30M:SL:{i}", ot, ct),
            )
        # Insert BTC: 5 spaced wins (<3.5) + 3 climax losses (>=3.5) + 1 recent 2h-ago SL with 12h re-entry losses
        for i in range(5):
            ot = now_ts - (15 - i) * 86400
            store._conn.execute(
                """
                INSERT INTO trades(trade_key, mode, sym, mt5_symbol, tf, setup_type, side, lots, entry_price, sl_price, orig_sl_price, tp_price,
                                   risk_usd, expected_r, status, opened_ts, closed_ts, exit_price, realized_pnl_usd,
                                   realized_r, z_score, exit_reason, max_r, mae_r)
                VALUES(?, 'DRY', 'BTC', 'BTCUSD.p', '30m', '30M_DUAL_Z2_SQZ', 'short', 0.01, 45000, 45500, 45500, 43250, 6.0, 3.5,
                       'DRY_CLOSED', ?, ?, 43250, 21.0, 3.5, 2.7, 'FULL_TP_HIT', 3.5, -0.1)
                """,
                (f"DRY:BTC:30M:W:{i}", ot, ot + 3600),
            )
        for j in range(3):
            ot = now_ts - (5 - j) * 43200
            store._conn.execute(
                """
                INSERT INTO trades(trade_key, mode, sym, mt5_symbol, tf, setup_type, side, lots, entry_price, sl_price, orig_sl_price, tp_price,
                                   risk_usd, expected_r, status, opened_ts, closed_ts, exit_price, realized_pnl_usd,
                                   realized_r, z_score, exit_reason, max_r, mae_r)
                VALUES(?, 'DRY', 'BTC', 'BTCUSD.p', '30m', '30M_DUAL_Z2_SQZ', 'short', 0.01, 45200, 45800, 45800, 43100, 6.0, 3.5,
                       'DRY_CLOSED', ?, ?, 45800, -6.0, -1.0, 3.9, 'SL_HIT', 0.1, -1.0)
                """,
                (f"DRY:BTC:30M:Z:{j}", ot, ot + 3600),
            )
        store._conn.commit()

    rep = audit_all_assets(store._conn, class_resolver=_symbol_asset_class)
    assert "XAU" in rep["summary"]["quarantined_syms"]
    assert "BTC" in rep["summary"]["max_z_capped_syms"]

    guard = PerAssetSlGuard(store, class_resolver=_symbol_asset_class)
    ok_xau, reason_xau, _, _ = guard.evaluate_signal("XAU", "short", 2.8, now_ts)
    assert ok_xau is False and "ASSET_QUARANTINE" in reason_xau

    ok_btc_hi, reason_btc_hi, _, _ = guard.evaluate_signal("BTC", "short", 3.8, now_ts)
    assert ok_btc_hi is False and "ASSET_CLIMAX_Z" in reason_btc_hi

    ok_btc_lo, reason_btc_lo, scale_btc, _ = guard.evaluate_signal("BTC", "short", 2.7, now_ts)
    assert ok_btc_lo is True and reason_btc_lo == "OK" and scale_btc == 1.0

    # Verify last_symbol_sl_ts detects recent SL within 12h and ignores expired window
    assert store.last_symbol_sl_ts("XAU", cooldown_sec=12 * 3600, now_ts=now_ts) == now_ts - 3600
    assert store.last_symbol_sl_ts("XAU", cooldown_sec=1800, now_ts=now_ts) is None
    # Verify executor initializes sl_guard cleanly
    ex = Z2LiveExecutor(store=store, per_asset_guardrails_enabled=True)
    assert ex.sl_guard is not None
    store.close()
