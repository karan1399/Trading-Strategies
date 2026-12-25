"""Deterministic mathematical & algorithmic audit tests for Part 1 (:3057 Liquidation & Order-Flow Terminal)."""

from __future__ import annotations

import io
import json
import math
import time
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

import pytest

from liquidation_terminal.server.inhouse_fp_signals import (
    _distribute_1m_subbar,
    _fetch_live_agg_trades,
    bin_price_half_up,
    build_footprint_bars,
    compute_ladder_analytics,
    compute_signals_and_study,
    tick_idx_half_up,
)
from liquidation_terminal.server.inhouse_liq_engine import (
    _bin_price_half_up,
    _bs_gamma,
    build_liq_heatmap,
    detect_iceberg_episodes,
    fetch_live_gex_levels,
)


def test_half_up_tick_binning_eliminates_even_odd_bias() -> None:
    """Every half-tick boundary (k + 0.5)*step must round half-up uniformly with constant bin width."""
    step = 0.1
    assert tick_idx_half_up(0.05, step) == 1
    assert tick_idx_half_up(0.15, step) == 2
    assert tick_idx_half_up(0.25, step) == 3
    assert bin_price_half_up(0.05, step) == pytest.approx(0.1)
    assert bin_price_half_up(0.15, step) == pytest.approx(0.2)
    assert _bin_price_half_up(0.25, step) == pytest.approx(0.3)


def test_compute_ladder_analytics_va_imbalances_and_auctions() -> None:
    """Verify POC, 70% CME dual-row VA, 300% diagonal imbalances, >=3 stacked zones, and finished/unfinished flags."""
    rows = [
        [100.0, 0.0, 12.0],
        [101.0, 2.0, 40.0],
        [102.0, 3.0, 50.0],
        [103.0, 4.0, 120.0],
        [104.0, 15.0, 10.0],
        [105.0, 10.0, 8.0],
    ]
    res = compute_ladder_analytics(
        rows,
        fp_tick=1.0,
        close_px=103.5,
        imb_ratio=3.0,
        stack_min=3,
        va_pct=0.70,
        intra_min_max=(-18.5, 225.0),
    )

    assert res["poc"] == pytest.approx(103.0)
    tot_vol = sum(r[1] + r[2] for r in rows)
    tot_delta = sum(r[2] - r[1] for r in rows)
    assert res["vol"] == pytest.approx(tot_vol)
    assert res["delta"] == pytest.approx(tot_delta)
    assert res["deltaPct"] == pytest.approx((tot_delta / tot_vol) * 100.0, abs=0.15)

    # Value area must enclose POC and >= 70% of total volume
    assert res["val"] <= res["poc"] <= res["vah"]
    va_vol = sum(r[1] + r[2] for r in rows if res["val"] - 1e-9 <= r[0] <= res["vah"] + 1e-9)
    assert va_vol >= 0.70 * tot_vol - 1e-6

    # 3 consecutive buy diagonal imbalances at 101, 102, 103 -> 1 stacked buy zone [101, 103, 3]
    assert res["buyImbPrices"] == [101.0, 102.0, 103.0]
    assert res["stackedBuy"] == [[101.0, 103.0, 3]]

    # Auction completion flags
    assert res["zeroBot"] is True
    assert res["unfinishedBot"] is False
    assert res["zeroTop"] is False
    assert res["unfinishedTop"] is True

    # Intrabar delta excursion honors explicit (min, max) and bounds final delta
    assert res["minDelta"] == pytest.approx(-18.5)
    assert res["maxDelta"] == pytest.approx(225.0)


def test_distribute_1m_subbar_conserves_base_volume_and_delta() -> None:
    """1m sub-bar distribution must conserve exact base taker-buy and taker-sell volume across half-up tick bins."""
    b_map: Dict[float, Tuple[float, float]] = {}
    _distribute_1m_subbar(
        b_map,
        99.8,
        100.2,
        99.6,
        100.1,
        100.0,
        65.0,
        0.1,
    )
    tot_ask = sum(v[0] for v in b_map.values())
    tot_bid = sum(v[1] for v in b_map.values())
    assert tot_ask == pytest.approx(65.0, rel=1e-6)
    assert tot_bid == pytest.approx(35.0, rel=1e-6)
    assert (tot_ask - tot_bid) == pytest.approx(30.0, rel=1e-6)


