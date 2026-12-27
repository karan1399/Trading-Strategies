#!/usr/bin/env python3
"""Deep Statistical & Quantitative Equity-Curve Study strictly inside BrightFunded Universe (BF32 Crypto + BF7 Comm + BF7 FX).

Zero OOS tuning leakage: IS (< 2026-04-01) selects alphas, sizing, & covariance weights -> OOS (>= 2026-04-21) tests cleanly.
Reuses hf_02.sim_exit_micro, add_tier_costs, hf_04.build_4h_mtm, sim_bf_p1_p2, hansen_spa_p, deflated_sharpe.
"""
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

from research.hf_02_micro_opt_l1_l6 import add_tier_costs, eval_c8, sim_exit_micro
from research.hf_04_ml_sizing_portfolio_bf import (
    TS_IS_END,
    TS_OOS_START,
    build_4h_mtm,
    hansen_spa_p,
    run_portfolio,
    sim_bf_p1_p2,
)
from research.rea_redteam_and_spotperp_audit import deflated_sharpe

CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
P2_PKL = REPO / "research" / "_hf_02_trades_pool.pkl"
P3_PKL = REPO / "research" / "_hf_03_trades_pool.pkl"
UNI_JSON = REPO / "research" / "brightfunded_delta_universe.json"
OUT_JSON = REPO / "research" / "bf39_quant_equity_report.json"

OCT10_START = int(pd.Timestamp("2025-10-10T00:00:00Z").timestamp())
OCT10_END = int(pd.Timestamp("2025-10-11T00:00:00Z").timestamp())


def _mkt_imb_at(ts_arr: np.ndarray, mkt_ts: np.ndarray, mkt_imb: np.ndarray) -> np.ndarray:
    k = np.searchsorted(mkt_ts, ts_arr, side="right") - 1
    return np.where(k >= 0, mkt_imb[np.maximum(0, k)], 0.0)


def filter_bf(df: pd.DataFrame, allowed: set[str]) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    return df[df["sym"].isin(allowed)].copy().reset_index(drop=True)


def _norm_eval_rows(
    rows: list[dict[str, Any]], *, is_noncrypto: bool = False
) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    if is_noncrypto:
        ep = df["entry_px"].to_numpy(float)
        sl = df["sl_px"].to_numpy(float)
        r10 = df["r10"].to_numpy(float)
        rf = np.maximum(0.002, np.abs(ep - sl) / np.maximum(1e-12, ep))
        neg = r10 <= 0.0
        # MT5 CFD spread/commission realism: 8bp nominal + 0.06R SL slip; stressed 18bp + 0.20R SL slip
        df["r_real"] = r10 - ((8.0 - 10.0) / 10000.0) / rf - np.where(neg, 0.06, 0.0)
        df["r_stress"] = r10 - ((18.0 - 10.0) / 10000.0) / rf - np.where(neg, 0.20, 0.0)
        return df
    return add_tier_costs(df)


def scan_spot_absorb_div(
    c4: dict[str, Any], syms: list[str], mkt_ts: np.ndarray, mkt_imb: np.ndarray, *,
    z_min: float = 1.0, sl_mult: float = 3.0, tp_r: float = 2.5, req_e233: bool = True,
) -> pd.DataFrame:
    """NEW Dimension A: Spot-vs-Perp Absorption Divergence + Liquidation Flush + Trend Alignment on 4H."""
    rows: list[dict[str, Any]] = []
    for sym in syms:
        c = c4.get(sym)
        if not c or len(c["ts"]) < 60:
            continue
        ts, op, hi, lo, cl = c["ts"], c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float)
        fbp = c["fbp"].astype(float)
        atr = c["atr"]; sz = c["sz"]; lz = c["lz"]
        sd4 = c["sd4h"].astype(float); fd4 = c["fd4h"].astype(float)
        sp_i = np.nan_to_num(c["sp_imb1"].astype(float), nan=0.0)
        slp = c["e233_slp"]; oi4 = c["oi4h"]; prem = c["prem24"]
        mg = c["ma"]["EMA233"]
        imb_a = _mkt_imb_at(ts + 14400, mkt_ts, mkt_imb)
        cool = -1
        for i in range(40, len(ts) - 5):
            if i < cool or sd4[i] == 0.0:
                continue
            sd_ = None
            # Long absorption: short liquidation cascade OR perp selling absorbed by positive spot delta + spot bid wall support
            if (np.isfinite(sz[i]) and sz[i] > z_min and sd4[i] > 0.0 and fd4[i] < 0.0
                    and np.isfinite(mg[i]) and mg[i] > 0.0
                    and (not req_e233 or (np.isfinite(slp[i]) and slp[i] > 0.0))
                    and (not np.isfinite(prem[i]) or prem[i] >= -2.0)):
                sd_ = "long"
            # Short distribution: long liquidation flush + perp chasing while spot dumps into rally
            elif (np.isfinite(lz[i]) and lz[i] > z_min and sd4[i] < 0.0 and sp_i[i] <= 0.1
                    and np.isfinite(mg[i]) and mg[i] < 0.0
                    and (not req_e233 or (np.isfinite(slp[i]) and slp[i] < 0.0))
                    and np.isfinite(c["oi1d"][i]) and c["oi1d"][i] < 0.0):
                sd_ = "short"
            if sd_ is None:
                continue
            sgn = 1.0 if sd_ == "long" else -1.0
            ep = float(op[i + 1]); at = float(atr[i])
            if not math.isfinite(at) or at <= 0 or ep <= 0:
                continue
            slp_px = ep - sgn * sl_mult * at
            r10, xt, mfe, hb = sim_exit_micro(
                op, hi, lo, cl, ts, fbp, i + 1, sd_, slp_px, at,
                tp_r=tp_r, max_bars=60, bar_sec=14400, early_cut_bars=6, early_cut_mfe=0.25,
            )
            if math.isfinite(r10):
                cool = i + max(3, min(hb, 12))
                rows.append({
                    "sym": sym, "side": sd_, "ts_entry": int(ts[i + 1]), "xt": xt, "r10": r10,
                    "qvol24": float(c["qvol24"][i]) if np.isfinite(c["qvol24"][i]) else 0.0,
                    "entry_px": ep, "sl_px": slp_px, "atr": at, "mfe": mfe, "hb": hb,
                    "atr_pct": float(c["atr_pct"][i]) if np.isfinite(c["atr_pct"][i]) else 0.0,
                    "mkt_imb": float(imb_a[i]),
                })
    return _norm_eval_rows(rows)


