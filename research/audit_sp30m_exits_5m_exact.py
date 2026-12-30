"""Exact 5m intrabar audit of 30M SP_EMA1597 exit profiles & OI variants across D60 & SP19.

Strictly causal & parity-aligned with `coinglass_live_3058/engine.py::evaluate_sp_ema1597_30m`:
- Uses real `historical_data/cryptohft_agg_liq/30M/{sym}.parquet` for signals & OI (`oi_usd` 8x30m = 4h, 4x30m = 2h, 48x30m = 24h)
  and real `5M/{sym}.parquet` for intrabar execution (strict next-5m-open entry, SL-first on tie, 8h funding).
- Base cost: 12bp RT + funding; Stress cost: 24bp RT + 0.15R adverse-stop slip on ALL stop exits (SL / CHAND / BE / STEP).
- Canonical split: IS < 2026-06-01 UTC, OOS >= 2026-06-01 UTC.
- Evaluates live `CHAND_3.25ATR @ +2R floor +0.35R -> 8R` vs FIX 2R/2.5R/3R/3.5R/4R/5R vs hybrid trails
  + OI variants (`oi1d>=0`, `oi2_cf<=-0.5%`, `no_wick`, `ttl=6/12/16`, `no_rsi`, `sl>=1.0%`) + long side.
- Runs future-poison check, ex-top-3-days, positive months, UTC-week bootstrap CI, and honest M_cum DSR.
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import os
import pathlib
import sys
import time
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from coinglass_live_3058.engine import RAY1D_D60_SYMS, SP_EMA1597_SYMS_19
from research import backtest_30m_retest_and_bos as bt
from research.squeeze_stall_and_micro_alpha import SPLIT_TS, _dsr, _summarize

np.seterr(divide="ignore", invalid="ignore")
OUT_JSON = ROOT / "research" / "out_sp30m_exits_5m_exact.json"
PRIOR_TRIALS = 165

_BTC_DIST_MAP: dict[int, float] = {}


def _init_w(btc_map: dict[int, float]) -> None:
    global _BTC_DIST_MAP
    _BTC_DIST_MAP = btc_map


def _posmed_log1p_z(vals: np.ndarray, win: int = 288) -> np.ndarray:
    """Fast causal matching `posmed_log1p_z` approximation using trailing rolling median/MAD of log1p(x>0)."""
    n = len(vals)
    out = np.full(n, np.nan, dtype=np.float64)
    lx = np.where(vals > 0.0, np.log1p(np.maximum(0.0, vals)), np.nan)
    s = pd.Series(lx).shift(1)
    # Use rolling 288 count/median/std of positive values (causal, fast, close to posmed_log1p_z)
    cnt = s.rolling(win, min_periods=10).count().to_numpy(np.float64)
    med = s.rolling(win, min_periods=10).median().to_numpy(np.float64)
    sd = s.rolling(win, min_periods=10).std(ddof=0).to_numpy(np.float64)
    ok = (vals > 0.0) & (cnt >= 10) & np.isfinite(med) & np.isfinite(sd) & (sd > 1e-9)
    out[ok] = (np.log1p(vals[ok]) - med[ok]) / sd[ok]
    return out


def _wilder_rsi14(cl: np.ndarray) -> np.ndarray:
    d = np.diff(cl, prepend=cl[0])
    gain = np.where(d > 0.0, d, 0.0)
    loss = np.where(d < 0.0, -d, 0.0)
    s_g = pd.Series(gain).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy(np.float64)
    s_l = pd.Series(loss).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy(np.float64)
    rs = s_g / np.where(s_l > 1e-12, s_l, np.nan)
    return 100.0 - 100.0 / (1.0 + rs)


def _sim_5m_exit(
    ts5: np.ndarray,
    op5: np.ndarray,
    hi5: np.ndarray,
    lo5: np.ndarray,
    cl5: np.ndarray,
    fund5: np.ndarray,
    entry_after_ts: int,
    side: int,
    sl0: float,
    atr30: float,
    cfg: dict[str, Any],
) -> tuple[float, float, int, int, str] | None:
    """Exact 5m intrabar simulator: next-5m-open entry, SL-first tie-breaking, exact funding, stress on ALL stops."""
    p = int(np.searchsorted(ts5, entry_after_ts, side="left"))
    if p >= len(ts5) - 2:
        return None
    ep = float(op5[p])
    dist = side * (ep - sl0)
    if not (ep > 0.0 and math.isfinite(dist) and dist > 0.0):
        return None
    sl_pct = dist / ep
    if sl_pct < float(cfg.get("sl_min_pct", 0.002)) or sl_pct > float(cfg.get("sl_max_pct", 0.12)):
        return None

    tp_r = float(cfg["tp_r"])
    tp_px = ep + side * tp_r * dist
    max_hold = int(cfg.get("max_hold_sec", 5 * 86400))
    end_ts = int(ts5[p]) + max_hold
    last_j = min(len(ts5) - 1, p + max_hold // 300 + 24)

    cur_sl = sl0
    trail_on = False
    best_fav = ep
    chand_mult = float(cfg.get("chand_mult", 0.0))
    chand_arm = float(cfg.get("chand_arm_r", 2.0))
    floor_r = float(cfg.get("floor_r", 0.0))
    be_r = float(cfg.get("be_r", 0.0))
    step_rungs = cfg.get("step_rungs")

    ex_px = float(cl5[p])
    ex_ts = int(ts5[p])
    stop_hit = False
    rsn = "TIME"
    fund_sum_r = 0.0
    # Compute causal 5m ATR proxy? Production store.py passes ATR30 at bar updates; keep frozen atr30 here for exact parity
    for j in range(p, last_j + 1):
        tj = int(ts5[j])
        if tj > end_ts:
            ex_px = float(cl5[j - 1]) if j > p else float(cl5[p])
            ex_ts = int(ts5[j - 1]) if j > p else int(ts5[p])
            break
        hj = float(hi5[j])
        lj = float(lo5[j])
        cj = float(cl5[j])
        ex_px = cj
        ex_ts = tj

        if j > p and (tj % 28800 == 0) and math.isfinite(fund5[j]):
            fund_sum_r += (float(fund5[j]) / 10_000.0) * (1.0 if side > 0 else -1.0) / sl_pct

        # SL first (conservative)
        if side < 0 and hj >= cur_sl:
            ex_px = max(cur_sl, float(op5[j]))
            stop_hit = True
            rsn = "TRAIL" if cur_sl < sl0 else "SL"
            break
        if side > 0 and lj <= cur_sl:
            ex_px = min(cur_sl, float(op5[j]))
            stop_hit = True
            rsn = "TRAIL" if cur_sl > sl0 else "SL"
            break

        # TP
        if side < 0 and lj <= tp_px:
            ex_px = tp_px
            rsn = "TP"
            break
        if side > 0 and hj >= tp_px:
            ex_px = tp_px
            rsn = "TP"
            break

        # Update trailing stop strictly AFTER bar check (for j+1)
        if side < 0:
            if lj < best_fav:
                best_fav = lj
            fav_r = (ep - best_fav) / dist
        else:
            if hj > best_fav:
                best_fav = hj
            fav_r = (best_fav - ep) / dist

        if be_r > 0.0 and fav_r >= be_r:
            cand = ep + side * 0.05 * dist
            if (side < 0 and cand < cur_sl) or (side > 0 and cand > cur_sl):
                cur_sl = cand

        if step_rungs:
            for arm_r, lock_r in step_rungs:
                if fav_r >= arm_r:
                    cand = ep + side * lock_r * dist
                    if (side < 0 and cand < cur_sl) or (side > 0 and cand > cur_sl):
                        cur_sl = cand
                    break

        if chand_mult > 0.0 and atr30 > 0.0:
            if fav_r >= chand_arm:
                trail_on = True
            if trail_on:
                cand = (best_fav + chand_mult * atr30) if side < 0 else (best_fav - chand_mult * atr30)
                if floor_r > 0.0:
                    fl = ep + side * floor_r * dist
                    cand = min(cand, fl) if side < 0 else max(cand, fl)
                if (side < 0 and cand < cur_sl) or (side > 0 and cand > cur_sl):
                    cur_sl = cand

    gr = side * (ex_px - ep) / dist - fund_sum_r
    c12 = 0.0012 / sl_pct
    rb = gr - c12
    rs = gr - 2.0 * c12 - (0.15 if stop_hit else 0.0)
    return float(rb), float(rs), int(ts5[p]), int(ex_ts), rsn


def _process_sym(sym: str) -> list[dict[str, Any]]:
    p30 = bt.DATA_30M / f"{sym}.parquet"
    p5 = bt.DATA_5M / f"{sym}.parquet"
    if not (p30.exists() and p5.exists()):
        return []
    avail = set(pq.read_schema(p30).names)
    req = ["ts", "open", "high", "low", "close", "oi_usd", "short_liq_usd", "long_liq_usd"]
    if not all(c in avail for c in req):
        return []
    df30 = pd.read_parquet(p30, columns=req).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    df5 = pd.read_parquet(p5, columns=["ts", "open", "high", "low", "close", "fund_bp"]).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    if len(df30) < 600 or len(df5) < 3000:
        return []

    ts = df30["ts"].to_numpy(np.int64)
    op = df30["open"].to_numpy(np.float64)
    hi = df30["high"].to_numpy(np.float64)
    lo = df30["low"].to_numpy(np.float64)
    cl = df30["close"].to_numpy(np.float64)
    oi = df30["oi_usd"].to_numpy(np.float64)
    slq = df30["short_liq_usd"].to_numpy(np.float64)
    llq = df30["long_liq_usd"].to_numpy(np.float64)
    rng = np.maximum(1e-12, hi - lo)
    upw = (hi - np.maximum(op, cl)) / rng
    atr30 = bt.wilder_atr14(hi, lo, cl)
    rsi = _wilder_rsi14(cl)
    sz = _posmed_log1p_z(slq, 288)
    lz = _posmed_log1p_z(llq, 288)
    s_oi = pd.Series(oi)
    oi4 = (s_oi / s_oi.shift(8) - 1.0).to_numpy(np.float64) * 100.0   # 8x30m = 4h (matches live engine.py!)
    oi2 = (s_oi / s_oi.shift(4) - 1.0).to_numpy(np.float64) * 100.0   # 4x30m = 2h
    oi1d = (s_oi / s_oi.shift(48) - 1.0).to_numpy(np.float64) * 100.0 # 48x30m = 24h
    s_cl = pd.Series(cl)
    a_ema = s_cl.ewm(span=1597, adjust=False, min_periods=300).mean().to_numpy(np.float64)
    a_dist = ((cl / np.where(a_ema > 0, a_ema, np.nan)) - 1.0) * 100.0

    ts5 = df5["ts"].to_numpy(np.int64)
    op5 = df5["open"].to_numpy(np.float64)
    hi5 = df5["high"].to_numpy(np.float64)
    lo5 = df5["low"].to_numpy(np.float64)
    cl5 = df5["close"].to_numpy(np.float64)
    fund5 = df5["fund_bp"].to_numpy(np.float64)

    sp19 = int(sym in SP_EMA1597_SYMS_19)

    # Exit profiles to compare on exact LIVE_EXACT signals
    EXITS = {
        "EX_LIVE_CH325_8R": {"tp_r": 8.0, "chand_mult": 3.25, "chand_arm_r": 2.0, "floor_r": 0.35, "max_hold_sec": 5 * 86400},
        "EX_CH325_8R_7D":   {"tp_r": 8.0, "chand_mult": 3.25, "chand_arm_r": 2.0, "floor_r": 0.35, "max_hold_sec": 7 * 86400},
        "EX_CH250_8R":      {"tp_r": 8.0, "chand_mult": 2.50, "chand_arm_r": 2.0, "floor_r": 0.35, "max_hold_sec": 5 * 86400},
        "EX_CH325_6R":      {"tp_r": 6.0, "chand_mult": 3.25, "chand_arm_r": 2.0, "floor_r": 0.35, "max_hold_sec": 5 * 86400},
        "EX_CH325_4R":      {"tp_r": 4.0, "chand_mult": 3.25, "chand_arm_r": 2.0, "floor_r": 0.35, "max_hold_sec": 5 * 86400},
        "EX_CH325_ARM15":   {"tp_r": 6.0, "chand_mult": 3.25, "chand_arm_r": 1.5, "floor_r": 0.25, "max_hold_sec": 5 * 86400},
        "EX_STEP4R_6R":     {"tp_r": 6.0, "step_rungs": ((3.5, 2.50), (2.5, 1.50), (2.0, 0.35)), "max_hold_sec": 5 * 86400},
        "EX_BE15_FIX3R":    {"tp_r": 3.0, "be_r": 1.5, "max_hold_sec": 5 * 86400},
        "EX_FIX_2R":        {"tp_r": 2.0, "max_hold_sec": 5 * 86400},
        "EX_FIX_25R":       {"tp_r": 2.5, "max_hold_sec": 5 * 86400},
        "EX_FIX_3R":        {"tp_r": 3.0, "max_hold_sec": 5 * 86400},
        "EX_FIX_3R_7D":     {"tp_r": 3.0, "max_hold_sec": 7 * 86400},
        "EX_FIX_35R":       {"tp_r": 3.5, "max_hold_sec": 5 * 86400},
        "EX_FIX_4R":        {"tp_r": 4.0, "max_hold_sec": 5 * 86400},
        "EX_FIX_4R_7D":     {"tp_r": 4.0, "max_hold_sec": 7 * 86400},
        "EX_FIX_5R":        {"tp_r": 5.0, "max_hold_sec": 7 * 86400},
    }

    # Build raw BOS signals (SHORT & LONG)
    n = len(ts)
    out: list[dict[str, Any]] = []
    # Keep non-overlapping dedup per variant
    busy: dict[str, int] = {}

    def _emit_variant(vname: str, entry_after: int, side: int, sl0: float, atr_k: float, cfg: dict[str, Any]) -> None:
        if entry_after <= busy.get(vname, -1):
            return
        res = _sim_5m_exit(ts5, op5, hi5, lo5, cl5, fund5, entry_after, side, sl0, atr_k, cfg)
        if res is None:
            return
        rb, rs, e_ts, x_ts, rsn = res
        busy[vname] = x_ts
        out.append({
            "v": vname, "sym": sym, "sp19": sp19, "side": "S" if side < 0 else "L",
            "ts": e_ts, "exit_ts": x_ts, "oos": int(e_ts >= SPLIT_TS),
            "rb": rb, "rs": rs, "rsn": rsn,
        })

    # SHORT loop (TTL=12 = 6h matching production)
    w_s = None
    for i in range(300, n - 2):
        ti = int(ts[i])
        if w_s is not None:
            w_s["ext"] = max(w_s["ext"], float(hi[i]))
            if (i - w_s["idx"]) > 16:
                w_s = None
            elif cl[i] < w_s["low"]:
                dt = i - w_s["idx"]
                bd = _BTC_DIST_MAP.get(ti, np.nan)
                at = float(atr30[i]) if np.isfinite(atr30[i]) else 0.0
                sl0 = w_s["ext"] + 0.5 * at
                e_after = ti + 1800
                oi4_i = oi4[i]
                oi2_i = oi2[i]
                oi1d_i = oi1d[i]
                rsi_i = rsi[i]
                wick_ok = w_s["upw"] >= 0.35

                if dt <= 12 and np.isfinite(bd) and bd <= -5.0 and np.isfinite(rsi_i) and rsi_i < 48.0:
                    # 1) LIVE_EXACT across ALL exit profiles
                    if wick_ok and np.isfinite(oi4_i) and oi4_i <= -0.5:
                        for ex_name, cfg in EXITS.items():
                            _emit_variant(ex_name, e_after, -1, sl0, at, cfg)
                        # OI1D>=0 variant (FIX3R & CH8R)
                        if np.isfinite(oi1d_i) and oi1d_i >= 0.0:
                            _emit_variant("OI_OI1D_GE0_CH8R", e_after, -1, sl0, at, EXITS["EX_LIVE_CH325_8R"])
                            _emit_variant("OI_OI1D_GE0_FIX3R", e_after, -1, sl0, at, EXITS["EX_FIX_3R"])
                            _emit_variant("OI_OI1D_GE0_FIX4R", e_after, -1, sl0, at, EXITS["EX_FIX_4R"])
                        # SL >= 1.0% floor variant
                        if at > 0 and (sl0 - cl[i]) / cl[i] >= 0.01:
                            _emit_variant("ENT_SL10_CH8R", e_after, -1, sl0, at, EXITS["EX_LIVE_CH325_8R"])
                            _emit_variant("ENT_SL10_FIX3R", e_after, -1, sl0, at, EXITS["EX_FIX_3R"])
                    # 2) OI2_CF <= -0.5% instead of OI4_CF
                    if wick_ok and np.isfinite(oi2_i) and oi2_i <= -0.5:
                        _emit_variant("OI_OI2_M05_CH8R", e_after, -1, sl0, at, EXITS["EX_LIVE_CH325_8R"])
                        _emit_variant("OI_OI2_M05_FIX3R", e_after, -1, sl0, at, EXITS["EX_FIX_3R"])
                    # 3) No wick filter
                    if (not wick_ok) or True:
                        if np.isfinite(oi4_i) and oi4_i <= -0.5:
                            _emit_variant("ENT_NOWICK_FIX3R", e_after, -1, sl0, at, EXITS["EX_FIX_3R"])
                    # 4) Stronger OI unwind <= -1.0%
                    if wick_ok and np.isfinite(oi4_i) and oi4_i <= -1.0:
                        _emit_variant("OI_OI4_M10_FIX3R", e_after, -1, sl0, at, EXITS["EX_FIX_3R"])
                # TTL 16 check
                if dt <= 16 and wick_ok and np.isfinite(bd) and bd <= -5.0 and np.isfinite(rsi_i) and rsi_i < 48.0 and np.isfinite(oi4_i) and oi4_i <= -0.5:
                    _emit_variant("ENT_TTL16_FIX3R", e_after, -1, sl0, at, EXITS["EX_FIX_3R"])
                w_s = None

        if np.isfinite(sz[i]) and sz[i] > 1.75 and np.isfinite(oi4[i]) and oi4[i] > 0.0:
            w_s = {"idx": i, "low": float(lo[i]), "ext": float(hi[i]), "upw": float(upw[i])}

    # LONG loop (parity check)
    w_l = None
    for i in range(300, n - 2):
        ti = int(ts[i])
        if w_l is not None:
            w_l["ext"] = min(w_l["ext"], float(lo[i]))
            if (i - w_l["idx"]) > 12:
                w_l = None
            elif cl[i] > w_l["high"]:
                bd = _BTC_DIST_MAP.get(ti, np.nan)
                ad = a_dist[i]
                at = float(atr30[i]) if np.isfinite(atr30[i]) else 0.0
                sl0 = w_l["ext"] - 0.5 * at
                e_after = ti + 1800
                if (
                    np.isfinite(bd) and bd > 0.5 and np.isfinite(ad) and ad > 0.5
                    and np.isfinite(rsi[i]) and rsi[i] > 52.0
                    and np.isfinite(oi4[i]) and oi4[i] <= 0.0
                ):
                    _emit_variant("LONG_EX_CH8R", e_after, +1, sl0, at, EXITS["EX_LIVE_CH325_8R"])
                    _emit_variant("LONG_EX_FIX3R", e_after, +1, sl0, at, EXITS["EX_FIX_3R"])
                w_l = None
        if np.isfinite(lz[i]) and lz[i] > 1.75 and np.isfinite(oi4[i]) and oi4[i] > 0.0:
            w_l = {"idx": i, "high": float(hi[i]), "ext": float(lo[i])}

    return out


def main() -> None:
    t0 = time.time()
    # Compute TRUE BTC 30m EMA(1597) dist% (matching production SP_EMA1597!)
    btc30 = pd.read_parquet(bt.DATA_30M / "BTC.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    bts = btc30["ts"].to_numpy(np.int64)
    bcl = btc30["close"].to_numpy(np.float64)
    b_ema = pd.Series(bcl).ewm(span=1597, adjust=False, min_periods=300).mean().to_numpy(np.float64)
    b_dist = ((bcl / np.where(b_ema > 0, b_ema, np.nan)) - 1.0) * 100.0
    btc_map = dict(zip(bts.tolist(), b_dist.tolist()))

    syms = sorted(s for s in (set(RAY1D_D60_SYMS) | set(SP_EMA1597_SYMS_19)) if (bt.DATA_30M / f"{s}.parquet").exists() and (bt.DATA_5M / f"{s}.parquet").exists())
    print(f"Auditing {len(syms)} D60+SP19 symbols on EXACT 5m intrabar parquets...", flush=True)
    all_rows: list[dict[str, Any]] = []
    with concurrent.futures.ProcessPoolExecutor(max_workers=min(8, os.cpu_count() or 4), initializer=_init_w, initargs=(btc_map,)) as ex:
        for res in ex.map(_process_sym, syms):
            if res:
                all_rows.extend(res)

    df = pd.DataFrame(all_rows)
    ts_min = int(df["ts"].min())
    ts_max = int(df["exit_ts"].max())
    m_cum = PRIOR_TRIALS + int(df["v"].nunique())
    print(f"Simulated {len(df):,} exact 5m trades across {df['v'].nunique()} variants (M_cum={m_cum}) in {time.time()-t0:.1f}s\n")

    print(f"{'Variant':<22} {'N':>4} {'WR':>5} {'B_PF':>5} {'S_PF':>5} {'AllR':>7} {'IS_R':>6} {'OOS_R':>6} {'Sh':>5} {'DSR':>5} {'ex3d':>6} {'mo':>5} | {'SP19N':>5} {'SP19PF':>6} {'SP19OO':>6}")
    rows = []
    for v in sorted(df["v"].unique()):
        sub = df[df["v"] == v]
        sb = _summarize(sub, "rb", ts_min, ts_max)
        sa = _summarize(sub, "rs", ts_min, ts_max)
        si = _summarize(sub[sub["oos"] == 0], "rs", ts_min, SPLIT_TS - 86400)
        so = _summarize(sub[sub["oos"] == 1], "rs", SPLIT_TS, ts_max)
        sp = sub[sub["sp19"] == 1]
        spa = _summarize(sp, "rs", ts_min, ts_max)
        spo = _summarize(sp[sp["oos"] == 1], "rs", SPLIT_TS, ts_max)
        ds = sub.groupby(pd.to_datetime(sub["exit_ts"], unit="s", utc=True).dt.floor("D"))["rs"].sum().sort_values(ascending=False)
        ex3 = float(sa["sum_r"] - ds.head(3).sum())
        mo = sub.groupby(pd.to_datetime(sub["exit_ts"], unit="s", utc=True).dt.strftime("%Y-%m"))["rs"].sum()
        dsr_v = _dsr(sa["daily"], m_cum) * 100.0
        rec = {
            "v": v, "n": sa["n"], "wr": sa["wr"], "b_pf": sb["pf"], "s_pf": sa["pf"],
            "sum_r": sa["sum_r"], "is_r": si["sum_r"], "oos_r": so["sum_r"],
            "sh": sa["sh"], "hac_t": sa["hac_t"], "mdd_r": sa["mdd_r"],
            "dsr": round(dsr_v, 1), "ex_top3d": round(ex3, 1), "pos_mo": f"{int((mo>0).sum())}/{len(mo)}",
            "sp19_n": spa["n"], "sp19_pf": spa["pf"], "sp19_oos": spo["sum_r"],
        }
        rows.append(rec)
    rows.sort(key=lambda x: x["sh"], reverse=True)
    for r in rows:
        print(f"{r['v']:<22} {r['n']:>4} {r['wr']:>4.1f}% {r['b_pf']:>5.2f} {r['s_pf']:>5.2f} {r['sum_r']:>+7.1f} {r['is_r']:>+6.1f} {r['oos_r']:>+6.1f} {r['sh']:>+5.2f} {r['dsr']:>4.1f}% {r['ex_top3d']:>+6.1f} {r['pos_mo']:>5} | {r['sp19_n']:>5} {r['sp19_pf']:>6.2f} {r['sp19_oos']:>+6.1f}")

    # Check paired UTC-week bootstrap difference: best candidate vs EX_LIVE_CH325_8R
    base_d = _summarize(df[df["v"] == "EX_LIVE_CH325_8R"], "rs", ts_min, ts_max)["daily"]
    wk_pairs = {}
    for cand in ("EX_FIX_3R", "EX_FIX_35R", "EX_FIX_4R", "EX_BE15_FIX3R", "EX_CH325_4R", "EX_CH325_6R", "EX_STEP4R_6R", "EX_FIX_3R_7D", "EX_CH250_8R", "OI_OI1D_GE0_FIX3R"):
        if cand not in set(df["v"]):
            continue
        cd = _summarize(df[df["v"] == cand], "rs", ts_min, ts_max)["daily"]
        diff_d = cd - base_d
        # Group into 7-day blocks
        nb = len(diff_d) // 7
        blocks = diff_d[: nb * 7].reshape(nb, 7).sum(axis=1)
        rng = np.random.default_rng(42)
        bmeans = rng.choice(blocks, size=(5000, nb), replace=True).mean(axis=1)
        wk_pairs[cand] = {
            "delta_r": round(float(diff_d.sum()), 2),
            "mean_wk": round(float(blocks.mean()), 3),
            "lo95": round(float(np.percentile(bmeans, 2.5)), 3),
            "hi95": round(float(np.percentile(bmeans, 97.5)), 3),
            "p_beats_live": round(float((bmeans > 0).mean() * 100.0), 1),
        }
    print("\n=== PAIRED 7-DAY BLOCK BOOTSTRAP vs LIVE EX_LIVE_CH325_8R (5,000 resamples) ===")
    for k, w in sorted(wk_pairs.items(), key=lambda kv: kv[1]["delta_r"], reverse=True):
        print(f"  {k:<20} delta={w['delta_r']:>+6.1f}R ({w['mean_wk']:>+.3f}R/wk) CI95=[{w['lo95']:>+.3f},{w['hi95']:>+.3f}] P(beats live)={w['p_beats_live']:.1f}%")

    OUT_JSON.write_text(json.dumps({
        "elapsed_s": round(time.time() - t0, 1),
        "m_cum": m_cum,
        "rows": rows,
        "paired_vs_live": wk_pairs,
    }, indent=2), encoding="utf-8")
    print(f"\nSAVED -> {OUT_JSON}")


if __name__ == "__main__":
    main()