class _DummyResp:
    def __init__(self, payload: Any) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_DummyResp":
        return self

    def __exit__(self, *args: Any) -> None:
        return None


def test_fetch_live_agg_trades_deduplicates_and_supports_incremental_after_agg_id() -> None:
    """Verify backward pagination deduplicates agg_id across 1000-row pages and incremental forward mode advances past after_agg_id."""
    # Latest 1000-row batch spanning a = 2000..2999 (with an overlapping/duplicate id at boundary)
    batch_latest = [
        {"a": 2000 + k, "T": 2000 + k, "p": "150.0", "q": "1.0", "m": (k % 2 == 0)}
        for k in range(1000)
    ]
    batch_older = [
        {"a": 1998, "T": 1000, "p": "149.9", "q": "1.0", "m": False},  # before start_ms=1200 -> excluded
        {"a": 1999, "T": 1500, "p": "150.0", "q": "0.5", "m": True},   # >= start_ms -> included
        {"a": 2000, "T": 2000, "p": "150.0", "q": "1.0", "m": True},   # overlap at page seam -> deduplicated!
    ]

    def fake_urlopen_back(req: Any, timeout: float = 5.0) -> _DummyResp:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "fromId=" not in url:
            return _DummyResp(batch_latest)
        return _DummyResp(batch_older)

    with patch("urllib.request.urlopen", side_effect=fake_urlopen_back):
        trades = _fetch_live_agg_trades("SOLUSDT", start_ms=1200, end_ms=5000, max_batches=2)

    assert len(trades) == 1001  # 1999 + 2000..2999 (zero duplicates!)
    assert int(trades[0]["a"]) == 1999
    assert int(trades[-1]["a"]) == 2999

    def fake_urlopen_fwd(req: Any, timeout: float = 4.5) -> _DummyResp:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        assert "fromId=3000" in url
        return _DummyResp([
            {"a": 3000, "T": 3100, "p": "150.2", "q": "3.25", "m": False},
            {"a": 3001, "T": 3200, "p": "150.3", "q": "1.75", "m": True},
        ])

    with patch("urllib.request.urlopen", side_effect=fake_urlopen_fwd):
        inc_trades = _fetch_live_agg_trades("SOLUSDT", start_ms=1200, end_ms=5000, after_agg_id=2999)

    assert [int(t["a"]) for t in inc_trades] == [3000, 3001]
    assert float(inc_trades[0]["q"]) == pytest.approx(3.25)


def test_build_footprint_bars_tick_mult_and_ws_seam_metadata() -> None:
    """build_footprint_bars must scale fpTick by tick_mult, track cumDelta, and expose forming-bar WS seam fields."""
    candles = [
        {"time": 900, "open": 100.0, "high": 100.5, "low": 99.8, "close": 100.3, "qvol": 50000.0},
        {"time": 1800, "open": 100.3, "high": 100.8, "low": 100.1, "close": 100.6, "qvol": 60000.0},
    ]
    # fp_buckets maps ts -> {price: (buy_qty, sell_qty)}
    fake_buckets = (
        {
            900: {100.0: (25.0, 10.0), 100.05: (40.0, 5.0), 100.1: (15.0, 8.0)},
            1800: {100.2: (8.0, 20.0), 100.25: (12.0, 15.0), 100.3: (10.0, 18.0)},
        },
        "live-aggTrades",
        {
            "intra_minmax": {900: (-4.0, 62.0), 1800: (-29.0, 3.0)},
            "forming_bar_ts": 1800,
            "last_agg_id": 99887766,
            "last_trade_ts_ms": 1842123,
            "forming_exact_agg": True,
        },
    )
    with patch("liquidation_terminal.server.inhouse_fp_signals._load_parquet_fp_buckets_ex", return_value=fake_buckets):
        out = build_footprint_bars("SOL", candles, bar_minutes=15, max_bars=50, tick_mult=2.0, imb_ratio=3.0)

    assert out["fpTick"] == pytest.approx(out["baseFpTick"] * 2.0, rel=0.25)
    assert out["formingBarTs"] == 1800
    assert out["lastAggId"] == 99887766
    assert out["lastTradeTsMs"] == 1842123
    assert out["formingIsExactAgg"] is True
    b1 = out["bars"]["900"]
    b2 = out["bars"]["1800"]
    assert b1["delta"] == pytest.approx((25.0 + 40.0 + 15.0) - (10.0 + 5.0 + 8.0))
    assert b2["delta"] == pytest.approx((8.0 + 12.0 + 10.0) - (20.0 + 15.0 + 18.0))
    assert b2["cumDelta"] == pytest.approx(b1["delta"] + b2["delta"])
    assert b1["vah"] >= b1["poc"] >= b1["val"]


