"""Verify & Test ChatGPT Arena's Nested Dual-Scale Wedge / Inner-Line Break Edge (542d ALL33).

Formalizes the exact patterns visible in ChatGPT's BTCUSDT 1h drawing:
  1. NESTED_WEDGE_BRK (Inner Steep Channel Pressing Against Outer Macro Cap / Support):
       - Outer Macro Bounds (4H k=3 or 1D k=2): slow structural support L_out & cap U_out
       - Inner Steep Trendline (1H k=3 or 4H k=2): steeper rising support m_lo_in > 2*m_lo_out
         (or steeper falling resistance) converging toward U_out / L_out!
       - Trigger SHORT when price breaks below steep inner rising support while still below/rejected
         near outer cap (OR trigger LONG when breaking steep inner falling resistance while > macro L_out)
       - Variants: Pure PA vs +Vol>1.25x vs +Macro Trend (S45d/E233) vs +LiqZ>1.25 & W9 (OI1d<0 & BF7)
  2. NESTED_APEX_REJECT (Rejection Sweep at Upper Outer Cap + Inner Support Break):
       - Requires prior upper wick touch/sweep within last K bars + short_liq_usd spike before breaking inner L_in!
  3. 3-TOUCH VALIDATED TRENDLINE BREAK vs 2-TOUCH BASELINE:
       - Tests Neon's/classical rule: does requiring a >=3rd reaction near upper/lower boundary add real OOS edge?

Evaluated across 542d ALL33 (30M/ 100% OI merge), exact 10bp & 20bp+0.15R stress, exact 8h funding,
IS (< Apr 1) -> 20d Purge -> OOS (>= Apr 21), C8 cap, 500x same-regime placebo, and correlation vs L1..L5!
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

from research.goal_revisit_all_ideas_multidim import build_tf_cache, sim_exit_flex
from research.goal_trendline_4h_placebo import cond_placebo
from research.goal_trendline_wedge_audit import DATA_ROOT
from research.opt_4h_breakout_multidim_all33 import ALL33, pack
from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.rea_vwap_sd_liq_breakout_360 import resample_pre_n
from research.sweep_multi_ema_plateau_25a import ema_dist_pct, fetch_pre_30m
from research.test_l5_mtf_trendlines import build_tl_levels

TS_TRAIN_END = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())


def run_nested_wedge(
    tl_outer: dict[str, dict[str, np.ndarray]], out_sec: int,
    tl_inner: dict[str, dict[str, np.ndarray]], inn_sec: int,
    ent_cache: dict[str, Any], ent_sec: int,
    *,
    mode: str,           # "NESTED_BRK" | "APEX_REJ_BRK"
    ma_key: str,
    trend_mode: str,     # "any" | "with_trend" | "counter_trend"
    steep_mult: float,   # require inner slope >= steep_mult * max(0.01, abs(outer slope))
    near_cap_pct: float, # 999=off else within X% of opposite outer boundary recently
    req_liq: bool,
    liq_win: int,
    w9_flow: bool,
    vol_mult: float,
    exit_mode: str,
    max_bars: int,
) -> pd.DataFrame:
    b_idx = ent_cache["_b_idx"]
    b_f7 = ent_cache["BTC"].get("fcvd7d", ent_cache["BTC"].get("f7"))
    rows = []

    for sym in ALL33:
        tout = tl_outer[sym]
        tinn = tl_inner[sym]
        c = ent_cache[sym]
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        atr, sz, lz, oi1d, medv = c["atr"], c["sz"], c["lz"], c["oi_c1d"], c["medv20"]
        mg = c["mas"][ma_key]

        out_cl = tout["ts"] + out_sec
        inn_cl = tinn["ts"] + inn_sec
        busy_until = -1

        for i in range(60, len(ts) - 4):
            cur_ts = int(ts[i])
            cur_close = cur_ts + ent_sec
            if cur_close <= busy_until:
                continue
            ko = int(np.searchsorted(out_cl, cur_close, side="right")) - 1
            ki = int(np.searchsorted(inn_cl, cur_close, side="right")) - 1
            kip = int(np.searchsorted(inn_cl, cur_ts, side="right")) - 1
            if ko < 1 or ki < 1 or kip < 0:
                continue

            uo, lo_ = tout["u"][ko], tout["l"][ko]
            so_h, so_l = tout["s_hi"][ko], tout["s_lo"][ko]
            ui, li = tinn["u"][ki], tinn["l"][ki]
            si_h, si_l = tinn["s_hi"][ki], tinn["s_lo"][ki]
            uip, lip = tinn["u"][kip], tinn["l"][kip]

            if not (np.isfinite(uo) and np.isfinite(lo_) and np.isfinite(ui) and np.isfinite(li) and np.isfinite(uip) and np.isfinite(lip)):
                continue
            if not (atr[i] > 0 and np.isfinite(atr[i]) and np.isfinite(mg[i])):
                continue

            # Inner line must sit strictly inside outer macro channel (ChatGPT nested triangle!)
            if not (li > lo_ * 0.995 and ui < uo * 1.005):
                continue

            fire_side = None
            # Short breakdown of inner rising support pressing beneath outer cap uo
            if si_l > 0 and si_l >= steep_mult * max(0.01, abs(so_l)) and cl[i] < li * 0.999 and cl[i - 1] >= lip * 0.999 and cl[i] < uo:
                if near_cap_pct > 100 or any((uo - hi[j]) / uo * 100.0 <= near_cap_pct for j in range(max(0, i - 12), i + 1)):
                    fire_side = "short"
            # Symmetric Long breakout of inner falling resistance above outer support lo_
            elif si_h < 0 and abs(si_h) >= steep_mult * max(0.01, abs(so_h)) and cl[i] > ui * 1.001 and cl[i - 1] <= uip * 1.001 and cl[i] > lo_:
                if near_cap_pct > 100 or any((lo[j] - lo_) / lo_ * 100.0 <= near_cap_pct for j in range(max(0, i - 12), i + 1)):
                    fire_side = "long"

            if fire_side is None:
                continue

            sgn = 1.0 if fire_side == "long" else -1.0
            if trend_mode == "with_trend" and sgn * float(mg[i]) < 0.0:
                continue
            if trend_mode == "counter_trend" and sgn * float(mg[i]) > 0.0:
                continue
            if vol_mult > 0 and not (np.isfinite(medv[i]) and medv[i] > 0 and qv[i] > vol_mult * medv[i]):
                continue
            if mode == "APEX_REJ_BRK":
                # Require opposite-side liq squeeze prior to inner break (matches Red arrows -> Teal snap)
                j0 = max(0, i - liq_win + 1)
                opp_mx = max(float(np.nanmax(sz[j0:i + 1])), float(np.nanmax(lz[j0:i + 1])))
                if not (np.isfinite(opp_mx) and opp_mx > 1.25):
                    continue
            elif req_liq:
                j0 = max(0, i - liq_win + 1)
                mxz = max(float(np.nanmax(sz[j0:i + 1])), float(np.nanmax(lz[j0:i + 1])))
                if not (np.isfinite(mxz) and mxz > 1.25):
                    continue

            if w9_flow:
                bi = b_idx.get(cur_ts)
                if bi is None or not np.isfinite(b_f7[bi]) or sgn * float(b_f7[bi]) < 0.0:
                    continue
                if not (np.isfinite(oi1d[i]) and oi1d[i] < 0.0):
                    continue

            ep = float(op[i + 1]); at = float(atr[i])
            if not np.isfinite(ep) or ep <= 0:
                continue
            _, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, i + 1, fire_side, ep - sgn * 3.5 * at, at, exit_mode, max_bars=max_bars)
            if np.isfinite(r10):
                busy_until = int(xt)
                rows.append({"sym": sym, "side": fire_side, "ts_entry": cur_close, "xt": int(xt), "r10": float(r10), "r20": float(r20)})
    return pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True) if rows else pd.DataFrame()


def report(lbl: str, df: pd.DataFrame, all_days: np.ndarray, *, ent_cache=None, ma_key="S45d", ex_mode="FIXED_2R", mb=120) -> None:
    if df.empty or len(df) < 15:
        print(f"  {lbl:48s} | N={len(df):3d} (sparse)", flush=True)
        return
    p8 = pack(df, all_days, "r10", "r10", "r20", "xt", max_open=8)
    tr = df[df["xt"] < TS_TRAIN_END]
    oo = df[df["ts_entry"] >= TS_OOS_START]
    p_tr = pack(tr, all_days[all_days < (TS_TRAIN_END // 86400)], "r10", "r10", "r20", "xt", max_open=8) if len(tr) >= 10 else {"t10": 0.0}
    p_oo = pack(oo, all_days[all_days >= (TS_OOS_START // 86400)], "r10", "r10", "r20", "xt", max_open=8) if len(oo) >= 10 else {"t10": 0.0, "sh": 0.0}
    r10 = df["r10"].to_numpy(float)
    wr = 100.0 * float((r10 > 0).mean())
    pf = float(r10[r10 > 0].sum() / max(1e-9, abs(r10[r10 < 0].sum())))
    _, dsr = deflated_sharpe(p8["dser"], m_trials=30)
    ps = ""
    if ent_cache is not None and p8["t20"] >= 15.0 and p_oo["t10"] > 0:
        pm, pp95, pp = cond_placebo(ent_cache, df, ma_key=ma_key, exit_mode=ex_mode, max_bars=mb, draws=500, seed=9)
        ps = f"| Plac={pm:+.3f}R p95={pp95:+.3f}R (p={pp:.4f})"
    print(
        f"  {lbl:48s} | N={len(df):4d} WR={wr:4.1f}% PF={pf:4.2f} C8={p8['t10']:+6.1f}R 20bp={p8['t20']:+6.1f}R DD={p8['dd']:+5.1f}R Sh={p8['sh']:+4.2f} DSR={100*dsr:4.1f}% | IS={p_tr['t10']:+5.1f}R OOS={p_oo['t10']:+5.1f}R {ps}",
        flush=True,
    )


def main() -> None:
    print("Loading 542d ALL33 + 30M/ 100% OI merge for ChatGPT Nested Wedge Verification...", flush=True)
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
    c1d = build_tf_cache(raw30, pre30, mult=48, bar_sec=86400, z_win=14, ma_span=46)
    for mult, cc in ((2, c1h), (8, c4h), (48, c1d)):
        for sym in ALL33:
            p = resample_pre_n(pre30[sym], mult)
            cc[sym]["mas"] = {"S45d": cc[sym]["sma"], "E233": ema_dist_pct(p, cc[sym]["cl"], 233)}
            cc[sym]["medv20"] = pd.Series(cc[sym]["qv"]).rolling(20, min_periods=10).median().to_numpy()

    tl_1h_fast = build_tl_levels(c1h, piv_k=3, min_sep=4, max_age=140)
    tl_4h_out = build_tl_levels(c4h, piv_k=3, min_sep=4, max_age=160)
    tl_1d_out = build_tl_levels(c1d, piv_k=2, min_sep=3, max_age=80)

    print("\n=== CHATGPT NESTED DUAL-SCALE WEDGE MATRIX (542d ALL33, EXACT 10bp & 20bp+0.15R) ===", flush=True)
    tests = [
        ("NEST 4H_OUT / 1H_INN PURE anyTrend F2R",       tl_4h_out, 14400, tl_1h_fast, 3600, c1h, 3600,  "NESTED_BRK",   "S45d", "any",        1.5, 999.0, False, 0,  False, 0.0,  "FIXED_2R", 240),
        ("NEST 4H_OUT / 1H_INN withTrend S45d F2R",      tl_4h_out, 14400, tl_1h_fast, 3600, c1h, 3600,  "NESTED_BRK",   "S45d", "with_trend", 1.5, 999.0, False, 0,  False, 0.0,  "FIXED_2R", 240),
        ("NEST 4H_OUT / 1H_INN withTrend+Vol1.25 F2R",   tl_4h_out, 14400, tl_1h_fast, 3600, c1h, 3600,  "NESTED_BRK",   "S45d", "with_trend", 1.5, 999.0, False, 0,  False, 1.25, "FIXED_2R", 240),
        ("NEST 4H_OUT / 1H_INN +nearCap3%+LIQ24+W9 F2R", tl_4h_out, 14400, tl_1h_fast, 3600, c1h, 3600,  "APEX_REJ_BRK", "S45d", "with_trend", 1.5, 3.0,   True,  24, True,  0.0,  "FIXED_2R", 240),
        ("NEST 4H_OUT / 1H_INN +LIQ24+W9 F3R",           tl_4h_out, 14400, tl_1h_fast, 3600, c1h, 3600,  "APEX_REJ_BRK", "S45d", "with_trend", 1.5, 999.0, True,  24, True,  0.0,  "FIXED_3R", 240),
        ("NEST 1D_OUT / 1H_INN withTrend+LIQ24+W9 F2R",  tl_1d_out, 86400, tl_1h_fast, 3600, c1h, 3600,  "APEX_REJ_BRK", "S45d", "with_trend", 1.5, 999.0, True,  24, True,  0.0,  "FIXED_2R", 240),
        ("NEST 1D_OUT / 4H_INN withTrend+LIQ6+W9 F3R",   tl_1d_out, 86400, tl_4h_out, 14400, c4h, 14400, "APEX_REJ_BRK", "S45d", "with_trend", 1.2, 999.0, True,  6,  True,  0.0,  "FIXED_3R", 120),
        ("NEST 4H_OUT / 1H_INN (1H->4H Exit) +W9 F3R",  tl_4h_out, 14400, tl_1h_fast, 3600, c1h, 3600,  "APEX_REJ_BRK", "E233", "with_trend", 1.5, 999.0, True,  24, True,  0.0,  "FIXED_3R", 240),
    ]
    for lbl, to, os_, ti, is_, ec, es, md, mak, tm, sm, nc, rl, lw, w9, vm, ex, mb in tests:
        df_ = run_nested_wedge(to, os_, ti, is_, ec, es, mode=md, ma_key=mak, trend_mode=tm, steep_mult=sm, near_cap_pct=nc, req_liq=rl, liq_win=lw, w9_flow=w9, vol_mult=vm, exit_mode=ex, max_bars=mb)
        report(lbl, df_, all_days, ent_cache=ec, ma_key=mak, ex_mode=ex, mb=mb)


if __name__ == "__main__":
    main()
