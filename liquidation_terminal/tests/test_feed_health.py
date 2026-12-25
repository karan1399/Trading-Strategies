"""Upstream failures must not masquerade as quiet but healthy market feeds."""
import time
import urllib.error

import pytest

from liquidation_terminal.server import inhouse_liq_engine as engine
from liquidation_terminal.server import inhouse_whale_tracker as whales
from liquidation_terminal.server import inhouse_fx_engine as fx
from liquidation_terminal.server.feed_health import summarize_feed_health


def fail(*args, **kwargs):
    raise OSError("upstream offline")


@pytest.fixture
def offline_engine(monkeypatch, tmp_path):
    monkeypatch.setattr(engine, "_get_okx_swap_ctvals", lambda: {})
    monkeypatch.setattr(engine, "_get_gate_quanto_multipliers", lambda: {})
    monkeypatch.setattr(engine, "_http_get_json", fail)
    monkeypatch.setattr(engine, "_cg_fetch_decrypted", fail)
    monkeypatch.setattr(engine, "PKG_ROOT", tmp_path / "terminal")
    return monkeypatch


@pytest.mark.parametrize("builder", [engine.fetch_live_icebergs, engine.fetch_live_dom_snapshot,
                                      engine.fetch_live_deep_trades, engine.fetch_live_liq_tape])
def test_all_upstreams_offline_is_not_a_valid_zero(offline_engine, builder):
    data = builder("BTC")
    assert data["available"] is False
    assert data["degraded"] is True
    assert all(not source["available"] for source in data["sourceHealth"].values())


def test_valid_empty_tape_is_distinct_from_failure(offline_engine):
    def get(url, **kwargs):
        if "okx.com" in url:
            return {"code": "0", "data": []}
        return []
    offline_engine.setattr(engine, "_http_get_json", get)
    data = engine.fetch_live_liq_tape("BTC", min_usd=1_000_000)
    assert data["available"] is True and data["events"] == []
    assert data["degraded"] is True  # CoinGlass remains offline
    assert data["sourceHealth"]["gate"]["available"] is True


def test_error_envelopes_are_not_valid_empty_responses(offline_engine):
    offline_engine.setattr(engine, "_http_get_json", lambda *a, **k: {"code": "51001", "data": []})
    data = engine._fetch_multi_venue_market_data("BTC")
    assert data["available"] is False
    assert all(not x["available"] for x in data["sourceHealth"].values())


def test_partial_venue_data_is_usable_but_not_full_coverage(offline_engine):
    def get(url, **kwargs):
        if "fapi.binance.com" not in url:
            raise OSError("offline")
        if "aggTrades" in url:
            return []  # A valid quiet interval must remain valid.
        return {"bids": [["100", "2"]], "asks": [["101", "2"]]}
    offline_engine.setattr(engine, "_http_get_json", get)
    data = engine.fetch_live_icebergs("BTC")
    assert data["available"] is True
    assert data["degraded"] is True
    assert data["events"] == []
    assert data["sourceHealth"]["bn_trades"]["available"] is True


def test_icebergs_require_trade_and_depth_from_same_venue(offline_engine):
    def get(url, **kwargs):
        if "aggTrades" in url:
            return []
        if "okx.com" in url and "books" in url:
            return {"code": "0", "data": [{"bids": [["100", "2"]], "asks": [["101", "2"]]}]}
        raise OSError("offline")
    offline_engine.setattr(engine, "_http_get_json", get)
    data = engine.fetch_live_icebergs("BTC")
    assert data["available"] is False
    assert any(x["available"] for x in data["sourceHealth"].values())


def test_old_archive_cannot_certify_live_tape(offline_engine, tmp_path):
    import json
    archive = tmp_path / "data" / "cg-liq"
    archive.mkdir(parents=True)
    (archive / "BTC.jsonl").write_text(json.dumps({"t": int((time.time()-3600)*1000), "price": 100,
        "usd": 10000, "asset": "BTC", "venue": "binance", "side": "long"}) + "\n")
    data = engine.fetch_live_liq_tape("BTC")
    assert len(data["events"]) == 1
    assert data["available"] is False


