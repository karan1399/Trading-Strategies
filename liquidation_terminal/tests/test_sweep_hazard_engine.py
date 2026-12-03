"""Unit & Mathematical Causality Tests for `inhouse_sweep_hazard.py`."""

from __future__ import annotations

import math
from scipy import special

from liquidation_terminal.server.inhouse_sweep_hazard import (
    _cluster_heatmap_profile_zones,
    compute_causal_sweep_timing,
    gbm_first_passage_prob,
)


def _make_synthetic_15m_candles(n: int = 260, seed_px: float = 100.0):
    candles = []
    oi = {}
    t0 = 1790812800  # 2026-10-01 00:00 UTC
    px = seed_px
    cur_oi = 500_000.0
    for i in range(n):
        wave = math.sin(i * 0.21) * 0.45 + math.cos(i * 0.07) * 0.30
        nxt = max(10.0, px * (1.0 + wave * 0.0035))
        hi = max(px, nxt) * (1.0 + 0.0022 + 0.0010 * (i % 5 == 0))
        lo = min(px, nxt) * (1.0 - 0.0022 - 0.0010 * (i % 7 == 0))
        qv = 4_000_000.0 * (1.0 + 0.4 * abs(wave))
        ts_i = t0 + i * 900
        candles.append({
            "ts": ts_i,
            "o": px,
            "h": hi,
            "l": lo,
            "c": nxt,
            "qvol": qv,
            "taker_buy_qvol": qv * (0.56 if wave > 0 else 0.44),
            "trades": 3200 + int(800 * abs(wave)),
        })
        cur_oi += (1800.0 if i % 3 == 0 else -400.0)
        oi[ts_i] = cur_oi
        px = nxt
    oi[t0 + n * 900] = cur_oi
    return candles, oi


def test_gbm_first_passage_analytical_identities():
    assert math.isclose(gbm_first_passage_prob(0.0, 0.005, 4.0), 1.0, rel_tol=1e-9)
    assert gbm_first_passage_prob(0.50, 0.002, 1.0) < 1e-12
    # At d_log = sigma_bar and H = 1 bar: erfc(1 / sqrt(2))
    expected = float(special.erfc(1.0 / math.sqrt(2.0)))
    assert math.isclose(gbm_first_passage_prob(0.01, 0.01, 1.0), expected, rel_tol=1e-9)
    # Strictly non-decreasing in horizon H
    probs = [gbm_first_passage_prob(0.012, 0.004, h) for h in (2, 4, 8, 16, 48, 96)]
    assert probs == sorted(probs)


def test_causal_sweep_timing_monotonicity_and_reverse_timer_fields():
    candles, oi = _make_synthetic_15m_candles(240)
    fixed_now_ms = 1791000000000
    res = compute_causal_sweep_timing("SOLUSDT", candles, oi_series=oi, now_ms=fixed_now_ms)
    assert res["ok"] is True
    assert res["computed_at_ms"] == fixed_now_ms
    assert res["hottest_zone"] is not None
    assert len(res["short_walls_above"]) >= 1
    assert len(res["long_walls_below"]) >= 1

    for w in res["short_walls_above"] + res["long_walls_below"]:
        assert w["zone_low"] <= w["wall_price"] <= w["zone_high"]
        assert w["zone_usd"] >= w["wall_usd"] > 0
        sp = w["sweep_prob"]
        seq = [sp["30m"], sp["1h"], sp["2h"], sp["4h"], sp["12h"], sp["24h"]]
        assert seq == sorted(seq), f"Non-monotonic survival CDF: {seq}"
        assert all(0.0 < p < 1.0 for p in seq)
        eta = w["eta_hours"]
        assert eta["p25"] <= eta["median_p50"] <= eta["p75"]
        assert 0 < w["danger_window_sec"] <= w["eta_countdown_sec"]
        assert w["target_hit_ts_ms"] == fixed_now_ms + w["eta_countdown_sec"] * 1000
        assert w["danger_open_ts_ms"] == fixed_now_ms + w["danger_window_sec"] * 1000
        assert 0.0 <= w["urgency_score"] <= 100.0
        # Distant low-probability zones must never false-trigger RED_ALERT_IGNITED
        if sp["4h"] < 0.15 and sp["1h"] < 0.08:
            assert w["hazard_regime"] not in ("IMMINENT_SWEEP", "RED_ALERT_IGNITED")

    race = res["dual_wall_first_passage_race"]
    assert race is not None
    assert math.isclose(
        race["forensic_short_first_prob"] + race["forensic_long_first_prob"],
        1.0,
        abs_tol=1e-4,
    )