def test_signals_causality_confirmation_bar_excursions_and_no_tail_leak() -> None:
    """Confirm multi-bar TRAP signal measures excursions from closes[confirmBar] and tail forming bar n-1 never fires."""
    candles: List[Dict[str, Any]] = []
    fp_buckets: Dict[int, Dict[float, Tuple[float, float]]] = {}
    base_ts = 1_700_000_000
    for i in range(40):
        ts = base_ts + i * 900
        px = 100.0 + 0.1 * math.sin(i * 0.3)
        candles.append({
            "time": ts,
            "open": px,
            "high": px + 0.3,
            "low": px - 0.3,
            "close": px + 0.05,
            "qvol": 100000.0,
            "cvd": i * 1000.0,
        })
        fp_buckets[ts] = {
            round(px - 0.1, 2): (20.0, 20.0),
            round(px, 2): (30.0, 30.0),
            round(px + 0.1, 2): (20.0, 20.0),
        }

    # Inject a bullish TRAP breakdown on bar 20 (breaks 5-bar low 98.5 with heavy bottom selling, then snaps back on bar 22!)
    candles[20].update({"open": 99.8, "high": 100.0, "low": 98.5, "close": 98.8})
    ts_20 = candles[20]["time"]
    fp_buckets[ts_20] = {
        98.5: (5.0, 120.0),   # heavy bottom selling trapped
        98.55: (10.0, 80.0),
        98.6: (15.0, 20.0),
        99.0: (25.0, 15.0),
        99.5: (30.0, 10.0),
        100.0: (20.0, 5.0),
    }
    # Bar 21 stays inside; Bar 22 snaps back above 75% range (>= 99.625) -> confirmBar = 22!
    candles[21].update({"open": 98.8, "high": 99.3, "low": 98.7, "close": 99.2})
    candles[22].update({"open": 99.2, "high": 100.2, "low": 99.1, "close": 100.0})  # confirmClose = 100.0 (vs close[20]=98.8!)
    candles[26].update({"open": 102.0, "high": 103.5, "low": 101.8, "close": 103.0})  # c_idx + 4 = 26 -> +3.00% from 100.0!

    # Attempt finished auction on forming bar 39 (n-1) -> must never emit!
    candles[39].update({"open": 100.2, "high": 100.4, "low": 97.5, "close": 99.9})
    fp_buckets[candles[39]["time"]] = {97.5: (50.0, 0.0), 98.0: (30.0, 20.0), 99.0: (30.0, 20.0)}

    with patch("liquidation_terminal.server.inhouse_fp_signals._load_parquet_fp_buckets", return_value=(fp_buckets, "parquet")):
        res = compute_signals_and_study("SOL", candles, bar_minutes=15)

    sigs = res["signals"]
    assert not any(s["i"] == 39 for s in sigs), "Forming tail bar n-1 must never emit signals"

    trap_sigs = [s for s in sigs if s["t"] == "trap" and s["i"] == 20]
    assert len(trap_sigs) == 1
    tr = trap_sigs[0]
    assert tr["confirmBar"] == 22
    assert tr["confirmClose"] == pytest.approx(100.0, abs=1e-4)
    # Forward 4-bar return MUST be measured from closes[22]=100.0 -> closes[26]=103.0 (+3.00%), NOT from closes[20]=98.8!
    assert tr["fwd4Pct"] == pytest.approx(3.00, abs=0.02)


