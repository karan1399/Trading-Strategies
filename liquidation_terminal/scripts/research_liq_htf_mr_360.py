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
from scipy import stats

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from liquidation_terminal.engine.liq_fp_ml import _sim_be15_tp3_v3_fast, _sim_chandelier_1m_trade

DB_DIR = REPO_ROOT / "data" / "orderflow_liq_db"
BINANCE_FP_DIR = REPO_ROOT / "historical_data" / "binance_footprint"
LIVE_CACHE_DIR = REPO_ROOT / "historical_data" / "binance_footprint" / "cache"
REPORT_PATH = REPO_ROOT / "liquidation_terminal" / "reports" / "liq_htf_mr_360_summary.json"
DEFAULT_CHART_PATH = REPO_ROOT / "liquidation_terminal" / "reports" / "liq_htf_mr_360_diagnostics.png"

TS_OOS_START = 1751328000  # 2025-07-01T00:00:00Z (aligned with reproduce_p3_oos.py)
SYMBOLS = ("BTC", "ETH", "SOL", "XRP", "XAU")
RISK_USD = 5.0
START_EQ = 2500.0
SP_1X = 0.0005    # 5 bps per side -> 10 bps round-trip perp taker baseline
SP_15X = 0.00075  # 7.5 bps per side -> 15 bps round-trip stressed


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
        f"SELECT bar_1m, high, low, close FROM '{str(p)}'" for p in paths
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
    return (
        m1["bar_1m"].to_numpy(np.int64),
        m1["high"].to_numpy(np.float64),
        m1["low"].to_numpy(np.float64),
        m1["close"].to_numpy(np.float64),
    )


def _newey_west_t(r: np.ndarray, lags: int = 4) -> float:
    n = len(r)
    if n < 8:
        return 0.0
    mu = float(np.mean(r))
    d = r - mu
    g0 = float(np.mean(d * d))
    lrv = g0
    for k in range(1, min(lags, n - 1) + 1):
        gk = float(np.mean(d[k:] * d[:-k]))
        w = 1.0 - k / (lags + 1.0)
        lrv += 2.0 * w * gk
    se = math.sqrt(max(lrv, 1e-12) / n)
    return mu / se if se > 0 else 0.0


def _portfolio_stats(
    trades: list[dict[str, Any]],
    start_eq: float = START_EQ,
    risk_usd: float = RISK_USD,
    mc_iters: int = 1000,
) -> dict[str, Any]:
    if not trades:
        return {"n": 0, "wins": 0, "wr": 0.0, "pf": 0.0, "mean_r": 0.0, "pnl_usd": 0.0, "ret_pct": 0.0, "max_dd_pct": 0.0, "t_hac": 0.0}
    ts_sorted = sorted(trades, key=lambda x: x["entry_ts"])
    r_arr = np.array([t["r"] for t in ts_sorted], dtype=np.float64)
    pnl_arr = r_arr * risk_usd
    eq_curve = start_eq + np.cumsum(pnl_arr)
    peak = np.maximum.accumulate(np.concatenate(([start_eq], eq_curve)))
    dd = (peak[1:] - eq_curve) / np.maximum(peak[1:], 1e-9) * 100.0
    pos = pnl_arr[pnl_arr > 0].sum()
    neg = -pnl_arr[pnl_arr < 0].sum()
    pf = float(pos / neg) if neg > 0 else (99.0 if pos > 0 else 0.0)
    max_dd = float(np.max(dd)) if len(dd) else 0.0
    ret_pct = float((eq_curve[-1] - start_eq) / start_eq * 100.0)
    calmar = (ret_pct / max_dd) if max_dd > 0 else 0.0

    rng = np.random.default_rng(42)
    n = len(r_arr)
    mc_ends = np.empty(mc_iters, dtype=np.float64)
    mc_dds = np.empty(mc_iters, dtype=np.float64)
    for b in range(mc_iters):
        sample = rng.choice(pnl_arr, size=n, replace=True)
        c = start_eq + np.cumsum(sample)
        pk = np.maximum.accumulate(np.concatenate(([start_eq], c)))
        mc_ends[b] = c[-1]
        mc_dds[b] = float(np.max((pk[1:] - c) / np.maximum(pk[1:], 1e-9) * 100.0))

    return {
        "n": int(n),
        "wins": int((r_arr > 0).sum()),
        "wr": round(float((r_arr > 0).mean() * 100.0), 2),
        "pf": round(pf, 2),
        "mean_r": round(float(np.mean(r_arr)), 4),
        "pnl_usd": round(float(np.sum(pnl_arr)), 2),
        "end_eq": round(float(eq_curve[-1]), 2),
        "ret_pct": round(ret_pct, 2),
        "max_dd_pct": round(max_dd, 2),
        "calmar": round(calmar, 2),
        "t_hac": round(_newey_west_t(r_arr), 2),
        "mc_p5_eq": round(float(np.percentile(mc_ends, 5)), 2),
        "mc_dd95_pct": round(float(np.percentile(mc_dds, 95)), 2),
        "p_loss_pct": round(float((mc_ends < start_eq).mean() * 100.0), 2),
    }


