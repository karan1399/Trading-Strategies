#!/usr/bin/env python3
"""Modified Z-Score (0.6745 * (x - median) / MAD) vs Simple Z-Score (PM288) Backtest & Per-Asset Calibration.

Strictly causal, un-truncated over ALL 33 raw 30M dumps (`2021-09-01` .. `2026-12-05`).
Evaluates R0b SHORT (`4H EMA233`, `dEma233Pct <= 15%` OR `1H EMA233 + CUSUM >= 3.0`,
double `Day VWAP`, `VolZ >= 1.0`, `BOS <= 12` bars, `SL = 2.25 ATR`, conservative
SL-first 30m OHLC replay) across `FIXED_3R` (live `:3057`/Delta), `STEP3_3R`, and `STEP3_5R`.

Anti-overfit protocol:
  - Strict split: IS `< 2025-01-01` | OOS `>= 2025-01-01` (`2025–2026`).
  - Per-asset calibration selects threshold ONLY on IS (`N_IS >= 20`, `DD_IS >= 3.0R`),
    plus 50/50 shrinkage toward global IS optimum. Full-sample fit is reported separately
    and explicitly labeled `OVERFIT_DIAGNOSTIC`.
  - Reports Newey-West HAC t-stat, Deflated Sharpe Ratio (DSR), 2,000-rep paired day-block
    bootstrap 95% CI vs `SIMPLE_Z > 1.3`, Maker + Taker costs, and `MAD == 0` pathology rates.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import time
import warnings
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy.stats import kurtosis, norm, skew

warnings.filterwarnings("ignore")

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from historical_data.paths import TERMINAL_DUMP_DIR  # noqa: E402
from liquidation_terminal.scripts import z2_delta_mtf_backtest as bt  # noqa: E402

BAR_SEC = 1800
WIN = 288
ALL33 = sorted(p.stem for p in (TERMINAL_DUMP_DIR / "30M").glob("*.parquet"))
DELTA11 = set(bt.DELTA_11)
OOS_START_TS = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())

ART_DIR = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d")
OUT_JSON = ROOT / "liquidation_terminal" / "reports" / "modified_z_calibration_2026-12-19.json"
OUT_MD = ROOT / "liquidation_terminal" / "reports" / "modified_z_calibration_2026-12-19.md"
OUT_PNG = ART_DIR / "modified_z_vs_simple_z.png"

METHOD_GRIDS: dict[str, list[float]] = {
    "SIMPLE_Z": [1.0, 1.3, 1.6, 2.0, 2.5, 3.0],
    "MOD_Z_LOG_PM": [1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 5.0],
    "MOD_Z_LOG": [1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 5.0],
    "MOD_Z_RAW": [2.0, 3.5, 5.0, 8.0, 12.0, 20.0],
    "MOD_Z_RAW_POS": [1.5, 2.0, 3.0, 3.5, 5.0, 8.0],
    "HYBRID_S13_MLPM": [1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 5.0],
}


def _exact_utc_day_vwap(ts: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray, qvol: np.ndarray) -> np.ndarray:
    tp = (h + l + c) / 3.0
    w = np.maximum(np.nan_to_num(qvol, nan=0.0), 1e-9)
    days = ts // 86400
    vw = np.zeros(len(ts), dtype=np.float64)
    chg = np.flatnonzero(np.diff(days, prepend=-1))
    for k in range(len(chg)):
        a = int(chg[k])
        b = int(chg[k + 1]) if k + 1 < len(chg) else len(ts)
        cw = np.cumsum(w[a:b])
        cpv = np.cumsum(tp[a:b] * w[a:b])
        vw[a:b] = cpv / np.maximum(cw, 1e-12)
    return vw


def _cusum_up_causal(cl: np.ndarray, vol_win: int = 48, k_drift: float = 0.5, reset_h: float = 6.0) -> np.ndarray:
    n = len(cl)
    out = np.zeros(n, dtype=np.float64)
    rets = np.zeros(n, dtype=np.float64)
    ok = (cl[1:] > 0) & (cl[:-1] > 0)
    rets[1:] = np.where(ok, np.log(np.maximum(cl[1:], 1e-12) / np.maximum(cl[:-1], 1e-12)), 0.0)
    s = pd.Series(rets)
    sd = s.shift(1).rolling(vol_win, min_periods=24).std().to_numpy(np.float64)
    acc = 0.0
    for i in range(24, n):
        if math.isfinite(sd[i]) and sd[i] > 1e-5:
            acc = max(0.0, acc + rets[i] / sd[i] - k_drift)
        out[i] = acc
        if acc > reset_h:
            acc = 0.0
    return out


def _h1_ema233_causal(ts: np.ndarray, cl: np.ndarray, span: int = 233) -> np.ndarray:
    n = len(ts)
    out = np.full(n, np.nan, dtype=np.float64)
    alpha = 2.0 / (span + 1.0)
    cur_bkt = -1
    cur_c = 0.0
    ev = math.nan
    for i in range(n):
        c_v = float(cl[i])
        if not (math.isfinite(c_v) and c_v > 0.0):
            out[i] = ev
            continue
        bkt = (int(ts[i]) // 3600) * 3600
        if cur_bkt >= 0 and bkt != cur_bkt:
            ev = cur_c if math.isnan(ev) else (alpha * cur_c + (1.0 - alpha) * ev)
        cur_bkt = bkt
        cur_c = c_v
        if (int(ts[i]) + BAR_SEC) % 3600 == 0:
            ev = c_v if math.isnan(ev) else (alpha * c_v + (1.0 - alpha) * ev)
            cur_bkt = -1
        out[i] = ev
    return out


def _replay_short_30m(
    hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, atr: np.ndarray,
    cfm_j: int, entry: float, a_val: float, max_bars: int = 336,
) -> tuple[float, float, float, int]:
    """Conservative SL-first 30m OHLC replay returning `(r_fix3, r_step3_3r, r_step3_5r, exit_idx)`."""
    n = len(cl)
    risk = 2.25 * a_val
    sl0 = entry + risk
    tp3 = entry - 3.0 * risk
    tp5 = entry - 5.0 * risk

    # Fixed 3R
    r_fix3 = math.nan
    ex_fix3 = min(n - 1, cfm_j + max_bars)
    for k in range(cfm_j + 1, min(n, cfm_j + 1 + max_bars)):
        if hi[k] >= sl0:
            r_fix3 = -1.0; ex_fix3 = k; break
        if lo[k] <= tp3:
            r_fix3 = 3.0; ex_fix3 = k; break
    if math.isnan(r_fix3):
        r_fix3 = (entry - cl[ex_fix3]) / risk

    # STEP3_PRO50 (be@1.5->-0.65, mid@2.0->+0.35, runner@3.0->+1.5/1.5ATR) capped at 3R and 5R
    def _run_step3(tp_mult: float, tp_px: float) -> float:
        cur_sl = sl0
        best = entry
        max_r = 0.0
        end_k = min(n - 1, cfm_j + max_bars)
        for k in range(cfm_j + 1, min(n, cfm_j + 1 + max_bars)):
            # Adverse check first against current stop
            if hi[k] >= cur_sl:
                return (entry - cur_sl) / risk
            if lo[k] <= tp_px:
                return tp_mult
            # Update favorable excursion for next bar's stop (strictly causal)
            if lo[k] < best:
                best = float(lo[k])
            cur_r = (entry - best) / risk
            if cur_r > max_r:
                max_r = cur_r
            ak = float(atr[k]) if math.isfinite(atr[k]) and atr[k] > 0 else a_val
            if max_r >= 3.0:
                cand = min(entry - 1.50 * risk, best + 1.50 * ak)
                if cand < cur_sl:
                    cur_sl = cand
            elif max_r >= 2.0:
                cand = entry - 0.35 * risk
                if cand < cur_sl:
                    cur_sl = cand
            elif max_r >= 1.5:
                cand = entry + 0.65 * risk
                if cand < cur_sl:
                    cur_sl = cand
        return (entry - cl[end_k]) / risk

    return float(r_fix3), float(_run_step3(3.0, tp3)), float(_run_step3(5.0, tp5)), int(ex_fix3)


def _compute_modz_scores_for_indices(u: np.ndarray, idxs: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, int, int]:
    """Compute exact causal Modified Z-scores strictly from `u[i-288 : i]` for candidate indices."""
    m = len(idxs)
    mz_log_pm = np.full(m, np.nan, dtype=np.float64)
    mz_log = np.full(m, np.nan, dtype=np.float64)
    mz_raw = np.full(m, np.nan, dtype=np.float64)
    mz_raw_pos = np.full(m, np.nan, dtype=np.float64)
    mad0_raw_cnt = 0
    mad0_log_cnt = 0
    for k, i_np in enumerate(idxs):
        i = int(i_np)
        h = u[max(0, i - WIN):i]
        if len(h) < 48:
            continue
        pos = h[h > 0.0]
        if len(pos) < 10:
            continue
        cur = float(u[i])
        sc = max(1.0, float(np.median(pos)))
        # 1) MOD_Z_LOG_PM: exact Iglewicz-Hoaglin on log1p(u / pos_med) with 0.15 floor
        ly_pm = np.log1p(h / sc)
        yc_pm = math.log1p(cur / sc)
        med_pm = float(np.median(ly_pm))
        mad_pm = float(np.median(np.abs(ly_pm - med_pm)))
        mz_log_pm[k] = 0.6745 * (yc_pm - med_pm) / max(0.15, mad_pm)
        # 2) MOD_Z_LOG: exact Iglewicz-Hoaglin on log1p(u) with 0.15 floor
        ly = np.log1p(h)
        yc = math.log1p(cur)
        med_l = float(np.median(ly))
        mad_l = float(np.median(np.abs(ly - med_l)))
        if mad_l <= 1e-12:
            mad0_log_cnt += 1
        mz_log[k] = 0.6745 * (yc - med_l) / max(0.15, mad_l)
        # 3) MOD_Z_RAW: exact formula directly on USD (zero log transform!)
        med_r = float(np.median(h))
        mad_r = float(np.median(np.abs(h - med_r)))
        if mad_r <= 1e-9:
            mad0_raw_cnt += 1
        else:
            mz_raw[k] = 0.6745 * (cur - med_r) / mad_r
        # 4) MOD_Z_RAW_POS: exact formula on positive bars only (fixes zero-inflation MAD=0)
        med_p = float(np.median(pos))
        mad_p = float(np.median(np.abs(pos - med_p)))
        if mad_p > 1e-9:
            mz_raw_pos[k] = 0.6745 * (cur - med_p) / mad_p
    return mz_log_pm, mz_log, mz_raw, mz_raw_pos, mad0_raw_cnt, mad0_log_cnt


def load_all_candidates() -> tuple[pd.DataFrame, dict[str, Any]]:
    """Build un-truncated causal candidate table of ALL eligible BOS-confirmed bars across ALL33."""
    t0 = time.time()
    rows: list[dict[str, Any]] = []
    tot_bars = 0
    tot_elig = 0
    tot_mad0_raw = 0
    tot_mad0_log = 0
    per_sym_cnt: dict[str, int] = {}

    for sym in ALL33:
        df = pd.read_parquet(
            TERMINAL_DUMP_DIR / "30M" / f"{sym}.parquet",
            columns=["ts", "open", "high", "low", "close", "qvol", "short_liq_usd",
                     "short_z", "short_eligible", "atr14", "atr_pct", "vol_z", "h4_ema233", "vwz"],
        )
        n = len(df)
        tot_bars += n
        ts = df["ts"].to_numpy(np.int64)
        hi = df["high"].to_numpy(np.float64)
        lo = df["low"].to_numpy(np.float64)
        cl = df["close"].to_numpy(np.float64)
        qv = df["qvol"].to_numpy(np.float64)
        u = np.nan_to_num(df["short_liq_usd"].to_numpy(np.float64), nan=0.0)
        sz = np.nan_to_num(df["short_z"].to_numpy(np.float64), nan=-999.0)
        se = df["short_eligible"].fillna(False).to_numpy(bool)
        atr = df["atr14"].to_numpy(np.float64)
        atr_pct = df["atr_pct"].to_numpy(np.float64)
        vol_z = np.nan_to_num(df["vol_z"].to_numpy(np.float64), nan=-999.0)
        e233 = df["h4_ema233"].to_numpy(np.float64)
        vwz = np.nan_to_num(df["vwz"].to_numpy(np.float64), nan=0.0)

        day_vw = _exact_utc_day_vwap(ts, hi, lo, cl, qv)
        cusum_up = _cusum_up_causal(cl)
        h1_e233 = _h1_ema233_causal(ts, cl)

        is_metal = sym in bt.METALS_SET
        min_liq = 0.0 if is_metal else float(bt.Z2_CRYPTO_MIN_LIQ_USD)
        mk_bp = float(bt.MAKER_RT_BPS.get(sym, 2.0 if is_metal else 4.0))
        tk_bp = float(bt.TAKER_RT_BPS.get(sym, 4.0 if is_metal else 12.5))

        # Un-truncated spike candidate mask: NO Z threshold filter here!
        # Only causal preconditions shared by ALL methods (short_eligible, min_liq,
        # spike > Day VWAP, VolZ >= 1.0, 4H close < EMA233, within 15% OR 1H rescue).
        valid_e = np.isfinite(e233) & (e233 > 0.0)
        d_pct = np.where(valid_e, np.abs(cl - e233) / np.maximum(e233, 1e-12), 99.0)
        resc_pre = valid_e & np.isfinite(h1_e233) & (cl < h1_e233) & (cusum_up >= 3.0)
        pre_mask = (
            (np.arange(n) >= 96)
            & se
            & (u >= min_liq)
            & (cl > day_vw)
            & (vol_z >= 1.0)
            & valid_e
            & (cl < e233)
            & ((d_pct <= 0.15) | resc_pre)
        )
        idxs = np.flatnonzero(pre_mask)
        tot_elig += len(idxs)
        if len(idxs) == 0:
            per_sym_cnt[sym] = 0
            continue

        # Compute exact Iglewicz-Hoaglin Modified Z scores for EVERY pre-eligible spike bar
        mz_log_pm, mz_log, mz_raw, mz_raw_pos, m0r, m0l = _compute_modz_scores_for_indices(u, idxs)
        tot_mad0_raw += m0r
        tot_mad0_log += m0l

        sym_rows = 0
        for k, i_np in enumerate(idxs):
            i = int(i_np)
            spk_lo = float(lo[i])
            # First BOS close < spike_low within 1..12 contiguous bars
            cfm_j = -1
            lag = 0
            for step in range(1, 13):
                j = i + step
                if j >= n or int(ts[j]) - int(ts[j - 1]) != BAR_SEC:
                    break
                if cl[j] < spk_lo:
                    cfm_j = j
                    lag = step
                    break
            if cfm_j < 0:
                continue
            # Causal R0b confirm checks
            ci = float(cl[cfm_j])
            ai = float(atr[cfm_j])
            ej = float(e233[cfm_j])
            if not (math.isfinite(ej) and ej > 0.0 and ci < ej):
                continue
            dp_j = abs(ci - ej) / ej
            is_resc = False
            if dp_j > 0.15:
                if math.isfinite(h1_e233[cfm_j]) and ci < h1_e233[cfm_j] and cusum_up[i] >= 3.0:
                    is_resc = True
                else:
                    continue
            if not (ci > day_vw[cfm_j]):
                continue
            if not (math.isfinite(atr_pct[cfm_j]) and atr_pct[cfm_j] <= bt.MAX_ATR_PCT):
                continue
            if not (math.isfinite(ai) and ai > 0.0):
                continue
            if vwz[cfm_j] < -2.25:
                continue
            jp = cfm_j - 2
            cts = int(ts[cfm_j]) + BAR_SEC
            if jp >= 0 and cts - (int(ts[jp]) + BAR_SEC) <= 7260:
                if (float(cl[jp]) - ci) / ai > 1.5:
                    continue
            risk = 2.25 * ai
            sl_pct = risk / max(ci, 1e-9)
            cm = (mk_bp / 1e4) / max(sl_pct, 1e-6)
            ct = (tk_bp / 1e4) / max(sl_pct, 1e-6)
            if cm > bt.MAX_COST_SL_RATIO:
                continue

            # Replay exact conservative SL-first 30m exits
            r_fix3, r_s3_3, r_s3_5, ex_j = _replay_short_30m(hi, lo, cl, atr, cfm_j, ci, ai)
            yr = datetime.fromtimestamp(cts, tz=timezone.utc).year
            rows.append({
                "sym": sym,
                "is_metal": int(is_metal),
                "in_d11": int(sym in DELTA11),
                "spike_ts": int(ts[i]),
                "confirm_ts": cts,
                "exit_ts": int(ts[ex_j]) + BAR_SEC,
                "day_id": cts // 86400,
                "year": yr,
                "is_oos": int(cts >= OOS_START_TS),
                "bos_delay": lag,
                "rescue1h": int(is_resc),
                "liq_usd": float(u[i]),
                "SIMPLE_Z": float(sz[i]),
                "MOD_Z_LOG_PM": float(mz_log_pm[k]),
                "MOD_Z_LOG": float(mz_log[k]),
                "MOD_Z_RAW": float(mz_raw[k]),
                "MOD_Z_RAW_POS": float(mz_raw_pos[k]),
                "r_fix3": float(r_fix3 - cm),
                "r_fix3_tk": float(r_fix3 - ct),
                "r_s3_3r": float(r_s3_3 - cm),
                "r_s3_3r_tk": float(r_s3_3 - ct),
                "r_s3_5r": float(r_s3_5 - cm),
                "r_s3_5r_tk": float(r_s3_5 - ct),
            })
            sym_rows += 1
        per_sym_cnt[sym] = sym_rows

    out = pd.DataFrame(rows)
    out = out.sort_values(["confirm_ts", "sym"]).reset_index(drop=True)
    meta = {
        "elapsed_sec": round(time.time() - t0, 1),
        "total_bars": tot_bars,
        "pre_eligible_spikes": tot_elig,
        "bos_confirmed_candidates": len(out),
        "mad0_raw_pct": round(100.0 * tot_mad0_raw / max(1, tot_elig), 2),
        "mad0_log_pct": round(100.0 * tot_mad0_log / max(1, tot_elig), 2),
        "per_sym_candidates": per_sym_cnt,
    }
    return out, meta


def _dedup_trades(df_sub: pd.DataFrame) -> pd.DataFrame:
    """Keep first spike per `(sym, confirm_ts)` — matches live single-position-confirm behavior."""
    if df_sub.empty:
        return df_sub
    return df_sub.drop_duplicates(subset=["sym", "confirm_ts"], keep="first").sort_values(["confirm_ts", "sym"])


def _calc_stats(df_t: pd.DataFrame, col: str = "r_fix3", n_trials: int = 1) -> dict[str, Any]:
    if df_t.empty:
        return {"n": 0, "wr": 0.0, "pf": 0.0, "net_r": 0.0, "dd": 0.0, "cal": 0.0, "t_hac": 0.0, "dsr": 0.0, "avg_r": 0.0}
    r = df_t[col].to_numpy(np.float64)
    n = len(r)
    net = float(np.sum(r))
    avg = float(np.mean(r))
    wr = float(100.0 * np.mean(r > 0))
    gp = float(np.sum(r[r > 0]))
    gl = float(-np.sum(r[r < 0]))
    pf = gp / max(gl, 1e-9) if gl > 0 else 99.0
    eq = np.cumsum(r)
    peak = np.maximum.accumulate(np.concatenate(([0.0], eq)))[1:]
    dd = float(np.max(peak - eq)) if n else 0.0
    span_yrs = max(0.25, (int(df_t["confirm_ts"].max()) - int(df_t["confirm_ts"].min())) / (365.25 * 86400.0))
    ann_r = net / span_yrs
    cal = ann_r / max(dd, 1e-9) if dd > 0 else 0.0

    # Newey-West HAC t-stat on daily aggregated P&L
    daily = df_t.groupby("day_id")[col].sum().to_numpy(np.float64)
    nd = len(daily)
    if nd >= 10:
        mu_d = float(np.mean(daily))
        xc = daily - mu_d
        L = max(1, int(round(nd ** (1.0 / 3.0))))
        g0 = float(np.dot(xc, xc) / nd)
        v = g0
        for lag in range(1, min(L + 1, nd)):
            glag = float(np.dot(xc[lag:], xc[:-lag]) / nd)
            v += 2.0 * (1.0 - lag / (L + 1.0)) * glag
        se = math.sqrt(max(v, 1e-12) / nd)
        t_hac = mu_d / se
        sd_d = float(np.std(daily, ddof=1))
        sr = (mu_d / max(sd_d, 1e-9)) if sd_d > 0 else 0.0
        sk = float(skew(daily))
        ku = float(kurtosis(daily, fisher=False))
        # Bailey-Lopez de Prado DSR (per-day SR scale)
        emc = 0.5772156649
        M = max(2, n_trials)
        sr0 = ((1.0 - emc) * norm.ppf(1.0 - 1.0 / M) + emc * norm.ppf(1.0 - 1.0 / (M * math.e))) / math.sqrt(max(nd, 2))
        denom = math.sqrt(max(1e-6, 1.0 - sk * sr + ((ku - 1.0) / 4.0) * sr * sr))
        dsr = float(norm.cdf(((sr - sr0) * math.sqrt(max(1, nd - 1))) / denom))
    else:
        t_hac = 0.0
        dsr = 0.0
    return {
        "n": int(n), "wr": round(wr, 1), "pf": round(pf, 3), "net_r": round(net, 1),
        "avg_r": round(avg, 4), "dd": round(dd, 1), "cal": round(cal, 2),
        "t_hac": round(t_hac, 2), "dsr": round(dsr, 3),
    }


def _bootstrap_diff_ci(df_cand: pd.DataFrame, df_base: pd.DataFrame, col: str = "r_fix3", n_boot: int = 2000, seed: int = 42) -> tuple[float, float, float]:
    """Paired day-block bootstrap 95% CI for total net R difference `(cand - base)`."""
    if df_cand.empty and df_base.empty:
        return 0.0, 0.0, 0.0
    dc = df_cand.groupby("day_id")[col].sum()
    db = df_base.groupby("day_id")[col].sum()
    days = sorted(set(dc.index).union(set(db.index)))
    diff = np.array([float(dc.get(d, 0.0) - db.get(d, 0.0)) for d in days], dtype=np.float64)
    if len(diff) < 5:
        s = float(np.sum(diff))
        return s, s, s
    rng = np.random.default_rng(seed)
    nd = len(diff)
    blk = 5
    nb = max(1, nd // blk)
    totals = np.empty(n_boot, dtype=np.float64)
    for b in range(n_boot):
        starts = rng.integers(0, nd, size=nb + 1)
        idx = np.concatenate([(s + np.arange(blk)) % nd for s in starts])[:nd]
        totals[b] = float(np.sum(diff[idx]))
    return round(float(np.sum(diff)), 1), round(float(np.percentile(totals, 2.5)), 1), round(float(np.percentile(totals, 97.5)), 1)


def _filter_method(df: pd.DataFrame, method: str, thr: float) -> pd.DataFrame:
    if method == "HYBRID_S13_MLPM":
        m = (df["SIMPLE_Z"] > 1.3) & np.isfinite(df["MOD_Z_LOG_PM"]) & (df["MOD_Z_LOG_PM"] > thr)
    else:
        m = np.isfinite(df[method]) & (df[method] > thr)
    return _dedup_trades(df[m])


def _year_pf(df_t: pd.DataFrame, col: str = "r_fix3") -> dict[str, float]:
    out = {}
    for yr, sub in df_t.groupby("year"):
        r = sub[col].to_numpy(np.float64)
        gl = float(-np.sum(r[r < 0]))
        gp = float(np.sum(r[r > 0]))
        out[str(int(yr))] = round(gp / max(gl, 1e-9), 2) if gl > 0 else 0.0
    return out


def _calibrate_per_asset(df: pd.DataFrame, method: str, grid: list[float], global_thr: float, *, on_oos_leak: bool = False) -> tuple[dict[str, float], pd.DataFrame]:
    """Select best threshold per asset on IS `<2025` (or full sample ONLY if `on_oos_leak=True`)."""
    fit_df = df if on_oos_leak else df[df["is_oos"] == 0]
    thr_map: dict[str, float] = {}
    parts = []
    for sym in ALL33:
        sub_fit = fit_df[fit_df["sym"] == sym]
        best_thr = global_thr
        best_score = -1e9
        for thr in grid:
            tdf = _filter_method(sub_fit, method, thr)
            if len(tdf) < 20:
                continue
            st = _calc_stats(tdf, "r_fix3")
            # Penalize tiny DD to avoid lucky N=20 calibration spikes
            eff_dd = max(3.0, st["dd"])
            score = st["net_r"] / eff_dd
            if score > best_score:
                best_score = score
                best_thr = thr
        thr_map[sym] = best_thr
        parts.append(_filter_method(df[df["sym"] == sym], method, best_thr))
    comb = pd.concat(parts, ignore_index=True).sort_values(["confirm_ts", "sym"]) if parts else pd.DataFrame()
    return thr_map, comb


def _apply_thr_map(df: pd.DataFrame, method: str, thr_map: dict[str, float]) -> pd.DataFrame:
    parts = [_filter_method(df[df["sym"] == sym], method, thr_map[sym]) for sym in ALL33 if sym in thr_map]
    return pd.concat(parts, ignore_index=True).sort_values(["confirm_ts", "sym"]) if parts else pd.DataFrame()


def main() -> int:
    print("[1/4] Scanning ALL33 raw 30M dumps (un-truncated, zero lookahead)...")
    df, meta = load_all_candidates()
    print(f"  Done in {meta['elapsed_sec']}s | bars={meta['total_bars']:,} | pre_elig={meta['pre_eligible_spikes']:,} | bos_cands={meta['bos_confirmed_candidates']:,}")
    print(f"  MAD==0 pathology rate: RAW={meta['mad0_raw_pct']}% | LOG={meta['mad0_log_pct']}%")

    total_trials = sum(len(v) for v in METHOD_GRIDS.values())
    df_is = df[df["is_oos"] == 0]
    df_oos = df[df["is_oos"] == 1]

    print(f"\n[2/4] Global Method & Threshold Sweep (M={total_trials} trials; IS<2025 vs OOS 2025-2026 | FIXED_3R)...")
    sweep_rows = []
    best_is_by_method: dict[str, tuple[float, float]] = {}
    for meth, grid in METHOD_GRIDS.items():
        b_thr, b_cal = grid[0], -1e9
        for thr in grid:
            t_all = _filter_method(df, meth, thr)
            t_is = t_all[t_all["is_oos"] == 0]
            t_oos = t_all[t_all["is_oos"] == 1]
            s_all = _calc_stats(t_all, "r_fix3", total_trials)
            s_all_tk = _calc_stats(t_all, "r_fix3_tk", total_trials)
            s_s3 = _calc_stats(t_all, "r_s3_3r", total_trials)
            s_s5 = _calc_stats(t_all, "r_s3_5r", total_trials)
            s_is = _calc_stats(t_is, "r_fix3", total_trials)
            s_oos = _calc_stats(t_oos, "r_fix3", total_trials)
            s_oos_tk = _calc_stats(t_oos, "r_fix3_tk", total_trials)
            if s_is["n"] >= 500 and s_is["cal"] > b_cal:
                b_cal = s_is["cal"]
                b_thr = thr
            sweep_rows.append({
                "method": meth, "thr": thr,
                "all": s_all, "all_tk_r": s_all_tk["net_r"],
                "all_s3_3r": s_s3["net_r"], "all_s3_3r_cal": s_s3["cal"],
                "all_s3_5r": s_s5["net_r"], "all_s3_5r_cal": s_s5["cal"],
                "is": s_is, "oos": s_oos, "oos_tk_r": s_oos_tk["net_r"],
                "yr_pf": _year_pf(t_all, "r_fix3"),
            })
        best_is_by_method[meth] = (b_thr, b_cal)

    print(f"{'METHOD':16s} {'THR':>4s} | {'IS_N':>5s} {'IS_R':>7s} {'IS_PF':>5s} {'IS_DD':>5s} {'IS_C':>4s} | {'OOS_N':>5s} {'OOS_R':>7s} {'OOS_PF':>6s} {'OOS_DD':>6s} {'OOS_C':>5s} {'OOS_Tk':>7s} | {'ALL_R':>7s} {'S3_3R':>7s} {'tHAC':>5s} {'DSR':>5s}")
    for row in sweep_rows:
        i_, o_, a_ = row["is"], row["oos"], row["all"]
        mark = "*" if row["thr"] == best_is_by_method[row["method"]][0] else " "
        print(
            f"{row['method']:16s}{mark}{row['thr']:>4.1f} | {i_['n']:5d} {i_['net_r']:+7.1f} {i_['pf']:5.3f} {i_['dd']:5.1f} {i_['cal']:4.2f} | "
            f"{o_['n']:5d} {o_['net_r']:+7.1f} {o_['pf']:6.3f} {o_['dd']:6.1f} {o_['cal']:5.2f} {row['oos_tk_r']:+7.1f} | "
            f"{a_['net_r']:+7.1f} {row['all_s3_3r']:+7.1f} {a_['t_hac']:+5.2f} {a_['dsr']:5.3f}"
        )

    print("\n[3/4] Per-Asset Calibration (IS<2025 -> UNSEEN OOS 2025-2026 | Anti-Overfit Check)...")
    base_all = _filter_method(df, "SIMPLE_Z", 1.3)
    base_oos = base_all[base_all["is_oos"] == 1]

    comparisons: dict[str, pd.DataFrame] = {"SIMPLE_Z_G1.3": base_all}
    for meth in ("MOD_Z_LOG_PM", "MOD_Z_LOG", "MOD_Z_RAW", "MOD_Z_RAW_POS", "HYBRID_S13_MLPM"):
        g_thr = best_is_by_method[meth][0]
        comparisons[f"{meth}_G{g_thr}"] = _filter_method(df, meth, g_thr)

    # Per-asset calibrations
    g_sz = best_is_by_method["SIMPLE_Z"][0]
    g_mpm = best_is_by_method["MOD_Z_LOG_PM"][0]
    g_mrp = best_is_by_method["MOD_Z_RAW_POS"][0]

    map_sz_is, df_sz_pa = _calibrate_per_asset(df, "SIMPLE_Z", METHOD_GRIDS["SIMPLE_Z"], g_sz)
    map_mpm_is, df_mpm_pa = _calibrate_per_asset(df, "MOD_Z_LOG_PM", METHOD_GRIDS["MOD_Z_LOG_PM"], g_mpm)
    map_mpm_sh = {s: round(0.5 * v + 0.5 * g_mpm, 2) for s, v in map_mpm_is.items()}
    df_mpm_sh = _apply_thr_map(df, "MOD_Z_LOG_PM", map_mpm_sh)
    map_mrp_is, df_mrp_pa = _calibrate_per_asset(df, "MOD_Z_RAW_POS", METHOD_GRIDS["MOD_Z_RAW_POS"], g_mrp)
    map_mrp_sh = {s: round(0.5 * v + 0.5 * g_mrp, 2) for s, v in map_mrp_is.items()}
    df_mrp_sh = _apply_thr_map(df, "MOD_Z_RAW_POS", map_mrp_sh)
    map_mpm_leak, df_mpm_leak = _calibrate_per_asset(df, "MOD_Z_LOG_PM", METHOD_GRIDS["MOD_Z_LOG_PM"], g_mpm, on_oos_leak=True)

    comparisons["SIMPLE_Z_PERASSET_IS"] = df_sz_pa
    comparisons["MOD_Z_LOG_PM_PERASSET_IS"] = df_mpm_pa
    comparisons["MOD_Z_LOG_PM_SHRUNK50_IS"] = df_mpm_sh
    comparisons["MOD_Z_RAW_POS_PERASSET_IS"] = df_mrp_pa
    comparisons["MOD_Z_RAW_POS_SHRUNK50_IS"] = df_mrp_sh
    comparisons["MOD_Z_LOG_PM_OVERFIT_FULL"] = df_mpm_leak

    comp_rows = []
    print(f"{'STRATEGY':28s} | {'OOS_N':>5s} {'OOS_R':>7s} {'OOS_PF':>6s} {'OOS_DD':>6s} {'OOS_C':>5s} {'OOS_Tk':>7s} {'tHAC':>5s} {'DSR':>5s} | {'dR_vs_S13 [95% CI]':>24s} | {'ALL_R':>7s} {'ALL_DD':>6s}")
    for name, tdf in comparisons.items():
        t_oos = tdf[tdf["is_oos"] == 1]
        so = _calc_stats(t_oos, "r_fix3", total_trials)
        so_tk = _calc_stats(t_oos, "r_fix3_tk", total_trials)
        sa = _calc_stats(tdf, "r_fix3", total_trials)
        d_r, ci_lo, ci_hi = _bootstrap_diff_ci(t_oos, base_oos, "r_fix3", n_boot=2000, seed=42)
        comp_rows.append({
            "name": name, "oos": so, "oos_tk_r": so_tk["net_r"], "all": sa,
            "diff_oos_r": d_r, "diff_ci95": [ci_lo, ci_hi],
            "yr_pf": _year_pf(tdf, "r_fix3"),
        })
        print(
            f"{name:28s} | {so['n']:5d} {so['net_r']:+7.1f} {so['pf']:6.3f} {so['dd']:6.1f} {so['cal']:5.2f} {so_tk['net_r']:+7.1f} {so['t_hac']:+5.2f} {so['dsr']:5.3f} | "
            f"{d_r:+6.1f} [{ci_lo:+6.1f}, {ci_hi:+6.1f}] | {sa['net_r']:+7.1f} {sa['dd']:6.1f}"
        )

    # Per-asset detailed calibration table (ALL33: SimpleZ 1.3 vs ModZ_log_pm Global vs ModZ_log_pm Per-Asset Shrunk)
    per_asset_rows = []
    for sym in ALL33:
        s_base_o = _calc_stats(base_oos[base_oos["sym"] == sym], "r_fix3")
        s_base_a = _calc_stats(base_all[base_all["sym"] == sym], "r_fix3")
        sub_mpm_g = comparisons[f"MOD_Z_LOG_PM_G{g_mpm}"]
        s_mg_o = _calc_stats(sub_mpm_g[(sub_mpm_g["sym"] == sym) & (sub_mpm_g["is_oos"] == 1)], "r_fix3")
        s_pa_o = _calc_stats(df_mpm_pa[(df_mpm_pa["sym"] == sym) & (df_mpm_pa["is_oos"] == 1)], "r_fix3")
        s_sh_o = _calc_stats(df_mpm_sh[(df_mpm_sh["sym"] == sym) & (df_mpm_sh["is_oos"] == 1)], "r_fix3")
        per_asset_rows.append({
            "sym": sym, "in_d11": sym in DELTA11,
            "is_thr_sz": map_sz_is[sym], "is_thr_mpm": map_mpm_is[sym], "shrunk_thr_mpm": map_mpm_sh[sym],
            "is_thr_mrp": map_mrp_is[sym], "overfit_thr_mpm": map_mpm_leak[sym],
            "base_all_r": s_base_a["net_r"], "base_oos_n": s_base_o["n"], "base_oos_r": s_base_o["net_r"], "base_oos_dd": s_base_o["dd"], "base_oos_pf": s_base_o["pf"],
            "mpm_g_oos_n": s_mg_o["n"], "mpm_g_oos_r": s_mg_o["net_r"], "mpm_g_oos_dd": s_mg_o["dd"], "mpm_g_oos_pf": s_mg_o["pf"],
            "mpm_pa_oos_n": s_pa_o["n"], "mpm_pa_oos_r": s_pa_o["net_r"], "mpm_pa_oos_dd": s_pa_o["dd"], "mpm_pa_oos_pf": s_pa_o["pf"],
            "mpm_sh_oos_n": s_sh_o["n"], "mpm_sh_oos_r": s_sh_o["net_r"], "mpm_sh_oos_dd": s_sh_o["dd"], "mpm_sh_oos_pf": s_sh_o["pf"],
        })

    # [4/4] Plot 4-panel chart
    print("\n[4/4] Rendering 4-panel comparison chart + JSON/MD reports...")
    fig, axes = plt.subplots(2, 2, figsize=(15, 10), facecolor="#0d1117")
    for ax in axes.flat:
        ax.set_facecolor("#161b22")
        ax.tick_params(colors="#c9d1d9", labelsize=9)
        for sp in ax.spines.values():
            sp.set_color("#30363d")
        ax.grid(True, alpha=0.18, color="#8b949e")

    plot_series = [
        ("SIMPLE_Z_G1.3", "Simple Z > 1.3 (Live)", "#58a6ff", 2.0),
        (f"MOD_Z_LOG_PM_G{g_mpm}", f"ModZ LogPM Global > {g_mpm}", "#3fb950", 2.0),
        ("MOD_Z_LOG_PM_PERASSET_IS", "ModZ LogPM Per-Asset (IS->OOS)", "#f0883e", 1.8),
        ("MOD_Z_LOG_PM_SHRUNK50_IS", "ModZ LogPM Shrunk 50/50 (IS->OOS)", "#d2a8ff", 1.8),
        (f"MOD_Z_RAW_POS_G{best_is_by_method['MOD_Z_RAW_POS'][0]}", f"ModZ RawPos Global > {best_is_by_method['MOD_Z_RAW_POS'][0]}", "#79c0ff", 1.4),
        ("MOD_Z_LOG_PM_OVERFIT_FULL", "ModZ Per-Asset (OVERFIT diag)", "#f85149", 1.2),
    ]
    # Panel 1: OOS Cumulative R (2025-2026)
    ax = axes[0, 0]
    for key, lbl, col, lw in plot_series:
        t = comparisons[key]
        to = t[t["is_oos"] == 1].sort_values("confirm_ts")
        if len(to):
            dts = pd.to_datetime(to["confirm_ts"], unit="s", utc=True)
            ls = "--" if "OVERFIT" in lbl else "-"
            ax.plot(dts, to["r_fix3"].cumsum().to_numpy(), label=lbl, color=col, linewidth=lw, linestyle=ls)
    ax.set_title("OOS 2025-2026 Cumulative R (FIXED_3R, Net Maker)", color="#e6edf3", fontsize=11)
    ax.set_ylabel("Cumulative R", color="#c9d1d9")
    ax.legend(fontsize=8, facecolor="#0d1117", edgecolor="#30363d", labelcolor="#c9d1d9")

    # Panel 2: OOS Drawdown R
    ax = axes[0, 1]
    for key, lbl, col, lw in plot_series[:5]:
        t = comparisons[key]
        to = t[t["is_oos"] == 1].sort_values("confirm_ts")
        if len(to):
            eq = to["r_fix3"].cumsum().to_numpy()
            dd = eq - np.maximum.accumulate(np.concatenate(([0.0], eq)))[1:]
            dts = pd.to_datetime(to["confirm_ts"], unit="s", utc=True)
            ax.plot(dts, dd, label=lbl, color=col, linewidth=lw)
    ax.set_title("OOS 2025-2026 Drawdown (R)", color="#e6edf3", fontsize=11)
    ax.set_ylabel("Drawdown R", color="#c9d1d9")

    # Panel 3: Threshold sweep Calmar (IS vs OOS) for SIMPLE_Z & MOD_Z_LOG_PM & MOD_Z_RAW_POS
    ax = axes[1, 0]
    for meth, col in (("SIMPLE_Z", "#58a6ff"), ("MOD_Z_LOG_PM", "#3fb950"), ("MOD_Z_RAW_POS", "#d2a8ff"), ("HYBRID_S13_MLPM", "#ffa657")):
        sr = [r for r in sweep_rows if r["method"] == meth]
        xs = [r["thr"] for r in sr]
        ax.plot(xs, [r["is"]["cal"] for r in sr], linestyle="--", marker="o", markersize=4, color=col, alpha=0.65, label=f"{meth} IS")
        ax.plot(xs, [r["oos"]["cal"] for r in sr], linestyle="-", marker="s", markersize=4, color=col, label=f"{meth} OOS")
    ax.set_title("Threshold Sweep: Calmar (Dashed=IS, Solid=OOS)", color="#e6edf3", fontsize=11)
    ax.set_xlabel("Z / Modified-Z Threshold", color="#c9d1d9")
    ax.set_ylabel("Calmar Ratio", color="#c9d1d9")
    ax.legend(fontsize=7, ncol=2, facecolor="#0d1117", edgecolor="#30363d", labelcolor="#c9d1d9")

    # Panel 4: Per-Asset OOS Net R delta (ModZ Shrunk vs Simple Z 1.3)
    ax = axes[1, 1]
    pa_sorted = sorted(per_asset_rows, key=lambda r: r["mpm_sh_oos_r"] - r["base_oos_r"])
    syms_p = [r["sym"] for r in pa_sorted]
    deltas = [r["mpm_sh_oos_r"] - r["base_oos_r"] for r in pa_sorted]
    cols_b = ["#3fb950" if d >= 0 else "#f85149" for d in deltas]
    ax.barh(range(len(syms_p)), deltas, color=cols_b, alpha=0.85)
    ax.set_yticks(range(len(syms_p)))
    ax.set_yticklabels(syms_p, fontsize=6.5, color="#c9d1d9")
    ax.axvline(0.0, color="#8b949e", linewidth=0.9)
    ax.set_title("Per-Asset OOS Delta R: ModZ LogPM Shrunk vs Simple Z > 1.3", color="#e6edf3", fontsize=11)
    ax.set_xlabel("OOS Delta Net R (2025-2026)", color="#c9d1d9")

    fig.suptitle("Modified Z-Score (0.6745 * (x - med) / MAD) vs Simple Z-Score (PM288) — ALL33 Un-Truncated Audit", color="#e6edf3", fontsize=13, y=0.995)
    plt.tight_layout(rect=[0, 0, 1, 0.975])
    fig.savefig(OUT_PNG, dpi=150, facecolor="#0d1117")
    plt.close(fig)

    payload = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "formula": "0.6745 * (x_i - median) / MAD",
        "split": {"is": "< 2025-01-01", "oos": "2025-01-01 .. 2026-12-05"},
        "meta": meta,
        "best_is_by_method": {k: {"thr": v[0], "is_cal": v[1]} for k, v in best_is_by_method.items()},
        "sweep": sweep_rows,
        "comparisons": comp_rows,
        "per_asset_calibration": per_asset_rows,
    }
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    # Compact Markdown summary
    md = [
        "# Modified Z-Score vs Simple Z-Score (`PM288`) — ALL33 Un-Truncated Calibration Report",
        f"- Generated: `{payload['generated_utc']}` | Elapsed: `{meta['elapsed_sec']}s`",
        f"- Bars: `{meta['total_bars']:,}` | Pre-eligible spikes: `{meta['pre_eligible_spikes']:,}` | BOS candidates: `{meta['bos_confirmed_candidates']:,}`",
        f"- `MAD == 0` pathology rate: **`RAW = {meta['mad0_raw_pct']}%`** | `LOG = {meta['mad0_log_pct']}%`",
        "- Replay: conservative SL-first 30m OHLC (`FIXED_3R` live default, plus `STEP3_3R` & `STEP3_5R` diagnostics). Strict `IS < 2025` vs `OOS 2025–2026`.",
        "",
        "## OOS Strategy Comparison (`2025–2026`, `FIXED_3R`, Net Maker)",
        "| Strategy | OOS N | OOS R | OOS PF | OOS DD | OOS Cal | OOS Taker R | HAC t | DSR | ΔR vs Simple Z>1.3 [95% CI] |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for c in comp_rows:
        o = c["oos"]
        md.append(f"| `{c['name']}` | {o['n']} | {o['net_r']:+.1f} | {o['pf']:.3f} | {o['dd']:.1f} | {o['cal']:.2f} | {c['oos_tk_r']:+.1f} | {o['t_hac']:+.2f} | {o['dsr']:.3f} | {c['diff_oos_r']:+.1f} [{c['diff_ci95'][0]:+.1f}, {c['diff_ci95'][1]:+.1f}] |")
    md += [
        "",
        "## Per-Asset IS-Calibrated Thresholds & Unseen OOS Results (`ALL33`)",
        "| Sym | D11 | SZ IS thr | ModZ_PM IS thr | ModZ_PM Shrunk | Base OOS R (DD) | ModZ Global OOS R (DD) | ModZ Shrunk OOS R (DD) | ModZ Unshrunk OOS R (DD) |",
        "|---|---|---:|---:|---:|---|---|---|---|",
    ]
    for r in sorted(per_asset_rows, key=lambda x: x["mpm_sh_oos_r"], reverse=True):
        md.append(
            f"| {r['sym']} | {'Y' if r['in_d11'] else '-'} | {r['is_thr_sz']:.1f} | {r['is_thr_mpm']:.1f} | {r['shrunk_thr_mpm']:.2f} | "
            f"{r['base_oos_r']:+.1f} ({r['base_oos_dd']:.1f}) | {r['mpm_g_oos_r']:+.1f} ({r['mpm_g_oos_dd']:.1f}) | "
            f"{r['mpm_sh_oos_r']:+.1f} ({r['mpm_sh_oos_dd']:.1f}) | {r['mpm_pa_oos_r']:+.1f} ({r['mpm_pa_oos_dd']:.1f}) |"
        )
    OUT_MD.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"Saved:\n  {OUT_JSON}\n  {OUT_MD}\n  {OUT_PNG}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