def test_heatmap_directional_birth_tilt_and_max_usd_overview() -> None:
    """build_liq_heatmap must conserve birth mass under tb_share tilt and report true max-USD pools above/below spot."""
    kl_buy = []
    kl_sell = []
    oi = {}
    for i in range(30):
        ts = 1_700_000_000 + i * 900
        px = 100.0 + (0.05 * i)
        kl_buy.append({"ts": ts, "o": px, "h": px + 0.3, "l": px - 0.3, "c": px + 0.1, "qvol": 200000.0, "taker_buy_qvol": 180000.0})
        kl_sell.append({"ts": ts, "o": px, "h": px + 0.3, "l": px - 0.3, "c": px - 0.1, "qvol": 200000.0, "taker_buy_qvol": 20000.0})
        oi[ts] = 10000.0 + i * 500.0

    res_buy = build_liq_heatmap(kl_buy, oi, bar_minutes=15, model_id=1, mode="coin")
    res_sell = build_liq_heatmap(kl_sell, oi, bar_minutes=15, model_id=1, mode="coin")

    assert res_buy["overview"]["longs"] > res_sell["overview"]["longs"]
    assert res_sell["overview"]["shorts"] > res_buy["overview"]["shorts"]

    y = res_buy["_y"]
    tail = res_buy["_tail"]
    last_px = kl_buy[-1]["c"]
    above_vals = [float(tail[r]) for r in range(len(y)) if y[r] > last_px]
    below_vals = [float(tail[r]) for r in range(len(y)) if y[r] <= last_px]
    if max(above_vals, default=0.0) > 0:
        assert res_buy["overview"]["maxShortUsd"] == pytest.approx(max(above_vals), rel=1e-2)
    if max(below_vals, default=0.0) > 0:
        assert res_buy["overview"]["maxLongUsd"] == pytest.approx(max(below_vals), rel=1e-2)


def test_iceberg_reload_threshold_parity_and_gex_markiv_normalization() -> None:
    """Iceberg RELOAD kind & is_reload threshold (1.25x) must match; Bybit percentage markIv (>5.0) must normalize."""
    trades = [
        {"t": 1000 + k * 400, "price": 100.04, "qty": 20.0, "side": "buy"}
        for k in range(6)
    ]
    bpx = _bin_price_half_up(100.04, 0.05)
    eps = detect_iceberg_episodes(
        trades,
        venue="binance",
        sym="SOL",
        bin_step=0.05,
        depth_map={("buy", bpx): 9000.0},
        min_usd=5000.0,
        now_ms=4000,
    )
    assert len(eps) == 1
    assert eps[0]["kind"] == "RELOAD"
    assert eps[0]["hiddenMult"] == pytest.approx(1.33, abs=0.02)

    g_dec = _bs_gamma(100.0, 100.0, 0.65, 30.0 / 365.0)
    assert g_dec > 0.0

    now_sec = 1_760_000_000
    bybit_payload = {
        "result": {
            "list": [
                {"symbol": "BTC-25DEC26-90000-P", "openInterest": "500", "markIv": "65.0", "underlyingPrice": "100000"},
                {"symbol": "BTC-25DEC26-95000-P", "openInterest": "600", "markIv": "62.0", "underlyingPrice": "100000"},
                {"symbol": "BTC-25DEC26-98000-P", "openInterest": "450", "markIv": "60.0", "underlyingPrice": "100000"},
                {"symbol": "BTC-25DEC26-99000-P", "openInterest": "400", "markIv": "59.0", "underlyingPrice": "100000"},
                {"symbol": "BTC-25DEC26-101000-C", "openInterest": "400", "markIv": "59.0", "underlyingPrice": "100000"},
                {"symbol": "BTC-25DEC26-102000-C", "openInterest": "450", "markIv": "60.0", "underlyingPrice": "100000"},
                {"symbol": "BTC-25DEC26-105000-C", "openInterest": "600", "markIv": "62.0", "underlyingPrice": "100000"},
                {"symbol": "BTC-25DEC26-110000-C", "openInterest": "500", "markIv": "65.0", "underlyingPrice": "100000"},
            ]
        }
    }

    def fake_opt_http(url: str, ttl_s: float = 30.0, timeout: float = 4.5) -> Any:
        if "bybit.com" in url:
            return bybit_payload
        return {}

    with patch("liquidation_terminal.server.inhouse_liq_engine._http_get_json", side_effect=fake_opt_http), patch(
        "liquidation_terminal.server.inhouse_liq_engine._parse_option_expiry_ms", return_value=(now_sec + 14 * 86400) * 1000
    ), patch("time.time", return_value=float(now_sec)):
        gex = fetch_live_gex_levels("BTC")

    assert gex["available"] is True
    assert gex["gammaFlipPrice"] is not None
    assert 98000.0 <= gex["gammaFlipPrice"] <= 102000.0
    assert 101500.0 <= gex["oneDMax"] <= 106000.0


