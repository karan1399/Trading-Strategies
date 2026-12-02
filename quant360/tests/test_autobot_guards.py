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
