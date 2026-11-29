#!/usr/bin/env python3
"""
inhouse_liq_engine.py — In-House Historical & Live Liquidation Heatmap Engine
Reverse-engineered and calibrated against CoinGlass Model 1/2/3 & CoinGlass Legend.

Pure exchange-direct inputs (Binance USDT-M Klines + Open Interest History + Orderbook Depth)
with zero dependency on CoinGlass APIs. Supports:
  - Model 1: High-leverage intraday clusters (100x +-1%, 50x +-2%, 25x +-4%)
  - Model 2: Coarse broad-depth clusters (100x..12.5x, ~2.15x wider bin step)
  - Model 3: High-cadence structural uninflated OI clusters (50x..10x)
  - Legend Walls & Key Levels extraction + Volatility/Leverage survival telemetry
  - Empirical benchmark mode against archived CoinGlass raw grids & SOL Legend screenshot
"""

from __future__ import annotations

import argparse
import json
import math
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np


_HTTP_LOCK = threading.Lock()
_HTTP_CACHE: Dict[str, Tuple[float, Any]] = {}
_HTTP_SEM = threading.Semaphore(2)


# Exact CoinGlass window cadence & bar counts extracted from Model 1 JS
RANGE_SPECS: Dict[str, Tuple[str, int, int]] = {
    "12h": ("5m", 5, 144),
    "24h": ("5m", 5, 288),
    "48h": ("15m", 15, 192),
    "3d": ("15m", 15, 288),
    "7d": ("30m", 30, 336),
    "14d": ("30m", 30, 672),
    "30d": ("2h", 120, 360),
}

TF_MINUTES: Dict[str, int] = {
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "1h": 60,
    "2h": 120,
    "4h": 240,
    "1d": 1440,
}

WINDOW_DAYS: Dict[str, float] = {
    "12h": 0.5,
    "24h": 1.0,
    "1d": 1.0,
    "3d": 3.0,
    "5d": 5.0,
    "7d": 7.0,
    "14d": 14.0,
    "30d": 30.0,
    "1m": 30.0,
    "90d": 90.0,
    "3m": 90.0,
    "180d": 180.0,
    "6m": 180.0,
    "ytd": -1.0,
    "1y": 365.0,
    "all": -2.0,
}

HIST_FOOTPRINT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "historical_data",
    "binance_footprint",
)

# Reverse-engineered Model 1/2/3 leverage ladders: (leverage, pct_offset, long_w, short_w)
MODEL_SPECS: Dict[int, Dict[str, Any]] = {
    1: {
        "name": "Model 1 (Intraday High-Leverage)",
        "tiers": [(100, 0.01, 4.0), (50, 0.02, 2.0), (25, 0.04, 1.0)],
        "step_ratio": 0.00075,   # ~0.075% base bin width on 5m/24h, scales with window span
        "oi_scale": 3.93,        # Empirically calibrated against R855 (corr=0.77 with dOI)
        "doi_pct_thresh": 0.00034,  # 3.4 bps of OI per 5m bar (100% recall on R855+R836)
        "max_rows": 160,
        "min_rows": 115,
    },
    2: {
        "name": "Model 2 (Coarse Mid-Horizon)",
        "tiers": [(100, 0.01, 3.5), (50, 0.02, 2.5), (25, 0.04, 1.8), (12, 0.08, 1.0)],
        "step_ratio": 0.00165,   # ~2.2x Model 1 bin width (matches m2 vs m1 step ratio 2.17x)
        "oi_scale": 5.65,        # ~1.44x Model 1 dollar height on BTC 3d
        "doi_pct_thresh": 0.00034,
        "max_rows": 95,
        "min_rows": 65,
    },
    3: {
        "name": "Model 3 (Structural Uninflated OI)",
        "tiers": [(50, 0.02, 2.0), (25, 0.04, 2.0), (10, 0.10, 1.0)],
        "step_ratio": 0.00110,   # Structural bucket step (~72.7 on BTC, ~0.087 on SOL)
        "oi_scale": 0.43,        # ~0.11x Model 1 uninflated OI scaling (matches BTC m3 $270M vs $2.48B)
        "doi_pct_thresh": 0.00034,
        "max_rows": 140,
        "min_rows": 95,
    },
}


_FAPI_BACKOFF_UNTIL: float = 0.0


def _http_get_json(url: str, timeout: float = 10.0, ttl_s: float = 20.0) -> Any:
    global _FAPI_BACKOFF_UNTIL
    now = time.time()
    with _HTTP_LOCK:
        hit = _HTTP_CACHE.get(url)
        if hit and (now - hit[0]) < ttl_s:
            return hit[1]
        if now < _FAPI_BACKOFF_UNTIL:
            if hit:
                return hit[1]
            raise urllib.error.HTTPError(url, 429, "Circuit-breaker cooldown active", {}, None)
    last_err: Optional[Exception] = None
    for attempt in range(4):
        try:
            with _HTTP_SEM:
                req = urllib.request.Request(url, headers={"User-Agent": "TradingStrategies-InHouseLiq/1.0"})
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            with _HTTP_LOCK:
                if len(_HTTP_CACHE) > 256:
                    oldest = min(_HTTP_CACHE.items(), key=lambda kv: kv[1][0])[0]
                    _HTTP_CACHE.pop(oldest, None)
                _HTTP_CACHE[url] = (time.time(), data)
            return data
        except urllib.error.HTTPError as err:
            last_err = err
            if err.code in (418, 429):
                ra = err.headers.get("Retry-After") if err.headers else None
                cd = float(ra) if (ra and ra.isdigit()) else (90.0 if err.code == 418 else 30.0)
                _FAPI_BACKOFF_UNTIL = max(_FAPI_BACKOFF_UNTIL, time.time() + min(cd, 180.0))
                with _HTTP_LOCK:
                    stale = _HTTP_CACHE.get(url)
                if stale:
                    return stale[1]
                raise
            if err.code in (503, 502) and attempt < 3:
                delay = 0.7 * (2 ** attempt)
                time.sleep(min(delay, 4.0))
                continue
            raise
        except Exception as err:
            last_err = err
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
                continue
            raise
    if last_err is not None:
        raise last_err
    raise RuntimeError("HTTP fetch failed")


def _binance_symbol(sym: str) -> str:
    s = sym.upper().strip()
    if s.endswith("USDT"):
        return s
    return f"{s}USDT"


def fetch_binance_klines(
    symbol: str,
    interval: str,
    limit: int,
    start_ms: Optional[int] = None,
    end_ms: Optional[int] = None,
) -> List[Dict[str, float]]:
    """Fetch paginated Binance USDT-M perp klines."""
    bsym = _binance_symbol(symbol)
    orig_start, orig_end = start_ms, end_ms
    out: List[Dict[str, float]] = []
    cur_start, cur_end = start_ms, end_ms
    rem = limit
    while rem > 0:
        batch = min(1000, rem)
        q = f"https://fapi.binance.com/fapi/v1/klines?symbol={bsym}&interval={interval}&limit={batch}"
        if cur_start is not None and cur_end is None:
            q += f"&startTime={cur_start}"
        if cur_end is not None:
            q += f"&endTime={cur_end}"
        rows = _http_get_json(q)
        if not rows:
            break
        parsed = [
            {
                "ts": int(r[0]) // 1000,
                "o": float(r[1]),
                "h": float(r[2]),
                "l": float(r[3]),
                "c": float(r[4]),
                "vol_base": float(r[5]),
                "qvol": float(r[7]),
                "taker_buy_qvol": float(r[10]),
            }
            for r in rows
        ]
        out = parsed + out if cur_end is not None else out + parsed
        rem -= len(rows)
        if len(rows) < batch:
            break
        if cur_end is not None:
            cur_end = int(rows[0][0]) - 1
            if cur_start is not None and cur_end < cur_start:
                break
        else:
            cur_start = int(rows[-1][0]) + 1
    by_ts = {c["ts"]: c for c in out}
    keys = sorted(by_ts.keys())
    if orig_start is not None:
        s_sec = orig_start // 1000
        keys = [k for k in keys if k >= s_sec]
    if orig_end is not None:
        e_sec = orig_end // 1000
        keys = [k for k in keys if k <= e_sec]
    return [by_ts[k] for k in keys[-limit:]]


