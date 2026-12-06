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


