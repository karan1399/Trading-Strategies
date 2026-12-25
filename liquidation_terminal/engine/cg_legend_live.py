"""Live CoinGlass Legend `<CoinGlass> Aggregated Liquidations` overlay cache.

Fetches CoinGlass's exact multi-exchange `#aggregated_liq_kline` stream
(`[ts, short_liq_usd, long_liq_usd]`) with thread-safe TTL caching, cumulative
closed-bar retention, error cooldowns, and multi-venue (`Binance + OKX +
Bybit + Gate #liq_kline`) Tier-2 backup so `:3057` charts and Z2 scanners achieve
100% CoinGlass Legend parity on live/trailing windows.
"""
from __future__ import annotations

import importlib.util
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

REPO_ROOT = Path(__file__).resolve().parents[2]
_CG_CLIENT_PATH = REPO_ROOT / "scripts" / "cg_client.py"

_TF_MAP: dict[str, str] = {
    "5m": "m5",
    "m5": "m5",
    "15m": "m15",
    "m15": "m15",
    "30m": "m30",
    "m30": "m30",
    "1h": "h1",
    "h1": "h1",
    "4h": "h4",
    "h4": "h4",
    "1d": "d1",
    "d1": "d1",
}

_FX_BASES = frozenset((
    "EURUSD", "GBPUSD", "USDJPY", "USDCHF", "USDCAD", "AUDUSD", "NZDUSD",
    "EURJPY", "GBPJPY", "EURGBP", "EURAUD", "EURCHF", "AUDJPY", "CADJPY",
    "CHFJPY", "NZDJPY", "AUDCAD", "AUDNZD", "GBPAUD", "GBPCAD", "GBPCHF",
    "USDCNH", "USDHKD", "USDMXN", "USDSGD", "EURCAD", "CADCHF",
))

_CACHE_LOCK = threading.Lock()
_LIQ_CACHE: dict[tuple[str, str], tuple[float, dict[int, tuple[float, float]]]] = {}
_ERR_UNTIL: dict[tuple[str, str], float] = {}
_INFLIGHT_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_CLIENT_MOD: Any = None


def _get_cg_client() -> Any:
    global _CLIENT_MOD
    if _CLIENT_MOD is not None:
        return _CLIENT_MOD
    if not _CG_CLIENT_PATH.is_file():
        return None
    spec = importlib.util.spec_from_file_location("cg_client_runtime", str(_CG_CLIENT_PATH))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _CLIENT_MOD = mod
    return mod


def resolve_cg_agg_symbol(sym: str, binance_sym: str | None = None) -> str | None:
    """Resolve CoinGlass Binance pair token (`BTCUSDT`, `XAUUSDT`, etc.), None for pure FX."""
    s_u = str(sym or "").upper().strip()
    if not s_u or s_u in _FX_BASES:
        return None
    if len(s_u) == 6 and s_u[:3] in {"EUR", "GBP", "AUD", "NZD", "USD", "CAD", "CHF", "JPY"} and s_u[3:] in {"EUR", "GBP", "AUD", "NZD", "USD", "CAD", "CHF", "JPY", "CNH"}:
        return None
    bsym = str(binance_sym or "").upper().strip()
    if bsym and (bsym.endswith("USDT") or bsym.endswith("USDC")):
        return bsym
    if s_u.endswith("USDT"):
        return s_u
    return f"{s_u}USDT"


def _parse_liq_rows(rows: Any) -> dict[int, tuple[float, float]]:
    """Parse CoinGlass `[ts, short_liq_usd, long_liq_usd]` rows into `{ts: (long, short)}`."""
    out: dict[int, tuple[float, float]] = {}
    if not isinstance(rows, list):
        return out
    for r in rows:
        if not isinstance(r, (list, tuple)) or len(r) < 3 or r[0] is None:
            continue
        try:
            ts = int(float(r[0]))
            if ts > 10_000_000_000:
                ts //= 1000
            short_usd = max(0.0, float(r[1] or 0.0))
            long_usd = max(0.0, float(r[2] or 0.0))
            out[ts] = (long_usd, short_usd)
        except (TypeError, ValueError):
            continue
    return out


def _fetch_cg_kline_stream(
    cg_mod: Any,
    symbol_tag: str,
    cg_tf: str,
    *,
    timeout: int = 12,
) -> dict[int, tuple[float, float]]:
    url = (
        f"https://fapi.coinglass.com/api/v2/kline"
        f"?symbol={symbol_tag.replace('#', '%23')}&interval={cg_tf}&minLimit=false"
    )
    now_ms = int(time.time() * 1000)
    status, hdrs, body = cg_mod.cg_get(url, timeout=timeout)
    if status != 200:
        return {}
    dec = cg_mod.decrypt_response(hdrs, body, str(now_ms), url)
    rows = dec.get("data") if isinstance(dec, dict) else dec
    return _parse_liq_rows(rows)