def _forward_study_for_df(df: pd.DataFrame, tf_name: str, sym: str) -> list[dict[str, Any]]:
    """Quantify unconditional vs liquidation+HTF conditional forward returns across bars."""
    c = df["c"].to_numpy(np.float64)
    vwz = df["vwz48"].to_numpy(np.float64)
    clv = df["clv"].to_numpy(np.float64)
    htf = df["htf_h4_dir"].to_numpy(np.int64)
    al_rk = df["algo_l_rk"].to_numpy(np.float64)
    as_rk = df["algo_s_rk"].to_numpy(np.float64)
    al_usd = df["synth_algo_l"].to_numpy(np.float64)
    as_usd = df["synth_algo_s"].to_numpy(np.float64)
    rl_rk = df["real_l_rk"].to_numpy(np.float64)
    rs_rk = df["real_s_rk"].to_numpy(np.float64)
    oi = df["oi_c"].fillna(df["oi_usd"]).to_numpy(np.float64)
    oi_chg = np.zeros_like(oi)
    oi_chg[1:] = np.where(oi[:-1] > 0, (oi[1:] - oi[:-1]) / oi[:-1] * 100.0, 0.0)
    imb_b = df["fp_b_imb_usd"].fillna(0.0).to_numpy(np.float64)
    imb_s = df["fp_s_imb_usd"].fillna(0.0).to_numpy(np.float64)
    tot_liq = np.maximum(al_usd + as_usd, 1.0)
    l_skew = (al_usd - as_usd) / tot_liq

    h_bars = 4 if tf_name == "h4" else (12 if tf_name == "h1" else 16)
    fwd = np.full(len(c), np.nan)
    if len(c) > h_bars:
        fwd[:-h_bars] = (c[h_bars:] - c[:-h_bars]) / np.maximum(c[:-h_bars], 1e-9) * 100.0

    valid = np.isfinite(fwd) & (np.arange(len(c)) >= 250)
    buckets = {
        "UNCONDITIONAL_LONG_HTF_UP": valid & (htf > 0),
        "HTF_UP + ALGO_L>=0.90": valid & (htf > 0) & (al_rk >= 0.90),
        "HTF_UP + ALGO_L>=0.90 + VWZ<=-1.0": valid & (htf > 0) & (al_rk >= 0.90) & (vwz <= -1.0),
        "HTF_UP + ALGO_L>=0.90 + VWZ<=-1.0 + RECLAIM(CLV>0,OI<0)": valid & (htf > 0) & (al_rk >= 0.90) & (vwz <= -1.0) & (clv > 0.0) & (oi_chg < 0.0),
        "HTF_UP + ALGO_L>=0.90 + VWZ<=-1.0 + FP_BUY_ABS": valid & (htf > 0) & (al_rk >= 0.90) & (vwz <= -1.0) & (imb_b > imb_s),
        "HTF_UP + SKEW_DOM_LONG(>0.35) + ALGO_L>=0.90 + CLV>0": valid & (htf > 0) & (al_rk >= 0.90) & (l_skew > 0.35) & (clv > 0.0),
        "UNCONDITIONAL_SHORT_HTF_DN": valid & (htf < 0),
        "HTF_DN + ALGO_S>=0.90": valid & (htf < 0) & (as_rk >= 0.90),
        "HTF_DN + ALGO_S>=0.90 + VWZ>=+1.0": valid & (htf < 0) & (as_rk >= 0.90) & (vwz >= 1.0),
        "HTF_DN + ALGO_S>=0.90 + VWZ>=+1.0 + REJECT(CLV<0,OI<0)": valid & (htf < 0) & (as_rk >= 0.90) & (vwz >= 1.0) & (clv < 0.0) & (oi_chg < 0.0),
        "HTF_DN + ALGO_S>=0.90 + VWZ>=+1.0 + FP_SELL_ABS": valid & (htf < 0) & (as_rk >= 0.90) & (vwz >= 1.0) & (imb_s > imb_b),
        "HTF_DN + SKEW_DOM_SHORT(<-0.35) + ALGO_S>=0.90 + CLV<0": valid & (htf < 0) & (as_rk >= 0.90) & (l_skew < -0.35) & (clv < 0.0),
        "REAL_OVERLAP_HTF_UP + REAL_L>=0.90 + VWZ<=-1.0": valid & (htf > 0) & np.isfinite(rl_rk) & (rl_rk >= 0.90) & (vwz <= -1.0),
        "REAL_OVERLAP_HTF_DN + REAL_S>=0.90 + VWZ>=+1.0": valid & (htf < 0) & np.isfinite(rs_rk) & (rs_rk >= 0.90) & (vwz >= 1.0),
    }

    rows = []
    for label, m in buckets.items():
        idx = np.where(m)[0]
        if len(idx) < 5:
            continue
        sgn = -1.0 if "HTF_DN" in label else 1.0
        dir_ret = fwd[idx] * sgn
        t_val = _newey_west_t(dir_ret)
        rows.append({
            "symbol": sym,
            "tf": tf_name,
            "bucket": label,
            "horizon_bars": h_bars,
            "n": int(len(idx)),
            "mean_dir_ret_pct": round(float(np.mean(dir_ret)), 3),
            "median_dir_ret_pct": round(float(np.median(dir_ret)), 3),
            "win_pct": round(float((dir_ret > 0).mean() * 100.0), 2),
            "t_hac": round(t_val, 2),
        })
    return rows


