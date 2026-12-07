"""Unified Zero-Hang Strategy Sleeve Evaluator for Legend Pro Liquidation Terminal.

Evaluates all 12 walk-forward-validated profitable institutional sleeves
(`s04`, `s17`, `s19`, `s20`..`s28`) plus active companion registry sleeves
(`s01`, `s07`, `s09`, `s10`, `s18`) strictly on closed 4H and 1D candles with
zero lookahead.

Performance Architecture:
  - Reads only required columns over a 720-bar (120d) closed-candle window (~200ms cold).
  - Precomputes universe signals, baskets, and per-symbol criteria matrices once per 60s
    TTL, serving symbol switches (`BTC` -> `ETH` -> `SOL`) in < 1.5ms from memory.
"""
from __future__ import annotations

from datetime import datetime, timezone
import glob
import os
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from liquidation_terminal.server import inhouse_liq_engine as _liq_engine
from strategies.core.fp_features import build_fp_context
from strategies.s01_williams_pullback.strategy import DEFAULT_PARAMS as S01_P, signal_at as s01_sig_at
from strategies.s07_daily_pivot_breakout.strategy import DEFAULT_PARAMS as S07_P, signal_at as s07_sig_at
from strategies.s09_donchian_trend_cta.strategy import DEFAULT_PARAMS as S09_P, signal_at as s09_sig_at
from strategies.s10_ema_pullback.strategy import DEFAULT_PARAMS as S10_P, signal_at as S10_sig_at
from strategies.s18_kl_flush_reclaim.strategy import DEFAULT_PARAMS as S18_P, signal_at as s18_sig_at
from strategies.s19_cs_carry_momentum.strategy import compute_target_weights as s19_weights
from strategies.s20_crowded_funding_fade.strategy import vectorized_signals as s20_vec
from strategies.s21_smart_money_ls_breakout.strategy import vectorized_signals as s21_vec
from strategies.s22_funding_carry_squeeze.strategy import vectorized_signals as s22_vec
from strategies.s23_turtle_soup_stophunt.strategy import vectorized_signals as s23_vec
from strategies.s24_tdseq_cci_exhaustion.strategy import vectorized_signals as s24_vec
from strategies.s25_ema_hysteresis_cvd.strategy import vectorized_signals as s25_vec
from strategies.s26_dualthrust_orderflow_1d.strategy import vectorized_signals as s26_vec
from strategies.s27_vpin_toxicity_reclaim.strategy import vectorized_signals as s27_vec
from strategies.s28_cs_lowvol_quality.strategy import compute_target_weights as s28_weights

ROOT_DIR = Path(__file__).resolve().parents[2]
FP_4H_DIR = ROOT_DIR / "historical_data" / "binance_footprint" / "4H"
COMMODITY_PERPS = {"XAUUSDT", "XAGUSDT", "XPTUSDT", "XPDUSDT", "CLUSDT", "COPPERUSDT", "PAXGUSDT", "TSLAUSDT", "HOODUSDT", "INTCUSDT"}
WANTED_PARQUET_COLS = (
    "ts", "o", "h", "l", "c", "v", "delta", "d_pct", "clv", "fund_bp",
    "vwz48", "cvd_z24", "vpm_rk", "vol_per_min", "vpin_rank",
    "top_ls", "global_ls", "taker_ls",
    "cg_abs_b", "cg_abs_s", "cg_trap_b", "cg_trap_s",
    "buy_imb", "sell_imb", "zero_top", "zero_bot", "poc",
)

_PANEL_LOCK = threading.Lock()
_PANEL_CACHE: Dict[str, Any] = {"built_at": 0.0, "snap": None}
_WARMING = False

SLEEVE_SPECS: Dict[str, Dict[str, Any]] = {
    "s20_crowded_funding_fade": {
        "shortCode": "S20", "name": "Crowded Funding Bear-Rally Fade", "tf": "4h", "family": "mean_reversion",
        "oosPf": 3.061, "oosWr": 84.3, "fullPf": 1.730, "slAtr": 4.5, "tp1R": 1.35, "trailAtr": 0.0,
        "exitRule": "Close < EMA20 or VWAP48_z < -0.30 · SL 4.5x ATR",
    },
    "s27_vpin_toxicity_reclaim": {
        "shortCode": "S27", "name": "VPIN Toxicity Exhaustion Reclaim", "tf": "4h", "family": "microstructure",
        "oosPf": 2.010, "oosWr": 72.7, "fullPf": 1.411, "slAtr": 3.8, "tp1R": 1.40, "trailAtr": 0.0,
        "exitRule": "VWAP48 mean reclaim (z -> 0) · SL 3.8x ATR",
    },
    "s23_turtle_soup_stophunt": {
        "shortCode": "S23", "name": "Turtle Soup 20-Bar Stop-Hunt", "tf": "4h", "family": "mean_reversion",
        "oosPf": 1.682, "oosWr": 69.4, "fullPf": 1.392, "slAtr": 3.6, "tp1R": 1.35, "trailAtr": 0.0,
        "exitRule": "EMA12 / VWAP48_z snapback · SL 3.6x ATR",
    },
    "s24_tdseq_cci_exhaustion": {
        "shortCode": "S24", "name": "TD-Sequential 6 + CCI(14) Exhaustion", "tf": "4h", "family": "mean_reversion",
        "oosPf": 1.540, "oosWr": 76.1, "fullPf": 1.422, "slAtr": 3.6, "tp1R": 1.35, "trailAtr": 0.0,
        "exitRule": "CCI(14) zero-line revert · SL 3.6x ATR",
    },
    "s22_funding_carry_squeeze": {
        "shortCode": "S22", "name": "Funding Carry + CVD Squeeze", "tf": "4h", "family": "carry_momentum",
        "oosPf": 1.492, "oosWr": 54.2, "fullPf": 1.499, "slAtr": 2.4, "tp1R": 0.85, "trailAtr": 3.8,
        "exitRule": "65% @ +0.85R + BE · 35% 3.8x ATR Trail",
    },
    "s26_dualthrust_orderflow_1d": {
        "shortCode": "S26", "name": "Dual-Thrust 4D Range Expansion", "tf": "1d", "family": "breakout",
        "oosPf": 1.488, "oosWr": 63.4, "fullPf": 1.210, "slAtr": 2.4, "tp1R": 0.85, "trailAtr": 3.6,
        "exitRule": "68% @ +0.85R + BE · 32% 3.6x ATR Trail",
    },
    "s21_smart_money_ls_breakout": {
        "shortCode": "S21", "name": "Smart-Money Top-Trader L/S Breakout", "tf": "4h", "family": "positioning",
        "oosPf": 1.334, "oosWr": 51.8, "fullPf": 1.366, "slAtr": 2.4, "tp1R": 0.90, "trailAtr": 4.0,
        "exitRule": "65% @ +0.90R + BE · 35% 4.0x ATR Trail",
    },
    "s19_cs_carry_momentum": {
        "shortCode": "S19", "name": "CS Carry + 14d-1d Momentum (Beta=0)", "tf": "4h", "family": "cross_sectional",
        "oosPf": 1.280, "oosWr": 53.9, "fullPf": 1.353, "slAtr": 0.0, "tp1R": 0.0, "trailAtr": 0.0,
        "exitRule": "72h Rebalance · 5L (+50%) / 5S (-50%) Beta=0",
    },
    "s28_cs_lowvol_quality": {
        "shortCode": "S28", "name": "CS Low-Vol Secular Quality (Beta=0)", "tf": "1d", "family": "cross_sectional",
        "oosPf": 1.274, "oosWr": 60.0, "fullPf": 1.222, "slAtr": 0.0, "tp1R": 0.0, "trailAtr": 0.0,
        "exitRule": "5d Rebalance · 5L (+50%) / 5S (-50%) Beta=0",
    },
    "s17_kl_triple_rsi": {
        "shortCode": "S17", "name": "Kaminsky-Lo Triple-Bar RSI(5) Dip", "tf": "1d", "family": "mean_reversion",
        "oosPf": 1.210, "oosWr": 62.2, "fullPf": 1.170, "slAtr": 4.8, "tp1R": 1.35, "trailAtr": 0.0,
        "exitRule": "Close > EMA5 or RSI(5) > 52 · SL 4.8x ATR",
    },
    "s25_ema_hysteresis_cvd": {
        "shortCode": "S25", "name": "EMA200 ±1.5% Hysteresis + CVD", "tf": "4h", "family": "trend_following",
        "oosPf": 1.191, "oosWr": 57.8, "fullPf": 1.329, "slAtr": 2.4, "tp1R": 0.85, "trailAtr": 4.2,
        "exitRule": "68% @ +0.85R + BE · 32% 4.2x ATR Trail",
    },
    "s04_vc_squeeze_breakout": {
        "shortCode": "S04", "name": "Volatility Contraction Squeeze + VPM", "tf": "4h", "family": "volatility",
        "oosPf": 1.180, "oosWr": 60.4, "fullPf": 1.142, "slAtr": 2.4, "tp1R": 0.85, "trailAtr": 4.2,
        "exitRule": "68% @ +0.85R + BE · 32% 4.2x ATR Trail",
    },
}


