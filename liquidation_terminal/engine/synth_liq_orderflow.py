"""Orderflow-Driven Synthetic CoinGlass Aggregated Liquidation Equation & ML Synthesizer.

Reconstructs CoinGlass Legend `#aggregated_liq_kline` (`long_liq_usd`, `short_liq_usd`)
from causal multi-layer orderflow telemetry without lookahead:
  1. 1m Sequential Microstructure (`intra_mdd`/`intra_mru`, 1m directional impulse,
     peak 1m shock candle, taker excess shock, and peak 1m trade count).
  2. Intrabar & 5m Open Interest Flushes (`oi_h - oi_l`, directional 5m `-dOI` drops,
     resting `OI_{t-1} * shock` exposure).
  3. Endogenous Causal Leverage Liquidation Pool (`build_causal_leverage_pool`) at
     [100x, 50x, 25x, 12x] tiers with turnover-adaptive decay, plus ATR-normalized sweep.
  4. Optional Binance local `agg_footprint` ladder concentration (`maxRowS/B`, imbalance)
     and pre-bar crowding (`fr_o`, `top_ls`, `global_ls`) with graceful fallback when
     any auxiliary stream is absent.

Outputs both:
  - Explicit Closed-Form Analytical Structural Equation (`predict_closed_form_equation`), and
  - Zero-Inflation Hurdle + Residual Physics GBDT Ensemble (`predict_orderflow_liquidations`)
    with optional Multi-Resolution Bottom-Up Conservation (`reconcile_multiresolution_predictions`).
"""
from __future__ import annotations

import argparse
import json
import math
import pickle
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from . import LGB_PREDICT_LOCK
import pandas as pd
from scipy.optimize import minimize, minimize_scalar
from scipy.stats import spearmanr
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

try:
    import lightgbm as lgb
except Exception:  # pragma: no cover - optional fallback when lightgbm absent
    lgb = None

try:
    from catboost import CatBoostRegressor
except Exception:  # pragma: no cover - optional fallback when catboost absent
    CatBoostRegressor = None

PKG_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PKG_ROOT.parent
DEFAULT_ORDERFLOW_MODEL_PATH = PKG_ROOT / "models" / "synth_liq_orderflow_eth.pkl"
S_REF_USD = 10_000.0
CAP_LOG_OFFSET = 1.0

EQ_FEATURE_NAMES: tuple[str, ...] = (
    "log_Impulse1m",   # log1p(sum_1m(qvol * dn) / 1e4)
    "log_Peak1m",      # log1p(max_1m(qvol * dn) / 1e4)
    "log_TakerImb",    # log1p(sum_1m(max(0, +/- (2*tbv - qvol)) * dn) / 1e4)
    "log_OIFlush",     # log1p(dir_weighted(max(oi_h, oi_prev) - oi_l) / 1e4)
    "log_OIxShock",    # log1p(oi_prev * max(wick_shock, intra_mdd) / 1e4)
    "log_CausalPool",  # log1p(swept causal 4-tier leverage pool / 1e4)
    "tanh_ShockATR",   # tanh(intra_mdd / (3 * atr14))
    "tanh_SweepATR",   # tanh(sweep_depth_24 / (3 * atr14))
)

ALGO_EXTRA_FEATURE_NAMES: tuple[str, ...] = (
    "log_QVolShock",   # log1p(qvol * intra_shock / 1e4)
    "log_OI5mFlush",   # log1p(dir_5m_oi_flush / 1e4)
    "log_OIC2CDrop",   # log1p(max(0, oi_prev - oi_c) * dir_flag / 1e4)
    "log_TakerExc",    # log1p(total directional taker excess / 1e4)
    "log_MaxCnt1m",    # log1p(max_1m_trade_count / 1e3)
    "log_ATR14Pct",    # log1p(atr14 * 100)
    "tanh_VolSurge",   # tanh(log1p(qvol / rolling_qvol_24) / 2)
    "fr_Crowding",     # signed tanh(100 * fr_prev)
    "ls_Crowding",     # signed tanh((global_ls_prev - 2.0) * 0.5)
    "log_TFHours",     # log1p(tf_sec / 3600)
    "log_FPMaxRow",    # log1p(footprint_max_row_usd / 1e4)
    "log_FPImbUSD",    # log1p(footprint_3x_imb_usd / 1e4)
)

ALL_FEATURE_NAMES: tuple[str, ...] = EQ_FEATURE_NAMES + ALGO_EXTRA_FEATURE_NAMES
MV_EQ_EXTRA_NAMES: tuple[str, ...] = ("log_AltOIFlush", "log_AltQVolShock", "log_AltOIExposure")
MV_ML_EXTRA_NAMES: tuple[str, ...] = (
    "log_BybitOIFlush", "log_OKXOIFlush", "log_GateOIFlush",
    "log_AltOIDrop", "mv_ExtraWickPct", "mv_VolShare",
)
MV_ALL_FEATURE_NAMES: tuple[str, ...] = ALL_FEATURE_NAMES + MV_EQ_EXTRA_NAMES + MV_ML_EXTRA_NAMES
TF_SECONDS: dict[str, int] = {"m5": 300, "m15": 900, "h1": 3600, "h4": 14400, "d1": 86400}


def _finite_arr(values: Any, fallback: np.ndarray | float = 0.0) -> np.ndarray:
    arr = np.asarray(values, dtype=np.float64)
    fb = np.asarray(fallback, dtype=np.float64)
    return np.where(np.isfinite(arr), arr, fb)