def _extract_p3_signals(df: pd.DataFrame, liq_source: str, tf_name: str, require_reclaim: bool = False, skew_min: float = 0.0) -> list[dict[str, Any]]:
    """Exact P3 causal WaveTrend + Liq rules parameterized by liquidation source & optional guards."""
    if liq_source == "legacy":
        l_rk = df["legacy_l_rk"].to_numpy(np.float64)
        s_rk = df["legacy_s_rk"].to_numpy(np.float64)
        l_usd = df["legacy_l"].fillna(0.0).to_numpy(np.float64)
        s_usd = df["legacy_s"].fillna(0.0).to_numpy(np.float64)
    elif liq_source == "algo":
        l_rk = df["algo_l_rk"].to_numpy(np.float64)
        s_rk = df["algo_s_rk"].to_numpy(np.float64)
        l_usd = df["synth_algo_l"].fillna(0.0).to_numpy(np.float64)
        s_usd = df["synth_algo_s"].fillna(0.0).to_numpy(np.float64)
    elif liq_source == "real":
        l_rk = df["real_l_rk"].to_numpy(np.float64)
        s_rk = df["real_s_rk"].to_numpy(np.float64)
        l_usd = df["real_long_liq_usd"].fillna(0.0).to_numpy(np.float64)
        s_usd = df["real_short_liq_usd"].fillna(0.0).to_numpy(np.float64)
    else:  # blended real-first
        l_rk = df["real_l_rk"].fillna(df["algo_l_rk"]).to_numpy(np.float64)
        s_rk = df["real_s_rk"].fillna(df["algo_s_rk"]).to_numpy(np.float64)
        l_usd = df["real_long_liq_usd"].fillna(df["synth_algo_l"]).fillna(0.0).to_numpy(np.float64)
        s_usd = df["real_short_liq_usd"].fillna(df["synth_algo_s"]).fillna(0.0).to_numpy(np.float64)

    c = df["c"].to_numpy(np.float64)
    h = df["h"].to_numpy(np.float64)
    l = df["l"].to_numpy(np.float64)
    cts = df["close_ts"].to_numpy(np.int64)
    atr = df["atr14"].to_numpy(np.float64)
    e233 = df["e233"].to_numpy(np.float64)
    wt1 = df["wt1"].to_numpy(np.float64)
    wt2 = df["wt2"].to_numpy(np.float64)
    wth = df["wt_hist"].to_numpy(np.float64)
    clv = df["clv"].to_numpy(np.float64)
    vwz = df["vwz48"].to_numpy(np.float64)
    htf = df["htf_h4_dir"].to_numpy(np.int64)

    setups = []
    min_i = 235
    for i in range(min_i, len(df)):
        if not np.isfinite(atr[i]) or atr[i] <= 0 or not np.isfinite(e233[i]):
            continue
        if not np.isfinite(l_rk[i]) or not np.isfinite(s_rk[i]):
            continue
        tot_u = l_usd[i] + s_usd[i]
        if tf_name == "h4":
            # WT_LIQ_TREND_CONT: H4 trend with WT slope & extreme liq
            if c[i] < e233[i] and (wth[i] < 0 or wt1[i] < wt1[i - 1]) and (wt1[i] > -45.0):
                if l_rk[i] >= 0.85 or (l_rk[i - 1] >= 0.90 and wth[i] < wth[i - 1]):
                    if skew_min > 0 and tot_u > 0 and ((l_usd[i] - s_usd[i]) / tot_u) < skew_min:
                        continue
                    if require_reclaim and clv[i] > 0.30:
                        continue
                    setups.append({"i": i, "side": -1, "entry": c[i], "sl": max(h[i], h[i - 1]) + 1.15 * atr[i], "close_ts": int(cts[i]), "atr": atr[i], "vwz": vwz[i]})
            elif c[i] > e233[i] and (wth[i] > 0 or wt1[i] > wt1[i - 1]) and (wt1[i] < 45.0):
                if s_rk[i] >= 0.85 or (s_rk[i - 1] >= 0.90 and wth[i] > wth[i - 1]):
                    if skew_min > 0 and tot_u > 0 and ((s_usd[i] - l_usd[i]) / tot_u) < skew_min:
                        continue
                    if require_reclaim and clv[i] < -0.30:
                        continue
                    setups.append({"i": i, "side": 1, "entry": c[i], "sl": min(l[i], l[i - 1]) - 1.15 * atr[i], "close_ts": int(cts[i]), "atr": atr[i], "vwz": vwz[i]})
        elif tf_name == "h1":
            # WT_LIQ_1H_CONT
            if c[i] < e233[i] and wt1[i] > -45.0 and ((wth[i] < 0 and wth[i - 1] >= 0) or (wt1[i] < wt1[i - 1] and l_rk[i] >= 0.88)):
                if l_rk[i] >= 0.82 or l_rk[i - 1] >= 0.88:
                    if require_reclaim and (htf[i] > 0 or clv[i] > 0.25 or ((l_usd[i] - s_usd[i]) / max(tot_u, 1.0)) < skew_min):
                        continue
                    setups.append({"i": i, "side": -1, "entry": c[i], "sl": max(h[i], h[i - 1]) + 1.15 * atr[i], "close_ts": int(cts[i]), "atr": atr[i], "vwz": vwz[i]})
            elif c[i] > e233[i] and wt1[i] < 45.0 and ((wth[i] > 0 and wth[i - 1] <= 0) or (wt1[i] > wt1[i - 1] and s_rk[i] >= 0.88)):
                if s_rk[i] >= 0.82 or s_rk[i - 1] >= 0.88:
                    if require_reclaim and (htf[i] < 0 or clv[i] < -0.25 or ((s_usd[i] - l_usd[i]) / max(tot_u, 1.0)) < skew_min):
                        continue
                    setups.append({"i": i, "side": 1, "entry": c[i], "sl": min(l[i], l[i - 1]) - 1.15 * atr[i], "close_ts": int(cts[i]), "atr": atr[i], "vwz": vwz[i]})
    return setups


