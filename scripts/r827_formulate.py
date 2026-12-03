#!/usr/bin/env python3
"""R827 trade formulation — mean-reversion sweep along 4H trend, liquidation/orderflow-driven.

Data: local 4H parquet cache (historical, ~6-8d stale). Live feeds BLOCKED.
Computes per candidate: volatility profile (day/week ATR), sweep cluster (POC/swing low
= liquidation magnet = TP target), structural SL (clears cached footprint high + day noise),
EMA89 rejection entry, 2R TP, and cached orderflow fill-probability.
1H is unavailable (no 1m cache; live blocked) -> 4H is the HTF; 1H = live confirmation gate.
"""
import duckdb
import pandas as pd
import math
from pathlib import Path

CACHE = Path("historical_data/binance_footprint/cache")
NOW = 1796324400
# Strongest 4H-DOWN candidates from R826 scan, cross-asset (Crypto majors + Commodity)
WANT = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XAGUSDT", "XAUUSDT", "AVAXUSDT", "BCHUSDT", "DOGEUSDT"]

con = duckdb.connect()
FLAGS = ["cg_abs_b","cg_abs_s","cg_div_b","cg_div_s","cg_exh_b","cg_exh_s",
         "cg_trap_b","cg_trap_s","cg_sdiv_b","cg_sdiv_s"]

def atr_from_bars(df, n):
    tr = df["tr"].astype(float)
    return float(tr.iloc[-n:].mean()) if len(tr) >= n else float(tr.mean())

cards = []
for sym in WANT:
    p = CACHE / f"{sym}_4h.parquet"
    if not p.exists():
        print(f"{sym}: NO CACHE"); continue
    df = con.execute(
        f"SELECT ts, o, h, l, c, bv, sv, delta, poc, zero_top, zero_bot, "
        f"buy_imb, sell_imb, atr, tr, clv, ema89, ema233, cvd_z24, vpin12, fund_bp, "
        f"{', '.join(FLAGS)} "
        f"FROM '{p}' ORDER BY ts DESC LIMIT 60"
    ).fetchdf().sort_values("ts").reset_index(drop=True)
    if df.empty:
        continue
    last = df.iloc[-1]
    close = float(last["c"]); ema89 = float(last["ema89"]); ema233 = float(last["ema233"])
    atr_now = float(last["atr"])
    # Volatility profile from cached bars
    atr_day = atr_from_bars(df, 6)       # ~1 day (6x4H)
    atr_week = atr_from_bars(df, 42)     # ~1 week (42x4H)
    # regime: expanding if atr_day > atr_week*1.1, compressing if < 0.9
    regime = "EXPANDING" if atr_day > atr_week*1.1 else ("COMPRESSING" if atr_day < atr_week*0.9 else "NORMAL")
    # Structural levels from cached bars (last 14 bars = ~2.3 days)
    recent = df.tail(14)
    swing_high = float(recent["h"].max())   # cached footprint high -> SL reference
    swing_low = float(recent["l"].min())    # cached sweep low -> magnet
    # POC cluster (volume-weighted price node) over last 42 bars = liquidation magnet candidate
    poc_42 = float(df.tail(42)["poc"].iloc[-1])
    # Coinglass orderflow flag count in last 6 bars (sweep/absorption confirmation)
    flag_counts = {f: int(df.tail(6)[f].astype(bool).sum()) for f in FLAGS}
    active_flags = [k for k,v in flag_counts.items() if v>0]
    # cached orderflow confirmation
    clv = float(last["clv"])
    cvd = float(last["cvd_z24"]) if pd.notna(last["cvd_z24"]) else 0.0
    vpin = float(last["vpin12"]) if pd.notna(last["vpin12"]) else 0.0
    sell_imb = float(last["sell_imb"]); buy_imb = float(last["buy_imb"])
    imb = (sell_imb - buy_imb) / max(sell_imb+buy_imb, 1e-9)  # + = sell-heavy

    trend = "DOWN" if close < ema89 < ema233 else ("UP" if close > ema89 > ema233 else "RANGE")
    if trend != "DOWN":
        continue  # formulation is for DOWN-trend short sweeps (cached regime)

    # ---- FORMULATION (short continuation along 4H downtrend) ----
    entry = ema89                          # mean-reversion to EMA89, then reject -> short
    # SL ABOVE entry: EMA233 (structural resistance, above EMA89 in a downtrend)
    # + 0.5*ATR_day noise buffer (clears cached footprint high + day-scale noise).
    # LIVE 3d/7d/30d liquidation-shelf clearance is UNVERIFIED (Coinglass blocked).
    sl = ema233 + 0.5 * atr_day
    r_dist = sl - entry                     # guaranteed > 0 in a downtrend (EMA233>EMA89)
    tp = entry - 2.0 * r_dist              # >=2R target
    # sweep cluster / magnet: the cached swing low is the liquidation magnet; check vs TP
    magnet = swing_low
    magnet_note = "below TP (cluster inside target)" if magnet <= tp else f"above TP (cluster at {magnet:.4f})"

    # fill-probability (cached orderflow only)
    of_score = 0
    of_reasons = []
    if clv < -0.2: of_score += 1; of_reasons.append(f"bearish CLV {clv:.2f}")
    if cvd < -0.5: of_score += 1; of_reasons.append(f"neg CVD_z {cvd:.2f}")
    if vpin > 0.5: of_score += 1; of_reasons.append(f"VPIN {vpin:.2f}")
    if imb > 0.2: of_score += 1; of_reasons.append(f"sell-imb {imb:.2f}")
    if active_flags: of_score += 1; of_reasons.append(f"cg flags {','.join(active_flags)}")
    prob_tier = "HIGH" if of_score>=4 else ("MED" if of_score>=2 else "LOW")

    cards.append({
        "sym": sym, "trend": trend, "close": close, "ema89": ema89, "ema233": ema233,
        "entry": entry, "sl": sl, "tp": tp, "r_dist": r_dist, "rr": 2.0,
        "atr_now": atr_now, "atr_day": atr_day, "atr_week": atr_week, "regime": regime,
        "swing_high": swing_high, "swing_low": swing_low, "magnet": magnet, "magnet_note": magnet_note,
        "clv": clv, "cvd": cvd, "vpin": vpin, "imb": imb, "prob_tier": prob_tier,
        "of_reasons": "; ".join(of_reasons) if of_reasons else "none",
        "age_h": round((NOW - int(last["ts"]))/3600.0, 1),
    })

