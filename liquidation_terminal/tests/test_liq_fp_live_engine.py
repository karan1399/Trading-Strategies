"""TDD & Integration Tests for Closed-Candle Causal 4H Liq+FP Live Engine & :3057 Parity."""
from __future__ import annotations

import json
import math
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _make_bars(n: int = 300, base_ts: int = 1_790_000_000, step_s: int = 14400, start_px: float = 1700.0):
    bars = []
    px = start_px
    for i in range(n):
        ts = base_ts + i * step_s
        # Downtrend with gentle oscillation so EMA233 is cleanly above spot by bar 250
        drift = -1.2 if i < 250 else (-0.4 + 6.0 * math.sin(i * 0.35))
        o = px
        c = max(10.0, o + drift)
        h = max(o, c) + abs(o) * 0.008
        l = min(o, c) - abs(o) * 0.006
        bars.append({
            "ts": ts,
            "close_ts": ts + step_s,
            "time": ts,
            "o": o, "h": h, "l": l, "c": c,
            "open": o, "high": h, "low": l, "close": c,
            "qvol": 5_000_000.0 + (i % 7) * 500_000.0,
        })
        px = c
    return bars


def test_forming_candle_never_triggers_signal_or_order():
    from liquidation_terminal.engine.liq_fp_live_engine import evaluate_closed_4h_setup, strip_forming_bars

    bars = _make_bars(270)
    now_ts = bars[-2]["close_ts"] + 600  # bar[-1] is STILL forming!
    closed_only = strip_forming_bars(bars, now_ts=now_ts, tf_sec=14400)
    assert len(closed_only) == 269
    assert closed_only[-1]["ts"] == bars[-2]["ts"]

    # Inject an extreme fake spike into the forming bar[-1]; closed evaluation MUST ignore it
    bars_spiked = [dict(b) for b in bars]
    bars_spiked[-1]["h"] = 99999.0
    bars_spiked[-1]["c"] = 99999.0

    oi_vals = [1_000_000.0 + i * 1000.0 for i in range(len(bars))]
    res_clean = evaluate_closed_4h_setup("ETHUSDT", bars[:-1], oi_vals[:-1], now_ts=now_ts, sp_bps=17.9)
    res_spiked = evaluate_closed_4h_setup("ETHUSDT", bars_spiked, oi_vals, now_ts=now_ts, sp_bps=17.9)
    assert res_clean == res_spiked


def test_causal_walls_prefix_truncation_zero_lookahead():
    from liquidation_terminal.engine.liq_fp_live_engine import compute_causal_walls_4h

    bars = _make_bars(320)
    oi_vals = [2_000_000.0 + (i % 15) * 50_000.0 for i in range(320)]

    # Inject huge future shock after bar 260
    bars_fut = [dict(b) for b in bars]
    oi_fut = list(oi_vals)
    for k in range(260, 320):
        bars_fut[k]["h"] *= 3.5
        bars_fut[k]["qvol"] *= 50.0
        oi_fut[k] *= 10.0

    sw_prefix, snap_prefix = compute_causal_walls_4h(bars[:260], oi_vals[:260])
    sw_full, snap_full = compute_causal_walls_4h(bars_fut, oi_fut)

    for idx in range(235, 260):
        assert snap_prefix[idx] == snap_full[idx]
        assert sw_prefix.get(idx, []) == sw_full.get(idx, [])


def test_fp_signals_causal_confirm_ts_and_closed_flag(monkeypatch):
    import liquidation_terminal.server.inhouse_fp_signals as fp_mod

    bars = _make_bars(80, step_s=900, start_px=100.0)
    # Provide real footprint buckets for every bar so fin/abs/exh/div/sdiv triggers deterministically
    fake_buckets = {}
    for idx, b in enumerate(bars):
        lo = round(b["l"], 2)
        mid = round((b["h"] + b["l"]) / 2.0, 2)
        hi = round(b["h"], 2)
        # Create alternating top/bottom 0-prints & heavy absorption imbalances
        if idx % 3 == 0:
            fake_buckets[b["ts"]] = {lo: [200.0, 0.0], mid: [400.0, 300.0], hi: [50.0, 900.0]}
        else:
            fake_buckets[b["ts"]] = {lo: [0.0, 250.0], mid: [300.0, 450.0], hi: [850.0, 20.0]}

    monkeypatch.setattr(fp_mod, "_load_parquet_fp_buckets", lambda bsym, bar_sec, t_min, t_max, fp_tick: (fake_buckets, "mock"))
    res = fp_mod.compute_signals_and_study("SYNTHUSDT", bars, 15, [])
    assert res["ok"] is True
    sigs = res.get("signals", [])
    assert len(sigs) >= 3
    last_bar_ts = bars[-1]["ts"]
    for sg in sigs:
        assert sg.get("isClosed") is True
        assert int(sg["ts"]) < last_bar_ts  # Forming last bar (n-1) excluded
        ct = int(sg.get("causalConfirmTs", 0))
        if sg.get("t") == "sdiv":
            assert ct == int(sg["ts"]) + 3 * 900
        elif sg.get("t") == "trap":
            assert ct >= int(sg["ts"]) + 900
        else:
            assert ct == int(sg["ts"])


class FakeMT5:
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TYPE_BUY_LIMIT = 2
    ORDER_TYPE_SELL_LIMIT = 3
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_PENDING = 5
    TRADE_ACTION_SLTP = 6
    TRADE_ACTION_REMOVE = 8
    ORDER_TIME_GTC = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_RETURN = 2
    TRADE_RETCODE_DONE = 10009
    TRADE_RETCODE_PLACED = 10008

    def __init__(self, equity=2465.85, pos_list=None, ord_list=None, trade_allowed=True, sp_frac=0.0018, vmin=0.01):
        self.equity = equity
        self._pos = pos_list or []
        self._ords = ord_list or []
        self._trade_allowed = trade_allowed
        self.sp_frac = sp_frac
        self.vmin = vmin
        self.bid_override = {}
        self.sent_requests = []
        self._next_ticket = 900001

    def initialize(self, **kw):
        return True

    def shutdown(self):
        return None

    def terminal_info(self):
        return SimpleNamespace(trade_allowed=self._trade_allowed)

    def account_info(self):
        return SimpleNamespace(login=5126976, currency="USD", balance=self.equity, equity=self.equity, margin_free=self.equity)

    def positions_get(self, **kw):
        return list(self._pos)

    def orders_get(self, **kw):
        return list(self._ords)

    def symbol_select(self, sym, flag):
        return True

    def symbol_info(self, sym):
        digits = 2 if "BTC" in sym or "ETH" in sym else 3
        point = 10 ** (-digits)
        bid = self.bid_override.get(sym, 58890.0 if "BTC" in sym else (1626.0 if "ETH" in sym else 69.9))
        tval = 0.01 if ("BTC" in sym or "ETH" in sym) else 1.0
        tsz = 0.01
        return SimpleNamespace(
            name=sym, visible=True, trade_mode=4, digits=digits, point=point,
            volume_min=self.vmin, volume_max=100.0, volume_step=self.vmin,
            trade_tick_value=tval, trade_tick_size=tsz, trade_stops_level=0,
            bid=bid, ask=round(bid * (1.0 + self.sp_frac), digits),
        )

    def symbol_info_tick(self, sym):
        si = self.symbol_info(sym)
        return SimpleNamespace(bid=si.bid, ask=si.ask)

    def order_calc_profit(self, side, sym, vol, price_open, price_close):
        si = self.symbol_info(sym)
        unit = si.trade_tick_value / si.trade_tick_size
        diff = (price_close - price_open) if side == self.ORDER_TYPE_BUY else (price_open - price_close)
        return float(diff * float(vol) * unit)

    def order_send(self, req):
        self.sent_requests.append(dict(req))
        if req["action"] == self.TRADE_ACTION_REMOVE:
            self._ords = [o for o in self._ords if o.ticket != req["order"]]
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=req["order"], comment="removed")
        if req["action"] == self.TRADE_ACTION_SLTP:
            for p in self._pos:
                if p.ticket == req["position"]:
                    p.sl = float(req["sl"])
                    p.tp = float(req["tp"])
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=req["position"], comment="sltp_updated")
        tk = self._next_ticket
        self._next_ticket += 1
        if req["action"] == self.TRADE_ACTION_PENDING:
            self._ords.append(SimpleNamespace(
                ticket=tk, symbol=req["symbol"], type=req["type"],
                volume_initial=req["volume"], volume_current=req["volume"],
                price_open=req["price"], sl=req["sl"], tp=req["tp"],
                magic=req["magic"], comment=req["comment"], time_setup=1_795_900_000,
            ))
        return SimpleNamespace(retcode=self.TRADE_RETCODE_PLACED, order=tk, deal=0, price=req["price"], comment="placed")


def test_book_risk_cap_and_no_stop_compression(tmp_path):
    from liquidation_terminal.engine.liq_fp_live_engine import LiqFpLiveEngine

    # Existing open + pending risk = $72.30 vs 1% of $2,465.85 ($24.66) -> MUST block new punches!
    sol_pos = SimpleNamespace(ticket=20622356, symbol="SOLUSD.p", type=1, volume=0.5, price_open=69.67, sl=70.73, tp=64.86, magic=0, comment="")
    fake_mt5 = FakeMT5(equity=2465.85, pos_list=[sol_pos], trade_allowed=True, sp_frac=0.0018)

    eng = LiqFpLiveEngine(mt5_mod=fake_mt5, state_path=tmp_path / "state.json", live=True)
    setup = {
        "sym": "ETHUSDT", "mt5_symbol": "ETHUSD.pi", "side": "short",
        "entry": 1700.0, "sl_pct": 0.054, "sl": 1791.8, "tp": 1516.4,
        "bar_ts": 1_795_900_000, "norm": 0.72, "ema233": 1725.0,
    }
    ok, reason = eng.execute_setup(setup, dry=False, now_ts=1_795_914_400)
    assert ok is False
    assert "BOOK_RISK_CAP" in reason
    assert len(fake_mt5.sent_requests) == 0


def test_minimal_lot_sizing_and_pit18_spread_veto(tmp_path):
    from liquidation_terminal.engine.liq_fp_live_engine import LiqFpLiveEngine

    # Clean empty book -> minimal lot 0.01 ETHUSD.pi MUST place SELL_LIMIT cleanly!
    fake_mt5 = FakeMT5(equity=2465.85, pos_list=[], ord_list=[], trade_allowed=True, sp_frac=0.0018)
    eng = LiqFpLiveEngine(mt5_mod=fake_mt5, state_path=tmp_path / "state.json", live=True)

    setup_ok = {
        "sym": "ETHUSDT", "mt5_symbol": "ETHUSD.pi", "side": "short",
        "entry": 1680.0, "sl_pct": 0.054, "sl": 1770.72, "tp": 1498.56,
        "bar_ts": 1_795_900_000, "norm": 0.75, "ema233": 1720.0,
    }
    ok, reason = eng.execute_setup(setup_ok, dry=False, now_ts=1_795_914_400)
    assert ok is True, reason
    assert len(fake_mt5.sent_requests) == 1
    req = fake_mt5.sent_requests[0]
    assert req["volume"] == 0.01
    assert req["magic"] == 42010
    assert req["comment"] == "liq_4h_closed"
    assert req["type"] == FakeMT5.ORDER_TYPE_SELL_LIMIT

    # Wide spread (>20% SL) MUST trigger PIT-18 veto without touching MT5!
    fake_wide = FakeMT5(equity=2465.85, pos_list=[], ord_list=[], trade_allowed=True, sp_frac=0.015)
    eng_wide = LiqFpLiveEngine(mt5_mod=fake_wide, state_path=tmp_path / "state_w.json", live=True)
    ok_w, reason_w = eng_wide.execute_setup(setup_ok, dry=False, now_ts=1_795_914_400)
    assert ok_w is False
    assert "PIT-18" in reason_w or "SPREAD" in reason_w
    assert len(fake_wide.sent_requests) == 0


def test_stale_limit_cancelled_on_ema_flip_or_ttl(tmp_path):
    from liquidation_terminal.engine.liq_fp_live_engine import LiqFpLiveEngine

    stale_ord = SimpleNamespace(
        ticket=900055, symbol="ETHUSD.pi", type=FakeMT5.ORDER_TYPE_SELL_LIMIT,
        volume_initial=0.01, volume_current=0.01, price_open=1680.0,
        sl=1770.72, tp=1498.56, magic=42010, comment="liq_4h_closed",
        time_setup=1_795_000_000,
    )
    fake_mt5 = FakeMT5(equity=2465.85, ord_list=[stale_ord], trade_allowed=True)
    eng = LiqFpLiveEngine(mt5_mod=fake_mt5, state_path=tmp_path / "state.json", live=True)

    # Latest closed 4H bar flipped BULLISH (close > ema233) against SELL_LIMIT -> MUST remove!
    cancelled = eng.prune_stale_orders(
        closed_regimes={"ETHUSD.pi": "long"},
        now_ts=1_795_020_000,
    )
    assert cancelled == 1
    assert fake_mt5.sent_requests[0]["action"] == FakeMT5.TRADE_ACTION_REMOVE
    assert len(fake_mt5.orders_get()) == 0


def test_end_to_end_replay_simulation_and_state_json(tmp_path):
    from liquidation_terminal.engine.liq_fp_live_engine import simulate_replay

    state_file = tmp_path / "liq_fp_live_state.json"
    summary = simulate_replay(
        symbols=["BTCUSDT", "ETHUSDT", "SOLUSDT"],
        days=90,
        state_path=state_file,
    )
    assert summary["ok"] is True
    assert summary["bars_processed"] >= 200
    assert state_file.exists()
    data = json.loads(state_file.read_text(encoding="utf-8"))
    for key in ("updated_at", "mode", "book_risk_usd", "equity_usd", "active_setups", "closed_signals", "replay_stats"):
        assert key in data
    assert data["replay_stats"]["trades"] >= 1


def test_live_server_3057_exposes_live_engine_endpoint():
    from liquidation_terminal.server.inhouse_liq_server import build_live_engine_payload

    payload = build_live_engine_payload()
    assert isinstance(payload, dict)
    assert payload.get("ok") is True
    for k in ("mode", "core_universe", "active_setups", "book_risk_usd"):
        assert k in payload


def test_ml_ensemble_zero_lookahead_and_model_scoring():
    import warnings
    from liquidation_terminal.engine.liq_fp_ml import compute_tf_arrays, extract_feature_vector, load_ensemble, score_setup

    bundle = load_ensemble()
    assert bundle is not None
    assert len(bundle["feature_names"]) == 22
    assert 0.30 < float(bundle["threshold"]) < 0.75

    # Prefix truncation zero-lookahead check on 22 causal features
    n = 260
    bars_full = []
    bars_prefix = []
    for i in range(n):
        c = 100.0 + i * 0.04 + (0.6 if i % 7 == 0 else -0.2)
        b = {
            "ts": 1_700_000_000 + i * 3600, "close_ts": 1_700_000_000 + (i + 1) * 3600,
            "o": c - 0.2, "h": c + 0.5, "l": c - 0.5, "c": c,
            "vol": 1000.0 + i, "tbv": 540.0 + i * 0.5, "qvol": c * (1000.0 + i),
            "oi": 5000.0 + i * 2.0, "top_ls": 1.25, "global_ls": 1.02, "fr": 0.0001,
        }
        if i <= 250:
            bars_prefix.append(dict(b))
            bars_full.append(dict(b))
        else:
            b_fut = dict(b)
            b_fut.update({"h": 999.0, "l": 1.0, "c": 500.0, "vol": 9e6, "oi": 9e7})
            bars_full.append(b_fut)

    wall = {"price": 108.0, "side": "long", "norm": 0.78, "born": 230, "dist_pct": 1.2}
    arr_p = compute_tf_arrays(bars_prefix, [b["oi"] for b in bars_prefix])
    arr_f = compute_tf_arrays(bars_full, [b["oi"] for b in bars_full])
    f_p = extract_feature_vector(arr_p, 250, 1, wall, 0.015, 0.0003, mtf_stack=1.0)
    f_f = extract_feature_vector(arr_f, 250, 1, wall, 0.015, 0.0003, mtf_stack=1.0)
    assert f_p == f_f

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        sc = score_setup(f_p, bundle)
    lgb_warns = [w for w in caught if "feature names" in str(w.message).lower()]
    assert not lgb_warns, f"Unexpected feature-name warning: {lgb_warns}"
    assert 0.0 <= sc["ml_prob"] <= 1.0
    assert isinstance(sc["ml_pass"], bool)


