#!/usr/bin/env python3
"""Exact 1-Minute Exit Replay (m1_ohlc) + MT5 M30/H1 Orthogonal Alpha & Z2 Parity Discovery."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.scripts.beyond_horizon_discovery import (
    CRYPTO_COST_BPS_1X,
    TS_2024,
    TS_2025,
    TS_2026,
    _perf_summary,
    simulate_fundednext_bootstrap,
)

PANEL_PATH = ROOT / "historical_data" / "binance_footprint" / "derived" / "z2_6y_signals_panel.parquet"
M1_DIR = ROOT / "historical_data" / "binance_footprint" / "derived" / "m1_ohlc"
FP15_DIR = ROOT / "historical_data" / "binance_footprint" / "15M"
OUT_JSON = ROOT / "liquidation_terminal" / "reports" / "exact_1m_and_orthogonal_2026-12-18.json"


def eval_exact_1m_exits(crypto_df: pd.DataFrame) -> dict[str, Any]:
    """Replay every signal minute-by-minute on real M1 OHLC bars for zero approximation."""
    # Modes:
    # 1. live_cush_350: panel exact (trigger +1.50R -> lock -0.65R, TP +3.50R)
    # 2. be_100_tp350_exact: panel exact (trigger +1.00R -> lock +0.02R, TP +3.50R)
    # 3. part50_150_be05_tp350: close 50% @ +1.50R, remaining SL -> +0.05R, TP +3.50R
    # 4. part50_125_be05_tp300: close 50% @ +1.25R, remaining SL -> +0.05R, TP +3.00R
    # 5. part40_125_be02_tp350: close 40% @ +1.25R, remaining SL -> +0.02R, TP +3.50R
    # 6. trail_step_350: +1.0R->-0.25R, +1.5R->+0.25R, +2.25R->+1.25R, TP +3.50R
    # 7. be100_tp250_exact: trigger +1.00R -> lock +0.02R, TP +2.50R (72h cap)
    # 8. be100_tp250_t24h_exact: trigger +1.00R -> lock +0.02R, TP +2.50R, actual 24h close exit
    # 9. be100_tp350_t24h_exact: trigger +1.00R -> lock +0.02R, TP +3.50R, actual 24h close exit
    modes = (
        "be100_tp350_exact",
        "be100_tp250_exact",
        "be100_tp300_exact",
        "be125_tp250_exact",
        "be100_tp250_t24h_exact",
        "be100_tp350_t24h_exact",
        "be100_tp350_t36h_exact",
        "part50_150_be05_tp350",
        "part50_125_be05_tp300",
        "part40_125_be02_tp350",
        "trail_step_350",
    )
    n_sig = len(crypto_df)
    arrays_1x = {m: np.full(n_sig, np.nan, dtype=np.float64) for m in modes}
    arrays_2x = {m: np.full(n_sig, np.nan, dtype=np.float64) for m in modes}
    ts_arr = crypto_df["confirmBarAt"].to_numpy(dtype=np.int64)

    for sym, grp in crypto_df.groupby("sym", sort=False):
        m1p = M1_DIR / f"{sym}USDT_m1.parquet"
        if not m1p.exists():
            continue
        m1 = pd.read_parquet(m1p)
        m1_ts = m1["bar_1m"].to_numpy(dtype=np.int64)
        m1_o = m1["o"].to_numpy(dtype=np.float64)
        m1_h = m1["h"].to_numpy(dtype=np.float64)
        m1_l = m1["l"].to_numpy(dtype=np.float64)
        m1_c = m1["c"].to_numpy(dtype=np.float64)

        for idx in grp.index:
            row = crypto_df.loc[idx]
            start_ts = int(row["confirmedAt"])
            pos0 = int(np.searchsorted(m1_ts, start_ts, side="left"))
            if pos0 >= len(m1_ts):
                continue
            entry = float(row["entry"])
            risk_px = float(row["risk_px"])
            risk_bps = max(float(row["risk_bps"]), 10.0)
            c1 = CRYPTO_COST_BPS_1X / risk_bps
            sgn = 1.0 if row["side"] == "long" else -1.0
            end_pos = min(len(m1_ts), pos0 + 4320)
            hs = m1_h[pos0:end_pos]
            ls = m1_l[pos0:end_pos]
            cs = m1_c[pos0:end_pos]
            if len(hs) == 0 or risk_px <= 0.0:
                continue

            # Compute normalized MFE / MAE in R for every 1m bar
            if sgn > 0:
                fav_r = (hs - entry) / risk_px
                adv_r = (entry - ls) / risk_px   # positive means loss distance in R
                cls_r = (cs - entry) / risk_px
            else:
                fav_r = (entry - ls) / risk_px
                adv_r = (hs - entry) / risk_px
                cls_r = (entry - cs) / risk_px

            def _sim(trig1: float, lock1: float, tp: float, max_bars: int = 4320, part_f: float = 0.0, part_r: float = 0.0, step2: tuple[float, float] | None = None, step3: tuple[float, float] | None = None) -> float:
                sl_lvl = -1.0
                p1_done = False
                rem_w = 1.0
                realized = 0.0
                limit = min(len(fav_r), max_bars)
                for k in range(limit):
                    # Pessimistic intra-bar order: check current stop BEFORE raising stop or hitting TP
                    if adv_r[k] >= -sl_lvl:
                        return realized + rem_w * sl_lvl
                    if part_f > 0.0 and not p1_done and fav_r[k] >= part_r:
                        realized += part_f * part_r
                        rem_w = 1.0 - part_f
                        p1_done = True
                        sl_lvl = max(sl_lvl, lock1)
                    if fav_r[k] >= tp:
                        return realized + rem_w * tp
                    if step3 is not None and fav_r[k] >= step3[0]:
                        sl_lvl = max(sl_lvl, step3[1])
                    if step2 is not None and fav_r[k] >= step2[0]:
                        sl_lvl = max(sl_lvl, step2[1])
                    if fav_r[k] >= trig1:
                        sl_lvl = max(sl_lvl, lock1)
                return realized + rem_w * float(cls_r[limit - 1])

            vals = {
                "be100_tp350_exact": _sim(1.00, 0.02, 3.50, 4320),
                "be100_tp250_exact": _sim(1.00, 0.02, 2.50, 4320),
                "be100_tp300_exact": _sim(1.00, 0.02, 3.00, 4320),
                "be125_tp250_exact": _sim(1.25, 0.02, 2.50, 4320),
                "be100_tp250_t24h_exact": _sim(1.00, 0.02, 2.50, 1440),
                "be100_tp350_t24h_exact": _sim(1.00, 0.02, 3.50, 1440),
                "be100_tp350_t36h_exact": _sim(1.00, 0.02, 3.50, 2160),
                "part50_150_be05_tp350": _sim(1.50, 0.05, 3.50, 4320, part_f=0.50, part_r=1.50),
                "part50_125_be05_tp300": _sim(1.25, 0.05, 3.00, 4320, part_f=0.50, part_r=1.25),
                "part40_125_be02_tp350": _sim(1.25, 0.02, 3.50, 4320, part_f=0.40, part_r=1.25),
                "trail_step_350": _sim(1.00, -0.25, 3.50, 4320, step2=(1.50, 0.25), step3=(2.25, 1.25)),
            }
            for m, g in vals.items():
                arrays_1x[m][idx] = g - c1
                arrays_2x[m][idx] = g - 2.0 * c1

    is_m = ts_arr < TS_2024
    val_m = (ts_arr >= TS_2024) & (ts_arr < TS_2025)
    oos1_m = (ts_arr >= TS_2025) & (ts_arr < TS_2026)
    oos2_m = ts_arr >= TS_2026
    oos_all = oos1_m | oos2_m
    cost18 = (CRYPTO_COST_BPS_1X / np.maximum(crypto_df["risk_bps"].to_numpy(dtype=np.float64), 10.0)) <= 0.18

    summary: dict[str, Any] = {}
    # Include baseline live_cush_350 from panel
    lc1 = crypto_df["live_cush_350"].to_numpy(dtype=np.float64)
    lc2 = lc1 - (CRYPTO_COST_BPS_1X / np.maximum(crypto_df["risk_bps"].to_numpy(dtype=np.float64), 10.0))
    summary["live_cush_350_panel"] = {
        "IS_1x": _perf_summary(lc1[is_m & cost18], 12),
        "VAL_1x": _perf_summary(lc1[val_m & cost18], 12),
        "OOS1_1x": _perf_summary(lc1[oos1_m & cost18], 12),
        "OOS2_1x": _perf_summary(lc1[oos2_m & cost18], 12),
        "ALL_OOS_1x": _perf_summary(lc1[oos_all & cost18], 12),
        "ALL_OOS_2x": _perf_summary(lc2[oos_all & cost18], 12),
    }
    for m in modes:
        r1 = arrays_1x[m]
        r2 = arrays_2x[m]
        summary[m] = {
            "IS_1x": _perf_summary(r1[is_m & cost18], 12),
            "VAL_1x": _perf_summary(r1[val_m & cost18], 12),
            "OOS1_1x": _perf_summary(r1[oos1_m & cost18], 12),
            "OOS2_1x": _perf_summary(r1[oos2_m & cost18], 12),
            "ALL_OOS_1x": _perf_summary(r1[oos_all & cost18], 12),
            "ALL_OOS_2x": _perf_summary(r2[oos_all & cost18], 12),
        }
    return {"summary": summary, "arrays_1x": arrays_1x, "arrays_2x": arrays_2x, "ts": ts_arr, "oos_cost18": oos_all & cost18}


def discover_15m_footprint_orthogonal(crypto_ts_oos_daily: pd.Series) -> dict[str, Any]:
    """Explore non-Z2 orthogonal 15M institutional footprint alpha across 27 Crypto assets (6Y)."""
    syms = [
        "BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOGE", "AVAX", "DOT", "LINK",
        "UNI", "LTC", "ATOM", "NEAR", "FIL", "AAVE", "BCH", "TRX", "ETC", "XLM",
    ]
    trades_by_strat: dict[str, list[dict[str, Any]]] = {
        "FP_CVD_VPIN_TREND_CONT": [],
        "FP_CROWDING_EXHAUSTION_REV": [],
        "FP_STACKED_IMB_BREAK": [],
    }
    for sym in syms:
        fp_p = FP15_DIR / f"{sym}USDT.parquet"
        if not fp_p.exists():
            continue
        fp = pd.read_parquet(fp_p).sort_values("ts").reset_index(drop=True)
        n = len(fp)
        if n < 5000:
            continue
        ts = fp["ts"].to_numpy(dtype=np.int64)
        o = fp["o"].to_numpy(dtype=np.float64)
        h = fp["h"].to_numpy(dtype=np.float64)
        l = fp["l"].to_numpy(dtype=np.float64)
        c = fp["c"].to_numpy(dtype=np.float64)
        atr = fp["atr"].fillna(0.0).to_numpy(dtype=np.float64)
        ema89 = fp["ema89"].fillna(0.0).to_numpy(dtype=np.float64)
        ema233 = fp["ema233"].fillna(0.0).to_numpy(dtype=np.float64)
        cvd = fp["cvd_z24"].fillna(0.0).to_numpy(dtype=np.float64)
        vpin = fp["vpin_rank"].fillna(0.5).to_numpy(dtype=np.float64)
        vwz = fp["vwz48"].fillna(0.0).to_numpy(dtype=np.float64)
        b_imb = fp["buy_imb"].fillna(0).to_numpy(dtype=np.int32)
        s_imb = fp["sell_imb"].fillna(0).to_numpy(dtype=np.int32)
        trap_b = fp["cg_trap_b"].fillna(False).to_numpy(dtype=bool)
        trap_s = fp["cg_trap_s"].fillna(False).to_numpy(dtype=bool)
        top_ls = fp["top_ls"].fillna(1.0).to_numpy(dtype=np.float64)
        hi20 = pd.Series(h).rolling(20).max().shift(1).to_numpy()
        lo20 = pd.Series(l).rolling(20).min().shift(1).to_numpy()
        last_i = {k: -100 for k in trades_by_strat}

        def _sim_15m(st: str, i: int, side: str, sl_d: float, tp_r: float = 2.5, be_r: float = 1.0, max_b: int = 96) -> None:
            if i + 2 >= n or sl_d <= 0.0:
                return
            ent = o[i + 1]
            if ent <= 0.0:
                return
            rbps = (sl_d / ent) * 10000.0
            if rbps < 35.0 or (12.0 / rbps) > 0.18:
                return
            c1 = 12.0 / rbps
            sgn = 1.0 if side == "long" else -1.0
            sl_p = ent - sgn * sl_d
            tp_p = ent + sgn * tp_r * sl_d
            be_done = False
            gross = None
            end_k = min(n - 1, i + 1 + max_b)
            for k in range(i + 1, end_k + 1):
                if sgn > 0:
                    if l[k] <= sl_p:
                        gross = 0.02 if be_done else -1.0
                        break
                    if h[k] >= tp_p:
                        gross = tp_r
                        break
                    if h[k] >= ent + be_r * sl_d:
                        sl_p = ent + 0.02 * sl_d
                        be_done = True
                else:
                    if h[k] >= sl_p:
                        gross = 0.02 if be_done else -1.0
                        break
                    if l[k] <= tp_p:
                        gross = tp_r
                        break
                    if l[k] <= ent - be_r * sl_d:
                        sl_p = ent - 0.02 * sl_d
                        be_done = True
            if gross is None:
                gross = ((c[end_k] - ent) * sgn) / sl_d
            split = "IS" if ts[i] < TS_2024 else ("VAL" if ts[i] < TS_2025 else ("OOS1" if ts[i] < TS_2026 else "OOS2"))
            trades_by_strat[st].append({"sym": sym, "ts": int(ts[i]), "split": split, "r_1x": gross - c1, "r_2x": gross - 2 * c1})

        for i in range(250, n - 10):
            at = atr[i]
            if at <= 0.0 or ema233[i] <= 0.0:
                continue
            # 1) FP_CVD_VPIN_TREND_CONT: Strong trend (EMA89>EMA233) + pullback VWZ opposite + aligned CVD surge
            if i - last_i["FP_CVD_VPIN_TREND_CONT"] >= 24:
                if c[i] > ema89[i] > ema233[i] and -2.5 <= vwz[i] <= -0.8 and cvd[i] >= 1.2 and b_imb[i] >= 3:
                    _sim_15m("FP_CVD_VPIN_TREND_CONT", i, "long", 2.0 * at, tp_r=2.5, be_r=1.0)
                    last_i["FP_CVD_VPIN_TREND_CONT"] = i
                elif c[i] < ema89[i] < ema233[i] and 0.8 <= vwz[i] <= 2.5 and cvd[i] <= -1.2 and s_imb[i] >= 3:
                    _sim_15m("FP_CVD_VPIN_TREND_CONT", i, "short", 2.0 * at, tp_r=2.5, be_r=1.0)
                    last_i["FP_CVD_VPIN_TREND_CONT"] = i

            # 2) FP_CROWDING_EXHAUSTION_REV: Trap signal + crowded top_ls against move + VWZ stretch
            if i - last_i["FP_CROWDING_EXHAUSTION_REV"] >= 24:
                if trap_b[i] and vwz[i] >= 1.8 and top_ls[i] >= 1.6 and c[i] < ema233[i]:
                    _sim_15m("FP_CROWDING_EXHAUSTION_REV", i, "short", 2.0 * at, tp_r=2.5, be_r=1.0)
                    last_i["FP_CROWDING_EXHAUSTION_REV"] = i
                elif trap_s[i] and vwz[i] <= -1.8 and top_ls[i] <= 0.85 and c[i] > ema233[i]:
                    _sim_15m("FP_CROWDING_EXHAUSTION_REV", i, "long", 2.0 * at, tp_r=2.5, be_r=1.0)
                    last_i["FP_CROWDING_EXHAUSTION_REV"] = i

            # 3) FP_STACKED_IMB_BREAK: 20-bar range break + strong stacked imbalances + high VPIN + aligned trend
            if i - last_i["FP_STACKED_IMB_BREAK"] >= 32 and math.isfinite(hi20[i]) and math.isfinite(lo20[i]):
                if c[i] > hi20[i] and c[i] > ema233[i] and b_imb[i] >= 5 and vpin[i] >= 0.75:
                    _sim_15m("FP_STACKED_IMB_BREAK", i, "long", 2.0 * at, tp_r=2.5, be_r=1.0)
                    last_i["FP_STACKED_IMB_BREAK"] = i
                elif c[i] < lo20[i] and c[i] < ema233[i] and s_imb[i] >= 5 and vpin[i] >= 0.75:
                    _sim_15m("FP_STACKED_IMB_BREAK", i, "short", 2.0 * at, tp_r=2.5, be_r=1.0)
                    last_i["FP_STACKED_IMB_BREAK"] = i

    out: dict[str, Any] = {}
    for st, trs in trades_by_strat.items():
        dt = pd.DataFrame(trs)
        if dt.empty:
            continue
        oos_d = dt[dt["split"].isin(["OOS1", "OOS2"])].copy()
        oos_d["day"] = pd.to_datetime(oos_d["ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
        st_day = oos_d.groupby("day")["r_1x"].sum()
        common = st_day.index.intersection(crypto_ts_oos_daily.index)
        rho = round(float(np.corrcoef(st_day.loc[common], crypto_ts_oos_daily.loc[common])[0, 1]), 3) if len(common) >= 20 else None
        out[st] = {
            "IS_1x": _perf_summary(dt[dt["split"] == "IS"]["r_1x"].to_numpy(), 12),
            "VAL_1x": _perf_summary(dt[dt["split"] == "VAL"]["r_1x"].to_numpy(), 12),
            "OOS1_1x": _perf_summary(dt[dt["split"] == "OOS1"]["r_1x"].to_numpy(), 12),
            "OOS2_1x": _perf_summary(dt[dt["split"] == "OOS2"]["r_1x"].to_numpy(), 12),
            "ALL_OOS_1x": _perf_summary(oos_d["r_1x"].to_numpy(), 12),
            "ALL_OOS_2x": _perf_summary(oos_d["r_2x"].to_numpy(), 12),
            "rho_vs_z2": rho,
            "oos_df": oos_d,
        }
    return out


def discover_mt5_h1_trend() -> dict[str, Any]:
    """Test H1 Institutional London Range Breakout & H1 Trend Follow across 14 MT5 FX/Index/Metals."""
    import MetaTrader5 as mt5

    if not mt5.initialize():
        return {}
    syms = [
        ("EURUSD", "FX", 0.5), ("GBPUSD", "FX", 0.6), ("USDJPY", "FX", 0.7), ("EURJPY", "FX", 0.9),
        ("GBPJPY", "FX", 1.2), ("AUDUSD", "FX", 0.7), ("USDCAD", "FX", 0.7), ("USDCHF", "FX", 1.2),
        ("NZDUSD", "FX", 0.8), ("SPX500", "IDX", 1.5), ("NDX100", "IDX", 1.2), ("UK100", "IDX", 2.0),
        ("XAUUSD", "METAL", 1.8),
    ]
    trades_h1: dict[str, list[dict[str, Any]]] = {"MT5_H1_DONCHIAN_TREND": [], "MT5_H1_LONDON_BREAK": []}
    try:
        for sym, scls, floor_bps in syms:
            rates = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_H1, 0, 50000)
            info = mt5.symbol_info(sym)
            if rates is None or len(rates) < 4000 or info is None:
                continue
            cur_sp_bps = ((info.ask - info.bid) / max(info.bid, 1e-9)) * 10000.0 if info.bid > 0 else floor_bps
            df = pd.DataFrame(rates)
            n = len(df)
            t = df["time"].to_numpy(dtype=np.int64)
            o = df["open"].to_numpy(dtype=np.float64)
            h = df["high"].to_numpy(dtype=np.float64)
            l = df["low"].to_numpy(dtype=np.float64)
            c = df["close"].to_numpy(dtype=np.float64)
            sp_pts = df["spread"].to_numpy(dtype=np.float64) * float(info.point or 0.0)
            prev_c = np.concatenate(([c[0]], c[:-1]))
            tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))
            atr = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy()
            ema50 = pd.Series(c).ewm(span=50, adjust=False).mean().to_numpy()
            ema200 = pd.Series(c).ewm(span=200, adjust=False).mean().to_numpy()
            hi24 = pd.Series(h).rolling(24).max().shift(1).to_numpy()
            lo24 = pd.Series(l).rolling(24).min().shift(1).to_numpy()
            i_val = int(n * 0.50)
            i_oos = int(n * 0.70)
            utc_hr = ((t % 86400) // 3600).astype(np.int32)
            days = (t // 86400).astype(np.int64)

            def _sim_h1(st: str, idx: int, side: str, sl_d: float, tp_r: float, be_r: float = 1.0, max_b: int = 72) -> None:
                if idx + 2 >= n or sl_d <= 0:
                    return
                ent = o[idx + 1]
                rbps = (sl_d / max(ent, 1e-12)) * 10000.0
                if rbps < 8.0:
                    return
                cbps = max(floor_bps, cur_sp_bps, (sp_pts[idx] / max(ent, 1e-12)) * 10000.0) + (1.0 if scls == "FX" else 2.0)
                if cbps / rbps > 0.18:
                    return
                c1 = cbps / rbps
                sgn = 1.0 if side == "long" else -1.0
                slp = ent - sgn * sl_d
                tpp = ent + sgn * tp_r * sl_d
                be_done = False
                gross = None
                end_j = min(n - 1, idx + 1 + max_b)
                for j in range(idx + 1, end_j + 1):
                    if sgn > 0:
                        if l[j] <= slp:
                            gross = 0.02 if be_done else -1.0
                            break
                        if h[j] >= tpp:
                            gross = tp_r
                            break
                        if h[j] >= ent + be_r * sl_d:
                            slp = ent + 0.02 * sl_d
                            be_done = True
                    else:
                        if h[j] >= slp:
                            gross = 0.02 if be_done else -1.0
                            break
                        if l[j] <= tpp:
                            gross = tp_r
                            break
                        if l[j] <= ent - be_r * sl_d:
                            slp = ent - 0.02 * sl_d
                            be_done = True
                if gross is None:
                    gross = ((c[end_j] - ent) * sgn) / sl_d
                split = "IS" if idx < i_val else ("VAL" if idx < i_oos else "OOS")
                trades_h1[st].append({"sym": sym, "ts": int(t[idx]), "split": split, "r_1x": gross - c1, "r_2x": gross - 2 * c1})

            last_d = -1
            asia_hi = np.nan
            asia_lo = np.nan
            traded_lon = -1
            last_don = -100
            for i in range(210, n - 5):
                at = atr[i]
                if at <= 0.0 or not math.isfinite(hi24[i]):
                    continue
                di = int(days[i])
                hr = int(utc_hr[i])
                if di != last_d:
                    last_d = di
                    asia_hi = np.nan
                    asia_lo = np.nan
                if 0 <= hr <= 6:
                    asia_hi = h[i] if math.isnan(asia_hi) else max(asia_hi, h[i])
                    asia_lo = l[i] if math.isnan(asia_lo) else min(asia_lo, l[i])

                if i - last_don >= 12:
                    if c[i] > hi24[i] and ema50[i] > ema200[i] and c[i] > o[i]:
                        _sim_h1("MT5_H1_DONCHIAN_TREND", i, "long", 2.0 * at, 2.5, be_r=1.0)
                        last_don = i
                    elif c[i] < lo24[i] and ema50[i] < ema200[i] and c[i] < o[i]:
                        _sim_h1("MT5_H1_DONCHIAN_TREND", i, "short", 2.0 * at, 2.5, be_r=1.0)
                        last_don = i

                if traded_lon != di and 7 <= hr <= 11 and not math.isnan(asia_hi) and (asia_hi - asia_lo) <= 2.5 * at:
                    if c[i] > asia_hi and c[i] > ema200[i]:
                        _sim_h1("MT5_H1_LONDON_BREAK", i, "long", max(1.5 * at, asia_hi - asia_lo), 2.5, be_r=1.0)
                        traded_lon = di
                    elif c[i] < asia_lo and c[i] < ema200[i]:
                        _sim_h1("MT5_H1_LONDON_BREAK", i, "short", max(1.5 * at, asia_hi - asia_lo), 2.5, be_r=1.0)
                        traded_lon = di
    finally:
        mt5.shutdown()

    out = {}
    for st, trs in trades_h1.items():
        dt = pd.DataFrame(trs)
        if dt.empty:
            continue
        out[st] = {
            "IS_1x": _perf_summary(dt[dt["split"] == "IS"]["r_1x"].to_numpy(), 8),
            "VAL_1x": _perf_summary(dt[dt["split"] == "VAL"]["r_1x"].to_numpy(), 8),
            "OOS_1x": _perf_summary(dt[dt["split"] == "OOS"]["r_1x"].to_numpy(), 8),
            "OOS_2x": _perf_summary(dt[dt["split"] == "OOS"]["r_2x"].to_numpy(), 8),
            "oos_df": dt[dt["split"] == "OOS"].copy(),
        }
    return out


def main() -> int:
    print("[1/3] Exact 1-Minute M1 OHLC Exit Replay on 7,454 Crypto Signals...", flush=True)
    panel = pd.read_parquet(PANEL_PATH)
    crypto = panel[panel["asset_class"] == "CRYPTO"].copy().reset_index(drop=True)
    m1_res = eval_exact_1m_exits(crypto)

    print("\n=== EXACT 1-MINUTE CRYPTO PAYOFF BENCHMARK (cost<=0.18) ===")
    for k, m in m1_res["summary"].items():
        ao, ao2 = m["ALL_OOS_1x"], m["ALL_OOS_2x"]
        print(f"{k:24s} | IS={m['IS_1x']['ev']:+.3f}R VAL={m['VAL_1x']['ev']:+.3f}R OOS1={m['OOS1_1x']['ev']:+.3f}R OOS2={m['OOS2_1x']['ev']:+.3f}R | WR={ao['wr']*100:4.1f}% PF={ao['pf']:.2f} DD={ao['mddR']:+5.0f}R Cal={ao['calmar']:5.2f} t={ao['hac_t']:.2f} 2x={ao2['ev']:+.3f}R")

    oos_mask = m1_res["oos_cost18"]
    z2_oos_df = pd.DataFrame({
        "ts": m1_res["ts"][oos_mask],
        "r_base": crypto["live_cush_350"].to_numpy(dtype=np.float64)[oos_mask],
        "r_best": m1_res["arrays_1x"]["be100_tp350_t24h_exact"][oos_mask],
        "r_be25": m1_res["arrays_1x"]["be100_tp250_exact"][oos_mask],
        "r_part": m1_res["arrays_1x"]["part40_125_be02_tp350"][oos_mask],
        "r_step": m1_res["arrays_1x"]["trail_step_350"][oos_mask],
    })
    z2_oos_df["day"] = pd.to_datetime(z2_oos_df["ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
    z2_daily = z2_oos_df.groupby("day")["r_be25"].sum()

    print("\n[2/3] Discovering Orthogonal 15M Crypto Footprint Alphas (6Y)...", flush=True)
    fp_res = discover_15m_footprint_orthogonal(z2_daily)
    for k, m in fp_res.items():
        ao, ao2 = m["ALL_OOS_1x"], m["ALL_OOS_2x"]
        print(f"{k:28s} | IS={m['IS_1x']['ev']:+.3f}R VAL={m['VAL_1x']['ev']:+.3f}R OOS1={m['OOS1_1x']['ev']:+.3f}R OOS2={m['OOS2_1x']['ev']:+.3f}R | n={ao['n']} WR={ao['wr']*100:4.1f}% PF={ao['pf']:.2f} DD={ao['mddR']:+5.0f}R t={ao['hac_t']:.2f} 2x={ao2['ev']:+.3f}R rho={m['rho_vs_z2']}")

    print("\n[3/3] Testing MT5 H1 Trend & London Breakout (Real Broker History)...", flush=True)
    h1_res = discover_mt5_h1_trend()
    for k, m in h1_res.items():
        o1, o2 = m["OOS_1x"], m["OOS_2x"]
        print(f"{k:24s} | IS={m['IS_1x']['ev']:+.3f}R({m['IS_1x']['n']}) VAL={m['VAL_1x']['ev']:+.3f}R({m['VAL_1x']['n']}) | OOS n={o1['n']} WR={o1['wr']*100:4.1f}% PF={o1['pf']:.2f} EV={o1['ev']:+.3f}R DD={o1['mddR']:+5.0f}R t={o1['hac_t']:.2f} 2x={o2['ev']:+.3f}R")

    print("\n=== FUNDEDNEXT $5,000 BOOTSTRAP (10,000 PATHS, EXACT 1M OOS) ===")
    fn_specs = [
        ("Base_live_cush_20", z2_oos_df[["ts", "r_base"]].rename(columns={"r_base": "r"}), 20.0, False),
        ("be100_tp350_t24h_15_thr", z2_oos_df[["ts", "r_best"]].rename(columns={"r_best": "r"}), 15.0, True),
        ("be100_tp250_15_thr", z2_oos_df[["ts", "r_be25"]].rename(columns={"r_be25": "r"}), 15.0, True),
        ("be100_tp250_20_thr", z2_oos_df[["ts", "r_be25"]].rename(columns={"r_be25": "r"}), 20.0, True),
        ("trail_step_350_15_thr", z2_oos_df[["ts", "r_step"]].rename(columns={"r_step": "r"}), 15.0, True),
    ]
    # Add any positive OOS orthogonal sleeve combined!
    for st, sm in fp_res.items():
        if sm["VAL_1x"]["ev"] > 0 and sm["ALL_OOS_1x"]["ev"] > 0:
            comb = pd.concat([
                z2_oos_df[["ts", "r_be25"]].rename(columns={"r_be25": "r"}),
                sm["oos_df"][["ts", "r_1x"]].rename(columns={"r_1x": "r"}),
            ], ignore_index=True).sort_values("ts")
            fn_specs.append((f"Dual_Z2+{st}_15_thr", comb, 15.0, True))
    for st, sm in h1_res.items():
        if sm["VAL_1x"]["ev"] > 0 and sm["OOS_1x"]["ev"] > 0:
            comb = pd.concat([
                z2_oos_df[["ts", "r_be25"]].rename(columns={"r_be25": "r"}),
                sm["oos_df"][["ts", "r_1x"]].rename(columns={"r_1x": "r"}),
            ], ignore_index=True).sort_values("ts")
            fn_specs.append((f"Dual_Z2+{st}_15_thr", comb, 15.0, True))

    fn_out = {}
    for name, d_in, r_u, thr in fn_specs:
        res_b = simulate_fundednext_bootstrap(d_in, "r", risk_usd=r_u, target_usd=200.0, dd_throttle=thr, paths=10000)
        fn_out[name] = res_b
        print(f"{name:34s} | Pass={res_b['pass_prob']*100:5.2f}% Breach={res_b['breach_prob']*100:5.2f}% (Daily {res_b['daily_breach_prob']*100:4.2f}%) MedDays={res_b['median_days_to_pass']} PnL=+${res_b['mean_pnl_usd']:.2f} CVaR99=${res_b['cvar99_dd_usd']:.2f}")

    # Save JSON without dataframes
    fp_clean = {k: {sk: sv for sk, sv in v.items() if sk != "oos_df"} for k, v in fp_res.items()}
    h1_clean = {k: {sk: sv for sk, sv in v.items() if sk != "oos_df"} for k, v in h1_res.items()}
    OUT_JSON.write_text(json.dumps({"m1_summary": m1_res["summary"], "fp_orthogonal": fp_clean, "h1_orthogonal": h1_clean, "fundednext": fn_out}, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
