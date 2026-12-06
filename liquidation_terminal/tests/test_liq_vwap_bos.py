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


def test_build_spike_feed_payload_emits_liq_source_and_rejects_fx(monkeypatch: pytest.MonkeyPatch) -> None:
    from liquidation_terminal.server import inhouse_liq_engine as eng

    monkeypatch.setattr(
        eng,
        "load_hybrid_klines_and_oi",
        lambda sym, tf_k, win_k, **kw: (
            [{"ts": 1_796_342_400 + i * 900, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.2, "qvol": 1e6, "vol": 1e4, "taker_buy_qvol": 5e5} for i in range(10)],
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
    with pytest.raises(ValueError):
        eng.build_spike_feed_payload("EURUSD")
