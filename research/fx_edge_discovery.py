#!/usr/bin/env python3
"""FX-Native Mean-Reversion, Fakeout-Sweep + BOS, and Institutional COT Fade Lab.

Strictly zero-lookahead, reusing verified PIT loaders from research.fx_model_lab.
Splits BOTH chronologically (IS < 2022-10, VAL 2022-10..2024-11, OOS >= 2024-11)
AND out-of-basket (first 11 pilot pairs AUD/CAD/CHF vs 17 UNSEEN pairs EUR/GBP/NZD/USD)!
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

from research.fx_model_lab import (
    DATA_DIR,
    MAJORS,
    deflated_sharpe,
    ema,
    hac_tstat,
    load_pair_data,
    load_pit_cot,
    load_pit_rates,
    score_trades,
)

PILOT_11 = {
    "AUDCAD", "AUDCHF", "AUDJPY", "AUDNZD", "AUDUSD",
    "CADCHF", "CADJPY", "CHFJPY", "EURAUD", "EURCAD", "EURCHF",
}
RANGE_CROSSES = {"AUDNZD", "AUDCAD", "CADCHF", "EURGBP", "EURCHF", "NZDCAD", "GBPCAD", "AUDCHF"}
OUT_JSON = DATA_DIR / "fx_edge_discovery_results.json"


def _add_indicators(data: list[dict[str, Any]]) -> None:
    for d in data:
        c = pd.Series(d["c"])
        h = pd.Series(d["h"])
        l = pd.Series(d["l"])
        # Rolling 20-bar Bollinger & Z-score (strictly using close at i)
        mu20 = c.rolling(20, min_periods=10).mean()
        sd20 = c.rolling(20, min_periods=10).std(ddof=1).replace(0, np.nan)
        d["z20"] = ((c - mu20) / sd20).fillna(0.0).to_numpy(dtype=np.float64)
        d["mu20"] = mu20.fillna(c).to_numpy(dtype=np.float64)
        mu50 = c.rolling(50, min_periods=20).mean()
        sd50 = c.rolling(50, min_periods=20).std(ddof=1).replace(0, np.nan)
        d["z50"] = ((c - mu50) / sd50).fillna(0.0).to_numpy(dtype=np.float64)
        d["mu50"] = mu50.fillna(c).to_numpy(dtype=np.float64)
        # RSI(14) Wilder-style
        diff = c.diff().fillna(0.0)
        up = diff.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
        dn = (-diff.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean().replace(0, np.nan)
        rsi = 100.0 - (100.0 / (1.0 + up / dn))
        d["rsi14"] = rsi.fillna(50.0).to_numpy(dtype=np.float64)
        # Connors RSI-2 (extreme short-term pullback!)
        up2 = diff.clip(lower=0.0).ewm(alpha=1.0 / 2.0, adjust=False).mean()
        dn2 = (-diff.clip(upper=0.0)).ewm(alpha=1.0 / 2.0, adjust=False).mean().replace(0, np.nan)
        d["rsi2"] = (100.0 - (100.0 / (1.0 + up2 / dn2))).fillna(50.0).to_numpy(dtype=np.float64)
        # 5-bar / 10-bar return in ATR units
        ret5 = (c - c.shift(5)) / np.maximum(d["atr"], 1e-12)
        d["ret5_atr"] = ret5.fillna(0.0).to_numpy(dtype=np.float64)
        # 20-bar channel prior high/low (already in d as prh20/prl20), add 10-bar & 40-bar
        d["prh10"] = h.rolling(10, min_periods=5).max().shift(1).to_numpy(dtype=np.float64)
        d["prl10"] = l.rolling(10, min_periods=5).min().shift(1).to_numpy(dtype=np.float64)
        d["prh40"] = h.rolling(40, min_periods=20).max().shift(1).to_numpy(dtype=np.float64)
        d["prl40"] = l.rolling(40, min_periods=20).min().shift(1).to_numpy(dtype=np.float64)
        # Causal ADX-lite (trend strength: |ema20 - ema60| / atr)
        d["trend_str"] = np.abs(ema(d["c"], 20) - ema(d["c"], 60)) / np.maximum(d["atr"], 1e-12)
        # COT Asset Mgr 156w Z-score
        d["cot_lev_chg4"] = d["cot_chg4"]
        # UTC hour & weekday
        dt_s = pd.to_datetime(d["ts"], unit="s", utc=True)
        d["dow"] = dt_s.dayofweek.to_numpy(dtype=np.int64)
        d["hr"] = dt_s.hour.to_numpy(dtype=np.int64)


def run_mr_strategy(
    data: list[dict[str, Any]],
    cfg: dict[str, Any],
    cost_mult: float = 1.0,
    is_end_ts: int = 0,
    val_end_ts: int = 0,
    pair_filter: set[str] | None = None,
) -> dict[str, Any]:
    sig = cfg["sig"]
    exit_mode = cfg.get("exit", "FIXED_R")  # FIXED_R | MEAN20 | MEAN50 | RSI_MID
    tp_r = float(cfg.get("tp_r", 1.5))
    sl_atr = float(cfg.get("sl_atr", 1.5))
    max_hold = int(cfg.get("max_hold", 20))
    use_bos = bool(cfg.get("bos", False))
    wb = int(cfg.get("wb", 3))
    flt = cfg.get("flt", "NONE")
    carry_markup = 0.50

    trades: list[tuple] = []
    min_ts = int(pd.Timestamp("2016-06-01", tz="UTC").timestamp())
    for d in data:
        sym = d["sym"]
        if pair_filter is not None and sym not in pair_filter:
            continue
        ts, o, h, l, c, sp, atr = d["ts"], d["o"], d["h"], d["l"], d["c"], d["sp"], d["atr"]
        comm_px = d["comm_px"]
        z20, z50, mu20, mu50 = d["z20"], d["z50"], d["mu20"], d["mu50"]
        rsi14, rsi2, r5a = d["rsi14"], d["rsi2"], d["ret5_atr"]
        prh20, prl20, prh40, prl40 = d["prh20"], d["prl20"], d["prh40"], d["prl40"]
        pwh, pwl, pmh, pml = d["pwh"], d["pwl"], d["pmh"], d["pml"]
        cot_am, cot_lev, cot_chg, rd = d["cot_am_z52"], d["cot_z52"], d["cot_lev_chg4"], d["r_diff"]
        tstr, e200, dow, hr = d["trend_str"], d["e200"], d["dow"], d["hr"]

        pos = ws = wl = None
        start_i = max(260, int(np.searchsorted(ts, min_ts)))
        for i in range(start_i, len(c) - 1):
            if pos is not None:
                sd, ent, sl, tp, rk, ei = pos
                held_days = max(0.0, (ts[i] - ts[ei]) / 86400.0)
                carry_px = ((sd * rd[ei] - carry_markup) / 100.0) * ent * (held_days / 365.0)
                exit_px = None
                if sd == -1:
                    if h[i] >= sl:
                        exit_px = sl
                    elif tp is not None and l[i] <= tp:
                        exit_px = tp
                    elif exit_mode == "MEAN20" and c[i] <= mu20[i]:
                        exit_px = o[i + 1]
                    elif exit_mode == "MEAN50" and c[i] <= mu50[i]:
                        exit_px = o[i + 1]
                    elif exit_mode == "RSI_MID" and rsi14[i] <= 48.0:
                        exit_px = o[i + 1]
                    elif (i - ei) >= max_hold:
                        exit_px = o[i + 1]
                    if exit_px is not None:
                        trades.append((ts[ei], ts[i], sym, -1, (ent - exit_px + carry_px) / rk))
                        pos = None
                else:
                    if l[i] <= sl:
                        exit_px = sl
                    elif tp is not None and h[i] >= tp:
                        exit_px = tp
                    elif exit_mode == "MEAN20" and c[i] >= mu20[i]:
                        exit_px = o[i + 1]
                    elif exit_mode == "MEAN50" and c[i] >= mu50[i]:
                        exit_px = o[i + 1]
                    elif exit_mode == "RSI_MID" and rsi14[i] >= 52.0:
                        exit_px = o[i + 1]
                    elif (i - ei) >= max_hold:
                        exit_px = o[i + 1]
                    if exit_px is not None:
                        trades.append((ts[ei], ts[i], sym, 1, (exit_px - ent + carry_px) / rk))
                        pos = None
            if pos is not None:
                continue

            def _enter(side: int, st_px: float | None = None):
                ent = o[i + 1]
                cost = cost_mult * (sp[i + 1] + comm_px)
                if side == -1:
                    rsl = ent + sl_atr * atr[i] if st_px is None else max(st_px + 0.15 * atr[i], ent + sl_atr * atr[i])
                    rk = rsl - ent
                    if rk >= 2.0 * cost and rk <= 5.5 * atr[i] and math.isfinite(rk):
                        en = ent - cost
                        rn = rsl - en
                        tp_px = (ent - tp_r * rk) if exit_mode == "FIXED_R" else None
                        return (-1, en, rsl, tp_px, rn, i + 1)
                else:
                    rsl = ent - sl_atr * atr[i] if st_px is None else min(st_px - 0.15 * atr[i], ent - sl_atr * atr[i])
                    rk = ent - rsl
                    if rk >= 2.0 * cost and rk <= 5.5 * atr[i] and math.isfinite(rk):
                        en = ent + cost
                        rn = en - rsl
                        tp_px = (ent + tp_r * rk) if exit_mode == "FIXED_R" else None
                        return (1, en, rsl, tp_px, rn, i + 1)
                return None

            entered = False
            if use_bos:
                if ws is not None:
                    ex, bos, sh = ws
                    if i > ex:
                        ws = None
                    else:
                        sh = max(sh, h[i])
                        if c[i] < bos:
                            pos = _enter(-1, sh)
                            ws = None
                            entered = pos is not None
                        else:
                            ws = (ex, bos, sh)
                if (not entered) and wl is not None:
                    ex, bos, sl_ = wl
                    if i > ex:
                        wl = None
                    else:
                        sl_ = min(sl_, l[i])
                        if c[i] > bos:
                            pos = _enter(1, sl_)
                            wl = None
                            entered = pos is not None
                        else:
                            wl = (ex, bos, sl_)
            if pos is not None or entered:
                continue

            go_s = go_l = False
            if sig == "FADE_BRK20":
                # INVERSE of D1_BRK20_CH3_BASE (which got t=-3.60 on D1 and t=-4.27 on H4!)
                go_s = math.isfinite(prh20[i]) and c[i] > prh20[i] and c[i - 1] <= prh20[i]
                go_l = math.isfinite(prl20[i]) and c[i] < prl20[i] and c[i - 1] >= prl20[i]
            elif sig == "FADE_BRK40":
                go_s = math.isfinite(prh40[i]) and c[i] > prh40[i] and c[i - 1] <= prh40[i]
                go_l = math.isfinite(prl40[i]) and c[i] < prl40[i] and c[i - 1] >= prl40[i]
            elif sig == "FADE_PW_BRK":
                go_s = math.isfinite(pwh[i]) and c[i] > pwh[i] and c[i - 1] <= pwh[i]
                go_l = math.isfinite(pwl[i]) and c[i] < pwl[i] and c[i - 1] >= pwl[i]
            elif sig == "FADE_PM_BRK":
                go_s = math.isfinite(pmh[i]) and c[i] > pmh[i] and c[i - 1] <= pmh[i]
                go_l = math.isfinite(pml[i]) and c[i] < pml[i] and c[i - 1] >= pml[i]
            elif sig == "BB_Z20":
                zthr = float(cfg.get("z_thr", 2.0))
                go_s = z20[i] >= zthr
                go_l = z20[i] <= -zthr
            elif sig == "BB_Z50":
                zthr = float(cfg.get("z_thr", 2.0))
                go_s = z50[i] >= zthr
                go_l = z50[i] <= -zthr
            elif sig == "RSI14_EXT":
                go_s = rsi14[i] >= 70.0
                go_l = rsi14[i] <= 30.0
            elif sig == "RSI2_EXT":
                go_s = rsi2[i] >= 92.0
                go_l = rsi2[i] <= 8.0
            elif sig == "RET5_EXT":
                go_s = r5a[i] >= 2.2
                go_l = r5a[i] <= -2.2
            elif sig == "TURNAROUND_TUE":
                # Classic FX/Index mean-reversion into week start
                go_l = dow[i] == 0 and c[i] < o[i] and rsi2[i] <= 20.0
                go_s = dow[i] == 0 and c[i] > o[i] and rsi2[i] >= 80.0
            elif sig == "SWEEP20_REJ":
                go_s = math.isfinite(prh20[i]) and h[i] > prh20[i] and c[i] < prh20[i]
                go_l = math.isfinite(prl20[i]) and l[i] < prl20[i] and c[i] > prl20[i]

            if flt == "RANGE_ONLY":
                ok = tstr[i] < 1.2
                go_s, go_l = go_s and ok, go_l and ok
            elif flt == "CARRY":
                go_s = go_s and rd[i] <= -0.25
                go_l = go_l and rd[i] >= 0.25
            elif flt == "COT_AM_FADE":
                go_s = go_s and cot_am[i] >= 0.75
                go_l = go_l and cot_am[i] <= -0.75
            elif flt == "COT_FLOW_FADE":
                go_s = go_s and cot_chg[i] > 0.015
                go_l = go_l and cot_chg[i] < -0.015
            elif flt == "WITH_E200":
                go_s = go_s and c[i] < e200[i]
                go_l = go_l and c[i] > e200[i]
            elif flt == "LDN_NY":
                ok = 7 <= hr[i] <= 16
                go_s, go_l = go_s and ok, go_l and ok

            if use_bos:
                if go_s and ws is None:
                    ws = (i + wb, l[i], h[i])
                if go_l and wl is None:
                    wl = (i + wb, h[i], l[i])
            else:
                if go_s:
                    pos = _enter(-1, None)
                elif go_l:
                    pos = _enter(1, None)

    return score_trades(trades, is_end_ts, val_end_ts, cfg["name"])


def run_cs_mr_portfolio(
    data_d1: list[dict[str, Any]],
    factor: str,
    rebal_days: int = 5,
    top_k: int = 4,
    cost_mult: float = 1.0,
    is_end_ts: int = 0,
    val_end_ts: int = 0,
) -> dict[str, Any]:
    closes, spreads, r_diffs, cots_am, cots_chg, cots_lev = {}, {}, {}, {}, {}, {}
    for d in data_d1:
        idx = pd.to_datetime(d["ts"], unit="s", utc=True).normalize()
        def _u(arr):
            s = pd.Series(arr, index=idx)
            return s[~s.index.duplicated(keep="last")]
        closes[d["sym"]] = _u(d["c"])
        spreads[d["sym"]] = _u((d["sp"] + d["comm_px"]) / d["c"])
        r_diffs[d["sym"]] = _u(d["r_diff"])
        cots_am[d["sym"]] = _u(d["cot_am_z52"])
        cots_chg[d["sym"]] = _u(d["cot_chg4"])
        cots_lev[d["sym"]] = _u(d["cot_z52"])

    px = pd.DataFrame(closes).sort_index().ffill()
    sp = pd.DataFrame(spreads).reindex(px.index).ffill().fillna(0.0002)
    rd = pd.DataFrame(r_diffs).reindex(px.index).ffill().fillna(0.0)
    cam = pd.DataFrame(cots_am).reindex(px.index).ffill().fillna(0.0)
    cch = pd.DataFrame(cots_chg).reindex(px.index).ffill().fillna(0.0)
    clv = pd.DataFrame(cots_lev).reindex(px.index).ffill().fillna(0.0)

    rets = px.pct_change().fillna(0.0)
    vol = rets.rolling(60, min_periods=20).std(ddof=1).replace(0, np.nan).ffill().fillna(0.006)
    r5 = px.pct_change(5).fillna(0.0)
    r20 = px.pct_change(20).fillna(0.0)
    r60 = px.pct_change(60).fillna(0.0)
    r120 = px.pct_change(120).fillna(0.0)
    # 3-year FX value proxy (Asness/Moskowitz PPP-lite: -3Y cumulative return!)
    val3y = -px.pct_change(min(756, max(120, len(px) // 3))).fillna(0.0)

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
            if factor == "STREV_5D":
                sc = -r5.iloc[i].to_numpy() / np.maximum(v_i, 1e-4)
            elif factor == "STREV_20D":
                sc = -r20.iloc[i].to_numpy() / np.maximum(v_i, 1e-4)
            elif factor == "REV_60D":
                sc = -r60.iloc[i].to_numpy() / np.maximum(v_i, 1e-4)
            elif factor == "REV_120D":
                sc = -r120.iloc[i].to_numpy() / np.maximum(v_i, 1e-4)
            elif factor == "VALUE_3Y":
                sc = val3y.iloc[i].to_numpy() / np.maximum(v_i, 1e-4)
            elif factor == "COT_AM_FADE":
                sc = -cam.iloc[i].to_numpy()
            elif factor == "COT_LEV_FLOW_FADE":
                sc = -cch.iloc[i].to_numpy()
            elif factor == "CARRY_PLUS_COT_AM_FADE":
                sc = 0.5 * _zs(rd.iloc[i].to_numpy()) + 0.5 * _zs(-cam.iloc[i].to_numpy())
            elif factor == "REV20_PLUS_COT_AM_FADE":
                sc = 0.5 * _zs(-r20.iloc[i].to_numpy() / np.maximum(v_i, 1e-4)) + 0.5 * _zs(-cam.iloc[i].to_numpy())
            elif factor == "VALUE_CARRY_AM_FADE":
                sc = 0.35 * _zs(val3y.iloc[i].to_numpy()) + 0.30 * _zs(rd.iloc[i].to_numpy()) + 0.35 * _zs(-cam.iloc[i].to_numpy())
            else:
                sc = np.zeros(len(cols))

            order = np.argsort(sc)
            w_new = np.zeros(len(cols), dtype=np.float64)
            for idx_l in order[-top_k:]:
                w_new[idx_l] = 1.0 / max(v_i[idx_l], 1e-4)
            for idx_s in order[:top_k]:
                w_new[idx_s] = -1.0 / max(v_i[idx_s], 1e-4)
            gross = np.sum(np.abs(w_new))
            if gross > 0:
                w_new /= gross
            turn = np.abs(w_new - w_prev)
            tcost = float(np.sum(turn * sp.iloc[i + 1].to_numpy(dtype=np.float64))) * cost_mult
            w_prev = w_new
        else:
            tcost = 0.0
        r_next = rets.iloc[i + 1].to_numpy(dtype=np.float64)
        carry_day = float(np.sum((w_prev * rd.iloc[i].to_numpy(dtype=np.float64) - np.abs(w_prev) * 0.50) / 100.0 / 365.0))
        daily_pnl[i + 1] = float(np.sum(w_prev * r_next)) + carry_day - tcost

    pnl_s = pd.Series(daily_pnl[start_idx + 1:], index=dates[start_idx + 1:])
    vals = pnl_s.to_numpy(dtype=np.float64)
    sd = float(np.std(vals, ddof=1)) if len(vals) > 1 else 0.0
    sr_daily = float(np.mean(vals) / sd) if sd > 1e-12 else 0.0
    sh = sr_daily * math.sqrt(252.0)
    scale = 0.10 / (sd * math.sqrt(252.0)) if sd > 1e-12 else 1.0
    eq = np.cumsum(vals * scale) * 100.0
    mdd = float(np.max(np.maximum.accumulate(eq) - eq)) if len(eq) else 0.0
    is_dt = pd.to_datetime(is_end_ts, unit="s", utc=True)
    val_dt = pd.to_datetime(val_end_ts, unit="s", utc=True)

    def _sl(m):
        sub = vals[np.asarray(m)]
        if len(sub) < 10:
            return {"sh": 0.0, "ret": 0.0}
        sds = float(np.std(sub, ddof=1))
        return {"sh": round((float(np.mean(sub)) / sds) * math.sqrt(252.0), 2) if sds > 0 else 0.0,
                "ret": round(float(np.sum(sub * scale) * 100.0), 1)}

    return {
        "name": f"CS_{factor}_r{rebal_days}_k{top_k}",
        "sh": round(sh, 2), "sr_daily": sr_daily,
        "ret_10v": round(float(eq[-1]), 1) if len(eq) else 0.0,
        "mdd_10v": round(mdd, 1),
        "t_hac": round(hac_tstat(vals), 2),
        "is": _sl(pnl_s.index < is_dt),
        "val": _sl((pnl_s.index >= is_dt) & (pnl_s.index < val_dt)),
        "oos": _sl(pnl_s.index >= val_dt),
        "_daily_vals": vals,
    }


def main() -> None:
    cot = load_pit_cot()
    rates = load_pit_rates()
    print(f"PIT COT={len(cot)} ccys | PIT Rates={len(rates)} ccys")
    d_d1 = load_pair_data("D1", cot, rates)
    d_h4 = load_pair_data("H4", cot, rates)
    _add_indicators(d_d1)
    _add_indicators(d_h4)
    all_syms = sorted(d["sym"] for d in d_d1)
    unseen_syms = set(all_syms) - PILOT_11
    print(f"Loaded D1={len(d_d1)} pairs ({all_syms[0]}..{all_syms[-1]}), H4={len(d_h4)} pairs, unseen={len(unseen_syms)}")

    min_ts = int(pd.Timestamp("2016-06-01", tz="UTC").timestamp())
    t_d1 = d_d1[0]["ts"][d_d1[0]["ts"] >= min_ts]
    is_e_d1 = int(t_d1[int(len(t_d1) * 0.60)])
    va_e_d1 = int(t_d1[int(len(t_d1) * 0.80)])
    t_h4 = d_h4[0]["ts"][d_h4[0]["ts"] >= min_ts]
    is_e_h4 = int(t_h4[int(len(t_h4) * 0.60)])
    va_e_h4 = int(t_h4[int(len(t_h4) * 0.80)])
    print(f"D1 splits: IS<{pd.to_datetime(is_e_d1,unit='s',utc=True).strftime('%Y-%m-%d')} | VAL<{pd.to_datetime(va_e_d1,unit='s',utc=True).strftime('%Y-%m-%d')} | OOS>=that")

    ev_cfgs: list[tuple[str, dict[str, Any]]] = [
        # --- D1 MEAN-REVERSION & FAKEOUT-SWEEP ---
        ("D1", dict(name="D1_FADE_BRK20_2R",         sig="FADE_BRK20", exit="FIXED_R", tp_r=2.0, sl_atr=1.5, max_hold=25)),
        ("D1", dict(name="D1_FADE_BRK20_M20",        sig="FADE_BRK20", exit="MEAN20", sl_atr=1.8, max_hold=25)),
        ("D1", dict(name="D1_FADE_BRK20_BOS_2R",     sig="FADE_BRK20", exit="FIXED_R", tp_r=2.0, sl_atr=1.5, bos=True, max_hold=25)),
        ("D1", dict(name="D1_FADE_BRK20_COT_AM",     sig="FADE_BRK20", exit="FIXED_R", tp_r=2.0, sl_atr=1.5, flt="COT_AM_FADE", max_hold=25)),
        ("D1", dict(name="D1_FADE_BRK20_COT_FL",     sig="FADE_BRK20", exit="FIXED_R", tp_r=2.0, sl_atr=1.5, flt="COT_FLOW_FADE", max_hold=25)),
        ("D1", dict(name="D1_FADE_BRK20_RNG",        sig="FADE_BRK20", exit="MEAN20", sl_atr=1.8, flt="RANGE_ONLY", max_hold=25)),
        ("D1", dict(name="D1_FADE_BRK40_M20",        sig="FADE_BRK40", exit="MEAN20", sl_atr=1.8, max_hold=25)),
        ("D1", dict(name="D1_FADE_PW_BRK_M20",       sig="FADE_PW_BRK", exit="MEAN20", sl_atr=1.8, max_hold=20)),
        ("D1", dict(name="D1_FADE_PM_BRK_M20",       sig="FADE_PM_BRK", exit="MEAN20", sl_atr=1.8, max_hold=25)),
        ("D1", dict(name="D1_BB_Z20_M20",            sig="BB_Z20", z_thr=2.0, exit="MEAN20", sl_atr=2.0, max_hold=20)),
        ("D1", dict(name="D1_BB_Z20_2R",             sig="BB_Z20", z_thr=2.0, exit="FIXED_R", tp_r=1.5, sl_atr=1.5, max_hold=20)),
        ("D1", dict(name="D1_BB_Z20_BOS_M20",        sig="BB_Z20", z_thr=2.0, exit="MEAN20", sl_atr=1.8, bos=True, max_hold=20)),
        ("D1", dict(name="D1_BB_Z20_COT_AM",         sig="BB_Z20", z_thr=1.8, exit="MEAN20", sl_atr=2.0, flt="COT_AM_FADE", max_hold=20)),
        ("D1", dict(name="D1_BB_Z50_M50",            sig="BB_Z50", z_thr=2.0, exit="MEAN50", sl_atr=2.5, max_hold=35)),
        ("D1", dict(name="D1_RSI14_EXT_M20",         sig="RSI14_EXT", exit="MEAN20", sl_atr=2.0, max_hold=20)),
        ("D1", dict(name="D1_RSI2_EXT_M20",          sig="RSI2_EXT", exit="MEAN20", sl_atr=2.0, max_hold=12)),
        ("D1", dict(name="D1_RSI2_EXT_E200",         sig="RSI2_EXT", exit="MEAN20", sl_atr=2.0, flt="WITH_E200", max_hold=12)),
        ("D1", dict(name="D1_RET5_EXT_M20",          sig="RET5_EXT", exit="MEAN20", sl_atr=2.0, max_hold=15)),
        ("D1", dict(name="D1_RET5_EXT_BOS_2R",       sig="RET5_EXT", exit="FIXED_R", tp_r=1.5, sl_atr=1.5, bos=True, max_hold=15)),
        ("D1", dict(name="D1_SWP20_REJ_M20",         sig="SWEEP20_REJ", exit="MEAN20", sl_atr=1.8, max_hold=20)),
        ("D1", dict(name="D1_TURNAROUND_TUE",        sig="TURNAROUND_TUE", exit="MEAN20", sl_atr=1.8, max_hold=10)),
        # --- H4 MEAN-REVERSION & FAKEOUT-SWEEP + BOS ---
        ("H4", dict(name="H4_FADE_BRK20_M20",        sig="FADE_BRK20", exit="MEAN20", sl_atr=1.8, max_hold=30)),
        ("H4", dict(name="H4_FADE_BRK20_2R",         sig="FADE_BRK20", exit="FIXED_R", tp_r=2.0, sl_atr=1.5, max_hold=30)),
        ("H4", dict(name="H4_FADE_BRK20_BOS_M20",    sig="FADE_BRK20", exit="MEAN20", sl_atr=1.8, bos=True, max_hold=30)),
        ("H4", dict(name="H4_FADE_BRK20_BOS_2R",     sig="FADE_BRK20", exit="FIXED_R", tp_r=2.0, sl_atr=1.5, bos=True, max_hold=30)),
        ("H4", dict(name="H4_FADE_BRK20_COT_AM",     sig="FADE_BRK20", exit="MEAN20", sl_atr=1.8, flt="COT_AM_FADE", max_hold=30)),
        ("H4", dict(name="H4_FADE_BRK40_M20",        sig="FADE_BRK40", exit="MEAN20", sl_atr=1.8, max_hold=36)),
        ("H4", dict(name="H4_BB_Z20_M20",            sig="BB_Z20", z_thr=2.0, exit="MEAN20", sl_atr=2.0, max_hold=24)),
        ("H4", dict(name="H4_BB_Z20_22_M20",         sig="BB_Z20", z_thr=2.2, exit="MEAN20", sl_atr=2.0, max_hold=24)),
        ("H4", dict(name="H4_BB_Z20_BOS_M20",        sig="BB_Z20", z_thr=2.0, exit="MEAN20", sl_atr=1.8, bos=True, max_hold=24)),
        ("H4", dict(name="H4_BB_Z20_COT_AM",         sig="BB_Z20", z_thr=2.0, exit="MEAN20", sl_atr=2.0, flt="COT_AM_FADE", max_hold=24)),
        ("H4", dict(name="H4_BB_Z50_M50",            sig="BB_Z50", z_thr=2.0, exit="MEAN50", sl_atr=2.5, max_hold=48)),
        ("H4", dict(name="H4_RSI14_EXT_M20",         sig="RSI14_EXT", exit="MEAN20", sl_atr=2.0, max_hold=24)),
        ("H4", dict(name="H4_RSI2_EXT_M20",          sig="RSI2_EXT", exit="MEAN20", sl_atr=2.0, max_hold=18)),
        ("H4", dict(name="H4_RSI2_EXT_COT_AM",       sig="RSI2_EXT", exit="MEAN20", sl_atr=2.0, flt="COT_AM_FADE", max_hold=18)),
        ("H4", dict(name="H4_RET5_EXT_M20",          sig="RET5_EXT", exit="MEAN20", sl_atr=2.0, max_hold=24)),
        ("H4", dict(name="H4_RET5_EXT_BOS_2R",       sig="RET5_EXT", exit="FIXED_R", tp_r=1.5, sl_atr=1.5, bos=True, max_hold=24)),
        ("H4", dict(name="H4_FADE_BRK20_CROSS",      sig="FADE_BRK20", exit="MEAN20", sl_atr=1.8, max_hold=30, _pf="RANGE")),
        ("H4", dict(name="H4_BB_Z20_CROSS",          sig="BB_Z20", z_thr=2.0, exit="MEAN20", sl_atr=2.0, max_hold=24, _pf="RANGE")),
        ("H4", dict(name="H4_RSI2_EXT_CROSS",        sig="RSI2_EXT", exit="MEAN20", sl_atr=2.0, max_hold=18, _pf="RANGE")),
    ]

    cs_cfgs = [
        ("STREV_5D", 5, 4), ("STREV_20D", 5, 4), ("REV_60D", 10, 4), ("REV_120D", 10, 4),
        ("VALUE_3Y", 20, 4), ("COT_AM_FADE", 5, 4), ("COT_LEV_FLOW_FADE", 5, 4),
        ("CARRY_PLUS_COT_AM_FADE", 5, 4), ("REV20_PLUS_COT_AM_FADE", 5, 4),
        ("VALUE_CARRY_AM_FADE", 10, 4),
    ]

    ev_res = []
    for tf, cfg in ev_cfgs:
        ds = d_d1 if tf == "D1" else d_h4
        ie, ve = (is_e_d1, va_e_d1) if tf == "D1" else (is_e_h4, va_e_h4)
        pf = RANGE_CROSSES if cfg.get("_pf") == "RANGE" else None
        ev_res.append((tf, cfg, run_mr_strategy(ds, cfg, cost_mult=1.0, is_end_ts=ie, val_end_ts=ve, pair_filter=pf)))

    cs_res = [run_cs_mr_portfolio(d_d1, f, r, k, cost_mult=1.0, is_end_ts=is_e_d1, val_end_ts=va_e_d1) for f, r, k in cs_cfgs]

    all_srs = [r["sr_daily"] for _, _, r in ev_res if r.get("n", 0) > 20] + [r["sr_daily"] for r in cs_res]
    M = len(all_srs) + 53  # Include prior fx_model_lab.py trials honestly!
    sr_std = float(np.std(all_srs, ddof=1)) if len(all_srs) > 1 else 0.03

    print(f"\n=== FX MEAN-REVERSION & FAKEOUT-BOS (M_cum={M}, sr_std={sr_std:.4f}) ===")
    print(f"{'Name':24s} {'N':>5s} {'WR%':>5s} {'SumR':>7s} {'PF':>5s} {'Sh':>6s} {'tHAC':>5s} {'DSR':>5s} {'IS/VAL/OOS R':>22s} {'SH/LG R':>14s}")
    ev_sorted = sorted(ev_res, key=lambda x: x[2].get("sh", -99), reverse=True)
    saved_ev = []
    for tf, cfg, r in ev_sorted:
        if r.get("n", 0) == 0:
            continue
        dsr = deflated_sharpe(r["_daily_vals"], M, sr_std)
        r["dsr"] = round(dsr, 3)
        print(
            f"{r['name']:24s} {r['n']:5d} {r['wr']:5.1f} {r['sumR']:+7.1f} {r['pf']:5.2f} "
            f"{r['sh']:+6.2f} {r['t_hac']:+5.2f} {dsr:5.3f} "
            f"{r['is']['sumR']:+6.1f}/{r['val']['sumR']:+6.1f}/{r['oos']['sumR']:+6.1f} "
            f"{r['short']['sumR']:+6.1f}/{r['long']['sumR']:+6.1f}"
        )
        rc = {k: v for k, v in r.items() if k != "_daily_vals"}
        rc["tf"] = tf
        saved_ev.append(rc)

    print("\n=== CROSS-SECTIONAL MR / VALUE / COT-FADE PORTFOLIOS (10% vol, net cost+carry) ===")
    print(f"{'Name':30s} {'Ret%':>6s} {'MDD%':>5s} {'Sh':>6s} {'tHAC':>5s} {'DSR':>5s} {'IS/VAL/OOS Sh':>20s}")
    saved_cs = []
    for r in sorted(cs_res, key=lambda x: x["sh"], reverse=True):
        dsr = deflated_sharpe(r["_daily_vals"], M, sr_std)
        r["dsr"] = round(dsr, 3)
        print(
            f"{r['name']:30s} {r['ret_10v']:+6.1f} {r['mdd_10v']:5.1f} "
            f"{r['sh']:+6.2f} {r['t_hac']:+5.2f} {dsr:5.3f} "
            f"{r['is']['sh']:+5.2f}/{r['val']['sh']:+5.2f}/{r['oos']['sh']:+5.2f}"
        )
        saved_cs.append({k: v for k, v in r.items() if k != "_daily_vals"})

    # 2x cost stress + UNSEEN-PAIR check on TOP 8 event strategies!
    print("\n=== 2x COST STRESS & OUT-OF-BASKET (UNSEEN PAIRS) ON TOP 8 EVENT STRATEGIES ===")
    for tf, cfg, r in ev_sorted[:8]:
        ds = d_d1 if tf == "D1" else d_h4
        ie, ve = (is_e_d1, va_e_d1) if tf == "D1" else (is_e_h4, va_e_h4)
        pf = RANGE_CROSSES if cfg.get("_pf") == "RANGE" else None
        r2 = run_mr_strategy(ds, cfg, cost_mult=2.0, is_end_ts=ie, val_end_ts=ve, pair_filter=pf)
        line = f"  {r2['name']:24s} 2x: N={r2['n']:4d} SumR={r2['sumR']:+6.1f} PF={r2['pf']:.2f} Sh={r2['sh']:+.2f} t={r2['t_hac']:+.2f} OOS={r2['oos']['sumR']:+.1f}R"
        if unseen_syms:
            pf_u = (unseen_syms & RANGE_CROSSES) if cfg.get("_pf") == "RANGE" else unseen_syms
            if pf_u:
                ru = run_mr_strategy(ds, cfg, cost_mult=1.0, is_end_ts=ie, val_end_ts=ve, pair_filter=pf_u)
                if ru.get("n", 0) > 0:
                    line += f" | UNSEEN({len(pf_u)}p): N={ru['n']} SumR={ru['sumR']:+.1f} Sh={ru['sh']:+.2f} t={ru['t_hac']:+.2f}"
        print(line)

    print("\n=== 2x COST STRESS ON TOP 4 CS PORTFOLIOS ===")
    for fac, reb, k in sorted(cs_cfgs, key=lambda x: next(r["sh"] for r in cs_res if r["name"] == f"CS_{x[0]}_r{x[1]}_k{x[2]}"), reverse=True)[:4]:
        r2 = run_cs_mr_portfolio(d_d1, fac, reb, k, cost_mult=2.0, is_end_ts=is_e_d1, val_end_ts=va_e_d1)
        print(f"  {r2['name']:30s} 2x: Ret={r2['ret_10v']:+.1f}% Sh={r2['sh']:+.2f} t={r2['t_hac']:+.2f} IS/VAL/OOS={r2['is']['sh']:+.2f}/{r2['val']['sh']:+.2f}/{r2['oos']['sh']:+.2f}")

    OUT_JSON.write_text(json.dumps({"M_cum": M, "sr_std": sr_std, "n_pairs_d1": len(d_d1), "event_results": saved_ev, "cs_results": saved_cs}, indent=2), encoding="utf-8")
    print(f"\nSaved -> {OUT_JSON}")


if __name__ == "__main__":
    main()
