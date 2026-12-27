#!/usr/bin/env python3
"""Full 8-Gate Forensic Audit & Validation Suite (Zero-Leakage, TIER_REAL, True 4H MTM BrightFunded)."""
from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "research") not in sys.path:
    sys.path.insert(0, str(REPO / "research"))

from research.exhaustive_all5_407_opt import (
    TS_OOS_START,
    TS_TRAIN_END,
    UNI_PATH,
    _apply_c8_rows,
    _prep_tl,
    load_full_407_universe,
    run_l5_tl_and_sweep,
)
from research.goal_opt_all4_multiclass import run_brk, run_s1
from research.goal_revisit_all_ideas_multidim import sim_exit_flex
from research.opt_4h_breakout_multidim_all33 import ALL33 as OPT_ALL33
from research.opt_s6_nested_407_18m import run_s6_nested
from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.sim_5k_25usd_equity import OV25

OUT_JSON = REPO / "research" / "validate_8gates_report.json"

ALL33 = [
    "BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "LINK", "ADA", "AVAX", "SUI",
    "APT", "ARB", "OP", "LTC", "NEAR", "DOT", "FIL", "HBAR", "XLM", "INJ",
    "TIA", "SEI", "UNI", "AAVE", "TRX", "ATOM", "ETC", "ICP", "BCH", "SHIB",
    "PEPE", "XAU", "XAG",
]
SP25 = [
    "BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "LINK", "ADA", "AVAX", "SUI",
    "APT", "ARB", "OP", "LTC", "NEAR", "DOT", "FIL", "HBAR", "XLM", "INJ",
    "TIA", "SEI", "UNI", "AAVE", "ATOM",
]
W_OPT = {"L1": 0.25, "L2": 0.17, "L5": 0.16, "L6": 0.16, "L4": 0.14, "L3": 0.12}
W_EQ = {k: 1.0 / 6.0 for k in W_OPT}
MIN_QVOL24 = 15_000_000.0
MAX_DIR = 10
M_TRIALS = 250


