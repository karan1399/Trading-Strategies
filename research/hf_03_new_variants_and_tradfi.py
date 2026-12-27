#!/usr/bin/env python3
"""Overnight HF Phase 3: Out-of-the-Box Alpha Variants (V7-V12) & TradFi Sleeve."""
from __future__ import annotations

import json
import math
import pickle
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.hf_02_micro_opt_l1_l6 import (
    _mkt_imb_at,
    add_tier_costs,
    collect_l6_micro,
    eval_c8,
    sim_exit_micro,
)
from research.test_l5_all404_mtf import _prep_tl

CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
OUT_JSON = REPO / "research" / "hf_03_new_variants_report.json"
OUT_TRADES = REPO / "research" / "_hf_03_trades_pool.pkl"


def v7_first_yellow_after_blue(
    cache: dict[str, Any], c4_all: dict[str, Any], syms: list[str], bar_sec: int,
    mkt_ts: np.ndarray, mkt_imb: np.ndarray, *,
    ma_key: str, z_min: float, look_opp: int, sl_mult: float, exit_kw: dict[str, Any],
    req_e4_slp: bool = True, oi_neg: bool = False,
) -> pd.DataFrame:
    """Req 23: In uptrend (>MA), first yellow (short-liq) spike within look_opp bars AFTER a blue (long-liq) flush, close>high. Mirror downtrend."""
    rows = []
    for sym in syms:
        c = cache.get(sym)
        if not c or len(c["ts"]) < 60: continue
        ts, op, hi, lo, cl = c["ts"], c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float)
        fbp = c["fbp"].astype(float); atr = c["atr"]; sz = c["sz"]; lz = c["lz"]; mg = c["ma"][ma_key]
        e4 = c4_all.get(sym); e4_cl = (e4["ts"] + 14400) if e4 is not None else None; e4_slp = e4["e233_slp"] if e4 is not None else None
        imb_a = _mkt_imb_at(ts + bar_sec, mkt_ts, mkt_imb)
        last_blue = -999; last_yel = -999
        used_long_pair = -999; used_short_pair = -999
        for i in range(40, len(ts) - 5):
            is_blue = bool(np.isfinite(lz[i]) and lz[i] > z_min and c["llq"][i] > c["slq"][i])
            is_yel = bool(np.isfinite(sz[i]) and sz[i] > z_min and c["slq"][i] > c["llq"][i])
            sd_ = None
            if is_yel and 1 <= (i - last_blue) <= look_opp and last_blue != used_long_pair and np.isfinite(mg[i]) and mg[i] > 0:
                if i + 1 < len(ts) - 3 and cl[i + 1] > hi[i]:
                    sd_ = "long"; ei = i + 2; used_long_pair = last_blue
            elif is_blue and 1 <= (i - last_yel) <= look_opp and last_yel != used_short_pair and np.isfinite(mg[i]) and mg[i] < 0:
                if i + 1 < len(ts) - 3 and cl[i + 1] < lo[i]:
                    sd_ = "short"; ei = i + 2; used_short_pair = last_yel
            if is_blue: last_blue = i
            if is_yel: last_yel = i
            if sd_ is None: continue
            sgn = 1.0 if sd_ == "long" else -1.0
            if oi_neg and not (np.isfinite(c["oi1d"][ei - 1]) and c["oi1d"][ei - 1] < 0.0): continue
            if req_e4_slp and e4_cl is not None:
                k4 = int(np.searchsorted(e4_cl, int(ts[ei - 1]) + bar_sec, side="right")) - 1
                if not (k4 >= 0 and np.isfinite(e4_slp[k4]) and sgn * float(e4_slp[k4]) > 0.0): continue
            ep = float(op[ei]); at = float(atr[ei - 1])
            if not math.isfinite(at) or at <= 0 or ep <= 0: continue
            slp = ep - sgn * sl_mult * at
            r10, xt, mfe, hb = sim_exit_micro(op, hi, lo, cl, ts, fbp, ei, sd_, slp, at, bar_sec=bar_sec, **exit_kw)
            if math.isfinite(r10):
                rows.append({
                    "sym": sym, "side": sd_, "ts_entry": int(ts[ei]), "xt": xt, "r10": r10,
                    "qvol24": float(c["qvol24"][ei - 1]) if np.isfinite(c["qvol24"][ei - 1]) else 0.0,
                    "entry_px": ep, "sl_px": slp, "atr": at, "mfe": mfe, "hb": hb,
                    "mkt_imb": float(imb_a[ei - 1]),
                })
    return add_tier_costs(pd.DataFrame(rows))


