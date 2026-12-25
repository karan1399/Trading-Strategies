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


def test_oi_normalized_universal_bundle_scale_invariance_and_m30():
    from liquidation_terminal.engine import synth_liq_orderflow as synth_of

    assert synth_of.UNIVERSAL_ORDERFLOW_MODEL_PATH.exists(), "Universal OI-normalized bundle missing"
    bundle = synth_of.load_orderflow_bundle_for_symbol("UNSEEN_ALTCOIN")
    assert bundle.get("oi_normalized") is True
    assert bundle.get("symbol") == "UNIVERSAL_OI_BINANCE"

    n = 48
    ts0 = 1_750_000_000
    ts = [ts0 + i * 1800 for i in range(n)]
    rng = np.random.default_rng(77)
    close = 10.0 + np.cumsum(rng.normal(0.0, 0.08, n))
    close[20:23] -= 0.75
    close[36:39] += 0.85

    def _make_df(oi_val: float, vol_usd: float) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "ts": ts,
                "o": np.roll(close, 1),
                "h": close * 1.015,
                "l": close * 0.980,
                "c": close,
                "v": np.full(n, vol_usd) / close,
                "qvol": np.full(n, vol_usd),
                "taker_buy_qvol": np.full(n, vol_usd * 0.55),
                "fr_o": np.full(n, 0.0001),
                "oi_c": np.full(n, oi_val),
                "ls_c": np.full(n, 1.35),
            }
        )

    small_df = _make_df(oi_val=1.5e7, vol_usd=2.5e6)
    big_df = _make_df(oi_val=3.0e9, vol_usd=5.0e8)

    pred_small = synth_of.predict_orderflow_liquidations(small_df, tf_name="m30", bundle=bundle, prefer_multi_venue=False)
    pred_big = synth_of.predict_orderflow_liquidations(big_df, tf_name="m30", bundle=bundle, prefer_multi_venue=False)

    assert np.all(np.isfinite(pred_small["algo_l"])) and np.all(np.isfinite(pred_small["algo_s"]))
    assert float((pred_small["algo_l"] > 0).mean()) >= 0.70
    assert float((pred_small["algo_s"] > 0).mean()) >= 0.70
    # Scales cleanly with OI rather than collapsing on low-OI alts
    assert float(np.median(pred_big["algo_l"])) > float(np.median(pred_small["algo_l"])) * 10.0

    # Strict zero-lookahead guarantee on m30 universal inference
    fut_df = small_df.copy()
    fut_df.loc[32:, ["l", "h", "c", "oi_c"]] *= [0.6, 1.5, 0.7, 4.0]
    pred_fut = synth_of.predict_orderflow_liquidations(fut_df, tf_name="m30", bundle=bundle, prefer_multi_venue=False)
    assert np.allclose(pred_small["algo_l"][:30], pred_fut["algo_l"][:30], rtol=1e-12, atol=1e-12)
    assert np.allclose(pred_small["algo_s"][:30], pred_fut["algo_s"][:30], rtol=1e-12, atol=1e-12)


