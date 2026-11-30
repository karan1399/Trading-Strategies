#!/usr/bin/env python3
"""
inhouse_fp_signals.py — In-House CoinGlass Footprint Signal Engine + Finished Auction Detector
100% Exchange-Direct (Binance Historical agg_footprint.parquet + Live Binance /fapi/v1/aggTrades).

Implements:
  1. Exact 1:1 port of CoinGlass Footprint signal engine (src/lib/cg/cg-signals.ts `ey()`):
     - `abs`  : Absorption (passive wall absorbs >=30% extreme zone flow + reversal close)
     - `trap` : Trapped Traders (5-bar extreme + >=30% 1.5x dominance + <=3-bar 75% snapback)
     - `exh`  : Exhaustion (10-bar extreme + <=2% volume in outer 10% rows + close inside)
     - `div`  : Single-bar Price/Delta Divergence (|delta| >= 15% opposing candle body)
     - `sdiv` : Swing CVD Divergence (3-bar pivots within <=40 bars, |dCVD| > 25% median vol)
  2. NEW `fin` — Finished Auction (zero at top or bottom of candle on footprint ladder):
     - `FIN_TOP` (Bearish): Topmost active row prints Bid=0 x Ask>0 (or Ask=0 x Bid>0) with rejection/extreme
     - `FIN_BOT` (Bullish): Bottommost active row prints Bid>0 x Ask=0 (or Bid=0 x Ask>0) with rejection/extreme
  3. Empirical forward-outcome study (4-bar & 12-bar win rate, fav/adv excursion, liq-wall & EMA233 confluence).
"""

from __future__ import annotations

import json
import math
import os
import statistics
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

HIST_FOOTPRINT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "historical_data",
    "binance_footprint",
)

SIGNAL_META: Dict[str, Dict[str, Any]] = {
    "fin": {
        "name": "Finished Auction",
        "short": "FIN",
        "desc": "Zero print (0 x Ask at top or Bid x 0 at bottom) showing two-way auction completion at the candle extreme.",
    },
    "trap": {
        "name": "Trapped Traders",
        "short": "TRAP",
        "desc": "5-bar extreme breakout with >=30% aggression & >1.5x imbalance that snaps back 75%+ within <=3 bars.",
    },
    "abs": {
        "name": "Absorption",
        "short": "ABS",
        "desc": "Passive limit wall absorbs >=30% of side flow (>1.2x opposing) in outer 20% rows and closes strong back inside.",
    },
    "exh": {
        "name": "Exhaustion",
        "short": "EXH",
        "desc": "10-bar high/low probe where outer 10% rows hold <=2% of bar volume (dried-up participation) and closes inside.",
    },
    "div": {
        "name": "Bar Divergence",
        "short": "DIV",
        "desc": "Single-bar price vs delta conflict: bullish candle on <=-15% delta or bearish candle on >=+15% delta.",
    },
    "sdiv": {
        "name": "Swing CVD Div",
        "short": "SDIV",
        "desc": "3-bar pivot HH/LL price divergence against Cumulative Volume Delta (>25% median vol gap within 40 bars).",
    },
}


def round_thr(val: float) -> float:
    """CoinGlass `q(e)` ladder rounding: {1, 2, 2.5, 5, 10} * 10^k."""
    if not (val > 0):
        return 1.0
    t = 10.0 ** math.floor(math.log10(val))
    s = val / t
    mult = 1.0 if s <= 1.0 else 2.0 if s <= 2.0 else 2.5 if s <= 2.5 else 5.0 if s <= 5.0 else 10.0
    return round(mult * t, 10)


def _ema(arr: List[float], span: int) -> List[float]:
    if not arr:
        return []
    alpha = 2.0 / (span + 1.0)
    out = [arr[0]]
    for x in arr[1:]:
        out.append(alpha * x + (1.0 - alpha) * out[-1])
    return out


_LIVE_FP_CACHE: Dict[Tuple[str, int, float], Tuple[float, Dict[int, Dict[float, Tuple[float, float]]]]] = {}
_LIVE_1M_KLINE_CACHE: Dict[str, Tuple[float, List[Tuple[int, float, float, float, float, float, float]]]] = {}
_FP_COOLDOWN_UNTIL: float = 0.0


def _fetch_live_1m_klines(bsym: str, start_ms: int, end_ms: int, max_batches: int = 5) -> List[Tuple[int, float, float, float, float, float, float]]:
    """Fetch bounded 1m Binance Futures klines backwards from end_ms to cover parquet->now footprint gaps."""
    global _FP_COOLDOWN_UNTIL
    now_s = time.time()
    cached = _LIVE_1M_KLINE_CACHE.get(bsym)
    if cached and (now_s - cached[0]) < 60.0:
        rows = cached[1]
        if rows and rows[0][0] * 1000 <= start_ms + 120000:
            return rows
    if now_s < _FP_COOLDOWN_UNTIL:
        return cached[1] if cached else []

    out: List[Tuple[int, float, float, float, float, float, float]] = []
    cur_end = end_ms
    for _ in range(max_batches):
        url = f"https://fapi.binance.com/fapi/v1/klines?symbol={bsym}&interval=1m&endTime={cur_end}&limit=1500"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "TradingStrategies-InHouseFP/1.0"})
            with urllib.request.urlopen(req, timeout=6.0) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as herr:
            if herr.code in (418, 429):
                _FP_COOLDOWN_UNTIL = time.time() + 65.0
            break
        except Exception:
            break
        if not raw:
            break
        parsed = [
            (
                int(r[0]) // 1000,
                float(r[1]),
                float(r[2]),
                float(r[3]),
                float(r[4]),
                float(r[5]),
                float(r[9]),
            )
            for r in raw
        ]
        out = parsed + out
        first_ms = int(raw[0][0])
        if first_ms <= start_ms or len(raw) < 1500:
            break
        cur_end = first_ms - 1
    if out:
        dedup = {row[0]: row for row in out}
        out = [dedup[k] for k in sorted(dedup.keys())]
        _LIVE_1M_KLINE_CACHE[bsym] = (time.time(), out)
    return out


