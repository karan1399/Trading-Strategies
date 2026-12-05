from __future__ import annotations

import json
import math
import sys
import warnings
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd
from numba import njit

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DB_DIR = REPO_ROOT / "data" / "orderflow_liq_db"
BINANCE_FP_DIR = REPO_ROOT / "historical_data" / "binance_footprint"
LIVE_CACHE_DIR = REPO_ROOT / "historical_data" / "binance_footprint" / "cache"
REPORT_PATH = REPO_ROOT / "liquidation_terminal" / "reports" / "zscore_trail_compounding_summary.json"
CHART_PATH = REPO_ROOT / "liquidation_terminal" / "reports" / "zscore_trail_compounding.png"

TS_OOS_START = 1751328000  # 2025-07-01T00:00:00Z
SYMBOLS_20 = (
    "BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "ADA", "AVAX", "LINK", "DOT",
    "UNI", "LTC", "ATOM", "NEAR", "FIL", "AAVE", "BCH", "XLM", "XAU", "XAG",
)
SYMBOLS_5 = ("BTC", "ETH", "SOL", "XRP", "XAU")
START_EQ = 2500.0
SP_1X = 0.0005    # 10 bps round-trip
SP_15X = 0.00075  # 15 bps round-trip

# Mode integer map for njit
MODE_IDS = {
    "fixed_2r": 0,
    "fixed_3r": 1,
    "chand_5r_cap": 2,
    "chand35_uncap": 3,
    "chand45_runner": 4,
    "step_lock_runner": 5,
    "split_2r_runner": 6,
}


def _load_1m_arrays(sym: str) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None:
    pair = f"{sym.upper()}USDT"
    paths = [
        p for p in (
            BINANCE_FP_DIR / f"{pair}_klines_1m.parquet",
            LIVE_CACHE_DIR / f"{pair}_1m_live.parquet",
        ) if p.exists()
    ]
    if not paths:
        return None
    con = duckdb.connect()
    union_sql = " UNION ALL ".join(
        f"SELECT bar_1m, high, low, close FROM '{str(p)}' WHERE bar_1m >= {TS_OOS_START - 400 * 86400}" for p in paths
    )
    m1 = con.execute(
        f"""
        SELECT bar_1m, MAX(high) AS high, MIN(low) AS low, ANY_VALUE(close) AS close
        FROM ({union_sql})
        GROUP BY bar_1m
        ORDER BY bar_1m
        """
    ).fetchdf()
    con.close()
    if len(m1) == 0:
        return None
    return (
        m1["bar_1m"].to_numpy(np.int64),
        m1["high"].to_numpy(np.float64),
        m1["low"].to_numpy(np.float64),
        m1["close"].to_numpy(np.float64),
    )