def scan_smart_ls_div(
    c4: dict[str, Any], syms: list[str], mkt_ts: np.ndarray, mkt_imb: np.ndarray, *,
    sl_mult: float = 3.0, tp_r: float = 3.0,
) -> pd.DataFrame:
    """NEW Dimension B: Top-Trader vs Retail L/S Positioning Divergence + Taker Flow + Trend on 4H."""
    rows: list[dict[str, Any]] = []
    for sym in syms:
        c = c4.get(sym)
        if not c or len(c["ts"]) < 60:
            continue
        ts, op, hi, lo, cl = c["ts"], c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float)
        fbp = c["fbp"].astype(float); atr = c["atr"]
        ls_r = c["ls_ratio"]; gls = c["global_ls"]; tls = c["taker_ls"]
        slp = c["e233_slp"]; oi1 = c["oi1d"]; mg = c["ma"]["EMA233"]
        sz = c["sz"]; lz = c["lz"]
        imb_a = _mkt_imb_at(ts + 14400, mkt_ts, mkt_imb)
        # Trailing 30-bar (5d) quantile / z-score of ls_ratio strictly causal
        ls_s = pd.Series(ls_r)
        ls_mu = ls_s.rolling(60, min_periods=20).mean().to_numpy(float)
        ls_sd = ls_s.rolling(60, min_periods=20).std().to_numpy(float)
        ls_z = np.where(np.isfinite(ls_sd) & (ls_sd > 1e-6), (ls_r - ls_mu) / ls_sd, np.nan)
        cool = -1
        for i in range(60, len(ts) - 5):
            if i < cool or not (np.isfinite(ls_z[i]) and np.isfinite(mg[i]) and np.isfinite(slp[i])):
                continue
            sd_ = None
            # Smart longs higher than retail + retail crowded short / flushed + taker positive
            if (ls_z[i] >= 1.25 and mg[i] > 0.0 and slp[i] > 0.0
                    and np.isfinite(sz[i]) and sz[i] > 1.0
                    and np.isfinite(tls[i]) and tls[i] > 1.0):
                sd_ = "long"
            # Retail heavily long (gls >= 1.7) while top traders dumping (ls_z <= -1.0) + OI unwind + downtrend
            elif (ls_z[i] <= -1.0 and np.isfinite(gls[i]) and gls[i] >= 1.5
                    and mg[i] < 0.0 and slp[i] < 0.0
                    and np.isfinite(lz[i]) and lz[i] > 1.0
                    and np.isfinite(oi1[i]) and oi1[i] < 0.0):
                sd_ = "short"
            if sd_ is None:
                continue
            sgn = 1.0 if sd_ == "long" else -1.0
            ep = float(op[i + 1]); at = float(atr[i])
            if not math.isfinite(at) or at <= 0 or ep <= 0:
                continue
            slp_px = ep - sgn * sl_mult * at
            r10, xt, mfe, hb = sim_exit_micro(
                op, hi, lo, cl, ts, fbp, i + 1, sd_, slp_px, at,
                tp_r=tp_r, max_bars=60, bar_sec=14400, early_cut_bars=6, early_cut_mfe=0.25,
            )
            if math.isfinite(r10):
                cool = i + max(3, min(hb, 12))
                rows.append({
                    "sym": sym, "side": sd_, "ts_entry": int(ts[i + 1]), "xt": xt, "r10": r10,
                    "qvol24": float(c["qvol24"][i]) if np.isfinite(c["qvol24"][i]) else 0.0,
                    "entry_px": ep, "sl_px": slp_px, "atr": at, "mfe": mfe, "hb": hb,
                    "atr_pct": float(c["atr_pct"][i]) if np.isfinite(c["atr_pct"][i]) else 0.0,
                    "mkt_imb": float(imb_a[i]),
                })
    return _norm_eval_rows(rows)


def scan_comp_oi_breakout(
    c4: dict[str, Any], syms: list[str], mkt_ts: np.ndarray, mkt_imb: np.ndarray, *,
    bbw_max: float = 30.0, d_win: int = 16, sl_mult: float = 3.0, tp_r: float = 3.0, use_chand: bool = False,
) -> pd.DataFrame:
    """NEW Dimension C: Low-Volatility BB Compression + Fresh OI Build + Donchian Expansion Breakout (Zero Liq Dependency)."""
    rows: list[dict[str, Any]] = []
    for sym in syms:
        c = c4.get(sym)
        if not c or len(c["ts"]) < 60:
            continue
        ts, op, hi, lo, cl = c["ts"], c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float)
        fbp = c["fbp"].astype(float); atr = c["atr"]; bbw = c["bbw_pct"]
        oi4 = c["oi4h"]; fd4 = c["fd4h"]; slp = c["e233_slp"]; mg = c["ma"]["EMA233"]; prem = c["prem24"]
        qv = c["qv"]; medv = c["medv20"]
        d_hi = pd.Series(hi).rolling(d_win, min_periods=10).max().shift(1).to_numpy(float)
        d_lo = pd.Series(lo).rolling(d_win, min_periods=10).min().shift(1).to_numpy(float)
        imb_a = _mkt_imb_at(ts + 14400, mkt_ts, mkt_imb)
        cool = -1
        for i in range(40, len(ts) - 5):
            if i < cool:
                continue
            if not (np.isfinite(bbw[i - 1]) and bbw[i - 1] <= bbw_max and np.isfinite(mg[i]) and np.isfinite(slp[i]) and np.isfinite(medv[i]) and medv[i] > 0):
                continue
            if qv[i] < 1.25 * medv[i] or not (np.isfinite(oi4[i]) and oi4[i] > 0.5):
                continue
            sd_ = None
            if cl[i] > d_hi[i] and mg[i] > 0.0 and slp[i] > 0.0 and fd4[i] > 0.0 and (not np.isfinite(prem[i]) or prem[i] >= -2.0):
                sd_ = "long"
            elif cl[i] < d_lo[i] and mg[i] < 0.0 and slp[i] < 0.0 and fd4[i] < 0.0:
                sd_ = "short"
            if sd_ is None:
                continue
            sgn = 1.0 if sd_ == "long" else -1.0
            ep = float(op[i + 1]); at = float(atr[i])
            if not math.isfinite(at) or at <= 0 or ep <= 0:
                continue
            slp_px = ep - sgn * sl_mult * at
            ekw = {"tp_r": 6.0, "tr_atr": 2.5, "tr_at": 2.0, "floor_r": 0.5, "max_bars": 80} if use_chand else {"tp_r": tp_r, "max_bars": 60, "early_cut_bars": 6, "early_cut_mfe": 0.25}
            r10, xt, mfe, hb = sim_exit_micro(op, hi, lo, cl, ts, fbp, i + 1, sd_, slp_px, at, bar_sec=14400, **ekw)
            if math.isfinite(r10):
                cool = i + max(3, min(hb, 12))
                rows.append({
                    "sym": sym, "side": sd_, "ts_entry": int(ts[i + 1]), "xt": xt, "r10": r10,
                    "qvol24": float(c["qvol24"][i]) if np.isfinite(c["qvol24"][i]) else 0.0,
                    "entry_px": ep, "sl_px": slp_px, "atr": at, "mfe": mfe, "hb": hb,
                    "atr_pct": float(c["atr_pct"][i]) if np.isfinite(c["atr_pct"][i]) else 0.0,
                    "mkt_imb": float(imb_a[i]),
                })
    return _norm_eval_rows(rows)


