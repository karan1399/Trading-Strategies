"""Unit & integration tests for 4H OI-Trap shadow lane (OI_TRAP_DRY) and HyperliquidInstTracker."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from coinglass_live_3058.engine import (
    CG3058Engine,
    OI_TRAP_MODEL,
    OI_TRAP_OI1D_MIN_PCT,
    OI_TRAP_TP_R,
    evaluate_oi_trap_short,
)
from coinglass_live_3058.inst_tracker import HLP_PARENT_VAULT, HyperliquidInstTracker
from coinglass_live_3058.server import make_handler
from coinglass_live_3058.store import CG3058Store, OI_TRAP_MAX_CONC, OI_TRAP_MAX_HOLD_SEC, is_fixed_exit_signal_key


def _make_h4_oi_trap_bars(n: int = 290, *, drop_pct: float = 0.025, below_sma: bool = False, base_ts: int = 1_750_000_000) -> list[dict]:
    """Build deterministic closed 4H bars that trigger (or skip) OI-Trap short on the final bar."""
    bars = []
    for i in range(n - 1):
        px = 100.0 if not below_sma else 120.0
        bars.append({"time": base_ts + i * 14400, "open": px, "high": px * 1.01, "low": px * 0.99, "close": px, "qvol": 2_000_000.0})
    # Last closed bar: elevated above SMA275 (if not below_sma), red close below prior 3-bar low
    if not below_sma:
        for k in range(n - 7, n - 1):
            bars[k]["open"] = 105.0
            bars[k]["high"] = 106.0
            bars[k]["low"] = 104.5
            bars[k]["close"] = 105.2
        ep = 104.5 * (1.0 - drop_pct)
        bars.append({"time": base_ts + (n - 1) * 14400, "open": 105.0, "high": 105.3, "low": ep - 0.1, "close": ep, "qvol": 3_000_000.0})
    else:
        for k in range(n - 7, n - 1):
            bars[k]["open"] = 95.0
            bars[k]["high"] = 96.0
            bars[k]["low"] = 94.5
            bars[k]["close"] = 95.2
        ep = 94.5 * (1.0 - drop_pct)
        bars.append({"time": base_ts + (n - 1) * 14400, "open": 95.0, "high": 95.3, "low": ep - 0.1, "close": ep, "qvol": 3_000_000.0})
    return bars


def test_evaluate_oi_trap_short_rules_and_fail_closed() -> None:
    bars = _make_h4_oi_trap_bars()
    now_ts = int(bars[-1]["time"]) + 14401

    # Without oi_c1d_pct -> pre-trigger set, confirmed None (fail-closed)
    pre = evaluate_oi_trap_short("SOL", bars, qvol24_usd=30_000_000.0, now_ts=now_ts)
    assert pre["oi_trap_raw_trigger"] is not None
    assert pre["oi_trap_confirmed"] is None

    # oi_c1d_pct < 8.0% -> rejected
    low_oi = evaluate_oi_trap_short("SOL", bars, oi_c1d_pct=OI_TRAP_OI1D_MIN_PCT - 0.1, qvol24_usd=30_000_000.0, now_ts=now_ts)
    assert low_oi["oi_trap_confirmed"] is None

    # Valid trigger with oi_c1d_pct >= 8.0%
    ok = evaluate_oi_trap_short("SOL", bars, oi_c1d_pct=9.4, qvol24_usd=30_000_000.0, now_ts=now_ts)
    c = ok["oi_trap_confirmed"]
    assert c is not None
    assert c["model"] == OI_TRAP_MODEL
    assert c["side"] == "short"
    assert c["tp_r"] == OI_TRAP_TP_R
    assert c["oi1d_pct"] == 9.4
    assert 1.5 <= c["sl_pct"] <= 8.0
    assert abs((c["entry_px"] - c["tp_px"]) - 3.0 * (c["sl_px"] - c["entry_px"])) < 1e-6

    # Below SMA275 -> rejected even with high OI
    bars_blw = _make_h4_oi_trap_bars(below_sma=True)
    blw = evaluate_oi_trap_short("SOL", bars_blw, oi_c1d_pct=15.0, qvol24_usd=30_000_000.0, now_ts=int(bars_blw[-1]["time"]) + 14401)
    assert blw["oi_trap_raw_trigger"] is None
    assert blw["oi_trap_confirmed"] is None

    # Low liquidity -> rejected
    liq_fail = evaluate_oi_trap_short("SOL", bars, oi_c1d_pct=12.0, qvol24_usd=1_000_000.0, now_ts=now_ts)
    assert liq_fail["oi_trap_confirmed"] is None

    # Unclosed forming bar excluded strictly
    forming = evaluate_oi_trap_short("SOL", bars, oi_c1d_pct=12.0, qvol24_usd=30_000_000.0, now_ts=int(bars[-1]["time"]) + 14399)
    assert forming["oi_trap_confirmed"] is None

    # Fixed-exit prefix recognized
    assert is_fixed_exit_signal_key("OI_TRAP:SOL:short:1750000000") is True


def test_oi_trap_store_lifecycle_cap_and_isolation(tmp_path: Path) -> None:
    st = CG3058Store(tmp_path / "oi_trap.db")
    eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
    try:
        bars = _make_h4_oi_trap_bars()
        confirm_ts = int(bars[-1]["time"])
        cfm = evaluate_oi_trap_short("SOL", bars, oi_c1d_pct=10.2, qvol24_usd=40_000_000.0, now_ts=confirm_ts + 14401)["oi_trap_confirmed"]
        assert cfm is not None
        eng._maybe_dispatch_oi_trap({"oi_trap_confirmed": cfm, "last_bar_ts": confirm_ts + 12600}, {"sym": "SOL"})
        # Duplicate confirm_ts ignored
        eng._maybe_dispatch_oi_trap({"oi_trap_confirmed": cfm, "last_bar_ts": confirm_ts + 12600}, {"sym": "SOL"})
        assert st.count_open_oi_trap() == 1

        # Verify FIXED_3R (stop does NOT trail down on favorable bar) & timeout OI_TRAP_TIME_8D
        ep = float(cfm["entry_px"])
        sl0 = float(cfm["sl_px"])
        risk = sl0 - ep
        st.update_open_trades_step3(
            {"SOL": {"high": ep + 0.1 * risk, "low": ep - 2.2 * risk, "close": ep - 2.0 * risk, "bar_ts": confirm_ts + 14400}},
            now_ts=confirm_ts + 14401,
        )
        open_rows = [t for t in st.snapshot_signals_trades()["trades"] if t["venue"] == "OI_TRAP_DRY"]
        assert len(open_rows) == 1
        assert open_rows[0]["trail_phase"] == "FIXED_3R"
        assert abs(float(open_rows[0]["sl_cur"]) - sl0) < 1e-6

        # Timeout after 8d closes with OI_TRAP_TIME_8D
        t_open = int(open_rows[0]["opened_ts"])
        st.update_open_trades_step3(
            {"SOL": {"high": ep + 0.1 * risk, "low": ep - 0.5 * risk, "close": ep - 0.4 * risk, "bar_ts": confirm_ts + OI_TRAP_MAX_HOLD_SEC + 1800}},
            now_ts=t_open + OI_TRAP_MAX_HOLD_SEC + 100,
        )
        perf = st.snapshot_strategy_perf()
        assert "DRY_OI_TRAP" in perf["lanes"]
        assert perf["lanes"]["DRY_OI_TRAP"]["closed_cnt"] == 1
        clsd = [t for t in st.snapshot_signals_trades()["trades"] if t["venue"] == "OI_TRAP_DRY"][0]
        assert clsd["exit_reason"] == "OI_TRAP_TIME_8D"

        # Cap enforcement
        for k in range(OI_TRAP_MAX_CONC + 2):
            sym = f"T{k}"
            c2 = dict(cfm, sym=sym, confirm_bar_ts=confirm_ts + k * 14400)
            eng._maybe_dispatch_oi_trap({"oi_trap_confirmed": c2, "last_bar_ts": confirm_ts + k * 14400 + 12600}, {"sym": sym})
        assert st.count_open_oi_trap() == OI_TRAP_MAX_CONC
    finally:
        st.close()


def test_inst_tracker_mocked_and_http_endpoints(tmp_path: Path) -> None:
    custom = tmp_path / "inst_wallets.json"
    custom.write_text(json.dumps([
        {"name": "CustomWhale", "address": "0x1111111111111111111111111111111111111111", "tier": "CUSTOM", "note": "test"},
    ]), encoding="utf-8")

    def fake_post(payload: dict) -> object:
        t = payload.get("type")
        if t == "vaultDetails":
            assert payload.get("vaultAddress") == HLP_PARENT_VAULT
            return {"relationship": {"data": {"childAddresses": ["0x2222222222222222222222222222222222222222"]}}}
        u = str(payload.get("user") or "").lower()
        if t == "clearinghouseState":
            if u.startswith("0xecb63"):
                return {
                    "marginSummary": {"accountValue": "35000000.0"},
                    "assetPositions": [
                        {"position": {"coin": "BTC", "szi": "-100.0", "entryPx": "50000", "positionValue": "5000000", "liquidationPx": "90000", "unrealizedPnl": "12000", "leverage": {"value": 10}}},
                        {"position": {"coin": "SOL", "szi": "5000.0", "entryPx": "60", "positionValue": "300000", "liquidationPx": "40", "unrealizedPnl": "-500"}},
                    ],
                }
            if u.startswith("0x22222"):
                return {"marginSummary": {"accountValue": "3000000.0"}, "assetPositions": [{"position": {"coin": "ETH", "szi": "10.0", "entryPx": "1500", "positionValue": "15000"}}]}
            if u.startswith("0x11111"):
                raise RuntimeError("transient timeout")
            return {"marginSummary": {"accountValue": "0.0"}, "assetPositions": []}
        if t == "frontendOpenOrders":
            if u.startswith("0xecb63"):
                return [{"coin": "BTC", "side": "A", "limitPx": "51000", "sz": "2.5", "orderType": "Limit", "reduceOnly": False}]
            return []
        return {}

    tr = HyperliquidInstTracker(custom_wallets_path=custom, post_fn=fake_post, max_hlp_children=1)
    snap = tr.refresh_once()
    assert snap["ok"] is True
    assert snap["total_positions"] == 3
    assert snap["total_open_orders"] == 1
    assert "CustomWhale: RuntimeError" in str(snap["error"])
    assert any(w["name"] == "Abraxas Capital" and w["status"] == "FLAT" for w in snap["wallets"])
    assert any(w["tier"] == "PROTOCOL_VAULT" for w in snap["wallets"])

    p_btc = tr.payload(coin="BTCUSDT", limit=50)
    assert p_btc["filtered_positions"] == 1 and p_btc["positions"][0]["coin"] == "BTC"
    assert p_btc["filtered_open_orders"] == 1 and p_btc["open_orders"][0]["side"] == "SELL"

    # HTTP server checks including CSRF guard and /api/toggle rejecting oi_trap
    st = CG3058Store(tmp_path / "srv.db")
    eng = CG3058Engine(st, summary_path=tmp_path / "none.json")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng, st, None, tr))
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/inst-orders?coin=BTC", timeout=5) as r:
            body = json.loads(r.read().decode("utf-8"))
            assert r.status == 200 and body["filtered_positions"] == 1

        req_bad = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/inst-orders/refresh",
            data=b"{}", headers={"Origin": "https://evil.example"}, method="POST",
        )
        try:
            urllib.request.urlopen(req_bad, timeout=5)
            raise AssertionError("Expected 403 CSRF rejection")
        except urllib.error.HTTPError as he:
            assert he.code == 403

        req_tog = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/toggle",
            data=json.dumps({"venue": "oi_trap", "enabled": True, "confirm": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            urllib.request.urlopen(req_tog, timeout=5)
            raise AssertionError("Expected 400 rejecting oi_trap live toggle")
        except urllib.error.HTTPError as he:
            assert he.code == 400
    finally:
        srv.shutdown()
        srv.server_close()
        st.close()


def test_oi_trap_and_inst_ui_markers() -> None:
    root = Path(__file__).resolve().parents[2]
    html = (root / "coinglass_live_3058" / "static" / "index.html").read_text(encoding="utf-8")
    for marker in ('id="oiTrapCard"', 'id="tbOiCross"', 'id="instOrdersCard"', 'id="tbInstPos"', 'id="tbInstOrds"', 'pollInstOrders(', 'renderOiTrapPanel('):
        assert marker in html, f"Missing UI marker: {marker}"
    for bad in ("SHADOW_DRY_ONLY", ">LIVE_DELTA<", ">SHADOW ONLY<"):
        assert bad not in html, f"Banned raw label in UI: {bad}"
