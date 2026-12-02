#!/usr/bin/env python3
"""
=========================================================================================
FORENSIC LIQUIDATION SWEEP TIMING & SURVIVAL-HAZARD INTELLIGENCE SUITE
=========================================================================================
Answers with strict out-of-sample empirical proof (Zero Lookahead):
  "Since liquidation maps tell us WHERE liquidations rest, CAN we predict WHEN a
   liquidation wall will be swept, WHICH side sweeps first, and WHETHER it cascades
   or reverses?"

Dataset (100% Real Official Binance USDT-M Perpetual S3 Archives `data.binance.vision`):
  - Universe : BTCUSDT, ETHUSDT, SOLUSDT, XRPUSDT, DOGEUSDT, SUIUSDT (6 liquid perps)
  - Span     : 2026-06-01 00:00 UTC -> 2026-11-29 23:45 UTC (182 full days = 6 months)
  - Granul.  : 17,472 synchronized 15m bars/asset = 104,832 15m bars total
  - Channels :
      1. 15m UM Perp OHLCV + Exact Taker Buy Quote Vol + Trade Count
      2. 15m UM Perp Premium Index (Perp-Index Basis / Funding Pressure)
      3. 15m Resampled 5m UM Perp Metrics:
           - sum_open_interest (Coin & USD)
           - sum_toptrader_long_short_ratio (Whale Position L/S)
           - count_long_short_ratio (Retail Account L/S)
           - sum_taker_long_short_vol_ratio
  - Chronological Walk-Forward Split (Strict Zero Leakage):
      * TRAIN : 2026-06-01 -> 2026-09-30 (122 days)
      * VAL   : 2026-10-01 -> 2026-10-31 (31 days — hyperparameter & isotonic calibration)
      * OOS   : 2026-11-01 -> 2026-11-29 (29 days — untouched holdout evaluation)
=========================================================================================
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import io
import json
import math
import os
import pickle
import sys
import time
import urllib.request
import zipfile
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import lightgbm as lgb
import numpy as np
import pandas as pd
from scipy import special, stats
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, log_loss, precision_recall_curve, roc_auc_score, auc

SCRIPT_DIR = Path(__file__).resolve().parent
PKG_ROOT = SCRIPT_DIR.parent
REPO_ROOT = PKG_ROOT.parent
CACHE_DIR = REPO_ROOT / ".cache"
REPORT_DIR = PKG_ROOT / "reports"
MODEL_DIR = PKG_ROOT / "models"

SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "SUIUSDT")
START_DATE = dt.date(2026, 6, 1)
END_DATE = dt.date(2026, 11, 29)  # 182 full days
BAR_SEC = 900
N_DAYS = (END_DATE - START_DATE).days + 1
N_BARS = N_DAYS * 96  # 17,472 15m bars per asset
START_TS = int(dt.datetime(2026, 6, 1, 0, 0, tzinfo=dt.timezone.utc).timestamp())

# Strict Walk-Forward Epoch Boundaries
TS_VAL_START = int(dt.datetime(2026, 10, 1, 0, 0, tzinfo=dt.timezone.utc).timestamp())
TS_OOS_START = int(dt.datetime(2026, 11, 1, 0, 0, tzinfo=dt.timezone.utc).timestamp())
# Leave final 24h (96 bars) right-censoring buffer at dataset end so every evaluated bar has full 24h ground truth
TS_EVAL_MAX = START_TS + (N_BARS - 97) * BAR_SEC

FEATURE_NAMES: List[str] = [
    # 1. Analytical Diffusion / Distance Physics
    "b_sigma",              # Normalized barrier distance d / sigma_t (in 15m bar-vol units)
    "dist_pct",             # Raw % distance |p_wall - S_t| / S_t * 100
    "p_gbm_1h",             # Analytical Brownian First-Passage P(T <= 1h)
    "p_gbm_4h",             # Analytical Brownian First-Passage P(T <= 4h)
    "p_gbm_12h",            # Analytical Brownian First-Passage P(T <= 12h)
    # 2. Volatility Compression & Ignition
    "vol_squeeze_4_48",     # Parkinson vol(4b) / vol(48b): <0.7 coil vs >1.3 breakout
    "vol_ignition_1_8",     # True-range(1b) / ATR(8b): immediate range expansion
    "trade_count_z",        # Log trade-count z-score vs trailing 48b (tick arrival rate!)
    "qvol_z",               # Dollar volume z-score vs trailing 48b
    # 3. Gravitational Fuel, Asymmetry & Air-Pocket Vacuum
    "wall_norm",            # Wall USD / rolling 7d peak wall USD [0..1]
    "fuel_to_qvol",         # log1p(Wall USD / trailing median 15m qvol)
    "mag_pull_asym",        # (M_target/b^2 - M_opp/b_opp^2) / (M_target/b^2 + M_opp/b_opp^2)
    "cascade_fuel_beyond",  # Additional active liq mass 0.15%..1.5% behind target wall / M_target
    "path_vacuum_ratio",    # 1 - (traded volume density between S_t and p_wall / trailing mean density)
    "wall_age_log",         # log1p(age of wall in bars)
    # 4. Kinematic Approach & Liquidity Shelf Erosion
    "approach_vel_1b",      # Signed distance closed toward wall over last 1 bar (in sigma_t units)
    "approach_vel_4b",      # Signed distance closed toward wall over last 4 bars (1h, in sigma_t units)
    "approach_vel_16b",     # Signed distance closed toward wall over last 16 bars (4h, in sigma_t units)
    "bar_close_loc_dir",    # Close location in bar [-1..+1] signed toward target wall
    "ledge_compression",    # Fraction of last 6 bars making higher-lows (short wall) or lower-highs (long wall)
    "retest_erosion_cnt",   # Prior probes within 0.45 * current_dist without sweeping (shelf weakening)
    # 5. Microstructure Order-Flow & Positioning Fragility (5m Perp Metrics + Basis)
    "taker_imb_1b_dir",     # Signed taker buy/sell imbalance (last 1b) pushing toward wall
    "taker_cvd_4b_dir",     # Signed 4-bar (1h) normalized CVD thrust pushing toward wall
    "oi_coiling_z",         # 4h dOI z-score (fresh leverage entering!)
    "retail_vs_whale_trap", # Signed (Retail L/S z - Whale TopTrader L/S z) trapped on target wall's side
    "basis_fragility_dir",  # Signed Perp Premium Index punishing trapped side
    # 6. Self-Exciting Hawkes & Cross-Asset BTC Contagion
    "self_hawkes_same",     # Exponentially decayed recent sweeps on SAME side (tau=4b=1h)
    "self_hawkes_any",      # Exponentially decayed recent sweeps on ANY side (tau=8b=2h)
    "btc_leader_impulse",   # Signed BTC 2-bar return / BTC_sigma + BTC same-side wall sweep contagion!
    # 7. Exogenous Liquidity & Funding Settlement Clock
    "utc_sin",              # sin(2*pi * utc_hour / 24)
    "utc_cos",              # cos(2*pi * utc_hour / 24)
    "session_hazard_prior", # Historical train-set UTC-hour session multiplier (Asia/London/NY vs Dead zone)
    "is_weekend",           # Saturday/Sunday liquidity thinness flag
    "funding_clock_prox",   # Proximity to 00:00 / 08:00 / 16:00 UTC 8h funding settlement [0..1]
    "side_is_short",        # +1 if Short Liq Wall above spot, -1 if Long Liq Wall below spot
]


def _download_zip_lines(url: str, timeout: float = 12.0) -> List[str]:
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                zf = zipfile.ZipFile(io.BytesIO(r.read()))
                return zf.read(zf.namelist()[0]).decode("utf-8").splitlines()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []
            if attempt == 2:
                return []
            time.sleep(0.3 * (attempt + 1))
        except Exception:
            if attempt == 2:
                return []
            time.sleep(0.3 * (attempt + 1))
    return []


def load_or_build_6m_dataset() -> Dict[str, Dict[str, np.ndarray]]:
    """Download & align 6 months (Jun-Nov 2026) of 15m klines + premiumIndex + 5m OI/L-S metrics."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path = CACHE_DIR / "sweep_forensics_6m_v1.npz"
    if cache_path.exists():
        print(f"[Data] Loading cached 6-month multi-asset dataset -> {cache_path}")
        raw = np.load(cache_path)
        out: Dict[str, Dict[str, np.ndarray]] = {}
        for sym in SYMBOLS:
            out[sym] = {k.split("__", 1)[1]: raw[k] for k in raw.files if k.startswith(f"{sym}__")}
        return out

    t0 = time.time()
    print(f"[Data] Fetching 6-Month (2026-06-01..2026-11-29) Binance UM Perp archives for {len(SYMBOLS)} assets...")
    months = ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10"]
    nov_days = [f"2026-11-{d:02d}" for d in range(1, 30)]
    all_days: List[str] = []
    cur_d = START_DATE
    while cur_d <= END_DATE:
        all_days.append(cur_d.strftime("%Y-%m-%d"))
        cur_d += dt.timedelta(days=1)

    tasks: List[Tuple[str, str, str]] = []
    for sym in SYMBOLS:
        for m in months:
            tasks.append((sym, "kline", f"https://data.binance.vision/data/futures/um/monthly/klines/{sym}/15m/{sym}-15m-{m}.zip"))
            tasks.append((sym, "prem", f"https://data.binance.vision/data/futures/um/monthly/premiumIndexKlines/{sym}/15m/{sym}-15m-{m}.zip"))
        for d in nov_days:
            tasks.append((sym, "kline", f"https://data.binance.vision/data/futures/um/daily/klines/{sym}/15m/{sym}-15m-{d}.zip"))
            tasks.append((sym, "prem", f"https://data.binance.vision/data/futures/um/daily/premiumIndexKlines/{sym}/15m/{sym}-15m-{d}.zip"))
        for d in all_days:
            tasks.append((sym, "metrics", f"https://data.binance.vision/data/futures/um/daily/metrics/{sym}/{sym}-metrics-{d}.zip"))

    results_by_sym_kind: Dict[Tuple[str, str], List[List[str]]] = {(s, k): [] for s in SYMBOLS for k in ("kline", "prem", "metrics")}
    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
        futs = {pool.submit(_download_zip_lines, url): (sym, kind) for sym, kind, url in tasks}
        for fut in concurrent.futures.as_completed(futs):
            sym, kind = futs[fut]
            lines = fut.result()
            if lines:
                results_by_sym_kind[(sym, kind)].append(lines)

    print(f"[Data] Downloaded {len(tasks)} archive shards in {time.time() - t0:.1f}s. Aligning 15m tensors...")
    grid_ts = np.arange(START_TS, START_TS + N_BARS * BAR_SEC, BAR_SEC, dtype=np.int64)
    out_data: Dict[str, Dict[str, np.ndarray]] = {}
    save_dict: Dict[str, np.ndarray] = {}

    for sym in SYMBOLS:
        o_arr = np.full(N_BARS, np.nan, dtype=np.float64)
        h_arr = np.full(N_BARS, np.nan, dtype=np.float64)
        l_arr = np.full(N_BARS, np.nan, dtype=np.float64)
        c_arr = np.full(N_BARS, np.nan, dtype=np.float64)
        vb_arr = np.zeros(N_BARS, dtype=np.float64)
        qv_arr = np.zeros(N_BARS, dtype=np.float64)
        cnt_arr = np.zeros(N_BARS, dtype=np.float64)
        tbq_arr = np.zeros(N_BARS, dtype=np.float64)
        prem_arr = np.zeros(N_BARS, dtype=np.float64)
        oi_arr = np.full(N_BARS, np.nan, dtype=np.float64)
        whale_ls = np.full(N_BARS, np.nan, dtype=np.float64)
        retail_ls = np.full(N_BARS, np.nan, dtype=np.float64)

        for lines in results_by_sym_kind[(sym, "kline")]:
            for ln in lines:
                if not ln or ln[0].isalpha():
                    continue
                parts = ln.split(",")
                if len(parts) < 11:
                    continue
                ts_s = int(parts[0]) // 1000
                idx = (ts_s - START_TS) // BAR_SEC
                if 0 <= idx < N_BARS:
                    o_arr[idx] = float(parts[1])
                    h_arr[idx] = float(parts[2])
                    l_arr[idx] = float(parts[3])
                    c_arr[idx] = float(parts[4])
                    vb_arr[idx] = float(parts[5])
                    qv_arr[idx] = float(parts[7])
                    cnt_arr[idx] = float(parts[8])
                    tbq_arr[idx] = float(parts[10])

        for lines in results_by_sym_kind[(sym, "prem")]:
            for ln in lines:
                if not ln or ln[0].isalpha():
                    continue
                parts = ln.split(",")
                if len(parts) < 5:
                    continue
                ts_s = int(parts[0]) // 1000
                idx = (ts_s - START_TS) // BAR_SEC
                if 0 <= idx < N_BARS:
                    prem_arr[idx] = float(parts[4])  # close of 15m premium index

        for lines in results_by_sym_kind[(sym, "metrics")]:
            for ln in lines:
                if not ln or ln[0].isalpha():
                    continue
                parts = ln.split(",")
                if len(parts) < 7:
                    continue
                # Format: "YYYY-MM-DD HH:MM:SS,SYM,sum_oi,sum_oi_val,cnt_top_ls,sum_top_ls,cnt_ls,..."
                dt_str = parts[0].strip()
                try:
                    # Fast manual parse YYYY-MM-DD HH:MM:SS UTC
                    yr = int(dt_str[0:4]); mo = int(dt_str[5:7]); dy = int(dt_str[8:10])
                    hh = int(dt_str[11:13]); mm = int(dt_str[14:16]); ss = int(dt_str[17:19])
                    ts_m = int(dt.datetime(yr, mo, dy, hh, mm, ss, tzinfo=dt.timezone.utc).timestamp())
                except Exception:
                    continue
                # Causal alignment: metric timestamp <= bar close_ts (ts + 900) maps into that 15m bar's latest known state!
                # Specifically, a metric at 00:15:00 is known at close of 00:00..00:15 bar (idx for 00:00 has close_ts 00:15).
                idx = (ts_m - 1 - START_TS) // BAR_SEC
                if 0 <= idx < N_BARS:
                    if parts[2]:
                        oi_arr[idx] = float(parts[2])
                    if parts[5]:
                        whale_ls[idx] = float(parts[5])
                    if parts[6]:
                        retail_ls[idx] = float(parts[6])

        # Strictly causal forward-fill only (NEVER bfill!)
        for arr in (c_arr, o_arr, h_arr, l_arr, oi_arr, whale_ls, retail_ls):
            s_pd = pd.Series(arr).ffill()
            arr[:] = s_pd.to_numpy(dtype=np.float64)

        valid_bars = int(np.sum(np.isfinite(c_arr)))
        oi_cov = int(np.sum(np.isfinite(oi_arr)))
        print(f"  [{sym}] valid_15m_bars={valid_bars}/{N_BARS} ({valid_bars/N_BARS*100:.2f}%), oi_metrics_cov={oi_cov}/{N_BARS} ({oi_cov/N_BARS*100:.1f}%)")

        sym_dict = {
            "ts": grid_ts,
            "o": o_arr,
            "h": h_arr,
            "l": l_arr,
            "c": c_arr,
            "vb": vb_arr,
            "qv": qv_arr,
            "cnt": cnt_arr,
            "tbq": tbq_arr,
            "prem": prem_arr,
            "oi": oi_arr,
            "whale_ls": whale_ls,
            "retail_ls": retail_ls,
        }
        out_data[sym] = sym_dict
        for k, v in sym_dict.items():
            save_dict[f"{sym}__{k}"] = v

    np.savez_compressed(cache_path, **save_dict)
    print(f"[Data] Saved compressed 6-month cache -> {cache_path} ({cache_path.stat().st_size / 1e6:.1f} MB)")
    return out_data