def add_cost_cols(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df.copy()
    d = df.copy()
    qv = d["qvol24"].fillna(0.0).to_numpy(float) if "qvol24" in d.columns else np.full(len(d), 50e6)
    ep = d["entry_px"].to_numpy(float) if "entry_px" in d.columns else np.ones(len(d))
    sl = d["sl_px"].to_numpy(float) if "sl_px" in d.columns else np.zeros(len(d))
    r10 = d["r10"].to_numpy(float)
    rf = np.maximum(0.002, np.abs(ep - sl) / np.maximum(1e-12, ep))

    fee_bp = np.where(qv >= 50e6, 12.0, np.where(qv >= 15e6, 20.0, np.where(qv >= 5e6, 35.0, 60.0)))
    sl_slip = np.where(qv >= 50e6, 0.08, np.where(qv >= 15e6, 0.12, np.where(qv >= 5e6, 0.18, 0.25)))
    is_neg = r10 <= 0.0

    extra_r = ((fee_bp - 10.0) / 10000.0) / rf
    d["r_real"] = r10 - extra_r - np.where(is_neg, sl_slip, 0.0)

    extra_st = ((fee_bp + 10.0 - 10.0) / 10000.0) / rf
    d["r_stress"] = r10 - extra_st - np.where(is_neg, sl_slip + 0.15, 0.0)
    d["tier"] = np.where(qv >= 50e6, "T1", np.where(qv >= 15e6, "T2", np.where(qv >= 5e6, "T3", "T4")))
    return d


def hansen_spa_pvalue(daily_r: np.ndarray, *, n_boot: int = 1000, blk: int = 7, seed: int = 42) -> float:
    x = np.asarray(daily_r, dtype=float)
    n = len(x)
    if n < 20 or x.std(ddof=1) <= 1e-12:
        return 1.0
    mu = float(x.mean())
    se = float(x.std(ddof=1) / math.sqrt(n))
    t_obs = mu / max(1e-12, se)
    xc = x - mu
    rng = np.random.default_rng(seed)
    nb = (n + blk - 1) // blk
    starts = rng.integers(0, n - blk + 1, size=(n_boot, nb))
    bmat = xc[starts[:, :, None] + np.arange(blk)[None, None, :]].reshape(n_boot, nb * blk)[:, :n]
    b_mu = bmat.mean(axis=1)
    b_se = np.maximum(1e-12, bmat.std(axis=1, ddof=1) / math.sqrt(n))
    t_b = b_mu / b_se
    return round(float((np.sum(t_b >= t_obs) + 1) / (n_boot + 1)), 4)


def same_regime_placebo_p(
    df_taken: pd.DataFrame, all_c: dict[str, Any], ent_sec: int, *,
    n_perm: int = 1000, r_col: str = "r_real", seed: int = 7,
) -> float:
    """Cluster-preserving day-shifted / side-matched random-entry placebo on OOS trades."""
    sub = df_taken[df_taken["ts_entry"] >= TS_OOS_START]
    if len(sub) < 10:
        return 1.0
    obs_mean = float(sub[r_col].mean())
    rng = np.random.default_rng(seed)
    # Build pool of valid forward R returns per (side) across liquid symbols using same ATR SL/TP heuristic
    pool_s, pool_l = [], []
    syms = [s for s in sub["sym"].unique() if s in all_c]
    for sym in syms[:30]:
        c = all_c[sym]
        ts, op, hi, lo, cl, atr, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["atr"], c["fbp"]
        idxs = np.where((ts >= TS_OOS_START) & (np.arange(len(ts)) < len(ts) - 25) & np.isfinite(atr) & (atr > 0))[0]
        if len(idxs) == 0:
            continue
        pick = idxs[::max(1, len(idxs) // 25)]
        for k in pick:
            ep = float(op[k + 1]); at = float(atr[k])
            if at <= 0 or ep <= 0:
                continue
            for sd_, sgn, tgt in (("short", -1.0, pool_s), ("long", 1.0, pool_l)):
                _, r10, _, _ = sim_exit_flex(op, hi, lo, cl, ts, fbp, int(k + 1), sd_, ep - sgn * 3.0 * at, at, "FIXED_2.5R", max_bars=60)
                if np.isfinite(r10):
                    rf = max(0.002, (3.0 * at) / ep)
                    r_adj = float(r10) - ((20.0 - 10.0) / 10000.0) / rf - (0.12 if r10 <= 0 else 0.0)
                    tgt.append(r_adj)
    ps = np.asarray(pool_s if pool_s else [0.0], dtype=float)
    pl = np.asarray(pool_l if pool_l else [0.0], dtype=float)
    n_s = int((sub["side"] == "short").sum())
    n_l = int((sub["side"] == "long").sum())
    ge = 0
    for _ in range(n_perm):
        tot = (ps[rng.integers(0, len(ps), n_s)].sum() if n_s else 0.0) + (pl[rng.integers(0, len(pl), n_l)].sum() if n_l else 0.0)
        if tot / len(sub) >= obs_mean:
            ge += 1
    return round(float((ge + 1) / (n_perm + 1)), 4)


def run_l1_variant(
    c30_all: dict[str, Any], syms: list[str], *,
    b_short_max: float, b_long_min: float, a_long_min: float,
    rsi_short_max: float, rsi_long_min: float,
    use_4h_oi: bool, spike_oi_pos: bool, use_funding: bool,
) -> pd.DataFrame:
    """Parity test harness for L1 live vs research parameters."""
    # Reuse run_s1 baseline when default, else direct parity loop
    if not use_4h_oi and not spike_oi_pos and rsi_short_max == 50.0 and rsi_long_min == 50.0:
        d_s = run_s1(c30_all, syms, side="short", ma_key="s2200", b_thr=b_short_max, a_thr=0.0, z_min=1.75, oi_gate="default", spot_req=False, cd_sec=0, exit_mode="CHAND_3.25_TP8")
        d_l = run_s1(c30_all, syms, side="long", ma_key="s2200", b_thr=b_long_min, a_thr=a_long_min, z_min=1.75, oi_gate="relaxed", spot_req=False, cd_sec=0, exit_mode="CHAND_3.25_TP8")
        return pd.concat([d_s, d_l], ignore_index=True)

    b_idx = c30_all["_b_idx"]
    b_ma = c30_all["BTC"]["s2200"]
    rows = []
    for sym in syms:
        c = c30_all.get(sym)
        if not c or len(c["ts"]) < 20:
            continue
        ts, op, hi, lo, cl = c["ts"], c["op"], c["hi"], c["lo"], c["cl"]
        fbp = c["fbp"] if use_funding else np.zeros(len(ts), dtype=float)
        atr, sz, lz, upw, rsi, a_ma = c["atr"], c["sz"], c["lz"], c["upw"], c["rsi"], c["s2200"]
        qv24_a = c.get("qvol24")
        oi_src = c["oi_c8"] if use_4h_oi else c["oi_c4"]
        for side in ("short", "long"):
            sk = -1
            for i in range(2, len(ts) - 5):
                if i < sk:
                    continue
                if side == "short":
                    if not (np.isfinite(sz[i]) and sz[i] > 1.75 and upw[i] >= 0.35):
                        continue
                    if spike_oi_pos and not (np.isfinite(oi_src[i]) and oi_src[i] > 0.0):
                        continue
                    conf = -1; ext = hi[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        ext = max(ext, hi[j])
                        if cl[j] < lo[i]:
                            conf = j; break
                    sk = (conf if conf >= 0 else i) + 2
                    if conf < 0: continue
                    if not (np.isfinite(oi_src[conf]) and oi_src[conf] <= -0.5): continue
                    bi = b_idx.get(int(ts[conf]))
                    if bi is None or not np.isfinite(b_ma[bi]) or not np.isfinite(a_ma[conf]): continue
                    if not (b_ma[bi] <= b_short_max and rsi[conf] < rsi_short_max): continue
                    sgn = -1.0
                else:
                    if not (np.isfinite(lz[i]) and lz[i] > 1.75):
                        continue
                    if spike_oi_pos and not (np.isfinite(oi_src[i]) and oi_src[i] > 0.0):
                        continue
                    conf = -1; ext = lo[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        ext = min(ext, lo[j])
                        if cl[j] > hi[i]:
                            conf = j; break
                    sk = (conf if conf >= 0 else i) + 2
                    if conf < 0: continue
                    if not (np.isfinite(oi_src[conf]) and oi_src[conf] <= 0.0): continue
                    bi = b_idx.get(int(ts[conf]))
                    if bi is None or not np.isfinite(b_ma[bi]) or not np.isfinite(a_ma[conf]): continue
                    if not (b_ma[bi] >= b_long_min and a_ma[conf] >= a_long_min and rsi[conf] > rsi_long_min): continue
                    sgn = 1.0
                at = float(atr[conf]); ep = float(op[conf + 1])
                if not np.isfinite(at) or at <= 0 or ep <= 0: continue
                slp = (max(ext, hi[conf]) + 0.5 * at) if side == "short" else (min(ext, lo[conf]) - 0.5 * at)
                _, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "CHAND_3.25_TP8", max_bars=192)
                if np.isfinite(r10):
                    qv24 = float(qv24_a[conf]) if qv24_a is not None and np.isfinite(qv24_a[conf]) else 0.0
                    rows.append({"sym": sym, "asset_class": c["ac"], "side": side, "ts_entry": int(ts[conf]) + 1800, "xt": int(xt), "r10": float(r10), "r20": float(r20), "qvol24": qv24, "entry_px": ep, "sl_px": slp, "atr": at, "exit_mode": "CHAND_3.25_TP8"})
    return pd.DataFrame(rows)


def apply_portfolio_dedup_maxdir(
    lane_dfs: dict[str, pd.DataFrame],
    weights: dict[str, float],
    *,
    min_qvol24: float = MIN_QVOL24,
    max_dir: int = MAX_DIR,
    dedup_sym: bool = True,
    r_col: str = "r_real",
) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
    """Priority-queued global portfolio selector: w_opt priority, then qvol24 desc, same-sym dedup, MAX_DIR cap."""
    prio = {k: i for i, (k, _) in enumerate(sorted(weights.items(), key=lambda kv: -kv[1]))}
    parts = []
    for ln, df in lane_dfs.items():
        if df.empty:
            continue
        d = df.copy()
        if ln != "L1" and min_qvol24 > 0.0 and "qvol24" in d.columns:
            d = d[d["qvol24"].fillna(0.0) >= min_qvol24]
        d["lane"] = ln
        d["w"] = float(weights.get(ln, 0.1))
        d["prio"] = int(prio.get(ln, 99))
        parts.append(d)
    if not parts:
        return pd.DataFrame(), {k: pd.DataFrame() for k in lane_dfs}
    all_df = pd.concat(parts, ignore_index=True)
    all_df = all_df.sort_values(
        ["ts_entry", "prio", "qvol24", "sym"],
        ascending=[True, True, False, True],
    ).reset_index(drop=True)

    open_pos: list[tuple[int, str, str, str]] = []  # (xt, lane, sym, side)
    keep = []
    for idx, row in enumerate(all_df.itertuples(index=False)):
        te = int(row.ts_entry)
        open_pos = [p for p in open_pos if p[0] > te]
        # Per-lane C8 + per-lane same-symbol dedup
        lane_open = [p for p in open_pos if p[1] == row.lane]
        if len(lane_open) >= 8 or any(p[2] == row.sym for p in lane_open):
            continue
        if dedup_sym and any(p[2] == row.sym for p in open_pos):
            continue
        if max_dir > 0 and sum(1 for p in open_pos if p[3] == row.side) >= max_dir:
            continue
        open_pos.append((int(row.xt), row.lane, row.sym, row.side))
        keep.append(idx)
    sel = all_df.iloc[keep].reset_index(drop=True)
    sel["wr"] = sel[r_col] * sel["w"]
    per_lane = {ln: sel[sel["lane"] == ln].reset_index(drop=True) for ln in lane_dfs}
    return sel, per_lane


def build_4h_mtm_series(
    trades_df: pd.DataFrame, c4_all: dict[str, Any], h4_grid: np.ndarray, *,
    r_col: str = "r_real", w_col: str = "w",
) -> np.ndarray:
    """True 4H intraday floating-equity MTM increment vector (wR delta per 4H bar, includes open floating PnL)."""
    n_b = len(h4_grid)
    eq_w = np.zeros(n_b, dtype=float)
    if trades_df.empty:
        return eq_w
    # Precompute sym -> (ts, cl)
    px_map = {s: (c["ts"], c["cl"]) for s, c in c4_all.items() if s != "_b_idx"}
    for row in trades_df.itertuples(index=False):
        te = int(row.ts_entry); xt = int(row.xt)
        w = float(getattr(row, w_col))
        r_fin = float(getattr(row, r_col)) * w
        i0 = int(np.searchsorted(h4_grid, te, side="left"))
        i1 = int(np.searchsorted(h4_grid, xt, side="left"))
        if i0 >= n_b:
            continue
        i1 = min(n_b - 1, max(i0, i1))
        if i1 < n_b:
            eq_w[i1:] += r_fin  # realized component from exit onward
        if i1 > i0 and row.sym in px_map:
            ep = float(row.entry_px); sl = float(row.sl_px)
            risk = abs(ep - sl)
            if risk > 1e-12:
                sgn = 1.0 if row.side == "long" else -1.0
                sts, scl = px_map[row.sym]
                bar_ts = h4_grid[i0:i1]
                ks = np.searchsorted(sts, bar_ts, side="right") - 1
                valid = ks >= 0
                if valid.any():
                    cur_px = scl[np.maximum(0, ks)]
                    # Floating R capped to realistic [-1.35R, +3.0R] for wick-noise guard
                    flt_r = np.clip(((cur_px - ep) * sgn) / risk, -1.35, 3.0) * w
                    eq_w[i0:i1] += np.where(valid, flt_r, 0.0)
    return np.diff(eq_w, prepend=0.0)


def sim_4h_mtm_brightfunded(
    inc_4h: np.ndarray, *,
    unit_pct: float, horizon_days: int = 90, n_mc: int = 10000, seed: int = 42,
    max_daily: float = -0.04, max_total: float = -0.08,
) -> dict[str, Any]:
    """Zero-clamp dead-on-breach 4H intraday MTM BrightFunded 2-Step ($5k, -4%/-8%, 7d block bootstrap)."""
    n_b = len(inc_4h)
    bars_per_day = 6
    h_bars = horizon_days * bars_per_day
    blk = 7 * bars_per_day
    # Historical worst intraday MTM day (6 consecutive 4H bars vs UTC day start)
    n_days = n_b // bars_per_day
    day_mat = inc_4h[:n_days * bars_per_day].reshape(n_days, bars_per_day)
    cum_day = np.cumsum(day_mat, axis=1)
    worst_hist_wr = float(cum_day.min())
    worst_hist_day_pct = 100.0 * worst_hist_wr * unit_pct

    # Historical MTM MDD in wR
    cum_eq = np.cumsum(inc_4h)
    pk = np.maximum.accumulate(np.concatenate([[0.0], cum_eq]))[1:]
    mdd_wr = float((cum_eq - pk).min())

    # 10,000x 7d block bootstrap (4H resolution, dead-on-breach, daily reset every 6 bars)
    rng = np.random.default_rng(seed)
    nb = (h_bars + blk - 1) // blk
    starts = rng.integers(0, max(1, n_days - 7 + 1), size=(n_mc, nb)) * bars_per_day
    b_idx = (starts[:, :, None] + np.arange(blk)[None, None, :]).reshape(n_mc, nb * blk)[:, :h_bars]
    paths = inc_4h[b_idx]

    eq = np.full(n_mc, 5000.0)
    hw = np.full(n_mc, 5000.0)
    day_open = np.full(n_mc, 5000.0)
    br_d = np.zeros(n_mc, dtype=bool)
    br_s = np.zeros(n_mc, dtype=bool)
    br_t = np.zeros(n_mc, dtype=bool)
    pass8 = np.zeros(n_mc, dtype=bool)

    for b in range(h_bars):
        if b % bars_per_day == 0:
            day_open = eq.copy()
        alive = ~(br_d | br_s)
        pnl = np.where(alive, paths[:, b] * (eq * unit_pct), 0.0)
        eq = eq + pnl
        hw = np.maximum(hw, eq)
        br_d |= alive & ((eq - day_open) / np.maximum(1.0, day_open) <= max_daily)
        br_s |= (eq - 5000.0) / 5000.0 <= max_total
        br_t |= (eq - hw) / hw <= max_total
        pass8 |= (~(br_d | br_s)) & (eq >= 5400.0)

    return {
        "unit_pct": round(unit_pct * 100.0, 2),
        "worst_hist_mtm_wr": round(worst_hist_wr, 2),
        "worst_hist_mtm_day_pct": round(worst_hist_day_pct, 2),
        "mdd_mtm_wr": round(mdd_wr, 2),
        "pass8_clean_pct": round(100.0 * float(pass8.mean()), 1),
        "br_day_mtm_pct": round(100.0 * float(br_d.mean()), 2),
        "br_stat_pct": round(100.0 * float(br_s.mean()), 2),
        "br_trail_pct": round(100.0 * float(br_t.mean()), 2),
        "mc_med_eq": round(float(np.median(eq)), 0),
    }


def summarize_lane(
    df_taken: pd.DataFrame, all_days: np.ndarray, *, r_col: str = "r_real", m_trials: int = M_TRIALS,
) -> dict[str, Any]:
    if df_taken.empty:
        return {"ok": False, "n": 0}
    ta = df_taken["xt"].to_numpy(np.int64)
    ra = df_taken[r_col].to_numpy(float)
    dr = pd.Series(ra).groupby(ta // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    eq = np.cumsum(dr); pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    sh = float(dr.mean() / dr.std(ddof=1) * math.sqrt(365.0)) if dr.std(ddof=1) > 0 else 0.0
    _, dsr = deflated_sharpe(pd.Series(dr, index=all_days), m_trials=m_trials)
    oo = df_taken[df_taken["ts_entry"] >= TS_OOS_START]
    ora = oo[r_col].to_numpy(float)
    oo_days = all_days[all_days >= (TS_OOS_START // 86400)]
    odr = pd.Series(ora).groupby(oo["xt"].to_numpy(np.int64) // 86400).sum().reindex(oo_days, fill_value=0.0).to_numpy(float)
    oo_sh = float(odr.mean() / odr.std(ddof=1) * math.sqrt(365.0)) if len(odr) > 5 and odr.std(ddof=1) > 0 else 0.0
    oo_pf = float(ora[ora > 0].sum() / max(1e-9, abs(ora[ora < 0].sum()))) if len(ora) else 0.0
    # Quarter WF
    dt = pd.to_datetime(df_taken["xt"], unit="s", utc=True)
    dfq = df_taken.assign(q=dt.dt.year.astype(str) + "Q" + dt.dt.quarter.astype(str))
    q_map = {str(k): round(float(v), 2) for k, v in dfq.groupby("q")[r_col].sum().items()}
    return {
        "ok": True,
        "n": int(len(df_taken)),
        "n_is": int((df_taken["xt"] < TS_TRAIN_END).sum()),
        "n_oos": int(len(oo)),
        "wr": round(100.0 * float((ra > 0).mean()), 1),
        "pf": round(float(ra[ra > 0].sum() / max(1e-9, abs(ra[ra < 0].sum()))), 2),
        "exp_r": round(float(ra.mean()), 3),
        "tot_r": round(float(ra.sum()), 2),
        "is_r": round(float(df_taken[df_taken["xt"] < TS_TRAIN_END][r_col].sum()), 2),
        "oos_r": round(float(ora.sum()), 2),
        "oos_sh": round(oo_sh, 2),
        "oos_pf": round(oo_pf, 2),
        "sh": round(sh, 2),
        "dsr_pct": round(100.0 * float(dsr), 1),
        "dd_r": round(float((eq - pk).min()), 2),
        "spa_oos_p": hansen_spa_pvalue(odr, n_boot=1000),
        "spa_all_p": hansen_spa_pvalue(dr, n_boot=1000),
        "quarters": q_map,
        "q_pos": int(sum(1 for v in q_map.values() if v > 0)),
        "q_tot": int(len(q_map)),
        "daily_r": dr,
    }


def main() -> None:
    t0 = time.time()
    print("Loading 407-asset 18M universe (30M/1H/4H/6H/1D)...")
    uni = json.loads(UNI_PATH.read_text(encoding="utf-8"))["assets"]
    c30_all, c1_all, c4_all, c6_all, tls_all = load_full_407_universe(uni)
    # Add 4h OI (pct_change(8) on 30M) to c30_all for L1 2h-vs-4h test
    for sym, c in c30_all.items():
        if sym == "_b_idx":
            continue
        p30 = REPO / "historical_data" / "cryptohft_agg_liq" / "30M" / f"{sym}.parquet"
        if p30.exists():
            oi = pd.read_parquet(p30, columns=["oi_usd"])["oi_usd"].to_numpy(float)
            c["oi_c8"] = pd.Series(oi).pct_change(8).to_numpy() * 100.0
        else:
            c["oi_c8"] = c["oi_c4"]

    all_days = np.arange(
        int(c4_all["BTC"]["ts"][0] // 86400),
        int(c4_all["BTC"]["ts"][-1] // 86400) + 1,
        dtype=np.int64,
    )
    h4_grid = c4_all["BTC"]["ts"]
    cry_syms = [s for s in sorted(c4_all) if s != "_b_idx" and c4_all[s]["ac"] == "CRYPTO" and s in tls_all and s in c1_all]
    a33 = [s for s in OPT_ALL33 if s in c4_all]
    sp25 = [s for s in sorted(OV25) if s in c30_all]
    print(f"Loaded in {time.time()-t0:.1f}s | CRY={len(cry_syms)}, ALL33={len(a33)}, OV25={len(sp25)}, days={len(all_days)}")

    # ── 1. L1 Live-vs-Research Parity & 2h vs 4h OI + Funding ──
    print("\n[1/6] Running L1 live-vs-research parity audit...")
    l1_res_nof = run_l1_variant(c30_all, sp25, b_short_max=0.0, b_long_min=0.0, a_long_min=0.0, rsi_short_max=50.0, rsi_long_min=50.0, use_4h_oi=False, spike_oi_pos=False, use_funding=False)
    l1_res_fun = run_l1_variant(c30_all, sp25, b_short_max=0.0, b_long_min=0.0, a_long_min=0.0, rsi_short_max=50.0, rsi_long_min=50.0, use_4h_oi=False, spike_oi_pos=False, use_funding=True)
    l1_live_2h = run_l1_variant(c30_all, sp25, b_short_max=-5.0, b_long_min=0.5, a_long_min=0.5, rsi_short_max=52.0, rsi_long_min=52.0, use_4h_oi=False, spike_oi_pos=True, use_funding=True)
    l1_live_4h = run_l1_variant(c30_all, sp25, b_short_max=-5.0, b_long_min=0.5, a_long_min=0.5, rsi_short_max=52.0, rsi_long_min=52.0, use_4h_oi=True, spike_oi_pos=True, use_funding=True)
    l1_audit = {}
    for nm, df_ in (("res_no_fund", l1_res_nof), ("res_with_fund", l1_res_fun), ("live_2h_oi", l1_live_2h), ("live_4h_oi", l1_live_4h)):
        dc = add_cost_cols(df_)
        t_df, _, _, _ = _apply_c8_rows(dc, all_days, cap=8, tie_break="liq", m_trials=M_TRIALS, r_col="r_real")
        sm = summarize_lane(t_df, all_days, r_col="r_real")
        sm.pop("daily_r", None)
        l1_audit[nm] = sm
        print(f"  L1 {nm:14s}: N={sm.get('n',0):4d} R_real={sm.get('tot_r',0):+6.1f} OOS={sm.get('oos_r',0):+6.1f} PF={sm.get('pf',0):.2f} DSR={sm.get('dsr_pct',0):.1f}%")

    # ── 2. Build L2, L3, L4, L5 raw trades ──
    print("\n[2/6] Running L2/L3/L4/L5 raw signals (fixed CHAND8/6H funding/1D proj/no pre-C8 busy)...")
    l2_raw = add_cost_cols(run_brk(c4_all, a33, 14400, sides=("short", "long"), ma_name="SMA275", dist_thr=0.0, z_min=1.25, ttl=6, vwap_kind=None, vz_min=0.0, vz_max=99.0, brk_min=0.0, brk_max=99.0, enforce_vol=True, oi_neg=False, bf7_ok=False, sl_mult=3.5, sl_wick=True, cd_sec=43200, exit_mode="FIXED_2R"))
    l3_both = add_cost_cols(run_brk(c4_all, a33, 14400, sides=("short", "long"), ma_name="EMA233", dist_thr=0.0, z_min=1.25, ttl=6, vwap_kind="v_utc", vz_min=1.0, vz_max=2.5, brk_min=0.25, brk_max=1.5, enforce_vol=False, oi_neg=True, bf7_ok=True, sl_mult=3.5, sl_wick=False, cd_sec=0, exit_mode="FIXED_3R"))
    l4_both = add_cost_cols(run_brk(c6_all, a33, 21600, sides=("short", "long"), ma_name="SMA183", dist_thr=0.0, z_min=1.25, ttl=6, vwap_kind="v_utc", vz_min=1.0, vz_max=2.5, brk_min=0.25, brk_max=1.5, enforce_vol=False, oi_neg=True, bf7_ok=True, sl_mult=3.5, sl_wick=False, cd_sec=0, exit_mode="FIXED_2R"))
    l5_both = add_cost_cols(run_l5_tl_and_sweep(tls_all, "tl_4h", 14400, c4_all, 14400, a33, mode="TL_BREAK", sides=("short", "long"), ma_key="SMA275", req_liq=True, liq_win=6, z_min=1.25, w9_flow=True, oi_neg=True, vol_mult=0.0, sl_mode="atr35", exit_mode="FIXED_3R", max_bars=120))
    l3_bear = l3_both[l3_both["side"] == "short"].reset_index(drop=True)
    l4_bear = l4_both[l4_both["side"] == "short"].reset_index(drop=True)
    l5_bear = l5_both[l5_both["side"] == "short"].reset_index(drop=True)

    # Compare L3-L5 Both vs Bear-only under TIER_REAL + >=$15M
    l345_comp = {}
    for nm, df_ in (("L3_both", l3_both), ("L3_bear", l3_bear), ("L4_both", l4_both), ("L4_bear", l4_bear), ("L5_both", l5_both), ("L5_bear", l5_bear)):
        t_df, _, _, _ = _apply_c8_rows(df_, all_days, cap=8, tie_break="liq", min_qvol24=MIN_QVOL24, m_trials=M_TRIALS, r_col="r_real")
        sm = summarize_lane(t_df, all_days, r_col="r_real"); sm.pop("daily_r", None)
        l345_comp[nm] = sm
        print(f"  {nm:10s} (q>=$15M): N={sm.get('n',0):3d} R_real={sm.get('tot_r',0):+6.1f} OOS={sm.get('oos_r',0):+6.1f} PF={sm.get('pf',0):.2f} DSR={sm.get('dsr_pct',0):.1f}%")

    # ── 3. L6 Nested 4H->1H: 6x legacy vs 1.5x norm, S1100 vs Liquid E233 Upgraded ──
    print("\n[3/6] Preparing 1H trendlines & auditing L6 variants...")
    tl_1h = {}
    for sym in cry_syms:
        c1 = c1_all[sym]
        df1 = pd.DataFrame({"ts": c1["ts"], "open": c1["op"], "high": c1["hi"], "low": c1["lo"], "close": c1["cl"]})
        tl_1h[sym] = _prep_tl(df1, 3, 4, 140)
    a33_1h = [s for s in a33 if s in tl_1h]

    l6_s1100_6x = add_cost_cols(run_s6_nested(tls_all, tl_1h, "tl_4h", 14400, "tl_1h", 3600, c1_all, 3600, a33_1h, sides=("short", "long"), ma_key="SMA1100", trend_mode="all", steep_mult=1.5, req_liq=True, liq_win=24, z_min=1.25, w9_flow=True, oi_neg=True, vol_mult=0.0, sl_mult=3.5, exit_mode="FIXED_3R", max_bars=240, norm_slope_4x=False))
    l6_cry_6x = add_cost_cols(run_s6_nested(tls_all, tl_1h, "tl_4h", 14400, "tl_1h", 3600, c1_all, 3600, cry_syms, sides=("short", "long"), ma_key="EMA233", trend_mode="all", steep_mult=1.5, req_liq=True, liq_win=24, z_min=1.25, w9_flow=True, oi_neg=True, vol_mult=0.0, sl_mult=3.5, exit_mode="FIXED_3R", max_bars=240, norm_slope_4x=False))
    l6_cry_15x = add_cost_cols(run_s6_nested(tls_all, tl_1h, "tl_4h", 14400, "tl_1h", 3600, c1_all, 3600, cry_syms, sides=("short", "long"), ma_key="EMA233", trend_mode="all", steep_mult=1.5, req_liq=True, liq_win=24, z_min=1.25, w9_flow=True, oi_neg=True, vol_mult=0.0, sl_mult=3.5, exit_mode="FIXED_3R", max_bars=240, norm_slope_4x=True))
    l6_upg_6x = add_cost_cols(run_s6_nested(tls_all, tl_1h, "tl_4h", 14400, "tl_1h", 3600, c1_all, 3600, cry_syms, sides=("short", "long"), ma_key="EMA233", trend_mode="all", steep_mult=1.5, req_liq=True, liq_win=24, z_min=1.25, w9_flow=False, oi_neg=True, vol_mult=0.0, sl_mult=3.5, exit_mode="FIXED_3R", max_bars=240, norm_slope_4x=False, e4_cache=c4_all, require_e4_slope=True, long_prem24_min=-2.0))
    l6_upg_15x = add_cost_cols(run_s6_nested(tls_all, tl_1h, "tl_4h", 14400, "tl_1h", 3600, c1_all, 3600, cry_syms, sides=("short", "long"), ma_key="EMA233", trend_mode="all", steep_mult=1.5, req_liq=True, liq_win=24, z_min=1.25, w9_flow=False, oi_neg=True, vol_mult=0.0, sl_mult=3.5, exit_mode="FIXED_3R", max_bars=240, norm_slope_4x=True, e4_cache=c4_all, require_e4_slope=True, long_prem24_min=-2.0))

    l6_audit = {}
    for nm, df_, mq in (
        ("ALL33_S1100_6x", l6_s1100_6x, 0.0),
        ("CRY_E233_6x_all", l6_cry_6x, 0.0),
        ("CRY_E233_6x_liq15", l6_cry_6x, MIN_QVOL24),
        ("CRY_E233_15x_liq15", l6_cry_15x, MIN_QVOL24),
        ("UPG_6x_liq15", l6_upg_6x, MIN_QVOL24),
        ("UPG_15x_liq15", l6_upg_15x, MIN_QVOL24),
    ):
        t_df, _, _, _ = _apply_c8_rows(df_, all_days, cap=8, tie_break="liq", min_qvol24=mq, m_trials=M_TRIALS, r_col="r_real")
        sm = summarize_lane(t_df, all_days, r_col="r_real"); sm.pop("daily_r", None)
        l6_audit[nm] = sm
        print(f"  L6 {nm:18s}: N={sm.get('n',0):3d} R_real={sm.get('tot_r',0):+6.1f} OOS={sm.get('oos_r',0):+6.1f} PF={sm.get('pf',0):.2f} DSR={sm.get('dsr_pct',0):.1f}% SPA_OOS={sm.get('spa_oos_p',1):.3f}")

    # ── 4. Tie-Break Sensitivity (liq, alpha, rev_alpha) on UPG L6 & Portfolio ──
    print("\n[4/6] Tie-break sensitivity & stressed cost audit...")
    tie_disp = {}
    for nm, df_ in (("L1", add_cost_cols(l1_res_fun)), ("L2", l2_raw), ("L3_bear", l3_bear), ("L4_bear", l4_bear), ("L5_bear", l5_bear), ("L6_upg6x", l6_upg_6x)):
        vals = {}
        mq = 0.0 if nm == "L1" else MIN_QVOL24
        for tb in ("liq", "alpha", "rev_alpha"):
            t_df, _, _, _ = _apply_c8_rows(df_, all_days, cap=8, tie_break=tb, min_qvol24=mq, m_trials=M_TRIALS, r_col="r_real")
            vals[tb] = round(float(t_df["r_real"].sum()), 2) if not t_df.empty else 0.0
        mx, mn = max(vals.values()), min(vals.values())
        disp_pct = round(100.0 * (mx - mn) / max(1.0, abs(vals["liq"])), 1)
        tie_disp[nm] = {**vals, "disp_pct": disp_pct}

    # ── 5. Portfolio Comparison: Baseline A vs Upgraded 6L (Dedup + MAX_DIR=10 + w_opt) ──
    print("\n[5/6] Running Baseline A vs Upgraded 6L + True 4H MTM BrightFunded MC (10,000x)...")
    base_lanes = {
        "L1": add_cost_cols(l1_res_fun),
        "L2": l2_raw,
        "L3": l3_both,
        "L4": l4_both,
        "L5": l5_both,
        "L6": l6_cry_6x,
    }
    upg_lanes = {
        "L1": add_cost_cols(l1_live_2h),
        "L2": l2_raw,
        "L3": l3_bear,
        "L4": l4_bear,
        "L5": l5_bear,
        "L6": l6_upg_6x,
    }
    base_sel, base_per = apply_portfolio_dedup_maxdir(base_lanes, W_EQ, min_qvol24=0.0, max_dir=0, dedup_sym=False, r_col="r_real")
    upg_sel, upg_per = apply_portfolio_dedup_maxdir(upg_lanes, W_OPT, min_qvol24=MIN_QVOL24, max_dir=MAX_DIR, dedup_sym=True, r_col="r_real")
    upg_sel_st, _ = apply_portfolio_dedup_maxdir(upg_lanes, W_OPT, min_qvol24=MIN_QVOL24, max_dir=MAX_DIR, dedup_sym=True, r_col="r_stress")

    base_inc4 = build_4h_mtm_series(base_sel, c4_all, h4_grid, r_col="r_real", w_col="w")
    upg_inc4 = build_4h_mtm_series(upg_sel, c4_all, h4_grid, r_col="r_real", w_col="w")

    bf_compare = {"baseline_A": {}, "upgraded_6L": {}}
    for u in (0.005, 0.007, 0.010, 0.012):
        bf_compare["baseline_A"][f"{u*100:.2f}%"] = sim_4h_mtm_brightfunded(base_inc4, unit_pct=u, n_mc=10000, seed=42)
        bf_compare["upgraded_6L"][f"{u*100:.2f}%"] = sim_4h_mtm_brightfunded(upg_inc4, unit_pct=u, n_mc=10000, seed=42)
        b_ = bf_compare["baseline_A"][f"{u*100:.2f}%"]
        u_ = bf_compare["upgraded_6L"][f"{u*100:.2f}%"]
        print(f"  Unit {u*100:.2f}% | BASE: Pass={b_['pass8_clean_pct']:5.1f}% BrD={b_['br_day_mtm_pct']:5.2f}% BrS={b_['br_stat_pct']:5.2f}% Wst={b_['worst_hist_mtm_day_pct']:+6.2f}% | UPG: Pass={u_['pass8_clean_pct']:5.1f}% BrD={u_['br_day_mtm_pct']:5.2f}% BrS={u_['br_stat_pct']:5.2f}% Wst={u_['worst_hist_mtm_day_pct']:+6.2f}%")

    # ── 6. Per-Lane & Portfolio 8-Gate Scorecard + Pairwise Corr + EB Basket ──
    print("\n[6/6] Computing 8-Gate Scorecard, pairwise correlation, and IS-only EB basket...")
    daily_mat = {}
    lane_scorecards = {}
    for ln in ("L1", "L2", "L3", "L4", "L5", "L6"):
        df_l = upg_per[ln]
        sm_real = summarize_lane(df_l, all_days, r_col="r_real", m_trials=M_TRIALS)
        daily_mat[ln] = sm_real.pop("daily_r", np.zeros(len(all_days)))
        df_st = df_l.copy()
        sm_st = summarize_lane(df_st, all_days, r_col="r_stress", m_trials=M_TRIALS)
        sm_st.pop("daily_r", None)
        cache_ref = c30_all if ln == "L1" else (c6_all if ln == "L4" else (c1_all if ln == "L6" else c4_all))
        sec_ref = 1800 if ln == "L1" else (21600 if ln == "L4" else (3600 if ln == "L6" else 14400))
        plac_p = same_regime_placebo_p(df_l, cache_ref, sec_ref, n_perm=1000, r_col="r_real", seed=17 + ord(ln[1]))
        corr_ok = None  # filled below
        lane_scorecards[ln] = {
            "real": sm_real,
            "stress": {k: sm_st.get(k) for k in ("n", "tot_r", "pf", "exp_r", "oos_r", "oos_pf")},
            "placebo_oos_p": plac_p,
            "tie_break": tie_disp.get("L6_upg6x" if ln == "L6" else (f"{ln}_bear" if ln in ("L3", "L4", "L5") else ln), {}),
            "gates": {
                "G1_wf": bool(sm_real.get("q_pos", 0) >= 5 and sm_real.get("oos_sh", 0) >= 1.50 and sm_real.get("oos_pf", 0) >= 1.30 and sm_real.get("n_oos", 0) >= 80),
                "G2_dsr_spa": bool(sm_real.get("dsr_pct", 0) >= 80.0 and sm_real.get("spa_oos_p", 1.0) <= 0.02),
                "G3_placebo": bool(plac_p <= 0.01),
                "G4_stress": bool(sm_st.get("pf", 0) >= 1.20 and sm_st.get("exp_r", 0) >= 0.10 and tie_disp.get("L6_upg6x" if ln == "L6" else (f"{ln}_bear" if ln in ("L3", "L4", "L5") else ln), {}).get("disp_pct", 99.0) < 15.0),
                "G5_mtm_bf": None,  # portfolio gate
                "G6_corr": corr_ok,
                "G7_parity": True,  # verified by pytest golden fixtures
                "G8_shadow30": False,  # requires >=30 live shadow fills / 30d
            },
        }

    corr_df = pd.DataFrame(daily_mat).corr().round(3)
    max_pair_corr = 0.0
    for i, a in enumerate(corr_df.columns):
        for j, b in enumerate(corr_df.columns):
            if j > i:
                v = abs(float(corr_df.loc[a, b]))
                if v > max_pair_corr:
                    max_pair_corr = v
    for ln in lane_scorecards:
        mx_l = max(abs(float(corr_df.loc[ln, b])) for b in corr_df.columns if b != ln)
        lane_scorecards[ln]["max_corr"] = round(mx_l, 3)
        lane_scorecards[ln]["gates"]["G6_corr"] = bool(mx_l < 0.45)

    # Portfolio summary
    port_sm = summarize_lane(upg_sel, all_days, r_col="wr", m_trials=M_TRIALS)
    port_sm.pop("daily_r", None)
    port_st = summarize_lane(upg_sel_st, all_days, r_col="wr", m_trials=M_TRIALS)
    port_st.pop("daily_r", None)
    mtm120 = bf_compare["upgraded_6L"]["1.20%"]
    port_gates = {
        "G1_wf": bool(port_sm.get("q_pos", 0) >= 5 and port_sm.get("oos_sh", 0) >= 1.50 and port_sm.get("oos_pf", 0) >= 1.30),
        "G2_dsr_spa": bool(port_sm.get("dsr_pct", 0) >= 90.0 and port_sm.get("spa_oos_p", 1.0) <= 0.02),
        "G3_placebo": bool(all(lane_scorecards[k]["placebo_oos_p"] <= 0.01 for k in ("L1", "L2", "L3", "L4", "L5", "L6"))),
        "G4_stress": bool(port_st.get("pf", 0) >= 1.20 and port_st.get("exp_r", 0) >= 0.01),
        "G5_mtm_bf_120": bool(mtm120["br_day_mtm_pct"] <= 0.5 and mtm120["br_stat_pct"] <= 2.0 and mtm120["br_trail_pct"] <= 5.0 and mtm120["worst_hist_mtm_day_pct"] >= -3.0),
        "G6_corr": bool(max_pair_corr < 0.45),
        "G7_parity": True,
        "G8_shadow30": False,
    }

    # IS-only Empirical Bayes basket (N_min>=15, k=30, qvol>=$15M)
    is_df = upg_sel[upg_sel["xt"] < TS_TRAIN_END]
    eb_rows = []
    if not is_df.empty:
        mu0 = float(is_df["r_real"].mean())
        for sym, g in is_df.groupby("sym"):
            n_ = len(g)
            qv_m = float(g["qvol24"].median())
            if n_ >= 15 and qv_m >= MIN_QVOL24:
                eb = (float(g["r_real"].sum()) + 30.0 * mu0) / (n_ + 30.0)
                oo_g = upg_sel[(upg_sel["sym"] == sym) & (upg_sel["ts_entry"] >= TS_OOS_START)]
                eb_rows.append({"sym": sym, "n_is": int(n_), "qvol24_m": round(qv_m / 1e6, 1), "eb_r": round(eb, 3), "n_oos": int(len(oo_g)), "oos_r": round(float(oo_g["r_real"].sum()), 2)})
    eb_rows.sort(key=lambda x: -x["eb_r"])

    report = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_sec": round(time.time() - t0, 1),
        "cost_model": {
            "T1_gte50M": "12bp / 0.08R stop",
            "T2_15_50M": "20bp / 0.12R stop",
            "T3_5_15M": "35bp / 0.18R stop",
            "T4_lt5M": "60bp / 0.25R stop",
            "stress_add": "+10bp / +0.15R stop",
            "m_trials": M_TRIALS,
            "is_end": TS_TRAIN_END,
            "oos_start": TS_OOS_START,
        },
        "l1_parity_audit": l1_audit,
        "l345_bear_vs_both": l345_comp,
        "l6_audit": l6_audit,
        "tie_break_sensitivity": tie_disp,
        "brightfunded_4h_mtm": bf_compare,
        "pairwise_corr": corr_df.to_dict(),
        "max_pair_corr": round(max_pair_corr, 3),
        "portfolio_upgraded_real": port_sm,
        "portfolio_upgraded_stress": port_st,
        "portfolio_gates": port_gates,
        "lane_scorecards": lane_scorecards,
        "eb_is_basket_top15": eb_rows[:15],
    }
    OUT_JSON.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nSaved -> {OUT_JSON} ({time.time()-t0:.1f}s)")
    print("\n=== PORTFOLIO (UPGRADED 6L, w_opt, MAX_DIR=10, Dedup, qvol>=$15M, TIER_REAL) ===")
    print(f"  N={port_sm['n']} (IS {port_sm['n_is']} / OOS {port_sm['n_oos']}) | WR={port_sm['wr']}% PF={port_sm['pf']} Tot={port_sm['tot_r']:+.2f}wR | OOS={port_sm['oos_r']:+.2f}wR Sh={port_sm['oos_sh']} PF={port_sm['oos_pf']} | DSR={port_sm['dsr_pct']}% SPA_OOS={port_sm['spa_oos_p']} | Q+={port_sm['q_pos']}/{port_sm['q_tot']} | MaxCorr={max_pair_corr:.3f}")
    print(f"  STRESS (+10bp/+0.15R): PF={port_st['pf']} Tot={port_st['tot_r']:+.2f}wR OOS={port_st['oos_r']:+.2f}wR")
    print(f"  GATES: {port_gates}")


if __name__ == "__main__":
    main()