def test_no_sources_is_unavailable():
    assert summarize_feed_health({})["available"] is False


@pytest.mark.parametrize("first_failed", [True, False])
def test_whale_partial_failure_does_not_poison_snapshot_cache(monkeypatch, first_failed):
    monkeypatch.setattr(whales, "_WALLET_DEX_CACHE", {})
    def post(payload, **kwargs):
        if (payload["type"] == "frontendOpenOrders") == first_failed:
            raise OSError("offline")
        return [] if payload["type"] == "frontendOpenOrders" else {"marginSummary": {}}
    monkeypatch.setattr(whales, "_http_post_info", post)
    with pytest.raises(OSError):
        whales._fetch_wallet_dex_state("test-address", "main")
    assert whales._WALLET_DEX_CACHE == {}


@pytest.mark.parametrize("offline", [True, False])
def test_whale_coverage_not_inferred_from_order_count(monkeypatch, offline):
    monkeypatch.setattr(whales, "get_tracked_wallets", lambda **k: ([{"address": "test", "hasName": True}], 0))
    monkeypatch.setattr(whales, "_fetch_dex_mids", lambda d: {})
    monkeypatch.setattr(whales, "_fetch_wallet_dex_state", fail if offline else lambda *a: ([], {"marginSummary": {}, "assetPositions": []}))
    data = whales.fetch_live_whale_orders("BTC")
    assert data["orders"] == []
    assert data["available"] is not offline


def test_fx_mid_quote_is_not_proof_of_available_depth(monkeypatch):
    monkeypatch.setattr(fx, "_http_get_json", fail)
    monkeypatch.setattr(fx, "fetch_mt5_fx_snapshot", lambda p: {"mid": 1.05})
    data = fx.fetch_fx_venue_market_data("EURUSD", need_trades=False)
    assert data["midPrice"] > 0
    assert data["available"] is False


def test_expired_http_cache_is_not_silently_fresh_during_cooldown(monkeypatch):
    url = "https://fapi.binance.com/test"
    monkeypatch.setattr(engine, "_HTTP_CACHE", {url: (time.time()-500, [123])})
    monkeypatch.setattr(engine, "_FAPI_BACKOFF_UNTIL", time.time()+30)
    with pytest.raises(urllib.error.HTTPError):
        engine._http_get_json(url, ttl_s=1)


@pytest.mark.parametrize("bids,asks", [([["inf", "2"]], [["101", "2"]]),
    ([["102", "2"]], [["101", "2"]]), ([], [["101", "2"]])])
def test_corrupt_books_cannot_contaminate_merged_depth(offline_engine, bids, asks):
    def get(url, **kwargs):
        if "fapi.binance.com" in url:
            return {"bids": bids, "asks": asks}
        raise OSError("offline")
    offline_engine.setattr(engine, "_http_get_json", get)
    data = engine.fetch_live_dom_snapshot("BTC")
    assert data["available"] is False
    assert data["bids"] == data["asks"] == []


@pytest.mark.parametrize("available", [False, True])
def test_sweep_radar_distinguishes_no_zones_from_no_sources(monkeypatch, available):
    from liquidation_terminal.server import inhouse_sweep_hazard as sweep
    monkeypatch.setattr(sweep, "load_hybrid_klines_and_oi", fail)
    monkeypatch.setattr(sweep, "fetch_live_sweep_timing", (lambda **kw: {"ok": True, "spot_price": 100, "hottest_zone": None}) if available else fail)
    data = sweep.fetch_multi_asset_sweep_radar(["BTC", "ETH"])
    assert data["items"] == []
    assert data["available"] is available