def test_heatmap_profile_zone_clustering_and_live_spot_elasticity():
    candles, oi = _make_synthetic_15m_candles(240, seed_px=100.0)
    spot = float(candles[-1]["c"])
    grid = [round(spot * (0.94 + i * 0.002), 4) for i in range(65)]
    profile = [100_000.0 for _ in grid]
    # Plant a bright short heatmap band +0.8%..+1.2% above spot and a long band -1.0%..-0.6% below
    for idx, g in enumerate(grid):
        if spot * 1.008 <= g <= spot * 1.012:
            profile[idx] = 8_500_000.0
        elif spot * 0.988 <= g <= spot * 0.992:
            profile[idx] = 7_200_000.0

    chart_payload = {"yPrices": grid, "tailProfile": profile, "priceStep": round(spot * 0.002, 4)}
    s_zones, l_zones = _cluster_heatmap_profile_zones(chart_payload, spot)
    assert len(s_zones) >= 1 and len(l_zones) >= 1
    assert s_zones[0]["zone_high"] > s_zones[0]["zone_low"] > spot
    assert l_zones[0]["zone_low"] < l_zones[0]["zone_high"] < spot

    res_far = compute_causal_sweep_timing(
        "ETHUSDT", candles, oi_series=oi, chart_payload=chart_payload, live_spot_override=spot
    )
    # Nudge live spot closer toward the short heatmap zone -> reverse countdown must shrink
    closer_spot = spot + 0.55 * (s_zones[0]["zone_low"] - spot)
    res_close = compute_causal_sweep_timing(
        "ETHUSDT", candles, oi_series=oi, chart_payload=chart_payload, live_spot_override=closer_spot
    )
    assert res_close["short_walls_above"][0]["eta_countdown_sec"] < res_far["short_walls_above"][0]["eta_countdown_sec"]


def test_causal_sweep_timing_strict_truncation_invariance():
    candles_full, oi_full = _make_synthetic_15m_candles(260)
    candles_200 = candles_full[:200]
    oi_200 = {k: v for k, v in oi_full.items() if k <= candles_200[-1]["ts"]}

    res_a = compute_causal_sweep_timing("BTCUSDT", candles_200, oi_series=oi_200)
    # Append extreme future shock bars 200..259 and truncate back to 200 -> must match identically
    shocked = list(candles_200) + [
        {**c, "h": c["h"] * 1.5, "c": c["c"] * 1.4, "qvol": c["qvol"] * 50.0}
        for c in candles_full[200:]
    ]
    res_b = compute_causal_sweep_timing("BTCUSDT", shocked[:200], oi_series=oi_200)
    assert res_a == res_b


def test_concurrent_sweep_timing_thread_safety():
    """Concurrent multi-thread sweep scoring must not race LightGBM native predict buffers."""
    import concurrent.futures

    candles, oi = _make_synthetic_15m_candles(240)
    syms = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "SUIUSDT", "BNBUSDT", "AVAXUSDT"]

    def _run_one(s: str):
        out = compute_causal_sweep_timing(s, candles, oi_series=oi, now_ms=1791000000000)
        assert out["ok"] is True and out["hottest_zone"] is not None
        return out["hottest_zone"]["eta_countdown_sec"]

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        etas = list(pool.map(_run_one, syms * 3))
    assert len(etas) == 24 and all(e > 0 for e in etas)


def test_multi_asset_universe_precision_and_hl_mappings():
    from liquidation_terminal.server.inhouse_fp_signals import bin_price_half_up
    from liquidation_terminal.server.inhouse_liq_server import SYM_RE
    from liquidation_terminal.server.inhouse_sweep_hazard import DEFAULT_RADAR_SYMS, RADAR_PACKS
    from liquidation_terminal.server.inhouse_whale_tracker import resolve_hl_coin

    assert set(("core", "crypto", "commodities", "indices", "equities", "all")).issubset(RADAR_PACKS.keys())
    assert all(len(RADAR_PACKS[k]) > 0 for k in ("core", "crypto", "commodities", "indices", "equities", "all"))
    assert "NVDA" in DEFAULT_RADAR_SYMS and "BTC" in DEFAULT_RADAR_SYMS and "CL" in DEFAULT_RADAR_SYMS

    assert resolve_hl_coin("BZ") == ("xyz:BRENTOIL", "xyz")
    assert resolve_hl_coin("PLTR") == ("xyz:PLTR", "xyz")
    assert resolve_hl_coin("SPCX") == ("xyz:SPCX", "xyz")
    assert resolve_hl_coin("ANT") == ("xyz:ANT", "xyz")
    assert resolve_hl_coin("1000PEPE") == ("kPEPE", "main")
    assert resolve_hl_coin("HYPE") == ("HYPE", "main")

    assert bin_price_half_up(0.0033371, 2e-6) == 0.003338
    assert bin_price_half_up(0.0033391, 1e-7) == 0.0033391

    assert SYM_RE.match("F")
    assert SYM_RE.match("1000PEPE")
    assert not SYM_RE.match("BTC/USDT")