def _extract_htf_mr_flush_setups(
    df: pd.DataFrame,
    tf_name: str,
    liq_source: str = "algo",
    rk_thresh: float = 0.90,
    vwz_thresh: float = 1.0,
    use_oi_filter: bool = False,
    use_fp_filter: bool = False,
    use_clv_filter: bool = True,
    use_skew_filter: bool = False,
    sl_atr_mult: float = 1.5,
) -> list[dict[str, Any]]:
    """True HTF-Trend-Aligned Mean Reversion along Liquidation Flushes/Squeezes:
       - HTF UP (H4 > EMA233) + Long Liq Spike + Negative VWZ + Reclaim -> LONG
       - HTF DN (H4 < EMA233) + Short Liq Spike + Positive VWZ + Reject  -> SHORT
    """
    if liq_source == "real":
        l_rk = df["real_l_rk"].to_numpy(np.float64)
        s_rk = df["real_s_rk"].to_numpy(np.float64)
        l_usd = df["real_long_liq_usd"].fillna(0.0).to_numpy(np.float64)
        s_usd = df["real_short_liq_usd"].fillna(0.0).to_numpy(np.float64)
    elif liq_source == "legacy":
        l_rk = df["legacy_l_rk"].to_numpy(np.float64)
        s_rk = df["legacy_s_rk"].to_numpy(np.float64)
        l_usd = df["legacy_l"].fillna(0.0).to_numpy(np.float64)
        s_usd = df["legacy_s"].fillna(0.0).to_numpy(np.float64)
    elif liq_source == "blended":
        l_rk = df["real_l_rk"].fillna(df["algo_l_rk"]).to_numpy(np.float64)
        s_rk = df["real_s_rk"].fillna(df["algo_s_rk"]).to_numpy(np.float64)
        l_usd = df["real_long_liq_usd"].fillna(df["synth_algo_l"]).fillna(0.0).to_numpy(np.float64)
        s_usd = df["real_short_liq_usd"].fillna(df["synth_algo_s"]).fillna(0.0).to_numpy(np.float64)
    else:  # algo
        l_rk = df["algo_l_rk"].to_numpy(np.float64)
        s_rk = df["algo_s_rk"].to_numpy(np.float64)
        l_usd = df["synth_algo_l"].fillna(0.0).to_numpy(np.float64)
        s_usd = df["synth_algo_s"].fillna(0.0).to_numpy(np.float64)

    c = df["c"].to_numpy(np.float64)
    h = df["h"].to_numpy(np.float64)
    l = df["l"].to_numpy(np.float64)
    cts = df["close_ts"].to_numpy(np.int64)
    atr = df["atr14"].to_numpy(np.float64)
    vwz = df["vwz48"].to_numpy(np.float64)
    clv = df["clv"].to_numpy(np.float64)
    htf = df["htf_h4_dir"].to_numpy(np.int64)
    oi = df["oi_c"].fillna(df["oi_usd"]).to_numpy(np.float64)
    imb_b = df["fp_b_imb_usd"].fillna(0.0).to_numpy(np.float64)
    imb_s = df["fp_s_imb_usd"].fillna(0.0).to_numpy(np.float64)

    oi_chg = np.zeros_like(oi)
    oi_chg[1:] = np.where(oi[:-1] > 0, (oi[1:] - oi[:-1]) / oi[:-1] * 100.0, 0.0)

    setups = []
    last_bar = -999
    cooldown = 2 if tf_name == "h4" else (4 if tf_name == "h1" else 8)
    for i in range(235, len(df)):
        if i - last_bar < cooldown:
            continue
        if not np.isfinite(atr[i]) or atr[i] <= 0:
            continue
        if not np.isfinite(l_rk[i]) or not np.isfinite(s_rk[i]):
            continue
        tot_u = max(l_usd[i] + s_usd[i], 1.0)
        skew = (l_usd[i] - s_usd[i]) / tot_u

        # LONG Mean Reversion on Long Liquidation Flush along HTF UP
        if htf[i] > 0 and l_rk[i] >= rk_thresh and vwz[i] <= -vwz_thresh:
            if use_clv_filter and clv[i] <= 0.0:
                continue
            if use_oi_filter and oi_chg[i] >= 0.0:
                continue
            if use_fp_filter and (imb_b[i] + imb_s[i] > 0) and (imb_b[i] <= imb_s[i]):
                continue
            if use_skew_filter and skew < 0.25:
                continue
            sl_px = min(l[i], l[i - 1]) - sl_atr_mult * atr[i]
            setups.append({"i": i, "side": 1, "entry": c[i], "sl": sl_px, "close_ts": int(cts[i]), "atr": atr[i], "vwz": vwz[i]})
            last_bar = i

        # SHORT Mean Reversion on Short Liquidation Squeeze along HTF DOWN
        elif htf[i] < 0 and s_rk[i] >= rk_thresh and vwz[i] >= vwz_thresh:
            if use_clv_filter and clv[i] >= 0.0:
                continue
            if use_oi_filter and oi_chg[i] >= 0.0:
                continue
            if use_fp_filter and (imb_b[i] + imb_s[i] > 0) and (imb_s[i] <= imb_b[i]):
                continue
            if use_skew_filter and skew > -0.25:
                continue
            sl_px = max(h[i], h[i - 1]) + sl_atr_mult * atr[i]
            setups.append({"i": i, "side": -1, "entry": c[i], "sl": sl_px, "close_ts": int(cts[i]), "atr": atr[i], "vwz": vwz[i]})
            last_bar = i
    return setups


