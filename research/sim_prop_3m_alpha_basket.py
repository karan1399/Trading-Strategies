"""3-Month ($5,000 Prop Firm) Multi-Strategy Compounding Simulator & Alpha Asset Basket Builder.

Combines all 4 core strategies across 542d ALL33/OV25 history (with zero lookahead,
exact 10bp & 20bp+0.15R costs, exact 8h perpetual funding, C8 caps) PLUS cross-asset
IS/OOS shrunk alpha basket ranking across 399 multi-TF assets:
  - Evaluates rolling 90-day (3-month) chronological windows & 10,000x block-bootstrap MC
  - Enforces strict $5,000 prop-firm rules: -5% daily breach vs -10% static/trailing DD
  - Compares flat $25 vs live-equity compounding (0.5%..2.0% unit risk) + DD-throttle circuit breakers
  - Tests optimal strategy weightings (w_L1, w_L2, w_L3, w_L4) for max 3-month return per unit DD
"""
from __future__ import annotations

import concurrent.futures
import json
import sys
import warnings
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.backtest_expanded_crypto_33 import CG_DIR, OV19
from research.goal_final_portfolio_5k_and_verify import cd_dser
from research.goal_opt_all4_multiclass import load_caches, run_brk, run_s1
from research.goal_revisit_all_ideas_multidim import build_tf_cache, run_generic
from research.opt_4h_breakout_multidim_all33 import ALL33, resample_4h, resample_pre
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.sim_5k_25usd_equity import OV25, build_sp_sma2200_raw
from research.sweep_multi_ema_plateau_25a import fetch_pre_30m, sma_dist_pct
from research.test_4h_any_active_liq_watch import run_multiwatch_variant

START_EQ = 5000.0
OUT_PNG = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d\prop_3m_5k_compounding.png")
UNI_PATH = CG_DIR / "universe.json"


def _apply_c8(df: pd.DataFrame, cd_sec: int = 0) -> pd.DataFrame:
    if df.empty:
        return df
    d = df.sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    op_t: list[tuple[int, str, float]] = []
    cd_m: dict[str, int] = {}
    keep_idx: list[int] = []
    for idx, row in enumerate(d.itertuples(index=False)):
        te = int(row.ts_entry)
        still = []
        for xt, s, rv in op_t:
            if xt <= te:
                if rv <= 0.0 and cd_sec > 0:
                    cd_m[s] = max(cd_m.get(s, -1), xt + cd_sec)
            else:
                still.append((xt, s, rv))
        op_t = still
        if len(op_t) >= 8 or any(os == row.sym for _, os, _ in op_t) or te < cd_m.get(row.sym, -1):
            continue
        rv10 = float(row.r10)
        op_t.append((int(row.xt), row.sym, rv10))
        keep_idx.append(idx)
    return d.iloc[keep_idx].reset_index(drop=True)


