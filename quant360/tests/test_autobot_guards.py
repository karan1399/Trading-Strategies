"""Offline unit tests for quant360.autobot Delta Exchange India risk & guard logic."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from quant360.autobot import DeltaIndiaCLOBAdapter  # noqa: E402


def _make_adapter() -> DeltaIndiaCLOBAdapter:
    adapter = DeltaIndiaCLOBAdapter(base_url="https://api.india.delta.exchange")
    adapter.api_key = "test_key"
    adapter.api_secret = "test_secret"
    adapter._time_synced = True
    return adapter


def test_reconcile_non_universe40_order_uses_nested_contract_value(monkeypatch):
    """Resting XAUTUSD bracket order (0.001 contract_value) must not inflate risk by 1000x."""
    adapter = _make_adapter()

    def fake_signed(method: str, path: str, params=None, payload=None, _retry_on_skew=True):
        if path == "/v2/wallet/balances":
            return {"success": True, "result": [{"asset_symbol": "USD", "balance": "2.44", "available_balance": "1.60"}]}
        if path == "/v2/positions/margined":
            return {"success": True, "result": []}
        if path == "/v2/orders":
            return {
                "success": True,
                "result": [
                    {
                        "id": 1736007334,
                        "product_id": 99999,
                        "product_symbol": "XAUTUSD",
                        "state": "open",
                        "side": "sell",
                        "size": 19,
                        "unfilled_size": 19,
                        "limit_price": "3679.92",
                        "bracket_stop_loss_price": "3696.50",
                        "bracket_take_profit_price": "3640.14",
                        "reduce_only": False,
                        "post_only": True,
                        "product": {"contract_value": "0.001"},
                    }
                ],
            }
        if path == "/v2/fills":
            return {"success": True, "result": []}
        raise AssertionError(f"Unexpected path: {path}")

    monkeypatch.setattr(adapter, "_signed_request", fake_signed)
    state = adapter.reconcile_account(day_start_us=0)
    assert state["connected"] is True
    entry = state["resting_entry_orders"]["XAUT"]
    assert abs(entry["notional_usd"] - (19 * 0.001 * 3679.92)) < 1e-6
    assert abs(entry["bracket_risk_usd"] - (19 * 0.001 * (3696.50 - 3679.92))) < 1e-5


def test_reconcile_falls_back_to_all_products_cache_when_order_lacks_product_dict(monkeypatch):
    """If /v2/orders or /v2/positions/margined omits product.contract_value, use full /v2/products cache."""
    adapter = _make_adapter()

    class FakeResp:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._body = body
            self.headers = {"Date": "Wed, 02 Dec 2026 14:00:00 GMT", "Age": "0"}

        def json(self):
            return self._body

    def fake_get(url: str, params=None, timeout=10):
        if url.endswith("/v2/products"):
            return FakeResp(
                200,
                {
                    "success": True,
                    "result": [
                        {
                            "id": 99999,
                            "symbol": "XAUTUSD",
                            "contract_value": "0.001",
                            "tick_size": "0.01",
                        }
                    ],
                },
            )
        if url.endswith("/v2/tickers"):
            return FakeResp(200, {"success": True, "result": []})
        raise AssertionError(f"Unexpected GET {url}")

    monkeypatch.setattr(adapter.sess, "get", fake_get)
    adapter.fetch_universe_snapshot()
    assert adapter.all_products_by_delta_sym["XAUTUSD"]["contract_value"] == 0.001

    def fake_signed(method: str, path: str, params=None, payload=None, _retry_on_skew=True):
        if path == "/v2/wallet/balances":
            return {"success": True, "result": [{"asset_symbol": "USD", "balance": "2.44", "available_balance": "1.60"}]}
        if path == "/v2/positions/margined":
            return {
                "success": True,
                "result": [
                    {
                        "product_id": 99999,
                        "product_symbol": "XAUTUSD",
                        "size": -19,
                        "entry_price": "3679.92",
                        "mark_price": "3650.00",
                        "unrealized_pnl": "0.568",
                        "margin": "0.84",
                        "liquidation_price": "3715.00",
                    }
                ],
            }
        if path == "/v2/orders":
            return {
                "success": True,
                "result": [
                    {
                        "id": 1736007335,
                        "product_id": 99999,
                        "product_symbol": "PAXGUSD" if False else "XAUTUSD",
                        "state": "open",
                        "side": "sell",
                        "size": 10,
                        "unfilled_size": 10,
                        "limit_price": "3680.00",
                        "bracket_stop_loss_price": "3695.00",
                        "reduce_only": False,
                    }
                ],
            }
        if path == "/v2/fills":
            return {"success": True, "result": []}
        raise AssertionError(f"Unexpected path: {path}")

    monkeypatch.setattr(adapter, "_signed_request", fake_signed)
    state = adapter.reconcile_account(day_start_us=0)
    pos = state["positions"]["XAUT"]
    assert abs(pos["notional_usd"] - (19 * 0.001 * 3650.0)) < 1e-6
    entry = state["resting_entry_orders"]["XAUT"]
    assert abs(entry["bracket_risk_usd"] - (10 * 0.001 * 15.0)) < 1e-6


def test_fetch_bbo_quote_by_pid_and_resting_armed_limit_preserves_shelf(monkeypatch, tmp_path):
    """Armed sweep limit shelf must not be clamped to b_ask+2*tick, and pid lookup resolves symbol."""
    from quant360.autobot import Quant360SpotPerpAutoBot

    bot = Quant360SpotPerpAutoBot(data_dir=tmp_path, exec_venue="delta_india", clob_fixed_risk_usd=0.31)
    bot.delta_adapter.api_key = "k"
    bot.delta_adapter.api_secret = "s"
    bot.delta_adapter._time_synced = True
    bot.delta_adapter.all_products_by_delta_sym["XAUTUSD"] = {"product_id": 99999, "contract_value": 0.001, "tick_size": 0.01}

    class FakeResp:
        status_code = 200
        def json(self):
            return {"result": {"mark_price": "3650.00", "quotes": {"best_bid": "3649.80", "best_ask": "3650.20"}}}

    called_urls = []
    def fake_get(url: str, timeout=5):
        called_urls.append(url)
        return FakeResp()

    monkeypatch.setattr(bot.delta_adapter.sess, "get", fake_get)
    bid, ask, _ = bot.delta_adapter.fetch_bbo_quote(99999)
    assert called_urls[-1].endswith("/v2/tickers/XAUTUSD")
    assert bid == 3649.80 and ask == 3650.20

    sent_orders = []
    def fake_signed(method: str, path: str, params=None, payload=None, _retry_on_skew=True):
        if "leverage" in path:
            return {"success": True, "result": {"leverage": "10"}}
        if path == "/v2/orders" and method == "POST":
            sent_orders.append(payload)
            return {"success": True, "result": {"id": 55501, "state": "open"}}
        return {"success": True, "result": []}

    monkeypatch.setattr(bot.delta_adapter, "_signed_request", fake_signed)
    armed_sig = {
        "sym": "XAUT",
        "direction": "SHORT",
        "engine": "LIQ_SWEEP_FADE",
        "trigger_mode": "ARMED_SWEEP_BOS_LIMIT",
        "is_live_market_trigger": False,
        "confluence_score": 84.5,
        "trade_spec": {
            "entry_px": 3680.00,  # Resting sweep shelf $30 above current $3650.20 ask!
            "sl_px": 3695.00,
            "tp1_px": 3646.25,
            "risk_dist": 15.00,
            "delta_india": {
                "listed": True,
                "product_id": 99999,
                "delta_symbol": "XAUTUSD",
                "size_contracts": 20,
                "contract_value": 0.001,
                "tick_size": 0.01,
                "safe_isolated_leverage": 10,
            },
        },
    }
    ok = bot._dispatch_live_delta_india_order(armed_sig, available_balance_usd=20.0)
    assert ok is True
    assert len(sent_orders) == 1
    assert float(sent_orders[0]["limit_price"]) == 3680.00
    assert sent_orders[0]["post_only"] is True


def test_mt5_balance_deal_excluded_and_step5_armed_triggers_audit_and_isolation(monkeypatch, tmp_path):
    """MT5 withdrawal/balance deals must not trip -3R, MT5 CB is login-scoped & isolated from Delta, and Step 5 logs audit + feed."""
    import quant360.autobot as ab

    bot = ab.Quant360SpotPerpAutoBot(
        data_dir=tmp_path, exec_venue="delta_india", clob_fixed_risk_usd=0.31, stage_armed_limits=True
    )

    class FakeMT5:
        DEAL_TYPE_BUY = 0
        DEAL_TYPE_SELL = 1
        DEAL_TYPE_BALANCE = 2
        POSITION_TYPE_BUY = 0
        ORDER_TYPE_BUY = 0

        def __init__(self, login: int, deals: list):
            self._login = login
            self._deals = deals

        def initialize(self):
            return True

        def account_info(self):
            return SimpleNamespace(login=self._login, equity=2500.0, balance=2500.0, margin_free=2400.0, profit=0.0)

        def positions_get(self):
            return []

        def orders_get(self):
            return []

        def history_deals_get(self, d_from, d_to):
            return self._deals

    # Account #5126976 has a -$500 BALANCE withdrawal (type=2) + +$4 trade deal (type=0) -> must NOT trip -3.0R!
    fake_mt5_512 = FakeMT5(
        5126976,
        [
            SimpleNamespace(type=2, profit=-500.0, commission=0.0, swap=0.0, fee=0.0),
            SimpleNamespace(type=0, profit=4.0, commission=-0.2, swap=0.0, fee=0.0),
        ],
    )
    monkeypatch.setattr(ab, "HAS_LOCAL_MT5", True)
    monkeypatch.setattr(ab, "mt5", fake_mt5_512)
    monkeypatch.setattr(bot.delta_adapter, "fetch_universe_snapshot", lambda: {})
    monkeypatch.setattr(
        bot.delta_adapter,
        "reconcile_account",
        lambda day_start_us: {
            "connected": True,
            "equity_usd": 12.0,
            "available_balance_usd": 12.0,
            "order_margin_usd": 0.0,
            "position_margin_usd": 0.0,
            "floating_pnl_usd": 0.0,
            "daily_realized_usd": 0.0,
            "positions": {},
            "open_orders": [],
            "resting_entry_orders": {},
            "reduce_only_sl_oids": {},
        },
    )
    st_512 = bot.reconcile_live_portfolio_state()
    assert st_512["mt5_account"] == "5126976"
    assert st_512["mt5_circuit_breaker"]["tripped"] is False
    assert st_512["mt5_circuit_breaker"]["daily_pnl_usd"] > 3.0

    # Now trip MT5 #11808165 with real SELL trade loss (-$40 on $6.25 slot = -6.4R) -> #5126976 & DELTA_INDIA stay untripped!
    fake_mt5_118 = FakeMT5(
        11808165,
        [SimpleNamespace(type=1, profit=-40.0, commission=0.0, swap=0.0, fee=0.0)],
    )
    monkeypatch.setattr(ab, "mt5", fake_mt5_118)
    st_118 = bot.reconcile_live_portfolio_state()
    assert st_118["mt5_circuit_breaker"]["tripped"] is True
    assert st_118["circuit_breaker"]["tripped"] is False  # Active CLOB (DELTA_INDIA) completely unaffected!

    # Verify Step 5 execute_cycle writes quant360_armed_triggers.json and records audit rows instead of empty log
    fake_scan = {
        "generated_utc": "2026-11-30T12:00:00Z",
        "portfolio_guardrails": st_118,
        "auto_punch_market_now": [],
        "armed_sniper_limit_stop_queue": [
            {
                "sym": "BTC",
                "direction": "SHORT",
                "engine": "SWEEP_FADE",
                "trigger_mode": "ARMED_SWEEP_BOS_LIMIT",
                "is_live_market_trigger": False,
                "confluence_score": 85.0,
                "trade_spec": {
                    "entry_px": 92000.0,
                    "sl_px": 92900.0,
                    "tp1_px": 89900.0,
                    "tp2_px": 88500.0,
                    "tp3_px": 87000.0,
                    "tp1_eff_r_net": 2.31,
                    "p_mc_zeromean_pct": 64.0,
                    "tc09_pass": True,
                    "pit18_pass": True,
                    "slot_risk_usd": 0.31,
                    "mt5_symbol": "BTCUSD",
                    "mt5_slot_risk_usd": 6.25,
                    "mt5_lots": 0.01,
                    "mt5_sl_px": 92950.0,
                    "mt5_proposal_eligible": False,
                    "venue_route": "DELTA_INDIA_EXEC_MT5_REVIEW_ONLY (MT5_CB_TRIPPED)",
                    "delta_india": {
                        "delta_symbol": "BTCUSD",
                        "product_id": 139,
                        "size_contracts": 1,
                        "contract_value": 0.001,
                        "one_contract_stop_usd": 0.30,
                        "required_margin_usd": 2.50,
                    },
                },
            }
        ],
        "antigravity_mt5_proposals": [],
    }
    monkeypatch.setattr(bot, "scan_universe_360", lambda pstate: fake_scan)
    monkeypatch.setattr(bot, "reconcile_and_trail_open_positions", lambda pstate, live_orders=False: [])
    bot.execute_cycle(live_orders=False)
    assert bot.armed_triggers_path.exists()
    feed = json.loads(bot.armed_triggers_path.read_text(encoding="utf-8"))
    assert feed["count"] == 1
    assert feed["setups"][0]["delta_symbol"] == "BTCUSD"

    import sqlite3
    with sqlite3.connect(bot.db_path) as conn:
        rows = conn.execute("SELECT sym, action FROM execution_audit_log").fetchall()
    assert any(r[0] == "BTC" and "STAGE_" in r[1] for r in rows)

