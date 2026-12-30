"""Stage 2 structural alpha discovery (1H / 4H / high-selectivity 30M) with:
- Unconditional random/periodic SHORT & BEAR-SHORT baselines (separating true alpha from bear drift!)
- Structural stop floor (>=1.8% / >=2.0%) so fees are ~0.06-0.12R, not 0.30R noise.
- Exact Left-Circle SFP Sweep (30M/1H short-liq sweeps 48h high -> stalls -> closes back below!).
- Exact Right-Circle Lower-High Retest (prior spike + dump -> retrace 38-78% -> stalls -> breaks down!).
- High-conviction 1H/4H microstructure confluence (spot/perp div, whale/retail LS div, OI reload,
  funding extreme, perp premium z-score blowout, cross-sectional RS fade, bn_share single-venue vs broad liq).
- Exact cumulative M_TRIALS tracking (prior 28 + Stage 1 22 + Stage 2 N).
"""
from __future__ import annotations

import json
import math
import pickle
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from coinglass_live_3058.engine import RAY1D_D60_SYMS
from research.squeeze_stall_and_micro_alpha import (
    SPLIT_TS,
    _detect_sqz_stall,
    _dsr,
    _holm_bh,
    _rolling_max_prev,
    _rolling_min_prev,
    _rolling_z,
    _run_sym_signals,
    _sim_trade,
    _summarize,
)

np.seterr(divide="ignore", invalid="ignore")
CACHE_PATH = ROOT / "research" / "_hf_cache_407.pkl"
OUT_JSON = ROOT / "research" / "out_stage2_structural_alpha.json"
PRIOR_TRIALS = 50  # 28 godmode + 22 stage1


def _run_tf(
    idxs: np.ndarray,
    side: int,
    sl_arr: np.ndarray,
    s: dict,
    sym: str,
    d60: int,
    name: str,
    tp_r: float = 3.0,
    max_bars: int = 48,
    chand_mult: float = 0.0,
    chand_arm_r: float = 2.0,
    sl_min_pct: float = 0.018,
    sl_max_pct: float = 0.08,
    cooldown: int = 6,
) -> list[dict]:
    op = s["op"].astype(np.float64)
    hi = s["hi"].astype(np.float64)
    lo = s["lo"].astype(np.float64)
    cl = s["cl"].astype(np.float64)
    atr = s["atr"].astype(np.float64)
    fbp = s["fbp"].astype(np.float64)
    ts = s["ts"]
    out = []
    busy = -1
    for i in idxs:
        ii = int(i)
        if ii <= busy:
            continue
        res = _sim_trade(
            ii, side, float(sl_arr[ii]), op, hi, lo, cl, atr, fbp, ts,
            tp_r=tp_r, max_bars=max_bars, chand_mult=chand_mult, chand_arm_r=chand_arm_r,
            sl_min_pct=sl_min_pct, sl_max_pct=sl_max_pct,
        )
        if res is None:
            continue
        rb, rs, ex_i, rsn = res
        busy = ex_i + cooldown
        ets = int(ts[ii + 1])
        out.append({
            "h": name, "sym": sym, "side": "S" if side < 0 else "L", "d60": d60,
            "ts": ets, "exit_ts": int(ts[ex_i]), "oos": int(ets >= SPLIT_TS),
            "rb": rb, "rs": rs, "rsn": rsn,
            "sl_pct": abs(float(sl_arr[ii]) - float(op[ii + 1])) / float(op[ii + 1]),
        })
    return out