def gbm_first_passage_prob(dist_log: np.ndarray | float, sigma_bar: np.ndarray | float, h_bars: float) -> np.ndarray | float:
    """
    Exact Driftless Brownian Motion First-Passage Probability P(tau_hit <= H):
      P(max_{0 <= u <= H} W_u >= b) = erfc( b / sqrt(2 * H) ), where b = |ln(p_wall / S_t)| / sigma_bar.
    """
    denom = np.maximum(sigma_bar, 1e-6) * math.sqrt(2.0 * max(h_bars, 1e-6))
    return special.erfc(np.maximum(dist_log, 0.0) / denom)


def build_causal_wall_states_for_symbol(
    sym: str,
    d: Dict[str, np.ndarray],
    btc_impulse_arr: np.ndarray,
    upto_bar: Optional[int] = None,
    compute_labels: bool = True,
) -> Dict[str, np.ndarray]:
    """
    Evolve a 100% strictly causal liquidation pool map bar-by-bar on 15m data (matching Model-1 leverage
    tiers & tb_share directional birth tilt from `inhouse_liq_engine.py`) and extract causal pre-sweep
    feature vectors at every closed bar `t`.
    """
    n_tot = len(d["ts"]) if upto_bar is None else min(len(d["ts"]), upto_bar)
    ts = d["ts"][:n_tot]
    o = d["o"][:n_tot]
    h = d["h"][:n_tot]
    l = d["l"][:n_tot]
    c = d["c"][:n_tot]
    qv = d["qv"][:n_tot]
    cnt = d["cnt"][:n_tot]
    tbq = d["tbq"][:n_tot]
    prem = d["prem"][:n_tot]
    oi = d["oi"][:n_tot]
    whale_ls = d["whale_ls"][:n_tot]
    retail_ls = d["retail_ls"][:n_tot]

    # Causal rolling volatility & volume statistics
    log_hl = np.log(np.maximum(h / np.maximum(l, 1e-12), 1.0))
    park_1b = log_hl / math.sqrt(4.0 * math.log(2.0))
    log_ret = np.zeros(n_tot, dtype=np.float64)
    log_ret[1:] = np.log(np.maximum(c[1:], 1e-12) / np.maximum(c[:-1], 1e-12))

    s_park = pd.Series(park_1b)
    sigma_4 = s_park.rolling(4, min_periods=2).mean().to_numpy(dtype=np.float64)
    sigma_16 = s_park.rolling(16, min_periods=4).mean().to_numpy(dtype=np.float64)
    sigma_48 = s_park.rolling(48, min_periods=12).mean().to_numpy(dtype=np.float64)
    # Blended causal bar sigma (Parkinson + realized std)
    rstd_32 = pd.Series(log_ret).rolling(32, min_periods=8).std().to_numpy(dtype=np.float64)
    sigma_t = np.maximum(0.5 * np.nan_to_num(sigma_16, nan=0.0025) + 0.5 * np.nan_to_num(rstd_32, nan=0.0025), 0.0004)

    qv_med_48 = pd.Series(qv).rolling(48, min_periods=8).median().to_numpy(dtype=np.float64)
    qv_mean_48 = pd.Series(qv).rolling(48, min_periods=8).mean().to_numpy(dtype=np.float64)
    qv_std_48 = pd.Series(qv).rolling(48, min_periods=8).std().to_numpy(dtype=np.float64)
    cnt_log = np.log1p(np.maximum(cnt, 0.0))
    cnt_mean_48 = pd.Series(cnt_log).rolling(48, min_periods=8).mean().to_numpy(dtype=np.float64)
    cnt_std_48 = pd.Series(cnt_log).rolling(48, min_periods=8).std().to_numpy(dtype=np.float64)

    # Signed taker imbalance [-1..+1]
    taker_imb = np.where(qv > 0, 2.0 * (tbq / np.maximum(qv, 1e-9)) - 1.0, 0.0)
    cvd_4b = pd.Series(taker_imb * qv).rolling(4, min_periods=1).sum().to_numpy(dtype=np.float64) / np.maximum(
        pd.Series(qv).rolling(4, min_periods=1).sum().to_numpy(dtype=np.float64), 1e-9
    )

    # Causal OI change & positioning z-scores
    doi_1b = np.zeros(n_tot, dtype=np.float64)
    valid_oi = np.isfinite(oi) & (oi > 0)
    for i in range(1, n_tot):
        if valid_oi[i] and valid_oi[i - 1]:
            doi_1b[i] = oi[i] - oi[i - 1]
    doi_16 = pd.Series(doi_1b).rolling(16, min_periods=4).sum().to_numpy(dtype=np.float64)
    doi_16_std = pd.Series(doi_16).rolling(96, min_periods=16).std().to_numpy(dtype=np.float64)
    oi_coil_z = np.clip(doi_16 / np.maximum(doi_16_std, 1e-9), -5.0, 5.0)
    oi_coil_z = np.nan_to_num(oi_coil_z, nan=0.0)

    w_log = np.log(np.maximum(np.nan_to_num(whale_ls, nan=1.0), 0.05))
    r_log = np.log(np.maximum(np.nan_to_num(retail_ls, nan=1.0), 0.05))
    w_z = (w_log - pd.Series(w_log).rolling(192, min_periods=24).mean().to_numpy()) / np.maximum(
        pd.Series(w_log).rolling(192, min_periods=24).std().to_numpy(), 1e-4
    )
    r_z = (r_log - pd.Series(r_log).rolling(192, min_periods=24).mean().to_numpy()) / np.maximum(
        pd.Series(r_log).rolling(192, min_periods=24).std().to_numpy(), 1e-4
    )
    retail_minus_whale = np.clip(np.nan_to_num(r_z - w_z, nan=0.0), -5.0, 5.0)

    # Causal Liquidation Pool Ledger on 25-bps logarithmic grid
    # Matches Model-1 tiers: 100x (~1.0%), 50x (~2.0%), 25x (~4.0%), 12.5x (~7.5%)
    log_step = math.log(1.0 + 0.0025)  # 25 bps per bin
    tiers = ((0.0095, 0.30), (0.0195, 0.36), (0.0385, 0.24), (0.0720, 0.10))

    # Dict[bin_idx -> [usd_mass, birth_bar, min_dist_seen, retest_cnt, last_retest_bar]]
    act_short: Dict[int, List[float]] = {}
    act_long: Dict[int, List[float]] = {}
    peak_hist: deque[float] = deque(maxlen=672)  # 7-day rolling normalization
    pos_doi_hist: deque[float] = deque(maxlen=672)

    hawkes_short = 0.0
    hawkes_long = 0.0
    decay_h4 = math.exp(-1.0 / 4.0)

    # Output buffers (sampled every closed bar t >= 192 where active wall exists)
    rows_X: List[List[float]] = []
    rows_meta: List[Tuple[int, int, float, float, int]] = []  # (bar_idx, ts, spot, wall_px, side_int)
    # Dual-wall race records when BOTH short & long walls exist within [0.35%, 4.5%]
    dual_records: List[Dict[str, Any]] = []

    # Pre-expose full h/l/c for forward ground-truth lookup ONLY when compute_labels=True
    full_h = d["h"]
    full_l = d["l"]
    full_c = d["c"]
    n_full = len(full_c)

    for t in range(n_tot):
        if not np.isfinite(c[t]) or c[t] <= 0:
            continue
        hi_t = h[t]
        lo_t = l[t]
        cl_t = c[t]
        op_t = o[t]
        mid_t = 0.25 * (op_t + hi_t + lo_t + cl_t)
        hk = int(math.floor(math.log(max(hi_t, 1e-12)) / log_step))
        lk = int(math.floor(math.log(max(lo_t, 1e-12)) / log_step))
        denom = max(peak_hist) if peak_hist else max(qv[t], 1.0)

        # 1. Decay Hawkes memory & sweep any walls breached on bar t!
        hawkes_short *= decay_h4
        hawkes_long *= decay_h4

        swept_s_mass = 0.0
        for k in [k for k in act_short if k <= hk]:
            st_w = act_short.pop(k)
            swept_s_mass += st_w[0]
        if swept_s_mass > 0:
            hawkes_short += min(3.0, swept_s_mass / max(denom, 1.0))

        swept_l_mass = 0.0
        for k in [k for k in act_long if k >= lk]:
            st_w = act_long.pop(k)
            swept_l_mass += st_w[0]
        if swept_l_mass > 0:
            hawkes_long += min(3.0, swept_l_mass / max(denom, 1.0))

        # 2. Gentle natural OI decay (positions closed voluntarily: 99.4% per 15m -> ~56% half-life per 30h)
        for mp, cur_ext in ((act_short, hi_t), (act_long, lo_t)):
            dead = []
            for k, v in mp.items():
                v[0] *= 0.994
                if v[0] < denom * 0.03:
                    dead.append(k)
                else:
                    w_px = math.exp(k * log_step)
                    d_rel = abs(w_px - cur_ext) / cl_t
                    # Track near-miss probe erosion (approached within 0.45% without sweeping, spaced >=3 bars apart)
                    if d_rel <= 0.0045 and (t - v[4]) >= 3:
                        v[3] += 1.0
                        v[4] = float(t)
            for k in dead:
                del mp[k]

        # 3. Causal Pool Births from positive dOI + 3-bar swing pivots + directional tb_share tilt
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
            # Mass-conserving directional birth tilt matching Part 1 fix!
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
        norm_denom = max(peak_hist)

        # Warmup 192 bars (48h) so rolling stats & liquidation pools are fully seasoned
        if t < 192:
            continue
        if compute_labels and ts[t] > TS_EVAL_MAX:
            continue

        # Identify primary target Short wall above spot & Long wall below spot within [0.30%, 4.50%]
        # Score combines normalized liquidation mass and inverse-distance salience so we track real tradeable walls
        sig_cur = sigma_t[t]
        best_s: Optional[Tuple[int, float, List[float], float]] = None
        for k, st_w in act_short.items():
            nm = st_w[0] / norm_denom
            if nm < 0.22:
                continue
            w_px = math.exp(k * log_step)
            d_pct = (w_px - cl_t) / cl_t
            if 0.0030 <= d_pct <= 0.0450:
                salience = nm / math.pow(max(d_pct * 100.0, 0.25), 0.65)
                if best_s is None or salience > best_s[3]:
                    best_s = (k, w_px, st_w, salience)

        best_l: Optional[Tuple[int, float, List[float], float]] = None
        for k, st_w in act_long.items():
            nm = st_w[0] / norm_denom
            if nm < 0.22:
                continue
            w_px = math.exp(k * log_step)
            d_pct = (cl_t - w_px) / cl_t
            if 0.0030 <= d_pct <= 0.0450:
                salience = nm / math.pow(max(d_pct * 100.0, 0.25), 0.65)
                if best_l is None or salience > best_l[3]:
                    best_l = (k, w_px, st_w, salience)

        if best_s is None and best_l is None:
            continue

        # Precompute bar-level shared context (trailing 48-bar volume profile for Path Vacuum!)
        c_win48 = c[t - 47 : t + 1]
        qv_win48 = qv[t - 47 : t + 1]
        mean_qv48 = float(np.mean(qv_win48)) + 1e-9

        dt_utc = dt.datetime.fromtimestamp(int(ts[t] + BAR_SEC), tz=dt.timezone.utc)
        utc_h = dt_utc.hour + dt_utc.minute / 60.0
        utc_sin = math.sin(2.0 * math.pi * utc_h / 24.0)
        utc_cos = math.cos(2.0 * math.pi * utc_h / 24.0)
        is_wknd = 1.0 if dt_utc.weekday() >= 5 else 0.0
        # Empirical macro liquidity window indicator (London 07-09 + NY 13-16:30 vs Asia/Dead)
        sess_prior = 1.35 if (13.0 <= utc_h <= 16.5) else (1.15 if (7.0 <= utc_h <= 9.5 or 0.0 <= utc_h <= 2.0) else (0.72 if 21.0 <= utc_h <= 23.5 else 0.95))
        # Proximity to 8h funding settlement (00:00, 08:00, 16:00 UTC): 1.0 right at settlement, 0.0 at 4h mid-cycle
        rem_8h = utc_h % 8.0
        dist_8h = min(rem_8h, 8.0 - rem_8h)  # [0..4h]
        fund_prox = 1.0 - (dist_8h / 4.0)

        vol_sq = float(sigma_4[t] / max(sigma_48[t], 1e-6)) if np.isfinite(sigma_4[t]) and np.isfinite(sigma_48[t]) else 1.0
        vol_ig = float(park_1b[t] / max(sigma_16[t], 1e-6))
        tc_z = float((cnt_log[t] - cnt_mean_48[t]) / max(cnt_std_48[t], 0.05)) if np.isfinite(cnt_mean_48[t]) else 0.0
        qv_z = float((qv[t] - qv_mean_48[t]) / max(qv_std_48[t], 1.0)) if np.isfinite(qv_mean_48[t]) else 0.0
        clv = ((cl_t - lo_t) - (hi_t - cl_t)) / max(hi_t - lo_t, 1e-12)

        def _extract_wall_features(
            target: Tuple[int, float, List[float], float],
            opp: Optional[Tuple[int, float, List[float], float]],
            side_int: int,  # +1 short wall above, -1 long wall below
        ) -> List[float]:
            k_bin, w_px, st_w, _ = target
            d_log = abs(math.log(w_px / cl_t))
            d_pct = abs(w_px - cl_t) / cl_t * 100.0
            b_sig = d_log / sig_cur

            p1 = float(gbm_first_passage_prob(d_log, sig_cur, 4.0))    # 1h = 4 bars
            p4 = float(gbm_first_passage_prob(d_log, sig_cur, 16.0))   # 4h = 16 bars
            p12 = float(gbm_first_passage_prob(d_log, sig_cur, 48.0))  # 12h = 48 bars

            w_mass = st_w[0]
            w_norm = min(1.0, w_mass / norm_denom)
            f_qvol = math.log1p(w_mass / max(qv_med_48[t], 1.0))

            # Gravitational pull asymmetry: M / b^2 vs opposing wall M_opp / b_opp^2
            pull_self = w_mass / max(b_sig * b_sig, 0.04)
            if opp is not None:
                opp_b = abs(math.log(opp[1] / cl_t)) / sig_cur
                pull_opp = opp[2][0] / max(opp_b * opp_b, 0.04)
            else:
                pull_opp = 0.0
            mag_asym = (pull_self - pull_opp) / max(pull_self + pull_opp, 1e-9)

            # Stacked domino cascade fuel 0.15%..1.50% behind target wall
            mp_same = act_short if side_int == 1 else act_long
            beyond_mass = 0.0
            for kb, vb in mp_same.items():
                if kb == k_bin:
                    continue
                bpx = math.exp(kb * log_step)
                rel_behind = ((bpx - w_px) / w_px) if side_int == 1 else ((w_px - bpx) / w_px)
                if 0.0010 <= rel_behind <= 0.0150:
                    beyond_mass += vb[0]
            cascade_beyond = math.log1p(beyond_mass / max(w_mass, 1.0))

            # Path Liquidity Vacuum: how thin was traded volume in the price zone between cl_t and w_px over last 48 bars?
            lo_zone, hi_zone = (cl_t, w_px) if side_int == 1 else (w_px, cl_t)
            in_zone = (c_win48 >= lo_zone) & (c_win48 <= hi_zone)
            zone_qv_density = float(np.sum(qv_win48[in_zone])) / max(1.0, b_sig)
            path_vacuum = 1.0 - min(1.5, zone_qv_density / (2.5 * mean_qv48))

            age_log = math.log1p(max(0.0, t - st_w[1]))

            # Approach velocity toward wall (positive = closing distance toward wall!)
            vel_1 = float(side_int * (cl_t - c[t - 1]) / (cl_t * sig_cur))
            vel_4 = float(side_int * (cl_t - c[t - 4]) / (cl_t * sig_cur))
            vel_16 = float(side_int * (cl_t - c[t - 16]) / (cl_t * sig_cur))
            clv_dir = float(side_int * clv)

            # Ledge compression: fraction of last 6 steps making higher-lows (toward short wall) or lower-highs (toward long wall)
            if side_int == 1:
                ledge = sum(1.0 for j in range(t - 5, t + 1) if l[j] >= l[j - 1]) / 6.0
            else:
                ledge = sum(1.0 for j in range(t - 5, t + 1) if h[j] <= h[j - 1]) / 6.0

            retests = min(6.0, st_w[3])
            tk_1_dir = float(side_int * taker_imb[t])
            cvd_4_dir = float(side_int * cvd_4b[t])

            # Retail trapped on target wall's side:
            # A Short wall above spot consists of SHORT positions (retail bearish -> r_z - w_z < 0).
            # A Long wall below spot consists of LONG positions (retail bullish -> r_z - w_z > 0).
            trap_crowd = float(-side_int * retail_minus_whale[t])
            # Basis fragility: positive basis punishes crowded longs (long wall below = -1); negative basis punishes shorts (+1)
            basis_frag = float(-side_int * prem[t] * 1000.0)

            hk_same = hawkes_short if side_int == 1 else hawkes_long
            hk_any = hawkes_short + hawkes_long
            btc_imp_dir = float(side_int * btc_impulse_arr[t])

            return [
                b_sig, d_pct, p1, p4, p12,
                np.clip(vol_sq, 0.2, 4.0), np.clip(vol_ig, 0.1, 6.0), np.clip(tc_z, -4.0, 5.0), np.clip(qv_z, -3.0, 6.0),
                w_norm, f_qvol, mag_asym, cascade_beyond, path_vacuum, age_log,
                np.clip(vel_1, -6.0, 6.0), np.clip(vel_4, -10.0, 10.0), np.clip(vel_16, -16.0, 16.0),
                clv_dir, ledge, retests,
                tk_1_dir, cvd_4_dir, oi_coil_z[t], trap_crowd, np.clip(basis_frag, -5.0, 5.0),
                hk_same, hk_any, np.clip(btc_imp_dir, -6.0, 6.0),
                utc_sin, utc_cos, sess_prior, is_wknd, fund_prox, float(side_int),
            ]

        # Sample every 2nd bar (30m stride) to reduce serial overlap while capturing >80,000 wall observations
        if t % 2 == 0:
            for tgt, opp, s_int in ((best_s, best_l, 1), (best_l, best_s, -1)):
                if tgt is None:
                    continue
                feats = _extract_wall_features(tgt, opp, s_int)
                rows_X.append(feats)
                rows_meta.append((t, int(ts[t]), float(cl_t), float(tgt[1]), s_int))

            if compute_labels and best_s is not None and best_l is not None:
                # Dual-wall race ground truth up to 96 bars (24h)
                s_px = best_s[1]
                l_px = best_l[1]
                end_scan = min(n_full, t + 97)
                t_s_hit = 999
                t_l_hit = 999
                for fwd in range(t + 1, end_scan):
                    if t_s_hit == 999 and full_h[fwd] >= s_px:
                        t_s_hit = fwd - t
                    if t_l_hit == 999 and full_l[fwd] <= l_px:
                        t_l_hit = fwd - t
                    if t_s_hit < 999 and t_l_hit < 999:
                        break
                if min(t_s_hit, t_l_hit) <= 96 and t_s_hit != t_l_hit:
                    d_up = s_px - cl_t
                    d_dn = cl_t - l_px
                    dual_records.append({
                        "ts": int(ts[t]),
                        "sym": sym,
                        "short_won": 1 if t_s_hit < t_l_hit else 0,
                        "martingale_p_short": d_dn / max(d_up + d_dn, 1e-12),
                        "d_up_pct": d_up / cl_t * 100.0,
                        "d_dn_pct": d_dn / cl_t * 100.0,
                        "x_short": rows_X[-2],
                        "x_long": rows_X[-1],
                    })

    X = np.array(rows_X, dtype=np.float64) if rows_X else np.zeros((0, len(FEATURE_NAMES)), dtype=np.float64)
    meta_t = np.array([m[0] for m in rows_meta], dtype=np.int64)
    meta_ts = np.array([m[1] for m in rows_meta], dtype=np.int64)
    meta_spot = np.array([m[2] for m in rows_meta], dtype=np.float64)
    meta_wpx = np.array([m[3] for m in rows_meta], dtype=np.float64)
    meta_side = np.array([m[4] for m in rows_meta], dtype=np.int64)

    y_tau_bars = np.full(len(rows_meta), 97, dtype=np.int32)  # 1..96 if hit within 24h, 97 if censored (>24h)
    y_swept_24h = np.zeros(len(rows_meta), dtype=np.int32)
    y_cascade = np.full(len(rows_meta), -1, dtype=np.int32)   # 1 = cascade breakout, 0 = sweep reversal

    if compute_labels and len(rows_meta) > 0:
        for idx_r, (bar_i, _, sp_i, w_px, s_int) in enumerate(rows_meta):
            end_scan = min(n_full, bar_i + 97)
            hit_k = 97
            for fwd in range(bar_i + 1, end_scan):
                if (s_int == 1 and full_h[fwd] >= w_px) or (s_int == -1 and full_l[fwd] <= w_px):
                    hit_k = fwd - bar_i
                    # Measure post-sweep cascade vs reversal over next 8 bars (2h) after sweep!
                    hit_bar = fwd
                    if hit_bar + 8 < n_full:
                        atr_px = sp_i * sigma_t[bar_i]
                        post_h = float(np.max(full_h[hit_bar : hit_bar + 9]))
                        post_l = float(np.min(full_l[hit_bar : hit_bar + 9]))
                        close_4 = float(full_c[hit_bar + 4])
                        if s_int == 1:
                            ext_beyond = (post_h - w_px) / max(atr_px, 1e-9)
                            rev_back = (w_px - post_l) / max(atr_px, 1e-9)
                            is_casc = 1 if (close_4 > w_px and ext_beyond >= rev_back) else 0
                        else:
                            ext_beyond = (w_px - post_l) / max(atr_px, 1e-9)
                            rev_back = (post_h - w_px) / max(atr_px, 1e-9)
                            is_casc = 1 if (close_4 < w_px and ext_beyond >= rev_back) else 0
                        y_cascade[idx_r] = is_casc
                    break
            y_tau_bars[idx_r] = hit_k
            y_swept_24h[idx_r] = 1 if hit_k <= 96 else 0

    return {
        "X": X,
        "bar_idx": meta_t,
        "ts": meta_ts,
        "spot": meta_spot,
        "wall_px": meta_wpx,
        "side": meta_side,
        "tau_bars": y_tau_bars,
        "swept_24h": y_swept_24h,
        "cascade": y_cascade,
        "dual_records": dual_records,
    }