def _norm_base_sym(sym: str) -> str:
    s = str(sym or "BTC").upper().strip()
    if s.endswith("USDT") and len(s) > 4:
        return s[:-4]
    return s


def _fmt_utc(ts_sec: int) -> str:
    return datetime.fromtimestamp(int(ts_sec), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _ema_1d(x: np.ndarray, span: int) -> np.ndarray:
    n = len(x)
    out = np.empty(n, dtype=np.float64)
    if n == 0:
        return out
    a = 2.0 / (span + 1.0)
    out[0] = x[0]
    for i in range(1, n):
        out[i] = a * x[i] + (1.0 - a) * out[i - 1]
    return out


def _atr_wilder_1d(h: np.ndarray, l: np.ndarray, c: np.ndarray, period: int) -> np.ndarray:
    n = len(c)
    tr = np.empty(n, dtype=np.float64)
    out = np.full(n, np.nan, dtype=np.float64)
    if n == 0:
        return out
    tr[0] = h[0] - l[0]
    for i in range(1, n):
        tr[i] = max(h[i] - l[i], max(abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    if n < period:
        return np.maximum(tr, 1e-12)
    out[period - 1] = float(np.mean(tr[:period]))
    for i in range(period, n):
        out[i] = (out[i - 1] * (period - 1) + tr[i]) / period
    out[: period - 1] = out[period - 1]
    return out


def _rsi_wilder_1d(c: np.ndarray, period: int) -> np.ndarray:
    n = len(c)
    out = np.full(n, 50.0, dtype=np.float64)
    if n <= period:
        return out
    d = np.diff(c)
    ag = float(np.sum(np.maximum(d[:period], 0.0)) / period)
    al = float(np.sum(np.maximum(-d[:period], 0.0)) / period)
    out[period] = 100.0 if al == 0.0 else 100.0 - 100.0 / (1.0 + ag / al)
    for i in range(period + 1, n):
        di = c[i] - c[i - 1]
        ag = (ag * (period - 1) + (di if di > 0.0 else 0.0)) / period
        al = (al * (period - 1) + (-di if di < 0.0 else 0.0)) / period
        out[i] = 100.0 if al == 0.0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def _adx_1d(h: np.ndarray, l: np.ndarray, c: np.ndarray, period: int) -> np.ndarray:
    n = len(c)
    adx = np.zeros(n, dtype=np.float64)
    if n < 2 * period + 2:
        return adx
    tr = np.zeros(n, dtype=np.float64)
    pdm = np.zeros(n, dtype=np.float64)
    mdm = np.zeros(n, dtype=np.float64)
    for i in range(1, n):
        up = h[i] - h[i - 1]
        dn = l[i - 1] - l[i]
        pdm[i] = up if (up > dn and up > 0.0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0.0) else 0.0
        tr[i] = max(h[i] - l[i], max(abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    str_s = float(np.sum(tr[1 : period + 1]))
    sp = float(np.sum(pdm[1 : period + 1]))
    sm = float(np.sum(mdm[1 : period + 1]))
    dx = np.zeros(n, dtype=np.float64)
    for i in range(period, n):
        if i > period:
            str_s = str_s - str_s / period + tr[i]
            sp = sp - sp / period + pdm[i]
            sm = sm - sm / period + mdm[i]
        if str_s > 1e-12:
            pdi = 100.0 * sp / str_s
            mdi = 100.0 * sm / str_s
            if pdi + mdi > 1e-12:
                dx[i] = 100.0 * abs(pdi - mdi) / (pdi + mdi)
    adx[2 * period - 1] = float(np.mean(dx[period : 2 * period]))
    for i in range(2 * period, n):
        adx[i] = (adx[i - 1] * (period - 1) + dx[i]) / period
    return adx


def _s04_vcsqueeze_vec(f: Dict[str, np.ndarray]):
    c = f["c"]
    z = np.zeros(len(c), dtype=np.bool_)
    bb_up = f["sma20"] + 2.0 * f["std20"]
    bb_lo = f["sma20"] - 2.0 * f["std20"]
    kc_up = f["ema20"] + 1.5 * f["atr14"]
    kc_lo = f["ema20"] - 1.5 * f["atr14"]
    sqz = (bb_up < kc_up) & (bb_lo > kc_lo)
    sqz_rec = pd.Series(sqz.astype(np.int32)).shift(1).rolling(4).sum().fillna(0.0).to_numpy() >= 2
    cl = sqz_rec & (c > bb_up) & (f["breadth"] > 0.55) & (c > f["ema233"]) & (f["vpm_rk"] > 0.55) & (f["d_pct"] > 2.5) & (f["clv"] > 0.25)
    cs = sqz_rec & (c < bb_lo) & (f["breadth"] < 0.42) & (c < f["ema233"]) & (f["vpm_rk"] > 0.55) & (f["d_pct"] < -2.5) & (f["clv"] < -0.25)
    sig = np.zeros(len(c), dtype=np.int8)
    sig[cl] = 1
    sig[cs & (~cl)] = -1
    return sig, f["vpm_rk"] * 10.0 + np.abs(f["d_pct"]), z, z


def _s17_triplersi_vec(f: Dict[str, np.ndarray]):
    c = f["c"]
    r0 = f["rsi5"]
    z = np.zeros(len(c), dtype=np.bool_)
    r1 = np.roll(r0, 1); r2 = np.roll(r0, 2); r3 = np.roll(r0, 3)
    cl = (c > f["sma100"]) & f["btc_not_crash"] & (r0 < 35.0) & (r0 < r1) & (r1 < r2) & (r2 < r3) & (r3 < 65.0)
    sig = np.zeros(len(c), dtype=np.int8)
    sig[cl] = 1
    score = (35.0 - r0) + 10.0 * f["clv"]
    ex_l = (r0 > 52.0) | (c > f["ema5"])
    return sig, score, ex_l, z


def _read_parquet_tail(fp: str, max_rows: int = 750) -> Optional[pd.DataFrame]:
    try:
        pf = pq.ParquetFile(fp)
        avail = set(pf.schema_arrow.names)
        cols = [c for c in WANTED_PARQUET_COLS if c in avail]
        n_rg = pf.num_row_groups
        if n_rg > 1:
            acc = 0
            rgs = []
            for rg_i in range(n_rg - 1, -1, -1):
                rgs.append(rg_i)
                acc += pf.metadata.row_group(rg_i).num_rows
                if acc >= max_rows:
                    break
            tbl = pf.read_row_groups(sorted(rgs), columns=cols)
        else:
            tbl = pf.read(columns=cols)
        if tbl.num_rows > max_rows:
            tbl = tbl.slice(tbl.num_rows - max_rows, max_rows)
        return tbl.to_pandas()
    except Exception:
        return None


def _aggregate_4h_to_1d(df: pd.DataFrame) -> pd.DataFrame:
    tmp = df.assign(day_id=df["ts"] // 86400)
    f8 = np.where((tmp["ts"].to_numpy(np.int64) % 28800) == 0, np.nan_to_num(tmp["fund_bp"].to_numpy(np.float64), nan=0.0), 0.0)
    tmp["fund_8h_only"] = f8
    g = tmp.groupby("day_id", as_index=False).agg(
        ts=("ts", "first"), o=("o", "first"), h=("h", "max"), l=("l", "min"), c=("c", "last"),
        v=("v", "sum"), delta=("delta", "sum"), fund_bp=("fund_8h_only", "sum"), bars_in_day=("o", "count"),
    )
    g = g[g["bars_in_day"] >= 4].reset_index(drop=True)
    rng = np.maximum(g["h"] - g["l"], 1e-12)
    g["clv"] = ((g["c"] - g["l"]) - (g["h"] - g["c"])) / rng
    g["d_pct"] = np.where(g["v"] > 0, g["delta"] / np.maximum(g["v"], 1e-12) * 100.0, 0.0)
    return g


def _df_from_klines(klines: List[Dict[str, Any]]) -> Optional[pd.DataFrame]:
    if not klines or len(klines) < 35:
        return None
    now_s = int(time.time())
    rows = []
    for k in klines:
        ts = int(k.get("ts") or k.get("time") or 0)
        if ts <= 0 or ts + 14400 > now_s + 60:
            continue
        o = float(k.get("o") or k.get("open") or 0.0)
        h = float(k.get("h") or k.get("high") or 0.0)
        l = float(k.get("l") or k.get("low") or 0.0)
        c = float(k.get("c") or k.get("close") or 0.0)
        qv = float(k.get("qvol") or 0.0)
        v = float(k.get("vol") or k.get("vol_base") or (qv / max(c, 1e-8)))
        tbq = float(k.get("taker_buy_qvol") or k.get("takerBuyQvol") or (0.5 * qv))
        dp_frac = (2.0 * tbq - qv) / max(qv, 1e-9)
        delta_v = dp_frac * v
        clv = ((c - l) - (h - c)) / max(h - l, 1e-12)
        rows.append({
            "ts": ts, "o": o, "h": h, "l": l, "c": c, "v": v, "delta": delta_v,
            "d_pct": dp_frac * 100.0, "clv": clv, "fund_bp": 0.0,
            "top_ls": 1.0, "global_ls": 1.0, "taker_ls": (0.5 + 0.5 * dp_frac) / max(0.5 - 0.5 * dp_frac, 0.05),
        })
    if len(rows) < 30:
        return None
    df = pd.DataFrame(rows).drop_duplicates("ts").sort_values("ts").reset_index(drop=True)
    df["vpin_rank"] = pd.Series(np.abs(df["d_pct"])).rolling(48, min_periods=8).rank(pct=True).fillna(0.5).to_numpy(np.float64)
    return df


def _build_features(data_dict: Dict[str, pd.DataFrame], is_daily: bool) -> Dict[str, Dict[str, np.ndarray]]:
    if not data_dict:
        return {}
    syms = sorted(data_dict.keys())
    all_ts = sorted(set().union(*(set(data_dict[s]["ts"].tolist()) for s in syms)))
    ts_idx = pd.Index(all_ts, name="ts")

    btc_key = "BTC" if "BTC" in data_dict else syms[0]
    btc_df = data_dict[btc_key].set_index("ts").reindex(ts_idx)
    btc_c = btc_df["c"].ffill().bfill().to_numpy(np.float64)
    btc_es = _ema_1d(btc_c, 100 if is_daily else 200)
    btc_not_crash_s = pd.Series(btc_c > 0.96 * btc_es, index=ts_idx)
    btc_bull_s = pd.Series(btc_c > btc_es, index=ts_idx)

    p_br = 50 if is_daily else 89
    above_cols = []
    above_sec_cols = []
    for s in syms:
        cs = data_dict[s].set_index("ts")["c"].reindex(ts_idx).ffill()
        arr_c = cs.to_numpy(np.float64)
        valid = ~np.isnan(arr_c)
        eb = np.full(len(arr_c), np.nan)
        esec = np.full(len(arr_c), np.nan)
        if valid.sum() > 20:
            sv = int(np.argmax(valid))
            eb[sv:] = _ema_1d(arr_c[sv:], p_br)
            esec[sv:] = _ema_1d(arr_c[sv:], 200 if is_daily else 600)
        ab = np.where(valid & (~np.isnan(eb)), (arr_c > eb).astype(np.float64), np.nan)
        as_ = np.where(valid & (~np.isnan(esec)), (arr_c > esec).astype(np.float64), np.nan)
        above_cols.append(ab)
        above_sec_cols.append(as_)

    br_s = pd.Series(np.nanmean(np.column_stack(above_cols), axis=1), index=ts_idx).fillna(0.5)
    br_sec_s = pd.Series(np.nanmean(np.column_stack(above_sec_cols), axis=1), index=ts_idx).fillna(0.5)

    feats: Dict[str, Dict[str, np.ndarray]] = {}
    for sym, df in data_dict.items():
        ts = df["ts"].to_numpy(np.int64)
        o = df["o"].to_numpy(np.float64)
        h = df["h"].to_numpy(np.float64)
        l = df["l"].to_numpy(np.float64)
        c = df["c"].to_numpy(np.float64)
        v = df["v"].to_numpy(np.float64)
        delta = df["delta"].to_numpy(np.float64)
        d_pct = df["d_pct"].to_numpy(np.float64) if "d_pct" in df.columns else np.where(v > 0, delta / np.maximum(v, 1e-12) * 100.0, 0.0)
        clv = df["clv"].to_numpy(np.float64) if "clv" in df.columns else ((c - l) - (h - c)) / np.maximum(h - l, 1e-12)
        fb = np.nan_to_num(df["fund_bp"].to_numpy(np.float64), nan=0.0) if "fund_bp" in df.columns else np.zeros(len(c))

        ema5 = _ema_1d(c, 5); ema12 = _ema_1d(c, 12); ema20 = _ema_1d(c, 20); ema50 = _ema_1d(c, 50)
        ema89 = _ema_1d(c, 89); ema100 = _ema_1d(c, 100); ema200 = _ema_1d(c, 200); ema233 = _ema_1d(c, 233)
        ema600 = _ema_1d(c, 200 if is_daily else 600)
        atr14 = _atr_wilder_1d(h, l, c, 14)
        rsi5 = _rsi_wilder_1d(c, 5)
        adx14 = _adx_1d(h, l, c, 14)

        s_c = pd.Series(c); s_h = pd.Series(h); s_l = pd.Series(l); s_v = pd.Series(v)
        sma20 = s_c.rolling(20, min_periods=5).mean().bfill().to_numpy(np.float64)
        std20 = s_c.rolling(20, min_periods=5).std().fillna(0.0).to_numpy(np.float64)
        sma100 = s_c.rolling(100, min_periods=20).mean().bfill().to_numpy(np.float64)
        vol_rel20 = (s_v / s_v.rolling(20, min_periods=5).mean().replace(0, np.nan)).fillna(1.0).to_numpy(np.float64)

        vw_win = 20 if is_daily else 48
        if (not is_daily) and ("vwz48" in df.columns):
            vwz = np.nan_to_num(df["vwz48"].to_numpy(np.float64), nan=0.0)
        else:
            vwap = (s_c * s_v).rolling(vw_win, min_periods=5).sum() / s_v.rolling(vw_win, min_periods=5).sum().replace(0, np.nan)
            vwz = ((s_c - vwap) / s_c.rolling(vw_win, min_periods=5).std().replace(0, np.nan)).fillna(0.0).to_numpy(np.float64)

        if (not is_daily) and ("cvd_z24" in df.columns):
            cvd_z = np.nan_to_num(df["cvd_z24"].to_numpy(np.float64), nan=0.0)
        else:
            s_d = pd.Series(delta)
            cvd_z = ((s_d - s_d.rolling(24, min_periods=5).mean()) / s_d.rolling(24, min_periods=5).std().replace(0, np.nan)).fillna(0.0).to_numpy(np.float64)

        tp = (h + l + c) / 3.0
        s_tp = pd.Series(tp)
        tp_ma14 = s_tp.rolling(14, min_periods=5).mean()
        tp_md14 = (s_tp - tp_ma14).abs().rolling(14, min_periods=5).mean().replace(0, np.nan)
        cci14 = ((s_tp - tp_ma14) / (0.015 * tp_md14)).fillna(0.0).to_numpy(np.float64)

        hh10_p = s_h.shift(1).rolling(10, min_periods=3).max().bfill().to_numpy(np.float64)
        ll10_p = s_l.shift(1).rolling(10, min_periods=3).min().bfill().to_numpy(np.float64)
        hh20_p = s_h.shift(1).rolling(20, min_periods=5).max().bfill().to_numpy(np.float64)
        ll20_p = s_l.shift(1).rolling(20, min_periods=5).min().bfill().to_numpy(np.float64)

        hh4 = s_h.shift(1).rolling(4, min_periods=2).max().bfill().to_numpy(np.float64)
        ll4 = s_l.shift(1).rolling(4, min_periods=2).min().bfill().to_numpy(np.float64)
        hc4 = s_c.shift(1).rolling(4, min_periods=2).max().bfill().to_numpy(np.float64)
        lc4 = s_c.shift(1).rolling(4, min_periods=2).min().bfill().to_numpy(np.float64)
        dt_rng = np.maximum(hh4 - lc4, hc4 - ll4)

        fund_ma = pd.Series(fb).rolling(3 if is_daily else 18, min_periods=1).mean().to_numpy(np.float64)
        if "vpm_rk" in df.columns:
            vpm_rk = np.nan_to_num(df["vpm_rk"].to_numpy(np.float64), nan=0.5)
        else:
            vpm_s = pd.Series(df["vol_per_min"].to_numpy(np.float64)) if "vol_per_min" in df.columns else s_v
            vpm_rk = vpm_s.rolling(50, min_periods=10).rank(pct=True).fillna(0.5).to_numpy(np.float64)
        vpin_rk = np.nan_to_num(df["vpin_rank"].to_numpy(np.float64), nan=0.5) if "vpin_rank" in df.columns else np.full(len(c), 0.5)

        if (not is_daily) and "top_ls" in df.columns and "global_ls" in df.columns:
            tl = pd.to_numeric(df["top_ls"], errors="coerce").to_numpy(np.float64)
            gl = pd.to_numeric(df["global_ls"], errors="coerce").to_numpy(np.float64)
            with np.errstate(divide="ignore", invalid="ignore"):
                ratio = np.where((tl > 0) & (gl > 0), np.log(tl / gl), np.nan)
            s_rat = pd.Series(ratio)
            smart_ls_z = ((s_rat - s_rat.rolling(90, min_periods=15).mean()) / s_rat.rolling(90, min_periods=15).std().replace(0, np.nan)).fillna(0.0).to_numpy(np.float64)
        else:
            smart_ls_z = np.zeros(len(c), dtype=np.float64)

        taker_ls = np.nan_to_num(pd.to_numeric(df["taker_ls"], errors="coerce").to_numpy(np.float64), nan=1.0) if "taker_ls" in df.columns else np.ones(len(c), dtype=np.float64)
        cg_abs_b = df["cg_abs_b"].fillna(False).to_numpy(np.bool_) if "cg_abs_b" in df.columns else np.zeros(len(c), dtype=np.bool_)
        cg_abs_s = df["cg_abs_s"].fillna(False).to_numpy(np.bool_) if "cg_abs_s" in df.columns else np.zeros(len(c), dtype=np.bool_)
        cg_trap_b = df["cg_trap_b"].fillna(False).to_numpy(np.bool_) if "cg_trap_b" in df.columns else np.zeros(len(c), dtype=np.bool_)
        cg_trap_s = df["cg_trap_s"].fillna(False).to_numpy(np.bool_) if "cg_trap_s" in df.columns else np.zeros(len(c), dtype=np.bool_)

        feats[sym] = dict(
            ts=ts, o=o, h=h, l=l, c=c, v=v, delta=delta, d_pct=d_pct, clv=clv, fund_bp=fb,
            ema5=ema5, ema12=ema12, ema20=ema20, ema50=ema50, ema89=ema89, ema100=ema100, ema200=ema200, ema233=ema233, ema600=ema600,
            sma20=sma20, std20=std20, sma100=sma100, atr14=atr14, rsi5=rsi5, adx14=adx14,
            vwz=vwz, cvd_z=cvd_z, cci14=cci14, vol_rel20=vol_rel20, dt_rng=dt_rng,
            hh10_p=hh10_p, ll10_p=ll10_p, hh20_p=hh20_p, ll20_p=ll20_p,
            fund_ma=fund_ma,
            btc_bull=btc_bull_s.reindex(ts).fillna(True).to_numpy(np.bool_),
            btc_not_crash=btc_not_crash_s.reindex(ts).fillna(True).to_numpy(np.bool_),
            vpm_rk=vpm_rk, vpin_rk=vpin_rk, smart_ls_z=smart_ls_z, taker_ls=taker_ls,
            cg_abs_b=cg_abs_b, cg_abs_s=cg_abs_s, cg_trap_b=cg_trap_b, cg_trap_s=cg_trap_s,
            breadth=br_s.reindex(ts).fillna(0.5).to_numpy(np.float64),
            breadth_sec=br_sec_s.reindex(ts).fillna(0.5).to_numpy(np.float64),
        )
    return feats


def _build_criteria_checks(sid: str, f: Dict[str, np.ndarray], i: int, side_hint: int = 0) -> Tuple[str, List[Dict[str, Any]], int, int]:
    c = float(f["c"][i])
    br = float(f["breadth"][i])
    dp = float(f["d_pct"][i])
    clv = float(f["clv"][i])
    checks: List[Dict[str, Any]] = []

    def add(label: str, passed: bool, actual: str, threshold: str) -> None:
        checks.append({"label": label, "passed": bool(passed), "actual": actual, "threshold": threshold})

    if sid == "s20_crowded_funding_fade":
        e50, e200, fma, vwz = float(f["ema50"][i]), float(f["ema200"][i]), float(f["fund_ma"][i]), float(f["vwz"][i])
        add("Bear EMA50 < EMA200", c < e200 and e50 < e200, f"Px {c:.4g} vs E200 {e200:.4g}", "c < EMA200 & E50 < E200")
        add("Breadth < 0.55", br < 0.55, f"{br:.2f}", "< 0.55")
        add("Crowded +Funding", fma > 0.50, f"{fma:+.2f} bp/8h", "> +0.50 bp/8h")
        add("Bear Rally Stretch", (vwz > 1.20) or (c >= e50 * 0.99), f"VWAP_z {vwz:+.2f}σ", "VWAP_z > +1.20σ or >= EMA50")
        add("Bearish Footprint Turn", clv < -0.15 and dp < 0.0, f"CLV {clv:+.2f} · d% {dp:+.1f}%", "CLV < -0.15 & d% < 0")
    elif sid == "s27_vpin_toxicity_reclaim":
        vp, vwz, e200 = float(f["vpin_rk"][i]), float(f["vwz"][i]), float(f["ema200"][i])
        bull = side_hint >= 0 and c >= e200 * 0.98
        add("VPIN Toxicity Spike", vp > 0.72, f"Pct {vp*100:.0f}%", "> 72nd pct")
        add("VWAP48 Dislocation", (vwz < -1.15) if bull else (vwz > 1.15), f"{vwz:+.2f}σ", "<-1.15σ (L) / >+1.15σ (S)")
        add("Macro EMA200 & Breadth", (c > e200 * 0.98 and br > 0.40) if bull else (c < e200 * 1.02 and br < 0.60), f"Br {br:.2f}", "Aligned EMA200")
        add("Absorption Reclaim", (clv > 0.20 and dp > 2.0) if bull else (clv < -0.20 and dp < -2.0), f"CLV {clv:+.2f} · d% {dp:+.1f}%", "|CLV|>0.20 & |d%|>2%")
    elif sid == "s23_turtle_soup_stophunt":
        dhi, dlo, e200 = float(f["hh20_p"][i]), float(f["ll20_p"][i]), float(f["ema200"][i])
        lo_bar, hi_bar = float(f["l"][i]), float(f["h"][i])
        bull = side_hint > 0 or (side_hint == 0 and c >= e200)
        add("20-Bar Stop Sweep", (lo_bar < dlo and c > dlo) if bull else (hi_bar > dhi and c < dhi),
            "Lo<Don20 & Reclaim" if (lo_bar < dlo and c > dlo) else ("Hi>Don20 & Reject" if (hi_bar > dhi and c < dhi) else "Inside Don20"), "Sweep & close inside")
        add("EMA200 & Breadth Gate", (c > e200 * 0.96 and br > 0.35) if bull else (c < e200 * 1.04 and br < 0.65), f"Br {br:.2f}", "Non-crash regime")
        add("Trap Footprint", (clv > 0.25 and dp > 0.0) if bull else (clv < -0.25 and dp < 0.0), f"CLV {clv:+.2f} · d% {dp:+.1f}%", "|CLV|>0.25 & aligned d%")
    elif sid == "s24_tdseq_cci_exhaustion":
        cci_v, e200 = float(f["cci14"][i]), float(f["ema200"][i])
        tdb, tds = 0, 0
        k = i
        while k >= 4 and f["c"][k] < f["c"][k - 4]:
            tdb += 1; k -= 1
        k = i
        while k >= 4 and f["c"][k] > f["c"][k - 4]:
            tds += 1; k -= 1
        bull = side_hint > 0 or (side_hint == 0 and tdb >= tds)
        add("TD-Sequential >= 6", (tdb >= 6) if bull else (tds >= 6), f"TD_Buy={tdb} / TD_Sell={tds}", ">= 6 count")
        add("|CCI(14)| > 110", (cci_v < -110.0) if bull else (cci_v > 110.0), f"{cci_v:+.1f}", "< -110 (L) / > +110 (S)")
        add("EMA200 & CLV Turn", (c > e200 * 0.97 and br > 0.38 and clv > 0.15) if bull else (c < e200 * 1.03 and br < 0.62 and clv < -0.15), f"CLV {clv:+.2f}", "|CLV|>0.15 & regime")
    elif sid == "s22_funding_carry_squeeze":
        e89, e233, fma, cvdz = float(f["ema89"][i]), float(f["ema233"][i]), float(f["fund_ma"][i]), float(f["cvd_z"][i])
        bull = side_hint > 0 or (side_hint == 0 and c >= e89)
        hh10, ll10 = float(f["hh10_p"][i]), float(f["ll10_p"][i])
        add("EMA89 / EMA233 Stack", (c > e89 > e233 and br > 0.48) if bull else (c < e89 < e233 and br < 0.52), f"Br {br:.2f}", "Aligned EMA89/233")
        add("Carry Tailwind", (fma < 0.15) if bull else (fma > 0.60), f"{fma:+.2f} bp/8h", "<+0.15 (L) / >+0.60 (S)")
        add("10-Bar Break + CVD_z", (c > hh10 and dp > 2.0 and cvdz > 0.30) if bull else (c < ll10 and dp < -2.0 and cvdz < -0.30), f"CVD_z {cvdz:+.2f}", "Break & |CVD_z|>0.30")
    elif sid == "s26_dualthrust_orderflow_1d":
        op, dtr, e20, e100 = float(f["o"][i]), float(f["dt_rng"][i]), float(f["ema20"][i]), float(f["ema100"][i])
        bull = side_hint > 0 or (side_hint == 0 and c >= e20)
        up_t, dn_t = op + 0.55 * dtr, op - 0.55 * dtr
        add("Dual-Thrust k=0.55 Break", (c > up_t) if bull else (c < dn_t), f"Px {c:.4g} vs {up_t if bull else dn_t:.4g}", "Close beyond ±0.55*R4d")
        add("1D EMA20/100 & Breadth", (c > e20 > e100 and br > 0.50) if bull else (c < e20 < e100 and br < 0.45), f"Br {br:.2f}", "Aligned 1D stack")
        add("Daily Orderflow", (dp > 2.0 and clv > 0.20) if bull else (dp < -2.0 and clv < -0.20), f"d% {dp:+.1f}% · CLV {clv:+.2f}", "|d%|>2% & |CLV|>0.20")
    elif sid == "s21_smart_money_ls_breakout":
        e89, e233, sz, tk = float(f["ema89"][i]), float(f["ema233"][i]), float(f["smart_ls_z"][i]), float(f["taker_ls"][i])
        dhi20, dlo20 = float(f["hh20_p"][i]), float(f["ll20_p"][i])
        bull = side_hint > 0 or (side_hint == 0 and sz >= 0)
        add("EMA89/233 & Breadth", (c > e89 > e233 and br > 0.50) if bull else (c < e89 < e233 and br < 0.50), f"Br {br:.2f}", "EMA89/233 aligned")
        add("Smart-Money L/S Div Z", (sz > 0.60) if bull else (sz < -0.60), f"{sz:+.2f}σ", "|smart_ls_z| > 0.60σ")
        add("Donchian Break + Taker L/S", (c > dhi20 and tk > 1.04) if bull else (c < dlo20 and tk < 0.96), f"Taker {tk:.2f}", "Break & Taker >1.04/<0.96")
    elif sid == "s17_kl_triple_rsi":
        r5, s100, ok_btc = float(f["rsi5"][i]), float(f["sma100"][i]), bool(f["btc_not_crash"][i])
        r1 = float(f["rsi5"][i - 1]) if i >= 1 else 50.0
        r2 = float(f["rsi5"][i - 2]) if i >= 2 else 50.0
        r3 = float(f["rsi5"][i - 3]) if i >= 3 else 50.0
        fall3 = (r5 < r1 < r2 < r3 < 65.0)
        add("Secular Uptrend > SMA100", c > s100, f"Px {c:.4g} vs SMA100 {s100:.4g}", "Close > 1D SMA100")
        add("3-Bar Falling RSI(5) < 35", r5 < 35.0 and fall3, f"RSI5 {r5:.1f} ({r2:.0f}->{r1:.0f}->{r5:.0f})", "3 falling bars & RSI5 < 35")
        add("BTC Crash Guard", ok_btc, "SAFE" if ok_btc else "CRASH HALT", "BTC > 0.96*EMA100")
    elif sid == "s25_ema_hysteresis_cvd":
        e200, adx_v, cvdz = float(f["ema200"][i]), float(f["adx14"][i]), float(f["cvd_z"][i])
        c_p = float(f["c"][i - 1]) if i >= 1 else c
        e_p = float(f["ema200"][i - 1]) if i >= 1 else e200
        bull = side_hint > 0 or (side_hint == 0 and c >= e200)
        cross_ok = (c > e200 * 1.015 and c_p <= e_p * 1.015) if bull else (c < e200 * 0.985 and c_p >= e_p * 0.985)
        add("EMA200 ±1.5% Band Cross", cross_ok, f"Dist {(c/max(e200,1e-9)-1)*100:+.2f}%", "Fresh cross ±1.5% band")
        add("ADX(14) > 18 & Breadth", adx_v > 18.0 and ((br > 0.50) if bull else (br < 0.50)), f"ADX {adx_v:.1f} · Br {br:.2f}", "ADX > 18 & breadth")
        add("CVD_z & Delta Impulse", (dp > 2.0 and cvdz > 0.35) if bull else (dp < -2.0 and cvdz < -0.35), f"CVD_z {cvdz:+.2f} · d% {dp:+.1f}%", "|CVD_z|>0.35 & |d%|>2%")
    elif sid == "s04_vc_squeeze_breakout":
        e233, vpm = float(f["ema233"][i]), float(f["vpm_rk"][i])
        bull = side_hint > 0 or (side_hint == 0 and c >= e233)
        add("EMA233 & Breadth", (c > e233 and br > 0.55) if bull else (c < e233 and br < 0.42), f"Br {br:.2f}", "EMA233 & breadth")
        add("VPM Expansion > 55th Pct", vpm > 0.55, f"VPM {vpm*100:.0f}%", "> 55th pct")
        add("BB-in-KC Release + Delta", (dp > 2.5 and clv > 0.25) if bull else (dp < -2.5 and clv < -0.25), f"d% {dp:+.1f}% · CLV {clv:+.2f}", "|d%|>2.5% & |CLV|>0.25")

    passed_n = sum(1 for ck in checks if ck["passed"])
    summary = " · ".join(f"{ck['label']}: {ck['actual']}" for ck in checks[:3])
    return summary, checks, passed_n, len(checks)


def _compute_cross_sectional_baskets(d4: Dict[str, pd.DataFrame], d1: Dict[str, pd.DataFrame]) -> List[Dict[str, Any]]:
    baskets: List[Dict[str, Any]] = []
    s19_rows = []
    latest_ts_4h = 0
    for sym, df in sorted(d4.items()):
        if len(df) < 95:
            continue
        c = df["c"].to_numpy(np.float64)
        fb = np.nan_to_num(df["fund_bp"].to_numpy(np.float64), nan=0.0) if "fund_bp" in df.columns else np.zeros(len(c))
        dp = df["d_pct"].to_numpy(np.float64) if "d_pct" in df.columns else np.zeros(len(c))
        r84 = c[-1] / max(c[-85], 1e-12) - 1.0
        r6 = c[-1] / max(c[-7], 1e-12) - 1.0
        vol42 = float(pd.Series(c[-45:]).pct_change().dropna().std()) or 0.02
        f72 = float(np.mean(fb[-18:]))
        dp6 = float(np.mean(dp[-6:]))
        latest_ts_4h = max(latest_ts_4h, int(df["ts"].iloc[-1]) + 14400)
        s19_rows.append({"sym": sym, "price": float(c[-1]), "fund_72h": f72, "ret_84b": r84, "ret_6b": r6, "dp_6b": dp6, "vol_24": vol42})

    if len(s19_rows) >= 12:
        snap19 = pd.DataFrame(s19_rows)
        w19, ema19 = s19_weights(snap19, {}, {"vol_floor": 0.005})
        if w19:
            longs, shorts = [], []
            for sym_k, wt in sorted(w19.items(), key=lambda kv: -kv[1]):
                row = snap19[snap19["sym"] == sym_k].iloc[0]
                leg = {
                    "sym": sym_k,
                    "weightPct": round(float(wt) * 100.0, 2),
                    "score": round(float(ema19.get(sym_k, 0.0)), 2),
                    "price": float(row["price"]),
                    "driver": f"Mom14d {(row['ret_84b']-row['ret_6b'])*100:+.1f}% · Fund {row['fund_72h']:+.2f}bp",
                }
                (longs if wt > 0 else shorts).append(leg)
            shorts.sort(key=lambda x: x["weightPct"])
            baskets.append({
                "strategyId": "s19_cs_carry_momentum",
                "shortCode": "S19",
                "name": "CS Carry + 14d-1d Momentum",
                "tf": "4h",
                "cadence": "72h Rebalance",
                "oosPf": 1.280,
                "netExposurePct": round(sum(x["weightPct"] for x in longs + shorts), 2),
                "grossExposurePct": round(sum(abs(x["weightPct"]) for x in longs + shorts), 1),
                "asOfTs": latest_ts_4h,
                "asOfUtc": _fmt_utc(latest_ts_4h) if latest_ts_4h else "",
                "longLegs": longs,
                "shortLegs": shorts,
            })

    s28_rows = []
    latest_ts_1d = 0
    for sym, df in sorted(d1.items()):
        if len(df) < 92:
            continue
        c = df["c"].to_numpy(np.float64)
        fb = np.nan_to_num(df["fund_bp"].to_numpy(np.float64), nan=0.0) if "fund_bp" in df.columns else np.zeros(len(c))
        rets = pd.Series(c).pct_change().dropna()
        v30 = float(rets.tail(30).std()) or 0.03
        r90 = c[-1] / max(c[-91], 1e-12) - 1.0
        sh90 = r90 / max(v30, 1e-4)
        f7 = float(np.mean(fb[-7:]))
        latest_ts_1d = max(latest_ts_1d, int(df["ts"].iloc[-1]) + 86400)
        s28_rows.append({"sym": sym, "price": float(c[-1]), "sharpe_90d": sh90, "ret_90d": r90, "vol_30d": v30, "fund_7d": f7})

    if len(s28_rows) >= 12:
        snap28 = pd.DataFrame(s28_rows)
        w28, ema28 = s28_weights(snap28, {})
        if w28:
            longs, shorts = [], []
            for sym_k, wt in sorted(w28.items(), key=lambda kv: -kv[1]):
                row = snap28[snap28["sym"] == sym_k].iloc[0]
                leg = {
                    "sym": sym_k,
                    "weightPct": round(float(wt) * 100.0, 2),
                    "score": round(float(ema28.get(sym_k, 0.0)), 2),
                    "price": float(row["price"]),
                    "driver": f"Sh90d {row['sharpe_90d']:+.2f} · Vol30d {row['vol_30d']*100:.1f}%",
                }
                (longs if wt > 0 else shorts).append(leg)
            shorts.sort(key=lambda x: x["weightPct"])
            baskets.append({
                "strategyId": "s28_cs_lowvol_quality",
                "shortCode": "S28",
                "name": "CS Low-Vol Secular Quality",
                "tf": "1d",
                "cadence": "5d Rebalance",
                "oosPf": 1.274,
                "netExposurePct": round(sum(x["weightPct"] for x in longs + shorts), 2),
                "grossExposurePct": round(sum(abs(x["weightPct"]) for x in longs + shorts), 1),
                "asOfTs": latest_ts_1d,
                "asOfUtc": _fmt_utc(latest_ts_1d) if latest_ts_1d else "",
                "longLegs": longs,
                "shortLegs": shorts,
            })
    return baskets


def _build_universe_snapshot(extra_sym: Optional[str] = None) -> Dict[str, Any]:
    now = time.time()
    base_extra = _norm_base_sym(extra_sym) if extra_sym else None
    with _PANEL_LOCK:
        snap = _PANEL_CACHE.get("snap")
        if snap is not None and (now - float(_PANEL_CACHE["built_at"])) < 90.0:
            if not base_extra or base_extra in snap["matrix_by_sym"] or base_extra not in snap["d4"]:
                if not base_extra or base_extra in snap["matrix_by_sym"]:
                    return snap

        d4: Dict[str, pd.DataFrame] = {}
        d1: Dict[str, pd.DataFrame] = {}
        now_i = int(now)
        for fp in sorted(glob.glob(str(FP_4H_DIR / "*.parquet"))):
            sym_full = os.path.basename(fp).replace(".parquet", "")
            if sym_full in COMMODITY_PERPS:
                continue
            base = _norm_base_sym(sym_full)
            raw = _read_parquet_tail(fp, max_rows=750)
            if raw is None or len(raw) < 220:
                continue
            raw = raw.sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
            closed_mask = (raw["ts"].to_numpy(np.int64) + 14400) <= (now_i + 60)
            if not np.all(closed_mask):
                raw = raw.loc[closed_mask].reset_index(drop=True)
            from liquidation_terminal.server.client_bridge_cache import get_bridge_klines
            b_kl = get_bridge_klines(base, "4h", 320)
            if b_kl:
                b_df = _df_from_klines(b_kl)
                if b_df is not None and len(b_df) > 0:
                    common_cols = [col for col in raw.columns if col in b_df.columns]
                    extra_cols = [col for col in raw.columns if col not in b_df.columns]
                    for col in extra_cols:
                        b_df[col] = raw[col].iloc[-1] if len(raw) else 0.0
                    raw = (
                        pd.concat([raw, b_df[raw.columns]], ignore_index=True)
                        .drop_duplicates("ts", keep="last")
                        .sort_values("ts")
                        .tail(750)
                        .reset_index(drop=True)
                    )
            if len(raw) < 220:
                continue
            d4[base] = raw
            d1_df = _aggregate_4h_to_1d(raw)
            if len(d1_df) >= 65:
                d1[base] = d1_df

        if base_extra and base_extra not in d4:
            comm_fp = FP_4H_DIR / f"{base_extra}USDT.parquet"
            loaded_ex = False
            if comm_fp.exists():
                raw_c = _read_parquet_tail(str(comm_fp), max_rows=750)
                if raw_c is not None and len(raw_c) >= 60:
                    raw_c = raw_c.sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
                    raw_c = raw_c.loc[(raw_c["ts"].to_numpy(np.int64) + 14400) <= (now_i + 60)].reset_index(drop=True)
                    if len(raw_c) >= 60:
                        d4[base_extra] = raw_c
                        d1_c = _aggregate_4h_to_1d(raw_c)
                        if len(d1_c) >= 20:
                            d1[base_extra] = d1_c
                        loaded_ex = True
            if not loaded_ex:
                try:
                    kl = _liq_engine.fetch_binance_klines(base_extra, "4h", 320)
                    df_ex = _df_from_klines(kl)
                    if df_ex is not None:
                        d4[base_extra] = df_ex
                        d1_ex = _aggregate_4h_to_1d(df_ex)
                        if len(d1_ex) >= 15:
                            d1[base_extra] = d1_ex
                except Exception:
                    pass

        f4 = _build_features(d4, is_daily=False)
        f1 = _build_features(d1, is_daily=True)

        vec_evaluators = [
            ("s20_crowded_funding_fade", False, s20_vec),
            ("s27_vpin_toxicity_reclaim", False, s27_vec),
            ("s23_turtle_soup_stophunt", False, s23_vec),
            ("s24_tdseq_cci_exhaustion", False, s24_vec),
            ("s22_funding_carry_squeeze", False, s22_vec),
            ("s26_dualthrust_orderflow_1d", True, s26_vec),
            ("s21_smart_money_ls_breakout", False, s21_vec),
            ("s17_kl_triple_rsi", True, _s17_triplersi_vec),
            ("s25_ema_hysteresis_cvd", False, s25_vec),
            ("s04_vc_squeeze_breakout", False, _s04_vcsqueeze_vec),
        ]

        confirmed: List[Dict[str, Any]] = []
        armed_watches: List[Dict[str, Any]] = []
        matrix_by_sym: Dict[str, List[Dict[str, Any]]] = {s: [] for s in f4.keys()}
        telemetry_by_sym: Dict[str, Dict[str, Any]] = {}

        for asset_sym, ff in f4.items():
            li = len(ff["c"]) - 1
            telemetry_by_sym[asset_sym] = {
                "sym": asset_sym,
                "available": True,
                "lastClosed4hTs": int(ff["ts"][li]) + 14400,
                "close": round(float(ff["c"][li]), 6),
                "ema89": round(float(ff["ema89"][li]), 6),
                "ema200": round(float(ff["ema200"][li]), 6),
                "ema233": round(float(ff["ema233"][li]), 6),
                "breadth4h": round(float(ff["breadth"][li]), 3),
                "fundingMaBp": round(float(ff["fund_ma"][li]), 3),
                "smartLsZ": round(float(ff["smart_ls_z"][li]), 2),
                "vwap48Z": round(float(ff["vwz"][li]), 2),
                "cvdZ": round(float(ff["cvd_z"][li]), 2),
                "vpinRank": round(float(ff["vpin_rk"][li]), 2),
                "cci14": round(float(ff["cci14"][li]), 1),
                "adx14": round(float(ff["adx14"][li]), 1),
            }

        for sid, is_daily, vec_fn in vec_evaluators:
            spec = SLEEVE_SPECS[sid]
            feats_map = f1 if is_daily else f4
            max_lb = 30 if is_daily else 90
            bar_sec = 86400 if is_daily else 14400

            for asset_sym, f in feats_map.items():
                n = len(f["c"])
                if n < 30:
                    continue
                sig_arr, sc_arr, _, _ = vec_fn(f)
                start_i = max(20, n - max_lb)
                for i in range(start_i, n):
                    s_dir = int(sig_arr[i])
                    if s_dir == 0:
                        continue
                    entry_px = float(f["c"][i])
                    atr_v = float(f["atr14"][i])
                    if not np.isfinite(atr_v) or atr_v <= 0:
                        atr_v = entry_px * 0.015
                    sl_dist = float(spec["slAtr"]) * atr_v
                    tp_mult = max(float(spec["tp1R"]), 1.5)
                    sl_px = entry_px - s_dir * sl_dist
                    # Mean-reversion sleeves exit dynamically at their calibrated equilibrium anchor (EMA/SMA/VWAP)
                    mr_anchor: Optional[float] = None
                    if sid == "s17_kl_triple_rsi":
                        mr_anchor = float(f["ema5"][i])
                    elif sid == "s20_crowded_funding_fade":
                        mr_anchor = float(f["ema20"][i])
                    elif sid == "s23_turtle_soup_stophunt":
                        mr_anchor = float(f["ema12"][i])
                    elif sid in ("s24_tdseq_cci_exhaustion", "s27_vpin_toxicity_reclaim"):
                        mr_anchor = float(f["sma20"][i])
                    if mr_anchor is not None and np.isfinite(mr_anchor) and mr_anchor > 0:
                        mr_dist = max(s_dir * (mr_anchor - entry_px), 0.85 * atr_v)
                        tp1_px = entry_px + s_dir * mr_dist
                        tp2_px = entry_px + s_dir * max(1.65 * mr_dist, 1.8 * atr_v)
                    else:
                        tp1_px = entry_px + s_dir * float(spec["tp1R"]) * sl_dist
                        tp2_px = entry_px + s_dir * max(2.0, tp_mult) * sl_dist
                    summary, checks, _, _ = _build_criteria_checks(sid, f, i, side_hint=s_dir)
                    bar_open_ts = int(f["ts"][i])
                    confirm_ts = bar_open_ts + bar_sec
                    score_val = float(sc_arr[i]) if np.isfinite(sc_arr[i]) else 1.0
                    grade = "A+" if (spec["oosPf"] >= 1.50 or score_val >= 1.8) else "A"
                    confirmed.append({
                        "id": f"{sid}:{asset_sym}:{confirm_ts}:{s_dir}",
                        "strategyId": sid,
                        "shortCode": spec["shortCode"],
                        "strategyName": spec["name"],
                        "family": spec["family"],
                        "sym": asset_sym,
                        "tf": spec["tf"],
                        "side": "buy" if s_dir > 0 else "sell",
                        "grade": grade,
                        "score": round(score_val, 2),
                        "oosPf": spec["oosPf"],
                        "oosWr": spec["oosWr"],
                        "barTs": bar_open_ts,
                        "confirmTs": confirm_ts,
                        "confirmUtc": _fmt_utc(confirm_ts),
                        "barsAgo": int(n - 1 - i),
                        "entryPrice": round(entry_px, 8),
                        "sl": round(sl_px, 8),
                        "tp1": round(tp1_px, 8),
                        "tp2r": round(tp2_px, 8),
                        "trailAtr": spec["trailAtr"],
                        "exitRule": spec["exitRule"],
                        "criteriaSummary": summary,
                        "criteriaChecks": checks,
                    })

                last_i = n - 1
                last_dir = int(sig_arr[last_i])
                summary_l, checks_l, passed_n, total_n = _build_criteria_checks(sid, f, last_i, side_hint=last_dir)
                if last_dir == 0 and total_n >= 3 and passed_n >= total_n - 1:
                    c_now = float(f["c"][last_i])
                    e_ref = float(f["ema200"][last_i])
                    watch_side = "sell" if sid == "s20_crowded_funding_fade" else ("buy" if c_now >= e_ref else "sell")
                    armed_watches.append({
                        "strategyId": sid,
                        "shortCode": spec["shortCode"],
                        "strategyName": spec["name"],
                        "sym": asset_sym,
                        "tf": spec["tf"],
                        "side": watch_side,
                        "passedGates": passed_n,
                        "totalGates": total_n,
                        "oosPf": spec["oosPf"],
                        "price": round(c_now, 8),
                        "barTs": int(f["ts"][last_i]) + bar_sec,
                        "criteriaSummary": summary_l,
                        "missingGate": next((ck["label"] for ck in checks_l if not ck["passed"]), "Trigger bar"),
                    })

                if asset_sym in matrix_by_sym:
                    matrix_by_sym[asset_sym].append({
                        "strategyId": sid,
                        "shortCode": spec["shortCode"],
                        "strategyName": spec["name"],
                        "tf": spec["tf"],
                        "oosPf": spec["oosPf"],
                        "oosWr": spec["oosWr"],
                        "status": "SIGNAL_ACTIVE" if last_dir != 0 else ("ARMED" if (total_n >= 3 and passed_n >= total_n - 1) else "GATED"),
                        "side": "buy" if last_dir > 0 else ("sell" if last_dir < 0 else "neutral"),
                        "passedGates": passed_n,
                        "totalGates": total_n,
                        "exitRule": spec["exitRule"],
                        "criteriaChecks": checks_l,
                    })

        baskets = _compute_cross_sectional_baskets(d4, d1)
        for asset_sym in matrix_by_sym:
            for b in baskets:
                leg = next((x for x in b["longLegs"] + b["shortLegs"] if x["sym"] == asset_sym), None)
                matrix_by_sym[asset_sym].append({
                    "strategyId": b["strategyId"],
                    "shortCode": b["shortCode"],
                    "strategyName": b["name"],
                    "tf": b["tf"],
                    "oosPf": b["oosPf"],
                    "oosWr": SLEEVE_SPECS[b["strategyId"]]["oosWr"],
                    "status": "BASKET_LONG" if (leg and leg["weightPct"] > 0) else ("BASKET_SHORT" if (leg and leg["weightPct"] < 0) else "NEUTRAL_RANK"),
                    "side": "buy" if (leg and leg["weightPct"] > 0) else ("sell" if (leg and leg["weightPct"] < 0) else "neutral"),
                    "passedGates": 1 if leg else 0,
                    "totalGates": 1,
                    "exitRule": SLEEVE_SPECS[b["strategyId"]]["exitRule"],
                    "criteriaChecks": [{
                        "label": f"{b['shortCode']} Cross-Sectional Rank",
                        "passed": bool(leg),
                        "actual": f"{leg['weightPct']:+.1f}% wt ({leg['driver']})" if leg else "Middle rank (0% weight)",
                        "threshold": "Top-5 Long / Bottom-5 Short Dollar-Neutral",
                    }],
                })

        confirmed.sort(key=lambda x: (-int(x["confirmTs"]), -float(x["oosPf"]), -float(x["score"])))
        armed_watches.sort(key=lambda x: (-int(x["barTs"]), -float(x["oosPf"])))

        snap = {
            "d4": d4,
            "universeCount": len(f4),
            "confirmed": confirmed,
            "armed_watches": armed_watches,
            "baskets": baskets,
            "matrix_by_sym": matrix_by_sym,
            "telemetry_by_sym": telemetry_by_sym,
            "companion_cache": {},
        }
        _PANEL_CACHE.update({"built_at": now, "snap": snap})
        return snap


def _companion_signals_for_sym(snap: Dict[str, Any], base_sym: str, lookback_bars_4h: int) -> List[Dict[str, Any]]:
    comp_cache: Dict[str, List[Dict[str, Any]]] = snap["companion_cache"]
    if base_sym not in comp_cache:
        out_c: List[Dict[str, Any]] = []
        d4 = snap["d4"]
        if base_sym in d4 and len(d4[base_sym]) >= 240:
            try:
                sub_df = d4[base_sym].tail(300).reset_index(drop=True)
                fp_ctx = build_fp_context(sub_df)
                o_a = sub_df["o"].to_numpy(np.float64)
                h_a = sub_df["h"].to_numpy(np.float64)
                l_a = sub_df["l"].to_numpy(np.float64)
                c_a = sub_df["c"].to_numpy(np.float64)
                ts_a = sub_df["ts"].to_numpy(np.int64)
                tmin_a = ts_a // 60
                atr_a = _atr_wilder_1d(h_a, l_a, c_a, 14)
                extra = {"fp": fp_ctx}
                n_sub = len(c_a)
                # Only S01 passed Cold OOS walk-forward audit (2025-2026, 12bp RT: N=502, WR=50.0%, PF=1.29, +50.4bp/trade);
                # S07 (PF=0.91), S09 (PF=0.97), S10 (PF=0.94), and S18 (N=0) were pruned after empirical 4H audit.
                for comp_sid, comp_code, comp_name, sig_fn, def_p, comp_pf, comp_wr in (
                    ("s01_williams_pullback", "S01", "Williams %R Footprint Pullback", s01_sig_at, S01_P, 1.29, 50.0),
                ):
                    for i in range(max(240, n_sub - 24), n_sub):
                        res_c = sig_fn(o_a, h_a, l_a, c_a, tmin_a, atr_a, i, def_p, extra)
                        if not res_c or int(res_c.get("side", 0)) == 0:
                            continue
                        s_dir = int(res_c["side"])
                        ep = float(c_a[i])
                        rd = max(float(res_c.get("rd") or (2.0 * atr_a[i])), ep * 0.002)
                        sl_px = float(res_c["sl_abs"]) if res_c.get("sl_abs") is not None else (ep - s_dir * rd)
                        tp2_px = float(res_c["tp_abs"]) if res_c.get("tp_abs") is not None else (ep + s_dir * 2.0 * rd)
                        confirm_ts = int(ts_a[i]) + 14400
                        note = str(res_c.get("note") or comp_name)
                        out_c.append({
                            "id": f"{comp_sid}:{base_sym}:{confirm_ts}:{s_dir}",
                            "strategyId": comp_sid,
                            "shortCode": comp_code,
                            "strategyName": comp_name,
                            "family": "companion_active",
                            "sym": base_sym,
                            "tf": "4h",
                            "side": "buy" if s_dir > 0 else "sell",
                            "grade": "A",
                            "score": 1.5,
                            "oosPf": comp_pf,
                            "oosWr": comp_wr,
                            "barTs": int(ts_a[i]),
                            "confirmTs": confirm_ts,
                            "confirmUtc": _fmt_utc(confirm_ts),
                            "barsAgo": int(n_sub - 1 - i),
                            "entryPrice": round(ep, 8),
                            "sl": round(sl_px, 8),
                            "tp1": round(ep + s_dir * 1.0 * rd, 8),
                            "tp2r": round(tp2_px, 8),
                            "trailAtr": float(res_c.get("trail_atr") or 2.5),
                            "exitRule": f"BE@+{res_c.get('be_r', 1.0)}R · Trail {res_c.get('trail_atr', 2.5)}x ATR",
                            "criteriaSummary": note,
                            "criteriaChecks": [{"label": comp_name, "passed": True, "actual": note, "threshold": "Exact rule"}],
                        })
            except Exception:
                pass
        comp_cache[base_sym] = out_c
    return [x for x in comp_cache[base_sym] if int(x["barsAgo"]) < lookback_bars_4h]


def peek_strategy_sleeves_summary() -> Optional[Dict[str, Any]]:
    """Zero-blocking O(1) snapshot summary for /api/liq/live-engine (never blocks HTTP threads)."""
    snap = _PANEL_CACHE.get("snap")
    if snap is None:
        warm_strategy_sleeves_async()
        return None
    return {
        "portfolioMeta": {
            "name": "12-Sleeve Institutional GitHub + Binance Master Ensemble",
            "oosPf": 1.386,
            "oosCagrPct": 77.28,
            "full6yCagrPct": 59.36,
            "full6yMaxDdPct": 24.68,
            "full6ySharpe": 2.44,
            "mcProbLossPct": 0.0,
        },
        "confirmedCount": len(snap["confirmed"]),
        "armedCount": len(snap["armed_watches"]),
        "confirmedSignals": snap["confirmed"][:12],
        "crossSectionalBaskets": snap["baskets"],
    }


def warm_strategy_sleeves_async() -> None:
    """Trigger non-blocking background warm-up if cache is cold."""
    global _WARMING
    if _PANEL_CACHE.get("snap") is not None or _WARMING:
        return
    _WARMING = True

    def _bg() -> None:
        global _WARMING
        try:
            _build_universe_snapshot("BTC")
        except Exception:
            pass
        finally:
            _WARMING = False

    threading.Thread(target=_bg, daemon=True, name="warm-strategy-sleeves").start()


def scan_profitable_strategy_sleeves(sym: str = "BTC", lookback_bars_4h: int = 36, lookback_bars_1d: int = 14) -> Dict[str, Any]:
    """Evaluate all 12 validated profitable sleeves + companion active registry sleeves."""
    base_sym = _norm_base_sym(sym)
    snap = _build_universe_snapshot(extra_sym=base_sym)

    filtered_conf = [
        sg for sg in snap["confirmed"]
        if int(sg["barsAgo"]) < (lookback_bars_1d if sg["tf"] == "1d" else lookback_bars_4h)
    ]
    comp_sigs = _companion_signals_for_sym(snap, base_sym, lookback_bars_4h)
    merged_conf = sorted(
        filtered_conf + comp_sigs,
        key=lambda x: (-int(x["confirmTs"]), -float(x["oosPf"]), -float(x["score"])),
    )[:60]

    return {
        "ok": True,
        "sym": base_sym,
        "universeCount": snap["universeCount"],
        "sleeveCount": 12,
        "portfolioMeta": {
            "name": "12-Sleeve Institutional GitHub + Binance Master Ensemble",
            "oosPf": 1.386,
            "oosCagrPct": 77.28,
            "full6yCagrPct": 59.36,
            "full6yMaxDdPct": 24.68,
            "full6ySharpe": 2.44,
            "mcProbLossPct": 0.0,
        },
        "symbolTelemetry": snap["telemetry_by_sym"].get(base_sym, {"sym": base_sym, "available": False}),
        "symbolCriteriaMatrix": snap["matrix_by_sym"].get(base_sym, []),
        "confirmedSignals": merged_conf,
        "armedWatches": snap["armed_watches"][:30],
        "crossSectionalBaskets": snap["baskets"],
        "computedAtMs": int(time.time() * 1000),
    }
