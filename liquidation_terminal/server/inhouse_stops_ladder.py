#!/usr/bin/env python3
"""
inhouse_stops_ladder.py — Hyperdash-Parity Stops & Liquidation Ladder + Domino Engine

Constructs an institutional-grade, zero-lookahead Stops & Liquidation Ladder for every
terminal asset by unifying:
  1. Asset-specific leverage bounds (`maxLeverage` from public Hyperliquid `metaAndAssetCtxs`
     or curated venue specs, preventing impossible 100x bands on 25x GOLD or 10x NVDA).
  2. Causal Structural Stop Pools (`L=3, R=2` unswept Swing H/L, Equal Highs/Lows `EQH/EQL`,
     UTC session H/L transitions, and major psychological round figures) swept dynamically.
  3. Live Tracked Hyperliquid Whale Resting Triggers (`isTrigger` / `isPositionTpsl`) and
     exact clearinghouse `liquidationPx` positions via `inhouse_whale_tracker`.
  4. Hyperdash-exact log-power-of-2 grid quantization (`fine`, `medium=2%`, `coarse=4%`),
     outward cumulative depth curves (`cumBuy`/`cumSell`/`cumLong`/`cumShort`), 10s
     `holdMoves` ±1–2 bucket bounce hysteresis, and **Stop-to-Liquidation Domino** matching.
"""
from __future__ import annotations

import math
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np


_LEV_LOCK = threading.Lock()
_LEV_CACHE: Dict[str, Any] = {"ts": 0.0, "caps": {}}
_LEV_TTL_S = 3600.0

_HOLD_LOCK = threading.Lock()
_HOLD_STATE: Dict[str, Dict[str, Any]] = {}
_HOLD_TTL_MS = 10_000

GRANULARITY_RATIOS: Dict[str, float] = {
    "fine": 0.0,
    "medium": 0.02,
    "coarse": 0.04,
}

# Curated fallback max-leverage caps (matching live Hyperliquid main + xyz HIP-3 + CEX specs).
ASSET_MAX_LEVERAGE_DEFAULTS: Dict[str, float] = {
    "BTC": 40.0,
    "ETH": 25.0,
    "BNB": 40.0,
    "SOL": 20.0,
    "XRP": 20.0,
    "DOGE": 20.0,
    "ADA": 20.0,
    "AVAX": 20.0,
    "LINK": 20.0,
    "DOT": 20.0,
    "LTC": 20.0,
    "BCH": 20.0,
    "UNI": 20.0,
    "ATOM": 20.0,
    "FIL": 15.0,
    "NEAR": 20.0,
    "APT": 20.0,
    "ARB": 20.0,
    "OP": 20.0,
    "SUI": 20.0,
    "SEI": 20.0,
    "INJ": 20.0,
    "TIA": 20.0,
    "TRX": 20.0,
    "HYPE": 10.0,
    "WIF": 10.0,
    "1000PEPE": 10.0,
    "PEPE": 10.0,
    "1000SHIB": 10.0,
    "TRUMP": 10.0,
    "FARTCOIN": 10.0,
    "XAU": 25.0,
    "GOLD": 25.0,
    "PAXG": 25.0,
    "XAG": 25.0,
    "SILVER": 25.0,
    "XPT": 20.0,
    "XPD": 20.0,
    "COPPER": 20.0,
    "CL": 20.0,
    "UKO": 20.0,
    "NATGAS": 15.0,
    "SPX500": 50.0,
    "NDX100": 50.0,
    "JP225": 50.0,
    "EURUSD": 50.0,
    "GBPUSD": 50.0,
    "USDJPY": 50.0,
    "AUDUSD": 50.0,
    "USDCAD": 50.0,
    "USDCHF": 50.0,
    "NZDUSD": 50.0,
    "NVDA": 10.0,
    "TSLA": 10.0,
    "AAPL": 10.0,
    "MSFT": 10.0,
    "META": 10.0,
    "GOOGL": 10.0,
    "AMZN": 10.0,
    "AMD": 10.0,
    "COIN": 10.0,
    "MSTR": 10.0,
    "PLTR": 10.0,
    "NFLX": 10.0,
    "AVGO": 10.0,
    "TSM": 10.0,
    "INTC": 10.0,
    "MU": 10.0,
    "CRCL": 10.0,
    "HOOD": 10.0,
}

_EQUITY_NAMES = {
    "NVDA", "TSLA", "AAPL", "MSFT", "META", "GOOGL", "AMZN", "AMD", "COIN", "MSTR",
    "PLTR", "NFLX", "AVGO", "TSM", "INTC", "MU", "SNDK", "ARM", "ASML", "ORCL",
    "CRWD", "PANW", "SNOW", "SMCI", "DELL", "HOOD", "CRCL", "BABA", "LLY", "CRWV",
    "NBIS", "SPCX", "ANT", "ANTHROPIC", "GME", "RKLB", "QCOM", "MRVL", "SKHY", "SOXL",
    "SOXS", "TQQQ", "SMH", "XLE", "EWY", "EWJ", "KORU", "DRAM", "GDX", "XOM",
}


