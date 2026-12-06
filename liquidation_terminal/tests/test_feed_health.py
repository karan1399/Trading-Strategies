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
