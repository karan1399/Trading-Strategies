"""
Zero-Lookahead Live Liquidation Sweep-Timing, Heatmap-Zone Reverse Timer & Multi-Asset Radar
============================================================================================
Scores active Short (above-spot) and Long (below-spot) heatmap liquidation zones in real time
using Physics-Informed Residual Hazard Boosting:
  logit P(T_sweep <= H | X_t) = logit P_GBM(d_t, sigma_t, H) + f_theta(X_t)
calibrated on 92,228 real 15m perpetual wall snapshots across 6 liquid assets.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import math
import pickle
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from scipy import special

from ..engine import LGB_PREDICT_LOCK
from .inhouse_liq_engine import build_chart_payload, fetch_binance_live_stats, load_hybrid_klines_and_oi

PKG_ROOT = Path(__file__).resolve().parent.parent
BUNDLE_PATH = PKG_ROOT / "models" / "sweep_hazard_v1.pkl"

_BUNDLE_CACHE: Optional[Dict[str, Any]] = None

DEFAULT_RADAR_SYMS: Tuple[str, ...] = ("BTC", "ETH", "SOL", "XAU", "XAG", "CL", "SPY", "QQQ", "NVDA", "TSLA", "MSTR", "HYPE")

RADAR_PACKS: Dict[str, Tuple[str, ...]] = {
    "core": DEFAULT_RADAR_SYMS,
    "crypto": ("BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "SUI", "HYPE", "1000PEPE", "ZEC", "TAO", "AVAX"),
    "commodities": ("XAU", "XAG", "XPT", "XPD", "CL", "BZ", "NATGAS", "COPPER", "PAXG"),
    "indices": ("SPY", "QQQ", "IWM", "SOXL", "SOXS", "TQQQ", "SMH", "XLE", "GDX", "IBIT", "EWY", "EWJ"),
    "equities": ("NVDA", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA", "AMD", "AVGO", "TSM", "PLTR", "MSTR", "COIN", "HOOD"),
    "forex": ("EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD", "EURGBP", "EURJPY", "GBPJPY"),
    "all": ("BTC", "ETH", "SOL", "XRP", "HYPE", "1000PEPE", "XAU", "XAG", "CL", "BZ", "NATGAS", "COPPER", "SPY", "QQQ", "SOXL", "NVDA", "TSLA", "EURUSD", "USDJPY", "GBPUSD"),
}

HORIZON_SPECS: Tuple[Tuple[str, int, float], ...] = (
    ("30m", 2, 0.5),
    ("1h", 4, 1.0),
    ("2h", 8, 2.0),
    ("4h", 16, 4.0),
    ("12h", 48, 12.0),
    ("24h", 96, 24.0),
)


def _get_bundle() -> Optional[Dict[str, Any]]:
    global _BUNDLE_CACHE
    with LGB_PREDICT_LOCK:
        if _BUNDLE_CACHE is not None:
            return _BUNDLE_CACHE
        if BUNDLE_PATH.exists():
            with open(BUNDLE_PATH, "rb") as fh:
                _BUNDLE_CACHE = pickle.load(fh)
        return _BUNDLE_CACHE


def gbm_first_passage_prob(dist_log: float, sigma_bar: float, h_bars: float) -> float:
    denom = max(sigma_bar, 1e-6) * math.sqrt(2.0 * max(h_bars, 1e-6))
    return float(special.erfc(max(dist_log, 0.0) / denom))


def _invert_survival_quantile(h_grid: np.ndarray, F_row: np.ndarray, q: float) -> float:
    if F_row[-1] >= q:
        idx_hi = int(np.searchsorted(F_row, q, side="left"))
        idx_lo = max(0, idx_hi - 1)
        f0, f1 = float(F_row[idx_lo]), float(F_row[idx_hi])
        t0, t1 = float(h_grid[idx_lo]), float(h_grid[idx_hi])
        frac = (q - f0) / max(f1 - f0, 1e-6)
        return round(t0 + frac * (t1 - t0), 3)
    s24 = max(1.0 - float(F_row[-1]), 1e-4)
    s12 = max(1.0 - float(F_row[-2]), s24 + 1e-4)
    lam_tail = max(-math.log(s24 / s12) / 12.0, 0.008)
    extra_h = max(0.0, -math.log((1.0 - q) / s24) / lam_tail)
    return round(min(120.0, 24.0 + extra_h), 3)


def _cluster_heatmap_profile_zones(
    chart_payload: Dict[str, Any],
    spot_px: float,
) -> Tuple[List[Dict[str, float]], List[Dict[str, float]]]:
    """
    Cluster contiguous high-density bins from the active chart's heatmap `tailProfile` & `walls`
    into explicit [zone_low, zone_high, peak_price, zone_usd] sweep zones above & below spot.
    """
    y_prices = chart_payload.get("yPrices") or chart_payload.get("grid") or []
    tail_prof = chart_payload.get("tailProfile") or chart_payload.get("profile") or []
    step = float(chart_payload.get("priceStep") or chart_payload.get("step") or 0.0)
    if len(y_prices) < 4 or len(y_prices) != len(tail_prof) or step <= 0:
        return [], []

    vals = np.array(tail_prof, dtype=np.float64)
    pos_vals = vals[vals > 0]
    if len(pos_vals) == 0:
        return [], []

    p_max = float(np.max(pos_vals))
    thresh = max(p_max * 0.16, float(np.quantile(pos_vals, 0.55)))

    # Build contiguous above-threshold bands
    clusters: List[List[int]] = []
    cur: List[int] = []
    for i, v in enumerate(vals):
        if v >= thresh:
            if cur and (i - cur[-1]) > 2:
                clusters.append(cur)
                cur = [i]
            else:
                cur.append(i)
        else:
            if cur:
                clusters.append(cur)
                cur = []
    if cur:
        clusters.append(cur)

    short_zones: List[Dict[str, float]] = []
    long_zones: List[Dict[str, float]] = []

    for idxs in clusters:
        c_vals = vals[idxs]
        tot_usd = float(np.sum(c_vals))
        pk_local = int(idxs[int(np.argmax(c_vals))])
        pk_px = float(y_prices[pk_local]) + 0.5 * step
        z_low = float(y_prices[idxs[0]])
        z_high = float(y_prices[idxs[-1]]) + step
        d_pct = abs(pk_px - spot_px) / max(spot_px, 1e-12)
        if d_pct < 0.0012 or d_pct > 0.0850:
            continue
        norm_v = min(1.0, float(np.max(c_vals)) / max(p_max, 1.0))
        sal = norm_v / math.pow(max(d_pct * 100.0, 0.20), 0.65)
        z_obj = {
            "wall_price": pk_px,
            "zone_low": z_low,
            "zone_high": z_high,
            "zone_usd": tot_usd,
            "peak_usd": float(np.max(c_vals)),
            "norm": norm_v,
            "salience": sal,
        }
        if pk_px > spot_px:
            short_zones.append(z_obj)
        elif pk_px < spot_px:
            long_zones.append(z_obj)

    short_zones.sort(key=lambda z: -z["salience"])
    long_zones.sort(key=lambda z: -z["salience"])
    return short_zones[:3], long_zones[:3]


def compute_causal_sweep_timing(
    sym: str,
    candles: List[Dict[str, float]],
    oi_series: Optional[Dict[int, float]] = None,
    btc_candles: Optional[List[Dict[str, float]]] = None,
    chart_payload: Optional[Dict[str, Any]] = None,
    live_spot_override: Optional[float] = None,
    now_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Compute strictly causal multi-horizon sweep probabilities, survival ETA reverse-timer
    countdowns, heatmap zone bounds, dual-wall first-passage winner odds, and forensic drivers.
    """
    n = len(candles)
    if n < 32:
        raise ValueError(f"Need at least 32 15m candles for causal sweep hazard, got {n}")

    oi_map = oi_series or {}
    ts = np.array([int(c.get("ts", c.get("time", 0))) for c in candles], dtype=np.int64)
    if now_ms is None:
        now_ms = int((ts[-1] + 900) * 1000)
    o = np.array([float(c.get("o", c.get("open", 0.0))) for c in candles], dtype=np.float64)
    h = np.array([float(c.get("h", c.get("high", 0.0))) for c in candles], dtype=np.float64)
    l = np.array([float(c.get("l", c.get("low", 0.0))) for c in candles], dtype=np.float64)
    c = np.array([float(c.get("c", c.get("close", 0.0))) for c in candles], dtype=np.float64)
    qv = np.array([float(c.get("qvol", c.get("volUsd", 0.0))) for c in candles], dtype=np.float64)
    tbq = np.array(
        [float(c.get("taker_buy_qvol", c.get("buyUsd", qv[i] * 0.5))) for i, c in enumerate(candles)],
        dtype=np.float64,
    )
    cnt = np.array([float(c.get("trades", max(1.0, qv[i] / 1500.0))) for i, c in enumerate(candles)], dtype=np.float64)

    btc_imp_last = 0.0
    if btc_candles and len(btc_candles) >= 8:
        bc = np.array([float(x.get("c", x.get("close", 0.0))) for x in btc_candles], dtype=np.float64)
        bh = np.array([float(x.get("h", x.get("high", 0.0))) for x in btc_candles], dtype=np.float64)
        bl = np.array([float(x.get("l", x.get("low", 0.0))) for x in btc_candles], dtype=np.float64)
        b_hl = np.log(np.maximum(bh / np.maximum(bl, 1e-12), 1.0)) / math.sqrt(4.0 * math.log(2.0))
        b_sig = max(float(np.mean(b_hl[-min(16, len(b_hl)) :])), 0.0005)
        btc_imp_last = float((bc[-1] - bc[-3]) / max(bc[-3] * b_sig, 1e-9))

    log_hl = np.log(np.maximum(h / np.maximum(l, 1e-12), 1.0))
    park_1b = log_hl / math.sqrt(4.0 * math.log(2.0))
    log_ret = np.zeros(n, dtype=np.float64)
    log_ret[1:] = np.log(np.maximum(c[1:], 1e-12) / np.maximum(c[:-1], 1e-12))

    s_park = pd.Series(park_1b)
    sigma_4 = s_park.rolling(4, min_periods=2).mean().to_numpy(dtype=np.float64)
    sigma_16 = s_park.rolling(16, min_periods=4).mean().to_numpy(dtype=np.float64)
    sigma_48 = s_park.rolling(48, min_periods=8).mean().to_numpy(dtype=np.float64)
    rstd_32 = pd.Series(log_ret).rolling(32, min_periods=8).std().to_numpy(dtype=np.float64)
    sigma_t = np.maximum(0.5 * np.nan_to_num(sigma_16, nan=0.0025) + 0.5 * np.nan_to_num(rstd_32, nan=0.0025), 0.0004)

    qv_med_48 = pd.Series(qv).rolling(48, min_periods=8).median().to_numpy(dtype=np.float64)
    qv_mean_48 = pd.Series(qv).rolling(48, min_periods=8).mean().to_numpy(dtype=np.float64)
    qv_std_48 = pd.Series(qv).rolling(48, min_periods=8).std().to_numpy(dtype=np.float64)
    cnt_log = np.log1p(np.maximum(cnt, 0.0))
    cnt_mean_48 = pd.Series(cnt_log).rolling(48, min_periods=8).mean().to_numpy(dtype=np.float64)
    cnt_std_48 = pd.Series(cnt_log).rolling(48, min_periods=8).std().to_numpy(dtype=np.float64)

    taker_imb = np.where(qv > 0, 2.0 * (tbq / np.maximum(qv, 1e-9)) - 1.0, 0.0)
    cvd_4b = pd.Series(taker_imb * qv).rolling(4, min_periods=1).sum().to_numpy(dtype=np.float64) / np.maximum(
        pd.Series(qv).rolling(4, min_periods=1).sum().to_numpy(dtype=np.float64), 1e-9
    )

    doi_1b = np.zeros(n, dtype=np.float64)
    for i in range(1, n):
        t0_i, t1_i = int(ts[i - 1]), int(ts[i])
        if t0_i in oi_map and t1_i in oi_map:
            doi_1b[i] = float(oi_map[t1_i]) - float(oi_map[t0_i])
    doi_16 = pd.Series(doi_1b).rolling(16, min_periods=4).sum().to_numpy(dtype=np.float64)
    doi_16_std = pd.Series(doi_16).rolling(96, min_periods=12).std().to_numpy(dtype=np.float64)
    oi_coil_z = np.clip(np.nan_to_num(doi_16 / np.maximum(doi_16_std, 1e-9), nan=0.0), -5.0, 5.0)

    log_step = math.log(1.0 + 0.0025)
    tiers = ((0.0095, 0.30), (0.0195, 0.36), (0.0385, 0.24), (0.0720, 0.10))
    act_short: Dict[int, List[float]] = {}
    act_long: Dict[int, List[float]] = {}
    peak_hist: deque[float] = deque(maxlen=672)
    pos_doi_hist: deque[float] = deque(maxlen=672)
    hawkes_short = 0.0
    hawkes_long = 0.0
    decay_h4 = math.exp(-1.0 / 4.0)

    for t in range(n):
        hi_t, lo_t, cl_t, op_t = h[t], l[t], c[t], o[t]
        mid_t = 0.25 * (op_t + hi_t + lo_t + cl_t)
        hk = int(math.floor(math.log(max(hi_t, 1e-12)) / log_step))
        lk = int(math.floor(math.log(max(lo_t, 1e-12)) / log_step))
        denom = max(peak_hist) if peak_hist else max(qv[t], 1.0)

        hawkes_short *= decay_h4
        hawkes_long *= decay_h4

        swept_s = sum(act_short.pop(k)[0] for k in [k for k in act_short if k <= hk])
        if swept_s > 0:
            hawkes_short += min(3.0, swept_s / max(denom, 1.0))
        swept_l = sum(act_long.pop(k)[0] for k in [k for k in act_long if k >= lk])
        if swept_l > 0:
            hawkes_long += min(3.0, swept_l / max(denom, 1.0))

        for mp, cur_ext in ((act_short, hi_t), (act_long, lo_t)):
            dead = []
            for k, v in mp.items():
                v[0] *= 0.994
                if v[0] < denom * 0.03:
                    dead.append(k)
                else:
                    w_px = math.exp(k * log_step)
                    if abs(w_px - cur_ext) / cl_t <= 0.0045 and (t - v[4]) >= 3:
                        v[3] += 1.0
                        v[4] = float(t)
            for k in dead:
                del mp[k]

        doi_v = doi_1b[t]
        if doi_v > 0:
            pos_doi_hist.append(doi_v * mid_t)
        q70_doi = float(np.quantile(pos_doi_hist, 0.68)) if len(pos_doi_hist) >= 24 else 0.0
        is_sh = t >= 2 and (h[t - 1] >= h[t - 2]) and (h[t - 1] >= hi_t)
        is_sl = t >= 2 and (l[t - 1] <= l[t - 2]) and (l[t - 1] <= lo_t)
        doi_usd = max(0.0, doi_v * mid_t)

        if is_sh or is_sl or (doi_usd > 0 and doi_usd >= q70_doi):
            pool = qv[t] * 0.08 + doi_usd * 2.4
            tb_share = (tbq[t] / qv[t]) if qv[t] > 0 else 0.5
            w_long = min(0.72, max(0.28, 0.50 + 0.55 * (tb_share - 0.50)))
            w_short = 1.0 - w_long
            anchor_s = h[t - 1] if is_sh else mid_t
            anchor_l = l[t - 1] if is_sl else mid_t
            for off_pct, tier_wt in tiers:
                ks = int(round(math.log(max(anchor_s * (1.0 + off_pct), 1e-12)) / log_step))
                if ks > hk:
                    add_s = pool * tier_wt * w_short * 2.0
                    if ks in act_short:
                        act_short[ks][0] += add_s
                    else:
                        act_short[ks] = [add_s, float(t), off_pct, 0.0, float(t)]
                kl_b = int(round(math.log(max(anchor_l * (1.0 - off_pct), 1e-12)) / log_step))
                if kl_b < lk:
                    add_l = pool * tier_wt * w_long * 2.0
                    if kl_b in act_long:
                        act_long[kl_b][0] += add_l
                    else:
                        act_long[kl_b] = [add_l, float(t), off_pct, 0.0, float(t)]

        cur_pk = max(
            max((v[0] for v in act_short.values()), default=0.0),
            max((v[0] for v in act_long.values()), default=0.0),
            1.0,
        )
        peak_hist.append(cur_pk)

    t = n - 1
    cl_t = float(live_spot_override) if (live_spot_override and live_spot_override > 0) else float(c[t])
    hi_t, lo_t = max(float(h[t]), cl_t), min(float(l[t]), cl_t)
    sig_cur = float(sigma_t[t])
    norm_denom = max(peak_hist) if peak_hist else 1.0

    def _pick_ledger_zones(mp: Dict[int, List[float]], side_int: int) -> List[Dict[str, float]]:
        cands = []
        for k, st_w in mp.items():
            nm = st_w[0] / norm_denom
            if nm < 0.16:
                continue
            w_px = math.exp(k * log_step)
            d_pct = ((w_px - cl_t) / cl_t) if side_int == 1 else ((cl_t - w_px) / cl_t)
            if 0.0015 <= d_pct <= 0.0650:
                # Aggregate contiguous +/-1 ledger bins into a true heatmap price zone
                k_lo = k - 1 if (k - 1) in mp else k
                k_hi = k + 1 if (k + 1) in mp else k
                z_low = math.exp((k_lo - 0.5) * log_step)
                z_high = math.exp((k_hi + 0.5) * log_step)
                z_usd = sum(mp[kk][0] for kk in range(k_lo, k_hi + 1) if kk in mp)
                sal = nm / math.pow(max(d_pct * 100.0, 0.22), 0.65)
                cands.append({
                    "k_bin": float(k),
                    "wall_price": w_px,
                    "zone_low": z_low,
                    "zone_high": z_high,
                    "zone_usd": z_usd,
                    "peak_usd": st_w[0],
                    "birth_bar": st_w[1],
                    "retests": st_w[3],
                    "norm": min(1.0, nm),
                    "salience": sal,
                })
        cands.sort(key=lambda x: -x["salience"])
        # De-duplicate overlapping adjacent zones within 0.35%
        picked: List[Dict[str, float]] = []
        for z in cands:
            if any(abs(z["wall_price"] - p["wall_price"]) / cl_t < 0.0035 for p in picked):
                continue
            picked.append(z)
            if len(picked) >= 3:
                break
        return picked

    short_cands = _pick_ledger_zones(act_short, 1)
    long_cands = _pick_ledger_zones(act_long, -1)

    # When chart_payload is supplied, align zones with the EXACT heatmap profile visible on the user's canvas!
    if chart_payload is not None:
        cp_short, cp_long = _cluster_heatmap_profile_zones(chart_payload, cl_t)
        if cp_short:
            for z in cp_short:
                k_near = int(round(math.log(max(z["wall_price"], 1e-12)) / log_step))
                st_near = act_short.get(k_near) or [z["peak_usd"], float(max(0, t - 24)), 0.01, 0.0, float(t)]
                z["k_bin"] = float(k_near)
                z["birth_bar"] = st_near[1]
                z["retests"] = st_near[3]
            short_cands = cp_short
        if cp_long:
            for z in cp_long:
                k_near = int(round(math.log(max(z["wall_price"], 1e-12)) / log_step))
                st_near = act_long.get(k_near) or [z["peak_usd"], float(max(0, t - 24)), 0.01, 0.0, float(t)]
                z["k_bin"] = float(k_near)
                z["birth_bar"] = st_near[1]
                z["retests"] = st_near[3]
            long_cands = cp_long

    primary_s = short_cands[0] if short_cands else None
    primary_l = long_cands[0] if long_cands else None

    bundle = _get_bundle()
    hourly_smr = (bundle or {}).get("hourly_smr_train", {})

    dt_utc = dt.datetime.fromtimestamp(int(ts[t] + 900), tz=dt.timezone.utc)
    utc_hr_int = dt_utc.hour
    utc_h = dt_utc.hour + dt_utc.minute / 60.0
    utc_sin = math.sin(2.0 * math.pi * utc_h / 24.0)
    utc_cos = math.cos(2.0 * math.pi * utc_h / 24.0)
    is_wknd = 1.0 if dt_utc.weekday() >= 5 else 0.0
    sess_prior = float(hourly_smr.get(utc_hr_int, 1.35 if (12 <= utc_hr_int <= 15) else 1.0))
    rem_8h = utc_h % 8.0
    fund_prox = 1.0 - (min(rem_8h, 8.0 - rem_8h) / 4.0)

    win_len = min(48, n)
    c_win48 = c[n - win_len :]
    qv_win48 = qv[n - win_len :]
    mean_qv48 = float(np.mean(qv_win48)) + 1e-9

    vol_sq = float(sigma_4[t] / max(sigma_48[t], 1e-6)) if np.isfinite(sigma_4[t]) and np.isfinite(sigma_48[t]) else 1.0
    vol_ig = float(park_1b[t] / max(sigma_16[t], 1e-6))
    tc_z = float((cnt_log[t] - cnt_mean_48[t]) / max(cnt_std_48[t], 0.05)) if np.isfinite(cnt_mean_48[t]) else 0.0
    qv_z = float((qv[t] - qv_mean_48[t]) / max(qv_std_48[t], 1.0)) if np.isfinite(qv_mean_48[t]) else 0.0
    clv = ((cl_t - lo_t) - (hi_t - cl_t)) / max(hi_t - lo_t, 1e-12)
    h_grid = np.array([0.0, 0.5, 1.0, 2.0, 4.0, 12.0, 24.0], dtype=np.float64)

    def _score_zone(
        target: Dict[str, float],
        opp: Optional[Dict[str, float]],
        side_int: int,
    ) -> Dict[str, Any]:
        k_bin = int(target["k_bin"])
        w_px = float(target["wall_price"])
        z_low = float(target["zone_low"])
        z_high = float(target["zone_high"])
        # Distance to the entry edge of the heatmap zone for trigger timing, and centroid for full sweep!
        edge_px = z_low if side_int == 1 else z_high
        if (side_int == 1 and edge_px <= cl_t) or (side_int == -1 and edge_px >= cl_t):
            edge_px = w_px
        d_log = abs(math.log(max(w_px, 1e-12) / cl_t))
        d_pct = abs(w_px - cl_t) / cl_t * 100.0
        edge_dist_pct = abs(edge_px - cl_t) / cl_t * 100.0
        b_sig = d_log / sig_cur

        p1_gbm = gbm_first_passage_prob(d_log, sig_cur, 4.0)
        p4_gbm = gbm_first_passage_prob(d_log, sig_cur, 16.0)
        p12_gbm = gbm_first_passage_prob(d_log, sig_cur, 48.0)

        w_mass = float(target["zone_usd"])
        w_norm = float(target["norm"])
        f_qvol = math.log1p(w_mass / max(qv_med_48[t], 1.0))

        pull_self = w_mass / max(b_sig * b_sig, 0.04)
        pull_opp = (
            float(opp["zone_usd"]) / max((abs(math.log(max(opp["wall_price"], 1e-12) / cl_t)) / sig_cur) ** 2, 0.04)
            if opp is not None
            else 0.0
        )
        mag_asym = (pull_self - pull_opp) / max(pull_self + pull_opp, 1e-9)

        mp_same = act_short if side_int == 1 else act_long
        beyond_mass = sum(
            vb[0]
            for kb, vb in mp_same.items()
            if kb != k_bin
            and 0.0010 <= (((math.exp(kb * log_step) - w_px) / w_px) if side_int == 1 else ((w_px - math.exp(kb * log_step)) / w_px)) <= 0.0150
        )
        cascade_beyond = math.log1p(beyond_mass / max(w_mass, 1.0))

        lo_z, hi_z = (cl_t, w_px) if side_int == 1 else (w_px, cl_t)
        in_z = (c_win48 >= lo_z) & (c_win48 <= hi_z)
        path_vacuum = 1.0 - min(1.5, (float(np.sum(qv_win48[in_z])) / max(1.0, b_sig)) / (2.5 * mean_qv48))
        age_log = math.log1p(max(0.0, t - float(target["birth_bar"])))

        vel_1 = float(side_int * (cl_t - c[max(0, t - 1)]) / (cl_t * sig_cur))
        vel_4 = float(side_int * (cl_t - c[max(0, t - 4)]) / (cl_t * sig_cur))
        vel_16 = float(side_int * (cl_t - c[max(0, t - 16)]) / (cl_t * sig_cur))
        clv_dir = float(side_int * clv)

        if side_int == 1:
            ledge = sum(1.0 for j in range(max(1, t - 5), t + 1) if l[j] >= l[j - 1]) / 6.0
        else:
            ledge = sum(1.0 for j in range(max(1, t - 5), t + 1) if h[j] <= h[j - 1]) / 6.0

        retests = min(6.0, float(target["retests"]))
        tk_1_dir = float(side_int * taker_imb[t])
        cvd_4_dir = float(side_int * cvd_4b[t])
        hk_same = hawkes_short if side_int == 1 else hawkes_long
        hk_any = hawkes_short + hawkes_long
        btc_dir = float(side_int * btc_imp_last)

        x_vec = np.array([[
            b_sig, d_pct, p1_gbm, p4_gbm, p12_gbm,
            float(np.clip(vol_sq, 0.2, 4.0)), float(np.clip(vol_ig, 0.1, 6.0)), float(np.clip(tc_z, -4.0, 5.0)), float(np.clip(qv_z, -3.0, 6.0)),
            w_norm, f_qvol, mag_asym, cascade_beyond, path_vacuum, age_log,
            float(np.clip(vel_1, -6.0, 6.0)), float(np.clip(vel_4, -10.0, 10.0)), float(np.clip(vel_16, -16.0, 16.0)),
            clv_dir, ledge, retests,
            tk_1_dir, cvd_4_dir, float(oi_coil_z[t]), 0.0, 0.0,
            hk_same, hk_any, float(np.clip(btc_dir, -6.0, 6.0)),
            utc_sin, utc_cos, sess_prior, is_wknd, fund_prox, float(side_int),
        ]], dtype=np.float64)

        probs_raw: List[float] = []
        gbm_probs: Dict[str, float] = {}
        raw_logits: Dict[str, float] = {}
        res_4h = 0.0

        for h_lbl, h_bars, _ in HORIZON_SPECS:
            pg = float(np.clip(gbm_first_passage_prob(d_log, sig_cur, float(h_bars)), 1e-5, 1.0 - 1e-5))
            gbm_probs[h_lbl] = round(pg, 4)
            init_l = float(special.logit(pg))
            if bundle is not None and f"hazard_{h_lbl}" in bundle["hazard_models"]:
                hm = bundle["hazard_models"][f"hazard_{h_lbl}"]
                with LGB_PREDICT_LOCK:
                    resid = float(hm["booster"].predict(x_vec, raw_score=True)[0])
                    rl = init_l + resid
                    pr = float(hm["platt"].predict_proba(np.array([[rl]]))[0, 1])
                if h_lbl == "4h":
                    res_4h = resid
            else:
                rl = init_l + math.log(max(sess_prior, 0.3))
                pr = float(special.expit(rl))
                if h_lbl == "4h":
                    res_4h = math.log(max(sess_prior, 0.3))
            raw_logits[h_lbl] = rl
            probs_raw.append(float(np.clip(pr, 0.001, 0.999)))

        F_mono = np.maximum.accumulate(np.array([0.0] + probs_raw, dtype=np.float64))
        cal_probs = {HORIZON_SPECS[i][0]: round(float(F_mono[i + 1]), 4) for i in range(len(HORIZON_SPECS))}

        eta_25 = _invert_survival_quantile(h_grid, F_mono, 0.25)
        eta_50 = _invert_survival_quantile(h_grid, F_mono, 0.50)
        eta_75 = _invert_survival_quantile(h_grid, F_mono, 0.75)
        eta_cond24 = _invert_survival_quantile(h_grid, F_mono, 0.50 * max(float(F_mono[-1]), 0.02))

        haz_mult = round(float(cal_probs["4h"] / max(gbm_probs["4h"], 0.01)), 2) if gbm_probs["4h"] >= 0.02 else round(math.exp(np.clip(res_4h, -1.2, 1.5)), 2)
        if cal_probs["30m"] >= 0.36 or cal_probs["1h"] >= 0.52:
            regime = "IMMINENT_SWEEP"
        elif cal_probs["1h"] >= 0.26 or (cal_probs["2h"] >= 0.42 and haz_mult >= 1.15):
            regime = "RED_ALERT_IGNITED"
        elif cal_probs["4h"] >= 0.30 or (cal_probs["4h"] >= 0.20 and haz_mult >= 1.25):
            regime = "ELEVATED_HAZARD"
        elif cal_probs["4h"] < 0.12 or (haz_mult <= 0.78 and cal_probs["4h"] < 0.22):
            regime = "DORMANT_CUSHIONED"
        else:
            regime = "NEUTRAL_DIFFUSIVE"

        drivers: List[str] = []
        if sess_prior >= 1.45:
            drivers.append(f"Macro/NY Liquidity Window ({sess_prior:.2f}x clock)")
        elif sess_prior <= 0.80:
            drivers.append(f"Off-Peak Volatility Hangover ({sess_prior:.2f}x clock)")
        if mag_asym >= 0.25:
            drivers.append(f"Dominant Net Magnetic Pull (+{mag_asym:.2f})")
        elif mag_asym <= -0.25:
            drivers.append(f"Opposing Wall Tug-of-War ({mag_asym:.2f})")
        if path_vacuum >= 0.55:
            drivers.append(f"Low-Volume Air-Pocket Path ({path_vacuum:.2f})")
        if vol_ig >= 1.35:
            drivers.append(f"Micro-TF Volatility Ignition ({vol_ig:.2f}x)")
        if vel_4 >= 0.8:
            drivers.append(f"Closing Approach Momentum (+{vel_4:.1f}σ/1h)")
        if btc_dir >= 1.2 and sym not in ("BTC", "BTCUSDT"):
            drivers.append(f"BTC Same-Side Leader Impulse (+{btc_dir:.1f}σ)")
        if retests >= 1.0:
            drivers.append(f"Eroded Shelf ({int(retests)} prior near-miss probes)")

        eta_p50_sec = max(30, int(round(eta_50 * 3600.0)))
        danger_p25_sec = max(15, int(round(eta_25 * 3600.0)))
        urgency_score = round(
            min(100.0, cal_probs["30m"] * 95.0 + cal_probs["1h"] * 65.0 + cal_probs["4h"] * 35.0),
            1,
        )

        return {
            "side": "short" if side_int == 1 else "long",
            "wall_price": round(w_px, 8),
            "zone_low": round(min(z_low, z_high), 8),
            "zone_high": round(max(z_low, z_high), 8),
            "zone_usd": round(w_mass, 2),
            "wall_usd": round(float(target.get("peak_usd", w_mass)), 2),
            "dist_pct": round(d_pct, 3),
            "edge_dist_pct": round(edge_dist_pct, 3),
            "barrier_sigma": round(b_sig, 2),
            "wall_norm": round(w_norm, 3),
            "salience": round(float(target["salience"]), 3),
            "sweep_prob": cal_probs,
            "gbm_physics_prob": gbm_probs,
            "hazard_multiplier_vs_physics": haz_mult,
            "hazard_regime": regime,
            "urgency_score": urgency_score,
            "eta_countdown_sec": eta_p50_sec,
            "danger_window_sec": danger_p25_sec,
            "target_hit_ts_ms": now_ms + eta_p50_sec * 1000,
            "danger_open_ts_ms": now_ms + danger_p25_sec * 1000,
            "eta_hours": {
                "p25": eta_25,
                "median_p50": eta_50,
                "p75": eta_75,
                "conditional_24h_median": eta_cond24,
            },
            "expected_post_sweep_base": {
                "reversal_prior_pct": 63.7,
                "cascade_prior_pct": 36.3,
                "note": "Resolve reversal vs cascade via 1m Footprint absorption at wick contact",
            },
            "top_drivers": drivers[:4],
            "_x": x_vec[0],
            "_logits": raw_logits,
        }

    scored_short = [_score_zone(w, primary_l, 1) for w in short_cands]
    scored_long = [_score_zone(w, primary_s, -1) for w in long_cands]

    dual_race: Optional[Dict[str, Any]] = None
    if scored_short and scored_long:
        top_s = scored_short[0]
        top_l = scored_long[0]
        d_up = abs(top_s["wall_price"] - cl_t)
        d_dn = abs(cl_t - top_l["wall_price"])
        p_mart = float(np.clip(d_dn / max(d_up + d_dn, 1e-12), 0.01, 0.99))
        if bundle is not None and "dual_clf" in bundle:
            xs, xl = top_s["_x"], top_l["_x"]
            df_vec = np.array([[
                float(special.logit(p_mart)),
                top_s["_logits"]["1h"] - top_l["_logits"]["1h"],
                top_s["_logits"]["4h"] - top_l["_logits"]["4h"],
                float(xs[11] - xl[11]),
                float(xs[13] - xl[13]),
                float(xs[16] - xl[16]),
                float(xs[22] - xl[22]),
                float(xs[28] - xl[28]),
                float(xs[24] - xl[24]),
                float(xs[20] - xl[20]),
            ]], dtype=np.float64)
            with LGB_PREDICT_LOCK:
                p_short_first = float(bundle["dual_clf"].predict_proba(df_vec)[0, 1])
        else:
            p_short_first = p_mart
        top_s["first_sweep_win_prob"] = round(p_short_first, 4)
        top_l["first_sweep_win_prob"] = round(1.0 - p_short_first, 4)
        dual_race = {
            "short_wall_price": top_s["wall_price"],
            "long_wall_price": top_l["wall_price"],
            "martingale_short_first_prob": round(p_mart, 4),
            "forensic_short_first_prob": round(p_short_first, 4),
            "forensic_long_first_prob": round(1.0 - p_short_first, 4),
            "favored_first_sweep": "SHORT_WALL_ABOVE" if p_short_first >= 0.5 else "LONG_WALL_BELOW",
        }

    for lst in (scored_short, scored_long):
        for item in lst:
            item.pop("_x", None)
            item.pop("_logits", None)

    # Identify single highest-urgency imminent zone on this symbol
    all_zones = scored_short + scored_long
    hottest = min(all_zones, key=lambda z: z["eta_countdown_sec"]) if all_zones else None

    return {
        "ok": True,
        "symbol": sym,
        "computed_at_ms": now_ms,
        "as_of_ts": int(ts[t]),
        "as_of_utc": dt_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "spot_price": round(cl_t, 8),
        "bar_sigma_15m_pct": round(sig_cur * 100.0, 4),
        "utc_session_clock_multiplier": round(sess_prior, 3),
        "hottest_zone": hottest,
        "short_walls_above": scored_short,
        "long_walls_below": scored_long,
        "dual_wall_first_passage_race": dual_race,
    }


