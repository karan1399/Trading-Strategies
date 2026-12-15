from __future__ import annotations

import json
from pathlib import Path

import pytest

from liquidation_terminal.engine import liq_z2_tracker as z2_mod
from liquidation_terminal.engine import macro_narrative as narr_mod
from liquidation_terminal.engine.live_trade_store import LiveTradeStore
from scripts.ff_news_narrative_cron import evaluate_narrative_updates


def _candles_z2_fixture(*, side: str = "short", px: float = 100.0) -> list[dict]:
    t0 = 1_760_000_000 - (1_760_000_000 % 1800)
    is_short = side == "short"
    rows = []
    for i in range(105):
        rows.append({
            "time": t0 + i * 1800,
            "open": px + 0.5,
            "high": px + 1.5,
            "low": px - 1.5,
            "close": px,
            "qvol": 10_000_000.0 + (i % 5) * 350_000.0,
            "atr": 4.0,
            "synthShortLiqUsd": 10_000.0 + (i % 5) * 1500.0,
            "synthLongLiqUsd": 10_000.0 + (i % 5) * 1500.0,
            "liqSource": "synth_wt",
            "fr": 0.0001,
        })
    # Spike bar 96 with Z > 3 on chosen side, high volume, closing on the extended side of Day VWAP
    rows[96].update({
        "high": px + (2.0 if is_short else -2.0),
        "low": px - (2.0 if is_short else 5.0),
        "close": px + (0.4 if is_short else -3.5),
        "qvol": 28_000_000.0,
        "synthShortLiqUsd": 15_000_000.0 if is_short else 10_000.0,
        "synthLongLiqUsd": 15_000_000.0 if not is_short else 10_000.0,
    })
    # Bar 97 closes past spike candle's low (SHORT) or high while still < Day VWAP (LONG) -> BOS confirmation
    rows[97].update({
        "high": px + (0.5 if is_short else -0.5),
        "low": px - (4.0 if is_short else 3.5),
        "close": px - 3.0 if is_short else px - 1.0,
    })
    return rows


# Deterministic fallback mirroring the operator's live data/macro_narrative.json
# for clean clones / CI where the gitignored file is absent. Whenever the real
# file IS present it is loaded and validated directly instead (see the
# `narrative_cfg_path` fixture below) — this fixture only reproduces the
# narrative state the assertions below depend on:
#   BTC/ETH/XAU/XAG SHORT tradeable · USDCHF LONG · USDJPY MIXED blocked.
DETERMINISTIC_NARRATIVE_FIXTURE: dict = {
    "version": 1,
    "mode": "NARRATIVE_JSON_Z2_BOS_ONLY",
    "skip_mixed": True,
    "allow_sqz": False,
    "assets": {
        "BTC": {"narrative": "SHORT", "tradeable": True, "enabled": True, "reason": "Fed tightening + elevated VIX risk-off"},
        "ETH": {"narrative": "SHORT", "tradeable": True, "enabled": True, "reason": "High-beta liquidity drag under tight Fed policy"},
        "SOL": {"narrative": "SHORT", "tradeable": True, "enabled": True, "reason": "High-beta liquidity bleed tracking BTC"},
        "XRP": {"narrative": "SHORT", "tradeable": True, "enabled": True, "reason": "Macro deleveraging pressure on altcoin flows"},
        "XAU": {"narrative": "SHORT", "tradeable": True, "enabled": True, "reason": "Hawkish Fed, DXY >= 104.5 and US10Y >= 4.75%"},
        "XAG": {"narrative": "SHORT", "tradeable": True, "enabled": True, "reason": "Dual rate/risk-off drag on silver"},
        "USDCHF": {"narrative": "LONG", "tradeable": True, "enabled": True, "reason": "SNB zero-rate hold vs Fed carry spread"},
        "USDJPY": {"narrative": "MIXED", "tradeable": False, "enabled": True, "reason": "MoF/Katayama verbal warning vs US10Y carry"},
        "EURUSD": {"narrative": "MIXED", "tradeable": False, "enabled": True, "reason": "ECB hike pricing vs DXY strength"},
        "GBPUSD": {"narrative": "MIXED", "tradeable": False, "enabled": True, "reason": "BoE hike consensus vs UK GDP stagnation"},
        "AUDUSD": {"narrative": "MIXED", "tradeable": False, "enabled": True, "reason": "RBA pause vs high VIX"},
        "USDCAD": {"narrative": "MIXED", "tradeable": False, "enabled": True, "reason": "BoC hikes vs DXY strength"},
        "NZDUSD": {"narrative": "MIXED", "tradeable": False, "enabled": True, "reason": "RBNZ measured-pace pushback"},
    },
}


