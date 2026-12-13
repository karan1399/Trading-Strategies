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
UNIVERSAL_ORDERFLOW_MODEL_PATH = PKG_ROOT / "models" / "synth_liq_orderflow_universal.pkl"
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
TF_SECONDS: dict[str, int] = {"m5": 300, "m15": 900, "m30": 1800, "h1": 3600, "h4": 14400, "d1": 86400}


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
    # Fixed data-independent log grid [$1e-7 .. $500,000] eliminates sub-$1 slice-extrema lookahead (0.82% bins)
    px_floor = 1e-7
    lo_b = math.log(px_floor)
    hi_b = math.log(500_000.0)
    n_bins = 3564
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
    ks_clean = k1_sub.sort_values("bar_1m", kind="mergesort").drop_duplicates(subset=["bar_1m"], keep="last")
    bkt = (ks_clean["bar_1m"].to_numpy(dtype=np.int64) // tf_sec) * tf_sec
    hi = ks_clean["high"].to_numpy(dtype=np.float64)
    lo = ks_clean["low"].to_numpy(dtype=np.float64)
    chg = np.flatnonzero(np.diff(bkt, prepend=-1))
    ends = np.append(chg[1:], len(bkt))
    mdd_map: dict[int, float] = {}
    mru_map: dict[int, float] = {}
    for s_i, e_i in zip(chg, ends):
        hs = hi[s_i:e_i]
        ls = lo[s_i:e_i]
        rmax = np.maximum.accumulate(hs)
        rmin = np.minimum.accumulate(ls)
        t_key = int(bkt[s_i])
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
    oi_normalized: bool = False,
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
    df = df.sort_values("ts", kind="mergesort").drop_duplicates(subset=["ts"], keep="last").reset_index(drop=True)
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
        np.clip(_finite_arr(df["tbv_qvol"].to_numpy(dtype=np.float64), qv * 0.5), 0.0, qv)
        if "tbv_qvol" in df.columns
        else (
            np.clip(_finite_arr(df["tbv"].to_numpy(dtype=np.float64) * c, qv * 0.5), 0.0, qv)
            if "tbv" in df.columns
            else qv * 0.5
        )
    )
    bar_sell_exc = np.maximum(0.0, qv - 2.0 * tbv_q)
    bar_buy_exc = np.maximum(0.0, 2.0 * tbv_q - qv)

    # 2. 1m Sequential Microstructure Aggregation (with direct OHLCV+TBV fallback)
    if k1_df is not None and len(k1_df) > 0:
        tmin, tmax = int(ts_arr[0]), int(ts_arr[-1]) + tf_sec
        ks = (
            k1_df[(k1_df["bar_1m"] >= tmin) & (k1_df["bar_1m"] < tmax)]
            .sort_values("bar_1m", kind="mergesort")
            .drop_duplicates(subset=["bar_1m"], keep="last")
            .copy()
        )
        if len(ks) > 0:
            ks["bkt"] = (ks["bar_1m"].to_numpy(dtype=np.int64) // tf_sec) * tf_sec
            ko = np.maximum(ks["open"].to_numpy(dtype=np.float64), 1e-9)
            kh = np.maximum(ks["high"].to_numpy(dtype=np.float64), ko)
            kl = np.clip(ks["low"].to_numpy(dtype=np.float64), 1e-9, kh)
            kc = np.clip(ks["close"].to_numpy(dtype=np.float64), kl, kh)
            kqv = (
                np.maximum(_finite_arr(ks["qvol"], 0.0), 0.0)
                if "qvol" in ks.columns
                else np.maximum(ks["volume"].to_numpy(dtype=np.float64) * kc, 0.0)
            )
            ktq = (
                np.clip(_finite_arr(ks["tbv_qvol"], kqv * 0.5), 0.0, kqv)
                if "tbv_qvol" in ks.columns
                else (np.clip(ks["taker_buy_vol"].to_numpy(dtype=np.float64) * kc, 0.0, kqv) if "taker_buy_vol" in ks.columns else kqv * 0.5)
            )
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
                n_minutes=("bar_1m", "size"),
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
            g1 = g1[g1["n_minutes"] == tf_sec // 60]
            mdd_1m, mru_1m = _compute_intra_mdd_mru(ts_arr, tf_sec, ks[ks["bkt"].isin(g1["ts"])])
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
            ks5 = (k1_df[(k1_df["bar_1m"] >= int(ts_arr[0]) - 600) & (k1_df["bar_1m"] < int(ts_arr[-1]) + tf_sec)]
                   .sort_values("bar_1m", kind="mergesort").drop_duplicates("bar_1m", keep="last").copy())
            if len(ks5) > 0:
                ks5["ts5"] = (ks5["bar_1m"].to_numpy(dtype=np.int64) // 300) * 300
                g5 = ks5.groupby("ts5", as_index=False).agg(o5=("open", "first"), h5=("high", "max"), l5=("low", "min"), c5=("close", "last"), minutes=("bar_1m", "size"))
                g5 = g5[g5["minutes"] == 5].rename(columns={"ts5": "ts"})
                ms_full = ms_full.merge(g5, on="ts", how="left")
                ret5 = (ms_full["c5"] - ms_full["o5"]) / np.maximum(ms_full["o5"], 1e-9)
                dn5 = np.maximum(0.0, ms_full["o5"] - ms_full["l5"]) / np.maximum(ms_full["o5"], 1e-9)
                up5 = np.maximum(0.0, ms_full["h5"] - ms_full["o5"]) / np.maximum(ms_full["o5"], 1e-9)
                w_dn5 = np.where(np.isfinite(dn5 + up5) & ((dn5 + up5) > 1e-9), dn5 / np.maximum(dn5 + up5, 1e-9), 0.5)
                if "oi_coin" in ms_full:
                    mark = ms_full["oi_usd"] / ms_full["oi_coin"].where(ms_full["oi_coin"] > 0)
                    doi_usd = ms_full["oi_coin"].diff() * mark.shift()
                else:
                    doi_usd = ms_full["oi_usd"].diff()
                doi_drop = np.maximum(0.0, -doi_usd.where(ms_full["ts"].diff() == 300).fillna(0.0).to_numpy(dtype=np.float64))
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
        s_ref = np.maximum(oi_c * 1e-5, 100.0) if oi_normalized else np.full(len(df), S_REF_USD, dtype=np.float64)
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
            np.log1p(np.maximum(0.0, q1) / s_ref),
            np.log1p(np.maximum(0.0, pk1) / s_ref),
            np.log1p(np.maximum(0.0, exd) / s_ref),
            np.log1p(np.maximum(0.0, oi_intra * (0.30 + 0.70 * dir_f)) / s_ref),
            np.log1p(np.maximum(0.0, oi_prev * intrad) / s_ref),
            np.log1p(np.maximum(0.0, sim_p) / s_ref),
            np.tanh(intrad / np.maximum(atr, 1e-4) / 3.0),
            np.tanh(swp / np.maximum(atr, 1e-4) / 3.0),
        ])
        X_ml = np.column_stack([
            X_eq,
            np.log1p(np.maximum(0.0, qv * intrad) / s_ref),
            np.log1p(np.maximum(0.0, oif5) / s_ref),
            np.log1p(np.maximum(0.0, oi_c2c * dir_f) / s_ref),
            np.log1p(np.maximum(0.0, exc) / s_ref),
            np.log1p(np.maximum(0.0, max_cnt1) / 1000.0),
            np.log1p(np.maximum(0.0, atr) * 100.0),
            vol_surge,
            fr_c,
            ls_c,
            tf_hours_feat,
            np.log1p(np.maximum(0.0, fp_pk) / s_ref),
            np.log1p(np.maximum(0.0, fp_im) / s_ref),
        ])
        w_mv = 0.25 + 0.75 * dir_mv
        X_eq_mv = np.column_stack([
            X_eq,
            np.log1p(np.maximum(0.0, alt_fl * w_mv) / s_ref),
            np.log1p(np.maximum(0.0, alt_qv * mv_sh) / s_ref),
            np.log1p(np.maximum(0.0, alt_oi_c * mv_sh) / s_ref),
        ])
        X_ml_mv = np.column_stack([
            X_ml,
            np.log1p(np.maximum(0.0, alt_fl * w_mv) / s_ref),
            np.log1p(np.maximum(0.0, alt_qv * mv_sh) / s_ref),
            np.log1p(np.maximum(0.0, alt_oi_c * mv_sh) / s_ref),
            np.log1p(np.maximum(0.0, by_fl * w_mv) / s_ref),
            np.log1p(np.maximum(0.0, ok_fl * w_mv) / s_ref),
            np.log1p(np.maximum(0.0, gt_fl * w_mv) / s_ref),
            np.log1p(np.maximum(0.0, alt_dr * dir_mv) / s_ref),
            np.clip(ex_w * 100.0, 0.0, 20.0),
            mv_vol_share,
        ])
        return (
            np.nan_to_num(X_eq, nan=0.0, posinf=20.0, neginf=0.0),
            np.nan_to_num(X_ml, nan=0.0, posinf=20.0, neginf=-2.0),
            np.nan_to_num(X_eq_mv, nan=0.0, posinf=20.0, neginf=0.0),
            np.nan_to_num(X_ml_mv, nan=0.0, posinf=20.0, neginf=-2.0),
        )

    s_ref_out = np.maximum(oi_c * 1e-5, 100.0) if oi_normalized else np.full(len(df), S_REF_USD, dtype=np.float64)
    X_eq_l, X_ml_l, X_eq_mv_l, X_ml_mv_l = _pack_side(True)
    X_eq_s, X_ml_s, X_eq_mv_s, X_ml_mv_s = _pack_side(False)
    return {
        "ts": ts_arr,
        "has_mv": has_mv,
        "s_ref": s_ref_out,
        "oi_c": oi_c,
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
    s_ref: np.ndarray | float = S_REF_USD,
) -> np.ndarray:
    """Evaluate closed-form structural equation: s_ref * scale * expm1(clip(gamma*(b0 + X@w), 0, cap))."""
    b0 = float(eq_params["intercept"])
    w = np.asarray(eq_params["weights"], dtype=np.float64)
    gamma = float(eq_params.get("gamma", 1.0))
    scale = float(eq_params.get("scale", 1.0))
    cap = float(eq_params.get("cap_log", 14.0))
    eta = b0 + np.asarray(X_eq, dtype=np.float64) @ w
    return np.expm1(np.clip(gamma * eta, 0.0, cap)) * s_ref * scale


def _fit_side_pipeline(
    X_eq: np.ndarray,
    X_ml: np.ndarray,
    y_usd: np.ndarray,
    tf_name: str,
    i_is: int,
    i_val: int,
    feature_names: Sequence[str] = ALL_FEATURE_NAMES,
    s_ref_arr: np.ndarray | None = None,
    sample_w_arr: np.ndarray | None = None,
) -> dict[str, Any]:
    """Fit EQ, hurdle and residuals strictly on IS, then calibrate on validation (`[:i_val]` or masked slices)."""
    s_ref = np.full(len(y_usd), S_REF_USD, dtype=np.float64) if s_ref_arr is None else np.maximum(np.asarray(s_ref_arr, dtype=np.float64), 100.0)
    yt = np.log1p(np.maximum(0.0, y_usd) / s_ref)
    if not 0 < i_is < i_val <= len(yt) or not np.isfinite(yt[:i_val]).all():
        raise ValueError("IS and calibration require separate, finite labeled data")
    cap_log = float(np.max(yt[:i_is]) + CAP_LOG_OFFSET) if i_is > 0 else 14.0
    if sample_w_arr is not None:
        w_eq = np.asarray(sample_w_arr[:i_is], dtype=np.float64)
    elif tf_name == "d1":
        w_eq = np.exp(-(i_is - 1 - np.arange(i_is, dtype=np.float64)) / 500.0)
    else:
        w_eq = np.ones(i_is, dtype=np.float64)

    b0, w = _fit_nonneg_huber_equation(X_eq[:i_is], yt[:i_is], w_eq, l2=15.0)
    eta_tr = b0 + X_eq[:i_is] @ w

    val_start = max(i_is, i_val - 250) if tf_name == "d1" else i_is
    val_sl = slice(val_start, i_val)
    yv_cal = y_usd[val_sl]
    sref_val = s_ref[val_sl]
    etav_cal = b0 + X_eq[val_sl] @ w

    def _val_ratio(raw_val: np.ndarray) -> float:
        return float(np.clip(yv_cal.sum() / max(float(raw_val.sum()), 1.0), 0.35, 3.0))

    def _val_loss(gamma: float) -> float:
        pv = np.expm1(np.clip(gamma * etav_cal, 0.0, cap_log)) * sref_val
        pv = pv * _val_ratio(pv)
        log_err = float(np.mean((np.log1p(pv / sref_val) - np.log1p(yv_cal / sref_val)) ** 2))
        sqrt_err = float(np.mean((np.sqrt(pv) - np.sqrt(yv_cal)) ** 2) / max(float(np.mean(yv_cal)), 1.0))
        return log_err + 0.35 * sqrt_err

    gam = float(minimize_scalar(_val_loss, bounds=(0.75, 1.25), method="bounded").x)
    pv_eq = np.expm1(np.clip(gam * etav_cal, 0.0, cap_log)) * sref_val
    scl_eq = _val_ratio(pv_eq)
    eq_params = {"intercept": b0, "weights": w, "gamma": gam, "scale": scl_eq, "cap_log": cap_log}

    X_ml_df = pd.DataFrame(X_ml, columns=list(feature_names))
    X_ml_tr = X_ml_df.iloc[:i_is]
    X_ml_val = X_ml_df.iloc[val_sl]

    act_thr = np.maximum(25.0, 0.05 * s_ref[:i_is]) if s_ref_arr is not None else 1000.0
    act_y = (y_usd[:i_is] > act_thr).astype(int)
    clf = make_pipeline(StandardScaler(), LogisticRegression(C=1.0, max_iter=1000)).fit(X_ml_tr, act_y) if 0.02 < float(act_y.mean()) < 0.98 else None
    p_act_v = clf.predict_proba(X_ml_val)[:, 1] if clf is not None else np.ones(len(yv_cal))

    resid_tr = np.clip(yt[:i_is] - eta_tr, -2.5, 2.5)
    w_gb = w_eq * (1.0 + 0.18 * yt[:i_is])
    models: list[tuple[str, float, Any]] = []
    if lgb is not None:
        m_lgb = lgb.LGBMRegressor(
            n_estimators=220, learning_rate=0.035, num_leaves=15, min_child_samples=20,
            reg_lambda=8.0, subsample=0.8, colsample_bytree=0.8, random_state=42, n_jobs=2, verbose=-1,
        ).fit(X_ml_tr, resid_tr, sample_weight=w_gb)
        models.append(("lgb", 0.35, m_lgb))
    if CatBoostRegressor is not None:
        m_cat = CatBoostRegressor(
            iterations=260, learning_rate=0.04, depth=5, l2_leaf_reg=8.0, random_seed=42, thread_count=2, verbose=0,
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
    usd_v = np.expm1(np.clip(gam * etav_cal + r_val, 0.0, cap_log)) * sref_val * gate_v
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
    s_ref: np.ndarray | float = S_REF_USD,
) -> tuple[np.ndarray, np.ndarray]:
    """Return `(pred_eq_usd, pred_algo_usd)` given precomputed side feature matrices."""
    eq_p = side_bundle["eq"]
    pred_eq = predict_closed_form_equation(X_eq, eq_p, s_ref=s_ref)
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
    pred_algo = np.expm1(np.clip(gam * eta + r_pred, 0.0, cap)) * s_ref * gate * scl_algo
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


def load_orderflow_bundle_for_symbol(
    symbol: str,
    *,
    prefer_oi_normalized_for_binance_only: bool = False,
) -> dict[str, Any] | None:
    """Load symbol-specific calibrated bundle (`synth_liq_orderflow_<sym>.pkl`), universal OI-normalized bundle, or ETH fallback."""
    sym_k = symbol.upper().replace("USDT", "").strip().lower()
    # XAU_legend was sourced from a single smaller Gold pair (~$44M OI), whereas runtime feeds Binance XAUUSDT (~$424M OI).
    # When operating purely on Binance single-venue OI (`prefer_oi_normalized_for_binance_only=True`),
    # `UNIVERSAL_OI_BINANCE` matches real forced liquidation tape materially better (r_log +0.10, Z>2 F1 +0.09).
    if prefer_oi_normalized_for_binance_only and sym_k == "xau" and UNIVERSAL_ORDERFLOW_MODEL_PATH.exists():
        univ = load_orderflow_bundle(UNIVERSAL_ORDERFLOW_MODEL_PATH)
        if univ is not None:
            return univ
    p = PKG_ROOT / "models" / f"synth_liq_orderflow_{sym_k}.pkl"
    if p.exists():
        return load_orderflow_bundle(p)
    if UNIVERSAL_ORDERFLOW_MODEL_PATH.exists():
        univ = load_orderflow_bundle(UNIVERSAL_ORDERFLOW_MODEL_PATH)
        if univ is not None:
            return univ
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
    if tf_k == "30m":
        tf_k = "m30"
    if tf_k not in TF_SECONDS:
        raise ValueError(f"Unsupported tf_name={tf_name}; expected one of {list(TF_SECONDS)}")
    tf_sec = TF_SECONDS[tf_k]
    b = bundle if bundle is not None else load_orderflow_bundle()
    oi_norm = bool(b.get("oi_normalized", False)) if b is not None else False
    feats = compute_orderflow_liq_features(
        bars_df, tf_sec=tf_sec, k1_df=k1_df, metrics_5m_df=metrics_5m_df,
        footprint_df=footprint_df, oi_is_coin=oi_is_coin, oi_normalized=oi_norm,
    )
    s_ref = feats["s_ref"] if oi_norm else S_REF_USD
    tf_lookup = tf_k if (b is not None and tf_k in b.get("tf_models", {})) else ("m15" if tf_k == "m30" else tf_k)
    tf_mv_lookup = tf_k if (b is not None and tf_k in b.get("tf_mv_models", {})) else ("m15" if tf_k == "m30" else tf_k)
    use_mv = bool(prefer_multi_venue and feats.get("has_mv") and b is not None and tf_mv_lookup in b.get("tf_mv_models", {}))
    if use_mv and b is not None:
        tm = b["tf_mv_models"][tf_mv_lookup]
        eq_l, al_l = predict_side_from_bundle(feats["X_eq_mv_l"], feats["X_ml_mv_l"], tm["long"], s_ref=s_ref)
        eq_s, al_s = predict_side_from_bundle(feats["X_eq_mv_s"], feats["X_ml_mv_s"], tm["short"], s_ref=s_ref)
    elif b is not None and tf_lookup in b.get("tf_models", {}):
        tm = b["tf_models"][tf_lookup]
        eq_l, al_l = predict_side_from_bundle(feats["X_eq_l"], feats["X_ml_l"], tm["long"], s_ref=s_ref)
        eq_s, al_s = predict_side_from_bundle(feats["X_eq_s"], feats["X_ml_s"], tm["short"], s_ref=s_ref)
    elif b is not None and "universal_eq" in b:
        eq_l = predict_closed_form_equation(feats["X_eq_l"], b["universal_eq"]["long"], s_ref=s_ref)
        eq_s = predict_closed_form_equation(feats["X_eq_s"], b["universal_eq"]["short"], s_ref=s_ref)
        al_l, al_s = eq_l.copy(), eq_s.copy()
    else:
        default_l = {"intercept": -3.3965, "weights": [0.6834, 0.0, 0.1344, 0.2349, 0.3144, 0.0898, 0.4566, 0.5262], "gamma": 1.0, "scale": 1.0, "cap_log": 14.0}
        default_s = {"intercept": -3.3973, "weights": [0.5428, 0.0351, 0.2285, 0.2125, 0.3466, 0.1008, 0.2704, 0.4272], "gamma": 1.0, "scale": 1.0, "cap_log": 14.0}
        eq_l = predict_closed_form_equation(feats["X_eq_l"], default_l, s_ref=s_ref)
        eq_s = predict_closed_form_equation(feats["X_eq_s"], default_s, s_ref=s_ref)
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


def _aggregate_subbars_from_inputs(
    sub_sec: int,
    coarse_df: pd.DataFrame,
    coarse_sec: int,
    k1_df: pd.DataFrame | None = None,
    subbars_5m_df: pd.DataFrame | None = None,
    metrics_5m_df: pd.DataFrame | None = None,
    oi_is_coin: bool = False,
) -> pd.DataFrame:
    """Construct causal sub-bars (`5m` or `15m`) from 1m klines or 5m klines with strict zero-lookahead OI."""
    exp_subs = max(1, sub_sec // 60)
    k1_sub_df = pd.DataFrame()
    s5_sub_df = pd.DataFrame()
    if k1_df is not None and len(k1_df) > 0:
        ks = (
            k1_df.sort_values("bar_1m", kind="mergesort")
            .drop_duplicates(subset=["bar_1m"], keep="last")
            .copy()
        )
        kc = np.maximum(ks["close"].to_numpy(dtype=np.float64), 1e-9)
        ko = np.maximum(ks["open"].to_numpy(dtype=np.float64), 1e-9)
        kh = np.maximum(ks["high"].to_numpy(dtype=np.float64), ko)
        kl = np.clip(ks["low"].to_numpy(dtype=np.float64), 1e-9, kh)
        kv = np.maximum(ks["volume"].to_numpy(dtype=np.float64), 0.0) if "volume" in ks.columns else np.zeros(len(ks))
        ktb = np.clip(ks["taker_buy_vol"].to_numpy(dtype=np.float64), 0.0, kv) if "taker_buy_vol" in ks.columns else kv * 0.5
        ks["ts"] = (ks["bar_1m"].to_numpy(dtype=np.int64) // sub_sec) * sub_sec
        ks["o"], ks["h"], ks["l"], ks["c"] = ko, kh, kl, kc
        ks["vol"] = kv
        ks["qvol"] = _finite_arr(ks["qvol"], kv * kc) if "qvol" in ks.columns else (kv * kc)
        ks["tbv_qvol"] = _finite_arr(ks["tbv_qvol"], ktb * kc) if "tbv_qvol" in ks.columns else (ktb * kc)
        g = ks.groupby("ts", as_index=False).agg(
            o=("o", "first"), h=("h", "max"), l=("l", "min"), c=("c", "last"),
            vol=("vol", "sum"), qvol=("qvol", "sum"), tbv_qvol=("tbv_qvol", "sum"),
            n_units=("bar_1m", "size"),
        )
        k1_sub_df = g[g["n_units"] == exp_subs].drop(columns=["n_units"]).sort_values("ts").reset_index(drop=True)
    if subbars_5m_df is not None and len(subbars_5m_df) > 0 and sub_sec >= 300 and sub_sec % 300 == 0:
        s5 = (
            subbars_5m_df.sort_values("ts", kind="mergesort")
            .drop_duplicates(subset=["ts"], keep="last")
            .copy()
        )
        s5_exp = max(1, sub_sec // 300)
        s5["bkt"] = (s5["ts"].to_numpy(dtype=np.int64) // sub_sec) * sub_sec
        if "qvol" not in s5.columns:
            s5["qvol"] = s5["vol"].astype(np.float64) * s5["c"].astype(np.float64) if "vol" in s5.columns else 0.0
        if "tbv_qvol" not in s5.columns:
            s5["tbv_qvol"] = s5["qvol"].astype(np.float64) * 0.5
        if "vol" not in s5.columns:
            s5["vol"] = s5["qvol"].astype(np.float64) / np.maximum(s5["c"].astype(np.float64), 1e-9)
        if s5_exp == 1:
            s5_sub_df = s5[["ts", "o", "h", "l", "c", "vol", "qvol", "tbv_qvol"]].copy()
        else:
            g5 = s5.groupby("bkt", as_index=False).agg(
                o=("o", "first"), h=("h", "max"), l=("l", "min"), c=("c", "last"),
                vol=("vol", "sum"), qvol=("qvol", "sum"), tbv_qvol=("tbv_qvol", "sum"),
                n_units=("ts", "size"),
            ).rename(columns={"bkt": "ts"})
            s5_sub_df = g5[g5["n_units"] == s5_exp].drop(columns=["n_units"]).sort_values("ts").reset_index(drop=True)

    if len(k1_sub_df) > 0 and len(s5_sub_df) > 0:
        # Preserve causal per-bucket resolution: 1m-built subbars win cleanly wherever present, 5m REST fills live gaps
        sub_df = (
            pd.concat([s5_sub_df, k1_sub_df], ignore_index=True)
            .drop_duplicates(subset=["ts"], keep="last")
            .sort_values("ts")
            .reset_index(drop=True)
        )
    elif len(k1_sub_df) > 0:
        sub_df = k1_sub_df
    else:
        sub_df = s5_sub_df

    if len(sub_df) == 0:
        return sub_df

    sub_df["sub_close_ts"] = sub_df["ts"].to_numpy(dtype=np.int64) + sub_sec
    sub_df = sub_df.sort_values("sub_close_ts").reset_index(drop=True)
    sub_df["oi_c"] = np.nan
    if metrics_5m_df is not None and len(metrics_5m_df) > 0:
        ms = metrics_5m_df.sort_values("ts", kind="mergesort").drop_duplicates("ts", keep="last").copy()
        oi_col = "oi_usd" if "oi_usd" in ms.columns else ("oi_coin" if "oi_coin" in ms.columns else None)
        if oi_col is not None:
            ms_sub = ms[["ts", oi_col]].rename(columns={"ts": "mts", oi_col: "m_oi"}).dropna()
            ms_sub = ms_sub[ms_sub["m_oi"] > 0.0]
            if len(ms_sub) > 0:
                merged = pd.merge_asof(
                    sub_df[["sub_close_ts"]].sort_values("sub_close_ts"),
                    ms_sub, left_on="sub_close_ts", right_on="mts", direction="backward",
                    tolerance=max(900, sub_sec), allow_exact_matches=False,
                )
                oi_vals = merged["m_oi"].to_numpy(dtype=np.float64)
                if oi_is_coin and oi_col == "oi_usd":
                    oi_vals = oi_vals / np.maximum(sub_df["c"].to_numpy(dtype=np.float64), 1e-9)
                elif (not oi_is_coin) and oi_col == "oi_coin":
                    oi_vals = oi_vals * sub_df["c"].to_numpy(dtype=np.float64)
                sub_df["oi_c"] = oi_vals

    # Causal fallback: join coarse OI only where coarse bar close <= sub_close_ts (prevents intrabar OI leakage)
    oi_col_c = next((col for col in ("oi_c", "oi", "oi_coin") if col in coarse_df.columns), None)
    if oi_col_c is not None and len(coarse_df) > 0:
        c_src = coarse_df[["ts", oi_col_c]].copy()
        c_src["coarse_cts"] = c_src["ts"].to_numpy(dtype=np.int64) + coarse_sec
        c_src["c_oi"] = pd.to_numeric(c_src[oi_col_c], errors="coerce")
        c_src = c_src.dropna(subset=["c_oi"])
        c_src = c_src[c_src["c_oi"] > 0.0].sort_values("coarse_cts")
        if len(c_src) > 0:
            joined = pd.merge_asof(
                sub_df[["sub_close_ts"]].sort_values("sub_close_ts"),
                c_src[["coarse_cts", "c_oi"]],
                left_on="sub_close_ts", right_on="coarse_cts", direction="backward", allow_exact_matches=True,
            )
            fb_oi = joined["c_oi"].ffill().bfill().to_numpy(dtype=np.float64)
            sub_df["oi_c"] = np.where(np.isfinite(sub_df["oi_c"]) & (sub_df["oi_c"] > 0.0), sub_df["oi_c"], fb_oi)
    return sub_df.drop(columns=["sub_close_ts"])


def predict_orderflow_liquidations_multires(
    bars_df: pd.DataFrame | Sequence[Mapping[str, Any]],
    tf_name: str = "m30",
    k1_df: pd.DataFrame | None = None,
    subbars_5m_df: pd.DataFrame | None = None,
    metrics_5m_df: pd.DataFrame | None = None,
    footprint_df: pd.DataFrame | None = None,
    oi_is_coin: bool = False,
    bundle: Mapping[str, Any] | None = None,
    prefer_multi_venue: bool = True,
    sub_preds_cache: dict[str, dict[str, np.ndarray]] | None = None,
) -> dict[str, np.ndarray]:
    """Run causal bottom-up multi-resolution reconciliation (`6x5m + 2x15m -> 30m`, `3x5m -> 15m`, `4x15m -> 1h`).

    Strict event-time causality & incomplete-bucket isolation:
      - Only finalized complete sub-bar buckets (`cnt == expected_sub_bars`) update closed coarse bars.
      - Any forming or incomplete coarse tail bar falls back untouched to the direct model output.
      - When neither `k1_df` nor `subbars_5m_df` is supplied, matches `predict_orderflow_liquidations` exactly.
    """
    tf_k = tf_name.lower().strip()
    if tf_k == "30m":
        tf_k = "m30"
    res = predict_orderflow_liquidations(
        bars_df, tf_name=tf_k, k1_df=k1_df, metrics_5m_df=metrics_5m_df,
        footprint_df=footprint_df, oi_is_coin=oi_is_coin, bundle=bundle, prefer_multi_venue=prefer_multi_venue,
    )
    has_sub = (k1_df is not None and len(k1_df) > 0) or (subbars_5m_df is not None and len(subbars_5m_df) > 0)
    coarse_ts = res["ts"]
    if (not has_sub) or len(coarse_ts) < 2 or tf_k not in ("m15", "m30", "h1"):
        return res

    b = bundle if bundle is not None else load_orderflow_bundle()
    coarse_sec = TF_SECONDS[tf_k]
    cdf = pd.DataFrame(bars_df).copy() if not isinstance(bars_df, pd.DataFrame) else bars_df.copy()
    if "ts" not in cdf.columns and "time" in cdf.columns:
        cdf["ts"] = cdf["time"]
    cdf = cdf.sort_values("ts", kind="mergesort").drop_duplicates("ts", keep="last").reset_index(drop=True)

    # Do not pass multi-venue columns built at coarse grain down to synthetic single-venue sub-bars.
    sub_preds: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
    target_subs = ("m5", "m15") if tf_k == "m30" else (("m5",) if tf_k == "m15" else ("m15",))
    for stf in target_subs:
        s_sec = TF_SECONDS[stf]
        exp_cnt = coarse_sec // s_sec
        if sub_preds_cache is not None and stf in sub_preds_cache:
            p_sub = sub_preds_cache[stf]
        else:
            sub_bars = _aggregate_subbars_from_inputs(
                s_sec, cdf, coarse_sec, k1_df=k1_df, subbars_5m_df=subbars_5m_df,
                metrics_5m_df=metrics_5m_df, oi_is_coin=oi_is_coin,
            )
            if len(sub_bars) < max(exp_cnt, 12):
                continue
            p_sub = predict_orderflow_liquidations(
                sub_bars, tf_name=stf, k1_df=k1_df, metrics_5m_df=metrics_5m_df,
                footprint_df=footprint_df, oi_is_coin=oi_is_coin, bundle=b, prefer_multi_venue=False,
            )
            if sub_preds_cache is not None:
                sub_preds_cache[stf] = p_sub
        agg = pd.DataFrame({
            "bkt": (p_sub["ts"] // coarse_sec) * coarse_sec,
            "sub_ts": p_sub["ts"],
            "el": p_sub["eq_l"], "es": p_sub["eq_s"],
            "al": p_sub["algo_l"], "as_": p_sub["algo_s"],
        }).groupby("bkt", as_index=False).agg(
            cnt=("sub_ts", "nunique"), el=("el", "sum"), es=("es", "sum"), al=("al", "sum"), as_=("as_", "sum"),
        )
        agg = agg[agg["cnt"] == exp_cnt].rename(columns={"bkt": "ts"})
        if len(agg) == 0:
            continue
        m = pd.DataFrame({"ts": coarse_ts}).merge(agg, on="ts", how="left")
        valid = m["cnt"].notna().to_numpy()
        sub_preds[stf] = (
            valid,
            m["al"].fillna(0.0).to_numpy(dtype=np.float64),
            m["as_"].fillna(0.0).to_numpy(dtype=np.float64),
            m["el"].fillna(0.0).to_numpy(dtype=np.float64),
            m["es"].fillna(0.0).to_numpy(dtype=np.float64),
        )

    out_al, out_as = res["algo_l"].copy(), res["algo_s"].copy()
    out_el, out_es = res["eq_l"].copy(), res["eq_s"].copy()
    if tf_k == "m30":
        v5 = sub_preds.get("m5")
        v15 = sub_preds.get("m15")
        if v5 is not None and v15 is not None:
            m_both = v5[0] & v15[0]
            m_only5 = v5[0] & (~v15[0])
            m_only15 = (~v5[0]) & v15[0]
            # Empirically validated 70/30 (6x5m / 2x15m) conservation blend
            out_al = np.where(m_both, 0.70 * v5[1] + 0.30 * v15[1], out_al)
            out_as = np.where(m_both, 0.70 * v5[2] + 0.30 * v15[2], out_as)
            out_el = np.where(m_both, 0.70 * v5[3] + 0.30 * v15[3], out_el)
            out_es = np.where(m_both, 0.70 * v5[4] + 0.30 * v15[4], out_es)
            out_al = np.where(m_only5, 0.70 * v5[1] + 0.30 * res["algo_l"], out_al)
            out_as = np.where(m_only5, 0.70 * v5[2] + 0.30 * res["algo_s"], out_as)
            w15 = 0.65 if (b is None or "m30" not in b.get("tf_models", {})) else 0.45
            out_al = np.where(m_only15, w15 * v15[1] + (1.0 - w15) * res["algo_l"], out_al)
            out_as = np.where(m_only15, w15 * v15[2] + (1.0 - w15) * res["algo_s"], out_as)
        elif v5 is not None:
            out_al = np.where(v5[0], 0.70 * v5[1] + 0.30 * res["algo_l"], out_al)
            out_as = np.where(v5[0], 0.70 * v5[2] + 0.30 * res["algo_s"], out_as)
        elif v15 is not None:
            w15 = 0.65 if (b is None or "m30" not in b.get("tf_models", {})) else 0.45
            out_al = np.where(v15[0], w15 * v15[1] + (1.0 - w15) * res["algo_l"], out_al)
            out_as = np.where(v15[0], w15 * v15[2] + (1.0 - w15) * res["algo_s"], out_as)
    elif tf_k == "m15" and "m5" in sub_preds:
        v5 = sub_preds["m5"]
        out_al = np.where(v5[0], 0.55 * v5[1] + 0.45 * res["algo_l"], out_al)
        out_as = np.where(v5[0], 0.55 * v5[2] + 0.45 * res["algo_s"], out_as)
    elif tf_k == "h1":
        v15 = sub_preds.get("m15")
        if v15 is not None:
            out_al = np.where(v15[0], 0.45 * v15[1] + 0.55 * res["algo_l"], out_al)
            out_as = np.where(v15[0], 0.45 * v15[2] + 0.55 * res["algo_s"], out_as)
            out_el = np.where(v15[0], 0.45 * v15[3] + 0.55 * res["eq_l"], out_el)
            out_es = np.where(v15[0], 0.45 * v15[4] + 0.55 * res["eq_s"], out_es)

    res["algo_l"] = np.maximum(0.0, out_al)
    res["algo_s"] = np.maximum(0.0, out_as)
    res["eq_l"] = np.maximum(0.0, out_el)
    res["eq_s"] = np.maximum(0.0, out_es)
    return res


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
    if expected_sub_bars <= 0 or coarse_sec <= 0 or coarse_sec % expected_sub_bars:
        raise ValueError("fine TF must divide the coarse TF")
    child_sec = coarse_sec // expected_sub_bars
    fdf = pd.DataFrame({"ts": fine_ts, "bkt": (fine_ts // coarse_sec) * coarse_sec, "fl": fine_l, "fs": fine_s})
    fdf = fdf[np.isfinite(fdf["fl"]) & np.isfinite(fdf["fs"]) & (fdf["ts"] % child_sec == 0)]
    gf = fdf.groupby("bkt", as_index=False).agg(
        cnt=("ts", "size"), unique=("ts", "nunique"), fl_sum=("fl", "sum"), fs_sum=("fs", "sum"),
    ).rename(columns={"bkt": "ts"})
    gf = gf[(gf["cnt"] == expected_sub_bars) & (gf["unique"] == expected_sub_bars)]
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

    from historical_data.paths import agg_tail_path, klines_path, metrics_full_path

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
    fp_path = agg_tail_path(sym_pair)
    fp_all = pd.read_parquet(fp_path) if fp_path.exists() else None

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
        if pq.exists():
            df = pd.read_parquet(pq).sort_values("ts").reset_index(drop=True)
        elif tf_name == "m30" and (ldir / f"{sym}_legend_m15.parquet").exists():
            raw15 = pd.read_parquet(ldir / f"{sym}_legend_m15.parquet").sort_values("ts").drop_duplicates("ts", keep=False)
            raw15 = raw15[raw15["ts"] % 900 == 0].copy()
            raw15["ts30"] = (raw15["ts"] // 1800) * 1800
            agg_spec: dict[str, Any] = {
                "o": ("o", "first"), "h": ("h", "max"), "l": ("l", "min"), "c": ("c", "last"),
                "qvol": ("qvol", "sum"), "long_liq_usd": ("long_liq_usd", "sum"), "short_liq_usd": ("short_liq_usd", "sum"),
                "n_m15": ("ts", "size"),
            }
            for opt_col, agg_fn in (
                ("oi_o", "first"), ("oi_h", "max"), ("oi_l", "min"), ("oi_c", "last"),
                ("fr_o", "first"), ("bybit_h", "max"), ("bybit_l", "min"), ("bybit_qvol", "sum"),
                ("bybit_oi_o", "first"), ("bybit_oi_h", "max"), ("bybit_oi_l", "min"), ("bybit_oi_c", "last"),
                ("okx_h", "max"), ("okx_l", "min"), ("okx_qvol", "sum"),
                ("okx_oi_o", "first"), ("okx_oi_h", "max"), ("okx_oi_l", "min"), ("okx_oi_c", "last"),
                ("gate_oi_o", "first"), ("gate_oi_h", "max"), ("gate_oi_l", "min"), ("gate_oi_c", "last"),
            ):
                if opt_col in raw15.columns:
                    agg_spec[opt_col] = (opt_col, agg_fn)
            df = raw15.groupby("ts30", as_index=False).agg(**agg_spec).rename(columns={"ts30": "ts"})
            df = df[df["n_m15"] == 2].drop(columns=["n_m15"]).sort_values("ts").reset_index(drop=True)
            if len(df) < 120:
                continue
        else:
            continue
        feats = compute_orderflow_liq_features(df, tf_sec=tf_sec, k1_df=k1_all, metrics_5m_df=m5f, footprint_df=fp_all, oi_is_coin=False)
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


def train_universal_orderflow_bundle(
    symbols: Sequence[str] = ("BTC", "ETH", "SOL", "XRP"),
    model_out: Path | None = None,
    *,
    timeframes: Sequence[str] = ("m5", "m15", "m30", "h1", "h4", "d1"),
    holdout_symbols: Sequence[str] = (),
) -> dict[str, Any]:
    """Train an OI-normalized, scale-invariant Binance orderflow liquidation bundle pooled across multiple assets."""
    from historical_data.paths import agg_tail_path, klines_path, metrics_full_path

    out_pkl = model_out or UNIVERSAL_ORDERFLOW_MODEL_PATH
    out_json = out_pkl.with_name(f"{out_pkl.stem}_audit.json")
    syms_clean = [s.upper().replace("USDT", "").strip() for s in symbols if s.strip()]

    held_out = {sym.upper() for sym in holdout_symbols}
    per_sym_tf: dict[str, list[dict[str, Any]]] = {tf: [] for tf in timeframes}
    for sym in syms_clean:
        sym_pair = f"{sym}USDT"
        ldir = REPO_ROOT / "data" / "cg-liq" / f"legend_{sym.lower()}"
        if not ldir.exists():
            continue
        k1_frames = [
            pd.read_parquet(p)
            for p in (klines_path(sym_pair, "1M"), REPO_ROOT / "engine" / "data" / "live_cache" / f"{sym_pair}_1m_live.parquet")
            if p.exists()
        ]
        k1_all = (
            pd.concat(k1_frames, ignore_index=True).drop_duplicates("bar_1m").sort_values("bar_1m").reset_index(drop=True)
            if k1_frames else None
        )
        m5_path = metrics_full_path(sym_pair)
        m5f = pd.read_parquet(m5_path).sort_values("ts").reset_index(drop=True) if m5_path.exists() else None
        fp_path = agg_tail_path(sym_pair)
        fp_all = pd.read_parquet(fp_path) if fp_path.exists() else None
        for tf_name in timeframes:
            label_tf = "m15" if tf_name == "m30" else tf_name
            pq = ldir / f"{sym}_legend_{label_tf}.parquet"
            if not pq.exists() or k1_all is None or m5f is None or m5f.empty:
                continue
            span = TF_SECONDS[tf_name]
            labels = pd.read_parquet(pq, columns=["ts", "long_liq_usd", "short_liq_usd"])
            labels = labels.sort_values("ts").drop_duplicates("ts", keep=False).dropna()
            if tf_name == "m30":
                labels = labels[labels["ts"] % 900 == 0].copy()
                labels["bucket"] = labels["ts"] // span * span
                labels = labels.groupby("bucket").filter(lambda g: len(g) == 2)
                labels = labels.groupby("bucket", as_index=False)[["long_liq_usd", "short_liq_usd"]].sum().rename(columns={"bucket": "ts"})
            if labels.empty:
                continue
            k = k1_all[(k1_all["bar_1m"] >= labels["ts"].min()) &
                       (k1_all["bar_1m"] < int(labels["ts"].max()) + span)].copy()
            k["ts"] = k["bar_1m"] // span * span
            k["qvol"] = k["volume"] * k["close"]
            k["tbv_qvol"] = k["taker_buy_vol"] * k["close"]
            base = k.groupby("ts", as_index=False).agg(
                o=("open", "first"), h=("high", "max"), l=("low", "min"), c=("close", "last"),
                qvol=("qvol", "sum"), tbv_qvol=("tbv_qvol", "sum"), minutes=("bar_1m", "size"),
            )
            df = labels.merge(base[base["minutes"] == span // 60], on="ts", validate="one_to_one").sort_values("ts")
            df["boundary"] = df["ts"] + span
            df = pd.merge_asof(df, m5f[["ts", "oi_usd"]].rename(columns={"ts": "obs_ts", "oi_usd": "oi_c"}),
                               left_on="boundary", right_on="obs_ts", direction="backward",
                               tolerance=900, allow_exact_matches=False).dropna(subset=["oi_c"]).reset_index(drop=True)
            n = len(df)
            if n < 80:
                continue
            feats = compute_orderflow_liq_features(
                df, tf_sec=TF_SECONDS[tf_name], k1_df=k1_all, metrics_5m_df=m5f,
                footprint_df=fp_all, oi_is_coin=False, oi_normalized=True,
            )
            per_sym_tf[tf_name].append({
                "sym": sym,
                "df": df,
                "feats": feats,
                "i_is": int(n * 0.60),
                "i_val": int(n * 0.75),
                "long_y": df["long_liq_usd"].to_numpy(dtype=np.float64),
                "short_y": df["short_liq_usd"].to_numpy(dtype=np.float64),
            })

    tf_models: dict[str, Any] = {}
    audit: dict[str, Any] = {
        "symbol": "UNIVERSAL_OI_BINANCE",
        "trained_symbols": [sym for sym in syms_clean if sym not in held_out],
        "held_out_symbols": sorted(held_out),
        "trained_at_utc": datetime.now(tz=timezone.utc).isoformat(),
        "oi_normalized": True,
        "split_protocol": "common event-time IS/calibration/OOS per TF, disjoint by calendar, native Binance inputs and CoinGlass labels",
        "timeframes": {},
    }
    univ_is: dict[str, dict[str, list[np.ndarray]]] = {
        "long": {"X": [], "y": [], "w": []},
        "short": {"X": [], "y": [], "w": []},
    }

    for tf_name, entries in per_sym_tf.items():
        if not entries:
            continue
        fitting = [ent for ent in entries if ent["sym"] not in held_out]
        if not fitting:
            continue
        # One calendar shared by the fitted assets. Entire intervals finish
        # before the next split begins, including the final coarse interval.
        span = TF_SECONDS[tf_name]
        is_end = min(int(ent["df"]["ts"].iloc[ent["i_is"]]) for ent in fitting)
        oos_start = min(int(ent["df"]["ts"].iloc[ent["i_val"]]) for ent in fitting)
        for ent in entries:
            times = ent["df"]["ts"].to_numpy()
            ent["i_is"] = int(np.searchsorted(times, is_end))
            ent["i_val"] = int(np.searchsorted(times, oos_start))
        fitting = [ent for ent in fitting if 20 <= ent["i_is"] < ent["i_val"]]
        if not fitting:
            continue
        tf_side_bundles: dict[str, Any] = {}
        tf_audit: dict[str, Any] = {"n_assets": len(fitting), "assets": {}, "calibration_start_ts": is_end, "oos_start_ts": oos_start, "tf_seconds": span, "volume_method": "base_times_minute_close"}
        for side in ("long", "short"):
            is_x_eq, is_x_ml, is_y, is_sr, is_w = [], [], [], [], []
            va_x_eq, va_x_ml, va_y, va_sr, va_w = [], [], [], [], []
            yk = "long_y" if side == "long" else "short_y"
            xk_eq = "X_eq_l" if side == "long" else "X_eq_s"
            xk_ml = "X_ml_l" if side == "long" else "X_ml_s"
            for ent in fitting:
                i_is, i_val = ent["i_is"], ent["i_val"]
                n_is = max(1, i_is)
                n_va = max(1, i_val - i_is)
                is_x_eq.append(ent["feats"][xk_eq][:i_is])
                is_x_ml.append(ent["feats"][xk_ml][:i_is])
                is_y.append(ent[yk][:i_is])
                is_sr.append(ent["feats"]["s_ref"][:i_is])
                is_w.append(np.full(i_is, 1000.0 / n_is))

                va_x_eq.append(ent["feats"][xk_eq][i_is:i_val])
                va_x_ml.append(ent["feats"][xk_ml][i_is:i_val])
                va_y.append(ent[yk][i_is:i_val])
                va_sr.append(ent["feats"]["s_ref"][i_is:i_val])
                va_w.append(np.full(i_val - i_is, 500.0 / n_va))

                univ_is[side]["X"].append(ent["feats"][xk_eq][:i_is])
                univ_is[side]["y"].append(np.log1p(np.maximum(0.0, ent[yk][:i_is]) / ent["feats"]["s_ref"][:i_is]))
                univ_is[side]["w"].append(np.full(i_is, 1000.0 / i_is))

            x_eq_cat = np.vstack(is_x_eq + va_x_eq)
            x_ml_cat = np.vstack(is_x_ml + va_x_ml)
            y_cat = np.concatenate(is_y + va_y)
            sr_cat = np.concatenate(is_sr + va_sr)
            w_cat = np.concatenate(is_w + va_w)
            idx_is = sum(len(a) for a in is_y)
            idx_val = len(y_cat)
            sb = _fit_side_pipeline(
                x_eq_cat, x_ml_cat, y_cat, tf_name, idx_is, idx_val,
                ALL_FEATURE_NAMES, s_ref_arr=sr_cat, sample_w_arr=w_cat,
            )
            tf_side_bundles[side] = sb
            for ent in entries:
                iv = ent["i_val"]
                if iv >= len(ent[yk]):
                    continue
                sr_oos = ent["feats"]["s_ref"][iv:]
                eq_p, al_p = predict_side_from_bundle(ent["feats"][xk_eq][iv:], ent["feats"][xk_ml][iv:], sb, s_ref=sr_oos)
                sym_aud = tf_audit["assets"].setdefault(ent["sym"], {"n_oos": len(ent[yk]) - iv})
                sym_aud[side] = {
                    "eq": _eval_oos_metrics(eq_p, ent[yk][iv:]),
                    "algo": _eval_oos_metrics(al_p, ent[yk][iv:]),
                }
        tf_models[tf_name] = tf_side_bundles
        audit["timeframes"][tf_name] = tf_audit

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

    out_pkl.parent.mkdir(parents=True, exist_ok=True)
    bundle = {
        "symbol": "UNIVERSAL_OI_BINANCE",
        "oi_normalized": True,
        "trained_symbols": syms_clean,
        "trained_at_utc": audit["trained_at_utc"],
        "s_ref_usd": S_REF_USD,
        "eq_feature_names": list(EQ_FEATURE_NAMES),
        "all_feature_names": list(ALL_FEATURE_NAMES),
        "tf_models": tf_models,
        "tf_mv_models": {},
        "universal_eq": universal_eq,
    }
    _ORDERFLOW_BUNDLE_CACHE.pop(str(out_pkl.resolve()), None)
    with out_pkl.open("wb") as fh:
        pickle.dump(bundle, fh)
    out_json.write_text(json.dumps(audit, indent=2))
    return audit


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Train & evaluate orderflow synthetic liquidation model.")
    parser.add_argument("--train", type=str, default="ETH", help="Comma-separated asset symbol(s), e.g. ETH,BTC,SOL")
    parser.add_argument("--universal", action="store_true", help="Train OI-normalized universal multi-asset bundle")
    args = parser.parse_args()
    if args.universal:
        syms_u = [s.strip() for s in args.train.split(",") if s.strip()] if args.train != "ETH" else ["BTC", "ETH", "SOL", "XRP"]
        summary_u = train_universal_orderflow_bundle(syms_u)
        print(f"=== TRAINED UNIVERSAL OI-NORMALIZED ({','.join(syms_u)}) ===", flush=True)
        for tf_k, info in summary_u["timeframes"].items():
            for sym_k, smap in info["assets"].items():
                lm, sm = smap["long"]["algo"], smap["short"]["algo"]
                print(
                    f"  {tf_k.upper():3s} {sym_k:4s} (n_oos={smap['n_oos']:4d}) | "
                    f"L rL={lm['r_log_usd']:.4f}/rho={lm['spearman_rho']:.4f}/rU={lm['r_usd']:.4f} | "
                    f"S rL={sm['r_log_usd']:.4f}/rho={sm['spearman_rho']:.4f}/rU={sm['r_usd']:.4f}",
                    flush=True,
                )
    else:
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
