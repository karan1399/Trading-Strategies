"""Unified Multi-Asset, Multi-Timeframe Orderflow + Liquidation Database (`data/orderflow_liq.duckdb`).

Maintains queryable bar-level tables across (`BTC, ETH, SOL, XRP, XAU, ...`) and (`m5, m15, h1, h4, d1`)
combining:
  - Binance 1m OHLCV, Taker Delta, CLV, Intra-Bar Sequential Drawdown/Run-up
  - Binance `agg_footprint` ladder imbalance & max single-row delta clusters
  - 5m Open Interest, directional OI flushes, L/S crowding & 8h Funding priors
  - CoinGlass Legend real aggregated liquidations (`real_long_liq_usd`, `real_short_liq_usd`)
    + Multi-Venue (`Bybit + OKX + Gate`) OI & wick telemetry where pulled
  - Real WebSocket tape aggregations (`data/cg-liq/<SYM>.jsonl`)
  - Continuous causal synthesized liquidations (`synth_eq_l/s`, `synth_algo_l/s`, `legacy_l/s`)
    and causal rolling percentile ranks (`*_rk`) + HTF `4H`/`1D` EMA233 regime context.
"""
from __future__ import annotations

import argparse
import os
import time
from tempfile import NamedTemporaryFile
import json
import sys
from pathlib import Path
from typing import Any, Sequence

import duckdb
import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from liquidation_terminal.engine.synth_liq_orderflow import (  # noqa: E402
    TF_SECONDS,
    load_orderflow_bundle_for_symbol,
    predict_orderflow_liquidations,
    predict_orderflow_liquidations_multires,
)
from liquidation_terminal.engine.synth_liq_wt import (  # noqa: E402
    compute_wavetrend_lazybear,
    load_synth_liq_bundle,
    predict_tf_direct_liquidations,
)
from liquidation_terminal.engine.indicators import ema_arr, rsi_wilder_arr  # noqa: E402

BINANCE_FP_DIR = REPO_ROOT / "historical_data" / "binance_footprint"
LIVE_CACHE_DIR = REPO_ROOT / "engine" / "data" / "live_cache"
DB_DIR = REPO_ROOT / "data" / "orderflow_liq_db"
DUCKDB_PATH = REPO_ROOT / "data" / "orderflow_liq.duckdb"

# Balanced history retention per TF (keeps multi-year 1H/4H/D1 + full recent M5/M15 cleanly)
DEFAULT_LOOKBACK_DAYS: dict[str, int] = {
    "m5": 90,
    "m15": 400,
    "m30": 400,
    "h1": 1800,
    "h4": 2200,
    "d1": 2200,
}


def _causal_log_zscore(s: pd.Series, window: int = 96, min_periods: int = 20) -> pd.Series:
    """Strictly causal rolling Z-score on log1p(non-negative USD), floor-guarded on std."""
    lv = np.log1p(np.maximum(0.0, s.astype(np.float64)))
    prior = lv.shift().rolling(window, min_periods=min_periods)
    mu = prior.mean()
    sd = prior.std(ddof=0).clip(lower=0.20)
    return (lv - mu) / sd


def _load_k1_all(con: duckdb.DuckDBPyConnection, sym_pair: str, min_ts: int) -> pd.DataFrame:
    from historical_data.paths import klines_path

    paths = [
        p for p in (
            klines_path(sym_pair, "1M", base_dir=BINANCE_FP_DIR),
            LIVE_CACHE_DIR / f"{sym_pair}_1m_live.parquet",
        ) if p.exists()
    ]
    if not paths:
        return pd.DataFrame()
    # Archive wins over a transient live revision for the same finalized minute.
    return con.execute(
        """
        SELECT bar_1m, open, high, low, close, volume, taker_buy_vol, count
        FROM read_parquet(?, union_by_name=true, filename=true)
        WHERE bar_1m >= ? AND bar_1m + 60 <= ?
        QUALIFY row_number() OVER (
            PARTITION BY bar_1m
            ORDER BY filename LIKE '%_1m_live.parquet', filename,
                     count DESC NULLS LAST, open, high, low, close, volume, taker_buy_vol
        ) = 1
        ORDER BY bar_1m
        """,
        [[str(p) for p in paths], min_ts, int(time.time())],
    ).fetchdf()


