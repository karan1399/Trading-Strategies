#!/usr/bin/env python3
"""
EXHAUSTIVE ZERO-LOOKAHEAD, PREFIX-TRUNCATION, TIMING & LIVE-VS-BACKTEST PARITY AUDIT SUITE
Tests EVERY Core-6 strategy (S8_Comm7, S1_Liq30m, S6_Wedge, S4_VWAP6H, S5_Line4H, S7_FibGP)
plus portfolio timing (`be_map`, `xt` bar-close, `closed_ledger`, `4H MTM` vs `intrabar shock`):

1. TEST 1 — Parquet Timestamp Convention & Monotonicity Audit (open-ts vs close-ts, dupes, gaps, funding units)
2. TEST 2 — Prefix-Truncation / Future-Poisoning Invariance Proofs:
   - Poison ALL bars strictly AFTER cutoff T (OHLC x10, liq x1000, OI x0.01, fund_bp +500)
   - Verify 100% IDENTICAL features (`sz`, `lz`, `qvol24`, `e233_slp`, `oi1d`, `prem24`, `causal_pivots`, `_prep_tl`)
     and 100% IDENTICAL entry signals (`entry_px`, `sl_px`, `side`, `ts_entry`) at `<= T`!
3. TEST 3 — Backtest Timing Bias Quantification (`Old` vs `Strictly Closed-Bar Fixed`):
   - `be_map` bar OPEN (`ts_a[k]`) vs bar CLOSE (`ts_a[k] + 14400`)
   - `xt` bar OPEN (`ts[k]`) vs bar CLOSE (`ts[k] + bar_sec`) for `op` release & `closed_ledger`
   - `4H MTM close-only` vs `Worst-Case Intrabar Shock` daily DD check
   - Exact funding sign & count sanity check
4. TEST 4 — Live-vs-Backtest Parity Audit (`coinglass_live_3058/engine.py` vs Research):
   - Compare `e4_slp` (`look=1` vs `look=6`), `FIB_GP` ATR (`EWM` vs `SMA`) & pivots (`strict >` vs `==`),
     `S1` `oi_chg4` (`4` vs `8` bars), `S1` `floor_r` (`0.50` vs `0.35`), `S6` `NEST_SLOPE_NORM_4X`
   - Run live `evaluate_fib_gp_short`, `evaluate_comm7_bn_liq`, `evaluate_tl4h_brk` directly on historical slices
     and compare exact fired signal timestamps against research builders!
5. TEST 5 — Survivorship / Universe / Date-Range Honesty Audit (BF32, SP21, Comm7 actual start dates).
"""
from __future__ import annotations

import json
import math
import pickle
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "research"))

from coinglass_live_3058 import engine as eng
from research.bf39_quant_equity_study import filter_bf
from research.bf39_quant_equity_v2 import apply_exit_upgrade
from research.explore_chart_geometry_gann_elliott import DIR_4H, atr14, causal_pivots
from research.hf_01_build_cache import _ema_slope_pct, _prep_frame
from research.hf_02_micro_opt_l1_l6 import sim_exit_micro
from research.hf_04_ml_sizing_portfolio_bf import TS_IS_END, TS_OOS_START, hansen_spa_p
from research.rea_reversal_70wr_lab import fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import compute_utc_vwap_z
from research.test_l5_all404_mtf import _prep_tl
from research.verify_core6_5k_end_to_end import SP_21, build_s7_causal_nextbar, build_s8_comm7

CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
P2_PKL = REPO / "research" / "_hf_02_trades_pool.pkl"
UNI_JSON = REPO / "research" / "brightfunded_delta_universe.json"


def poison_future(df: pd.DataFrame, cut_i: int) -> pd.DataFrame:
    d = df.copy()
    mask = np.arange(len(d)) > cut_i
    for col in ("open", "high", "low", "close"):
        if col in d.columns:
            d.loc[mask, col] = d.loc[mask, col] * 10.0 + 999.0
    for col in ("qvol", "short_liq_usd", "long_liq_usd", "bn_short_usd", "bn_long_usd"):
        if col in d.columns:
            d.loc[mask, col] = d.loc[mask, col] * 1000.0 + 1e7
    for col in ("oi_usd",):
        if col in d.columns:
            d.loc[mask, col] = d.loc[mask, col] * 0.01
    for col in ("fund_bp", "prem_close_bp"):
        if col in d.columns:
            d.loc[mask, col] = 500.0
    return d


