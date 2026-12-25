"""Exhaustive Zero-Leakage Bidirectional (Reversal + Continuation, Long + Short) Discovery & Validation.

Fast numpy-indexed causal engine across ALL 48 live :3058 assets & 3 independent archives (zero narrative dependency):
  A) 542d Real CoinGlass Aggregated Liquidations (2025-07-01..2026-12-24, 48 assets, Crypto+TradFi)
     - Chronological split (12h purge): IS < 2026-06-27, OOS >= 2026-06-27T12:00Z
  B) 105d Derivative Context + 75d Spot Delta (2026-09-10..2026-12-24, 48 ctx / 30 spot_delta assets)
     - Chronological split (12h purge): IS < 2026-11-16, OOS >= 2026-11-16T12:00Z
  C) 5.2Y 30m Multi-Cycle Archive (2021-09-01..2026-12-05, 33 assets in terminal_liq_dump/30M)
     - Chronological 3-way split (12h purge): IS <= 2024, VAL = 2025, OOS = 2026

Strict controls:
  - Causal bars only (past-only rolling z-scores/medians, H4 EMA updated only on closed 4H bar <= bar_close).
  - Entry at next bar OPEN (op[conf+1]), pessimistic SL-first intrabar tie-break.
  - StructSL clamped [2.0*ATR14, 4.5*ATR14], 10bp RT fee + 0.10R stop slippage (plus 20bp stress).
  - Reports n, WR%, totR, avgR, PF, MDD, annualized Sharpe, DSR (M=40 trials), ex-best-day (exTopD),
    IS/VAL/OOS breakdown, Bull vs Bear (BTC >= vs < H4 EMA233), and Crypto vs TradFi cohort attribution.
"""
from __future__ import annotations

import glob
import math
import sys
import warnings
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd
from scipy.stats import norm

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

LIQ_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
CTX_DIR = LIQ_DIR / "context"
SD_DIR = REPO / "historical_data" / "coinglass_spot_delta"
TLD_DIR = REPO / "historical_data" / "terminal_liq_dump" / "30M"

TRADFI_SYMS = {"NVDA", "GOOGL", "INTC", "MSTR", "QQQ", "TQQQ", "SPCX", "XAU", "XAG", "PAXG", "CL", "BZ", "COPPER", "XPD", "XPT"}
TWINS = {"XAU": "GOLD", "PAXG": "GOLD", "CL": "OIL", "BZ": "OIL"}

TS_542_SPLIT = int(pd.Timestamp("2026-06-27T00:00:00Z").timestamp())
TS_105_SPLIT = int(pd.Timestamp("2026-11-16T00:00:00Z").timestamp())
TS_5Y_VAL = int(pd.Timestamp("2025-01-01T00:00:00Z").timestamp())
TS_5Y_OOS = int(pd.Timestamp("2026-01-01T00:00:00Z").timestamp())
PURGE_SEC = 12 * 3600
N_TRIALS_DSR = 40


def compute_atr14(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray) -> np.ndarray:
    n = len(cl)
    tr = np.zeros(n)
    tr[0] = hi[0] - lo[0]
    tr[1:] = np.maximum(hi[1:] - lo[1:], np.maximum(np.abs(hi[1:] - cl[:-1]), np.abs(lo[1:] - cl[:-1])))
    atr = np.zeros(n)
    if n >= 14:
        atr[13] = tr[:14].mean()
        for i in range(14, n):
            atr[i] = (atr[i - 1] * 13.0 + tr[i]) / 14.0
    return atr


def compute_ema(vals: np.ndarray, span: int) -> np.ndarray:
    a = 2.0 / (span + 1.0)
    out = np.empty_like(vals, dtype=float)
    out[0] = vals[0]
    for i in range(1, len(vals)):
        out[i] = a * vals[i] + (1.0 - a) * out[i - 1]
    return out


def fast_posmed_z(arr: np.ndarray, win: int = 288) -> np.ndarray:
    """Fast causal rolling log1p(x/med_pos) Z-score (exact parity on liquidations)."""
    n = len(arr)
    out = np.full(n, np.nan)
    # Fast path: only evaluate bars strictly above 0 with finite value
    nz = np.flatnonzero(np.isfinite(arr) & (arr > 0))
    for i in nz:
        if i < win:
            continue
        h = arr[i - win:i]
        p = h[h > 0]
        if len(p) < 10:
            continue
        med = float(np.median(p))
        if med <= 0:
            continue
        y = np.log1p(h / med)
        out[i] = (math.log1p(arr[i] / med) - float(np.mean(y))) / max(0.15, float(np.std(y)))
    return out


def fast_posmed_z_candidates(arr: np.ndarray, mask: np.ndarray, win: int = 288) -> np.ndarray:
    """Vector-masked version: computes exact posmed_z ONLY on pre-filtered bars."""
    n = len(arr)
    out = np.full(n, np.nan)
    for i in np.flatnonzero(mask & np.isfinite(arr) & (arr > 0)):
        if i < win:
            continue
        h = arr[i - win:i]
        p = h[h > 0]
        if len(p) < 10:
            continue
        med = float(np.median(p))
        if med <= 0:
            continue
        y = np.log1p(h / med)
        out[i] = (math.log1p(arr[i] / med) - float(np.mean(y))) / max(0.15, float(np.std(y)))
    return out