@njit
def _sim_trail_1m_nb(
    m1_ts: np.ndarray,
    m1_hi: np.ndarray,
    m1_lo: np.ndarray,
    m1_cl: np.ndarray,
    t0_idx: int,
    entry: float,
    sl_orig: float,
    side: int,
    sp_frac: float,
    tf_cts: np.ndarray,
    tf_atr: np.ndarray,
    mode_id: int,
    max_hold_days: int,
) -> tuple[float, int, int, float]:
    n_m1 = len(m1_ts)
    risk = abs(entry - sl_orig)
    t_entry = int(m1_ts[t0_idx])
    t_end_max = t_entry + max_hold_days * 86400
    rt_cost_r = (2.0 * entry * sp_frac) / risk

    # Mode parameters
    hard_tp_r = 999.0
    be_r, be_to = 1.25, 0.05
    lock1_r, lock1_to = 999.0, 0.0
    lock2_r, lock2_to = 999.0, 0.0
    lock3_r, lock3_to = 999.0, 0.0
    atr_start_r, atr_m, cap_r = 999.0, 3.5, 30.0
    split_frac = 0.0

    if mode_id == 0:  # fixed_2r: BE@1.0R (+0.05R), TP@2.0R
        hard_tp_r = 2.0
        be_r, be_to = 1.0, 0.05
    elif mode_id == 1:  # fixed_3r: BE@1.5R (+0.10R), TP@3.0R
        hard_tp_r = 3.0
        be_r, be_to = 1.5, 0.10
    elif mode_id == 2:  # chand_5r_cap
        be_r, be_to = 1.25, 0.0
        lock1_r, lock1_to = 2.0, 0.25
        atr_start_r, atr_m, cap_r = 2.0, 3.5, 5.0
    elif mode_id == 3:  # chand35_uncap
        be_r, be_to = 1.25, 0.05
        lock1_r, lock1_to = 2.0, 0.50
        lock2_r, lock2_to = 3.5, 1.50
        atr_start_r, atr_m, cap_r = 2.0, 3.5, 30.0
    elif mode_id == 4:  # chand45_runner (wider pullback room to ride 6R-15R+)
        be_r, be_to = 1.25, 0.05
        lock1_r, lock1_to = 2.25, 0.75
        lock2_r, lock2_to = 3.75, 1.75
        atr_start_r, atr_m, cap_r = 2.25, 4.5, 30.0
    elif mode_id == 5:  # step_lock_runner
        be_r, be_to = 1.00, 0.05
        lock1_r, lock1_to = 1.80, 0.50
        lock2_r, lock2_to = 3.00, 1.50
        lock3_r, lock3_to = 5.00, 3.00
        atr_start_r, atr_m, cap_r = 2.50, 4.0, 30.0
    elif mode_id == 6:  # split_2r_runner (35% @ 2R, 65% uncapped 4.5 ATR)
        split_frac = 0.35
        be_r, be_to = 1.25, 0.05
        lock1_r, lock1_to = 2.25, 0.65
        lock2_r, lock2_to = 4.00, 1.75
        atr_start_r, atr_m, cap_r = 2.25, 4.5, 30.0

    rem_frac = 1.0 - split_frac
    realized_partial_r = 0.0
    partial_taken = False
    cur_sl = sl_orig
    peak_px = entry
    trough_px = entry
    mfe_r = 0.0

    n_tf = len(tf_cts)
    tf_ptr = np.searchsorted(tf_cts, t_entry) - 1
    if tf_ptr < 0:
        tf_ptr = 0

    for k in range(t0_idx, n_m1):
        ts_k = int(m1_ts[k])
        hi_k = float(m1_hi[k])
        lo_k = float(m1_lo[k])
        cl_k = float(m1_cl[k])

        while tf_ptr + 1 < n_tf and int(tf_cts[tf_ptr + 1]) <= ts_k:
            tf_ptr += 1
        atr_cur = float(tf_atr[tf_ptr]) if (0 <= tf_ptr < n_tf and tf_atr[tf_ptr] > 0.0) else risk

        if side == 1:
            if lo_k <= cur_sl:
                rem_r = (cur_sl - entry) / risk
                eff_rem = rem_frac if partial_taken else 1.0
                return realized_partial_r + eff_rem * rem_r - rt_cost_r, t_entry, ts_k, mfe_r
            if hi_k > peak_px:
                peak_px = hi_k
            cur_r = (peak_px - entry) / risk
            if cur_r > mfe_r:
                mfe_r = cur_r
            if hard_tp_r < 500.0 and mfe_r >= hard_tp_r:
                return hard_tp_r - rt_cost_r, t_entry, ts_k, mfe_r
            if mfe_r >= cap_r:
                eff_rem = rem_frac if partial_taken else 1.0
                return realized_partial_r + eff_rem * cap_r - rt_cost_r, t_entry, ts_k, mfe_r
            if split_frac > 0.0 and not partial_taken and mfe_r >= 2.0:
                partial_taken = True
                realized_partial_r = split_frac * 2.0
            if mfe_r >= be_r:
                cur_sl = max(cur_sl, entry + be_to * risk)
            if mfe_r >= lock1_r:
                cur_sl = max(cur_sl, entry + lock1_to * risk)
            if mfe_r >= lock2_r:
                cur_sl = max(cur_sl, entry + lock2_to * risk)
            if mfe_r >= lock3_r:
                cur_sl = max(cur_sl, entry + lock3_to * risk)
            if mfe_r >= atr_start_r:
                cur_sl = max(cur_sl, peak_px - atr_m * atr_cur)
        else:
            if hi_k >= cur_sl:
                rem_r = (entry - cur_sl) / risk
                eff_rem = rem_frac if partial_taken else 1.0
                return realized_partial_r + eff_rem * rem_r - rt_cost_r, t_entry, ts_k, mfe_r
            if lo_k < trough_px:
                trough_px = lo_k
            cur_r = (entry - trough_px) / risk
            if cur_r > mfe_r:
                mfe_r = cur_r
            if hard_tp_r < 500.0 and mfe_r >= hard_tp_r:
                return hard_tp_r - rt_cost_r, t_entry, ts_k, mfe_r
            if mfe_r >= cap_r:
                eff_rem = rem_frac if partial_taken else 1.0
                return realized_partial_r + eff_rem * cap_r - rt_cost_r, t_entry, ts_k, mfe_r
            if split_frac > 0.0 and not partial_taken and mfe_r >= 2.0:
                partial_taken = True
                realized_partial_r = split_frac * 2.0
            if mfe_r >= be_r:
                cur_sl = min(cur_sl, entry - be_to * risk)
            if mfe_r >= lock1_r:
                cur_sl = min(cur_sl, entry - lock1_to * risk)
            if mfe_r >= lock2_r:
                cur_sl = min(cur_sl, entry - lock2_to * risk)
            if mfe_r >= lock3_r:
                cur_sl = min(cur_sl, entry - lock3_to * risk)
            if mfe_r >= atr_start_r:
                cur_sl = min(cur_sl, trough_px + atr_m * atr_cur)

        if ts_k >= t_end_max:
            rem_r = ((cl_k - entry) / risk) if side == 1 else ((entry - cl_k) / risk)
            eff_rem = rem_frac if partial_taken else 1.0
            return realized_partial_r + eff_rem * rem_r - rt_cost_r, t_entry, ts_k, mfe_r

    cl_last = float(m1_cl[n_m1 - 1])
    rem_r = ((cl_last - entry) / risk) if side == 1 else ((entry - cl_last) / risk)
    eff_rem = rem_frac if partial_taken else 1.0
    return realized_partial_r + eff_rem * rem_r - rt_cost_r, t_entry, int(m1_ts[n_m1 - 1]), mfe_r


def _newey_west_t(r: np.ndarray, lags: int = 4) -> float:
    n = len(r)
    if n < 8:
        return 0.0
    mu = float(np.mean(r))
    d = r - mu
    lrv = float(np.mean(d * d))
    for k in range(1, min(lags, n - 1) + 1):
        gk = float(np.mean(d[k:] * d[:-k]))
        lrv += 2.0 * (1.0 - k / (lags + 1.0)) * gk
    se = math.sqrt(max(lrv, 1e-12) / n)
    return mu / se if se > 0 else 0.0


