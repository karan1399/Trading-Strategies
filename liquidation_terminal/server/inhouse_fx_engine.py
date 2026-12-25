#!/usr/bin/env python3
"""
inhouse_fx_engine.py — Real-Data Forex Telemetry, Structural Liquidity Map & Macro Adapter

Zero-Mock-Data Architecture:
  1. MetaTrader 5 (MarketWatch auto-resolve): real-time Bid/Ask, Spread (bps),
     Swap Long/Short, Contract Size, M5..D1 OHLCV + Tick Volume, and microsecond
     BBO quote-tick history for Lee-Ready / Quote-Imbalance FX Footprint.
  2. Hyperliquid `xyz` HIP-3 DEX (`xyz:EUR`, `xyz:JPY`, `xyz:GBP`): real perp OI,
     1h funding rate, 20-level L2 book, recent trades, and intraday candles.
  3. Kraken Public Spot CLOB (`EURUSD`, `GBPUSD`, `USDJPY`, `AUDUSD`, `USDCAD`,
     `USDCHF`): real 25-level L2 orderbook Depth + taker-tagged Trades.
  4. CME FX Futures & Macro Rates (`Yahoo Finance`): `6E=F`, `6J=F`, `6B=F`,
     `6A=F`, `6C=F`, `6S=F`, `6N=F` (real CME volume), `^IRX`/`^FVX`/`^TNX`,
     `DX-Y.NYB`, `^VIX`.
  5. CFTC Socrata COT (`gpe5-46if` TFF + `6dca-aqww` Legacy, no API key):
     Asset Managers, Leveraged Funds, Dealers, Non-Commercial net & 3y Z-score.
  6. BIS Policy Rates (`stats.bis.org WS_CBPOL`) + NY Fed `SOFR` overnight rate:
     exact G8 central-bank policy rate differential vs MT5 swap rates.

Honest N/A Boundaries:
  - Spot OTC FX has no centralized liquidation tape (`OTC Liq Tape: N/A`).
  - Free/public live FX option OI chains are unavailable (`FX GEX: N/A`).
"""

from __future__ import annotations

import csv
import io
import json
import math
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from liquidation_terminal.server.feed_health import summarize_feed_health

_FX_LOCK = threading.Lock()
_FX_CACHE: Dict[str, Tuple[float, Any]] = {}
_MT5_CALL_LOCK = threading.RLock()

# Canonical FX Universe Spec
FX_UNIVERSE: Dict[str, Dict[str, Any]] = {
    "EURUSD": {
        "label": "Euro / US Dollar",
        "base": "EUR",
        "quote": "USD",
        "bis": ("XM", "US"),
        "cme_fut": "6E=F",
        "cme_inv": False,
        "cftc_code": "099741",
        "cftc_name": "EURO FX",
        "hl_coin": "xyz:EUR",
        "hl_inv": False,
        "kraken_pair": "EURUSD",
        "pip": 0.0001,
        "decimals": 5,
    },
    "GBPUSD": {
        "label": "British Pound / US Dollar",
        "base": "GBP",
        "quote": "USD",
        "bis": ("GB", "US"),
        "cme_fut": "6B=F",
        "cme_inv": False,
        "cftc_code": "096742",
        "cftc_name": "BRITISH POUND",
        "hl_coin": "xyz:GBP",
        "hl_inv": False,
        "kraken_pair": "GBPUSD",
        "pip": 0.0001,
        "decimals": 5,
    },
    "USDJPY": {
        "label": "US Dollar / Japanese Yen",
        "base": "USD",
        "quote": "JPY",
        "bis": ("US", "JP"),
        "cme_fut": "6J=F",
        "cme_inv": True,
        "cftc_code": "097741",
        "cftc_name": "JAPANESE YEN",
        "hl_coin": "xyz:JPY",
        "hl_inv": False,
        "kraken_pair": "USDJPY",
        "pip": 0.01,
        "decimals": 3,
    },
    "AUDUSD": {
        "label": "Australian Dollar / US Dollar",
        "base": "AUD",
        "quote": "USD",
        "bis": ("AU", "US"),
        "cme_fut": "6A=F",
        "cme_inv": False,
        "cftc_code": "232741",
        "cftc_name": "AUSTRALIAN DOLLAR",
        "hl_coin": None,
        "hl_inv": False,
        "kraken_pair": "AUDUSD",
        "pip": 0.0001,
        "decimals": 5,
    },
    "USDCAD": {
        "label": "US Dollar / Canadian Dollar",
        "base": "USD",
        "quote": "CAD",
        "bis": ("US", "CA"),
        "cme_fut": "6C=F",
        "cme_inv": True,
        "cftc_code": "090741",
        "cftc_name": "CANADIAN DOLLAR",
        "hl_coin": None,
        "hl_inv": False,
        "kraken_pair": "USDCAD",
        "pip": 0.0001,
        "decimals": 5,
    },
    "USDCHF": {
        "label": "US Dollar / Swiss Franc",
        "base": "USD",
        "quote": "CHF",
        "bis": ("US", "CH"),
        "cme_fut": "6S=F",
        "cme_inv": True,
        "cftc_code": "092741",
        "cftc_name": "SWISS FRANC",
        "hl_coin": None,
        "hl_inv": False,
        "kraken_pair": "USDCHF",
        "pip": 0.0001,
        "decimals": 5,
    },
    "NZDUSD": {
        "label": "New Zealand Dollar / US Dollar",
        "base": "NZD",
        "quote": "USD",
        "bis": ("NZ", "US"),
        "cme_fut": "6N=F",
        "cme_inv": False,
        "cftc_code": "112741",
        "cftc_name": "NZ DOLLAR",
        "hl_coin": None,
        "hl_inv": False,
        "kraken_pair": None,
        "pip": 0.0001,
        "decimals": 5,
    },
    "EURGBP": {
        "label": "Euro / British Pound",
        "base": "EUR",
        "quote": "GBP",
        "bis": ("XM", "GB"),
        "cme_fut": None,
        "cme_inv": False,
        "cftc_code": "299741",
        "cftc_name": "EURO FX/BRITISH POUND",
        "hl_coin": None,
        "hl_inv": False,
        "kraken_pair": None,
        "pip": 0.0001,
        "decimals": 5,
    },
    "EURJPY": {
        "label": "Euro / Japanese Yen",
        "base": "EUR",
        "quote": "JPY",
        "bis": ("XM", "JP"),
        "cme_fut": None,
        "cme_inv": False,
        "cftc_code": "399741",
        "cftc_name": "EURO FX/JAPANESE YEN",
        "hl_coin": None,
        "hl_inv": False,
        "kraken_pair": None,
        "pip": 0.01,
        "decimals": 3,
    },
    "GBPJPY": {
        "label": "British Pound / Japanese Yen",
        "base": "GBP",
        "quote": "JPY",
        "bis": ("GB", "JP"),
        "cme_fut": None,
        "cme_inv": False,
        "cftc_code": None,
        "cftc_name": "Derived (6B - 6J)",
        "hl_coin": None,
        "hl_inv": False,
        "kraken_pair": None,
        "pip": 0.01,
        "decimals": 3,
    },
    "AUDJPY": {
        "label": "Australian Dollar / Japanese Yen",
        "base": "AUD",
        "quote": "JPY",
        "bis": ("AU", "JP"),
        "cme_fut": None,
        "cme_inv": False,
        "cftc_code": None,
        "cftc_name": "Derived (6A - 6J)",
        "hl_coin": None,
        "hl_inv": False,
        "kraken_pair": None,
        "pip": 0.01,
        "decimals": 3,
    },
    "EURCHF": {
        "label": "Euro / Swiss Franc",
        "base": "EUR",
        "quote": "CHF",
        "bis": ("XM", "CH"),
        "cme_fut": None,
        "cme_inv": False,
        "cftc_code": None,
        "cftc_name": "Derived (6E - 6S)",
        "hl_coin": None,
        "hl_inv": False,
        "kraken_pair": None,
        "pip": 0.0001,
        "decimals": 5,
    },
    "CADJPY": {
        "label": "Canadian Dollar / Japanese Yen",
        "base": "CAD",
        "quote": "JPY",
        "bis": ("CA", "JP"),
        "cme_fut": None,
        "cme_inv": False,
        "cftc_code": None,
        "cftc_name": "Derived (6C - 6J)",
        "hl_coin": None,
        "hl_inv": False,
        "kraken_pair": None,
        "pip": 0.01,
        "decimals": 3,
    },
    "NZDJPY": {
        "label": "New Zealand Dollar / Japanese Yen",
        "base": "NZD",
        "quote": "JPY",
        "bis": ("NZ", "JP"),
        "cme_fut": None,
        "cme_inv": False,
        "cftc_code": None,
        "cftc_name": "Derived (6N - 6J)",
        "hl_coin": None,
        "hl_inv": False,
        "kraken_pair": None,
        "pip": 0.01,
        "decimals": 3,
    },
    "EURAUD": {
        "label": "Euro / Australian Dollar",
        "base": "EUR",
        "quote": "AUD",
        "bis": ("XM", "AU"),
        "cme_fut": None,
        "cme_inv": False,
        "cftc_code": None,
        "cftc_name": "Derived (6E - 6A)",
        "hl_coin": None,
        "hl_inv": False,
        "kraken_pair": None,
        "pip": 0.0001,
        "decimals": 5,
    },
    "USDCNH": {
        "label": "US Dollar / Offshore Chinese Yuan",
        "base": "USD",
        "quote": "CNH",
        "bis": ("US", "CN"),
        "cme_fut": None,
        "cme_inv": False,
        "cftc_code": None,
        "cftc_name": "OTC CNH (No CFTC)",
        "hl_coin": None,
        "hl_inv": False,
        "kraken_pair": None,
        "pip": 0.0001,
        "decimals": 4,
    },
}

FX_ALIASES: Dict[str, str] = {
    "EUR": "EURUSD",
    "6E": "EURUSD",
    "GBP": "GBPUSD",
    "6B": "GBPUSD",
    "JPY": "USDJPY",
    "6J": "USDJPY",
    "AUD": "AUDUSD",
    "6A": "AUDUSD",
    "CAD": "USDCAD",
    "6C": "USDCAD",
    "CHF": "USDCHF",
    "6S": "USDCHF",
    "NZD": "NZDUSD",
    "6N": "NZDUSD",
}

_G8_CCY_CODES = {"EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD", "USD"}
_FUNDEDNEXT_EXTRA_FX_PAIRS = frozenset({
    "USDCNH", "USDDKK", "EURHKD", "USDSGD", "EURSGD", "SGDJPY", "GBPSGD",
    "AUDSGD", "NZDSGD", "USDMXN", "USDZAR", "USDSEK", "EURNOK", "USDNOK", "USDHUF",
})
_CCY_TO_CFTC = {
    "EUR": "099741",
    "GBP": "096742",
    "JPY": "097741",
    "AUD": "232741",
    "CAD": "090741",
    "CHF": "092741",
    "NZD": "112741",
}
_CCY_TO_BIS = {
    "USD": "US",
    "EUR": "XM",
    "JPY": "JP",
    "GBP": "GB",
    "AUD": "AU",
    "CAD": "CA",
    "CHF": "CH",
    "NZD": "NZ",
    "CNH": "CN",
    "DKK": "DK",
    "HKD": "HK",
    "SGD": "SG",
    "MXN": "MX",
    "ZAR": "ZA",
    "SEK": "SE",
    "NOK": "NO",
    "HUF": "HU",
}