def test_binance_synth_liq_live_mocked_pipeline(monkeypatch):
    from liquidation_terminal.engine import binance_synth_liq as bsl

    n30 = 260
    ts0 = 1_750_000_000 - n30 * 1800
    ts30 = np.array([ts0 + i * 1800 for i in range(n30)], dtype=np.int64)
    c30 = np.linspace(100.0, 92.0, n30) + np.sin(np.arange(n30) * 0.25) * 0.4
    c30[-6:] -= np.array([0.8, 1.9, 2.4, 0.5, 0.2, 0.1])
    df30 = pd.DataFrame(
        {
            "ts": ts30,
            "o": np.concatenate([[c30[0]], c30[:-1]]),
            "h": c30 + 0.65,
            "l": c30 - 0.75,
            "c": c30,
            "vol": np.full(n30, 12000.0),
            "qvol": np.full(n30, 1.2e6),
            "trades_cnt": np.full(n30, 800),
            "tbv": np.full(n30, 5200.0),
            "tbv_qvol": np.full(n30, 5.2e5),
        }
    )
    n4h = 260
    ts4h = np.array([ts30[-1] - (n4h - 1 - i) * 14400 for i in range(n4h)], dtype=np.int64)
    c4h = np.linspace(112.0, 94.0, n4h)
    df4h = pd.DataFrame(
        {
            "ts": ts4h,
            "o": np.concatenate([[c4h[0]], c4h[:-1]]),
            "h": c4h + 1.0,
            "l": c4h - 1.0,
            "c": c4h,
            "vol": np.full(n4h, 80000.0),
            "qvol": np.full(n4h, 8.0e6),
            "trades_cnt": np.full(n4h, 3000),
            "tbv": np.full(n4h, 38000.0),
            "tbv_qvol": np.full(n4h, 3.8e6),
        }
    )

    def _fake_klines(sym: str, interval: str = "30m", limit: int = 1000, end_ms: int | None = None):
        if interval == "4h":
            return df4h.copy()
        if interval == "30m":
            return df30.copy()
        if interval == "1m":
            m_ts = np.arange(int(ts30[0]), int(ts30[-1]) + 1800, 60, dtype=np.int64)
            mc = np.interp(m_ts, ts30, c30)
            return pd.DataFrame(
                {
                    "ts": m_ts,
                    "o": mc,
                    "h": mc + 0.35,
                    "l": mc - 0.40,
                    "c": mc,
                    "vol": np.full(len(m_ts), 400.0),
                    "qvol": np.full(len(m_ts), 4.0e4),
                    "trades_cnt": np.full(len(m_ts), 40),
                    "tbv": np.full(len(m_ts), 190.0),
                    "tbv_qvol": np.full(len(m_ts), 1.9e4),
                }
            )
        return pd.DataFrame()

    m_ts = np.arange(int(ts30[0]), int(ts30[-1]) + 1800, 300, dtype=np.int64)
    oi_df = pd.DataFrame(
        {
            "ts": m_ts,
            "oi_coin": np.full(len(m_ts), 8.5e5),
            "oi_usd": np.full(len(m_ts), 8.5e7),
        }
    )
    ls_df = pd.DataFrame({"ts": m_ts, "global_ls": np.full(len(m_ts), 1.65)})
    fr_df = pd.DataFrame({"fts": ts30[::16], "fr_o": np.full(len(ts30[::16]), 0.0001)})

    monkeypatch.setattr(bsl, "fetch_binance_klines", _fake_klines)
    monkeypatch.setattr(bsl, "fetch_binance_oi_and_ls", lambda sym, period="15m", limit=500: (oi_df.copy(), ls_df.copy()))
    monkeypatch.setattr(bsl, "fetch_binance_funding", lambda sym, limit=200: fr_df.copy())

    res = bsl.scan_binance_z2_signals("UNSEEN", tf="30m", lookback_days=6, live=True)
    assert res["ok"] is True
    assert res["bars"] == n30
    assert res["nz_l_pct"] >= 70.0 and res["nz_s_pct"] >= 70.0
    assert res["allowedSide"] in ("long", "short", None)