def fetch_binance_oi(
    symbol: str,
    period: str,
    limit: int,
    start_ms: Optional[int] = None,
    end_ms: Optional[int] = None,
) -> Dict[int, float]:
    """Fetch Binance openInterestHist keyed by open candle ts (sec) -> OI change during bar."""
    bsym = _binance_symbol(symbol)
    raw: Dict[int, float] = {}
    cur_end = end_ms
    rem = limit + 16
    while rem > 0:
        batch = min(500, rem)
        q = f"https://fapi.binance.com/futures/data/openInterestHist?symbol={bsym}&period={period}&limit={batch}"
        if cur_end is not None:
            q += f"&endTime={cur_end}"
        rows = _http_get_json(q)
        if not rows:
            break
        for r in rows:
            raw[int(r["timestamp"]) // 1000] = float(r["sumOpenInterest"])
        rem -= len(rows)
        min_ms = min(int(r["timestamp"]) for r in rows)
        if len(rows) < batch or (start_ms is not None and min_ms <= start_ms):
            break
        cur_end = min_ms - 1
    return raw


def fetch_binance_live_stats(symbol: str) -> Dict[str, Any]:
    """Fetch live 24h ticker, open interest, mark price, and funding rate from Binance Futures."""
    bsym = _binance_symbol(symbol)
    out: Dict[str, Any] = {
        "binanceSymbol": bsym,
        "lastPrice": None,
        "markPrice": None,
        "pct24h": None,
        "vol24hUsd": None,
        "liveOiCoin": None,
        "liveOiUsd": None,
        "fundingRatePct": None,
        "nextFundingTimeMs": None,
    }
    try:
        t24 = _http_get_json(f"https://fapi.binance.com/fapi/v1/ticker/24hr?symbol={bsym}", ttl_s=4.0)
        out["lastPrice"] = float(t24.get("lastPrice", 0.0) or 0.0)
        out["pct24h"] = round(float(t24.get("priceChangePercent", 0.0) or 0.0), 2)
        out["vol24hUsd"] = round(float(t24.get("quoteVolume", 0.0) or 0.0), 2)
    except Exception:
        pass
    try:
        oi_j = _http_get_json(f"https://fapi.binance.com/fapi/v1/openInterest?symbol={bsym}", ttl_s=4.0)
        out["liveOiCoin"] = float(oi_j.get("openInterest", 0.0) or 0.0)
    except Exception:
        pass
    try:
        prem = _http_get_json(f"https://fapi.binance.com/fapi/v1/premiumIndex?symbol={bsym}", ttl_s=4.0)
        out["markPrice"] = float(prem.get("markPrice", 0.0) or 0.0)
        out["fundingRatePct"] = round(float(prem.get("lastFundingRate", 0.0) or 0.0) * 100.0, 4)
        out["nextFundingTimeMs"] = int(prem.get("nextFundingTime", 0) or 0)
    except Exception:
        pass
    ref_px = out["lastPrice"] or out["markPrice"] or 0.0
    if out["liveOiCoin"] and ref_px > 0:
        out["liveOiUsd"] = round(out["liveOiCoin"] * ref_px, 2)
    return out


def _resolve_window_bounds(win_k: str, bar_min: int, bsym: str) -> Tuple[int, int, int]:
    """Resolve (start_ms, end_ms, bars_target) supporting multi-year '1y', 'ytd', 'all'."""
    now_dt = datetime.now(tz=timezone.utc)
    end_ms = int(now_dt.timestamp() * 1000)
    bar_ms = bar_min * 60 * 1000
    days = WINDOW_DAYS[win_k]

    if win_k == "ytd":
        ytd0 = datetime(now_dt.year, 1, 1, tzinfo=timezone.utc)
        start_ms = int(ytd0.timestamp() * 1000)
        bars = max(48, int(round((end_ms - start_ms) / bar_ms)) + 1)
    elif win_k == "all":
        pq_m = os.path.join(HIST_FOOTPRINT_DIR, f"{bsym}_metrics_5m_full.parquet")
        pq_k = os.path.join(HIST_FOOTPRINT_DIR, f"{bsym}_klines_1m.parquet")
        earliest_sec = int(now_dt.timestamp()) - 365 * 86400
        try:
            import duckdb
            con = duckdb.connect()
            if os.path.exists(pq_m):
                mn = con.execute(f'SELECT MIN(ts) FROM "{pq_m}"').fetchone()[0]
                if mn:
                    earliest_sec = int(mn)
            elif os.path.exists(pq_k):
                mn = con.execute(f'SELECT MIN(bar_1m) FROM "{pq_k}"').fetchone()[0]
                if mn:
                    earliest_sec = int(mn)
            con.close()
        except Exception:
            pass
        # Cap ultra-fine TFs on 'all' at ~3,200 latest bars so browser/matrix stay fast,
        # while 1d (~1,825 bars) & 4h (up to 3,200 bars) cover full history cleanly.
        raw_bars = max(48, int(round((end_ms - earliest_sec * 1000) / bar_ms)) + 1)
        bars = min(3200, raw_bars)
        start_ms = end_ms - bars * bar_ms
    else:
        bars = max(48, min(3200, int(round(days * 1440.0 / bar_min))))
        start_ms = end_ms - bars * bar_ms
    return start_ms, end_ms, bars


def load_hybrid_klines_and_oi(
    sym: str,
    tf_k: str,
    win_k: str,
) -> Tuple[List[Dict[str, float]], Dict[int, float], Dict[str, Any]]:
    """
    Seamlessly stitch local 5-year Binance Footprint parquets (1m klines + 5m exact OI)
    with live Binance Futures REST API (klines + openInterestHist + live /openInterest).
    Returns (candles, oi_series, source_meta).
    """
    bar_min = TF_MINUTES[tf_k]
    bar_sec = bar_min * 60
    bar_ms = bar_sec * 1000
    bsym = _binance_symbol(sym)
    start_ms, end_ms, bars = _resolve_window_bounds(win_k, bar_min, bsym)
    start_sec = start_ms // 1000
    end_sec = end_ms // 1000

    pq_k = os.path.join(HIST_FOOTPRINT_DIR, f"{bsym}_klines_1m.parquet")
    pq_m = os.path.join(HIST_FOOTPRINT_DIR, f"{bsym}_metrics_5m_full.parquet")

    by_ts: Dict[int, Dict[str, float]] = {}
    oi_map: Dict[int, float] = {}
    used_pq_k = False
    used_pq_oi = False
    pq_k_max_sec = None
    pq_oi_max_sec = None

    # 1. Read local historical 1m klines & 5m metrics when window reaches before REST tail or > 1000 bars
    if os.path.exists(pq_k) or os.path.exists(pq_m):
        try:
            import duckdb
            con = duckdb.connect()
            if os.path.exists(pq_k):
                rows = con.execute(
                    f"""
                    SELECT
                        CAST(FLOOR(bar_1m / {bar_sec}) * {bar_sec} AS BIGINT) AS ts,
                        FIRST(open ORDER BY bar_1m) AS o,
                        MAX(high) AS h,
                        MIN(low) AS l,
                        LAST(close ORDER BY bar_1m) AS c,
                        SUM(volume) AS vol_base,
                        SUM(volume * close) AS qvol,
                        SUM(taker_buy_vol * close) AS taker_buy_qvol
                    FROM "{pq_k}"
                    WHERE bar_1m >= ? AND bar_1m <= ?
                    GROUP BY 1
                    ORDER BY 1
                    """,
                    [start_sec, end_sec],
                ).fetchall()
                for ts, o, h, l, c, vb, qv, tbq in rows:
                    ts_i = int(ts)
                    by_ts[ts_i] = {
                        "ts": ts_i,
                        "o": float(o),
                        "h": float(h),
                        "l": float(l),
                        "c": float(c),
                        "vol_base": float(vb or 0.0),
                        "qvol": float(qv or 0.0),
                        "taker_buy_qvol": float(tbq or 0.0),
                    }
                if rows:
                    used_pq_k = True
                    pq_k_max_sec = max(by_ts.keys())

            if os.path.exists(pq_m):
                rows_oi = con.execute(
                    f"""
                    SELECT
                        CAST(FLOOR(ts / {bar_sec}) * {bar_sec} AS BIGINT) AS bts,
                        FIRST(oi_coin ORDER BY ts) AS oi_coin
                    FROM "{pq_m}"
                    WHERE ts >= ? AND ts <= ? AND oi_coin IS NOT NULL AND oi_coin > 0
                    GROUP BY 1
                    ORDER BY 1
                    """,
                    [start_sec - bar_sec, end_sec + bar_sec],
                ).fetchall()
                for bts, oi_val in rows_oi:
                    oi_map[int(bts)] = float(oi_val)
                if rows_oi:
                    used_pq_oi = True
                    pq_oi_max_sec = max(oi_map.keys())
            con.close()
        except Exception:
            pass

    # 2. Stitch live Binance REST klines from parquet end (graceful fallback on 418/429 backoff if parquet loaded)
    rest_k_start_ms = ((pq_k_max_sec - bar_sec) * 1000) if pq_k_max_sec else start_ms
    rest_k_start_ms = max(start_ms, rest_k_start_ms)
    need_rest_bars = max(60, min(bars + 5, int(math.ceil((end_ms - rest_k_start_ms) / bar_ms)) + 16))
    try:
        kl_rest = fetch_binance_klines(sym, tf_k, need_rest_bars, start_ms=rest_k_start_ms, end_ms=end_ms)
        for c in kl_rest:
            by_ts[int(c["ts"])] = c
    except Exception:
        if not by_ts:
            raise

    candles = [by_ts[k] for k in sorted(by_ts.keys()) if k >= start_sec][-bars:]

    # 3. Stitch live Binance REST OI + live forming openInterest tick (graceful fallback if backed off)
    rest_oi_floor_ms = end_ms - 29 * 86_400 * 1000
    rest_oi_start_ms = ((pq_oi_max_sec - 2 * bar_sec) * 1000) if pq_oi_max_sec else max(start_ms - bar_ms, rest_oi_floor_ms)
    rest_oi_start_ms = max(rest_oi_start_ms, rest_oi_floor_ms)
    need_oi_bars = max(48, min(2000, int(math.ceil((end_ms - rest_oi_start_ms) / bar_ms)) + 24))
    try:
        oi_rest = fetch_binance_oi(sym, tf_k, need_oi_bars, start_ms=rest_oi_start_ms, end_ms=end_ms)
        oi_map.update(oi_rest)
    except Exception:
        pass

    try:
        live_stats = fetch_binance_live_stats(sym)
    except Exception:
        live_stats = {"lastPrice": candles[-1]["c"] if candles else 0.0}
    if candles and live_stats.get("liveOiCoin"):
        last_ts = int(candles[-1]["ts"])
        oi_map[last_ts + bar_sec] = float(live_stats["liveOiCoin"])

    src_k = "parquet+live-binance-rest" if used_pq_k else "live-binance-rest"
    src_oi = "parquet+live-binance-rest" if used_pq_oi else ("live-binance-rest-30d" if bars * bar_min <= 43200 else "live-binance-rest-30d-only")
    meta = {
        "klineSource": src_k,
        "oiSource": src_oi,
        "usedParquet": bool(used_pq_k or used_pq_oi),
        "liveStats": live_stats,
        "spanStartTs": int(candles[0]["ts"]) if candles else start_sec,
        "spanEndTs": int(candles[-1]["ts"]) if candles else end_sec,
    }
    return candles, oi_map, meta


def compute_volatility_metrics(candles: List[Dict[str, float]], bar_minutes: int) -> Dict[str, float]:
    """Quantify realized volatility, Parkinson range vol, ATR%, and annualized sigma."""
    if len(candles) < 3:
        return {"sigma_bar_pct": 0.0, "parkinson_bar_pct": 0.0, "ann_vol_pct": 0.0, "atr14_pct": 0.0, "window_span_pct": 0.0}
    closes = np.array([c["c"] for c in candles], dtype=float)
    highs = np.array([c["h"] for c in candles], dtype=float)
    lows = np.array([c["l"] for c in candles], dtype=float)
    log_ret = np.diff(np.log(np.maximum(closes, 1e-12)))
    sigma_bar = float(np.std(log_ret, ddof=1)) if len(log_ret) > 1 else 0.0
    hl_log = np.log(np.maximum(highs / np.maximum(lows, 1e-12), 1.0))
    parkinson_bar = float(np.sqrt(np.mean(hl_log**2) / (4.0 * math.log(2.0))))
    bars_per_year = (365.0 * 24.0 * 60.0) / max(1, bar_minutes)
    ann_vol_pct = sigma_bar * math.sqrt(bars_per_year) * 100.0
    atr_pct = float(np.mean((highs[-14:] - lows[-14:]) / np.maximum(closes[-14:], 1e-12)) * 100.0)
    span_pct = float((np.max(highs) - np.min(lows)) / np.min(lows) * 100.0)
    return {
        "sigma_bar_pct": round(sigma_bar * 100.0, 4),
        "parkinson_bar_pct": round(parkinson_bar * 100.0, 4),
        "ann_vol_pct": round(ann_vol_pct, 2),
        "atr14_pct": round(atr_pct, 4),
        "window_span_pct": round(span_pct, 2),
    }


def extract_key_levels(y: np.ndarray, step: float, tail: np.ndarray, last_price: float, top_n: int = 8) -> Dict[str, List[Dict[str, Any]]]:
    """Exact port of CoinGlass ep() local-maxima extractor on the final bar."""
    n = len(tail)
    col_max = float(np.max(tail)) if n else 0.0
    if col_max <= 0 or n < 3:
        return {"above": [], "below": []}
    peaks: List[Tuple[int, float]] = []
    for r in range(1, n - 1):
        v = float(tail[r])
        if v > 0.12 * col_max and v >= float(tail[r - 1]) and v > float(tail[r + 1]):
            peaks.append((r, v))
    above_raw = [(r, v) for r, v in peaks if (y[r] + 0.5 * step) > last_price]
    below_raw = [(r, v) for r, v in peaks if (y[r] + 0.5 * step) < last_price]
    above_raw.sort(key=lambda x: x[0])
    below_raw.sort(key=lambda x: -x[0])

    def dedupe(cands: List[Tuple[int, float]]) -> List[Dict[str, Any]]:
        kept: List[Tuple[int, float, float]] = []
        for r, v in cands:
            p = float(y[r] + 0.5 * step)
            if any(abs(p - kp) < 1.8 * step for _, _, kp in kept):
                if v > kept[-1][1]:
                    kept[-1] = (r, v, p)
                continue
            kept.append((r, v, p))
            if len(kept) >= top_n:
                break
        return [
            {
                "price": round(p, 4),
                "usd": round(v, 2),
                "distPct": round((p / last_price - 1.0) * 100.0, 2),
            }
            for _, v, p in kept
        ]

    return {"above": dedupe(above_raw), "below": dedupe(below_raw)}


def _classify_tier(dist_pct_abs: float) -> str:
    if dist_pct_abs < 1.5:
        return "100x (~1%)"
    if dist_pct_abs < 3.0:
        return "50x (~2%)"
    if dist_pct_abs < 6.0:
        return "25x (~4%)"
    return "10-12x"


def extract_walls(
    mat: np.ndarray,
    y: np.ndarray,
    step: float,
    timestamps: List[int],
    last_price: float,
    candles: Optional[List[Dict[str, float]]] = None,
    bar_minutes: int = 15,
    max_walls: int = 45,
    min_norm: float = 0.34,
    cluster_gap_rows: int = 3,
) -> List[Dict[str, Any]]:
    """
    Port of CoinGlass Legend ez.walls() detector extended with point-in-time
    construction metadata and forward post-touch price behavior tracking.
    Uses epoch-local normalization on wide multi-month/multi-year windows so
    older market regimes keep their full constructed liquidation walls in the Ledger.
    """
    cols, rows = mat.shape
    g_max = float(np.max(mat)) if mat.size else 0.0
    if g_max <= 0:
        return []
    if cols > 360:
        bucket = max(48, cols // 10)
        epoch_scale = np.empty(cols, dtype=float)
        floor_v = 0.06 * g_max
        col_maxes = np.max(mat, axis=1)
        for b0 in range(0, cols, bucket):
            b1 = min(cols, b0 + bucket)
            b_pk = max(floor_v, float(np.max(col_maxes[b0:b1])))
            epoch_scale[b0:b1] = b_pk
        norm = mat / epoch_scale[:, None]
    else:
        norm = mat / g_max
    runs: List[Dict[str, Any]] = []
    for r in range(rows):
        c0 = -1
        for c in range(cols + 1):
            t = float(norm[c, r]) if c < cols else 0.0
            if t >= min_norm:
                if c0 < 0:
                    c0 = c
            elif c0 >= 0:
                if c - c0 >= 2:
                    mx = float(np.max(mat[c0:c, r]))
                    mx_n = float(np.max(norm[c0:c, r]))
                    runs.append(
                        {
                            "r": r,
                            "c0": c0,
                            "c1": c - 1,
                            "mx": mx,
                            "mx_norm": min(1.0, mx_n),
                            "score": mx_n * (c - c0) + 0.15 * (mx / g_max) * (c - c0),
                        }
                    )
                c0 = -1
    runs.sort(key=lambda x: -x["score"])

    # Non-maximum suppression: merge adjacent redundant rows within cluster_gap_rows & >=50% time overlap
    if cluster_gap_rows > 0:
        deduped: List[Dict[str, Any]] = []
        for cand in runs:
            r_c, c0_c, c1_c = cand["r"], cand["c0"], cand["c1"]
            len_c = max(1, c1_c - c0_c + 1)
            dup = False
            for kept in deduped:
                if abs(kept["r"] - r_c) <= cluster_gap_rows:
                    ov = max(0, min(kept["c1"], c1_c) - max(kept["c0"], c0_c) + 1)
                    if ov >= 0.5 * min(len_c, max(1, kept["c1"] - kept["c0"] + 1)):
                        dup = True
                        break
            if not dup:
                deduped.append(cand)
            if len(deduped) >= max_walls:
                break
        runs = deduped

    # Pre-extract arrays if candles provided for forward reaction measurement
    if candles is not None and len(candles) == cols:
        highs = np.array([c["h"] for c in candles], dtype=float)
        lows = np.array([c["l"] for c in candles], dtype=float)
        closes = np.array([c["c"] for c in candles], dtype=float)
        opens = np.array([c["o"] for c in candles], dtype=float)
        mids = (opens + highs + lows + closes) / 4.0
        local_atrs = np.maximum(highs - lows, 1e-12) / np.maximum(closes, 1e-12) * 100.0
    else:
        highs = lows = closes = mids = local_atrs = None

    walls: List[Dict[str, Any]] = []
    for rank, w in enumerate(runs[:max_walls]):
        px = float(y[w["r"]] + 0.5 * step)
        c0, c1 = w["c0"], w["c1"]
        is_active = c1 >= cols - 2
        status = "ACTIVE" if is_active else "SWEPT"

        born_mid = float(mids[c0]) if mids is not None else last_price
        side = "short" if px >= (born_mid if not is_active else last_price) else "long"
        tier = _classify_tier(abs(px / max(born_mid, 1e-12) - 1.0) * 100.0)

        hit_idx = None if is_active else min(cols - 1, c1 + 1)
        hit_ts = timestamps[hit_idx] if hit_idx is not None else None
        time_to_hit_h = round(((hit_idx - c0) * bar_minutes) / 60.0, 2) if hit_idx is not None else None

        reaction = "ACTIVE"
        bounce_pct = 0.0
        cascade_pct = 0.0
        overshoot_pct = 0.0
        close_1b_pct = 0.0
        close_6b_pct = 0.0

        if not is_active and candles is not None and hit_idx is not None:
            rem = cols - 1 - hit_idx
            if rem < 2:
                reaction = "JUST_SWEPT"
            else:
                f_end = min(cols - 1, hit_idx + 12)
                s_end = min(cols, hit_idx + 3)
                atr_ref = float(np.median(local_atrs[max(0, hit_idx - 14):hit_idx + 1]))
                min_move = max(0.35, 0.75 * atr_ref)
                close_1b_pct = (closes[hit_idx] / px - 1.0) * 100.0
                close_6b_pct = (closes[min(cols - 1, hit_idx + 6)] / px - 1.0) * 100.0
                if side == "short":
                    overshoot_pct = max(0.0, (float(np.max(highs[hit_idx:s_end])) - px) / px * 100.0)
                    bounce_pct = max(0.0, (px - float(np.min(lows[hit_idx:f_end + 1]))) / px * 100.0)
                    cascade_pct = max(0.0, (float(np.max(closes[hit_idx:f_end + 1])) - px) / px * 100.0)
                    reclaim_close = closes[hit_idx] <= px
                    broke_above = float(np.max(closes[hit_idx:min(cols, hit_idx + 4)])) > px
                else:
                    overshoot_pct = max(0.0, (px - float(np.min(lows[hit_idx:s_end]))) / px * 100.0)
                    bounce_pct = max(0.0, (float(np.max(highs[hit_idx:f_end + 1])) - px) / px * 100.0)
                    cascade_pct = max(0.0, (px - float(np.min(closes[hit_idx:f_end + 1]))) / px * 100.0)
                    reclaim_close = closes[hit_idx] >= px
                    broke_above = float(np.min(closes[hit_idx:min(cols, hit_idx + 4)])) < px

                if reclaim_close and bounce_pct >= min_move and bounce_pct >= cascade_pct:
                    reaction = "SWEEP_REVERSAL"
                elif cascade_pct > bounce_pct and broke_above and cascade_pct >= min_move:
                    reaction = "CASCADE_BREAK"
                elif bounce_pct >= min_move:
                    reaction = "SWEEP_REVERSAL"
                else:
                    reaction = "ABSORBED_CHOP"

        fmt_ts = "%Y-%m-%d %H:%M" if (cols * bar_minutes) > (35 * 1440) else "%m-%d %H:%M"
        walls.append(
            {
                "price": round(px, 4),
                "side": side,
                "tier": tier,
                "peak_usd": round(w["mx"], 2),
                "norm": round(w["mx_norm"], 4),
                "is_major": bool(w["mx_norm"] >= 0.30 and rank < 28),
                "status": status,
                "reaction": reaction,
                "c0": c0,
                "c1": c1,
                "hit_bar": hit_idx,
                "start_ts": timestamps[c0],
                "end_ts": timestamps[c1],
                "hit_ts": hit_ts,
                "start_utc": datetime.fromtimestamp(timestamps[c0], tz=timezone.utc).strftime(fmt_ts),
                "end_utc": datetime.fromtimestamp(timestamps[c1], tz=timezone.utc).strftime(fmt_ts),
                "hit_utc": datetime.fromtimestamp(hit_ts, tz=timezone.utc).strftime(fmt_ts) if hit_ts else None,
                "bars": c1 - c0 + 1,
                "born_mid": round(born_mid, 4),
                "dist_pct": round((px / last_price - 1.0) * 100.0, 2),
                "time_to_hit_h": time_to_hit_h,
                "overshoot_pct": round(overshoot_pct, 2),
                "bounce_pct": round(bounce_pct, 2),
                "cascade_pct": round(cascade_pct, 2),
                "close_1b_pct": round(close_1b_pct, 2),
                "close_6b_pct": round(close_6b_pct, 2),
            }
        )
    walls.sort(key=lambda x: -x["price"])
    return walls


def summarize_wall_behavior(walls: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Summarize historical construction-to-sweep price behavior cleanly."""
    active = [w for w in walls if w["status"] == "ACTIVE"]
    swept = [w for w in walls if w["status"] == "SWEPT"]
    evaluated = [w for w in swept if w["reaction"] in ("SWEEP_REVERSAL", "CASCADE_BREAK", "ABSORBED_CHOP")]
    rev = [w for w in evaluated if w["reaction"] == "SWEEP_REVERSAL"]
    cas = [w for w in evaluated if w["reaction"] == "CASCADE_BREAK"]
    chop = [w for w in evaluated if w["reaction"] == "ABSORBED_CHOP"]
    tth = [w["time_to_hit_h"] for w in swept if w["time_to_hit_h"] is not None]

    def _bucket(sub: List[Dict[str, Any]]) -> Dict[str, Any]:
        ev = [x for x in sub if x["reaction"] in ("SWEEP_REVERSAL", "CASCADE_BREAK", "ABSORBED_CHOP")]
        rv = [x for x in ev if x["reaction"] == "SWEEP_REVERSAL"]
        cs = [x for x in ev if x["reaction"] == "CASCADE_BREAK"]
        return {
            "total": len(sub),
            "active": sum(1 for x in sub if x["status"] == "ACTIVE"),
            "swept": len(ev),
            "reversal_pct": round(len(rv) / len(ev) * 100.0, 1) if ev else 0.0,
            "cascade_pct": round(len(cs) / len(ev) * 100.0, 1) if ev else 0.0,
            "avg_bounce_pct": round(float(np.mean([x["bounce_pct"] for x in ev])), 2) if ev else 0.0,
            "avg_cascade_pct": round(float(np.mean([x["cascade_pct"] for x in ev])), 2) if ev else 0.0,
        }

    tiers = sorted({w["tier"] for w in walls})
    return {
        "total_walls": len(walls),
        "active_walls": len(active),
        "swept_walls": len(swept),
        "evaluated_swept": len(evaluated),
        "hit_rate_pct": round(len(swept) / len(walls) * 100.0, 1) if walls else 0.0,
        "reversal_count": len(rev),
        "cascade_count": len(cas),
        "chop_count": len(chop),
        "reversal_rate_pct": round(len(rev) / len(evaluated) * 100.0, 1) if evaluated else 0.0,
        "cascade_rate_pct": round(len(cas) / len(evaluated) * 100.0, 1) if evaluated else 0.0,
        "avg_bounce_pct": round(float(np.mean([w["bounce_pct"] for w in evaluated])), 2) if evaluated else 0.0,
        "avg_cascade_pct": round(float(np.mean([w["cascade_pct"] for w in evaluated])), 2) if evaluated else 0.0,
        "median_hours_to_hit": round(float(np.median(tth)), 2) if tth else 0.0,
        "by_side": {
            "short": _bucket([w for w in walls if w["side"] == "short"]),
            "long": _bucket([w for w in walls if w["side"] == "long"]),
        },
        "by_tier": {t: _bucket([w for w in walls if w["tier"] == t]) for t in tiers},
    }


def build_liq_heatmap(
    candles: List[Dict[str, float]],
    oi_series: Dict[int, float],
    bar_minutes: int,
    model_id: int = 1,
    mode: str = "coin",
    coin_mult: float = 2.043,
    mmr: float = 0.0,
) -> Dict[str, Any]:
    """
    Construct full 2D liquidation heatmap matrix mat[bar, price_bin] purely from OHLCV + OI.
    """
    spec = MODEL_SPECS[model_id]
    tiers = spec["tiers"]
    max_off = max(t[1] for t in tiers)
    mult = coin_mult if mode == "coin" else 1.0

    n_bars = len(candles)
    bar_sec = bar_minutes * 60
    mids = np.array([(c["o"] + c["h"] + c["l"] + c["c"]) / 4.0 for c in candles], dtype=float)
    last_price = float(candles[-1]["c"])

    # 1. Compute per-bar OI delta dOI = OI(ts + bar_sec) - OI(ts)
    dois = np.zeros(n_bars, dtype=float)
    oi_levels = [oi_series[c["ts"]] for c in candles if c["ts"] in oi_series]
    oi_med = float(np.median(oi_levels)) if oi_levels else 0.0
    oi_hits = 0

    for i, c in enumerate(candles):
        t0, t1 = c["ts"], c["ts"] + bar_sec
        if t0 in oi_series and t1 in oi_series:
            dois[i] = oi_series[t1] - oi_series[t0]
            oi_hits += 1
    oi_cov_pct = round(oi_hits / max(1, n_bars) * 100.0, 1)

    # Scale trigger cleanly with bar duration (for >5m bars where dOI nets across sub-bars)
    base_pct = spec["doi_pct_thresh"] * math.sqrt(bar_minutes / 5.0)
    abs_oi_thresh = oi_med * base_pct if oi_med > 0 else 0.0
    pos_dois = dois[dois > 0]
    # Keep ~12-18% top OI inflow impulses on coarse intervals so 3d/7d/1h match CoinGlass density
    q_thresh = float(np.quantile(pos_dois, 0.72)) if len(pos_dois) >= 15 else 0.0
    birth_thresh = max(abs_oi_thresh, q_thresh if bar_minutes > 5 else abs_oi_thresh)

    # Volatility attenuation factor: higher ATR reduces surviving 100x density relative to wider stops
    vol_metrics = compute_volatility_metrics(candles, bar_minutes)
    rel_vol_arr = np.array([(c["h"] - c["l"]) / max(c["c"], 1e-12) for c in candles], dtype=float)
    med_bar_vol = float(np.median(rel_vol_arr)) or 0.002

    # 2. Precompute qualifying births -> establishes exact outer liquidation span [lo_y, hi_y]
    birth_events: List[Tuple[int, float, float, float]] = []
    for i, c in enumerate(candles):
        doi = float(dois[i])
        qv = float(c.get("qvol", 0.0))
        tb_share = (float(c.get("taker_buy_qvol", 0.0)) / qv) if qv > 0 else 0.5
        if i == 0 and doi <= 0 and qv > 0:
            doi = max(abs_oi_thresh * 1.5, qv * 0.02 / max(mids[i], 1e-9))
        if doi >= birth_thresh and doi > 0:
            doi_usd = doi * mids[i]
            base_total_usd = spec["oi_scale"] * doi_usd * (mult / 2.043)
            birth_events.append((i, float(mids[i]), base_total_usd, tb_share))

    if not birth_events:
        lo_y = float(np.min(mids)) * (1.0 - max_off)
        hi_y = float(np.max(mids)) * (1.0 + max_off)
    else:
        b_mids = [b[1] for b in birth_events]
        lo_y = min(b_mids) * (1.0 - max_off + mmr)
        hi_y = max(b_mids) * (1.0 + max_off - mmr)

    # Dynamic grid resolution tied strictly to volatility span (mirrors CoinGlass R824 vs R855!)
    base_step = max(last_price * spec["step_ratio"] * (1.0 + 0.15 * max(0.0, (bar_minutes / 5.0) - 1.0) ** 0.45), 1e-8)
    n_rows = int(round((hi_y - lo_y) / base_step)) + 1
    eff_max_rows = spec["max_rows"] if n_bars <= 360 else min(360, max(spec["max_rows"], int(round(spec["max_rows"] + min(200, vol_metrics["window_span_pct"] * 0.5)))))
    n_rows = max(spec["min_rows"], min(eff_max_rows, n_rows))
    step = (hi_y - lo_y) / max(1, n_rows - 1)
    y = np.array([lo_y + r * step for r in range(n_rows)], dtype=float)
    y_center = y + 0.5 * step

    # Map birth events into fast lookup
    births_by_bar: Dict[int, Tuple[float, float, float]] = {i: (mid, tot, tb) for i, mid, tot, tb in birth_events}

    # 3. Evolve 2D matrix bar by bar: record swept liquidations -> clear [low, high] -> inject new clusters
    mat = np.zeros((n_bars, n_rows), dtype=float)
    cur = np.zeros(n_rows, dtype=float)
    swept_long = np.zeros(n_bars, dtype=float)
    swept_short = np.zeros(n_bars, dtype=float)
    w_sum = sum(2.0 * w for _, _, w in tiers)

    for i, c in enumerate(candles):
        lo_px, hi_px, ref_open = c["l"], c["h"], c["o"]
        swept_mask = (y_center >= lo_px) & (y_center <= hi_px)
        if np.any(swept_mask):
            swept_vals = cur[swept_mask]
            swept_yc = y_center[swept_mask]
            swept_long[i] = float(np.sum(swept_vals[swept_yc < ref_open]))
            swept_short[i] = float(np.sum(swept_vals[swept_yc >= ref_open]))
        cur[swept_mask] = 0.0

        if i in births_by_bar:
            mid, tot_usd, tb_share = births_by_bar[i]
            vol_ratio = rel_vol_arr[i] / med_bar_vol if med_bar_vol > 0 else 1.0
            u = tot_usd / w_sum
            for lev, off, w in tiers:
                eff_off = max(0.002, off - mmr)
                w_adj = w * (0.85 if (lev >= 100 and vol_ratio > 2.2) else 1.0)
                p_long = mid * (1.0 - eff_off)
                p_short = mid * (1.0 + eff_off)
                for target in (p_long, p_short):
                    ri = int(round((target - lo_y) / step))
                    if 0 <= ri < n_rows and not (lo_px <= y_center[ri] <= hi_px):
                        cur[ri] += w_adj * u
        mat[i] = cur

    tail = mat[-1]
    split_r = int(np.searchsorted(y_center, last_price))
    longs_tot = float(np.sum(tail[:split_r]))
    shorts_tot = float(np.sum(tail[split_r:]))
    key_levels = extract_key_levels(y, step, tail, last_price, top_n=8)
    wall_cap = 45 if n_bars > 360 else 32
    wall_norm = 0.34 if n_bars > 360 else 0.38
    walls = extract_walls(
        mat, y, step, [c["ts"] for c in candles], last_price,
        candles=candles, bar_minutes=bar_minutes, max_walls=wall_cap, min_norm=wall_norm, cluster_gap_rows=3,
    )
    behavior_stats = summarize_wall_behavior(walls)

    return {
        "model": model_id,
        "modelName": spec["name"],
        "mode": mode,
        "lastPrice": last_price,
        "priceStep": round(step, 6),
        "rows": n_rows,
        "cols": n_bars,
        "births": len(birth_events),
        "oiCoveragePct": oi_cov_pct,
        "volatility": vol_metrics,
        "overview": {
            "longs": round(longs_tot, 2),
            "shorts": round(shorts_tot, 2),
            "total": round(longs_tot + shorts_tot, 2),
            "largestLevel": round(float(np.max(tail)) if tail.size else 0.0, 2),
            "maxShortPrice": key_levels["above"][-1]["price"] if key_levels["above"] else None,
            "maxShortUsd": key_levels["above"][-1]["usd"] if key_levels["above"] else None,
            "maxLongPrice": key_levels["below"][-1]["price"] if key_levels["below"] else None,
            "maxLongUsd": key_levels["below"][-1]["usd"] if key_levels["below"] else None,
        },
        "keyLevels": key_levels,
        "walls": walls,
        "behaviorStats": behavior_stats,
        "_y": y,
        "_mat": mat,
        "_tail": tail,
        "_dois": dois,
        "_swept_long": swept_long,
        "_swept_short": swept_short,
        "_births": set(births_by_bar.keys()),
    }


def build_chart_payload(
    sym: str,
    tf: str = "15m",
    window: str = "7d",
    model_id: int = 1,
    mode: str = "coin",
) -> Dict[str, Any]:
    """Build complete multi-year historical + live chart payload for the Legend-style localhost UI."""
    tf_k = tf.lower().strip()
    if tf_k not in TF_MINUTES:
        raise ValueError(f"Unsupported tf={tf}; choose from {list(TF_MINUTES)}")
    win_k = window.lower().strip()
    if win_k not in WINDOW_DAYS:
        raise ValueError(f"Unsupported window={window}; choose from {list(WINDOW_DAYS)}")

    bar_min = TF_MINUTES[tf_k]
    kl, oi, src_meta = load_hybrid_klines_and_oi(sym, tf_k, win_k)
    res = build_liq_heatmap(kl, oi, bar_minutes=bar_min, model_id=model_id, mode=mode)
    import sys
    from pathlib import Path
    root_dir = str(Path(__file__).resolve().parents[2])
    if root_dir not in sys.path:
        sys.path.insert(0, root_dir)
    from liquidation_terminal.engine.synth_liq_wt import predict_tf_direct_liquidations

    synth_wt = predict_tf_direct_liquidations(
        kl, [float(oi.get(c["ts"], 0.0) or 0.0) for c in kl], tf_sec=bar_min * 60, oi_is_coin=True
    )

    y = res["_y"]
    mat = res["_mat"]
    tail = res["_tail"]
    dois = res["_dois"]
    swept_long = res["_swept_long"]
    swept_short = res["_swept_short"]
    births_set = res["_births"]
    step = float(res["priceStep"])

    # Global intensity normalization matching CoinGlass Sensitivity threshold (no dim column stretching)
    g_max = float(np.max(mat)) if mat.size else 0.0
    heat_cells: List[List[float]] = []
    if g_max > 0:
        if mat.shape[0] > 360:
            col_pk = np.maximum(0.32 * g_max, np.max(mat, axis=1))[:, None]
            norm_mat = np.minimum(1.0, 0.65 * (mat / g_max) + 0.35 * (mat / col_pk))
            cell_thresh = 0.22
        else:
            norm_mat = mat / g_max
            cell_thresh = 0.16
        nz_c, nz_r = np.where(norm_mat >= cell_thresh)
        # Keep at most ~65,000 densest cells so Canvas & PIT candle-replay stay 60fps even on 5Y 'ALL'
        if len(nz_c) > 65000:
            vals_sel = norm_mat[nz_c, nz_r]
            keep_idx = np.argpartition(vals_sel, -65000)[-65000:]
            nz_c = nz_c[keep_idx]
            nz_r = nz_r[keep_idx]
        for ci, ri in zip(nz_c.tolist(), nz_r.tolist()):
            val = float(mat[ci, ri])
            heat_cells.append([ci, ri, round(float(norm_mat[ci, ri]), 3), round(val, 1)])

    cvd = 0.0
    candle_rows: List[Dict[str, Any]] = []
    for i, c in enumerate(kl):
        qv = float(c.get("qvol", 0.0))
        tbv = float(c.get("taker_buy_qvol", 0.0))
        delta = 2.0 * tbv - qv
        cvd += delta
        mid = (c["o"] + c["h"] + c["l"] + c["c"]) / 4.0
        amp = ((c["h"] - c["l"]) / max(c["l"], 1e-12)) * 100.0
        candle_rows.append(
            {
                "time": c["ts"],
                "open": c["o"],
                "high": c["h"],
                "low": c["l"],
                "close": c["c"],
                "qvol": round(qv, 1),
                "ampPct": round(amp, 2),
                "doiUsd": round(float(dois[i]) * mid, 1),
                "sweptLongUsd": round(float(swept_long[i]), 1),
                "sweptShortUsd": round(float(swept_short[i]), 1),
                "synthLongLiqUsd": round(float(synth_wt["synth_l"][i]), 1),
                "synthShortLiqUsd": round(float(synth_wt["synth_s"][i]), 1),
                "wt1": round(float(synth_wt["wt1"][i]), 3),
                "wt2": round(float(synth_wt["wt2"][i]), 3),
                "wtHist": round(float(synth_wt["wt_hist"][i]), 3),
                "cvd": round(cvd, 1),
                "isBirth": i in births_set,
            }
        )

    # Also highlight peak Max Short (highest USD above) and Max Long (highest USD below)
    ov = res["overview"]
    above_kl = res["keyLevels"]["above"]
    below_kl = res["keyLevels"]["below"]
    if above_kl:
        top_s = max(above_kl, key=lambda x: x["usd"])
        ov["maxShortPrice"], ov["maxShortUsd"] = top_s["price"], top_s["usd"]
    if below_kl:
        top_l = max(below_kl, key=lambda x: x["usd"])
        ov["maxLongPrice"], ov["maxLongUsd"] = top_l["price"], top_l["usd"]

    return {
        "ok": True,
        "sym": sym.upper(),
        "binanceSymbol": _binance_symbol(sym),
        "tf": tf_k,
        "barMinutes": bar_min,
        "window": win_k,
        "bars": len(candle_rows),
        "spanStartUtc": datetime.fromtimestamp(candle_rows[0]["time"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M") if candle_rows else "",
        "spanEndUtc": datetime.fromtimestamp(candle_rows[-1]["time"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M") if candle_rows else "",
        "sources": {k: v for k, v in src_meta.items() if k != "liveStats"},
        "liveStats": src_meta.get("liveStats", {}),
        "model": res["model"],
        "modelName": res["modelName"],
        "mode": mode,
        "lastPrice": res["lastPrice"],
        "priceStep": res["priceStep"],
        "rows": res["rows"],
        "births": res["births"],
        "oiCoveragePct": res["oiCoveragePct"],
        "volatility": res["volatility"],
        "overview": ov,
        "keyLevels": res["keyLevels"],
        "walls": res["walls"],
        "behaviorStats": res["behaviorStats"],
        "yPrices": [round(float(v), 6) for v in y],
        "tailProfile": [round(float(v), 2) for v in tail],
        "gridMax": round(g_max, 2),
        "heatCells": heat_cells,
        "candles": candle_rows,
        "generatedAt": int(time.time()),
    }


def build_multi_tf_confluence(
    sym: str,
    model_id: int = 1,
    mode: str = "coin",
) -> Dict[str, Any]:
    """Scan 15m (3d), 1h (7d), and 4h (14d) concurrently to detect stacked multi-TF active walls."""
    specs = [("15m", "3d"), ("1h", "7d"), ("4h", "14d")]
    tf_views: Dict[str, Any] = {}
    active_all: List[Dict[str, Any]] = []
    last_px = 0.0
    for tf_k, win_k in specs:
        bar_min = TF_MINUTES[tf_k]
        bars = max(48, min(1500, int(round(WINDOW_DAYS[win_k] * 1440.0 / bar_min))))
        kl = fetch_binance_klines(sym, tf_k, bars)
        oi = fetch_binance_oi(sym, tf_k, bars)
        res = build_liq_heatmap(kl, oi, bar_minutes=bar_min, model_id=model_id, mode=mode)
        last_px = res["lastPrice"]
        act = [w for w in res["walls"] if w["status"] == "ACTIVE"]
        for w in act:
            active_all.append({"tf": tf_k, **w})
        tf_views[tf_k] = {
            "window": win_k,
            "overview": res["overview"],
            "behaviorStats": res["behaviorStats"],
            "volatility": res["volatility"],
            "topShorts": [w for w in act if w["side"] == "short"][:4],
            "topLongs": [w for w in act if w["side"] == "long"][:4],
        }

    # Group aligned walls across >=2 distinct timeframes within +-0.45%
    clusters: List[Dict[str, Any]] = []
    used = set()
    active_sorted = sorted(active_all, key=lambda x: -x["peak_usd"])
    for idx, w in enumerate(active_sorted):
        if idx in used:
            continue
        grp = [w]
        for jdx in range(idx + 1, len(active_sorted)):
            if jdx in used:
                continue
            w2 = active_sorted[jdx]
            if w2["side"] == w["side"] and abs(w2["price"] - w["price"]) / max(w["price"], 1e-9) <= 0.0045:
                grp.append(w2)
                used.add(jdx)
        tfs = sorted({x["tf"] for x in grp}, key=lambda t: TF_MINUTES[t])
        if len(tfs) >= 2:
            avg_px = float(np.mean([x["price"] for x in grp]))
            clusters.append(
                {
                    "price": round(avg_px, 4),
                    "side": w["side"],
                    "distPct": round((avg_px / max(last_px, 1e-9) - 1.0) * 100.0, 2),
                    "tfs": tfs,
                    "combinedUsd": round(sum(x["peak_usd"] for x in grp), 2),
                }
            )
    clusters.sort(key=lambda x: -x["combinedUsd"])
    return {
        "ok": True,
        "sym": sym.upper(),
        "model": model_id,
        "mode": mode,
        "lastPrice": last_px,
        "confluences": clusters[:12],
        "timeframes": tf_views,
        "generatedAt": int(time.time()),
    }


def _spearman(x: np.ndarray, y: np.ndarray) -> float:
    if len(x) < 3 or np.std(x) == 0 or np.std(y) == 0:
        return 0.0
    rx = np.argsort(np.argsort(x)).astype(float)
    ry = np.argsort(np.argsort(y)).astype(float)
    return float(np.corrcoef(rx, ry)[0, 1])


def _rebin_profile(y_src: np.ndarray, val_src: np.ndarray, y_dst: np.ndarray) -> np.ndarray:
    """Nearest-bin conservative mass alignment for comparing grids with slightly shifted bin edges."""
    out = np.zeros_like(y_dst)
    for px, v in zip(y_src, val_src):
        idx = int(np.argmin(np.abs(y_dst - px)))
        out[idx] += v
    return out


def run_benchmark() -> int:
    """Run quantitative benchmarks against archived CoinGlass R855 + SOL.json + Legend Screenshot."""
    print("=" * 72)
    print("IN-HOUSE LIQUIDATION HEATMAP ENGINE — EMPIRICAL BENCHMARK SUITE")
    print("=" * 72)

    # 1. BTC R855 Historical Exact Matrix Benchmark
    r855_path = "temp/data_archive/round-evidence/R855/raw/stopmap-BTC-all-15a8eddffe8f4b35.json"
    with open(r855_path, encoding="utf-8") as f:
        r855 = json.load(f)["model"]
    cg_y = np.array(r855["y"], dtype=float)
    cg_g = r855["grid"]
    cg_mat = np.zeros((len(cg_g), len(cg_y)))
    for xi, row in enumerate(cg_g):
        for yi, v in row["cells"]:
            cg_mat[xi, int(yi)] = float(v)
    cg_tail = cg_mat[-1]
    ts0_ms = int(r855["candles"][0]["ts"]) * 1000
    ts1_ms = int(r855["candles"][-1]["ts"]) * 1000
    btc_kl = fetch_binance_klines("BTC", "5m", 300, start_ms=ts0_ms, end_ms=ts1_ms)
    btc_oi = fetch_binance_oi("BTC", "5m", 320, start_ms=ts0_ms - 300_000, end_ms=ts1_ms + 300_000)
    ih_btc = build_liq_heatmap(btc_kl, btc_oi, bar_minutes=5, model_id=1, mode="coin")

    # Align on CoinGlass y grid AND Gaussian-smoothed tolerance (+-1 bin = +-47 USD) for profile shape comparison
    ih_rebinned = _rebin_profile(ih_btc["_y"], ih_btc["_tail"], cg_y)
    kernel = np.array([0.25, 0.50, 0.25])
    cg_s = np.convolve(cg_tail, kernel, mode="same")
    ih_s = np.convolve(ih_rebinned, kernel, mode="same")
    r_raw = float(np.corrcoef(cg_tail, ih_rebinned)[0, 1])
    rho_raw = _spearman(cg_tail, ih_rebinned)
    r_smooth = float(np.corrcoef(cg_s, ih_s)[0, 1])
    rho_smooth = _spearman(cg_s, ih_s)

    cg_step = float(np.median(np.diff(cg_y)))
    cg_kl = extract_key_levels(cg_y, cg_step, cg_tail, r855["lastPrice"], top_n=8)
    ih_all_kl = [k["price"] for k in ih_btc["keyLevels"]["above"] + ih_btc["keyLevels"]["below"]]
    cg_all_kl = [k["price"] for k in cg_kl["above"] + cg_kl["below"]]
    errs_pct = [min(abs(p - ip) / p * 100.0 for ip in ih_all_kl) for p in cg_all_kl] if ih_all_kl else []

    print("\n[BENCHMARK 1] BTC 24h Historical (R855 CoinGlass Raw vs In-House Model 1)")
    print(f"  Grid geometry : CG rows={len(cg_y)} step=${cg_step:.2f} | InHouse rows={ih_btc['rows']} step=${ih_btc['priceStep']:.2f}")
    print(f"  Totals (tail) : CG=${cg_tail.sum()/1e6:.2f}M (L=${cg_tail[cg_y<r855['lastPrice']].sum()/1e6:.1f}M / S=${cg_tail[cg_y>=r855['lastPrice']].sum()/1e6:.1f}M)")
    print(f"                  IH=${ih_btc['overview']['total']/1e6:.2f}M (L=${ih_btc['overview']['longs']/1e6:.1f}M / S=${ih_btc['overview']['shorts']/1e6:.1f}M)")
    print(f"  Profile Match : Raw r={r_raw:.3f} rho={rho_raw:.3f} | +-1-bin smoothed r={r_smooth:.3f} rho={rho_smooth:.3f}")
    print(f"  KeyLvl Match  : {len(cg_all_kl)} CG peaks vs {len(ih_all_kl)} IH peaks -> Med Price Err={np.median(errs_pct):.3f}% (Max={np.max(errs_pct):.3f}%)")
    assert len(ih_all_kl) >= 4 and r_smooth > 0.55 and np.median(errs_pct) < 0.35

    # 2. SOL Live 7d & 12h vs SOL.json (point-in-time aligned to SOL.json updateTime!) + Legend Screenshot Levels
    with open("data/telemetry/assets/SOL.json", encoding="utf-8") as f:
        sol_json = json.load(f)
    sol_sm7 = sol_json["liquidations"]["stopmap"]["m1_coin_7d"]
    sm7_end_ms = int(sol_sm7.get("updateTime") or 0) or None
    if sm7_end_ms and sm7_end_ms < 1e12:
        sm7_end_ms *= 1000
    sol_kl7 = fetch_binance_klines("SOL", "30m", 336, end_ms=sm7_end_ms)
    sol_oi7 = fetch_binance_oi("SOL", "30m", 360, end_ms=(sm7_end_ms + 1_800_000) if sm7_end_ms else None)
    ih_sol7 = build_liq_heatmap(sol_kl7, sol_oi7, bar_minutes=30, model_id=1, mode="coin")

    sol_kl15_3d = fetch_binance_klines("SOL", "15m", 336)
    sol_oi15_3d = fetch_binance_oi("SOL", "15m", 360)
    ih_sol3d_m1 = build_liq_heatmap(sol_kl15_3d, sol_oi15_3d, bar_minutes=15, model_id=1, mode="coin")
    ih_sol3d_m2 = build_liq_heatmap(sol_kl15_3d, sol_oi15_3d, bar_minutes=15, model_id=2, mode="coin")
    ih_sol3d_m3 = build_liq_heatmap(sol_kl15_3d, sol_oi15_3d, bar_minutes=15, model_id=3, mode="coin")

    # Screenshot observed SOLUSDT Legend 15m wall prices (both active and historical swept)
    screenshot_levels = [75.82, 75.42, 75.12, 74.72, 74.52, 74.32, 74.02, 73.42, 72.52, 70.02, 69.62]
    ih_wall_and_kl_px = [w["price"] for w in ih_sol7["walls"]] + [k["price"] for k in ih_sol7["keyLevels"]["above"] + ih_sol7["keyLevels"]["below"]]
    ih_wall_and_kl_px += [w["price"] for w in ih_sol3d_m1["walls"]]
    scr_errs = [(sp, min(ih_wall_and_kl_px, key=lambda x: abs(x - sp))) for sp in screenshot_levels]
    scr_pct_errs = [abs(a - b) / a * 100.0 for a, b in scr_errs]

    cg_sol7_px = [x["price"] for x in sol_sm7["keyLevels"]["above"] + sol_sm7["keyLevels"]["below"]]
    ih_sol7_px = [k["price"] for k in ih_sol7["keyLevels"]["above"] + ih_sol7["keyLevels"]["below"]]
    cg_sol7_errs = [abs(p - min(ih_sol7_px, key=lambda x: abs(x - p))) / p * 100.0 for p in cg_sol7_px] if ih_sol7_px else []

    print("\n[BENCHMARK 2] SOL Live 3d/7d vs SOL.json & User Legend Screenshot (15m SOLUSDT)")
    print(f"  SOL 7d Step/Total : CG step=${sol_sm7['overview']['priceStep']:.3f} tot=${sol_sm7['overview']['total']/1e6:.2f}M | IH step=${ih_sol7['priceStep']:.3f} tot=${ih_sol7['overview']['total']/1e6:.2f}M")
    print(f"  SOL 7d KeyLevels  : {len(cg_sol7_px)} CG peaks matched by IH Med Err={np.median(cg_sol7_errs):.3f}%")
    print(f"  Screenshot Match  : {len(screenshot_levels)} Legend levels -> Med Err={np.median(scr_pct_errs):.3f}% (Max={np.max(scr_pct_errs):.3f}%)")
    for sp, near in scr_errs:
        print(f"    Legend={sp:5.2f} <-> InHouse={near:5.2f} (diff={near-sp:+.2f}, {abs(near-sp)/sp*100:.2f}%)")
    print("\n[BENCHMARK 3] Model 1 vs Model 2 vs Model 3 Scaling (SOL 3d Window)")
    for mod in (ih_sol3d_m1, ih_sol3d_m2, ih_sol3d_m3):
        print(f"  {mod['modelName']:34s} | step=${mod['priceStep']:.4f} | total=${mod['overview']['total']/1e6:7.2f}M | top_wall=${mod['overview']['largestLevel']/1e6:6.2f}M | vol_sigma={mod['volatility']['sigma_bar_pct']:.3f}%")

    assert np.median(scr_pct_errs) < 0.50 and np.median(cg_sol7_errs) < 0.65
    print("\nALL IN-HOUSE LIQUIDATION BENCHMARK ASSERTIONS: PASS")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="In-House Liquidation Heatmap & Walls Engine")
    ap.add_argument("--sym", default="BTC", help="Symbol e.g. BTC, ETH, SOL")
    ap.add_argument("--range", dest="win_range", default="3d", choices=list(RANGE_SPECS.keys()))
    ap.add_argument("--model", type=int, default=1, choices=[1, 2, 3])
    ap.add_argument("--mode", default="coin", choices=["coin", "pair"])
    ap.add_argument("--benchmark", action="store_true", help="Run CoinGlass vs In-House verification suite")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args()

    if args.benchmark:
        return run_benchmark()

    interval, bar_min, bars = RANGE_SPECS[args.win_range]
    kl = fetch_binance_klines(args.sym, interval, bars)
    oi = fetch_binance_oi(args.sym, interval, bars)
    res = build_liq_heatmap(kl, oi, bar_minutes=bar_min, model_id=args.model, mode=args.mode)
    payload = {k: v for k, v in res.items() if not k.startswith("_")}
    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"=== In-House {payload['modelName']} | {args.sym} {args.win_range} ({args.mode}) ===")
        print(f"Last=${payload['lastPrice']} | Step=${payload['priceStep']} | Grid={payload['cols']}x{payload['rows']} | Births={payload['births']}")
        print(f"Vol: bar_sigma={payload['volatility']['sigma_bar_pct']}% ann={payload['volatility']['ann_vol_pct']}% span={payload['volatility']['window_span_pct']}%")
        ov = payload["overview"]
        print(f"Overview: Total=${ov['total']/1e6:.2f}M | Longs=${ov['longs']/1e6:.2f}M | Shorts=${ov['shorts']/1e6:.2f}M | Largest=${ov['largestLevel']/1e6:.2f}M")
        print("Key Above (Shorts):", [(k["price"], round(k["usd"]/1e6, 2), f"{k['distPct']:+.2f}%") for k in payload["keyLevels"]["above"][:5]])
        print("Key Below (Longs) :", [(k["price"], round(k["usd"]/1e6, 2), f"{k['distPct']:+.2f}%") for k in payload["keyLevels"]["below"][:5]])
        print("Top Active Walls  :", [(w["price"], round(w["peak_usd"]/1e6, 2), w["side"], w["start_utc"], w["status"]) for w in payload["walls"][:8]])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
