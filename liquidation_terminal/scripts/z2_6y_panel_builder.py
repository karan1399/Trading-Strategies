#!/usr/bin/env python3
"""Build 5Y-6Y live-parity Z2+BOS orderflow signal panel from raw local archives.

Constructs 30m + 4H bars, runs the exact production `predict_orderflow_liquidations_multires`,
`score_z2_batch`, and `scan_candles_z2_state`, enriches every causal signal with DuckDB-aggregated
1m aggTrades footprint ladders + 5m OI/LS/Funding + Sniper Quant structural features, and resolves
1m-exact 72h forward bracket, BE/trail, partial scale-out, and pullback-limit outcomes.

Output per symbol: `historical_data/binance_footprint/derived/z2_6y_signals/<SYM>.parquet`
Combined panel:    `historical_data/binance_footprint/derived/z2_6y_signals_panel.parquet`
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import gc
import glob
import math
import os
from pathlib import Path
import sys
import time
from typing import Any

import duckdb
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from historical_data.paths import BINANCE_DIR, funding_path, klines_path, metrics_full_path  # noqa: E402
from liquidation_terminal.engine.liq_z2_tracker import Z2_CRYPTO_SYMBOLS, scan_candles_z2_state  # noqa: E402
from liquidation_terminal.engine.synth_liq_orderflow import (  # noqa: E402
    load_orderflow_bundle_for_symbol,
    predict_orderflow_liquidations_multires,
)
from liquidation_terminal.engine.z2_scores import score_z2_batch  # noqa: E402

CRYPTO_27: tuple[str, ...] = tuple(
    s for s in (
        "AAVE", "ADA", "ATOM", "AVAX", "BCH", "BNB", "BTC", "DASH", "DOGE", "DOT",
        "ETH", "FIL", "GRT", "LINK", "LTC", "NEAR", "NEO", "SOL", "TRX", "UNI",
        "VET", "XLM", "XMR", "XRP", "YFI", "ZEC", "ZRX",
    ) if s in Z2_CRYPTO_SYMBOLS
)
COMMODITY_6: tuple[str, ...] = ("CL", "COPPER", "XAG", "XAU", "XPD", "XPT")
ALL_33: tuple[str, ...] = (*CRYPTO_27, *COMMODITY_6)

OUT_DIR = BINANCE_DIR / "derived" / "z2_6y_signals"
PANEL_OUT = BINANCE_DIR / "derived" / "z2_6y_signals_panel.parquet"

# Keep 90 days before metrics_5m 2021-12-01 start so 4H EMA233 (39d) and m30 W288 (6d)
# are 100% warmed up at the exact first true-OI bar (2021-12-01 00:00 UTC).
CRYPTO_WARMUP_MIN_TS = 1630454400  # 2021-09-01T00:00:00Z
HORIZON_1M = 4320  # 72 hours of 1m resolution forward


def _ema_arr(vals: np.ndarray, period: int) -> np.ndarray:
    n = len(vals)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < period:
        return out
    alpha = 2.0 / (period + 1.0)
    seed = float(np.mean(vals[:period]))
    out[period - 1] = seed
    prev = seed
    for i in range(period, n):
        prev = alpha * float(vals[i]) + (1.0 - alpha) * prev
        out[i] = prev
    return out


def _rsi_arr(close: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(close)
    out = np.full(n, 50.0, dtype=np.float64)
    if n <= period:
        return out
    delta = np.diff(close, prepend=close[0])
    gain = np.maximum(delta, 0.0)
    loss = np.maximum(-delta, 0.0)
    avg_g = float(np.mean(gain[1 : period + 1]))
    avg_l = float(np.mean(loss[1 : period + 1]))
    for i in range(period, n):
        if i > period:
            avg_g = (avg_g * (period - 1) + gain[i]) / period
            avg_l = (avg_l * (period - 1) + loss[i]) / period
        if avg_l <= 1e-12:
            out[i] = 100.0 if avg_g > 0 else 50.0
        else:
            rs = avg_g / avg_l
            out[i] = 100.0 - (100.0 / (1.0 + rs))
    return out


def _causal_log_zscore(series: pd.Series, window: int = 96, min_periods: int = 20) -> pd.Series:
    s = pd.to_numeric(series, errors="coerce")
    vals = np.log1p(s.where(s >= 0.0))
    mu = vals.rolling(window, min_periods=min_periods).mean()
    sd = vals.rolling(window, min_periods=min_periods).std().clip(lower=0.10)
    return (vals - mu) / sd


def _rolling_hurst_vr4(close: np.ndarray, win: int = 48) -> np.ndarray:
    n = len(close)
    out = np.full(n, 0.5, dtype=np.float64)
    if n < win + 5:
        return out
    lr = np.diff(np.log(np.maximum(close, 1e-9)), prepend=np.log(max(close[0], 1e-9)))
    lr4 = pd.Series(lr).rolling(4).sum().to_numpy(dtype=np.float64)
    v1 = pd.Series(lr).rolling(win, min_periods=win).var().to_numpy(dtype=np.float64)
    v4 = pd.Series(lr4).rolling(win, min_periods=win).var().to_numpy(dtype=np.float64)
    ok = (v1 > 1e-14) & np.isfinite(v1) & np.isfinite(v4) & (v4 > 0.0)
    vr = np.where(ok, v4 / (4.0 * np.maximum(v1, 1e-14)), 1.0)
    h = 0.5 + np.log(np.clip(vr, 0.05, 8.0)) / (2.0 * math.log(4.0))
    return np.where(ok, np.clip(h, 0.05, 0.95), 0.5)


def _load_agg_footprint_30m(con: duckdb.DuckDBPyConnection, sym_pair: str, min_ts: int) -> pd.DataFrame:
    mon_dir = BINANCE_DIR / "raw" / "aggtrades_1m_ladder" / "monthly" / sym_pair
    tail_p = BINANCE_DIR / "raw" / "aggtrades_1m_ladder" / "daily_tail" / f"{sym_pair}_agg_footprint.parquet"
    sources: list[str] = []
    if mon_dir.is_dir() and any(mon_dir.glob("*.parquet")):
        sources.append(f"'{str(mon_dir)}/*.parquet'")
    if tail_p.exists():
        sources.append(f"'{str(tail_p)}'")
    if not sources:
        return pd.DataFrame()
    if len(sources) == 1:
        union_sql = f"SELECT bar_1m, price_bucket, buy_trades, sell_trades, buy_usd, sell_usd FROM read_parquet({sources[0]}) WHERE bar_1m >= {int(min_ts)}"
    else:
        union_sql = (
            f"SELECT bar_1m, price_bucket, buy_trades, sell_trades, buy_usd, sell_usd FROM read_parquet({sources[0]}) WHERE bar_1m >= {int(min_ts)} "
            f"UNION ALL "
            f"SELECT bar_1m, price_bucket, buy_trades, sell_trades, buy_usd, sell_usd FROM read_parquet({sources[1]}) WHERE bar_1m >= {int(min_ts)}"
        )
    q = f"""
        WITH raw AS (
            SELECT bar_1m, price_bucket,
                   MAX(buy_trades) AS bt, MAX(sell_trades) AS st,
                   MAX(buy_usd) AS bu, MAX(sell_usd) AS su
            FROM ({union_sql})
            GROUP BY bar_1m, price_bucket
        ),
        b30 AS (
            SELECT (bar_1m // 1800) * 1800 AS ts,
                   price_bucket,
                   SUM(bu) AS lv_b,
                   SUM(su) AS lv_s,
                   SUM(bt) AS lv_bt,
                   SUM(st) AS lv_st
            FROM raw
            GROUP BY 1, 2
        )
        SELECT ts,
               SUM(lv_b) AS fp_bUsd,
               SUM(lv_s) AS fp_sUsd,
               MAX(lv_b) AS fp_maxRowB,
               MAX(lv_s) AS fp_maxRowS,
               SUM(lv_bt) AS fp_buy_trades,
               SUM(lv_st) AS fp_sell_trades,
               SUM(CASE WHEN lv_b >= 3.0 * GREATEST(lv_s, 1.0) THEN lv_b ELSE 0.0 END) AS fp_b_imb_usd,
               SUM(CASE WHEN lv_s >= 3.0 * GREATEST(lv_b, 1.0) THEN lv_s ELSE 0.0 END) AS fp_s_imb_usd,
               arg_max(price_bucket, lv_b + lv_s) AS fp_poc,
               COUNT(*) AS fp_levels
        FROM b30
        GROUP BY ts
        ORDER BY ts
    """
    return con.execute(q).fetchdf()


def _resolve_1m_outcomes(
    k1_ts: np.ndarray,
    k1_o: np.ndarray,
    k1_h: np.ndarray,
    k1_l: np.ndarray,
    k1_c: np.ndarray,
    confirm_at: int,
    side: str,
    entry_px: float,
    risk_px: float,
) -> dict[str, Any]:
    """Minute-by-minute forward resolution starting at the first 1m bar >= confirm_at."""
    out: dict[str, Any] = {}
    i0 = int(np.searchsorted(k1_ts, confirm_at, side="left"))
    n_rem = len(k1_ts) - i0
    if n_rem < 30 or risk_px <= 0.0:
        out["has_full_72h"] = False
        return out
    i1 = min(len(k1_ts), i0 + HORIZON_1M)
    hi = k1_h[i0:i1]
    lo = k1_l[i0:i1]
    op = k1_o[i0:i1]
    cl = k1_c[i0:i1]
    m_len = len(hi)
    out["has_full_72h"] = bool(n_rem >= HORIZON_1M)
    out["fwd_1m_bars"] = int(m_len)

    is_long = side == "long"
    sgn = 1.0 if is_long else -1.0
    out["next_1m_open_gap_r"] = round(((float(op[0]) - entry_px) * sgn) / risk_px, 4)

    fav_r = ((hi - entry_px) * sgn) / risk_px
    adv_r = ((entry_px - lo) * sgn) / risk_px  # positive = adverse excursion in R

    # First-passage minutes for SL levels {0.75, 1.00, 1.25, 1.50}
    sl_mults = (0.75, 1.00, 1.25, 1.50)
    sl_mins: dict[float, int] = {}
    for sm in sl_mults:
        hits = np.flatnonzero(adv_r >= sm)
        t_hit = int(hits[0]) if len(hits) > 0 else m_len + 1
        sl_mins[sm] = t_hit
        out[f"t_sl_{int(round(sm * 100)):03d}"] = t_hit

    # First-passage minutes for TP levels {0.50, 0.75, 1.00, 1.25, 1.50, 2.00, 2.50, 3.00, 3.50}
    tp_mults = (0.50, 0.75, 1.00, 1.25, 1.50, 2.00, 2.50, 3.00, 3.50)
    tp_mins: dict[float, int] = {}
    for tm in tp_mults:
        hits = np.flatnonzero(fav_r >= tm)
        t_hit = int(hits[0]) if len(hits) > 0 else m_len + 1
        tp_mins[tm] = t_hit
        out[f"t_tp_{int(round(tm * 100)):03d}"] = t_hit

    # MFE & MAE strictly before 1.0R SL (inclusive up to stop minute if hit)
    t_sl1 = sl_mins[1.00]
    sl1_end = min(m_len, t_sl1 + 1) if t_sl1 < m_len else m_len
    # On the exact SL minute itself, pessimistic assumption: SL hit before new MFE on that same 1m bar
    mfe_end = t_sl1 if t_sl1 < m_len else m_len
    out["mfe_1m_r"] = round(float(np.max(fav_r[:mfe_end])) if mfe_end > 0 else 0.0, 4)
    out["mae_1m_r"] = round(-min(1.0, float(np.max(adv_r[:sl1_end]))) if sl1_end > 0 else 0.0, 4)
    out["end_r"] = round(float(((cl[-1] - entry_px) * sgn) / risk_px), 4)

    # Exact market Outcomes (pessimistic: t_tp < t_sl; same-minute tie = SL)
    for sm_key, t_sl in ((100, t_sl1), (125, sl_mins[1.25]), (150, sl_mins[1.50])):
        sm_r = sm_key / 100.0
        for tm in tp_mults:
            t_tp = tp_mins[tm]
            tag = f"mkt_tp{int(round(tm * 100)):03d}_sl{sm_key:03d}"
            if t_tp <= m_len and t_tp < t_sl:
                out[tag] = float(tm)
            elif t_sl <= m_len:
                out[tag] = -float(sm_r)
            else:
                out[tag] = float(np.clip(out["end_r"], -sm_r, tm))

    # Trailing BE / Soft-Cushion Outcomes (strict 1m bar sequence)
    # Specs: (name, tp_r, trig_r, lock_r)
    for nm, tp_r, trig_r, lock_r in (
        ("live_cush_350", 3.50, 1.50, -0.65),
        ("be_100_tp200", 2.00, 1.00, 0.02),
        ("be_075_tp150", 1.50, 0.75, 0.02),
        ("be_060_tp100", 1.00, 0.60, 0.02),
        ("be_050_tp100", 1.00, 0.50, 0.00),
        ("be_075_tp200", 2.00, 0.75, 0.02),
        ("be_100_tp350", 3.50, 1.00, 0.02),
    ):
        t_trig = tp_mins.get(trig_r, int(np.flatnonzero(fav_r >= trig_r)[0]) if np.any(fav_r >= trig_r) else m_len + 1)
        t_tp = tp_mins[tp_r]
        if t_tp < t_sl1 and t_tp <= m_len:
            # Did TP happen before or after trig? Either way if SL didn't hit before TP unless BE stopped it!
            if t_trig < t_tp:
                # Check if adverse retraced past lock_r strictly between (t_trig+1 .. t_tp) or tie on same bar
                sub_adv = adv_r[t_trig + 1 : t_tp + 1]
                be_hits = np.flatnonzero(sub_adv >= -lock_r)
                out[nm] = float(lock_r) if len(be_hits) > 0 else float(tp_r)
            else:
                out[nm] = float(tp_r)
        else:
            if t_trig < t_sl1 and t_trig < m_len:
                sub_adv = adv_r[t_trig + 1 :]
                be_hits = np.flatnonzero(sub_adv >= -lock_r)
                out[nm] = float(lock_r) if len(be_hits) > 0 else float(np.clip(out["end_r"], lock_r, tp_r))
            elif t_sl1 <= m_len:
                out[nm] = -1.0
            else:
                out[nm] = float(np.clip(out["end_r"], -1.0, tp_r))

    # Hybrid Scale-Out (exact 1m weighted outcomes)
    # 70% @ 0.75R + 30% @ (BE+0.02R -> 2.0R)
    r_runner_75 = out["be_075_tp200"] if tp_mins[0.75] < t_sl1 else -1.0
    if tp_mins[0.75] < t_sl1 and tp_mins[0.75] <= m_len:
        # runner moves SL to +0.02R at t_tp_075+1, seeks 2.0R
        sub_adv = adv_r[tp_mins[0.75] + 1 : min(m_len, tp_mins[2.00] + 1)]
        if np.any(sub_adv >= -0.02):
            r_run = 0.02
        elif tp_mins[2.00] <= m_len:
            r_run = 2.00
        else:
            r_run = float(np.clip(out["end_r"], 0.02, 2.00))
        out["hyb_70_075_200"] = round(0.70 * 0.75 + 0.30 * r_run, 4)
    elif t_sl1 <= m_len:
        out["hyb_70_075_200"] = -1.0
    else:
        out["hyb_70_075_200"] = float(np.clip(out["end_r"], -1.0, 2.00))

    # 70% @ 1.00R + 30% @ (BE+0.02R -> 2.50R)
    if tp_mins[1.00] < t_sl1 and tp_mins[1.00] <= m_len:
        sub_adv = adv_r[tp_mins[1.00] + 1 : min(m_len, tp_mins[2.50] + 1)]
        if np.any(sub_adv >= -0.02):
            r_run = 0.02
        elif tp_mins[2.50] <= m_len:
            r_run = 2.50
        else:
            r_run = float(np.clip(out["end_r"], 0.02, 2.50))
        out["hyb_70_100_250"] = round(0.70 * 1.00 + 0.30 * r_run, 4)
    elif t_sl1 <= m_len:
        out["hyb_70_100_250"] = -1.0
    else:
        out["hyb_70_100_250"] = float(np.clip(out["end_r"], -1.0, 2.50))

    # Pullback Limit Orders within 480 minutes (8h), cancelled if 1.0R SL hit before fill!
    # For limit pullback k toward SL: new_entry = P0 - sgn * k * risk_px (better price).
    # Same original SL price => distance_to_sl = (1.0 - k) * risk_px!
    # When sized to constant 1R dollar risk at new tighter SL OR kept constant lots:
    # We evaluate BOTH normalized risk (new 1.0R_lim = (1-k)*orig_risk) AND same-TP price!
    for k_pull in (0.20, 0.30, 0.40, 0.50):
        k_tag = int(round(k_pull * 100))
        lim_window = min(m_len, 480)
        # Fill when adv_r >= k_pull (and strictly adv_r < 1.0 before/at fill; tie at SL -> not filled/SL)
        fill_mask = adv_r[:lim_window] >= k_pull
        fills = np.flatnonzero(fill_mask)
        if len(fills) == 0 or (t_sl1 < int(fills[0])) or int(fills[0]) == t_sl1:
            out[f"lim{k_tag}_filled"] = False
            out[f"lim{k_tag}_fill_min"] = -1
            for tp_orig in (0.75, 1.00, 1.25, 1.50, 2.00):
                out[f"lim{k_tag}_samepx_tp{int(round(tp_orig*100)):03d}"] = 0.0
            for tp_orig in (0.75, 1.00, 1.25):
                out[f"lim{k_tag}_attr_tp{int(round(tp_orig*100)):03d}"] = 0.0
            continue
        f_idx = int(fills[0])
        out[f"lim{k_tag}_filled"] = True
        out[f"lim{k_tag}_fill_min"] = f_idx
        # Post-fill arrays starting strictly at next 1m bar f_idx + 1 (conservative against intra-minute double hit)
        if f_idx + 1 >= m_len:
            for tp_orig in (0.75, 1.00, 1.25, 1.50, 2.00):
                out[f"lim{k_tag}_samepx_tp{int(round(tp_orig*100)):03d}"] = 0.0
            for tp_orig in (0.75, 1.00, 1.25):
                out[f"lim{k_tag}_attr_tp{int(round(tp_orig*100)):03d}"] = 0.0
            continue
        # Post-fill SL hit against original SL (adv_r >= 1.0) OR wider 1.25R
        post_adv = adv_r[f_idx + 1 :]
        post_fav = fav_r[f_idx + 1 :]
        post_sl1 = np.flatnonzero(post_adv >= 1.0)
        t_psl1 = int(post_sl1[0]) if len(post_sl1) > 0 else len(post_adv) + 1
        end_from_lim = (float(((cl[-1] - entry_px) * sgn) / risk_px) + k_pull) / max(1.0 - k_pull, 0.25)

        # (A) Same-price TP targets: exit at original P0 + tp_orig*risk -> reward R_lim = (tp_orig + k) / (1 - k)
        for tp_orig in (0.75, 1.00, 1.25, 1.50, 2.00):
            r_lim_win = round((tp_orig + k_pull) / (1.0 - k_pull), 4)
            ptp = np.flatnonzero(post_fav >= tp_orig)
            t_ptp = int(ptp[0]) if len(ptp) > 0 else len(post_fav) + 1
            col = f"lim{k_tag}_samepx_tp{int(round(tp_orig*100)):03d}"
            if t_ptp <= len(post_fav) and t_ptp < t_psl1:
                out[col] = r_lim_win
            elif t_psl1 <= len(post_adv):
                out[col] = -1.0
            else:
                out[col] = round(float(np.clip(end_from_lim, -1.0, r_lim_win)), 4)

        # (B) Constant-original-ATR TP from filled limit price: target fav = tp_orig - k_pull (closer target!)
        # Scaled by limit SL distance (1 - k_pull): reward R_lim = tp_orig / (1 - k_pull)
        for tp_orig in (0.75, 1.00, 1.25):
            r_lim_win = round(tp_orig / (1.0 - k_pull), 4)
            req_fav = tp_orig - k_pull  # fav measured from P0
            ptp = np.flatnonzero(post_fav >= req_fav)
            t_ptp = int(ptp[0]) if len(ptp) > 0 else len(post_fav) + 1
            col = f"lim{k_tag}_attr_tp{int(round(tp_orig*100)):03d}"
            if t_ptp <= len(post_fav) and t_ptp < t_psl1:
                out[col] = r_lim_win
            elif t_psl1 <= len(post_adv):
                out[col] = -1.0
            else:
                out[col] = round(float(np.clip(end_from_lim, -1.0, r_lim_win)), 4)

    return out


def build_symbol_signals(sym: str, *, force: bool = False) -> dict[str, Any]:
    t0 = time.perf_counter()
    sym_u = sym.upper().strip()
    sym_pair = f"{sym_u}USDT"
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_p = OUT_DIR / f"{sym_u}.parquet"
    if out_p.exists() and not force:
        n_rows = len(pd.read_parquet(out_p, columns=["sym"]))
        return {"sym": sym_u, "status": "cached", "signals": n_rows, "sec": round(time.perf_counter() - t0, 2)}

    k1_p = klines_path(sym_pair, "1M")
    m5_p = metrics_full_path(sym_pair)
    fr_p = funding_path(sym_pair)
    if not k1_p.exists() or not m5_p.exists():
        return {"sym": sym_u, "status": "missing_raw", "signals": 0, "sec": 0.0}

    con = duckdb.connect()
    min_ts = CRYPTO_WARMUP_MIN_TS if sym_u in CRYPTO_27 else 0
    k1_df = con.execute(
        f"SELECT bar_1m, open, high, low, close, volume, count, taker_buy_vol FROM '{str(k1_p)}' WHERE bar_1m >= {min_ts} ORDER BY bar_1m"
    ).fetchdf()
    m5_df = con.execute(
        f"SELECT ts, oi_coin, oi_usd, top_ls, global_ls, taker_ls FROM '{str(m5_p)}' WHERE ts >= {max(0, min_ts - 7200)} ORDER BY ts"
    ).fetchdf()
    fr_df = (
        con.execute(f"SELECT ts AS fts, funding_rate AS fr_o FROM '{str(fr_p)}' WHERE ts >= {max(0, min_ts - 28800)} ORDER BY ts").fetchdf()
        if fr_p.exists() else pd.DataFrame(columns=["fts", "fr_o"])
    )
    if len(k1_df) < 10000 or len(m5_df) < 1000:
        con.close()
        return {"sym": sym_u, "status": "too_short", "signals": 0, "sec": round(time.perf_counter() - t0, 2)}

    fp30_df = _load_agg_footprint_30m(con, sym_pair, min_ts)
    con.register("k1_tbl", k1_df)
    df30 = con.execute(
        """
        SELECT
            (bar_1m // 1800) * 1800 AS ts,
            ((bar_1m // 1800) * 1800) + 1800 AS close_ts,
            arg_min(open, bar_1m) AS o,
            MAX(high) AS h,
            MIN(low) AS l,
            arg_max(close, bar_1m) AS c,
            SUM(volume) AS vol,
            SUM(taker_buy_vol) AS tbv,
            SUM(volume * close) AS qvol,
            SUM(taker_buy_vol * close) AS tbv_qvol,
            SUM(count)::BIGINT AS trades_cnt,
            COUNT(DISTINCT bar_1m) AS observed_minutes
        FROM k1_tbl
        GROUP BY 1, 2
        ORDER BY 1
        """
    ).fetchdf()
    df30["is_closed"] = df30["observed_minutes"] == 30

    h4_df = con.execute(
        """
        SELECT
            (bar_1m // 14400) * 14400 AS time,
            arg_min(open, bar_1m) AS open,
            MAX(high) AS high,
            MIN(low) AS low,
            arg_max(close, bar_1m) AS close,
            COUNT(DISTINCT bar_1m) AS obs
        FROM k1_tbl
        GROUP BY 1
        HAVING obs = 240
        ORDER BY 1
        """
    ).fetchdf()
    con.close()

    df30 = pd.merge_asof(
        df30.sort_values("close_ts"),
        m5_df.sort_values("ts").rename(columns={"ts": "mts"}),
        left_on="close_ts",
        right_on="mts",
        direction="backward",
        allow_exact_matches=False,
        tolerance=900,
    )
    if len(fr_df) > 0:
        df30 = pd.merge_asof(df30.sort_values("ts"), fr_df.sort_values("fts"), left_on="ts", right_on="fts", direction="backward").drop(columns=["fts"])
    else:
        df30["fr_o"] = 0.0
    df30["oi_c"] = df30["oi_usd"]

    if len(fp30_df) > 0:
        df30 = df30.merge(fp30_df, on="ts", how="left")
    for c_name in ("fp_bUsd", "fp_sUsd", "fp_maxRowB", "fp_maxRowS", "fp_buy_trades", "fp_sell_trades", "fp_b_imb_usd", "fp_s_imb_usd", "fp_poc", "fp_levels"):
        if c_name not in df30.columns:
            df30[c_name] = np.nan

    # Exact live-parity multires orderflow liquidation synthesis
    of_bundle = load_orderflow_bundle_for_symbol(sym_u, prefer_oi_normalized_for_binance_only=True)
    syn = predict_orderflow_liquidations_multires(
        df30,
        tf_name="m30",
        k1_df=k1_df,
        metrics_5m_df=m5_df,
        oi_is_coin=False,
        bundle=of_bundle,
        prefer_multi_venue=False,
    )
    df30["synthLongLiqUsd"] = syn["algo_l"]
    df30["synthShortLiqUsd"] = syn["algo_s"]
    df30["intra_mdd"] = syn["intra_mdd"]
    df30["intra_mru"] = syn["intra_mru"]

    # Precompute causal bar-level quantitative & microstructure features
    c_arr = df30["c"].to_numpy(dtype=np.float64)
    o_arr = df30["o"].to_numpy(dtype=np.float64)
    h_arr = df30["h"].to_numpy(dtype=np.float64)
    l_arr = df30["l"].to_numpy(dtype=np.float64)
    qv_arr = np.maximum(df30["qvol"].to_numpy(dtype=np.float64), 1.0)
    tbvq_arr = np.clip(df30["tbv_qvol"].to_numpy(dtype=np.float64), 0.0, qv_arr)
    rng_arr = np.maximum(h_arr - l_arr, 1e-12)
    tr_arr = np.maximum(h_arr - l_arr, np.maximum(np.abs(h_arr - np.roll(c_arr, 1)), np.abs(l_arr - np.roll(c_arr, 1))))
    tr_arr[0] = h_arr[0] - l_arr[0]
    atr14 = pd.Series(tr_arr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy(dtype=np.float64)

    df30["atr14"] = atr14
    df30["atr_pct"] = atr14 / np.maximum(c_arr, 1e-9)
    df30["atrp_60"] = pd.Series(atr14).rolling(60, min_periods=15).rank(pct=True).fillna(0.5)
    log_r = np.log(np.maximum(c_arr, 1e-9) / np.maximum(np.roll(c_arr, 1), 1e-9))
    log_r[0] = 0.0
    sd16 = pd.Series(log_r).rolling(16, min_periods=8).std().to_numpy(dtype=np.float64)
    sd96 = pd.Series(log_r).rolling(96, min_periods=24).std().to_numpy(dtype=np.float64)
    df30["vol_comp"] = np.where(sd96 > 1e-12, sd16 / sd96, 1.0)
    df30["kurt_48"] = pd.Series(log_r).rolling(48, min_periods=24).kurt().fillna(0.0)
    df30["hurst_vr4_48"] = _rolling_hurst_vr4(c_arr, 48)
    df30["rsi14_m30"] = _rsi_arr(c_arr, 14)
    df30["rsi2_m30"] = _rsi_arr(c_arr, 2)
    df30["ema21_dist_atr"] = (c_arr - _ema_arr(c_arr, 21)) / np.maximum(atr14, 1e-12)
    df30["ema89_dist_atr"] = (c_arr - _ema_arr(c_arr, 89)) / np.maximum(atr14, 1e-12)
    df30["ret_4h_atr"] = (c_arr - pd.Series(c_arr).shift(8).fillna(c_arr[0]).to_numpy()) / np.maximum(atr14, 1e-12)
    df30["ret_12h_atr"] = (c_arr - pd.Series(c_arr).shift(24).fillna(c_arr[0]).to_numpy()) / np.maximum(atr14, 1e-12)
    df30["ret_24h_atr"] = (c_arr - pd.Series(c_arr).shift(48).fillna(c_arr[0]).to_numpy()) / np.maximum(atr14, 1e-12)
    df30["ret_72h_atr"] = (c_arr - pd.Series(c_arr).shift(144).fillna(c_arr[0]).to_numpy()) / np.maximum(atr14, 1e-12)

    df30["clv"] = (2.0 * c_arr - h_arr - l_arr) / rng_arr
    df30["body_atr"] = np.abs(c_arr - o_arr) / np.maximum(atr14, 1e-12)
    df30["rng_atr"] = rng_arr / np.maximum(atr14, 1e-12)
    df30["wick_hi_pct"] = (h_arr - np.maximum(o_arr, c_arr)) / rng_arr
    df30["wick_lo_pct"] = (np.minimum(o_arr, c_arr) - l_arr) / rng_arr

    df30["taker_delta_pct"] = (2.0 * tbvq_arr - qv_arr) / qv_arr * 100.0
    oi_eff = pd.to_numeric(df30["oi_usd"], errors="coerce").where(lambda s: s > 0.0)
    df30["oi_chg_1b"] = (oi_eff.pct_change(1, fill_method=None) * 100.0).replace([np.inf, -np.inf], np.nan).fillna(0.0)
    df30["oi_chg_3b"] = (oi_eff.pct_change(3, fill_method=None) * 100.0).replace([np.inf, -np.inf], np.nan).fillna(0.0)
    df30["oi_chg_6b"] = (oi_eff.pct_change(6, fill_method=None) * 100.0).replace([np.inf, -np.inf], np.nan).fillna(0.0)
    df30["oi_chg_12b"] = (oi_eff.pct_change(12, fill_method=None) * 100.0).replace([np.inf, -np.inf], np.nan).fillna(0.0)
    df30["top_ls_chg_3b"] = (pd.to_numeric(df30["top_ls"], errors="coerce").diff(3)).fillna(0.0)
    df30["ls_div"] = (pd.to_numeric(df30["top_ls"], errors="coerce") - pd.to_numeric(df30["global_ls"], errors="coerce")).fillna(0.0)
    df30["delev_ratio"] = -df30["oi_chg_1b"] / np.maximum(np.abs(df30["taker_delta_pct"]), 0.5)

    fp_b = df30["fp_bUsd"].fillna(0.0)
    fp_s = df30["fp_sUsd"].fillna(0.0)
    fp_bi = df30["fp_b_imb_usd"].fillna(0.0)
    fp_si = df30["fp_s_imb_usd"].fillna(0.0)
    fp_bt = df30["fp_buy_trades"].fillna(0.0)
    fp_st = df30["fp_sell_trades"].fillna(0.0)
    df30["fp_delta_pct"] = np.where((fp_b + fp_s) > 0, (fp_b - fp_s) / (fp_b + fp_s) * 100.0, np.nan)
    df30["fp_imb_ratio"] = np.where((fp_bi + fp_si) > 0, (fp_bi - fp_si) / (fp_bi + fp_si), np.nan)
    df30["fp_trades_imb"] = np.where((fp_bt + fp_st) > 0, (fp_bt - fp_st) / (fp_bt + fp_st), np.nan)
    df30["fp_poc_pos"] = np.where(df30["fp_poc"].notna(), (df30["fp_poc"] - l_arr) / rng_arr, np.nan)

    # Causal Z2 score batch + UTC Day VWAP Z
    candles = df30[["ts", "o", "h", "l", "c", "vol", "qvol", "is_closed", "synthLongLiqUsd", "synthShortLiqUsd", "fr_o", "top_ls", "atr14"]].rename(
        columns={
            "ts": "time", "o": "open", "h": "high", "l": "low", "c": "close",
            "is_closed": "isClosed", "fr_o": "fr", "top_ls": "topLs", "atr14": "atr",
        }
    ).assign(liqSource="synth_of")
    # Also compute UTC-day VWZ matching inhouse_liq_engine attach_bar_context so Z2 scanner sees true vwz!
    days = df30["ts"].to_numpy(dtype=np.int64) // 86400
    vwz_arr = np.zeros(len(df30), dtype=np.float64)
    day_chg = np.flatnonzero(np.diff(days, prepend=-1))
    day_ends = np.append(day_chg[1:], len(days))
    tp_arr = (h_arr + l_arr + c_arr) / 3.0
    for ds, de in zip(day_chg, day_ends):
        spv = 0.0
        spv2 = 0.0
        sv = 0.0
        for i in range(ds, de):
            q = float(qv_arr[i])
            tp = float(tp_arr[i])
            sv += q
            spv += tp * q
            spv2 += tp * tp * q
            if sv > 0.0:
                m = spv / sv
                var = max(0.0, spv2 / sv - m * m)
                sd = math.sqrt(var)
                vwz_arr[i] = (c_arr[i] - m) / sd if sd > 1e-12 else 0.0
    candles["vwz"] = vwz_arr
    df30["vwz"] = vwz_arr

    rows = candles.to_dict("records")
    scores = score_z2_batch(rows, bar_sec=1800, allow_forming=False)
    long_z_arr = np.full(len(rows), np.nan, dtype=np.float64)
    short_z_arr = np.full(len(rows), np.nan, dtype=np.float64)
    for idx_r, (r, sc) in enumerate(zip(rows, scores)):
        r["strategyZ"] = sc
        if sc.get("long"):
            long_z_arr[idx_r] = float(sc["long"]["z"])
        if sc.get("short"):
            short_z_arr[idx_r] = float(sc["short"]["z"])
    df30["z_long_liq"] = long_z_arr
    df30["z_short_liq"] = short_z_arr

    h4_df = h4_df.assign(isClosed=True)
    h4_c = h4_df["close"].to_numpy(dtype=np.float64)
    h4_df["h4_ema233"] = _ema_arr(h4_c, 233)
    h4_df["h4_rsi14"] = _rsi_arr(h4_c, 14)
    h4_df["h4_ema233_slope6"] = h4_df["h4_ema233"] - pd.Series(h4_df["h4_ema233"]).shift(6)
    h4_df["h4_close_ts"] = h4_df["time"].to_numpy(dtype=np.int64) + 14400
    trend_raw = h4_df[["time", "open", "high", "low", "close", "isClosed"]].to_dict("records")

    scan_res = scan_candles_z2_state(
        sym_u,
        rows,
        trend_raw,
        cutoff=10**12,
        narrative_bias=None,
        allow_sqz=False,
        enabled=True,
        markov_bidir=True,
        tail_is_forming=False,
    )
    sigs = scan_res["signals"]
    if not sigs:
        out_p.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(columns=["sym"]).to_parquet(out_p, index=False)
        return {"sym": sym_u, "status": "no_signals", "signals": 0, "sec": round(time.perf_counter() - t0, 2)}

    # Build fast lookup maps for bar context at spikeAt & confirmBarAt
    ts_to_row = df30.set_index("ts")
    h4_lookup = h4_df[["h4_close_ts", "h4_ema233", "h4_rsi14", "h4_ema233_slope6"]].dropna(subset=["h4_ema233"]).sort_values("h4_close_ts")

    k1_ts = k1_df["bar_1m"].to_numpy(dtype=np.int64)
    k1_o = k1_df["open"].to_numpy(dtype=np.float64)
    k1_h = k1_df["high"].to_numpy(dtype=np.float64)
    k1_l = k1_df["low"].to_numpy(dtype=np.float64)
    k1_c = k1_df["close"].to_numpy(dtype=np.float64)

    enriched: list[dict[str, Any]] = []
    min_true_oi_ts = int(m5_df["ts"].min())
    is_crypto = sym_u in CRYPTO_27
    asset_class = "CRYPTO" if is_crypto else "COMMODITY"

    for s in sigs:
        confirm_at = int(s["confirmedAt"])
        confirm_bar_ts = int(s["confirmBarAt"])
        spike_ts = int(s["spikeAt"])
        if is_crypto and spike_ts < min_true_oi_ts + 86400:
            # Drop warmup period before real metrics_5m OI settled cleanly
            continue
        if confirm_bar_ts not in ts_to_row.index or spike_ts not in ts_to_row.index:
            continue

        cb = ts_to_row.loc[confirm_bar_ts]
        sb = ts_to_row.loc[spike_ts]
        side = str(s["side"])
        entry_px = float(s["confirmClose"])
        sl_px = float(s["sl"])
        risk_px = abs(entry_px - sl_px)
        atr_v = float(s["atr"])

        # Causal 4H lookup strictly <= confirm_at
        h4_idx = int(np.searchsorted(h4_lookup["h4_close_ts"].to_numpy(dtype=np.int64), confirm_at, side="right")) - 1
        h4_rsi = float(h4_lookup["h4_rsi14"].iloc[h4_idx]) if h4_idx >= 0 else 50.0
        h4_slope_atr = (
            float(h4_lookup["h4_ema233_slope6"].iloc[h4_idx]) / max(atr_v, 1e-12)
            if h4_idx >= 0 and pd.notna(h4_lookup["h4_ema233_slope6"].iloc[h4_idx])
            else 0.0
        )

        outcome = _resolve_1m_outcomes(k1_ts, k1_o, k1_h, k1_l, k1_c, confirm_at, side, entry_px, risk_px)
        if not outcome.get("has_full_72h"):
            continue

        same_z_key = "z_short_liq" if side == "short" else "z_long_liq"
        opp_z_key = "z_long_liq" if side == "short" else "z_short_liq"

        row: dict[str, Any] = {
            "sym": sym_u,
            "asset_class": asset_class,
            "side": side,
            "spikeAt": spike_ts,
            "confirmBarAt": confirm_bar_ts,
            "confirmedAt": confirm_at,
            "entry": entry_px,
            "sl": sl_px,
            "tp35": float(s["tp2r"]),
            "atr": atr_v,
            "risk_px": risk_px,
            "risk_bps": round(risk_px / max(entry_px, 1e-9) * 10000.0, 2),
            "zScore": float(s["zScore"]),
            "liquidationUsd": float(s["liquidationUsd"]),
            "volZ": float(s.get("volZ") or 0.0),
            "bosDelayBars": float(s.get("bosDelayBars") or 0.0),
            "ema233Aligned": bool(s["ema233Aligned"]),
            "dEma233Atr": float(s["dEma233Atr"]) if s.get("dEma233Atr") is not None else np.nan,
            "markovState": str(s.get("markovState") or ""),
            "markovAligned": bool(s.get("markovAligned")),
            "crowdingAligned": bool(s.get("crowdingAligned")),
            "convictionTier": str(s.get("convictionTier") or "A"),
            "fr_bps": float(s["frBps"]) if s.get("frBps") is not None else 0.0,
            "vwz": float(s["vwz"]) if s.get("vwz") is not None else 0.0,
            "topLs": float(cb["top_ls"]) if pd.notna(cb["top_ls"]) else np.nan,
            "globalLs": float(cb["global_ls"]) if pd.notna(cb["global_ls"]) else np.nan,
            "takerLs": float(cb["taker_ls"]) if pd.notna(cb["taker_ls"]) else np.nan,
            "lsDiv": float(cb["ls_div"]),
            "oiUsd": float(cb["oi_usd"]) if pd.notna(cb["oi_usd"]) else np.nan,
            "oiChg1b": float(cb["oi_chg_1b"]),
            "oiChg3b": float(cb["oi_chg_3b"]),
            "oiChg6b": float(cb["oi_chg_6b"]),
            "oiChg12b": float(cb["oi_chg_12b"]),
            "topLsChg3b": float(cb["top_ls_chg_3b"]),
            "delevRatio": float(cb["delev_ratio"]),
            "spkOiChg1b": float(sb["oi_chg_1b"]),
            "spkDelevRatio": float(sb["delev_ratio"]),
            "spkOppZ": float(sb[opp_z_key]) if pd.notna(sb[opp_z_key]) else 0.0,
            "cfmSameZ": float(cb[same_z_key]) if pd.notna(cb[same_z_key]) else 0.0,
            "cfmOppZ": float(cb[opp_z_key]) if pd.notna(cb[opp_z_key]) else 0.0,
            "takerDeltaPct": float(cb["taker_delta_pct"]),
            "spkTakerDeltaPct": float(sb["taker_delta_pct"]),
            "fpDeltaPct": float(cb["fp_delta_pct"]) if pd.notna(cb["fp_delta_pct"]) else np.nan,
            "fpImbRatio": float(cb["fp_imb_ratio"]) if pd.notna(cb["fp_imb_ratio"]) else np.nan,
            "fpTradesImb": float(cb["fp_trades_imb"]) if pd.notna(cb["fp_trades_imb"]) else np.nan,
            "fpPocPos": float(cb["fp_poc_pos"]) if pd.notna(cb["fp_poc_pos"]) else np.nan,
            "spkFpDeltaPct": float(sb["fp_delta_pct"]) if pd.notna(sb["fp_delta_pct"]) else np.nan,
            "spkFpImbRatio": float(sb["fp_imb_ratio"]) if pd.notna(sb["fp_imb_ratio"]) else np.nan,
            "spkFpPocPos": float(sb["fp_poc_pos"]) if pd.notna(sb["fp_poc_pos"]) else np.nan,
            "intraMdd": float(sb["intra_mdd"]),
            "intraMru": float(sb["intra_mru"]),
            "atrPct": float(cb["atr_pct"]),
            "atrp60": float(cb["atrp_60"]),
            "volComp": float(cb["vol_comp"]),
            "kurt48": float(cb["kurt_48"]),
            "hurst48": float(cb["hurst_vr4_48"]),
            "rsi14_m30": float(cb["rsi14_m30"]),
            "rsi2_m30": float(cb["rsi2_m30"]),
            "h4Rsi14": h4_rsi,
            "h4EmaSlopeAtr": h4_slope_atr,
            "ema21DistAtr": float(cb["ema21_dist_atr"]) if pd.notna(cb["ema21_dist_atr"]) else 0.0,
            "ema89DistAtr": float(cb["ema89_dist_atr"]) if pd.notna(cb["ema89_dist_atr"]) else 0.0,
            "ret4hAtr": float(cb["ret_4h_atr"]),
            "ret12hAtr": float(cb["ret_12h_atr"]),
            "ret24hAtr": float(cb["ret_24h_atr"]),
            "ret72hAtr": float(cb["ret_72h_atr"]),
            "clv": float(cb["clv"]),
            "bodyAtr": float(cb["body_atr"]),
            "rngAtr": float(cb["rng_atr"]),
            "wickHiPct": float(cb["wick_hi_pct"]),
            "wickLoPct": float(cb["wick_lo_pct"]),
            "spkClv": float(sb["clv"]),
            "spkBodyAtr": float(sb["body_atr"]),
            "spkRngAtr": float(sb["rng_atr"]),
            "spkWickHiPct": float(sb["wick_hi_pct"]),
            "spkWickLoPct": float(sb["wick_lo_pct"]),
        }
        row.update(outcome)
        enriched.append(row)

    out_df = pd.DataFrame(enriched)
    out_df.to_parquet(out_p, index=False)
    del k1_df, m5_df, df30, h4_df, rows, fp30_df
    gc.collect()
    return {"sym": sym_u, "status": "ok", "signals": len(out_df), "sec": round(time.perf_counter() - t0, 2)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", nargs="*", default=None, help="Specific symbols (default: ALL 33)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    syms = [s.upper() for s in args.symbols] if args.symbols else list(ALL_33)
    t_all = time.perf_counter()
    results = []
    if args.workers <= 1 or len(syms) == 1:
        for s in syms:
            r = build_symbol_signals(s, force=args.force)
            print(f"[{r['sym']}] status={r['status']} signals={r['signals']} ({r['sec']}s)", flush=True)
            results.append(r)
    else:
        with ProcessPoolExecutor(max_workers=args.workers) as ex:
            futs = {ex.submit(build_symbol_signals, s, force=args.force): s for s in syms}
            for f in as_completed(futs):
                r = f.result()
                print(f"[{r['sym']}] status={r['status']} signals={r['signals']} ({r['sec']}s)", flush=True)
                results.append(r)

    if len(syms) > 1 or PANEL_OUT.exists():
        parts = []
        for p in sorted(OUT_DIR.glob("*.parquet")):
            d = pd.read_parquet(p)
            if len(d) > 0 and "confirmBarAt" in d.columns:
                parts.append(d)
        if parts:
            panel = pd.concat(parts, ignore_index=True).sort_values(["confirmedAt", "sym", "side"]).reset_index(drop=True)
            panel.to_parquet(PANEL_OUT, index=False)
            print(f"\nSAVED PANEL: {PANEL_OUT} rows={len(panel)} syms={panel['sym'].nunique()} elapsed={time.perf_counter()-t_all:.1f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