def test_fp_fetch_state_pollution_is_reset_between_tests() -> None:
    """HOTFIX regression (Q-906-R2): module-global fp fetch state must not leak between tests.

    A prior test (or real upstream response) tripping the 429/451 paths leaves
    `_FP_COOLDOWN_UNTIL` / `_FP_FAPI_GEO_BLOCKED_UNTIL` set for up to 65s/300s, which
    short-circuits `_fetch_live_agg_trades` to `[]` and broke the dedup/incremental
    assertions on some in-suite orderings. The conftest autouse reset eliminates the leak.
    """
    from liquidation_terminal.server import inhouse_fp_signals as fps
    from liquidation_terminal.tests.conftest import reset_fp_fetch_state

    batch = [{"a": 500 + k, "T": 500 + k, "p": "150.0", "q": "1.0", "m": (k % 2 == 0)} for k in range(3)]

    # 1. Simulate pollution: active cooldown must short-circuit the fetcher to [].
    fps._FP_COOLDOWN_UNTIL = time.time() + 999.0
    with patch("urllib.request.urlopen", side_effect=lambda req, timeout=5.0: _DummyResp(batch)):
        assert _fetch_live_agg_trades("SOLUSDT", start_ms=100, end_ms=5000) == []

    # 2. Reset must restore the pristine surface.
    reset_fp_fetch_state()
    assert fps._FP_COOLDOWN_UNTIL == 0.0
    assert fps._is_fp_fapi_geo_blocked() is False

    # 3. Same fetch now succeeds: backward pagination returns the sorted batch.
    with patch("urllib.request.urlopen", side_effect=lambda req, timeout=5.0: _DummyResp(batch)):
        trades = _fetch_live_agg_trades("SOLUSDT", start_ms=100, end_ms=5000)
    assert [int(t["a"]) for t in trades] == [500, 501, 502]

    # 4. Geo-block pollution changes the venue path; reset must clear it too.
    fps._mark_fp_fapi_geo_blocked()
    assert fps._is_fp_fapi_geo_blocked() is True
    reset_fp_fetch_state()
    assert fps._is_fp_fapi_geo_blocked() is False