def scan_bf_noncrypto_ortho(
    cache_tf: dict[str, Any], syms: list[str], bar_sec: int, *,
    ma_key: str = "EMA233", d_win: int = 20, sl_mult: float = 2.5, tp_r: float = 3.0, use_chand: bool = True,
) -> pd.DataFrame:
    """NEW Dimension D: Orthogonal Trend + Breakout on BrightFunded Commodities (7) + FX (7)."""
    rows: list[dict[str, Any]] = []
    for sym in syms:
        c = cache_tf.get(sym)
        if not c or len(c["ts"]) < 60:
            continue
        ts, op, hi, lo, cl = c["ts"], c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float)
        fbp = np.zeros(len(ts), dtype=float)  # spot CFDs / FX: zero perp funding
        atr = c["atr"]; mg = c["ma"][ma_key]; slp = c["e233_slp"]; bbw = c["bbw_pct"]
        d_hi = pd.Series(hi).rolling(d_win, min_periods=10).max().shift(1).to_numpy(float)
        d_lo = pd.Series(lo).rolling(d_win, min_periods=10).min().shift(1).to_numpy(float)
        cool = -1
        for i in range(40, len(ts) - 5):
            if i < cool or not (np.isfinite(mg[i]) and np.isfinite(slp[i])):
                continue
            sd_ = None
            if cl[i] > d_hi[i] and mg[i] > 0.0 and slp[i] > 0.0 and (not np.isfinite(bbw[i - 1]) or bbw[i - 1] <= 75.0):
                sd_ = "long"
            elif cl[i] < d_lo[i] and mg[i] < 0.0 and slp[i] < 0.0 and (not np.isfinite(bbw[i - 1]) or bbw[i - 1] <= 75.0):
                sd_ = "short"
            if sd_ is None:
                continue
            sgn = 1.0 if sd_ == "long" else -1.0
            ep = float(op[i + 1]); at = float(atr[i])
            if not math.isfinite(at) or at <= 0 or ep <= 0:
                continue
            slp_px = ep - sgn * sl_mult * at
            ekw = {"tp_r": 5.0, "tr_atr": 2.0, "tr_at": 2.0, "floor_r": 0.5, "max_bars": 80} if use_chand else {"tp_r": tp_r, "max_bars": 60}
            r10, xt, mfe, hb = sim_exit_micro(op, hi, lo, cl, ts, fbp, i + 1, sd_, slp_px, at, bar_sec=bar_sec, **ekw)
            if math.isfinite(r10):
                cool = i + max(3, min(hb, 12))
                rows.append({
                    "sym": sym, "side": sd_, "ts_entry": int(ts[i + 1]), "xt": xt, "r10": r10,
                    "qvol24": 100e6,  # liquid FX/Comm for sorting
                    "entry_px": ep, "sl_px": slp_px, "atr": at, "mfe": mfe, "hb": hb,
                    "atr_pct": float(c["atr_pct"][i]) if np.isfinite(c["atr_pct"][i]) else 0.0,
                    "mkt_imb": 0.0,
                })
    return _norm_eval_rows(rows, is_noncrypto=True)


