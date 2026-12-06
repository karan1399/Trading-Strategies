"""CoinGlass-Parity Synthetic Aggregated Liquidations (TF-Direct) & LazyBear WaveTrend Module.

Provides strictly zero-lookahead:
  1. Exact LazyBear WaveTrend Oscillator: `compute_wavetrend_lazybear(hi, lo, cl)`
  2. TF-Direct scale-invariant Synthetic Aggregated Liquidations (`train_tf_direct_bundle`,
     `predict_tf_direct_liquidations`) requiring ONLY timeframe OHLCV + TBV + OI (zero extra
     REST endpoints).
  3. Post-Liquidation Trend Continuation (`WT_LIQ_TREND_CONT`) closed-candle setup scanner
     validated with 1m-exact Chandelier 3.5 ATR exits across IS, VAL, and untouched OOS.
"""
from __future__ import annotations

from functools import lru_cache
import math
from pathlib import Path
import pickle
from typing import Any, Sequence

import numpy as np
import pandas as pd

from . import LGB_PREDICT_LOCK

PKG_ROOT = Path(__file__).resolve().parents[1]
ROOT = PKG_ROOT.parent
DEFAULT_SYNTH_MODEL_PATH = PKG_ROOT / "models" / "synth_liq_tf_direct.pkl"

TF_DIRECT_LCOLS: tuple[str, ...] = (
    "bar_dn", "dn_atr", "body_dn", "low_wick", "neg_ret2",
    "brk_dn_6h", "brk_dn_24h", "brk_dn_72h", "brk_dn_168h",
    "qvol_oi", "ts_qvol_oi", "net_sell_oi", "dn_q_vel_oi",
    "oid_sum_oi", "oid_dn_oi", "oid_dn_w_oi", "swp_l_oi",
    "atrp", "clv", "delta_pct",
)

TF_DIRECT_SCOLS: tuple[str, ...] = (
    "bar_up", "up_atr", "body_up", "up_wick", "pos_ret2",
    "brk_up_6h", "brk_up_24h", "brk_up_72h", "brk_up_168h",
    "qvol_oi", "tb_qvol_oi", "net_buy_oi", "up_q_vel_oi",
    "oid_sum_oi", "oid_up_oi", "oid_up_w_oi", "swp_s_oi",
    "atrp", "clv", "delta_pct",
)


def tv_ema(src: np.ndarray, length: int) -> np.ndarray:
    """TradingView / Pine-compatible causal EMA."""
    arr = np.asarray(src, dtype=np.float64)
    n = len(arr)
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    out = np.empty(n, dtype=np.float64)
    a = 2.0 / (float(length) + 1.0)
    out[0] = arr[0]
    for i in range(1, n):
        out[i] = a * arr[i] + (1.0 - a) * out[i - 1]
    return out