def build_causal_leverage_pool(
    o: np.ndarray,
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    qvol: np.ndarray,
    oi_usd: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Simulate causal resting leverage liquidation pools across [100x, 50x, 25x, 12x].

    Strictly causal: at bar `i`, reads pool clusters swept between `c[i-1]` and
    `l[i]` / `h[i]` BEFORE applying turnover depletion and inserting new leverage
    clusters seeded from bar `i` volume and positive OI growth.
    """
    n = len(c)
    sim_l = np.zeros(n, dtype=np.float64)
    sim_s = np.zeros(n, dtype=np.float64)
    if n == 0:
        return sim_l, sim_s

    raw_c = _finite_arr(c, 1.0)
    raw_l = _finite_arr(l, raw_c)
    min_pos_px = float(np.min(np.where(raw_l > 0.0, raw_l, 1.0)))
    # Preserve exact [1.0, 500_000.0] log grid for >= $1 assets while supporting sub-$1 alts cleanly
    px_floor = 1.0 if min_pos_px >= 1.0 else max(min_pos_px * 0.25, 1e-8)
    lo_b = math.log(px_floor)
    hi_b = math.log(500_000.0) if px_floor >= 1.0 else math.log(max(float(np.max(raw_c)) * 8.0, px_floor * 500_000.0))
    n_bins = 1600
    step_b = (hi_b - lo_b) / n_bins
    inv_step_b = 1.0 / step_b
    pool_l = np.zeros(n_bins, dtype=np.float64)
    pool_s = np.zeros(n_bins, dtype=np.float64)

    c_safe = np.maximum(raw_c, px_floor)
    h_safe = np.maximum(_finite_arr(h, c_safe), c_safe)
    l_safe = np.clip(raw_l, px_floor, h_safe)
    o_safe = np.maximum(_finite_arr(o, c_safe), px_floor)
    qv_safe = np.maximum(_finite_arr(qvol, 0.0), 0.0)
    oi_safe = np.maximum(_finite_arr(oi_usd, qv_safe * 5.0), 1.0)

    # Vectorize log-bin indexing, turnover decay, and leverage-tier seed values outside the causal loop
    pc_arr = np.empty(n, dtype=np.float64)
    pc_arr[0] = o_safe[0]
    if n > 1:
        pc_arr[1:] = c_safe[:-1]
    il_arr = np.clip(((np.log(l_safe) - lo_b) * inv_step_b).astype(np.int64), 0, n_bins - 1)
    ih_arr = np.clip(((np.log(h_safe) - lo_b) * inv_step_b).astype(np.int64), 0, n_bins - 1)
    ipc_arr = np.clip(((np.log(pc_arr) - lo_b) * inv_step_b).astype(np.int64), 0, n_bins - 1)
    decay_arr = np.clip(np.exp(-0.35 * qv_safe / np.maximum(oi_safe, 1.0)), 0.75, 0.997)
    doi_pos_arr = np.zeros(n, dtype=np.float64)
    if n > 1:
        doi_pos_arr[1:] = np.maximum(0.0, oi_safe[1:] - oi_safe[:-1])
    add_arr = 0.015 * qv_safe + 0.45 * doi_pos_arr

    tier_w = (0.12, 0.25, 0.35, 0.28)
    tier_d = (0.0085, 0.0175, 0.0360, 0.0780)
    bl_tiers = [
        np.clip(((np.log(np.maximum(c_safe * (1.0 - dist), px_floor)) - lo_b) * inv_step_b).astype(np.int64), 0, n_bins - 1)
        for dist in tier_d
    ]
    bs_tiers = [
        np.clip(((np.log(np.maximum(c_safe * (1.0 + dist), px_floor)) - lo_b) * inv_step_b).astype(np.int64), 0, n_bins - 1)
        for dist in tier_d
    ]

    for i in range(n):
        il = int(il_arr[i])
        ih = int(ih_arr[i])
        ipc = int(ipc_arr[i])

        if il <= ipc:
            sim_l[i] = float(pool_l[il : ipc + 1].sum())
            pool_l[il : ipc + 1] *= 0.10
        if ih >= ipc:
            sim_s[i] = float(pool_s[ipc : ih + 1].sum())
            pool_s[ipc : ih + 1] *= 0.10

        decay = float(decay_arr[i])
        pool_l *= decay
        pool_s *= decay
        add_val = float(add_arr[i])
        if add_val > 0.0:
            for ti, w in enumerate(tier_w):
                vw = add_val * w
                pool_l[bl_tiers[ti][i]] += vw
                pool_s[bs_tiers[ti][i]] += vw

    return sim_l, sim_s


def _compute_intra_mdd_mru(
    ts_arr: np.ndarray,
    tf_sec: int,
    k1_sub: pd.DataFrame,
) -> tuple[np.ndarray, np.ndarray]:
    if len(k1_sub) == 0:
        z = np.zeros(len(ts_arr), dtype=np.float64)
        return z, z
    bkt = (k1_sub["bar_1m"].to_numpy(dtype=np.int64) // tf_sec) * tf_sec
    hi = k1_sub["high"].to_numpy(dtype=np.float64)
    lo = k1_sub["low"].to_numpy(dtype=np.float64)
    order = np.argsort(bkt, kind="mergesort")
    bkt_s, hi_s, lo_s = bkt[order], hi[order], lo[order]
    chg = np.flatnonzero(np.diff(bkt_s, prepend=-1))
    ends = np.append(chg[1:], len(bkt_s))
    mdd_map: dict[int, float] = {}
    mru_map: dict[int, float] = {}
    for s_i, e_i in zip(chg, ends):
        hs = hi_s[s_i:e_i]
        ls = lo_s[s_i:e_i]
        rmax = np.maximum.accumulate(hs)
        rmin = np.minimum.accumulate(ls)
        t_key = int(bkt_s[s_i])
        mdd_map[t_key] = float(np.max((rmax - ls) / np.maximum(rmax, 1e-9)))
        mru_map[t_key] = float(np.max((hs - rmin) / np.maximum(rmin, 1e-9)))
    mdd = np.array([mdd_map.get(int(t), 0.0) for t in ts_arr], dtype=np.float64)
    mru = np.array([mru_map.get(int(t), 0.0) for t in ts_arr], dtype=np.float64)
    return mdd, mru


def compute_orderflow_liq_features(
    bars_df: pd.DataFrame | Sequence[Mapping[str, Any]],
    tf_sec: int,
    k1_df: pd.DataFrame | None = None,
    metrics_5m_df: pd.DataFrame | None = None,
    footprint_df: pd.DataFrame | None = None,
    oi_is_coin: bool = False,
) -> dict[str, np.ndarray]:
    """Compute strictly causal Long (`X_ml_l`, `X_eq_l`) & Short (`X_ml_s`, `X_eq_s`) feature matrices.

    All rolling windows, Open Interest priors, L/S ratios, funding priors, and
    Simulated Leverage Pools are strictly causal (`t-1` before `t` sweeps).
    Missing auxiliary tables degrade cleanly to target-bar OHLCV + TBV priors.
    """
    df = pd.DataFrame(bars_df).copy() if not isinstance(bars_df, pd.DataFrame) else bars_df.copy()
    if len(df) == 0:
        empty_eq = np.zeros((0, len(EQ_FEATURE_NAMES)), dtype=np.float64)
        empty_ml = np.zeros((0, len(ALL_FEATURE_NAMES)), dtype=np.float64)
        return {"X_eq_l": empty_eq, "X_eq_s": empty_eq, "X_ml_l": empty_ml, "X_ml_s": empty_ml}

    col_alias = {"open": "o", "high": "h", "low": "l", "close": "c", "time": "ts"}
    for src, dst in col_alias.items():
        if dst not in df.columns and src in df.columns:
            df[dst] = df[src]
    df = df.sort_values("ts").reset_index(drop=True)
    ts_arr = df["ts"].to_numpy(dtype=np.int64)
    o = np.maximum(df["o"].to_numpy(dtype=np.float64), 1e-9)
    h = np.maximum(df["h"].to_numpy(dtype=np.float64), o)
    l = np.clip(df["l"].to_numpy(dtype=np.float64), 1e-9, h)
    c = np.clip(df["c"].to_numpy(dtype=np.float64), l, h)

    if "qvol" in df.columns:
        qv = np.maximum(_finite_arr(df["qvol"], 0.0), 0.0)
    elif "vol" in df.columns:
        qv = np.maximum(_finite_arr(df["vol"], 0.0) * c, 0.0)
    else:
        qv = np.zeros(len(df), dtype=np.float64)

    # 1. Open Interest Normalization (graceful fallback if OI missing or zero)
    raw_oi = df["oi_c"].to_numpy(dtype=np.float64) if "oi_c" in df.columns else (
        df["oi"].to_numpy(dtype=np.float64) if "oi" in df.columns else (
            df["oi_coin"].to_numpy(dtype=np.float64) if "oi_coin" in df.columns else np.full(len(df), np.nan)
        )
    )
    if oi_is_coin:
        raw_oi = raw_oi * c
    oi_ser = pd.Series(raw_oi).where(lambda s: np.isfinite(s) & (s > 0.0)).ffill()
    oi_c = _finite_arr(oi_ser.to_numpy(dtype=np.float64), np.maximum(qv * 5.0, 1.0))
    oi_c = np.where(oi_c > 0.0, oi_c, np.maximum(qv * 5.0, 1.0))
    oi_prev_seed = pd.Series(oi_c).shift(1).to_numpy(dtype=np.float64, copy=True)
    if len(oi_prev_seed) > 0:
        oi_prev_seed[0] = oi_c[0]
    oi_o = _finite_arr(df["oi_o"].to_numpy(dtype=np.float64) if "oi_o" in df.columns else np.full(len(df), np.nan),
                       oi_prev_seed)
    oi_h = _finite_arr(df["oi_h"].to_numpy(dtype=np.float64) if "oi_h" in df.columns else np.full(len(df), np.nan),
                       np.maximum(oi_o, oi_c))
    oi_l = _finite_arr(df["oi_l"].to_numpy(dtype=np.float64) if "oi_l" in df.columns else np.full(len(df), np.nan),
                       np.minimum(oi_o, oi_c))
    oi_prev = oi_prev_seed.copy()

    dn = np.maximum(0.0, o - l) / o
    up = np.maximum(0.0, h - o) / o
    tbv_q = (
        np.clip(_finite_arr(df["tbv"].to_numpy(dtype=np.float64) * c, qv * 0.5), 0.0, qv)
        if "tbv" in df.columns
        else (
            np.clip(_finite_arr(df["tbv_qvol"].to_numpy(dtype=np.float64), qv * 0.5), 0.0, qv)
            if "tbv_qvol" in df.columns
            else qv * 0.5
        )
    )
    bar_sell_exc = np.maximum(0.0, qv - 2.0 * tbv_q)
    bar_buy_exc = np.maximum(0.0, 2.0 * tbv_q - qv)

    # 2. 1m Sequential Microstructure Aggregation (with direct OHLCV+TBV fallback)
    if k1_df is not None and len(k1_df) > 0:
        tmin, tmax = int(ts_arr[0]), int(ts_arr[-1]) + tf_sec
        ks = k1_df[(k1_df["bar_1m"] >= tmin) & (k1_df["bar_1m"] < tmax)].copy()
        if len(ks) > 0:
            ks["bkt"] = (ks["bar_1m"].to_numpy(dtype=np.int64) // tf_sec) * tf_sec
            ko = np.maximum(ks["open"].to_numpy(dtype=np.float64), 1e-9)
            kh = np.maximum(ks["high"].to_numpy(dtype=np.float64), ko)
            kl = np.clip(ks["low"].to_numpy(dtype=np.float64), 1e-9, kh)
            kc = np.clip(ks["close"].to_numpy(dtype=np.float64), kl, kh)
            kqv = np.maximum(ks["volume"].to_numpy(dtype=np.float64) * kc, 0.0)
            ktq = np.clip(ks["taker_buy_vol"].to_numpy(dtype=np.float64) * kc, 0.0, kqv) if "taker_buy_vol" in ks.columns else kqv * 0.5
            kdn = np.maximum(0.0, ko - kl) / ko
            kup = np.maximum(0.0, kh - ko) / ko
            kse = np.maximum(0.0, kqv - 2.0 * ktq)
            kbe = np.maximum(0.0, 2.0 * ktq - kqv)
            ks["dn_qv"] = kqv * kdn
            ks["up_qv"] = kqv * kup
            ks["sell_exc"] = kse
            ks["buy_exc"] = kbe
            ks["sell_dn"] = kse * kdn
            ks["buy_up"] = kbe * kup
            ks["cnt"] = ks["count"].to_numpy(dtype=np.float64) if "count" in ks.columns else 0.0
            g1 = ks.groupby("bkt", as_index=False).agg(
                dn_qv_1m=("dn_qv", "sum"),
                up_qv_1m=("up_qv", "sum"),
                max_dn_qv=("dn_qv", "max"),
                max_up_qv=("up_qv", "max"),
                sell_exc_1m=("sell_exc", "sum"),
                buy_exc_1m=("buy_exc", "sum"),
                sell_dn_1m=("sell_dn", "sum"),
                buy_up_1m=("buy_up", "sum"),
                max_cnt=("cnt", "max"),
            ).rename(columns={"bkt": "ts"})
            mdd_1m, mru_1m = _compute_intra_mdd_mru(ts_arr, tf_sec, ks)
            tmp = pd.DataFrame({"ts": ts_arr}).merge(g1, on="ts", how="left")
            mdd = np.maximum(dn, mdd_1m)
            mru = np.maximum(up, mru_1m)
            dn_qv1 = _finite_arr(tmp["dn_qv_1m"], qv * dn)
            up_qv1 = _finite_arr(tmp["up_qv_1m"], qv * up)
            max_dn1 = _finite_arr(tmp["max_dn_qv"], qv * dn * 0.25)
            max_up1 = _finite_arr(tmp["max_up_qv"], qv * up * 0.25)
            sell_exc = _finite_arr(tmp["sell_exc_1m"], bar_sell_exc)
            buy_exc = _finite_arr(tmp["buy_exc_1m"], bar_buy_exc)
            sell_dn1 = _finite_arr(tmp["sell_dn_1m"], bar_sell_exc * dn)
            buy_up1 = _finite_arr(tmp["buy_up_1m"], bar_buy_exc * up)
            max_cnt1 = _finite_arr(tmp["max_cnt"], 0.0)
        else:
            mdd, mru = dn, up
            dn_qv1, up_qv1 = qv * dn, qv * up
            max_dn1, max_up1 = qv * dn * 0.25, qv * up * 0.25
            sell_exc, buy_exc = bar_sell_exc, bar_buy_exc
            sell_dn1, buy_up1 = bar_sell_exc * dn, bar_buy_exc * up
            max_cnt1 = np.zeros(len(df), dtype=np.float64)
    else:
        mdd, mru = dn, up
        dn_qv1, up_qv1 = qv * dn, qv * up
        max_dn1, max_up1 = qv * dn * 0.25, qv * up * 0.25
        sell_exc, buy_exc = bar_sell_exc, bar_buy_exc
        sell_dn1, buy_up1 = bar_sell_exc * dn, bar_buy_exc * up
        max_cnt1 = np.zeros(len(df), dtype=np.float64)

    # 3. Causal 5m OI Flushes & Pre-Bar Long/Short Crowding
    oi_intra = np.maximum(0.0, np.maximum(oi_h, oi_prev) - oi_l)
    oi_c2c = np.maximum(0.0, oi_prev - oi_c)
    oi5_dn = oi_intra * (dn / np.maximum(dn + up, 1e-9))
    oi5_up = oi_intra * (up / np.maximum(dn + up, 1e-9))
    glob_ls = np.zeros(len(df), dtype=np.float64)

    if metrics_5m_df is not None and len(metrics_5m_df) > 0:
        ms_full = metrics_5m_df.sort_values("ts").reset_index(drop=True).copy()
        if k1_df is not None and len(k1_df) > 0:
            ks5 = k1_df[(k1_df["bar_1m"] >= int(ts_arr[0]) - 600) & (k1_df["bar_1m"] < int(ts_arr[-1]) + tf_sec)].copy()
            if len(ks5) > 0:
                ks5["ts5"] = (ks5["bar_1m"].to_numpy(dtype=np.int64) // 300) * 300
                g5 = ks5.groupby("ts5", as_index=False).agg(o5=("open", "first"), h5=("high", "max"), l5=("low", "min"), c5=("close", "last")).rename(columns={"ts5": "ts"})
                ms_full = ms_full.merge(g5, on="ts", how="left")
                ret5 = (ms_full["c5"] - ms_full["o5"]) / np.maximum(ms_full["o5"], 1e-9)
                dn5 = np.maximum(0.0, ms_full["o5"] - ms_full["l5"]) / np.maximum(ms_full["o5"], 1e-9)
                up5 = np.maximum(0.0, ms_full["h5"] - ms_full["o5"]) / np.maximum(ms_full["o5"], 1e-9)
                w_dn5 = np.where(np.isfinite(dn5 + up5) & ((dn5 + up5) > 1e-9), dn5 / np.maximum(dn5 + up5, 1e-9), 0.5)
                doi_drop = np.maximum(0.0, -ms_full["oi_usd"].diff().fillna(0.0).to_numpy(dtype=np.float64))
                ms_full["oi_dn_flush"] = doi_drop * np.where(np.isfinite(ret5) & (ret5 < 0), 1.0, np.where(np.isfinite(ret5) & (ret5 > 0), 0.0, w_dn5))
                ms_full["oi_up_flush"] = doi_drop * np.where(np.isfinite(ret5) & (ret5 > 0), 1.0, np.where(np.isfinite(ret5) & (ret5 < 0), 0.0, 1.0 - w_dn5))
                ms_win = ms_full[(ms_full["ts"] >= int(ts_arr[0])) & (ms_full["ts"] < int(ts_arr[-1]) + tf_sec)].copy()
                if len(ms_win) > 0:
                    ms_win["bkt"] = (ms_win["ts"].to_numpy(dtype=np.int64) // tf_sec) * tf_sec
                    gm = ms_win.groupby("bkt", as_index=False).agg(oi5_dn=("oi_dn_flush", "sum"), oi5_up=("oi_up_flush", "sum")).rename(columns={"bkt": "ts"})
                    tmp_m = pd.DataFrame({"ts": ts_arr}).merge(gm, on="ts", how="left")
                    oi5_dn = _finite_arr(tmp_m["oi5_dn"], oi5_dn)
                    oi5_up = _finite_arr(tmp_m["oi5_up"], oi5_up)
        if "global_ls" in ms_full.columns:
            ms_prev = ms_full[["ts", "global_ls"]].dropna().sort_values("ts")
            if len(ms_prev) > 0:
                left_ts = pd.DataFrame({"ts_prev": ts_arr - 300})
                joined_ls = pd.merge_asof(left_ts, ms_prev, left_on="ts_prev", right_on="ts", direction="backward", tolerance=7200)
                glob_ls = np.tanh((_finite_arr(joined_ls["global_ls"], 2.0) - 2.0) * 0.5)

    # 4. Optional Binance Footprint Ladder Concentration (zero lookahead within bar)
    fp_max_s = np.zeros(len(df), dtype=np.float64)
    fp_max_b = np.zeros(len(df), dtype=np.float64)
    fp_imb_s = np.zeros(len(df), dtype=np.float64)
    fp_imb_b = np.zeros(len(df), dtype=np.float64)
    if footprint_df is not None and len(footprint_df) > 0:
        fp = footprint_df
        ts_col = "ts" if "ts" in fp.columns else "bar_1m"
        f_ts = fp[ts_col].to_numpy(dtype=np.int64)
        mask = (f_ts >= int(ts_arr[0])) & (f_ts < int(ts_arr[-1]) + tf_sec)
        if mask.any():
            fsub = fp.loc[mask].copy()
            fsub["bkt"] = (f_ts[mask] // tf_sec) * tf_sec
            b_col = "buy_usd" if "buy_usd" in fsub.columns else "bUsd"
            s_col = "sell_usd" if "sell_usd" in fsub.columns else "sUsd"
            fsub["s_imb"] = np.where(fsub[s_col] >= 3.0 * np.maximum(fsub[b_col], 1.0), fsub[s_col], 0.0)
            fsub["b_imb"] = np.where(fsub[b_col] >= 3.0 * np.maximum(fsub[s_col], 1.0), fsub[b_col], 0.0)
            gfp = fsub.groupby("bkt", as_index=False).agg(
                max_s=(s_col, "max"), max_b=(b_col, "max"), imb_s=("s_imb", "sum"), imb_b=("b_imb", "sum")
            ).rename(columns={"bkt": "ts"})
            tmp_f = pd.DataFrame({"ts": ts_arr}).merge(gfp, on="ts", how="left")
            fp_max_s = _finite_arr(tmp_f["max_s"], 0.0)
            fp_max_b = _finite_arr(tmp_f["max_b"], 0.0)
            fp_imb_s = _finite_arr(tmp_f["imb_s"], 0.0)
            fp_imb_b = _finite_arr(tmp_f["imb_b"], 0.0)

    # 5. Causal Volatility, Sweep Depth, Funding Prior & Causal Leverage Pool (zero backward fill)
    rng_rel = (h - l) / o
    atr = pd.Series(rng_rel).shift(1).rolling(14, min_periods=1).mean().to_numpy(dtype=np.float64, copy=True)
    avg_qv = pd.Series(qv).shift(1).rolling(24, min_periods=1).mean().to_numpy(dtype=np.float64, copy=True)
    prev_lo24 = pd.Series(l).shift(1).rolling(24, min_periods=1).min().to_numpy(dtype=np.float64, copy=True)
    prev_hi24 = pd.Series(h).shift(1).rolling(24, min_periods=1).max().to_numpy(dtype=np.float64, copy=True)
    if len(df) > 0:
        atr[0] = rng_rel[0]
        avg_qv[0] = qv[0]
        prev_lo24[0] = l[0]
        prev_hi24[0] = h[0]
    vol_surge = np.tanh(np.log1p(qv / np.maximum(avg_qv, 1.0)) / 2.0)
    swp_dn = np.maximum(0.0, prev_lo24 - l) / o
    swp_up = np.maximum(0.0, h - prev_hi24) / o
    fr_raw = df["fr_o"].to_numpy(dtype=np.float64) if "fr_o" in df.columns else (
        pd.Series(df["fr"]).shift(1).fillna(0.0).to_numpy(dtype=np.float64) if "fr" in df.columns else np.zeros(len(df))
    )
    fr_prev = np.tanh(_finite_arr(fr_raw, 0.0) * 100.0)
    sim_l, sim_s = build_causal_leverage_pool(o, h, l, c, qv, oi_c)
    tf_hours_feat = np.full(len(df), math.log1p(tf_sec / 3600.0), dtype=np.float64)

    # 6. Optional Multi-Venue OI & Cross-Venue Wick Streams (Bybit, OKX, Gate)
    has_mv = (
        "bybit_oi_c" in df.columns
        and "okx_oi_c" in df.columns
        and float(df["bybit_oi_c"].notna().mean()) >= 0.50
        and float(df["okx_oi_c"].notna().mean()) >= 0.50
    )

    def _mv_col(col: str, fb: np.ndarray) -> np.ndarray:
        if col not in df.columns:
            return fb
        v = df[col].to_numpy(dtype=np.float64)
        return np.where(np.isfinite(v), v, fb)

    def _oi_venue(pref: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        if f"{pref}_c" not in df.columns:
            z = np.zeros(len(df), dtype=np.float64)
            return z, z, z
        oc = pd.Series(df[f"{pref}_c"].to_numpy(dtype=np.float64)).ffill().fillna(0.0).to_numpy(dtype=np.float64)
        op = pd.Series(oc).shift(1).to_numpy(dtype=np.float64, copy=True)
        if len(op) > 0:
            op[0] = oc[0]
        oh = _mv_col(f"{pref}_h", op)
        ol = _mv_col(f"{pref}_l", oc)
        fl = np.maximum(0.0, np.maximum(oh, op) - ol)
        dr = np.maximum(0.0, op - oc)
        return oc, fl, dr

    mv_l = np.minimum(l, np.minimum(_mv_col("bybit_l", l), _mv_col("okx_l", l)))
    mv_h = np.maximum(h, np.maximum(_mv_col("bybit_h", h), _mv_col("okx_h", h)))
    dn_mv = np.maximum(0.0, o - mv_l) / o
    up_mv = np.maximum(0.0, mv_h - o) / o
    extra_wick_dn = np.maximum(0.0, l - mv_l) / o
    extra_wick_up = np.maximum(0.0, mv_h - h) / o
    by_qv = _mv_col("bybit_qvol", np.zeros(len(df), dtype=np.float64))
    ok_qv = _mv_col("okx_qvol", np.zeros(len(df), dtype=np.float64))
    alt_qv = np.maximum(0.0, by_qv + ok_qv)
    mv_vol_share = alt_qv / np.maximum(qv + alt_qv, 1.0)
    by_c, by_fl, by_dr = _oi_venue("bybit_oi")
    ok_c, ok_fl, ok_dr = _oi_venue("okx_oi")
    gt_c, gt_fl, gt_dr = _oi_venue("gate_oi")
    alt_oi_c = np.maximum(0.0, by_c + ok_c + gt_c)
    alt_fl = by_fl + ok_fl + gt_fl
    alt_dr = by_dr + ok_dr + gt_dr

    def _pack_side(is_long: bool) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        if is_long:
            intrad, q1, pk1, exd, exc, sim_p, swp, oif5 = mdd, dn_qv1, max_dn1, sell_dn1, sell_exc, sim_l, swp_dn, oi5_dn
            dir_f = (dn >= up).astype(np.float64)
            fr_c = np.maximum(0.0, fr_prev) - 0.5 * np.maximum(0.0, -fr_prev)
            ls_c = glob_ls
            fp_pk, fp_im = fp_max_s, fp_imb_s
            mv_sh, ex_w = np.maximum(mdd, dn_mv), extra_wick_dn
            dir_mv = (dn_mv >= up_mv).astype(np.float64)
        else:
            intrad, q1, pk1, exd, exc, sim_p, swp, oif5 = mru, up_qv1, max_up1, buy_up1, buy_exc, sim_s, swp_up, oi5_up
            dir_f = (up >= dn).astype(np.float64)
            fr_c = np.maximum(0.0, -fr_prev) - 0.5 * np.maximum(0.0, fr_prev)
            ls_c = -glob_ls
            fp_pk, fp_im = fp_max_b, fp_imb_b
            mv_sh, ex_w = np.maximum(mru, up_mv), extra_wick_up
            dir_mv = (up_mv >= dn_mv).astype(np.float64)

        X_eq = np.column_stack([
            np.log1p(np.maximum(0.0, q1) / S_REF_USD),
            np.log1p(np.maximum(0.0, pk1) / S_REF_USD),
            np.log1p(np.maximum(0.0, exd) / S_REF_USD),
            np.log1p(np.maximum(0.0, oi_intra * (0.30 + 0.70 * dir_f)) / S_REF_USD),
            np.log1p(np.maximum(0.0, oi_prev * intrad) / S_REF_USD),
            np.log1p(np.maximum(0.0, sim_p) / S_REF_USD),
            np.tanh(intrad / np.maximum(atr, 1e-4) / 3.0),
            np.tanh(swp / np.maximum(atr, 1e-4) / 3.0),
        ])
        X_ml = np.column_stack([
            X_eq,
            np.log1p(np.maximum(0.0, qv * intrad) / S_REF_USD),
            np.log1p(np.maximum(0.0, oif5) / S_REF_USD),
            np.log1p(np.maximum(0.0, oi_c2c * dir_f) / S_REF_USD),
            np.log1p(np.maximum(0.0, exc) / S_REF_USD),
            np.log1p(np.maximum(0.0, max_cnt1) / 1000.0),
            np.log1p(np.maximum(0.0, atr) * 100.0),
            vol_surge,
            fr_c,
            ls_c,
            tf_hours_feat,
            np.log1p(np.maximum(0.0, fp_pk) / S_REF_USD),
            np.log1p(np.maximum(0.0, fp_im) / S_REF_USD),
        ])
        w_mv = 0.25 + 0.75 * dir_mv
        X_eq_mv = np.column_stack([
            X_eq,
            np.log1p(np.maximum(0.0, alt_fl * w_mv) / S_REF_USD),
            np.log1p(np.maximum(0.0, alt_qv * mv_sh) / S_REF_USD),
            np.log1p(np.maximum(0.0, alt_oi_c * mv_sh) / S_REF_USD),
        ])
        X_ml_mv = np.column_stack([
            X_ml,
            np.log1p(np.maximum(0.0, alt_fl * w_mv) / S_REF_USD),
            np.log1p(np.maximum(0.0, alt_qv * mv_sh) / S_REF_USD),
            np.log1p(np.maximum(0.0, alt_oi_c * mv_sh) / S_REF_USD),
            np.log1p(np.maximum(0.0, by_fl * w_mv) / S_REF_USD),
            np.log1p(np.maximum(0.0, ok_fl * w_mv) / S_REF_USD),
            np.log1p(np.maximum(0.0, gt_fl * w_mv) / S_REF_USD),
            np.log1p(np.maximum(0.0, alt_dr * dir_mv) / S_REF_USD),
            np.clip(ex_w * 100.0, 0.0, 20.0),
            mv_vol_share,
        ])
        return (
            np.nan_to_num(X_eq, nan=0.0, posinf=20.0, neginf=0.0),
            np.nan_to_num(X_ml, nan=0.0, posinf=20.0, neginf=-2.0),
            np.nan_to_num(X_eq_mv, nan=0.0, posinf=20.0, neginf=0.0),
            np.nan_to_num(X_ml_mv, nan=0.0, posinf=20.0, neginf=-2.0),
        )

    X_eq_l, X_ml_l, X_eq_mv_l, X_ml_mv_l = _pack_side(True)
    X_eq_s, X_ml_s, X_eq_mv_s, X_ml_mv_s = _pack_side(False)
    return {
        "ts": ts_arr,
        "has_mv": has_mv,
        "X_eq_l": X_eq_l,
        "X_eq_s": X_eq_s,
        "X_ml_l": X_ml_l,
        "X_ml_s": X_ml_s,
        "X_eq_mv_l": X_eq_mv_l,
        "X_eq_mv_s": X_eq_mv_s,
        "X_ml_mv_l": X_ml_mv_l,
        "X_ml_mv_s": X_ml_mv_s,
        "sim_l_swept": sim_l,
        "sim_s_swept": sim_s,
        "intra_mdd": mdd,
        "intra_mru": mru,
    }


def _fit_nonneg_huber_equation(
    X_eq: np.ndarray,
    y_log_scaled: np.ndarray,
    sample_w: np.ndarray,
    l2: float = 15.0,
) -> tuple[float, np.ndarray]:
    """Fit non-negative 8-term orthogonal structural power-law equation via pseudo-Huber loss."""
    def _obj(params: np.ndarray) -> float:
        b0 = params[0]
        w = params[1:]
        resid = (b0 + X_eq @ w) - y_log_scaled
        delta = 1.5
        loss = np.sum(sample_w * (delta * delta) * (np.sqrt(1.0 + (resid / delta) ** 2) - 1.0))
        return float(loss + l2 * np.sum(w * w))

    init = np.zeros(X_eq.shape[1] + 1, dtype=np.float64)
    init[0] = float(np.median(y_log_scaled)) if len(y_log_scaled) else 0.0
    init[1:] = 0.15
    bounds = [(-8.0, 8.0)] + [(0.0, 2.5)] * X_eq.shape[1]
    res = minimize(_obj, init, method="L-BFGS-B", bounds=bounds)
    return float(res.x[0]), np.asarray(res.x[1:], dtype=np.float64)


def predict_closed_form_equation(
    X_eq: np.ndarray,
    eq_params: Mapping[str, Any],
) -> np.ndarray:
    """Evaluate closed-form structural equation: S_r * scale * expm1(clip(gamma*(b0 + X@w), 0, cap))."""
    b0 = float(eq_params["intercept"])
    w = np.asarray(eq_params["weights"], dtype=np.float64)
    gamma = float(eq_params.get("gamma", 1.0))
    scale = float(eq_params.get("scale", 1.0))
    cap = float(eq_params.get("cap_log", 14.0))
    eta = b0 + np.asarray(X_eq, dtype=np.float64) @ w
    return np.expm1(np.clip(gamma * eta, 0.0, cap)) * S_REF_USD * scale


def _fit_side_pipeline(
    X_eq: np.ndarray,
    X_ml: np.ndarray,
    y_usd: np.ndarray,
    tf_name: str,
    i_is: int,
    i_val: int,
    feature_names: Sequence[str] = ALL_FEATURE_NAMES,
) -> dict[str, Any]:
    """Fit EQ + Logistic Hurdle + Residual Physics GBDT strictly on IS+Val (`[:i_val]`)."""
    yt = np.log1p(np.maximum(0.0, y_usd) / S_REF_USD)
    cap_log = float(np.max(yt[:i_val]) + CAP_LOG_OFFSET) if i_val > 0 else 14.0
    if tf_name == "d1":
        w_eq = np.exp(-(i_val - 1 - np.arange(i_val, dtype=np.float64)) / 500.0)
    else:
        w_eq = np.ones(i_val, dtype=np.float64)

    b0, w = _fit_nonneg_huber_equation(X_eq[:i_val], yt[:i_val], w_eq, l2=15.0)
    eta_tr = b0 + X_eq[:i_val] @ w

    val_start = max(i_is, i_val - 250) if tf_name == "d1" else i_is
    val_sl = slice(val_start, i_val)
    yv_cal = y_usd[val_sl]
    etav_cal = b0 + X_eq[val_sl] @ w

    def _val_ratio(raw_val: np.ndarray) -> float:
        return float(np.clip(yv_cal.sum() / max(float(raw_val.sum()), 1.0), 0.35, 3.0))

    def _val_loss(gamma: float) -> float:
        pv = np.expm1(np.clip(gamma * etav_cal, 0.0, cap_log)) * S_REF_USD
        pv = pv * _val_ratio(pv)
        log_err = float(np.mean((np.log1p(pv / S_REF_USD) - np.log1p(yv_cal / S_REF_USD)) ** 2))
        sqrt_err = float(np.mean((np.sqrt(pv) - np.sqrt(yv_cal)) ** 2) / max(float(np.mean(yv_cal)), 1.0))
        return log_err + 0.35 * sqrt_err

    gam = float(minimize_scalar(_val_loss, bounds=(0.75, 1.25), method="bounded").x)
    pv_eq = np.expm1(np.clip(gam * etav_cal, 0.0, cap_log)) * S_REF_USD
    scl_eq = _val_ratio(pv_eq)
    eq_params = {"intercept": b0, "weights": w, "gamma": gam, "scale": scl_eq, "cap_log": cap_log}

    X_ml_df = pd.DataFrame(X_ml, columns=list(feature_names))
    X_ml_tr = X_ml_df.iloc[:i_val]
    X_ml_val = X_ml_df.iloc[val_sl]

    act_y = (y_usd[:i_val] > 1000.0).astype(int)
    clf = make_pipeline(StandardScaler(), LogisticRegression(C=1.0, max_iter=1000)).fit(X_ml_tr, act_y) if 0.02 < float(act_y.mean()) < 0.98 else None
    p_act_v = clf.predict_proba(X_ml_val)[:, 1] if clf is not None else np.ones(len(yv_cal))

    resid_tr = np.clip(yt[:i_val] - eta_tr, -2.5, 2.5)
    w_gb = w_eq * (1.0 + 0.18 * yt[:i_val])
    models: list[tuple[str, float, Any]] = []
    if lgb is not None:
        m_lgb = lgb.LGBMRegressor(
            n_estimators=220, learning_rate=0.035, num_leaves=15, min_child_samples=20,
            reg_lambda=8.0, subsample=0.8, colsample_bytree=0.8, random_state=42, verbose=-1,
        ).fit(X_ml_tr, resid_tr, sample_weight=w_gb)
        models.append(("lgb", 0.35, m_lgb))
    if CatBoostRegressor is not None:
        m_cat = CatBoostRegressor(
            iterations=260, learning_rate=0.04, depth=5, l2_leaf_reg=8.0, random_seed=42, verbose=0,
        ).fit(X_ml_tr, resid_tr, sample_weight=w_gb)
        models.append(("cat", 0.35, m_cat))
    m_hgb = HistGradientBoostingRegressor(
        max_iter=200, learning_rate=0.04, max_depth=4, min_samples_leaf=20, l2_regularization=8.0, random_state=42,
    ).fit(X_ml_tr, resid_tr, sample_weight=w_gb)
    models.append(("hgb", 0.30, m_hgb))

    w_sum = sum(wt for _, wt, _ in models)
    norm_models = [(nm, wt / w_sum, mdl) for nm, wt, mdl in models]
    r_val = sum(wt * mdl.predict(X_ml_val) for _, wt, mdl in norm_models)
    gate_v = np.where(p_act_v < 0.35, p_act_v / 0.35, 1.0)
    usd_v = np.expm1(np.clip(gam * etav_cal + r_val, 0.0, cap_log)) * S_REF_USD * gate_v
    scl_algo = _val_ratio(usd_v)

    return {
        "eq": eq_params,
        "hurdle_clf": clf,
        "resid_models": norm_models,
        "algo_scale": scl_algo,
        "feature_names": list(feature_names),
    }


def predict_side_from_bundle(
    X_eq: np.ndarray,
    X_ml: np.ndarray,
    side_bundle: Mapping[str, Any],
) -> tuple[np.ndarray, np.ndarray]:
    """Return `(pred_eq_usd, pred_algo_usd)` given precomputed side feature matrices."""
    eq_p = side_bundle["eq"]
    pred_eq = predict_closed_form_equation(X_eq, eq_p)
    b0 = float(eq_p["intercept"])
    w = np.asarray(eq_p["weights"], dtype=np.float64)
    gam = float(eq_p.get("gamma", 1.0))
    cap = float(eq_p.get("cap_log", 14.0))
    eta = b0 + X_eq @ w

    fnames = list(side_bundle.get("feature_names", ALL_FEATURE_NAMES))
    X_ml_df = pd.DataFrame(X_ml, columns=fnames)
    clf = side_bundle.get("hurdle_clf")
    with LGB_PREDICT_LOCK:
        p_act = clf.predict_proba(X_ml_df)[:, 1] if clf is not None else np.ones(len(X_eq), dtype=np.float64)
        gate = np.where(p_act < 0.35, p_act / 0.35, 1.0)
        r_pred = sum(wt * mdl.predict(X_ml_df) for _, wt, mdl in side_bundle["resid_models"])
    scl_algo = float(side_bundle.get("algo_scale", 1.0))
    pred_algo = np.expm1(np.clip(gam * eta + r_pred, 0.0, cap)) * S_REF_USD * gate * scl_algo
    return np.maximum(0.0, pred_eq), np.maximum(0.0, pred_algo)


_ORDERFLOW_BUNDLE_CACHE: dict[str, dict[str, Any]] = {}


def _patch_sklearn_compat(obj: Any, _seen: set[int] | None = None) -> None:
    """Backfill attributes removed in scikit-learn 1.8 (e.g. LogisticRegression.multi_class) when run under 1.6/1.7."""
    if obj is None:
        return
    seen = _seen if _seen is not None else set()
    oid = id(obj)
    if oid in seen:
        return
    seen.add(oid)
    cls_name = type(obj).__name__
    if cls_name == "LogisticRegression" and not hasattr(obj, "multi_class"):
        obj.multi_class = "auto"
    if isinstance(obj, dict):
        for v in obj.values():
            _patch_sklearn_compat(v, seen)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _patch_sklearn_compat(v, seen)
    elif hasattr(obj, "steps"):
        for _, step_obj in getattr(obj, "steps", []):
            _patch_sklearn_compat(step_obj, seen)


def load_orderflow_bundle(model_path: str | Path = DEFAULT_ORDERFLOW_MODEL_PATH) -> dict[str, Any] | None:
    p = Path(model_path)
    if not p.exists():
        return None
    key = str(p.resolve())
    cached = _ORDERFLOW_BUNDLE_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        with p.open("rb") as fh:
            bundle = pickle.load(fh)
    except (ModuleNotFoundError, ImportError):
        return None
    _patch_sklearn_compat(bundle)
    if isinstance(bundle, dict):
        _ORDERFLOW_BUNDLE_CACHE[key] = bundle
    return bundle


def load_orderflow_bundle_for_symbol(symbol: str) -> dict[str, Any] | None:
    """Load symbol-specific calibrated bundle (`synth_liq_orderflow_<sym>.pkl`) or ETH universal fallback."""
    sym_k = symbol.upper().replace("USDT", "").strip().lower()
    p = PKG_ROOT / "models" / f"synth_liq_orderflow_{sym_k}.pkl"
    if p.exists():
        return load_orderflow_bundle(p)
    return load_orderflow_bundle(DEFAULT_ORDERFLOW_MODEL_PATH)


def predict_orderflow_liquidations(
    bars_df: pd.DataFrame | Sequence[Mapping[str, Any]],
    tf_name: str = "m15",
    k1_df: pd.DataFrame | None = None,
    metrics_5m_df: pd.DataFrame | None = None,
    footprint_df: pd.DataFrame | None = None,
    oi_is_coin: bool = False,
    bundle: Mapping[str, Any] | None = None,
    prefer_multi_venue: bool = True,
) -> dict[str, np.ndarray]:
    """Run causal Equation & Residual ML Liquidation synthesis on any timeframe."""
    tf_k = tf_name.lower().strip()
    if tf_k not in TF_SECONDS:
        raise ValueError(f"Unsupported tf_name={tf_name}; expected one of {list(TF_SECONDS)}")
    tf_sec = TF_SECONDS[tf_k]
    feats = compute_orderflow_liq_features(
        bars_df, tf_sec=tf_sec, k1_df=k1_df, metrics_5m_df=metrics_5m_df,
        footprint_df=footprint_df, oi_is_coin=oi_is_coin,
    )
    b = bundle if bundle is not None else load_orderflow_bundle()
    use_mv = bool(prefer_multi_venue and feats.get("has_mv") and b is not None and tf_k in b.get("tf_mv_models", {}))
    if use_mv and b is not None:
        tm = b["tf_mv_models"][tf_k]
        eq_l, al_l = predict_side_from_bundle(feats["X_eq_mv_l"], feats["X_ml_mv_l"], tm["long"])
        eq_s, al_s = predict_side_from_bundle(feats["X_eq_mv_s"], feats["X_ml_mv_s"], tm["short"])
    elif b is not None and tf_k in b.get("tf_models", {}):
        tm = b["tf_models"][tf_k]
        eq_l, al_l = predict_side_from_bundle(feats["X_eq_l"], feats["X_ml_l"], tm["long"])
        eq_s, al_s = predict_side_from_bundle(feats["X_eq_s"], feats["X_ml_s"], tm["short"])
    elif b is not None and "universal_eq" in b:
        eq_l = predict_closed_form_equation(feats["X_eq_l"], b["universal_eq"]["long"])
        eq_s = predict_closed_form_equation(feats["X_eq_s"], b["universal_eq"]["short"])
        al_l, al_s = eq_l.copy(), eq_s.copy()
    else:
        default_l = {"intercept": -3.3965, "weights": [0.6834, 0.0, 0.1344, 0.2349, 0.3144, 0.0898, 0.4566, 0.5262], "gamma": 1.0, "scale": 1.0, "cap_log": 14.0}
        default_s = {"intercept": -3.3973, "weights": [0.5428, 0.0351, 0.2285, 0.2125, 0.3466, 0.1008, 0.2704, 0.4272], "gamma": 1.0, "scale": 1.0, "cap_log": 14.0}
        eq_l = predict_closed_form_equation(feats["X_eq_l"], default_l)
        eq_s = predict_closed_form_equation(feats["X_eq_s"], default_s)
        al_l, al_s = eq_l.copy(), eq_s.copy()

    return {
        "ts": feats["ts"],
        "eq_l": eq_l,
        "eq_s": eq_s,
        "algo_l": al_l,
        "algo_s": al_s,
        "sim_l_swept": feats["sim_l_swept"],
        "sim_s_swept": feats["sim_s_swept"],
        "intra_mdd": feats["intra_mdd"],
        "intra_mru": feats["intra_mru"],
    }


def reconcile_multiresolution_predictions(
    fine_ts: np.ndarray,
    fine_l: np.ndarray,
    fine_s: np.ndarray,
    coarse_ts: np.ndarray,
    coarse_l: np.ndarray,
    coarse_s: np.ndarray,
    coarse_sec: int,
    expected_sub_bars: int,
    blend_weight: float = 0.45,
) -> tuple[np.ndarray, np.ndarray]:
    """Exploit exact CoinGlass multi-TF conservation by blending direct predictions with complete sub-bar sums."""
    fdf = pd.DataFrame({"bkt": (fine_ts // coarse_sec) * coarse_sec, "fl": fine_l, "fs": fine_s})
    gf = fdf.groupby("bkt", as_index=False).agg(cnt=("fl", "count"), fl_sum=("fl", "sum"), fs_sum=("fs", "sum")).rename(columns={"bkt": "ts"})
    gf = gf[gf["cnt"] == expected_sub_bars]
    cdf = pd.DataFrame({"ts": coarse_ts, "cl": coarse_l, "cs": coarse_s}).merge(gf, on="ts", how="left")
    has = np.isfinite(cdf["fl_sum"].to_numpy(dtype=np.float64))
    out_l = np.where(has, (1.0 - blend_weight) * coarse_l + blend_weight * cdf["fl_sum"].fillna(0.0).to_numpy(dtype=np.float64), coarse_l)
    out_s = np.where(has, (1.0 - blend_weight) * coarse_s + blend_weight * cdf["fs_sum"].fillna(0.0).to_numpy(dtype=np.float64), coarse_s)
    return out_l, out_s


def _eval_oos_metrics(pred: np.ndarray, actual: np.ndarray) -> dict[str, float]:
    if len(actual) == 0:
        return {}
    r_log_usd = float(np.corrcoef(np.log1p(pred), np.log1p(actual))[0, 1]) if np.std(pred) > 1e-12 else 0.0
    r_log_100k = float(np.corrcoef(np.log1p(pred / 1e5), np.log1p(actual / 1e5))[0, 1]) if np.std(pred) > 1e-12 else 0.0
    rho = float(spearmanr(pred, actual)[0]) if np.std(pred) > 1e-12 else 0.0
    r_usd = float(np.corrcoef(pred, actual)[0, 1]) if np.std(pred) > 1e-12 else 0.0
    sum_ratio = float(pred.sum() / max(float(actual.sum()), 1.0))
    p95_thr = float(np.percentile(actual, 95))
    p95_p = float(np.percentile(pred, 95))
    tp95 = int(((pred >= p95_p) & (actual >= p95_thr)).sum())
    rec95 = float(tp95 / max(int((actual >= p95_thr).sum()), 1))
    return {
        "r_log_usd": round(r_log_usd, 4),
        "r_log_100k": round(r_log_100k, 4),
        "spearman_rho": round(rho, 4),
        "r_usd": round(r_usd, 4),
        "sum_ratio": round(sum_ratio, 4),
        "p95_recall": round(rec95, 4),
    }


def _block_bootstrap_ci(pred: np.ndarray, actual: np.ndarray, block: int = 8, n_boot: int = 400) -> dict[str, list[float]]:
    rng = np.random.default_rng(42)
    n = len(actual)
    k = max(1, int(math.ceil(n / block)))
    rls, rus = [], []
    lp, la = np.log1p(pred), np.log1p(actual)
    for _ in range(n_boot):
        starts = rng.integers(0, max(1, n - block + 1), size=k)
        idx = np.concatenate([np.arange(s, min(n, s + block)) for s in starts])[:n]
        rls.append(float(np.corrcoef(lp[idx], la[idx])[0, 1]))
        rus.append(float(np.corrcoef(pred[idx], actual[idx])[0, 1]))
    return {
        "ci95_r_log_usd": [round(float(np.percentile(rls, 2.5)), 4), round(float(np.percentile(rls, 97.5)), 4)],
        "ci95_r_usd": [round(float(np.percentile(rus, 2.5)), 4), round(float(np.percentile(rus, 97.5)), 4)],
    }


def train_and_calibrate_asset(
    symbol: str = "ETH",
    legend_dir: Path | None = None,
    model_out: Path | None = None,
) -> dict[str, Any]:
    """Train, validate, and audit Closed-Form + Residual ML models strictly IS(60%)/Val(15%) -> OOS(25%)."""
    sym = symbol.upper().strip()
    sym_pair = sym if sym.endswith("USDT") else f"{sym}USDT"
    ldir = legend_dir or (REPO_ROOT / "data" / "cg-liq" / f"legend_{sym.lower()}")
    out_pkl = model_out or (PKG_ROOT / "models" / f"synth_liq_orderflow_{sym.lower()}.pkl")
    out_json = out_pkl.with_name(f"{out_pkl.stem}_audit.json")

    from historical_data.paths import klines_path, metrics_full_path

    k1_frames = []
    for p in (
        klines_path(sym_pair, "1M"),
        REPO_ROOT / "engine" / "data" / "live_cache" / f"{sym_pair}_1m_live.parquet",
    ):
        if p.exists():
            k1_frames.append(pd.read_parquet(p))
    k1_all = (
        pd.concat(k1_frames, ignore_index=True).drop_duplicates("bar_1m").sort_values("bar_1m").reset_index(drop=True)
        if k1_frames else None
    )

    m5_path = metrics_full_path(sym_pair)
    m5f = pd.read_parquet(m5_path).sort_values("ts").reset_index(drop=True) if m5_path.exists() else None

    tf_models: dict[str, Any] = {}
    tf_mv_models: dict[str, Any] = {}
    audit: dict[str, Any] = {
        "symbol": sym,
        "trained_at_utc": datetime.now(tz=timezone.utc).isoformat(),
        "split_protocol": "chronological IS=60%, Val=15% (gamma & scale only), untouched OOS=last 25%",
        "feature_names_eq": list(EQ_FEATURE_NAMES),
        "feature_names_ml": list(ALL_FEATURE_NAMES),
        "timeframes": {},
    }

    univ_is: dict[str, dict[str, list[np.ndarray]]] = {
        "long": {"X": [], "y": [], "w": []},
        "short": {"X": [], "y": [], "w": []},
    }
    tf_cache: dict[str, tuple[pd.DataFrame, dict[str, np.ndarray]]] = {}

    for tf_name, tf_sec in TF_SECONDS.items():
        pq = ldir / f"{sym}_legend_{tf_name}.parquet"
        if not pq.exists():
            continue
        df = pd.read_parquet(pq).sort_values("ts").reset_index(drop=True)
        feats = compute_orderflow_liq_features(df, tf_sec=tf_sec, k1_df=k1_all, metrics_5m_df=m5f, oi_is_coin=False)
        tf_cache[tf_name] = (df, feats)

        n = len(df)
        i_is = int(n * 0.60)
        i_val = int(n * 0.75)

        long_y = df["long_liq_usd"].to_numpy(dtype=np.float64)
        short_y = df["short_liq_usd"].to_numpy(dtype=np.float64)
        sb_l = _fit_side_pipeline(feats["X_eq_l"], feats["X_ml_l"], long_y, tf_name, i_is, i_val, ALL_FEATURE_NAMES)
        sb_s = _fit_side_pipeline(feats["X_eq_s"], feats["X_ml_s"], short_y, tf_name, i_is, i_val, ALL_FEATURE_NAMES)
        tf_models[tf_name] = {"long": sb_l, "short": sb_s}

        eq_l_oos, al_l_oos = predict_side_from_bundle(feats["X_eq_l"][i_val:], feats["X_ml_l"][i_val:], sb_l)
        eq_s_oos, al_s_oos = predict_side_from_bundle(feats["X_eq_s"][i_val:], feats["X_ml_s"][i_val:], sb_s)

        mv_l_metrics: dict[str, Any] = {}
        mv_s_metrics: dict[str, Any] = {}
        if feats.get("has_mv"):
            sb_mv_l = _fit_side_pipeline(feats["X_eq_mv_l"], feats["X_ml_mv_l"], long_y, tf_name, i_is, i_val, MV_ALL_FEATURE_NAMES)
            sb_mv_s = _fit_side_pipeline(feats["X_eq_mv_s"], feats["X_ml_mv_s"], short_y, tf_name, i_is, i_val, MV_ALL_FEATURE_NAMES)
            tf_mv_models[tf_name] = {"long": sb_mv_l, "short": sb_mv_s}
            _, mv_l_oos = predict_side_from_bundle(feats["X_eq_mv_l"][i_val:], feats["X_ml_mv_l"][i_val:], sb_mv_l)
            _, mv_s_oos = predict_side_from_bundle(feats["X_eq_mv_s"][i_val:], feats["X_ml_mv_s"][i_val:], sb_mv_s)
            mv_l_metrics = _eval_oos_metrics(mv_l_oos, long_y[i_val:])
            mv_s_metrics = _eval_oos_metrics(mv_s_oos, short_y[i_val:])

        audit["timeframes"][tf_name] = {
            "n_total": n,
            "n_oos": n - i_val,
            "has_mv": bool(feats.get("has_mv")),
            "oos_start_ts": int(df["ts"].iloc[i_val]),
            "oos_end_ts": int(df["ts"].iloc[-1]),
            "long": {
                "eq": _eval_oos_metrics(eq_l_oos, long_y[i_val:]),
                "algo": _eval_oos_metrics(al_l_oos, long_y[i_val:]),
                "algo_mv": mv_l_metrics,
                "ci": _block_bootstrap_ci(al_l_oos, long_y[i_val:]),
                "eq_params": {k: (v.tolist() if isinstance(v, np.ndarray) else v) for k, v in sb_l["eq"].items()},
            },
            "short": {
                "eq": _eval_oos_metrics(eq_s_oos, short_y[i_val:]),
                "algo": _eval_oos_metrics(al_s_oos, short_y[i_val:]),
                "algo_mv": mv_s_metrics,
                "ci": _block_bootstrap_ci(al_s_oos, short_y[i_val:]),
                "eq_params": {k: (v.tolist() if isinstance(v, np.ndarray) else v) for k, v in sb_s["eq"].items()},
            },
        }

        # Collect universal intraday+swing pooled equation ONLY up to chronological cutoffs per TF!
        univ_is["long"]["X"].append(feats["X_eq_l"][:i_val])
        univ_is["long"]["y"].append(np.log1p(np.maximum(0.0, long_y[:i_val]) / S_REF_USD))
        univ_is["long"]["w"].append(np.full(i_val, 1000.0 / max(i_val, 1)))
        univ_is["short"]["X"].append(feats["X_eq_s"][:i_val])
        univ_is["short"]["y"].append(np.log1p(np.maximum(0.0, short_y[:i_val]) / S_REF_USD))
        univ_is["short"]["w"].append(np.full(i_val, 1000.0 / max(i_val, 1)))

    universal_eq: dict[str, Any] = {}
    for side in ("long", "short"):
        if univ_is[side]["X"]:
            b0_u, w_u = _fit_nonneg_huber_equation(
                np.vstack(univ_is[side]["X"]),
                np.concatenate(univ_is[side]["y"]),
                np.concatenate(univ_is[side]["w"]),
                l2=25.0,
            )
            universal_eq[side] = {"intercept": b0_u, "weights": w_u, "gamma": 1.0, "scale": 1.0, "cap_log": 14.0}
    audit["universal_equation"] = {
        side: {k: (v.tolist() if isinstance(v, np.ndarray) else v) for k, v in p.items()}
        for side, p in universal_eq.items()
    }

    # Evaluate common-OOS timestamp strictly after ALL intraday IS+Val cutoffs (>= max intraday oos_start_ts)
    intraday_starts = [audit["timeframes"][tf]["oos_start_ts"] for tf in ("m5", "m15", "h1", "h4") if tf in audit["timeframes"]]
    if intraday_starts and universal_eq:
        common_oos_ts = max(intraday_starts)
        univ_common: dict[str, Any] = {}
        for tf_name, (df, feats) in tf_cache.items():
            mask = df["ts"].to_numpy(dtype=np.int64) >= common_oos_ts
            if int(mask.sum()) >= 5:
                pl = predict_closed_form_equation(feats["X_eq_l"][mask], universal_eq["long"])
                ps = predict_closed_form_equation(feats["X_eq_s"][mask], universal_eq["short"])
                univ_common[tf_name] = {
                    "n_common_oos": int(mask.sum()),
                    "long": _eval_oos_metrics(pl, df["long_liq_usd"].to_numpy(dtype=np.float64)[mask]),
                    "short": _eval_oos_metrics(ps, df["short_liq_usd"].to_numpy(dtype=np.float64)[mask]),
                }
        audit["universal_common_oos"] = {"common_oos_start_ts": common_oos_ts, "metrics": univ_common}

    out_pkl.parent.mkdir(parents=True, exist_ok=True)
    bundle = {
        "symbol": sym,
        "trained_at_utc": audit["trained_at_utc"],
        "s_ref_usd": S_REF_USD,
        "eq_feature_names": list(EQ_FEATURE_NAMES),
        "all_feature_names": list(ALL_FEATURE_NAMES),
        "mv_feature_names": list(MV_ALL_FEATURE_NAMES),
        "tf_models": tf_models,
        "tf_mv_models": tf_mv_models,
        "universal_eq": universal_eq,
    }
    with out_pkl.open("wb") as fh:
        pickle.dump(bundle, fh)
    out_json.write_text(json.dumps(audit, indent=2))
    return audit


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Train & evaluate orderflow synthetic liquidation model.")
    parser.add_argument("--train", type=str, default="ETH", help="Comma-separated asset symbol(s), e.g. ETH,BTC,SOL")
    args = parser.parse_args()
    for sym_one in [s.strip() for s in args.train.split(",") if s.strip()]:
        summary = train_and_calibrate_asset(sym_one)
        print(f"=== TRAINED {sym_one.upper()} ===", flush=True)
        for tf_k, info in summary["timeframes"].items():
            lm, sm = info["long"]["algo"], info["short"]["algo"]
            leq = info["long"]["eq"]
            mv_l = info["long"].get("algo_mv") or {}
            mv_s = info["short"].get("algo_mv") or {}
            mv_str = (
                f" | MV L rU={mv_l.get('r_usd', 0):.4f}/r100k={mv_l.get('r_log_100k', 0):.4f}/rat={mv_l.get('sum_ratio', 0):.2f}"
                f" S rU={mv_s.get('r_usd', 0):.4f}/r100k={mv_s.get('r_log_100k', 0):.4f}/rat={mv_s.get('sum_ratio', 0):.2f}"
                if mv_l else ""
            )
            print(
                f"  {tf_k.upper():3s} (n_oos={info['n_oos']:4d}) | "
                f"L EQ rU={leq['r_usd']:.4f}/r100k={leq['r_log_100k']:.4f} | "
                f"L ALGO rL={lm['r_log_usd']:.4f}/r100k={lm['r_log_100k']:.4f}/rho={lm['spearman_rho']:.4f}/rU={lm['r_usd']:.4f}/rat={lm['sum_ratio']:.2f} | "
                f"S ALGO rL={sm['r_log_usd']:.4f}/r100k={sm['r_log_100k']:.4f}/rho={sm['spearman_rho']:.4f}/rU={sm['r_usd']:.4f}/rat={sm['sum_ratio']:.2f}"
                f"{mv_str}",
                flush=True,
            )