def _load_tape_agg(sym: str, tf_sec: int) -> pd.DataFrame:
    p = REPO_ROOT / "data" / "cg-liq" / f"{sym.upper()}.jsonl"
    if not p.exists():
        return pd.DataFrame(columns=["ts", "tape_long_liq_usd", "tape_short_liq_usd"])
    recs = []
    seen_events = set()
    for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        t_v = r.get("t")
        usd_v = r.get("usd")
        if t_v is None or usd_v is None:
            continue
        try:
            stamp = int(t_v)
            usd_f = float(usd_v)
        except (ValueError, TypeError, OverflowError):
            continue
        if stamp >= 10**12:
            stamp //= 1000
        if not 10**9 <= stamp <= int(time.time()) or not np.isfinite(usd_f) or usd_f < 0:
            continue
        event_id = r.get("event_id", r.get("id"))
        if event_id is not None:
            event_key = (str(r.get("venue", r.get("exchange", ""))), str(event_id))
            if event_key in seen_events:
                continue
            seen_events.add(event_key)
        ts_b = (stamp // tf_sec) * tf_sec
        side_s = str(r.get("side") or "").lower()
        if not ("long" in side_s or "short" in side_s or side_s in ("sell", "buy")):
            continue
        recs.append((ts_b, usd_f if "long" in side_s or side_s == "sell" else 0.0, usd_f if "short" in side_s or side_s == "buy" else 0.0))
    if not recs:
        return pd.DataFrame(columns=["ts", "tape_long_liq_usd", "tape_short_liq_usd"])
    tdf = pd.DataFrame(recs, columns=["ts", "tl", "ts_s"])
    return tdf.groupby("ts", as_index=False).agg(tape_long_liq_usd=("tl", "sum"), tape_short_liq_usd=("ts_s", "sum"))


def build_asset_tf_table(
    symbol: str,
    tf_name: str,
    con: duckdb.DuckDBPyConnection | None = None,
    k1_cache: pd.DataFrame | None = None,
    legacy_bundle: dict[str, Any] | None = None,
) -> Path | None:
    """Build or refresh `<SYM>_<tf>.parquet` joining multi-TF orderflow + real & synthesized liquidations."""
    sym = symbol.upper().replace("USDT", "").strip()
    sym_pair = f"{sym}USDT"
    tf_k = tf_name.lower().strip()
    if tf_k not in TF_SECONDS:
        raise ValueError(f"Unsupported tf={tf_name}")
    tf_sec = TF_SECONDS[tf_k]
    if con is None:
        with duckdb.connect() as conn:
            return build_asset_tf_table(sym, tf_k, conn, k1_cache, legacy_bundle)

    from historical_data.paths import klines_path
    inputs = [
        path for path in (klines_path(sym_pair, "1M", base_dir=BINANCE_FP_DIR),
                          LIVE_CACHE_DIR / f"{sym_pair}_1m_live.parquet")
        if path.exists()
    ]
    if not inputs:
        return None
    max_ts = con.execute("SELECT MAX(bar_1m) FROM read_parquet(?, union_by_name=true)", [[str(p) for p in inputs]]).fetchone()[0]
    if max_ts is None:
        return None
    min_ts = max(0, int(max_ts) - DEFAULT_LOOKBACK_DAYS[tf_k] * 86400)
    k1_df = k1_cache[k1_cache["bar_1m"] >= min_ts].copy() if k1_cache is not None and len(k1_cache) else _load_k1_all(con, sym_pair, min_ts)
    if len(k1_df) == 0:
        return None

    # 1. Aggregate OHLCV + Taker Orderflow via isolated DuckDB query on local DataFrame
    df = con.execute(
        f"""
        SELECT
            (bar_1m // {tf_sec}) * {tf_sec} AS ts,
            ((bar_1m // {tf_sec}) * {tf_sec}) + {tf_sec} AS close_ts,
            arg_min(open, bar_1m) AS o,
            MAX(high) AS h,
            MIN(low) AS l,
            arg_max(close, bar_1m) AS c,
            SUM(volume) AS vol,
            SUM(taker_buy_vol) AS tbv,
            SUM(volume * close) AS qvol,
            SUM(taker_buy_vol * close) AS tbv_qvol,
            SUM(count)::BIGINT AS trades_cnt,
            COUNT(DISTINCT bar_1m) AS observed_minutes
        FROM k1_df
        GROUP BY 1, 2
        ORDER BY 1
        """
    ).fetchdf()
    if len(df) < 30:
        return None
    df["expected_minutes"] = tf_sec // 60
    df["is_closed"] = (df["close_ts"] <= int(time.time())) & (df["observed_minutes"] == df["expected_minutes"])

    # 2. Optional Footprint Ladder Microstructure
    from historical_data.paths import agg_tail_path, funding_path, metrics_full_path

    fp_df: pd.DataFrame | None = None
    fp_p = agg_tail_path(sym_pair, base_dir=BINANCE_FP_DIR)
    if fp_p.exists():
        fp_df = con.execute(
            f"SELECT bar_1m, buy_usd, sell_usd FROM '{str(fp_p)}' WHERE bar_1m >= {int(min_ts)} ORDER BY bar_1m"
        ).fetchdf()
        if len(fp_df) > 0:
            gfp = con.execute(
                """
                SELECT
                    (bar_1m // ?) * ? AS ts,
                    SUM(buy_usd) AS fp_bUsd,
                    SUM(sell_usd) AS fp_sUsd,
                    MAX(buy_usd) AS fp_maxRowB,
                    MAX(sell_usd) AS fp_maxRowS,
                    SUM(CASE WHEN buy_usd >= 3.0 * GREATEST(sell_usd, 1.0) THEN buy_usd ELSE 0.0 END) AS fp_b_imb_usd,
                    SUM(CASE WHEN sell_usd >= 3.0 * GREATEST(buy_usd, 1.0) THEN sell_usd ELSE 0.0 END) AS fp_s_imb_usd
                FROM fp_df
                GROUP BY 1
                """,
                [tf_sec, tf_sec],
            ).fetchdf()
            df = df.merge(gfp, on="ts", how="left")
    for col in ("fp_bUsd", "fp_sUsd", "fp_maxRowB", "fp_maxRowS", "fp_b_imb_usd", "fp_s_imb_usd"):
        if col not in df.columns:
            df[col] = np.nan

    # 3. 5m Metrics (OI, L/S) & 8h Funding priors (causal backward join on ts - 60 for bar open / close_ts for bar close)
    m5_p = metrics_full_path(sym_pair, base_dir=BINANCE_FP_DIR)
    m5_df = None
    if m5_p.exists():
        m5_df = con.execute(
            f"SELECT ts, oi_coin, oi_usd, top_ls, global_ls, taker_ls FROM '{str(m5_p)}' WHERE ts >= {int(min_ts - 7200)} ORDER BY ts"
        ).fetchdf()
        if len(m5_df) > 0:
            df = pd.merge_asof(
                df.sort_values("close_ts"),
                m5_df.rename(columns={"ts": "mts"}),
                left_on="close_ts", right_on="mts", direction="backward",
                allow_exact_matches=False, tolerance=900,
            ).rename(columns={"mts": "oi_observed_ts"})
            m5_prev = m5_df[["ts", "top_ls", "global_ls"]].dropna().rename(columns={"top_ls": "pre_top_ls", "global_ls": "pre_global_ls"})
            df["ts_pre"] = df["ts"] - 300
            df = pd.merge_asof(df.sort_values("ts_pre"), m5_prev, left_on="ts_pre", right_on="ts", direction="backward", suffixes=("", "_drop")).drop(columns=["ts_drop", "ts_pre"])
    fr_p = funding_path(sym_pair, base_dir=BINANCE_FP_DIR)
    if fr_p.exists():
        fr_df = con.execute(f"SELECT ts AS fts, funding_rate AS fr_o FROM '{str(fr_p)}' ORDER BY ts").fetchdf()
        df = pd.merge_asof(df.sort_values("ts"), fr_df, left_on="ts", right_on="fts", direction="backward").drop(columns=["fts"])
    if "fr_o" not in df.columns:
        df["fr_o"] = 0.0
    if "oi_usd" not in df.columns:
        df["oi_usd"] = np.nan
    if "oi_coin" not in df.columns:
        df["oi_coin"] = np.nan

    # 4. Join CoinGlass Legend Real Liquidations + Multi-Venue OI/Wicks where available (paired 2x15m -> m30)
    leg_p = REPO_ROOT / "data" / "cg-liq" / f"legend_{sym.lower()}" / f"{sym}_legend_{tf_k}.parquet"
    leg_m15_p = REPO_ROOT / "data" / "cg-liq" / f"legend_{sym.lower()}" / f"{sym}_legend_m15.parquet"
    if leg_p.exists():
        ldf = pd.read_parquet(leg_p)
    elif tf_k == "m30" and leg_m15_p.exists():
        raw15 = pd.read_parquet(leg_m15_p).sort_values("ts").drop_duplicates("ts", keep=False)
        raw15 = raw15[raw15["ts"] % 900 == 0].copy()
        raw15["ts30"] = (raw15["ts"] // 1800) * 1800
        agg_spec: dict[str, Any] = {
            "short_liq_usd": ("short_liq_usd", "sum"),
            "long_liq_usd": ("long_liq_usd", "sum"),
            "n_m15": ("ts", "size"),
        }
        for col, fn in (
            ("oi_o", "first"), ("oi_h", "max"), ("oi_l", "min"), ("oi_c", "last"),
            ("bybit_h", "max"), ("bybit_l", "min"), ("bybit_qvol", "sum"),
            ("bybit_oi_o", "first"), ("bybit_oi_h", "max"), ("bybit_oi_l", "min"), ("bybit_oi_c", "last"),
            ("okx_h", "max"), ("okx_l", "min"), ("okx_qvol", "sum"),
            ("okx_oi_o", "first"), ("okx_oi_h", "max"), ("okx_oi_l", "min"), ("okx_oi_c", "last"),
            ("gate_oi_o", "first"), ("gate_oi_h", "max"), ("gate_oi_l", "min"), ("gate_oi_c", "last"),
        ):
            if col in raw15.columns:
                agg_spec[col] = (col, fn)
        ldf = raw15.groupby("ts30", as_index=False).agg(**agg_spec).rename(columns={"ts30": "ts"})
        ldf = ldf[ldf["n_m15"] == 2].drop(columns=["n_m15"])
    else:
        ldf = pd.DataFrame()

    if len(ldf) > 0:
        keep_cols = [c for c in [
            "ts", "short_liq_usd", "long_liq_usd", "oi_o", "oi_h", "oi_l", "oi_c",
            "bybit_h", "bybit_l", "bybit_qvol", "bybit_oi_o", "bybit_oi_h", "bybit_oi_l", "bybit_oi_c",
            "okx_h", "okx_l", "okx_qvol", "okx_oi_o", "okx_oi_h", "okx_oi_l", "okx_oi_c",
            "gate_oi_o", "gate_oi_h", "gate_oi_l", "gate_oi_c",
        ] if c in ldf.columns]
        ldf = ldf[keep_cols].rename(columns={"long_liq_usd": "real_long_liq_usd", "short_liq_usd": "real_short_liq_usd"})
        df = df.merge(ldf, on="ts", how="left")
        df["oi_legend_usd"] = df["oi_c"] if "oi_c" in df.columns else np.nan
        df["oi_c"] = df["oi_c"].fillna(df["oi_usd"]) if "oi_c" in df.columns else df["oi_usd"]
    else:
        df["real_long_liq_usd"] = np.nan
        df["real_short_liq_usd"] = np.nan
        df["oi_c"] = df["oi_usd"]
        df["oi_legend_usd"] = np.nan

    df["oi_binance_usd"] = df["oi_usd"]
    # Join real Bybit+OKX JSONL tape prints
    tdf = _load_tape_agg(sym, tf_sec)
    df = df.merge(tdf, on="ts", how="left")

    # 5. Synthesize Full Historical + Live Orderflow Liquidations & Causal WaveTrend/HTF Context
    of_bundle = load_orderflow_bundle_for_symbol(sym, prefer_oi_normalized_for_binance_only=True)
    # Run pure Binance-orderflow synthesis across ALL history using causal bottom-up multi-res reconciliation
    sub_cache: dict[str, dict[str, np.ndarray]] = {}
    bn_inputs = df.drop(columns=["oi_o", "oi_h", "oi_l"], errors="ignore").assign(oi_c=df["oi_binance_usd"])
    syn_bin = predict_orderflow_liquidations_multires(
        bn_inputs, tf_name=tf_k, k1_df=k1_df, metrics_5m_df=m5_df, footprint_df=fp_df,
        oi_is_coin=False, bundle=of_bundle, prefer_multi_venue=False, sub_preds_cache=sub_cache,
    )
    df["synth_eq_l"] = syn_bin["eq_l"]
    df["synth_eq_s"] = syn_bin["eq_s"]
    df["synth_algo_l"] = syn_bin["algo_l"]
    df["synth_algo_s"] = syn_bin["algo_s"]
    df["synth_of_l"] = syn_bin["algo_l"]
    df["synth_of_s"] = syn_bin["algo_s"]
    df["synth_mv_l"] = np.nan
    df["synth_mv_s"] = np.nan
    has_native_model = bool(of_bundle and (tf_k in of_bundle.get("tf_models", {}) or (tf_k == "m30" and "m15" in of_bundle.get("tf_models", {}))))
    df["synth_algo_source"] = "synth_of" if has_native_model else "synth_wt"
    df["intra_mdd"] = syn_bin["intra_mdd"]
    df["intra_mru"] = syn_bin["intra_mru"]
    df["sim_l_swept"] = syn_bin["sim_l_swept"]
    df["sim_s_swept"] = syn_bin["sim_s_swept"]

    # Upgrade to Multi-Venue (`Bybit+OKX+Gate`) where non-null
    if "bybit_oi_c" in df.columns and float(df["bybit_oi_c"].notna().mean()) > 0.02 and "okx_oi_c" in df.columns and of_bundle and tf_k in of_bundle.get("tf_mv_models", {}):
        mv_mask = df["bybit_oi_c"].notna() & df["okx_oi_c"].notna()
        if int(mv_mask.sum()) >= 30:
            syn_mv = predict_orderflow_liquidations_multires(
                df, tf_name=tf_k, k1_df=k1_df, metrics_5m_df=m5_df, footprint_df=fp_df,
                oi_is_coin=False, bundle=of_bundle, prefer_multi_venue=True, sub_preds_cache=sub_cache,
            )
            df.loc[mv_mask, "synth_algo_l"] = syn_mv["algo_l"][mv_mask.to_numpy()]
            df.loc[mv_mask, "synth_algo_s"] = syn_mv["algo_s"][mv_mask.to_numpy()]
            df.loc[mv_mask, "synth_mv_l"] = df.loc[mv_mask, "synth_algo_l"]
            df.loc[mv_mask, "synth_mv_s"] = df.loc[mv_mask, "synth_algo_s"]
            df.loc[mv_mask, "synth_algo_source"] = "synth_mv"

    # Legacy `synth_liq_tf_direct.pkl` predictions for direct side-by-side comparison (`tf_sec < 86400`)
    if tf_sec < 86400:
        leg_b = legacy_bundle if legacy_bundle is not None else load_synth_liq_bundle()
        bars_list = df[["ts", "o", "h", "l", "c", "qvol", "vol", "tbv"]].to_dict("records")
        oi_coin_arr = np.where(np.isfinite(df["oi_coin"].to_numpy(float)) & (df["oi_coin"].to_numpy(float) > 0), df["oi_coin"].to_numpy(float), (df["oi_c"].fillna(df["qvol"] * 5.0) / np.maximum(df["c"], 1e-9)).to_numpy(float))
        leg_res = predict_tf_direct_liquidations(bars_list, oi_coin_arr, tf_sec=tf_sec, oi_is_coin=True, bundle=leg_b)
        df["legacy_l"] = leg_res["synth_l"]
        df["legacy_s"] = leg_res["synth_s"]
        df["legacy_l_rk"] = leg_res["synth_l_rk"]
        df["legacy_s_rk"] = leg_res["synth_s_rk"]
        df["wt1"] = leg_res["wt1"]
        df["wt2"] = leg_res["wt2"]
        df["wt_hist"] = leg_res["wt_hist"]
        df["atr14"] = leg_res["atr14"]
        df["e233"] = leg_res["e233"]
    else:
        wt1, wt2, wth = compute_wavetrend_lazybear(df["h"].to_numpy(float), df["l"].to_numpy(float), df["c"].to_numpy(float))
        df["legacy_l"] = np.nan; df["legacy_s"] = np.nan
        df["legacy_l_rk"] = np.nan; df["legacy_s_rk"] = np.nan
        df["wt1"] = wt1; df["wt2"] = wt2; df["wt_hist"] = wth
        tr = np.maximum(df["h"] - df["l"], np.maximum((df["h"] - df["c"].shift(1)).abs(), (df["l"] - df["c"].shift(1)).abs())).fillna(df["h"] - df["l"])
        df["atr14"] = tr.rolling(14, min_periods=1).mean().to_numpy(float)
        df["e233"] = ema_arr(df["c"].to_numpy(float), 233)

    # Orderflow & Mean-Reversion Technicals (strictly causal)
    c_arr = df["c"].to_numpy(float)
    df["ema21"] = ema_arr(c_arr, 21)
    df["ema55"] = ema_arr(c_arr, 55)
    df["ema89"] = ema_arr(c_arr, 89)
    df["rsi2"] = rsi_wilder_arr(c_arr, 2)
    rng = np.maximum(df["h"] - df["l"], 1e-12)
    df["clv"] = (2.0 * df["c"] - df["h"] - df["l"]) / rng
    df["wick_lo_pct"] = (np.minimum(df["o"], df["c"]) - df["l"]) / rng
    df["wick_hi_pct"] = (df["h"] - np.maximum(df["o"], df["c"])) / rng
    df["taker_delta_usd"] = 2.0 * df["tbv_qvol"] - df["qvol"]
    df["taker_delta_pct"] = np.where(df["qvol"] > 0, df["taker_delta_usd"] / df["qvol"] * 100.0, 0.0)
    oi_eff = df["oi_c"].fillna(df["oi_usd"]).replace(0, np.nan)
    df["oi_chg_1b"] = (oi_eff.pct_change(1, fill_method=None) * 100.0).replace([np.inf, -np.inf], np.nan).fillna(0.0)
    df["oi_chg_3b"] = (oi_eff.pct_change(3, fill_method=None) * 100.0).replace([np.inf, -np.inf], np.nan).fillna(0.0)
    fp_b = df["fp_b_imb_usd"].fillna(0.0)
    fp_s = df["fp_s_imb_usd"].fillna(0.0)
    df["fp_imb_ratio"] = np.where((fp_b + fp_s) > 0, (fp_b - fp_s) / (fp_b + fp_s), 0.0)
    vw_mean = (df["c"] * df["qvol"]).rolling(48, min_periods=12).sum() / df["qvol"].rolling(48, min_periods=12).sum().replace(0, np.nan)
    vw_sd = df["c"].rolling(48, min_periods=12).std().replace(0, np.nan)
    df["vwz48"] = ((df["c"] - vw_mean) / vw_sd).fillna(0.0)

    # Rolling 120-bar causal percentile ranks AND causal Liquidation Z-scores
    rk_win = max(60, min(240, int(round(120 * 3600 / max(tf_sec, 300)))))
    df["algo_l_rk"] = df["synth_algo_l"].rolling(rk_win, min_periods=20).rank(pct=True).fillna(0.0)
    df["algo_s_rk"] = df["synth_algo_s"].rolling(rk_win, min_periods=20).rank(pct=True).fillna(0.0)
    df["real_l_rk"] = df["real_long_liq_usd"].rolling(rk_win, min_periods=20).rank(pct=True)
    df["real_s_rk"] = df["real_short_liq_usd"].rolling(rk_win, min_periods=20).rank(pct=True)

    df["algo_l_z48"] = _causal_log_zscore(df["synth_algo_l"], 48, 16).fillna(0.0)
    df["algo_s_z48"] = _causal_log_zscore(df["synth_algo_s"], 48, 16).fillna(0.0)
    df["algo_l_z96"] = _causal_log_zscore(df["synth_algo_l"], 96, 20).fillna(0.0)
    df["algo_s_z96"] = _causal_log_zscore(df["synth_algo_s"], 96, 20).fillna(0.0)
    oi_denom = oi_eff.fillna(df["qvol"] * 5.0).clip(lower=1e6)
    df["algo_l_oi_z"] = _causal_log_zscore(1e6 * df["synth_algo_l"] / oi_denom, 96, 20).fillna(0.0)
    df["algo_s_oi_z"] = _causal_log_zscore(1e6 * df["synth_algo_s"] / oi_denom, 96, 20).fillna(0.0)
    df["real_l_z96"] = _causal_log_zscore(df["real_long_liq_usd"], 96, 20)
    df["real_s_z96"] = _causal_log_zscore(df["real_short_liq_usd"], 96, 20)
    tot_liq = np.maximum(df["synth_algo_l"] + df["synth_algo_s"], 1.0)
    df["liq_skew"] = np.where((df["synth_algo_l"] + df["synth_algo_s"]) > 0, (df["synth_algo_l"] - df["synth_algo_s"]) / tot_liq, 0.0)

    if tf_k == "m30":
        from liquidation_terminal.engine.z2_scores import Z2_SCORE_VERSION, score_z2_batch
        for kind, long_col, short_col in (
            ("algo", "synth_of_l", "synth_of_s"), ("eq", "synth_eq_l", "synth_eq_s")
        ):
            candidates = df[["ts", "qvol", "is_closed", long_col, short_col]].rename(columns={
                "ts": "time", "is_closed": "isClosed", long_col: "synthLongLiqUsd", short_col: "synthShortLiqUsd",
            }).assign(liqSource="synth_of" if has_native_model else "synth_wt")
            rows = candidates.to_dict("records")
            scores = score_z2_batch(rows)
            for side, suffix in (("long", "l"), ("short", "s")):
                df[f"{kind}_{suffix}_z288"] = [score[side]["z"] if score[side] else np.nan for score in scores]
                df[f"{kind}_{suffix}_z288_eligible"] = [bool(score[side] and score[side]["eligible"]) for score in scores]
        df["z288_version"] = Z2_SCORE_VERSION

    df["symbol"] = sym
    df["tf"] = tf_k
    DB_DIR.mkdir(parents=True, exist_ok=True)
    out_p = DB_DIR / f"{sym}_{tf_k}.parquet"
    _publish_parquet(df, out_p)
    return out_p


def _publish_parquet(frame: pd.DataFrame, output: Path) -> None:
    with NamedTemporaryFile(dir=output.parent, suffix=".parquet.tmp", delete=False) as stream:
        staged = Path(stream.name)
    try:
        frame.to_parquet(staged, index=False)
        os.replace(staged, output)
    finally:
        staged.unlink(missing_ok=True)


def _sync_symbol_tfs(sym: str, tfs: Sequence[str], leg_b: dict[str, Any] | None = None) -> list[Path]:
    """Build all requested timeframes for a single symbol cleanly in its own isolated DuckDB connection."""
    import gc
    from historical_data.paths import klines_path

    sym_u = sym.upper().replace("USDT", "").strip()
    sym_pair = f"{sym_u}USDT"
    k1_p = klines_path(sym_pair, "1M", base_dir=BINANCE_FP_DIR)
    live_path = LIVE_CACHE_DIR / f"{sym_pair}_1m_live.parquet"
    paths = [str(path) for path in (k1_p, live_path) if path.exists()]
    if not paths:
        return []

    con = duckdb.connect()
    built: list[Path] = []
    lb = leg_b if leg_b is not None else load_synth_liq_bundle()
    try:
        min_all = 0
        rmax = con.execute("SELECT MAX(bar_1m) FROM read_parquet(?, union_by_name=true)", [paths]).fetchall()
        if rmax and rmax[0] and rmax[0][0]:
            min_all = max(0, int(rmax[0][0]) - max(DEFAULT_LOOKBACK_DAYS[t] for t in tfs) * 86400)
        k1_full = _load_k1_all(con, sym_pair, min_all)
        h4_df_cache: pd.DataFrame | None = None
        ordered_tfs = (["h4"] + [t for t in tfs if t != "h4"]) if "h4" in tfs else list(tfs)
        for tf_k in ordered_tfs:
            out_p = build_asset_tf_table(sym_u, tf_k, con=con, k1_cache=k1_full, legacy_bundle=lb)
            if out_p is None:
                continue
            cur_df = pd.read_parquet(out_p)
            if tf_k == "h4":
                h4_df_cache = cur_df[["close_ts", "c", "e233", "ema89"]].rename(
                    columns={"close_ts": "h4_cts", "c": "htf_h4_close", "e233": "htf_h4_ema233", "ema89": "htf_h4_ema89"}
                ).sort_values("h4_cts")
                cur_df["htf_h4_dir"] = np.where(cur_df["c"] > cur_df["e233"], 1, np.where(cur_df["c"] < cur_df["e233"], -1, 0))
            elif h4_df_cache is not None and TF_SECONDS[tf_k] < 14400:
                cur_df = pd.merge_asof(cur_df.sort_values("close_ts"), h4_df_cache, left_on="close_ts", right_on="h4_cts", direction="backward").drop(columns=["h4_cts"])
                cur_df["htf_h4_dir"] = np.where(cur_df["htf_h4_close"] > cur_df["htf_h4_ema233"], 1, np.where(cur_df["htf_h4_close"] < cur_df["htf_h4_ema233"], -1, 0))
            else:
                cur_df["htf_h4_dir"] = np.where(cur_df["c"] > cur_df["e233"], 1, np.where(cur_df["c"] < cur_df["e233"], -1, 0))
            _publish_parquet(cur_df, out_p)
            built.append(out_p)
            print(f"  DB [{sym_u} {tf_k}] rows={len(cur_df)} real_liq={int(cur_df['real_long_liq_usd'].notna().sum())}", flush=True)
        del k1_full
    finally:
        con.close()
        gc.collect()
    return built


def maintain_orderflow_liq_db(
    symbols: Sequence[str] = ("BTC", "ETH", "SOL", "XRP", "XAU"),
    tfs: Sequence[str] = ("m15", "h1", "h4", "d1"),
    *,
    workers: int = 1,
) -> list[Path]:
    """Build all asset x timeframe parquet tables and register unified DuckDB views."""
    tfs_tuple = tuple(tfs)
    built: list[Path] = []
    if int(workers) > 1 and len(symbols) > 1:
        from concurrent.futures import ProcessPoolExecutor

        with ProcessPoolExecutor(max_workers=min(int(workers), len(symbols))) as pool:
            for chunk_out in pool.map(_sync_symbol_tfs, list(symbols), [tfs_tuple] * len(symbols)):
                built.extend(chunk_out)
    else:
        leg_b = load_synth_liq_bundle()
        for sym in symbols:
            built.extend(_sync_symbol_tfs(sym, tfs_tuple, leg_b=leg_b))

    # Register DuckDB persistent database view across all parquet tables cleanly
    if not built:
        return built
    ddb = duckdb.connect(str(DUCKDB_PATH))
    try:
        glob_path = str(DB_DIR / "*.parquet").replace("\\", "/")
        ddb.execute(f"CREATE OR REPLACE VIEW orderflow_liq_bars AS SELECT * FROM read_parquet('{glob_path}', union_by_name=true)")
    finally:
        ddb.close()
    return built


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Maintain multi-TF orderflow + liquidation DuckDB/Parquet warehouse.")
    parser.add_argument("--sync", action="store_true", help="Build/update database tables")
    parser.add_argument("--symbols", type=str, default="BTC,ETH,SOL,XRP,XAU", help="Comma-separated symbols")
    parser.add_argument("--tfs", type=str, default="m5,m15,m30,h1,h4,d1", help="Comma-separated timeframes")
    parser.add_argument("--workers", type=int, default=1, help="Parallel worker processes for multi-symbol sync")
    parser.add_argument("--query", type=str, help="Run read-only DuckDB SQL against orderflow_liq_bars")
    args = parser.parse_args()

    if args.sync:
        if args.symbols.strip().upper() == "ALL":
            from historical_data.paths import list_agg_tail_symbols

            found_k1 = {
                p.stem.replace("_klines_1m", "").replace("USDT", "")
                for d in (BINANCE_FP_DIR / "raw" / "klines" / "1M", BINANCE_FP_DIR)
                if d.is_dir()
                for p in d.glob("*.parquet")
                if p.name.endswith("_klines_1m.parquet") or d.name == "1M"
            }
            found_k1.update(s.replace("USDT", "") for s in list_agg_tail_symbols(BINANCE_FP_DIR))
            syms = sorted(s for s in found_k1 if s)
        else:
            syms = [s.strip() for s in args.symbols.split(",") if s.strip()]
        tfs = [t.strip() for t in args.tfs.split(",") if t.strip()]
        maintain_orderflow_liq_db(syms, tfs, workers=max(1, int(args.workers)))
    elif args.query:
        con = duckdb.connect(str(DUCKDB_PATH), read_only=True)
        print(con.execute(args.query).fetchdf().to_string())
        con.close()