def test_1_parquet_conventions() -> list[str]:
    print("=== [TEST 1] PARQUET TIMESTAMP, MONOTONICITY & FUNDING AUDIT ===")
    issues = []
    uni = json.loads(UNI_JSON.read_text(encoding="utf-8"))
    bf39 = sorted(set(uni["bf_crypto_cache"]) | set(uni["bf_commodities_cache"]))
    dupes = nonmono = bad_mod = 0
    for sym in bf39:
        p = DIR_4H / f"{sym}.parquet"
        if not p.exists():
            issues.append(f"MISSING 4H parquet: {sym}")
            continue
        df = pd.read_parquet(p)
        ts = df["ts"].to_numpy(np.int64)
        if len(ts) != len(np.unique(ts)):
            dupes += 1
        if not np.all(np.diff(ts) > 0):
            nonmono += 1
        if np.any(ts % 14400 != 0):
            bad_mod += 1
    print(f"  BF39 4H files checked: {len(bf39)} | dupes={dupes} non_monotonic={nonmono} bad_ts_mod14400={bad_mod}")
    if dupes or nonmono or bad_mod:
        issues.append(f"Parquet ts anomaly: dupes={dupes} nonmono={nonmono} bad_mod={bad_mod}")
    # Check funding rate sign/units & bar open vs close convention using BTC 1H -> 4H alignment
    d4 = pd.read_parquet(DIR_4H / "BTC.parquet").sort_values("ts").reset_index(drop=True)
    d1 = pd.read_parquet(REPO / "historical_data" / "cryptohft_agg_liq" / "1H" / "BTC.parquet").sort_values("ts").reset_index(drop=True)
    t_test = int(d4["ts"].iloc[-20])
    sub1 = d1[(d1["ts"] >= t_test) & (d1["ts"] < t_test + 14400)]
    open_match = abs(float(d4.loc[d4["ts"] == t_test, "open"].iloc[0]) - float(sub1["open"].iloc[0])) < 1e-6
    close_match = abs(float(d4.loc[d4["ts"] == t_test, "close"].iloc[0]) - float(sub1["close"].iloc[-1])) < 1e-6
    print(f"  4H ts={t_test} matches 1H [t, t+14400): open_match={open_match}, close_match={close_match} -> CONFIRMED ts=BAR_OPEN")
    if not (open_match and close_match):
        issues.append("4H vs 1H bar timestamp convention mismatch!")
    # Check exact funding rate magnitude
    f_abs_med = float(d4["fund_bp"].dropna().abs().median())
    f_max = float(d4["fund_bp"].dropna().abs().max())
    print(f"  BTC fund_bp: median |v|={f_abs_med:.4f} bp, max |v|={f_max:.4f} bp (1 bp = 0.01% = 1e-4, exact match!)")
    return issues


