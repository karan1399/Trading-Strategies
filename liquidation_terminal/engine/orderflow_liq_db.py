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
)
from liquidation_terminal.engine.synth_liq_wt import (  # noqa: E402
    compute_wavetrend_lazybear,
    load_synth_liq_bundle,
    predict_tf_direct_liquidations,
)
from strategies.core.indicators import ema_arr, rsi_wilder_arr  # noqa: E402

BINANCE_FP_DIR = REPO_ROOT / "historical_data" / "binance_footprint"
LIVE_CACHE_DIR = REPO_ROOT / "engine" / "data" / "live_cache"
DB_DIR = REPO_ROOT / "data" / "orderflow_liq_db"
DUCKDB_PATH = REPO_ROOT / "data" / "orderflow_liq.duckdb"

# Balanced history retention per TF (keeps multi-year 1H/4H/D1 + full recent M5/M15 cleanly)
DEFAULT_LOOKBACK_DAYS: dict[str, int] = {
    "m5": 90,
    "m15": 400,
    "h1": 1800,
    "h4": 2200,
    "d1": 2200,
}


def _causal_log_zscore(s: pd.Series, window: int = 96, min_periods: int = 20) -> pd.Series:
    """Strictly causal rolling Z-score on log1p(non-negative USD), floor-guarded on std."""
    lv = np.log1p(np.maximum(0.0, s.astype(np.float64)))
    mu = lv.rolling(window, min_periods=min_periods).mean()
    sd = lv.rolling(window, min_periods=min_periods).std().clip(lower=0.20)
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
    union_sql = " UNION ALL ".join(
        f"SELECT bar_1m, open, high, low, close, volume, taker_buy_vol, count FROM '{str(p)}' WHERE bar_1m >= {int(min_ts)}"
        for p in paths
    )
    return con.execute(
        f"""
        SELECT bar_1m, ANY_VALUE(open) AS open, MAX(high) AS high, MIN(low) AS low,
               ANY_VALUE(close) AS close, ANY_VALUE(volume) AS volume,
               ANY_VALUE(taker_buy_vol) AS taker_buy_vol, ANY_VALUE(count) AS count
        FROM ({union_sql})
        GROUP BY bar_1m
        ORDER BY bar_1m
        """
    ).fetchdf()