def simulate_prop_paths(
    r_mat: np.ndarray,          # shape (days, 4) daily realized R per lane
    weights: tuple[float, float, float, float],
    *,
    unit_pct: float,            # 1-unit risk as % of equity (e.g. 0.005 = 0.5% = $25 at $5k)
    compounding: bool = True,
    daily_stop_pct: float = -0.04,   # intraday cap simulated via daily R cap if >= -0.04
    dd_throttle_pct: float = -0.05,  # cut risk 0.5x when DD <= -5% from HWM
    horizon: int = 90,
    n_mc: int = 10000,
    seed: int = 42,
) -> dict[str, Any]:
    """Run BOTH exact chronological rolling 90d quarters AND 10,000x block-bootstrap 90d prop paths."""
    w = np.asarray(weights, dtype=float)
    port_r = r_mat @ w  # portfolio 1-unit-equivalent daily R (already C8 capped per lane)

    def _run_seq(seq_r: np.ndarray) -> tuple[float, float, float, bool, bool, bool]:
        eq = START_EQ
        hwm = START_EQ
        max_eq = START_EQ
        min_eq = START_EQ
        worst_trail_dd = 0.0
        worst_static_dd = 0.0
        worst_day = 0.0
        breach_5d = False
        breach_10_stat = False
        breach_10_trail = False
        for dr in seq_r:
            base = eq if compounding else START_EQ
            cur_dd = (eq - hwm) / hwm if hwm > 0 else 0.0
            scale = 0.5 if (dd_throttle_pct < 0 and cur_dd <= dd_throttle_pct) else 1.0
            risk_usd = max(5.0, base * unit_pct * scale)
            pnl = float(dr) * risk_usd
            # Intraday soft-stop caps extreme tail days if threshold set above -0.05
            if daily_stop_pct > -0.05 and pnl < eq * daily_stop_pct:
                pnl = eq * daily_stop_pct
            day_ret = pnl / eq if eq > 0 else -1.0
            if day_ret <= -0.05:
                breach_5d = True
            worst_day = min(worst_day, day_ret)
            eq += pnl
            hwm = max(hwm, eq)
            max_eq = max(max_eq, eq)
            min_eq = min(min_eq, eq)
            worst_static_dd = min(worst_static_dd, (eq - START_EQ) / START_EQ)
            worst_trail_dd = min(worst_trail_dd, (eq - hwm) / hwm)
            if (eq - START_EQ) / START_EQ <= -0.10:
                breach_10_stat = True
            if (eq - hwm) / hwm <= -0.10:
                breach_10_trail = True
        return eq, worst_static_dd, worst_trail_dd, breach_5d, breach_10_stat, breach_10_trail

    # 1. Exact chronological rolling 90-day quarters (stride 15 days across 542d)
    roll_eq, roll_tdd, roll_br = [], [], 0
    for st in range(0, len(port_r) - horizon + 1, 15):
        eq_, _, tdd_, b5, bs10, bt10 = _run_seq(port_r[st:st + horizon])
        roll_eq.append(eq_)
        roll_tdd.append(tdd_)
        if b5 or bt10:
            roll_br += 1

    # 2. Fast vectorized-friendly 10,000x 7-day-block bootstrap over 90d
    rng = np.random.default_rng(seed)
    block = 7
    n = len(port_r)
    n_blk = (horizon + block - 1) // block
    starts = rng.integers(0, n - block + 1, size=(n_mc, n_blk))
    # Build (n_mc, horizon) matrix
    offsets = np.arange(block)[None, None, :]
    paths = port_r[starts[:, :, None] + offsets].reshape(n_mc, n_blk * block)[:, :horizon]

    eq_arr = np.full(n_mc, START_EQ, dtype=float)
    hwm_arr = np.full(n_mc, START_EQ, dtype=float)
    max_eq_arr = np.full(n_mc, START_EQ, dtype=float)
    worst_tdd = np.zeros(n_mc, dtype=float)
    br_5d = np.zeros(n_mc, dtype=bool)
    br_stat10 = np.zeros(n_mc, dtype=bool)
    br_trail10 = np.zeros(n_mc, dtype=bool)

    for d in range(horizon):
        base = eq_arr if compounding else START_EQ
        cur_dd = (eq_arr - hwm_arr) / hwm_arr
        scale = np.where((dd_throttle_pct < 0) & (cur_dd <= dd_throttle_pct), 0.5, 1.0)
        risk = np.maximum(5.0, base * unit_pct * scale)
        pnl = paths[:, d] * risk
        if daily_stop_pct > -0.05:
            pnl = np.maximum(pnl, eq_arr * daily_stop_pct)
        br_5d |= (pnl / eq_arr) <= -0.05
        eq_arr += pnl
        hwm_arr = np.maximum(hwm_arr, eq_arr)
        max_eq_arr = np.maximum(max_eq_arr, eq_arr)
        tdd_d = (eq_arr - hwm_arr) / hwm_arr
        sdd_d = (eq_arr - START_EQ) / START_EQ
        worst_tdd = np.minimum(worst_tdd, tdd_d)
        br_stat10 |= sdd_d <= -0.10
        br_trail10 |= tdd_d <= -0.10

    any_static_br = br_5d | br_stat10
    any_trail_br = br_5d | br_trail10

    # Full 542d continuous trajectory for visual plot
    eq_hist = [START_EQ]
    e_, hw_ = START_EQ, START_EQ
    for dr in port_r:
        base = e_ if compounding else START_EQ
        cur_dd = (e_ - hw_) / hw_
        sc = 0.5 if (dd_throttle_pct < 0 and cur_dd <= dd_throttle_pct) else 1.0
        pnl = float(dr) * max(5.0, base * unit_pct * sc)
        if daily_stop_pct > -0.05 and pnl < e_ * daily_stop_pct:
            pnl = e_ * daily_stop_pct
        e_ += pnl
        hw_ = max(hw_, e_)
        eq_hist.append(e_)

    return {
        "roll_med": float(np.median(roll_eq)),
        "roll_min": float(np.min(roll_eq)),
        "roll_max": float(np.max(roll_eq)),
        "roll_br_pct": 100.0 * roll_br / max(1, len(roll_eq)),
        "mc_med": float(np.median(eq_arr)),
        "mc_p25": float(np.percentile(eq_arr, 25)),
        "mc_p75": float(np.percentile(eq_arr, 75)),
        "mc_p90": float(np.percentile(eq_arr, 90)),
        "pass8": 100.0 * float((max_eq_arr >= START_EQ * 1.08).mean()),
        "pass25": 100.0 * float((eq_arr >= START_EQ * 1.25).mean()),
        "pass50": 100.0 * float((eq_arr >= START_EQ * 1.50).mean()),
        "double": 100.0 * float((eq_arr >= START_EQ * 2.00).mean()),
        "p_5d": 100.0 * float(br_5d.mean()),
        "p_stat10": 100.0 * float(any_static_br.mean()),
        "p_trail10": 100.0 * float(any_trail_br.mean()),
        "med_tdd": 100.0 * float(np.median(worst_tdd)),
        "p95_tdd": 100.0 * float(np.percentile(worst_tdd, 5)),
        "eq_542": np.asarray(eq_hist[1:], dtype=float),
    }


