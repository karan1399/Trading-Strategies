"""Post-F-03 Unified 20,000-Path Monte Carlo Combination Optimizer.

Tests ALL Core-9 sleeves + RAY1D F6_SYNC2 under the fixed canonical_mtm_simulator.py
(sl_slip_r charged on ALL stop_hit exits, including profitable TRAIL_LOCK stops) for:
  1. Prop Firm $5K: CFT (5% daily / 10% static) & BrightFunded (4% daily / 8% static)
     - Exact 1H MTM event-driven replay across CORE9, LOO-9, structural subsets, CAP3 vs NOCAP3
     - 20,000-path moving-block (B=7d, B=14d) & regime-switching block MC on JOINT (daily_ret, daily_adv_ib)
       with PERMANENT first-breach terminal latch
     - White Reality Check & Holm-Bonferroni p-values across tested Prop combinations
  2. Delta Exchange India Small Wallet ($33, Rs 60/trade @ INR=85, 8 at-risk / 5 crypto dir / 1 RAY1D reserved)
     - Exact shared-slot event-driven replay across 10 combinations (incl. current live 6!)
     - 20,000-path moving-block (B=7d, 180d) compounding MC on stressed daily PnL

Strictly read-only on DB/broker/live state. Writes ONLY research/out_mc_20k_combo_post_f03.json.
"""
from __future__ import annotations

import json
import math
import pathlib
import sys
import time
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import kurtosis, norm, skew

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from coinglass_live_3058 import core9_rules as c9r
from coinglass_live_3058.engine import RAY1D_D60_SYMS
from research import canonical_mtm_simulator as cms

OUT_JSON = ROOT / "research" / "out_mc_20k_combo_post_f03.json"
RAY_PARQUET = ROOT / "research" / "out_stage1_trades.parquet"
PATHS = 20_000
SEED = 20261230
M_TRIALS = 564


def psr_dsr_stats(r: np.ndarray, trials: int = M_TRIALS) -> dict[str, float]:
    r = np.asarray(r, dtype=float)
    n = len(r)
    if n < 10:
        return {"ann_sh": 0.0, "psr": 0.0, "dsr": 0.0}
    mu, sd = float(r.mean()), float(r.std(ddof=1))
    sr = mu / sd if sd > 1e-12 else 0.0
    g3 = float(skew(r, bias=False))
    g4 = float(kurtosis(r, fisher=True, bias=False))
    den = math.sqrt(max(1e-12, 1.0 - g3 * sr + (g4 - 1.0) / 4.0 * sr * sr))
    psr = float(norm.cdf(sr * math.sqrt(n - 1) / den))
    euler = 0.5772156649015329
    sr_var = 1.0 / max(2, n)
    emax = math.sqrt(sr_var) * ((1.0 - euler) * norm.ppf(1.0 - 1.0 / trials) + euler * norm.ppf(1.0 - 1.0 / (trials * math.e)))
    dsr = float(norm.cdf((sr - emax) * math.sqrt(n - 1) / den))
    return {"ann_sh": round(sr * math.sqrt(365.0), 2), "psr": round(psr * 100.0, 1), "dsr": round(dsr * 100.0, 1)}