def compute_wavetrend_lazybear(
    high: Sequence[float] | np.ndarray,
    low: Sequence[float] | np.ndarray,
    close: Sequence[float] | np.ndarray,
    n1: int = 10,
    n2: int = 21,
    s: int = 4,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Compute exact CoinGlass/TradingView LazyBear WaveTrend (wt1, wt2, wt1 - wt2)."""
    hi = np.asarray(high, dtype=np.float64)
    lo = np.asarray(low, dtype=np.float64)
    cl = np.asarray(close, dtype=np.float64)
    n = len(cl)
    if n == 0:
        z = np.zeros(0, dtype=np.float64)
        return z, z, z
    ap = (hi + lo + cl) / 3.0
    esa = tv_ema(ap, n1)
    d = np.maximum(tv_ema(np.abs(ap - esa), n1), 1e-12)
    ci = (ap - esa) / (0.015 * d)
    wt1 = tv_ema(ci, n2)
    wt2 = pd.Series(wt1).rolling(max(1, int(s)), min_periods=1).mean().to_numpy(dtype=np.float64)
    return wt1, wt2, wt1 - wt2


def _tf_bucket(tf_sec: int) -> str:
    if tf_sec <= 1800:
        return "15m"
    if tf_sec <= 5400:
        return "1H"
    if tf_sec <= 10800:
        return "2H"
    return "4H"


def _extract_candle_arrays(
    candles: Sequence[dict[str, Any]],
    oi_vals: Sequence[float] | np.ndarray | None,
    oi_is_coin: bool,
) -> dict[str, np.ndarray]:
    n = len(candles)
    if n == 0:
        z = np.zeros(0, dtype=np.float64)
        return {k: z for k in ("o", "h", "l", "c", "qvol", "tb_qvol", "oi_usd")}

    o = np.array([float(b.get("o", b.get("open", 0.0))) for b in candles], dtype=np.float64)
    h = np.array([float(b.get("h", b.get("high", 0.0))) for b in candles], dtype=np.float64)
    l = np.array([float(b.get("l", b.get("low", 0.0))) for b in candles], dtype=np.float64)
    c = np.array([float(b.get("c", b.get("close", 0.0))) for b in candles], dtype=np.float64)

    vol = np.array([float(b.get("vol", b.get("vol_base", 0.0)) or 0.0) for b in candles], dtype=np.float64)
    qvol = np.array(
        [float(b.get("qvol") or (vol[k] * c[k]) or 0.0) for k, b in enumerate(candles)],
        dtype=np.float64,
    )
    tb_qvol = np.empty(n, dtype=np.float64)
    for k, b in enumerate(candles):
        if b.get("taker_buy_qvol") is not None:
            tb_qvol[k] = float(b["taker_buy_qvol"])
        elif b.get("tbv") is not None:
            tb_qvol[k] = float(b["tbv"]) * max(c[k], 0.0)
        else:
            tb_qvol[k] = 0.5 * qvol[k]
    tb_qvol = np.clip(tb_qvol, 0.0, np.maximum(qvol, 0.0))

    raw_oi = (
        np.asarray(oi_vals[:n], dtype=np.float64)
        if oi_vals is not None and len(oi_vals) >= n
        else np.pad(np.asarray(oi_vals or [], dtype=np.float64), (0, max(0, n - len(oi_vals or []))), mode="constant")
    )
    raw_oi = np.where(np.isfinite(raw_oi) & (raw_oi > 0.0), raw_oi, np.nan)
    # Strictly causal forward fill (never .bfill()!) + tracked qvol fallback for zero/missing OI (F-15 / Q-7)
    oi_ff = pd.Series(raw_oi).ffill().to_numpy(dtype=np.float64)
    oi_usd = (oi_ff * np.maximum(c, 1e-9)) if oi_is_coin else oi_ff
    oi_valid = np.isfinite(oi_usd) & (oi_usd > 1e4)
    fallback_oi = np.maximum(qvol * 1.25, 1e6)
    oi_usd = np.where(oi_valid, oi_usd, fallback_oi)
    return {
        "o": o, "h": h, "l": l, "c": c,
        "qvol": qvol, "tb_qvol": tb_qvol, "oi_usd": oi_usd,
        "oi_fallback_mask": (~oi_valid).astype(np.float64),
    }


def compute_tf_direct_frame(
    candles: Sequence[dict[str, Any]],
    oi_vals: Sequence[float] | np.ndarray | None,
    tf_sec: int,
    oi_is_coin: bool = True,
) -> pd.DataFrame:
    """Build strictly causal TF-Direct feature frame from OHLCV + TBV + OI."""
    arr = _extract_candle_arrays(candles, oi_vals, oi_is_coin=oi_is_coin)
    o, h, l, c = arr["o"], arr["h"], arr["l"], arr["c"]
    qvol, tb_qvol, oi_usd = arr["qvol"], arr["tb_qvol"], arr["oi_usd"]
    n = len(c)
    if n == 0:
        return pd.DataFrame(columns=sorted(set(TF_DIRECT_LCOLS) | set(TF_DIRECT_SCOLS)))

    safe_o = np.maximum(o, 1e-9)
    safe_c = np.maximum(c, 1e-9)
    oi = np.maximum(oi_usd, 1e6)
    ts_qvol = np.maximum(0.0, qvol - tb_qvol)

    prev_c = np.roll(c, 1)
    prev_c[0] = c[0]
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))
    atr14 = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy(dtype=np.float64)
    atrp = atr14 / safe_c
    wt1, wt2, wt_hist = compute_wavetrend_lazybear(h, l, c)
    e233 = tv_ema(c, 233)

    ret_c = c / safe_o - 1.0
    bar_dn = np.maximum(0.0, (o - l) / safe_o)
    bar_up = np.maximum(0.0, (h - o) / safe_o)
    body_dn = np.maximum(0.0, (o - c) / safe_o)
    body_up = np.maximum(0.0, (c - o) / safe_o)
    low_wick = np.maximum(0.0, (np.minimum(o, c) - l) / safe_o)
    up_wick = np.maximum(0.0, (h - np.maximum(o, c)) / safe_o)

    df = pd.DataFrame({
        "o": o, "h": h, "l": l, "c": c,
        "oi_usd": oi_usd, "atr14": atr14, "atrp": atrp, "e233": e233,
        "wt1": wt1, "wt2": wt2, "wt_hist": wt_hist,
        "bar_dn": bar_dn, "bar_up": bar_up,
        "dn_atr": bar_dn / np.maximum(atrp, 1e-4),
        "up_atr": bar_up / np.maximum(atrp, 1e-4),
        "body_dn": body_dn, "body_up": body_up,
        "low_wick": low_wick, "up_wick": up_wick,
        "neg_ret2": np.minimum(ret_c, 0.0) ** 2,
        "pos_ret2": np.maximum(ret_c, 0.0) ** 2,
        "clv": np.where(h > l, ((c - l) - (h - c)) / np.maximum(h - l, 1e-9), 0.0),
        "delta_pct": np.where(qvol > 0.0, (2.0 * tb_qvol - qvol) / np.maximum(qvol, 1e-9) * 100.0, 0.0),
    })

    ls = pd.Series(l)
    hs = pd.Series(h)
    for hw in (6, 24, 72, 168):
        w = max(2, int(round(hw * 3600 / max(1, int(tf_sec)))))
        prev_min = ls.rolling(w, min_periods=1).min().shift(1).to_numpy(dtype=np.float64, copy=True)
        prev_max = hs.rolling(w, min_periods=1).max().shift(1).to_numpy(dtype=np.float64, copy=True)
        prev_min[0] = l[0]
        prev_max[0] = h[0]
        df[f"brk_dn_{hw}h"] = np.maximum(0.0, prev_min - l) / safe_c
        df[f"brk_up_{hw}h"] = np.maximum(0.0, h - prev_max) / safe_c

    d_oi = np.diff(oi_usd, prepend=oi_usd[0])
    oid = np.maximum(0.0, -d_oi)
    oid_dn = np.where(ret_c < 0.0, oid, 0.0)
    oid_up = np.where(ret_c > 0.0, oid, 0.0)
    oid_dn_w = oid_dn * np.minimum(2.5, np.abs(ret_c) / 0.004)
    oid_up_w = oid_up * np.minimum(2.5, np.abs(ret_c) / 0.004)

    df["qvol_oi"] = qvol / oi
    df["ts_qvol_oi"] = ts_qvol / oi
    df["tb_qvol_oi"] = tb_qvol / oi
    df["net_sell_oi"] = np.maximum(0.0, ts_qvol - tb_qvol) / oi
    df["net_buy_oi"] = np.maximum(0.0, tb_qvol - ts_qvol) / oi
    df["dn_q_vel_oi"] = (bar_dn * ts_qvol) / oi
    df["up_q_vel_oi"] = (bar_up * tb_qvol) / oi
    df["oid_sum_oi"] = oid / oi
    df["oid_dn_oi"] = oid_dn / oi
    df["oid_up_oi"] = oid_up / oi
    df["oid_dn_w_oi"] = oid_dn_w / oi
    df["oid_up_w_oi"] = oid_up_w / oi

    swp_l = np.zeros(n, dtype=np.float64)
    swp_s = np.zeros(n, dtype=np.float64)
    act_l: dict[int, float] = {}
    act_s: dict[int, float] = {}
    step = 0.0025
    tiers = ((0.008, 0.20), (0.014, 0.25), (0.022, 0.25), (0.038, 0.20), (0.065, 0.10))
    decay = 0.985 ** (max(1, int(tf_sec)) / 3600.0)
    doi_pos = np.maximum(0.0, d_oi)
    for idx in range(n):
        lk = int(math.floor(math.log(max(l[idx], 1e-6)) / step))
        hk = int(math.floor(math.log(max(h[idx], 1e-6)) / step))
        swp_l[idx] = sum(act_l.pop(k) for k in [k for k in act_l if k >= lk]) / oi[idx]
        swp_s[idx] = sum(act_s.pop(k) for k in [k for k in act_s if k <= hk]) / oi[idx]
        for k in list(act_l):
            act_l[k] *= decay
            if act_l[k] < oi[idx] * 1e-5:
                del act_l[k]
        for k in list(act_s):
            act_s[k] *= decay
            if act_s[k] < oi[idx] * 1e-5:
                del act_s[k]
        birth = 0.08 * qvol[idx] + 1.5 * doi_pos[idx]
        mid = 0.5 * (h[idx] + l[idx])
        for off, wt in tiers:
            kl = int(round(math.log(max(mid * (1.0 - off), 1e-6)) / step))
            ks = int(round(math.log(max(mid * (1.0 + off), 1e-6)) / step))
            if kl < lk:
                act_l[kl] = act_l.get(kl, 0.0) + birth * wt
            if ks > hk:
                act_s[ks] = act_s.get(ks, 0.0) + birth * wt
    df["swp_l_oi"] = swp_l
    df["swp_s_oi"] = swp_s
    df["oi_fallback_mask"] = arr["oi_fallback_mask"]
    return df


@lru_cache(maxsize=2)
def load_synth_liq_bundle(model_path: str = str(DEFAULT_SYNTH_MODEL_PATH)) -> dict[str, Any] | None:
    p = Path(model_path)
    if not p.exists():
        return None
    with open(p, "rb") as f:
        return pickle.load(f)


def predict_tf_direct_liquidations(
    candles: Sequence[dict[str, Any]],
    oi_vals: Sequence[float] | np.ndarray | None,
    tf_sec: int,
    oi_is_coin: bool = True,
    bundle: dict[str, Any] | None = None,
) -> dict[str, np.ndarray]:
    """Predict CoinGlass-parity synthetic Long/Short liquidation USD & trailing ranks causally."""
    df = compute_tf_direct_frame(candles, oi_vals, tf_sec=tf_sec, oi_is_coin=oi_is_coin)
    n = len(df)
    if n == 0:
        z = np.zeros(0, dtype=np.float64)
        return {k: z for k in ("synth_l", "synth_s", "synth_l_oi", "synth_s_oi", "synth_l_rk", "synth_s_rk", "wt1", "wt2", "wt_hist", "e233", "atr14")}

    mdl_bundle = bundle if bundle is not None else load_synth_liq_bundle()
    tf_k = _tf_bucket(int(tf_sec))
    models = (mdl_bundle or {}).get("models", {})
    pair_entry = models.get(tf_k) or models.get("1H") or (next(iter(models.values())) if models else None)

    oi = np.maximum(df["oi_usd"].to_numpy(dtype=np.float64), 1e6)
    if pair_entry is not None:
        l_cols = list(pair_entry["l_cols"])
        s_cols = list(pair_entry["s_cols"])
        with LGB_PREDICT_LOCK:
            pl = np.clip(pair_entry["mdl_l"].predict(df[l_cols].fillna(0.0)), 0.0, 12.5)
            ps = np.clip(pair_entry["mdl_s"].predict(df[s_cols].fillna(0.0)), 0.0, 12.5)
        synth_l = (np.expm1(pl) * float(pair_entry["cal_l"]) / 1e6) * oi
        synth_s = (np.expm1(ps) * float(pair_entry["cal_s"]) / 1e6) * oi
    else:
        synth_l = np.maximum(0.0, df["bar_dn"].to_numpy(dtype=np.float64) * oi * 0.05)
        synth_s = np.maximum(0.0, df["bar_up"].to_numpy(dtype=np.float64) * oi * 0.05)

    synth_l_oi = synth_l / oi
    synth_s_oi = synth_s / oi
    w_q = max(20, int(round(45 * 86400 / max(1, int(tf_sec)))))
    # Daily (45-bar) and coarser windows must not request 50 observations.
    min_p = min(w_q, 50, max(10, n // 3))
    synth_l_rk = pd.Series(synth_l_oi).rolling(w_q, min_periods=min_p).rank(pct=True).fillna(0.0).to_numpy(dtype=np.float64)
    synth_s_rk = pd.Series(synth_s_oi).rolling(w_q, min_periods=min_p).rank(pct=True).fillna(0.0).to_numpy(dtype=np.float64)

    def _causal_z96(vals: np.ndarray) -> np.ndarray:
        lp = pd.Series(np.log1p(np.maximum(0.0, vals)))
        prev = lp.shift(1)
        mu = prev.rolling(96, min_periods=20).mean()
        sd = prev.rolling(96, min_periods=20).std().clip(lower=0.15)
        return ((lp - mu) / sd).fillna(0.0).to_numpy(dtype=np.float64)

    synth_l_z96 = _causal_z96(synth_l)
    synth_s_z96 = _causal_z96(synth_s)
    tot_liq = np.maximum(synth_l + synth_s, 1.0)
    liq_skew = np.where((synth_l + synth_s) > 10.0, (synth_l - synth_s) / tot_liq, 0.0)
    cl_s = df["c"].astype(np.float64)
    ema21 = cl_s.ewm(span=21, adjust=False).mean().to_numpy(dtype=np.float64)
    ema55 = cl_s.ewm(span=55, adjust=False).mean().to_numpy(dtype=np.float64)

    return {
        "synth_l": synth_l,
        "synth_s": synth_s,
        "synth_l_oi": synth_l_oi,
        "synth_s_oi": synth_s_oi,
        "synth_l_rk": synth_l_rk,
        "synth_s_rk": synth_s_rk,
        "synth_l_z96": synth_l_z96,
        "synth_s_z96": synth_s_z96,
        "liq_skew": liq_skew,
        "ema21": ema21,
        "ema55": ema55,
        "wt1": df["wt1"].to_numpy(dtype=np.float64),
        "wt2": df["wt2"].to_numpy(dtype=np.float64),
        "wt_hist": df["wt_hist"].to_numpy(dtype=np.float64),
        "e233": df["e233"].to_numpy(dtype=np.float64),
        "atr14": df["atr14"].to_numpy(dtype=np.float64),
        "oi_fallback_mask": df["oi_fallback_mask"].to_numpy(dtype=np.float64),
    }


def extract_wt_liq_cont_setups_at(
    sym: str,
    tf_name: str,
    tf_sec: int,
    closed: Sequence[dict[str, Any]],
    synth_res: dict[str, np.ndarray],
    i: int,
    sp_frac: float,
    htf_dir: int | None = None,
    runner_mode: bool = False,
) -> list[dict[str, Any]]:
    """Evaluate closed bar i for 4H / confirmed 1H Post-Liquidation Trend Continuation."""
    if tf_name not in ("4H", "1H") or i < 240 or i >= len(closed):
        return []
    wt_h = synth_res["wt_hist"]
    cross_up = wt_h[i] > 0.0 and wt_h[i - 1] <= 0.0
    cross_dn = wt_h[i] < 0.0 and wt_h[i - 1] >= 0.0
    if not (cross_up or cross_dn):
        return []

    bar = closed[i]
    px = float(bar.get("c", bar.get("close", 0.0)))
    hi = float(bar.get("h", bar.get("high", px)))
    lo = float(bar.get("l", bar.get("low", px)))
    e233 = float(synth_res["e233"][i])
    atr = float(synth_res["atr14"][i])
    if px <= 0.0 or e233 <= 0.0 or atr <= 0.0:
        return []

    if tf_name == "4H":
        if cross_dn and px < e233:
            d, side = -1, "short"
            rk_win = synth_res["synth_l_rk"]
            z_win = synth_res.get("synth_l_z96")
        elif cross_up and px > e233:
            d, side = 1, "long"
            rk_win = synth_res["synth_s_rk"]
            z_win = synth_res.get("synth_s_z96")
        else:
            return []

        rk_p99 = float(np.max(rk_win[max(0, i - 12) : i + 1]))
        rk_p98 = float(np.max(rk_win[max(0, i - 10) : i + 1]))
        z_peak = float(np.max(z_win[max(0, i - 10) : i + 1])) if z_win is not None else 0.0
        if rk_p99 >= 0.99:
            exp_r, tier, norm_rk = 0.629, "P99", rk_p99
        elif rk_p98 >= 0.98:
            exp_r, tier, norm_rk = 0.476, "P98", rk_p98
        elif runner_mode and z_peak >= 1.25:
            exp_r, tier, norm_rk = 0.44, f"Z{z_peak:.2f}", rk_p98
        else:
            return []

        sl_pct = max((atr / px) * 2.5, sp_frac * 6.5, 0.020)
        setup_type, ttl_h, per_model_k = "WT_LIQ_TREND_CONT", 4, f"WT_LIQ_CONT_{tier}"
    else:
        # Verified 1H Archetype II sleeve: 4H HTF EMA233 aligned + P97+ or Z96>=1.40 with-trend liq + k_delay >= 1 + CLV >= +0.20 + aligned delta%
        if htf_dir not in (-1, 1):
            return []
        if htf_dir == -1 and cross_dn:
            d, side, rk_win = -1, "short", synth_res["synth_l_rk"]
            z_win = synth_res.get("synth_l_z96")
        elif htf_dir == 1 and cross_up:
            d, side, rk_win = 1, "long", synth_res["synth_s_rk"]
            z_win = synth_res.get("synth_s_z96")
        else:
            return []

        idx_hits = [j for j in range(max(0, i - 10), i + 1) if float(rk_win[j]) >= 0.97 or (runner_mode and z_win is not None and float(z_win[j]) >= 1.40)]
        if not idx_hits or (i - idx_hits[-1]) < 1:
            return []
        norm_rk = float(np.max(rk_win[max(0, i - 10) : i]))

        clv = (2.0 * px - hi - lo) / max(hi - lo, 1e-9)
        if (d * clv) < 0.20:
            return []

        vol_b = float(bar.get("vol", bar.get("vol_base", bar.get("volume", 0.0))) or 0.0)
        qvol = float(bar.get("qvol") or bar.get("quoteVolume") or (vol_b * px) or 0.0)
        if bar.get("taker_buy_qvol") is not None:
            tbq = float(bar["taker_buy_qvol"])
        elif bar.get("takerBuyQuoteVolume") is not None:
            tbq = float(bar["takerBuyQuoteVolume"])
        elif bar.get("tbv") is not None:
            tbq = float(bar["tbv"]) * px
        else:
            tbq = 0.5 * qvol
        delta_pct = (2.0 * tbq / qvol - 1.0) * 100.0 if qvol > 0.0 else 0.0
        if (d * delta_pct) <= 0.0:
            return []

        exp_r, tier = 0.45, "P97_K1"
        sl_pct = max((atr / px) * 2.5, sp_frac * 6.5, 0.012)
        setup_type, ttl_h, per_model_k = "WT_LIQ_1H_CONT", 2, "WT_LIQ_1H_P97_K1"

    if sl_pct > 0.08 or (sp_frac / max(sl_pct, 1e-9)) > 0.16:
        return []

    r_mult = 20.0 if runner_mode else 5.0
    trail_rule = "STEP_LOCK_RUNNER" if runner_mode else "CHANDELIER_35"
    return [{
        "sym": sym,
        "tf": tf_name,
        "tf_sec": tf_sec,
        "setup_type": setup_type,
        "order_type": "MARKET",
        "side": side,
        "d": d,
        "entry": px,
        "sl": px * (1.0 - d * sl_pct),
        "tp": px * (1.0 + d * r_mult * sl_pct),
        "sl_pct": sl_pct,
        "r_mult": r_mult,
        "trail_rule": trail_rule,
        "ttl_h": ttl_h,
        "norm": round(norm_rk, 4),
        "tier": tier,
        "expected_r": exp_r,
        "er_thr": 0.25,
        "ml_pass": True,
        "ml_pass_label": "RULE_BASED",
        "signal_source": "RULE_BASED",
        "confluence_votes": 0,
        "total_models": 0,
        "per_model": {per_model_k: exp_r},
    }]


def extract_ema_shelf_liq_setups_at(
    sym: str,
    tf_name: str,
    tf_sec: int,
    closed: Sequence[dict[str, Any]],
    synth_res: dict[str, np.ndarray],
    i: int,
    sp_frac: float,
    runner_mode: bool = True,
) -> list[dict[str, Any]]:
    """Evaluate closed 4H bar i for dual-validated EMA21/EMA55 shelf defense + liquidation flush MR bounce."""
    if tf_name != "4H" or i < 240 or i >= len(closed):
        return []
    ema21_arr = synth_res.get("ema21")
    ema55_arr = synth_res.get("ema55")
    if ema21_arr is None or ema55_arr is None:
        return []

    bar = closed[i]
    px = float(bar.get("c", bar.get("close", 0.0)))
    hi = float(bar.get("h", bar.get("high", px)))
    lo = float(bar.get("l", bar.get("low", px)))
    e233 = float(synth_res["e233"][i])
    e21 = float(ema21_arr[i])
    e55 = float(ema55_arr[i])
    atr = float(synth_res["atr14"][i])
    if px <= 0.0 or e233 <= 0.0 or atr <= 0.0 or e21 <= 0.0 or e55 <= 0.0:
        return []

    clv = (2.0 * px - hi - lo) / max(hi - lo, 1e-9)
    z_l = float(np.max(synth_res["synth_l_z96"][max(0, i - 1) : i + 1])) if "synth_l_z96" in synth_res else 0.0
    z_s = float(np.max(synth_res["synth_s_z96"][max(0, i - 1) : i + 1])) if "synth_s_z96" in synth_res else 0.0
    rk_l = float(np.max(synth_res["synth_l_rk"][max(0, i - 1) : i + 1]))
    rk_s = float(np.max(synth_res["synth_s_rk"][max(0, i - 1) : i + 1]))

    # Long pullback defense at EMA21/55 shelf above EMA233 with long flush absorption (Z>=1.0 or P85+)
    long_touch = px > e233 and e21 >= e55 and (lo <= e55 * 1.005 or lo <= e21 * 1.003) and px >= e21 * 0.996 and clv >= 0.10
    short_touch = px < e233 and e21 <= e55 and (hi >= e55 * 0.995 or hi >= e21 * 0.997) and px <= e21 * 1.004 and clv <= -0.10

    if long_touch and (z_l >= 1.0 or rk_l >= 0.85):
        d, side, norm_rk = 1, "long", rk_l
        tier = f"EMA_SHELF_Z{z_l:.2f}"
    elif short_touch and (z_s >= 1.0 or rk_s >= 0.85):
        d, side, norm_rk = -1, "short", rk_s
        tier = f"EMA_SHELF_Z{z_s:.2f}"
    else:
        return []

    sl_pct = max((atr / px) * 2.5, sp_frac * 6.5, 0.015)
    if sl_pct > 0.08 or (sp_frac / max(sl_pct, 1e-9)) > 0.16:
        return []

    r_mult = 20.0 if runner_mode else 5.0
    trail_rule = "STEP_LOCK_RUNNER" if runner_mode else "CHANDELIER_35"
    exp_r = 0.48
    return [{
        "sym": sym,
        "tf": tf_name,
        "tf_sec": tf_sec,
        "setup_type": "EMA_SHELF_LIQ_BOUNCE",
        "order_type": "MARKET",
        "side": side,
        "d": d,
        "entry": px,
        "sl": px * (1.0 - d * sl_pct),
        "tp": px * (1.0 + d * r_mult * sl_pct),
        "sl_pct": sl_pct,
        "r_mult": r_mult,
        "trail_rule": trail_rule,
        "ttl_h": 4,
        "norm": round(norm_rk, 4),
        "tier": tier,
        "expected_r": exp_r,
        "er_thr": 0.25,
        "ml_pass": True,
        "ml_pass_label": "RULE_BASED",
        "signal_source": "RULE_BASED",
        "confluence_votes": 0,
        "total_models": 0,
        "per_model": {"EMA_SHELF_LIQ_BOUNCE": exp_r},
    }]
