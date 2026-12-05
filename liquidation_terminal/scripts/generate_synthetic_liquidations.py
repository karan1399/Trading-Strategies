#!/usr/bin/env python3
"""
Generate the FULL multi-year synthetic liquidation series from 1m orderflow.

Uses the validated cascade detector (rebuild_liquidations_from_orderflow.py):
a liquidation cascade = extreme GROSS volume (vol_z > 2) + extreme price move
(|ret| > 0.003), direction = sign of the move.
  - up-move bar  -> short liquidation, notional = taker BUY (tbq)
  - down-move bar -> long  liquidation, notional = taker SELL (tsq)
Aggregated to 4h bars (aligned with the 4h footprint HTF data) and daily.

Output (parquet, small):
  historical_data/liquidations/synthetic/{BTCUSDT,ETHUSDT}_4h_liq.parquet
  historical_data/liquidations/synthetic/{BTCUSDT,ETHUSDT}_daily_liq.parquet
Columns: ts (4h/day open UTC), long_liq_usd, short_liq_usd, total_liq_usd, n_flag
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Dict

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
KLINES = Path("/tmp/klines_1m")
OUT = ROOT / "historical_data" / "liquidations" / "synthetic"
OUT.mkdir(parents=True, exist_ok=True)

SYMS = ["BTCUSDT", "ETHUSDT"]
VOL_Z_WIN = 1440          # 1 day of 1m bars
RET_THR = 0.003
V_Z_THR = 2.0
FOUR_H = 4 * 3600 * 1000  # ms


def load_1m_full(sym: str) -> pd.DataFrame:
    frames = []
    for f in sorted((KLINES / sym / "1m").glob("*/*/*.csv")):
        if int(f.parent.parent.name) < 2024:
            continue
        frames.append(pd.read_csv(f))
    df = pd.concat(frames, ignore_index=True).sort_values("timestamp").reset_index(drop=True)
    return df


def detect_and_aggregate(sym: str) -> pd.DataFrame:
    df = load_1m_full(sym)
    qv = df["quote_volume"].astype(float)
    tbq = df["taker_buy_quote_volume"].astype(float)
    tsq = qv - tbq
    ret = df["close"].astype(float).pct_change()
    vol_z = (qv - qv.rolling(VOL_Z_WIN, min_periods=60).mean()) / (
        qv.rolling(VOL_Z_WIN, min_periods=60).std() + 1e-9)
    flag_up = (vol_z > V_Z_THR) & (ret > RET_THR)     # short-liq
    flag_dn = (vol_z > V_Z_THR) & (ret < -RET_THR)    # long-liq
    long_liq = tsq * flag_dn
    short_liq = tbq * flag_up
    long_cnt = flag_dn.astype(int)
    short_cnt = flag_up.astype(int)
    bin4 = (df["timestamp"].astype(int) // FOUR_H * FOUR_H)
    g = pd.DataFrame({
        "ts": bin4, "long_liq_usd": long_liq.values, "short_liq_usd": short_liq.values,
        "n_flag": (long_cnt + short_cnt).values,
    })
    daily = g.groupby("ts").agg(
        long_liq_usd=("long_liq_usd", "sum"), short_liq_usd=("short_liq_usd", "sum"),
        n_flag=("n_flag", "sum")).reset_index()
    daily["total_liq_usd"] = daily["long_liq_usd"] + daily["short_liq_usd"]
    daily["date"] = pd.to_datetime(daily["ts"], unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    return daily


def main() -> None:
    t0 = time.time()
    for sym in SYMS:
        d4 = detect_and_aggregate(sym)
        d4["total_liq_usd"] = d4["long_liq_usd"] + d4["short_liq_usd"]
        d4 = d4.sort_values("ts").reset_index(drop=True)
        # 4h series
        four_h = d4.copy()
        four_h["dt"] = pd.to_datetime(four_h["ts"], unit="ms", utc=True)
        four_h.to_parquet(OUT / f"{sym}_4h_liq.parquet", index=False)
        # daily series (resample 4h -> day)
        daily = d4.copy()
        daily["dt"] = pd.to_datetime(daily["ts"], unit="ms", utc=True)
        daily = daily.set_index("dt").resample("1D").agg(
            long_liq_usd=("long_liq_usd", "sum"), short_liq_usd=("short_liq_usd", "sum"),
            total_liq_usd=("total_liq_usd", "sum"), n_flag=("n_flag", "sum")).reset_index()
        daily["date"] = daily["dt"].dt.strftime("%Y-%m-%d")
        daily.to_parquet(OUT / f"{sym}_daily_liq.parquet", index=False)
        print(f"[{sym}] 4h bars={len(four_h)} "
              f"({four_h['dt'].min()} -> {four_h['dt'].max()}) | "
              f"daily={len(daily)} | total long-liq=${four_h['long_liq_usd'].sum():,.0f} "
              f"short-liq=${four_h['short_liq_usd'].sum():,.0f}")
    print(f"[done] wrote synthetic liquidations to {OUT} ({time.time()-t0:.1f}s)")


if __name__ == "__main__":
    main()