def fetch_live_sweep_timing(
    sym: str = "BTC",
    chart_payload: Optional[Dict[str, Any]] = None,
    btc_candles_shared: Optional[List[Dict[str, float]]] = None,
) -> Dict[str, Any]:
    from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol

    need_btc = btc_candles_shared is None and (not is_fx_symbol(sym)) and sym not in ("BTC", "BTCUSDT")

    def _safe_stats() -> Optional[float]:
        try:
            st = fetch_binance_live_stats(sym)
            lp = float(st.get("lastPrice") or st.get("markPrice") or 0.0)
            return lp if lp > 0 else None
        except Exception:
            return None

    def _safe_btc() -> Optional[List[Dict[str, float]]]:
        try:
            bc, _, _ = load_hybrid_klines_and_oi("BTCUSDT", "15m", "1d", include_live_stats=False)
            return bc
        except Exception:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=3 if need_btc else 2) as pool:
        fut_kl = pool.submit(load_hybrid_klines_and_oi, sym, "15m", "3d", False)
        fut_px = pool.submit(_safe_stats)
        fut_btc = pool.submit(_safe_btc) if need_btc else None
        candles, oi_map, src_meta = fut_kl.result()
        live_px = fut_px.result()
        btc_candles = fut_btc.result() if fut_btc is not None else (None if is_fx_symbol(sym) else btc_candles_shared)

    out = compute_causal_sweep_timing(
        sym=sym,
        candles=candles,
        oi_series=oi_map,
        btc_candles=btc_candles,
        chart_payload=chart_payload,
        live_spot_override=live_px,
        now_ms=int(time.time() * 1000),
    )
    out["source_meta"] = src_meta
    return out