def main() -> None:
    print("Loading 542d ALL33 parquets & pre-seed history for 3-Month Prop Compounding Audit...", flush=True)
    raw30, pre30, data4, ma4, z4, atr4 = {}, {}, {}, {}, {}, {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_pre_30m, sym, 10500): sym for sym in ALL33}
        for fut in concurrent.futures.as_completed(futs):
            pre30[futs[fut]] = fut.result()[1]
    for sym in ALL33:
        df = pd.read_parquet(
            CG_DIR / f"{sym}_m30.parquet",
            columns=["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd", "fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "oi_usd"],
        ).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        p30 = CG_DIR / "30M" / f"{sym}.parquet"
        if p30.exists():
            d30 = pd.read_parquet(p30, columns=["ts", "oi_usd", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "fund_bp"]).drop_duplicates("ts")
            df = df.merge(d30, on="ts", how="left", suffixes=("", "__30"))
            for col in ("oi_usd", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "fund_bp"):
                c30 = f"{col}__30"
                if c30 in df.columns:
                    df[col] = df[col].combine_first(df[c30])
                    df = df.drop(columns=[c30])
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp"):
            df[col] = df[col].fillna(0.0)
        raw30[sym] = df
        pr = pre30[sym]
        d4 = resample_4h(df); p4 = resample_pre(pr)
        data4[sym] = d4; cl = d4["close"].to_numpy(float); hi = d4["high"].to_numpy(float); lo = d4["low"].to_numpy(float)
        ma4[sym] = {"S275": sma_dist_pct(p4, cl, 275)}
        z4[sym] = (fast_posmed_z(d4["short_liq_usd"].to_numpy(float), 36), fast_posmed_z(d4["long_liq_usd"].to_numpy(float), 36))
        atr4[sym] = compute_atr14(hi, lo, cl)

    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)
    dates = pd.to_datetime(all_days * 86400, unit="s", utc=True)
    c4h = build_tf_cache(raw30, pre30, 8, 14400, 36, 275)
    c6h = build_tf_cache(raw30, pre30, 12, 21600, 24, 183)

    sp_all = build_sp_sma2200_raw(raw30, pre30)
    sp_25 = sp_all[sp_all.sym.isin(OV25)].copy()
    b4, _ = run_multiwatch_variant(data4, ma4, z4, atr4, all_days, ma_name="S275", dist_thr=0.0, z_thr=1.25, ttl=6, max_rng=5.0, sl_mult=3.5, exit_mode="FIXED_2R", consume_weak_break=True, enforce_vol=True)
    w4_3r = run_generic(c4h, bar_sec=14400, exit_mode="FIXED_3R")
    w6_2r = run_generic(c6h, bar_sec=21600, exit_mode="FIXED_2R", max_bars=80)
    w6_nov = run_generic(c6h, bar_sec=21600, vwap_kind=None, brk_min_pct=0.25, brk_max_pct=1.50, exit_mode="FIXED_2R", max_bars=80)

    d1_10, d1_20 = cd_dser(sp_25, all_days, 0)
    d2_10, d2_20 = cd_dser(b4, all_days, 43200)
    d3_10, d3_20 = cd_dser(w4_3r, all_days, 0)
    d4_10, d4_20 = cd_dser(w6_2r, all_days, 0)
    d4n_10, d4n_20 = cd_dser(w6_nov, all_days, 0)

    # 1. Per-Asset Alpha Basket across 542d ALL33 (realized C8 trades) + Shrunk Empirical Bayes Score
    t_all = pd.concat([
        _apply_c8(sp_25).assign(lane="L1"),
        _apply_c8(b4, 43200).assign(lane="L2"),
        _apply_c8(w4_3r).assign(lane="L3"),
        _apply_c8(w6_2r).assign(lane="L4"),
    ], ignore_index=True)
    ts_split = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())
    print("\n=== 1. PER-ASSET ALPHA BASKET RANKING (542d C8 ALL 4 STRATEGIES COMBINED, IS < Apr21 vs OOS >= Apr21) ===", flush=True)
    ast_rows = []
    for sym, g in t_all.groupby("sym"):
        r10 = g["r10"].to_numpy(float)
        r20 = g["r20"].to_numpy(float) if "r20" in g.columns else r10
        is_g = g[g["ts_entry"] < ts_split]["r10"].to_numpy(float)
        oo_g = g[g["ts_entry"] >= ts_split]["r10"].to_numpy(float)
        shrunk = float(r10.sum()) / (len(r10) + 15.0)  # Bayesian shrinkage toward 0
        pf = float(r10[r10 > 0].sum() / max(1e-9, abs(r10[r10 < 0].sum())))
        ast_rows.append({
            "sym": sym, "n": len(g), "wr": 100.0 * float((r10 > 0).mean()), "pf": pf,
            "tot10": float(r10.sum()), "tot20": float(r20.sum()), "shrunk": shrunk,
            "is_r": float(is_g.sum()) if len(is_g) else 0.0, "oo_r": float(oo_g.sum()) if len(oo_g) else 0.0,
        })
    adf = pd.DataFrame(ast_rows).sort_values("shrunk", ascending=False).reset_index(drop=True)
    print(f"  {'Rank':>4} {'Sym':8s} {'N':>4} {'WR':>5} {'PF':>5} {'Tot10':>7} {'Tot20':>7} {'IS_R':>7} {'OOS_R':>7} {'Shrunk':>7}", flush=True)
    for i, r in adf.iterrows():
        if i < 20 or i >= len(adf) - 5:
            print(f"  {i+1:4d} {r['sym']:8s} {int(r['n']):4d} {r['wr']:4.1f}% {r['pf']:5.2f} {r['tot10']:+6.1f}R {r['tot20']:+6.1f}R {r['is_r']:+6.1f}R {r['oo_r']:+6.1f}R {r['shrunk']:+6.3f}", flush=True)
            if i == 19 and len(adf) > 25:
                print("  ... (mid-pack) ...", flush=True)

    # Compare Alpha Top-22 IS-positive/shrunk vs full ALL33 inside C8
    top_syms = set(adf[adf["is_r"] > 0]["sym"])
    d1_top, _ = cd_dser(sp_25[sp_25.sym.isin(top_syms)], all_days, 0)
    d2_top, _ = cd_dser(b4[b4.sym.isin(top_syms)], all_days, 43200)
    d3_top, _ = cd_dser(w4_3r[w4_3r.sym.isin(top_syms)], all_days, 0)
    d4_top, _ = cd_dser(w6_2r[w6_2r.sym.isin(top_syms)], all_days, 0)

    # Also build 31.2d multi-asset top shrunk ranking on 252 Crypto + 137 IDX_EQ using DATA_ROOT caches
    uni = json.loads(UNI_PATH.read_text(encoding="utf-8"))["assets"]
    btc5 = pd.read_parquet(CG_DIR / "5M" / "BTC.parquet", columns=["ts", "short_liq_usd", "long_liq_usd"])
    act = btc5[(btc5["short_liq_usd"] + btc5["long_liq_usd"]) > 0]
    if not act.empty:
        liq_t0 = int(act["ts"].min())
        c30, c4, c6 = load_caches(uni, liq_t0)
        cry_syms = [s for s in c4 if s != "_b_idx" and c4[s]["ac"] == "CRYPTO"]
        t_c1 = run_s1(c30, cry_syms, side="short", ma_key="s2200", b_thr=0.0, a_thr=0.0, z_min=1.75, oi_gate="default", spot_req=True, cd_sec=43200, exit_mode="CHAND8")
        t_c2 = run_brk(c4, cry_syms, 14400, sides=("long", "short"), ma_name="SMA275", dist_thr=0.0, z_min=1.50, ttl=6, vwap_kind=None, vz_min=0, vz_max=0, brk_min=0.0, brk_max=99.0, enforce_vol=True, oi_neg=False, bf7_ok=False, sl_mult=3.5, sl_wick=True, cd_sec=43200, exit_mode="FIXED_2R")
        t_c4 = run_brk(c6, cry_syms, 21600, sides=("long", "short"), ma_name="EMA144", dist_thr=0.0, z_min=1.25, ttl=6, vwap_kind=None, vz_min=0, vz_max=0, brk_min=0.25, brk_max=1.5, enforce_vol=False, oi_neg=True, bf7_ok=True, sl_mult=3.5, sl_wick=False, cd_sec=0, exit_mode="FIXED_2R")
        c_comb = pd.concat([d for d in (t_c1, t_c2, t_c4) if not d.empty], ignore_index=True)
        if not c_comb.empty:
            cg = c_comb.groupby("sym").agg(n=("r10", "count"), wr=("r10", lambda s: 100.0 * (s > 0).mean()), tot=("r10", "sum"), tot20=("r20", "sum")).reset_index()
            cg["shrunk"] = cg["tot"] / (cg["n"] + 5.0)
            cg = cg.sort_values("shrunk", ascending=False).head(15)
            print("\n=== 1B. NEW 252-CRYPTO EXPANSION TOP-15 ALPHA CONTRIBUTORS (31.2d S3 WINDOW) ===", flush=True)
            print(f"  {'Sym':10s} {'N':>4} {'WR':>5} {'Tot10':>7} {'Tot20':>7} {'In33':>5}", flush=True)
            for r in cg.itertuples(index=False):
                print(f"  {r.sym:10s} {int(r.n):4d} {r.wr:4.1f}% {r.tot:+6.1f}R {r.tot20:+6.1f}R {'Y' if r.sym in ALL33 else 'NEW':>5}", flush=True)

    # 2. 3-Month (90d) Prop-Firm Compounding Optimization across 10bp & 20bp Stress
    r_base = np.column_stack([d1_10, d2_10, d3_10, d4_10])
    r_base20 = np.column_stack([d1_20, d2_20, d3_20, d4_20])
    r_6nov = np.column_stack([d1_10, d2_10, d3_10, d4n_10])
    r_is_top = np.column_stack([d1_top, d2_top, d3_top, d4_top])

    print("\n=== 2. 3-MONTH (90-DAY) $5,000 PROP-FIRM RETURN & BREACH SIMULATOR (10,000x MC + ALL 31 ROLLING 90d QUARTERS) ===", flush=True)
    hdr = f"  {'Profile (Weights · Unit% · Rules)':44s} | {'RollMed':>8} {'RollRng':>13} | {'MC_Med':>8} {'P90':>8} | {'P+8%':>5} {'P+50':>5} {'2x':>5} | {'Br5d':>5} {'BrS10':>5} {'BrT10':>5} {'95%TDD':>6}"
    print(hdr, flush=True)
    print("  " + "-" * 134, flush=True)

    profiles = [
        ("FLAT $25 (NoClip · 0.5% flat · .60/.16/.12)", r_base, (0.60, 0.16, 0.12, 0.12), 0.0050, False, -1.00, -1.0),
        ("COMP 0.50% (NoClip · .60/.16/.12/.12)", r_base, (0.60, 0.16, 0.12, 0.12), 0.0050, True,  -1.00, -1.0),
        ("COMP 0.75% (NoClip · .60/.16/.12/.12)", r_base, (0.60, 0.16, 0.12, 0.12), 0.0075, True,  -1.00, -1.0),
        ("COMP 0.75% (Soft-3.5% DD-5% · .60/.16/.12)", r_base, (0.60, 0.16, 0.12, 0.12), 0.0075, True,  -0.035, -0.05),
        ("COMP 1.00% (NoClip · .60/.16/.12/.12)", r_base, (0.60, 0.16, 0.12, 0.12), 0.0100, True,  -1.00, -0.05),
        ("COMP 1.00% (Soft-3.5% DD-5% · .60/.16/.12)", r_base, (0.60, 0.16, 0.12, 0.12), 0.0100, True,  -0.035, -0.05),
        ("COMP 1.25% (Soft-3.5% DD-4% · .60/.16/.12)", r_base, (0.60, 0.16, 0.12, 0.12), 0.0125, True,  -0.035, -0.04),
        ("COMP 1.50% (Soft-3.0% DD-4% · .60/.16/.12)", r_base, (0.60, 0.16, 0.12, 0.12), 0.0150, True,  -0.030, -0.04),
        ("COMP 1.00% BALANCED (NoClip .45/.25/.15/.15)", r_base, (0.45, 0.25, 0.15, 0.15), 0.0100, True,  -1.00, -0.05),
        ("COMP 1.00% BALANCED (Soft-3.5 .45/.25/.15)",   r_base, (0.45, 0.25, 0.15, 0.15), 0.0100, True,  -0.035, -0.05),
        ("COMP 1.25% BALANCED (Soft-3.5 .45/.25/.15)",   r_base, (0.45, 0.25, 0.15, 0.15), 0.0125, True,  -0.035, -0.04),
        ("COMP 1.25% + 6H_noVWAP (.50/.20/.15/.15)",   r_6nov, (0.50, 0.20, 0.15, 0.15), 0.0125, True,  -0.035, -0.04),
        ("COMP 1.50% + 6H_noVWAP (NoClip DD-4%)",      r_6nov, (0.50, 0.20, 0.15, 0.15), 0.0150, True,  -1.00, -0.04),
        ("IS-TOP BASKET ONLY (n=" + str(len(top_syms)) + ") 1.25% .50/.20/.15", r_is_top, (0.50, 0.20, 0.15, 0.15), 0.0125, True, -1.00, -0.04),
        ("STRESS 20BP+0.15R: COMP 1.00% BALANCED",     r_base20, (0.45, 0.25, 0.15, 0.15), 0.0100, True,  -1.00, -0.05),
        ("STRESS 20BP+0.15R: COMP 1.25% PROP .60/.16", r_base20, (0.60, 0.16, 0.12, 0.12), 0.0125, True,  -1.00, -0.04),
    ]
    plot_res = {}
    for lbl, mat, w, upct, cmp_, dstp, dthr in profiles:
        res = simulate_prop_paths(mat, w, unit_pct=upct, compounding=cmp_, daily_stop_pct=dstp, dd_throttle_pct=dthr)
        rng_s = f"${res['roll_min']/1000:4.1f}k-${res['roll_max']/1000:4.1f}k"
        print(f"  {lbl:44s} | ${res['roll_med']:7,.0f} {rng_s:>13s} | ${res['mc_med']:7,.0f} ${res['mc_p90']:7,.0f} | {res['pass8']:4.1f}% {res['pass50']:4.1f}% {res['double']:4.1f}% | {res['p_5d']:4.1f}% {res['p_stat10']:4.1f}% {res['p_trail10']:4.1f}% {res['p95_tdd']:5.1f}%", flush=True)
        plot_res[lbl] = res

    # Save visual 542d + Rolling 90d Prop Comparison chart
    plt.rcParams["text.parse_math"] = False
    plt.style.use("dark_background")
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(12.6, 7.6), gridspec_kw={"height_ratios": [2.8, 1.3]}, sharex=True)
    fig.patch.set_facecolor("#0e1116")
    for ax in (ax1, ax2):
        ax.set_facecolor("#151921"); ax.grid(alpha=0.16, color="#8b949e")
    for key, col, lw in [
        ("FLAT $25 (NoClip · 0.5% flat · .60/.16/.12)", "#94a3b8", 1.4),
        ("COMP 0.75% (Soft-3.5% DD-5% · .60/.16/.12)", "#38bdf8", 1.8),
        ("COMP 1.00% BALANCED (NoClip .45/.25/.15/.15)", "#10b981", 2.2),
        ("COMP 1.25% + 6H_noVWAP (.50/.20/.15/.15)", "#f59e0b", 2.2),
        ("COMP 1.50% + 6H_noVWAP (NoClip DD-4%)", "#fb7185", 1.7),
    ]:
        eq = plot_res[key]["eq_542"]
        r_ = plot_res[key]
        ax1.plot(dates, eq, color=col, lw=lw, label=f"{key} | 90d Med=${r_['roll_med']:,.0f}, BrTrail={r_['p_trail10']:.1f}%")
        hw = np.maximum.accumulate(np.concatenate([[START_EQ], eq]))[1:]
        ax2.plot(dates, (eq - hw) / hw * 100.0, color=col, lw=max(1.0, lw - 0.5), alpha=0.9)
    ax1.set_yscale("log")
    ax1.axhline(START_EQ, color="#6e7681", ls="--", lw=0.9)
    ax1.set_title("$5,000 Prop-Firm 4-Strategy Parallel Compounding (Log Equity, Safe Soft-Stop & DD Throttle, 542d)", fontsize=11.5, pad=10, color="#f0f6fc")
    ax1.set_ylabel("Equity USD (log scale)")
    ax1.legend(loc="upper left", fontsize=8.0, framealpha=0.70, facecolor="#0e1116")
    ax2.axhline(-10.0, color="#ef4444", ls=":", lw=1.0, label="-10% Prop Max Trailing DD")
    ax2.set_ylabel("Trailing DD (%)")
    ax2.legend(loc="lower left", fontsize=8.0, framealpha=0.70, facecolor="#0e1116")
    fig.tight_layout()
    fig.savefig(OUT_PNG, dpi=150)
    print(f"\nSAVED_PROP_3M_CHART: {OUT_PNG}", flush=True)


if __name__ == "__main__":
    main()