def _extract_s18_setups(
    df: pd.DataFrame,
    require_htf: bool = False,
    liq_rk_min: float = 0.0,
    liq_source: str = "algo",
    symmetric_shorts: bool = False,
) -> list[dict[str, Any]]:
    """S18 Kaminsky-Lo Flush Reclaim upgraded with HTF EMA233 & Liquidations."""
    c = df["c"].to_numpy(np.float64)
    h = df["h"].to_numpy(np.float64)
    l = df["l"].to_numpy(np.float64)
    cts = df["close_ts"].to_numpy(np.int64)
    atr = df["atr14"].to_numpy(np.float64)
    vwz = df["vwz48"].to_numpy(np.float64)
    clv = df["clv"].to_numpy(np.float64)
    htf = df["htf_h4_dir"].to_numpy(np.int64)
    qvol = df["qvol"].to_numpy(np.float64)
    td = df["taker_delta_usd"].to_numpy(np.float64)
    oi = df["oi_c"].fillna(df["oi_usd"]).to_numpy(np.float64)
    vol_ma20 = pd.Series(qvol).rolling(20, min_periods=5).mean().to_numpy(np.float64)
    oi_chg_6b = np.zeros_like(oi)
    oi_chg_6b[6:] = np.where(oi[:-6] > 0, (oi[6:] - oi[:-6]) / oi[:-6] * 100.0, 0.0)

    if liq_source == "real":
        l_rk = df["real_l_rk"].to_numpy(np.float64)
        s_rk = df["real_s_rk"].to_numpy(np.float64)
    else:
        l_rk = df["algo_l_rk"].to_numpy(np.float64)
        s_rk = df["algo_s_rk"].to_numpy(np.float64)

    setups = []
    last_bar = -999
    for i in range(235, len(df)):
        if i - last_bar < 4:
            continue
        if not np.isfinite(atr[i]) or atr[i] <= 0 or not np.isfinite(vol_ma20[i]) or vol_ma20[i] <= 0:
            continue
        vol_rel = qvol[i] / vol_ma20[i]
        # Long flush reclaim
        if vwz[i] < -1.8 and oi_chg_6b[i] < -5.0 and vol_rel > 1.5 and clv[i] > 0.10 and td[i] > 0:
            if require_htf and htf[i] <= 0:
                continue
            if liq_rk_min > 0 and (not np.isfinite(l_rk[i]) or l_rk[i] < liq_rk_min):
                continue
            setups.append({"i": i, "side": 1, "entry": c[i], "sl": min(l[i], l[i - 1]) - 1.5 * atr[i], "close_ts": int(cts[i]), "atr": atr[i], "vwz": vwz[i]})
            last_bar = i
        # Symmetric short squeeze reclaim along HTF down
        elif symmetric_shorts and vwz[i] > 1.8 and oi_chg_6b[i] < -5.0 and vol_rel > 1.5 and clv[i] < -0.10 and td[i] < 0:
            if require_htf and htf[i] >= 0:
                continue
            if liq_rk_min > 0 and (not np.isfinite(s_rk[i]) or s_rk[i] < liq_rk_min):
                continue
            setups.append({"i": i, "side": -1, "entry": c[i], "sl": max(h[i], h[i - 1]) + 1.5 * atr[i], "close_ts": int(cts[i]), "atr": atr[i], "vwz": vwz[i]})
            last_bar = i
    return setups


def _run_1m_setups(
    df: pd.DataFrame,
    setups: list[dict[str, Any]],
    m1_tuple: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    sym: str,
    tf_name: str,
    sp_frac: float = SP_1X,
    exit_mode: str = "chandelier",
) -> list[dict[str, Any]]:
    m1_ts, m1_hi, m1_lo, m1_cl = m1_tuple
    cts_arr = df["close_ts"].to_numpy(np.int64)
    atr_arr = df["atr14"].to_numpy(np.float64)
    t_max_m1 = int(m1_ts[-1]) if len(m1_ts) else 0
    trades = []
    last_exit_ts = 0
    max_hold = 12 if tf_name == "h4" else (7 if tf_name == "h1" else 3)

    for s in setups:
        if s["close_ts"] < last_exit_ts or s["close_ts"] >= t_max_m1:
            continue
        t0 = int(np.searchsorted(m1_ts, s["close_ts"], side="left"))
        if t0 >= len(m1_ts):
            continue
        entry = float(s["entry"])
        sl = float(s["sl"])
        if exit_mode == "fixed_3r":
            r_dist = abs(entry - sl)
            tp = entry + 3.0 * r_dist if s["side"] == 1 else entry - 3.0 * r_dist
            sim = _sim_be15_tp3_v3_fast(m1_ts, m1_hi, m1_lo, m1_cl, t0, entry, sl, tp, s["side"], 0, sp_frac, is_market=True)
        else:
            sim = _sim_chandelier_1m_trade(
                m1_ts, m1_hi, m1_lo, m1_cl, t0, entry, sl, s["side"],
                0, sp_frac, cts_arr, atr_arr, is_market=True,
                be_r=1.25, step2_r=2.0, trail_atr_mult=3.5, max_tp_r=5.0, max_hold_days=max_hold,
            )
        if sim is None:
            continue
        r_net, reason, entry_ts, exit_ts = sim
        last_exit_ts = int(exit_ts)
        trades.append({
            "symbol": sym,
            "tf": tf_name,
            "side": s["side"],
            "entry_ts": int(entry_ts),
            "exit_ts": int(exit_ts),
            "r": float(r_net),
            "reason": int(reason),
        })
    return trades