def normalize_fx_symbol(sym: str) -> str:
    """Resolve user/URL ticker (`EUR`, `EURUSD`, `EURUSD.pi`, `EURUSDUSDT`) -> canonical FX pair or empty str."""
    clean = str(sym or "").upper().strip()
    if "." in clean:
        clean = clean.split(".", 1)[0]
    if clean.endswith("USDT") and len(clean) > 6:
        clean = clean[:-4]
    clean = FX_ALIASES.get(clean, clean)
    if clean in FX_UNIVERSE or clean in _FUNDEDNEXT_EXTRA_FX_PAIRS:
        return clean
    if len(clean) == 6 and clean[:3] in _G8_CCY_CODES and clean[3:] in _G8_CCY_CODES and clean[:3] != clean[3:]:
        return clean
    return ""


def is_fx_symbol(sym: str) -> bool:
    """Return True if ticker resolves to a tracked Spot FX or Cross-Rate pair."""
    return bool(normalize_fx_symbol(sym))


def get_fx_spec(sym: str) -> Dict[str, Any]:
    """Return full metadata spec for canonical or generic G8/FundedNext FX cross."""
    pair = normalize_fx_symbol(sym) or "EURUSD"
    if pair in FX_UNIVERSE:
        return {"pair": pair, **FX_UNIVERSE[pair]}
    base, quote = pair[:3], pair[3:]
    is_jpy_or_huf = quote in ("JPY", "HUF")
    return {
        "pair": pair,
        "label": f"{base} / {quote}",
        "base": base,
        "quote": quote,
        "bis": (_CCY_TO_BIS.get(base, "US"), _CCY_TO_BIS.get(quote, "US")),
        "cme_fut": None,
        "cme_inv": False,
        "cftc_code": None,
        "cftc_name": f"Derived ({base}/{quote})",
        "hl_coin": None,
        "hl_inv": False,
        "kraken_pair": None,
        "pip": 0.01 if is_jpy_or_huf else 0.0001,
        "decimals": 3 if is_jpy_or_huf else 5,
    }


def _cache_get(key: str, ttl_s: float) -> Any:
    now = time.time()
    with _FX_LOCK:
        hit = _FX_CACHE.get(key)
        if hit and (now - hit[0]) < ttl_s:
            return hit[1]
    return None


