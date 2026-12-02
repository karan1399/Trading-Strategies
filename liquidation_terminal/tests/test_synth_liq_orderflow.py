"""Causality, Graceful-Fallback, Monotonicity & CDP Schema Tests for synth_liq_orderflow."""
from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.engine import orderflow_liq_db  # noqa: E402
from liquidation_terminal.engine.synth_liq_orderflow import (  # noqa: E402
    DEFAULT_ORDERFLOW_MODEL_PATH,
    compute_orderflow_liq_features,
    load_orderflow_bundle,
    load_orderflow_bundle_for_symbol,
    predict_orderflow_liquidations,
    reconcile_multiresolution_predictions,
)
from scripts.cg_legend_cdp_pull import merge_legend_streams, parse_aggregated_liq_rows  # noqa: E402


def _make_bars_and_1m(n: int = 240, step_s: int = 900, start_px: float = 1800.0):
    base_ts = 1_795_000_000
    bars = []
    k1_rows = []
    px = start_px
    m_per = step_s // 60
    for i in range(n):
        ts = base_ts + i * step_s
        drift = -4.0 if i % 19 == 0 else (3.5 if i % 23 == 0 else (0.3 * math.sin(i * 0.4)))
        o = px
        lo_b = o
        hi_b = o
        qvol_b = 0.0
        for m in range(m_per):
            mts = ts + m * 60
            mo = px
            mc = max(50.0, mo + drift / m_per + 0.25 * math.cos(i + m))
            mh = max(mo, mc) + mo * 0.0008
            ml = min(mo, mc) - mo * 0.0010
            mvol = 120.0 + ((i + m) % 5) * 45.0
            mtbv = mvol * (0.28 if drift < 0 else (0.72 if drift > 0 else 0.50))
            k1_rows.append({
                "bar_1m": mts, "open": mo, "high": mh, "low": ml, "close": mc,
                "volume": mvol, "taker_buy_vol": mtbv, "count": 400 + (m * 25),
            })
            lo_b = min(lo_b, ml)
            hi_b = max(hi_b, mh)
            qvol_b += mvol * mc
            px = mc
        bars.append({
            "ts": ts, "o": o, "h": hi_b, "l": lo_b, "c": px,
            "qvol": qvol_b, "oi_c": 4.2e9 + (i % 15) * 2e7, "fr_o": 0.008,
        })
    return pd.DataFrame(bars), pd.DataFrame(k1_rows)


def test_orderflow_zero_lookahead_and_footprint_clean():
    bars_df, k1_df = _make_bars_and_1m(240, step_s=900)
    fp_df = k1_df[["bar_1m", "volume"]].copy()
    fp_df["buy_usd"] = fp_df["volume"] * 900.0
    fp_df["sell_usd"] = fp_df["volume"] * 3200.0

    res_clean = predict_orderflow_liquidations(
        bars_df, tf_name="m15", k1_df=k1_df, footprint_df=fp_df, oi_is_coin=False,
    )

    bars_fut = bars_df.copy()
    k1_fut = k1_df.copy()
    fp_fut = fp_df.copy()
    cut_idx = 180
    cut_ts = int(bars_df["ts"].iloc[cut_idx])
    bars_fut.loc[cut_idx:, ["h", "qvol", "oi_c"]] *= [2.5, 40.0, 0.5]
    bars_fut.loc[cut_idx:, "l"] *= 0.45
    k1_fut.loc[k1_fut["bar_1m"] >= cut_ts, ["low", "volume"]] *= [0.4, 50.0]
    fp_fut.loc[fp_fut["bar_1m"] >= cut_ts, "sell_usd"] *= 100.0

    res_fut = predict_orderflow_liquidations(
        bars_fut, tf_name="m15", k1_df=k1_fut, footprint_df=fp_fut, oi_is_coin=False,
    )

    for key in ("eq_l", "eq_s", "algo_l", "algo_s", "sim_l_swept", "sim_s_swept", "intra_mdd", "intra_mru"):
        assert np.all(np.isfinite(res_clean[key]))
        assert np.all(res_clean[key] >= 0.0)
        assert np.allclose(res_clean[key][:cut_idx], res_fut[key][:cut_idx], rtol=1e-9, atol=1e-9), f"Lookahead leaked in {key}"


