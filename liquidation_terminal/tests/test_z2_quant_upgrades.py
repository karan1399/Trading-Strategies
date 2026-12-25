"""Regression & unit tests for P0/P1/P2 Z2 quant, risk, and GUI execution upgrades."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from liquidation_terminal.engine import liq_z2_tracker as z2_mod
from liquidation_terminal.engine.live_trade_store import LiveTradeStore
from liquidation_terminal.engine.z2_live_executor import ENGINE_MAGIC, Z2LiveExecutor


def _build_z2_candles_and_trend(
    *,
    base_ts: int = 1_797_100_800,
    n_trend: int = 240,
    n_bars: int = 110,
    price_base: float = 100.0,
    liq_usd: float = 15_000.0,
    spike_vwz: float = -0.5,
    confirm_vwz: float = -0.8,
    confirm_top_ls: float = 1.85,
    bullish_4h: bool = False,
    liq_source: str = "synth_of",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Build causal 4H trend bars + 30M Z2 short-spike -> breakdown confirmation candles."""
    base_ts -= base_ts % 86400
    t_step = 14400
    trend_start = base_ts - (n_trend - 18) * t_step
    trend: list[dict[str, Any]] = []
    for i in range(n_trend):
        t_i = trend_start + i * t_step
        px = (price_base * (0.85 + 0.0012 * i)) if bullish_4h else (price_base * (1.25 - 0.0012 * i))
        trend.append({
            "time": t_i, "open": px, "high": px * 1.005, "low": px * 0.995, "close": px, "volume": 1000.0,
        })

    c_start = base_ts
    candles: list[dict[str, Any]] = []
    for j in range(n_bars):
        c_ts = c_start + j * 1800
        # Vary liquidations across earlier bars ($50..$170) so MAD scale > 0 and z > 2 on $2.5k+ spikes.
        base_liq = 50.0 + (j % 5) * 30.0
        vol = 500.0 + (j % 4) * 50.0
        o = price_base
        c = price_base - 0.20 if (j % 2 == 0) else price_base + 0.10
        hi = max(o, c) + 0.8
        lo = min(o, c) - 0.8
        s_liq = base_liq
        vwz_v = -0.4
        tls_v = 1.1
        if j == 106:
            # Spike bar above UTC day VWAP (>= Z2_LOOKBACK=96 warmup) so spike gate passes
            o = price_base + 0.30
            c = price_base + 0.60
            hi = c + 0.90
            lo = price_base + 0.05
            s_liq = liq_usd
            vol = 4000.0
            vwz_v = spike_vwz
        elif j == 107:
            # Breakdown confirmation bar: closes below spikeLow & day VWAP
            o = price_base - 0.10
            c = price_base - 1.50
            hi = price_base + 0.20
            lo = c - 0.50
            vol = 2000.0
            vwz_v = confirm_vwz
            tls_v = confirm_top_ls
        row: dict[str, Any] = {
            "time": c_ts,
            "open": round(o, 4),
            "high": round(hi, 4),
            "low": round(lo, 4),
            "close": round(c, 4),
            "volume": round(vol, 2),
            "qvol": round(vol * c, 2),
            "liqSource": liq_source,
            "longLiquidationUsd": 50.0 + (j % 3) * 20.0,
            "shortLiquidationUsd": round(s_liq, 2),
            "synthLongLiqUsd": 50.0 + (j % 3) * 20.0,
            "synthShortLiqUsd": round(s_liq, 2),
            "vwz": vwz_v,
            "topLs": tls_v,
            "isClosed": True,
        }
        candles.append(row)
    cutoff = candles[-1]["time"] + 1800
    return candles, trend, cutoff


class _FakeUpgradeMT5:
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_SLTP = 6
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    TRADE_RETCODE_DONE = 10009
    TRADE_RETCODE_PLACED = 10008

    def __init__(
        self,
        *,
        px_by_sym: dict[str, tuple[float, float, int, float, float]],
        positions: list[Any] | None = None,
        trade_allowed: bool = True,
        equity: float = 5000.0,
        now_ts: int = 1_797_160_060,
    ) -> None:
        self._now = now_ts
        self._next_tk = 950001
        self.trade_allowed = trade_allowed
        self.equity = equity
        self.balance = equity
        self.px_by_sym = dict(px_by_sym)
        self.positions = list(positions or [])
        self.orders: list[Any] = []
        self.deals: list[Any] = []
        self.sent: list[dict[str, Any]] = []

    def initialize(self, **kw: Any) -> bool:
        return True

    def last_error(self) -> tuple[int, str]:
        return (1, "OK")

    def terminal_info(self) -> Any:
        return SimpleNamespace(trade_allowed=self.trade_allowed)

    def account_info(self) -> Any:
        return SimpleNamespace(
            login=12198074,
            currency="USD",
            balance=self.balance,
            equity=self.equity,
            margin_free=3000.0,
            margin_level=450.0,
            server="FundedNext-Server",
            company="FundedNext Ltd",
        )

    def symbol_select(self, sym: str, enable: bool = True) -> bool:
        return sym in self.px_by_sym

    def symbol_info(self, sym: str) -> Any:
        row = self.px_by_sym.get(sym)
        if row is None:
            return None
        return SimpleNamespace(
            name=sym,
            visible=True,
            trade_mode=4,
            volume_min=0.01,
            volume_max=100.0,
            volume_step=0.01,
            digits=row[2],
            point=row[3],
            trade_stops_level=0,
            filling_mode=3,
            trade_contract_size=row[4],
        )

    def symbol_info_tick(self, sym: str) -> Any:
        row = self.px_by_sym[sym]
        return SimpleNamespace(bid=row[0], ask=row[1], time=int(self._now), time_msc=int(self._now * 1000))

    def copy_ticks_range(self, sym: str, d0: Any, d1: Any, flags: int) -> list[dict[str, Any]]:
        row = self.px_by_sym[sym]
        return [{"time": int(self._now), "time_msc": int(self._now * 1000), "bid": row[0], "ask": row[1]}]

    def order_calc_profit(self, otype: int, sym: str, vol: float, op: float, cl: float) -> float:
        diff = (cl - op) if otype == self.ORDER_TYPE_BUY else (op - cl)
        return round(diff * vol * self.px_by_sym[sym][4], 4)

    def order_calc_margin(self, otype: int, sym: str, vol: float, op: float) -> float:
        return round(15.0 * vol, 2)

    def positions_get(self, **kw: Any) -> list[Any]:
        return list(self.positions)

    def orders_get(self, **kw: Any) -> list[Any]:
        return list(self.orders)

    def history_deals_get(self, d0: Any, d1: Any, **kw: Any) -> list[Any]:
        return list(self.deals)

    def order_send(self, req: dict[str, Any]) -> Any:
        self.sent.append(dict(req))
        if req.get("action") == self.TRADE_ACTION_SLTP:
            for p in self.positions:
                if p.ticket == req["position"]:
                    p.sl = req["sl"]
                    p.tp = req["tp"]
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=req["position"], comment="SLTP")
        tk = self._next_tk
        self._next_tk += 1
        self.positions.append(SimpleNamespace(
            ticket=tk, symbol=req["symbol"], type=req["type"], volume=req["volume"],
            price_open=req["price"], sl=req["sl"], tp=req["tp"], profit=0.0,
            magic=req["magic"], comment=req["comment"], time=int(self._now), time_msc=int(self._now * 1000),
        ))
        return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=tk, deal=tk, price=req["price"], comment="OK")


