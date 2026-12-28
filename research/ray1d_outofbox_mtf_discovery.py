"""Out-of-the-Box Multi-Timeframe (15M / 30M / 1H / 4H) Behavioral & Edge Discovery on 1D Day Rays.

Strictly causal (t signal close -> t+1 open entry, 5M SL-first replay, 12bp RT, 8h signed funding):
  Part 1: Behavioral Physics Census across 15M, 30M, 1H, 4H touches of unbreached 1D Day Rays:
          - Rejection vs Close-Breach rate & 12h forward markout (bps, net of 10bp cost)
          - Virgin (1st touch) vs Repeat-touch (2nd+)
          - Double/Cluster Rays (>=2 stacked within 0.6%) vs Single Ray
          - Kinetic Approach Speed (Fast >=1.5 ATR thrust vs Coiled <0.7 ATR)
  Part 2: 10 Out-of-the-Box Strategy Setups (Rejection, Coiled Breakout, Cross-TF 1H/4H SFP -> Lower-TF BOS,
          4H Flip-Retest, Funding Crowding Squeeze, Session NY/London vs Asia, Sync Market-Wide Stophunt)
          across ALL 60 Top-60 Delta assets (IS < 2026-06-01, OOS >= 2026-06-01, BH-FDR q, clustered t_cl).

Usage:
  python research/ray1d_outofbox_mtf_discovery.py
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import pathlib
import sys
import warnings
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats

warnings.filterwarnings("ignore")

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import research.backtest_30m_retest_and_bos as bt
from research.exhaustive_coinglass_scan_542d import bh_fdr

D60 = json.loads((REPO / "research" / "out_stage4_delta130.json").read_text())["top60"]
BASE = REPO / "historical_data" / "cryptohft_agg_liq"
OUT_JSON = REPO / "research" / "out_ray1d_outofbox_mtf.json"
SPLIT_TS = bt.SPLIT_TS
PURGE_SEC = 12 * 3600


def _rolling_z(arr: np.ndarray, win: int, min_w: int) -> np.ndarray:
    s = pd.Series(arr)
    mu = s.rolling(win, min_periods=min_w).mean().shift(1)
    sd = s.rolling(win, min_periods=min_w).std().shift(1).clip(lower=1e-9)
    return ((s - mu) / sd).to_numpy(float)


def _process_symbol(sym: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    p5 = BASE / "5M" / f"{sym}.parquet"
    p15 = BASE / "15M" / f"{sym}.parquet"
    p30 = BASE / "30M" / f"{sym}.parquet"
    p1h = BASE / "1H" / f"{sym}.parquet"
    p4h = BASE / "4H" / f"{sym}.parquet"
    if not all(p.exists() for p in (p5, p15, p30, p1h, p4h)):
        return [], [], []

    df30 = pd.read_parquet(
        p30, columns=["ts", "open", "high", "low", "close", "qvol", "fut_delta_usd", "spot_delta_usd", "oi_usd", "fund_bp", "short_liq_usd", "long_liq_usd"]
    ).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    df5 = pd.read_parquet(p5, columns=["ts", "open", "high", "low", "close", "fund_bp"]).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    df15 = pd.read_parquet(p15, columns=["ts", "open", "high", "low", "close", "qvol"]).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    df1h = pd.read_parquet(p1h, columns=["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd", "fund_bp"]).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    df4h = pd.read_parquet(p4h, columns=["ts", "open", "high", "low", "close", "qvol"]).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)

    ts30 = df30["ts"].to_numpy(np.int64)
    if len(ts30) < 400:
        return [], [], []
    op30, hi30, lo30, cl30, qv30 = [df30[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
    llq30 = np.nan_to_num(df30["long_liq_usd"].to_numpy(float))
    slq30 = np.nan_to_num(df30["short_liq_usd"].to_numpy(float))
    fd30 = np.nan_to_num(df30["fut_delta_usd"].to_numpy(float))
    sd30 = np.nan_to_num(df30["spot_delta_usd"].to_numpy(float))
    fund30 = np.nan_to_num(df30["fund_bp"].to_numpy(float))
    oi30 = df30["oi_usd"].to_numpy(float)

    dmap = bt.build_daily_state_map(ts30, hi30, lo30, cl30, llq30, slq30)
    e4_30 = bt.causal_4h_ema233(ts30, cl30)
    atr30 = bt.wilder_atr14(hi30, lo30, cl30)

    ts5 = df5["ts"].to_numpy(np.int64)
    op5, hi5, lo5, cl5, fu5 = [df5[k].to_numpy(float) for k in ("open", "high", "low", "close", "fund_bp")]

    census_rows: list[dict[str, Any]] = []
    strat_rows: list[dict[str, Any]] = []
    sync_raw: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    # PART 1: Behavioral Physics Census on 15M / 30M / 1H / 4H
    # ------------------------------------------------------------------
    tfs = [
        ("15M", df15, 900, 48),     # +12h = 48 bars
        ("30M", df30, 1800, 24),    # +12h = 24 bars
        ("1H",  df1h, 3600, 12),    # +12h = 12 bars
        ("4H",  df4h, 14400, 3),    # +12h = 3 bars
    ]
    for tf_name, dft, tf_sec, h12_bars in tfs:
        ts_t = dft["ts"].to_numpy(np.int64)
        op_t, hi_t, lo_t, cl_t, qv_t = [dft[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        atr_t = bt.wilder_atr14(hi_t, lo_t, cl_t)
        qmed_t = pd.Series(qv_t).rolling(48, min_periods=20).median().shift(1).to_numpy(float)
        touched_rays: dict[int, int] = {}  # ray_dk -> prior touch count
        last_c_ts = -999999
        for i in range(60, len(ts_t) - h12_bars - 2):
            if ts_t[i] < ts30[300]:
                continue
            dk = int(ts_t[i]) - (int(ts_t[i]) % 86400)
            st_d = dmap.get(dk)
            if not st_d or atr_t[i] <= 0 or op_t[i + 1] <= 0:
                continue
            res_r, sup_r, _ = st_d
            r12_long_bp = (cl_t[i + h12_bars] / op_t[i + 1] - 1.0) * 10000.0 - 10.0
            v_rel = (qv_t[i] / qmed_t[i]) if (math.isfinite(qmed_t[i]) and qmed_t[i] > 0) else 1.0
            # Approach thrust over 4 bars
            thrust = (cl_t[i] - cl_t[i - 4]) / max(1e-9, atr_t[i])

            # Check nearest Res ray & nearest Sup ray
            for kind, rays in (("RES", res_r), ("SUP", sup_r)):
                best_r = None
                for r in rays:
                    lv = float(r["lvl"])
                    hit = (hi_t[i] >= lv * 0.9985) if kind == "RES" else (lo_t[i] <= lv * 1.0015)
                    # Exclude bars that opened way past level already
                    near_side = (op_t[i] <= lv * 1.005) if kind == "RES" else (op_t[i] >= lv * 0.995)
                    if hit and near_side:
                        if best_r is None or abs(lv - cl_t[i]) < abs(float(best_r["lvl"]) - cl_t[i]):
                            best_r = r
                if best_r is None:
                    continue
                rdk = int(best_r["dk"])
                t_cnt = touched_rays.get(rdk, 0) + 1
                touched_rays[rdk] = t_cnt
                lv = float(best_r["lvl"])
                cluster_cnt = sum(1 for r in rays if abs(float(r["lvl"]) - lv) / lv <= 0.006)
                rejected = (cl_t[i] < lv) if kind == "RES" else (cl_t[i] > lv)
                if (int(ts_t[i]) - last_c_ts) >= max(tf_sec * 2, 1800):
                    last_c_ts = int(ts_t[i])
                    # Short markout for RES, Long markout for SUP (after 10bp cost; -r12 for short)
                    fade_bp = (-r12_long_bp - 20.0) if kind == "RES" else r12_long_bp  # -10 already deducted, extra -10? Wait: r12_long_bp = (cl/op-1)*1e4 - 10, so short net of 10bp = -(cl/op-1)*1e4 - 10 = -r12_long_bp - 20!
                    brk_bp = r12_long_bp if kind == "RES" else (-r12_long_bp - 20.0)
                    census_rows.append({
                        "tf": tf_name, "kind": kind, "rejected": int(rejected),
                        "virgin": int(t_cnt == 1), "cluster": int(cluster_cnt >= 2),
                        "fast": int(abs(thrust) >= 1.5), "hi_vol": int(v_rel >= 1.5),
                        "fade_bp": float(fade_bp), "brk_bp": float(brk_bp),
                        "ts": int(ts_t[i]), "oos": int(ts_t[i] >= SPLIT_TS),
                    })

    # ------------------------------------------------------------------
    # PART 2: 10 Out-of-Box Strategies (5M SL-first, 12bp RT, 3.0R TP)
    # ------------------------------------------------------------------
    last_fire: dict[tuple[str, str], int] = {}

    def _emit(tag: str, side: str, ts_ent: int, sl_px: float, bear: int, tp_r: float = 3.0, extra: dict[str, Any] | None = None) -> None:
        if ts_ent - last_fire.get((tag, side), -999999) < 4 * 3600:
            return
        rep = bt.replay_5m(ts5, op5, hi5, lo5, cl5, fu5, ts_ent, (1 if side == "long" else -1), sl_px, tp_r, 96 * 1800)
        if rep is None:
            return
        last_fire[(tag, side)] = ts_ent
        row = {
            "tag": tag, "sym": sym, "side": side, "bear": bear, "ts": ts_ent,
            "oos": int(ts_ent >= SPLIT_TS + PURGE_SEC), "r": float(rep[0]),
        }
        if extra:
            row.update(extra)
        strat_rows.append(row)

    # Precompute 30m arrays
    q24 = np.convolve(np.nan_to_num(qv30), np.ones(48), mode="full")[:len(ts30)]
    qv_med30 = pd.Series(qv30).rolling(48, min_periods=20).median().shift(1).to_numpy(float)
    fz30 = _rolling_z(fund30, 336, 96)
    oi_c8 = pd.Series(oi30).pct_change(8).to_numpy(float) * 100.0
    atr_pct30 = atr30 / np.maximum(1e-9, cl30)
    atr_med = pd.Series(atr_pct30).rolling(96, min_periods=32).median().shift(1).to_numpy(float)
    rng8 = (pd.Series(hi30).rolling(8).max().shift(1) - pd.Series(lo30).rolling(8).min().shift(1)).to_numpy(float)
    f_imb = np.where(qv30 > 0, fd30 / qv30, 0.0)
    s_imb = np.where(qv30 > 0, sd30 / qv30, 0.0)

    # Map 15m close timestamps for 1H_SFP -> 15M BOS & 4H_SFP -> 30M BOS
    ts15 = df15["ts"].to_numpy(np.int64)
    lo15, hi15, cl15 = [df15[k].to_numpy(float) for k in ("low", "high", "close")]
    ts1h = df1h["ts"].to_numpy(np.int64)
    op1h, hi1h, lo1h, cl1h, qv1h = [df1h[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
    atr1h = bt.wilder_atr14(hi1h, lo1h, cl1h)
    e4_1h = bt.causal_4h_ema233(ts1h, cl1h)
    qmed1h = pd.Series(qv1h).rolling(48, min_periods=20).median().shift(1).to_numpy(float)

    ts4h = df4h["ts"].to_numpy(np.int64)
    op4h, hi4h, lo4h, cl4h, qv4h = [df4h[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
    atr4h = bt.wilder_atr14(hi4h, lo4h, cl4h)
    e4_4h = bt.causal_4h_ema233(ts4h, cl4h)
    qmed4h = pd.Series(qv4h).rolling(30, min_periods=12).median().shift(1).to_numpy(float)

    # M3: 1H SFP -> 15M BOS (on 1D rays)
    for i in range(60, len(ts1h) - 4):
        if ts1h[i] < ts30[300] or atr1h[i] <= 0:
            continue
        dk = int(ts1h[i]) - (int(ts1h[i]) % 86400)
        st_d = dmap.get(dk)
        if not st_d: continue
        res_r, sup_r, _ = st_d
        bear = 1 if (math.isfinite(e4_1h[i]) and cl1h[i] < e4_1h[i]) else 0
        hr_end = int(ts1h[i]) + 3600
        # 1H Sweep & close inside RES -> wait 15m close < min(prior 3x15m low) within next 4h (16 bars)
        j0 = int(np.searchsorted(ts15, hr_end, side="left"))
        if j0 < 4 or j0 + 16 >= len(ts15): continue
        if any(hi1h[i] >= float(r["lvl"]) * 0.9985 and op1h[i] < float(r["lvl"]) and cl1h[i] < float(r["lvl"]) for r in res_r):
            bos15 = float(min(lo15[j0-3], lo15[j0-2], lo15[j0-1]))
            for j in range(j0, j0 + 16):
                if cl15[j] < bos15:
                    _emit("M3_1HSFP_15MBOS", "short", int(ts15[j]) + 900, float(hi1h[i]) + 0.25 * atr1h[i], bear)
                    break
        if any(lo1h[i] <= float(r["lvl"]) * 1.0015 and op1h[i] > float(r["lvl"]) and cl1h[i] > float(r["lvl"]) for r in sup_r):
            bos15 = float(max(hi15[j0-3], hi15[j0-2], hi15[j0-1]))
            for j in range(j0, j0 + 16):
                if cl15[j] > bos15:
                    _emit("M3_1HSFP_15MBOS", "long", int(ts15[j]) + 900, float(lo1h[i]) - 0.25 * atr1h[i], bear)
                    break

    # M4 & M6: 4H Institutional SFP -> 30M BOS AND 4H Clean Break -> 30M Flip Retest
    for i in range(40, len(ts4h) - 3):
        if ts4h[i] < ts30[300] or atr4h[i] <= 0:
            continue
        dk = int(ts4h[i]) - (int(ts4h[i]) % 86400)
        st_d = dmap.get(dk)
        if not st_d: continue
        res_r, sup_r, _ = st_d
        bear = 1 if (math.isfinite(e4_4h[i]) and cl4h[i] < e4_4h[i]) else 0
        t4_end = int(ts4h[i]) + 14400
        k0 = int(np.searchsorted(ts30, t4_end, side="left"))
        if k0 < 4 or k0 + 16 >= len(ts30): continue

        # M4: 4H SFP
        if any(hi4h[i] >= float(r["lvl"]) * 0.9985 and op4h[i] < float(r["lvl"]) and cl4h[i] < float(r["lvl"]) for r in res_r):
            bos30 = float(min(lo30[k0-3], lo30[k0-2], lo30[k0-1]))
            for k in range(k0, k0 + 12):
                if cl30[k] < bos30:
                    _emit("M4_4HSFP_30MBOS", "short", int(ts30[k]) + 1800, float(hi4h[i]) + 0.25 * atr4h[i], bear)
                    break
        if any(lo4h[i] <= float(r["lvl"]) * 1.0015 and op4h[i] > float(r["lvl"]) and cl4h[i] > float(r["lvl"]) for r in sup_r):
            bos30 = float(max(hi30[k0-3], hi30[k0-2], hi30[k0-1]))
            for k in range(k0, k0 + 12):
                if cl30[k] > bos30:
                    _emit("M4_4HSFP_30MBOS", "long", int(ts30[k]) + 1800, float(lo4h[i]) - 0.25 * atr4h[i], bear)
                    break

        # M6: 4H Clean Breakout past 1D Ray (with vol >= 1.2x median) -> 30M Pullback Kiss to Flipped Ray
        v4_rel = qv4h[i] / qmed4h[i] if (math.isfinite(qmed4h[i]) and qmed4h[i] > 0) else 1.0
        if v4_rel >= 1.2:
            for r in res_r:
                lv = float(r["lvl"])
                if op4h[i] <= lv < cl4h[i] and (cl4h[i] - lv) >= 0.002 * lv:
                    for k in range(k0, k0 + 16):
                        if lo30[k] <= lv * 1.0025 and cl30[k] > lv:
                            _emit("M6_4H_FLIP_RETEST", "long", int(ts30[k]) + 1800, float(lo30[k]) - 0.5 * atr30[k], bear)
                            break
                    break
            for r in sup_r:
                lv = float(r["lvl"])
                if op4h[i] >= lv > cl4h[i] and (lv - cl4h[i]) >= 0.002 * lv:
                    for k in range(k0, k0 + 16):
                        if hi30[k] >= lv * 0.9975 and cl30[k] < lv:
                            _emit("M6_4H_FLIP_RETEST", "short", int(ts30[k]) + 1800, float(hi30[k]) + 0.5 * atr30[k], bear)
                            break
                    break

    # 30M Loop: M1 (Coiled Breakout), M2 (Virgin Fast Thrust Fade), M5 (Cluster Ray), M7 (Crowded Fund), M8 (Session), M9 (Beta Sync)
    touched30: dict[int, int] = {}
    for i in range(300, len(ts30) - 6):
        if q24[i] < 2_000_000 or atr30[i] <= 0 or op30[i + 1] <= 0:
            continue
        dk = int(ts30[i]) - (int(ts30[i]) % 86400)
        st_d = dmap.get(dk)
        if not st_d: continue
        res_r, sup_r, _ = st_d
        bear = 1 if (math.isfinite(e4_30[i]) and cl30[i] < e4_30[i]) else 0
        hr_u = (int(ts30[i]) % 86400) // 3600
        vr30 = (qv30[i] / qv_med30[i]) if (math.isfinite(qv_med30[i]) and qv_med30[i] > 0) else 1.0
        thrust4 = (cl30[i] - cl30[i - 4]) / atr30[i]
        is_coiled = math.isfinite(rng8[i]) and (rng8[i] <= 2.2 * atr30[i])
        ts_nxt = int(ts30[i + 1])

        # Check RES rays
        for r in res_r:
            lv = float(r["lvl"]); rdk = int(r["dk"])
            if hi30[i] >= lv * 0.9985 and op30[i] <= lv * 1.005:
                t_cnt = touched30.get(rdk, 0) + 1
                touched30[rdk] = t_cnt
                clust = sum(1 for x in res_r if abs(float(x["lvl"]) - lv) / lv <= 0.006)
                if cl30[i] < lv:
                    # Save for M9 synchronized market-wide sweep check
                    sync_raw.append({"bar_ts": int(ts30[i]), "side": "short", "sym": sym, "ts_ent": ts_nxt, "sl": hi30[i] + 0.5 * atr30[i], "bear": bear})
                    if t_cnt == 1 and thrust4 >= 1.5:
                        _emit("M2_VIRGIN_FAST_FADE", "short", ts_nxt, hi30[i] + 0.5 * atr30[i], bear)
                    if clust >= 2:
                        _emit("M5_CLUSTER_2RAY_REJ", "short", ts_nxt, hi30[i] + 0.5 * atr30[i], bear)
                    if math.isfinite(fz30[i]) and fz30[i] >= 1.5 and s_imb[i] < 0:
                        _emit("M7_CROWD_FUND_AT_RAY", "short", ts_nxt, hi30[i] + 0.5 * atr30[i], bear)
                    if 13 <= hr_u < 17:
                        _emit("M8_NY_OPEN_SWEEP", "short", ts_nxt, hi30[i] + 0.5 * atr30[i], bear)
                    elif 7 <= hr_u < 11:
                        _emit("M8_LONDON_SWEEP", "short", ts_nxt, hi30[i] + 0.5 * atr30[i], bear)
                    elif 0 <= hr_u < 6:
                        _emit("M8_ASIA_SWEEP", "short", ts_nxt, hi30[i] + 0.5 * atr30[i], bear)
                elif cl30[i] > lv * 1.002 and op30[i] <= lv and is_coiled and vr30 >= 1.5:
                    _emit("M1_COIL_BREAKOUT", "long", ts_nxt, lo30[i] - 0.5 * atr30[i], bear)
                break

        # Check SUP rays
        for r in sup_r:
            lv = float(r["lvl"]); rdk = int(r["dk"])
            if lo30[i] <= lv * 1.0015 and op30[i] >= lv * 0.995:
                t_cnt = touched30.get(rdk, 0) + 1
                touched30[rdk] = t_cnt
                clust = sum(1 for x in sup_r if abs(float(x["lvl"]) - lv) / lv <= 0.006)
                if cl30[i] > lv:
                    sync_raw.append({"bar_ts": int(ts30[i]), "side": "long", "sym": sym, "ts_ent": ts_nxt, "sl": lo30[i] - 0.5 * atr30[i], "bear": bear})
                    if t_cnt == 1 and thrust4 <= -1.5:
                        _emit("M2_VIRGIN_FAST_FADE", "long", ts_nxt, lo30[i] - 0.5 * atr30[i], bear)
                    if clust >= 2:
                        _emit("M5_CLUSTER_2RAY_REJ", "long", ts_nxt, lo30[i] - 0.5 * atr30[i], bear)
                    if math.isfinite(fz30[i]) and fz30[i] <= -1.5 and oi_c8[i] > 0:
                        _emit("M7_CROWD_FUND_AT_RAY", "long", ts_nxt, lo30[i] - 0.5 * atr30[i], bear)
                    if 13 <= hr_u < 17:
                        _emit("M8_NY_OPEN_SWEEP", "long", ts_nxt, lo30[i] - 0.5 * atr30[i], bear)
                    elif 7 <= hr_u < 11:
                        _emit("M8_LONDON_SWEEP", "long", ts_nxt, lo30[i] - 0.5 * atr30[i], bear)
                    elif 0 <= hr_u < 6:
                        _emit("M8_ASIA_SWEEP", "long", ts_nxt, lo30[i] - 0.5 * atr30[i], bear)
                elif cl30[i] < lv * 0.998 and op30[i] >= lv and is_coiled and vr30 >= 1.5:
                    _emit("M1_COIL_BREAKOUT", "short", ts_nxt, hi30[i] + 0.5 * atr30[i], bear)
                break

    # Attach 5m replay outcomes to sync_raw events where bar_ts qualifies later
    sync_done = []
    if sync_raw:
        # replay_5m inside worker so main thread only filters by bar count!
        last_s: dict[str, int] = {}
        for sr in sync_raw:
            if sr["ts_ent"] - last_s.get(sr["side"], -1) < 4 * 3600:
                continue
            rep = bt.replay_5m(ts5, op5, hi5, lo5, cl5, fu5, sr["ts_ent"], (1 if sr["side"] == "long" else -1), sr["sl"], 3.0, 96 * 1800)
            if rep is not None:
                last_s[sr["side"]] = sr["ts_ent"]
                sync_done.append({**sr, "oos": int(sr["ts_ent"] >= SPLIT_TS + PURGE_SEC), "r": float(rep[0])})

    return census_rows, strat_rows, sync_done


def main() -> None:
    print(f"=== OUT-OF-BOX MULTI-TF (15M/30M/1H/4H) 1D-RAY DISCOVERY ({len(D60)} ASSETS, 542d, 12bp RT) ===", flush=True)
    c_rows, s_rows, y_rows = [], [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for cr, sr, yr in ex.map(_process_symbol, D60):
            c_rows.extend(cr); s_rows.extend(sr); y_rows.extend(yr)

    # ---- PART 1: Behavioral Physics Census ----
    cdf = pd.DataFrame(c_rows)
    print(f"\n=== PART 1: TIMEFRAME BEHAVIORAL CENSUS AT UNBREACHED 1D RAYS (N={len(cdf)}) ===")
    print(f"{'TF':<4} {'Kind':<4} | {'N':>6} {'Rej%':>5} | {'Rej Fade12h':>11} {'Brk Cont12h':>11} | {'Virgin Fade':>11} {'Repeat Fade':>11} | {'Clust Fade':>10} {'Fast Fade':>10}")
    for tf in ("15M", "30M", "1H", "4H"):
        for k in ("RES", "SUP"):
            g = cdf[(cdf["tf"] == tf) & (cdf["kind"] == k)]
            rej_g = g[g["rejected"] == 1]; brk_g = g[g["rejected"] == 0]
            vir_g = rej_g[rej_g["virgin"] == 1]; rep_g = rej_g[rej_g["virgin"] == 0]
            cl_g = rej_g[rej_g["cluster"] == 1]; fa_g = rej_g[rej_g["fast"] == 1]
            print(
                f"{tf:<4} {k:<4} | {len(g):>6} {g['rejected'].mean()*100:>4.1f}% | "
                f"{rej_g['fade_bp'].mean():>+8.1f}bp  {brk_g['brk_bp'].mean():>+8.1f}bp  | "
                f"{vir_g['fade_bp'].mean():>+8.1f}bp  {rep_g['fade_bp'].mean():>+8.1f}bp  | "
                f"{cl_g['fade_bp'].mean():>+7.1f}bp  {fa_g['fade_bp'].mean():>+7.1f}bp"
            )

    # ---- PART 2: M9 Synchronized Market-Wide Stophunt ----
    ydf = pd.DataFrame(y_rows)
    if len(ydf):
        cnt_map = ydf.groupby(["bar_ts", "side"])["sym"].transform("count")
        ydf["sync_n"] = cnt_map
        for min_sync, tag in [(5, "M9_SYNC5_STOPHUNT"), (1, "M9_ISO_RAY_TOUCH")]:
            sub = ydf[ydf["sync_n"] >= min_sync] if min_sync > 1 else ydf[ydf["sync_n"] <= 2]
            for r in sub.assign(tag=tag).to_dict("records"):
                s_rows.append(r)

    sdf = pd.DataFrame(s_rows)
    stats_out = []
    for (tag, side), g in sdf.groupby(["tag", "side"]):
        for rlbl, sub in [("ALL", g), ("BEAR", g[g["bear"] == 1]), ("BULL", g[g["bear"] == 0])]:
            if len(sub) < 25: continue
            v = sub["r"].to_numpy(float)
            iv = sub.loc[sub["oos"] == 0, "r"].to_numpy(float)
            ov = sub.loc[sub["oos"] == 1, "r"].to_numpy(float)
            pf = float(v[v > 0].sum() / max(1e-9, -v[v < 0].sum()))
            opf = float(ov[ov > 0].sum() / max(1e-9, -ov[ov < 0].sum())) if len(ov) else 0.0
            grp = sub.groupby("ts")["r"].mean().to_numpy(float)
            if len(grp) > 3 and grp.std(ddof=1) > 0:
                t_cl = float(grp.mean() / (grp.std(ddof=1) / math.sqrt(len(grp))))
                pval = float(2.0 * (1.0 - stats.t.cdf(abs(t_cl), df=len(grp) - 1)))
            else:
                t_cl, pval = 0.0, 1.0
            stats_out.append({
                "tag": tag, "side": side, "regime": rlbl, "n": int(len(v)),
                "wr": round(float((v > 0).mean() * 100.0), 1), "pf": round(pf, 2),
                "tot": round(float(v.sum()), 1), "is_r": round(float(iv.sum()), 1),
                "oos_r": round(float(ov.sum()), 1), "opf": round(opf, 2),
                "t_cl": round(t_cl, 2), "p": pval,
            })

    odf = pd.DataFrame(stats_out)
    odf["q_fdr"] = bh_fdr(odf["p"].to_numpy(float))
    odf = odf.sort_values(["pf", "tot"], ascending=[False, False]).reset_index(drop=True)

    print(f"\n=== PART 2: TOP SURVIVING OUT-OF-BOX SETUPS (M={len(odf)} hypotheses, BH-FDR) ===")
    top = odf[(odf["pf"] >= 1.15) & (odf["oos_r"] > 0) & (odf["is_r"] > 0)]
    for _, r in top.iterrows():
        print(f"  {r['tag']:<20} {r['side']:<5} {r['regime']:<4} N={r['n']:>4} WR={r['wr']:>4.1f}% PF={r['pf']:>4.2f} Tot={r['tot']:>+6.1f}R (IS={r['is_r']:>+5.1f} / OOS={r['oos_r']:>+5.1f}, OPF={r['opf']:>4.2f}) t={r['t_cl']:>+5.2f} q={r['q_fdr']:.4f}")

    print("\n=== FULL LONG SURVIVORS OR TOP BREAKOUTS (ANY PF >= 1.05) ===")
    lg = odf[((odf["side"] == "long") | (odf["tag"] == "M1_COIL_BREAKOUT")) & (odf["pf"] >= 1.05)]
    if len(lg):
        for _, r in lg.iterrows():
            print(f"  {r['tag']:<20} {r['side']:<5} {r['regime']:<4} N={r['n']:>4} WR={r['wr']:>4.1f}% PF={r['pf']:>4.2f} Tot={r['tot']:>+6.1f}R (IS={r['is_r']:>+5.1f} / OOS={r['oos_r']:>+5.1f}, OPF={r['opf']:>4.2f}) t={r['t_cl']:>+5.2f} q={r['q_fdr']:.4f}")
    else:
        print("  NONE (0 LONG / COIL_BREAKOUT slices reached PF >= 1.05)")

    OUT_JSON.write_text(json.dumps({"census_n": len(cdf), "results": odf.to_dict("records")}, indent=2), encoding="utf-8")
    print(f"\nSaved -> {OUT_JSON}")


if __name__ == "__main__":
    main()