def test_multi_tf_evaluation_15m_1h_4h_and_3r_tp():
    from liquidation_terminal.engine.liq_fp_live_engine import TF_SEC_4H, evaluate_closed_multi_tf_setup

    n = 265
    tf_sec = 3600
    bars = []
    oiv = []
    for i in range(n):
        c = 1750.0 - i * 0.45
        bars.append({
            "ts": 1_750_000_000 + i * tf_sec, "close_ts": 1_750_000_000 + (i + 1) * tf_sec,
            "o": c + 2.0, "h": c + 6.0, "l": c - 4.0, "c": c,
            "vol": 2000.0, "tbv": 900.0, "qvol": 15_000_000.0,
            "oi": 50_000.0 + i * 25.0, "top_ls": 1.15, "global_ls": 1.35, "fr": 0.00015,
        })
        oiv.append(50_000.0 + i * 25.0)
    cutoff = bars[-1]["close_ts"] + 60
    res = evaluate_closed_multi_tf_setup("ETHUSDT", tf_sec, bars, oiv, now_ts=cutoff, htf_bars=bars)
    assert res["tf"] == "1H"
    assert res["status"] == "READY_SETUP"
    assert res["r_mult"] == 3.0
    assert res["trail_rule"] == "BE15_TP3"
    assert "ml_prob" in res and "ml_pass" in res and "ml_thr" in res
    risk_d = abs(res["sl"] - res["entry"])
    rew_d = abs(res["tp"] - res["entry"])
    assert abs(rew_d / risk_d - 3.0) < 1e-6


def test_dynamic_conviction_sizing_scales_eth_and_caps_book(tmp_path):
    from liquidation_terminal.engine.liq_fp_live_engine import LiqFpLiveEngine

    fake_mt5 = FakeMT5(equity=2466.0, pos_list=[], ord_list=[], trade_allowed=True, sp_frac=0.0018)
    eng = LiqFpLiveEngine(mt5_mod=fake_mt5, state_path=tmp_path / "state.json", live=True)

    setup = {
        "sym": "ETHUSDT", "mt5_symbol": "ETHUSD.pi", "tf": "1H", "side": "short",
        "entry": 1680.0, "sl_pct": 0.025, "sl": 1722.0, "tp": 1554.0,
        "bar_ts": 1_795_900_000, "norm": 0.80, "ema233": 1720.0,
        "ml_prob": 0.65, "ml_thr": 0.589, "ml_pass": True,
        "target_risk_usd": 11.50, "r_mult": 3.0, "trail_rule": "StepTrail3",
    }
    ok, reason = eng.execute_setup(setup, dry=False, now_ts=1_795_914_400)
    assert ok is True, reason
    req = fake_mt5.sent_requests[0]
    assert req["volume"] > 0.01  # proportional scaling above min lot
    # Stressed loss must stay strictly inside 1% cap ($24.66)
    loss_stressed = -fake_mt5.order_calc_profit(FakeMT5.ORDER_TYPE_SELL, "ETHUSD.pi", req["volume"], setup["entry"], setup["entry"] + 1.2 * (setup["sl"] - setup["entry"]))
    assert loss_stressed <= 24.66


def test_step_trail3_ratchets_mt5_sl_monotonically(tmp_path):
    from liquidation_terminal.engine.liq_fp_live_engine import ENGINE_MAGIC, LiqFpLiveEngine

    pos = SimpleNamespace(
        ticket=991001, symbol="BTCUSD.pi", type=FakeMT5.ORDER_TYPE_BUY,
        volume=0.01, price_open=60000.0, sl=59000.0, tp=63000.0,
        magic=ENGINE_MAGIC, comment="liq_4h_closed",
    )
    fake_mt5 = FakeMT5(equity=2466.0, pos_list=[pos], ord_list=[], trade_allowed=True)
    # Peak reaches +1.15R (61150) -> must lock BE +0.05R (60050)
    fake_mt5.bid_override["BTCUSD.pi"] = 61150.0
    eng = LiqFpLiveEngine(mt5_mod=fake_mt5, state_path=tmp_path / "state.json", live=True)
    edits_1 = eng.manage_trailing_stops()
    assert len(edits_1) == 1
    assert pos.sl >= 60050.0 - 1e-3

    # Rally reaches +2.20R (62200) -> must ratchet SL to +1.30R (61300)
    fake_mt5.bid_override["BTCUSD.pi"] = 62200.0
    edits_2 = eng.manage_trailing_stops()
    assert len(edits_2) == 1
    assert pos.sl >= 61300.0 - 1e-3

    # Pullback to +1.40R (61400) -> must NEVER loosen SL!
    sl_locked = pos.sl
    fake_mt5.bid_override["BTCUSD.pi"] = 61400.0
    edits_3 = eng.manage_trailing_stops()
    assert len(edits_3) == 0
    assert pos.sl == sl_locked


def test_live_server_3057_payload_syncs_closed_signals_and_ml_metadata(tmp_path, monkeypatch):
    import liquidation_terminal.server.inhouse_liq_server as srv
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore

    fake_state = {
        "mode": "DRY",
        "updated_at": "2026-11-29T12:00:00Z",
        "equity_usd": 2466.0,
        "book_risk_usd": 11.2,
        "model_info": {"version": "liq_fp_ensemble_v1", "threshold": 0.589, "trail_rule": "StepTrail3"},
        "asset_tfs": {"XAUUSDT": ["15m", "1H"]},
        "active_setups": [{"sym": "XAUUSDT", "tf": "15m", "status": "READY_SETUP", "ml_prob": 0.64}],
        "closed_signals": [{"sym": "ETHUSDT", "tf": "1H", "ts": 1_795_800_000, "side": "short", "entry": 1680.0, "sl": 1722.0, "tp": 1554.0, "ml_prob": 0.63}],
    }
    p = tmp_path / "state.json"
    p.write_text(json.dumps(fake_state), encoding="utf-8")
    monkeypatch.setattr(srv, "DEFAULT_STATE_PATH", p)
    st = LiveTradeStore(tmp_path / "iso_1.db")
    try:
        payload = srv.build_live_engine_payload(store=st)
    finally:
        st.close()
    assert payload["closed_signals"][0]["tf"] == "1H"
    assert payload["closed_signals"][0]["ml_prob"] == 0.63
    assert payload["model_info"]["trail_rule"] == "StepTrail3"
    assert payload["asset_tfs"]["XAUUSDT"] == ["15m", "1H"]


def test_live_server_3057_v3_payload_fields(tmp_path, monkeypatch):
    import liquidation_terminal.server.inhouse_liq_server as srv
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore

    fake_state = {
        "mode": "DRY",
        "updated_at": "2026-11-29T16:44:38Z",
        "equity_usd": 2500.0,
        "book_risk_usd": 0.0,
        "model_info": {"version": "liq_fp_ensemble_v3", "threshold": 0.1653, "trail_rule": "BE15_TP3"},
        "active_setups": [
            {"sym": "XAUUSDT", "tf": "4H", "status": "SHADOW_OBSERVE", "expected_r": 0.14, "vwz2d_c": -1.2, "vpin_rk": 0.65, "poc_trap": 0.80, "z_doi1": -0.9, "shadow_observe": True}
        ],
    }
    p = tmp_path / "state.json"
    p.write_text(json.dumps(fake_state), encoding="utf-8")
    monkeypatch.setattr(srv, "DEFAULT_STATE_PATH", p)
    st = LiveTradeStore(tmp_path / "iso_2.db")
    try:
        payload = srv.build_live_engine_payload(store=st)
    finally:
        st.close()
    assert payload["v3_active"] is True
    assert "XAUUSDT" in payload["shadow_symbols"]
    assert payload["active_setups"][0]["expected_r"] == 0.14


def test_step_once_dry_graceful_when_mt5_offline(tmp_path, monkeypatch):
    import liquidation_terminal.engine.liq_fp_live_engine as eng_mod

    class OfflineMT5:
        def initialize(self, **kw):
            return False

        def last_error(self):
            return (-6, "Terminal: Authorization failed")

        def shutdown(self):
            pass

        def symbol_select(self, sym, enable=True):
            return False

        def symbol_info_tick(self, sym):
            return None

    bars = _make_bars(280, step_s=3600, start_px=1700.0)
    for b in bars:
        b["oi"] = 1_500_000.0
    now_ts = int(bars[-1]["close_ts"]) + 60
    monkeypatch.setattr(
        eng_mod,
        "fetch_closed_tf_bars_and_oi",
        lambda bsym, tf_sec=3600, days=50, use_live_rest=True, now_ts=None: (bars, [b["oi"] for b in bars]),
    )
    monkeypatch.setattr(eng_mod, "load_ensemble", lambda: None)

    def _fake_eval(bsym, tf_sec, bars_in, oi_in, now_ts=0, sp_bps=12.0, htf_bars=None, bundle=None, equity_usd=2466.0):
        tf_name = "4H" if tf_sec == 14400 else "1H"
        return {
            "sym": bsym,
            "mt5_symbol": "ETHUSD.pi",
            "bar_ts": int(bars_in[-1]["ts"]),
            "bar_close_ts": int(bars_in[-1]["close_ts"]),
            "close": float(bars_in[-1]["c"]),
            "ema233": 1900.0,
            "regime": "short",
            "sl_pct": 0.015,
            "walls_count": 2,
            "top_walls": [],
            "status": "READY_SETUP",
            "side": "short",
            "entry": 1705.0,
            "sl": 1730.5,
            "tp": 1628.5,
            "r_mult": 3.0,
            "norm": 0.62,
            "ttl_h": 96,
            "tf": tf_name,
            "tf_sec": tf_sec,
            "trail_rule": "StepTrail3",
            "ml_prob": 0.65,
            "p_lr": 0.64,
            "p_lgb": 0.66,
            "ml_thr": 0.589,
            "ml_pass": True,
            "conviction_mult": 1.1,
            "target_risk_usd": 12.0,
            "mtf_stack": 1.0,
        }

    monkeypatch.setattr(eng_mod, "evaluate_closed_multi_tf_setup", _fake_eval)

    state_file = tmp_path / "liq_fp_live_state.json"
    eng = eng_mod.LiqFpLiveEngine(
        mt5_mod=OfflineMT5(),
        state_path=state_file,
        live=False,
        universe={"ETHUSDT": {"mt5": "ETHUSD.pi", "default_sp_bps": 12.0}},
    )
    out = eng.step_once(now_ts=now_ts, dry=True)

    assert out["mode"] == "DRY"
    assert state_file.exists()
    assert len(out["recent_actions"]) >= 1
    assert any("MT5_DRY_OFFLINE" in str(a.get("msg", "")) for a in out["recent_actions"])
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["mode"] == "DRY"
    assert len(saved.get("active_setups", [])) >= 1


def test_extract_walls_deduplicates_adjacent_rows_and_caps_clutter():
    import numpy as np
    from liquidation_terminal.server.inhouse_liq_engine import build_liq_heatmap, extract_walls

    # Construct 4 adjacent overlapping cluster rows + distant second cluster
    cols, rows = 80, 60
    mat = np.zeros((cols, rows), dtype=float)
    mat[10:78, 42] = 1.0e8   # dominant upper cluster peak
    mat[12:76, 43] = 7.5e7   # adjacent redundant band 1 row away
    mat[14:74, 41] = 6.2e7   # adjacent redundant band 1 row below
    mat[15:72, 12] = 9.0e7   # distinct lower cluster peak (30 rows away)
    y = np.array([58000.0 + r * 50.0 for r in range(rows)], dtype=float)
    ts = [1_795_000_000 + i * 3600 for i in range(cols)]
    candles = [{"o": 60000.0, "h": 60080.0, "l": 59920.0, "c": 60010.0, "qvol": 1e7, "taker_buy_qvol": 5e6, "ts": t} for t in ts]

    walls = extract_walls(mat, y, 50.0, ts, 60010.0, candles=candles, bar_minutes=60, max_walls=40, min_norm=0.34, cluster_gap_rows=3)
    # Adjacent rows 41/42/43 must merge into ONE upper wall (+ 1 lower wall = 2 crisp walls, NOT 4!)
    assert len(walls) == 2

    # Full heatmap build on noisy long series must stay clean (<= 45 walls, zero 198-line clutter)
    oi_series = {}
    big_candles = []
    for i in range(420):
        t0 = 1_794_000_000 + i * 1800
        px = 60000.0 + (i % 25) * 40.0
        big_candles.append({"o": px, "h": px + 60.0, "l": px - 60.0, "c": px + 10.0, "qvol": 2e7, "taker_buy_qvol": 1e7, "ts": t0})
        oi_series[t0] = 90000.0 + (i % 7) * 800.0
    hm = build_liq_heatmap(big_candles, oi_series, bar_minutes=30, model_id=1, mode="coin")
    assert len(hm["walls"]) <= 45
    assert all(float(w["norm"]) >= 0.34 for w in hm["walls"])


def test_be15_trail_sl_holds_until_15r_then_locks_be_without_choking():
    from liquidation_terminal.engine.liq_fp_ml import compute_be15_trail_sl

    entry, orig_sl = 60000.0, 58000.0  # risk = 2000
    # +1.20R must NOT ratchet prematurely (unlike StepTrail3 which choked winners)
    sl_12, mr_12, ph_12 = compute_be15_trail_sl("long", entry, orig_sl, orig_sl, 62400.0, 59800.0, 0.0)
    assert sl_12 == orig_sl
    assert abs(mr_12 - 1.2) < 1e-6

    # +1.55R locks true breakeven +0.10R = 60200.0
    sl_15, mr_15, ph_15 = compute_be15_trail_sl("long", entry, orig_sl, sl_12, 63100.0, 60500.0, mr_12)
    assert abs(sl_15 - 60200.0) < 1e-3
    assert "BE" in ph_15


def test_multi_setup_candidates_cascade_mom_and_fp_trap_causal():
    from liquidation_terminal.engine.liq_fp_live_engine import evaluate_closed_candidates_multi_tf

    # Construct 260 bars of downtrend + trap bar + delta flip
    tf_sec = 3600
    bars = []
    for i in range(260):
        c = 65000.0 - i * 18.0
        bars.append({
            "ts": 1_750_000_000 + i * tf_sec, "close_ts": 1_750_000_000 + (i + 1) * tf_sec,
            "o": c + 30.0, "h": c + 120.0, "l": c - 80.0, "c": c,
            "vol": 2500.0, "tbv": 1000.0, "qvol": 1.6e8,
            "oi": 80000.0 + i * 150.0, "top_ls": 1.15, "global_ls": 1.35, "fr": 0.0001,
        })
    # Bar 258: counter-trend bull push with positive delta (trap setup)
    p258 = bars[257]["c"]
    bars[258].update({"o": p258, "h": p258 + 500.0, "l": p258 - 40.0, "c": p258 + 420.0, "vol": 4000.0, "tbv": 3000.0})
    # Bar 259: reversal close below bar 258 open with aligned negative delta
    bars[259].update({"o": p258 + 410.0, "h": p258 + 430.0, "l": p258 - 120.0, "c": p258 - 80.0, "vol": 4500.0, "tbv": 1500.0})
    # Bar 260 (future/forming bar): must be stripped cleanly
    bars.append(dict(bars[259], ts=bars[259]["ts"] + tf_sec, close_ts=bars[259]["close_ts"] + tf_sec, c=99999.0))

    cutoff = bars[259]["close_ts"] + 30
    cands = evaluate_closed_candidates_multi_tf(
        "BTCUSDT", tf_sec, bars, [b["oi"] for b in bars], now_ts=cutoff, htf_bars=bars[:-1],
    )
    setup_types = {c.get("setup_type") for c in cands if c.get("status") == "READY_SETUP"}
    assert "FP_TRAP" in setup_types
    for c in cands:
        if c.get("status") == "READY_SETUP":
            assert c.get("trail_rule") == "BE15_TP3"
            assert int(c["bar_ts"]) <= bars[259]["ts"]