def v8_vol_squeeze_liq_breakout(
    cache: dict[str, Any], c4_all: dict[str, Any], syms: list[str], bar_sec: int,
    mkt_ts: np.ndarray, mkt_imb: np.ndarray, *,
    bbw_max: float, ma_key: str, z_min: float, vol_mult: float, sl_mult: float,
    oi_neg: bool, exit_kw: dict[str, Any],
) -> pd.DataFrame:
    """Out-of-box: BB-width compression (<=p25) + directional 20-bar Donchian breakout + Liq Z + vol surge + 4H EMA233 slope."""
    rows = []
    for sym in syms:
        c = cache.get(sym)
        if not c or len(c["ts"]) < 60: continue
        ts, op, hi, lo, cl, qv = c["ts"], c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float), c["qv"].astype(float)
        fbp = c["fbp"].astype(float); atr = c["atr"]; sz = c["sz"]; lz = c["lz"]; mg = c["ma"][ma_key]
        bbw = c["bbw_pct"]; medv = c["medv20"]; oi1d = c["oi1d"]
        d_hi = pd.Series(hi).rolling(20, min_periods=15).max().shift(1).to_numpy()
        d_lo = pd.Series(lo).rolling(20, min_periods=15).min().shift(1).to_numpy()
        e4 = c4_all.get(sym); e4_cl = (e4["ts"] + 14400) if e4 is not None else None; e4_slp = e4["e233_slp"] if e4 is not None else None
        imb_a = _mkt_imb_at(ts + bar_sec, mkt_ts, mkt_imb)
        cool = -1
        for i in range(40, len(ts) - 4):
            if i < cool: continue
            if not (np.isfinite(bbw[i - 1]) and bbw[i - 1] <= bbw_max and np.isfinite(mg[i]) and np.isfinite(medv[i]) and medv[i] > 0): continue
            if qv[i] < vol_mult * medv[i]: continue
            sd_ = None
            if cl[i] > d_hi[i] and mg[i] > 0 and np.isfinite(sz[i]) and sz[i] > z_min:
                sd_ = "long"
            elif cl[i] < d_lo[i] and mg[i] < 0 and np.isfinite(lz[i]) and lz[i] > z_min:
                sd_ = "short"
            if sd_ is None: continue
            sgn = 1.0 if sd_ == "long" else -1.0
            if oi_neg and not (np.isfinite(oi1d[i]) and oi1d[i] < 0.0): continue
            if e4_cl is not None:
                k4 = int(np.searchsorted(e4_cl, int(ts[i]) + bar_sec, side="right")) - 1
                if not (k4 >= 0 and np.isfinite(e4_slp[k4]) and sgn * float(e4_slp[k4]) > 0.0): continue
            ep = float(op[i + 1]); at = float(atr[i])
            if not math.isfinite(at) or at <= 0 or ep <= 0: continue
            slp = ep - sgn * sl_mult * at
            r10, xt, mfe, hb = sim_exit_micro(op, hi, lo, cl, ts, fbp, i + 1, sd_, slp, at, bar_sec=bar_sec, **exit_kw)
            if math.isfinite(r10):
                cool = i + 6
                rows.append({
                    "sym": sym, "side": sd_, "ts_entry": int(ts[i]) + bar_sec, "xt": xt, "r10": r10,
                    "qvol24": float(c["qvol24"][i]) if np.isfinite(c["qvol24"][i]) else 0.0,
                    "entry_px": ep, "sl_px": slp, "atr": at, "mfe": mfe, "hb": hb,
                    "mkt_imb": float(imb_a[i]),
                })
    return add_tier_costs(pd.DataFrame(rows))