def test_sub_dollar_causal_leverage_pool_zero_lookahead_and_shuffled_1m():
    from liquidation_terminal.engine import synth_liq_orderflow as synth_of

    # ID 01: Sub-$1 prefix fixture where appending future crash/moon prices MUST keep earlier sweeps bit-identical
    n_pre = 45
    ts0 = 1_750_000_000
    ts_all = np.array([ts0 + i * 1800 for i in range(n_pre + 15)], dtype=np.int64)
    rng = np.random.default_rng(123)
    c_all = 0.85 * np.cumprod(1.0 + rng.normal(0.0, 0.015, n_pre + 15))
    h_all = c_all * 1.015
    l_all = c_all * 0.985
    o_all = np.roll(c_all, 1)
    o_all[0] = 0.85
    # Future segment crashes below 0.02 and then rallies above 4.0 to stress bin-grid bounds
    l_all[n_pre:] = np.linspace(0.015, 0.008, 15)
    c_all[n_pre:] = np.linspace(0.02, 5.2, 15)
    h_all[n_pre:] = np.maximum(h_all[n_pre:], c_all[n_pre:] * 1.1)

    qv = np.full(n_pre + 15, 3.0e6)
    oi = np.full(n_pre + 15, 5.0e7)
    sl_pre, ss_pre = synth_of.build_causal_leverage_pool(o_all[:n_pre], h_all[:n_pre], l_all[:n_pre], c_all[:n_pre], qv[:n_pre], oi[:n_pre])
    sl_full, ss_full = synth_of.build_causal_leverage_pool(o_all, h_all, l_all, c_all, qv, oi)
    assert np.allclose(sl_pre, sl_full[:n_pre], rtol=0.0, atol=0.0)
    assert np.allclose(ss_pre, ss_full[:n_pre], rtol=0.0, atol=0.0)

    # ID 13: Shuffled/duplicated 1m inputs produce exact identical MDD/MRU & features as sorted unique 1m inputs
    m_ts = np.arange(ts0, ts0 + n_pre * 1800, 60, dtype=np.int64)
    mc = 0.85 + np.sin(np.arange(len(m_ts)) * 0.1) * 0.03
    k1_sorted = pd.DataFrame({
        "bar_1m": m_ts,
        "open": mc,
        "high": mc + 0.01,
        "low": mc - 0.01,
        "close": mc,
        "volume": np.full(len(m_ts), 1000.0),
        "taker_buy_vol": np.full(len(m_ts), 520.0),
        "count": np.full(len(m_ts), 50),
    })
    k1_shuf = k1_sorted.sample(frac=1.0, random_state=99).reset_index(drop=True)
    bars = pd.DataFrame({"ts": ts_all[:n_pre], "o": o_all[:n_pre], "h": h_all[:n_pre], "l": l_all[:n_pre], "c": c_all[:n_pre], "qvol": qv[:n_pre], "oi_c": oi[:n_pre]})
    f_sorted = synth_of.compute_orderflow_liq_features(bars, 1800, k1_df=k1_sorted, oi_normalized=True)
    f_shuf = synth_of.compute_orderflow_liq_features(bars, 1800, k1_df=k1_shuf, oi_normalized=True)
    assert np.allclose(f_sorted["X_ml_l"], f_shuf["X_ml_l"], rtol=1e-12, atol=1e-12)
    assert np.allclose(f_sorted["X_ml_s"], f_shuf["X_ml_s"], rtol=1e-12, atol=1e-12)