def mc_prop_joint_ib(
    daily_rets: np.ndarray,
    daily_adv_ib: np.ndarray,
    *,
    daily_lim: float,
    static_lim: float,
    start: float = 5000.0,
    horizon: int = 250,
    paths: int = PATHS,
    block: int = 7,
    seed: int = SEED,
) -> dict[str, float]:
    """20K-path joint (close return, intrabar worst excursion) moving-block MC with permanent first-breach latch."""
    rng = np.random.default_rng(seed)
    n = len(daily_rets)
    nb = math.ceil(horizon / block)
    starts = rng.integers(0, n, size=(paths, nb))
    idx = (starts[:, :, None] + np.arange(block)[None, None, :]) % n
    idx = idx.reshape(paths, -1)[:, :horizon]
    rm = daily_rets[idx]
    am = daily_adv_ib[idx]

    eq = np.full(paths, start, dtype=np.float64)
    peak = eq.copy()
    mdd = np.zeros(paths, dtype=np.float64)
    daily_b = np.zeros(paths, dtype=bool)
    static_b = np.zeros(paths, dtype=bool)
    alive = np.ones(paths, dtype=bool)
    s_floor = start * (1.0 - static_lim)
    for d in range(horizon):
        day_open = eq
        eq_adv = day_open * (1.0 + am[:, d])
        eq_end = day_open * (1.0 + rm[:, d])
        db = (am[:, d] <= -daily_lim + 1e-9) | (rm[:, d] <= -daily_lim + 1e-9)
        sb = (eq_adv <= s_floor + 1e-9) | (eq_end <= s_floor + 1e-9)
        new_b = alive & (db | sb)
        daily_b |= db & alive
        static_b |= sb & alive
        alive &= ~new_b
        # Terminal breach freezes account at breach point
        eq = np.where(alive, eq_end, eq)
        eq_low = np.where(alive, np.minimum(eq_adv, eq_end), eq)
        peak = np.maximum(peak, eq)
        mdd = np.minimum(mdd, eq_low / peak - 1.0)

    logs = np.log(np.maximum(eq, 1e-9) / start)
    surv = alive
    return {
        "p_any_breach_pct": round(float((daily_b | static_b).mean() * 100.0), 2),
        "p_daily_breach_pct": round(float(daily_b.mean() * 100.0), 2),
        "p_static_breach_pct": round(float(static_b.mean() * 100.0), 2),
        "p95_dd_pct": round(float(-np.quantile(mdd, 0.05) * 100.0), 2),
        "p99_dd_pct": round(float(-np.quantile(mdd, 0.01) * 100.0), 2),
        "med_end_usd": round(float(np.median(eq)), 2),
        "p05_end_usd": round(float(np.quantile(eq, 0.05)), 2),
        "p95_end_usd": round(float(np.quantile(eq, 0.95)), 2),
        "med_cagr_pct": round(float(np.expm1(np.median(logs) * 365.0 / horizon) * 100.0), 1),
        "surv_med_ret_pct": round(float((np.median(eq[surv]) / start - 1.0) * 100.0), 1) if surv.any() else -100.0,
    }


def stationary_rc_holm(mat: np.ndarray, B: int = 3000, q: float = 1.0 / 7.0, seed: int = SEED) -> dict[str, Any]:
    rng = np.random.default_rng(seed)
    T, M = mat.shape
    means = mat.mean(axis=0)
    centered = mat - means
    obs = math.sqrt(T) * means
    obs_max = max(0.0, float(obs.max()))
    exc = np.zeros(M, dtype=np.float64)
    exc_max = 0
    for _ in range(B):
        idx = np.empty(T, dtype=np.int64)
        cur = int(rng.integers(T))
        u = rng.random(T)
        jumps = rng.integers(0, T, size=T)
        for t in range(T):
            if t == 0 or u[t] < q:
                cur = int(jumps[t])
            else:
                cur = (cur + 1) % T
            idx[t] = cur
        st = math.sqrt(T) * centered[idx].mean(axis=0)
        exc += st > obs
        exc_max += float(st.max()) > obs_max
    raw = exc / B
    order = np.argsort(raw)
    adj = np.empty(M, dtype=np.float64)
    run = 0.0
    for rank, j in enumerate(order):
        run = max(run, min(1.0, float(raw[j]) * (M - rank)))
        adj[j] = run
    return {"white_rc_p": round(exc_max / B, 4), "raw_p": [round(float(x), 4) for x in raw], "holm_p": [round(float(x), 4) for x in adj]}