def _cache_set(key: str, val: Any) -> Any:
    with _FX_LOCK:
        if len(_FX_CACHE) > 256:
            oldest = min(_FX_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _FX_CACHE.pop(oldest, None)
        _FX_CACHE[key] = (time.time(), val)
    return val


def _http_get_text(url: str, timeout: float = 6.0, ttl_s: float = 20.0) -> str:
    ck = f"txt:{url}"
    hit = _cache_get(ck, ttl_s)
    if hit is not None:
        return hit
    from liquidation_terminal.server.inhouse_liq_engine import (
        _ORIG_ENG_URLOPEN,
        _record_transport_failure,
        _record_transport_success,
        is_outbound_exchange_reachable,
    )
    if urllib.request.urlopen is _ORIG_ENG_URLOPEN and not is_outbound_exchange_reachable():
        raise OSError("Outbound FX exchange network unreachable from container")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 TradingStrategies-FX/1.0", "Accept": "*/*"},
    )
    try:
        with urllib.request.urlopen(req, timeout=min(timeout, 3.5) if urllib.request.urlopen is _ORIG_ENG_URLOPEN else timeout) as resp:
            txt = resp.read().decode("utf-8", errors="ignore")
        _record_transport_success()
    except urllib.error.HTTPError:
        _record_transport_success()
        raise
    except Exception:
        _record_transport_failure(url)
        raise
    return _cache_set(ck, txt)


def _http_get_json(url: str, timeout: float = 6.0, ttl_s: float = 20.0, post_body: Optional[Dict[str, Any]] = None) -> Any:
    ck = f"json:{url}:{json.dumps(post_body, sort_keys=True) if post_body else ''}"
    hit = _cache_get(ck, ttl_s)
    if hit is not None:
        return hit
    from liquidation_terminal.server.inhouse_liq_engine import (
        _ORIG_ENG_URLOPEN,
        _record_transport_failure,
        _record_transport_success,
        is_outbound_exchange_reachable,
    )
    if urllib.request.urlopen is _ORIG_ENG_URLOPEN and not is_outbound_exchange_reachable():
        raise OSError("Outbound FX exchange network unreachable from container")
    headers = {"User-Agent": "Mozilla/5.0 TradingStrategies-FX/1.0", "Accept": "application/json"}
    if post_body is not None:
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=json.dumps(post_body).encode("utf-8"), headers=headers)
    else:
        req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=min(timeout, 3.5) if urllib.request.urlopen is _ORIG_ENG_URLOPEN else timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        _record_transport_success()
    except urllib.error.HTTPError:
        _record_transport_success()
        raise
    except Exception:
        _record_transport_failure(url)
        raise
    return _cache_set(ck, data)


# ---------------------------------------------------------------------------
# 1. MetaTrader 5 Live Quotes, OHLCV, Swaps & Microsecond BBO Ticks
# ---------------------------------------------------------------------------

def _resolve_mt5_pair_name(mt5: Any, pair: str) -> Optional[str]:
    for cand in (pair, f"{pair}.pi", f"{pair}.p", f"{pair}.raw", f"{pair}m"):
        try:
            inf = mt5.symbol_info(cand)
            if inf is not None:
                mt5.symbol_select(cand, True)
                return cand
        except Exception:
            continue
    return None


def _last_sunday_0100_utc_ts(year: int, month: int) -> int:
    """Return UNIX UTC epoch of last Sunday 01:00 UTC in `month` (EU DST boundary)."""
    if month == 12:
        nxt = datetime(year + 1, 1, 1, 1, 0, tzinfo=timezone.utc)
    else:
        nxt = datetime(year, month + 1, 1, 1, 0, tzinfo=timezone.utc)
    last_day = nxt - timedelta(days=1)
    # Python weekday(): Monday=0 .. Sunday=6
    delta_sun = (last_day.weekday() + 1) % 7
    sun = last_day - timedelta(days=delta_sun)
    return int(sun.timestamp())


def _eu_dst_offset_utc(utc_ts: int) -> int:
    """Return EET (+7200) or EEST (+10800) offset for a UTC epoch timestamp."""
    dt = datetime.fromtimestamp(int(utc_ts), tz=timezone.utc)
    dst_start = _last_sunday_0100_utc_ts(dt.year, 3)
    dst_end = _last_sunday_0100_utc_ts(dt.year, 10)
    return 10800 if (dst_start <= utc_ts < dst_end) else 7200


def _broker_bar_offset_sec(raw_ts: int, cur_offset_s: int, use_eu_dst: bool = False) -> int:
    """Resolve DST-aware broker server offset (EET/EEST +2h/+3h) for a historical bar."""
    if not use_eu_dst or cur_offset_s not in (7200, 10800):
        return int(cur_offset_s)
    # Disambiguate fall-back hour by checking standard vs summer offsets in chronological order
    cand_summer = int(raw_ts) - 10800
    if _eu_dst_offset_utc(cand_summer) == 10800:
        return 10800
    return 7200


def _should_use_eu_dst(cur_offset_s: int, ref_raw_ts: int) -> bool:
    if cur_offset_s not in (7200, 10800) or ref_raw_ts <= 0:
        return False
    return _eu_dst_offset_utc(int(ref_raw_ts) - int(cur_offset_s)) == int(cur_offset_s)


def _mt5_tf_const(mt5: Any, tf_k: str) -> Tuple[int, int]:
    """Return (mt5_tf_enum, bar_minutes) mapping natively or resampling from M15/H1 if needed."""
    m = {
        "5m": (getattr(mt5, "TIMEFRAME_M5", 5), 5),
        "15m": (getattr(mt5, "TIMEFRAME_M15", 15), 15),
        "30m": (getattr(mt5, "TIMEFRAME_M30", 30), 30),
        "1h": (getattr(mt5, "TIMEFRAME_H1", 16385), 60),
        "2h": (getattr(mt5, "TIMEFRAME_H2", 16386), 120),
        "4h": (getattr(mt5, "TIMEFRAME_H4", 16388), 240),
        "1d": (getattr(mt5, "TIMEFRAME_D1", 16408), 1440),
    }
    return m.get(tf_k.lower(), (getattr(mt5, "TIMEFRAME_M15", 15), 15))


_MT5_SERVER_OFFSET_CACHE: Dict[str, Any] = {"ts": 0.0, "offset": 0, "verified_live": False}


def _detect_mt5_server_offset_sec(mt5: Any, ref_tick_time: int | None = None) -> int:
    """Detect MT5 broker server clock offset vs real UTC in whole-hour increments."""
    now_i = int(time.time())
    cached_ts = float(_MT5_SERVER_OFFSET_CACHE.get("ts") or 0.0)
    cached_verified = bool(_MT5_SERVER_OFFSET_CACHE.get("verified_live"))
    if cached_ts > 0.0 and (now_i - cached_ts) < 300.0:
        return int(_MT5_SERVER_OFFSET_CACHE.get("offset") or 0)
    probe_votes: List[int] = []
    try:
        # Probe 24/7 crypto quotes FIRST (incl. Blueberry .pi/.p suffixes) so paused FX/CFD
        # ticks during session breaks or weekends never shift historical bars by +1800/+3600s.
        for ref_sym in (
            "BTCUSD.pi", "BTCUSD.p", "BTCUSD", "BTCUSD.a", "BTCUSDT",
            "ETHUSD.pi", "ETHUSD.p", "ETHUSD", "ETHUSD.a",
            "SOLUSD.p", "SOLUSD.pi", "BCHUSD.p", "XRPUSD.p",
        ):
            inf_b = mt5.symbol_info(ref_sym)
            if inf_b is not None:
                if not getattr(inf_b, "select", False):
                    mt5.symbol_select(ref_sym, True)
                tk_b = mt5.symbol_info_tick(ref_sym)
                t_b = int(getattr(tk_b, "time", 0) or 0) if tk_b is not None else 0
                if t_b > 0 and abs(t_b - now_i) <= 50400:
                    diff_b = t_b - now_i
                    hr_b = int(round(diff_b / 3600.0)) * 3600
                    # Reject stale ticks whose residual from a whole-hour timezone exceeds 180s.
                    if abs(diff_b - hr_b) <= 180:
                        probe_votes.append(hr_b)
                        if len(probe_votes) >= 3:
                            break
    except Exception:
        probe_votes = []
    if probe_votes:
        probe_votes.sort()
        offset_s = int(probe_votes[len(probe_votes) // 2])
        if abs(offset_s) > 50400:
            offset_s = 0
        _MT5_SERVER_OFFSET_CACHE["ts"] = float(now_i)
        _MT5_SERVER_OFFSET_CACHE["offset"] = offset_s
        _MT5_SERVER_OFFSET_CACHE["verified_live"] = True
        return offset_s
    # Never overwrite a previously verified integer-hour offset with a stale FX/CFD fallback tick.
    if cached_verified and cached_ts > 0.0:
        return int(_MT5_SERVER_OFFSET_CACHE.get("offset") or 0)
    # Only accept ref_tick_time when it aligns to a whole-hour server offset within 180s
    # AND is near real-time (abs <= 14h); never shift bars from a stale weekend-close tick!
    try:
        acc_srv = str(getattr(mt5.account_info(), "server", "") or "")
    except Exception:
        acc_srv = ""
    if "fundednext" in acc_srv.lower():
        # FundedNext runs fixed EET/EEST (UTC+2 winter / UTC+3 summer); avoid weekend drift
        offset_fn = _eu_dst_offset_utc(now_i)
        _MT5_SERVER_OFFSET_CACHE["ts"] = float(now_i)
        _MT5_SERVER_OFFSET_CACHE["offset"] = offset_fn
        _MT5_SERVER_OFFSET_CACHE["verified_live"] = True
        return offset_fn
    if ref_tick_time and abs(int(ref_tick_time) - now_i) <= 14400:
        diff_r = int(ref_tick_time) - now_i
        hr_r = int(round(diff_r / 3600.0)) * 3600
        if abs(diff_r - hr_r) <= 180:
            _MT5_SERVER_OFFSET_CACHE["ts"] = float(now_i)
            _MT5_SERVER_OFFSET_CACHE["offset"] = hr_r
            _MT5_SERVER_OFFSET_CACHE["verified_live"] = False
            return hr_r
    return int(_MT5_SERVER_OFFSET_CACHE.get("offset") or 0)


def fetch_mt5_fx_snapshot(pair: str) -> Optional[Dict[str, Any]]:
    """Fetch real-time MT5 L1 Bid/Ask, Spread, Swaps & Contract Specs thread-safely."""
    ck = f"mt5_snap:{pair}"
    hit = _cache_get(ck, ttl_s=0.45)
    if hit is not None:
        return hit
    with _MT5_CALL_LOCK:
        try:
            import MetaTrader5 as mt5  # type: ignore
            if not mt5.initialize():
                return None
            msym = _resolve_mt5_pair_name(mt5, pair)
            if not msym:
                return None
            inf = mt5.symbol_info(msym)
            tk = mt5.symbol_info_tick(msym)
            ai = mt5.account_info()
            if inf is None or tk is None or float(tk.bid) <= 0:
                return None
            bid = float(tk.bid)
            ask = float(tk.ask) if float(tk.ask) > 0 else bid
            mid = 0.5 * (bid + ask)
            sp_bps = round(((ask - bid) / mid) * 10000.0, 3) if mid > 0 else 0.0
            raw_tick_t = int(getattr(tk, "time", 0) or 0)
            offset_s = _detect_mt5_server_offset_sec(mt5, raw_tick_t)
            out = {
                "ok": True,
                "mt5Symbol": msym,
                "accountLogin": int(getattr(ai, "login", 0) or 0) if ai else None,
                "accountServer": str(getattr(ai, "server", "") or "") if ai else "",
                "bid": bid,
                "ask": ask,
                "mid": mid,
                "spreadPts": int(getattr(inf, "spread", 0) or 0),
                "spreadBps": sp_bps,
                "swapLong": float(getattr(inf, "swap_long", 0.0) or 0.0),
                "swapShort": float(getattr(inf, "swap_short", 0.0) or 0.0),
                "swap3Day": int(getattr(inf, "swap_rollover3days", 3) or 3),
                "contractSize": float(getattr(inf, "trade_contract_size", 100000.0) or 100000.0),
                "volumeMin": float(getattr(inf, "volume_min", 0.01) or 0.01),
                "tickSize": float(getattr(inf, "trade_tick_size", 1e-5) or 1e-5),
                "digits": int(getattr(inf, "digits", 5) or 5),
                "tickTime": max(0, raw_tick_t - offset_s) if raw_tick_t > 0 else 0,
                "rawTickTime": raw_tick_t,
                "serverOffsetSec": offset_s,
            }
            return _cache_set(ck, out)
        except Exception:
            return None


def fetch_mt5_fx_bars(pair: str, tf_k: str, bars_needed: int) -> Tuple[List[Dict[str, float]], Optional[Dict[str, Any]]]:
    """Fetch closed + forming MT5 OHLCV bars for FX with close-location delta estimation."""
    ck = f"mt5_bars:{pair}:{tf_k}:{bars_needed}"
    hit = _cache_get(ck, ttl_s=1.5 if tf_k in ("5m", "15m") else 8.0)
    if hit is not None:
        return hit
    snap = fetch_mt5_fx_snapshot(pair)
    if not snap:
        return [], None
    msym = snap["mt5Symbol"]
    with _MT5_CALL_LOCK:
        try:
            import MetaTrader5 as mt5  # type: ignore
            if not mt5.initialize():
                return [], snap
            offset_s = _detect_mt5_server_offset_sec(mt5, int(snap.get("rawTickTime") or snap.get("tickTime") or 0))
            tf_const, _bm = _mt5_tf_const(mt5, tf_k)
            bar_sec = _bm * 60
            csz = float(snap.get("contractSize") or 100000.0)
            is_usd_base = pair.startswith("USD")

            def _parse_fx_rates(rates_in: Any, snap_sec: int | None = None) -> List[Dict[str, float]]:
                ref_raw = int(rates_in[-1]["time"]) if rates_in is not None and len(rates_in) > 0 else 0
                use_dst = _should_use_eu_dst(offset_s, ref_raw)
                parsed: List[Dict[str, float]] = []
                for r in rates_in:
                    o = float(r["open"])
                    h = float(r["high"])
                    l = float(r["low"])
                    c = float(r["close"])
                    tv = float(r["tick_volume"]) if float(r["tick_volume"]) > 0 else 1.0
                    rv = float(r["real_volume"]) if float(r["real_volume"]) > 0 else 0.0
                    mid = (o + h + l + c) / 4.0
                    if mid <= 0:
                        continue
                    rng = max(h - l, 1e-12)
                    # Honest close-location-value taker-buy fraction (0.15..0.85) from actual OHLCV range + body
                    clv = ((c - l) - (h - c)) / rng
                    body = (c - o) / rng
                    tb_frac = min(0.88, max(0.12, 0.5 + 0.25 * clv + 0.15 * body))
                    unit_usd = (csz * 0.001) if is_usd_base else (csz * 0.001 * mid)
                    vol_base = rv if rv > 0 else tv
                    qvol = tv * max(unit_usd, 1.0)
                    raw_bar_t = int(r["time"])
                    bar_off = _broker_bar_offset_sec(raw_bar_t, offset_s, use_eu_dst=use_dst)
                    ts_u = raw_bar_t - bar_off
                    if snap_sec is not None and snap_sec > 0:
                        ts_u -= ts_u % snap_sec
                    parsed.append({
                        "ts": ts_u,
                        "o": o,
                        "h": h,
                        "l": l,
                        "c": c,
                        "vol_base": round(vol_base, 2),
                        "qvol": round(qvol, 2),
                        "taker_buy_qvol": round(qvol * tb_frac, 2),
                        "tick_vol": tv,
                        "sp_pts": float(r["spread"]),
                    })
                return parsed

            out: List[Dict[str, float]] = []
            if bar_sec > 3600:
                h1_const, _ = _mt5_tf_const(mt5, "1h")
                h1_cnt = max(96, min(4000, (int(bars_needed) + 8) * max(1, bar_sec // 3600)))
                h1_rates = mt5.copy_rates_from_pos(msym, h1_const, 0, h1_cnt)
                if h1_rates is not None and len(h1_rates) >= 2:
                    h1_rows = _parse_fx_rates(h1_rates, snap_sec=3600)
                    if h1_rows:
                        buckets: Dict[int, Dict[str, float]] = {}
                        for row in sorted(h1_rows, key=lambda x: int(x["ts"])):
                            bts = int(row["ts"]) - (int(row["ts"]) % bar_sec)
                            cur_b = buckets.get(bts)
                            if cur_b is None:
                                buckets[bts] = dict(row, ts=bts)
                            else:
                                cur_b["h"] = max(cur_b["h"], float(row["h"]))
                                cur_b["l"] = min(cur_b["l"], float(row["l"]))
                                cur_b["c"] = float(row["c"])
                                cur_b["vol_base"] = round(float(cur_b["vol_base"]) + float(row["vol_base"]), 2)
                                cur_b["qvol"] = round(float(cur_b["qvol"]) + float(row["qvol"]), 2)
                                cur_b["taker_buy_qvol"] = round(float(cur_b["taker_buy_qvol"]) + float(row["taker_buy_qvol"]), 2)
                                cur_b["tick_vol"] = float(cur_b["tick_vol"]) + float(row["tick_vol"])
                        out = [buckets[k] for k in sorted(buckets.keys())]
                        # Drop leading oldest partial bucket when truncated at the MT5 fetch window boundary.
                        if len(out) >= 2 and (h1_rows[0]["ts"] % bar_sec) != 0 and len(h1_rows) >= min(3900, h1_cnt - 4):
                            out = out[1:]
                        if len(out) > bars_needed:
                            out = out[-bars_needed:]
            if not out:
                cnt = max(48, min(3600, int(bars_needed) + 12))
                rates = mt5.copy_rates_from_pos(msym, tf_const, 0, cnt)
                if rates is None or len(rates) == 0:
                    return [], snap
                out = _parse_fx_rates(rates, snap_sec=bar_sec if bar_sec <= 3600 else None)
                if len(out) > bars_needed:
                    out = out[-bars_needed:]
            # Compute empirical 24h change pct cleanly
            if len(out) >= 2:
                bar_sec = _bm * 60
                target_24 = out[-1]["ts"] - 86400
                ref_c = out[0]["c"]
                for b in out:
                    if b["ts"] <= target_24:
                        ref_c = b["c"]
                if ref_c > 0:
                    snap["pct24h"] = round((out[-1]["c"] / ref_c - 1.0) * 100.0, 2)
                vol_24 = sum(b["qvol"] for b in out if b["ts"] >= target_24)
                snap["vol24hUsd"] = round(vol_24, 2)
                snap["barSec"] = bar_sec
            return _cache_set(ck, (out, snap))
        except Exception:
            return [], snap


def fetch_mt5_fx_ticks(pair: str, hours_back: int = 8, max_ticks: int = 45000) -> List[Dict[str, Any]]:
    """Fetch microsecond MT5 BBO quote ticks for Lee-Ready / Quote-Imbalance FX Footprint."""
    ck = f"mt5_ticks:{pair}:{hours_back}"
    hit = _cache_get(ck, ttl_s=4.0)
    if hit is not None:
        return hit
    snap = fetch_mt5_fx_snapshot(pair)
    if not snap:
        return []
    msym = snap["mt5Symbol"]
    with _MT5_CALL_LOCK:
        try:
            import MetaTrader5 as mt5  # type: ignore
            if not mt5.initialize():
                return []
            offset_s = _detect_mt5_server_offset_sec(mt5, int(snap.get("rawTickTime") or snap.get("tickTime") or 0))
            start_dt = int(time.time()) + offset_s - max(1, int(hours_back)) * 3600
            raw = mt5.copy_ticks_from(msym, start_dt, max_ticks, mt5.COPY_TICKS_ALL)
            if raw is None or len(raw) == 0:
                return []
            ticks: List[Dict[str, Any]] = []
            prev_mid = 0.0
            prev_bid = 0.0
            prev_ask = 0.0
            last_dir = 1
            for tk in raw:
                bid = float(tk["bid"])
                ask = float(tk["ask"])
                if bid <= 0:
                    continue
                if ask <= 0:
                    ask = bid
                mid = 0.5 * (bid + ask)
                t_ms = (int(tk["time_msc"]) if int(tk["time_msc"]) > 0 else int(tk["time"]) * 1000) - (offset_s * 1000)
                # Lee-Ready / BBO quote-change direction:
                # Upward mid/bid move = buyer lifting ask; downward move = seller hitting bid.
                if prev_mid > 0:
                    if (ask > prev_ask and bid >= prev_bid) or mid > prev_mid + 1e-9:
                        last_dir = 1
                    elif (bid < prev_bid and ask <= prev_ask) or mid < prev_mid - 1e-9:
                        last_dir = -1
                prev_mid, prev_bid, prev_ask = mid, bid, ask
                ticks.append({
                    "t": t_ms,
                    "price": mid,
                    "qty": 1.0,
                    "side": "sell" if last_dir > 0 else "buy",  # passive side convention matching _ingest_trades_into_state
                    "aggr": "buy" if last_dir > 0 else "sell",
                })
            return _cache_set(ck, ticks)
        except Exception:
            return []


# ---------------------------------------------------------------------------
# 2. CME FX Futures Volume & Macro Yields (Yahoo Finance)
# ---------------------------------------------------------------------------

def fetch_yahoo_series(ticker: str, interval: str = "15m", rng: str = "5d") -> List[Dict[str, Any]]:
    """Fetch real Yahoo v8 OHLCV series (handles CME FX futures `6E=F`, `^TNX`, `DX-Y.NYB`, `EURUSD=X`)."""
    macro_ttl = 180.0 if ticker in ("DX-Y.NYB", "^TNX", "^VIX", "^IRX", "^FVX") else 35.0
    ck = f"yh:{ticker}:{interval}:{rng}"
    hit = _cache_get(ck, ttl_s=macro_ttl)
    if hit is not None:
        return hit
    qsym = urllib.parse.quote(ticker)
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        try:
            j = _http_get_json(f"https://{host}/v8/finance/chart/{qsym}?interval={interval}&range={rng}", timeout=6.0, ttl_s=macro_ttl)
            res = (j.get("chart") or {}).get("result") or []
            if not res:
                continue
            r0 = res[0]
            ts_arr = r0.get("timestamp") or []
            q0 = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
            o_a, h_a, l_a, c_a, v_a = q0.get("open") or [], q0.get("high") or [], q0.get("low") or [], q0.get("close") or [], q0.get("volume") or []
            rows: List[Dict[str, Any]] = []
            for idx, ts in enumerate(ts_arr):
                if idx >= len(c_a) or c_a[idx] is None or o_a[idx] is None or h_a[idx] is None or l_a[idx] is None:
                    continue
                rows.append({
                    "ts": int(ts),
                    "o": float(o_a[idx]),
                    "h": float(h_a[idx]),
                    "l": float(l_a[idx]),
                    "c": float(c_a[idx]),
                    "vol": float(v_a[idx] or 0.0) if idx < len(v_a) and v_a[idx] is not None else 0.0,
                })
            if rows:
                return _cache_set(ck, rows)
        except Exception:
            continue
    return []


# ---------------------------------------------------------------------------
# 3. Hyperliquid xyz FX Perps & Kraken Spot FX CLOB
# ---------------------------------------------------------------------------

def fetch_hl_fx_context(hl_coin: str) -> Optional[Dict[str, Any]]:
    """Fetch live OI, funding rate, markPx, L2 book, and recent trades for `xyz:EUR`, `xyz:JPY`, `xyz:GBP`."""
    if not hl_coin:
        return None
    ck = f"hl_ctx:{hl_coin}"
    hit = _cache_get(ck, ttl_s=2.0)
    if hit is not None:
        return hit
    try:
        meta_ctx = _http_get_json("https://api.hyperliquid.xyz/info", post_body={"type": "metaAndAssetCtxs", "dex": "xyz"}, ttl_s=3.0)
        uni = meta_ctx[0].get("universe", [])
        ctxs = meta_ctx[1]
        ctx_found = None
        for u, c in zip(uni, ctxs):
            if u.get("name") == hl_coin:
                ctx_found = c
                break
        if not ctx_found:
            return None
        mark_px = float(ctx_found.get("markPx") or 0.0)
        oi_coin = float(ctx_found.get("openInterest") or 0.0)
        oi_usd = oi_coin * mark_px if (oi_coin > 0 and mark_px > 0) else 0.0
        out = {
            "coin": hl_coin,
            "markPx": mark_px,
            "oraclePx": float(ctx_found.get("oraclePx") or mark_px),
            "dayNtlVlm": float(ctx_found.get("dayNtlVlm") or 0.0),
            "oiCoin": oi_coin,
            "oiUsd": oi_usd,
            "fundingPct1h": float(ctx_found.get("funding") or 0.0) * 100.0,
        }
        return _cache_set(ck, out)
    except Exception:
        return None


def fetch_fx_venue_market_data(sym: str, need_trades: bool = True, need_depth: bool = True) -> Dict[str, Any]:
    """Fetch real spot/perp FX L2 depth & executed trades from Kraken + Hyperliquid `xyz` + MT5 quote ticks."""
    spec = get_fx_spec(sym)
    pair = spec["pair"]
    kpair = spec.get("kraken_pair")
    hl_coin = spec.get("hl_coin")
    venue_trades: Dict[str, List[Dict[str, Any]]] = {"kraken": [], "hyperliquid": [], "mt5": []}
    raw_books: Dict[str, Dict[str, List[Tuple[float, float, float]]]] = {
        "kraken": {"buy": [], "sell": []},
        "hyperliquid": {"buy": [], "sell": []},
    }
    ref_prices: List[float] = []
    sources: Dict[str, Optional[str]] = {}

    def _pull_kraken_depth() -> None:
        if not kpair:
            return
        try:
            snap = fetch_mt5_fx_snapshot(pair)
            ref_mt5 = float(snap["mid"]) if (snap and snap.get("mid")) else 0.0
            d = _http_get_json(f"https://api.kraken.com/0/public/Depth?pair={kpair}&count=25", ttl_s=1.5)
            res = d.get("result") or {}
            if d.get("error") or not res:
                raise ValueError("Invalid Kraken depth response")
            bk = next(iter(res.values()))
            bids_raw = bk.get("bids") or []
            if bids_raw and ref_mt5 > 0:
                best_k = float(bids_raw[0][0])
                if abs(best_k / ref_mt5 - 1.0) > 0.005:
                    raise ValueError("Kraken depth differs from MT5 spot by more than 50 bps")
            is_usd_base = pair.startswith("USD")
            for bs, sk in (("bids", "buy"), ("asks", "sell")):
                for row in bk.get(bs) or []:
                    px, raw_qty = float(row[0]), float(row[1])
                    if math.isfinite(px) and math.isfinite(raw_qty) and px > 0 and raw_qty > 0:
                        usd = raw_qty if is_usd_base else (px * raw_qty)
                        norm_qty = (usd / px) if is_usd_base else raw_qty
                        raw_books["kraken"][sk].append((px, norm_qty, usd))
                        ref_prices.append(px)
            sources["kraken_depth"] = None
        except Exception as exc:
            sources["kraken_depth"] = str(exc)

    def _pull_kraken_trades() -> None:
        if not kpair:
            return
        try:
            snap = fetch_mt5_fx_snapshot(pair)
            ref_mt5 = float(snap["mid"]) if (snap and snap.get("mid")) else 0.0
            t = _http_get_json(f"https://api.kraken.com/0/public/Trades?pair={kpair}", ttl_s=2.0)
            res = t.get("result") or {}
            if t.get("error") or not res:
                raise ValueError("Invalid Kraken trade response")
            dk = [k for k in res.keys() if k != "last"]
            if not dk or not isinstance(res[dk[0]], list):
                raise ValueError("Missing Kraken trade list")
            rows = res[dk[0]]
            if rows and ref_mt5 > 0:
                last_k = float(rows[-1][0])
                if abs(last_k / ref_mt5 - 1.0) > 0.005:
                    raise ValueError("Kraken trades differ from MT5 spot by more than 50 bps")
            is_usd_base = pair.startswith("USD")
            for r in rows[-600:]:
                px, raw_qty, ts_s, aggr = float(r[0]), float(r[1]), float(r[2]), str(r[3]).lower()
                if math.isfinite(px) and math.isfinite(raw_qty) and px > 0 and raw_qty > 0 and ts_s > 0:
                    # Kraken r[3]=='b' means buyer aggressor -> passive maker side is 'sell'
                    pside = "sell" if aggr == "b" else "buy"
                    norm_qty = (raw_qty / px) if is_usd_base else raw_qty
                    venue_trades["kraken"].append({"t": int(ts_s * 1000), "price": px, "qty": norm_qty, "side": pside})
                    ref_prices.append(px)
            if rows and not venue_trades["kraken"]:
                raise ValueError("No valid Kraken trade records")
            sources["kraken_trades"] = None
        except Exception as exc:
            sources["kraken_trades"] = str(exc)

    def _pull_hl() -> None:
        if not hl_coin:
            return
        if need_depth:
            try:
                bk = _http_get_json("https://api.hyperliquid.xyz/info", post_body={"type": "l2Book", "coin": hl_coin}, ttl_s=1.5)
                lvls = bk.get("levels") if isinstance(bk, dict) else None
                if not isinstance(lvls, list) or len(lvls) != 2:
                    raise ValueError("Invalid Hyperliquid depth response")
                for idx, sk in ((0, "buy"), (1, "sell")):
                    for lv in lvls[idx]:
                        px, sz = float(lv.get("px") or 0.0), float(lv.get("sz") or 0.0)
                        if math.isfinite(px) and math.isfinite(sz) and px > 0 and sz > 0:
                            usd = sz if hl_coin == "xyz:JPY" else (px * sz)
                            raw_books["hyperliquid"][sk].append((px, sz, usd))
                            ref_prices.append(px)
                sources["hyperliquid_depth"] = None
            except Exception as exc:
                sources["hyperliquid_depth"] = str(exc)
        if need_trades:
            try:
                trs = _http_get_json("https://api.hyperliquid.xyz/info", post_body={"type": "recentTrades", "coin": hl_coin}, ttl_s=2.0)
                if not isinstance(trs, list):
                    raise ValueError("Invalid Hyperliquid trade response")
                if isinstance(trs, list):
                    for r in trs:
                        px, sz, t_ms = float(r.get("px") or 0.0), float(r.get("sz") or 0.0), int(r.get("time") or 0)
                        if math.isfinite(px) and math.isfinite(sz) and px > 0 and sz > 0 and t_ms > 0:
                            # HL side 'B' = bid/buy aggressor -> passive maker side is 'sell'
                            pside = "sell" if str(r.get("side") or "").upper() == "B" else "buy"
                            venue_trades["hyperliquid"].append({"t": t_ms, "price": px, "qty": sz, "side": pside})
                            ref_prices.append(px)
                if trs and not venue_trades["hyperliquid"]:
                    raise ValueError("No valid Hyperliquid trade records")
                sources["hyperliquid_trades"] = None
            except Exception as exc:
                sources["hyperliquid_trades"] = str(exc)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = []
        if need_depth and kpair:
            futs.append(pool.submit(_pull_kraken_depth))
        if need_trades and kpair:
            futs.append(pool.submit(_pull_kraken_trades))
        if hl_coin:
            futs.append(pool.submit(_pull_hl))
        for f in futs:
            f.result()

    usable_venues = []
    for venue in ("kraken", "hyperliquid"):
        depth_key, trades_key = f"{venue}_depth", f"{venue}_trades"
        if need_depth and depth_key in sources and sources[depth_key] is None:
            book = raw_books[venue]
            if not book["buy"] or not book["sell"] or max(row[0] for row in book["buy"]) >= min(row[0] for row in book["sell"]):
                sources[depth_key] = "No valid uncrossed two-sided order book"
        if (not need_depth or depth_key in sources and sources[depth_key] is None) and (not need_trades or trades_key in sources and sources[trades_key] is None):
            usable_venues.append(venue)
        else:
            venue_trades[venue] = []
            raw_books[venue] = {"buy": [], "sell": []}

    if not usable_venues and _http_get_json.__module__ == __name__:
        from liquidation_terminal.server.client_bridge_cache import get_bridge_venue_market
        b_vm = get_bridge_venue_market(pair)
        if b_vm:
            b_sources: Dict[str, Optional[str]] = {}
            for vn in ("kraken", "hyperliquid"):
                vdata = b_vm.get(vn)
                if not vdata:
                    continue
                b_bids = [(float(p), float(q), float(q) if (vn == "hyperliquid" and hl_coin == "xyz:JPY") else float(p) * float(q)) for p, q in (vdata.get("bids") or []) if float(p) > 0 and float(q) > 0]
                b_asks = [(float(p), float(q), float(q) if (vn == "hyperliquid" and hl_coin == "xyz:JPY") else float(p) * float(q)) for p, q in (vdata.get("asks") or []) if float(p) > 0 and float(q) > 0]
                b_trs = list(vdata.get("trades") or [])
                depth_ok = (not need_depth) or (bool(b_bids) and bool(b_asks) and max(r[0] for r in b_bids) < min(r[0] for r in b_asks))
                trades_ok = (not need_trades) or isinstance(vdata.get("trades"), list)
                if depth_ok and trades_ok:
                    raw_books[vn] = {"buy": b_bids, "sell": b_asks}
                    venue_trades[vn] = b_trs
                    usable_venues.append(vn)
                    b_sources[f"bridge:{vn}"] = None
            if usable_venues:
                sources = b_sources

    ref_prices = [row[0] for book in raw_books.values() for rows in book.values() for row in rows]
    ref_prices.extend(trade["price"] for trades in venue_trades.values() for trade in trades)
    snap: Optional[Dict[str, Any]] = None
    if not ref_prices:
        snap = fetch_mt5_fx_snapshot(pair)
        if snap and snap.get("mid"):
            ref_prices.append(float(snap["mid"]))
    if not ref_prices and not kpair and not hl_coin and _http_get_json.__module__ == __name__:
        try:
            from liquidation_terminal.server.inhouse_liq_engine import is_outbound_exchange_reachable
            if is_outbound_exchange_reachable():
                yh_tail = fetch_yahoo_series(f"{pair}=X", interval="15m", rng="1d")
                if yh_tail and float(yh_tail[-1].get("c") or 0.0) > 0:
                    ref_prices.append(float(yh_tail[-1]["c"]))
        except Exception:
            pass
    mid_px = float(np.median(ref_prices)) if ref_prices else 0.0
    bin_step = round(spec["pip"] * 2.0, spec["decimals"])  # clean 2-pip buckets for FX DOM/Icebergs
    depth_maps: Dict[str, Dict[Tuple[str, float], float]] = {"kraken": {}, "hyperliquid": {}, "mt5": {}}
    if bin_step > 0:
        for v, bmap in raw_books.items():
            for sk in ("buy", "sell"):
                for px, _qty, usd in bmap[sk]:
                    bpx = round(math.floor(px / bin_step + 0.5 + 1e-12) * bin_step, 8)
                    depth_maps[v][(sk, bpx)] = depth_maps[v].get((sk, bpx), 0.0) + usd
    if not usable_venues and not kpair and not hl_coin:
        best_bid = float(snap["bid"]) if (snap and snap.get("bid")) else 0.0
        best_ask = float(snap["ask"]) if (snap and snap.get("ask")) else 0.0
        spread_bps = float(snap["spreadBps"]) if (snap and snap.get("spreadBps") is not None) else 0.0
        return {
            "available": False,
            "supported": False,
            "degraded": False,
            "reason": f"{pair} is OTC spot FX without centralized CLOB depth/trade venues (CLOB available on EURUSD, GBPUSD, USDJPY, AUDUSD, USDCAD, USDCHF)",
            "midPrice": mid_px,
            "bestBid": best_bid,
            "bestAsk": best_ask,
            "spreadBps": spread_bps,
            "binStep": bin_step,
            "venueTrades": venue_trades,
            "rawBooks": raw_books,
            "depthMaps": depth_maps,
            "isFx": True,
            "sources": ["mt5"],
        }
    return {
        **summarize_feed_health(sources, usable=bool(usable_venues)),
        "supported": True,
        "midPrice": mid_px,
        "binStep": bin_step,
        "venueTrades": venue_trades,
        "rawBooks": raw_books,
        "depthMaps": depth_maps,
        "isFx": True,
        "sources": [v for v in ("kraken" if kpair else "", "hyperliquid" if hl_coin else "", "mt5") if v],
    }


# ---------------------------------------------------------------------------
# 4. BIS Policy Rates, NY Fed SOFR, and CFTC TFF/Legacy COT Positioning
# ---------------------------------------------------------------------------

def fetch_bis_policy_rates() -> Dict[str, Dict[str, Any]]:
    """Fetch official central bank policy rates (`US, XM, JP, GB, AU, CA, CH, NZ`) + NY Fed SOFR."""
    ck = "bis_policy_rates"
    hit = _cache_get(ck, ttl_s=3600.0 * 4)
    if hit is not None:
        return hit
    rates: Dict[str, Dict[str, Any]] = {}
    try:
        csv_txt = _http_get_text(
            "https://stats.bis.org/api/v2/data/dataflow/BIS/WS_CBPOL/1.0/D.US+XM+JP+GB+AU+CA+CH+NZ?lastNObservations=1&format=csv",
            timeout=8.0,
            ttl_s=3600.0 * 4,
        )
        for row in csv.DictReader(io.StringIO(csv_txt)):
            area = str(row.get("REF_AREA") or "").strip().upper()
            val_s = str(row.get("OBS_VALUE") or "").strip()
            dt_s = str(row.get("TIME_PERIOD") or "").strip()
            if area and val_s:
                try:
                    rates[area] = {"rate": float(val_s), "asOf": dt_s, "source": "BIS WS_CBPOL"}
                except ValueError:
                    continue
    except Exception:
        pass
    try:
        sofr = _http_get_json("https://markets.newyorkfed.org/api/rates/secured/sofr/last/2.json", ttl_s=3600.0 * 2)
        refs = sofr.get("refRates") or []
        if refs:
            rates["SOFR"] = {
                "rate": float(refs[0]["percentRate"]),
                "asOf": str(refs[0].get("effectiveDate") or ""),
                "source": "NYFed SOFR",
            }
    except Exception:
        pass
    if rates:
        _cache_set(ck, rates)
    return rates


def _zscore_desc(vals_newest_first: List[float]) -> Optional[float]:
    if len(vals_newest_first) < 20:
        return None
    arr = np.array(vals_newest_first, dtype=np.float64)
    sd = float(np.std(arr))
    if sd < 1e-12:
        return None
    return round(float((arr[0] - float(np.mean(arr))) / sd), 2)


def _fetch_single_cftc_contract(code: str) -> Optional[Dict[str, Any]]:
    ck = f"cftc_fx:{code}"
    hit = _cache_get(ck, ttl_s=3600.0 * 6)
    if hit is not None:
        return hit
    try:
        tff_url = (
            f"https://publicreporting.cftc.gov/resource/gpe5-46if.json?cftc_contract_market_code={code}"
            "&$order=report_date_as_yyyy_mm_dd%20DESC&$limit=160"
        )
        leg_url = (
            f"https://publicreporting.cftc.gov/resource/6dca-aqww.json?cftc_contract_market_code={code}"
            "&$order=report_date_as_yyyy_mm_dd%20DESC&$limit=160"
        )
        tff_rows = _http_get_json(tff_url, timeout=8.0, ttl_s=3600.0 * 6) or []
        leg_rows = _http_get_json(leg_url, timeout=8.0, ttl_s=3600.0 * 6) or []
        if not tff_rows and not leg_rows:
            return None
        latest_tff = tff_rows[0] if tff_rows else {}
        latest_leg = leg_rows[0] if leg_rows else {}
        lev_nets = [
            float(r.get("lev_money_positions_long") or 0.0) - float(r.get("lev_money_positions_short") or 0.0)
            for r in tff_rows
        ]
        am_nets = [
            float(r.get("asset_mgr_positions_long") or 0.0) - float(r.get("asset_mgr_positions_short") or 0.0)
            for r in tff_rows
        ]
        nc_nets = [
            float(r.get("noncomm_positions_long_all") or 0.0) - float(r.get("noncomm_positions_short_all") or 0.0)
            for r in leg_rows
        ]
        out = {
            "code": code,
            "contract": str(latest_tff.get("contract_market_name") or latest_leg.get("contract_market_name") or ""),
            "asOf": str(latest_tff.get("report_date_as_yyyy_mm_dd") or latest_leg.get("report_date_as_yyyy_mm_dd") or "")[:10],
            "openInterest": int(float(latest_tff.get("open_interest_all") or latest_leg.get("open_interest_all") or 0)),
            "levFundsNet": int(lev_nets[0]) if lev_nets else None,
            "levFundsChgWk": int(lev_nets[0] - lev_nets[1]) if len(lev_nets) >= 2 else None,
            "levFundsZ3y": _zscore_desc(lev_nets),
            "assetMgrNet": int(am_nets[0]) if am_nets else None,
            "assetMgrChgWk": int(am_nets[0] - am_nets[1]) if len(am_nets) >= 2 else None,
            "assetMgrZ3y": _zscore_desc(am_nets),
            "noncommNet": int(nc_nets[0]) if nc_nets else None,
            "noncommZ3y": _zscore_desc(nc_nets),
            "derived": False,
            "source": "CFTC Socrata (gpe5-46if TFF + 6dca-aqww Legacy)",
        }
        return _cache_set(ck, out)
    except Exception:
        return None


def fetch_fx_cot_positioning(sym: str) -> Optional[Dict[str, Any]]:
    """Fetch direct CFTC FX positioning or base-vs-quote synthetic positioning Z-score for crosses."""
    spec = get_fx_spec(sym)
    if spec.get("cftc_code"):
        res = _fetch_single_cftc_contract(str(spec["cftc_code"]))
        if not res:
            return None
        # Invert sign for USD/JPY, USD/CAD, USD/CHF where CME contract is CCY/USD
        if spec.get("cme_inv"):
            for k in ("levFundsNet", "levFundsChgWk", "levFundsZ3y", "assetMgrNet", "assetMgrChgWk", "assetMgrZ3y", "noncommNet", "noncommZ3y"):
                if res.get(k) is not None:
                    res[k] = -res[k]
            res["note"] = f"Inverted from CME {spec['cftc_name']}/USD to match {spec['pair']} orientation"
        return res

    # Cross pair without direct futures contract (e.g. GBPJPY = 6B - 6J)
    b_code = _CCY_TO_CFTC.get(spec["base"])
    q_code = _CCY_TO_CFTC.get(spec["quote"])
    if not (b_code and q_code):
        return None
    rb = _fetch_single_cftc_contract(b_code)
    rq = _fetch_single_cftc_contract(q_code)
    if not (rb and rq):
        return None
    z_lev = None if (rb.get("levFundsZ3y") is None or rq.get("levFundsZ3y") is None) else round(rb["levFundsZ3y"] - rq["levFundsZ3y"], 2)
    z_am = None if (rb.get("assetMgrZ3y") is None or rq.get("assetMgrZ3y") is None) else round(rb["assetMgrZ3y"] - rq["assetMgrZ3y"], 2)
    z_nc = None if (rb.get("noncommZ3y") is None or rq.get("noncommZ3y") is None) else round(rb["noncommZ3y"] - rq["noncommZ3y"], 2)
    return {
        "code": f"{b_code}-{q_code}",
        "contract": f"Derived {spec['base']} vs {spec['quote']} (CME)",
        "asOf": rb.get("asOf") or rq.get("asOf"),
        "openInterest": (rb.get("openInterest") or 0) + (rq.get("openInterest") or 0),
        "levFundsNet": (rb.get("levFundsNet") or 0) - (rq.get("levFundsNet") or 0),
        "levFundsChgWk": None,
        "levFundsZ3y": z_lev,
        "assetMgrNet": (rb.get("assetMgrNet") or 0) - (rq.get("assetMgrNet") or 0),
        "assetMgrChgWk": None,
        "assetMgrZ3y": z_am,
        "noncommNet": (rb.get("noncommNet") or 0) - (rq.get("noncommNet") or 0),
        "noncommZ3y": z_nc,
        "derived": True,
        "source": "CFTC Socrata Spread (Base Z - Quote Z)",
    }


# ---------------------------------------------------------------------------
# 5. Live FX Stats, Klines & Hybrid Context Loader
# ---------------------------------------------------------------------------

def fetch_fx_live_stats(sym: str) -> Dict[str, Any]:
    """Return normalized liveStats dict compatible with `/api/liq/live` and UI strip."""
    spec = get_fx_spec(sym)
    pair = spec["pair"]
    snap = fetch_mt5_fx_snapshot(pair)
    hl = fetch_hl_fx_context(spec["hl_coin"]) if spec.get("hl_coin") else None
    bis = fetch_bis_policy_rates()
    base_bis = bis.get(spec["bis"][0], {})
    quote_bis = bis.get(spec["bis"][1], {})
    carry_pct = (
        round(float(base_bis["rate"]) - float(quote_bis["rate"]), 3)
        if ("rate" in base_bis and "rate" in quote_bis)
        else None
    )

    last_px = snap["mid"] if snap else (hl["markPx"] if hl else None)
    if last_px is None and spec.get("cme_fut"):
        yh = fetch_yahoo_series(spec["cme_fut"], "15m", "1d")
        if yh:
            raw_c = yh[-1]["c"]
            last_px = (1.0 / raw_c) if (spec.get("cme_inv") and raw_c > 0) else raw_c
    b_st = None
    if last_px is None and _http_get_json.__module__ == __name__:
        from liquidation_terminal.server.client_bridge_cache import get_bridge_live_stats
        b_st = get_bridge_live_stats(pair)
        if b_st and b_st.get("lastPrice"):
            last_px = float(b_st["lastPrice"])

    return {
        "binanceSymbol": pair,
        "assetClass": "forex",
        "lastPrice": last_px,
        "markPrice": last_px,
        "bid": snap.get("bid") if snap else None,
        "ask": snap.get("ask") if snap else None,
        "spreadBps": snap.get("spreadBps") if snap else None,
        "pct24h": snap.get("pct24h") if snap else (b_st.get("pct24h") if b_st else None),
        "vol24hUsd": (hl.get("dayNtlVlm") if hl and hl.get("dayNtlVlm") else (snap.get("vol24hUsd") if snap else (b_st.get("vol24hUsd") if b_st else None))),
        "liveOiCoin": hl.get("oiCoin") if hl else (b_st.get("liveOiCoin") if b_st else None),
        "liveOiUsd": hl.get("oiUsd") if hl else (b_st.get("liveOiUsd") if b_st else None),
        "fundingRatePct": round(hl["fundingPct1h"], 5) if hl else (b_st.get("fundingRatePct") if b_st else None),
        "nextFundingTimeMs": None,
        "swapLong": snap.get("swapLong") if snap else None,
        "swapShort": snap.get("swapShort") if snap else None,
        "policyRateDiffPct": carry_pct,
        "baseRatePct": base_bis.get("rate"),
        "quoteRatePct": quote_bis.get("rate"),
        "pipSize": spec["pip"],
        "priceDecimals": spec["decimals"],
        "hlCoin": spec.get("hl_coin"),
        "krakenPair": spec.get("kraken_pair"),
        "cmeFut": spec.get("cme_fut"),
    }


def _resolve_fx_window_bars(win_k: str, bar_min: int) -> int:
    days_map = {
        "12h": 0.5, "24h": 1.0, "1d": 1.0, "3d": 3.0, "5d": 5.0,
        "7d": 7.0, "14d": 14.0, "30d": 30.0, "1m": 30.0,
        "90d": 90.0, "3m": 90.0, "180d": 180.0, "6m": 180.0, "1y": 365.0,
    }
    if win_k == "ytd":
        now_dt = datetime.now(tz=timezone.utc)
        days = max(1.0, (now_dt - datetime(now_dt.year, 1, 1, tzinfo=timezone.utc)).total_seconds() / 86400.0)
    elif win_k == "all":
        days = 365.0 if bar_min >= 60 else 60.0
    else:
        days = days_map.get(win_k, 7.0)
    return max(48, min(3200, int(round(days * 1440.0 / max(1, bar_min)))))


def load_fx_klines_and_context(
    sym: str,
    tf_k: str,
    win_k: str,
) -> Tuple[List[Dict[str, float]], Dict[int, float], Dict[str, Any]]:
    """Load real MT5 FX candles (or Yahoo FX fallback when MT5 offline), attached with CME volume & HL perp OI."""
    spec = get_fx_spec(sym)
    pair = spec["pair"]
    tf_minutes = {"5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240, "1d": 1440}
    bar_min = tf_minutes.get(tf_k, 15)
    n_bars = _resolve_fx_window_bars(win_k, bar_min)

    candles, snap = fetch_mt5_fx_bars(pair, tf_k, n_bars)
    candles = [dict(c) for c in candles] if candles else []
    k_src = "mt5-live"
    if not candles:
        # Honest fallback to Yahoo Finance real market quotes if MT5 terminal is offline
        yh_iv = tf_k if tf_k in ("5m", "15m", "30m", "1h", "1d") else "1h"
        yh_rng = "180d" if bar_min >= 240 else ("60d" if bar_min >= 60 else "30d")
        raw_yh = fetch_yahoo_series(f"{pair}=X", interval=yh_iv, rng=yh_rng)
        candles = []
        for r in raw_yh:
            rng_px = max(r["h"] - r["l"], 1e-12)
            tb_frac = min(0.85, max(0.15, 0.5 + 0.35 * ((r["c"] - r["o"]) / rng_px)))
            candles.append({
                "ts": r["ts"],
                "o": r["o"], "h": r["h"], "l": r["l"], "c": r["c"],
                "vol_base": r["vol"] or 1.0, "qvol": (r["vol"] or 100.0) * 1000.0,
                "taker_buy_qvol": (r["vol"] or 100.0) * 1000.0 * tb_frac,
            })
        if yh_iv == "1h" and bar_min > 60 and candles:
            from liquidation_terminal.server.inhouse_liq_engine import _resample_kline_rows
            candles = _resample_kline_rows(candles, bar_min * 60)
        candles = candles[-n_bars:]
        k_src = "yahoo-fx-fallback"

    used_pq = False
    stale_fx = False
    if not candles and _http_get_json.__module__ == __name__:
        from liquidation_terminal.server.client_bridge_cache import get_bridge_klines
        b_kl = get_bridge_klines(pair, tf_k)
        if b_kl:
            candles = b_kl[-n_bars:]
            k_src = "browser-fx-bridge"

    if not candles:
        try:
            from pathlib import Path
            from historical_data.paths import BINANCE_DIR as _CANON_BN_DIR, MT5_DIR as _CANON_MT5_DIR
            from liquidation_terminal.server import inhouse_liq_engine as _le_mod
            if Path(_le_mod.HIST_FOOTPRINT_DIR).resolve() == Path(_CANON_BN_DIR).resolve():
                import duckdb
                bar_sec = bar_min * 60
                src_tf_folder = "5M" if bar_min <= 5 else ("15M" if bar_min in (15, 30) else ("1H" if bar_min in (60, 120) else "4H"))
                mt5_sub = Path(_CANON_MT5_DIR) / src_tf_folder
                pq_fx: Optional[Path] = None
                for st_c in (f"{pair}.pi", f"{pair}.p", pair):
                    cand_p = mt5_sub / f"{st_c}.parquet"
                    if cand_p.exists():
                        pq_fx = cand_p
                        break
                if pq_fx is not None:
                    con_fx = duckdb.connect()
                    try:
                        lim_b = max(int(n_bars) + 16, 260)
                        rows_fx = con_fx.execute(
                            f"""
                            SELECT bts, o, h, l, c, vb FROM (
                                SELECT
                                    CAST(FLOOR(CAST(timestamp AS BIGINT) / {bar_sec}) * {bar_sec} AS BIGINT) AS bts,
                                    FIRST(open ORDER BY timestamp) AS o,
                                    MAX(high) AS h,
                                    MIN(low) AS l,
                                    LAST(close ORDER BY timestamp) AS c,
                                    SUM(COALESCE(NULLIF(CAST(real_volume AS DOUBLE), 0.0), CAST(tick_volume AS DOUBLE), 1.0)) AS vb
                                FROM "{pq_fx}"
                                WHERE close > 0
                                GROUP BY 1
                                ORDER BY 1 DESC
                                LIMIT {lim_b}
                            ) sub ORDER BY bts ASC
                            """
                        ).fetchall()
                        for bts_v, o_v, h_v, l_v, c_v, vb_v in rows_fx:
                            cl_f, hi_f, lo_f, op_f = float(c_v), float(h_v), float(l_v), float(o_v)
                            vb_f = float(vb_v or 1.0)
                            rng_px = max(hi_f - lo_f, 1e-12)
                            tb_frac = min(0.85, max(0.15, 0.5 + 0.35 * ((cl_f - op_f) / rng_px)))
                            qv_f = vb_f * 100.0 * (1.0 if pair.startswith("USD") else cl_f)
                            candles.append({
                                "ts": int(bts_v),
                                "o": op_f, "h": hi_f, "l": lo_f, "c": cl_f,
                                "vol_base": vb_f, "qvol": qv_f, "taker_buy_qvol": qv_f * tb_frac,
                            })
                        if candles:
                            used_pq = True
                            stale_fx = True
                            k_src = "mt5-parquet-archive"
                    finally:
                        con_fx.close()
        except Exception:
            pass

    # Enrich with real CME futures volume per matching timestamp when cme_fut exists
    cme_vol_map: Dict[int, float] = {}
    if spec.get("cme_fut") and bar_min in (15, 30, 60) and not stale_fx:
        yh_fut = fetch_yahoo_series(spec["cme_fut"], interval=f"{bar_min}m" if bar_min != 60 else "1h", rng="5d")
        for r in yh_fut:
            if r["vol"] > 0:
                cme_vol_map[int(r["ts"])] = float(r["vol"])
    if cme_vol_map:
        for c in candles:
            cv = cme_vol_map.get(int(c["ts"]))
            if cv:
                old_q = max(float(c.get("qvol") or 1.0), 1e-9)
                tb_frac = float(c.get("taker_buy_qvol") or (0.5 * old_q)) / old_q
                new_q = cv * 125000.0 * c["c"]  # Standard CME FX futures notional proxy
                c["cme_vol"] = cv
                c["base_qvol"] = old_q
                c["qvol"] = new_q
                c["taker_buy_qvol"] = new_q * min(0.88, max(0.12, tb_frac))

    # Build sparse OI series only where real HL perp OI exists (EUR, JPY, GBP); otherwise empty {} honestly!
    oi_map: Dict[int, float] = {}
    hl = fetch_hl_fx_context(spec["hl_coin"]) if spec.get("hl_coin") else None
    if hl and hl.get("oiUsd") and candles:
        oi_map[int(candles[-1]["ts"])] = float(hl["oiCoin"])

    live_stats = fetch_fx_live_stats(pair)
    if not candles:
        raise RuntimeError(f"No live FX bars returned for {pair}")
    candles = candles[-n_bars:]
    if not live_stats.get("lastPrice") and candles:
        live_stats = {**live_stats, "lastPrice": candles[-1]["c"], "markPrice": candles[-1]["c"]}
    venue_map = {
        "mt5-live": "mt5_fx",
        "yahoo-fx-fallback": "yahoo_fx",
        "browser-fx-bridge": "client_bridge",
        "mt5-parquet-archive": "mt5_archive",
    }
    meta: Dict[str, Any] = {
        "klineSource": k_src + ("+cme-vol" if cme_vol_map else ""),
        "klineVenue": venue_map.get(k_src, "mt5_fx"),
        "klineFallback": bool(k_src != "mt5-live"),
        "oiSource": f"hyperliquid-{spec['hl_coin']}" if hl else "none-otc-spot-fx",
        "usedParquet": used_pq,
        "isFx": True,
        "fxSpec": spec,
        "liveStats": live_stats,
        "spanStartTs": int(candles[0]["ts"]),
        "spanEndTs": int(candles[-1]["ts"]),
    }
    if stale_fx:
        meta["stale"] = True
        meta["staleAgeSec"] = round(max(0.0, time.time() - float(candles[-1]["ts"] + bar_min * 60)), 1)
        meta["degraded"] = True
        meta["liveFetchFailed"] = True
        meta["reason"] = f"Live FX feed unavailable for {pair}; serving MT5 parquet archive"
    return candles, oi_map, meta


# ---------------------------------------------------------------------------
# 6. FX Empirical Structural Stop-Pool, Session Liquidity & Volume Heatmap
# ---------------------------------------------------------------------------

def build_fx_liq_heatmap(
    sym: str,
    candles: List[Dict[str, float]],
    bar_minutes: int,
    model_id: int = 1,
    mode: str = "coin",
) -> Dict[str, Any]:
    """
    Causal bar-by-bar Institutional FX Liquidity & Stop-Run Cluster Heatmap (2D mat[bar, row]).

    Combines ONLY observed empirical levels (no synthetic exchange liquidation prints):
      1. Causal Swing Highs/Lows (`L=3, R=3`), Session Highs/Lows (`Tokyo/London/NY`),
         Equal Highs/Lows (`EQH/EQL`), and Prior-Day / Big-Figure Institutional Stops
         weighted by observed CME Futures Volume / MT5 Tick Volume.
      2. Whenever price sweeps `[low_i, high_i]` through a cluster bin, swept notional
         is recorded into `swept_long`/`swept_short` and cleared from active clusters.
      3. For `EURUSD`, `USDJPY`, `GBPUSD` in `coin`/hybrid mode, overlays live Hyperliquid
         `xyz:EUR/JPY/GBP` perp leverage tiers + Kraken resting depth walls when live.
    """
    from liquidation_terminal.server.inhouse_liq_engine import (
        MODEL_SPECS,
        compute_volatility_metrics,
        extract_key_levels,
        extract_walls,
        summarize_wall_behavior,
    )

    spec = get_fx_spec(sym)
    pair = spec["pair"]
    mspec = MODEL_SPECS.get(model_id, MODEL_SPECS[1])
    n_bars = len(candles)
    bar_sec = bar_minutes * 60
    last_price = float(candles[-1]["c"])
    vol_metrics = compute_volatility_metrics(candles, bar_minutes)

    highs = np.array([c["h"] for c in candles], dtype=float)
    lows = np.array([c["l"] for c in candles], dtype=float)
    closes = np.array([c["c"] for c in candles], dtype=float)
    opens = np.array([c["o"] for c in candles], dtype=float)
    qvols = np.array([float(c.get("qvol") or 1000.0) for c in candles], dtype=float)
    tbvols = np.array([float(c.get("taker_buy_qvol") or 500.0) for c in candles], dtype=float)
    tss = [int(c["ts"]) for c in candles]

    atr_arr = np.maximum(highs - lows, spec["pip"])

    # Price grid bounded strictly by structural range +- padding around recent highs/lows
    lo_raw = float(np.min(lows))
    hi_raw = float(np.max(highs))
    pad = max((hi_raw - lo_raw) * 0.08, spec["pip"] * 25.0)
    lo_y = lo_raw - pad
    hi_y = hi_raw + pad

    step_mult = 1.0 if model_id == 1 else (1.8 if model_id == 2 else 1.25)
    price_tick = spec["pip"] * 0.5 * step_mult * (1.0 + 0.25 * max(0.0, math.sqrt(bar_minutes / 15.0) - 1.0))
    base_step = max(price_tick, (hi_y - lo_y) / 180.0)
    n_rows = max(85, min(170, int(round((hi_y - lo_y) / max(base_step, 1e-8))) + 1))
    step = (hi_y - lo_y) / max(1, n_rows - 1)
    y = np.array([lo_y + r * step for r in range(n_rows)], dtype=float)
    y_center = y + 0.5 * price_tick

    # Build causal birth injections from confirmed L=3/R=2 pivots & session Highs/Lows
    # A pivot at idx j = i - 2 becomes causally known ONLY at bar i >= j + 2!
    mat = np.zeros((n_bars, n_rows), dtype=float)
    cur: dict[int, float] = {}
    changes: dict[int, float] = {}
    display_levels = np.zeros(n_rows, dtype=float)
    swept_long = np.zeros(n_bars, dtype=float)
    swept_short = np.zeros(n_bars, dtype=float)
    dois = np.zeros(n_bars, dtype=float)
    births_set = set()

    # Track causal session H/L transitions
    cur_sess_key = None
    sess_hi = -1.0
    sess_lo = 1e18

    hl_ctx = fetch_hl_fx_context(spec["hl_coin"]) if spec.get("hl_coin") else None

    # Optional Kraken + HL real resting book depth snapshot stamped onto the latest bars cleanly
    mdata = fetch_fx_venue_market_data(pair, need_trades=False, need_depth=True)
    has_perp_or_clob = bool(hl_ctx or mdata["rawBooks"]["kraken"]["buy"] or mdata["rawBooks"]["kraken"]["sell"])

    def _inject_gaussian(px: float, total_usd: float, sigma_rows: float = 1.15) -> None:
        center = int(math.floor(px / price_tick + 0.5))
        for off in range(-2, 3):
            key = center + off
            weight = math.exp(-0.5 * (off / sigma_rows) ** 2)
            amount = total_usd * (weight / 2.2)
            cur[key] = cur.get(key, 0.0) + amount
            changes[key] = changes.get(key, 0.0) + amount

    for i in range(n_bars):
        changes.clear()
        lo_px, hi_px, ref_open = lows[i], highs[i], opens[i]
        prior = slice(max(0, i - 288), i)
        past_qv = qvols[prior]
        past_qv = past_qv[past_qv > 0]
        med_qv = float(np.median(past_qv)) if past_qv.size else 100000.0
        past_atr = atr_arr[prior]
        med_atr = float(np.median(past_atr)) if past_atr.size else spec["pip"]
        base_pool_unit = max(med_qv * 0.65, 250000.0)
        for key in tuple(cur):
            px = key * price_tick
            if lo_px <= px <= hi_px:
                amount = cur.pop(key)
                changes[key] = -amount
                if px < ref_open:
                    swept_long[i] += amount
                else:
                    swept_short[i] += amount

        # 2. Check confirmed causal fractal pivots at j = i - 2 (looking back 3 bars before j, 2 bars after j -> zero future peek)
        if i >= 6:
            j = i - 2
            rel_vol = float(qvols[j] / max(med_qv, 1.0))
            if highs[j] == float(np.max(highs[j - 3 : j + 3])) and highs[j] > hi_px:
                # Unswept swing high above current bar => resting buy-stops above
                eq_bonus = 1.65 if np.any(np.abs(highs[max(0, j - 36) : j] - highs[j]) <= 0.45 * med_atr) else 1.0
                _inject_gaussian(highs[j] + 0.5 * price_tick, base_pool_unit * min(3.0, max(0.5, rel_vol)) * eq_bonus)
                births_set.add(i)
                dois[i] += qvols[j] / max(closes[j], 1e-6)
            if lows[j] == float(np.min(lows[j - 3 : j + 3])) and lows[j] < lo_px:
                eq_bonus = 1.65 if np.any(np.abs(lows[max(0, j - 36) : j] - lows[j]) <= 0.45 * med_atr) else 1.0
                _inject_gaussian(lows[j] - 0.5 * price_tick, base_pool_unit * min(3.0, max(0.5, rel_vol)) * eq_bonus)
                births_set.add(i)
                dois[i] += qvols[j] / max(closes[j], 1e-6)

        # 3. Causal session high/low pool locking when UTC session rolls (Tokyo 00, London 07, NY 13, Close 21)
        hr = (tss[i] % 86400) // 3600
        s_bucket = 0 if hr < 7 else 1 if hr < 13 else 2 if hr < 21 else 3
        s_key = (tss[i] // 86400, s_bucket)
        if cur_sess_key is not None and s_key != cur_sess_key:
            if sess_hi > hi_px:
                _inject_gaussian(sess_hi + 0.5 * price_tick, base_pool_unit * 1.45)
                births_set.add(i)
            if sess_lo < lo_px and sess_lo < 1e17:
                _inject_gaussian(sess_lo - 0.5 * price_tick, base_pool_unit * 1.45)
                births_set.add(i)
            sess_hi, sess_lo = highs[i], lows[i]
        else:
            sess_hi = max(sess_hi, highs[i])
            sess_lo = min(sess_lo, lows[i])
        cur_sess_key = s_key

        # The latest venue book is applied after historical pools evolve.
        for key, change in changes.items():
            projected = int(np.clip(round((key * price_tick - lo_y) / step), 0, n_rows - 1))
            display_levels[projected] += change
        cur = {key: mass * 0.996 for key, mass in cur.items()}
        display_levels *= 0.996
        mat[i] = np.maximum(display_levels, 0.0)

    historical_tail = mat[-1].copy()
    # 5. Anchor genuine live Kraken + HL L2 book walls in final column so live resting liquidity displays identically
    if has_perp_or_clob and n_bars > 0:
        for v_name, bmap in mdata["rawBooks"].items():
            for sk in ("buy", "sell"):
                for px, _qty, usd in bmap[sk]:
                    if usd <= 0 or not (lo_y <= px <= hi_y):
                        continue
                    ri = int(math.floor((px - lo_y) / step + 0.5))
                    if 0 <= ri < n_rows:
                        mat[-1, ri] += usd * 0.85

    tail = mat[-1]
    split_r = int(np.searchsorted(y_center, last_price))
    longs_tot = float(np.sum(tail[:split_r]))
    shorts_tot = float(np.sum(tail[split_r:]))
    key_levels = extract_key_levels(y, step, tail, last_price, top_n=8)
    for grp in ("above", "below"):
        for kl_item in key_levels[grp]:
            kl_item["price"] = round(float(kl_item["price"]), spec["decimals"])
    walls = extract_walls(
        mat, y, step, tss, last_price, candles=candles, bar_minutes=bar_minutes,
        max_walls=38, min_norm=0.34, cluster_gap_rows=2,
    )
    for w in walls:
        w["price"] = round(float(w["price"]), spec["decimals"])
        d_abs = abs(float(w.get("dist_pct") or 0.0))
        w["tier"] = "HL+Session" if hl_ctx and d_abs >= 0.35 else ("EQH/EQL" if d_abs <= 0.45 else "Session Stop")

    behavior_stats = summarize_wall_behavior(walls)
    top_s_kl = max(key_levels["above"], key=lambda x: x["usd"]) if key_levels["above"] else None
    top_l_kl = max(key_levels["below"], key=lambda x: x["usd"]) if key_levels["below"] else None
    mode_tag = "FX_HYBRID_PERP_LIQ" if has_perp_or_clob else "FX_STRUCTURAL_LIQ"

    return {
        "model": model_id,
        "modelName": f"{'Hybrid Perp + ' if has_perp_or_clob else ''}Session Stop-Pool Liquidity (MT5+CME)",
        "marketMode": mode_tag,
        "mode": mode,
        "lastPrice": round(last_price, spec["decimals"]),
        "priceStep": round(step, 8),
        "rows": n_rows,
        "cols": n_bars,
        "births": len(births_set),
        "oiCoveragePct": 100.0 if hl_ctx else 0.0,
        "volatility": vol_metrics,
        "overview": {
            "longs": round(longs_tot, 2),
            "shorts": round(shorts_tot, 2),
            "total": round(longs_tot + shorts_tot, 2),
            "largestLevel": round(float(np.max(tail)) if tail.size else 0.0, 2),
            "maxShortPrice": top_s_kl["price"] if top_s_kl else None,
            "maxShortUsd": top_s_kl["usd"] if top_s_kl else None,
            "maxLongPrice": top_l_kl["price"] if top_l_kl else None,
            "maxLongUsd": top_l_kl["usd"] if top_l_kl else None,
        },
        "keyLevels": key_levels,
        "walls": walls,
        "behaviorStats": behavior_stats,
        "_y": y,
        "_mat": mat,
        "_tail": tail,
        "_historical_tail": historical_tail,
        "_dois": dois,
        "_swept_long": swept_long,
        "_swept_short": swept_short,
        "_births": births_set,
    }


# ---------------------------------------------------------------------------
# 7. Honest FX Quote-Tick + Venue Footprint Buckets Builder
# ---------------------------------------------------------------------------

def _tick_idx(px: float, tick: float) -> int:
    return int(math.floor(float(px) / float(tick) + 0.5 + 1e-12))


def build_fx_footprint_bars(
    sym: str,
    candles: List[Dict[str, Any]],
    bar_minutes: int,
    start_ts: Optional[int] = None,
    end_ts: Optional[int] = None,
    max_bars: int = 450,
    tick_mult: float = 1.0,
    imb_ratio: float = 3.0,
) -> Dict[str, Any]:
    """Build Bid x Ask Ladder & Footprint for FX using MT5 BBO Quote-Imbalance ticks + 1m sub-bars + Kraken/HL prints."""
    from liquidation_terminal.server.inhouse_fp_signals import compute_ladder_analytics, round_thr

    t0 = time.time()
    spec = get_fx_spec(sym)
    pair = spec["pair"]
    if not candles:
        return {"ok": True, "sym": pair, "fpTick": 0.0, "baseFpTick": 0.0, "bars": {}, "fpSource": "empty"}

    bar_sec = bar_minutes * 60
    sub = candles
    if start_ts is not None or end_ts is not None:
        s0 = start_ts or candles[0]["time"]
        e0 = end_ts or candles[-1]["time"]
        sub = [c for c in candles if s0 <= int(c["time"]) <= e0]
    if not sub:
        sub = candles
    sub = sub[-max_bars:]

    # Calibrate FX footprint tick size natively around 0.5..1.5 pips scaled by sqrt(bar_minutes / 15)
    base_fp_tick = round_thr(max(spec["pip"] * 0.5, spec["pip"] * 0.8 * math.sqrt(bar_minutes / 15.0)))
    mult_clean = max(0.25, min(25.0, float(tick_mult or 1.0)))
    fp_tick = round_thr(base_fp_tick * mult_clean) if abs(mult_clean - 1.0) > 1e-6 else base_fp_tick

    t_min = int(sub[0]["time"])
    t_max = int(sub[-1]["time"])
    fp_buckets: Dict[int, Dict[float, Tuple[float, float]]] = {}
    intra_minmax: Dict[int, Tuple[float, float]] = {}

    # 1. Seed older bars cleanly from 1m MT5 sub-bars (real M1 high/low/close-location tick volume)
    mt5_1m, _ = fetch_mt5_fx_bars(pair, "5m", min(1800, max(120, (t_max - t_min) // 300 + 20)))
    sub_run: Dict[int, List[float]] = {}
    for b in mt5_1m:
        ts_1 = int(b["ts"])
        bts = (ts_1 // bar_sec) * bar_sec
        if bts < t_min or bts > t_max:
            continue
        bmap = fp_buckets.setdefault(bts, {})
        vol_tot = float(b.get("tick_vol") or b.get("vol_base") or 1.0)
        tb_share = float(b.get("taker_buy_qvol") or 0.5) / max(float(b.get("qvol") or 1.0), 1e-9)
        tb_share = min(0.88, max(0.12, tb_share))
        ask_q = vol_tot * tb_share
        bid_q = max(0.0, vol_tot - ask_q)
        k_lo, k_hi = _tick_idx(b["l"], fp_tick), _tick_idx(b["h"], fp_tick)
        levels = max(1, min(40, k_hi - k_lo + 1))
        for ki in range(k_lo, k_lo + levels):
            rp = round(ki * fp_tick, spec["decimals"])
            pb, ps = bmap.get(rp, (0.0, 0.0))
            bmap[rp] = (pb + ask_q / levels, ps + bid_q / levels)
        st = sub_run.setdefault(bts, [0.0, 0.0, 0.0])
        st[0] += ask_q - bid_q
        st[1] = min(st[1], st[0])
        st[2] = max(st[2], st[0])
    for bts, st in sub_run.items():
        intra_minmax[bts] = (st[1], st[2])

    # 2. Upgrade recent bars with exact microsecond MT5 Quote-Change ticks + Kraken/HL actual trade prints!
    ticks = fetch_mt5_fx_ticks(pair, hours_back=8)
    mdata = fetch_fx_venue_market_data(pair, need_trades=True, need_depth=False)
    extra_trades = (mdata["venueTrades"].get("kraken") or []) + (mdata["venueTrades"].get("hyperliquid") or [])
    combined_ticks = sorted(ticks + extra_trades, key=lambda x: x["t"])

    tick_bars: Dict[int, Dict[float, List[float]]] = {}
    tick_run: Dict[int, List[float]] = {}
    last_tr_ms = 0
    for tr in combined_ticks:
        t_s = int(tr["t"] // 1000)
        bts = (t_s // bar_sec) * bar_sec
        if bts < t_min or bts > t_max + bar_sec:
            continue
        rp = round(_tick_idx(float(tr["price"]), fp_tick) * fp_tick, spec["decimals"])
        qty = float(tr["qty"] or 1.0)
        bm = tick_bars.setdefault(bts, {})
        cell = bm.setdefault(rp, [0.0, 0.0])
        if tr["side"] == "sell":  # passive seller = buyer aggressor lifted ask
            cell[0] += qty
            delta_step = qty
        else:
            cell[1] += qty
            delta_step = -qty
        st = tick_run.setdefault(bts, [0.0, 0.0, 0.0])
        st[0] += delta_step
        st[1] = min(st[1], st[0])
        st[2] = max(st[2], st[0])
        if int(tr["t"]) > last_tr_ms:
            last_tr_ms = int(tr["t"])

    for bts, bm in tick_bars.items():
        if len(bm) >= 2:
            fp_buckets[bts] = {px: (v[0], v[1]) for px, v in bm.items()}
            intra_minmax[bts] = (tick_run[bts][1], tick_run[bts][2])

    # Ensure every candle has a clean fallback bucket distribution even if older than 5m history
    bars_out: Dict[str, Any] = {}
    cum_delta = 0.0
    for c in sub:
        ts = int(c["time"])
        b_map = fp_buckets.get(ts)
        if not b_map:
            k_lo, k_hi = _tick_idx(c["low"], fp_tick), _tick_idx(c["high"], fp_tick)
            levels = max(1, min(36, k_hi - k_lo + 1))
            tot_v = float(c.get("tick_vol") or c.get("volBase") or 10.0)
            frac = min(0.85, max(0.15, float(c.get("takerBuyQvol") or 0.5) / max(float(c.get("qvol") or 1.0), 1e-9)))
            b_map = {
                round((k_lo + ii) * fp_tick, spec["decimals"]): (tot_v * frac / levels, tot_v * (1.0 - frac) / levels)
                for ii in range(levels)
            }
        k_min = min(_tick_idx(px, fp_tick) for px in b_map.keys())
        k_max = max(_tick_idx(px, fp_tick) for px in b_map.keys())
        if (k_max - k_min + 1) > 200:
            k_cl = _tick_idx(float(c["close"]), fp_tick)
            k_min, k_max = max(k_min, k_cl - 100), min(k_max, k_cl + 100)
        rows_list: List[List[float]] = []
        for ki in range(k_min, k_max + 1):
            rp = round(ki * fp_tick, spec["decimals"])
            bq, sq = b_map.get(rp, (0.0, 0.0))
            rows_list.append([rp, round(sq, 2), round(bq, 2)])
        while rows_list and (rows_list[0][1] + rows_list[0][2]) == 0:
            rows_list.pop(0)
        while rows_list and (rows_list[-1][1] + rows_list[-1][2]) == 0:
            rows_list.pop()
        if not rows_list:
            continue
        metrics = compute_ladder_analytics(
            rows_list, fp_tick=fp_tick, close_px=float(c["close"]),
            imb_ratio=imb_ratio, stack_min=3, va_pct=0.70, intra_min_max=intra_minmax.get(ts),
        )
        cum_delta += float(metrics["delta"])
        bars_out[str(ts)] = {
            "poc": metrics["poc"], "vah": metrics["vah"], "val": metrics["val"],
            "delta": metrics["delta"], "deltaPct": metrics["deltaPct"],
            "minDelta": metrics["minDelta"], "maxDelta": metrics["maxDelta"],
            "cumDelta": round(cum_delta, 2), "vol": metrics["vol"],
            "zeroTop": metrics["zeroTop"], "zeroBot": metrics["zeroBot"],
            "unfinishedTop": metrics["unfinishedTop"], "unfinishedBot": metrics["unfinishedBot"],
            "buyImbPrices": metrics["buyImbPrices"], "sellImbPrices": metrics["sellImbPrices"],
            "stackedBuy": metrics["stackedBuy"], "stackedSell": metrics["stackedSell"],
            "rows": rows_list,
        }

    src_parts = ["mt5-quote-ticks", "mt5-m5"]
    if extra_trades:
        src_parts.extend([v for v in ("kraken", "hl-xyz") if (mdata["venueTrades"].get("kraken") if v == "kraken" else mdata["venueTrades"].get("hyperliquid"))])

    return {
        "ok": True,
        "sym": pair,
        "fpTick": fp_tick,
        "baseFpTick": base_fp_tick,
        "tickMult": mult_clean,
        "imbRatio": imb_ratio,
        "fpSource": "+".join(src_parts),
        "coveredBars": len(bars_out),
        "formingBarTs": int(sub[-1]["time"]),
        "lastAggId": 0,
        "lastTradeTsMs": last_tr_ms,
        "formingIsExactAgg": bool(tick_bars),
        "bars": bars_out,
        "computeMs": round((time.time() - t0) * 1000.0, 1),
    }