def normalize_ladder_sym(sym: str) -> str:
    """Normalize symbol tokens (`XAUUSDT`, `xyz:GOLD`, `EURUSD.pi`) cleanly."""
    s = str(sym or "BTC").upper().strip()
    if s.startswith("XYZ:"):
        s = s.split(":", 1)[1]
    if s.endswith(".PI") or s.endswith(".P"):
        s = s.rsplit(".", 1)[0]
    if s.endswith("USDT") and len(s) > 4:
        s = s[:-4]
    if s == "GOLD":
        return "XAU"
    if s == "SILVER":
        return "XAG"
    return s or "BTC"


def _fetch_hl_max_leverages(timeout_s: float = 4.0) -> Dict[str, float]:
    """Query public Hyperliquid `metaAndAssetCtxs` (`main` + `xyz`) with 1h cache."""
    now = time.time()
    with _LEV_LOCK:
        if _LEV_CACHE["caps"] and (now - float(_LEV_CACHE["ts"])) < _LEV_TTL_S:
            return dict(_LEV_CACHE["caps"])

    caps: Dict[str, float] = {}
    try:
        from liquidation_terminal.server.inhouse_liq_engine import (
            _ORIG_ENG_URLOPEN,
            is_outbound_exchange_reachable,
        )
        from liquidation_terminal.server.inhouse_whale_tracker import normalize_terminal_sym
        import requests
        import urllib.request

        if urllib.request.urlopen is _ORIG_ENG_URLOPEN and not is_outbound_exchange_reachable():
            return caps
        sess = requests.Session()
        for payload in ({"type": "metaAndAssetCtxs"}, {"type": "metaAndAssetCtxs", "dex": "xyz"}):
            resp = sess.post("https://api.hyperliquid.xyz/info", json=payload, timeout=timeout_s)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list) and data and isinstance(data[0], dict):
                for item in data[0].get("universe") or []:
                    name = str(item.get("name") or "")
                    lev = float(item.get("maxLeverage") or 0.0)
                    if name and lev > 0:
                        term_sym = normalize_ladder_sym(normalize_terminal_sym(name))
                        caps[term_sym] = lev
                        caps[name.upper()] = lev
    except Exception:
        return dict(_LEV_CACHE.get("caps") or {})

    if caps:
        with _LEV_LOCK:
            _LEV_CACHE["ts"] = now
            _LEV_CACHE["caps"] = caps
    return caps


def fetch_asset_max_leverage(sym: str, allow_network: bool = True) -> float:
    """Resolve realistic exchange `maxLeverage` for `sym` (cached HL live + curated defaults)."""
    key = normalize_ladder_sym(sym)
    if key in ASSET_MAX_LEVERAGE_DEFAULTS:
        fallback = ASSET_MAX_LEVERAGE_DEFAULTS[key]
    elif key in _EQUITY_NAMES:
        fallback = 10.0
    else:
        fallback = 20.0

    if not allow_network:
        return fallback
    live = _fetch_hl_max_leverages()
    val = live.get(key) or live.get(str(sym or "").upper().strip())
    if val and val > 0:
        return float(val)
    return fallback


def compute_stops_step_size(mark: float) -> float:
    """Hyperdash `Wk(mark)` fine base bucket step (~0.1%..0.3% clean round step)."""
    m = max(float(mark or 0.0), 1e-8)
    if m < 0.01:
        return max(m * 0.001, 1e-4)
    if m < 0.1:
        return max(m * 0.001, 0.001)
    if m < 1.0:
        return max(m * 0.001, 0.01)
    if m < 10.0:
        return max(m * 0.001, 0.1)
    if m < 100.0:
        return max(m * 0.001, 0.5)
    if m < 1000.0:
        return max(m * 0.001, 1.0)
    if m < 10_000.0:
        return max(round(m * 0.0025, 0), 10.0)
    return max(round(m * 0.002, -1), 100.0)


