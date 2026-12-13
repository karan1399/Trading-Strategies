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
        assert narr_mod.get_asset_narrative(s_short, cfg)["narrative"] == "SHORT"
        assert narr_mod.get_asset_narrative(s_short, cfg)["tradeable"] is True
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
        assert "XAU" in kept_syms
        assert "BTC" in kept_syms
        assert all(r.get("setup_tag") == "Z2" for r in store.get_z2_state_snapshot()["z2_trades"])
    finally:
        store.close()


def test_ff_cron_evaluator_flips_narratives_on_macro_shift(narrative_cfg_path: Path) -> None:
    cfg = json.loads(narrative_cfg_path.read_text(encoding="utf-8"))
    for ent in (cfg.get("assets") or {}).values():
        if isinstance(ent, dict):
            ent["enabled"] = True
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