def test_missing_aux_streams_and_zero_oi_graceful_fallback():
    bars_df, _ = _make_bars_and_1m(24, step_s=900)
    bars_min = bars_df[["ts", "o", "h", "l", "c", "qvol"]].copy()
    res_min = predict_orderflow_liquidations(bars_min, tf_name="m15", k1_df=None, metrics_5m_df=None, footprint_df=None)
    for key in ("eq_l", "eq_s", "algo_l", "algo_s"):
        assert len(res_min[key]) == 24
        assert np.all(np.isfinite(res_min[key]))
        assert np.all(res_min[key] >= 0.0)

    bars_zero_oi = bars_min.copy()
    bars_zero_oi["oi_c"] = 0.0
    res_z = predict_orderflow_liquidations(bars_zero_oi, tf_name="h4", bundle=None)
    assert len(res_z["eq_l"]) == 24 and np.all(np.isfinite(res_z["eq_l"]))


def test_equation_crash_monotonicity_and_multires_reconcile():
    bars_df, k1_df = _make_bars_and_1m(40, step_s=300)
    calm = predict_orderflow_liquidations(bars_df, tf_name="m5", k1_df=k1_df, bundle=None)
    bars_crash = bars_df.copy()
    bars_crash.iloc[-1, bars_crash.columns.get_loc("l")] *= 0.88
    bars_crash.iloc[-1, bars_crash.columns.get_loc("c")] *= 0.90
    bars_crash.iloc[-1, bars_crash.columns.get_loc("qvol")] *= 25.0
    k1_crash = k1_df.copy()
    last_ts = int(bars_crash["ts"].iloc[-1])
    k1_crash.loc[k1_crash["bar_1m"] >= last_ts, "low"] *= 0.88
    k1_crash.loc[k1_crash["bar_1m"] >= last_ts, "volume"] *= 25.0
    k1_crash.loc[k1_crash["bar_1m"] >= last_ts, "taker_buy_vol"] *= 0.2
    crash = predict_orderflow_liquidations(bars_crash, tf_name="m5", k1_df=k1_crash, bundle=None)
    assert crash["eq_l"][-1] > calm["eq_l"][-1] * 5.0

    # Multi-resolution additive reconciliation check (3 x m5 -> 1 x m15)
    m5_ts = bars_df["ts"].to_numpy(dtype=np.int64)[:9]
    m15_ts = np.unique((m5_ts // 900) * 900)
    rl, rs = reconcile_multiresolution_predictions(
        m5_ts, np.full(9, 10_000.0), np.full(9, 5_000.0),
        m15_ts, np.full(len(m15_ts), 20_000.0), np.full(len(m15_ts), 10_000.0),
        coarse_sec=900, expected_sub_bars=3, blend_weight=0.5,
    )
    assert len(rl) == len(m15_ts) and np.all(np.isfinite(rl))


def test_legend_cdp_tuple_order_and_eth_bundle():
    # CoinGlass #aggregated_liq_kline tuple order is strictly [ts, short_liq_usd, long_liq_usd]
    liq = parse_aggregated_liq_rows([[1796025600, "439811.87", "2622860.42"]])
    assert float(liq["short_liq_usd"].iloc[0]) == 439811.87
    assert float(liq["long_liq_usd"].iloc[0]) == 2622860.42
    merged = merge_legend_streams(
        [[1796025600, "1660.0", "1670.0", "1647.0", "1664.0", "500000000"]],
        [[1796025600, "439811.87", "2622860.42"]],
    )
    assert len(merged) == 1 and "long_liq_usd" in merged.columns

    if DEFAULT_ORDERFLOW_MODEL_PATH.exists():
        import warnings
        b = load_orderflow_bundle(DEFAULT_ORDERFLOW_MODEL_PATH)
        assert b is not None and "universal_eq" in b and "m15" in b["tf_models"]
        bars_df, k1_df = _make_bars_and_1m(60, step_s=900)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            out = predict_orderflow_liquidations(bars_df, tf_name="m15", k1_df=k1_df, bundle=b)
        assert not [w for w in caught if "feature names" in str(w.message).lower()]
        assert np.all(np.isfinite(out["algo_l"])) and np.all(np.isfinite(out["algo_s"]))


def test_multi_venue_bundles_and_mv_zero_lookahead():
    import warnings
    bars_df, k1_df = _make_bars_and_1m(160, step_s=3600)
    bars_df["bybit_h"] = bars_df["h"] * 1.001
    bars_df["bybit_l"] = bars_df["l"] * 0.999
    bars_df["bybit_qvol"] = bars_df["qvol"] * 0.6
    bars_df["bybit_oi_o"] = bars_df["oi_c"] * 0.55
    bars_df["bybit_oi_c"] = bars_df["oi_c"] * 0.54
    bars_df["okx_h"] = bars_df["h"] * 1.0005
    bars_df["okx_l"] = bars_df["l"] * 0.9995
    bars_df["okx_qvol"] = bars_df["qvol"] * 0.45
    bars_df["okx_oi_o"] = bars_df["oi_c"] * 0.40
    bars_df["okx_oi_c"] = bars_df["oi_c"] * 0.39
    bars_df["gate_oi_o"] = bars_df["oi_c"] * 0.25
    bars_df["gate_oi_c"] = bars_df["oi_c"] * 0.25

    for sym in ("BTC", "ETH", "SOL", "XRP", "XAU"):
        b = load_orderflow_bundle_for_symbol(sym)
        if b is None:
            continue
        assert "h1" in b.get("tf_mv_models", {})
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            res1 = predict_orderflow_liquidations(bars_df, tf_name="h1", k1_df=k1_df, bundle=b, prefer_multi_venue=True)
            bars_mut = bars_df.copy()
            bars_mut.loc[120:, ["bybit_oi_c", "okx_oi_c"]] *= 0.4
            bars_mut.loc[120:, ["bybit_l", "okx_l"]] *= 0.6
            res2 = predict_orderflow_liquidations(bars_mut, tf_name="h1", k1_df=k1_df, bundle=b, prefer_multi_venue=True)
        assert not [w for w in caught if "feature names" in str(w.message).lower()]
        assert np.allclose(res1["algo_l"][:120], res2["algo_l"][:120], rtol=1e-9, atol=1e-9)
        assert np.allclose(res1["algo_s"][:120], res2["algo_s"][:120], rtol=1e-9, atol=1e-9)


def test_orderflow_liq_db_build_and_schema(tmp_path, monkeypatch):
    _, k1_df = _make_bars_and_1m(70, step_s=3600)
    fp_dir = tmp_path / "fp"
    live_dir = tmp_path / "live"
    db_dir = tmp_path / "db"
    cg_dir = tmp_path / "cg"
    fp_dir.mkdir()
    live_dir.mkdir()
    db_dir.mkdir()
    cg_dir.mkdir()
    k1_df.to_parquet(fp_dir / "TESTSYM1USDT_klines_1m.parquet", index=False)

    monkeypatch.setattr(orderflow_liq_db, "BINANCE_FP_DIR", fp_dir)
    monkeypatch.setattr(orderflow_liq_db, "LIVE_CACHE_DIR", live_dir)
    monkeypatch.setattr(orderflow_liq_db, "DB_DIR", db_dir)
    monkeypatch.setattr(orderflow_liq_db, "REPO_ROOT", tmp_path)

    out_p = orderflow_liq_db.build_asset_tf_table("TESTSYM1", "h1")
    assert out_p is not None and out_p.exists()
    df = pd.read_parquet(out_p)
    for col in (
        "ts", "close_ts", "c", "synth_algo_l", "synth_algo_s",
        "algo_l_rk", "algo_s_rk", "algo_l_z48", "algo_s_z48",
        "algo_l_z96", "algo_s_z96", "algo_l_oi_z", "wick_lo_pct",
        "fp_imb_ratio", "liq_skew", "ema21", "vwz48", "clv", "wt1", "e233",
    ):
        assert col in df.columns
    assert len(df) >= 65
    assert np.all(np.isfinite(df["synth_algo_l"])) and np.all(np.isfinite(df["algo_l_z96"]))
    assert np.all(np.isfinite(df["vwz48"]))

    # Verify causal Z-score isolation against future crash spike
    k1_fut = k1_df.copy()
    cut_ts = int(k1_df["bar_1m"].iloc[50 * 60])
    k1_fut.loc[k1_fut["bar_1m"] >= cut_ts, ["low", "volume"]] *= [0.4, 30.0]
    k1_fut.to_parquet(fp_dir / "TESTSYM1USDT_klines_1m.parquet", index=False)
    df_fut = pd.read_parquet(orderflow_liq_db.build_asset_tf_table("TESTSYM1", "h1"))
    assert np.allclose(df["algo_l_z96"].iloc[:50], df_fut["algo_l_z96"].iloc[:50], rtol=1e-9, atol=1e-9)
