"""Explore Martingale vs Bounded Progression vs Anti-Martingale on Live 6-Strategy 542d Streams.

Tests trade-by-trade exact realized R sequences across L1..L6 (ALL33 542d, 10bp & 20bp+0.15R stress):
  - L1: SP-SMA2200 PURE_OI CHAND8 (OV25)
  - L2: 4H-S275 CD12 FIXED_2R (ALL33)
  - L3: 4H-W9B FIXED_3R (ALL33)
  - L4: 6H-W9B FIXED_2R (ALL33)
  - L5: 4H-TL-BRK+LIQ6+W9 FIXED_3R (ALL33)
  - L6: NEST-4H1H+LIQ24+W9 FIXED_3R (ALL33)

Evaluates:
  1. Empirical losing-streak & winning-streak anatomy per lane and portfolio-wide (542d).
  2. Exact chronological $5,000 Self-Funded 542d replay (Fixed $25 base unit & 0.50% compounding):
       - Flat 1.0x
       - Uncapped Martingale (2^k: 1, 2, 4, 8, 16, 32, ...) [per-lane vs global]
       - 2-Step Capped Martingale (1x -> 2x)
       - 3-Step Capped Martingale (1x -> 2x -> 4x)
       - Soft Loss Progression (1.0x -> 1.35x -> 1.75x -> 2.25x)
       - Anti-Martingale / Winner Pyramid (1.0x -> 1.5x -> 2.0x on consecutive wins)
       - Anti-DD Risk Shield (1.0x, cut to 0.5x after 3 consecutive losses)
  3. 10,000x Block/Trade Monte Carlo on BrightFunded $5,000 2-Step (4% daily / 8% static max loss)
     and Self-Funded Ruin Probability (>=50% DD or <=$0).
"""
from __future__ import annotations

import concurrent.futures
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.goal_revisit_all_ideas_multidim import build_tf_cache
from research.goal_trendline_wedge_audit import DATA_ROOT, extract_causal_pivots
from research.opt_4h_breakout_multidim_all33 import ALL33
from research.opt_cut_losers_let_winners_run_10d import eval_exit_scheme, extract_signals_brk
from research.rea_vwap_sd_liq_breakout_360 import resample_pre_n
from research.sim_5k_25usd_equity import OV25, build_sp_sma2200_raw
from research.sim_prop_velocity_360 import c8_daily_and_active
from research.sweep_multi_ema_plateau_25a import ema_dist_pct, fetch_pre_30m
from research.test_chatgpt_nested_wedge_edge import run_nested_wedge
from research.test_l5_mtf_trendlines import build_tl_levels


def c8_funded_trades(df: pd.DataFrame, max_open: int = 8, cd_sec: int = 0) -> pd.DataFrame:
    """Apply exact causal C8 slot-cap + cooldown at entry/exit timestamps and return realized trades."""
    if df.empty:
        return df
    df_s = df.sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    open_xts: list[int] = []
    last_loss_by_sym: dict[str, int] = {}
    keep = []
    for _, row in df_s.iterrows():
        t_in = int(row["ts_entry"])
        sym = str(row["sym"])
        open_xts = [x for x in open_xts if x > t_in]
        if len(open_xts) >= max_open:
            continue
        if cd_sec > 0 and (t_in - last_loss_by_sym.get(sym, -10**9)) < cd_sec:
            continue
        xt = int(row["xt"])
        open_xts.append(xt)
        if float(row["r10"]) <= 0.0:
            last_loss_by_sym[sym] = xt
        keep.append(row)
    return pd.DataFrame(keep).sort_values(["xt", "ts_entry", "sym"]).reset_index(drop=True)


