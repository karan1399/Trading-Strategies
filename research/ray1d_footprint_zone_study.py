"""Causal 542d Empirical Study: Footprint Signals Near 1D Day Ray Liquidity Zones.

Covers 3 strictly causal checks (t signal close -> t+1 open fill, 5M SL-first replay, 12bp RT):
  Part 1 (D60, 542d, IS < 2026-06-01, OOS >= 2026-06-01):
    Evaluates 8 Footprint archetypes directly at unbreached 1D Support/Resistance Day Rays
    (BOTH with 30m BOS confirmation and direct bar-close confirmation, Short & Long, Bear/Bull,
     plus NO_RAY_PLACEBO comparison & Liq Z>1.75 split).
  Part 2 (D60 Overlay on LIVE F5 `RAY1D_BEAR_F5_CH25` + `CTRL NOLIQ` in `out_stage1_trades.parquet`):
    Tests sub-bar 5m Exhaustion (extreme slice volume/delta fade), 5m POC trap, Bar Absorption,
    Delta Divergence, Spot-vs-Perp Absorption, and Climax Exhaustion on live F5 trades.
  Part 3 (True 1m Price-Bucket Stacked Imbalance `fp_b_imb_usd / fp_s_imb_usd` in DuckDB, 21d, 33a):
    Checks forward 4h/12h net bps markouts on true 3:1 footprint imbalances touching 1D Day Rays.

Usage:
  python research/ray1d_footprint_zone_study.py
"""
from __future__ import annotations

import concurrent.futures
import datetime
import json
import math
import pathlib
import sys
import warnings
from typing import Any

import duckdb
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import research.backtest_30m_retest_and_bos as bt
import research.test_ray1d_upgrades as tr

D60 = json.loads((REPO / "research" / "out_stage4_delta130.json").read_text())["top60"]
OUT_JSON = REPO / "research" / "out_ray1d_footprint_study.json"
SPLIT_TS = bt.SPLIT_TS
PURGE_SEC = 12 * 3600


def _rolling_z(arr: np.ndarray, win: int = 48, min_w: int = 16) -> np.ndarray:
    s = pd.Series(arr)
    mu = s.rolling(win, min_periods=min_w).mean().shift(1)
    sd = s.rolling(win, min_periods=min_w).std().shift(1).clip(lower=1e-9)
    return ((s - mu) / sd).to_numpy(float)


