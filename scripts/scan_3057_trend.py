#!/usr/bin/env python3
"""Scan the :3057 local 4h parquet cache for HTF (4H) trend alignment vs EMA89/EMA233.

Data provenance: local historical_data/binance_footprint/cache/*_4h.parquet.
These bars are STAMPED with their own ts. Live feeds (Binance fapi, Coinglass) are
BLOCKED in this sandbox by the E2B SNI-proxy, so this is CACHED/HISTORICAL data only.
1H is unavailable (no 1m cache; live REST blocked). Liquidation heatmap shelves
(3d/7d/30d) come from live Coinglass and are NOT available here.
"""
import duckdb
import json
from pathlib import Path

CACHE = Path("historical_data/binance_footprint/cache")
NOW = 1796324400  # approx 2026-12-03T19:00Z (sandbox local time epoch)

con = duckdb.connect()
rows = []
for p in sorted(CACHE.glob("*_4h.parquet")):
    sym = p.stem.replace("_4h", "")
    df = con.execute(
        f"SELECT ts, c, ema89, ema233, atr, clv, cvd_z24, vpin12, fund_bp, "
        f"cg_abs_b, cg_div_b, cg_exh_b, cg_trap_b, cg_sdiv_b, "
        f"cg_abs_s, cg_div_s, cg_exh_s, cg_trap_s, cg_sdiv_s "
        f"FROM '{p}' ORDER BY ts DESC LIMIT 1"
    ).fetchdf()
    if df.empty:
        continue
    r = df.iloc[0]
    close = float(r["c"])
    ema89 = float(r["ema89"])
    ema233 = float(r["ema233"])
    atr = float(r["atr"]) if r["atr"] is not None else 0.0
    ts = int(r["ts"])
    age_h = (NOW - ts) / 3600.0

    # 4H trend alignment: price vs EMA89/EMA233
    if close > ema89 > ema233:
        trend = "UP"
    elif close < ema89 < ema233:
        trend = "DOWN"
    else:
        trend = "RANGE"

    # EMA rejection zone distance in ATR units
    dist_ema89_atr = abs(close - ema89) / atr if atr > 0 else 0.0

    # Coinglass signal flags on the last bar (cached)
    flags = []
    for k in ["cg_abs_b","cg_div_b","cg_exh_b","cg_trap_b","cg_sdiv_b",
              "cg_abs_s","cg_div_s","cg_exh_s","cg_trap_s","cg_sdiv_s"]:
        if bool(r[k]):
            flags.append(k.replace("cg_","").replace("_b","/B").replace("_s","/S").upper())

    rows.append({
        "sym": sym, "close": round(close, 4), "ema89": round(ema89, 4),
        "ema233": round(ema233, 4), "atr4h": round(atr, 4),
        "clv": round(float(r["clv"]), 4) if r["clv"] is not None else None,
        "cvd_z24": round(float(r["cvd_z24"]), 3) if r["cvd_z24"] is not None else None,
        "vpin12": round(float(r["vpin12"]), 3) if r["vpin12"] is not None else None,
        "fund_bp": round(float(r["fund_bp"]), 3) if r["fund_bp"] is not None else None,
        "trend4h": trend, "dist_ema89_atr": round(dist_ema89_atr, 2),
        "ts": ts, "age_h": round(age_h, 1), "cg_flags": ",".join(flags) if flags else "-",
    })

# sort: aligned trends first, then by freshness
aligned = [r for r in rows if r["trend4h"] in ("UP","DOWN")]
aligned.sort(key=lambda r: (r["trend4h"], -r["dist_ema89_atr"]))

print(f"CACHED SYMBOLS: {len(rows)} | ALIGNED (4H trend): {len(aligned)}")
print(f"DATA FRESHNESS: newest bar age (h) = {min(r['age_h'] for r in rows):.1f}, "
      f"oldest = {max(r['age_h'] for r in rows):.1f}")
print()
hdr = f"{'SYM':<10}{'TREND':<6}{'CLOSE':>12}{'EMA89':>12}{'EMA233':>12}{'ATR4H':>10}{'dEMA89(ATR)':>12}{'CLV':>8}{'age_h':>7}  FLAGS"
print(hdr)
print("-"*len(hdr))
for r in aligned:
    print(f"{r['sym']:<10}{r['trend4h']:<6}{r['close']:>12.4f}{r['ema89']:>12.4f}{r['ema233']:>12.4f}"
          f"{r['atr4h']:>10.2f}{r['dist_ema89_atr']:>12.2f}{str(r['clv']):>8}{r['age_h']:>7.1f}  {r['cg_flags']}")

print()
print("=== ALL CACHED (incl RANGE) ===")
for r in rows:
    print(f"{r['sym']:<10}{r['trend4h']:<6}{r['close']:>12.4f}{r['age_h']:>7.1f}h")

# save machine-readable
out = Path("scripts/scan_3057_trend_results.json")
out.write_text(json.dumps({"rows": rows, "aligned": aligned, "now_epoch": NOW}, indent=2))
print(f"\nSaved: {out}")
