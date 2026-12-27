"""Overnight /goal Study 1: Revisit ALL User Ideas & Unexplored Dimensions (ALL33, 542d, Exact 8h Funding).

Covers:
  1. L1 SP_SMA2200 extra dimensions: OV25 vs ALL33, exit grid (CHAND 2.75..4.0, TP 6..12, BE@1.5, PARTIAL_2R_CHAND, max_hold 3d/5d/7d/10d),
     OI threshold plateau, Day-of-Week / NO_SAT / WKDY, cross-TF 4H S275, multi-Z (1d/3d/6d/14d), MKT_IMB_24H!
  2. L2 BRK4H_S275 extra dimensions: V0 vs V1(vol>sp) vs VPREV(vol>prev), BAND [0.25,1.50]%, SL 2.5A..4.0A,
     FIXED_2R/2.5R/3R/CHAND/PARTIAL_2R_CHAND, OI1d<0, BTC_FCVD7D>=0, CD12, multi-Z (3d/6d/14d)!
  3. L3b VWAP4H_S275_W9_BAND ROBUSTNESS & MULTI-TF PLATEAU:
     - Timeframes: 1H, 2H, 4H, 6H, 8H (is it real structural physics or a 4H fluke?)
     - Anchors: UTC day vs 48h rolling vs UTC week
     - Threshold plateaus: VWAP band, BRK band, B_F7 thresh, OI1d thresh, SL/TP/PARTIAL/CD12
  4. Prior User Standalone Ideas (re-tested with exact 8h funding & 3.5A floor — no tight-SL suicide!):
     - Idea #40-41: Liq Candle >=40%/50% recovery + next bar close past Open (30m S2200 & 4H S275)
     - Idea #48: POC Proxy break (body-mid / HLC3 of liq candle) on 4H S275
     - Idea #58: Spot vs Futures CVD Divergence swing on 4H S275
     - Idea #66: Tight 1-2% spike range continuation on 4H S275
     - NEW: 6H & 8H S275 Multi-Watch Liq Breakout (lower fees, cleaner sweeps, zero overlap!)
"""
from __future__ import annotations

import math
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

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA_OI_DIR, OV19, sim_30m_chand8
from research.opt_4h_breakout_multidim_all33 import ALL33, pack
from research.rea_double_liq_vwap_and_cooldown import sim_cooldown_c8
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import compute_rolling_vwap_z, compute_utc_vwap_z, resample_pre_n, resample_tf, sim_trail_costs
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, fetch_pre_30m, sma_dist_pct

EXTRA6 = ("ARB", "ETC", "INJ", "OP", "SEI", "SUI")
OV25 = set(OV19) | set(EXTRA6)