def v10_crowding_cascade(
    cache: dict[str, Any], c4_all: dict[str, Any], syms: list[str], bar_sec: int,
    mkt_ts: np.ndarray, mkt_imb: np.ndarray, *,
    mode: str, z_min: float, exit_kw: dict[str, Any],
) -> pd.DataFrame:
    """Out-of-box: Retail crowding (global_ls extreme) + perp premium discount/richness + OI contraction + Liq Z cascade."""
    rows = []
    for sym in syms:
        c = cache.get(sym)
        if not c or len(c["ts"]) < 60: continue
        ts, op, hi, lo, cl = c["ts"], c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float)
        fbp = c["fbp"].astype(float); atr = c["atr"]; sz = c["sz"]; lz = c["lz"]
        gls = c["global_ls"]; ls_r = c["ls_ratio"]; prem24 = c["prem24"]; oi1d = c["oi1d"]; mg = c["ma"]["EMA233"]
        e4 = c4_all.get(sym); e4_cl = (e4["ts"] + 14400) if e4 is not None else None; e4_slp = e4["e233_slp"] if e4 is not None else None
        imb_a = _mkt_imb_at(ts + bar_sec, mkt_ts, mkt_imb)
        cool = -1
        for i in range(40, len(ts) - 4):
            if i < cool: continue
            if not (np.isfinite(gls[i]) and np.isfinite(prem24[i]) and np.isfinite(oi1d[i]) and np.isfinite(mg[i])): continue
            sd_ = None
            if mode == "crowd_short":
                # Retail heavily long (global_ls >= 1.8) + smart-money diverging (ls_ratio < 1.0) + OI unwinding + blue liq breakdown
                if gls[i] >= 1.8 and (np.isfinite(ls_r[i]) and ls_r[i] < 1.0) and oi1d[i] < 0 and mg[i] < 0 and np.isfinite(lz[i]) and lz[i] > z_min:
                    sd_ = "short"
            elif mode == "prem_long":
                # Perp trading at positive premium (>=0bp) + short-liq squeeze + trend up + OI flush reset
                if prem24[i] >= 0.0 and oi1d[i] < 0 and mg[i] > 0 and np.isfinite(sz[i]) and sz[i] > z_min:
                    sd_ = "long"
            elif mode == "crowd_both_cascade":
                if gls[i] >= 1.8 and oi1d[i] < -1.0 and mg[i] < 0 and np.isfinite(lz[i]) and lz[i] > z_min and prem24[i] <= -1.0:
                    sd_ = "short"
                elif gls[i] <= 0.9 and oi1d[i] < -1.0 and mg[i] > 0 and np.isfinite(sz[i]) and sz[i] > z_min and prem24[i] >= 0.0:
                    sd_ = "long"
            if sd_ is None: continue
            sgn = 1.0 if sd_ == "long" else -1.0
            if e4_cl is not None:
                k4 = int(np.searchsorted(e4_cl, int(ts[i]) + bar_sec, side="right")) - 1
                if not (k4 >= 0 and np.isfinite(e4_slp[k4]) and sgn * float(e4_slp[k4]) > 0.0): continue
            ep = float(op[i + 1]); at = float(atr[i])
            if not math.isfinite(at) or at <= 0 or ep <= 0: continue
            slp = ep - sgn * 3.0 * at
            r10, xt, mfe, hb = sim_exit_micro(op, hi, lo, cl, ts, fbp, i + 1, sd_, slp, at, bar_sec=bar_sec, **exit_kw)
            if math.isfinite(r10):
                cool = i + 8
                rows.append({
                    "sym": sym, "side": sd_, "ts_entry": int(ts[i]) + bar_sec, "xt": xt, "r10": r10,
                    "qvol24": float(c["qvol24"][i]) if np.isfinite(c["qvol24"][i]) else 0.0,
                    "entry_px": ep, "sl_px": slp, "atr": at, "mfe": mfe, "hb": hb,
                    "mkt_imb": float(imb_a[i]),
                })
    return add_tier_costs(pd.DataFrame(rows))


