"""Unit tests for canonical terminal liq dump causality & isolated Delta Z2 executor."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from historical_data.paths import TERMINAL_DUMP_DIR, terminal_dump_path
from liquidation_terminal.engine import delta_z2_executor as dze
from liquidation_terminal.engine.z2_live_executor import compute_z2_runner_trail_sl
from liquidation_terminal.engine.z2_scores import score_z2_batch


def test_dump_btc_schema_and_causality() -> None:
    p = terminal_dump_path("BTC", "30M", TERMINAL_DUMP_DIR)
    if not p.exists():
        pytest.skip("BTC 30M dump not built yet")
    df = pd.read_parquet(p)
    req = {
        "date_utc", "time_utc", "timeframe", "candle_open_utc", "candle_close_utc",
        "ts", "open", "high", "low", "close", "qvol",
        "long_liq_usd", "short_liq_usd", "long_z", "short_z",
        "long_eligible", "short_eligible", "cg_long_liq_usd", "cg_short_liq_usd",
        "liq_source", "atr14", "atr_pct", "h4_ema233", "vwz",
    }
    assert req.issubset(set(df.columns))
    assert list(df.columns[:5]) == ["date_utc", "time_utc", "timeframe", "candle_open_utc", "candle_close_utc"]
    assert df.columns[-1] == "ts"
    assert (df["timeframe"] == "30M").all()
    assert (df["ts"].diff().dropna() > 0).all()
    assert int(df[["open", "high", "low", "close"]].isna().sum().sum()) == 0
    assert (df["long_liq_usd"] >= 0.0).all()
    assert (df["short_liq_usd"] >= 0.0).all()
    assert df["liq_source"].notna().all()

    # Zero-lookahead perturbation test on score_z2_batch: mutating bar t+1 cannot change bar t
    sub = df.iloc[500:860].copy().reset_index(drop=True)
    def _to_rows(frame: pd.DataFrame) -> list[dict[str, Any]]:
        return [
            {
                "time": int(r.ts),
                "qvol": float(r.qvol),
                "isClosed": True,
                "liqSource": "synth_of",
                "liqSourceKey": "synth_of",
                "synthLongLiqUsd": float(r.long_liq_usd),
                "synthShortLiqUsd": float(r.short_liq_usd),
            }
            for r in frame.itertuples(index=False)
        ]

    base = score_z2_batch(_to_rows(sub), bar_sec=1800, allow_forming=False)
    pert = sub.copy()
    pert.loc[320:, "long_liq_usd"] = 9.99e11
    pert.loc[320:, "short_liq_usd"] = 9.99e11
    after = score_z2_batch(_to_rows(pert), bar_sec=1800, allow_forming=False)
    for i in range(320):
        bl, al = base[i]["long"], after[i]["long"]
        bs, as_ = base[i]["short"], after[i]["short"]
        if bl is not None:
            assert abs(bl["z"] - al["z"]) < 1e-12
            assert bl["eligible"] == al["eligible"]
        if bs is not None:
            assert abs(bs["z"] - as_["z"]) < 1e-12
            assert bs["eligible"] == as_["eligible"]


def test_eth_excluded_by_default() -> None:
    assert "ETH" not in dze.active_universe(include_eth=False)
    assert "ETH" in dze.active_universe(include_eth=True)
    assert "BTC" in dze.active_universe(include_eth=False)


def test_portfolio_slot_2c_1m_cap() -> None:
    assert dze.check_portfolio_slot(set(), "BTCUSD")[0] is True
    assert dze.check_portfolio_slot({"BTCUSD", "SOLUSD"}, "XRPUSD") == (False, "CRYPTO_CAP(2/2)")
    assert dze.check_portfolio_slot({"BTCUSD", "SOLUSD"}, "XAUTUSD")[0] is True
    assert dze.check_portfolio_slot({"BTCUSD", "SOLUSD", "XAUTUSD"}, "SILVERUSD") == (False, "METAL_CAP(1/1)")
    assert dze.check_portfolio_slot({"BTCUSD"}, "BTCUSD") == (False, "SYMBOL_OCCUPIED")


def test_circuit_breakers_daily_and_dd() -> None:
    st = dze.default_state()
    assert dze.check_circuit_breakers(st, 3000.0)[0] is True
    ok, rsn = dze.check_circuit_breakers(st, 2905.0)
    assert not ok and "DAILY_HALT" in rsn
    ok2, rsn2 = dze.check_circuit_breakers(st, 2750.0)
    assert not ok2 and "DD_HALT" in rsn2


def test_min_notional_never_compresses_sl() -> None:
    prod = {"id": 99, "contract_value": 1.0, "tick_size": 0.1, "initial_margin": 5.0}
    sig = {"side": "short", "confirmClose": 100.0, "sl": 125.0, "atr": 11.1, "confirmedAt": 1700000000}
    plan, reason = dze.compute_order_plan(
        base_sym="AAVE", delta_sym="AAVEUSD", signal=sig, prod=prod,
        equity_usd=3000.0, free_margin_usd=2400.0, order_mode="maker",
        target_risk_usd=18.0, max_risk_usd=20.0,
    )
    assert plan is None
    assert reason.startswith("RISK_REJECT")


def test_maker_post_only_payload_and_brackets() -> None:
    prod = {"id": 27, "contract_value": 0.001, "tick_size": 0.5, "initial_margin": 5.0}
    sig = {"side": "short", "confirmClose": 90000.0, "sl": 91000.0, "atr": 444.4, "confirmedAt": 1700000000}
    plan, reason = dze.compute_order_plan(
        base_sym="BTC", delta_sym="BTCUSD", signal=sig, prod=prod,
        equity_usd=3000.0, free_margin_usd=2400.0, order_mode="maker",
        best_bid=89999.0, best_ask=90005.0, target_risk_usd=18.0, max_risk_usd=20.0,
    )
    assert reason == "OK" and plan is not None
    pay = plan["payload"]
    assert pay["order_type"] == "limit_order"
    assert pay["post_only"] is True
    assert pay["time_in_force"] == "gtc"
    assert float(pay["limit_price"]) == 90005.0
    assert pay["bracket_stop_trigger_method"] == "mark_price"
    assert plan["risk_usd"] <= 20.0
    assert float(pay["bracket_stop_loss_price"]) > float(pay["limit_price"])
    assert float(pay["bracket_take_profit_price"]) < float(pay["limit_price"])


class _MockClient:
    def __init__(self, *, ip_blocked: bool = False, exp_once: bool = False) -> None:
        self.ip_blocked = ip_blocked
        self.exp_once = exp_once
        self.calls: list[tuple[str, str]] = []
        self.time_offset = 0.0

    def request(self, method: str, path: str, query: str = "", body_obj: dict[str, Any] | None = None, retry: int = 1) -> dict[str, Any]:
        self.calls.append((method, path))
        if self.ip_blocked and path == "/v2/wallet/balances":
            return {"success": False, "status": 401, "error": json.dumps({"error": {"code": "ip_not_whitelisted_for_api_key", "context": {"client_ip": "1.2.3.4"}}})}
        if path == "/v2/wallet/balances":
            return {"success": True, "result": [{"asset_symbol": "USD", "balance": "3000.0", "available_balance": "2800.0"}]}
        if path == "/v2/positions/margined":
            return {"success": True, "result": []}
        if path == "/v2/orders" and method == "GET":
            return {"success": True, "result": []}
        return {"success": True, "result": {"id": 1}}

    def get_public(self, path: str) -> dict[str, Any]:
        if path == "/v2/products":
            return {"result": [{"id": 27, "symbol": "BTCUSD", "contract_value": "0.001", "tick_size": "0.5", "initial_margin": "5.0"}]}
        if path.startswith("/v2/tickers/"):
            return {"result": {"quotes": {"best_bid": "89999.0", "best_ask": "90001.0"}}}
        return {"result": {}}


def test_ip_block_halts_cycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alerts: list[str] = []
    d_mod = dze.load_delta_pa_helpers()
    monkeypatch.setattr(d_mod, "send_alert", lambda ev, *a, **kw: alerts.append(ev) or {})
    st = dze.default_state()
    res = dze.run_cycle(
        _MockClient(ip_blocked=True), {}, st,
        live_mode=False, state_path=tmp_path / "st.json",
        signal_provider=lambda s, t: None,
    )
    assert res["ok"] is False
    assert res["halt"] == "IP_BLOCKED:1.2.3.4"
    assert "DELTA_Z2_IP_BLOCK" in alerts


def test_step3_trailing_parity_and_monotonic(tmp_path: Path) -> None:
    # Parity check against compute_z2_runner_trail_sl
    exp_sl, exp_mr, exp_bp, exp_ph = compute_z2_runner_trail_sl(
        "short", 100.0, 110.0, 110.0, 100.0, 4.44, 65.0, max_r_seen=0.0, **dze.STEP3_PRO50_KWARGS
    )
    assert exp_ph == "RUNNER_+1.50R"
    assert exp_sl < 100.0

    st = dze.default_state()
    st["managed_trades"]["BTCUSD"] = {
        "side": "short", "entry_px": 100.0, "sl_orig": 110.0, "current_sl": 110.0,
        "tp_px": 50.0, "best_px": 100.0, "atr": 4.44, "max_r": 0.0, "phase": "INITIAL",
    }
    mc = _MockClient()
    live_pos = {"BTCUSD": {"mark_price": "79.0"}}  # +2.1R favorable move -> +0.35R lock (96.5)
    upds = dze.manage_z2_trailing_stops(mc, live_pos, [], {"BTCUSD": {"tick_size": 0.5}}, st, {}, live_mode=False)
    assert len(upds) == 1 and upds[0]["new_sl"] == 96.5
    # Adverse bounce must never widen SL back upward
    live_pos_adv = {"BTCUSD": {"mark_price": "92.0"}}
    upds2 = dze.manage_z2_trailing_stops(mc, live_pos_adv, [], {"BTCUSD": {"tick_size": 0.5}}, st, {}, live_mode=False)
    assert len(upds2) == 0 and st["managed_trades"]["BTCUSD"]["current_sl"] == 96.5


def test_delta_client_auto_resyncs_expired_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import urllib.error

    d_mod = dze.load_delta_pa_helpers()
    monkeypatch.setattr(d_mod.DeltaClient, "sync_time", lambda self: 0.0)
    cl = d_mod.DeltaClient("k", "s")
    attempts = {"n": 0}

    class _FakeResp:
        headers = {"Date": "Fri, 18 Dec 2026 17:00:00 GMT"}
        def read(self) -> bytes:
            return b'{"success": true, "result": []}'
        def __enter__(self) -> "_FakeResp":
            return self
        def __exit__(self, *args: Any) -> None:
            return None

    def _fake_open(req: Any, timeout: int = 12) -> Any:
        attempts["n"] += 1
        if attempts["n"] == 1:
            body = json.dumps({"error": {"code": "expired_signature", "context": {"server_time": 1797613200}}}).encode()
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(body))
        return _FakeResp()

    monkeypatch.setattr(d_mod.urllib.request, "urlopen", _fake_open)
    out = cl.request("GET", "/v2/wallet/balances")
    assert out["success"] is True and attempts["n"] == 2


def test_sl_safe_dynamic_leverage_and_low_im_floor() -> None:
    """SL-safe dynamic leverage raises 10x cap while keeping isolated liquidation strictly outside SL."""
    d_mod = dze.load_delta_pa_helpers()

    # ADA (im=1%, mm=0.5%) @ 2.5% SL -> 21x (liq_dist ~ 4.11% > 2.5%)
    lev_ada, im_ada = dze.compute_sl_safe_leverage({"initial_margin": 1.0, "maintenance_margin": 0.5}, 0.025)
    assert lev_ada == 21 and im_ada < 5.0
    assert (1.0 / lev_ada - 0.005) > 0.025

    # ZEC (im=5%, mm=2.5%) @ 2.5% SL -> 15x (20x would liquidate at 2.35% < 2.5% SL!)
    lev_zec, _ = dze.compute_sl_safe_leverage({"initial_margin": 5.0, "maintenance_margin": 2.5}, 0.025)
    assert lev_zec == 15 and (1.0 / lev_zec - 0.025) > 0.025

    # BTC (im=0.5%, mm=0.25%) @ 1.2% SL -> 40x (im=2.5%)
    lev_btc, im_btc = dze.compute_sl_safe_leverage({"initial_margin": 0.5, "maintenance_margin": 0.25}, 0.012)
    assert lev_btc == 40 and im_btc == 2.5

    # compute_safe_contracts respects <5% IM (2.5% / 40x) without clamping up to 5%
    cts_hi, rsn_hi = d_mod.compute_safe_contracts(
        equity_usd=33.30, free_margin_usd=0.80, entry_px=0.123, sl_dist=0.003,
        contract_value=1.0, initial_margin_pct=2.5, risk_pct=3.0, max_risk_usd=0.71,
        max_margin_usd=26.0, stress_bps=4.0, max_risk_pct=3.0,
    )
    assert cts_hi > 0 and rsn_hi == "ok"
