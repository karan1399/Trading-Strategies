#!/usr/bin/env python3
"""Canonical 1H Event-Driven Mark-to-Market Simulator sharing coinglass_live_3058.core9_rules.

Single chronological 1H clock across all 39 BrightFunded assets (32 crypto + 7 commodities):
  Priority per 1H step: funding -> exits (gap-aware SL-first) -> marks & breach latches -> admissions.
  Imports core9_rules.admit(), evaluate_breaches(), is_stop_risk_free(), cft_day_key_and_boundary() directly
  so live :3058 and replay CANNOT drift.

Built-in anti-leakage proof suite (MUST pass before printing metrics):
  1. Determinism: rerun produces byte-identical ledger & equity series.
  2. Prefix truncation: truncating all 1H data & signals at T produces exact 0.0 diff <= T.
  3. Poison-after-T: 10x prices + 999bp funding after T produces exact 0.0 diff <= T
     (including live 4H PB_Short / BTC_Lag / VolExp_S signal generation!).

Evaluates:
  - Pre-registered 45-cell IS (2025-07-01..2026-03-31) -> OOS (2026-04-21..2026-12-26) sizing grid
    (unit in {0.35, 0.40, 0.45, 0.50, 0.55}%, heat in {3.0, 3.5, 4.0}%, max_open in {10, 12, 16}, max_dir=4)
    ranked IS breach-first, return-second; evaluated ONCE on OOS with Clopper-Pearson 95% upper bounds
    and cumulative trial count m = 519 (prior) + 45 = 564.
  - Zero-trial ablations: Drop VOLEXP (Core 8), Drop VOLEXP+BTC_LAG (Core 7), max_crypto_dir=3,
    max_dir=5, CFT vs BrightFunded daily rule, realized lane risk share, stress cost (+8bp / +0.15R).
  - Gianluca Bruni video concepts tested honestly on the canonical Core-9 stream:
    * Chunk consistency (10 chronological chunks) + PF ex-best-trade
    * Autocorrelation / Conditional Win Rate (WR(W|W) vs WR(W|L) vs uncond, IS vs OOS)
    * Causal GARCH(1,1) 4-regime (Calm/Middle/High/Extreme) bucketing (IS-frozen cuts -> OOS check)
    * DD Shield: 4x $5K weekly-rotated accounts vs 1x $20K single account (exact fees, 80% split, resets)
"""
from __future__ import annotations

import json
import math
import pickle
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import beta as beta_dist

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "research") not in sys.path:
    sys.path.insert(0, str(REPO / "research"))

from coinglass_live_3058 import core9_rules as c9r
from coinglass_live_3058.engine import BF_COMM_7, BF_CRYPTO_32
from research.bf39_quant_equity_study import filter_bf
from research.hf_04_ml_sizing_portfolio_bf import hansen_spa_p
from research.opt_pullback_short_and_portfolio import prep_extra
from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.verify_core6_5k_end_to_end import (
    CACHE_PKL,
    P2_PKL,
    SP_21,
    UNI_JSON,
    build_s7_causal_nextbar,
    build_s8_comm7,
)
from research.x_round3_unbiased_gate import add_r3_features

DATA_1H = REPO / "historical_data" / "cryptohft_agg_liq" / "1H"
DATA_4H = REPO / "historical_data" / "cryptohft_agg_liq" / "4H"
OUT_JSON = REPO / "coinglass_live_3058" / "data" / "runtime" / "canonical_mtm_audit.json"

TS_START = int(pd.Timestamp("2025-07-01T00:00:00Z").timestamp())
TS_IS_END = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())
TS_END = int(pd.Timestamp("2026-12-26T00:00:00Z").timestamp())
TS_POISON = int(pd.Timestamp("2026-06-01T00:00:00Z").timestamp())

PRIOR_TRIALS = 519
GRID_TRIALS = 45


@dataclass(frozen=True)
class Candidate:
    venue: str
    sym: str
    side: str
    is_crypto: bool
    ts_entry: int          # actual causal decision/entry timestamp (sec)
    entry_bar: int         # index into global 1H grid where entry fills
    sl_orig: float
    tp_r: float
    tr_atr: float
    tr_at: float
    floor_r: float
    atr_e: float
    early_cut_bars: int    # in 1H bars
    early_cut_mfe: float
    max_bars: int          # in 1H bars
    qvol24: float
    fee_bp_rt: float       # full round-trip taker fee bps
    sl_slip_r: float       # adverse R slippage when stopped
    swap_bp_8h: float      # commodities swap bps per 8h mark (0 for crypto)
    lane_rank: int
    raw_entry_px: float    # reference only (actual fill is 1H bar open!)


def clopper_pearson_ub95(k: int, n: int) -> float:
    """One-sided 95% upper confidence bound on binomial failure rate k/n."""
    if n <= 0:
        return 1.0
    if k >= n:
        return 1.0
    return float(beta_dist.ppf(0.95, k + 1, n - k))


def load_1h_panel(syms: list[str], grid_ts: np.ndarray) -> dict[str, dict[str, np.ndarray]]:
    """Align 1H OHLC + funding onto single global grid_ts (no forward fill of future bars!)."""
    out: dict[str, dict[str, np.ndarray]] = {}
    n = len(grid_ts)
    idx_map = {int(t): i for i, t in enumerate(grid_ts)}
    for sym in syms:
        p = DATA_1H / f"{sym}.parquet"
        if not p.exists():
            continue
        df = pd.read_parquet(p, columns=["ts", "open", "high", "low", "close", "fund_bp"]).sort_values("ts")
        ts = df["ts"].to_numpy(np.int64)
        if ts.size and ts.max() > 1e12:
            ts = ts // 1000
        op = np.full(n, np.nan, dtype=float)
        hi = np.full(n, np.nan, dtype=float)
        lo = np.full(n, np.nan, dtype=float)
        cl = np.full(n, np.nan, dtype=float)
        fb = np.zeros(n, dtype=float)
        vals_op = df["open"].to_numpy(float)
        vals_hi = df["high"].to_numpy(float)
        vals_lo = df["low"].to_numpy(float)
        vals_cl = df["close"].to_numpy(float)
        vals_fb = np.nan_to_num(df["fund_bp"].to_numpy(float), nan=0.0)
        for j, t in enumerate(ts):
            gi = idx_map.get(int(t))
            if gi is not None:
                op[gi] = vals_op[j]
                hi[gi] = vals_hi[j]
                lo[gi] = vals_lo[j]
                cl[gi] = vals_cl[j]
                fb[gi] = vals_fb[j]
        out[sym] = {"op": op, "hi": hi, "lo": lo, "cl": cl, "fb": fb}
    return out