def v11_symmetry_exhaustion(
    cache: dict[str, Any], syms: list[str], bar_sec: int, *,
    piv_k: int = 3, tol_pct: float = 0.15, z_min: float = 1.25, exit_kw: dict[str, Any],
) -> pd.DataFrame:
    """Req 51 (Neon symmetry): AB=CD equal-leg extension within +-15% + Liq sweep wick rejection (causal pivot confirmation)."""
    rows = []
    for sym in syms:
        c = cache.get(sym)
        if not c or len(c["ts"]) < 80: continue
        ts, op, hi, lo, cl = c["ts"], c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float)
        fbp = c["fbp"].astype(float); atr = c["atr"]; sz = c["sz"]; lz = c["lz"]; upw = c["upw"]; dnw = c["dnw"]
        piv_hi: list[tuple[int, float]] = []
        piv_lo: list[tuple[int, float]] = []
        cool = -1
        for i in range(2 * piv_k + 10, len(ts) - 5):
            # Confirm causal pivot at j = i - piv_k (zero lookahead!)
            j = i - piv_k
            if hi[j] == np.max(hi[j - piv_k:i + 1]):
                piv_hi.append((j, float(hi[j])))
            if lo[j] == np.min(lo[j - piv_k:i + 1]):
                piv_lo.append((j, float(lo[j])))
            if i < cool or len(piv_hi) < 2 or len(piv_lo) < 2: continue
            sd_ = None
            # Bearish AB=CD: low0 -> high0 = leg1; low1 -> cur_hi ~ leg1 within tol_pct + short-liq wick rejection
            if np.isfinite(sz[i]) and sz[i] > z_min and upw[i] >= 0.40:
                l0i, l0p = piv_lo[-2]; h0i, h0p = piv_hi[-1]; l1i, l1p = piv_lo[-1]
                if l0i < h0i < l1i < i and h0p > l0p:
                    leg1 = (h0p - l0p) / l0p
                    leg2 = (hi[i] - l1p) / max(1e-12, l1p)
                    if leg1 >= 0.04 and abs(leg2 - leg1) / leg1 <= tol_pct and cl[i] < op[i]:
                        sd_ = "short"
            # Bullish AB=CD: high0 -> low0 = leg1; high1 -> cur_lo ~ leg1 + long-liq hammer rejection
            elif np.isfinite(lz[i]) and lz[i] > z_min and dnw[i] >= 0.40:
                h0i, h0p = piv_hi[-2]; l0i, l0p = piv_lo[-1]; h1i, h1p = piv_hi[-1]
                if h0i < l0i < h1i < i and h0p > l0p:
                    leg1 = (h0p - l0p) / h0p
                    leg2 = (h1p - lo[i]) / max(1e-12, h1p)
                    if leg1 >= 0.04 and abs(leg2 - leg1) / leg1 <= tol_pct and cl[i] > op[i]:
                        sd_ = "long"
            if sd_ is None: continue
            sgn = 1.0 if sd_ == "long" else -1.0
            ep = float(op[i + 1]); at = float(atr[i])
            if not math.isfinite(at) or at <= 0 or ep <= 0: continue
            slp = (hi[i] + 0.5 * at) if sgn < 0 else (lo[i] - 0.5 * at)
            if abs(ep - slp) < 0.8 * at: slp = ep - sgn * 1.2 * at
            r10, xt, mfe, hb = sim_exit_micro(op, hi, lo, cl, ts, fbp, i + 1, sd_, slp, at, bar_sec=bar_sec, **exit_kw)
            if math.isfinite(r10):
                cool = i + 6
                rows.append({
                    "sym": sym, "side": sd_, "ts_entry": int(ts[i]) + bar_sec, "xt": xt, "r10": r10,
                    "qvol24": float(c["qvol24"][i]) if np.isfinite(c["qvol24"][i]) else 0.0,
                    "entry_px": ep, "sl_px": slp, "atr": at, "mfe": mfe, "hb": hb,
                })
    return add_tier_costs(pd.DataFrame(rows))