def fetch_multi_asset_sweep_radar(
    syms: Optional[List[str]] = None,
    model_id: int = 1,
    mode: str = "coin",
) -> Dict[str, Any]:
    """
    Scan multiple perpetual assets in parallel and rank them by imminent heatmap-zone sweep urgency
    so the trader never has to manually watch multiple charts waiting for a sweep.
    """
    from liquidation_terminal.server.feed_health import summarize_feed_health

    sources: Dict[str, Optional[str]] = {}
    target_syms = [s.upper().strip() for s in (syms or list(DEFAULT_RADAR_SYMS)) if s.strip()][:20]
    btc_candles = None
    try:
        btc_candles, _, _ = load_hybrid_klines_and_oi("BTCUSDT", "15m", "1d", include_live_stats=False)
    except Exception:
        btc_candles = None

    def _scan_one(s_code: str) -> Tuple[str, Optional[str], Optional[Dict[str, Any]]]:
        try:
            res = fetch_live_sweep_timing(sym=s_code, chart_payload=None, btc_candles_shared=btc_candles)
            if not res.get("ok") or not float(res.get("spot_price") or 0) > 0:
                raise ValueError("No valid sweep input data")
            hz = res.get("hottest_zone")
            if not hz:
                return s_code, None, None
            return s_code, None, {
                "sym": s_code,
                "spot_price": res["spot_price"],
                "computed_at_ms": res["computed_at_ms"],
                "utc_session_clock_multiplier": res["utc_session_clock_multiplier"],
                "hottest_zone": hz,
                "short_top": res["short_walls_above"][0] if res["short_walls_above"] else None,
                "long_top": res["long_walls_below"][0] if res["long_walls_below"] else None,
                "dual_race": res["dual_wall_first_passage_race"],
            }
        except Exception as exc:
            return s_code, str(exc), None

    items: List[Dict[str, Any]] = []
    from liquidation_terminal.server.client_bridge_cache import has_recent_bridge_activity
    from liquidation_terminal.server.inhouse_liq_engine import _YAHOO_ONLY_ETFS, is_outbound_exchange_reachable
    bridge_mode = (not is_outbound_exchange_reachable()) and has_recent_bridge_activity()
    unlisted_bridge_syms: Dict[str, str] = {}
    # Bound concurrent radar fetches for speed without triggering Binance FAPI 429 cooldowns
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(12, max(1, len(target_syms)))) as pool:
        for s_code, err, res_item in pool.map(_scan_one, target_syms):
            if err is not None and bridge_mode and s_code in _YAHOO_ONLY_ETFS:
                unlisted_bridge_syms[s_code] = err
                continue
            sources[s_code] = err
            if res_item is not None:
                items.append(res_item)
    if not sources and unlisted_bridge_syms:
        sources.update(unlisted_bridge_syms)

    items.sort(key=lambda r: (r["hottest_zone"]["eta_countdown_sec"], -r["hottest_zone"]["urgency_score"]))
    return {
        "ok": True,
        **summarize_feed_health(sources),
        "generated_at_ms": int(time.time() * 1000),
        "count": len(items),
        "items": items,
    }