def test_causal_footprint_signals_strict_confirm_close_gate(monkeypatch):
    from liquidation_terminal.engine import liq_fp_live_engine as eng_mod

    tf_sec = 900
    now_ts = 1_795_000_000 + 250 * tf_sec
    fake_sigs = [
        {"t": "trap", "side": "sell", "ts": now_ts - 3 * tf_sec, "causalConfirmTs": now_ts - 2 * tf_sec, "isClosed": True},
        # Confirm bar open is now_ts - tf_sec -> confirm bar close == now_ts (INCLUDED)
        {"t": "abs", "side": "sell", "ts": now_ts - tf_sec, "causalConfirmTs": now_ts - tf_sec, "isClosed": True},
        # Confirm bar open == now_ts -> confirm bar close == now_ts + tf_sec > now_ts (MUST EXCLUDE: future!)
        {"t": "sdiv", "side": "sell", "ts": now_ts - 3 * tf_sec, "causalConfirmTs": now_ts, "isClosed": True},
    ]
    monkeypatch.setattr(eng_mod, "compute_signals_and_study", lambda sym, candles, bar_minutes, walls=None: {"ok": True, "signals": fake_sigs})
    aligned = eng_mod.collect_causal_fp_signals("BTCUSDT", [], tf_sec, side="short", now_ts=now_ts, lookback_bars=3)
    types = [s["t"] for s in aligned]
    assert "trap" in types and "abs" in types
    assert "sdiv" not in types


def test_unified_features_and_pivot_liq_zero_lookahead_prefix():
    import numpy as np
    from liquidation_terminal.engine.liq_fp_features import (
        SEQ_CHANNELS,
        SEQ_LEN,
        UNIFIED_FEATURE_NAMES,
        compute_unified_arrays,
        extract_unified_features_at,
    )

    n = 280
    bars_pref, bars_fut = [], []
    for i in range(n):
        c = 62000.0 - i * 25.0 + (220.0 if i % 9 in (2, 3) else -80.0)
        b = {
            "ts": 1_710_000_000 + i * 14400,
            "close_ts": 1_710_000_000 + (i + 1) * 14400,
            "o": c + 60.0,
            "h": c + 240.0,
            "l": c - 190.0,
            "c": c,
            "vol": 1800.0 + (i % 7) * 150.0,
            "tbv": 750.0 if (i % 5) else 1350.0,
            "qvol": c * (1800.0 + (i % 7) * 150.0),
            "oi": 95000.0 + (i % 11) * 600.0,
            "top_ls": 1.15,
            "global_ls": 1.35,
            "fr": 0.0001,
            "poc": c + 140.0,
            "buy_imb": 1,
            "sell_imb": 3,
            "zero_top": True,
            "zero_bot": False,
        }
        if i <= 265:
            bars_pref.append(dict(b))
            bars_fut.append(dict(b))
        else:
            bf = dict(b)
            bf.update({"h": 9e6, "l": 1.0, "c": 5e5, "vol": 9e9, "oi": 9e9, "poc": 9e5})
            bars_fut.append(bf)

    up = compute_unified_arrays(bars_pref, [b["oi"] for b in bars_pref], tf_sec=14400)
    uf = compute_unified_arrays(bars_fut, [b["oi"] for b in bars_fut], tf_sec=14400)
    wall = {"price": 58000.0, "side": "short", "norm": 0.72, "born": 245, "dist_pct": 1.4}
    vp, sp = extract_unified_features_at(up, 265, -1, wall, 0.025, 0.0003, mtf_stack=1.0)
    vf, sf = extract_unified_features_at(uf, 265, -1, wall, 0.025, 0.0003, mtf_stack=1.0)
    assert len(vp) == len(UNIFIED_FEATURE_NAMES) == 36
    assert sp.shape == (SEQ_LEN, len(SEQ_CHANNELS)) == (16, 12)
    assert np.allclose(vp, vf, atol=1e-12)
    assert np.allclose(sp, sf, atol=1e-12)
    assert np.all(np.isfinite(vp)) and np.all(np.isfinite(sp))


def test_chandelier_trail_sl_monotonic_be_step_and_atr():
    from liquidation_terminal.engine.liq_fp_features import compute_chandelier_trail_sl

    entry, orig_sl, atr = 60000.0, 61500.0, 500.0  # short, risk = 1500
    # 1. At +0.90R -> hold initial SL (61500)
    sl1, mr1, best1, ph1 = compute_chandelier_trail_sl(
        "short", entry, orig_sl, orig_sl, entry, atr, 58650.0, max_r_seen=0.0,
    )
    assert sl1 == orig_sl and abs(mr1 - 0.90) < 1e-6 and ph1 == "INITIAL"

    # 2. At +1.25R (low=58125.0 -> 3.5*ATR=59875 > 59850) -> lock +0.10R BE (59850.0)
    sl2, mr2, best2, ph2 = compute_chandelier_trail_sl(
        "short", entry, orig_sl, sl1, best1, atr, 58125.0, max_r_seen=mr1,
    )
    assert abs(sl2 - 59850.0) < 1e-3 and "BE" in ph2

    # 3. At +3.00R (low=55500, best=55500) -> Chandelier 55500 + 3.5*500 = 57250 (beats +1.0R lock 58500!)
    sl3, mr3, best3, ph3 = compute_chandelier_trail_sl(
        "short", entry, orig_sl, sl2, best2, atr, 55500.0, max_r_seen=mr2,
    )
    assert abs(sl3 - 57250.0) < 1e-3 and "CHAND" in ph3

    # 4. Bounce back against us -> stop NEVER loosens
    sl4, mr4, best4, _ = compute_chandelier_trail_sl(
        "short", entry, orig_sl, sl3, best3, 900.0, 57000.0, max_r_seen=mr3,
    )
    assert sl4 <= sl3


def test_unified_arrays_preserves_cached_fp_columns():
    from pathlib import Path
    import numpy as np
    import pandas as pd
    from liquidation_terminal.engine.liq_fp_features import compute_unified_arrays

    p = Path("historical_data/binance_footprint/cache/BTCUSDT_4h.parquet")
    df = pd.read_parquet(p).iloc[:320].reset_index(drop=True)
    bars = [
        {
            "ts": int(r.ts), "close_ts": int(r.end_ts),
            "o": float(r.o), "h": float(r.h), "l": float(r.l), "c": float(r.c),
            "vol": float(r.v), "tbv": float(r.bv), "qvol": float(r.v) * float(r.c),
            "oi": 100000.0 + idx * 10.0, "top_ls": 1.1, "global_ls": 1.0, "fr": float(getattr(r, "fund_bp", 0.0)) / 10000.0,
            "poc": float(r.poc), "buy_imb": int(r.buy_imb), "sell_imb": int(r.sell_imb),
            "zero_top": bool(r.zero_top), "zero_bot": bool(r.zero_bot),
            "cg_abs_b": bool(r.cg_abs_b), "cg_abs_s": bool(r.cg_abs_s),
            "cg_trap_b": bool(r.cg_trap_b), "cg_trap_s": bool(r.cg_trap_s),
            "cg_exh_b": bool(r.cg_exh_b), "cg_exh_s": bool(r.cg_exh_s),
            "cg_div_b": bool(r.cg_div_b), "cg_div_s": bool(r.cg_div_s),
            "cg_sdiv_b": bool(r.cg_sdiv_b), "cg_sdiv_s": bool(r.cg_sdiv_s),
            "vpin_rank": float(r.vpin_rank) if np.isfinite(r.vpin_rank) else 0.5,
            "vwz48": float(r.vwz48) if np.isfinite(r.vwz48) else 0.0,
        }
        for idx, r in enumerate(df.itertuples(index=False))
    ]
    u = compute_unified_arrays(bars, [b["oi"] for b in bars], tf_sec=14400)
    assert np.isclose(u["poc"][300], float(df["poc"].iat[300]), atol=1e-6)
    assert np.isclose(u["vwz48"][300], float(df["vwz48"].iat[300]), atol=1e-6)
    assert len(u["piv_swp_short"]) == len(bars)


def test_v3_five_model_er_ensemble_fit_and_zero_warning_scoring():
    import pickle
    import warnings
    import numpy as np
    from liquidation_terminal.engine.liq_fp_features import SEQ_CHANNELS, SEQ_LEN, UNIFIED_FEATURE_NAMES
    from liquidation_terminal.engine.liq_fp_ml import (
        compute_er_target_risk_usd,
        fit_er_ensemble_v3,
        score_setup_v3,
    )

    rng = np.random.default_rng(7)
    n_tr, n_val = 140, 40
    x_tr = rng.normal(0.0, 1.0, size=(n_tr, len(UNIFIED_FEATURE_NAMES)))
    x_seq_tr = rng.normal(0.0, 1.0, size=(n_tr, SEQ_LEN, len(SEQ_CHANNELS))).astype(np.float32)
    y_tr = 0.6 * x_tr[:, 29] - 0.5 * x_tr[:, 28] + rng.normal(0.0, 0.3, size=n_tr)

    x_val = rng.normal(0.0, 1.0, size=(n_val, len(UNIFIED_FEATURE_NAMES)))
    x_seq_val = rng.normal(0.0, 1.0, size=(n_val, SEQ_LEN, len(SEQ_CHANNELS))).astype(np.float32)
    y_val = 0.6 * x_val[:, 29] - 0.5 * x_val[:, 28] + rng.normal(0.0, 0.3, size=n_val)

    bundle = fit_er_ensemble_v3(
        x_tr, x_seq_tr, y_tr,
        x_val=x_val, x_seq_val=x_seq_val, y_val=y_val,
        sample_weight=np.ones(n_tr, dtype=np.float64),
        epochs=2, seed=42,
    )
    assert bundle["version"] == "liq_fp_ensemble_v3"
    assert len(bundle["feature_names"]) == 36
    assert bundle["pt_n_tab"] == 36 and bundle["pt_n_seq_ch"] == 12
    assert float(bundle["er_cal_slope"]) > 0.0
    assert -0.25 <= float(bundle["er_threshold"]) <= 1.0

    # Round-trip through pickle WITHOUT live model reference to test state_dict reconstitution
    serial = dict(bundle)
    serial.pop("pt_model_live", None)
    loaded = pickle.loads(pickle.dumps(serial))

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        sc = score_setup_v3(x_val[0], x_seq_val[0], loaded, setup_type="PILLAR_CASCADE_MOM")
    fn_warns = [w for w in caught if "feature names" in str(w.message).lower()]
    assert not fn_warns, f"Unexpected feature-name warning: {fn_warns}"
    assert set(sc["per_model"].keys()) == {
        "HuberLinear_ER",
        "LightGBM_Huber_ER",
        "XGBoost_Huber_ER",
        "CatBoost_Huber_ER",
        "PyTorch_SeqResNet_ER",
    }
    assert np.isfinite(sc["expected_r"])
    assert 0 <= sc["confluence_votes"] <= 5
    assert 0.45 <= sc["conv_mult"] <= 1.35
    assert isinstance(sc["ml_pass"], bool)

    t_risk, headroom, mult = compute_er_target_risk_usd(
        equity_usd=2500.0, expected_r=0.12, er_thr=0.02, book_risk_usd=19.0,
    )
    assert headroom == 6.0 and t_risk <= 6.0 and 0.45 <= mult <= 1.35


def test_sim_chandelier_1m_trade_exits_and_be_release():
    import numpy as np
    from liquidation_terminal.engine.liq_fp_ml import _sim_chandelier_1m_trade

    # 300 1m bars aligned to 15m bars (tf_sec=900 -> 15m per bar)
    t0 = 1_751_328_000
    n = 300
    m1_ts = np.arange(n, dtype=np.int64) * 60 + t0
    m1_op = np.full(n, 60000.0)
    m1_hi = np.full(n, 60050.0)
    m1_lo = np.full(n, 59950.0)
    m1_cl = np.full(n, 60000.0)

    # Short setup: entry=60000, SL=61000 (risk=1000), closed TF ATR=300
    # Push down to 57000 (+3.0R) over bars 10..60, then bounce back up to 58600
    for k in range(10, 60):
        px = 60000.0 - (k - 10) * 60.0
        m1_cl[k] = px
        m1_lo[k] = px - 20.0
        m1_hi[k] = px + 20.0
    for k in range(60, 120):
        px = 57060.0 + (k - 60) * 60.0
        m1_cl[k] = px
        m1_lo[k] = px - 20.0
        m1_hi[k] = px + 30.0

    tf_cts = np.arange(0, 36000, 900, dtype=np.int64) + t0 + 900
    tf_atr = np.full(len(tf_cts), 300.0)
    res = _sim_chandelier_1m_trade(
        m1_ts, m1_hi, m1_lo, m1_cl, 0,
        60000.0, 61000.0, -1, 900, 0.0003, tf_cts, tf_atr,
        is_market=True, be_r=1.25, step2_r=2.0, trail_atr_mult=3.5, max_tp_r=5.0,
    )
    assert res is not None
    ret_r, f_ts, be_ts, ex_ts = res
    assert f_ts == t0
    assert be_ts < ex_ts
    # Chandelier stops out strictly positive around ~+1.8R..+2.2R instead of 3.0R cap or -1R!
    assert 1.4 <= ret_r <= 2.5


def test_simulate_oos_portfolio_v3_orthogonal_stack_and_cap():
    import pandas as pd
    from liquidation_terminal.engine.liq_fp_ml import _simulate_oos_portfolio_v3

    t0 = 1_751_328_000
    rows = [
        # 1. Accepted: BTC 4H PILLAR_CASCADE_MOM (~$5.76 stressed risk at 0.01 BTC min-lot)
        {"setup_type": "PILLAR_CASCADE_MOM", "sym": "BTCUSDT", "tf": "4H", "tf_sec": 14400,
         "fill_ts": t0, "be_ts": t0 + 50000, "ex_ts": t0 + 80000, "ret_r": 2.0,
         "entry": 60000.0, "sl_pct": 0.008, "sp_frac": 0.0003, "expected_r": 0.12, "er_thr": 0.02},
        # 2. Rejected duplicate same-family active on BTCUSDT before ex_ts!
        {"setup_type": "PILLAR_CASCADE_MOM", "sym": "BTCUSDT", "tf": "2H", "tf_sec": 7200,
         "fill_ts": t0 + 7200, "be_ts": t0 + 60000, "ex_ts": t0 + 90000, "ret_r": -1.0,
         "entry": 60100.0, "sl_pct": 0.008, "sp_frac": 0.0003, "expected_r": 0.12, "er_thr": 0.02},
        # 3. Accepted orthogonal 2nd BTC sleeve: FP_TRAP_SCALP (max_per_sym=2 distinct families)
        {"setup_type": "FP_TRAP_SCALP", "sym": "BTCUSDT", "tf": "1H", "tf_sec": 3600,
         "fill_ts": t0 + 10800, "be_ts": t0 + 50000, "ex_ts": t0 + 85000, "ret_r": 1.5,
         "entry": 60200.0, "sl_pct": 0.008, "sp_frac": 0.0003, "expected_r": 0.10, "er_thr": 0.02},
        # 4. Rejected 3rd active BTC sleeve (> max_per_sym=2)
        {"setup_type": "EXTREME_VWAP_LIQ_RECLAIM", "sym": "BTCUSDT", "tf": "4H", "tf_sec": 14400,
         "fill_ts": t0 + 14400, "be_ts": t0 + 55000, "ex_ts": t0 + 95000, "ret_r": 1.0,
         "entry": 60300.0, "sl_pct": 0.008, "sp_frac": 0.0003, "expected_r": 0.15, "er_thr": 0.02},
    ]
    out = _simulate_oos_portfolio_v3(pd.DataFrame(rows), start_eq=2500.0, spread_mult=1.0, max_per_sym=2)
    assert out["trades"] == 2
    assert out["max_open_risk_usd"] <= 25.0 + 1e-6
    assert out["by_setup"].get("PILLAR_CASCADE_MOM", {}).get("n") == 1
    assert out["by_setup"].get("FP_TRAP_SCALP", {}).get("n") == 1
    assert out["end_eq"] > 2500.0