def bar_log_vol_z(qv: np.ndarray, win: int = 48) -> np.ndarray:
    lv = np.log1p(np.maximum(0.0, np.where(np.isfinite(qv), qv, 0.0)))
    s = pd.Series(lv)
    mu = s.rolling(win, min_periods=20).mean().shift(1).to_numpy()
    sd = np.maximum(1e-9, s.rolling(win, min_periods=20).std(ddof=0).shift(1).to_numpy())
    return (lv - mu) / sd


def dsr_prob(sr: float, n_obs: int, skew: float, kurt: float, n_trials: int = N_TRIALS_DSR) -> float:
    if n_obs < 10 or not np.isfinite(sr):
        return 0.0
    emc = 0.5772156649
    sr_star = 0.0 if n_trials <= 1 else (
        (1.0 - emc) * norm.ppf(1.0 - 1.0 / n_trials)
        + emc * norm.ppf(1.0 - 1.0 / (n_trials * math.e))
    ) / math.sqrt(n_obs)
    ds = max(1e-9, 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * (sr ** 2))
    return float(norm.cdf((sr - sr_star) * math.sqrt(n_obs - 1) / math.sqrt(ds)))


def sim_trade(
    op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, atr: np.ndarray, ts: np.ndarray,
    idx0: int, side: str, sl_orig: float, *,
    tp_r: float = 6.0,
    use_chand: bool = True,
    pre_rungs: tuple[tuple[float, float], ...] = ((1.75, 0.05), (1.50, -0.50)),
    chand_mult: float = 3.25,
    chand_floor_r: float = 0.35,
    rt_bp: float = 10.0,
    slip_r: float = 0.10,
    max_hold: int = 240,
) -> tuple[float, int, float]:
    ep = float(op[idx0])
    if not (np.isfinite(ep) and ep > 0):
        return np.nan, int(ts[idx0]), 0.0
    is_s = side == "short"
    risk = (sl_orig - ep) if is_s else (ep - sl_orig)
    if risk <= 1e-12:
        return np.nan, int(ts[idx0]), 0.0
    sl = sl_orig
    tp = (ep - tp_r * risk) if is_s else (ep + tp_r * risk)
    cost_r = (rt_bp / 10000.0) * ep / risk
    max_r = 0.0
    end_idx = min(len(cl), idx0 + max_hold) if max_hold > 0 else len(cl)
    for k in range(idx0, end_idx):
        if is_s:
            if hi[k] >= sl:
                raw = (ep - sl) / risk
                slp = slip_r if raw < -0.05 else 0.0
                return raw - cost_r - slp, int(ts[k]), max_r
            if lo[k] <= tp:
                return tp_r - cost_r, int(ts[k]), max(max_r, tp_r)
            fav = (ep - lo[k]) / risk
            if fav > max_r:
                max_r = fav
            for trig, lck in pre_rungs:
                if max_r >= trig:
                    cand = ep - lck * risk
                    if cand < sl:
                        sl = cand
            if use_chand and max_r >= 2.0 and atr[k] > 0:
                mlo = float(np.min(lo[max(idx0, k - 14):k + 1]))
                cand = min(ep - chand_floor_r * risk, mlo + chand_mult * atr[k])
                if cand < sl - 0.15 * risk:
                    sl = cand
        else:
            if lo[k] <= sl:
                raw = (sl - ep) / risk
                slp = slip_r if raw < -0.05 else 0.0
                return raw - cost_r - slp, int(ts[k]), max_r
            if hi[k] >= tp:
                return tp_r - cost_r, int(ts[k]), max(max_r, tp_r)
            fav = (hi[k] - ep) / risk
            if fav > max_r:
                max_r = fav
            for trig, lck in pre_rungs:
                if max_r >= trig:
                    cand = ep + lck * risk
                    if cand > sl:
                        sl = cand
            if use_chand and max_r >= 2.0 and atr[k] > 0:
                mhi = float(np.max(hi[max(idx0, k - 14):k + 1]))
                cand = max(ep + chand_floor_r * risk, mhi - chand_mult * atr[k])
                if cand > sl + 0.15 * risk:
                    sl = cand
    ek = end_idx - 1
    raw = ((ep - cl[ek]) if is_s else (cl[ek] - ep)) / risk
    return raw - cost_r, int(ts[ek]), max_r