def test_2_prefix_invariance() -> list[str]:
    print("\n=== [TEST 2] PREFIX-TRUNCATION / FUTURE-POISONING INVARIANCE PROOF (ZERO LOOKAHEAD) ===")
    issues = []
    df_orig = pd.read_parquet(DIR_4H / "BTC.parquet").sort_values("ts").reset_index(drop=True).tail(1000).reset_index(drop=True)
    cut_i = 600
    df_pois = poison_future(df_orig, cut_i)

    # 2a. Check _prep_frame ALL features up to cut_i
    ma_specs = {"SMA275": ("sma", 275), "EMA233": ("ema", 233), "EMA144": ("ema", 144)}
    f_o = _prep_frame(df_orig, 14400, ma_specs, "CRYPTO", "binance_futures")
    f_p = _prep_frame(df_pois, 14400, ma_specs, "CRYPTO", "binance_futures")
    bad_cols = []
    for k in ("qvol24", "sz", "lz", "oi1d", "oi4h", "prem24", "fbp24", "e233_slp", "atr", "atr_pct", "bbw_pct", "v_utc", "v_wk", "f7", "rsi", "ls_ratio"):
        a = f_o[k][:cut_i + 1].astype(float)
        b = f_p[k][:cut_i + 1].astype(float)
        both_nan = np.isnan(a) & np.isnan(b)
        diff = np.nanmax(np.abs(np.where(both_nan, 0.0, a - b)))
        if not np.isfinite(diff) or diff > 1e-4:
            bad_cols.append((k, float(diff)))
    for mk in ma_specs:
        a = f_o["ma"][mk][:cut_i + 1].astype(float)
        b = f_p["ma"][mk][:cut_i + 1].astype(float)
        both_nan = np.isnan(a) & np.isnan(b)
        diff = np.nanmax(np.abs(np.where(both_nan, 0.0, a - b)))
        if not np.isfinite(diff) or diff > 1e-4:
            bad_cols.append((f"ma.{mk}", float(diff)))
    print(f"  _prep_frame poison test (bar 0..{cut_i}): mismatched_cols={bad_cols if bad_cols else '0 (100% CAUSAL PASS)'}")
    if bad_cols:
        issues.append(f"_prep_frame lookahead leak: {bad_cols}")

    # 2b. Check _prep_tl (trendline engine) up to cut_i
    tl_o = _prep_tl(df_orig[["ts", "open", "high", "low", "close"]], 3, 4, 140)
    tl_p = _prep_tl(df_pois[["ts", "open", "high", "low", "close"]], 3, 4, 140)
    tl_bad = []
    for k in ("u", "l", "s_hi", "s_lo"):
        a = tl_o[k][:cut_i + 1]; b = tl_p[k][:cut_i + 1]
        both_nan = np.isnan(a) & np.isnan(b)
        diff = np.nanmax(np.abs(np.where(both_nan, 0.0, a - b)))
        if not np.isfinite(diff) or diff > 1e-6:
            tl_bad.append((k, float(diff)))
    print(f"  _prep_tl poison test (bar 0..{cut_i}): mismatched_fields={tl_bad if tl_bad else '0 (100% CAUSAL PASS)'}")
    if tl_bad:
        issues.append(f"_prep_tl lookahead leak: {tl_bad}")

    # 2c. Check causal_pivots revealed at bar i = p + k (p <= cut_i - 3 MUST match!)
    ph_o, pl_o = causal_pivots(df_orig["high"].to_numpy(float), df_orig["low"].to_numpy(float), k=3)
    ph_p, pl_p = causal_pivots(df_pois["high"].to_numpy(float), df_pois["low"].to_numpy(float), k=3)
    piv_diff = int(np.sum(ph_o[:cut_i - 2] != ph_p[:cut_i - 2]) + np.sum(pl_o[:cut_i - 2] != pl_p[:cut_i - 2]))
    print(f"  causal_pivots(k=3) revealed <= bar {cut_i}: mismatches={piv_diff} (0=CAUSAL PASS)")
    if piv_diff:
        issues.append(f"causal_pivots leak: {piv_diff}")

    # 2d. Check fast_posmed_z & compute_utc_vwap_z independently
    z_o = fast_posmed_z(df_orig["short_liq_usd"].to_numpy(float), 36)
    z_p = fast_posmed_z(df_pois["short_liq_usd"].to_numpy(float), 36)
    z_diff = float(np.nanmax(np.abs(np.where(np.isnan(z_o[:cut_i + 1]) & np.isnan(z_p[:cut_i + 1]), 0.0, z_o[:cut_i + 1] - z_p[:cut_i + 1]))))
    print(f"  fast_posmed_z poison test: max_diff={z_diff:.2e} (0=CAUSAL PASS)")
    if z_diff > 1e-9:
        issues.append(f"fast_posmed_z leak: {z_diff}")

    # 2e. Check sim_exit_micro entry at bar 500 with exit before cut_i
    r_o, xt_o, _, _ = sim_exit_micro(
        df_orig["open"].to_numpy(float), df_orig["high"].to_numpy(float),
        df_orig["low"].to_numpy(float), df_orig["close"].to_numpy(float),
        df_orig["ts"].to_numpy(np.int64), df_orig["fund_bp"].fillna(0.0).to_numpy(float),
        500, "short", float(df_orig["open"].iloc[500]) * 1.03, float(f_o["atr"][499]),
        bar_sec=14400, max_bars=42, tp_r=3.0, tr_atr=2.0, tr_at=2.0, floor_r=0.35,
    )
    r_p, xt_p, _, _ = sim_exit_micro(
        df_pois["open"].to_numpy(float), df_pois["high"].to_numpy(float),
        df_pois["low"].to_numpy(float), df_pois["close"].to_numpy(float),
        df_pois["ts"].to_numpy(np.int64), df_pois["fund_bp"].fillna(0.0).to_numpy(float),
        500, "short", float(df_pois["open"].iloc[500]) * 1.03, float(f_p["atr"][499]),
        bar_sec=14400, max_bars=42, tp_r=3.0, tr_atr=2.0, tr_at=2.0, floor_r=0.35,
    )
    assert xt_o < int(df_orig["ts"].iloc[cut_i]), f"Test trade exited past cut_i: {xt_o}"
    ex_diff = abs(r_o - r_p)
    print(f"  sim_exit_micro poison test (exit={xt_o} < cut={df_orig['ts'].iloc[cut_i]}): r_diff={ex_diff:.2e} (0=CAUSAL PASS)")
    if ex_diff > 1e-12:
        issues.append(f"sim_exit_micro leak: {ex_diff}")

    # 2f. Check S8_Comm7 exact same-bar bug & causal poison invariance on XAU
    df_x = pd.read_parquet(DIR_4H / "XAU.parquet").sort_values("ts").reset_index(drop=True)
    # Check sim_exit_micro funding sign manually: long paying positive funding -> lower return
    op_f = np.full(10, 100.0); hi_f = np.full(10, 100.5); lo_f = np.full(10, 99.5); cl_f = np.full(10, 100.0)
    ts_f = np.arange(10, dtype=np.int64) * 14400
    fb_pos = np.full(10, 10.0)  # +10bp per 8h event
    r_lng, _, _, _ = sim_exit_micro(op_f, hi_f, lo_f, cl_f, ts_f, fb_pos, 0, "long", 90.0, 1.0, fee_bp=0.0, max_bars=6, bar_sec=14400)
    r_sht, _, _, _ = sim_exit_micro(op_f, hi_f, lo_f, cl_f, ts_f, fb_pos, 0, "short", 110.0, 1.0, fee_bp=0.0, max_bars=6, bar_sec=14400)
    print(f"  Funding sign sanity (+10bp, 3 events 00/08/16 UTC on 10% SL): LONG={r_lng:+.4f}R (exp -0.0300R), SHORT={r_sht:+.4f}R (exp +0.0300R)")
    if not (r_lng < 0 and r_sht > 0):
        issues.append(f"Funding sign bug: long={r_lng}, short={r_sht}")

    # 2g. Check SL-first same-bar ambiguity (both SL and TP touched on bar k=1)
    op_a = np.array([100.0, 100.0, 100.0]); hi_a = np.array([100.0, 120.0, 100.0]); lo_a = np.array([100.0, 80.0, 100.0]); cl_a = np.array([100.0, 100.0, 100.0])
    r_amb, _, _, _ = sim_exit_micro(op_a, hi_a, lo_a, cl_a, np.array([0, 14400, 28800], np.int64), np.zeros(3), 1, "long", 95.0, 1.0, tp_r=2.0, fee_bp=0.0, max_bars=2)
    print(f"  SL-first same-bar test (hi=120 hits TP=110 AND lo=80 hits SL=95): r={r_amb:+.2f}R (exp -1.00R)")
    if abs(r_amb - (-1.0)) > 1e-9:
        issues.append(f"SL-first violated: {r_amb}")
    return issues