def test_v3_orthogonal_two_entry_scaling_and_xau_shadow_guard(tmp_path):
    from liquidation_terminal.engine.liq_fp_live_engine import LiqFpLiveEngine

    fake_mt5 = FakeMT5(equity=2500.0, pos_list=[], ord_list=[], trade_allowed=True, sp_frac=0.0005)
    eng = LiqFpLiveEngine(mt5_mod=fake_mt5, state_path=tmp_path / "state.json", live=True)
    now_t = 1_795_900_000

    # 1. Place ETH FP_TRAP_SCALP sell limit ($6 risk) -> MUST PASS
    s1 = {
        "sym": "ETHUSDT", "mt5_symbol": "ETHUSD.pi", "tf": "1H", "tf_sec": 3600,
        "setup_type": "FP_TRAP_SCALP", "order_type": "LIMIT", "side": "short",
        "entry": 1650.0, "sl": 1680.0, "tp": 1560.0, "r_mult": 3.0,
        "bar_ts": now_t - 3600, "bar_close_ts": now_t, "target_risk_usd": 6.0, "trail_rule": "BE15_TP3",
    }
    ok1, msg1 = eng.execute_setup(s1, dry=False, now_ts=now_t)
    assert ok1, msg1

    # 2. Duplicate same setup family ETH FP_TRAP_SCALP -> MUST BLOCK
    ok_dup, msg_dup = eng.execute_setup(dict(s1, entry=1652.0), dry=False, now_ts=now_t)
    assert not ok_dup and ("DUPLICATE" in msg_dup or "ALREADY" in msg_dup), msg_dup

    # 3. Orthogonal 2nd setup family ETH PILLAR_CASCADE_MOM -> MUST PASS (max_per_sym=2)
    s2 = {
        **s1, "tf": "2H", "tf_sec": 7200, "setup_type": "PILLAR_CASCADE_MOM",
        "entry": 1648.0, "sl": 1678.0, "tp": 1558.0, "target_risk_usd": 6.0,
    }
    ok2, msg2 = eng.execute_setup(s2, dry=False, now_ts=now_t)
    assert ok2, msg2
    assert len(fake_mt5.orders_get()) == 2

    # 4. 3rd concurrent ETH family -> MUST BLOCK (MAX_PER_SYM_REACHED)
    s3 = {**s1, "tf": "4H", "tf_sec": 14400, "setup_type": "FP_CONFLUENCE_REV", "entry": 1654.0}
    ok3, msg3 = eng.execute_setup(s3, dry=False, now_ts=now_t)
    assert not ok3 and "MAX_PER_SYM" in msg3, msg3

    # 5. XAUUSDT blocked on live=False dry=False (`SHADOW_OBSERVE_ONLY_XAUUSDT`), allowed on dry=True
    s_xau = {
        **s1, "sym": "XAUUSDT", "mt5_symbol": "XAUUSD.pi", "entry": 71.0, "sl": 72.0, "tp": 68.0,
    }
    ok_x_dry, _ = eng.execute_setup(s_xau, dry=True, now_ts=now_t)
    ok_x_live, msg_x = eng.execute_setup(s_xau, dry=False, now_ts=now_t)
    assert ok_x_dry and (not ok_x_live) and "SHADOW_OBSERVE" in msg_x


def test_chandelier_manage_trailing_stops_monotonic_atr_ratchet(tmp_path):
    from liquidation_terminal.engine.liq_fp_live_engine import ENGINE_MAGIC, LiqFpLiveEngine

    pos = SimpleNamespace(
        ticket=991055, symbol="BTCUSD.pi", type=FakeMT5.ORDER_TYPE_SELL,
        volume=0.01, price_open=60000.0, sl=61000.0, tp=55000.0,
        magic=ENGINE_MAGIC, comment="liq_2h_closed",
    )
    fake_mt5 = FakeMT5(equity=2500.0, pos_list=[pos], ord_list=[], trade_allowed=True, sp_frac=0.0001)
    eng = LiqFpLiveEngine(mt5_mod=fake_mt5, state_path=tmp_path / "state.json", live=True)
    eng.state["pos_trail"] = {
        "991055": {
            "orig_sl": 61000.0, "max_r": 0.0, "best_px": 60000.0,
            "closed_atr": 500.0, "trail_rule": "CHANDELIER_35",
            "setup_type": "PILLAR_CASCADE_MOM", "symbol": "BTCUSD.pi",
        }
    }
    # At +1.25R -> CHANDELIER locks BE +0.10R (59900.0), distinct from StepTrail3 (59950) & 3.5*ATR (60495)
    fake_mt5.bid_override["BTCUSD.pi"] = 58740.0
    e1 = eng.manage_trailing_stops()
    assert len(e1) == 1 and pos.sl <= 59905.0 and "BE_+0.10R" in e1[0]["phase"]

    # At +3.00R -> Chandelier 57000 + 3.5*500 = 58750 (beats +1.0R lock 59000!)
    fake_mt5.bid_override["BTCUSD.pi"] = 57000.0
    e2 = eng.manage_trailing_stops()
    assert len(e2) == 1 and abs(pos.sl - 58756.0) <= 25.0 and "CHAND_3.5ATR" in e2[0]["phase"]

    # Retrace back up -> SL NEVER loosens!
    locked = pos.sl
    fake_mt5.bid_override["BTCUSD.pi"] = 57800.0
    e3 = eng.manage_trailing_stops()
    assert len(e3) == 0 and pos.sl == locked


def test_live_v3_candidate_eval_and_telemetry_feature_parity():
    import warnings
    import numpy as np
    import pandas as pd
    from liquidation_terminal.engine.liq_fp_live_engine import evaluate_closed_candidates_v3
    from liquidation_terminal.engine.liq_fp_ml import load_ensemble_v3

    p = Path("historical_data/binance_footprint/cache/BTCUSDT_4h.parquet")
    df = pd.read_parquet(p).iloc[:320].reset_index(drop=True)
    bars = [
        {
            "ts": int(r.ts), "close_ts": int(r.end_ts), "o": float(r.o), "h": float(r.h),
            "l": float(r.l), "c": float(r.c), "vol": float(r.v), "tbv": float(r.bv),
            "qvol": float(r.v) * float(r.c), "oi": 100000.0 + i * 20.0,
            "top_ls": 1.15, "global_ls": 1.0, "fr": float(getattr(r, "fund_bp", 0.0)) / 10000.0,
            "poc": float(r.poc), "buy_imb": int(r.buy_imb), "sell_imb": int(r.sell_imb),
            "zero_top": bool(r.zero_top), "zero_bot": bool(r.zero_bot),
            "cg_abs_b": bool(r.cg_abs_b), "cg_abs_s": bool(r.cg_abs_s),
            "cg_trap_b": bool(r.cg_trap_b), "cg_trap_s": bool(r.cg_trap_s),
            "cg_exh_b": bool(r.cg_exh_b), "cg_exh_s": bool(r.cg_exh_s),
            "cg_div_b": bool(r.cg_div_b), "cg_div_s": bool(r.cg_div_s),
            "cg_sdiv_b": bool(r.cg_sdiv_b), "cg_sdiv_s": bool(r.cg_sdiv_s),
            "vpin_rank": float(r.vpin_rank) if np.isfinite(r.vpin_rank) else 0.5,
            "vwz48": float(r.vwz48) if np.isfinite(r.vwz48) else 0.0,
        }
        for i, r in enumerate(df.itertuples(index=False))
    ]
    mdl = load_ensemble_v3()
    assert mdl is not None
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        out = evaluate_closed_candidates_v3(
            "BTCUSDT", 14400, bars, [b["oi"] for b in bars],
            now_ts=bars[-1]["close_ts"] + 60, bundle=mdl, equity_usd=2500.0,
        )
    assert not [w for w in caught if "feature names" in str(w.message).lower()]
    assert len(out) >= 1
    first = out[0]
    for key in ("vwz2d_c", "z_doi1", "vpin_rk", "poc_trap", "shadow_observe"):
        assert key in first


def test_wavetrend_lazybear_exact_parity_and_causality():
    import numpy as np
    from liquidation_terminal.engine.synth_liq_wt import compute_wavetrend_lazybear

    bars = _make_bars(300, step_s=14400, start_px=60000.0)
    hi = np.array([b["h"] for b in bars], dtype=np.float64)
    lo = np.array([b["l"] for b in bars], dtype=np.float64)
    cl = np.array([b["c"] for b in bars], dtype=np.float64)

    wt1, wt2, wt_h = compute_wavetrend_lazybear(hi, lo, cl)
    assert wt1.shape == cl.shape and np.all(np.isfinite(wt1)) and np.all(np.isfinite(wt2))
    assert np.allclose(wt_h, wt1 - wt2, atol=1e-12)

    # Causality: extreme shock at bar >= 260 must leave bars 0..259 bit-identical
    hi_f, lo_f, cl_f = hi.copy(), lo.copy(), cl.copy()
    hi_f[260:] *= 3.0
    lo_f[260:] *= 0.4
    cl_f[260:] *= 2.2
    wt1_f, wt2_f, wt_hf = compute_wavetrend_lazybear(hi_f, lo_f, cl_f)
    assert np.allclose(wt1[:260], wt1_f[:260], atol=1e-12)
    assert np.allclose(wt2[:260], wt2_f[:260], atol=1e-12)
    assert np.allclose(wt_h[:260], wt_hf[:260], atol=1e-12)


def test_synth_liq_tf_direct_causality_and_missing_oi_safety():
    import warnings
    import numpy as np
    from liquidation_terminal.engine.synth_liq_wt import predict_tf_direct_liquidations

    bars = _make_bars(320, step_s=14400, start_px=60000.0)
    for idx, b in enumerate(bars):
        b["vol"] = b["qvol"] / max(b["c"], 1e-9)
        b["tbv"] = b["vol"] * (0.35 if idx % 2 == 0 else 0.65)
    oi_vals = [100_000.0 + (idx % 10) * 1500.0 for idx in range(len(bars))]

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        res_clean = predict_tf_direct_liquidations(bars, oi_vals, tf_sec=14400, oi_is_coin=True)
    assert not [w for w in caught if "feature names" in str(w.message).lower()]

    bars_fut = [dict(b) for b in bars]
    oi_fut = list(oi_vals)
    for k in range(260, 320):
        bars_fut[k]["h"] *= 2.5
        bars_fut[k]["l"] *= 0.6
        bars_fut[k]["qvol"] *= 40.0
        oi_fut[k] *= 0.5
    res_fut = predict_tf_direct_liquidations(bars_fut, oi_fut, tf_sec=14400, oi_is_coin=True)
    for key in ("synth_l", "synth_s", "synth_l_rk", "synth_s_rk"):
        assert np.allclose(res_clean[key][:260], res_fut[key][:260], rtol=1e-9, atol=1e-9)
        assert np.all(np.isfinite(res_clean[key]))

    # Missing / zero OI and tiny slices must degrade safely without NaN/crash
    res_zero_oi = predict_tf_direct_liquidations(bars[:20], [0.0] * 20, tf_sec=900, oi_is_coin=True)
    assert len(res_zero_oi["synth_l"]) == 20 and np.all(np.isfinite(res_zero_oi["synth_l"]))
    assert np.all(np.isfinite(res_zero_oi["wt1"]))


def test_wt_liq_trend_cont_4h_candidate_and_chandelier_rule(monkeypatch, tmp_path):
    import numpy as np
    import liquidation_terminal.engine.liq_fp_live_engine as live_eng
    from liquidation_terminal.engine.liq_fp_live_engine import LiqFpLiveEngine, evaluate_closed_candidates_v3
    from liquidation_terminal.engine.synth_liq_wt import extract_wt_liq_cont_setups_at

    bars = _make_bars(290, step_s=14400, start_px=59100.0)
    for b in bars:
        b["vol"] = b["qvol"] / max(b["c"], 1e-9)
        b["tbv"] = b["vol"] * 0.48
        b["oi"] = 100000.0
    n = len(bars)
    synth_res = {
        "synth_l": np.full(n, 200_000.0),
        "synth_s": np.full(n, 150_000.0),
        "synth_l_rk": np.full(n, 0.30),
        "synth_s_rk": np.full(n, 0.30),
        "wt1": np.zeros(n),
        "wt2": np.zeros(n),
        "wt_hist": np.full(n, 2.0),
        "e233": np.full(n, float(bars[-1]["c"]) + 2000.0),
        "atr14": np.full(n, float(bars[-1]["c"]) * 0.008),
    }
    synth_res["synth_l_rk"][-4] = 0.995
    synth_res["synth_l"][-4] = 28_000_000.0
    synth_res["wt_hist"][-2] = 1.25
    synth_res["wt_hist"][-1] = -0.85

    found = extract_wt_liq_cont_setups_at(
        "BTCUSDT", "4H", 14400, bars, synth_res, i=n - 1, sp_frac=0.00026,
    )
    assert len(found) == 1
    assert found[0]["setup_type"] == "WT_LIQ_TREND_CONT"
    assert found[0]["side"] == "short"
    assert found[0]["trail_rule"] == "CHANDELIER_35"
    assert found[0]["order_type"] == "MARKET"
    assert found[0]["r_mult"] == 5.0
    assert found[0]["expected_r"] >= 0.50

    monkeypatch.setattr("liquidation_terminal.engine.liq_fp_live_engine.predict_tf_direct_liquidations", lambda b, o, tf_sec, oi_is_coin=True: synth_res)
    now_ts = bars[-1]["close_ts"] + 60
    cands = evaluate_closed_candidates_v3(
        "BTCUSDT", 14400, bars, [b["oi"] for b in bars],
        now_ts=now_ts, sp_bps=2.6, bundle=None, equity_usd=2500.0,
    )
    wt_cands = [c for c in cands if c.get("setup_type") == "WT_LIQ_TREND_CONT"]
    assert len(wt_cands) == 1 and wt_cands[0]["trail_rule"] == "CHANDELIER_35"

    # Forming bar [-1] must be stripped before WT_LIQ_TREND_CONT signal can fire
    cands_forming = evaluate_closed_candidates_v3(
        "BTCUSDT", 14400, bars, [b["oi"] for b in bars],
        now_ts=bars[-1]["close_ts"] - 60, sp_bps=2.6, bundle=None, equity_usd=2500.0,
    )
    assert not [c for c in cands_forming if c.get("setup_type") == "WT_LIQ_TREND_CONT"]

    fake_mt5 = FakeMT5(equity=2500.0, pos_list=[], ord_list=[], trade_allowed=True, sp_frac=0.00026)
    eng = LiqFpLiveEngine(mt5_mod=fake_mt5, state_path=tmp_path / "wt_state.json", live=True)
    ok, msg = eng.execute_setup(wt_cands[0], dry=False, now_ts=now_ts)
    assert ok, msg


def test_build_chart_payload_includes_wavetrend_and_synth_liq(monkeypatch):
    import math
    import liquidation_terminal.server.inhouse_liq_engine as eng_mod

    bars = _make_bars(120, step_s=900, start_px=60000.0)
    oi_map = {}
    for b in bars:
        b["vol_base"] = b["qvol"] / max(b["c"], 1e-9)
        b["taker_buy_qvol"] = b["qvol"] * 0.49
        oi_map[b["ts"]] = 95000.0
    monkeypatch.setattr(
        eng_mod, "load_hybrid_klines_and_oi",
        lambda sym, tf_k, win_k: (bars, oi_map, {"klineSource": "mock", "oiSource": "mock", "liveStats": {"lastPrice": bars[-1]["c"]}}),
    )
    payload = eng_mod.build_chart_payload("BTC", tf="15m", window="3d", model_id=1, mode="coin")
    last_row = payload["candles"][-1]
    for key in ("synthLongLiqUsd", "synthShortLiqUsd", "wt1", "wt2", "wtHist"):
        assert key in last_row and math.isfinite(float(last_row[key]))


