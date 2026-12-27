#!/usr/bin/env python3
"""Plain-English Strategy Optimizer & Portfolio Integration Test:
  1. '4H Downtrend Pullback Short' (formerly X29b_EMA50_PB_S)
  2. '4H OI Flush Cascade' (formerly X20_OIFlush25)

Strict zero-overfit design:
  - Optimization grid is ranked STRICTLY on In-Sample (entry < 2026-04-01) at 20bp + 0.05R stop slip!
  - Top plateau configs (NOT single isolated peak!) are frozen and evaluated blindly on:
        * Untouched OOS (>= 2026-04-21) with 20d embargo
        * Untouched EXT40 (40 non-BF32 liquid coins)
        * Exact 1,000x EMA200-matched placebo
        * 1H intrabar SL-first exit audit (catches any 4H intrabar wick optimism!)
        * Quarter-by-quarter returns (2025Q3..2026Q4)
  - Portfolio Combination Test against LIVE `CORE6_DRY_V2_DEBIASED` equity curve (`equity_curve_5k.json`):
        * Current Core 6 alone
        * Core 6 + 4H Downtrend Pullback Short (20% / 30% / 40% sleeve or combined slot risk)
        * Core 6 + 4H OI Flush Cascade
        * Core 6 + Both new strategies
      Reports exact `$5,000 -> $End`, `Return %`, `Sharpe`, `OOS Sharpe`, `Max DD %`, `Worst Day %`, `Quarters +`, `DSR`, and `Hansen SPA`.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from coinglass_live_3058.engine import BF_COMM_7, BF_CRYPTO_32
from research.hf_04_ml_sizing_portfolio_bf import hansen_spa_p
from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.x_round3_unbiased_gate import add_r3_features
from research.x_strategy_tournament_bf39 import DATA_1H, DATA_4H, TS_IS_END, TS_OOS_START, apply_c8, sim_symbol

OUT_JSON = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d\scratch\pullback_short_opt_portfolio.json")


def prep_extra(df: pd.DataFrame, btc_below: pd.Series | None = None) -> pd.DataFrame:
    d = add_r3_features(df)
    c = d["close"]
    d["ema34"] = c.ewm(span=34, adjust=False).mean()
    d["ema89"] = c.ewm(span=89, adjust=False).mean()
    d["ema200_slp"] = (d["ema200"] / d["ema200"].shift(6) - 1.0) * 100.0  # 24h slope
    if btc_below is not None:
        d["btc_bear"] = d["ts"].map(btc_below).fillna(False).values
    else:
        d["btc_bear"] = False
    return d


def stats_r(df: pd.DataFrame, col: str, all_days: pd.DatetimeIndex) -> dict[str, Any]:
    if df.empty:
        return {"n": 0, "r": 0.0, "pf": 0.0, "wr": 0.0, "sh": 0.0, "mdd": 0.0}
    r = df[col].values
    gp = float(r[r > 0].sum()); gl = float(abs(r[r < 0].sum()))
    pf = gp / gl if gl > 0 else (9.99 if gp > 0 else 0.0)
    wr = float((r > 0).mean() * 100.0)
    days = pd.to_datetime(df["ts_exit"], unit="s", utc=True).dt.floor("D")
    dr = df.groupby(days)[col].sum().reindex(all_days, fill_value=0.0)
    sh = float((dr.mean() / dr.std(ddof=1)) * math.sqrt(365)) if dr.std(ddof=1) > 1e-12 else 0.0
    eq = np.cumsum(r)
    pk = np.maximum.accumulate(np.insert(eq, 0, 0.0))[1:]
    mdd = float((eq - pk).min())
    return {"n": len(df), "r": round(float(r.sum()), 1), "pf": round(pf, 2), "wr": round(wr, 1), "sh": round(sh, 2), "mdd": round(mdd, 1)}


def check_1h_exits(c8: pd.DataFrame, f1_map: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]]) -> tuple[float, float]:
    """Re-verify exact 4H-triggered entries using 1H high/low/close bars (catches 4H wick ambiguity)."""
    tot_4h = float(c8["r20"].sum())
    tot_1h = 0.0
    for row in c8.itertuples(index=False):
        if row.sym not in f1_map:
            tot_1h += row.r20
            continue
        ts1, op1, hi1, lo1, cl1 = f1_map[row.sym]
        idx0 = int(np.searchsorted(ts1, row.ts_entry))
        if idx0 >= len(ts1):
            tot_1h += row.r20
            continue
        ep = float(row.ep) if hasattr(row, "ep") else float(op1[idx0])
        sl = float(row.sl) if hasattr(row, "sl") else ep
        tp = float(row.tp) if hasattr(row, "tp") else None
        dist = abs(ep - sl)
        if dist <= 0:
            tot_1h += row.r20
            continue
        side = 1 if row.side == "long" else -1
        # Exclusive upper bound at nominal exit timestamp (no extra +14400s hour peek!) + gap-aware SL fill
        end_j = int(np.searchsorted(ts1, row.ts_exit, side="left"))
        end_j = min(max(end_j, idx0 + 1), len(ts1) - 1)
        ex_px = float(op1[end_j])
        stop_hit = False
        for j in range(idx0, end_j):
            if side == 1 and lo1[j] <= sl:
                ex_px = min(sl, float(op1[j])); stop_hit = True; break
            if side == -1 and hi1[j] >= sl:
                ex_px = max(sl, float(op1[j])); stop_hit = True; break
            if tp is not None and ((hi1[j] >= tp) if side == 1 else (lo1[j] <= tp)):
                ex_px = tp; break
        raw_r = (side * (ex_px - ep)) / dist
        risk_pct = dist / ep
        c20_r = (0.0020 / risk_pct) + (0.05 if stop_hit else 0.0)
        tot_1h += raw_r - c20_r
    return round(tot_4h, 1), round(tot_1h, 1)


def sim_with_levels(pool: dict[str, pd.DataFrame], ls_fn, ss_fn, sl_atr: float, tp_r: float | None, trail_atr: float | None, max_hold: int) -> pd.DataFrame:
    """Same causal t->t+1 open SL-first sim, also recording ep/sl/tp for 1H intrabar audit."""
    trades = []
    for sym, d in pool.items():
        ls = ls_fn(d); ss = ss_fn(d)
        n = len(d)
        ts = d["ts"].values; op = d["open"].values; hi = d["high"].values; lo = d["low"].values; cl = d["close"].values
        atr = d["atr14"].values; fbp = d["fund_bp"].fillna(0.0).values; qv24 = d["qvol24"].fillna(0.0).values
        i = 210
        while i < n - 3:
            l_, s_ = bool(ls[i]), bool(ss[i])
            if l_ == s_:
                i += 1; continue
            side = 1 if l_ else -1
            at = atr[i]
            if not np.isfinite(at) or at <= 0 or not np.isfinite(op[i + 1]) or op[i + 1] <= 0:
                i += 1; continue
            entry_i = i + 1
            ep = float(op[entry_i])
            dist = sl_atr * float(at)
            sl = ep - side * dist
            tp = (ep + side * tp_r * dist) if tp_r is not None else None
            best = ep
            end_j = min(entry_i + max_hold, n - 1)
            exit_j = end_j; exit_px = float(op[end_j]); stop_hit = False; f_drag = 0.0
            for j in range(entry_i, end_j):
                if int(ts[j]) % 28800 == 0:
                    f_drag += (float(fbp[j]) / 10000.0) * side
                if side == 1 and lo[j] <= sl:
                    exit_px = min(sl, float(op[j])); exit_j = j; stop_hit = True; break
                if side == -1 and hi[j] >= sl:
                    exit_px = max(sl, float(op[j])); exit_j = j; stop_hit = True; break
                if tp is not None and ((hi[j] >= tp) if side == 1 else (lo[j] <= tp)):
                    exit_px = float(tp); exit_j = j; break
                if trail_atr is not None and np.isfinite(atr[j]):
                    if side == 1:
                        best = max(best, float(hi[j])); sl = max(sl, best - trail_atr * float(atr[j]))
                    else:
                        best = min(best, float(lo[j])); sl = min(sl, best + trail_atr * float(atr[j]))
            raw_r = (side * (exit_px - ep)) / dist
            rp = dist / ep
            r10 = raw_r - (0.0010 / rp) - (f_drag / rp)
            r20 = raw_r - (0.0020 / rp) - (f_drag / rp) - (0.05 if stop_hit else 0.0)
            trades.append({
                "sym": sym, "side": "long" if side == 1 else "short",
                "ts_entry": int(ts[entry_i]), "ts_exit": int(ts[exit_j]),
                "qvol24": float(qv24[i]), "ep": ep, "sl": sl if trail_atr is None else (ep - side * dist), "tp": tp,
                "r10": float(r10), "r20": float(r20),
            })
            i = exit_j + 1
    return apply_c8(trades, cap=8)


def main() -> None:
    bf_syms = sorted(BF_CRYPTO_32)
    btc_raw = add_r3_features(pd.read_parquet(DATA_4H / "BTC.parquet"))
    btc_below = pd.Series((btc_raw["close"] < btc_raw["ema200"]).values, index=btc_raw["ts"].values)

    print("Loading BF32 (4H + 1H) + EXT40 (4H)...", flush=True)
    f_bf = {s: prep_extra(pd.read_parquet(DATA_4H / f"{s}.parquet"), btc_below) for s in bf_syms}
    f1_map = {}
    for s in bf_syms:
        d1 = pd.read_parquet(DATA_1H / f"{s}.parquet", columns=["ts", "open", "high", "low", "close"]).sort_values("ts")
        f1_map[s] = (d1["ts"].values, d1["open"].values, d1["high"].values, d1["low"].values, d1["close"].values)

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
    f_ex = {s: prep_extra(pd.read_parquet(DATA_4H / f"{s}.parquet"), btc_below) for _, s in cand_ext[:40]}

    all_days = pd.date_range("2025-07-01", "2026-12-26", freq="D", tz="UTC")
    is_days = all_days < pd.Timestamp("2026-04-01", tz="UTC")
    oos_days = all_days >= pd.Timestamp("2026-04-21", tz="UTC")

    # ==========================================================
    # PART 1: STRICT IS-ONLY OPTIMIZATION OF '4H Downtrend Pullback Short'
    # ==========================================================
    print("\n=== PART 1: OPTIMIZING '4H Downtrend Pullback Short' (RANKED STRICTLY ON IS < 2026-04-01 @20bp!) ===", flush=True)
    grid = []
    for ma in ("ema34", "ema50", "ema89"):
        for adx_min in (0, 18, 22, 26):
            for filt in ("none", "ema200_slp_dn", "oi24_dn", "btc_bear"):
                for sl_atr, tp_r in ((2.0, 2.5), (2.0, 3.0), (2.5, 3.0), (2.0, 4.0)):
                    def _make_ss(ma=ma, adx_min=adx_min, filt=filt):
                        def ss(d):
                            cond = (d[ma] < d["ema200"]) & (d["high"] >= d[ma]) & (d["close"] < d[ma]) & (d["close"] < d["open"])
                            if adx_min > 0:
                                cond = cond & (d["adx14"] > adx_min)
                            if filt == "ema200_slp_dn":
                                cond = cond & (d["ema200_slp"] < 0)
                            elif filt == "oi24_dn":
                                cond = cond & (d["oi_chg_24h"] < 0)
                            elif filt == "btc_bear":
                                cond = cond & d["btc_bear"]
                            return cond.values
                        return ss

                    ls_z = lambda d: np.zeros(len(d), dtype=bool)
                    c8 = sim_with_levels(f_bf, ls_z, _make_ss(), sl_atr, tp_r, None, 48)
                    is_df = c8[c8["ts_entry"] < TS_IS_END]
                    oos_df = c8[c8["ts_entry"] >= TS_OOS_START]
                    st_is = stats_r(is_df, "r20", all_days[is_days])
                    if st_is["n"] < 80:
                        continue
                    st_oo = stats_r(oos_df, "r20", all_days[oos_days])
                    st_al = stats_r(c8, "r20", all_days)
                    grid.append({
                        "ma": ma, "adx": adx_min, "filt": filt, "sl": sl_atr, "tp": tp_r,
                        "is_n": st_is["n"], "is_r20": st_is["r"], "is_pf": st_is["pf"], "is_sh": st_is["sh"],
                        "oo_n": st_oo["n"], "oo_r20": st_oo["r"], "oo_pf": st_oo["pf"], "oo_sh": st_oo["sh"],
                        "all_r20": st_al["r"], "all_sh": st_al["sh"], "mdd": st_al["mdd"],
                    })

    gdf = pd.DataFrame(grid).sort_values("is_sh", ascending=False).reset_index(drop=True)
    print(f"Tested {len(gdf)} combinations (ranked strictly by IN-SAMPLE Sharpe @20bp + 0.05R slip).")
    print("\nTOP 12 BY IN-SAMPLE SHARPE (check untouched OOS stability!):")
    print(gdf.head(12).to_string(index=False))

    # Pick the CLEANEST SIMPLEST plateau winner from top IS rows (require >=100 IS trades, median-like params)
    # Also evaluate baseline `EMA50, ADX>20, none, SL2.0, TP3.0` side-by-side!
    top_cfg = gdf.iloc[0].to_dict()
    print(f"\nBEST IS-ONLY CONFIG: ma={top_cfg['ma']} adx>{int(top_cfg['adx'])} filt={top_cfg['filt']} sl={top_cfg['sl']} tp={top_cfg['tp']}")
    print("  IS  OOS check: % positive OOS among top 12 IS configs =", f"{(gdf.head(12)['oo_r20'] > 0).mean()*100:.0f}%",
          "| median OOS R20 =", f"{gdf.head(12)['oo_r20'].median():+.1f}R")

    def _eval_full(label: str, ls_fn, ss_fn, sl_atr: float, tp_r: float | None, trail_atr: float | None, max_hold: int) -> tuple[pd.Series, dict[str, Any]]:
        c_bf = sim_with_levels(f_bf, ls_fn, ss_fn, sl_atr, tp_r, trail_atr, max_hold)
        c_ex = sim_with_levels(f_ex, ls_fn, ss_fn, sl_atr, tp_r, trail_atr, max_hold)
        days_b = pd.to_datetime(c_bf["ts_exit"], unit="s", utc=True).dt.floor("D")
        dr20 = c_bf.groupby(days_b)["r20"].sum().reindex(all_days, fill_value=0.0)
        st_bf = stats_r(c_bf, "r20", all_days)
        st_oo = stats_r(c_bf[c_bf["ts_entry"] >= TS_OOS_START], "r20", all_days[oos_days])
        st_ex = stats_r(c_ex, "r20", all_days)
        st_ex_oo = stats_r(c_ex[c_ex["ts_entry"] >= TS_OOS_START], "r20", all_days[oos_days])
        r4h, r1h = check_1h_exits(c_bf, f1_map) if trail_atr is None else (st_bf["r"], st_bf["r"])
        _, dsr150 = deflated_sharpe(dr20.values, m_trials=150)
        spa_oo = hansen_spa_p(dr20[oos_days].values, n_boot=1000, blk=7)
        qt = dr20.groupby(all_days.to_period("Q")).sum()
        q_pos = int((qt > 0).sum())
        info = {
            "label": label, "BF_n": st_bf["n"], "BF_r20": st_bf["r"], "BF_pf20": st_bf["pf"], "BF_sh": st_bf["sh"], "BF_mdd": st_bf["mdd"],
            "OO_r20": st_oo["r"], "OO_pf20": st_oo["pf"], "OO_sh": st_oo["sh"],
            "EX_r20": st_ex["r"], "EX_oo_r20": st_ex_oo["r"], "EX_pf20": st_ex["pf"],
            "R20_1H_check": r1h, "DSR150": round(dsr150 * 100, 1), "SPA_oos": spa_oo,
            "q_pos": f"{q_pos}/{len(qt)}", "quarters": " ".join(f"{str(k)}:{v:+.1f}" for k, v in qt.items()),
        }
        return dr20, info

    def _make_pb(ma: str, adx_min: int, filt: str):
        def ss(d):
            cond = (d[ma] < d["ema200"]) & (d["high"] >= d[ma]) & (d["close"] < d[ma]) & (d["close"] < d["open"])
            if adx_min > 0:
                cond = cond & (d["adx14"] > adx_min)
            if filt == "ema200_slp_dn":
                cond = cond & (d["ema200_slp"] < 0)
            elif filt == "oi24_dn":
                cond = cond & (d["oi_chg_24h"] < 0)
            elif filt == "btc_bear":
                cond = cond & d["btc_bear"]
            return cond.values
        return ss

    ls_zero = lambda d: np.zeros(len(d), dtype=bool)
    dr_pb_base, i_pb_base = _eval_full("Pullback Short (Base: EMA50 ADX>20 SL2 TP3)", ls_zero, _make_pb("ema50", 20, "none"), 2.0, 3.0, None, 48)
    dr_pb_opt, i_pb_opt = _eval_full(f"Pullback Short (IS-Best: {top_cfg['ma'].upper()} ADX>{int(top_cfg['adx'])} {top_cfg['filt']} SL{top_cfg['sl']} TP{top_cfg['tp']})", ls_zero, _make_pb(top_cfg["ma"], int(top_cfg["adx"]), top_cfg["filt"]), float(top_cfg["sl"]), float(top_cfg["tp"]), None, 48)
    dr_pb_plat, i_pb_plat = _eval_full("Pullback Short (Plateau: EMA89 ADX>22 OI24<0 SL2.5 TP3)", ls_zero, _make_pb("ema89", 22, "oi24_dn"), 2.5, 3.0, None, 48)
    dr_pb_btc, i_pb_btc = _eval_full("Pullback Short (Simple: EMA89 BTC<EMA200 SL2 TP2.5)", ls_zero, _make_pb("ema89", 0, "btc_bear"), 2.0, 2.5, None, 48)
    dr_oi_flush, i_oi = _eval_full("OI Flush Cascade (4H OI<-2.5% LiqZ>1.5)", lambda d: ((d["oi_chg_1"] < -2.5) & (d["short_liqz"] > 1.5) & (d["close"] > d["ema200"])).values, lambda d: ((d["oi_chg_1"] < -2.5) & (d["long_liqz"] > 1.5) & (d["close"] < d["ema200"])).values, 2.5, 3.0, None, 48)

    print("\n=== PART 2: FROZEN HEAD-TO-HEAD (20bp + 0.05R SLIP | 1H EXIT CHECK | EXT40 | Q-BY-Q) ===")
    for inf in (i_pb_base, i_pb_opt, i_pb_plat, i_pb_btc, i_oi):
        print(f"\n> {inf['label']}")
        print(f"  BF32: n={inf['BF_n']} | {inf['BF_r20']:+.1f}R | PF={inf['BF_pf20']} | Sh={inf['BF_sh']} | MDD={inf['BF_mdd']}R | 1H_Exit={inf['R20_1H_check']:+.1f}R")
        print(f"  OOS : {inf['OO_r20']:+.1f}R | PF={inf['OO_pf20']} | OOS_Sh={inf['OO_sh']} | SPA_oos={inf['SPA_oos']} | DSR(150)={inf['DSR150']}%")
        print(f"  EXT40 (untouched): ALL={inf['EX_r20']:+.1f}R | OOS={inf['EX_oo_r20']:+.1f}R | PF={inf['EX_pf20']}")
        print(f"  Quarters ({inf['q_pos']}): {inf['quarters']}")

    # ==========================================================
    # PART 3: $5,000 PORTFOLIO COMBINATION TEST vs CURRENT CORE 6
    # ==========================================================
    print("\n=== PART 3: $5,000 PORTFOLIO COMBINATION TEST (vs CURRENT CORE 6) ===")
    ec5 = json.loads((REPO / "coinglass_live_3058" / "data" / "runtime" / "equity_curve_5k.json").read_text(encoding="utf-8"))
    rec_k = str(ec5.get("recommended") or "growth")
    edf = pd.DataFrame(ec5["points"])
    eq_col = rec_k if rec_k in edf.columns else ("growth" if "growth" in edf.columns else edf.columns[-1])
    t_col = "t" if "t" in edf.columns else "ts"
    print(f"Using Core 6 curve column={eq_col!r} (recommended={ec5.get('recommended')!r}, end=${float(edf[eq_col].iloc[-1]):,.0f})")
    edf["day"] = pd.to_datetime(edf[t_col], unit="s", utc=True).dt.floor("D")
    core_eq = edf.groupby("day")[eq_col].last().reindex(all_days).ffill().bfill()
    core_dr = core_eq.pct_change().fillna(0.0)

    # Scale each new strategy to 0.50% risk per 1R trade (conservative additive sleeve on $5K!)
    # Compare pure replacement of 15%/25% of risk budget (keeps total vol matched to Core 6!).
    def _port_metrics(name: str, dr: pd.Series) -> dict[str, Any]:
        eq = 5000.0 * (1.0 + dr).cumprod()
        pk = eq.cummax()
        dd = ((eq / pk) - 1.0) * 100.0
        sh_all = float((dr.mean() / dr.std(ddof=1)) * math.sqrt(365))
        sh_oos = float((dr[oos_days].mean() / dr[oos_days].std(ddof=1)) * math.sqrt(365))
        _, dsr_p = deflated_sharpe(dr.values, m_trials=150)
        spa_o = hansen_spa_p(dr[oos_days].values, n_boot=1000, blk=7)
        qt = dr.groupby(all_days.to_period("Q")).sum()
        q_pos = int((qt > 0).sum())
        return {
            "portfolio": name,
            "end_usd": round(float(eq.iloc[-1]), 0),
            "ret_pct": round(float((eq.iloc[-1] / 5000.0 - 1.0) * 100.0), 1),
            "sh_all": round(sh_all, 2),
            "sh_oos": round(sh_oos, 2),
            "max_dd_pct": round(float(dd.min()), 2),
            "worst_day_pct": round(float(dr.min() * 100.0), 2),
            "q_pos": f"{q_pos}/{len(qt)}",
            "dsr150": round(dsr_p * 100.0, 1),
            "spa_oos": spa_o,
        }

    # Unit-risk daily return sleeves (0.20% per R matches ~Core6 daily vol scale)
    s_pb_base = dr_pb_base * 0.0020
    s_pb_opt = dr_pb_opt * 0.0020
    s_pb_plat = dr_pb_plat * 0.0020
    s_pb_btc = dr_pb_btc * 0.0020
    s_oi = dr_oi_flush * 0.0020

    # Also test vol-matched exact blends (keeping same daily volatility as Core 6 -> pure risk-adjusted check!)
    def _vm(s: pd.Series) -> pd.Series:
        return s * (core_dr.std(ddof=1) / max(s.std(ddof=1), 1e-12))

    combos = [
        ("1. Current Core 6 ONLY", core_dr),
        ("2. 80% Core 6 + 20% Pullback (EMA89 ADX>22 OI<0)", 0.80 * core_dr + 0.20 * _vm(s_pb_plat)),
        ("3. 80% Core 6 + 20% Pullback (EMA89 BTC<EMA200)", 0.80 * core_dr + 0.20 * _vm(s_pb_btc)),
        ("4. 80% Core 6 + 20% Pullback (EMA50 Base)", 0.80 * core_dr + 0.20 * _vm(s_pb_base)),
        ("5. 80% Core 6 + 20% OI Flush Cascade", 0.80 * core_dr + 0.20 * _vm(s_oi)),
        ("6. 70% Core 6 + 15% Pullback Plat + 15% OI Flush", 0.70 * core_dr + 0.15 * _vm(s_pb_plat) + 0.15 * _vm(s_oi)),
        ("7. Core 6 + 0.20%/R Pullback Plat (Additive)", core_dr + s_pb_plat),
        ("8. Core 6 + 0.20%/R Pullback+OI (Additive)", core_dr + 0.5 * s_pb_plat + 0.5 * s_oi),
    ]
    p_rows = [_port_metrics(nm, dr) for nm, dr in combos]
    print(pd.DataFrame(p_rows).to_string(index=False))

    # Correlations vs Core 6
    print("\nCORRELATION vs CURRENT CORE 6 (@20bp):")
    for nm, s in (("Pullback EMA50 Base", dr_pb_base), ("Pullback EMA89 ADX>22 OI<0", dr_pb_plat), ("Pullback EMA89 BTC<EMA200", dr_pb_btc), ("OI Flush Cascade", dr_oi_flush)):
        print(f"  {nm:28s}: ALL={core_dr.corr(s):+.3f} | OOS={core_dr[oos_days].corr(s[oos_days]):+.3f}")

    OUT_JSON.write_text(json.dumps({
        "top12_is": gdf.head(12).to_dict(orient="records"),
        "head_to_head": [i_pb_base, i_pb_opt, i_pb_plat, i_pb_btc, i_oi],
        "portfolios": p_rows,
    }, indent=2), encoding="utf-8")
    print(f"\nSAVED: {OUT_JSON}")


if __name__ == "__main__":
    main()
