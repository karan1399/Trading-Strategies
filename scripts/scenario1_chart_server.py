"""Localhost interactive chart & backtester for Scenario 1 (4H EMA89>233 High -> 1H Kiss Short / Breach Long).

Reads historical 4H and 1H candles from `historical_data/mt5_parquet/{4H,1H}/<SYM>.parquet`
and serves a TradingView Lightweight Charts UI on http://127.0.0.1:3055.
"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import numpy as np
import pandas as pd

MT5_PARQUET_DIR = Path(__file__).resolve().parent.parent / "historical_data" / "mt5_parquet"
DIR_4H = MT5_PARQUET_DIR / "4H"
DIR_1H = MT5_PARQUET_DIR / "1H"
DIR_15M = MT5_PARQUET_DIR / "15M"


def list_available_symbols() -> list[str]:
    """Return sorted symbols that have 4H, 1H, and 15M parquet files."""
    if not DIR_4H.is_dir() or not DIR_1H.is_dir() or not DIR_15M.is_dir():
        return []
    s4 = {p.stem for p in DIR_4H.glob("*.parquet")}
    s1 = {p.stem for p in DIR_1H.glob("*.parquet")}
    s15 = {p.stem for p in DIR_15M.glob("*.parquet")}
    both = sorted(s4 & s1 & s15)
    # Put XAU / BTC / ETH / SOL first for convenience
    priority = [s for s in both if any(k in s.upper() for k in ("XAUUSD", "BTCUSD", "ETHUSD", "SOLUSD"))]
    rest = [s for s in both if s not in priority]
    return priority + rest


def _load_ohlcv(path: Path) -> pd.DataFrame:
    df = pd.read_parquet(path, columns=["timestamp", "open", "high", "low", "close"])
    df = df.dropna().drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)
    df["timestamp"] = df["timestamp"].astype(np.int64)
    for col in ("open", "high", "low", "close"):
        df[col] = df[col].astype(float)
    return df


def _adx_arr(h: np.ndarray, l: np.ndarray, c: np.ndarray, n: int = 14) -> np.ndarray:
    prev_c = np.roll(c, 1); prev_c[0] = c[0]
    prev_h = np.roll(h, 1); prev_h[0] = h[0]
    prev_l = np.roll(l, 1); prev_l[0] = l[0]
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))
    up_m, dn_m = h - prev_h, prev_l - l
    plus_dm = np.where((up_m > dn_m) & (up_m > 0), up_m, 0.0)
    minus_dm = np.where((dn_m > up_m) & (dn_m > 0), dn_m, 0.0)
    alpha = 1.0 / n
    atr = pd.Series(tr).ewm(alpha=alpha, adjust=False).mean().to_numpy(dtype=float)
    pdi = 100.0 * pd.Series(plus_dm).ewm(alpha=alpha, adjust=False).mean().to_numpy(dtype=float) / np.where(atr > 0, atr, np.nan)
    mdi = 100.0 * pd.Series(minus_dm).ewm(alpha=alpha, adjust=False).mean().to_numpy(dtype=float) / np.where(atr > 0, atr, np.nan)
    dx = 100.0 * np.abs(pdi - mdi) / np.where((pdi + mdi) > 0, pdi + mdi, np.nan)
    return pd.Series(dx).ewm(alpha=alpha, adjust=False).mean().to_numpy(dtype=float)


def run_scenario1(
    symbol: str,
    tf: str = "15M",
    entry_tf: str = "15M",
    range_mode: str = "swing_hl",
    rr: float = 2.0,
    one_shot: bool = False,
    enable_rej: bool = True,
    enable_brk: bool = True,
    enable_high: bool = True,
    enable_low: bool = True,
    exit_mode: str = "fixed",
    use_ema233: bool = False,
    use_atr_sl: bool = False,
    use_qual: bool = False,
) -> dict[str, Any]:
    """Track 4H High & Low (Swing H/L, CHoCH+BOS, Mother Range, or Prev 4H Bar) and trade 15M/1H Mean Reversion or Trend Breakout."""
    etf = entry_tf.upper()
    if etf not in ("15M", "1H"):
        etf = "15M"
    p4 = DIR_4H / f"{symbol}.parquet"
    pe = (DIR_15M if etf == "15M" else DIR_1H) / f"{symbol}.parquet"
    if not p4.is_file() or not pe.is_file():
        raise FileNotFoundError(f"Missing 4H or {etf} parquet for {symbol}")

    df4 = _load_ohlcv(p4)
    df1 = _load_ohlcv(pe)

    # 1. Build non-repainting 4H High & Low levels confirmed on 4H bar close (open_ts + 14400s)
    df4["confirm_ts"] = df4["timestamp"] + 14400
    h4 = df4["high"].to_numpy(dtype=float)
    l4 = df4["low"].to_numpy(dtype=float)
    c4 = df4["close"].to_numpy(dtype=float)
    ts4 = df4["confirm_ts"].to_numpy(dtype=np.int64)
    e233_4 = df4["close"].ewm(span=233, adjust=False).mean().to_numpy(dtype=float)

    htf_rows: list[tuple[int, float, float, int, int]] = []
    p_hi = np.full(len(df4), np.nan)
    p_lo = np.full(len(df4), np.nan)
    if range_mode == "prev_bar":
        for i in range(len(df4)):
            p_hi[i], p_lo[i] = h4[i], l4[i]
            htf_rows.append((int(ts4[i]), float(h4[i]), float(l4[i]), i, int(c4[i] > e233_4[i])))
    elif range_mode == "mother_range":
        cur_h, cur_l, lid = float(h4[0]), float(l4[0]), 0
        for i in range(len(df4)):
            if i > 0 and (c4[i] > cur_h or c4[i] < cur_l):
                cur_h, cur_l, lid = float(h4[i]), float(l4[i]), i
            p_hi[i], p_lo[i] = cur_h, cur_l
            htf_rows.append((int(ts4[i]), cur_h, cur_l, lid, int(c4[i] > e233_4[i])))
    elif range_mode == "choch_bos":
        # Unified p_len=3 4H CHoCH + BOS Tracker (zero lookahead: pivot p confirmed at p+3 close)
        cur_h, cur_l, lid_h, lid_l = np.nan, np.nan, 0, 0
        state = 0
        last_ph, last_pl = np.nan, np.nan
        p_len = 3
        for i in range(p_len, len(df4) - p_len):
            p = i - p_len
            if p >= p_len:
                if h4[p] >= np.max(h4[p - p_len : p + p_len + 1]):
                    last_ph = float(h4[p])
                if l4[p] <= np.min(l4[p - p_len : p + p_len + 1]):
                    last_pl = float(l4[p])
            if np.isfinite(last_ph) and np.isfinite(last_pl):
                if state <= 0 and c4[i] > last_ph:
                    state = 1
                    cur_h, cur_l = float(h4[i]), float(last_pl)
                    lid_h += 1; lid_l += 1
                elif state >= 0 and c4[i] < last_pl:
                    state = -1
                    cur_h, cur_l = float(last_ph), float(l4[i])
                    lid_h += 1; lid_l += 1
                elif state == 1 and c4[i] > last_ph:
                    cur_h = float(h4[i]); lid_h += 1
                elif state == -1 and c4[i] < last_pl:
                    cur_l = float(l4[i]); lid_l += 1
            if np.isfinite(cur_h) and np.isfinite(cur_l) and cur_h > cur_l:
                p_hi[i], p_lo[i] = cur_h, cur_l
                htf_rows.append((int(ts4[i]), cur_h, cur_l, lid_h * 10000 + lid_l, int(c4[i] > e233_4[i])))
    elif range_mode == "choch":
        cur_h, cur_l, lid = float(h4[0]), float(l4[0]), 0
        state = "NEUTRAL"
        last_pivot_h = float(h4[0])
        last_pivot_l = float(l4[0])
        for i in range(1, len(df4)):
            if i > 1 and i < len(df4) - 1:
                if h4[i - 1] >= max(h4[i - 2], h4[i]):
                    last_pivot_h = float(h4[i - 1])
                if l4[i - 1] <= min(l4[i - 2], l4[i]):
                    last_pivot_l = float(l4[i - 1])
            if state != "BEAR" and c4[i] < last_pivot_l:
                state = "BEAR"
                cur_h = last_pivot_h
                cur_l = float(l4[i])
                lid += 1
            elif state != "BULL" and c4[i] > last_pivot_h:
                state = "BULL"
                cur_l = last_pivot_l
                cur_h = float(h4[i])
                lid += 1
            p_hi[i], p_lo[i] = cur_h, cur_l
            htf_rows.append((int(ts4[i]), cur_h, cur_l, lid, int(c4[i] > e233_4[i])))
    else:
        # swing_hl: confirmed 2-left / 2-right 4H pivot High & Low (zero lookahead: active after bar p+2 closes)
        cur_h, cur_l, lid_h, lid_l = np.nan, np.nan, -1, -1
        for k in range(4, len(df4)):
            p = k - 2
            if h4[p] >= max(h4[p - 2], h4[p - 1], h4[p + 1], h4[p + 2]):
                cur_h, lid_h = float(h4[p]), p
            if l4[p] <= min(l4[p - 2], l4[p - 1], l4[p + 1], l4[p + 2]):
                cur_l, lid_l = float(l4[p]), p
            if np.isfinite(cur_h) and np.isfinite(cur_l):
                p_hi[k], p_lo[k] = cur_h, cur_l
                htf_rows.append((int(ts4[k]), cur_h, cur_l, lid_h * 10000 + lid_l, int(c4[k] > e233_4[k])))

    df4["prev_4h_high"] = p_hi
    df4["prev_4h_low"] = p_lo

    # Compute LTF ATR14, ADX14, CLV, and EMA233 causally
    h1_a, l1_a, c1_a = df1["high"].to_numpy(float), df1["low"].to_numpy(float), df1["close"].to_numpy(float)
    pc1 = np.roll(c1_a, 1); pc1[0] = c1_a[0]
    tr1 = np.maximum(h1_a - l1_a, np.maximum(np.abs(h1_a - pc1), np.abs(l1_a - pc1)))
    df1["atr_ltf"] = pd.Series(tr1).rolling(14).mean()
    df1["adx_ltf"] = _adx_arr(h1_a, l1_a, c1_a, 14)
    denom = np.where(h1_a > l1_a, h1_a - l1_a, 1.0)
    df1["clv_ltf"] = np.where(h1_a > l1_a, ((c1_a - l1_a) - (h1_a - c1_a)) / denom, 0.0)
    df1["ema233_ltf"] = df1["close"].ewm(span=233, adjust=False).mean()

    # 2. Map latest confirmed 4H High/Low onto each 15M/1H candle (point-in-time, zero lookahead)
    htf_state = pd.DataFrame(htf_rows, columns=["timestamp", "prev_4h_high", "prev_4h_low", "level_id", "ab233_4"])
    m1 = pd.merge_asof(df1.sort_values("timestamp"), htf_state.sort_values("timestamp"), on="timestamp", direction="backward")

    # 3. Simulate entries at entry candle close + SL behind candle + Fixed / Trailing exits
    trades: list[dict[str, Any]] = []
    open_trade: dict[str, Any] | None = None
    used_keys: set[tuple[int, str]] = set()

    ts1 = m1["timestamp"].to_numpy(dtype=np.int64)
    hi1 = m1["high"].to_numpy(dtype=float)
    lo1 = m1["low"].to_numpy(dtype=float)
    cl1 = m1["close"].to_numpy(dtype=float)
    atr1 = m1["atr_ltf"].to_numpy(dtype=float)
    adx1 = m1["adx_ltf"].to_numpy(dtype=float)
    clv1 = m1["clv_ltf"].to_numpy(dtype=float)
    e233_1 = m1["ema233_ltf"].to_numpy(dtype=float)
    ab233_4 = m1["ab233_4"].fillna(0).to_numpy(dtype=np.int8)
    h_lvl1 = m1["prev_4h_high"].to_numpy(dtype=float)
    l_lvl1 = m1["prev_4h_low"].to_numpy(dtype=float)
    lid1 = m1["level_id"].fillna(-1).to_numpy(dtype=np.int64)

    for j in range(len(m1)):
        # Manage open trade first (conservative: SL checked before TP/trail update on same bar)
        if open_trade is not None:
            side = open_trade["side"]
            entry = open_trade["entry"]
            cur_sl = open_trade["sl"]
            risk = open_trade["risk"]
            trig = open_trade["trigger"]
            hit_sl = (hi1[j] >= cur_sl) if side == "SELL" else (lo1[j] <= cur_sl)
            has_tp = (exit_mode == "fixed") or (exit_mode == "asym_trail" and "REJ" in trig)
            hit_tp = has_tp and ((lo1[j] <= open_trade["tp"]) if side == "SELL" else (hi1[j] >= open_trade["tp"]))
            if hit_sl or hit_tp:
                open_trade["exit_ts"] = int(ts1[j])
                if hit_sl:
                    open_trade["exit_price"] = float(cur_sl)
                    pnl_r = ((cur_sl - entry) / risk) if side == "BUY" else ((entry - cur_sl) / risk)
                else:
                    open_trade["exit_price"] = float(open_trade["tp"])
                    pnl_r = ((open_trade["tp"] - entry) / risk) if side == "BUY" else ((entry - open_trade["tp"]) / risk)
                open_trade["outcome"] = "WIN" if pnl_r > 0.05 else ("LOSS" if pnl_r < -0.05 else "BE")
                open_trade["pnl_r"] = round(float(pnl_r), 2)
                trades.append(open_trade)
                open_trade = None
                continue

            # Update trailing SL strictly from bar j highs/lows for bar j+1 onward
            br = ((hi1[j] - entry) / risk) if side == "BUY" else ((entry - lo1[j]) / risk)
            open_trade["peak_r"] = max(open_trade["peak_r"], br)
            open_trade["peak_px"] = max(open_trade["peak_px"], hi1[j]) if side == "BUY" else min(open_trade["peak_px"], lo1[j])
            if (exit_mode == "chan_trail" or (exit_mode == "asym_trail" and "BRK" in trig)) and open_trade["peak_r"] >= 1.5:
                a_p = atr1[j]
                if np.isfinite(a_p) and a_p > 0:
                    ns = (open_trade["peak_px"] - 2.5 * a_p) if side == "BUY" else (open_trade["peak_px"] + 2.5 * a_p)
                    if (side == "BUY" and ns > cur_sl) or (side == "SELL" and ns < cur_sl):
                        open_trade["sl"] = ns
            elif exit_mode == "trail_2r" and open_trade["peak_r"] >= 2.0:
                ns = (entry + (open_trade["peak_r"] - 1.0) * risk) if side == "BUY" else (entry - (open_trade["peak_r"] - 1.0) * risk)
                if (side == "BUY" and ns > cur_sl) or (side == "SELL" and ns < cur_sl):
                    open_trade["sl"] = ns
            continue

        hlvl = h_lvl1[j]
        llvl = l_lvl1[j]
        lid = int(lid1[j])
        if not (np.isfinite(hlvl) and np.isfinite(llvl)) or lid < 0:
            continue

        prev_c = cl1[j - 1] if j > 0 else np.nan
        double_engulf_inside = (lo1[j] <= llvl and hi1[j] >= hlvl) and (llvl <= cl1[j] <= hlvl)

        # Evaluate Breakout & Rejection against Prev 4H High and Prev 4H Low
        high_brk = enable_high and enable_brk and (cl1[j] > hlvl) and (lo1[j] <= hlvl or (np.isfinite(prev_c) and prev_c <= hlvl))
        low_brk  = enable_low  and enable_brk and (cl1[j] < llvl) and (hi1[j] >= llvl or (np.isfinite(prev_c) and prev_c >= llvl))
        if range_mode == "choch_bos" or use_qual:
            high_rej = enable_high and enable_rej and (not double_engulf_inside) and (np.isfinite(prev_c) and prev_c <= hlvl) and (hi1[j] >= hlvl) and (cl1[j] <= hlvl)
            low_rej  = enable_low  and enable_rej and (not double_engulf_inside) and (np.isfinite(prev_c) and prev_c >= llvl) and (lo1[j] <= llvl) and (cl1[j] >= llvl)
        else:
            high_rej = enable_high and enable_rej and (not double_engulf_inside) and (lo1[j] < hlvl <= hi1[j]) and (cl1[j] <= hlvl)
            low_rej  = enable_low  and enable_rej and (not double_engulf_inside) and (lo1[j] <= llvl < hi1[j]) and (cl1[j] >= llvl)

        lid_h_key = lid // 10000 if range_mode in ("choch_bos", "swing_hl") else lid
        lid_l_key = lid % 10000 if range_mode in ("choch_bos", "swing_hl") else lid

        cand: tuple[str, str, float, float, float, int] | None = None
        if high_brk and (not one_shot or (lid_h_key, "HIGH_BRK") not in used_keys):
            cand = ("BUY", "HIGH_BRK", hlvl, float(cl1[j]), float(lo1[j]), lid_h_key)
        elif low_brk and (not one_shot or (lid_l_key, "LOW_BRK") not in used_keys):
            cand = ("SELL", "LOW_BRK", llvl, float(cl1[j]), float(hi1[j]), lid_l_key)
        elif high_rej and (not one_shot or (lid_h_key, "HIGH_REJ") not in used_keys):
            cand = ("SELL", "HIGH_REJ", hlvl, float(cl1[j]), float(hi1[j]), lid_h_key)
        elif low_rej and (not one_shot or (lid_l_key, "LOW_REJ") not in used_keys):
            cand = ("BUY", "LOW_REJ", llvl, float(cl1[j]), float(lo1[j]), lid_l_key)

        if cand is not None:
            side, trig, lvl_px, entry, raw_sl, side_lid = cand
            is_b = (side == "BUY")
            a1 = atr1[j]
            if use_ema233:
                if is_b and not (ab233_4[j] == 1 and entry > e233_1[j]):
                    continue
                if (not is_b) and not (ab233_4[j] == 0 and entry < e233_1[j]):
                    continue
            if use_qual:
                if "REJ" in trig:
                    wp = ((entry - lo1[j]) / max(1e-9, hi1[j] - lo1[j])) if is_b else ((hi1[j] - entry) / max(1e-9, hi1[j] - lo1[j]))
                    if wp < 0.55:
                        continue
                else:
                    if not (np.isfinite(adx1[j]) and adx1[j] >= 18.0):
                        continue
                    if (is_b and clv1[j] < 0.25) or ((not is_b) and clv1[j] > -0.25):
                        continue

            sl = raw_sl
            if use_atr_sl and np.isfinite(a1) and a1 > 0:
                mult = 2.5 if "BRK" in trig else 2.0
                sl = min(raw_sl - 0.5 * a1, entry - mult * a1) if is_b else max(raw_sl + 0.5 * a1, entry + mult * a1)

            risk = (entry - sl) if side == "BUY" else (sl - entry)
            if risk > 0:
                used_keys.add((side_lid, trig))
                tp_mult = (2.5 if (exit_mode == "asym_trail" and "REJ" in trig) else rr)
                if exit_mode in ("chan_trail", "trail_2r") or (exit_mode == "asym_trail" and "BRK" in trig):
                    tp_mult = 25.0
                tp = float(entry + tp_mult * risk) if side == "BUY" else float(entry - tp_mult * risk)
                open_trade = {
                    "side": side,
                    "trigger": trig,
                    "level_id": lid,
                    "level": float(lvl_px),
                    "entry_ts": int(ts1[j]),
                    "entry": entry,
                    "sl": sl,
                    "tp": tp,
                    "risk": float(risk),
                    "peak_r": 0.0,
                    "peak_px": float(entry),
                    "exit_ts": None,
                    "exit_price": None,
                    "outcome": "OPEN",
                    "pnl_r": 0.0,
                }

    if open_trade is not None:
        open_trade["exit_ts"] = int(ts1[-1])
        trades.append(open_trade)

    closed = [t for t in trades if t["outcome"] in ("WIN", "LOSS", "BE")]
    wins = sum(1 for t in closed if t["outcome"] == "WIN")
    losses = sum(1 for t in closed if t["outcome"] == "LOSS")
    total_r = sum(t["pnl_r"] for t in closed)
    gross_win = sum(t["pnl_r"] for t in closed if t["pnl_r"] > 0)
    gross_loss = abs(sum(t["pnl_r"] for t in closed if t["pnl_r"] < 0))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (999.0 if gross_win > 0 else 0.0)

    # Chart series: Prev 4H High & Prev 4H Low plotted directly on active timeframe
    view_df = df4 if tf.upper() == "4H" else m1
    candles = [
        {"time": int(r.timestamp), "open": float(r.open), "high": float(r.high), "low": float(r.low), "close": float(r.close)}
        for r in view_df.itertuples(index=False)
    ]
    # On 4H chart, show the previous 4H bar's high/low shifted by 1 bar so each bar shows active reference H/L
    if tf.upper() == "4H":
        hi_ser = [
            {"time": int(df4["timestamp"].iloc[k]), "value": float(df4["prev_4h_high"].iloc[k - 1])}
            for k in range(1, len(df4)) if np.isfinite(df4["prev_4h_high"].iloc[k - 1])
        ]
        lo_ser = [
            {"time": int(df4["timestamp"].iloc[k]), "value": float(df4["prev_4h_low"].iloc[k - 1])}
            for k in range(1, len(df4)) if np.isfinite(df4["prev_4h_low"].iloc[k - 1])
        ]
    else:
        hi_ser = [
            {"time": int(r.timestamp), "value": float(r.prev_4h_high)}
            for r in m1.itertuples(index=False) if np.isfinite(r.prev_4h_high)
        ]
        lo_ser = [
            {"time": int(r.timestamp), "value": float(r.prev_4h_low)}
            for r in m1.itertuples(index=False) if np.isfinite(r.prev_4h_low)
        ]

    return {
        "symbol": symbol,
        "tf": tf.upper(),
        "entry_tf": etf,
        "bars_4h": len(df4),
        "bars_entry": len(df1),
        "candles": candles,
        "prev_4h_high": hi_ser,
        "prev_4h_low": lo_ser,
        "trades": trades,
        "stats": {
            "total_trades": len(closed),
            "open_trades": sum(1 for t in trades if t["outcome"] == "OPEN"),
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round((wins / len(closed)) * 100.0, 1) if closed else 0.0,
            "profit_factor": pf,
            "total_r": round(total_r, 2),
        },
    }


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Scenario 1 — MT5 4H/1H Parquet Inspector</title>
<script src="https://unpkg.com/lightweight-charts@4.2.1/dist/lightweight-charts.standalone.production.js"></script>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; background: #0d1117; color: #e6edf3; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  .bar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; padding: 10px 14px; background: #161b22; border-bottom: 1px solid #30363d; }
  .bar label { font-size: 12px; color: #8b949e; display: flex; align-items: center; gap: 5px; }
  select, input[type="number"] { background: #0d1117; color: #e6edf3; border: 1px solid #30363d; border-radius: 6px; padding: 5px 8px; font-size: 13px; }
  .tf-btn { background: #21262d; color: #c9d1d9; border: 1px solid #30363d; border-radius: 6px; padding: 5px 12px; cursor: pointer; font-weight: 600; font-size: 13px; }
  .tf-btn.active { background: #1f6feb; border-color: #388bfd; color: #fff; }
  .stats { display: flex; flex-wrap: wrap; gap: 16px; padding: 8px 14px; background: #0d1117; border-bottom: 1px solid #21262d; font-size: 12px; }
  .stat b { color: #58a6ff; }
  .stat.pos b { color: #3fb950; }
  .stat.neg b { color: #f85149; }
  #chart { width: 100%; height: 62vh; min-height: 440px; }
  .blotter { padding: 10px 14px; max-height: 28vh; overflow: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid #21262d; }
  th { color: #8b949e; position: sticky; top: 0; background: #0d1117; }
  tr.trade-row { cursor: pointer; }
  tr.trade-row:hover { background: #161b22; }
  .tag-sell { color: #f85149; font-weight: 700; }
  .tag-buy { color: #3fb950; font-weight: 700; }
  .win { color: #3fb950; font-weight: 600; }
  .loss { color: #f85149; font-weight: 600; }
</style>
</head>
<body>
  <div class="bar">
    <strong>4H H/L &rarr; 15M Mean-Reversion / Trend</strong>
    <label>Symbol <select id="sym"></select></label>
    <button class="tf-btn" id="btn4h" onclick="setTf('4H')">4H</button>
    <button class="tf-btn" id="btn1h" onclick="setTf('1H')">1H</button>
    <button class="tf-btn active" id="btn15m" onclick="setTf('15M')">15M</button>
    <label>4H Range
      <select id="rngMode">
        <option value="swing_hl" selected>4H Swing H/L (Pivot)</option>
        <option value="choch_bos">4H CHoCH+BOS (Major p=3)</option>
        <option value="choch">4H CHOCH (Structure Break)</option>
        <option value="mother_range">Unbroken 4H Range</option>
        <option value="prev_bar">Every Closed 4H Bar</option>
      </select>
    </label>
    <label>Exit
      <select id="exitMode" onchange="loadChart()">
        <option value="fixed" selected>Fixed RR</option>
        <option value="asym_trail">Asym Hybrid (REJ 2.5R + BRK Chan)</option>
        <option value="chan_trail">Chandelier 2.5 ATR Trail</option>
        <option value="trail_2r">Trail After 2.0R</option>
      </select>
    </label>
    <label>RR <input id="rr" type="number" value="2.0" step="0.25" min="0.5" style="width:60px" /></label>
    <label><input id="enHigh" type="checkbox" checked /> 4H High</label>
    <label><input id="enLow" type="checkbox" checked /> 4H Low</label>
    <label><input id="enRej" type="checkbox" checked /> Mean Rev (Inside)</label>
    <label><input id="enBrk" type="checkbox" checked /> Trend (Close Out)</label>
    <label><input id="oneShot" type="checkbox" checked /> 1x/Side/Range</label>
    <label><input id="useEma" type="checkbox" /> EMA233</label>
    <label><input id="useAtrSl" type="checkbox" /> SL&ge;2.5ATR</label>
    <label><input id="useQual" type="checkbox" /> Wick/CLV</label>
    <button class="tf-btn" onclick="applyQuant360()" style="border-color:#3fb950;color:#3fb950">Quant 360 Preset</button>
    <button class="tf-btn" onclick="loadChart()">Apply</button>
    <span style="font-size:11px;color:#8b949e;">Blue: Prev 4H High &middot; Orange: Prev 4H Low</span>
  </div>
  <div class="stats" id="stats">Loading mt5_parquet...</div>
  <div id="chart"></div>
  <div class="blotter">
    <table>
      <thead>
        <tr><th>#</th><th>Side</th><th>Trigger</th><th>Entry Time (UTC)</th><th>4H Level</th><th>Entry</th><th>SL</th><th>TP</th><th>Exit Time (UTC)</th><th>Outcome</th><th>R</th></tr>
      </thead>
      <tbody id="tbody"></tbody>
    </table>
  </div>

<script>
let currentTf = '15M';
let currentEntryTf = '15M';
let currentData = null;

const chartEl = document.getElementById('chart');
const chart = LightweightCharts.createChart(chartEl, {
  layout: { background: { color: '#0d1117' }, textColor: '#c9d1d9' },
  grid: { vertLines: { color: '#1b222c' }, horzLines: { color: '#1b222c' } },
  crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
  timeScale: { timeVisible: true, secondsVisible: false, borderColor: '#30363d' },
  rightPriceScale: { borderColor: '#30363d' },
});

const candleSeries = chart.addCandlestickSeries({
  upColor: '#00b894', downColor: '#ff5252', borderVisible: false,
  wickUpColor: '#00b894', wickDownColor: '#ff5252',
});
const prevHighSeries = chart.addLineSeries({ color: '#2962ff', lineWidth: 2, lineStyle: 0, title: 'Prev 4H High' });
const prevLowSeries  = chart.addLineSeries({ color: '#ff9800', lineWidth: 2, lineStyle: 0, title: 'Prev 4H Low' });

// Custom primitive for Green TP / Red SL rectangles on Lightweight Charts v4
class TradeBoxPrimitive {
  constructor() { this._trades = []; this._series = null; this._chart = null; }
  attached({ chart, series }) { this._chart = chart; this._series = series; }
  setTrades(trades) { this._trades = trades || []; }
  paneViews() {
    const self = this;
    return [{
      renderer() {
        return {
          draw(target) {
            if (!self._chart || !self._series || !self._trades.length) return;
            target.useMediaCoordinateSpace(scope => {
              const ctx = scope.context;
              const ts = self._chart.timeScale();
              for (const t of self._trades) {
                const x1 = ts.timeToCoordinate(t.entry_ts);
                const x2raw = ts.timeToCoordinate(t.exit_ts);
                if (x1 === null && x2raw === null) continue;
                const left = x1 !== null ? x1 : 0;
                const right = x2raw !== null ? Math.max(left + 6, x2raw) : scope.mediaSize.width;
                const yEnt = self._series.priceToCoordinate(t.entry);
                const ySl  = self._series.priceToCoordinate(t.sl);
                const yTp  = self._series.priceToCoordinate(t.tp);
                if (yEnt === null || ySl === null || yTp === null) continue;
                const w = Math.max(6, right - left);
                // Green TP box
                ctx.fillStyle = 'rgba(16, 185, 129, 0.22)';
                ctx.strokeStyle = 'rgba(16, 185, 129, 0.75)';
                ctx.lineWidth = 1;
                const tpTop = Math.min(yEnt, yTp), tpH = Math.max(2, Math.abs(yTp - yEnt));
                ctx.fillRect(left, tpTop, w, tpH);
                ctx.strokeRect(left, tpTop, w, tpH);
                // Red SL box
                ctx.fillStyle = 'rgba(239, 68, 68, 0.24)';
                ctx.strokeStyle = 'rgba(239, 68, 68, 0.8)';
                const slTop = Math.min(yEnt, ySl), slH = Math.max(2, Math.abs(ySl - yEnt));
                ctx.fillRect(left, slTop, w, slH);
                ctx.strokeRect(left, slTop, w, slH);
              }
            });
          }
        };
      }
    }];
  }
}

const boxPrim = new TradeBoxPrimitive();
candleSeries.attachPrimitive(boxPrim);

function setTf(tf) {
  currentTf = tf;
  if (tf === '15M' || tf === '1H') currentEntryTf = tf;
  document.getElementById('btn4h').classList.toggle('active', tf === '4H');
  document.getElementById('btn1h').classList.toggle('active', tf === '1H');
  document.getElementById('btn15m').classList.toggle('active', tf === '15M');
  loadChart();
}

function fmtTs(sec) {
  if (!sec) return '-';
  return new Date(sec * 1000).toISOString().slice(0, 16).replace('T', ' ');
}

function zoomTrade(entryTs, exitTs) {
  const pad = currentEntryTf === '15M' ? 900 * 40 : 3600 * 30;
  chart.timeScale().setVisibleRange({ from: entryTs - pad, to: (exitTs || entryTs) + pad });
}

async function init() {
  const res = await fetch('/api/symbols');
  const syms = await res.json();
  const sel = document.getElementById('sym');
  for (const s of syms) {
    const opt = document.createElement('option');
    opt.value = s; opt.textContent = s;
    sel.appendChild(opt);
  }
  sel.onchange = loadChart;
  await loadChart();
}

function applyQuant360() {
  document.getElementById('rngMode').value = 'choch_bos';
  document.getElementById('exitMode').value = 'asym_trail';
  document.getElementById('useEma').checked = true;
  document.getElementById('useAtrSl').checked = true;
  document.getElementById('useQual').checked = true;
  setTf('1H');
}

async function loadChart() {
  const sym = document.getElementById('sym').value;
  if (!sym) return;
  const qs = new URLSearchParams({
    symbol: sym, tf: currentTf, entry_tf: currentEntryTf,
    rngmode: document.getElementById('rngMode').value,
    exit: document.getElementById('exitMode').value,
    rr: document.getElementById('rr').value,
    high: document.getElementById('enHigh').checked ? '1' : '0',
    low: document.getElementById('enLow').checked ? '1' : '0',
    rej: document.getElementById('enRej').checked ? '1' : '0',
    brk: document.getElementById('enBrk').checked ? '1' : '0',
    oneshot: document.getElementById('oneShot').checked ? '1' : '0',
    ema: document.getElementById('useEma').checked ? '1' : '0',
    atrsl: document.getElementById('useAtrSl').checked ? '1' : '0',
    qual: document.getElementById('useQual').checked ? '1' : '0',
  });
  const res = await fetch('/api/chart?' + qs.toString());
  const data = await res.json();
  currentData = data;

  candleSeries.setData(data.candles);
  prevHighSeries.setData(document.getElementById('enHigh').checked ? data.prev_4h_high : []);
  prevLowSeries.setData(document.getElementById('enLow').checked ? data.prev_4h_low : []);

  const markers = [];
  for (const t of data.trades) {
    const snapTs = currentTf === '4H' ? (t.entry_ts - (t.entry_ts % 14400)) : t.entry_ts;
    markers.push({
      time: snapTs,
      position: t.side === 'SELL' ? 'aboveBar' : 'belowBar',
      color: t.side === 'SELL' ? '#f85149' : '#3fb950',
      shape: t.side === 'SELL' ? 'arrowDown' : 'arrowUp',
      text: `${t.trigger} (${t.outcome})`,
    });
  }
  markers.sort((a, b) => a.time - b.time);
  candleSeries.setMarkers(markers);
  boxPrim.setTrades(currentTf !== '4H' ? data.trades : []);

  const st = data.stats;
  const pnlCls = st.total_r >= 0 ? 'pos' : 'neg';
  document.getElementById('stats').innerHTML = `
    <span class="stat">Symbol: <b>${data.symbol} (${data.tf} | Entry:${data.entry_tf})</b></span>
    <span class="stat">4H Bars: <b>${data.bars_4h}</b> | ${data.entry_tf} Bars: <b>${data.bars_entry}</b></span>
    <span class="stat">Closed Trades: <b>${st.total_trades}</b> (W:${st.wins} / L:${st.losses})</span>
    <span class="stat">Win Rate: <b>${st.win_rate_pct}%</b></span>
    <span class="stat">Profit Factor: <b>${st.profit_factor}</b></span>
    <span class="stat ${pnlCls}">Net R: <b>${st.total_r >= 0 ? '+' : ''}${st.total_r}R</b></span>
  `;

  const tbody = document.getElementById('tbody');
  tbody.innerHTML = data.trades.map((t, idx) => `
    <tr class="trade-row" onclick="zoomTrade(${t.entry_ts}, ${t.exit_ts})">
      <td>${idx + 1}</td>
      <td class="${t.side === 'SELL' ? 'tag-sell' : 'tag-buy'}">${t.side}</td>
      <td>${t.trigger}</td>
      <td>${fmtTs(t.entry_ts)}</td>
      <td>${t.level.toFixed(4)}</td>
      <td>${t.entry.toFixed(4)}</td>
      <td>${t.sl.toFixed(4)}</td>
      <td>${t.tp.toFixed(4)}</td>
      <td>${fmtTs(t.exit_ts)}</td>
      <td class="${t.outcome === 'WIN' ? 'win' : 'loss'}">${t.outcome}</td>
      <td class="${t.pnl_r >= 0 ? 'win' : 'loss'}">${t.pnl_r >= 0 ? '+' : ''}${t.pnl_r}R</td>
    </tr>
  `).join('');

  chart.timeScale().fitContent();
}

window.addEventListener('resize', () => chart.applyOptions({ width: chartEl.clientWidth }));
init();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/":
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/symbols":
            body = json.dumps(list_available_symbols()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/chart":
            qs = parse_qs(parsed.query)
            syms = list_available_symbols()
            sym = qs.get("symbol", [syms[0] if syms else ""])[0]
            tf = qs.get("tf", ["15M"])[0]
            entry_tf = qs.get("entry_tf", ["15M"])[0]
            rng_mode = qs.get("rngmode", ["swing_hl"])[0]
            rr = float(qs.get("rr", ["2.0"])[0])
            en_high = qs.get("high", ["1"])[0] == "1"
            en_low = qs.get("low", ["1"])[0] == "1"
            en_rej = qs.get("rej", ["1"])[0] == "1"
            en_brk = qs.get("brk", ["1"])[0] == "1"
            one_shot = qs.get("oneshot", ["1"])[0] == "1"
            exit_mode = qs.get("exit", ["fixed"])[0]
            use_ema = qs.get("ema", ["0"])[0] == "1"
            use_atrsl = qs.get("atrsl", ["0"])[0] == "1"
            use_qual = qs.get("qual", ["0"])[0] == "1"
            try:
                payload = run_scenario1(sym, tf=tf, entry_tf=entry_tf, range_mode=rng_mode, rr=rr, one_shot=one_shot, enable_rej=en_rej, enable_brk=en_brk, enable_high=en_high, enable_low=en_low, exit_mode=exit_mode, use_ema233=use_ema, use_atr_sl=use_atrsl, use_qual=use_qual)
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:
                body = json.dumps({"error": str(exc)}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            return

        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=3055)
    args = parser.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"[Scenario1Chart] Listening on http://127.0.0.1:{args.port} (mt5_parquet={MT5_PARQUET_DIR})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
