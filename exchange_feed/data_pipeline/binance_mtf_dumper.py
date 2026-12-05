"""Pure Real Binance USD-M Futures Multi-TF Orderflow, Native Klines & 4H Tick-Ladder Pipeline.

Zero synthetic approximations:
  - Native unmodified Binance USD-M Futures klines (`raw/klines/{1M,5M,15M,1H,4H}/<SYM>.parquet`),
    5m Open Interest & L/S metrics (`raw/metrics_5m/full/`), and 8h Funding (`raw/funding_8h/`).
  - Pure `aggTrades` 1m price-bucket archives (`raw/aggtrades_1m_ladder/monthly/<SYM>/` & `daily_tail/`)
    with automated per-UTC-day gap detection and daily archive healing against `raw/klines/1M`.
  - Pure `aggTrades`-derived multi-TF orderflow bars (`5M/`, `15M/`, `1H/`, `2H/`, `4H/`) with
    70% Value Area (`val`, `vah`), `poc`, `tick_size`, zero-auctions, imbalances, Coinglass signals,
    and backward-causal metrics/funding joins (`end_ts` aligned).
  - Exact lossless 4H tick-by-tick price ladder (`4H_tick_ladder/<SYM>/<SYM>_<YYYY>.parquet`)
    preserving full bid/ask trades, coin qty, and USD volume at every `aggTrades` price level.
"""
from __future__ import annotations

import argparse
import concurrent.futures
from datetime import date, datetime, timedelta, timezone
import gc
import io
import json
import os
from pathlib import Path
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from exchange_feed.backtesting.fast_kernels import parallel_build_asset_multi_tf_arrays
from exchange_feed.backtesting.portfolio_engine import _load_funding_arrays, finish_tf_features_df
from exchange_feed.data_pipeline.binance_dumper import compute_adaptive_tick_bucket
from exchange_feed.data_pipeline.history_dumper import aggregate_month_aggtrades
from exchange_feed.data_pipeline.metrics_store import sync_binance_metrics
from historical_data.paths import (
    BINANCE_DIR,
    agg_monthly_dir,
    agg_tail_path,
    funding_path,
    klines_path,
    list_agg_monthly_files,
    list_agg_tail_symbols,
    m1_ohlc_path,
    meta_json_path,
    metrics_full_path,
    orderflow_4h_ladder_dir,
    orderflow_tf_path,
)

VISION_DAILY_BASE = "https://data.binance.vision/data/futures/um/daily"
VISION_MONTHLY_BASE = "https://data.binance.vision/data/futures/um/monthly"
FAPI_BASE = "https://fapi.binance.com"

KLINE_TFS: tuple[tuple[str, int, str], ...] = (
    ("1M", 60, "1m"),
    ("5M", 300, "5m"),
    ("15M", 900, "15m"),
    ("1H", 3600, "1h"),
    ("4H", 14400, "4h"),
)

ORDERFLOW_TF_SPECS: tuple[tuple[str, int, float, float], ...] = (
    ("5M", 300, 2.5, 10.0),
    ("15M", 900, 4.0, 20.0),
    ("1H", 3600, 6.5, 40.0),
    ("2H", 7200, 10.0, 60.0),
    ("4H", 14400, 16.0, 100.0),
)

COMMODITY_LAUNCH_DATES: dict[str, date] = {
    "XAUUSDT": date(2025, 12, 11),
    "XAGUSDT": date(2026, 1, 7),
    "XPTUSDT": date(2026, 1, 30),
    "XPDUSDT": date(2026, 1, 30),
    "COPPERUSDT": date(2026, 3, 6),
    "CLUSDT": date(2026, 4, 1),
}


def discover_symbols(base_dir: Path = BINANCE_DIR) -> list[str]:
    """Return sorted union of known symbols under historical_data/binance_footprint."""
    syms = set(list_agg_tail_symbols(base_dir))
    k1_dir = base_dir / "raw" / "klines" / "1M"
    if k1_dir.is_dir():
        syms.update(p.stem.upper() for p in k1_dir.glob("*.parquet"))
    mon_root = base_dir / "raw" / "aggtrades_1m_ladder" / "monthly"
    if mon_root.is_dir():
        syms.update(d.name.upper() for d in mon_root.iterdir() if d.is_dir())
    return sorted(syms)


def _symbol_start_date(symbol: str, base_dir: Path = BINANCE_DIR) -> date:
    sym = symbol.upper()
    if sym in COMMODITY_LAUNCH_DATES:
        return COMMODITY_LAUNCH_DATES[sym]
    k1_p = klines_path(sym, "1M", base_dir)
    if k1_p.is_file():
        arr = pq.read_table(k1_p, columns=["bar_1m"])["bar_1m"].to_numpy()
        if len(arr):
            return datetime.fromtimestamp(int(arr.min()), tz=timezone.utc).date()
    return date(2021, 1, 1)


def _atomic_write_parquet(df: pd.DataFrame, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.stem}.tmp.{os.getpid()}.parquet")
    pq.write_table(pa.Table.from_pandas(df, preserve_index=False), tmp_path, compression="snappy")
    os.replace(tmp_path, out_path)


def _download_bytes_retry(url: str, timeout: float = 30.0, retries: int = 5) -> bytes | None:
    """Download URL with retry/backoff; returns None strictly on HTTP 404/400."""
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "exchange_feed/2.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 404):
                return None
            last_exc = exc
            retry_after = float(exc.headers.get("Retry-After") or 0.0) if exc.headers else 0.0
            if exc.code in (418, 429) and retry_after > 0:
                time.sleep(min(90.0, retry_after))
                continue
        except Exception as exc:
            last_exc = exc
        if attempt + 1 < retries:
            time.sleep(min(30.0, 2.0 * (2 ** attempt)))
    raise RuntimeError(f"Failed fetching {url} after {retries} retries: {last_exc}")