def _detect_sfp_sweep_stall(
    op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray,
    atr: np.ndarray, z: np.ndarray, lookback: int = 48, z_thr: float = 2.0, max_wait: int = 8
) -> tuple[np.ndarray, np.ndarray]:
    """Left circle SFP: short-liq spike sweeps prior lookback high, then closes back BELOW that swept high."""
    n = len(cl)
    zf = np.nan_to_num(z, nan=0.0)
    prev_hi = _rolling_max_prev(hi, lookback)
    trig = np.zeros(n, dtype=bool)
    sl_px = np.full(n, np.nan, dtype=np.float64)
    last_t = -999
    imp = np.flatnonzero((zf >= z_thr) & (hi > prev_hi) & np.isfinite(prev_hi) & np.isfinite(atr) & (atr > 0))
    for k in imp:
        if k < lookback + 5 or k >= n - 3:
            continue
        lvl = float(prev_hi[k])
        pk = float(hi[k])
        ak = float(atr[k])
        # Immediate close-back below swept high (sfp) or within max_wait bars
        for t in range(k, min(n - 2, k + max_wait) + 1):
            if t <= last_t:
                continue
            pk = max(pk, float(hi[t]))
            if pk > lvl + 4.0 * ak:  # runaway breakout, abort
                break
            if float(cl[t]) < lvl and float(cl[t]) < float(op[t]) and (t == k or zf[t] < 1.5):
                trig[t] = True
                sl_px[t] = pk + 0.25 * float(atr[t] if np.isfinite(atr[t]) and atr[t] > 0 else ak)
                last_t = t
                break
    return np.flatnonzero(trig), sl_px