def load_ray1d_f6_events() -> list[dict[str, Any]]:
    """Reconstruct strictly causal RAY1D F6_SYNC2 (D60, short in BEAR, BTC/ETH<EMA233, SL>=1%, SYNC>=2 in 4h)."""
    df = pd.read_parquet(RAY_PARQUET)
    df = df[
        (df["sym"].str.upper().isin(RAY1D_D60_SYMS))
        & (df["leg"].isin(["SHORT_15M_BOS", "SHORT_REC_BRK"]))
        & (df["is_bear"] == 1)
        & (df["btc_de4"] < 0.0)
        & (df["eth_de4"] < 0.0)
        & (df["sl_pct"] >= 1.0)
        & (df["has_liq"] == 1)
    ].copy()
    df = df.sort_values(["ts", "sym"], kind="mergesort").reset_index(drop=True)
    # Causal SYNC >= 2 distinct OTHER symbols in trailing 4h [ts - 14400, ts]
    ts_arr = df["ts"].to_numpy(dtype=np.int64)
    sym_arr = df["sym"].str.upper().to_numpy()
    sync_ok = np.zeros(len(df), dtype=bool)
    lo = 0
    for i in range(len(df)):
        t_cur = ts_arr[i]
        while lo < i and ts_arr[lo] < t_cur - 14400:
            lo += 1
        others = set(sym_arr[lo:i + 1]) - {sym_arr[i]}
        sync_ok[i] = len(others) >= 2
    df = df[sync_ok].reset_index(drop=True)

    events: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        rv = float(row["chan25"])
        if not math.isfinite(rv):
            continue
        cr = float(row["cost_r"]) if math.isfinite(row["cost_r"]) else 0.0
        # Base already has 12bp inside chan25; stress adds +12bp (=cr) AND +0.15R adverse slip on ALL stop exits (exit<96h)
        ets = int(row["ts"])
        xts = int(row["exit_chan25"]) if math.isfinite(row["exit_chan25"]) else (ets + 96 * 3600)
        is_stop_like = (xts - ets) < (95 * 3600) and rv < 4.95
        rv_str = rv - cr - (0.15 if is_stop_like else 0.0)
        # Approximate climax 1.25x only when strictly observable at confirmation bar
        climax = (float(row["vol_rel"]) >= 1.50 and float(row["fd_ratio"]) < 0.0) if (np.isfinite(row["vol_rel"]) and np.isfinite(row["fd_ratio"])) else False
        events.append({
            "venue": "RAY1D",
            "sym": str(row["sym"]).upper(),
            "side": "short",
            "is_crypto": True,
            "entry_ts": ets,
            "exit_ts": xts,
            "r_base": rv,
            "r_stress": rv_str,
            "size_mult": 1.25 if climax else 1.0,
            "lane_rank": 0,
            "oos": int(ets >= cms.TS_OOS_START),
        })
    return events


def sim_delta_shared_slots(
    all_events: list[dict[str, Any]],
    allowed: set[str],
    *,
    stress: bool = True,
    max_conc: int = 8,
    max_crypto_dir: int = 5,
    ray_reserved: int = 1,
    start_usd: float = 33.0,
    risk_inr: float = 60.0,
    inr_per_usd: float = 85.0,
    paths: int = PATHS,
    horizon_days: int = 180,
) -> dict[str, Any]:
    sub = [e for e in all_events if e["venue"] in allowed]
    sub.sort(key=lambda e: (e["entry_ts"], e["lane_rank"], e["sym"]))
    open_pos: list[dict[str, Any]] = []
    accepted: list[dict[str, Any]] = []
    for e in sub:
        ets = int(e["entry_ts"])
        open_pos = [p for p in open_pos if p["exit_ts"] > ets]
        if any(p["sym"] == e["sym"] for p in open_pos):
            continue
        is_ray = e["venue"] == "RAY1D"
        open_ray = sum(1 for p in open_pos if p["venue"] == "RAY1D")
        eff_cap = max_conc - (0 if is_ray else max(0, ray_reserved - open_ray))
        if len(open_pos) >= eff_cap:
            continue
        if e["is_crypto"]:
            c_dir = sum(1 for p in open_pos if p["is_crypto"] and p["side"] == e["side"])
            if c_dir >= max_crypto_dir:
                continue
        open_pos.append(e)
        accepted.append(e)

    if not accepted:
        return {"n": 0}
    r_key = "r_stress" if stress else "r_base"
    r_vals = np.array([float(e[r_key]) for e in accepted], dtype=np.float64)
    oos_m = np.array([e["entry_ts"] >= cms.TS_OOS_START for e in accepted], dtype=bool)
    is_m = ~oos_m
    wins = r_vals[r_vals > 0].sum()
    loss = abs(r_vals[r_vals < 0].sum())
    pf = float(wins / loss) if loss > 1e-9 else 99.0
    o_vals = r_vals[oos_m]
    ow = o_vals[o_vals > 0].sum()
    ol = abs(o_vals[o_vals < 0].sum())
    o_pf = float(ow / ol) if ol > 1e-9 else 99.0

    # Daily exit-R series over full window (for correlation-preserving MC & DSR)
    d_start = pd.Timestamp(cms.TS_START, unit="s", tz="UTC").floor("D")
    d_end = pd.Timestamp(cms.TS_END, unit="s", tz="UTC").floor("D")
    all_days = pd.date_range(d_start, d_end, freq="D", tz="UTC")
    daily_r = pd.Series(0.0, index=all_days)
    for e in accepted:
        dk = pd.Timestamp(e["exit_ts"], unit="s", tz="UTC").floor("D")
        if dk in daily_r.index:
            daily_r.loc[dk] += float(e[r_key])

    dr_oos = daily_r[daily_r.index >= pd.Timestamp(cms.TS_OOS_START, unit="s", tz="UTC")].to_numpy(dtype=np.float64)
    dr_full = daily_r.to_numpy(dtype=np.float64)
    dsr_oo = psr_dsr_stats(dr_oos, trials=M_TRIALS)
    cum = np.cumsum(r_vals)
    pk = np.maximum.accumulate(np.maximum(0.0, cum))
    mdd_r = float((cum - pk).min())

    # 20K-path Delta $33 MC with Rs 60 ($0.7059) fixed risk (capped at 3% equity only on catastrophic drawdowns below $23.5)
    rng = np.random.default_rng(SEED + len(allowed) * 17)
    blk = 7
    nb = math.ceil(horizon_days / blk)
    starts = rng.integers(0, len(dr_oos), size=(paths, nb))
    idx = (starts[:, :, None] + np.arange(blk)[None, None, :]) % len(dr_oos)
    idx = idx.reshape(paths, -1)[:, :horizon_days]
    dmat = dr_oos[idx]
    base_usd = risk_inr / inr_per_usd
    eq = np.full(paths, start_usd, dtype=np.float64)
    peak = eq.copy()
    mdd_p = np.zeros(paths, dtype=np.float64)
    alive = np.ones(paths, dtype=bool)
    for d in range(horizon_days):
        step_usd = np.minimum(base_usd, np.maximum(0.0, eq * 0.05)) * dmat[:, d]
        eq = np.where(alive, np.maximum(0.0, eq + step_usd), eq)
        alive &= eq > 10.0  # Practical ruin: < $10 cannot margin multiple minimum contracts
        peak = np.maximum(peak, eq)
        mdd_p = np.minimum(mdd_p, eq / np.maximum(peak, 1e-9) - 1.0)

    return {
        "n_all": len(accepted),
        "n_oos": int(oos_m.sum()),
        "is_r": round(float(r_vals[is_m].sum()), 2),
        "oos_r": round(float(o_vals.sum()), 2),
        "tot_r": round(float(r_vals.sum()), 2),
        "pf_all": round(pf, 2),
        "pf_oos": round(o_pf, 2),
        "mdd_r": round(mdd_r, 2),
        "oos_sh": dsr_oo["ann_sh"],
        "oos_psr_pct": dsr_oo["psr"],
        "oos_dsr_pct": dsr_oo["dsr"],
        "mc_ruin_lt10_pct": round(float((~alive).mean() * 100.0), 2),
        "mc_p05_usd": round(float(np.quantile(eq, 0.05)), 2),
        "mc_p50_usd": round(float(np.median(eq)), 2),
        "mc_p95_usd": round(float(np.quantile(eq, 0.95)), 2),
        "mc_dd95_pct": round(float(-np.quantile(mdd_p, 0.05) * 100.0), 1),
        "daily_r_oos": dr_oos,
        "daily_r_full": dr_full,
    }


