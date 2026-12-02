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


def tick_idx_half_up(px: float, step: float) -> int:
    """Deterministic half-up integer tick index matching JS Math.floor(px / step + 0.5)."""
    if not (step > 0):
        return 0
    return int(math.floor(float(px) / float(step) + 0.5 + 1e-12))


def bin_price_half_up(px: float, step: float) -> float:
    """Deterministic half-up price bucket aligned 1:1 between Python backend and TS UI."""
    if not (step > 0):
        return round(float(px), 6)
    return round(tick_idx_half_up(px, step) * float(step), 6)


def compute_ladder_analytics(
    rows_list: List[List[float]],
    fp_tick: float,
    close_px: float = 0.0,
    imb_ratio: float = 3.0,
    stack_min: int = 3,
    va_pct: float = 0.70,
    intra_min_max: Optional[Tuple[float, float]] = None,
) -> Dict[str, Any]:
    """
    Compute institutional Footprint bar metrics from ascending `[price, bid_qty, ask_qty]` rows:
      - POC (max total row volume, ties broken toward close_px)
      - 70% Value Area (`vah`, `val`) via CME/Sierra dual-row expansion around POC
      - Diagonal Bid/Ask Imbalance (`buyImbPrices`, `sellImbPrices` at >= imb_ratio, default 300%)
      - Stacked Imbalance Zones (`stackedBuy`, `stackedSell` for >= stack_min consecutive rows)
      - Finished (`zeroTop`, `zeroBot`) vs Unfinished (`unfinishedTop`, `unfinishedBot`) auctions
      - Intrabar `minDelta` / `maxDelta` and `deltaPct`
    """
    m = len(rows_list)
    if m == 0:
        return {
            "poc": round(close_px, 6),
            "vah": round(close_px, 6),
            "val": round(close_px, 6),
            "vol": 0.0,
            "delta": 0.0,
            "deltaPct": 0.0,
            "minDelta": 0.0,
            "maxDelta": 0.0,
            "zeroTop": False,
            "zeroBot": False,
            "unfinishedTop": False,
            "unfinishedBot": False,
            "buyImbPrices": [],
            "sellImbPrices": [],
            "stackedBuy": [],
            "stackedSell": [],
        }

    step = max(float(fp_tick), 1e-8)
    row_vols: List[float] = []
    tot_bid = 0.0
    tot_ask = 0.0
    poc_i = 0
    poc_v = -1.0
    for idx, r in enumerate(rows_list):
        px, bq, aq = float(r[0]), float(r[1]), float(r[2])
        tot_bid += bq
        tot_ask += aq
        rv = bq + aq
        row_vols.append(rv)
        if rv > poc_v or (abs(rv - poc_v) <= 1e-12 and close_px > 0 and abs(px - close_px) < abs(float(rows_list[poc_i][0]) - close_px)):
            poc_v = rv
            poc_i = idx

    tot_vol = tot_bid + tot_ask
    net_delta = tot_ask - tot_bid
    delta_pct = (net_delta / tot_vol * 100.0) if tot_vol > 0 else 0.0

    # 1. 70% Value Area (CME / Sierra Chart dual-row comparison outward from POC)
    target_va = max(0.0, min(1.0, float(va_pct))) * tot_vol
    lo_i = poc_i
    hi_i = poc_i
    acc_va = row_vols[poc_i]
    while acc_va + 1e-12 < target_va and (lo_i > 0 or hi_i < m - 1):
        up_cnt = min(2, m - 1 - hi_i)
        dn_cnt = min(2, lo_i)
        if up_cnt == 0:
            lo_i -= dn_cnt
            acc_va += sum(row_vols[lo_i : lo_i + dn_cnt])
        elif dn_cnt == 0:
            acc_va += sum(row_vols[hi_i + 1 : hi_i + 1 + up_cnt])
            hi_i += up_cnt
        else:
            up_v = sum(row_vols[hi_i + 1 : hi_i + 1 + up_cnt])
            dn_v = sum(row_vols[lo_i - dn_cnt : lo_i])
            if up_v >= dn_v:
                hi_i += up_cnt
                acc_va += up_v
            else:
                lo_i -= dn_cnt
                acc_va += dn_v

    poc_px = float(rows_list[poc_i][0])
    val_px = float(rows_list[lo_i][0])
    vah_px = float(rows_list[hi_i][0])

    # 2. Diagonal Bid/Ask Imbalances (Ask[i] vs Bid[i-1], Bid[i] vs Ask[i+1])
    ratio = max(1.2, float(imb_ratio))
    min_sig_qty = max(1e-6, 0.015 * (tot_vol / max(1, m)))
    max_adj_gap = step * 1.55
    buy_flags = [False] * m
    sell_flags = [False] * m
    buy_imb_pxs: List[float] = []
    sell_imb_pxs: List[float] = []

    for idx in range(m):
        px_i, bid_i, ask_i = float(rows_list[idx][0]), float(rows_list[idx][1]), float(rows_list[idx][2])
        if idx >= 1:
            px_dn, bid_dn = float(rows_list[idx - 1][0]), float(rows_list[idx - 1][1])
            if (px_i - px_dn) <= max_adj_gap and ask_i >= min_sig_qty and ask_i >= ratio * max(bid_dn, 1e-9):
                buy_flags[idx] = True
                buy_imb_pxs.append(px_i)
        if idx <= m - 2:
            px_up, ask_up = float(rows_list[idx + 1][0]), float(rows_list[idx + 1][2])
            if (px_up - px_i) <= max_adj_gap and bid_i >= min_sig_qty and bid_i >= ratio * max(ask_up, 1e-9):
                sell_flags[idx] = True
                sell_imb_pxs.append(px_i)

    def _extract_stacks(flags: List[bool]) -> List[List[float]]:
        zones: List[List[float]] = []
        run_s = -1
        for k in range(m):
            contiguous = k > 0 and (float(rows_list[k][0]) - float(rows_list[k - 1][0])) <= max_adj_gap
            if flags[k] and (run_s < 0 or contiguous):
                if run_s < 0:
                    run_s = k
            else:
                if run_s >= 0 and (k - run_s) >= stack_min:
                    zones.append([float(rows_list[run_s][0]), float(rows_list[k - 1][0]), k - run_s])
                run_s = k if flags[k] else -1
        if run_s >= 0 and (m - run_s) >= stack_min:
            zones.append([float(rows_list[run_s][0]), float(rows_list[m - 1][0]), m - run_s])
        return zones

    stacked_buy = _extract_stacks(buy_flags)
    stacked_sell = _extract_stacks(sell_flags)

    top_r = rows_list[-1]
    bot_r = rows_list[0]
    zero_top = m >= 3 and (float(top_r[1]) == 0.0 or float(top_r[2]) == 0.0)
    zero_bot = m >= 3 and (float(bot_r[1]) == 0.0 or float(bot_r[2]) == 0.0)
    unfin_top = m >= 3 and float(top_r[1]) > 0.0 and float(top_r[2]) > 0.0
    unfin_bot = m >= 3 and float(bot_r[1]) > 0.0 and float(bot_r[2]) > 0.0

    if intra_min_max is not None:
        mn_d = min(0.0, float(intra_min_max[0]), net_delta)
        mx_d = max(0.0, float(intra_min_max[1]), net_delta)
    else:
        # Conservative row-sweep bound when sub-bar chronological path is unavailable
        neg_row_sum = sum(min(0.0, float(r[2]) - float(r[1])) for r in rows_list)
        pos_row_sum = sum(max(0.0, float(r[2]) - float(r[1])) for r in rows_list)
        mn_d = min(0.0, net_delta, max(neg_row_sum, min(0.0, net_delta) - 0.35 * abs(neg_row_sum - min(0.0, net_delta))))
        mx_d = max(0.0, net_delta, min(pos_row_sum, max(0.0, net_delta) + 0.35 * abs(pos_row_sum - max(0.0, net_delta))))

    return {
        "poc": round(poc_px, 6),
        "vah": round(vah_px, 6),
        "val": round(val_px, 6),
        "vol": round(tot_vol, 2),
        "delta": round(net_delta, 2),
        "deltaPct": round(delta_pct, 1),
        "minDelta": round(mn_d, 2),
        "maxDelta": round(mx_d, 2),
        "zeroTop": zero_top,
        "zeroBot": zero_bot,
        "unfinishedTop": unfin_top,
        "unfinishedBot": unfin_bot,
        "buyImbPrices": buy_imb_pxs,
        "sellImbPrices": sell_imb_pxs,
        "stackedBuy": stacked_buy,
        "stackedSell": stacked_sell,
    }


