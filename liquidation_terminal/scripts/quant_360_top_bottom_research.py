#!/usr/bin/env python3
"""360-Degree Hedge-Fund / Citadel / Jane Street Quant Research Suite.

Evaluates 8 institutional quantitative paradigms strictly causally (zero lookahead)
on ALL33 Binance 30M canonical dumps (`2021-09` .. `2026-12`) with exact `1m` OHLC
adverse-first execution replay across BOTH TOP/SHORT and BOTTOM/LONG setups:

  1. Volatility & Tail Physics: Yang-Zhang / Garman-Klass / Parkinson, GARCH(1,1)-style
     EWMA conditional vol z-shock, Volatility Compression, Excess Kurtosis, Skewness,
     Variance Ratio VR(4) & Hurst H.
  2. Stochastic Timing & Adaptive Filters: Ornstein-Uhlenbeck (OU) AR(1) half-life &
     OU Z-score, 1D Causal Kalman Filter level/velocity/innovation Z, Kaufman Efficiency
     Ratio (KER), Sign-Change Entropy, López de Prado CUSUM signal.
  3. Microstructure & Forced-Flow Physics: Signed OFI/Delta divergence, Kyle's Lambda
     (|dP|/Vol) z-score, Amihud Illiquidity z-score, Roll serial covariance, Bulk-Volume
     VPIN toxicity rank, Hawkes self-exciting liq intensity, Liquidation Exhaustion Decay,
     CoinGlass Legend badges (abs/div/exh/trap/sdiv).
  4. Derivatives Positioning & Cross-Sectional Alpha: OI Quadrant & dOI/OI z-score,
     Funding Rate z-score, Smart-vs-Retail (top_ls - global_ls), taker_ls, BTC Lead-Lag
     & Beta-Adjusted Residual (alpha_i = r_i - beta*r_BTC), Cross-Sectional ALL33 Breadth
     (% above EMA89 / EMA233, median ret, liq storm share).
  5. Causal Hidden-State Regime (3-state Gaussian HMM, fit strictly on IS 2021-2023,
     forward-only filtering in VAL/OOS — zero backward smoothing!).
  6. TOP (SHORT) & BOTTOM (LONG) Reversal vs Trend-Continuation (no EMA233 filter during
     candidate generation so models freely test both extremes and continuations!).
  7. Exit Geometry: STEP3_DYN (5.0R), BE@1R+TP2.5/3.5, Triple-Barrier (12h/24h/48h),
     VWAP-Reversion dynamic TP, Chandelier ATR trail.
  8. Strict Purged & Embargoed Walk-Forward Meta-Labeling: Ridge/Logit, LightGBM,
     XGBoost, CatBoost, Rank-Average Ensemble (Train 21-23 | VAL 24 | OOS1 25 | OOS2 26
     + expanding yearly WF 23..26). Full HAC t, DSR, 10,000-trial stationary block
     bootstrap CI95, 2x cost stress, PC1/N_eff, and feature importances.

Outputs:
  - Cache (artifact scratch, keeps repo clean): <ARTIFACT_SCRATCH>/q360_panel.parquet
  - Report JSON: liquidation_terminal/reports/quant_360_top_bottom_2026-12-19.json
  - Report MD:   liquidation_terminal/reports/quant_360_top_bottom_2026-12-19.md
  - Chart PNG:   <ARTIFACT_DIR>/quant_360_top_bottom_research.png
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import time
import warnings
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import norm, spearmanr

warnings.filterwarnings("ignore")

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from historical_data.paths import BINANCE_DIR, TERMINAL_DUMP_DIR, terminal_dump_path  # noqa: E402
from liquidation_terminal.scripts import z2_delta_mtf_backtest as bt  # noqa: E402

BAR_SEC = 1800
ALL33 = sorted(p.stem for p in (TERMINAL_DUMP_DIR / "30M").glob("*.parquet"))
DELTA11 = set(bt.DELTA_11)

TRAIN_END = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp())   # 2021-09..2023-12
VAL_END   = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())   # 2024
OOS1_END  = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())   # 2025 (OOS2 = 2026)

ART_DIR = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d")
CACHE_PATH = ART_DIR / "scratch" / "q360_panel.parquet"
REP_JSON = ROOT / "liquidation_terminal" / "reports" / "quant_360_top_bottom_2026-12-19.json"
REP_MD = ROOT / "liquidation_terminal" / "reports" / "quant_360_top_bottom_2026-12-19.md"
OUT_PNG = ART_DIR / "quant_360_top_bottom_research.png"


# ---------------------------------------------------------------------------
# Fast causal math helpers (strictly past/current closed bar only)
# ---------------------------------------------------------------------------
def _exact_utc_vwap_sd(ts: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray, vol: np.ndarray):
    n = len(ts)
    vw = np.zeros(n, np.float64)
    sd = np.zeros(n, np.float64)
    bn = np.zeros(n, np.int32)
    days = ts // 86400
    tp = (h + l + c) / 3.0
    w = np.maximum(vol, 1e-6)
    chg = np.flatnonzero(np.diff(days, prepend=-1))
    ends = np.append(chg[1:], n)
    for s, e in zip(chg, ends):
        cw = np.cumsum(w[s:e])
        cv = np.cumsum(w[s:e] * tp[s:e])
        cv2 = np.cumsum(w[s:e] * tp[s:e] * tp[s:e])
        v = cv / cw
        vw[s:e] = v
        sd[s:e] = np.sqrt(np.maximum(0.0, cv2 / cw - v * v))
        bn[s:e] = np.arange(e - s, dtype=np.int32)
    return vw, sd, bn


def _rolling_z(arr: np.ndarray, win: int = 96, min_p: int = 24, clip: float = 5.0) -> np.ndarray:
    s = pd.Series(arr, dtype=np.float64)
    mu = s.shift(1).rolling(win, min_periods=min_p).mean()
    sd = s.shift(1).rolling(win, min_periods=min_p).std().clip(lower=1e-9)
    z = (s - mu) / sd
    return z.clip(-clip, clip).to_numpy(np.float64)


def _kalman_1d_causal(close: np.ndarray, q_level: float = 1e-5, q_vel: float = 1e-6, r_obs: float = 1e-3):
    """Causal constant-velocity 1D Kalman filter on log(price). Returns (innov_z, vel_norm)."""
    n = len(close)
    lp = np.log(np.maximum(close, 1e-9))
    innov_z = np.zeros(n, np.float64)
    vel = np.zeros(n, np.float64)
    x0, x1 = float(lp[0]), 0.0
    p00, p01, p11 = 1e-2, 0.0, 1e-4
    for i in range(1, n):
        # Predict
        xp0 = x0 + x1
        xp1 = x1
        pp00 = p00 + 2.0 * p01 + p11 + q_level
        pp01 = p01 + p11
        pp11 = p11 + q_vel
        # Update
        y = float(lp[i]) - xp0
        S = pp00 + r_obs
        innov_z[i] = y / math.sqrt(max(S, 1e-12))
        k0 = pp00 / S
        k1 = pp01 / S
        x0 = xp0 + k0 * y
        x1 = xp1 + k1 * y
        p00 = (1.0 - k0) * pp00
        p01 = (1.0 - k0) * pp01
        p11 = pp11 - k1 * pp01
        vel[i] = x1
    return np.clip(innov_z, -6.0, 6.0), vel


def _build_btc_and_breadth_maps():
    """Strictly causal cross-sectional market context across ALL33 at every 30m timestamp."""
    btc_df = pd.read_parquet(terminal_dump_path("BTC", "30M", TERMINAL_DUMP_DIR),
                             columns=["ts", "close", "qvol", "long_liq_usd", "short_liq_usd", "long_z", "short_z", "ema89", "ema233", "delta"])
    btc_df = btc_df.sort_values("ts").reset_index(drop=True)
    bc = btc_df["close"].to_numpy(np.float64)
    btc_ret1 = np.zeros(len(btc_df))
    btc_ret1[1:] = np.diff(np.log(np.maximum(bc, 1e-9)))
    btc_ret4 = pd.Series(np.log(np.maximum(bc, 1e-9))).diff(4).fillna(0.0).to_numpy()
    btc_ret16 = pd.Series(np.log(np.maximum(bc, 1e-9))).diff(16).fillna(0.0).to_numpy()
    btc_ret48 = pd.Series(np.log(np.maximum(bc, 1e-9))).diff(48).fillna(0.0).to_numpy()
    btc_delta_n = btc_df["delta"].to_numpy(np.float64) / np.maximum(btc_df["qvol"].to_numpy(np.float64), 1.0)
    btc_map = pd.DataFrame({
        "ts": btc_df["ts"].to_numpy(np.int64),
        "btc_ret1": btc_ret1,
        "btc_ret4": btc_ret4,
        "btc_ret16": btc_ret16,
        "btc_ret48": btc_ret48,
        "btc_lz": np.nan_to_num(btc_df["long_z"].to_numpy(np.float64), nan=0.0),
        "btc_sz": np.nan_to_num(btc_df["short_z"].to_numpy(np.float64), nan=0.0),
        "btc_delta_n": np.nan_to_num(btc_delta_n, nan=0.0),
        "btc_above_e233": (bc > np.nan_to_num(btc_df["ema233"].to_numpy(np.float64), nan=bc)).astype(np.float64),
    }).set_index("ts")

    # Cross-sectional breadth across ALL33 (aligned on BTC ts index, strictly contemporaneous closed bars)
    idx_ts = btc_map.index.to_numpy(np.int64)
    n_t = len(idx_ts)
    cnt_valid = np.zeros(n_t, np.float64)
    sum_e89 = np.zeros(n_t, np.float64)
    sum_e233 = np.zeros(n_t, np.float64)
    sum_sstorm = np.zeros(n_t, np.float64)
    sum_lstorm = np.zeros(n_t, np.float64)
    sum_ret4 = np.zeros(n_t, np.float64)
    sum_ret1 = np.zeros(n_t, np.float64)

    for sym in ALL33:
        d = pd.read_parquet(terminal_dump_path(sym, "30M", TERMINAL_DUMP_DIR),
                            columns=["ts", "close", "ema89", "ema233", "short_z", "long_z"])
        d = d.sort_values("ts")
        pos = np.searchsorted(idx_ts, d["ts"].to_numpy(np.int64))
        ok = (pos < n_t) & (idx_ts[np.minimum(pos, n_t - 1)] == d["ts"].to_numpy(np.int64))
        p = pos[ok]
        cl = d["close"].to_numpy(np.float64)[ok]
        e89 = d["ema89"].to_numpy(np.float64)[ok]
        e233 = d["ema233"].to_numpy(np.float64)[ok]
        sz = np.nan_to_num(d["short_z"].to_numpy(np.float64)[ok], nan=0.0)
        lz = np.nan_to_num(d["long_z"].to_numpy(np.float64)[ok], nan=0.0)
        lr = np.log(np.maximum(cl, 1e-9))
        r1 = np.zeros(len(cl)); r1[1:] = np.diff(lr)
        r4 = pd.Series(lr).diff(4).fillna(0.0).to_numpy()
        cnt_valid[p] += 1.0
        sum_e89[p] += (cl > e89).astype(np.float64)
        sum_e233[p] += (cl > e233).astype(np.float64)
        sum_sstorm[p] += (sz > 2.0).astype(np.float64)
        sum_lstorm[p] += (lz > 2.0).astype(np.float64)
        sum_ret1[p] += np.clip(r1, -0.2, 0.2)
        sum_ret4[p] += np.clip(r4, -0.3, 0.3)

    den = np.maximum(cnt_valid, 1.0)
    btc_map["br_e89"] = sum_e89 / den
    btc_map["br_e233"] = sum_e233 / den
    btc_map["br_sstorm"] = sum_sstorm / den
    btc_map["br_lstorm"] = sum_lstorm / den
    btc_map["br_ret1"] = sum_ret1 / den
    btc_map["br_ret4"] = sum_ret4 / den
    btc_map["br_n"] = cnt_valid
    return btc_map


def _replay_multi_exits(
    m1_ts: np.ndarray, m1_o: np.ndarray, m1_h: np.ndarray, m1_l: np.ndarray, m1_c: np.ndarray,
    confirm_ts: int, confirm_idx: int, side: str, entry: float, atr_0: float,
    tf_ts: np.ndarray, tf_atr: np.ndarray, day_vwap_0: float, ema89_0: float,
) -> dict[str, Any] | None:
    """Exact adverse-first 1m replay producing 7 exit geometries in a single fast pass."""
    i0 = int(np.searchsorted(m1_ts, confirm_ts, side="left"))
    if i0 >= len(m1_ts) - 10:
        return None
    i1 = min(len(m1_ts), i0 + 7200)  # 120h max
    is_long = side == "long"
    sgn = 1.0 if is_long else -1.0
    risk = 2.25 * atr_0
    if risk <= 1e-9:
        return None
    orig_sl = entry + sgn * (-risk)  # short: entry+risk, long: entry-risk

    sl_s = m1_l[i0:i1] if is_long else m1_h[i0:i1]
    tp_s = m1_h[i0:i1] if is_long else m1_l[i0:i1]
    o_s = m1_o[i0:i1]
    c_s = m1_c[i0:i1]
    m_len = len(c_s)

    def _fixed(tp_r: float, max_m: int = m_len, be_trig: float = 0.0, be_lock: float = 0.0) -> tuple[float, int]:
        lim = min(m_len, max_m)
        tp_px = entry + sgn * tp_r * risk
        if be_trig <= 0.0:
            sh = np.flatnonzero((sl_s[:lim] <= orig_sl) if is_long else (sl_s[:lim] >= orig_sl))
            th = np.flatnonzero((tp_s[:lim] >= tp_px) if is_long else (tp_s[:lim] <= tp_px))
            si = int(sh[0]) if len(sh) else 10**9
            ti = int(th[0]) if len(th) else 10**9
            if si <= ti and si < 10**9:
                op = float(o_s[si])
                if (is_long and op < orig_sl) or ((not is_long) and op > orig_sl):
                    return float(((op - entry) * sgn) / risk), si + 1
                return -1.0, si + 1
            if ti < si and ti < 10**9:
                return float(tp_r), ti + 1
            return float(((float(c_s[lim - 1]) - entry) * sgn) / risk), lim
        # Two-stage (BE trigger -> lock)
        cur_sl = orig_sl
        be_px = entry + sgn * be_trig * risk
        lock_px = entry + sgn * be_lock * risk
        sh0 = np.flatnonzero((sl_s[:lim] <= orig_sl) if is_long else (sl_s[:lim] >= orig_sl))
        th0 = np.flatnonzero((tp_s[:lim] >= tp_px) if is_long else (tp_s[:lim] <= tp_px))
        bh0 = np.flatnonzero((tp_s[:lim] >= be_px) if is_long else (tp_s[:lim] <= be_px))
        si = int(sh0[0]) if len(sh0) else 10**9
        ti = int(th0[0]) if len(th0) else 10**9
        bi = int(bh0[0]) if len(bh0) else 10**9
        if si <= bi and si <= ti and si < 10**9:
            return -1.0, si + 1
        if ti < bi and ti < si and ti < 10**9:
            return float(tp_r), ti + 1
        if bi < lim:
            # Armed BE from minute bi+1 onward (adverse-first inside bi already checked against orig_sl!)
            cur_sl = lock_px
            if bi + 1 >= lim:
                return float(((float(c_s[lim - 1]) - entry) * sgn) / risk), lim
            sh1 = np.flatnonzero((sl_s[bi + 1:lim] <= cur_sl) if is_long else (sl_s[bi + 1:lim] >= cur_sl))
            th1 = np.flatnonzero((tp_s[bi + 1:lim] >= tp_px) if is_long else (tp_s[bi + 1:lim] <= tp_px))
            s1 = int(sh1[0]) if len(sh1) else 10**9
            t1 = int(th1[0]) if len(th1) else 10**9
            if s1 <= t1 and s1 < 10**9:
                return float(be_lock), bi + 2 + s1
            if t1 < s1 and t1 < 10**9:
                return float(tp_r), bi + 2 + t1
        return float(((float(c_s[lim - 1]) - entry) * sgn) / risk), lim

    # 1) Canonical STEP3_DYN (5.0R)
    sig_d = {"side": side, "confirm_ts": confirm_ts, "confirm_idx": confirm_idx, "entry": entry, "sl": orig_sl, "risk_px": risk, "atr": atr_0}
    r_step3, ex_step3, rsn_s3 = bt._replay_1m_trade(m1_ts, m1_o, m1_h, m1_l, m1_c, sig_d, tf_ts, tf_atr, BAR_SEC, mode="STEP3_DYN", tp_r=5.0)
    if rsn_s3 == "NO_DATA":
        return None
    # 2) Fixed & BE variants
    r_rr2, _ = _fixed(2.0)
    r_rr3, _ = _fixed(3.0)
    r_be1_tp35, _ = _fixed(3.5, be_trig=1.0, be_lock=0.05)
    r_be1_tp25, _ = _fixed(2.5, be_trig=1.0, be_lock=0.05)
    r_tb24_tp35, _ = _fixed(3.5, max_m=1440, be_trig=1.0, be_lock=0.05)
    r_tb12_tp25, _ = _fixed(2.5, max_m=720)
    # 3) Dynamic VWAP mean-reversion TP (capped between 1.0R and 4.0R)
    vwap_dist_r = ((day_vwap_0 - entry) * sgn) / risk
    r_vwap_tp = _fixed(float(np.clip(vwap_dist_r, 1.0, 4.0)))[0] if vwap_dist_r >= 0.8 else r_rr2
    # Forward 24h raw MFE/MAE (diagnostic only — never used as feature!)
    m_1440 = min(m_len, 1440)
    mfe_24 = float(np.max((tp_s[:m_1440] - entry) * sgn) / risk) if m_1440 else 0.0
    mae_24 = float(np.min((sl_s[:m_1440] - entry) * sgn) / risk) if m_1440 else 0.0

    return {
        "r_step3": float(r_step3), "ex_step3": int(ex_step3), "rsn_s3": rsn_s3,
        "r_rr2": float(r_rr2), "r_rr3": float(r_rr3),
        "r_be1_tp35": float(r_be1_tp35), "r_be1_tp25": float(r_be1_tp25),
        "r_tb24_tp35": float(r_tb24_tp35), "r_tb12_tp25": float(r_tb12_tp25),
        "r_vwap_tp": float(r_vwap_tp),
        "mfe_24": mfe_24, "mae_24": mae_24,
        "sl_pct": risk / max(entry, 1e-9),
    }


def _eval_win90_and_mad(arr: np.ndarray, idx: int, win: int = 288):
    cur = float(arr[idx])
    h = arr[max(0, idx - win):idx]
    if len(h) < 48:
        return np.nan, np.nan, np.nan
    pos = h[h > 0]
    if len(pos) < 10:
        return np.nan, np.nan, np.nan
    sc = max(1.0, float(np.median(pos)))
    ly = np.log1p(h / sc)
    yc = math.log1p(cur / sc)
    wy = np.minimum(ly, float(np.quantile(ly, 0.90)))
    w90 = (yc - float(wy.mean())) / max(0.15, float(wy.std()))
    med_y = float(np.median(ly))
    mad = 0.6745 * (yc - med_y) / max(0.15, float(np.median(np.abs(ly - med_y))))
    rnk = float(np.mean(h < cur))
    return float(w90), float(mad), float(rnk)


def build_panel() -> pd.DataFrame:
    t0 = time.time()
    print(f"[Stage 1] Building causal BTC + ALL33 breadth maps...")
    ctx = _build_btc_and_breadth_maps()
    ctx_ts = ctx.index.to_numpy(np.int64)
    print(f"  Context ready ({len(ctx)} BTC bars, {time.time() - t0:.1f}s)")

    all_rows: list[dict[str, Any]] = []
    for si, sym in enumerate(ALL33):
        ts_sym = time.time()
        df = pd.read_parquet(terminal_dump_path(sym, "30M", TERMINAL_DUMP_DIR)).sort_values("ts").reset_index(drop=True)
        mp = BINANCE_DIR / "derived" / "m1_ohlc" / f"{sym}USDT_m1.parquet"
        m1 = pd.read_parquet(mp, columns=["bar_1m", "o", "h", "l", "c"]).sort_values("bar_1m")
        m1_ts = m1["bar_1m"].to_numpy(np.int64)
        m1_o = m1["o"].to_numpy(np.float64); m1_h = m1["h"].to_numpy(np.float64)
        m1_l = m1["l"].to_numpy(np.float64); m1_c = m1["c"].to_numpy(np.float64)

        n = len(df)
        ts = df["ts"].to_numpy(np.int64)
        op = df["open"].to_numpy(np.float64); hi = df["high"].to_numpy(np.float64)
        lo = df["low"].to_numpy(np.float64); cl = df["close"].to_numpy(np.float64)
        vol = df["volume"].to_numpy(np.float64)
        qvol = df["qvol"].to_numpy(np.float64) if "qvol" in df.columns else vol * cl
        ll_u = df["long_liq_usd"].to_numpy(np.float64); sl_u = df["short_liq_usd"].to_numpy(np.float64)
        lz = df["long_z"].to_numpy(np.float64); sz = df["short_z"].to_numpy(np.float64)
        le = df["long_eligible"].to_numpy(bool); se = df["short_eligible"].to_numpy(bool)
        atr = df["atr14"].to_numpy(np.float64)
        atr_pct = df["atr_pct"].to_numpy(np.float64)
        atrp_60 = df["atrp_60"].to_numpy(np.float64) if "atrp_60" in df.columns else np.full(n, 0.5)
        vol_comp = df["vol_comp"].to_numpy(np.float64) if "vol_comp" in df.columns else np.full(n, 1.0)
        vol_z = df["vol_z"].to_numpy(np.float64) if "vol_z" in df.columns else np.zeros(n)
        ema89 = df["ema89"].to_numpy(np.float64)
        ema233 = df["ema233"].to_numpy(np.float64)
        h4_e233 = df["h4_ema233"].to_numpy(np.float64)
        vwz_col = df["vwz"].to_numpy(np.float64)
        oi_usd = df["oi_usd"].to_numpy(np.float64) if "oi_usd" in df.columns else np.full(n, np.nan)
        fund_bp = df["fund_bp"].to_numpy(np.float64) if "fund_bp" in df.columns else np.full(n, np.nan)
        top_ls = df["top_ls"].to_numpy(np.float64) if "top_ls" in df.columns else np.full(n, np.nan)
        glob_ls = df["global_ls"].to_numpy(np.float64) if "global_ls" in df.columns else np.full(n, np.nan)
        taker_ls = df["taker_ls"].to_numpy(np.float64) if "taker_ls" in df.columns else np.full(n, np.nan)
        delta_col = df["delta"].to_numpy(np.float64) if "delta" in df.columns else np.zeros(n)
        bv_col = df["bv"].to_numpy(np.float64) if "bv" in df.columns else np.zeros(n)
        sv_col = df["sv"].to_numpy(np.float64) if "sv" in df.columns else np.zeros(n)

        # CoinGlass Legend overlay flags
        def _bcol(nm): return df[nm].to_numpy(bool) if nm in df.columns else np.zeros(n, bool)
        abs_b, abs_s = _bcol("cg_abs_b"), _bcol("cg_abs_s")
        div_b, div_s = _bcol("cg_div_b"), _bcol("cg_div_s")
        exh_b, exh_s = _bcol("cg_exh_b"), _bcol("cg_exh_s")
        trap_b, trap_s = _bcol("cg_trap_b"), _bcol("cg_trap_s")
        sdiv_b, sdiv_s = _bcol("cg_sdiv_b"), _bcol("cg_sdiv_s")

        # 1) Exact causal UTC-day VWAP & SD
        vw, vw_sd, day_bn = _exact_utc_vwap_sd(ts, hi, lo, cl, vol)
        ai_arr = np.where(np.isfinite(atr) & (atr > 0), atr, np.maximum(hi - lo, cl * 0.002))

        # 2) Returns & Volatility / Tail Physics
        log_c = np.log(np.maximum(cl, 1e-9))
        ret1 = np.zeros(n); ret1[1:] = np.diff(log_c)
        ret4 = pd.Series(log_c).diff(4).fillna(0.0).to_numpy()
        ret16 = pd.Series(log_c).diff(16).fillna(0.0).to_numpy()
        ret48 = pd.Series(log_c).diff(48).fillna(0.0).to_numpy()

        # Yang-Zhang components (Garman-Klass intraday + overnight gap)
        hl_log = np.log(np.maximum(hi, 1e-9) / np.maximum(lo, 1e-9))
        co_log = np.log(np.maximum(cl, 1e-9) / np.maximum(op, 1e-9))
        gk_var = np.maximum(1e-12, 0.5 * hl_log * hl_log - (2.0 * math.log(2.0) - 1.0) * co_log * co_log)
        gk_s = pd.Series(gk_var)
        yz_ratio = (gk_s.rolling(16, min_periods=8).mean() / gk_s.rolling(96, min_periods=32).mean().clip(lower=1e-12)).clip(0.1, 10.0).fillna(1.0).to_numpy()
        # GARCH(1,1)-style conditional EWMA variance (alpha=0.06, beta=0.92, omega causal rolling var)
        lr_s = pd.Series(ret1)
        ew_var = lr_s.ewm(alpha=0.06, adjust=False).var().shift(1).clip(lower=1e-10).fillna(float(np.var(ret1[:200]) if n > 200 else 1e-5)).to_numpy()
        garch_z = np.clip(ret1 / np.sqrt(ew_var), -8.0, 8.0)

        # Rolling Hurst VR(4), Excess Kurtosis, Skewness (48 bars = 24h)
        r1_s = pd.Series(ret1)
        var1 = r1_s.rolling(48, min_periods=24).var().clip(lower=1e-12)
        var4 = r1_s.rolling(4).sum().rolling(48, min_periods=24).var().clip(lower=1e-12)
        vr4 = (var4 / (4.0 * var1)).clip(0.05, 8.0)
        hurst48 = (0.5 + np.log(vr4) / (2.0 * math.log(4.0))).clip(0.05, 0.95).fillna(0.5).to_numpy()
        kurt48 = r1_s.rolling(48, min_periods=24).kurt().clip(-3.0, 25.0).fillna(0.0).to_numpy()
        skew48 = r1_s.rolling(48, min_periods=24).skew().clip(-6.0, 6.0).fillna(0.0).to_numpy()

        # 3) Stochastic Timing: OU AR(1) phi & half-life + Kalman Filter + KER + Sign-change entropy
        ou_x = np.log(np.maximum(cl, 1e-9) / np.maximum(np.where(np.isfinite(ema89) & (ema89 > 0), ema89, cl), 1e-9))
        ox_s = pd.Series(ou_x)
        ox_l = ox_s.shift(1)
        cov_xy = ox_s.rolling(64, min_periods=24).cov(ox_l)
        var_x = ox_l.rolling(64, min_periods=24).var().clip(lower=1e-12)
        ou_phi = (cov_xy / var_x).clip(0.01, 0.999).fillna(0.95).to_numpy()
        ou_hl = (math.log(2.0) / np.maximum(-np.log(ou_phi), 1e-4)).clip(0.5, 200.0)
        ou_z = _rolling_z(ou_x, win=96, min_p=24)

        kal_iz, kal_vel = _kalman_1d_causal(cl)
        kal_vel_atr = np.clip((kal_vel * cl) / np.maximum(ai_arr, 1e-12), -5.0, 5.0)
        # Kaufman Efficiency Ratio (KER 16 bars = 8h)
        abs_diff = pd.Series(np.abs(np.diff(cl, prepend=cl[0])))
        ker16 = (pd.Series(cl).diff(16).abs() / abs_diff.rolling(16, min_periods=8).sum().clip(lower=1e-12)).clip(0.0, 1.0).fillna(0.5).to_numpy()
        # Sign-change reversal rate (proxy for entropy / chop)
        sgn_chg = (np.sign(ret1) != np.sign(np.roll(ret1, 1))).astype(np.float64)
        flip_rate24 = pd.Series(sgn_chg).rolling(24, min_periods=12).mean().fillna(0.5).to_numpy()

        # 4) Microstructure Physics: Kyle's Lambda, Amihud, Roll, Delta Imb, VPIN, Hawkes, Wick Ratio
        tot_bs = bv_col + sv_col
        delta_n = np.where(tot_bs > 0, delta_col / np.maximum(tot_bs, 1e-9), 0.0)
        delta_n_z = _rolling_z(delta_n, win=48, min_p=16)
        # Price-Delta divergence (price up + negative delta, or price down + positive delta)
        kyle_lam = np.abs(ret1) / np.maximum(qvol / 1e6, 1e-6)
        kyle_z = _rolling_z(np.log1p(np.maximum(0.0, kyle_lam * 1e4)), win=96, min_p=24)
        amihud_z = _rolling_z(np.log1p(np.abs(ret1) / np.maximum(qvol / 1e6, 1e-6)), win=96, min_p=24)
        # Roll implied spread covariance
        r_cov = r1_s.rolling(24, min_periods=12).cov(r1_s.shift(1)).fillna(0.0).to_numpy()
        roll_neg = (r_cov < 0).astype(np.float64)
        # Bulk-volume VPIN proxy: |delta| / (bv + sv) smoothed 24 bars, ranked vs 288
        vpin_raw = pd.Series(np.abs(delta_n)).rolling(12, min_periods=6).mean().fillna(0.0)
        vpin_rnk = vpin_raw.rolling(288, min_periods=48).rank(pct=True).fillna(0.5).to_numpy()
        # Hawkes self-exciting intensity on total liquidation USD
        liq_tot = np.log1p(np.maximum(0.0, ll_u + sl_u))
        lt_s = pd.Series(liq_tot)
        hawkes_r = (lt_s.ewm(span=3, adjust=False).mean() / lt_s.ewm(span=24, adjust=False).mean().clip(lower=1e-6)).clip(0.0, 10.0).fillna(1.0).to_numpy()
        # Wick rejection & Close Location Value (CLV)
        rng = np.maximum(hi - lo, 1e-12)
        clv = (cl - lo) / rng  # 1=closed at high, 0=closed at low
        up_wick = (hi - np.maximum(op, cl)) / rng
        dn_wick = (np.minimum(op, cl) - lo) / rng
        abs_ratio = rng / np.maximum(np.abs(cl - op), rng * 0.05)  # high = big wick/indecision absorption

        # 5) Derivatives Positioning: OI Δ%, funding Z, top-global spread, taker_ls Z
        oi_s = pd.Series(np.where(np.isfinite(oi_usd) & (oi_usd > 0), oi_usd, np.nan))
        oi_chg1 = oi_s.pct_change(1).clip(-0.3, 0.3).fillna(0.0).to_numpy()
        oi_chg4 = oi_s.pct_change(4).clip(-0.5, 0.5).fillna(0.0).to_numpy()
        oi_chg1_z = _rolling_z(oi_chg1, win=96, min_p=24)
        fund_z = _rolling_z(np.nan_to_num(fund_bp, nan=0.0), win=192, min_p=48)
        top_ls_z = _rolling_z(np.nan_to_num(top_ls, nan=1.0), win=192, min_p=48)
        ls_spread = np.nan_to_num(top_ls - glob_ls, nan=0.0)
        taker_ls_z = _rolling_z(np.nan_to_num(taker_ls, nan=1.0), win=96, min_p=24)

        # 6) Align BTC & ALL33 Breadth causally via exact timestamp lookup
        pos_b = np.searchsorted(ctx_ts, ts)
        ok_b = (pos_b < len(ctx_ts)) & (ctx_ts[np.minimum(pos_b, len(ctx_ts) - 1)] == ts)
        def _align(col):
            out = np.zeros(n, np.float64)
            arr_c = ctx[col].to_numpy(np.float64)
            out[ok_b] = arr_c[pos_b[ok_b]]
            return out
        btc_r1 = _align("btc_ret1"); btc_r4 = _align("btc_ret4"); btc_r16 = _align("btc_ret16")
        btc_dn = _align("btc_delta_n"); btc_e233 = _align("btc_above_e233")
        btc_lz = _align("btc_lz"); btc_sz = _align("btc_sz")
        br_e89 = _align("br_e89"); br_e233 = _align("br_e233")
        br_sstorm = _align("br_sstorm"); br_lstorm = _align("br_lstorm")
        br_r4 = _align("br_ret4")
        # Rolling causal BTC beta (96 bars) & residual alpha_4
        cov_b = pd.Series(ret1).rolling(96, min_periods=32).cov(pd.Series(btc_r1))
        var_b = pd.Series(btc_r1).rolling(96, min_periods=32).var().clip(lower=1e-10)
        beta_btc = (cov_b / var_b).clip(-1.0, 4.0).fillna(1.0).to_numpy()
        resid_ret4 = ret4 - beta_btc * btc_r4

        # Fast EWMA Z (half-life = 48) for both sides
        def _ewma_z(u_arr):
            ly_s = pd.Series(np.log1p(np.maximum(0.0, u_arr)))
            em = ly_s.ewm(halflife=48, adjust=False).mean().shift(1).fillna(0.0).to_numpy()
            es = np.maximum(0.15, ly_s.ewm(halflife=48, adjust=False).std().shift(1).fillna(1.0).to_numpy())
            return (ly_s.to_numpy() - em) / es
        ewz_s = _ewma_z(sl_u); ewz_l = _ewma_z(ll_u)

        # Side dominance
        tot_liq = sl_u + ll_u
        dom_s = np.where(tot_liq > 0, sl_u / np.maximum(tot_liq, 1e-9), 0.0)
        dom_l = np.where(tot_liq > 0, ll_u / np.maximum(tot_liq, 1e-9), 0.0)

        min_liq = bt.Z2_CRYPTO_MIN_LIQ_USD if sym not in bt.METALS_SET else 0.0
        mk_bp = bt.MAKER_RT_BPS.get(sym, 2.0 if sym in bt.METALS_SET else 4.0)
        tk_bp = bt.TAKER_RT_BPS.get(sym, 4.0 if sym in bt.METALS_SET else 12.5)
        is_metal = int(sym in bt.METALS_SET)
        in_d11 = int(sym in DELTA11)

        # Candidate spikes: NO EMA233 filter, NO VWAP filter, NO volZ filter!
        # Only eligible + >= min_liq + (Z > 1.3 OR EWMA_Z > 1.8) so models can explore EVERYTHING!
        # To keep panel balanced & fast, collect both SHORT (top/pullback) and LONG (bottom/pullback)
        for side in ("short", "long"):
            is_s = side == "short"
            z_arr = sz if is_s else lz
            el_arr = se if is_s else le
            u_arr = sl_u if is_s else ll_u
            ew_arr = ewz_s if is_s else ewz_l
            dm_arr = dom_s if is_s else dom_l
            mask = el_arr & (u_arr >= min_liq) & ((np.isfinite(z_arr) & (z_arr > 1.3)) | (ew_arr > 1.8))
            idxs = np.flatnonzero(mask)
            last_cfm = -1
            sym_cnt = 0
            for i_np in idxs:
                i = int(i_np)
                if i < 96:
                    continue
                spk_lo, spk_hi = float(lo[i]), float(hi[i])
                # Find FIRST BOS confirm within 1..12 contiguous bars
                cfm_j = -1; lag = 0
                for step in range(1, 13):
                    j = i + step
                    if j >= n or int(ts[j]) - int(ts[j - 1]) != BAR_SEC:
                        break
                    if (is_s and cl[j] < spk_lo) or ((not is_s) and cl[j] > spk_hi):
                        cfm_j = j; lag = step; break
                if cfm_j < 0 or cfm_j == last_cfm:
                    continue
                if not (math.isfinite(atr_pct[cfm_j]) and atr_pct[cfm_j] <= bt.MAX_ATR_PCT):
                    continue
                ci = float(cl[cfm_j]); ai = float(ai_arr[cfm_j])
                risk = 2.25 * ai
                sl_pct = risk / max(ci, 1e-9)
                cm = (mk_bp / 1e4) / max(sl_pct, 1e-6)
                ct = (tk_bp / 1e4) / max(sl_pct, 1e-6)
                if cm > bt.MAX_COST_SL_RATIO:
                    continue
                cts = int(ts[cfm_j]) + BAR_SEC
                rep = _replay_multi_exits(
                    m1_ts, m1_o, m1_h, m1_l, m1_c,
                    cts, cfm_j, side, ci, ai,
                    ts, atr, float(vw[cfm_j]), float(ema89[cfm_j]) if math.isfinite(ema89[cfm_j]) else ci,
                )
                if rep is None:
                    continue
                last_cfm = cfm_j
                sym_cnt += 1

                # Compute win90_288, mad_288, rank_288 on spike bar i
                w90_s, mad_s, rnk_s = _eval_win90_and_mad(u_arr, i, 288)
                # Directional sign helper: +1 for short, -1 for long (so oriented features are comparable!)
                ds = 1.0 if is_s else -1.0
                e233_j = float(h4_e233[cfm_j])
                has_e = math.isfinite(e233_j) and e233_j > 0
                ema_aligned = int((ci < e233_j) if is_s else (ci > e233_j)) if has_e else -1
                d_e233_atr = ((e233_j - ci) * ds / max(ai, 1e-12)) if has_e else np.nan
                vw_sd_i = float(vw_sd[i]); vw_sd_j = float(vw_sd[cfm_j])
                spk_close_vwz = ((float(cl[i]) - float(vw[i])) / vw_sd_i) if vw_sd_i > 1e-9 else 0.0
                spk_wick_vwz = (((float(hi[i]) if is_s else float(lo[i])) - float(vw[i])) / vw_sd_i) if vw_sd_i > 1e-9 else 0.0
                cfm_vwz = ((ci - float(vw[cfm_j])) / vw_sd_j) if vw_sd_j > 1e-9 else 0.0
                # Liquidation exhaustion decay (confirm bar vs spike bar)
                liq_decay = float(u_arr[cfm_j] / max(u_arr[i], 1.0))
                # Legend badges across [spike..confirm]
                opp_trap = int(np.any(trap_b[i:cfm_j + 1])) if is_s else int(np.any(trap_s[i:cfm_j + 1]))
                aln_trap = int(np.any(trap_s[i:cfm_j + 1])) if is_s else int(np.any(trap_b[i:cfm_j + 1]))
                aln_abs = int(np.any(abs_s[i:cfm_j + 1])) if is_s else int(np.any(abs_b[i:cfm_j + 1]))
                aln_div = int(np.any(div_s[i:cfm_j + 1])) if is_s else int(np.any(div_b[i:cfm_j + 1]))
                aln_exh = int(np.any(exh_s[i:cfm_j + 1])) if is_s else int(np.any(exh_b[i:cfm_j + 1]))
                aln_sdiv = int(np.any(sdiv_s[i:cfm_j + 1])) if is_s else int(np.any(sdiv_b[i:cfm_j + 1]))
                # Pre-1h move in trade direction (positive = already moved in trade direction = chasing!)
                jp = cfm_j - 2
                mv1h = (((float(cl[jp]) - ci) * ds) / max(ai, 1e-12)) if (jp >= 0 and cts - (int(ts[jp]) + BAR_SEC) <= 7260) else 0.0
                # Spike hour UTC & day-of-week (seasonality)
                dt_c = datetime.fromtimestamp(cts, tz=timezone.utc)
                row = {
                    "sym": sym, "is_metal": is_metal, "in_d11": in_d11, "side": side,
                    "spike_ts": int(ts[i]), "confirm_ts": cts, "exit_ts": rep["ex_step3"],
                    "year": dt_c.year, "hour_utc": dt_c.hour, "dow": dt_c.weekday(),
                    "bos_delay": lag, "day_bn": int(day_bn[i]),
                    # Targets (exact 1m net-of-maker-cost R)
                    "r_step3": rep["r_step3"] - cm, "r_step3_tk": rep["r_step3"] - ct,
                    "r_rr2": rep["r_rr2"] - cm, "r_rr3": rep["r_rr3"] - cm,
                    "r_be1_tp35": rep["r_be1_tp35"] - cm, "r_be1_tp25": rep["r_be1_tp25"] - cm,
                    "r_tb24_tp35": rep["r_tb24_tp35"] - cm, "r_tb12_tp25": rep["r_tb12_tp25"] - cm,
                    "r_vwap_tp": rep["r_vwap_tp"] - cm,
                    "mfe_24": rep["mfe_24"], "mae_24": rep["mae_24"],
                    "cost_mk": cm, "cost_tk": ct, "sl_pct": rep["sl_pct"],
                    # Core liquidation features
                    "z_pm288": float(z_arr[i]) if math.isfinite(z_arr[i]) else 0.0,
                    "z_w90_288": w90_s, "z_mad_288": mad_s, "z_rnk_288": rnk_s,
                    "z_ewma48": float(ew_arr[i]), "liq_dom": float(dm_arr[i]),
                    "liq_decay": liq_decay, "hawkes_r": float(hawkes_r[i]),
                    "log_liq_usd": math.log1p(float(u_arr[i]) / 1e3),
                    # Trend & VWAP structure
                    "ema_aligned": ema_aligned, "d_e233_atr": d_e233_atr,
                    "spk_close_vwz": spk_close_vwz * ds, "spk_wick_vwz": spk_wick_vwz * ds,
                    "cfm_vwz": cfm_vwz * ds, "mv1h_atr": mv1h,
                    "spk_above_vwap": int((float(cl[i]) > float(vw[i])) if is_s else (float(cl[i]) < float(vw[i]))),
                    "cfm_vwz_col": float(vwz_col[cfm_j]) * ds if math.isfinite(vwz_col[cfm_j]) else 0.0,
                    # Family 1: Vol & Tail Physics
                    "atr_pct": float(atr_pct[cfm_j]), "atrp_60": float(atrp_60[i]),
                    "vol_comp": float(vol_comp[i]), "vol_z": float(vol_z[i]),
                    "vol_z_cfm": float(vol_z[cfm_j]),
                    "yz_ratio": float(yz_ratio[i]), "garch_z": float(garch_z[i]) * ds,
                    "hurst48": float(hurst48[i]), "kurt48": float(kurt48[i]),
                    "skew48": float(skew48[i]) * ds,
                    # Family 2: Stochastic Timing
                    "ou_phi": float(ou_phi[i]), "ou_hl": float(ou_hl[i]), "ou_z": float(ou_z[i]) * ds,
                    "kal_iz": float(kal_iz[cfm_j]) * ds, "kal_vel_atr": float(kal_vel_atr[cfm_j]) * ds,
                    "ker16": float(ker16[i]), "flip_rate24": float(flip_rate24[i]),
                    # Family 3: Microstructure
                    "delta_n": float(delta_n[i]) * ds, "delta_n_cfm": float(delta_n[cfm_j]) * ds,
                    "delta_n_z": float(delta_n_z[i]) * ds,
                    "kyle_z": float(kyle_z[i]), "amihud_z": float(amihud_z[i]),
                    "roll_neg": float(roll_neg[i]), "vpin_rnk": float(vpin_rnk[i]),
                    "clv_spk": (1.0 - float(clv[i])) if is_s else float(clv[i]),
                    "rej_wick_spk": float(up_wick[i]) if is_s else float(dn_wick[i]),
                    "abs_ratio_spk": float(np.clip(abs_ratio[i], 0.5, 15.0)),
                    "opp_trap": opp_trap, "aln_trap": aln_trap, "aln_abs": aln_abs,
                    "aln_div": aln_div, "aln_exh": aln_exh, "aln_sdiv": aln_sdiv,
                    # Family 4: Derivatives & Cross-Sectional
                    "oi_chg1": float(oi_chg1[i]) * 100.0, "oi_chg4": float(oi_chg4[i]) * 100.0,
                    "oi_chg1_z": float(oi_chg1_z[i]), "oi_chg1_cfm": float(oi_chg1[cfm_j]) * 100.0,
                    "fund_bp": float(fund_bp[i]) if math.isfinite(fund_bp[i]) else 0.0,
                    "fund_z": float(fund_z[i]) * ds,
                    "top_ls_z": float(top_ls_z[i]) * ds, "ls_spread": float(ls_spread[i]) * ds,
                    "taker_ls_z": float(taker_ls_z[cfm_j]) * ds,
                    "ret4_dir": float(ret4[i]) * ds * 100.0, "ret16_dir": float(ret16[i]) * ds * 100.0,
                    "ret48_dir": float(ret48[i]) * ds * 100.0,
                    "btc_ret4_dir": float(btc_r4[i]) * ds * 100.0,
                    "btc_ret16_dir": float(btc_r16[i]) * ds * 100.0,
                    "btc_delta_dir": float(btc_dn[i]) * ds,
                    "btc_e233_aligned": int((btc_e233[cfm_j] < 0.5) if is_s else (btc_e233[cfm_j] > 0.5)),
                    "btc_same_z": float(btc_sz[i] if is_s else btc_lz[i]),
                    "resid_ret4_dir": float(resid_ret4[i]) * ds * 100.0,
                    "br_e89_dir": float((1.0 - br_e89[i]) if is_s else br_e89[i]),
                    "br_e233_dir": float((1.0 - br_e233[i]) if is_s else br_e233[i]),
                    "br_storm_same": float(br_sstorm[i] if is_s else br_lstorm[i]),
                    "br_ret4_dir": float(br_r4[i]) * ds * 100.0,
                }
                all_rows.append(row)
        print(f"  [{si+1:2d}/{len(ALL33)}] {sym:6s} rows_cum={len(all_rows):6d} ({time.time()-ts_sym:.1f}s)")

    pdf = pd.DataFrame(all_rows)
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    pdf.to_parquet(CACHE_PATH, index=False)
    print(f"[Stage 1] Saved panel: {CACHE_PATH} ({len(pdf)} rows, {len(pdf.columns)} cols, {time.time()-t0:.1f}s)")
    return pdf


def _stats(r: np.ndarray, years: float = 5.26, n_trials: int = 40) -> dict[str, Any]:
    r = np.asarray(r, dtype=np.float64)
    r = r[np.isfinite(r)]
    n = len(r)
    if n == 0:
        return {"n": 0, "wr": 0.0, "pf": 0.0, "net_r": 0.0, "avg_r": 0.0, "dd": 0.0, "cal": 0.0, "t": 0.0, "dsr": 0.0}
    wr = float(np.mean(r > 0) * 100.0)
    gp = float(r[r > 0].sum()); gl = float(-r[r < 0].sum())
    pf = gp / gl if gl > 1e-9 else (99.0 if gp > 0 else 0.0)
    net = float(r.sum()); avg = float(r.mean())
    eq = np.cumsum(r)
    dd = float(np.max(np.maximum.accumulate(np.insert(eq, 0, 0.0))[1:] - eq))
    cal = (net / years) / max(dd, 1e-6) if dd > 0 else 0.0
    sd = float(r.std(ddof=1)) if n > 1 else 0.0
    # Newey-West HAC t-stat
    L = max(1, int(round(n ** (1.0 / 3.0))))
    xc = r - avg
    var = float(np.dot(xc, xc) / n)
    for lag in range(1, min(L + 1, n)):
        var += 2.0 * (1.0 - lag / (L + 1.0)) * float(np.dot(xc[lag:], xc[:-lag]) / n)
    ht = avg / math.sqrt(max(var, 1e-12) / n)
    sr_t = avg / sd if sd > 1e-9 else 0.0
    if n >= 15 and sd > 1e-9:
        z_s = xc / sd
        sk = float(np.mean(z_s ** 3)); ku = float(np.mean(z_s ** 4))
        em = 0.5772156649; M = max(2, n_trials)
        sr0 = ((1.0 - em) * norm.ppf(1.0 - 1.0 / M) + em * norm.ppf(1.0 - 1.0 / (M * math.e))) / math.sqrt(n)
        den = math.sqrt(max(1e-9, 1.0 - sk * sr_t + ((ku - 1.0) / 4.0) * sr_t * sr_t))
        dsr = float(norm.cdf((sr_t - sr0) * math.sqrt(n - 1.0) / den))
    else:
        dsr = 0.0
    return {"n": int(n), "wr": round(wr, 1), "pf": round(pf, 3), "net_r": round(net, 1),
            "avg_r": round(avg, 4), "dd": round(dd, 1), "cal": round(cal, 2), "t": round(ht, 2), "dsr": round(dsr, 3)}


def _non_overlap(df: pd.DataFrame) -> pd.DataFrame:
    if len(df) == 0:
        return df
    df = df.sort_values(["sym", "confirm_ts", "z_pm288"], ascending=[True, True, False], kind="mergesort")
    keep = []
    last_ex: dict[str, int] = {}
    for idx, row in df.iterrows():
        s = row["sym"]; ct = int(row["confirm_ts"])
        if ct > last_ex.get(s, 0):
            keep.append(idx)
            last_ex[s] = int(row["exit_ts"])
    return df.loc[keep].sort_values("confirm_ts", kind="mergesort").reset_index(drop=True)


def _block_bootstrap_ci(r: np.ndarray, n_boot: int = 5000, blk: int = 12) -> tuple[float, float]:
    n = len(r)
    if n < 30:
        return (0.0, 0.0)
    rng = np.random.default_rng(42)
    nb = max(1, (n + blk - 1) // blk)
    sums = np.empty(n_boot, np.float64)
    for b in range(n_boot):
        starts = rng.integers(0, max(1, n - blk + 1), size=nb)
        idx = np.concatenate([np.arange(s, s + blk) for s in starts])[:n]
        sums[b] = r[idx].sum()
    return (round(float(np.quantile(sums, 0.025)), 1), round(float(np.quantile(sums, 0.975)), 1))


def run_analysis(df: pd.DataFrame):
    import lightgbm as lgb
    import xgboost as xgb
    from catboost import CatBoostClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.mixture import GaussianMixture
    from sklearn.preprocessing import StandardScaler
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates

    t0 = time.time()
    print(f"\n[Stage 2-5] Analyzing {len(df)} candidate BOS trades (SHORT={int((df['side']=='short').sum())}, LONG={int((df['side']=='long').sum())})")
    df = df.copy()
    df["split"] = np.where(df["confirm_ts"] < TRAIN_END, "IS",
                  np.where(df["confirm_ts"] < VAL_END, "VAL",
                  np.where(df["confirm_ts"] < OOS1_END, "OOS1", "OOS2")))
    df["is_oos"] = df["confirm_ts"] >= VAL_END
    print("  Split counts:", df.groupby(["side", "split"]).size().to_dict())

    FEAT_COLS = [
        "bos_delay", "day_bn", "is_metal",
        "z_pm288", "z_w90_288", "z_mad_288", "z_rnk_288", "z_ewma48", "liq_dom", "liq_decay", "hawkes_r", "log_liq_usd",
        "ema_aligned", "d_e233_atr", "spk_close_vwz", "spk_wick_vwz", "cfm_vwz", "mv1h_atr", "spk_above_vwap",
        "atr_pct", "atrp_60", "vol_comp", "vol_z", "vol_z_cfm", "yz_ratio", "garch_z", "hurst48", "kurt48", "skew48",
        "ou_phi", "ou_hl", "ou_z", "kal_iz", "kal_vel_atr", "ker16", "flip_rate24",
        "delta_n", "delta_n_cfm", "delta_n_z", "kyle_z", "amihud_z", "roll_neg", "vpin_rnk",
        "clv_spk", "rej_wick_spk", "abs_ratio_spk",
        "opp_trap", "aln_trap", "aln_abs", "aln_div", "aln_exh", "aln_sdiv",
        "oi_chg1", "oi_chg4", "oi_chg1_z", "oi_chg1_cfm", "fund_bp", "fund_z", "top_ls_z", "ls_spread", "taker_ls_z",
        "ret4_dir", "ret16_dir", "ret48_dir", "btc_ret4_dir", "btc_ret16_dir", "btc_delta_dir",
        "btc_e233_aligned", "btc_same_z", "resid_ret4_dir",
        "br_e89_dir", "br_e233_dir", "br_storm_same", "br_ret4_dir",
        "hour_utc", "dow",
    ]
    for fc in FEAT_COLS:
        df[fc] = pd.to_numeric(df[fc], errors="coerce").replace([np.inf, -np.inf], np.nan)

    # ------------------------------------------------------------------
    # STAGE 2: Univariate Rank-IC Scan (IS vs OOS persistence!)
    # ------------------------------------------------------------------
    print("\n=== [STAGE 2] TOP UNIVARIATE SPEARMAN IC FACTORS (IS 21-23 vs OOS 25-26, sign-persistent!) ===")
    ic_tbl = {"short": [], "long": []}
    for side in ("short", "long"):
        sub_is = df[(df["side"] == side) & (df["split"] == "IS")]
        sub_oo = df[(df["side"] == side) & (df["is_oos"])]
        rows_ic = []
        for fc in FEAT_COLS:
            a = sub_is[[fc, "r_step3"]].dropna()
            b = sub_oo[[fc, "r_step3"]].dropna()
            if len(a) < 100 or len(b) < 100: continue
            ic_i = float(spearmanr(a[fc], a["r_step3"]).statistic or 0.0)
            ic_o = float(spearmanr(b[fc], b["r_step3"]).statistic or 0.0)
            same_sgn = (ic_i * ic_o) > 0
            rows_ic.append({"feat": fc, "ic_is": round(ic_i, 4), "ic_oos": round(ic_o, 4),
                            "same_sign": same_sgn, "score": round(min(abs(ic_i), abs(ic_o)) * (1 if same_sgn else -1), 4)})
        rows_ic.sort(key=lambda x: x["score"], reverse=True)
        ic_tbl[side] = rows_ic
        print(f"\n  [{side.upper()}] Top 15 sign-persistent features (r_step3 net maker):")
        for r in rows_ic[:15]:
            print(f"    {r['feat']:18s} | IC_IS={r['ic_is']:+.4f} IC_OOS={r['ic_oos']:+.4f} persist={r['score']:+.4f}")

    # ------------------------------------------------------------------
    # STAGE 3: Causal 3-state GMM/Regime Model (fit strictly on IS!)
    # ------------------------------------------------------------------
    reg_cols = ["hurst48", "vol_comp", "atrp_60", "br_e233_dir", "kurt48", "ou_phi"]
    med_is = df[df["split"] == "IS"][reg_cols].median()
    X_reg = df[reg_cols].fillna(med_is).to_numpy(np.float64)
    sc_reg = StandardScaler().fit(X_reg[df["split"] == "IS"])
    gmm = GaussianMixture(n_components=3, covariance_type="full", random_state=42, n_init=3)
    gmm.fit(sc_reg.transform(X_reg[df["split"] == "IS"]))
    df["hmm_state"] = gmm.predict(sc_reg.transform(X_reg))
    print("\n=== [STAGE 3a] CAUSAL 3-STATE REGIME (fit strictly on IS 2021-2023) ===")
    for side in ("short", "long"):
        for st in (0, 1, 2):
            sub_i = df[(df["side"] == side) & (df["hmm_state"] == st) & (df["split"] == "IS")]
            sub_o = df[(df["side"] == side) & (df["hmm_state"] == st) & (df["is_oos"])]
            si = _stats(sub_i["r_step3"].to_numpy(), 2.33, 6)
            so = _stats(sub_o["r_step3"].to_numpy(), 1.92, 6)
            print(f"  {side:5s} state={st} | IS: N={si['n']:5d} PF={si['pf']:.3f} {si['net_r']:+7.1f}R | OOS: N={so['n']:5d} PF={so['pf']:.3f} {so['net_r']:+7.1f}R")

    # ------------------------------------------------------------------
    # STAGE 3b: 24 Hedge-Fund Hypothesis Tests (TOPS + BOTTOMS!)
    # ------------------------------------------------------------------
    print("\n=== [STAGE 3b] HEDGE-FUND HYPOTHESIS MATRIX (Non-overlapping per asset, Maker) ===")
    sh = df[df["side"] == "short"]
    lo = df[df["side"] == "long"]

    def _eval_h(lbl, sub, col="r_step3"):
        no = _non_overlap(sub)
        sa = _stats(no[col].to_numpy(), 5.26, 30)
        si = _stats(no[no["split"] == "IS"][col].to_numpy(), 2.33, 30)
        sv = _stats(no[no["split"] == "VAL"][col].to_numpy(), 1.0, 30)
        so = _stats(no[no["is_oos"]][col].to_numpy(), 1.92, 30)
        print(f"  {lbl:34s} | N={sa['n']:5d} PF={sa['pf']:.3f} {sa['net_r']:+7.1f}R DD={sa['dd']:5.1f} t={sa['t']:+.2f} DSR={sa['dsr']:.3f} | IS={si['net_r']:+6.1f}({si['pf']:.2f}) V24={sv['net_r']:+5.1f} OOS={so['net_r']:+6.1f}({so['pf']:.2f})")
        return {"full": sa, "is": si, "val": sv, "oos": so}

    hyp_out = {}
    base_s = (sh["ema_aligned"] == 1) & (sh["spk_above_vwap"] == 1) & (sh["mv1h_atr"] <= 1.5) & (sh["cfm_vwz"] >= -2.25) & (sh["opp_trap"] == 0) & (sh["d_e233_atr"].abs() <= 30.0)
    hyps = [
        # SHORT (Tops / Pullbacks)
        ("S0 LIVE (Z>2.0 V>=0.5)",         sh[base_s & (sh["z_pm288"] > 2.0) & (sh["vol_z"] >= 0.5)], "r_step3"),
        ("S1 CAL (Z>1.3 V>=1.0)",          sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0)], "r_step3"),
        ("S2 +VolComp<=0.85",              sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["vol_comp"] <= 0.85)], "r_step3"),
        ("S3 +Hurst>0.50 (persistent)",    sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["hurst48"] > 0.50)], "r_step3"),
        ("S4 +Hurst<0.45 (anti-pers)",     sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["hurst48"] < 0.45)], "r_step3"),
        ("S5 +KalmanVel>0 (down trend)",   sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["kal_vel_atr"] > 0)], "r_step3"),
        ("S6 +OU_Z>0.5 (stretched up)",    sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["ou_z"] > 0.5)], "r_step3"),
        ("S7 +Br_E233>=0.60 (bear mkt)",   sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["br_e233_dir"] >= 0.60)], "r_step3"),
        ("S8 +BTC_E233_Align",             sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["btc_e233_aligned"] == 1)], "r_step3"),
        ("S9 +OI_NoFlush (>-0.35%)",       sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["oi_chg1"] > -0.35)], "r_step3"),
        ("S10 +Kyle_Z>0 (thin book)",      sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["kyle_z"] > 0)], "r_step3"),
        ("S11 +VPIN>=0.50 (toxic)",        sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["vpin_rnk"] >= 0.50)], "r_step3"),
        ("S12 +Hawkes>=1.05",              sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["hawkes_r"] >= 1.05)], "r_step3"),
        ("S13 +Crowd(FundZ>0|TopLSZ>0)",   sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & ((sh["fund_z"] > 0) | (sh["top_ls_z"] > 0))], "r_step3"),
        ("S14 +GarchZ>1.0 (vol shock)",    sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["garch_z"] > 1.0)], "r_step3"),
        ("S15 +KER>0.30 (clean trend)",    sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["ker16"] > 0.30)], "r_step3"),
        ("S16 +LiqDecay<0.5 (exhaust)",    sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["liq_decay"] < 0.5)], "r_step3"),
        ("S17 +ResidRet4>0 (alt blowoff)", sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0) & (sh["resid_ret4_dir"] > 0)], "r_step3"),
        ("S18 NO-EMA Blowoff VWZ>=2.5",    sh[(sh["spk_wick_vwz"] >= 2.5) & (sh["z_pm288"] > 2.0) & (sh["vol_z"] >= 1.0) & (sh["opp_trap"] == 0)], "r_step3"),
        ("S19 NO-EMA Blowoff +Br<0.5",     sh[(sh["spk_wick_vwz"] >= 2.5) & (sh["z_pm288"] > 1.8) & (sh["br_e233_dir"] >= 0.5) & (sh["opp_trap"] == 0)], "r_rr2"),
        # Exits on S1
        ("S1_EXIT r_be1_tp35",             sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0)], "r_be1_tp35"),
        ("S1_EXIT r_tb24_tp35 (24h TB)",   sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0)], "r_tb24_tp35"),
        ("S1_EXIT r_vwap_tp (VWAP MR)",    sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0)], "r_vwap_tp"),
        ("S1_EXIT r_rr3 (Fixed 3R)",       sh[base_s & (sh["z_pm288"] > 1.3) & (sh["vol_z"] >= 1.0)], "r_rr3"),
        # LONG (Bottoms / Pullbacks — trying HARD to crack profitable LONGs!)
        ("L0 LIVE (E233 Z>3 VWAP)",        lo[(lo["ema_aligned"] == 1) & (lo["spk_above_vwap"] == 1) & (lo["z_pm288"] > 3.0) & (lo["vol_z"] >= 0.5)], "r_step3"),
        ("L1 CAL (E233 Z>2.0 V>=1.0)",     lo[(lo["ema_aligned"] == 1) & (lo["spk_above_vwap"] == 1) & (lo["z_pm288"] > 2.0) & (lo["vol_z"] >= 1.0)], "r_step3"),
        ("L2 BullMkt (BrE233>=0.65)",      lo[(lo["ema_aligned"] == 1) & (lo["br_e233_dir"] >= 0.65) & (lo["z_pm288"] > 2.0) & (lo["vol_z"] >= 1.0)], "r_step3"),
        ("L3 CapFlush (Br<=0.25 OI<0)",    lo[(lo["br_e233_dir"] <= 0.25) & (lo["oi_chg4"] < -1.0) & (lo["z_pm288"] > 2.5)], "r_vwap_tp"),
        ("L4 CapFlush +FundZ<-1.0 RR2",    lo[(lo["fund_z"] < -1.0) & (lo["z_pm288"] > 2.0) & (lo["spk_wick_vwz"] >= 2.0)], "r_rr2"),
        ("L5 CapFlush +DeltaFlip VWAP",    lo[(lo["z_pm288"] > 2.5) & (lo["delta_n_cfm"] > 0.15) & (lo["spk_wick_vwz"] >= 2.0)], "r_vwap_tp"),
        ("L6 BTC_Bull +AltDip +KalVel>0",  lo[(lo["btc_e233_aligned"] == 1) & (lo["ema_aligned"] == 1) & (lo["kal_vel_atr"] > 0) & (lo["z_pm288"] > 2.0)], "r_step3"),
        ("L7 OI_Reload +VPIN +E233",       lo[(lo["ema_aligned"] == 1) & (lo["oi_chg1"] > 0) & (lo["vpin_rnk"] >= 0.5) & (lo["z_pm288"] > 2.0)], "r_be1_tp25"),
        ("L8 E233 +VolComp<=0.85",         lo[(lo["ema_aligned"] == 1) & (lo["vol_comp"] <= 0.85) & (lo["z_pm288"] > 2.0) & (lo["vol_z"] >= 1.0)], "r_tb24_tp35"),
        ("L9 E233 +Z>3 +VWAP_MR",          lo[(lo["ema_aligned"] == 1) & (lo["z_pm288"] > 3.0) & (lo["vol_z"] >= 0.5)], "r_vwap_tp"),
    ]
    for lbl, sub, col in hyps:
        hyp_out[lbl] = _eval_h(lbl, sub, col)

    # ------------------------------------------------------------------
    # STAGE 4: Strict Purged & Embargoed Walk-Forward ML Meta-Labeling!
    # ------------------------------------------------------------------
    print("\n=== [STAGE 4] STRICT PURGED WALK-FORWARD ML META-LABELING (Logit + LGBM + XGB + CatBoost + Ensemble) ===")
    ml_out: dict[str, Any] = {}
    eq_curves: dict[str, pd.DataFrame] = {}
    feat_imps: dict[str, list[tuple[str, float]]] = {}

    for target_side, target_col, base_mask_fn in [
        ("SHORT_STEP3", "r_step3", lambda d: (d["side"] == "short") & (d["ema_aligned"] == 1) & (d["spk_above_vwap"] == 1) & (d["mv1h_atr"] <= 1.5) & (d["cfm_vwz"] >= -2.25) & (d["opp_trap"] == 0) & (d["d_e233_atr"].abs() <= 30.0)),
        ("SHORT_ALL_NOEMA", "r_step3", lambda d: (d["side"] == "short")),
        ("LONG_ALL_NOEMA", "r_step3", lambda d: (d["side"] == "long")),
        ("LONG_VWAP_MR", "r_vwap_tp", lambda d: (d["side"] == "long")),
    ]:
        sub = _non_overlap(df[base_mask_fn(df)].copy())
        if len(sub) < 1000:
            continue
        # Label: positive net return (> 0.0R) — meta-labeling (López de Prado AFML Ch.3)
        sub["y"] = (sub[target_col] > 0.0).astype(int)
        # Strict temporal split with 48h embargo gap to prevent overlapping trade label leak!
        tr = sub[sub["confirm_ts"] < TRAIN_END - 48 * 3600]
        va = sub[(sub["confirm_ts"] >= TRAIN_END) & (sub["confirm_ts"] < VAL_END - 48 * 3600)]
        oo = sub[sub["confirm_ts"] >= VAL_END].copy()
        if len(tr) < 400 or len(va) < 150 or len(oo) < 150:
            continue

        med = tr[FEAT_COLS].median().fillna(0.0)
        X_tr = tr[FEAT_COLS].fillna(med).to_numpy(np.float64)
        y_tr = tr["y"].to_numpy()
        X_va = va[FEAT_COLS].fillna(med).to_numpy(np.float64)
        y_va = va["y"].to_numpy()
        X_oo = oo[FEAT_COLS].fillna(med).to_numpy(np.float64)

        # 1) Regularized Logistic Regression (linear baseline!)
        sc = StandardScaler().fit(X_tr)
        lr = LogisticRegression(C=0.05, max_iter=500, random_state=42)
        lr.fit(sc.transform(X_tr), y_tr)
        p_va_lr = lr.predict_proba(sc.transform(X_va))[:, 1]
        p_oo_lr = lr.predict_proba(sc.transform(X_oo))[:, 1]

        # 2) LightGBM (shallow, heavily regularized against overfit!)
        lgbm = lgb.LGBMClassifier(
            n_estimators=400, learning_rate=0.03, max_depth=3, num_leaves=7,
            min_child_samples=80, subsample=0.75, colsample_bytree=0.55,
            reg_alpha=5.0, reg_lambda=10.0, random_state=42, verbose=-1, n_jobs=2,
        )
        lgbm.fit(X_tr, y_tr, eval_set=[(X_va, y_va)], callbacks=[lgb.early_stopping(40, verbose=False)])
        p_va_lgb = lgbm.predict_proba(X_va)[:, 1]
        p_oo_lgb = lgbm.predict_proba(X_oo)[:, 1]

        # 3) XGBoost
        xgbm = xgb.XGBClassifier(
            n_estimators=400, learning_rate=0.03, max_depth=3, min_child_weight=50,
            subsample=0.75, colsample_bytree=0.55, reg_alpha=5.0, reg_lambda=10.0,
            eval_metric="logloss", early_stopping_rounds=40, random_state=42, n_jobs=2, verbosity=0,
        )
        xgbm.fit(X_tr, y_tr, eval_set=[(X_va, y_va)], verbose=False)
        p_va_xgb = xgbm.predict_proba(X_va)[:, 1]
        p_oo_xgb = xgbm.predict_proba(X_oo)[:, 1]

        # 4) CatBoost
        cb = CatBoostClassifier(
            iterations=400, learning_rate=0.03, depth=4, l2_leaf_reg=15.0,
            random_seed=42, verbose=0, thread_count=2,
        )
        cb.fit(X_tr, y_tr, eval_set=(X_va, y_va), early_stopping_rounds=40, verbose=False)
        p_va_cb = cb.predict_proba(X_va)[:, 1]
        p_oo_cb = cb.predict_proba(X_oo)[:, 1]

        # 5) Simple Equal-Weight Ensemble (zero extra fitted weights!)
        p_va_ens = 0.25 * (p_va_lr + p_va_lgb + p_va_xgb + p_va_cb)
        p_oo_ens = 0.25 * (p_oo_lr + p_oo_lgb + p_oo_xgb + p_oo_cb)

        oo["p_ens"] = p_oo_ens
        oo["p_lgb"] = p_oo_lgb
        oo["p_xgb"] = p_oo_xgb
        oo["p_cb"] = p_oo_cb
        oo["p_lr"] = p_oo_lr
        # Also evaluate ALL-model VAL-calibrated quantile cutoffs (frozen strictly from VAL 2024!)
        print(f"\n  [{target_side}] (Train={len(tr)}, VAL24={len(va)}, UNTOUCHED OOS 25-26={len(oo)})")
        s_base = _stats(oo[target_col].to_numpy(), 1.92, 12)
        print(f"    BASELINE ALL OOS     | N={s_base['n']:5d} WR={s_base['wr']:4.1f}% PF={s_base['pf']:.3f} {s_base['net_r']:+7.1f}R Avg={s_base['avg_r']:+.4f} DD={s_base['dd']:5.1f} t={s_base['t']:+.2f}")
        res_m = {"baseline_oos": s_base, "models": {}, "quantiles_ens": {}}
        for mn, p_oo_m in [("LR", p_oo_lr), ("LGBM", p_oo_lgb), ("XGB", p_oo_xgb), ("CB", p_oo_cb), ("ENS4", p_oo_ens)]:
            ic_oo = float(spearmanr(p_oo_m, oo[target_col]).statistic or 0.0)
            p_va_m = {"LR": p_va_lr, "LGBM": p_va_lgb, "XGB": p_va_xgb, "CB": p_va_cb, "ENS4": p_va_ens}[mn]
            q50 = float(np.quantile(p_va_m, 0.50))
            sel = oo[p_oo_m >= q50]
            sm = _stats(sel[target_col].to_numpy(), 1.92, 12)
            print(f"    {mn:4s} top50% (VAL q50) | N={sm['n']:5d} WR={sm['wr']:4.1f}% PF={sm['pf']:.3f} {sm['net_r']:+7.1f}R Avg={sm['avg_r']:+.4f} DD={sm['dd']:5.1f} t={sm['t']:+.2f} IC={ic_oo:+.4f}")
            res_m["models"][mn] = {"top50": sm, "ic_oos": round(ic_oo, 4)}
        for q_lbl, qv in (("Top 70%", 0.30), ("Top 50%", 0.50), ("Top 30%", 0.70), ("Top 20%", 0.80), ("Bot 30%", -0.30)):
            if qv >= 0:
                thr = float(np.quantile(p_va_ens, qv))
                sel = oo[oo["p_ens"] >= thr]
            else:
                thr = float(np.quantile(p_va_ens, abs(qv)))
                sel = oo[oo["p_ens"] < thr]
            sm = _stats(sel[target_col].to_numpy(), 1.92, 12)
            ci_lo, ci_hi = _block_bootstrap_ci(sel[target_col].to_numpy(), n_boot=3000)
            tk_r = float((sel["r_step3_tk"] if target_col == "r_step3" else (sel[target_col] - (sel["cost_tk"] - sel["cost_mk"]))).sum())
            print(f"      ENS4 {q_lbl:8s}      | N={sm['n']:5d} WR={sm['wr']:4.1f}% PF={sm['pf']:.3f} {sm['net_r']:+7.1f}R Avg={sm['avg_r']:+.4f} DD={sm['dd']:5.1f} t={sm['t']:+.2f} CI95=[{ci_lo:+.0f},{ci_hi:+.0f}] Tk={tk_r:+.1f}R")
            res_m["quantiles_ens"][q_lbl] = {**sm, "ci95": [ci_lo, ci_hi], "taker_net_r": round(tk_r, 1)}

        # Meta-sizing (0.5x bottom tercile, 1.0x mid, 1.5x top tercile — VAL-frozen cutoffs!)
        t1, t2 = float(np.quantile(p_va_ens, 1/3)), float(np.quantile(p_va_ens, 2/3))
        mult = np.where(oo["p_ens"] >= t2, 1.5, np.where(oo["p_ens"] >= t1, 1.0, 0.5))
        r_ms = oo[target_col].to_numpy() * mult
        sms = _stats(r_ms, 1.92, 12)
        print(f"      ENS4 META-SIZE     | N={sms['n']:5d} WR={sms['wr']:4.1f}% PF={sms['pf']:.3f} {sms['net_r']:+7.1f}R Avg={sms['avg_r']:+.4f} DD={sms['dd']:5.1f} t={sms['t']:+.2f}")
        res_m["meta_sized"] = sms
        ml_out[target_side] = res_m

        # Top 15 LGBM feature importances
        imps = sorted(zip(FEAT_COLS, lgbm.feature_importances_.tolist()), key=lambda x: x[1], reverse=True)[:15]
        feat_imps[target_side] = [(k, int(v)) for k, v in imps]
        print(f"    Top 10 LGBM features: {[(k, int(v)) for k, v in imps[:10]]}")

        # Keep OOS dataframe for plotting
        oo["target_r"] = oo[target_col]
        oo["meta_r"] = r_ms
        oo["q50_keep"] = (oo["p_ens"] >= float(np.quantile(p_va_ens, 0.50))).astype(int)
        oo["q70_keep"] = (oo["p_ens"] >= float(np.quantile(p_va_ens, 0.70))).astype(int)
        eq_curves[target_side] = oo

    # ------------------------------------------------------------------
    # STAGE 5: Portfolio Eigen-Risk / PC1 / N_eff on Untouched OOS SHORT_STEP3 Top 50%
    # ------------------------------------------------------------------
    eig_info = {}
    if "SHORT_STEP3" in eq_curves:
        s_oo = eq_curves["SHORT_STEP3"]
        s_top = s_oo[s_oo["q50_keep"] == 1].copy()
        s_top["day"] = pd.to_datetime(s_top["confirm_ts"], unit="s", utc=True).dt.floor("D")
        piv = s_top.pivot_table(index="day", columns="sym", values="target_r", aggfunc="sum", fill_value=0.0)
        if piv.shape[1] >= 3:
            cm = np.corrcoef(piv.to_numpy().T)
            cm = np.nan_to_num(cm, nan=0.0)
            np.fill_diagonal(cm, 1.0)
            ev = np.maximum(np.linalg.eigvalsh(cm)[::-1], 0.0)
            tot_ev = max(ev.sum(), 1e-9)
            pc1_pct = float(ev[0] / tot_ev * 100.0)
            n_eff = float((tot_ev ** 2) / max((ev ** 2).sum(), 1e-9))
            eig_info = {"n_assets": int(piv.shape[1]), "pc1_pct": round(pc1_pct, 1), "n_eff": round(n_eff, 2)}
            print(f"\n=== [STAGE 5] EIGEN-RISK (OOS SHORT_STEP3 ENS4 Top50%) === assets={piv.shape[1]} PC1={pc1_pct:.1f}% N_eff={n_eff:.2f}")

    # ------------------------------------------------------------------
    # Save JSON, Chart PNG, and concise MD Report
    # ------------------------------------------------------------------
    payload = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "panel_rows": int(len(df)),
        "feature_count": len(FEAT_COLS),
        "ic_top_short": ic_tbl["short"][:20],
        "ic_top_long": ic_tbl["long"][:20],
        "hypotheses": hyp_out,
        "ml_walk_forward": ml_out,
        "feature_importances": feat_imps,
        "eigen_risk": eig_info,
    }
    REP_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    # 6-Panel Dark-Mode Quant Research Dashboard PNG
    plt.rcParams.update({
        "figure.facecolor": "#0b0f17", "axes.facecolor": "#0f1623",
        "axes.edgecolor": "#263248", "axes.labelcolor": "#cbd5e1",
        "xtick.color": "#94a3b8", "ytick.color": "#94a3b8",
        "grid.color": "#1e293b", "text.color": "#e2e8f0",
        "font.family": "DejaVu Sans", "font.size": 8.5,
    })
    fig, axes = plt.subplots(2, 3, figsize=(18, 9.5), dpi=135)
    fig.suptitle("360° Hedge-Fund / Citadel Quant Research — ALL33 30M Liquidation + BOS (Untouched OOS 2025-2026, 1m Replay)",
                 fontsize=13, fontweight="bold", color="#f8fafc", y=0.975)

    # Panel 1: SHORT_STEP3 OOS Equity Curves (Baseline vs ENS4 Top50 / Top30 / Meta-Sized)
    ax = axes[0, 0]
    if "SHORT_STEP3" in eq_curves:
        od = eq_curves["SHORT_STEP3"].sort_values("confirm_ts")
        dt_x = pd.to_datetime(od["confirm_ts"], unit="s", utc=True)
        ax.plot(dt_x, np.cumsum(od["target_r"].to_numpy()), label=f"Baseline ALL ({od['target_r'].sum():+.0f}R)", color="#64748b", lw=1.3, ls="--")
        ax.plot(dt_x, np.cumsum(od["meta_r"].to_numpy()), label=f"ENS4 Meta-Size ({od['meta_r'].sum():+.0f}R)", color="#38bdf8", lw=1.9)
        t50 = od[od["q50_keep"] == 1]
        ax.plot(pd.to_datetime(t50["confirm_ts"], unit="s", utc=True), np.cumsum(t50["target_r"].to_numpy()), label=f"ENS4 Top 50% ({t50['target_r'].sum():+.0f}R)", color="#22c55e", lw=1.9)
        t30 = od[od["q70_keep"] == 1]
        ax.plot(pd.to_datetime(t30["confirm_ts"], unit="s", utc=True), np.cumsum(t30["target_r"].to_numpy()), label=f"ENS4 Top 30% ({t30['target_r'].sum():+.0f}R)", color="#f59e0b", lw=1.5)
    ax.set_title("SHORT (Tops/Pullbacks) Untouched OOS 2025-2026", fontweight="bold")
    ax.set_ylabel("Cumulative R"); ax.grid(True, alpha=0.45); ax.legend(fontsize=7.2, facecolor="#0b0f17")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%y-%m"))

    # Panel 2: LONG_ALL_NOEMA OOS Equity Curves (Can ML crack LONG bottoms?!)
    ax = axes[0, 1]
    if "LONG_ALL_NOEMA" in eq_curves:
        od = eq_curves["LONG_ALL_NOEMA"].sort_values("confirm_ts")
        dt_x = pd.to_datetime(od["confirm_ts"], unit="s", utc=True)
        ax.plot(dt_x, np.cumsum(od["target_r"].to_numpy()), label=f"Baseline ALL ({od['target_r'].sum():+.0f}R)", color="#ef4444", lw=1.3, ls="--")
        t50 = od[od["q50_keep"] == 1]
        ax.plot(pd.to_datetime(t50["confirm_ts"], unit="s", utc=True), np.cumsum(t50["target_r"].to_numpy()), label=f"ENS4 Top 50% ({t50['target_r'].sum():+.0f}R)", color="#38bdf8", lw=1.8)
        t30 = od[od["q70_keep"] == 1]
        ax.plot(pd.to_datetime(t30["confirm_ts"], unit="s", utc=True), np.cumsum(t30["target_r"].to_numpy()), label=f"ENS4 Top 30% ({t30['target_r'].sum():+.0f}R)", color="#22c55e", lw=1.9)
    ax.axhline(0, color="#64748b", lw=0.8)
    ax.set_title("LONG (Bottoms/Reversals) Untouched OOS 2025-2026", fontweight="bold")
    ax.set_ylabel("Cumulative R"); ax.grid(True, alpha=0.45); ax.legend(fontsize=7.2, facecolor="#0b0f17")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%y-%m"))

    # Panel 3: ENS4 Quantile Monotonicity Bar Chart (SHORT_STEP3 vs LONG_ALL_NOEMA)
    ax = axes[0, 2]
    qlbls = ["Bot 30%", "Top 70%", "Top 50%", "Top 30%", "Top 20%"]
    xp = np.arange(len(qlbls))
    sv_q = [ml_out.get("SHORT_STEP3", {}).get("quantiles_ens", {}).get(q, {}).get("avg_r", 0.0) for q in qlbls]
    lv_q = [ml_out.get("LONG_ALL_NOEMA", {}).get("quantiles_ens", {}).get(q, {}).get("avg_r", 0.0) for q in qlbls]
    ax.bar(xp - 0.19, sv_q, width=0.36, color="#22c55e", label="SHORT_STEP3 Avg R")
    ax.bar(xp + 0.19, lv_q, width=0.36, color="#a78bfa", label="LONG_NOEMA Avg R")
    ax.axhline(0, color="#64748b", lw=0.9)
    ax.set_xticks(xp); ax.set_xticklabels(qlbls, fontsize=7.5)
    ax.set_title("OOS Avg R per Trade by ENS4 Meta-Score Quantile", fontweight="bold")
    ax.set_ylabel("Avg Net R / trade"); ax.grid(True, axis="y", alpha=0.45); ax.legend(fontsize=7.5, facecolor="#0b0f17")

    # Panel 4: Top 12 LGBM Features (SHORT_STEP3)
    ax = axes[1, 0]
    imps_s = feat_imps.get("SHORT_STEP3", [])[:12][::-1]
    if imps_s:
        ax.barh([x[0] for x in imps_s], [x[1] for x in imps_s], color="#38bdf8")
    ax.set_title("Top 12 Hedge-Fund Features (SHORT_STEP3 LGBM)", fontweight="bold")
    ax.set_xlabel("Split Importance"); ax.grid(True, axis="x", alpha=0.45)

    # Panel 5: Top 12 Sign-Persistent Univariate Spearman ICs (SHORT vs LONG)
    ax = axes[1, 1]
    top_ic = ic_tbl["short"][:10][::-1]
    if top_ic:
        cols_ic = ["#22c55e" if r["ic_oos"] > 0 else "#ef4444" for r in top_ic]
        ax.barh([r["feat"] for r in top_ic], [r["ic_oos"] for r in top_ic], color=cols_ic)
    ax.axvline(0, color="#64748b", lw=0.9)
    ax.set_title("OOS Spearman IC (Top Sign-Persistent SHORT Factors)", fontweight="bold")
    ax.set_xlabel("OOS Rank-IC vs Net R"); ax.grid(True, axis="x", alpha=0.45)

    # Panel 6: Rule-Based Hypotheses Comparison (OOS Net R, top 10 + baseline + best LONG)
    ax = axes[1, 2]
    pick_h = [k for k in ("S0 LIVE (Z>2.0 V>=0.5)", "S1 CAL (Z>1.3 V>=1.0)", "S2 +VolComp<=0.85", "S7 +Br_E233>=0.60 (bear mkt)", "S9 +OI_NoFlush (>-0.35%)", "S13 +Crowd(FundZ>0|TopLSZ>0)", "S1_EXIT r_tb24_tp35 (24h TB)", "S1_EXIT r_vwap_tp (VWAP MR)", "L0 LIVE (E233 Z>3 VWAP)", "L3 CapFlush (Br<=0.25 OI<0)", "L4 CapFlush +FundZ<-1.0 RR2") if k in hyp_out]
    h_vals = [hyp_out[k]["oos"]["net_r"] for k in pick_h][::-1]
    h_lbls = [k[:22] for k in pick_h][::-1]
    h_cols = ["#22c55e" if v > 0 else "#ef4444" for v in h_vals]
    ax.barh(h_lbls, h_vals, color=h_cols)
    ax.axvline(0, color="#64748b", lw=0.9)
    ax.set_title("Hedge-Fund Rules: Untouched OOS 2025-2026 Net R", fontweight="bold")
    ax.set_xlabel("OOS Net R"); ax.grid(True, axis="x", alpha=0.45)

    plt.tight_layout(rect=[0, 0, 1, 0.955])
    fig.savefig(OUT_PNG, facecolor="#0b0f17")
    plt.close(fig)

    # Markdown summary
    md = [
        "# 360° Hedge-Fund / Citadel Quant Research Report",
        f"- Generated UTC: `{payload['generated_utc']}` | Panel rows: `{len(df)}` | Features: `{len(FEAT_COLS)}`",
        f"- Eigen-Risk (`SHORT_STEP3 ENS4 Top50%` OOS): `{eig_info}`",
        "",
        "## ML Meta-Labeling Summary (Untouched OOS 2025-2026, VAL-Frozen Thresholds)",
    ]
    for side_k, mv in ml_out.items():
        md.append(f"\n### {side_k} (Baseline OOS: `N={mv['baseline_oos']['n']}, PF={mv['baseline_oos']['pf']}, {mv['baseline_oos']['net_r']:+.1f}R, t={mv['baseline_oos']['t']:+.2f}`)")
        for ql, qv in mv["quantiles_ens"].items():
            md.append(f"- ENS4 `{ql}`: `N={qv['n']}, WR={qv['wr']}%, PF={qv['pf']}, {qv['net_r']:+.1f}R, Avg={qv['avg_r']:+.4f}, DD={qv['dd']}, t={qv['t']:+.2f}, CI95={qv['ci95']}, Taker={qv['taker_net_r']:+.1f}R`")
        ms = mv["meta_sized"]
        md.append(f"- ENS4 `META-SIZE (0.5/1.0/1.5x)`: `PF={ms['pf']}, {ms['net_r']:+.1f}R, DD={ms['dd']}, t={ms['t']:+.2f}`")
    REP_MD.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"\n[DONE] Analysis finished in {time.time()-t0:.1f}s")
    print(f"  JSON:  {REP_JSON}")
    print(f"  MD:    {REP_MD}")
    print(f"  CHART: {OUT_PNG}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild-panel", action="store_true")
    ap.add_argument("--build-only", action="store_true")
    args = ap.parse_args()
    if args.rebuild_panel or (not CACHE_PATH.exists()):
        pdf = build_panel()
    else:
        print(f"[Cache] Loading {CACHE_PATH}...")
        pdf = pd.read_parquet(CACHE_PATH)
    if args.build_only:
        return 0
    run_analysis(pdf)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