def quantize_ladder_bands(
    raw_bands: Sequence[Dict[str, Any]],
    mark: float,
    granularity: str = "fine",
    below_key: str = "below",
    above_key: str = "above",
) -> Tuple[List[Dict[str, Any]], float]:
    """
    Port of Hyperdash `Tx` power-of-2 x base-10 grid quantization preserving exact spot isolation.
    Aggregates raw `(minPrice, maxPrice, below, above, count)` bands cleanly into
    `fine` (`0`), `medium` (`2%`), or `coarse` (`4%`).
    """
    g_k = str(granularity or "fine").lower().strip()
    ratio = GRANULARITY_RATIOS.get(g_k, 0.0)
    items = [
        dict(b, price=(float(b["minPrice"]) + float(b["maxPrice"])) * 0.5)
        for b in raw_bands
        if (float(b.get(below_key) or 0.0) > 0.0 or float(b.get(above_key) or 0.0) > 0.0)
        and float(b.get("maxPrice") or 0.0) > float(b.get("minPrice") or 0.0)
    ]
    if not items or mark <= 0.0:
        return items, compute_stops_step_size(mark)

    o = float(items[0]["maxPrice"]) - float(items[0]["minPrice"])
    if ratio <= 0.0 or o <= 0.0:
        items.sort(key=lambda x: x["price"])
        return items, o if o > 0 else compute_stops_step_size(mark)

    i_pow = 10.0 ** round(math.log10(max(o, 1e-12)))
    a_tgt = mark * ratio
    c_mult = 2 ** max(0, int(round(math.log2(max(a_tgt / max(i_pow, 1e-12), 1e-6)))))
    if c_mult <= 1:
        items.sort(key=lambda x: x["price"])
        return items, o

    l_step = i_pow * c_mult
    d_slot = math.floor(mark / i_pow)
    m_bucket = math.floor(d_slot / c_mult)
    grouped: Dict[str, Dict[str, Any]] = {}

    def _add(key_id: str, p_min: float, p_max: float, row: Dict[str, Any]) -> None:
        cur = grouped.get(key_id)
        if cur is None:
            grouped[key_id] = {
                "minPrice": p_min,
                "maxPrice": p_max,
                "price": (p_min + p_max) * 0.5,
                below_key: float(row.get(below_key) or 0.0),
                above_key: float(row.get(above_key) or 0.0),
                "belowCount": int(row.get("belowCount") or 0),
                "aboveCount": int(row.get("aboveCount") or 0),
                "sources": list(row.get("sources") or []),
            }
        else:
            cur[below_key] += float(row.get(below_key) or 0.0)
            cur[above_key] += float(row.get(above_key) or 0.0)
            cur["belowCount"] += int(row.get("belowCount") or 0)
            cur["aboveCount"] += int(row.get("aboveCount") or 0)
            for src in row.get("sources") or []:
                if src not in cur["sources"]:
                    cur["sources"].append(src)

    for row in items:
        g_idx = round(float(row["minPrice"]) / i_pow)
        b_idx = math.floor(g_idx / c_mult)
        if b_idx != m_bucket:
            t_px = b_idx * l_step
            _add(f"bucket:{b_idx}", t_px, t_px + l_step, row)
        elif g_idx < d_slot:
            _add("below-price", m_bucket * l_step, d_slot * i_pow, row)
        elif g_idx > d_slot:
            _add("above-price", (d_slot + 1) * i_pow, (m_bucket + 1) * l_step, row)
        else:
            _add("price-band", d_slot * i_pow, (d_slot + 1) * i_pow, row)

    out = sorted(grouped.values(), key=lambda x: x["price"])
    return out, l_step