@pytest.fixture
def narrative_cfg_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Validate the real data/macro_narrative.json whenever present; deterministic fixture otherwise."""
    if narr_mod.MACRO_NARRATIVE_PATH.is_file():
        narr_mod.invalidate_macro_narrative_cache()
        yield narr_mod.MACRO_NARRATIVE_PATH
        narr_mod.invalidate_macro_narrative_cache()
        return
    fixture_path = tmp_path / "macro_narrative_fixture.json"
    fixture_path.write_text(json.dumps(DETERMINISTIC_NARRATIVE_FIXTURE, indent=2), encoding="utf-8")
    monkeypatch.setattr(narr_mod, "MACRO_NARRATIVE_PATH", fixture_path)
    yield fixture_path
    narr_mod.invalidate_macro_narrative_cache()


def test_macro_narrative_json_gates_and_mixed_block(tmp_path: Path, monkeypatch, narrative_cfg_path: Path) -> None:
    cfg = narr_mod.load_macro_narrative()
    assert cfg["ok"] is True
    assert cfg["mode"] == "NARRATIVE_JSON_Z2_BOS_ONLY"
    for s_short in ("BTC", "ETH", "XAU", "XAG"):
        info_s = narr_mod.get_asset_narrative(s_short, cfg)
        assert info_s["narrative"] == "SHORT"
        assert info_s["tradeable"] is bool(info_s["enabled"])
    for s_req in ("BTC", "ETH"):
        assert narr_mod.get_asset_narrative(s_req, cfg)["tradeable"] is True
    assert narr_mod.get_asset_narrative("USDCHF", cfg)["narrative"] == "LONG"
    assert narr_mod.get_asset_narrative("USDJPY", cfg)["tradeable"] is False
    assert narr_mod.get_asset_narrative("USDJPY", cfg)["narrative"] == "MIXED"
    assert narr_mod.get_asset_narrative("UNLISTED_FOO", cfg)["tradeable"] is False

    # Build a BULLISH 4H trend (Price > EMA233) and verify SHORT JSON narrative STILL fires Z2 + BOS!
    trend_bull = [{"time": 1_750_000_000 + k * 14400, "close": 50.0 + k * 0.1} for k in range(260)]
    c30_short = _candles_z2_fixture(side="short", px=100.0)
    cutoff = c30_short[-1]["time"] + 1800

    res_short = z2_mod.scan_candles_z2_state(
        "BTC", c30_short, trend_bull, cutoff, narrative_bias="SHORT", allow_sqz=False
    )
    assert res_short["allowedSide"] == "short"
    assert len(res_short["signals"]) == 1
    assert res_short["signals"][0]["side"] == "short"
    assert res_short["signals"][0]["setupTag"] == "Z2"

    # Opposite case: BEARISH 4H trend + LONG JSON narrative still fires LONG Z2 + BOS
    trend_bear = [{"time": 1_750_000_000 + k * 14400, "close": 200.0 - k * 0.1} for k in range(260)]
    c30_long = _candles_z2_fixture(side="long", px=100.0)
    res_long = z2_mod.scan_candles_z2_state(
        "USDCHF", c30_long, trend_bear, c30_long[-1]["time"] + 1800, narrative_bias="LONG", allow_sqz=False
    )
    assert res_long["allowedSide"] == "long"
    assert len(res_long["signals"]) == 1
    assert res_long["signals"][0]["side"] == "long"

    # MIXED & NONE must return ZERO signals and ZERO watches
    res_mixed = z2_mod.scan_candles_z2_state(
        "USDJPY", c30_short, trend_bear, cutoff, narrative_bias="MIXED", allow_sqz=False
    )
    assert res_mixed["signals"] == []
    assert res_mixed["watches"] == []
    assert res_mixed["filteredReason"] == "MIXED_NO_TRADE"

    # Tracker with narrative_only=True only scans tradeable JSON symbols and archives MIXED/non-JSON rows
    store = LiveTradeStore(tmp_path / "narr.db")
    try:
        t_bar = c30_short[97]["time"]
        store.sync_z2_trades([
            {"sym": "USDJPY", "side": "short", "spikeAt": t_bar - 1800, "confirmBarAt": t_bar, "confirmedAt": t_bar + 1800, "confirmClose": 161.0, "sl": 162.0, "tp2r": 157.5, "liquidationUsd": 5e6},
            {"sym": "BTC", "side": "short", "spikeAt": t_bar - 1800, "confirmBarAt": t_bar, "confirmedAt": t_bar + 1800, "confirmClose": 46000.0, "sl": 46500.0, "tp2r": 44250.0, "liquidationUsd": 8e6},
            {"sym": "ETH", "side": "short", "setupTag": "SQZ", "spikeAt": t_bar - 1800, "confirmBarAt": t_bar, "confirmedAt": t_bar + 1800, "confirmClose": 1430.0, "sl": 1450.0, "tp2r": 1380.0, "liquidationUsd": 0.0},
        ], setup_type=z2_mod.Z2_SETUP_TYPE, now_ts=t_bar + 2000)
        assert len(store.get_z2_state_snapshot()["z2_trades"]) == 3

        monkeypatch.setattr(
            z2_mod,
            "build_spike_feed_payload",
            lambda sym, tf="30m", window="14d": {
                "ok": True,
                "sym": sym,
                "generatedAt": cutoff,
                "candles": c30_long if sym == "USDCHF" else c30_short,
                "trendCandles": trend_bull,
                "narrativeOnly": True,
                "narrative": narr_mod.get_asset_narrative(sym, cfg)["narrative"],
                "allowSqz": False,
            },
        )
        tr = z2_mod.LiqZ2DryTracker(store, narrative_only=True)
        snap = tr.step_once(now_ts=cutoff)
        assert "MIXED Blocked" in snap["strategy_profile"]
        kept_syms = {r["sym"] for r in store.get_z2_state_snapshot()["z2_trades"]}
        assert "USDJPY" not in kept_syms
        assert "USDCAD" not in kept_syms
        assert "BTC" in kept_syms
        if narr_mod.get_asset_narrative("XAU", cfg)["tradeable"]:
            assert "XAU" in kept_syms
        else:
            assert "XAU" not in kept_syms
        assert all(r.get("setup_tag") == "Z2" for r in store.get_z2_state_snapshot()["z2_trades"])
    finally:
        store.close()


def test_ff_cron_evaluator_flips_narratives_on_macro_shift(narrative_cfg_path: Path) -> None:
    cfg = json.loads(narrative_cfg_path.read_text(encoding="utf-8"))
    for ent in (cfg.get("assets") or {}).values():
        if isinstance(ent, dict):
            ent["enabled"] = True
    # Ensure HYPE is absent initially so the test verifies safe disabled-by-default onboarding
    cfg.setdefault("assets", {}).pop("HYPE", None)
    nxt, changes = evaluate_narrative_updates(
        cfg,
        events=[{"id": "999001", "ccy": "JPY", "impact": "high", "name": "BOJ Policy Rate", "actual": "1.50%", "forecast": "1.25%", "actualBetterWorse": 1}],
        headlines=["BOJ hikes policy rate to 1.50% as wage gains accelerate"],
        quotes={"dxy": 103.1, "us10y": 4.55, "vix": 18.2, "btc": 51200.0},
        now_iso="2026-12-18T04:00:00+00:00",
    )
    flipped = {c["sym"]: (c["from"], c["to"]) for c in changes}
    assert flipped["XAU"] == ("SHORT", "LONG")
    assert flipped["USDJPY"] == ("MIXED", "SHORT")
    assert flipped["BTC"] == ("SHORT", "MIXED")
    assert nxt["assets"]["XAU"]["tradeable"] is True
    assert nxt["assets"]["BTC"]["tradeable"] is False


def test_synth_of_runtime_adaptive_floor_and_forming_short_watch() -> None:
    t0 = 1_760_000_000 - (1_760_000_000 % 1800)
    rows: list[dict] = []
    # High qvol (~$90M/bar) with realistic synth_of_runtime liquidations (~$2k median, $24k spike)
    for i in range(100):
        rows.append({
            "time": t0 + i * 1800,
            "open": 3710.0,
            "high": 3720.0,
            "low": 3705.0,
            "close": 3715.0,
            "qvol": 90_000_000.0 + (i % 5) * 1_500_000.0,
            "atr": 14.0,
            "synthShortLiqUsd": 1_800.0 + (i % 4) * 550.0,
            "synthLongLiqUsd": 1_800.0 + (i % 4) * 550.0,
            "liqSource": "synth_of_runtime",
            "isClosed": True,
        })
    # Forming tail bar at index 100 hits short-liq spike $24,200 (< 0.0025 * 90M = $225k) with strong volume
    rows.append({
        "time": t0 + 100 * 1800,
        "open": 3716.9,
        "high": 3737.9,
        "low": 3716.4,
        "close": 3735.8,
        "qvol": 145_000_000.0,
        "atr": 14.0,
        "synthShortLiqUsd": 24_200.0,
        "synthLongLiqUsd": 2_200.0,
        "liqSource": "synth_of_runtime",
        "isClosed": False,
    })
    trend = [{"time": 1_750_000_000 + k * 14400, "close": 3800.0} for k in range(260)]
    cutoff = rows[-1]["time"] + 1200  # 20m into the forming 30m candle

    res = z2_mod.scan_candles_z2_state(
        "XAU", rows, trend, cutoff, narrative_bias="SHORT", allow_sqz=False
    )
    assert res["signals"] == []  # forming candle must never confirm a BOS entry
    assert len(res["watches"]) == 1
    w = res["watches"][0]
    assert w["side"] == "short"
    assert w["isForming"] is True
    assert w["spikeAt"] == rows[-1]["time"]
    assert w["triggerPrice"] == 3716.4
    assert w["zScore"] > 2.0


def test_narrative_mode_rejects_sub_05_volz_and_shifts_on_qualified_volz() -> None:
    c30 = _candles_z2_fixture(side="short", px=44.0)
    c30[96].update({"low": 43.58, "high": 44.10, "close": 43.95})
    # Bar 97 does not confirm below 43.58; Bar 99 hits newer Z>2 spike with sub-0.5 VolZ and higher low 44.17
    c30[97].update({"high": 44.20, "low": 43.75, "close": 44.10})
    c30[98].update({"high": 44.30, "low": 43.90, "close": 44.20})
    c30[99].update({
        "high": 44.50,
        "low": 44.17,
        "close": 44.47,
        "qvol": 9_800_000.0,  # VolZ < 0 against 10M-28M history
        "synthShortLiqUsd": 14_000_000.0,
    })
    # Keep trailing bars 100..104 above bar 99's low (44.17) so watch stays active on Wait list
    for k in range(100, len(c30)):
        c30[k].update({"high": 44.60, "low": 44.20, "close": 44.40})
    trend = [{"time": 1_750_000_000 + k * 14400, "close": 47.0} for k in range(260)]
    low_vol_res = z2_mod.scan_candles_z2_state(
        "XAG", c30, trend, c30[-1]["time"] + 1800, narrative_bias="SHORT", allow_sqz=False
    )
    assert len(low_vol_res["watches"]) == 0

    c30[99]["qvol"] = 22_000_000.0  # Expanding VolZ >= 0.5 qualifies watch shift
    res = z2_mod.scan_candles_z2_state(
        "XAG", c30, trend, c30[-1]["time"] + 1800, narrative_bias="SHORT", allow_sqz=False
    )
    assert len(res["watches"]) == 1
    assert res["watches"][0]["spikeAt"] == c30[99]["time"]
    assert res["watches"][0]["triggerPrice"] == 44.17


def test_ff_deep_detail_and_full_article_reader_detects_conflicts(narrative_cfg_path: Path) -> None:
    from datetime import datetime, timezone

    cfg = json.loads(narrative_cfg_path.read_text(encoding="utf-8"))
    for ent in (cfg.get("assets") or {}).values():
        if isinstance(ent, dict):
            ent["enabled"] = True
    # Ensure HYPE is absent initially so the test verifies safe disabled-by-default onboarding
    cfg.setdefault("assets", {}).pop("HYPE", None)
    now_s = "2026-12-12T10:00:00+00:00"
    now_ts = int(datetime.fromisoformat(now_s).timestamp())

    events = [
        {"id": "155001", "dateline": now_ts - 86400, "ccy": "GBP", "impact": "high", "name": "GDP m/m", "actual": "0.0%", "forecast": "0.1%", "actualBetterWorse": 2, "revisionBetterWorse": 0},
        {"id": "155002", "dateline": now_ts - 86400, "ccy": "CHF", "impact": "high", "name": "SNB Policy Rate", "actual": "0.00%", "forecast": "0.00%", "actualBetterWorse": 0, "revisionBetterWorse": 0},
    ]
    upcoming_events = [
        {"id": "155901", "dateline": now_ts + 432000, "ccy": "GBP", "impact": "high", "name": "Official Bank Rate", "forecast": "4.25%", "previous": "4.00%"},
        {"id": "155902", "dateline": now_ts + 435600, "ccy": "EUR", "impact": "high", "name": "Main Refinancing Rate", "forecast": "2.90%", "previous": "2.65%"},
    ]
    event_details = {
        "155001": {"id": "155001", "specs": {"Measures": "Monthly change in inflation-adjusted GDP"}, "related_stories": []},
        "155002": {"id": "155002", "specs": {"Measures": "SNB policy target"}, "related_stories": []},
    }
    news_articles = {
        "9001": {
            "id": "9001",
            "ts": now_ts - 3600,
            "title": "Standard Chartered says Bank of England to raise interest rates next week",
            "ff_copy": "Standard Chartered joins UBS Global Research in expecting a 25-basis-point hike on December 17.",
            "preview": "",
            "external_text": "",
        },
        "9002": {
            "id": "9002",
            "ts": now_ts - 3600,
            "title": "UK economy unexpectedly flatlines with no growth recorded in October",
            "ff_copy": "GDP was 0% in October after services sector contracted.",
            "preview": "",
            "external_text": "",
        },
        "9003": {
            "id": "9003",
            "ts": now_ts - 3600,
            "title": "The final hike?: ECB Preview",
            "ff_copy": "ECB officials have telegraphed a rate hike next week. A 25bp hike to 2.75% is widely expected.",
            "preview": "",
            "external_text": "",
        },
    }

    nxt, _ = evaluate_narrative_updates(
        cfg,
        events=events,
        headlines=["Standard Chartered says Bank of England to raise interest rates next week"],
        quotes={"dxy": 105.49, "us10y": 4.88, "vix": 23.25, "btc": 47500.0},
        now_iso=now_s,
        upcoming_events=upcoming_events,
        event_details=event_details,
        news_articles=news_articles,
    )
    cov = nxt["macro_state"]["detail_reading_coverage"]
    assert cov["high_med_details_matched"] == 2
    assert cov["news_full_copy_read"] == 3
    assert nxt["assets"]["GBPUSD"]["narrative"] == "MIXED"
    assert nxt["assets"]["GBPUSD"]["tradeable"] is False
    assert nxt["assets"]["USDCHF"]["narrative"] == "LONG"
    assert nxt["assets"]["USDCHF"]["tradeable"] is True
    assert nxt["assets"]["XAU"]["narrative"] == "SHORT"


def test_asset_liq_bos_toggle_persistence_and_cron_preservation(tmp_path: Path) -> None:
    cfg_path = tmp_path / "macro_narrative.json"
    cfg_path.write_text(
        json.dumps(
            {
                "version": 1,
                "mode": "NARRATIVE_JSON_Z2_BOS_ONLY",
                "skip_mixed": True,
                "allow_sqz": False,
                "assets": {
                    "BTC": {"narrative": "SHORT", "tradeable": True, "enabled": True, "reason": "Macro risk-off"},
                    "USDCHF": {"narrative": "LONG", "tradeable": True, "enabled": True, "reason": "SNB spread"},
                },
            }
        ),
        encoding="utf-8",
    )

    off_cfg = narr_mod.set_asset_enabled("BTCUSDT", False, path=cfg_path)
    assert off_cfg["assets"]["BTC"]["enabled"] is False
    assert off_cfg["assets"]["BTC"]["narrative"] == "SHORT"
    assert off_cfg["assets"]["BTC"]["tradeable"] is False
    assert "BTC" in off_cfg["disabled_assets"]
    assert ("BTC", "short") not in narr_mod.narrative_allowed_pairs(off_cfg)
    assert ("USDCHF", "long") in narr_mod.narrative_allowed_pairs(off_cfg)

    btc_info = narr_mod.get_asset_narrative("BTC", off_cfg)
    assert btc_info["enabled"] is False
    assert btc_info["tradeable"] is False
    assert btc_info["allowedSides"] == ()

    c30 = _candles_z2_fixture(side="short", px=100.0)
    trend = [{"time": 1_750_000_000 + k * 14400, "close": 50.0 + k * 0.1} for k in range(260)]
    cutoff = c30[-1]["time"] + 1800
    enabled_scan = z2_mod.scan_candles_z2_state(
        "BTC", c30, trend, cutoff, narrative_bias="SHORT", allow_sqz=False, enabled=True
    )
    assert len(enabled_scan["signals"]) == 1

    disabled_scan = z2_mod.scan_candles_z2_state(
        "BTC", c30, trend, cutoff, narrative_bias="SHORT", allow_sqz=False, enabled=False
    )
    assert disabled_scan["signals"] == []
    assert disabled_scan["watches"] == []
    assert disabled_scan["filteredReason"] == "DISABLED_BY_TOGGLE"

    # Cron refresh must preserve enabled=False instead of silently re-arming BTC
    nxt_cfg, _ = evaluate_narrative_updates(
        off_cfg,
        events=[],
        headlines=[],
        quotes={"dxy": 105.5, "us10y": 4.88, "vix": 23.25, "btc": 47500.0},
        now_iso="2026-12-12T10:25:00+00:00",
    )
    assert nxt_cfg["assets"]["BTC"]["enabled"] is False
    assert nxt_cfg["assets"]["BTC"]["tradeable"] is False

    # Re-enabling restores tradeable SHORT gating
    on_cfg = narr_mod.set_asset_enabled("BTC", True, path=cfg_path)
    assert on_cfg["assets"]["BTC"]["enabled"] is True
    assert on_cfg["assets"]["BTC"]["tradeable"] is True
    assert ("BTC", "short") in narr_mod.narrative_allowed_pairs(on_cfg)


def test_run_once_preserves_narratives_when_ff_cdp_fails(tmp_path: Path, monkeypatch) -> None:
    import scripts.ff_news_narrative_cron as cron_mod

    cfg_path = tmp_path / "macro_narrative.json"
    cfg_path.write_text(
        json.dumps(
            {
                "version": 1,
                "mode": "NARRATIVE_JSON_Z2_BOS_ONLY",
                "skip_mixed": True,
                "allow_sqz": False,
                "macro_state": {"dxy": 105.0},
                "assets": {
                    "GBPUSD": {"narrative": "MIXED", "tradeable": False, "enabled": False, "conviction_score": -0.2},
                    "BTC": {"narrative": "SHORT", "tradeable": True, "enabled": True, "conviction_score": -10.9},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cron_mod, "LOG_PATH", tmp_path / "ff_cron.log")
    monkeypatch.setattr(
        cron_mod,
        "fetch_ff_live_via_cdp",
        lambda *args, **kwargs: {
            "ok": False,
            "reason": "cdp_eval_err:timeout",
            "events": [],
            "upcoming_events": [],
            "headlines": [],
            "news_items": [],
            "event_details": {},
            "news_articles": {},
            "calendar_days": 0,
        },
    )
    monkeypatch.setattr(cron_mod, "fetch_macro_quotes", lambda: {"dxy": 105.49, "btc": 48000.0})

    out = cron_mod.run_once(json_path=cfg_path)
    assert out["ok"] is True
    assert out["ff_ok"] is False
    assert out["changes"] == []
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["assets"]["GBPUSD"]["narrative"] == "MIXED"
    assert saved["assets"]["GBPUSD"]["conviction_score"] == -0.2
    assert saved["assets"]["BTC"]["narrative"] == "SHORT"
    assert saved["macro_state"]["last_ff_poll"]["ok"] is False


def test_coinglass_etf_parsers_and_conflict_scoring(narrative_cfg_path: Path) -> None:
    from scripts.ff_news_narrative_cron import (
        _parse_cg_coinbase_premium_payload,
        _parse_cg_etf_asset_payload,
        _parse_cg_etf_overview_payload,
        _parse_usd_compact,
    )

    assert _parse_usd_compact("-$197.20M") == -197_200_000.0
    assert _parse_usd_compact("+$50.43B") == 50_430_000_000.0
    assert _parse_usd_compact("-15.54K") == -15_540.0
    assert _parse_usd_compact("+0") == 0.0
    assert _parse_usd_compact("-") is None

    ov = _parse_cg_etf_overview_payload({
        "text": (
            "Last update : 2026-12-11\n"
            "Crypto ETF Fund Flow Flash: Latest Trading Day 2026-12-11 Outflow -$200.2M.\n"
            "Trading Note: Combine Coinbase Premium.\n"
            "Crypto ETF Net Inflow\n-$200,200,000\n"
            "Total Crypto ETF AUM\n$114,315,428,504\n"
            "Last Week\n+$503,808,676\n"
            "Last Month\n-$5,696,582,948\n"
            "Last Quarter\n-$8,244,223,421\n"
        ),
        "tables": [
            [["ETF", "Netflow"]],
            [["ETF", "Netflow", "Total AUM", "ETF Count"], ["Ethereum", "-$3,000,000", "$20,744,100,000", "9"]],
        ],
    })
    assert ov["daily_net_inflow_usd"] == -200_200_000.0
    assert ov["last_month_usd"] == -5_696_582_948.0
    assert ov["asset_summary_table"]["ETH"]["total_aum_usd"] == 20_744_100_000.0

    eth_parsed = _parse_cg_etf_asset_payload("ETH", {
        "url": "https://www.coinglass.com/etf/ethereum",
        "usdClicked": True,
        "text": "Last update(UTC) :2026-12-11\nTotal Net Assets\n$20.74B\n",
        "tables": [
            [["Time(UTC)", "ETHA Blackrock", "FETH Fidelity", "Total"]],
            [
                ["2026-12-11", "+42.90M", "-45.90M", "-3.00M"],
                ["2026-12-10", "+86.40M", "-67.30M", "+19.10M"],
                ["2026-12-09", "+33.70M", "-27.60M", "+6.10M"],
                ["2026-12-08", "+52.00M", "-62.30M", "-10.30M"],
                ["2026-12-07", "+27.70M", "-61.30M", "-33.60M"],
                ["Total", "+10.72B", "+2.23B", "+10.50B"],
            ],
        ],
    })
    assert eth_parsed["latest_day_usd"] == -3_000_000.0
    assert eth_parsed["flow_5d_usd"] == -21_700_000.0
    assert eth_parsed["cum_total_usd"] == 10_500_000_000.0
    assert eth_parsed["top_inflow_issuer_5d"]["issuer"] == "ETHA"
    assert eth_parsed["top_outflow_issuer_5d"]["issuer"] == "FETH"

    cb = _parse_cg_coinbase_premium_payload({
        "text": "Current Premium\n-0.06%\n30D Average\n-0.12%\nZ-Score (1Y)\n0.14\nNegative Streak\n81 day\n",
    })
    assert cb["current_premium_pct"] == -0.06
    assert cb["negative_streak_days"] == 81

    cfg = json.loads(narrative_cfg_path.read_text(encoding="utf-8"))
    for ent in (cfg.get("assets") or {}).values():
        if isinstance(ent, dict):
            ent["enabled"] = True
    # Ensure HYPE is absent initially so the test verifies safe disabled-by-default onboarding
    cfg.setdefault("assets", {}).pop("HYPE", None)

    from datetime import datetime, timezone
    now_s = "2026-12-13T20:00:00+00:00"
    now_ts = int(datetime.fromisoformat(now_s).timestamp())
    art = {"1": {"id": "1", "ts": now_ts - 600, "title": "Fed hawkish hike", "ff_copy": "Fed rate hike tightening", "preview": ""}}
    det = {"10": {"id": "10", "specs": {"Measures": "CPI"}}}

    # Strong positive BTC ETF inflows + positive Coinbase premium clashing with hawkish Fed + BTC < $48.5k => MIXED
    nxt_mix, _ = evaluate_narrative_updates(
        cfg,
        events=[{"id": "10", "dateline": now_ts - 600, "ccy": "USD", "impact": "high", "name": "Federal Funds Rate", "actual": "4.25%"}],
        headlines=[],
        quotes={"dxy": 105.4, "us10y": 4.88, "vix": 23.2, "btc": 47600.0, "gld_5d_pct": -1.76, "slv_5d_pct": -5.75},
        now_iso=now_s,
        event_details=det,
        news_articles=art,
        etf_data={
            "ok": True,
            "market": {"last_update": "2026-12-11", "last_month_usd": 2_500_000_000.0},
            "coinbase_premium": {"current_premium_pct": 0.09, "avg_30d_pct": 0.04, "positive_streak_days": 8, "negative_streak_days": 0},
            "assets": {
                "BTC": {"latest_day_date": "2026-12-11", "latest_day_usd": 450_000_000.0, "latest_2d_usd": 800_000_000.0, "flow_5d_usd": 1_600_000_000.0, "flow_10d_usd": 2_400_000_000.0, "cum_total_usd": 52e9, "total_aum_usd": 80e9},
                "ETH": eth_parsed,
                "HYPE": {"latest_day_date": "2026-12-11", "latest_day_usd": 0.0, "latest_2d_usd": -1_200_000.0, "flow_5d_usd": 500_000.0, "flow_10d_usd": 1_200_000.0, "cum_total_usd": -3_300_000.0, "total_market_cap_usd": 281_720_000.0},
            },
        },
    )
    assert nxt_mix["assets"]["BTC"]["narrative"] == "MIXED"
    assert nxt_mix["assets"]["ETH"]["narrative"] == "SHORT"
    assert "HYPE" in nxt_mix["assets"]
    assert nxt_mix["assets"]["HYPE"]["enabled"] is False
    assert nxt_mix["assets"]["HYPE"]["narrative"] == "SHORT"
    assert nxt_mix["assets"]["XAU"]["narrative"] == "SHORT"
    assert "GLD ETF 5d -1.76%" in nxt_mix["assets"]["XAU"]["reason"]

    # Dovish pivot + strong BTC ETF inflows => LONG
    nxt_long, _ = evaluate_narrative_updates(
        nxt_mix,
        events=[],
        headlines=[],
        quotes={"dxy": 102.8, "us10y": 4.45, "vix": 17.5, "btc": 52500.0},
        now_iso=now_s,
        event_details=det,
        news_articles=art,
        etf_data={
            "ok": True,
            "market": {"last_update": "2026-12-11", "last_month_usd": 2_500_000_000.0},
            "coinbase_premium": {"current_premium_pct": 0.09, "avg_30d_pct": 0.04, "positive_streak_days": 8, "negative_streak_days": 0},
            "assets": {
                "BTC": {"latest_day_date": "2026-12-11", "latest_day_usd": 450_000_000.0, "latest_2d_usd": 800_000_000.0, "flow_5d_usd": 1_600_000_000.0, "flow_10d_usd": 2_400_000_000.0, "cum_total_usd": 52e9, "total_aum_usd": 80e9},
            },
        },
    )
    assert nxt_long["assets"]["BTC"]["narrative"] == "LONG"
    assert nxt_long["assets"]["BTC"]["tradeable"] is True

    # US Equity Indices (SPY, QQQ, SP500) score SHORT on hawkish tightening & LONG on dovish easing
    cfg_idx = json.loads(json.dumps(nxt_mix))
    cfg_idx["assets"]["SPY"] = {"narrative": "MIXED", "enabled": True, "tradeable": False, "reason": "init"}
    cfg_idx["assets"]["QQQ"] = {"narrative": "MIXED", "enabled": True, "tradeable": False, "reason": "init"}
    cfg_idx["assets"]["SP500"] = {"narrative": "MIXED", "enabled": False, "tradeable": False, "reason": "init"}
    idx_short, _ = evaluate_narrative_updates(
        cfg_idx,
        events=[{"id": "10", "dateline": now_ts - 600, "ccy": "USD", "impact": "high", "name": "Federal Funds Rate", "actual": "4.25%"}],
        headlines=[],
        quotes={"dxy": 105.4, "us10y": 4.88, "vix": 23.25, "btc": 47600.0, "spy_5d_pct": -1.5, "qqq_5d_pct": -2.1},
        now_iso=now_s,
        event_details=det,
        news_articles=art,
    )
    assert idx_short["assets"]["SPY"]["narrative"] == "SHORT" and idx_short["assets"]["SPY"]["tradeable"] is True
    assert idx_short["assets"]["QQQ"]["narrative"] == "SHORT" and idx_short["assets"]["QQQ"]["tradeable"] is True
    assert idx_short["assets"]["SP500"]["narrative"] == "SHORT" and idx_short["assets"]["SP500"]["tradeable"] is False

    idx_long, _ = evaluate_narrative_updates(
        idx_short,
        events=[{"id": "11", "dateline": now_ts - 300, "ccy": "USD", "impact": "high", "name": "Federal Funds Rate", "actual": "3.25%"}],
        headlines=[],
        quotes={"dxy": 101.8, "us10y": 4.20, "vix": 16.0, "btc": 55000.0, "spy_5d_pct": 2.4, "qqq_5d_pct": 3.1},
        now_iso=now_s,
        event_details=det,
        news_articles={"2": {"id": "2", "ts": now_ts - 300, "title": "Fed rate cut", "ff_copy": "FOMC dovish pivot rate cut", "preview": ""}},
    )
    assert idx_long["assets"]["SPY"]["narrative"] == "LONG" and idx_long["assets"]["SPY"]["tradeable"] is True
    assert idx_long["assets"]["QQQ"]["narrative"] == "LONG" and idx_long["assets"]["QQQ"]["tradeable"] is True


def test_dry_closed_pnl_preserved_on_narrative_flip_and_fail_closed_gate(tmp_path: Path, monkeypatch) -> None:
    cfg_path = tmp_path / "macro_narrative.json"
    cfg_path.write_text(
        json.dumps(
            {
                "version": 1,
                "mode": "NARRATIVE_JSON_Z2_BOS_ONLY",
                "skip_mixed": True,
                "allow_sqz": False,
                "assets": {
                    "BTC": {"narrative": "SHORT", "tradeable": True, "enabled": True, "reason": "Macro short"},
                    "HYPE": {"narrative": "SHORT", "tradeable": False, "enabled": True, "reason": "Explicitly blocked"},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(narr_mod, "MACRO_NARRATIVE_PATH", cfg_path)
    narr_mod.invalidate_macro_narrative_cache()
    try:
        # 1. Explicit tradeable=False must stay consistent across get_asset_narrative & narrative_allowed_pairs
        assert narr_mod.get_asset_narrative("HYPE")["tradeable"] is False
        assert ("HYPE", "short") not in narr_mod.narrative_allowed_pairs()
        assert ("BTC", "short") in narr_mod.narrative_allowed_pairs()

        # 2. DRY_CLOSED settled P&L must NOT be erased when allowed pairs shrink or narrative flips
        store = LiveTradeStore(tmp_path / "pnl_preserve.db")
        try:
            c30 = _candles_z2_fixture(side="short", px=100.0)
            t_bar = c30[97]["time"]
            store.sync_z2_trades(
                [
                    {
                        "sym": "XAU",
                        "side": "short",
                        "spikeAt": t_bar - 3600,
                        "confirmBarAt": t_bar - 1800,
                        "confirmedAt": t_bar,
                        "confirmClose": 3500.0,
                        "sl": 3520.0,
                        "tp2r": 3430.0,
                        "liquidationUsd": 9e6,
                        "tradeStatus": "TP",
                        "exitAt": t_bar + 1800,
                        "exitPrice": 3430.0,
                        "realizedR": 3.5,
                    },
                    {
                        "sym": "USDJPY",
                        "side": "short",
                        "spikeAt": t_bar - 1800,
                        "confirmBarAt": t_bar,
                        "confirmedAt": t_bar + 1800,
                        "confirmClose": 161.0,
                        "sl": 162.0,
                        "tp2r": 157.5,
                        "liquidationUsd": 5e6,
                    },
                ],
                setup_type=z2_mod.Z2_SETUP_TYPE,
                now_ts=t_bar + 2000,
            )
            before_sum = store.get_dry_pnl_summary()
            assert before_sum["dry_closed"] > 0.0

            archived = store.archive_disallowed_z2_trades(
                frozenset({("BTC", "short")}), keep_setup=z2_mod.Z2_SETUP_TYPE, now_ts=t_bar + 2100, profile_name="NARRATIVE_JSON_Z2_BOS"
            )
            assert archived == 1  # USDJPY DRY_OPEN archived; settled XAU DRY_CLOSED preserved
            after_sum = store.get_dry_pnl_summary()
            assert after_sum["dry_closed"] == before_sum["dry_closed"]

            # 3. Dynamic re-latch & fail-closed on empty/corrupted JSON (including fresh boot!)
            tr = z2_mod.LiqZ2DryTracker(store, narrative_only=None)
            assert tr.narrative_only is True
            monkeypatch.setattr(z2_mod, "reconcile_open_z2_trades", lambda *_a, **_kw: {"checked": 0, "closed": 0, "sudo_latched": 0, "still_open": 0, "gap_unresolved": 0})
            cfg_path.write_text(json.dumps({"mode": "NARRATIVE_JSON_Z2_BOS_ONLY", "assets": {}}), encoding="utf-8")
            narr_mod.invalidate_macro_narrative_cache()
            tr_fresh_empty = z2_mod.LiqZ2DryTracker(store, narrative_only=None)
            snap_empty = tr_fresh_empty.step_once(now_ts=t_bar + 2300)
            assert "NARRATIVE_FAIL_CLOSED" in snap_empty["strategy_profile"]
            assert snap_empty["symbols_scanned"] == 0

            cfg_path.write_text("{corrupt json", encoding="utf-8")
            narr_mod.invalidate_macro_narrative_cache()
            snap_fc = tr.step_once(now_ts=t_bar + 2400)
            assert "NARRATIVE_FAIL_CLOSED" in snap_fc["strategy_profile"]
            assert snap_fc["symbols_scanned"] == 0
        finally:
            store.close()
    finally:
        narr_mod.invalidate_macro_narrative_cache()


def test_cron_hysteresis_regime_summary_and_fx_swept_pools() -> None:
    from liquidation_terminal.engine.z2_scores import Z2_SOURCES, score_z2_bar

    assert "fx_swept_pools" in Z2_SOURCES
    t0 = 1_760_000_000 - (1_760_000_000 % 1800)
    fx_rows = [
        {
            "time": t0 + i * 1800,
            "open": 0.65,
            "high": 0.652,
            "low": 0.648,
            "close": 0.65,
            "qvol": 100_000.0,
            "synthLongLiqUsd": 200.0 + (i % 4) * 50.0,
            "synthShortLiqUsd": 15000.0 if i == 60 else 200.0 + (i % 4) * 50.0,
            "liqSource": "fx_swept_pools",
            "isClosed": True,
        }
        for i in range(62)
    ]
    sc = score_z2_bar(fx_rows, 60)
    assert sc["short"] is not None and sc["short"]["z"] > 2.0

    # Hysteresis retains strong/elevated/riskoff flags in buffer bands & updates regime_summary live
    cfg0 = json.loads(json.dumps(DETERMINISTIC_NARRATIVE_FIXTURE))
    cfg0["macro_state"] = {"policy_rates": {"USD": 4.25, "CHF": 0.0, "AUD": 4.85, "EUR": 2.65, "GBP": 4.0, "JPY": 1.25, "CAD": 2.75, "NZD": 3.0}}
    step1, _ = evaluate_narrative_updates(
        cfg0,
        events=[],
        headlines=[],
        quotes={"dxy": 105.6, "us10y": 4.88, "vix": 22.9, "btc": 47000.0},
        now_iso="2026-12-14T10:00:00+00:00",
    )
    assert "DXY 105.60" in step1["regime_summary"]
    assert step1["macro_state"]["hysteresis"]["vix_riskoff"] is True

    # Drop into buffer zone (VIX=21.0, DXY=104.2, US10Y=4.70): hysteresis holds TRUE (prevents whipsaw)
    step2, _ = evaluate_narrative_updates(
        step1,
        events=[],
        headlines=[],
        quotes={"dxy": 104.2, "us10y": 4.70, "vix": 21.0, "btc": 47000.0},
        now_iso="2026-12-14T14:00:00+00:00",
    )
    assert step2["macro_state"]["hysteresis"]["dxy_strong"] is True
    assert step2["macro_state"]["hysteresis"]["us10y_elevated"] is True
    assert step2["macro_state"]["hysteresis"]["vix_riskoff"] is True

    # Drop below exit floors (DXY=103.2, US10Y=4.60, VIX=18.5, BTC=50500): flips cleanly out
    step3, _ = evaluate_narrative_updates(
        step2,
        events=[],
        headlines=[],
        quotes={"dxy": 103.2, "us10y": 4.60, "vix": 18.5, "btc": 50500.0},
        now_iso="2026-12-14T18:00:00+00:00",
    )
    assert step3["macro_state"]["hysteresis"]["dxy_strong"] is False
    assert step3["macro_state"]["hysteresis"]["us10y_elevated"] is False
    assert step3["macro_state"]["hysteresis"]["vix_riskoff"] is False
    assert step3["assets"]["XAU"]["narrative"] == "LONG"
    assert step3["assets"]["BTC"]["narrative"] == "MIXED"


def test_cron_updates_expanded_mt5_basket_preserving_toggles(narrative_cfg_path: Path) -> None:
    cfg = json.loads(narrative_cfg_path.read_text(encoding="utf-8"))
    for k in ("DASH", "YFI", "AAVE", "BCH", "HK50", "CHINA50", "JP225"):
        cfg.setdefault("assets", {})[k] = {"narrative": "MIXED", "enabled": True, "tradeable": False, "reason": "init"}
    cfg["assets"]["DASH"]["enabled"] = False
    now_s = "2026-12-14T12:00:00+00:00"
    nxt, _ = evaluate_narrative_updates(
        cfg,
        events=[],
        headlines=[],
        quotes={"dxy": 105.7, "us10y": 4.88, "vix": 22.8, "btc": 46900.0},
        now_iso=now_s,
    )
    assert nxt["assets"]["DASH"]["narrative"] == "SHORT"
    assert nxt["assets"]["DASH"]["enabled"] is False
    assert nxt["assets"]["DASH"]["tradeable"] is False
    for on_k in ("YFI", "AAVE", "BCH", "HK50", "CHINA50", "JP225"):
        assert nxt["assets"][on_k]["narrative"] == "SHORT"
        assert nxt["assets"][on_k]["tradeable"] is True


def test_run_once_preserves_stale_last_check_and_marks_empty_quotes_stale(tmp_path: Path, monkeypatch) -> None:
    import scripts.ff_news_narrative_cron as cron_mod

    old_ts = "2026-12-10T00:00:00+00:00"
    cfg_path = tmp_path / "macro_narrative.json"
    cfg_path.write_text(
        json.dumps(
            {
                "version": 1,
                "mode": "NARRATIVE_JSON_Z2_BOS_ONLY",
                "last_check_utc": old_ts,
                "macro_state": {
                    "dxy": 105.0,
                    "quotes_freshness": {"received_count": 8, "stale": False, "updated_at_utc": old_ts},
                },
                "assets": {
                    "BTC": {"narrative": "SHORT", "tradeable": True, "enabled": True, "conviction_score": -14.2},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cron_mod, "LOG_PATH", tmp_path / "ff_cron.log")
    monkeypatch.setattr(
        cron_mod,
        "fetch_ff_live_via_cdp",
        lambda *args, **kwargs: {
            "ok": False,
            "reason": "cdp_timeout",
            "events": [],
            "upcoming_events": [],
            "headlines": [],
            "news_items": [],
            "event_details": {},
            "news_articles": {},
            "calendar_days": 0,
        },
    )
    monkeypatch.setattr(cron_mod, "fetch_macro_quotes", lambda: {})

    out = cron_mod.run_once(json_path=cfg_path)
    assert out["ok"] is True
    assert out["ff_ok"] is False
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    # Must NEVER reset last_check_utc on failure so 26h staleness gate still triggers
    assert saved["last_check_utc"] == old_ts
    assert saved["macro_state"]["last_failed_check_utc"] != old_ts
    qf = saved["macro_state"]["quotes_freshness"]
    assert qf["received_count"] == 0
    assert qf["stale"] is True


def test_evaluate_fails_closed_to_mixed_without_hardcoded_bearish_defaults() -> None:
    from scripts.ff_news_narrative_cron import evaluate_narrative_updates

    old_ts = "2026-12-10T00:00:00+00:00"
    cfg = {
        "version": 1,
        "mode": "NARRATIVE_JSON_Z2_BOS_ONLY",
        "last_check_utc": old_ts,
        "macro_state": {"policy_rates": {"USD": 4.25, "CHF": 0.0}},
        "assets": {
            "BTC": {"narrative": "SHORT", "enabled": True, "tradeable": True, "conviction_score": -14.0},
            "XAU": {"narrative": "SHORT", "enabled": True, "tradeable": True, "conviction_score": -9.0},
        },
    }
    nxt, changes = evaluate_narrative_updates(
        cfg,
        events=[],
        headlines=[],
        quotes={},
        now_iso="2026-12-14T23:30:00+00:00",
    )
    assert nxt["last_check_utc"] == old_ts
    assert nxt["assets"]["BTC"]["narrative"] == "MIXED"
    assert nxt["assets"]["BTC"]["tradeable"] is False
    assert nxt["assets"]["XAU"]["narrative"] == "MIXED"
    assert nxt["assets"]["XAU"]["tradeable"] is False
    assert {c["sym"] for c in changes} == {"BTC", "XAU"}
    qf = nxt["macro_state"]["quotes_freshness"]
    assert qf["stale"] is True
    assert qf["core_unavailable"] == ["dxy", "us10y", "vix", "btc"]


def test_warm_file_fails_closed_on_empty_live_quotes_and_tracker_halts(tmp_path: Path, monkeypatch) -> None:
    from scripts.ff_news_narrative_cron import evaluate_narrative_updates
    from liquidation_terminal.engine import macro_narrative as mn_mod
    from liquidation_terminal.engine.liq_z2_tracker import LiqZ2DryTracker
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore

    old_ts = "2026-12-15T02:52:05+00:00"
    warm_cfg = {
        "version": 1,
        "mode": "NARRATIVE_JSON_Z2_BOS_ONLY",
        "last_check_utc": old_ts,
        "macro_state": {
            "dxy": 105.9,
            "us10y": 4.86,
            "vix": 24.6,
            "btc": 45377.0,
            "policy_rates": {"USD": 4.25, "CHF": 0.0},
        },
        "assets": {
            "BTC": {"narrative": "SHORT", "enabled": True, "tradeable": True, "conviction_score": -15.3},
            "XAU": {"narrative": "SHORT", "enabled": True, "tradeable": True, "conviction_score": -12.3},
        },
    }
    nxt, _ = evaluate_narrative_updates(
        warm_cfg,
        events=[],
        headlines=[],
        quotes={},
        now_iso="2026-12-15T03:15:00+00:00",
    )
    assert nxt["last_check_utc"] == old_ts
    assert nxt["assets"]["BTC"]["narrative"] == "MIXED"
    assert nxt["assets"]["BTC"]["tradeable"] is False
    assert nxt["assets"]["XAU"]["tradeable"] is False
    assert nxt["macro_state"]["quotes_freshness"]["stale"] is True

    # Even if labels were cached/fresh on disk, quotes_freshness.stale=True halts LiqZ2DryTracker
    stale_q_path = tmp_path / "macro_narrative_stale_q.json"
    stale_q_cfg = {
        "version": 1,
        "mode": "NARRATIVE_JSON_Z2_BOS_ONLY",
        "last_check_utc": "2099-01-01T00:00:00+00:00",
        "macro_state": {"quotes_freshness": {"stale": True}},
        "assets": {"BTC": {"narrative": "SHORT", "enabled": True, "tradeable": True}},
    }
    stale_q_path.write_text(json.dumps(stale_q_cfg), encoding="utf-8")
    monkeypatch.setattr(mn_mod, "MACRO_NARRATIVE_PATH", stale_q_path)
    mn_mod.invalidate_macro_narrative_cache()
    store = LiveTradeStore(tmp_path / "stale_q.db")
    try:
        tracker = LiqZ2DryTracker(store, symbols=["BTC"], narrative_only=True)
        _, allowed, tradeable, fail_closed = tracker._active_narrative_gate()
        assert fail_closed is True
        assert allowed is None
        assert tradeable == []
    finally:
        store.close()