def _distribute_1m_subbar(
    b_map: Dict[float, Tuple[float, float]],
    o_1m: float,
    h_1m: float,
    l_1m: float,
    c_1m: float,
    vol_b: float,
    tb_b: float,
    fp_tick: float,
) -> None:
    """Distribute 1m bar's exact taker buy (ask) & taker sell (bid) across price ticks [l_1m..h_1m]."""
    ask_tot = max(0.0, min(vol_b, tb_b))
    bid_tot = max(0.0, vol_b - ask_tot)
    if (ask_tot + bid_tot) <= 0 or fp_tick <= 0:
        return
    k_lo = int(round(l_1m / fp_tick))
    k_hi = max(k_lo, int(round(h_1m / fp_tick)))
    if (k_hi - k_lo) > 120:
        k_lo = int(round(min(o_1m, c_1m) / fp_tick))
        k_hi = max(k_lo, int(round(max(o_1m, c_1m) / fp_tick)))
    n_lvls = max(1, k_hi - k_lo + 1)
    if n_lvls == 1:
        rp = round(k_lo * fp_tick, 6)
        pb, ps = b_map.get(rp, (0.0, 0.0))
        b_map[rp] = (pb + ask_tot, ps + bid_tot)
        return
    body_mid = 0.5 * (o_1m + c_1m)
    half_span = max(fp_tick, 0.5 * (k_hi - k_lo) * fp_tick)
    weights: List[float] = []
    for k in range(k_lo, k_hi + 1):
        rp = k * fp_tick
        # Triangular density centered toward 1m body/close rather than flat box
        w = max(0.25, 1.35 - abs(rp - body_mid) / half_span)
        weights.append(w)
    w_sum = sum(weights) or 1.0
    for idx, k in enumerate(range(k_lo, k_hi + 1)):
        rp = round(k * fp_tick, 6)
        frac = weights[idx] / w_sum
        pb, ps = b_map.get(rp, (0.0, 0.0))
        b_map[rp] = (pb + ask_tot * frac, ps + bid_tot * frac)


def _fetch_live_agg_trades(bsym: str, start_ms: int, end_ms: int, max_batches: int = 8) -> List[Dict[str, Any]]:
    """Fetch bounded most-recent Binance Futures aggTrades backward from NOW down to start_ms."""
    global _FP_COOLDOWN_UNTIL
    if time.time() < _FP_COOLDOWN_UNTIL:
        return []
    out: List[Dict[str, Any]] = []
    from_id: Optional[int] = None
    for _ in range(max_batches):
        url = (
            f"https://fapi.binance.com/fapi/v1/aggTrades?symbol={bsym}&limit=1000"
            if from_id is None
            else f"https://fapi.binance.com/fapi/v1/aggTrades?symbol={bsym}&fromId={from_id}&limit=1000"
        )
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "TradingStrategies-InHouseFP/1.0"})
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as herr:
            if herr.code in (418, 429):
                _FP_COOLDOWN_UNTIL = time.time() + 65.0
            break
        except Exception:
            break
        if not rows:
            break
        out = rows + out
        first_ts = int(rows[0]["T"])
        first_id = int(rows[0]["a"])
        if first_ts <= start_ms or first_id <= 0 or len(rows) < 1000:
            break
        from_id = max(0, first_id - 1000)
    return [r for r in out if int(r["T"]) >= start_ms]