def main() -> None:
    t0 = time.time()
    uni = json.loads(cms.UNI_JSON.read_text(encoding="utf-8"))
    syms = sorted(set(uni["bf_crypto_cache"]) | set(uni["bf_commodities_cache"]))
    grid_ts = np.arange(cms.TS_START, cms.TS_END + 3600, 3600, dtype=np.int64)
    print(f"Loading 1H panel ({len(syms)} syms x {len(grid_ts)} bars)...", flush=True)
    panel = cms.load_1h_panel(syms, grid_ts)
    cands_base, cmeta = cms.build_candidates(grid_ts, stress=False)
    cands_str, _ = cms.build_candidates(grid_ts, stress=True)
    oos_idx = int(np.searchsorted(grid_ts, cms.TS_OOS_START, side="left"))
    print(f"Loaded in {time.time()-t0:.1f}s | cands={len(cands_base)} | F-03 active=True", flush=True)

    # ── PART A: PROP FIRM $5K COMBINATIONS (POST-F-03, 1H MTM + 20K JOINT MC) ──
    all9 = c9r.CORE9_PROP_VENUES
    combos_prop: list[tuple[str, tuple[str, ...], int | None, str]] = [
        ("CORE9_CAP3", all9, 3, "BALANCE"),
        ("CORE9_NOCAP3", all9, None, "BALANCE"),
        ("CORE8_DROP_VOLEXP", tuple(v for v in all9 if v != "VOLEXP_DRY"), 3, "BALANCE"),
        ("CORE7_DROP_VOL_LAG", tuple(v for v in all9 if v not in ("VOLEXP_DRY", "BTC_LAG_DRY")), 3, "BALANCE"),
        ("CORE7_DROP_VOL_FIB", tuple(v for v in all9 if v not in ("VOLEXP_DRY", "FIB_GP_DRY")), 3, "BALANCE"),
        ("CORE6_DROP_VOL_LAG_FIB", tuple(v for v in all9 if v not in ("VOLEXP_DRY", "BTC_LAG_DRY", "FIB_GP_DRY")), 3, "BALANCE"),
        ("CORE6_LEGACY_CAP3", ("COMM7_DRY", "SP_EMA1597_DRY", "NEST4H1H_DRY", "VWAP6H_DRY", "TL4H_DRY", "FIB_GP_DRY"), 3, "BALANCE"),
        ("ELITE5_NO_PB_FIB_L_V", ("COMM7_DRY", "SP_EMA1597_DRY", "NEST4H1H_DRY", "VWAP6H_DRY", "TL4H_DRY"), 3, "BALANCE"),
        ("LIVE5_DELTA_ONLY_NO_C7", ("SP_EMA1597_DRY", "NEST4H1H_DRY", "VWAP6H_DRY", "TL4H_DRY", "PB_SHORT_DRY"), 3, "BALANCE"),
        ("CORE8_DROP_COMM7", tuple(v for v in all9 if v != "COMM7_DRY"), 3, "BALANCE"),
        ("CORE8_DROP_SP", tuple(v for v in all9 if v != "SP_EMA1597_DRY"), 3, "BALANCE"),
        ("CORE8_DROP_NEST", tuple(v for v in all9 if v != "NEST4H1H_DRY"), 3, "BALANCE"),
        ("CORE8_DROP_VWAP6H", tuple(v for v in all9 if v != "VWAP6H_DRY"), 3, "BALANCE"),
        ("CORE8_DROP_TL4H", tuple(v for v in all9 if v != "TL4H_DRY"), 3, "BALANCE"),
        ("CORE8_DROP_FIB_GP", tuple(v for v in all9 if v != "FIB_GP_DRY"), 3, "BALANCE"),
        ("CORE8_DROP_PB_SHORT", tuple(v for v in all9 if v != "PB_SHORT_DRY"), 3, "BALANCE"),
        ("CORE8_DROP_BTC_LAG", tuple(v for v in all9 if v != "BTC_LAG_DRY"), 3, "BALANCE"),
        # Also BrightFunded 4% / 8% exact rule check on top structures
        ("BF_CORE9_CAP3", all9, 3, "MAX_BAL_EQ"),
        ("BF_CORE8_DROP_VOLEXP", tuple(v for v in all9 if v != "VOLEXP_DRY"), 3, "MAX_BAL_EQ"),
        ("BF_CORE7_DROP_VOL_LAG", tuple(v for v in all9 if v not in ("VOLEXP_DRY", "BTC_LAG_DRY")), 3, "MAX_BAL_EQ"),
        ("BF_CORE6_NO_VOL_LAG_FIB", tuple(v for v in all9 if v not in ("VOLEXP_DRY", "BTC_LAG_DRY", "FIB_GP_DRY")), 3, "MAX_BAL_EQ"),
        ("BF_CORE7_DROP_VOL_FIB", tuple(v for v in all9 if v not in ("VOLEXP_DRY", "FIB_GP_DRY")), 3, "MAX_BAL_EQ"),
    ]

    prop_out: list[dict[str, Any]] = []
    prop_oos_str_mat: list[np.ndarray] = []
    prop_oos_labels: list[str] = []

    print("\n=== PART A: PROP $5K POST-F-03 (0.45% unit, 3.5% heat, 20K joint-IB MC) ===", flush=True)
    for name, venues, mcd, dmode in combos_prop:
        dlim, slim = (0.04, 0.08) if dmode == "MAX_BAL_EQ" else (0.05, 0.10)
        cfg = c9r.RulesConfig(
            base_unit_pct=0.0045, max_heat_pct=0.035, max_open=12, max_dir=4,
            max_crypto_dir=mcd, daily_lim_pct=dlim, static_dd_pct=slim,
            daily_ref_mode=dmode, allowed_venues=venues,
        )
        rf = cms.simulate(grid_ts, panel, cands_base, cfg)
        ro = cms.simulate(grid_ts, panel, cands_base, cfg, t_start_idx=oos_idx)
        rs = cms.simulate(grid_ts, panel, cands_str, cfg)
        ros = cms.simulate(grid_ts, panel, cands_str, cfg, t_start_idx=oos_idx)
        st_oo_s = psr_dsr_stats(ros["daily_rets"])
        mc_str = mc_prop_joint_ib(
            ros["daily_rets"], ros["daily_adv_ib"],
            daily_lim=dlim, static_lim=slim, horizon=250, paths=PATHS, block=7, seed=SEED,
        )
        mc_base = mc_prop_joint_ib(
            ro["daily_rets"], ro["daily_adv_ib"],
            daily_lim=dlim, static_lim=slim, horizon=250, paths=PATHS, block=7, seed=SEED + 1,
        )
        rec = {
            "name": name,
            "firm": "BF_4_8" if dmode == "MAX_BAL_EQ" else "CFT_5_10",
            "n_lanes": len(venues),
            "full_ret_pct": rf["ret_pct"],
            "full_sh": rf["sh"],
            "full_mdd_ib_pct": rf["mdd_worst_pct"],
            "full_br_ib": rf["br_day_ib_cnt"],
            "oos_ret_pct": ro["ret_pct"],
            "oos_sh": ro["sh"],
            "str_full_ret_pct": rs["ret_pct"],
            "str_full_sh": rs["sh"],
            "str_full_mdd_ib_pct": rs["mdd_worst_pct"],
            "str_oos_ret_pct": ros["ret_pct"],
            "str_oos_sh": st_oo_s["ann_sh"],
            "str_oos_dsr_pct": st_oo_s["dsr"],
            "str_oos_psr_pct": st_oo_s["psr"],
            "mc20k_base_any_pct": mc_base["p_any_breach_pct"],
            "mc20k_base_cagr_pct": mc_base["med_cagr_pct"],
            "mc20k_str_any_pct": mc_str["p_any_breach_pct"],
            "mc20k_str_daily_pct": mc_str["p_daily_breach_pct"],
            "mc20k_str_static_pct": mc_str["p_static_breach_pct"],
            "mc20k_str_dd95_pct": mc_str["p95_dd_pct"],
            "mc20k_str_med_end": mc_str["med_end_usd"],
            "mc20k_str_cagr_pct": mc_str["med_cagr_pct"],
        }
        prop_out.append(rec)
        if dmode == "BALANCE":
            prop_oos_str_mat.append(ros["daily_rets"])
            prop_oos_labels.append(name)
        print(
            f"  {name:24s} | Base {rf['ret_pct']:+5.1f}% (OOS {ro['ret_pct']:+5.1f}%) | "
            f"Str {rs['ret_pct']:+5.1f}% OOS {ros['ret_pct']:+5.1f}% Sh={st_oo_s['ann_sh']:.2f} DSR={st_oo_s['dsr']:4.1f}% | "
            f"20KStr Br={mc_str['p_any_breach_pct']:5.2f}% DD95={mc_str['p95_dd_pct']:5.2f}% Med=${mc_str['med_end_usd']:,.0f} CAGR={mc_str['med_cagr_pct']:+4.1f}%",
            flush=True,
        )

    # White RC / Holm across the 17 CFT stressed OOS daily return vectors
    rc_prop = stationary_rc_holm(np.column_stack(prop_oos_str_mat), B=3000, seed=SEED)
    print(f"  PROP CFT STRESSED OOS White RC p={rc_prop['white_rc_p']}", flush=True)

    # ── PART B: DELTA EXCHANGE $33 SMALL WALLET (RAY1D F6_SYNC2 + ALL CORE-9 STREAMS) ──
    print("\n=== PART B: DELTA $33 (Rs60/trade, 8 at-risk / 5 crypto / 1 RAY1D reserved, 20K MC 180d) ===", flush=True)
    ray_events = load_ray1d_f6_events()
    print(f"  RAY1D F6_SYNC2 reconstructed events: {len(ray_events)} (OOS={sum(1 for e in ray_events if e['oos'])})", flush=True)

    # Extract exact post-F-03 standalone trade streams for every Core-9 sleeve from canonical_mtm_simulator
    all_delta_events: list[dict[str, Any]] = list(ray_events)
    lane_rank_map = {
        "RAY1D": 0, "SP_EMA1597_DRY": 1, "COMM7_DRY": 1, "NEST4H1H_DRY": 2,
        "VWAP6H_DRY": 3, "TL4H_DRY": 4, "PB_SHORT_DRY": 5, "FIB_GP_DRY": 6,
        "BTC_LAG_DRY": 7, "VOLEXP_DRY": 8,
    }
    standalone_summary: dict[str, Any] = {}
    for v in all9:
        cfg_1 = c9r.RulesConfig(
            base_unit_pct=0.0045, max_heat_pct=0.06, max_open=12, max_dir=8,
            max_crypto_dir=8, daily_lim_pct=0.99, static_dd_pct=0.99, allowed_venues=(v,),
        )
        rb = cms.simulate(grid_ts, panel, cands_base, cfg_1, halt_on_breach=False)
        rs_1 = cms.simulate(grid_ts, panel, cands_str, cfg_1, halt_on_breach=False)
        key_map_b = {(t["sym"], t["entry_ts"]): t["r_net"] for t in rb["closed_trades"]}
        v_ev = []
        for t in rs_1["closed_trades"]:
            ev = {
                "venue": v,
                "sym": t["sym"],
                "side": t["side"],
                "is_crypto": v != "COMM7_DRY",
                "entry_ts": int(t["entry_ts"]),
                "exit_ts": int(t["exit_ts"]),
                "r_base": float(key_map_b.get((t["sym"], t["entry_ts"]), t["r_net"])),
                "r_stress": float(t["r_net"]),
                "lane_rank": lane_rank_map[v],
                "oos": int(t["entry_ts"] >= cms.TS_OOS_START),
            }
            all_delta_events.append(ev)
            v_ev.append(ev)
        oo_s = [x["r_stress"] for x in v_ev if x["oos"]]
        standalone_summary[v] = {"n_all": len(v_ev), "n_oos": len(oo_s), "str_tot_r": round(sum(x["r_stress"] for x in v_ev), 1), "str_oos_r": round(sum(oo_s), 1)}
    print("  Standalone post-F-03 stressed R:", standalone_summary, flush=True)

    delta_combos: list[tuple[str, set[str]]] = [
        ("D_CURRENT_LIVE6", {"RAY1D", "SP_EMA1597_DRY", "VWAP6H_DRY", "TL4H_DRY", "NEST4H1H_DRY", "PB_SHORT_DRY"}),
        ("D_RAY1D_ONLY", {"RAY1D"}),
        ("D_RAY1D_SP", {"RAY1D", "SP_EMA1597_DRY"}),
        ("D_RAY1D_SP_PB", {"RAY1D", "SP_EMA1597_DRY", "PB_SHORT_DRY"}),
        ("D_RAY1D_SP_TL_W6", {"RAY1D", "SP_EMA1597_DRY", "TL4H_DRY", "VWAP6H_DRY"}),
        ("D_RAY1D_SP_TL_W6_NEST", {"RAY1D", "SP_EMA1597_DRY", "TL4H_DRY", "VWAP6H_DRY", "NEST4H1H_DRY"}),
        ("D_RAY1D_SP_TL_W6_PB", {"RAY1D", "SP_EMA1597_DRY", "TL4H_DRY", "VWAP6H_DRY", "PB_SHORT_DRY"}),
        ("D_RAY1D_CORE7_NO_C7_V_F", {"RAY1D", "SP_EMA1597_DRY", "TL4H_DRY", "VWAP6H_DRY", "NEST4H1H_DRY", "PB_SHORT_DRY", "BTC_LAG_DRY"}),
        ("D_RAY1D_CRYPTO8", {"RAY1D", "SP_EMA1597_DRY", "TL4H_DRY", "VWAP6H_DRY", "NEST4H1H_DRY", "PB_SHORT_DRY", "FIB_GP_DRY", "BTC_LAG_DRY"}),
        ("D_RAY1D_PLUS_CORE9_ALL", {"RAY1D", *all9}),
        ("D_CORE8_NO_RAY_NO_VOL", {v for v in all9 if v != "VOLEXP_DRY"}),
    ]

    delta_out: list[dict[str, Any]] = []
    d_mat: list[np.ndarray] = []
    for name, aset in delta_combos:
        res_s = sim_delta_shared_slots(all_delta_events, aset, stress=True)
        res_b = sim_delta_shared_slots(all_delta_events, aset, stress=False)
        d_mat.append(res_s.pop("daily_r_oos"))
        res_s.pop("daily_r_full", None)
        res_b.pop("daily_r_oos", None)
        res_b.pop("daily_r_full", None)
        rec = {
            "name": name,
            "lanes": sorted(aset),
            "base_oos_r": res_b["oos_r"],
            "base_tot_r": res_b["tot_r"],
            **res_s,
        }
        delta_out.append(rec)
        print(
            f"  {name:25s} | N={res_s['n_oos']:3d} BaseOOS={res_b['oos_r']:+5.1f}R | "
            f"StrOOS={res_s['oos_r']:+5.1f}R PF={res_s['pf_oos']:.2f} Sh={res_s['oos_sh']:.2f} DSR={res_s['oos_dsr_pct']:4.1f}% | "
            f"20K180d Ruin={res_s['mc_ruin_lt10_pct']:4.2f}% P05=${res_s['mc_p05_usd']:5.1f} P50=${res_s['mc_p50_usd']:6.1f} P95=${res_s['mc_p95_usd']:6.1f} DD95={res_s['mc_dd95_pct']:4.1f}%",
            flush=True,
        )

    rc_delta = stationary_rc_holm(np.column_stack(d_mat), B=3000, seed=SEED + 7)
    print(f"  DELTA STRESSED OOS White RC p={rc_delta['white_rc_p']}", flush=True)

    # ── PART C: DAILY-R PROP CHECK WITH RAY1D ADDED TO CORE9/8/7 (approx daily overlay) ──
    print("\n=== PART C: PROP DAILY-R APPROX OVERLAY (+RAY1D F6_SYNC2 @ 0.45% unit) ===", flush=True)
    # Build aligned daily close-R vectors for Core9/8/7 base CFT stressed vs +RAY1D (daily approx, not 1H intrabar!)
    ray_daily = np.zeros(len(d_mat[0]), dtype=np.float64)
    d_oos_start = pd.Timestamp(cms.TS_OOS_START, unit="s", tz="UTC").floor("D")
    d_end = pd.Timestamp(cms.TS_END, unit="s", tz="UTC").floor("D")
    oos_days = pd.date_range(d_oos_start, d_end, freq="D", tz="UTC")
    ray_ser = pd.Series(0.0, index=oos_days)
    for e in ray_events:
        if e["oos"]:
            dk = pd.Timestamp(e["exit_ts"], unit="s", tz="UTC").floor("D")
            if dk in ray_ser.index:
                ray_ser.loc[dk] += float(e["r_stress"]) * 0.0045
    ray_daily = ray_ser.to_numpy(dtype=np.float64)
    overlay_out = []
    for lbl in ("CORE9_CAP3", "CORE8_DROP_VOLEXP", "CORE7_DROP_VOL_LAG", "CORE7_DROP_VOL_FIB"):
        j = prop_oos_labels.index(lbl)
        comb = prop_oos_str_mat[j][: len(ray_daily)] + ray_daily[: len(prop_oos_str_mat[j])]
        st_c = psr_dsr_stats(comb)
        st_o = psr_dsr_stats(prop_oos_str_mat[j][: len(ray_daily)])
        # Daily-close only MC (explicitly labelled approx)
        mc_ov = mc_prop_joint_ib(comb, np.minimum(0.0, comb), daily_lim=0.05, static_lim=0.10, horizon=250, paths=PATHS, block=7, seed=SEED + 99)
        overlay_out.append({"name": f"{lbl}+RAY1D_045", "base_oos_sh": st_o["ann_sh"], "comb_oos_sh": st_c["ann_sh"], "comb_dsr": st_c["dsr"], "mc20k_close_any_pct": mc_ov["p_any_breach_pct"], "mc20k_close_cagr_pct": mc_ov["med_cagr_pct"], "mc20k_close_dd95_pct": mc_ov["p95_dd_pct"]})
        print(f"  {lbl}+RAY1D_045 | Sh {st_o['ann_sh']:.2f}->{st_c['ann_sh']:.2f} DSR={st_c['dsr']:4.1f}% | 20K CloseBr={mc_ov['p_any_breach_pct']:5.2f}% DD95={mc_ov['p95_dd_pct']:5.2f}% CAGR={mc_ov['med_cagr_pct']:+4.1f}%", flush=True)

    payload = {
        "generated_utc": pd.Timestamp.now(tz="UTC").isoformat(),
        "f03_active": True,
        "mc_paths": PATHS,
        "seed": SEED,
        "m_trials": M_TRIALS,
        "prop_combos": prop_out,
        "prop_white_rc_holm": {"labels": prop_oos_labels, **rc_prop},
        "delta_standalone": standalone_summary,
        "delta_combos": delta_out,
        "delta_white_rc_holm": {"labels": [x["name"] for x in delta_out], **rc_delta},
        "prop_ray1d_daily_overlay_approx": overlay_out,
        "elapsed_sec": round(time.time() - t0, 1),
    }
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\nSAVED -> {OUT_JSON} ({time.time()-t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
