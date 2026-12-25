#!/usr/bin/env python3
"""Deep Red-Team Validation & Combined FX-Positioning + BOS Lab (Full 28/28 G8 Pairs).

Tests ONLY a small, pre-registered set of hypotheses derived from Stage 1
(zero blind grid mining!) on FULL 28 G8 pairs (2016-06..2026-12):
  1. Event triggers combining `D1` mean-reversion (`BB_Z20`, `RSI2_EXT`, `FADE_BRK20`)
     with `BOS` confirmation, `COT_AM_FADE` (slow real-money positioning),
     `COT_FLOW_FADE` (4w leveraged-funds crowding spike), and `CARRY`.
  2. Cross-sectional `G8` portfolio: `COT_AM_FADE` (r5/r10/r20, z52/z156),
     `CARRY + COT_AM_FADE`, `D1_COT_AM_FADE + RSI2/BB_BOS` hybrid, and **true
     no-leakage red-team**:
       - Extra +7d publication lag test on COT (must NOT collapse instantly)
       - 2x cost stress (2x MT5 spread + 1.4p RT comm)
       - 20-day calendar block bootstrap 95% CI (2,000 reps)
       - Year-by-year 2016..2026 breakdown
       - SHORT vs LONG separate
       - Pilot-11 vs UNSEEN-17 out-of-basket validation!
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from research.fx_edge_discovery import PILOT_11, _add_indicators
from research.fx_model_lab import (
    DATA_DIR,
    MAJORS,
    deflated_sharpe,
    hac_tstat,
    load_pair_data,
    load_pit_cot,
    load_pit_rates,
    score_trades,
)

OUT_JSON = DATA_DIR / "fx_validated_final.json"


def _block_boot_ci(vals: np.ndarray, block: int = 20, reps: int = 2000, seed: int = 42) -> tuple[float, float, float]:
    rng = np.random.default_rng(seed)
    n = len(vals)
    if n < block * 2:
        return (0.0, 0.0, 0.0)
    k = math.ceil(n / block)
    shs = np.empty(reps, dtype=np.float64)
    for b in range(reps):
        starts = rng.integers(0, n - block + 1, size=k)
        sample = np.concatenate([vals[s : s + block] for s in starts])[:n]
        sd = float(np.std(sample, ddof=1))
        shs[b] = (float(np.mean(sample)) / sd) * math.sqrt(252.0) if sd > 1e-12 else 0.0
    return (
        round(float(np.percentile(shs, 2.5)), 2),
        round(float(np.percentile(shs, 50.0)), 2),
        round(float(np.percentile(shs, 97.5)), 2),
    )


def _yearly_breakdown(idx_dt: pd.DatetimeIndex, vals: np.ndarray, is_r: bool = False) -> dict[str, float]:
    s = pd.Series(vals, index=idx_dt)
    out = {}
    for yr, g in s.groupby(s.index.year):
        if is_r:
            out[str(yr)] = round(float(g.sum()), 1)
        else:
            sd = float(g.std(ddof=1))
            out[str(yr)] = round((float(g.mean()) / sd) * math.sqrt(252.0), 2) if sd > 1e-12 else 0.0
    return out


def run_cs_variant(
    data_d1: list[dict[str, Any]],
    mode: str,
    rebal_days: int = 5,
    top_k: int = 4,
    cost_mult: float = 1.0,
    extra_cot_lag_days: int = 0,
    use_z156: bool = False,
    pair_filter: set[str] | None = None,
    carry_markup: float = 0.50,
    side_only: str = "BOTH",
    rsi_gate: bool = False,
) -> dict[str, Any]:
    closes, spreads, r_diffs, cam_m, cch_m, rsi_m, e200_m = {}, {}, {}, {}, {}, {}, {}
    shift_b = extra_cot_lag_days  # D1 approx 1 bar ≈ 1 trading day (use 5 for +1w!)
    for d in data_d1:
        sym = d["sym"]
        if pair_filter is not None and sym not in pair_filter:
            continue
        idx = pd.to_datetime(d["ts"], unit="s", utc=True).normalize()
        def _u(arr):
            s = pd.Series(arr, index=idx)
            return s[~s.index.duplicated(keep="last")]
        closes[sym] = _u(d["c"])
        spreads[sym] = _u((d["sp"] + d["comm_px"]) / d["c"])
        r_diffs[sym] = _u(d["r_diff"])
        cam_arr = d["cot_am_z52"] if not use_z156 else d["cot_am_z156"]
        cam_m[sym] = _u(cam_arr).shift(shift_b).fillna(0.0)
        cch_m[sym] = _u(d["cot_lev_chg4"]).shift(shift_b).fillna(0.0)
        rsi_m[sym] = _u(d["rsi2"])
        e200_m[sym] = _u((d["c"] - d["e200"]) / np.maximum(d["atr"], 1e-12))

    px = pd.DataFrame(closes).sort_index().ffill()
    sp = pd.DataFrame(spreads).reindex(px.index).ffill().fillna(0.0002)
    rd = pd.DataFrame(r_diffs).reindex(px.index).ffill().fillna(0.0)
    cam = pd.DataFrame(cam_m).reindex(px.index).ffill().fillna(0.0)
    cch = pd.DataFrame(cch_m).reindex(px.index).ffill().fillna(0.0)
    rs2 = pd.DataFrame(rsi_m).reindex(px.index).ffill().fillna(50.0)
    e2d = pd.DataFrame(e200_m).reindex(px.index).ffill().fillna(0.0)

    rets = px.pct_change().fillna(0.0)
    vol = rets.rolling(60, min_periods=20).std(ddof=1).replace(0, np.nan).ffill().fillna(0.006)
    r20 = px.pct_change(20).fillna(0.0)

    dates = px.index
    cols = list(px.columns)
    w_prev = np.zeros(len(cols), dtype=np.float64)
    daily_pnl = np.zeros(len(dates), dtype=np.float64)
    start_idx = max(260, int(dates.searchsorted(pd.Timestamp("2016-06-01", tz="UTC"))))

    def _zs(a: np.ndarray) -> np.ndarray:
        sd = float(np.std(a))
        return (a - float(np.mean(a))) / sd if sd > 1e-12 else np.zeros_like(a)

    for i in range(start_idx, len(dates) - 1):
        if (i - start_idx) % rebal_days == 0:
            v_i = vol.iloc[i].to_numpy(dtype=np.float64)
            cam_i = cam.iloc[i].to_numpy(dtype=np.float64)
            cch_i = cch.iloc[i].to_numpy(dtype=np.float64)
            rd_i = rd.iloc[i].to_numpy(dtype=np.float64)
            r20_i = r20.iloc[i].to_numpy(dtype=np.float64)
            rs_i = rs2.iloc[i].to_numpy(dtype=np.float64)
            e2_i = e2d.iloc[i].to_numpy(dtype=np.float64)

            if mode == "COT_AM_FADE":
                sc = -cam_i
            elif mode == "COT_AM_FADE_CARRY":
                sc = 0.65 * _zs(-cam_i) + 0.35 * _zs(rd_i)
            elif mode == "COT_AM_FADE_FLOW_FADE":
                sc = 0.65 * _zs(-cam_i) + 0.35 * _zs(-cch_i)
            elif mode == "COT_ALL_FADE_CARRY":
                sc = 0.50 * _zs(-cam_i) + 0.25 * _zs(-cch_i) + 0.25 * _zs(rd_i)
            elif mode == "COT_AM_FADE_SIGN":
                # Absolute cross-pair signal (doesn't force neutral book — lets us test SHORT/LONG separately!)
                sc = -cam_i
            elif mode == "COT_AM_FADE_REV20":
                sc = 0.60 * _zs(-cam_i) + 0.40 * _zs(-r20_i / np.maximum(v_i, 1e-4))
            else:
                sc = np.zeros(len(cols))

            w_new = np.zeros(len(cols), dtype=np.float64)
            if mode == "COT_AM_FADE_SIGN":
                for j in range(len(cols)):
                    if sc[j] >= 1.0:
                        if not rsi_gate or rs_i[j] <= 40.0:
                            w_new[j] = 1.0 / max(v_i[j], 1e-4)
                    elif sc[j] <= -1.0:
                        if not rsi_gate or rs_i[j] >= 60.0:
                            w_new[j] = -1.0 / max(v_i[j], 1e-4)
            else:
                order = np.argsort(sc)
                for j in order[-top_k:]:
                    if side_only in ("BOTH", "LONG"):
                        if not rsi_gate or rs_i[j] <= 45.0:
                            w_new[j] = 1.0 / max(v_i[j], 1e-4)
                for j in order[:top_k]:
                    if side_only in ("BOTH", "SHORT"):
                        if not rsi_gate or rs_i[j] >= 55.0:
                            w_new[j] = -1.0 / max(v_i[j], 1e-4)
            gross = np.sum(np.abs(w_new))
            if gross > 0:
                w_new /= gross
            turn = np.abs(w_new - w_prev)
            tcost = float(np.sum(turn * sp.iloc[i + 1].to_numpy(dtype=np.float64))) * cost_mult
            w_prev = w_new
        else:
            tcost = 0.0
        r_next = rets.iloc[i + 1].to_numpy(dtype=np.float64)
        carry_day = float(np.sum((w_prev * rd.iloc[i].to_numpy(dtype=np.float64) - np.abs(w_prev) * carry_markup) / 100.0 / 365.0))
        daily_pnl[i + 1] = float(np.sum(w_prev * r_next)) + carry_day - tcost

    pnl_s = pd.Series(daily_pnl[start_idx + 1:], index=dates[start_idx + 1:])
    vals = pnl_s.to_numpy(dtype=np.float64)
    sd = float(np.std(vals, ddof=1)) if len(vals) > 1 else 0.0
    sr_daily = float(np.mean(vals) / sd) if sd > 1e-12 else 0.0
    sh = sr_daily * math.sqrt(252.0)
    scale = 0.10 / (sd * math.sqrt(252.0)) if sd > 1e-12 else 1.0
    eq = np.cumsum(vals * scale) * 100.0
    mdd = float(np.max(np.maximum.accumulate(eq) - eq)) if len(eq) else 0.0
    is_dt = pd.Timestamp("2022-10-03", tz="UTC")
    val_dt = pd.Timestamp("2024-11-11", tz="UTC")

    def _sl(m):
        sub = vals[np.asarray(m)]
        if len(sub) < 10:
            return {"sh": 0.0, "ret": 0.0}
        sds = float(np.std(sub, ddof=1))
        return {"sh": round((float(np.mean(sub)) / sds) * math.sqrt(252.0), 2) if sds > 0 else 0.0,
                "ret": round(float(np.sum(sub * scale) * 100.0), 1)}

    ci = _block_boot_ci(vals)
    return {
        "name": f"{mode}_r{rebal_days}_k{top_k}" + ("_z156" if use_z156 else "") + ("_rsi" if rsi_gate else "") + (f"_{side_only}" if side_only != "BOTH" else "") + (f"_lag{extra_cot_lag_days}" if extra_cot_lag_days else ""),
        "sh": round(sh, 2), "sr_daily": sr_daily,
        "ret_10v": round(float(eq[-1]), 1) if len(eq) else 0.0,
        "mdd_10v": round(mdd, 1),
        "t_hac": round(hac_tstat(vals), 2),
        "ci95": ci,
        "is": _sl(pnl_s.index < is_dt),
        "val": _sl((pnl_s.index >= is_dt) & (pnl_s.index < val_dt)),
        "oos": _sl(pnl_s.index >= val_dt),
        "yearly": _yearly_breakdown(pnl_s.index, vals),
        "_daily_vals": vals,
        "_idx": pnl_s.index,
    }


def _add_am_z156(data: list[dict[str, Any]], cot: dict[str, pd.DataFrame]) -> None:
    from research.fx_model_lab import _lookup_series_pit
    for sym_k, df in cot.items():
        if "am_z156" not in df.columns:
            s = df["am_pct_oi"].astype(float)
            mu = s.rolling(156, min_periods=32).mean()
            sd = s.rolling(156, min_periods=32).std(ddof=1).replace(0, np.nan)
            df["am_z156"] = ((s - mu) / sd).fillna(0.0)
    for d in data:
        b, q, ts = d["base"], d["quote"], d["ts"]
        bz = _lookup_series_pit(ts, cot.get(b), "am_z156") if b != "USD" else np.zeros(len(ts))
        qz = _lookup_series_pit(ts, cot.get(q), "am_z156") if q != "USD" else np.zeros(len(ts))
        d["cot_am_z156"] = bz - qz


def run_event_combo(
    data: list[dict[str, Any]],
    name: str,
    sig: str,
    flt: str,
    exit_mode: str = "MEAN20",
    tp_r: float = 2.0,
    sl_atr: float = 1.8,
    bos: bool = True,
    wb: int = 4,
    cost_mult: float = 1.0,
    extra_cot_lag_days: int = 0,
    pair_filter: set[str] | None = None,
    max_hold: int = 20,
) -> dict[str, Any]:
    trades = []
    min_ts = int(pd.Timestamp("2016-06-01", tz="UTC").timestamp())
    is_e = int(pd.Timestamp("2022-10-03", tz="UTC").timestamp())
    va_e = int(pd.Timestamp("2024-11-11", tz="UTC").timestamp())
    carry_markup = 0.50

    for d in data:
        sym = d["sym"]
        if pair_filter is not None and sym not in pair_filter:
            continue
        ts, o, h, l, c, sp, atr = d["ts"], d["o"], d["h"], d["l"], d["c"], d["sp"], d["atr"]
        comm_px = d["comm_px"]
        z20, mu20, rsi2, e200 = d["z20"], d["mu20"], d["rsi2"], d["e200"]
        prh20, prl20 = d["prh20"], d["prl20"]
        cam = np.roll(d["cot_am_z52"], extra_cot_lag_days)
        cfl = np.roll(d["cot_lev_chg4"], extra_cot_lag_days)
        if extra_cot_lag_days > 0:
            cam[:extra_cot_lag_days] = 0.0
            cfl[:extra_cot_lag_days] = 0.0
        rd = d["r_diff"]
        pos = ws = wl = None
        start_i = max(260, int(np.searchsorted(ts, min_ts)))

        for i in range(start_i, len(c) - 1):
            if pos is not None:
                sd, ent, sl, tp, rk, ei = pos
                held = max(0.0, (ts[i] - ts[ei]) / 86400.0)
                cpy = ((sd * rd[ei] - carry_markup) / 100.0) * ent * (held / 365.0)
                ex_px = None
                if sd == -1:
                    if h[i] >= sl: ex_px = sl
                    elif tp is not None and l[i] <= tp: ex_px = tp
                    elif exit_mode == "MEAN20" and c[i] <= mu20[i]: ex_px = o[i + 1]
                    elif (i - ei) >= max_hold: ex_px = o[i + 1]
                    if ex_px is not None:
                        trades.append((ts[ei], ts[i], sym, -1, (ent - ex_px + cpy) / rk))
                        pos = None
                else:
                    if l[i] <= sl: ex_px = sl
                    elif tp is not None and h[i] >= tp: ex_px = tp
                    elif exit_mode == "MEAN20" and c[i] >= mu20[i]: ex_px = o[i + 1]
                    elif (i - ei) >= max_hold: ex_px = o[i + 1]
                    if ex_px is not None:
                        trades.append((ts[ei], ts[i], sym, 1, (ex_px - ent + cpy) / rk))
                        pos = None
            if pos is not None:
                continue

            def _ent(side: int, st_px: float | None = None):
                en0 = o[i + 1]
                cost = cost_mult * (sp[i + 1] + comm_px)
                if side == -1:
                    rsl = en0 + sl_atr * atr[i] if st_px is None else max(st_px + 0.15 * atr[i], en0 + sl_atr * atr[i])
                    rk = rsl - en0
                    if rk >= 2.0 * cost and rk <= 5.5 * atr[i] and math.isfinite(rk):
                        en = en0 - cost; rn = rsl - en
                        return (-1, en, rsl, (en0 - tp_r * rk) if exit_mode == "FIXED_R" else None, rn, i + 1)
                else:
                    rsl = en0 - sl_atr * atr[i] if st_px is None else min(st_px - 0.15 * atr[i], en0 - sl_atr * atr[i])
                    rk = en0 - rsl
                    if rk >= 2.0 * cost and rk <= 5.5 * atr[i] and math.isfinite(rk):
                        en = en0 + cost; rn = en - rsl
                        return (1, en, rsl, (en0 + tp_r * rk) if exit_mode == "FIXED_R" else None, rn, i + 1)
                return None

            done = False
            if bos:
                if ws is not None:
                    ex, lvl, sh = ws
                    if i > ex: ws = None
                    else:
                        sh = max(sh, h[i])
                        if c[i] < lvl:
                            pos = _ent(-1, sh); ws = None; done = pos is not None
                        else: ws = (ex, lvl, sh)
                if (not done) and wl is not None:
                    ex, lvl, sl_ = wl
                    if i > ex: wl = None
                    else:
                        sl_ = min(sl_, l[i])
                        if c[i] > lvl:
                            pos = _ent(1, sl_); wl = None; done = pos is not None
                        else: wl = (ex, lvl, sl_)
            if pos is not None or done:
                continue

            go_s = go_l = False
            if sig == "FADE_BRK20":
                go_s = math.isfinite(prh20[i]) and c[i] > prh20[i] and c[i - 1] <= prh20[i]
                go_l = math.isfinite(prl20[i]) and c[i] < prl20[i] and c[i - 1] >= prl20[i]
            elif sig == "BB_Z20":
                go_s = z20[i] >= 1.8
                go_l = z20[i] <= -1.8
            elif sig == "RSI2_EXT":
                go_s = rsi2[i] >= 90.0
                go_l = rsi2[i] <= 10.0

            if flt == "COT_AM_FADE":
                go_s = go_s and cam[i] >= 0.75
                go_l = go_l and cam[i] <= -0.75
            elif flt == "COT_FL_FADE":
                go_s = go_s and cfl[i] > 0.015
                go_l = go_l and cfl[i] < -0.015
            elif flt == "COT_AM_OR_FL":
                go_s = go_s and (cam[i] >= 1.0 or cfl[i] > 0.025)
                go_l = go_l and (cam[i] <= -1.0 or cfl[i] < -0.025)
            elif flt == "E200":
                go_s = go_s and c[i] < e200[i]
                go_l = go_l and c[i] > e200[i]
            elif flt == "E200_COT_AM":
                go_s = go_s and c[i] < e200[i] and cam[i] >= 0.25
                go_l = go_l and c[i] > e200[i] and cam[i] <= -0.25
            elif flt == "CARRY_COT_AM":
                go_s = go_s and rd[i] <= 0.0 and cam[i] >= 0.5
                go_l = go_l and rd[i] >= 0.0 and cam[i] <= -0.5

            if bos:
                if go_s and ws is None: ws = (i + wb, l[i], h[i])
                if go_l and wl is None: wl = (i + wb, h[i], l[i])
            else:
                if go_s: pos = _ent(-1, None)
                elif go_l: pos = _ent(1, None)

    res = score_trades(trades, is_e, va_e, name)
    if res.get("n", 0) > 0:
        res["ci95"] = _block_boot_ci(res["_daily_vals"])
        # Build date index for yearly R
        df_t = pd.DataFrame(trades, columns=["ent", "ext", "sym", "side", "r"])
        df_t["dt"] = pd.to_datetime(df_t["ext"], unit="s", utc=True)
        res["yearly"] = {str(y): round(float(g["r"].sum()), 1) for y, g in df_t.groupby(df_t["dt"].dt.year)}
    return res


def main() -> None:
    cot = load_pit_cot()
    rates = load_pit_rates()
    d_d1 = load_pair_data("D1", cot, rates)
    _add_indicators(d_d1)
    _add_am_z156(d_d1, cot)
    syms = sorted(d["sym"] for d in d_d1)
    unseen = set(syms) - PILOT_11
    print(f"=== FULL VALIDATION ON {len(d_d1)}/28 G8 PAIRS (UNSEEN={len(unseen)}) ===")

    cs_tests = [
        ("COT_AM_FADE", 5, 4, False, False),
        ("COT_AM_FADE", 10, 4, False, False),
        ("COT_AM_FADE", 20, 4, False, False),
        ("COT_AM_FADE", 5, 6, False, False),
        ("COT_AM_FADE", 10, 4, True, False),
        ("COT_AM_FADE_CARRY", 5, 4, False, False),
        ("COT_AM_FADE_CARRY", 10, 4, False, False),
        ("COT_AM_FADE_FLOW_FADE", 5, 4, False, False),
        ("COT_ALL_FADE_CARRY", 5, 4, False, False),
        ("COT_ALL_FADE_CARRY", 10, 4, False, False),
        ("COT_AM_FADE_SIGN", 5, 4, False, False),
        ("COT_AM_FADE_SIGN", 5, 4, False, True),
        ("COT_AM_FADE_REV20", 10, 4, False, False),
    ]
    cs_out = []
    print(f"\n{'CS Portfolio':30s} {'Ret%':>6s} {'MDD%':>5s} {'Sh':>6s} {'tHAC':>5s} {'CI95(Sh)':>15s} {'IS/VAL/OOS Sh':>20s}")
    for mode, reb, k, z156, rg in cs_tests:
        r = run_cs_variant(d_d1, mode, reb, k, use_z156=z156, rsi_gate=rg)
        cs_out.append(r)
        print(f"{r['name']:30s} {r['ret_10v']:+6.1f} {r['mdd_10v']:5.1f} {r['sh']:+6.2f} {r['t_hac']:+5.2f} [{r['ci95'][0]:+5.2f},{r['ci95'][2]:+5.2f}] {r['is']['sh']:+5.2f}/{r['val']['sh']:+5.2f}/{r['oos']['sh']:+5.2f}")

    # Event combo tests (with & without BOS + matched no-COT baselines!)
    ev_tests = [
        ("D1_FADE20_NOBOS_BASE",      "FADE_BRK20", "NONE",         "FIXED_R", 2.0, 1.5, False),
        ("D1_FADE20_NOBOS_COT_AM",    "FADE_BRK20", "COT_AM_FADE",  "FIXED_R", 2.0, 1.5, False),
        ("D1_FADE20_NOBOS_COT_FL",    "FADE_BRK20", "COT_FL_FADE",  "FIXED_R", 2.0, 1.5, False),
        ("D1_FADE20_NOBOS_COT_OR",    "FADE_BRK20", "COT_AM_OR_FL", "FIXED_R", 2.0, 1.5, False),
        ("D1_FADE20_BOS_BASE",        "FADE_BRK20", "NONE",         "MEAN20",  2.0, 1.8, True),
        ("D1_FADE20_BOS_COT_AM",      "FADE_BRK20", "COT_AM_FADE",  "MEAN20",  2.0, 1.8, True),
        ("D1_FADE20_BOS_COT_FL",      "FADE_BRK20", "COT_FL_FADE",  "MEAN20",  2.0, 1.8, True),
        ("D1_BB18_BOS_BASE",          "BB_Z20",     "NONE",         "MEAN20",  2.0, 1.8, True),
        ("D1_BB18_BOS_COT_AM",        "BB_Z20",     "COT_AM_FADE",  "MEAN20",  2.0, 1.8, True),
        ("D1_BB18_BOS_CAR_AM",        "BB_Z20",     "CARRY_COT_AM", "MEAN20",  2.0, 1.8, True),
        ("D1_BB18_NOBOS_COT_AM",      "BB_Z20",     "COT_AM_FADE",  "MEAN20",  2.0, 2.0, False),
        ("D1_RSI2_NOBOS_BASE",        "RSI2_EXT",   "NONE",         "MEAN20",  2.0, 2.0, False),
        ("D1_RSI2_NOBOS_E200",        "RSI2_EXT",   "E200",         "MEAN20",  2.0, 2.0, False),
        ("D1_RSI2_NOBOS_E200_AM",     "RSI2_EXT",   "E200_COT_AM",  "MEAN20",  2.0, 2.0, False),
        ("D1_RSI2_BOS_E200",          "RSI2_EXT",   "E200",         "MEAN20",  2.0, 1.8, True),
        ("D1_RSI2_BOS_E200_AM",       "RSI2_EXT",   "E200_COT_AM",  "MEAN20",  2.0, 1.8, True),
        ("D1_RSI2_BOS_COT_AM",        "RSI2_EXT",   "COT_AM_FADE",  "MEAN20",  2.0, 1.8, True),
    ]
    ev_out = []
    print(f"\n{'Event Combo (D1)':25s} {'N':>5s} {'WR%':>5s} {'SumR':>7s} {'PF':>5s} {'Sh':>6s} {'tHAC':>5s} {'CI95(Sh)':>15s} {'IS/VAL/OOS R':>21s} {'SH/LG R':>13s}")
    for args in ev_tests:
        r = run_event_combo(d_d1, *args)
        ev_out.append((args, r))
        if r.get("n", 0) > 0:
            print(f"{r['name']:25s} {r['n']:5d} {r['wr']:5.1f} {r['sumR']:+7.1f} {r['pf']:5.2f} {r['sh']:+6.2f} {r['t_hac']:+5.2f} [{r['ci95'][0]:+5.2f},{r['ci95'][2]:+5.2f}] {r['is']['sumR']:+6.1f}/{r['val']['sumR']:+6.1f}/{r['oos']['sumR']:+6.1f} {r['short']['sumR']:+6.1f}/{r['long']['sumR']:+6.1f}")

    # Cumulative trial count M across entire session (53 + 50 + 30 = 133)
    all_srs = [r["sr_daily"] for r in cs_out] + [r["sr_daily"] for _, r in ev_out if r.get("n", 0) > 20]
    M_cum = 103 + len(all_srs)
    sr_std = float(np.std(all_srs, ddof=1)) if len(all_srs) > 1 else 0.025
    print(f"\n=== RED-TEAM AUDIT ON TOP 3 CS + TOP 3 EVENT (M_cum={M_cum}, sr_std={sr_std:.4f}) ===")
    for r in sorted(cs_out, key=lambda x: x["sh"], reverse=True)[:3]:
        dsr = deflated_sharpe(r["_daily_vals"], M_cum, sr_std)
        # Re-run 2x cost, +5d extra COT lag, SHORT-only, LONG-only, UNSEEN-17!
        parts = r["name"].split("_r")
        mode_s = parts[0]
        reb_i = int(parts[1].split("_k")[0])
        k_i = int(parts[1].split("_k")[1].split("_")[0])
        z156_b = "_z156" in r["name"]
        rg_b = "_rsi" in r["name"]
        r2x = run_cs_variant(d_d1, mode_s, reb_i, k_i, cost_mult=2.0, use_z156=z156_b, rsi_gate=rg_b)
        rlag = run_cs_variant(d_d1, mode_s, reb_i, k_i, extra_cot_lag_days=5, use_z156=z156_b, rsi_gate=rg_b)
        rsh = run_cs_variant(d_d1, mode_s, reb_i, k_i, use_z156=z156_b, rsi_gate=rg_b, side_only="SHORT")
        rlg = run_cs_variant(d_d1, mode_s, reb_i, k_i, use_z156=z156_b, rsi_gate=rg_b, side_only="LONG")
        run = run_cs_variant(d_d1, mode_s, reb_i, k_i, use_z156=z156_b, rsi_gate=rg_b, pair_filter=unseen) if len(unseen) >= 8 else None
        print(f"\n[CS WINNER] {r['name']}: Sh={r['sh']:+.2f} t={r['t_hac']:+.2f} DSR={dsr:.3f} Ret={r['ret_10v']:+.1f}% MDD={r['mdd_10v']:.1f}%")
        print(f"  2x Cost   : Sh={r2x['sh']:+.2f} t={r2x['t_hac']:+.2f} Ret={r2x['ret_10v']:+.1f}% IS/VAL/OOS={r2x['is']['sh']:+.2f}/{r2x['val']['sh']:+.2f}/{r2x['oos']['sh']:+.2f}")
        print(f"  +5d Lag   : Sh={rlag['sh']:+.2f} t={rlag['t_hac']:+.2f} Ret={rlag['ret_10v']:+.1f}%")
        print(f"  SH / LG   : SHORT Sh={rsh['sh']:+.2f} ({rsh['ret_10v']:+.1f}%) | LONG Sh={rlg['sh']:+.2f} ({rlg['ret_10v']:+.1f}%)")
        if run:
            print(f"  UNSEEN-{len(unseen)} : Sh={run['sh']:+.2f} t={run['t_hac']:+.2f} IS/VAL/OOS={run['is']['sh']:+.2f}/{run['val']['sh']:+.2f}/{run['oos']['sh']:+.2f}")
        print(f"  Yearly Sh : {r['yearly']}")

    for args, r in sorted(ev_out, key=lambda x: x[1].get("sh", -99), reverse=True)[:4]:
        dsr = deflated_sharpe(r["_daily_vals"], M_cum, sr_std)
        r2x = run_event_combo(d_d1, *args, cost_mult=2.0)
        rlag = run_event_combo(d_d1, *args, extra_cot_lag_days=5)
        run = run_event_combo(d_d1, *args, pair_filter=unseen) if len(unseen) >= 8 else None
        print(f"\n[EV WINNER] {r['name']}: N={r['n']} WR={r['wr']}% SumR={r['sumR']:+.1f} PF={r['pf']} Sh={r['sh']:+.2f} t={r['t_hac']:+.2f} DSR={dsr:.3f}")
        print(f"  2x Cost   : SumR={r2x['sumR']:+.1f} PF={r2x['pf']} Sh={r2x['sh']:+.2f} t={r2x['t_hac']:+.2f} OOS={r2x['oos']['sumR']:+.1f}R")
        print(f"  +5d Lag   : SumR={rlag['sumR']:+.1f} Sh={rlag['sh']:+.2f} t={rlag['t_hac']:+.2f}")
        if run and run.get("n", 0) > 0:
            print(f"  UNSEEN-{len(unseen)} : N={run['n']} SumR={run['sumR']:+.1f} PF={run['pf']} Sh={run['sh']:+.2f} t={run['t_hac']:+.2f} OOS={run['oos']['sumR']:+.1f}R")
        print(f"  Yearly R  : {r['yearly']}")

    # Persist sanitized JSON
    def _clean(d): return {k: v for k, v in d.items() if not k.startswith("_")}
    OUT_JSON.write_text(json.dumps({
        "n_pairs": len(d_d1), "n_unseen": len(unseen), "M_cum": M_cum,
        "cs": [_clean(x) for x in cs_out],
        "ev": [_clean(r) for _, r in ev_out],
    }, indent=2), encoding="utf-8")
    print(f"\nSaved -> {OUT_JSON}")


if __name__ == "__main__":
    main()