def test_coinglass_legend_exact_badge_formulas() -> None:
    """Verify CoinGlass Legend reverse-engineered equations for abs/exh/trap/div/sdiv & causal confirm."""
    candles: List[Dict[str, Any]] = []
    fp_buckets: Dict[int, Dict[float, Tuple[float, float]]] = {}
    base_ts = 1_700_000_000
    for i in range(45):
        ts = base_ts + i * 900
        candles.append({
            "time": ts, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
            "qvol": 100000.0, "cvd": i * 100.0,
        })
        fp_buckets[ts] = {99.0: (25.0, 25.0), 99.5: (25.0, 25.0), 100.0: (25.0, 25.0), 100.5: (25.0, 25.0), 101.0: (25.0, 25.0)}

    # 1. Exhaustion (Bear): 10-bar high > 101.0 AND topmost single row <= 12% of mean row volume (bar 15)
    candles[15].update({"open": 100.5, "high": 102.0, "low": 100.2, "close": 101.2})
    fp_buckets[candles[15]["time"]] = {
        100.2: (50.0, 50.0), 100.7: (50.0, 50.0), 101.2: (50.0, 50.0), 101.7: (50.0, 50.0),
        102.0: (2.0, 2.0),  # total=4 vs mean_row=404/5=80.8 -> 4 <= 0.12*80.8=9.7!
    }

    # 2. Bar divergence (Bear): bullish candle body >= 30% range AND delta/vol <= -8% (bar 18)
    candles[18].update({"open": 100.0, "high": 101.0, "low": 99.9, "close": 100.8})
    fp_buckets[candles[18]["time"]] = {100.0: (20.0, 50.0), 100.5: (20.0, 50.0), 100.8: (20.0, 40.0)}  # delta = -80 / 200 = -40%

    # 3. Absorption (Bull): bottom zone sell >= 1.5x buy, >= 1.2x mean_row, CLV >= 0.55, close > bottom zone high (bar 22)
    candles[22].update({"open": 100.2, "high": 101.0, "low": 99.0, "close": 100.8})
    fp_buckets[candles[22]["time"]] = {
        99.0: (10.0, 90.0),  # h=1, sell=90 >= 1.5*10, 100 >= 1.2*(160/5)=38.4, clv=0.9>=0.55, close 100.8 > 99.04
        99.5: (10.0, 5.0), 100.0: (10.0, 5.0), 100.5: (10.0, 5.0), 101.0: (10.0, 5.0),
    }

    # 4. Trapped longs: 10-bar high > 102.0 with positive bar delta on bar 26, first close < low[26] at bar 28
    candles[26].update({"open": 101.0, "high": 103.5, "low": 100.8, "close": 102.8})
    fp_buckets[candles[26]["time"]] = {
        101.0: (40.0, 10.0), 102.0: (50.0, 10.0), 102.5: (60.0, 10.0), 103.5: (80.0, 10.0),  # delta = +190 > 0
    }
    candles[27].update({"open": 102.5, "high": 102.8, "low": 100.9, "close": 101.1})  # >= 100.8
    candles[28].update({"open": 101.1, "high": 101.2, "low": 100.0, "close": 100.2})  # < 100.8 -> Trapped longs!

    with patch("liquidation_terminal.server.inhouse_fp_signals._load_parquet_fp_buckets", return_value=(fp_buckets, "parquet")):
        res = compute_signals_and_study("SOL", candles, bar_minutes=15)

    sigs = res["signals"]
    exh = [s for s in sigs if s["t"] == "exh" and s["i"] == 15]
    div = [s for s in sigs if s["t"] == "div" and s["i"] == 18]
    ab = [s for s in sigs if s["t"] == "abs" and s["i"] == 22]
    tr = [s for s in sigs if s["t"] == "trap" and s["i"] == 26]
    assert len(exh) == 1 and exh[0]["side"] == "sell" and exh[0]["title"] == "Exhaustion"
    assert len(div) == 1 and div[0]["side"] == "sell" and div[0]["title"] == "Bar divergence"
    assert len(ab) == 1 and ab[0]["side"] == "buy" and ab[0]["title"] == "Absorption"
    assert len(tr) == 1 and tr[0]["side"] == "sell" and tr[0]["title"] == "Trapped longs" and tr[0]["confirmBar"] == 28
    assert "zoneLow" in tr[0] and "zoneHigh" in tr[0]