def _generate_extra_4h_signals(
    bf_syms: list[str],
    h4_override: dict[str, pd.DataFrame] | None = None,
) -> dict[str, pd.DataFrame]:
    """Generate PB_Short, BTC_Lag, VolExp_S causally from 4H bars (entry at t+1 OPEN, zero peek)."""
    if h4_override is None:
        btc_raw = pd.read_parquet(DATA_4H / "BTC.parquet").sort_values("ts")
        raw_map = {s: pd.read_parquet(DATA_4H / f"{s}.parquet").sort_values("ts") for s in bf_syms}
    else:
        btc_raw = h4_override["BTC"]
        raw_map = h4_override

    btc_f = add_r3_features(btc_raw)
    btc_below = pd.Series((btc_f["close"] < btc_f["ema200"]).values, index=btc_f["ts"].values)
    btc_r1 = pd.Series(btc_f["close"].pct_change(1).values, index=btc_f["ts"].values)

    pb_rows, lag_rows, vol_rows = [], [], []
    for sym in bf_syms:
        d = prep_extra(raw_map[sym], btc_below)
        d["btc_r1"] = d["ts"].map(btc_r1).fillna(0.0).values
        d["alt_r1"] = d["close"].pct_change(1).fillna(0.0).values
        d["qvol_ma20"] = d["qvol"].rolling(20, min_periods=20).mean().values

        ts = d["ts"].to_numpy(np.int64)
        op = d["open"].to_numpy(float)
        hi = d["high"].to_numpy(float)
        lo = d["low"].to_numpy(float)
        cl = d["close"].to_numpy(float)
        e89 = d["ema89"].to_numpy(float)
        e200 = d["ema200"].to_numpy(float)
        atr = d["atr14"].to_numpy(float)
        qv24 = d["qvol24"].fillna(0.0).to_numpy(float)
        qvm = d["qvol_ma20"].to_numpy(float)
        qv = d["qvol"].to_numpy(float)
        br = d["body_ratio"].to_numpy(float)
        oi1 = d["oi_chg_1"].to_numpy(float)
        bb = d["btc_bear"].to_numpy(bool)
        br1 = d["btc_r1"].to_numpy(float)
        ar1 = d["alt_r1"].to_numpy(float)

        pb_busy = lag_busy = vol_busy = -1
        for i in range(210, len(d) - 1):
            at = float(atr[i])
            ep = float(op[i + 1])
            if not math.isfinite(at) or at <= 0 or not math.isfinite(ep) or ep <= 0:
                continue
            te = int(ts[i + 1])
            # A: PB_Short
            if i + 1 > pb_busy and (e89[i] < e200[i]) and (hi[i] >= e89[i]) and (cl[i] < e89[i]) and (cl[i] < op[i]) and bb[i]:
                pb_rows.append({"sym": sym, "side": "short", "ts_entry": te, "entry_px": ep, "sl_px": ep + 2.0 * at, "atr": at, "qvol24": float(qv24[i])})
                pb_busy = i + 1 + 48
            # B: BTC_Lag (skip BTC itself)
            if sym != "BTC" and i + 1 > lag_busy:
                l_ok = (br1[i] > 0.018) and (ar1[i] < 0.005) and (cl[i] > e200[i])
                s_ok = (br1[i] < -0.018) and (ar1[i] > -0.005) and (cl[i] < e200[i])
                if l_ok != s_ok:
                    sd = "long" if l_ok else "short"
                    sgn = 1.0 if sd == "long" else -1.0
                    lag_rows.append({"sym": sym, "side": sd, "ts_entry": te, "entry_px": ep, "sl_px": ep - sgn * 2.0 * at, "atr": at, "qvol24": float(qv24[i])})
                    lag_busy = i + 1 + 36
            # C: VolExp_S
            if i + 1 > vol_busy and math.isfinite(qvm[i]) and (qv[i] > 2.2 * qvm[i]) and (br[i] < -0.5) and (cl[i] < e200[i]) and (oi1[i] < -1.0):
                vol_rows.append({"sym": sym, "side": "short", "ts_entry": te, "entry_px": ep, "sl_px": ep + 2.5 * at, "atr": at, "qvol24": float(qv24[i])})
                vol_busy = i + 1 + 48

    return {
        "PB_SHORT_DRY": pd.DataFrame(pb_rows),
        "BTC_LAG_DRY": pd.DataFrame(lag_rows),
        "VOLEXP_DRY": pd.DataFrame(vol_rows),
    }


def _fee_and_slip(venue: str, qvol24: float, *, stress: bool) -> tuple[float, float, float]:
    if venue == "COMM7_DRY":
        return (18.0 if stress else 8.0), (0.20 if stress else 0.06), (2.0 / 3.0)
    fee_bp = 12.0 if qvol24 >= 50e6 else (20.0 if qvol24 >= 15e6 else (35.0 if qvol24 >= 5e6 else 60.0))
    sl_slip = 0.08 if qvol24 >= 50e6 else (0.12 if qvol24 >= 15e6 else (0.18 if qvol24 >= 5e6 else 0.25))
    if stress:
        return fee_bp + 8.0, sl_slip + 0.15, 0.0
    return fee_bp, sl_slip, 0.0


def build_candidates(grid_ts: np.ndarray, *, stress: bool = False) -> tuple[list[Candidate], dict[str, int]]:
    uni = json.loads(UNI_JSON.read_text(encoding="utf-8"))
    bf32 = sorted(uni["bf_crypto_cache"])
    bf32_set = set(bf32)
    comm7 = sorted(uni["bf_commodities_cache"])
    P2 = pickle.load(P2_PKL.open("rb"))

    s7 = build_s7_causal_nextbar(bf32_set)
    s8 = build_s8_comm7(comm7)
    extra = _generate_extra_4h_signals(bf32)

    raw_lanes: dict[str, pd.DataFrame] = {
        "COMM7_DRY": s8,
        "SP_EMA1597_DRY": filter_bf(P2["L1_live_4h_mkt030"], SP_21),
        "NEST4H1H_DRY": filter_bf(P2["L6_UPG_6x_BF7_e4"], bf32_set),
        "VWAP6H_DRY": filter_bf(P2["L4_A33_S183_base"], bf32_set),
        "TL4H_DRY": filter_bf(P2["L5_CRY_6H_e4_p2"], bf32_set),
        "FIB_GP_DRY": s7,
        "PB_SHORT_DRY": extra["PB_SHORT_DRY"],
        "BTC_LAG_DRY": extra["BTC_LAG_DRY"],
        "VOLEXP_DRY": extra["VOLEXP_DRY"],
    }

    # Exact exit specs aligned with live engine.py & verified lane definitions
    specs = {
        "COMM7_DRY":      dict(tp_r=3.0, tr_atr=0.0,  tr_at=99.0, floor_r=0.0,  ec_h=0,  ec_m=0.0,  mb=240),
        "SP_EMA1597_DRY": dict(tp_r=8.0, tr_atr=3.25, tr_at=2.0,  floor_r=0.35, ec_h=0,  ec_m=0.0,  mb=96),
        "NEST4H1H_DRY":   dict(tp_r=3.5, tr_atr=0.0,  tr_at=99.0, floor_r=0.0,  ec_h=24, ec_m=0.25, mb=240),
        "VWAP6H_DRY":     dict(tp_r=2.0, tr_atr=0.0,  tr_at=99.0, floor_r=0.0,  ec_h=0,  ec_m=0.0,  mb=480),
        "TL4H_DRY":       dict(tp_r=2.5, tr_atr=0.0,  tr_at=99.0, floor_r=0.0,  ec_h=0,  ec_m=0.0,  mb=480),
        "FIB_GP_DRY":     dict(tp_r=8.0, tr_atr=2.0,  tr_at=2.5,  floor_r=0.0,  ec_h=0,  ec_m=0.0,  mb=168),
        "PB_SHORT_DRY":   dict(tp_r=2.5, tr_atr=0.0,  tr_at=99.0, floor_r=0.0,  ec_h=0,  ec_m=0.0,  mb=192),
        "BTC_LAG_DRY":    dict(tp_r=3.0, tr_atr=0.0,  tr_at=99.0, floor_r=0.0,  ec_h=0,  ec_m=0.0,  mb=144),
        "VOLEXP_DRY":     dict(tp_r=3.0, tr_atr=0.0,  tr_at=99.0, floor_r=0.0,  ec_h=0,  ec_m=0.0,  mb=192),
    }

    t0 = int(grid_ts[0])
    t1 = int(grid_ts[-1])
    cands: list[Candidate] = []
    meta = {"s1_halfhour_shifted": 0, "total_raw": 0}
    for rank, venue in enumerate(c9r.CORE9_PROP_VENUES):
        df = raw_lanes[venue]
        if df is None or df.empty:
            continue
        sp = specs[venue]
        is_cry = (venue != "COMM7_DRY")
        for r in df.itertuples(index=False):
            te = int(r.ts_entry)
            if te < t0 or te > t1:
                continue
            qv = float(getattr(r, "qvol24", 0.0) or 0.0)
            if venue not in ("SP_EMA1597_DRY", "COMM7_DRY") and qv < 15e6:
                continue
            # Strictly map to first 1H bar >= ts_entry (no earlier open peek!)
            bar_idx = int(np.searchsorted(grid_ts, te, side="left"))
            if bar_idx >= len(grid_ts) - 1:
                continue
            if venue == "SP_EMA1597_DRY" and te % 3600 != 0:
                meta["s1_halfhour_shifted"] += 1
            fee_bp, sl_slip, swap_8h = _fee_and_slip(venue, qv, stress=stress)
            ep_ref = float(r.entry_px)
            sl_orig = float(r.sl_px)
            at = float(getattr(r, "atr", 0.0) or abs(ep_ref - sl_orig) / 2.5)
            if ep_ref <= 0 or sl_orig <= 0 or abs(ep_ref - sl_orig) <= 1e-12:
                continue
            cands.append(Candidate(
                venue=venue,
                sym=str(r.sym).upper(),
                side=str(r.side).lower(),
                is_crypto=is_cry,
                ts_entry=te,
                entry_bar=bar_idx,
                sl_orig=sl_orig,
                tp_r=sp["tp_r"],
                tr_atr=sp["tr_atr"],
                tr_at=sp["tr_at"],
                floor_r=sp["floor_r"],
                atr_e=at,
                early_cut_bars=sp["ec_h"],
                early_cut_mfe=sp["ec_m"],
                max_bars=sp["mb"],
                qvol24=qv,
                fee_bp_rt=fee_bp,
                sl_slip_r=sl_slip,
                swap_bp_8h=swap_8h,
                lane_rank=rank,
                raw_entry_px=ep_ref,
            ))
    meta["total_raw"] = len(cands)
    # Deterministic sort: (entry_bar, lane_rank, -qvol24, sym)
    cands.sort(key=lambda c: (c.entry_bar, c.lane_rank, -c.qvol24, c.sym))
    return cands, meta


