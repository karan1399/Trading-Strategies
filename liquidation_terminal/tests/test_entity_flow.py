"""Offline unit and HTTP route tests for entity attribution & push-exhaustion detector."""
import http.client
import json
import sys
import threading

from liquidation_terminal.server import inhouse_entity_flow as ef
from liquidation_terminal.server import inhouse_liq_server as server


def test_classify_oi_quadrant_all_regimes():
    assert ef.classify_oi_quadrant(0.45, 1.2) == "NEW_LONGS"
    assert ef.classify_oi_quadrant(-0.45, 1.2) == "NEW_SHORTS"
    assert ef.classify_oi_quadrant(0.45, -1.2) == "SHORT_COVERING"
    assert ef.classify_oi_quadrant(-0.45, -1.2) == "LONG_LIQUIDATION"
    assert ef.classify_oi_quadrant(0.002, 0.01) == "FLAT"


def test_segment_aggtrades_4_tiers_and_deceleration():
    trades = [
        # First half: strong whale buying
        {"p": "4500", "q": "30", "m": False, "T": 1000},     # $135k whale buy
        {"p": "4500", "q": "15", "m": False, "T": 2000},     # $67.5k shark buy
        {"p": "4500", "q": "5", "m": True, "T": 3000},       # $22.5k mid sell
        {"p": "4500", "q": "1", "m": False, "T": 4000},      # $4.5k retail buy
        # Second half: whale distribution flip + retail FOMO
        {"p": "4510", "q": "28", "m": True, "T": 5000},      # $126.28k whale sell
        {"p": "4510", "q": "1", "m": False, "T": 6000},      # $4.51k retail buy
    ]
    seg = ef.segment_aggtrades(trades)
    by_tier = {t["key"]: t for t in seg["tiers"]}
    assert seg["tradeCount"] == 6
    assert by_tier["whale"]["buyUsd"] == 135_000.0
    assert by_tier["whale"]["sellUsd"] == 126_280.0
    assert by_tier["shark"]["buyUsd"] == 67_500.0
    assert by_tier["mid"]["sellUsd"] == 22_500.0
    assert by_tier["retail"]["buyUsd"] == 9_010.0
    assert seg["priorBigNetUsd"] > 100_000.0
    assert seg["recentBigNetUsd"] < -100_000.0


def test_attribute_hl_recent_trades_identifies_aggressor_and_absorber():
    trades = [
        {
            "px": "4500",
            "sz": "20",
            "side": "B",
            "time": 1_700_000_000_000,
            "users": ["0xbuyer1111111111111111111111111111111111", "0xsellr2222222222222222222222222222222222"],
        },
        {
            "px": "4505",
            "sz": "10",
            "side": "B",
            "time": 1_700_000_005_000,
            "users": ["0xbuyer1111111111111111111111111111111111", "0xsellr2222222222222222222222222222222222"],
        },
    ]
    meta = {
        "0xbuyer1111111111111111111111111111111111": {
            "displayName": "SmartGoldFund",
            "tierTag": "APEX",
            "isSmartMoney": True,
            "accountValueUsd": 5_000_000,
            "allTimePnlUsd": 2_000_000,
        }
    }
    res = ef.attribute_hl_recent_trades(trades, meta)
    assert res["tradeCount"] == 2
    assert res["namedWallets"] == 1
    assert res["buyers"][0]["alias"] == "SmartGoldFund"
    assert res["buyers"][0]["role"] == "AGGRESSOR_BUY"
    assert res["sellers"][0]["role"] == "ABSORB_ASK"
    assert res["takerBuyUsd"] == 135_050.0