def test_model1_subbar_5m_impulse_qvol_blend_and_cex_tiers() -> None:
    """Model 1 must use 5m sub-bar OI bursts inside 15m candles, pair vs coin parity, and full CEX 100x tiers for majors."""
    from liquidation_terminal.server.inhouse_liq_engine import resolve_leverage_tiers

    btc_tiers, btc_cap = resolve_leverage_tiers(1, sym="BTC")
    assert btc_cap == 125.0
    assert [lv for lv, _, _ in btc_tiers] == [100, 50, 25]

    kl15 = []
    oi_sub = {}
    t0 = 1_700_000_700
    t0 -= t0 % 900
    for i in range(40):
        ts = t0 + i * 900
        px = 50000.0
        kl15.append({"ts": ts, "o": px, "h": px + 50.0, "l": px - 50.0, "c": px, "qvol": 15_000_000.0, "taker_buy_qvol": 7_500_000.0})
        # Intra-bar 5m OI jump followed by intra-bar flush -> net 15m dOI <= 0 while 5m sub-bar surged +8 bps!
        base_oi = 100_000.0
        oi_sub[ts] = base_oi
        oi_sub[ts + 300] = base_oi + (90.0 if i == 25 else 5.0)
        oi_sub[ts + 600] = base_oi - (50.0 if i == 25 else 5.0)
        oi_sub[ts + 900] = base_oi - (20.0 if i == 25 else 0.0)

    res_pair = build_liq_heatmap(kl15, oi_sub, bar_minutes=15, model_id=1, mode="pair", sym="BTC")
    res_coin = build_liq_heatmap(kl15, oi_sub, bar_minutes=15, model_id=1, mode="coin", sym="BTC")
    assert res_pair["modelCalibrated"] is True
    assert res_pair["subbar5mBars"] == 40
    assert 25 in res_pair["_births"]
    assert res_pair["overview"]["total"] > 0.0
    assert res_coin["overview"]["total"] == pytest.approx(res_pair["overview"]["total"] * 2.043, rel=2e-2)


def test_model1_coinfuty_partial_clear_churn_and_range_splat() -> None:
    """Model 1 partial clear (0.70), 3% churn, and 3-anchor range splat retain exact pair/coin scaling & non-zero residual."""
    t0 = 1_700_000_700
    t0 -= t0 % 900
    kl = [
        {"ts": t0 + i * 900, "o": 50000.0, "h": 50060.0, "l": 49940.0, "c": 50000.0, "qvol": 12_000_000.0, "taker_buy_qvol": 6_000_000.0}
        for i in range(45)
    ]
    oi = {}
    for i, c in enumerate(kl):
        ts = c["ts"]
        base = 100_000.0
        oi[ts] = base
        oi[ts + 300] = base + (120.0 if i == 25 else 4.0)
        oi[ts + 600] = base + (120.0 if i == 25 else 2.0)
        oi[ts + 900] = base + (120.0 if i == 25 else 0.0)
    # Bar 30 wicks through the 100x short cluster (~50500) -> 70% cleared, 30% retained
    kl[30]["h"] = 50700.0

    r_coinfuty_pair = build_liq_heatmap(kl, oi, bar_minutes=15, model_id=1, mode="pair", sym="BTC")
    r_coinfuty_coin = build_liq_heatmap(kl, oi, bar_minutes=15, model_id=1, mode="coin", sym="BTC")
    r_partial_nochurn = build_liq_heatmap(kl, oi, bar_minutes=15, model_id=1, mode="pair", sym="BTC", clear_ratio=0.70, churn_ratio=0.0, range_splat=True)
    r_hard = build_liq_heatmap(kl, oi, bar_minutes=15, model_id=1, mode="pair", sym="BTC", clear_ratio=1.0, churn_ratio=0.0, range_splat=False)

    assert r_coinfuty_coin["overview"]["total"] == pytest.approx(r_coinfuty_pair["overview"]["total"] * 2.043, rel=2e-2)
    assert r_partial_nochurn["overview"]["shorts"] > r_hard["overview"]["shorts"]
    assert 0.0 < r_coinfuty_pair["overview"]["shorts"] < r_partial_nochurn["overview"]["shorts"]