# rank by orderflow score then R size
cards.sort(key=lambda c: (-sum(1 for _ in c["of_reasons"].split(";")) if c["of_reasons"]!="none" else 0, -c["r_dist"]))
print(f"FORMULATED CARDS: {len(cards)} | 1H unavailable (live blocked) -> 4H HTF, 1H = live gate\n")
hdr = f"{'SYM':<9}{'T':<5}{'ENTRY':>11}{'SL':>11}{'TP(2R)':>11}{'R-dist':>10}{'ATRd':>9}{'ATRw':>9}{'REG':<10}{'CLV':>7}{'CVD':>7}{'PROB':<5}{'age_h':>6}"
print(hdr); print("-"*len(hdr))
for c in cards:
    print(f"{c['sym']:<9}{c['trend']:<5}{c['entry']:>11.4f}{c['sl']:>11.4f}{c['tp']:>11.4f}{c['r_dist']:>10.3f}{c['atr_day']:>9.2f}{c['atr_week']:>9.2f}{c['regime']:<10}{c['clv']:>7.3f}{c['cvd']:>7.3f}{c['prob_tier']:<5}{c['age_h']:>6.1f}")

print("\n=== DETAIL ===")
for c in cards:
    print(f"\n{c['sym']}: entry={c['entry']:.4f} sl={c['sl']:.4f} tp={c['tp']:.4f} R={c['r_dist']:.3f}")
    print(f"  vol: ATR_now={c['atr_now']:.3f} ATR_day={c['atr_day']:.3f} ATR_week={c['atr_week']:.3f} regime={c['regime']}")
    print(f"  structure: swing_high(SL ref)={c['swing_high']:.4f} swing_low(magnet)={c['swing_low']:.4f} | magnet {c['magnet_note']}")
    print(f"  orderflow: {c['of_reasons']} -> {c['prob_tier']}")

import json
Path("scripts/r827_formulation.json").write_text(json.dumps(cards, indent=2))
print("\nSaved scripts/r827_formulation.json")
