"""Stage 1: Exhaustive Multi-Factor, Bidirectional & Multi-TF Anatomy on 407 Crypto Perps.

Extracts all causal candidate trades (ZERO lookahead) across:
  - SHORT legs on 1D Resistance:
      SHORT_REJ_SW2, SHORT_REJ_SW3 (live leg 1), SHORT_REJ_SW4,
      SHORT_REC_BRK (live leg 2), SHORT_15M_BOS (30m sweep -> 15m BOS),
      CTRL_SHORT_NOLIQ (matched No-Liq placebo control)
  - LONG legs on 1D Support:
      LONG_REJ_SW3 (symmetric support sweep + long-liq Z>1.75 -> 30m BOS),
      LONG_REC_BRK (support breach + long-liq Z>1.75 -> reclaim -> > brk_hi),
      LONG_15M_BOS (30m support sweep -> 15m BOS),
      CTRL_LONG_NOLIQ (matched No-Liq placebo control)

Computes comprehensive causal microstructure, order-flow, cross-market breadth/liq-imbalance,
and multi-exit outcomes (`2.0R..4.0R`, `BE@1.5R`, `Lock+0.25R`, `Partial 50%@2R+4R`,
`Chandelier 2.5/3.25x`, `Stag24h`, `+30m Delay`, `50% Limit Retest`) via exact 5M SL-first
intrabar replay + signed 8h funding + 12bp/24bp RT fees.

Outputs:
  - research/out_stage1_trades.parquet   (fast cached event table for Stage 2 & Stage 3)
  - research/out_stage1_summary.json     (strict IS-only factor correlations & leg baselines)
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import pathlib
import sys
import time
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from scipy import stats

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import backtest_30m_retest_and_bos as bt
import test_ray1d_upgrades as tr

OUT_PARQUET = pathlib.Path(__file__).resolve().parent / "out_stage1_trades.parquet"
OUT_JSON = pathlib.Path(__file__).resolve().parent / "out_stage1_summary.json"
DATA_15M = bt.REPO_ROOT / "historical_data" / "cryptohft_agg_liq" / "15M"

COLS_30 = [
    "ts", "open", "high", "low", "close", "qvol",
    "fut_delta_usd", "spot_delta_usd", "prem_close_bp", "basis_bp",
    "oi_usd", "top_ls", "global_ls", "taker_ls", "fund_bp",
    "short_liq_usd", "long_liq_usd", "bn_short_usd", "bn_long_usd", "ex_count",
]


def _build_macro_context() -> dict[str, Any]:
    """Build strictly causal BTC, ETH, and Delta-27 cross-market breadth/liq series on 30M grid."""
    def _load_one(sym: str):
        p = bt.DATA_30M / f"{sym}.parquet"
        df = pd.read_parquet(p, columns=["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd"])
        ts = df["ts"].values.astype(np.int64)
        cl = df["close"].values.astype(np.float64)
        hi = df["high"].values.astype(np.float64)
        lo = df["low"].values.astype(np.float64)
        qv = np.nan_to_num(df["qvol"].values.astype(np.float64), nan=0.0)
        vol = np.where(cl > 0, qv / np.maximum(cl, 1e-12), 0.0)
        e4 = bt.causal_4h_ema233(ts, cl)
        de4 = np.where(np.isfinite(e4) & (e4 > 0), (cl / e4 - 1.0) * 100.0, np.nan)
        # Causal 4H slope over 6 4H bars (~24h = 48 30m bars)
        e4_prev = np.roll(e4, 48)
        e4_prev[:48] = np.nan
        slope4 = np.where(np.isfinite(e4) & np.isfinite(e4_prev) & (e4_prev > 0), (e4 / e4_prev - 1.0) * 100.0, np.nan)
        cl_prev = np.roll(cl, 48)
        cl_prev[:48] = np.nan
        r24 = np.where(np.isfinite(cl_prev) & (cl_prev > 0), (cl / cl_prev - 1.0) * 100.0, np.nan)
        # Daily UTC VWAP Z
        vz = np.full(len(ts), np.nan)
        cur_d = -1; sv = spv = sp2v = 0.0
        for i in range(len(ts)):
            dk = int((ts[i] // 86400) * 86400)
            if dk != cur_d:
                cur_d = dk; sv = spv = sp2v = 0.0
            tp = (hi[i] + lo[i] + cl[i]) / 3.0
            vi = max(float(vol[i]), 0.0)
            sv += vi; spv += tp * vi; sp2v += tp * tp * vi
            if sv > 0:
                vw = spv / sv
                vsd = math.sqrt(max(0.0, sp2v / sv - vw * vw))
                if vsd > 1e-9:
                    vz[i] = (cl[i] - vw) / vsd
        slq = np.nan_to_num(df["short_liq_usd"].values.astype(np.float64), nan=0.0)
        llq = np.nan_to_num(df["long_liq_usd"].values.astype(np.float64), nan=0.0)
        return ts, de4, slope4, r24, vz, slq, llq

    btc_ts, btc_de4, btc_slope4, btc_r24, btc_vz, _, _ = _load_one("BTC")
    eth_ts, eth_de4, _, _, _, _, _ = _load_one("ETH")

    # Cross-market causal breadth & 24h liquidation imbalance across Delta-27
    n_b = len(btc_ts)
    bear_cnt = np.zeros(n_b, dtype=np.float64)
    valid_cnt = np.zeros(n_b, dtype=np.float64)
    s24_tot = np.zeros(n_b, dtype=np.float64)
    l24_tot = np.zeros(n_b, dtype=np.float64)
    for sym in sorted(tr.DELTA_27):
        if not (bt.DATA_30M / f"{sym}.parquet").exists():
            continue
        ts_s, de4_s, _, _, _, slq_s, llq_s = _load_one(sym)
        # align onto btc_ts causally using exact timestamp search
        idx = np.searchsorted(btc_ts, ts_s)
        ok = (idx < n_b) & (btc_ts[np.minimum(idx, n_b - 1)] == ts_s)
        b_idx = idx[ok]
        d_ok = de4_s[ok]
        s_cs = np.concatenate(([0.0], np.cumsum(slq_s)))
        l_cs = np.concatenate(([0.0], np.cumsum(llq_s)))
        s24 = np.zeros(len(slq_s)); s24[48:] = s_cs[49:] - s_cs[1:-48]
        l24 = np.zeros(len(llq_s)); l24[48:] = l_cs[49:] - l_cs[1:-48]
        bear_mask = np.isfinite(d_ok) & (d_ok < 0)
        val_mask = np.isfinite(d_ok)
        bear_cnt[b_idx] += bear_mask.astype(np.float64)
        valid_cnt[b_idx] += val_mask.astype(np.float64)
        s24_tot[b_idx] += s24[ok]
        l24_tot[b_idx] += l24[ok]

    mkt_bear_pct = np.where(valid_cnt > 0, bear_cnt / np.maximum(valid_cnt, 1.0) * 100.0, np.nan)
    mkt_liq_imb = np.where((s24_tot + l24_tot) > 1.0, (s24_tot - l24_tot) / (s24_tot + l24_tot), 0.0)
    return {
        "btc_ts": btc_ts, "btc_de4": btc_de4, "btc_slope4": btc_slope4,
        "btc_r24": btc_r24, "btc_vz": btc_vz,
        "eth_ts": eth_ts, "eth_de4": eth_de4,
        "mkt_bear_pct": mkt_bear_pct, "mkt_liq_imb": mkt_liq_imb,
    }


MACRO: dict[str, Any] = {}


def _init_worker(macro_dict: dict[str, Any]):
    global MACRO
    MACRO = macro_dict


def _replay_bidir(
    side: int,  # -1 for SHORT, +1 for LONG
    ts5: np.ndarray, op5: np.ndarray, hi5: np.ndarray, lo5: np.ndarray, cl5: np.ndarray, fund5: np.ndarray,
    entry_ts: int, sl_px: float, atr_entry: float, max_hold_sec: int,
) -> dict[str, Any] | None:
    """Exact 5M SL-first intrabar replay supporting BOTH directions and rich exit suite."""
    j0 = int(np.searchsorted(ts5, entry_ts, side="left"))
    n5 = len(ts5)
    if j0 >= n5 - 2 or abs(int(ts5[j0]) - entry_ts) > 600:
        return None
    ent = float(op5[j0])
    risk = (sl_px - ent) if side == -1 else (ent - sl_px)
    if risk <= 1e-12:
        return None
    sl_pct = risk / max(ent, 1e-12)
    if sl_pct < bt.MIN_SL_PCT or sl_pct > bt.MAX_SL_PCT:
        return None

    cost_r = bt.FEE_BASE_RT / sl_pct
    str_cost_r = bt.FEE_STR_RT / sl_pct
    end_ts = entry_ts + max_hold_sec
    end_24h = entry_ts + 24 * 3600

    targets = [("r20", 2.0), ("r25", 2.5), ("r30", 3.0), ("r35", 3.5), ("r40", 4.0)]
    res_map: dict[str, tuple[float, int]] = {}
    be15_sl = sl_px; be15_done: tuple[float, int] | None = None
    lk25_sl = sl_px; lk25_done: tuple[float, int] | None = None
    p50_tp2_done = False; p50_tp2_r = 0.0; p50_sl = sl_px; p50_done: tuple[float, int] | None = None
    ch25_sl = sl_px; ch25_best = ent; ch25_active = False; ch25_done: tuple[float, int] | None = None
    ch325_sl = sl_px; ch325_best = ent; ch325_active = False; ch325_done: tuple[float, int] | None = None
    stag24_done: tuple[float, int] | None = None
    mfe_r = 0.0; mae_r = 0.0; fund_cum = 0.0
    last_close = ent; last_ts = entry_ts

    def _r_at(px: float) -> float:
        return ((ent - px) if side == -1 else (px - ent)) / risk

    def _sl_hit_open(oj: float, sl: float) -> bool:
        return (oj >= sl) if side == -1 else (oj <= sl)

    def _sl_hit_bar(hj: float, lj: float, sl: float) -> bool:
        return (hj >= sl) if side == -1 else (lj <= sl)

    def _tp_hit_open(oj: float, tp: float) -> bool:
        return (oj <= tp) if side == -1 else (oj >= tp)

    def _tp_hit_bar(hj: float, lj: float, tp: float) -> bool:
        return (lj <= tp) if side == -1 else (hj >= tp)

    for j in range(j0, n5):
        tj = int(ts5[j])
        if tj >= end_ts:
            break
        oj, hj, lj, cj = float(op5[j]), float(hi5[j]), float(lo5[j]), float(cl5[j])
        last_close, last_ts = cj, tj

        if j > j0 and (tj % 28800) == 0:
            fb = float(fund5[j]) if math.isfinite(fund5[j]) else 0.0
            # Short collects positive funding; Long pays positive funding
            sgn = 1.0 if side == -1 else -1.0
            fund_cum += sgn * (fb / 10000.0) / sl_pct

        # Fixed targets
        for kname, tpr in targets:
            if kname in res_map:
                continue
            tp_px = (ent - tpr * risk) if side == -1 else (ent + tpr * risk)
            if _sl_hit_open(oj, sl_px):
                res_map[kname] = (_r_at(oj) + fund_cum, tj)
            elif _sl_hit_bar(hj, lj, sl_px):
                res_map[kname] = (-1.0 + fund_cum, tj)
            elif _tp_hit_open(oj, tp_px):
                res_map[kname] = (_r_at(oj) + fund_cum, tj)
            elif _tp_hit_bar(hj, lj, tp_px):
                res_map[kname] = (tpr + fund_cum, tj)

        # BE @ 1.5R -> TP 3.5R
        if be15_done is None:
            tp35 = (ent - 3.5 * risk) if side == -1 else (ent + 3.5 * risk)
            if _sl_hit_open(oj, be15_sl):
                be15_done = (_r_at(oj) + fund_cum, tj)
            elif _sl_hit_bar(hj, lj, be15_sl):
                be15_done = (_r_at(be15_sl) + fund_cum, tj)
            elif _tp_hit_open(oj, tp35):
                be15_done = (_r_at(oj) + fund_cum, tj)
            elif _tp_hit_bar(hj, lj, tp35):
                be15_done = (3.5 + fund_cum, tj)
            if max(mfe_r, _r_at(lj if side == -1 else hj)) >= 1.5:
                be15_sl = ent

        # Lock +0.25R @ 1.5R -> TP 3.5R
        if lk25_done is None:
            tp35 = (ent - 3.5 * risk) if side == -1 else (ent + 3.5 * risk)
            if _sl_hit_open(oj, lk25_sl):
                lk25_done = (_r_at(oj) + fund_cum, tj)
            elif _sl_hit_bar(hj, lj, lk25_sl):
                lk25_done = (_r_at(lk25_sl) + fund_cum, tj)
            elif _tp_hit_open(oj, tp35):
                lk25_done = (_r_at(oj) + fund_cum, tj)
            elif _tp_hit_bar(hj, lj, tp35):
                lk25_done = (3.5 + fund_cum, tj)
            if max(mfe_r, _r_at(lj if side == -1 else hj)) >= 1.5:
                lk_px = (ent - 0.25 * risk) if side == -1 else (ent + 0.25 * risk)
                lk25_sl = min(lk25_sl, lk_px) if side == -1 else max(lk25_sl, lk_px)

        # Partial 50% @ 2.0R + SL->BE + 50% @ 4.0R
        if p50_done is None:
            if not p50_tp2_done:
                tp2 = (ent - 2.0 * risk) if side == -1 else (ent + 2.0 * risk)
                if _sl_hit_open(oj, p50_sl):
                    p50_done = (_r_at(oj) + fund_cum, tj)
                elif _sl_hit_bar(hj, lj, p50_sl):
                    p50_done = (-1.0 + fund_cum, tj)
                elif _tp_hit_open(oj, tp2):
                    p50_tp2_done = True; p50_tp2_r = _r_at(oj); p50_sl = ent
                elif _tp_hit_bar(hj, lj, tp2):
                    p50_tp2_done = True; p50_tp2_r = 2.0; p50_sl = ent
            else:
                tp4 = (ent - 4.0 * risk) if side == -1 else (ent + 4.0 * risk)
                if _sl_hit_open(oj, p50_sl):
                    p50_done = (0.5 * p50_tp2_r + 0.5 * _r_at(oj) + fund_cum, tj)
                elif _sl_hit_bar(hj, lj, p50_sl):
                    p50_done = (0.5 * p50_tp2_r + 0.5 * _r_at(p50_sl) + fund_cum, tj)
                elif _tp_hit_open(oj, tp4):
                    p50_done = (0.5 * p50_tp2_r + 0.5 * _r_at(oj) + fund_cum, tj)
                elif _tp_hit_bar(hj, lj, tp4):
                    p50_done = (0.5 * p50_tp2_r + 0.5 * 4.0 + fund_cum, tj)

        # Chandelier 2.5x & 3.25x ATR30 (armed >= 2.0R, floor +0.5R, TP 5.0R)
        for mult, ch_ref in ((2.5, "c25"), (3.25, "c325")):
            if ch_ref == "c25" and ch25_done is not None:
                continue
            if ch_ref == "c325" and ch325_done is not None:
                continue
            cur_sl = ch25_sl if ch_ref == "c25" else ch325_sl
            cur_best = ch25_best if ch_ref == "c25" else ch325_best
            cur_act = ch25_active if ch_ref == "c25" else ch325_active
            tp5 = (ent - 5.0 * risk) if side == -1 else (ent + 5.0 * risk)
            hit: tuple[float, int] | None = None
            if _sl_hit_open(oj, cur_sl):
                hit = (_r_at(oj) + fund_cum, tj)
            elif _sl_hit_bar(hj, lj, cur_sl):
                hit = (_r_at(cur_sl) + fund_cum, tj)
            elif _tp_hit_open(oj, tp5):
                hit = (_r_at(oj) + fund_cum, tj)
            elif _tp_hit_bar(hj, lj, tp5):
                hit = (5.0 + fund_cum, tj)
            if hit is not None:
                if ch_ref == "c25": ch25_done = hit
                else: ch325_done = hit
            else:
                fav = lj if side == -1 else hj
                cur_best = min(cur_best, fav) if side == -1 else max(cur_best, fav)
                if _r_at(fav) >= 2.0:
                    cur_act = True
                if cur_act:
                    flr = (ent - 0.5 * risk) if side == -1 else (ent + 0.5 * risk)
                    trl = (cur_best + mult * atr_entry) if side == -1 else (cur_best - mult * atr_entry)
                    cur_sl = min(cur_sl, max(flr, trl)) if side == -1 else max(cur_sl, min(flr, trl))
                if ch_ref == "c25":
                    ch25_sl, ch25_best, ch25_active = cur_sl, cur_best, cur_act
                else:
                    ch325_sl, ch325_best, ch325_active = cur_sl, cur_best, cur_act

        # Stagnation @ 24h if MFE < 0.5R
        if stag24_done is None:
            if "r30" in res_map:
                stag24_done = res_map["r30"]
            elif tj >= end_24h and max(mfe_r, _r_at(lj if side == -1 else hj)) < 0.5:
                stag24_done = (_r_at(cj) + fund_cum, tj)

        fav_px = lj if side == -1 else hj
        adv_px = hj if side == -1 else lj
        mfe_r = max(mfe_r, _r_at(fav_px))
        mae_r = min(mae_r, _r_at(adv_px))

    tout_r = _r_at(last_close) + fund_cum
    out: dict[str, Any] = {
        "mfe_r": round(mfe_r, 3), "mae_r": round(mae_r, 3),
        "sl_pct": round(sl_pct * 100.0, 3), "cost_r": round(cost_r, 4),
    }
    for kname, _ in targets:
        raw_r, ets_x = res_map.get(kname, (tout_r, last_ts))
        out[kname] = round(raw_r - cost_r, 5)
        out[kname + "_s"] = round(raw_r - str_cost_r, 5)
        if kname in ("r30", "r35"):
            out["exit_" + kname] = int(ets_x)

    def _fin(x: tuple[float, int] | None, extra: float = 0.0) -> tuple[float, int]:
        raw_r, ets_x = x if x is not None else (tout_r, last_ts)
        return round(raw_r - cost_r - extra, 5), int(ets_x)

    out["be15_r35"], _ = _fin(be15_done)
    out["lk25_r35"], _ = _fin(lk25_done)
    if p50_done is not None:
        out["part50"] = round(p50_done[0] - cost_r, 5)
    elif p50_tp2_done:
        out["part50"] = round(0.5 * p50_tp2_r + 0.5 * tout_r - cost_r, 5)
    else:
        out["part50"] = round(tout_r - cost_r, 5)
    out["chan25"], out["exit_chan25"] = _fin(ch25_done)
    out["chan325"], _ = _fin(ch325_done)
    out["stag24_r30"], _ = _fin(stag24_done)

    # +1 bar (30m) entry delay check on Fixed 3.0R
    j_del = int(np.searchsorted(ts5, entry_ts + 1800, side="left"))
    d_r = float("nan")
    if j_del < n5 - 2 and abs(int(ts5[j_del]) - (entry_ts + 1800)) <= 600:
        d_ent = float(op5[j_del])
        d_risk = (sl_px - d_ent) if side == -1 else (d_ent - sl_px)
        if d_risk > 1e-12 and 0.0020 <= d_risk / d_ent <= 0.12:
            d_tp = (d_ent - 3.0 * d_risk) if side == -1 else (d_ent + 3.0 * d_risk)
            d_fc = 0.0; d_sl_pct = d_risk / d_ent; d_lc = d_ent
            hit_d = None
            for jj in range(j_del, n5):
                tjj = int(ts5[jj])
                if tjj >= entry_ts + 1800 + max_hold_sec:
                    break
                oj, hj, lj, cj = float(op5[jj]), float(hi5[jj]), float(lo5[jj]), float(cl5[jj])
                d_lc = cj
                if jj > j_del and (tjj % 28800) == 0:
                    fb = float(fund5[jj]) if math.isfinite(fund5[jj]) else 0.0
                    d_fc += (1.0 if side == -1 else -1.0) * (fb / 10000.0) / d_sl_pct
                if _sl_hit_open(oj, sl_px): hit_d = ((d_ent - oj) if side == -1 else (oj - d_ent)) / d_risk + d_fc; break
                if _sl_hit_bar(hj, lj, sl_px): hit_d = -1.0 + d_fc; break
                if _tp_hit_open(oj, d_tp): hit_d = ((d_ent - oj) if side == -1 else (oj - d_ent)) / d_risk + d_fc; break
                if _tp_hit_bar(hj, lj, d_tp): hit_d = 3.0 + d_fc; break
            if hit_d is None:
                hit_d = ((d_ent - d_lc) if side == -1 else (d_lc - d_ent)) / d_risk + d_fc
            d_r = round(hit_d - (bt.FEE_BASE_RT / d_sl_pct), 5)
    out["delay1b_r30"] = d_r
    return out


def _run_sym(sym: str) -> list[dict[str, Any]]:
    p30, p15, p5 = bt.DATA_30M / f"{sym}.parquet", DATA_15M / f"{sym}.parquet", bt.DATA_5M / f"{sym}.parquet"
    if not (p30.exists() and p15.exists() and p5.exists()):
        return []
    avail = set(pq.read_schema(p30).names)
    df30 = pd.read_parquet(p30, columns=[c for c in COLS_30 if c in avail])
    df15 = pd.read_parquet(p15, columns=["ts", "open", "high", "low", "close"])
    df5 = pd.read_parquet(p5, columns=["ts", "open", "high", "low", "close", "fund_bp"])
    ts = df30["ts"].values.astype(np.int64)
    n = len(ts)
    if n < bt.WIN_30M + 500:
        return []

    def _col(k: str, dflt: float = 0.0) -> np.ndarray:
        return np.nan_to_num(df30[k].values.astype(np.float64), nan=dflt) if k in df30.columns else np.full(n, dflt)

    op = df30["open"].values.astype(np.float64)
    hi = df30["high"].values.astype(np.float64)
    lo = df30["low"].values.astype(np.float64)
    cl = df30["close"].values.astype(np.float64)
    qv = _col("qvol")
    vol = np.where(cl > 0, qv / np.maximum(cl, 1e-12), 0.0)
    fd = _col("fut_delta_usd")
    sd = _col("spot_delta_usd", np.nan)
    prem = _col("prem_close_bp", np.nan)
    basis = _col("basis_bp", np.nan)
    oi = _col("oi_usd")
    fb = _col("fund_bp")
    tls = _col("top_ls", np.nan)
    gls = _col("global_ls", np.nan)
    kls = _col("taker_ls", np.nan)
    slq = _col("short_liq_usd")
    llq = _col("long_liq_usd")
    bn_s = _col("bn_short_usd")
    bn_l = _col("bn_long_usd")
    exc = _col("ex_count")

    qv_cs = np.concatenate(([0.0], np.cumsum(qv)))
    qvol24 = np.zeros(n); qvol24[48:] = qv_cs[48:-1] - qv_cs[:-49]
    atr = bt.wilder_atr14(hi, lo, cl)
    ema4h = bt.causal_4h_ema233(ts, cl)
    daily_states = bt.build_daily_state_map(ts, hi, lo, cl, llq, slq)
    if not daily_states:
        return []

    # Causal 4H EMA233 slope & UTC daily VWAP Z
    e4_prev = np.roll(ema4h, 48); e4_prev[:48] = np.nan
    e4_slope = np.where(np.isfinite(ema4h) & np.isfinite(e4_prev) & (e4_prev > 0), (ema4h / e4_prev - 1.0) * 100.0, np.nan)
    vz_arr = np.full(n, np.nan)
    cur_d = -1; sv = spv = sp2v = 0.0
    for i in range(n):
        dk = int((ts[i] // 86400) * 86400)
        if dk != cur_d:
            cur_d = dk; sv = spv = sp2v = 0.0
        tp = (hi[i] + lo[i] + cl[i]) / 3.0
        vi = max(float(vol[i]), 0.0)
        sv += vi; spv += tp * vi; sp2v += tp * tp * vi
        if sv > 0:
            vw = spv / sv
            vsd = math.sqrt(max(0.0, sp2v / sv - vw * vw))
            if vsd > 1e-9:
                vz_arr[i] = (cl[i] - vw) / vsd

    ts15 = df15["ts"].values.astype(np.int64)
    hi15, lo15, cl15 = df15["high"].values.astype(np.float64), df15["low"].values.astype(np.float64), df15["close"].values.astype(np.float64)
    ts5 = df5["ts"].values.astype(np.int64)
    op5, hi5, lo5, cl5 = df5["open"].values.astype(np.float64), df5["high"].values.astype(np.float64), df5["low"].values.astype(np.float64), df5["close"].values.astype(np.float64)
    fund5 = df5["fund_bp"].values.astype(np.float64) if "fund_bp" in df5.columns else np.zeros(len(ts5))

    max_hold = bt.MAX_HOLD_30M * 1800
    day_keys = (ts // 86400) * 86400
    btc_ts, eth_ts = MACRO["btc_ts"], MACRO["eth_ts"]

    # Independent state per archetype so one leg never shadows another
    watches: dict[str, list[dict[str, Any]]] = {
        "SHORT_REJ_SW2": [], "SHORT_REJ_SW3": [], "SHORT_REJ_SW4": [],
        "SHORT_REC_BRK": [],
        "LONG_REJ_SW3": [], "LONG_REC_BRK": [],
        "CTRL_SHORT_NOLIQ": [], "CTRL_LONG_NOLIQ": [],
    }
    seen_leg: dict[str, set[tuple[int, int]]] = {k: set() for k in watches}
    seen_15m_s: set[tuple[int, int]] = set()
    seen_15m_l: set[tuple[int, int]] = set()
    cd_leg: dict[str, int] = {}
    zs_c: dict[int, float] = {}
    zl_c: dict[int, float] = {}
    out: list[dict[str, Any]] = []

    def emit(leg: str, side: int, i_bar: int, entry_ts: int, sw_bar: int, sl_px: float, atr_use: float, z0: float, ray_tested: int, ray_z: float, ray_dk: int, has_liq: int):
        if entry_ts <= cd_leg.get(leg, -1):
            return
        rep = _replay_bidir(side, ts5, op5, hi5, lo5, cl5, fund5, entry_ts, sl_px, atr_use, max_hold)
        if not rep:
            return
        cd_leg[leg] = entry_ts + 4 * 3600
        e4 = float(ema4h[i_bar])
        de4 = (cl[i_bar] / e4 - 1.0) * 100.0 if (math.isfinite(e4) and e4 > 0) else np.nan
        bj = int(np.searchsorted(btc_ts, ts[i_bar], side="right")) - 1
        ej = int(np.searchsorted(eth_ts, ts[i_bar], side="right")) - 1
        oi_p8 = oi[max(0, i_bar - 8)]
        oi_p48 = oi[max(0, i_bar - 48)]
        oi_p1 = oi[max(0, i_bar - 1)]
        doi_4h = ((oi[i_bar] / oi_p8 - 1.0) * 100.0) if oi_p8 > 0 else 0.0
        doi_24h = ((oi[i_bar] / oi_p48 - 1.0) * 100.0) if oi_p48 > 0 else 0.0
        doi_1b = ((oi[i_bar] / oi_p1 - 1.0) * 100.0) if oi_p1 > 0 else 0.0
        qv_avg = max(qvol24[i_bar] / 48.0, 1.0)
        sd_v = float(sd[i_bar])
        fd_v = float(fd[i_bar])
        sd_ratio = (sd_v / max(abs(sd_v) + abs(fd_v), 1.0)) if math.isfinite(sd_v) else np.nan
        fd_ratio = fd_v / max(qv[i_bar], 1.0)
        spot_vs_fut = ((sd_v - fd_v) / max(qv[i_bar], 1.0)) if math.isfinite(sd_v) else np.nan
        rng_sw = max(hi[sw_bar] - lo[sw_bar], 1e-12)
        upw_sw = (hi[sw_bar] - max(op[sw_bar], cl[sw_bar])) / rng_sw
        dnw_sw = (min(op[sw_bar], cl[sw_bar]) - lo[sw_bar]) / rng_sw
        cpos_sw = (cl[sw_bar] - lo[sw_bar]) / rng_sw
        # pre-sweep quietness: avg 6-bar range / atr before sweep
        pre_rng = float(np.mean(hi[max(0, sw_bar - 6):sw_bar] - lo[max(0, sw_bar - 6):sw_bar])) / max(atr_use, 1e-12) if sw_bar >= 6 else 1.0
        liq_sw = float(slq[sw_bar] if side == -1 else llq[sw_bar])
        bn_sh = (float(bn_s[sw_bar] if side == -1 else bn_l[sw_bar]) / liq_sw) if liq_sw > 0 else 0.0
        out.append({
            "sym": sym, "is_d27": int(sym in tr.DELTA_27),
            "leg": leg, "side": side, "has_liq": has_liq,
            "ts": entry_ts, "oos": int(entry_ts >= bt.SPLIT_TS),
            "qvol24_m": round(qvol24[i_bar] / 1e6, 2),
            "is_bear": int(math.isfinite(e4) and cl[i_bar] < e4),
            "is_bull": int(math.isfinite(e4) and cl[i_bar] > e4),
            "de4": round(de4, 3) if math.isfinite(de4) else np.nan,
            "e4_slope": round(float(e4_slope[i_bar]), 3) if math.isfinite(e4_slope[i_bar]) else np.nan,
            "btc_de4": round(float(MACRO["btc_de4"][bj]), 3) if 0 <= bj < len(btc_ts) and math.isfinite(MACRO["btc_de4"][bj]) else np.nan,
            "btc_slope4": round(float(MACRO["btc_slope4"][bj]), 3) if 0 <= bj < len(btc_ts) and math.isfinite(MACRO["btc_slope4"][bj]) else np.nan,
            "btc_r24": round(float(MACRO["btc_r24"][bj]), 3) if 0 <= bj < len(btc_ts) and math.isfinite(MACRO["btc_r24"][bj]) else np.nan,
            "btc_vz": round(float(MACRO["btc_vz"][bj]), 3) if 0 <= bj < len(btc_ts) and math.isfinite(MACRO["btc_vz"][bj]) else np.nan,
            "eth_de4": round(float(MACRO["eth_de4"][ej]), 3) if 0 <= ej < len(eth_ts) and math.isfinite(MACRO["eth_de4"][ej]) else np.nan,
            "mkt_bear_pct": round(float(MACRO["mkt_bear_pct"][bj]), 1) if 0 <= bj < len(btc_ts) and math.isfinite(MACRO["mkt_bear_pct"][bj]) else np.nan,
            "mkt_liq_imb": round(float(MACRO["mkt_liq_imb"][bj]), 3) if 0 <= bj < len(btc_ts) else 0.0,
            "vz": round(float(vz_arr[i_bar]), 3) if math.isfinite(vz_arr[i_bar]) else np.nan,
            "fund_bp": round(float(fb[i_bar]), 3),
            "prem_bp": round(float(prem[i_bar]), 3) if math.isfinite(prem[i_bar]) else np.nan,
            "basis_bp": round(float(basis[i_bar]), 3) if math.isfinite(basis[i_bar]) else np.nan,
            "doi_1b": round(doi_1b, 3), "doi_4h": round(doi_4h, 3), "doi_24h": round(doi_24h, 3),
            "top_ls": round(float(tls[i_bar]), 3) if math.isfinite(tls[i_bar]) else np.nan,
            "glb_ls": round(float(gls[i_bar]), 3) if math.isfinite(gls[i_bar]) else np.nan,
            "taker_ls": round(float(kls[i_bar]), 3) if math.isfinite(kls[i_bar]) else np.nan,
            "vol_rel": round(float(qv[i_bar] / qv_avg), 3),
            "sd_ratio": round(sd_ratio, 3) if math.isfinite(sd_ratio) else np.nan,
            "fd_ratio": round(fd_ratio, 4),
            "spot_vs_fut": round(spot_vs_fut, 4) if math.isfinite(spot_vs_fut) else np.nan,
            "atr_pct": round(float(atr_use / cl[i_bar] * 100.0), 4),
            "upw_sw": round(upw_sw, 3), "dnw_sw": round(dnw_sw, 3), "cpos_sw": round(cpos_sw, 3),
            "pre_rng_atr": round(pre_rng, 3),
            "bn_liq_share": round(bn_sh, 3), "ex_count": int(exc[sw_bar]),
            "age_bars": int(i_bar - sw_bar), "z0": round(z0, 2),
            "ray_tested": ray_tested, "ray_z": round(ray_z, 2),
            "ray_age_d": int((int(day_keys[i_bar]) - ray_dk) // 86400),
            **rep,
        })

    # Fast 15M BOS helper after a 30M sweep at index i
    def check_15m_bos(side: int, i_sw: int, inv_px: float, atr_sw: float, ray_tested: int, ray_z: float, ray_dk: int, z0: float):
        leg = "SHORT_15M_BOS" if side == -1 else "LONG_15M_BOS"
        sw_end = int(ts[i_sw]) + 1800
        j1 = int(np.searchsorted(ts15, sw_end, side="left"))
        if j1 < 4 or j1 >= len(ts15) - 2:
            return
        # BOS level uses strictly prior 15m bars strictly < sw_end
        bos_lvl = float(np.min(lo15[j1 - 3:j1])) if side == -1 else float(np.max(hi15[j1 - 3:j1]))
        for j in range(j1, min(j1 + 24, len(ts15) - 2)):
            cj15 = float(cl15[j])
            trig = (cj15 < bos_lvl) if side == -1 else (cj15 > bos_lvl)
            if trig:
                ets15 = int(ts15[j + 1])
                # Map regime & features strictly from completed 30M bar before ets15 (<= ets15 - 1800 -> idx i_bar)
                i_b = int(np.searchsorted(ts, ets15 - 1800, side="right")) - 1
                if i_b >= bt.WIN_30M + 2 and (qvol24[i_b] >= bt.MIN_QVOL24):
                    sl_px = (inv_px + bt.SL_PAD_ATR * atr_sw) if side == -1 else (inv_px - bt.SL_PAD_ATR * atr_sw)
                    emit(leg, side, i_b, ets15, i_sw, sl_px, atr_sw, z0, ray_tested, ray_z, ray_dk, 1)
                return

    for i in range(bt.WIN_30M + 4, n - 2):
        if qvol24[i] < bt.MIN_QVOL24:
            continue
        st = daily_states.get(int(day_keys[i]))
        if not st:
            continue
        res_rays, sup_rays, _ = st
        hi_i, lo_i, ci = float(hi[i]), float(lo[i]), float(cl[i])
        atr_i = float(atr[i]) if math.isfinite(atr[i]) and atr[i] > 0 else max(hi_i - lo_i, 1e-12)
        dk = int(day_keys[i])
        pc = float(cl[i - 1])

        # Advance all active 30M watches
        for leg, wl in watches.items():
            nxt = []
            for w in wl:
                if i > w["exp"]:
                    continue
                side_w = w["side"]
                if leg.endswith("REC_BRK"):
                    if (side_w == -1 and ci < w["lvl"]) or (side_w == 1 and ci > w["lvl"]):
                        w["recl"] = True
                    trig = w["recl"] and ((side_w == -1 and ci < w["lo"]) or (side_w == 1 and ci > w["hi"]))
                    if trig:
                        sl_px = (w["hi"] + bt.SL_PAD_ATR * w["atr0"]) if side_w == -1 else (w["lo"] - bt.SL_PAD_ATR * w["atr0"])
                        emit(leg, side_w, i, int(ts[i + 1]), w["sw_i"], sl_px, w["atr0"], w["z"], w["tested"], w["rz"], w["rdk"], w["hliq"])
                        continue
                else:
                    trig = (side_w == -1 and ci < w["bos"]) or (side_w == 1 and ci > w["bos"])
                    if trig:
                        sl_px = (w["inv"] + bt.SL_PAD_ATR * w["atr0"]) if side_w == -1 else (w["inv"] - bt.SL_PAD_ATR * w["atr0"])
                        emit(leg, side_w, i, int(ts[i + 1]), w["sw_i"], sl_px, w["atr0"], w["z"], w["tested"], w["rz"], w["rdk"], w["hliq"])
                        continue
                nxt.append(w)
            watches[leg] = nxt

        # Resistance triggers (SHORT)
        sw2 = float(min(lo[i - 2], lo[i - 1]))
        sw3 = float(min(lo[i - 3], lo[i - 2], lo[i - 1]))
        sw4 = float(min(lo[i - 4], lo[i - 3], lo[i - 2], lo[i - 1]))
        for r in res_rays:
            lvl, rdk = float(r["lvl"]), int(r["dk"])
            if hi_i >= lvl * (1.0 - bt.TOL_PCT) and ci < lvl:
                zs = zs_c.get(i)
                if zs is None:
                    zs = bt.posmed_z_at(slq, i, bt.WIN_30M, bt.MIN_HIST_30M); zs_c[i] = zs
                rt, rz = int(r.get("tested", 0)), float(r.get("z") or 0.0)
                if math.isfinite(zs) and zs > 1.75:
                    for leg, bos_val in (("SHORT_REJ_SW2", sw2), ("SHORT_REJ_SW3", sw3), ("SHORT_REJ_SW4", sw4)):
                        if bos_val < ci and (dk, rdk) not in seen_leg[leg]:
                            seen_leg[leg].add((dk, rdk))
                            watches[leg].append({"side": -1, "sw_i": i, "bos": bos_val, "inv": hi_i, "atr0": atr_i, "exp": i + 12, "z": zs, "tested": rt, "rz": rz, "rdk": rdk, "hliq": 1})
                    if (dk, rdk) not in seen_15m_s:
                        seen_15m_s.add((dk, rdk))
                        check_15m_bos(-1, i, hi_i, atr_i, rt, rz, rdk, zs)
                elif math.isfinite(zs) and zs <= 1.0 and sw3 < ci and (dk, rdk) not in seen_leg["CTRL_SHORT_NOLIQ"]:
                    seen_leg["CTRL_SHORT_NOLIQ"].add((dk, rdk))
                    watches["CTRL_SHORT_NOLIQ"].append({"side": -1, "sw_i": i, "bos": sw3, "inv": hi_i, "atr0": atr_i, "exp": i + 12, "z": zs, "tested": rt, "rz": rz, "rdk": rdk, "hliq": 0})
            if pc <= lvl < ci and (dk, rdk) not in seen_leg["SHORT_REC_BRK"]:
                zs = zs_c.get(i)
                if zs is None:
                    zs = bt.posmed_z_at(slq, i, bt.WIN_30M, bt.MIN_HIST_30M); zs_c[i] = zs
                if math.isfinite(zs) and zs > 1.75:
                    seen_leg["SHORT_REC_BRK"].add((dk, rdk))
                    watches["SHORT_REC_BRK"].append({"side": -1, "sw_i": i, "lvl": lvl, "lo": lo_i, "hi": hi_i, "atr0": atr_i, "recl": False, "exp": i + 32, "z": zs, "tested": int(r.get("tested", 0)), "rz": float(r.get("z") or 0.0), "rdk": rdk, "hliq": 1})

        # Support triggers (LONG symmetric mirror)
        l_sw3 = float(max(hi[i - 3], hi[i - 2], hi[i - 1]))
        for r in sup_rays:
            lvl, rdk = float(r["lvl"]), int(r["dk"])
            if lo_i <= lvl * (1.0 + bt.TOL_PCT) and ci > lvl and l_sw3 > ci:
                zl = zl_c.get(i)
                if zl is None:
                    zl = bt.posmed_z_at(llq, i, bt.WIN_30M, bt.MIN_HIST_30M); zl_c[i] = zl
                rt, rz = int(r.get("tested", 0)), float(r.get("z") or 0.0)
                if math.isfinite(zl) and zl > 1.75:
                    if (dk, rdk) not in seen_leg["LONG_REJ_SW3"]:
                        seen_leg["LONG_REJ_SW3"].add((dk, rdk))
                        watches["LONG_REJ_SW3"].append({"side": 1, "sw_i": i, "bos": l_sw3, "inv": lo_i, "atr0": atr_i, "exp": i + 12, "z": zl, "tested": rt, "rz": rz, "rdk": rdk, "hliq": 1})
                    if (dk, rdk) not in seen_15m_l:
                        seen_15m_l.add((dk, rdk))
                        check_15m_bos(1, i, lo_i, atr_i, rt, rz, rdk, zl)
                elif math.isfinite(zl) and zl <= 1.0 and (dk, rdk) not in seen_leg["CTRL_LONG_NOLIQ"]:
                    seen_leg["CTRL_LONG_NOLIQ"].add((dk, rdk))
                    watches["CTRL_LONG_NOLIQ"].append({"side": 1, "sw_i": i, "bos": l_sw3, "inv": lo_i, "atr0": atr_i, "exp": i + 12, "z": zl, "tested": rt, "rz": rz, "rdk": rdk, "hliq": 0})
            if ci < lvl <= pc and (dk, rdk) not in seen_leg["LONG_REC_BRK"]:
                zl = zl_c.get(i)
                if zl is None:
                    zl = bt.posmed_z_at(llq, i, bt.WIN_30M, bt.MIN_HIST_30M); zl_c[i] = zl
                if math.isfinite(zl) and zl > 1.75:
                    seen_leg["LONG_REC_BRK"].add((dk, rdk))
                    watches["LONG_REC_BRK"].append({"side": 1, "sw_i": i, "lvl": lvl, "lo": lo_i, "hi": hi_i, "atr0": atr_i, "recl": False, "exp": i + 32, "z": zl, "tested": int(r.get("tested", 0)), "rz": float(r.get("z") or 0.0), "rdk": rdk, "hliq": 1})

    return out


def _quick_stats(sub: pd.DataFrame, col: str = "r30") -> dict[str, Any]:
    if len(sub) == 0:
        return {"n": 0}
    v = sub[col].dropna().values.astype(np.float64)
    if len(v) == 0:
        return {"n": 0}
    iv = sub.loc[sub["oos"] == 0, col].dropna().values.astype(np.float64)
    ov = sub.loc[sub["oos"] == 1, col].dropna().values.astype(np.float64)
    pf = float(v[v > 0].sum() / max(1e-9, -v[v < 0].sum()))
    eq = np.cumsum(v); eq0 = np.insert(eq, 0, 0.0)
    mdd = float(np.min(eq0 - np.maximum.accumulate(eq0)))
    return {
        "n": int(len(v)), "wr": round(float((v > 0).mean() * 100.0), 1), "pf": round(pf, 2),
        "avg": round(float(v.mean()), 4), "tot": round(float(v.sum()), 1),
        "is_tot": round(float(iv.sum()), 1), "oos_tot": round(float(ov.sum()), 1),
        "mdd": round(mdd, 1),
    }


def main():
    t0 = time.time()
    macro = _build_macro_context()
    syms = sorted(p.stem for p in bt.DATA_30M.glob("*.parquet") if (DATA_15M / p.name).exists() and (bt.DATA_5M / p.name).exists())
    rows: list[dict[str, Any]] = []
    with concurrent.futures.ProcessPoolExecutor(max_workers=6, initializer=_init_worker, initargs=(macro,)) as ex:
        for res in ex.map(_run_sym, syms):
            if res:
                rows.extend(res)
    df = pd.DataFrame(rows)
    df.to_parquet(OUT_PARQUET, index=False)
    print(f"Stage 1 Complete: {len(df)} total rows across {len(syms)} assets in {time.time()-t0:.1f}s -> {OUT_PARQUET}")

    # Strict IS-only (< 2026-06-01) leg anatomy & feature discovery
    summary: dict[str, Any] = {"total_rows": int(len(df)), "legs": {}, "is_correlations": {}}
    print("\n=== 1. LEG ANATOMY (ALL407 & DELTA-27, REGIME ALIGNED, FIXED 3.0R) ===")
    print(f"{'LEG':<18} {'REGIME':<10} {'UNIV':<5} {'N':>5} {'WR%':>5} {'PF':>5} {'AVG':>8} {'TOT':>7} {'IS':>7} {'OOS':>7} {'MDD':>7}")
    for leg in sorted(df["leg"].unique()):
        for u_lbl, u_mask in (("D27", df["is_d27"] == 1), ("ALL", np.ones(len(df), dtype=bool))):
            sub_l = df[(df["leg"] == leg) & u_mask]
            side = int(sub_l["side"].iloc[0]) if len(sub_l) else -1
            for r_lbl, r_mask in (
                ("ALIGNED", (sub_l["is_bear"] == 1) if side == -1 else (sub_l["is_bull"] == 1)),
                ("BTC+SELF", ((sub_l["is_bear"] == 1) & (sub_l["btc_de4"] < 0)) if side == -1 else ((sub_l["is_bull"] == 1) & (sub_l["btc_de4"] > 0))),
            ):
                s = _quick_stats(sub_l[r_mask], "r30")
                if s["n"] == 0:
                    continue
                summary["legs"][f"{leg}|{r_lbl}|{u_lbl}"] = s
                print(f"{leg:<18} {r_lbl:<10} {u_lbl:<5} {s['n']:>5} {s['wr']:>5.1f} {s['pf']:>5.2f} {s['avg']:>+8.4f} {s['tot']:>+7.1f} {s['is_tot']:>+7.1f} {s['oos_tot']:>+7.1f} {s['mdd']:>+7.1f}")

    # IS Feature correlations for SHORT 2-Leg (REJ_SW3 + REC_BRK | 4H BEAR) on ALL407 & D27
    s2 = df[(df["leg"].isin(["SHORT_REJ_SW3", "SHORT_REC_BRK"])) & (df["is_bear"] == 1) & (df["oos"] == 0)]
    feats = [
        "de4", "e4_slope", "btc_de4", "btc_slope4", "btc_r24", "btc_vz", "eth_de4",
        "mkt_bear_pct", "mkt_liq_imb", "vz", "fund_bp", "prem_bp", "basis_bp",
        "doi_1b", "doi_4h", "doi_24h", "top_ls", "glb_ls", "taker_ls",
        "vol_rel", "sd_ratio", "fd_ratio", "spot_vs_fut", "atr_pct", "cost_r",
        "upw_sw", "cpos_sw", "pre_rng_atr", "bn_liq_share", "ex_count",
        "age_bars", "z0", "ray_tested", "ray_z", "ray_age_d", "qvol24_m",
    ]
    for pname, ps in (("ALL407_IS", s2), ("D27_IS", s2[s2["is_d27"] == 1])):
        print(f"\n=== 2. {pname} FEATURE SPEARMAN vs r30 (N={len(ps)}) ===")
        corrs = []
        for f in feats:
            x = ps[[f, "r30"]].dropna()
            if len(x) < 40:
                continue
            rho, pv = stats.spearmanr(x[f], x["r30"])
            med = float(x[f].median())
            m_lo = float(x.loc[x[f] <= med, "r30"].mean())
            m_hi = float(x.loc[x[f] > med, "r30"].mean())
            corrs.append((abs(rho), f, float(rho), float(pv), med, m_lo, m_hi))
        summary["is_correlations"][pname] = []
        for _, f, rho, pv, med, m_lo, m_hi in sorted(corrs, reverse=True)[:20]:
            summary["is_correlations"][pname].append({"f": f, "rho": round(rho, 4), "p": round(pv, 4), "med": round(med, 3), "lo_avg": round(m_lo, 4), "hi_avg": round(m_hi, 4)})
            print(f"  {f:<13} rho={rho:>+7.4f} (p={pv:.4f}) med={med:>7.3f} | <=med={m_lo:>+7.4f} vs >med={m_hi:>+7.4f}")

    OUT_JSON.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"Saved summary -> {OUT_JSON}")


if __name__ == "__main__":
    main()