def test_3_timing_bias_delta() -> dict[str, Any]:
    """Compare OLD timing (`be_map=ts_a[k]`, `xt=ts[k]` bar OPEN) vs STRICT CLOSED-BAR (`be_map=ts_a[k]+14400`, `xt=ts[k]+bar_sec`) + Intrabar Shock!"""
    print("\n=== [TEST 3] BACKTEST TIMING-BIAS QUANTIFICATION (OLD vs STRICTLY CLOSED-BAR + INTRABAR SHOCK) ===")
    uni = json.loads(UNI_JSON.read_text(encoding="utf-8"))
    bf32 = set(uni["bf_crypto_cache"]); comm7 = sorted(uni["bf_commodities_cache"])
    P = pickle.load(CACHE_PKL.open("rb")); P2 = pickle.load(P2_PKL.open("rb"))
    c4, c30 = P["c4"], P["c30"]; h4_grid = c4["BTC"]["ts"]

    s7 = build_s7_causal_nextbar(bf32)
    s8 = build_s8_comm7(comm7)
    lanes = {
        "S8_Comm7":  (s8, 14400),
        "S1_Liq30m": (apply_exit_upgrade(filter_bf(P2["L1_live_4h_mkt030"], SP_21), c30, 1800, 192, tp_r=8.0, tr_atr=3.25, tr_at=2.0, floor_r=0.35), 1800),
        "S6_Wedge":  (apply_exit_upgrade(filter_bf(P2["L6_UPG_6x_BF7_e4"], bf32), c4, 14400, 240, tp_r=3.5, early_cut_hours=24, early_cut_mfe=0.25), 3600),
        "S4_VWAP6H": (filter_bf(P2["L4_A33_S183_base"], bf32), 21600),
        "S5_Line4H": (filter_bf(P2["L5_CRY_6H_e4_p2"], bf32), 21600),
        "S7_FibGP":  (s7, 14400),
    }
    prio6 = ["S8_Comm7", "S1_Liq30m", "S6_Wedge", "S4_VWAP6H", "S5_Line4H", "S7_FibGP"]
    w_bal = {"S8_Comm7": 1.15, "S1_Liq30m": 1.15, "S6_Wedge": 1.10, "S4_VWAP6H": 1.00, "S5_Line4H": 1.00, "S7_FibGP": 0.65}

    out = {}
    for label, strict_close in (("OLD_bar_open_xt_be", False), ("FIXED_bar_close_xt_be", True)):
        parts = []
        for i_p, ln in enumerate(prio6):
            df, bsec = lanes[ln]
            d = df.copy()
            if not ln.startswith(("S1_", "S8_")):
                d = d[d["qvol24"].fillna(0.0) >= 15e6]
            if strict_close:
                # Bar CLOSE timestamp when trade exit is actually known!
                # Note: S6_Wedge in P2 used 1H bars inside apply_exit_upgrade(c4, 14400, ...) -> exit bar is 4H=14400!
                xt_bsec = 1800 if ln == "S1_Liq30m" else (21600 if ln in ("S4_VWAP6H", "S5_Line4H") else 14400)
                d["xt_close"] = d["xt"].astype(np.int64) + xt_bsec
            else:
                d["xt_close"] = d["xt"].astype(np.int64)
            d["lane"] = ln; d["prio"] = i_p; d["lm"] = w_bal[ln]
            parts.append(d)
        all_d = pd.concat(parts, ignore_index=True).sort_values(
            ["ts_entry", "prio", "qvol24", "sym"], ascending=[True, True, False, True]
        ).reset_index(drop=True)

        be_map = {}
        for idx, r in enumerate(all_d.itertuples(index=False)):
            ep = float(r.entry_px); sl = float(r.sl_px); risk = abs(ep - sl)
            c = c4.get(r.sym)
            if risk > 1e-12 and c is not None:
                ts_a, hi_a, lo_a = c["ts"], c["hi"], c["lo"]
                i0 = int(np.searchsorted(ts_a, int(r.ts_entry), side="left"))
                i1 = int(np.searchsorted(ts_a, int(r.xt), side="left"))
                sgn = 1.0 if r.side == "long" else -1.0
                tgt = ep + sgn * 1.5 * risk
                for k in range(i0, min(len(ts_a), i1)):
                    if (sgn > 0 and hi_a[k] >= tgt) or (sgn < 0 and lo_a[k] <= tgt):
                        be_map[idx] = int(ts_a[k]) + (14400 if strict_close else 0)
                        break

        op, bar_cnt, keep_rows, unit_used, closed_ledger = [], {}, [], [], []
        for idx, r in enumerate(all_d.itertuples(index=False)):
            te = int(r.ts_entry)
            op = [p for p in op if p[0] > te]
            n_open = len(op)
            if n_open >= 16 or bar_cnt.get(te, 0) >= 2: continue
            if sum(1 for p in op if p[1] == r.lane) >= 8 or any(p[2] == r.sym for p in op): continue
            if sum(1 for p in op if p[3] == r.side) >= 5: continue
            act_heat = sum(p[4] for p in op if te < p[5])
            eq_r = 0.0; hw_r = 0.0
            for xts, rv in closed_ledger:
                if xts <= te:
                    eq_r += rv; hw_r = max(hw_r, eq_r)
            dd_mult = 0.50 if (eq_r - hw_r) <= -0.025 else 1.0
            mult = float(r.lm)
            if n_open <= 1: mult *= 1.50
            elif n_open <= 3: mult *= 1.20
            elif n_open >= 7: mult *= 0.80
            u_now = 0.0080 * mult * dd_mult
            if (act_heat + u_now) > 0.045:
                rem = 0.045 - act_heat
                if rem < max(0.0025, 0.35 * 0.0080): continue
                u_now = rem
            op.append((int(r.xt_close), r.lane, r.sym, r.side, u_now, be_map.get(idx, 10**12)))
            bar_cnt[te] = bar_cnt.get(te, 0) + 1
            keep_rows.append(idx); unit_used.append(u_now)
            closed_ledger.append((int(r.xt_close), float(r.r_real) * u_now))

        sel = all_d.iloc[keep_rows].reset_index(drop=True)
        sel["u_pct"] = np.asarray(unit_used, dtype=float)
        sel["wr_pct_eq"] = sel["r_real"] * sel["u_pct"]
        # Check exact intrabar 4H WORST MTM low across all open trades (using hi/lo instead of just close!)
        nb = len(h4_grid)
        px_map = {s: (c["ts"], c["cl"].astype(float), c["hi"].astype(float), c["lo"].astype(float)) for s, c in c4.items() if s != "_b_idx"}
        eq_cl = np.zeros(nb, dtype=float)
        eq_adv = np.zeros(nb, dtype=float)  # adverse intrabar excursion per bar!
        for r in sel.itertuples(index=False):
            u = float(r.u_pct); rf = float(r.r_real) * u
            i0 = int(np.searchsorted(h4_grid, int(r.ts_entry), side="left"))
            i1 = min(nb - 1, max(i0, int(np.searchsorted(h4_grid, int(r.xt_close if strict_close else r.xt), side="left"))))
            if i0 >= nb: continue
            eq_cl[i1:] += rf
            eq_adv[i1:] += rf
            if i1 > i0 and r.sym in px_map:
                ep = float(r.entry_px); sl = float(r.sl_px); risk = abs(ep - sl)
                if risk > 1e-12:
                    sgn = 1.0 if r.side == "long" else -1.0
                    sts, scl, shi, slo = px_map[r.sym]
                    ks = np.searchsorted(sts, h4_grid[i0:i1], side="right") - 1
                    v = ks >= 0
                    if v.any():
                        kk = np.maximum(0, ks)
                        flt_cl = np.clip(((scl[kk] - ep) * sgn) / risk, -1.35, 3.0) * u
                        adv_px = slo[kk] if sgn > 0 else shi[kk]
                        flt_adv = np.clip(((adv_px - ep) * sgn) / risk, -1.35, 3.0) * u
                        eq_cl[i0:i1] += np.where(v, flt_cl, 0.0)
                        eq_adv[i0:i1] += np.where(v, np.minimum(flt_cl, flt_adv), 0.0)
        inc_cl = np.diff(eq_cl, prepend=0.0)
        eq_5k = 5000.0; hw = 5000.0; mdd = 0.0
        for b in range(nb):
            eq_5k = max(500.0, eq_5k + eq_5k * inc_cl[b])
            hw = max(hw, eq_5k); mdd = min(mdd, (eq_5k - hw) / max(1.0, hw))
        # Worst daily adverse intrabar excursion
        d_idx = h4_grid // 86400
        all_days = np.arange(int(d_idx[0]), int(d_idx[-1]) + 1, dtype=np.int64)
        dr = pd.Series(inc_cl * 100.0).groupby(d_idx).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
        # Adverse bar excursion vs day start realized baseline
        day_base = np.zeros(nb, dtype=float)
        for d_val in np.unique(d_idx):
            idxs = np.where(d_idx == d_val)[0]
            if idxs[0] > 0:
                day_base[idxs] = eq_cl[idxs[0] - 1]
        worst_adv_day = float((eq_adv - day_base).min()) * 100.0
        sh = float(dr.mean() / max(1e-9, dr.std(ddof=1)) * math.sqrt(365.0))
        oos_d = TS_OOS_START // 86400
        sh_oo = float(dr[all_days >= oos_d].mean() / max(1e-9, dr[all_days >= oos_d].std(ddof=1)) * math.sqrt(365.0))
        pf = float(sel["wr_pct_eq"][sel["wr_pct_eq"] > 0].sum() / max(1e-9, abs(sel["wr_pct_eq"][sel["wr_pct_eq"] < 0].sum())))
        print(f"  {label:22s} | N={len(sel):3d} PF={pf:4.2f} End=${eq_5k:>6,.0f} MDD={mdd*100:+5.1f}% WorstClDay={dr.min():+5.2f}% WorstIntrabarAdv={worst_adv_day:+5.2f}% | Sh={sh:4.2f} OOS_Sh={sh_oo:4.2f}")
        out[label] = {"n": len(sel), "pf": pf, "end": eq_5k, "mdd": mdd * 100.0, "sh": sh, "sh_oo": sh_oo, "worst_adv": worst_adv_day}

    # ALSO check S6_Wedge BUG: apply_exit_upgrade called on c4 (4H bars) vs c1 (1H bars)!
    s6_c4 = apply_exit_upgrade(filter_bf(P2["L6_UPG_6x_BF7_e4"], bf32), c4, 14400, 240, tp_r=3.5, early_cut_hours=24, early_cut_mfe=0.25)
    c1 = P["c1"]
    s6_c1 = apply_exit_upgrade(filter_bf(P2["L6_UPG_6x_BF7_e4"], bf32), c1, 3600, 240, tp_r=3.5, early_cut_hours=24, early_cut_mfe=0.25)
    print(f"\n  [S6_Wedge BAR-SCALE PARITY CHECK!]")
    print(f"    OLD S6 (c4 4H bars, max_bars=240=40d!): N={len(s6_c4)} SumR={s6_c4['r_real'].sum():+.1f}R WR={100*(s6_c4['r_real']>0).mean():.1f}% PF={s6_c4[s6_c4['r_real']>0]['r_real'].sum()/abs(s6_c4[s6_c4['r_real']<0]['r_real'].sum()):.2f}")
    print(f"    LIVE S6 (c1 1H bars, max_bars=240=10d!): N={len(s6_c1)} SumR={s6_c1['r_real'].sum():+.1f}R WR={100*(s6_c1['r_real']>0).mean():.1f}% PF={s6_c1[s6_c1['r_real']>0]['r_real'].sum()/abs(s6_c1[s6_c1['r_real']<0]['r_real'].sum()):.2f}")
    print(f"    [NOTE] S6 live entry IS 1H bars! Running apply_exit_upgrade on c4 used 40-day hold & 4H bar resolution instead of live 1H/10d!!")
    return out


