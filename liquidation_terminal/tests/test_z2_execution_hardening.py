"""Regression tests for the execution-hardening audit: off-grid prices, pending-order
lifecycle, idempotent submission, cross-venue drift and stale narrative inputs."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import json

from liquidation_terminal.engine import liq_z2_tracker as z2_mod
from liquidation_terminal.engine.live_trade_store import LiveTradeStore
from liquidation_terminal.engine.mt5_gui_executor import _prices_match
from liquidation_terminal.engine.z2_live_executor import (
    ENGINE_MAGIC,
    Z2LiveExecutor,
    estimate_daily_adverse_swap_usd,
    idempotency_comment,
    signal_trade_key,
)
from scripts.ff_news_narrative_cron import _JPY_ALERT_TTL_SEC, evaluate_narrative_updates
from scripts.mt5_order_risk import validate_bracket

NOW = 1_797_440_400
CONFIRM_BAR = NOW - 1800


class FakeBroker:
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_PENDING = 5
    TRADE_ACTION_SLTP = 6
    TRADE_ACTION_REMOVE = 8
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TYPE_BUY_LIMIT = 2
    ORDER_TYPE_SELL_LIMIT = 3
    ORDER_TIME_GTC = 0
    ORDER_TIME_SPECIFIED = 2
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    TRADE_RETCODE_DONE = 10009
    TRADE_RETCODE_PLACED = 10008
    TIMEFRAME_M30 = 30

    def __init__(self, specs: dict[str, dict[str, float]], *, deal_mode: str = "ok") -> None:
        self.now = NOW + 10
        self.balance = 5000.0
        self.equity = 5000.0
        self.specs = specs
        self.deal_mode = deal_mode
        self.positions: list[Any] = []
        self.orders: list[Any] = []
        self.deals: list[Any] = []
        self.rates: dict[str, list[dict[str, float]]] = {}
        self.sent: list[dict[str, Any]] = []
        self._ticket = 700000

    def requests(self, action: int) -> list[dict[str, Any]]:
        return [r for r in self.sent if r.get("action") == action]

    def initialize(self, **kw: Any) -> bool:
        return True

    def last_error(self) -> tuple[int, str]:
        return (1, "OK")

    def terminal_info(self) -> Any:
        return SimpleNamespace(trade_allowed=True)

    def account_info(self) -> Any:
        return SimpleNamespace(login=12198074, currency="USD", balance=self.balance, equity=self.equity,
                               profit=round(self.equity - self.balance, 2),
                               margin_free=4000.0, margin_level=0.0, server="FundedNext-Server", company="FundedNext Ltd")

    def symbol_select(self, sym: str, enable: bool = True) -> bool:
        return sym in self.specs

    def symbol_info(self, sym: str) -> Any:
        spec = self.specs.get(sym)
        if spec is None:
            return None
        return SimpleNamespace(
            name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01,
            digits=int(spec["digits"]), point=10 ** (-int(spec["digits"])), trade_tick_size=spec["tick"],
            trade_stops_level=0, filling_mode=3, trade_contract_size=spec["cs"], expiration_mode=4,
        )

    def symbol_info_tick(self, sym: str) -> Any:
        spec = self.specs.get(sym)
        if spec is None:
            return None
        return SimpleNamespace(bid=spec["bid"], ask=spec["ask"], time=int(self.now), time_msc=int(self.now * 1000))

    def order_calc_profit(self, otype: int, sym: str, vol: float, op: float, cl: float) -> float:
        diff = (cl - op) if otype in (0, 2) else (op - cl)
        return round(diff * vol * self.specs[sym]["cs"], 4)

    def order_calc_margin(self, otype: int, sym: str, vol: float, op: float) -> float:
        return round(10.0 * vol, 2)

    def positions_get(self, **kw: Any) -> list[Any]:
        return list(self.positions)

    def orders_get(self, **kw: Any) -> list[Any]:
        return list(self.orders)

    def history_deals_get(self, *a: Any, **kw: Any) -> list[Any]:
        return list(self.deals)

    def copy_rates_from_pos(self, sym: str, tf: int, pos: int, count: int) -> Any:
        return self.rates.get(sym)

    def _open(self, req: dict[str, Any]) -> int:
        self._ticket += 1
        self.positions.append(SimpleNamespace(
            ticket=self._ticket, identifier=self._ticket, symbol=req["symbol"], type=req["type"], volume=req["volume"],
            price_open=req["price"], sl=req["sl"], tp=req["tp"], profit=0.0, swap=0.0, commission=0.0,
            magic=req["magic"], comment=req["comment"], time=int(self.now), time_msc=int(self.now * 1000),
        ))
        return self._ticket

    def order_send(self, req: dict[str, Any]) -> Any:
        self.sent.append(dict(req))
        action = req["action"]
        if action == self.TRADE_ACTION_REMOVE:
            self.orders = [o for o in self.orders if o.ticket != req["order"]]
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=req["order"])
        if action == self.TRADE_ACTION_SLTP:
            for pos in self.positions:
                if pos.ticket == req["position"]:
                    pos.sl, pos.tp = req["sl"], req["tp"]
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=req["position"])
        if action == self.TRADE_ACTION_PENDING:
            self._ticket += 1
            self.orders.append(SimpleNamespace(
                ticket=self._ticket, symbol=req["symbol"], type=req["type"], volume_current=req["volume"],
                price_open=req["price"], sl=req["sl"], tp=req["tp"], magic=req["magic"], comment=req["comment"],
            ))
            return SimpleNamespace(retcode=self.TRADE_RETCODE_PLACED, order=self._ticket, price=req["price"])
        if self.deal_mode == "lost_result":
            self._open(req)
            return None
        if self.deal_mode == "timeout":
            return SimpleNamespace(retcode=10012, order=0, deal=0, comment="timeout")
        ticket = self._open(req)
        return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=ticket, deal=ticket, price=req["price"], volume=req["volume"])


def _eur_specs(bid: float, ask: float) -> dict[str, dict[str, float]]:
    return {"EURUSD": {"bid": bid, "ask": ask, "digits": 5, "tick": 0.00001, "cs": 100000.0}}


def _eur_short_signal(z_score: float = 3.0) -> dict[str, Any]:
    return {
        "sym": "EURUSD", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
        "confirmBarAt": CONFIRM_BAR, "confirmedAt": NOW, "confirmClose": 1.10000, "sl": 1.10200,
        "tpRMult": 3.5, "atr": 0.00089, "zScore": z_score, "liquidationUsd": 5_000.0,
    }


def _live_rows(store: LiveTradeStore) -> list[dict[str, Any]]:
    return [r for r in store.get_trades(limit=50, mode="LIVE")]


def _statuses(out: dict[str, Any]) -> list[str]:
    return [str(a["status"]) for a in out["recent_actions"]]


@pytest.fixture
def store(tmp_path: Path):
    st = LiveTradeStore(tmp_path / "hardening.db")
    st.set_execution_enabled(True, actor="test", now_ts=NOW)
    yield st
    st.close()


def _place_drift_limit(store: LiveTradeStore) -> tuple[FakeBroker, Z2LiveExecutor, dict[str, Any], Any]:
    # Price ran 16 pips in the trade's favour after confirmation (0.8 x stop distance):
    # the engine rests a sell limit back at the confirm close instead of chasing.
    broker = FakeBroker(_eur_specs(1.09840, 1.09850))
    ex = Z2LiveExecutor(store, mt5_mod=broker, signal_max_age_sec=2700, limit_on_drift=True)
    sig = _eur_short_signal()
    out = ex.step(signals=[sig], closed_bars_by_sym={}, now_ts=NOW + 10)
    assert _statuses(out) == ["PENDING_PLACED"]
    assert len(broker.orders) == 1
    return broker, ex, sig, broker.orders[0]


def test_pending_limit_is_cancelled_once_its_signal_is_no_longer_live(store: LiveTradeStore) -> None:
    broker, ex, sig, order = _place_drift_limit(store)
    assert order.comment == idempotency_comment(signal_trade_key(sig))

    still_live = ex.step(signals=[sig], closed_bars_by_sym={}, now_ts=NOW + 40)
    assert still_live["pending_cancels"] == [] and len(broker.orders) == 1

    # The tracker dropped the signal (BOS window lost, 4H EMA233 gate or narrative flipped).
    out = ex.step(signals=[], closed_bars_by_sym={}, now_ts=NOW + 70)
    assert [c["reason"] for c in out["pending_cancels"]] == ["SIGNAL_INVALIDATED"]
    assert broker.requests(FakeBroker.TRADE_ACTION_REMOVE) == [{"action": 8, "order": order.ticket}]
    assert broker.orders == [] and out["pending_orders"] == []
    row = _live_rows(store)[0]
    assert row["status"] == "CANCELLED" and row["exit_reason"] == "PENDING_SIGNAL_INVALIDATED"


def test_pending_limit_does_not_outlive_kill_switch_or_signal_window(store: LiveTradeStore) -> None:
    broker, ex, sig, order = _place_drift_limit(store)
    store.set_execution_enabled(False, actor="test", now_ts=NOW + 20)
    out = ex.step(signals=[sig], closed_bars_by_sym={}, now_ts=NOW + 30)
    assert [c["reason"] for c in out["pending_cancels"]] == ["EXECUTION_DISABLED"]
    assert broker.orders == []


def test_pending_limit_local_expiry_backstops_broker_expiration(tmp_path: Path) -> None:
    st = LiveTradeStore(tmp_path / "expiry.db")
    try:
        st.set_execution_enabled(True, actor="test", now_ts=NOW)
        broker, ex, sig, order = _place_drift_limit(st)
        # The broker failed to expire the order; the signal object is still (wrongly) passed in.
        broker.now = NOW + 2800
        out = ex.step(signals=[sig], closed_bars_by_sym={}, now_ts=NOW + 2800)
        assert [c["reason"] for c in out["pending_cancels"]] == ["SIGNAL_WINDOW_EXPIRED"]
        assert broker.orders == []
    finally:
        st.close()


def test_filled_pending_order_keeps_the_ledger_stop_instead_of_the_cushioned_broker_stop(store: LiveTradeStore) -> None:
    broker, ex, sig, order = _place_drift_limit(store)
    ledger_stop = float(_live_rows(store)[0]["sl_price"])
    broker_stop = float(order.sl)
    assert broker_stop > ledger_stop  # catastrophic broker stop sits outside the logical stop

    broker.orders = []
    broker.specs["EURUSD"].update(bid=1.09990, ask=1.10000)
    broker.positions.append(SimpleNamespace(
        ticket=order.ticket, identifier=order.ticket, symbol="EURUSD", type=1, volume=order.volume_current,
        price_open=order.price_open, sl=order.sl, tp=order.tp, profit=0.0, swap=0.0, commission=0.0,
        magic=ENGINE_MAGIC, comment=order.comment, time=NOW + 60, time_msc=(NOW + 60) * 1000,
    ))
    out = ex.step(signals=[sig], closed_bars_by_sym={}, now_ts=NOW + 70)

    trail = store.get_kv("pos_trail", {})[str(order.ticket)]
    assert trail["logical_sl"] == pytest.approx(ledger_stop)
    assert trail["orig_logical_sl"] == pytest.approx(ledger_stop)
    assert out["open_positions"][0]["logical_sl"] == pytest.approx(ledger_stop)
    # Risk is measured to the ledger stop, and the broker stop was not pushed further out.
    assert out["open_positions"][0]["risk_usd"] == pytest.approx(float(_live_rows(store)[0]["risk_usd"]), abs=0.05)
    assert broker.positions[0].sl <= broker_stop + 1e-9
    assert _live_rows(store)[0]["status"] == "OPEN"


def test_lost_api_result_is_reconciled_by_token_and_never_resent(store: LiveTradeStore) -> None:
    broker = FakeBroker(_eur_specs(1.09990, 1.10000), deal_mode="lost_result")
    ex = Z2LiveExecutor(store, mt5_mod=broker)
    sig = _eur_short_signal()

    first = ex.step(signals=[sig], closed_bars_by_sym={}, now_ts=NOW + 10)
    assert _statuses(first) == ["API_SUBMISSION_UNCONFIRMED"]
    assert _live_rows(store) == []
    assert len(broker.positions) == 1 and broker.positions[0].comment == idempotency_comment(signal_trade_key(sig))

    second = ex.step(signals=[sig], closed_bars_by_sym={}, now_ts=NOW + 20)
    assert _statuses(second) == ["RECONCILED_SUBMISSION"]
    row = _live_rows(store)[0]
    assert row["status"] == "OPEN" and int(row["ticket"]) == broker.positions[0].ticket
    assert float(row["sl_price"]) == pytest.approx(1.10190, abs=2e-5)
    assert store.get_kv("z2_api_submit_intents", {}) == {}

    third = ex.step(signals=[sig], closed_bars_by_sym={}, now_ts=NOW + 30)
    assert third["recent_actions"] == []
    assert len(broker.requests(FakeBroker.TRADE_ACTION_DEAL)) == 1
    assert store.get_kv("pos_trail", {})[str(broker.positions[0].ticket)]["logical_sl"] == pytest.approx(float(row["sl_price"]))


def test_timed_out_api_request_is_quarantined_for_the_signal_window(store: LiveTradeStore) -> None:
    broker = FakeBroker(_eur_specs(1.09990, 1.10000), deal_mode="timeout")
    sig = _eur_short_signal()
    for offset in (10, 20):
        # A fresh executor each step: the quarantine must survive a process restart.
        out = Z2LiveExecutor(store, mt5_mod=broker).step(signals=[sig], closed_bars_by_sym={}, now_ts=NOW + offset)
        assert _statuses(out) == ["API_SUBMISSION_UNCONFIRMED"]
    assert len(broker.requests(FakeBroker.TRADE_ACTION_DEAL)) == 1
    assert _live_rows(store) == []


def test_token_already_in_deal_history_blocks_a_second_entry(store: LiveTradeStore) -> None:
    broker = FakeBroker(_eur_specs(1.09990, 1.10000))
    sig = _eur_short_signal()
    token = idempotency_comment(signal_trade_key(sig))
    # The entry was filled and stopped out while the ledger write was lost (crash after send).
    broker.deals = [
        SimpleNamespace(ticket=11, order=5, position_id=5, time=NOW + 2, time_msc=(NOW + 2) * 1000, type=1, entry=0,
                        symbol="EURUSD", volume=0.09, price=1.0999, profit=0.0, commission=0.0, swap=0.0, comment=token),
        SimpleNamespace(ticket=12, order=6, position_id=5, time=NOW + 5, time_msc=(NOW + 5) * 1000, type=0, entry=1,
                        symbol="EURUSD", volume=0.09, price=1.1019, profit=-18.0, commission=0.0, swap=0.0, comment="[sl 1.10190]"),
    ]
    out = Z2LiveExecutor(store, mt5_mod=broker).step(signals=[sig], closed_bars_by_sym={}, now_ts=NOW + 10)
    assert _statuses(out) == ["DUPLICATE_TOKEN_ON_BROKER"]
    assert broker.requests(FakeBroker.TRADE_ACTION_DEAL) == []


def _oil_setup(store: LiveTradeStore, broker_confirm_close: float | None) -> tuple[FakeBroker, dict[str, Any]]:
    # Feed (perp) confirm close 80.00; broker CFD trades ~2% higher and is now at 82.50.
    broker = FakeBroker({"USWTI.p": {"bid": 82.50, "ask": 82.52, "digits": 2, "tick": 0.01, "cs": 100.0}})
    if broker_confirm_close is not None:
        broker.rates["USWTI.p"] = [
            {"time": CONFIRM_BAR - 1800, "close": 81.50},
            {"time": CONFIRM_BAR, "close": broker_confirm_close},
            {"time": CONFIRM_BAR + 1800, "close": 82.50},
        ]
    sig = {
        "sym": "CL", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
        "confirmBarAt": CONFIRM_BAR, "confirmedAt": NOW, "confirmClose": 80.00, "sl": 81.00,
        "tpRMult": 3.5, "atr": 0.44, "zScore": 3.0, "liquidationUsd": 9_000.0,
    }
    out = Z2LiveExecutor(store, mt5_mod=broker).step(signals=[sig], closed_bars_by_sym={}, now_ts=NOW + 10)
    return broker, out


def test_minor_venue_basis_cannot_mask_post_confirmation_drift(store: LiveTradeStore) -> None:
    # Broker confirm close 81.60: of the 2.50 gap only 1.60 is basis, 0.90 is an adverse run
    # (> 0.75 x the 1.02 scaled stop distance).  live/feed used to absorb all of it as "basis".
    broker, out = _oil_setup(store, 81.60)
    assert _statuses(out) == ["ENTRY_DRIFT_VETO"]
    assert broker.requests(FakeBroker.TRADE_ACTION_DEAL) == []


def test_minor_venue_basis_without_broker_reference_fails_closed(store: LiveTradeStore) -> None:
    broker, out = _oil_setup(store, None)
    assert _statuses(out) == ["PROXY_DRIFT_UNKNOWN"]
    assert broker.sent == []


def test_minor_venue_basis_scales_stop_distance_from_broker_confirm_close(store: LiveTradeStore) -> None:
    broker, out = _oil_setup(store, 82.45)
    assert _statuses(out) == ["PLACED"]
    action = out["recent_actions"][0]
    # 1.00 feed stop distance x (82.45 / 80.00) = 1.0306 -> 82.50 + 1.03, on the 0.01 grid.
    assert action["logical_sl"] == pytest.approx(83.53, abs=0.011)


def test_trailed_logical_stop_stays_on_the_broker_tick_grid(store: LiveTradeStore) -> None:
    broker = FakeBroker({"TESTIDX": {"bid": 4980.00, "ask": 4980.50, "digits": 2, "tick": 0.25, "cs": 1.0}})
    broker.positions.append(SimpleNamespace(
        ticket=42, identifier=42, symbol="TESTIDX", type=1, volume=1.0, price_open=5000.00, sl=5013.00, tp=4964.00,
        profit=20.0, swap=0.0, commission=0.0, magic=ENGINE_MAGIC, comment="z2_bos_30m", time=NOW - 3600, time_msc=(NOW - 3600) * 1000,
    ))
    store.set_kv("pos_trail", {"42": {
        "orig_sl": 5010.25, "orig_logical_sl": 5010.25, "logical_sl": 5010.25, "server_sl": 5013.00, "trailing": True,
        "max_r": 0.0, "best_px": 5000.00, "closed_atr": 4.5, "last_trail_cts": NOW - 1800, "phase": "INITIAL",
        "proxy_scale": 1.0, "symbol": "TESTIDX", "sym": "TESTIDX",
    }})
    ex = Z2LiveExecutor(store, mt5_mod=broker)
    ex.step(signals=[], closed_bars_by_sym={"TESTIDX": {"bar_close_ts": NOW, "low": 4975.00, "high": 4990.00, "atr": 4.5}}, now_ts=NOW + 10)

    trail = store.get_kv("pos_trail", {})["42"]
    # +2.44R MFE locks +0.35R: 5000 - 0.35 x 10.25 = 4996.4125 -> tightened onto the 0.25 grid.
    assert trail["logical_sl"] == pytest.approx(4996.25)
    assert (trail["logical_sl"] / 0.25) == pytest.approx(round(trail["logical_sl"] / 0.25))
    for req in broker.requests(FakeBroker.TRADE_ACTION_SLTP):
        assert (req["sl"] / 0.25) == pytest.approx(round(req["sl"] / 0.25))


def _index_runner_setup(store: LiveTradeStore, **executor_kwargs: Any) -> tuple[FakeBroker, dict[str, Any]]:
    broker = FakeBroker({"TESTIDX": {"bid": 4980.00, "ask": 4980.50, "digits": 2, "tick": 0.25, "cs": 1.0}})
    broker.positions.append(SimpleNamespace(
        ticket=42, identifier=42, symbol="TESTIDX", type=1, volume=1.0, price_open=5000.00, sl=5013.00, tp=4964.00,
        profit=20.0, swap=0.0, commission=0.0, magic=ENGINE_MAGIC, comment="z2_bos_30m", time=NOW - 3600, time_msc=(NOW - 3600) * 1000,
    ))
    store.set_kv("pos_trail", {"42": {
        "orig_sl": 5010.25, "orig_logical_sl": 5010.25, "logical_sl": 5010.25, "server_sl": 5013.00, "trailing": True,
        "max_r": 0.0, "best_px": 5000.00, "closed_atr": 4.5, "last_trail_cts": NOW - 1800, "phase": "INITIAL",
        "proxy_scale": 1.0, "symbol": "TESTIDX", "sym": "TESTIDX",
    }})
    Z2LiveExecutor(store, mt5_mod=broker, **executor_kwargs).step(
        signals=[], closed_bars_by_sym={"TESTIDX": {"bar_close_ts": NOW, "low": 4975.00, "high": 4990.00, "atr": 4.5}}, now_ts=NOW + 10,
    )
    return broker, store.get_kv("pos_trail", {})["42"]


def test_hold_bracket_keeps_the_sized_stop_while_tracking_excursion(store: LiveTradeStore) -> None:
    broker, trail = _index_runner_setup(store, hold_bracket=True)
    assert trail["logical_sl"] == pytest.approx(5010.25)
    assert trail["max_r"] == pytest.approx(25.0 / 10.25, abs=1e-3)  # excursion telemetry still updates
    # The catastrophic broker stop may be re-synced to its cushion, never inside the logical stop.
    assert broker.positions[0].sl >= 5010.25
    assert trail["phase"] == "INITIAL"


def _fx_pair_broker() -> FakeBroker:
    broker = FakeBroker({
        "EURUSD": {"bid": 1.09990, "ask": 1.10000, "digits": 5, "tick": 0.00001, "cs": 100000.0},
        "GBPUSD": {"bid": 1.25050, "ask": 1.25060, "digits": 5, "tick": 0.00001, "cs": 100000.0},
    })
    broker.positions.append(SimpleNamespace(
        ticket=77, identifier=77, symbol="GBPUSD", type=1, volume=0.20, price_open=1.25000, sl=1.25200, tp=1.24300,
        profit=-10.0, swap=0.0, commission=0.0, magic=0, comment="", time=NOW - 7200, time_msc=(NOW - 7200) * 1000,
    ))
    return broker


@pytest.mark.parametrize(("corr_cap_rho", "expected"), [(0.7, "CORRELATION_CAP"), (0.0, "PLACED")])
def test_rolling_correlation_cap_blocks_stacking_the_same_exposure(store: LiveTradeStore, corr_cap_rho: float, expected: str) -> None:
    broker = _fx_pair_broker()
    eur, gbp, eur_px, gbp_px = [], [], 1.10, 1.25
    for k in range(90):
        step_ret = 0.0004 * (((k * 7) % 5) - 2)
        eur_px *= 1.0 + step_ret
        gbp_px *= 1.0 + 0.9 * step_ret  # same USD driver: the two shorts are one exposure
        bar_time = NOW - (91 - k) * 1800
        eur.append({"time": bar_time, "close": eur_px})
        gbp.append({"time": bar_time, "close": gbp_px})
    broker.rates = {"EURUSD": eur, "GBPUSD": gbp}
    ex = Z2LiveExecutor(store, mt5_mod=broker, corr_cap_rho=corr_cap_rho)
    out = ex.step(signals=[_eur_short_signal()], closed_bars_by_sym={}, now_ts=NOW + 10)
    assert _statuses(out)[0].startswith(expected)
    assert len(broker.requests(FakeBroker.TRADE_ACTION_DEAL)) == (0 if corr_cap_rho else 1)


def test_us_equity_beta_family_cap_blocks_index_short_on_top_of_a_manual_semi_short(store: LiveTradeStore) -> None:
    # Manual NVDA short (US_SEMI) is open; an index short (US_BROAD) is the same US equity beta.
    broker = FakeBroker({
        "NVDA": {"bid": 121.00, "ask": 121.02, "digits": 2, "tick": 0.01, "cs": 1.0},
        "US2000.p": {"bid": 2600.0, "ask": 2600.3, "digits": 1, "tick": 0.1, "cs": 1.0},
    })
    broker.positions.append(SimpleNamespace(
        ticket=91, identifier=91, symbol="NVDA", type=1, volume=5.0, price_open=121.35, sl=124.55, tp=113.02,
        profit=1.0, swap=0.0, commission=0.0, magic=0, comment="", time=NOW - 7200, time_msc=(NOW - 7200) * 1000,
    ))
    sig = {
        "sym": "US2000", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
        "confirmBarAt": CONFIRM_BAR, "confirmedAt": NOW, "confirmClose": 2600.0, "sl": 2612.0,
        "tpRMult": 3.5, "atr": 5.3, "zScore": 3.0, "liquidationUsd": 90_000.0,
    }
    capped = Z2LiveExecutor(store, mt5_mod=broker, max_book_risk_usd=50.0, factor_bucket_max_pos=1, factor_bucket_max_risk_usd=20.0)
    assert _statuses(capped.step(signals=[sig], closed_bars_by_sym={}, now_ts=NOW + 10)) == ["FACTOR_FAMILY_CAP(US_EQUITY_BETA)"]
    assert broker.requests(FakeBroker.TRADE_ACTION_DEAL) == []


@pytest.mark.parametrize(("equity", "expected"), [(4900.0, "PLACED"), (4890.0, "DAILY_RISK_BUDGET_EXHAUSTED")])
def test_entries_respect_the_worst_case_daily_loss_budget(store: LiveTradeStore, equity: float, expected: str) -> None:
    # $150 daily halt.  Open GBPUSD short can still lose $40 - $10 already marked = $30.
    # Equity 4900: 150 - 100 - 30 = $20 of room -> one capped trade.  Equity 4890: $10 -> none.
    broker = _fx_pair_broker()
    broker.equity = equity
    ex = Z2LiveExecutor(store, mt5_mod=broker, daily_loss_halt_usd=150.0)
    out = ex.step(signals=[_eur_short_signal(z_score=3.6)], closed_bars_by_sym={}, now_ts=NOW + 10)
    assert _statuses(out) == [expected]
    if expected == "PLACED":
        assert out["recent_actions"][0]["risk_usd"] <= 20.0 + 1e-6


@pytest.mark.parametrize("spread_inclusive", [False, True])
def test_short_risk_includes_the_spread_paid_at_the_stop(store: LiveTradeStore, spread_inclusive: bool) -> None:
    # 2-pip spread on a 20-pip stop.  A short is bought back at Ask, so reaching the chart stop
    # costs 22 pips, not 20.
    broker = FakeBroker(_eur_specs(1.10000, 1.10020))
    ex = Z2LiveExecutor(store, mt5_mod=broker, short_exit_spread_risk=spread_inclusive)
    out = ex.step(signals=[_eur_short_signal(z_score=3.6)], closed_bars_by_sym={}, now_ts=NOW + 10)
    action = out["recent_actions"][0]
    assert action["status"] == "PLACED"
    loss_at_stop = -broker.order_calc_profit(1, "EURUSD", action["lots"], 1.10000, action["logical_sl"] + 0.00020)
    if spread_inclusive:
        assert action["lots"] == pytest.approx(0.09)
        assert loss_at_stop <= 20.0 + 1e-6
        assert action["risk_usd"] == pytest.approx(loss_at_stop, abs=0.01)
    else:
        assert action["lots"] == pytest.approx(0.10)
        assert loss_at_stop == pytest.approx(22.0, abs=0.01)  # the understatement the flag removes


def test_validate_bracket_rejects_off_grid_prices() -> None:
    validate_bracket(100.00, 99.00, 103.50, True, 99.99, 100.00, tick_size=0.25)
    with pytest.raises(ValueError, match="Off-grid broker price \\(stop\\)"):
        validate_bracket(100.00, 99.13, 103.50, True, 99.99, 100.00, tick_size=0.25)
    with pytest.raises(ValueError, match="tick size"):
        validate_bracket(100.00, 99.00, 103.50, True, 99.99, 100.00, tick_size=0.0)


def test_gui_price_readback_is_exact_to_the_point() -> None:
    assert _prices_match("0.64215", 0.64215, 5)
    assert not _prices_match("0.64232", 0.64215, 5)  # 1.7 pips off used to pass a 1-pip tolerance
    assert _prices_match("26073.03", 26073.03, 2)
    assert not _prices_match("26073.21", 26073.03, 2)  # used to pass a 1e-5 relative tolerance
    assert not _prices_match("", 1.0, 5)


def test_fallback_kline_venue_cannot_arm_watches_or_signals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(z2_mod, "build_spike_feed_payload", lambda sym, tf="30m", window="14d": {
        "ok": True, "sym": sym, "klineFallback": True, "klineVenue": "bybit", "generatedAt": NOW,
        "candles": [{"time": NOW - 1800, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0}], "trendCandles": [],
    })
    res = z2_mod.scan_symbol_z2_state("BTC", NOW, apply_allowlist=False)
    assert res["dataUnavailable"] is True and res["filteredReason"] == "FEED_FALLBACK"
    assert res["signals"] == [] and res["watches"] == []


def _jpy_cfg(macro_state: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": 1, "mode": "NARRATIVE_JSON_Z2_BOS_ONLY", "skip_mixed": True, "allow_sqz": False,
        "macro_state": dict(macro_state),
        "assets": {
            "USDJPY": {"narrative": "MIXED", "tradeable": False, "enabled": True, "reason": "seed"},
            "BTC": {"narrative": "SHORT", "tradeable": True, "enabled": True, "reason": "seed"},
        },
    }


def _evaluate_jpy(macro_state: dict[str, Any], headlines: list[str]) -> dict[str, Any]:
    nxt, _changes = evaluate_narrative_updates(
        _jpy_cfg(macro_state), events=[], headlines=headlines,
        quotes={"dxy": 103.1, "us10y": 4.55, "vix": 18.2, "btc": 51200.0},
        now_iso="2026-12-18T04:00:00+00:00",
    )
    return nxt["macro_state"]


def test_jpy_intervention_alert_expires_instead_of_latching_forever() -> None:
    now_ts = 1_797_566_400  # 2026-12-18T04:00:00Z
    quiet = ["Fed holds rates steady as expected"]

    expired = _evaluate_jpy({"jpy_intervention_alert": True, "jpy_intervention_alert_until": now_ts - 60}, quiet)
    assert expired["jpy_intervention_alert"] is False and "jpy_intervention_alert_until" not in expired

    never_set = _evaluate_jpy({}, quiet)
    assert never_set["jpy_intervention_alert"] is False

    in_window = _evaluate_jpy({"jpy_intervention_alert": True, "jpy_intervention_alert_until": now_ts + 3600}, quiet)
    assert in_window["jpy_intervention_alert"] is True and in_window["jpy_intervention_alert_until"] == now_ts + 3600

    legacy = _evaluate_jpy({"jpy_intervention_alert": True}, quiet)
    assert legacy["jpy_intervention_alert"] is True and legacy["jpy_intervention_alert_until"] == now_ts + _JPY_ALERT_TTL_SEC

    refreshed = _evaluate_jpy({"jpy_intervention_alert": True, "jpy_intervention_alert_until": now_ts - 60},
                              ["Katayama: will not hesitate to act on excessive yen moves"])
    assert refreshed["jpy_intervention_alert"] is True and refreshed["jpy_intervention_alert_until"] == now_ts + _JPY_ALERT_TTL_SEC


def test_mt5_live_book_reconciles_opening_commissions_and_fresh_equity(store: LiveTradeStore) -> None:
    """Eliminates the $1.44 closed_pnl discrepancy: IN-deal commissions/fees and fresh equity match to the cent."""
    broker = FakeBroker(_eur_specs(1.10000, 1.10005))
    broker.balance = 4949.90
    broker.equity = 4940.35
    broker.deals = [
        SimpleNamespace(ticket=1, order=0, position_id=0, entry=0, type=4, price=0.0, profit=5000.0, commission=0.0, swap=0.0, fee=0.0, time=NOW - 5000, comment="Deposit"),
        SimpleNamespace(ticket=2, order=801, position_id=801, entry=0, type=1, price=1.10000, profit=0.0, commission=-0.63, swap=0.0, fee=-0.05, time=NOW - 1000, comment="z2_bos_30m"),
        SimpleNamespace(ticket=3, order=802, position_id=801, entry=1, type=0, price=1.10200, profit=-49.42, commission=0.0, swap=0.0, fee=0.0, time=NOW - 100, comment="[sl]"),
    ]
    store.record_trade_entry(
        trade_key="LIVE:EURUSD:30M:30M_DUAL_Z2_SQZ:Z2:short:1797438000",
        mode="LIVE", sym="EURUSD", mt5_symbol="EURUSD", tf="30M", setup_type="30M_DUAL_Z2_SQZ",
        side="short", lots=0.09, entry_price=1.10000, sl_price=1.10200, tp_price=1.09300,
        risk_usd=18.0, expected_r=3.5, opened_ts=NOW - 1000, ticket=801, position_id=801,
    )
    # Seed a stale previous snapshot to verify update_open_marks does NOT reuse stale equity
    store.set_kv("latest_snapshot", {"mt5_status": {"account_match": True, "equity": 4999.0, "balance": 4999.0}})

    ex = Z2LiveExecutor(store, mt5_mod=broker)
    out = ex.step(signals=[], closed_bars_by_sym={}, now_ts=NOW + 10)
    assert out["mt5_status"]["closed_pnl"] == pytest.approx(-50.10)
    book = store.get_kv("mt5_live_book", {})
    assert book["closed_pnl_usd"] == pytest.approx(-50.10)
    assert book["equity_usd"] == pytest.approx(4940.35)
    assert book["balance_usd"] == pytest.approx(4949.90)
    # Individual closed LIVE row also includes the opening deal's commission + fee
    row = _live_rows(store)[0]
    assert row["status"] == "CLOSED"
    assert row["realized_pnl_usd"] == pytest.approx(-50.10)


def test_gui_mfe_uses_executable_side_ask_for_short_and_bid_for_long(store: LiveTradeStore) -> None:
    """GUI MFE must use Ask for short cover and Bid for long liquidation — never credit the spread."""
    # Short entered at 100.00, SL at 102.00 (risk=2.00). Bid=98.00 (+1.0R phantom), Ask=99.00 (+0.5R executable).
    broker = FakeBroker({"TESTSH": {"bid": 98.00, "ask": 99.00, "digits": 2, "tick": 0.01, "cs": 1.0}})
    broker.positions.append(SimpleNamespace(
        ticket=501, identifier=501, symbol="TESTSH", type=1, volume=1.0, price_open=100.00, sl=102.00, tp=93.00,
        profit=1.0, swap=0.0, commission=0.0, magic=0, comment="z2_bos_30m", time=NOW - 100, time_msc=(NOW - 100) * 1000,
    ))
    store.set_kv("pos_trail", {"501": {
        "orig_sl": 102.00, "orig_logical_sl": 102.00, "logical_sl": 102.00, "server_sl": 102.00,
        "trailing": True, "max_r": 0.0, "best_px": 100.00, "closed_atr": 0.9, "last_trail_cts": NOW,
        "phase": "INITIAL", "proxy_scale": 1.0, "exec_method": "GUI_F9", "symbol": "TESTSH", "sym": "TESTSH",
    }})
    ex = Z2LiveExecutor(store, mt5_mod=broker)
    ex._track_gui_position_states(broker, {}, [{"ticket": 501, "symbol": "TESTSH", "sym": "TESTSH", "side": "short", "entry": 100.00, "sl": 102.00, "is_engine": True}], NOW + 10)
    trail = store.get_kv("pos_trail", {})["501"]
    assert trail["best_px"] == pytest.approx(99.00)
    assert trail["max_r"] == pytest.approx(0.5, abs=1e-4)


def test_total_cost_sl_ratio_gate_vetoes_tight_fx_stops_and_passes_normal_stops(store: LiveTradeStore) -> None:
    """Tight 10bp FX stop (spread 0.5bp + 2.0bp floor = 25% of SL) is vetoed at 0.18; 22bp stop (11.4%) passes."""
    # Tight stop: 1.10000 -> 1.10110 (10 bps SL), spread 0.00005 (0.45 bps) -> (0.45 + 2.0) / 10 = 0.245 > 0.18
    broker_tight = FakeBroker(_eur_specs(1.10000, 1.10005))
    sig_tight = {**_eur_short_signal(), "confirmClose": 1.10000, "sl": 1.10110}
    ex_tight = Z2LiveExecutor(store, mt5_mod=broker_tight, max_total_cost_sl_ratio=0.18)
    out_t = ex_tight.step(signals=[sig_tight], closed_bars_by_sym={}, now_ts=NOW + 10)
    assert _statuses(out_t)[0].startswith("TOTAL_COST_SL_RATIO_VETO:")
    assert broker_tight.requests(FakeBroker.TRADE_ACTION_DEAL) == []

    # Normal stop: 1.10000 -> 1.10240 (21.8 bps SL) -> (0.45 + 2.0) / 21.8 = 0.112 <= 0.18 -> PLACED
    broker_ok = FakeBroker(_eur_specs(1.10000, 1.10005))
    sig_ok = {**_eur_short_signal(), "confirmClose": 1.10000, "sl": 1.10240}
    ex_ok = Z2LiveExecutor(store, mt5_mod=broker_ok, max_total_cost_sl_ratio=0.18)
    out_ok = ex_ok.step(signals=[sig_ok], closed_bars_by_sym={}, now_ts=NOW + 10)
    assert _statuses(out_ok) == ["PLACED"]


def test_overnight_swap_cost_guard_blocks_yfi_class_rollover_traps(store: LiveTradeStore) -> None:
    """Blocks extreme adverse swap ($109.80/day on $20 risk) while passing normal swaps ($1.26/day)."""
    info_bad = SimpleNamespace(swap_mode=5, swap_short=-180.0, swap_long=-180.0, trade_contract_size=1.0, point=0.01)
    assert estimate_daily_adverse_swap_usd(info_bad, 0.61, False, 1292.0) == pytest.approx(109.80)
    info_btc = SimpleNamespace(swap_mode=1, swap_short=-4200.0, swap_long=-4200.0, trade_contract_size=1.0, point=0.01)
    assert estimate_daily_adverse_swap_usd(info_btc, 0.03, False, 45000.0) == pytest.approx(1.26)

    broker = FakeBroker({"YFIUSD.p": {"bid": 1292.0, "ask": 1292.5, "digits": 2, "tick": 0.01, "cs": 1.0}})
    orig_info = broker.symbol_info
    def _info_with_swap(sym: str) -> Any:
        inf = orig_info(sym)
        if inf is not None:
            inf.swap_mode = 5
            inf.swap_short = -180.0
            inf.swap_long = -180.0
        return inf
    broker.symbol_info = _info_with_swap  # type: ignore[assignment]
    sig = {
        "sym": "YFI", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
        "confirmBarAt": CONFIRM_BAR, "confirmedAt": NOW, "confirmClose": 1292.0, "sl": 1325.0,
        "tpRMult": 3.5, "atr": 14.6, "zScore": 3.0, "liquidationUsd": 5000.0,
    }
    ex = Z2LiveExecutor(store, mt5_mod=broker, max_daily_swap_risk_ratio=0.35)
    out = ex.step(signals=[sig], closed_bars_by_sym={}, now_ts=NOW + 10)
    assert _statuses(out)[0].startswith("SWAP_COST_VETO:")
    assert broker.requests(FakeBroker.TRADE_ACTION_DEAL) == []


def test_pit_entry_columns_and_post_fill_risk_recomputation(store: LiveTradeStore) -> None:
    """LIVE rows persist spike_at/z_score/liq_usd, recompute post-fill risk on slippage, and log PIT latency/spread."""
    broker = FakeBroker(_eur_specs(1.10000, 1.10005))
    orig_send = broker.order_send
    def _slip_send(req: dict[str, Any]) -> Any:
        r = orig_send(req)
        r.price = 1.09980  # 2 pips adverse slippage on short fill
        return r
    broker.order_send = _slip_send  # type: ignore[assignment]
    sig = {
        **_eur_short_signal(z_score=3.2),
        "spikeAt": CONFIRM_BAR - 3 * 1800, "liqSource": "legend", "bosDelayBars": 3.0, "frBps": 0.45,
    }
    ex = Z2LiveExecutor(store, mt5_mod=broker)
    out = ex.step(signals=[sig], closed_bars_by_sym={}, now_ts=NOW + 10)
    assert _statuses(out) == ["PLACED"]
    row = _live_rows(store)[0]
    assert row["spike_at"] == CONFIRM_BAR - 3 * 1800
    assert row["z_score"] == pytest.approx(3.2)
    assert row["liq_usd"] == pytest.approx(5000.0)
    assert row["fr_bps"] == pytest.approx(0.45)
    # Post-fill risk reflects 1.09980 -> 1.10200 (22 pips * lots) rather than quoted 20 pips
    expected_post_risk = round(abs(broker.order_calc_profit(1, "EURUSD", row["lots"], 1.09980, row["sl_price"])), 2)
    assert row["risk_usd"] == pytest.approx(expected_post_risk)
    logs = [l for l in store.get_dashboard_snapshot()["trading_logs"] if l["event_type"] == "ENTRY"]
    payload = json.loads(logs[0]["payload_json"])
    assert payload["liq_source"] == "legend"
    assert payload["bos_delay_bars"] == 3.0
    assert payload["submit_ts_ms"] > 0 and payload["ack_ts_ms"] >= payload["submit_ts_ms"]
    assert payload["bid_at_submit"] == pytest.approx(1.10000) and payload["ask_at_submit"] == pytest.approx(1.10005)
    assert payload["fill_slippage_bps"] > 0.0


def test_runtime_gui_fallback_reanchors_sl_to_exact_gui_stop(store: LiveTradeStore) -> None:
    """When API rejects with 10027 and falls back to F9 GUI, GUI receives exit_sl (not widened API catastrophic SL)."""
    broker = FakeBroker(_eur_specs(1.10000, 1.10010))
    def _reject_10027(req: dict[str, Any]) -> Any:
        return SimpleNamespace(retcode=10027, order=0, deal=0, comment="AutoTrading disabled")
    broker.order_send = _reject_10027  # type: ignore[assignment]
    gui_seen: list[dict[str, Any]] = []
    def _fake_gui(**kw: Any) -> Any:
        gui_seen.append(dict(kw))
        broker.positions.append(SimpleNamespace(
            ticket=901, identifier=901, symbol=kw["symbol"], type=1, volume=kw["lots"],
            price_open=1.10000, sl=kw["sl"], tp=kw["tp"], profit=0.0, swap=0.0, commission=0.0,
            magic=0, comment=kw["comment"], time=NOW + 10, time_msc=(NOW + 10) * 1000,
        ))
        return SimpleNamespace(retcode=10009, order=901, deal=901, position=901, price=1.10000, volume=kw["lots"], comment="GUI_F9")
    ex = Z2LiveExecutor(store, mt5_mod=broker, gui_fallback=True, gui_executor=_fake_gui, short_exit_spread_risk=True)
    out = ex.step(signals=[_eur_short_signal()], closed_bars_by_sym={}, now_ts=NOW + 10)
    assert _statuses(out) == ["PLACED"]
    assert len(gui_seen) == 1
    # Exact GUI stop = logical_sl (1.10200) + spread (0.00010) = 1.10210 — NOT cushioned API SL (~1.10225)
    assert gui_seen[0]["sl"] == pytest.approx(1.10210)


def test_blocked_asset_classes_veto_equity_and_commodity_while_admitting_fx(store: LiveTradeStore) -> None:
    broker = FakeBroker({
        **_eur_specs(1.10000, 1.10005),
        "NVDA": {"bid": 120.00, "ask": 120.05, "digits": 2, "tick": 0.01, "cs": 1.0, "vmin": 0.01, "vmax": 100.0, "vstep": 0.01},
        "GAUUSD.pi": {"bid": 2650.00, "ask": 2650.20, "digits": 2, "tick": 0.01, "cs": 100.0, "vmin": 0.01, "vmax": 100.0, "vstep": 0.01},
    })
    nvda_sig = {**_eur_short_signal(), "sym": "NVDA", "confirmClose": 120.00, "sl": 122.00}
    xau_sig = {**_eur_short_signal(), "sym": "XAU", "confirmClose": 2650.00, "sl": 2665.00}
    eur_sig = _eur_short_signal()
    ex = Z2LiveExecutor(store, mt5_mod=broker, blocked_asset_classes=("EQUITY", "COMMODITY"))
    out = ex.step(signals=[nvda_sig, xau_sig, eur_sig], closed_bars_by_sym={}, now_ts=NOW + 10)
    by_sym = {a["sym"]: a["status"] for a in out.get("recent_actions", [])}
    assert by_sym == {
        "NVDA": "BLOCKED_CLASS(EQUITY)",
        "XAU": "BLOCKED_CLASS(COMMODITY)",
        "EURUSD": "PLACED",
    }
    assert [r["symbol"] for r in broker.requests(FakeBroker.TRADE_ACTION_DEAL)] == ["EURUSD"]


def test_soft_cushion_trail_kwargs_tighten_to_minus_065r_at_150r_without_choking_tp(store: LiveTradeStore) -> None:
    broker, trail = _index_runner_setup(
        store,
        hold_bracket=False,
        trail_kwargs={"be_trigger_r": 1.50, "be_lock_r": -0.65, "runner_trigger_r": float("inf")},
    )
    # entry=5000, orig_sl=5010.25 (risk=10.25), bar low=4975 (+2.44R >= 1.50R):
    # -0.65R logical stop = 5000 + 0.65 * 10.25 = 5006.6625 -> floored onto 0.25 grid = 5006.50
    assert trail["logical_sl"] == pytest.approx(5006.50)
    assert trail["phase"] == "CUSHION_-0.65R"
    assert broker.positions[0].sl < 5013.00 and broker.positions[0].sl >= 5006.50


def test_corr_cluster_budget_admits_eth_with_btc_and_prioritizes_higher_z_without_3rd_stacking(store: LiveTradeStore) -> None:
    broker = FakeBroker({
        "BTCUSD": {"bid": 45590.0, "ask": 45600.0, "digits": 1, "tick": 0.1, "cs": 1.0, "vmin": 0.01, "vmax": 100.0, "vstep": 0.01},
        "ETHUSD": {"bid": 1474.0, "ask": 1474.5, "digits": 2, "tick": 0.01, "cs": 1.0, "vmin": 0.01, "vmax": 100.0, "vstep": 0.01},
        "SOLUSD": {"bid": 100.0, "ask": 100.05, "digits": 2, "tick": 0.01, "cs": 1.0, "vmin": 0.01, "vmax": 100.0, "vstep": 0.01},
    })
    btc, eth, sol, pb, pe, ps = [], [], [], 45000.0, 1500.0, 100.0
    for k in range(90):
        step_ret = 0.002 * (((k * 7) % 5) - 2)
        orth_eth = 0.0014 * (((k * 3) % 5) - 2)
        orth_sol = 0.0016 * (((k * 4) % 7) - 3)
        pb *= 1.0 + step_ret
        pe *= 1.0 + 0.85 * step_ret + orth_eth  # realistic ~0.82 corr to BTC (< 0.94 hard rho)
        ps *= 1.0 + 0.80 * step_ret + orth_sol
        bt = NOW - (91 - k) * 1800
        btc.append({"time": bt, "close": pb})
        eth.append({"time": bt, "close": pe})
        sol.append({"time": bt, "close": ps})
    broker.rates = {"BTCUSD": btc, "ETHUSD": eth, "SOLUSD": sol}

    sigs = [
        {"sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": CONFIRM_BAR, "confirmedAt": NOW,
         "confirmClose": 45600.0, "sl": 46350.0, "tpRMult": 3.5, "atr": 333.0, "zScore": 2.47, "liquidationUsd": 7_800_000.0,
         "crowdingAligned": True, "metaProb": 0.35},
        {"sym": "ETH", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": CONFIRM_BAR, "confirmedAt": NOW,
         "confirmClose": 1474.0, "sl": 1502.0, "tpRMult": 3.5, "atr": 12.4, "zScore": 3.84, "liquidationUsd": 17_300_000.0,
         "crowdingAligned": True, "metaProb": 0.22},
        {"sym": "SOL", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": CONFIRM_BAR, "confirmedAt": NOW,
         "confirmClose": 100.0, "sl": 102.5, "tpRMult": 3.5, "atr": 1.1, "zScore": 2.20, "liquidationUsd": 2_000_000.0},
    ]
    ex = Z2LiveExecutor(
        store, mt5_mod=broker, max_book_risk_usd=80.0, max_open_positions=0,
        min_trade_risk_usd=14.0, per_trade_risk_usd=20.0,
        factor_bucket_max_pos=2, factor_bucket_max_risk_usd=40.0,
        corr_cap_rho=0.45, corr_cluster_max_risk_usd=36.0, corr_hard_rho=0.94,
    )
    out = ex.step(signals=sigs, closed_bars_by_sym={}, now_ts=NOW + 10)
    by_sym = {a["sym"]: a["status"] for a in out.get("recent_actions", [])}
    assert by_sym["ETH"] == "PLACED"
    assert by_sym["BTC"] == "PLACED"
    assert by_sym["SOL"].startswith("CORRELATION_CAP") or by_sym["SOL"].startswith("FACTOR_BUCKET_CAP")
    sent = [r["symbol"] for r in broker.requests(FakeBroker.TRADE_ACTION_DEAL)]
    assert sent == ["ETHUSD", "BTCUSD"]


def test_corr_split_mode_splits_36_budget_across_3_correlated_legs(store: LiveTradeStore) -> None:
    broker = FakeBroker({
        "BTCUSD": {"bid": 45590.0, "ask": 45600.0, "digits": 1, "tick": 0.1, "cs": 1.0, "vmin": 0.01, "vmax": 100.0, "vstep": 0.01},
        "ETHUSD": {"bid": 1474.0, "ask": 1474.5, "digits": 2, "tick": 0.01, "cs": 1.0, "vmin": 0.01, "vmax": 100.0, "vstep": 0.01},
        "SOLUSD": {"bid": 100.0, "ask": 100.05, "digits": 2, "tick": 0.01, "cs": 1.0, "vmin": 0.01, "vmax": 100.0, "vstep": 0.01},
    })
    btc, eth, sol, pb, pe, ps = [], [], [], 45000.0, 1500.0, 100.0
    for k in range(90):
        step_ret = 0.002 * (((k * 7) % 5) - 2)
        orth_eth = 0.0014 * (((k * 3) % 5) - 2)
        orth_sol = 0.0016 * (((k * 4) % 7) - 3)
        pb *= 1.0 + step_ret
        pe *= 1.0 + 0.85 * step_ret + orth_eth
        ps *= 1.0 + 0.80 * step_ret + orth_sol
        bt = NOW - (91 - k) * 1800
        btc.append({"time": bt, "close": pb})
        eth.append({"time": bt, "close": pe})
        sol.append({"time": bt, "close": ps})
    broker.rates = {"BTCUSD": btc, "ETHUSD": eth, "SOLUSD": sol}

    sigs = [
        {"sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": CONFIRM_BAR, "confirmedAt": NOW,
         "confirmClose": 45600.0, "sl": 46350.0, "tpRMult": 3.5, "atr": 333.0, "zScore": 2.47, "liquidationUsd": 7_800_000.0,
         "crowdingAligned": True},
        {"sym": "ETH", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": CONFIRM_BAR, "confirmedAt": NOW,
         "confirmClose": 1474.0, "sl": 1502.0, "tpRMult": 3.5, "atr": 12.4, "zScore": 3.84, "liquidationUsd": 17_300_000.0,
         "crowdingAligned": True},
        {"sym": "SOL", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": CONFIRM_BAR, "confirmedAt": NOW,
         "confirmClose": 100.0, "sl": 102.5, "tpRMult": 3.5, "atr": 1.1, "zScore": 2.20, "liquidationUsd": 2_000_000.0},
    ]
    ex = Z2LiveExecutor(
        store, mt5_mod=broker, max_book_risk_usd=80.0, max_open_positions=0,
        min_trade_risk_usd=14.0, per_trade_risk_usd=20.0,
        factor_bucket_max_pos=3, factor_bucket_max_risk_usd=40.0,
        corr_cap_rho=0.45, corr_cluster_max_risk_usd=36.0, corr_hard_rho=0.94,
        corr_cluster_max_legs=3, corr_split_mode=True, corr_split_floor_usd=6.0,
    )
    out = ex.step(signals=sigs, closed_bars_by_sym={}, now_ts=NOW + 10)
    by_sym = {a["sym"]: a for a in out.get("recent_actions", [])}
    assert by_sym["ETH"]["status"] == "PLACED"
    assert by_sym["BTC"]["status"] == "PLACED"
    assert by_sym["SOL"]["status"] == "PLACED"
    assert round(float(by_sym["ETH"]["risk_usd"]) + float(by_sym["BTC"]["risk_usd"]), 2) <= 36.0
    assert round(float(by_sym["SOL"]["risk_usd"]) + float(by_sym["BTC"]["risk_usd"]), 2) <= 36.0
    assert round(sum(float(by_sym[s]["risk_usd"]) for s in ("ETH", "BTC", "SOL")), 2) <= 40.0


def test_adaptive_dd_throttle_scales_down_risk_during_drawdown(store: LiveTradeStore) -> None:
    broker = FakeBroker({
        "EURUSD": {"bid": 1.0999, "ask": 1.1000, "digits": 5, "tick": 0.00001, "cs": 100_000.0, "vmin": 0.01, "vmax": 100.0, "vstep": 0.01},
    })
    store.set_kv("breaker_state", {"armed": True, "dd_pct": 1.8, "daily_drop_usd": 90.0, "peak_eq": 5000.0, "day_start_eq": 5000.0})
    broker.equity = 4910.0
    ex = Z2LiveExecutor(
        store, mt5_mod=broker, max_book_risk_usd=80.0, max_open_positions=0,
        min_trade_risk_usd=14.0, per_trade_risk_usd=20.0,
        dd_limit_pct=3.5, daily_loss_halt_usd=150.0,
        dd_throttle_pct=1.5, dd_throttle_scale=0.65,
    )
    out = ex.step(signals=[_eur_short_signal(z_score=3.6)], closed_bars_by_sym={}, now_ts=NOW + 10)
    assert out["recent_actions"][0]["status"] == "PLACED"
    assert float(out["recent_actions"][0]["risk_usd"]) <= 13.0


