"""Tests for narrative scraper hygiene (stale-tweet filtering, ambiguous ticker matching, Deribit expiry parsing)."""
from __future__ import annotations

from datetime import datetime, timezone

from scripts.deep_4h_narrative_scraper import (
    ASSET_ALIASES,
    SPAM_RE,
    _is_fresh_x_post,
    _parse_deribit_expiry_utc,
    _tag_asset_catalysts,
)


def test_is_fresh_x_post_filters_pinned_old_iso_and_past_years() -> None:
    now = datetime(2026, 12, 25, 5, 0, tzinfo=timezone.utc)
    assert _is_fresh_x_post({"dt": "2026-12-24T20:00:00.000Z", "text": "Fresh BTC update"}, now_utc=now) is True
    assert _is_fresh_x_post({"dt": "2026-12-20T00:00:00.000Z", "text": "Old tweet"}, now_utc=now) is False
    assert _is_fresh_x_post({"dt": "15h", "text": "Fresh relative"}, now_utc=now) is True
    assert _is_fresh_x_post({"dt": "5d", "text": "Stale relative"}, now_utc=now) is False
    assert _is_fresh_x_post({"dt": "", "text": "Pinned | CoinGlass | Sep 25 | Old pinned post"}, now_utc=now) is False
    assert _is_fresh_x_post({"dt": "Feb 19, 2025", "text": "Crypto Rover | Feb 19, 2025 | ETF outflow"}, now_utc=now) is False
    assert _is_fresh_x_post({"dt": "", "text": "CoinGlass | Dec 2, 2024 | Old heatmap"}, now_utc=now) is False


def test_ambiguous_tickers_reject_common_english_words() -> None:
    hits = _tag_asset_catalysts([
        "Saylor posted an orange dot for Bitcoin near term and a link in bio",
        "Crude oil fell after Trump export controls headline",
    ])
    assert "DOT" not in hits
    assert "NEAR" not in hits
    assert "LINK" not in hits
    assert "BTC" in hits
    assert "CL" in hits  # via explicit 'crude oil' alias


def test_ambiguous_tickers_match_explicit_cashtag_or_full_name() -> None:
    hits = _tag_asset_catalysts([
        "$DOT liquidation spike while Polkadot OI climbs",
        "$NEAR breaks resistance; #LINK whales buy",
        "$SPCX Starlink update",
    ])
    assert "DOT" in hits
    assert "NEAR" in hits
    assert "LINK" in hits
    assert "SPCX" in hits
    assert ASSET_ALIASES["OP"].search("op-ed article") is None
    assert ASSET_ALIASES["OP"].search("$OP breakout") is not None


def test_spam_re_drops_generic_guide_pages() -> None:
    assert SPAM_RE.search("Previous Day High and Low Trading Strategy: Complete Guide") is not None
    assert SPAM_RE.search("Fed holds rates steady as Core PCE ticks to 3.4%") is None


def test_parse_deribit_expiry_utc() -> None:
    dt = _parse_deribit_expiry_utc("25DEC26")
    assert dt == datetime(2026, 12, 25, 8, 0, tzinfo=timezone.utc)
    assert _parse_deribit_expiry_utc("BAD") is None


def test_parse_usd_flow_and_summarize_excludes_stables() -> None:
    from scripts.cg_flows_cdp import parse_usd_flow, summarize_flow_rows

    assert parse_usd_flow("+$245.77M") == 245_770_000.0
    assert parse_usd_flow("-$37.08M") == -37_080_000.0
    assert parse_usd_flow("+$266.73K") == 266_730.0
    assert parse_usd_flow("-$1.94B") == -1_940_000_000.0
    assert parse_usd_flow("+$0") == 0.0
    assert parse_usd_flow("-") is None

    rows = [
        {"symbol": "BTC", "15m": -10e6, "1h": 50e6, "4h": 100e6, "12h": 200e6, "24h": 300e6},
        {"symbol": "USDC", "15m": -50e6, "1h": -50e6, "4h": -500e6, "12h": -500e6, "24h": -500e6},
        {"symbol": "ETH", "15m": -5e6, "1h": 10e6, "4h": 20e6, "12h": 40e6, "24h": 50e6},
    ]
    sm = summarize_flow_rows(rows)
    assert sm["n_non_stable"] == 2
    assert sm["top20_usd"]["4h"] == 120e6  # USDC excluded!
    assert sm["btc_all3_pos"] is True and sm["top20_all3_pos"] is True and sm["all3_pos_cnt"] == 2


