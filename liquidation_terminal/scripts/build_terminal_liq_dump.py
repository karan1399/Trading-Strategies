#!/usr/bin/env python3
"""Build canonical zero-lookahead `15M / 30M / 1H` liquidation + Z-score Parquet dump.

Uses the exact production terminal pipeline:
  1. `synth_liq_orderflow.predict_orderflow_liquidations_multires` (`3x5m->15m`, `6x5m+2x15m->30m`, `4x15m->1h`)
  2. `z2_scores.score_z2_batch` (`posmed288-source-v4`, strictly causal, source-local)
  3. `cg_legend_live.fetch_live_legend_liq_map` (optional CoinGlass Legend `#aggregated_liq_kline`
     trailing overlay stored in separate `cg_*` columns so Legend and synthetic series never contaminate
     each other's Z-score distributions)
  4. Causal positioning, volatility, EMA, UTC-day VWAP-Z, and Legend footprint flags resampled from `5M`.

Output layout (non-destructive; never deletes existing `historical_data/` sources):
  historical_data/terminal_liq_dump/{15M,30M,1H}/<SYM>.parquet
  historical_data/terminal_liq_dump/manifest.json
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
import gc
import hashlib
import json
from pathlib import Path
import sys
import time
from typing import Any

import duckdb
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from historical_data.paths import (  # noqa: E402
    BINANCE_DIR,
    TERMINAL_DUMP_DIR,
    funding_path,
    klines_path,
    metrics_full_path,
    orderflow_tf_path,
    terminal_dump_path,
)
from liquidation_terminal.engine.cg_legend_live import fetch_live_legend_liq_map  # noqa: E402
from liquidation_terminal.engine.synth_liq_orderflow import (  # noqa: E402
    load_orderflow_bundle_for_symbol,
    predict_orderflow_liquidations_multires,
)
from liquidation_terminal.engine.z2_scores import Z2_SCORE_VERSION, score_z2_batch  # noqa: E402

CRYPTO_27: tuple[str, ...] = (
    "AAVE", "ADA", "ATOM", "AVAX", "BCH", "BNB", "BTC", "DASH", "DOGE", "DOT",
    "ETH", "FIL", "GRT", "LINK", "LTC", "NEAR", "NEO", "SOL", "TRX", "UNI",
    "VET", "XLM", "XMR", "XRP", "YFI", "ZEC", "ZRX",
)
COMMODITY_6: tuple[str, ...] = ("CL", "COPPER", "XAG", "XAU", "XPD", "XPT")
ALL_33: tuple[str, ...] = (*CRYPTO_27, *COMMODITY_6)
DELTA_3K_11: tuple[str, ...] = ("BTC", "ETH", "SOL", "XRP", "XAU", "XAG", "LINK", "AAVE", "UNI", "LTC", "BCH")

TF_CFG: dict[str, tuple[str, int, int]] = {
    "15M": ("m15", 900, 15),
    "30M": ("m30", 1800, 30),
    "1H": ("h1", 3600, 60),
}
CRYPTO_WARMUP_MIN_TS = 1630454400  # 2021-09-01T00:00:00Z (90d warmup before metrics 2021-12-01)
FP_FLAG_COLS: tuple[str, ...] = (
    "cg_abs_b", "cg_abs_s", "cg_div_b", "cg_div_s",
    "cg_exh_b", "cg_exh_s", "cg_trap_b", "cg_trap_s",
    "cg_sdiv_b", "cg_sdiv_s",
)


def _ema_np(vals: np.ndarray, period: int) -> np.ndarray:
    n = len(vals)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < period:
        return out
    alpha = 2.0 / (period + 1.0)
    prev = float(np.mean(vals[:period]))
    out[period - 1] = prev
    for i in range(period, n):
        prev = alpha * float(vals[i]) + (1.0 - alpha) * prev
        out[i] = prev
    return out


def _utc_day_vwz(ts_arr: np.ndarray, h_arr: np.ndarray, l_arr: np.ndarray, c_arr: np.ndarray, vol_arr: np.ndarray) -> np.ndarray:
    """Strictly causal UTC-day VWAP Z-score (uses only bars observed up to index i within day)."""
    n = len(ts_arr)
    out = np.zeros(n, dtype=np.float64)
    if n == 0:
        return out
    days = ts_arr // 86400
    tp = (h_arr + l_arr + c_arr) / 3.0
    w = np.maximum(vol_arr, 1e-12)
    chg = np.flatnonzero(np.diff(days, prepend=-1))
    ends = np.append(chg[1:], n)
    for s, e in zip(chg, ends):
        ws = w[s:e]
        tps = tp[s:e]
        cw = np.cumsum(ws)
        c1 = np.cumsum(ws * tps)
        c2 = np.cumsum(ws * tps * tps)
        vwap = c1 / cw
        var = np.maximum(c2 / cw - vwap * vwap, 0.0)
        sd = np.sqrt(var)
        ok = sd > 1e-12
        out[s:e] = np.where(ok, (c_arr[s:e] - vwap) / np.where(ok, sd, 1.0), 0.0)
    return out


def _score_source_series(
    df: pd.DataFrame,
    long_col: str,
    short_col: str,
    bar_sec: int,
    source_tag: str,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Run exact production `score_z2_batch` (`posmed288-source-v4`) on one homogeneous source."""
    n = len(df)
    ts_l = df["ts"].to_numpy(dtype=np.int64)
    qv_l = df["qvol"].to_numpy(dtype=np.float64)
    cl_l = df["is_closed"].to_numpy(dtype=bool)
    lo_l = df[long_col].to_numpy(dtype=np.float64)
    sh_l = df[short_col].to_numpy(dtype=np.float64)
    rows: list[dict[str, Any]] = []
    for i in range(n):
        lv = lo_l[i]
        sv = sh_l[i]
        rows.append({
            "time": int(ts_l[i]),
            "qvol": float(qv_l[i]) if np.isfinite(qv_l[i]) else None,
            "isClosed": bool(cl_l[i]),
            "liqSource": source_tag,
            "liqSourceKey": source_tag,
            "synthLongLiqUsd": float(lv) if np.isfinite(lv) and lv >= 0.0 else None,
            "synthShortLiqUsd": float(sv) if np.isfinite(sv) and sv >= 0.0 else None,
        })
    scored = score_z2_batch(rows, bar_sec=bar_sec, allow_forming=False)
    lz = np.full(n, np.nan, dtype=np.float64)
    sz = np.full(n, np.nan, dtype=np.float64)
    le = np.zeros(n, dtype=bool)
    se = np.zeros(n, dtype=bool)
    for i, sc in enumerate(scored):
        d_l = sc.get("long")
        d_s = sc.get("short")
        if isinstance(d_l, dict):
            lz[i] = float(d_l["z"])
            le[i] = bool(d_l["eligible"])
        if isinstance(d_s, dict):
            sz[i] = float(d_s["z"])
            se[i] = bool(d_s["eligible"])
    return lz, sz, le, se