def apply_hold_moves_hysteresis(
    cache_key: str,
    buckets: Sequence[Dict[str, Any]],
    bucket_step: float,
    now_ms: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Port of Hyperdash `eD` (`holdMoves`): damps transient ±1 or ±2 bucket shifts (<10s)
    so boundary noise does not cause phantom ladder flicker.
    """
    ts_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    cur_rows = [dict(b) for b in buckets]
    if bucket_step <= 0.0 or not cur_rows:
        return cur_rows

    def _slot(b: Dict[str, Any]) -> int:
        ref = float(b["minPrice"]) if "minPrice" in b else float(b["price"]) - 0.5 * bucket_step
        return int(math.floor(ref / bucket_step + 1e-6))

    with _HOLD_LOCK:
        prev_rec = _HOLD_STATE.get(cache_key)
        if (
            prev_rec is None
            or abs(float(prev_rec.get("step") or 0.0) - bucket_step) > 1e-9
            or (ts_ms - int(prev_rec.get("ts") or 0)) > _HOLD_TTL_MS
        ):
            _HOLD_STATE[cache_key] = {"ts": ts_ms, "step": bucket_step, "rows": cur_rows, "moves": []}
            return cur_rows

        prev_map = {_slot(r): r for r in prev_rec["rows"]}
        cur_map = {_slot(r): r for r in cur_rows}
        moves: List[Dict[str, Any]] = [
            mv for mv in prev_rec.get("moves", []) if (ts_ms - int(mv["movedAt"])) < _HOLD_TTL_MS
        ]

        # Detect single/double bucket jumps whose magnitude matches within 30% (`Hk=0.30`).
        for side_k in ("below", "above"):
            matched_targets = set()
            for sl_from, prev_row in prev_map.items():
                drop = float(prev_row.get(side_k) or 0.0) - float((cur_map.get(sl_from) or {}).get(side_k) or 0.0)
                if drop <= 0.0:
                    continue
                for off in (-1, 1, -2, 2):
                    cand_sl = sl_from + off
                    if cand_sl in matched_targets or cand_sl not in cur_map:
                        continue
                    gain = float(cur_map[cand_sl].get(side_k) or 0.0) - float((prev_map.get(cand_sl) or {}).get(side_k) or 0.0)
                    if gain > 0.0 and abs(gain - drop) <= drop * 0.30:
                        matched_targets.add(cand_sl)
                        moves.append({
                            "side": side_k,
                            "from": sl_from,
                            "to": cand_sl,
                            "fromPx": float(prev_row["price"]),
                            "usd": drop,
                            "movedAt": ts_ms,
                        })
                        break

        # Hold recent moved liquidity at its origin until dwell exceeds `_HOLD_TTL_MS` or vanishes.
        out_map = {sl: dict(r) for sl, r in cur_map.items()}
        for mv in moves:
            side_k = mv["side"]
            to_row = out_map.get(mv["to"])
            if not to_row:
                continue
            avail = float(to_row.get(side_k) or 0.0)
            if avail < float(mv["usd"]) * 0.50:
                continue
            shift = min(float(mv["usd"]), avail)
            to_row[side_k] = max(0.0, avail - shift)
            if mv["from"] not in out_map:
                out_map[mv["from"]] = {
                    "minPrice": mv["fromPx"] - 0.5 * bucket_step,
                    "maxPrice": mv["fromPx"] + 0.5 * bucket_step,
                    "price": mv["fromPx"],
                    "below": 0.0,
                    "above": 0.0,
                    "belowCount": 0,
                    "aboveCount": 0,
                    "sources": ["hold_stabilized"],
                }
            out_map[mv["from"]][side_k] = float(out_map[mv["from"]].get(side_k) or 0.0) + shift

        result = sorted(
            [r for r in out_map.values() if float(r.get("below") or 0.0) > 0.0 or float(r.get("above") or 0.0) > 0.0],
            key=lambda r: float(r["price"]),
        )
        _HOLD_STATE[cache_key] = {"ts": ts_ms, "step": bucket_step, "rows": cur_rows, "moves": moves}
        return result


def compute_cumulative_ladder(
    bands: Sequence[Dict[str, Any]],
    mark: float,
    step_size: float,
    partition_around_mark: bool = True,
) -> Dict[str, Any]:
    """
    Compute outward cumulative totals from `mark` matching Hyperdash `Qj` (Liquidations)
    and `$k` (Stops):
      - `cumAbove` accumulates strictly upward from `mark` (`idx -> end`)
      - `cumBelow` accumulates strictly downward from `mark` (`idx -> 0`)
      - For Liquidations (`partition_around_mark=True`), below-mark above-side = 0 and vice versa.
      - For Stops (`partition_around_mark=False`), preserves both bars on both sides while
        cumulative totals integrate strictly outward from `mark`.
    """
    rows = [dict(b) for b in sorted(bands, key=lambda x: float(x["price"]))]
    if not rows:
        return {
            "levels": [],
            "belowBars": [],
            "aboveBars": [],
            "cumBelow": [],
            "cumAbove": [],
            "currentIndex": 0,
            "maxBarValue": 1.0,
            "maxCumulativeValue": 1.0,
            "stepSize": step_size,
            "totalBelowUsd": 0.0,
            "totalAboveUsd": 0.0,
        }

    if partition_around_mark:
        filtered: List[Dict[str, Any]] = []
        for r in rows:
            if float(r["maxPrice"]) <= mark:
                r["above"] = 0.0
                r["aboveCount"] = 0
            elif float(r["minPrice"]) >= mark:
                r["below"] = 0.0
                r["belowCount"] = 0
            if float(r["below"]) > 0.0 or float(r["above"]) > 0.0:
                filtered.append(r)
        rows = filtered

    if not rows:
        return compute_cumulative_ladder([], mark, step_size, partition_around_mark=False)

    cur_idx = min(range(len(rows)), key=lambda i: abs(float(rows[i]["price"]) - mark))
    n = len(rows)
    below_bars = [round(float(r["below"]), 2) for r in rows]
    above_bars = [round(float(r["above"]), 2) for r in rows]
    cum_below = [0.0] * n
    cum_above = [0.0] * n

    acc_b = 0.0
    for i in range(cur_idx, -1, -1):
        acc_b += below_bars[i]
        cum_below[i] = round(acc_b, 2)

    acc_a = 0.0
    for i in range(cur_idx, n):
        acc_a += above_bars[i]
        cum_above[i] = round(acc_a, 2)

    max_bar = max([1.0, *below_bars, *above_bars])
    max_cum = max([1.0, *cum_below, *cum_above])
    levels_out = [
        {
            "price": round(float(r["price"]), 6),
            "minPrice": round(float(r["minPrice"]), 6),
            "maxPrice": round(float(r["maxPrice"]), 6),
            "distPct": round((float(r["price"]) / max(mark, 1e-12) - 1.0) * 100.0, 2),
            "belowUsd": below_bars[i],
            "aboveUsd": above_bars[i],
            "cumBelowUsd": cum_below[i],
            "cumAboveUsd": cum_above[i],
            "belowCount": int(r.get("belowCount") or 0),
            "aboveCount": int(r.get("aboveCount") or 0),
            "sources": list(r.get("sources") or []),
        }
        for i, r in enumerate(rows)
    ]

    return {
        "levels": levels_out,
        "belowBars": below_bars,
        "aboveBars": above_bars,
        "cumBelow": cum_below,
        "cumAbove": cum_above,
        "currentIndex": cur_idx,
        "maxBarValue": round(max_bar, 2),
        "maxCumulativeValue": round(max_cum, 2),
        "stepSize": round(float(step_size), 8),
        "totalBelowUsd": round(float(cum_below[0] if cum_below else 0.0), 2),
        "totalAboveUsd": round(float(cum_above[-1] if cum_above else 0.0), 2),
    }


def _round_figure_levels(lo_px: float, hi_px: float, mark: float) -> List[Tuple[float, float]]:
    """Generate clean institutional psychological round figures inside `[lo_px, hi_px]`."""
    if mark <= 0.0 or hi_px <= lo_px:
        return []
    exp = math.floor(math.log10(mark))
    major_step = 10.0 ** (exp - 1)  # e.g., $100 on GOLD ($3,700), $10,000 on BTC ($46k), 0.1 on $1
    if mark / major_step < 20:
        major_step *= 0.5
    if mark / major_step > 60:
        major_step *= 2.0
    half_step = major_step * 0.5

    out: List[Tuple[float, float]] = []
    start_k = math.ceil(lo_px / max(half_step, 1e-9))
    end_k = math.floor(hi_px / max(half_step, 1e-9))
    for k in range(start_k, min(start_k + 80, end_k + 1)):
        px = k * half_step
        is_major = abs((px / major_step) - round(px / major_step)) < 1e-6
        out.append((px, 1.40 if is_major else 0.70))
    return out


def build_causal_structural_stops(
    candles: Sequence[Dict[str, float]],
    mark: float,
    step_size: float,
) -> Dict[int, Dict[str, Any]]:
    """
    Construct strictly causal resting Buy-Stop and Sell-Stop clusters across:
      1. Confirmed fractal Swing Highs/Lows (`L=3, R=2`, known only at `i >= j + 2`),
         cleared cleanly whenever subsequent candle `[low, high]` sweeps through them.
      2. Equal Highs / Equal Lows (`EQH/EQL` within `0.45 * med_atr`, 1.65x boost).
      3. UTC Session Highs & Lows (`00/07/13/21 UTC`, 1.45x boost).
      4. Active unswept psychological round numbers.
    """
    n_bars = len(candles)
    if n_bars < 8 or mark <= 0.0 or step_size <= 0.0:
        return {}

    highs = np.array([float(c["h"]) for c in candles], dtype=float)
    lows = np.array([float(c["l"]) for c in candles], dtype=float)
    closes = np.array([float(c["c"]) for c in candles], dtype=float)
    qvols = np.array([max(0.0, float(c.get("qvol") or 1000.0)) for c in candles], dtype=float)
    tss = [int(c["ts"]) for c in candles]
    atrs = np.maximum(highs - lows, step_size * 0.25)

    # Track live unswept stop slots keyed by quantized price bucket.
    active: Dict[int, Dict[str, Any]] = {}
    cur_sess: Optional[Tuple[int, int]] = None
    sess_hi = -1.0
    sess_lo = 1e18

    def _add_stop(px: float, side: str, usd: float, src: str) -> None:
        if px <= 0.0 or usd <= 0.0:
            return
        slot = int(math.floor(px / step_size))
        b = active.setdefault(
            slot,
            {
                "minPrice": slot * step_size,
                "maxPrice": (slot + 1) * step_size,
                "below": 0.0,  # sell stops
                "above": 0.0,  # buy stops
                "belowCount": 0,
                "aboveCount": 0,
                "sources": [],
            },
        )
        if side == "buy":
            b["above"] += usd
            b["aboveCount"] += 1
        else:
            b["below"] += usd
            b["belowCount"] += 1
        if src not in b["sources"]:
            b["sources"].append(src)

    for i in range(n_bars):
        lo_px, hi_px = float(lows[i]), float(highs[i])
        # Sweep any stop bucket penetrated by current candle.
        for sl_k in list(active.keys()):
            b = active[sl_k]
            if lo_px <= b["maxPrice"] and hi_px >= b["minPrice"]:
                active.pop(sl_k, None)

        prior = slice(max(0, i - 144), i)
        pq = qvols[prior]
        pq = pq[pq > 0]
        med_qv = float(np.median(pq)) if pq.size else 50_000.0
        pa = atrs[prior]
        med_atr = float(np.median(pa)) if pa.size else step_size
        base_unit = max(med_qv * 0.06, 25_000.0)

        if i >= 6:
            j = i - 2  # causal pivot: only uses [j-3 .. j+2] == [i-5 .. i]
            rel_v = min(2.8, max(0.55, float(qvols[j]) / max(med_qv, 1.0)))
            if float(highs[j]) == float(np.max(highs[j - 3 : j + 3])) and float(highs[j]) > hi_px:
                is_eqh = bool(np.any(np.abs(highs[max(0, j - 36) : j] - highs[j]) <= 0.45 * med_atr))
                _add_stop(
                    float(highs[j]) + 0.15 * step_size,
                    "buy",
                    base_unit * rel_v * (1.65 if is_eqh else 1.0),
                    "EQH" if is_eqh else "swing_high",
                )
            if float(lows[j]) == float(np.min(lows[j - 3 : j + 3])) and float(lows[j]) < lo_px:
                is_eql = bool(np.any(np.abs(lows[max(0, j - 36) : j] - lows[j]) <= 0.45 * med_atr))
                _add_stop(
                    float(lows[j]) - 0.15 * step_size,
                    "sell",
                    base_unit * rel_v * (1.65 if is_eql else 1.0),
                    "EQL" if is_eql else "swing_low",
                )

        hr = (tss[i] % 86400) // 3600
        s_bucket = 0 if hr < 7 else (1 if hr < 13 else (2 if hr < 21 else 3))
        s_key = (tss[i] // 86400, s_bucket)
        if cur_sess is not None and s_key != cur_sess:
            if sess_hi > hi_px:
                _add_stop(sess_hi + 0.2 * step_size, "buy", base_unit * 1.45, "session_high")
            if sess_lo < lo_px and sess_lo < 1e17:
                _add_stop(sess_lo - 0.2 * step_size, "sell", base_unit * 1.45, "session_low")
            sess_hi, sess_lo = hi_px, lo_px
        else:
            sess_hi = max(sess_hi, hi_px)
            sess_lo = min(sess_lo, lo_px)
        cur_sess = s_key

        # Subtle decay on old structural pools
        for b in active.values():
            b["below"] *= 0.996
            b["above"] *= 0.996

    # Anchor psychological round figures within ±12% around mark (skip if swept on latest candle)
    pq_all = qvols[-min(n_bars, 96):]
    med_tail_qv = float(np.median(pq_all[pq_all > 0])) if np.any(pq_all > 0) else 50_000.0
    round_unit = max(med_tail_qv * 0.08, 40_000.0)
    last_lo, last_hi = float(lows[-1]), float(highs[-1])
    for r_px, r_mult in _round_figure_levels(mark * 0.88, mark * 1.12, mark):
        if last_lo <= r_px <= last_hi:
            continue
        if r_px > mark * 1.001:
            _add_stop(r_px, "buy", round_unit * r_mult, "round_figure")
        elif r_px < mark * 0.999:
            _add_stop(r_px, "sell", round_unit * r_mult, "round_figure")

    return active


def detect_stop_liq_dominoes(
    liq_ladder: Dict[str, Any],
    stop_ladder: Dict[str, Any],
    mark: float,
    max_gap_pct: float = 3.5,
    max_pairs: int = 8,
) -> Dict[str, Any]:
    """
    Detect **Stop-to-Liquidation Domino** sequences where a resting Stop cluster sits
    immediately ahead of (or overlapping) a same-direction Liquidation wall:
      - `BULLISH_SQUEEZE_DOMINO` (above spot): Buy Stops ignite -> Short Liqs cascade.
      - `BEARISH_FLUSH_DOMINO` (below spot): Sell Stops ignite -> Long Liqs cascade.
    """
    if mark <= 0.0:
        return {"above": [], "below": [], "all": []}

    s_levels = stop_ladder.get("levels") or []
    l_levels = liq_ladder.get("levels") or []

    buy_stops = sorted([r for r in s_levels if r["aboveUsd"] > 0 and r["price"] >= mark], key=lambda x: -x["aboveUsd"])[:14]
    sell_stops = sorted([r for r in s_levels if r["belowUsd"] > 0 and r["price"] <= mark], key=lambda x: -x["belowUsd"])[:14]
    short_liqs = sorted([r for r in l_levels if r["aboveUsd"] > 0 and r["price"] > mark], key=lambda x: -x["aboveUsd"])[:14]
    long_liqs = sorted([r for r in l_levels if r["belowUsd"] > 0 and r["price"] < mark], key=lambda x: -x["belowUsd"])[:14]

    def _pair_side(stops_side: List[Dict[str, Any]], liqs_side: List[Dict[str, Any]], direction: str) -> List[Dict[str, Any]]:
        pairs: List[Dict[str, Any]] = []
        used_liq: set[int] = set()
        for st in stops_side:
            s_px = float(st["price"])
            s_usd = float(st["aboveUsd"] if direction == "above" else st["belowUsd"])
            best: Optional[Tuple[int, float, float, Dict[str, Any]]] = None
            for idx, lq in enumerate(liqs_side):
                if idx in used_liq:
                    continue
                l_px = float(lq["price"])
                # Stop must ignite at or slightly before the liquidation wall in move direction.
                if direction == "above":
                    gap_pct = ((l_px - s_px) / max(mark, 1e-12)) * 100.0
                    valid = -0.35 <= gap_pct <= max_gap_pct
                else:
                    gap_pct = ((s_px - l_px) / max(mark, 1e-12)) * 100.0
                    valid = -0.35 <= gap_pct <= max_gap_pct
                if not valid:
                    continue
                l_usd = float(lq["aboveUsd"] if direction == "above" else lq["belowUsd"])
                dist_pct = abs((s_px - mark) / max(mark, 1e-12)) * 100.0
                score = (s_usd + l_usd) / (1.0 + max(0.0, abs(gap_pct)) * 0.4 + dist_pct * 0.15)
                if best is None or score > best[1]:
                    best = (idx, score, gap_pct, lq)
            if best is not None:
                idx, score, gap_pct, lq = best
                used_liq.add(idx)
                l_usd = float(lq["aboveUsd"] if direction == "above" else lq["belowUsd"])
                pairs.append({
                    "direction": direction,
                    "kind": "BULLISH_SQUEEZE_DOMINO" if direction == "above" else "BEARISH_FLUSH_DOMINO",
                    "ignitionStopPx": round(s_px, 6),
                    "ignitionStopUsd": round(s_usd, 2),
                    "stopDistPct": round((s_px / mark - 1.0) * 100.0, 2),
                    "liqWallPx": round(float(lq["price"]), 6),
                    "liqWallUsd": round(l_usd, 2),
                    "liqDistPct": round((float(lq["price"]) / mark - 1.0) * 100.0, 2),
                    "gapPct": round(gap_pct, 2),
                    "combinedUsd": round(s_usd + l_usd, 2),
                    "score": round(score, 2),
                    "sources": list(st.get("sources") or []),
                })
        pairs.sort(key=lambda x: -x["score"])
        return pairs[:max_pairs]

    above_pairs = _pair_side(buy_stops, short_liqs, "above")
    below_pairs = _pair_side(sell_stops, long_liqs, "below")
    all_pairs = sorted(above_pairs + below_pairs, key=lambda x: -x["score"])[:max_pairs]
    return {"above": above_pairs, "below": below_pairs, "all": all_pairs}


def evaluate_z2_domino_confluence(
    side: str,
    entry: float,
    sl: float,
    tp: float,
    atr: float,
    ladders_payload: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """
    Evaluate whether a `Z2 + BOS` setup's Stop Loss clears opposing Stop/Liq clusters
    and identify the nearest favorable Stop-to-Liquidation Domino TP magnet.
    """
    if not ladders_payload or entry <= 0.0 or sl <= 0.0 or tp <= 0.0:
        return None
    is_short = str(side or "").lower() in ("short", "sell")
    atr_eff = max(float(atr or 0.0), entry * 0.001)
    pad = 0.15 * atr_eff

    stops_levels = ((ladders_payload.get("stops") or {}).get("levels")) or []
    liq_levels = ((ladders_payload.get("liquidations") or {}).get("levels")) or []
    dominoes = (ladders_payload.get("dominoes") or {})

    # 1. Check SL clearance against adverse Stop / Liquidation clusters inside [entry, sl + pad]
    adverse_clusters: List[Tuple[float, float, str]] = []
    if is_short:
        lo_z, hi_z = entry, sl + pad
        for r in stops_levels:
            if float(r.get("aboveUsd") or 0.0) > 0 and lo_z < float(r["price"]) <= hi_z:
                adverse_clusters.append((float(r["price"]), float(r["aboveUsd"]), "buy_stop"))
        for r in liq_levels:
            if float(r.get("aboveUsd") or 0.0) > 0 and lo_z < float(r["price"]) <= hi_z:
                adverse_clusters.append((float(r["price"]), float(r["aboveUsd"]), "short_liq"))
    else:
        lo_z, hi_z = sl - pad, entry
        for r in stops_levels:
            if float(r.get("belowUsd") or 0.0) > 0 and lo_z <= float(r["price"]) < hi_z:
                adverse_clusters.append((float(r["price"]), float(r["belowUsd"]), "sell_stop"))
        for r in liq_levels:
            if float(r.get("belowUsd") or 0.0) > 0 and lo_z <= float(r["price"]) < hi_z:
                adverse_clusters.append((float(r["price"]), float(r["belowUsd"]), "long_liq"))

    max_adv = max(adverse_clusters, key=lambda x: x[1]) if adverse_clusters else None
    sl_status = "INSIDE_CLUSTER" if max_adv is not None else "CLEAR"

    # 2. Check aligned TP magnet along trade direction
    fav_dominoes = dominoes.get("below" if is_short else "above") or []
    best_mag = None
    for d in fav_dominoes:
        m_px = float(d.get("liqWallPx") or d.get("ignitionStopPx") or 0.0)
        if m_px <= 0.0:
            continue
        if (is_short and m_px < entry) or ((not is_short) and m_px > entry):
            if best_mag is None or float(d.get("combinedUsd") or 0.0) > float(best_mag.get("combinedUsd") or 0.0):
                best_mag = d

    return {
        "slStatus": sl_status,
        "slClusterPx": round(max_adv[0], 6) if max_adv else None,
        "slClusterUsd": round(max_adv[1], 2) if max_adv else None,
        "slClusterKind": max_adv[2] if max_adv else None,
        "tpMagnetPx": round(float(best_mag["liqWallPx"]), 6) if best_mag else None,
        "tpMagnetStopPx": round(float(best_mag["ignitionStopPx"]), 6) if best_mag else None,
        "tpMagnetUsd": round(float(best_mag["combinedUsd"]), 2) if best_mag else None,
    }


def build_unified_ladders_payload(
    sym: str,
    candles: Sequence[Dict[str, float]],
    liq_y: Optional[np.ndarray] = None,
    liq_tail: Optional[np.ndarray] = None,
    granularity: str = "fine",
    max_leverage: Optional[float] = None,
    whale_snapshot: Optional[Dict[str, Any]] = None,
    apply_hold: bool = True,
) -> Dict[str, Any]:
    """
    Build unified Hyperdash-style `liquidations` + `stops` + `dominoes` payload for any asset.
    Integrates inferred OI-liq tiers (capped to asset maxLeverage), causal structural stop
    pools, and live tracked Hyperliquid whale triggers + liquidation prices.
    """
    norm_s = normalize_ladder_sym(sym)
    g_k = str(granularity or "fine").lower().strip()
    if g_k not in GRANULARITY_RATIOS:
        g_k = "fine"

    if not candles:
        return {
            "ok": True,
            "available": False,
            "sym": norm_s,
            "granularity": g_k,
            "reason": "No candles available",
        }

    mark = float(candles[-1]["c"])
    step_fine = compute_stops_step_size(mark)
    eff_max_lev = float(max_leverage) if (max_leverage and max_leverage > 0) else fetch_asset_max_leverage(norm_s, allow_network=False)

    # 1. Build Liquidation raw bands from liq_y / liq_tail + optional HL whale positions
    liq_slots: Dict[int, Dict[str, Any]] = {}
    if liq_y is not None and liq_tail is not None and len(liq_y) == len(liq_tail) and len(liq_y) > 0:
        half_w = float(liq_y[1] - liq_y[0]) * 0.5 if len(liq_y) > 1 else step_fine * 0.5
        for r in range(len(liq_y)):
            val = float(liq_tail[r])
            if val <= 0.0:
                continue
            px = float(liq_y[r]) + half_w
            slot = int(math.floor(px / step_fine))
            b = liq_slots.setdefault(
                slot,
                {
                    "minPrice": slot * step_fine,
                    "maxPrice": (slot + 1) * step_fine,
                    "below": 0.0,
                    "above": 0.0,
                    "belowCount": 0,
                    "aboveCount": 0,
                    "sources": ["oi_liq_model"],
                },
            )
            if px <= mark:
                b["below"] += val
                b["belowCount"] += 1
            else:
                b["above"] += val
                b["aboveCount"] += 1

    # 2. Build causal Structural Stop clusters
    stop_slots = build_causal_structural_stops(candles, mark=mark, step_size=step_fine)

    # 3. Merge live tracked Hyperliquid whale triggers & liquidation positions (if supplied)
    hl_whale_stops: List[Dict[str, Any]] = []
    hl_whale_liqs: List[Dict[str, Any]] = []
    if isinstance(whale_snapshot, dict):
        for ord_row in whale_snapshot.get("orders") or []:
            if normalize_ladder_sym(str(ord_row.get("sym") or "")) != norm_s:
                continue
            if not (ord_row.get("isTrigger") or ord_row.get("isPositionTpsl") or ord_row.get("reduceOnly")):
                continue
            t_px = float(ord_row.get("triggerPx") or ord_row.get("price") or 0.0)
            usd = float(ord_row.get("usd") or 0.0)
            if t_px <= 0.0 or usd <= 0.0:
                continue
            side = str(ord_row.get("side") or "buy").lower()
            slot = int(math.floor(t_px / step_fine))
            b = stop_slots.setdefault(
                slot,
                {
                    "minPrice": slot * step_fine,
                    "maxPrice": (slot + 1) * step_fine,
                    "below": 0.0,
                    "above": 0.0,
                    "belowCount": 0,
                    "aboveCount": 0,
                    "sources": [],
                },
            )
            if side == "buy":
                b["above"] += usd
                b["aboveCount"] += 1
            else:
                b["below"] += usd
                b["belowCount"] += 1
            if "hl_whale_trigger" not in b["sources"]:
                b["sources"].append("hl_whale_trigger")
            hl_whale_stops.append({
                "wallet": ord_row.get("displayName") or ord_row.get("shortAddress"),
                "side": side,
                "price": round(t_px, 6),
                "usd": round(usd, 2),
                "orderType": ord_row.get("orderType") or "Trigger",
            })

        for w_row in whale_snapshot.get("wallets") or []:
            for pos in w_row.get("positions") or []:
                if normalize_ladder_sym(str(pos.get("sym") or "")) != norm_s:
                    continue
                lpx = float(pos.get("liqPx") or 0.0)
                usd = float(pos.get("usd") or 0.0)
                if lpx <= 0.0 or usd <= 0.0:
                    continue
                pos_side = str(pos.get("side") or "long").lower()
                slot = int(math.floor(lpx / step_fine))
                b = liq_slots.setdefault(
                    slot,
                    {
                        "minPrice": slot * step_fine,
                        "maxPrice": (slot + 1) * step_fine,
                        "below": 0.0,
                        "above": 0.0,
                        "belowCount": 0,
                        "aboveCount": 0,
                        "sources": [],
                    },
                )
                if pos_side == "long" and lpx < mark:
                    b["below"] += usd
                    b["belowCount"] += 1
                elif pos_side == "short" and lpx > mark:
                    b["above"] += usd
                    b["aboveCount"] += 1
                if "hl_whale_pos" not in b["sources"]:
                    b["sources"].append("hl_whale_pos")
                hl_whale_liqs.append({
                    "wallet": w_row.get("displayName") or w_row.get("shortAddress"),
                    "side": pos_side,
                    "liqPx": round(lpx, 6),
                    "usd": round(usd, 2),
                    "leverage": pos.get("leverage"),
                })

    liq_q, liq_step = quantize_ladder_bands(list(liq_slots.values()), mark=mark, granularity=g_k)
    stop_q, stop_step = quantize_ladder_bands(list(stop_slots.values()), mark=mark, granularity=g_k)

    if apply_hold:
        liq_q = apply_hold_moves_hysteresis(f"liq:{norm_s}:{g_k}", liq_q, liq_step)
        stop_q = apply_hold_moves_hysteresis(f"stop:{norm_s}:{g_k}", stop_q, stop_step)

    liq_cum = compute_cumulative_ladder(liq_q, mark=mark, step_size=liq_step, partition_around_mark=True)
    stop_cum = compute_cumulative_ladder(stop_q, mark=mark, step_size=stop_step, partition_around_mark=False)
    dominoes = detect_stop_liq_dominoes(liq_cum, stop_cum, mark=mark)

    hl_whale_stops.sort(key=lambda x: -x["usd"])
    hl_whale_liqs.sort(key=lambda x: -x["usd"])

    return {
        "ok": True,
        "available": True,
        "sym": norm_s,
        "mark": round(mark, 6),
        "granularity": g_k,
        "maxLeverage": eff_max_lev,
        "liquidations": liq_cum,
        "stops": stop_cum,
        "dominoes": dominoes,
        "hlWhaleStops": hl_whale_stops[:20],
        "hlWhaleLiqs": hl_whale_liqs[:20],
        "coverageNote": "Structural Stops (Swing/EQH-EQL/Session/Round) + OI-Capped Liqs + Live HL Tracked Whale Triggers/Positions",
        "generatedAt": int(time.time()),
    }