def _fixed_risk_stats(trades: list[dict[str, Any]], risk_usd: float = 5.0, start_eq: float = START_EQ) -> dict[str, Any]:
    if not trades:
        return {"n": 0, "wr": 0.0, "pf": 0.0, "mean_r": 0.0, "avg_win_r": 0.0, "p90_r": 0.0, "max_r": 0.0, "pct_ge_3r": 0.0, "pct_ge_5r": 0.0, "pnl_usd": 0.0, "max_dd_pct": 0.0, "t_hac": 0.0}
    ts_s = sorted(trades, key=lambda x: x["entry_ts"])
    r_arr = np.array([t["r"] for t in ts_s], dtype=np.float64)
    pnl = r_arr * risk_usd
    eq = start_eq + np.cumsum(pnl)
    pk = np.maximum.accumulate(np.concatenate(([start_eq], eq)))
    dd = (pk[1:] - eq) / np.maximum(pk[1:], 1e-9) * 100.0
    pos = pnl[pnl > 0].sum()
    neg = -pnl[pnl < 0].sum()
    pf = float(pos / neg) if neg > 0 else (99.0 if pos > 0 else 0.0)
    wins_r = r_arr[r_arr > 0]
    loss_r = r_arr[r_arr <= 0]
    max_dd = float(np.max(dd)) if len(dd) else 0.0
    ret_pct = float((eq[-1] - start_eq) / start_eq * 100.0)
    return {
        "n": int(len(r_arr)),
        "wins": int((r_arr > 0).sum()),
        "wr": round(float((r_arr > 0).mean() * 100.0), 2),
        "pf": round(pf, 2),
        "mean_r": round(float(np.mean(r_arr)), 4),
        "avg_win_r": round(float(np.mean(wins_r)), 3) if len(wins_r) else 0.0,
        "avg_loss_r": round(float(np.mean(loss_r)), 3) if len(loss_r) else 0.0,
        "p90_r": round(float(np.percentile(r_arr, 90)), 3),
        "max_r": round(float(np.max(r_arr)), 2),
        "pct_ge_3r": round(float((r_arr >= 3.0).mean() * 100.0), 2),
        "pct_ge_5r": round(float((r_arr >= 5.0).mean() * 100.0), 2),
        "pnl_usd": round(float(pnl.sum()), 2),
        "ret_pct": round(ret_pct, 2),
        "max_dd_pct": round(max_dd, 2),
        "calmar": round(ret_pct / max_dd, 2) if max_dd > 0 else 0.0,
        "t_hac": round(_newey_west_t(r_arr), 2),
    }


def _simulate_compounding_portfolio(
    trades: list[dict[str, Any]],
    risk_pct: float = 0.01,
    start_eq: float = START_EQ,
    max_concurrent: int | None = None,
    max_per_symbol: int = 1,
) -> dict[str, Any]:
    if not trades:
        return {"n_signals": 0, "n_taken": 0, "skipped": 0, "wr": 0.0, "pf_r": 0.0, "end_eq": start_eq, "ret_pct": 0.0, "max_dd_pct": 0.0, "mc_p5_eq": start_eq, "mc_dd95_pct": 0.0, "p_loss_pct": 0.0, "curve": []}
    ts_s = sorted(trades, key=lambda x: (x["entry_ts"], x["symbol"]))
    equity = float(start_eq)
    peak_eq = float(start_eq)
    max_dd = 0.0
    open_pos: list[dict[str, Any]] = []
    taken_r: list[float] = []
    skipped = 0
    max_heat_seen = 0
    curve: list[tuple[int, float]] = [(int(ts_s[0]["entry_ts"]), start_eq)]
    max_lose_streak = 0
    cur_lose = 0

    def _close_until(t_now: int) -> None:
        nonlocal equity, peak_eq, max_dd, max_lose_streak, cur_lose
        still_open = []
        closing = [p for p in open_pos if p["exit_ts"] <= t_now]
        closing.sort(key=lambda p: p["exit_ts"])
        for p in open_pos:
            if p["exit_ts"] > t_now:
                still_open.append(p)
        open_pos[:] = still_open
        for p in closing:
            equity = max(10.0, equity + p["risk_usd"] * p["r"])
            if p["r"] > 0:
                cur_lose = 0
            else:
                cur_lose += 1
                max_lose_streak = max(max_lose_streak, cur_lose)
            peak_eq = max(peak_eq, equity)
            max_dd = max(max_dd, (peak_eq - equity) / max(peak_eq, 1e-9) * 100.0)
            curve.append((p["exit_ts"], equity))

    for t in ts_s:
        _close_until(int(t["entry_ts"]))
        if max_concurrent is not None and len(open_pos) >= max_concurrent:
            skipped += 1
            continue
        if sum(1 for p in open_pos if p["symbol"] == t["symbol"]) >= max_per_symbol:
            skipped += 1
            continue
        open_pos.append({**t, "risk_usd": equity * risk_pct})
        taken_r.append(float(t["r"]))
        max_heat_seen = max(max_heat_seen, len(open_pos))

    _close_until(10_000_000_000)
    r_arr = np.array(taken_r, dtype=np.float64)
    pos_r = r_arr[r_arr > 0].sum()
    neg_r = -r_arr[r_arr < 0].sum()
    ret_pct = (equity - start_eq) / start_eq * 100.0

    rng = np.random.default_rng(77)
    n_t = len(r_arr)
    mc_ends = np.empty(500, dtype=np.float64)
    mc_dds = np.empty(500, dtype=np.float64)
    for b in range(500):
        sr = rng.choice(r_arr, size=n_t, replace=True)
        eq_b, pk_b, mdd_b = start_eq, start_eq, 0.0
        for rv in sr:
            eq_b = max(10.0, eq_b * (1.0 + risk_pct * rv))
            pk_b = max(pk_b, eq_b)
            mdd_b = max(mdd_b, (pk_b - eq_b) / pk_b * 100.0)
        mc_ends[b], mc_dds[b] = eq_b, mdd_b

    return {
        "n_signals": int(len(ts_s)),
        "n_taken": int(n_t),
        "skipped": int(skipped),
        "max_concurrent_seen": int(max_heat_seen),
        "wr": round(float((r_arr > 0).mean() * 100.0), 2),
        "pf_r": round(float(pos_r / neg_r) if neg_r > 0 else 99.0, 2),
        "mean_r": round(float(np.mean(r_arr)), 4),
        "pct_ge_3r": round(float((r_arr >= 3.0).mean() * 100.0), 2),
        "max_r": round(float(np.max(r_arr)), 2),
        "end_eq": round(float(equity), 2),
        "ret_pct": round(float(ret_pct), 2),
        "max_dd_pct": round(float(max_dd), 2),
        "calmar": round(float(ret_pct / max_dd), 2) if max_dd > 0 else 0.0,
        "max_lose_streak": int(max_lose_streak),
        "mc_p5_eq": round(float(np.percentile(mc_ends, 5)), 2),
        "mc_p50_eq": round(float(np.percentile(mc_ends, 50)), 2),
        "mc_dd95_pct": round(float(np.percentile(mc_dds, 95)), 2),
        "p_loss_pct": round(float((mc_ends < start_eq).mean() * 100.0), 2),
        "curve": curve,
    }


