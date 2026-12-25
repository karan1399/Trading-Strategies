"""Unit & causal-audit tests for the Dual-TF Rolling W=96 Liq + VWAP BOS detector (`lqb`)."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from liquidation_terminal.server.inhouse_fp_signals import (
    _compute_utc_day_vwap_bands,
    _extract_execution_liqs,
    _resample_to_1h,
    _rolling_liq_z_profile,
    compute_signals_and_study,
    scan_bos_only,
)


def _make_candle(
    ts: int,
    o: float,
    h: float,
    l: float,
    c: float,
    qvol: float = 50_000_000.0,
    sw_l: float = 0.0,
    sw_s: float = 0.0,
    syn_l: float = 200_000.0,
    syn_s: float = 200_000.0,
) -> Dict[str, Any]:
    return {
        "time": ts,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "qvol": qvol,
        "cvd": 0.0,
        "sweptLongUsd": sw_l,
        "sweptShortUsd": sw_s,
        "synthLongLiqUsd": syn_l,
        "synthShortLiqUsd": syn_s,
    }


def _make_baseline_series(
    n_bars: int = 120,
    base: float = 50_000.0,
    drift_per_bar: float = 0.0,
    step_sec: int = 900,
    qvol: float = 60_000_000.0,
    syn_base: float = 200_000.0,
) -> List[Dict[str, Any]]:
    # Day 0 aligned (1796342400 % 86400 == 0)
    t0 = 1_796_342_400
    assert t0 % 86400 == 0
    candles: List[Dict[str, Any]] = []
    for idx in range(n_bars):
        ts = t0 + idx * step_sec
        osc = ((idx % 4) - 1.5) * (base * 0.0022)
        px = base + idx * drift_per_bar + osc
        candles.append(
            _make_candle(
                ts=ts,
                o=px - base * 0.0005,
                h=px + base * 0.0018,
                l=px - base * 0.0018,
                c=px + drift_per_bar * 0.5 + base * 0.0004,
                qvol=qvol * (0.85 if idx % 2 == 0 else 1.15),
                syn_l=syn_base * (0.90 if idx % 2 == 0 else 1.10),
                syn_s=syn_base * (1.05 if idx % 2 == 0 else 0.95),
            )
        )
    return candles


def test_fx_bos_stop_pool_inputs_ignore_display_liquidity_and_future_bars() -> None:
    candles = [_make_candle(1_796_342_400 + i * 3600, 1.30, 1.3001, 1.2999, 1.30) for i in range(24)]
    candles[12].update(high=1.302, low=1.298)
    candles[16].update(high=1.3021, low=1.2979)
    candles[17].update(synthShortLiqUsd=1e12, sweptShortUsd=1e12, qvol=1e12, bosQvol=50_000_000)

    longs, shorts, source = _extract_execution_liqs(candles, "GBPUSD")
    prefix_longs, prefix_shorts, _ = _extract_execution_liqs(candles[:17], "GBPUSD")
    assert source == "fx_stop_pool_estimate"
    assert longs[:17] == prefix_longs
    assert shorts[:17] == prefix_shorts
    assert min(longs[16], shorts[16]) > 0
    assert _extract_execution_liqs(candles, "BTC")[1][17] == 1e12


def test_bos_fixed_z_window_and_complete_hour_resampling() -> None:
    dom = [10_000.0] * 99
    dom[70] = 50_000_000.0
    dom[97] = 50_000_000.0
    zeros = [0.0] * len(dom)
    prefix, _, prefix_w = _rolling_liq_z_profile(dom[:85], zeros[:85], zeros[:85], 83)
    full, _, full_w = _rolling_liq_z_profile(dom, zeros, zeros, 98)
    assert prefix_w == full_w == 96
    assert full[:85] == prefix
    assert full[97] > 0

    base = 1_796_342_400
    candles = [_make_candle(base + i * 1800, 100, 102, 98, 101) for i in (0, 1, 2, 4, 5, 6)]
    bars = _resample_to_1h(candles, 30)
    assert [bar["time"] for bar in bars] == [base, base + 7200, base + 10800]


def test_compute_utc_day_vwap_bands_resets_at_utc_midnight() -> None:
    day_candles = [_make_candle(1_796_342_400 + i * 900, 100.0, 102.0, 98.0, 100.0, 10_000_000.0) for i in range(10)]
    day2 = [_make_candle(1_796_428_800 + i * 900, 200.0, 204.0, 196.0, 200.0, 10_000_000.0) for i in range(10)]
    vwap, _zl, _zh, _atr, sd = _compute_utc_day_vwap_bands(day_candles + day2)
    assert vwap[9] == pytest.approx(100.0, rel=1e-4)
    assert vwap[10] == pytest.approx(200.0, rel=1e-4)
    assert sd[10] == pytest.approx(0.0, abs=1e-6)


def test_lqb_xau_fake_heatmap_spike_rejected_when_synth_tiny() -> None:
    """Reproduces XAU 16:30/18:00 defect: $9.76M sweptShortUsd heatmap jump while synthShortLiqUsd=$6.2k (Z96~0) MUST NOT trigger."""
    candles = _make_baseline_series(120, base=3750.0, drift_per_bar=0.45, step_sec=900, qvol=14_000_000.0, syn_base=4_000.0)
    # Bar 110: sparse heatmap wall swept ($9.76M), continuous synth execution liq tiny ($6.2k) -> NOT a real spike
    candles[110] = _make_candle(
        ts=candles[110]["time"],
        o=3772.0,
        h=3776.5,
        l=3770.0,
        c=3771.0,
        qvol=16_000_000.0,
        sw_l=0.0,
        sw_s=9_758_600.0,
        syn_l=200.0,
        syn_s=6_200.0,
    )
    candles[111] = _make_candle(candles[111]["time"], 3771.0, 3772.0, 3765.0, 3766.0, qvol=15_000_000.0, syn_l=4_000.0, syn_s=2_000.0)
    res = compute_signals_and_study("XAU", candles, bar_minutes=15)
    assert not any(s["t"] == "lqb" and s["i"] >= 109 for s in res["signals"])
    assert res["activeBosWatches"] == []


def test_lqb_15m_along_trend_watch_then_confirm_and_zero_lookahead() -> None:
    """Along-Trend (15m W=96): sustained uptrend + ShortLiq Squeeze breakout -> active watch then causal TREND_SQZ_15M confirmation."""
    candles = _make_baseline_series(120, base=50_000.0, drift_per_bar=32.0, step_sec=900, qvol=80_000_000.0, syn_base=180_000.0)
    # Bar 105: Short Liq squeeze breakout above +1.2SD VWAP in established bull trend (close > ema89 > ema233)
    c105_base = float(candles[104]["close"])
    candles[105] = _make_candle(
        ts=candles[105]["time"],
        o=c105_base,
        h=c105_base + 520.0,
        l=c105_base - 40.0,
        c=c105_base + 420.0,
        qvol=420_000_000.0,
        syn_l=120_000.0,
        syn_s=18_500_000.0,
    )
    # Bar 106 (closed): holds inside spike high (< c105_base + 520, > inv) -> active watch
    candles[106] = _make_candle(
        candles[106]["time"], c105_base + 420.0, c105_base + 490.0, c105_base + 300.0, c105_base + 470.0, qvol=150_000_000.0, syn_l=150_000.0, syn_s=180_000.0
    )
    # Bar 107 (forming): breaks watchLevel while unclosed -> MUST stay watch (zero lookahead!)
    candles_watch = [dict(x) for x in candles[:108]]
    candles_watch[107] = _make_candle(
        candles_watch[107]["time"], c105_base + 470.0, c105_base + 650.0, c105_base + 450.0, c105_base + 610.0, qvol=180_000_000.0
    )

    res_watch = compute_signals_and_study("BTC", candles_watch, bar_minutes=15)
    assert not any(s["t"] == "lqb" and s["i"] == 107 for s in res_watch["signals"])
    assert len(res_watch["activeBosWatches"]) >= 1
    w = next(x for x in res_watch["activeBosWatches"] if x.get("tf") == "15m")
    assert w["side"] == "buy"
    assert w["setupMode"] == "TREND_SQZ_15M"
    assert w["zWindow"] == 96
    assert w["formingBreaksWatch"] is True
    assert w["watchLevel"] == pytest.approx(c105_base + 520.0)

    # Close bar 107 and confirm on candles[:109]
    candles[107] = _make_candle(
        candles[107]["time"], c105_base + 470.0, c105_base + 660.0, c105_base + 450.0, c105_base + 610.0, qvol=220_000_000.0
    )
    candles[108] = _make_candle(
        candles[108]["time"], c105_base + 610.0, c105_base + 680.0, c105_base + 580.0, c105_base + 640.0, qvol=90_000_000.0
    )
    res_conf = compute_signals_and_study("BTC", candles[:109], bar_minutes=15)
    sig = next(s for s in res_conf["signals"] if s["t"] == "lqb" and s["i"] == 107)
    assert sig["side"] == "buy"
    assert sig["setupMode"] == "TREND_SQZ_15M"
    assert sig["signalTf"] == "15m"
    assert sig["zWindow"] == 96
    assert sig["liqZ"] >= 2.0
    assert sig["tp2r"] > sig["retestEntry"] > sig["sl"]

    # Prefix invariance with full array AND verify chronological short-key ('ts'/'c') H4 candles never trigger KeyError
    t0_h4 = int(candles[0]["time"]) - 32 * 14400
    h4_short = [
        {"ts": t0_h4 + k * 14400, "c": 48_000.0 + k * 120.0}
        for k in range(36)
    ]
    res_full = compute_signals_and_study("BTC", candles, bar_minutes=15, h4_candles=h4_short)
    sig_full = next(s for s in res_full["signals"] if s["t"] == "lqb" and s["i"] == 107)
    assert sig_full["retestEntry"] == pytest.approx(sig["retestEntry"])
    assert sig_full["sl"] == pytest.approx(sig["sl"])


def test_lqb_1h_trend_aligned_sell_and_counter_trend_blocked() -> None:
    """1H W=96 (`TREND_LIQ_1H`): counter-trend 1H sells against bullish EMA89>EMA233 are blocked; bear-rally squeeze rejections with EMA89<EMA233 fire."""
    bull_candles = _make_baseline_series(120, base=2_000.0, drift_per_bar=0.8, step_sec=3600, qvol=120_000_000.0, syn_base=300_000.0)
    c104_b = float(bull_candles[104]["close"])
    bull_candles[105] = _make_candle(bull_candles[105]["time"], c104_b + 2.0, c104_b + 22.0, c104_b + 1.0, c104_b + 7.0, qvol=650_000_000.0, syn_l=100_000.0, syn_s=45_000_000.0)
    bull_candles[106] = _make_candle(bull_candles[106]["time"], c104_b + 7.0, c104_b + 8.0, c104_b - 5.0, c104_b - 2.0, qvol=220_000_000.0)
    bull_candles[107] = _make_candle(bull_candles[107]["time"], c104_b - 2.0, c104_b, c104_b - 8.0, c104_b - 4.0, qvol=90_000_000.0)
    res_counter = scan_bos_only("ETH", bull_candles[:108], bar_minutes=60)
    assert not any(s["t"] == "lqb" and s["side"] == "sell" for s in res_counter["signals"])

    # Bearish 1H EMA89 < 1H EMA233 regime: short-squeeze rally rejection + bearish BOS below spike low fires TREND_LIQ_1H sell
    candles = _make_baseline_series(120, base=2_200.0, drift_per_bar=-1.2, step_sec=3600, qvol=120_000_000.0, syn_base=300_000.0)
    c104 = float(candles[104]["close"])
    candles[105] = _make_candle(
        ts=candles[105]["time"],
        o=c104 + 2.0,
        h=c104 + 22.0,
        l=c104 + 1.0,
        c=c104 + 7.0,
        qvol=650_000_000.0,
        syn_l=100_000.0,
        syn_s=45_000_000.0,
    )
    candles[106] = _make_candle(candles[106]["time"], c104 + 7.0, c104 + 8.0, c104 - 5.0, c104 - 2.0, qvol=220_000_000.0)
    candles[107] = _make_candle(candles[107]["time"], c104 - 2.0, c104, c104 - 8.0, c104 - 4.0, qvol=90_000_000.0)

    res = scan_bos_only("ETH", candles[:108], bar_minutes=60)
    sig = next(s for s in res["signals"] if s["t"] == "lqb" and s["i"] == 106)
    assert sig["side"] == "sell"
    assert sig["setupMode"] == "TREND_LIQ_1H"
    assert sig["signalTf"] == "1h"
    assert sig["zWindow"] == 96
    assert sig["ema89Aligned"] is True
    assert sig["htfAligned"] is True
    assert sig["grade"] in ("A+", "A")
    assert sig["sl"] > sig["retestEntry"] > sig["tp2r"]


def test_lqb_1h_trend_mapped_to_15m_and_cascade_invalidation() -> None:
    """Verified Dual-TF composition: 1H TREND_LIQ_1H signal anchors onto closing 15m candle and cascade invalidation aborts cleanly."""
    h1_candles = _make_baseline_series(120, base=2_200.0, drift_per_bar=-1.2, step_sec=3600, qvol=120_000_000.0, syn_base=300_000.0)
    c104 = float(h1_candles[104]["close"])
    h1_candles[105] = _make_candle(h1_candles[105]["time"], c104 + 2.0, c104 + 22.0, c104 + 1.0, c104 + 7.0, qvol=650_000_000.0, syn_l=100_000.0, syn_s=45_000_000.0)
    h1_candles[106] = _make_candle(h1_candles[106]["time"], c104 + 7.0, c104 + 8.0, c104 - 5.0, c104 - 2.0, qvol=220_000_000.0)

    # Matching trailing 15m chart ending at h1[108]
    t_start_15m = int(h1_candles[90]["time"])
    m15_bars = _make_baseline_series(76, base=c104, drift_per_bar=0.0, step_sec=900, qvol=20_000_000.0, syn_base=40_000.0)
    for idx, b in enumerate(m15_bars):
        b["time"] = t_start_15m + idx * 900

    res = scan_bos_only("ETH", m15_bars, bar_minutes=15, h1_candles=h1_candles[:109])
    htf_sigs = [s for s in res["signals"] if s["t"] == "lqb" and s.get("setupMode") == "TREND_LIQ_1H"]
    assert len(htf_sigs) >= 1
    cs = htf_sigs[0]
    assert cs["signalTf"] == "1h"
    # 1H bar at h1_candles[106]["time"] closes at +2700s 15m bar
    assert cs["ts"] == int(h1_candles[106]["time"]) + 2700
    assert cs["causalConfirmTs"] == int(h1_candles[106]["time"]) + 3600

    # Now test cascade invalidation on 1H trend BUY (price crashes past inv_lvl -> ZERO signals, ZERO watches)
    h1_inv = _make_baseline_series(115, base=50_000.0, drift_per_bar=40.0, step_sec=3600, qvol=200_000_000.0, syn_base=500_000.0)
    base_i = float(h1_inv[109]["close"])
    h1_inv[110] = _make_candle(h1_inv[110]["time"], base_i, base_i + 150.0, base_i - 1_500.0, base_i - 500.0, qvol=1.4e9, syn_l=240_000_000.0, syn_s=100_000.0)
    h1_inv[111] = _make_candle(h1_inv[111]["time"], base_i - 500.0, base_i - 400.0, base_i - 2_800.0, base_i - 2_700.0, qvol=9e8, syn_l=3_000_000.0, syn_s=100_000.0)
    h1_inv[112] = _make_candle(h1_inv[112]["time"], base_i - 2_700.0, base_i + 400.0, base_i - 2_750.0, base_i + 300.0, qvol=6e8)
    res_inv = scan_bos_only("BTC", h1_inv[:114], bar_minutes=60)
    assert not any(s["t"] == "lqb" and s["i"] >= 110 for s in res_inv["signals"])
    assert res_inv["activeBosWatches"] == []


def test_lqb_multi_wave_cascade_not_masked_on_w96() -> None:
    """Follow-up pullback washout ($180M vs $1.8M median) in a bullish 1H EMA89>EMA233 trend MUST still arm a 1H watch after a $450M wave."""
    h1_candles = _make_baseline_series(120, base=50_200.0, drift_per_bar=45.0, step_sec=3600, qvol=180_000_000.0, syn_base=1_800_000.0)
    b104 = float(h1_candles[103]["close"])
    h1_candles[104] = _make_candle(h1_candles[104]["time"], b104, b104 + 100.0, b104 - 1_100.0, b104 - 800.0, qvol=1.5e9, syn_l=450_000_000.0, syn_s=200_000.0)
    b112 = float(h1_candles[111]["close"])
    h1_candles[112] = _make_candle(
        h1_candles[112]["time"],
        o=b112 - 200.0,
        h=b112 - 120.0,
        l=b112 - 1_650.0,
        c=b112 - 350.0,
        qvol=950_000_000.0,
        syn_l=180_000_000.0,
        syn_s=300_000.0,
    )
    h1_candles[113] = _make_candle(h1_candles[113]["time"], b112 - 350.0, b112 - 160.0, b112 - 600.0, b112 - 250.0, qvol=300_000_000.0)
    h1_candles[114] = _make_candle(h1_candles[114]["time"], b112 - 250.0, b112 - 150.0, b112 - 400.0, b112 - 200.0, qvol=150_000_000.0)

    res = scan_bos_only("BTC", h1_candles[:115], bar_minutes=60)
    assert len(res["activeBosWatches"]) >= 1
    w = next(x for x in res["activeBosWatches"] if x["t"] == "lqb")
    assert w["setupMode"] == "TREND_LIQ_1H"
    assert w["side"] == "buy"
    assert w["watchLevel"] == pytest.approx(b112 - 120.0)


def test_ofb_1h_orderflow_donchian_breakout_and_ema_stack_gate() -> None:
    """OFB_DON48_1H: 48H Donchian expansion + 1.35x Vol + |CLV|>=0.45 fires when 1H EMA89 & EMA233 align, and blocks counter-trend."""
    bull = _make_baseline_series(120, base=2_000.0, drift_per_bar=1.2, step_sec=3600, qvol=100_000_000.0, syn_base=200_000.0)
    don_hi = max(float(c["high"]) for c in bull[60:108])
    bull[108] = _make_candle(
        bull[108]["time"],
        o=don_hi - 3.0,
        h=don_hi + 18.0,
        l=don_hi - 5.0,
        c=don_hi + 16.0,  # CLV = +0.826 >= 0.45, closes above 48H Donchian high
        qvol=220_000_000.0,
    )
    bull[108]["takerBuyQvol"] = 145_000_000.0  # positive initiative delta
    res_bull = scan_bos_only("SOL", bull[:110], bar_minutes=60)
    ofb_buy = [s for s in res_bull["signals"] if s["t"] == "ofb"]
    assert len(ofb_buy) >= 1
    assert ofb_buy[-1]["side"] == "buy"
    assert ofb_buy[-1]["setupMode"] == "OFB_DON48_1H"
    assert ofb_buy[-1]["trailRule"] == "5.5x 1H ATR Chand"
    assert ofb_buy[-1]["sl"] < ofb_buy[-1]["retestEntry"]

    # Counter-trend breakdown on bullish EMA89>EMA233 must NOT emit a short OFB signal
    don_lo = min(float(c["low"]) for c in bull[60:108])
    bull[108] = _make_candle(bull[108]["time"], don_lo + 4.0, don_lo + 6.0, don_lo - 20.0, don_lo - 18.0, qvol=250_000_000.0)
    bull[108]["takerBuyQvol"] = 60_000_000.0
    res_counter = scan_bos_only("SOL", bull[:110], bar_minutes=60)
    assert not any(s["t"] == "ofb" and s["side"] == "sell" for s in res_counter["signals"])


def test_build_spike_feed_payload_emits_liq_source_and_supports_fx(monkeypatch: pytest.MonkeyPatch) -> None:
    from liquidation_terminal.server import inhouse_liq_engine as eng

    monkeypatch.setattr(
        eng,
        "load_hybrid_klines_and_oi",
        lambda sym, tf_k, win_k, **kw: (
            [
                {"ts": 1_796_342_400 + i * (14400 if tf_k == "4h" else 1800), "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.2, "qvol": 1e6, "vol": 1e4, "taker_buy_qvol": 5e5}
                for i in range(250 if tf_k == "4h" else 10)
            ],
            {},
            {},
        ),
    )
    monkeypatch.setattr(eng, "_lookup_orderflow_liq_overlay", lambda sym, tf_k, kl, oi_map=None: ([1200.0] * len(kl), [800.0] * len(kl), ["synth_of"] * len(kl)))
    monkeypatch.setattr(eng, "fetch_binance_klines", lambda sym, interval, limit: [{"ts": 1_796_000_000 + i * 14400, "c": 99.5} for i in range(250)])

    payload = eng.build_spike_feed_payload("BTC")
    assert payload["ok"] is True
    assert payload["sym"] == "BTC"
    assert payload["candles"][0]["liqSource"] == "synth_of"
    assert isinstance(payload["generatedAt"], int)
    assert len(payload["trendCandles"]) == 250

    fx_payload = eng.build_spike_feed_payload("EURUSD")
    assert fx_payload["ok"] is True
    assert fx_payload["sym"] == "EURUSD"
    assert len(fx_payload["trendCandles"]) == 250
    assert fx_payload["candles"][0]["synthLongLiqUsd"] >= 0.0


def test_build_spike_feed_requests_4h_trend_and_resamples_hourly_buckets(monkeypatch) -> None:
    import time
    from liquidation_terminal.server import inhouse_liq_engine as eng

    seen_calls: list[tuple[str, int]] = []
    now_s = (int(time.time()) // 14400) * 14400
    fake_4h = [{"ts": now_s - i * 14400, "o": 100.0, "h": 102.0, "l": 99.0, "c": 101.0, "qvol": 1e6} for i in range(1000, 0, -1)]
    monkeypatch.setattr(eng, "build_light_bos_candles", lambda sym, tf="30m", window="14d": {
        "sym": "BTC", "barMinutes": 30, "generatedAt": now_s, "candles": [],
    })

    def _fake_klines(sym, iv, lim, **kw):
        seen_calls.append((iv, lim))
        return fake_4h[-lim:]

    monkeypatch.setattr(eng, "fetch_binance_klines", _fake_klines)
    payload = eng.build_spike_feed_payload("BTC")
    assert seen_calls == [("4h", 1000)]
    assert len(payload["trendCandles"]) == 1000
    assert payload["trendCandles"][1]["time"] - payload["trendCandles"][0]["time"] == 14400

    hourly = [
        {"ts": 14400 * 10 + 3600 * h, "o": 10.0 + h, "h": 15.0 if h == 2 else 12.0, "l": 8.0 if h == 1 else 9.5, "c": 11.0 + h, "vol_base": 100.0, "qvol": 1000.0, "taker_buy_qvol": 500.0}
        for h in range(4)
    ]
    res4 = eng._resample_kline_rows(hourly, 14400)
    assert len(res4) == 1
    assert res4[0]["ts"] == 14400 * 10
    assert res4[0]["o"] == 10.0 and res4[0]["h"] == 15.0 and res4[0]["l"] == 8.0 and res4[0]["c"] == 14.0 and res4[0]["qvol"] == 4000.0


def test_lookup_orderflow_liq_overlay_30m_duckdb_pairing(tmp_path, monkeypatch) -> None:
    """Bug 1 fix: 30m overlay groups exact 2x m15 DuckDB bars into legend/synth_mv and keeps synth_of gated."""
    import duckdb
    from liquidation_terminal.server import inhouse_liq_engine as eng

    pkg_root = tmp_path / "pkg"
    pkg_root.mkdir()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    duck_p = data_dir / "orderflow_liq.duckdb"
    t0 = 1_796_040_000
    assert t0 % 1800 == 0

    con = duckdb.connect(str(duck_p))
    try:
        con.execute(
            """
            CREATE TABLE orderflow_liq_bars (
                symbol VARCHAR, tf VARCHAR, ts BIGINT,
                real_long_liq_usd DOUBLE, real_short_liq_usd DOUBLE,
                synth_algo_l DOUBLE, synth_algo_s DOUBLE, fr_o DOUBLE
            )
            """
        )
        # Bucket 0 (t0): 2 m15 bars both with real_liq -> legend sum
        con.execute("INSERT INTO orderflow_liq_bars VALUES ('BTC', 'm15', ?, 100.0, 200.0, 90.0, 180.0, 0.0001)", [t0])
        con.execute("INSERT INTO orderflow_liq_bars VALUES ('BTC', 'm15', ?, 150.0, 50.0, 140.0, 40.0, 0.0001)", [t0 + 900])
        # Bucket 1 (t0 + 1800): 2 m15 bars where one lacks real_liq, both have synth_algo -> synth_mv sum
        con.execute("INSERT INTO orderflow_liq_bars VALUES ('BTC', 'm15', ?, 50.0, 50.0, 300.0, 400.0, 0.0001)", [t0 + 1800])
        con.execute("INSERT INTO orderflow_liq_bars VALUES ('BTC', 'm15', ?, NULL, NULL, 200.0, 100.0, 0.0001)", [t0 + 2700])
        # Bucket 2 (t0 + 3600): incomplete (only 1 m15 bar) -> NOT matched (falls back to synth_wt)
        con.execute("INSERT INTO orderflow_liq_bars VALUES ('BTC', 'm15', ?, 999.0, 999.0, 999.0, 999.0, 0.0001)", [t0 + 3600])
    finally:
        con.close()

    monkeypatch.setattr(eng, "PKG_ROOT", pkg_root)
    kl = [
        {"ts": t0, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "qvol": 1e6},
        {"ts": t0 + 1800, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "qvol": 1e6},
        {"ts": t0 + 3600, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "qvol": 1e6},
    ]
    out_l, out_s, out_src = eng._lookup_orderflow_liq_overlay("BTC", "30m", kl)
    assert out_src == ["legend", "synth_mv", "synth_wt"]
    assert out_l[0] == pytest.approx(250.0)
    assert out_s[0] == pytest.approx(250.0)
    assert out_l[1] == pytest.approx(500.0)
    assert out_s[1] == pytest.approx(500.0)
    assert out_l[2] is None and out_s[2] is None


def test_build_light_bos_candles_causal_fr_and_fail_safe(tmp_path, monkeypatch) -> None:
    """Verify causal fts <= confirm_at funding attachment, DuckDB fallback, offline fail-safe, and FX/TradFi skip."""
    import duckdb
    from liquidation_terminal.server import inhouse_liq_engine as eng

    pkg_root = tmp_path / "pkg"
    pkg_root.mkdir()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    duck_p = data_dir / "orderflow_liq.duckdb"
    t0 = 1_796_342_400
    con = duckdb.connect(str(duck_p))
    try:
        con.execute(
            """
            CREATE TABLE orderflow_liq_bars (
                symbol VARCHAR, tf VARCHAR, ts BIGINT,
                real_long_liq_usd DOUBLE, real_short_liq_usd DOUBLE,
                synth_algo_l DOUBLE, synth_algo_s DOUBLE, fr_o DOUBLE
            )
            """
        )
        # Historical fr_o for bar 1 (t0 + 1800) before REST funding window starts
        con.execute("INSERT INTO orderflow_liq_bars VALUES ('BTC', 'm15', ?, NULL, NULL, 100.0, 100.0, 0.00004)", [t0 + 1800])
    finally:
        con.close()

    monkeypatch.setattr(eng, "PKG_ROOT", pkg_root)
    kl_bars = [
        {"ts": t0 + i * 1800, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.2, "qvol": 1e6, "vol": 1e4, "taker_buy_qvol": 5e5}
        for i in range(6)
    ]
    monkeypatch.setattr(eng, "load_hybrid_klines_and_oi", lambda sym, tf_k, win_k, **kw: (kl_bars, {}, {}))
    monkeypatch.setattr(eng, "_lookup_orderflow_liq_overlay", lambda sym, tf_k, kl, oi_map=None: ([100.0] * len(kl), [100.0] * len(kl), ["synth_of"] * len(kl)))

    seen_urls: list[tuple[str, float]] = []

    def fake_http(url: str, **kw):
        seen_urls.append((url, float(kw.get("ttl_s", 0.0))))
        if "fundingRate" in url:
            # Bar 2 confirm_at = t0 + 5400; Bar 3 confirm_at = t0 + 7200; Bar 4 confirm_at = t0 + 9000
            return [
                {"fundingTime": (t0 + 5400) * 1000, "fundingRate": "0.00012"},
                {"fundingTime": (t0 + 9000) * 1000, "fundingRate": "-0.00003"},
            ]
        return []

    monkeypatch.setattr(eng, "_http_get_json", fake_http)
    res = eng.build_light_bos_candles("BTC", tf="30m", window="3d")
    assert any("/fapi/v1/fundingRate?symbol=BTCUSDT&limit=100" in u and ttl == 120.0 for u, ttl in seen_urls)
    frs = [c["fr"] for c in res["candles"]]
    # Bar 0 (confirm_at=t0+1800): DuckDB fr_o at t0+1800 -> 0.00004
    assert frs[0] == pytest.approx(0.00004)
    # Bar 1 (confirm_at=t0+3600 < t0+5400): must NOT leak future t0+5400 REST rate -> keeps 0.00004
    assert frs[1] == pytest.approx(0.00004)
    # Bar 2 (confirm_at=t0+5400): exact REST match -> 0.00012
    assert frs[2] == pytest.approx(0.00012)
    # Bar 3 (confirm_at=t0+7200): carries forward 0.00012 (does NOT peek at t0+9000)
    assert frs[3] == pytest.approx(0.00012)
    # Bar 4 (confirm_at=t0+9000): updates to -0.00003
    assert frs[4] == pytest.approx(-0.00003)

    # FX and TradFi skip funding HTTP calls cleanly
    seen_urls.clear()
    assert eng._load_causal_funding_series("EURUSD", t0, t0 + 10800) == []
    assert eng._load_causal_funding_series("XAU", t0, t0 + 10800) == []
    assert eng._load_causal_funding_series("NVDA", t0, t0 + 10800) == []
    assert seen_urls == []

    # Offline funding failure must NEVER fail build_light_bos_candles and sets fr=None when no fresh DuckDB exists
    duck_p.unlink()
    monkeypatch.setattr(eng, "_http_get_json", lambda *a, **kw: (_ for _ in ()).throw(OSError("offline")))
    res_fail = eng.build_light_bos_candles("ETH", tf="30m", window="3d")
    assert res_fail["ok"] is True
    assert all(c["fr"] is None for c in res_fail["candles"])


def test_fx_chart_and_spike_feed_share_liquidation_source(monkeypatch) -> None:
    """EURJPY chart subpane (build_chart_payload) and Watch scanner (build_light_bos_candles)
    must emit identical synthLongLiqUsd/synthShortLiqUsd and liqSource while keeping sweptShortUsd."""
    from liquidation_terminal.server import inhouse_fx_engine as fx_eng
    from liquidation_terminal.server import inhouse_liq_engine as eng

    t0 = 1_797_400_000 - (1_797_400_000 % 1800)
    kl = [
        {
            "ts": t0 + i * 1800,
            "o": 173.1 + 0.005 * i,
            "h": 173.15 + 0.005 * i,
            "l": 173.05 + 0.005 * i,
            "c": 173.12 + 0.005 * i,
            "vol": 100.0 + i,
            "qvol": 1_000_000.0,
            "base_qvol": 5_780.0,
            "taker_buy_qvol": 550_000.0,
        }
        for i in range(45)
    ]
    seen_qvols: list[float] = []

    def fake_overlay(sym, tf_k, kl_in, oi_map=None):
        seen_qvols.append(float(kl_in[0]["qvol"]))
        s_vals = [2_276_854.3 if idx == 44 else 1_200.0 for idx in range(len(kl_in))]
        l_vals = [500.0] * len(kl_in)
        srcs = ["synth_of_runtime"] * len(kl_in)
        return l_vals, s_vals, srcs

    monkeypatch.setattr(eng, "load_hybrid_klines_and_oi", lambda sym, tf_k, win_k, **kw: (kl, {}, {"stale": False, "liveStats": {}}))
    monkeypatch.setattr(eng, "_lookup_orderflow_liq_overlay", fake_overlay)
    monkeypatch.setattr(fx_eng, "fetch_bis_policy_rates", lambda: {})
    monkeypatch.setattr(fx_eng, "fetch_fx_cot_positioning", lambda pair: {})
    monkeypatch.setattr(
        fx_eng,
        "build_fx_liq_heatmap",
        lambda sym, candles, bar_minutes, model_id=1, mode="coin": {
            "_y": [173.0, 173.5],
            "_mat": __import__("numpy").zeros((len(candles), 2)),
            "_tail": __import__("numpy").zeros(2),
            "_dois": __import__("numpy").zeros(len(candles)),
            "_swept_long": __import__("numpy").zeros(len(candles)),
            "_swept_short": __import__("numpy").array([80_159_203.2 if i == 43 else 0.0 for i in range(len(candles))]),
            "_births": set(),
            "priceStep": 0.01,
            "model": 1,
            "modelName": "FX-Mock",
            "lastPrice": float(candles[-1]["c"]),
            "rows": 2,
            "births": 0,
            "oiCoveragePct": 100.0,
            "volatility": {},
            "walls": [],
            "behaviorStats": {},
            "overview": {"openLongUsd": 0.0, "openShortUsd": 0.0},
            "keyLevels": {"above": [], "below": []},
        },
    )
    light = eng.build_light_bos_candles("EURJPY", tf="30m", window="7d")
    chart = eng.build_chart_payload("EURJPY", tf="30m", window="7d", model_id=1, mode="pair")

    assert seen_qvols == [5_780.0, 5_780.0]
    assert chart["candles"][-1]["liqSource"] == light["candles"][-1]["liqSource"] == "synth_of_runtime"
    assert chart["candles"][-1]["synthShortLiqUsd"] == light["candles"][-1]["synthShortLiqUsd"] == 2_276_854.3
    # Heatmap swept pool bar on bar 43 remains preserved separately on sweptShortUsd
    assert chart["candles"][43]["sweptShortUsd"] == pytest.approx(80_159_203.2)