def test_wt_liq_1h_cont_htf_clv_delta_and_k1_gate(monkeypatch, tmp_path):
    import numpy as np
    from liquidation_terminal.engine.liq_fp_live_engine import LiqFpLiveEngine, evaluate_closed_candidates_v3
    from liquidation_terminal.engine.synth_liq_wt import extract_wt_liq_cont_setups_at

    bars_4h = _make_bars(260, base_ts=1_785_000_000, step_s=14400, start_px=62000.0)
    for b in bars_4h:
        b["vol"] = b["qvol"] / max(b["c"], 1e-9)
        b["tbv"] = b["vol"] * 0.48
        b["oi"] = 100000.0

    end_cts = bars_4h[-1]["close_ts"]
    bars = _make_bars(290, base_ts=end_cts - 290 * 3600, step_s=3600, start_px=59500.0)
    for b in bars:
        b["vol"] = b["qvol"] / max(b["c"], 1e-9)
        b["tbv"] = b["vol"] * 0.48
        b["oi"] = 100000.0

    n = len(bars)
    # Confirmed bearish confirmation bar at -1: close near low (clv <= -0.20) + negative delta (tbv < 0.5*vol)
    bars[-1]["h"] = bars[-1]["c"] + 300.0
    bars[-1]["l"] = bars[-1]["c"] - 40.0
    bars[-1]["tbv"] = bars[-1]["vol"] * 0.38
    bars[-1]["taker_buy_qvol"] = bars[-1]["qvol"] * 0.38

    synth_res = {
        "synth_l": np.full(n, 200_000.0),
        "synth_s": np.full(n, 150_000.0),
        "synth_l_rk": np.full(n, 0.30),
        "synth_s_rk": np.full(n, 0.30),
        "wt1": np.zeros(n),
        "wt2": np.zeros(n),
        "wt_hist": np.full(n, 2.0),
        # Intentionally below 1H close to prove 1H bounces above 1H EMA233 still trigger when 4H HTF=-1!
        "e233": np.full(n, float(bars[-1]["c"]) - 500.0),
        "atr14": np.full(n, float(bars[-1]["c"]) * 0.0055),
    }
    synth_res["synth_l_rk"][-3] = 0.982   # k_delay = 2 >= 1 With-Trend Long-Liq drive in downtrend
    synth_res["synth_l"][-3] = 24_000_000.0
    synth_res["wt_hist"][-2] = 0.95
    synth_res["wt_hist"][-1] = -0.65

    # 1. Valid confirmed 1H short under HTF downtrend (-1)
    found = extract_wt_liq_cont_setups_at(
        "BTCUSDT", "1H", 3600, bars, synth_res, i=n - 1, sp_frac=0.00026, htf_dir=-1,
    )
    assert len(found) == 1
    assert found[0]["setup_type"] == "WT_LIQ_1H_CONT"
    assert found[0]["side"] == "short"
    assert found[0]["trail_rule"] == "CHANDELIER_35"
    assert found[0]["sl_pct"] >= 0.012
    assert found[0]["tier"] == "P97_K1"

    # 2. Gate rejections: counter HTF, k_delay==0 impulse bar, weak CLV, adverse delta
    assert extract_wt_liq_cont_setups_at("BTCUSDT", "1H", 3600, bars, synth_res, i=n - 1, sp_frac=0.00026, htf_dir=1) == []

    synth_k0 = {k: v.copy() for k, v in synth_res.items()}
    synth_k0["synth_l_rk"][-1] = 0.995
    assert extract_wt_liq_cont_setups_at("BTCUSDT", "1H", 3600, bars, synth_k0, i=n - 1, sp_frac=0.00026, htf_dir=-1) == []

    bars_weak_clv = [dict(b) for b in bars]
    bars_weak_clv[-1]["h"] = bars_weak_clv[-1]["c"] + 50.0
    bars_weak_clv[-1]["l"] = bars_weak_clv[-1]["c"] - 300.0
    assert extract_wt_liq_cont_setups_at("BTCUSDT", "1H", 3600, bars_weak_clv, synth_res, i=n - 1, sp_frac=0.00026, htf_dir=-1) == []

    bars_pos_delta = [dict(b) for b in bars]
    bars_pos_delta[-1]["tbv"] = bars_pos_delta[-1]["vol"] * 0.62
    bars_pos_delta[-1]["taker_buy_qvol"] = bars_pos_delta[-1]["qvol"] * 0.62
    assert extract_wt_liq_cont_setups_at("BTCUSDT", "1H", 3600, bars_pos_delta, synth_res, i=n - 1, sp_frac=0.00026, htf_dir=-1) == []

    # 3. Full live integration via evaluate_closed_candidates_v3 + htf_bars + FakeMT5
    monkeypatch.setattr("liquidation_terminal.engine.liq_fp_live_engine.predict_tf_direct_liquidations", lambda b, o, tf_sec, oi_is_coin=True: synth_res)
    now_ts = bars[-1]["close_ts"] + 60
    cands = evaluate_closed_candidates_v3(
        "BTCUSDT", 3600, bars, [b["oi"] for b in bars],
        now_ts=now_ts, sp_bps=2.6, htf_bars=bars_4h, bundle=None, equity_usd=2500.0,
    )
    wt1h = [c for c in cands if c.get("setup_type") == "WT_LIQ_1H_CONT"]
    assert len(wt1h) == 1 and wt1h[0]["trail_rule"] == "CHANDELIER_35"

    fake_mt5 = FakeMT5(equity=2500.0, pos_list=[], ord_list=[], trade_allowed=True, sp_frac=0.00026)
    eng = LiqFpLiveEngine(mt5_mod=fake_mt5, state_path=tmp_path / "wt_1h_state.json", live=True)
    ok, msg = eng.execute_setup(wt1h[0], dry=False, now_ts=now_ts)
    assert ok, msg


def test_live_trade_store_and_persistence_across_restart(tmp_path):
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore

    db_path = tmp_path / "live_trades.db"
    store1 = LiveTradeStore(db_path)
    assert store1.get_execution_enabled() is False

    # Switch armed across browser refresh / re-open
    store1.set_execution_enabled(True, actor="test_ui")
    store_refresh = LiveTradeStore(db_path)
    assert store_refresh.get_execution_enabled() is True

    tid_dry = store1.record_trade_entry(
        trade_key="DRY:BTCUSDT:1H:WT_LIQ_1H_CONT:1795900000",
        mode="DRY", sym="BTCUSDT", mt5_symbol="BTCUSD.pi", tf="1H",
        setup_type="WT_LIQ_1H_CONT", side="short", lots=0.01,
        entry_price=60000.0, sl_price=61200.0, tp_price=54000.0,
        risk_usd=12.0, expected_r=0.45, opened_ts=1795903600,
        trail_rule="CHANDELIER_35", fp_signals=["ABS"], notes="paper test",
    )
    assert tid_dry > 0
    # Idempotent repeat key returns None or existing without duplicating row
    tid_dup = store1.record_trade_entry(
        trade_key="DRY:BTCUSDT:1H:WT_LIQ_1H_CONT:1795900000",
        mode="DRY", sym="BTCUSDT", mt5_symbol="BTCUSD.pi", tf="1H",
        setup_type="WT_LIQ_1H_CONT", side="short", lots=0.01,
        entry_price=60000.0, sl_price=61200.0, tp_price=54000.0,
        risk_usd=12.0, expected_r=0.45, opened_ts=1795903600,
    )
    assert tid_dup == tid_dry

    # Simulate virtual price movement hitting TP cleanly in DRY mode -> closes DRY trade & accrues Dry Sim PnL
    store1.update_open_marks(
        quotes={"BTCUSDT": {"price": 53900.0, "atr14": 400.0, "ts": 1795910000}},
        mt5_positions=[], mt5_orders=[], mt5_deals=[],
    )
    snap = store1.get_dashboard_snapshot()
    assert len(snap["db_trades"]) == 1
    assert snap["db_trades"][0]["status"] == "DRY_CLOSED"
    assert snap["pnl_summary"]["dry_closed_pnl_usd"] > 50.0

    # Simulate fresh PC reboot: switch resets safely OFF, while trades + logs remain persisted!
    store1.append_log("TRADE", "DRY", "DRY_SIGNAL", "Dry TP test log", sym="BTCUSDT", tf="1H", setup_type="WT_LIQ_1H_CONT")
    store_reboot = LiveTradeStore(db_path)
    store_reboot.reset_execution_on_boot()
    assert store_reboot.get_execution_enabled() is False
    snap2 = store_reboot.get_dashboard_snapshot()
    assert len(snap2["db_trades"]) == 1
    assert snap2["pnl_summary"]["dry_closed_pnl_usd"] > 50.0
    assert any(l["event_type"] == "DRY_SIGNAL" for l in snap2["trading_logs"])


def test_sqlite_engine_switch_dry_vs_live_and_pnl_reconciliation(monkeypatch, tmp_path):
    from types import SimpleNamespace
    import liquidation_terminal.engine.liq_fp_live_engine as live_eng
    from liquidation_terminal.engine.liq_fp_live_engine import LiqFpLiveEngine
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore

    class DealFakeMT5(FakeMT5):
        def __init__(self, login=5126976, **kw):
            super().__init__(**kw)
            self._login = login
            self._deals = []

        def account_info(self):
            return SimpleNamespace(login=self._login, currency="USD", balance=self.equity, equity=self.equity, margin_free=self.equity, server="Blueberry-Live")

        def history_deals_get(self, date_from, date_to, **kw):
            return list(self._deals)

    bars_1h = _make_bars(290, base_ts=1_795_000_000, step_s=3600, start_px=60000.0)
    bar_ts_1 = int(bars_1h[-1]["ts"])
    bar_cts_1 = int(bars_1h[-1]["close_ts"])
    fake_mt5 = DealFakeMT5(equity=2500.0, trade_allowed=True, sp_frac=0.00026)
    db_path = tmp_path / "engine.db"
    store = LiveTradeStore(db_path)

    setup_stub = {
        "sym": "BTCUSDT", "mt5_symbol": "BTCUSD.pi", "tf": "1H", "tf_sec": 3600,
        "setup_type": "WT_LIQ_1H_CONT", "order_type": "MARKET", "side": "short",
        "bar_ts": bar_ts_1, "bar_close_ts": bar_cts_1, "close": 58890.0, "ema233": 60500.0,
        "regime": "short", "entry": 58890.0, "sl": 59700.0, "tp": 54840.0,
        "norm": 0.985, "ml_pass": True, "ml_prob": 0.45, "expected_r": 0.45,
        "er_thr": 0.25, "confluence_votes": 5, "total_models": 5, "target_risk_usd": 12.0,
        "trail_rule": "CHANDELIER_35", "fp_signals_aligned": ["ABS"], "status": "READY_SETUP",
        "closed_atr": 350.0,
    }
    monkeypatch.setattr(live_eng, "load_ensemble_v3", lambda: {"version": "liq_fp_ensemble_v3", "exit_mode": "CHANDELIER_35"})
    monkeypatch.setattr(live_eng, "fetch_closed_tf_bars_and_oi", lambda sym, tf_sec, days=50, use_live_rest=True, now_ts=None: (bars_1h, [100000.0] * len(bars_1h)))
    monkeypatch.setattr(
        live_eng, "evaluate_closed_candidates_v3",
        lambda bsym, tf_sec, bars, oi_vals, **kw: ([dict(setup_stub)] if (bsym == "BTCUSDT" and tf_sec == 3600) else []),
    )

    eng = LiqFpLiveEngine(
        mt5_mod=fake_mt5, state_path=tmp_path / "state.json", store=store,
        universe={"BTCUSDT": live_eng.CORE_UNIVERSE["BTCUSDT"]},
        setup_allowlist={"WT_LIQ_TREND_CONT", "WT_LIQ_1H_CONT"},
    )
    # 1. Switch OFF -> DRY_LOG only, zero MT5 order_send!
    st1 = eng.step_once(now_ts=bar_cts_1 + 30)
    assert st1["mode"] == "DRY"
    assert len(fake_mt5.sent_requests) == 0
    assert any(t["mode"] == "DRY" and t["status"] == "DRY_OPEN" for t in store.get_dashboard_snapshot()["db_trades"])

    # 2. Switch ON with wrong account (11808165 FundedNext) -> must NOT crash & must block live order!
    fake_mt5._login = 11808165
    store.set_execution_enabled(True, actor="test")
    setup_stub["bar_ts"] = bar_ts_1 + 3600
    setup_stub["bar_close_ts"] = bar_cts_1 + 3600
    st_wrong = eng.step_once(now_ts=bar_cts_1 + 3630)
    assert len(fake_mt5.sent_requests) == 0
    assert st_wrong["mt5_status"]["account_match"] is False

    # 3. Switch ON on correct Blueberry #5126976 -> punches LIVE order & persists to SQLite, then closes via history_deals_get!
    fake_mt5._login = 5126976
    setup_stub["bar_ts"] = bar_ts_1 + 7200
    setup_stub["bar_close_ts"] = bar_cts_1 + 7200
    st_live = eng.step_once(now_ts=bar_cts_1 + 7230)
    assert st_live["mode"] == "LIVE"
    assert len(fake_mt5.sent_requests) == 1
    live_rows = [t for t in store.get_dashboard_snapshot()["db_trades"] if t["mode"] == "LIVE"]
    assert len(live_rows) == 1 and live_rows[0]["ticket"] == 900001

    # Simulate broker fill & closed deal +$62.50 net profit -> reconciles LIVE CLOSED PnL in SQLite!
    fake_mt5._deals.append(SimpleNamespace(
        position_id=900001, order=900001, entry=1, price=55500.0, profit=63.0, commission=-0.5, swap=0.0,
        time=bar_cts_1 + 10800, magic=live_eng.ENGINE_MAGIC, symbol="BTCUSD.pi",
    ))
    eng2 = LiqFpLiveEngine(
        mt5_mod=fake_mt5, state_path=tmp_path / "state.json", store=LiveTradeStore(db_path),
        universe={"BTCUSDT": live_eng.CORE_UNIVERSE["BTCUSDT"]},
        setup_allowlist={"WT_LIQ_TREND_CONT", "WT_LIQ_1H_CONT"},
    )
    eng2.step_once(now_ts=bar_cts_1 + 10900)
    snap_closed = store.get_dashboard_snapshot()
    closed_live = [t for t in snap_closed["db_trades"] if t["mode"] == "LIVE"]
    assert closed_live[0]["status"] == "CLOSED"
    assert abs(closed_live[0]["realized_pnl_usd"] - 62.5) < 1e-6
    assert abs(snap_closed["pnl_summary"]["live_closed_pnl_usd"] - 62.5) < 1e-6