def _fetch_tier2_multi_venue(
    cg_mod: Any,
    pair: str,
    cg_tf: str,
) -> dict[int, tuple[float, float]]:
    """Fallback sum across individual exchange `#liq_kline` streams when `#aggregated_liq_kline` is absent."""
    base = pair[:-4] if pair.endswith("USDT") else pair
    venue_tags = [
        f"Binance_{pair}#liq_kline",
        f"OKX_{base}-USDT-SWAP#liq_kline",
        f"Bybit_{'XAUTUSDT' if base == 'XAU' else pair}#liq_kline",
        f"Gate_{'XAUT_USDT' if base == 'XAU' else base + '_USDT'}#liq_kline",
    ]
    merged: dict[int, list[float]] = {}
    hits = 0
    for tag in venue_tags:
        try:
            sub = _fetch_cg_kline_stream(cg_mod, tag, cg_tf, timeout=8)
            if sub:
                hits += 1
                for ts, (lu, su) in sub.items():
                    acc = merged.setdefault(ts, [0.0, 0.0])
                    acc[0] += lu
                    acc[1] += su
        except Exception:
            continue
    if hits < 2:
        return {}
    return {ts: (v[0], v[1]) for ts, v in merged.items()}


def fetch_live_legend_liq_map(
    sym: str,
    tf: str,
    *,
    binance_sym: str | None = None,
    ttl_sec: float = 120.0,
    fetcher: Callable[[str, str], dict[int, tuple[float, float]]] | None = None,
) -> dict[int, tuple[float, float]]:
    """Return `{ts: (long_liq_usd, short_liq_usd)}` for `(sym, tf)` from CoinGlass Legend.

    Thread-safe, rate-bounded (`ttl_sec` per symbol/tf, 60s error cooldown), and retains
    previously observed closed bars up to 3,000 entries per `(sym, tf)` key.
    """
    if fetcher is None and os.environ.get("CG_LIVE_LIQ_OVERLAY", "1") == "0":
        return {}
    pair = resolve_cg_agg_symbol(sym, binance_sym)
    cg_tf = _TF_MAP.get(str(tf or "").lower().strip())
    if not pair or not cg_tf:
        return {}

    key = (pair, cg_tf)
    now_mono = time.monotonic()
    with _CACHE_LOCK:
        cached = _LIQ_CACHE.get(key)
        if cached and (now_mono - cached[0]) < ttl_sec:
            return dict(cached[1])
        if cached and now_mono < _ERR_UNTIL.get(key, 0.0):
            return dict(cached[1])
        if not cached and now_mono < _ERR_UNTIL.get(key, 0.0):
            return {}
        sym_lock = _INFLIGHT_LOCKS.setdefault(key, threading.Lock())

    with sym_lock:
        now_mono = time.monotonic()
        with _CACHE_LOCK:
            cached = _LIQ_CACHE.get(key)
            if cached and (now_mono - cached[0]) < ttl_sec:
                return dict(cached[1])
            if now_mono < _ERR_UNTIL.get(key, 0.0):
                return dict(cached[1]) if cached else {}

        fresh: dict[int, tuple[float, float]] = {}
        try:
            if fetcher is not None:
                fresh = dict(fetcher(pair, cg_tf) or {})
            else:
                cg_mod = _get_cg_client()
                if cg_mod is not None:
                    fresh = _fetch_cg_kline_stream(cg_mod, f"Binance_{pair}#aggregated_liq_kline", cg_tf)
                    if not fresh:
                        fresh = _fetch_tier2_multi_venue(cg_mod, pair, cg_tf)
        except Exception:
            fresh = {}

        with _CACHE_LOCK:
            prev_map = dict(_LIQ_CACHE[key][1]) if key in _LIQ_CACHE else {}
            if fresh:
                prev_map.update(fresh)
                if len(prev_map) > 3000:
                    drop_keys = sorted(prev_map.keys())[: len(prev_map) - 3000]
                    for dk in drop_keys:
                        prev_map.pop(dk, None)
                _LIQ_CACHE[key] = (time.monotonic(), prev_map)
                _ERR_UNTIL.pop(key, None)
                return dict(prev_map)
            _ERR_UNTIL[key] = time.monotonic() + 60.0
            return dict(prev_map)


def clear_live_legend_cache() -> None:
    """Clear in-memory live CoinGlass cache (primarily for isolated tests)."""
    with _CACHE_LOCK:
        _LIQ_CACHE.clear()
        _ERR_UNTIL.clear()