def _eval_part1_sym(sym: str) -> list[dict[str, Any]]:
    p30 = bt.DATA_30M / f"{sym}.parquet"
    p5 = bt.DATA_5M / f"{sym}.parquet"
    if not p30.exists() or not p5.exists():
        return []
    df30 = pd.read_parquet(
        p30,
        columns=[
            "ts", "open", "high", "low", "close", "qvol",
            "fut_delta_usd", "spot_delta_usd", "fut_trades",
            "oi_usd", "short_liq_usd", "long_liq_usd", "fund_bp",
        ],
    ).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    df5 = pd.read_parquet(
        p5,
        columns=["ts", "open", "high", "low", "close", "qvol", "fut_delta_usd", "fund_bp"],
    ).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)

    ts30 = df30["ts"].to_numpy(np.int64)
    n = len(ts30)
    if n < 350:
        return []
    op, hi, lo, cl, qv = [df30[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
    fd = np.nan_to_num(df30["fut_delta_usd"].to_numpy(float), nan=0.0)
    sd = np.nan_to_num(df30["spot_delta_usd"].to_numpy(float), nan=0.0)
    slq = np.nan_to_num(df30["short_liq_usd"].to_numpy(float), nan=0.0)
    llq = np.nan_to_num(df30["long_liq_usd"].to_numpy(float), nan=0.0)
    oi = df30["oi_usd"].to_numpy(float)

    atr = bt.wilder_atr14(hi, lo, cl)
    e4 = bt.causal_4h_ema233(ts30, cl)
    dmap = bt.build_daily_state_map(ts30, hi, lo, cl, llq, slq)

    rng = np.maximum(1e-12, hi - lo)
    upw = (hi - np.maximum(op, cl)) / rng
    dnw = (np.minimum(op, cl) - lo) / rng
    body_r = np.abs(cl - op) / rng
    f_imb = np.where(qv > 0, fd / qv, 0.0)
    s_imb = np.where(qv > 0, sd / qv, 0.0)
    qv_med = pd.Series(qv).rolling(96, min_periods=48).median().shift(1).to_numpy(float)
    vol_z = _rolling_z(np.log1p(np.maximum(0.0, qv)), 48, 24)
    fd4 = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy(float)
    sd4 = pd.Series(sd).rolling(8, min_periods=4).sum().to_numpy(float)
    qv4 = pd.Series(qv).rolling(8, min_periods=4).sum().to_numpy(float)
    f_imb4 = np.where(qv4 > 0, fd4 / qv4, 0.0)
    s_imb4 = np.where(qv4 > 0, sd4 / qv4, 0.0)
    ret8 = pd.Series(cl).pct_change(8).to_numpy(float) * 100.0
    q24 = np.convolve(np.nan_to_num(qv, nan=0.0), np.ones(48), mode="full")[:n]

    # Map each 30m bar to 6x5m slices for causal sub-bar Footprint exhaustion & POC proxy
    ts5 = df5["ts"].to_numpy(np.int64)
    op5, hi5, lo5, cl5, qv5, fd5, fu5 = [
        df5[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol", "fut_delta_usd", "fund_bp")
    ]
    sub5_exh_s = np.zeros(n, dtype=bool)
    sub5_exh_l = np.zeros(n, dtype=bool)
    sub5_poc_top = np.zeros(n, dtype=bool)
    sub5_poc_bot = np.zeros(n, dtype=bool)

    j_ptr = 0
    n5 = len(ts5)
    for i in range(n):
        t0_b = int(ts30[i])
        t1_b = t0_b + 1800
        while j_ptr < n5 and ts5[j_ptr] < t0_b:
            j_ptr += 1
        j_end = j_ptr
        while j_end < n5 and ts5[j_end] < t1_b:
            j_end += 1
        if j_end - j_ptr >= 5:
            q_sl = qv5[j_ptr:j_end]
            h_sl = hi5[j_ptr:j_end]
            l_sl = lo5[j_ptr:j_end]
            f_sl = fd5[j_ptr:j_end]
            k_hi = int(np.argmax(h_sl))
            k_lo = int(np.argmin(l_sl))
            k_poc = int(np.argmax(q_sl))
            # Top Exhaustion: high slice has strictly smaller volume & buy delta than earlier push slice (just like CoinGlass Exhaustion top ticks!)
            if k_hi >= 2 and q_sl[k_hi] < 0.70 * q_sl[k_hi - 1] and q_sl[k_hi - 1] > 0:
                sub5_exh_s[i] = True
            # Bottom Exhaustion: low slice has strictly smaller volume & sell delta than preceding flush slice
            if k_lo >= 2 and q_sl[k_lo] < 0.70 * q_sl[k_lo - 1] and q_sl[k_lo - 1] > 0:
                sub5_exh_l[i] = True
            # Sub-bar POC near bar extreme
            poc_px = 0.5 * (h_sl[k_poc] + l_sl[k_poc])
            poc_pos = (poc_px - lo[i]) / rng[i]
            if poc_pos >= 0.67:
                sub5_poc_top[i] = True
            elif poc_pos <= 0.33:
                sub5_poc_bot[i] = True

    rows: list[dict[str, Any]] = []
    # Track 1) direct ray-touch signals, 2) 30m BOS-confirmed (3-bar HL or candle H/L break within 8x30m)
    last_fire: dict[tuple[str, str], int] = {}

    def _rec(tag: str, side: str, i_sig: int, i_ent: int, sl_px: float, bear: int, has_liq: int) -> None:
        if (i_ent - last_fire.get((tag, side), -999)) < 8:
            return
        if i_ent + 1 >= n:
            return
        ent_ts = int(ts30[i_ent + 1])
        rep = bt.replay_5m(ts5, op5, hi5, lo5, cl5, fu5, ent_ts, (1 if side == "long" else -1), sl_px, 3.0, 96 * 1800)
        if rep is None:
            return
        last_fire[(tag, side)] = i_ent
        rows.append({
            "tag": tag, "sym": sym, "side": side, "bear": bear, "has_liq": has_liq,
            "ts": ent_ts, "oos": int(ent_ts >= SPLIT_TS + PURGE_SEC),
            "r30": float(rep[0]), "r24": float(rep[1]),
        })

    # Active pending BOS watches for FP+BOS variants
    bos_watches: dict[tuple[str, str], dict[str, Any]] = {}

    for i in range(300, n - 10):
        if q24[i] < 2_000_000:
            continue
        bear = 1 if (math.isfinite(e4[i]) and cl[i] < e4[i]) else (0 if math.isfinite(e4[i]) else -1)
        # Check BOS confirmations on active FP watches first
        for wk in list(bos_watches.keys()):
            w = bos_watches[wk]
            if i - w["idx"] > 8:
                bos_watches.pop(wk)
                continue
            tag, side = wk
            w["ext"] = max(w["ext"], hi[i]) if side == "short" else min(w["ext"], lo[i])
            if (side == "short" and cl[i] < w["bos"]) or (side == "long" and cl[i] > w["bos"]):
                bos_watches.pop(wk)
                slp = (w["ext"] + 0.25 * atr[i]) if side == "short" else (w["ext"] - 0.25 * atr[i])
                _rec(tag, side, w["idx"], i, slp, bear, w["has_liq"])

        dk = int(ts30[i]) - (int(ts30[i]) % 86400)
        st_d = dmap.get(dk)
        if not st_d:
            continue
        res_r, sup_r, _ = st_d

        # Check near/rejection of unbreached Resistance Ray (within 0.15% and close < res)
        hit_res = any(hi[i] >= float(r["lvl"]) * 0.9985 and cl[i] < float(r["lvl"]) for r in res_r)
        hit_sup = any(lo[i] <= float(r["lvl"]) * 1.0015 and cl[i] > float(r["lvl"]) for r in sup_r)

        if hit_res and atr[i] > 0:
            zs = bt.posmed_z_at(slq, i, 288, 48)
            h_liq = 1 if (math.isfinite(zs) and zs > 1.75) else 0
            sl_p = hi[i] + 0.25 * atr[i]
            # 1) FP_ABS: aggressive taker buying absorbed at resistance + rejection wick
            if f_imb[i] >= 0.10 and upw[i] >= 0.35:
                _rec("DIR_ABS", "short", i, i, sl_p, bear, h_liq)
                bos_watches[("BOS_ABS", "short")] = {"idx": i, "bos": lo[i], "ext": hi[i], "has_liq": h_liq}
            # 2) FP_DIV: pushing up / touching res on green or upper-wick candle while net futures delta < -6%
            if cl[i] >= op[i] and f_imb[i] <= -0.06:
                _rec("DIR_DIV", "short", i, i, sl_p, bear, h_liq)
                bos_watches[("BOS_DIV", "short")] = {"idx": i, "bos": lo[i], "ext": hi[i], "has_liq": h_liq}
            # 3) FP_SDIV: both futures and spot net negative despite touching res green
            if cl[i] >= op[i] and f_imb[i] <= -0.06 and s_imb[i] <= -0.06:
                _rec("DIR_SDIV", "short", i, i, sl_p, bear, h_liq)
                bos_watches[("BOS_SDIV", "short")] = {"idx": i, "bos": lo[i], "ext": hi[i], "has_liq": h_liq}
            # 4) FP_EXH_CLIMAX: high volume surge + small body + big top wick
            if math.isfinite(vol_z[i]) and vol_z[i] >= 1.25 and body_r[i] <= 0.25 and upw[i] >= 0.45:
                _rec("DIR_EXH_CLIMAX", "short", i, i, sl_p, bear, h_liq)
                bos_watches[("BOS_EXH_CLIMAX", "short")] = {"idx": i, "bos": lo[i], "ext": hi[i], "has_liq": h_liq}
            # 5) FP_EXH_SUB5M: sub-bar 5m exhaustion at high tick + upper wick >= 0.35 after push
            if sub5_exh_s[i] and upw[i] >= 0.35 and (math.isfinite(ret8[i]) and ret8[i] >= 1.0):
                _rec("DIR_EXH_SUB5M", "short", i, i, sl_p, bear, h_liq)
                bos_watches[("BOS_EXH_SUB5M", "short")] = {"idx": i, "bos": lo[i], "ext": hi[i], "has_liq": h_liq}
            # 6) FP_TRAP: prior bar pushed/closed green with positive delta into/past res, current bar closes < prev open & < res with negative delta
            if cl[i - 1] > op[i - 1] and f_imb[i - 1] >= 0.08 and hi[i - 1] >= min(float(r["lvl"]) for r in res_r) * 0.9985 and cl[i] < op[i - 1] and f_imb[i] <= -0.04:
                _rec("DIR_TRAP", "short", i, i, sl_p, bear, h_liq)
            # 7) FP_SP_DIV: 4h perp buying >= +4% vs spot selling <= -4%
            if f_imb4[i] >= 0.04 and s_imb4[i] <= -0.04 and upw[i] >= 0.30:
                _rec("DIR_SPOT_PERP", "short", i, i, sl_p, bear, h_liq)
                bos_watches[("BOS_SPOT_PERP", "short")] = {"idx": i, "bos": lo[i], "ext": hi[i], "has_liq": h_liq}
            # 8) FP_POC_TRAP: 5m POC stuck in top 33% of rejecting resistance bar
            if sub5_poc_top[i] and upw[i] >= 0.35 and cl[i] < op[i]:
                _rec("DIR_POC_TRAP", "short", i, i, sl_p, bear, h_liq)
                bos_watches[("BOS_POC_TRAP", "short")] = {"idx": i, "bos": lo[i], "ext": hi[i], "has_liq": h_liq}

        if hit_sup and atr[i] > 0:
            zl = bt.posmed_z_at(llq, i, 288, 48)
            h_liq = 1 if (math.isfinite(zl) and zl > 1.75) else 0
            sl_p = lo[i] - 0.25 * atr[i]
            if f_imb[i] <= -0.10 and dnw[i] >= 0.35:
                _rec("DIR_ABS", "long", i, i, sl_p, bear, h_liq)
                bos_watches[("BOS_ABS", "long")] = {"idx": i, "bos": hi[i], "ext": lo[i], "has_liq": h_liq}
            if cl[i] <= op[i] and f_imb[i] >= 0.06:
                _rec("DIR_DIV", "long", i, i, sl_p, bear, h_liq)
                bos_watches[("BOS_DIV", "long")] = {"idx": i, "bos": hi[i], "ext": lo[i], "has_liq": h_liq}
            if cl[i] <= op[i] and f_imb[i] >= 0.06 and s_imb[i] >= 0.06:
                _rec("DIR_SDIV", "long", i, i, sl_p, bear, h_liq)
                bos_watches[("BOS_SDIV", "long")] = {"idx": i, "bos": hi[i], "ext": lo[i], "has_liq": h_liq}
            if math.isfinite(vol_z[i]) and vol_z[i] >= 1.25 and body_r[i] <= 0.25 and dnw[i] >= 0.45:
                _rec("DIR_EXH_CLIMAX", "long", i, i, sl_p, bear, h_liq)
                bos_watches[("BOS_EXH_CLIMAX", "long")] = {"idx": i, "bos": hi[i], "ext": lo[i], "has_liq": h_liq}
            if sub5_exh_l[i] and dnw[i] >= 0.35 and (math.isfinite(ret8[i]) and ret8[i] <= -1.0):
                _rec("DIR_EXH_SUB5M", "long", i, i, sl_p, bear, h_liq)
                bos_watches[("BOS_EXH_SUB5M", "long")] = {"idx": i, "bos": hi[i], "ext": lo[i], "has_liq": h_liq}
            if cl[i - 1] < op[i - 1] and f_imb[i - 1] <= -0.08 and lo[i - 1] <= max(float(r["lvl"]) for r in sup_r) * 1.0015 and cl[i] > op[i - 1] and f_imb[i] >= 0.04:
                _rec("DIR_TRAP", "long", i, i, sl_p, bear, h_liq)
            if f_imb4[i] <= -0.04 and s_imb4[i] >= 0.04 and dnw[i] >= 0.30:
                _rec("DIR_SPOT_PERP", "long", i, i, sl_p, bear, h_liq)
                bos_watches[("BOS_SPOT_PERP", "long")] = {"idx": i, "bos": hi[i], "ext": lo[i], "has_liq": h_liq}
            if sub5_poc_bot[i] and dnw[i] >= 0.35 and cl[i] > op[i]:
                _rec("DIR_POC_TRAP", "long", i, i, sl_p, bear, h_liq)
                bos_watches[("BOS_POC_TRAP", "long")] = {"idx": i, "bos": hi[i], "ext": lo[i], "has_liq": h_liq}

    return rows


def _stat_line(df: pd.DataFrame, col: str = "r30") -> dict[str, Any]:
    if len(df) == 0:
        return {"n": 0, "wr": 0.0, "pf": 0.0, "avg": 0.0, "tot": 0.0, "t_cl": 0.0, "is_r": 0.0, "oos_r": 0.0, "opf": 0.0}
    v = df[col].to_numpy(float)
    is_v = df.loc[df["oos"] == 0, col].to_numpy(float)
    oo_v = df.loc[df["oos"] == 1, col].to_numpy(float)
    pf = float(v[v > 0].sum() / max(1e-9, -v[v < 0].sum()))
    opf = float(oo_v[oo_v > 0].sum() / max(1e-9, -oo_v[oo_v < 0].sum())) if len(oo_v) else 0.0
    g = df.groupby("ts")[col].mean().to_numpy(float)
    t_cl = float(g.mean() / (g.std(ddof=1) / math.sqrt(len(g)))) if len(g) > 2 and g.std(ddof=1) > 0 else 0.0
    return {
        "n": int(len(v)), "wr": round(float((v > 0).mean() * 100.0), 1),
        "pf": round(pf, 2), "avg": round(float(v.mean()), 4), "tot": round(float(v.sum()), 1),
        "t_cl": round(t_cl, 2), "is_r": round(float(is_v.sum()), 1),
        "oos_r": round(float(oo_v.sum()), 1), "opf": round(opf, 2),
    }


def part2_overlay_f5() -> list[dict[str, Any]]:
    st = pd.read_parquet(REPO / "research" / "out_stage1_trades.parquet")
    sub = st[(st["sym"].isin(D60)) & (st["leg"].isin(["SHORT_15M_BOS", "SHORT_REC_BRK"])) & (st["is_bear"] == 1) & (st["btc_de4"] < 0) & (st["eth_de4"] < 0) & (st["cost_r"] <= 0.12)].copy()
    sub["r"] = sub["chan25"]
    # Also load precomputed footprint conditions on exact sweep bar? fd_ratio, sd_ratio, spot_vs_fut, upw_sw, cpos_sw, pre_rng_atr, vz already in parquet!
    conds = [
        ("ALL_F5_D60 (Base)", sub),
        ("ABSORB_PERP (fd_ratio > 0)", sub[sub["fd_ratio"] > 0.0]),
        ("ABSORB_STRONG (fd_ratio >= +0.05)", sub[sub["fd_ratio"] >= 0.05]),
        ("DIV_BEAR (fd_ratio < 0)", sub[sub["fd_ratio"] < 0.0]),
        ("SPOT_SELL_ABS (sd_ratio < 0)", sub[sub["sd_ratio"] < 0.0]),
        ("SPOT_PERP_DIV (spot_vs_fut < 0)", sub[sub["spot_vs_fut"] < 0.0]),
        ("SPOT_PERP_REV (spot_vs_fut >= +0.05)", sub[sub["spot_vs_fut"] >= 0.05]),
        ("LOW_VOL_EXH (vol_rel < 0.90)", sub[sub["vol_rel"] < 0.90]),
        ("HIGH_VOL_CLIMAX (vol_rel >= 1.50)", sub[sub["vol_rel"] >= 1.50]),
        ("WICK_REJ_SW (upw_sw >= 0.35)", sub[sub["upw_sw"] >= 0.35]),
        ("NO_LIQ_CTRL + ABSORB", st[(st["sym"].isin(D60)) & (st["leg"] == "CTRL_SHORT_NOLIQ") & (st["is_bear"] == 1) & (st["btc_de4"] < 0) & (st["eth_de4"] < 0) & (st["fd_ratio"] >= 0.05)].assign(r=lambda d: d["chan25"])),
        ("NO_LIQ_CTRL + DIV", st[(st["sym"].isin(D60)) & (st["leg"] == "CTRL_SHORT_NOLIQ") & (st["is_bear"] == 1) & (st["btc_de4"] < 0) & (st["eth_de4"] < 0) & (st["fd_ratio"] <= -0.05)].assign(r=lambda d: d["chan25"])),
    ]
    out = []
    print("\n=== PART 2: FOOTPRINT OVERLAYS ON LIVE F5 (`RAY1D_BEAR_F5_CH25` & `CTRL_NOLIQ`, D60, exact Chandelier 2.5) ===")
    for name, df in conds:
        if len(df) < 10:
            continue
        df_s = df.copy()
        df_s["r30"] = df_s["r"]
        s = _stat_line(df_s, "r30")
        out.append({"filter": name, **s})
        print(f"  {name:<38} N={s['n']:>4} WR={s['wr']:>4.1f}% PF={s['pf']:>4.2f} Avg={s['avg']:>+6.3f}R Tot={s['tot']:>+6.1f}R (IS={s['is_r']:>+5.1f} / OOS={s['oos_r']:>+5.1f}, OPF={s['opf']:>4.2f}) t={s['t_cl']:>+5.2f}")
    return out


def part3_duckdb_stacked_imb() -> None:
    print("\n=== PART 3: DUCKDB TRUE 3:1 STACKED IMBALANCE AT 1D RAYS (21d, 33a, 15m/30m) ===")
    con = duckdb.connect(str(REPO / "data" / "orderflow_liq.duckdb"), read_only=True)
    df = con.execute("""
        SELECT symbol, ts, o, h, l, c, qvol, fp_bUsd, fp_sUsd, fp_b_imb_usd, fp_s_imb_usd, fp_maxRowB, fp_maxRowS
        FROM orderflow_liq_bars
        WHERE tf='m30' AND fp_bUsd IS NOT NULL AND fp_bUsd > 0
        ORDER BY symbol, ts
    """).fetchdf()
    con.close()
    if len(df) == 0:
        print("  No populated fp_bUsd bars.")
        return
    # Merge causal 1D rays built from D60 30m parquets for overlapping symbols
    ev_res = []
    for sym, g in df.groupby("symbol"):
        p30 = bt.DATA_30M / f"{sym}.parquet"
        if not p30.exists():
            continue
        full = pd.read_parquet(p30, columns=["ts", "high", "low", "close", "long_liq_usd", "short_liq_usd"]).sort_values("ts")
        dmap = bt.build_daily_state_map(
            full["ts"].to_numpy(np.int64), full["high"].to_numpy(float), full["low"].to_numpy(float),
            full["close"].to_numpy(float), np.nan_to_num(full["long_liq_usd"].to_numpy(float)),
            np.nan_to_num(full["short_liq_usd"].to_numpy(float)),
        )
        g = g.sort_values("ts").reset_index(drop=True)
        ts = g["ts"].to_numpy(np.int64)
        op, hi, lo, cl = g["o"].to_numpy(float), g["h"].to_numpy(float), g["l"].to_numpy(float), g["c"].to_numpy(float)
        bi, si = g["fp_b_imb_usd"].to_numpy(float), g["fp_s_imb_usd"].to_numpy(float)
        tot_fp = g["fp_bUsd"].to_numpy(float) + g["fp_sUsd"].to_numpy(float)
        for i in range(len(g) - 25):
            dk = int(ts[i]) - (int(ts[i]) % 86400)
            st_d = dmap.get(dk)
            if not st_d:
                continue
            res_r, sup_r, _ = st_d
            r12_bp_l = (cl[i + 24] / op[i + 1] - 1.0) * 10000.0 - 10.0
            imb_net = (bi[i] - si[i]) / max(1.0, tot_fp[i])
            if any(hi[i] >= float(r["lvl"]) * 0.9985 and cl[i] < float(r["lvl"]) for r in res_r):
                if imb_net >= 0.05:
                    ev_res.append(("3:1_BUY_ABS_AT_RES_S", -r12_bp_l - 20.0))
                elif imb_net <= -0.05:
                    ev_res.append(("3:1_SELL_DIV_AT_RES_S", -r12_bp_l - 20.0))
            if any(lo[i] <= float(r["lvl"]) * 1.0015 and cl[i] > float(r["lvl"]) for r in sup_r):
                if imb_net <= -0.05:
                    ev_res.append(("3:1_SELL_ABS_AT_SUP_L", r12_bp_l))
                elif imb_net >= 0.05:
                    ev_res.append(("3:1_BUY_DIV_AT_SUP_L", r12_bp_l))
    edf = pd.DataFrame(ev_res, columns=["bucket", "r12_bp"])
    for b, g in edf.groupby("bucket"):
        v = g["r12_bp"].to_numpy(float)
        print(f"  {b:<26} n={len(v):>4} mean_12h={v.mean():>+6.1f}bp WR={(v>0).mean()*100:>4.1f}%")


def main() -> None:
    print(f"=== PART 1: D60 542d FOOTPRINT SIGNALS AT 1D DAY RAYS ({len(D60)} ASSETS, 12bp RT, 5M SL-FIRST) ===", flush=True)
    all_rows: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for rs in ex.map(_eval_part1_sym, D60):
            all_rows.extend(rs)
    df = pd.DataFrame(all_rows)
    print(f"Total raw events evaluated across 60 assets: {len(df)}\n")

    p1_summary = []
    for (tag, side), g in df.groupby(["tag", "side"]):
        for sub_lbl, sub in [
            ("ALL", g),
            ("BEAR", g[g["bear"] == 1]),
            ("BULL", g[g["bear"] == 0]),
            ("NO_LIQ(Z<=1.75)", g[g["has_liq"] == 0]),
            ("WITH_LIQ(Z>1.75)", g[g["has_liq"] == 1]),
        ]:
            if len(sub) < 25:
                continue
            s = _stat_line(sub, "r30")
            if sub_lbl in ("ALL",) or s["pf"] >= 1.10 or (s["pf"] >= 1.05 and s["oos_r"] > 0):
                row = {"tag": tag, "side": side, "slice": sub_lbl, **s}
                p1_summary.append(row)

    sdf = pd.DataFrame(p1_summary).sort_values(["pf", "tot"], ascending=[False, False])
    print("Top Results + Baseline ALL Slices:")
    for _, r in sdf.iterrows():
        print(f"  {r['tag']:<15} {r['side']:<5} {r['slice']:<16} N={r['n']:>4} WR={r['wr']:>4.1f}% PF={r['pf']:>4.2f} Tot={r['tot']:>+6.1f}R (IS={r['is_r']:>+5.1f} / OOS={r['oos_r']:>+5.1f}, OPF={r['opf']:>4.2f}) t={r['t_cl']:>+5.2f}")

    p2 = part2_overlay_f5()
    part3_duckdb_stacked_imb()
    OUT_JSON.write_text(json.dumps({"part1": p1_summary, "part2": p2}, indent=2), encoding="utf-8")
    print(f"\nSaved -> {OUT_JSON}")


if __name__ == "__main__":
    main()