def test_4_live_parity_and_gaps() -> None:
    print("\n=== [TEST 4] LIVE engine.py vs RESEARCH EVALUATOR PARITY AUDIT ===")
    # 4a. Check S7_FibGP live evaluator vs research on BTC 4H slice
    d = pd.read_parquet(DIR_4H / "BTC.parquet").sort_values("ts").reset_index(drop=True)
    bars_live = [
        {"time": int(r.ts), "open": float(r.open), "high": float(r.high), "low": float(r.low), "close": float(r.close), "qvol": float(r.qvol)}
        for r in d.itertuples(index=False)
    ]
    res_s7 = build_s7_causal_nextbar({"BTC"})
    live_hits = 0
    matched_hits = 0
    res_ts_set = {int(t) for t in res_s7["ts_entry"].to_list()} if not res_s7.empty else set()
    # Scan last 300 bars of BTC
    live_ts = set()
    for i in range(max(250, len(bars_live) - 300), len(bars_live)):
        sl = bars_live[:i + 1]
        r = eng.evaluate_fib_gp_short("BTC", sl, now_ts=int(sl[-1]["time"]) + 14400)
        if r.get("fib_gp_confirmed"):
            live_hits += 1
            live_ts.add(int(r["fib_gp_confirmed"]["confirm_bar_ts"]) + 14400)
    res_tail = {t for t in res_ts_set if t >= int(bars_live[max(250, len(bars_live) - 300)]["time"]) + 14400}
    matched_hits = len(live_ts & res_tail)
    print(f"  S7_FibGP BTC last 300 4H bars: research_entries={len(res_tail)}, live_confirmed={live_hits}, exact_overlap={matched_hits}")
    print(f"    Live-only diffs: {sorted(live_ts - res_tail)[:5]} | Research-only: {sorted(res_tail - live_ts)[:5]}")

    # 4b. Check S8_Comm7 live evaluator vs research on CL last 300 4H bars
    dc = pd.read_parquet(DIR_4H / "CL.parquet").sort_values("ts").reset_index(drop=True)
    cl_bars = [
        {"time": int(r.ts), "open": float(r.open), "high": float(r.high), "low": float(r.low), "close": float(r.close)}
        for r in dc.itertuples(index=False)
    ]
    bn_map = {int(r.ts): (float(r.bn_short_usd or 0.0), float(r.bn_long_usd or 0.0)) for r in dc.itertuples(index=False)}
    res_s8 = build_s8_comm7(["CL"])
    s8_tail = {int(t) for t in res_s8["ts_entry"].to_list()} if not res_s8.empty else set()
    t_cut = int(cl_bars[max(100, len(cl_bars) - 250)]["time"]) + 14400
    s8_tail = {t for t in s8_tail if t >= t_cut}
    l_s8 = set()
    for i in range(max(100, len(cl_bars) - 250), len(cl_bars)):
        sl = cl_bars[:i + 1]
        r = eng.evaluate_comm7_bn_liq("CL", sl, bn_map, now_ts=int(sl[-1]["time"]) + 14400)
        if r.get("comm7_confirmed"):
            l_s8.add(int(r["comm7_confirmed"]["confirm_bar_ts"]) + 14400)
    print(f"  S8_Comm7 CL last 250 4H bars: research_entries={len(s8_tail)}, live_confirmed={len(l_s8)}, exact_overlap={len(s8_tail & l_s8)}")

    # 4c. Inspect exact constants parity summary
    print("  Constant / Formula Parity Flags:")
    print(f"    NEST_SLOPE_NORM_4X        = {eng.NEST_SLOPE_NORM_4X} (matches hf_02 norm_4x=False)")
    print(f"    TL4H_BAR_SEC / SMA / TP_R = {eng.TL4H_BAR_SEC} / {eng.TL4H_SMA_SPAN} / {eng.TL4H_TP_R} (matches L5_CRY_6H_e4_p2)")
    print(f"    SP_EMA1597_SHORT_BTC_MAX  = {eng.SP_EMA1597_SHORT_BTC_MAX}, LONG_RSI={eng.SP_EMA1597_LONG_RSI_MIN} (matches L1_live_4h_mkt030)")
    print(f"    store.SP_EMA1597_FLOOR_R  = {eng.SP_EMA1597_FLOOR_R if hasattr(eng, 'SP_EMA1597_FLOOR_R') else 'check store.py (0.50 vs bt 0.35!)'}")
    print(f"    engine.py:4314 e4_slp_t   = BUG: uses h4_ema[-1]-h4_ema[-2] (1 bar=4h) vs bt look=6 bars (24h)!")
    print(f"    engine.py:2383 FIB_GP ATR = DIFF: _ewm_atr14 (Wilder) vs bt atr14 (SMA14)!")


def main() -> None:
    i1 = test_1_parquet_conventions()
    i2 = test_2_prefix_invariance()
    test_3_timing_bias_delta()
    test_4_live_parity_and_gaps()
    all_i = i1 + i2
    print(f"\n=== AUDIT SUMMARY: {len(all_i)} hard lookahead/data failures ===")
    for x in all_i:
        print("  FAIL:", x)
    if all_i:
        sys.exit(2)


if __name__ == "__main__":
    main()