def test_parse_cftc_disagg_handles_double_underscore_swap_short():
    rows = [
        {
            "report_date_as_yyyy_mm_dd": "2026-12-08T00:00:00.000",
            "open_interest_all": "352525",
            "change_in_open_interest_all": "2792",
            "m_money_positions_long_all": "124338",
            "m_money_positions_short_all": "25487",
            "change_in_m_money_long_all": "3514",
            "change_in_m_money_short_all": "-3043",
            "pct_of_oi_m_money_long_all": "35.3",
            "pct_of_oi_m_money_short_all": "7.2",
            "traders_m_money_long_all": "62",
            "traders_m_money_short_all": "31",
            "swap_positions_long_all": "23887",
            "swap__positions_short_all": "205671",
            "change_in_swap_long_all": "-1269",
            "change_in_swap_short_all": "9470",
            "pct_of_oi_swap_long_all": "6.8",
            "pct_of_oi_swap_short_all": "58.3",
            "traders_swap_long_all": "16",
            "traders_swap_short_all": "22",
            "other_rept_positions_long": "85720",
            "other_rept_positions_short": "24311",
            "change_in_other_rept_long": "1542",
            "change_in_other_rept_short": "-923",
            "prod_merc_positions_long": "12946",
            "prod_merc_positions_short": "12425",
            "change_in_prod_merc_long": "260",
            "change_in_prod_merc_short": "-806",
            "conc_net_le_4_tdr_long_all": "21.3",
            "conc_net_le_4_tdr_short_all": "38.4",
            "conc_gross_le_8_tdr_short": "56.8",
        }
    ]
    cot = ef._parse_cftc_disagg_row(rows, "COMEX Gold", "088691")
    assert cot["available"] is True
    assert cot["weeklyBias"] == "FUNDS_ADDING_LONG_DEALERS_ABSORBING"
    by_name = {c["name"]: c for c in cot["cohorts"]}
    assert by_name["Managed Money"]["net"] == 98_851
    assert by_name["Swap Dealers"]["short"] == 205_671
    assert by_name["Swap Dealers"]["net"] == -181_784


def test_detect_push_exhaustion_active_vs_stopped():
    pushing = ef.detect_push_exhaustion(
        kline_metrics={"pct1h": 0.45, "pct4h": 1.15, "kyleLambdaRecentBpsPerM": 6.2, "kyleLambdaPriorBpsPerM": 4.8, "kyleImpactRatio": 1.29},
        agg_seg={"whaleNetUsd": 350_000.0, "priorBigNetUsd": 120_000.0, "recentBigNetUsd": 230_000.0},
        cohorts={"topPosRatioDelta1h": 0.04, "globalRatioDelta1h": -0.01, "oiDelta1hPct": 0.65, "oiQuadrant": "NEW_LONGS", "takerBuySellRatio": 1.22},
        hl_recent={"takerNetUsd": 90_000.0},
        cross_venue={"comexBasisBps": 4.0},
    )
    assert pushing["pushStatus"] == "PUSHING_UP"
    assert pushing["stopConfidenceScore"] == 0

    stopped = ef.detect_push_exhaustion(
        kline_metrics={"pct1h": 0.18, "pct4h": 0.90, "kyleLambdaRecentBpsPerM": 1.1, "kyleLambdaPriorBpsPerM": 5.5, "kyleImpactRatio": 0.20},
        agg_seg={"whaleNetUsd": -180_000.0, "priorBigNetUsd": 320_000.0, "recentBigNetUsd": -240_000.0},
        cohorts={"topPosRatioDelta1h": -0.05, "globalRatioDelta1h": 0.03, "oiDelta1hPct": -0.35, "oiQuadrant": "SHORT_COVERING", "takerBuySellRatio": 0.85},
        hl_recent={"takerNetUsd": -45_000.0},
        cross_venue={"comexBasisBps": -26.0},
    )
    assert stopped["pushStatus"] == "STOPPED_UP_PUSH"
    assert stopped["stopConfidenceScore"] == 100
    assert all(sig["triggered"] for sig in stopped["stoppingSignals"])


def test_xau_ignores_gram_gau_unit_mismatch(monkeypatch):
    ef._TTL_CACHE.clear()
    monkeypatch.setattr(ef, "_fetch_mt5_non_binance_quote", lambda _b: {"mt5Symbol": "GAUUSD.pi", "bid": 119.4, "ask": 119.5, "mid": 119.45, "spreadBps": 0.8})
    import builtins
    real_import = builtins.__import__
    def _no_mt5(name, *args, **kwargs):
        if name == "MetaTrader5":
            raise ImportError("no mt5")
        return real_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", _no_mt5)
    assert ef._fetch_same_scale_mt5_quote("XAU") is None


