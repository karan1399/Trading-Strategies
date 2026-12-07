from __future__ import annotations

import http.client
import json
import re
import threading
import time

import pytest

from liquidation_terminal.engine.liq_fp_live_engine import _MT5_PARQUET_ALIASES
from liquidation_terminal.server import (
    client_bridge_cache,
    inhouse_fp_signals,
    inhouse_fx_engine,
    inhouse_liq_engine,
    inhouse_whale_tracker,
    institutional_flows,
)
from liquidation_terminal.server.inhouse_liq_server import CACHE, LiqHandler, ReusableThreadingHTTPServer


def _reset_all_caches() -> None:
    client_bridge_cache.clear_bridge_cache()
    CACHE._data.clear()
    inhouse_liq_engine._HTTP_CACHE.clear()
    inhouse_fx_engine._FX_CACHE.clear()
    inhouse_fp_signals._LIVE_FP_CACHE.clear()
    inhouse_fp_signals._LIVE_1M_KLINE_CACHE.clear()
    inhouse_whale_tracker._MIDS_CACHE.clear()
    inhouse_whale_tracker._WALLET_DEX_CACHE.clear()
    with inhouse_whale_tracker._LB_LOCK:
        inhouse_whale_tracker._LB_MEMORY["wallets"] = []
        inhouse_whale_tracker._LB_MEMORY["fetchedAt"] = 0.0
    institutional_flows._PROBES._data.clear()
    institutional_flows._SUCCESS._data.clear()


@pytest.fixture(autouse=True)
def _clean_bridge_and_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(inhouse_liq_engine, "_OUTBOUND_FIREWALLED_UNTIL", time.time() + 3600.0)
    monkeypatch.setattr(inhouse_liq_engine, "_record_transport_success", lambda: None)
    monkeypatch.setattr(inhouse_whale_tracker, "DEFAULT_LB_CACHE_PATH", tmp_path / "no_lb_cache.json")
    _reset_all_caches()
    yield
    _reset_all_caches()


def _extract_csrf(port: int) -> str:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", "/", headers={"Host": "127.0.0.1"})
        resp = conn.getresponse()
        html = resp.read().decode("utf-8", errors="ignore")
        m = re.search(r'<meta\s+name="terminal-csrf"\s+content="([^"]+)"', html)
        assert m, "CSRF meta tag missing from index HTML"
        return m.group(1)
    finally:
        conn.close()