def test_bos_radar_cannot_report_success_when_every_symbol_failed(monkeypatch):
    from liquidation_terminal.server import inhouse_liq_server as server
    monkeypatch.setattr(server, "CACHE", server.TTLCache())
    monkeypatch.setattr(server, "build_light_bos_candles", fail)
    data = server._build_bos_radar(["BTC"], "15m", "7d", 1, "coin")
    assert data["available"] is False
    assert data["scanned"] == 0


def test_bos_radar_empty_candles_are_not_a_successful_scan(monkeypatch):
    from liquidation_terminal.server import inhouse_liq_server as server
    monkeypatch.setattr(server, "CACHE", server.TTLCache())
    monkeypatch.setattr(server, "build_light_bos_candles", lambda *a, **kw: {"candles": [], "barMinutes": 15})
    data = server._build_bos_radar(["BTC"], "15m", "7d", 1, "coin")
    assert data["available"] is False
    assert data["scanned"] == 0


def test_fetch_binance_klines_falls_back_to_okx_when_binance_unavailable(monkeypatch):
    def fake_get(url, **kwargs):
        if "binance" in url:
            raise OSError("429 rate limited")
        if "okx.com/api/v5/market/candles" in url:
            return {
                "code": "0",
                "data": [
                    ["1796346000000", "101.0", "103.5", "100.5", "102.8", "500", "500", "51400", "1"],
                    ["1796342400000", "100.0", "101.5", "99.5", "101.0", "400", "400", "40400", "1"],
                ],
            }
        raise OSError("unexpected url")

    monkeypatch.setattr(engine, "_http_get_json", fake_get)
    kl = engine.fetch_binance_klines("WIF", "1h", 2)
    assert len(kl) == 2
    assert kl[0]["ts"] == 1796342400
    assert kl[1]["ts"] == 1796346000
    assert kl[1]["c"] == pytest.approx(102.8)
    assert kl[1]["qvol"] == pytest.approx(51400.0)


def test_institutional_flows_esplora_mirror_failover(monkeypatch):
    import io
    from liquidation_terminal.server import institutional_flows as flows

    seen = []

    class FakeResp(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=12):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        seen.append(url)
        if "mempool.space" in url:
            raise OSError("mempool timeout")
        return FakeResp(b'{"chain_stats":{"funded_txo_sum":100,"spent_txo_sum":0}}')

    monkeypatch.setattr(flows.request, "urlopen", fake_urlopen)
    data = flows._json("/address/bc1qtest")
    assert data["chain_stats"]["funded_txo_sum"] == 100
    assert any("mempool.space" in u for u in seen)
    assert any("blockstream.info" in u for u in seen)


def test_bos_radar_parallel_tracks_partial_source_health(monkeypatch):
    from liquidation_terminal.server import inhouse_liq_server as server

    monkeypatch.setattr(server, "CACHE", server.TTLCache())

    def fake_light(sym, tf="15m", window="7d"):
        if sym == "ETH":
            raise OSError("upstream down for ETH")
        base_ts = 1_700_000_000
        candles = [
            {
                "time": base_ts + i * 900,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "qvol": 1_000_000.0,
                "takerBuyQvol": 500_000.0,
                "synthLongLiqUsd": 100.0,
                "synthShortLiqUsd": 100.0,
            }
            for i in range(60)
        ]
        return {"candles": candles, "barMinutes": 15}

    monkeypatch.setattr(server, "build_light_bos_candles", fake_light)
    monkeypatch.setattr(server, "_get_htf_bos_context", lambda *a, **kw: (None, None))
    monkeypatch.setattr(
        server,
        "scan_bos_only",
        lambda sym, candles, bar_minutes, **kw: {
            "ok": True,
            "totalBars": len(candles),
            "activeBosWatches": [],
            "signals": [],
        },
    )
    data = server._build_bos_radar(["BTC", "ETH"], "15m", "3d", 1, "coin")
    assert data["scanned"] == 1
    assert data["available"] is True
    assert data["degraded"] is True
    assert data["sourceHealth"]["BTC"]["available"] is True
    assert data["sourceHealth"]["ETH"]["available"] is False
    assert "1/2" in data["reason"]