def _load_fp5_resampled(con: duckdb.DuckDBPyConnection, sym_pair: str, bar_sec: int, min_ts: int) -> pd.DataFrame:
    fp5_p = orderflow_tf_path(sym_pair, "5M", BINANCE_DIR)
    if not fp5_p.exists():
        return pd.DataFrame()
    schema_cols = {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM '{str(fp5_p)}'").fetchall()}
    sel_parts = [f"(ts // {bar_sec}) * {bar_sec} AS ts"]
    if {"bv", "sv"}.issubset(schema_cols):
        sel_parts += ["SUM(bv) AS fp_bv", "SUM(sv) AS fp_sv", "SUM(bv - sv) AS fp_delta"]
    elif "delta" in schema_cols:
        sel_parts += ["SUM(delta) AS fp_delta"]
    for fc in FP_FLAG_COLS:
        if fc in schema_cols:
            sel_parts.append(f"BOOL_OR(COALESCE({fc}, FALSE)) AS {fc}")
    q = f"""
        SELECT {', '.join(sel_parts)}
        FROM '{str(fp5_p)}'
        WHERE ts >= {int(min_ts)}
        GROUP BY 1
        ORDER BY 1
    """
    return con.execute(q).fetchdf()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _overlap_stats(synth_l: np.ndarray, synth_s: np.ndarray, cg_l: np.ndarray, cg_s: np.ndarray) -> dict[str, Any]:
    mask = np.isfinite(cg_l) & np.isfinite(cg_s) & np.isfinite(synth_l) & np.isfinite(synth_s)
    n = int(mask.sum())
    if n < 10:
        return {"overlap_bars": n, "corr_total": None, "corr_long": None, "corr_short": None}
    st = synth_l[mask] + synth_s[mask]
    ct = cg_l[mask] + cg_s[mask]
    def _safe_r(a: np.ndarray, b: np.ndarray) -> float | None:
        if np.std(a) <= 1e-12 or np.std(b) <= 1e-12:
            return None
        return round(float(np.corrcoef(a, b)[0, 1]), 4)
    return {
        "overlap_bars": n,
        "corr_total": _safe_r(np.log1p(np.maximum(st, 0.0)), np.log1p(np.maximum(ct, 0.0))),
        "corr_long": _safe_r(np.log1p(np.maximum(synth_l[mask], 0.0)), np.log1p(np.maximum(cg_l[mask], 0.0))),
        "corr_short": _safe_r(np.log1p(np.maximum(synth_s[mask], 0.0)), np.log1p(np.maximum(cg_s[mask], 0.0))),
    }


def build_symbol_dump(
    sym: str,
    tfs: tuple[str, ...] = ("15M", "30M", "1H"),
    *,
    use_cg_live: bool = True,
    out_root: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    sym_u = sym.upper().strip()
    sym_pair = f"{sym_u}USDT"
    base_out = Path(out_root) if out_root is not None else TERMINAL_DUMP_DIR

    if not force and all(terminal_dump_path(sym_u, tf, base_out).exists() for tf in tfs):
        return {"sym": sym_u, "status": "cached", "tfs": {}, "sec": round(time.perf_counter() - t0, 2)}

    k1_p = klines_path(sym_pair, "1M")
    m5_p = metrics_full_path(sym_pair)
    fr_p = funding_path(sym_pair)
    if not k1_p.exists() or not m5_p.exists():
        return {"sym": sym_u, "status": "missing_raw", "tfs": {}, "sec": 0.0}

    con = duckdb.connect()
    min_ts = CRYPTO_WARMUP_MIN_TS if sym_u in CRYPTO_27 else 0
    k1_df = con.execute(
        f"SELECT bar_1m, open, high, low, close, volume, count, taker_buy_vol FROM '{str(k1_p)}' WHERE bar_1m >= {min_ts} ORDER BY bar_1m"
    ).fetchdf()
    m5_df = con.execute(
        f"SELECT ts, oi_coin, oi_usd, top_ls, global_ls, taker_ls FROM '{str(m5_p)}' WHERE ts >= {max(0, min_ts - 7200)} ORDER BY ts"
    ).fetchdf()
    fr_df = (
        con.execute(f"SELECT ts AS fts, funding_rate AS fr_o FROM '{str(fr_p)}' WHERE ts >= {max(0, min_ts - 28800)} ORDER BY ts").fetchdf()
        if fr_p.exists() else pd.DataFrame(columns=["fts", "fr_o"])
    )
    if len(k1_df) < 1000 or len(m5_df) < 200:
        con.close()
        return {"sym": sym_u, "status": "too_short", "tfs": {}, "sec": round(time.perf_counter() - t0, 2)}

    con.register("k1_tbl", k1_df)
    h4_df = con.execute(
        """
        SELECT
            (bar_1m // 14400) * 14400 AS h4_ts,
            ((bar_1m // 14400) * 14400) + 14400 AS h4_close_ts,
            arg_max(close, bar_1m) AS h4_c,
            COUNT(DISTINCT bar_1m) AS obs
        FROM k1_tbl
        GROUP BY 1, 2
        HAVING obs = 240
        ORDER BY 1
        """
    ).fetchdf()
    h4_df["h4_ema233"] = _ema_np(h4_df["h4_c"].to_numpy(dtype=np.float64), 233)
    h4_df = h4_df[["h4_close_ts", "h4_ema233"]].sort_values("h4_close_ts")

    of_bundle = load_orderflow_bundle_for_symbol(sym_u, prefer_oi_normalized_for_binance_only=True)
    sub_preds_cache: dict[str, dict[str, np.ndarray]] = {}
    tf_meta: dict[str, Any] = {}

    for tf in tfs:
        tf_name, bar_sec, exp_mins = TF_CFG[tf]
        out_p = terminal_dump_path(sym_u, tf, base_out, for_write=True)
        if out_p.exists() and not force:
            tf_meta[tf] = {"status": "cached"}
            continue

        df = con.execute(
            f"""
            SELECT
                (bar_1m // {bar_sec}) * {bar_sec} AS ts,
                ((bar_1m // {bar_sec}) * {bar_sec}) + {bar_sec} AS close_ts,
                arg_min(open, bar_1m) AS o,
                MAX(high) AS h,
                MIN(low) AS l,
                arg_max(close, bar_1m) AS c,
                SUM(volume) AS vol,
                SUM(taker_buy_vol) AS tbv,
                SUM(volume * close) AS qvol,
                SUM(taker_buy_vol * close) AS tbv_qvol,
                SUM(count)::BIGINT AS trades_cnt,
                COUNT(DISTINCT bar_1m) AS obs_m
            FROM k1_tbl
            GROUP BY 1, 2
            ORDER BY 1
            """
        ).fetchdf()
        df["is_closed"] = df["obs_m"] == exp_mins
        # Strictly exclude any unclosed/incomplete tail bar from canonical historical dump
        df = df[df["is_closed"]].sort_values("ts").reset_index(drop=True)
        if len(df) < 100:
            tf_meta[tf] = {"status": "too_short", "rows": len(df)}
            continue

        df = pd.merge_asof(
            df.sort_values("close_ts"),
            m5_df.sort_values("ts").rename(columns={"ts": "mts"}),
            left_on="close_ts", right_on="mts",
            direction="backward", allow_exact_matches=False, tolerance=900,
        ).drop(columns=["mts"])
        if len(fr_df) > 0:
            df = pd.merge_asof(
                df.sort_values("ts"), fr_df.sort_values("fts"),
                left_on="ts", right_on="fts", direction="backward",
            ).drop(columns=["fts"])
        else:
            df["fr_o"] = 0.0
        df["oi_c"] = df["oi_usd"]

        fp_df = _load_fp5_resampled(con, sym_pair, bar_sec, min_ts)
        if len(fp_df) > 0:
            df = df.merge(fp_df, on="ts", how="left")
        for col in ("fp_bv", "fp_sv", "fp_delta"):
            if col not in df.columns:
                df[col] = np.nan
        for fc in FP_FLAG_COLS:
            if fc not in df.columns:
                df[fc] = False
            else:
                df[fc] = df[fc].fillna(False).astype(bool)

        df = pd.merge_asof(
            df.sort_values("close_ts"), h4_df,
            left_on="close_ts", right_on="h4_close_ts",
            direction="backward", allow_exact_matches=True,
        ).drop(columns=["h4_close_ts"])

        # Exact live-parity multires orderflow liquidation synthesis
        syn = predict_orderflow_liquidations_multires(
            df,
            tf_name=tf_name,
            k1_df=k1_df,
            metrics_5m_df=m5_df,
            oi_is_coin=False,
            bundle=of_bundle,
            prefer_multi_venue=False,
            sub_preds_cache=sub_preds_cache,
        )
        df["long_liq_usd"] = np.maximum(np.nan_to_num(syn["algo_l"], nan=0.0), 0.0)
        df["short_liq_usd"] = np.maximum(np.nan_to_num(syn["algo_s"], nan=0.0), 0.0)
        df["total_liq_usd"] = df["long_liq_usd"] + df["short_liq_usd"]

        # Exact source-local posmed288-source-v4 Z-scores (synthetic series)
        lz, sz, le, se = _score_source_series(df, "long_liq_usd", "short_liq_usd", bar_sec, "synth_of")
        df["long_z"] = lz
        df["short_z"] = sz
        df["long_eligible"] = le
        df["short_eligible"] = se
        df["liq_source"] = "synth_of"

        # Optional CoinGlass Legend trailing overlay in separate source-clean columns
        cg_long = np.full(len(df), np.nan, dtype=np.float64)
        cg_short = np.full(len(df), np.nan, dtype=np.float64)
        if use_cg_live:
            cg_map = fetch_live_legend_liq_map(sym_u, tf_name, binance_sym=sym_pair, ttl_sec=600.0)
            if cg_map:
                ts_arr = df["ts"].to_numpy(dtype=np.int64)
                for i, tsv in enumerate(ts_arr):
                    hit = cg_map.get(int(tsv))
                    if hit is not None:
                        cg_long[i] = float(hit[0])
                        cg_short[i] = float(hit[1])
        df["cg_long_liq_usd"] = cg_long
        df["cg_short_liq_usd"] = cg_short
        if np.isfinite(cg_long).sum() >= 48:
            cgz_l, cgz_s, _, _ = _score_source_series(df, "cg_long_liq_usd", "cg_short_liq_usd", bar_sec, "legend")
        else:
            cgz_l = np.full(len(df), np.nan, dtype=np.float64)
            cgz_s = np.full(len(df), np.nan, dtype=np.float64)
        df["cg_long_z"] = cgz_l
        df["cg_short_z"] = cgz_s
        df.loc[np.isfinite(cg_long), "liq_source"] = "synth_of+legend"

        ov = _overlap_stats(df["long_liq_usd"].to_numpy(), df["short_liq_usd"].to_numpy(), cg_long, cg_short)

        # Causal indicators for V6_CAP025_CONT, TC-09, STEP3_PRO50, BOS volume gate
        c_arr = df["c"].to_numpy(dtype=np.float64)
        o_arr = df["o"].to_numpy(dtype=np.float64)
        h_arr = df["h"].to_numpy(dtype=np.float64)
        l_arr = df["l"].to_numpy(dtype=np.float64)
        vol_arr = df["vol"].to_numpy(dtype=np.float64)
        prev_c = np.roll(c_arr, 1)
        prev_c[0] = o_arr[0]
        tr = np.maximum(h_arr - l_arr, np.maximum(np.abs(h_arr - prev_c), np.abs(l_arr - prev_c)))
        atr14 = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy(dtype=np.float64)
        log_r = np.log(np.maximum(c_arr, 1e-9) / np.maximum(prev_c, 1e-9))
        log_r[0] = 0.0
        sd16 = pd.Series(log_r).rolling(16, min_periods=8).std().to_numpy(dtype=np.float64)
        sd96 = pd.Series(log_r).rolling(96, min_periods=24).std().to_numpy(dtype=np.float64)
        vol_s = pd.Series(np.log1p(np.maximum(vol_arr, 0.0)))
        vol_mu = vol_s.shift(1).rolling(48, min_periods=12).mean()
        vol_sd = vol_s.shift(1).rolling(48, min_periods=12).std().clip(lower=1e-6)

        ts_arr_i = df["ts"].to_numpy(dtype=np.int64)
        open_dt = pd.to_datetime(ts_arr_i, unit="s", utc=True)
        close_dt = pd.to_datetime(ts_arr_i + bar_sec, unit="s", utc=True)
        out_df = pd.DataFrame({
            "date_utc": open_dt.strftime("%Y-%m-%d"),
            "time_utc": open_dt.strftime("%H:%M:%S"),
            "timeframe": tf,
            "candle_open_utc": open_dt,
            "candle_close_utc": close_dt,
            "open": o_arr,
            "high": h_arr,
            "low": l_arr,
            "close": c_arr,
            "volume": vol_arr,
            "qvol": df["qvol"].to_numpy(dtype=np.float64),
            "long_liq_usd": df["long_liq_usd"].to_numpy(dtype=np.float64),
            "short_liq_usd": df["short_liq_usd"].to_numpy(dtype=np.float64),
            "total_liq_usd": df["total_liq_usd"].to_numpy(dtype=np.float64),
            "long_z": df["long_z"].to_numpy(dtype=np.float64),
            "short_z": df["short_z"].to_numpy(dtype=np.float64),
            "long_eligible": df["long_eligible"].to_numpy(dtype=bool),
            "short_eligible": df["short_eligible"].to_numpy(dtype=bool),
            "cg_long_liq_usd": df["cg_long_liq_usd"].to_numpy(dtype=np.float64),
            "cg_short_liq_usd": df["cg_short_liq_usd"].to_numpy(dtype=np.float64),
            "cg_long_z": df["cg_long_z"].to_numpy(dtype=np.float64),
            "cg_short_z": df["cg_short_z"].to_numpy(dtype=np.float64),
            "liq_source": df["liq_source"].astype(str),
            "atr14": atr14,
            "atr_pct": atr14 / np.maximum(c_arr, 1e-9),
            "atrp_60": pd.Series(atr14).rolling(60, min_periods=15).rank(pct=True).fillna(0.5).to_numpy(dtype=np.float64),
            "vol_comp": np.where(sd96 > 1e-12, sd16 / sd96, 1.0),
            "vol_z": ((vol_s - vol_mu) / vol_sd).fillna(0.0).to_numpy(dtype=np.float64),
            "ema89": _ema_np(c_arr, 89),
            "ema233": _ema_np(c_arr, 233),
            "h4_ema233": df["h4_ema233"].to_numpy(dtype=np.float64),
            "vwz": _utc_day_vwz(df["ts"].to_numpy(dtype=np.int64), h_arr, l_arr, c_arr, vol_arr),
            "oi_usd": pd.to_numeric(df["oi_usd"], errors="coerce").to_numpy(dtype=np.float64),
            "fund_bp": (pd.to_numeric(df["fr_o"], errors="coerce").fillna(0.0) * 10000.0).to_numpy(dtype=np.float64),
            "top_ls": pd.to_numeric(df["top_ls"], errors="coerce").to_numpy(dtype=np.float64),
            "global_ls": pd.to_numeric(df["global_ls"], errors="coerce").to_numpy(dtype=np.float64),
            "taker_ls": pd.to_numeric(df["taker_ls"], errors="coerce").to_numpy(dtype=np.float64),
            "bv": pd.to_numeric(df["fp_bv"], errors="coerce").to_numpy(dtype=np.float64),
            "sv": pd.to_numeric(df["fp_sv"], errors="coerce").to_numpy(dtype=np.float64),
            "delta": pd.to_numeric(df["fp_delta"], errors="coerce").to_numpy(dtype=np.float64),
        })
        for fc in FP_FLAG_COLS:
            out_df[fc] = df[fc].to_numpy(dtype=bool)
        # Keep raw Unix epoch at the very end for script compatibility (hidden offscreen in viewers like Tad).
        out_df["ts"] = ts_arr_i

        tmp_p = out_p.with_suffix(".parquet.tmp")
        out_df.to_parquet(tmp_p, index=False, compression="zstd")
        tmp_p.replace(out_p)
        tf_meta[tf] = {
            "status": "built",
            "rows": int(len(out_df)),
            "start_utc": datetime.fromtimestamp(int(out_df["ts"].min()), tz=timezone.utc).isoformat(),
            "end_utc": datetime.fromtimestamp(int(out_df["ts"].max()), tz=timezone.utc).isoformat(),
            "size_mb": round(out_p.stat().st_size / 1e6, 2),
            "sha256": _sha256_file(out_p)[:16],
            "nan_long_z_pct": round(float(out_df["long_z"].isna().mean() * 100.0), 2),
            "cg_legend_overlap": ov,
        }
        del df, out_df

    con.close()
    del k1_df, m5_df, fr_df, sub_preds_cache
    gc.collect()
    return {"sym": sym_u, "status": "ok", "tfs": tf_meta, "sec": round(time.perf_counter() - t0, 2)}


def main() -> int:
    ap = argparse.ArgumentParser(description="Build canonical 15M/30M/1H terminal liquidation + Z-score dump.")
    ap.add_argument("--syms", default="ALL33", help="ALL33, DELTA11, or comma-separated symbols.")
    ap.add_argument("--tfs", default="15M,30M,1H", help="Comma-separated timeframes in {15M,30M,1H}.")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--no-cg-live", action="store_true", help="Skip live CoinGlass Legend trailing overlay.")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    raw_s = args.syms.strip().upper()
    syms = list(ALL_33) if raw_s == "ALL33" else (list(DELTA_3K_11) if raw_s == "DELTA11" else [x.strip() for x in raw_s.split(",") if x.strip()])
    tfs = tuple(x.strip().upper() for x in args.tfs.split(",") if x.strip().upper() in TF_CFG)
    if not tfs:
        raise SystemExit("No valid timeframes specified.")

    t0 = time.perf_counter()
    results: list[dict[str, Any]] = []
    if args.workers <= 1 or len(syms) == 1:
        for s in syms:
            r = build_symbol_dump(s, tfs, use_cg_live=not args.no_cg_live, force=args.force)
            results.append(r)
            print(f"[{r['sym']}] {r['status']} ({r['sec']:.1f}s) { {k: v.get('rows') for k, v in r['tfs'].items()} }", flush=True)
    else:
        with ProcessPoolExecutor(max_workers=args.workers) as ex:
            futs = {ex.submit(build_symbol_dump, s, tfs, use_cg_live=not args.no_cg_live, force=args.force): s for s in syms}
            for fut in as_completed(futs):
                r = fut.result()
                results.append(r)
                print(f"[{r['sym']}] {r['status']} ({r['sec']:.1f}s) { {k: v.get('rows') for k, v in r['tfs'].items()} }", flush=True)

    TERMINAL_DUMP_DIR.mkdir(parents=True, exist_ok=True)
    manifest_p = TERMINAL_DUMP_DIR / "manifest.json"
    existing: dict[str, Any] = {}
    if manifest_p.exists():
        try:
            existing = json.loads(manifest_p.read_text(encoding="utf-8")).get("symbols", {})
        except Exception:
            existing = {}
    for r in results:
        if r["tfs"]:
            entry = existing.setdefault(r["sym"], {})
            for tf, info in r["tfs"].items():
                if info.get("status") == "built" or tf not in entry:
                    entry[tf] = info
    manifest = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "score_version": Z2_SCORE_VERSION,
        "liq_model": "synth_liq_orderflow.predict_orderflow_liquidations_multires + cg_legend_live overlay",
        "timeframes": list(tfs),
        "symbols_count": len(existing),
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "symbols": dict(sorted(existing.items())),
    }
    manifest_p.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"DONE: {len(results)} symbols processed in {manifest['elapsed_sec']}s -> {manifest_p}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