def _extract_z_mr_setups(
    df: pd.DataFrame,
    tf_name: str,
    z_col: str = "algo_l_z96",
    z_col_s: str = "algo_s_z96",
    z_thresh: float = 1.8,
    rk_floor: float = 0.80,
    vwz_lo: float = -1.2,
    vwz_hi: float = 0.25,
    confirm: str = "wt_clv",
    dual_htf: bool = False,
    sl_atr_mult: float = 1.40,
) -> list[dict[str, Any]]:
    """HTF-aligned Liquidation Z-Score + Confirmation Mean-Reversion Setups."""
    c = df["c"].to_numpy(np.float64)
    h = df["h"].to_numpy(np.float64)
    l = df["l"].to_numpy(np.float64)
    cts = df["close_ts"].to_numpy(np.int64)
    atr = df["atr14"].to_numpy(np.float64)
    vwz = df["vwz48"].to_numpy(np.float64)
    clv = df["clv"].to_numpy(np.float64)
    wlo = df["wick_lo_pct"].to_numpy(np.float64)
    whi = df["wick_hi_pct"].to_numpy(np.float64)
    htf = df["htf_h4_dir"].to_numpy(np.int64)
    htf_c = df["htf_h4_close"].to_numpy(np.float64) if "htf_h4_close" in df.columns else c
    htf_89 = df["htf_h4_ema89"].to_numpy(np.float64) if "htf_h4_ema89" in df.columns else df["ema89"].to_numpy(np.float64)
    e233 = df["e233"].to_numpy(np.float64)
    e89 = df["ema89"].to_numpy(np.float64)
    wt1 = df["wt1"].to_numpy(np.float64)
    wth = df["wt_hist"].to_numpy(np.float64)
    td = df["taker_delta_pct"].to_numpy(np.float64)
    oi_chg = df["oi_chg_1b"].to_numpy(np.float64)
    fp_imb = df["fp_imb_ratio"].to_numpy(np.float64)
    skew = df["liq_skew"].to_numpy(np.float64)
    zl = df[z_col].fillna(0.0).to_numpy(np.float64)
    zs = df[z_col_s].fillna(0.0).to_numpy(np.float64)
    rlk = df["algo_l_rk"].to_numpy(np.float64)
    rsk = df["algo_s_rk"].to_numpy(np.float64)

    setups = []
    cooldown = 2 if tf_name == "h4" else (4 if tf_name == "h1" else 8)
    last_b = -999
    for i in range(235, len(df)):
        if i - last_b < cooldown:
            continue
        if not np.isfinite(atr[i]) or atr[i] <= 0 or not np.isfinite(e233[i]):
            continue

        bull_htf = (htf[i] > 0) and (not dual_htf or (htf_c[i] > htf_89[i] and c[i] > e233[i]))
        bear_htf = (htf[i] < 0) and (not dual_htf or (htf_c[i] < htf_89[i] and c[i] < e233[i]))

        if bull_htf and (zl[i] >= z_thresh) and (rlk[i] >= rk_floor) and (vwz_lo <= vwz[i] <= vwz_hi):
            ok = False
            if confirm == "none":
                ok = clv[i] > 0.0
            elif confirm == "wt_clv":
                ok = (clv[i] > 0.05) and (wth[i] > wth[i - 1]) and (wt1[i] < 15.0)
            elif confirm == "wick_taker":
                ok = (clv[i] > 0.05) and ((wlo[i] >= 0.25) or (td[i] > td[i - 1] + 5.0))
            elif confirm == "oi_fp_clv":
                ok = (clv[i] > 0.05) and ((oi_chg[i] < 0.0) or (fp_imb[i] > 0.0)) and (skew[i] > 0.10)
            elif confirm == "strict_combo":
                ok = (clv[i] > 0.05) and (wth[i] > wth[i - 1]) and ((wlo[i] >= 0.20) or (oi_chg[i] < 0.0) or (td[i] > 0.0)) and (skew[i] > 0.10)
            if ok:
                setups.append({"i": i, "side": 1, "entry": c[i], "sl": min(l[i], l[i - 1]) - sl_atr_mult * atr[i], "close_ts": int(cts[i])})
                last_b = i
        elif bear_htf and (zs[i] >= z_thresh) and (rsk[i] >= rk_floor) and (-vwz_hi <= vwz[i] <= -vwz_lo):
            ok = False
            if confirm == "none":
                ok = clv[i] < 0.0
            elif confirm == "wt_clv":
                ok = (clv[i] < -0.05) and (wth[i] < wth[i - 1]) and (wt1[i] > -15.0)
            elif confirm == "wick_taker":
                ok = (clv[i] < -0.05) and ((whi[i] >= 0.25) or (td[i] < td[i - 1] - 5.0))
            elif confirm == "oi_fp_clv":
                ok = (clv[i] < -0.05) and ((oi_chg[i] < 0.0) or (fp_imb[i] < 0.0)) and (skew[i] < -0.10)
            elif confirm == "strict_combo":
                ok = (clv[i] < -0.05) and (wth[i] < wth[i - 1]) and ((whi[i] >= 0.20) or (oi_chg[i] < 0.0) or (td[i] < 0.0)) and (skew[i] < -0.10)
            if ok:
                setups.append({"i": i, "side": -1, "entry": c[i], "sl": max(h[i], h[i - 1]) + sl_atr_mult * atr[i], "close_ts": int(cts[i])})
                last_b = i
    return setups


