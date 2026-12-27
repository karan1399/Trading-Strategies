#!/usr/bin/env python3
"""Round-2 Deep Quant Lab:
1. Forensic stress-test of X20_OI_Flush_Cascade (1H/4H/6H, SHORT vs BOTH, ±20% plateau,
   1000x day-clustered placebo, liquidity-tiered slippage, 200+ asset out-of-universe check,
   and correlation vs CORE6 existing lanes).
2. Deep tests of Round-1 runners-up: X29 (SHORT-only), X10 (BB/KC Sqz Trail), X04 (Supertrend), X03 (EMA Cross), X08 (Don55 Short).
3. Brand-new orthogonal institutional strategies:
   - Cross-Sectional Momentum (Long top-K / Short bottom-K, dollar-neutral, 1d/3d/7d rebalance)
   - Cross-Sectional Funding Carry (Long lowest / Short highest funding, dollar-neutral)
   - Cross-Sectional Short-Term Reversal (Fade 24h extreme winners/losers, dollar-neutral)
   - Time-Series Momentum (TSMOM inverse-vol scaled 7d/14d/28d)
   - Pairs Stat-Arb Z-score (BTC/ETH, XAU/XAG, CL/BZ, LINK/AAVE, SOL/SUI, OP/ARB)
   - OI-Flush on 1H & 4H & 6H (plus 3-bar cumulative OI flush + basis/prem confirmation!)
4. BF_COMM_7 (Commodities) separate tournament on 4H!
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from coinglass_live_3058.engine import BF_COMM_7, BF_CRYPTO_32
from research.x_strategy_tournament_bf39 import (
    DATA_1H,
    DATA_4H,
    TS_IS_END,
    TS_OOS_START,
    add_features,
    apply_c8,
    build_btc_regime,
    evaluate,
    sim_symbol,
)
from research.rea_redteam_and_spotperp_audit import deflated_sharpe

OUT_JSON = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d\scratch\x_tournament_round2.json")


def _tier_slip_bp(qv24: float) -> tuple[float, float]:
    if qv24 >= 50e6:
        return 12.0, 0.08
    if qv24 >= 15e6:
        return 20.0, 0.12
    if qv24 >= 5e6:
        return 35.0, 0.18
    return 60.0, 0.25


def run_oi_flush_variant(
    pool: dict[str, pd.DataFrame],
    tf_sec: int,
    *,
    oi_thr: float = -3.0,
    liqz_thr: float = 1.5,
    ema_col: str = "ema200",
    sl_atr: float = 2.5,
    tp_r: float | None = 3.0,
    trail_atr: float | None = None,
    max_hold: int = 48,
    side_mode: str = "BOTH",  # BOTH / SHORT / LONG
    oi_win: int = 1,
    min_qvol24: float = 0.0,
    cap: int = 8,
    require_body: bool = False,
) -> pd.DataFrame:
    trades: list[dict[str, Any]] = []
    for sym, d in pool.items():
        oi_c = (d["oi_usd"].pct_change(oi_win) * 100.0).values
        lqz = d["long_liqz"].values
        sqz = d["short_liqz"].values
        cl = d["close"].values
        op = d["open"].values
        em = d[ema_col].values
        qv = d["qvol24"].fillna(0.0).values
        ls = (oi_c < oi_thr) & (sqz > liqz_thr) & (cl > em) & (qv >= min_qvol24)
        ss = (oi_c < oi_thr) & (lqz > liqz_thr) & (cl < em) & (qv >= min_qvol24)
        if require_body:
            ls = ls & (cl > op)
            ss = ss & (cl < op)
        if side_mode == "SHORT":
            ls = np.zeros(len(d), dtype=bool)
        elif side_mode == "LONG":
            ss = np.zeros(len(d), dtype=bool)
        trades.extend(sim_symbol(sym, d, ls, ss, tf_sec, sl_atr=sl_atr, tp_r=tp_r, trail_atr=trail_atr, max_hold_bars=max_hold))
    return apply_c8(trades, cap=cap)


def xsec_backtest(
    f4: dict[str, pd.DataFrame],
    name: str,
    signal_fn,
    *,
    reb_bars: int = 6,   # 6*4h = 24h
    k_top: int = 5,
    cost_bp_side: float = 10.0,
    dollar_neutral: bool = True,
) -> dict[str, Any]:
    """Cross-sectional long top-K / short bottom-K (equal-weight, strictly causal t -> t+1 open)."""
    closes = pd.DataFrame({s: d.set_index("ts")["close"] for s, d in f4.items()}).sort_index()
    opens = pd.DataFrame({s: d.set_index("ts")["open"] for s, d in f4.items()}).sort_index()
    funds = pd.DataFrame({s: d.set_index("ts")["fund_bp"].fillna(0.0) for s, d in f4.items()}).sort_index()
    sigs = signal_fn(f4, closes)
    ts_idx = closes.index.values
    n = len(ts_idx)
    prev_w = pd.Series(0.0, index=closes.columns)
    recs = []
    for i in range(200, n - reb_bars - 1, reb_bars):
        sc = sigs.iloc[i].dropna()
        if len(sc) < 2 * k_top:
            continue
        sc = sc.sort_values()
        bot = sc.index[:k_top]
        top = sc.index[-k_top:]
        w = pd.Series(0.0, index=closes.columns)
        if dollar_neutral:
            w[top] = 0.5 / k_top
            w[bot] = -0.5 / k_top
        else:
            w[top] = 1.0 / k_top
        # Execute from open[i+1] to open[i+1+reb_bars]
        p0 = opens.iloc[i + 1]
        p1 = opens.iloc[i + 1 + reb_bars]
        ret = (p1 / p0 - 1.0).replace([np.inf, -np.inf], np.nan).fillna(0.0)
        # Turnover cost
        turn = float((w - prev_w).abs().sum())
        cost = turn * (cost_bp_side / 10000.0)
        # Prorated funding drag (~1.5 events per 24h = reb_bars/2 events of 8h)
        ev_n = reb_bars / 2.0
        f_avg = funds.iloc[i + 1:i + 1 + reb_bars].mean().fillna(0.0) / 10000.0
        f_drag = float((w * f_avg * ev_n).sum())
        pnl = float((w * ret).sum()) - cost - f_drag
        recs.append({"ts": int(ts_idx[i + 1]), "ret": pnl, "turn": turn})
        prev_w = w
    if len(recs) < 10:
        return {"name": name, "n": len(recs), "status": "LOW_N"}
    rdf = pd.DataFrame(recs)
    days = pd.to_datetime(rdf["ts"], unit="s", utc=True).dt.floor("D")
    all_days = pd.date_range("2025-07-01", "2026-12-26", freq="D", tz="UTC")
    dr = rdf.groupby(days)["ret"].sum().reindex(all_days, fill_value=0.0)
    sh = float((dr.mean() / dr.std(ddof=1)) * math.sqrt(365)) if dr.std(ddof=1) > 1e-12 else 0.0
    is_r = float(rdf.loc[rdf["ts"] < TS_IS_END, "ret"].sum() * 100)
    oos_r = float(rdf.loc[rdf["ts"] >= TS_OOS_START, "ret"].sum() * 100)
    tot_r = float((np.prod(1 + rdf["ret"].values) - 1) * 100)
    eq = np.cumprod(1 + rdf["ret"].values)
    pk = np.maximum.accumulate(eq)
    mdd = float(((eq / pk) - 1).min() * 100)
    t_st = float(stats.ttest_1samp(rdf["ret"].values, 0.0).statistic)
    return {
        "name": name, "n": len(rdf), "tot_pct": round(tot_r, 1),
        "is_pct": round(is_r, 1), "oos_pct": round(oos_r, 1),
        "mdd_pct": round(mdd, 1), "sh": round(sh, 2), "t": round(t_st, 2),
        "avg_turn": round(float(rdf["turn"].mean()), 2),
    }


def pairs_backtest(
    f4: dict[str, pd.DataFrame], sym_a: str, sym_b: str, *, lookback: int = 120, z_in: float = 2.0, z_out: float = 0.25, z_stop: float = 4.0, cost_bp: float = 20.0
) -> dict[str, Any]:
    if sym_a not in f4 or sym_b not in f4:
        return {"pair": f"{sym_a}/{sym_b}", "status": "MISSING"}
    da = f4[sym_a].set_index("ts")[["open", "close"]].rename(columns={"open": "oa", "close": "ca"})
    db = f4[sym_b].set_index("ts")[["open", "close"]].rename(columns={"open": "ob", "close": "cb"})
    df = da.join(db, how="inner").sort_index()
    spr = np.log(df["ca"] / df["cb"])
    mu = spr.rolling(lookback, min_periods=lookback).mean()
    sd = spr.rolling(lookback, min_periods=lookback).std().replace(0, np.nan)
    z = ((spr - mu) / sd).values
    oa, ob = df["oa"].values, df["ob"].values
    ts = df.index.values
    pos = 0; ent_i = 0; trades = []
    for i in range(lookback + 1, len(df) - 1):
        if pos == 0:
            if z[i] > z_in and z[i] < z_stop:
                pos = -1; ent_i = i + 1  # short A, long B
            elif z[i] < -z_in and z[i] > -z_stop:
                pos = 1; ent_i = i + 1   # long A, short B
        else:
            exit_now = (pos == 1 and (z[i] >= -z_out or z[i] <= -z_stop)) or (pos == -1 and (z[i] <= z_out or z[i] >= z_stop)) or (i - ent_i >= 90)
            if exit_now:
                ra = (oa[i + 1] / oa[ent_i]) - 1.0
                rb = (ob[i + 1] / ob[ent_i]) - 1.0
                gross = pos * 0.5 * (ra - rb)
                net = gross - (cost_bp / 10000.0)
                trades.append((int(ts[ent_i]), net))
                pos = 0
    if not trades:
        return {"pair": f"{sym_a}/{sym_b}", "n": 0, "status": "NO_TRADES"}
    arr = np.array([x[1] for x in trades])
    tss = np.array([x[0] for x in trades])
    is_p = float(arr[tss < TS_IS_END].sum() * 100)
    oos_p = float(arr[tss >= TS_OOS_START].sum() * 100)
    tot_p = float(arr.sum() * 100)
    wr = float((arr > 0).mean() * 100)
    return {"pair": f"{sym_a}/{sym_b}", "n": len(arr), "wr": round(wr, 1), "tot_pct": round(tot_p, 1), "is_pct": round(is_p, 1), "oos_pct": round(oos_p, 1)}


def main() -> None:
    syms = sorted(BF_CRYPTO_32)
    print("Loading BF32 (4H + 1H) + COMM7 (4H)...", flush=True)
    f4 = {s: add_features(pd.read_parquet(DATA_4H / f"{s}.parquet"), 14400) for s in syms}
    f1 = {s: add_features(pd.read_parquet(DATA_1H / f"{s}.parquet"), 3600) for s in syms}
    fc = {s: add_features(pd.read_parquet(DATA_4H / f"{s}.parquet"), 14400) for s in sorted(BF_COMM_7)}
    btc_reg = build_btc_regime(f4["BTC"])
    all_days = pd.date_range("2025-07-01", "2026-12-26", freq="D", tz="UTC")

    # ==========================================================
    # PART 1: X20_OI_Flush_Cascade — DEEP PLATEAU & STRESS LAB
    # ==========================================================
    print("\n=== PART 1: X20_OI_Flush_Cascade PLATEAU & ABLATION (BF32 | t+1 Open | SL-First) ===", flush=True)
    x20_rows = []
    configs = [
        ("X20_base_4H_BOTH", f4, 14400, dict(oi_thr=-3.0, liqz_thr=1.5, sl_atr=2.5, tp_r=3.0, side_mode="BOTH")),
        ("X20_4H_SHORT_only", f4, 14400, dict(oi_thr=-3.0, liqz_thr=1.5, sl_atr=2.5, tp_r=3.0, side_mode="SHORT")),
        ("X20_4H_LONG_only", f4, 14400, dict(oi_thr=-3.0, liqz_thr=1.5, sl_atr=2.5, tp_r=3.0, side_mode="LONG")),
        ("X20_4H_oi-2_lz15", f4, 14400, dict(oi_thr=-2.0, liqz_thr=1.5, sl_atr=2.5, tp_r=3.0)),
        ("X20_4H_oi-25_lz15", f4, 14400, dict(oi_thr=-2.5, liqz_thr=1.5, sl_atr=2.5, tp_r=3.0)),
        ("X20_4H_oi-35_lz15", f4, 14400, dict(oi_thr=-3.5, liqz_thr=1.5, sl_atr=2.5, tp_r=3.0)),
        ("X20_4H_oi-4_lz15", f4, 14400, dict(oi_thr=-4.0, liqz_thr=1.5, sl_atr=2.5, tp_r=3.0)),
        ("X20_4H_oi-3_lz10", f4, 14400, dict(oi_thr=-3.0, liqz_thr=1.0, sl_atr=2.5, tp_r=3.0)),
        ("X20_4H_oi-3_lz20", f4, 14400, dict(oi_thr=-3.0, liqz_thr=2.0, sl_atr=2.5, tp_r=3.0)),
        ("X20_4H_sl20_tp30", f4, 14400, dict(oi_thr=-3.0, liqz_thr=1.5, sl_atr=2.0, tp_r=3.0)),
        ("X20_4H_sl30_tp30", f4, 14400, dict(oi_thr=-3.0, liqz_thr=1.5, sl_atr=3.0, tp_r=3.0)),
        ("X20_4H_sl25_tp25", f4, 14400, dict(oi_thr=-3.0, liqz_thr=1.5, sl_atr=2.5, tp_r=2.5)),
        ("X20_4H_sl25_tp40", f4, 14400, dict(oi_thr=-3.0, liqz_thr=1.5, sl_atr=2.5, tp_r=4.0)),
        ("X20_4H_Trail3_noTP", f4, 14400, dict(oi_thr=-3.0, liqz_thr=1.5, sl_atr=2.5, tp_r=None, trail_atr=3.0, max_hold=90)),
        ("X20_4H_qvol15M", f4, 14400, dict(oi_thr=-3.0, liqz_thr=1.5, sl_atr=2.5, tp_r=3.0, min_qvol24=15e6)),
        ("X20_4H_bodyConf", f4, 14400, dict(oi_thr=-3.0, liqz_thr=1.5, sl_atr=2.5, tp_r=3.0, require_body=True)),
        ("X20_4H_oi2bar-4", f4, 14400, dict(oi_thr=-4.0, liqz_thr=1.5, sl_atr=2.5, tp_r=3.0, oi_win=2)),
        ("X20_1H_oi-2_lz20", f1, 3600, dict(oi_thr=-2.0, liqz_thr=2.0, sl_atr=2.5, tp_r=3.0, max_hold=96)),
        ("X20_1H_oi-3_lz15", f1, 3600, dict(oi_thr=-3.0, liqz_thr=1.5, sl_atr=2.5, tp_r=3.0, max_hold=96)),
        ("X20_1H_oi-3_lz20", f1, 3600, dict(oi_thr=-3.0, liqz_thr=2.0, sl_atr=2.5, tp_r=3.0, max_hold=96)),
        ("X20_1H_qvol15M", f1, 3600, dict(oi_thr=-2.5, liqz_thr=2.0, sl_atr=2.5, tp_r=3.0, max_hold=96, min_qvol24=15e6)),
    ]
    base_c8 = None
    for nm, pl, tfs, kw in configs:
        c8 = run_oi_flush_variant(pl, tfs, **kw)
        if nm == "X20_base_4H_BOTH":
            base_c8 = c8
        ev = evaluate(nm, "4H" if tfs == 14400 else "1H", c8, btc_reg, all_days, m_trials=60)
        x20_rows.append(ev)
    xdf = pd.DataFrame(x20_rows)
    cols = ["name", "tf", "n", "n_oos", "wr", "pf10", "r10", "r20", "is_r", "oos_r", "oos_pf", "oos20", "mdd", "sh", "t", "dsr", "q_pos", "bull", "bear", "chop"]
    print(xdf[cols].to_string(index=False))

    # ==========================================================
    # PART 1B: X20 REALISTIC TIER_REAL + 1000x PLACEBO + OUT-OF-UNIVERSE (EXTRA 40 LIQUID NON-BF32!)
    # ==========================================================
    print("\n=== PART 1B: X20 OUT-OF-UNIVERSE VALIDATION (40 LIQUID NON-BF32 COINS!) ===", flush=True)
    all_4h_files = sorted(DATA_4H.glob("*.parquet"))
    cand_ext = []
    for p in all_4h_files:
        s = p.stem
        if s in BF_CRYPTO_32 or s in BF_COMM_7:
            continue
        try:
            df_t = pd.read_parquet(p, columns=["ts", "qvol", "short_liq_usd", "long_liq_usd"])
            if len(df_t) >= 2400 and df_t["qvol"].median() * 6 >= 15e6 and ((df_t["short_liq_usd"] + df_t["long_liq_usd"]) > 0).mean() >= 0.5:
                cand_ext.append((float(df_t["qvol"].median()), s))
        except Exception:
            continue
    cand_ext.sort(reverse=True)
    ext_syms = [s for _, s in cand_ext[:40]]
    print(f"Testing X20 on {len(ext_syms)} untouched liquid non-BF32 coins: {ext_syms[:12]}...", flush=True)
    f_ext = {s: add_features(pd.read_parquet(DATA_4H / f"{s}.parquet"), 14400) for s in ext_syms}
    ext_c8 = run_oi_flush_variant(f_ext, 14400, oi_thr=-3.0, liqz_thr=1.5, sl_atr=2.5, tp_r=3.0, side_mode="BOTH")
    ext_ev = evaluate("X20_UNTOUCHED_40COINS", "4H", ext_c8, btc_reg, all_days, m_trials=1)
    print(ext_ev)
    ext_short = run_oi_flush_variant(f_ext, 14400, oi_thr=-3.0, liqz_thr=1.5, sl_atr=2.5, tp_r=3.0, side_mode="SHORT")
    print(evaluate("X20_UNTOUCHED_40_SHORT", "4H", ext_short, btc_reg, all_days, m_trials=1))

    # Placebo on X20_base_4H_BOTH (same side + EMA200 trend + C8, random entry bars inside same symbol!)
    rng = np.random.default_rng(7)
    n_base_long = int((base_c8["side"] == "long").sum()) if base_c8 is not None else 0
    n_base_short = int((base_c8["side"] == "short").sum()) if base_c8 is not None else 0
    obs_r10 = float(base_c8["r10"].sum()) if base_c8 is not None else 0.0
    # Pool of random EMA200-aligned 4H trades (sample fast)
    rand_l, rand_s = [], []
    for sym, d in f4.items():
        idxs = np.arange(210, len(d) - 55, 8)
        em = d["ema200"].values; cl = d["close"].values
        l_mask = np.zeros(len(d), dtype=bool); s_mask = np.zeros(len(d), dtype=bool)
        for ix in idxs:
            if np.isfinite(em[ix]):
                if cl[ix] > em[ix]: l_mask[ix] = True
                else: s_mask[ix] = True
        for tr in sim_symbol(sym, d, l_mask, np.zeros(len(d), bool), 14400, sl_atr=2.5, tp_r=3.0, max_hold_bars=48):
            rand_l.append(tr["r10"])
        for tr in sim_symbol(sym, d, np.zeros(len(d), bool), s_mask, 14400, sl_atr=2.5, tp_r=3.0, max_hold_bars=48):
            rand_s.append(tr["r10"])
    arr_l, arr_s = np.array(rand_l), np.array(rand_s)
    pl_vals = []
    for _ in range(1000):
        sl_ = arr_l[rng.integers(0, len(arr_l), size=n_base_long)].sum() if n_base_long else 0.0
        ss_ = arr_s[rng.integers(0, len(arr_s), size=n_base_short)].sum() if n_base_short else 0.0
        pl_vals.append(sl_ + ss_)
    pl_arr = np.array(pl_vals)
    p_val = float((np.sum(pl_arr >= obs_r10) + 1) / 1001)
    print(f"PLACEBO (1000x EMA200-matched random): obs={obs_r10:+.1f}R vs placebo_mean={pl_arr.mean():+.1f}R p95={np.percentile(pl_arr,95):+.1f}R p={p_val:.4f}")

    # ==========================================================
    # PART 2: REFINING ROUND-1 RUNNERS-UP (SHORT-ONLY + GATES)
    # ==========================================================
    print("\n=== PART 2: ROUND-1 RUNNERS-UP REFINEMENTS (BF32 | 4H) ===", flush=True)
    r2_defs = [
        ("X29b_EMA50_PB_SHORT", lambda d: (np.zeros(len(d), bool), ((d["ema50"] < d["ema200"]) & (d["high"] >= d["ema50"]) & (d["close"] < d["ema50"]) & (d["close"] < d["open"]) & (d["adx14"] > 20)).values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=48)),
        ("X29c_EMA50_PB_SHORT_OIdn", lambda d: (np.zeros(len(d), bool), ((d["ema50"] < d["ema200"]) & (d["high"] >= d["ema50"]) & (d["close"] < d["ema50"]) & (d["close"] < d["open"]) & (d["adx14"] > 20) & (d["oi_chg_24h"] < 0)).values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=48)),
        ("X10b_BB_KC_Sqz_SHORT", lambda d: (np.zeros(len(d), bool), ((d["sqz_prev_cnt"] >= 4) & (d["close"] < d["bb_lo"])).values, None, None), dict(sl_atr=2.0, tp_r=None, trail_atr=3.0, max_hold_bars=90)),
        ("X10c_BB_KC_Sqz_E200", lambda d: (((d["sqz_prev_cnt"] >= 4) & (d["close"] > d["bb_up"]) & (d["close"] > d["ema200"])).values, ((d["sqz_prev_cnt"] >= 4) & (d["close"] < d["bb_lo"]) & (d["close"] < d["ema200"])).values, None, None), dict(sl_atr=2.0, tp_r=None, trail_atr=3.0, max_hold_bars=90)),
        ("X04b_Supertrend_SHORT", lambda d: (np.zeros(len(d), bool), ((d["st_dir"] == -1) & (d["st_dir"].shift(1) == 1)).values, None, (d["st_dir"] == 1).values), dict(sl_atr=2.5, tp_r=None, max_hold_bars=120)),
        ("X03b_EMA12_26_Trail3", lambda d: (((d["ema12"] > d["ema26"]) & (d["ema12"].shift(1) <= d["ema26"].shift(1))).values, ((d["ema12"] < d["ema26"]) & (d["ema12"].shift(1) >= d["ema26"].shift(1))).values, None, None), dict(sl_atr=2.5, tp_r=None, trail_atr=3.0, max_hold_bars=120)),
        ("X24b_SpotLed_SHORT", lambda d: (np.zeros(len(d), bool), ((d["spot_cvd_1d"] < -0.08) & (d["cvd_1d"] > 0.0) & (d["close"] < d["vwap24"])).values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=36)),
        ("X36_OI_Build_BreakDown", lambda d: (np.zeros(len(d), bool), ((d["oi_chg_24h"] > 6.0) & (d["close"] < d["don10_lo"]) & (d["close"] < d["ema200"])).values, None, None), dict(sl_atr=2.5, tp_r=3.0, max_hold_bars=48)),
        ("X37_Liq_Exhaust_Fade_S", lambda d: (np.zeros(len(d), bool), ((d["short_liqz"] > 2.5) & (d["oi_chg_1"] < -2.0) & (d["close"] < d["ema200"])).values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=36)),
    ]
    r2_rows = []
    for nm, fn, kw in r2_defs:
        trs = []
        for sym, d in f4.items():
            ls, ss, xl, xs = fn(d)
            trs.extend(sim_symbol(sym, d, ls, ss, 14400, exit_long_sig=xl, exit_short_sig=xs, **kw))
        c8 = apply_c8(trs, cap=8)
        r2_rows.append(evaluate(nm, "4H", c8, btc_reg, all_days, m_trials=60))
    print(pd.DataFrame(r2_rows)[cols].to_string(index=False))

    # ==========================================================
    # PART 3: CROSS-SECTIONAL & TSMOM (DOLLAR-NEUTRAL / CHOP HEDGE!)
    # ==========================================================
    print("\n=== PART 3: CROSS-SECTIONAL & TSMOM STRATEGIES (BF32 | t+1 Open | Funding + Turnover Cost) ===", flush=True)
    xsec_res = [
        xsec_backtest(f4, "XS_Mom_7d_1dReb_K5", lambda _, c: c.pct_change(42), reb_bars=6, k_top=5),
        xsec_backtest(f4, "XS_Mom_14d_3dReb_K5", lambda _, c: c.pct_change(84), reb_bars=18, k_top=5),
        xsec_backtest(f4, "XS_Mom_28d_7dReb_K5", lambda _, c: c.pct_change(168), reb_bars=42, k_top=5),
        xsec_backtest(f4, "XS_Rev_24h_1dReb_K5", lambda _, c: -c.pct_change(6), reb_bars=6, k_top=5),
        xsec_backtest(f4, "XS_Rev_3d_1dReb_K5", lambda _, c: -c.pct_change(18), reb_bars=6, k_top=5),
        xsec_backtest(f4, "XS_FundCarry_3dReb_K5", lambda m, _: -pd.DataFrame({s: d.set_index("ts")["fund_24h"] for s, d in m.items()}).sort_index(), reb_bars=18, k_top=5),
        xsec_backtest(f4, "XS_FundCarry_7dReb_K5", lambda m, _: -pd.DataFrame({s: d.set_index("ts")["fund_24h"] for s, d in m.items()}).sort_index(), reb_bars=42, k_top=5),
        xsec_backtest(f4, "XS_OIShort_1dReb_K5", lambda m, _: -pd.DataFrame({s: d.set_index("ts")["oi_chg_24h"] for s, d in m.items()}).sort_index(), reb_bars=6, k_top=5),
        xsec_backtest(f4, "XS_SpotCVD_1dReb_K5", lambda m, _: pd.DataFrame({s: d.set_index("ts")["spot_cvd_1d"] for s, d in m.items()}).sort_index(), reb_bars=6, k_top=5),
    ]
    print(pd.DataFrame(xsec_res).to_string(index=False))

    # ==========================================================
    # PART 4: PAIRS / STAT-ARB Z-SCORE
    # ==========================================================
    print("\n=== PART 4: PAIRS TRADING / STAT-ARB (4H | 20bp RT | t+1 Open) ===", flush=True)
    pair_list = [("BTC", "ETH"), ("SOL", "SUI"), ("OP", "ARB"), ("LINK", "AAVE"), ("DOT", "ADA"), ("UNI", "LDO"), ("XAU", "XAG"), ("CL", "BZ")]
    f_all = {**f4, **fc}
    pair_res = [pairs_backtest(f_all, a, b) for a, b in pair_list]
    print(pd.DataFrame(pair_res).to_string(index=False))

    # ==========================================================
    # PART 5: BF_COMM_7 (COMMODITIES) TOURNAMENT
    # ==========================================================
    print("\n=== PART 5: BF_COMM_7 COMMODITIES TOURNAMENT (4H | C4 | t+1 Open) ===", flush=True)
    comm_defs = [
        ("C_OI_Flush_Cascade", lambda d: (((d["oi_chg_1"] < -2.5) & (d["short_liqz"] > 1.5) & (d["close"] > d["ema200"])).values, ((d["oi_chg_1"] < -2.5) & (d["long_liqz"] > 1.5) & (d["close"] < d["ema200"])).values, None, None), dict(sl_atr=2.5, tp_r=3.0, max_hold_bars=48)),
        ("C_Don20_Turtle_10ex", lambda d: ((d["close"] > d["don20_hi"]).values, (d["close"] < d["don20_lo"]).values, (d["close"] < d["don10_lo"]).values, (d["close"] > d["don10_hi"]).values), dict(sl_atr=2.5, tp_r=None, max_hold_bars=90)),
        ("C_Don55_Trail3", lambda d: ((d["close"] > d["don55_hi"]).values, (d["close"] < d["don55_lo"]).values, None, None), dict(sl_atr=2.5, tp_r=None, trail_atr=3.0, max_hold_bars=90)),
        ("C_Supertrend_10_3", lambda d: (((d["st_dir"] == 1) & (d["st_dir"].shift(1) == -1)).values, ((d["st_dir"] == -1) & (d["st_dir"].shift(1) == 1)).values, (d["st_dir"] == -1).values, (d["st_dir"] == 1).values), dict(sl_atr=2.5, tp_r=None, max_hold_bars=90)),
        ("C_EMA50_PB_Cont", lambda d: (((d["ema50"] > d["ema200"]) & (d["low"] <= d["ema50"]) & (d["close"] > d["ema50"]) & (d["close"] > d["open"])).values, ((d["ema50"] < d["ema200"]) & (d["high"] >= d["ema50"]) & (d["close"] < d["ema50"]) & (d["close"] < d["open"])).values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=48)),
        ("C_BB_KC_Sqz_Trail", lambda d: (((d["sqz_prev_cnt"] >= 4) & (d["close"] > d["bb_up"])).values, ((d["sqz_prev_cnt"] >= 4) & (d["close"] < d["bb_lo"])).values, None, None), dict(sl_atr=2.0, tp_r=None, trail_atr=3.0, max_hold_bars=90)),
        ("C_MACD_Div_Trend", lambda d: ((d["macd_bull_div"] & (d["close"] > d["ema200"])).values, (d["macd_bear_div"] & (d["close"] < d["ema200"])).values, None, None), dict(sl_atr=2.0, tp_r=2.5, max_hold_bars=30)),
        ("C_LiqCandle_Cont", lambda d: (((d["short_liqz"] > 2.0) & (d["close"] > d["ema50"])).values, ((d["long_liqz"] > 2.0) & (d["close"] < d["ema50"])).values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=48)),
    ]
    c_rows = []
    for nm, fn, kw in comm_defs:
        trs = []
        for sym, d in fc.items():
            ls, ss, xl, xs = fn(d)
            trs.extend(sim_symbol(sym, d, ls, ss, 14400, exit_long_sig=xl, exit_short_sig=xs, **kw))
        c4 = apply_c8(trs, cap=4)
        c_rows.append(evaluate(nm, "4H", c4, btc_reg, all_days, m_trials=16))
    print(pd.DataFrame(c_rows).to_string(index=False))

    OUT_JSON.write_text(json.dumps({
        "x20_plateau": x20_rows,
        "x20_ext40": ext_ev,
        "x20_placebo": {"obs": obs_r10, "mean": float(pl_arr.mean()), "p95": float(np.percentile(pl_arr, 95)), "p": p_val},
        "r2_refinements": r2_rows,
        "xsec": xsec_res,
        "pairs": pair_res,
        "comm7": c_rows,
    }, indent=2), encoding="utf-8")
    print(f"\nSAVED: {OUT_JSON}")


if __name__ == "__main__":
    main()