def test_failed_broker_refresh_preserves_position_metadata_and_vetoes_entries(tmp_path: Path) -> None:
    now = 1_797_160_060
    broker = _FakeUpgradeMT5(px_by_sym={"ETHUSD.pi": (1500.0, 1500.6, 2, 0.01, 1.0)}, now_ts=now)
    ticket = 12345
    broker.positions.append(SimpleNamespace(
        ticket=ticket, symbol="ETHUSD.pi", type=1, volume=0.1, price_open=1500.0,
        sl=1515.0, tp=1470.0, profit=0.0, magic=ENGINE_MAGIC,
    ))
    snapshots = iter([tuple(broker.positions), None])
    broker.positions_get = lambda **_: next(snapshots, None)
    store = LiveTradeStore(tmp_path / "failed_refresh.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now)
        saved = {str(ticket): {"logical_sl": 1510.0, "server_sl": 1515.0}}
        store.set_kv("pos_trail", saved)
        executor = Z2LiveExecutor(store, mt5_mod=broker)
        executor.monitor_logical_stops = lambda *args, **kwargs: []
        executor._manage_trailing_stops = lambda *args, **kwargs: []
        state = executor.step(signals=[{"sym": "EURUSD"}], closed_bars_by_sym={}, now_ts=now)
        assert "positions_get" in state["mt5_status"]["reason"]
        assert state["mt5_status"]["account_match"] is False
        assert store.get_kv("pos_trail") == saved
        assert not broker.sent
    finally:
        store.close()


def test_gui_unknown_submission_survives_executor_restart(tmp_path: Path) -> None:
    now = 1_797_160_060
    broker = _FakeUpgradeMT5(
        px_by_sym={"HK50.p": (20000.0, 20004.0, 1, 0.1, 1.0)}, trade_allowed=False, now_ts=now,
    )
    calls = []

    def delayed_confirmation(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(retcode=-1, submission_uncertain=True)

    store = LiveTradeStore(tmp_path / "unknown_gui.db")
    signal = {
        "sym": "HK50", "side": "short", "confirmBarAt": now - 1800, "confirmedAt": now,
        "confirmClose": 20000.0, "sl": 20100.0, "tp2r": 19650.0, "zScore": 3.2,
        "liquidationUsd": 800_000.0,
    }
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now)
        for offset in (0, 5):
            executor = Z2LiveExecutor(store, mt5_mod=broker, gui_fallback=True, gui_executor=delayed_confirmation)
            state = executor.step(signals=[signal], closed_bars_by_sym={}, now_ts=now + offset)
            assert state["recent_actions"][0]["status"] == "GUI_SUBMISSION_UNCONFIRMED"
        assert len(calls) == 1
        assert not broker.sent
    finally:
        store.close()


def test_unavailable_margin_vetoes_order(tmp_path: Path) -> None:
    now = 1_797_160_060
    broker = _FakeUpgradeMT5(px_by_sym={"HK50.p": (20000, 20004, 1, 0.1, 1.0)}, now_ts=now)
    broker.order_calc_margin = lambda *args: None
    store = LiveTradeStore(tmp_path / "margin_unavailable.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now)
        executor = Z2LiveExecutor(store, mt5_mod=broker)
        state = executor.step(signals=[{
            "sym": "HK50", "side": "short", "confirmBarAt": now - 1800, "confirmedAt": now,
            "confirmClose": 20000, "sl": 20100, "zScore": 3.2,
        }], closed_bars_by_sym={}, now_ts=now)
        assert state["recent_actions"][0]["status"] == "MARGIN_UNAVAILABLE"
        assert not broker.sent
    finally:
        store.close()


def test_pending_fill_and_close_by_reconcile_by_broker_position_identity(tmp_path: Path) -> None:
    store = LiveTradeStore(tmp_path / "position_identity.db")
    try:
        store.record_trade_entry(
            trade_key="LIVE:EURUSD:identity", mode="LIVE", sym="EURUSD", mt5_symbol="EURUSD",
            tf="30M", setup_type="30M_DUAL_Z2_SQZ", side="long", lots=0.05, entry_price=1.08,
            sl_price=1.07, tp_price=1.115, risk_usd=15, expected_r=3.5, opened_ts=100,
            ticket=101, order_type="LIMIT",
        )
        opening = {"entry": 0, "order": 101, "position_id": 202}
        position = {"ticket": 303, "identifier": 202, "pnl": 1.25}
        store.update_open_marks(mt5_positions=[position], mt5_deals=[opening], now_ts=170)
        row = store.get_dashboard_snapshot()["db_trades"][0]
        assert (row["status"], row["position_id"]) == ("OPEN", 202)

        early = {"ticket": 500, "entry": 1, "position_id": 202, "time": 180, "price": 1.09, "profit": 5}
        final = {"ticket": 501, "entry": 3, "position_id": 202, "time": 190, "price": 1.10, "profit": 10}
        deals = [final, early, dict(early)]
        store.update_open_marks(mt5_deals=deals, mt5_verified=False, now_ts=195)
        assert store.get_dashboard_snapshot()["db_trades"][0]["status"] == "OPEN"
        store.update_open_marks(mt5_positions=[], mt5_deals=deals, now_ts=200)
        row = store.get_dashboard_snapshot()["db_trades"][0]
        assert (row["status"], row["closed_ts"], row["realized_pnl_usd"]) == ("CLOSED", 190, 15.0)
    finally:
        store.close()


def test_tracker_retains_configured_catchup_window_and_removes_resolved_candidates(tmp_path: Path, monkeypatch) -> None:
    from liquidation_terminal.engine import liq_z2_tracker

    close_time = 1_797_160_200
    signal = {
        "sym": "BTC", "side": "short", "confirmBarAt": close_time - 1800, "confirmedAt": close_time,
        "tradeStatus": "RUNNING",
    }
    sent = []

    def scan(*args, **kwargs):
        return {"sym": "BTC", "signals": [dict(signal)], "lastClosedAt": close_time}

    monkeypatch.setattr(liq_z2_tracker, "_safe_scan_z2_state", scan)
    store = LiveTradeStore(tmp_path / "tracker_age.db")
    try:
        tracker = liq_z2_tracker.LiqZ2DryTracker(store, symbols=["BTC"], narrative_only=False)
        tracker.live_executor = SimpleNamespace(signal_max_age_sec=2700,
                                               step=lambda **kw: sent.append(kw["signals"]) or {})
        monkeypatch.setattr(store, "sync_z2_trades", lambda *args, **kwargs: {})
        tracker.step_once(now_ts=close_time, force_scan=True)
        tracker.step_once(now_ts=close_time + 2100, force_scan=True)
        assert sent[-1] == [signal]
        signal["tradeStatus"] = "SL"
        tracker.step_once(now_ts=close_time + 2120, force_scan=True)
        assert sent[-1] == []
    finally:
        store.close()

def test_z2_crypto_floor_vwz_guard_crowding_and_ema_risk_mult() -> None:
    """$5k crypto floor blocks tiny BTC spikes (FX exempt); vwz<-2.25 blocks chase; topLs+4H EMA telemetry attaches."""
    # 1. Crypto < $5k liquidation blocked while >= $5k confirms with topLs/vwz metadata
    c_small, tr_small, cut = _build_z2_candles_and_trend(liq_usd=2_500.0)
    res_small = z2_mod.scan_candles_z2_state("BTC", c_small, tr_small, cut, narrative_bias="SHORT")
    assert res_small["signals"] == []

    # 2. FX with < $5k swept pool notional is exempt from crypto floor
    c_fx, tr_fx, cut_fx = _build_z2_candles_and_trend(liq_usd=2_500.0, liq_source="fx_swept_pools")
    res_fx = z2_mod.scan_candles_z2_state("EURUSD", c_fx, tr_fx, cut_fx, narrative_bias="SHORT")
    assert len(res_fx["signals"]) == 1

    # 3. Hyper-extended VWAP chasing (vwz = -2.60 < -2.25) blocks short entry
    c_chase, tr_chase, cut_c = _build_z2_candles_and_trend(liq_usd=18_000.0, confirm_vwz=-2.60)
    res_chase = z2_mod.scan_candles_z2_state("BTC", c_chase, tr_chase, cut_c, narrative_bias="SHORT")
    assert res_chase["signals"] == []

    # 4. Aligned crypto short + topLs=1.85 -> crowdingAligned=True, ema233Aligned=True, riskMult=1.0
    c_ok, tr_ok, cut_ok = _build_z2_candles_and_trend(liq_usd=18_000.0, confirm_vwz=-0.80, confirm_top_ls=1.85, bullish_4h=False)
    res_ok = z2_mod.scan_candles_z2_state("BTC", c_ok, tr_ok, cut_ok, narrative_bias="SHORT")
    assert len(res_ok["signals"]) == 1
    sig = res_ok["signals"][0]
    assert sig["crowdingAligned"] is True
    assert sig["topLs"] == 1.85
    assert sig["vwz"] == -0.8
    assert sig["ema233Aligned"] is True
    assert sig["riskMult"] == 1.0

    # 5. Counter-4H EMA233 short under narrative_bias is now strictly blocked (4H EMA233 confluence required)
    c_ctr, tr_ctr, cut_ctr = _build_z2_candles_and_trend(liq_usd=18_000.0, confirm_vwz=-0.80, confirm_top_ls=1.20, bullish_4h=True)
    res_ctr = z2_mod.scan_candles_z2_state("ETH", c_ctr, tr_ctr, cut_ctr, narrative_bias="SHORT")
    assert len(res_ctr["signals"]) == 0
    assert len(res_ctr["watches"]) == 0


def test_z2_live_executor_manual_dedup_and_factor_bucket_cap(tmp_path: Path) -> None:
    """Manual positions count toward leg dedup & US_SEMI factor cap (max 2 pos / 50% book), while ASIA_IDX enters."""
    now_i = 1_797_160_060
    cb_fresh = now_i - 1800
    mt5_f = _FakeUpgradeMT5(
        px_by_sym={
            "NVDA.pi": (120.00, 120.04, 2, 0.01, 1.0),
            "AMD.pi": (140.00, 140.04, 2, 0.01, 1.0),
            "MU.pi": (95.00, 95.03, 2, 0.01, 1.0),
            "HK50.p": (20000.0, 20004.0, 1, 0.1, 1.0),
        },
        positions=[
            # Manual NVDA short + Engine AMD short (both in US_SEMI factor bucket, total ~$32 risk)
            SimpleNamespace(ticket=5001, symbol="NVDA.pi", type=1, volume=4.0, price_open=120.0, sl=124.0, tp=106.0, profit=0.0, magic=0, comment="manual"),
            SimpleNamespace(ticket=5002, symbol="AMD.pi", type=1, volume=4.0, price_open=140.0, sl=144.0, tp=126.0, profit=0.0, magic=ENGINE_MAGIC, comment="z2_bos_30m"),
        ],
        now_ts=now_i,
    )
    store = LiveTradeStore(tmp_path / "factor_dedup.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i - 10)
        ex = Z2LiveExecutor(
            store, mt5_mod=mt5_f, max_book_risk_usd=80.0, max_open_positions=4,
            factor_bucket_max_pos=2, factor_bucket_max_risk_usd=40.0, dedup_manual_legs=True,
        )
        sigs = [
            # Duplicate NVDA short against manual ticket 5001 -> must be skipped silently
            {"sym": "NVDA", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 120.00, "sl": 124.00, "tp2r": 106.00, "tpRMult": 3.5, "atr": 1.77, "zScore": 3.6, "liquidationUsd": 500_000.0},
            # 3rd US_SEMI short (MU) -> blocked by FACTOR_BUCKET_CAP(US_SEMI)
            {"sym": "MU", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 95.00, "sl": 99.00, "tp2r": 81.00, "tpRMult": 3.5, "atr": 1.77, "zScore": 3.5, "liquidationUsd": 500_000.0},
            # Unrelated ASIA_IDX short (HK50) -> allowed & placed
            {"sym": "HK50", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 20000.0, "sl": 20100.0, "tp2r": 19650.0, "tpRMult": 3.5, "atr": 44.4, "zScore": 3.2, "liquidationUsd": 800_000.0},
        ]
        out = ex.step(signals=sigs, closed_bars_by_sym={}, now_ts=now_i)
        assert not any(a["sym"] == "NVDA" and a["status"] == "PLACED" for a in out["recent_actions"])
        assert any(a["sym"] == "MU" and a["status"] == "FACTOR_BUCKET_CAP(US_SEMI)" for a in out["recent_actions"])
        hk = [a for a in out["recent_actions"] if a["sym"] == "HK50"]
        assert len(hk) == 1 and hk[0]["status"] == "PLACED"
    finally:
        store.close()


def test_z2_live_executor_gui_f9_live_sl_sizing_and_readonly_trail_advisory(tmp_path: Path) -> None:
    """GUI_F9 sizes strictly against broker live_sl (<= $20) and tracks read-only trail/Bid-SL advisories without SLTP calls."""
    now_i = 1_797_160_060
    cb_fresh = now_i - 1800
    mt5_f = _FakeUpgradeMT5(
        px_by_sym={"ETHUSD.pi": (1500.0, 1500.6, 2, 0.01, 1.0)},
        trade_allowed=False,
        now_ts=now_i,
    )

    def fake_gui_exec(**kw: Any) -> Any:
        tk = 970001
        mt5_f.positions.append(SimpleNamespace(
            ticket=tk, symbol=kw["symbol"], type=mt5_f.ORDER_TYPE_SELL, volume=kw["lots"],
            price_open=1500.0, sl=kw["sl"], tp=kw["tp"], profit=0.0,
            magic=0, comment=kw["comment"], time=mt5_f._now, time_msc=mt5_f._now * 1000,
        ))
        return SimpleNamespace(retcode=mt5_f.TRADE_RETCODE_DONE, order=tk, deal=tk, price=1500.0, comment="GUI_OK")

    store = LiveTradeStore(tmp_path / "gui_live_sl.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i - 10)
        ex = Z2LiveExecutor(
            store, mt5_mod=mt5_f, max_book_risk_usd=80.0, per_trade_risk_usd=20.0,
            max_spread_sl_ratio=0.14, min_eff_r=2.20, gui_fallback=True, gui_executor=fake_gui_exec,
        )
        sigs = [{
            "sym": "ETH", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb_fresh, "confirmedAt": now_i, "confirmClose": 1500.0,
            "sl": 1520.0, "tp2r": 1430.0, "tpRMult": 3.5, "atr": 8.8889,
            "zScore": 3.8, "liquidationUsd": 250_000.0,
        }]
        out = ex.step(signals=sigs, closed_bars_by_sym={}, now_ts=now_i)
        act = out["recent_actions"][0]
        assert act["status"] == "PLACED"
        # Broker SL risk (|1500 - live_sl| * lots) must not exceed per_trade_risk_usd ($20.00)
        srv_risk = abs(1500.0 - act["sl"]) * act["lots"]
        assert srv_risk <= 20.0 + 1e-6

        # Advance price to +2.10R and close next bar -> GUI_TRAIL_ADVISORY issued, ZERO API SLTP calls
        mt5_f.px_by_sym["ETHUSD.pi"] = (1458.0, 1458.6, 2, 0.01, 1.0)
        mt5_f._now = now_i + 1805
        closed_eth = {"ETH": {"bar_close_ts": cb_fresh + 3600, "time": cb_fresh + 1800, "open": 1500.0, "high": 1502.0, "low": 1457.5, "close": 1458.0}}
        out2 = ex.step(signals=[], closed_bars_by_sym=closed_eth, now_ts=now_i + 1805)
        assert not any(req.get("action") == mt5_f.TRADE_ACTION_SLTP for req in mt5_f.sent)
        assert any(ed.get("phase") == "BE_+0.35R" and ed.get("advisory_only") for ed in out2["trail_edits"])
        logs = store.get_dashboard_snapshot()["trading_logs"]
        assert any(l["event_type"] == "GUI_TRAIL_ADVISORY" for l in logs)

        # Now spike Bid back through BE logical_sl (1493.0) -> logs GUI_BID_SL_ALERT cleanly
        mt5_f.px_by_sym["ETHUSD.pi"] = (1495.0, 1495.6, 2, 0.01, 1.0)
        mt5_f._now = now_i + 1820
        ex.step(signals=[], closed_bars_by_sym={}, now_ts=now_i + 1820)
        logs2 = store.get_dashboard_snapshot()["trading_logs"]
        assert any(l["event_type"] == "GUI_BID_SL_ALERT" for l in logs2)
    finally:
        store.close()


def test_z2_live_executor_spread_sl_ratio_eff_r_and_fundednext_daily_halt(tmp_path: Path) -> None:
    """FundedNext production filters veto >14% spread/SL & <2.20 effR, and halt entries at -$140 EOD drop without auto-disarm."""
    now_i = 1_797_160_060
    cb_fresh = now_i - 1800
    mt5_f = _FakeUpgradeMT5(
        px_by_sym={
            # 16% spread/SL (0.16 on $1.00 SL, 16bps<=20bps) -> vetoed by max_spread_sl_ratio=0.14
            "SOLUSD.pi": (100.00, 100.16, 2, 0.01, 1.0),
            # 10% spread/SL (0.02 on 0.20 SL, 10bps<=20bps) + 2.35R TP -> effR=(0.47-0.02)/(0.20+0.02)=2.05 < 2.20 -> vetoed by EFF_R_VETO
            "XRPUSD.pi": (20.00, 20.02, 4, 0.0001, 10.0),
            # Clean tight bracket -> eligible when not halted
            "BTCUSD.pi": (45000.0, 45005.0, 2, 0.01, 1.0),
        },
        now_ts=now_i,
    )
    store = LiveTradeStore(tmp_path / "fundednext_gates.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i - 10)
        ex = Z2LiveExecutor(
            store,
            mt5_mod=mt5_f,
            max_book_risk_usd=80.0,
            dd_limit_pct=2.8,
            daily_loss_halt_usd=140.0,
            max_spread_sl_ratio=0.14,
            min_eff_r=2.20,
        )
        sigs = [
            {"sym": "SOL", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 100.0, "sl": 101.0, "tp2r": 96.5, "tpRMult": 3.5, "atr": 0.44, "zScore": 3.5, "liquidationUsd": 100_000.0},
            {"sym": "XRP", "side": "short", "setupTag": "SQZ", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 20.00, "sl": 20.20, "tp2r": 19.53, "tpRMult": 2.35, "atr": 0.114, "zScore": 3.0, "liquidationUsd": 100_000.0},
        ]
        out = ex.step(signals=sigs, closed_bars_by_sym={}, now_ts=now_i)
        assert any(a["sym"] == "SOL" and "SPREAD_SL_RATIO_VETO" in a["status"] for a in out["recent_actions"])
        assert any(a["sym"] == "XRP" and "EFF_R_VETO" in a["status"] for a in out["recent_actions"])
        assert out["spread_gate"]["max_sl_ratio"] == 0.14
        assert out["spread_gate"]["min_eff_r"] == 2.2
        assert out["dd_halted"] is False

        # Drop equity by $145 (past $140 FundedNext daily-loss halt, below 2.8% or triggering daily cap):
        # Entries must pause (no BTC punch!) while execution_enabled remains True (auto_disarm=False).
        mt5_f.equity = 4855.0
        mt5_f._now = now_i + 10
        btc_sig = [{
            "sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb_fresh, "confirmedAt": now_i, "confirmClose": 45000.0,
            "sl": 45500.0, "tp2r": 43250.0, "tpRMult": 3.5, "atr": 222.2, "zScore": 4.0, "liquidationUsd": 500_000.0,
        }]
        out_halt = ex.step(signals=btc_sig, closed_bars_by_sym={}, now_ts=now_i + 10)
        assert out_halt["dd_halted"] is True
        assert out_halt["execution_enabled"] is True
        assert out_halt["mode"] == "LIVE"
        assert store.get_execution_enabled() is True
        assert out_halt["recent_actions"] == []
        assert mt5_f.positions == []
    finally:
        store.close()


def test_z2_live_executor_min_lot_outside_15_20_band_and_edge_cases(tmp_path: Path) -> None:
    """Risk lands in $15-$20 when lots permit, else falls back cleanly to broker 0.01 min-lot within safety caps."""
    now_i = 1_797_439_000
    now_i -= now_i % 1800
    cb_fresh = now_i - 1800

    class FakeMinLotMT5(_FakeUpgradeMT5):
        def __init__(self, *, margin_free: float = 4000.0) -> None:
            # px_by_sym: (bid, ask, digits, point, cs)
            super().__init__(
                px_by_sym={
                    # NDX100: cs=10.0 -> raw SL 228.05 ($22.81 at 0.01), live_sl 250.86 ($25.09 at 0.01) -> outside $15-$20 -> 0.01 fallback!
                    "NDX100": (25826.0, 25827.5, 2, 0.01, 10.0),
                    # XPTUSD (simulated step straddling): SL=130 ($13.00 at 0.01, $26.00 at 0.02) -> falls outside [$15,$20] -> 0.01!
                    "XPTUSD": (1000.0, 1000.5, 2, 0.01, 10.0),
                    # XLMUSD: cs=100.0 where order_calc_profit(0.01) rounds to -0.00 -> linear probe scales into $15-$20!
                    "XLMUSD": (0.10000, 0.10002, 5, 0.00001, 100.0),
                    # US30: cs=10.0 used in bucket/headroom/catastrophic checks
                    "US30": (44000.0, 44002.0, 2, 0.01, 10.0),
                    # BTCUSD.pi: used to verify margin-clamped exact 0.01 fallback vs non-min margin veto
                    "BTCUSD.pi": (48000.0, 48005.0, 2, 0.01, 1.0),
                },
                trade_allowed=False,
                equity=5036.56,
                now_ts=now_i,
            )
            self.margin_free = float(margin_free)

        def account_info(self) -> Any:
            return SimpleNamespace(
                login=12198074,
                currency="USD",
                balance=self.balance,
                equity=self.equity,
                margin_free=self.margin_free,
                margin_level=450.0,
                server="FundedNext-Server",
                company="FundedNext Ltd",
            )

        def symbol_info(self, sym: str):
            inf = super().symbol_info(sym)
            if inf is not None and sym == "XLMUSD":
                inf.volume_max = 1000.0
            return inf

        def order_calc_profit(self, otype: int, sym: str, vol: float, op: float, cl: float) -> float:
            diff = (cl - op) if otype == self.ORDER_TYPE_BUY else (op - cl)
            cs = self.px_by_sym[sym][4]
            # Simulate MT5 2-decimal rounding (-0.00 on micro lots like XLM 0.01)
            return round(diff * vol * cs, 2)

        def order_calc_margin(self, otype: int, sym: str, vol: float, op: float) -> float:
            if sym == "BTCUSD.pi":
                return round(vol * 43000.0, 2)  # 0.01 = $430, 0.02 = $860
            if sym == "XLMUSD":
                return round(vol * 5.0, 2)  # 100 lots = $500 margin (100 units @ $0.10 = $10 notional)
            return round(vol * 500.0, 2)

    mt5_f = FakeMinLotMT5()

    def _gui_exec(**kw: Any) -> Any:
        tk = mt5_f._next_tk
        mt5_f._next_tk += 1
        sym_m = kw["symbol"]
        bid_p = mt5_f.px_by_sym[sym_m][0]
        mt5_f.positions.append(SimpleNamespace(
            ticket=tk, symbol=sym_m, type=mt5_f.ORDER_TYPE_SELL, volume=kw["lots"],
            price_open=bid_p, sl=kw["sl"], tp=kw["tp"], profit=0.0,
            magic=0, comment=kw["comment"], time=int(mt5_f._now), time_msc=int(mt5_f._now * 1000),
        ))
        return SimpleNamespace(retcode=mt5_f.TRADE_RETCODE_DONE, order=tk, deal=tk, price=bid_p, comment="GUI_OK")

    store = LiveTradeStore(tmp_path / "min_lot_edge.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i - 10)
        ex = Z2LiveExecutor(
            store, mt5_mod=mt5_f, max_book_risk_usd=80.0, max_open_positions=6,
            factor_bucket_max_pos=2, factor_bucket_max_risk_usd=40.0,
            allow_min_lot_fallback=True, min_lot_max_risk_usd=45.0,
            gui_fallback=True, gui_executor=_gui_exec,
        )
        sigs = [
            # 1) NDX100: 0.01 lot risks $25.09 (> $20, <= $40 bucket & <= $45 cap & <= 1% eq $50.37) -> 0.01 MIN_LOT_FALLBACK!
            {"sym": "NDX100", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 25826.0, "sl": 26054.05, "tp2r": 25027.81, "tpRMult": 3.5, "atr": 101.36, "zScore": 3.26, "liquidationUsd": 4_876_831.0},
            # 2) XPTUSD: 0.01 lot = $14.30 (<$15), 0.02 lot = $28.60 (>$20) -> 0.01 MIN_LOT_FALLBACK!
            {"sym": "XPT", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 1000.0, "sl": 1130.0, "tp2r": 545.0, "tpRMult": 3.5, "atr": 57.78, "zScore": 3.1, "liquidationUsd": 250_000.0},
            # 3) XLMUSD: p(0.01) = -0.00 -> linear probe discovers ~83-90 lots inside $15-$20 BAND_15_20!
            {"sym": "XLM", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 0.10000, "sl": 0.10200, "tp2r": 0.09300, "tpRMult": 3.5, "atr": 0.00089, "zScore": 2.9, "liquidationUsd": 500_000.0},
        ]
        out = ex.step(signals=sigs, closed_bars_by_sym={}, now_ts=now_i)
        placed = {a["sym"]: a for a in out["recent_actions"] if a["status"] == "PLACED"}
        assert placed["NDX100"]["lots"] == 0.01 and abs(placed["NDX100"]["risk_usd"] - 22.81) <= 0.02
        assert placed["NDX100"]["sizing_mode"] == "MIN_LOT_FALLBACK"
        assert placed["XPT"]["lots"] == 0.01 and placed["XPT"]["risk_usd"] < 15.0
        assert placed["XPT"]["sizing_mode"] == "MIN_LOT_FALLBACK"
        assert placed["XLM"]["lots"] >= 50.0 and 15.0 <= placed["XLM"]["risk_usd"] <= 20.0
        assert placed["XLM"]["sizing_mode"] == "BAND_15_20"

        # 4) Catastrophic US30 ($88 at 0.01 > $45 min_lot_max_risk_usd & > $50.37 1% equity) MUST STILL VETO!
        cb2 = cb_fresh + 1800
        mt5_f._now = now_i + 1810
        cat_sig = [{
            "sym": "US30", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb2, "confirmedAt": now_i + 1800,
            "confirmClose": 44000.0, "sl": 44800.0, "tp2r": 41200.0, "tpRMult": 3.5, "atr": 355.5, "zScore": 3.5, "liquidationUsd": 900_000.0,
        }]
        out_cat = ex.step(signals=cat_sig, closed_bars_by_sym={}, now_ts=now_i + 1810)
        assert any(a["sym"] == "US30" and "Gate 11 veto" in a["status"] for a in out_cat["recent_actions"])

        # 5) Book headroom guard: remaining headroom (~$27 on $80 cap) rejects a $33 min-lot trade so $80 book cap cannot be breached!
        out_book_blk = ex.step(signals=[{
            "sym": "US30", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb2 + 1800, "confirmedAt": now_i + 1800,
            "confirmClose": 44000.0, "sl": 44300.0, "tp2r": 42950.0, "tpRMult": 3.5, "atr": 133.3, "zScore": 3.4, "liquidationUsd": 800_000.0,
        }], closed_bars_by_sym={}, now_ts=now_i + 1820)
        assert any(a["sym"] == "US30" and "Gate 11 veto" in a["status"] for a in out_book_blk["recent_actions"])

        # 6) Free margin covers 0.01 BTC ($430 <= $450 usable) -> falls back to 0.01 lot cleanly even though normal target was 0.02 ($18)!
        mt5_f.positions = []
        mt5_f.margin_free = 500.0
        btc_margin_sig = [{
            "sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb2 + 3600, "confirmedAt": now_i + 1800,
            "confirmClose": 48000.0, "sl": 48850.0, "tp2r": 45025.0, "tpRMult": 3.5, "atr": 377.78, "zScore": 2.9, "liquidationUsd": 900_000.0,
        }]
        out_m = ex.step(signals=btc_margin_sig, closed_bars_by_sym={}, now_ts=now_i + 1830)
        btc_p = [a for a in out_m["recent_actions"] if a["sym"] == "BTC" and a["status"] == "PLACED"]
        assert len(btc_p) == 1 and btc_p[0]["lots"] == 0.01 and btc_p[0]["sizing_mode"] == "MIN_LOT_FALLBACK"
    finally:
        store.close()


@pytest.mark.parametrize("trade_allowed,supports_expiry", [(True, True), (True, False), (False, True)])
def test_z2_live_executor_catchup_requires_broker_limit_expiry(tmp_path: Path, trade_allowed: bool, supports_expiry: bool) -> None:
    now_i = 1_797_440_400
    cb_fresh = now_i - 1800

    class FakeCatchupLimitMT5:
        TRADE_ACTION_DEAL = 1
        TRADE_ACTION_PENDING = 5
        TRADE_ACTION_SLTP = 6
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TYPE_BUY_LIMIT = 2
        ORDER_TYPE_SELL_LIMIT = 3
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def __init__(self) -> None:
            self._now = now_i + 15
            self.bid = 0.46480
            self.ask = 0.46492
            self.orders: list[Any] = []
            self.positions: list[Any] = [
                SimpleNamespace(ticket=1, symbol="NVDA", type=1, volume=5.0, price_open=121.35, sl=124.55, tp=113.02, profit=5.0, magic=0, comment="", time=now_i - 1000),
                SimpleNamespace(ticket=2, symbol="AMD", type=1, volume=1.77, price_open=435.28, sl=447.73, tp=398.44, profit=-2.0, magic=0, comment="z2_bos_30m", time=now_i - 900),
                SimpleNamespace(ticket=3, symbol="NVDA", type=1, volume=11.57, price_open=120.69, sl=122.98, tp=113.03, profit=4.0, magic=0, comment="z2_bos_30m", time=now_i - 600),
                SimpleNamespace(ticket=4, symbol="NDX100", type=1, volume=0.01, price_open=25900.0, sl=26070.0, tp=25050.0, profit=-5.0, magic=0, comment="", time=now_i - 300),
            ]
            self.limit_calls: list[dict[str, Any]] = []

        def initialize(self, **kw: Any) -> bool: return True
        def last_error(self) -> tuple[int, str]: return (1, "OK")
        def terminal_info(self) -> Any: return SimpleNamespace(trade_allowed=trade_allowed)
        def account_info(self) -> Any:
            return SimpleNamespace(login=12198074, currency="USD", balance=5000.0, equity=5000.0, profit=2.0, margin_free=3500.0, margin_level=350.0, server="FundedNext-Server", company="FundedNext Ltd")
        def symbol_select(self, sym: str, enable: bool = True) -> bool: return sym in ("NZDCHF", "NVDA", "AMD", "NDX100")
        def symbol_info(self, sym: str) -> Any:
            if sym not in ("NZDCHF", "NVDA", "AMD", "NDX100"):
                return None
            if sym == "NZDCHF":
                return SimpleNamespace(name="NZDCHF", visible=True, trade_mode=4, volume_min=0.01, volume_max=50.0, volume_step=0.01, digits=5, point=0.00001, trade_tick_size=0.00005, trade_stops_level=0, filling_mode=3, trade_contract_size=100000.0, expiration_mode=4 if supports_expiry else 1)
            if sym == "NDX100":
                return SimpleNamespace(name="NDX100", visible=True, trade_mode=4, volume_min=0.01, volume_max=50.0, volume_step=0.01, digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=1.0)
            return SimpleNamespace(name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01, digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=1.0)
        def symbol_info_tick(self, sym: str) -> Any:
            if sym == "NZDCHF":
                return SimpleNamespace(bid=self.bid, ask=self.ask, time=int(self._now), time_msc=int(self._now * 1000))
            return SimpleNamespace(bid=120.0, ask=120.1, time=int(self._now), time_msc=int(self._now * 1000))
        def order_calc_profit(self, otype: int, sym: str, vol: float, op: float, cl: float) -> float:
            diff = (cl - op) if otype in (0, 2) else (op - cl)
            cs = 114000.0 if sym == "NZDCHF" else 1.0
            return round(diff * vol * cs, 2)
        def order_calc_margin(self, otype: int, sym: str, vol: float, op: float) -> float:
            return round(vol * (530.0 if sym == "NZDCHF" else 20.0), 2)
        def positions_get(self, **kw: Any) -> list[Any]:
            sym_f = kw.get("symbol")
            return [p for p in self.positions if not sym_f or p.symbol == sym_f]
        def orders_get(self, **kw: Any) -> list[Any]:
            sym_f = kw.get("symbol")
            return [o for o in self.orders if not sym_f or o.symbol == sym_f]
        def history_deals_get(self, *a: Any, **kw: Any) -> list[Any]: return []
        def order_send(self, req: dict[str, Any]) -> Any:
            if req["action"] == self.TRADE_ACTION_SLTP:
                return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=int(req.get("position") or 1), comment="sltp")
            assert req["action"] == self.TRADE_ACTION_PENDING
            self.limit_calls.append(dict(req))
            self.orders.append(SimpleNamespace(
                ticket=9911001, symbol=req["symbol"], type=req["type"],
                volume_current=req["volume"], price_open=req["price"], sl=req["sl"], tp=req["tp"],
                magic=req["magic"], comment=req["comment"], time_expiration=req["expiration"],
            ))
            return SimpleNamespace(retcode=10008, order=9911001, price=req["price"])

    mt5_c = FakeCatchupLimitMT5()

    def unexpected_gui(**kw: Any) -> Any:
        pytest.fail(f"Pending limit must not be placed through F9: {kw['symbol']}")

    store = LiveTradeStore(tmp_path / "catchup_lim.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i)
        ex = Z2LiveExecutor(
            store, mt5_mod=mt5_c, max_open_positions=4, max_book_risk_usd=100.0,
            signal_max_age_sec=2700, limit_on_drift=True,
            gui_fallback=True, gui_executor=unexpected_gui,
        )
        nzd_sig = [{
            "sym": "NZDCHF", "side": "long", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb_fresh, "confirmedAt": now_i,
            "confirmClose": 0.46456, "sl": 0.46344, "tp2r": 0.46848, "tpRMult": 3.5,
            "atr": 0.00050, "zScore": 3.81, "liquidationUsd": 650.0,
        }]
        # Step 1: 4/4 positions full -> skipped with MAX_POS
        out1 = ex.step(signals=nzd_sig, closed_bars_by_sym={}, now_ts=now_i + 15)
        assert any(a["sym"] == "NZDCHF" and "MAX_OPEN_POSITIONS_REACHED(4/4)" in a["status"] for a in out1["recent_actions"])
        assert len(mt5_c.limit_calls) == 0

        # The capacity frees within the signal's catch-up window after price drifts.
        mt5_c.positions.pop()
        mt5_c._now = now_i + 2100
        mt5_c.bid = 0.46580
        mt5_c.ask = 0.46592
        out2 = ex.step(signals=nzd_sig, closed_bars_by_sym={}, now_ts=now_i + 2100)
        if not (trade_allowed and supports_expiry):
            assert out2["recent_actions"][0]["status"] == "LIMIT_EXPIRY_UNAVAILABLE"
            assert not mt5_c.limit_calls
            return
        assert len(mt5_c.limit_calls) == 1
        req = mt5_c.limit_calls[0]
        assert req["type_time"] == 2
        assert req["expiration"] == now_i + 2700
        assert req["price"] == pytest.approx(0.46455)
        for field in ("price", "sl", "tp"):
            ticks = req[field] / 0.00005
            assert ticks == pytest.approx(round(ticks))
        lim_act = [a for a in out2["recent_actions"] if a["sym"] == "NZDCHF" and a["status"] == "PENDING_PLACED"]
        assert len(lim_act) == 1 and 14.0 <= lim_act[0]["risk_usd"] <= 20.5
        snap_rows = store.get_dashboard_snapshot()["db_trades"]
        assert any(r["sym"] == "NZDCHF" and r["status"] == "PENDING" and r["ticket"] == 9911001 and r["position_id"] is None for r in snap_rows)
    finally:
        store.close()


def test_grid_price_handles_zero_negative_and_tick_stepping() -> None:
    from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
    from liquidation_terminal.engine.z2_live_executor import _grid_price

    assert _grid_price(0.46483, 5, 0.00005, ROUND_FLOOR) == 0.4648
    assert _grid_price(0.46483, 5, 0.00005, ROUND_CEILING) == 0.46485
    assert _grid_price(1.23456, 4, 0.0, ROUND_HALF_UP) == 1.2346
    assert _grid_price(1.23456, 4, -0.01, ROUND_HALF_UP) == 1.2346


def test_daily_loss_halt_150_preserves_midday_realized_loss_across_restart(tmp_path: Path) -> None:
    """Mid-day restarts must preserve today's true $5,000 starting balance so a $150 daily DD limit tracks cumulative $70+ losses."""
    from types import SimpleNamespace
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    now_i = 1_797_449_000
    now_i -= now_i % 1800
    cb_fresh = now_i - 1800
    mt5_f = _FakeUpgradeMT5(
        px_by_sym={"BTCUSD.pi": (45000.0, 45005.0, 2, 0.01, 1.0)},
        equity=4930.0,
        now_ts=now_i,
    )
    # Earlier today the account started at $5,000 and lost $70 closed on today's broker UTC day.
    mt5_f.history_deals_get = lambda *_a, **_kw: [
        SimpleNamespace(ticket=1, symbol="AMD", type=1, entry=1, time=now_i - 600, profit=-70.0, commission=0.0, swap=0.0, comment=""),
    ]
    store = LiveTradeStore(tmp_path / "daily150.db")
    try:
        store.enable_execution_on_boot(now_ts=now_i)  # wipes dd_anchor like production server boot
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, daily_loss_halt_usd=150.0, dd_limit_pct=3.0)
        res1 = ex.step(signals=[], closed_bars_by_sym={}, now_ts=now_i + 5)
        brk1 = store.get_kv("breaker_state", {})
        assert brk1["day_start_eq"] == pytest.approx(5000.0)
        assert brk1["daily_drop_usd"] == pytest.approx(70.0)
        assert res1["dd_halted"] is False

        # Additional -$81 loss brings total today down -$151 -> breaches $150 daily halt despite restart at $4930!
        mt5_f.equity = 4849.0
        mt5_f._now = now_i + 10
        btc_sig = [{
            "sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb_fresh, "confirmedAt": now_i, "confirmClose": 45000.0,
            "sl": 45500.0, "tp2r": 43250.0, "tpRMult": 3.5, "atr": 222.2, "zScore": 4.0, "liquidationUsd": 500_000.0,
        }]
        res2 = ex.step(signals=btc_sig, closed_bars_by_sym={}, now_ts=now_i + 10)
        assert res2["dd_halted"] is True
        assert res2["recent_actions"] == []
        assert mt5_f.positions == []
    finally:
        store.close()


def test_index_5k_floor_pre1h_chase_guard_and_fx_factor_buckets() -> None:
    """Verify INDEX $5,000 liq floor, pre-1h > 1.5*ATR chase guard, and granular FX factor buckets."""
    from liquidation_terminal.engine import liq_z2_tracker as z2_mod
    from liquidation_terminal.engine.z2_live_executor import _symbol_factor_bucket

    # 1. Index ($3,500 synth_wt) must be rejected; $18,000 qualifies
    c_idx_low, tr_idx, cut_idx = _build_z2_candles_and_trend(liq_usd=3_500.0, bullish_4h=False)
    for c in c_idx_low:
        c["synthShortLiqUsd"] = min(float(c["synthShortLiqUsd"]), 200.0)
        c["synthLongLiqUsd"] = min(float(c["synthLongLiqUsd"]), 200.0)
    c_idx_low[96]["synthShortLiqUsd"] = 3_500.0
    res_idx_low = z2_mod.scan_candles_z2_state("SPY", c_idx_low, tr_idx, cut_idx, narrative_bias="SHORT")
    assert res_idx_low["signals"] == []

    # 2. Pre-1h chase > 1.5 * ATR before confirm bar (j=107, so idx-2 is j=105) must be skipped
    c_chase, tr_chase, cut_chase = _build_z2_candles_and_trend(liq_usd=18_000.0, bullish_4h=False)
    c_chase[105]["close"] = 104.0  # 1h prior close at 104 vs confirm close 98.5 (> 1.5 ATR move)
    res_chase = z2_mod.scan_candles_z2_state("BTC", c_chase, tr_chase, cut_chase, narrative_bias="SHORT")
    assert res_chase["signals"] == []

    # 3. Granular FX factor buckets prevent stacking USD pairs while permitting uncorrelated crosses
    assert _symbol_factor_bucket("EURUSD") == "FX_USD"
    assert _symbol_factor_bucket("AUDUSD") == "FX_USD"
    assert _symbol_factor_bucket("USDCAD") == "FX_USD"
    assert _symbol_factor_bucket("EURJPY") == "FX_JPY"
    assert _symbol_factor_bucket("AUDJPY") == "FX_JPY"
    assert _symbol_factor_bucket("GBPCAD") == "FX_EUR_GBP"
    assert _symbol_factor_bucket("AUDCAD") == "FX_OTHER"
    assert _symbol_factor_bucket("USDCHF") == "CHF_CARRY"


def test_fundednext_server_trade_expert_false_stays_gui_f9_ready(tmp_path: Path) -> None:
    """When MT5 terminal button is green (ti.trade_allowed=True) but broker server sets ai.trade_expert=False,
    executor must stay in GUI_F9_READY, skip API order_send, and anchor GUI SL at exact logical_sl."""
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    now_i = 1_797_460_000
    now_i -= now_i % 1800
    cb_fresh = now_i - 1800
    mt5_f = _FakeUpgradeMT5(
        px_by_sym={"HK50.p": (22000.0, 22004.0, 2, 0.1, 1.0)},
        equity=4950.0,
        now_ts=now_i,
        trade_allowed=True,
    )
    orig_ai = mt5_f.account_info
    mt5_f.account_info = lambda: SimpleNamespace(**{**orig_ai().__dict__, "trade_expert": False})
    gui_calls: list[dict[str, Any]] = []

    def fake_gui(**kw: Any) -> Any:
        gui_calls.append(kw)
        tk = 71001
        mt5_f.positions.append(SimpleNamespace(
            ticket=tk, symbol=kw["symbol"], type=mt5_f.ORDER_TYPE_SELL, volume=kw["lots"],
            price_open=22000.0, sl=kw["sl"], tp=kw["tp"], profit=0.0, magic=0, comment="",
            time=now_i, time_msc=now_i * 1000,
        ))
        return SimpleNamespace(retcode=10009, order=tk, deal=tk, position=tk, price=22000.0, volume=kw["lots"], comment="GUI_F9", method="GUI_F9")

    store = LiveTradeStore(tmp_path / "expert_false.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, gui_fallback=True, gui_executor=fake_gui)
        sig = {
            "sym": "HK50", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb_fresh, "confirmedAt": now_i,
            "confirmClose": 22000.0, "sl": 22250.0, "tp2r": 21125.0, "tpRMult": 3.5,
            "atr": 111.11, "zScore": 3.0, "liquidationUsd": 250_000.0,
        }
        out = ex.step(signals=[sig], closed_bars_by_sym={}, now_ts=now_i + 10)
        assert out["mt5_status"]["reason"] == "GUI_F9_READY"
        assert out["mt5_status"]["gui_fallback"] is True
        assert out["mt5_status"]["trade_allowed"] is False
        assert out["mt5_status"]["terminal_trade_allowed"] is True
        assert out["mt5_status"]["trade_expert"] is False
        assert mt5_f.sent == []
        assert len(gui_calls) == 1
        assert gui_calls[0]["sl"] == 22250.0  # Un-widened logical_sl in GUI mode
        assert ex.monitor_logical_stops(now_i + 15) == []
    finally:
        store.close()


def test_markov_bidir_unlocks_mixed_fx_gates_long_crowding_and_aplus_conviction(tmp_path: Path) -> None:
    """Master Quant upgrade: Z2_MAX_EMA233_ATR=50 unblocks 35-ATR BTC trends; markov_bidir=True unlocks MIXED FX,
    gates FX LONG strictly to prior-day BULL_PULL, gates Crypto topLs, and boosts A+ riskMult=1.35 ($20)."""
    assert z2_mod.Z2_MAX_EMA233_ATR == 50.0

    # 1. 35-ATR extended aligned BTC short confirms when crowding >= 1.50; topLs=1.10 blocks under markov_bidir=True
    c_ext, tr_ext, cut_ext = _build_z2_candles_and_trend(liq_usd=18_000.0, confirm_vwz=-0.5, confirm_top_ls=1.85)
    for j_r, row in enumerate(c_ext):
        row["atr"] = 0.40  # dE233 ~ 32.5 ATR (> 25 ATR legacy block, < 50 ATR new cap)
        if j_r not in (106, 107):
            row["open"] = 100.05
            row["high"] = 100.35
            row["low"] = 99.85
            row["close"] = 100.10
    c_ext[106].update({"open": 100.15, "high": 100.60, "low": 99.90, "close": 100.35})
    c_ext[107].update({"open": 100.10, "high": 100.20, "low": 99.55, "close": 99.70})  # move 0.40 = 1.0 ATR <= 1.5 ATR
    res_ok = z2_mod.scan_candles_z2_state(
        "BTC", c_ext, tr_ext, cut_ext, narrative_bias="MIXED", allow_sqz=False, markov_bidir=True
    )
    assert len(res_ok["signals"]) == 1
    sig_ok = res_ok["signals"][0]
    assert sig_ok["side"] == "short"
    assert sig_ok["convictionTier"] == "A+"
    assert sig_ok["riskMult"] == pytest.approx(1.35)

    store_sz = LiveTradeStore(tmp_path / "sz_markov.db")
    try:
        ex_sz = Z2LiveExecutor(store_sz, mt5_mod=_FakeUpgradeMT5(px_by_sym={}), min_trade_risk_usd=14.0, per_trade_risk_usd=20.0)
        assert ex_sz._target_risk_usd(sig_ok, 100.0) == pytest.approx(20.0)
        std_risk = ex_sz._target_risk_usd({"zScore": 3.2, "riskMult": z2_mod.Z2_STD_RISK_MULT}, 100.0)
        assert 14.0 <= std_risk <= 16.0
        legacy_risk = ex_sz._target_risk_usd({"zScore": 3.5}, 100.0)
        assert legacy_risk == pytest.approx(20.0)
    finally:
        store_sz.close()

    c_uncrowd, tr_u, cut_u = _build_z2_candles_and_trend(liq_usd=18_000.0, confirm_vwz=-0.5, confirm_top_ls=1.10)
    for j_r, row in enumerate(c_uncrowd):
        row["atr"] = 0.40
        if j_r not in (106, 107):
            row["open"] = 100.05
            row["high"] = 100.35
            row["low"] = 99.85
            row["close"] = 100.10
    c_uncrowd[106].update({"open": 100.15, "high": 100.60, "low": 99.90, "close": 100.35})
    c_uncrowd[107].update({"open": 100.10, "high": 100.20, "low": 99.55, "close": 99.70})
    res_blocked = z2_mod.scan_candles_z2_state(
        "BTC", c_uncrowd, tr_u, cut_u, narrative_bias="MIXED", allow_sqz=False, markov_bidir=True
    )
    assert res_blocked["signals"] == []

    # 2. Extreme parabolic 58-ATR extension still blocked
    c_para, tr_p, cut_p = _build_z2_candles_and_trend(liq_usd=18_000.0, confirm_vwz=-0.5, confirm_top_ls=1.85)
    for row in c_para:
        row["atr"] = 0.14
    res_para = z2_mod.scan_candles_z2_state(
        "BTC", c_para, tr_p, cut_p, narrative_bias="MIXED", allow_sqz=False, markov_bidir=True
    )
    assert res_para["signals"] == []

    # 3. FX MIXED LONG ("EURUSD") blocked in BULL_TREND, allowed with A+ riskMult=1.35 in BULL_PULL
    c_fx_l, tr_bull, cut_fxl = _build_z2_candles_and_trend(
        price_base=106.0, liq_usd=15_000.0, bullish_4h=True, liq_source="fx_swept_pools"
    )
    for row in c_fx_l:
        row["atr"] = 2.0
    c_fx_l[106].update({
        "open": 105.40, "close": 105.10, "high": 105.45, "low": 104.80,
        "synthLongLiqUsd": 25_000.0, "longLiquidationUsd": 25_000.0,
        "synthShortLiqUsd": 60.0, "shortLiquidationUsd": 60.0, "vwz": -0.4,
    })
    c_fx_l[107].update({
        "open": 105.20, "close": 105.55, "high": 105.70, "low": 105.00, "vwz": -0.1,
    })
    res_fx_chop_trend = z2_mod.scan_candles_z2_state(
        "EURUSD", c_fx_l, tr_bull, cut_fxl, narrative_bias="MIXED", allow_sqz=False, markov_bidir=True
    )
    assert res_fx_chop_trend["allowedSide"] == "long"
    assert res_fx_chop_trend["signals"] == []  # Prior day was BULL_TREND -> FX LONG blocked

    # Force prior completed UTC day (strictly before bar 106's UTC day) to dip -1.0 ATR while staying > EMA39 -> BULL_PULL
    tr_pull = [dict(x) for x in tr_bull]
    spk_day = c_fx_l[106]["time"] // 86400
    prev_day = spk_day - 1
    for b4 in tr_pull:
        if (b4["time"] // 86400) == prev_day:
            b4["close"] = b4["close"] - 2.0
            b4["low"] = b4["low"] - 2.0
    res_fx_pull = z2_mod.scan_candles_z2_state(
        "EURUSD", c_fx_l, tr_pull, cut_fxl, narrative_bias="MIXED", allow_sqz=False, markov_bidir=True
    )
    assert len(res_fx_pull["signals"]) == 1
    assert res_fx_pull["signals"][0]["markovState"] == "BULL_PULL"
    assert res_fx_pull["signals"][0]["convictionTier"] == "A+"
    assert res_fx_pull["signals"][0]["riskMult"] == pytest.approx(1.35)


def test_vol_comp_and_atr_pct_causal_emit_and_blowoff_veto(tmp_path: Path) -> None:
    """Verify causal volComp/atrPct computation, V6 vol sizing ramp, and >2.5% ATR blowoff veto."""
    # 1. _compute_vol_comp_series & signal attachment: strictly causal sd16/sd96 log returns
    candles, trend, cutoff = _build_z2_candles_and_trend(liq_usd=22_000.0, spike_vwz=0.5, confirm_vwz=0.5)
    # Create an expanding volatility regime over bars [92..105] vs steady baseline before bar 92
    for i in range(92, 106):
        step = 0.008 if (i % 2 == 0) else -0.007
        base_c = candles[i - 1]["close"]
        c_new = round(base_c * (1.0 + step), 4)
        candles[i]["open"] = base_c
        candles[i]["close"] = c_new
        candles[i]["high"] = round(max(base_c, c_new) + 0.25, 4)
        candles[i]["low"] = round(min(base_c, c_new) - 0.25, 4)
    base_105 = float(candles[105]["close"])
    candles[106].update({
        "open": base_105,
        "close": round(base_105 + 1.20, 4),
        "high": round(base_105 + 1.45, 4),
        "low": round(base_105 - 0.05, 4),
        "vwz": 0.6,
        "shortLiquidationUsd": 24_000.0,
        "synthShortLiqUsd": 24_000.0,
        "longLiquidationUsd": 50.0,
        "synthLongLiqUsd": 50.0,
    })
    candles[107].update({
        "open": float(candles[106]["close"]),
        "close": round(float(candles[106]["low"]) - 0.25, 4),
        "high": round(float(candles[106]["close"]) + 0.05, 4),
        "low": round(float(candles[106]["low"]) - 0.35, 4),
        "vwz": 0.5,
    })

    vc_series = z2_mod._compute_vol_comp_series(candles)
    assert vc_series[50] is None  # warmup (<96 returns) returns None
    assert vc_series[107] is not None and vc_series[107] > 1.05
    # Verify strict causality: mutating future bar > 107 does not alter vc_series[107]
    c_future = [dict(x) for x in candles]
    c_future[108]["close"] = float(c_future[108]["close"]) * 1.40
    vc_future = z2_mod._compute_vol_comp_series(c_future)
    assert vc_series[107] == pytest.approx(vc_future[107])

    res_sig = z2_mod.scan_candles_z2_state(
        "BTC", candles, trend, cutoff, narrative_bias="MIXED", allow_sqz=False, markov_bidir=True
    )
    assert len(res_sig["signals"]) == 1
    sig = res_sig["signals"][0]
    assert sig["volComp"] == pytest.approx(round(float(vc_series[107]), 4))
    assert sig["atrPct"] == pytest.approx(round(float(sig["atr"]) / float(sig["confirmClose"]), 6))

    # 2. vol_regime_sizing scales smoothly within [$14, $20] by volComp (0.70..1.10) & rejects >2.5% ATR
    now_i = 1_797_160_060
    cb_fresh = now_i - (now_i % 1800) - 1800
    mt5_vol = _FakeUpgradeMT5(px_by_sym={"BTCUSD": (100.0, 100.02, 2, 0.01, 1.0)}, now_ts=now_i)
    store = LiveTradeStore(tmp_path / "vol_store.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i)
        ex_vol = Z2LiveExecutor(
            store,
            mt5_mod=mt5_vol,
            min_trade_risk_usd=14.0,
            per_trade_risk_usd=20.0,
            max_atr_pct=0.025,
            vol_regime_sizing=True,
        )
        assert ex_vol._target_risk_usd({"setupTag": "Z2", "riskMult": 1.35, "volComp": 0.65}, 100.0) == pytest.approx(20.0)
        assert ex_vol._target_risk_usd({"setupTag": "Z2", "riskMult": 1.35, "volComp": 0.975}, 100.0) == pytest.approx(17.0)
        assert ex_vol._target_risk_usd({"setupTag": "Z2", "riskMult": 1.35, "volComp": 1.25}, 100.0) == pytest.approx(14.0)

        tracker = z2_mod.LiqZ2DryTracker(
            store=store,
            mt5_mod=mt5_vol,
            max_atr_pct=0.025,
            vol_regime_sizing=True,
        )
        assert tracker.live_executor is not None
        assert tracker.live_executor.max_atr_pct == pytest.approx(0.025)
        assert tracker.live_executor.vol_regime_sizing is True

        blowoff_sig = {
            "sym": "BTC",
            "side": "short",
            "setupTag": "Z2",
            "tradeStatus": "RUNNING",
            "confirmBarAt": cb_fresh,
            "confirmedAt": now_i,
            "confirmClose": 100.0,
            "sl": 106.75,
            "tp2r": 76.38,
            "tpRMult": 3.5,
            "atr": 3.0,
            "atrPct": 0.030,
            "volComp": 1.20,
            "zScore": 3.2,
            "liquidationUsd": 25_000.0,
        }
        out = ex_vol.step(signals=[blowoff_sig], closed_bars_by_sym={}, now_ts=now_i + 5)
        assert out["spread_gate"]["max_atr_pct"] == pytest.approx(0.025)
        assert out["spread_gate"]["vol_regime_sizing"] is True
        assert any("VOL_BLOWOFF_VETO:BTCUSD" in str(a.get("status") or "") for a in out["recent_actions"])
        assert mt5_vol.sent == []
    finally:
        store.close()


def test_legend_z2_confluence_veto_boost_causality_and_fail_open():
    """Verify CoinGlass Legend opposing Trap veto, aligned Trap A+ boost, fail-open, and tracker integration."""
    from liquidation_terminal.server.inhouse_fp_signals import evaluate_legend_z2_confluence

    base_ts = 1_797_000_000
    fp_tick = 1.0
    candles = []
    buckets_opp = {}
    buckets_al = {}
    for i in range(32):
        ts = base_ts + i * 1800
        candles.append({
            "time": ts,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "qvol": 10000.0,
        })
        if i == 26:
            # Aligned short Trap bar (trapped longs): new 10-bar high 105 on positive delta
            buckets_al[ts] = {99.0: (10.0, 10.0), 101.0: (20.0, 10.0), 103.0: (40.0, 10.0), 105.0: (80.0, 10.0)}
            # Opposing short Trap bar (trapped shorts): new 10-bar low 95 on negative delta
            buckets_opp[ts] = {95.0: (10.0, 80.0), 97.0: (10.0, 40.0), 99.0: (10.0, 20.0), 101.0: (10.0, 10.0)}
        else:
            b_rows = {99.0: (20.0, 20.0), 100.0: (30.0, 30.0), 101.0: (20.0, 20.0)}
            buckets_al[ts] = b_rows
            buckets_opp[ts] = b_rows

    c_opp = [dict(c) for c in candles]
    c_opp[26].update({"open": 99.5, "high": 100.5, "low": 95.0, "close": 96.0})
    c_opp[28].update({"open": 97.0, "high": 101.5, "low": 96.5, "close": 101.0})  # closes >= high[26] -> Trapped shorts!
    # Append future adversarial trap bar 29 to prove strict causality at confirm_idx=28
    c_opp[29].update({"open": 101.0, "high": 108.0, "low": 94.0, "close": 94.5})
    r_opp = evaluate_legend_z2_confluence("BTC", c_opp, spike_idx=25, confirm_idx=28, side="short", fp_buckets=buckets_opp, fp_tick=fp_tick)
    assert r_opp["available"] is True
    assert r_opp["watch_trap_op"] is True
    assert r_opp["veto"] is True
    assert r_opp["status"] == "VETO_OPPOSING_TRAP"

    c_al = [dict(c) for c in candles]
    c_al[26].update({"open": 100.5, "high": 105.0, "low": 99.5, "close": 104.0})
    c_al[28].update({"open": 102.0, "high": 102.5, "low": 98.0, "close": 98.5})  # closes < low[26] -> Trapped longs!
    r_al = evaluate_legend_z2_confluence("BTC", c_al, spike_idx=25, confirm_idx=28, side="short", fp_buckets=buckets_al, fp_tick=fp_tick)
    assert r_al["available"] is True
    assert r_al["watch_trap_al"] is True
    assert r_al["veto"] is False
    assert r_al["boost_a_plus"] is True
    assert r_al["status"] == "BOOST_A_PLUS"

    # Fail-open when ladder data is absent or FX symbol
    assert evaluate_legend_z2_confluence("BTC", c_al, spike_idx=25, confirm_idx=28, side="short", fp_buckets={}, fp_tick=fp_tick)["veto"] is False
    assert evaluate_legend_z2_confluence("EURUSD", c_al, spike_idx=25, confirm_idx=28, side="short", fp_buckets=buckets_opp, fp_tick=fp_tick)["available"] is False

    # Wire check inside scan_candles_z2_state
    candles_z, trend_z, cutoff_z = _build_z2_candles_and_trend(liq_usd=20_000.0, spike_vwz=0.5, confirm_vwz=-0.4)
    res_vetoed = z2_mod.scan_candles_z2_state(
        "BTC", candles_z, trend_z, cutoff_z,
        narrative_bias="SHORT", allow_sqz=False, markov_bidir=False,
        legend_evaluator=lambda spk, cfm, sd: {"available": True, "veto": True, "boost_a_plus": False, "status": "VETO_OPPOSING_TRAP"},
    )
    assert res_vetoed["signals"] == []

    res_boost = z2_mod.scan_candles_z2_state(
        "BTC", candles_z, trend_z, cutoff_z,
        narrative_bias="SHORT", allow_sqz=False, markov_bidir=False,
        legend_evaluator=lambda spk, cfm, sd: {"available": True, "veto": False, "boost_a_plus": True, "aligned_badges": ["Trapped longs"], "status": "BOOST_A_PLUS"},
    )
    assert len(res_boost["signals"]) == 1
    sig_b = res_boost["signals"][0]
    assert sig_b["convictionTier"] == "A+"
    assert sig_b["riskMult"] >= 1.35
    assert sig_b["legendAligned"] is True
    assert sig_b["legendStatus"] == "BOOST_A_PLUS"


def test_quant_meta_scorer_causality_physics_boost_and_asset_isolation() -> None:
    """Verify causal VR4 Hurst/kurtosis parity, Crypto ML15+physScore boosting, and non-Crypto isolation."""
    import numpy as np
    import pandas as pd
    from liquidation_terminal.engine.quant_meta_scorer import (
        ML15_Q50_VAL,
        compute_causal_hurst_vr4_series,
        compute_causal_kurtosis_series,
        score_crypto_meta_and_physics,
    )

    candles_z, trend_z, cutoff_z = _build_z2_candles_and_trend(liq_usd=20_000.0, spike_vwz=0.5, confirm_vwz=-0.4)
    # 1. Exact parity against pandas rolling.kurt() and strict zero-lookahead under future mutation
    h_vals = compute_causal_hurst_vr4_series(candles_z, window=48)
    k_vals = compute_causal_kurtosis_series(candles_z, window=48, min_periods=24)
    closes = np.array([float(c["close"]) for c in candles_z], dtype=float)
    lr = np.log(closes / np.roll(closes, 1))
    lr[0] = 0.0
    pd_kurt = pd.Series(lr).rolling(48, min_periods=24).kurt().fillna(0.0).tolist()
    assert k_vals[107] == pytest.approx(pd_kurt[107], abs=1e-6)
    assert 0.05 <= h_vals[107] <= 0.95

    candles_mut = [dict(c) for c in candles_z]
    candles_mut[-1] = {**candles_mut[-1], "close": 55.0, "high": 120.0, "low": 40.0}
    idx_check = len(candles_z) - 2
    assert compute_causal_hurst_vr4_series(candles_mut, window=48)[idx_check] == pytest.approx(h_vals[idx_check])
    assert compute_causal_kurtosis_series(candles_mut, window=48, min_periods=24)[idx_check] == pytest.approx(k_vals[idx_check])

    # 2. Crypto strong physics + volComp compression/expansion -> A++ boost
    hi_sc = score_crypto_meta_and_physics(
        is_crypto=True,
        side="short",
        z_score=2.4,
        vol_z=2.1,
        bos_delay_bars=2.0,
        d_ema233_atr=6.0,
        atr_pct=0.011,
        atrp60=0.45,
        vol_comp=1.35,
        kurt48=2.2,
        hurst48=0.58,
        vwz=0.8,
        ema21_dist_atr=-0.6,
        ret24_atr=-1.5,
        fr_bps=0.35,
        top_ls=1.65,
    )
    assert hi_sc["physScore"] == 5
    assert hi_sc["hfAligned"] is True
    assert hi_sc["metaProb"] >= ML15_Q50_VAL
    assert hi_sc["boostAPlus"] is True
    assert hi_sc["metaTier"] == "A++"

    # 3. Asset-Class Isolation Invariant: Commodities/FX never receive Crypto ML weights
    iso_sc = score_crypto_meta_and_physics(
        is_crypto=False,
        side="short",
        z_score=2.4,
        vol_z=2.1,
        bos_delay_bars=2.0,
        d_ema233_atr=6.0,
        atr_pct=0.011,
        atrp60=0.45,
        vol_comp=1.35,
        kurt48=2.2,
        hurst48=0.58,
        vwz=0.8,
        ema21_dist_atr=-0.6,
        ret24_atr=-1.5,
        fr_bps=0.35,
        top_ls=1.65,
    )
    assert iso_sc["metaTier"] == "NA_NON_CRYPTO"
    assert iso_sc["metaProb"] is None
    assert iso_sc["boostAPlus"] is False

    # 4. Wire check inside scan_candles_z2_state emits Crypto meta telemetry cleanly and leaves XAU/EURUSD untouched
    res_btc = z2_mod.scan_candles_z2_state("BTC", candles_z, trend_z, cutoff_z, narrative_bias="SHORT", allow_sqz=False, markov_bidir=False)
    assert len(res_btc["signals"]) == 1
    assert isinstance(res_btc["signals"][0]["metaProb"], float)
    assert res_btc["signals"][0]["metaTier"] in ("A++", "HIGH", "PASS", "LOW_Q25")
    assert isinstance(res_btc["signals"][0]["physScore"], int)

    res_xau = z2_mod.scan_candles_z2_state("XAU", candles_z, trend_z, cutoff_z, narrative_bias="SHORT", allow_sqz=False, markov_bidir=False)
    assert len(res_xau["signals"]) == 1
    assert res_xau["signals"][0]["metaTier"] == "NA_NON_CRYPTO"
    assert res_xau["signals"][0]["metaProb"] is None

    # 5. SSRN 7298358 OI-Reload vs OI-Flush-Exhaustion Gate
    reload_sc = score_crypto_meta_and_physics(
        is_crypto=True, side="short", z_score=2.4, vol_z=2.1, bos_delay_bars=2.0,
        d_ema233_atr=6.0, atr_pct=0.011, atrp60=0.45, vol_comp=1.35, kurt48=2.2,
        hurst48=0.58, vwz=0.8, ema21_dist_atr=-0.6, ret24_atr=-1.5, fr_bps=0.35,
        top_ls=1.65, spk_oi_chg1b=0.45,
    )
    assert reload_sc["oiFlowState"] == "OI_RELOAD"
    assert reload_sc["oiFlushExhausted"] is False
    assert reload_sc["boostAPlus"] is True

    flush_sc = score_crypto_meta_and_physics(
        is_crypto=True, side="short", z_score=2.4, vol_z=2.1, bos_delay_bars=2.0,
        d_ema233_atr=6.0, atr_pct=0.011, atrp60=0.45, vol_comp=1.35, kurt48=2.2,
        hurst48=0.58, vwz=0.8, ema21_dist_atr=-0.6, ret24_atr=-1.5, fr_bps=0.35,
        top_ls=1.65, spk_oi_chg1b=-0.50,
    )
    assert flush_sc["oiFlowState"] == "OI_FLUSH_EXHAUSTED"
    assert flush_sc["oiFlushExhausted"] is True
    assert flush_sc["boostAPlus"] is False


def test_microstructure_recorder_persists_l2_mlofi_gex_and_signal_audit(tmp_path) -> None:
    from liquidation_terminal.engine.microstructure_recorder import MicrostructureRecorder, compute_mlofi_from_levels

    mlofi = compute_mlofi_from_levels([(100.0, 10.0), (99.5, 4.0)], [(100.5, 2.0), (101.0, 2.0)], depth=2)
    assert mlofi is not None and mlofi > 0.5

    db_file = tmp_path / "micro_test.db"
    rec = MicrostructureRecorder(db_file)
    try:
        rec.record_snapshot("BTCUSDT", 1_797_580_000, {
            "mid_px": 45600.0, "spread_bps": 1.2, "mlofi_l5": mlofi, "net_gex": -125_000_000.0, "gamma_flip": 46800.0
        })
        n_ins = rec.record_signal_decisions(
            [{"sym": "ETH", "side": "short", "setupTag": "Z2", "confirmBarAt": 1_797_578_200, "zScore": 3.84, "volZ": 2.2,
              "legendBadges": ["TRAPPED LONGS"], "legendAligned": True, "physScore": 4, "metaProb": 0.31, "oiFlowState": "OI_RELOAD"}],
            [{"sym": "ETH", "side": "short", "status": "PLACED"}],
            now_ts=1_797_580_005,
        )
        assert n_ins == 1
        snap = rec._conn.execute("SELECT sym, mlofi_l5, net_gex, gamma_flip FROM microstructure_snapshots WHERE sym='BTC'").fetchone()
        assert snap["mlofi_l5"] == pytest.approx(mlofi)
        assert snap["gamma_flip"] == pytest.approx(46800.0)
        sig_row = rec._conn.execute("SELECT sym, legend_trap, legend_aligned, decision, oi_flow_state FROM signal_audit_log WHERE sym='ETH'").fetchone()
        assert sig_row["legend_trap"] == 1
        assert sig_row["legend_aligned"] == 1
        assert sig_row["decision"] == "PLACED"
        assert sig_row["oi_flow_state"] == "OI_RELOAD"
    finally:
        rec.close()


def test_causal_hawkes_series_detects_flow_burst_and_exposes_ratio() -> None:
    from liquidation_terminal.engine.quant_meta_scorer import compute_causal_hawkes_series, score_crypto_meta_and_physics

    candles = [{"qvol": 100.0} for _ in range(30)]
    candles.extend([{"qvol": 420.0}, {"qvol": 480.0}, {"qvol": 520.0}])
    hk = compute_causal_hawkes_series(candles)
    assert len(hk) == len(candles)
    assert hk[-1] > 1.50
    sc = score_crypto_meta_and_physics(
        is_crypto=True, side="short", z_score=2.5, vol_z=2.0, bos_delay_bars=2.0,
        d_ema233_atr=5.0, atr_pct=0.011, atrp60=0.45, vol_comp=1.2, kurt48=2.0,
        hurst48=0.55, vwz=0.7, ema21_dist_atr=-0.5, ret24_atr=-1.2, fr_bps=0.3,
        top_ls=1.6, spk_oi_chg1b=0.10, hawkes_ratio=hk[-1],
    )
    assert sc["hawkesRatio"] == hk[-1]
    assert sc["hawkesBurst"] is True


def test_causal_vpin_rank_series_and_vpin_markov_gate() -> None:
    from liquidation_terminal.engine.quant_meta_scorer import (
        VPIN_RANK_MIN,
        compute_causal_vpin_rank_series,
        score_crypto_meta_and_physics,
    )

    candles = [
        {"o": 100.0, "h": 100.4, "l": 99.6, "c": 100.05 if i % 2 == 0 else 99.95, "qvol": 1000.0, "taker_buy_qvol": 500.0}
        for i in range(40)
    ]
    # Add sustained toxic one-sided selling burst
    candles.extend(
        {"o": 100.0, "h": 100.1, "l": 98.5, "c": 98.6, "qvol": 3000.0, "taker_buy_qvol": 300.0}
        for _ in range(14)
    )
    ranks = compute_causal_vpin_rank_series(candles, vpin_win=12, rank_win=96)
    assert len(ranks) == len(candles)
    assert ranks[-1] >= 0.85

    chop = score_crypto_meta_and_physics(
        is_crypto=True, side="short", z_score=2.4, vol_z=2.0, bos_delay_bars=1.0,
        d_ema233_atr=5.0, atr_pct=0.011, atrp60=0.45, vol_comp=1.1, kurt48=2.0,
        hurst48=0.55, vwz=0.5, ema21_dist_atr=-0.4, ret24_atr=-1.0, fr_bps=0.2,
        top_ls=1.5, vpin_rank=VPIN_RANK_MIN - 0.15, markov_aligned=False,
    )
    assert chop["vpinElevated"] is False
    assert chop["vpinMarkovOk"] is False

    mk_ok = score_crypto_meta_and_physics(
        is_crypto=True, side="short", z_score=2.4, vol_z=2.0, bos_delay_bars=1.0,
        d_ema233_atr=5.0, atr_pct=0.011, atrp60=0.45, vol_comp=1.1, kurt48=2.0,
        hurst48=0.55, vwz=0.5, ema21_dist_atr=-0.4, ret24_atr=-1.0, fr_bps=0.2,
        top_ls=1.5, vpin_rank=VPIN_RANK_MIN - 0.15, markov_aligned=True,
    )
    assert mk_ok["vpinMarkovOk"] is True


def test_executor_round2_vetoes_and_blended_risk_sizing(tmp_path: Path) -> None:
    mt5 = _FakeUpgradeMT5(px_by_sym={"BTCUSD": 45000.0, "ETHUSD": 1500.0, "SOLUSD": 100.0})
    now_ts = 1_797_580_000
    store = LiveTradeStore(tmp_path / "live_round2.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_ts)
        ex = Z2LiveExecutor(
            store,
            mt5_mod=mt5,
            min_trade_risk_usd=14.0,
            per_trade_risk_usd=20.0,
            vol_regime_sizing=True,
            block_oi_flush_exhausted=True,
            max_ema233_atr=30.0,
            crypto_vpin_markov_gate=True,
        )
        low_risk = ex._target_risk_usd({"setupTag": "Z2", "zScore": 2.4, "volComp": 1.15, "vpinRank": 0.25, "hawkesBurst": False, "markovAligned": False}, headroom=50.0)
        high_risk = ex._target_risk_usd({"setupTag": "Z2", "zScore": 2.4, "volComp": 0.80, "vpinRank": 0.85, "hawkesBurst": True, "markovAligned": True}, headroom=50.0)
        assert low_risk == pytest.approx(14.0)
        assert high_risk == pytest.approx(20.0)

        cb_fresh = now_ts - 60
        base_sig = {
            "sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb_fresh, "confirmedAt": now_ts, "confirmClose": 45000.0,
            "entry": 45000.0, "sl": 45600.0, "tp": 43800.0, "zScore": 3.0, "liquidationUsd": 25_000.0,
        }

        out_oi = ex.step(signals=[dict(base_sig, sym="BTC", oiFlushExhausted=True, spkOiChg1b=-0.45)], closed_bars_by_sym={}, now_ts=now_ts + 5)
        assert out_oi["spread_gate"]["block_oi_flush_exhausted"] is True
        assert out_oi["spread_gate"]["max_ema233_atr"] == pytest.approx(30.0)
        assert out_oi["spread_gate"]["crypto_vpin_markov_gate"] is True
        assert any("OI_FLUSH_EXHAUSTED_VETO(BTC)" in str(a.get("status") or "") for a in out_oi["recent_actions"])

        out_chase = ex.step(signals=[dict(base_sig, sym="ETH", dEma233Atr=34.5)], closed_bars_by_sym={}, now_ts=now_ts + 10)
        assert any("EMA233_CHASE_VETO(34.5A)" in str(a.get("status") or "") for a in out_chase["recent_actions"])

        out_vpin = ex.step(signals=[dict(base_sig, sym="SOL", vpinRank=0.18, markovAligned=False, vpinMarkovOk=False)], closed_bars_by_sym={}, now_ts=now_ts + 15)
        assert any("CRYPTO_VPIN_CHOP_VETO(SOL)" in str(a.get("status") or "") for a in out_vpin["recent_actions"])
        assert mt5.sent == []
    finally:
        store.close()