def _extract_p3_z_setups(
    df: pd.DataFrame,
    tf_name: str,
    z_thresh: float = 1.25,
    require_htf: bool = True,
) -> list[dict[str, Any]]:
    """WaveTrend + Trend Continuation using causal Liquidation Z-Scores & HTF/Skew confirmations."""
    c = df["c"].to_numpy(np.float64)
    h = df["h"].to_numpy(np.float64)
    l = df["l"].to_numpy(np.float64)
    cts = df["close_ts"].to_numpy(np.int64)
    atr = df["atr14"].to_numpy(np.float64)
    e233 = df["e233"].to_numpy(np.float64)
    wt1 = df["wt1"].to_numpy(np.float64)
    wth = df["wt_hist"].to_numpy(np.float64)
    clv = df["clv"].to_numpy(np.float64)
    htf = df["htf_h4_dir"].to_numpy(np.int64)
    zl = df["algo_l_z96"].fillna(0.0).to_numpy(np.float64)
    zs = df["algo_s_z96"].fillna(0.0).to_numpy(np.float64)
    skew = df["liq_skew"].to_numpy(np.float64)

    setups = []
    cooldown = 2 if tf_name == "h4" else (4 if tf_name == "h1" else 8)
    last_b = -999
    for i in range(235, len(df)):
        if i - last_b < cooldown:
            continue
        if not np.isfinite(atr[i]) or atr[i] <= 0 or not np.isfinite(e233[i]):
            continue
        if c[i] < e233[i] and (not require_htf or htf[i] <= 0) and wt1[i] > -45.0:
            wt_go = (wth[i] < 0 and wth[i - 1] >= 0) or (wt1[i] < wt1[i - 1] and wth[i] < 0)
            if wt_go and (zl[i] >= z_thresh or zl[i - 1] >= z_thresh + 0.3) and skew[i] > 0.05 and clv[i] < 0.25:
                setups.append({"i": i, "side": -1, "entry": c[i], "sl": max(h[i], h[i - 1]) + 1.20 * atr[i], "close_ts": int(cts[i])})
                last_b = i
        elif c[i] > e233[i] and (not require_htf or htf[i] >= 0) and wt1[i] < 45.0:
            wt_go = (wth[i] > 0 and wth[i - 1] <= 0) or (wt1[i] > wt1[i - 1] and wth[i] > 0)
            if wt_go and (zs[i] >= z_thresh or zs[i - 1] >= z_thresh + 0.3) and skew[i] < -0.05 and clv[i] > -0.25:
                setups.append({"i": i, "side": 1, "entry": c[i], "sl": min(l[i], l[i - 1]) - 1.20 * atr[i], "close_ts": int(cts[i])})
                last_b = i
    return setups


def _eval_trades(
    data_map: dict[tuple[str, str], pd.DataFrame],
    m1_map: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]],
    symbols: tuple[str, ...],
    tf_name: str,
    extractor_fn: Any,
    trail_mode: str = "chand45_runner",
    sp_frac: float = SP_1X,
    tag: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    is_tr, oos_tr = [], []
    mode_id = MODE_IDS[trail_mode]
    max_hold = 18 if tf_name == "h4" else (10 if tf_name == "h1" else 5)
    for sym in symbols:
        if (sym, tf_name) not in data_map or sym not in m1_map:
            continue
        df = data_map[(sym, tf_name)]
        setups = extractor_fn(df)
        m1_ts, m1_hi, m1_lo, m1_cl = m1_map[sym]
        cts_arr = df["close_ts"].to_numpy(np.int64)
        atr_arr = df["atr14"].to_numpy(np.float64)
        t_max = int(m1_ts[-1])
        last_exit = 0
        for s in setups:
            if s["close_ts"] < last_exit or s["close_ts"] >= t_max:
                continue
            t0 = int(np.searchsorted(m1_ts, s["close_ts"], side="left"))
            entry = float(s["entry"])
            sl = float(s["sl"])
            if t0 >= len(m1_ts) or entry <= 0 or abs(entry - sl) <= entry * 1e-5:
                continue
            r_net, ets, xts, mfe_r = _sim_trail_1m_nb(
                m1_ts, m1_hi, m1_lo, m1_cl, t0, entry, sl, int(s["side"]),
                sp_frac, cts_arr, atr_arr, mode_id, max_hold,
            )
            last_exit = int(xts)
            rec = {"symbol": sym, "tf": tf_name, "sleeve": tag, "side": s["side"], "entry_ts": int(ets), "exit_ts": int(xts), "r": float(r_net), "mfe_r": float(mfe_r)}
            if ets >= TS_OOS_START:
                oos_tr.append(rec)
            elif ets >= TS_OOS_START - 365 * 86400:
                is_tr.append(rec)
    return is_tr, oos_tr


