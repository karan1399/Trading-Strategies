#!/usr/bin/env python3
"""Compute indicative trade-card parameters for top 4H-DOWN-aligned candidates.

PROVENANCE: cached 4h parquet (historical, ~6-8 days stale). Live feeds BLOCKED.
SL here is EMA233+0.5*ATR(4H) — it does NOT clear the live liquidation shelf
(3d/7d/30d) which is unavailable (Coinglass blocked). These are PROPOSALS for
Antigravity to re-stamp and re-verify live, NOT executable cards.
"""
import duckdb
from pathlib import Path

CACHE = Path("historical_data/binance_footprint/cache")
NOW = 1796324400
WANT = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XAGUSDT", "XAUUSDT", "AVAXUSDT"]

con = duckdb.connect()
cards = []
for sym in WANT:
    p = CACHE / f"{sym}_4h.parquet"
    if not p.exists():
        print(f"{sym}: NO CACHE"); continue
    df = con.execute(
        f"SELECT ts, c, ema89, ema233, atr, clv, cvd_z24, vpin12, fund_bp "
        f"FROM '{p}' ORDER BY ts DESC LIMIT 1"
    ).fetchdf()
    r = df.iloc[0]
    close, ema89, ema233 = float(r["c"]), float(r["ema89"]), float(r["ema233"])
    atr = float(r["atr"])
    entry = ema89                       # rally-to-EMA89 rejection zone (short continuation)
    sl = ema233 + 0.5 * atr            # structural SL above EMA233 (NOT shelf-cleared)
    r_dist = sl - entry
    tp = entry - 2.0 * r_dist          # >= 2.0R target
    age_h = (NOW - int(r["ts"])) / 3600.0
    trend = "DOWN" if close < ema89 < ema233 else "RANGE/OTHER"
    cards.append({
        "sym": sym, "close": close, "ema89": ema89, "ema233": ema233, "atr4h": atr,
        "entry": entry, "sl": sl, "tp": tp, "r_dist": r_dist, "rr": 2.0,
        "clv": float(r["clv"]), "cvd_z24": float(r["cvd_z24"]),
        "vpin12": float(r["vpin12"]), "fund_bp": float(r["fund_bp"]),
        "trend": trend, "age_h": round(age_h, 1),
    })

print(f"{'SYM':<9}{'TREND':<7}{'CLOSE':>11}{'ENTRY(EMA89)':>13}{'SL(EMA233+.5ATR)':>18}{'TP(2R)':>12}{'R-dist':>10}{'ATR4H':>9}{'CLV':>7}{'age_h':>7}")
print("-"*101)
for c in cards:
    print(f"{c['sym']:<9}{c['trend']:<7}{c['close']:>11.4f}{c['entry']:>13.4f}{c['sl']:>18.4f}{c['tp']:>12.4f}{c['r_dist']:>10.3f}{c['atr4h']:>9.3f}{c['clv']:>7.3f}{c['age_h']:>7.1f}")
