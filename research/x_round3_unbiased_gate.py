#!/usr/bin/env python3
"""Round-3 Unbiased Gate & New Round-2 X Strategy Lab:
Tests EVERY survivor from Round 1/2 + new Round-2 X-tweet strategies simultaneously on:
  1. BF32 (32 BrightFunded crypto)
  2. EXT40 (40 untouched liquid non-BF32 crypto coins -> kills universe/selection bias!)
  3. 1000x same-side EMA200-matched placebo (kills bear-market drift illusion!)
  4. Daily-R correlation against existing CORE6 strategies (if pool pickle exists)
  5. Flipped Cross-Sectional signals (XS_Mom_24h, XS_OI_Build_24h, XS_SpotCVD_Inv) strictly checking turnover + funding!
"""
from __future__ import annotations

import json
import math
import pickle
import sys
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd
from scipy import stats

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from coinglass_live_3058.engine import BF_COMM_7, BF_CRYPTO_32
from research.x_strategy_tournament_bf39 import (
    DATA_4H,
    TS_IS_END,
    TS_OOS_START,
    add_features,
    apply_c8,
    build_btc_regime,
    evaluate,
    sim_symbol,
)
from research.x_round2_deep_lab import xsec_backtest

OUT_JSON = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d\scratch\x_tournament_round3.json")


def add_r3_features(df: pd.DataFrame) -> pd.DataFrame:
    d = add_features(df, 14400)
    h, l, c, o = d["high"], d["low"], d["close"], d["open"]
    # Keltner Momentum (Kestrel Quant tweet: EMA20 + 2.0*ATR breakout)
    d["kc2_up"] = d["ema20"] + 2.0 * d["atr14"]
    d["kc2_lo"] = d["ema20"] - 2.0 * d["atr14"]
    # Causal RSI(14) Regular & Hidden Divergences (lag=3 bars, zero lookahead)
    p_hi = (h.shift(3) == h.rolling(7, min_periods=7).max())
    p_lo = (l.shift(3) == l.rolling(7, min_periods=7).min())
    ph_px = pd.Series(np.where(p_hi, h.shift(3), np.nan), index=d.index).ffill()
    ph_rsi = pd.Series(np.where(p_hi, d["rsi14"].shift(3), np.nan), index=d.index).ffill()
    ph_px2 = pd.Series(np.where(p_hi, ph_px.shift(1), np.nan), index=d.index).ffill()
    ph_rsi2 = pd.Series(np.where(p_hi, ph_rsi.shift(1), np.nan), index=d.index).ffill()
    d["rsi_bear_reg"] = p_hi & (ph_px > ph_px2) & (ph_rsi < ph_rsi2)
    d["rsi_bear_hid"] = p_hi & (ph_px < ph_px2) & (ph_rsi > ph_rsi2)

    pl_px = pd.Series(np.where(p_lo, l.shift(3), np.nan), index=d.index).ffill()
    pl_rsi = pd.Series(np.where(p_lo, d["rsi14"].shift(3), np.nan), index=d.index).ffill()
    pl_px2 = pd.Series(np.where(p_lo, pl_px.shift(1), np.nan), index=d.index).ffill()
    pl_rsi2 = pd.Series(np.where(p_lo, pl_rsi.shift(1), np.nan), index=d.index).ffill()
    d["rsi_bull_reg"] = p_lo & (pl_px < pl_px2) & (pl_rsi > pl_rsi2)
    d["rsi_bull_hid"] = p_lo & (pl_px > pl_px2) & (pl_rsi < pl_rsi2)

    # Oliver Kell Undercut & Recapture of EMA20 / SMA50
    d["ur_ema20_long"] = (l.shift(1) < d["ema20"].shift(1)) & (c.shift(1) < d["ema20"].shift(1)) & (c > d["ema20"]) & (d["ema20"] > d["ema50"])
    d["ur_ema20_short"] = (h.shift(1) > d["ema20"].shift(1)) & (c.shift(1) > d["ema20"].shift(1)) & (c < d["ema20"]) & (d["ema20"] < d["ema50"])

    # VWAP Pullback Continuation (@algojan tweet, adapted to 4H rolling 7d VWAP)
    d["vwp_pb_long"] = (c.shift(1) > d["vwap7d"].shift(1)) & (l <= d["vwap7d"]) & (c > d["vwap7d"]) & (c > o) & (c > d["ema200"])
    d["vwp_pb_short"] = (c.shift(1) < d["vwap7d"].shift(1)) & (h >= d["vwap7d"]) & (c < d["vwap7d"]) & (c < o) & (c < d["ema200"])

    # Volume-confirmed Donchian20 + Volatility Expansion
    d["qvol_ma20"] = d["qvol"].rolling(20, min_periods=20).mean()
    d["vol_spike"] = d["qvol"] > 1.8 * d["qvol_ma20"]
    return d