def v12_tradfi_sleeve(
    c4_all: dict[str, Any], syms: list[str], *,
    mode: str, ma_key: str, sl_mult: float, exit_kw: dict[str, Any],
) -> pd.DataFrame:
    """Uncorrelated TradFi Sleeve (COMMODITY + FOREX + major INDEX_EQUITY) with realistic 12bp cost + 0.08R stop slip."""
    rows = []
    for sym in syms:
        c = c4_all.get(sym)
        if not c or len(c["ts"]) < 80: continue
        ts, op, hi, lo, cl, qv = c["ts"], c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float), c["qv"].astype(float)
        fbp = np.zeros(len(ts), dtype=float)
        atr = c["atr"]; mg = c["ma"][ma_key]; slp_e = c["e233_slp"]; bbw = c["bbw_pct"]; medv = c["medv20"]; rsi = c["rsi"]
        d_hi = pd.Series(hi).rolling(20, min_periods=15).max().shift(1).to_numpy()
        d_lo = pd.Series(lo).rolling(20, min_periods=15).min().shift(1).to_numpy()
        cool = -1
        for i in range(60, len(ts) - 5):
            if i < cool or not (np.isfinite(mg[i]) and np.isfinite(atr[i]) and atr[i] > 0): continue
            sd_ = None
            if mode == "trend_brk":
                if cl[i] > d_hi[i] and mg[i] > 0 and (np.isfinite(slp_e[i]) and slp_e[i] > 0) and (medv[i] > 0 and qv[i] > 1.2 * medv[i]):
                    sd_ = "long"
                elif cl[i] < d_lo[i] and mg[i] < 0 and (np.isfinite(slp_e[i]) and slp_e[i] < 0) and (medv[i] > 0 and qv[i] > 1.2 * medv[i]):
                    sd_ = "short"
            elif mode == "squeeze_brk":
                if np.isfinite(bbw[i - 1]) and bbw[i - 1] <= 30.0:
                    if cl[i] > d_hi[i] and mg[i] > 0: sd_ = "long"
                    elif cl[i] < d_lo[i] and mg[i] < 0: sd_ = "short"
            elif mode == "rsi_pullback":
                if mg[i] > 0 and (np.isfinite(slp_e[i]) and slp_e[i] > 0.2) and rsi[i - 1] < 40 and rsi[i] >= 42 and cl[i] > op[i]:
                    sd_ = "long"
                elif mg[i] < 0 and (np.isfinite(slp_e[i]) and slp_e[i] < -0.2) and rsi[i - 1] > 60 and rsi[i] <= 58 and cl[i] < op[i]:
                    sd_ = "short"
            if sd_ is None: continue
            sgn = 1.0 if sd_ == "long" else -1.0
            ep = float(op[i + 1]); at = float(atr[i])
            slp = ep - sgn * sl_mult * at
            r10, xt, mfe, hb = sim_exit_micro(op, hi, lo, cl, ts, fbp, i + 1, sd_, slp, at, bar_sec=14400, fee_bp=12.0, **exit_kw)
            if math.isfinite(r10):
                cool = i + 8
                r_real = r10 - (0.08 if r10 <= 0 else 0.0)
                r_stress = r10 - (10.0 / 10000.0) / max(0.002, (sl_mult * at) / ep) - (0.23 if r10 <= 0 else 0.0)
                rows.append({
                    "sym": sym, "side": sd_, "ts_entry": int(ts[i]) + 14400, "xt": xt, "r10": r10,
                    "r_real": r_real, "r_stress": r_stress,
                    "qvol24": max(50e6, float(c["qvol24"][i]) if np.isfinite(c["qvol24"][i]) else 50e6),
                    "entry_px": ep, "sl_px": slp, "atr": at, "mfe": mfe, "hb": hb,
                })
    return pd.DataFrame(rows)