def compute_weekly_vwap_z(ts: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, qv: np.ndarray) -> np.ndarray:
    """Exact causal UTC-week (Mon 00:00Z) anchored VWAP Z-score."""
    tp = (hi + lo + cl) / 3.0
    vol = np.where((tp > 0) & (qv > 0), qv / tp, 0.0)
    wks = (ts // 86400 + 3) // 7  # ISO Mon-Sun week index
    n = len(ts)
    vz = np.full(n, np.nan)
    cv = cpv = cp2v = 0.0
    prev_w = -1
    for i in range(n):
        w = int(wks[i])
        if w != prev_w:
            cv = cpv = cp2v = 0.0
            prev_w = w
        v = float(vol[i]); p = float(tp[i])
        cv += v; cpv += p * v; cp2v += p * p * v
        if cv > 0:
            mu = cpv / cv
            var = max(0.0, cp2v / cv - mu * mu)
            sd = math.sqrt(var)
            vz[i] = (cl[i] - mu) / sd if sd > 1e-12 else 0.0
    return vz


def sim_exit_flex(
    op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, ts: np.ndarray, fbp: np.ndarray,
    ei: int, side: str, sl_px: float, atr_e: float, mode: str, max_bars: int = 120,
) -> tuple[float, float, float, int]:
    """Flexible causal SL-first simulator supporting FIXED_xR, CHAND_m_TPt, and PARTIAL_2R_CHAND (50% @ 2R, BE+trail runner)."""
    sgn = 1.0 if side == "long" else -1.0
    ep = float(op[ei])
    risk = (ep - sl_px) * sgn
    if risk <= 1e-12:
        return float("nan"), float("nan"), float("nan"), int(ts[ei])
    is_partial = (mode == "PARTIAL_2R_CHAND")
    tp_r = 999.0; tr_at = 999.0; tr_atr = 0.0; floor_r = -99.0; be_at = 999.0
    if mode.startswith("FIXED_"):
        tp_r = float(mode.replace("FIXED_", "").replace("R", ""))
    elif mode.startswith("CHAND_"):
        parts = mode.split("_")
        tr_atr = float(parts[1]); tp_r = float(parts[2].replace("TP", "")); tr_at = 2.0; floor_r = 0.5
    elif mode == "CHAND8":
        tr_atr = 3.25; tp_r = 8.0; tr_at = 2.0; floor_r = 0.5
    elif mode == "BE1.5_CHAND3.25_TP8":
        tr_atr = 3.25; tp_r = 8.0; tr_at = 2.0; floor_r = 0.5; be_at = 1.5
    elif is_partial:
        tp_r = 8.0; tr_atr = 3.25; tr_at = 2.0; floor_r = 0.0

    cur_sl = float(sl_px)
    tp_px = ep + sgn * tp_r * risk
    p2_px = ep + sgn * 2.0 * risk
    took_p2 = False
    best_px = ep
    fsum = 0.0
    end_i = min(len(ts) - 1, ei + max_bars - 1)
    exit_px = float(cl[end_i]); xt = int(ts[end_i]); hit_sl = False
    f_at_p2 = 0.0

    bar_sec = int(ts[1] - ts[0]) if len(ts) > 1 and int(ts[1] - ts[0]) > 0 else 14400
    for k in range(ei, end_i + 1):
        tk = int(ts[k])
        n_fev = ((tk + bar_sec - 1) // 28800) - ((tk - 1) // 28800)
        if n_fev > 0 and np.isfinite(fbp[k]):
            fsum += float(fbp[k]) * float(n_fev)
        bh, bl = float(hi[k]), float(lo[k])
        if (sgn > 0 and bl <= cur_sl) or (sgn < 0 and bh >= cur_sl):
            exit_px = cur_sl; xt = int(ts[k]); hit_sl = True; break
        if is_partial and not took_p2 and ((sgn > 0 and bh >= p2_px) or (sgn < 0 and bl <= p2_px)):
            took_p2 = True
            f_at_p2 = fsum
            cur_sl = max(cur_sl, ep) if sgn > 0 else min(cur_sl, ep)  # BE on runner
        if (sgn > 0 and bh >= tp_px) or (sgn < 0 and bl <= tp_px):
            exit_px = tp_px; xt = int(ts[k]); break
        if sgn > 0:
            if bh > best_px: best_px = bh
            mfe = (best_px - ep) / risk
            if mfe >= be_at: cur_sl = max(cur_sl, ep)
            if mfe >= tr_at:
                cand = max(best_px - tr_atr * atr_e, ep + floor_r * risk) if floor_r > -90 else best_px - tr_atr * atr_e
                cur_sl = max(cur_sl, cand)
        else:
            if bl < best_px: best_px = bl
            mfe = (ep - best_px) / risk
            if mfe >= be_at: cur_sl = min(cur_sl, ep)
            if mfe >= tr_at:
                cand = min(best_px + tr_atr * atr_e, ep - floor_r * risk) if floor_r > -90 else best_px + tr_atr * atr_e
                cur_sl = min(cur_sl, cand)

    sc = ep / risk
    if is_partial and took_p2:
        gr = 0.5 * 2.0 + 0.5 * ((exit_px - ep) * sgn / risk)
        fr = sgn * ((0.5 * f_at_p2 + 0.5 * fsum) / 10000.0) * sc
        slip_r = 0.5 * 0.15 if hit_sl else 0.0
    else:
        gr = (exit_px - ep) * sgn / risk
        fr = sgn * (fsum / 10000.0) * sc
        slip_r = 0.15 if hit_sl else 0.0
    base = gr - fr
    return float(base - 0.0004 * sc), float(base - 0.0010 * sc), float(base - 0.0020 * sc - slip_r), xt


def build_tf_cache(raw30: dict[str, pd.DataFrame], pre30: dict[str, np.ndarray], mult: int, bar_sec: int, z_win: int, ma_span: int) -> dict[str, Any]:
    cache: dict[str, Any] = {}
    b1d = max(1, 86400 // bar_sec)
    b3d = max(3, 3 * 86400 // bar_sec)
    b7d = max(6, 7 * 86400 // bar_sec)
    b14d = max(12, 14 * 86400 // bar_sec)
    for sym in ALL33:
        d = resample_tf(raw30[sym], mult, bar_sec)
        p = resample_pre_n(pre30[sym], mult)
        ts = d["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [d[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = d["fund_bp"].to_numpy(float)
        slq, llq = d["short_liq_usd"].to_numpy(float), d["long_liq_usd"].to_numpy(float)
        fd = d["fut_delta_usd"].to_numpy(float); sd_ = d["spot_delta_usd"].to_numpy(float)
        sqv = d["spot_qvol"].to_numpy(float); oi = d["oi_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, z_win); lz = fast_posmed_z(llq, z_win)
        sz3 = fast_posmed_z(slq, b3d); lz3 = fast_posmed_z(llq, b3d)
        sz14 = fast_posmed_z(slq, b14d); lz14 = fast_posmed_z(llq, b14d)
        _, _, vz_utc = compute_utc_vwap_z(ts, hi, lo, cl, qv)
        vz_r48 = compute_rolling_vwap_z(hi, lo, cl, qv, win=max(6, 2 * 86400 // bar_sec))
        vz_wk = compute_weekly_vwap_z(ts, hi, lo, cl, qv)
        fcvd7d = (pd.Series(fd).rolling(b7d, min_periods=max(2, b7d // 4)).sum()
                  / pd.Series(qv).rolling(b7d, min_periods=max(2, b7d // 4)).sum().replace(0, np.nan)).to_numpy() * 100.0
        fcvd1d = (pd.Series(fd).rolling(b1d, min_periods=max(1, b1d // 4)).sum()
                  / pd.Series(qv).rolling(b1d, min_periods=max(1, b1d // 4)).sum().replace(0, np.nan)).to_numpy() * 100.0
        scvd1d = (pd.Series(sd_).rolling(b1d, min_periods=max(1, b1d // 4)).sum()
                  / pd.Series(sqv).rolling(b1d, min_periods=max(1, b1d // 4)).sum().replace(0, np.nan)).to_numpy() * 100.0
        oi_c1d = pd.Series(oi).pct_change(b1d).to_numpy() * 100.0
        sma = sma_dist_pct(p, cl, ma_span)
        cache[sym] = {
            "ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "qv": qv, "fbp": fbp,
            "slq": slq, "llq": llq, "fd": fd, "sd": sd_, "sqv": sqv, "atr": atr,
            "sz": sz, "lz": lz, "sz3": sz3, "lz3": lz3, "sz14": sz14, "lz14": lz14,
            "utc": vz_utc, "r48": vz_r48, "week": vz_wk,
            "fcvd7d": fcvd7d, "fcvd1d": fcvd1d, "scvd1d": scvd1d, "oi_c1d": oi_c1d, "sma": sma,
        }
    bts = cache["BTC"]["ts"]
    cache["_b_idx"] = {int(bts[i]): i for i in range(len(bts))}
    return cache


def run_generic(
    cache: dict[str, Any],
    *,
    bar_sec: int,
    z_key: str = "6d",       # '6d' | '3d' | '14d' | 'dual_6_14'
    z_min: float = 1.25,
    vwap_kind: str | None = "utc",  # None | 'utc' | 'r48' | 'week'
    vz_min: float = 1.0,
    vz_max: float = 2.5,
    brk_min_pct: float = 0.25,
    brk_max_pct: float = 1.50,
    bf7_thr: float | None = 0.0,
    oi_thr: float | None = 0.0,
    vol_mode: str = "none",  # 'none' | 'sp' | 'prev'
    cons_weak: bool = True,
    ttl: int = 6,
    max_rng: float = 5.0,
    sl_mult: float = 3.5,
    exit_mode: str = "FIXED_2R",
    max_bars: int = 120,
    trig_mode: str = "ext",  # 'ext' (spike H/L) | 'poc' (HLC3) | 'open_rec' (rec>=40% + close past open)
    min_rec: float = 0.40,
) -> pd.DataFrame:
    b_idx = cache["_b_idx"]; b_f7 = cache["BTC"]["fcvd7d"]
    rows = []
    for sym in ALL33:
        c = cache[sym]
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        slq, llq, atr, oi1d, mg = c["slq"], c["llq"], c["atr"], c["oi_c1d"], c["sma"]
        if z_key == "3d": sz, lz = c["sz3"], c["lz3"]
        elif z_key == "14d": sz, lz = c["sz14"], c["lz14"]
        elif z_key == "dual_6_14":
            sz = np.minimum(c["sz"], c["sz14"]); lz = np.minimum(c["lz"], c["lz14"])
        else: sz, lz = c["sz"], c["lz"]
        vz = c[vwap_kind] if vwap_kind else np.zeros(len(ts))
        n = len(ts)
        vz_ok = np.isfinite(vz) if vwap_kind else np.ones(n, dtype=bool)
        if vwap_kind:
            l_sp = vz_ok & (sz > z_min) & (slq > llq) & (vz >= vz_min) & (vz < vz_max) & (mg >= 0.0)
            s_sp = vz_ok & (lz > z_min) & (llq > slq) & (vz <= -vz_min) & (vz > -vz_max) & (mg <= 0.0)
        else:
            l_sp = (sz > z_min) & (slq > llq) & (mg >= 0.0)
            s_sp = (lz > z_min) & (llq > slq) & (mg <= 0.0)
        sp_any = l_sp | s_sp
        watches: list[dict[str, Any]] = []
        busy_until = -1
        for i in range(max(40, n // 10), n - 4):
            if not watches and not sp_any[i]: continue
            cur_ts = int(ts[i])
            triggered = []
            if watches:
                kept = []
                hi_i, lo_i, cl_i, qv_i = float(hi[i]), float(lo[i]), float(cl[i]), float(qv[i])
                for w in watches:
                    if i - w["sp_i"] > ttl: continue
                    sd_ = w["side"]
                    if sd_ == "long":
                        if cl_i < w["lo"]: continue
                        dp = (cl_i - w["trig"]) / max(1e-12, w["trig"]) * 100.0
                    else:
                        if cl_i > w["hi"]: continue
                        dp = (w["trig"] - cl_i) / max(1e-12, w["trig"]) * 100.0
                    if brk_min_pct < dp <= brk_max_pct:
                        v_ok = (vol_mode == "none") or (qv_i > w["vol"] if vol_mode == "sp" else qv_i > float(qv[i - 1]))
                        if v_ok: triggered.append(w)
                        elif not cons_weak: kept.append(w)
                    else:
                        kept.append(w)
                watches = kept
            if triggered and cur_ts + bar_sec > busy_until and atr[i] > 0:
                triggered.sort(key=lambda z: z["sp_i"], reverse=True)
                bi = b_idx.get(cur_ts)
                for w in triggered:
                    sd_ = w["side"]; sgn = 1.0 if sd_ == "long" else -1.0
                    if sgn * float(mg[i]) < 0.0: continue
                    if bf7_thr is not None and (bi is None or not np.isfinite(b_f7[bi]) or sgn * float(b_f7[bi]) < bf7_thr): continue
                    if oi_thr is not None and (not np.isfinite(oi1d[i]) or oi1d[i] >= oi_thr): continue
                    ep = float(op[i + 1]); at = float(atr[i])
                    sl_u = ep - sgn * (sl_mult * at)
                    r4, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, i + 1, sd_, sl_u, at, exit_mode, max_bars=max_bars)
                    if not np.isfinite(r10): continue
                    busy_until = int(xt)
                    rows.append({"sym": sym, "side": sd_, "ts_entry": cur_ts + bar_sec, "xt": int(xt), "r4": r4, "r10": r10, "r20": r20})
                    break
            if sp_any[i]:
                rng = float(hi[i] - lo[i])
                if rng <= 1e-12: continue
                if l_sp[i]:
                    rp = rng / max(1e-12, float(lo[i])) * 100.0
                    if rp <= max_rng:
                        if trig_mode == "open_rec":
                            rec = (float(cl[i]) - float(lo[i])) / rng
                            if rec >= min_rec:
                                watches.append({"side": "long", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "trig": float(op[i]), "vol": float(qv[i])})
                        else:
                            tr = float(hi[i]) if trig_mode == "ext" else (float(hi[i]) + float(lo[i]) + float(cl[i])) / 3.0
                            watches.append({"side": "long", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "trig": tr, "vol": float(qv[i])})
                if s_sp[i]:
                    rp = rng / max(1e-12, float(hi[i])) * 100.0
                    if rp <= max_rng:
                        if trig_mode == "open_rec":
                            rec = (float(hi[i]) - float(cl[i])) / rng
                            if rec >= min_rec:
                                watches.append({"side": "short", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "trig": float(op[i]), "vol": float(qv[i])})
                        else:
                            tr = float(lo[i]) if trig_mode == "ext" else (float(hi[i]) + float(lo[i]) + float(cl[i])) / 3.0
                            watches.append({"side": "short", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "trig": tr, "vol": float(qv[i])})
    return pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True) if rows else pd.DataFrame()


def show(lbl: str, df_: pd.DataFrame, all_days: np.ndarray, cd_sec: int = 0) -> None:
    if len(df_) < 15:
        print(f"  {lbl:42s} | {len(df_):4d} (too few)", flush=True); return
    r = df_["r10"].to_numpy(float); r20 = df_["r20"].to_numpy(float)
    pf = r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum()))
    pa = pack(df_, all_days, "r10", "r4", "r20", "xt", max_open=33)
    if cd_sec > 0:
        c8 = sim_cooldown_c8(df_, all_days, sym_loss_cd_sec=cd_sec)
        c8_t, c8_dd, c8_sh, c8_qp, c8_is, c8_oo = c8["t10"], c8["dd"], c8["sh"], c8["qp"], c8["is"], c8["oo"]
        p8_20 = 0.0
    else:
        p8 = pack(df_, all_days, "r10", "r4", "r20", "xt", max_open=8)
        c8_t, c8_dd, c8_sh, c8_qp, c8_is, c8_oo, p8_20 = p8["t10"], p8["dd"], p8["sh"], p8["qp"], p8["is"], p8["oo"], p8["t20"]
    print(f"  {lbl:42s} | {len(r):4d} {100*(r>0).mean():4.1f}% {r.mean():+6.3f} {r20.mean():+6.3f} {pf:4.2f} | {c8_t:+6.1f} {pa['t10']:+6.1f} {p8_20:+6.1f} | {c8_dd:+5.1f} {c8_sh:+5.2f} {c8_qp:>3} {pa['dsr']:4.1f}% | {c8_is:+5.1f} {c8_oo:+5.1f}", flush=True)


def run_sp_sma2200_grid(raw30: dict[str, pd.DataFrame], pre30: dict[str, np.ndarray], all_days: np.ndarray) -> None:
    print("\n=== 1. L1 SP_SMA2200 EXTRA DIMENSIONS (OV25 & ALL33, EXACT 8H FUNDING!) ===", flush=True)
    btc = raw30["BTC"]; bts = btc["ts"].to_numpy(np.int64); bcl = btc["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_s2200 = sma_dist_pct(pre30["BTC"], bcl, 2200)
    # Build cache of confirmed SP_SMA2200 candidates once so exit/filter sweeps take 2s!
    cands = []
    sym_arrs = {}
    for sym in ALL33:
        df = raw30[sym]; ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = df["fund_bp"].to_numpy(float)
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        sz3 = fast_posmed_z(slq, 144); lz3 = fast_posmed_z(llq, 144)
        sz14 = fast_posmed_z(slq, 672); lz14 = fast_posmed_z(llq, 672)
        upw = (hi - np.maximum(op, cl)) / np.maximum(1e-12, hi - lo)
        fd4h = pd.Series(df["fut_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(df["spot_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        prem_c = df["prem_close_bp"].to_numpy(float)
        sqv = df["spot_qvol"].to_numpy(float); sd_ = df["spot_delta_usd"].to_numpy(float)
        fu_imb1 = np.where(qv > 0, df["fut_delta_usd"].to_numpy(float) / qv, np.nan)
        sp_imb1 = np.where(sqv > 0, sd_ / sqv, np.nan)
        oi_c4 = pd.Series(df["oi_usd"].to_numpy(float)).pct_change(4).to_numpy() * 100.0
        dc = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))
        a_s2200 = sma_dist_pct(pre30[sym], cl, 2200)
        sym_arrs[sym] = (op, hi, lo, cl, ts, fbp, atr)
        sks = skl = -1
        for i in range(300, len(ts) - 5):
            for side in ("short", "long"):
                if side == "short":
                    if not (i >= sks and np.isfinite(sz[i]) and sz[i] > 1.75 and fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35): continue
                    conf = -1; ext = hi[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        ext = max(ext, hi[j])
                        if cl[j] < lo[i]: conf = j; break
                    sks = (conf if conf >= 0 else i) + 2
                    if conf < 0 or not (np.isfinite(oi_c4[conf]) and oi_c4[conf] <= -0.5): continue
                else:
                    if not (i >= skl and np.isfinite(lz[i]) and lz[i] > 1.75 and rsi[i] > 52.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i] and np.isfinite(oi_c4[i]) and oi_c4[i] > 0.0): continue
                    conf = -1; ext = lo[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        ext = min(ext, lo[j])
                        if cl[j] > hi[i]: conf = j; break
                    skl = (conf if conf >= 0 else i) + 2
                    if conf < 0 or not (np.isfinite(oi_c4[conf]) and oi_c4[conf] >= 0.0): continue
                if atr[conf] <= 0: continue
                tc = int(ts[conf]); bi = b_idx.get(tc)
                if bi is None: continue
                if side == "short" and not (b_s2200[bi] <= -5.0 and a_s2200[conf] < 0.0): continue
                if side == "long" and not (b_s2200[bi] > 0.5 and a_s2200[conf] > 0.5): continue
                ep = float(op[conf + 1]); at = float(atr[conf])
                d_sl = max(3.0 * at, ((ext + 0.25 * at) - ep) if side == "short" else (ep - (ext - 0.25 * at)))
                slp = ep + d_sl if side == "short" else ep - d_sl
                cands.append({
                    "sym": sym, "side": side, "conf": conf, "ts_entry": tc + 1800, "slp": slp, "at": at,
                    "dow": (tc // 86400 + 3) % 7, "hr": (tc % 86400) // 3600,
                    "ov25": sym in OV25,
                    "z3": float(sz3[i] if side == "short" else lz3[i]),
                    "z14": float(sz14[i] if side == "short" else lz14[i]),
                    "sp_rec": float((hi[i]-cl[i])/max(1e-12,hi[i]-lo[i]) if side == "short" else (cl[i]-lo[i])/max(1e-12,hi[i]-lo[i])),
                })

    def eval_exit(mode: str, max_bars: int, flt=None, ov25_only: bool = False) -> pd.DataFrame:
        rr = []
        for cd in cands:
            if ov25_only and not cd["ov25"]: continue
            if flt is not None and not flt(cd): continue
            op, hi, lo, cl, ts, fbp, atr = sym_arrs[cd["sym"]]
            r4, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, cd["conf"] + 1, cd["side"], cd["slp"], cd["at"], mode, max_bars=max_bars)
            if np.isfinite(r10):
                rr.append({"sym": cd["sym"], "side": cd["side"], "ts_entry": cd["ts_entry"], "xt": int(xt), "r4": r4, "r10": r10, "r20": r20})
        return pd.DataFrame(rr).sort_values(["ts_entry", "sym"]).reset_index(drop=True)

    hdr = f"  {'Variant':42s} | {'RawN':>4} {'WR':>5} {'μ10':>6} {'μ20':>6} {'PF':>4} | {'C8':>6} {'ALL':>6} {'C8_20':>6} | {'DD8':>5} {'Sh8':>5} {'Q+':>3} {'DSR':>5} | {'IS':>5} {'OO':>5}"
    print(hdr, flush=True); print("  " + "-" * 138, flush=True)
    for lbl, mode, mb, flt, ov25 in [
        ("OV25 BASE CHAND_3.25_TP8 (5d)",         "CHAND_3.25_TP8",       240, None, True),
        ("ALL33 BASE CHAND_3.25_TP8 (5d)",        "CHAND_3.25_TP8",       240, None, False),
        ("ALL33 NO_SAT CHAND_3.25_TP8 (5d)",      "CHAND_3.25_TP8",       240, lambda x: x["dow"] != 5, False),
        ("ALL33 WKDY CHAND_3.25_TP8 (5d)",        "CHAND_3.25_TP8",       240, lambda x: x["dow"] < 5, False),
        ("ALL33 z3d>1.5 CHAND_3.25_TP8",          "CHAND_3.25_TP8",       240, lambda x: x["z3"] > 1.5, False),
        ("ALL33 z14d>1.5 CHAND_3.25_TP8",         "CHAND_3.25_TP8",       240, lambda x: x["z14"] > 1.5, False),
        ("ALL33 sp_rec>=0.50 CHAND_3.25_TP8",     "CHAND_3.25_TP8",       240, lambda x: x["sp_rec"] >= 0.50, False),
        ("ALL33 CHAND_2.75_TP8 (5d)",             "CHAND_2.75_TP8",       240, None, False),
        ("ALL33 CHAND_3.75_TP8 (5d)",             "CHAND_3.75_TP8",       240, None, False),
        ("ALL33 CHAND_3.25_TP12 (7d)",            "CHAND_3.25_TP12",      336, None, False),
        ("ALL33 CHAND_3.25_TP8 (3d max)",         "CHAND_3.25_TP8",       144, None, False),
        ("ALL33 CHAND_3.25_TP8 (10d max)",        "CHAND_3.25_TP8",       480, None, False),
        ("ALL33 BE1.5_CHAND3.25_TP8 (5d)",        "BE1.5_CHAND3.25_TP8",  240, None, False),
        ("ALL33 PARTIAL_2R_CHAND (5d)",           "PARTIAL_2R_CHAND",     240, None, False),
        ("ALL33 FIXED_3R (5d)",                   "FIXED_3R",             240, None, False),
        ("ALL33 FIXED_2R (5d)",                   "FIXED_2R",             240, None, False),
        ("OV25 NO_SAT CHAND_3.25_TP8 (5d)",       "CHAND_3.25_TP8",       240, lambda x: x["dow"] != 5, True),
        ("OV25 PARTIAL_2R_CHAND (5d)",            "PARTIAL_2R_CHAND",     240, None, True),
        ("OV25 CHAND_3.25_TP12 (7d)",             "CHAND_3.25_TP12",      336, None, True),
    ]:
        show(lbl, eval_exit(mode, mb, flt, ov25), all_days)


def main() -> None:
    print("Loading ALL33 30m parquets & pre-seed history...", flush=True)
    raw30, pre30 = {}, {}
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp"):
            if col not in df.columns: df[col] = 0.0
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        raw30[sym] = df
        pre30[sym] = build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=10500)[1]
    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)

    hdr = f"  {'Variant':42s} | {'RawN':>4} {'WR':>5} {'μ10':>6} {'μ20':>6} {'PF':>4} | {'C8':>6} {'ALL':>6} {'C8_20':>6} | {'DD8':>5} {'Sh8':>5} {'Q+':>3} {'DSR':>5} | {'IS':>5} {'OO':>5}"
    sep = "  " + "-" * 138

    # 1. L1 SP_SMA2200 extra dimensions
    run_sp_sma2200_grid(raw30, pre30, all_days)

    # Build caches for 1H, 2H, 4H, 6H, 8H (45.8d = 1100/550/275/183/138 bars!)
    c4h = build_tf_cache(raw30, pre30, 8, 14400, 36, 275)

    # 2. L2 BRK4H_S275 extra dimensions
    print("\n=== 2. L2 BRK4H_S275 EXTRA DIMENSIONS (ALL33, 542d, EXACT 8H FUNDING) ===", flush=True)
    print(hdr, flush=True); print(sep, flush=True)
    for lbl, kw in [
        ("L2 BASE V1(vol>sp) 3.5A_2R (no CD)",     dict(vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=None, vol_mode="sp", sl_mult=3.5, exit_mode="FIXED_2R")),
        ("L2 V1 + CD12",                           dict(vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=None, vol_mode="sp", sl_mult=3.5, exit_mode="FIXED_2R")),
        ("L2 VPREV(vol>prev) 3.5A_2R",             dict(vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=None, vol_mode="prev", sl_mult=3.5, exit_mode="FIXED_2R")),
        ("L2 V1 + BAND[0.25,1.50]%",               dict(vwap_kind=None, brk_min_pct=0.25, brk_max_pct=1.50, bf7_thr=None, oi_thr=None, vol_mode="sp", sl_mult=3.5, exit_mode="FIXED_2R")),
        ("L2 V1 + PARTIAL_2R_CHAND",               dict(vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=None, vol_mode="sp", sl_mult=3.5, exit_mode="PARTIAL_2R_CHAND")),
        ("L2 V1 + CHAND_3.25_TP8",                 dict(vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=None, vol_mode="sp", sl_mult=3.5, exit_mode="CHAND_3.25_TP8")),
        ("L2 V1 + FIXED_3R",                       dict(vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=None, vol_mode="sp", sl_mult=3.5, exit_mode="FIXED_3R")),
        ("L2 V1 + OI1d<0",                         dict(vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=0.0, vol_mode="sp", sl_mult=3.5, exit_mode="FIXED_2R")),
        ("L2 V1 + BF7>=0",                         dict(vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=0.0, oi_thr=None, vol_mode="sp", sl_mult=3.5, exit_mode="FIXED_2R")),
        ("L2 V1 + BF7>=0 + OI1d<0",                dict(vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=0.0, oi_thr=0.0, vol_mode="sp", sl_mult=3.5, exit_mode="FIXED_2R")),
        ("L2 V1 z3d>1.25",                         dict(z_key="3d", vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=None, vol_mode="sp", sl_mult=3.5, exit_mode="FIXED_2R")),
        ("L2 V1 z14d>1.25",                        dict(z_key="14d", vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=None, vol_mode="sp", sl_mult=3.5, exit_mode="FIXED_2R")),
        ("L2 V1 dual(6d&14d)>1.0",                 dict(z_key="dual_6_14", z_min=1.0, vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=None, vol_mode="sp", sl_mult=3.5, exit_mode="FIXED_2R")),
    ]:
        show(lbl, run_generic(c4h, bar_sec=14400, **kw), all_days, cd_sec=43200 if "CD12" in lbl else 0)

    # 3. L3b VWAP4H_S275_W9_BAND ROBUSTNESS & PLATEAU
    print("\n=== 3. L3b VWAP4H_W9B ROBUSTNESS & THRESHOLD PLATEAUS (4H S275) ===", flush=True)
    print(hdr, flush=True); print(sep, flush=True)
    for lbl, kw in [
        ("W9B BASE (UTC [1,2.5) brk[.25,1.5] 3.5A)", dict()),
        ("W9B ANCHOR: r48 (48h rolling)",            dict(vwap_kind="r48")),
        ("W9B ANCHOR: week (Mon UTC weekly)",        dict(vwap_kind="week")),
        ("W9B VZ [0.5, 2.5)",                        dict(vz_min=0.5, vz_max=2.5)),
        ("W9B VZ [1.0, 3.0)",                        dict(vz_min=1.0, vz_max=3.0)),
        ("W9B VZ [1.5, 2.5)",                        dict(vz_min=1.5, vz_max=2.5)),
        ("W9B BRK [0.15, 1.50]%",                    dict(brk_min_pct=0.15, brk_max_pct=1.50)),
        ("W9B BRK [0.25, 2.00]%",                    dict(brk_min_pct=0.25, brk_max_pct=2.00)),
        ("W9B BRK [0.35, 1.50]%",                    dict(brk_min_pct=0.35, brk_max_pct=1.50)),
        ("W9B BRK [0.15, 2.00]%",                    dict(brk_min_pct=0.15, brk_max_pct=2.00)),
        ("W9B BF7 >= -0.5%",                         dict(bf7_thr=-0.5)),
        ("W9B BF7 >= +0.5%",                         dict(bf7_thr=0.5)),
        ("W9B OI1d < +1.0%",                         dict(oi_thr=1.0)),
        ("W9B OI1d < -1.0%",                         dict(oi_thr=-1.0)),
        ("W9B SL=3.0A FIXED_2R",                     dict(sl_mult=3.0)),
        ("W9B SL=4.0A FIXED_2R",                     dict(sl_mult=4.0)),
        ("W9B SL=3.5A FIXED_2.5R",                   dict(exit_mode="FIXED_2.5R")),
        ("W9B SL=3.5A FIXED_3R",                     dict(exit_mode="FIXED_3R")),
        ("W9B SL=3.5A PARTIAL_2R_CHAND",             dict(exit_mode="PARTIAL_2R_CHAND")),
        ("W9B SL=3.5A CHAND_3.25_TP8",               dict(exit_mode="CHAND_3.25_TP8")),
        ("W9B + CD12",                               dict()),
    ]:
        show(lbl, run_generic(c4h, bar_sec=14400, **kw), all_days, cd_sec=43200 if "CD12" in lbl else 0)

    # 4. MULTI-TIMEFRAME PLATEAU FOR W9B & S275 (1H / 2H / 4H / 6H / 8H)
    print("\n=== 4. MULTI-TIMEFRAME PLATEAU: 1H / 2H / 4H / 6H / 8H (45.8d SMA!) ===", flush=True)
    print(hdr, flush=True); print(sep, flush=True)
    for tf_lbl, mult, bs, zw, ms, mb in [
        ("1H", 2,  3600, 144, 1100, 180),
        ("2H", 4,  7200,  72,  550, 160),
        ("4H", 8, 14400,  36,  275, 120),
        ("6H", 12, 21600, 24,  183,  80),
        ("8H", 16, 28800, 18,  138,  60),
    ]:
        ctf = c4h if tf_lbl == "4H" else build_tf_cache(raw30, pre30, mult, bs, zw, ms)
        show(f"{tf_lbl} S{ms} BRK V1 (noVWAP 3.5A_2R)", run_generic(ctf, bar_sec=bs, vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=None, vol_mode="sp", max_bars=mb), all_days)
        show(f"{tf_lbl} S{ms} W9B (UTC[1,2.5) brk[.25,1.5])", run_generic(ctf, bar_sec=bs, max_bars=mb), all_days)

    # 5. REVISIT PRIOR USER STANDALONE IDEAS (WITH 3.5A FLOOR, EXACT 8H FUNDING!)
    print("\n=== 5. REVISIT PRIOR USER IDEAS (4H S275, 3.5A_2R, EXACT 8H FUNDING) ===", flush=True)
    print(hdr, flush=True); print(sep, flush=True)
    for lbl, kw in [
        ("Idea40: 4H rec>=40% + close>Open (V0)",     dict(vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=None, trig_mode="open_rec", min_rec=0.40)),
        ("Idea41: 4H rec>=50% + close>Open (V0)",     dict(vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=None, trig_mode="open_rec", min_rec=0.50)),
        ("Idea41+W9: rec>=40% + BF7>=0 + OI<0",       dict(vwap_kind="utc", brk_min_pct=0.0, brk_max_pct=99.0, trig_mode="open_rec", min_rec=0.40)),
        ("Idea48: 4H POC(HLC3) break (V1 vol>sp)",    dict(vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=None, vol_mode="sp", trig_mode="poc")),
        ("Idea48+W9: POC(HLC3) + VWAP + BF7 + OI<0",  dict(vwap_kind="utc", trig_mode="poc")),
        ("Idea66: 4H Tight rng<=2.0% V1",             dict(vwap_kind=None, brk_min_pct=0.0, brk_max_pct=99.0, bf7_thr=None, oi_thr=None, vol_mode="sp", max_rng=2.0)),
        ("Idea66b: 4H Tight rng<=2.5% W9B",           dict(max_rng=2.5)),
    ]:
        show(lbl, run_generic(c4h, bar_sec=14400, **kw), all_days)


if __name__ == "__main__":
    main()