def _fetch_json_retry(url: str, timeout: float = 15.0, retries: int = 5) -> Any:
    raw = _download_bytes_retry(url, timeout=timeout, retries=retries)
    if raw is None:
        return None
    return json.loads(raw.decode("utf-8"))


def _month_range(start_d: date, end_d: date) -> list[str]:
    y, m = start_d.year, start_d.month
    out: list[str] = []
    while (y, m) <= (end_d.year, end_d.month):
        out.append(f"{y}-{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1
    return out


def _closed_months(start_d: date, today_utc: date) -> list[str]:
    prev_last = date(today_utc.year, today_utc.month, 1) - timedelta(days=1)
    if prev_last < start_d:
        return []
    return _month_range(start_d, prev_last)


# ------------------------------------------------------------------ 1. Native Binance Klines --

_KLINE_COLS = [
    "open_time", "open", "high", "low", "close", "volume",
    "close_time", "quote_volume", "count", "taker_buy_volume",
    "taker_buy_quote_volume", "ignore",
]


def _parse_kline_zip_bytes(raw: bytes, tf_tag: str) -> pd.DataFrame:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        with zf.open(zf.namelist()[0]) as f:
            first = f.readline().decode("utf-8", errors="ignore").lower()
            has_hdr = "open_time" in first
            f.seek(0)
            df = pd.read_csv(
                f,
                header=0 if has_hdr else None,
                names=None if has_hdr else _KLINE_COLS,
                usecols=[
                    "open_time", "open", "high", "low", "close", "volume",
                    "close_time", "quote_volume", "count", "taker_buy_volume",
                    "taker_buy_quote_volume",
                ],
            )
    if df.empty:
        return pd.DataFrame()
    if tf_tag == "1M":
        return pd.DataFrame({
            "bar_1m": (df["open_time"].astype("int64") // 1000).astype("int64"),
            "open": df["open"].astype("float64"),
            "high": df["high"].astype("float64"),
            "low": df["low"].astype("float64"),
            "close": df["close"].astype("float64"),
            "volume": df["volume"].astype("float64"),
            "count": df["count"].astype("int64"),
            "taker_buy_vol": df["taker_buy_volume"].astype("float64"),
        })
    return pd.DataFrame({
        "ts": (df["open_time"].astype("int64") // 1000).astype("int64"),
        "close_ts": ((df["close_time"].astype("int64") + 1) // 1000).astype("int64"),
        "open": df["open"].astype("float64"),
        "high": df["high"].astype("float64"),
        "low": df["low"].astype("float64"),
        "close": df["close"].astype("float64"),
        "volume": df["volume"].astype("float64"),
        "quote_volume": df["quote_volume"].astype("float64"),
        "count": df["count"].astype("int64"),
        "taker_buy_vol": df["taker_buy_volume"].astype("float64"),
        "taker_buy_quote_vol": df["taker_buy_quote_volume"].astype("float64"),
    })


def _fetch_rest_klines_range(symbol: str, itv: str, tf_sec: int, tf_tag: str, start_ms: int, end_ms: int) -> pd.DataFrame:
    rows_all: list[list[Any]] = []
    cur_ms = start_ms
    for _ in range(25):
        if cur_ms >= end_ms - tf_sec * 1000:
            break
        q = urllib.parse.urlencode({"symbol": symbol, "interval": itv, "startTime": cur_ms, "endTime": end_ms, "limit": 1500})
        batch = _fetch_json_retry(f"{FAPI_BASE}/fapi/v1/klines?{q}", timeout=15.0)
        if not isinstance(batch, list) or not batch:
            break
        rows_all.extend(batch)
        last_open = int(batch[-1][0])
        if len(batch) < 1500 or last_open <= cur_ms:
            break
        cur_ms = last_open + tf_sec * 1000
        time.sleep(0.05)

    if not rows_all:
        return pd.DataFrame()
    closed_rows = [r for r in rows_all if int(r[6]) < end_ms - 1000]
    if not closed_rows:
        return pd.DataFrame()
    if tf_tag == "1M":
        return pd.DataFrame({
            "bar_1m": [int(r[0]) // 1000 for r in closed_rows],
            "open": [float(r[1]) for r in closed_rows],
            "high": [float(r[2]) for r in closed_rows],
            "low": [float(r[3]) for r in closed_rows],
            "close": [float(r[4]) for r in closed_rows],
            "volume": [float(r[5]) for r in closed_rows],
            "count": [int(r[8]) for r in closed_rows],
            "taker_buy_vol": [float(r[9]) for r in closed_rows],
        })
    return pd.DataFrame({
        "ts": [int(r[0]) // 1000 for r in closed_rows],
        "close_ts": [(int(r[6]) + 1) // 1000 for r in closed_rows],
        "open": [float(r[1]) for r in closed_rows],
        "high": [float(r[2]) for r in closed_rows],
        "low": [float(r[3]) for r in closed_rows],
        "close": [float(r[4]) for r in closed_rows],
        "volume": [float(r[5]) for r in closed_rows],
        "quote_volume": [float(r[7]) for r in closed_rows],
        "count": [int(r[8]) for r in closed_rows],
        "taker_buy_vol": [float(r[9]) for r in closed_rows],
        "taker_buy_quote_vol": [float(r[10]) for r in closed_rows],
    })


def sync_native_klines(
    symbol: str,
    base_dir: Path = BINANCE_DIR,
    tfs: tuple[tuple[str, int, str], ...] = KLINE_TFS,
    now_dt: datetime | None = None,
    workers: int = 8,
) -> dict[str, dict[str, Any]]:
    """Download/heal complete native unmodified Binance Futures klines across all TFs."""
    sym = symbol.upper()
    cur_dt = now_dt or datetime.now(timezone.utc)
    today_d = cur_dt.date()
    yesterday_d = today_d - timedelta(days=1)
    start_d = _symbol_start_date(sym, base_dir)
    closed_yms = _closed_months(start_d, today_d)
    now_ms = int(cur_dt.timestamp() * 1000)

    summary: dict[str, dict[str, Any]] = {}
    for tf_tag, tf_sec, itv in tfs:
        ts_col = "bar_1m" if tf_tag == "1M" else "ts"
        out_p = klines_path(sym, tf_tag, base_dir, for_write=True)
        existing = pq.read_table(out_p).to_pandas() if out_p.is_file() else pd.DataFrame()
        frames: list[pd.DataFrame] = [existing] if not existing.empty else []

        # Identify which months lack full bar coverage vs full expected bars
        present_days: set[date] = set()
        if not existing.empty:
            day_ints = np.unique(existing[ts_col].to_numpy(dtype=np.int64) // 86400)
            present_days = {datetime.fromtimestamp(int(d) * 86400, tz=timezone.utc).date() for d in day_ints}

        miss_months: list[str] = []
        for ym in closed_yms:
            y_i, m_i = map(int, ym.split("-"))
            m_start = max(start_d, date(y_i, m_i, 1))
            nxt_m = date(y_i + (m_i == 12), 1 if m_i == 12 else m_i + 1, 1) - timedelta(days=1)
            m_end = min(yesterday_d, nxt_m)
            need_days = (m_end - m_start).days + 1
            have_m = sum(1 for d in present_days if m_start <= d <= m_end)
            if have_m < need_days:
                miss_months.append(ym)

        if miss_months:
            def _fetch_m(ym: str) -> pd.DataFrame | None:
                url = f"{VISION_MONTHLY_BASE}/klines/{sym}/{itv}/{sym}-{itv}-{ym}.zip"
                raw = _download_bytes_retry(url, timeout=30.0)
                return _parse_kline_zip_bytes(raw, tf_tag) if raw else None

            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                for df_m in ex.map(_fetch_m, miss_months):
                    if df_m is not None and not df_m.empty:
                        frames.append(df_m)
                        d_ints = np.unique(df_m[ts_col].to_numpy(dtype=np.int64) // 86400)
                        present_days.update(datetime.fromtimestamp(int(d) * 86400, tz=timezone.utc).date() for d in d_ints)

        # Heal any still-missing historical days + current month daily archives up through yesterday
        cur_month_start = date(today_d.year, today_d.month, 1)
        all_expected = set(start_d + timedelta(days=k) for k in range((yesterday_d - start_d).days + 1)) if yesterday_d >= start_d else set()
        miss_days = sorted((all_expected - present_days) | {d for d in (start_d + timedelta(days=k) for k in range((yesterday_d - start_d).days + 1)) if d >= cur_month_start and d not in present_days})
        if miss_days:
            def _fetch_d(d_obj: date) -> pd.DataFrame | None:
                ds = d_obj.strftime("%Y-%m-%d")
                url = f"{VISION_DAILY_BASE}/klines/{sym}/{itv}/{sym}-{itv}-{ds}.zip"
                raw = _download_bytes_retry(url, timeout=20.0)
                return _parse_kline_zip_bytes(raw, tf_tag) if raw else None

            with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(miss_days))) as ex:
                for df_d in ex.map(_fetch_d, miss_days):
                    if df_d is not None and not df_d.empty:
                        frames.append(df_d)

        # Append latest intraday closed bars via FAPI REST from latest saved bar
        max_saved_ts = 0
        for fr in frames:
            if not fr.empty:
                max_saved_ts = max(max_saved_ts, int(fr[ts_col].max()))
        rest_start_ms = max(
            int(datetime(today_d.year, today_d.month, today_d.day, tzinfo=timezone.utc).timestamp() * 1000) - 2 * 86400 * 1000,
            (max_saved_ts + tf_sec) * 1000 if max_saved_ts else int(datetime(start_d.year, start_d.month, start_d.day, tzinfo=timezone.utc).timestamp() * 1000),
        )
        rest_df = _fetch_rest_klines_range(sym, itv, tf_sec, tf_tag, rest_start_ms, now_ms)
        if not rest_df.empty:
            frames.append(rest_df)

        if frames:
            full = (
                pd.concat(frames, ignore_index=True)
                .drop_duplicates(subset=[ts_col], keep="last")
                .sort_values(ts_col)
                .reset_index(drop=True)
            )
            _atomic_write_parquet(full, out_p)
            summary[tf_tag] = {
                "rows": int(len(full)),
                "min_ts": int(full[ts_col].iloc[0]),
                "max_ts": int(full[ts_col].iloc[-1]),
            }
            del full
        del frames
    return summary


# ------------------------------------------------------------ 2. 8h Funding & 5m Metrics --

def sync_funding_and_metrics(symbol: str, base_dir: Path = BINANCE_DIR, now_dt: datetime | None = None) -> dict[str, Any]:
    """Update raw/funding_8h and raw/metrics_5m/{full,tail} up through present."""
    sym = symbol.upper()
    cur_dt = now_dt or datetime.now(timezone.utc)
    today_d = cur_dt.date()
    yesterday_d = today_d - timedelta(days=1)
    start_d = _symbol_start_date(sym, base_dir)

    # Funding 8h
    f_p = funding_path(sym, base_dir, for_write=True)
    f_old = pq.read_table(f_p).to_pandas() if f_p.is_file() else pd.DataFrame()
    f_parts = [f_old] if not f_old.empty else []
    f_max_ts = int(f_old["ts"].max()) if not f_old.empty else 0
    f_min_next_d = datetime.fromtimestamp(max(0, f_max_ts), tz=timezone.utc).date() if f_max_ts else start_d

    for ym in _closed_months(f_min_next_d, today_d):
        raw = _download_bytes_retry(f"{VISION_MONTHLY_BASE}/fundingRate/{sym}/{sym}-fundingRate-{ym}.zip", timeout=15.0)
        if not raw:
            continue
        with zipfile.ZipFile(io.BytesIO(raw)) as zf, zf.open(zf.namelist()[0]) as f:
            first = f.readline().decode("utf-8", errors="ignore").lower()
            has_hdr = "calc_time" in first or "funding" in first
            f.seek(0)
            df = pd.read_csv(f, header=0 if has_hdr else None, names=None if has_hdr else ["calc_time", "funding_interval_hours", "last_funding_rate"])
        df.columns = [str(c).strip() for c in df.columns]
        tc = "calc_time" if "calc_time" in df.columns else df.columns[0]
        rc = "last_funding_rate" if "last_funding_rate" in df.columns else df.columns[-1]
        f_parts.append(pd.DataFrame({"ts": (df[tc].astype("int64") // 1000).astype("int64"), "funding_rate": df[rc].astype("float64")}))

    # Recent FAPI /fapi/v1/fundingRate tail
    rest_start_ms = max(
        int(datetime(start_d.year, start_d.month, start_d.day, tzinfo=timezone.utc).timestamp() * 1000),
        (max((int(p["ts"].max()) for p in f_parts if not p.empty), default=0) - 86400) * 1000,
    )
    q = urllib.parse.urlencode({"symbol": sym, "startTime": rest_start_ms, "limit": 1000})
    f_json = _fetch_json_retry(f"{FAPI_BASE}/fapi/v1/fundingRate?{q}", timeout=12.0)
    if isinstance(f_json, list) and f_json:
        f_parts.append(pd.DataFrame({
            "ts": [int(r["fundingTime"]) // 1000 for r in f_json],
            "funding_rate": [float(r["fundingRate"]) for r in f_json],
        }))
    if f_parts:
        f_full = pd.concat(f_parts, ignore_index=True).drop_duplicates("ts", keep="last").sort_values("ts").reset_index(drop=True)
        _atomic_write_parquet(f_full, f_p)
        f_max_out = int(f_full["ts"].iloc[-1])
        f_rows = int(len(f_full))
    else:
        f_max_out, f_rows = 0, 0

    # Metrics 5m full + tail
    m_p = metrics_full_path(sym, base_dir, for_write=True)
    m_old = pq.read_table(m_p).to_pandas() if m_p.is_file() else pd.DataFrame()
    m_parts = [m_old] if not m_old.empty else []
    have_m_days: set[date] = set()
    if not m_old.empty:
        d_arr = np.unique(m_old["ts"].to_numpy(dtype=np.int64) // 86400)
        have_m_days = {datetime.fromtimestamp(int(d) * 86400, tz=timezone.utc).date() for d in d_arr}
    m_floor = max(start_d, date(2021, 12, 1))
    if len(m_old) >= 1000 and have_m_days:
        m_floor = max(m_floor, max(have_m_days) - timedelta(days=5))
    miss_m_days = [d for d in (m_floor + timedelta(days=k) for k in range((yesterday_d - m_floor).days + 1)) if d not in have_m_days] if yesterday_d >= m_floor else []
    if miss_m_days:
        def _fetch_m5(d_obj: date) -> pd.DataFrame | None:
            ds = d_obj.strftime("%Y-%m-%d")
            raw = _download_bytes_retry(f"{VISION_DAILY_BASE}/metrics/{sym}/{sym}-metrics-{ds}.zip", timeout=15.0)
            if not raw:
                return None
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                df = pd.read_csv(zf.open(zf.namelist()[0]))
            if df.empty:
                return None
            ts = (pd.to_datetime(df["create_time"], utc=True) - pd.Timestamp("1970-01-01", tz="UTC")).dt.total_seconds().astype("int64")
            return pd.DataFrame({
                "ts": ts,
                "oi_coin": pd.to_numeric(df["sum_open_interest"], errors="coerce"),
                "oi_usd": pd.to_numeric(df["sum_open_interest_value"], errors="coerce"),
                "top_ls": pd.to_numeric(df["sum_toptrader_long_short_ratio"], errors="coerce"),
                "global_ls": pd.to_numeric(df["count_long_short_ratio"], errors="coerce"),
                "taker_ls": pd.to_numeric(df["sum_taker_long_short_vol_ratio"], errors="coerce"),
            })

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(10, len(miss_m_days))) as ex:
            for res in ex.map(_fetch_m5, miss_m_days):
                if res is not None and not res.empty:
                    m_parts.append(res)

    # Refresh rolling 5m tail via metrics_store & overlay today's 5m points into metrics_5m_full
    try:
        tail_n = sync_binance_metrics(sym, days=3, data_dir=base_dir)
    except Exception:
        tail_n = 0
    if tail_n > 0:
        from exchange_feed.data_pipeline.metrics_store import load_metrics_df
        t_df = load_metrics_df(sym, data_dir=base_dir)
        if not t_df.empty:
            m_parts.append(pd.DataFrame({
                "ts": t_df["ts"].astype("int64"),
                "oi_coin": pd.to_numeric(t_df["oi_btc"], errors="coerce"),
                "oi_usd": pd.to_numeric(t_df["oi_usd"], errors="coerce"),
                "top_ls": pd.to_numeric(t_df["top_ls"], errors="coerce"),
                "global_ls": pd.to_numeric(t_df["global_ls"], errors="coerce"),
                "taker_ls": pd.to_numeric(t_df["taker_ls"], errors="coerce"),
            }))

    if m_parts:
        m_full = pd.concat(m_parts, ignore_index=True).drop_duplicates("ts", keep="last").sort_values("ts").reset_index(drop=True)
        _atomic_write_parquet(m_full, m_p)
        m_rows, m_max_out = int(len(m_full)), int(m_full["ts"].iloc[-1])
    else:
        m_rows, m_max_out = 0, 0
    return {"funding_rows": f_rows, "funding_max_ts": f_max_out, "metrics_rows": m_rows, "metrics_max_ts": m_max_out}


# ---------------------------------------------- 3. Pure aggTrades Archives & Day-Gap Healing --

def _infer_month_tick_bucket(symbol: str, ym: str, month_path: Path, k1_median_px: float | None = None) -> float | None:
    sym = symbol.upper()
    if sym == "BTCUSDT":
        yr = int(ym.split("-")[0])
        return 2.5 if yr <= 2023 else 5.0
    if month_path.is_file():
        pb = pq.read_table(month_path, columns=["price_bucket"])["price_bucket"].to_numpy()
        if len(pb) > 1:
            diffs = np.diff(np.unique(pb))
            pos = diffs[diffs > 1e-9]
            if len(pos):
                return float(round(float(np.min(pos)), 10))
    if k1_median_px and k1_median_px > 0:
        return compute_adaptive_tick_bucket(k1_median_px)
    return None


def _aggregate_day_zip_retry(symbol: str, d_str: str, tick_bucket: float | None = None) -> pd.DataFrame | None:
    url = f"{VISION_DAILY_BASE}/aggTrades/{symbol}/{symbol}-aggTrades-{d_str}.zip"
    raw = _download_bytes_retry(url, timeout=45.0, retries=5)
    if raw is None:
        return None
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        csv_name = zf.namelist()[0]
        with zf.open(csv_name) as f:
            first_line = f.readline().decode("utf-8", errors="ignore").strip()
            has_header = first_line.startswith("agg_trade_id")
            f.seek(0)
            df = pd.read_csv(
                f,
                header=0 if has_header else None,
                names=None if has_header else [
                    "agg_trade_id", "price", "quantity", "first_trade_id",
                    "last_trade_id", "transact_time", "is_buyer_maker",
                ],
                usecols=["price", "quantity", "first_trade_id", "last_trade_id", "transact_time", "is_buyer_maker"],
                dtype={"price": "float64", "quantity": "float64", "first_trade_id": "int64", "last_trade_id": "int64", "transact_time": "int64"},
            )
    if df.empty:
        return pd.DataFrame()
    df["bar_1m"] = (df["transact_time"] // 60000) * 60
    df["usd"] = df["price"] * df["quantity"]
    df["trades"] = (df["last_trade_id"] - df["first_trade_id"] + 1).clip(lower=1)
    is_maker = df["is_buyer_maker"].astype(str).str.lower().isin(["true", "1"]) if df["is_buyer_maker"].dtype != bool else df["is_buyer_maker"]
    df["is_buy"] = ~is_maker
    eff_bucket = float(tick_bucket) if (tick_bucket is not None and tick_bucket > 0) else (
        5.0 if symbol.upper() == "BTCUSDT" else compute_adaptive_tick_bucket(float(df["price"].median()))
    )
    df["price_bucket"] = np.floor(df["price"] / eff_bucket) * eff_bucket
    ohlc = df.sort_values("transact_time").groupby("bar_1m", as_index=False).agg(
        open=("price", "first"), high=("price", "max"), low=("price", "min"), close=("price", "last")
    )
    df["buy_trades"] = df["trades"].where(df["is_buy"], 0)
    df["sell_trades"] = df["trades"].where(~df["is_buy"], 0)
    df["buy_qty"] = df["quantity"].where(df["is_buy"], 0.0)
    df["sell_qty"] = df["quantity"].where(~df["is_buy"], 0.0)
    df["buy_usd"] = df["usd"].where(df["is_buy"], 0.0)
    df["sell_usd"] = df["usd"].where(~df["is_buy"], 0.0)
    cells = df.groupby(["bar_1m", "price_bucket"], as_index=False).agg(
        buy_trades=("buy_trades", "sum"), sell_trades=("sell_trades", "sum"),
        buy_qty=("buy_qty", "sum"), sell_qty=("sell_qty", "sum"),
        buy_usd=("buy_usd", "sum"), sell_usd=("sell_usd", "sum"),
    )
    merged = cells.merge(ohlc, on="bar_1m", how="left")
    merged["symbol"] = symbol
    return merged.sort_values(["bar_1m", "price_bucket"]).reset_index(drop=True)


def sync_aggtrades_and_repair(
    symbol: str,
    base_dir: Path = BINANCE_DIR,
    now_dt: datetime | None = None,
    workers: int = 3,
    tail_keep_days: int = 21,
) -> dict[str, Any]:
    """Ensure pure Binance aggTrades monthly + daily_tail archives are complete & day-repaired through yesterday UTC."""
    sym = symbol.upper()
    cur_dt = now_dt or datetime.now(timezone.utc)
    today_d = cur_dt.date()
    yesterday_d = today_d - timedelta(days=1)
    start_d = _symbol_start_date(sym, base_dir)
    closed_yms = _closed_months(start_d, today_d)
    mon_dir = agg_monthly_dir(sym, base_dir, for_write=True)

    # 1. Download missing closed monthly zips (2021-01..prev_month)
    miss_yms = [ym for ym in closed_yms if not (mon_dir / f"{sym}_{ym}.parquet").is_file() or (mon_dir / f"{sym}_{ym}.parquet").stat().st_size <= 100_000]
    if miss_yms:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {}
            for ym in reversed(miss_yms):
                tb = (2.5 if int(ym[:4]) <= 2023 else 5.0) if sym == "BTCUSDT" else None
                futs[ex.submit(aggregate_month_aggtrades, sym, ym, mon_dir, tb)] = ym
            for fut in concurrent.futures.as_completed(futs):
                fut.result()

    # 2. Check UTC day completeness vs raw/klines/1M (volume > 0) for closed months -> heal missing days via daily/aggTrades
    k1_p = klines_path(sym, "1M", base_dir)
    k1_tbl = pq.read_table(k1_p, columns=["bar_1m", "volume", "close"]).to_pandas()
    k1_nz = k1_tbl[k1_tbl["volume"] > 0]
    prev_m_end = date(today_d.year, today_d.month, 1) - timedelta(days=1)
    expected_mon_days = {
        datetime.fromtimestamp(int(d) * 86400, tz=timezone.utc).date()
        for d in np.unique(k1_nz["bar_1m"].to_numpy(dtype=np.int64) // 86400)
        if datetime.fromtimestamp(int(d) * 86400, tz=timezone.utc).date() <= prev_m_end
    }
    have_mon_days: set[date] = set()
    for mf in list_agg_monthly_files(sym, base_dir):
        ts_a = pq.read_table(mf, columns=["bar_1m"])["bar_1m"].to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
        if len(ts_a):
            have_mon_days.update(datetime.fromtimestamp(int(d) * 86400, tz=timezone.utc).date() for d in np.unique(ts_a // 86400))

    miss_mon_days = sorted(expected_mon_days - have_mon_days)
    unrecoverable_404: list[str] = []
    if miss_mon_days:
        by_ym: dict[str, list[date]] = {}
        for d_obj in miss_mon_days:
            by_ym.setdefault(d_obj.strftime("%Y-%m"), []).append(d_obj)
        for ym, d_list in sorted(by_ym.items()):
            mf_p = mon_dir / f"{sym}_{ym}.parquet"
            med_px = float(k1_nz["close"].median()) if not k1_nz.empty else None
            tb = _infer_month_tick_bucket(sym, ym, mf_p, k1_median_px=med_px)
            day_frames: list[pd.DataFrame] = []
            for d_obj in d_list:
                ds = d_obj.strftime("%Y-%m-%d")
                ddf = _aggregate_day_zip_retry(sym, ds, tick_bucket=tb)
                if ddf is None:
                    unrecoverable_404.append(ds)
                elif not ddf.empty:
                    day_frames.append(ddf)
            if day_frames:
                existing_m = pq.read_table(mf_p).to_pandas() if mf_p.is_file() else pd.DataFrame()
                merged_m = (
                    pd.concat([existing_m] + day_frames, ignore_index=True)
                    .drop_duplicates(subset=["bar_1m", "price_bucket"], keep="last")
                    .sort_values(["bar_1m", "price_bucket"])
                    .reset_index(drop=True)
                )
                _atomic_write_parquet(merged_m, mf_p)
                del merged_m, existing_m

    # 3. Ensure contiguous open-month daily_tail through yesterday_d (plus rolling tail_keep_days overlap)
    tail_p = agg_tail_path(sym, base_dir, for_write=True)
    tail_read = agg_tail_path(sym, base_dir)
    old_tail = pq.read_table(tail_read).to_pandas() if tail_read.is_file() else pd.DataFrame()
    min_keep_ts = int(datetime.combine(today_d - timedelta(days=tail_keep_days), datetime.min.time(), tzinfo=timezone.utc).timestamp())
    if not old_tail.empty:
        old_tail = old_tail[old_tail["bar_1m"] >= min_keep_ts].copy()
    have_tail_days: set[date] = set()
    if not old_tail.empty:
        t_ints = np.unique(old_tail["bar_1m"].to_numpy(dtype=np.int64) // 86400)
        have_tail_days = {datetime.fromtimestamp(int(d) * 86400, tz=timezone.utc).date() for d in t_ints}

    cur_m_start = date(today_d.year, today_d.month, 1)
    tail_need_days = [
        cur_m_start + timedelta(days=k)
        for k in range((yesterday_d - cur_m_start).days + 1)
        if (cur_m_start + timedelta(days=k)) not in have_tail_days and (cur_m_start + timedelta(days=k)) >= start_d
    ] if yesterday_d >= cur_m_start else []

    tb_tail = 5.0 if sym == "BTCUSDT" else _infer_month_tick_bucket(
        sym, today_d.strftime("%Y-%m"), tail_read, k1_median_px=float(k1_nz["close"].tail(5000).median()) if not k1_nz.empty else None
    )
    tail_parts = [old_tail] if not old_tail.empty else []
    if tail_need_days:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(tail_need_days))) as ex:
            futs = {ex.submit(_aggregate_day_zip_retry, sym, d.strftime("%Y-%m-%d"), tb_tail): d for d in tail_need_days}
            for fut in concurrent.futures.as_completed(futs):
                d_obj = futs[fut]
                res = fut.result()
                if res is None:
                    unrecoverable_404.append(d_obj.strftime("%Y-%m-%d"))
                elif not res.empty:
                    tail_parts.append(res)

    if tail_parts:
        new_tail = (
            pd.concat(tail_parts, ignore_index=True)
            .drop_duplicates(subset=["bar_1m", "price_bucket"], keep="last")
            .sort_values(["bar_1m", "price_bucket"])
            .reset_index(drop=True)
        )
        _atomic_write_parquet(new_tail, tail_p)
        tail_max_ts = int(new_tail["bar_1m"].max())
    else:
        tail_max_ts = 0

    return {
        "monthly_files": len(list_agg_monthly_files(sym, base_dir)),
        "repaired_hist_days": len(miss_mon_days) - len([d for d in unrecoverable_404 if d <= prev_m_end.strftime("%Y-%m-%d")]),
        "tail_days_added": len(tail_need_days),
        "tail_max_ts": tail_max_ts,
        "unrecoverable_404_days": sorted(unrecoverable_404),
    }


# ------------------------------------ 4. Build Pure 5M/15M/1H/2H/4H Orderflow & 4H Tick Ladders --

def _attach_causal_metrics_and_funding(
    gf: pd.DataFrame,
    f_ts: np.ndarray,
    f_rt: np.ndarray,
    m5_df: pd.DataFrame | None,
) -> pd.DataFrame:
    if len(f_ts) > 0:
        idx_f = np.searchsorted(f_ts, gf["end_ts"].to_numpy(dtype=np.int64), side="right") - 1
        gf["fund_bp"] = np.where(idx_f >= 0, f_rt[np.maximum(0, idx_f)] * 10000.0, 0.0)
    else:
        gf["fund_bp"] = 0.0

    if m5_df is not None and not m5_df.empty:
        gf = pd.merge_asof(
            gf.sort_values("end_ts"),
            m5_df.rename(columns={"ts": "_m5_ts"}),
            left_on="end_ts",
            right_on="_m5_ts",
            direction="backward",
        ).drop(columns=["_m5_ts"])
    else:
        for c in ("oi_coin", "oi_usd", "top_ls", "global_ls", "taker_ls"):
            gf[c] = np.nan
    return gf.sort_values("ts").reset_index(drop=True)


def build_pure_mtf_and_4h_ladder(
    symbol: str,
    base_dir: Path = BINANCE_DIR,
    adaptive_tick: bool = True,
    workers: int = 4,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Build pure aggTrades-derived 5M, 15M, 1H, 2H, 4H orderflow bars + yearly 4H_tick_ladder."""
    sym = symbol.upper()
    cur_dt = now_dt or datetime.now(timezone.utc)
    yesterday_d = cur_dt.date() - timedelta(days=1)
    agg_cutoff_end = int(datetime.combine(yesterday_d + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc).timestamp())

    monthly_paths = list_agg_monthly_files(sym, base_dir)
    tail_p = agg_tail_path(sym, base_dir)
    if not monthly_paths and not tail_p.is_file():
        raise FileNotFoundError(f"Missing aggTrades archives for {sym}")

    m1_dict, tf_arrays, ladder_pl = parallel_build_asset_multi_tf_arrays(
        [str(p) for p in monthly_paths],
        str(tail_p) if tail_p.is_file() else None,
        tf_specs=ORDERFLOW_TF_SPECS,
        adaptive_tick=adaptive_tick,
        max_workers=workers,
        build_4h_ladder=True,
        include_va=True,
    )

    # Trim m1 & TF frames strictly at agg_cutoff_end (and keep only fully closed TF bars)
    m1_df = pd.DataFrame(m1_dict)
    m1_df = m1_df[m1_df["bar_1m"] < agg_cutoff_end].sort_values("bar_1m").reset_index(drop=True)
    m1_max_end = (int(m1_df["bar_1m"].iloc[-1]) + 60) if not m1_df.empty else agg_cutoff_end

    f_ts, f_rt = _load_funding_arrays(sym, data_dir=base_dir)
    m5_p = metrics_full_path(sym, base_dir)
    m5_df = (
        pq.read_table(m5_p, columns=["ts", "oi_coin", "oi_usd", "top_ls", "global_ls", "taker_ls"]).to_pandas().sort_values("ts")
        if m5_p.is_file() else None
    )

    tf_stats: dict[str, Any] = {}
    for tf_tag, tf_sec, _, _ in ORDERFLOW_TF_SPECS:
        gf = finish_tf_features_df(tf_arrays[tf_tag])
        gf = gf[gf["end_ts"] <= min(agg_cutoff_end, m1_max_end)].reset_index(drop=True)
        gf = _attach_causal_metrics_and_funding(gf, f_ts, f_rt, m5_df)

        # Native kline conservation audit where native kline exists
        k_p = klines_path(sym, tf_tag, base_dir)
        vol_ratio = None
        ohlc_max_diff = None
        if k_p.is_file() and not gf.empty:
            kdf = pq.read_table(k_p, columns=["ts", "open", "high", "low", "close", "volume"]).to_pandas()
            m = gf[["ts", "o", "h", "l", "c", "v"]].merge(kdf, on="ts", how="inner")
            if not m.empty:
                kv_sum = float(m["volume"].sum())
                vol_ratio = round(float(m["v"].sum()) / kv_sum, 6) if kv_sum > 0 else 1.0
                ohlc_max_diff = float(max(
                    (m["o"] - m["open"]).abs().max(),
                    (m["h"] - m["high"]).abs().max(),
                    (m["l"] - m["low"]).abs().max(),
                    (m["c"] - m["close"]).abs().max(),
                ))

        out_p = orderflow_tf_path(sym, tf_tag, base_dir, for_write=True)
        _atomic_write_parquet(gf, out_p)
        tf_stats[tf_tag] = {
            "rows": int(len(gf)),
            "min_ts": int(gf["ts"].iloc[0]) if not gf.empty else 0,
            "max_ts": int(gf["ts"].iloc[-1]) if not gf.empty else 0,
            "nan_ohlc": int(gf[["o", "h", "l", "c", "v"]].isna().sum().sum()),
            "vol_ratio_vs_kline": vol_ratio,
            "ohlc_max_diff_vs_kline": ohlc_max_diff,
        }
        del gf

    # Save derived 1m OHLC & write portfolio_engine-compatible signature JSON
    _atomic_write_parquet(m1_df, m1_ohlc_path(sym, base_dir, for_write=True))
    k1_p = klines_path(sym, "1M", base_dir)
    f_raw_p = funding_path(sym, base_dir)
    sig = {
        "m_cnt": len(monthly_paths),
        "m_bytes": sum(p.stat().st_size for p in monthly_paths),
        "m_mtime": max((p.stat().st_mtime_ns for p in monthly_paths), default=0),
        "a_size": tail_p.stat().st_size if tail_p.is_file() else 0,
        "a_mtime": tail_p.stat().st_mtime_ns if tail_p.is_file() else 0,
        "k_size": k1_p.stat().st_size if k1_p.is_file() else 0,
        "k_mtime": k1_p.stat().st_mtime_ns if k1_p.is_file() else 0,
        "f_size": f_raw_p.stat().st_size if f_raw_p.is_file() else 0,
        "adaptive": int(adaptive_tick),
        "ver": 3,
    }
    meta_json_path(sym, base_dir, for_write=True).write_text(json.dumps(sig), encoding="utf-8")

    # Partition & write exact lossless 4H_tick_ladder/<SYM>/<SYM>_<YYYY>.parquet
    ladder_stats: dict[str, Any] = {"years": 0, "total_cells": 0}
    if ladder_pl is not None and len(ladder_pl) > 0:
        lad_df = ladder_pl.to_pandas()
        lad_df = lad_df[lad_df["ts"] + 14400 <= min(agg_cutoff_end, m1_max_end)].sort_values(["ts", "price_bucket"]).reset_index(drop=True)
        lad_dir = orderflow_4h_ladder_dir(sym, base_dir, for_write=True)
        years = pd.to_datetime(lad_df["ts"], unit="s", utc=True).dt.year
        lad_df = lad_df.assign(_yr=years)
        written_yrs: list[int] = []
        for yr, grp in lad_df.groupby("_yr", sort=True):
            yr_i = int(yr)
            sub = grp.drop(columns=["_yr"]).reset_index(drop=True)
            _atomic_write_parquet(sub, lad_dir / f"{sym}_{yr_i}.parquet")
            written_yrs.append(yr_i)
        ladder_stats = {"years": len(written_yrs), "year_list": written_yrs, "total_cells": int(len(lad_df))}
        del lad_df

    del tf_arrays, ladder_pl, m1_df, m5_df
    pa.default_memory_pool().release_unused()
    gc.collect()
    return {"symbol": sym, "tfs": tf_stats, "ladder_4h": ladder_stats}


def run_symbol_pipeline(
    symbol: str,
    base_dir: Path = BINANCE_DIR,
    workers: int = 4,
    skip_download: bool = False,
) -> dict[str, Any]:
    sym = symbol.upper()
    now_dt = datetime.now(timezone.utc)
    res: dict[str, Any] = {"symbol": sym, "updated_utc": now_dt.isoformat()}
    if not skip_download:
        res["native_klines"] = sync_native_klines(sym, base_dir=base_dir, now_dt=now_dt, workers=max(4, workers))
        print(f"  [{sym}] native klines synced (1M={res['native_klines'].get('1M', {}).get('rows', 0):,})", flush=True)
        res["funding_metrics"] = sync_funding_and_metrics(sym, base_dir=base_dir, now_dt=now_dt)
        print(f"  [{sym}] funding={res['funding_metrics']['funding_rows']:,} metrics={res['funding_metrics']['metrics_rows']:,}", flush=True)
        res["aggtrades_archive"] = sync_aggtrades_and_repair(sym, base_dir=base_dir, now_dt=now_dt, workers=min(4, workers))
        print(f"  [{sym}] aggTrades monthly={res['aggtrades_archive']['monthly_files']} repaired_hist={res['aggtrades_archive']['repaired_hist_days']} tail_added={res['aggtrades_archive']['tail_days_added']} 404={res['aggtrades_archive']['unrecoverable_404_days']}", flush=True)
    res["orderflow_build"] = build_pure_mtf_and_4h_ladder(sym, base_dir=base_dir, workers=min(4, workers), now_dt=now_dt)
    return res


def run_universe_pipeline(
    symbols: list[str] | None = None,
    base_dir: Path = BINANCE_DIR,
    workers: int = 4,
    skip_download: bool = False,
) -> dict[str, Any]:
    syms = [s.upper() for s in symbols] if symbols else discover_symbols(base_dir)
    manifest_p = base_dir / "manifest.json"
    manifest: dict[str, Any] = json.loads(manifest_p.read_text(encoding="utf-8")) if manifest_p.is_file() else {"symbols": {}}
    manifest.setdefault("symbols", {})

    for idx, sym in enumerate(syms, 1):
        t0 = time.time()
        print(f"\n[{idx}/{len(syms)}] === {sym} ===", flush=True)
        entry = run_symbol_pipeline(sym, base_dir=base_dir, workers=workers, skip_download=skip_download)
        manifest["symbols"][sym] = entry
        manifest["updated_utc"] = datetime.now(timezone.utc).isoformat()
        manifest["symbol_count"] = len(manifest["symbols"])
        manifest_p.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        print(
            f"[{idx}/{len(syms)}] {sym} DONE in {time.time() - t0:.1f}s | "
            f"5M={entry['orderflow_build']['tfs']['5M']['rows']:,} "
            f"15M={entry['orderflow_build']['tfs']['15M']['rows']:,} "
            f"1H={entry['orderflow_build']['tfs']['1H']['rows']:,} "
            f"4H={entry['orderflow_build']['tfs']['4H']['rows']:,} "
            f"4H_ladder={entry['orderflow_build']['ladder_4h']['total_cells']:,}",
            flush=True,
        )
    return manifest


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Pure Binance Multi-TF Klines + aggTrades Orderflow + 4H Tick-Ladder Dumper")
    ap.add_argument("--symbols", default="", help="Comma-separated symbol list (default: all 33 in binance_footprint)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--skip-download", action="store_true", help="Skip Vision/REST sync; rebuild MTF + 4H ladder from local archives only")
    args = ap.parse_args()
    sym_list = [s.strip().upper() for s in args.symbols.split(",") if s.strip()] or None
    run_universe_pipeline(symbols=sym_list, workers=args.workers, skip_download=args.skip_download)