def main() -> None:
    t0 = time.time()
    print("Loading HF cache...", flush=True)
    with CACHE_PKL.open("rb") as f:
        P = pickle.load(f)
    c30, c1, c4, c6, tls, ac_map = P["c30"], P["c1"], P["c4"], P["c6"], P["tls"], P["ac_map"]
    mkt_ts, mkt_imb = P["mkt_imb_4h_ts"], P["mkt_imb_4h"]
    all_days = np.arange(int(c4["BTC"]["ts"][0] // 86400), int(c4["BTC"]["ts"][-1] // 86400) + 1, dtype=np.int64)
    cry = sorted([s for s, a in ac_map.items() if a == "CRYPTO"])
    comm_fx = sorted([s for s, a in ac_map.items() if a in ("COMMODITY", "FOREX")])
    eq_maj = sorted([s for s, a in ac_map.items() if a == "INDEX_EQUITY"], key=lambda s: -float(np.nanmedian(c4[s]["qvol24"])))[:40]
    tradfi = sorted(set(comm_fx + eq_maj))

    rep: dict[str, Any] = {}
    pool: dict[str, pd.DataFrame] = {}

    def _log(name: str, df: pd.DataFrame, min_q: float = 15e6, keep: bool = True) -> None:
        st = eval_c8(df, all_days, cap=8, min_qvol24=min_q, r_col="r_real", m_trials=350)
        ss = eval_c8(df, all_days, cap=8, min_qvol24=min_q, r_col="r_stress", m_trials=350)
        st.pop("taken_df", None); ss.pop("taken_df", None)
        st["st_pf"] = ss["pf"]; st["st_r"] = ss["tot_r"]
        rep[name] = st
        print(f"  {name:34s} | N={st['n']:4d} WR={st.get('wr',0):4.1f}% PF={st['pf']:.2f} R={st['tot_r']:+6.1f} (IS {st['is_r']:+5.1f} / OOS {st['oos_r']:+5.1f}) Sh={st['sh']:+.2f} Q+={st['q_pos']}/{st.get('q_tot',0)} stPF={st['st_pf']:.2f}", flush=True)
        if keep and st["n"] >= 30 and st["oos_r"] > 0 and st["tot_r"] > 0:
            pool[name] = df

    print("\n=== V7: FIRST-YELLOW-AFTER-BLUE FLIP (Req 23) ===", flush=True)
    _log("V7_4H_E233_F3R", v7_first_yellow_after_blue(c4, c4, cry, 14400, mkt_ts, mkt_imb, ma_key="EMA233", z_min=1.25, look_opp=6, sl_mult=3.0, exit_kw=dict(tp_r=3.0, max_bars=120)))
    _log("V7_4H_E233_oiN", v7_first_yellow_after_blue(c4, c4, cry, 14400, mkt_ts, mkt_imb, ma_key="EMA233", z_min=1.25, look_opp=6, sl_mult=3.0, oi_neg=True, exit_kw=dict(tp_r=3.0, max_bars=120)))
    _log("V7_1H_E233_F3R", v7_first_yellow_after_blue(c1, c4, cry, 3600, mkt_ts, mkt_imb, ma_key="EMA233", z_min=1.50, look_opp=12, sl_mult=3.5, oi_neg=True, exit_kw=dict(tp_r=3.0, max_bars=180)))

    print("\n=== V8: VOLATILITY-SQUEEZE LIQ BREAKOUT ===", flush=True)
    _log("V8_4H_BB25_F3R", v8_vol_squeeze_liq_breakout(c4, c4, cry, 14400, mkt_ts, mkt_imb, bbw_max=25.0, ma_key="EMA233", z_min=1.25, vol_mult=1.25, sl_mult=3.0, oi_neg=False, exit_kw=dict(tp_r=3.0, max_bars=120)))
    _log("V8_4H_BB30_oiN", v8_vol_squeeze_liq_breakout(c4, c4, cry, 14400, mkt_ts, mkt_imb, bbw_max=30.0, ma_key="EMA233", z_min=1.25, vol_mult=1.2, sl_mult=3.0, oi_neg=True, exit_kw=dict(tp_r=3.0, max_bars=120)))
    _log("V8_1H_BB25_CH",  v8_vol_squeeze_liq_breakout(c1, c4, cry, 3600, mkt_ts, mkt_imb, bbw_max=25.0, ma_key="EMA233", z_min=1.50, vol_mult=1.5, sl_mult=3.5, oi_neg=True, exit_kw=dict(tp_r=6.0, tr_atr=3.25, tr_at=2.0, floor_r=0.5, max_bars=180)))

    print("\n=== V9: MULTI-TF NESTED FRACTAL WEDGES ===", flush=True)
    _log("V9_1D4H_E233_F3R", collect_l6_micro(tls, "tl_1d", 86400, "tl_4h", 14400, c4, c4, 14400, cry, mkt_ts, mkt_imb, ma_key="EMA233", steep=1.5, liq_win=6, z_min=1.25, oi_neg=True, bf7_ok=False, req_e4_slp=True, long_prem_min=-2.0, sl_mult=3.5, norm_4x=False, exit_kw=dict(tp_r=3.0, max_bars=120)))
    _log("V9_6H1H_E233_F3R", collect_l6_micro(tls, "tl_6h", 21600, "tl_1h", 3600, c1, c4, 3600, cry, mkt_ts, mkt_imb, ma_key="EMA233", steep=1.5, liq_win=24, z_min=1.25, oi_neg=True, bf7_ok=False, req_e4_slp=True, long_prem_min=-2.0, sl_mult=3.5, norm_4x=False, exit_kw=dict(tp_r=3.0, max_bars=240)))
    _log("V9_1D1H_E233_F3R", collect_l6_micro(tls, "tl_1d", 86400, "tl_1h", 3600, c1, c4, 3600, cry, mkt_ts, mkt_imb, ma_key="EMA233", steep=1.5, liq_win=24, z_min=1.25, oi_neg=True, bf7_ok=False, req_e4_slp=True, long_prem_min=-2.0, sl_mult=3.5, norm_4x=False, exit_kw=dict(tp_r=3.0, max_bars=240)))

    print("\n=== V10: CROWDING / PREMIUM / OI CASCADE ===", flush=True)
    _log("V10_4H_crowd_S",  v10_crowding_cascade(c4, c4, cry, 14400, mkt_ts, mkt_imb, mode="crowd_short", z_min=1.25, exit_kw=dict(tp_r=3.0, max_bars=120)))
    _log("V10_4H_prem_L",   v10_crowding_cascade(c4, c4, cry, 14400, mkt_ts, mkt_imb, mode="prem_long", z_min=1.25, exit_kw=dict(tp_r=3.0, max_bars=120)))
    _log("V10_4H_both_csc", v10_crowding_cascade(c4, c4, cry, 14400, mkt_ts, mkt_imb, mode="crowd_both_cascade", z_min=1.25, exit_kw=dict(tp_r=3.0, max_bars=120)))
    _log("V10_1H_both_csc", v10_crowding_cascade(c1, c4, cry, 3600, mkt_ts, mkt_imb, mode="crowd_both_cascade", z_min=1.50, exit_kw=dict(tp_r=3.0, max_bars=180)))

    print("\n=== V11: BREAK-OF-SYMMETRY / AB=CD EXHAUSTION (Req 51) ===", flush=True)
    _log("V11_4H_ABCD_F25R", v11_symmetry_exhaustion(c4, cry, 14400, piv_k=3, tol_pct=0.15, z_min=1.25, exit_kw=dict(tp_r=2.5, max_bars=120)))
    _log("V11_1H_ABCD_F25R", v11_symmetry_exhaustion(c1, cry, 3600, piv_k=3, tol_pct=0.15, z_min=1.50, exit_kw=dict(tp_r=2.5, max_bars=180)))

    print("\n=== V12: TRADFI SLEEVE (COMMODITY/FOREX/MAJOR EQ — ZERO CRYPTO CORR) ===", flush=True)
    _log("V12_COMMFX_trend",  v12_tradfi_sleeve(c4, comm_fx, mode="trend_brk", ma_key="EMA144", sl_mult=2.5, exit_kw=dict(tp_r=3.0, max_bars=120)), min_q=0.0)
    _log("V12_COMMFX_sqz",    v12_tradfi_sleeve(c4, comm_fx, mode="squeeze_brk", ma_key="EMA144", sl_mult=2.5, exit_kw=dict(tp_r=3.0, max_bars=120)), min_q=0.0)
    _log("V12_COMMFX_rsiPB",  v12_tradfi_sleeve(c4, comm_fx, mode="rsi_pullback", ma_key="EMA144", sl_mult=2.5, exit_kw=dict(tp_r=2.5, max_bars=120)), min_q=0.0)
    _log("V12_ALLTRD_trend",  v12_tradfi_sleeve(c4, tradfi, mode="trend_brk", ma_key="EMA233", sl_mult=2.5, exit_kw=dict(tp_r=3.0, max_bars=120)), min_q=0.0)
    _log("V12_ALLTRD_sqz",    v12_tradfi_sleeve(c4, tradfi, mode="squeeze_brk", ma_key="EMA233", sl_mult=2.5, exit_kw=dict(tp_r=3.0, max_bars=120)), min_q=0.0)
    _log("V12_ALLTRD_rsiPB",  v12_tradfi_sleeve(c4, tradfi, mode="rsi_pullback", ma_key="EMA233", sl_mult=2.5, exit_kw=dict(tp_r=2.5, max_bars=120)), min_q=0.0)

    OUT_JSON.write_text(json.dumps({"elapsed_sec": round(time.time() - t0, 1), "results": rep, "kept_pools": list(pool.keys())}, indent=2), encoding="utf-8")
    with OUT_TRADES.open("wb") as f:
        pickle.dump(pool, f, protocol=pickle.HIGHEST_PROTOCOL)
    print(f"\nDONE hf_03 in {time.time()-t0:.1f}s -> {OUT_JSON} & {OUT_TRADES} ({len(pool)} positive-OOS pools)", flush=True)


if __name__ == "__main__":
    main()
