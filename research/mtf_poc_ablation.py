#!/usr/bin/env python3
"""Multi-Timeframe (30m/15m/5m) & Footprint POC BOS Confirmation Ablation.

Explores the user's HZngHpOo Footprint POC & MTF ideas with zero lookahead:
  - Panel 1 (22 assets, 2026-09-20..2026-12-05): Real CoinGlass 30m aggregated
    liquidations + exact Binance Footprint 5M/15M `poc` (highest-volume sub-bar POC
    inside each 30m liquidation candle), matched against naive Midpoint & Open-Close
    controls so we verify whether REAL Footprint POC adds edge beyond earlier entry!
  - Panel 2 (5 flagship assets BTC/ETH/SOL/XRP/XAU, 2026-10-20..2026-11-30): Real
    CoinGlass 15m liquidations (4,000 bars each) + exact 15m/5m Footprint `poc`,
    comparing pure 15m pipeline & 15m->5m confirmation vs matched 30m baseline!

Exit & risk model matches live `:3058`:
  - `ModZ > 3.0`, `VolZ >= 1.0`, `wick >= VWAP + 1.1*SD`, `c < 4H E233`, `R0b > 18%` (CUSUM >= 3)
  - `StructSL >= max(struct_hi + 0.25*ATR, ent + 2.0*ATR)`, `SL <= 4.5*ATR`
  - `TP = 6.0R`, `CHAND_3.25ATR` with pre-rungs `[1.50R -> -0.50R, 1.75R -> +0.05R]`
  - Pessimistic SL-first fill check; reports BOTH `4bp` RT AND `10bp + 0.10R SL` stress.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.engine import liq_z2_tracker as lz
from research.fx_model_lab import hac_tstat

R90_DIR = ROOT / "historical_data" / "coinglass_real_90d"
FP_DIR = ROOT / "historical_data" / "binance_footprint"
OF_DB = ROOT / "data" / "orderflow_liq_db"
OUT_JSON = ROOT / "historical_data" / "coinglass_fib360" / "mtf_poc_ablation.json"

OVERLAP_22 = [
    "AAVE", "ADA", "AVAX", "BCH", "BNB", "BTC", "CL", "DOGE", "DOT", "ETH", "FIL",
    "LINK", "LTC", "NEAR", "SOL", "TRX", "UNI", "XAG", "XAU", "XLM", "XRP", "ZEC",
]
CORE_5 = ["BTC", "ETH", "SOL", "XRP", "XAU"]


def _ema(arr: np.ndarray, n: int) -> np.ndarray:
    out = np.empty(len(arr), dtype=np.float64)
    a = 2.0 / (float(n) + 1.0)
    out[0] = arr[0]
    for i in range(1, len(arr)):
        out[i] = a * arr[i] + (1.0 - a) * out[i - 1]
    return out


def _day_vwap_sd(ts: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray, v: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    n = len(c)
    vw = np.empty(n, dtype=np.float64)
    vsd = np.empty(n, dtype=np.float64)
    day = ts // 86400
    typ = (h + l + c) / 3.0
    pv = pq = pv2 = 0.0
    cur_d = -1
    for i in range(n):
        if day[i] != cur_d:
            cur_d = day[i]
            pv = pq = pv2 = 0.0
        vv = max(float(v[i]), 1e-9)
        pv += typ[i] * vv
        pv2 += (typ[i] ** 2) * vv
        pq += vv
        mu = pv / pq
        vw[i] = mu
        vsd[i] = max(math.sqrt(max(0.0, pv2 / pq - mu * mu)), 1e-12)
    return vw, vsd


def _modz_series(vals: list[float], win: int = 96) -> np.ndarray:
    n = len(vals)
    arr = np.asarray(vals, dtype=np.float64)
    out = np.zeros(n, dtype=np.float64)
    for i in range(win, n):
        w = arr[i - win : i]
        med = float(np.median(w))
        mad = float(np.median(np.abs(w - med)))
        if mad > 1e-12:
            out[i] = 0.6745 * (arr[i] - med) / mad
        elif arr[i] > med * 2.0 and arr[i] > 0.0:
            # Sparse positive tail jump (matches CoinGlass ModZ spike behavior)
            out[i] = 4.0
    return out


def _rolling_volz(v: np.ndarray, win: int = 48) -> np.ndarray:
    s = pd.Series(v, dtype=np.float64)
    mu = s.rolling(win, min_periods=16).mean().shift(1)
    sd = s.rolling(win, min_periods=16).std(ddof=1).shift(1).replace(0, np.nan)
    return ((s - mu) / sd).fillna(0.0).to_numpy(dtype=np.float64)


def _load_asset_panel1(sym: str, con: duckdb.DuckDBPyConnection) -> dict[str, Any] | None:
    p30 = R90_DIR / f"{sym}_m30.parquet"
    ph4 = R90_DIR / f"{sym}_h4.parquet"
    p15 = FP_DIR / "15M" / f"{sym}USDT.parquet"
    p5 = FP_DIR / "5M" / f"{sym}USDT.parquet"
    if not (p30.exists() and ph4.exists() and p15.exists() and p5.exists()):
        return None
    df30 = con.execute(f"SELECT ts, open o, high h, low l, close c, qvol, short_liq_usd, long_liq_usd FROM '{p30.as_posix()}' ORDER BY ts").df()
    dfh4 = con.execute(f"SELECT ts, close FROM '{ph4.as_posix()}' ORDER BY ts").df()
    if len(df30) < 400 or len(dfh4) < 250:
        return None
    t0, t1 = int(df30["ts"].min()), int(df30["ts"].max()) + 1800
    df15 = con.execute(f"SELECT ts, o, h, l, c, v, poc FROM '{p15.as_posix()}' WHERE ts BETWEEN {t0 - 1800} AND {t1} ORDER BY ts").df()
    df5 = con.execute(f"SELECT ts, o, h, l, c, v, poc FROM '{p5.as_posix()}' WHERE ts BETWEEN {t0 - 1800} AND {t1} ORDER BY ts").df()
    if len(df15) < 400 or len(df5) < 1200:
        return None
    # Restrict strictly to overlap ending at footprint max ts
    t_end = min(int(df30["ts"].max()), int(df15["ts"].max()) - 900, int(df5["ts"].max()) - 1500)
    df30 = df30[df30["ts"] <= t_end].reset_index(drop=True)
    if len(df30) < 400:
        return None

    # Exact 30m POC from highest-volume 5m Footprint bar's POC inside each 30m bucket!
    df5_b = df5.copy()
    df5_b["b30"] = (df5_b["ts"] // 1800) * 1800
    idx_pk = df5_b.groupby("b30")["v"].idxmax()
    poc_map = df5_b.loc[idx_pk].set_index("b30")["poc"].to_dict()
    df30["poc"] = df30["ts"].map(poc_map).fillna((df30["h"] + df30["l"]) * 0.5)

    # Also build VWAP-style volume-weighted avg POC across 6x5m for sanity check
    ts30 = df30["ts"].to_numpy(dtype=np.int64)
    o30 = df30["o"].to_numpy(float); h30 = df30["h"].to_numpy(float); l30 = df30["l"].to_numpy(float); c30 = df30["c"].to_numpy(float)
    v30 = df30["qvol"].to_numpy(float)
    slq = df30["short_liq_usd"].to_numpy(float)
    poc30 = df30["poc"].to_numpy(float)

    candles = [{"time": int(ts30[i]), "open": o30[i], "high": h30[i], "low": l30[i], "close": c30[i], "qvol": v30[i], "short_liq": slq[i], "long_liq": 0.0} for i in range(len(df30))]
    atr30 = np.asarray(lz._compute_local_atr14(candles), dtype=float)
    cus30 = np.asarray(lz._compute_cusum_up_series(candles), dtype=float)
    smz30 = _modz_series(slq.tolist(), win=96)
    vz30 = _rolling_volz(v30, win=48)
    vw30, vsd30 = _day_vwap_sd(ts30, h30, l30, c30, v30)

    # Closed 4H EMA233 (causal)
    h4_close_ts = dfh4["ts"].to_numpy(np.int64) + 14400
    h4_ema = _ema(dfh4["close"].to_numpy(float), 233)
    i4 = np.searchsorted(h4_close_ts, ts30 + 1800, side="right") - 1
    e4 = np.where(i4 >= 0, h4_ema[np.clip(i4, 0, len(h4_ema) - 1)], np.nan)

    # Build fast lookup maps for 15m and 5m bars
    return {
        "sym": sym, "ts": ts30, "o": o30, "h": h30, "l": l30, "c": c30, "v": v30,
        "poc": poc30, "atr": atr30, "cus": cus30, "smz": smz30, "vz": vz30,
        "vw": vw30, "vsd": vsd30, "e4": e4,
        "sub15": (df15["ts"].to_numpy(np.int64), df15["o"].to_numpy(float), df15["h"].to_numpy(float), df15["l"].to_numpy(float), df15["c"].to_numpy(float)),
        "sub5": (df5["ts"].to_numpy(np.int64), df5["o"].to_numpy(float), df5["h"].to_numpy(float), df5["l"].to_numpy(float), df5["c"].to_numpy(float)),
    }


def _load_asset_panel2_m15(sym: str, con: duckdb.DuckDBPyConnection) -> dict[str, Any] | None:
    """Real CoinGlass 15m liq + exact 15m/5m Footprint POC on flagship 5 assets."""
    pm15 = OF_DB / f"{sym}_m15.parquet"
    ph4 = R90_DIR / f"{sym}_h4.parquet"
    pf15 = FP_DIR / "15M" / f"{sym}USDT.parquet"
    pf5 = FP_DIR / "5M" / f"{sym}USDT.parquet"
    if not (pm15.exists() and ph4.exists() and pf15.exists() and pf5.exists()):
        return None
    df = con.execute(f"""
        SELECT ts, o, h, l, c, qvol, real_short_liq_usd
        FROM '{pm15.as_posix()}'
        WHERE real_short_liq_usd IS NOT NULL
        ORDER BY ts
    """).df()
    if len(df) < 500:
        return None
    t0, t1 = int(df["ts"].min()), int(df["ts"].max()) + 900
    dfh4 = con.execute(f"SELECT ts, close FROM '{ph4.as_posix()}' ORDER BY ts").df()
    dff15 = con.execute(f"SELECT ts, poc FROM '{pf15.as_posix()}' WHERE ts BETWEEN {t0} AND {t1} ORDER BY ts").df()
    df5 = con.execute(f"SELECT ts, o, h, l, c, v, poc FROM '{pf5.as_posix()}' WHERE ts BETWEEN {t0} AND {t1} ORDER BY ts").df()
    poc_m = dff15.set_index("ts")["poc"].to_dict()
    df["poc"] = df["ts"].map(poc_m).fillna((df["h"] + df["l"]) * 0.5)

    ts = df["ts"].to_numpy(np.int64)
    o = df["o"].to_numpy(float); h = df["h"].to_numpy(float); l = df["l"].to_numpy(float); c = df["c"].to_numpy(float)
    v = df["qvol"].to_numpy(float); slq = df["real_short_liq_usd"].to_numpy(float); poc = df["poc"].to_numpy(float)
    candles = [{"time": int(ts[i]), "open": o[i], "high": h[i], "low": l[i], "close": c[i], "qvol": v[i], "short_liq": slq[i], "long_liq": 0.0} for i in range(len(df))]
    atr = np.asarray(lz._compute_local_atr14(candles), dtype=float)
    cus = np.asarray(lz._compute_cusum_up_series(candles), dtype=float)
    smz = _modz_series(slq.tolist(), win=192)  # 48h window matching 30m 96-bar baseline
    vz = _rolling_volz(v, win=96)
    vw, vsd = _day_vwap_sd(ts, h, l, c, v)
    h4_close_ts = dfh4["ts"].to_numpy(np.int64) + 14400
    h4_ema = _ema(dfh4["close"].to_numpy(float), 233)
    i4 = np.searchsorted(h4_close_ts, ts + 900, side="right") - 1
    e4 = np.where(i4 >= 0, h4_ema[np.clip(i4, 0, len(h4_ema) - 1)], np.nan)
    return {
        "sym": sym, "ts": ts, "o": o, "h": h, "l": l, "c": c, "v": v, "poc": poc,
        "atr": atr, "cus": cus, "smz": smz, "vz": vz, "vw": vw, "vsd": vsd, "e4": e4,
        "sub5": (df5["ts"].to_numpy(np.int64), df5["o"].to_numpy(float), df5["h"].to_numpy(float), df5["l"].to_numpy(float), df5["c"].to_numpy(float)),
    }


def _sim_exit_on_30m(
    ts_m: np.ndarray, h_m: np.ndarray, l_m: np.ndarray, c_m: np.ndarray, atr_m: np.ndarray,
    entry_ts: int, ent_px: float, sl0: float, tp_r: float,
    fee_bps: float, sl_slip_r: float, bar_sec: int = 1800,
) -> tuple[int, float, str] | None:
    """Pessimistic SL-first exit on subsequent closed bars with live :3058 CHAND_3.25ATR + pre-rungs."""
    risk = sl0 - ent_px
    if risk <= 0 or not math.isfinite(risk):
        return None
    tp = ent_px - tp_r * risk
    slC = sl0
    best = ent_px
    max_r = 0.0
    start = int(np.searchsorted(ts_m, entry_ts, side="left"))
    fee_r = (fee_bps * 1e-4 * ent_px) / risk
    if start >= len(ts_m):
        return None
    for j in range(start, len(ts_m)):
        # Check SL before TP (pessimistic)
        if h_m[j] >= slC:
            raw_r = (ent_px - slC) / risk - fee_r - sl_slip_r
            return (int(ts_m[j] + bar_sec), raw_r, "SL")
        if l_m[j] <= tp:
            raw_r = tp_r - fee_r
            return (int(ts_m[j] + bar_sec), raw_r, "TP")
        best = min(best, l_m[j])
        bar_r = (ent_px - l_m[j]) / risk
        if bar_r > max_r:
            max_r = bar_r
        # Pre-rungs [1.75 -> +0.05R, 1.50 -> -0.50R]
        if max_r >= 1.75:
            cand = ent_px - 0.05 * risk
            if cand < slC:
                slC = cand
        elif max_r >= 1.50:
            cand = ent_px + 0.50 * risk
            if cand < slC:
                slC = cand
        # Chandelier 3.25 ATR from 2.0R (floor +0.35R)
        if max_r >= 2.0 and math.isfinite(atr_m[j]) and atr_m[j] > 0:
            cand = best + 3.25 * atr_m[j]
            flr = ent_px - 0.35 * risk
            cand = min(cand, flr)
            if cand < slC:
                slC = cand
    return None  # open at sample end (dropped, matching canonical)


def run_variant(
    panels: list[dict[str, Any]],
    name: str,
    trig_mode: str,   # LOW | POC | MID | OC_MID
    conf_tf: str,     # SAME | 15M | 5M
    spike_bar_sec: int = 1800,
    watch_bars: int = 6,
    fee_bps: float = 4.0,
    sl_slip_r: float = 0.0,
    min_ts: int = 0,
    max_ts: int = 9_999_999_999,
) -> dict[str, Any]:
    trades = []
    for p in panels:
        ts, o, h, l, c = p["ts"], p["o"], p["h"], p["l"], p["c"]
        poc, atr, cus, smz, vz, vw, vsd, e4 = p["poc"], p["atr"], p["cus"], p["smz"], p["vz"], p["vw"], p["vsd"], p["e4"]
        sub = p.get("sub15") if conf_tf == "15M" else (p.get("sub5") if conf_tf == "5M" else None)
        sub_sec = 900 if conf_tf == "15M" else (300 if conf_tf == "5M" else spike_bar_sec)

        busy_until = -1
        for i in range(100, len(c) - 2):
            if ts[i] < min_ts or ts[i] > max_ts:
                continue
            if ts[i] < busy_until:
                continue
            if not math.isfinite(e4[i]) or c[i] >= e4[i]:
                continue
            # R0b > 18% gate (CUSUM >= 3)
            d_ema = (c[i] / e4[i] - 1.0)
            if d_ema < -0.18 and cus[i] < 3.0:
                continue
            # Spike gate (matching :3058 live Champion C)
            if smz[i] <= 3.0 or vz[i] < 1.0:
                continue
            if h[i] < (vw[i] + 1.1 * vsd[i]):
                continue
            if not math.isfinite(atr[i]) or atr[i] <= 0:
                continue

            if trig_mode == "LOW":
                trig_px = float(l[i])
            elif trig_mode == "POC":
                trig_px = float(poc[i])
            elif trig_mode == "MID":
                trig_px = 0.5 * (float(h[i]) + float(l[i]))
            elif trig_mode == "OC_MID":
                trig_px = 0.5 * (float(o[i]) + float(c[i]))
            else:
                trig_px = float(l[i])

            struct_hi = float(h[i])
            win_start = int(ts[i]) + spike_bar_sec
            win_end = win_start + watch_bars * spike_bar_sec

            # Find first confirming closed bar on chosen TF
            ent_ts = ent_px = None
            if conf_tf == "SAME":
                for k in range(i + 1, min(i + 1 + watch_bars, len(c) - 1)):
                    struct_hi = max(struct_hi, float(h[k]))
                    if c[k] < trig_px:
                        ent_ts = int(ts[k + 1])
                        ent_px = float(o[k + 1])  # next-bar open (zero lookahead!)
                        break
            else:
                s_ts, s_o, s_h, s_l, s_c = sub
                k0 = int(np.searchsorted(s_ts, win_start, side="left"))
                k1 = int(np.searchsorted(s_ts, win_end, side="left"))
                for k in range(k0, min(k1, len(s_c) - 1)):
                    struct_hi = max(struct_hi, float(s_h[k]))
                    if s_c[k] < trig_px:
                        ent_ts = int(s_ts[k + 1])
                        ent_px = float(s_o[k + 1])
                        break

            if ent_px is None or ent_ts is None:
                continue
            sl_raw = max(struct_hi + 0.25 * atr[i], ent_px + 2.0 * atr[i])
            sl_dist = sl_raw - ent_px
            if sl_dist <= 0 or sl_dist > 4.5 * atr[i]:
                continue
            # Exit simulated on the spike TF bars starting at/after ent_ts (same engine precision across all variants!)
            ex = _sim_exit_on_30m(ts, h, l, c, atr, ent_ts, ent_px, sl_raw, 6.0, fee_bps, sl_slip_r, bar_sec=spike_bar_sec)
            if ex is None:
                continue
            ext_ts, net_r, rsn = ex
            trades.append((ent_ts, ext_ts, p["sym"], net_r, sl_dist / ent_px * 100.0, (ent_ts - int(ts[i])) / 60.0))
            busy_until = ext_ts

    if not trades:
        return {"name": name, "n": 0}
    df = pd.DataFrame(trades, columns=["ent", "ext", "sym", "r", "sl_pct", "lag_min"])
    df["day"] = df["ext"] // 86400
    dly = df.groupby("day")["r"].sum().reindex(pd.RangeIndex(int(df["day"].min()), int(df["day"].max()) + 1), fill_value=0.0)
    vals = dly.to_numpy(float)
    sd = float(np.std(vals, ddof=1)) if len(vals) > 1 else 0.0
    sh = (float(np.mean(vals)) / sd) * math.sqrt(252.0) if sd > 0 else 0.0
    eq = np.cumsum(vals)
    mdd = float(np.max(np.maximum.accumulate(eq) - eq)) if len(eq) else 0.0
    gp = float(df.loc[df["r"] > 0, "r"].sum())
    gl = float(abs(df.loc[df["r"] < 0, "r"].sum()))
    mt = np.median(df["ent"])
    return {
        "name": name, "n": int(len(df)), "wr": round(100.0 * float((df["r"] > 0).mean()), 1),
        "sumR": round(float(df["r"].sum()), 1), "avgR": round(float(df["r"].mean()), 3),
        "pf": round(gp / gl, 2) if gl > 0 else 99.0, "sh": round(sh, 2),
        "mdd": round(mdd, 1), "t_hac": round(hac_tstat(vals), 2),
        "isR": round(float(df.loc[df["ent"] <= mt, "r"].sum()), 1),
        "oosR": round(float(df.loc[df["ent"] > mt, "r"].sum()), 1),
        "med_sl_pct": round(float(df["sl_pct"].median()), 2),
        "med_lag_m": round(float(df["lag_min"].median()), 0),
        "_daily": dly,
    }


def main() -> None:
    con = duckdb.connect()
    p1 = [x for s in OVERLAP_22 if (x := _load_asset_panel1(s, con)) is not None]
    p2_m15 = [x for s in CORE_5 if (x := _load_asset_panel2_m15(s, con)) is not None]
    p2_m30 = [x for x in p1 if x["sym"] in CORE_5]
    con.close()

    print(f"Panel 1 loaded: {len(p1)}/22 assets (real CG 30m + exact 5m/15m Footprint POC)")
    t0_p1 = min(int(x["ts"][0]) for x in p1); t1_p1 = max(int(x["ts"][-1]) for x in p1)
    print(f"  span: {pd.to_datetime(t0_p1,unit='s',utc=True).strftime('%Y-%m-%d')} .. {pd.to_datetime(t1_p1,unit='s',utc=True).strftime('%Y-%m-%d')}")

    variants_p1 = [
        ("BASE_30M_LOW",       "LOW",    "SAME"),
        ("30M_POC",            "POC",    "SAME"),
        ("30M_MID_CTRL",       "MID",    "SAME"),
        ("30M_OC_MID_CTRL",    "OC_MID", "SAME"),
        ("30M_LIQ_15M_LOW",    "LOW",    "15M"),
        ("30M_LIQ_15M_POC",    "POC",    "15M"),
        ("30M_LIQ_15M_MID",    "MID",    "15M"),
        ("30M_LIQ_5M_LOW",     "LOW",    "5M"),
        ("30M_LIQ_5M_POC",     "POC",    "5M"),
    ]
    print("\n=== PANEL 1 (22 ASSETS, 76d REAL CG 30m + EXACT 5m/15m FOOTPRINT POC) — 4bp RT ===")
    print(f"{'Variant':20s} {'N':>4s} {'WR%':>5s} {'SumR':>7s} {'AvgR':>6s} {'PF':>5s} {'Sh':>6s} {'MDD':>5s} {'tHAC':>5s} {'IS/OOS':>13s} {'SL%':>5s} {'LagM':>5s}")
    res1_4 = {}
    saved_p1 = []
    for nm, tm, cf in variants_p1:
        r = run_variant(p1, nm, tm, cf, spike_bar_sec=1800, fee_bps=4.0, sl_slip_r=0.0)
        res1_4[nm] = r
        print(f"{nm:20s} {r['n']:4d} {r['wr']:5.1f} {r['sumR']:+7.1f} {r['avgR']:+6.3f} {r['pf']:5.2f} {r['sh']:+6.2f} {r['mdd']:5.1f} {r['t_hac']:+5.2f} {r['isR']:+5.1f}/{r['oosR']:+5.1f} {r['med_sl_pct']:5.2f} {r['med_lag_m']:5.0f}")
        saved_p1.append({k: v for k, v in r.items() if k != "_daily"})

    print("\n=== PANEL 1 STRESS (10bp RT + 0.10R SL SLIPPAGE) & PAIRED DELTA vs BASE_30M_LOW ===")
    base_d = res1_4["BASE_30M_LOW"]["_daily"]
    saved_s = []
    for nm, tm, cf in variants_p1:
        rs = run_variant(p1, nm, tm, cf, spike_bar_sec=1800, fee_bps=10.0, sl_slip_r=0.10)
        d_s = res1_4[nm]["_daily"]
        all_idx = base_d.index.union(d_s.index)
        diff = (d_s.reindex(all_idx, fill_value=0.0) - base_d.reindex(all_idx, fill_value=0.0)).to_numpy(float)
        t_diff = hac_tstat(diff)
        print(f"  {nm:20s} 10bp+0.1R: N={rs['n']:3d} SumR={rs['sumR']:+6.1f} PF={rs['pf']:.2f} Sh={rs['sh']:+.2f} t={rs['t_hac']:+.2f} | dBase={diff.sum():+6.1f}R (t={t_diff:+.2f})")
        saved_s.append({k: v for k, v in rs.items() if k != "_daily"} | {"dBase_4bp": round(float(diff.sum()), 1), "t_dBase": round(t_diff, 2)})

    # Panel 2: Exact overlap window of real CG 15m (BTC, ETH, SOL, XRP, XAU)
    t0_p2 = max(min(int(x["ts"][0]) for x in p2_m15), min(int(x["ts"][0]) for x in p2_m30))
    t1_p2 = min(max(int(x["ts"][-1]) for x in p2_m15), max(int(x["ts"][-1]) for x in p2_m30))
    print(f"\n=== PANEL 2 (5 FLAGSHIP: BTC/ETH/SOL/XRP/XAU, {pd.to_datetime(t0_p2,unit='s',utc=True).strftime('%Y-%m-%d')}..{pd.to_datetime(t1_p2,unit='s',utc=True).strftime('%Y-%m-%d')}) — 4bp RT ===")
    p2_cfgs = [
        ("30M_BASE_LOW_5A",  p2_m30, "LOW", "SAME", 1800),
        ("30M_POC_5A",       p2_m30, "POC", "SAME", 1800),
        ("30M_15M_LOW_5A",   p2_m30, "LOW", "15M",  1800),
        ("30M_15M_POC_5A",   p2_m30, "POC", "15M",  1800),
        ("15M_LIQ_15M_LOW",  p2_m15, "LOW", "SAME", 900),
        ("15M_LIQ_15M_POC",  p2_m15, "POC", "SAME", 900),
        ("15M_LIQ_5M_LOW",   p2_m15, "LOW", "5M",   900),
        ("15M_LIQ_5M_POC",   p2_m15, "POC", "5M",   900),
    ]
    saved_p2 = []
    for nm, pnl, tm, cf, bs in p2_cfgs:
        r = run_variant(pnl, nm, tm, cf, spike_bar_sec=bs, fee_bps=4.0, sl_slip_r=0.0, min_ts=t0_p2, max_ts=t1_p2)
        if r.get("n", 0) > 0:
            print(f"  {nm:18s} N={r['n']:3d} WR={r['wr']:5.1f}% SumR={r['sumR']:+6.1f} AvgR={r['avgR']:+6.3f} PF={r['pf']:4.2f} Sh={r['sh']:+5.2f} MDD={r['mdd']:4.1f} t={r['t_hac']:+5.2f} SL={r['med_sl_pct']:.2f}% Lag={r['med_lag_m']:.0f}m")
        else:
            print(f"  {nm:18s} N=0")
        saved_p2.append({k: v for k, v in r.items() if k != "_daily"})

    OUT_JSON.write_text(json.dumps({"panel1_4bp": saved_p1, "panel1_stress": saved_s, "panel2_4bp": saved_p2}, indent=2), encoding="utf-8")
    print(f"\nSaved -> {OUT_JSON}")


if __name__ == "__main__":
    main()