def test_predict_orderflow_multires_zero_lookahead_gap_stitch_and_tail_isolation():
    import numpy as np
    import pandas as pd
    from liquidation_terminal.engine.synth_liq_orderflow import (
        load_orderflow_bundle_for_symbol,
        predict_orderflow_liquidations,
        predict_orderflow_liquidations_multires,
    )

    bundle = load_orderflow_bundle_for_symbol("BTC", prefer_oi_normalized_for_binance_only=False)
    assert bundle is not None

    n_coarse = 48
    base_ts = 1796000400  # divisible by 1800 and 3600
    rng = np.random.default_rng(7)
    k1_rows = []
    sub5_rows = []
    m5_rows = []
    coarse_rows = []

    px = 50_000.0
    for bi in range(n_coarse):
        t0 = base_ts + bi * 1800
        bar_m1 = []
        for mi in range(30):
            ts_m1 = t0 + mi * 60
            drift = -8.0 if (bi == 44 and mi in (12, 13, 14)) else float(rng.normal(0.0, 4.0))
            o = px
            c = max(1000.0, o + drift)
            h = max(o, c) + (180.0 if bi == 44 and mi in (12, 13, 14) else 5.0)
            l = min(o, c) - (420.0 if bi == 44 and mi in (12, 13, 14) else 5.0)
            vol = 420.0 if bi == 44 and mi in (12, 13, 14) else 12.0 + float(rng.uniform(0, 6))
            tbv = vol * (0.18 if bi == 44 and mi in (12, 13, 14) else 0.52)
            px = c
            row1 = {
                "bar_1m": ts_m1, "open": o, "high": h, "low": l, "close": c,
                "volume": vol, "taker_buy_vol": tbv, "count": 500 if bi == 44 else 60,
            }
            bar_m1.append(row1)
            # 1m stops cleanly at bar 43 so bars 44..47 rely on 5m REST stitching
            if bi <= 43:
                k1_rows.append(row1)

        # Build 5m metrics (every 300s) and overlapping/gap 5m subbars for bars 42..47 (forming bar 47 incomplete)
        for j5 in range(6):
            sl = bar_m1[j5 * 5 : (j5 + 1) * 5]
            t5 = t0 + j5 * 300
            m5_rows.append({"ts": t5, "oi_coin": 95_000.0 + bi * 10.0, "oi_usd": (95_000.0 + bi * 10.0) * sl[-1]["close"]})
            if (bi in (42, 43, 44, 45, 46)) or (bi == 47 and j5 < 2):
                sub5_rows.append({
                    "ts": t5,
                    "o": sl[0]["open"],
                    "h": max(x["high"] for x in sl),
                    "l": min(x["low"] for x in sl),
                    "c": sl[-1]["close"],
                    "vol": sum(x["volume"] for x in sl),
                    "qvol": sum(x["volume"] * x["close"] for x in sl),
                    "tbv_qvol": sum(x["taker_buy_vol"] * x["close"] for x in sl),
                })

        coarse_rows.append({
            "ts": t0,
            "o": bar_m1[0]["open"],
            "h": max(x["high"] for x in bar_m1),
            "l": min(x["low"] for x in bar_m1),
            "c": bar_m1[-1]["close"],
            "vol": sum(x["volume"] for x in bar_m1),
            "qvol": sum(x["volume"] * x["close"] for x in bar_m1),
            "tbv_qvol": sum(x["taker_buy_vol"] * x["close"] for x in bar_m1),
            "oi_c": 95_000.0 * bar_m1[-1]["close"],
        })

    coarse_df = pd.DataFrame(coarse_rows)
    k1_df = pd.DataFrame(k1_rows)
    sub5_df = pd.DataFrame(sub5_rows)
    m5_df = pd.DataFrame(m5_rows)

    out_direct = predict_orderflow_liquidations(
        coarse_df, tf_name="m30", k1_df=k1_df, metrics_5m_df=m5_df, bundle=bundle, prefer_multi_venue=False,
    )
    out_base = predict_orderflow_liquidations_multires(
        coarse_df, tf_name="m30", k1_df=k1_df, subbars_5m_df=sub5_df, metrics_5m_df=m5_df, bundle=bundle, prefer_multi_venue=False,
    )
    out_no5 = predict_orderflow_liquidations_multires(
        coarse_df, tf_name="m30", k1_df=k1_df, subbars_5m_df=None, metrics_5m_df=m5_df, bundle=bundle, prefer_multi_venue=False,
    )

    # 1. Incomplete forming tail bar (bar 47: only 2/6 5m subbars) must match direct coarse output identically
    assert abs(float(out_base["algo_l"][-1]) - float(out_direct["algo_l"][-1])) <= 1e-9
    assert abs(float(out_base["algo_s"][-1]) - float(out_direct["algo_s"][-1])) <= 1e-9

    # 2. Where 1m is complete (bars 0..43, incl overlapping 42..43), 1m wins cleanly over 5m REST
    assert np.allclose(out_base["algo_l"][:44], out_no5["algo_l"][:44], rtol=1e-9, atol=1e-9)
    assert np.allclose(out_base["algo_s"][:44], out_no5["algo_s"][:44], rtol=1e-9, atol=1e-9)
    # Completed 5m gap wick bar 44 must diverge from coarse-only fallback because intrabar 5m structure is resolved
    assert abs(float(out_base["algo_l"][44]) - float(out_direct["algo_l"][44])) > 1e-3

    # 3. Strict zero-lookahead: extreme shock on bars >= 40 cannot alter any prediction on bars < 40
    t_cut = int(coarse_rows[40]["ts"])
    coarse_fut = coarse_df.copy()
    mask_cf = coarse_fut["ts"] >= t_cut
    coarse_fut.loc[mask_cf, "l"] *= 0.72
    coarse_fut.loc[mask_cf, "qvol"] *= 25.0
    k1_fut = k1_df.copy()
    mask_k1 = k1_fut["bar_1m"] >= t_cut
    k1_fut.loc[mask_k1, "low"] *= 0.72
    k1_fut.loc[mask_k1, "volume"] *= 25.0
    sub5_fut = sub5_df.copy()
    mask_s5 = sub5_fut["ts"] >= t_cut
    sub5_fut.loc[mask_s5, "l"] *= 0.72
    sub5_fut.loc[mask_s5, "qvol"] *= 25.0
    m5_fut = m5_df.copy()
    mask_m5 = m5_fut["ts"] > t_cut
    m5_fut.loc[mask_m5, "oi_usd"] *= 3.0

    out_fut = predict_orderflow_liquidations_multires(
        coarse_fut, tf_name="m30", k1_df=k1_fut, subbars_5m_df=sub5_fut, metrics_5m_df=m5_fut, bundle=bundle, prefer_multi_venue=False,
    )
    assert np.allclose(out_base["algo_l"][:40], out_fut["algo_l"][:40], rtol=1e-9, atol=1e-9)
    assert np.allclose(out_base["algo_s"][:40], out_fut["algo_s"][:40], rtol=1e-9, atol=1e-9)
    assert np.allclose(out_base["eq_l"][:40], out_fut["eq_l"][:40], rtol=1e-9, atol=1e-9)