def test_unlisted_altcoin_on_secondary_venue_is_not_flagged_degraded(monkeypatch, tmp_path):
    """Altcoins like XMR (listed on Binance/Bybit/Gate, delisted on OKX & Hyperliquid) must report degraded=False."""
    monkeypatch.setattr(engine, "PKG_ROOT", tmp_path / "terminal")
    monkeypatch.setattr(engine, "_get_okx_swap_ctvals", lambda: {"BTC-USDT-SWAP": 0.01})
    monkeypatch.setattr(engine, "_get_gate_quanto_multipliers", lambda: {"XMR_USDT": 0.01, "BTC_USDT": 0.0001})
    monkeypatch.setattr(engine, "_cg_fetch_decrypted", lambda *a, **kw: {"http_status": 403})

    def fake_get(url, **kwargs):
        if "fapi.binance.com" in url:
            return [] if "aggTrades" in url else {"bids": [["165.0", "12"]], "asks": [["165.2", "10"]]}
        if "api.bybit.com" in url:
            if "recent-trade" in url:
                return {"retCode": 0, "result": {"list": []}}
            return {"retCode": 0, "result": {"b": [["165.0", "8"]], "a": [["165.2", "9"]]}}
        if "api.gateio.ws" in url:
            if "liq_orders" in url or "trades" in url:
                return []
            return {"bids": [{"p": "165.0", "s": "500"}], "asks": [{"p": "165.2", "s": "500"}]}
        raise AssertionError(f"Unexpected request to unlisted venue URL: {url}")

    monkeypatch.setattr(engine, "_http_get_json", fake_get)

    dom = engine.fetch_live_dom_snapshot("XMR")
    ice = engine.fetch_live_icebergs("XMR")
    deep = engine.fetch_live_deep_trades("XMR")
    tape = engine.fetch_live_liq_tape("XMR")
    for res in (dom, ice, deep, tape):
        assert res["available"] is True
        assert res["degraded"] is False

    # Hyperliquid whales fast-paths unlisted symbols without firing wallet bursts
    monkeypatch.setattr(whales, "get_tracked_wallets", lambda **k: ([{"address": "0x" + "1" * 40, "hasName": True}], 0))
    monkeypatch.setattr(whales, "_fetch_dex_mids", lambda d: {"BTC": 95000.0, "ETH": 3100.0})
    monkeypatch.setattr(whales, "_fetch_wallet_dex_state", fail)
    wh = whales.fetch_live_whale_orders("XMR", scope="sym")
    assert wh["ok"] is True
    assert wh["supported"] is False
    assert wh["available"] is True
    assert wh["degraded"] is False


def test_yahoo_cash_session_preserves_enough_bars_over_weekend_for_sweep_radar(monkeypatch, tmp_path):
    """Yahoo 30d cash-session ETF feeds must not truncate below 64 bars when 3d calendar span falls on a weekend."""
    from liquidation_terminal.server import inhouse_fx_engine as fx, inhouse_sweep_hazard as hazard

    monkeypatch.setattr(engine, "PKG_ROOT", tmp_path / "terminal")
    monkeypatch.setattr(engine, "HIST_FOOTPRINT_DIR", str(tmp_path / "no_fp"))
    monkeypatch.setattr(engine, "_OUTBOUND_FIREWALLED_UNTIL", 0.0)
    monkeypatch.setattr(engine, "_FAPI_GEO_BLOCKED_UNTIL", time.time() + 600.0)
    engine._HTTP_CACHE.clear()

    now_s = int(time.time())
    # 90 bars spanning ~12 days back (only 24 bars in last 72h, rest older)
    yh_bars = []
    for idx in range(90):
        ts = now_s - 72 * 3600 - (66 - idx) * 900 if idx < 66 else now_s - (90 - idx) * 900
        px = 720.0 + (idx % 7) * 0.25
        yh_bars.append({"ts": ts, "o": px, "h": px + 0.5, "l": px - 0.4, "c": px + 0.1, "vol": 150_000.0})

    monkeypatch.setattr(fx, "fetch_yahoo_series", lambda *a, **kw: list(yh_bars))
    monkeypatch.setattr(engine, "fetch_binance_oi", lambda *a, **kw: {})
    monkeypatch.setattr(engine, "fetch_binance_live_stats", lambda *a, **kw: {"lastPrice": yh_bars[-1]["c"], "markPrice": yh_bars[-1]["c"]})

    kl, _oi, _meta = engine.load_hybrid_klines_and_oi("SPY", "15m", "3d", include_live_stats=False)
    assert len(kl) >= 64

    res = hazard.compute_causal_sweep_timing("SPY", kl, oi_series={}, btc_candles=None, now_ms=now_s * 1000)
    assert res["ok"] is True