def streak_stats(r: np.ndarray) -> dict[str, Any]:
    max_ls = cur_ls = 0
    max_ws = cur_ws = 0
    l_streaks, w_streaks = [], []
    for x in r:
        if x <= 0:
            if cur_ws > 0:
                w_streaks.append(cur_ws); cur_ws = 0
            cur_ls += 1; max_ls = max(max_ls, cur_ls)
        else:
            if cur_ls > 0:
                l_streaks.append(cur_ls); cur_ls = 0
            cur_ws += 1; max_ws = max(max_ws, cur_ws)
    if cur_ls > 0: l_streaks.append(cur_ls)
    if cur_ws > 0: w_streaks.append(cur_ws)
    wr = 100.0 * float((r > 0).mean()) if len(r) else 0.0
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r <= 0].sum()))) if len(r) else 0.0
    return {
        "n": len(r), "wr": wr, "pf": pf, "sum_r": float(r.sum()),
        "max_ls": max_ls, "p95_ls": float(np.percentile(l_streaks, 95)) if l_streaks else 0.0,
        "max_ws": max_ws, "peak_2k": 2 ** min(max_ls, 30),
    }


def next_mult(scheme: str, l_streak: int, w_streak: int) -> float:
    if scheme == "FLAT":
        return 1.0
    if scheme == "MART_UNCAP":
        return float(2 ** min(l_streak, 16))
    if scheme == "MART_CAP2":
        return 2.0 if l_streak >= 1 else 1.0
    if scheme == "MART_CAP4":
        return float(min(4, 2 ** l_streak))
    if scheme == "MART_SOFT":
        return [1.0, 1.35, 1.75, 2.25][min(l_streak, 3)]
    if scheme == "ANTI_MART":
        return [1.0, 1.5, 2.0][min(w_streak, 2)]
    if scheme == "DD_SHIELD":
        return 0.5 if l_streak >= 3 else 1.0
    return 1.0