def test_continuous_flow_liq_regime_transitions() -> None:
    from scripts.continuous_narrative_sync import evaluate_flow_liq_regime

    bull_fut = {"status": "OK", "summary": {"top20_usd": {"15m": -5e6, "4h": 100e6}, "btc_all3_pos": True, "top20_all3_pos": True, "top20_all3_neg": False}}
    bull_spot = {"status": "OK", "summary": {"top20_usd": {"15m": -2e6, "4h": 80e6}, "btc_all3_pos": True, "top20_all3_pos": True, "top20_all3_neg": False, "majors": {"BTC": {"24h": 5e8}, "ETH": {"24h": 6e7}, "BNB": {"24h": 1e6}, "SOL": {"24h": 1e7}}}}
    sqz_liq = {"assets_with_liq_24h": 48, "imb_24h": 0.36, "imb_12h": 0.64, "imb_4h": 0.66, "imb_1h": 0.90}

    r1 = evaluate_flow_liq_regime(bull_fut, bull_spot, sqz_liq, rest_spot={"all3_24h_pos": True})
    assert r1["regime"] == "FLOW_SQUEEZE_HOLD" and r1["score_adj"] == 20
    assert any("MKT_SQZ_VETO" in x for x in r1["reasons"])
    assert any("DUAL_FLOW_BULL" in x for x in r1["reasons"])
    assert "15M_REVERSAL_WATCH(fut+spot_15m<0)" in r1["alerts"]

    # Synchronized BTC+ETH+SOL 24h spot buying holds even when mkt_imb_24h <= +0.30
    calm_liq = {"assets_with_liq_24h": 48, "imb_24h": 0.12}
    neut_fut = {"status": "OK", "summary": {"top20_usd": {"15m": 1e6, "4h": -10e6}, "btc_all3_pos": False, "top20_all3_pos": False, "top20_all3_neg": False}}
    r2 = evaluate_flow_liq_regime(neut_fut, bull_spot, calm_liq, rest_spot={"all3_24h_pos": True})
    assert r2["regime"] == "FLOW_SQUEEZE_HOLD" and any("SPOT_ALL3_24H_BULL" in x for x in r2["reasons"])

    # Bear flow active when all three squeeze conditions absent & bear flow present
    bear_fut = {"status": "OK", "summary": {"top20_usd": {"15m": -10e6, "4h": -100e6}, "btc_all3_pos": False, "top20_all3_pos": False, "top20_all3_neg": True}}
    bear_spot = {"status": "OK", "summary": {"top20_usd": {"15m": -5e6, "4h": -60e6}, "btc_all3_pos": False, "top20_all3_pos": False, "top20_all3_neg": True, "majors": {}}}
    bear_liq = {"assets_with_liq_24h": 48, "imb_24h": -0.35}
    r3 = evaluate_flow_liq_regime(bear_fut, bear_spot, bear_liq, rest_spot={"all3_24h_pos": False})
    assert r3["regime"] == "FLOW_BEAR_ACTIVE" and r3["score_adj"] == -15
    assert "DUAL_FLOW_BEAR_ALIGNED(fut+spot_4_12_24h<0)" in r3["alerts"]


def test_continuous_sync_only_touches_crypto_subset(tmp_path: Path, monkeypatch) -> None:
    import json
    from scripts import continuous_narrative_sync as cns

    mn_file = tmp_path / "macro_narrative.json"
    mn_file.write_text(json.dumps({
        "version": 1,
        "mode": "NARRATIVE_JSON_Z2_BOS_ONLY",
        "composite_macro_score": -32,
        "composite_macro_parts": {"liq_imb": -10},
        "composite_macro_regime": "RISK_OFF_SHORT",
        "assets": {
            "BTC": {"narrative": "SHORT", "enabled": True, "tradeable": True},
            "ETH": {"narrative": "SHORT", "enabled": True, "tradeable": True},
            "XAU": {"narrative": "SHORT", "enabled": True, "tradeable": True},
            "USDJPY": {"narrative": "LONG", "enabled": True, "tradeable": True},
            "QQQ": {"narrative": "LONG", "enabled": True, "tradeable": True},
        },
    }), encoding="utf-8")

    monkeypatch.setattr(cns, "MN_PATH", mn_file)
    monkeypatch.setattr(cns, "LIVE_FLOW_OUT", tmp_path / "live_flows.json")
    monkeypatch.setattr(cns, "invalidate_macro_narrative_cache", lambda: None)
    monkeypatch.setattr(cns, "read_coinglass_flows_cdp", lambda **kw: {"futures": {"status": "TAB_NOT_OPEN"}, "spot": {"status": "TAB_NOT_OPEN"}})
    monkeypatch.setattr(cns, "fetch_rest_spot_4h_summary", lambda: {"ok": True, "all3_24h_pos": True, "assets": {}})

    class _FakeResp:
        def __init__(self, payload: bytes) -> None:
            self._p = payload
        def read(self) -> bytes:
            return self._p

    fake_status = json.dumps({
        "market_liq_regime": {"assets_with_liq_24h": 48, "imb_24h": 0.42},
        "assets": [
            {"sym": "BTC", "ema233_4h": 53000.0, "d_ema233_pct": -5.0},
            {"sym": "ETH", "ema233_4h": 1620.0, "d_ema233_pct": -1.5},
            {"sym": "XAU", "ema233_4h": 3700.0, "d_ema233_pct": -1.5},
            {"sym": "QQQ", "ema233_4h": 660.0, "d_ema233_pct": 2.4},
        ],
    }).encode("utf-8")
    monkeypatch.setattr(cns.urllib.request, "urlopen", lambda *a, **kw: _FakeResp(fake_status))

    res = cns.run_sync(open_if_missing=False)
    assert res["flow_regime"] == "FLOW_SQUEEZE_HOLD"
    saved = json.loads(mn_file.read_text(encoding="utf-8"))["assets"]
    assert saved["BTC"]["narrative"] == "MIXED"
    assert saved["ETH"]["narrative"] == "MIXED"
    # TradFi & FX outside crypto scope MUST remain completely untouched!
    assert saved["XAU"]["narrative"] == "SHORT"
    assert saved["USDJPY"]["narrative"] == "LONG"
    assert saved["QQQ"]["narrative"] == "LONG"