def test_otc_fx_cross_returns_clean_200_unsupported_on_dom_icebergs_and_deep_trades(monkeypatch):
    """OTC crosses without Kraken/HL venues (e.g. EURJPY) must return supported=False HTTP 200 rather than 502."""
    import http.client
    import json
    import threading
    from liquidation_terminal.server import inhouse_fx_engine as fx, inhouse_liq_server as server

    monkeypatch.setattr(server, "CACHE", server.TTLCache())
    monkeypatch.setattr(fx, "fetch_mt5_fx_snapshot", lambda pair: {"ok": True, "bid": 174.12, "ask": 174.15, "mid": 174.135, "spreadBps": 1.72})

    dom = engine.fetch_live_dom_snapshot("EURJPY")
    assert dom["ok"] is True and dom["supported"] is False and dom["available"] is False and dom["degraded"] is False
    assert "sourceHealth" not in dom
    assert dom["midPrice"] == pytest.approx(174.135)

    srv = server.ReusableThreadingHTTPServer(("127.0.0.1", 0), server.LiqHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
        for path in ("/api/liq/dom?sym=EURJPY&levels=20", "/api/liq/icebergs?sym=EURJPY", "/api/liq/deep-trades?sym=EURJPY"):
            conn.request("GET", path, headers={"Host": "127.0.0.1"})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200, f"{path} returned {resp.status}: {body}"
            assert body["ok"] is True and body["supported"] is False
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_quant_telemetry_reuses_full_preloaded_chart_without_duplicate_loads(monkeypatch):
    """Passing a warm preloaded_chart with candles and keyLevels must bypass duplicate kline & chart builds."""
    from liquidation_terminal.server import inhouse_quant_models as qm

    now_s = int(time.time())
    chart_candles = [
        {"time": now_s - (80 - i) * 900, "open": 60.0 + i * 0.02, "high": 60.3 + i * 0.02, "low": 59.8 + i * 0.02, "close": 60.1 + i * 0.02, "qvol": 1_000_000.0, "takerBuyQvol": 520_000.0}
        for i in range(80)
    ]
    pre_chart = {
        "ok": True,
        "lastPrice": chart_candles[-1]["close"],
        "candles": chart_candles,
        "liveStats": {"spreadBps": 1.2},
        "sources": {"klineSource": "live-binance-rest"},
        "keyLevels": {
            "above": [{"price": chart_candles[-1]["close"] + 1.5, "usd": 900_000.0}],
            "below": [{"price": chart_candles[-1]["close"] - 1.5, "usd": 850_000.0}],
        },
    }
    monkeypatch.setattr(engine, "load_hybrid_klines_and_oi", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should reuse preloaded_chart")))
    monkeypatch.setattr(engine, "build_chart_payload", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not rebuild chart")))
    monkeypatch.setattr(engine, "fetch_live_dom_snapshot", lambda *a, **kw: {"ok": True, "spreadBps": 1.1, "imbalancePct": 5.0, "bidTotalUsd": 250_000.0, "askTotalUsd": 220_000.0})
    monkeypatch.setattr(qm, "_rolling_macro_betas", lambda *a, **kw: {"betaDxy": -0.5, "betaUs10y": 0.1, "betaVix": -0.2, "sampleBars": 40})

    res = qm.build_quant_telemetry("SOL", tf="15m", window="7d", equity_usd=2500.0, preloaded_chart=pre_chart)
    assert res["ok"] is True
    assert res["sym"] == "SOL"


def test_closed_binance_fapi_bars_stay_pinned_across_okx_failover(monkeypatch, tmp_path):
    """Closed Binance Futures bars must remain immutable when fapi transiently backs off to OKX."""
    monkeypatch.setattr(engine, "HIST_FOOTPRINT_DIR", str(tmp_path / "no_fp"))
    now_bar = (int(time.time()) // 1800) * 1800
    t_prev2 = now_bar - 3600
    t_prev1 = now_bar - 1800
    t_form = now_bar
    fapi_down = {"flag": False}

    def fake_get(url, **kwargs):
        if "fapi.binance.com/fapi/v1/klines" in url:
            if fapi_down["flag"]:
                raise urllib.error.HTTPError(url, 429, "rate limited", {"Retry-After": "30"}, None)
            return [
                [t_prev2 * 1000, "50500", "50700", "50400", "50660", "9000", 0, "455000000", 0, "0", "230000000", "0"],
                [t_prev1 * 1000, "50660", "51104.4", "50590.7", "50651.0", "13521", 0, "686216340", 0, "0", "364040471", "0"],
                [t_form * 1000, "50651", "50800", "50500", "50600", "3000", 0, "151800000", 0, "0", "76000000", "0"],
            ]
        if "okx.com/api/v5/market/candles" in url:
            return {
                "code": "0",
                "data": [
                    [str(t_form * 1000), "50644.7", "50810", "50490", "50595", "1200", "1200", "60700000", "0"],
                    [str(t_prev1 * 1000), "50658.5", "51126.6", "50583.9", "50644.7", "6100", "6100", "310593370", "1"],
                    [str(t_prev2 * 1000), "50495.0", "50710.0", "50390.0", "50658.5", "4100", "4100", "207000000", "1"],
                ],
            }
        if "fapi.binance.com/futures/data/openInterestHist" in url:
            return []
        raise OSError("unexpected")

    monkeypatch.setattr(engine, "_http_get_json", fake_get)
    monkeypatch.setattr(engine, "_get_okx_swap_ctvals", lambda: {"BTC-USDT-SWAP": 0.01})

    # Step 1: Primary Binance Futures fetch pins closed 17:00-style bar (t_prev1)
    kl_primary, _oi, meta1 = engine.load_hybrid_klines_and_oi("BTC", "30m", "3d", include_live_stats=False)
    by1 = {c["ts"]: c for c in kl_primary}
    assert meta1["klineFallback"] is False
    assert by1[t_prev1]["h"] == pytest.approx(51104.4)
    assert by1[t_prev1]["qvol"] == pytest.approx(686216340.0)
    assert by1[t_prev1]["taker_buy_qvol"] == pytest.approx(364040471.0)

    # Step 2: Transient fapi failure switches to OKX, yet closed t_prev1 keeps Binance Futures OHLCV + volume
    fapi_down["flag"] = True
    kl_fb, _oi2, meta2 = engine.load_hybrid_klines_and_oi("BTC", "30m", "3d", include_live_stats=False)
    by2 = {c["ts"]: c for c in kl_fb}
    assert meta2["klineFallback"] is True
    assert meta2["klineVenue"] == "okx_fallback"
    assert by2[t_prev1]["h"] == pytest.approx(51104.4)
    assert by2[t_prev1]["l"] == pytest.approx(50590.7)
    assert by2[t_prev1]["qvol"] == pytest.approx(686216340.0)
    assert by2[t_prev1]["taker_buy_qvol"] == pytest.approx(364040471.0)
    # Forming bar can still update from OKX without mutating historical closed bars
    assert by2[t_form]["c"] == pytest.approx(50595.0)

    # Step 3: fapi recovers -> fallback flag clears immediately
    fapi_down["flag"] = False
    _kl_rec, _oi3, meta3 = engine.load_hybrid_klines_and_oi("BTC", "30m", "3d", include_live_stats=False)
    assert meta3["klineFallback"] is False
    assert meta3["klineVenue"] == "binance_fapi"


def test_spike_feed_fallback_payload_is_not_poisoned_in_ttl_cache(monkeypatch, tmp_path):
    """A transient OKX fallback on /api/liq/spike-feed must not lock CACHE for 180s after fapi recovers."""
    import http.client
    import json
    import threading
    from liquidation_terminal.server import inhouse_liq_server as server

    monkeypatch.setattr(engine, "HIST_FOOTPRINT_DIR", str(tmp_path / "no_fp"))
    monkeypatch.setattr(server, "CACHE", server.TTLCache())
    monkeypatch.setattr(engine, "_lookup_orderflow_liq_overlay", lambda sym, tf, rows, **kw: ([None] * len(rows), [None] * len(rows), ["synth_wt"] * len(rows)))

    now_4h = (int(time.time()) // 14400) * 14400
    now_30m = (int(time.time()) // 1800) * 1800
    fapi_down = {"flag": True}

    def fake_klines(sym, interval, limit, start_ms=None, end_ms=None):
        step = 14400 if interval == "4h" else 1800
        base_t = now_4h if interval == "4h" else now_30m
        count = 60 if interval == "4h" else 16
        if fapi_down["flag"]:
            engine._set_last_kline_fetch_meta("okx_fallback", fallback=True)
            px_hi = 51126.6
        else:
            engine._set_last_kline_fetch_meta("binance_fapi", fallback=False)
            px_hi = 51104.4
        return [
            {"ts": base_t - (count - 1 - i) * step, "o": 50660.0, "h": px_hi, "l": 50590.7, "c": 50651.0, "qvol": 686_000_000.0 if not fapi_down["flag"] else 310_000_000.0, "taker_buy_qvol": 343_000_000.0}
            for i in range(count)
        ]

    monkeypatch.setattr(engine, "fetch_binance_klines", fake_klines)
    monkeypatch.setattr(server, "fetch_binance_klines", fake_klines)
    monkeypatch.setattr(engine, "fetch_binance_oi", lambda *a, **kw: {})

    srv = server.ReusableThreadingHTTPServer(("127.0.0.1", 0), server.LiqHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
        # During transient outage -> serves 200 fallback, does NOT lock 180s/300s CACHE
        conn.request("GET", "/api/liq/spike-feed?sym=BTC", headers={"Host": "127.0.0.1"})
        r1 = conn.getresponse()
        b1 = json.loads(r1.read().decode("utf-8"))
        assert r1.status == 200 and b1["ok"] is True
        assert b1["klineFallback"] is True
        assert b1["candles"][-1]["high"] == pytest.approx(51126.6)
        assert server.CACHE.count() == 0

        # Once fapi recovers, next request rebuilds immediately with primary Binance bars and caches normally
        fapi_down["flag"] = False
        conn.request("GET", "/api/liq/spike-feed?sym=BTC", headers={"Host": "127.0.0.1"})
        r2 = conn.getresponse()
        b2 = json.loads(r2.read().decode("utf-8"))
        assert r2.status == 200 and b2["ok"] is True
        assert b2["klineFallback"] is False
        assert b2["candles"][-1]["high"] == pytest.approx(51104.4)
        assert server.CACHE.count() >= 2
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_cfd_symbols_return_clean_200_unsupported_and_exact_mt5_scale_marks(monkeypatch):
    """CFD symbols (e.g. GAUUSD, CHINA50) must return supported=False HTTP 200 and never pull FXI $31 marks."""
    import http.client
    import json
    import threading
    from liquidation_terminal.server import inhouse_fx_engine as fx, inhouse_liq_server as server

    monkeypatch.setattr(server, "CACHE", server.TTLCache())
    monkeypatch.setattr(
        engine,
        "_fetch_mt5_non_binance_quote",
        lambda sym: (
            {"mt5Symbol": "GAUUSD.pi", "bid": 119.35, "ask": 119.45, "mid": 119.40, "spreadBps": 8.38}
            if sym == "GAUUSD"
            else {"mt5Symbol": "CHINA50.p", "bid": 12612.0, "ask": 12620.0, "mid": 12616.0, "spreadBps": 6.34}
        ),
    )

    dom = engine.fetch_live_dom_snapshot("GAUUSD")
    assert dom["ok"] is True and dom["supported"] is False and dom["available"] is False and dom["degraded"] is False
    assert "sourceHealth" not in dom
    assert dom["midPrice"] == pytest.approx(119.40)

    c50_stats = engine.fetch_binance_live_stats("CHINA50")
    assert c50_stats["lastPrice"] == pytest.approx(12616.0)
    assert engine._INDEX_YAHOO_TICKERS.get("CHINA50") is None

    # Even if MT5 quote fails, CHINA50 must NEVER fall back to $31 FXI ETF scale
    yahoo_calls = []
    monkeypatch.setattr(engine, "_fetch_mt5_non_binance_quote", lambda _sym: None)
    monkeypatch.setattr(engine, "_fetch_mt5_non_binance_klines", lambda *a, **kw: [])
    monkeypatch.setattr(engine, "is_outbound_exchange_reachable", lambda: True)
    monkeypatch.setattr(fx, "fetch_yahoo_series", lambda sym, **kw: yahoo_calls.append(sym) or [{"c": 31.46}])
    c50_no_fxi = engine.fetch_binance_live_stats("CHINA50")
    assert "FXI" not in yahoo_calls
    assert c50_no_fxi["lastPrice"] is None

    monkeypatch.setattr(
        engine,
        "_fetch_mt5_non_binance_quote",
        lambda _sym: {"mt5Symbol": "GAUUSD.pi", "bid": 119.35, "ask": 119.45, "mid": 119.40, "spreadBps": 8.38},
    )
    srv = server.ReusableThreadingHTTPServer(("127.0.0.1", 0), server.LiqHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
        for path in ("/api/liq/dom?sym=GAUUSD&levels=20", "/api/liq/icebergs?sym=GAUUSD", "/api/liq/deep-trades?sym=GAUUSD"):
            conn.request("GET", path, headers={"Host": "127.0.0.1"})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200, f"{path} returned {resp.status}: {body}"
            assert body["ok"] is True and body["supported"] is False
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_equities_preipo_use_fapi_and_gauusd_scales_from_xau(monkeypatch):
    """TradFi Binance FAPI equities/pre-IPO perps must not be blocked by _INDEX_CFD_ONLY_BASES, and GAUUSD scales from XAU."""
    for sym in ("JPM", "GS", "XOM", "OPENAI", "ANT", "SPCX"):
        assert sym not in engine._INDEX_CFD_ONLY_BASES

    monkeypatch.setattr(
        engine,
        "_resolve_mt5_cfd_symbol",
        lambda _m, base: "XAUUSD" if base == "XAU" else None,
    )
    import MetaTrader5 as mt5  # type: ignore

    class _FakeTick:
        bid = 3732.42
        ask = 3733.10
        time = 1_797_500_000

    monkeypatch.setattr(mt5, "initialize", lambda: True)
    monkeypatch.setattr(mt5, "symbol_info_tick", lambda msym: _FakeTick() if msym == "XAUUSD" else None)
    q = engine._fetch_mt5_non_binance_quote("GAUUSD")
    assert q is not None
    assert q["mt5Symbol"] == "XAUUSD"
    assert q["mid"] == pytest.approx(3732.76 / engine._TROY_OZ_TO_GRAMS, rel=1e-4)