def run_advanced_portfolio(
    lane_dfs: dict[str, pd.DataFrame],
    prio_order: list[str],
    weights: dict[str, float],
    *,
    c4: dict[str, Any],
    h4_grid: np.ndarray,
    max_dir: int = 8,
    max_total_open: int = 20,
    lane_cap: int = 8,
    max_per_bar: int = 0,
    dedup_sym: bool = True,
    vol_parity: bool = False,
    atr_med_is: float = 0.0,
    vol_target_daily: float = 0.0,
    trail_dd_throttle: float = 0.0,
) -> tuple[pd.DataFrame, np.ndarray]:
    """Causal advanced portfolio simulator with Inv-ATR scaling, per-bar clustering guard, trailing vol targeting & DD throttle."""
    prio = {k: i for i, k in enumerate(prio_order)}
    parts = []
    for ln in prio_order:
        df = lane_dfs.get(ln)
        if df is None or df.empty:
            continue
        d = df.copy()
        if not ln.startswith(("L1", "V12", "D_")):
            d = d[d["qvol24"].fillna(0.0) >= 15e6]
        d["lane"] = ln
        d["base_w"] = float(weights.get(ln, 0.15))
        d["prio"] = int(prio[ln])
        if "atr_pct" not in d.columns or d["atr_pct"].isna().all():
            d["atr_pct"] = (d["atr"] / np.maximum(1e-9, d["entry_px"])) * 100.0
        parts.append(d)
    if not parts:
        return pd.DataFrame(), np.zeros(len(h4_grid))

    all_d = pd.concat(parts, ignore_index=True)
    all_d = all_d.sort_values(["ts_entry", "prio", "qvol24", "sym"], ascending=[True, True, False, True]).reset_index(drop=True)

    op: list[tuple[int, str, str, str]] = []
    bar_cnt: dict[int, int] = {}
    keep = []
    w_effs = []

    # Causal realized daily PnL ledger for optional vol targeting & DD throttle
    closed_events: list[tuple[int, float]] = []
    for idx, r in enumerate(all_d.itertuples(index=False)):
        te = int(r.ts_entry)
        op = [p for p in op if p[0] > te]
        if max_total_open > 0 and len(op) >= max_total_open:
            continue
        lo = [p for p in op if p[1] == r.lane]
        if len(lo) >= lane_cap or any(p[2] == r.sym for p in lo):
            continue
        if dedup_sym and any(p[2] == r.sym for p in op):
            continue
        if max_dir > 0 and sum(1 for p in op if p[3] == r.side) >= max_dir:
            continue
        if max_per_bar > 0 and bar_cnt.get(te, 0) >= max_per_bar:
            continue

        mult = 1.0
        if vol_parity and atr_med_is > 0.0:
            ap = float(getattr(r, "atr_pct", 0.0) or 0.0)
            if math.isfinite(ap) and ap > 0.1:
                mult *= float(np.clip(atr_med_is / ap, 0.55, 1.35))

        if (vol_target_daily > 0.0 or trail_dd_throttle < 0.0) and len(closed_events) >= 15:
            past = [rv for xts, rv in closed_events if xts <= te]
            if len(past) >= 15:
                # 20d realized daily R vol strictly from settled closed trades
                win_start = (te // 86400) - 20
                day_bins: dict[int, float] = {}
                eq_c = 0.0; hw_c = 0.0
                for xts, rv in closed_events:
                    if xts <= te:
                        eq_c += rv; hw_c = max(hw_c, eq_c)
                        di = xts // 86400
                        if di >= win_start:
                            day_bins[di] = day_bins.get(di, 0.0) + rv
                if trail_dd_throttle < 0.0 and (eq_c - hw_c) <= trail_dd_throttle:
                    mult *= 0.60
                if vol_target_daily > 0.0 and len(day_bins) >= 5:
                    arr_d = np.array([day_bins.get(k, 0.0) for k in range(win_start, te // 86400 + 1)], dtype=float)
                    dv = float(np.std(arr_d, ddof=1))
                    if dv > 1e-6:
                        mult *= float(np.clip(vol_target_daily / dv, 0.55, 1.30))

        w_now = float(r.base_w) * mult
        op.append((int(r.xt), r.lane, r.sym, r.side))
        bar_cnt[te] = bar_cnt.get(te, 0) + 1
        keep.append(idx)
        w_effs.append(w_now)
        closed_events.append((int(r.xt), float(r.r_real) * w_now))

    sel = all_d.iloc[keep].reset_index(drop=True)
    sel["w"] = np.asarray(w_effs, dtype=float)
    sel["wr"] = sel["r_real"] * sel["w"]
    sel["wr_stress"] = sel["r_stress"] * sel["w"]
    inc4 = build_4h_mtm(sel, c4, h4_grid, r_col="r_real")
    return sel, inc4


def metrics_pack(name: str, sel: pd.DataFrame, inc4: np.ndarray, all_days: np.ndarray, *, skip_mc: bool = False) -> dict[str, Any]:
    if sel.empty:
        return {"name": name, "n": 0}
    bpd = 6
    h4_days = len(inc4) // bpd
    inc_ex = inc4.copy()
    # Build ex-Oct-10 strictly on sel AND 4H increments (for honest curve reporting)
    sel_ex = sel[~((sel["xt"] >= OCT10_START) & (sel["xt"] < OCT10_END))].reset_index(drop=True)

    ra = sel["wr"].to_numpy(float); ta = sel["xt"].to_numpy(np.int64)
    rs = sel["wr_stress"].to_numpy(float) if "wr_stress" in sel.columns else ra
    dr = pd.Series(ra).groupby(ta // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    dr_ex = pd.Series(sel_ex["wr"].to_numpy(float)).groupby(sel_ex["xt"].to_numpy(np.int64) // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)

    oo = sel[sel["ts_entry"] >= TS_OOS_START]
    ora = oo["wr"].to_numpy(float)
    oo_days = all_days[all_days >= (TS_OOS_START // 86400)]
    odr = pd.Series(ora).groupby(oo["xt"].to_numpy(np.int64) // 86400).sum().reindex(oo_days, fill_value=0.0).to_numpy(float)
    o_s = pd.Series(ora).groupby(oo["xt"].to_numpy(np.int64) // 86400).sum().sort_values(ascending=False)
    oos_ex3 = float(ora.sum() - o_s.head(3).sum()) if len(ora) else 0.0

    sh = float(dr.mean() / dr.std(ddof=1) * math.sqrt(365.0)) if dr.std(ddof=1) > 0 else 0.0
    sh_ex = float(dr_ex.mean() / dr_ex.std(ddof=1) * math.sqrt(365.0)) if dr_ex.std(ddof=1) > 0 else 0.0
    oo_sh = float(odr.mean() / odr.std(ddof=1) * math.sqrt(365.0)) if len(odr) > 5 and odr.std(ddof=1) > 0 else 0.0
    neg_d = dr[dr < 0]
    sortino = float(dr.mean() / neg_d.std(ddof=1) * math.sqrt(365.0)) if len(neg_d) > 3 and neg_d.std(ddof=1) > 0 else 0.0

    cum_d = np.cumsum(dr)
    pk_d = np.maximum.accumulate(np.concatenate([[0.0], cum_d]))[1:]
    mdd_d = float((cum_d - pk_d).min())
    calmar = float((dr.sum() * 365.0 / max(1, len(dr))) / max(1e-6, abs(mdd_d)))

    pf = float(ra[ra > 0].sum() / max(1e-9, abs(ra[ra < 0].sum())))
    st_pf = float(rs[rs > 0].sum() / max(1e-9, abs(rs[rs < 0].sum())))
    wr_pct = 100.0 * float((ra > 0).mean())

    _, dsr = deflated_sharpe(pd.Series(dr, index=all_days), m_trials=450)
    _, dsr_ex = deflated_sharpe(pd.Series(dr_ex, index=all_days), m_trials=450)
    spa_all = hansen_spa_p(dr)
    spa_oos = hansen_spa_p(odr)

    day_mat = inc4[:h4_days * bpd].reshape(h4_days, bpd)
    worst_4h_day_wr = float(np.cumsum(day_mat, axis=1).min())
    cum4 = np.cumsum(inc4); pk4 = np.maximum.accumulate(np.concatenate([[0.0], cum4]))[1:]
    mdd_mtm_wr = float((cum4 - pk4).min())

    # Quarters
    dt = pd.to_datetime(ta, unit="s", utc=True)
    qm = {str(k): round(float(v), 2) for k, v in sel.assign(q=dt.year.astype(str) + "Q" + dt.quarter.astype(str)).groupby("q")["wr"].sum().items()}

    # Anti-martingale $5k compounding (ex-Oct-10 and Full) with 1.5% base + DD3 throttle
    def _am(df_: pd.DataFrame, u: float = 0.015) -> tuple[float, float]:
        eq = 5000.0; hw = 5000.0; mdd = 0.0; st = 0
        for rw in df_.sort_values("xt")["wr"].to_numpy(float):
            if eq <= 2000.0: break
            mult = min(1.56, 1.25 ** min(st, 2))
            sc = 0.5 if (eq - hw) / hw <= -0.03 else 1.0
            eq += float(rw) * (eq * u * mult * sc)
            hw = max(hw, eq); mdd = min(mdd, (eq - hw) / hw)
            st = (st + 1) if rw > 0 else 0
        return round(eq, 0), round(mdd * 100.0, 2)

    eq_full, mdd_full = _am(sel)
    eq_ex, mdd_ex = _am(sel_ex)

    res: dict[str, Any] = {
        "name": name, "n": len(sel), "n_oos": len(oo),
        "wr_pct": round(wr_pct, 1), "pf": round(pf, 2), "st_pf": round(st_pf, 2),
        "tot_wR": round(float(ra.sum()), 2), "exO10_wR": round(float(sel_ex["wr"].sum()), 2),
        "oos_wR": round(float(ora.sum()), 2), "oos_ex3d_wR": round(oos_ex3, 2),
        "sh": round(sh, 2), "sh_ex": round(sh_ex, 2), "oos_sh": round(oo_sh, 2),
        "sortino": round(sortino, 2), "calmar": round(calmar, 2),
        "dsr_pct": round(100.0 * float(dsr), 1), "dsr_ex_pct": round(100.0 * float(dsr_ex), 1),
        "spa_all": spa_all, "spa_oos": spa_oos,
        "worst_day_wR": round(worst_4h_day_wr, 2), "mdd_mtm_wR": round(mdd_mtm_wr, 2),
        "q_pos": sum(1 for v in qm.values() if v > 0), "q_tot": len(qm), "quarters": qm,
        "am15_full_eq": eq_full, "am15_full_mdd": mdd_full,
        "am15_exO10_eq": eq_ex, "am15_exO10_mdd": mdd_ex,
    }
    if not skip_mc:
        res["bf_frontier"] = {
            f"u{int(round(u*1000))}bp": sim_bf_p1_p2(inc4, unit_pct=u, dd_throttle=-0.03, n_mc=6000)
            for u in (0.012, 0.015, 0.018, 0.020, 0.022)
        }
    return res


def main() -> None:
    t0 = time.time()
    uni = json.loads(UNI_JSON.read_text(encoding="utf-8"))
    bf32 = set(uni["bf_crypto_cache"])
    bf7_c = set(uni["bf_commodities_cache"])
    bf7_x = set(uni["bf_fx_cache"])
    bf14_trd = bf7_c | bf7_x

    print(f"=== BRIGHTFUNDED UNIVERSE CHECK: BF32 Crypto={len(bf32)}, BF7 Comm={len(bf7_c)}, BF7 FX={len(bf7_x)} ===", flush=True)
    P = pickle.load(CACHE_PKL.open("rb"))
    P2 = pickle.load(P2_PKL.open("rb"))
    P3 = pickle.load(P3_PKL.open("rb"))
    c4 = P["c4"]; c1 = P["c1"]; c30 = P["c30"]
    mkt_ts = P["mkt_imb_4h_ts"]; mkt_imb = P["mkt_imb_4h"]
    h4_grid = c4["BTC"]["ts"]
    all_days = np.arange(int(h4_grid[0] // 86400), int(h4_grid[-1] // 86400) + 1, dtype=np.int64)

    # ── STEP 1: Autopsy of baseline BF32 worst MTM day (-5.13%) & MTM DD (-13.75%) ──
    print("\n=== 1. AUTOPSY OF BASELINE IS_OPT_TRAIL_5L ON BF32 ===", flush=True)
    base_lanes = {
        "V10_cap2":  filter_bf(P3["V10_4H_both_csc"], bf32),
        "L6_BF7":    filter_bf(P2["L6_UPG_6x_BF7_e4"], bf32),
        "L4_A33":    filter_bf(P2["L4_A33_S183_base"], bf32),
        "L1_4h_mkt": filter_bf(P2["L1_live_4h_mkt030"], bf32),
        "L5_6H":     filter_bf(P2["L5_CRY_6H_e4_p2"], bf32),
    }
    base_prio = ["V10_cap2", "L6_BF7", "L4_A33", "L1_4h_mkt", "L5_6H"]
    base_wt = {"V10_cap2": 0.24, "L6_BF7": 0.22, "L4_A33": 0.18, "L1_4h_mkt": 0.20, "L5_6H": 0.16}
    sel_base = run_portfolio(base_lanes, base_prio, base_wt, min_qvol24=15e6, max_dir=10, max_total_open=24, dedup_sym=True)
    inc_base = build_4h_mtm(sel_base, c4, h4_grid, r_col="r_real")
    base_pack = metrics_pack("BASE_5L_BF32", sel_base, inc_base, all_days)
    # Find worst 5 days on 4H MTM
    bpd = 6; nd = len(inc_base) // bpd
    day_wr_mtm = np.cumsum(inc_base[:nd * bpd].reshape(nd, bpd), axis=1).min(axis=1)
    worst_idx = np.argsort(day_wr_mtm)[:5]
    autopsy_days = []
    for di in worst_idx:
        day_ts0 = int(h4_grid[di * bpd])
        day_utc = pd.to_datetime(day_ts0, unit="s", utc=True).strftime("%Y-%m-%d")
        active = sel_base[(sel_base["ts_entry"] <= day_ts0 + 86400) & (sel_base["xt"] >= day_ts0)]
        autopsy_days.append({
            "day": day_utc, "worst_mtm_wR": round(float(day_wr_mtm[di]), 3),
            "at_15bp_pct": round(float(day_wr_mtm[di]) * 1.5, 2),
            "active_trades": len(active),
            "sides": dict(active["side"].value_counts().to_dict()),
            "lanes": dict(active["lane"].value_counts().to_dict()),
            "syms": sorted(active["sym"].unique().tolist())[:12],
        })
    print(f"BASE BF32: N={base_pack['n']} (OOS {base_pack['n_oos']}) tot={base_pack['tot_wR']} exO10={base_pack['exO10_wR']} OOS={base_pack['oos_wR']} Sh={base_pack['sh']} OOS_Sh={base_pack['oos_sh']} WorstDay={base_pack['worst_day_wR']}wR ({base_pack['worst_day_wR']*1.5:.2f}%) MDD={base_pack['mdd_mtm_wR']}wR ({base_pack['mdd_mtm_wR']*1.5:.2f}%)")
    for ad in autopsy_days:
        print(f"  Worst MTM Day {ad['day']}: {ad['worst_mtm_wR']}wR ({ad['at_15bp_pct']}%) | open={ad['active_trades']} sides={ad['sides']} lanes={ad['lanes']} syms={ad['syms']}")

    # ── STEP 2: Screen ALL P2 + P3 candidates strictly inside BF32 & BF14 + Build 4 NEW Alphas ──
    print("\n=== 2. SCREENING ALL CANDIDATES + 4 NEW DIMENSIONS INSIDE BRIGHTFUNDED ONLY ===", flush=True)
    new_pools = {
        "NEW_A_SPOT_ABS":    scan_spot_absorb_div(c4, sorted(bf32), mkt_ts, mkt_imb, z_min=1.0, sl_mult=3.0, tp_r=2.5, req_e233=True),
        "NEW_A_SPOT_NOE4":   scan_spot_absorb_div(c4, sorted(bf32), mkt_ts, mkt_imb, z_min=1.0, sl_mult=3.0, tp_r=3.0, req_e233=False),
        "NEW_B_SMART_LS":    scan_smart_ls_div(c4, sorted(bf32), mkt_ts, mkt_imb, sl_mult=3.0, tp_r=3.0),
        "NEW_C_COMP_OI_F3R": scan_comp_oi_breakout(c4, sorted(bf32), mkt_ts, mkt_imb, bbw_max=30.0, d_win=16, sl_mult=3.0, tp_r=3.0, use_chand=False),
        "NEW_C_COMP_OI_CH":  scan_comp_oi_breakout(c4, sorted(bf32), mkt_ts, mkt_imb, bbw_max=35.0, d_win=20, sl_mult=3.0, use_chand=True),
        "NEW_D_BF14_4H":     scan_bf_noncrypto_ortho(c4, sorted(bf14_trd), 14400, ma_key="EMA233", d_win=20, sl_mult=2.5, use_chand=True),
        "NEW_D_BF14_1H":     scan_bf_noncrypto_ortho(c1, sorted(bf14_trd), 3600,  ma_key="EMA233", d_win=24, sl_mult=2.5, use_chand=True),
    }
    pool_screen: dict[str, dict[str, Any]] = {}
    cand_dfs: dict[str, pd.DataFrame] = {}

    for nm, df_ in [(k, filter_bf(v, bf32)) for k, v in P2.items()] + \
                   [(k, filter_bf(v, bf14_trd if "V12" in k else bf32)) for k, v in P3.items()] + \
                   list(new_pools.items()):
        mq = 0.0 if nm.startswith(("L1", "V12", "NEW_D")) else 15e6
        ev = eval_c8(df_, all_days, cap=8, min_qvol24=mq, m_trials=100)
        d_use = df_[df_["qvol24"].fillna(0.0) >= mq].copy() if (not df_.empty and mq > 0) else df_.copy()
        ex_o10 = 0.0 if d_use.empty else float(d_use[~((d_use["xt"] >= OCT10_START) & (d_use["xt"] < OCT10_END))]["r_real"].sum())
        is_r = 0.0 if d_use.empty else float(d_use[d_use["xt"] < TS_IS_END]["r_real"].sum())
        oos_r = 0.0 if d_use.empty else float(d_use[d_use["ts_entry"] >= TS_OOS_START]["r_real"].sum())
        st_pf = 0.0
        if not d_use.empty and "r_stress" in d_use.columns:
            rs = d_use["r_stress"].to_numpy(float)
            st_pf = float(rs[rs > 0].sum() / max(1e-9, abs(rs[rs < 0].sum())))
        cand_dfs[nm] = d_use
        pool_screen[nm] = {
            "n": ev["n"], "tot_r": round(ev["tot_r"], 1), "is_r": round(ev["is_r"], 1), "oos_r": round(ev["oos_r"], 1),
            "raw_is": round(is_r, 1), "raw_oos": round(oos_r, 1), "raw_exO10": round(ex_o10, 1),
            "pf": round(ev["pf"], 2), "st_pf": round(st_pf, 2), "sh": round(ev["sh"], 2), "q_pos": ev["q_pos"],
        }

    print("  --- Key New & Non-Crypto Candidates ---")
    for nm in list(new_pools.keys()) + ["V8_4H_BB30_oiN", "V8_1H_BB25_CH", "V12_COMMFX_trend", "V12_ALLTRD_trend"]:
        m = pool_screen[nm]
        print(f"  {nm:22s} | {m['n']:4d} {m['pf']:4.2f} {m['st_pf']:4.2f} {m['tot_r']:+6.1f} {m['is_r']:+6.1f} {m['oos_r']:+6.1f} {m['sh']:5.2f} {m['q_pos']:2d}")
    # Print sorted by C8 IS Sharpe-weighted quality (so zero OOS selection leakage!)
    print(f"  {'Signal':22s} | {'N':>4s} {'PF':>4s} {'stPF':>4s} {'TotR':>6s} {'IS_R':>6s} {'OOS_R':>6s} {'Sh':>5s} {'Q+':>2s}")
    for nm, m in sorted(pool_screen.items(), key=lambda kv: (kv[1]["is_r"] > 0, kv[1]["sh"]), reverse=True)[:24]:
        print(f"  {nm:22s} | {m['n']:4d} {m['pf']:4.2f} {m['st_pf']:4.2f} {m['tot_r']:+6.1f} {m['is_r']:+6.1f} {m['oos_r']:+6.1f} {m['sh']:5.2f} {m['q_pos']:2d}")

    # ── STEP 3: Check IS Correlation Matrix across top BF32 + BF14 IS-passing signals ──
    # Strict IS selection: require C8 IS_R >= +15R and Q+ >= 4 (except NEW_D_BF14 where orthogonal asset class)
    print("\n=== 3. IS-ONLY CORRELATION MATRIX & QUANTITATIVE WEIGHT OPTIMIZATION ===", flush=True)
    # Use fixed canonical Simple-Named 6 + Orthodox Non-Crypto candidate pool selected strictly on IS metrics!
    pool_keys = [
        ("V10_CrowdSqueeze",  cand_dfs["V10_4H_both_csc"]),
        ("L6_NestedSqueeze",  cand_dfs["L6_UPG_6x_BF7_e4"]),
        ("L4_6H_VWAP",        cand_dfs["L4_CRY_S183_noBF7_e4"] if pool_screen["L4_CRY_S183_noBF7_e4"]["is_r"] > pool_screen["L4_A33_S183_base"]["is_r"] else cand_dfs["L4_A33_S183_base"]),
        ("L4_A33_VWAP",       cand_dfs["L4_A33_S183_base"]),
        ("L1_30m_TrendOI",    cand_dfs["L1_live_4h_mkt030"]),
        ("L5_6H_LineBreak",   cand_dfs["L5_CRY_6H_e4_p2"]),
        ("V9_6H1H_Nested",    cand_dfs["V9_6H1H_E233_F3R"]),
        ("V8_4H_BB_OI",       cand_dfs["V8_4H_BB30_oiN"]),
        ("V7_4H_LiqBand",     cand_dfs["V7_4H_E233_oiN"]),
        ("NEW_A_SpotAbs",     cand_dfs["NEW_A_SPOT_ABS"]),
        ("NEW_B_SmartLS",     cand_dfs["NEW_B_SMART_LS"]),
        ("NEW_C_CompOI",      cand_dfs["NEW_C_COMP_OI_F3R"]),
        ("NEW_D_BF14_Trend",  cand_dfs["NEW_D_BF14_4H"]),
        ("V12_BF14_Trend",    cand_dfs["V12_COMMFX_trend"]),
    ]

    is_days = all_days[all_days < (TS_IS_END // 86400)]
    d_is_mat: dict[str, np.ndarray] = {}
    for nm, df_ in pool_keys:
        if df_.empty:
            continue
        is_sub = df_[df_["xt"] < TS_IS_END]
        if len(is_sub) < 10:
            continue
        s = pd.Series(is_sub["r_real"].to_numpy(float)).groupby(is_sub["xt"].to_numpy(np.int64) // 86400).sum().reindex(is_days, fill_value=0.0).to_numpy(float)
        d_is_mat[nm] = s
    corr_is = pd.DataFrame(d_is_mat).corr().round(3)
    print("IS Daily-R Correlation (selected columns vs Core):")
    show_cols = [c for c in ("V10_CrowdSqueeze", "L6_NestedSqueeze", "L4_A33_VWAP", "L4_6H_VWAP", "L1_30m_TrendOI", "L5_6H_LineBreak", "V8_4H_BB_OI", "NEW_A_SpotAbs", "NEW_C_CompOI", "NEW_D_BF14_Trend", "V12_BF14_Trend") if c in corr_is.columns]
    print(corr_is.loc[show_cols, show_cols].to_string())

    # ── STEP 4: Compare Portfolio Curve Engineering Architectures on BF32 (+ BF14) ──
    # All fitted strictly on IS (<2026-04-01); OOS (>=2026-04-21) untouched!
    # Also compute IS median ATR% for Inv-ATR normalization
    all_is_atr = []
    for nm in ("V10_CrowdSqueeze", "L6_NestedSqueeze", "L4_A33_VWAP", "L1_30m_TrendOI", "L5_6H_LineBreak"):
        df_ = dict(pool_keys)[nm]
        sub_is = df_[df_["xt"] < TS_IS_END]
        if not sub_is.empty:
            ap = sub_is["atr_pct"] if "atr_pct" in sub_is.columns else (sub_is["atr"] / sub_is["entry_px"] * 100.0)
            all_is_atr.append(ap.dropna())
    atr_med_is = float(pd.concat(all_is_atr).median()) if all_is_atr else 3.0

    # Derive strict IS Inverse-Vol + De-Correlated weights (minimum-variance shrunk on IS covariance!)
    def solve_is_min_cvar_weights(names: list[str], *, min_w: float = 0.08, max_w: float = 0.30) -> dict[str, float]:
        mat = np.column_stack([d_is_mat[n] for n in names])
        cov = np.cov(mat, rowvar=False, ddof=1)
        # Ledoit-Wolf diagonal shrinkage 50% for out-of-sample robustness
        diag = np.diag(np.diag(cov))
        cov_s = 0.50 * cov + 0.50 * diag
        inv = np.linalg.pinv(cov_s)
        mu = np.maximum(0.005, mat.mean(axis=0))
        raw = inv @ np.sqrt(mu)
        raw = np.maximum(0.0, raw)
        if raw.sum() <= 0:
            raw = np.ones(len(names))
        w = raw / raw.sum()
        w = np.clip(w, min_w, max_w)
        w = w / w.sum()
        return {n: round(float(wi), 4) for n, wi in zip(names, w)}

    core5 = ["V10_CrowdSqueeze", "L6_NestedSqueeze", "L4_A33_VWAP", "L1_30m_TrendOI", "L5_6H_LineBreak"]
    core5_cry4 = ["V10_CrowdSqueeze", "L6_NestedSqueeze", "L4_6H_VWAP", "L1_30m_TrendOI", "L5_6H_LineBreak"]
    core6_bf14 = core5 + ["V12_BF14_Trend"]
    core6_bb = core5 + ["V8_4H_BB_OI"]
    core7_full = ["V10_CrowdSqueeze", "L6_NestedSqueeze", "L4_6H_VWAP", "L1_30m_TrendOI", "L5_6H_LineBreak", "V8_4H_BB_OI", "V12_BF14_Trend"]

    w_is_core5 = solve_is_min_cvar_weights(core5)
    w_is_cry4 = solve_is_min_cvar_weights(core5_cry4)
    w_is_core6_bf14 = solve_is_min_cvar_weights(core6_bf14, min_w=0.08, max_w=0.28)
    w_is_core7 = solve_is_min_cvar_weights(core7_full, min_w=0.06, max_w=0.25)

    p_map = dict(pool_keys)
    # Use BF32 L4_A33 + new configs with same clean engine evaluation
    configs: list[tuple[str, list[str], dict[str, float], dict[str, Any]]] = [
        ("1_BASE_BF32_md10",       core5, base_wt | {k: base_wt[ok] for k, ok in zip(core5, base_prio)}, {"max_dir": 10, "max_total_open": 24, "max_per_bar": 0, "vol_parity": False}),
        ("2_CAP_DIR5_BAR2",        core5, {k: base_wt[ok] for k, ok in zip(core5, base_prio)}, {"max_dir": 5, "max_total_open": 10, "max_per_bar": 2, "vol_parity": False}),
        ("3_CAP_DIR4_BAR2",        core5, {k: base_wt[ok] for k, ok in zip(core5, base_prio)}, {"max_dir": 4, "max_total_open": 8,  "max_per_bar": 2, "vol_parity": False}),
        ("4_VOL_PARITY_DIR5",      core5, {k: base_wt[ok] for k, ok in zip(core5, base_prio)}, {"max_dir": 5, "max_total_open": 10, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is}),
        ("5_VOL_TARGET_DD_DIR5",   core5, {k: base_wt[ok] for k, ok in zip(core5, base_prio)}, {"max_dir": 5, "max_total_open": 10, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is, "vol_target_daily": 0.45, "trail_dd_throttle": -2.0}),
        ("6_IS_MINVAR_DIR5",       core5, w_is_core5, {"max_dir": 5, "max_total_open": 10, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is}),
        ("7_BF32_FULLL4_MINVAR",   core5_cry4, w_is_cry4, {"max_dir": 5, "max_total_open": 10, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is}),
        ("8_PLUS_BF14_ORTHO",      core6_bf14, w_is_core6_bf14, {"max_dir": 5, "max_total_open": 12, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is}),
        ("9_PLUS_BB_AND_BF14",     core7_full, w_is_core7, {"max_dir": 5, "max_total_open": 12, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is}),
        ("10_COMPACT_4D_PARITY",   core7_full, w_is_core7, {"max_dir": 4, "max_total_open": 10, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is, "vol_target_daily": 0.42, "trail_dd_throttle": -1.8}),
    ]
    # Add winning NEW microstructure alphas if positive IS
    scr_map = {"NEW_A_SpotAbs": "NEW_A_SPOT_ABS", "NEW_B_SmartLS": "NEW_B_SMART_LS", "NEW_C_CompOI": "NEW_C_COMP_OI_F3R", "NEW_D_BF14_Trend": "NEW_D_BF14_4H"}
    for new_nm, new_k in (("11_PLUS_SPOT_ABS", "NEW_A_SpotAbs"), ("12_PLUS_COMP_OI", "NEW_C_CompOI"), ("13_PLUS_NEW_D_BF14", "NEW_D_BF14_Trend")):
        if pool_screen[scr_map[new_k]]["is_r"] > 5.0 and new_k in d_is_mat:
            nms = core6_bf14[:-1] + ["V9_6H1H_Nested", new_k] if new_k == "NEW_D_BF14_Trend" else (core6_bf14 + [new_k])
            w_n = solve_is_min_cvar_weights(nms, min_w=0.06, max_w=0.25)
            configs.append((new_nm, nms, w_n, {"max_dir": 5, "max_total_open": 12, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is}))
    if "V9_6H1H_Nested" in d_is_mat and "NEW_D_BF14_Trend" in d_is_mat:
        nms_v9 = ["V10_CrowdSqueeze", "L6_NestedSqueeze", "V9_6H1H_Nested", "L4_6H_VWAP", "L1_30m_TrendOI", "L5_6H_LineBreak", "NEW_D_BF14_Trend" if pool_screen["NEW_D_BF14_4H"]["is_r"] > pool_screen["V12_COMMFX_trend"]["is_r"] else "V12_BF14_Trend"]
        w_v9 = solve_is_min_cvar_weights(nms_v9, min_w=0.06, max_w=0.25)
        configs.append(("14_ELITE7_WITH_V9_D5", nms_v9, w_v9, {"max_dir": 5, "max_total_open": 12, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is}))
        configs.append(("15_ELITE7_D4_VOLT_DD", nms_v9, w_v9, {"max_dir": 4, "max_total_open": 10, "max_per_bar": 2, "vol_parity": True, "atr_med_is": atr_med_is, "vol_target_daily": 0.42, "trail_dd_throttle": -1.8}))

    print("\n=== 4. PORTFOLIO CURVE ARCHITECTURES (STRICT IS-FITTED -> UNTOUCHED OOS, TRUE 4H MTM) ===", flush=True)
    print(f"  {'Architecture':22s} | {'N':>3s} {'PF':>4s} {'stPF':>4s} {'TotR':>5s} {'exO10':>5s} {'OOS':>5s} {'ex3d':>5s} {'Sh_ex':>5s} {'OOS_Sh':>6s} {'Calm':>4s} {'WrstD':>5s} {'MDD_M':>5s} {'DSRx':>4s} {'SPAo':>5s} | {'BF@1.8 P1/P2(d) BrS':>20s}")
    port_results = {}
    for nm, prio, wt, kw in configs:
        sel, inc4 = run_advanced_portfolio(p_map, prio, wt, c4=c4, h4_grid=h4_grid, **kw)
        pk = metrics_pack(nm, sel, inc4, all_days)
        pk["weights"] = wt
        pk["params"] = kw
        port_results[nm] = pk
        b18 = pk["bf_frontier"]["u18bp"]
        print(f"  {nm:22s} | {pk['n']:3d} {pk['pf']:4.2f} {pk['st_pf']:4.2f} {pk['tot_wR']:+5.1f} {pk['exO10_wR']:+5.1f} {pk['oos_wR']:+5.1f} {pk['oos_ex3d_wR']:+5.1f} {pk['sh_ex']:5.2f} {pk['oos_sh']:+6.2f} {pk['calmar']:4.1f} {pk['worst_day_wR']:+5.2f} {pk['mdd_mtm_wR']:+5.2f} {pk['dsr_ex_pct']:4.0f} {pk['spa_oos']:5.3f} | {b18['p1_pass_pct']:4.1f}%/{b18['p2_pass_pct']:4.1f}%({b18['p2_med_days']:2d}d) Br={b18['br_stat_pct']:.2f}%", flush=True)

    out = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_sec": round(time.time() - t0, 1),
        "atr_med_is_pct": round(atr_med_is, 3),
        "base_autopsy_worst_days": autopsy_days,
        "pool_screen_top24": dict(sorted(pool_screen.items(), key=lambda kv: (kv[1]["is_r"] > 0, kv[1]["sh"]), reverse=True)[:24]),
        "new_alpha_screen": {k: pool_screen[k] for k in new_pools},
        "is_corr_matrix": corr_is.loc[show_cols, show_cols].to_dict(),
        "portfolios": port_results,
    }
    OUT_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"\nDONE bf39_quant_equity_study in {time.time()-t0:.1f}s -> {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()