def _detect_lh_retest_stall(
    op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray,
    atr: np.ndarray, z: np.ndarray, z_thr: float = 2.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Right circle: after a peak H0 (with short-liq spike) & drop >= 2.2*ATR, price bounces into
    38.2-82% retrace zone making a STRICT LOWER HIGH with >=2 small stall bars, then breaks down."""
    n = len(cl)
    zf = np.nan_to_num(z, nan=0.0)
    trig = np.zeros(n, dtype=bool)
    sl_px = np.full(n, np.nan, dtype=np.float64)
    hi48 = _rolling_max_prev(hi, 48)
    lo24 = _rolling_min_prev(lo, 24)
    # Vectorized proxy for exact causal lower-high retest after dump:
    # 1) Recent 24h low was >= 2.2*ATR below prior 48h high
    # 2) Current bar sits inside 38-82% retrace of (hi48 - lo24), strictly below hi48
    # 3) Within last 8 bars there was a short-liq spike (sz >= z_thr)
    # 4) Price stalled for 2 bars (hi <= max(hi[t-2:t+1]) < hi48) and now prints normal red close < min(lo[t-2:t])
    span = hi48 - lo24
    retrace = (hi - lo24) / np.where(span > 0, span, np.nan)
    sz_max8 = pd.Series(zf).rolling(8, min_periods=1).max().to_numpy(np.float64)
    lo2_prev = _rolling_min_prev(lo, 2)
    hi6_prev = _rolling_max_prev(hi, 6)
    cond = (
        np.isfinite(span) & np.isfinite(atr) & (atr > 0)
        & (span >= 2.2 * atr)
        & (retrace >= 0.382) & (retrace <= 0.85)
        & (hi < hi48) & (hi6_prev < hi48)
        & (sz_max8 >= z_thr) & (zf < 1.25)
        & (cl < op) & np.isfinite(lo2_prev) & (cl < lo2_prev)
    )
    idxs = np.flatnonzero(cond)
    sl_arr = np.maximum(hi, hi6_prev) + 0.25 * atr
    return idxs, sl_arr


def main() -> None:
    t0 = time.time()
    with CACHE_PATH.open("rb") as f:
        cache = pickle.load(f)
    c30, c1, c4 = cache["c30"], cache["c1"], cache["c4"]
    ac_map = cache["ac_map"]
    crypto_syms = sorted([s for s, ac in ac_map.items() if ac == "CRYPTO" and s in c4 and s in c1])

    # BTC 4H context (causal)
    b4 = c4["BTC"]
    b4_ts = b4["ts"]
    b4_cl = b4["cl"].astype(np.float64)
    b4_s275 = b4["ma"]["SMA275"].astype(np.float64)
    b4_ret4h = pd.Series(b4_cl).pct_change(1).to_numpy(np.float64)
    b4_ret24h = pd.Series(b4_cl).pct_change(6).to_numpy(np.float64)
    b4_bear = dict(zip(b4_ts.tolist(), (b4_cl < b4_s275).tolist()))
    b4_r1 = dict(zip(b4_ts.tolist(), b4_ret4h.tolist()))
    b4_r6 = dict(zip(b4_ts.tolist(), b4_ret24h.tolist()))

    trades: list[dict] = []
    all_ts_min, all_ts_max = 10**12, 0

    for sym in crypto_syms:
        d60 = int(sym in RAY1D_D60_SYMS)

        # ================== 4H SCALE ==================
        s4 = c4[sym]
        ts4 = s4["ts"]
        if len(ts4) < 350:
            continue
        all_ts_min = min(all_ts_min, int(ts4[0]))
        all_ts_max = max(all_ts_max, int(ts4[-1]))
        op4, hi4, lo4, cl4 = [s4[k].astype(np.float64) for k in ("op", "hi", "lo", "cl")]
        atr4 = s4["atr"].astype(np.float64)
        sz4 = np.nan_to_num(s4["sz"], nan=0.0).astype(np.float64)
        lz4 = np.nan_to_num(s4["lz"], nan=0.0).astype(np.float64)
        fd4, sd4 = s4["fd4h"].astype(np.float64), s4["sd4h"].astype(np.float64)
        sp_imb4 = s4["sp_imb1"].astype(np.float64)
        prem4 = s4["prem_c"].astype(np.float64)
        fbp4 = s4["fbp"].astype(np.float64)
        oi4 = s4["oi4h"].astype(np.float64)
        oi1d4 = s4["oi1d"].astype(np.float64)
        gls4, tls4, lsr4 = s4["global_ls"].astype(np.float64), s4["taker_ls"].astype(np.float64), s4["ls_ratio"].astype(np.float64)
        bn_sh4 = s4["bn_share"].astype(np.float64)
        exc4 = s4["ex_count"].astype(np.float64)
        rsi4 = s4["rsi"].astype(np.float64)
        s275_4 = s4["ma"]["SMA275"].astype(np.float64)
        e233_4 = s4["ma"]["EMA233"].astype(np.float64)
        e89_4 = s4["ma"]["EMA89"].astype(np.float64)
        bear4 = np.isfinite(s275_4) & (cl4 < s275_4)
        lo1_4 = np.roll(lo4, 1); lo1_4[0] = np.nan
        hi1_4 = np.roll(hi4, 1); hi1_4[0] = np.nan
        hi12_4 = _rolling_max_prev(hi4, 12)
        hi6_4 = _rolling_max_prev(hi4, 6)
        hi3_4 = _rolling_max_prev(hi4, 3)
        lo3_4 = _rolling_min_prev(lo4, 3)
        lo6_4 = _rolling_min_prev(lo4, 6)
        bb4_bear = np.array([bool(b4_bear.get(int(t), False)) for t in ts4], dtype=bool)
        btc_r1_4 = np.array([b4_r1.get(int(t), np.nan) for t in ts4], dtype=np.float64)
        btc_r6_4 = np.array([b4_r6.get(int(t), np.nan) for t in ts4], dtype=np.float64)

        # Baselines: deterministic periodic entry every 36 4H bars (6d)
        base_idx = np.arange(300, len(ts4) - 5, 36)
        base_sl_s = cl4 + 2.0 * atr4
        base_sl_l = cl4 - 2.0 * atr4
        trades.extend(_run_tf(base_idx, -1, base_sl_s, s4, sym, d60, "B0_RAND_SHORT_ALL_4H", tp_r=3.0, max_bars=48, sl_min_pct=0.015, sl_max_pct=0.12))
        trades.extend(_run_tf(base_idx[bear4[base_idx]], -1, base_sl_s, s4, sym, d60, "B1_RAND_SHORT_BEAR_4H", tp_r=3.0, max_bars=48, sl_min_pct=0.015, sl_max_pct=0.12))
        trades.extend(_run_tf(base_idx, +1, base_sl_l, s4, sym, d60, "B2_RAND_LONG_ALL_4H", tp_r=3.0, max_bars=48, sl_min_pct=0.015, sl_max_pct=0.12))

        # 4H Squeeze-Stall (both unfiltered and BTC-bear/asset-bear)
        sq4_i, sq4_sl = _detect_sqz_stall(-1, op4, hi4, lo4, cl4, atr4, sz4, z_thr=1.75, max_wait=6, use_liq=True)
        trades.extend(_run_tf(sq4_i, -1, sq4_sl, s4, sym, d60, "S4_SQZ_STALL_ALL_3R", tp_r=3.0, max_bars=48, sl_min_pct=0.015, sl_max_pct=0.10))
        trades.extend(_run_tf(sq4_i[bear4[sq4_i]], -1, sq4_sl, s4, sym, d60, "S4_SQZ_STALL_BEAR_3R", tp_r=3.0, max_bars=48, sl_min_pct=0.015, sl_max_pct=0.10))
        trades.extend(_run_tf(sq4_i[bear4[sq4_i]], -1, sq4_sl, s4, sym, d60, "S4_SQZ_STALL_BEAR_CH6R", tp_r=6.0, max_bars=72, chand_mult=2.5, chand_arm_r=2.0, sl_min_pct=0.015, sl_max_pct=0.10))

        # 4H SFP Sweep (left circle on 4H!)
        sfp4_i, sfp4_sl = _detect_sfp_sweep_stall(op4, hi4, lo4, cl4, atr4, sz4, lookback=18, z_thr=1.75, max_wait=4)
        trades.extend(_run_tf(sfp4_i, -1, sfp4_sl, s4, sym, d60, "S4_SFP_SWEEP_ALL_3R", tp_r=3.0, max_bars=48, sl_min_pct=0.015, sl_max_pct=0.10))
        trades.extend(_run_tf(sfp4_i[bear4[sfp4_i]], -1, sfp4_sl, s4, sym, d60, "S4_SFP_SWEEP_BEAR_3R", tp_r=3.0, max_bars=48, sl_min_pct=0.015, sl_max_pct=0.10))

        # 4H Broad multi-exchange liq flush vs single-venue wick
        broad_s_i = np.flatnonzero((sz4 >= 2.0) & (exc4 >= 4) & (bn_sh4 < 0.85) & (cl4 < op4) & np.isfinite(lo1_4) & (cl4 < lo1_4) & bear4)
        trades.extend(_run_tf(broad_s_i, -1, np.maximum(hi4, hi3_4) + 0.25 * atr4, s4, sym, d60, "M4_BROAD_LIQ_BRK_BEAR", tp_r=3.0, max_bars=48))

        # 4H Spot/Perp Divergence at 48h (12-bar) high
        m_sp = (
            np.isfinite(hi12_4) & (hi4 >= hi12_4) & (fd4 > 0) & (sd4 < 0) & (sp_imb4 < 0)
            & (cl4 < op4) & np.isfinite(lo1_4) & (cl4 < lo1_4) & np.isfinite(atr4)
        )
        trades.extend(_run_tf(np.flatnonzero(m_sp), -1, np.maximum(hi4, hi3_4) + 0.25 * atr4, s4, sym, d60, "M4_SPOT_PERP_DIV_S", tp_r=3.0, max_bars=48))

        # 4H Perp Premium Z-score blowout (14d = 84 bars)
        prem4_z = _rolling_z(prem4, 84, 30)
        m_pr = np.isfinite(prem4_z) & (prem4_z >= 2.5) & (cl4 < op4) & np.isfinite(lo1_4) & (cl4 < lo1_4) & np.isfinite(atr4)
        trades.extend(_run_tf(np.flatnonzero(m_pr), -1, np.maximum(hi4, hi3_4) + 0.25 * atr4, s4, sym, d60, "M4_PREM_Z_FADE_S", tp_r=3.0, max_bars=48))
        trades.extend(_run_tf(np.flatnonzero(m_pr & bear4), -1, np.maximum(hi4, hi3_4) + 0.25 * atr4, s4, sym, d60, "M4_PREM_Z_FADE_BEAR", tp_r=3.0, max_bars=48))

        # 4H Retail/Whale LS divergence
        gls4_z = _rolling_z(gls4, 84, 30)
        lsr4_med = pd.Series(lsr4).shift(1).rolling(84, min_periods=30).median().to_numpy(np.float64)
        m_cw = np.isfinite(gls4_z) & (gls4_z >= 1.8) & np.isfinite(lsr4_med) & (lsr4 < lsr4_med) & (tls4 < 0.90) & np.isfinite(lo3_4) & (cl4 < lo3_4) & (cl4 < op4)
        trades.extend(_run_tf(np.flatnonzero(m_cw), -1, np.maximum(hi4, hi6_4) + 0.25 * atr4, s4, sym, d60, "M4_CROWD_WHALE_DIV_S", tp_r=3.0, max_bars=48))

        # 4H OI Trap Reload (oi1d >= +8%, fd4 < 0, breakdown)
        m_oi = np.isfinite(oi1d4) & (oi1d4 >= 8.0) & (fd4 < 0) & np.isfinite(lo3_4) & (cl4 < lo3_4) & (cl4 < op4)
        trades.extend(_run_tf(np.flatnonzero(m_oi), -1, np.maximum(hi4, hi6_4) + 0.25 * atr4, s4, sym, d60, "M4_OI_TRAP_RELOAD_S", tp_r=3.0, max_bars=48))

        # 4H Funding Extreme Crowding Break (30d = 180 bars)
        fbp4_z = _rolling_z(fbp4, 180, 60)
        m_fd = np.isfinite(fbp4_z) & (fbp4_z >= 2.2) & (fbp4 > 0.75) & np.isfinite(e89_4) & (cl4 < e89_4) & np.isfinite(lo3_4) & (cl4 < lo3_4) & (cl4 < op4)
        trades.extend(_run_tf(np.flatnonzero(m_fd), -1, np.maximum(hi4, hi6_4) + 0.25 * atr4, s4, sym, d60, "M4_FUND_EXTREME_BRK_S", tp_r=3.0, max_bars=48))

        # 4H Cross-Sectional Relative-Strength Spike Fade (BTC red & weak, alt spiked >=+8% excess 24h)
        ret24_4 = pd.Series(cl4).pct_change(6).to_numpy(np.float64)
        ex24_4 = ret24_4 - btc_r6_4
        m_rs = bb4_bear & (btc_r1_4 <= -0.01) & np.isfinite(ex24_4) & (ex24_4 >= 0.08) & (cl4 < op4) & np.isfinite(lo1_4) & (cl4 < lo1_4) & np.isfinite(atr4)
        trades.extend(_run_tf(np.flatnonzero(m_rs), -1, np.maximum(hi4, hi3_4) + 0.25 * atr4, s4, sym, d60, "M4_XS_BTC_DROP_FADE_S", tp_r=3.0, max_bars=48))

        # 4H Short-Liq Squeeze in STRONG BEAR -> Failure to reclaim EMA89 (direct trend-continuation!)
        sz4_m3 = pd.Series(sz4).rolling(3, min_periods=1).max().to_numpy(np.float64)
        m_e89_sqz = bear4 & bb4_bear & (sz4_m3 >= 1.75) & np.isfinite(e89_4) & (hi4 >= e89_4 * 0.995) & (cl4 < e89_4) & (cl4 < op4) & np.isfinite(lo1_4) & (cl4 < lo1_4)
        trades.extend(_run_tf(np.flatnonzero(m_e89_sqz), -1, np.maximum(hi4, hi3_4) + 0.25 * atr4, s4, sym, d60, "M4_SQZ_E89_REJ_BEAR", tp_r=3.0, max_bars=48))

        # 4H Long-Liq Flush Capitulation Reclaim (check if ANY long-liq edge exists on 4H!)
        lz4_m2 = pd.Series(lz4).rolling(2, min_periods=1).max().to_numpy(np.float64)
        m_llq_l = (lz4_m2 >= 2.5) & (cl4 > op4) & np.isfinite(hi1_4) & (cl4 > hi1_4) & (oi4 < 0) & np.isfinite(atr4)
        trades.extend(_run_tf(np.flatnonzero(m_llq_l), +1, np.minimum(lo4, _rolling_min_prev(lo4, 3)) - 0.25 * atr4, s4, sym, d60, "M4_LLQ_CAPIT_RECL_L", tp_r=3.0, max_bars=48))

        # ================== 1H SCALE ==================
        s1 = c1[sym]
        ts1 = s1["ts"]
        if len(ts1) < 1200:
            continue
        op1, hi1, lo1, cl1 = [s1[k].astype(np.float64) for k in ("op", "hi", "lo", "cl")]
        atr1 = s1["atr"].astype(np.float64)
        sz1 = np.nan_to_num(s1["sz"], nan=0.0).astype(np.float64)
        oi1 = s1["oi4h"].astype(np.float64)
        sd1 = s1["sd4h"].astype(np.float64)
        s1100_1 = s1["ma"]["SMA1100"].astype(np.float64)
        e233_1 = s1["ma"]["EMA233"].astype(np.float64)
        bear1 = np.isfinite(s1100_1) & np.isfinite(e233_1) & (cl1 < s1100_1) & (cl1 < e233_1)

        # 1H High-Selectivity Squeeze Stall (sz >= 2.2)
        sq1_i, sq1_sl = _detect_sqz_stall(-1, op1, hi1, lo1, cl1, atr1, sz1, z_thr=2.2, max_wait=8, use_liq=True)
        trades.extend(_run_tf(sq1_i[bear1[sq1_i]], -1, sq1_sl, s1, sym, d60, "S1_SQZ22_STALL_BEAR_3R", tp_r=3.0, max_bars=72, sl_min_pct=0.018, sl_max_pct=0.08, cooldown=8))
        trades.extend(_run_tf(sq1_i[bear1[sq1_i] & (np.nan_to_num(oi1[sq1_i], nan=99.0) <= 0.0)], -1, sq1_sl, s1, sym, d60, "S1_SQZ22_OI0_BEAR_3R", tp_r=3.0, max_bars=72, sl_min_pct=0.018, sl_max_pct=0.08, cooldown=8))
        trades.extend(_run_tf(sq1_i[bear1[sq1_i] & (np.nan_to_num(sd1[sq1_i], nan=0.0) < 0)], -1, sq1_sl, s1, sym, d60, "S1_SQZ22_SPOT_BEAR_3R", tp_r=3.0, max_bars=72, sl_min_pct=0.018, sl_max_pct=0.08, cooldown=8))

        # 1H Exact Left-Circle SFP Sweep (48h high sweep by short-liq >= 2.2 -> close back below!)
        sfp1_i, sfp1_sl = _detect_sfp_sweep_stall(op1, hi1, lo1, cl1, atr1, sz1, lookback=48, z_thr=2.2, max_wait=6)
        trades.extend(_run_tf(sfp1_i, -1, sfp1_sl, s1, sym, d60, "S1_SFP48_Z22_ALL_3R", tp_r=3.0, max_bars=72, sl_min_pct=0.018, sl_max_pct=0.08, cooldown=8))
        trades.extend(_run_tf(sfp1_i[bear1[sfp1_i]], -1, sfp1_sl, s1, sym, d60, "S1_SFP48_Z22_BEAR_3R", tp_r=3.0, max_bars=72, sl_min_pct=0.018, sl_max_pct=0.08, cooldown=8))

        # 1H Exact Right-Circle Lower-High Retest Stall
        lh1_i, lh1_sl = _detect_lh_retest_stall(op1, hi1, lo1, cl1, atr1, sz1, z_thr=2.0)
        trades.extend(_run_tf(lh1_i[bear1[lh1_i]], -1, lh1_sl, s1, sym, d60, "S1_LH_RETEST_BEAR_3R", tp_r=3.0, max_bars=72, sl_min_pct=0.018, sl_max_pct=0.08, cooldown=8))

        # ================== 30M HIGH-SELECTIVITY SFP SWEEP (Exact Screenshot TF!) ==================
        s30 = c30[sym]
        if len(s30["ts"]) >= 2400:
            op3, hi3, lo3, cl3 = [s30[k].astype(np.float64) for k in ("op", "hi", "lo", "cl")]
            atr3 = s30["atr"].astype(np.float64)
            sz3 = np.nan_to_num(s30["sz"], nan=0.0).astype(np.float64)
            s2200_3 = s30["ma"]["s2200"].astype(np.float64)
            e233_3 = s30["ma"]["e233"].astype(np.float64)
            bear3 = np.isfinite(s2200_3) & np.isfinite(e233_3) & (cl3 < s2200_3) & (cl3 < e233_3)
            sfp3_i, sfp3_sl = _detect_sfp_sweep_stall(op3, hi3, lo3, cl3, atr3, sz3, lookback=96, z_thr=2.5, max_wait=8)
            trades.extend(_run_tf(sfp3_i[bear3[sfp3_i]], -1, sfp3_sl, s30, sym, d60, "S30_SFP48H_Z25_BEAR", tp_r=3.0, max_bars=96, sl_min_pct=0.018, sl_max_pct=0.08, cooldown=12))

    df = pd.DataFrame(trades)
    print(f"Stage 2 simulated {len(df):,} trades across {df['h'].nunique()} hypotheses in {time.time()-t0:.1f}s")

    hyp_names = sorted(df["h"].unique())
    m_all = PRIOR_TRIALS + len(hyp_names)
    reports = []
    pvals = []
    for h in hyp_names:
        sub = df[df["h"] == h]
        sa = _summarize(sub, "rs", all_ts_min, all_ts_max)
        si = _summarize(sub[sub["oos"] == 0], "rs", all_ts_min, SPLIT_TS - 86400)
        so = _summarize(sub[sub["oos"] == 1], "rs", SPLIT_TS, all_ts_max)
        sb = _summarize(sub, "rb", all_ts_min, all_ts_max)
        d6 = sub[sub["d60"] == 1]
        d6a = _summarize(d6, "rs", all_ts_min, all_ts_max)
        d6o = _summarize(d6[d6["oos"] == 1], "rs", SPLIT_TS, all_ts_max)
        pvals.append(sa["p1"])
        dsr_cum = _dsr(sa["daily"], m_all)
        reports.append({
            "h": h,
            "base_all": {k: v for k, v in sb.items() if k != "daily"},
            "stress_all": {k: v for k, v in sa.items() if k != "daily"},
            "stress_is": {k: v for k, v in si.items() if k != "daily"},
            "stress_oos": {k: v for k, v in so.items() if k != "daily"},
            "d60_stress_all": {k: v for k, v in d6a.items() if k != "daily"},
            "d60_stress_oos": {k: v for k, v in d6o.items() if k != "daily"},
            "dsr_cum": round(dsr_cum * 100.0, 1),
        })
    holm, bh = _holm_bh(pvals)
    for r, hp, bp in zip(reports, holm, bh):
        r["holm_p"] = round(hp, 4)
        r["bh_q"] = round(bp, 4)
    reports.sort(key=lambda x: x["stress_all"]["sh"], reverse=True)

    OUT_JSON.write_text(json.dumps({
        "elapsed_s": round(time.time() - t0, 1),
        "m_cum_trials": m_all,
        "split_utc": "2026-06-01T00:00:00Z",
        "reports": reports,
    }, indent=2), encoding="utf-8")

    print(f"\n=== STAGE 2 RANKED BY STRESSED SHARPE (M_cum={m_all}, 24bp + 0.15R stop-slip + funding) ===")
    print(f"{'Hypothesis':<26} {'N':>5} {'WR':>5} {'B_PF':>5} {'S_PF':>5} {'AllR':>7} {'IS_R':>7} {'OOS_R':>7} {'Sh':>5} {'HAC':>5} {'Holm':>6} {'DSR':>5} | {'D60N':>4} {'D60PF':>5} {'D60OOS':>7}")
    for r in reports:
        b, a, si, so, d6, d6o = r["base_all"], r["stress_all"], r["stress_is"], r["stress_oos"], r["d60_stress_all"], r["d60_stress_oos"]
        print(f"{r['h']:<26} {a['n']:>5} {a['wr']:>4.1f}% {b['pf']:>5.2f} {a['pf']:>5.2f} {a['sum_r']:>+7.1f} {si['sum_r']:>+7.1f} {so['sum_r']:>+7.1f} {a['sh']:>+5.2f} {a['hac_t']:>+5.2f} {r['holm_p']:>6.3f} {r['dsr_cum']:>4.1f}% | {d6['n']:>4} {d6['pf']:>5.2f} {d6o['sum_r']:>+7.1f}")


if __name__ == "__main__":
    main()