def _load_parquet_fp_buckets(
    bsym: str,
    bar_sec: int,
    t_min: int,
    t_max: int,
    fp_tick: float,
) -> Tuple[Dict[int, Dict[float, Tuple[float, float]]], str]:
    """Load and bin historical 1m footprint parquet rows onto (bar_ts -> row_px -> (buy_ask, sell_bid))."""
    pq_path = os.path.join(HIST_FOOTPRINT_DIR, f"{bsym}_agg_footprint.parquet")
    out: Dict[int, Dict[float, Tuple[float, float]]] = {}
    src = "kline-only"
    if os.path.exists(pq_path):
        try:
            import duckdb

            con = duckdb.connect()
            rows = con.execute(
                f"""
                SELECT (bar_1m // {int(bar_sec)}) * {int(bar_sec)} AS bts,
                       ROUND(price_bucket / {float(fp_tick)}) * {float(fp_tick)} AS rpx,
                       SUM(buy_qty) AS bq,
                       SUM(sell_qty) AS sq
                FROM "{pq_path}"
                WHERE bar_1m >= {int(t_min)} AND bar_1m <= {int(t_max + bar_sec)}
                GROUP BY 1, 2
                ORDER BY 1 ASC, 2 ASC
                """
            ).fetchall()
            con.close()
            for bts, rpx, bq, sq in rows:
                bi = int(bts)
                rp = round(float(rpx), 6)
                d = out.setdefault(bi, {})
                prev_b, prev_s = d.get(rp, (0.0, 0.0))
                d[rp] = (prev_b + float(bq or 0.0), prev_s + float(sq or 0.0))
            if out:
                src = "parquet+live-aggTrades"
        except Exception:
            pass

    # Fill live tail gap backward from NOW: bounded 8 batches (weight-safe <=160) with 120s cache
    now_sec = int(time.time())
    max_pq_ts = max(out.keys()) if out else 0
    max_tail_span = 14400
    gap_start_sec = max(t_min, max_pq_ts + bar_sec) if max_pq_ts else max(t_min, t_max - max_tail_span)
    if (t_max - gap_start_sec) > max_tail_span:
        gap_start_sec = max(t_min, t_max - max_tail_span)
    agg_bars: Dict[int, Dict[float, Tuple[float, float]]] = {}
    if gap_start_sec <= now_sec and t_max >= now_sec - 14 * 86400:
        ck = (bsym, bar_sec, fp_tick)
        cached_tail = _LIVE_FP_CACHE.get(ck)
        if cached_tail and (time.time() - cached_tail[0]) < 120.0:
            agg_bars = {
                bts: {px: (vals[0], vals[1]) for px, vals in bmap.items()}
                for bts, bmap in cached_tail[1].items()
                if t_min <= bts <= t_max and bts > max_pq_ts
            }
        else:
            trades = _fetch_live_agg_trades(bsym, gap_start_sec * 1000, now_sec * 1000, max_batches=10)
            if trades:
                tail_map: Dict[int, Dict[float, Tuple[float, float]]] = {}
                first_tr_bar = (int(trades[0]["T"]) // 1000 // bar_sec) * bar_sec
                truncated = len(trades) >= 9500
                for tr in trades:
                    ts_sec = (int(tr["T"]) // 1000 // bar_sec) * bar_sec
                    if ts_sec < t_min:
                        continue
                    # Drop earliest partial aggTrade bar if batch-truncated so 1m kline fill renders full bar cleanly
                    if truncated and ts_sec == first_tr_bar and first_tr_bar > gap_start_sec:
                        continue
                    px = float(tr["p"])
                    qty = float(tr["q"])
                    rp = round(round(px / fp_tick) * fp_tick, 6)
                    is_sell = bool(tr["m"])  # m=True => buyer was maker => taker SELL
                    d_t = tail_map.setdefault(ts_sec, {})
                    pb, ps = d_t.get(rp, (0.0, 0.0))
                    d_t[rp] = (pb, ps + qty) if is_sell else (pb + qty, ps)
                _LIVE_FP_CACHE[ck] = (time.time(), tail_map)
                agg_bars = {
                    bts: dict(bmap)
                    for bts, bmap in tail_map.items()
                    if t_min <= bts <= t_max and bts > max_pq_ts
                }
            elif cached_tail and cached_tail[1]:
                agg_bars = {
                    bts: dict(bmap)
                    for bts, bmap in cached_tail[1].items()
                    if t_min <= bts <= t_max and bts > max_pq_ts
                }

    # Fill any multi-hour/multi-day gap between max(parquet) and live aggTrades via exact 1m Binance klines!
    used_1m_fill = False
    if t_max >= now_sec - 14 * 86400:
        fill_start = max(t_min, (max_pq_ts + bar_sec) if max_pq_ts else max(t_min, t_max - 7 * 86400))
        fill_end = min(now_sec, t_max + bar_sec)
        if fill_start <= fill_end:
            kl_1m = _fetch_live_1m_klines(bsym, fill_start * 1000, fill_end * 1000, max_batches=5)
            for ts_1m, o_1, h_1, l_1, c_1, v_1, tb_1 in kl_1m:
                bts = (ts_1m // bar_sec) * bar_sec
                if bts < t_min or bts > t_max or bts in agg_bars or bts <= max_pq_ts:
                    continue
                b_map = out.setdefault(bts, {})
                _distribute_1m_subbar(b_map, o_1, h_1, l_1, c_1, v_1, tb_1, fp_tick)
                used_1m_fill = True

    for bts, bmap in agg_bars.items():
        out[bts] = bmap

    if agg_bars or used_1m_fill:
        parts = []
        if max_pq_ts:
            parts.append("parquet")
        if used_1m_fill:
            parts.append("1m-kline")
        if agg_bars:
            parts.append("live-aggTrades")
        src = "+".join(parts)
    return out, src


def build_footprint_bars(
    sym: str,
    candles: List[Dict[str, Any]],
    bar_minutes: int,
    start_ts: Optional[int] = None,
    end_ts: Optional[int] = None,
    max_bars: int = 450,
) -> Dict[str, Any]:
    """Return full Bid x Ask cell matrices for historical + live Footprint Chart rendering."""
    t0 = time.time()
    if not candles:
        return {"ok": True, "sym": sym.upper(), "fpTick": 0.0, "bars": {}, "fpSource": "empty"}

    bsym = sym.upper().strip()
    if not bsym.endswith("USDT"):
        bsym += "USDT"
    bar_sec = bar_minutes * 60
    sub = candles
    if start_ts is not None or end_ts is not None:
        s0 = start_ts or candles[0]["time"]
        e0 = end_ts or candles[-1]["time"]
        sub = [c for c in candles if s0 <= int(c["time"]) <= e0]
    if not sub:
        sub = candles

    closes = [float(c["close"]) for c in sub]
    med_px = float(np.median(closes)) if closes else float(candles[-1]["close"])
    fp_tick = round_thr(max(1e-6, 0.00035 * med_px * math.sqrt(bar_minutes / 15.0)))
    t_min = int(sub[0]["time"])
    t_max = int(sub[-1]["time"])
    fp_buckets, fp_src = _load_parquet_fp_buckets(bsym, bar_sec, t_min, t_max, fp_tick)

    # Keep only bars that actually have footprint rows (capped at latest max_bars matched bars!)
    matched_sub = [c for c in sub if int(c["time"]) in fp_buckets]
    if len(matched_sub) > max_bars:
        matched_sub = matched_sub[-max_bars:]
    sub = matched_sub

    bars_out: Dict[str, Any] = {}
    for c in sub:
        ts = int(c["time"])
        b_map = fp_buckets.get(ts)
        if not b_map:
            continue
        min_p = min(b_map.keys())
        max_p = max(b_map.keys())
        n_r = min(220, max(1, int(round((max_p - min_p) / fp_tick)) + 1))
        rows_list: List[List[float]] = []
        tot_b = 0.0
        tot_s = 0.0
        poc_px = min_p
        poc_vol = -1.0
        for ri in range(n_r):
            rp = round(min_p + ri * fp_tick, 6)
            val = b_map.get(rp)
            if val is None:
                best_k = None
                best_d = fp_tick * 0.25
                for k_px in b_map.keys():
                    if abs(k_px - rp) <= best_d:
                        best_d = abs(k_px - rp)
                        best_k = k_px
                val = b_map.get(best_k, (0.0, 0.0)) if best_k is not None else (0.0, 0.0)
            bq, sq = float(val[0]), float(val[1])
            tot_b += bq
            tot_s += sq
            row_tot = bq + sq
            if row_tot > poc_vol:
                poc_vol = row_tot
                poc_px = rp
            rows_list.append([rp, round(sq, 2), round(bq, 2)])  # [price, bid(sell), ask(buy)]

        # Trim trailing/leading 0x0 rows
        while rows_list and (rows_list[0][1] + rows_list[0][2]) == 0:
            rows_list.pop(0)
        while rows_list and (rows_list[-1][1] + rows_list[-1][2]) == 0:
            rows_list.pop()
        if not rows_list:
            continue

        top_r = rows_list[-1]
        bot_r = rows_list[0]
        bars_out[str(ts)] = {
            "poc": poc_px,
            "delta": round(tot_b - tot_s, 2),
            "vol": round(tot_b + tot_s, 2),
            "zeroTop": len(rows_list) >= 3 and (top_r[1] == 0 or top_r[2] == 0),
            "zeroBot": len(rows_list) >= 3 and (bot_r[1] == 0 or bot_r[2] == 0),
            "rows": rows_list,
        }

    return {
        "ok": True,
        "sym": sym.upper(),
        "fpTick": fp_tick,
        "fpSource": fp_src,
        "coveredBars": len(bars_out),
        "bars": bars_out,
        "computeMs": round((time.time() - t0) * 1000.0, 1),
    }


def _extract_ladder_preview(
    row_prices: List[float],
    b_arr: List[float],
    s_arr: List[float],
    limit_edges: int = 5,
) -> Dict[str, Any]:
    """Return compact top-N and bottom-N Bid x Ask ladder rows for UI Footprint Inspector."""
    rows = []
    for px, bq, sq in zip(row_prices, b_arr, s_arr):
        rows.append(
            {
                "price": px,
                "bid": round(sq, 2),   # Taker sells hitting Bid (left column)
                "ask": round(bq, 2),   # Taker buys lifting Ask (right column)
                "delta": round(bq - sq, 2),
                "total": round(bq + sq, 2),
            }
        )
    # Highest price at index 0 for display
    rev = list(reversed(rows))
    top_rows = rev[:limit_edges]
    bot_rows = rev[-limit_edges:] if len(rev) > limit_edges else []
    poc_row = max(rows, key=lambda r: r["total"]) if rows else None
    return {
        "rowCount": len(rows),
        "pocPrice": poc_row["price"] if poc_row else None,
        "topRows": top_rows,
        "botRows": bot_rows,
    }


def compute_signals_and_study(
    sym: str,
    candles: List[Dict[str, Any]],
    bar_minutes: int,
    walls: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Compute CoinGlass-exact Footprint Signals (`abs`, `trap`, `exh`, `div`, `sdiv`) +
    Finished Auction (`fin`) across historical + live candles, with forward-outcome study.
    """
    t0 = time.time()
    n = len(candles)
    if n < 12:
        return {"ok": True, "sym": sym.upper(), "signals": [], "study": {}, "fpTick": 0.0, "fpSource": "insufficient"}

    bsym = sym.upper().strip()
    if not bsym.endswith("USDT"):
        bsym += "USDT"
    bar_sec = bar_minutes * 60
    closes = [float(c["close"]) for c in candles]
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    opens = [float(c["open"]) for c in candles]
    times = [int(c["time"]) for c in candles]
    med_px = float(np.median(closes))
    fp_tick = round_thr(max(1e-6, 0.00035 * med_px * math.sqrt(bar_minutes / 15.0)))

    ema89 = _ema(closes, 89)
    ema233 = _ema(closes, 233)

    fp_buckets, fp_src = _load_parquet_fp_buckets(bsym, bar_sec, times[0], times[-1], fp_tick)

    # Build per-bar base volume array (use footprint sum if available else qvol / close)
    vol = np.zeros(n, dtype=float)
    buy_tot = np.zeros(n, dtype=float)
    sell_tot = np.zeros(n, dtype=float)
    delta_tot = np.zeros(n, dtype=float)
    bar_ladders: List[Optional[Tuple[List[float], List[float], List[float]]]] = [None] * n

    for i, c in enumerate(candles):
        ts = int(c["time"])
        b_map = fp_buckets.get(ts)
        if b_map and len(b_map) >= 2:
            # Build contiguous dense grid from min row to max row so interior/edge zero rows are explicit!
            min_p = min(b_map.keys())
            max_p = max(b_map.keys())
            n_r = min(260, max(1, int(round((max_p - min_p) / fp_tick)) + 1))
            r_pxs: List[float] = []
            b_arr: List[float] = []
            s_arr: List[float] = []
            for ri in range(n_r):
                rp = round(min_p + ri * fp_tick, 6)
                # Nearest lookup to handle float rounding cleanly
                val = b_map.get(rp)
                if val is None:
                    best_k = None
                    best_d = fp_tick * 0.25
                    for k_px in b_map.keys():
                        if abs(k_px - rp) <= best_d:
                            best_d = abs(k_px - rp)
                            best_k = k_px
                    val = b_map.get(best_k, (0.0, 0.0)) if best_k is not None else (0.0, 0.0)
                r_pxs.append(rp)
                b_arr.append(float(val[0]))
                s_arr.append(float(val[1]))
            # Trim outer completely-empty rows if any
            nz_idx = [idx for idx, (bq, sq) in enumerate(zip(b_arr, s_arr)) if (bq + sq) > 0]
            if nz_idx:
                u, p = nz_idx[0], nz_idx[-1]
                r_pxs = r_pxs[u : p + 1]
                b_arr = b_arr[u : p + 1]
                s_arr = s_arr[u : p + 1]
                bar_ladders[i] = (r_pxs, b_arr, s_arr)
                sb = sum(b_arr)
                ss = sum(s_arr)
                vol[i] = sb + ss
                buy_tot[i] = sb
                sell_tot[i] = ss
                delta_tot[i] = sb - ss
                continue

        # Fallback: kline-based volume/delta (ensures DIV + SDIV across full 5Y history!)
        qv = float(c.get("qvol", 0.0))
        mid = max(closes[i], 1e-12)
        vb = qv / mid
        tbq = float(c.get("taker_buy_qvol", 0.0))
        # Notice candle_rows from chart_payload stores qvol + cvd; reconstruct delta cleanly if needed
        if "taker_buy_qvol" in c:
            sb = tbq / mid
            ss = max(0.0, vb - sb)
        else:
            prev_cvd = float(candles[i - 1]["cvd"]) if i > 0 and "cvd" in candles[i - 1] else 0.0
            d_usd = float(c.get("cvd", 0.0)) - prev_cvd
            sb = max(0.0, 0.5 * (qv + d_usd) / mid)
            ss = max(0.0, 0.5 * (qv - d_usd) / mid)
        vol[i] = sb + ss
        buy_tot[i] = sb
        sell_tot[i] = ss
        delta_tot[i] = sb - ss

    raw_signals: List[Dict[str, Any]] = []

    def _near_wall(px: float, ts: int) -> Optional[Dict[str, Any]]:
        if not walls:
            return None
        best = None
        best_usd = 0.0
        for w in walls:
            if w["start_ts"] <= ts and (w["hit_ts"] is None or w["hit_ts"] >= ts - bar_sec):
                if abs(w["price"] - px) / max(px, 1e-12) <= 0.0055 and w["peak_usd"] > best_usd:
                    best = w
                    best_usd = w["peak_usd"]
        return best

    def _push(
        idx: int,
        typ: str,
        side: str,
        price: float,
        title: str,
        detail: str,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        lad = bar_ladders[idx]
        nw = _near_wall(price, times[idx])
        e233 = ema233[idx]
        ema_aligned = (closes[idx] < e233) if side == "sell" else (closes[idx] > e233)

        # Forward return evaluation (point-in-time closed bars only)
        entry = closes[idx]
        f4_pct = None
        f12_pct = None
        fav_pct = None
        adv_pct = None
        win_4 = None
        win_12 = None
        if idx + 4 < n and entry > 0:
            c4 = closes[idx + 4]
            f4_pct = round(((entry - c4) / entry * 100.0) if side == "sell" else ((c4 - entry) / entry * 100.0), 2)
            win_4 = f4_pct > 0
        fwd_end = min(n, idx + 13)
        if idx + 1 < fwd_end and entry > 0:
            sub_h = highs[idx + 1 : fwd_end]
            sub_l = lows[idx + 1 : fwd_end]
            if side == "sell":
                fav_pct = round((entry - min(sub_l)) / entry * 100.0, 2)
                adv_pct = round((max(sub_h) - entry) / entry * 100.0, 2)
            else:
                fav_pct = round((max(sub_h) - entry) / entry * 100.0, 2)
                adv_pct = round((entry - min(sub_l)) / entry * 100.0, 2)
        if idx + 12 < n and entry > 0:
            c12 = closes[idx + 12]
            f12_pct = round(((entry - c12) / entry * 100.0) if side == "sell" else ((c12 - entry) / entry * 100.0), 2)
            win_12 = f12_pct > 0

        c_idx = idx
        if extra and "confirmBar" in extra:
            c_idx = int(extra["confirmBar"])
        elif typ == "sdiv":
            c_idx = min(n - 2, idx + 3)
        causal_confirm_ts = int(times[c_idx]) if 0 <= c_idx < len(times) else int(times[idx] + (3 * bar_sec if typ == "sdiv" else 0))
        if typ == "sdiv" and idx + 3 >= len(times):
            causal_confirm_ts = int(times[idx] + 3 * bar_sec)
        item: Dict[str, Any] = {
            "i": idx,
            "t": typ,
            "typeName": SIGNAL_META[typ]["name"],
            "short": SIGNAL_META[typ]["short"],
            "side": side,
            "ts": times[idx],
            "isClosed": idx < (n - 1),
            "causalConfirmTs": causal_confirm_ts,
            "utc": datetime.fromtimestamp(times[idx], tz=timezone.utc).strftime("%m-%d %H:%M"),
            "price": round(price, 5),
            "close": round(entry, 5),
            "deltaPct": round(delta_tot[idx] / max(vol[idx], 1e-12) * 100.0, 1),
            "title": title,
            "detail": detail,
            "ema233Aligned": ema_aligned,
            "wallMatch": {"price": nw["price"], "peakUsd": nw["peak_usd"], "side": nw["side"]} if nw else None,
            "ladder": _extract_ladder_preview(lad[0], lad[1], lad[2]) if lad else None,
            "fwd4Pct": f4_pct,
            "fwd12Pct": f12_pct,
            "fav12Pct": fav_pct,
            "adv12Pct": adv_pct,
            "win4": win_4,
            "win12": win_12,
        }
        if extra:
            item.update(extra)
        raw_signals.append(item)

    # Pass 1: Bar-level signals (bars 5 .. n-2 closed bars)
    for l in range(5, n - 1):
        v_tot = vol[l]
        if v_tot <= 0:
            continue
        prior_v = [vol[e] for e in range(max(0, l - 20), l) if vol[e] > 0]
        if len(prior_v) < 5:
            continue
        med_v = statistics.median(prior_v)

        o_px, h_px, l_px, c_px = opens[l], highs[l], lows[l], closes[l]
        rng = h_px - l_px
        x_pos = (c_px - l_px) / rng if rng > 0 else 0.5
        d_bar = delta_tot[l]
        d_sum = buy_tot[l]
        c_sum = sell_tot[l]

        # ---- 1. DIV (Single-bar Price/Delta Divergence) ----
        if v_tot >= 0.8 * med_v:
            if c_px > o_px and d_bar < 0 and -d_bar >= 0.15 * v_tot:
                _push(l, "div", "sell", h_px, "Rally without taker buying",
                      f"Closed green (+{(c_px/max(o_px,1e-9)-1)*100:.2f}%) on negative delta ({d_bar/v_tot*100:.0f}%), bearish.")
            if c_px < o_px and d_bar > 0 and d_bar >= 0.15 * v_tot:
                _push(l, "div", "buy", l_px, "Drop without taker selling",
                      f"Closed red ({(c_px/max(o_px,1e-9)-1)*100:.2f}%) on positive delta (+{d_bar/v_tot*100:.0f}%), bullish.")

        lad = bar_ladders[l]
        if not lad or rng <= 0:
            continue
        r_pxs, b_arr, s_arr = lad
        w_rows = len(b_arr)

        # ---- 2. FIN (Finished Auction: zero at top or bottom of candle ladder) ----
        if w_rows >= 3 and v_tot >= 0.5 * med_v:
            top_bid = s_arr[-1]   # Taker sells at top row
            top_ask = b_arr[-1]   # Taker buys at top row
            bot_bid = s_arr[0]    # Taker sells at bottom row
            bot_ask = b_arr[0]    # Taker buys at bottom row
            prior3_hi = max(highs[max(0, l - 3) : l])
            prior3_lo = min(lows[max(0, l - 3) : l])
            top_wick = (h_px - max(o_px, c_px)) / rng
            bot_wick = (min(o_px, c_px) - l_px) / rng

            # Finished auction HIGH (0 x Ask OR Bid x 0 at extreme top)
            if (top_bid == 0 and top_ask > 0) or (top_ask == 0 and top_bid > 0):
                if h_px >= prior3_hi or top_wick >= 0.18 or x_pos <= 0.72 or _near_wall(h_px, times[l]) is not None:
                    zero_kind = "0 x Ask" if top_bid == 0 else "Bid x 0"
                    _push(
                        l, "fin", "sell", h_px,
                        f"Finished Auction TOP ({zero_kind})",
                        f"Top row @ {r_pxs[-1]} printed Bid {top_bid:.1f} x Ask {top_ask:.1f} ({zero_kind}). "
                        f"Two-way auction completed at bar high; upper wick {top_wick*100:.0f}%.",
                        extra={"printStr": f"{top_bid:.0f} x {top_ask:.0f}", "zeroSide": "bid" if top_bid == 0 else "ask"},
                    )

            # Finished auction LOW (Bid x 0 OR 0 x Ask at extreme bottom)
            if (bot_ask == 0 and bot_bid > 0) or (bot_bid == 0 and bot_ask > 0):
                if l_px <= prior3_lo or bot_wick >= 0.18 or x_pos >= 0.28 or _near_wall(l_px, times[l]) is not None:
                    zero_kind = "Bid x 0" if bot_ask == 0 else "0 x Ask"
                    _push(
                        l, "fin", "buy", l_px,
                        f"Finished Auction BOT ({zero_kind})",
                        f"Bottom row @ {r_pxs[0]} printed Bid {bot_bid:.1f} x Ask {bot_ask:.1f} ({zero_kind}). "
                        f"Two-way auction completed at bar low; lower wick {bot_wick*100:.0f}%.",
                        extra={"printStr": f"{bot_bid:.0f} x {bot_ask:.0f}", "zeroSide": "ask" if bot_ask == 0 else "bid"},
                    )

        # CoinGlass gate for abs / exh / trap: v_tot >= 0.8 * med_v and w_rows >= 5
        if v_tot < 0.8 * med_v or w_rows < 5:
            continue

        zone_n = max(2, round(0.2 * w_rows))
        top_b = sum(b_arr[-zone_n:])
        top_s = sum(s_arr[-zone_n:])
        bot_b = sum(b_arr[:zone_n])
        bot_s = sum(s_arr[:zone_n])

        # ---- 3. ABS (Absorption) ----
        if c_sum > 0 and bot_s / c_sum >= 0.30 and bot_s > 1.2 * bot_b and x_pos >= 0.60:
            _push(l, "abs", "buy", l_px, "Selling absorbed at the low",
                  f"{bot_s/c_sum*100:.0f}% of bar selling trapped in bottom {zone_n} rows ({bot_s:.0f} vs {bot_b:.0f} buy), closed top {(1-x_pos)*100:.0f}%.")
        if d_sum > 0 and top_b / d_sum >= 0.30 and top_b > 1.2 * top_s and x_pos <= 0.40:
            _push(l, "abs", "sell", h_px, "Buying absorbed at the high",
                  f"{top_b/d_sum*100:.0f}% of bar buying absorbed in top {zone_n} rows ({top_b:.0f} vs {top_s:.0f} sell), closed bottom {x_pos*100:.0f}%.")

        # ---- 4. EXH (Exhaustion: 10-bar extreme, outer 10% rows <= 2% volume) ----
        hi10 = max(highs[max(0, l - 10) : l])
        lo10 = min(lows[max(0, l - 10) : l])
        exh_n = max(1, round(0.10 * w_rows))
        top_vol10 = sum(b_arr[k] + s_arr[k] for k in range(w_rows - exh_n, w_rows))
        bot_vol10 = sum(b_arr[k] + s_arr[k] for k in range(0, exh_n))
        if h_px > hi10 and top_vol10 <= 0.02 * v_tot and x_pos <= 0.50:
            _push(l, "exh", "sell", h_px, "Buyer exhaustion at 10-bar high",
                  f"New 10-bar high @ {h_px} with only {top_vol10/v_tot*100:.2f}% volume in top 10% rows; buyers dried up.")
        if l_px < lo10 and bot_vol10 <= 0.02 * v_tot and x_pos >= 0.50:
            _push(l, "exh", "buy", l_px, "Seller exhaustion at 10-bar low",
                  f"New 10-bar low @ {l_px} with only {bot_vol10/v_tot*100:.2f}% volume in bottom 10% rows; sellers dried up.")

        # ---- 5. TRAP (Trapped Traders: 5-bar extreme + >=30% 1.5x dominance + <=3-bar reversal) ----
        hi5 = max(highs[max(0, l - 5) : l])
        lo5 = min(lows[max(0, l - 5) : l])
        if h_px > hi5 and d_sum > 0 and top_b / d_sum >= 0.30 and top_b > 1.5 * top_s:
            for i2 in range(l + 1, min(l + 4, n - 1)):
                if highs[i2] > h_px:
                    break
                if closes[i2] <= l_px + 0.25 * rng:
                    _push(l, "trap", "sell", h_px, "Trapped longs (Failed breakout)",
                          f"Broke 5-bar high with {top_b:.0f} top buying vs {top_s:.0f} sell; snapped back {i2-l} bars later below 25% range.",
                          extra={"confirmBar": i2, "confirmBars": i2 - l})
                    break
        if l_px < lo5 and c_sum > 0 and bot_s / c_sum >= 0.30 and bot_s > 1.5 * bot_b:
            for i2 in range(l + 1, min(l + 4, n - 1)):
                if lows[i2] < l_px:
                    break
                if closes[i2] >= h_px - 0.25 * rng:
                    _push(l, "trap", "buy", l_px, "Trapped shorts (Failed breakdown)",
                          f"Broke 5-bar low with {bot_s:.0f} bottom selling vs {bot_b:.0f} buy; rallied back {i2-l} bars later above 75% range.",
                          extra={"confirmBar": i2, "confirmBars": i2 - l})
                    break

    # Pass 2: SDIV (Swing CVD Divergence — 3-bar pivots within <=40 bars)
    cvd = np.cumsum(delta_tot)
    last_hi = -1
    last_lo = -1
    for a in range(3, n - 4):
        is_hi = True
        is_lo = True
        for e in range(a - 3, a + 4):
            if e == a:
                continue
            if (highs[e] >= highs[a]) if e < a else (highs[e] > highs[a]):
                is_hi = False
            if (lows[e] <= lows[a]) if e < a else (lows[e] < lows[a]):
                is_lo = False
        if not is_hi and not is_lo:
            continue
        pv = sorted(vol[e] for e in range(max(0, a - 20), a) if vol[e] > 0)
        d_thr = 0.25 * (pv[len(pv) // 2] if pv else 0.0)
        if is_hi:
            if last_hi >= 0 and (a - last_hi) <= 40 and highs[a] > highs[last_hi] and (cvd[last_hi] - cvd[a]) > d_thr:
                _push(a, "sdiv", "sell", highs[a], "Bearish Swing CVD Divergence",
                      f"Higher price high ({highs[a]} > {highs[last_hi]}) while CVD made lower high (gap -{cvd[last_hi]-cvd[a]:,.0f}).",
                      extra={"prevTs": times[last_hi], "prevPrice": round(highs[last_hi], 5)})
            last_hi = a
        if is_lo:
            if last_lo >= 0 and (a - last_lo) <= 40 and lows[a] < lows[last_lo] and (cvd[a] - cvd[last_lo]) > d_thr:
                _push(a, "sdiv", "buy", lows[a], "Bullish Swing CVD Divergence",
                      f"Lower price low ({lows[a]} < {lows[last_lo]}) while CVD made higher low (gap +{cvd[a]-cvd[last_lo]:,.0f}).",
                      extra={"prevTs": times[last_lo], "prevPrice": round(lows[last_lo], 5)})
            last_lo = a

    raw_signals.sort(key=lambda x: (-x["ts"], x["t"]))

    # Aggregate empirical signal study matrix
    study: Dict[str, Any] = {}
    for typ, meta in SIGNAL_META.items():
        grp = [s for s in raw_signals if s["t"] == typ]
        w4 = [s["fwd4Pct"] for s in grp if s["fwd4Pct"] is not None]
        w12 = [s["fwd12Pct"] for s in grp if s["fwd12Pct"] is not None]
        favs = [s["fav12Pct"] for s in grp if s["fav12Pct"] is not None]
        advs = [s["adv12Pct"] for s in grp if s["adv12Pct"] is not None]
        wall_hits = sum(1 for s in grp if s["wallMatch"] is not None)
        study[typ] = {
            "type": typ,
            "name": meta["name"],
            "short": meta["short"],
            "desc": meta["desc"],
            "count": len(grp),
            "buyCount": sum(1 for s in grp if s["side"] == "buy"),
            "sellCount": sum(1 for s in grp if s["side"] == "sell"),
            "win4Pct": round(sum(1 for v in w4 if v > 0) / len(w4) * 100.0, 1) if w4 else None,
            "win12Pct": round(sum(1 for v in w12 if v > 0) / len(w12) * 100.0, 1) if w12 else None,
            "avgRet4Pct": round(sum(w4) / len(w4), 2) if w4 else None,
            "avgRet12Pct": round(sum(w12) / len(w12), 2) if w12 else None,
            "avgFavPct": round(sum(favs) / len(favs), 2) if favs else None,
            "avgAdvPct": round(sum(advs) / len(advs), 2) if advs else None,
            "wallAligned": wall_hits,
        }

    # Include latest closed bar ladder so the live Inspector works immediately even without clicking a signal
    latest_ladders = {}
    for i in range(max(0, n - 24), n):
        lad = bar_ladders[i]
        if lad:
            latest_ladders[str(times[i])] = _extract_ladder_preview(lad[0], lad[1], lad[2], limit_edges=8)

    return {
        "ok": True,
        "sym": sym.upper(),
        "barMinutes": bar_minutes,
        "fpTick": fp_tick,
        "fpSource": fp_src,
        "fpCoveredBars": sum(1 for x in bar_ladders if x is not None),
        "totalBars": n,
        "totalSignals": len(raw_signals),
        "signals": raw_signals[:600],
        "study": study,
        "recentLadders": latest_ladders,
        "computeMs": round((time.time() - t0) * 1000.0, 1),
    }


if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    from liquidation_terminal.server.inhouse_liq_engine import build_chart_payload
    cp = build_chart_payload("SOL", tf="15m", window="7d", model_id=1, mode="coin")
    res = compute_signals_and_study("SOL", cp["candles"], cp["barMinutes"], cp["walls"])
    print(f"SOL 15m 7d Signals={res['totalSignals']} fpTick={res['fpTick']} fpBars={res['fpCoveredBars']}/{res['totalBars']} ({res['fpSource']}) in {res['computeMs']}ms")
    for k, st in res["study"].items():
        print(f"  {st['short']:5s} ({st['name']:17s}): n={st['count']:3d} (B={st['buyCount']:2d}/S={st['sellCount']:2d}) | Win4b={st['win4Pct']}% Win12b={st['win12Pct']}% | AvgFav={st['avgFavPct']}% WallAlign={st['wallAligned']}")
    for s in res["signals"][:6]:
        print("   ->", s["utc"], s["short"], s["side"], s["title"], "| price=", s["price"])