def replay_chronological(
    trades: pd.DataFrame,
    *,
    scheme: str,
    mode: str,           # "PER_LANE" | "GLOBAL"
    start_eq: float = 5000.0,
    base_unit_pct: float = 0.005,  # 0.50% = $25 initial 1R
    r_col: str = "r10",
    compounding: bool = False,
) -> dict[str, Any]:
    """Note: because martingale multiplies AFTER a trade closes (causal state at closed_ts),
    we sort strictly by xt (closing timestamp) or reset upon observed realized loss.
    For realism across overlapping positions, track realized closed streak at entry time `ts_entry`!
    """
    # Exact causal simulation: at entry `ts_entry`, check closed outcomes with `xt <= ts_entry`!
    tr = trades.sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    closed_events: list[tuple[int, str, float]] = []  # (xt, lane, pnl_r)
    pending_close: list[tuple[int, str, float, float]] = []  # (xt, lane, r_val, risk_usd)
    # Chronological timeline combining entries & exits!
    ev_in = [(int(r["ts_entry"]), 1, i, r) for i, r in tr.iterrows()]
    ev_out = [(int(r["xt"]), 0, i, r) for i, r in tr.iterrows()]
    events = sorted(ev_in + ev_out, key=lambda x: (x[0], x[1]))

    eq = start_eq
    hw = start_eq
    max_dd_pct = 0.0
    ruined = False
    ruin_at = -1
    max_risk_usd = 0.0
    ls_lane: dict[str, int] = {}
    ws_lane: dict[str, int] = {}
    ls_glob = 0
    ws_glob = 0
    risk_by_idx: dict[int, float] = {}
    day_pnl: dict[int, float] = {}

    for ts_ev, kind, idx, row in events:
        lane = str(row["lane"])
        if kind == 1:  # ENTRY
            if ruined:
                risk_by_idx[idx] = 0.0
                continue
            ls = ls_glob if mode == "GLOBAL" else ls_lane.get(lane, 0)
            ws = ws_glob if mode == "GLOBAL" else ws_lane.get(lane, 0)
            mult = next_mult(scheme, ls, ws)
            base_usd = (eq * base_unit_pct) if compounding else (start_eq * base_unit_pct)
            r_usd = max(1.0, base_usd * mult)
            r_usd = min(r_usd, eq * 1.0)  # cannot risk more than 100% remaining account equity on isolated trade
            risk_by_idx[idx] = r_usd
            max_risk_usd = max(max_risk_usd, r_usd)
        else:  # EXIT
            r_usd = risk_by_idx.get(idx, 0.0)
            if r_usd <= 0.0:
                continue
            rv = float(row[r_col])
            pnl = rv * r_usd
            eq += pnl
            d = int(ts_ev // 86400)
            day_pnl[d] = day_pnl.get(d, 0.0) + pnl
            hw = max(hw, eq)
            dd_pct = (eq - hw) / hw * 100.0
            if dd_pct < max_dd_pct:
                max_dd_pct = dd_pct
            if eq <= 50.0 or dd_pct <= -80.0:
                ruined = True
                if ruin_at < 0:
                    ruin_at = len(day_pnl)
            # Update streak counters cleanly from closed PnL
            if rv > 0.0:
                ws_glob += 1; ls_glob = 0
                ws_lane[lane] = ws_lane.get(lane, 0) + 1; ls_lane[lane] = 0
            else:
                ls_glob += 1; ws_glob = 0
                ls_lane[lane] = ls_lane.get(lane, 0) + 1; ws_lane[lane] = 0

    all_d = np.arange(int(tr["xt"].min() // 86400), int(tr["xt"].max() // 86400) + 1)
    d_arr = np.array([day_pnl.get(int(d), 0.0) for d in all_d], dtype=float)
    d_ret = d_arr / start_eq
    sh = float(d_ret.mean() / d_ret.std(ddof=1) * np.sqrt(365.0)) if d_ret.std(ddof=1) > 0 else 0.0
    return {
        "end_eq": eq, "ret_pct": (eq / start_eq - 1.0) * 100.0,
        "max_dd_pct": max_dd_pct, "worst_day": float(d_arr.min()),
        "max_risk_usd": max_risk_usd, "ruined": ruined, "sh": sh,
        "calmar": ((eq / start_eq - 1.0) * 100.0) / max(0.5, abs(max_dd_pct)),
    }


def mc_martingale_eval(
    r_seq: np.ndarray,
    *,
    scheme: str,
    n_paths: int = 10000,
    start_eq: float = 5000.0,
    base_pct: float = 0.005,
    trades_per_day: float = 3.2,
    seed: int = 42,
) -> dict[str, float]:
    """10,000x trade-level IID bootstrap simulating BrightFunded 2-Step AND 1Y Self-Funded Ruin."""
    rng = np.random.default_rng(seed)
    n_pool = len(r_seq)

    # Simulate BrightFunded 2-Step (Phase 1 +8% / $400, Phase 2 +5% / $250, Daily -4% / $200, Static Max -8% / $400, >=3 prof days >=0.5%)
    pass_cnt = fail_daily = fail_max = 0
    days_pass = []
    # Also simulate 1-year (1160 trades) Self-Funded ruin & median return
    ruin_1y = 0
    end_eqs = np.empty(n_paths, dtype=float)
    mdds = np.empty(n_paths, dtype=float)

    batch = int(round(trades_per_day))
    for p in range(n_paths):
        # 1) 1-Year Self-Funded (1,000 sequential trades)
        idxs = rng.integers(0, n_pool, size=1000)
        eq = start_eq; hw = start_eq; mdd = 0.0; ls = ws = 0; ru = False
        for rv in r_seq[idxs]:
            mult = next_mult(scheme, ls, ws)
            rk = min(eq, max(1.0, eq * base_pct * mult))
            eq += float(rv) * rk
            hw = max(hw, eq)
            dd = (eq - hw) / hw * 100.0
            if dd < mdd: mdd = dd
            if eq <= 250.0 or dd <= -60.0:
                ru = True; eq = max(0.0, eq); break
            if rv > 0: ws += 1; ls = 0
            else: ls += 1; ws = 0
        end_eqs[p] = eq; mdds[p] = mdd
        if ru: ruin_1y += 1

        # 2) BrightFunded 2-Step Challenge
        phase = 1; eq_p = 5000.0; ls = ws = 0; p_days = 0; failed = False
        for day in range(1, 181):
            d_idxs = rng.integers(0, n_pool, size=batch)
            d_start = eq_p; d_pnl = 0.0
            for rv in r_seq[d_idxs]:
                mult = next_mult(scheme, ls, ws)
                rk = min(eq_p, max(1.0, 5000.0 * base_pct * mult))
                pnl = float(rv) * rk
                eq_p += pnl; d_pnl += pnl
                if rv > 0: ws += 1; ls = 0
                else: ls += 1; ws = 0
                if (eq_p - 5000.0) / 5000.0 <= -0.08:
                    fail_max += 1; failed = True; break
                if d_pnl / d_start <= -0.04:
                    fail_daily += 1; failed = True; break
            if failed: break
            if d_pnl / d_start >= 0.005: p_days += 1
            if phase == 1 and eq_p >= 5400.0 and p_days >= 3:
                phase = 2; eq_p = 5000.0; ls = ws = 0; p_days = 0
            elif phase == 2 and eq_p >= 5250.0 and p_days >= 3:
                pass_cnt += 1; days_pass.append(day); break

    return {
        "ruin_1y_pct": 100.0 * ruin_1y / n_paths,
        "med_end_1y": float(np.median(end_eqs)),
        "p10_end_1y": float(np.percentile(end_eqs, 10)),
        "p95_mdd_1y": float(np.percentile(mdds, 5)),
        "bf_pass_pct": 100.0 * pass_cnt / n_paths,
        "bf_fail_daily_pct": 100.0 * fail_daily / n_paths,
        "bf_fail_max_pct": 100.0 * fail_max / n_paths,
        "bf_med_days": float(np.median(days_pass)) if days_pass else 999.0,
    }


def main() -> None:
    print("Loading 542d ALL33 + 30M/ 100% OI merge for Martingale vs Anti-Martingale Study...", flush=True)
    raw30, pre30 = {}, {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_pre_30m, sym, 10500): sym for sym in ALL33}
        for fut in concurrent.futures.as_completed(futs):
            pre30[futs[fut]] = fut.result()[1]
    for sym in ALL33:
        df = pd.read_parquet(
            DATA_ROOT / f"{sym}_m30.parquet",
            columns=["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd", "fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "oi_usd"],
        ).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        p30 = DATA_ROOT / "30M" / f"{sym}.parquet"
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

    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)
    c1h = build_tf_cache(raw30, pre30, mult=2, bar_sec=3600, z_win=144, ma_span=1100)
    c4h = build_tf_cache(raw30, pre30, mult=8, bar_sec=14400, z_win=36, ma_span=275)
    c6h = build_tf_cache(raw30, pre30, mult=12, bar_sec=21600, z_win=24, ma_span=183)
    for mult, cc in ((2, c1h), (8, c4h), (12, c6h)):
        for sym in ALL33:
            p = resample_pre_n(pre30[sym], mult)
            cc[sym]["mas"] = {"S45d": cc[sym]["sma"], "E233": ema_dist_pct(p, cc[sym]["cl"], 233)}
            cc[sym]["medv20"] = pd.Series(cc[sym]["qv"]).rolling(20, min_periods=10).median().to_numpy()

    piv4 = {sym: extract_causal_pivots(c4h[sym]["hi"], c4h[sym]["lo"], k=3) for sym in ALL33}
    sigs = extract_signals_brk(c4h, c6h, piv4)

    sp_25 = build_sp_sma2200_raw(raw30, pre30)
    sp_25 = sp_25[sp_25.sym.isin(OV25)].copy()
    l1 = c8_funded_trades(sp_25, max_open=8)

    l2_raw, _ = eval_exit_scheme(sigs["L2"], all_days, cd_sec=43200, max_bars=120, tp_r=2.0, be_trig_r=99.0, trail_trig_r=99.0)
    l2 = c8_funded_trades(l2_raw, max_open=8, cd_sec=43200)
    l3_raw, _ = eval_exit_scheme(sigs["L3"], all_days, cd_sec=0, max_bars=120, tp_r=3.0, be_trig_r=99.0, trail_trig_r=99.0)
    l3 = c8_funded_trades(l3_raw, max_open=8)
    l4_raw, _ = eval_exit_scheme(sigs["L4"], all_days, cd_sec=0, max_bars=80, tp_r=2.0, be_trig_r=99.0, trail_trig_r=99.0)
    l4 = c8_funded_trades(l4_raw, max_open=8)
    l5_raw, _ = eval_exit_scheme(sigs["L5"], all_days, cd_sec=0, max_bars=120, tp_r=3.0, be_trig_r=99.0, trail_trig_r=99.0)
    l5 = c8_funded_trades(l5_raw, max_open=8)

    tl_1h_fast = build_tl_levels(c1h, piv_k=3, min_sep=4, max_age=140)
    tl_4h_out = build_tl_levels(c4h, piv_k=3, min_sep=4, max_age=160)
    l6_raw = run_nested_wedge(tl_4h_out, 14400, tl_1h_fast, 3600, c1h, 3600, mode="APEX_REJ_BRK", ma_key="S45d", trend_mode="with_trend", steep_mult=1.5, near_cap_pct=999.0, req_liq=True, liq_win=24, w9_flow=True, vol_mult=0.0, exit_mode="FIXED_3R", max_bars=240)
    l6 = c8_funded_trades(l6_raw, max_open=8)

    lanes = [("L1_SP2200", l1), ("L2_4H_S275", l2), ("L3_4H_W9B", l3), ("L4_6H_W9B", l4), ("L5_4H_TL", l5), ("L6_NEST", l6)]
    print("\n=== 1. EMPIRICAL STREAK ANATOMY PER LANE & 6-LANE PORTFOLIO (542d REALIZED C8 TRADES) ===", flush=True)
    all_parts = []
    for nm, df in lanes:
        df = df.copy(); df["lane"] = nm
        all_parts.append(df[["sym", "side", "ts_entry", "xt", "r10", "r20", "lane"]])
        st = streak_stats(df["r10"].to_numpy(float))
        print(f"  {nm:12s} | N={st['n']:4d} WR={st['wr']:4.1f}% PF={st['pf']:4.2f} Sum={st['sum_r']:+6.1f}R | MaxWinStrk={st['max_ws']:2d} | MaxLossStrk={st['max_ls']:2d} (P95={st['p95_ls']:.1f}) | 2^k Mult={st['peak_2k']:6d}x", flush=True)

    comb = pd.concat(all_parts, ignore_index=True).sort_values(["xt", "ts_entry", "sym"]).reset_index(drop=True)
    stc = streak_stats(comb["r10"].to_numpy(float))
    print(f"  {'ALL_6_PORT':12s} | N={stc['n']:4d} WR={stc['wr']:4.1f}% PF={stc['pf']:4.2f} Sum={stc['sum_r']:+6.1f}R | MaxWinStrk={stc['max_ws']:2d} | MaxLossStrk={stc['max_ls']:2d} (P95={stc['p95_ls']:.1f}) | 2^k Mult={stc['peak_2k']:6d}x", flush=True)

    print("\n=== 2. CHRONOLOGICAL $5,000 ACCOUNT REPLAY OVER 542d (FIXED $25 BASE & 0.50% COMPOUNDED, EXACT 10bp) ===", flush=True)
    configs = [
        ("Flat 1.0x ($25 fixed base)",                "FLAT",       "GLOBAL",   False),
        ("Flat 1.0x (0.50% eq compounding)",          "FLAT",       "GLOBAL",   True),
        ("Martingale 2^k GLOBAL (uncapped)",          "MART_UNCAP", "GLOBAL",   False),
        ("Martingale 2^k PER-LANE (uncapped)",        "MART_UNCAP", "PER_LANE", False),
        ("Martingale 2-Step Cap (1x->2x, Per-Lane)",  "MART_CAP2",  "PER_LANE", False),
        ("Martingale 3-Step Cap (1x->2x->4x, Lane)",  "MART_CAP4",  "PER_LANE", False),
        ("Soft Prog (1->1.35->1.75->2.25, Lane)",     "MART_SOFT",  "PER_LANE", False),
        ("Anti-Martingale (1->1.5->2x WINS, Lane)",   "ANTI_MART",  "PER_LANE", True),
        ("DD-Shield (1x; 0.5x >=3 losses, Lane)",     "DD_SHIELD",  "PER_LANE", True),
    ]
    for lbl, sch, md, cmpd in configs:
        res = replay_chronological(comb, scheme=sch, mode=md, start_eq=5000.0, base_unit_pct=0.005, r_col="r10", compounding=cmpd)
        r_tag = "RUINED!" if res["ruined"] else "ALIVE  "
        print(f"  {lbl:42s} | {r_tag} End=${res['end_eq']:9,.0f} ({res['ret_pct']:+7.1f}%) | MaxDD={res['max_dd_pct']:+6.1f}% | WorstD=${res['worst_day']:7,.0f} | MaxRisk=${res['max_risk_usd']:7,.0f} | Sh={res['sh']:5.2f} Cal={res['calmar']:5.2f}", flush=True)

    print("\n=== 3. STRESS TEST AT 20bp+0.15R (SLIPPAGE SHOCK) — $5,000 REPLAY ===", flush=True)
    for lbl, sch, md, cmpd in configs:
        res = replay_chronological(comb, scheme=sch, mode=md, start_eq=5000.0, base_unit_pct=0.005, r_col="r20", compounding=cmpd)
        r_tag = "RUINED!" if res["ruined"] else "ALIVE  "
        print(f"  {lbl:42s} | {r_tag} End=${res['end_eq']:9,.0f} ({res['ret_pct']:+7.1f}%) | MaxDD={res['max_dd_pct']:+6.1f}% | WorstD=${res['worst_day']:7,.0f} | MaxRisk=${res['max_risk_usd']:7,.0f}", flush=True)

    print("\n=== 4. 10,000x MONTE CARLO: BRIGHTFUNDED $5K 2-STEP PROP & 1,000-TRADE SELF-FUNDED RUIN ===", flush=True)
    r_pool = comb["r10"].to_numpy(float)
    for lbl, sch in [
        ("Flat 1.0x (0.50%)",                "FLAT"),
        ("Uncapped Martingale 2^k (0.50%)",  "MART_UNCAP"),
        ("Martingale 2-Step 1->2x (0.50%)",  "MART_CAP2"),
        ("Martingale 3-Step 1->2->4x (0.5%)", "MART_CAP4"),
        ("Soft Prog 1->2.25x (0.50%)",       "MART_SOFT"),
        ("Anti-Martingale 1->1.5->2x (0.5%)", "ANTI_MART"),
        ("DD-Shield 0.5x@3L (0.50%)",        "DD_SHIELD"),
    ]:
        mc = mc_martingale_eval(r_pool, scheme=sch, n_paths=10000, start_eq=5000.0, base_pct=0.005, trades_per_day=3.2, seed=42)
        print(f"  {lbl:36s} | 1Y Ruin={mc['ruin_1y_pct']:5.1f}% MedEnd=${mc['med_end_1y']:8,.0f} P10End=${mc['p10_end_1y']:7,.0f} P95DD={mc['p95_mdd_1y']:+5.1f}% | BF Pass={mc['bf_pass_pct']:5.1f}% FailD={mc['bf_fail_daily_pct']:4.1f}% FailMax={mc['bf_fail_max_pct']:4.1f}% MedD={mc['bf_med_days']:4.0f}d", flush=True)


if __name__ == "__main__":
    main()
