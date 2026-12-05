#!/usr/bin/env python3
"""
Build the 1H feature panel for the VWAP-2SD + liquidation + reclaim setup.

From 1m klines (BTC/ETH, 2024+), build 1H bars and compute:
  - 1H EMA89 / EMA233 (trend gate)
  - rolling 24h VWAP + rolling 24h sigma(close) -> +/-2SD bands
  - hit_lo / hit_hi: did any 1m bar in the 1H bar touch VWAP-2SD / VWAP+2SD
  - 1H liquidation notional (aggregated 1m cascade detector) + rolling z-score
  - 1H ATR

Cascade detector (validated): 1m bar with vol_z>2 & |ret|>0.003;
  up-move -> short-liq (taker buy), down-move -> long-liq (taker sell).

Cached to /tmp/klines_1h_feat/{SYM}_1h_feat.parquet
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Dict

import numpy as np
import pandas as pd

KLINES = Path("/tmp/klines_1m")
CACHE = Path("/tmp/klines_1h_feat")
CACHE.mkdir(parents=True, exist_ok=True)
SYMS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "LINKUSDT", "AVAXUSDT"]

VOL_Z_WIN = 1440          # 1 day of 1m bars (cascade detector)
RET_THR = 0.003
V_Z_THR = 2.0
VWAP_WIN = 1440           # 24h rolling VWAP
SIG_WIN = 1440            # 24h rolling sigma
LIQ_Z_WIN = 100           # ~4 days of 1H bars for liquidation z-score
ATRB = 14


def load_1m(sym: str) -> pd.DataFrame:
    frames = []
    for f in sorted((KLINES / sym / "1m").glob("*/*/*.csv")):
        if int(f.parent.parent.name) < 2020:
            continue
        frames.append(pd.read_csv(f))
    df = pd.concat(frames, ignore_index=True).sort_values("timestamp").reset_index(drop=True)
    return df


def build_panel(sym: str) -> pd.DataFrame:
    cache = CACHE / f"{sym}_1h_feat.parquet"
    if cache.exists():
        return pd.read_parquet(cache)
    df = load_1m(sym)
    o = df["open"].astype(float); h = df["high"].astype(float)
    l = df["low"].astype(float); c = df["close"].astype(float)
    qv = df["quote_volume"].astype(float)
    tbq = df["taker_buy_quote_volume"].astype(float)
    tsq = qv - tbq
    ret = c.pct_change()
    tp = (h + l + c) / 3.0

    # ---- cascade detector (1m) ----
    vol_z = (qv - qv.rolling(VOL_Z_WIN, min_periods=60).mean()) / (
        qv.rolling(VOL_Z_WIN, min_periods=60).std() + 1e-9)
    flag_up = (vol_z > V_Z_THR) & (ret > RET_THR)     # short-liq
    flag_dn = (vol_z > V_Z_THR) & (ret < -RET_THR)    # long-liq
    liq_long_1m = tsq * flag_dn
    liq_short_1m = tbq * flag_up

    # ---- rolling VWAP + sigma (1m) ----
    vwap = (tp * qv).rolling(VWAP_WIN, min_periods=60).sum() / (
        qv.rolling(VWAP_WIN, min_periods=60).sum() + 1e-9)
    sigma = c.rolling(SIG_WIN, min_periods=60).std()
    band_lo = vwap - 2 * sigma
    band_hi = vwap + 2 * sigma
    hit_lo_1m = (l <= band_lo)
    hit_hi_1m = (h >= band_hi)

    # ---- resample to 1H ----
    idx = pd.to_datetime(df["datetime_utc"], utc=True).dt.floor("1h")
    g = pd.DataFrame({"idx": idx, "o": o, "h": h, "l": l, "c": c, "qv": qv,
                      "liq_long": liq_long_1m, "liq_short": liq_short_1m,
                      "hit_lo": hit_lo_1m.astype(int), "hit_hi": hit_hi_1m.astype(int),
                      "band_lo": band_lo, "band_hi": band_hi, "vwap": vwap, "sigma": sigma})
    g = g.set_index("idx")
    ohlc = g.resample("1h").agg({
        "o": "first", "h": "max", "l": "min", "c": "last", "qv": "sum",
        "liq_long": "sum", "liq_short": "sum",
        "hit_lo": "max", "hit_hi": "max",
        "band_lo": "last", "band_hi": "last", "vwap": "last", "sigma": "last"}).dropna()

    ohlc = ohlc.reset_index()
    ohlc["ema89"] = ohlc["c"].ewm(span=89, adjust=False).mean()
    ohlc["ema233"] = ohlc["c"].ewm(span=233, adjust=False).mean()
    ohlc["liq_total"] = ohlc["liq_long"] + ohlc["liq_short"]
    ohlc["liq_z"] = (ohlc["liq_total"] - ohlc["liq_total"].rolling(LIQ_Z_WIN, min_periods=30).mean()) / (
        ohlc["liq_total"].rolling(LIQ_Z_WIN, min_periods=30).std() + 1e-9)
    # 1H ATR
    tr = pd.concat([ohlc["h"] - ohlc["l"],
                    (ohlc["h"] - ohlc["c"].shift(1)).abs(),
                    (ohlc["l"] - ohlc["c"].shift(1)).abs()], axis=1).max(axis=1)
    ohlc["atr"] = tr.rolling(ATRB, min_periods=ATRB // 2).mean()

    # ---- volatility regime features (percentile of current vol within trailing window) ----
    # ATR percentile: session (6h), day (24h), week (168h), rolling 30d (720h)
    ohlc["atr_pct_6h"] = ohlc["atr"].rolling(6, min_periods=6).rank(pct=True)
    ohlc["atr_pct_d"] = ohlc["atr"].rolling(24, min_periods=24).rank(pct=True)
    ohlc["atr_pct_w"] = ohlc["atr"].rolling(168, min_periods=48).rank(pct=True)
    ohlc["atr_pct_30d"] = ohlc["atr"].rolling(720, min_periods=120).rank(pct=True)
    # realized vol (1H return std over 24h) + its weekly percentile
    ret_h = ohlc["c"].pct_change()
    ohlc["rv_d"] = ret_h.rolling(24, min_periods=24).std()
    ohlc["rv_pct_w"] = ohlc["rv_d"].rolling(168, min_periods=48).rank(pct=True)

    ohlc["sym"] = sym
    ohlc.to_parquet(cache)
    return ohlc


def main():
    t0 = time.time()
    for sym in SYMS:
        df = build_panel(sym)
        print(f"[{sym}] 1h bars={len(df)} ({df['idx'].min()} -> {df['idx'].max()}) | "
              f"hit_lo={df['hit_lo'].sum()} hit_hi={df['hit_hi'].sum()} | "
              f"liq_z>2 bars={(df['liq_z']>2).sum()}")
    print(f"[done] ({time.time()-t0:.1f}s)")


if __name__ == "__main__":
    main()