def _ema(arr: List[float], span: int) -> List[float]:
    if not arr:
        return []
    alpha = 2.0 / (span + 1.0)
    out = [arr[0]]
    for x in arr[1:]:
        out.append(alpha * x + (1.0 - alpha) * out[-1])
    return out


_LIVE_FP_CACHE: Dict[Tuple[str, int, float], Dict[str, Any]] = {}
_LIVE_1M_KLINE_CACHE: Dict[str, Tuple[float, List[Tuple[int, float, float, float, float, float, float]]]] = {}
_FP_COOLDOWN_UNTIL: float = 0.0
_FP_FAPI_GEO_BLOCKED: bool = False


def _fp_vision_symbol(bsym: str) -> str:
    if bsym == "XAUUSDT":
        return "PAXGUSDT"
    if bsym.startswith("1000") and len(bsym) > 8:
        return bsym[4:]
    return bsym


def _fetch_live_1m_klines(bsym: str, start_ms: int, end_ms: int, max_batches: int = 8) -> List[Tuple[int, float, float, float, float, float, float]]:
    """Fetch bounded 1m Binance Futures klines backwards from end_ms (falling back to data-api.binance.vision on 451)."""
    global _FP_COOLDOWN_UNTIL, _FP_FAPI_GEO_BLOCKED
    now_s = time.time()
    cached = _LIVE_1M_KLINE_CACHE.get(bsym)
    if cached and (now_s - cached[0]) < 45.0:
        rows = cached[1]
        if rows and rows[0][0] * 1000 <= start_ms + 120000 and rows[-1][0] * 1000 >= end_ms - 180000:
            return rows
    if now_s < _FP_COOLDOWN_UNTIL:
        return cached[1] if cached else []

    out: List[Tuple[int, float, float, float, float, float, float]] = []
    cur_end = end_ms
    use_vision = _FP_FAPI_GEO_BLOCKED
    for _ in range(max_batches):
        if not use_vision:
            url = f"https://fapi.binance.com/fapi/v1/klines?symbol={bsym}&interval=1m&endTime={cur_end}&limit=1500"
        else:
            vsym = _fp_vision_symbol(bsym)
            url = f"https://data-api.binance.vision/api/v3/klines?symbol={vsym}&interval=1m&endTime={cur_end}&limit=1000"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "TradingStrategies-InHouseFP/1.0"})
            with urllib.request.urlopen(req, timeout=6.0) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as herr:
            if not use_vision and herr.code in (451, 403):
                _FP_FAPI_GEO_BLOCKED = True
                use_vision = True
                continue
            if herr.code in (418, 429):
                _FP_COOLDOWN_UNTIL = time.time() + 65.0
            break
        except Exception:
            break
        if not raw:
            break
        batch_cap = 1000 if use_vision else 1500
        scale = 0.001 if (use_vision and bsym.startswith("1000") and not _fp_vision_symbol(bsym).startswith("1000")) else 1.0
        inv_s = 1.0 / scale
        parsed = [
            (
                int(r[0]) // 1000,
                float(r[1]) * inv_s,
                float(r[2]) * inv_s,
                float(r[3]) * inv_s,
                float(r[4]) * inv_s,
                float(r[5]) * scale,
                float(r[9]) * scale,
            )
            for r in raw
        ]
        out = parsed + out
        first_ms = int(raw[0][0])
        if first_ms <= start_ms or len(raw) < batch_cap:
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
    """Distribute 1m bar's exact taker buy (ask) & taker sell (bid) across price ticks [l_1m..h_1m] in base qty."""
    ask_tot = max(0.0, min(vol_b, tb_b))
    bid_tot = max(0.0, vol_b - ask_tot)
    if (ask_tot + bid_tot) <= 0 or fp_tick <= 0:
        return
    k_lo = tick_idx_half_up(l_1m, fp_tick)
    k_hi = max(k_lo, tick_idx_half_up(h_1m, fp_tick))
    if (k_hi - k_lo) > 120:
        k_lo = tick_idx_half_up(min(o_1m, c_1m), fp_tick)
        k_hi = max(k_lo, tick_idx_half_up(max(o_1m, c_1m), fp_tick))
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


