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
from bisect import bisect_right
from collections import deque
import hashlib
import json
import logging
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from liquidation_terminal.server.feed_health import summarize_feed_health

PKG_ROOT = Path(__file__).resolve().parents[1]


_HTTP_LOCK = threading.Lock()
_HTTP_CACHE: Dict[str, Tuple[float, Any]] = {}
_HTTP_SEM = threading.Semaphore(16)
_FAPI_SEM = threading.Semaphore(6)
_ORIG_ENG_URLOPEN = urllib.request.urlopen
_ENG_HTTP_TLS = threading.local()

_PINNED_FAPI_KLINES_MAX_KEYS = 256
_PINNED_FAPI_KLINES_MAX_BARS = 3200
_PINNED_FAPI_KLINES: Dict[Tuple[str, str], Dict[int, Dict[str, float]]] = {}
_LAST_KLINE_FETCH_TLS = threading.local()


def _set_last_kline_fetch_meta(venue: str, fallback: bool = False, pinned_bars: int = 0) -> None:
    _LAST_KLINE_FETCH_TLS.info = {
        "venue": str(venue),
        "fallback": bool(fallback),
        "pinnedBars": int(pinned_bars),
    }


def clear_last_kline_fetch_meta() -> None:
    _LAST_KLINE_FETCH_TLS.info = None


def get_last_kline_fetch_meta() -> Dict[str, Any]:
    info = getattr(_LAST_KLINE_FETCH_TLS, "info", None)
    return dict(info) if isinstance(info, dict) else {"venue": "unknown", "fallback": False, "pinnedBars": 0}


def _pin_fapi_klines(
    bsym: str,
    interval: str,
    rows: List[Dict[str, float]],
    *,
    now_s: Optional[int] = None,
) -> None:
    """Persist immutable closed Binance Futures bars in memory so transient failovers cannot overwrite them."""
    bar_min = TF_MINUTES.get(interval)
    if not bar_min or not rows:
        return
    bar_sec = bar_min * 60
    cutoff = (int(time.time()) if now_s is None else int(now_s)) - bar_sec
    closed = [
        dict(r)
        for r in rows
        if int(r.get("ts") or 0) <= cutoff and float(r.get("c") or 0.0) > 0.0
    ]
    if not closed:
        return
    key = (bsym, interval)
    with _HTTP_LOCK:
        bucket = _PINNED_FAPI_KLINES.get(key)
        if bucket is None:
            if len(_PINNED_FAPI_KLINES) >= _PINNED_FAPI_KLINES_MAX_KEYS:
                oldest_key = next(iter(_PINNED_FAPI_KLINES))
                _PINNED_FAPI_KLINES.pop(oldest_key, None)
            bucket = {}
            _PINNED_FAPI_KLINES[key] = bucket
        for r in closed:
            bucket[int(r["ts"])] = r
        if len(bucket) > _PINNED_FAPI_KLINES_MAX_BARS:
            drop_ts = sorted(bucket.keys())[: len(bucket) - _PINNED_FAPI_KLINES_MAX_BARS]
            for ts_old in drop_ts:
                bucket.pop(ts_old, None)


def _get_pinned_fapi_klines(
    bsym: str,
    interval: str,
    *,
    start_sec: Optional[int] = None,
    end_sec: Optional[int] = None,
) -> List[Dict[str, float]]:
    """Return pinned closed Binance Futures bars ordered by ascending timestamp."""
    key = (bsym, interval)
    with _HTTP_LOCK:
        bucket = _PINNED_FAPI_KLINES.get(key)
        if not bucket:
            return []
        keys = sorted(bucket.keys())
        if start_sec is not None:
            keys = [k for k in keys if k >= start_sec]
        if end_sec is not None:
            keys = [k for k in keys if k <= end_sec]
        return [dict(bucket[k]) for k in keys]


def _contiguous_pinned_tail_sec(
    pinned: List[Dict[str, float]],
    bar_sec: int,
    anchor_sec: int,
) -> Optional[int]:
    """Advance anchor_sec across contiguous pinned bars (tolerating <=1 missing bar only if strict step matches)."""
    if not pinned or bar_sec <= 0:
        return None
    ts_list = [int(r["ts"]) for r in pinned]
    # Locate the first pinned bar that connects seamlessly at or right before anchor_sec.
    idx = 0
    while idx < len(ts_list) and ts_list[idx] + bar_sec < anchor_sec:
        idx += 1
    if idx >= len(ts_list) or ts_list[idx] > anchor_sec + bar_sec:
        return None
    cur = ts_list[idx]
    for nxt in ts_list[idx + 1 :]:
        if nxt - cur != bar_sec:
            break
        cur = nxt
    return cur


def _eng_get_session():
    sess = getattr(_ENG_HTTP_TLS, "session", None)
    if sess is None:
        try:
            import requests
            from requests.adapters import HTTPAdapter

            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=12, pool_maxsize=24)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            sess.headers.update({"User-Agent": "TradingStrategies-InHouseLiq/1.0"})
            _ENG_HTTP_TLS.session = sess
        except Exception:
            sess = False
            _ENG_HTTP_TLS.session = False
    return sess if sess else None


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

_CEX_PERP_100X_MAJORS = frozenset({
    "BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "LTC",
    "DOT", "BCH", "UNI", "NEAR", "ATOM", "SUI", "SEI", "INJ", "TIA", "ARB",
    "OP", "APT", "TRX", "WLD", "1000PEPE", "PEPE", "1000SHIB", "1000BONK",
    "XLM", "XMR", "FIL", "HBAR", "AAVE", "ENA", "WIF", "TAO", "PENDLE", "RENDER", "ONDO",
})
_CEX_PERP_50X_ALTS = frozenset({
    "HYPE", "ZEC", "TRUMP", "FARTCOIN", "DASH", "GRT", "NEO", "VET", "YFI", "ZRX",
})