def test_server_toggle_post_and_single_launcher_smoke(tmp_path):
    import json, re, threading, urllib.error, urllib.request
    import liquidation_terminal.server.inhouse_liq_server as srv_mod
    import start_live_terminal
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore

    store = LiveTradeStore(tmp_path / "srv.db")
    srv_mod.set_live_store(store)
    server = srv_mod.ReusableThreadingHTTPServer(("127.0.0.1", 0), srv_mod.LiqHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        # F-04: Cross-site text/plain or missing-token POST MUST be rejected cleanly (415 / 403)
        bad_ct = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/liq/live-engine/toggle",
            data=json.dumps({"enabled": True}).encode("utf-8"),
            headers={"Content-Type": "text/plain"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as e1:
            urllib.request.urlopen(bad_ct, timeout=5)
        assert e1.value.code == 415

        bad_tok = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/liq/live-engine/toggle",
            data=json.dumps({"enabled": True}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Terminal-Token": "wrong"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as e2:
            urllib.request.urlopen(bad_tok, timeout=5)
        assert e2.value.code == 403
        assert store.get_execution_enabled() is False

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as idx_resp:
            idx_html = idx_resp.read().decode("utf-8")
        m_csrf = re.search(r'<meta name="terminal-csrf" content="([^"]+)"', idx_html)
        assert m_csrf is not None
        csrf_tok = m_csrf.group(1)

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/liq/live-engine/toggle",
            data=json.dumps({"enabled": True, "actor": "test_ui"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Terminal-Token": csrf_tok},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        assert body["ok"] is True and body["execution_enabled"] is True

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/liq/live-engine", timeout=5) as resp2:
            snap = json.loads(resp2.read().decode("utf-8"))
        assert snap["execution_enabled"] is True
        assert "pnl_summary" in snap and "trading_logs" in snap and "db_trades" in snap
    finally:
        server.shutdown()
        server.server_close()

    args = start_live_terminal.build_parser().parse_args(["--port", "3057", "--poll-sec", "60", "--no-browser"])
    assert args.port == 3057 and args.poll_sec == 60 and args.no_browser is True


def test_glm_r065_remediation_gates_and_breakers(tmp_path):
    from liquidation_terminal.engine.liq_fp_live_engine import (
        ENGINE_MAGIC,
        LiqFpLiveEngine,
        check_liq_shelf_clearance,
    )
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.synth_liq_wt import compute_tf_direct_frame
    import os
    import start_live_terminal

    # 1. F-02 / Q-9: Shelf-clearance veto rejects stops inside active same-side liquidation shelf
    ok_bad, msg_bad = check_liq_shelf_clearance(
        "short", entry=60000.0, sl=61000.0, atr14=400.0, spread_px=10.0,
        walls=[{"side": "short", "status": "ACTIVE", "price": 60950.0}],
    )
    assert (not ok_bad) and "PIT21_SHELF_CLEARANCE" in msg_bad
    ok_clr, _ = check_liq_shelf_clearance(
        "short", entry=60000.0, sl=61200.0, atr14=400.0, spread_px=10.0,
        walls=[{"side": "short", "status": "ACTIVE", "price": 60950.0}],
    )
    assert ok_clr

    # 2. F-03 / Q-9: TF-close gating + refreshed ATR + wall-band SL hold in manage_trailing_stops
    pos = SimpleNamespace(
        ticket=992001, symbol="BTCUSD.pi", type=FakeMT5.ORDER_TYPE_SELL,
        volume=0.01, price_open=60000.0, sl=61000.0, tp=55000.0,
        magic=ENGINE_MAGIC, comment="liq_4h_closed",
    )
    fake_mt5 = FakeMT5(equity=2500.0, pos_list=[pos], trade_allowed=True, sp_frac=0.00026)
    eng = LiqFpLiveEngine(mt5_mod=fake_mt5, state_path=tmp_path / "st.json", live=True)
    eng.state.setdefault("pos_trail", {})["992001"] = {
        "orig_sl": 61000.0, "max_r": 0.0, "best_px": 60000.0, "closed_atr": 400.0,
        "last_trail_cts": 1_800_000_000, "tf": "4H", "trail_rule": "CHANDELIER_35",
        "setup_type": "WT_LIQ_TREND_CONT", "symbol": "BTCUSD.pi", "sym": "BTCUSDT",
    }
    # Same bar_close_ts -> must NOT ratchet mid-bar!
    mid_e = eng.manage_trailing_stops(
        tf_quotes={("BTCUSDT", "4H"): {"price": 57500.0, "high": 58000.0, "low": 57000.0, "atr14": 450.0, "bar_close_ts": 1_800_000_000}},
    )
    assert len(mid_e) == 0
    # New TF close with wall sitting inside 0.5*ATR of candidate SL -> Q-9 holds stop
    new_sl_target = 57000.0 + 3.5 * 450.0  # 58575.0
    hold_e = eng.manage_trailing_stops(
        tf_quotes={("BTCUSDT", "4H"): {"price": 57500.0, "high": 58000.0, "low": 57000.0, "atr14": 450.0, "bar_close_ts": 1_800_014_400}},
        mtf_zones_map={"BTCUSDT": {"timeframes": {"4h": {"topShorts": [{"price": new_sl_target + 50.0}]}}}},
    )
    assert len(hold_e) == 0
    assert eng.state["pos_trail"]["992001"]["closed_atr"] == 450.0

    # 3. F-09 Partial close + Q-10 Drawdown/TTL Breakers
    store = LiveTradeStore(tmp_path / "brk.db")
    store.record_trade_entry(
        trade_key="LIVE:BTCUSDT:4H:WT_LIQ_TREND_CONT:1800000000", mode="LIVE",
        sym="BTCUSDT", mt5_symbol="BTCUSD.pi", tf="4H", setup_type="WT_LIQ_TREND_CONT",
        side="short", lots=0.02, entry_price=60000.0, sl_price=61200.0, tp_price=54000.0,
        risk_usd=24.0, expected_r=0.6, opened_ts=1_800_000_000, ticket=777001, order_type="MARKET",
    )
    store.update_open_marks(
        mt5_positions=[{"ticket": 777001, "pnl": 10.0, "sl": 61200.0}],
        mt5_deals=[SimpleNamespace(position_id=777001, order=777001, entry=1, price=59000.0, profit=10.0, commission=-0.1, swap=0.0, time=1_800_003_600)],
        now_ts=1_800_003_600,
    )
    row_after_partial = [t for t in store.get_dashboard_snapshot()["db_trades"] if t["ticket"] == 777001][0]
    assert row_after_partial["status"] == "OPEN"
    assert abs(float(row_after_partial["realized_partial_usd"]) - 9.9) < 1e-6

    store.set_execution_enabled(True, actor="op", now_ts=1_800_000_000)
    store.check_and_enforce_breakers(2500.0, now_ts=1_800_000_100)
    armed, brk = store.check_and_enforce_breakers(2440.0, now_ts=1_800_000_200)  # -2.4% DD -> trips!
    assert (not armed) and brk and "INTRADAY_DD_BREAKER" in brk
    assert store.get_execution_enabled() is False

    # 4. Q-8 Live spread ceiling veto
    wide_mt5 = FakeMT5(equity=2500.0, trade_allowed=True, sp_frac=0.0020)  # 20 bps > 8 bps BTC ceiling
    eng_sp = LiqFpLiveEngine(mt5_mod=wide_mt5, state_path=tmp_path / "sp.json", live=True)
    ok_sp, msg_sp = eng_sp.execute_setup({
        "sym": "BTCUSDT", "mt5_symbol": "BTCUSD.pi", "tf": "4H", "tf_sec": 14400,
        "setup_type": "WT_LIQ_TREND_CONT", "order_type": "MARKET", "side": "short",
        "entry": 60000.0, "sl": 61500.0, "tp": 52500.0, "r_mult": 5.0, "bar_ts": 1_800_000_000,
    }, dry=False, now_ts=1_800_014_500)
    assert (not ok_sp) and "SPREAD_CEILING_EXCEEDED" in msg_sp

    # 5. F-10 Lockfile blocks concurrent alive PID & F-15 OI fallback tracking
    lk = tmp_path / ".terminal_test.lock"
    start_live_terminal.acquire_instance_lock(lk)
    lk.write_text(f"{os.getpid()}\n", encoding="utf-8")
    # Dead PID gets cleaned up cleanly
    lk.write_text("99999999\n", encoding="utf-8")
    start_live_terminal.acquire_instance_lock(lk)
    assert int(lk.read_text().strip()) == os.getpid()
    lk.unlink(missing_ok=True)

    df_oi = compute_tf_direct_frame(_make_bars(10), [0.0] * 10, tf_sec=14400)
    assert float(df_oi["oi_fallback_mask"].mean()) == 1.0


def test_legend_ui_bundle_and_mtf_highlight_handlers():
    from pathlib import Path

    ui_root = Path("liquidation_terminal/ui")
    html = (ui_root / "index.html").read_text(encoding="utf-8")
    css = (ui_root / "dist" / "app.css").read_text(encoding="utf-8")
    js = (ui_root / "dist" / "app.js").read_text(encoding="utf-8")
    tsx_corpus = "\n".join(p.read_text(encoding="utf-8") for p in sorted((ui_root / "src").rglob("*.tsx")))

    assert 'id="root"' in html
    for dom_id in (
        "engineSwitchBtn", "topPnlBadge", "leftToolRail", "hitToastContainer",
        "confPanel", "liveEnginePanel", "liveLiqSection", "liveLiqList",
        "liqSoundBtn", "liqTestSoundBtn", "liqThreshSel", "liqScopeGrp", "bigLiqBanner",
        "sideTabDomBtn", "sideTabWhalesBtn", "liveDomSection", "liveWhalesSection", "liveWhalesList", "whalesToggleBtn", "gexToggleBtn",
        "headerCandleCountdown", "axisCandleCountdown",
    ):
        assert f'id="{dom_id}"' in tsx_corpus
        assert dom_id in js
    assert "#060913" in css and "#00e5a8" in css
    for fn_name in (
        "selectConfluenceZone", "selectTierTimeframe", "selectTierLevel",
        "evaluateLevelHits", "clearLevelHighlights", "playBigLiqChime", "addLiqTapeEvents",
    ):
        assert fn_name in js


def test_step_lock_runner_z96_ema_shelf_and_expanded_universe(tmp_path):
    import numpy as np
    from liquidation_terminal.engine.liq_fp_features import compute_step_lock_runner_sl
    from liquidation_terminal.engine.synth_liq_wt import extract_wt_liq_cont_setups_at, extract_ema_shelf_liq_setups_at
    from liquidation_terminal.engine.liq_fp_live_engine import build_expanded_universe, _resolve_mt5_symbol, SECTOR_CAPS

    # 1. Step-lock progression for a short entry=100, orig_sl=105 (R=5)
    sl_1r, max_r1, best1, ph1 = compute_step_lock_runner_sl("short", 100.0, 105.0, 105.0, 100.0, 1.5, 95.0, 0.0)
    assert abs(sl_1r - 99.75) < 1e-6 and ph1 == "BE_+0.05R" and max_r1 >= 1.0
    sl_3r, max_r3, best3, ph3 = compute_step_lock_runner_sl("short", 100.0, 105.0, sl_1r, best1, 1.5, 85.0, max_r1)
    assert sl_3r <= 92.5 and ph3 in ("LOCK_+1.50R", "STEP_4.0ATR") and max_r3 >= 3.0
    # Uncapped runner trail never loosens SL on pullback
    sl_pb, _, _, _ = compute_step_lock_runner_sl("short", 100.0, 105.0, sl_3r, best3, 1.5, 94.0, max_r3)
    assert sl_pb <= sl_3r + 1e-9

    # 2. WT_LIQ_TREND_CONT Z96 runner_mode=True + EMA_SHELF_LIQ_BOUNCE
    n = 260
    bars = [{"ts": 1700000000 + k * 14400, "o": 100.0, "h": 102.0, "l": 98.0, "c": 99.0, "vol": 1000.0, "qvol": 99000.0, "tbv": 400.0} for k in range(n)]
    bars[-1]["h"] = 104.0
    bars[-1]["l"] = 97.5
    bars[-1]["c"] = 98.0
    synth_res = {
        "wt_hist": np.array([0.5 if k < n - 1 else -0.6 for k in range(n)], dtype=np.float64),
        "e233": np.full(n, 110.0, dtype=np.float64),
        "ema21": np.full(n, 100.0, dtype=np.float64),
        "ema55": np.full(n, 103.5, dtype=np.float64),
        "atr14": np.full(n, 1.2, dtype=np.float64),
        "synth_l_rk": np.full(n, 0.5, dtype=np.float64),
        "synth_s_rk": np.full(n, 0.5, dtype=np.float64),
        "synth_l_z96": np.array([1.8 if k == n - 2 else 0.2 for k in range(n)], dtype=np.float64),
        "synth_s_z96": np.array([1.6 if k == n - 1 else 0.1 for k in range(n)], dtype=np.float64),
    }
    res_wt = extract_wt_liq_cont_setups_at("XRPUSDT", "4H", 14400, bars, synth_res, n - 1, 0.001, runner_mode=True)
    assert len(res_wt) == 1 and res_wt[0]["r_mult"] == 20.0 and res_wt[0]["trail_rule"] == "STEP_LOCK_RUNNER"
    res_ema = extract_ema_shelf_liq_setups_at("XRPUSDT", "4H", 14400, bars, synth_res, n - 1, 0.001, runner_mode=True)
    assert len(res_ema) == 1 and res_ema[0]["setup_type"] == "EMA_SHELF_LIQ_BOUNCE" and res_ema[0]["trail_rule"] == "STEP_LOCK_RUNNER"

    # 3. Expanded universe & multi-broker resolver
    exp = build_expanded_universe()
    assert len(exp) >= 18 and SECTOR_CAPS["COMMODITY"] == 3
    class _StubMt5:
        def symbol_info(self, sym): return object() if sym == "BTCUSD" else None
        def symbol_select(self, sym, flag): return True
    assert _resolve_mt5_symbol(_StubMt5(), exp["BTCUSDT"]) == "BTCUSD"


def test_inhouse_liq_orderflow_overlay_and_tape(monkeypatch, tmp_path):
    from liquidation_terminal.server import inhouse_liq_engine as eng

    # Explicit fixture, not the developer's untracked data/cg-liq directory or network.
    monkeypatch.setattr(eng, "PKG_ROOT", tmp_path / "liquidation_terminal")
    archive = tmp_path / "data" / "cg-liq"
    archive.mkdir(parents=True)
    (archive / "BTC.jsonl").write_text(json.dumps({
        "t": 1_800_000_000_000, "price": 60000, "usd": 120000,
        "asset": "BTC", "venue": "binance", "side": "long", "qtyBase": 2,
    }) + "\n")
    monkeypatch.setattr(eng, "_http_get_json", lambda *a, **k: {"data": []})
    monkeypatch.setattr(eng, "_cg_fetch_decrypted", lambda *a, **k: {})
    tape = eng.fetch_live_liq_tape(sym="ALL", limit=20)
    assert tape["ok"] is True and len(tape["events"]) == 1
    assert tape["longUsd"] == 120000
    assert tape["events"][0]["sym"] == "BTC"


def test_multi_exchange_liq_tape_and_alert_asset(monkeypatch):
    import time
    from pathlib import Path
    from liquidation_terminal.server import inhouse_liq_engine as eng
    from liquidation_terminal.server import inhouse_liq_server as srv

    monkeypatch.setattr(eng, "_GATE_QUANTO_CACHE", {})
    monkeypatch.setattr(eng, "_GATE_QUANTO_TS", 0.0)
    monkeypatch.setattr(eng, "_OKX_CTVAL_CACHE", {})
    monkeypatch.setattr(eng, "_OKX_CTVAL_TS", 0.0)

    now_s = int(time.time()) + 60
    now_ms = str(now_s * 1000)

    def _fake_http(url, *args, **kwargs):
        if "gateio.ws/api/v4/futures/usdt/contracts" in url:
            return [
                {"name": "XAU_USDT", "quanto_multiplier": "0.001"},
                {"name": "BTC_USDT", "quanto_multiplier": "0.0001"},
            ]
        if "gateio.ws/api/v4/futures/usdt/liq_orders" in url:
            return [
                {"contract": "XAU_USDT", "time": now_s, "order_size": 500, "fill_price": "3675.0", "order_price": "3680.0"},
                {"contract": "BTC_USDT", "time": now_s + 1, "order_size": -200, "fill_price": "62000.0", "order_price": "61900.0"},
            ]
        if "okx.com/api/v5/public/instruments" in url:
            return {"data": [{"instId": "XAU-USDT-SWAP", "ctVal": "0.01"}]}
        if "okx.com/api/v5/public/liquidation-orders" in url:
            if "XAU-USDT" in url:
                return {"data": [{"details": [{"instId": "XAU-USDT-SWAP", "side": "buy", "sz": "10", "bkPx": "3676.0", "ts": now_ms}]}]}
            return {"data": []}
        return {"data": []}

    monkeypatch.setattr(eng, "_http_get_json", _fake_http)

    def _fake_cg_dec(url, ttl_s=4.0):
        if "exName=Binance" in url:
            rows = [
                {"exchangeName": "Binance", "originalSymbol": "XAUUSDT", "symbol": "XAU", "price": 3674.5, "amount": 1.2, "volUsd": 4409.4, "side": 1, "turnoverTime": now_s * 1000 + 200},
                {"exchangeName": "Binance", "originalSymbol": "BTCUSDT", "symbol": "BTC", "price": 60800.0, "amount": 0.5, "volUsd": 30400.0, "side": 2, "turnoverTime": now_s * 1000 + 500},
            ]
            if "symbol=XAU" in url:
                rows = [r for r in rows if r["symbol"] == "XAU"]
            return {"list": rows}
        if "exName=Bybit" in url:
            rows = [
                {"exchangeName": "Bybit", "originalSymbol": "BTCUSDT", "symbol": "BTC", "price": 60790.0, "amount": 0.25, "volUsd": 15197.5, "side": 1, "turnoverTime": now_s * 1000 + 300},
            ]
            if "symbol=XAU" in url:
                rows = []
            return {"list": rows}
        return {}

    monkeypatch.setattr(eng, "_cg_fetch_decrypted", _fake_cg_dec)

    all_tape = eng.fetch_live_liq_tape(sym="ALL", limit=50)
    assert all_tape["ok"] is True
    assert all_tape["venues"].get("gate", 0) >= 2
    assert all_tape["venues"].get("okx", 0) >= 1
    assert all_tape["venues"].get("binance", 0) >= 2
    assert all_tape["venues"].get("bybit", 0) >= 1
    bn_btc = [e for e in all_tape["events"] if e["venue"] == "binance" and e["sym"] == "BTC"][0]
    assert bn_btc["side"] == "short"  # CoinGlass side=2 is short liq
    bn_xau = [e for e in all_tape["events"] if e["venue"] == "binance" and e["sym"] == "XAU"][0]
    assert bn_xau["side"] == "long"   # CoinGlass side=1 is long liq

    xau_tape = eng.fetch_live_liq_tape(sym="XAU", limit=50)
    assert xau_tape["ok"] is True
    assert xau_tape["venues"].get("binance", 0) >= 1
    xau_ev = [e for e in xau_tape["events"] if e["venue"] in ("gate", "okx", "binance")]
    assert len(xau_ev) >= 3
    assert all(e["sym"] == "XAU" for e in xau_tape["events"])
    gate_xau = [e for e in xau_ev if e["venue"] == "gate"][0]
    assert gate_xau["side"] == "short"  # order_size > 0 forced buy covers short
    assert abs(gate_xau["usd"] - (500 * 0.001 * 3675.0)) < 1e-3

    # Verify custom alert audio file & multi-venue UI controls exist in React TSX + bundle
    mp3_path = srv.UI_DIR / "assets" / "liq_alert.mp3"
    assert mp3_path.is_file() and mp3_path.stat().st_size > 1000
    tsx_corpus = "\n".join(p.read_text(encoding="utf-8") for p in sorted((srv.UI_DIR / "src").rglob("*.tsx")))
    js = (srv.UI_DIR / "dist" / "app.js").read_text(encoding="utf-8")
    assert 'id="liqVenueGrp"' in tsx_corpus and 'id="liqVenueSummary"' in tsx_corpus
    assert "liqVenueGrp" in js and "liqVenueSummary" in js
    server_src = Path(srv.__file__).read_text(encoding="utf-8")
    assert "/assets/liq_alert.mp3" in server_src


def test_multi_exchange_iceberg_detection_and_ui(monkeypatch):
    import time
    from pathlib import Path
    from liquidation_terminal.server import inhouse_liq_engine as eng
    from liquidation_terminal.server import inhouse_liq_server as srv

    now_ms = int(time.time() * 1000)

    # 1. Episode clustering rejects single block dominance (>45%) and catches reload vs uniform split
    trades = [
        {"t": now_ms - 5000 + i * 250, "price": 3650.0, "qty": 1.0, "side": "buy"}
        for i in range(6)
    ] + [
        # Single giant block + 4 tiny dust prints at 3670.0 -> rejected (>45% max clip)
        {"t": now_ms - 4000, "price": 3670.0, "qty": 20.0, "side": "sell"},
        {"t": now_ms - 3500, "price": 3670.0, "qty": 0.05, "side": "sell"},
        {"t": now_ms - 3000, "price": 3670.0, "qty": 0.05, "side": "sell"},
        {"t": now_ms - 2500, "price": 3670.0, "qty": 0.05, "side": "sell"},
        {"t": now_ms - 2000, "price": 3670.0, "qty": 0.05, "side": "sell"},
    ]
    eps = eng.detect_iceberg_episodes(
        trades,
        venue="binance",
        sym="XAU",
        bin_step=0.5,
        depth_map={("buy", 3650.0): 6000.0},
        min_usd=5000.0,
        now_ms=now_ms,
    )
    assert len(eps) == 1
    assert eps[0]["side"] == "buy"
    assert eps[0]["fills"] == 6
    assert eps[0]["kind"] == "RELOAD"
    assert eps[0]["hiddenMult"] >= 3.0
    assert eps[0]["status"] == "ACTIVE"

    # 2. Full multi-exchange fetch_live_icebergs aggregation across Binance, OKX, Bybit, Gate.io
    monkeypatch.setattr(eng, "_GATE_QUANTO_CACHE", {"XAU_USDT": 0.001})
    monkeypatch.setattr(eng, "_GATE_QUANTO_TS", time.time())
    monkeypatch.setattr(eng, "_OKX_CTVAL_CACHE", {"XAU-USDT-SWAP": 0.01})
    monkeypatch.setattr(eng, "_OKX_CTVAL_TS", time.time())

    def _fake_http(url, *args, **kwargs):
        if "fapi.binance.com/fapi/v1/aggTrades" in url:
            return [{"p": "3650.0", "q": "0.8", "T": now_ms - 1000 + i * 100, "m": True} for i in range(6)]
        if "fapi.binance.com/fapi/v1/depth" in url:
            return {"bids": [["3650.0", "2.0"]], "asks": [["3651.0", "2.0"]]}
        if "okx.com/api/v5/market/trades" in url:
            return {"data": [{"px": "3652.0", "sz": "80", "side": "buy", "ts": str(now_ms - 900 + i * 100)} for i in range(6)]}
        if "okx.com/api/v5/market/books" in url:
            return {"data": [{"bids": [["3651.0", "200"]], "asks": [["3652.0", "200"]]}]}
        if "api.bybit.com/v5/market/recent-trade" in url:
            return {"result": {"list": [{"price": "3649.5", "size": "0.8", "side": "Sell", "time": str(now_ms - 800 + i * 100)} for i in range(6)]}}
        if "api.bybit.com/v5/market/orderbook" in url:
            return {"result": {"b": [["3649.5", "2.0"]], "a": [["3650.5", "2.0"]]}}
        if "gateio.ws/api/v4/futures/usdt/trades" in url:
            t_sec = (now_ms - 700) / 1000.0
            return [{"price": "3650.5", "size": -800, "create_time": t_sec + i * 0.1} for i in range(6)]
        if "gateio.ws/api/v4/futures/usdt/order_book" in url:
            return {"bids": [{"p": "3650.5", "s": 1000}], "asks": [{"p": "3651.5", "s": 1000}]}
        return {}

    monkeypatch.setattr(eng, "_http_get_json", _fake_http)
    res = eng.fetch_live_icebergs(sym="XAU", limit=50, min_usd=5000.0)
    assert res["ok"] is True
    assert res["count"] >= 4
    assert res["available"] is True and res["degraded"] is False
    assert set(res["venues"].keys()) == {"binance", "okx", "bybit", "gate"}
    okx_sell = [e for e in res["events"] if e["venue"] == "okx"][0]
    assert okx_sell["side"] == "sell"
    bn_buy = [e for e in res["events"] if e["venue"] == "binance"][0]
    assert bn_buy["side"] == "buy"

    # 3. Verify server route + React TSX UI controls
    tsx_corpus = "\n".join(p.read_text(encoding="utf-8") for p in sorted((srv.UI_DIR / "src").rglob("*.tsx")))
    js = (srv.UI_DIR / "dist" / "app.js").read_text(encoding="utf-8")
    server_src = Path(srv.__file__).read_text(encoding="utf-8")
    for route in ("/api/liq/icebergs", "/api/liq/dom", "/api/liq/deep-trades", "/api/liq/gex", "/api/liq/whales"):
        assert route in server_src
    for dom_id in ("iceBtn", "sideTabLiqBtn", "sideTabIceBtn", "liveIceSection", "liveIceList", "iceVenueGrp", "iceThreshSel", "bigIceBanner"):
        assert f'id="{dom_id}"' in tsx_corpus
        assert dom_id in js
    assert "ingestRealtimeIcebergTrade" in js and "switchSideTab" in js


def test_live_dom_deep_trades_and_gex_endpoints(monkeypatch):
    import liquidation_terminal.server.inhouse_liq_engine as eng

    def _fake_multi_market(sym_u="BTC", need_trades=True, need_depth=True):
        return {
            "midPrice": 60050.0,
            "binStep": 100.0,
            "rawBooks": {
                "binance": {"buy": [(60000.0, 4.16, 250000.0), (59900.0, 3.0, 180000.0)], "sell": [(60100.0, 3.49, 210000.0), (60200.0, 5.31, 320000.0)]},
                "okx": {"buy": [(60000.0, 1.5, 90000.0)], "sell": [(60100.0, 2.0, 120000.0)]},
                "bybit": {"buy": [(60000.0, 1.0, 60000.0)], "sell": [(60100.0, 1.33, 80000.0)]},
                "gate": {"buy": [], "sell": []},
            },
            "depthMaps": {
                "binance": {("buy", 60000.0): 250000.0, ("sell", 60100.0): 210000.0},
                "okx": {("buy", 60000.0): 90000.0, ("sell", 60100.0): 120000.0},
                "bybit": {("buy", 60000.0): 60000.0, ("sell", 60100.0): 80000.0},
                "gate": {},
            },
            "venueTrades": {
                "binance": [{"t": 1700000001000, "price": 60100.0, "qty": 1.2, "side": "buy"}],
                "okx": [{"t": 1700000002000, "price": 60000.0, "qty": 0.9, "side": "sell"}],
                "bybit": [],
                "gate": [],
            },
        }

    monkeypatch.setattr(eng, "_fetch_multi_venue_market_data", _fake_multi_market)
    dom = eng.fetch_live_dom_snapshot(sym="BTC", levels=10)
    assert dom["ok"] is True
    assert dom["bestBid"] == 60000.0
    assert dom["bestAsk"] == 60100.0
    assert dom["bidTotalUsd"] == 580000.0
    assert dom["askTotalUsd"] == 730000.0
    assert len(dom["bids"]) >= 2 and len(dom["asks"]) >= 2

    deep = eng.fetch_live_deep_trades(sym="BTC", limit=20, min_usd=10000.0)
    assert deep["ok"] is True
    assert deep["count"] == 2
    assert deep["events"][0]["tag"] in {"ABSORBED", "SWEEP", "BLOCK"}

    from datetime import datetime, timedelta, timezone
    exp_tok = (datetime.now(timezone.utc) + timedelta(days=10)).strftime("%d%b%y").upper()

    def _fake_gex_http(url, *args, **kwargs):
        if "deribit.com" in url:
            return {
                "result": [
                    {"instrument_name": f"BTC-{exp_tok}-62000-C", "underlying_price": 60000.0, "open_interest": 2500.0, "mark_iv": 55.0},
                    {"instrument_name": f"BTC-{exp_tok}-61000-C", "underlying_price": 60000.0, "open_interest": 1400.0, "mark_iv": 54.0},
                    {"instrument_name": f"BTC-{exp_tok}-60000-C", "underlying_price": 60000.0, "open_interest": 900.0, "mark_iv": 54.0},
                    {"instrument_name": f"BTC-{exp_tok}-59000-C", "underlying_price": 60000.0, "open_interest": 300.0, "mark_iv": 56.0},
                    {"instrument_name": f"BTC-{exp_tok}-58000-P", "underlying_price": 60000.0, "open_interest": 2100.0, "mark_iv": 58.0},
                    {"instrument_name": f"BTC-{exp_tok}-59000-P", "underlying_price": 60000.0, "open_interest": 1300.0, "mark_iv": 56.0},
                    {"instrument_name": f"BTC-{exp_tok}-60000-P", "underlying_price": 60000.0, "open_interest": 1200.0, "mark_iv": 54.0},
                    {"instrument_name": f"BTC-{exp_tok}-61000-P", "underlying_price": 60000.0, "open_interest": 400.0, "mark_iv": 55.0},
                ]
            }
        return {"retCode": 0, "result": {"list": []}}

    monkeypatch.setattr(eng, "_http_get_json", _fake_gex_http)
    gex = eng.fetch_live_gex_levels(sym="BTC")
    assert gex["ok"] is True
    assert gex["available"] is True
    assert gex["p1Price"] == 62000.0
    assert gex["n1Price"] == 58000.0
    assert gex["gammaFlipPrice"] is not None
    assert gex["oneDMax"] > gex["spot"] > gex["oneDMin"]
    assert len(gex["strikes"]) == 5


def test_gex_expiry_parser_locale_and_one_d_move_fallback(monkeypatch):
    """GEX hardening: locale-proof expiry tokens + near-dated 1D implied-move ladder."""
    import liquidation_terminal.server.inhouse_liq_engine as eng
    from datetime import datetime, timedelta, timezone

    # 1. Locale-proof expiry parser: upper/title month, 1-digit day, rejects junk.
    base = int(datetime(2024, 12, 27, 8, 0, tzinfo=timezone.utc).timestamp() * 1000)
    assert eng._parse_option_expiry_ms("27DEC24") == base
    assert eng._parse_option_expiry_ms("27Dec24") == base
    assert eng._parse_option_expiry_ms("27dec24") == base
    assert eng._parse_option_expiry_ms("3DEC26") == int(datetime(2026, 12, 3, 8, 0, tzinfo=timezone.utc).timestamp() * 1000)
    assert eng._parse_option_expiry_ms("garbage") is None
    assert eng._parse_option_expiry_ms("99XXX99") is None

    # 2. Monthly-only chain: no legs inside the +/-6% / 14d ATM band, so the 1D move
    #    must come from the <=30d OI-weighted IV band (~0.40), NOT the all-leg median
    #    (~0.60) which would overstate the 1D implied move by ~50%.
    exp_near = (datetime.now(timezone.utc) + timedelta(days=25)).strftime("%d%b%y").upper()
    exp_far = (datetime.now(timezone.utc) + timedelta(days=85)).strftime("%d%b%y").upper()

    def _fake_monthly_gex(url, *args, **kwargs):
        if "deribit.com" in url:
            rows = []
            for tok, iv_pct in ((exp_near, 40.0), (exp_far, 80.0)):
                for k, oi in ((50000.0, 400.0), (55000.0, 300.0), (70000.0, 500.0), (75000.0, 350.0)):
                    rows.append({"instrument_name": f"BTC-{tok}-{int(k)}-C", "underlying_price": 60000.0,
                                 "open_interest": oi, "mark_iv": iv_pct})
                    rows.append({"instrument_name": f"BTC-{tok}-{int(k)}-P", "underlying_price": 60000.0,
                                 "open_interest": oi * 0.8, "mark_iv": iv_pct})
            return {"result": rows}
        return {"retCode": 0, "result": {"list": []}}

    monkeypatch.setattr(eng, "_http_get_json", _fake_monthly_gex)
    gex = eng.fetch_live_gex_levels(sym="BTC")
    assert gex["ok"] is True and gex["available"] is True
    spot = float(gex["spot"])
    near_band_move = spot * (0.40 / math.sqrt(365.0))
    median_move = spot * (0.60 / math.sqrt(365.0))
    up_move = float(gex["oneDMax"]) - spot
    assert abs(up_move - near_band_move) < 0.02 * near_band_move, (
        f"1D move {up_move:.1f} must track the <=30d band ({near_band_move:.1f}), not the 90d median ({median_move:.1f})"
    )


def test_statistical_deep_trade_mad_and_sweep_clustering(monkeypatch):
    import liquidation_terminal.server.inhouse_liq_engine as eng

    base_t = 1700000100000
    retail_trades = [
        {"t": base_t + i * 3200, "price": 60000.0 + (i % 3) * 5.0, "qty": 0.03 + (i % 4) * 0.01, "side": "sell" if i % 2 == 0 else "buy"}
        for i in range(24)
    ]
    # Sub-institutional $18K isolated print (should be suppressed by BTC $75K floor + MAD tail gate)
    small_outlier = [{"t": base_t + 90000, "price": 60010.0, "qty": 0.30, "side": "sell"}]
    # True 3-tick aggressive BUY sweep (passive ask fills within 450ms spanning 60010 -> 60040)
    sweep_burst = [
        {"t": base_t + 120000, "price": 60010.0, "qty": 1.0, "side": "sell"},
        {"t": base_t + 120180, "price": 60025.0, "qty": 1.1, "side": "sell"},
        {"t": base_t + 120420, "price": 60040.0, "qty": 1.0, "side": "sell"},
    ]

    def _fake_stat_market(sym_u="BTC", need_trades=True, need_depth=True):
        return {
            "midPrice": 60020.0,
            "binStep": 100.0,
            "rawBooks": {"binance": {"buy": [], "sell": []}, "okx": {"buy": [], "sell": []}, "bybit": {"buy": [], "sell": []}, "gate": {"buy": [], "sell": []}},
            "depthMaps": {"binance": {("sell", 60000.0): 250000.0}, "okx": {}, "bybit": {}, "gate": {}},
            "venueTrades": {
                "binance": retail_trades + small_outlier + sweep_burst,
                "okx": [],
                "bybit": [],
                "gate": [],
            },
        }

    monkeypatch.setattr(eng, "_fetch_multi_venue_market_data", _fake_stat_market)
    res = eng.fetch_live_deep_trades(sym="BTC", limit=50, min_usd=25000.0)
    assert res["ok"] is True
    assert res["effectiveMinUsd"] == 75000.0
    assert res["medianFillUsd"] < 4000.0
    assert res["p95FillUsd"] > 0.0
    assert res["count"] == 1
    ev = res["events"][0]
    assert ev["side"] == "buy"
    assert ev["ticksCount"] == 3
    assert ev["usd"] > 180000.0
    assert ev["zScore"] >= 2.20
    assert ev["pctRank"] >= 95.0
    assert ev["instTier"] in {"INST", "WHALE", "MEGA"}
    assert ev["tag"] == "SWEEP"

    # Verify UI build identifiers exist in React sources & bubbles are completely removed
    from pathlib import Path
    src_dir = Path(eng.__file__).resolve().parents[1] / "ui" / "src"
    tsx_corpus = "\n".join(p.read_text(encoding="utf-8") for p in sorted(src_dir.rglob("*.tsx")))
    ts_corpus = "\n".join(p.read_text(encoding="utf-8") for p in sorted(src_dir.rglob("*.ts*")))
    assert 'id="whalesThreshSel"' in tsx_corpus
    assert 'id="sideTabWhalesBtn"' in tsx_corpus
    assert 'id="liveWhalesSection"' in tsx_corpus
    assert 'id="liveWhalesList"' in tsx_corpus
    assert 'id="heatPaletteBtn"' in tsx_corpus
    assert "DeepTradesTopPrimitive" not in ts_corpus
    assert "Toggle Deep Trades Whale Bubbles" not in ts_corpus


def test_hyperliquid_whales_tracker_and_named_fallback(monkeypatch, tmp_path):
    """Verify named vs wallet-address fallback, custom Hyperdash wallet tracking & xyz coin mapping."""
    import liquidation_terminal.server.inhouse_whale_tracker as wt

    addr_named = "0x1111111111111111111111111111111111111111"
    addr_anon = "0x2222222222222222222222222222222222222222"
    addr_custom = "0x3333333333333333333333333333333333333333"

    cache_file = tmp_path / "hl_lb.json"
    monkeypatch.setattr(wt, "_LB_MEMORY", {"fetchedAt": 0.0, "wallets": []})

    def fake_get(url: str, timeout: float = 20.0):
        assert "leaderboard" in url
        return {
            "leaderboardRows": [
                {
                    "ethAddress": addr_named,
                    "displayName": "MegaWhaleAlpha",
                    "accountValue": "25000000",
                    "windowPerformances": [
                        ["day", {"pnl": "120000", "vlm": "50000000"}],
                        ["month", {"pnl": "2200000", "vlm": "400000000"}],
                        ["allTime", {"pnl": "15000000", "vlm": "1000000000"}],
                    ],
                },
                {
                    "ethAddress": addr_anon,
                    "displayName": "",
                    "accountValue": "18000000",
                    "windowPerformances": [
                        ["day", {"pnl": "-40000", "vlm": "30000000"}],
                        ["month", {"pnl": "900000", "vlm": "180000000"}],
                        ["allTime", {"pnl": "5000000", "vlm": "900000000"}],
                    ],
                },
            ]
        }

    def fake_post(payload: dict, timeout: float = 7.0):
        tp = payload.get("type")
        if tp == "allMids":
            if payload.get("dex") == "xyz":
                return {"xyz:GOLD": "3650.0"}
            return {"BTC": "60000.0"}
        u = str(payload.get("user") or "").lower()
        dex = str(payload.get("dex") or "main")
        if tp == "frontendOpenOrders":
            if u == addr_named and dex == "main":
                return [{
                    "coin": "BTC", "side": "B", "limitPx": "58000.0", "sz": "20.0", "origSz": "20.0",
                    "orderType": "Limit", "reduceOnly": False, "isTrigger": False, "triggerPx": "0.0",
                    "isPositionTpsl": False, "oid": 101, "timestamp": 1700000001000,
                }]
            if u == addr_anon and dex == "main":
                return [{
                    "coin": "BTC", "side": "A", "limitPx": "61500.0", "sz": "10.0", "origSz": "10.0",
                    "orderType": "Limit", "reduceOnly": False, "isTrigger": False, "triggerPx": "0.0",
                    "isPositionTpsl": False, "oid": 102, "timestamp": 1700000002000,
                }]
            if u == addr_custom and dex == "xyz":
                return [{
                    "coin": "xyz:GOLD", "side": "A", "limitPx": "3680.0", "sz": "50.0", "origSz": "50.0",
                    "orderType": "Limit", "reduceOnly": False, "isTrigger": False, "triggerPx": "0.0",
                    "isPositionTpsl": False, "oid": 103, "timestamp": 1700000003000,
                }]
            return []
        if tp == "clearinghouseState":
            if u == addr_named and dex == "main":
                return {
                    "marginSummary": {"accountValue": "25500000"},
                    "assetPositions": [{"position": {
                        "coin": "BTC", "szi": "15.0", "positionValue": "900000.0",
                        "entryPx": "59000.0", "liquidationPx": "51200.0", "unrealizedPnl": "15000.0",
                        "leverage": {"type": "cross", "value": 10},
                    }}],
                }
            return {"marginSummary": {"accountValue": "18000000"}, "assetPositions": []}
        raise AssertionError(f"Unexpected info payload: {payload}")

    monkeypatch.setattr(wt, "_http_get_json", fake_get)
    monkeypatch.setattr(wt, "_http_post_info", fake_post)

    res_btc = wt.fetch_live_whale_orders(sym="BTC", scope="sym", min_usd=25000.0, cache_path=cache_file)
    assert res_btc["ok"] is True
    assert res_btc["hlCoin"] == "BTC"
    assert res_btc["count"] == 2
    by_addr = {o["address"]: o for o in res_btc["orders"]}
    assert by_addr[addr_named]["hasName"] is True
    assert by_addr[addr_named]["displayName"] == "MegaWhaleAlpha"
    assert by_addr[addr_named]["styleTag"] == "DIR"
    assert by_addr[addr_named]["posSide"] == "long"
    assert by_addr[addr_named]["posLiqPx"] == 51200.0
    assert by_addr[addr_anon]["hasName"] is False
    assert by_addr[addr_anon]["displayName"] == "0x2222…2222"
    assert by_addr[addr_anon]["hyperdashUrl"] == f"https://hyperdash.com/trader/{addr_anon}"

    res_named_only = wt.fetch_live_whale_orders(sym="BTC", scope="sym", named_only=True, cache_path=cache_file)
    assert all(o["hasName"] for o in res_named_only["orders"])

    res_xau = wt.fetch_live_whale_orders(
        sym="XAU",
        scope="sym",
        min_usd=25000.0,
        custom_raw=f"{addr_custom}:GoldWhaleX",
        cache_path=cache_file,
    )
    assert res_xau["hlCoin"] == "xyz:GOLD"
    assert res_xau["dex"] == "xyz"
    assert any(o["displayName"] == "GoldWhaleX" and o["sym"] == "XAU" and o["usd"] == 184000.0 for o in res_xau["orders"])


def test_whale_smart_money_tier_and_directional_scale_out_vs_mm(monkeypatch, tmp_path):
    import liquidation_terminal.server.inhouse_whale_tracker as wt

    monkeypatch.setattr(wt, "_LB_MEMORY", {"fetchedAt": 0.0, "wallets": []})
    cache_file = tmp_path / "hl_lb_smart.json"
    addr_smart = "0xaaaa00000000000000000000000000000000aaaa"
    addr_degen = "0xbbbb00000000000000000000000000000000bbbb"

    # Extended HIP-3 mappings
    assert wt.resolve_hl_coin("COPPER") == ("xyz:COPPER", "xyz")
    assert wt.resolve_hl_coin("XPD") == ("xyz:PALLADIUM", "xyz")
    assert wt.normalize_terminal_sym("xyz:COPPER") == "COPPER"

    def fake_get(url: str, timeout: float = 20.0):
        return {
            "leaderboardRows": [
                {
                    "ethAddress": addr_smart,
                    "displayName": "SmartApexFund",
                    "accountValue": "12000000",
                    "windowPerformances": [
                        ["day", {"pnl": "90000", "vlm": "25000000", "roi": "0.008"}],
                        ["allTime", {"pnl": "9500000", "vlm": "800000000", "roi": "0.79"}],
                    ],
                },
                {
                    "ethAddress": addr_degen,
                    "displayName": "UnprofitableGrid",
                    "accountValue": "4000000",
                    "windowPerformances": [
                        ["day", {"pnl": "-80000", "vlm": "60000000", "roi": "-0.02"}],
                        ["allTime", {"pnl": "-3500000", "vlm": "900000000", "roi": "-0.45"}],
                    ],
                },
            ]
        }

    def fake_post(payload: dict, timeout: float = 7.0):
        tp = payload.get("type")
        if tp == "allMids":
            return {"BTC": "90000.0"}
        u = str(payload.get("user") or "").lower()
        if tp == "frontendOpenOrders":
            if u == addr_smart:
                # Conviction whale: $9M BTC long position with 1 wide dip buy @ 88,000 and 1 wide TP limit @ 94,000 (~6.8% spread)
                return [
                    {"coin": "BTC", "side": "B", "limitPx": "88000.0", "sz": "10.0", "origSz": "10.0", "oid": 1, "reduceOnly": False, "isTrigger": False, "isPositionTpsl": False},
                    {"coin": "BTC", "side": "A", "limitPx": "94000.0", "sz": "5.0", "origSz": "5.0", "oid": 2, "reduceOnly": False, "isTrigger": False, "isPositionTpsl": False},
                ]
            if u == addr_degen:
                # Tight 2-sided MM ladder without dominant net position
                return [
                    {"coin": "BTC", "side": "B", "limitPx": "89950.0", "sz": "5.0", "origSz": "5.0", "oid": 3, "reduceOnly": False, "isTrigger": False, "isPositionTpsl": False},
                    {"coin": "BTC", "side": "A", "limitPx": "90050.0", "sz": "5.0", "origSz": "5.0", "oid": 4, "reduceOnly": False, "isTrigger": False, "isPositionTpsl": False},
                ]
            return []
        if tp == "clearinghouseState":
            if u == addr_smart:
                return {
                    "marginSummary": {"accountValue": "12000000", "totalMarginUsed": "2400000", "totalNtlPos": "9000000"},
                    "assetPositions": [{"position": {"coin": "BTC", "szi": "100.0", "positionValue": "9000000.0", "entryPx": "87000.0", "liquidationPx": "65000.0", "unrealizedPnl": "300000.0", "leverage": 5}}],
                }
            if u == addr_degen:
                return {"marginSummary": {"accountValue": "4000000", "totalMarginUsed": "200000", "totalNtlPos": "0"}, "assetPositions": []}
            return {"marginSummary": {"accountValue": "1000000"}, "assetPositions": []}
        raise AssertionError(f"Unexpected payload: {payload}")

    monkeypatch.setattr(wt, "_http_get_json", fake_get)
    monkeypatch.setattr(wt, "_http_post_info", fake_post)

    res_all = wt.fetch_live_whale_orders(sym="BTC", scope="sym", min_usd=25000.0, cache_path=cache_file)
    smart_ords = [o for o in res_all["orders"] if o["address"] == addr_smart]
    degen_ords = [o for o in res_all["orders"] if o["address"] == addr_degen]
    assert len(smart_ords) == 2
    assert all(o["styleTag"] == "DIR" and o["isSmartMoney"] is True and o["tierTag"] == "APEX" for o in smart_ords)
    assert smart_ords[0]["marginUsedPct"] == 20.0
    assert smart_ords[0]["effLeverage"] == 0.75
    assert all(o["styleTag"] == "MM" and o["tierTag"] == "DEGEN" for o in degen_ords)

    res_smart = wt.fetch_live_whale_orders(sym="BTC", scope="sym", min_usd=25000.0, smart_only=True, cache_path=cache_file)
    assert all(o["address"] != addr_degen and o["styleTag"] == "DIR" for o in res_smart["orders"])


def test_sub_dollar_causal_leverage_pool_and_crossed_dom_spread(monkeypatch):
    import numpy as np
    from liquidation_terminal.engine.synth_liq_orderflow import build_causal_leverage_pool
    import liquidation_terminal.server.inhouse_liq_engine as eng

    # Sub-$1 coin (e.g. DOGE @ $0.18) must produce positive swept pool values on sharp drops rather than collapsing to $1.0 floor
    n = 40
    o = np.full(n, 0.20)
    h = np.full(n, 0.205)
    l = np.full(n, 0.198)
    c = np.full(n, 0.20)
    qv = np.full(n, 5_000_000.0)
    oi = np.full(n, 50_000_000.0)
    l[-1] = 0.165
    c[-1] = 0.170
    sim_l, sim_s = build_causal_leverage_pool(o, h, l, c, qv, oi)
    assert sim_l[-1] > 0.0

    # Cross-venue DOM snapshot with Venue A bid ($100.05) > Venue B ask ($100.02) must never emit negative spreadBps
    monkeypatch.setattr(
        eng,
        "_fetch_multi_venue_market_data",
        lambda sym, need_trades=False, need_depth=True: {
            "binStep": 0.01,
            "midPrice": 100.03,
            "rawBooks": {
                "binance": {"buy": [(100.05, 10.0, 1000.5)], "sell": [(100.07, 10.0, 1000.7)]},
                "okx": {"buy": [(100.00, 10.0, 1000.0)], "sell": [(100.02, 10.0, 1000.2)]},
            },
            "venueTrades": {},
            "depthMaps": {},
        },
    )
    dom = eng.fetch_live_dom_snapshot("SOL", levels=10)
    assert dom["spreadBps"] >= 0.0
    assert dom["bestBid"] < dom["bestAsk"]
    assert all(b["price"] < a["price"] for b in dom["bids"] for a in dom["asks"])

    # Basis-skewed FX book (Kraken spot 1.0785/1.0786 vs HL perp 1.0842/1.0845) must stay uncrossed
    monkeypatch.setattr(
        eng,
        "_fetch_multi_venue_market_data",
        lambda sym, need_trades=False, need_depth=True: {
            "binStep": 0.0005,
            "midPrice": 1.07855,
            "rawBooks": {
                "kraken": {"buy": [(1.0785, 50000.0, 53925.0)], "sell": [(1.0786, 50000.0, 53930.0)]},
                "hyperliquid": {"buy": [(1.0842, 40000.0, 43368.0)], "sell": [(1.0845, 40000.0, 43380.0)]},
            },
            "venueTrades": {},
            "depthMaps": {},
        },
    )
    fx_dom = eng.fetch_live_dom_snapshot("EURUSD", levels=10)
    assert fx_dom["spreadBps"] >= 0.0
    assert fx_dom["bestBid"] == 1.0785 and fx_dom["bestAsk"] == 1.0786
    assert all(b["price"] < a["price"] for b in fx_dom["bids"] for a in fx_dom["asks"])












