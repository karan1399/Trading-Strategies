#!/usr/bin/env python3
"""Multi-TF (`15M / 30M / 1H`) Delta Exchange India $3,000 Z2+BOS Backtest & Monte Carlo.

Reads ONLY the canonical zero-lookahead dump `historical_data/terminal_liq_dump/{15M,30M,1H}/<SYM>.parquet`
plus `1m` OHLC (`historical_data/binance_footprint/derived/m1_ohlc/<SYM>USDT_m1.parquet`, column `bar_1m`)
for adverse-first intra-minute bracket & `STEP3_PRO50` trailing-SL replay.

Outputs:
  - liquidation_terminal/reports/delta_3k_mtf_backtest_2026-12-18.json
  - liquidation_terminal/reports/delta_3k_mtf_backtest_2026-12-18.md
  - Optional ASCII-labeled matplotlib PNG (`--plot-out <path>`)
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import time
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import norm

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from historical_data.paths import BINANCE_DIR, TERMINAL_DUMP_DIR, terminal_dump_path  # noqa: E402
from liquidation_terminal.engine.liq_z2_tracker import (  # noqa: E402
    Z2_CONFIRMATION_BARS,
    Z2_CRYPTO_MIN_LIQ_USD,
    Z2_LONG_MIN_Z,
    Z2_MAX_PRE1H_MOVE_ATR,
    Z2_MAX_VWZ_CHASE_EXT,
    Z2_SHORT_MIN_Z,
    Z2_SL_ATR_MULT,
)

DELTA_11: tuple[str, ...] = ("BTC", "ETH", "SOL", "XRP", "XAU", "XAG", "LINK", "AAVE", "UNI", "LTC", "BCH")
METALS_SET: frozenset[str] = frozenset(("XAU", "XAG", "XPT", "XPD"))
TF_BAR_SEC: dict[str, int] = {"15M": 900, "30M": 1800, "1H": 3600}

# Verified live Delta Exchange India L2 RT taker costs ($1K order size, bps) from prior live book probe.
# Post-only maker RT fee: crypto 2+2 = 4.0 bps; metals 1+1 = 2.0 bps.
TAKER_RT_BPS: dict[str, float] = {
    "BTC": 10.11,
    "ETH": 10.67,
    "SOL": 11.94,
    "XRP": 12.61,
    "XAU": 2.08,
    "XAG": 4.34,
    "LINK": 12.58,
    "AAVE": 13.17,
    "UNI": 17.06,
    "LTC": 14.85,
    "BCH": 11.69,
}
MAKER_RT_BPS: dict[str, float] = {s: (2.0 if s in METALS_SET else 4.0) for s in DELTA_11}
# Contract min-notional USD observed live on Delta India (for $3K sizing check)
DELTA_MIN_NOTIONAL_USD: dict[str, float] = {
    "BTC": 45.53,
    "ETH": 14.94,
    "SOL": 56.75,
    "XRP": 0.77,
    "XAU": 3.64,
    "XAG": 4.28,
    "LINK": 7.76,
    "AAVE": 94.52,
    "UNI": 4.14,
    "LTC": 4.12,
    "BCH": 1.77,
}

IS_CUTOFF_TS = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())
OOS2_START_TS = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
HORIZON_1M = 7200  # 120h (5 days) max replay window for 15M/30M/1H 5.0R runners
MAX_ATR_PCT = 0.025
MAX_EMA233_ATR = 30.0
MAX_COST_SL_RATIO = 0.18
SL_STEP3_CFG = {
    "be_trigger_r": 1.50,
    "be_lock_r": -0.65,
    "mid_trigger_r": 2.00,
    "mid_lock_r": 0.35,
    "runner_trigger_r": 3.00,
    "runner_floor_r": 1.50,
    "runner_atr_mult": 1.50,
}


def _compute_utc_day_vwap(ts: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray, vol: np.ndarray) -> np.ndarray:
    n = len(ts)
    out = np.zeros(n, dtype=np.float64)
    if n == 0:
        return out
    days = ts // 86400
    tp = (h + l + c) / 3.0
    w = np.maximum(vol, 1e-6)
    chg = np.flatnonzero(np.diff(days, prepend=-1))
    ends = np.append(chg[1:], n)
    for s, e in zip(chg, ends):
        cw = np.cumsum(w[s:e])
        cv = np.cumsum(w[s:e] * tp[s:e])
        out[s:e] = cv / cw
    return out


def _detect_signals(
    df: pd.DataFrame,
    sym: str,
    bar_sec: int,
    *,
    sides: tuple[str, ...] = ("short", "long"),
    long_min_z: float = Z2_LONG_MIN_Z,
    max_bos_delay: int = Z2_CONFIRMATION_BARS,
    min_spike_vol_z: float = 0.5,
    legend_trap_veto: bool = True,
) -> list[dict[str, Any]]:
    """Causal Z>2 + BOS signal scanner operating strictly on canonical dump columns."""
    ts = df["ts"].to_numpy(dtype=np.int64)
    h = df["high"].to_numpy(dtype=np.float64)
    l = df["low"].to_numpy(dtype=np.float64)
    c = df["close"].to_numpy(dtype=np.float64)
    vol = df["volume"].to_numpy(dtype=np.float64)
    lz = df["long_z"].to_numpy(dtype=np.float64)
    sz = df["short_z"].to_numpy(dtype=np.float64)
    le = df["long_eligible"].to_numpy(dtype=bool)
    se = df["short_eligible"].to_numpy(dtype=bool)
    ll = df["long_liq_usd"].to_numpy(dtype=np.float64)
    sl_u = df["short_liq_usd"].to_numpy(dtype=np.float64)
    atr = df["atr14"].to_numpy(dtype=np.float64)
    atr_pct = df["atr_pct"].to_numpy(dtype=np.float64)
    h4_e233 = df["h4_ema233"].to_numpy(dtype=np.float64)
    vwz = df["vwz"].to_numpy(dtype=np.float64)
    trap_b = df["cg_trap_b"].to_numpy(dtype=bool) if "cg_trap_b" in df.columns else np.zeros(len(df), dtype=bool)
    trap_s = df["cg_trap_s"].to_numpy(dtype=bool) if "cg_trap_s" in df.columns else np.zeros(len(df), dtype=bool)
    vol_z_arr = df["vol_z"].to_numpy(dtype=np.float64) if "vol_z" in df.columns else np.full(len(df), 1.0, dtype=np.float64)
    day_vwap = _compute_utc_day_vwap(ts, h, l, c, vol)

    is_crypto = sym not in METALS_SET
    min_liq = Z2_CRYPTO_MIN_LIQ_USD if is_crypto else 0.0
    bars_1h = max(1, 3600 // bar_sec)
    n = len(df)
    watches: dict[str, dict[str, Any]] = {}
    sigs: list[dict[str, Any]] = []

    for i in range(n):
        ti = int(ts[i])
        if i > 0 and ti - int(ts[i - 1]) != bar_sec:
            watches.clear()

        ci = float(c[i])
        hi = float(h[i])
        li = float(l[i])
        ai = float(atr[i]) if np.isfinite(atr[i]) and atr[i] > 0 else max(hi - li, ci * 0.002)
        e233 = float(h4_e233[i])
        vw = float(day_vwap[i])
        vzi = float(vwz[i]) if np.isfinite(vwz[i]) else 0.0
        has_e233 = math.isfinite(e233) and e233 > 0.0

        # 1) Check pending BOS confirmations first (spike bar itself cannot confirm on same bar)
        for sd in sides:
            w = watches.get(sd)
            if w is None:
                continue
            is_short = sd == "short"
            bars_ago = (ti - int(w["spike_ts"])) // bar_sec
            if bars_ago > max_bos_delay:
                watches.pop(sd, None)
                continue
            broke = (ci < w["spike_low"]) if is_short else (ci > w["spike_high"])
            if not broke or not has_e233:
                continue
            trend_ok = (ci < e233) if is_short else (ci > e233)
            if not trend_ok:
                continue
            d_e233 = abs(ci - e233) / max(ai, 1e-12)
            if d_e233 > MAX_EMA233_ATR:
                continue
            if not (math.isfinite(atr_pct[i]) and atr_pct[i] <= MAX_ATR_PCT):
                continue
            # Day VWAP & VWZ chase gates matching liq_z2_tracker.py
            if (not is_short) and vw > 0.0 and ci >= vw:
                continue
            if is_short and vzi < -Z2_MAX_VWZ_CHASE_EXT:
                continue
            if (not is_short) and vzi > Z2_MAX_VWZ_CHASE_EXT:
                continue
            # Pre-1h chase filter
            j_prev = i - bars_1h
            if j_prev >= 0 and (ti - int(ts[j_prev])) <= 2 * 3600 + 60:
                mv = ((float(c[j_prev]) - ci) if is_short else (ci - float(c[j_prev]))) / max(ai, 1e-12)
                if mv > Z2_MAX_PRE1H_MOVE_ATR:
                    continue

            spk_i = int(w["spike_idx"])
            opp_trap = bool(np.any(trap_b[spk_i : i + 1])) if is_short else bool(np.any(trap_s[spk_i : i + 1]))
            aln_trap = bool(np.any(trap_s[spk_i : i + 1])) if is_short else bool(np.any(trap_b[spk_i : i + 1]))
            watches.pop(sd, None)
            if legend_trap_veto and opp_trap:
                continue

            risk_px = Z2_SL_ATR_MULT * ai
            sl_px = (ci + risk_px) if is_short else (ci - risk_px)
            sigs.append({
                "sym": sym,
                "side": sd,
                "spike_idx": spk_i,
                "confirm_idx": i,
                "spike_ts": int(w["spike_ts"]),
                "confirm_ts": ti + bar_sec,
                "entry": ci,
                "sl": sl_px,
                "risk_px": risk_px,
                "atr": ai,
                "atr_pct": float(atr_pct[i]),
                "sl_pct": risk_px / max(ci, 1e-9),
                "z": float(w["z"]),
                "liq_usd": float(w["liq_usd"]),
                "bos_delay": int(bars_ago),
                "opp_trap": opp_trap,
                "aln_trap": aln_trap,
                "d_e233_atr": float(d_e233),
            })

        # 2) Arm fresh Z>2 watches on current closed bar (with live-parity spike vol_z >= min_spike_vol_z)
        spk_vz_ok = (not math.isfinite(vol_z_arr[i])) or (vol_z_arr[i] >= min_spike_vol_z)
        if "short" in sides and spk_vz_ok:
            if se[i] and np.isfinite(sz[i]) and sz[i] > Z2_SHORT_MIN_Z and sl_u[i] >= min_liq and (vw <= 0.0 or ci > vw):
                watches["short"] = {"spike_idx": i, "spike_ts": ti, "spike_low": li, "z": float(sz[i]), "liq_usd": float(sl_u[i])}
        if "long" in sides and spk_vz_ok:
            if le[i] and np.isfinite(lz[i]) and lz[i] > long_min_z and ll[i] >= min_liq and (vw <= 0.0 or ci < vw):
                watches["long"] = {"spike_idx": i, "spike_ts": ti, "spike_high": hi, "z": float(lz[i]), "liq_usd": float(ll[i])}

    return sigs


def _replay_1m_trade(
    m1_ts: np.ndarray,
    m1_o: np.ndarray,
    m1_h: np.ndarray,
    m1_l: np.ndarray,
    m1_c: np.ndarray,
    sig: dict[str, Any],
    tf_ts: np.ndarray,
    tf_atr: np.ndarray,
    bar_sec: int,
    *,
    mode: str,
    tp_r: float = 5.0,
) -> tuple[float, int, str]:
    """Conservative adverse-first 1m replay matching `compute_z2_runner_trail_sl`."""
    confirm_ts = int(sig["confirm_ts"])
    i0 = int(np.searchsorted(m1_ts, confirm_ts, side="left"))
    if i0 >= len(m1_ts) - 5:
        return 0.0, confirm_ts, "NO_DATA"
    i1 = min(len(m1_ts), i0 + HORIZON_1M)
    is_long = sig["side"] == "long"
    sgn = 1.0 if is_long else -1.0
    entry = float(sig["entry"])
    orig_sl = float(sig["sl"])
    risk = float(sig["risk_px"])
    tp_px = entry + sgn * tp_r * risk

    cur_sl = orig_sl
    best_px = entry
    max_r = 0.0
    eff_atr = float(sig["atr"])
    use_trail = mode in ("STEP3_FROZEN", "STEP3_DYN")
    dyn_atr = mode == "STEP3_DYN"

    c_idx = int(sig["confirm_idx"])
    next_tf_close = int(tf_ts[c_idx]) + 2 * bar_sec if c_idx < len(tf_ts) else confirm_ts + bar_sec
    tf_ptr = c_idx + 1

    be_trig = SL_STEP3_CFG["be_trigger_r"]
    be_lock = SL_STEP3_CFG["be_lock_r"]
    mid_trig = SL_STEP3_CFG["mid_trigger_r"]
    mid_lock = SL_STEP3_CFG["mid_lock_r"]
    run_trig = SL_STEP3_CFG["runner_trigger_r"]
    run_floor = SL_STEP3_CFG["runner_floor_r"]
    run_atr_m = SL_STEP3_CFG["runner_atr_mult"]

    for k in range(i0, i1):
        t_k = int(m1_ts[k])
        op = float(m1_o[k])
        hi = float(m1_h[k])
        lo = float(m1_l[k])

        if dyn_atr and t_k >= next_tf_close:
            while tf_ptr < len(tf_ts) and int(tf_ts[tf_ptr]) + bar_sec <= t_k:
                a_v = float(tf_atr[tf_ptr])
                if math.isfinite(a_v) and a_v > 0.0:
                    eff_atr = a_v
                tf_ptr += 1
            next_tf_close = (int(tf_ts[tf_ptr]) + bar_sec) if tf_ptr < len(tf_ts) else (t_k + bar_sec * 1000)

        # Adverse-first SL check (gap-aware)
        hit_sl = (lo <= cur_sl) if is_long else (hi >= cur_sl)
        if hit_sl:
            exit_px = min(op, cur_sl) if is_long else max(op, cur_sl)
            if abs(cur_sl - orig_sl) <= 1e-12 and ((is_long and op >= orig_sl) or ((not is_long) and op <= orig_sl)):
                return -1.0, t_k + 60, "SL"
            real_r = ((exit_px - entry) * sgn) / risk
            return float(real_r), t_k + 60, ("TRAIL_WIN" if real_r >= 0 else "CUSHION_SL")

        hit_tp = (hi >= tp_px) if is_long else (lo <= tp_px)
        if hit_tp:
            return float(tp_r), t_k + 60, "TP"

        if use_trail:
            fav = hi if is_long else lo
            if is_long:
                if fav > best_px:
                    best_px = fav
                mfe_r = (best_px - entry) / risk
            else:
                if fav < best_px:
                    best_px = fav
                mfe_r = (entry - best_px) / risk
            if mfe_r > max_r:
                max_r = mfe_r
            if max_r >= be_trig:
                cand = (entry + be_lock * risk) if is_long else (entry - be_lock * risk)
                if max_r >= mid_trig:
                    mid_sl = (entry + mid_lock * risk) if is_long else (entry - mid_lock * risk)
                    cand = max(cand, mid_sl) if is_long else min(cand, mid_sl)
                if max_r >= run_trig:
                    fl_sl = (entry + run_floor * risk) if is_long else (entry - run_floor * risk)
                    cd = max(eff_atr * run_atr_m, risk * 0.50)
                    ch_sl = (best_px - cd) if is_long else (best_px + cd)
                    cand = max(cand, fl_sl, ch_sl) if is_long else min(cand, fl_sl, ch_sl)
                cur_sl = max(cur_sl, cand) if is_long else min(cur_sl, cand)

    end_cl = float(m1_c[i1 - 1])
    end_r = float(np.clip(((end_cl - entry) * sgn) / risk, -1.0, tp_r))
    return end_r, int(m1_ts[i1 - 1]) + 60, "TIME"


def _newey_west_t_p(arr: np.ndarray) -> tuple[float, float]:
    n = len(arr)
    if n < 5:
        return 0.0, 1.0
    mu = float(np.mean(arr))
    xc = arr - mu
    lags = max(1, int(math.floor(n ** (1.0 / 3.0))))
    g0 = float(np.dot(xc, xc)) / n
    var = g0
    for l in range(1, min(lags + 1, n)):
        gl = float(np.dot(xc[l:], xc[:-l])) / n
        var += 2.0 * (1.0 - l / (lags + 1.0)) * gl
    if var <= 1e-12:
        return 0.0, 1.0
    se = math.sqrt(var / n)
    t_stat = mu / se
    p_val = float(2.0 * (1.0 - norm.cdf(abs(t_stat))))
    return round(t_stat, 3), round(p_val, 4)


def _deflated_sharpe_ratio(arr: np.ndarray, n_trials: int = 18) -> float:
    n = len(arr)
    if n < 10:
        return 0.0
    sd = float(np.std(arr, ddof=1))
    if sd <= 1e-12:
        return 0.0
    sr = float(np.mean(arr)) / sd
    xc = (arr - float(np.mean(arr))) / sd
    skew = float(np.mean(xc ** 3))
    kurt = float(np.mean(xc ** 4))
    em = 0.5772156649
    m = max(2, int(n_trials))
    sr0_raw = ((1.0 - em) * norm.ppf(1.0 - 1.0 / m) + em * norm.ppf(1.0 - 1.0 / (m * math.e)))
    # Approximate cross-trial SR std scaled by 1/sqrt(n)
    sr0 = float(sr0_raw) / math.sqrt(n)
    denom = math.sqrt(max(1e-6, 1.0 - skew * sr + 0.25 * (kurt - 1.0) * sr * sr))
    z = ((sr - sr0) * math.sqrt(n - 1.0)) / denom
    return round(float(norm.cdf(z)), 4)


def _block_boot_ci(arr: np.ndarray, n_boot: int = 2000, blk: int = 8, seed: int = 42) -> tuple[float, float]:
    n = len(arr)
    if n < 10:
        return (0.0, 0.0)
    rng = np.random.default_rng(seed)
    n_blk = int(math.ceil(n / blk))
    sums = np.empty(n_boot, dtype=np.float64)
    for b in range(n_boot):
        starts = rng.integers(0, max(1, n - blk + 1), size=n_blk)
        idx = np.concatenate([np.arange(s, min(n, s + blk)) for s in starts])[:n]
        sums[b] = float(np.sum(arr[idx]))
    return (round(float(np.percentile(sums, 2.5)), 2), round(float(np.percentile(sums, 97.5)), 2))


def _summarize_r(arr: np.ndarray, years: float, n_trials: int = 18) -> dict[str, Any]:
    n = int(len(arr))
    if n == 0:
        return {"n": 0, "wr_pct": 0.0, "pf": 0.0, "net_r": 0.0, "avg_r": 0.0, "mdd_r": 0.0, "calmar": 0.0, "hac_t": 0.0, "hac_p": 1.0, "dsr": 0.0, "ci95": [0.0, 0.0]}
    wins = float(np.sum(arr[arr > 0]))
    losses = float(np.abs(np.sum(arr[arr < 0])))
    pf = round(wins / losses, 3) if losses > 1e-12 else (99.0 if wins > 0 else 0.0)
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(np.insert(eq, 0, 0.0))[1:]
    mdd = float(np.max(np.maximum(0.0, peak - eq)))
    net = float(np.sum(arr))
    ann_r = net / max(years, 0.25)
    calmar = round(ann_r / mdd, 3) if mdd > 1e-12 else 0.0
    t_s, p_v = _newey_west_t_p(arr)
    ci_lo, ci_hi = _block_boot_ci(arr)
    return {
        "n": n,
        "wr_pct": round(float(np.mean(arr > 0) * 100.0), 1),
        "pf": pf,
        "net_r": round(net, 2),
        "avg_r": round(float(np.mean(arr)), 4),
        "mdd_r": round(mdd, 2),
        "calmar": calmar,
        "hac_t": t_s,
        "hac_p": p_v,
        "dsr": _deflated_sharpe_ratio(arr, n_trials=n_trials),
        "ci95": [ci_lo, ci_hi],
    }


def _apply_portfolio_cap(
    trades: pd.DataFrame,
    cost_col: str,
    *,
    max_crypto: int = 2,
    max_metal: int = 1,
    exclude_syms: set[str] | None = None,
) -> pd.DataFrame:
    """Chronological non-overlapping per-symbol + `max_crypto + max_metal` concurrency filter."""
    if len(trades) == 0:
        return trades
    sort_cols = ["confirm_ts"]
    sort_asc = [True]
    if "z" in trades.columns:
        sort_cols.append("z")
        sort_asc.append(False)
    if "sym" in trades.columns:
        sort_cols.append("sym")
        sort_asc.append(True)
    t = trades.sort_values(sort_cols, ascending=sort_asc, kind="mergesort").reset_index(drop=True)
    if exclude_syms:
        t = t[~t["sym"].isin(exclude_syms)].reset_index(drop=True)
    active: list[tuple[int, str, bool]] = []  # (exit_ts, sym, is_metal)
    keep: list[int] = []
    for idx, row in t.iterrows():
        cts = int(row["confirm_ts"])
        ets = int(row["exit_ts"])
        sym = str(row["sym"])
        is_m = sym in METALS_SET
        active = [a for a in active if a[0] > cts]
        if any(a[1] == sym for a in active):
            continue
        c_cnt = sum(1 for a in active if not a[2])
        m_cnt = sum(1 for a in active if a[2])
        if is_m and m_cnt >= max_metal:
            continue
        if (not is_m) and c_cnt >= max_crypto:
            continue
        if float(row[f"cost_sl_{cost_col}"]) > MAX_COST_SL_RATIO:
            continue
        active.append((ets, sym, is_m))
        keep.append(int(idx))
    return t.loc[keep].reset_index(drop=True)


def _monte_carlo_3k(
    r_arr: np.ndarray,
    exit_ts: np.ndarray,
    *,
    start_eq: float = 3000.0,
    risk_usd: float = 18.0,
    daily_halt_usd: float = 90.0,
    dd_halt_usd: float = 240.0,
    n_paths: int = 10000,
    horizon_trades: int = 250,
    seed: int = 7,
) -> dict[str, Any]:
    """10,000-path block bootstrap Monte Carlo on $3,000 Delta India wallet."""
    n = len(r_arr)
    if n < 20:
        return {"n_paths": 0, "error": "too_few_trades"}
    rng = np.random.default_rng(seed)
    blk = 5
    n_blk = int(math.ceil(horizon_trades / blk))
    # Estimate empirical daily trade count for daily-loss breach approximation
    span_days = max(1.0, (float(np.max(exit_ts)) - float(np.min(exit_ts))) / 86400.0)
    tpd = max(1, int(round(n / span_days)))

    end_eq = np.empty(n_paths, dtype=np.float64)
    max_dd_usd = np.empty(n_paths, dtype=np.float64)
    hit_dd = 0
    hit_daily = 0
    for p in range(n_paths):
        starts = rng.integers(0, max(1, n - blk + 1), size=n_blk)
        idx = np.concatenate([np.arange(s, min(n, s + blk)) for s in starts])[:horizon_trades]
        pnl = r_arr[idx] * risk_usd
        eq = start_eq + np.cumsum(pnl)
        peak = np.maximum.accumulate(np.insert(eq, 0, start_eq))[1:]
        dd = peak - eq
        mdd = float(np.max(dd))
        max_dd_usd[p] = mdd
        end_eq[p] = float(eq[-1])
        if mdd >= dd_halt_usd:
            hit_dd += 1
        # Chunk into approximate days of `tpd` trades
        day_breach = False
        for d0 in range(0, len(pnl), max(1, tpd)):
            if float(np.sum(pnl[d0 : d0 + max(1, tpd)])) <= -daily_halt_usd:
                day_breach = True
                break
        if day_breach:
            hit_daily += 1
    return {
        "n_paths": n_paths,
        "horizon_trades": horizon_trades,
        "risk_usd": risk_usd,
        "median_end_eq": round(float(np.median(end_eq)), 2),
        "p5_end_eq": round(float(np.percentile(end_eq, 5)), 2),
        "p95_end_eq": round(float(np.percentile(end_eq, 95)), 2),
        "median_mdd_usd": round(float(np.median(max_dd_usd)), 2),
        "p95_mdd_usd": round(float(np.percentile(max_dd_usd, 95)), 2),
        "prob_dd_halt_pct": round(hit_dd / n_paths * 100.0, 2),
        "prob_daily_halt_pct": round(hit_daily / n_paths * 100.0, 2),
        "max_dd_samples_usd": [round(float(x), 2) for x in max_dd_usd[:1000]],
    }


def _make_plot(res: dict[str, Any], out_png: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.style.use("dark_background")
    fig, axes = plt.subplots(2, 2, figsize=(14, 9), dpi=130)
    fig.patch.set_facecolor("#0b0f14")
    for ax in axes.flat:
        ax.set_facecolor("#11161d")
        ax.grid(alpha=0.18, color="#6c7a89")

    # 1) Portfolio Equity Curves (15M vs 30M vs 1H, Maker, 2C+1M, No ETH, $18/R)
    ax = axes[0, 0]
    colors = {"15M": "#f59e0b", "30M": "#10b981", "1H": "#38bdf8"}
    for tf in ("15M", "30M", "1H"):
        curve = res["equity_curves"].get(tf, [])
        if curve:
            ts_d = [datetime.fromtimestamp(x[0], tz=timezone.utc) for x in curve]
            eq_v = [x[1] for x in curve]
            st = res["portfolio_summary"][tf]["no_eth_maker"]
            ax.plot(ts_d, eq_v, label=f"{tf} (N={st['n']}, {st['net_r']:+.1f}R, PF={st['pf']:.2f})", color=colors[tf], lw=1.8)
    ax.axhline(3000, color="#64748b", ls="--", lw=0.9)
    ax.set_title("Delta USD 3K Equity (USD 18/R, 2C+1M, No ETH, Maker)", fontsize=11)
    ax.set_ylabel("Equity (USD)")
    ax.legend(fontsize=8, loc="upper left")

    # 2) Net R by Asset (30M vs 1H vs 15M, Maker, uncapped per-sym)
    ax = axes[0, 1]
    syms = list(DELTA_11)
    x = np.arange(len(syms))
    w = 0.27
    for k, tf in enumerate(("15M", "30M", "1H")):
        vals = [res["per_asset"][tf].get(s, {}).get("maker_full", {}).get("net_r", 0.0) for s in syms]
        ax.bar(x + (k - 1) * w, vals, width=w, label=tf, color=colors[tf], alpha=0.88)
    ax.axhline(0, color="#94a3b8", lw=0.8)
    ax.set_xticks(x)
    ax.set_xticklabels(syms, rotation=35, fontsize=8)
    ax.set_title("Per-Asset Full-Sample Net R (STEP3_DYN, Maker)", fontsize=11)
    ax.set_ylabel("Net R")
    ax.legend(fontsize=8)

    # 3) OOS 2025-2026 Cost Regime Comparison (2C+1M, No ETH)
    ax = axes[1, 0]
    tfs = ["15M", "30M", "1H"]
    x3 = np.arange(len(tfs))
    c_cols = [("no_eth_maker", "Maker", "#10b981"), ("no_eth_taker", "Taker L2", "#38bdf8"), ("no_eth_taker2x", "Taker 2x", "#f43f5e")]
    for k, (key, lbl, col) in enumerate(c_cols):
        vals = [res["portfolio_oos_summary"][tf][key]["net_r"] for tf in tfs]
        ax.bar(x3 + (k - 1) * 0.26, vals, width=0.25, label=lbl, color=col, alpha=0.9)
    ax.axhline(0, color="#94a3b8", lw=0.8)
    ax.set_xticks(x3)
    ax.set_xticklabels(tfs, fontsize=9)
    ax.set_title("OOS (2025-2026) Net R: Maker vs Taker vs 2x Cost", fontsize=11)
    ax.set_ylabel("OOS Net R")
    ax.legend(fontsize=8)

    # 4) 10,000-Path Monte Carlo MaxDD Distribution (Winner TF, $18/R)
    ax = axes[1, 1]
    win_tf = res["winner_tf"]
    mc = res["monte_carlo"][win_tf]
    samp = mc.get("max_dd_samples_usd", [])
    if samp:
        ax.hist(samp, bins=32, color="#38bdf8", alpha=0.75, edgecolor="#0b0f14")
        ax.axvline(240.0, color="#f43f5e", ls="--", lw=1.6, label="8% DD Halt (USD 240)")
        ax.axvline(mc["p95_mdd_usd"], color="#f59e0b", ls=":", lw=1.5, label=f"P95 DD (USD {mc['p95_mdd_usd']:.0f})")
    ax.set_title(f"MC MaxDD Dist ({win_tf}, USD 18/R, P[>=240]={mc.get('prob_dd_halt_pct', 0):.1f}%)", fontsize=11)
    ax.set_xlabel("Max Drawdown (USD)")
    ax.set_ylabel("Paths (1000 sample)")
    ax.legend(fontsize=8)

    fig.suptitle("Delta Exchange India USD 3,000 Z2+BOS Multi-TF Backtest (2021-2026, 1m TOUCH Replay)", fontsize=13, y=0.99)
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, facecolor="#0b0f14")
    plt.close(fig)


def run_backtest(tfs: tuple[str, ...], syms: tuple[str, ...], plot_out: Path | None = None) -> dict[str, Any]:
    t0 = time.perf_counter()
    # Cache 1m OHLC once per symbol
    m1_cache: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
    for s in syms:
        p = BINANCE_DIR / "derived" / "m1_ohlc" / f"{s}USDT_m1.parquet"
        if not p.exists():
            continue
        m1 = pd.read_parquet(p, columns=["bar_1m", "o", "h", "l", "c"]).sort_values("bar_1m")
        m1_cache[s] = (
            m1["bar_1m"].to_numpy(dtype=np.int64),
            m1["o"].to_numpy(dtype=np.float64),
            m1["h"].to_numpy(dtype=np.float64),
            m1["l"].to_numpy(dtype=np.float64),
            m1["c"].to_numpy(dtype=np.float64),
        )

    per_asset: dict[str, dict[str, Any]] = {}
    exit_compare: dict[str, dict[str, Any]] = {}
    ablation: dict[str, dict[str, Any]] = {}
    portfolio_summary: dict[str, dict[str, Any]] = {}
    portfolio_oos_summary: dict[str, dict[str, Any]] = {}
    equity_curves: dict[str, list[list[float]]] = {}
    monte_carlo: dict[str, dict[str, Any]] = {}

    for tf in tfs:
        bar_sec = TF_BAR_SEC[tf]
        per_asset[tf] = {}
        rows_dyn: list[dict[str, Any]] = []
        exit_r: dict[str, list[float]] = {k: [] for k in ("STEP3_DYN", "STEP3_FROZEN", "FIXED_3R", "FIXED_35R")}
        bos2_r: list[float] = []
        noveto_r: list[float] = []
        long2_r: list[float] = []

        for s in syms:
            dp = terminal_dump_path(s, tf, TERMINAL_DUMP_DIR)
            if not dp.exists() or s not in m1_cache:
                continue
            df = pd.read_parquet(dp)
            # Only start after warmup (>= 2022-01-01 for crypto, full for metals)
            tf_ts = df["ts"].to_numpy(dtype=np.int64)
            tf_atr = df["atr14"].to_numpy(dtype=np.float64)
            m1_ts, m1_o, m1_h, m1_l, m1_c = m1_cache[s]

            sigs = _detect_signals(df, s, bar_sec, sides=("short", "long"), long_min_z=Z2_LONG_MIN_Z, max_bos_delay=12, legend_trap_veto=True)
            sigs_noveto = _detect_signals(df, s, bar_sec, sides=("short", "long"), long_min_z=Z2_LONG_MIN_Z, max_bos_delay=12, legend_trap_veto=False)
            sigs_long2 = _detect_signals(df, s, bar_sec, sides=("long",), long_min_z=2.0, max_bos_delay=12, legend_trap_veto=True)

            mk_bp = MAKER_RT_BPS.get(s, 4.0)
            tk_bp = TAKER_RT_BPS.get(s, 12.0)

            s_rows: list[dict[str, Any]] = []
            last_exit = 0
            for sig in sigs:
                if sig["confirm_ts"] <= last_exit:
                    continue
                r_dyn, ex_ts, ex_rsn = _replay_1m_trade(m1_ts, m1_o, m1_h, m1_l, m1_c, sig, tf_ts, tf_atr, bar_sec, mode="STEP3_DYN", tp_r=5.0)
                if ex_rsn == "NO_DATA":
                    continue
                r_frz, _, _ = _replay_1m_trade(m1_ts, m1_o, m1_h, m1_l, m1_c, sig, tf_ts, tf_atr, bar_sec, mode="STEP3_FROZEN", tp_r=5.0)
                r_fx3, _, _ = _replay_1m_trade(m1_ts, m1_o, m1_h, m1_l, m1_c, sig, tf_ts, tf_atr, bar_sec, mode="FIXED", tp_r=3.0)
                r_fx35, _, _ = _replay_1m_trade(m1_ts, m1_o, m1_h, m1_l, m1_c, sig, tf_ts, tf_atr, bar_sec, mode="FIXED", tp_r=3.5)

                sl_pct = max(sig["sl_pct"], 1e-6)
                c_mk = (mk_bp / 10000.0) / sl_pct
                c_tk = (tk_bp / 10000.0) / sl_pct
                c_tk2 = (2.0 * tk_bp / 10000.0) / sl_pct

                rec = {
                    **sig,
                    "exit_ts": ex_ts,
                    "exit_reason": ex_rsn,
                    "r_gross_dyn": r_dyn,
                    "r_gross_frz": r_frz,
                    "r_gross_fx3": r_fx3,
                    "r_gross_fx35": r_fx35,
                    "cost_sl_maker": c_mk,
                    "cost_sl_taker": c_tk,
                    "cost_sl_taker2x": c_tk2,
                    "r_maker": r_dyn - c_mk,
                    "r_taker": r_dyn - c_tk,
                    "r_taker2x": r_dyn - c_tk2,
                    "r_frz_maker": r_frz - c_mk,
                    "r_fx3_maker": r_fx3 - c_mk,
                    "r_fx35_maker": r_fx35 - c_mk,
                }
                s_rows.append(rec)
                rows_dyn.append(rec)
                exit_r["STEP3_DYN"].append(r_dyn - c_mk)
                exit_r["STEP3_FROZEN"].append(r_frz - c_mk)
                exit_r["FIXED_3R"].append(r_fx3 - c_mk)
                exit_r["FIXED_35R"].append(r_fx35 - c_mk)
                if sig["bos_delay"] <= 2:
                    bos2_r.append(r_dyn - c_mk)
                last_exit = ex_ts

            last_exit_nv = 0
            for sig in sigs_noveto:
                if sig["confirm_ts"] <= last_exit_nv:
                    continue
                r_nv, ex_ts, ex_rsn = _replay_1m_trade(m1_ts, m1_o, m1_h, m1_l, m1_c, sig, tf_ts, tf_atr, bar_sec, mode="STEP3_DYN", tp_r=5.0)
                if ex_rsn == "NO_DATA":
                    continue
                c_mk = (mk_bp / 10000.0) / max(sig["sl_pct"], 1e-6)
                noveto_r.append(r_nv - c_mk)
                last_exit_nv = ex_ts

            last_exit_l2 = 0
            for sig in sigs_long2:
                if sig["confirm_ts"] <= last_exit_l2:
                    continue
                r_l2, ex_ts, ex_rsn = _replay_1m_trade(m1_ts, m1_o, m1_h, m1_l, m1_c, sig, tf_ts, tf_atr, bar_sec, mode="STEP3_DYN", tp_r=5.0)
                if ex_rsn == "NO_DATA":
                    continue
                c_mk = (mk_bp / 10000.0) / max(sig["sl_pct"], 1e-6)
                long2_r.append(r_l2 - c_mk)
                last_exit_l2 = ex_ts

            if s_rows:
                sdf = pd.DataFrame(s_rows)
                yrs = max(0.5, (float(sdf["confirm_ts"].max()) - float(sdf["confirm_ts"].min())) / (365.25 * 86400))
                sdf_ok = sdf[sdf["cost_sl_maker"] <= MAX_COST_SL_RATIO]
                sdf_tk = sdf[sdf["cost_sl_taker"] <= MAX_COST_SL_RATIO]
                is_df = sdf_ok[sdf_ok["confirm_ts"] < IS_CUTOFF_TS]
                oos_df = sdf_ok[sdf_ok["confirm_ts"] >= IS_CUTOFF_TS]
                per_asset[tf][s] = {
                    "span_years": round(yrs, 2),
                    "maker_full": _summarize_r(sdf_ok["r_maker"].to_numpy(), yrs),
                    "taker_full": _summarize_r(sdf_tk["r_taker"].to_numpy(), yrs),
                    "maker_is": _summarize_r(is_df["r_maker"].to_numpy(), max(0.5, yrs - 1.9)),
                    "maker_oos": _summarize_r(oos_df["r_maker"].to_numpy(), 1.9),
                    "short_only": _summarize_r(sdf_ok[sdf_ok["side"] == "short"]["r_maker"].to_numpy(), yrs),
                    "long_only": _summarize_r(sdf_ok[sdf_ok["side"] == "long"]["r_maker"].to_numpy(), yrs),
                }

        all_df = pd.DataFrame(rows_dyn)
        years_all = max(0.5, (float(all_df["confirm_ts"].max()) - float(all_df["confirm_ts"].min())) / (365.25 * 86400)) if len(all_df) else 1.0
        exit_compare[tf] = {k: _summarize_r(np.array(v, dtype=np.float64), years_all) for k, v in exit_r.items()}
        ablation[tf] = {
            "bos_le_2_maker": _summarize_r(np.array(bos2_r, dtype=np.float64), years_all),
            "no_legend_veto_maker": _summarize_r(np.array(noveto_r, dtype=np.float64), years_all),
            "long_z2_only_maker": _summarize_r(np.array(long2_r, dtype=np.float64), years_all),
        }

        # Portfolio 2C+1M sims
        p_full: dict[str, Any] = {}
        p_oos: dict[str, Any] = {}
        for tag, excl, cost_k, r_col in (
            ("no_eth_maker", {"ETH"}, "maker", "r_maker"),
            ("no_eth_taker", {"ETH"}, "taker", "r_taker"),
            ("no_eth_taker2x", {"ETH"}, "taker2x", "r_taker2x"),
            ("with_eth_maker", set(), "maker", "r_maker"),
            ("with_eth_taker", set(), "taker", "r_taker"),
            ("no_eth_short_maker", {"ETH"}, "maker", "r_maker"),
        ):
            src = all_df[all_df["side"] == "short"] if tag == "no_eth_short_maker" else all_df
            pf_df = _apply_portfolio_cap(src, cost_k, max_crypto=2, max_metal=1, exclude_syms=excl)
            p_full[tag] = _summarize_r(pf_df[r_col].to_numpy() if len(pf_df) else np.array([]), years_all)
            oos_d = pf_df[pf_df["confirm_ts"] >= IS_CUTOFF_TS] if len(pf_df) else pf_df
            p_oos[tag] = _summarize_r(oos_d[r_col].to_numpy() if len(oos_d) else np.array([]), 1.92)
            if tag == "no_eth_maker" and len(pf_df):
                eq_v = 3000.0 + np.cumsum(pf_df[r_col].to_numpy() * 18.0)
                equity_curves[tf] = [[int(t), round(float(e), 2)] for t, e in zip(pf_df["exit_ts"].to_numpy(), eq_v)]
                oos1 = pf_df[(pf_df["confirm_ts"] >= IS_CUTOFF_TS) & (pf_df["confirm_ts"] < OOS2_START_TS)]
                oos2 = pf_df[pf_df["confirm_ts"] >= OOS2_START_TS]
                p_full["no_eth_maker_is"] = _summarize_r(pf_df[pf_df["confirm_ts"] < IS_CUTOFF_TS][r_col].to_numpy(), max(0.5, years_all - 1.92))
                p_full["no_eth_maker_oos1_2025"] = _summarize_r(oos1[r_col].to_numpy(), 1.0)
                p_full["no_eth_maker_oos2_2026"] = _summarize_r(oos2[r_col].to_numpy(), 0.92)
                monte_carlo[tf] = _monte_carlo_3k(pf_df[r_col].to_numpy(), pf_df["exit_ts"].to_numpy(), risk_usd=18.0)
                monte_carlo[f"{tf}_risk15"] = {k: v for k, v in _monte_carlo_3k(pf_df[r_col].to_numpy(), pf_df["exit_ts"].to_numpy(), risk_usd=15.0).items() if k != "max_dd_samples_usd"}
                monte_carlo[f"{tf}_risk20"] = {k: v for k, v in _monte_carlo_3k(pf_df[r_col].to_numpy(), pf_df["exit_ts"].to_numpy(), risk_usd=20.0).items() if k != "max_dd_samples_usd"}

        portfolio_summary[tf] = p_full
        portfolio_oos_summary[tf] = p_oos
        print(
            f"[{tf}] 2C+1M No-ETH Maker FULL: {p_full.get('no_eth_maker')} | OOS: {p_oos.get('no_eth_maker')} | "
            f"OOS Taker: {p_oos.get('no_eth_taker')}",
            flush=True,
        )

    # Pick winner TF by OOS Calmar / Net R positive across 2C+1M No-ETH Maker
    best_tf = max(
        tfs,
        key=lambda t: (
            1 if portfolio_oos_summary[t]["no_eth_maker"]["net_r"] > 0 else 0,
            portfolio_summary[t]["no_eth_maker"]["calmar"],
            portfolio_oos_summary[t]["no_eth_maker"]["net_r"],
        ),
    )

    out = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "symbols": list(syms),
        "timeframes": list(tfs),
        "winner_tf": best_tf,
        "costs_bps_maker": MAKER_RT_BPS,
        "costs_bps_taker_l2_1k": TAKER_RT_BPS,
        "min_notional_usd": DELTA_MIN_NOTIONAL_USD,
        "portfolio_summary": portfolio_summary,
        "portfolio_oos_summary": portfolio_oos_summary,
        "exit_compare": exit_compare,
        "ablation": ablation,
        "per_asset": per_asset,
        "monte_carlo": monte_carlo,
        "equity_curves": equity_curves,
    }

    rep_dir = ROOT / "liquidation_terminal" / "reports"
    rep_dir.mkdir(parents=True, exist_ok=True)
    json_p = rep_dir / "delta_3k_mtf_backtest_2026-12-18.json"
    md_p = rep_dir / "delta_3k_mtf_backtest_2026-12-18.md"
    json_p.write_text(json.dumps({k: v for k, v in out.items() if k != "equity_curves"}, indent=2), encoding="utf-8")

    # Compact markdown report
    lines = [
        "# Delta Exchange India $3,000 Multi-TF Backtest (`15M` vs `30M` vs `1H`)",
        "",
        f"- Generated: `{out['generated_utc']}` | Elapsed: `{out['elapsed_sec']}s`",
        f"- Winner TF: **`{best_tf}`** (ranked by positive OOS Net R -> full Calmar)",
        "- Universe: `BTC, ETH, SOL, XRP, XAU, XAG, LINK, AAVE, UNI, LTC, BCH` (default excludes `ETH`)",
        "- Execution replay: `1m` OHLC adverse-first TOUCH, `STEP3_PRO50` (`TP=5.0R`), `max 2 crypto + 1 metal`",
        "",
        "## Portfolio Comparison (`2C+1M`, No ETH)",
        "| TF | Split | Cost | N | WR% | PF | Net R | Avg R | MaxDD R | Calmar | HAC t (p) | DSR | CI95 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for tf in tfs:
        for lbl, d in (
            ("FULL", portfolio_summary[tf]["no_eth_maker"]),
            ("IS <2025", portfolio_summary[tf].get("no_eth_maker_is", {})),
            ("OOS1 2025", portfolio_summary[tf].get("no_eth_maker_oos1_2025", {})),
            ("OOS2 2026", portfolio_summary[tf].get("no_eth_maker_oos2_2026", {})),
            ("OOS ALL", portfolio_oos_summary[tf]["no_eth_maker"]),
        ):
            if d:
                lines.append(f"| {tf} | {lbl} | Maker | {d['n']} | {d['wr_pct']} | {d['pf']} | {d['net_r']:+.2f} | {d['avg_r']:+.4f} | {d['mdd_r']} | {d['calmar']} | {d['hac_t']} ({d['hac_p']}) | {d['dsr']} | {d['ci95']} |")
        for c_lbl, c_key in (("Taker L2", "no_eth_taker"), ("Taker 2x", "no_eth_taker2x")):
            d = portfolio_oos_summary[tf][c_key]
            lines.append(f"| {tf} | OOS ALL | {c_lbl} | {d['n']} | {d['wr_pct']} | {d['pf']} | {d['net_r']:+.2f} | {d['avg_r']:+.4f} | {d['mdd_r']} | {d['calmar']} | {d['hac_t']} ({d['hac_p']}) | {d['dsr']} | {d['ci95']} |")

    lines += ["", "## Exit Comparison (All Delta11, Maker)", "| TF | Exit | N | WR% | PF | Net R | MaxDD R | Calmar |", "|---|---|---|---|---|---|---|---|"]
    for tf in tfs:
        for ex_k, d in exit_compare[tf].items():
            lines.append(f"| {tf} | {ex_k} | {d['n']} | {d['wr_pct']} | {d['pf']} | {d['net_r']:+.2f} | {d['mdd_r']} | {d['calmar']} |")

    lines += ["", "## 10,000-Path Monte Carlo (`$3,000`, `250` Trades, `DD Halt $240`, `Daily Halt $90`)", "| TF | Risk/Trade | Med End Eq | P5 | P95 | Med DD$ | P95 DD$ | P(DD>=$240) | P(Daily>=$90) |", "|---|---|---|---|---|---|---|---|---|"]
    for tf in tfs:
        for rk, mk in (("$15", f"{tf}_risk15"), ("$18", tf), ("$20", f"{tf}_risk20")):
            mc = monte_carlo.get(mk, {})
            if mc.get("n_paths"):
                lines.append(f"| {tf} | {rk} | ${mc['median_end_eq']:.0f} | ${mc['p5_end_eq']:.0f} | ${mc['p95_end_eq']:.0f} | ${mc['median_mdd_usd']:.0f} | ${mc['p95_mdd_usd']:.0f} | {mc['prob_dd_halt_pct']}% | {mc['prob_daily_halt_pct']}% |")

    md_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if plot_out is not None:
        _make_plot(out, plot_out)
    print(f"REPORT -> {md_p}\nJSON   -> {json_p}", flush=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tfs", default="15M,30M,1H")
    ap.add_argument("--syms", default=",".join(DELTA_11))
    ap.add_argument("--plot-out", default="")
    args = ap.parse_args()
    tfs = tuple(x.strip().upper() for x in args.tfs.split(",") if x.strip().upper() in TF_BAR_SEC)
    syms = tuple(x.strip().upper() for x in args.syms.split(",") if x.strip())
    plot_p = Path(args.plot_out) if args.plot_out else None
    run_backtest(tfs, syms, plot_p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