def test_fx_returns_unsupported_without_network(monkeypatch):
    def _fail(*_args, **_kwargs):
        raise AssertionError("network must not be called for spot FX")

    monkeypatch.setattr(ef, "_http_get_json", _fail)
    monkeypatch.setattr(ef, "_post_hl_info", _fail)
    res = ef.build_entity_flow_payload("EURUSD")
    assert res["ok"] is True
    assert res["supported"] is False


def test_build_entity_flow_payload_and_http_route(monkeypatch):
    ef._TTL_CACHE.clear()
    klines = []
    px = 4500.0
    for i in range(60):
        px += 1.0 if i < 30 else 0.1
        qv = 1_500_000.0
        tbq = 1_050_000.0 if i < 30 else 800_000.0
        klines.append([1700000000000 + i * 300_000, str(px - 0.5), str(px + 1), str(px - 1), str(px), "300", 1700000000000 + i * 300_000, str(qv), 50, "200", str(tbq), "0"])

    def _mock_get(url: str, timeout: float = 4.0):
        if "/fapi/v1/klines" in url:
            return klines
        if "openInterestHist" in url:
            return [{"sumOpenInterestValue": "250000000"} for _ in range(5)] + [{"sumOpenInterestValue": "254000000"}]
        if "topLongShortPositionRatio" in url:
            return [{"longShortRatio": "1.30"} for _ in range(5)] + [{"longShortRatio": "1.36"}]
        if "topLongShortAccountRatio" in url:
            return [{"longShortRatio": "1.18"}]
        if "globalLongShortAccountRatio" in url:
            return [{"longShortRatio": "1.05"}]
        if "takerlongshortRatio" in url:
            return [{"buySellRatio": "1.12"}]
        if "aggTrades" in url:
            return [{"p": "4530", "q": "30", "m": False, "T": 1700000000000}, {"p": "4531", "q": "1", "m": True, "T": 1700000010000}]
        if "publicreporting.cftc.gov" in url:
            return [{"report_date_as_yyyy_mm_dd": "2026-12-08", "open_interest_all": "350000", "change_in_open_interest_all": "1000", "m_money_positions_long_all": "120000", "m_money_positions_short_all": "25000", "change_in_m_money_long_all": "1000", "change_in_m_money_short_all": "-500", "swap_positions_long_all": "20000", "swap__positions_short_all": "200000", "change_in_swap_long_all": "0", "change_in_swap_short_all": "500"}]
        if "PAXGUSDT" in url:
            return {"symbol": "PAXGUSDT", "price": "4528.50"}
        return []

    monkeypatch.setattr(ef, "_http_get_json", _mock_get)
    monkeypatch.setattr(ef, "_post_hl_info", lambda *_a, **_k: [])
    monkeypatch.setattr(ef, "_fetch_same_scale_mt5_quote", lambda _b: {"mt5Symbol": "XAUUSD.pi", "bid": 4529.0, "ask": 4529.8, "mid": 4529.4, "spreadBps": 1.77})
    monkeypatch.setattr(ef, "_fetch_hl_open_positions", lambda _s: [])
    monkeypatch.setitem(sys.modules, "yfinance", None)

    srv = server.ReusableThreadingHTTPServer(("127.0.0.1", 0), server.LiqHandler)
    worker = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    worker.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
        conn.request("GET", "/api/liq/entity-flow?sym=XAU&include_pos=0")
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        conn.close()
        assert resp.status == 200
        assert body["ok"] is True
        assert body["supported"] is True
        assert body["sym"] == "XAU"
        assert body["hlCoin"] == "xyz:GOLD"
        assert body["cot"]["available"] is True
        assert body["crossVenue"]["paxgPrice"] == 4528.5
        assert len(body["stoppingSignals"]) == 5
    finally:
        srv.shutdown()
        srv.server_close()
        worker.join(timeout=3)