def _load_tape_agg(sym: str, tf_sec: int) -> pd.DataFrame:
    p = REPO_ROOT / "data" / "cg-liq" / f"{sym.upper()}.jsonl"
    if not p.exists():
        return pd.DataFrame(columns=["ts", "tape_long_liq_usd", "tape_short_liq_usd"])
    recs = []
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
        ts_b = (int(t_v) // tf_sec) * tf_sec
        side_s = str(r.get("side") or "").lower()
        usd_f = float(usd_v)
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
    own_con = con is None
    con = duckdb.connect() if own_con else con
    try:
        from historical_data.paths import klines_path

        max_ts_est = 1_800_000_000
        k1_raw_p = klines_path(sym_pair, "1M", base_dir=BINANCE_FP_DIR)
        if not k1_raw_p.exists():
            return None
        max_ts_row = con.execute(f"SELECT MAX(bar_1m) FROM '{str(k1_raw_p)}'").fetchall()
        if max_ts_row and max_ts_row[0] and max_ts_row[0][0]:
            max_ts_est = int(max_ts_row[0][0])
        live_p = LIVE_CACHE_DIR / f"{sym_pair}_1m_live.parquet"
        if live_p.exists():
            l_row = con.execute(f"SELECT MAX(bar_1m) FROM '{str(live_p)}'").fetchall()
            if l_row and l_row[0] and l_row[0][0]:
                max_ts_est = max(max_ts_est, int(l_row[0][0]))

        min_ts = max(0, max_ts_est - DEFAULT_LOOKBACK_DAYS[tf_k] * 86400)
        k1_df = k1_cache[k1_cache["bar_1m"] >= min_ts].copy() if k1_cache is not None and len(k1_cache) else _load_k1_all(con, sym_pair, min_ts)
    finally:
        if own_con:
            con.close()
    if len(k1_df) == 0:
        return None

    # 1. Aggregate OHLCV + Taker Orderflow via isolated DuckDB query on local DataFrame
    df = duckdb.execute(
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
            SUM(count) AS trades_cnt
        FROM k1_df
        GROUP BY 1, 2
        ORDER BY 1
        """
    ).fetchdf()
    if len(df) < 30:
        con.close()
        return None

    # 2. Optional Footprint Ladder Microstructure
    from historical_data.paths import agg_tail_path, funding_path, metrics_full_path

    fp_p = agg_tail_path(sym_pair, base_dir=BINANCE_FP_DIR)
    if fp_p.exists():
        gfp = con.execute(
            f"""
            SELECT
                (bar_1m // {tf_sec}) * {tf_sec} AS ts,
                SUM(buy_usd) AS fp_bUsd,
                SUM(sell_usd) AS fp_sUsd,
                MAX(buy_usd) AS fp_maxRowB,
                MAX(sell_usd) AS fp_maxRowS,
                SUM(CASE WHEN buy_usd >= 3.0 * GREATEST(sell_usd, 1.0) THEN buy_usd ELSE 0.0 END) AS fp_b_imb_usd,
                SUM(CASE WHEN sell_usd >= 3.0 * GREATEST(buy_usd, 1.0) THEN sell_usd ELSE 0.0 END) AS fp_s_imb_usd
            FROM '{str(fp_p)}'
            WHERE bar_1m >= {int(min_ts)}
            GROUP BY 1
            """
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
            ).drop(columns=["mts"])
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

    # 4. Join CoinGlass Legend Real Liquidations + Multi-Venue OI/Wicks where available
    leg_p = REPO_ROOT / "data" / "cg-liq" / f"legend_{sym.lower()}" / f"{sym}_legend_{tf_k}.parquet"
    if leg_p.exists():
        ldf = pd.read_parquet(leg_p)
        keep_cols = [c for c in [
            "ts", "short_liq_usd", "long_liq_usd", "oi_o", "oi_h", "oi_l", "oi_c",
            "bybit_h", "bybit_l", "bybit_qvol", "bybit_oi_o", "bybit_oi_h", "bybit_oi_l", "bybit_oi_c",
            "okx_h", "okx_l", "okx_qvol", "okx_oi_o", "okx_oi_h", "okx_oi_l", "okx_oi_c",
            "gate_oi_o", "gate_oi_h", "gate_oi_l", "gate_oi_c",
        ] if c in ldf.columns]
        ldf = ldf[keep_cols].rename(columns={"long_liq_usd": "real_long_liq_usd", "short_liq_usd": "real_short_liq_usd"})
        df = df.merge(ldf, on="ts", how="left")
        df["oi_c"] = df["oi_c"].fillna(df["oi_usd"]) if "oi_c" in df.columns else df["oi_usd"]
    else:
        df["real_long_liq_usd"] = np.nan
        df["real_short_liq_usd"] = np.nan
        df["oi_c"] = df["oi_usd"]

    # Join real Bybit+OKX JSONL tape prints
    tdf = _load_tape_agg(sym, tf_sec)
    df = df.merge(tdf, on="ts", how="left")

    # 5. Synthesize Full Historical + Live Orderflow Liquidations & Causal WaveTrend/HTF Context
    of_bundle = load_orderflow_bundle_for_symbol(sym)
    # Run pure Binance-orderflow synthesis across ALL history first for full continuous coverage
    syn_bin = predict_orderflow_liquidations(
        df, tf_name=tf_k, k1_df=k1_df, metrics_5m_df=m5_df, oi_is_coin=False, bundle=of_bundle, prefer_multi_venue=False
    )
    df["synth_eq_l"] = syn_bin["eq_l"]
    df["synth_eq_s"] = syn_bin["eq_s"]
    df["synth_algo_l"] = syn_bin["algo_l"]
    df["synth_algo_s"] = syn_bin["algo_s"]
    df["intra_mdd"] = syn_bin["intra_mdd"]
    df["intra_mru"] = syn_bin["intra_mru"]
    df["sim_l_swept"] = syn_bin["sim_l_swept"]
    df["sim_s_swept"] = syn_bin["sim_s_swept"]

    # Upgrade to Multi-Venue (`Bybit+OKX+Gate`) where non-null
    if "bybit_oi_c" in df.columns and float(df["bybit_oi_c"].notna().mean()) > 0.02 and of_bundle and tf_k in of_bundle.get("tf_mv_models", {}):
        mv_mask = df["bybit_oi_c"].notna() & df["okx_oi_c"].notna()
        if int(mv_mask.sum()) >= 30:
            sub_mv = df.loc[mv_mask].reset_index(drop=True)
            syn_mv = predict_orderflow_liquidations(
                sub_mv, tf_name=tf_k, k1_df=k1_df, metrics_5m_df=m5_df, oi_is_coin=False, bundle=of_bundle, prefer_multi_venue=True
            )
            df.loc[mv_mask, "synth_algo_l"] = syn_mv["algo_l"]
            df.loc[mv_mask, "synth_algo_s"] = syn_mv["algo_s"]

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

    df["symbol"] = sym
    df["tf"] = tf_k
    DB_DIR.mkdir(parents=True, exist_ok=True)
    out_p = DB_DIR / f"{sym}_{tf_k}.parquet"
    df.to_parquet(out_p, index=False)
    return out_p


def maintain_orderflow_liq_db(
    symbols: Sequence[str] = ("BTC", "ETH", "SOL", "XRP", "XAU"),
    tfs: Sequence[str] = ("m15", "h1", "h4", "d1"),
) -> list[Path]:
    """Build all asset x timeframe parquet tables and register unified DuckDB views."""
    con = duckdb.connect()
    leg_b = load_synth_liq_bundle()
    built: list[Path] = []
    try:
        for sym in symbols:
            from historical_data.paths import klines_path

            sym_u = sym.upper().replace("USDT", "").strip()
            sym_pair = f"{sym_u}USDT"
            min_all = 0
            k1_p = klines_path(sym_pair, "1M", base_dir=BINANCE_FP_DIR)
            if not k1_p.exists():
                continue
            rmax = con.execute(f"SELECT MAX(bar_1m) FROM '{str(k1_p)}'").fetchall()
            if rmax and rmax[0] and rmax[0][0]:
                min_all = max(0, int(rmax[0][0]) - max(DEFAULT_LOOKBACK_DAYS[t] for t in tfs) * 86400)
            k1_full = _load_k1_all(con, sym_pair, min_all)
            # First pass to build 4H HTF context cleanly so intraday TFs can attach causal H4 EMA233 regime
            h4_df_cache: pd.DataFrame | None = None
            ordered_tfs = (["h4"] + [t for t in tfs if t != "h4"]) if "h4" in tfs else list(tfs)
            for tf_k in ordered_tfs:
                out_p = build_asset_tf_table(sym_u, tf_k, con=con, k1_cache=k1_full, legacy_bundle=leg_b)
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
                cur_df.to_parquet(out_p, index=False)
                built.append(out_p)
                print(f"  DB [{sym_u} {tf_k}] rows={len(cur_df)} real_liq={int(cur_df['real_long_liq_usd'].notna().sum())}", flush=True)
    finally:
        con.close()

    # Register DuckDB persistent database view across all parquet tables cleanly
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
    parser.add_argument("--tfs", type=str, default="m5,m15,h1,h4,d1", help="Comma-separated timeframes")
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
        maintain_orderflow_liq_db(syms, tfs)
    elif args.query:
        con = duckdb.connect(str(DUCKDB_PATH), read_only=True)
        print(con.execute(args.query).fetchdf().to_string())
        con.close()