def main() -> None:
    warnings.filterwarnings("ignore")
    data_map: dict[tuple[str, str], pd.DataFrame] = {}
    m1_map: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
    for sym in SYMBOLS:
        m1 = _load_1m_arrays(sym)
        if m1 is not None:
            m1_map[sym] = m1
        for tf in ("m5", "m15", "h1", "h4"):
            p = DB_DIR / f"{sym}_{tf}.parquet"
            if p.exists():
                data_map[(sym, tf)] = pd.read_parquet(p)

    # 1. Track C1: Unconditional vs Conditional Expectancy Map
    fwd_rows = []
    for sym in SYMBOLS:
        for tf in ("m15", "h1", "h4"):
            if (sym, tf) in data_map:
                fwd_rows.extend(_forward_study_for_df(data_map[(sym, tf)], tf, sym))

    fwd_agg = (
        pd.DataFrame(fwd_rows)
        .groupby(["tf", "bucket"], as_index=False)
        .agg(
            n_sum=("n", "sum"),
            mean_ret=("mean_dir_ret_pct", "mean"),
            win_pct=("win_pct", "mean"),
            mean_t=("t_hac", "mean"),
        )
    )

    # 2. Track A: P3 Baseline + BTC_1H Diagnosis + Synth vs Real Comparison (4H + 1H, IS & OOS)
    p3_variants = [
        ("P3_4H_LEGACY", "h4", "legacy", False, 0.0, SP_1X),
        ("P3_4H_ALGO_MV", "h4", "algo", False, 0.0, SP_1X),
        ("P3_4H_BLENDED_REAL", "h4", "blended", False, 0.0, SP_1X),
        ("P3_1H_LEGACY", "h1", "legacy", False, 0.0, SP_1X),
        ("P3_1H_ALGO_MV", "h1", "algo", False, 0.0, SP_1X),
        ("P3_1H_ALGO_UPGRADED_HTF", "h1", "algo", True, 0.20, SP_1X),
    ]
    p3_results: dict[str, Any] = {}
    btc_1h_diag: dict[str, Any] = {}

    for name, tf_k, lsrc, req_rec, sk_min, spf in p3_variants:
        is_tr, oos_tr, ovl_tr = [], [], []
        for sym in ("BTC", "ETH", "SOL", "XRP", "XAU"):
            if (sym, tf_k) not in data_map or sym not in m1_map:
                continue
            df = data_map[(sym, tf_k)]
            real_mask = df["real_long_liq_usd"].notna().to_numpy(bool)
            real_start = int(df.loc[real_mask, "close_ts"].min()) if real_mask.any() else 2_000_000_000
            setups = _extract_p3_signals(df, lsrc, tf_k, require_reclaim=req_rec, skew_min=sk_min)
            tr = _run_1m_setups(df, setups, m1_map[sym], sym, tf_k, sp_frac=spf, exit_mode="chandelier")
            if sym == "BTC" and tf_k == "h1":
                btc_oos = [t for t in tr if t["entry_ts"] >= TS_OOS_START]
                btc_1h_diag[name] = {
                    "all": _portfolio_stats(btc_oos),
                    "longs": _portfolio_stats([t for t in btc_oos if t["side"] == 1]),
                    "shorts": _portfolio_stats([t for t in btc_oos if t["side"] == -1]),
                }
            is_tr.extend([t for t in tr if t["entry_ts"] < TS_OOS_START])
            oos_tr.extend([t for t in tr if t["entry_ts"] >= TS_OOS_START])
            ovl_tr.extend([t for t in tr if t["entry_ts"] >= real_start])
        p3_results[name] = {
            "IS": _portfolio_stats(is_tr),
            "OOS": _portfolio_stats(oos_tr),
            "REAL_OVERLAP": _portfolio_stats(ovl_tr),
        }

    # Direct apples-to-apples Real-CoinGlass vs Algo vs Legacy on the exact Overlap window
    real_vs_synth_ovl: dict[str, Any] = {}
    for lsrc in ("legacy", "algo", "real"):
        ovl_4h, ovl_1h = [], []
        for sym in SYMBOLS:
            for tf_k, bag in (("h4", ovl_4h), ("h1", ovl_1h)):
                if (sym, tf_k) not in data_map or sym not in m1_map:
                    continue
                df = data_map[(sym, tf_k)]
                rm = df["real_long_liq_usd"].notna()
                if not rm.any():
                    continue
                rstart = int(df.loc[rm, "close_ts"].min())
                setups = _extract_p3_signals(df, lsrc, tf_k)
                tr = _run_1m_setups(df, setups, m1_map[sym], sym, tf_k, sp_frac=SP_1X)
                bag.extend([t for t in tr if t["entry_ts"] >= rstart])
        real_vs_synth_ovl[lsrc] = {
            "H4_OVERLAP": _portfolio_stats(ovl_4h),
            "H1_OVERLAP": _portfolio_stats(ovl_1h),
        }

    # 3. Track B: Mean Reversion Along HTF Trend (m15, h1, h4) + S18 Upgrades
    mr_configs = [
        ("HTF_MR_M15_ALGO_BASE", "m15", "algo", 0.92, 1.2, False, False, True, False, 1.5, "chandelier", SP_1X),
        ("HTF_MR_M15_ALGO_OI_FP", "m15", "algo", 0.92, 1.2, True, True, True, False, 1.5, "chandelier", SP_1X),
        ("HTF_MR_H1_ALGO_BASE", "h1", "algo", 0.90, 1.0, False, False, True, False, 1.5, "chandelier", SP_1X),
        ("HTF_MR_H1_ALGO_OI_SKEW", "h1", "algo", 0.90, 1.0, True, False, True, True, 1.5, "chandelier", SP_1X),
        ("HTF_MR_H1_ALGO_FIXED3R", "h1", "algo", 0.90, 1.0, True, False, True, False, 1.5, "fixed_3r", SP_1X),
        ("HTF_MR_H1_LEGACY_BASE", "h1", "legacy", 0.90, 1.0, True, False, True, False, 1.5, "chandelier", SP_1X),
        ("HTF_MR_H4_ALGO_BASE", "h4", "algo", 0.88, 0.8, False, False, True, False, 1.5, "chandelier", SP_1X),
        ("HTF_MR_H4_ALGO_OI_15X", "h4", "algo", 0.88, 0.8, True, False, True, False, 1.5, "chandelier", SP_15X),
        ("HTF_MR_H1_ALGO_OI_15X", "h1", "algo", 0.90, 1.0, True, False, True, False, 1.5, "chandelier", SP_15X),
    ]
    mr_results: dict[str, Any] = {}
    best_curves: dict[str, list[dict[str, Any]]] = {}

    for cname, tf_k, lsrc, rk_t, vwz_t, u_oi, u_fp, u_clv, u_sk, sl_m, ex_m, spf in mr_configs:
        is_tr, oos_tr, ovl_tr = [], [], []
        for sym in SYMBOLS:
            if (sym, tf_k) not in data_map or sym not in m1_map:
                continue
            df = data_map[(sym, tf_k)]
            rm = df["real_long_liq_usd"].notna()
            rstart = int(df.loc[rm, "close_ts"].min()) if rm.any() else 2_000_000_000
            setups = _extract_htf_mr_flush_setups(
                df, tf_k, liq_source=lsrc, rk_thresh=rk_t, vwz_thresh=vwz_t,
                use_oi_filter=u_oi, use_fp_filter=u_fp, use_clv_filter=u_clv,
                use_skew_filter=u_sk, sl_atr_mult=sl_m,
            )
            tr = _run_1m_setups(df, setups, m1_map[sym], sym, tf_k, sp_frac=spf, exit_mode=ex_m)
            is_tr.extend([t for t in tr if t["entry_ts"] < TS_OOS_START])
            oos_tr.extend([t for t in tr if t["entry_ts"] >= TS_OOS_START])
            ovl_tr.extend([t for t in tr if t["entry_ts"] >= rstart])
        mr_results[cname] = {"IS": _portfolio_stats(is_tr), "OOS": _portfolio_stats(oos_tr), "REAL_OVERLAP": _portfolio_stats(ovl_tr)}
        if cname in ("HTF_MR_H1_ALGO_BASE", "HTF_MR_H1_ALGO_OI_SKEW", "HTF_MR_H4_ALGO_BASE"):
            best_curves[cname] = sorted(oos_tr, key=lambda x: x["entry_ts"])

    # Apples-to-apples HTF_MR Real-CoinGlass vs Algo vs Legacy on Overlap window
    mr_ovl_cmp: dict[str, Any] = {}
    for lsrc in ("legacy", "algo", "real"):
        tr_h1, tr_m15 = [], []
        for sym in SYMBOLS:
            for tf_k, rk_t, vwz_t, bag in (("h1", 0.90, 1.0, tr_h1), ("m15", 0.92, 1.2, tr_m15)):
                if (sym, tf_k) not in data_map or sym not in m1_map:
                    continue
                df = data_map[(sym, tf_k)]
                rm = df["real_long_liq_usd"].notna()
                if not rm.any():
                    continue
                rstart = int(df.loc[rm, "close_ts"].min())
                setups = _extract_htf_mr_flush_setups(df, tf_k, liq_source=lsrc, rk_thresh=rk_t, vwz_thresh=vwz_t, use_oi_filter=True, use_clv_filter=True)
                tr = _run_1m_setups(df, setups, m1_map[sym], sym, tf_k, sp_frac=SP_1X)
                bag.extend([t for t in tr if t["entry_ts"] >= rstart])
        mr_ovl_cmp[lsrc] = {"H1_OVERLAP": _portfolio_stats(tr_h1), "M15_OVERLAP": _portfolio_stats(tr_m15)}

    # 4. S18 Upgrades Comparison (Raw S18 vs +HTF EMA233 vs +HTF + Liq)
    s18_results: dict[str, Any] = {}
    for label, req_htf, lrk, sym_s in [
        ("S18_H1_RAW_LONG", False, 0.0, False),
        ("S18_H1_HTF_EMA233", True, 0.0, True),
        ("S18_H1_HTF_LIQ85", True, 0.85, True),
        ("S18_H4_HTF_LIQ80", True, 0.80, True),
    ]:
        tf_k = "h4" if "H4" in label else "h1"
        is_tr, oos_tr = [], []
        for sym in SYMBOLS:
            if (sym, tf_k) not in data_map or sym not in m1_map:
                continue
            df = data_map[(sym, tf_k)]
            setups = _extract_s18_setups(df, require_htf=req_htf, liq_rk_min=lrk, liq_source="algo", symmetric_shorts=sym_s)
            tr = _run_1m_setups(df, setups, m1_map[sym], sym, tf_k, sp_frac=SP_1X)
            is_tr.extend([t for t in tr if t["entry_ts"] < TS_OOS_START])
            oos_tr.extend([t for t in tr if t["entry_ts"] >= TS_OOS_START])
        s18_results[label] = {"IS": _portfolio_stats(is_tr), "OOS": _portfolio_stats(oos_tr)}

    summary = {
        "oos_start_ts": TS_OOS_START,
        "symbols": list(SYMBOLS),
        "forward_expectancy_agg": fwd_agg.round(4).to_dict("records"),
        "p3_comparison": p3_results,
        "btc_1h_diagnosis": btc_1h_diag,
        "p3_real_overlap": real_vs_synth_ovl,
        "htf_mr_results": mr_results,
        "htf_mr_real_overlap": mr_ovl_cmp,
        "s18_upgrades": s18_results,
    }
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    # Render diagnostic summary chart cleanly
    try:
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

        # Panel 1: P3 Legacy vs Algo MV vs BTC_1H fix OOS PF & PnL
        ax = axes[0, 0]
        p3_keys = list(p3_results.keys())
        pnls = [p3_results[k]["OOS"]["pnl_usd"] for k in p3_keys]
        colors = ["#64748b" if "LEGACY" in k else ("#22c55e" if pnl > 0 else "#ef4444") for k, pnl in zip(p3_keys, pnls)]
        ax.barh(p3_keys, pnls, color=colors)
        ax.axvline(0, color="#94a3b8", lw=0.8)
        ax.set_title("P3 WaveTrend+Liq OOS PnL ($5 risk/trade, >=2025-07-01)", color="#f8fafc", fontsize=11)
        ax.set_xlabel("OOS Net PnL (USD)", color="#cbd5e1")

        # Panel 2: HTF Mean Reversion OOS PnL
        ax = axes[0, 1]
        mr_keys = list(mr_results.keys())
        mr_pnls = [mr_results[k]["OOS"]["pnl_usd"] for k in mr_keys]
        mr_cols = ["#f59e0b" if "15X" in k else ("#38bdf8" if p > 0 else "#ef4444") for k, p in zip(mr_keys, mr_pnls)]
        ax.barh(mr_keys, mr_pnls, color=mr_cols)
        ax.axvline(0, color="#94a3b8", lw=0.8)
        ax.set_title("HTF-Aligned Liq Flush Mean Reversion OOS PnL", color="#f8fafc", fontsize=11)
        ax.set_xlabel("OOS Net PnL (USD)", color="#cbd5e1")

        # Panel 3: OOS Equity curves of top HTF-MR models
        ax = axes[1, 0]
        for cname, trs in best_curves.items():
            if not trs:
                continue
            eq = START_EQ + np.cumsum(np.array([t["r"] * RISK_USD for t in trs]))
            ax.plot(np.arange(1, len(eq) + 1), eq, label=f"{cname} (n={len(eq)})", lw=1.8)
        ax.axhline(START_EQ, color="#64748b", ls="--", lw=0.8)
        ax.set_title("Untouched OOS Equity Curves (1m Exact Execution)", color="#f8fafc", fontsize=11)
        ax.set_xlabel("Trade #", color="#cbd5e1")
        ax.set_ylabel("Equity ($)", color="#cbd5e1")
        ax.legend(facecolor="#1e293b", edgecolor="#334155", labelcolor="#f8fafc", fontsize=8)

        # Panel 4: Real CoinGlass Overlap PF comparison
        ax = axes[1, 1]
        ovl_labels = ["H1_MR Legacy", "H1_MR AlgoMV", "H1_MR RealCG", "H4_P3 Legacy", "H4_P3 AlgoMV", "H4_P3 RealCG"]
        ovl_pfs = [
            mr_ovl_cmp["legacy"]["H1_OVERLAP"]["pf"],
            mr_ovl_cmp["algo"]["H1_OVERLAP"]["pf"],
            mr_ovl_cmp["real"]["H1_OVERLAP"]["pf"],
            real_vs_synth_ovl["legacy"]["H4_OVERLAP"]["pf"],
            real_vs_synth_ovl["algo"]["H4_OVERLAP"]["pf"],
            real_vs_synth_ovl["real"]["H4_OVERLAP"]["pf"],
        ]
        ax.bar(ovl_labels, ovl_pfs, color=["#64748b", "#38bdf8", "#22c55e", "#64748b", "#38bdf8", "#22c55e"])
        ax.axhline(1.0, color="#ef4444", ls="--", lw=0.8)
        ax.tick_params(axis="x", rotation=25)
        ax.set_title("Real CoinGlass Overlap Window: Legacy vs AlgoMV vs RealCG (PF)", color="#f8fafc", fontsize=11)
        ax.set_ylabel("Profit Factor", color="#cbd5e1")

        plt.tight_layout()
        DEFAULT_CHART_PATH.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(DEFAULT_CHART_PATH, dpi=150)
        plt.close(fig)
    except Exception as exc:
        print(f"[WARN] chart skipped: {exc}", flush=True)

    print(f"Saved report -> {REPORT_PATH}", flush=True)


if __name__ == "__main__":
    main()