def _fetch_live_agg_trades(
    bsym: str,
    start_ms: int,
    end_ms: int,
    max_batches: int = 14,
    after_agg_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Fetch Binance Futures aggTrades with deterministic agg_trade_id deduplication (falling back to binance.vision on 451).
    - When `after_agg_id` is supplied, paginates forward from `after_agg_id + 1` (incremental forming-bar catch-up).
    - Otherwise paginates backward from NOW down to `start_ms` so the live forming bar is NEVER truncated.
    """
    global _FP_COOLDOWN_UNTIL, _FP_FAPI_GEO_BLOCKED
    if time.time() < _FP_COOLDOWN_UNTIL:
        return []
    dedup_by_id: Dict[int, Dict[str, Any]] = {}
    use_vision = _FP_FAPI_GEO_BLOCKED

    def _agg_url(fid: Optional[int]) -> str:
        if not use_vision:
            base = f"https://fapi.binance.com/fapi/v1/aggTrades?symbol={bsym}&limit=1000"
        else:
            vsym = _fp_vision_symbol(bsym)
            base = f"https://data-api.binance.vision/api/v3/aggTrades?symbol={vsym}&limit=1000"
        return f"{base}&fromId={fid}" if fid is not None else base

    def _norm_row(r: Dict[str, Any]) -> Dict[str, Any]:
        if use_vision and bsym.startswith("1000") and not _fp_vision_symbol(bsym).startswith("1000"):
            return {**r, "p": str(float(r["p"]) * 1000.0), "q": str(float(r["q"]) * 0.001)}
        return r

    if after_agg_id is not None and after_agg_id > 0:
        cur_id = int(after_agg_id) + 1
        for _ in range(min(4, max_batches)):
            url = _agg_url(cur_id)
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "TradingStrategies-InHouseFP/1.0"})
                with urllib.request.urlopen(req, timeout=4.5) as resp:
                    rows = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as herr:
                if not use_vision and herr.code in (451, 403):
                    _FP_FAPI_GEO_BLOCKED = True
                    use_vision = True
                    continue
                if herr.code in (418, 429):
                    _FP_COOLDOWN_UNTIL = time.time() + 65.0
                break
            except Exception:
                break
            if not rows:
                break
            for r in rows:
                aid = int(r["a"])
                if aid > after_agg_id and int(r["T"]) >= start_ms:
                    dedup_by_id[aid] = _norm_row(r)
            last_id = int(rows[-1]["a"])
            if len(rows) < 1000 or int(rows[-1]["T"]) >= end_ms:
                break
            cur_id = last_id + 1
        return [dedup_by_id[k] for k in sorted(dedup_by_id.keys())]

    from_id: Optional[int] = None
    for _ in range(max_batches):
        url = _agg_url(from_id)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "TradingStrategies-InHouseFP/1.0"})
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as herr:
            if not use_vision and herr.code in (451, 403):
                _FP_FAPI_GEO_BLOCKED = True
                use_vision = True
                continue
            if herr.code in (418, 429):
                _FP_COOLDOWN_UNTIL = time.time() + 65.0
            break
        except Exception:
            break
        if not rows:
            break
        for r in rows:
            ts_m = int(r["T"])
            if ts_m >= start_ms:
                dedup_by_id[int(r["a"])] = _norm_row(r)
        first_ts = int(rows[0]["T"])
        first_id = int(rows[0]["a"])
        if first_ts <= start_ms or first_id <= 0 or (from_id is None and len(rows) < 1000):
            break
        next_from = max(0, first_id - 1000)
        if from_id is not None and next_from >= from_id:
            break
        from_id = next_from
    return [dedup_by_id[k] for k in sorted(dedup_by_id.keys())]


def _load_parquet_fp_buckets_ex(
    bsym: str,
    bar_sec: int,
    t_min: int,
    t_max: int,
    fp_tick: float,
) -> Tuple[Dict[int, Dict[float, Tuple[float, float]]], str, Dict[str, Any]]:
    """
    Load and bin historical 1m footprint parquet + 1m kline gap fill + live aggTrades
    onto `(bar_ts -> row_px -> (buy_ask_qty, sell_bid_qty))` in strict base-asset units,
    plus intrabar min/max delta excursions and exact live forming-bar WebSocket seam metadata.
    """
    pq_path = os.path.join(HIST_FOOTPRINT_DIR, f"{bsym}_agg_footprint.parquet")
    out: Dict[int, Dict[float, Tuple[float, float]]] = {}
    intra_minmax: Dict[int, Tuple[float, float]] = {}
    src = "kline-only"
    max_raw_1m_ts = 0

    if os.path.exists(pq_path):
        try:
            import duckdb

            con = duckdb.connect()
            rows = con.execute(
                f"""
                SELECT (bar_1m // {int(bar_sec)}) * {int(bar_sec)} AS bts,
                       CAST(FLOOR(price_bucket / {float(fp_tick)} + 0.5) AS BIGINT) * {float(fp_tick)} AS rpx,
                       SUM(buy_qty) AS bq,
                       SUM(sell_qty) AS sq
                FROM "{pq_path}"
                WHERE bar_1m >= {int(t_min)} AND bar_1m < {int(t_max + bar_sec)}
                GROUP BY 1, 2
                ORDER BY 1 ASC, 2 ASC
                """
            ).fetchall()
            sub_d_rows = con.execute(
                f"""
                SELECT (bar_1m // {int(bar_sec)}) * {int(bar_sec)} AS bts,
                       bar_1m,
                       SUM(buy_qty - sell_qty) AS net_d
                FROM "{pq_path}"
                WHERE bar_1m >= {int(t_min)} AND bar_1m < {int(t_max + bar_sec)}
                GROUP BY 1, 2
                ORDER BY 1 ASC, 2 ASC
                """
            ).fetchall()
            con.close()
            for bts, rpx, bq, sq in rows:
                bi = int(bts)
                rp = bin_price_half_up(float(rpx), fp_tick)
                d = out.setdefault(bi, {})
                prev_b, prev_s = d.get(rp, (0.0, 0.0))
                d[rp] = (prev_b + float(bq or 0.0), prev_s + float(sq or 0.0))
            cur_b: Optional[int] = None
            run_d = 0.0
            mn_d = 0.0
            mx_d = 0.0
            for bts, b1m, net_d in sub_d_rows:
                bi = int(bts)
                b1i = int(b1m)
                if b1i > max_raw_1m_ts:
                    max_raw_1m_ts = b1i
                if cur_b != bi:
                    if cur_b is not None:
                        intra_minmax[cur_b] = (mn_d, mx_d)
                    cur_b = bi
                    run_d = 0.0
                    mn_d = 0.0
                    mx_d = 0.0
                run_d += float(net_d or 0.0)
                if run_d < mn_d:
                    mn_d = run_d
                if run_d > mx_d:
                    mx_d = run_d
            if cur_b is not None:
                intra_minmax[cur_b] = (mn_d, mx_d)
            if out:
                src = "parquet+live-aggTrades"
        except Exception:
            pass

    now_ms = int(time.time() * 1000)
    now_sec = now_ms // 1000
    forming_bar_ts = (now_sec // bar_sec) * bar_sec
    # Last FULLY covered parquet bar (a partial final parquet bar must still receive 1m-kline completion!)
    full_pq_cutoff = ((max_raw_1m_ts + 60) // bar_sec) * bar_sec - bar_sec if max_raw_1m_ts > 0 else 0
    max_tail_span = max(3600, min(14400, 3 * bar_sec))
    gap_start_sec = max(t_min, full_pq_cutoff + bar_sec) if full_pq_cutoff > 0 else max(t_min, t_max - max_tail_span)
    if (t_max - gap_start_sec) > max_tail_span:
        gap_start_sec = max(t_min, min(forming_bar_ts, t_max - max_tail_span))

    agg_bars: Dict[int, Dict[float, Tuple[float, float]]] = {}
    last_agg_id = 0
    last_trade_ts_ms = 0
    forming_exact_agg = False

    if gap_start_sec <= now_sec and t_max >= now_sec - 14 * 86400:
        ck = (bsym, bar_sec, fp_tick)
        cached_entry = _LIVE_FP_CACHE.get(ck)
        now_f = time.time()

        def _ingest_trades_into_state(
            trades_in: List[Dict[str, Any]],
            tail_map: Dict[int, Dict[float, Tuple[float, float]]],
            run_state: Dict[int, List[float]],
            drop_first_partial: bool,
        ) -> Tuple[int, int]:
            if not trades_in:
                return 0, 0
            first_tr_bar = (int(trades_in[0]["T"]) // 1000 // bar_sec) * bar_sec
            hi_aid = 0
            hi_tms = 0
            for tr in trades_in:
                tms = int(tr["T"])
                aid = int(tr["a"])
                ts_sec = (tms // 1000 // bar_sec) * bar_sec
                if drop_first_partial and ts_sec == first_tr_bar and first_tr_bar > gap_start_sec and ts_sec < forming_bar_ts:
                    continue
                px = float(tr["p"])
                qty = float(tr["q"])
                rp = bin_price_half_up(px, fp_tick)
                is_sell = bool(tr["m"])  # m=True => buyer was maker => taker SELL (bid)
                d_t = tail_map.setdefault(ts_sec, {})
                pb, ps = d_t.get(rp, (0.0, 0.0))
                d_t[rp] = (pb, ps + qty) if is_sell else (pb + qty, ps)
                st = run_state.setdefault(ts_sec, [0.0, 0.0, 0.0])  # [cur_d, min_d, max_d]
                st[0] += -qty if is_sell else qty
                if st[0] < st[1]:
                    st[1] = st[0]
                if st[0] > st[2]:
                    st[2] = st[0]
                if aid > hi_aid:
                    hi_aid = aid
                if tms > hi_tms:
                    hi_tms = tms
            return hi_aid, hi_tms

        if cached_entry and (now_f - float(cached_entry.get("ts", 0.0))) < 120.0:
            tail_map = cached_entry["tail_map"]
            run_state = cached_entry["run_state"]
            last_agg_id = int(cached_entry.get("last_agg_id", 0))
            last_trade_ts_ms = int(cached_entry.get("last_trade_ts_ms", 0))
            # Incremental forming-bar catch-up when cache is > 2.0s old (1 lightweight REST call, zero duplicate IDs)
            if (now_f - float(cached_entry.get("ts", 0.0))) >= 2.0 and last_agg_id > 0:
                inc_trades = _fetch_live_agg_trades(
                    bsym,
                    max(gap_start_sec * 1000, last_trade_ts_ms - 5000),
                    now_ms + 2000,
                    max_batches=4,
                    after_agg_id=last_agg_id,
                )
                if inc_trades:
                    hi_a, hi_t = _ingest_trades_into_state(inc_trades, tail_map, run_state, drop_first_partial=False)
                    last_agg_id = max(last_agg_id, hi_a)
                    last_trade_ts_ms = max(last_trade_ts_ms, hi_t)
                cached_entry["ts"] = now_f
                cached_entry["last_agg_id"] = last_agg_id
                cached_entry["last_trade_ts_ms"] = last_trade_ts_ms
        else:
            trades = _fetch_live_agg_trades(bsym, gap_start_sec * 1000, now_ms + 2000, max_batches=14)
            if trades:
                tail_map = {}
                run_state = {}
                truncated = len(trades) >= 13000 and int(trades[0]["T"]) > gap_start_sec * 1000 + 5000
                last_agg_id, last_trade_ts_ms = _ingest_trades_into_state(
                    trades, tail_map, run_state, drop_first_partial=truncated,
                )
                # Ensure the current forming bar wasn't itself truncated on ultra-active 4h/1d bars
                first_tr_ms = int(trades[0]["T"])
                forming_complete = first_tr_ms <= (forming_bar_ts * 1000 + 5000)
                cached_entry = {
                    "ts": now_f,
                    "tail_map": tail_map,
                    "run_state": run_state,
                    "last_agg_id": last_agg_id,
                    "last_trade_ts_ms": last_trade_ts_ms,
                    "forming_complete": forming_complete,
                }
                _LIVE_FP_CACHE[ck] = cached_entry
            elif cached_entry:
                tail_map = cached_entry["tail_map"]
                run_state = cached_entry["run_state"]
                last_agg_id = int(cached_entry.get("last_agg_id", 0))
                last_trade_ts_ms = int(cached_entry.get("last_trade_ts_ms", 0))
            else:
                tail_map = {}
                run_state = {}

        forming_complete_flag = bool((cached_entry or {}).get("forming_complete", True))
        for bts, bmap in tail_map.items():
            if t_min <= bts <= t_max and bts > full_pq_cutoff:
                # If a long-TF forming bar (e.g. 4h) started before our 14k aggTrades lookback, let 1m-kline + agg stitch handle or keep if complete
                if bts == forming_bar_ts and not forming_complete_flag and bar_sec >= 1800:
                    continue
                agg_bars[bts] = {px: (vals[0], vals[1]) for px, vals in bmap.items()}
                if bts in run_state:
                    intra_minmax[bts] = (float(run_state[bts][1]), float(run_state[bts][2]))
                if bts == forming_bar_ts:
                    forming_exact_agg = True

    # Fill any multi-hour/multi-day gap between max_raw_1m_ts (parquet) and live aggTrades via exact 1m Binance klines!
    used_1m_fill = False
    if t_max >= now_sec - 14 * 86400:
        fill_start = max(t_min, ((max_raw_1m_ts + 60) if max_raw_1m_ts > 0 else max(t_min, t_max - 8 * 86400)))
        fill_end = min(now_sec, t_max + bar_sec)
        if fill_start <= fill_end:
            kl_1m = _fetch_live_1m_klines(bsym, fill_start * 1000, fill_end * 1000, max_batches=8)
            sub_run: Dict[int, List[float]] = {}
            for ts_1m, o_1, h_1, l_1, c_1, v_1, tb_1 in kl_1m:
                if max_raw_1m_ts > 0 and ts_1m <= max_raw_1m_ts:
                    continue
                bts = (ts_1m // bar_sec) * bar_sec
                if bts < t_min or bts > t_max or bts in agg_bars:
                    continue
                b_map = out.setdefault(bts, {})
                _distribute_1m_subbar(b_map, o_1, h_1, l_1, c_1, v_1, tb_1, fp_tick)
                ask_1 = max(0.0, min(v_1, tb_1))
                bid_1 = max(0.0, v_1 - ask_1)
                st = sub_run.setdefault(bts, [0.0, 0.0, 0.0])
                st[0] += ask_1 - bid_1
                if st[0] < st[1]:
                    st[1] = st[0]
                if st[0] > st[2]:
                    st[2] = st[0]
                used_1m_fill = True
            for bts, st in sub_run.items():
                if bts not in intra_minmax:
                    intra_minmax[bts] = (st[1], st[2])

    for bts, bmap in agg_bars.items():
        out[bts] = bmap

    if agg_bars or used_1m_fill:
        parts = []
        if max_raw_1m_ts > 0:
            parts.append("parquet")
        if used_1m_fill:
            parts.append("1m-kline")
        if agg_bars:
            parts.append("live-aggTrades")
        src = "+".join(parts)

    meta = {
        "intra_minmax": intra_minmax,
        "forming_bar_ts": forming_bar_ts,
        "last_agg_id": last_agg_id if forming_exact_agg else 0,
        "last_trade_ts_ms": last_trade_ts_ms if forming_exact_agg else 0,
        "forming_exact_agg": forming_exact_agg,
    }
    return out, src, meta


def _load_parquet_fp_buckets(
    bsym: str,
    bar_sec: int,
    t_min: int,
    t_max: int,
    fp_tick: float,
) -> Tuple[Dict[int, Dict[float, Tuple[float, float]]], str]:
    """Backward-compatible 2-tuple wrapper returning `(fp_buckets, fp_src)`."""
    out, src, _ = _load_parquet_fp_buckets_ex(bsym, bar_sec, t_min, t_max, fp_tick)
    return out, src


def build_footprint_bars(
    sym: str,
    candles: List[Dict[str, Any]],
    bar_minutes: int,
    start_ts: Optional[int] = None,
    end_ts: Optional[int] = None,
    max_bars: int = 450,
    tick_mult: float = 1.0,
    imb_ratio: float = 3.0,
) -> Dict[str, Any]:
    """Return full Bid x Ask cell matrices + POC/VA/Imbalance/Delta telemetry for Footprint rendering."""
    t0 = time.time()
    if not candles:
        return {"ok": True, "sym": sym.upper(), "fpTick": 0.0, "baseFpTick": 0.0, "bars": {}, "fpSource": "empty"}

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
    base_fp_tick = round_thr(max(1e-6, 0.00035 * med_px * math.sqrt(bar_minutes / 15.0)))
    mult_clean = max(0.25, min(25.0, float(tick_mult or 1.0)))
    fp_tick = round_thr(base_fp_tick * mult_clean) if abs(mult_clean - 1.0) > 1e-6 else base_fp_tick
    t_min = int(sub[0]["time"])
    t_max = int(sub[-1]["time"])
    fp_buckets, fp_src, fp_meta = _load_parquet_fp_buckets_ex(bsym, bar_sec, t_min, t_max, fp_tick)
    intra_minmax: Dict[int, Tuple[float, float]] = fp_meta.get("intra_minmax", {})

    # Keep only bars that actually have footprint rows (capped at latest max_bars matched bars!)
    matched_sub = [c for c in sub if int(c["time"]) in fp_buckets]
    if len(matched_sub) > max_bars:
        matched_sub = matched_sub[-max_bars:]
    sub = matched_sub

    bars_out: Dict[str, Any] = {}
    cum_delta = 0.0
    for c in sub:
        ts = int(c["time"])
        b_map = fp_buckets.get(ts)
        if not b_map:
            continue
        k_min = min(tick_idx_half_up(px, fp_tick) for px in b_map.keys())
        k_max = max(tick_idx_half_up(px, fp_tick) for px in b_map.keys())
        if (k_max - k_min + 1) > 220:
            # Center dense 220-row window around POC/close if an extreme flash-wick spans >220 ticks
            k_cl = tick_idx_half_up(float(c.get("close", med_px)), fp_tick)
            k_min = max(k_min, k_cl - 110)
            k_max = min(k_max, k_min + 219)

        idx_lookup: Dict[int, Tuple[float, float]] = {}
        for px_k, (bq_v, sq_v) in b_map.items():
            ki = tick_idx_half_up(px_k, fp_tick)
            pb, ps = idx_lookup.get(ki, (0.0, 0.0))
            idx_lookup[ki] = (pb + float(bq_v), ps + float(sq_v))

        rows_list: List[List[float]] = []
        for ki in range(k_min, k_max + 1):
            rp = round(ki * fp_tick, 6)
            bq, sq = idx_lookup.get(ki, (0.0, 0.0))
            rows_list.append([rp, round(sq, 2), round(bq, 2)])  # [price, bid(sell), ask(buy)]

        while rows_list and (rows_list[0][1] + rows_list[0][2]) == 0:
            rows_list.pop(0)
        while rows_list and (rows_list[-1][1] + rows_list[-1][2]) == 0:
            rows_list.pop()
        if not rows_list:
            continue

        metrics = compute_ladder_analytics(
            rows_list,
            fp_tick=fp_tick,
            close_px=float(c.get("close", 0.0)),
            imb_ratio=imb_ratio,
            stack_min=3,
            va_pct=0.70,
            intra_min_max=intra_minmax.get(ts),
        )
        cum_delta += float(metrics["delta"])
        bars_out[str(ts)] = {
            "poc": metrics["poc"],
            "vah": metrics["vah"],
            "val": metrics["val"],
            "delta": metrics["delta"],
            "deltaPct": metrics["deltaPct"],
            "minDelta": metrics["minDelta"],
            "maxDelta": metrics["maxDelta"],
            "cumDelta": round(cum_delta, 2),
            "vol": metrics["vol"],
            "zeroTop": metrics["zeroTop"],
            "zeroBot": metrics["zeroBot"],
            "unfinishedTop": metrics["unfinishedTop"],
            "unfinishedBot": metrics["unfinishedBot"],
            "buyImbPrices": metrics["buyImbPrices"],
            "sellImbPrices": metrics["sellImbPrices"],
            "stackedBuy": metrics["stackedBuy"],
            "stackedSell": metrics["stackedSell"],
            "rows": rows_list,
        }

    return {
        "ok": True,
        "sym": sym.upper(),
        "fpTick": fp_tick,
        "baseFpTick": base_fp_tick,
        "tickMult": mult_clean,
        "imbRatio": imb_ratio,
        "fpSource": fp_src,
        "coveredBars": len(bars_out),
        "formingBarTs": int(fp_meta.get("forming_bar_ts", 0)),
        "lastAggId": int(fp_meta.get("last_agg_id", 0)),
        "lastTradeTsMs": int(fp_meta.get("last_trade_ts_ms", 0)),
        "formingIsExactAgg": bool(fp_meta.get("forming_exact_agg", False)),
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
            # Build contiguous integer-tick dense grid from min row to max row so interior/edge zero rows are explicit!
            k_min = min(tick_idx_half_up(px, fp_tick) for px in b_map.keys())
            k_max = max(tick_idx_half_up(px, fp_tick) for px in b_map.keys())
            if (k_max - k_min + 1) > 260:
                k_cl = tick_idx_half_up(closes[i], fp_tick)
                k_min = max(k_min, k_cl - 130)
                k_max = min(k_max, k_min + 259)
            idx_lookup: Dict[int, Tuple[float, float]] = {}
            for px_k, (bq_v, sq_v) in b_map.items():
                ki = tick_idx_half_up(px_k, fp_tick)
                pb, ps = idx_lookup.get(ki, (0.0, 0.0))
                idx_lookup[ki] = (pb + float(bq_v), ps + float(sq_v))
            r_pxs: List[float] = []
            b_arr: List[float] = []
            s_arr: List[float] = []
            for ki in range(k_min, k_max + 1):
                rp = round(ki * fp_tick, 6)
                val = idx_lookup.get(ki, (0.0, 0.0))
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

        # Strictly causal confirmation index (`confirmBar` for TRAP, `idx + 3` for SDIV pivot wing, `idx` otherwise)
        c_idx = idx
        if extra and "confirmBar" in extra:
            c_idx = int(extra["confirmBar"])
        elif typ == "sdiv":
            c_idx = idx + 3

        last_closed_idx = n - 2
        confirmed_closed = c_idx <= last_closed_idx
        causal_confirm_ts = (
            int(times[c_idx])
            if 0 <= c_idx < len(times)
            else int(times[idx] + (3 * bar_sec if typ == "sdiv" else 0))
        )

        # Forward return evaluation strictly from causal confirmation bar close across CLOSED bars only (zero lookahead!)
        sig_close = closes[idx]
        eval_entry = closes[c_idx] if (confirmed_closed and 0 <= c_idx <= last_closed_idx) else 0.0
        f4_pct = None
        f12_pct = None
        fav_pct = None
        adv_pct = None
        win_4 = None
        win_12 = None
        if confirmed_closed and eval_entry > 0:
            if c_idx + 4 <= last_closed_idx:
                c4 = closes[c_idx + 4]
                f4_pct = round(((eval_entry - c4) / eval_entry * 100.0) if side == "sell" else ((c4 - eval_entry) / eval_entry * 100.0), 2)
                win_4 = f4_pct > 0
            fwd_end = min(last_closed_idx + 1, c_idx + 13)
            if c_idx + 1 < fwd_end:
                sub_h = highs[c_idx + 1 : fwd_end]
                sub_l = lows[c_idx + 1 : fwd_end]
                if side == "sell":
                    fav_pct = round((eval_entry - min(sub_l)) / eval_entry * 100.0, 2)
                    adv_pct = round((max(sub_h) - eval_entry) / eval_entry * 100.0, 2)
                else:
                    fav_pct = round((max(sub_h) - eval_entry) / eval_entry * 100.0, 2)
                    adv_pct = round((eval_entry - min(sub_l)) / eval_entry * 100.0, 2)
            if c_idx + 12 <= last_closed_idx:
                c12 = closes[c_idx + 12]
                f12_pct = round(((eval_entry - c12) / eval_entry * 100.0) if side == "sell" else ((c12 - eval_entry) / eval_entry * 100.0), 2)
                win_12 = f12_pct > 0

        item: Dict[str, Any] = {
            "i": idx,
            "t": typ,
            "typeName": SIGNAL_META[typ]["name"],
            "short": SIGNAL_META[typ]["short"],
            "side": side,
            "ts": times[idx],
            "isClosed": confirmed_closed,
            "causalConfirmTs": causal_confirm_ts,
            "confirmClose": round(eval_entry, 5) if eval_entry > 0 else round(sig_close, 5),
            "utc": datetime.fromtimestamp(times[idx], tz=timezone.utc).strftime("%m-%d %H:%M"),
            "price": round(price, 5),
            "close": round(sig_close, 5),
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
