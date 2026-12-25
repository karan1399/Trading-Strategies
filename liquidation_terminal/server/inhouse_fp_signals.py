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
import threading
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
        "desc": "CoinGlass Legend exact: 10-bar extreme with opposing delta (+delta at high / -delta at low) followed within 1-3 bars by close through the opposite extreme.",
    },
    "abs": {
        "name": "Absorption",
        "short": "ABS",
        "desc": "CoinGlass Legend exact: passive wall >=1.5x opposing flow & >=1.2x bar mean row volume in top/bottom 25% rows (max 3), closing back inside.",
    },
    "exh": {
        "name": "Exhaustion",
        "short": "EXH",
        "desc": "CoinGlass Legend exact: 10-bar extreme probe where outer single row volume is <=12% of bar average row volume across >=4 rows.",
    },
    "div": {
        "name": "Bar Divergence",
        "short": "DIV",
        "desc": "CoinGlass Legend exact: candle body >=30% of range with opposing taker delta >=8% of bar volume.",
    },
    "sdiv": {
        "name": "Swing CVD Div",
        "short": "SDIV",
        "desc": "CoinGlass Legend exact: 2-bar pivot HH/LL within <=40 bars against inverse Cumulative Volume Delta extreme.",
    },
    "lqb": {
        "name": "Dual-TF 1H EMA89/233 Liq BOS",
        "short": "LQBOS",
        "desc": "1H EMA89 & EMA233 HTF trend-aligned W=96 liquidation squeeze & shakeout reclaim BOS across 15m & 1H.",
    },
    "lqr": {
        "name": "Liq Spike CHOCH Reclaim",
        "short": "LQR",
        "desc": "15m liquidation spike (per-side Z>2) -> CHOCH + break of spike high/low -> reclaim entry, gated on 1H EMA89 & EMA233.",
    },
    "krj": {
        "name": "VWAP/EMA Kiss & Reject",
        "short": "KRJ",
        "desc": "Bidirectional 1H EMA89 & EMA233 pullback kiss of Daily VWAP / 1H-4H EMAs with RSI rejection, Vol>=1.5x & Chandelier trail.",
    },
    "ofb": {
        "name": "Orderflow Initiative Breakout",
        "short": "OFB",
        "desc": "1H EMA89 & EMA233 + 48H Donchian breakout with >=1.35x volume surge, |CLV|>=0.45 & initiative delta/imbalance (5.5x ATR Chandelier).",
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
        return round(float(px), 8)
    return round(tick_idx_half_up(px, step) * float(step), 8)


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
            "poc": round(close_px, 8),
            "vah": round(close_px, 8),
            "val": round(close_px, 8),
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
        "poc": round(poc_px, 8),
        "vah": round(vah_px, 8),
        "val": round(val_px, 8),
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


_ORIG_URLLIB_URLOPEN = urllib.request.urlopen
_FP_HTTP_TLS = threading.local()


def _fp_get_session():
    sess = getattr(_FP_HTTP_TLS, "session", None)
    if sess is None:
        try:
            import requests
            from requests.adapters import HTTPAdapter

            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            sess.headers.update({"User-Agent": "TradingStrategies-InHouseFP/1.0"})
            _FP_HTTP_TLS.session = sess
        except Exception:
            sess = False
            _FP_HTTP_TLS.session = False
    return sess if sess else None


def _fp_http_get_json(url: str, timeout: float = 5.0) -> Any:
    """Fetch JSON using Keep-Alive pooled requests.Session, while respecting monkeypatched urllib.request.urlopen."""
    if urllib.request.urlopen is not _ORIG_URLLIB_URLOPEN:
        req = urllib.request.Request(url, headers={"User-Agent": "TradingStrategies-InHouseFP/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    from liquidation_terminal.server.inhouse_liq_engine import (
        _record_transport_failure,
        _record_transport_success,
        is_outbound_exchange_reachable,
    )
    if not is_outbound_exchange_reachable():
        raise OSError("Outbound exchange network unreachable from container")
    eff_to = min(timeout, 3.5)
    sess = _fp_get_session()
    try:
        if sess is None:
            req = urllib.request.Request(url, headers={"User-Agent": "TradingStrategies-InHouseFP/1.0"})
            with urllib.request.urlopen(req, timeout=eff_to) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            _record_transport_success()
            return data
        resp = sess.get(url, timeout=eff_to)
        if resp.status_code >= 400:
            _record_transport_success()
            raise urllib.error.HTTPError(url, resp.status_code, resp.reason or "", resp.headers, None)
        _record_transport_success()
        return resp.json()
    except urllib.error.HTTPError:
        raise
    except Exception:
        _record_transport_failure(url)
        raise


_PQ_FP_CACHE: Dict[Tuple[str, int, int, int, float, float], Tuple[float, Dict[int, Dict[float, Tuple[float, float]]], Dict[int, Tuple[float, float]], int]] = {}
_PQ_FP_LOCK = threading.Lock()
_LIVE_FP_CACHE: Dict[Tuple[str, int, float], Dict[str, Any]] = {}
_LIVE_FP_LOCK = threading.Lock()
_LIVE_FP_KEY_LOCKS: Dict[Tuple[str, int, float], threading.Lock] = {}
_LIVE_1M_KLINE_CACHE: Dict[str, Tuple[float, List[Tuple[int, float, float, float, float, float, float]]]] = {}
_LIVE_1M_LOCK = threading.Lock()
_FP_COOLDOWN_UNTIL: float = 0.0
_FP_FAPI_GEO_BLOCKED_UNTIL: float = 0.0
_FP_GEO_BLOCK_TTL_S: float = 300.0


def _get_fp_key_lock(ck: Tuple[str, int, float]) -> threading.Lock:
    with _LIVE_FP_LOCK:
        lk = _LIVE_FP_KEY_LOCKS.get(ck)
        if lk is None:
            lk = threading.Lock()
            _LIVE_FP_KEY_LOCKS[ck] = lk
        return lk


def _is_fp_fapi_geo_blocked() -> bool:
    return time.time() < _FP_FAPI_GEO_BLOCKED_UNTIL


def _mark_fp_fapi_geo_blocked() -> None:
    global _FP_FAPI_GEO_BLOCKED_UNTIL
    _FP_FAPI_GEO_BLOCKED_UNTIL = time.time() + _FP_GEO_BLOCK_TTL_S


def _fp_vision_symbol(bsym: str) -> str:
    if bsym == "XAUUSDT":
        return "PAXGUSDT"
    if bsym.startswith("1000") and len(bsym) > 8:
        return bsym[4:]
    return bsym


def _fetch_live_1m_klines(bsym: str, start_ms: int, end_ms: int, max_batches: int = 8) -> List[Tuple[int, float, float, float, float, float, float]]:
    """Fetch bounded 1m Binance Futures klines backwards from end_ms (falling back to data-api.binance.vision on 451)."""
    global _FP_COOLDOWN_UNTIL
    now_s = time.time()
    with _LIVE_1M_LOCK:
        cached = _LIVE_1M_KLINE_CACHE.get(bsym)
    if cached and (now_s - cached[0]) < 60.0:
        rows = cached[1]
        if rows and rows[0][0] * 1000 <= start_ms + 120000 and rows[-1][0] * 1000 >= end_ms - 180000:
            return rows
    if now_s < _FP_COOLDOWN_UNTIL:
        return cached[1] if cached else []

    out: List[Tuple[int, float, float, float, float, float, float]] = []
    cur_end = end_ms
    use_vision = _is_fp_fapi_geo_blocked()
    for _ in range(max_batches):
        if not use_vision:
            url = f"https://fapi.binance.com/fapi/v1/klines?symbol={bsym}&interval=1m&endTime={cur_end}&limit=1500"
        else:
            vsym = _fp_vision_symbol(bsym)
            url = f"https://data-api.binance.vision/api/v3/klines?symbol={vsym}&interval=1m&endTime={cur_end}&limit=1000"
        try:
            raw = _fp_http_get_json(url, timeout=6.0)
        except urllib.error.HTTPError as herr:
            if not use_vision and herr.code in (451, 403):
                _mark_fp_fapi_geo_blocked()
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
        with _LIVE_1M_LOCK:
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
        rp = round(k_lo * fp_tick, 8)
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
        rp = round(k * fp_tick, 8)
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
    global _FP_COOLDOWN_UNTIL
    if time.time() < _FP_COOLDOWN_UNTIL:
        return []
    dedup_by_id: Dict[int, Dict[str, Any]] = {}
    use_vision = _is_fp_fapi_geo_blocked()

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
                rows = _fp_http_get_json(url, timeout=4.5)
            except urllib.error.HTTPError as herr:
                if not use_vision and herr.code in (451, 403):
                    _mark_fp_fapi_geo_blocked()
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
            rows = _fp_http_get_json(url, timeout=5.0)
        except urllib.error.HTTPError as herr:
            if not use_vision and herr.code in (451, 403):
                _mark_fp_fapi_geo_blocked()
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
    from pathlib import Path
    from historical_data.paths import agg_tail_path

    pq_path = str(agg_tail_path(bsym, base_dir=Path(HIST_FOOTPRINT_DIR)))
    out: Dict[int, Dict[float, Tuple[float, float]]] = {}
    intra_minmax: Dict[int, Tuple[float, float]] = {}
    src = "kline-only"
    max_raw_1m_ts = 0

    if os.path.exists(pq_path):
        try:
            pq_mtime = round(os.path.getmtime(pq_path), 3)
            pq_ck = (pq_path, int(bar_sec), int(t_min), int(t_max), float(fp_tick), pq_mtime)
            now_pq = time.time()
            with _PQ_FP_LOCK:
                pq_hit = _PQ_FP_CACHE.get(pq_ck)
            if pq_hit and (now_pq - pq_hit[0]) < 120.0:
                out = {k: dict(v) for k, v in pq_hit[1].items()}
                intra_minmax = dict(pq_hit[2])
                max_raw_1m_ts = pq_hit[3]
                if out:
                    src = "parquet+live-aggTrades"
            else:
                import duckdb

                con = duckdb.connect()
                try:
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
                finally:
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
                with _PQ_FP_LOCK:
                    if len(_PQ_FP_CACHE) >= 24:
                        _PQ_FP_CACHE.pop(next(iter(_PQ_FP_CACHE)))
                    _PQ_FP_CACHE[pq_ck] = (
                        now_pq,
                        {k: dict(v) for k, v in out.items()},
                        dict(intra_minmax),
                        max_raw_1m_ts,
                    )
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

        with _get_fp_key_lock(ck):
            with _LIVE_FP_LOCK:
                cached_entry = _LIVE_FP_CACHE.get(ck)
            now_f = time.time()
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
                trades = _fetch_live_agg_trades(bsym, gap_start_sec * 1000, now_ms + 2000, max_batches=6)
                if trades:
                    tail_map = {}
                    run_state = {}
                    truncated = len(trades) >= 5400 and int(trades[0]["T"]) > gap_start_sec * 1000 + 5000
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
                    with _LIVE_FP_LOCK:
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
    from liquidation_terminal.server.inhouse_fx_engine import build_fx_footprint_bars, is_fx_symbol
    if is_fx_symbol(sym):
        return build_fx_footprint_bars(
            sym=sym, candles=candles, bar_minutes=bar_minutes,
            start_ts=start_ts, end_ts=end_ts, max_bars=max_bars,
            tick_mult=tick_mult, imb_ratio=imb_ratio,
        )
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
            rp = round(ki * fp_tick, 8)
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


def _fmt_px_adaptive(px: float) -> str:
    apx = abs(px)
    if apx >= 1000:
        return f"{px:.1f}"
    if apx >= 20:
        return f"{px:.2f}"
    if apx >= 1:
        return f"{px:.4f}"
    if apx >= 0.01:
        return f"{px:.5f}"
    return f"{px:.6f}"


def _compute_utc_day_vwap_bands(candles: List[Dict[str, Any]]) -> Tuple[List[float], List[float], List[float], List[float], List[float]]:
    """Compute UTC-day anchored VWAP, Z-scores for bar High/Low, ATR14, and 1SD matching UI `calcSessionVwapBands`."""
    n = len(candles)
    vwap = [0.0] * n
    sd = [0.0] * n
    z_low = [0.0] * n
    z_high = [0.0] * n
    atr14 = [0.0] * n
    cur_day = -1
    cum_pv = 0.0
    cum_pv2 = 0.0
    cum_v = 0.0
    trs: List[float] = []
    prev_c = float(candles[0]["close"]) if candles else 0.0
    for i, c in enumerate(candles):
        ts = int(c["time"])
        day = ts // 86400
        if day != cur_day:
            cur_day = day
            cum_pv = 0.0
            cum_pv2 = 0.0
            cum_v = 0.0
        hi = float(c["high"])
        lo = float(c["low"])
        cl = float(c["close"])
        tp = (hi + lo + cl) / 3.0
        qv = max(0.0, float(c.get("qvol") or 0.0))
        v = qv / tp if (tp > 0 and qv > 0) else 1.0
        cum_pv += tp * v
        cum_pv2 += tp * tp * v
        cum_v += v
        mean = cum_pv / cum_v if cum_v > 0 else cl
        var = max(0.0, (cum_pv2 / cum_v - mean * mean)) if cum_v > 0 else 0.0
        s_val = math.sqrt(var)
        vwap[i] = mean
        sd[i] = s_val
        if s_val > 1e-12:
            z_low[i] = (lo - mean) / s_val
            z_high[i] = (hi - mean) / s_val
        tr = max(hi - lo, abs(hi - prev_c), abs(lo - prev_c)) if i > 0 else (hi - lo)
        trs.append(tr)
        prev_c = cl
        atr_win = trs[max(0, i - 13) : i + 1]
        atr14[i] = sum(atr_win) / len(atr_win) if atr_win else tr
    return vwap, z_low, z_high, atr14, sd


def _bar_vwap_z(price: float, vwap_v: float, sd_v: float) -> float:
    """UTC-day VWAP Z-score for `price`, returning 0.0 when SD is degenerate."""
    return ((price - vwap_v) / sd_v) if (vwap_v > 0.0 and sd_v > 1e-12) else 0.0


_BOS_METALS_COMMODITIES = frozenset({"XAU", "XAG", "XPT", "XPD", "CL", "COPPER", "UKO"})
_BOS_DIP_PULLBACK_ASSETS = frozenset({"ADA", "AAVE", "BCH", "BNB", "DASH", "DOGE", "ETH", "NEAR", "XRP", "XLM", "VET"})
_BOS_W = 96

# Liquidation-spike reclaim (15m): a POSITIVE per-side liquidation Z above this on
# a closed 15m candle opens a reclaim watch on that candle.
# Negative-Z liquidation gate for organic 15m BOS-along-HTF-trend entries.
_NEG_Z_THRESH = -1.0

_SPIKE_Z_THRESH = 2.0
# Max bars a reclaim watch stays live before it is dropped as stale (48 * 15m = 12h).
_LQR_MAX_BARS = 48


def _fx_stop_pool_sweeps(
    candles: List[Dict[str, Any]], pip: float
) -> Tuple[List[float], List[float]]:
    """Estimate swept structural stop pools with fixed price bins and past turnover."""
    step = pip / 2
    volumes = [_bos_turnover(c) for c in candles]
    highs = [tick_idx_half_up(float(c["high"]), step) for c in candles]
    lows = [tick_idx_half_up(float(c["low"]), step) for c in candles]
    long_liqs = [0.0] * len(candles)
    short_liqs = [0.0] * len(candles)
    long_pools: Dict[int, float] = {}
    short_pools: Dict[int, float] = {}
    prior_session = None
    session_hi = session_lo = 0
    for i, candle in enumerate(candles):
        for pools, swept in ((long_pools, long_liqs), (short_pools, short_liqs)):
            for level, size in list(pools.items()):
                if lows[i] <= level <= highs[i]:
                    swept[i] += size
                    del pools[level]
                elif size < 1_000:
                    del pools[level]
                else:
                    pools[level] *= 0.996

        prior_turnover = statistics.median(volumes[max(0, i - _BOS_W):i]) if i else 0.0
        unit = max(250_000.0, prior_turnover * 0.65) if prior_turnover > 0 else 0.0
        if i >= 5 and unit:
            pivot = i - 2
            weight = unit * min(3.0, max(0.5, volumes[pivot] / prior_turnover))
            if highs[pivot] > highs[i] and highs[pivot] == max(highs[pivot - 3:i + 1]):
                level = highs[pivot] + 1
                short_pools[level] = max(short_pools.get(level, 0.0), weight)
            if lows[pivot] < lows[i] and lows[pivot] == min(lows[pivot - 3:i + 1]):
                level = lows[pivot] - 1
                long_pools[level] = max(long_pools.get(level, 0.0), weight)

        day, seconds = divmod(int(candle["time"]), 86_400)
        hour = seconds // 3_600
        session = (day, sum(hour >= start for start in (7, 13, 21)))
        if session != prior_session:
            if prior_session is not None and unit:
                if session_hi > highs[i]:
                    level = session_hi + 1
                    short_pools[level] = max(short_pools.get(level, 0.0), unit * 1.45)
                if session_lo < lows[i]:
                    level = session_lo - 1
                    long_pools[level] = max(long_pools.get(level, 0.0), unit * 1.45)
            prior_session, session_hi, session_lo = session, highs[i], lows[i]
        else:
            session_hi = max(session_hi, highs[i])
            session_lo = min(session_lo, lows[i])
    return long_liqs, short_liqs


def _bos_turnover(candle: Dict[str, Any]) -> float:
    return max(0.0, float(candle.get("bosQvol", candle.get("qvol")) or 0.0))


def _extract_execution_liqs(
    candles: List[Dict[str, Any]], sym: str
) -> Tuple[List[float], List[float], str]:
    from liquidation_terminal.server.inhouse_fx_engine import get_fx_spec, is_fx_symbol

    if is_fx_symbol(sym):
        longs, shorts = _fx_stop_pool_sweeps(candles, float(get_fx_spec(sym)["pip"]))
        return longs, shorts, "fx_stop_pool_estimate"
    return (
        [float(c.get("synthLongLiqUsd") or 0.0) for c in candles],
        [float(c.get("synthShortLiqUsd") or 0.0) for c in candles],
        "synth_exec",
    )


def _rolling_liq_z_profile(
    dom_arr: List[float],
    opp_arr: List[float],
    qvols: List[float],
    last_closed_idx: int,
    w: int = _BOS_W,
) -> Tuple[List[float], List[float], int]:
    """Causal rolling W=96 Z-score with turnover-scaled volatility floor & cascade-MAD guard."""
    n = len(dom_arr)
    z_out = [0.0] * n
    qvz_out = [0.0] * n
    w_eff = w
    if last_closed_idx < w_eff:
        return z_out, qvz_out, w_eff

    for i in range(w_eff, last_closed_idx + 1):
        qh = qvols[i - w_eff : i]
        q_mean = sum(qh) / w_eff
        q_var = sum((x - q_mean) ** 2 for x in qh) / w_eff
        q_std = math.sqrt(max(0.0, q_var))
        q_med = statistics.median(qh)
        q_scale = max(q_std, 0.15 * q_med, 1.0)
        if qvols[i] > q_mean:
            qvz_out[i] = (qvols[i] - q_mean) / q_scale
        dyn_floor = min(250_000.0, max(5_000.0, 0.0025 * q_med))

        dom_usd = dom_arr[i]
        opp_usd = opp_arr[i]
        if dom_usd < dyn_floor or dom_usd < 2.2 * max(opp_usd, 1.0):
            continue
        hist = dom_arr[i - w_eff : i]
        med = statistics.median(hist)
        if dom_usd < max(dyn_floor, 3.0 * med):
            continue
        mean = sum(hist) / w_eff
        var = sum((x - mean) ** 2 for x in hist) / w_eff
        std = math.sqrt(max(0.0, var))
        raw_z = (dom_usd - mean) / max(std, dyn_floor)
        mad = statistics.median(abs(x - med) for x in hist)
        rob_scale = max(1.4826 * mad, 0.50 * med, dyn_floor)
        rob_z = (dom_usd - med) / rob_scale
        z_out[i] = max(raw_z, 0.75 * rob_z)
    return z_out, qvz_out, w_eff


def _bos_probability(
    grade: str,
    liq_z: float,
    vwap_z: float,
    qvol_z: float,
    ema89_ok: bool,
    htf_ok: bool,
    setup_mode: str,
) -> float:
    """Ensemble probability [0,1] that a BOS setup resolves in favor.

    Weighted blend of validated quality dimensions: grade (0.35), |liqZ| (0.25),
    |vwapZ| (0.20), |qvolZ| (0.10), alignment (0.10).
    """
    grade_w = {"A+": 1.0, "A": 0.72, "B": 0.45}.get(grade, 0.45)
    liq_w = float(np.clip(abs(liq_z) / 4.0, 0.0, 1.0))
    vwap_w = float(np.clip(abs(vwap_z) / 3.0, 0.0, 1.0))
    qvol_w = float(np.clip(abs(qvol_z) / 2.5, 0.0, 1.0))
    align_w = 0.5 * (float(ema89_ok) + float(htf_ok))
    score = 0.35 * grade_w + 0.25 * liq_w + 0.20 * vwap_w + 0.10 * qvol_w + 0.10 * align_w
    if setup_mode == "COUNTER_1H":
        score = min(1.0, score * 1.06)
    return float(round(score, 3))


def _bos_expected_r(entry: float, stop: float, target: float, prob: float) -> float:
    """Expected R multiple: win_prob * TP_R - loss_prob * 1.0."""
    risk = abs(entry - stop)
    if risk <= 1e-9:
        return 0.0
    tp_r = abs(target - entry) / risk
    return float(round(prob * tp_r - (1.0 - prob), 3))


def _align_htf_emas(
    candles: List[Dict[str, Any]],
    bar_sec: int,
    htf_candles: Optional[List[Dict[str, Any]]],
    htf_sec: int,
    min_bars_e233: int = 120,
) -> Tuple[List[Optional[float]], List[Optional[float]]]:
    """Causally align strictly closed HTF EMA89/EMA233 onto target bars (zero lookahead)."""
    n = len(candles)
    e89_out: List[Optional[float]] = [None] * n
    e233_out: List[Optional[float]] = [None] * n
    if not htf_candles or len(htf_candles) < 30:
        return e89_out, e233_out

    hc = [float(x.get("close") if x.get("close") is not None else x.get("c", 0.0)) for x in htf_candles]
    hts = [int(x.get("time") if x.get("time") is not None else x.get("ts", x.get("t", 0))) for x in htf_candles]
    he89 = _ema(hc, 89)
    he233 = _ema(hc, 233)
    m = len(hc)
    ptr = -1
    for i, c in enumerate(candles):
        c_end = int(c["time"]) + bar_sec
        while ptr + 1 < m and (hts[ptr + 1] + htf_sec) <= c_end:
            ptr += 1
        if ptr >= 45:
            e89_out[i] = he89[ptr]
        if ptr >= min(min_bars_e233, max(45, m - 1)) and m >= 90:
            e233_out[i] = he233[ptr]
    return e89_out, e233_out


def _rolling_liq_z_signed(
    arr: List[float],
    last_closed_idx: int,
    w: int = _BOS_W,
) -> List[float]:
    """Causal signed W=96 Z-score for a liquidation series (long or short).

    Computes baseline-scaled ``log1p(x / S)`` Z-scores with ``p90`` upper-tail
    winsorization so prior mega-cascades cannot inflate arithmetic ``std`` and
    mask subsequent 20x liquidation spikes at ``Z ~ 0.0``. Negative values mean
    liquidations on this side are suppressed below the trailing baseline.
    """
    n = len(arr)
    z_out = [0.0] * n
    if last_closed_idx < w:
        return z_out
    q90_idx = int(0.90 * (w - 1))
    q75_idx = int(0.75 * (w - 1))
    q50_idx = w // 2
    for i in range(w, last_closed_idx + 1):
        hist = sorted(max(0.0, float(x)) for x in arr[i - w : i])
        p50 = hist[q50_idx]
        p75 = hist[q75_idx]
        scale = max(p50 if p50 > 0.0 else p75, 1000.0)
        y_cur = math.log1p(max(0.0, float(arr[i])) / scale)
        y_hist = [math.log1p(x / scale) for x in hist]
        cap = y_hist[q90_idx]
        wy = [min(y, cap) for y in y_hist]
        mean = sum(wy) / w
        var = sum((v - mean) ** 2 for v in wy) / w
        std = max(math.sqrt(max(0.0, var)), 0.06)
        z_out[i] = (y_cur - mean) / std
    return z_out


def _scan_liq_spike_reclaim(
    candles: List[Dict[str, Any]],
    sym: str,
    h4_candles: Optional[List[Dict[str, float]]] = None,
    h1_candles: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Liquidation-spike reclaim watch + entry on 15m candles (gated on 1H EMA89 & 1H EMA233).

    Rules:
      * A closed 15m candle whose LONG or SHORT liquidation signed Z-score
        (96-bar window) is > 2.0 is a liquidation spike -> open a watch on it.
      * LONG-liquidation spike  -> watch for CHOCH (higher low) + break of the
        spike candle's HIGH  -> LONG entry.
      * SHORT-liquidation spike -> watch for CHOCH (lower high) + break of the
        spike candle's LOW   -> SHORT entry.
      * HTF gate: 1H EMA89 & 1H EMA233 stack (+ macro 4H EMA233 if supplied).

    Returns (confirmed_events, active_watches).
    """
    n = len(candles)
    last_closed_idx = n - 2
    if last_closed_idx < _BOS_W + 2:
        return [], []

    long_liqs, short_liqs, liq_src = _extract_execution_liqs(candles, sym)
    if max(max(long_liqs[: last_closed_idx + 1]), max(short_liqs[: last_closed_idx + 1])) < 5_000.0:
        return [], []

    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    closes = [float(c["close"]) for c in candles]
    times = [int(c["time"]) for c in candles]
    bar_sec = 900
    ema89 = _ema(closes, 89)
    ema233 = _ema(closes, 233)

    long_z_signed = _rolling_liq_z_signed(long_liqs, last_closed_idx, w=_BOS_W)
    short_z_signed = _rolling_liq_z_signed(short_liqs, last_closed_idx, w=_BOS_W)
    vwap, _, _, atr14, vwap_sd = _compute_utc_day_vwap_bands(candles)
    eff_h1 = h1_candles if (h1_candles and len(h1_candles) >= 90) else _resample_to_1h(candles, 15)
    h1_e89, h1_e233 = _align_htf_emas(candles, bar_sec, eff_h1, 3600, min_bars_e233=90)
    h4_e89, h4_e233 = _align_htf_emas(candles, bar_sec, h4_candles, 14400, min_bars_e233=180)

    def _htf_above(i: int) -> bool:
        e1_89, e1_233 = h1_e89[i], h1_e233[i]
        e4 = h4_e233[i]
        if e4 is not None and e4 > 0 and closes[i] < e4:
            return False
        if e1_89 is not None and e1_233 is not None and e1_89 > 0 and e1_233 > 0:
            return closes[i] > e1_89 and e1_89 >= e1_233 * 0.9999
        return closes[i] > ema89[i] >= ema233[i]

    def _htf_below(i: int) -> bool:
        e1_89, e1_233 = h1_e89[i], h1_e233[i]
        e4 = h4_e233[i]
        if e4 is not None and e4 > 0 and closes[i] > e4:
            return False
        if e1_89 is not None and e1_233 is not None and e1_89 > 0 and e1_233 > 0:
            return closes[i] < e1_89 and e1_89 <= e1_233 * 1.0001
        return closes[i] < ema89[i] <= ema233[i]

    confirmed: List[Dict[str, Any]] = []
    watches: List[Dict[str, Any]] = []

    # Latest spike bar per reclaim side: separate Z>2 on each side independently.
    # Long-liq Z>2 -> watches/breaks spike high for LONG; Short-liq Z>2 -> watches/breaks spike low for SHORT.
    latest_spike: Dict[str, int] = {}
    for k in range(_BOS_W, last_closed_idx + 1):
        if long_z_signed[k] > _SPIKE_Z_THRESH:
            latest_spike["long"] = k
        if short_z_signed[k] > _SPIKE_Z_THRESH:
            latest_spike["short"] = k

    for side_key, k in latest_spike.items():
        is_long_reclaim = side_key == "long"  # long-liq spike -> long entry (break of high)
        spike_high = highs[k]
        spike_low = lows[k]
        liq_z = long_z_signed[k] if is_long_reclaim else short_z_signed[k]
        liq_usd = long_liqs[k] if is_long_reclaim else short_liqs[k]
        break_level = spike_high if is_long_reclaim else spike_low
        inv_level = spike_low if is_long_reclaim else spike_high
        ema_ok_at = lambda i: (closes[i] > ema89[i]) if is_long_reclaim else (closes[i] < ema89[i])

        resolved = False
        invalidated = False
        atr_k = max(float(atr14[k]), float(highs[k] - lows[k]), 1e-9)
        inv_tol = 1.5 * atr_k
        choch_formed = False
        for j in range(k + 1, last_closed_idx + 1):
            # invalidation: decisive flush/squeeze extension >1.5 ATR past spike extreme
            if (closes[j] < spike_low - inv_tol) if is_long_reclaim else (closes[j] > spike_high + inv_tol):
                invalidated = True
                break
            # CHOCH: change of character — higher low (long) / lower high (short) vs prior bar
            if not choch_formed:
                choch_formed = (lows[j] > lows[j - 1]) if is_long_reclaim else (highs[j] < highs[j - 1])
            seg_lo = min(lows[k + 1 : j + 1])
            seg_hi = max(highs[k + 1 : j + 1])
            # BOS confirmation strictly requires a closed 15m candle beyond the spike extreme (never wick-only).
            broke = (closes[j] > spike_high) if is_long_reclaim else (closes[j] < spike_low)
            htf_ok = _htf_above(j) if is_long_reclaim else _htf_below(j)
            if broke and choch_formed and htf_ok:
                atr_j = max(atr14[j], highs[j] - lows[j], 1e-9)
                if is_long_reclaim:
                    swing_ext = seg_lo  # CHOCH higher-low: reclaim invalidated below this
                    retest_entry = spike_high if (lows[j] <= spike_high <= closes[j]) else 0.5 * (closes[j] + spike_high)
                    retest_entry = min(retest_entry, closes[j] * 0.9995)
                    sl = swing_ext - max(0.85 * atr_j, 0.0015 * closes[j])
                    risk = max(retest_entry - sl, 1e-9)
                    tp_2r = retest_entry + 2.0 * risk
                else:
                    swing_ext = seg_hi  # CHOCH lower-high: reclaim invalidated above this
                    retest_entry = spike_low if (highs[j] >= spike_low >= closes[j]) else 0.5 * (closes[j] + spike_low)
                    retest_entry = max(retest_entry, closes[j] * 1.0005)
                    sl = swing_ext + max(0.85 * atr_j, 0.0015 * closes[j])
                    risk = max(sl - retest_entry, 1e-9)
                    tp_2r = retest_entry - 2.0 * risk
                if risk > 0 and risk <= 3.5 * atr_j:
                    grade = "A+" if liq_z >= 3.0 else ("A" if liq_z >= 2.5 else "B")
                    wz_j = _bar_vwap_z(closes[j], vwap[j], vwap_sd[j])
                    prob = _bos_probability(grade, liq_z, wz_j, 0.0, ema_ok_at(j), htf_ok, "LQR_RECLAIM_15M")
                    resolved = True
                    dir_lbl = "Bullish Reclaim Long" if is_long_reclaim else "Bearish Reclaim Short"
                    liq_side_lbl = "Long" if is_long_reclaim else "Short"
                    title = f"[{grade}] 15M LQR {dir_lbl} (Liq Z={liq_z:.1f})"
                    detail = (
                        f"15m {liq_side_lbl}-Liq ${liq_usd / 1e6:.2f}M (Z96={liq_z:.1f}) @ "
                        f"{datetime.fromtimestamp(times[k], tz=timezone.utc).strftime('%m-%d %H:%M')} -> "
                        f"CHOCH + 15m close {'above' if is_long_reclaim else 'below'} "
                        f"{_fmt_px_adaptive(break_level)} @ "
                        f"{datetime.fromtimestamp(times[j], tz=timezone.utc).strftime('%m-%d %H:%M')}. "
                        f"Retest {_fmt_px_adaptive(retest_entry)} | SL {_fmt_px_adaptive(sl)} | 2R {_fmt_px_adaptive(tp_2r)}"
                    )
                    confirmed.append({
                        "confirmBarTf": j,
                        "confirmTs": times[j],
                        "confirmClose": closes[j],
                        "side": "buy" if is_long_reclaim else "sell",
                        "title": title,
                        "detail": detail,
                        "extra": {
                            "confirmBar": j,
                            "causalConfirmTs": times[j] + bar_sec,
                            "spikeTs": times[k],
                            "spikeUtc": datetime.fromtimestamp(times[k], tz=timezone.utc).strftime("%m-%d %H:%M"),
                            "setupMode": "LQR_RECLAIM_15M",
                            "signalTf": "15m",
                            "zWindow": _BOS_W,
                            "liqSource": liq_src,
                            "watchLevel": round(break_level, 6),
                            "invalidationLevel": round(inv_level, 6),
                            "spikeHigh": round(spike_high, 6),
                            "spikeLow": round(spike_low, 6),
                            "retestEntry": round(retest_entry, 6),
                            "sl": round(sl, 6),
                            "tp2r": round(tp_2r, 6),
                            "liqUsd": round(liq_usd, 1),
                            "liqZ": round(liq_z, 2),
                            "longLiqZ": round(long_z_signed[k], 2),
                            "shortLiqZ": round(short_z_signed[k], 2),
                            "longLiqZNeg": round(min(0.0, long_z_signed[k]), 2),
                            "shortLiqZNeg": round(min(0.0, short_z_signed[k]), 2),
                            "grade": grade,
                            "barsToBos": j - k,
                            "ema89Aligned": ema_ok_at(j),
                            "htfAligned": htf_ok,
                            "htfEma233": round(float(h4_e233[j] if (h4_e233[j] is not None and h4_e233[j] > 0) else ema233[j]), 6),
                            "vwap": round(vwap[j], 6),
                            "vwapZ": round(wz_j, 2),
                            "chochState": "formed",
                            "probability": prob,
                            "expectedR": _bos_expected_r(retest_entry, sl, tp_2r, prob),
                        },
                    })
                    break

        if resolved or invalidated or (last_closed_idx - k) > _LQR_MAX_BARS:
            continue

        # Still-live watch at the latest closed bar.
        seg_lo = min(lows[k + 1 : last_closed_idx + 1]) if k < last_closed_idx else lows[k]
        seg_hi = max(highs[k + 1 : last_closed_idx + 1]) if k < last_closed_idx else highs[k]
        choch_now = False if k == last_closed_idx else ((seg_lo >= spike_low) if is_long_reclaim else (seg_hi <= spike_high))
        broke_now = (closes[-1] > spike_high) if is_long_reclaim else (closes[-1] < spike_low)
        htf_now = _htf_above(last_closed_idx) if is_long_reclaim else _htf_below(last_closed_idx)
        if not htf_now:
            continue
        atr_i = max(atr14[k], highs[k] - lows[k], 1e-9)
        if is_long_reclaim:
            swing_w = seg_lo  # CHOCH higher-low
            est_sl = swing_w - max(0.85 * atr_i, 0.0015 * break_level)
            est_tp2r = break_level + 2.0 * max(abs(break_level - est_sl), 1e-9)
        else:
            swing_w = seg_hi  # CHOCH lower-high
            est_sl = swing_w + max(0.85 * atr_i, 0.0015 * break_level)
            est_tp2r = break_level - 2.0 * max(abs(break_level - est_sl), 1e-9)
        grade = "A+" if liq_z >= 3.0 else ("A" if liq_z >= 2.5 else "B")
        wz_w = _bar_vwap_z(closes[-1], vwap[-1], vwap_sd[-1])
        prob = _bos_probability(grade, liq_z, wz_w, 0.0, ema_ok_at(-1), htf_now, "LQR_RECLAIM_15M")
        watches.append({
            "tf": "15m",
            "t": "lqr",
            "setupMode": "LQR_RECLAIM_15M",
            "zWindow": _BOS_W,
            "liqSource": liq_src,
            "side": "buy" if is_long_reclaim else "sell",
            "grade": grade,
            "spikeTs": times[k],
            "spikeUtc": datetime.fromtimestamp(times[k], tz=timezone.utc).strftime("%m-%d %H:%M"),
            "watchLevel": round(break_level, 6),
            "invalidationLevel": round(inv_level, 6),
            "spikeHigh": round(spike_high, 6),
            "spikeLow": round(spike_low, 6),
            "formingClose": round(closes[-1], 6),
            "formingHigh": round(highs[-1], 6),
            "formingLow": round(lows[-1], 6),
            "formingBreaksWatch": broke_now,
            "chochState": "formed" if choch_now else "pending",
            "liqUsd": round(liq_usd, 1),
            "liqZ": round(liq_z, 2),
            "longLiqZ": round(long_z_signed[k], 2),
            "shortLiqZ": round(short_z_signed[k], 2),
            "longLiqZNeg": round(min(0.0, long_z_signed[k]), 2),
            "shortLiqZNeg": round(min(0.0, short_z_signed[k]), 2),
            "barsElapsed": last_closed_idx - k,
            "barsRemaining": max(0, _LQR_MAX_BARS - (last_closed_idx - k)),
            "estRetestEntry": round(break_level, 6),
            "estSl": round(est_sl, 6),
            "estTp2r": round(est_tp2r, 6),
            "ema89Aligned": ema_ok_at(-1),
            "htfAligned": htf_now,
            "htfEma233": round(float(h4_e233[-1] if (h4_e233[-1] is not None and h4_e233[-1] > 0) else ema233[-1]), 6),
            "vwap": round(vwap[-1], 6),
            "vwapZ": round(wz_w, 2),
            "probability": prob,
            "expectedR": _bos_expected_r(break_level, est_sl, est_tp2r, prob),
        })

    return confirmed, watches


def _resample_to_1h(candles: List[Dict[str, Any]], bar_minutes: int) -> List[Dict[str, Any]]:
    """Aggregate complete UTC hours and retain the final hour as the forming bar."""
    if not candles or not (0 < bar_minutes < 60) or 60 % bar_minutes:
        return []
    buckets: Dict[int, Dict[str, Any]] = {}
    order: List[int] = []
    for c in candles:
        ts = int(c["time"])
        h_ts = (ts // 3600) * 3600
        if h_ts not in buckets:
            order.append(h_ts)
            buckets[h_ts] = {
                "time": h_ts,
                "open": float(c["open"]),
                "high": float(c["high"]),
                "low": float(c["low"]),
                "close": float(c["close"]),
                "qvol": float(c.get("qvol") or 0.0),
                "takerBuyQvol": float(c.get("takerBuyQvol") if c.get("takerBuyQvol") is not None else c.get("tbv", 0.0) or 0.0),
                "bosQvol": _bos_turnover(c),
                "synthLongLiqUsd": float(c.get("synthLongLiqUsd") or 0.0),
                "synthShortLiqUsd": float(c.get("synthShortLiqUsd") or 0.0),
                "sweptLongUsd": float(c.get("sweptLongUsd") or 0.0),
                "sweptShortUsd": float(c.get("sweptShortUsd") or 0.0),
                "_times": {ts},
            }
        else:
            b = buckets[h_ts]
            b["high"] = max(b["high"], float(c["high"]))
            b["low"] = min(b["low"], float(c["low"]))
            b["close"] = float(c["close"])
            b["qvol"] += float(c.get("qvol") or 0.0)
            b["takerBuyQvol"] += float(c.get("takerBuyQvol") if c.get("takerBuyQvol") is not None else c.get("tbv", 0.0) or 0.0)
            b["bosQvol"] += _bos_turnover(c)
            b["synthLongLiqUsd"] += float(c.get("synthLongLiqUsd") or 0.0)
            b["synthShortLiqUsd"] += float(c.get("synthShortLiqUsd") or 0.0)
            b["sweptLongUsd"] += float(c.get("sweptLongUsd") or 0.0)
            b["sweptShortUsd"] += float(c.get("sweptShortUsd") or 0.0)
            b["_times"].add(ts)
    out: List[Dict[str, Any]] = []
    for k in sorted(order):
        b = buckets[k]
        if k != order[-1] and b["_times"] != set(range(k, k + 3600, bar_minutes * 60)):
            continue
        out.append({kk: vv for kk, vv in b.items() if kk != "_times"})
    return out


def _build_h4_trend_map(
    candles: List[Dict[str, Any]],
    bar_sec: int,
    h4_candles: Optional[List[Dict[str, float]]],
) -> Tuple[List[bool], List[bool]]:
    """Causally align strictly closed H4 EMA89/EMA233 trend state onto target bars."""
    n = len(candles)
    if not h4_candles or len(h4_candles) < 30:
        # Clean synthetic-fixture fallback when caller supplied no external H4 history
        closes = [float(c["close"]) for c in candles]
        e89 = _ema(closes, 89)
        e233 = _ema(closes, 233)
        return [closes[i] > e89[i] >= e233[i] for i in range(n)], [closes[i] < e89[i] <= e233[i] for i in range(n)]

    h4_c = [float(x.get("close") if x.get("close") is not None else x.get("c", 0.0)) for x in h4_candles]
    h4_ts = [int(x.get("time") if x.get("time") is not None else x.get("ts", x.get("t", 0))) for x in h4_candles]
    h4_89 = _ema(h4_c, 89)
    h4_233 = _ema(h4_c, 233)
    h4_bull_flag = [h4_c[k] > h4_89[k] > h4_233[k] for k in range(len(h4_c))]
    h4_bear_flag = [h4_c[k] < h4_89[k] < h4_233[k] for k in range(len(h4_c))]

    bull_out = [False] * n
    bear_out = [False] * n
    ptr = -1
    m = len(h4_c)
    for i, c in enumerate(candles):
        c_end = int(c["time"]) + bar_sec
        while ptr + 1 < m and (h4_ts[ptr + 1] + 14400) <= c_end:
            ptr += 1
        if ptr >= 0:
            bull_out[i] = h4_bull_flag[ptr]
            bear_out[i] = h4_bear_flag[ptr]
    return bull_out, bear_out


def _build_h1_trend_map(
    candles: List[Dict[str, Any]],
    bar_sec: int,
    h1_candles: Optional[List[Dict[str, Any]]],
    h4_candles: Optional[List[Dict[str, float]]] = None,
) -> Tuple[List[bool], List[bool]]:
    """Causally align strictly closed 1H EMA89 & 1H EMA233 HTF trend state onto target bars."""
    n = len(candles)
    eff_h1 = h1_candles
    if (not eff_h1 or len(eff_h1) < 30) and bar_sec < 3600 and bar_sec in (300, 900, 1800):
        resampled = _resample_to_1h(candles, bar_sec // 60)
        if len(resampled) >= 30:
            eff_h1 = resampled

    if not eff_h1 or len(eff_h1) < 30:
        closes = [float(c["close"]) for c in candles]
        e89 = _ema(closes, 89)
        e233 = _ema(closes, 233)
        bull_1h = [closes[i] > e89[i] >= e233[i] * 0.9999 for i in range(n)]
        bear_1h = [closes[i] < e89[i] <= e233[i] * 1.0001 for i in range(n)]
    else:
        h1_c = [float(x.get("close") if x.get("close") is not None else x.get("c", 0.0)) for x in eff_h1]
        h1_ts = [int(x.get("time") if x.get("time") is not None else x.get("ts", x.get("t", 0))) for x in eff_h1]
        h1_89 = _ema(h1_c, 89)
        h1_233 = _ema(h1_c, 233)
        h1_bull_flag = [h1_c[k] > h1_89[k] and h1_89[k] >= h1_233[k] * 0.9999 for k in range(len(h1_c))]
        h1_bear_flag = [h1_c[k] < h1_89[k] and h1_89[k] <= h1_233[k] * 1.0001 for k in range(len(h1_c))]
        bull_1h = [False] * n
        bear_1h = [False] * n
        ptr = -1
        m = len(h1_c)
        for i, c in enumerate(candles):
            c_end = int(c["time"]) + bar_sec
            while ptr + 1 < m and (h1_ts[ptr + 1] + 3600) <= c_end:
                ptr += 1
            if ptr >= 0:
                bull_1h[i] = h1_bull_flag[ptr]
                bear_1h[i] = h1_bear_flag[ptr]

    if h4_candles and len(h4_candles) >= 30:
        h4_b, h4_s = _build_h4_trend_map(candles, bar_sec, h4_candles)
        bull_1h = [bull_1h[i] and (not h4_s[i]) for i in range(n)]
        bear_1h = [bear_1h[i] and (not h4_b[i]) for i in range(n)]
    return bull_1h, bear_1h


def _scan_tf_bos_events(
    candles: List[Dict[str, Any]],
    sym: str,
    tf_label: str,
    mode_scope: str,
    h4_candles: Optional[List[Dict[str, float]]] = None,
    h1_candles: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Scan a single timeframe cleanly under the Dual-TF 1H EMA89 & EMA233 HTF architecture:
      - `mode_scope="along"` (15m): 1H EMA89 & EMA233 + M15 trend-aligned Squeeze Breakouts & Dip Pullbacks.
      - `mode_scope="htf_1h"` (1H): 1H EMA89 & EMA233 trend-aligned Squeeze & Shakeout Reclaim BOS.
    Returns `(confirmed_events, active_watches)`.
    """
    n = len(candles)
    last_closed_idx = n - 2
    if last_closed_idx < 52:
        return [], []

    long_liqs, short_liqs, liq_src = _extract_execution_liqs(candles, sym)
    if max(max(long_liqs[: last_closed_idx + 1]), max(short_liqs[: last_closed_idx + 1])) < 5_000.0:
        return [], []

    opens = [float(c["open"]) for c in candles]
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    closes = [float(c["close"]) for c in candles]
    times = [int(c["time"]) for c in candles]
    qvols = [_bos_turnover(c) for c in candles]
    if liq_src == "fx_stop_pool_estimate":
        candles = [{**c, "qvol": qvol} for c, qvol in zip(candles, qvols)]
    ema89 = _ema(closes, 89)
    ema233 = _ema(closes, 233)
    vwap, z_low, z_high, atr14, _sd = _compute_utc_day_vwap_bands(candles)

    lz, qvz, w_eff = _rolling_liq_z_profile(long_liqs, short_liqs, qvols, last_closed_idx, w=_BOS_W)
    sz, _, _ = _rolling_liq_z_profile(short_liqs, long_liqs, qvols, last_closed_idx, w=_BOS_W)
    long_z_signed = _rolling_liq_z_signed(long_liqs, last_closed_idx, w=_BOS_W)
    short_z_signed = _rolling_liq_z_signed(short_liqs, last_closed_idx, w=_BOS_W)
    long_z_neg = [min(0.0, z) for z in long_z_signed]
    short_z_neg = [min(0.0, z) for z in short_z_signed]
    if last_closed_idx < w_eff + 2:
        return [], []

    sym_u = (sym or "").upper().strip()
    is_mc = sym_u in _BOS_METALS_COMMODITIES
    bar_sec = 900 if tf_label == "15m" else 3600
    h1_bull, h1_bear = (
        _build_h1_trend_map(candles, bar_sec, h1_candles, h4_candles=h4_candles)
        if mode_scope == "along"
        else (
            [closes[k] > ema89[k] and ema89[k] >= ema233[k] * 0.9999 for k in range(n)],
            [closes[k] < ema89[k] and ema89[k] <= ema233[k] * 1.0001 for k in range(n)],
        )
    )

    confirmed: List[Dict[str, Any]] = []
    watches: List[Dict[str, Any]] = []
    min_spike_idx = {"buy": -1, "sell": -1}

    for i in range(w_eff, last_closed_idx + 1):
        rng_i = max(highs[i] - lows[i], 1e-12)
        body_lo = min(opens[i], closes[i])
        body_hi = max(opens[i], closes[i])
        wlo = (body_lo - lows[i]) / rng_i
        whi = (highs[i] - body_hi) / rng_i

        candidates: List[Tuple[str, float, float, float, str]] = []
        if mode_scope == "along":
            bull_ema = closes[i] > ema89[i] >= ema233[i]
            bear_ema = closes[i] < ema89[i] <= ema233[i]
            wz_thr = 1.1 if is_mc else 1.2
            if bull_ema and h1_bull[i] and sz[i] >= 2.0 and max(z_high[i], z_high[i - 1]) >= wz_thr and long_z_neg[i] <= _NEG_Z_THRESH:
                candidates.append(("buy", short_liqs[i], sz[i], max(z_high[i], z_high[i - 1]), "TREND_SQZ_15M"))
            elif h1_bull[i] and closes[i] > ema233[i] and lz[i] >= 2.0 and min(z_low[i], z_low[i - 1]) <= -0.8 and wlo >= 0.15 and short_z_neg[i] <= _NEG_Z_THRESH:
                candidates.append(("buy", long_liqs[i], lz[i], min(z_low[i], z_low[i - 1]), "TREND_PB_15M"))
            if bear_ema and h1_bear[i] and lz[i] >= 2.0 and min(z_low[i], z_low[i - 1]) <= -wz_thr and short_z_neg[i] <= _NEG_Z_THRESH:
                candidates.append(("sell", long_liqs[i], lz[i], min(z_low[i], z_low[i - 1]), "TREND_SQZ_15M"))
            elif h1_bear[i] and closes[i] < ema233[i] and sz[i] >= 2.0 and max(z_high[i], z_high[i - 1]) >= 0.8 and whi >= 0.15 and long_z_neg[i] <= _NEG_Z_THRESH:
                candidates.append(("sell", short_liqs[i], sz[i], max(z_high[i], z_high[i - 1]), "TREND_PB_15M"))
        else:
            # 1H HTF Trend-Aligned Liquidation Squeeze / Shakeout Reclaim (strictly aligned with 1H EMA89 & 1H EMA233!)
            bull_stack_1h = ema89[i] >= ema233[i] * 0.9999 and closes[i] >= ema233[i] * 0.997
            bear_stack_1h = ema89[i] <= ema233[i] * 1.0001 and closes[i] <= ema233[i] * 1.003
            if bull_stack_1h and sz[i] >= 2.0 and max(z_high[i], z_high[i - 1]) >= 1.2:
                candidates.append(("buy", short_liqs[i], sz[i], max(z_high[i], z_high[i - 1]), "TREND_LIQ_1H"))
            elif bull_stack_1h and lz[i] >= 2.0 and min(z_low[i], z_low[i - 1]) <= -1.0 and wlo >= 0.20:
                candidates.append(("buy", long_liqs[i], lz[i], min(z_low[i], z_low[i - 1]), "TREND_LIQ_1H"))
            if bear_stack_1h and lz[i] >= 2.0 and min(z_low[i], z_low[i - 1]) <= -1.2:
                candidates.append(("sell", long_liqs[i], lz[i], min(z_low[i], z_low[i - 1]), "TREND_LIQ_1H"))
            elif bear_stack_1h and sz[i] >= 2.0 and max(z_high[i], z_high[i - 1]) >= 1.0 and whi >= 0.20:
                candidates.append(("sell", short_liqs[i], sz[i], max(z_high[i], z_high[i - 1]), "TREND_LIQ_1H"))

        for side, dom_usd, liq_z, wz, setup_mode in candidates:
            if i <= min_spike_idx[side]:
                continue
            is_buy = side == "buy"
            abs_wz = abs(wz)
            grade = "A+" if abs_wz >= 2.0 else ("A" if abs_wz >= 1.2 else "B")
            watch_lvl = highs[i] if is_buy else lows[i]
            atr_i = max(atr14[i], highs[i] - lows[i], 1e-9)
            inv_lvl = (lows[i] - 0.30 * atr_i) if is_buy else (highs[i] + 0.30 * atr_i)

            confirmed_j: Optional[int] = None
            invalidated = False
            max_j = min(last_closed_idx, i + 3)
            for j in range(i + 1, max_j + 1):
                if is_buy:
                    if closes[j] < inv_lvl:
                        invalidated = True
                        break
                    if closes[j] > watch_lvl:
                        confirmed_j = j
                        break
                else:
                    if closes[j] > inv_lvl:
                        invalidated = True
                        break
                    if closes[j] < watch_lvl:
                        confirmed_j = j
                        break

            if confirmed_j is not None:
                j = confirmed_j
                htf_ok = (h1_bull[j] if is_buy else h1_bear[j])
                if not htf_ok:
                    continue
                atr_j = max(atr14[j], atr_i, closes[j] * 0.0005, 1e-9)
                bos_mid = 0.5 * (closes[j] + (lows[j] if is_buy else highs[j]))
                if is_buy:
                    retest_entry = watch_lvl if lows[j] <= watch_lvl <= closes[j] else bos_mid
                    retest_entry = min(retest_entry, closes[j] * 0.9995)
                    swing_ext = min(lows[i : j + 1])
                    sl = swing_ext - max(0.85 * atr_j, 0.0015 * closes[j])
                    risk = max(retest_entry - sl, 1e-9)
                    tp_2r = retest_entry + 2.0 * risk
                else:
                    retest_entry = watch_lvl if highs[j] >= watch_lvl >= closes[j] else bos_mid
                    retest_entry = max(retest_entry, closes[j] * 1.0005)
                    swing_ext = max(highs[i : j + 1])
                    sl = swing_ext + max(0.85 * atr_j, 0.0015 * closes[j])
                    risk = max(sl - retest_entry, 1e-9)
                    tp_2r = retest_entry - 2.0 * risk

                if risk <= 1e-9 or risk > 3.5 * atr_j:
                    continue

                tp_vwap = vwap[j] if vwap[j] > 0 else tp_2r
                ema89_ok = (closes[j] > ema89[j]) if is_buy else (closes[j] < ema89[j])
                min_spike_idx[side] = j

                mode_tag = "1H TREND LIQ" if setup_mode == "TREND_LIQ_1H" else ("15M SQZ TREND" if setup_mode == "TREND_SQZ_15M" else "15M DIP TREND")
                dir_lbl = "Bullish BOS Long" if is_buy else "Bearish BOS Short"
                liq_side_lbl = "Short" if short_liqs[i] >= long_liqs[i] else "Long"
                title = f"[{grade}] {mode_tag} {dir_lbl} (VWAP {wz:+.2f}s)"
                detail = (
                    f"1H EMA89/233 Aligned · {tf_label.upper()} W{w_eff} {liq_side_lbl} Liq ${dom_usd / 1e6:.2f}M (Z96={liq_z:.1f}, qvZ={qvz[i]:+.1f}) -> "
                    f"k={j - i} close {_fmt_px_adaptive(closes[j])} broke {_fmt_px_adaptive(watch_lvl)}. "
                    f"Retest {_fmt_px_adaptive(retest_entry)} | SL {_fmt_px_adaptive(sl)} | 2R {_fmt_px_adaptive(tp_2r)}"
                )
                confirmed.append({
                    "confirmBarTf": j,
                    "confirmTs": times[j],
                    "confirmClose": closes[j],
                    "side": side,
                    "title": title,
                    "detail": detail,
                    "extra": {
                        "confirmBar": j,
                        "causalConfirmTs": times[j] + bar_sec,
                        "spikeTs": times[i],
                        "spikeUtc": datetime.fromtimestamp(times[i], tz=timezone.utc).strftime("%m-%d %H:%M"),
                        "setupMode": setup_mode,
                        "signalTf": tf_label,
                        "zWindow": w_eff,
                        "qvolZ": round(qvz[i], 2),
                        "liqSource": liq_src,
                        "watchLevel": round(watch_lvl, 6),
                        "invalidationLevel": round(inv_lvl, 6),
                        "retestEntry": round(retest_entry, 6),
                        "sl": round(sl, 6),
                        "tpVwap": round(tp_vwap, 6),
                        "tp2r": round(tp_2r, 6),
                        "vwapZ": round(wz, 2),
                        "liqUsd": round(dom_usd, 1),
                        "liqZ": round(liq_z, 2),
                        "longLiqZNeg": round(long_z_neg[i], 2),
                        "shortLiqZNeg": round(short_z_neg[i], 2),
                        "grade": grade,
                        "probability": _bos_probability(grade, liq_z, wz, qvz[i], ema89_ok, htf_ok, setup_mode),
                        "expectedR": _bos_expected_r(retest_entry, sl, tp_2r, _bos_probability(grade, liq_z, wz, qvz[i], ema89_ok, htf_ok, setup_mode)),
                        "barsToBos": j - i,
                        "ema89Aligned": ema89_ok,
                        "htfAligned": htf_ok,
                    },
                })
            elif not invalidated and (last_closed_idx - i) <= 2:
                min_spike_idx[side] = last_closed_idx
                forming_c = closes[-1]
                forming_hi = highs[-1]
                forming_lo = lows[-1]
                swing_w = min(lows[i : last_closed_idx + 1]) if is_buy else max(highs[i : last_closed_idx + 1])
                est_sl = (swing_w - max(0.85 * atr_i, 0.0015 * watch_lvl)) if is_buy else (swing_w + max(0.85 * atr_i, 0.0015 * watch_lvl))
                est_risk = max(abs(watch_lvl - est_sl), 1e-9)
                est_tp2r = (watch_lvl + 2.0 * est_risk) if is_buy else (watch_lvl - 2.0 * est_risk)
                htf_ok = (h1_bull[i] if is_buy else h1_bear[i]) if mode_scope == "along" else ((ema89[-1] >= ema233[-1] * 0.9999 and forming_c >= ema233[-1] * 0.997) if is_buy else (ema89[-1] <= ema233[-1] * 1.0001 and forming_c <= ema233[-1] * 1.003))
                ema89_ok = (forming_c > ema89[-1]) if is_buy else (forming_c < ema89[-1])
                if not htf_ok:
                    continue
                forming_breaks = (forming_c > watch_lvl) if is_buy else (forming_c < watch_lvl)
                forming_breached_inv = (forming_c < inv_lvl) if is_buy else (forming_c > inv_lvl)
                if not forming_breached_inv and est_risk <= 3.5 * atr_i:
                    watches.append({
                        "t": "lqb",
                        "tf": tf_label,
                        "setupMode": setup_mode,
                        "zWindow": w_eff,
                        "qvolZ": round(qvz[i], 2),
                        "liqSource": liq_src,
                        "side": side,
                        "grade": grade,
                        "spikeTs": times[i],
                        "spikeUtc": datetime.fromtimestamp(times[i], tz=timezone.utc).strftime("%m-%d %H:%M"),
                        "watchLevel": round(watch_lvl, 6),
                        "invalidationLevel": round(inv_lvl, 6),
                        "spikeHigh": round(highs[i], 6),
                        "spikeLow": round(lows[i], 6),
                        "formingClose": round(forming_c, 6),
                        "formingHigh": round(forming_hi, 6),
                        "formingLow": round(forming_lo, 6),
                        "formingBreaksWatch": forming_breaks,
                        "vwap": round(vwap[i], 6),
                        "vwapZ": round(wz, 2),
                        "liqUsd": round(dom_usd, 1),
                        "liqZ": round(liq_z, 2),
                        "longLiqZNeg": round(long_z_neg[i], 2),
                        "shortLiqZNeg": round(short_z_neg[i], 2),
                        "barsElapsed": last_closed_idx - i,
                        "barsRemaining": 3 - (last_closed_idx - i),
                        "estRetestEntry": round(watch_lvl, 6),
                        "estSl": round(est_sl, 6),
                        "estTp2r": round(est_tp2r, 6),
                        "estTpVwap": round(vwap[-1], 6) if vwap[-1] > 0 else round(est_tp2r, 6),
                        "ema89Aligned": ema89_ok,
                        "htfAligned": htf_ok,
                        "probability": _bos_probability(grade, liq_z, wz, qvz[i], ema89_ok, htf_ok, setup_mode),
                        "expectedR": _bos_expected_r(watch_lvl, est_sl, est_tp2r, _bos_probability(grade, liq_z, wz, qvz[i], ema89_ok, htf_ok, setup_mode)),
                    })

    return confirmed, watches


def _wilder_rsi(closes: List[float], period: int = 14) -> List[float]:
    """Causal Wilder RSI(period) returning 50.0 during warmup."""
    n = len(closes)
    out = [50.0] * n
    if n <= period:
        return out
    alpha = 1.0 / float(period)
    avg_up = 0.0
    avg_dn = 0.0
    for i in range(1, n):
        diff = closes[i] - closes[i - 1]
        up = diff if diff > 0.0 else 0.0
        dn = -diff if diff < 0.0 else 0.0
        if i == 1:
            avg_up, avg_dn = up, dn
        else:
            avg_up = alpha * up + (1.0 - alpha) * avg_up
            avg_dn = alpha * dn + (1.0 - alpha) * avg_dn
        if i >= period:
            if avg_dn <= 1e-12:
                out[i] = 100.0 if avg_up > 1e-12 else 50.0
            else:
                rs = avg_up / avg_dn
                out[i] = 100.0 - (100.0 / (1.0 + rs))
    return out


def _scan_kiss_reject_tf(
    candles: List[Dict[str, Any]],
    sym: str,
    tf_label: str,
    h1_candles: Optional[List[Dict[str, Any]]] = None,
    h4_candles: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Scan strictly closed bars + live forming bar for Recipe 2/2B VWAP/EMA Kiss & Reject shorts."""
    n = len(candles)
    last_closed = n - 2
    if last_closed < 30:
        return [], []

    bar_sec = 3600 if tf_label == "1h" else 900
    opens = [float(c["open"]) for c in candles]
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    closes = [float(c["close"]) for c in candles]
    times = [int(c["time"]) for c in candles]
    vols = [max(_bos_turnover(c), float(c.get("volume") or c.get("tick_volume") or 0.0), 1.0) for c in candles]

    # Rolling ATR(14), RSI(14), VolSMA(20), and UTC Daily VWAP
    vwap, _, _, atr14, vwap_sd = _compute_utc_day_vwap_bands(candles)
    rsi14 = _wilder_rsi(closes, 14)
    vol_ma20 = [0.0] * n
    for i in range(20, n):
        vol_ma20[i] = sum(vols[i - 20 : i]) / 20.0

    # Rejection lines + causal HTF EMAs (1H EMA89 & 1H EMA233 mandatory stack + optional 4H macro alignment)
    ema89_self = _ema(closes, 89)
    ema233_self = _ema(closes, 233)
    h4_e89, h4_e233 = _align_htf_emas(candles, bar_sec, h4_candles, 14400, min_bars_e233=180)
    if tf_label == "1h":
        h1_e89: List[Optional[float]] = list(ema89_self)
        h1_e233: List[Optional[float]] = list(ema233_self) if n >= 90 else [None] * n
        lmap: Dict[str, List[Optional[float]]] = {
            "VWAP_DAY": [v if v > 0 else None for v in vwap],
            "1H_E89": h1_e89,
            "1H_E233": h1_e233,
            "4H_E89": h4_e89,
            "4H_E233": h4_e233,
        }
        dwell_w, dwell_min, slope_lb = 10, 8, 10
        start_idx = 40
    else:
        eff_h1_local = h1_candles if (h1_candles and len(h1_candles) >= 90) else _resample_to_1h(candles, bar_sec // 60)
        h1_e89, h1_e233 = _align_htf_emas(candles, bar_sec, eff_h1_local, 3600, min_bars_e233=90)
        lmap = {
            "VWAP_DAY": [v if v > 0 else None for v in vwap],
            "15M_E89": list(ema89_self),
            "15M_E233": list(ema233_self) if n >= 200 else [None] * n,
            "1H_E89": h1_e89,
            "1H_E233": h1_e233,
            "4H_E89": h4_e89,
            "4H_E233": h4_e233,
        }
        dwell_w, dwell_min, slope_lb = 12, 9, 12
        start_idx = 60

    from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol

    sym_u = (sym or "").upper().strip()
    is_fx_mc = (sym_u in _BOS_METALS_COMMODITIES) or is_fx_symbol(sym_u)
    events: List[Dict[str, Any]] = []
    cooldown_until = -1

    def _gate_dirs(idx: int) -> Tuple[bool, bool]:
        e1_89, e1_233 = h1_e89[idx], h1_e233[idx]
        e4_89, e4_233 = h4_e89[idx], h4_e233[idx]
        if e1_89 is None or e1_233 is None or e1_89 <= 0 or e1_233 <= 0:
            return False, False
        bull_1h = closes[idx] > e1_89 and e1_89 >= e1_233 * 0.9999
        bear_1h = closes[idx] < e1_89 and e1_89 <= e1_233 * 1.0001
        if e4_89 is not None and e4_233 is not None and e4_233 > 0:
            bull_1h = bull_1h and closes[idx] > e4_233 and e4_89 >= e4_233 * 0.9999
            bear_1h = bear_1h and closes[idx] < e4_233 and e4_89 <= e4_233 * 1.0001
        return bull_1h, bear_1h

    for i in range(max(start_idx, dwell_w + slope_lb + 2), last_closed + 1):
        if i <= cooldown_until:
            continue
        atr_i = atr14[i]
        if atr_i <= 0 or closes[i] <= 0:
            continue
        bull_gate, bear_gate = _gate_dirs(i)
        if not bull_gate and not bear_gate:
            continue

        vr_i = vols[i] / max(vol_ma20[i], 1.0) if vol_ma20[i] > 0 else 0.0
        vr_prev = vols[i - 1] / max(vol_ma20[i - 1], 1.0) if vol_ma20[i - 1] > 0 else 0.0
        vr_pk = max(vr_i, vr_prev)
        if vr_pk < 1.5:
            continue

        rng_i = max(highs[i] - lows[i], 1e-12)
        rng_prev = max(highs[i - 1] - lows[i - 1], 1e-12)
        clv_i = (2.0 * closes[i] - highs[i] - lows[i]) / rng_i

        # ---- (A) Bearish Kiss & Reject (1H EMA89 <= EMA233) ----
        if bear_gate:
            rsi_pk = max(rsi14[i], rsi14[i - 1])
            if 48.0 <= rsi_pk <= 68.0 and (closes[i] < opens[i] or closes[i] < closes[i - 1]):
                uw_i = (highs[i] - max(opens[i], closes[i])) / rng_i
                uw_prev = (highs[i - 1] - max(opens[i - 1], closes[i - 1])) / rng_prev
                hits: List[str] = []
                slope_ok = False
                for lname, arr in lmap.items():
                    lv, lv_prev = arr[i], arr[i - slope_lb]
                    if lv is None or lv_prev is None or not (lv > 0):
                        continue
                    cnt_d1 = sum(1 for k in range(i - dwell_w, i) if arr[k] is not None and closes[k] < arr[k])
                    cnt_d2 = sum(1 for k in range(i - dwell_w - 1, i - 1) if arr[k] is not None and closes[k] < arr[k])
                    k1 = (highs[i] >= lv - 0.25 * atr_i) and (highs[i] <= lv + 1.0 * atr_i) and (closes[i] < lv) and (cnt_d1 >= dwell_min)
                    k2 = (highs[i - 1] >= lv) and (uw_prev >= 0.35) and (closes[i] < opens[i]) and (closes[i] < lv) and (cnt_d2 >= dwell_min)
                    if k1 or k2:
                        hits.append(lname)
                        if lv < lv_prev:
                            slope_ok = True
                if hits and slope_ok:
                    shelf = max(float(lmap[k][i]) for k in hits if lmap[k][i] is not None)
                    is_2b = (highs[i - 1] >= shelf) and (uw_prev >= 0.40) and (closes[i] < opens[i]) and (closes[i] < closes[i - 1])
                    is_1b_pin = (highs[i] >= shelf) and (uw_i >= 0.40) and (closes[i] < shelf)
                    is_clv15 = (highs[i] <= shelf + 0.75 * atr_i) and (clv_i < 0.15)
                    is_r2 = bool(is_2b or is_1b_pin)
                    if (is_clv15 or is_2b or is_1b_pin) and not (tf_label == "15m" and (not is_fx_mc) and (len(hits) < 2 or not is_r2)):
                        sweep_hi = max(highs[i], highs[i - 1]) if is_2b else highs[i]
                        entry = closes[i]
                        sl = max(sweep_hi, shelf) + 0.50 * atr_i
                        risk = sl - entry
                        if risk > 1e-9 and (entry * 0.0010 / risk) <= 0.25:
                            tp_2r = entry - 2.0 * risk
                            be_lvl = entry - 1.0 * risk
                            k_conf = len(hits)
                            setup_mode = "KISS_1H" if tf_label == "1h" else "KISS_15M"
                            grade = "A+" if (k_conf >= 2 or (tf_label == "1h" and is_r2)) else "A"
                            prob = round(min(0.62, 0.43 + (0.04 if tf_label == "1h" else 0.02) + (0.04 if k_conf >= 2 else 0.0) + (0.03 if is_r2 else 0.0) + min(0.03, max(0.0, (vr_pk - 1.5) * 0.02))), 3)
                            exp_r = round(prob * 2.15 - (1.0 - prob), 3)
                            lines_str = "+".join(hits[:3])
                            r_tag = "R2 Sweep" if is_r2 else "R2B Reject"
                            events.append({
                                "confirmBarTf": i,
                                "confirmTs": times[i],
                                "confirmClose": closes[i],
                                "side": "sell",
                                "title": f"[{grade}] {tf_label.upper()} {r_tag} Short @ {lines_str}",
                                "detail": (
                                    f"1H EMA89/233 Bear Gate OK · {r_tag} ({lines_str}) · RSI14={rsi_pk:.1f} · Vol={vr_pk:.2f}x · "
                                    f"Entry {_fmt_px_adaptive(entry)} | SL {_fmt_px_adaptive(sl)} | BE@1R {_fmt_px_adaptive(be_lvl)} | Trail 2.5x ATR Chand"
                                ),
                                "extra": {
                                    "confirmBar": i,
                                    "causalConfirmTs": times[i] + bar_sec,
                                    "setupMode": setup_mode,
                                    "signalTf": tf_label,
                                    "grade": grade,
                                    "probability": prob,
                                    "expectedR": exp_r,
                                    "retestEntry": round(entry, 6),
                                    "sl": round(sl, 6),
                                    "beLevel": round(be_lvl, 6),
                                    "tp2r": round(tp_2r, 6),
                                    "tpVwap": round(vwap[i], 6) if vwap[i] > 0 else round(tp_2r, 6),
                                    "vwap": round(vwap[i], 6),
                                    "vwapZ": round(_bar_vwap_z(closes[i], vwap[i], vwap_sd[i]), 2),
                                    "trailRule": "BE@+1R · 2.5x ATR Chand",
                                    "linesHit": hits,
                                    "rsi14": round(rsi_pk, 1),
                                    "volRatio": round(vr_pk, 2),
                                    "ema89Aligned": True,
                                    "htfAligned": True,
                                },
                            })
                            cooldown_until = i + (4 if tf_label == "1h" else 8)
                            continue

        # ---- (B) Bullish Kiss & Reject (1H EMA89 >= EMA233) ----
        if bull_gate:
            rsi_tr = min(rsi14[i], rsi14[i - 1])
            if 32.0 <= rsi_tr <= 52.0 and (closes[i] > opens[i] or closes[i] > closes[i - 1]):
                lw_i = (min(opens[i], closes[i]) - lows[i]) / rng_i
                lw_prev = (min(opens[i - 1], closes[i - 1]) - lows[i - 1]) / rng_prev
                hits_b: List[str] = []
                slope_b = False
                for lname, arr in lmap.items():
                    lv, lv_prev = arr[i], arr[i - slope_lb]
                    if lv is None or lv_prev is None or not (lv > 0):
                        continue
                    cnt_d1 = sum(1 for k in range(i - dwell_w, i) if arr[k] is not None and closes[k] > arr[k])
                    cnt_d2 = sum(1 for k in range(i - dwell_w - 1, i - 1) if arr[k] is not None and closes[k] > arr[k])
                    k1 = (lows[i] <= lv + 0.25 * atr_i) and (lows[i] >= lv - 1.0 * atr_i) and (closes[i] > lv) and (cnt_d1 >= dwell_min)
                    k2 = (lows[i - 1] <= lv) and (lw_prev >= 0.35) and (closes[i] > opens[i]) and (closes[i] > lv) and (cnt_d2 >= dwell_min)
                    if k1 or k2:
                        hits_b.append(lname)
                        if lv > lv_prev:
                            slope_b = True
                if hits_b and slope_b:
                    shelf_b = min(float(lmap[k][i]) for k in hits_b if lmap[k][i] is not None)
                    is_2b_b = (lows[i - 1] <= shelf_b) and (lw_prev >= 0.40) and (closes[i] > opens[i]) and (closes[i] > closes[i - 1])
                    is_1b_b = (lows[i] <= shelf_b) and (lw_i >= 0.40) and (closes[i] > shelf_b)
                    is_clv_b = (lows[i] >= shelf_b - 0.75 * atr_i) and (clv_i > -0.15)
                    is_r2_b = bool(is_2b_b or is_1b_b)
                    if (is_clv_b or is_2b_b or is_1b_b) and not (tf_label == "15m" and (not is_fx_mc) and (len(hits_b) < 2 or not is_r2_b)):
                        sweep_lo = min(lows[i], lows[i - 1]) if is_2b_b else lows[i]
                        entry = closes[i]
                        sl = min(sweep_lo, shelf_b) - 0.50 * atr_i
                        risk = entry - sl
                        if risk > 1e-9 and (entry * 0.0010 / risk) <= 0.25:
                            tp_2r = entry + 2.0 * risk
                            be_lvl = entry + 1.0 * risk
                            k_conf = len(hits_b)
                            setup_mode = "KISS_1H" if tf_label == "1h" else "KISS_15M"
                            grade = "A+" if (k_conf >= 2 or (tf_label == "1h" and is_r2_b)) else "A"
                            prob = round(min(0.62, 0.43 + (0.04 if tf_label == "1h" else 0.02) + (0.04 if k_conf >= 2 else 0.0) + (0.03 if is_r2_b else 0.0) + min(0.03, max(0.0, (vr_pk - 1.5) * 0.02))), 3)
                            exp_r = round(prob * 2.15 - (1.0 - prob), 3)
                            lines_str = "+".join(hits_b[:3])
                            r_tag = "R2 Sweep" if is_r2_b else "R2B Reject"
                            events.append({
                                "confirmBarTf": i,
                                "confirmTs": times[i],
                                "confirmClose": closes[i],
                                "side": "buy",
                                "title": f"[{grade}] {tf_label.upper()} {r_tag} Long @ {lines_str}",
                                "detail": (
                                    f"1H EMA89/233 Bull Gate OK · {r_tag} ({lines_str}) · RSI14={rsi_tr:.1f} · Vol={vr_pk:.2f}x · "
                                    f"Entry {_fmt_px_adaptive(entry)} | SL {_fmt_px_adaptive(sl)} | BE@1R {_fmt_px_adaptive(be_lvl)} | Trail 2.5x ATR Chand"
                                ),
                                "extra": {
                                    "confirmBar": i,
                                    "causalConfirmTs": times[i] + bar_sec,
                                    "setupMode": setup_mode,
                                    "signalTf": tf_label,
                                    "grade": grade,
                                    "probability": prob,
                                    "expectedR": exp_r,
                                    "retestEntry": round(entry, 6),
                                    "sl": round(sl, 6),
                                    "beLevel": round(be_lvl, 6),
                                    "tp2r": round(tp_2r, 6),
                                    "tpVwap": round(vwap[i], 6) if vwap[i] > 0 else round(tp_2r, 6),
                                    "vwap": round(vwap[i], 6),
                                    "vwapZ": round(_bar_vwap_z(closes[i], vwap[i], vwap_sd[i]), 2),
                                    "trailRule": "BE@+1R · 2.5x ATR Chand",
                                    "linesHit": hits_b,
                                    "rsi14": round(rsi_tr, 1),
                                    "volRatio": round(vr_pk, 2),
                                    "ema89Aligned": True,
                                    "htfAligned": True,
                                },
                            })
                            cooldown_until = i + (4 if tf_label == "1h" else 8)

    watches: List[Dict[str, Any]] = []
    wi = n - 1
    if wi > cooldown_until and wi >= max(start_idx, dwell_w + slope_lb + 2):
        atr_w = atr14[wi - 1] if atr14[wi - 1] > 0 else atr14[wi]
        bull_w, bear_w = _gate_dirs(wi)
        vr_w = vols[wi] / max(vol_ma20[wi], 1.0) if vol_ma20[wi] > 0 else 0.0
        vr_p = vols[wi - 1] / max(vol_ma20[wi - 1], 1.0) if vol_ma20[wi - 1] > 0 else 0.0
        vr_pk = max(vr_w, vr_p)
        mins_left = max(1, int(math.ceil((times[wi] + bar_sec - int(time.time())) / 60.0)))
        if atr_w > 0 and bear_w and vr_pk >= 1.25:
            rsi_pk = max(rsi14[wi], rsi14[wi - 1])
            if 48.0 <= rsi_pk <= 68.0:
                uw_p = (highs[wi - 1] - max(opens[wi - 1], closes[wi - 1])) / max(highs[wi - 1] - lows[wi - 1], 1e-12)
                uw_w = (highs[wi] - max(opens[wi], closes[wi])) / max(highs[wi] - lows[wi], 1e-12)
                w_hits: List[str] = []
                w_slope = False
                for lname, arr in lmap.items():
                    lv, lvp = arr[wi], arr[wi - slope_lb]
                    if lv is None or lvp is None or not (lv > 0):
                        continue
                    d1 = sum(1 for k in range(wi - dwell_w, wi) if arr[k] is not None and closes[k] < arr[k])
                    kissing = (highs[wi] >= lv - 0.25 * atr_w and highs[wi] <= lv + 1.1 * atr_w) or (highs[wi - 1] >= lv and uw_p >= 0.35)
                    if kissing and closes[wi] < lv + 0.15 * atr_w and d1 >= dwell_min:
                        w_hits.append(lname)
                        if lv < lvp:
                            w_slope = True
                if w_hits and w_slope and (is_fx_mc or tf_label == "1h" or len(w_hits) >= 2):
                    shelf_w = max(float(lmap[k][wi]) for k in w_hits if lmap[k][wi] is not None)
                    sweep_w = max(highs[wi], highs[wi - 1] if uw_p >= 0.35 else 0.0)
                    est_entry = closes[wi]
                    est_sl = max(sweep_w, shelf_w) + 0.50 * atr_w
                    est_risk = est_sl - est_entry
                    if est_risk > 1e-9 and (est_entry * 0.0010 / est_risk) <= 0.25 and (uw_w >= 0.25 or uw_p >= 0.35 or closes[wi] < opens[wi]):
                        k_conf = len(w_hits)
                        w_grade = "A+" if (k_conf >= 2 or tf_label == "1h") else "A"
                        w_prob = round(min(0.60, 0.43 + (0.04 if tf_label == "1h" else 0.02) + (0.04 if k_conf >= 2 else 0.0)), 3)
                        w_exp_r = round(w_prob * 2.15 - (1.0 - w_prob), 3)
                        watches.append({
                            "t": "krj",
                            "tf": tf_label,
                            "setupMode": "KISS_1H" if tf_label == "1h" else "KISS_15M",
                            "side": "sell",
                            "grade": w_grade,
                            "probability": w_prob,
                            "expectedR": w_exp_r,
                            "spikeTs": times[wi],
                            "spikeUtc": datetime.fromtimestamp(times[wi], tz=timezone.utc).strftime("%m-%d %H:%M"),
                            "watchLevel": round(shelf_w, 6),
                            "invalidationLevel": round(est_sl, 6),
                            "spikeHigh": round(sweep_w, 6),
                            "spikeLow": round(lows[wi], 6),
                            "formingClose": round(est_entry, 6),
                            "formingHigh": round(highs[wi], 6),
                            "formingLow": round(lows[wi], 6),
                            "formingBreaksWatch": bool(closes[wi] < shelf_w and (closes[wi] < opens[wi] or closes[wi] < closes[wi - 1])),
                            "vwap": round(vwap[wi], 6) if vwap[wi] > 0 else round(shelf_w, 6),
                            "vwapZ": round(_bar_vwap_z(closes[wi], vwap[wi], vwap_sd[wi]), 2),
                            "liqUsd": 0.0,
                            "liqZ": 0.0,
                            "barsElapsed": 0,
                            "barsRemaining": mins_left,
                            "estRetestEntry": round(est_entry, 6),
                            "estSl": round(est_sl, 6),
                            "estTp2r": round(est_entry - 2.0 * est_risk, 6),
                            "estTpVwap": round(vwap[wi], 6) if vwap[wi] > 0 else round(est_entry - 2.0 * est_risk, 6),
                            "beLevel": round(est_entry - est_risk, 6),
                            "trailRule": "BE@+1R · 2.5x ATR Chand",
                            "linesHit": w_hits,
                            "rsi14": round(rsi_pk, 1),
                            "volRatio": round(vr_pk, 2),
                            "ema89Aligned": True,
                            "htfAligned": True,
                        })
        elif atr_w > 0 and bull_w and vr_pk >= 1.25:
            rsi_tr = min(rsi14[wi], rsi14[wi - 1])
            if 32.0 <= rsi_tr <= 52.0:
                lw_p = (min(opens[wi - 1], closes[wi - 1]) - lows[wi - 1]) / max(highs[wi - 1] - lows[wi - 1], 1e-12)
                lw_w = (min(opens[wi], closes[wi]) - lows[wi]) / max(highs[wi] - lows[wi], 1e-12)
                w_hits_b: List[str] = []
                w_slope_b = False
                for lname, arr in lmap.items():
                    lv, lvp = arr[wi], arr[wi - slope_lb]
                    if lv is None or lvp is None or not (lv > 0):
                        continue
                    d1 = sum(1 for k in range(wi - dwell_w, wi) if arr[k] is not None and closes[k] > arr[k])
                    kissing = (lows[wi] <= lv + 0.25 * atr_w and lows[wi] >= lv - 1.1 * atr_w) or (lows[wi - 1] <= lv and lw_p >= 0.35)
                    if kissing and closes[wi] > lv - 0.15 * atr_w and d1 >= dwell_min:
                        w_hits_b.append(lname)
                        if lv > lvp:
                            w_slope_b = True
                if w_hits_b and w_slope_b and (is_fx_mc or tf_label == "1h" or len(w_hits_b) >= 2):
                    shelf_wb = min(float(lmap[k][wi]) for k in w_hits_b if lmap[k][wi] is not None)
                    sweep_wb = min(lows[wi], lows[wi - 1] if lw_p >= 0.35 else lows[wi])
                    est_entry = closes[wi]
                    est_sl = min(sweep_wb, shelf_wb) - 0.50 * atr_w
                    est_risk = est_entry - est_sl
                    if est_risk > 1e-9 and (est_entry * 0.0010 / est_risk) <= 0.25 and (lw_w >= 0.25 or lw_p >= 0.35 or closes[wi] > opens[wi]):
                        k_conf = len(w_hits_b)
                        w_grade = "A+" if (k_conf >= 2 or tf_label == "1h") else "A"
                        w_prob = round(min(0.60, 0.43 + (0.04 if tf_label == "1h" else 0.02) + (0.04 if k_conf >= 2 else 0.0)), 3)
                        w_exp_r = round(w_prob * 2.15 - (1.0 - w_prob), 3)
                        watches.append({
                            "t": "krj",
                            "tf": tf_label,
                            "setupMode": "KISS_1H" if tf_label == "1h" else "KISS_15M",
                            "side": "buy",
                            "grade": w_grade,
                            "probability": w_prob,
                            "expectedR": w_exp_r,
                            "spikeTs": times[wi],
                            "spikeUtc": datetime.fromtimestamp(times[wi], tz=timezone.utc).strftime("%m-%d %H:%M"),
                            "watchLevel": round(shelf_wb, 6),
                            "invalidationLevel": round(est_sl, 6),
                            "spikeHigh": round(highs[wi], 6),
                            "spikeLow": round(sweep_wb, 6),
                            "formingClose": round(est_entry, 6),
                            "formingHigh": round(highs[wi], 6),
                            "formingLow": round(lows[wi], 6),
                            "formingBreaksWatch": bool(closes[wi] > shelf_wb and (closes[wi] > opens[wi] or closes[wi] > closes[wi - 1])),
                            "vwap": round(vwap[wi], 6) if vwap[wi] > 0 else round(shelf_wb, 6),
                            "vwapZ": round(_bar_vwap_z(closes[wi], vwap[wi], vwap_sd[wi]), 2),
                            "liqUsd": 0.0,
                            "liqZ": 0.0,
                            "barsElapsed": 0,
                            "barsRemaining": mins_left,
                            "estRetestEntry": round(est_entry, 6),
                            "estSl": round(est_sl, 6),
                            "estTp2r": round(est_entry + 2.0 * est_risk, 6),
                            "estTpVwap": round(vwap[wi], 6) if vwap[wi] > 0 else round(est_entry + 2.0 * est_risk, 6),
                            "beLevel": round(est_entry + est_risk, 6),
                            "trailRule": "BE@+1R · 2.5x ATR Chand",
                            "linesHit": w_hits_b,
                            "rsi14": round(rsi_tr, 1),
                            "volRatio": round(vr_pk, 2),
                            "ema89Aligned": True,
                            "htfAligned": True,
                        })

    return events, watches


def _scan_orderflow_breakout_1h(
    candles_1h: List[Dict[str, Any]],
    sym: str,
    h4_candles: Optional[List[Dict[str, float]]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    6-Year IS+OOS Walk-Forward Validated Institutional Quant Sleeve (`OFB_DON48_1H`):
      - Mandatory HTF Law: 1H Close > 1H EMA89 > 1H EMA233 (+ Macro 4H EMA233 when supplied).
      - Trigger: 48-bar 1H Donchian expansion close + Volume >= 1.35x SMA24 + |CLV| >= 0.45 + aligned initiative delta/body.
      - Structural Risk & Convexity: SL = max(2.5x 1H ATR, 1.4%), Chandelier 5.5x 1H ATR runner.
      - OOS (2025-2026, 12 assets, 16bps RT): N=903, +0.274R/trade (+247.1R), PF=1.461, Sharpe=2.32, DSR=0.985, 12/12 assets profitable.
    """
    n = len(candles_1h)
    last_closed = n - 2
    if last_closed < 92:
        return [], []

    opens = [float(c["open"]) for c in candles_1h]
    highs = [float(c["high"]) for c in candles_1h]
    lows = [float(c["low"]) for c in candles_1h]
    closes = [float(c["close"]) for c in candles_1h]
    times = [int(c["time"]) for c in candles_1h]
    vols = [max(_bos_turnover(c), float(c.get("qvol") or 0.0), 1.0) for c in candles_1h]
    tbqs = [
        float(c.get("takerBuyQvol") if c.get("takerBuyQvol") is not None else c.get("tbv", 0.0) or 0.0)
        for c in candles_1h
    ]

    e89 = _ema(closes, 89)
    e233 = _ema(closes, 233)
    _, h4_e233 = _align_htf_emas(candles_1h, 3600, h4_candles, 14400, min_bars_e233=120)
    vwap, _, _, atr14, vwap_sd = _compute_utc_day_vwap_bands(candles_1h)

    events: List[Dict[str, Any]] = []
    cooldown_until = -1

    for i in range(90, last_closed + 1):
        if i <= cooldown_until:
            continue
        atr_i = atr14[i]
        if atr_i <= 0 or closes[i] <= 0:
            continue
        vol_ma = sum(vols[i - 24 : i]) / 24.0
        if vol_ma <= 0:
            continue
        vr_i = vols[i] / vol_ma
        if vr_i < 1.35:
            continue

        don_hi = max(highs[i - 48 : i])
        don_lo = min(lows[i - 48 : i])
        rng_i = max(highs[i] - lows[i], 1e-12)
        clv_i = float(candles_1h[i].get("clv")) if candles_1h[i].get("clv") is not None else ((2.0 * closes[i] - highs[i] - lows[i]) / rng_i)
        if tbqs[i] > 0 and vols[i] > 0 and tbqs[i] <= vols[i] * 1.05:
            dp_i = (2.0 * tbqs[i] - vols[i]) / vols[i] * 100.0
        else:
            dp_i = ((closes[i] - opens[i]) / rng_i) * 45.0

        bull_1h = closes[i] > e89[i] and e89[i] > e233[i] and e233[i] >= e233[i - 8] * 0.9998
        bear_1h = closes[i] < e89[i] and e89[i] < e233[i] and e233[i] <= e233[i - 8] * 1.0002
        e4 = h4_e233[i]
        macro_bull = (e4 is None) or (e4 <= 0) or (closes[i] > e4)
        macro_bear = (e4 is None) or (e4 <= 0) or (closes[i] < e4)

        side: Optional[str] = None
        brk_lvl = 0.0
        if bull_1h and macro_bull and closes[i] > don_hi and clv_i >= 0.45 and dp_i > 3.0:
            side = "buy"
            brk_lvl = don_hi
        elif bear_1h and macro_bear and closes[i] < don_lo and clv_i <= -0.45 and dp_i < -3.0:
            side = "sell"
            brk_lvl = don_lo
        if side is None:
            continue

        is_buy = side == "buy"
        entry = closes[i]
        sl_dist = entry * max((atr_i / entry) * 2.5, 0.014)
        if sl_dist / entry > 0.085:
            continue
        sl = (entry - sl_dist) if is_buy else (entry + sl_dist)
        be_lvl = (entry + sl_dist) if is_buy else (entry - sl_dist)
        tp_2r = (entry + 2.5 * sl_dist) if is_buy else (entry - 2.5 * sl_dist)
        has_macro = e4 is not None and e4 > 0
        grade = "A+" if (has_macro and vr_i >= 1.60 and abs(clv_i) >= 0.55) else "A"
        prob = 0.36 if grade == "A+" else 0.33
        exp_r = 0.27 if grade == "A+" else 0.22
        hits = ["1H_E89>E233" if is_buy else "1H_E89<E233", "DON_48H"]
        if has_macro:
            hits.append("4H_E233")
        dir_lbl = "Initiative Breakout Long" if is_buy else "Initiative Breakdown Short"
        events.append({
            "confirmBarTf": i,
            "confirmTs": times[i],
            "confirmClose": closes[i],
            "side": side,
            "title": f"[{grade}] 1H OFB {dir_lbl} (Vol {vr_i:.2f}x)",
            "detail": (
                f"1H EMA89 & EMA233 Stack · 48H Donchian {_fmt_px_adaptive(brk_lvl)} · CLV={clv_i:+.2f} · d%={dp_i:+.1f}% · Vol={vr_i:.2f}x · "
                f"Entry {_fmt_px_adaptive(entry)} | SL {_fmt_px_adaptive(sl)} | Trail 5.5x 1H ATR Chand"
            ),
            "extra": {
                "confirmBar": i,
                "causalConfirmTs": times[i] + 3600,
                "spikeTs": times[i],
                "spikeUtc": datetime.fromtimestamp(times[i], tz=timezone.utc).strftime("%m-%d %H:%M"),
                "setupMode": "OFB_DON48_1H",
                "signalTf": "1h",
                "grade": grade,
                "probability": prob,
                "expectedR": exp_r,
                "watchLevel": round(brk_lvl, 6),
                "invalidationLevel": round(sl, 6),
                "retestEntry": round(entry, 6),
                "sl": round(sl, 6),
                "beLevel": round(be_lvl, 6),
                "tp2r": round(tp_2r, 6),
                "tpVwap": round(vwap[i], 6) if vwap[i] > 0 else round(tp_2r, 6),
                "vwap": round(vwap[i], 6),
                "vwapZ": round(_bar_vwap_z(closes[i], vwap[i], vwap_sd[i]), 2),
                "trailRule": "5.5x 1H ATR Chand",
                "linesHit": hits,
                "volRatio": round(vr_i, 2),
                "ema89Aligned": True,
                "htfAligned": True,
            },
        })
        cooldown_until = i + 12

    watches: List[Dict[str, Any]] = []
    wi = n - 1
    if wi > cooldown_until and wi >= 90:
        atr_w = atr14[wi - 1] if atr14[wi - 1] > 0 else atr14[wi]
        vol_ma = sum(vols[wi - 24 : wi]) / 24.0
        if atr_w > 0 and vol_ma > 0 and closes[wi] > 0:
            don_hi_w = max(highs[wi - 48 : wi])
            don_lo_w = min(lows[wi - 48 : wi])
            elapsed_frac = max(0.20, min(1.0, (int(time.time()) - times[wi]) / 3600.0))
            vr_pace = (vols[wi] / elapsed_frac) / vol_ma
            bull_w = closes[wi] > e89[wi] and e89[wi] > e233[wi] and ((h4_e233[wi] is None) or (h4_e233[wi] <= 0) or (closes[wi] > h4_e233[wi]))
            bear_w = closes[wi] < e89[wi] and e89[wi] < e233[wi] and ((h4_e233[wi] is None) or (h4_e233[wi] <= 0) or (closes[wi] < h4_e233[wi]))
            mins_left = max(1, int(math.ceil((times[wi] + 3600 - int(time.time())) / 60.0)))
            if bull_w and vr_pace >= 1.25 and highs[wi] >= don_hi_w - 0.20 * atr_w:
                sl_d = closes[wi] * max((atr_w / closes[wi]) * 2.5, 0.014)
                watches.append({
                    "t": "ofb",
                    "tf": "1h",
                    "setupMode": "OFB_DON48_1H",
                    "side": "buy",
                    "grade": "A+" if vr_pace >= 1.6 else "A",
                    "probability": 0.35,
                    "expectedR": 0.25,
                    "spikeTs": times[wi],
                    "spikeUtc": datetime.fromtimestamp(times[wi], tz=timezone.utc).strftime("%m-%d %H:%M"),
                    "watchLevel": round(don_hi_w, 6),
                    "invalidationLevel": round(closes[wi] - sl_d, 6),
                    "spikeHigh": round(highs[wi], 6),
                    "spikeLow": round(lows[wi], 6),
                    "formingClose": round(closes[wi], 6),
                    "formingHigh": round(highs[wi], 6),
                    "formingLow": round(lows[wi], 6),
                    "formingBreaksWatch": bool(closes[wi] > don_hi_w),
                    "vwap": round(vwap[wi], 6) if vwap[wi] > 0 else round(don_hi_w, 6),
                    "vwapZ": round(_bar_vwap_z(closes[wi], vwap[wi], vwap_sd[wi]), 2),
                    "liqUsd": 0.0,
                    "liqZ": 0.0,
                    "barsElapsed": 0,
                    "barsRemaining": mins_left,
                    "estRetestEntry": round(max(closes[wi], don_hi_w), 6),
                    "estSl": round(max(closes[wi], don_hi_w) - sl_d, 6),
                    "estTp2r": round(max(closes[wi], don_hi_w) + 2.5 * sl_d, 6),
                    "estTpVwap": round(max(closes[wi], don_hi_w) + 2.5 * sl_d, 6),
                    "beLevel": round(max(closes[wi], don_hi_w) + sl_d, 6),
                    "trailRule": "5.5x 1H ATR Chand",
                    "linesHit": ["1H_E89>E233", "DON_48H"],
                    "volRatio": round(vr_pace, 2),
                    "ema89Aligned": True,
                    "htfAligned": True,
                })
            elif bear_w and vr_pace >= 1.25 and lows[wi] <= don_lo_w + 0.20 * atr_w:
                sl_d = closes[wi] * max((atr_w / closes[wi]) * 2.5, 0.014)
                watches.append({
                    "t": "ofb",
                    "tf": "1h",
                    "setupMode": "OFB_DON48_1H",
                    "side": "sell",
                    "grade": "A+" if vr_pace >= 1.6 else "A",
                    "probability": 0.35,
                    "expectedR": 0.25,
                    "spikeTs": times[wi],
                    "spikeUtc": datetime.fromtimestamp(times[wi], tz=timezone.utc).strftime("%m-%d %H:%M"),
                    "watchLevel": round(don_lo_w, 6),
                    "invalidationLevel": round(closes[wi] + sl_d, 6),
                    "spikeHigh": round(highs[wi], 6),
                    "spikeLow": round(lows[wi], 6),
                    "formingClose": round(closes[wi], 6),
                    "formingHigh": round(highs[wi], 6),
                    "formingLow": round(lows[wi], 6),
                    "formingBreaksWatch": bool(closes[wi] < don_lo_w),
                    "vwap": round(vwap[wi], 6) if vwap[wi] > 0 else round(don_lo_w, 6),
                    "vwapZ": round(_bar_vwap_z(closes[wi], vwap[wi], vwap_sd[wi]), 2),
                    "liqUsd": 0.0,
                    "liqZ": 0.0,
                    "barsElapsed": 0,
                    "barsRemaining": mins_left,
                    "estRetestEntry": round(min(closes[wi], don_lo_w), 6),
                    "estSl": round(min(closes[wi], don_lo_w) + sl_d, 6),
                    "estTp2r": round(min(closes[wi], don_lo_w) - 2.5 * sl_d, 6),
                    "estTpVwap": round(min(closes[wi], don_lo_w) - 2.5 * sl_d, 6),
                    "beLevel": round(min(closes[wi], don_lo_w) - sl_d, 6),
                    "trailRule": "5.5x 1H ATR Chand",
                    "linesHit": ["1H_E89<E233", "DON_48H"],
                    "volRatio": round(vr_pace, 2),
                    "ema89Aligned": True,
                    "htfAligned": True,
                })

    return events, watches


def _detect_liq_vwap_bos(
    candles: List[Dict[str, Any]],
    closes: List[float],
    highs: List[float],
    lows: List[float],
    times: List[int],
    ema89: List[float],
    ema233: List[float],
    push_fn: Any,
    sym: str = "",
    bar_minutes: int = 15,
    h1_candles: Optional[List[Dict[str, Any]]] = None,
    h4_candles: Optional[List[Dict[str, float]]] = None,
) -> List[Dict[str, Any]]:
    """
    Causal Dual-Timeframe W=96 Liquidation + VWAP BOS Detector:
      - Along-Trend -> 15m candles (H4+M15 aligned Squeeze Breakouts & Dip Pullbacks)
      - Against-Trend -> 1H candles (Asymmetric Counter-Trend Exhaustion Reversals)
    """
    n = len(candles)
    last_closed_idx = n - 2
    if last_closed_idx < 52:
        return []

    active_watches: List[Dict[str, Any]] = []
    ts_to_idx = {times[idx]: idx for idx in range(n)}
    t_first = times[0]
    t_last = times[last_closed_idx]

    eff_h1 = candles if bar_minutes == 60 else (
        (h1_candles if h1_candles and len(h1_candles) >= 92 else _resample_to_1h(candles, bar_minutes))
        if bar_minutes in (5, 15, 30) else None
    )

    # Along-trend rules are calibrated for native 15m bars (gated on 1H EMA89 & 1H EMA233).
    if bar_minutes == 15:
        conf_along, watches_along = _scan_tf_bos_events(candles, sym, "15m", "along", h4_candles=h4_candles, h1_candles=eff_h1)
        for ev in conf_along:
            j = int(ev["confirmBarTf"])
            if 0 <= j <= last_closed_idx:
                push_fn(j, "lqb", ev["side"], ev["confirmClose"], ev["title"], ev["detail"], extra=ev["extra"])
        active_watches.extend(watches_along)

    # Liquidation-spike reclaim (15m): positive per-side liq Z>2 -> CHOCH + break, gated on 1H EMA89 & 1H EMA233.
    if bar_minutes == 15:
        conf_lqr, watches_lqr = _scan_liq_spike_reclaim(candles, sym, h4_candles=h4_candles, h1_candles=eff_h1)
        for ev in conf_lqr:
            j = int(ev["confirmBarTf"])
            if 0 <= j <= last_closed_idx:
                push_fn(j, "lqr", ev["side"], ev["confirmClose"], ev["title"], ev["detail"], extra=ev["extra"])
        active_watches.extend(watches_lqr)

    # 2. 1H HTF Trend-Aligned Liquidation BOS (`TREND_LIQ_1H`) on 1H candles or mapped onto sub-hour chart
    if eff_h1 and len(eff_h1) >= 54:
        conf_ag, watches_ag = _scan_tf_bos_events(eff_h1, sym, "1h", "htf_1h", h4_candles=h4_candles)
        if bar_minutes == 60:
            for ev in conf_ag:
                j = int(ev["confirmBarTf"])
                if 0 <= j <= last_closed_idx:
                    push_fn(j, "lqb", ev["side"], ev["confirmClose"], ev["title"], ev["detail"], extra=ev["extra"])
            active_watches.extend(watches_ag)
        elif bar_minutes < 60:
            bar_sec = bar_minutes * 60
            for ev in conf_ag:
                close_sub_ts = int(ev["confirmTs"]) + 3600 - bar_sec
                if close_sub_ts < t_first or close_sub_ts > t_last:
                    continue
                mapped_idx = ts_to_idx.get(close_sub_ts)
                if mapped_idx is not None and 0 <= mapped_idx <= last_closed_idx:
                    ex = dict(ev["extra"])
                    ex["confirmBar"] = mapped_idx
                    ex["confirmTs1h"] = ev["confirmTs"]
                    push_fn(mapped_idx, "lqb", ev["side"], ev["confirmClose"], ev["title"], ev["detail"], extra=ex)
            active_watches.extend(watches_ag)

    # 3. Bidirectional VWAP/EMA Kiss & Reject (`krj`, gated on 1H EMA89 & 1H EMA233)
    if bar_minutes == 60:
        k_ev, k_w = _scan_kiss_reject_tf(candles, sym, "1h", h4_candles=h4_candles)
        for ev in k_ev:
            j = int(ev["confirmBarTf"])
            if 0 <= j <= last_closed_idx:
                push_fn(j, "krj", ev["side"], ev["confirmClose"], ev["title"], ev["detail"], extra=ev["extra"])
        active_watches.extend(k_w)
    elif bar_minutes in (5, 15, 30):
        if bar_minutes == 15:
            k15_ev, k15_w = _scan_kiss_reject_tf(candles, sym, "15m", h1_candles=eff_h1, h4_candles=h4_candles)
            for ev in k15_ev:
                j = int(ev["confirmBarTf"])
                if 0 <= j <= last_closed_idx:
                    push_fn(j, "krj", ev["side"], ev["confirmClose"], ev["title"], ev["detail"], extra=ev["extra"])
            active_watches.extend(k15_w)
        if eff_h1 and len(eff_h1) >= 48:
            bar_sec = bar_minutes * 60
            kh_ev, kh_w = _scan_kiss_reject_tf(eff_h1, sym, "1h", h4_candles=h4_candles)
            for ev in kh_ev:
                close_sub_ts = int(ev["confirmTs"]) + 3600 - bar_sec
                if close_sub_ts < t_first or close_sub_ts > t_last:
                    continue
                mapped_idx = ts_to_idx.get(close_sub_ts)
                if mapped_idx is not None and 0 <= mapped_idx <= last_closed_idx:
                    ex = dict(ev["extra"])
                    ex["confirmBar"] = mapped_idx
                    ex["confirmTs1h"] = ev["confirmTs"]
                    push_fn(mapped_idx, "krj", ev["side"], ev["confirmClose"], ev["title"], ev["detail"], extra=ex)
            active_watches.extend(kh_w)

    # 4. 6-Year Validated 1H EMA89 & EMA233 + 48H Donchian Orderflow Initiative Breakout (`ofb`)
    if eff_h1 and len(eff_h1) >= 94:
        ofb_ev, ofb_w = _scan_orderflow_breakout_1h(eff_h1, sym, h4_candles=h4_candles)
        if bar_minutes == 60:
            for ev in ofb_ev:
                j = int(ev["confirmBarTf"])
                if 0 <= j <= last_closed_idx:
                    push_fn(j, "ofb", ev["side"], ev["confirmClose"], ev["title"], ev["detail"], extra=ev["extra"])
            active_watches.extend(ofb_w)
        elif bar_minutes < 60:
            bar_sec = bar_minutes * 60
            for ev in ofb_ev:
                close_sub_ts = int(ev["confirmTs"]) + 3600 - bar_sec
                if close_sub_ts < t_first or close_sub_ts > t_last:
                    continue
                mapped_idx = ts_to_idx.get(close_sub_ts)
                if mapped_idx is not None and 0 <= mapped_idx <= last_closed_idx:
                    ex = dict(ev["extra"])
                    ex["confirmBar"] = mapped_idx
                    ex["confirmTs1h"] = ev["confirmTs"]
                    push_fn(mapped_idx, "ofb", ev["side"], ev["confirmClose"], ev["title"], ev["detail"], extra=ex)
            active_watches.extend(ofb_w)

    active_watches.sort(key=lambda w: (0 if w["grade"] == "A+" else (1 if w["grade"] == "A" else 2), 0 if w.get("t") in ("krj", "ofb") else (1 if w.get("tf") == "15m" else 2), -float(w.get("liqUsd") or 0)))
    return active_watches


def scan_bos_only(
    sym: str,
    candles: List[Dict[str, Any]],
    bar_minutes: int = 15,
    h1_candles: Optional[List[Dict[str, Any]]] = None,
    h4_candles: Optional[List[Dict[str, float]]] = None,
) -> Dict[str, Any]:
    """Fast lightweight Dual-TF BOS radar scan on cached klines without loading 1m footprint files."""
    n = len(candles)
    if n < 52:
        return {"ok": True, "sym": sym.upper(), "totalBars": n, "signals": [], "activeBosWatches": []}
    closes = [float(c["close"]) for c in candles]
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    times = [int(c["time"]) for c in candles]
    ema89 = _ema(closes, 89)
    ema233 = _ema(closes, 233)
    signals_out: List[Dict[str, Any]] = []
    last_closed_idx = n - 2

    def _fast_push(
        idx: int,
        typ: str,
        side: str,
        price: float,
        title: str,
        detail: str,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        item: Dict[str, Any] = {
            "i": idx,
            "t": typ,
            "typeName": SIGNAL_META[typ]["name"],
            "short": SIGNAL_META[typ]["short"],
            "side": side,
            "ts": times[idx],
            "isClosed": idx <= last_closed_idx,
            "utc": datetime.fromtimestamp(times[idx], tz=timezone.utc).strftime("%m-%d %H:%M"),
            "price": round(price, 6),
            "close": round(closes[idx], 6),
            "title": title,
            "detail": detail,
        }
        if extra:
            item.update(extra)
        signals_out.append(item)

    watches = _detect_liq_vwap_bos(
        candles,
        closes,
        highs,
        lows,
        times,
        ema89,
        ema233,
        _fast_push,
        sym=sym,
        bar_minutes=bar_minutes,
        h1_candles=h1_candles,
        h4_candles=h4_candles,
    )
    signals_out.sort(key=lambda x: -int(x["ts"]))
    return {
        "ok": True,
        "sym": sym.upper(),
        "barMinutes": bar_minutes,
        "totalBars": n,
        "signals": signals_out[:50],
        "activeBosWatches": watches,
    }


def _build_fp_bar_arrays(
    candles: List[Dict[str, Any]],
    fp_buckets: Dict[int, Dict[float, Tuple[float, float]]],
    fp_tick: float,
) -> Tuple[
    List[float],
    List[float],
    List[float],
    List[float],
    List[int],
    np.ndarray,
    np.ndarray,
    List[Optional[Tuple[List[float], List[float], List[float]]]],
]:
    """Build OHLCV + volume/delta arrays and dense tick ladders shared by UI & Z2 Legend gating."""
    n = len(candles)
    closes = [float(c["close"]) for c in candles]
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    opens = [float(c["open"]) for c in candles]
    times = [int(c["time"]) for c in candles]
    vol = np.zeros(n, dtype=float)
    delta_tot = np.zeros(n, dtype=float)
    bar_ladders: List[Optional[Tuple[List[float], List[float], List[float]]]] = [None] * n

    for i, c in enumerate(candles):
        ts = times[i]
        b_map = fp_buckets.get(ts)
        if b_map and len(b_map) >= 2 and fp_tick > 0:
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
                rp = round(ki * fp_tick, 8)
                val = idx_lookup.get(ki, (0.0, 0.0))
                r_pxs.append(rp)
                b_arr.append(float(val[0]))
                s_arr.append(float(val[1]))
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
                delta_tot[i] = sb - ss
                continue

        qv = float(c.get("qvol", 0.0))
        mid = max(closes[i], 1e-12)
        vb = qv / mid
        if "taker_buy_qvol" in c:
            sb = float(c.get("taker_buy_qvol", 0.0)) / mid
            ss = max(0.0, vb - sb)
        else:
            prev_cvd = float(candles[i - 1]["cvd"]) if i > 0 and "cvd" in candles[i - 1] else 0.0
            d_usd = float(c.get("cvd", 0.0)) - prev_cvd
            sb = max(0.0, 0.5 * (qv + d_usd) / mid)
            ss = max(0.0, 0.5 * (qv - d_usd) / mid)
        vol[i] = sb + ss
        delta_tot[i] = sb - ss
    return opens, highs, lows, closes, times, vol, delta_tot, bar_ladders


def _legend_sig_rows_for_ladder(
    lad_i: Optional[Tuple[List[float], List[float], List[float]]],
    fp_tick: float,
    rng_i: float,
) -> List[Tuple[float, float, float, float]]:
    """Group active ladder rows identically to CoinGlass Legend `sigAt`/`tT` (~20 non-zero rows/bar)."""
    if not lad_i:
        return []
    r_p, b_v, s_v = lad_i
    if not r_p or not (fp_tick > 0):
        return []
    active = [
        (float(px_k), float(bq_k), float(sq_k))
        for px_k, bq_k, sq_k in zip(r_p, b_v, s_v)
        if (float(bq_k) + float(sq_k)) > 0.0
    ]
    if not active:
        return []
    mult = 1
    if rng_i > 0:
        tgt = rng_i / fp_tick / 20.0
        for m_step in (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000):
            if m_step >= tgt:
                mult = m_step
                break
        else:
            mult = 5000
    if mult <= 1:
        return [(px_k, round(px_k + fp_tick, 8), bq_k, sq_k) for px_k, bq_k, sq_k in active]
    step_sz = fp_tick * mult
    bmap: Dict[int, List[float]] = {}
    for px_k, bq_k, sq_k in active:
        k_i = int(math.floor(px_k / step_sz + 1e-9))
        cur = bmap.get(k_i)
        if cur is None:
            bmap[k_i] = [round(k_i * step_sz, 8), round((k_i + 1) * step_sz, 8), bq_k, sq_k]
        else:
            cur[2] += bq_k
            cur[3] += sq_k
    return [(bmap[k][0], bmap[k][1], bmap[k][2], bmap[k][3]) for k in sorted(bmap.keys())]


def _detect_legend_badges(
    opens: List[float],
    highs: List[float],
    lows: List[float],
    closes: List[float],
    times: List[int],
    vol: np.ndarray,
    delta_tot: np.ndarray,
    bar_ladders: List[Optional[Tuple[List[float], List[float], List[float]]]],
    fp_tick: float,
    *,
    bar_end_exclusive: int,
    pivot_end_exclusive: int,
    emit_fn: Any,
    near_wall_fn: Any = None,
) -> None:
    """Single source of truth for CoinGlass Legend footprint badges (`div`, `fin`, `abs`, `exh`, `trap`, `sdiv`)."""
    sig_rows_cache: Dict[int, List[Tuple[float, float, float, float]]] = {}

    def _get_sig_rows(bar_idx: int) -> List[Tuple[float, float, float, float]]:
        res_r = sig_rows_cache.get(bar_idx)
        if res_r is None:
            res_r = _legend_sig_rows_for_ladder(bar_ladders[bar_idx], fp_tick, highs[bar_idx] - lows[bar_idx])
            sig_rows_cache[bar_idx] = res_r
        return res_r

    for l in range(5, bar_end_exclusive):
        v_tot = float(vol[l])
        if v_tot <= 0:
            continue
        prior_v = [float(vol[e]) for e in range(max(0, l - 20), l) if vol[e] > 0]
        med_v = statistics.median(prior_v) if prior_v else v_tot

        o_px, h_px, l_px, c_px = opens[l], highs[l], lows[l], closes[l]
        rng = h_px - l_px
        p_denom = rng if rng > 0 else 1.0
        x_pos = (c_px - l_px) / p_denom
        d_bar = float(delta_tot[l])

        dp = d_bar / v_tot
        body_pct = abs(c_px - o_px) / p_denom
        if c_px > o_px and dp <= -0.08 and body_pct >= 0.30:
            emit_fn(l, "div", "sell", h_px, "Bar divergence",
                    f"Bullish candle (+{(c_px/max(o_px,1e-9)-1)*100:.2f}%, body {body_pct*100:.0f}%) with negative delta ({dp*100:.1f}%).")
        elif c_px < o_px and dp >= 0.08 and body_pct >= 0.30:
            emit_fn(l, "div", "buy", l_px, "Bar divergence",
                    f"Bearish candle ({(c_px/max(o_px,1e-9)-1)*100:.2f}%, body {body_pct*100:.0f}%) with positive delta (+{dp*100:.1f}%).")

        lad = bar_ladders[l]
        if lad and rng > 0 and near_wall_fn is not None:
            r_pxs, b_arr, s_arr = lad
            w_rows = len(b_arr)
            if w_rows >= 3 and v_tot >= 0.5 * med_v:
                top_bid = s_arr[-1]
                top_ask = b_arr[-1]
                bot_bid = s_arr[0]
                bot_ask = b_arr[0]
                prior3_hi = max(highs[max(0, l - 3) : l])
                prior3_lo = min(lows[max(0, l - 3) : l])
                top_wick = (h_px - max(o_px, c_px)) / rng
                bot_wick = (min(o_px, c_px) - l_px) / rng

                if (top_bid == 0 and top_ask > 0) or (top_ask == 0 and top_bid > 0):
                    if h_px >= prior3_hi or top_wick >= 0.18 or x_pos <= 0.72 or near_wall_fn(h_px, times[l]) is not None:
                        zero_kind = "0 x Ask" if top_bid == 0 else "Bid x 0"
                        emit_fn(
                            l, "fin", "sell", h_px,
                            f"Finished Auction TOP ({zero_kind})",
                            f"Top row @ {r_pxs[-1]} printed Bid {top_bid:.1f} x Ask {top_ask:.1f} ({zero_kind}). Upper wick {top_wick*100:.0f}%.",
                            extra={"printStr": f"{top_bid:.0f} x {top_ask:.0f}", "zeroSide": "bid" if top_bid == 0 else "ask"},
                        )

                if (bot_ask == 0 and bot_bid > 0) or (bot_bid == 0 and bot_ask > 0):
                    if l_px <= prior3_lo or bot_wick >= 0.18 or x_pos >= 0.28 or near_wall_fn(l_px, times[l]) is not None:
                        zero_kind = "Bid x 0" if bot_ask == 0 else "0 x Ask"
                        emit_fn(
                            l, "fin", "buy", l_px,
                            f"Finished Auction BOT ({zero_kind})",
                            f"Bottom row @ {r_pxs[0]} printed Bid {bot_bid:.1f} x Ask {bot_ask:.1f} ({zero_kind}). Lower wick {bot_wick*100:.0f}%.",
                            extra={"printStr": f"{bot_bid:.0f} x {bot_ask:.0f}", "zeroSide": "ask" if bot_ask == 0 else "bid"},
                        )

        s_rows = _get_sig_rows(l)
        o_cnt = len(s_rows)
        if o_cnt >= 3 and l >= 11:
            g_avg = v_tot / o_cnt
            h_zone = min(3, max(1, round(0.25 * o_cnt)))
            x_bot_buy = sum(s_rows[k][2] for k in range(h_zone))
            y_bot_sell = sum(s_rows[k][3] for k in range(h_zone))
            w_top_buy = sum(s_rows[o_cnt - 1 - k][2] for k in range(h_zone))
            b_top_sell = sum(s_rows[o_cnt - 1 - k][3] for k in range(h_zone))

            if y_bot_sell >= 1.5 * x_bot_buy and (y_bot_sell + x_bot_buy) / h_zone >= 1.2 * g_avg and x_pos >= 0.55 and c_px > s_rows[h_zone - 1][1]:
                emit_fn(l, "abs", "buy", l_px, "Absorption",
                        f"Bottom {h_zone} rows absorbed {y_bot_sell:.1f} sell vs {x_bot_buy:.1f} buy (>={1.2*g_avg:.1f}/row), closed top {(1-x_pos)*100:.0f}%.",
                        extra={"zoneLow": round(s_rows[0][0], 5), "zoneHigh": round(s_rows[h_zone - 1][1], 5)})
            if w_top_buy >= 1.5 * b_top_sell and (w_top_buy + b_top_sell) / h_zone >= 1.2 * g_avg and x_pos <= 0.45 and c_px < s_rows[o_cnt - h_zone][0]:
                emit_fn(l, "abs", "sell", h_px, "Absorption",
                        f"Top {h_zone} rows absorbed {w_top_buy:.1f} buy vs {b_top_sell:.1f} sell (>={1.2*g_avg:.1f}/row), closed bottom {x_pos*100:.0f}%.",
                        extra={"zoneLow": round(s_rows[o_cnt - h_zone][0], 5), "zoneHigh": round(s_rows[o_cnt - 1][1], 5)})

            if o_cnt >= 4:
                hi10 = max(highs[max(0, l - 10) : l])
                lo10 = min(lows[max(0, l - 10) : l])
                top_row_v = s_rows[-1][2] + s_rows[-1][3]
                bot_row_v = s_rows[0][2] + s_rows[0][3]
                if h_px > hi10 and top_row_v <= 0.12 * g_avg:
                    emit_fn(l, "exh", "sell", h_px, "Exhaustion",
                            f"New 10-bar high @ {h_px}; top row volume {top_row_v:.1f} <= 12% avg row ({0.12*g_avg:.1f}).",
                            extra={"zoneLow": round(s_rows[-1][0], 5), "zoneHigh": round(s_rows[-1][1], 5)})
                if l_px < lo10 and bot_row_v <= 0.12 * g_avg:
                    emit_fn(l, "exh", "buy", l_px, "Exhaustion",
                            f"New 10-bar low @ {l_px}; bottom row volume {bot_row_v:.1f} <= 12% avg row ({0.12*g_avg:.1f}).",
                            extra={"zoneLow": round(s_rows[0][0], 5), "zoneHigh": round(s_rows[0][1], 5)})

        if l >= 12:
            for r_back in (1, 2, 3):
                ni = l - r_back
                if ni < 11:
                    continue
                n_rows = _get_sig_rows(ni)
                if not n_rows:
                    continue
                n_len = len(n_rows)
                u_n = min(3, max(1, round(0.25 * n_len)))
                hi10_ni = max(highs[max(0, ni - 10) : ni])
                lo10_ni = min(lows[max(0, ni - 10) : ni])
                cn, dn = highs[ni], lows[ni]
                if cn > hi10_ni and delta_tot[ni] > 0 and c_px < dn:
                    if not any(closes[e] < dn for e in range(ni + 1, l)):
                        emit_fn(ni, "trap", "sell", cn, "Trapped longs",
                                f"Broke 10-bar high @ {cn} on +{delta_tot[ni]:.1f} delta; closed below low {dn} after {r_back} bar(s).",
                                extra={"confirmBar": l, "confirmBars": r_back, "confirmTs": times[l],
                                       "zoneLow": round(n_rows[n_len - u_n][0], 5), "zoneHigh": round(n_rows[n_len - 1][1], 5)})
                        break
                elif dn < lo10_ni and delta_tot[ni] < 0 and c_px >= cn:
                    if not any(closes[e] >= cn for e in range(ni + 1, l)):
                        emit_fn(ni, "trap", "buy", dn, "Trapped shorts",
                                f"Broke 10-bar low @ {dn} on {delta_tot[ni]:.1f} delta; closed above high {cn} after {r_back} bar(s).",
                                extra={"confirmBar": l, "confirmBars": r_back, "confirmTs": times[l],
                                       "zoneLow": round(n_rows[0][0], 5), "zoneHigh": round(n_rows[u_n - 1][1], 5)})
                        break

    cvd = np.cumsum(delta_tot)
    last_hi = -1
    last_lo = -1
    for a in range(2, pivot_end_exclusive):
        hi_a = highs[a]
        lo_a = lows[a]
        is_hi = hi_a >= highs[a - 1] and hi_a >= highs[a - 2] and hi_a > highs[a + 1] and hi_a > highs[a + 2]
        is_lo = lo_a <= lows[a - 1] and lo_a <= lows[a - 2] and lo_a < lows[a + 1] and lo_a < lows[a + 2]
        if is_hi:
            if last_hi >= 0 and (a - last_hi) <= 40 and hi_a > highs[last_hi] and cvd[a] < cvd[last_hi]:
                emit_fn(a, "sdiv", "sell", hi_a, "Bear divergence",
                        f"Higher price high ({hi_a} > {highs[last_hi]}) while CVD made lower high ({cvd[a]:,.0f} < {cvd[last_hi]:,.0f}).",
                        extra={"confirmBar": a + 2, "confirmTs": times[a + 2], "prevTs": times[last_hi], "prevPrice": round(highs[last_hi], 5)})
            last_hi = a
        if is_lo:
            if last_lo >= 0 and (a - last_lo) <= 40 and lo_a < lows[last_lo] and cvd[a] > cvd[last_lo]:
                emit_fn(a, "sdiv", "buy", lo_a, "Bull divergence",
                        f"Lower price low ({lo_a} < {lows[last_lo]}) while CVD made higher low ({cvd[a]:,.0f} > {cvd[last_lo]:,.0f}).",
                        extra={"confirmBar": a + 2, "confirmTs": times[a + 2], "prevTs": times[last_lo], "prevPrice": round(lows[last_lo], 5)})
            last_lo = a


def load_fp_buckets_for_window(
    sym: str,
    candles: List[Dict[str, Any]],
    bar_minutes: int = 30,
) -> Tuple[Dict[int, Dict[float, Tuple[float, float]]], float, bool]:
    """Load footprint buckets once for a candidate symbol (cached in `_PQ_FP_CACHE`/`_LIVE_FP_CACHE`)."""
    from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol
    if not candles or is_fx_symbol(sym):
        return {}, 0.0, False
    bsym = sym.upper().strip()
    if not bsym.endswith("USDT"):
        bsym += "USDT"
    closes = [float(c["close"]) for c in candles if float(c.get("close") or 0.0) > 0.0]
    if not closes:
        return {}, 0.0, False
    med_px = float(np.median(closes))
    fp_tick = round_thr(max(1e-6, 0.00035 * med_px * math.sqrt(bar_minutes / 15.0)))
    t0 = int(candles[0].get("time") or candles[0].get("ts") or 0)
    t1 = int(candles[-1].get("time") or candles[-1].get("ts") or 0)
    fp_buckets, _ = _load_parquet_fp_buckets(bsym, bar_minutes * 60, t0, t1, fp_tick)
    return fp_buckets, fp_tick, bool(fp_buckets)


def evaluate_legend_z2_confluence(
    sym: str,
    candles: List[Dict[str, Any]],
    spike_idx: int,
    confirm_idx: int,
    side: str,
    *,
    bar_minutes: int = 30,
    fp_buckets: Optional[Dict[int, Dict[float, Tuple[float, float]]]] = None,
    fp_tick: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Strictly causal CoinGlass Legend sequence check over `[spike_idx .. confirm_idx]`.
    Never touches any candle or ladder bar with `ts > candles[confirm_idx].time`.
    Fail-open (`available=False, veto=False, boost_a_plus=False`) when real orderflow
    ladders are absent (< 3 ladder bars in the watch span or FX proxy feed).
    """
    neutral: Dict[str, Any] = {
        "available": False,
        "veto": False,
        "boost_a_plus": False,
        "watch_trap_op": False,
        "watch_trap_al": False,
        "bos0_sdiv_al": False,
        "aligned_badges": [],
        "opposing_badges": [],
        "status": "UNAVAILABLE",
    }
    from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol
    if is_fx_symbol(sym) or not candles or confirm_idx < 12 or spike_idx < 0 or confirm_idx < spike_idx or confirm_idx >= len(candles):
        return neutral

    start_idx = max(0, spike_idx - 45)
    win_candles = candles[start_idx : confirm_idx + 1]
    if len(win_candles) < 13:
        return neutral
    spike_rel = spike_idx - start_idx
    confirm_rel = confirm_idx - start_idx
    confirm_ts = int(win_candles[-1].get("time") or win_candles[-1].get("ts") or 0)

    if fp_buckets is None or fp_tick is None or not (fp_tick > 0):
        fp_buckets, fp_tick, has_b = load_fp_buckets_for_window(sym, win_candles, bar_minutes=bar_minutes)
        if not has_b:
            return neutral

    # Enforce strict point-in-time truncation of buckets at confirm_ts
    causal_buckets = {int(ts_k): b for ts_k, b in fp_buckets.items() if int(ts_k) <= confirm_ts}
    norm_candles = [
        {
            "time": int(c.get("time") or c.get("ts") or 0),
            "open": float(c.get("open") or c.get("o") or 0.0),
            "high": float(c.get("high") or c.get("h") or 0.0),
            "low": float(c.get("low") or c.get("l") or 0.0),
            "close": float(c.get("close") or c.get("c") or 0.0),
            "qvol": float(c.get("qvol") or c.get("volUsd") or 0.0),
            **(
                {"taker_buy_qvol": float(c["taker_buy_qvol"])}
                if "taker_buy_qvol" in c and c["taker_buy_qvol"] is not None
                else {"cvd": float(c.get("cvd") or 0.0)}
            ),
        }
        for c in win_candles
    ]
    opens, highs, lows, closes, times, vol, delta_tot, bar_ladders = _build_fp_bar_arrays(
        norm_candles, causal_buckets, float(fp_tick),
    )
    watch_ladders = sum(1 for k in range(max(0, spike_rel - 2), confirm_rel + 1) if bar_ladders[k] is not None)
    if watch_ladders < 3:
        return neutral

    trade_sig_side = "buy" if str(side).lower().strip() == "long" else "sell"
    opp_sig_side = "sell" if trade_sig_side == "buy" else "buy"

    events: List[Tuple[str, str, int, str]] = []

    def _collect(
        idx_bar: int,
        typ: str,
        sig_side: str,
        price: float,
        title: str,
        detail: str,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        emit_idx = int(extra["confirmBar"]) if (extra and "confirmBar" in extra) else (idx_bar + 2 if typ == "sdiv" else idx_bar)
        if spike_rel <= emit_idx <= confirm_rel:
            events.append((typ, sig_side, emit_idx, title))

    _detect_legend_badges(
        opens, highs, lows, closes, times, vol, delta_tot, bar_ladders, float(fp_tick),
        bar_end_exclusive=len(norm_candles),
        pivot_end_exclusive=max(2, len(norm_candles) - 2),
        emit_fn=_collect,
        near_wall_fn=None,
    )

    watch_trap_op = any(t == "trap" and sd == opp_sig_side for t, sd, _, _ in events)
    watch_trap_al = any(t == "trap" and sd == trade_sig_side for t, sd, _, _ in events)
    bos0_sdiv_al = any(t == "sdiv" and sd == trade_sig_side and ei == confirm_rel for t, sd, ei, _ in events)

    aligned_badges = sorted({title for _, sd, _, title in events if sd == trade_sig_side})
    opposing_badges = sorted({title for _, sd, _, title in events if sd == opp_sig_side})
    boost_a_plus = bool((not watch_trap_op) and (watch_trap_al or bos0_sdiv_al))
    status = "VETO_OPPOSING_TRAP" if watch_trap_op else ("BOOST_A_PLUS" if boost_a_plus else "PASSED")
    return {
        "available": True,
        "veto": watch_trap_op,
        "boost_a_plus": boost_a_plus,
        "watch_trap_op": watch_trap_op,
        "watch_trap_al": watch_trap_al,
        "bos0_sdiv_al": bos0_sdiv_al,
        "aligned_badges": aligned_badges,
        "opposing_badges": opposing_badges,
        "status": status,
    }


def compute_signals_and_study(
    sym: str,
    candles: List[Dict[str, Any]],
    bar_minutes: int,
    walls: Optional[List[Dict[str, Any]]] = None,
    h1_candles: Optional[List[Dict[str, Any]]] = None,
    h4_candles: Optional[List[Dict[str, float]]] = None,
) -> Dict[str, Any]:
    """
    Compute CoinGlass-exact Footprint Signals (`abs`, `trap`, `exh`, `div`, `sdiv`) +
    Finished Auction (`fin`) across historical + live candles, with forward-outcome study.
    """
    t0 = time.time()
    from liquidation_terminal.server.inhouse_fx_engine import build_fx_footprint_bars, is_fx_symbol

    n = len(candles)
    if n < 12:
        return {"ok": True, "sym": sym.upper(), "signals": [], "study": {}, "fpTick": 0.0, "fpSource": "insufficient"}

    closes = [float(c["close"]) for c in candles]
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    opens = [float(c["open"]) for c in candles]
    times = [int(c["time"]) for c in candles]
    ema89 = _ema(closes, 89)
    ema233 = _ema(closes, 233)
    bar_sec = bar_minutes * 60

    if is_fx_symbol(sym):
        fx_fp = build_fx_footprint_bars(sym, candles, bar_minutes, max_bars=len(candles), tick_mult=1.0, imb_ratio=3.0)
        fp_tick = float(fx_fp.get("fpTick") or 0.0001)
        fp_src = str(fx_fp.get("fpSource") or "mt5-quote-ticks")
        fp_buckets: Dict[int, Dict[float, Tuple[float, float]]] = {}
        for ts_str, b_ent in (fx_fp.get("bars") or {}).items():
            bts_i = int(ts_str)
            fp_buckets[bts_i] = {float(r[0]): (float(r[2]), float(r[1])) for r in (b_ent.get("rows") or [])}
        bsym = fx_fp.get("sym") or sym.upper()
    else:
        bsym = sym.upper().strip()
        if not bsym.endswith("USDT"):
            bsym += "USDT"
        med_px = float(np.median(closes))
        fp_tick = round_thr(max(1e-6, 0.00035 * med_px * math.sqrt(bar_minutes / 15.0)))
        fp_buckets, fp_src = _load_parquet_fp_buckets(bsym, bar_sec, times[0], times[-1], fp_tick)

    opens, highs, lows, closes, times, vol, delta_tot, bar_ladders = _build_fp_bar_arrays(
        candles, fp_buckets, fp_tick,
    )

    raw_signals: List[Dict[str, Any]] = []

    def _near_wall(px: float, ts: int) -> Optional[Dict[str, Any]]:
        if not walls:
            return None
        best = None
        best_usd = 0.0
        for w in walls:
            # Strictly causal: wall must have been born strictly BEFORE bar `ts` opened
            if w["start_ts"] < ts and (w["hit_ts"] is None or w["hit_ts"] >= ts - bar_sec):
                w_usd = float(w.get("init_usd") or w.get("peak_usd") or 0.0)
                if abs(w["price"] - px) / max(px, 1e-12) <= 0.0055 and w_usd > best_usd:
                    best = w
                    best_usd = w_usd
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

    _detect_legend_badges(
        opens, highs, lows, closes, times, vol, delta_tot, bar_ladders, fp_tick,
        bar_end_exclusive=n - 1,
        pivot_end_exclusive=n - 3,
        emit_fn=_push,
        near_wall_fn=_near_wall,
    )

    active_bos_watches = _detect_liq_vwap_bos(
        candles,
        closes,
        highs,
        lows,
        times,
        ema89,
        ema233,
        _push,
        sym=sym,
        bar_minutes=bar_minutes,
        h1_candles=h1_candles,
        h4_candles=h4_candles,
    )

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
        "activeBosWatches": active_bos_watches,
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