def test_sub_preds_cache_and_xau_binance_oi_routing():
    import numpy as np
    import pandas as pd
    from liquidation_terminal.engine.synth_liq_orderflow import (
        load_orderflow_bundle_for_symbol,
        predict_orderflow_liquidations_multires,
    )

    b_xau_default = load_orderflow_bundle_for_symbol("XAU", prefer_oi_normalized_for_binance_only=False)
    b_xau_bin = load_orderflow_bundle_for_symbol("XAU", prefer_oi_normalized_for_binance_only=True)
    b_eth_bin = load_orderflow_bundle_for_symbol("ETH", prefer_oi_normalized_for_binance_only=True)
    assert b_xau_default is not None and b_xau_default.get("symbol") == "XAU"
    assert "h1" in b_xau_default.get("tf_mv_models", {})
    assert b_xau_bin is not None and bool(b_xau_bin.get("oi_normalized")) is True
    assert "m30" in b_xau_bin.get("tf_models", {})
    assert b_eth_bin is not None and b_eth_bin.get("symbol") == "ETH"

    # Build 20h of clean 1m data -> verify m30 caches m5+m15, h1 caches m15-only, and cache reuse gives identical results
    base_ts = 1796000400
    n_1m = 20 * 60
    ts1 = base_ts + np.arange(n_1m, dtype=np.int64) * 60
    closes = 2500.0 + np.cumsum(np.sin(np.arange(n_1m) * 0.07) * 0.5)
    k1_df = pd.DataFrame({
        "bar_1m": ts1,
        "open": closes - 0.2,
        "high": closes + 0.8,
        "low": closes - 0.9,
        "close": closes,
        "volume": np.full(n_1m, 40.0),
        "taker_buy_vol": np.full(n_1m, 20.0),
        "count": np.full(n_1m, 30),
    })

    def _agg_coarse(span: int) -> pd.DataFrame:
        g = k1_df.assign(ts=(k1_df["bar_1m"] // span) * span, qv=k1_df["volume"] * k1_df["close"], tq=k1_df["taker_buy_vol"] * k1_df["close"])
        return g.groupby("ts", as_index=False).agg(
            o=("open", "first"), h=("high", "max"), l=("low", "min"), c=("close", "last"),
            vol=("volume", "sum"), qvol=("qv", "sum"), tbv_qvol=("tq", "sum"),
        ).assign(oi_c=lambda d: d["c"] * 100_000.0)

    df30 = _agg_coarse(1800)
    cache30: dict = {}
    out_first = predict_orderflow_liquidations_multires(df30, tf_name="m30", k1_df=k1_df, bundle=b_eth_bin, prefer_multi_venue=False, sub_preds_cache=cache30)
    assert set(cache30.keys()) == {"m5", "m15"}
    # Deliberately omit k1_df in cache hit? No, pass k1_df so has_sub=True triggers cache lookup path cleanly
    out_cached = predict_orderflow_liquidations_multires(df30, tf_name="m30", k1_df=k1_df, bundle=b_eth_bin, prefer_multi_venue=False, sub_preds_cache=cache30)
    assert np.allclose(out_first["algo_l"], out_cached["algo_l"], rtol=1e-12, atol=1e-12)
    assert np.allclose(out_first["algo_s"], out_cached["algo_s"], rtol=1e-12, atol=1e-12)

    df1h = _agg_coarse(3600)
    cache1h: dict = {}
    predict_orderflow_liquidations_multires(df1h, tf_name="h1", k1_df=k1_df, bundle=b_eth_bin, prefer_multi_venue=False, sub_preds_cache=cache1h)
    assert set(cache1h.keys()) == {"m15"}


def test_score_z2_batch_exact_parity_edge_cases():
    import numpy as np
    from liquidation_terminal.engine.z2_scores import score_z2_bar, score_z2_batch

    rng = np.random.default_rng(123)
    base_ts = 1796000400
    rows = []
    for i in range(340):
        rows.append({
            "time": base_ts + i * 1800,
            "qvol": 0.0 if i == 150 else float(2_000_000.0 + rng.uniform(0, 1_500_000.0)),
            "isClosed": False if i == 339 else True,
            "synthLongLiqUsd": None if i == 210 else float(max(0.0, rng.lognormal(8.2, 1.4))),
            "synthShortLiqUsd": -5.0 if i == 215 else float(max(0.0, rng.lognormal(8.0, 1.4))),
            "liqSource": "synth_mv" if i == 120 else ("legend" if i < 20 else "synth_of"),
        })

    for af in (False, True):
        ref = [score_z2_bar(rows, i, allow_forming=af) for i in range(len(rows))]
        batch = score_z2_batch(rows, allow_forming=af)
        assert len(batch) == len(ref)
        for i in range(len(rows)):
            for side in ("long", "short"):
                assert (ref[i][side] is None) == (batch[i][side] is None)
                if ref[i][side] is not None:
                    assert abs(ref[i][side]["z"] - batch[i][side]["z"]) < 1e-12
                    assert abs(ref[i][side]["modZ"] - batch[i][side]["modZ"]) < 1e-12
                    assert ref[i][side]["eligible"] == batch[i][side]["eligible"]
                    assert abs(ref[i][side]["minNotionalUsd"] - batch[i][side]["minNotionalUsd"]) < 1e-9

    # Also verify unsorted fallback produces exact parity
    unsorted_rows = list(rows)
    unsorted_rows[100], unsorted_rows[105] = unsorted_rows[105], unsorted_rows[100]
    ref_u = [score_z2_bar(unsorted_rows, i) for i in range(len(unsorted_rows))]
    batch_u = score_z2_batch(unsorted_rows)
    assert batch_u == ref_u

    # Verify HYBRID_S13_M20 short gate in scan_candles_z2_state (SimpleZ > 1.3 & ModZ_LogPM > 2.0)
    from liquidation_terminal.engine import liq_z2_tracker as z2_mod
    from liquidation_terminal.tests.test_macro_narrative import _candles_z2_fixture
    c_blk = _candles_z2_fixture(side="short", px=100.0)
    t0_4h = c_blk[0]["time"] - 240 * 14400
    tr = [{"time": t0_4h + k * 14400, "close": 118.0 - 0.06 * k} for k in range(260)]
    c_blk[96]["strategyZ"] = {
        "version": z2_mod.Z2_SCORE_VERSION,
        "short": {"z": 2.1, "modZ": 1.8, "eligible": True, "minNotionalUsd": 5000.0},
        "long": {"z": 0.0, "modZ": 0.0, "eligible": False, "minNotionalUsd": 5000.0},
    }
    assert z2_mod.scan_candles_z2_state("BTC", c_blk, tr, c_blk[-1]["time"] + 1800, narrative_bias="SHORT", allow_sqz=False)["signals"] == []
    c_blk[96]["strategyZ"]["short"]["modZ"] = 2.6
    ok_res = z2_mod.scan_candles_z2_state("BTC", c_blk, tr, c_blk[-1]["time"] + 1800, narrative_bias="SHORT", allow_sqz=False)["signals"]
    assert len(ok_res) == 1 and ok_res[0]["modZScore"] == 2.6

    # Verify Z2_CONFIRM_MIN_VOL_Z = 0.5 blocks low-volume BOS confirmation bar
    assert z2_mod.Z2_CONFIRM_MIN_VOL_Z == 0.5
    c_blk[97]["qvol"] = 10_000_000.0
    assert z2_mod.scan_candles_z2_state("BTC", c_blk, tr, c_blk[-1]["time"] + 1800, narrative_bias="SHORT", allow_sqz=False)["signals"] == []


def test_orderflow_liq_db_m30_pairing_and_z288_schema(tmp_path, monkeypatch):
    import duckdb
    import numpy as np
    import pandas as pd
    import liquidation_terminal.engine.orderflow_liq_db as db_mod
    from liquidation_terminal.engine.z2_scores import Z2_SCORE_VERSION

    fp_dir = tmp_path / "binance_fp"
    k1_dir = fp_dir / "raw" / "klines" / "1M"
    live_dir = tmp_path / "live_cache"
    db_dir = tmp_path / "db"
    repo_dir = tmp_path / "repo"
    leg_dir = repo_dir / "data" / "cg-liq" / "legend_tst"
    k1_dir.mkdir(parents=True)
    live_dir.mkdir(parents=True)
    db_dir.mkdir(parents=True)
    leg_dir.mkdir(parents=True)

    # 310 bars of 30m (= 9300 1m bars) ending cleanly in the closed past
    n_m30 = 310
    base_ts = 1794988800  # 124652 * 14400: divisible by 14400, 1800, and 900
    n_1m = n_m30 * 30
    ts1 = base_ts + np.arange(n_1m, dtype=np.int64) * 60
    rng = np.random.default_rng(19)
    closes = 100.0 + np.cumsum(rng.normal(0.0, 0.08, n_1m))
    k1_df = pd.DataFrame({
        "bar_1m": ts1,
        "open": closes - 0.03,
        "high": closes + 0.12,
        "low": closes - 0.12,
        "close": closes,
        "volume": np.full(n_1m, 800.0),
        "taker_buy_vol": np.full(n_1m, 390.0),
        "count": np.full(n_1m, 40),
    })
    # Add periodic liquidation-triggering wicks so synth outputs populate z288 cleanly
    k1_df.loc[k1_df.index % 30 == 15, "low"] -= 1.8
    k1_df.loc[k1_df.index % 30 == 15, "high"] += 1.6
    k1_df.loc[k1_df.index % 30 == 15, "volume"] = 6000.0
    k1_df.to_parquet(k1_dir / "TSTUSDT.parquet", index=False)

    m5_dir = fp_dir / "raw" / "metrics_5m" / "full"
    m5_dir.mkdir(parents=True)
    ts5 = base_ts + np.arange(0, n_1m, 5, dtype=np.int64) * 60
    c5 = closes[::5]
    pd.DataFrame({
        "ts": ts5,
        "oi_coin": np.full(len(ts5), 50_000.0),
        "oi_usd": c5 * 50_000.0,
        "top_ls": np.full(len(ts5), 1.15),
        "global_ls": np.full(len(ts5), 1.08),
        "taker_ls": np.full(len(ts5), 0.98),
    }).to_parquet(m5_dir / "TSTUSDT_metrics_5m_full.parquet", index=False)

    # Synthetic CoinGlass 15m table covering bars 250..308 (complete 2x15m pairs) + 1 orphan 15m slot at bar 309
    leg_rows = []
    for bi in range(250, 309):
        t30 = base_ts + bi * 1800
        leg_rows.append({"ts": t30, "long_liq_usd": 1000.0 + bi, "short_liq_usd": 2000.0 + bi})
        leg_rows.append({"ts": t30 + 900, "long_liq_usd": 1500.0 + bi, "short_liq_usd": 2500.0 + bi})
    # Orphan unpaired 15m bar for bar 309
    t_orphan = base_ts + 309 * 1800
    leg_rows.append({"ts": t_orphan, "long_liq_usd": 9999.0, "short_liq_usd": 9999.0})
    pd.DataFrame(leg_rows).to_parquet(leg_dir / "TST_legend_m15.parquet", index=False)

    duck_file = tmp_path / "orderflow_tst.duckdb"
    monkeypatch.setattr(db_mod, "BINANCE_FP_DIR", fp_dir)
    monkeypatch.setattr(db_mod, "LIVE_CACHE_DIR", live_dir)
    monkeypatch.setattr(db_mod, "DB_DIR", db_dir)
    monkeypatch.setattr(db_mod, "DUCKDB_PATH", duck_file)
    monkeypatch.setattr(db_mod, "REPO_ROOT", repo_dir)

    out_paths = db_mod.maintain_orderflow_liq_db(["TST"], tfs=["h4", "m30"], workers=1)
    assert len(out_paths) == 2
    m30_df = pd.read_parquet(db_dir / "TST_m30.parquet").sort_values("ts").reset_index(drop=True)
    assert len(m30_df) == n_m30

    # Paired 2x15m CoinGlass sum verification vs orphan bar rejection
    check_row = m30_df[m30_df["ts"] == base_ts + 280 * 1800].iloc[0]
    assert abs(float(check_row["real_long_liq_usd"]) - (1000.0 + 280 + 1500.0 + 280)) < 1e-6
    assert abs(float(check_row["real_short_liq_usd"]) - (2000.0 + 280 + 2500.0 + 280)) < 1e-6
    orphan_row = m30_df[m30_df["ts"] == t_orphan].iloc[0]
    assert pd.isna(orphan_row["real_long_liq_usd"])
    assert pd.isna(orphan_row["real_short_liq_usd"])

    # Schema & Z288 checks
    expected_cols = {"algo_l_z288", "algo_s_z288", "algo_l_z288_eligible", "algo_s_z288_eligible", "eq_l_z288", "eq_s_z288", "z288_version", "htf_h4_dir"}
    assert expected_cols.issubset(set(m30_df.columns))
    assert (m30_df["z288_version"] == Z2_SCORE_VERSION).all()
    assert int(m30_df["algo_l_z288"].notna().sum()) >= 5

    con = duckdb.connect(str(duck_file), read_only=True)
    cnt = con.execute("SELECT COUNT(*) FROM orderflow_liq_bars WHERE symbol = 'TST' AND tf = 'm30'").fetchone()[0]
    con.close()
    assert cnt == n_m30