def harrell_c_index(risk_scores: np.ndarray, tau_bars: np.ndarray, event_obs: np.ndarray, max_pairs: int = 250_000) -> float:
    """Fast randomized exact-tie-aware Harrell's Concordance Index for right-censored survival times."""
    rng = np.random.default_rng(42)
    n = len(tau_bars)
    if n < 20:
        return 0.5
    idx_events = np.where(event_obs == 1)[0]
    if len(idx_events) < 10:
        return 0.5
    i_idx = rng.choice(idx_events, size=max_pairs, replace=True)
    j_idx = rng.integers(0, n, size=max_pairs)
    # Valid comparable pair: event i occurred strictly before j's observed/censored time
    valid = tau_bars[i_idx] < tau_bars[j_idx]
    if np.sum(valid) < 100:
        return 0.5
    ri = risk_scores[i_idx[valid]]
    rj = risk_scores[j_idx[valid]]
    conc = np.sum(ri > rj) + 0.5 * np.sum(ri == rj)
    return float(conc / len(ri))


def pr_auc_score(y_true: np.ndarray, y_prob: np.ndarray) -> float:
    p, r, _ = precision_recall_curve(y_true, y_prob)
    return float(auc(r, p))


def run_forensic_suite() -> int:
    t_start = time.time()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    MODEL_DIR.mkdir(parents=True, exist_ok=True)

    dataset = load_or_build_6m_dataset()

    # Build causal BTC leader impulse array (2-bar normalized return + recent sweep shock)
    btc_d = dataset["BTCUSDT"]
    btc_c = btc_d["c"]
    btc_hl = np.log(np.maximum(btc_d["h"] / np.maximum(btc_d["l"], 1e-12), 1.0)) / math.sqrt(4.0 * math.log(2.0))
    btc_sig = np.maximum(pd.Series(btc_hl).rolling(16, min_periods=4).mean().fillna(0.0025).to_numpy(), 0.0005)
    btc_ret2 = np.zeros(len(btc_c), dtype=np.float64)
    btc_ret2[2:] = (btc_c[2:] - btc_c[:-2]) / np.maximum(btc_c[:-2] * btc_sig[2:], 1e-9)

    # -------------------------------------------------------------------------
    # STEP 0: STRICT ZERO-LOOKAHEAD TRUNCATION INVARIANCE PROOF
    # -------------------------------------------------------------------------
    print("\n[Proof] Running Truncation-Invariance Zero-Lookahead Proof on SOLUSDT...")
    sol_full = build_causal_wall_states_for_symbol("SOLUSDT", dataset["SOLUSDT"], btc_ret2, upto_bar=3000, compute_labels=False)
    sol_trunc = build_causal_wall_states_for_symbol("SOLUSDT", dataset["SOLUSDT"], btc_ret2, upto_bar=1800, compute_labels=False)
    mask_1800 = sol_full["bar_idx"] < 1800
    max_feat_diff = float(np.max(np.abs(sol_full["X"][mask_1800] - sol_trunc["X"])))
    max_wall_diff = float(np.max(np.abs(sol_full["wall_px"][mask_1800] - sol_trunc["wall_px"])))
    print(f"  -> Truncation @ bar=1800 vs bar=3000: max_feature_diff={max_feat_diff:.12f}, max_wall_px_diff={max_wall_diff:.12f}")
    assert max_feat_diff == 0.0 and max_wall_diff == 0.0, "FATAL: Lookahead detected!"

    # -------------------------------------------------------------------------
    # STEP 1: EXTRACT ALL CAUSAL WALL OBSERVATIONS ACROSS ALL 6 PERPETUALS
    # -------------------------------------------------------------------------
    print("\n[Extract] Building 6-Asset x 6-Month causal liquidation wall survival dataset...")
    all_X, all_ts, all_tau, all_swept, all_casc, all_side, all_sym, all_spot, all_wpx = [], [], [], [], [], [], [], [], []
    all_dual: List[Dict[str, Any]] = []

    for sym in SYMBOLS:
        res = build_causal_wall_states_for_symbol(sym, dataset[sym], btc_ret2, compute_labels=True)
        n_s = len(res["ts"])
        print(f"  [{sym}] {n_s:,} active wall snapshots | 24h sweep rate = {np.mean(res['swept_24h'])*100:.1f}% | dual-wall races = {len(res['dual_records']):,}")
        all_X.append(res["X"])
        all_ts.append(res["ts"])
        all_tau.append(res["tau_bars"])
        all_swept.append(res["swept_24h"])
        all_casc.append(res["cascade"])
        all_side.append(res["side"])
        all_spot.append(res["spot"])
        all_wpx.append(res["wall_px"])
        all_sym.extend([sym] * n_s)
        all_dual.extend(res["dual_records"])

    X = np.vstack(all_X)
    ts_arr = np.concatenate(all_ts)
    tau_bars = np.concatenate(all_tau)
    swept_24h = np.concatenate(all_swept)
    cascade_y = np.concatenate(all_casc)
    side_arr = np.concatenate(all_side)
    spot_arr = np.concatenate(all_spot)
    wpx_arr = np.concatenate(all_wpx)
    sym_arr = np.array(all_sym)

    is_train = ts_arr < TS_VAL_START
    is_val = (ts_arr >= TS_VAL_START) & (ts_arr < TS_OOS_START)
    is_oos = ts_arr >= TS_OOS_START

    print(f"\n[Split] Total Wall Snapshots = {len(ts_arr):,}")
    print(f"  TRAIN (Jun-Sep 2026): {np.sum(is_train):,}")
    print(f"  VAL   (Oct 2026)    : {np.sum(is_val):,}")
    print(f"  OOS   (Nov 2026)    : {np.sum(is_oos):,}")

    # Replace session_hazard_prior (col 31) using STRICTLY TRAIN-SET empirical SMR by UTC hour!
    col_idx = {name: i for i, name in enumerate(FEATURE_NAMES)}
    utc_hours_all = ((ts_arr + BAR_SEC) // 3600) % 24
    y_1h_all = (tau_bars <= 4).astype(np.float64)
    p_gbm_1h_all = np.clip(X[:, col_idx["p_gbm_1h"]], 1e-5, 0.99999)
    y_4h_all = (tau_bars <= 16).astype(np.float64)
    p_gbm_4h_all = np.clip(X[:, col_idx["p_gbm_4h"]], 1e-5, 0.99999)
    y_12h_all = (tau_bars <= 48).astype(np.float64)
    p_gbm_12h_all = np.clip(X[:, col_idx["p_gbm_12h"]], 1e-5, 0.99999)

    hourly_smr_train: Dict[int, float] = {}
    hourly_table_full: List[Dict[str, Any]] = []
    for hr in range(24):
        m_tr = is_train & (utc_hours_all == hr)
        smr_tr = float(np.sum(y_1h_all[m_tr]) / max(np.sum(p_gbm_1h_all[m_tr]), 1.0))
        hourly_smr_train[hr] = round(smr_tr, 4)
        m_oos_hr = is_oos & (utc_hours_all == hr)
        smr_oos = float(np.sum(y_1h_all[m_oos_hr]) / max(np.sum(p_gbm_1h_all[m_oos_hr]), 1.0))
        hourly_table_full.append({
            "utc_hour": hr,
            "train_1h_sweep_rate_pct": round(float(np.mean(y_1h_all[m_tr])) * 100.0, 2),
            "train_gbm_expected_pct": round(float(np.mean(p_gbm_1h_all[m_tr])) * 100.0, 2),
            "train_smr_multiplier": round(smr_tr, 3),
            "oos_1h_sweep_rate_pct": round(float(np.mean(y_1h_all[m_oos_hr])) * 100.0, 2),
            "oos_smr_multiplier": round(smr_oos, 3),
        })
        X[utc_hours_all == hr, col_idx["session_hazard_prior"]] = smr_tr

    # -------------------------------------------------------------------------
    # PILLAR 1: EMPIRICAL SURVIVAL VS BROWNIAN FIRST-PASSAGE THEORY
    # -------------------------------------------------------------------------
    b_vals = X[:, col_idx["b_sigma"]]
    b_bins = [(0.5, 1.5), (1.5, 2.5), (2.5, 4.0), (4.0, 6.0), (6.0, 10.0), (10.0, 25.0)]
    physics_vs_emp: List[Dict[str, Any]] = []
    for blo, bhi in b_bins:
        m = (b_vals >= blo) & (b_vals < bhi)
        if np.sum(m) < 50:
            continue
        obs_1h = float(np.mean(y_1h_all[m]))
        gbm_1h = float(np.mean(p_gbm_1h_all[m]))
        obs_4h = float(np.mean(y_4h_all[m]))
        gbm_4h = float(np.mean(p_gbm_4h_all[m]))
        obs_24h = float(np.mean(swept_24h[m]))
        swept_taus = tau_bars[m & (swept_24h == 1)] * 0.25  # in hours
        physics_vs_emp.append({
            "b_sigma_band": f"{blo:.1f}-{bhi:.1f} sigma",
            "n_obs": int(np.sum(m)),
            "emp_1h_pct": round(obs_1h * 100.0, 2),
            "gbm_1h_pct": round(gbm_1h * 100.0, 2),
            "ratio_1h_vs_gbm": round(obs_1h / max(gbm_1h, 1e-6), 2),
            "emp_4h_pct": round(obs_4h * 100.0, 2),
            "gbm_4h_pct": round(gbm_4h * 100.0, 2),
            "ratio_4h_vs_gbm": round(obs_4h / max(gbm_4h, 1e-6), 2),
            "emp_24h_pct": round(obs_24h * 100.0, 2),
            "median_hit_hours_given_24h_sweep": round(float(np.median(swept_taus)), 2) if len(swept_taus) else None,
        })

    # -------------------------------------------------------------------------
    # PILLAR 3: DISTANCE-MATCHED PRE-SWEEP FORENSIC EFFECT SIZES (TRAIN+VAL)
    # -------------------------------------------------------------------------
    # Residualize / stratify within fine b_sigma bins so distance does NOT confound microstructure effects!
    m_dev = is_train | is_val
    b_quantiles = np.quantile(b_vals[m_dev], np.linspace(0, 1, 21))
    b_strata = np.digitize(b_vals[m_dev], b_quantiles[1:-1])
    forensic_drivers: List[Dict[str, Any]] = []
    y4_dev = y_4h_all[m_dev]

    for fname in FEATURE_NAMES:
        if fname in ("b_sigma", "dist_pct", "p_gbm_1h", "p_gbm_4h", "p_gbm_12h", "side_is_short"):
            continue
        f_arr = X[m_dev, col_idx[fname]]
        # Compute within-stratum z-scored feature to remove ALL correlation with barrier distance!
        f_resid = np.zeros_like(f_arr)
        for st_i in range(20):
            ms = b_strata == st_i
            if np.sum(ms) > 10:
                sd = float(np.std(f_arr[ms]))
                f_resid[ms] = (f_arr[ms] - float(np.mean(f_arr[ms]))) / (sd if sd > 1e-9 else 1.0)
        pos_mean = float(np.mean(f_resid[y4_dev == 1]))
        neg_mean = float(np.mean(f_resid[y4_dev == 0]))
        cohen_d = pos_mean - neg_mean
        # Top quartile vs Bottom quartile 4h SMR lift (controlling for GBM expectation!)
        q75 = np.quantile(f_resid, 0.75)
        q25 = np.quantile(f_resid, 0.25)
        hi_m = f_resid >= q75
        lo_m = f_resid <= q25
        smr_hi = float(np.sum(y4_dev[hi_m]) / max(np.sum(p_gbm_4h_all[m_dev][hi_m]), 1.0))
        smr_lo = float(np.sum(y4_dev[lo_m]) / max(np.sum(p_gbm_4h_all[m_dev][lo_m]), 1.0))
        forensic_drivers.append({
            "feature": fname,
            "distance_controlled_cohen_d": round(cohen_d, 4),
            "q4_vs_q1_hazard_ratio": round(smr_hi / max(smr_lo, 1e-6), 3),
            "smr_top_quartile": round(smr_hi, 3),
            "smr_bot_quartile": round(smr_lo, 3),
        })
    forensic_drivers.sort(key=lambda r: -abs(r["distance_controlled_cohen_d"]))

    # -------------------------------------------------------------------------
    # PILLAR 3B: CROSS-ASSET BTC LEADER SWEEP -> ALTCOIN CONTAGION EVENT STUDY
    # -------------------------------------------------------------------------
    print("\n[Contagion] Measuring Cross-Asset BTC Wall-Sweep -> Altcoin Same-Side Sweep Surge...")
    btc_mask = sym_arr == "BTCUSDT"
    # Identify 15m timestamps where BTC just experienced a major sweep (self_hawkes_same > 0.35)
    btc_short_sweep_ts = set(ts_arr[btc_mask & (side_arr == 1) & (X[:, col_idx["self_hawkes_same"]] >= 0.35)].tolist())
    btc_long_sweep_ts = set(ts_arr[btc_mask & (side_arr == -1) & (X[:, col_idx["self_hawkes_same"]] >= 0.35)].tolist())

    alt_mask = sym_arr != "BTCUSDT"
    same_contagion_m = alt_mask & (
        ((side_arr == 1) & np.isin(ts_arr, list(btc_short_sweep_ts)))
        | ((side_arr == -1) & np.isin(ts_arr, list(btc_long_sweep_ts)))
    )
    opp_contagion_m = alt_mask & (
        ((side_arr == 1) & np.isin(ts_arr, list(btc_long_sweep_ts)))
        | ((side_arr == -1) & np.isin(ts_arr, list(btc_short_sweep_ts)))
    )
    quiet_btc_m = alt_mask & (~same_contagion_m) & (~opp_contagion_m)

    contagion_study = {}
    for lbl_c, mc in (("btc_same_side_sweep_active", same_contagion_m), ("btc_quiet_baseline", quiet_btc_m), ("btc_opposite_side_sweep_active", opp_contagion_m)):
        obs1 = float(np.mean(y_1h_all[mc])) if np.sum(mc) else 0.0
        exp1 = float(np.mean(p_gbm_1h_all[mc])) if np.sum(mc) else 1e-6
        obs4 = float(np.mean(y_4h_all[mc])) if np.sum(mc) else 0.0
        exp4 = float(np.mean(p_gbm_4h_all[mc])) if np.sum(mc) else 1e-6
        contagion_study[lbl_c] = {
            "n_alt_wall_snapshots": int(np.sum(mc)),
            "emp_1h_sweep_pct": round(obs1 * 100.0, 2),
            "gbm_1h_expected_pct": round(exp1 * 100.0, 2),
            "smr_1h_multiplier": round(obs1 / max(exp1, 1e-6), 3),
            "emp_4h_sweep_pct": round(obs4 * 100.0, 2),
            "smr_4h_multiplier": round(obs4 / max(exp4, 1e-6), 3),
        }
    print(
        f"  [BTC->Alt Contagion] Alt 1h Sweep Rate: BTC Same-Side Sweep={contagion_study['btc_same_side_sweep_active']['emp_1h_sweep_pct']:.2f}% "
        f"(SMR={contagion_study['btc_same_side_sweep_active']['smr_1h_multiplier']:.2f}x) vs Quiet={contagion_study['btc_quiet_baseline']['emp_1h_sweep_pct']:.2f}% "
        f"vs Opp-Side={contagion_study['btc_opposite_side_sweep_active']['emp_1h_sweep_pct']:.2f}%"
    )

    # -------------------------------------------------------------------------
    # PILLAR 4A: DENSE SURVIVAL HAZARD CURVE (0.5h, 1h, 2h, 4h, 12h, 24h) ON UNSEEN OOS
    # -------------------------------------------------------------------------
    print("\n[ML] Training Physics-Residual Calibrated Multi-Horizon Survival Curve (30m..24h)...")
    d_log_all = X[:, col_idx["b_sigma"]] * np.maximum(X[:, col_idx["dist_pct"]] / 100.0 / np.maximum(X[:, col_idx["b_sigma"]], 1e-6), 1e-6)
    sig_bar_approx = np.maximum(d_log_all / np.maximum(X[:, col_idx["b_sigma"]], 1e-6), 1e-5)

    dense_horizons = [
        ("30m", 2),
        ("1h", 4),
        ("2h", 8),
        ("4h", 16),
        ("12h", 48),
        ("24h", 96),
    ]
    horizon_oos_metrics: Dict[str, Any] = {}
    saved_models: Dict[str, Any] = {}
    oos_preds_by_h: Dict[str, np.ndarray] = {}
    oos_resid_by_h: Dict[str, np.ndarray] = {}
    val_preds_by_h: Dict[str, np.ndarray] = {}
    val_resid_by_h: Dict[str, np.ndarray] = {}
    all_raw_logits_by_h: Dict[str, np.ndarray] = {}

    for h_lbl, h_bars in dense_horizons:
        y_all = (tau_bars <= h_bars).astype(np.float64)
        p_phys = np.clip(gbm_first_passage_prob(d_log_all, sig_bar_approx, float(h_bars)), 1e-5, 1.0 - 1e-5)
        init_logit = special.logit(p_phys)

        dtrain = lgb.Dataset(X[is_train], label=y_all[is_train], init_score=init_logit[is_train], feature_name=FEATURE_NAMES)
        dval = lgb.Dataset(X[is_val], label=y_all[is_val], init_score=init_logit[is_val], reference=dtrain, feature_name=FEATURE_NAMES)

        params = {
            "objective": "binary",
            "metric": "binary_logloss",
            "learning_rate": 0.035,
            "num_leaves": 31,
            "max_depth": 5,
            "min_child_samples": 180,
            "subsample": 0.8,
            "subsample_freq": 1,
            "colsample_bytree": 0.8,
            "reg_alpha": 2.0,
            "reg_lambda": 6.0,
            "verbose": -1,
            "seed": 42,
            "n_jobs": 4,
        }
        booster = lgb.train(
            params,
            dtrain,
            num_boost_round=500,
            valid_sets=[dval],
            callbacks=[lgb.early_stopping(40, verbose=False)],
        )

        # Smooth Platt-Sigmoid calibration on VAL preserves continuous strictly-ranked probabilities (zero step ties!)
        val_resid = booster.predict(X[is_val], raw_score=True)
        val_raw_logit = init_logit[is_val] + val_resid
        platt = LogisticRegression(C=10.0)
        platt.fit(val_raw_logit.reshape(-1, 1), y_all[is_val])

        platt_phys = LogisticRegression(C=10.0)
        platt_phys.fit(init_logit[is_val].reshape(-1, 1), y_all[is_val])

        # Evaluate on UNTOUCHED NOVEMBER 2026 OOS
        oos_resid = booster.predict(X[is_oos], raw_score=True)
        oos_raw_logit = init_logit[is_oos] + oos_resid
        oos_prob = platt.predict_proba(oos_raw_logit.reshape(-1, 1))[:, 1]
        oos_phys_cal = platt_phys.predict_proba(init_logit[is_oos].reshape(-1, 1))[:, 1]
        oos_raw_gbm = p_phys[is_oos]
        y_oos = y_all[is_oos]

        oos_preds_by_h[h_lbl] = oos_prob
        oos_resid_by_h[h_lbl] = oos_resid
        val_preds_by_h[h_lbl] = platt.predict_proba(val_raw_logit.reshape(-1, 1))[:, 1]
        val_resid_by_h[h_lbl] = val_resid
        all_raw_logits_by_h[h_lbl] = init_logit + booster.predict(X, raw_score=True)

        auc_ml = float(roc_auc_score(y_oos, oos_prob))
        auc_gbm = float(roc_auc_score(y_oos, oos_phys_cal))
        auc_dist = float(roc_auc_score(y_oos, -X[is_oos, col_idx["dist_pct"]]))

        pr_ml = pr_auc_score(y_oos, oos_prob)
        pr_gbm = pr_auc_score(y_oos, oos_phys_cal)
        base_rate = float(np.mean(y_oos))

        brier_ml = float(brier_score_loss(y_oos, oos_prob))
        brier_gbm_cal = float(brier_score_loss(y_oos, oos_phys_cal))
        brier_gbm_raw = float(brier_score_loss(y_oos, oos_raw_gbm))
        bss_vs_cal_gbm = (1.0 - brier_ml / max(brier_gbm_cal, 1e-9)) * 100.0
        bss_vs_raw_gbm = (1.0 - brier_ml / max(brier_gbm_raw, 1e-9)) * 100.0

        deciles = np.quantile(oos_prob, np.linspace(0, 1, 11))
        cal_bins = []
        for d_i in range(10):
            lo_p, hi_p = deciles[d_i], deciles[d_i + 1]
            md = (oos_prob >= lo_p) & (oos_prob <= hi_p if d_i == 9 else oos_prob < hi_p)
            if np.sum(md) > 0:
                cal_bins.append({
                    "decile": d_i + 1,
                    "n": int(np.sum(md)),
                    "pred_mean_pct": round(float(np.mean(oos_prob[md])) * 100.0, 2),
                    "actual_sweep_pct": round(float(np.mean(y_oos[md])) * 100.0, 2),
                    "gbm_baseline_pct": round(float(np.mean(oos_phys_cal[md])) * 100.0, 2),
                })

        mid_b = (X[is_oos, col_idx["b_sigma"]] >= 1.5) & (X[is_oos, col_idx["b_sigma"]] <= 3.5)
        resid_lift_score = oos_resid[mid_b]
        q80_r = np.quantile(resid_lift_score, 0.80)
        q20_r = np.quantile(resid_lift_score, 0.20)
        same_dist_hi_rate = float(np.mean(y_oos[mid_b][resid_lift_score >= q80_r]))
        same_dist_lo_rate = float(np.mean(y_oos[mid_b][resid_lift_score <= q20_r]))

        imp_gain = booster.feature_importance(importance_type="gain")
        top_feats = sorted(zip(FEATURE_NAMES, imp_gain), key=lambda x: -x[1])[:10]

        horizon_oos_metrics[h_lbl] = {
            "horizon_hours": h_bars * 0.25,
            "oos_base_rate_pct": round(base_rate * 100.0, 2),
            "roc_auc_raw_dist": round(auc_dist, 4),
            "roc_auc_gbm_physics": round(auc_gbm, 4),
            "roc_auc_forensic_hazard_ml": round(auc_ml, 4),
            "auc_lift_vs_gbm_bps": round((auc_ml - auc_gbm) * 10000.0, 1),
            "pr_auc_gbm_physics": round(pr_gbm, 4),
            "pr_auc_forensic_hazard_ml": round(pr_ml, 4),
            "brier_raw_gbm": round(brier_gbm_raw, 5),
            "brier_cal_gbm": round(brier_gbm_cal, 5),
            "brier_forensic_ml": round(brier_ml, 5),
            "brier_skill_vs_raw_gbm_pct": round(bss_vs_raw_gbm, 2),
            "brier_skill_vs_cal_gbm_pct": round(bss_vs_cal_gbm, 2),
            "top_decile_actual_sweep_pct": cal_bins[-1]["actual_sweep_pct"],
            "bot_decile_actual_sweep_pct": cal_bins[0]["actual_sweep_pct"],
            "same_b_sigma_1_5_to_3_5_top20_vs_bot20_rate_pct": [
                round(same_dist_hi_rate * 100.0, 2),
                round(same_dist_lo_rate * 100.0, 2),
                round(same_dist_hi_rate / max(same_dist_lo_rate, 1e-6), 2),
            ],
            "calibration_deciles": cal_bins,
            "top_residual_features_by_gain": [{"feature": f, "gain": round(float(g), 1)} for f, g in top_feats],
        }
        saved_models[f"hazard_{h_lbl}"] = {"booster": booster, "platt": platt}
        print(
            f"  [{h_lbl:3s} OOS] Base={base_rate*100:5.1f}% | AUC: Dist={auc_dist:.4f} -> GBM={auc_gbm:.4f} -> ForensicML={auc_ml:.4f} (+{(auc_ml-auc_gbm)*10000:.0f} bps) "
            f"| PR-AUC: {pr_gbm:.4f}->{pr_ml:.4f} | Same-Sigma Top20/Bot20={same_dist_hi_rate*100:.1f}% vs {same_dist_lo_rate*100:.1f}% ({same_dist_hi_rate/max(same_dist_lo_rate,1e-6):.2f}x)"
        )

    # -------------------------------------------------------------------------
    # PILLAR 4B: SURVIVAL CURVE INVERSION FOR CONTINUOUS ETA QUANTILES & HARRELL'S C-INDEX
    # -------------------------------------------------------------------------
    print("\n[Survival] Inverting Monotonic Cumulative Incidence F(t|X) for Exact Survival Quantiles & ETA...")
    h_grid_hours = np.array([0.0, 0.5, 1.0, 2.0, 4.0, 12.0, 24.0], dtype=np.float64)
    F_mat_oos = np.column_stack([
        np.zeros(np.sum(is_oos), dtype=np.float64),
        oos_preds_by_h["30m"],
        oos_preds_by_h["1h"],
        oos_preds_by_h["2h"],
        oos_preds_by_h["4h"],
        oos_preds_by_h["12h"],
        oos_preds_by_h["24h"],
    ])
    # Enforce exact survival monotonicity F(t_1) <= F(t_2) <= ... <= F(t_6)
    F_mat_oos = np.maximum.accumulate(F_mat_oos, axis=1)

    def _invert_survival_quantile(F_row: np.ndarray, q: float) -> float:
        # If cumulative probability reaches q within 24h, interpolate exact crossing hour;
        # else extrapolate via constant terminal Weibull/exponential hazard rate lambda_tail!
        if F_row[-1] >= q:
            idx_hi = int(np.searchsorted(F_row, q, side="left"))
            idx_lo = max(0, idx_hi - 1)
            f0, f1 = F_row[idx_lo], F_row[idx_hi]
            t0, t1 = h_grid_hours[idx_lo], h_grid_hours[idx_hi]
            frac = (q - f0) / max(f1 - f0, 1e-6)
            return float(t0 + frac * (t1 - t0))
        s24 = max(1.0 - F_row[-1], 1e-4)
        s12 = max(1.0 - F_row[-2], s24 + 1e-4)
        lam_tail = max(-math.log(s24 / s12) / 12.0, 0.008)
        target_s = 1.0 - q
        extra_h = max(0.0, -math.log(target_s / s24) / lam_tail)
        return float(min(120.0, 24.0 + extra_h))

    eta_p25 = np.array([_invert_survival_quantile(row, 0.25) for row in F_mat_oos], dtype=np.float64)
    eta_p50 = np.array([_invert_survival_quantile(row, 0.50) for row in F_mat_oos], dtype=np.float64)
    eta_p75 = np.array([_invert_survival_quantile(row, 0.75) for row in F_mat_oos], dtype=np.float64)
    # Conditional median ETA given sweep occurs within 24h: invert F(t) = 0.5 * F(24h)!
    eta_cond_24h = np.array([_invert_survival_quantile(row, 0.50 * max(row[-1], 0.02)) for row in F_mat_oos], dtype=np.float64)

    tau_hours_all = tau_bars.astype(np.float64) * 0.25
    c_idx_dist = harrell_c_index(-X[is_oos, col_idx["dist_pct"]], tau_bars[is_oos], swept_24h[is_oos])
    c_idx_bsig = harrell_c_index(-X[is_oos, col_idx["b_sigma"]], tau_bars[is_oos], swept_24h[is_oos])
    c_idx_eta50 = harrell_c_index(-eta_p50, tau_bars[is_oos], swept_24h[is_oos])
    c_idx_haz = harrell_c_index(0.5 * oos_preds_by_h["1h"] + 0.5 * oos_preds_by_h["4h"], tau_bars[is_oos], swept_24h[is_oos])

    swept_oos_m = swept_24h[is_oos] == 1
    actual_h_swept = tau_hours_all[is_oos][swept_oos_m]
    cond_eta_mae = float(np.mean(np.abs(actual_h_swept - eta_cond_24h[swept_oos_m])))
    # Empirical censoring-consistent calibration check: P(T <= T_25) should be ~25%!
    emp_below_p25 = float(np.mean(tau_hours_all[is_oos] <= np.minimum(eta_p25, 24.0)))
    print(
        f"  [Survival OOS] Harrell C-Index: RawDist={c_idx_dist:.4f} -> VolAdjusted(b_sigma)={c_idx_bsig:.4f} -> "
        f"InvertedSurvival-P50={c_idx_eta50:.4f} / BlendedHazard={c_idx_haz:.4f} | Cond-24h ETA MAE={cond_eta_mae:.2f}h"
    )

    # -------------------------------------------------------------------------
    # PILLAR 4C: COMPETING-RISK DUAL-WALL RACE ("WHICH SIDE GETS SWEPT FIRST?")
    # -------------------------------------------------------------------------
    print("\n[Dual-Wall Race] Evaluating Competing-Risk First-Passage Winner (Short Top vs Long Bottom)...")
    # Map (ts, sym, side) -> model hazard logits so competing-risk differential uses full forensic hazard!
    key_to_row = {(int(ts_arr[i]), str(sym_arr[i]), int(side_arr[i])): i for i in range(len(ts_arr))}
    dual_ts = np.array([r["ts"] for r in all_dual], dtype=np.int64)
    dual_y = np.array([r["short_won"] for r in all_dual], dtype=np.float64)
    dual_p0 = np.clip(np.array([r["martingale_p_short"] for r in all_dual], dtype=np.float64), 0.01, 0.99)

    dual_feats_list = []
    for r in all_dual:
        idx_s = key_to_row.get((int(r["ts"]), str(r["sym"]), 1))
        idx_l = key_to_row.get((int(r["ts"]), str(r["sym"]), -1))
        xs = np.array(r["x_short"], dtype=np.float64)
        xl = np.array(r["x_long"], dtype=np.float64)
        l1_diff = (all_raw_logits_by_h["1h"][idx_s] - all_raw_logits_by_h["1h"][idx_l]) if (idx_s is not None and idx_l is not None) else 0.0
        l4_diff = (all_raw_logits_by_h["4h"][idx_s] - all_raw_logits_by_h["4h"][idx_l]) if (idx_s is not None and idx_l is not None) else 0.0
        # Pairwise competing-risk feature vector: martingale logit + 1h/4h hazard logit diffs + key antisymmetric microstructure diffs!
        dual_feats_list.append([
            special.logit(np.clip(r["martingale_p_short"], 0.01, 0.99)),
            l1_diff,
            l4_diff,
            xs[col_idx["mag_pull_asym"]] - xl[col_idx["mag_pull_asym"]],
            xs[col_idx["path_vacuum_ratio"]] - xl[col_idx["path_vacuum_ratio"]],
            xs[col_idx["approach_vel_4b"]] - xl[col_idx["approach_vel_4b"]],
            xs[col_idx["taker_cvd_4b_dir"]] - xl[col_idx["taker_cvd_4b_dir"]],
            xs[col_idx["btc_leader_impulse"]] - xl[col_idx["btc_leader_impulse"]],
            xs[col_idx["retail_vs_whale_trap"]] - xl[col_idx["retail_vs_whale_trap"]],
            xs[col_idx["retest_erosion_cnt"]] - xl[col_idx["retest_erosion_cnt"]],
        ])
    dual_X = np.array(dual_feats_list, dtype=np.float64)

    d_tr = dual_ts < TS_VAL_START
    d_va = (dual_ts >= TS_VAL_START) & (dual_ts < TS_OOS_START)
    d_oo = dual_ts >= TS_OOS_START

    # Fit strictly on out-of-fold October validation predictions so tree logits have zero in-sample optimism!
    clf_dual = LogisticRegression(C=0.25, max_iter=500)
    clf_dual.fit(dual_X[d_va], dual_y[d_va])

    dual_prob_oos = clf_dual.predict_proba(dual_X[d_oo])[:, 1]
    dual_auc_mart = float(roc_auc_score(dual_y[d_oo], dual_p0[d_oo]))
    dual_auc_ml = float(roc_auc_score(dual_y[d_oo], dual_prob_oos))
    dual_acc_mart = float(np.mean((dual_p0[d_oo] >= 0.5) == dual_y[d_oo]))
    dual_acc_ml = float(np.mean((dual_prob_oos >= 0.5) == dual_y[d_oo]))
    dual_brier_mart = float(brier_score_loss(dual_y[d_oo], dual_p0[d_oo]))
    dual_brier_ml = float(brier_score_loss(dual_y[d_oo], dual_prob_oos))

    eq_mask = (dual_p0[d_oo] >= 0.40) & (dual_p0[d_oo] <= 0.60)
    eq_auc_mart = float(roc_auc_score(dual_y[d_oo][eq_mask], dual_p0[d_oo][eq_mask]))
    eq_auc_ml = float(roc_auc_score(dual_y[d_oo][eq_mask], dual_prob_oos[eq_mask]))
    eq_acc_mart = float(np.mean((dual_p0[d_oo][eq_mask] >= 0.5) == dual_y[d_oo][eq_mask]))
    eq_acc_ml = float(np.mean((dual_prob_oos[eq_mask] >= 0.5) == dual_y[d_oo][eq_mask]))
    high_conv_eq = eq_mask & ((dual_prob_oos >= 0.60) | (dual_prob_oos <= 0.40))
    eq_hc_acc = float(np.mean((dual_prob_oos[high_conv_eq] >= 0.5) == dual_y[d_oo][high_conv_eq])) if np.sum(high_conv_eq) > 10 else 0.5
    print(
        f"  [Dual-Wall OOS] All Races (n={np.sum(d_oo):,}): Martingale AUC={dual_auc_mart:.4f} (Acc={dual_acc_mart*100:.1f}%, Brier={dual_brier_mart:.4f}) -> "
        f"CompetingRiskML AUC={dual_auc_ml:.4f} (Acc={dual_acc_ml*100:.1f}%, Brier={dual_brier_ml:.4f}) | "
        f"Equidistant [40-60%] AUC: {eq_auc_mart:.4f}->{eq_auc_ml:.4f} (Acc: {eq_acc_mart*100:.1f}%->{eq_acc_ml*100:.1f}%, HighConv={eq_hc_acc*100:.1f}%)"
    )

    # -------------------------------------------------------------------------
    # PILLAR 4D: POST-SWEEP REGIME ("CASCADE BREAKOUT VS STOP-HUNT REVERSAL")
    # -------------------------------------------------------------------------
    valid_c_tr = is_train & (cascade_y >= 0) & (tau_bars <= 16)
    valid_c_va = is_val & (cascade_y >= 0) & (tau_bars <= 16)
    valid_c_oo = is_oos & (cascade_y >= 0) & (tau_bars <= 16)
    dc_tr = lgb.Dataset(X[valid_c_tr], label=cascade_y[valid_c_tr], feature_name=FEATURE_NAMES)
    dc_va = lgb.Dataset(X[valid_c_va], label=cascade_y[valid_c_va], reference=dc_tr, feature_name=FEATURE_NAMES)
    bst_casc = lgb.train(
        {
            "objective": "binary",
            "metric": "binary_logloss",
            "learning_rate": 0.03,
            "num_leaves": 15,
            "max_depth": 4,
            "min_child_samples": 100,
            "subsample": 0.8,
            "colsample_bytree": 0.8,
            "reg_lambda": 8.0,
            "verbose": -1,
            "seed": 42,
        },
        dc_tr,
        num_boost_round=300,
        valid_sets=[dc_va],
        callbacks=[lgb.early_stopping(30, verbose=False)],
    )
    casc_prob_oos = bst_casc.predict(X[valid_c_oo])
    casc_auc_oos = float(roc_auc_score(cascade_y[valid_c_oo], casc_prob_oos))
    casc_base_oos = float(np.mean(cascade_y[valid_c_oo]))
    print(f"  [Cascade vs Reversal OOS] Base Cascade Rate={casc_base_oos*100:.1f}% vs Reversal={(1.0-casc_base_oos)*100:.1f}% | Pre-Sweep Prediction AUC={casc_auc_oos:.4f}")

    # -------------------------------------------------------------------------
    # PILLAR 5: EXECUTION, RISK-AVOIDANCE & MAGNET TIMING ALPHA (UNSEEN NOV 2026 OOS)
    # -------------------------------------------------------------------------
    print("\n[Playbooks] Evaluating Execution Defense & Directional Magnet-Timing Regimes on Nov 2026 OOS...")
    fee_rt_pct = 0.075  # 7.5 bps round-trip taker fee (or 2.0 bps maker)
    oos_indices = np.where(is_oos)[0]
    oos_order = oos_indices[np.argsort(ts_arr[oos_indices])]

    p1_oos_map = dict(zip(oos_indices, oos_preds_by_h["1h"]))
    p4_oos_map = dict(zip(oos_indices, oos_preds_by_h["4h"]))
    res4_oos_map = dict(zip(oos_indices, oos_resid_by_h["4h"]))

    # Calibrate regime thresholds strictly on October VAL!
    val_cand_m = (X[is_val, col_idx["dist_pct"]] >= 0.50) & (X[is_val, col_idx["dist_pct"]] <= 2.20)
    res_q80_val = float(np.quantile(val_resid_by_h["4h"][val_cand_m], 0.80))
    res_q20_val = float(np.quantile(val_resid_by_h["4h"][val_cand_m], 0.20))
    p4_med_val = float(np.quantile(val_preds_by_h["4h"][val_cand_m], 0.65))

    busy_naive: Dict[str, int] = {}
    busy_ignited: Dict[str, int] = {}
    busy_dormant: Dict[str, int] = {}
    trades_naive: List[Dict[str, Any]] = []
    trades_ignited: List[Dict[str, Any]] = []
    trades_dormant: List[Dict[str, Any]] = []

    for idx_g in oos_order:
        d_pct_i = float(X[idx_g, col_idx["dist_pct"]])
        if not (0.50 <= d_pct_i <= 2.20):
            continue
        sym_i = str(sym_arr[idx_g])
        bar_i = int(ts_arr[idx_g] - START_TS) // BAR_SEC
        s_int = int(side_arr[idx_g])
        entry_px = float(spot_arr[idx_g])
        tp_px = float(wpx_arr[idx_g])
        sl_dist = abs(tp_px - entry_px)
        sl_px = (entry_px - sl_dist) if s_int == 1 else (entry_px + sl_dist)

        h_sym = dataset[sym_i]["h"]
        l_sym = dataset[sym_i]["l"]
        c_sym = dataset[sym_i]["c"]
        end_b = min(len(c_sym) - 1, bar_i + 16)

        def _sim_1to1(fee_pct: float = fee_rt_pct) -> Tuple[float, int, str]:
            for fb in range(bar_i + 1, end_b + 1):
                hit_tp = (h_sym[fb] >= tp_px) if s_int == 1 else (l_sym[fb] <= tp_px)
                hit_sl = (l_sym[fb] <= sl_px) if s_int == 1 else (h_sym[fb] >= sl_px)
                if hit_sl and hit_tp:
                    return -d_pct_i - fee_pct, fb, "SL_AMBIG"
                if hit_sl:
                    return -d_pct_i - fee_pct, fb, "SL"
                if hit_tp:
                    return d_pct_i - fee_pct, fb, "TP_SWEEP"
            exit_px = float(c_sym[end_b])
            raw_ret = ((exit_px - entry_px) / entry_px * 100.0) * s_int
            return raw_ret - fee_pct, end_b, "TIME_4H"

        if bar_i > busy_naive.get(sym_i, -1):
            net_pct, ex_b, reason = _sim_1to1()
            busy_naive[sym_i] = ex_b
            trades_naive.append({"net_pct": net_pct, "r_net": net_pct / d_pct_i, "reason": reason, "bars": ex_b - bar_i})

        p4_v = p4_oos_map[idx_g]
        res_v = res4_oos_map[idx_g]
        dir_align = (X[idx_g, col_idx["approach_vel_4b"]] > 0.0) and (X[idx_g, col_idx["mag_pull_asym"]] > 0.0)

        if res_v >= res_q80_val and p4_v >= p4_med_val and dir_align and bar_i > busy_ignited.get(sym_i, -1):
            net_pct, ex_b, reason = _sim_1to1()
            busy_ignited[sym_i] = ex_b
            trades_ignited.append({"net_pct": net_pct, "r_net": net_pct / d_pct_i, "reason": reason, "bars": ex_b - bar_i})

        if res_v <= res_q20_val and bar_i > busy_dormant.get(sym_i, -1):
            net_pct, ex_b, reason = _sim_1to1()
            busy_dormant[sym_i] = ex_b
            trades_dormant.append({"net_pct": net_pct, "r_net": net_pct / d_pct_i, "reason": reason, "bars": ex_b - bar_i})

    def _summarize_strat(t_list: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not t_list:
            return {"n_trades": 0}
        rs = np.array([t["r_net"] for t in t_list], dtype=np.float64)
        wins = rs > 0
        tp_hits = sum(1 for t in t_list if t["reason"] == "TP_SWEEP")
        pos_sum = float(np.sum(rs[rs > 0]))
        neg_sum = float(np.abs(np.sum(rs[rs < 0])))
        t_stat = float(np.mean(rs) / (np.std(rs, ddof=1) / math.sqrt(len(rs)))) if len(rs) > 2 and np.std(rs) > 0 else 0.0
        p_val = float(1.0 - stats.t.cdf(t_stat, df=max(1, len(rs) - 1)))
        return {
            "n_trades": len(t_list),
            "win_rate_pct": round(float(np.mean(wins)) * 100.0, 2),
            "tp_sweep_hit_pct": round(tp_hits / len(t_list) * 100.0, 2),
            "avg_bars_to_resolution": round(float(np.mean([t["bars"] for t in t_list])), 2),
            "mean_net_r": round(float(np.mean(rs)), 4),
            "total_net_r": round(float(np.sum(rs)), 2),
            "profit_factor": round(pos_sum / max(neg_sum, 1e-6), 2),
            "t_stat": round(t_stat, 2),
            "p_value_one_sided": round(p_val, 5),
        }

    strat_naive_sum = _summarize_strat(trades_naive)
    strat_ignited_sum = _summarize_strat(trades_ignited)
    strat_dormant_sum = _summarize_strat(trades_dormant)

    # Playbook C: Adverse Stop-Run / Market-Maker Quote Defense!
    # Suppose a trader places stops or passive quotes near a wall (1.0 - 3.0 sigma away).
    # How often do they get run over in the next 1 hour during RED-ALERT Hazard (Top 10% P_1h) vs GREEN-SAFE (Bottom 50% P_1h)?
    near_m = (X[is_oos, col_idx["b_sigma"]] >= 1.0) & (X[is_oos, col_idx["b_sigma"]] <= 3.5)
    p1_near = oos_preds_by_h["1h"][near_m]
    y1_near = y_1h_all[is_oos][near_m]
    red_q90 = np.quantile(p1_near, 0.90)
    green_q50 = np.quantile(p1_near, 0.50)
    stop_run_red = float(np.mean(y1_near[p1_near >= red_q90]))
    stop_run_base = float(np.mean(y1_near))
    stop_run_green = float(np.mean(y1_near[p1_near <= green_q50]))

    print(f"  [Unfiltered Magnet Baseline ] {strat_naive_sum}")
    print(f"  [Ignited Hazard Magnet Pull ] {strat_ignited_sum}")
    print(f"  [Dormant Hazard Wall Fade   ] {strat_dormant_sum}")
    print(f"  [Stop-Run Defense (1.0-3.5s)] 1h Run-Over Rate: RED-Alert={stop_run_red*100:.1f}% vs Base={stop_run_base*100:.1f}% vs GREEN-Safe={stop_run_green*100:.1f}% ({stop_run_red/max(stop_run_green,1e-6):.2f}x)")

    # Save portable inference bundle for live :3057 terminal (`/api/liq/sweep-timing`)!
    bundle_path = MODEL_DIR / "sweep_hazard_v1.pkl"
    with open(bundle_path, "wb") as fh:
        pickle.dump(
            {
                "version": "2.0",
                "feature_names": FEATURE_NAMES,
                "hourly_smr_train": hourly_smr_train,
                "hazard_models": saved_models,
                "dual_clf": clf_dual,
                "cascade_booster": bst_casc,
                "val_thresholds": {
                    "res_q80_val": res_q80_val,
                    "res_q20_val": res_q20_val,
                    "p4_med_val": p4_med_val,
                },
            },
            fh,
        )

    summary = {
        "metadata": {
            "universe": list(SYMBOLS),
            "span_utc": "2026-06-01 00:00 UTC -> 2026-11-29 23:45 UTC (182 Days / 104,832 15m Bars)",
            "splits": {
                "train": "2026-06-01 -> 2026-09-30",
                "val": "2026-10-01 -> 2026-10-31",
                "oos_holdout": "2026-11-01 -> 2026-11-28 (with 24h right-censoring lookahead guard)",
            },
            "total_wall_snapshots": int(len(ts_arr)),
            "train_snapshots": int(np.sum(is_train)),
            "val_snapshots": int(np.sum(is_val)),
            "oos_snapshots": int(np.sum(is_oos)),
            "zero_lookahead_truncation_proof": {
                "max_feature_abs_diff": max_feat_diff,
                "max_wall_px_abs_diff": max_wall_diff,
                "status": "PASS_EXACT_ZERO_LEAKAGE",
            },
            "runtime_sec": round(time.time() - t_start, 1),
        },
        "pillar1_brownian_physics_vs_empirical": physics_vs_emp,
        "pillar2_utc_hourly_hazard_clock": hourly_table_full,
        "pillar3_distance_controlled_microstructure_drivers": forensic_drivers,
        "pillar3b_cross_asset_btc_contagion": contagion_study,
        "pillar4_oos_predictive_models": {
            "multi_horizon_hazard": horizon_oos_metrics,
            "survival_eta_concordance": {
                "c_index_raw_distance": round(c_idx_dist, 4),
                "c_index_vol_adjusted_b_sigma": round(c_idx_bsig, 4),
                "c_index_inverted_survival_p50": round(c_idx_eta50, 4),
                "c_index_blended_forensic_hazard": round(c_idx_haz, 4),
                "conditional_24h_eta_mae_hours": round(cond_eta_mae, 2),
                "empirical_below_p25_rate_pct": round(emp_below_p25 * 100.0, 2),
                "median_uncensored_actual_hit_hours": round(float(np.median(actual_h_swept)), 2),
            },
            "dual_wall_first_passage_race": {
                "oos_races_n": int(np.sum(d_oo)),
                "martingale_exit_roc_auc": round(dual_auc_mart, 4),
                "competing_risk_ml_roc_auc": round(dual_auc_ml, 4),
                "martingale_accuracy_pct": round(dual_acc_mart * 100.0, 2),
                "competing_risk_ml_accuracy_pct": round(dual_acc_ml * 100.0, 2),
                "martingale_brier": round(dual_brier_mart, 4),
                "competing_risk_ml_brier": round(dual_brier_ml, 4),
                "equidistant_walls_40_60_n": int(np.sum(eq_mask)),
                "equidistant_martingale_auc": round(eq_auc_mart, 4),
                "equidistant_competing_risk_ml_auc": round(eq_auc_ml, 4),
                "equidistant_martingale_acc_pct": round(eq_acc_mart * 100.0, 2),
                "equidistant_competing_risk_ml_acc_pct": round(eq_acc_ml * 100.0, 2),
                "equidistant_high_conviction_accuracy_pct": round(eq_hc_acc * 100.0, 2),
            },
            "post_sweep_cascade_vs_reversal": {
                "oos_swept_4h_n": int(np.sum(valid_c_oo)),
                "oos_base_cascade_rate_pct": round(casc_base_oos * 100.0, 2),
                "oos_base_reversal_rate_pct": round((1.0 - casc_base_oos) * 100.0, 2),
                "pre_sweep_cascade_roc_auc": round(casc_auc_oos, 4),
            },
        },
        "pillar5_oos_monetization_and_defense": {
            "unfiltered_naive_magnet_baseline_7_5bps": strat_naive_sum,
            "ignited_hazard_magnet_pull_7_5bps": strat_ignited_sum,
            "dormant_hazard_wall_cohort_7_5bps": strat_dormant_sum,
            "stop_run_and_mm_quote_defense_1_0_to_3_5_sigma": {
                "red_alert_top10_1h_sweep_pct": round(stop_run_red * 100.0, 2),
                "unconditional_base_1h_sweep_pct": round(stop_run_base * 100.0, 2),
                "green_safe_bot50_1h_sweep_pct": round(stop_run_green * 100.0, 2),
                "red_vs_green_hazard_multiple": round(stop_run_red / max(stop_run_green, 1e-6), 2),
            },
        },
    }

    json_out = REPORT_DIR / "sweep_timing_forensic_summary.json"
    json_out.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"\n[Done] Wrote full forensic summary -> {json_out} & model bundle -> {bundle_path} in {time.time() - t_start:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_forensic_suite())