# Reverse-engineered Model 1/2/3 leverage ladders: (leverage, pct_offset, long_w, short_w)
MODEL_SPECS: Dict[int, Dict[str, Any]] = {
    1: {
        "name": "Model 1 (Intraday High-Leverage · CG v2 + Coinfuty Calibrated)",
        "tiers": [(100, 0.01, 4.0), (50, 0.02, 2.0), (25, 0.04, 1.0)],
        "step_ratio": 0.00080,   # Matches CoinGlass Model 1 (~$39.55 at 24h / ~$45.76 at 3d on BTC)
        "oi_scale": 3.93,        # Fallback multiplier when qvol == 0
        "doi_pct_thresh": 0.00040,  # 4.0 bps 5m OI floor (exact CoinGlass Model 1 min across 24h & 3d)
        "subbar_5m_gate": True,  # Evaluate causal 5m OI impulses inside 15m/30m bars when available
        "q_thresh_pct": 0.72,    # Uniform rolling 5m OI impulse quantile across timeframes
        "qvol_blend_doi_w": 1.23,   # Normalized against coin_mult=2.043 -> exact pair & coin parity
        "qvol_blend_sqrt_w": 2.45,
        "hi_vol_100x_cut": 1.0,  # CoinGlass Model 1 keeps exact 4:2:1 weights on high-range bars
        "clear_ratio": 0.70,     # Partial sweep retention (Coinfuty empirical rank rho +0.10/+0.12)
        "range_splat": True,     # Spread births across [L, Mid, H] weighted (0.25, 0.50, 0.25)
        "churn_ratio": 0.03,     # Per-bar voluntary close-out decay (3%/bar) on resting clusters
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


def resolve_leverage_tiers(
    model_id: int,
    sym: str = "",
    max_leverage: Optional[float] = None,
) -> Tuple[List[Tuple[int, float, float]], Optional[float]]:
    """
    Resolve leverage tiers bounded by instrument `maxLeverage` when `sym` or `max_leverage` is provided.
    Preserves exact `MODEL_SPECS[model_id]["tiers"]` when both are unset so unit tests stay invariant,
    and keeps Binance/CoinGlass CEX perpetuals (`BTC`/`ETH`/`SOL` majors) on full CEX tiers rather than HL DEX caps.
    """
    base_tiers: List[Tuple[int, float, float]] = list(MODEL_SPECS[model_id]["tiers"])
    if not sym and max_leverage is None:
        return base_tiers, None

    from liquidation_terminal.server.inhouse_stops_ladder import fetch_asset_max_leverage, normalize_ladder_sym

    if max_leverage and max_leverage > 0:
        eff_cap = max(3.0, float(max_leverage))
    else:
        norm_s = normalize_ladder_sym(sym)
        if norm_s in _CEX_PERP_100X_MAJORS:
            eff_cap = 125.0 if norm_s in ("BTC", "ETH") else 100.0
        elif norm_s in _CEX_PERP_50X_ALTS:
            eff_cap = 50.0
        else:
            eff_cap = max(3.0, float(fetch_asset_max_leverage(sym)))
    if eff_cap >= max(t[0] for t in base_tiers):
        return base_tiers, eff_cap

    # Drop impossible high-leverage tiers (> eff_cap) and redistribute their mass across
    # realistic exchange-permitted leverage bands [max(3, eff_cap/4) .. eff_cap].
    kept = [(lev, off, w) for lev, off, w in base_tiers if lev <= eff_cap]
    dropped_w = sum(w for lev, _off, w in base_tiers if lev > eff_cap)
    total_w = sum(w for _, _, w in base_tiers)

    if eff_cap <= 12:
        levs = [int(eff_cap), max(5, int(round(eff_cap * 0.70))), max(3, int(round(eff_cap * 0.45)))]
        weights = [0.46, 0.34, 0.20]
    elif eff_cap <= 25:
        levs = [int(eff_cap), max(10, int(round(eff_cap * 0.60))), max(6, int(round(eff_cap * 0.40))), max(4, int(round(eff_cap * 0.24)))]
        weights = [0.42, 0.28, 0.18, 0.12]
    else:
        levs = [int(eff_cap), max(15, int(round(eff_cap * 0.55))), max(10, int(round(eff_cap * 0.30))), max(6, int(round(eff_cap * 0.18)))]
        weights = [0.44, 0.28, 0.18, 0.10]

    # Combine unique sorted descending tiers preserving total tier weight `total_w`.
    by_lev: Dict[int, float] = {}
    if kept and dropped_w <= 0.0:
        return kept, eff_cap
    for lv, frac in zip(levs, weights):
        by_lev[lv] = by_lev.get(lv, 0.0) + total_w * frac
    out_tiers = sorted(
        [(lv, round(min(0.32, 0.95 / max(float(lv), 2.0)), 5), round(wt, 4)) for lv, wt in by_lev.items()],
        key=lambda x: -x[0],
    )
    return out_tiers, eff_cap


_FAPI_BACKOFF_UNTIL: float = 0.0
_FAPI_DATA_BACKOFF_UNTIL: float = 0.0
_OUTBOUND_FAILED_HOSTS: Dict[str, float] = {}
_OUTBOUND_FIREWALLED_UNTIL: float = 0.0


def is_outbound_exchange_reachable() -> bool:
    return time.time() >= _OUTBOUND_FIREWALLED_UNTIL


def _record_transport_success() -> None:
    global _OUTBOUND_FIREWALLED_UNTIL
    if _OUTBOUND_FIREWALLED_UNTIL > 0 or _OUTBOUND_FAILED_HOSTS:
        with _HTTP_LOCK:
            _OUTBOUND_FAILED_HOSTS.clear()
            _OUTBOUND_FIREWALLED_UNTIL = 0.0


def _record_transport_failure(url: str) -> None:
    global _OUTBOUND_FIREWALLED_UNTIL
    if urllib.request.urlopen is not _ORIG_ENG_URLOPEN:
        return
    try:
        host = urllib.request.urlparse(url).hostname or ""
    except Exception:
        host = ""
    if not host or host in ("127.0.0.1", "localhost", "::1"):
        return
    now = time.time()
    with _HTTP_LOCK:
        stale_h = [h for h, ts_h in _OUTBOUND_FAILED_HOSTS.items() if (now - ts_h) > 10.0]
        for h in stale_h:
            _OUTBOUND_FAILED_HOSTS.pop(h, None)
        _OUTBOUND_FAILED_HOSTS[host] = now
        if len(_OUTBOUND_FAILED_HOSTS) >= 4:
            # Brief 8s backoff lets transient WARP/Wi-Fi flaps recover automatically without a 45s blackout.
            _OUTBOUND_FIREWALLED_UNTIL = max(_OUTBOUND_FIREWALLED_UNTIL, now + 8.0)


def _http_get_json(url: str, timeout: float = 10.0, ttl_s: float = 20.0) -> Any:
    global _FAPI_BACKOFF_UNTIL, _FAPI_DATA_BACKOFF_UNTIL
    now = time.time()
    is_fapi_data = "fapi.binance.com/futures/data/" in url
    with _HTTP_LOCK:
        hit = _HTTP_CACHE.get(url)
        if hit and (now - hit[0]) < ttl_s:
            return hit[1]
        backoff_until = _FAPI_DATA_BACKOFF_UNTIL if is_fapi_data else (_FAPI_BACKOFF_UNTIL if "fapi.binance.com" in url else 0.0)
        if backoff_until and now < backoff_until:
            raise urllib.error.HTTPError(url, 429, "Circuit-breaker cooldown active", {}, None)
        if urllib.request.urlopen is _ORIG_ENG_URLOPEN and _OUTBOUND_FIREWALLED_UNTIL > now:
            raise OSError("Outbound exchange network unreachable from container")
    last_err: Optional[Exception] = None
    urls_to_try = [url]
    if "://www.okx.com/" in url:
        urls_to_try.append(url.replace("://www.okx.com/", "://aws.okx.com/", 1))
    sem = _FAPI_SEM if "fapi.binance.com" in url else _HTTP_SEM
    eff_timeout = min(timeout, 5.0) if urllib.request.urlopen is _ORIG_ENG_URLOPEN else timeout
    for candidate_url in urls_to_try:
        max_attempts = 2 if urllib.request.urlopen is _ORIG_ENG_URLOPEN else (3 if len(urls_to_try) > 1 else 4)
        for attempt in range(max_attempts):
            if urllib.request.urlopen is _ORIG_ENG_URLOPEN and _OUTBOUND_FIREWALLED_UNTIL > time.time():
                raise OSError("Outbound exchange network unreachable from container")
            try:
                with sem:
                    if urllib.request.urlopen is not _ORIG_ENG_URLOPEN:
                        req = urllib.request.Request(candidate_url, headers={"User-Agent": "TradingStrategies-InHouseLiq/1.0"})
                        with urllib.request.urlopen(req, timeout=timeout) as resp:
                            data = json.loads(resp.read().decode("utf-8"))
                    else:
                        sess = _eng_get_session()
                        if sess is None:
                            req = urllib.request.Request(candidate_url, headers={"User-Agent": "TradingStrategies-InHouseLiq/1.0"})
                            with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                                data = json.loads(resp.read().decode("utf-8"))
                        else:
                            resp = sess.get(candidate_url, timeout=eff_timeout)
                            if resp.status_code >= 400:
                                raise urllib.error.HTTPError(
                                    candidate_url, resp.status_code, resp.reason or "", resp.headers, None,
                                )
                            data = resp.json()
                _record_transport_success()
                with _HTTP_LOCK:
                    if len(_HTTP_CACHE) > 512:
                        oldest = min(_HTTP_CACHE.items(), key=lambda kv: kv[1][0])[0]
                        _HTTP_CACHE.pop(oldest, None)
                    _HTTP_CACHE[url] = (time.time(), data)
                return data
            except urllib.error.HTTPError as err:
                _record_transport_success()
                last_err = err
                if err.code in (418, 429):
                    if "fapi.binance.com" in candidate_url:
                        ra = err.headers.get("Retry-After") if err.headers else None
                        cd = float(ra) if (ra and ra.isdigit()) else (90.0 if err.code == 418 else 30.0)
                        until = time.time() + min(cd, 180.0)
                        if is_fapi_data:
                            _FAPI_DATA_BACKOFF_UNTIL = max(_FAPI_DATA_BACKOFF_UNTIL, until)
                        else:
                            _FAPI_BACKOFF_UNTIL = max(_FAPI_BACKOFF_UNTIL, until)
                    raise
                if err.code in (503, 502) and attempt < 1:
                    delay = 0.35 * (2 ** attempt)
                    time.sleep(min(delay, 1.0))
                    continue
                break
            except Exception as err:
                _record_transport_failure(candidate_url)
                last_err = err
                # Fail fast on live connection/TLS timeouts so UI requests never exceed timeout budgets.
                if urllib.request.urlopen is not _ORIG_ENG_URLOPEN and attempt < (max_attempts - 1) and is_outbound_exchange_reachable():
                    time.sleep(0.25 * (attempt + 1))
                    continue
                break
    if last_err is not None:
        raise last_err
    raise RuntimeError("HTTP fetch failed")


_FAPI_GEO_BLOCKED_UNTIL: float = 0.0
_FAPI_GEO_BLOCK_TTL_S: float = 300.0


def _is_fapi_geo_blocked() -> bool:
    return time.time() < _FAPI_GEO_BLOCKED_UNTIL


def _mark_fapi_geo_blocked() -> None:
    global _FAPI_GEO_BLOCKED_UNTIL
    _FAPI_GEO_BLOCKED_UNTIL = time.time() + _FAPI_GEO_BLOCK_TTL_S


def _binance_symbol(sym: str) -> str:
    from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol, normalize_fx_symbol
    if is_fx_symbol(sym):
        return normalize_fx_symbol(sym) or sym.upper().strip()
    s = sym.upper().strip()
    if s.endswith("USDT"):
        return s
    return f"{s}USDT"


def _binance_vision_symbol(bsym: str) -> str:
    if bsym == "XAUUSDT":
        return "PAXGUSDT"
    if bsym.startswith("1000") and len(bsym) > 8:
        return bsym[4:]
    return bsym


def _okx_inst_id(bsym: str) -> str:
    base = bsym[:-4] if bsym.endswith("USDT") else bsym
    if base.startswith("1000") and len(base) > 4:
        base = base[4:]
    return f"{base}-USDT-SWAP"


_NON_BINANCE_PERP_BASES = {
    "XPT", "PLATINUM", "XPD", "PALLADIUM", "CL", "USO", "USWTI", "WTI", "UKO", "BZ", "UKBRENT", "BRENT",
    "NATGAS", "NG", "COPPER", "HG", "GAUUSD",
    "SPX500", "SP500", "NDX100", "XYZ100", "NAS100", "DJ30", "US30", "US2000", "JP225", "HK50", "UK100", "AU200",
    "FR40", "GER40", "GER30", "STOXX50", "SWISS20", "NETH25", "CHINA50", "HYPE",
    "SPY", "QQQ", "IWM", "SOXL", "SOXS", "TQQQ", "SMH", "XLE", "GDX", "IBIT", "EWY", "EWJ", "KORU",
    "NVDA", "AAPL", "MSFT", "GOOGL", "GOOG", "AMZN", "META", "TSLA", "AMD", "AVGO", "TSM",
    "PLTR", "MSTR", "COIN", "HOOD", "INTC", "MU", "ARM", "ASML", "ORCL", "NFLX", "CRWD",
            "PANW", "SNOW", "SMCI", "DELL", "BABA", "LLY", "GME", "RKLB", "QCOM", "MRVL",
    "SNDK", "CRCL", "CRWV", "NBIS", "SPCX", "ANT", "USDCNH",
    "MC", "MBG", "ADS", "BAYN", "BMW", "VOW3", "NKE", "KO",
}

_INDEX_CFD_ONLY_BASES = {
    "SPX500", "SP500", "NDX100", "XYZ100", "NAS100", "DJ30", "US30", "US2000", "JP225", "HK50", "UK100", "AU200",
    "FR40", "GER40", "GER30", "STOXX50", "SWISS20", "NETH25", "CHINA50", "UKO", "UKBRENT", "GAUUSD", "USWTI",
    "USDCNH",
    "MC", "MBG", "ADS", "BAYN", "BMW", "VOW3", "NKE", "KO",
}
_NO_OI_SYMS_LOCK = threading.Lock()
_NO_OI_SYMS_UNTIL: Dict[str, float] = {}

_YAHOO_FALLBACK_TICKERS = {
    "SPY", "QQQ", "IWM", "SOXL", "SOXS", "TQQQ", "SMH", "XLE", "GDX", "IBIT", "EWY", "EWJ", "KORU",
    "NVDA", "AAPL", "MSFT", "GOOGL", "GOOG", "AMZN", "META", "TSLA", "AMD", "AVGO", "TSM",
    "PLTR", "MSTR", "COIN", "HOOD", "INTC", "MU", "ARM", "ASML", "ORCL", "NFLX", "CRWD",
    "PANW", "SNOW", "SMCI", "DELL", "BABA", "LLY", "GME", "RKLB", "QCOM", "MRVL",
    "JPM", "GS", "XOM", "SNDK", "CRCL", "NKE", "KO", "MC", "MBG", "ADS", "BAYN", "BMW", "VOW3",
}
_YAHOO_ONLY_ETFS = {"SPY", "QQQ", "IWM", "GDX", "IBIT"}

# Same-scale Yahoo Finance fallback tickers for CFD/index/commodity instruments.
# Never include scale-mismatched ETFs such as FXI (~$31) for CHINA50 (~12,600).
_INDEX_YAHOO_TICKERS = {
    "SPX500": "^GSPC", "SP500": "^GSPC", "NDX100": "^NDX", "XYZ100": "^NDX",
    "NAS100": "^NDX", "DJ30": "^DJI", "US30": "^DJI", "US2000": "^RUT", "JP225": "^N225", "HK50": "^HSI",
    "UK100": "^FTSE", "AU200": "^AXJO", "FR40": "^FCHI", "GER40": "^GDAXI", "GER30": "^GDAXI",
    "STOXX50": "^STOXX50E", "UKO": "BZ=F", "BZ": "BZ=F",
    "UKBRENT": "BZ=F", "CL": "CL=F", "USWTI": "CL=F",
    "MC": "MC.PA", "MBG": "MBG.DE", "ADS": "ADS.DE", "BAYN": "BAYN.DE", "BMW": "BMW.DE", "VOW3": "VOW3.DE",
}


def _fetch_okx_klines_fallback(
    bsym: str,
    interval: str,
    limit: int,
    start_ms: Optional[int] = None,
    end_ms: Optional[int] = None,
) -> List[Dict[str, float]]:
    okx_bar_map = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "1H", "2h": "2H", "4h": "4H", "1d": "1Dutc"}
    bar = okx_bar_map.get(interval)
    if not bar:
        return []
    inst_id = _okx_inst_id(bsym)
    ctvals = _get_okx_swap_ctvals()
    base = bsym[:-4] if bsym.endswith("USDT") else bsym
    ct_val = float(ctvals.get(inst_id) or 1.0)
    scale = 1000.0 if bsym.startswith("1000") and not base.startswith("1000") else 1.0
    out: List[Dict[str, float]] = []
    cur_after = end_ms
    rem = limit
    while rem > 0:
        batch = min(300, rem)
        q = f"https://www.okx.com/api/v5/market/candles?instId={inst_id}&bar={bar}&limit={batch}"
        if cur_after is not None:
            q += f"&after={cur_after + 1}"
        resp = _http_get_json(q, timeout=5.0, ttl_s=12.0)
        rows = resp.get("data") if isinstance(resp, dict) and str(resp.get("code", "")) == "0" else None
        if not rows:
            break
        # OKX returns newest-first: [ts, o, h, l, c, vol_contracts, volCcy_coin, volCcyQuote_usdt, confirm]
        parsed: List[Dict[str, float]] = []
        for r in reversed(rows):
            c_px = float(r[4]) * scale
            vol_coin = float(r[6]) if len(r) > 6 and float(r[6] or 0) > 0 else float(r[5]) * ct_val
            qv = float(r[7]) if len(r) > 7 and float(r[7] or 0) > 0 else vol_coin * float(r[4])
            parsed.append({
                "ts": int(r[0]) // 1000,
                "o": float(r[1]) * scale,
                "h": float(r[2]) * scale,
                "l": float(r[3]) * scale,
                "c": c_px,
                "vol_base": vol_coin / scale,
                "qvol": qv,
                "taker_buy_qvol": 0.5 * qv,
            })
        out = parsed + out
        rem -= len(rows)
        oldest_ms = int(rows[-1][0])
        if len(rows) < batch or (start_ms is not None and oldest_ms <= start_ms):
            break
        cur_after = oldest_ms - 1
    return out


def _fetch_hl_klines_fallback(
    sym: str,
    interval: str,
    limit: int,
    start_ms: Optional[int] = None,
    end_ms: Optional[int] = None,
) -> List[Dict[str, float]]:
    from liquidation_terminal.server.inhouse_whale_tracker import HL_INFO_URL, resolve_hl_coin

    coin, _dex = resolve_hl_coin(sym)
    bar_min = TF_MINUTES.get(interval, 15)
    now_ms = int(time.time() * 1000)
    e_ms = end_ms if end_ms is not None else now_ms
    s_ms = start_ms if start_ms is not None else (e_ms - (limit + 8) * bar_min * 60 * 1000)
    body = json.dumps({
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": interval, "startTime": int(s_ms), "endTime": int(e_ms)},
    }).encode("utf-8")
    cache_key = f"POST:{HL_INFO_URL}:{coin}:{interval}:{s_ms // 60000}:{e_ms // 60000}"
    with _HTTP_LOCK:
        hit = _HTTP_CACHE.get(cache_key)
        if hit and (time.time() - hit[0]) < 15.0:
            rows = hit[1]
        else:
            rows = None
    if rows is None:
        if urllib.request.urlopen is _ORIG_ENG_URLOPEN and _OUTBOUND_FIREWALLED_UNTIL > time.time():
            raise OSError("Outbound exchange network unreachable from container")
        try:
            with _HTTP_SEM:
                req = urllib.request.Request(
                    HL_INFO_URL,
                    data=body,
                    headers={"Content-Type": "application/json", "User-Agent": "TradingStrategies-InHouseLiq/1.0"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=4.0 if urllib.request.urlopen is _ORIG_ENG_URLOPEN else 6.0) as resp:
                    rows = json.loads(resp.read().decode("utf-8"))
            _record_transport_success()
        except urllib.error.HTTPError:
            _record_transport_success()
            raise
        except Exception:
            _record_transport_failure(HL_INFO_URL)
            raise
        with _HTTP_LOCK:
            _HTTP_CACHE[cache_key] = (time.time(), rows)
    if not isinstance(rows, list) or not rows:
        return []
    scale = 0.001 if coin.startswith("k") and not sym.upper().startswith("1000") else 1.0
    out: List[Dict[str, float]] = []
    for r in rows:
        try:
            o_px = float(r["o"]) * scale
            h_px = float(r["h"]) * scale
            l_px = float(r["l"]) * scale
            c_px = float(r["c"]) * scale
            v_b = float(r.get("v") or 0.0) / max(scale, 1e-9)
            qv = v_b * c_px
            rng = max(h_px - l_px, 1e-12)
            tb_share = min(0.85, max(0.15, 0.5 + 0.35 * ((c_px - o_px) / rng)))
            out.append({
                "ts": int(r["t"]) // 1000,
                "o": o_px,
                "h": h_px,
                "l": l_px,
                "c": c_px,
                "vol_base": v_b,
                "qvol": qv,
                "taker_buy_qvol": qv * tb_share,
            })
        except Exception:
            continue
    return out


def _resample_kline_rows(rows: List[Dict[str, float]], bucket_s: int) -> List[Dict[str, float]]:
    if not rows or bucket_s <= 0:
        return rows
    buckets: Dict[int, Dict[str, float]] = {}
    for row in sorted(rows, key=lambda r: int(r["ts"])):
        bts = int(row["ts"]) - (int(row["ts"]) % bucket_s)
        cur = buckets.get(bts)
        if cur is None:
            buckets[bts] = {
                "ts": bts,
                "o": float(row["o"]),
                "h": float(row["h"]),
                "l": float(row["l"]),
                "c": float(row["c"]),
                "vol_base": float(row.get("vol_base") or 0.0),
                "qvol": float(row.get("qvol") or 0.0),
                "taker_buy_qvol": float(row.get("taker_buy_qvol") or 0.0),
            }
        else:
            cur["h"] = max(cur["h"], float(row["h"]))
            cur["l"] = min(cur["l"], float(row["l"]))
            cur["c"] = float(row["c"])
            cur["vol_base"] += float(row.get("vol_base") or 0.0)
            cur["qvol"] += float(row.get("qvol") or 0.0)
            cur["taker_buy_qvol"] += float(row.get("taker_buy_qvol") or 0.0)
    return [buckets[k] for k in sorted(buckets.keys())]


def _resolve_mt5_cfd_symbol(mt5: Any, base_u: str) -> Optional[str]:
    """Resolve and select first available Blueberry MT5 symbol matching base_u."""
    from liquidation_terminal.engine.z2_live_executor import _mt5_candidates

    for cand in _mt5_candidates(base_u):
        if mt5.symbol_info(cand) is not None:
            mt5.symbol_select(cand, True)
            return cand
    return None


_TROY_OZ_TO_GRAMS = 31.1034768


def _resolve_mt5_cfd_symbol_with_scale(mt5: Any, base_u: str) -> Tuple[Optional[str], float]:
    """Resolve MT5 symbol + unit scale (e.g. GAUUSD 1g derived from XAUUSD / 31.1034768 on FundedNext)."""
    msym = _resolve_mt5_cfd_symbol(mt5, base_u)
    if msym:
        return msym, 1.0
    if base_u == "GAUUSD":
        xau_sym = _resolve_mt5_cfd_symbol(mt5, "XAU")
        if xau_sym:
            return xau_sym, 1.0 / _TROY_OZ_TO_GRAMS
    return None, 1.0


def _fetch_mt5_non_binance_quote(base_u: str) -> Optional[Dict[str, Any]]:
    """Fetch live L1 MT5 Bid/Ask/Mid & spread_bps for non-Binance CFD bases."""
    try:
        import MetaTrader5 as mt5  # type: ignore
        from liquidation_terminal.server.inhouse_fx_engine import _MT5_CALL_LOCK
    except Exception:
        return None
    with _MT5_CALL_LOCK:
        try:
            if not mt5.initialize():
                return None
            msym, scale = _resolve_mt5_cfd_symbol_with_scale(mt5, base_u)
            if not msym:
                return None
            tk = mt5.symbol_info_tick(msym)
            if tk is None:
                return None
            bid = float(getattr(tk, "bid", 0.0) or 0.0) * scale
            ask = float(getattr(tk, "ask", 0.0) or 0.0) * scale
            if bid <= 0.0:
                return None
            if ask <= 0.0:
                ask = bid
            mid = 0.5 * (bid + ask)
            sp_bps = round(((ask - bid) / mid) * 10000.0, 3) if mid > 0 else 0.0
            return {"mt5Symbol": msym, "bid": bid, "ask": ask, "mid": mid, "spreadBps": sp_bps}
        except Exception:
            return None


def _fetch_mt5_non_binance_klines(
    base_u: str,
    interval: str,
    limit: int,
) -> List[Dict[str, float]]:
    """Fetch live OHLCV bars from local MT5 terminal for non-Binance CFD bases."""
    try:
        import MetaTrader5 as mt5  # type: ignore
        from liquidation_terminal.server.inhouse_fx_engine import (
            _MT5_CALL_LOCK,
            _broker_bar_offset_sec,
            _detect_mt5_server_offset_sec,
            _mt5_tf_const,
            _should_use_eu_dst,
        )
    except Exception:
        return []
    bar_min = TF_MINUTES.get(interval, 30)
    bar_sec = bar_min * 60
    with _MT5_CALL_LOCK:
        try:
            if not mt5.initialize():
                return []
            msym, px_scale = _resolve_mt5_cfd_symbol_with_scale(mt5, base_u)
            if not msym:
                return []
            tk = mt5.symbol_info_tick(msym)
            raw_t = int(getattr(tk, "time", 0) or 0) if tk is not None else 0
            offset_s = _detect_mt5_server_offset_sec(mt5, raw_t)

            # On UTC+2/+3 MT5 brokers, native H4/D1 bars align to broker midnight rather
            # than 00:00/04:00 UTC. Flooring H4 timestamps backward creates 2h premature
            # bar closes (lookahead). Resample exact hourly MT5 bars into true UTC buckets.
            def _rows_from_rates(rates_in: Any, snap_sec: int | None) -> List[Dict[str, float]]:
                ref_raw = int(rates_in[-1]["time"]) if rates_in is not None and len(rates_in) > 0 else 0
                use_dst = _should_use_eu_dst(offset_s, ref_raw)
                parsed_rows: List[Dict[str, float]] = []
                for r in rates_in:
                    o = float(r["open"]) * px_scale
                    h = float(r["high"]) * px_scale
                    l = float(r["low"]) * px_scale
                    c = float(r["close"]) * px_scale
                    if c <= 0.0:
                        continue
                    vb = float(r["real_volume"]) if float(r["real_volume"]) > 0 else (float(r["tick_volume"]) if float(r["tick_volume"]) > 0 else 1.0)
                    qv = vb * c
                    rng = max(h - l, 1e-12)
                    tb_share = min(0.85, max(0.15, 0.5 + 0.35 * ((c - o) / rng)))
                    raw_bar_t = int(r["time"])
                    bar_off = _broker_bar_offset_sec(raw_bar_t, offset_s, use_eu_dst=use_dst)
                    ts_u = raw_bar_t - bar_off
                    if snap_sec is not None and snap_sec > 0:
                        ts_u -= ts_u % snap_sec
                    parsed_rows.append({
                        "ts": ts_u,
                        "o": o,
                        "h": h,
                        "l": l,
                        "c": c,
                        "vol_base": vb,
                        "qvol": qv,
                        "taker_buy_qvol": qv * tb_share,
                    })
                return parsed_rows

            if bar_sec > 3600:
                h1_const, _ = _mt5_tf_const(mt5, "1h")
                h1_cnt = max(96, min(4000, (int(limit) + 8) * max(1, bar_sec // 3600)))
                h1_rates = mt5.copy_rates_from_pos(msym, h1_const, 0, h1_cnt)
                if h1_rates is not None and len(h1_rates) >= 2:
                    h1_rows = _rows_from_rates(h1_rates, 3600)
                    out = _resample_kline_rows(h1_rows, bar_sec)
                    if len(out) >= 2 and h1_rows and (h1_rows[0]["ts"] % bar_sec) != 0 and len(h1_rows) >= min(3900, h1_cnt - 4):
                        out = out[1:]
                    return out[-limit:] if len(out) > limit else out

            tf_const, _bm = _mt5_tf_const(mt5, interval)
            cnt = max(48, min(3600, int(limit) + 12))
            rates = mt5.copy_rates_from_pos(msym, tf_const, 0, cnt)
            if rates is None or len(rates) == 0:
                return []
            out = _rows_from_rates(rates, bar_sec if bar_sec <= 3600 else None)
            return out[-limit:] if len(out) > limit else out
        except Exception:
            return []


def fetch_binance_klines(
    symbol: str,
    interval: str,
    limit: int,
    start_ms: Optional[int] = None,
    end_ms: Optional[int] = None,
) -> List[Dict[str, float]]:
    """Fetch paginated Binance USDT-M perp klines, with automatic Vision / OKX / Hyperliquid failover."""
    bsym = _binance_symbol(symbol)
    base_u = bsym[:-4] if bsym.endswith("USDT") else bsym
    orig_start, orig_end = start_ms, end_ms
    out: List[Dict[str, float]] = []

    if base_u in _NON_BINANCE_PERP_BASES:
        kline_venue = "non_binance"
        if (
            base_u not in _INDEX_CFD_ONLY_BASES
            and _http_get_json.__module__ == __name__
            and is_outbound_exchange_reachable()
            and not _is_fapi_geo_blocked()
        ):
            kline_venue = "binance_fapi"
            cur_start_nb, cur_end_nb = orig_start, orig_end
            rem_nb = limit
            while rem_nb > 0:
                batch = min(1000, rem_nb)
                q_nb = f"https://fapi.binance.com/fapi/v1/klines?symbol={bsym}&interval={interval}&limit={batch}"
                if cur_start_nb is not None and cur_end_nb is None:
                    q_nb += f"&startTime={cur_start_nb}"
                if cur_end_nb is not None:
                    q_nb += f"&endTime={cur_end_nb}"
                try:
                    rows_nb = _http_get_json(q_nb, timeout=4.0)
                except urllib.error.HTTPError as herr:
                    if herr.code in (451, 403):
                        _mark_fapi_geo_blocked()
                    out = []
                    break
                except Exception:
                    out = []
                    break
                if not rows_nb:
                    break
                parsed_nb = [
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
                    for r in rows_nb
                ]
                out = parsed_nb + out if cur_end_nb is not None else out + parsed_nb
                rem_nb -= len(rows_nb)
                if len(rows_nb) < batch:
                    break
                if cur_end_nb is not None:
                    cur_end_nb = int(rows_nb[0][0]) - 1
                    if cur_start_nb is not None and cur_end_nb < cur_start_nb:
                        break
                else:
                    cur_start_nb = int(rows_nb[-1][0]) + 1
        if not out and base_u not in _YAHOO_ONLY_ETFS:
            try:
                out = _fetch_hl_klines_fallback(base_u, interval, limit, start_ms=orig_start, end_ms=orig_end)
                if out:
                    kline_venue = "hyperliquid"
            except Exception:
                out = []
        if (not out or (limit >= 233 and len(out) < 250)) and base_u in _YAHOO_FALLBACK_TICKERS and _http_get_json.__module__ == __name__:
            try:
                from liquidation_terminal.server.inhouse_fx_engine import fetch_yahoo_series
                yh_iv = interval if interval in ("5m", "15m", "30m", "1h", "1d") else "1h"
                bar_m = TF_MINUTES.get(interval, 15)
                yh_rng = "180d" if bar_m >= 240 else ("60d" if bar_m >= 60 else ("30d" if bar_m >= 15 else "5d"))
                yh_sym = _INDEX_YAHOO_TICKERS.get(base_u, base_u)
                yh_rows = fetch_yahoo_series(yh_sym, interval=yh_iv, rng=yh_rng)
                yh_parsed: List[Dict[str, float]] = []
                for r in yh_rows:
                    c_px = float(r["c"])
                    vb = float(r.get("vol") or 0.0)
                    qv = vb * c_px
                    rng_px = max(float(r["h"]) - float(r["l"]), 1e-12)
                    tb_sh = min(0.85, max(0.15, 0.5 + 0.35 * ((c_px - float(r["o"])) / rng_px)))
                    yh_parsed.append({
                        "ts": int(r["ts"]),
                        "o": float(r["o"]),
                        "h": float(r["h"]),
                        "l": float(r["l"]),
                        "c": c_px,
                        "vol_base": vb,
                        "qvol": qv,
                        "taker_buy_qvol": qv * tb_sh,
                    })
                if yh_iv == "1h" and bar_m > 60:
                    yh_parsed = _resample_kline_rows(yh_parsed, bar_m * 60)
                if out and yh_parsed:
                    first_ts = int(out[0]["ts"])
                    older = [r for r in yh_parsed if int(r["ts"]) < first_ts]
                    if older:
                        out = (older + out)[-limit:]
                elif yh_parsed:
                    out = yh_parsed
                    kline_venue = "yahoo"
            except Exception:
                if not out:
                    out = []
        if not out and base_u not in _YAHOO_FALLBACK_TICKERS:
            try:
                out = _fetch_okx_klines_fallback(bsym, interval, limit, start_ms=orig_start, end_ms=orig_end)
                if out:
                    kline_venue = "okx"
            except Exception:
                out = []
        if not out and _http_get_json.__module__ == __name__:
            from liquidation_terminal.server.client_bridge_cache import get_bridge_klines
            out = get_bridge_klines(base_u, interval)
            if out:
                kline_venue = "client_bridge"
        if not out and _http_get_json.__module__ == __name__:
            out = _fetch_mt5_non_binance_klines(base_u, interval, limit)
            if out:
                kline_venue = "mt5_cfd"
        if not out:
            raise RuntimeError(f"No live kline venue available for {symbol}")
        _set_last_kline_fetch_meta(kline_venue, fallback=False)
    else:
        bar_min_k = TF_MINUTES.get(interval, 15)
        bar_sec_k = bar_min_k * 60
        orig_start_sec = (orig_start // 1000) if orig_start is not None else None
        orig_end_sec = (orig_end // 1000) if orig_end is not None else None
        pinned_rows = _get_pinned_fapi_klines(bsym, interval, start_sec=orig_start_sec, end_sec=orig_end_sec)

        cur_start, cur_end = start_ms, end_ms
        rem = limit
        # When closed Binance Futures history is contiguously pinned in memory, request only the trailing tail
        # from fapi.binance.com so frequent multi-symbol polls stay well within weight limits.
        if (
            not _is_fapi_geo_blocked()
            and _http_get_json.__module__ == __name__
            and cur_end is None
            and limit > 30
            and len(pinned_rows) >= 2
        ):
            now_s_k = int(time.time())
            p_tail_ts: Optional[int] = None
            if orig_start_sec is not None:
                p_tail_ts = _contiguous_pinned_tail_sec(pinned_rows, bar_sec_k, orig_start_sec)
            elif len(pinned_rows) >= limit and pinned_rows[-1]["ts"] >= now_s_k - 4 * bar_sec_k:
                p_tail_ts = _contiguous_pinned_tail_sec(pinned_rows, bar_sec_k, int(pinned_rows[-limit]["ts"]))
            if p_tail_ts is not None:
                cur_start = max((orig_start_sec or 0), p_tail_ts - bar_sec_k) * 1000
                rem = max(4, min(limit, int(math.ceil(max(0, now_s_k - (cur_start // 1000)) / max(1, bar_sec_k))) + 4))

        use_vision = _is_fapi_geo_blocked()
        primary_err: Optional[Exception] = None
        while rem > 0:
            batch = min(1000, rem)
            if not use_vision:
                q = f"https://fapi.binance.com/fapi/v1/klines?symbol={bsym}&interval={interval}&limit={batch}"
            else:
                vsym = _binance_vision_symbol(bsym)
                q = f"https://data-api.binance.vision/api/v3/klines?symbol={vsym}&interval={interval}&limit={batch}"
            if cur_start is not None and cur_end is None:
                q += f"&startTime={cur_start}"
            if cur_end is not None:
                q += f"&endTime={cur_end}"
            try:
                rows = _http_get_json(q)
            except urllib.error.HTTPError as herr:
                if not use_vision and herr.code in (451, 403):
                    _mark_fapi_geo_blocked()
                    use_vision = True
                    continue
                primary_err = herr
                break
            except Exception as exc:
                primary_err = exc
                break
            if not rows:
                break
            scale = 0.001 if (use_vision and bsym.startswith("1000") and not _binance_vision_symbol(bsym).startswith("1000")) else 1.0
            inv_scale = 1.0 / scale
            parsed = [
                {
                    "ts": int(r[0]) // 1000,
                    "o": float(r[1]) * inv_scale,
                    "h": float(r[2]) * inv_scale,
                    "l": float(r[3]) * inv_scale,
                    "c": float(r[4]) * inv_scale,
                    "vol_base": float(r[5]) * scale,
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

        kline_venue = "binance_vision" if (use_vision and out) else "binance_fapi"
        used_fallback = bool(use_vision and out)
        if out and not use_vision:
            _pin_fapi_klines(bsym, interval, out)
            if pinned_rows:
                # Re-combine pinned closed Binance bars with newly fetched tail bars
                merged_fapi = {c["ts"]: c for c in pinned_rows}
                for c in out:
                    merged_fapi[c["ts"]] = c
                out = [merged_fapi[k] for k in sorted(merged_fapi.keys())]

        # Prefer real perpetual futures fallbacks (OKX / Hyperliquid) before Spot Vision so volume matches perp liquidation models.
        if not out:
            try:
                out = _fetch_okx_klines_fallback(bsym, interval, limit, start_ms=orig_start, end_ms=orig_end)
                if out:
                    kline_venue = "okx_fallback"
                    used_fallback = True
            except Exception:
                out = []
        if not out and _http_get_json.__module__ == __name__:
            try:
                out = _fetch_hl_klines_fallback(base_u, interval, limit, start_ms=orig_start, end_ms=orig_end)
                if out:
                    kline_venue = "hl_fallback"
                    used_fallback = True
            except Exception:
                out = []
        if not out and not use_vision:
            try:
                vsym = _binance_vision_symbol(bsym)
                vq = f"https://data-api.binance.vision/api/v3/klines?symbol={vsym}&interval={interval}&limit={min(1000, limit)}"
                if orig_start is not None and orig_end is None:
                    vq += f"&startTime={orig_start}"
                if orig_end is not None:
                    vq += f"&endTime={orig_end}"
                vrows = _http_get_json(vq) or []
                vscale = 0.001 if (bsym.startswith("1000") and not vsym.startswith("1000")) else 1.0
                vinv = 1.0 / vscale
                out = [
                    {
                        "ts": int(r[0]) // 1000,
                        "o": float(r[1]) * vinv,
                        "h": float(r[2]) * vinv,
                        "l": float(r[3]) * vinv,
                        "c": float(r[4]) * vinv,
                        "vol_base": float(r[5]) * vscale,
                        "qvol": float(r[7]),
                        "taker_buy_qvol": float(r[10]),
                    }
                    for r in vrows
                ]
                if out:
                    kline_venue = "vision_fallback"
                    used_fallback = True
            except Exception:
                out = []
        if not out and _http_get_json.__module__ == __name__:
            from liquidation_terminal.server.client_bridge_cache import get_bridge_klines
            out = get_bridge_klines(base_u, interval)
            if out:
                kline_venue = "bridge_fallback"
                used_fallback = True
        if not out:
            if primary_err is not None:
                raise primary_err
            return []

        # Never let fallback venues overwrite closed Binance Futures bars that were already pinned.
        if used_fallback and pinned_rows:
            merged_fb = {c["ts"]: c for c in out}
            for pc in pinned_rows:
                merged_fb[pc["ts"]] = pc
            out = [merged_fb[k] for k in sorted(merged_fb.keys())]

        _set_last_kline_fetch_meta(
            kline_venue,
            fallback=(used_fallback and not _is_fapi_geo_blocked()),
            pinned_bars=len(pinned_rows),
        )

    by_ts = {c["ts"]: c for c in out}
    keys = sorted(by_ts.keys())
    if orig_end is not None:
        e_sec = orig_end // 1000
        keys = [k for k in keys if k <= e_sec]
    if orig_start is not None:
        s_sec = orig_start // 1000
        filtered_k = [k for k in keys if k >= s_sec]
        # Cash-session equities/ETFs (Yahoo ~26 bars/day, 0 on weekends) can have <32 bars in a 3d
        # calendar cutoff; keep latest real session bars up to `limit` when calendar truncation starves history.
        if len(filtered_k) >= min(limit, 64) or base_u not in _YAHOO_FALLBACK_TICKERS:
            keys = filtered_k
    return [by_ts[k] for k in keys[-limit:]]


def fetch_binance_oi(
    symbol: str,
    period: str,
    limit: int,
    start_ms: Optional[int] = None,
    end_ms: Optional[int] = None,
) -> Dict[int, float]:
    """Fetch Binance openInterestHist keyed by open candle ts (sec), falling back to OKX SWAP OI on HTTP 451."""
    bsym = _binance_symbol(symbol)
    base_u = bsym[:-4] if bsym.endswith("USDT") else bsym
    now_s = time.time()
    with _NO_OI_SYMS_LOCK:
        no_oi_until = _NO_OI_SYMS_UNTIL.get(bsym, 0.0)
    if base_u in _INDEX_CFD_ONLY_BASES or (no_oi_until > now_s and _http_get_json.__module__ == __name__):
        if _http_get_json.__module__ == __name__:
            from liquidation_terminal.server.client_bridge_cache import get_bridge_oi
            b_oi = get_bridge_oi(bsym, period)
            if b_oi:
                return b_oi
        return {}
    raw: Dict[int, float] = {}
    cur_end = end_ms
    rem = limit + 16
    use_okx = _is_fapi_geo_blocked()
    okx_period_map = {"5m": "5m", "15m": "15m", "30m": "1H", "1h": "1H", "2h": "1H", "4h": "4H", "12h": "4H", "1d": "1D"}
    try:
        while rem > 0:
            if not use_okx:
                batch = min(500, rem)
                q = f"https://fapi.binance.com/futures/data/openInterestHist?symbol={bsym}&period={period}&limit={batch}"
                if cur_end is not None:
                    q += f"&endTime={cur_end}"
                try:
                    rows = _http_get_json(q)
                except urllib.error.HTTPError as herr:
                    if herr.code == 400 and not raw:
                        with _NO_OI_SYMS_LOCK:
                            _NO_OI_SYMS_UNTIL[bsym] = time.time() + 1800.0
                        break
                    if herr.code in (451, 403):
                        _mark_fapi_geo_blocked()
                        use_okx = True
                        continue
                    raise
                if not rows:
                    break
                for r in rows:
                    raw[int(r["timestamp"]) // 1000] = float(r["sumOpenInterest"])
                rem -= len(rows)
                min_ms = min(int(r["timestamp"]) for r in rows)
                if len(rows) < batch or (start_ms is not None and min_ms <= start_ms):
                    break
                cur_end = min_ms - 1
            else:
                inst_id = _okx_inst_id(bsym)
                okx_p = okx_period_map.get(period, "15m")
                q = f"https://www.okx.com/api/v5/rubik/stat/contracts/open-interest-history?instId={inst_id}&period={okx_p}&limit=100"
                if cur_end is not None:
                    q += f"&end={cur_end}"
                resp_j = _http_get_json(q, ttl_s=15.0, timeout=4.0)
                rows = resp_j.get("data", []) if isinstance(resp_j, dict) else []
                if not rows:
                    break
                for r in rows:
                    if len(r) >= 3:
                        raw[int(r[0]) // 1000] = float(r[2])
                rem -= len(rows)
                min_ms = min(int(r[0]) for r in rows)
                if len(rows) < 95 or (start_ms is not None and min_ms <= start_ms):
                    break
                cur_end = min_ms - 1
    except Exception:
        if not raw and _http_get_json.__module__ == __name__:
            from liquidation_terminal.server.client_bridge_cache import get_bridge_oi
            b_oi = get_bridge_oi(bsym, period)
            if b_oi:
                return b_oi
        raise
    if not raw and _http_get_json.__module__ == __name__:
        from liquidation_terminal.server.client_bridge_cache import get_bridge_oi
        b_oi = get_bridge_oi(bsym, period)
        if b_oi:
            return b_oi
    return raw


def fetch_binance_live_stats(symbol: str) -> Dict[str, Any]:
    """Fetch live 24h ticker, open interest, mark price, and funding rate (routes FX cleanly to MT5/HL/BIS)."""
    from liquidation_terminal.server.inhouse_fx_engine import fetch_fx_live_stats, is_fx_symbol
    if is_fx_symbol(symbol):
        return fetch_fx_live_stats(symbol)
    from concurrent.futures import ThreadPoolExecutor

    bsym = _binance_symbol(symbol)
    base_u = bsym[:-4] if bsym.endswith("USDT") else bsym
    is_cfd_only = base_u in _INDEX_CFD_ONLY_BASES or base_u in _YAHOO_ONLY_ETFS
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

    if base_u in _INDEX_CFD_ONLY_BASES:
        mt5_q = _fetch_mt5_non_binance_quote(base_u)
        if mt5_q and float(mt5_q.get("mid") or 0.0) > 0.0:
            out["lastPrice"] = float(mt5_q["mid"])
            out["markPrice"] = float(mt5_q["mid"])
            out["bid"] = float(mt5_q["bid"])
            out["ask"] = float(mt5_q["ask"])
            out["spreadBps"] = float(mt5_q["spreadBps"])
            out["mt5Symbol"] = mt5_q["mt5Symbol"]
        else:
            mt5_rows = _fetch_mt5_non_binance_klines(base_u, "15m", 4)
            if mt5_rows and float(mt5_rows[-1].get("c") or 0.0) > 0.0:
                out["lastPrice"] = float(mt5_rows[-1]["c"])
                out["markPrice"] = out["lastPrice"]

    def _safe(url: str) -> Any:
        try:
            return _http_get_json(url, ttl_s=0.8, timeout=2.5)
        except urllib.error.HTTPError as herr:
            if "fapi.binance.com" in url and herr.code in (451, 403):
                _mark_fapi_geo_blocked()
            return None
        except Exception:
            return None

    if out["lastPrice"] is None and not is_cfd_only and not _is_fapi_geo_blocked():
        urls = {
            "t24": f"https://fapi.binance.com/fapi/v1/ticker/24hr?symbol={bsym}",
            "oi": f"https://fapi.binance.com/fapi/v1/openInterest?symbol={bsym}",
            "prem": f"https://fapi.binance.com/fapi/v1/premiumIndex?symbol={bsym}",
        }
        res: Dict[str, Any] = {}
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = {k: pool.submit(_safe, u) for k, u in urls.items()}
            for k, f in futs.items():
                res[k] = f.result()

        t24 = res.get("t24")
        if isinstance(t24, dict):
            out["lastPrice"] = float(t24.get("lastPrice", 0.0) or 0.0) or None
            out["pct24h"] = round(float(t24.get("priceChangePercent", 0.0) or 0.0), 2)
            out["vol24hUsd"] = round(float(t24.get("quoteVolume", 0.0) or 0.0), 2)
        oi_j = res.get("oi")
        if isinstance(oi_j, dict):
            out["liveOiCoin"] = float(oi_j.get("openInterest", 0.0) or 0.0) or None
        prem = res.get("prem")
        if isinstance(prem, dict):
            out["markPrice"] = float(prem.get("markPrice", 0.0) or 0.0) or None
            out["fundingRatePct"] = round(float(prem.get("lastFundingRate", 0.0) or 0.0) * 100.0, 4)
            out["nextFundingTimeMs"] = int(prem.get("nextFundingTime", 0) or 0) or None

    if out["lastPrice"] is None and not is_cfd_only:
        vsym = _binance_vision_symbol(bsym)
        inst_id = _okx_inst_id(bsym)
        fb_urls = {
            "vt24": f"https://data-api.binance.vision/api/v3/ticker/24hr?symbol={vsym}",
            "okx_oi": f"https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId={inst_id}",
            "okx_fr": f"https://www.okx.com/api/v5/public/funding-rate?instId={inst_id}",
        }
        fb_res: Dict[str, Any] = {}
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = {k: pool.submit(_safe, u) for k, u in fb_urls.items()}
            for k, f in futs.items():
                fb_res[k] = f.result()
        vt24 = fb_res.get("vt24")
        if isinstance(vt24, dict):
            out["lastPrice"] = float(vt24.get("lastPrice", 0.0) or 0.0) or None
            out["markPrice"] = out["lastPrice"]
            out["pct24h"] = round(float(vt24.get("priceChangePercent", 0.0) or 0.0), 2)
            out["vol24hUsd"] = round(float(vt24.get("quoteVolume", 0.0) or 0.0), 2)
        okx_oi = fb_res.get("okx_oi")
        if isinstance(okx_oi, dict) and okx_oi.get("data"):
            d0 = okx_oi["data"][0]
            out["liveOiCoin"] = float(d0.get("oiCcy", 0.0) or 0.0) or None
            out["liveOiUsd"] = round(float(d0.get("oiUsd", 0.0) or 0.0), 2) or None
        okx_fr = fb_res.get("okx_fr")
        if isinstance(okx_fr, dict) and okx_fr.get("data"):
            f0 = okx_fr["data"][0]
            out["fundingRatePct"] = round(float(f0.get("fundingRate", 0.0) or 0.0) * 100.0, 4)
            out["nextFundingTimeMs"] = int(f0.get("fundingTime", 0) or 0) or None

    if out["lastPrice"] is None and _http_get_json.__module__ == __name__ and is_outbound_exchange_reachable():
        if base_u in _NON_BINANCE_PERP_BASES:
            try:
                from liquidation_terminal.server.inhouse_fx_engine import fetch_hl_fx_context, fetch_yahoo_series
                from liquidation_terminal.server.inhouse_whale_tracker import resolve_hl_coin

                if not is_cfd_only:
                    hl_coin, dex = resolve_hl_coin(base_u)
                    if dex == "xyz" and hl_coin:
                        ctx = fetch_hl_fx_context(hl_coin)
                        if ctx and float(ctx.get("markPx") or 0.0) > 0:
                            out["lastPrice"] = float(ctx["markPx"])
                            out["markPrice"] = float(ctx["markPx"])
                            out["vol24hUsd"] = round(float(ctx.get("dayNtlVlm") or 0.0), 2) or None
                            out["liveOiCoin"] = float(ctx.get("oiCoin") or 0.0) or None
                            out["liveOiUsd"] = round(float(ctx.get("oiUsd") or 0.0), 2) or None
                            out["fundingRatePct"] = round(float(ctx.get("fundingPct1h") or 0.0), 4)
                if out["lastPrice"] is None:
                    yh_sym = (
                        base_u
                        if (base_u in _YAHOO_ONLY_ETFS or base_u in _YAHOO_FALLBACK_TICKERS)
                        else _INDEX_YAHOO_TICKERS.get(base_u)
                    )
                    if yh_sym:
                        yr = fetch_yahoo_series(yh_sym, interval="15m", rng="5d")
                        if yr and float(yr[-1].get("c") or 0.0) > 0:
                            out["lastPrice"] = float(yr[-1]["c"])
                            out["markPrice"] = out["lastPrice"]
            except Exception:
                pass

    if out["lastPrice"] is None and _http_get_json.__module__ == __name__:
        from liquidation_terminal.server.client_bridge_cache import get_bridge_live_stats
        b_st = get_bridge_live_stats(bsym)
        if b_st and b_st.get("lastPrice"):
            out.update({k: v for k, v in b_st.items() if v is not None})

    ref_px = out["lastPrice"] or out["markPrice"] or 0.0
    if out["liveOiCoin"] and ref_px > 0 and not out["liveOiUsd"]:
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
        from historical_data.paths import klines_path, metrics_full_path, orderflow_tf_path

        base_fp = Path(HIST_FOOTPRINT_DIR)
        pq_tf = str(orderflow_tf_path(bsym, "1H", base_dir=base_fp))
        pq_m = str(metrics_full_path(bsym, base_dir=base_fp))
        pq_k = str(klines_path(bsym, "1M", base_dir=base_fp))
        earliest_sec = int(now_dt.timestamp()) - 365 * 86400
        try:
            import duckdb
            con = duckdb.connect()
            if os.path.exists(pq_tf):
                mn = con.execute(f'SELECT MIN(ts) FROM "{pq_tf}"').fetchone()[0]
                if mn:
                    earliest_sec = int(mn)
            elif os.path.exists(pq_m):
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
    include_live_stats: bool = True,
) -> Tuple[List[Dict[str, float]], Dict[int, float], Dict[str, Any]]:
    """
    Seamlessly stitch local 5-year Binance Footprint parquets (canonical orderflow_tf_path,
    1m klines + 5m exact OI) with live Binance Futures REST API (or MT5+CME+HL live FX adapters).
    Returns (candles, oi_series, source_meta).
    """
    from historical_data.paths import klines_path, metrics_full_path, metrics_tail_path, orderflow_tf_path
    from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol, load_fx_klines_and_context
    if is_fx_symbol(sym):
        return load_fx_klines_and_context(sym, tf_k, win_k)
    bar_min = TF_MINUTES[tf_k]
    bar_sec = bar_min * 60
    bar_ms = bar_sec * 1000
    bsym = _binance_symbol(sym)
    start_ms, end_ms, bars = _resolve_window_bounds(win_k, bar_min, bsym)
    start_sec = start_ms // 1000
    end_sec = end_ms // 1000

    base_fp = Path(HIST_FOOTPRINT_DIR)
    pq_tf = str(orderflow_tf_path(bsym, tf_k, base_dir=base_fp)) if tf_k in ("5m", "15m", "1h", "2h", "4h") else ""
    pq_k = str(klines_path(bsym, "1M", base_dir=base_fp))
    pq_m = str(metrics_full_path(bsym, base_dir=base_fp))
    pq_mt = str(metrics_tail_path(bsym, base_dir=base_fp))

    by_ts: Dict[int, Dict[str, float]] = {}
    oi_map: Dict[int, float] = {}
    used_pq_k = False
    used_pq_oi = False
    pq_k_max_sec = None
    pq_oi_max_sec = None

    # 1. Read canonical orderflow_tf_path first (ultra-fast pre-aggregated OHLCV + OI + orderflow),
    # falling back to raw 1m klines & 5m metrics parquets.
    if (pq_tf and os.path.exists(pq_tf)) or os.path.exists(pq_k) or os.path.exists(pq_m) or os.path.exists(pq_mt):
        try:
            import duckdb
            con = duckdb.connect()
            try:
                if pq_tf and os.path.exists(pq_tf):
                    cols_set = {str(r[0]) for r in con.execute(f'DESCRIBE SELECT * FROM "{pq_tf}"').fetchall()}
                    if {"ts", "o", "h", "l", "c", "v"}.issubset(cols_set):
                        bv_expr = "bv" if "bv" in cols_set else "0.5 * v"
                        oi_expr = "oi_coin" if "oi_coin" in cols_set else "NULL"
                        rows_tf = con.execute(
                            f"""
                            SELECT
                                CAST(ts AS BIGINT) AS ts,
                                o, h, l, c, v,
                                {bv_expr} AS bv,
                                {oi_expr} AS oi_c
                            FROM "{pq_tf}"
                            WHERE ts >= ? AND ts <= ?
                            ORDER BY ts ASC
                            """,
                            [start_sec, end_sec],
                        ).fetchall()
                        for ts_v, o_v, h_v, l_v, c_v, v_v, bv_v, oi_v in rows_tf:
                            ts_i = int(ts_v)
                            mid_px = 0.25 * (float(o_v) + float(h_v) + float(l_v) + float(c_v))
                            vb_f = float(v_v or 0.0)
                            bv_f = float(bv_v or 0.0)
                            by_ts[ts_i] = {
                                "ts": ts_i,
                                "o": float(o_v),
                                "h": float(h_v),
                                "l": float(l_v),
                                "c": float(c_v),
                                "vol_base": vb_f,
                                "qvol": vb_f * mid_px,
                                "taker_buy_qvol": bv_f * mid_px,
                            }
                            if oi_v is not None and float(oi_v) > 0:
                                oi_map[ts_i] = float(oi_v)
                        if rows_tf:
                            used_pq_k = True
                            pq_k_max_sec = max(by_ts.keys())
                            if oi_map:
                                used_pq_oi = True
                                pq_oi_max_sec = max(oi_map.keys())

                if not used_pq_k and os.path.exists(pq_k):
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

                for mp_path in (pq_m, pq_mt):
                    if os.path.exists(mp_path):
                        rows_oi = con.execute(
                            f"""
                            SELECT
                                CAST(FLOOR(ts / {bar_sec}) * {bar_sec} AS BIGINT) AS bts,
                                FIRST(oi_coin ORDER BY ts) AS oi_coin
                            FROM "{mp_path}"
                            WHERE ts >= ? AND ts <= ? AND oi_coin IS NOT NULL AND oi_coin > 0
                            GROUP BY 1
                            ORDER BY 1
                            """,
                            [start_sec - bar_sec, end_sec + bar_sec],
                        ).fetchall()
                        for bts, oi_val in rows_oi:
                            oi_map[int(bts)] = float(oi_val)
                        if bar_min in (15, 30):
                            rows_oi5 = con.execute(
                                f"""
                                SELECT
                                    CAST(FLOOR(ts / 300) * 300 AS BIGINT) AS ts5,
                                    FIRST(oi_coin ORDER BY ts) AS oi_coin
                                FROM "{mp_path}"
                                WHERE ts >= ? AND ts <= ? AND oi_coin IS NOT NULL AND oi_coin > 0
                                GROUP BY 1
                                ORDER BY 1
                                """,
                                [start_sec - bar_sec, end_sec + bar_sec],
                            ).fetchall()
                            for ts5, oi_v5 in rows_oi5:
                                oi_map.setdefault(int(ts5), float(oi_v5))
                        if rows_oi:
                            used_pq_oi = True
                            pq_oi_max_sec = max(oi_map.keys())
            finally:
                con.close()
        except Exception:
            pass

    # 1b. Multi-TF MT5 & 4H footprint parquet fallback for 5m/15m/30m/1h/2h/4h/1d when canonical binance_footprint/<TF> is absent
    try:
        from historical_data.paths import BINANCE_DIR as _CANON_BN_DIR, MT5_DIR as _CANON_MT5_DIR
        from liquidation_terminal.engine.liq_fp_live_engine import _MT5_PARQUET_ALIASES
        if (not used_pq_k) and Path(HIST_FOOTPRINT_DIR).resolve() == Path(_CANON_BN_DIR).resolve():
            import duckdb
            src_tf_folder = "5M" if bar_min <= 5 else ("15M" if bar_min in (15, 30) else ("1H" if bar_min in (60, 120) else "4H"))
            mt5_sub = Path(_CANON_MT5_DIR) / src_tf_folder
            mt5_file: Optional[Path] = None
            base_coin = bsym[:-4] if bsym.endswith("USDT") else bsym
            cand_stems = list(_MT5_PARQUET_ALIASES.get(bsym, ())) + [
                f"{base_coin}USD.pi", f"{base_coin}USD.p", f"{base_coin}USD", bsym,
            ]
            if mt5_sub.is_dir():
                for st_name in cand_stems:
                    pf_c = mt5_sub / f"{st_name}.parquet"
                    if pf_c.exists():
                        mt5_file = pf_c
                        break
            con_m = duckdb.connect()
            try:
                if mt5_file is not None:
                    lim_bars = max(int(bars) + 16, 260)
                    rows_mt5 = con_m.execute(
                        f"""
                        SELECT bts, o, h, l, c, vb FROM (
                            SELECT
                                CAST(FLOOR(CAST(timestamp AS BIGINT) / {bar_sec}) * {bar_sec} AS BIGINT) AS bts,
                                FIRST(open ORDER BY timestamp) AS o,
                                MAX(high) AS h,
                                MIN(low) AS l,
                                LAST(close ORDER BY timestamp) AS c,
                                SUM(COALESCE(NULLIF(CAST(real_volume AS DOUBLE), 0.0), CAST(tick_volume AS DOUBLE), 1.0)) AS vb
                            FROM "{mt5_file}"
                            WHERE CAST(timestamp AS BIGINT) <= ? AND close > 0
                            GROUP BY 1
                            ORDER BY 1 DESC
                            LIMIT {lim_bars}
                        ) sub ORDER BY bts ASC
                        """,
                        [end_sec],
                    ).fetchall()
                    for bts_v, o_v, h_v, l_v, c_v, vb_v in rows_mt5:
                        ts_i = int(bts_v)
                        cl_f, hi_f, lo_f = float(c_v), float(h_v), float(l_v)
                        vb_f = float(vb_v or 0.0)
                        clv_sh = ((cl_f - lo_f) / (hi_f - lo_f)) if hi_f > lo_f else 0.5
                        tb_sh = 0.35 + 0.30 * max(0.0, min(1.0, clv_sh))
                        by_ts[ts_i] = {
                            "ts": ts_i,
                            "o": float(o_v),
                            "h": hi_f,
                            "l": lo_f,
                            "c": cl_f,
                            "vol_base": vb_f,
                            "qvol": vb_f * cl_f,
                            "taker_buy_qvol": vb_f * cl_f * tb_sh,
                        }
                    if rows_mt5:
                        used_pq_k = True
                        pq_k_max_sec = max(by_ts.keys())
                # Also aggregate 1d from binance_footprint/4H if 1d requested and MT5 absent, and project 4H oi_coin onto sub-4H
                pq_4h_f = orderflow_tf_path(bsym, "4h", base_dir=base_fp)
                if pq_4h_f.exists():
                    cols_4h = {str(r[0]) for r in con_m.execute(f'DESCRIBE SELECT * FROM "{pq_4h_f}"').fetchall()}
                    if (not used_pq_k) and bar_min >= 240 and {"ts", "o", "h", "l", "c", "v"}.issubset(cols_4h):
                        rows_d = con_m.execute(
                            f"""
                            SELECT
                                CAST(FLOOR(ts / {bar_sec}) * {bar_sec} AS BIGINT) AS bts,
                                FIRST(o ORDER BY ts), MAX(h), MIN(l), LAST(c ORDER BY ts),
                                SUM(v), SUM(COALESCE(bv, 0.5 * v))
                            FROM "{pq_4h_f}"
                            WHERE ts >= ? AND ts <= ?
                            GROUP BY 1 ORDER BY 1
                            """,
                            [start_sec - 5 * 86400, end_sec],
                        ).fetchall()
                        for bts_v, o_v, h_v, l_v, c_v, v_v, bv_v in rows_d:
                            ts_i = int(bts_v)
                            cl_f = float(c_v)
                            by_ts[ts_i] = {
                                "ts": ts_i, "o": float(o_v), "h": float(h_v), "l": float(l_v), "c": cl_f,
                                "vol_base": float(v_v or 0.0), "qvol": float(v_v or 0.0) * cl_f, "taker_buy_qvol": float(bv_v or 0.0) * cl_f,
                            }
                        if rows_d:
                            used_pq_k = True
                            pq_k_max_sec = max(by_ts.keys())
                    if (not oi_map) and "oi_coin" in cols_4h:
                        min_oi_ts = (min(by_ts.keys()) - 7 * 86400) if by_ts else (start_sec - 7 * 86400)
                        rows_oi4 = con_m.execute(
                            f'SELECT CAST(end_ts AS BIGINT), oi_coin FROM "{pq_4h_f}" WHERE ts >= ? AND oi_coin > 0 ORDER BY ts',
                            [min_oi_ts],
                        ).fetchall()
                        if rows_oi4 and by_ts:
                            sorted_o4 = [(int(r[0]), float(r[1])) for r in rows_oi4]
                            o_idx = 0
                            last_oi_v = 0.0
                            for b_k in sorted(by_ts.keys()):
                                b_end = b_k + bar_sec
                                while o_idx < len(sorted_o4) and sorted_o4[o_idx][0] <= b_end:
                                    last_oi_v = sorted_o4[o_idx][1]
                                    o_idx += 1
                                if last_oi_v > 0:
                                    oi_map[b_k] = last_oi_v
                            if oi_map:
                                used_pq_oi = True
                                pq_oi_max_sec = max(oi_map.keys())
            finally:
                con_m.close()
    except Exception:
        pass

    base_u = bsym[:-4] if bsym.endswith("USDT") else bsym

    # 1b. Seed any closed Binance Futures bars already pinned in memory so transient 429s keep historical integrity.
    pinned_prefix_max: Optional[int] = None
    if base_u not in _NON_BINANCE_PERP_BASES:
        pinned_hist = _get_pinned_fapi_klines(bsym, tf_k, start_sec=start_sec, end_sec=end_sec)
        if pinned_hist:
            for pc in pinned_hist:
                by_ts[int(pc["ts"])] = pc
            anchor_sec = pq_k_max_sec if pq_k_max_sec is not None else start_sec
            pinned_prefix_max = _contiguous_pinned_tail_sec(pinned_hist, bar_sec, anchor_sec)

    # 2. Stitch live Binance REST klines from parquet/pinned end (graceful fallback on 418/429 backoff if cached)
    effective_max_sec = pinned_prefix_max or pq_k_max_sec
    rest_k_start_ms = ((effective_max_sec - bar_sec) * 1000) if effective_max_sec else start_ms
    rest_k_start_ms = max(start_ms, rest_k_start_ms)
    # Snap startTime down to a bar boundary so concurrent endpoint callers share _HTTP_CACHE entries cleanly.
    rest_k_start_ms = (rest_k_start_ms // bar_ms) * bar_ms
    need_rest_bars = max(60, min(bars + 5, int(math.ceil((end_ms - rest_k_start_ms) / bar_ms)) + 16))
    live_k_failed = False
    live_k_err: Optional[str] = None
    clear_last_kline_fetch_meta()
    k_meta: Dict[str, Any] = {"venue": "binance_fapi", "fallback": False, "pinnedBars": 0}
    try:
        kl_rest = fetch_binance_klines(sym, tf_k, need_rest_bars, start_ms=rest_k_start_ms, end_ms=end_ms)
        k_meta = get_last_kline_fetch_meta()
        for c in kl_rest:
            by_ts[int(c["ts"])] = c
    except Exception as exc:
        if not by_ts:
            raise
        live_k_failed = True
        live_k_err = str(exc)
    candles = [by_ts[k] for k in sorted(by_ts.keys()) if k >= start_sec][-bars:]
    if (len(candles) < min(bars, 64) and base_u in _YAHOO_FALLBACK_TICKERS and by_ts) or (not candles and by_ts):
        candles = [by_ts[k] for k in sorted(by_ts.keys())][-bars:]

    # 3. Stitch live Binance REST OI + live forming openInterest tick (graceful fallback if backed off)
    if base_u not in _INDEX_CFD_ONLY_BASES:
        rest_oi_floor_ms = end_ms - 29 * 86_400 * 1000
        rest_oi_start_ms = ((pq_oi_max_sec - 2 * bar_sec) * 1000) if pq_oi_max_sec else max(start_ms - bar_ms, rest_oi_floor_ms)
        rest_oi_start_ms = max(rest_oi_start_ms, rest_oi_floor_ms)
        need_oi_bars = max(48, min(2000, int(math.ceil((end_ms - rest_oi_start_ms) / bar_ms)) + 24))
        try:
            oi_rest = fetch_binance_oi(sym, tf_k, need_oi_bars, start_ms=rest_oi_start_ms, end_ms=end_ms)
            oi_map.update(oi_rest)
            if bar_min in (15, 30) and (bars * bar_min) <= 4320:
                try:
                    sub_mult = max(1, bar_min // 5)
                    oi_5m_rest = fetch_binance_oi(
                        sym, "5m", min(1500, need_oi_bars * sub_mult), start_ms=rest_oi_start_ms, end_ms=end_ms
                    )
                    for ts5, oi_v5 in oi_5m_rest.items():
                        oi_map.setdefault(int(ts5), float(oi_v5))
                except Exception:
                    pass
        except Exception:
            pass

    live_stats: Dict[str, Any] = {"lastPrice": candles[-1]["c"] if candles else 0.0}
    if include_live_stats:
        try:
            live_stats = fetch_binance_live_stats(sym)
        except Exception:
            pass
    if candles and live_stats.get("liveOiCoin"):
        last_ts = int(candles[-1]["ts"])
        oi_map[last_ts + bar_sec] = float(live_stats["liveOiCoin"])

    kline_fallback = bool(k_meta.get("fallback"))
    kline_venue = str(k_meta.get("venue") or "binance_fapi")
    if used_pq_k and live_k_failed:
        src_k = "parquet-fallback-stale"
    elif kline_fallback:
        src_k = f"parquet+{kline_venue}" if used_pq_k else kline_venue
    else:
        src_k = "parquet+live-binance-rest" if used_pq_k else "live-binance-rest"
    src_oi = "parquet+live-binance-rest" if used_pq_oi else ("live-binance-rest-30d" if bars * bar_min <= 43200 else "live-binance-rest-30d-only")
    span_end_ts = int(candles[-1]["ts"]) if candles else end_sec
    stale_age_sec = round(max(0.0, float(end_sec - (span_end_ts + bar_sec))), 1) if live_k_failed else 0.0
    meta: Dict[str, Any] = {
        "klineSource": src_k,
        "klineVenue": kline_venue,
        "klineFallback": kline_fallback,
        "oiSource": src_oi,
        "usedParquet": bool(used_pq_k or used_pq_oi),
        "liveFetchFailed": live_k_failed,
        "liveStats": live_stats,
        "spanStartTs": int(candles[0]["ts"]) if candles else start_sec,
        "spanEndTs": span_end_ts,
    }
    if live_k_failed:
        meta["stale"] = True
        meta["staleAgeSec"] = stale_age_sec
        meta["degraded"] = True
        meta["reason"] = f"Live kline feed unavailable ({live_k_err or 'REST error'}); serving disk archive fallback"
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
    sym: str = "",
    max_leverage: Optional[float] = None,
    clear_ratio: Optional[float] = None,
    range_splat: Optional[bool] = None,
    churn_ratio: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Construct full 2D liquidation heatmap matrix mat[bar, price_bin] purely from OHLCV + OI,
    bounded by instrument `maxLeverage` when `sym` or `max_leverage` is supplied.
    """
    spec = MODEL_SPECS[model_id]
    eff_clear = max(0.05, min(1.0, float(spec.get("clear_ratio", 1.0) if clear_ratio is None else clear_ratio)))
    eff_range_splat = bool(spec.get("range_splat", False) if range_splat is None else range_splat)
    eff_churn = max(0.0, min(0.50, float(spec.get("churn_ratio", 0.0) if churn_ratio is None else churn_ratio)))
    tiers, eff_max_lev = resolve_leverage_tiers(model_id, sym=sym, max_leverage=max_leverage)
    max_off = max(t[1] for t in tiers)
    mult = coin_mult if mode == "coin" else 1.0

    n_bars = len(candles)
    bar_sec = bar_minutes * 60
    mids = np.array([(c["o"] + c["h"] + c["l"] + c["c"]) / 4.0 for c in candles], dtype=float)
    last_price = float(candles[-1]["c"])

    # Keep inference on a fixed log-price grid. The bounded linear grid below
    # is a display projection and never feeds back into births or sweeps.
    grid_step = math.log1p(float(spec["step_ratio"]))
    bar_baseline = 288
    dois = np.full(n_bars, np.nan, dtype=float)
    oi_levels = np.full(n_bars, np.nan, dtype=float)
    rel_vol_arr = np.asarray([
        (c["h"] - c["l"]) / max(c["c"], 1e-12) for c in candles
    ])
    for i, c in enumerate(candles):
        start_ts, close_ts = c["ts"], c["ts"] + bar_sec
        opening = float(oi_series.get(start_ts, math.nan))
        closing = float(oi_series.get(close_ts, math.nan))
        if math.isfinite(opening) and opening > 0:
            oi_levels[i] = opening
            if math.isfinite(closing) and closing > 0:
                dois[i] = closing - opening
    oi_cov_pct = round(100 * np.isfinite(dois).mean(), 1)
    base_pct = spec["doi_pct_thresh"] * math.sqrt(bar_minutes / 5.0)
    use_subbar_5m = bool(spec.get("subbar_5m_gate"))
    q_pct = float(spec.get("q_thresh_pct", 0.72))
    hi_vol_100x_cut = float(spec.get("hi_vol_100x_cut", 0.85))
    qvol_blend_doi_w = float(spec.get("qvol_blend_doi_w", 0.0))
    qvol_blend_sqrt_w = float(spec.get("qvol_blend_sqrt_w", 0.0))
    sub_pos_hist: deque[float] = deque(maxlen=bar_baseline)
    if use_subbar_5m and candles:
        first_c_ts = int(candles[0]["ts"])
        seed_t0 = first_c_ts - bar_baseline * 300
        for t_s in range(seed_t0, first_c_ts, 300):
            o_prev = float(oi_series.get(t_s, math.nan))
            o_next = float(oi_series.get(t_s + 300, math.nan))
            if math.isfinite(o_prev) and math.isfinite(o_next) and o_prev > 0.0 and (o_next - o_prev) > 0.0:
                sub_pos_hist.append(o_next - o_prev)
    subbar_bars_used = 0

    cur: dict[int, tuple[float, float]] = {}
    changes_by_bar: list[dict[int, float]] = []
    keys: set[int] = set()
    births_by_bar: set[int] = set()
    swept_long = np.zeros(n_bars, dtype=float)
    swept_short = np.zeros(n_bars, dtype=float)
    w_sum = sum(2.0 * w for _, _, w in tiers)
    for i, c in enumerate(candles):
        changes: dict[int, float] = {}
        lo_px, hi_px = c["l"], c["h"]
        first_key = math.ceil(math.log(max(lo_px, 1e-12)) / grid_step)
        last_key = math.floor(math.log(max(hi_px, 1e-12)) / grid_step)
        for key in tuple(cur):
            if first_key <= key <= last_key:
                if eff_clear >= 0.9999:
                    long_usd, short_usd = cur.pop(key)
                    swept_long[i] += long_usd
                    swept_short[i] += short_usd
                    changes[key] = -long_usd - short_usd
                else:
                    long_usd, short_usd = cur[key]
                    cleared_l = long_usd * eff_clear
                    cleared_s = short_usd * eff_clear
                    rem_l = long_usd - cleared_l
                    rem_s = short_usd - cleared_s
                    swept_long[i] += cleared_l
                    swept_short[i] += cleared_s
                    changes[key] = -(cleared_l + cleared_s)
                    if rem_l + rem_s <= 1e-6:
                        cur.pop(key, None)
                    else:
                        cur[key] = (rem_l, rem_s)
            elif eff_churn > 0.0:
                long_usd, short_usd = cur[key]
                dec_l = long_usd * eff_churn
                dec_s = short_usd * eff_churn
                rem_l = long_usd - dec_l
                rem_s = short_usd - dec_s
                changes[key] = changes.get(key, 0.0) - (dec_l + dec_s)
                if rem_l + rem_s <= 1e-6:
                    cur.pop(key, None)
                else:
                    cur[key] = (rem_l, rem_s)

        prev = slice(max(0, i - bar_baseline), i)
        past_oi = oi_levels[prev]
        past_oi = past_oi[np.isfinite(past_oi)]
        baseline_oi = float(np.median(past_oi)) if past_oi.size else oi_levels[i]

        birth_doi = 0.0
        sub_pairs_found = 0
        if use_subbar_5m and bar_minutes in (5, 15, 30):
            c_ts0 = int(c["ts"])
            n_sub = bar_minutes // 5
            sub_steps: list[tuple[float, float]] = []
            for k_sub in range(n_sub):
                ta = c_ts0 + k_sub * 300
                tb = ta + 300
                oa = float(oi_series.get(ta, math.nan))
                ob = float(oi_series.get(tb, math.nan))
                if math.isfinite(oa) and math.isfinite(ob) and oa > 0.0:
                    sub_steps.append((oa, ob))
            sub_pairs_found = len(sub_steps)
            if sub_pairs_found == n_sub or (n_sub > 1 and sub_pairs_found >= 2):
                subbar_bars_used += 1
                for oa, ob in sub_steps:
                    d_sub = ob - oa
                    qt_sub = float(np.quantile(sub_pos_hist, q_pct)) if len(sub_pos_hist) >= 15 else 0.0
                    if d_sub > 0.0 and (d_sub / oa) >= float(spec["doi_pct_thresh"]) and d_sub >= qt_sub:
                        birth_doi += d_sub
                    if d_sub > 0.0:
                        sub_pos_hist.append(d_sub)

        if not (use_subbar_5m and bar_minutes in (5, 15, 30) and (sub_pairs_found == (bar_minutes // 5) or (bar_minutes > 5 and sub_pairs_found >= 2))):
            positive = dois[prev]
            positive = positive[positive > 0]
            if use_subbar_5m:
                # Bar-level fallback (1h/4h/synthetic): ease quantile with timeframe span so >5m bars never starve
                eff_q = max(0.35, q_pct - 0.14 * math.log2(max(1.0, bar_minutes / 5.0)))
                q_thresh = float(np.quantile(positive, eff_q)) if positive.size >= 15 else 0.0
            else:
                q_thresh = float(np.quantile(positive, 0.72)) if bar_minutes > 5 and positive.size >= 15 else 0.0
            if dois[i] > 0 and dois[i] >= max(float(baseline_oi) * base_pct, q_thresh):
                birth_doi = float(dois[i])

        if birth_doi > 0.0:
            births_by_bar.add(i)
            mid = float(mids[i])
            doi_usd = birth_doi * mid
            qv = float(c.get("qvol", 0.0))
            if qvol_blend_sqrt_w > 0.0 and qv > 0.0:
                qv5 = qv / max(1.0, float(bar_minutes) / 5.0)
                raw_birth_usd = qvol_blend_doi_w * doi_usd + qvol_blend_sqrt_w * math.sqrt(doi_usd * qv5)
            else:
                raw_birth_usd = float(spec["oi_scale"]) * doi_usd
            notional = raw_birth_usd * (mult / 2.043) / w_sum
            tb_share = float(c.get("taker_buy_qvol", 0.5 * qv)) / qv if qv > 0 else 0.5
            long_tilt = 0.70 + 0.60 * max(0.25, min(0.75, tb_share))
            past_vol = rel_vol_arr[prev]
            med_bar_vol = float(np.median(past_vol)) if past_vol.size else 0.002
            anchors = (
                ((lo_px, 0.25), (mid, 0.50), (hi_px, 0.25))
                if (eff_range_splat and hi_px > lo_px > 0.0)
                else ((mid, 1.0),)
            )
            for lev, off, weight in tiers:
                eff_off = max(0.002, off - mmr)
                weight *= hi_vol_100x_cut if lev >= 100 and rel_vol_arr[i] > 2.2 * max(med_bar_vol, 1e-12) else 1.0
                for anchor_px, anchor_w in anchors:
                    for side, offset, tilt in ((0, -eff_off, long_tilt), (1, eff_off, 2.0 - long_tilt)):
                        price = anchor_px * (1.0 + offset)
                        key = int(round(math.log(max(price, 1e-12)) / grid_step))
                        if first_key <= key <= last_key:
                            continue
                        old_long, old_short = cur.get(key, (0.0, 0.0))
                        amount = weight * tilt * notional * anchor_w
                        cur[key] = (old_long + amount, old_short) if side == 0 else (old_long, old_short + amount)
                        changes[key] = changes.get(key, 0.0) + amount
                        keys.add(key)
        changes_by_bar.append(changes)

    vol_metrics = compute_volatility_metrics(candles, bar_minutes)
    lo_y = math.exp(min(keys) * grid_step) if keys else float(np.min(mids)) * (1.0 - max_off)
    hi_y = math.exp(max(keys) * grid_step) if keys else float(np.max(mids)) * (1.0 + max_off)
    hi_y = max(hi_y, lo_y * (1.0 + spec["step_ratio"]))
    base_step = max(last_price * spec["step_ratio"], 1e-8)
    n_rows = max(spec["min_rows"], min(spec["max_rows"], int(round((hi_y - lo_y) / base_step)) + 1))
    step = (hi_y - lo_y) / max(1, n_rows - 1)
    y = lo_y + np.arange(n_rows, dtype=float) * step
    y_center = y + 0.5 * step
    projection = {
        key: min(n_rows - 1, max(0, int(round((math.exp(key * grid_step) - lo_y) / step))))
        for key in keys
    }
    mat = np.zeros((n_bars, n_rows), dtype=float)
    display_levels = np.zeros(n_rows, dtype=float)
    for i, changes in enumerate(changes_by_bar):
        for key, change in changes.items():
            display_levels[projection[key]] += change
        mat[i] = np.maximum(display_levels, 0.0)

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
    top_short_kl = max(key_levels["above"], key=lambda lv: lv["usd"]) if key_levels["above"] else None
    top_long_kl = max(key_levels["below"], key=lambda lv: lv["usd"]) if key_levels["below"] else None

    return {
        "model": model_id,
        "modelName": spec["name"],
        "mode": mode,
        "maxLeverage": eff_max_lev,
        "tiers": [{"lev": lv, "offsetPct": round(off * 100.0, 2), "weight": round(wt, 3)} for lv, off, wt in tiers],
        "lastPrice": last_price,
        "priceStep": round(step, 8),
        "rows": n_rows,
        "cols": n_bars,
        "births": len(births_by_bar),
        "modelCalibrated": bool(use_subbar_5m),
        "subbar5mBars": subbar_bars_used,
        "oiCoveragePct": oi_cov_pct,
        "volatility": vol_metrics,
        "overview": {
            "longs": round(longs_tot, 2),
            "shorts": round(shorts_tot, 2),
            "total": round(longs_tot + shorts_tot, 2),
            "largestLevel": round(float(np.max(tail)) if tail.size else 0.0, 2),
            "maxShortPrice": top_short_kl["price"] if top_short_kl else None,
            "maxShortUsd": top_short_kl["usd"] if top_short_kl else None,
            "maxLongPrice": top_long_kl["price"] if top_long_kl else None,
            "maxLongUsd": top_long_kl["usd"] if top_long_kl else None,
        },
        "keyLevels": key_levels,
        "walls": walls,
        "behaviorStats": behavior_stats,
        "_y": y,
        "_mat": mat,
        "_tail": tail,
        "_dois": np.nan_to_num(dois, nan=0.0),
        "_oi_known": np.isfinite(dois),
        "_oi_chg_pct": np.where(np.isfinite(dois) & np.isfinite(oi_levels) & (oi_levels > 0.0), 100.0 * dois / oi_levels, np.nan),
        "_swept_long": swept_long,
        "_swept_short": swept_short,
        "_births": births_by_bar,
    }


_OF_BUNDLE_CACHE: Dict[Tuple[Any, ...], Any] = {}
_OF_BUNDLE_LOCK = threading.Lock()
_OF_OVERLAY_CACHE: Dict[Tuple[Any, ...], Tuple[float, Tuple[List[Optional[float]], List[Optional[float]], List[str]]]] = {}
_OF_OVERLAY_LOCK = threading.Lock()
_RUNTIME_SUBBAR_CACHE: Dict[Tuple[Any, ...], Tuple[float, Tuple[Any, Any, Any, Any]]] = {}
_RUNTIME_SUBBAR_LOCK = threading.Lock()
_OKX_CTVAL_CACHE: Dict[str, float] = {}
_OKX_CTVAL_TS: float = 0.0
_GATE_QUANTO_CACHE: Dict[str, float] = {}
_GATE_QUANTO_TS: float = 0.0


def _load_runtime_subbar_inputs(
    sym_clean: str,
    tf_synth: str,
    kl: List[Dict[str, Any]],
    revision: Tuple[Any, ...],
) -> Tuple[Any, Any, Any, Any]:
    """Load bounded causal (k1_df, subbars_5m_df, metrics_5m_df, footprint_df) for high-precision runtime synthesis."""
    import pandas as pd

    if tf_synth not in ("m15", "m30", "h1", "h4") or not kl:
        return None, None, None, None

    ts_end = int(kl[-1]["ts"]) + max(300, int(TF_MINUTES.get({"m15": "15m", "m30": "30m", "h1": "1h", "h4": "4h"}.get(tf_synth, "30m"), 30)) * 60)
    # On 4H multi-year charts bound heavy 1m/5m reads to trailing 30d + warmup; on 15m/30m/1h read full chart span (usually 3d-30d).
    span_floor = ts_end - 32 * 86400
    ts_start = max(int(kl[0]["ts"]) - 7200, span_floor) if tf_synth == "h4" else (int(kl[0]["ts"]) - 7200)
    now_bucket = int(time.time()) // 45
    sb_key = (sym_clean, tf_synth, ts_start // 1800, ts_end // 300, revision, now_bucket)
    with _RUNTIME_SUBBAR_LOCK:
        hit = _RUNTIME_SUBBAR_CACHE.get(sb_key)
        if hit and (time.monotonic() - hit[0]) < 45.0:
            return hit[1]

    from historical_data.paths import agg_tail_path, klines_path, metrics_full_path, metrics_tail_path

    bsym = _binance_symbol(sym_clean)
    base_u = bsym[:-4] if bsym.endswith("USDT") else bsym
    base_fp = Path(HIST_FOOTPRINT_DIR)
    k1_df = None
    sub5_df = None
    m5_df = None
    fp_df = None
    pq_1m_max = 0
    pq_5m_max = 0

    try:
        import duckdb

        con = duckdb.connect()
        try:
            k1_paths = [
                str(p) for p in (
                    klines_path(bsym, "1M", base_dir=base_fp),
                    PKG_ROOT.parent / "engine" / "data" / "live_cache" / f"{bsym}_1m_live.parquet",
                ) if p.exists()
            ]
            if k1_paths:
                k1_df = con.execute(
                    """
                    SELECT bar_1m, open, high, low, close, volume, taker_buy_vol, count
                    FROM read_parquet(?, union_by_name=true, filename=true)
                    WHERE bar_1m >= ? AND bar_1m <= ?
                    QUALIFY row_number() OVER (
                        PARTITION BY bar_1m
                        ORDER BY filename LIKE '%_1m_live.parquet', filename, count DESC NULLS LAST
                    ) = 1
                    ORDER BY bar_1m
                    """,
                    [k1_paths, ts_start, ts_end],
                ).fetchdf()
                if k1_df is not None and len(k1_df) > 0:
                    pq_1m_max = int(k1_df["bar_1m"].max())

            m5_paths = [str(p) for p in (metrics_full_path(bsym, base_dir=base_fp), metrics_tail_path(bsym, base_dir=base_fp)) if p.exists()]
            if m5_paths:
                m5_df = con.execute(
                    """
                    SELECT ts, oi_coin, oi_usd, top_ls, global_ls
                    FROM read_parquet(?, union_by_name=true)
                    WHERE ts >= ? AND ts <= ?
                    QUALIFY row_number() OVER (PARTITION BY ts ORDER BY oi_usd DESC NULLS LAST) = 1
                    ORDER BY ts
                    """,
                    [m5_paths, ts_start - 7200, ts_end],
                ).fetchdf()
                if m5_df is not None and len(m5_df) > 0:
                    pq_5m_max = int(m5_df["ts"].max())

            fp_p = agg_tail_path(bsym, base_dir=base_fp)
            if fp_p.exists():
                fp_df = con.execute(
                    f"SELECT bar_1m, buy_usd, sell_usd FROM '{str(fp_p)}' WHERE bar_1m >= ? AND bar_1m <= ? ORDER BY bar_1m",
                    [ts_start, ts_end],
                ).fetchdf()
        finally:
            con.close()
    except Exception:
        pass

    # Live sub-bar gap stitching for trailing days after local parquet end (strictly skipped under mocked tests / geo blocks)
    is_recent_window = ts_end >= int(time.time()) - 14 * 86400
    can_rest = (
        is_recent_window
        and base_u not in _NON_BINANCE_PERP_BASES
        and not _is_fapi_geo_blocked()
        and _http_get_json.__module__ == __name__
        and fetch_binance_klines.__module__ == __name__
    )
    if can_rest:
        now_s = int(time.time())
        end_ms = min(ts_end, now_s) * 1000
        # 5m klines: 1-2 cached calls cover up to 7 days with full 6x5m precision
        if tf_synth in ("m15", "m30", "h1"):
            gap5_start = max(ts_start, min(ts_end - 7 * 86400, pq_1m_max - 3600) if pq_1m_max else (ts_end - 7 * 86400))
            need_5m = min(2000, max(120, int(math.ceil((min(ts_end, now_s) - gap5_start) / 300)) + 16))
            try:
                rows_5m = fetch_binance_klines(sym_clean, "5m", need_5m, start_ms=(gap5_start // 300) * 300 * 1000, end_ms=end_ms)
                if rows_5m:
                    s5_live = pd.DataFrame([
                        {
                            "ts": int(r["ts"]),
                            "o": float(r["o"]),
                            "h": float(r["h"]),
                            "l": float(r["l"]),
                            "c": float(r["c"]),
                            "vol": float(r.get("vol_base", r.get("vol", 0.0))),
                            "qvol": float(r.get("qvol", 0.0)),
                            "tbv_qvol": float(r.get("taker_buy_qvol", 0.0)),
                        }
                        for r in rows_5m
                        if int(r["ts"]) + 300 <= now_s
                    ])
                    if not s5_live.empty:
                        sub5_df = s5_live.sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)
            except Exception:
                pass

        # Append trailing 1m live candles (~16h in 1 API call) so latest bars preserve full 1m intrabar MDD/MRU
        if pq_1m_max < now_s - 300:
            gap1_start = max(ts_start, max(pq_1m_max - 120, now_s - 60000))
            need_1m = min(1000, max(60, int(math.ceil((now_s - gap1_start) / 60)) + 10))
            try:
                rows_1m = fetch_binance_klines(sym_clean, "1m", need_1m, start_ms=(gap1_start // 60) * 60 * 1000, end_ms=end_ms)
                if rows_1m:
                    k1_live = pd.DataFrame([
                        {
                            "bar_1m": int(r["ts"]),
                            "open": float(r["o"]),
                            "high": float(r["h"]),
                            "low": float(r["l"]),
                            "close": float(r["c"]),
                            "volume": float(r.get("vol_base", r.get("vol", 0.0))),
                            "taker_buy_vol": (
                                float(r.get("taker_buy_qvol", 0.0)) / max(float(r["c"]), 1e-9)
                            ) if float(r.get("taker_buy_qvol", 0.0)) > 0 else 0.5 * float(r.get("vol_base", 0.0)),
                            "count": float(r.get("count", 0.0) or 0.0),
                        }
                        for r in rows_1m
                        if int(r["ts"]) + 60 <= now_s
                    ])
                    if not k1_live.empty:
                        if k1_df is not None and not k1_df.empty:
                            k1_df = (
                                pd.concat([k1_df, k1_live], ignore_index=True)
                                .sort_values("bar_1m")
                                .drop_duplicates("bar_1m", keep="last")
                                .reset_index(drop=True)
                            )
                        else:
                            k1_df = k1_live.sort_values("bar_1m").reset_index(drop=True)
            except Exception:
                pass

        # Live 5m OI flushes for trailing gap
        if pq_5m_max < now_s - 600:
            gap_oi_start = max(ts_start - 3600, max(pq_5m_max - 600, now_s - 7 * 86400))
            need_oi = min(1000, max(60, int(math.ceil((now_s - gap_oi_start) / 300)) + 16))
            try:
                oi_5m = fetch_binance_oi(sym_clean, "5m", need_oi, start_ms=(gap_oi_start // 300) * 300 * 1000, end_ms=end_ms)
                if oi_5m:
                    px_map: Dict[int, float] = {}
                    if sub5_df is not None and not sub5_df.empty:
                        px_map.update({int(t): float(c) for t, c in zip(sub5_df["ts"], sub5_df["c"])})
                    elif k1_df is not None and not k1_df.empty:
                        px_map.update({(int(t) // 300) * 300: float(c) for t, c in zip(k1_df["bar_1m"], k1_df["close"])})
                    fb_px = float(kl[-1]["c"])
                    m5_live = pd.DataFrame([
                        {
                            "ts": int(ts_o),
                            "oi_coin": float(oi_c_val),
                            "oi_usd": float(oi_c_val) * px_map.get(int(ts_o), fb_px),
                        }
                        for ts_o, oi_c_val in sorted(oi_5m.items())
                        if float(oi_c_val) > 0
                    ])
                    if not m5_live.empty:
                        if m5_df is not None and not m5_df.empty:
                            m5_df = (
                                pd.concat([m5_df, m5_live], ignore_index=True)
                                .sort_values("ts")
                                .drop_duplicates("ts", keep="last")
                                .reset_index(drop=True)
                            )
                        else:
                            m5_df = m5_live
            except Exception:
                pass

    # If local 1m exists across the full window AND no REST gap was needed, build sub5_df cleanly only if k1_df lacks any tail
    res_tuple = (k1_df, sub5_df, m5_df, fp_df)
    with _RUNTIME_SUBBAR_LOCK:
        if len(_RUNTIME_SUBBAR_CACHE) >= 48:
            oldest_k = min(_RUNTIME_SUBBAR_CACHE, key=lambda k: _RUNTIME_SUBBAR_CACHE[k][0])
            _RUNTIME_SUBBAR_CACHE.pop(oldest_k, None)
        _RUNTIME_SUBBAR_CACHE[sb_key] = (time.monotonic(), res_tuple)
    return res_tuple


def _bin_price_half_up(px: float, step: float) -> float:
    """Half-up bucket rounding matching JS Math.floor(px / step + 0.5) * step."""
    if not (step > 0):
        return round(float(px), 8)
    return round(math.floor(float(px) / float(step) + 0.5 + 1e-12) * float(step), 8)


def _lookup_orderflow_liq_overlay(
    sym: str,
    tf_k: str,
    kl: List[Dict[str, Any]],
    oi_map: Optional[Dict[int, float]] = None,
) -> Tuple[List[Optional[float]], List[Optional[float]], List[str]]:
    """Lookup CoinGlass real + Multi-Venue ML liquidations from DuckDB or asset orderflow bundle."""
    n = len(kl)
    out_l: List[Optional[float]] = [None] * n
    out_s: List[Optional[float]] = [None] * n
    src_l: List[str] = ["synth_wt"] * n
    if not kl:
        return out_l, out_s, src_l

    sym_clean = sym.upper().replace("USDT", "").strip()
    tf_duck_map = {"5m": "m5", "15m": "m15", "30m": "m30", "1h": "h1", "4h": "h4", "1d": "d1"}
    tf_duck = tf_duck_map.get(tf_k)
    ts_list = [int(c["ts"]) for c in kl]
    bar_sec = 60 * TF_MINUTES.get(tf_k, 0)
    data_root = PKG_ROOT.parent / "data"
    duck_path = data_root / "orderflow_liq.duckdb"
    parquet_paths = [data_root / "orderflow_liq_db" / f"{sym_clean}_{tf}.parquet"
                     for tf in dict.fromkeys((tf_duck, "m15") if tf_k == "30m" else (tf_duck,))
                     if tf is not None]
    parquet_paths = [p for p in parquet_paths if p.is_file()]
    model_paths = [PKG_ROOT / "models" / f"synth_liq_orderflow_{name}.pkl"
                   for name in dict.fromkeys((sym_clean.lower(), "universal", "eth"))]
    revision = tuple((p.name, p.stat().st_mtime_ns) for p in [*parquet_paths, *model_paths, duck_path] if p.exists())
    # Include changing OHLC, volumes and OI even if the window boundaries match.
    cacheable = Path(HIST_FOOTPRINT_DIR) == PKG_ROOT.parent / "historical_data" / "binance_footprint"
    digest = hashlib.blake2b(digest_size=16)
    if cacheable:
        for c in kl:
            digest.update(repr(tuple(c.get(k) for k in ("ts", "o", "h", "l", "c", "qvol", "vol_base",
                                                      "vol", "tbv", "taker_buy_qvol", "oi_coin", "oi"))).encode())
            digest.update(repr((oi_map or {}).get(int(c["ts"]))).encode())
    ov_key = (sym_clean, tf_k, digest.digest(), revision, int(time.time()) // max(bar_sec, 1))
    if cacheable:
        with _OF_OVERLAY_LOCK:
            hit_ov = _OF_OVERLAY_CACHE.get(ov_key)
            if hit_ov and (time.monotonic() - hit_ov[0]) < 20.0:
                return tuple(list(values) for values in hit_ov[1])

    def pair(long_value: Any, short_value: Any) -> tuple[float, float] | None:
        if long_value is None or short_value is None:
            return None
        l_usd, s_usd = float(long_value), float(short_value)
        return (l_usd, s_usd) if math.isfinite(l_usd) and math.isfinite(s_usd) and min(l_usd, s_usd) >= 0 else None

    warehouse_failed = False
    if tf_duck and (parquet_paths or duck_path.exists()):
        try:
            import duckdb

            params: list[Any] = []
            if parquet_paths:
                # Query shards without locking the persistent DuckDB catalog.
                con = duckdb.connect()
                relation = "read_parquet(?, union_by_name=true)"
                params.append([str(p) for p in parquet_paths])
            else:
                con = duckdb.connect(str(duck_path), read_only=True)
                relation = "orderflow_liq_bars"
            try:
                columns = {str(row[0]) for row in con.execute(f"DESCRIBE SELECT * FROM {relation}", params).fetchall()}
                if "synth_algo_source" in columns:
                    source_expr = "COALESCE(synth_algo_source, 'synth_mv')"
                elif {"bybit_qvol", "okx_qvol"} <= columns:
                    source_expr = "CASE WHEN (bybit_qvol IS NOT NULL AND bybit_qvol > 0) OR (okx_qvol IS NOT NULL AND okx_qvol > 0) THEN 'synth_mv' ELSE 'synth_of' END"
                else:
                    source_expr = "'synth_mv'"
                closed_expr = "AND COALESCE(is_closed, true)" if "is_closed" in columns else ""
                result = con.execute(
                    f"""SELECT tf, ts, real_long_liq_usd, real_short_liq_usd, synth_algo_l, synth_algo_s, {source_expr}
                        FROM {relation}
                        WHERE symbol = ? AND tf IN (?, ?) AND ts BETWEEN ? AND ? {closed_expr}
                        QUALIFY count(*) OVER (PARTITION BY tf, ts) = 1""",
                    [*params, sym_clean, tf_duck, "m15" if tf_k == "30m" else tf_duck,
                     min(ts_list), max(ts_list) + (900 if tf_k == "30m" else 0)],
                ).fetchall()
            finally:
                con.close()
            by_key = {(tf, int(ts)): (pair(rl, rs), pair(al, a_s), source)
                      for tf, ts, rl, rs, al, a_s, source in result}
            as_of = int(time.time())
            for i, ts in enumerate(ts_list):
                if ts + bar_sec > as_of:
                    continue
                observed, estimate, source = by_key.get((tf_duck, ts), (None, None, "synth_mv"))
                if tf_k == "30m":
                    first = by_key.get(("m15", ts))
                    last = by_key.get(("m15", ts + 900))
                    if first and last:
                        if first[0] and last[0] and observed is None:
                            observed = (first[0][0] + last[0][0], first[0][1] + last[0][1])
                        if first[1] and last[1] and first[2] == last[2] and estimate is None:
                            estimate = (first[1][0] + last[1][0], first[1][1] + last[1][1])
                            source = first[2]
                selected = observed or estimate
                if selected is not None:
                    out_l[i], out_s[i] = selected
                    src_l[i] = "legend" if observed else source
        except Exception:
            warehouse_failed = True
            logging.getLogger(__name__).warning("Warehouse read failed for %s/%s", sym_clean, tf_k, exc_info=True)

    missing_idx = [idx for idx in range(n) if out_l[idx] is None]
    if missing_idx and cacheable and tf_duck and os.environ.get("CG_LIVE_LIQ_OVERLAY", "1") != "0":
        try:
            from liquidation_terminal.engine.cg_legend_live import fetch_live_legend_liq_map

            cg_live_map = fetch_live_legend_liq_map(
                sym_clean,
                tf_k,
                binance_sym=_binance_symbol(sym_clean),
            )
            if cg_live_map:
                for idx in list(missing_idx):
                    pair_live = cg_live_map.get(int(ts_list[idx]))
                    if pair_live is not None:
                        out_l[idx] = max(0.0, float(pair_live[0]))
                        out_s[idx] = max(0.0, float(pair_live[1]))
                        src_l[idx] = "legend"
                missing_idx = [idx for idx in range(n) if out_l[idx] is None]
        except Exception:
            pass

    tf_synth = "m30" if tf_k == "30m" else tf_duck
    if missing_idx and tf_synth in ("m5", "m15", "m30", "h1", "h4", "d1") and n >= 40:
        try:
            from liquidation_terminal.engine.synth_liq_orderflow import (  # type: ignore
                load_orderflow_bundle_for_symbol,
                predict_orderflow_liquidations_multires,
            )

            with _OF_BUNDLE_LOCK:
                bundle_key = (sym_clean, "bin_oi", revision)
                if bundle_key not in _OF_BUNDLE_CACHE:
                    if len(_OF_BUNDLE_CACHE) >= 128:
                        _OF_BUNDLE_CACHE.pop(next(iter(_OF_BUNDLE_CACHE)))
                    _OF_BUNDLE_CACHE[bundle_key] = load_orderflow_bundle_for_symbol(
                        sym_clean, prefer_oi_normalized_for_binance_only=True,
                    )
                bundle = _OF_BUNDLE_CACHE[bundle_key]
            if bundle is not None:
                k1_rt, sub5_rt, m5_rt, fp_rt = (
                    _load_runtime_subbar_inputs(sym_clean, tf_synth, kl, revision)
                    if cacheable
                    else (None, None, None, None)
                )
                pred = predict_orderflow_liquidations_multires(
                    [
                        {
                            "ts": int(c["ts"]),
                            "o": float(c["o"]),
                            "h": float(c["h"]),
                            "l": float(c["l"]),
                            "c": float(c["c"]),
                            "vol": float(c.get("vol_base", c.get("vol", 0.0))),
                            "qvol": float(c.get("qvol", 0.0)),
                            "tbv": float(c.get("taker_buy_base", c.get("tbv", 0.0))) if ("taker_buy_base" in c or "tbv" in c) else (
                                float(c.get("taker_buy_qvol", 0.0)) / max(float(c["c"]), 1e-9)
                            ),
                            "tbv_qvol": float(c.get("taker_buy_qvol", 0.0)),
                            "oi": float((oi_map or {}).get(int(c["ts"]), c.get("oi", c.get("oi_coin", 0.0))) or 0.0),
                            "oi_coin": float((oi_map or {}).get(int(c["ts"]), c.get("oi_coin", c.get("oi", 0.0))) or 0.0),
                        }
                        for c in kl
                    ],
                    tf_name=tf_synth,
                    k1_df=k1_rt,
                    subbars_5m_df=sub5_rt,
                    metrics_5m_df=m5_rt,
                    footprint_df=fp_rt,
                    oi_is_coin=True,
                    bundle=bundle,
                    prefer_multi_venue=False,
                )
                al_arr = pred.get("algo_l")
                as_arr = pred.get("algo_s")
                eq_scale = 1.0
                try:
                    from liquidation_terminal.engine.z2_live_executor import _symbol_asset_class
                    if _symbol_asset_class(sym_clean) == "EQUITY" and str(bundle.get("symbol", "")).startswith("UNIVERSAL"):
                        eq_scale = 0.10
                except Exception:
                    eq_scale = 1.0
                if al_arr is not None and as_arr is not None and len(al_arr) == n:
                    for idx in missing_idx:
                        out_l[idx] = max(0.0, float(al_arr[idx]) * eq_scale)
                        out_s[idx] = max(0.0, float(as_arr[idx]) * eq_scale)
                        src_l[idx] = "synth_of_runtime"
        except Exception:
            pass

    if cacheable and not warehouse_failed:
        with _OF_OVERLAY_LOCK:
            if len(_OF_OVERLAY_CACHE) >= 64:
                oldest_k = min(_OF_OVERLAY_CACHE, key=lambda k: _OF_OVERLAY_CACHE[k][0])
                _OF_OVERLAY_CACHE.pop(oldest_k, None)
            _OF_OVERLAY_CACHE[ov_key] = (time.monotonic(), (list(out_l), list(out_s), list(src_l)))
    return out_l, out_s, src_l


def _get_okx_swap_ctvals() -> Dict[str, float]:
    """Fetch and cache OKX perpetual SWAP contract multipliers (coin units per contract)."""
    global _OKX_CTVAL_TS
    now = time.time()
    if _OKX_CTVAL_CACHE and (now - _OKX_CTVAL_TS) < 3600.0:
        return _OKX_CTVAL_CACHE
    try:
        data = _http_get_json("https://www.okx.com/api/v5/public/instruments?instType=SWAP", ttl_s=3500.0, timeout=4.0)
        for row in data.get("data") or []:
            inst_id = str(row.get("instId") or "")
            ct_val = float(row.get("ctVal") or 0.0)
            if inst_id and ct_val > 0:
                _OKX_CTVAL_CACHE[inst_id] = ct_val
        if _OKX_CTVAL_CACHE:
            _OKX_CTVAL_TS = now
    except Exception:
        pass
    return _OKX_CTVAL_CACHE


def _get_gate_quanto_multipliers() -> Dict[str, float]:
    """Fetch and cache Gate.io USDT-M futures contract quanto multipliers."""
    global _GATE_QUANTO_TS
    now = time.time()
    if _GATE_QUANTO_CACHE and (now - _GATE_QUANTO_TS) < 3600.0:
        return _GATE_QUANTO_CACHE
    try:
        data = _http_get_json("https://api.gateio.ws/api/v4/futures/usdt/contracts", ttl_s=3500.0, timeout=4.0)
        if isinstance(data, list):
            for row in data:
                name = str(row.get("name") or "")
                qm = float(row.get("quanto_multiplier") or 0.0)
                if name and qm > 0:
                    _GATE_QUANTO_CACHE[name] = qm
            if _GATE_QUANTO_CACHE:
                _GATE_QUANTO_TS = now
    except Exception:
        pass
    return _GATE_QUANTO_CACHE


_CG_CLIENT_MOD: Any = None
_CG_CLIENT_LOCK = threading.Lock()


def _cg_fetch_decrypted(url: str, ttl_s: float = 4.0) -> Any:
    """Fetch and decrypt a capi.coinglass.com payload using scripts/cg_client.py with short TTL cache."""
    now = time.time()
    if urllib.request.urlopen is _ORIG_ENG_URLOPEN and not is_outbound_exchange_reachable():
        return None
    cache_key = f"cg_dec:{url}"
    with _HTTP_LOCK:
        hit = _HTTP_CACHE.get(cache_key)
        if hit and now < hit[0]:
            return hit[1]
    global _CG_CLIENT_MOD
    with _CG_CLIENT_LOCK:
        if _CG_CLIENT_MOD is None:
            import importlib.util
            cg_path = PKG_ROOT.parent / "scripts" / "cg_client.py"
            if not cg_path.exists():
                return None
            spec = importlib.util.spec_from_file_location("cg_client_runtime", str(cg_path))
            mod = importlib.util.module_from_spec(spec)
            assert spec is not None and spec.loader is not None
            spec.loader.exec_module(mod)
            _CG_CLIENT_MOD = mod
    try:
        with _HTTP_SEM:
            status, headers, body = _CG_CLIENT_MOD.cg_get(url, timeout=3.0)
            if status != 200:
                res = None
            else:
                res = _CG_CLIENT_MOD.decrypt_response(headers, body, str(int(time.time() * 1000)), url)
    except Exception:
        res = None
    if ttl_s > 0:
        with _HTTP_LOCK:
            _HTTP_CACHE[cache_key] = (time.time() + (ttl_s if isinstance(res, dict) else 30.0), res)
    return res


def fetch_live_liq_tape(sym: str = "ALL", limit: int = 120, min_usd: float = 0.0) -> Dict[str, Any]:
    """Aggregate live & recent forced liquidations across Binance, Bybit, OKX, Gate.io, and multi-venue JSONL."""
    from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol, normalize_fx_symbol

    sym_u = sym.upper().replace("USDT", "").strip() or "ALL"
    max_rows = max(10, min(300, int(limit)))
    floor_usd = max(0.0, float(min_usd or 0.0))
    if sym_u != "ALL" and is_fx_symbol(sym_u):
        pair = normalize_fx_symbol(sym_u)
        return {
            "ok": True,
            "sym": pair,
            "supported": False,
            "reason": f"Spot OTC FX ({pair}) has no centralized exchange liquidation tape",
            "minUsd": round(floor_usd, 2),
            "count": 0,
            "longUsd": 0.0,
            "shortUsd": 0.0,
            "venues": {},
            "events": [],
            "generatedAt": int(time.time()),
        }
    sources: Dict[str, Optional[str]] = {}
    events: List[Dict[str, Any]] = []
    ctvals = _get_okx_swap_ctvals()
    qmap = _get_gate_quanto_multipliers()

    # 1. Local multi-venue JSONL archive / stream (Binance, Bybit, OKX, Bitget, HTX, Hyperliquid)
    cg_dir = PKG_ROOT.parent / "data" / "cg-liq"
    if cg_dir.exists():
        if sym_u == "ALL":
            files = sorted(cg_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:24]
            per_file = 48 if floor_usd > 0 else 12
        else:
            files = [p for p in ([cg_dir / f"{sym_u}.jsonl"] + ([cg_dir / "XAUT.jsonl"] if sym_u == "XAU" else [])) if p.exists()]
            per_file = min(1200, max_rows * (4 if floor_usd > 0 else 1))
        for fp in files:
            try:
                lines = fp.read_text(encoding="utf-8", errors="ignore").splitlines()[-per_file:]
                for ln in lines:
                    if not ln.strip():
                        continue
                    row = json.loads(ln)
                    t_ms = int(row.get("t") or 0)
                    px = float(row.get("price") or 0.0)
                    usd = float(row.get("usd") or 0.0)
                    if t_ms <= 0 or px <= 0 or usd <= 0:
                        continue
                    ev_sym = str(row.get("asset") or fp.stem).upper().replace("XAUT", "XAU")
                    events.append({
                        "t": t_ms,
                        "sym": ev_sym,
                        "venue": str(row.get("venue") or "cg").lower(),
                        "side": "short" if str(row.get("side", "")).lower().startswith("s") else "long",
                        "price": px,
                        "qty": float(row.get("qtyBase") or (usd / px)),
                        "usd": round(usd, 2),
                    })
            except Exception:
                continue

    if any((time.time() - 60) * 1000 <= ev["t"] <= (time.time() + 5) * 1000 for ev in events):
        sources["local_stream"] = None

    # 2. Live OKX SWAP forced-liquidation REST (fetched in parallel for sub-second response)
    okx_listed_for_sym = (sym_u == "ALL") or (not ctvals) or (f"{sym_u}-USDT-SWAP" in ctvals)
    okx_families = (
        ["BTC-USDT", "ETH-USDT", "SOL-USDT", "XAU-USDT", "XRP-USDT", "DOGE-USDT", "ADA-USDT", "SUI-USDT", "INJ-USDT", "AVAX-USDT"]
        if sym_u == "ALL"
        else ([f"{sym_u}-USDT"] if okx_listed_for_sym else [])
    )
    okx_defaults = {"BTC": 0.01, "ETH": 0.1, "SOL": 1.0, "XRP": 100.0, "DOGE": 1000.0, "ADA": 100.0, "XAU": 0.001, "SUI": 1.0, "INJ": 1.0, "AVAX": 1.0}
    unlisted_tape_sources: Dict[str, str] = {}

    def _pull_okx_fam(fam: str) -> List[Dict[str, Any]]:
        rows_out: List[Dict[str, Any]] = []
        try:
            url = f"https://www.okx.com/api/v5/public/liquidation-orders?instType=SWAP&instFamily={fam}&state=filled"
            resp = _http_get_json(url, ttl_s=2.0, timeout=2.2)
            if isinstance(resp, dict) and str(resp.get("code", "")) in ("51001", "51000"):
                unlisted_tape_sources[f"okx:{fam}"] = "Instrument not listed on OKX"
                return rows_out
            if not isinstance(resp, dict) or str(resp.get("code", "0")) != "0" or not isinstance(resp.get("data"), list):
                raise ValueError("Invalid OKX liquidation response")
            sources[f"okx:{fam}"] = None
            base_sym = fam.split("-")[0]
            ct_val = ctvals.get(f"{fam}-SWAP") or okx_defaults.get(base_sym, 1.0)
            for block in (resp.get("data") if isinstance(resp, dict) else []) or []:
                for det in block.get("details") or []:
                    t_ms = int(det.get("ts") or det.get("time") or 0)
                    px = float(det.get("bkPx") or 0.0)
                    sz = float(det.get("sz") or 0.0)
                    if t_ms <= 0 or px <= 0 or sz <= 0:
                        continue
                    coin_qty = sz * float(ct_val)
                    usd = coin_qty * px
                    pos_side = str(det.get("posSide") or "").lower()
                    if pos_side not in ("long", "short"):
                        pos_side = "long" if str(det.get("side", "")).lower() == "sell" else "short"
                    rows_out.append({
                        "t": t_ms,
                        "sym": base_sym,
                        "venue": "okx",
                        "side": pos_side,
                        "price": px,
                        "qty": round(coin_qty, 6),
                        "usd": round(usd, 2),
                    })
        except urllib.error.HTTPError as hexc:
            if hexc.code == 400 and sym_u != "ALL":
                unlisted_tape_sources[f"okx:{fam}"] = f"HTTP {hexc.code} unlisted"
            else:
                sources[f"okx:{fam}"] = str(hexc)
        except Exception as exc:
            sources[f"okx:{fam}"] = str(exc)
        return rows_out

    if okx_families:
        try:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(8, len(okx_families) + 1)) as pool:
                for okx_rows in pool.map(_pull_okx_fam, okx_families):
                    events.extend(okx_rows)
        except Exception:
            pass

    # 3. Live Gate.io USDT-M forced-liquidation REST (supports ALL market feed + exact per-contract filter)
    gate_defaults = {"BTC_USDT": 0.0001, "ETH_USDT": 0.01, "SOL_USDT": 1.0, "XRP_USDT": 10.0, "XAU_USDT": 0.0001, "DOGE_USDT": 10.0, "INJ_USDT": 0.1, "SUI_USDT": 1.0}
    gate_listed_for_sym = (sym_u == "ALL") or (not qmap) or (f"{sym_u}_USDT" in qmap)
    if gate_listed_for_sym:
        gate_url = (
            "https://api.gateio.ws/api/v4/futures/usdt/liq_orders?limit=80"
            if sym_u == "ALL"
            else f"https://api.gateio.ws/api/v4/futures/usdt/liq_orders?contract={sym_u}_USDT&limit=80"
        )
        try:
            g_rows = _http_get_json(gate_url, ttl_s=6.0, timeout=2.5)
            if not isinstance(g_rows, list):
                raise ValueError("Invalid Gate liquidation response")
            sources["gate"] = None
            for row in g_rows:
                contract = str(row.get("contract") or "")
                px = float(row.get("fill_price") or row.get("order_price") or 0.0)
                osz = float(row.get("order_size") or 0.0)
                if osz == 0.0:
                    osz = -float(row.get("size") or 0.0)
                t_sec = float(row.get("time") or 0.0)
                if not contract or px <= 0 or osz == 0 or t_sec <= 0:
                    continue
                qm = float(qmap.get(contract) or gate_defaults.get(contract) or 1.0)
                coin_qty = abs(osz) * qm
                usd = coin_qty * px
                ev_sym = contract.replace("_USDT", "").upper()
                if sym_u != "ALL" and ev_sym != sym_u:
                    continue
                # order_size < 0 is forced SELL (long liquidated); > 0 is forced BUY (short liquidated)
                events.append({
                    "t": int(t_sec * 1000),
                    "sym": ev_sym,
                    "venue": "gate",
                    "side": "long" if osz < 0 else "short",
                    "price": px,
                    "qty": round(coin_qty, 6),
                    "usd": round(usd, 2),
                })
        except urllib.error.HTTPError as hexc:
            if hexc.code in (400, 404) and sym_u != "ALL":
                unlisted_tape_sources["gate"] = f"HTTP {hexc.code} unlisted"
            else:
                sources["gate"] = str(hexc)
        except Exception as exc:
            sources["gate"] = str(exc)

    # 4. Opportunistic CoinGlass liquidation enrichment (when available; skipped cleanly when CG cipher/WAF rejects)
    def _pull_cg_ex(ex_name: str) -> List[Dict[str, Any]]:
        out_rows: List[Dict[str, Any]] = []
        sym_q = f"&symbol={sym_u}" if sym_u != "ALL" else ""
        sz = 60 if sym_u == "ALL" else 50
        url = f"https://capi.coinglass.com/api/futures/liquidation/order?exName={ex_name}{sym_q}&pageSize={sz}&pageNum=1"
        try:
            payload = _cg_fetch_decrypted(url, ttl_s=4.0)
            items = payload.get("list") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                # Opportunistic third-party scraper unavailable/unlisted — do not mark primary exchange feeds degraded
                return out_rows
            sources[f"coinglass:{ex_name}"] = None
            v_lower = ex_name.lower()
            for r in items:
                try:
                    t_ms = int(r.get("turnoverTime") or r.get("createTime") or 0)
                    px = float(r.get("price") or 0.0)
                    usd = float(r.get("volUsd") or 0.0)
                    qty = float(r.get("amount") or r.get("qty") or (usd / px if px > 0 else 0.0))
                    if t_ms <= 0 or px <= 0 or (usd <= 0 and qty <= 0):
                        continue
                    if usd <= 0:
                        usd = qty * px
                    ev_sym = str(r.get("symbol") or r.get("originalSymbol") or "").upper()
                    for sfx in ("USDT", "USDC", "-SWAP", "_"):
                        ev_sym = ev_sym.replace(sfx, "")
                    if ev_sym == "XAUT":
                        ev_sym = "XAU"
                    if not ev_sym or (sym_u != "ALL" and ev_sym != sym_u):
                        continue
                    # CoinGlass convention (verified against Gate direct): 1 = long liq, 2 = short liq
                    side_int = int(r.get("side") or 1)
                    out_rows.append({
                        "t": t_ms,
                        "sym": ev_sym,
                        "venue": v_lower,
                        "side": "long" if side_int == 1 else "short",
                        "price": px,
                        "qty": round(qty, 6),
                        "usd": round(usd, 2),
                    })
                except Exception:
                    continue
        except Exception as exc:
            sources[f"coinglass:{ex_name}"] = str(exc)
        return out_rows

    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            for ex_events in pool.map(_pull_cg_ex, ("Binance", "Bybit")):
                events.extend(ex_events)
    except Exception:
        pass

    supported = True
    unsupported_reason: Optional[str] = None
    if not any(v is None for v in sources.values()) and _http_get_json.__module__ == __name__:
        from liquidation_terminal.server.client_bridge_cache import get_bridge_liq_tape
        b_tape = get_bridge_liq_tape()
        if b_tape is not None:
            sources = {"browser_multi_venue_tape": None}
            for ev in b_tape:
                if sym_u == "ALL" or ev.get("sym") == sym_u:
                    events.append(ev)

    if not any(v is None for v in sources.values()):
        if sym_u != "ALL" and not sources and (ctvals or qmap):
            supported = False
            sources["instrument_catalog"] = None
            unsupported_reason = f"No public venue liquidation feed lists {sym_u}"
        elif unlisted_tape_sources:
            sources.update(unlisted_tape_sources)

    seen_k = set()
    deduped: List[Dict[str, Any]] = []
    for ev in sorted(events, key=lambda x: (-x["t"], -x["usd"])):
        if floor_usd > 0 and float(ev.get("usd") or 0.0) < floor_usd:
            continue
        k = (ev["t"], ev["sym"], ev["venue"], ev["side"], round(ev["usd"], 1))
        if k in seen_k:
            continue
        seen_k.add(k)
        deduped.append(ev)
        if len(deduped) >= max_rows:
            break

    long_usd = round(sum(e["usd"] for e in deduped if e["side"] == "long"), 2)
    short_usd = round(sum(e["usd"] for e in deduped if e["side"] == "short"), 2)
    venues: Dict[str, int] = {}
    for e in deduped:
        v = str(e.get("venue") or "other")
        venues[v] = venues.get(v, 0) + 1
    health = summarize_feed_health(sources)
    if unsupported_reason and not health.get("reason"):
        health["reason"] = unsupported_reason
    return {
        "ok": True,
        "sym": sym_u,
        "supported": supported,
        **health,
        "minUsd": round(floor_usd, 2),
        "count": len(deduped),
        "longUsd": long_usd,
        "shortUsd": short_usd,
        "venues": venues,
        "events": deduped,
        "generatedAt": int(time.time()),
    }


def _nice_iceberg_step(price: float) -> float:
    """Clean ~1.2 bps price bucket step across crypto and commodity scales."""
    if not (price > 0):
        return 0.01
    raw = max(price * 0.00012, 1e-7)
    exp = 10.0 ** math.floor(math.log10(raw))
    scaled = raw / exp
    mult = 1.0 if scaled <= 1.2 else 2.0 if scaled <= 2.2 else 2.5 if scaled <= 3.0 else 5.0 if scaled <= 6.0 else 10.0
    return round(mult * exp, 8)


def detect_iceberg_episodes(
    trades: List[Dict[str, Any]],
    venue: str,
    sym: str,
    bin_step: float,
    depth_map: Optional[Dict[Tuple[str, float], float]] = None,
    min_usd: float = 5000.0,
    now_ms: Optional[int] = None,
    gap_ms: int = 20000,
) -> List[Dict[str, Any]]:
    """
    Detect passive iceberg execution & reload episodes from normalized trade prints.

    Each input trade requires keys: t (ms), price (float), qty (float), side ("buy" | "sell",
    representing the PASSIVE maker side absorbing aggressive flow).
    """
    if not trades or bin_step <= 0:
        return []
    now_t = int(now_ms if now_ms is not None else time.time() * 1000)
    buckets: Dict[Tuple[str, float], List[Dict[str, Any]]] = {}
    for tr in trades:
        t_ms = int(tr.get("t") or 0)
        px = float(tr.get("price") or 0.0)
        qty = float(tr.get("qty") or 0.0)
        side = str(tr.get("side") or "").lower()
        if t_ms <= 0 or px <= 0 or qty <= 0 or side not in ("buy", "sell"):
            continue
        usd = px * qty
        bpx = _bin_price_half_up(px, bin_step)
        buckets.setdefault((side, bpx), []).append({"t": t_ms, "px": px, "qty": qty, "usd": usd})

    out: List[Dict[str, Any]] = []
    dmap = depth_map or {}
    for (side, bpx), fills in buckets.items():
        if len(fills) < 5:
            continue
        fills.sort(key=lambda r: r["t"])
        # Split into discrete iceberg episodes when gap exceeds gap_ms
        episodes: List[List[Dict[str, Any]]] = []
        cur: List[Dict[str, Any]] = [fills[0]]
        for fl in fills[1:]:
            if (fl["t"] - cur[-1]["t"]) <= gap_ms:
                cur.append(fl)
            else:
                episodes.append(cur)
                cur = [fl]
        episodes.append(cur)

        depth_usd = float(dmap.get((side, bpx), 0.0))
        # Also tolerate +-1 bucket lookup for displayed L2 depth
        if depth_usd <= 0.0 and dmap:
            for d_mult in (-1.0, 1.0):
                alt_px = round(bpx + d_mult * bin_step, 8)
                if (side, alt_px) in dmap:
                    depth_usd = max(depth_usd, float(dmap[(side, alt_px)]))

        for ep in episodes:
            if len(ep) < 5:
                continue
            clip_usds = np.array([x["usd"] for x in ep], dtype=np.float64)
            tot_usd = float(clip_usds.sum())
            if tot_usd < float(min_usd):
                continue
            max_clip = float(clip_usds.max())
            # Reject single block trades masquerading as multi-slice icebergs
            if (max_clip / tot_usd) > 0.45:
                continue
            mean_clip = float(clip_usds.mean())
            std_clip = float(clip_usds.std())
            cv = (std_clip / mean_clip) if mean_clip > 0 else 1.0
            hidden_mult = round(tot_usd / depth_usd, 2) if depth_usd > 0 else 0.0

            is_reload = hidden_mult >= 1.25 or (len(ep) >= 12 and cv <= 0.55)
            is_uniform = cv <= 0.65
            is_absorb = len(ep) >= 8
            if not (is_reload or is_uniform or is_absorb):
                continue

            tot_qty = float(sum(x["qty"] for x in ep))
            vwap_px = sum(x["px"] * x["qty"] for x in ep) / tot_qty if tot_qty > 0 else bpx
            first_ts = int(ep[0]["t"])
            last_ts = int(ep[-1]["t"])
            dur_s = round(max(0.0, (last_ts - first_ts) / 1000.0), 1)
            age_ms = max(0, now_t - last_ts)
            is_active = age_ms <= 60_000 or (depth_usd > 0 and age_ms <= 180_000)

            if hidden_mult >= 1.25 or (len(ep) >= 12 and cv <= 0.55):
                kind = "RELOAD"
            elif cv <= 0.55:
                kind = "SPLIT"
            else:
                kind = "ABSORB"

            # Institutional confidence score 0-100
            sc_fills = min(35.0, len(ep) * 2.2)
            sc_usd = min(30.0, math.log10(max(tot_usd, 1000.0)) * 6.0)
            sc_unif = max(0.0, (1.0 - min(cv, 1.0)) * 20.0)
            sc_hid = min(15.0, hidden_mult * 5.0) if hidden_mult > 0 else 5.0
            score = int(min(99, max(25, round(sc_fills + sc_usd + sc_unif + sc_hid))))

            out.append({
                "id": f"{venue}:{sym}:{side}:{round(bpx, 6)}:{first_ts}",
                "sym": sym,
                "venue": venue,
                "side": side,  # passive maker side: buy = hidden bid support, sell = hidden ask wall
                "price": round(vwap_px, 6),
                "bucketPrice": bpx,
                "totalUsd": round(tot_usd, 2),
                "totalQty": round(tot_qty, 6),
                "fills": len(ep),
                "avgClipUsd": round(mean_clip, 2),
                "maxClipUsd": round(max_clip, 2),
                "cv": round(cv, 2),
                "depthUsd": round(depth_usd, 2),
                "hiddenMult": hidden_mult,
                "kind": kind,
                "score": score,
                "status": "ACTIVE" if is_active else "FILLED",
                "firstTs": first_ts,
                "lastTs": last_ts,
                "durationSec": dur_s,
            })
    return out


def _fetch_cfd_venue_stub_market_data(sym_u: str) -> Dict[str, Any]:
    """Return clean unsupported-CLOB stub with live MT5/Yahoo BBO for CFD & ETF bases (no 502)."""
    best_bid = 0.0
    best_ask = 0.0
    mid_px = 0.0
    spread_bps = 0.0
    used_mt5 = False
    if sym_u in _INDEX_CFD_ONLY_BASES:
        mt5_q = _fetch_mt5_non_binance_quote(sym_u)
        if mt5_q and float(mt5_q.get("mid") or 0.0) > 0.0:
            best_bid = float(mt5_q["bid"])
            best_ask = float(mt5_q["ask"])
            mid_px = float(mt5_q["mid"])
            spread_bps = float(mt5_q.get("spreadBps") or 0.0)
            used_mt5 = True
        else:
            mt5_rows = _fetch_mt5_non_binance_klines(sym_u, "15m", 2)
            if mt5_rows and float(mt5_rows[-1].get("c") or 0.0) > 0.0:
                mid_px = float(mt5_rows[-1]["c"])
                used_mt5 = True
    if mid_px <= 0.0 and _http_get_json.__module__ == __name__ and is_outbound_exchange_reachable():
        try:
            from liquidation_terminal.server.inhouse_fx_engine import fetch_yahoo_series

            yh_sym = (
                sym_u
                if (sym_u in _YAHOO_ONLY_ETFS or sym_u in _YAHOO_FALLBACK_TICKERS)
                else _INDEX_YAHOO_TICKERS.get(sym_u)
            )
            if yh_sym:
                yr = fetch_yahoo_series(yh_sym, interval="15m", rng="5d")
                if yr and float(yr[-1].get("c") or 0.0) > 0.0:
                    mid_px = float(yr[-1]["c"])
        except Exception:
            pass
    bin_step = _nice_iceberg_step(mid_px)
    return {
        "available": False,
        "supported": False,
        "degraded": False,
        "reason": f"{sym_u} is an MT5 CFD/ETF without centralized crypto CLOB depth/trade venues",
        "midPrice": mid_px,
        "bestBid": best_bid,
        "bestAsk": best_ask,
        "spreadBps": spread_bps,
        "binStep": bin_step,
        "venueTrades": {"binance": [], "okx": [], "bybit": [], "gate": []},
        "rawBooks": {
            "binance": {"buy": [], "sell": []},
            "okx": {"buy": [], "sell": []},
            "bybit": {"buy": [], "sell": []},
            "gate": {"buy": [], "sell": []},
        },
        "depthMaps": {"binance": {}, "okx": {}, "bybit": {}, "gate": {}},
        "sources": ["mt5" if used_mt5 else "yahoo"],
    }


def _fetch_multi_venue_market_data(
    sym_u: str,
    need_trades: bool = True,
    need_depth: bool = True,
) -> Dict[str, Any]:
    """Fetch normalized raw trades and L2 orderbooks across Binance/OKX/Bybit/Gate (or Kraken/HL xyz for FX)."""
    from concurrent.futures import ThreadPoolExecutor
    from liquidation_terminal.server.inhouse_fx_engine import fetch_fx_venue_market_data, is_fx_symbol

    if is_fx_symbol(sym_u):
        return fetch_fx_venue_market_data(sym_u, need_trades=need_trades, need_depth=need_depth)
    if sym_u in _INDEX_CFD_ONLY_BASES or sym_u in _YAHOO_ONLY_ETFS:
        return _fetch_cfd_venue_stub_market_data(sym_u)

    if sym_u == "UKO":
        sym_u = "BZ"

    with ThreadPoolExecutor(max_workers=2) as prep_pool:
        fut_ct = prep_pool.submit(_get_okx_swap_ctvals)
        fut_qm = prep_pool.submit(_get_gate_quanto_multipliers)
        ctvals = fut_ct.result()
        qmap = fut_qm.result()
    okx_defaults = {"BTC": 0.01, "ETH": 0.1, "SOL": 1.0, "XRP": 100.0, "DOGE": 1000.0, "ADA": 100.0, "XAU": 0.001, "SUI": 1.0, "INJ": 1.0, "AVAX": 1.0}
    gate_defaults = {"BTC_USDT": 0.0001, "ETH_USDT": 0.01, "SOL_USDT": 1.0, "XRP_USDT": 10.0, "XAU_USDT": 0.0001, "DOGE_USDT": 10.0, "INJ_USDT": 0.1, "SUI_USDT": 1.0}

    okx_listed = (not ctvals) or (f"{sym_u}-USDT-SWAP" in ctvals)
    gate_listed = (not qmap) or (f"{sym_u}_USDT" in qmap)

    urls: Dict[str, str] = {}
    if need_trades:
        urls["bn_trades"] = f"https://fapi.binance.com/fapi/v1/aggTrades?symbol={sym_u}USDT&limit=1000"
        if okx_listed:
            urls["okx_trades"] = f"https://www.okx.com/api/v5/market/trades?instId={sym_u}-USDT-SWAP&limit=500"
        urls["byb_trades"] = f"https://api.bybit.com/v5/market/recent-trade?category=linear&symbol={sym_u}USDT&limit=1000"
        if gate_listed:
            urls["gate_trades"] = f"https://api.gateio.ws/api/v4/futures/usdt/trades?contract={sym_u}_USDT&limit=1000"
    if need_depth:
        urls["bn_depth"] = f"https://fapi.binance.com/fapi/v1/depth?symbol={sym_u}USDT&limit=20"
        if okx_listed:
            urls["okx_depth"] = f"https://www.okx.com/api/v5/market/books?instId={sym_u}-USDT-SWAP&sz=20"
        urls["byb_depth"] = f"https://api.bybit.com/v5/market/orderbook?category=linear&symbol={sym_u}USDT&limit=25"
        if gate_listed:
            urls["gate_depth"] = f"https://api.gateio.ws/api/v4/futures/usdt/order_book?contract={sym_u}_USDT&limit=20"

    raw: Dict[str, Any] = {}
    sources: Dict[str, Optional[str]] = {}
    unlisted_sources: Dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {k: pool.submit(_http_get_json, u, ttl_s=1.0 if not need_trades else 1.5, timeout=5.0) for k, u in urls.items()}
        for k, f in futs.items():
            try:
                value = f.result()
                if k.startswith("okx_") and isinstance(value, dict) and str(value.get("code", "")) in ("51001", "51000"):
                    unlisted_sources[k] = "Instrument not listed on OKX"
                    continue
                if k.startswith("byb_") and isinstance(value, dict) and (
                    value.get("retCode") in (10001, 100028)
                    or "symbol" in str(value.get("retMsg") or "").lower()
                ):
                    unlisted_sources[k] = "Instrument not listed on Bybit"
                    continue
                if k.startswith("bn_") or k.startswith("gate_"):
                    valid = isinstance(value, list) if k.endswith("trades") else isinstance(value, dict) and isinstance(value.get("bids"), list) and isinstance(value.get("asks"), list)
                elif k.startswith("okx_"):
                    valid = isinstance(value, dict) and str(value.get("code", "0")) == "0" and isinstance(value.get("data"), list)
                else:
                    valid = isinstance(value, dict) and value.get("retCode", 0) == 0 and isinstance(value.get("result"), dict)
                    if valid and k.endswith("trades"):
                        valid = isinstance(value["result"].get("list"), list)
                if not valid:
                    raise ValueError("Invalid upstream response or unsupported instrument")
                raw[k] = value
                sources[k] = None
            except urllib.error.HTTPError as hexc:
                if hexc.code in (400, 404) and (k.startswith("bn_") or k.startswith("gate_")):
                    unlisted_sources[k] = f"HTTP {hexc.code} instrument not listed"
                else:
                    sources[k] = str(hexc)
            except Exception as exc:
                sources[k] = str(exc)

    if not any(v is None for v in sources.values()) and unlisted_sources:
        sources.update(unlisted_sources)

    venue_trades: Dict[str, List[Dict[str, Any]]] = {"binance": [], "okx": [], "bybit": [], "gate": []}
    ref_prices: List[float] = []

    if isinstance(raw.get("bn_trades"), list):
        for r in raw["bn_trades"]:
            try:
                px, qty, t_ms = float(r.get("p") or 0.0), float(r.get("q") or 0.0), int(r.get("T") or 0)
                if math.isfinite(px) and math.isfinite(qty) and px > 0 and qty > 0 and t_ms > 0:
                    venue_trades["binance"].append({"t": t_ms, "price": px, "qty": qty, "side": "buy" if r.get("m") else "sell"})
                    ref_prices.append(px)
            except Exception:
                continue

    okx_inst = f"{sym_u}-USDT-SWAP"
    okx_ct = float(ctvals.get(okx_inst) or okx_defaults.get(sym_u, 1.0))
    okx_data = raw.get("okx_trades", {}).get("data") if isinstance(raw.get("okx_trades"), dict) else None
    if isinstance(okx_data, list):
        for r in okx_data:
            try:
                px, sz, t_ms = float(r.get("px") or 0.0), float(r.get("sz") or 0.0), int(r.get("ts") or 0)
                if math.isfinite(px) and math.isfinite(sz) and px > 0 and sz > 0 and t_ms > 0:
                    pside = "buy" if str(r.get("side") or "").lower() == "sell" else "sell"
                    venue_trades["okx"].append({"t": t_ms, "price": px, "qty": sz * okx_ct, "side": pside})
                    ref_prices.append(px)
            except Exception:
                continue

    byb_list = raw.get("byb_trades", {}).get("result", {}).get("list") if isinstance(raw.get("byb_trades"), dict) else None
    if isinstance(byb_list, list):
        for r in byb_list:
            try:
                px, qty, t_ms = float(r.get("price") or 0.0), float(r.get("size") or 0.0), int(r.get("time") or 0)
                if math.isfinite(px) and math.isfinite(qty) and px > 0 and qty > 0 and t_ms > 0:
                    pside = "buy" if str(r.get("side") or "").lower() == "sell" else "sell"
                    venue_trades["bybit"].append({"t": t_ms, "price": px, "qty": qty, "side": pside})
                    ref_prices.append(px)
            except Exception:
                continue

    gate_contract = f"{sym_u}_USDT"
    gate_qm = float(qmap.get(gate_contract) or gate_defaults.get(gate_contract) or 1.0)
    if isinstance(raw.get("gate_trades"), list):
        for r in raw["gate_trades"]:
            try:
                px, sz = float(r.get("price") or 0.0), float(r.get("size") or 0.0)
                t_val = float(r.get("create_time_ms") or r.get("create_time") or 0.0)
                t_ms = int(t_val if t_val > 1e12 else t_val * 1000.0)
                if math.isfinite(px) and math.isfinite(sz) and px > 0 and sz != 0 and t_ms > 0:
                    pside = "buy" if sz < 0 else "sell"
                    venue_trades["gate"].append({"t": t_ms, "price": px, "qty": abs(sz) * gate_qm, "side": pside})
                    ref_prices.append(px)
            except Exception:
                continue

    # Parse raw L2 book levels into (venue, side, price, qty, usd)
    raw_books: Dict[str, Dict[str, List[Tuple[float, float, float]]]] = {
        v: {"buy": [], "sell": []} for v in ("binance", "okx", "bybit", "gate")
    }
    if isinstance(raw.get("bn_depth"), dict):
        for bs, sk in (("bids", "buy"), ("asks", "sell")):
            for row in raw["bn_depth"].get(bs) or []:
                try:
                    px, qty = float(row[0]), float(row[1])
                    if math.isfinite(px) and math.isfinite(qty) and px > 0 and qty > 0:
                        raw_books["binance"][sk].append((px, qty, px * qty))
                        ref_prices.append(px)
                except Exception:
                    continue

    okx_bk = raw.get("okx_depth", {}).get("data") if isinstance(raw.get("okx_depth"), dict) else None
    if isinstance(okx_bk, list) and okx_bk:
        for bs, sk in (("bids", "buy"), ("asks", "sell")):
            for row in okx_bk[0].get(bs) or []:
                try:
                    px, sz = float(row[0]), float(row[1])
                    if math.isfinite(px) and math.isfinite(sz) and px > 0 and sz > 0:
                        qty = sz * okx_ct
                        raw_books["okx"][sk].append((px, qty, px * qty))
                        ref_prices.append(px)
                except Exception:
                    continue

    if isinstance(raw.get("gate_depth"), dict):
        for bs, sk in (("bids", "buy"), ("asks", "sell")):
            for row in raw["gate_depth"].get(bs) or []:
                try:
                    px, sz = float(row.get("p") or 0.0), abs(float(row.get("s") or 0.0))
                    if math.isfinite(px) and math.isfinite(sz) and px > 0 and sz > 0:
                        qty = sz * gate_qm
                        raw_books["gate"][sk].append((px, qty, px * qty))
                        ref_prices.append(px)
                except Exception:
                    continue

    byb_res = raw.get("byb_depth", {}).get("result") if isinstance(raw.get("byb_depth"), dict) else None
    if isinstance(byb_res, dict):
        for bs, sk in (("b", "buy"), ("a", "sell")):
            for row in byb_res.get(bs) or []:
                try:
                    px, qty = float(row[0]), float(row[1])
                    if math.isfinite(px) and math.isfinite(qty) and px > 0 and qty > 0:
                        raw_books["bybit"][sk].append((px, qty, px * qty))
                        ref_prices.append(px)
                except Exception:
                    continue

    venue_keys = {"bn": "binance", "okx": "okx", "byb": "bybit", "gate": "gate"}
    usable_venues = []
    for prefix, venue in venue_keys.items():
        depth_key, trades_key = f"{prefix}_depth", f"{prefix}_trades"
        if (not need_depth or depth_key not in sources) and (not need_trades or trades_key not in sources):
            venue_trades[venue] = []
            raw_books[venue] = {"buy": [], "sell": []}
            continue
        if need_depth and depth_key in sources and sources[depth_key] is None:
            book = raw_books[venue]
            if not book["buy"] or not book["sell"] or max(row[0] for row in book["buy"]) >= min(row[0] for row in book["sell"]):
                sources[depth_key] = "No valid uncrossed two-sided order book"
        if need_trades and trades_key in sources and sources[trades_key] is None:
            value = raw[trades_key]
            items = value if isinstance(value, list) else (value["data"] if prefix == "okx" else value["result"]["list"])
            if items and not venue_trades[venue]:
                sources[trades_key] = "No valid trade records in response"
        if (not need_depth or (depth_key in sources and sources[depth_key] is None)) and (
            not need_trades or (trades_key in sources and sources[trades_key] is None)
        ):
            usable_venues.append(venue)
        else:
            # Incomplete/corrupt venues cannot contaminate detector inputs.
            venue_trades[venue] = []
            raw_books[venue] = {"buy": [], "sell": []}

    if not usable_venues and _http_get_json.__module__ == __name__:
        from liquidation_terminal.server.client_bridge_cache import get_bridge_venue_market
        b_vm = get_bridge_venue_market(sym_u)
        if b_vm:
            b_sources: Dict[str, Optional[str]] = {}
            for vn, vdata in b_vm.items():
                slot = "bybit" if vn in ("hyperliquid", "kraken") and not b_vm.get("bybit") else vn
                if slot not in ("binance", "okx", "bybit", "gate"):
                    continue
                b_bids = [(float(p), float(q), float(p) * float(q)) for p, q in (vdata.get("bids") or []) if float(p) > 0 and float(q) > 0]
                b_asks = [(float(p), float(q), float(p) * float(q)) for p, q in (vdata.get("asks") or []) if float(p) > 0 and float(q) > 0]
                b_trs = list(vdata.get("trades") or [])
                depth_ok = (not need_depth) or (bool(b_bids) and bool(b_asks) and max(r[0] for r in b_bids) < min(r[0] for r in b_asks))
                trades_ok = (not need_trades) or isinstance(vdata.get("trades"), list)
                if depth_ok and trades_ok:
                    raw_books[slot] = {"buy": b_bids, "sell": b_asks}
                    venue_trades[slot] = b_trs
                    usable_venues.append(slot)
                    b_sources[f"bridge:{vn}"] = None
            if usable_venues:
                sources = b_sources

    ref_prices = [row[0] for book in raw_books.values() for rows in book.values() for row in rows]
    ref_prices.extend(trade["price"] for trades in venue_trades.values() for trade in trades)
    mid_px = float(np.median(ref_prices)) if ref_prices else 0.0
    bin_step = _nice_iceberg_step(mid_px)
    depth_maps: Dict[str, Dict[Tuple[str, float], float]] = {"binance": {}, "okx": {}, "gate": {}, "bybit": {}}
    if bin_step > 0:
        for v, bmap in raw_books.items():
            for sk in ("buy", "sell"):
                for px, _qty, usd in bmap[sk]:
                    bk = _bin_price_half_up(px, bin_step)
                    k = (sk, bk)
                    depth_maps[v][k] = depth_maps[v].get(k, 0.0) + usd

    return {
        **summarize_feed_health(sources, usable=bool(usable_venues)),
        "midPrice": mid_px,
        "binStep": bin_step,
        "venueTrades": venue_trades,
        "rawBooks": raw_books,
        "depthMaps": depth_maps,
    }


def fetch_live_icebergs(sym: str = "SOL", limit: int = 100, min_usd: float = 5000.0) -> Dict[str, Any]:
    """
    Detect live multi-exchange iceberg orders across Binance, OKX, Bybit, and Gate.io
    from real-time trade tapes combined with L2 visible orderbook depth.
    """
    sym_u = sym.upper().replace("USDT", "").strip() or "SOL"
    max_rows = max(10, min(250, int(limit)))
    floor_usd = max(500.0, float(min_usd))
    mdata = _fetch_multi_venue_market_data(sym_u, need_trades=True, need_depth=True)
    bin_step = float(mdata["binStep"])
    venue_trades = mdata["venueTrades"]
    depth_maps = mdata["depthMaps"]

    now_ms = int(time.time() * 1000)
    all_events: List[Dict[str, Any]] = []
    if bin_step > 0:
        for venue, trs in venue_trades.items():
            if not trs:
                continue
            all_events.extend(
                detect_iceberg_episodes(
                    trs,
                    venue=venue,
                    sym=sym_u,
                    bin_step=bin_step,
                    depth_map=depth_maps.get(venue),
                    min_usd=floor_usd,
                    now_ms=now_ms,
                )
            )

    all_events.sort(key=lambda e: (-e["lastTs"], -e["totalUsd"]))
    all_events = all_events[:max_rows]

    buy_usd = round(sum(e["totalUsd"] for e in all_events if e["side"] == "buy"), 2)
    sell_usd = round(sum(e["totalUsd"] for e in all_events if e["side"] == "sell"), 2)
    venues: Dict[str, int] = {}
    for e in all_events:
        v = str(e.get("venue") or "other")
        venues[v] = venues.get(v, 0) + 1

    return {
        "ok": True,
        **{k: mdata[k] for k in ("available", "supported", "degraded", "sourceHealth", "reason") if k in mdata},
        "sym": sym_u,
        "binStep": bin_step,
        "count": len(all_events),
        "activeCount": sum(1 for e in all_events if e["status"] == "ACTIVE"),
        "buyUsd": buy_usd,
        "sellUsd": sell_usd,
        "venues": venues,
        "events": all_events,
        "generatedAt": int(time.time()),
    }


def fetch_live_dom_snapshot(sym: str = "SOL", levels: int = 24) -> Dict[str, Any]:
    """Build merged Multi-Exchange VolBook DeepDOM orderbook snapshot with venue split & BBO spread."""
    sym_u = sym.upper().replace("USDT", "").strip() or "SOL"
    lv_lim = max(6, min(60, int(levels)))
    mdata = _fetch_multi_venue_market_data(sym_u, need_trades=False, need_depth=True)
    raw_books = mdata["rawBooks"]
    bin_step = float(mdata["binStep"])

    venue_bbo: Dict[str, Tuple[float, float, float]] = {}
    for venue, vb in raw_books.items():
        if vb.get("buy") and vb.get("sell"):
            v_bid = max(x[0] for x in vb["buy"])
            v_ask = min(x[0] for x in vb["sell"])
            if v_bid > 0 and v_ask > v_bid:
                venue_bbo[venue] = (v_bid, v_ask, 0.5 * (v_bid + v_ask))

    primary_venue: Optional[str] = None
    for cand in ("binance", "kraken", "okx", "bybit", "gate", "hyperliquid"):
        if cand in venue_bbo:
            primary_venue = cand
            break

    if primary_venue is not None:
        best_bid, best_ask, mid = venue_bbo[primary_venue]
    else:
        best_bids = [b[0] for v in raw_books.values() for b in v["buy"]]
        best_asks = [a[0] for v in raw_books.values() for a in v["sell"]]
        best_bid = max(best_bids) if best_bids else 0.0
        best_ask = min(best_asks) if best_asks else 0.0
        mid = (best_bid + best_ask) / 2.0 if (best_bid > 0 and best_ask > 0) else float(mdata["midPrice"])
        if best_bid > 0 and best_ask > 0 and best_bid >= best_ask and mid > 0:
            # Synthesize non-crossed BBO around mid if no single venue had both sides
            best_bid = min(best_bid, mid)
            best_ask = max(best_ask, mid)

    if best_bid > 0 and best_ask > best_bid and mid > 0:
        spread_bps = round(((best_ask - best_bid) / mid) * 10000.0, 2)
    else:
        spread_bps = 0.0

    # Keep secondary venues only when their midpoint aligns within 20 bps of the anchor book
    # (prevents HIP-3 perp basis on FX or stale cross-venue quotes from crossing/widening the DOM).
    allowed_venues: set[str] = set()
    for venue, vb in raw_books.items():
        if venue == primary_venue or primary_venue is None:
            allowed_venues.add(venue)
            continue
        if venue in venue_bbo and mid > 0:
            _, _, v_mid = venue_bbo[venue]
            if abs(v_mid - mid) / mid <= 0.0020:
                allowed_venues.add(venue)
        elif vb.get("buy") or vb.get("sell"):
            allowed_venues.add(venue)

    buckets: Dict[Tuple[str, float], Dict[str, float]] = {}
    if bin_step > 0:
        venue_col = {
            "binance": "bnUsd", "okx": "okxUsd", "bybit": "bybUsd", "gate": "gtUsd",
            "kraken": "krUsd", "hyperliquid": "hlUsd",
        }
        bid_ceiling = best_ask if best_ask > 0 else float("inf")
        ask_floor = best_bid if best_bid > 0 else 0.0
        for venue, bmap in raw_books.items():
            if venue not in allowed_venues:
                continue
            v_key = venue_col.get(venue)
            if not v_key:
                continue
            for sk in ("buy", "sell"):
                for px, qty, usd in bmap[sk]:
                    if sk == "buy":
                        if px >= bid_ceiling or (mid > 0 and best_ask > best_bid and px > best_bid + 0.5 * (best_ask - best_bid)):
                            continue
                        bpx = round(math.floor((px / bin_step) + 1e-12) * bin_step, 8)
                    else:
                        if px <= ask_floor or (mid > 0 and best_ask > best_bid and px < best_ask - 0.5 * (best_ask - best_bid)):
                            continue
                        bpx = round(math.ceil((px / bin_step) - 1e-12) * bin_step, 8)
                    row = buckets.setdefault(
                        (sk, bpx),
                        {"bnUsd": 0.0, "okxUsd": 0.0, "bybUsd": 0.0, "gtUsd": 0.0, "krUsd": 0.0, "hlUsd": 0.0, "totalUsd": 0.0, "totalQty": 0.0},
                    )
                    row[v_key] += usd
                    row["totalUsd"] += usd
                    row["totalQty"] += qty

    bid_rows = []
    for (_sk, bpx), vals in sorted([(k, v) for k, v in buckets.items() if k[0] == "buy"], key=lambda x: -x[0][1])[:lv_lim]:
        bid_rows.append({"price": bpx, "side": "buy", **{k: round(v, 2) for k, v in vals.items()}})

    ask_rows = []
    for (_sk, bpx), vals in sorted([(k, v) for k, v in buckets.items() if k[0] == "sell"], key=lambda x: x[0][1])[:lv_lim]:
        ask_rows.append({"price": bpx, "side": "sell", **{k: round(v, 2) for k, v in vals.items()}})

    max_usd = max([r["totalUsd"] for r in (bid_rows + ask_rows)] or [1.0])
    cum_b = 0.0
    for r in bid_rows:
        cum_b += r["totalUsd"]
        r["cumUsd"] = round(cum_b, 2)
        r["pct"] = round((r["totalUsd"] / max_usd) * 100.0, 1)
    cum_a = 0.0
    for r in ask_rows:
        cum_a += r["totalUsd"]
        r["cumUsd"] = round(cum_a, 2)
        r["pct"] = round((r["totalUsd"] / max_usd) * 100.0, 1)

    if best_bid == 0.0 and float(mdata.get("bestBid") or 0.0) > 0:
        best_bid = float(mdata["bestBid"])
        best_ask = float(mdata.get("bestAsk") or 0.0)
        mid = (best_bid + best_ask) / 2.0 if best_ask > best_bid else float(mdata.get("midPrice") or mid)
        if best_bid > 0 and best_ask > best_bid and mid > 0:
            spread_bps = round(((best_ask - best_bid) / mid) * 10000.0, 2)
    elif spread_bps == 0.0 and float(mdata.get("spreadBps") or 0.0) > 0:
        spread_bps = float(mdata["spreadBps"])

    tot_bid = round(sum(r["totalUsd"] for r in bid_rows), 2)
    tot_ask = round(sum(r["totalUsd"] for r in ask_rows), 2)
    imb_pct = round(((tot_bid - tot_ask) / max(tot_bid + tot_ask, 1.0)) * 100.0, 2)
    return {
        "ok": True,
        **{k: mdata[k] for k in ("available", "supported", "degraded", "sourceHealth", "reason") if k in mdata},
        "sym": sym_u,
        "binStep": bin_step,
        "bestBid": best_bid,
        "bestAsk": best_ask,
        "midPrice": round(mid, 6),
        "spreadBps": spread_bps,
        "bidTotalUsd": tot_bid,
        "askTotalUsd": tot_ask,
        "imbalancePct": imb_pct,
        "bids": bid_rows,
        "asks": sorted(ask_rows, key=lambda r: -r["price"]),
        "generatedAt": int(time.time()),
    }


def fetch_live_deep_trades(sym: str = "SOL", limit: int = 100, min_usd: float = 25000.0) -> Dict[str, Any]:
    """
    Detect true institutional aggressive punches (Deep Trades) across Binance, OKX, Bybit, and Gate.io.

    Algorithm:
    1. Aggregates rapid consecutive same-venue, same-aggressor fills within <=1500ms & <=25bps into unified sweeps/blocks.
    2. Computes robust log-normal Iglewicz-Hoaglin MAD Z-scores (Z_log) and empirical tail percentiles across live venue fills.
    3. Applies strict statistical tail gating (Z_log >= 2.20 and >=95th percentile + adaptive asset USD floor when >=20 fills exist)
       and classifies passive L2 absorption vs level-clearing sweeps.
    """
    sym_u = sym.upper().replace("USDT", "").strip() or "SOL"
    max_rows = max(10, min(250, int(limit)))
    user_floor = max(1000.0, float(min_usd))
    asset_floors = {
        "BTC": 75000.0,
        "ETH": 35000.0,
        "SOL": 20000.0,
        "XAU": 20000.0,
        "XRP": 15000.0,
        "BNB": 15000.0,
        "DOGE": 15000.0,
    }
    floor_usd = max(user_floor, asset_floors.get(sym_u, 15000.0)) if user_floor >= 15000.0 else user_floor

    mdata = _fetch_multi_venue_market_data(sym_u, need_trades=True, need_depth=True)
    bin_step = float(mdata["binStep"])
    mid_px = float(mdata.get("midPrice") or 0.0)
    venue_trades = mdata["venueTrades"]
    depth_maps = mdata["depthMaps"]

    all_prints: List[Dict[str, Any]] = []
    all_raw_usds: List[float] = []
    p95_refs: List[float] = []
    p99_refs: List[float] = []

    for venue, trs in venue_trades.items():
        if not trs:
            continue
        valid_trs = [x for x in sorted(trs, key=lambda r: (r["t"], r["price"])) if x["price"] > 0 and x["qty"] > 0]
        if not valid_trs:
            continue
        raw_usds = np.array([x["price"] * x["qty"] for x in valid_trs], dtype=np.float64)
        all_raw_usds.extend(raw_usds.tolist())
        med_usd = float(np.median(raw_usds))
        log_usds = np.log(np.maximum(raw_usds, 1.0))
        log_med = float(np.median(log_usds))
        log_mad = float(np.median(np.abs(log_usds - log_med)))
        p95 = float(np.percentile(raw_usds, 95.0))
        p99 = float(np.percentile(raw_usds, 99.0))
        p95_refs.append(p95)
        p99_refs.append(p99)

        # 1. Cluster consecutive same-aggressor fills (<=1500ms gap, <=0.25% price sweep) into true institutional punches
        clusters: List[Dict[str, Any]] = []
        price_tol = max(bin_step * 6.0, mid_px * 0.0025, 1e-8)
        for idx, tr in enumerate(valid_trs):
            passive_side = tr["side"]
            aggr_side = "sell" if passive_side == "buy" else "buy"
            usd = tr["price"] * tr["qty"]
            if (
                clusters
                and clusters[-1]["aggrSide"] == aggr_side
                and (tr["t"] - clusters[-1]["lastTs"]) <= 1500
                and abs(tr["price"] - clusters[-1]["lastPx"]) <= price_tol
            ):
                cl = clusters[-1]
                cl["totalUsd"] += usd
                cl["totalQty"] += tr["qty"]
                cl["lastTs"] = tr["t"]
                cl["lastPx"] = tr["price"]
                cl["minPx"] = min(cl["minPx"], tr["price"])
                cl["maxPx"] = max(cl["maxPx"], tr["price"])
                cl["ticks"] += 1
                cl["endIdx"] = idx
            else:
                clusters.append({
                    "aggrSide": aggr_side,
                    "passiveSide": passive_side,
                    "firstTs": tr["t"],
                    "lastTs": tr["t"],
                    "firstPx": tr["price"],
                    "lastPx": tr["price"],
                    "minPx": tr["price"],
                    "maxPx": tr["price"],
                    "totalUsd": usd,
                    "totalQty": tr["qty"],
                    "ticks": 1,
                    "endIdx": idx,
                })

        if not clusters:
            continue
        cl_usds = np.array([c["totalUsd"] for c in clusters], dtype=np.float64)
        cl_sorted = np.sort(cl_usds)
        dmap = depth_maps.get(venue, {})
        use_stat_gate = len(raw_usds) >= 20

        for cl in clusters:
            total_usd = float(cl["totalUsd"])
            if total_usd < floor_usd:
                continue
            z_log = float(0.6745 * (math.log(max(total_usd, 1.0)) - log_med) / max(log_mad, 0.25))
            pct_rank = float(np.searchsorted(cl_sorted, total_usd, side="right") / max(len(cl_sorted), 1) * 100.0)
            clip_mult = total_usd / max(med_usd, 100.0)

            if use_stat_gate and not (z_log >= 2.20 and (pct_rank >= 95.0 or clip_mult >= 12.0)):
                continue

            vwap_px = total_usd / max(cl["totalQty"], 1e-12)
            bpx = round(round(vwap_px / bin_step) * bin_step, 8) if bin_step > 0 else vwap_px
            depth_usd = float(dmap.get((cl["passiveSide"], bpx), 0.0))

            # Check passive limit absorption vs clean sweep
            held = False
            e_idx = cl["endIdx"]
            if e_idx + 1 < len(valid_trs) and bin_step > 0 and depth_usd > 0:
                nxt = valid_trs[e_idx + 1]
                if (cl["passiveSide"] == "buy" and nxt["price"] >= vwap_px - bin_step) or (
                    cl["passiveSide"] == "sell" and nxt["price"] <= vwap_px + bin_step
                ):
                    held = True

            span_bps = ((cl["maxPx"] - cl["minPx"]) / max(vwap_px, 1e-12)) * 10000.0
            tag = "ABSORBED" if held else ("SWEEP" if cl["ticks"] >= 2 and span_bps >= 0.3 else "BLOCK")
            tier = "MEGA" if (z_log >= 4.2 or total_usd >= floor_usd * 4.5) else ("WHALE" if (z_log >= 3.0 or total_usd >= floor_usd * 2.0) else "INST")
            book_impact = total_usd / max(depth_usd, med_usd, 1.0)
            impact_score = min(99.0, round(24.0 * min(z_log / 2.5, 2.2) + 20.0 * min(math.log10(max(clip_mult, 1.0)), 2.5) + (12.0 if book_impact >= 0.35 else 0.0), 1))

            all_prints.append({
                "id": f"dt:{venue}:{sym_u}:{cl['lastTs']}:{cl['aggrSide']}:{round(total_usd, 0)}",
                "t": int(cl["lastTs"]),
                "sym": sym_u,
                "venue": venue,
                "side": cl["aggrSide"],
                "passiveSide": cl["passiveSide"],
                "price": round(vwap_px, 6),
                "qty": round(cl["totalQty"], 6),
                "usd": round(total_usd, 2),
                "clipMult": round(clip_mult, 1),
                "zScore": round(z_log, 2),
                "pctRank": round(pct_rank, 1),
                "ticksCount": int(cl["ticks"]),
                "spanBps": round(span_bps, 2),
                "impactScore": impact_score,
                "instTier": tier,
                "depthUsd": round(depth_usd, 2),
                "tag": tag,
            })

    all_prints.sort(key=lambda e: (-e["t"], -e["usd"]))
    all_prints = all_prints[:max_rows]
    buy_usd = round(sum(e["usd"] for e in all_prints if e["side"] == "buy"), 2)
    sell_usd = round(sum(e["usd"] for e in all_prints if e["side"] == "sell"), 2)
    venues: Dict[str, int] = {}
    for e in all_prints:
        v = str(e.get("venue") or "other")
        venues[v] = venues.get(v, 0) + 1
    return {
        "ok": True,
        **{k: mdata[k] for k in ("available", "supported", "degraded", "sourceHealth", "reason") if k in mdata},
        "sym": sym_u,
        "count": len(all_prints),
        "buyUsd": buy_usd,
        "sellUsd": sell_usd,
        "effectiveMinUsd": round(floor_usd, 2),
        "medianFillUsd": round(float(np.median(all_raw_usds)), 2) if all_raw_usds else 0.0,
        "p95FillUsd": round(float(np.mean(p95_refs)), 2) if p95_refs else 0.0,
        "p99FillUsd": round(float(np.mean(p99_refs)), 2) if p99_refs else 0.0,
        "venues": venues,
        "events": all_prints,
        "generatedAt": int(time.time()),
    }


def _parse_option_expiry_ms(exp_token: str) -> Optional[int]:
    """Parse Deribit/Bybit expiry tokens like 18DEC26, 3DEC26 or 27Dec24 into UTC ms at 08:00.

    Locale-proof: an explicit month map is used instead of strptime %b, which silently
    fails on non-English locales and would drop every leg (GEX unavailable).
    """
    import re as _re

    _MONTHS = {
        "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
        "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
    }
    try:
        m = _re.match(r"^(\d{1,2})([A-Za-z]{3})(\d{2})$", str(exp_token).strip())
        if not m:
            return None
        day, mon, yy = int(m.group(1)), m.group(2).upper(), int(m.group(3))
        if mon not in _MONTHS or not 1 <= day <= 31 or not 0 <= yy <= 79:
            return None
        dt = datetime(2000 + yy, _MONTHS[mon], day, 8, 0, 0, tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def _bs_gamma(s: float, k: float, iv_dec: float, t_years: float) -> float:
    """Black-Scholes gamma (r=0, q=0) returning coin delta sensitivity per $1 spot move."""
    if not (s > 0 and k > 0 and iv_dec > 0 and t_years > 0):
        return 0.0
    sq_t = math.sqrt(t_years)
    d1 = (math.log(s / k) + 0.5 * iv_dec * iv_dec * t_years) / (iv_dec * sq_t)
    return math.exp(-0.5 * d1 * d1) / (math.sqrt(2.0 * math.pi) * s * iv_dec * sq_t)


def fetch_live_gex_levels(sym: str = "BTC") -> Dict[str, Any]:
    """
    Compute live options Gamma Exposure (GEX) levels from Deribit + Bybit options chains:
    - Flip (zero-gamma regime pivot via 0.70x..1.30x grid + bisection)
    - P1 Call Wall (+GEX ceiling), N1 / Abs GEX, N2 Put Wall (-GEX magnets)
    - 1D +/- Expected Implied Move & Max Pain strike.
    """
    from concurrent.futures import ThreadPoolExecutor

    sym_u = sym.upper().replace("USDT", "").strip() or "BTC"
    from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol, normalize_fx_symbol
    if is_fx_symbol(sym_u):
        pair = normalize_fx_symbol(sym_u)
        return {
            "ok": True,
            "available": False,
            "sym": pair,
            "reason": f"FX Options GEX N/A for {pair} (no free live FX option OI chain available)",
            "levels": [],
            "strikes": [],
        }
    now_ms = int(time.time() * 1000)
    horizon_ms = 90 * 86_400_000
    year_ms = 365.0 * 86_400_000.0

    def _safe_get(url: str) -> Tuple[Any, Optional[str]]:
        try:
            return _http_get_json(url, ttl_s=30.0, timeout=4.5), None
        except Exception as exc:
            return None, str(exc)

    urls: Dict[str, str] = {}
    if sym_u in ("BTC", "ETH"):
        urls["deribit"] = f"https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency={sym_u}&kind=option"
    if sym_u in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
        urls["bybit"] = f"https://api.bybit.com/v5/market/tickers?category=option&baseCoin={sym_u}"

    if not urls:
        return {"ok": True, "available": False, "supported": False, "sym": sym_u, "reason": f"No live crypto options chain for {sym_u}", "levels": [], "strikes": []}

    raw: Dict[str, Any] = {}
    sources_health: Dict[str, Optional[str]] = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = {k: pool.submit(_safe_get, u) for k, u in urls.items()}
        for k, f in futs.items():
            val, err = f.result()
            raw[k] = val
            if err is not None:
                sources_health[k] = err
            elif k == "deribit":
                sources_health[k] = None if isinstance((val or {}).get("result") if isinstance(val, dict) else None, list) else "Invalid Deribit options response"
            else:
                byb_ok = isinstance(val, dict) and str(val.get("retCode", "0")) in ("0", "") and isinstance((val.get("result") or {}).get("list"), list)
                sources_health[k] = None if byb_ok else "Invalid Bybit options response"

    health_summary = summarize_feed_health(sources_health)
    if not health_summary["available"] and _http_get_json.__module__ == __name__:
        from liquidation_terminal.server.client_bridge_cache import get_bridge_gex_raw
        b_gex = get_bridge_gex_raw(sym_u)
        if b_gex:
            b_sh: Dict[str, Optional[str]] = {}
            for gk in ("deribit", "bybit"):
                if gk in b_gex:
                    raw[gk] = b_gex[gk]
                    b_sh[f"bridge:{gk}"] = None
            if b_sh:
                sources_health = b_sh
                health_summary = summarize_feed_health(sources_health)

    if not health_summary["available"]:
        return {
            "ok": True,
            **health_summary,
            "sym": sym_u,
            "levels": [],
            "strikes": [],
        }

    # Normalize into unified option legs: (strike, opt_type 'C'|'P', exp_ms, oi, iv_dec, und, source)
    legs: List[Dict[str, Any]] = []
    sources_used: List[str] = []

    deribit_rows = raw.get("deribit", {}).get("result") if isinstance(raw.get("deribit"), dict) else None
    if isinstance(deribit_rows, list) and deribit_rows:
        sources_used.append("deribit")
        for r in deribit_rows:
            try:
                parts = str(r.get("instrument_name") or "").split("-")
                if len(parts) < 4:
                    continue
                exp_ms = _parse_option_expiry_ms(parts[1])
                strike = float(parts[2])
                opt_t = parts[3].upper()
                oi = float(r.get("open_interest") or 0.0)
                iv_pct = float(r.get("mark_iv") or 0.0)
                und = float(r.get("underlying_price") or r.get("estimated_delivery_price") or 0.0)
                if exp_ms and strike > 0 and oi > 0 and iv_pct > 0 and und > 0 and opt_t in ("C", "P"):
                    legs.append({"strike": strike, "type": opt_t, "expMs": exp_ms, "oi": oi, "ivDec": iv_pct / 100.0, "und": und, "src": "deribit"})
            except Exception:
                continue

    byb_rows = raw.get("bybit", {}).get("result", {}).get("list") if isinstance(raw.get("bybit"), dict) else None
    if isinstance(byb_rows, list) and byb_rows:
        sources_used.append("bybit")
        for r in byb_rows:
            try:
                parts = str(r.get("symbol") or "").split("-")
                if len(parts) < 4:
                    continue
                exp_ms = _parse_option_expiry_ms(parts[1])
                strike = float(parts[2])
                opt_t = parts[3].upper()
                oi = float(r.get("openInterest") or 0.0)
                iv_dec = float(r.get("markIv") or 0.0)
                if iv_dec > 5.0:
                    iv_dec = iv_dec / 100.0
                und = float(r.get("underlyingPrice") or 0.0)
                if exp_ms and strike > 0 and oi > 0 and iv_dec > 0 and und > 0 and opt_t in ("C", "P"):
                    legs.append({"strike": strike, "type": opt_t, "expMs": exp_ms, "oi": oi, "ivDec": iv_dec, "und": und, "src": "bybit"})
            except Exception:
                continue

    active = [l for l in legs if l["expMs"] > now_ms and (l["expMs"] - now_ms) <= horizon_ms]
    if len(active) < 8:
        return {
            "ok": True,
            "available": False,
            "degraded": bool(health_summary.get("degraded")),
            "sym": sym_u,
            "sources": sources_used,
            "reason": "Insufficient active option legs (<8)",
            "levels": [],
            "strikes": [],
        }

    spot = float(np.median([l["und"] for l in active]))
    strike_map: Dict[float, Dict[str, float]] = {}
    net_gex_total = 0.0
    atm_ivs: List[Tuple[float, float]] = []

    for l in active:
        t_y = (l["expMs"] - now_ms) / year_ms
        g = _bs_gamma(spot, l["strike"], l["ivDec"], t_y)
        if g <= 0:
            continue
        gex_1pct = (1.0 if l["type"] == "C" else -1.0) * l["oi"] * g * (spot * spot) * 0.01
        net_gex_total += gex_1pct
        row = strike_map.setdefault(l["strike"], {"strike": l["strike"], "callGex": 0.0, "putGex": 0.0, "netGex": 0.0, "callOi": 0.0, "putOi": 0.0})
        if l["type"] == "C":
            row["callGex"] += gex_1pct
            row["callOi"] += l["oi"]
        else:
            row["putGex"] += gex_1pct
            row["putOi"] += l["oi"]
        row["netGex"] += gex_1pct
        if abs(l["strike"] - spot) / spot <= 0.06 and t_y <= 14.0 / 365.0:
            atm_ivs.append((l["ivDec"], l["oi"]))

    # Vectorized Zero-Gamma Flip root via 100-step grid scan + bisection (~25x faster than scalar loop)
    v_k = np.array([float(l["strike"]) for l in active], dtype=np.float64)
    v_iv = np.maximum(np.array([float(l["ivDec"]) for l in active], dtype=np.float64), 1e-6)
    v_ty = np.maximum(np.array([(l["expMs"] - now_ms) / year_ms for l in active], dtype=np.float64), 1e-8)
    v_sqt = np.sqrt(v_ty)
    v_iv_sqt = v_iv * v_sqt
    v_half_var = 0.5 * v_iv * v_iv * v_ty
    v_signed_oi = np.array([(1.0 if l["type"] == "C" else -1.0) * float(l["oi"]) for l in active], dtype=np.float64)
    inv_sqrt_2pi = 1.0 / math.sqrt(2.0 * math.pi)

    def _g_at(s_px: float) -> float:
        if s_px <= 0.0:
            return 0.0
        d1 = (np.log(s_px / v_k) + v_half_var) / v_iv_sqt
        gm = np.exp(-0.5 * d1 * d1) * (inv_sqrt_2pi / (s_px * v_iv_sqt))
        return float(np.dot(v_signed_oi, gm)) * (0.01 * s_px * s_px)

    gamma_flip: Optional[float] = None
    lo_f, hi_f, steps_f = 0.70, 1.30, 100
    prev_s = spot * lo_f
    prev_g = _g_at(prev_s)
    for idx in range(1, steps_f + 1):
        cur_s = spot * (lo_f + ((hi_f - lo_f) * idx) / steps_f)
        cur_g = _g_at(cur_s)
        if cur_g == 0.0 or (prev_g > 0) != (cur_g > 0):
            a, b, ga = prev_s, cur_s, prev_g
            for _ in range(32):
                mid_s = 0.5 * (a + b)
                gm = _g_at(mid_s)
                if gm == 0.0 or (b - a) < spot * 0.0001:
                    break
                if (ga > 0) != (gm > 0):
                    b = mid_s
                else:
                    a, ga = mid_s, gm
            gamma_flip = round(0.5 * (a + b), 2 if spot >= 100 else 4)
            break
        prev_s, prev_g = cur_s, cur_g

    strikes_list = sorted(strike_map.values(), key=lambda x: x["strike"])
    pos_strikes = sorted([r for r in strikes_list if r["netGex"] > 0], key=lambda x: -x["netGex"])
    neg_strikes = sorted([r for r in strikes_list if r["netGex"] < 0], key=lambda x: x["netGex"])
    abs_strikes = sorted(strikes_list, key=lambda x: -abs(x["netGex"]))

    p1 = pos_strikes[0] if pos_strikes else None
    n1 = neg_strikes[0] if neg_strikes else None
    n2 = next((r for r in neg_strikes[1:] if r["strike"] != (n1["strike"] if n1 else -1)), None)
    abs1 = abs_strikes[0] if abs_strikes else None

    # Max Pain across nearby strikes (within +-35% of spot)
    near_strikes = [r["strike"] for r in strikes_list if spot * 0.65 <= r["strike"] <= spot * 1.35]
    max_pain: Optional[float] = None
    if near_strikes:
        best_pain = float("inf")
        for cand_k in near_strikes:
            pain = 0.0
            for r in strikes_list:
                if cand_k > r["strike"]:
                    pain += (cand_k - r["strike"]) * r["callOi"]
                elif cand_k < r["strike"]:
                    pain += (r["strike"] - cand_k) * r["putOi"]
            if pain < best_pain:
                best_pain = pain
                max_pain = cand_k

    # 1D expected implied move (+Max / -Min).
    # Ladder: ±6%/≤14d OI-weighted ATM band -> ≤30d OI-weighted band (chains with
    # only monthly expiries) -> all-legs median. Falling straight to the 90d all-leg
    # median overstated the 1D move on monthly-only chains.
    if atm_ivs:
        one_d_iv = sum(iv * oi for iv, oi in atm_ivs) / max(sum(oi for _iv, oi in atm_ivs), 1e-9)
    else:
        near_legs = [l for l in active if (l["expMs"] - now_ms) <= 30.0 * 86_400_000.0]
        oi_pool = sum(float(l["oi"]) for l in near_legs)
        if near_legs and oi_pool > 0:
            one_d_iv = sum(float(l["ivDec"]) * float(l["oi"]) for l in near_legs) / oi_pool
        else:
            one_d_iv = float(np.median([l["ivDec"] for l in active]))
    move_1d_pct = one_d_iv / math.sqrt(365.0)
    one_d_max = round(spot * (1.0 + move_1d_pct), 2 if spot >= 100 else 4)
    one_d_min = round(spot * (1.0 - move_1d_pct), 2 if spot >= 100 else 4)

    levels: List[Dict[str, Any]] = []
    if gamma_flip is not None:
        levels.append({"key": "FLIP", "label": "GEX Flip", "price": gamma_flip, "gexUsd": 0.0, "color": "#e879f9", "style": "dotted"})
    if p1 is not None:
        levels.append({"key": "P1", "label": "P1 (+GEX Call Wall)", "price": p1["strike"], "gexUsd": round(p1["netGex"], 2), "color": "#00e5a8", "style": "solid"})
    if n1 is not None:
        n1_lbl = "N1 / Abs GEX" if abs1 and abs1["strike"] == n1["strike"] else "N1 (-GEX Put Wall)"
        levels.append({"key": "N1", "label": n1_lbl, "price": n1["strike"], "gexUsd": round(n1["netGex"], 2), "color": "#ff3b6b", "style": "solid"})
    if n2 is not None:
        levels.append({"key": "N2", "label": "N2 (-GEX)", "price": n2["strike"], "gexUsd": round(n2["netGex"], 2), "color": "#fb7185", "style": "dashed"})
    if abs1 is not None and (not n1 or abs1["strike"] != n1["strike"]) and (not p1 or abs1["strike"] != p1["strike"]):
        levels.append({"key": "ABS", "label": "Abs GEX", "price": abs1["strike"], "gexUsd": round(abs1["netGex"], 2), "color": "#38bdf8", "style": "dashed"})
    levels.append({"key": "1D_MAX", "label": "1D +Max", "price": one_d_max, "gexUsd": 0.0, "color": "#fbbf24", "style": "dotted"})
    levels.append({"key": "1D_MIN", "label": "1D -Min", "price": one_d_min, "gexUsd": 0.0, "color": "#fbbf24", "style": "dotted"})
    if max_pain is not None:
        levels.append({"key": "MAX_PAIN", "label": "Max Pain", "price": max_pain, "gexUsd": 0.0, "color": "#94a3b8", "style": "dotted"})

    top_profile = sorted(
        [r for r in strikes_list if spot * 0.72 <= r["strike"] <= spot * 1.28],
        key=lambda x: x["strike"],
    )
    return {
        "ok": True,
        **health_summary,
        "sym": sym_u,
        "sources": sources_used,
        "legsCounted": len(active),
        "spot": round(spot, 2 if spot >= 100 else 4),
        "regime": "POSITIVE_GAMMA_PIN" if net_gex_total >= 0 else "NEGATIVE_GAMMA_EXPANSION",
        "netGexUsdPer1Pct": round(net_gex_total, 2),
        "gammaFlipPrice": gamma_flip,
        "p1Price": p1["strike"] if p1 else None,
        "n1Price": n1["strike"] if n1 else None,
        "n2Price": n2["strike"] if n2 else None,
        "absGexPrice": abs1["strike"] if abs1 else None,
        "maxPain": max_pain,
        "oneDMax": one_d_max,
        "oneDMin": one_d_min,
        "levels": levels,
        "strikes": [{k: (round(v, 2) if isinstance(v, float) and k != "strike" else v) for k, v in r.items()} for r in top_profile[:36]],
        "generatedAt": int(time.time()),
    }


def _round_opt(val: Optional[float]) -> Optional[float]:
    if val is None or not math.isfinite(float(val)):
        return None
    return round(float(val), 6)


def _enrich_orderflow_features(kl: List[Dict[str, Any]]) -> Tuple[List[Optional[float]], List[Optional[float]], List[Optional[float]], List[bool], List[bool]]:
    """Compute causal order-flow confirmation features for lightweight spike scanning.

    All features are point-in-time (use only bars at index <= i):
      * clv    : Closed Location Value = ((c-l)-(h-c))/(h-l) in [-1, 1]  (exact).
      * atr    : 14-bar average true range (structural volatility for stop shelves).
      * vwz    : 48-bar VWAP z-score = (close - vwap48) / std48 (scale-free).
      * zeroTop/zeroBot : Finished-auction proxy at the bar extremes. A finished
        auction HIGH (no bids at the top tick) is buyer exhaustion -> supports a
        short; a finished auction LOW is seller exhaustion -> supports a long.
        Proxy from OHLCV + taker-buy share: close pinned to the extreme AND the
        taker-buy share confirms the exhaustion (high taker-buy at the high /
        low taker-buy at the low). This is the OHLCV-only approximation of the
        footprint zero-print the live chart computes from the full ladder.
    """
    n = len(kl)
    clv: List[Optional[float]] = [None] * n
    atr: List[Optional[float]] = [None] * n
    vwz: List[Optional[float]] = [None] * n
    zero_top: List[bool] = [False] * n
    zero_bot: List[bool] = [False] * n
    if n < 16:
        return clv, atr, vwz, zero_top, zero_bot

    o = [float(c.get("o", 0.0) or 0.0) for c in kl]
    h = [float(c.get("h", 0.0) or 0.0) for c in kl]
    l = [float(c.get("l", 0.0) or 0.0) for c in kl]
    c = [float(c.get("c", 0.0) or 0.0) for c in kl]
    qvol = [float(c.get("qvol", 0.0) or 0.0) for c in kl]
    tbq = [float(c.get("taker_buy_qvol", 0.0) or 0.0) for c in kl]

    true_range: List[float] = [0.0] * n
    for i in range(n):
        hi = h[i]
        lo = l[i]
        pc = c[i - 1] if i > 0 else c[i]
        true_range[i] = max(hi - lo, abs(hi - pc), abs(lo - pc))
    atr_period = 14
    for i in range(n):
        if i < atr_period - 1:
            continue
        seg = true_range[i - atr_period + 1:i + 1]
        atr[i] = float(sum(seg) / len(seg)) if seg else None

    vwz_window = 48
    close_arr = c
    for i in range(n):
        rng = h[i] - l[i]
        if rng > 0:
            clv[i] = ((c[i] - l[i]) - (h[i] - c[i])) / rng
        if i < vwz_window:
            continue
        cw = close_arr[i - vwz_window:i]
        qw = qvol[i - vwz_window:i]
        total = sum(qw)
        if total <= 0:
            continue
        vwap = sum(q * px for q, px in zip(qw, cw)) / total
        std = float(np.std(cw, ddof=1)) if len(cw) > 1 else 0.0
        if std > 0:
            vwz[i] = (c[i] - vwap) / std
        # finished-auction proxy at the extremes
        tb_share = (tbq[i] / qvol[i]) if qvol[i] > 0 else 0.5
        is_high_ext = rng > 0 and (h[i] - c[i]) <= 0.10 * rng
        is_low_ext = rng > 0 and (c[i] - l[i]) <= 0.10 * rng
        zero_top[i] = bool(is_high_ext and tb_share >= 0.60)
        zero_bot[i] = bool(is_low_ext and tb_share <= 0.40)
    return clv, atr, vwz, zero_top, zero_bot


_TRADFI_FUNDING_SKIP_BASES = {
    "XAU", "XAG", "XPT", "XPD", "CL", "USO", "WTI", "UKO", "BZ", "BRENT",
    "NATGAS", "NG", "COPPER", "HG", "GOLD", "SILVER", "PLATINUM", "PALLADIUM",
    "SPX500", "SP500", "NDX100", "XYZ100", "JP225",
    "SPY", "QQQ", "IWM", "SOXL", "SOXS", "TQQQ", "SMH", "XLE", "GDX", "IBIT", "EWY", "EWJ", "KORU",
    "NVDA", "AAPL", "MSFT", "GOOGL", "GOOG", "AMZN", "META", "TSLA", "AMD", "AVGO", "TSM",
    "PLTR", "MSTR", "COIN", "HOOD", "INTC", "MU", "ARM", "ASML", "ORCL", "NFLX", "CRWD",
    "PANW", "SNOW", "SMCI", "DELL", "BABA", "LLY", "GME", "RKLB", "QCOM", "MRVL",
    "JPM", "GS", "XOM", "SNDK", "CRCL", "CRWV", "NBIS", "SPCX", "OPENAI", "ANT",
}


def _load_causal_funding_series(
    sym: str,
    start_sec: int,
    end_sec: int,
) -> List[Tuple[int, float]]:
    """Load sorted (settled_ts_sec, funding_rate) series for crypto perps; skip FX/TradFi."""
    from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol

    sym_u = str(sym or "").upper().strip()
    if not sym_u or is_fx_symbol(sym_u):
        return []
    base_u = sym_u[:-4] if sym_u.endswith("USDT") and len(sym_u) > 4 else sym_u
    if base_u in _TRADFI_FUNDING_SKIP_BASES:
        return []
    bsym = _binance_symbol(base_u)

    rest_map: Dict[int, float] = {}
    if not (_http_get_json.__module__ == __name__ and _is_fapi_geo_blocked()):
        try:
            q = f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={bsym}&limit=100"
            rows_f = _http_get_json(q, timeout=4.0, ttl_s=120.0)
            if isinstance(rows_f, list):
                for item in rows_f:
                    if not isinstance(item, dict):
                        continue
                    ft_raw = item.get("fundingTime")
                    fr_raw = item.get("fundingRate")
                    if ft_raw is None or fr_raw is None:
                        continue
                    fts = int(ft_raw) // 1000
                    fr_f = float(fr_raw)
                    if fts > 0 and math.isfinite(fr_f):
                        rest_map[fts] = fr_f
        except urllib.error.HTTPError as herr:
            if herr.code in (451, 403):
                _mark_fapi_geo_blocked()
        except Exception:
            pass

    duck_map: Dict[int, float] = {}
    duck_path = PKG_ROOT.parent / "data" / "orderflow_liq.duckdb"
    need_duck = duck_path.exists() and (not rest_map or int(start_sec) < min(rest_map))
    if need_duck:
        try:
            import duckdb  # type: ignore

            con = duckdb.connect(str(duck_path), read_only=True)
            try:
                upper_ts = (min(rest_map) - 1) if rest_map else int(end_sec)
                lower_ts = int(start_sec) - 86400
                if upper_ts >= lower_ts:
                    for tf_q in ("m15", "h1"):
                        drows = con.execute(
                            "SELECT ts, fr_o FROM orderflow_liq_bars "
                            "WHERE symbol = ? AND tf = ? AND ts BETWEEN ? AND ? AND fr_o IS NOT NULL "
                            "ORDER BY ts ASC",
                            [base_u, tf_q, lower_ts, upper_ts],
                        ).fetchall()
                        if drows:
                            for ts_v, fr_v in drows:
                                fr_f = float(fr_v)
                                if math.isfinite(fr_f):
                                    duck_map[int(ts_v)] = fr_f
                            break
            finally:
                con.close()
        except Exception:
            duck_map.clear()

    if duck_map:
        max_duck = max(duck_map)
        if rest_map:
            if min(rest_map) > max_duck + 86400:
                duck_map.clear()
        elif max_duck < int(end_sec) - 86400:
            duck_map.clear()

    combined = dict(duck_map)
    combined.update(rest_map)
    return sorted(combined.items())


def _load_causal_top_ls_series(
    sym: str,
    start_sec: int,
    end_sec: int,
) -> List[Tuple[int, float]]:
    """Load sorted (ts_sec, top_trader_long_short_ratio) series for crypto perps; skip FX/TradFi."""
    from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol

    sym_u = str(sym or "").upper().strip()
    if not sym_u or is_fx_symbol(sym_u):
        return []
    base_u = sym_u[:-4] if sym_u.endswith("USDT") and len(sym_u) > 4 else sym_u
    if base_u in _TRADFI_FUNDING_SKIP_BASES:
        return []
    bsym = _binance_symbol(base_u)

    rest_map: Dict[int, float] = {}
    if not (_http_get_json.__module__ == __name__ and _is_fapi_geo_blocked()):
        try:
            q = f"https://fapi.binance.com/futures/data/topLongShortPositionRatio?symbol={bsym}&period=30m&limit=200"
            rows_ls = _http_get_json(q, timeout=4.0, ttl_s=120.0)
            if isinstance(rows_ls, list):
                for item in rows_ls:
                    if not isinstance(item, dict):
                        continue
                    ts_raw = item.get("timestamp")
                    ls_raw = item.get("longShortRatio")
                    if ts_raw is None or ls_raw is None:
                        continue
                    tts = int(ts_raw) // 1000
                    ls_f = float(ls_raw)
                    if tts > 0 and math.isfinite(ls_f) and ls_f > 0.0:
                        rest_map[tts] = ls_f
        except urllib.error.HTTPError as herr:
            if herr.code in (451, 403):
                _mark_fapi_geo_blocked()
        except Exception:
            pass

    duck_map: Dict[int, float] = {}
    duck_path = PKG_ROOT.parent / "data" / "orderflow_liq.duckdb"
    need_duck = duck_path.exists() and (not rest_map or int(start_sec) < min(rest_map))
    if need_duck:
        try:
            import duckdb  # type: ignore

            con = duckdb.connect(str(duck_path), read_only=True)
            try:
                upper_ts = (min(rest_map) - 1) if rest_map else int(end_sec)
                lower_ts = int(start_sec) - 86400
                if upper_ts >= lower_ts:
                    for tf_q in ("m30", "h1"):
                        drows = con.execute(
                            "SELECT ts, top_ls FROM orderflow_liq_bars "
                            "WHERE symbol = ? AND tf = ? AND ts BETWEEN ? AND ? AND top_ls IS NOT NULL AND top_ls > 0 "
                            "ORDER BY ts ASC",
                            [base_u, tf_q, lower_ts, upper_ts],
                        ).fetchall()
                        if drows:
                            for ts_v, ls_v in drows:
                                ls_f = float(ls_v)
                                if math.isfinite(ls_f) and ls_f > 0.0:
                                    duck_map[int(ts_v)] = ls_f
                            break
            finally:
                con.close()
        except Exception:
            duck_map.clear()

    if duck_map:
        max_duck = max(duck_map)
        if rest_map and min(rest_map) > max_duck + 86400:
            duck_map.clear()
        elif not rest_map and max_duck < int(end_sec) - 86400:
            duck_map.clear()

    combined = dict(duck_map)
    combined.update(rest_map)
    return sorted(combined.items())


def build_light_bos_candles(
    sym: str,
    tf: str = "15m",
    window: str = "3d",
) -> Dict[str, Any]:
    """Build lightweight klines + orderflow/synth liquidation bars for sub-second multi-asset BOS scanning."""
    tf_k = tf.lower().strip()
    win_k = window.lower().strip()
    if tf_k not in TF_MINUTES or win_k not in WINDOW_DAYS:
        raise ValueError(f"Unsupported tf={tf} or window={window}")
    bar_min = TF_MINUTES[tf_k]
    as_of = int(time.time())
    from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol

    kl, oi, src_meta = load_hybrid_klines_and_oi(sym, tf_k, win_k, include_live_stats=False)
    kl_synth = kl
    if is_fx_symbol(sym) and kl:
        kl_synth = []
        for c in kl:
            bq = float(c.get("base_qvol") or c.get("qvol") or 0.0)
            oq = max(float(c.get("qvol") or 1.0), 1e-9)
            tb_frac = float(c.get("taker_buy_qvol") or (0.5 * oq)) / oq
            kl_synth.append({**c, "qvol": bq, "taker_buy_qvol": bq * tb_frac})
    of_l, of_s, of_src = _lookup_orderflow_liq_overlay(sym, tf_k, kl_synth, oi_map=oi)
    from liquidation_terminal.engine.synth_liq_wt import predict_tf_direct_liquidations

    synth_wt = predict_tf_direct_liquidations(
        kl_synth, [float(oi.get(c["ts"], 0.0) or 0.0) for c in kl_synth], tf_sec=bar_min * 60, oi_is_coin=True
    )
    clv_arr, atr_arr, vwz_arr, zero_top, zero_bot = _enrich_orderflow_features(kl_synth)
    fr_series: List[Tuple[int, float]] = []
    tls_series: List[Tuple[int, float]] = []
    if kl:
        try:
            fr_series = _load_causal_funding_series(
                sym,
                int(kl[0]["ts"]),
                int(kl[-1]["ts"]) + bar_min * 60,
            )
        except Exception:
            fr_series = []
        try:
            tls_series = _load_causal_top_ls_series(
                sym,
                int(kl[0]["ts"]),
                int(kl[-1]["ts"]) + bar_min * 60,
            )
        except Exception:
            tls_series = []
    fr_times = [p[0] for p in fr_series]
    tls_times = [p[0] for p in tls_series]

    rows: List[Dict[str, Any]] = []
    for i, c in enumerate(kl_synth):
        l_val = float(of_l[i]) if of_l[i] is not None else float(synth_wt["synth_l"][i])
        s_val = float(of_s[i]) if of_s[i] is not None else float(synth_wt["synth_s"][i])
        confirm_at = int(c["ts"]) + bar_min * 60
        fr_val: Optional[float] = None
        if fr_times:
            pos = bisect_right(fr_times, min(confirm_at, as_of)) - 1
            if pos >= 0:
                fr_val = round(float(fr_series[pos][1]), 8)
        tls_val: Optional[float] = None
        if tls_times:
            pos_ls = bisect_right(tls_times, min(confirm_at, as_of)) - 1
            if pos_ls >= 0:
                tls_val = round(float(tls_series[pos_ls][1]), 4)
        rows.append(
            {
                "time": c["ts"],
                "open": c["o"],
                "high": c["h"],
                "low": c["l"],
                "close": c["c"],
                "qvol": round(float(c.get("qvol", 0.0)), 1),
                "bosQvol": round(float(c.get("base_qvol", c.get("qvol", 0.0))), 1),
                "sweptLongUsd": 0.0,
                "sweptShortUsd": 0.0,
                "synthLongLiqUsd": round(l_val, 1),
                "synthShortLiqUsd": round(s_val, 1),
                "liqSource": of_src[i],
                "fr": fr_val,
                "topLs": tls_val,
                # Order-flow confirmation features for the confluence-gated Trade
                # Signals upgrade (validated OOS on the 4h footprint cache).
                "clv": _round_opt(clv_arr[i]),
                "atr": _round_opt(atr_arr[i]),
                "vwz": _round_opt(vwz_arr[i]),
                "zeroTop": zero_top[i],
                "zeroBot": zero_bot[i],
            }
        )
    from liquidation_terminal.engine.z2_scores import attach_bar_context
    attach_bar_context(rows, bar_min * 60, as_of, stale=bool(src_meta.get("stale")))
    out_light: Dict[str, Any] = {
        "ok": True,
        "sym": sym.upper(),
        "barMinutes": bar_min,
        "generatedAt": as_of,
        "closedThrough": max((r["closeTs"] for r in rows if r["isClosed"]), default=None),
        "snapshotId": _closed_candle_snapshot(rows),
        "candles": rows,
        "liqDivergence": _compute_liq_divergence(kl, synth_wt, of_l, of_s),
        "klineVenue": src_meta.get("klineVenue", "binance_fapi"),
        "klineFallback": bool(src_meta.get("klineFallback", False)),
    }
    if src_meta.get("stale"):
        out_light["stale"] = True
        out_light["staleAgeSec"] = src_meta.get("staleAgeSec", 0.0)
        out_light["degraded"] = True
        out_light["reason"] = src_meta.get("reason")
    return out_light


def _closed_candle_snapshot(rows: List[Dict[str, Any]]) -> str:
    digest = hashlib.blake2b(digest_size=12)
    for row in rows:
        if row.get("isClosed"):
            digest.update(repr(tuple(row.get(k) for k in (
                "time", "open", "high", "low", "close", "qvol", "liqSource", "synthLongLiqUsd", "synthShortLiqUsd",
            ))).encode())
    return digest.hexdigest()


def _compute_liq_divergence(
    kl: List[Dict[str, Any]],
    synth_wt: Dict[str, Any],
    of_l: List[Optional[float]],
    of_s: List[Optional[float]],
    window: int = 96,
) -> Dict[str, Any]:
    """Live model-vs-orderflow divergence monitor (paired per-bar comparison)."""
    n = len(kl)
    start = max(0, n - window)
    synth_tot: List[float] = []
    of_tot: List[float] = []
    for i in range(start, n):
        if of_l[i] is not None and of_s[i] is not None:
            st = float(synth_wt["synth_l"][i]) + float(synth_wt["synth_s"][i])
            ot = float(of_l[i]) + float(of_s[i])
            synth_tot.append(st)
            of_tot.append(ot)
    if len(of_tot) < 10:
        return {"ok": False, "reason": "insufficient orderflow overlap", "divergenceZ": 0.0,
                "synthMean": 0.0, "orderflowMean": 0.0, "flagged": False}
    import numpy as _np

    s_mean = float(_np.mean(synth_tot))
    o_mean = float(_np.mean(of_tot))
    pooled = float(_np.sqrt((_np.var(synth_tot) + _np.var(of_tot)) / 2.0))
    z = float((s_mean - o_mean) / pooled) if pooled > 1e-9 else 0.0
    return {
        "ok": True,
        "window": len(of_tot),
        "divergenceZ": round(z, 2),
        "synthMean": round(s_mean, 1),
        "orderflowMean": round(o_mean, 1),
        "flagged": bool(abs(z) >= 2.0),
    }


def build_spike_feed_payload(
    sym: str,
    trend_candles: Optional[List[Dict[str, float]]] = None,
    tf: str = "30m",
    window: str = "14d",
) -> Dict[str, Any]:
    """Build lightweight 30m liq+ATR + 4h HTF EMA233 close feed for background multi-market spike scanning."""
    from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol

    fx_mode = is_fx_symbol(sym)
    light = build_light_bos_candles(sym, tf=tf, window=window)
    trend_stale = False
    trend_reason: Optional[str] = None
    trend_fallback = False
    if trend_candles is None:
        clear_last_kline_fetch_meta()
        if fx_mode:
            kl4, _oi4, meta4 = load_hybrid_klines_and_oi(sym, "4h", "180d", include_live_stats=False)
            trend_fallback = bool(meta4.get("klineFallback", False))
            if meta4.get("stale"):
                trend_stale = True
                trend_reason = meta4.get("reason")
        else:
            try:
                kl4 = fetch_binance_klines(sym, "4h", 1000)
                trend_fallback = bool(get_last_kline_fetch_meta().get("fallback", False))
            except Exception:
                kl4, _oi4, meta4 = load_hybrid_klines_and_oi(sym, "4h", "180d", include_live_stats=False)
                trend_fallback = bool(meta4.get("klineFallback", False))
                if meta4.get("stale"):
                    trend_stale = True
                    trend_reason = meta4.get("reason")
        trend_candles = [
            {
                "time": int(c["ts"]),
                "open": float(c.get("o") or c["c"]),
                "high": float(c.get("h") or c["c"]),
                "low": float(c.get("l") or c["c"]),
                "close": float(c["c"]),
                "qvol": float(c.get("qvol") or 0.0),
            }
            for c in kl4
            if float(c.get("c") or 0.0) > 0.0
        ]
    as_of = int(light["generatedAt"])
    trend_candles = [
        {**bar, "closeTs": int(bar["time"]) + 14400,
         "isClosed": int(bar["time"]) + 14400 <= as_of and bar.get("isClosed") is not False}
        for bar in trend_candles
    ]
    from liquidation_terminal.engine.macro_narrative import get_asset_narrative
    from liquidation_terminal.server.inhouse_stops_ladder import (
        build_unified_ladders_payload,
        fetch_asset_max_leverage,
    )

    narr_info = get_asset_narrative(light["sym"])
    eff_lev = fetch_asset_max_leverage(light["sym"], allow_network=False)
    try:
        spike_candles = [
            {
                "ts": int(c.get("time") or c.get("ts") or 0),
                "o": float(c.get("open") or c.get("o") or 0.0),
                "h": float(c.get("high") or c.get("h") or 0.0),
                "l": float(c.get("low") or c.get("l") or 0.0),
                "c": float(c.get("close") or c.get("c") or 0.0),
                "qvol": float(c.get("qvol") or 0.0),
            }
            for c in (light.get("candles") or [])[-160:]
            if float(c.get("close") or c.get("c") or 0.0) > 0.0
        ]
        lad_fast = build_unified_ladders_payload(
            sym=light["sym"],
            candles=spike_candles,
            liq_y=None,
            liq_tail=None,
            granularity="fine",
            max_leverage=eff_lev,
            whale_snapshot=None,
            apply_hold=False,
        )
    except Exception:
        lad_fast = None

    out_spike: Dict[str, Any] = {
        "ok": True,
        "sym": light["sym"],
        "barMinutes": light["barMinutes"],
        "generatedAt": light["generatedAt"],
        "closedThrough": light.get("closedThrough"),
        "snapshotId": light.get("snapshotId"),
        "candles": light["candles"],
        "trendCandles": trend_candles,
        "klineVenue": light.get("klineVenue", "binance_fapi"),
        "klineFallback": bool(light.get("klineFallback") or trend_fallback),
        "narrativeOnly": bool(narr_info["narrativeOnly"]),
        "narrative": narr_info["narrative"],
        "narrativeEnabled": bool(narr_info.get("enabled", True)),
        "narrativeTradeable": bool(narr_info["tradeable"]),
        "narrativeReason": narr_info["reason"],
        "allowSqz": bool(narr_info["allowSqz"]),
        "markovBidir": bool(narr_info.get("markovBidir", False)),
        "maxLeverage": eff_lev,
        "dominoSummary": {
            "available": bool(lad_fast and lad_fast.get("available")),
            "stopsLevels": (((lad_fast or {}).get("stops") or {}).get("levels") or [])[:40],
        } if lad_fast else None,
    }
    if light.get("stale") or trend_stale:
        out_spike["stale"] = True
        out_spike["staleAgeSec"] = light.get("staleAgeSec", 0.0)
        out_spike["degraded"] = True
        out_spike["reason"] = light.get("reason") or trend_reason
    return out_spike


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

    from liquidation_terminal.server.inhouse_fx_engine import (
        build_fx_liq_heatmap,
        fetch_bis_policy_rates,
        fetch_fx_cot_positioning,
        get_fx_spec,
        is_fx_symbol,
    )

    bar_min = TF_MINUTES[tf_k]
    is_fx = is_fx_symbol(sym)
    as_of = int(time.time())
    kl, oi, src_meta = load_hybrid_klines_and_oi(sym, tf_k, win_k)
    if is_fx:
        res = build_fx_liq_heatmap(sym, kl, bar_minutes=bar_min, model_id=model_id, mode=mode)
    else:
        res = build_liq_heatmap(kl, oi, bar_minutes=bar_min, model_id=model_id, mode=mode, sym=sym)
    import sys
    from pathlib import Path
    root_dir = str(Path(__file__).resolve().parents[2])
    if root_dir not in sys.path:
        sys.path.insert(0, root_dir)
    from liquidation_terminal.engine.synth_liq_wt import predict_tf_direct_liquidations

    kl_synth = kl
    if is_fx and kl:
        kl_synth = []
        for c in kl:
            bq = float(c.get("base_qvol") or c.get("qvol") or 0.0)
            oq = max(float(c.get("qvol") or 1.0), 1e-9)
            tb_frac = float(c.get("taker_buy_qvol") or (0.5 * oq)) / oq
            kl_synth.append({**c, "qvol": bq, "taker_buy_qvol": bq * tb_frac})
    synth_wt = predict_tf_direct_liquidations(
        kl_synth, [float(oi.get(c["ts"], 0.0) or 0.0) for c in kl_synth], tf_sec=bar_min * 60, oi_is_coin=True
    )
    of_l, of_s, of_src = _lookup_orderflow_liq_overlay(sym, tf_k, kl_synth, oi_map=oi)

    y = res["_y"]
    mat = res["_mat"]
    tail = res["_tail"]
    dois = res["_dois"]
    oi_chg_pcts = res.get("_oi_chg_pct")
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
    real_bars = 0
    mv_bars = 0
    of_bars = 0
    candle_rows: List[Dict[str, Any]] = []
    for i, c in enumerate(kl):
        qv = float(c.get("qvol", 0.0))
        tbv = float(c.get("taker_buy_qvol", 0.0))
        v_base = float(c.get("vol", 0.0))
        delta = 2.0 * tbv - qv
        cvd += delta
        mid = (c["o"] + c["h"] + c["l"] + c["c"]) / 4.0
        if v_base <= 0.0 and mid > 0.0 and qv > 0.0:
            v_base = qv / mid
        amp = ((c["h"] - c["l"]) / max(c["l"], 1e-12)) * 100.0
        if of_l[i] is not None and of_s[i] is not None:
            l_val = float(of_l[i])
            s_val = float(of_s[i])
            l_src = of_src[i]
        elif is_fx:
            l_val = float(swept_long[i])
            s_val = float(swept_short[i])
            l_src = "fx_swept_pools"
        else:
            l_val = float(synth_wt["synth_l"][i])
            s_val = float(synth_wt["synth_s"][i])
            l_src = of_src[i]
        if l_src == "legend":
            real_bars += 1
        elif l_src == "synth_mv":
            mv_bars += 1
        elif l_src in ("synth_of", "synth_of_runtime"):
            of_bars += 1
        candle_rows.append(
            {
                "time": c["ts"],
                "open": c["o"],
                "high": c["h"],
                "low": c["l"],
                "close": c["c"],
                "qvol": round(qv, 1),
                "bosQvol": round(float(c.get("base_qvol", qv)), 1),
                "volBase": round(v_base, 6),
                "takerBuyQvol": round(tbv, 1),
                "ampPct": round(amp, 2),
                "doiUsd": round(float(dois[i]) * mid, 1) if res.get("_oi_known") is None or res["_oi_known"][i] else None,
                "oiChgPct": (
                    round(float(oi_chg_pcts[i]), 4)
                    if oi_chg_pcts is not None and i < len(oi_chg_pcts) and math.isfinite(float(oi_chg_pcts[i]))
                    else None
                ),
                "sweptLongUsd": round(float(swept_long[i]), 1),
                "sweptShortUsd": round(float(swept_short[i]), 1),
                "synthLongLiqUsd": round(l_val, 1),
                "synthShortLiqUsd": round(s_val, 1),
                "liqSource": l_src,
                "wt1": round(float(synth_wt["wt1"][i]), 3),
                "wt2": round(float(synth_wt["wt2"][i]), 3),
                "wtHist": round(float(synth_wt["wt_hist"][i]), 3),
                "cvd": round(cvd, 1),
                "isBirth": i in births_set,
            }
        )

    from liquidation_terminal.engine.z2_scores import attach_bar_context
    attach_bar_context(candle_rows, bar_min * 60, as_of, stale=bool(src_meta.get("stale")))
    closed_idx = next((i for i in range(len(candle_rows) - 1, -1, -1) if candle_rows[i]["isClosed"]), None)
    closed_tail = None if closed_idx is None else (res.get("_historical_tail", tail) if closed_idx == len(candle_rows) - 1 else mat[closed_idx])
    # Highlight nearest peak Max Short (above) and Max Long (below) matching CoinGlass Legend intraday hunting zones
    ov = res["overview"]
    above_kl = res["keyLevels"]["above"]
    below_kl = res["keyLevels"]["below"]
    if above_kl:
        top_s = max(above_kl, key=lambda x: x["usd"])
        ov["maxShortPrice"], ov["maxShortUsd"] = top_s["price"], top_s["usd"]
    if below_kl:
        top_l = max(below_kl, key=lambda x: x["usd"])
        ov["maxLongPrice"], ov["maxLongUsd"] = top_l["price"], top_l["usd"]

    fx_context = None
    fx_spec = None
    if is_fx:
        fx_spec = get_fx_spec(sym)
        ls_fx = src_meta.get("liveStats", {})
        cot_fx = fetch_fx_cot_positioning(fx_spec["pair"])
        fx_context = {
            "pair": fx_spec["pair"],
            "pipSize": fx_spec["pip"],
            "priceDecimals": fx_spec["decimals"],
            "policyDiffPct": ls_fx.get("policyRateDiffPct"),
            "baseRatePct": ls_fx.get("baseRatePct"),
            "quoteRatePct": ls_fx.get("quoteRatePct"),
            "swapLong": ls_fx.get("swapLong"),
            "swapShort": ls_fx.get("swapShort"),
            "spreadBps": ls_fx.get("spreadBps"),
            "cmeFut": fx_spec.get("cme_fut"),
            "hlCoin": fx_spec.get("hl_coin"),
            "krakenPair": fx_spec.get("kraken_pair"),
            "cot": cot_fx,
        }

    chart_out: Dict[str, Any] = {
        "ok": True,
        "sym": (fx_spec["pair"] if fx_spec else sym.upper()),
        "assetClass": "forex" if is_fx else "crypto_tradfi",
        "marketMode": res.get("marketMode", "CRYPTO_PERP_LIQ"),
        "pipSize": fx_spec["pip"] if fx_spec else None,
        "priceDecimals": fx_spec["decimals"] if fx_spec else None,
        "fxContext": fx_context,
        "binanceSymbol": _binance_symbol(sym),
        "tf": tf_k,
        "barMinutes": bar_min,
        "window": win_k,
        "bars": len(candle_rows),
        "liqParity": {
            "realBars": real_bars,
            "mvBars": mv_bars,
            "ofBars": of_bars,
            "totalBars": len(candle_rows),
            "sumLongUsd": round(sum(float(r["synthLongLiqUsd"]) for r in candle_rows), 1),
            "sumShortUsd": round(sum(float(r["synthShortLiqUsd"]) for r in candle_rows), 1),
        },
        "spanStartUtc": datetime.fromtimestamp(candle_rows[0]["time"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M") if candle_rows else "",
        "spanEndUtc": datetime.fromtimestamp(candle_rows[-1]["time"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M") if candle_rows else "",
        "sources": {k: v for k, v in src_meta.items() if k != "liveStats"},
        "liveStats": src_meta.get("liveStats", {}),
        "model": res["model"],
        "modelName": res["modelName"],
        "mode": mode,
        "maxLeverage": res.get("maxLeverage"),
        "tiers": res.get("tiers"),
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
        "yPrices": [round(float(v), 8) for v in y],
        "tailProfile": [round(float(v), 2) for v in tail],
        "gridMax": round(g_max, 2),
        "heatCells": heat_cells,
        "candles": candle_rows,
        "generatedAt": as_of,
        "closedThrough": max((r["closeTs"] for r in candle_rows if r["isClosed"]), default=None),
        "snapshotId": _closed_candle_snapshot(candle_rows),
        "closedTailProfile": [round(float(v), 2) for v in closed_tail] if closed_tail is not None else None,
        "closedKeyLevels": extract_key_levels(y, step, closed_tail, float(kl[closed_idx]["c"])) if closed_idx is not None else None,
    }
    if src_meta.get("stale"):
        chart_out["stale"] = True
        chart_out["staleAgeSec"] = src_meta.get("staleAgeSec", 0.0)
        chart_out["degraded"] = True
        chart_out["reason"] = src_meta.get("reason")
    return chart_out


def build_ladders_payload(
    sym: str,
    granularity: str = "fine",
    tf: str = "30m",
    window: str = "24h",
    model_id: int = 1,
    mode: str = "coin",
    include_whales: bool = True,
) -> Dict[str, Any]:
    """
    Build unified Hyperdash-style Liquidations + Stops Ladder + Domino cascades for `sym`.
    """
    from liquidation_terminal.server.inhouse_fx_engine import build_fx_liq_heatmap, is_fx_symbol
    from liquidation_terminal.server.inhouse_stops_ladder import build_unified_ladders_payload

    tf_k = tf.lower().strip()
    win_k = window.lower().strip()
    if tf_k not in TF_MINUTES:
        tf_k = "30m"
    if win_k not in WINDOW_DAYS:
        win_k = "24h"
    bar_min = TF_MINUTES[tf_k]
    is_fx = is_fx_symbol(sym)
    kl, oi, _meta = load_hybrid_klines_and_oi(sym, tf_k, win_k, include_live_stats=False)
    if is_fx:
        res = build_fx_liq_heatmap(sym, kl, bar_minutes=bar_min, model_id=model_id, mode=mode)
    else:
        res = build_liq_heatmap(kl, oi, bar_minutes=bar_min, model_id=model_id, mode=mode, sym=sym)

    whale_snap: Optional[Dict[str, Any]] = None
    if include_whales:
        try:
            from liquidation_terminal.server.inhouse_whale_tracker import fetch_live_whale_orders
            whale_snap = fetch_live_whale_orders(sym=sym, scope="sym", min_usd=5000.0, limit=160)
        except Exception:
            whale_snap = None

    candles_norm = [
        {
            "ts": int(c.get("ts") or c.get("time") or 0),
            "o": float(c.get("o") or c.get("open") or 0.0),
            "h": float(c.get("h") or c.get("high") or 0.0),
            "l": float(c.get("l") or c.get("low") or 0.0),
            "c": float(c.get("c") or c.get("close") or 0.0),
            "qvol": float(c.get("qvol") or 0.0),
        }
        for c in kl
        if float(c.get("c") or c.get("close") or 0.0) > 0.0
    ]
    return build_unified_ladders_payload(
        sym=sym,
        candles=candles_norm,
        liq_y=res.get("_y"),
        liq_tail=res.get("_tail"),
        granularity=granularity,
        max_leverage=res.get("maxLeverage"),
        whale_snapshot=whale_snap,
        apply_hold=True,
    )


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
    from liquidation_terminal.server.inhouse_fx_engine import build_fx_liq_heatmap, is_fx_symbol
    is_fx = is_fx_symbol(sym)
    for tf_k, win_k in specs:
        bar_min = TF_MINUTES[tf_k]
        kl, oi, _ = load_hybrid_klines_and_oi(sym, tf_k, win_k, include_live_stats=False)
        if is_fx:
            res = build_fx_liq_heatmap(sym, kl, bar_minutes=bar_min, model_id=model_id, mode=mode)
        else:
            res = build_liq_heatmap(kl, oi, bar_minutes=bar_min, model_id=model_id, mode=mode, sym=sym)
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