def simulate(
    grid_ts: np.ndarray,
    panel: dict[str, dict[str, np.ndarray]],
    cands: list[Candidate],
    cfg: c9r.RulesConfig,
    *,
    t_start_idx: int = 0,
    t_end_idx: int | None = None,
    reset_on_breach: bool = False,
    halt_on_breach: bool = True,
) -> dict[str, Any]:
    """Chronological 1H event-driven simulator calling core9_rules directly."""
    n_tot = len(grid_ts) if t_end_idx is None else min(len(grid_ts), t_end_idx)
    n_bars = n_tot - t_start_idx
    if n_bars <= 0:
        raise ValueError("Empty simulation window")

    # Bucket candidates by entry_bar inside [t_start_idx, n_tot)
    by_bar: dict[int, list[Candidate]] = {}
    for c in cands:
        if t_start_idx <= c.entry_bar < n_tot:
            by_bar.setdefault(c.entry_bar, []).append(c)

    bal = float(cfg.start_usd)
    peak_eq = bal
    day_key, _ = c9r.cft_day_key_and_boundary(int(grid_ts[t_start_idx]), offset_sec=300)
    day_open_ref = bal
    daily_breached_day = ""
    static_breached = False
    breach_reason = ""
    daily_breach_days: set[str] = set()
    static_breach_day = ""
    daily_breach_days_ib: set[str] = set()
    static_breach_ib = False

    # Open position dicts (explicit mutable state per trade)
    open_pos: list[dict[str, Any]] = []
    closed_trades: list[dict[str, Any]] = []
    bar_entries_4h: dict[int, int] = {}

    eq_close = np.empty(n_bars, dtype=float)
    eq_worst = np.empty(n_bars, dtype=float)
    bal_arr = np.empty(n_bars, dtype=float)
    days_arr: list[str] = []
    day_open_arr: dict[str, float] = {day_key: bal}
    day_min_close: dict[str, float] = {day_key: bal}
    day_min_worst: dict[str, float] = {day_key: bal}
    day_end_eq: dict[str, float] = {}
    veto_counts: dict[str, int] = {}

    for step_i, gi in enumerate(range(t_start_idx, n_tot)):
        ts_now = int(grid_ts[gi])
        # Rollover check at first bar >= 00:05 UTC (CFT) or 00:00 UTC (BF)
        off_s = 300 if cfg.daily_ref_mode == "BALANCE" else 0
        cur_dk, _ = c9r.cft_day_key_and_boundary(ts_now, offset_sec=off_s)
        if cur_dk != day_key:
            day_key = cur_dk
            if cfg.daily_ref_mode == "BALANCE":
                day_open_ref = bal
            else:
                prev_eq = eq_close[step_i - 1] if step_i > 0 else bal
                day_open_ref = max(bal, prev_eq)
            day_open_arr[day_key] = day_open_ref
            day_min_close[day_key] = day_open_ref
            day_min_worst[day_key] = day_open_ref

        # ── 1) FUNDING AT BAR OPEN (00:00 / 08:00 / 16:00 UTC) for positions already open entering gi ──
        if ts_now % 28800 == 0 and open_pos:
            for p in open_pos:
                ps = panel.get(p["sym"])
                if ps is None:
                    continue
                if p["is_crypto"]:
                    fb = float(ps["fb"][gi])
                    if math.isfinite(fb) and fb != 0.0:
                        f_usd = -p["sgn"] * (fb / 10000.0) * p["notional"]
                        p["fund_usd"] += f_usd
                        bal += f_usd
                else:
                    f_usd = -(p["swap_8h"] / 10000.0) * p["notional"]
                    p["fund_usd"] += f_usd
                    bal += f_usd

        # ── 2) ADMISSIONS AT BAR OPEN op[gi] (signal strictly closed <= ts_now; checks SL/TP INSIDE bar gi!) ──
        bar_cands = by_bar.get(gi)
        challenge_failed = bool(static_breached or static_breach_ib or daily_breach_days or daily_breach_days_ib)
        if bar_cands and not ((halt_on_breach or reset_on_breach) and challenge_failed):
            # Compute MTM equity strictly at bar OPEN op[gi] (zero lookahead into H/L/C of gi!)
            open_pnl_at_op = 0.0
            for p in open_pos:
                ps_o = panel[p["sym"]]
                op_m = float(ps_o["op"][gi])
                if math.isfinite(op_m):
                    open_pnl_at_op += ((p["sgn"] * (op_m - p["ep"])) / p["dist"]) * p["risk_usd"]
                else:
                    open_pnl_at_op += float(p["last_pnl"])
            eq_op = bal + open_pnl_at_op
            d_br_o, s_br_o, b_rsn_o, _, _, _, _ = c9r.evaluate_breaches(
                eq_op, day_open_ref, cur_dk, static_breached, daily_breached_day, breach_reason, cfg
            )
            if d_br_o:
                daily_breached_day = cur_dk
                daily_breach_days.add(cur_dk)
            if s_br_o and not static_breached:
                static_breach_day = cur_dk
            static_breached = s_br_o
            breach_reason = b_rsn_o

            bar_4h_t0 = (ts_now // 14400) * 14400
            for c in bar_cands:
                ps = panel.get(c.sym)
                if ps is None:
                    continue
                ep = float(ps["op"][gi])
                if not math.isfinite(ep) or ep <= 0:
                    continue
                sgn = 1.0 if c.side == "long" else -1.0
                dist = abs(c.raw_entry_px - c.sl_orig)
                if dist <= 1e-12:
                    continue
                sl_px = ep - sgn * dist
                if (sgn > 0 and sl_px >= ep) or (sgn < 0 and sl_px <= ep):
                    continue

                active_cnt = 0
                active_heat = 0.0
                s_cnt = l_cnt = cs_cnt = cl_cnt = 0
                open_syms: dict[str, str] = {}
                for p in open_pos:
                    open_syms[p["sym"]] = p["venue"]
                    if not c9r.is_stop_risk_free(p["side"], p["ep"], p["sl_cur"]):
                        active_cnt += 1
                        active_heat += p["risk_usd"]
                        if p["side"] == "short":
                            s_cnt += 1
                            if p["is_crypto"]:
                                cs_cnt += 1
                        else:
                            l_cnt += 1
                            if p["is_crypto"]:
                                cl_cnt += 1

                pstate = c9r.PaperState(
                    balance_usd=bal,
                    equity_usd=eq_op,
                    peak_equity_usd=max(peak_eq, eq_op),
                    day_key=cur_dk,
                    day_open_ref_usd=day_open_ref,
                    daily_breached=(daily_breached_day == cur_dk),
                    static_breached=static_breached,
                    breach_reason=breach_reason,
                    open_cnt=len(open_pos),
                    active_risk_cnt=active_cnt,
                    active_heat_usd=active_heat,
                    short_risk_cnt=s_cnt,
                    long_risk_cnt=l_cnt,
                    crypto_short_cnt=cs_cnt,
                    crypto_long_cnt=cl_cnt,
                    bar_entries_4h=bar_entries_4h.get(bar_4h_t0, 0),
                    open_syms=open_syms,
                )
                alloc_usd, tot_mult, veto = c9r.admit(
                    pstate,
                    c9r.AdmitIntent(venue=c.venue, sym=c.sym, side=c.side, is_crypto=c.is_crypto),
                    cfg,
                )
                if veto:
                    vk = veto.split(" (")[0]
                    veto_counts[vk] = veto_counts.get(vk, 0) + 1
                    continue
                notional = alloc_usd / max(1e-9, dist / ep)
                entry_fee_usd = (0.5 * c.fee_bp_rt / 10000.0) * notional
                bal -= entry_fee_usd
                eq_op -= entry_fee_usd
                open_pos.append({
                    "venue": c.venue, "sym": c.sym, "side": c.side, "is_crypto": c.is_crypto,
                    "sgn": sgn, "entry_bar": gi, "ep": ep, "dist": dist, "sl_orig": sl_px, "sl_cur": sl_px,
                    "tp_px": ep + sgn * c.tp_r * dist, "tr_atr": c.tr_atr, "tr_at": c.tr_at, "floor_r": c.floor_r,
                    "atr_e": c.atr_e, "ec_bars": c.early_cut_bars, "ec_mfe": c.early_cut_mfe, "max_bars": c.max_bars,
                    "best_px": ep, "mfe_r": 0.0, "risk_usd": alloc_usd, "notional": notional,
                    "fee_bp_rt": c.fee_bp_rt, "sl_slip_r": c.sl_slip_r, "swap_8h": c.swap_bp_8h,
                    "entry_fee_usd": entry_fee_usd, "fund_usd": 0.0, "last_pnl": 0.0, "mult": tot_mult,
                })
                bar_entries_4h[bar_4h_t0] = bar_entries_4h.get(bar_4h_t0, 0) + 1

        # ── 3) EXITS ON BAR gi (gap-aware SL-first across ALL open positions incl. newly entered at op[gi]!) ──
        still_open: list[dict[str, Any]] = []
        bal_pre = bal
        worst_exited_pnl = 0.0
        worst_open_pnl = 0.0
        close_open_pnl = 0.0
        for p in open_pos:
            ps = panel[p["sym"]]
            op_v = float(ps["op"][gi])
            hi_v = float(ps["hi"][gi])
            lo_v = float(ps["lo"][gi])
            cl_v = float(ps["cl"][gi])
            if not (math.isfinite(op_v) and math.isfinite(hi_v) and math.isfinite(lo_v) and math.isfinite(cl_v)):
                still_open.append(p)
                continue

            sgn = p["sgn"]
            ep = p["ep"]
            dist = p["dist"]
            sl_c = p["sl_cur"]
            tp_px = p["tp_px"]
            risk_usd = p["risk_usd"]
            hb = gi - p["entry_bar"] + 1
            exit_px: float | None = None
            reason = ""
            stop_hit = False

            if (sgn > 0 and lo_v <= sl_c) or (sgn < 0 and hi_v >= sl_c):
                exit_px = min(sl_c, op_v) if sgn > 0 else max(sl_c, op_v)
                reason = "SL"
                stop_hit = True
            elif (sgn > 0 and hi_v >= tp_px) or (sgn < 0 and lo_v <= tp_px):
                exit_px = tp_px
                reason = "TP"
            else:
                if sgn > 0:
                    if hi_v > p["best_px"]:
                        p["best_px"] = hi_v
                else:
                    if lo_v < p["best_px"]:
                        p["best_px"] = lo_v
                mfe_r = max(p["mfe_r"], ((p["best_px"] - ep) * sgn) / dist)
                p["mfe_r"] = mfe_r
                if p["tr_atr"] > 0.0 and mfe_r >= p["tr_at"]:
                    fl_px = ep + sgn * p["floor_r"] * dist
                    cand_sl = (p["best_px"] - p["tr_atr"] * p["atr_e"]) if sgn > 0 else (p["best_px"] + p["tr_atr"] * p["atr_e"])
                    p["sl_cur"] = max(sl_c, fl_px, cand_sl) if sgn > 0 else min(sl_c, fl_px, cand_sl)
                if p["ec_bars"] > 0 and hb >= p["ec_bars"] and mfe_r < p["ec_mfe"]:
                    exit_px = cl_v
                    reason = "EARLY_CUT"
                elif hb >= p["max_bars"]:
                    exit_px = cl_v
                    reason = "TIME"

            if exit_px is not None:
                gross_r = (sgn * (exit_px - ep)) / dist
                exit_fee_usd = (0.5 * p["fee_bp_rt"] / 10000.0) * p["notional"]
                slip_usd = (p["sl_slip_r"] * risk_usd) if stop_hit else 0.0
                pnl_ex_fund = gross_r * risk_usd - exit_fee_usd - slip_usd
                if stop_hit:
                    w_pnl_ex = pnl_ex_fund
                else:
                    # OHLC-compatible pre-exit adverse excursion on profitable/timed exit bars before TP/close is reached
                    w_px_ex = lo_v if sgn > 0 else hi_v
                    w_pnl_ex = ((sgn * (w_px_ex - ep)) / dist) * risk_usd
                worst_exited_pnl += min(w_pnl_ex, pnl_ex_fund)
                bal += pnl_ex_fund
                tot_pnl = pnl_ex_fund - p["entry_fee_usd"] + p["fund_usd"]
                closed_trades.append({
                    "venue": p["venue"],
                    "sym": p["sym"],
                    "side": p["side"],
                    "entry_ts": int(grid_ts[p["entry_bar"]]),
                    "exit_ts": ts_now,
                    "risk_usd": risk_usd,
                    "pnl_usd": round(tot_pnl, 4),
                    "r_net": round(tot_pnl / max(1e-9, risk_usd), 5),
                    "reason": reason,
                    "hb": hb,
                })
            else:
                w_px = lo_v if sgn > 0 else hi_v
                w_pnl = ((sgn * (w_px - ep)) / dist) * risk_usd
                c_pnl = ((sgn * (cl_v - ep)) / dist) * risk_usd
                p["last_pnl"] = c_pnl
                worst_open_pnl += w_pnl
                close_open_pnl += c_pnl
                still_open.append(p)
        open_pos = still_open

        # ── 4) MARKS & BREACH LATCHES AT BAR CLOSE ──
        prev_failed = bool(static_breached or static_breach_ib or daily_breach_days or daily_breach_days_ib)
        eq_c_raw = bal + close_open_pnl
        eq_w_raw = min(eq_c_raw, bal_pre + worst_exited_pnl + worst_open_pnl)
        if halt_on_breach and (not reset_on_breach) and prev_failed and step_i > 0:
            eq_c = eq_close[step_i - 1]
            eq_w = eq_worst[step_i - 1]
        else:
            eq_c = eq_c_raw
            eq_w = eq_w_raw
        peak_eq = max(peak_eq, eq_c)
        eq_close[step_i] = eq_c
        eq_worst[step_i] = eq_w
        bal_arr[step_i] = bal_arr[step_i - 1] if (halt_on_breach and (not reset_on_breach) and prev_failed and step_i > 0) else bal
        days_arr.append(cur_dk)
        day_min_close[cur_dk] = min(day_min_close.get(cur_dk, eq_c), eq_c)
        day_min_worst[cur_dk] = min(day_min_worst.get(cur_dk, eq_w), eq_w)
        day_end_eq[cur_dk] = eq_c

        d_br, s_br, b_rsn, _, _, _, _ = c9r.evaluate_breaches(
            eq_c, day_open_ref, cur_dk, static_breached, daily_breached_day, breach_reason, cfg
        )
        if d_br:
            daily_breached_day = cur_dk
            daily_breach_days.add(cur_dk)
        if s_br and not static_breached:
            static_breach_day = cur_dk
        static_breached = s_br
        breach_reason = b_rsn

        d_floor = round(day_open_ref * (1.0 - cfg.daily_lim_pct), 2)
        s_floor = round(cfg.start_usd * (1.0 - cfg.static_dd_pct), 2)
        if eq_w <= d_floor + 1e-9:
            daily_breach_days_ib.add(cur_dk)
        if eq_w <= s_floor + 1e-9:
            static_breach_ib = True
        if halt_on_breach and (not reset_on_breach) and (not prev_failed) and (static_breached or static_breach_ib or daily_breach_days or daily_breach_days_ib):
            # Freeze terminal close equity at exact first-breach mark so winning exits cannot erase failure
            eq_close[step_i] = min(eq_c_raw, eq_w_raw)
            bal_arr[step_i] = min(eq_c_raw, eq_w_raw)
            day_end_eq[cur_dk] = eq_close[step_i]

    # Summary statistics
    pk_c = np.maximum.accumulate(eq_close)
    dd_c = ((eq_close / pk_c) - 1.0) * 100.0
    pk_w = np.maximum.accumulate(np.maximum(cfg.start_usd, eq_worst))
    dd_w = ((eq_worst / pk_w) - 1.0) * 100.0

    uniq_days = sorted(day_end_eq.keys())
    daily_rets = []
    daily_adv_close = []
    daily_adv_worst = []
    prev_e = cfg.start_usd
    for dk in uniq_days:
        end_e = day_end_eq[dk]
        daily_rets.append((end_e - prev_e) / max(1.0, prev_e))
        dref = day_open_arr[dk]
        daily_adv_close.append((day_min_close[dk] - dref) / max(1.0, dref))
        daily_adv_worst.append((day_min_worst[dk] - dref) / max(1.0, dref))
        prev_e = end_e
    dr = np.asarray(daily_rets, dtype=float)
    da_c = np.asarray(daily_adv_close, dtype=float)
    da_w = np.asarray(daily_adv_worst, dtype=float)
    sh = float(dr.mean() / dr.std(ddof=1) * math.sqrt(365.0)) if len(dr) > 5 and dr.std(ddof=1) > 1e-12 else 0.0
    ret_pct = float((eq_close[-1] / cfg.start_usd - 1.0) * 100.0)
    va95 = float(np.percentile(dr, 5)) if len(dr) >= 20 else 0.0
    es95 = float(dr[dr <= va95].mean()) if len(dr) >= 20 and np.any(dr <= va95) else va95
    n_days = len(uniq_days)
    br_day_c = len(daily_breach_days)
    br_day_ib = len(daily_breach_days_ib)

    # Realized lane share (by sum of risk_usd admitted)
    lane_risk: dict[str, float] = {}
    for t in closed_trades:
        lane_risk[t["venue"]] = lane_risk.get(t["venue"], 0.0) + float(t["risk_usd"])
    tot_r_usd = max(1e-9, sum(lane_risk.values()))
    lane_share = {k: round(100.0 * v / tot_r_usd, 1) for k, v in sorted(lane_risk.items(), key=lambda x: -x[1])}

    return {
        "n_days": n_days,
        "n_closed": len(closed_trades),
        "n_open_end": len(open_pos),
        "end_eq": round(float(eq_close[-1]), 2),
        "ret_pct": round(ret_pct, 2),
        "sh": round(sh, 2),
        "mdd_close_pct": round(float(dd_c.min()), 2),
        "mdd_worst_pct": round(float(dd_w.min()), 2),
        "worst_day_close_pct": round(float(da_c.min() * 100.0), 2),
        "worst_day_ib_pct": round(float(da_w.min() * 100.0), 2),
        "es95_day_pct": round(es95 * 100.0, 2),
        "br_day_close_cnt": br_day_c,
        "br_day_ib_cnt": br_day_ib,
        "br_day_close_ub95_pct": round(100.0 * clopper_pearson_ub95(br_day_c, n_days), 2),
        "br_day_ib_ub95_pct": round(100.0 * clopper_pearson_ub95(br_day_ib, n_days), 2),
        "static_breached_close": bool(static_breached),
        "static_breached_ib": bool(static_breach_ib),
        "static_breach_day": static_breach_day,
        "lane_share_pct": lane_share,
        "veto_counts": veto_counts,
        "eq_close": eq_close,
        "eq_worst": eq_worst,
        "bal_arr": bal_arr,
        "daily_days": uniq_days,
        "daily_rets": dr,
        "daily_adv_ib": da_w,
        "closed_trades": closed_trades,
    }


def run_invariance_suite(
    grid_ts: np.ndarray,
    panel: dict[str, dict[str, np.ndarray]],
    cands: list[Candidate],
    cfg: c9r.RulesConfig,
) -> dict[str, Any]:
    """Determinism + Prefix Truncation + 10x Poison-after-T invariance proofs."""
    t_cut_idx = int(np.searchsorted(grid_ts, TS_POISON, side="right"))  # bars <= TS_POISON
    full_1 = simulate(grid_ts, panel, cands, cfg)
    full_2 = simulate(grid_ts, panel, cands, cfg)
    det_ok = (
        np.array_equal(full_1["eq_close"], full_2["eq_close"])
        and np.array_equal(full_1["bal_arr"], full_2["bal_arr"])
        and full_1["closed_trades"] == full_2["closed_trades"]
    )
    assert det_ok, "INVARIANCE FAIL: non-deterministic rerun!"

    # Prefix truncation: slice panel & candidates strictly <= TS_POISON
    cands_pre = [c for c in cands if c.entry_bar < t_cut_idx]
    pre = simulate(grid_ts, panel, cands_pre, cfg, t_end_idx=t_cut_idx)
    diff_pre_eq = float(np.max(np.abs(full_1["eq_close"][:t_cut_idx] - pre["eq_close"])))
    diff_pre_bal = float(np.max(np.abs(full_1["bal_arr"][:t_cut_idx] - pre["bal_arr"])))
    assert diff_pre_eq == 0.0 and diff_pre_bal == 0.0, f"PREFIX FAIL: eq={diff_pre_eq} bal={diff_pre_bal}"

    # Poison after TS_POISON: 10x OHLC + 999bp funding for gi >= t_cut_idx
    poison_panel: dict[str, dict[str, np.ndarray]] = {}
    for sym, ps in panel.items():
        p2 = {k: v.copy() for k, v in ps.items()}
        for k in ("op", "hi", "lo", "cl"):
            p2[k][t_cut_idx:] = p2[k][t_cut_idx:] * 10.0
        p2["fb"][t_cut_idx:] = 999.0
        poison_panel[sym] = p2
    cands_poi = list(cands_pre) + [c for c in cands if c.entry_bar >= t_cut_idx]
    poi = simulate(grid_ts, poison_panel, cands_poi, cfg)
    diff_poi_eq = float(np.max(np.abs(full_1["eq_close"][:t_cut_idx] - poi["eq_close"][:t_cut_idx])))
    diff_poi_bal = float(np.max(np.abs(full_1["bal_arr"][:t_cut_idx] - poi["bal_arr"][:t_cut_idx])))
    assert diff_poi_eq == 0.0 and diff_poi_bal == 0.0, f"POISON FAIL: eq={diff_poi_eq} bal={diff_poi_bal}"

    # Poison 4H signal generator directly (PB_SHORT, BTC_LAG, VOLEXP)
    bf32 = sorted(json.loads(UNI_JSON.read_text(encoding="utf-8"))["bf_crypto_cache"])
    h4_clean = {s: pd.read_parquet(DATA_4H / f"{s}.parquet").sort_values("ts").reset_index(drop=True) for s in bf32}
    h4_poi = {}
    for s, df in h4_clean.items():
        d2 = df.copy()
        m = d2["ts"] > TS_POISON
        for col in ("open", "high", "low", "close"):
            d2.loc[m, col] = d2.loc[m, col] * 10.0
        h4_poi[s] = d2
    sig_c = _generate_extra_4h_signals(bf32, h4_clean)
    sig_p = _generate_extra_4h_signals(bf32, h4_poi)
    sig_diffs = {}
    for k in sig_c:
        a = sig_c[k][sig_c[k]["ts_entry"] <= TS_POISON].reset_index(drop=True)
        b = sig_p[k][sig_p[k]["ts_entry"] <= TS_POISON].reset_index(drop=True)
        ok = a.equals(b)
        sig_diffs[k] = ok
        assert ok, f"4H SIGNAL POISON FAIL on {k}!"

    return {
        "determinism_ok": det_ok,
        "prefix_max_eq_diff": diff_pre_eq,
        "prefix_max_bal_diff": diff_pre_bal,
        "poison_max_eq_diff": diff_poi_eq,
        "poison_max_bal_diff": diff_poi_bal,
        "poison_4h_signals_equal": sig_diffs,
    }


def video_concepts_audit(res_full: dict[str, Any], panel: dict[str, dict[str, np.ndarray]], grid_ts: np.ndarray) -> dict[str, Any]:
    """Test Gianluca Bruni video concepts honestly on the canonical Core-9 stream (IS -> OOS)."""
    trades = sorted(res_full["closed_trades"], key=lambda t: t["exit_ts"])
    r_arr = np.asarray([t["r_net"] for t in trades], dtype=float)
    ts_arr = np.asarray([t["exit_ts"] for t in trades], dtype=np.int64)
    wins = r_arr > 0.0

    # 1) PF ex-best-trade & Chunk Consistency (10 chronological chunks)
    gp = float(r_arr[wins].sum())
    gl = float(abs(r_arr[~wins].sum()))
    pf_all = gp / max(1e-9, gl)
    r_nobest = np.delete(r_arr, int(np.argmax(r_arr)))
    pf_nobest = float(r_nobest[r_nobest > 0].sum() / max(1e-9, abs(r_nobest[r_nobest <= 0].sum())))
    chunks = np.array_split(wins, 10)
    chunk_wrs = [round(100.0 * float(c.mean()), 1) for c in chunks if len(c) > 0]
    wr_all = 100.0 * float(wins.mean())
    chunks_in_band = sum(1 for w in chunk_wrs if abs(w - wr_all) <= 20.0)

    # 2) Autocorrelation / Conditional Win Rate (IS vs OOS)
    def _cond_wr(mask: np.ndarray) -> dict[str, Any]:
        w = wins[mask]
        if len(w) < 30:
            return {"n": int(len(w))}
        prev_w = w[:-1]
        cur_w = w[1:]
        wr_u = float(cur_w.mean())
        wr_aw = float(cur_w[prev_w].mean()) if prev_w.any() else float("nan")
        wr_al = float(cur_w[~prev_w].mean()) if (~prev_w).any() else float("nan")
        # Lag-1 streak exhaustion: after >=5 consecutive losses
        l_streak = 0
        after_l5 = []
        for x in w:
            if l_streak >= 5:
                after_l5.append(float(x))
            l_streak = 0 if x else l_streak + 1
        return {
            "n": int(len(w)),
            "wr_uncond": round(100.0 * wr_u, 1),
            "wr_after_win": round(100.0 * wr_aw, 1),
            "wr_after_loss": round(100.0 * wr_al, 1),
            "gap_pp": round(100.0 * (wr_aw - wr_al), 2),
            "after_5L_n": len(after_l5),
            "after_5L_wr": round(100.0 * float(np.mean(after_l5)), 1) if after_l5 else None,
        }

    # 3) Causal GARCH(1,1) 4-regime bucketing on BTC daily returns (IS-frozen quartile cuts!)
    garch_res: dict[str, Any] = {}
    try:
        from arch import arch_model
        btc_cl = panel["BTC"]["cl"]
        # Daily closes at 23:00 UTC
        d_mask = (grid_ts % 86400 == 23 * 3600) & np.isfinite(btc_cl)
        d_ts = grid_ts[d_mask]
        d_cl = btc_cl[d_mask]
        d_ret = np.diff(np.log(d_cl)) * 100.0  # % log returns
        d_ret_ts = d_ts[1:]
        is_cut_i = int(np.searchsorted(d_ret_ts, TS_IS_END, side="left"))
        # Fit GARCH(1,1) strictly on IS only, then filter forward with frozen params (ZERO lookahead!)
        am = arch_model(d_ret, vol="Garch", p=1, q=1, mean="Zero", dist="normal")
        fit_is = am.fit(last_obs=is_cut_i, disp="off")
        vol_all = np.asarray(fit_is.conditional_volatility, dtype=float)
        # Re-forecast/filter conditional vol strictly causally using frozen omega/alpha/beta
        om = float(fit_is.params["omega"])
        al = float(fit_is.params["alpha[1]"])
        be = float(fit_is.params["beta[1]"])
        sig2 = np.empty(len(d_ret), dtype=float)
        sig2[0] = float(np.var(d_ret[:max(20, is_cut_i)]))
        for k in range(1, len(d_ret)):
            sig2[k] = om + al * (d_ret[k - 1] ** 2) + be * sig2[k - 1]
        sig = np.sqrt(sig2)
        q25, q50, q75 = np.percentile(sig[20:is_cut_i], [25, 50, 75])
        labels = ["Calm", "Middle", "High", "Extreme"]
        # Map each trade's entry_ts to latest strictly prior daily close GARCH sigma
        entry_ts_a = np.asarray([t["entry_ts"] for t in trades], dtype=np.int64)
        idx_d = np.searchsorted(d_ret_ts, entry_ts_a, side="right") - 1
        reg_is: dict[str, list[float]] = {l: [] for l in labels}
        reg_oos: dict[str, list[float]] = {l: [] for l in labels}
        for k, rv in enumerate(r_arr):
            j = idx_d[k]
            if j < 20:
                continue
            s_v = sig[j]
            reg = labels[0] if s_v <= q25 else (labels[1] if s_v <= q50 else (labels[2] if s_v <= q75 else labels[3]))
            if entry_ts_a[k] < TS_IS_END:
                reg_is[reg].append(float(rv))
            elif entry_ts_a[k] >= TS_OOS_START:
                reg_oos[reg].append(float(rv))
        garch_res = {
            "params": {"omega": round(om, 4), "alpha": round(al, 4), "beta": round(be, 4)},
            "is_cuts_pct_vol": [round(float(q25), 3), round(float(q50), 3), round(float(q75), 3)],
            "IS": {l: {"n": len(v), "wr": round(100.0 * np.mean(np.array(v) > 0), 1) if v else None, "exp_r": round(float(np.mean(v)), 3) if v else None, "tot_r": round(float(np.sum(v)), 1)} for l, v in reg_is.items()},
            "OOS": {l: {"n": len(v), "wr": round(100.0 * np.mean(np.array(v) > 0), 1) if v else None, "exp_r": round(float(np.mean(v)), 3) if v else None, "tot_r": round(float(np.sum(v)), 1)} for l, v in reg_oos.items()},
        }
    except Exception as exc:
        garch_res = {"error": str(exc)}

    # 4) DD Shield: 4 x $5K weekly-rotated accounts vs 1 x $20K single account
    # Exact weekly MTM compounding from daily_rets, 80% split on monthly payouts, $50/acct CFT fee ($200 total), reset if static -10%
    days_dt = pd.to_datetime(res_full["daily_days"])
    w_keys = (days_dt.isocalendar().year.astype(str) + "-W" + days_dt.isocalendar().week.astype(str).str.zfill(2)).to_numpy()
    m_keys = days_dt.strftime("%Y-%m").to_numpy()
    dr = res_full["daily_rets"]
    da_ib = res_full["daily_adv_ib"]

    # Single $20K account (monthly 80% payout if eq > $20K, reset if static -10% or daily -5%)
    s_eq = 20000.0; s_cash = -200.0; s_resets = 0; cur_m = m_keys[0]
    for k, r in enumerate(dr):
        if m_keys[k] != cur_m:
            if s_eq > 20000.0:
                s_cash += (s_eq - 20000.0) * 0.80
                s_eq = 20000.0
            cur_m = m_keys[k]
        if da_ib[k] <= -0.05 or s_eq * (1.0 + r) <= 18000.0:
            s_resets += 1; s_cash -= 200.0; s_eq = 20000.0
        else:
            s_eq *= (1.0 + r)
    s_cash_mtm = s_cash + (s_eq - 20000.0) * (0.80 if s_eq > 20000.0 else 1.0)

    # 4x $5K weekly-rotated DD Shield (week w trades ONLY account w%4!)
    accts = [5000.0, 5000.0, 5000.0, 5000.0]
    d_cash = -200.0; d_resets = 0; cur_m = m_keys[0]; cur_w = w_keys[0]; w_idx = 0
    for k, r in enumerate(dr):
        if w_keys[k] != cur_w:
            cur_w = w_keys[k]
            w_idx += 1
        if m_keys[k] != cur_m:
            for ai in range(4):
                if accts[ai] > 5000.0:
                    d_cash += (accts[ai] - 5000.0) * 0.80
                    accts[ai] = 5000.0
            cur_m = m_keys[k]
        ai = w_idx % 4
        if da_ib[k] <= -0.05 or accts[ai] * (1.0 + r) <= 4500.0:
            d_resets += 1; d_cash -= 50.0; accts[ai] = 5000.0
        else:
            accts[ai] *= (1.0 + r)
    d_cash_mtm = d_cash + sum((a - 5000.0) * (0.80 if a > 5000.0 else 1.0) for a in accts)

    return {
        "n_trades": len(r_arr),
        "expectancy_r": round(float(r_arr.mean()), 3),
        "pf_all": round(pf_all, 2),
        "pf_ex_best": round(pf_nobest, 2),
        "wr_all_pct": round(wr_all, 1),
        "chunk_wrs_10": chunk_wrs,
        "chunks_within_20pp": f"{chunks_in_band}/{len(chunk_wrs)}",
        "autocorr_is": _cond_wr(ts_arr < TS_IS_END),
        "autocorr_oos": _cond_wr(ts_arr >= TS_OOS_START),
        "garch_4reg": garch_res,
        "dd_shield_20k_vs_4x5k": {
            "single_20k_net_usd": round(s_cash_mtm, 2),
            "single_20k_resets": s_resets,
            "dd_shield_4x5k_net_usd": round(d_cash_mtm, 2),
            "dd_shield_4x5k_resets": d_resets,
            "note": "Exact weekly rotation, $200 initial fee, $50/$200 reset fees, 80% monthly payout, intrabar -5% daily breach check.",
        },
    }


def _strip_arrays(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if k not in ("eq_close", "eq_worst", "bal_arr", "daily_days", "daily_rets", "daily_adv_ib", "closed_trades")}


def main() -> None:
    t0 = time.time()
    uni = json.loads(UNI_JSON.read_text(encoding="utf-8"))
    syms = sorted(set(uni["bf_crypto_cache"]) | set(uni["bf_commodities_cache"]))
    grid_ts = np.arange(TS_START, TS_END + 3600, 3600, dtype=np.int64)
    print(f"Loading 1H panel for {len(syms)} assets x {len(grid_ts)} bars...", flush=True)
    panel = load_1h_panel(syms, grid_ts)
    cands, cmeta = build_candidates(grid_ts, stress=False)
    cands_st, _ = build_candidates(grid_ts, stress=True)
    print(f"Loaded panel ({len(panel)} syms) | candidates={len(cands)} | S1 :30 shifted={cmeta['s1_halfhour_shifted']} ({time.time()-t0:.1f}s)", flush=True)

    # ── 1) MANDATORY INVARIANCE PROOF SUITE ──
    base_cfg = c9r.RulesConfig()
    print("\n=== 1. INVARIANCE PROOF SUITE (Determinism, Prefix, Poison-after-T) ===", flush=True)
    inv = run_invariance_suite(grid_ts, panel, cands, base_cfg)
    print(json.dumps(inv, indent=2), flush=True)

    # Indices for IS and OOS
    is_end_idx = int(np.searchsorted(grid_ts, TS_IS_END, side="left"))
    oos_start_idx = int(np.searchsorted(grid_ts, TS_OOS_START, side="left"))

    # ── 2) PRE-REGISTERED 45-CELL IS -> OOS GRID ──
    print("\n=== 2. PRE-REGISTERED 45-CELL GRID (IS breach-first, return-second -> OOS once) ===", flush=True)
    units = (0.0035, 0.0040, 0.0045, 0.0050, 0.0055)
    heats = (0.030, 0.035, 0.040)
    opens = (10, 12, 16)
    grid_rows = []
    for u in units:
        for h in heats:
            for mo in opens:
                cfg = c9r.RulesConfig(base_unit_pct=u, max_heat_pct=h, max_open=mo, max_dir=4)
                r_is = simulate(grid_ts, panel, cands, cfg, t_start_idx=0, t_end_idx=is_end_idx)
                grid_rows.append({
                    "unit_pct": round(u * 100, 2), "heat_pct": round(h * 100, 1), "max_open": mo,
                    "is_ret": r_is["ret_pct"], "is_sh": r_is["sh"], "is_mdd_c": r_is["mdd_close_pct"],
                    "is_mdd_ib": r_is["mdd_worst_pct"], "is_wd_c": r_is["worst_day_close_pct"],
                    "is_wd_ib": r_is["worst_day_ib_pct"], "is_brd_c": r_is["br_day_close_cnt"],
                    "is_brd_ib": r_is["br_day_ib_cnt"], "is_brs_c": int(r_is["static_breached_close"]),
                    "is_brs_ib": int(r_is["static_breached_ib"]),
                })
    gdf = pd.DataFrame(grid_rows).sort_values(
        ["is_brs_ib", "is_brd_ib", "is_brs_c", "is_brd_c", "is_ret"],
        ascending=[True, True, True, True, False],
    ).reset_index(drop=True)
    print(gdf.head(10).to_string(index=False), flush=True)

    # Top-3 IS winners evaluated blindly ONCE on OOS + FULL
    top3 = gdf.head(3).to_dict("records")
    # Always include shipped CORE9_SAFE_045_5K (0.45 / 3.5 / 12 / 4) too for side-by-side comparison
    eval_specs = [("IS_RANK1", top3[0]["unit_pct"]/100, top3[0]["heat_pct"]/100, int(top3[0]["max_open"]), 4, None, "BALANCE", c9r.CORE9_PROP_VENUES)]
    for idx_t in (1, 2):
        eval_specs.append((f"IS_RANK{idx_t+1}", top3[idx_t]["unit_pct"]/100, top3[idx_t]["heat_pct"]/100, int(top3[idx_t]["max_open"]), 4, None, "BALANCE", c9r.CORE9_PROP_VENUES))
    eval_specs.append(("SHIPPED_045_H35_O12_D4", 0.0045, 0.035, 12, 4, None, "BALANCE", c9r.CORE9_PROP_VENUES))
    # Zero-trial ablations around shipped 0.45/3.5/12/4
    eval_specs.extend([
        ("ABL_DROP_VOLEXP_CORE8", 0.0045, 0.035, 12, 4, None, "BALANCE", tuple(v for v in c9r.CORE9_PROP_VENUES if v != "VOLEXP_DRY")),
        ("ABL_DROP_VOL_LAG_CORE7", 0.0045, 0.035, 12, 4, None, "BALANCE", tuple(v for v in c9r.CORE9_PROP_VENUES if v not in ("VOLEXP_DRY", "BTC_LAG_DRY"))),
        ("ABL_CRYPTO_BETA_CAP3", 0.0045, 0.035, 12, 4, 3, "BALANCE", c9r.CORE9_PROP_VENUES),
        ("ABL_MAX_DIR5", 0.0045, 0.035, 12, 5, None, "BALANCE", c9r.CORE9_PROP_VENUES),
        ("ABL_BRIGHTFUNDED_4_8", 0.0045, 0.035, 12, 4, None, "MAX_BAL_EQ", c9r.CORE9_PROP_VENUES),
    ])

    print("\n=== 3. OOS & FULL EVALUATION (incl. Clopper-Pearson UB95, DSR_564, Stress) ===", flush=True)
    eval_results: dict[str, Any] = {}
    shipped_full = None
    for lbl, u, h, mo, md, mcd, dmode, av in eval_specs:
        d_lim, s_lim = (0.04, 0.08) if dmode == "MAX_BAL_EQ" else (0.05, 0.10)
        cfg = c9r.RulesConfig(
            base_unit_pct=u, max_heat_pct=h, max_open=mo, max_dir=md,
            max_crypto_dir=mcd, daily_lim_pct=d_lim, static_dd_pct=s_lim,
            daily_ref_mode=dmode, allowed_venues=av,
        )
        r_oo = simulate(grid_ts, panel, cands, cfg, t_start_idx=oos_start_idx)
        r_fl = simulate(grid_ts, panel, cands, cfg)
        r_st = simulate(grid_ts, panel, cands_st, cfg)
        _, dsr_oo = deflated_sharpe(pd.Series(r_oo["daily_rets"]), m_trials=PRIOR_TRIALS + GRID_TRIALS)
        _, dsr_fl = deflated_sharpe(pd.Series(r_fl["daily_rets"]), m_trials=PRIOR_TRIALS + GRID_TRIALS)
        spa_oo = hansen_spa_p(r_oo["daily_rets"], n_boot=1000, blk=7, seed=42)
        eval_results[lbl] = {
            "cfg": {"unit_pct": round(u*100,2), "heat_pct": round(h*100,1), "max_open": mo, "max_dir": md, "max_crypto_dir": mcd, "daily_mode": dmode, "n_lanes": len(av)},
            "OOS": _strip_arrays(r_oo),
            "FULL": _strip_arrays(r_fl),
            "FULL_STRESS": {"end_eq": r_st["end_eq"], "ret_pct": r_st["ret_pct"], "sh": r_st["sh"], "mdd_close_pct": r_st["mdd_close_pct"], "br_day_ib_cnt": r_st["br_day_ib_cnt"]},
            "dsr564_oos_pct": round(100.0 * dsr_oo, 1),
            "dsr564_full_pct": round(100.0 * dsr_fl, 1),
            "spa_oos": spa_oo,
        }
        if lbl == "SHIPPED_045_H35_O12_D4":
            shipped_full = r_fl
        print(
            f"  {lbl:24s} | FULL=${r_fl['end_eq']:>8,.2f} ({r_fl['ret_pct']:+5.1f}%) Sh={r_fl['sh']:.2f} MDD={r_fl['mdd_close_pct']:+5.2f}/{r_fl['mdd_worst_pct']:+5.2f}% "
            f"WD={r_fl['worst_day_close_pct']:+5.2f}/{r_fl['worst_day_ib_pct']:+5.2f}% BrD={r_fl['br_day_close_cnt']}/{r_fl['br_day_ib_cnt']} UB95={r_fl['br_day_ib_ub95_pct']:.2f}% | "
            f"OOS={r_oo['ret_pct']:+5.1f}% Sh={r_oo['sh']:.2f} BrD_ib={r_oo['br_day_ib_cnt']} UB95={r_oo['br_day_ib_ub95_pct']:.2f}% DSR564={100*dsr_oo:.1f}% SPA={spa_oo:.4f} | Str=${r_st['end_eq']:,.0f}",
            flush=True,
        )

    # Also test old 0.95%/5.5% reference for exact apples-to-apples breach contrast
    old_cfg = c9r.RulesConfig(base_unit_pct=0.0095, max_heat_pct=0.055, max_open=18, max_dir=5)
    old_fl = simulate(grid_ts, panel, cands, old_cfg)
    print(
        f"  {'OLD_095_H55_O18_D5':24s} | FULL=${old_fl['end_eq']:>8,.2f} ({old_fl['ret_pct']:+5.1f}%) Sh={old_fl['sh']:.2f} MDD={old_fl['mdd_close_pct']:+5.2f}/{old_fl['mdd_worst_pct']:+5.2f}% "
        f"WD={old_fl['worst_day_close_pct']:+5.2f}/{old_fl['worst_day_ib_pct']:+5.2f}% BrD={old_fl['br_day_close_cnt']}/{old_fl['br_day_ib_cnt']} BrS={int(old_fl['static_breached_close'])}/{int(old_fl['static_breached_ib'])}",
        flush=True,
    )

    # ── 4) VIDEO CONCEPTS (Chunk, PF ex-best, Autocorr, GARCH 4-regime, DD Shield) ──
    print("\n=== 4. VIDEO CONCEPTS AUDIT ON CANONICAL SHIPPED_045 STREAM ===", flush=True)
    vid = video_concepts_audit(shipped_full, panel, grid_ts)
    print(json.dumps(vid, indent=2), flush=True)

    # Save JSON
    payload = {
        "generated_utc": pd.Timestamp.now(tz="UTC").isoformat(),
        "meta": cmeta,
        "trials": {"prior": PRIOR_TRIALS, "grid_cells": GRID_TRIALS, "total_m": PRIOR_TRIALS + GRID_TRIALS},
        "invariance": inv,
        "grid_is_top10": gdf.head(10).to_dict("records"),
        "grid_is_all45": gdf.to_dict("records"),
        "old_095_ref": _strip_arrays(old_fl),
        "evaluations": eval_results,
        "video_concepts_on_core9": vid,
        "elapsed_sec": round(time.time() - t0, 1),
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\nSAVED -> {OUT_JSON} ({time.time()-t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