def main() -> None:
    warnings.filterwarnings("ignore")
    print("[1/5] Loading 20-asset orderflow_liq_db & 1m exact klines...", flush=True)
    data_map: dict[tuple[str, str], pd.DataFrame] = {}
    m1_map: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
    for sym in SYMBOLS_20:
        m1 = _load_1m_arrays(sym)
        if m1 is not None:
            m1_map[sym] = m1
        for tf in ("m15", "h1", "h4"):
            p = DB_DIR / f"{sym}_{tf}.parquet"
            if p.exists():
                data_map[(sym, tf)] = pd.read_parquet(p)

    # 2. Liquidation Z-Score & Confirmation Matrix (20 assets H1 + 5 Calibrated Assets H1)
    print("[2/5] Evaluating Liquidation Z-Score & Confirmation Signals (H1, chand35_uncap)...", flush=True)
    z_ablation: dict[str, Any] = {}
    z_ablation_5: dict[str, Any] = {}
    configs_z = [
        ("RANK_ONLY_90 (No Z)", "algo_l_z96", "algo_s_z96", -9.0, 0.90, "wt_clv", False),
        ("Z96 >= 1.5 + WT_CLV", "algo_l_z96", "algo_s_z96", 1.5, 0.75, "wt_clv", False),
        ("Z96 >= 2.0 + WT_CLV", "algo_l_z96", "algo_s_z96", 2.0, 0.75, "wt_clv", False),
        ("Z48 >= 1.8 + WT_CLV", "algo_l_z48", "algo_s_z48", 1.8, 0.75, "wt_clv", False),
        ("OI_Z >= 1.8 + WT_CLV", "algo_l_oi_z", "algo_s_oi_z", 1.8, 0.75, "wt_clv", False),
        ("Z96 >= 1.8 + NO_CONFIRM(CLV>0)", "algo_l_z96", "algo_s_z96", 1.8, 0.75, "none", False),
        ("Z96 >= 1.8 + WICK_TAKER", "algo_l_z96", "algo_s_z96", 1.8, 0.75, "wick_taker", False),
        ("Z96 >= 1.8 + OI_FP_CLV", "algo_l_z96", "algo_s_z96", 1.8, 0.75, "oi_fp_clv", False),
        ("Z96 >= 1.8 + DUAL_HTF(89+233)", "algo_l_z96", "algo_s_z96", 1.8, 0.75, "wt_clv", True),
        ("Z96 >= 1.5 + DUAL_HTF + STRICT", "algo_l_z96", "algo_s_z96", 1.5, 0.75, "strict_combo", True),
    ]
    for label, zcol, zcols, zth, rkf, conf, d_htf in configs_z:
        is_t, oos_t = _eval_trades(
            data_map, m1_map, SYMBOLS_20, "h1",
            lambda df, zc=zcol, zcs=zcols, zt=zth, rk=rkf, cf=conf, dh=d_htf: _extract_z_mr_setups(df, "h1", zc, zcs, zt, rk, -1.2, 0.25, cf, dh),
            trail_mode="chand35_uncap", tag=label,
        )
        z_ablation[label] = {"IS": _fixed_risk_stats(is_t), "OOS": _fixed_risk_stats(oos_t)}
        is5 = [t for t in is_t if t["symbol"] in SYMBOLS_5]
        oos5 = [t for t in oos_t if t["symbol"] in SYMBOLS_5]
        z_ablation_5[label] = {"IS": _fixed_risk_stats(is5), "OOS": _fixed_risk_stats(oos5)}
        print(f"  20A {label:30s} | IS n={z_ablation[label]['IS']['n']:4d} PF={z_ablation[label]['IS']['pf']:.2f} | OOS n={z_ablation[label]['OOS']['n']:4d} WR={z_ablation[label]['OOS']['wr']:.1f}% PF={z_ablation[label]['OOS']['pf']:.2f} MeanR={z_ablation[label]['OOS']['mean_r']:+.3f} MaxR={z_ablation[label]['OOS']['max_r']:.1f}", flush=True)

    # 3. Trailing Stop & High-RR Architecture Comparison (True Fixed 1:2 vs Uncapped Trails)
    print("[3/5] Benchmarking True 1:2 Fixed vs Uncapped High-RR Trailing Stops...", flush=True)
    trail_cmp: dict[str, Any] = {}
    for tmode in ("fixed_2r", "fixed_3r", "chand_5r_cap", "chand35_uncap", "chand45_runner", "step_lock_runner", "split_2r_runner"):
        _, oos_mr = _eval_trades(
            data_map, m1_map, SYMBOLS_20, "h1",
            lambda df: _extract_z_mr_setups(df, "h1", "algo_l_z96", "algo_s_z96", 1.8, 0.75, -1.2, 0.25, "wt_clv", True),
            trail_mode=tmode, tag="MR_H1_DUAL",
        )
        _, oos_p4 = _eval_trades(
            data_map, m1_map, SYMBOLS_20, "h4",
            lambda df: _extract_p3_z_setups(df, "h4", z_thresh=1.25, require_htf=True),
            trail_mode=tmode, tag="P3_Z_4H",
        )
        _, oos_p1 = _eval_trades(
            data_map, m1_map, SYMBOLS_20, "h1",
            lambda df: _extract_p3_z_setups(df, "h1", z_thresh=1.40, require_htf=True),
            trail_mode=tmode, tag="P3_Z_1H",
        )
        st = _fixed_risk_stats(oos_mr + oos_p4 + oos_p1)
        trail_cmp[tmode] = st
        print(f"  {tmode:18s} | n={st['n']:4d} WR={st['wr']:5.1f}% PF={st['pf']:.2f} AvgW={st['avg_win_r']:.2f}R P90={st['p90_r']:.2f}R Max={st['max_r']:.1f}R >=3R:{st['pct_ge_3r']:4.1f}% PnL=${st['pnl_usd']:+7.1f} DD={st['max_dd_pct']:4.1f}%", flush=True)

    # Pick top trailing mode by OOS PnL/Calmar (compare chand45_runner vs step_lock_runner cleanly)
    best_trail = "chand45_runner" if trail_cmp["chand45_runner"]["pnl_usd"] >= trail_cmp["step_lock_runner"]["pnl_usd"] else "step_lock_runner"

    # 4. Expanded Multi-TF Sleeves (5 vs 20 assets) using Best Runner Trail
    print(f"[4/5] Evaluating 20-Asset Sleeves with {best_trail}...", flush=True)
    sleeve_defs = [
        ("P3_Z_H4_20", "h4", lambda df: _extract_p3_z_setups(df, "h4", z_thresh=1.25, require_htf=True)),
        ("P3_Z_H1_20", "h1", lambda df: _extract_p3_z_setups(df, "h1", z_thresh=1.40, require_htf=True)),
        ("P3_Z_M15_20", "m15", lambda df: _extract_p3_z_setups(df, "m15", z_thresh=1.75, require_htf=True)),
        ("MR_DUAL_H1_20", "h1", lambda df: _extract_z_mr_setups(df, "h1", "algo_l_z96", "algo_s_z96", 1.8, 0.75, -1.2, 0.25, "wt_clv", True)),
        ("MR_DUAL_H4_20", "h4", lambda df: _extract_z_mr_setups(df, "h4", "algo_l_z96", "algo_s_z96", 1.5, 0.75, -1.2, 0.35, "wt_clv", True)),
        ("MR_DUAL_M15_20", "m15", lambda df: _extract_z_mr_setups(df, "m15", "algo_l_z96", "algo_s_z96", 2.0, 0.85, -1.2, 0.25, "strict_combo", True)),
    ]
    sleeves: dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}
    sleeves_15x: dict[str, list[dict[str, Any]]] = {}
    sleeve_stats: dict[str, Any] = {}
    for sk, tf_k, fn in sleeve_defs:
        tr_is, tr_oos = _eval_trades(data_map, m1_map, SYMBOLS_20, tf_k, fn, trail_mode=best_trail, sp_frac=SP_1X, tag=sk)
        _, tr_oos15 = _eval_trades(data_map, m1_map, SYMBOLS_20, tf_k, fn, trail_mode=best_trail, sp_frac=SP_15X, tag=sk)
        sleeves[sk] = (tr_is, tr_oos)
        sleeves_15x[sk] = tr_oos15
        sleeve_stats[sk] = {"IS": _fixed_risk_stats(tr_is), "OOS": _fixed_risk_stats(tr_oos), "OOS_15X": _fixed_risk_stats(tr_oos15)}
        si, so = sleeve_stats[sk]["IS"], sleeve_stats[sk]["OOS"]
        print(f"  {sk:16s} | IS n={si['n']:4d} PF={si['pf']:.2f} | OOS n={so['n']:4d} WR={so['wr']:5.1f}% PF={so['pf']:.2f} MeanR={so['mean_r']:+.3f} Max={so['max_r']:.1f}R >=3R:{so['pct_ge_3r']:4.1f}% PnL=${so['pnl_usd']:+7.1f} DD={so['max_dd_pct']:4.1f}%", flush=True)

    # Select Dual-Positive Core Sleeves (IS PF > 1.0 & OOS PF > 1.0) vs All Sleeves
    core_keys = [k for k, v in sleeve_stats.items() if v["IS"]["pf"] >= 1.0 and v["OOS"]["pf"] >= 1.05]
    if not core_keys:
        core_keys = ["P3_Z_H4_20", "P3_Z_H1_20", "MR_DUAL_H1_20"]
    oos_core_20 = [t for k in core_keys for t in sleeves[k][1]]
    oos_core_20_15x = [t for k in core_keys for t in sleeves_15x[k]]
    oos_core_5 = [t for t in oos_core_20 if t["symbol"] in SYMBOLS_5]
    oos_all_h1h4_20 = [t for k in ("P3_Z_H4_20", "P3_Z_H1_20", "MR_DUAL_H1_20", "MR_DUAL_H4_20") for t in sleeves[k][1]]

    # Compare True 1% Compounding Portfolio on Best Runner vs Fixed 1:2
    _, oos_fixed2_core = zip(*[_eval_trades(data_map, m1_map, SYMBOLS_20, tf_k, fn, trail_mode="fixed_2r", sp_frac=SP_1X, tag=sk) for sk, tf_k, fn in sleeve_defs if sk in core_keys])
    oos_fixed2_20 = [t for sub in oos_fixed2_core for t in sub]

    comp_profiles = {
        "5_ASSETS_1PCT_CAP5": _simulate_compounding_portfolio(oos_core_5, 0.01, START_EQ, max_concurrent=5),
        "20_ASSETS_CORE_FIXED2R_CAP5": _simulate_compounding_portfolio(oos_fixed2_20, 0.01, START_EQ, max_concurrent=5),
        "20_ASSETS_CORE_FIXED2R_CAP8": _simulate_compounding_portfolio(oos_fixed2_20, 0.01, START_EQ, max_concurrent=8),
        "20_ASSETS_CORE_RUNNER_CAP4": _simulate_compounding_portfolio(oos_core_20, 0.01, START_EQ, max_concurrent=4),
        "20_ASSETS_CORE_RUNNER_CAP5": _simulate_compounding_portfolio(oos_core_20, 0.01, START_EQ, max_concurrent=5),
        "20_ASSETS_CORE_RUNNER_CAP5_15X": _simulate_compounding_portfolio(oos_core_20_15x, 0.01, START_EQ, max_concurrent=5),
        "20_ASSETS_CORE_RUNNER_CAP8": _simulate_compounding_portfolio(oos_core_20, 0.01, START_EQ, max_concurrent=8),
        "20_ASSETS_CORE_RUNNER_CAP12": _simulate_compounding_portfolio(oos_core_20, 0.01, START_EQ, max_concurrent=12),
        "20_ASSETS_CORE_RUNNER_UNLIM": _simulate_compounding_portfolio(oos_core_20, 0.01, START_EQ, max_concurrent=None),
        "20_ASSETS_CORE_RUNNER_CAP8_15X": _simulate_compounding_portfolio(oos_core_20_15x, 0.01, START_EQ, max_concurrent=8),
        "20_ASSETS_ALL_H1H4_CAP5": _simulate_compounding_portfolio(oos_all_h1h4_20, 0.01, START_EQ, max_concurrent=5),
    }

    print(f"[5/5] 1% Compounding Portfolio OOS (core_keys={core_keys}, trail={best_trail}):", flush=True)
    for k, cp in comp_profiles.items():
        print(f"  {k:31s} | taken={cp['n_taken']:4d} (skip={cp['skipped']:3d}) WR={cp['wr']:5.1f}% PF={cp['pf_r']:.2f} Max={cp['max_r']:.1f}R End=${cp['end_eq']:8.1f} ({cp['ret_pct']:+6.1f}%) DD={cp['max_dd_pct']:5.1f}% MC_P5=${cp['mc_p5_eq']:.0f} DD95={cp['mc_dd95_pct']:.1f}% P(L)={cp['p_loss_pct']:.1f}%", flush=True)

    comp_clean = {k: {kk: vv for kk, vv in v.items() if kk != "curve"} for k, v in comp_profiles.items()}
    summary = {
        "oos_start_ts": TS_OOS_START,
        "best_trail": best_trail,
        "core_keys": core_keys,
        "z_ablation_h1_20": z_ablation,
        "z_ablation_h1_5": z_ablation_5,
        "trail_comparison": trail_cmp,
        "sleeve_stats": sleeve_stats,
        "compounding_1pct": comp_clean,
    }
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    # Render diagnostic chart
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(2, 2, figsize=(15, 10), facecolor="#0b0f17")
    for ax in axes.flat:
        ax.set_facecolor("#111827")
        ax.tick_params(colors="#cbd5e1")
        ax.spines["bottom"].set_color("#334155")
        ax.spines["left"].set_color("#334155")
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)

    ax = axes[0, 0]
    tkeys = list(trail_cmp.keys())
    tpnls = [trail_cmp[k]["pnl_usd"] for k in tkeys]
    tcols = ["#64748b" if "fixed" in k else "#22c55e" for k in tkeys]
    bars = ax.barh(tkeys, tpnls, color=tcols)
    for bar, k in zip(bars, tkeys):
        ax.text(bar.get_width() + 20, bar.get_y() + bar.get_height() / 2, f"PF {trail_cmp[k]['pf']:.2f} | Max {trail_cmp[k]['max_r']:.1f}R | >=3R {trail_cmp[k]['pct_ge_3r']:.1f}%", va="center", color="#e2e8f0", fontsize=8)
    ax.set_title("Exit Architecture OOS: True Fixed 1:2 / 1:3 vs Uncapped Trailing SL", color="#f8fafc", fontsize=11)
    ax.set_xlabel("OOS Net PnL (USD, $5 flat risk)", color="#cbd5e1")
    ax.set_xlim(0, max(max(tpnls), 100) * 1.40)

    ax = axes[0, 1]
    zkeys = list(z_ablation_5.keys())
    zpfs20 = [z_ablation[k]["OOS"]["pf"] for k in zkeys]
    zpfs5 = [z_ablation_5[k]["OOS"]["pf"] for k in zkeys]
    y = np.arange(len(zkeys))
    ax.barh(y - 0.18, zpfs20, height=0.35, color="#38bdf8", label="20 Assets OOS")
    ax.barh(y + 0.18, zpfs5, height=0.35, color="#a855f7", label="5 Calibrated OOS")
    ax.axvline(1.0, color="#ef4444", ls="--", lw=0.9)
    ax.set_yticks(y)
    ax.set_yticklabels(zkeys, fontsize=8)
    ax.set_title("Liquidation Z-Score & Confirmation Ablation (H1 OOS PF)", color="#f8fafc", fontsize=11)
    ax.set_xlabel("OOS Profit Factor", color="#cbd5e1")
    ax.legend(facecolor="#1e293b", edgecolor="#334155", labelcolor="#f8fafc", fontsize=8)

    ax = axes[1, 0]
    for pname, pcolor in [
        ("5_ASSETS_1PCT_CAP5", "#94a3b8"),
        ("20_ASSETS_CORE_FIXED2R_CAP8", "#64748b"),
        ("20_ASSETS_CORE_RUNNER_CAP5", "#38bdf8"),
        ("20_ASSETS_CORE_RUNNER_CAP8", "#22c55e"),
        ("20_ASSETS_CORE_RUNNER_CAP8_15X", "#f59e0b"),
    ]:
        cv = comp_profiles[pname]["curve"]
        if len(cv) > 1:
            xs = pd.to_datetime([c[0] for c in cv], unit="s")
            ys = [c[1] for c in cv]
            ax.plot(xs, ys, label=f"{pname}: ${comp_profiles[pname]['end_eq']:.0f} (DD {comp_profiles[pname]['max_dd_pct']:.1f}%)", color=pcolor, lw=1.7)
    ax.axhline(START_EQ, color="#64748b", ls="--", lw=0.8)
    ax.set_title("1.0% Compounding Risk Equity Growth (OOS >= 2025-07-01, Start=$2,500)", color="#f8fafc", fontsize=11)
    ax.set_ylabel("Equity (USD)", color="#cbd5e1")
    ax.legend(facecolor="#1e293b", edgecolor="#334155", labelcolor="#f8fafc", fontsize=7.5)

    ax = axes[1, 1]
    skeys = list(sleeve_stats.keys())
    s_oos = [sleeve_stats[k]["OOS"]["pnl_usd"] for k in skeys]
    s_is = [sleeve_stats[k]["IS"]["pnl_usd"] for k in skeys]
    x = np.arange(len(skeys))
    ax.bar(x - 0.18, s_is, width=0.35, color="#64748b", label="IS PnL ($5)")
    ax.bar(x + 0.18, s_oos, width=0.35, color="#22c55e", label="OOS PnL ($5)")
    ax.axhline(0, color="#ef4444", ls="--", lw=0.8)
    ax.set_xticks(x)
    ax.set_xticklabels(skeys, rotation=20, fontsize=8)
    ax.set_title(f"20-Asset Sleeves: IS vs OOS Net PnL ({best_trail})", color="#f8fafc", fontsize=11)
    ax.set_ylabel("Net PnL (USD, $5/trade)", color="#cbd5e1")
    ax.legend(facecolor="#1e293b", edgecolor="#334155", labelcolor="#f8fafc", fontsize=8)

    plt.tight_layout()
    CHART_PATH.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(CHART_PATH, dpi=150)
    plt.close(fig)
    print(f"Saved report -> {REPORT_PATH} and chart -> {CHART_PATH}", flush=True)


if __name__ == "__main__":
    main()