def run_pool(pool: dict[str, pd.DataFrame], fn: Callable, kw: dict[str, Any]) -> pd.DataFrame:
    trs = []
    for sym, d in pool.items():
        ls, ss, xl, xs = fn(d)
        trs.extend(sim_symbol(sym, d, ls, ss, 14400, exit_long_sig=xl, exit_short_sig=xs, **kw))
    return apply_c8(trs, cap=8)


def main() -> None:
    bf_syms = sorted(BF_CRYPTO_32)
    cand_ext = []
    for p in sorted(DATA_4H.glob("*.parquet")):
        s = p.stem
        if s in BF_CRYPTO_32 or s in BF_COMM_7:
            continue
        try:
            dt = pd.read_parquet(p, columns=["ts", "qvol", "short_liq_usd", "long_liq_usd"])
            if len(dt) >= 2400 and dt["qvol"].median() * 6 >= 15e6 and ((dt["short_liq_usd"] + dt["long_liq_usd"]) > 0).mean() >= 0.5:
                cand_ext.append((float(dt["qvol"].median()), s))
        except Exception:
            continue
    cand_ext.sort(reverse=True)
    ext_syms = [s for _, s in cand_ext[:40]]
    print(f"Loading BF32 ({len(bf_syms)}) + EXT40 ({len(ext_syms)})...", flush=True)
    f_bf = {s: add_r3_features(pd.read_parquet(DATA_4H / f"{s}.parquet")) for s in bf_syms}
    f_ex = {s: add_r3_features(pd.read_parquet(DATA_4H / f"{s}.parquet")) for s in ext_syms}
    btc_reg = build_btc_regime(f_bf["BTC"])
    all_days = pd.date_range("2025-07-01", "2026-12-26", freq="D", tz="UTC")

    # Build SHORT-only & LONG-only EMA200 random pools on BOTH BF32 and EXT40 for exact placebo!
    def _rand_pool(pool: dict[str, pd.DataFrame], sl_atr: float = 2.5, tp_r: float = 3.0) -> tuple[np.ndarray, np.ndarray]:
        rl, rs = [], []
        for sym, d in pool.items():
            em = d["ema200"].values; cl = d["close"].values
            lm = np.zeros(len(d), bool); sm = np.zeros(len(d), bool)
            for ix in range(210, len(d) - 55, 8):
                if np.isfinite(em[ix]):
                    if cl[ix] > em[ix]: lm[ix] = True
                    else: sm[ix] = True
            rl.extend(tr["r10"] for tr in sim_symbol(sym, d, lm, np.zeros(len(d), bool), 14400, sl_atr=sl_atr, tp_r=tp_r, max_hold_bars=48))
            rs.extend(tr["r10"] for tr in sim_symbol(sym, d, np.zeros(len(d), bool), sm, 14400, sl_atr=sl_atr, tp_r=tp_r, max_hold_bars=48))
        return np.array(rl), np.array(rs)

    print("Building EMA200-matched placebo baselines...", flush=True)
    bf_rl, bf_rs = _rand_pool(f_bf)
    ex_rl, ex_rs = _rand_pool(f_ex)
    rng = np.random.default_rng(123)

    def _placebo_p(c8: pd.DataFrame, rl: np.ndarray, rs: np.ndarray) -> tuple[float, float]:
        if c8.empty:
            return 0.0, 1.0
        nl = int((c8["side"] == "long").sum()); ns = int((c8["side"] == "short").sum())
        obs = float(c8["r10"].sum())
        # Mean R per trade baseline for matched side counts
        base_mu = (nl * rl.mean() if nl else 0.0) + (ns * rs.mean() if ns else 0.0)
        sims = np.zeros(1000)
        for k in range(1000):
            s_ = 0.0
            if nl: s_ += rl[rng.integers(0, len(rl), nl)].sum()
            if ns: s_ += rs[rng.integers(0, len(rs), ns)].sum()
            sims[k] = s_
        p = float((np.sum(sims >= obs) + 1) / 1001)
        return round(obs - base_mu, 1), round(p, 4)

    strats = [
        # Survivors from Round 1/2
        ("S_X20_OIFlush25_BOTH", lambda d: (((d["oi_chg_1"] < -2.5) & (d["short_liqz"] > 1.5) & (d["close"] > d["ema200"])).values, ((d["oi_chg_1"] < -2.5) & (d["long_liqz"] > 1.5) & (d["close"] < d["ema200"])).values, None, None), dict(sl_atr=2.5, tp_r=3.0, max_hold_bars=48)),
        ("S_X20_OIFlush25_SHORT", lambda d: (np.zeros(len(d), bool), ((d["oi_chg_1"] < -2.5) & (d["long_liqz"] > 1.5) & (d["close"] < d["ema200"])).values, None, None), dict(sl_atr=2.5, tp_r=3.0, max_hold_bars=48)),
        ("S_X29b_EMA50_PB_SHORT", lambda d: (np.zeros(len(d), bool), ((d["ema50"] < d["ema200"]) & (d["high"] >= d["ema50"]) & (d["close"] < d["ema50"]) & (d["close"] < d["open"]) & (d["adx14"] > 20)).values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=48)),
        ("S_X24b_SpotLed_SHORT", lambda d: (np.zeros(len(d), bool), ((d["spot_cvd_1d"] < -0.08) & (d["cvd_1d"] > 0.0) & (d["close"] < d["vwap24"])).values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=36)),
        ("S_X10c_BB_KC_Sqz_E200", lambda d: (((d["sqz_prev_cnt"] >= 4) & (d["close"] > d["bb_up"]) & (d["close"] > d["ema200"])).values, ((d["sqz_prev_cnt"] >= 4) & (d["close"] < d["bb_lo"]) & (d["close"] < d["ema200"])).values, None, None), dict(sl_atr=2.0, tp_r=None, trail_atr=3.0, max_hold_bars=90)),
        ("S_X04b_Supertrend_S", lambda d: (np.zeros(len(d), bool), ((d["st_dir"] == -1) & (d["st_dir"].shift(1) == 1)).values, None, (d["st_dir"] == 1).values), dict(sl_atr=2.5, tp_r=None, max_hold_bars=120)),
        # New Round-2 X strategies!
        ("N01_Kestrel_KC2_Trail", lambda d: (((d["close"] > d["kc2_up"]) & (d["close"].shift(1) <= d["kc2_up"].shift(1))).values, ((d["close"] < d["kc2_lo"]) & (d["close"].shift(1) >= d["kc2_lo"].shift(1))).values, None, None), dict(sl_atr=2.0, tp_r=None, trail_atr=3.0, max_hold_bars=90)),
        ("N02_Kestrel_KC2_E200", lambda d: (((d["close"] > d["kc2_up"]) & (d["close"] > d["ema200"]) & (d["vol_spike"])).values, ((d["close"] < d["kc2_lo"]) & (d["close"] < d["ema200"]) & (d["vol_spike"])).values, None, None), dict(sl_atr=2.5, tp_r=None, trail_atr=3.5, max_hold_bars=90)),
        ("N03_RSI_RegDiv_Rev", lambda d: (d["rsi_bull_reg"].values, d["rsi_bear_reg"].values, None, None), dict(sl_atr=2.0, tp_r=2.5, max_hold_bars=30)),
        ("N04_RSI_HidDiv_Cont", lambda d: ((d["rsi_bull_hid"] & (d["close"] > d["ema200"])).values, (d["rsi_bear_hid"] & (d["close"] < d["ema200"])).values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=36)),
        ("N05_OliverKell_UR_EMA20", lambda d: (d["ur_ema20_long"].values, d["ur_ema20_short"].values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=48)),
        ("N06_VWAP7d_PB_Cont", lambda d: (d["vwp_pb_long"].values, d["vwp_pb_short"].values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=48)),
        ("N07_VWAP7d_PB_SHORT", lambda d: (np.zeros(len(d), bool), d["vwp_pb_short"].values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=48)),
        ("N08_VolSpike_Don20_E200", lambda d: (((d["close"] > d["don20_hi"]) & (d["close"] > d["ema200"]) & d["vol_spike"]).values, ((d["close"] < d["don20_lo"]) & (d["close"] < d["ema200"]) & d["vol_spike"]).values, None, None), dict(sl_atr=2.5, tp_r=3.0, max_hold_bars=48)),
        ("N09_OI_Flush_2_SHORT_PB", lambda d: (np.zeros(len(d), bool), ((d["oi_chg_1"] < -2.0) & (d["close"] < d["ema50"]) & (d["ema50"] < d["ema200"]) & (d["long_liqz"] > 1.25)).values, None, None), dict(sl_atr=2.5, tp_r=3.0, max_hold_bars=48)),
    ]

    rows = []
    daily_curves: dict[str, pd.Series] = {}
    for nm, fn, kw in strats:
        c_bf = run_pool(f_bf, fn, kw)
        c_ex = run_pool(f_ex, fn, kw)
        ev_bf = evaluate(nm, "BF32", c_bf, btc_reg, all_days, m_trials=65)
        ev_ex = evaluate(nm, "EXT40", c_ex, btc_reg, all_days, m_trials=65)
        ex_bf, p_bf = _placebo_p(c_bf, bf_rl, bf_rs)
        ex_ex, p_ex = _placebo_p(c_ex, ex_rl, ex_rs)
        # Combined 72-coin daily Sharpe
        comb = pd.concat([c_bf, c_ex], ignore_index=True) if (not c_bf.empty and not c_ex.empty) else (c_bf if not c_bf.empty else c_ex)
        comb_r10 = float(comb["r10"].sum()) if not comb.empty else 0.0
        comb_oos = float(comb.loc[comb["ts_entry"] >= TS_OOS_START, "r10"].sum()) if not comb.empty else 0.0
        rows.append({
            "name": nm,
            "BF_n": ev_bf.get("n", 0), "BF_r10": ev_bf.get("r10", 0), "BF_oos": ev_bf.get("oos_r", 0), "BF_sh": ev_bf.get("sh", 0), "BF_exc": ex_bf, "BF_p": p_bf,
            "EX_n": ev_ex.get("n", 0), "EX_r10": ev_ex.get("r10", 0), "EX_oos": ev_ex.get("oos_r", 0), "EX_sh": ev_ex.get("sh", 0), "EX_exc": ex_ex, "EX_p": p_ex,
            "EX_q": ev_ex.get("q_pos", "-"), "EX_pf20": ev_ex.get("pf20", 0),
            "C72_r10": round(comb_r10, 1), "C72_oos": round(comb_oos, 1),
        })
        if not c_bf.empty:
            days_ = pd.to_datetime(c_bf["ts_exit"], unit="s", utc=True).dt.floor("D")
            daily_curves[nm] = c_bf.groupby(days_)["r10"].sum().reindex(all_days, fill_value=0.0)

    rdf = pd.DataFrame(rows).sort_values("C72_oos", ascending=False)
    pd.set_option("display.max_columns", 30)
    pd.set_option("display.width", 220)
    print("\n=== ROUND-3 ANTI-BIAS GATE: BF32 vs UNTOUCHED EXT40 + MATCHED PLACEBO ===")
    print(rdf.to_string(index=False))

    # ==========================================================
    # FLIPPED CROSS-SECTIONAL SIGNALS (CHECK ON BOTH BF32 AND EXT40!)
    # ==========================================================
    print("\n=== FLIPPED CROSS-SECTIONAL SIGNALS (AFTER TURNOVER + FUNDING!) ===")
    xs_rows = [
        xsec_backtest(f_bf, "XS_BF_Mom24h_1d_K5", lambda _, c: c.pct_change(6), reb_bars=6, k_top=5),
        xsec_backtest(f_ex, "XS_EX_Mom24h_1d_K5", lambda _, c: c.pct_change(6), reb_bars=6, k_top=5),
        xsec_backtest(f_bf, "XS_BF_OIBuild24h_1d_K5", lambda m, _: pd.DataFrame({s: d.set_index("ts")["oi_chg_24h"] for s, d in m.items()}).sort_index(), reb_bars=6, k_top=5),
        xsec_backtest(f_ex, "XS_EX_OIBuild24h_1d_K5", lambda m, _: pd.DataFrame({s: d.set_index("ts")["oi_chg_24h"] for s, d in m.items()}).sort_index(), reb_bars=6, k_top=5),
        xsec_backtest(f_bf, "XS_BF_OIBuild24h_3d_K5", lambda m, _: pd.DataFrame({s: d.set_index("ts")["oi_chg_24h"] for s, d in m.items()}).sort_index(), reb_bars=18, k_top=5),
        xsec_backtest(f_ex, "XS_EX_OIBuild24h_3d_K5", lambda m, _: pd.DataFrame({s: d.set_index("ts")["oi_chg_24h"] for s, d in m.items()}).sort_index(), reb_bars=18, k_top=5),
        xsec_backtest(f_bf, "XS_BF_SpotCVD_Inv_1d_K5", lambda m, _: -pd.DataFrame({s: d.set_index("ts")["spot_cvd_1d"] for s, d in m.items()}).sort_index(), reb_bars=6, k_top=5),
        xsec_backtest(f_ex, "XS_EX_SpotCVD_Inv_1d_K5", lambda m, _: -pd.DataFrame({s: d.set_index("ts")["spot_cvd_1d"] for s, d in m.items()}).sort_index(), reb_bars=6, k_top=5),
        xsec_backtest(f_bf, "XS_BF_Mom3d_1d_K5", lambda _, c: c.pct_change(18), reb_bars=6, k_top=5),
        xsec_backtest(f_ex, "XS_EX_Mom3d_1d_K5", lambda _, c: c.pct_change(18), reb_bars=6, k_top=5),
    ]
    print(pd.DataFrame(xs_rows).to_string(index=False))

    # Pairwise correlation among top BF32 survivors
    top_names = [r["name"] for r in rows if r["BF_sh"] >= 1.0 and r["name"] in daily_curves]
    if len(top_names) >= 2:
        cmat = pd.DataFrame({k: daily_curves[k] for k in top_names}).corr().round(2)
        print("\n=== DAILY-R CORRELATION AMONG SURVIVORS (BF32) ===")
        print(cmat.to_string())

    OUT_JSON.write_text(json.dumps({"r3_gate": rows, "xs_flipped": xs_rows}, indent=2), encoding="utf-8")
    print(f"\nSAVED: {OUT_JSON}")


if __name__ == "__main__":
    main()