def _make_synthetic_klines(now_s: int, bar_sec: int, n: int = 260, base_px: float = 61.80) -> list[dict]:
    aligned = (now_s // bar_sec) * bar_sec
    start = aligned - (n - 1) * bar_sec
    rows = []
    for i in range(n):
        ts = start + i * bar_sec
        drift = ((i % 17) - 8) * 0.08
        o = round(base_px + drift, 4)
        c = round(base_px + drift + (0.12 if i % 2 == 0 else -0.09), 4)
        h = round(max(o, c) + 0.35, 4)
        l = round(min(o, c) - 0.35, 4)
        vb = 12_500.0 + (i % 9) * 1400.0
        qv = vb * c
        rows.append({
            "ts": ts,
            "o": o,
            "h": h,
            "l": l,
            "c": c,
            "vol_base": vb,
            "qvol": qv,
            "taker_buy_qvol": qv * (0.58 if c >= o else 0.42),
        })
    return rows


def test_mt5_aliases_and_non_binance_routing_tables():
    for alias, target in (
        ("SP500USDT", "SP500.p"),
        ("SPX500USDT", "SP500.p"),
        ("NAS100USDT", "NAS100.p"),
        ("NDX100USDT", "NAS100.p"),
        ("BZUSDT", "UKBRENT.p"),
        ("NATGASUSDT", "GAS.p"),
        ("COPPERUSDT", "COPPER.p"),
        ("JP225USDT", "JP225.p"),
        ("XPDUSDT", "XPDUSD.p"),
    ):
        assert target in _MT5_PARQUET_ALIASES.get(alias, ())

    for sym in ("SPY", "QQQ", "NVDA", "TSLA", "AAPL", "MSFT", "MSTR", "COIN", "HYPE", "CL", "BZ"):
        assert sym in inhouse_liq_engine._NON_BINANCE_PERP_BASES

    for etf in ("SPY", "QQQ", "IWM", "GDX", "IBIT", "NVDA", "TSLA"):
        assert etf in inhouse_liq_engine._YAHOO_FALLBACK_TICKERS


def test_fx_mt5_parquet_offline_fallback_and_bridge_upgrade(monkeypatch):
    monkeypatch.setattr(inhouse_fx_engine, "fetch_mt5_fx_bars", lambda *a, **kw: ([], None))
    monkeypatch.setattr(inhouse_fx_engine, "fetch_mt5_fx_snapshot", lambda *a, **kw: None)
    klines, _sess, ctx = inhouse_fx_engine.load_fx_klines_and_context("EURUSD", "15m", 7)
    assert len(klines) >= 100
    assert ctx["stale"] is True
    assert ctx["degraded"] is True
    assert ctx["usedParquet"] is True

    now_s = int(time.time())
    fx_bars = _make_synthetic_klines(now_s, 900, n=220, base_px=1.0845)
    client_bridge_cache.store_bridge_payload({"klines": {"EURUSD": {"15m": fx_bars}}})
    kl_live, _sess_live, ctx_live = inhouse_fx_engine.load_fx_klines_and_context("EURUSD", "15m", 7)
    assert not ctx_live.get("stale")
    assert not ctx_live.get("degraded")
    assert ctx_live.get("usedParquet") is False
    assert abs(kl_live[-1]["c"] - fx_bars[-1]["c"]) < 1e-6


def test_e2b_proxy_502_json_wrapper_and_client_bridge_end_to_end():
    srv = ReusableThreadingHTTPServer(("127.0.0.1", 0), LiqHandler)
    assert srv.request_queue_size >= 64
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        csrf = _extract_csrf(port)

        # 1. Before bridge hydration: 127.0.0.1 gets raw 502, while *.e2b.app gets 200 JSON with upstreamStatus=502
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        conn.request("GET", "/api/liq/dom?sym=SOL&levels=10", headers={"Host": "127.0.0.1"})
        r_local = conn.getresponse()
        b_local = json.loads(r_local.read().decode("utf-8"))
        assert r_local.status == 502
        assert b_local["ok"] is False

        conn.request("GET", "/api/liq/dom?sym=SOL&levels=10", headers={"Host": "3057-test.e2b.app"})
        r_e2b = conn.getresponse()
        b_e2b = json.loads(r_e2b.read().decode("utf-8"))
        assert r_e2b.status == 200
        assert b_e2b["ok"] is False
        assert b_e2b["upstreamStatus"] == 502

        # 2. Unauthorized bridge POST must be rejected (403)
        conn.request(
            "POST",
            "/api/liq/client-bridge",
            body=json.dumps({"liqTape": {"checked": True, "events": []}}),
            headers={"Host": "3057-test.e2b.app", "Content-Type": "application/json"},
        )
        r_unauth = conn.getresponse()
        _ = r_unauth.read()
        assert r_unauth.status == 403

        # 3. Hydrate full browser-relayed payload via POST /api/liq/client-bridge
        now_s = int(time.time())
        now_ms = now_s * 1000
        k_15m = _make_synthetic_klines(now_s, 900, n=320, base_px=61.80)
        k_1h = _make_synthetic_klines(now_s, 3600, n=280, base_px=61.80)
        btc_15m = _make_synthetic_klines(now_s, 900, n=160, base_px=98_500.0)
        oi_1h = {str(r["ts"]): 4_200_000.0 + idx * 1500.0 for idx, r in enumerate(k_1h[-120:])}
        oi_15m = {str(r["ts"]): 4_200_000.0 + idx * 900.0 for idx, r in enumerate(k_15m[-120:])}

        bridge_payload = {
            "klines": {
                "SOL": {"15m": k_15m, "1h": k_1h},
                "BTC": {"15m": btc_15m},
            },
            "oi": {"SOL": {"1h": oi_1h, "15m": oi_15m}},
            "liveStats": {
                "SOL": {
                    "lastPrice": 61.80,
                    "markPrice": 61.81,
                    "pct24h": -2.45,
                    "vol24hUsd": 1_840_000_000.0,
                    "liveOiCoin": 4_350_000.0,
                    "liveOiUsd": 268_830_000.0,
                    "fundingRatePct": 0.0085,
                    "nextFundingTimeMs": now_ms + 3_600_000,
                }
            },
            "venueMarket": {
                "SOL": {
                    "bybit": {
                        "bids": [[61.79 - i * 0.01, 450.0 + i * 35.0] for i in range(20)],
                        "asks": [[61.81 + i * 0.01, 430.0 + i * 30.0] for i in range(20)],
                        "trades": [
                            {"t": now_ms - (40 - i) * 400, "price": 61.80, "qty": 320.0 if i % 7 == 0 else 45.0, "side": "buy" if i % 2 == 0 else "sell"}
                            for i in range(40)
                        ],
                    }
                }
            },
            "liqTape": {
                "checked": True,
                "events": [
                    {"t": now_ms - 5000, "sym": "SOL", "venue": "okx", "side": "long", "price": 61.72, "qty": 500.0, "usd": 30860.0}
                ],
            },
            "gexRaw": {
                "SOL": {
                    "bybit": [
                        {"symbol": "SOL-28DEC26-60-P-USDT", "openInterest": "18000", "underlyingPrice": "61.80", "markIv": "0.68"},
                        {"symbol": "SOL-28DEC26-65-C-USDT", "openInterest": "24000", "underlyingPrice": "61.80", "markIv": "0.65"},
                    ]
                }
            },
            "whalesRaw": {
                "mids": {"SOL": "61.80"},
                "xyzMids": {},
                "wallets": [
                    {
                        "address": "0x76987ceada087975a0cedef7753f25bf86234480",
                        "dex": "main",
                        "orders": [{"coin": "SOL", "side": "B", "limitPx": "60.50", "sz": "2000", "oid": 101, "timestamp": now_ms - 10000}],
                        "state": {
                            "marginSummary": {"accountValue": "4500000"},
                            "assetPositions": [
                                {
                                    "position": {
                                        "coin": "SOL",
                                        "szi": "5000",
                                        "entryPx": "59.40",
                                        "positionValue": "309000",
                                        "unrealizedPnl": "12000",
                                        "liquidationPx": "42.10",
                                        "leverage": {"type": "cross", "value": 5},
                                    }
                                }
                            ],
                        },
                    }
                ],
            },
            "institutionalRaw": {
                "blackrock-ibit-btc": {
                    "blocks": [{"height": 925100, "timestamp": now_s - 120}],
                    "address": {
                        "address": "bc1q3s2mucv3w63hc50lxqnrvkgzj0jf4axhzxpgwl",
                        "chain_stats": {"funded_txo_sum": 500_000_000_000, "spent_txo_sum": 100_000_000_000, "tx_count": 1},
                        "mempool_stats": {"funded_txo_sum": 0, "spent_txo_sum": 0, "tx_count": 0},
                    },
                    "txs": [
                        {
                            "txid": "a" * 64,
                            "fee": 1200,
                            "vin": [{"prevout": {"scriptpubkey_address": "bc1qother", "value": 400_000_001_200}}],
                            "vout": [{"scriptpubkey_address": "bc1q3s2mucv3w63hc50lxqnrvkgzj0jf4axhzxpgwl", "value": 400_000_000_000}],
                            "status": {"confirmed": True, "block_height": 925095, "block_time": now_s - 600},
                        }
                    ],
                }
            },
        }

        conn.request(
            "POST",
            "/api/liq/client-bridge",
            body=json.dumps(bridge_payload),
            headers={
                "Host": "3057-test.e2b.app",
                "Origin": "https://3057-test.e2b.app",
                "Content-Type": "application/json",
                "X-Terminal-Token": csrf,
            },
        )
        r_post = conn.getresponse()
        b_post = json.loads(r_post.read().decode("utf-8"))
        assert r_post.status == 200
        assert b_post["ok"] is True

        # 4. Verify all hydrated endpoints now return live, non-stale 200 JSON!
        for path in (
            "/api/liq/chart?sym=SOL&tf=1h&window=7d&model=1&mode=coin",
            "/api/liq/live?sym=SOL",
            "/api/liq/dom?sym=SOL&levels=20",
            "/api/liq/tape?sym=SOL&limit=50",
            "/api/liq/signals?sym=SOL&tf=1h&window=7d&model=1&mode=coin",
            "/api/liq/fp?sym=SOL&tf=1h&window=7d",
            "/api/liq/icebergs?sym=SOL&min_usd=5000",
            "/api/liq/deep-trades?sym=SOL&min_usd=5000",
            "/api/liq/gex?sym=SOL",
            "/api/liq/whales?sym=SOL&min_usd=25000",
            "/api/liq/spike-feed?sym=SOL",
            "/api/liq/institutional-flows?id=blackrock-ibit-btc",
        ):
            conn.request("GET", path, headers={"Host": "3057-test.e2b.app"})
            r = conn.getresponse()
            body = json.loads(r.read().decode("utf-8"))
            assert r.status == 200, f"{path} returned {r.status}: {body}"
            assert body.get("ok") is True, f"{path} failed: {body}"
            assert not body.get("stale"), f"{path} still marked stale: {body}"
            assert not body.get("degraded"), f"{path} still marked degraded: {body}"

        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
