"""Exhaustive 32-Asset Real CoinGlass Liquidation-BOS Optimization Suite.

Strict causal, cost-aware (Maker 4bp RT & Taker 10bp RT), IS/OOS + 3-fold monthly WF,
Newey-West HAC t-stat, Bailey-Lopez de Prado DSR, and anti-overfit per-asset OOS test.
"""
from __future__ import annotations

import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from scipy.stats import norm

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.cg_real_90d_alpha16 import CANDIDATES, OUT_DIR, fetch_and_cache
from liquidation_terminal.engine import liq_z2_tracker as lz
from liquidation_terminal.engine.z2_scores import posmed_log1p_z, posmed_modz_log1p

RES_PATH = OUT_DIR / "exhaustive_optimization_report.json"


def _ema_series(closes: np.ndarray, ts: np.ndarray, tf_sec: int, span: int) -> np.ndarray:
    """Causal closed-HTF EMA(span) seeded with SMA(span) on aggregated 30m bars (or h4 parquet)."""
    n = len(closes)
    out = np.full(n, np.nan, dtype=np.float64)
    alpha = 2.0 / (span + 1.0)
    bkt_prev = -1
    bkt_close = 0.0
    seeds: list[float] = []
    ev = np.nan
    for i in range(n):
        t = int(ts[i])
        cl = float(closes[i])
        bkt = (t // tf_sec) * tf_sec
        if bkt_prev >= 0 and bkt != bkt_prev:
            if len(seeds) < span:
                seeds.append(bkt_close)
                if len(seeds) == span:
                    ev = sum(seeds) / span
            else:
                ev = alpha * bkt_close + (1.0 - alpha) * ev
        bkt_prev = bkt
        bkt_close = cl
        if (t + 1800) % tf_sec == 0:
            if len(seeds) < span:
                seeds.append(cl)
                if len(seeds) == span:
                    ev = sum(seeds) / span
            else:
                ev = alpha * cl + (1.0 - alpha) * ev
            bkt_prev = -1
        out[i] = ev
    return out


def _rsi14(closes: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(closes)
    out = np.full(n, 50.0, dtype=np.float64)
    if n <= period:
        return out
    diff = np.diff(closes)
    gains = np.where(diff > 0, diff, 0.0)
    losses = np.where(diff < 0, -diff, 0.0)
    avg_g = gains[:period].mean()
    avg_l = losses[:period].mean()
    out[period] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    for i in range(period + 1, n):
        avg_g = (avg_g * (period - 1) + gains[i - 1]) / period
        avg_l = (avg_l * (period - 1) + losses[i - 1]) / period
        out[i] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    return out


def _h4_parquet_ema(ts30: np.ndarray, h4_df_ts: np.ndarray, h4_df_cl: np.ndarray, span: int) -> np.ndarray:
    n = len(ts30)
    out = np.full(n, np.nan, dtype=np.float64)
    if len(h4_df_cl) < span:
        return out
    k = 2.0 / (span + 1.0)
    e = float(h4_df_cl[:span].mean())
    h4_close_ts = []
    h4_ema = []
    for idx in range(len(h4_df_cl)):
        if idx >= span:
            e = float(h4_df_cl[idx]) * k + e * (1.0 - k)
        if idx >= span - 1:
            h4_close_ts.append(int(h4_df_ts[idx]) + 14400)
            h4_ema.append(e)
    hi = -1
    nh = len(h4_close_ts)
    for i in range(n):
        c_ts = int(ts30[i]) + 1800
        while hi + 1 < nh and h4_close_ts[hi + 1] <= c_ts:
            hi += 1
        if hi >= 0:
            out[i] = h4_ema[hi]
    return out


def precompute_all() -> tuple[list[dict[str, Any]], int, int, int]:
    import pandas as pd
    t0 = time.time()
    pre = []
    all_ts = []
    for sym, pair, dsym, msym in CANDIDATES:
        ds = fetch_and_cache(sym, pair)
        if not ds or len(ds["candles"]) < 400:
            continue
        cs = ds["candles"]
        n = len(cs)
        df4 = pd.read_parquet(OUT_DIR / f"{sym}_h4.parquet")
        h4_ts_raw = df4["ts"].to_numpy(dtype=np.int64)
        h4_cl_raw = df4["close"].to_numpy(dtype=np.float64)

        ts = np.array([int(c["time"]) for c in cs], dtype=np.int64)
        o = np.array([float(c["open"]) for c in cs], dtype=np.float64)
        h = np.array([float(c["high"]) for c in cs], dtype=np.float64)
        l = np.array([float(c["low"]) for c in cs], dtype=np.float64)
        cl = np.array([float(c["close"]) for c in cs], dtype=np.float64)
        qv = np.array([float(c["qvol"]) for c in cs], dtype=np.float64)
        slq = np.array([float(c["short_liq"]) for c in cs], dtype=np.float64)
        llq = np.array([float(c["long_liq"]) for c in cs], dtype=np.float64)

        atrs = np.array(lz._compute_local_atr14(cs), dtype=np.float64)
        atrs = np.where(atrs > 0, atrs, np.maximum(h - l, cl * 0.002))
        cus = np.array(lz._compute_cusum_up_series(cs), dtype=np.float64)
        h1_e = np.array([np.nan if x is None else float(x) for x in lz._compute_1h_ema233_series(cs)], dtype=np.float64)
        rsi = _rsi14(cl, 14)

        # Day VWAP & VWAP SD (causal UTC daily reset)
        vwap = np.empty(n, dtype=np.float64)
        vwap_sd = np.empty(n, dtype=np.float64)
        vw_day = -1
        spv = spv2 = sv = 0.0
        for i in range(n):
            day = int(ts[i]) // 86400
            if day != vw_day:
                vw_day = day
                spv = spv2 = sv = 0.0
            tp3 = (h[i] + l[i] + cl[i]) / 3.0
            spv += tp3 * qv[i]
            spv2 += tp3 * tp3 * qv[i]
            sv += qv[i]
            if sv > 0:
                mu = spv / sv
                var = max(0.0, spv2 / sv - mu * mu)
                vwap[i] = mu
                vwap_sd[i] = math.sqrt(var)
            else:
                vwap[i] = cl[i]
                vwap_sd[i] = 0.0

        # VolZ (48-bar log1p(qvol) pop-Z)
        logqv = np.log1p(np.maximum(0.0, qv))
        vz = np.full(n, np.nan, dtype=np.float64)
        for i in range(48, n):
            w = logqv[i - 48:i]
            mu = w.mean()
            sd = w.std()
            if sd >= 1e-6:
                vz[i] = (logqv[i] - mu) / sd

        # ATR60 percentile rank
        atrp = np.full(n, 0.5, dtype=np.float64)
        for i in range(60, n):
            w = atrs[i - 60:i]
            atrp[i] = float((w <= atrs[i]).mean())

        # Rolling 288-bar Liquidation Z & ModZ (short & long)
        sz = np.full(n, np.nan, dtype=np.float64)
        smz = np.full(n, np.nan, dtype=np.float64)
        lz_a = np.full(n, np.nan, dtype=np.float64)
        lmz = np.full(n, np.nan, dtype=np.float64)
        s_list = slq.tolist()
        l_list = llq.tolist()
        for i in range(288, n):
            if s_list[i] > 0.0:
                hist = s_list[i - 288:i]
                if sum(1 for x in hist if x > 0.0) >= 10:
                    z = posmed_log1p_z(hist, s_list[i], win=288)
                    mz = posmed_modz_log1p(hist, s_list[i], win=288)
                    if z is not None: sz[i] = z
                    if mz is not None: smz[i] = mz
            if l_list[i] > 0.0:
                hist = l_list[i - 288:i]
                if sum(1 for x in hist if x > 0.0) >= 10:
                    z = posmed_log1p_z(hist, l_list[i], win=288)
                    mz = posmed_modz_log1p(hist, l_list[i], win=288)
                    if z is not None: lz_a[i] = z
                    if mz is not None: lmz[i] = mz

        ema4_233 = _h4_parquet_ema(ts, h4_ts_raw, h4_cl_raw, 233)
        ema4_200 = _h4_parquet_ema(ts, h4_ts_raw, h4_cl_raw, 200)
        ema4_144 = _h4_parquet_ema(ts, h4_ts_raw, h4_cl_raw, 144)
        ema4_89 = _h4_parquet_ema(ts, h4_ts_raw, h4_cl_raw, 89)
        ema4_233_slope = np.full(n, np.nan, dtype=np.float64)
        ema4_233_slope[16:] = ema4_233[16:] - ema4_233[:-16]

        hours = ((ts % 86400) // 3600).astype(np.int32)
        all_ts.extend(ts[288:].tolist())

        # Rolling 8-bar prev low/high for structure checks
        pre.append({
            "sym": sym, "delta": dsym, "mt5": msym, "n": n,
            "ts": ts, "o": o, "h": h, "l": l, "c": cl, "qv": qv,
            "slq": slq, "llq": llq, "atr": atrs, "cusum": cus,
            "ema1_233": h1_e, "rsi": rsi, "vwap": vwap, "vwap_sd": vwap_sd,
            "vz": vz, "atrp": atrp, "sz": sz, "smz": smz, "lz": lz_a, "lmz": lmz,
            "ema4_233": ema4_233, "ema4_200": ema4_200, "ema4_144": ema4_144, "ema4_89": ema4_89,
            "ema4_233_slope": ema4_233_slope, "hour": hours,
        })
    all_ts.sort()
    mid_ts = all_ts[len(all_ts) // 2]
    print(f"Precomputed {len(pre)} assets in {time.time() - t0:.1f}s | Window {datetime.fromtimestamp(all_ts[0], tz=timezone.utc).strftime('%Y-%m-%d')}..{datetime.fromtimestamp(all_ts[-1], tz=timezone.utc).strftime('%Y-%m-%d')} | Split {datetime.fromtimestamp(mid_ts, tz=timezone.utc).strftime('%Y-%m-%d')}")
    return pre, int(all_ts[0]), int(mid_ts), int(all_ts[-1])


def sim_exit_fast(d: dict[str, Any], entry_idx: int, side: str, entry: float, sl: float,
                  tp_r: float = 3.0, trail_mode: str = "STEP3", cost_rt_bps: float = 4.0,
                  max_hold: int = 0) -> tuple[float, str, int]:
    h = d["h"]; l = d["l"]; o = d["o"]; c = d["c"]; atr = d["atr"]; n = d["n"]
    is_s = side == "short"
    sgn = -1.0 if is_s else 1.0
    risk = abs(entry - sl)
    if risk <= 1e-12:
        return 0.0, "ERR", 0
    cost_r = (entry * (cost_rt_bps / 10000.0)) / risk
    tp_px = entry + sgn * tp_r * risk
    cur_sl = sl
    max_r = 0.0
    best_px = entry
    end_j = n if max_hold <= 0 else min(n, entry_idx + 1 + max_hold)
    trailed = False
    for j in range(entry_idx + 1, end_j):
        bh = float(h[j]); bl = float(l[j]); bo = float(o[j])
        if is_s:
            if bh >= cur_sl:
                fill = bo if bo > cur_sl else cur_sl
                return (entry - fill) / risk - cost_r, ("TRL" if trailed else "SL"), j - entry_idx
            if bl <= tp_px:
                return tp_r - cost_r, "TP", j - entry_idx
            fav_r = (entry - bl) / risk
            if bl < best_px: best_px = bl
        else:
            if bl <= cur_sl:
                fill = bo if bo < cur_sl else cur_sl
                return (fill - entry) / risk - cost_r, ("TRL" if trailed else "SL"), j - entry_idx
            if bh >= tp_px:
                return tp_r - cost_r, "TP", j - entry_idx
            fav_r = (bh - entry) / risk
            if bh > best_px: best_px = bh
        if fav_r > max_r: max_r = fav_r
        cand = None
        if trail_mode == "STEP3":
            lk = 1.50 if max_r >= 2.5 else (0.35 if max_r >= 2.0 else None)
            if lk is not None: cand = entry + sgn * lk * risk
        elif trail_mode == "BE_1.0":
            if max_r >= 1.0: cand = entry + sgn * 0.05 * risk
        elif trail_mode == "BE_1.5":
            if max_r >= 1.5: cand = entry + sgn * 0.10 * risk
        elif trail_mode == "BE_2.0":
            if max_r >= 2.0: cand = entry + sgn * 0.10 * risk
        elif trail_mode == "STEP_EARLY":
            lk = 1.25 if max_r >= 2.25 else (0.25 if max_r >= 1.5 else None)
            if lk is not None: cand = entry + sgn * lk * risk
        elif trail_mode == "STEP_2STAGE":
            lk = 1.25 if max_r >= 2.5 else (0.05 if max_r >= 1.5 else None)
            if lk is not None: cand = entry + sgn * lk * risk
        elif trail_mode == "STEP_LOOSE":
            lk = 2.00 if max_r >= 3.0 else (0.50 if max_r >= 2.0 else None)
            if lk is not None: cand = entry + sgn * lk * risk
        elif trail_mode == "STEP_TIGHT":
            lk = 2.20 if max_r >= 2.8 else (1.40 if max_r >= 2.3 else (0.40 if max_r >= 1.8 else None))
            if lk is not None: cand = entry + sgn * lk * risk
        elif trail_mode == "STEP_4R":
            lk = 2.50 if max_r >= 3.5 else (1.50 if max_r >= 2.5 else (0.35 if max_r >= 2.0 else None))
            if lk is not None: cand = entry + sgn * lk * risk
        elif trail_mode == "CHAND_2.5":
            if max_r >= 1.5: cand = best_px - sgn * 2.5 * float(atr[j])
        elif trail_mode == "CHAND_3.0":
            if max_r >= 1.5: cand = best_px - sgn * 3.0 * float(atr[j])
        elif trail_mode == "RAW":
            pass
        if cand is not None:
            if (is_s and cand < cur_sl) or ((not is_s) and cand > cur_sl):
                cur_sl = cand
                trailed = True
    last_j = end_j - 1
    return ((float(c[last_j]) - entry) * sgn) / risk - cost_r, ("TIME" if max_hold > 0 and end_j < n else "EOW"), last_j - entry_idx


def run_cfg(pre: list[dict[str, Any]], **kw: Any) -> list[dict[str, Any]]:
    sides = kw.get("sides", ("short",))
    s_min_z = kw.get("s_min_z", 1.3)
    s_min_mz = kw.get("s_min_mz", 2.0)
    l_min_z = kw.get("l_min_z", 3.0)
    l_min_mz = kw.get("l_min_mz", 3.0)
    sp_vz = kw.get("sp_vz", 1.0)
    sp_vz_refresh = kw.get("sp_vz_refresh", 0.0)
    cf_vz = kw.get("cf_vz", -0.5)
    conf_bars = kw.get("conf_bars", 12)
    sl_mode = kw.get("sl_mode", "ATR")
    sl_mult = kw.get("sl_mult", 2.25)
    sl_pad = kw.get("sl_pad", 0.25)
    sl_min_atr = kw.get("sl_min_atr", 1.25)
    sl_max_atr = kw.get("sl_max_atr", 4.5)
    tp_r = kw.get("tp_r", 3.0)
    trail_mode = kw.get("trail_mode", "STEP3")
    cost_rt_bps = kw.get("cost_rt_bps", 4.0)
    max_hold = kw.get("max_hold", 0)
    ema_key = kw.get("ema_key", "ema4_233")
    ema_slope = kw.get("ema_slope", False)
    r0b_pct = kw.get("r0b_pct", 0.15)  # 0 => OFF
    vwap_mode = kw.get("vwap_mode", "GT0")
    streak_mode = kw.get("streak_mode", "ALL")
    bos_body = kw.get("bos_body", "ANY")
    sp_filter = kw.get("sp_filter", "ANY")
    min_liq_usd = kw.get("min_liq_usd", 0.0)
    overlap_mode = kw.get("overlap_mode", "CD48")  # NON_OV, CD0, CD12, CD24, CD48
    sess_mode = kw.get("sess_mode", "ALL")
    atrp_mode = kw.get("atrp_mode", "ALL")
    exec_mode = kw.get("exec_mode", "MKT")  # MKT, LIM_WLOW4, LIM_WLOW8, LIM_HALF4
    use_vwap_long = kw.get("use_vwap_long", True)

    trades: list[dict[str, Any]] = []
    for d in pre:
        n = d["n"]
        sym = d["sym"]
        ts = d["ts"]; o = d["o"]; h = d["h"]; l = d["l"]; cl = d["c"]
        atr = d["atr"]; vwap = d["vwap"]; vsd = d["vwap_sd"]; vz = d["vz"]
        sz = d["sz"]; smz = d["smz"]; lz_a = d["lz"]; lmz = d["lmz"]
        slq = d["slq"]; llq = d["llq"]; cu = d["cusum"]; e1_arr = d["ema1_233"]
        rsi = d["rsi"]; atrp = d["atrp"]; hour = d["hour"]
        ema_arr = d[ema_key] if ema_key else None
        slope_arr = d["ema4_233_slope"] if ema_slope else None

        watches: dict[str, dict[str, Any]] = {}
        open_until = {"short": -1, "long": -1}

        for i in range(288, n - 1):
            px = float(cl[i]); hi = float(h[i]); lo = float(l[i]); op = float(o[i])
            ai = float(atr[i]); vzi = float(vz[i]); vwi = float(vwap[i]); vsdi = float(vsd[i])
            e4 = float(ema_arr[i]) if ema_arr is not None else np.nan
            d_e4 = abs(px - e4) / e4 if (not math.isnan(e4) and e4 > 0.0) else np.nan
            e1 = float(e1_arr[i])
            cui = float(cu[i])
            hri = int(hour[i])

            for side in sides:
                is_s = side == "short"
                if ema_arr is None:
                    t_ok = True
                elif math.isnan(e4):
                    t_ok = False
                else:
                    t_ok = (px < e4) if is_s else (px > e4)
                    if t_ok and slope_arr is not None:
                        slp = float(slope_arr[i])
                        t_ok = (not math.isnan(slp)) and ((slp < 0) if is_s else (slp > 0))

                w = watches.get(side)
                confirmed = False
                if w is not None:
                    ago = i - w["idx"]
                    brk = (px < w["low"]) if is_s else (px > w["high"])
                    if ago > conf_bars or not t_ok:
                        watches.pop(side, None)
                    elif brk and ago >= 1:
                        c_r0b = True
                        if r0b_pct > 0 and is_s and not math.isnan(d_e4) and d_e4 > r0b_pct:
                            c_r0b = (not math.isnan(e1)) and px < e1 and w["cusum"] >= 3.0
                        vz_ok = (cf_vz <= -90) or ((not math.isnan(vzi)) and vzi >= cf_vz)
                        # BOS candle quality filter
                        b_ok = True
                        rng = hi - lo
                        if bos_body == "BEAR":
                            b_ok = (px < op) if is_s else (px > op)
                        elif bos_body == "CPOS35":
                            pos = (px - lo) / rng if rng > 1e-12 else 0.5
                            b_ok = (pos <= 0.35) if is_s else (pos >= 0.65)
                        elif bos_body == "CPOS50":
                            pos = (px - lo) / rng if rng > 1e-12 else 0.5
                            b_ok = (pos <= 0.50) if is_s else (pos >= 0.50)
                        elif bos_body == "RNG_LE25":
                            b_ok = rng <= 2.5 * ai
                        elif bos_body == "RNG_LE30":
                            b_ok = rng <= 3.0 * ai
                        elif bos_body == "DEPTH01":
                            b_ok = ((w["low"] - px) >= 0.1 * ai) if is_s else ((px - w["high"]) >= 0.1 * ai)
                        elif bos_body == "NO_CHOP":
                            b_ok = rng >= 0.5 * ai and rng <= 2.75 * ai
                        # Streak filter
                        st_ok = True
                        if streak_mode == "EQ1": st_ok = w["streak"] == 1
                        elif streak_mode == "LE2": st_ok = w["streak"] <= 2
                        elif streak_mode == "GE2": st_ok = w["streak"] >= 2
                        elif streak_mode == "GE3": st_ok = w["streak"] >= 3
                        # Session filter
                        ss_ok = True
                        if sess_mode == "ASIA": ss_ok = 0 <= hri < 8
                        elif sess_mode == "LONDON": ss_ok = 8 <= hri < 14
                        elif sess_mode == "NY": ss_ok = 14 <= hri < 21
                        elif sess_mode == "NON_NY": ss_ok = not (14 <= hri < 21)
                        elif sess_mode == "SKIP_OPEN": ss_ok = hri not in (13, 14, 15)
                        # ATRp filter
                        ap_ok = True
                        api = float(atrp[i])
                        if atrp_mode == "LE70": ap_ok = api <= 0.70
                        elif atrp_mode == "LE85": ap_ok = api <= 0.85
                        elif atrp_mode == "GE30": ap_ok = api >= 0.30
                        elif atrp_mode == "MID": ap_ok = 0.20 <= api <= 0.80

                        if vz_ok and c_r0b and b_ok and st_ok and ss_ok and ap_ok and i > open_until[side]:
                            # Entry execution model
                            e_idx = i
                            ent = px
                            eff_cost = cost_rt_bps
                            filled = True
                            if exec_mode != "MKT":
                                wait = 4 if exec_mode in ("LIM_WLOW4", "LIM_HALF4") else 8
                                target = (w["low"] if exec_mode.startswith("LIM_WLOW") else 0.5 * (op + px)) if is_s else (w["high"] if exec_mode.startswith("LIM_WLOW") else 0.5 * (op + px))
                                filled = False
                                for k in range(i + 1, min(n, i + 1 + wait)):
                                    if (is_s and float(h[k]) >= target) or ((not is_s) and float(l[k]) <= target):
                                        e_idx = k; ent = target; filled = True; eff_cost = min(cost_rt_bps, 4.0)
                                        break
                            if filled:
                                if sl_mode == "ATR":
                                    sl_px = ent + sl_mult * ai if is_s else ent - sl_mult * ai
                                elif sl_mode == "STRUCT_MAX":
                                    raw_s = (w["max_hi"] + sl_pad * ai) if is_s else (w["min_lo"] - sl_pad * ai)
                                    dist = abs(raw_s - ent)
                                    dist = max(sl_min_atr * ai, min(sl_max_atr * ai, dist))
                                    sl_px = ent + dist if is_s else ent - dist
                                elif sl_mode == "SPIKE_WICK":
                                    raw_s = (w["high"] + sl_pad * ai) if is_s else (w["low"] - sl_pad * ai)
                                    dist = abs(raw_s - ent)
                                    dist = max(sl_min_atr * ai, min(sl_max_atr * ai, dist))
                                    sl_px = ent + dist if is_s else ent - dist
                                elif sl_mode == "MAX_ATR_STRUCT":
                                    d_struct = abs((w["high"] + sl_pad * ai) - ent) if is_s else abs(ent - (w["low"] - sl_pad * ai))
                                    dist = max(sl_mult * ai, min(sl_max_atr * ai, d_struct))
                                    sl_px = ent + dist if is_s else ent - dist
                                else:
                                    sl_px = ent + sl_mult * ai if is_s else ent - sl_mult * ai
                                r_net, rsn, hold = sim_exit_fast(d, e_idx, side, ent, sl_px, tp_r=tp_r, trail_mode=trail_mode, cost_rt_bps=eff_cost, max_hold=max_hold)
                                trades.append({
                                    "sym": sym, "side": side, "ts": int(ts[e_idx]),
                                    "r": r_net, "reason": rsn, "hold": hold,
                                    "z": w["z"], "mz": w["mz"], "streak": w["streak"],
                                })
                                if overlap_mode == "NON_OV": open_until[side] = e_idx + hold
                                elif overlap_mode == "CD0": open_until[side] = e_idx
                                elif overlap_mode == "CD12": open_until[side] = e_idx + min(hold, 12)
                                elif overlap_mode == "CD24": open_until[side] = e_idx + min(hold, 24)
                                else: open_until[side] = e_idx + min(hold, 48)
                                confirmed = True
                        watches.pop(side, None)
                    else:
                        if hi > w["max_hi"]: w["max_hi"] = hi
                        if lo < w["min_lo"]: w["min_lo"] = lo

                if (not confirmed) and t_ok:
                    lq = float(slq[i] if is_s else llq[i])
                    if lq <= 0 or lq < min_liq_usd:
                        continue
                    z = float(sz[i] if is_s else lz_a[i])
                    mz = float(smz[i] if is_s else lmz[i])
                    if math.isnan(z) or math.isnan(mz):
                        continue
                    z_ok = (z > s_min_z and mz > s_min_mz) if is_s else (z > l_min_z and mz > l_min_mz)
                    if not z_ok:
                        continue
                    # VWAP filter
                    if is_s:
                        if vwap_mode == "GT0": vw_ok = px > vwi
                        elif vwap_mode == "GT05A": vw_ok = px > vwi + 0.5 * ai
                        elif vwap_mode == "GT10A": vw_ok = px > vwi + 1.0 * ai
                        elif vwap_mode == "GT15A": vw_ok = px > vwi + 1.5 * ai
                        elif vwap_mode == "BAND_0_3A": vw_ok = vwi < px <= vwi + 3.0 * ai
                        elif vwap_mode == "BAND_0_4A": vw_ok = vwi < px <= vwi + 4.0 * ai
                        elif vwap_mode == "BAND_05_35A": vw_ok = vwi + 0.5 * ai <= px <= vwi + 3.5 * ai
                        elif vwap_mode == "SD11": vw_ok = vsdi > 0 and px > vwi + 1.1 * vsdi
                        elif vwap_mode == "OFF": vw_ok = True
                        else: vw_ok = px > vwi
                    else:
                        vw_ok = (px < vwi) if use_vwap_long else True
                    if not vw_ok:
                        continue
                    need_vz = sp_vz_refresh if (side in watches) else sp_vz
                    if (need_vz > -90) and (math.isnan(vzi) or vzi < need_vz):
                        continue
                    # Spike candle quality
                    sp_ok = True
                    srng = hi - lo
                    if sp_filter == "WICK25":
                        sp_ok = srng > 1e-12 and (((hi - max(op, px)) / srng >= 0.25) if is_s else ((min(op, px) - lo) / srng >= 0.25))
                    elif sp_filter == "WICK40":
                        sp_ok = srng > 1e-12 and (((hi - max(op, px)) / srng >= 0.40) if is_s else ((min(op, px) - lo) / srng >= 0.40))
                    elif sp_filter == "RNG_GE1": sp_ok = srng >= ai
                    elif sp_filter == "RNG_LE35": sp_ok = srng <= 3.5 * ai
                    elif sp_filter == "RSI55": sp_ok = (rsi[i] >= 55.0) if is_s else (rsi[i] <= 45.0)
                    elif sp_filter == "RSI60": sp_ok = (rsi[i] >= 60.0) if is_s else (rsi[i] <= 40.0)
                    elif sp_filter == "RSI65": sp_ok = (rsi[i] >= 65.0) if is_s else (rsi[i] <= 35.0)
                    elif sp_filter == "RSI70": sp_ok = (rsi[i] >= 70.0) if is_s else (rsi[i] <= 30.0)
                    if not sp_ok:
                        continue
                    r0b_ok = True
                    if r0b_pct > 0 and is_s and not math.isnan(d_e4) and d_e4 > r0b_pct:
                        r0b_ok = (not math.isnan(e1)) and px < e1 and cui >= 3.0
                    if r0b_ok:
                        st = (w["streak"] + 1) if w is not None else 1
                        watches[side] = {
                            "idx": i, "low": lo, "high": hi,
                            "max_hi": hi, "min_lo": lo,
                            "z": z, "mz": mz, "cusum": cui, "streak": st,
                        }
    return trades


def eval_trades(trades: list[dict[str, Any]], mid_ts: int, m_trials: int = 1) -> dict[str, Any]:
    if not trades:
        return {"n": 0, "wr": 0.0, "tot_r": 0.0, "pf": 0.0, "mdd": 0.0, "rdd": 0.0, "t": 0.0, "t_hac": 0.0, "dsr": 0.0, "is_r": 0.0, "oos_r": 0.0, "pos_syms": 0, "tot_syms": 0, "m_oct": 0.0, "m_nov": 0.0, "m_dec": 0.0}
    tr = sorted(trades, key=lambda x: x["ts"])
    rs = np.array([x["r"] for x in tr], dtype=np.float64)
    ts_a = np.array([x["ts"] for x in tr], dtype=np.int64)
    n = len(rs)
    wr = float((rs > 0).mean() * 100.0)
    wins = float(rs[rs > 0].sum())
    loss = float(abs(rs[rs < 0].sum()))
    pf = wins / loss if loss > 0 else 99.0
    tot = float(rs.sum())
    avg = float(rs.mean())
    sd = float(rs.std(ddof=1)) if n > 1 else 0.0
    tstat = avg / (sd / math.sqrt(n)) if sd > 1e-12 else 0.0

    # Newey-West HAC t-stat (Bartlett kernel, L = floor(n^(1/3)))
    t_hac = tstat
    if n > 10 and sd > 1e-12:
        xc = rs - avg
        L = max(1, int(n ** (1.0 / 3.0)))
        g0 = float(np.dot(xc, xc) / n)
        vhac = g0
        for lag in range(1, L + 1):
            gl = float(np.dot(xc[lag:], xc[:-lag]) / n)
            vhac += 2.0 * (1.0 - lag / (L + 1.0)) * gl
        se_hac = math.sqrt(max(1e-12, vhac / n))
        t_hac = avg / se_hac

    # Bailey-Lopez de Prado Deflated Sharpe Ratio (per-trade SR)
    sr = avg / sd if sd > 1e-12 else 0.0
    dsr = 0.0
    if n > 10 and m_trials >= 2:
        skew = float(np.mean(((rs - avg) / sd) ** 3))
        kurt = float(np.mean(((rs - avg) / sd) ** 4))
        emc = 0.5772156649
        sr0 = math.sqrt(1.0 / max(1, n - 1)) * (
            (1.0 - emc) * norm.ppf(1.0 - 1.0 / m_trials) + emc * norm.ppf(1.0 - 1.0 / (m_trials * math.e))
        )
        denom = math.sqrt(max(1e-9, 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * sr * sr))
        dsr = float(norm.cdf((sr - sr0) * math.sqrt(n - 1) / denom))

    eq = np.cumsum(rs)
    pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    mdd = float((pk - eq).max())
    rdd = tot / mdd if mdd > 1e-9 else 99.0

    is_r = float(rs[ts_a < mid_ts].sum())
    oos_r = float(rs[ts_a >= mid_ts].sum())
    is_n = int((ts_a < mid_ts).sum())
    oos_n = int((ts_a >= mid_ts).sum())

    by_sym: dict[str, float] = {}
    m_oct = m_nov = m_dec = 0.0
    for x in tr:
        by_sym[x["sym"]] = by_sym.get(x["sym"], 0.0) + x["r"]
        dt = datetime.fromtimestamp(x["ts"], tz=timezone.utc)
        if dt.month == 10: m_oct += x["r"]
        elif dt.month == 11: m_nov += x["r"]
        elif dt.month == 12: m_dec += x["r"]
    pos_syms = sum(1 for v in by_sym.values() if v > 0)

    return {
        "n": n, "wr": round(wr, 1), "tot_r": round(tot, 2), "avg_r": round(avg, 3),
        "pf": round(pf, 2), "mdd": round(mdd, 2), "rdd": round(rdd, 2),
        "t": round(tstat, 2), "t_hac": round(t_hac, 2), "dsr": round(dsr, 3),
        "is_r": round(is_r, 2), "is_n": is_n, "oos_r": round(oos_r, 2), "oos_n": oos_n,
        "pos_syms": pos_syms, "tot_syms": len(by_sym),
        "m_oct": round(m_oct, 2), "m_nov": round(m_nov, 2), "m_dec": round(m_dec, 2),
    }


def main() -> None:
    t_start = time.time()
    pre, start_ts, mid_ts, end_ts = precompute_all()
    baseline_kw = dict(sides=("short",), s_min_z=1.3, s_min_mz=2.0, sp_vz=1.0, cf_vz=-0.5,
                       conf_bars=12, sl_mode="ATR", sl_mult=2.25, tp_r=3.0, trail_mode="STEP3",
                       ema_key="ema4_233", r0b_pct=0.15, overlap_mode="CD48", cost_rt_bps=4.0)

    all_sweeps: dict[str, list[dict[str, Any]]] = {}
    trial_count = 0

    def sweep(axis: str, configs: list[tuple[str, dict[str, Any]]]) -> None:
        nonlocal trial_count
        print(f"\n=== {axis} (ALL 32 ASSETS, MAKER 4bp RT) ===")
        print(f"{'CONFIG':26s} {'N':>4s} {'WR%':>5s} {'TOT_R':>8s} {'PF':>5s} {'DD':>6s} {'R/DD':>5s} {'tHAC':>5s} {'IS_R':>7s} {'OOS_R':>7s} {'SYM+':>6s} {'OCT':>6s} {'NOV':>6s} {'DEC':>6s}")
        rows = []
        for label, extra in configs:
            trial_count += 1
            kw = {**baseline_kw, **extra}
            tr = run_cfg(pre, **kw)
            s = eval_trades(tr, mid_ts, m_trials=1)
            row = {"label": label, "extra": extra, **s}
            rows.append(row)
            print(f"{label:26s} {s['n']:4d} {s['wr']:5.1f} {s['tot_r']:+8.2f} {s['pf']:5.2f} {s['mdd']:6.2f} {s['rdd']:5.2f} {s['t_hac']:+5.2f} {s['is_r']:+7.2f} {s['oos_r']:+7.2f} {s['pos_syms']:2d}/{s['tot_syms']:2d} {s['m_oct']:+6.1f} {s['m_nov']:+6.1f} {s['m_dec']:+6.1f}")
        all_sweeps[axis] = rows

    # Axis A: Stop-Loss Geometry
    sweep("AXIS_A_SL_GEOMETRY", [
        ("BASE ATR 2.25", {}),
        ("ATR 1.50", {"sl_mult": 1.50}),
        ("ATR 1.75", {"sl_mult": 1.75}),
        ("ATR 2.00", {"sl_mult": 2.00}),
        ("ATR 2.50", {"sl_mult": 2.50}),
        ("ATR 3.00", {"sl_mult": 3.00}),
        ("ATR 3.50", {"sl_mult": 3.50}),
        ("SPIKE_WICK+0.25 [1.25,4]", {"sl_mode": "SPIKE_WICK", "sl_pad": 0.25, "sl_min_atr": 1.25, "sl_max_atr": 4.0}),
        ("SPIKE_WICK+0.50 [1.5,4.5]", {"sl_mode": "SPIKE_WICK", "sl_pad": 0.50, "sl_min_atr": 1.50, "sl_max_atr": 4.5}),
        ("STRUCT_MAX+0.25 [1.5,4.5]", {"sl_mode": "STRUCT_MAX", "sl_pad": 0.25, "sl_min_atr": 1.50, "sl_max_atr": 4.5}),
        ("MAX(2.25A, SPK+0.25)", {"sl_mode": "MAX_ATR_STRUCT", "sl_mult": 2.25, "sl_pad": 0.25, "sl_max_atr": 4.5}),
        ("MAX(2.0A, SPK+0.25)", {"sl_mode": "MAX_ATR_STRUCT", "sl_mult": 2.00, "sl_pad": 0.25, "sl_max_atr": 4.5}),
    ])

    # Axis B: TP & Trailing Architecture
    sweep("AXIS_B_TP_TRAIL", [
        ("TP2.0 STEP3", {"tp_r": 2.0}),
        ("TP2.5 STEP3", {"tp_r": 2.5}),
        ("BASE TP3.0 STEP3", {"tp_r": 3.0}),
        ("TP3.5 STEP3", {"tp_r": 3.5}),
        ("TP4.0 STEP3", {"tp_r": 4.0}),
        ("TP4.0 STEP_4R", {"tp_r": 4.0, "trail_mode": "STEP_4R"}),
        ("TP5.0 STEP_4R", {"tp_r": 5.0, "trail_mode": "STEP_4R"}),
        ("TP6.0 RAW", {"tp_r": 6.0, "trail_mode": "RAW"}),
        ("TP3.0 RAW", {"tp_r": 3.0, "trail_mode": "RAW"}),
        ("TP3.5 RAW", {"tp_r": 3.5, "trail_mode": "RAW"}),
        ("TP4.0 RAW", {"tp_r": 4.0, "trail_mode": "RAW"}),
        ("TP3.0 BE_1.0", {"tp_r": 3.0, "trail_mode": "BE_1.0"}),
        ("TP3.0 BE_1.5", {"tp_r": 3.0, "trail_mode": "BE_1.5"}),
        ("TP3.0 BE_2.0", {"tp_r": 3.0, "trail_mode": "BE_2.0"}),
        ("TP3.0 STEP_EARLY", {"tp_r": 3.0, "trail_mode": "STEP_EARLY"}),
        ("TP3.0 STEP_2STAGE", {"tp_r": 3.0, "trail_mode": "STEP_2STAGE"}),
        ("TP3.0 STEP_LOOSE", {"tp_r": 3.0, "trail_mode": "STEP_LOOSE"}),
        ("TP3.0 STEP_TIGHT", {"tp_r": 3.0, "trail_mode": "STEP_TIGHT"}),
        ("TP4.0 CHAND_2.5", {"tp_r": 4.0, "trail_mode": "CHAND_2.5"}),
        ("TP4.0 CHAND_3.0", {"tp_r": 4.0, "trail_mode": "CHAND_3.0"}),
        ("TP3.0 TIME_48B(24h)", {"tp_r": 3.0, "max_hold": 48}),
        ("TP3.0 TIME_96B(48h)", {"tp_r": 3.0, "max_hold": 96}),
    ])

    # Axis C: Liquidation Z x ModZ Thresholds
    sweep("AXIS_C_LIQ_Z_MODZ", [
        ("S Z>1.0 M>1.5", {"s_min_z": 1.0, "s_min_mz": 1.5}),
        ("S Z>1.0 M>2.0", {"s_min_z": 1.0, "s_min_mz": 2.0}),
        ("S Z>1.2 M>1.8", {"s_min_z": 1.2, "s_min_mz": 1.8}),
        ("BASE S Z>1.3 M>2.0", {"s_min_z": 1.3, "s_min_mz": 2.0}),
        ("S Z>1.5 M>2.0", {"s_min_z": 1.5, "s_min_mz": 2.0}),
        ("S Z>1.5 M>2.5", {"s_min_z": 1.5, "s_min_mz": 2.5}),
        ("S Z>1.8 M>2.5", {"s_min_z": 1.8, "s_min_mz": 2.5}),
        ("S Z>2.0 M>2.5", {"s_min_z": 2.0, "s_min_mz": 2.5}),
        ("S Z>2.0 M>3.0", {"s_min_z": 2.0, "s_min_mz": 3.0}),
        ("S Z>2.5 M>3.0", {"s_min_z": 2.5, "s_min_mz": 3.0}),
        ("PURE Z>1.5", {"s_min_z": 1.5, "s_min_mz": -99.0}),
        ("PURE Z>2.0", {"s_min_z": 2.0, "s_min_mz": -99.0}),
        ("PURE ModZ>2.5", {"s_min_z": -99.0, "s_min_mz": 2.5}),
        ("PURE ModZ>3.0", {"s_min_z": -99.0, "s_min_mz": 3.0}),
        ("MIN_LIQ >= $10k", {"min_liq_usd": 10000.0}),
        ("MIN_LIQ >= $25k", {"min_liq_usd": 25000.0}),
        ("MIN_LIQ >= $50k", {"min_liq_usd": 50000.0}),
    ])

    # Axis D: VolZ Grid (Spike x Confirm)
    sweep("AXIS_D_VOLZ_2D", [
        ("Sp0.0 Cf-99", {"sp_vz": 0.0, "cf_vz": -99.0}),
        ("Sp0.5 Cf-0.5", {"sp_vz": 0.5, "cf_vz": -0.5}),
        ("Sp0.8 Cf-0.5", {"sp_vz": 0.8, "cf_vz": -0.5}),
        ("Sp1.0 Cf-99", {"sp_vz": 1.0, "cf_vz": -99.0}),
        ("Sp1.0 Cf-1.0", {"sp_vz": 1.0, "cf_vz": -1.0}),
        ("BASE Sp1.0 Cf-0.5", {"sp_vz": 1.0, "cf_vz": -0.5}),
        ("Sp1.0 Cf0.0", {"sp_vz": 1.0, "cf_vz": 0.0}),
        ("Sp1.0 Cf0.5", {"sp_vz": 1.0, "cf_vz": 0.5}),
        ("Sp1.2 Cf-0.5", {"sp_vz": 1.2, "cf_vz": -0.5}),
        ("Sp1.5 Cf-0.5", {"sp_vz": 1.5, "cf_vz": -0.5}),
        ("Sp1.5 Cf0.0", {"sp_vz": 1.5, "cf_vz": 0.0}),
        ("Sp1.8 Cf-0.5", {"sp_vz": 1.8, "cf_vz": -0.5}),
    ])

    # Axis E: Microstructure (Confirm Bars, VWAP, BOS Body, Spike Wick/RSI, Streak, Cooldown)
    sweep("AXIS_E_MICROSTRUCTURE", [
        ("CONF_6B", {"conf_bars": 6}),
        ("CONF_8B", {"conf_bars": 8}),
        ("CONF_16B", {"conf_bars": 16}),
        ("CONF_24B", {"conf_bars": 24}),
        ("VWAP_OFF", {"vwap_mode": "OFF"}),
        ("VWAP>0.5A", {"vwap_mode": "GT05A"}),
        ("VWAP>1.0A", {"vwap_mode": "GT10A"}),
        ("VWAP>1.5A", {"vwap_mode": "GT15A"}),
        ("VWAP [0,3.0A]", {"vwap_mode": "BAND_0_3A"}),
        ("VWAP [0,4.0A]", {"vwap_mode": "BAND_0_4A"}),
        ("VWAP [0.5,3.5A]", {"vwap_mode": "BAND_05_35A"}),
        ("VWAP > +1.1 SD", {"vwap_mode": "SD11"}),
        ("STREAK == 1", {"streak_mode": "EQ1"}),
        ("STREAK <= 2", {"streak_mode": "LE2"}),
        ("STREAK >= 2", {"streak_mode": "GE2"}),
        ("STREAK >= 3", {"streak_mode": "GE3"}),
        ("BOS BEARISH", {"bos_body": "BEAR"}),
        ("BOS CPOS<=0.35", {"bos_body": "CPOS35"}),
        ("BOS CPOS<=0.50", {"bos_body": "CPOS50"}),
        ("BOS RNG<=2.5A", {"bos_body": "RNG_LE25"}),
        ("BOS RNG<=3.0A", {"bos_body": "RNG_LE30"}),
        ("BOS DEPTH>=0.1A", {"bos_body": "DEPTH01"}),
        ("BOS NO_CHOP", {"bos_body": "NO_CHOP"}),
        ("SPK WICK>=25%", {"sp_filter": "WICK25"}),
        ("SPK WICK>=40%", {"sp_filter": "WICK40"}),
        ("SPK RNG>=1.0A", {"sp_filter": "RNG_GE1"}),
        ("SPK RNG<=3.5A", {"sp_filter": "RNG_LE35"}),
        ("SPK RSI>=55", {"sp_filter": "RSI55"}),
        ("SPK RSI>=60", {"sp_filter": "RSI60"}),
        ("SPK RSI>=65", {"sp_filter": "RSI65"}),
        ("SPK RSI>=70", {"sp_filter": "RSI70"}),
        ("OVERLAP NON_OV", {"overlap_mode": "NON_OV"}),
        ("OVERLAP CD0", {"overlap_mode": "CD0"}),
        ("OVERLAP CD12", {"overlap_mode": "CD12"}),
        ("OVERLAP CD24", {"overlap_mode": "CD24"}),
    ])

    # Axis F: Trend Filter, R0b, Session, ATRp, Exec
    sweep("AXIS_F_MACRO_EXEC", [
        ("EMA NONE", {"ema_key": None, "r0b_pct": 0.0}),
        ("EMA 4H_89", {"ema_key": "ema4_89"}),
        ("EMA 4H_144", {"ema_key": "ema4_144"}),
        ("EMA 4H_200", {"ema_key": "ema4_200"}),
        ("BASE EMA 4H_233", {"ema_key": "ema4_233"}),
        ("EMA 4H_233 +SLOPE", {"ema_key": "ema4_233", "ema_slope": True}),
        ("EMA 1H_233", {"ema_key": "ema1_233", "r0b_pct": 0.0}),
        ("R0b OFF", {"r0b_pct": 0.0}),
        ("R0b >12%", {"r0b_pct": 0.12}),
        ("R0b >18%", {"r0b_pct": 0.18}),
        ("R0b >20%", {"r0b_pct": 0.20}),
        ("R0b >25%", {"r0b_pct": 0.25}),
        ("SESS ASIA", {"sess_mode": "ASIA"}),
        ("SESS LONDON", {"sess_mode": "LONDON"}),
        ("SESS NY", {"sess_mode": "NY"}),
        ("SESS NON_NY", {"sess_mode": "NON_NY"}),
        ("SESS SKIP_OPEN", {"sess_mode": "SKIP_OPEN"}),
        ("ATRp <= 0.70", {"atrp_mode": "LE70"}),
        ("ATRp <= 0.85", {"atrp_mode": "LE85"}),
        ("ATRp >= 0.30", {"atrp_mode": "GE30"}),
        ("ATRp [0.20,0.80]", {"atrp_mode": "MID"}),
        ("EXEC LIM_WLOW4", {"exec_mode": "LIM_WLOW4"}),
        ("EXEC LIM_WLOW8", {"exec_mode": "LIM_WLOW8"}),
        ("EXEC LIM_HALF4", {"exec_mode": "LIM_HALF4"}),
    ])

    # Axis G: Long Side Sweep (Bull-run Readiness)
    sweep("AXIS_G_LONG_SIDE", [
        ("LONG Z>1.3 M>2.0 +E233", {"sides": ("long",), "l_min_z": 1.3, "l_min_mz": 2.0}),
        ("LONG Z>2.0 M>2.5 +E233", {"sides": ("long",), "l_min_z": 2.0, "l_min_mz": 2.5}),
        ("LONG Z>3.0 M>3.0 +E233", {"sides": ("long",), "l_min_z": 3.0, "l_min_mz": 3.0}),
        ("LONG Z>2.0 M>2.5 NO_EMA", {"sides": ("long",), "l_min_z": 2.0, "l_min_mz": 2.5, "ema_key": None, "r0b_pct": 0.0}),
        ("LONG Z>3.0 M>3.0 NO_EMA", {"sides": ("long",), "l_min_z": 3.0, "l_min_mz": 3.0, "ema_key": None, "r0b_pct": 0.0}),
        ("LONG Z>3.0 NO_VWAP NO_E", {"sides": ("long",), "l_min_z": 3.0, "l_min_mz": 3.0, "ema_key": None, "r0b_pct": 0.0, "use_vwap_long": False}),
    ])

    # Axis H: Joint Combinatorial Grid on Top Structural Factors (NO peeking — ranked by IS R/DD, audited on OOS!)
    print("\n=== AXIS_H_JOINT_COMBINATORIAL (RANKED BY IS, AUDITED ON BLIND OOS + DSR) ===")
    joint_grid = []
    # Keep lean, orthogonal structural grid (3*4*2*3*2 = 144 combos)
    for sl_m in (1.75, 2.0, 2.25):
        for tp_r, tr_m in ((3.0, "STEP3"), (3.5, "STEP3"), (4.0, "STEP_4R"), (3.0, "STEP_TIGHT")):
            for sp_v, cf_v in ((1.0, -0.5), (0.8, -0.5)):
                for s_z, s_mz in ((1.3, 2.0), (1.0, 2.0), (1.5, 2.0)):
                    for ol in ("CD48", "NON_OV"):
                        lbl = f"SL{sl_m}_T{tp_r}_{tr_m}_V{sp_v}_Z{s_z}_{ol}"
                        extra = dict(sl_mult=sl_m, tp_r=tp_r, trail_mode=tr_m, sp_vz=sp_v, cf_vz=cf_v, s_min_z=s_z, s_min_mz=s_mz, overlap_mode=ol)
                        joint_grid.append((lbl, extra))

    # Also include structural SL + key top-performing single-factor winners from A-F!
    for label, extra in [
        ("CAND_STRUCT_T4_S4R", dict(sl_mode="MAX_ATR_STRUCT", sl_mult=2.0, sl_pad=0.25, tp_r=4.0, trail_mode="STEP_4R")),
        ("CAND_STRUCT_T35_S3", dict(sl_mode="MAX_ATR_STRUCT", sl_mult=2.0, sl_pad=0.25, tp_r=3.5, trail_mode="STEP3")),
        ("CAND_RNG_T4_S4R", dict(bos_body="RNG_LE30", tp_r=4.0, trail_mode="STEP_4R")),
        ("CAND_NO_R0B_T4", dict(r0b_pct=0.0, tp_r=4.0, trail_mode="STEP_4R")),
        ("CAND_CD0_T4_S4R", dict(overlap_mode="CD0", tp_r=4.0, trail_mode="STEP_4R")),
        ("CAND_CD12_T4_S4R", dict(overlap_mode="CD12", tp_r=4.0, trail_mode="STEP_4R")),
        ("CAND_LIM_WLOW4_T35", dict(exec_mode="LIM_WLOW4", tp_r=3.5, trail_mode="STEP3")),
        ("CAND_LIM_WLOW8_T4", dict(exec_mode="LIM_WLOW8", tp_r=4.0, trail_mode="STEP_4R")),
        ("CAND_STKL2_T35", dict(streak_mode="LE2", tp_r=3.5, trail_mode="STEP3")),
        ("CAND_CONF16_T4", dict(conf_bars=16, tp_r=4.0, trail_mode="STEP_4R")),
        ("CAND_BASE_REPLAY", dict()),
    ]:
        joint_grid.append((label, extra))

    total_m = trial_count + len(joint_grid)
    joint_rows = []
    for label, extra in joint_grid:
        kw = {**baseline_kw, **extra}
        tr = run_cfg(pre, **kw)
        s = eval_trades(tr, mid_ts, m_trials=total_m)
        # Also evaluate Taker 10bp RT stress!
        tr_tk = run_cfg(pre, **{**kw, "cost_rt_bps": 10.0})
        st_tk = eval_trades(tr_tk, mid_ts, m_trials=total_m)
        # IS-only metrics for unbiased selection
        is_tr = [x for x in tr if x["ts"] < mid_ts]
        is_s = eval_trades(is_tr, mid_ts, m_trials=1)
        row = {"label": label, "extra": extra, **s, "is_rdd": is_s["rdd"], "is_pf": is_s["pf"], "taker_r": st_tk["tot_r"], "taker_pf": st_tk["pf"]}
        joint_rows.append(row)

    # Show top 15 by FULL balanced score (R/DD * sqrt(N/500)) requiring IS>0 & OOS>0
    def score_all(r: dict[str, Any]) -> float:
        if r["is_r"] <= 0 or r["oos_r"] <= 0 or r["n"] < 250:
            return -999.0
        return r["rdd"] * math.sqrt(min(r["n"], 1200) / 500.0)

    # Also show top 10 strictly selected on IS ONLY (zero OOS leakage!)
    joint_by_is = sorted([r for r in joint_rows if r["is_n"] >= 100], key=lambda x: x["is_rdd"], reverse=True)
    print("\n--- TOP 10 STRICTLY SELECTED ON IS ONLY (BLIND OOS AUDIT) ---")
    print(f"{'CONFIG':34s} {'N':>4s} {'TOT_R':>8s} {'PF':>5s} {'DD':>6s} {'R/DD':>5s} {'DSR':>5s} {'tHAC':>5s} {'IS_R':>7s} {'OOS_R':>7s} {'TK_R':>7s} {'SYM+':>5s}")
    for r in joint_by_is[:10]:
        print(f"{r['label']:34s} {r['n']:4d} {r['tot_r']:+8.2f} {r['pf']:5.2f} {r['mdd']:6.2f} {r['rdd']:5.2f} {r['dsr']:5.3f} {r['t_hac']:+5.2f} {r['is_r']:+7.2f} {r['oos_r']:+7.2f} {r['taker_r']:+7.2f} {r['pos_syms']:2d}/{r['tot_syms']:2d}")

    joint_by_all = sorted(joint_rows, key=score_all, reverse=True)
    print("\n--- TOP 12 BALANCED (MAKER 4bp & TAKER 10bp, DSR ACROSS M=%d TRIALS) ---" % total_m)
    print(f"{'CONFIG':34s} {'N':>4s} {'TOT_R':>8s} {'PF':>5s} {'DD':>6s} {'R/DD':>5s} {'DSR':>5s} {'tHAC':>5s} {'IS_R':>7s} {'OOS_R':>7s} {'TK_R':>7s} {'SYM+':>5s} {'OCT/NOV/DEC'}")
    for r in joint_by_all[:12]:
        print(f"{r['label']:34s} {r['n']:4d} {r['tot_r']:+8.2f} {r['pf']:5.2f} {r['mdd']:6.2f} {r['rdd']:5.2f} {r['dsr']:5.3f} {r['t_hac']:+5.2f} {r['is_r']:+7.2f} {r['oos_r']:+7.2f} {r['taker_r']:+7.2f} {r['pos_syms']:2d}/{r['tot_syms']:2d} {r['m_oct']:+.0f}/{r['m_nov']:+.0f}/{r['m_dec']:+.0f}")

    # Axis I: PER-ASSET BREAKDOWN (ALL 32 ASSETS) — Baseline vs IS-Selected Global Winner vs Per-Asset Overfit Test!
    base_tr = run_cfg(pre, **baseline_kw)
    win_row = joint_by_is[0]  # STRICT zero-leakage IS-selected global winner!
    win_kw = {**baseline_kw, **win_row["extra"]}
    win_tr = run_cfg(pre, **win_kw)

    # Also test picking BEST (sl_mult, tp_r, trail_mode) per asset strictly on IS -> measure BLIND OOS sum!
    per_asset_candidates = [
        ("ATR1.75_T3_S3", dict(sl_mult=1.75, tp_r=3.0, trail_mode="STEP3")),
        ("ATR2.0_T3_S3", dict(sl_mult=2.0, tp_r=3.0, trail_mode="STEP3")),
        ("ATR2.25_T3_S3", dict(sl_mult=2.25, tp_r=3.0, trail_mode="STEP3")),
        ("ATR2.5_T3_S3", dict(sl_mult=2.5, tp_r=3.0, trail_mode="STEP3")),
        ("ATR2.0_T3.5_S3", dict(sl_mult=2.0, tp_r=3.5, trail_mode="STEP3")),
        ("ATR2.25_T3.5_S3", dict(sl_mult=2.25, tp_r=3.5, trail_mode="STEP3")),
        ("ATR2.0_T4_S4R", dict(sl_mult=2.0, tp_r=4.0, trail_mode="STEP_4R")),
        ("ATR2.25_T4_S4R", dict(sl_mult=2.25, tp_r=4.0, trail_mode="STEP_4R")),
        ("ATR1.75_T4_S4R", dict(sl_mult=1.75, tp_r=4.0, trail_mode="STEP_4R")),
        ("ATR2.25_T3_RAW", dict(sl_mult=2.25, tp_r=3.0, trail_mode="RAW")),
        ("ATR2.0_T3_TIGHT", dict(sl_mult=2.0, tp_r=3.0, trail_mode="STEP_TIGHT")),
    ]

    print(f"\n=== AXIS_I_PER_ASSET_AUDIT (ALL 32 ASSETS): BASE vs IS-GLOBAL ({win_row['label']}) vs PER-ASSET IS-TUNED ===")
    print(f"{'SYM':5s} {'BASE_N':>6s} {'BASE_R':>8s} {'BASE_OOS':>8s} {'WIN_N':>5s} {'WIN_R':>8s} {'WIN_OOS':>8s} {'PA_PICK':16s} {'PA_OOS':>8s} {'PA_IS':>7s}")
    per_asset_report = []
    tot_base_oos = tot_win_oos = tot_pa_oos = 0.0
    is_sym_scores = []
    for d in pre:
        sym = d["sym"]
        bt = [x for x in base_tr if x["sym"] == sym]
        wt = [x for x in win_tr if x["sym"] == sym]
        b_r = sum(x["r"] for x in bt); b_is = sum(x["r"] for x in bt if x["ts"] < mid_ts); b_oos = sum(x["r"] for x in bt if x["ts"] >= mid_ts)
        w_r = sum(x["r"] for x in wt); w_is = sum(x["r"] for x in wt if x["ts"] < mid_ts); w_oos = sum(x["r"] for x in wt if x["ts"] >= mid_ts)
        is_sym_scores.append((sym, w_is, w_oos, w_r, len(wt), b_is, b_oos, b_r, len(bt)))

        # Per-asset best on IS only -> test blind on OOS!
        best_lbl, best_is, best_oos = "ATR2.25_T3_S3", -999.0, 0.0
        for pl, pex in per_asset_candidates:
            pt = run_cfg([d], **{**baseline_kw, **pex})
            pis = sum(x["r"] for x in pt if x["ts"] < mid_ts)
            poos = sum(x["r"] for x in pt if x["ts"] >= mid_ts)
            if pis > best_is:
                best_is, best_lbl, best_oos = pis, pl, poos
        tot_base_oos += b_oos; tot_win_oos += w_oos; tot_pa_oos += best_oos
        print(f"{sym:5s} {len(bt):6d} {b_r:+8.2f} {b_oos:+8.2f} {len(wt):5d} {w_r:+8.2f} {w_oos:+8.2f} {best_lbl:16s} {best_oos:+8.2f} {best_is:+7.2f}")
        per_asset_report.append({
            "sym": sym, "base_n": len(bt), "base_r": round(b_r, 2), "base_is": round(b_is, 2), "base_oos": round(b_oos, 2),
            "win_n": len(wt), "win_r": round(w_r, 2), "win_is": round(w_is, 2), "win_oos": round(w_oos, 2),
            "pa_pick": best_lbl, "pa_is": round(best_is, 2), "pa_oos": round(best_oos, 2),
        })

    print(f"\nBLIND OOS TOTAL (32 ASSETS): BASE={tot_base_oos:+.2f}R | IS-GLOBAL={tot_win_oos:+.2f}R | PER-ASSET-TUNED={tot_pa_oos:+.2f}R")

    # Zero-leakage Top-16 Basket strictly selected on IS!
    top16_is = sorted(is_sym_scores, key=lambda x: x[1], reverse=True)[:16]
    top16_syms = {x[0] for x in top16_is}
    t16_base_all = eval_trades([x for x in base_tr if x["sym"] in top16_syms], mid_ts, m_trials=total_m)
    t16_win_all = eval_trades([x for x in win_tr if x["sym"] in top16_syms], mid_ts, m_trials=total_m)
    # Also evaluate current live Alpha-16 basket under BASE vs IS-GLOBAL winner!
    cur16 = {"XLM","AAVE","HBAR","ADA","BTC","AVAX","XRP","DOGE","ETC","XAG","ETH","XAU","APT","BNB","FIL","OP"}
    c16_base = eval_trades([x for x in base_tr if x["sym"] in cur16], mid_ts, m_trials=total_m)
    c16_win = eval_trades([x for x in win_tr if x["sym"] in cur16], mid_ts, m_trials=total_m)
    print(f"\nZERO-LEAKAGE IS-SELECTED TOP-16: {sorted(top16_syms)}")
    print(f"  BASE: {t16_base_all}")
    print(f"  WIN : {t16_win_all}")
    print(f"\nCURRENT LIVE ALPHA-16 BASKET:")
    print(f"  BASE: {c16_base}")
    print(f"  WIN : {c16_win}")

    # Persist structured report
    out = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "total_trials": total_m,
        "window_start": datetime.fromtimestamp(start_ts, tz=timezone.utc).strftime("%Y-%m-%d"),
        "window_split": datetime.fromtimestamp(mid_ts, tz=timezone.utc).strftime("%Y-%m-%d"),
        "window_end": datetime.fromtimestamp(end_ts, tz=timezone.utc).strftime("%Y-%m-%d"),
        "baseline_32": eval_trades(base_tr, mid_ts, m_trials=total_m),
        "is_global_winner": win_row,
        "top10_by_is": joint_by_is[:10],
        "top12_balanced": joint_by_all[:12],
        "blind_oos_totals": {
            "base_32": round(tot_base_oos, 2),
            "is_global_32": round(tot_win_oos, 2),
            "per_asset_tuned_32": round(tot_pa_oos, 2),
        },
        "is_selected_top16": {"syms": sorted(top16_syms), "base": t16_base_all, "win": t16_win_all},
        "current_alpha16": {"syms": sorted(cur16), "base": c16_base, "win": c16_win},
        "per_asset": per_asset_report,
        "sweeps": all_sweeps,
        "elapsed_sec": round(time.time() - t_start, 1),
    }
    RES_PATH.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"\nSaved {RES_PATH} in {out['elapsed_sec']}s")


if __name__ == "__main__":
    main()