def prep_asset(df: pd.DataFrame, *, sym: str, btc_map: dict[str, dict[int, float]], fast_mask_only: bool = False) -> dict[str, Any]:
    ts = df["ts"].to_numpy(np.int64)
    op = df["open"].to_numpy(float)
    hi = df["high"].to_numpy(float)
    lo = df["low"].to_numpy(float)
    cl = df["close"].to_numpy(float)
    qv = df["qvol"].to_numpy(float)
    slq = df["short_liq_usd"].to_numpy(float)
    llq = df["long_liq_usd"].to_numpy(float)
    fbp = df["fund_bp"].to_numpy(float) if "fund_bp" in df.columns else np.full(len(df), np.nan)
    n = len(df)
    atr = compute_atr14(hi, lo, cl)
    vz = bar_log_vol_z(qv, 48)

    h4_idx = ts // 14400
    h4_df = pd.DataFrame({"hb": h4_idx, "cl": cl}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
    hbs = h4_df["hb"].to_numpy(np.int64)
    hcs = h4_df["cl"].to_numpy(float)
    e233_m = dict(zip(hbs, compute_ema(hcs, 233)))
    e233 = np.array([e233_m.get(int(b) - 1, np.nan) for b in h4_idx], dtype=float)

    day = ts // 86400
    wk = (ts - 345600) // 604800
    tp3 = (hi + lo + cl) / 3.0
    d_vw = np.full(n, np.nan); d_vsd = np.full(n, np.nan); w_vw = np.full(n, np.nan)
    cv = cpv = cp2 = 0.0; cur_d = -1
    wv = wpv = 0.0; cur_w = -1
    for i in range(n):
        if day[i] != cur_d:
            cur_d = int(day[i]); cv = cpv = cp2 = 0.0
        if wk[i] != cur_w:
            cur_w = int(wk[i]); wv = wpv = 0.0
        v = qv[i] if np.isfinite(qv[i]) and qv[i] > 0 else 0.0
        cv += v; cpv += tp3[i] * v; cp2 += tp3[i] * tp3[i] * v
        wv += v; wpv += tp3[i] * v
        if cv > 0:
            m = cpv / cv
            d_vw[i] = m
            d_vsd[i] = math.sqrt(max(0.0, cp2 / cv - m * m))
        if wv > 0:
            w_vw[i] = wpv / wv

    w_pct = (cl / np.maximum(1e-9, w_vw) - 1.0) * 100.0
    rng = np.maximum(1e-9, hi - lo)
    clv = (cl - lo) / rng
    up_wick = (hi - np.maximum(op, cl)) / rng
    dn_wick = (np.minimum(op, cl) - lo) / rng
    sc = pd.Series(cl)
    ret48 = (sc / sc.shift(48) - 1.0).to_numpy() * 100.0

    # Pre-filter liquidations on 5.2Y to keep runtime < 15s (only compute full Z when vz>=0.8 OR stretched OR existing CG Z>=1.2!)
    if fast_mask_only and "short_z" in df.columns and "long_z" in df.columns:
        cm = (vz >= 0.9) | (np.abs(w_pct) >= 1.5) | (df["short_z"].to_numpy(float) >= 1.0) | (df["long_z"].to_numpy(float) >= 1.0)
        sz = fast_posmed_z_candidates(slq, cm, 288)
        lz = fast_posmed_z_candidates(llq, cm, 288)
    else:
        sz = fast_posmed_z(slq, 288)
        lz = fast_posmed_z(llq, 288)

    s_slq = pd.Series(slq)
    prev6_hi = pd.Series(hi).shift(1).rolling(6).max().to_numpy()
    prev6_slq_max = s_slq.shift(1).rolling(6).max().to_numpy()
    sliq_p90 = s_slq.shift(1).rolling(48 * 14, min_periods=100).quantile(0.90).to_numpy()

    fd = df["fut_delta_usd"].to_numpy(float) if "fut_delta_usd" in df.columns else (
        df["delta"].to_numpy(float) * cl if "delta" in df.columns else np.full(n, np.nan)
    )
    prem = df["prem_close_bp"].to_numpy(float) if "prem_close_bp" in df.columns else np.full(n, np.nan)
    sd_usd = df["spot_delta_usd"].to_numpy(float) if "spot_delta_usd" in df.columns else np.full(n, np.nan)
    fd_4h = pd.Series(fd).rolling(8).sum().to_numpy()
    sd_4h = pd.Series(sd_usd).rolling(8).sum().to_numpy()
    oi = df["oi_usd"].to_numpy(float) if "oi_usd" in df.columns else np.full(n, np.nan)
    d_oi_4h = (pd.Series(oi) / pd.Series(oi).shift(8).clip(lower=1e-9) - 1.0).to_numpy() * 100.0
    top_ls = df["top_ls"].to_numpy(float) if "top_ls" in df.columns else np.full(n, np.nan)
    d_top_4h = pd.Series(top_ls).diff(8).to_numpy()
    fp_abs_b = df["cg_abs_b"].to_numpy(bool) if "cg_abs_b" in df.columns else np.zeros(n, dtype=bool)
    fp_abs_s = df["cg_abs_s"].to_numpy(bool) if "cg_abs_s" in df.columns else np.zeros(n, dtype=bool)
    fp_div_s = df["cg_div_s"].to_numpy(bool) if "cg_div_s" in df.columns else np.zeros(n, dtype=bool)
    fp_div_b = df["cg_div_b"].to_numpy(bool) if "cg_div_b" in df.columns else np.zeros(n, dtype=bool)

    s_f = pd.Series(fbp)
    f_mu = s_f.shift(1).rolling(288, min_periods=48).mean().to_numpy()
    f_sd = np.maximum(0.05, s_f.shift(1).rolling(288, min_periods=48).std(ddof=0).to_numpy())
    fz = (fbp - f_mu) / f_sd

    return {
        "sym": sym, "is_tradfi": sym in TRADFI_SYMS, "twin": TWINS.get(sym, sym), "n": n,
        "ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "atr": atr, "qv": qv, "vz": vz,
        "slq": slq, "llq": llq, "sz": sz, "lz": lz, "fbp": fbp, "fz": fz,
        "e233": e233, "d_vw": d_vw, "d_vsd": d_vsd, "w_vw": w_vw, "w_pct": w_pct,
        "clv": clv, "up_wick": up_wick, "dn_wick": dn_wick, "ret48": ret48,
        "prev6_hi": prev6_hi, "prev6_slq_max": prev6_slq_max, "sliq_p90": sliq_p90,
        "fd": fd, "prem": prem, "sd_usd": sd_usd, "fd_4h": fd_4h, "sd_4h": sd_4h,
        "d_oi_4h": d_oi_4h, "d_top_4h": d_top_4h,
        "fp_abs_b": fp_abs_b, "fp_abs_s": fp_abs_s, "fp_div_s": fp_div_s, "fp_div_b": fp_div_b,
        "btc_r30": np.array([btc_map["r30"].get(int(t), np.nan) for t in ts]),
        "btc_bear": np.array([btc_map["bear"].get(int(t), np.nan) for t in ts]),
        "mkt_imb_4h": np.array([btc_map["imb4"].get(int(t), np.nan) for t in ts]),
        "mkt_imb_24h": np.array([btc_map["imb24"].get(int(t), np.nan) for t in ts]),
        "btc_flush": np.array([btc_map["flush"].get(int(t), 0) for t in ts], dtype=int),
    }


def eval_strategy_bos(
    assets: list[dict[str, Any]], *,
    name: str,
    side: str,
    mask_fn: Callable[[dict[str, Any]], np.ndarray],
    confirm_mode: str = "bos",
    confirm_extra_fn: Callable[[dict[str, Any], int, int], bool] | None = None,
    ttl: int = 12,
    tp_r: float = 6.0,
    use_chand: bool = True,
    pre_rungs: tuple[tuple[float, float], ...] = ((1.75, 0.05), (1.50, -0.50)),
    max_hold: int = 240,
    cap: int = 6,
    split_ts: int,
    split_val_ts: int | None = None,
    purge_sec: int = PURGE_SEC,
) -> dict[str, Any]:
    raw_sigs: list[dict[str, Any]] = []
    bars_map: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
    is_s = side == "short"

    for a in assets:
        n = a["n"]
        bars_map[a["sym"]] = (a["ts"], a["op"], a["hi"], a["lo"], a["cl"], a["atr"])
        ts, op, hi, lo, cl, atr, vz = a["ts"], a["op"], a["hi"], a["lo"], a["cl"], a["atr"], a["vz"]
        eff_ttl = (ttl // 2) if a["is_tradfi"] else ttl
        msk = np.asarray(mask_fn(a), dtype=bool)
        msk[:300] = False
        msk[-4:] = False
        idxs = np.flatnonzero(msk)
        skip_until = -1
        for i in idxs:
            if i < skip_until:
                continue
            spk_hi, spk_lo = float(hi[i]), float(lo[i])
            conf = -1
            if confirm_mode == "direct":
                conf = int(i)
            else:
                for j in range(int(i) + 1, min(n - 2, int(i) + 1 + eff_ttl)):
                    hit = (cl[j] < spk_lo) if is_s else (cl[j] > spk_hi)
                    if hit and np.isfinite(vz[j]) and vz[j] >= -0.5:
                        conf = j
                        break
            if conf < 0:
                continue
            if confirm_extra_fn and not confirm_extra_fn(a, int(i), conf):
                skip_until = conf + 1
                continue
            ep = float(op[conf + 1])
            at = float(atr[conf])
            if not (np.isfinite(ep) and ep > 0 and np.isfinite(at) and at > 0):
                skip_until = conf + 1
                continue
            d_st = ((spk_hi + 0.25 * at) - ep) if is_s else (ep - (spk_lo - 0.25 * at))
            sd = max(2.0 * at, min(4.5 * at, d_st))
            if sd <= 1e-12:
                skip_until = conf + 1
                continue
            sl0 = (ep + sd) if is_s else (ep - sd)
            raw_sigs.append({
                "sym": a["sym"], "is_tradfi": a["is_tradfi"], "twin": a["twin"],
                "ts": int(ts[conf + 1]), "day": int(ts[conf + 1] // 86400),
                "idx": conf + 1, "sl0": float(sl0),
                "btc_bear": bool(a["btc_bear"][conf] == 1.0) if np.isfinite(a["btc_bear"][conf]) else True,
            })
            skip_until = conf + 2

    raw_sigs.sort(key=lambda r: r["ts"])
    open_p: list[tuple[int, str, str]] = []
    kept: list[dict[str, Any]] = []
    for s in raw_sigs:
        open_p = [p for p in open_p if p[0] > s["ts"]]
        if any(p[1] == s["sym"] or p[2] == s["twin"] for p in open_p) or len(open_p) >= cap:
            continue
        ts, op, hi, lo, cl, atr = bars_map[s["sym"]]
        r10, xts, _ = sim_trade(op, hi, lo, cl, atr, ts, s["idx"], side, s["sl0"], tp_r=tp_r, use_chand=use_chand, pre_rungs=pre_rungs, max_hold=max_hold, rt_bp=10.0, slip_r=0.10)
        r20, _, _ = sim_trade(op, hi, lo, cl, atr, ts, s["idx"], side, s["sl0"], tp_r=tp_r, use_chand=use_chand, pre_rungs=pre_rungs, max_hold=max_hold, rt_bp=20.0, slip_r=0.10)
        if not np.isfinite(r10):
            continue
        open_p.append((xts, s["sym"], s["twin"]))
        kept.append({**s, "r10": r10, "r20": r20, "xts": xts, "xday": xts // 86400})

    if not kept:
        return {"name": name, "side": side, "all": {"n": 0}}
    tdf = pd.DataFrame(kept)

    def _stats(sub: pd.DataFrame, col: str = "r10") -> dict[str, Any]:
        if len(sub) < 3:
            return {"n": len(sub), "tot": round(float(sub[col].sum()), 1) if len(sub) else 0.0, "wr": 0.0, "pf": 0.0, "mdd": 0.0, "dsr": 0.0, "sh": 0.0, "exTop": 0.0}
        a = sub[col].to_numpy(float)
        eq = np.cumsum(a)
        mdd = float(np.max(np.maximum.accumulate(np.concatenate([[0.0], eq])) - np.concatenate([[0.0], eq])))
        pf = float(a[a > 0].sum() / max(1e-9, abs(a[a < 0].sum())))
        dm = sub.groupby("xday")[col].sum()
        days = range(int(dm.index.min()), int(dm.index.max()) + 1)
        da = np.array([float(dm.get(d, 0.0)) for d in days])
        sr_d = float(da.mean() / max(1e-9, da.std(ddof=1)))
        sh_ann = sr_d * math.sqrt(365.0)
        dsr = dsr_prob(sr_d, len(da), float(pd.Series(da).skew()), float(pd.Series(da).kurtosis() + 3.0), N_TRIALS_DSR)
        top_d = float(dm.max()) if len(dm) else 0.0
        return {
            "n": len(sub), "wr": round(100 * float((a > 0).mean()), 1), "tot": round(float(a.sum()), 1),
            "avg": round(float(a.mean()), 3), "pf": round(pf, 2), "mdd": round(mdd, 1),
            "sh": round(sh_ann, 2), "dsr": round(dsr, 2), "exTop": round(float(a.sum() - top_d), 1),
        }

    is_df = tdf[tdf["ts"] < (split_val_ts if split_val_ts else split_ts)]
    va_df = tdf[(tdf["ts"] >= split_val_ts + purge_sec) & (tdf["ts"] < split_ts)] if split_val_ts else None
    oo_df = tdf[tdf["ts"] >= split_ts + purge_sec]
    return {
        "name": name, "side": side, "all": _stats(tdf, "r10"), "s20": _stats(tdf, "r20"),
        "is": _stats(is_df), "val": (_stats(va_df) if va_df is not None else None), "oos": _stats(oo_df),
        "bull": _stats(tdf[~tdf["btc_bear"]]), "bear": _stats(tdf[tdf["btc_bear"]]),
        "crypto": _stats(tdf[~tdf["is_tradfi"]]), "tradfi": _stats(tdf[tdf["is_tradfi"]]),
    }


def print_row(res: dict[str, Any]) -> None:
    a = res["all"]
    if a["n"] == 0:
        print(f"  {res['name']:32s} | n=0", flush=True)
        return
    s2 = res["s20"]; is_s = res["is"]; oo_s = res["oos"]
    val_str = f" VAL={res['val']['tot']:+5.1f}({res['val']['pf']:.2f})" if res["val"] is not None else ""
    print(
        f"  {res['name']:32s} [{res['side'][0].upper()}] | n={a['n']:4d} WR={a['wr']:4.1f}% tot={a['tot']:+6.1f}R PF={a['pf']:.2f} MDD={a['mdd']:5.1f} Sh={a['sh']:+5.2f} DSR={a['dsr']:.2f} exT={a['exTop']:+5.1f}"
        f" | 20bp={s2['tot']:+5.1f}({s2['pf']:.2f}) | IS={is_s['tot']:+5.1f}({is_s['n']}){val_str} OOS={oo_s['tot']:+5.1f}({oo_s['n']},PF={oo_s['pf']:.2f},exT={oo_s['exTop']:+5.1f})"
        f" | Bull={res['bull']['tot']:+5.1f}({res['bull']['n']}) Bear={res['bear']['tot']:+5.1f}({res['bear']['n']})"
        f" | Cr={res['crypto']['tot']:+5.1f} Tf={res['tradfi']['tot']:+5.1f}",
        flush=True,
    )


def build_btc_context(dfs: dict[str, pd.DataFrame], *, fast_btc_only: bool = False) -> dict[str, dict[int, float]]:
    mkt = None
    for df in dfs.values():
        s = df.set_index("ts")[["short_liq_usd", "long_liq_usd"]]
        mkt = s if mkt is None else mkt.add(s, fill_value=0.0)
    mkt = mkt.sort_index()
    s4 = mkt["short_liq_usd"].rolling(8).sum(); l4 = mkt["long_liq_usd"].rolling(8).sum()
    s24 = mkt["short_liq_usd"].rolling(48).sum(); l24 = mkt["long_liq_usd"].rolling(48).sum()
    imb4 = ((s4 - l4) / (s4 + l4 + 1.0)).to_dict()
    imb24 = ((s24 - l24) / (s24 + l24 + 1.0)).to_dict()

    bdf = dfs["BTC"].sort_values("ts").reset_index(drop=True)
    bts = bdf["ts"].to_numpy(np.int64)
    bc = bdf["close"].to_numpy(float)
    b_ll = bdf["long_liq_usd"].to_numpy(float)
    blz = fast_posmed_z(b_ll, 288)
    h4_idx = bts // 14400
    h4_df = pd.DataFrame({"hb": h4_idx, "cl": bc}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
    ema_m = dict(zip(h4_df["hb"].to_numpy(np.int64), compute_ema(h4_df["cl"].to_numpy(float), 233)))
    r30 = {}; bear = {}; flush = {}
    for i in range(len(bc)):
        t = int(bts[i])
        r30[t] = (bc[i] / bc[i - 1] - 1.0) * 100.0 if (i > 0 and bc[i - 1] > 0) else 0.0
        eb = ema_m.get(int(h4_idx[i]) - 1, np.nan)
        bear[t] = 1.0 if (np.isfinite(eb) and bc[i] < eb) else (0.0 if np.isfinite(eb) else np.nan)
        flush[t] = 1 if any((i - k >= 0 and np.isfinite(blz[i - k]) and blz[i - k] >= 2.5) for k in range(3)) else 0
    return {"r30": r30, "bear": bear, "imb4": imb4, "imb24": imb24, "flush": flush}


def common_specs(prefix: str = "") -> list[tuple[Any, ...]]:
    def _c_r0b_btcr30(a, wi, ci):
        if (a["cl"][ci] - a["lo"][ci]) / max(1e-12, a["hi"][ci] - a["lo"][ci]) <= 0.18:
            return False
        if a["sym"] != "BTC" and np.isfinite(a["btc_r30"][ci]) and a["btc_r30"][ci] > 0.8:
            return False
        return True

    return [
        # Baseline LIVE Champion C Short
        (f"{prefix}S_REV_C6_BASE", "short", lambda a: (a["sz"] > 1.75) & (a["cl"] < a["e233"]) & (a["vz"] >= 1.5) & ((~np.isfinite(a["fbp"])) | (a["fbp"] >= 0.0)) & (a["d_vsd"] > 0) & (a["cl"] > a["d_vw"]) & (a["hi"] >= a["d_vw"] + 1.1 * a["d_vsd"]) & ~((np.isfinite(a["mkt_imb_24h"])) & (a["mkt_imb_24h"] > 0.30)), "bos", _c_r0b_btcr30, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        # F2: Short Reversals Narrative-Independent / Rollover
        (f"{prefix}S_REV_ALLTREND_WVW2", "short", lambda a: (a["sz"] > 2.0) & (a["vz"] >= 1.5) & ((~np.isfinite(a["fbp"])) | (a["fbp"] >= 0.0)) & (a["w_pct"] >= 2.0) & (a["d_vsd"] > 0) & (a["hi"] >= a["d_vw"] + 1.1 * a["d_vsd"]), "bos", _c_r0b_btcr30, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        (f"{prefix}S_REV_ALLTREND_MKT24", "short", lambda a: (a["sz"] > 2.0) & (a["vz"] >= 1.5) & ((~np.isfinite(a["fbp"])) | (a["fbp"] >= 0.0)) & (a["w_pct"] >= 2.0) & (a["d_vsd"] > 0) & (a["hi"] >= a["d_vw"] + 1.1 * a["d_vsd"]) & ~((np.isfinite(a["mkt_imb_24h"])) & (a["mkt_imb_24h"] > 0.30)), "bos", _c_r0b_btcr30, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        (f"{prefix}S_REV_MKT_ROLLOVER4H", "short", lambda a: (a["sz"] > 1.75) & (a["vz"] >= 1.5) & ((~np.isfinite(a["fbp"])) | (a["fbp"] >= 0.0)) & (a["cl"] < a["e233"]) & (a["d_vsd"] > 0) & (a["hi"] >= a["d_vw"] + 1.1 * a["d_vsd"]) & ((a["mkt_imb_24h"] <= 0.30) | ((a["mkt_imb_24h"] > 0.30) & (a["mkt_imb_4h"] <= 0.15))), "bos", _c_r0b_btcr30, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        (f"{prefix}S_REV_LIQDECAY_WICK_BR", "short", lambda a: (a["prev6_slq_max"] >= a["sliq_p90"]) & (a["slq"] <= 0.35 * a["prev6_slq_max"]) & (a["hi"] >= a["prev6_hi"]) & (a["up_wick"] >= 0.50) & (a["cl"] < a["e233"]), "bos", None, dict(tp_r=4.0, use_chand=True, max_hold=144)),
        (f"{prefix}S_REV_LIQDECAY_WICK_AL", "short", lambda a: (a["prev6_slq_max"] >= a["sliq_p90"]) & (a["slq"] <= 0.35 * a["prev6_slq_max"]) & (a["hi"] >= a["prev6_hi"]) & (a["up_wick"] >= 0.50), "bos", None, dict(tp_r=4.0, use_chand=True, max_hold=144)),
        (f"{prefix}S_REV_FUNDZ_BEAR", "short", lambda a: (a["fz"] >= 1.5) & (a["vz"] >= 1.5) & (a["cl"] < a["e233"]) & (a["d_vsd"] > 0) & (a["hi"] >= a["d_vw"] + 1.1 * a["d_vsd"]), "bos", _c_r0b_btcr30, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        (f"{prefix}S_REV_FUNDZ_ALLTREND", "short", lambda a: (a["fz"] >= 2.0) & (a["vz"] >= 1.5) & (a["w_pct"] >= 1.5) & (a["d_vsd"] > 0) & (a["hi"] >= a["d_vw"] + 1.1 * a["d_vsd"]), "bos", _c_r0b_btcr30, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        # F1: Long Reversals
        (f"{prefix}L_REV_CT_BASE_12H", "long", lambda a: (a["btc_flush"] == 1) & (a["lz"] > 3.0) & (a["vz"] >= 1.0) & (a["cl"] < a["e233"]) & (a["d_vsd"] > 0) & (a["lo"] <= a["d_vw"] - 2.0 * a["d_vsd"]) & (a["cl"] < a["d_vw"]), "bos", None, dict(tp_r=2.0, use_chand=False, pre_rungs=((1.0, 0.05),), max_hold=24)),
        (f"{prefix}L_REV_WVWAP25_CHAND", "long", lambda a: (a["lz"] >= 2.5) & (a["vz"] >= 1.2) & (a["w_pct"] <= -2.5) & (a["d_vsd"] > 0) & (a["lo"] <= a["d_vw"] - 1.5 * a["d_vsd"]), "bos", None, dict(tp_r=4.0, use_chand=True, pre_rungs=((1.25, 0.05),), max_hold=96)),
        (f"{prefix}L_REV_WVWAP35_ALLTRD", "long", lambda a: (a["lz"] >= 2.5) & (a["vz"] >= 1.5) & (a["w_pct"] <= -3.5) & (a["d_vsd"] > 0) & (a["lo"] <= a["d_vw"] - 1.5 * a["d_vsd"]), "bos", None, dict(tp_r=4.0, use_chand=True, pre_rungs=((1.25, 0.05),), max_hold=96)),
        (f"{prefix}L_REV_MKT_FLUSH4H", "long", lambda a: (a["mkt_imb_4h"] <= -0.45) & (a["lz"] >= 2.2) & (a["vz"] >= 1.2) & (a["w_pct"] <= -2.0) & (a["lo"] <= a["d_vw"] - 1.5 * a["d_vsd"]), "bos", None, dict(tp_r=4.0, use_chand=True, pre_rungs=((1.25, 0.05),), max_hold=96)),
        (f"{prefix}L_REV_RECLAIM_WICK", "long", lambda a: (a["lz"] >= 2.5) & (a["vz"] >= 1.5) & (a["w_pct"] <= -2.5) & (a["dn_wick"] >= 0.45) & (a["clv"] >= 0.45), "bos", None, dict(tp_r=3.0, use_chand=True, pre_rungs=((1.25, 0.05),), max_hold=72)),
        # F3: Long Continuations
        (f"{prefix}L_CONT_PULLBACK_E233", "long", lambda a: (a["cl"] > a["e233"]) & (a["lz"] >= 1.5) & (a["vz"] >= 1.0) & (a["d_vsd"] > 0) & (a["lo"] <= a["d_vw"] - 1.1 * a["d_vsd"]), "bos", None, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        (f"{prefix}L_CONT_PULLBACK_SQZ", "long", lambda a: ((a["cl"] > a["e233"]) | (a["mkt_imb_24h"] > 0.25)) & (a["lz"] >= 1.5) & (a["vz"] >= 1.0) & (a["d_vsd"] > 0) & (a["lo"] <= a["d_vw"] - 1.1 * a["d_vsd"]), "bos", None, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        (f"{prefix}L_CONT_SQZ_NEGFUND", "long", lambda a: (a["sz"] >= 1.75) & (a["fbp"] <= -0.2) & (a["vz"] >= 1.2) & (a["w_pct"] <= 2.0), "bos", None, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        (f"{prefix}L_CONT_SQZ_VALUE_BRK", "long", lambda a: (a["sz"] >= 1.75) & (a["vz"] >= 1.5) & (a["w_pct"] >= -0.5) & (a["w_pct"] <= 1.5) & (a["mkt_imb_4h"] >= 0.30), "bos", None, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        # F4: Short Continuations
        (f"{prefix}S_CONT_BEAR_LLIQ_BRK", "short", lambda a: (a["cl"] < a["e233"]) & (a["lz"] >= 1.75) & (a["w_pct"] > -1.5) & (a["mkt_imb_4h"] <= -0.20), "bos", None, dict(tp_r=6.0, use_chand=True, max_hold=240)),
    ]


def main() -> None:
    print("=== ARCHIVE A: 542D x 48 LIVE :3058 ASSETS (2025-07-01..2026-12-24 | IS<2026-06-27 / OOS>=2026-06-27+12h) ===", flush=True)
    raw_542 = {Path(p).name.replace("_m30.parquet", ""): pd.read_parquet(p).sort_values("ts").drop_duplicates("ts").reset_index(drop=True) for p in sorted(glob.glob(str(LIQ_DIR / "*_m30.parquet")))}
    btc_m542 = build_btc_context(raw_542)
    assets_542 = [prep_asset(df, sym=s, btc_map=btc_m542) for s, df in sorted(raw_542.items()) if len(df) >= 400]
    for nm, sd, mf, cm, exf, kw in common_specs(""):
        print_row(eval_strategy_bos(assets_542, name=nm, side=sd, mask_fn=mf, confirm_mode=cm, confirm_extra_fn=exf, split_ts=TS_542_SPLIT, **kw))

    print("\n=== ARCHIVE B: 105D CTX (48A) & 75D SPOT DELTA (30A) (IS<2026-11-16 / OOS>=2026-11-16+12h) ===", flush=True)
    raw_105 = {}
    for p in sorted(glob.glob(str(CTX_DIR / "*_ctx_m30.parquet"))):
        sym = Path(p).name.replace("_ctx_m30.parquet", "")
        c = pd.read_parquet(p).sort_values("ts").drop_duplicates("ts")
        l = pd.read_parquet(LIQ_DIR / f"{sym}_m30.parquet", columns=["ts", "short_liq_usd", "long_liq_usd"]).sort_values("ts").drop_duplicates("ts")
        m = c.merge(l, on="ts", how="inner")
        sf = SD_DIR / f"{sym}_m30.parquet"
        if sf.exists():
            m = m.merge(pd.read_parquet(sf, columns=["ts", "spot_delta_usd"]).sort_values("ts").drop_duplicates("ts"), on="ts", how="left")
        raw_105[sym] = m.reset_index(drop=True)
    btc_m105 = build_btc_context(raw_105)
    assets_105 = [prep_asset(df, sym=s, btc_map=btc_m105) for s, df in sorted(raw_105.items()) if len(df) >= 400]
    assets_sd30 = [a for a in assets_105 if np.isfinite(a["sd_usd"]).sum() > 500]
    specs_105 = [
        ("B_S_REV_PERPDISC_ABS", "short", lambda a: (a["sz"] >= 1.75) & (a["fd"] > 0) & (a["prem"] < -5.0) & (a["d_vsd"] > 0) & (a["hi"] >= a["d_vw"] + 1.1 * a["d_vsd"]), "bos", None, dict(tp_r=4.0, use_chand=True, max_hold=144), assets_105),
        ("B_S_REV_PERPDISC_DECAY", "short", lambda a: (a["ret48"] >= 2.0) & (a["hi"] >= a["prev6_hi"]) & (a["fd"] > 0) & (a["prem"] < -5.0) & (a["up_wick"] >= 0.45), "bos", None, dict(tp_r=4.0, use_chand=True, max_hold=144), assets_105),
        ("B_L_REV_SPOTABS_FLUSH", "long", lambda a: (a["lz"] >= 1.75) & (a["w_pct"] <= -1.5) & (((a["sd_usd"] > 0) & (a["fd"] < 0)) | (a["sd_4h"] > 0)), "bos", None, dict(tp_r=4.0, use_chand=True, pre_rungs=((1.25, 0.05),), max_hold=96), assets_sd30),
        ("B_S_REV_SPOTPERP_DIV4H", "short", lambda a: (a["ret48"] >= 2.0) & (a["hi"] >= a["prev6_hi"]) & (a["fd_4h"] > 0) & (a["sd_4h"] < 0) & (a["w_pct"] >= 1.0), "bos", None, dict(tp_r=4.0, use_chand=True, max_hold=144), assets_sd30),
        ("B_L_CONT_DUALFLOW_SQZ", "long", lambda a: (a["sz"] >= 1.75) & (a["sd_4h"] > 0) & (a["fd_4h"] > 0) & (a["w_pct"] <= 1.5), "bos", None, dict(tp_r=6.0, use_chand=True, max_hold=240), assets_sd30),
    ]
    for nm, sd, mf, cm, exf, kw, sub_a in specs_105:
        print_row(eval_strategy_bos(sub_a, name=nm, side=sd, mask_fn=mf, confirm_mode=cm, confirm_extra_fn=exf, split_ts=TS_105_SPLIT, **kw))

    print("\n=== ARCHIVE C: 5.2Y MULTI-CYCLE VALIDATION (33 ASSETS, IS<2025 / VAL=2025 / OOS=2026) ===", flush=True)
    raw_5y = {}
    for p in sorted(glob.glob(str(TLD_DIR / "*.parquet"))):
        d = pd.read_parquet(p)
        if "qvol" in d.columns and "ts" in d.columns and len(d) >= 5000:
            raw_5y[Path(p).stem] = d.sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    btc_m5y = build_btc_context(raw_5y)
    assets_5y = [prep_asset(df, sym=s, btc_map=btc_m5y, fast_mask_only=True) for s, df in sorted(raw_5y.items())]
    extra_5y = [
        ("5Y_L_REV_TOPLS_DIP", "long", lambda a: (a["lz"] >= 2.0) & (a["w_pct"] <= -2.0) & (a["d_top_4h"] > 0) & (a["d_oi_4h"] > 0), "bos", None, dict(tp_r=4.0, use_chand=True, pre_rungs=((1.25, 0.05),), max_hold=96)),
        ("5Y_S_REV_TOPLS_TOP", "short", lambda a: (a["sz"] >= 1.75) & (a["w_pct"] >= 1.5) & (a["d_top_4h"] < 0) & (a["d_oi_4h"] > 0) & (a["d_vsd"] > 0) & (a["hi"] >= a["d_vw"] + 1.1 * a["d_vsd"]), "bos", None, dict(tp_r=4.0, use_chand=True, max_hold=144)),
        ("5Y_S_FP_DIV_TRAP_BR", "short", lambda a: (a["cl"] < a["e233"]) & (a["fp_div_s"] | a["fp_abs_s"]) & (a["vz"] >= 1.5) & (a["w_pct"] >= 1.0), "bos", None, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        ("5Y_L_FP_DIV_ABS_WVW", "long", lambda a: (a["fp_div_b"] | a["fp_abs_b"]) & (a["vz"] >= 1.5) & (a["w_pct"] <= -2.0) & (a["d_vsd"] > 0) & (a["lo"] <= a["d_vw"] - 1.1 * a["d_vsd"]), "bos", None, dict(tp_r=4.0, use_chand=True, pre_rungs=((1.25, 0.05),), max_hold=96)),
    ]
    for nm, sd, mf, cm, exf, kw in common_specs("5Y_") + extra_5y:
        print_row(eval_strategy_bos(assets_5y, name=nm, side=sd, mask_fn=mf, confirm_mode=cm, confirm_extra_fn=exf, split_ts=TS_5Y_OOS, split_val_ts=TS_5Y_VAL, **kw))


if __name__ == "__main__":
    main()
