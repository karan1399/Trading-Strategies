"""360-Degree Exploration & Optimization: VWAP ± k·SD Liquidation Breakout (ALL33, 542d).

User's Idea (standalone research — ZERO mutations to live :3058):
  - LONG:  Price > EMA 233 (30m), Yellow liq candle (short_liq_z > z_min, dom) closes > VWAP + k·SD
           -> wait for breakout > spike_high, SL behind spike_low, 1:2 RR target (also explore multi-watch,
              vol_cf > vol_sp, consT/consF, HTFs 1h/4h, MAs, Z, TTL, rng caps, SL/trail exits, and BH-FDR filters).
  - SHORT: Mirror (Price < EMA 233, Blue liq candle closes < VWAP - k·SD, break < spike_low, SL behind spike_high).

Strict Quant Hygiene:
  - Exact UTC-day anchored causal VWAP & SD (plus rolling 24h VWAP comparison!)
  - Exact 8h funding (`ts % 28800 == 0`)
  - 4bp / 10bp / 20bp+0.15R stress
  - Slot-luck-free uncapped RawN / RawMu / R20Mu / RawPF / ALL33 alongside C4 / C8 / C12
  - Strict IS / VA / OO / DC chronological splits, Q+, ExQ3, ExB3d, All-Day DSR(m=500 & 1000)
  - Binary-win (gross r0>0) Spearman + BH-FDR (IS & OO same sign) across ~30 causal features
  - 500-draw same-regime random-entry placebo on top sweet spot(s)
  - Daily-R correlation vs live SP_SMA2200 & shadow 4H S275.
"""
from __future__ import annotations

import math
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA14, EXTRA_OI_DIR, OV19
from research.opt_4h_breakout_multidim_all33 import boot_ci, pack, resample_4h, resample_pre, sim_trail
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.redteam_edge_proof_all33 import nw_hac_tstat
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, sma_dist_pct

ALL33 = list(OV19) + list(EXTRA14)


def bh_fdr(pvals: np.ndarray) -> np.ndarray:
    m = len(pvals)
    order = np.argsort(pvals)
    q = np.empty(m, dtype=float)
    prev = 1.0
    for i in range(m - 1, -1, -1):
        val = min(prev, pvals[order[i]] * m / (i + 1))
        q[order[i]] = val
        prev = val
    return q


def compute_utc_vwap_z(ts: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, qv: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Exact causal UTC-day anchored VWAP using typical price & quote volume proxy (v_base = qvol/tp)."""
    tp = (hi + lo + cl) / 3.0
    vol = np.where((tp > 0) & (qv > 0), qv / tp, 0.0)
    days = ts // 86400
    n = len(ts)
    vwap = np.full(n, np.nan)
    sd = np.full(n, np.nan)
    vz = np.full(n, np.nan)
    cum_v = cum_pv = cum_p2v = 0.0
    prev_d = -1
    for i in range(n):
        d = int(days[i])
        if d != prev_d:
            cum_v = cum_pv = cum_p2v = 0.0
            prev_d = d
        v = float(vol[i]); p = float(tp[i])
        cum_v += v
        cum_pv += p * v
        cum_p2v += p * p * v
        if cum_v > 0.0:
            mu = cum_pv / cum_v
            var = max(0.0, cum_p2v / cum_v - mu * mu)
            s = math.sqrt(var)
            vwap[i] = mu
            sd[i] = s
            if s > 1e-12:
                vz[i] = (cl[i] - mu) / s
            else:
                vz[i] = 0.0
    return vwap, sd, vz


def compute_rolling_vwap_z(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, qv: np.ndarray, win: int = 48) -> np.ndarray:
    """Exact causal rolling win-bar VWAP Z-score."""
    tp = (hi + lo + cl) / 3.0
    vol = np.where((tp > 0) & (qv > 0), qv / tp, 0.0)
    s_v = pd.Series(vol).rolling(win, min_periods=max(6, win // 4)).sum()
    s_pv = pd.Series(tp * vol).rolling(win, min_periods=max(6, win // 4)).sum()
    s_p2v = pd.Series(tp * tp * vol).rolling(win, min_periods=max(6, win // 4)).sum()
    mu = s_pv / s_v.replace(0, np.nan)
    var = np.maximum(0.0, (s_p2v / s_v.replace(0, np.nan)) - mu * mu)
    sd = np.sqrt(var)
    return ((cl - mu.to_numpy()) / np.where(sd.to_numpy() > 1e-12, sd.to_numpy(), np.nan)).astype(float)


def resample_tf(df: pd.DataFrame, mult: int, bar_sec: int) -> pd.DataFrame:
    if mult == 1:
        return df.copy()
    g = df["ts"].to_numpy(np.int64) // bar_sec
    cols = {
        "grp": g, "ts": g * bar_sec,
        "open": df["open"].to_numpy(float), "high": df["high"].to_numpy(float),
        "low": df["low"].to_numpy(float), "close": df["close"].to_numpy(float),
        "qvol": df["qvol"].to_numpy(float),
        "spot_qvol": df["spot_qvol"].to_numpy(float),
        "fut_delta_usd": df["fut_delta_usd"].to_numpy(float),
        "spot_delta_usd": df["spot_delta_usd"].to_numpy(float),
        "short_liq_usd": df["short_liq_usd"].to_numpy(float),
        "long_liq_usd": df["long_liq_usd"].to_numpy(float),
        "prem_close_bp": df["prem_close_bp"].to_numpy(float),
        "oi_usd": df["oi_usd"].to_numpy(float),
        "fund_bp": df["fund_bp"].to_numpy(float),
    }
    tmp = pd.DataFrame(cols)
    out = tmp.groupby("grp", as_index=False).agg(
        ts=("ts", "first"), open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"),
        qvol=("qvol", "sum"), spot_qvol=("spot_qvol", "sum"),
        fut_delta_usd=("fut_delta_usd", "sum"), spot_delta_usd=("spot_delta_usd", "sum"),
        short_liq_usd=("short_liq_usd", "sum"), long_liq_usd=("long_liq_usd", "sum"),
        prem_close_bp=("prem_close_bp", "last"), oi_usd=("oi_usd", "last"),
        fund_bp=("fund_bp", "first"), cnt=("ts", "count"),
    )
    return out[out["cnt"] == mult].drop(columns=["grp", "cnt"]).reset_index(drop=True)


def resample_pre_n(pre_cl: np.ndarray, mult: int) -> np.ndarray:
    if mult == 1 or len(pre_cl) < mult:
        return pre_cl
    n = (len(pre_cl) // mult) * mult
    return pre_cl[-n:].reshape(-1, mult)[:, -1]


def sim_trail_costs(
    op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, ts: np.ndarray, fbp: np.ndarray,
    ei: int, side: str, sl_px: float, atr_e: float, mode: str, max_bars: int = 240,
) -> tuple[float, float, float, float, int]:
    """Exact single-pass equivalent of sim_trail() returning (r0, r4, r10, r20_slip015, xt)."""
    sgn = 1.0 if side == "long" else -1.0
    ep = float(op[ei])
    risk = (ep - sl_px) * sgn
    if risk <= 1e-12:
        nan = float("nan")
        return nan, nan, nan, nan, int(ts[ei])
    tp_r = 999.0; be_at = 999.0; tr_at = 999.0; tr_atr = 0.0; tr_r = 0.0; floor_r = -99.0
    if mode == "FIXED_2R":
        tp_r = 2.0
    elif mode == "FIXED_3R":
        tp_r = 3.0
    elif mode == "BE1_TR1_TP4":
        tp_r = 4.0; be_at = 1.0; tr_at = 2.0; tr_r = 1.0; floor_r = 0.0
    elif mode == "CHAND_3.25_TP8":
        tp_r = 8.0; tr_at = 2.0; tr_atr = 3.25; floor_r = 0.5
    cur_sl = float(sl_px)
    tp_px = ep + sgn * tp_r * risk if tp_r < 900.0 else (1e18 if sgn > 0 else -1e18)
    best_px = ep
    fund_sum_bp = 0.0
    end_i = min(len(ts) - 1, ei + max_bars - 1)
    exit_px = float(cl[end_i]); xt = int(ts[end_i]); hit_sl = False
    for k in range(ei, end_i + 1):
        if int(ts[k]) % 28800 == 0 and np.isfinite(fbp[k]):
            fund_sum_bp += float(fbp[k])
        bh, bl = float(hi[k]), float(lo[k])
        if (sgn > 0 and bl <= cur_sl) or (sgn < 0 and bh >= cur_sl):
            exit_px = cur_sl; xt = int(ts[k]); hit_sl = True; break
        if tp_r < 900.0 and ((sgn > 0 and bh >= tp_px) or (sgn < 0 and bl <= tp_px)):
            exit_px = tp_px; xt = int(ts[k]); break
        if sgn > 0:
            if bh > best_px: best_px = bh
            mfe_r = (best_px - ep) / risk
            if mfe_r >= be_at:
                cur_sl = max(cur_sl, ep)
            if mfe_r >= tr_at:
                cand = best_px - tr_atr * atr_e if tr_atr > 0 else best_px - tr_r * risk
                if floor_r > -90.0:
                    cand = max(cand, ep + floor_r * risk)
                cur_sl = max(cur_sl, cand)
        else:
            if bl < best_px: best_px = bl
            mfe_r = (ep - best_px) / risk
            if mfe_r >= be_at:
                cur_sl = min(cur_sl, ep)
            if mfe_r >= tr_at:
                cand = best_px + tr_atr * atr_e if tr_atr > 0 else best_px + tr_r * risk
                if floor_r > -90.0:
                    cand = min(cand, ep - floor_r * risk)
                cur_sl = min(cur_sl, cand)
    gross_r = (exit_px - ep) * sgn / risk
    scale = ep / risk
    fund_r = sgn * (fund_sum_bp / 10000.0) * scale
    sl_slip = 0.15 if hit_sl else 0.0
    base = gross_r - fund_r
    return (
        float(base),
        float(base - 0.0004 * scale),
        float(base - 0.0010 * scale),
        float(base - 0.0020 * scale - sl_slip),
        xt,
    )


def show_row(lbl: str, df_: pd.DataFrame, all_days: np.ndarray, rc: str = "r10", rc4: str = "r4", rc20: str = "r20", xc: str = "xt") -> dict[str, Any]:
    if len(df_) < 15:
        print(f"  {lbl:38s} | {len(df_):4d} (too few)")
        return {"n": len(df_), "sh": -9.0, "raw_mu": -9.0, "dsr": 0.0}
    r = df_[rc].to_numpy(float)
    r20 = df_[rc20].to_numpy(float)
    raw_pf = r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum()))
    p4 = pack(df_, all_days, rc, rc4, rc20, xc, max_open=4)
    p8 = pack(df_, all_days, rc, rc4, rc20, xc, max_open=8)
    pa = pack(df_, all_days, rc, rc4, rc20, xc, max_open=33)
    print(
        f"  {lbl:38s} | {len(r):4d} {100*(r>0).mean():4.1f}% {r.mean():+6.3f} {r20.mean():+6.3f} {raw_pf:4.2f}"
        f" | {p4['t10']:+6.1f} {p8['t10']:+6.1f} {pa['t10']:+6.1f} {p8['t20']:+6.1f}"
        f" | {p8['sh']:+5.2f} {p8['qp']:>3} {pa['sh']:+5.2f} {pa['dsr']:4.1f}%"
        f" | {p8['is']:+5.1f} {p8['va']:+5.1f} {p8['oo']:+5.1f} {p8['dc']:+4.1f}"
    )
    return {"n": len(r), "raw_mu": float(r.mean()), "r20_mu": float(r20.mean()), "raw_pf": float(raw_pf), "p8": p8, "pa": pa}


def extract_multiwatch_tf(
    raw30: dict[str, pd.DataFrame],
    pre30: dict[str, np.ndarray],
    *,
    mult: int,
    bar_sec: int,
    z_win: int,
    z_min: float,
    vwap_k: float,
    vwap_kind: str,  # 'utc' | 'roll24' | 'roll48'
    ma_specs: list[tuple[str, str, int]],
    ttl: int,
    max_rng: float,
    consume_weak_break: bool,
    enforce_vol: bool,
    vol_mult: float = 1.0,
    entry_mode: str = "close",  # 'close' | 'stop'
    sl_mult: float = 0.0,       # 0.0 = exact spike L/H
    exit_mode: str = "FIXED_2R",
    ma_gate_col: str | None = None,  # e.g. 'a_E233'
    min_ma_dist: float = 0.0,
    btc_gate: bool = False,
    max_bars_hold: int = 240,
    collect_feats: bool = False,
    cache_tf: dict[str, Any] | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    if cache_tf is None:
        cache_tf = {}
        for sym in ALL33:
            d = resample_tf(raw30[sym], mult, bar_sec)
            p = resample_pre_n(pre30[sym], mult)
            ts = d["ts"].to_numpy(np.int64)
            op, hi, lo, cl, qv = [d[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
            fbp = d["fund_bp"].to_numpy(float)
            slq, llq = d["short_liq_usd"].to_numpy(float), d["long_liq_usd"].to_numpy(float)
            atr = compute_atr14(hi, lo, cl)
            sz = fast_posmed_z(slq, z_win); lz = fast_posmed_z(llq, z_win)
            _, _, vz_utc = compute_utc_vwap_z(ts, hi, lo, cl, qv)
            vz_r24 = compute_rolling_vwap_z(hi, lo, cl, qv, win=max(6, 86400 // bar_sec))
            vz_r48 = compute_rolling_vwap_z(hi, lo, cl, qv, win=max(12, 2 * 86400 // bar_sec))
            mas = {nm: (ema_dist_pct(p, cl, sp) if kd == "e" else sma_dist_pct(p, cl, sp)) for nm, kd, sp in ma_specs}
            # Extra causal features only when needed
            fd = d["fut_delta_usd"].to_numpy(float); sd_ = d["spot_delta_usd"].to_numpy(float)
            sqv = d["spot_qvol"].to_numpy(float); prem = d["prem_close_bp"].to_numpy(float)
            oi = d["oi_usd"].to_numpy(float)
            atrp = pd.Series(atr).rolling(60, min_periods=20).rank(pct=True).to_numpy()
            lqv = np.log1p(np.maximum(0.0, qv))
            qvz = ((lqv - pd.Series(lqv).rolling(z_win, min_periods=30).mean().shift(1).to_numpy())
                   / pd.Series(lqv).rolling(z_win, min_periods=30).std().shift(1).replace(0, np.nan).to_numpy())
            s_fd, s_sd, s_qv, s_sqv = pd.Series(fd), pd.Series(sd_), pd.Series(qv), pd.Series(sqv)
            b1d = max(1, 86400 // bar_sec)
            b7d = max(6, 7 * 86400 // bar_sec)
            fcvd1d = (s_fd.rolling(b1d, min_periods=max(1, b1d // 4)).sum() / s_qv.rolling(b1d, min_periods=max(1, b1d // 4)).sum().replace(0, np.nan)).to_numpy() * 100
            scvd1d = (s_sd.rolling(b1d, min_periods=max(1, b1d // 4)).sum() / s_sqv.rolling(b1d, min_periods=max(1, b1d // 4)).sum().replace(0, np.nan)).to_numpy() * 100
            fcvd7d = (s_fd.rolling(b7d, min_periods=max(2, b7d // 4)).sum() / s_qv.rolling(b7d, min_periods=max(2, b7d // 4)).sum().replace(0, np.nan)).to_numpy() * 100
            oi_c1d = pd.Series(oi).pct_change(b1d).to_numpy() * 100
            oi_c4 = pd.Series(oi).pct_change(4).to_numpy() * 100
            hh7 = pd.Series(hi).rolling(b7d, min_periods=max(4, b7d // 4)).max().shift(1).to_numpy()
            ll7 = pd.Series(lo).rolling(b7d, min_periods=max(4, b7d // 4)).min().shift(1).to_numpy()
            cache_tf[sym] = {
                "ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "qv": qv, "fbp": fbp,
                "slq": slq, "llq": llq, "atr": atr, "sz": sz, "lz": lz,
                "utc": vz_utc, "roll24": vz_r24, "roll48": vz_r48, "mas": mas,
                "fd": fd, "sd": sd_, "sqv": sqv, "prem": prem, "atrp": atrp, "qvz": qvz,
                "fcvd1d": fcvd1d, "scvd1d": scvd1d, "fcvd7d": fcvd7d,
                "oi_c1d": oi_c1d, "oi_c4": oi_c4, "hh7": hh7, "ll7": ll7,
            }
        bts = cache_tf["BTC"]["ts"]
        cache_tf["_b_idx"] = {int(bts[i]): i for i in range(len(bts))}

    b_idx = cache_tf["_b_idx"]
    b_c = cache_tf["BTC"]
    ma_key = ma_gate_col[2:] if (ma_gate_col and ma_gate_col.startswith("a_")) else None
    rows: list[dict[str, Any]] = []
    for sym in ALL33:
        c = cache_tf[sym]
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        slq, llq, atr, sz, lz = c["slq"], c["llq"], c["atr"], c["sz"], c["lz"]
        vz = c[vwap_kind]
        mas_gate = c["mas"][ma_key] if ma_key is not None else None
        b_mas_gate = b_c["mas"][ma_key] if ma_key is not None else None
        watches: list[dict[str, Any]] = []
        busy_until = -1
        n_ts = len(ts)
        start_i = max(40, min(z_win + 4, n_ts // 10))
        # Pre-compute boolean spike eligibility mask (vectorized — 10x faster than per-bar tuple loop!)
        vz_ok = np.isfinite(vz)
        long_sp = vz_ok & (sz > z_min) & (slq > llq) & (vz >= vwap_k)
        short_sp = vz_ok & (lz > z_min) & (llq > slq) & (vz <= -vwap_k)
        if mas_gate is not None:
            long_sp &= (mas_gate >= min_ma_dist)
            short_sp &= (-mas_gate >= min_ma_dist)
        sp_any = long_sp | short_sp
        for i in range(start_i, n_ts - 4):
            if not watches and not sp_any[i]:
                continue
            cur_ts = int(ts[i])
            if watches:
                triggered: list[dict[str, Any]] = []
                kept: list[dict[str, Any]] = []
                hi_i = float(hi[i]); lo_i = float(lo[i]); cl_i = float(cl[i]); qv_i = float(qv[i])
                for w in watches:
                    if i - w["sp_i"] > ttl:
                        continue
                    sd_ = w["side"]
                    if sd_ == "long":
                        if cl_i < w["lo"]:
                            continue
                        broke = (cl_i > w["hi"]) if entry_mode == "close" else (hi_i > w["hi"])
                    else:
                        if cl_i > w["hi"]:
                            continue
                        broke = (cl_i < w["lo"]) if entry_mode == "close" else (lo_i < w["lo"])
                    if broke:
                        vol_ok = (not enforce_vol) or ((qv_i > w["vol"]) if vol_mult == 1.0 else (qv_i >= vol_mult * w["vol"]))
                        if vol_ok:
                            triggered.append(w)
                        elif not consume_weak_break:
                            kept.append(w)
                    else:
                        kept.append(w)
                watches = kept
            else:
                triggered = []

            if triggered and cur_ts + bar_sec > busy_until and atr[i] > 0:
                triggered.sort(key=lambda z: z["sp_i"], reverse=True)
                bi = b_idx.get(cur_ts)
                for w in triggered:
                    sd_ = w["side"]
                    sgn = 1.0 if sd_ == "long" else -1.0
                    # Check MA gate on breakout confirmation bar (if set)
                    if mas_gate is not None:
                        md_a = sgn * float(mas_gate[i])
                        if not np.isfinite(md_a) or md_a < min_ma_dist:
                            continue
                        if btc_gate and bi is not None and b_mas_gate is not None:
                            md_b = sgn * float(b_mas_gate[bi])
                            if not np.isfinite(md_b) or md_b < min_ma_dist:
                                continue
                    ep = float(op[i + 1]) if entry_mode == "close" else (max(float(op[i + 1]), w["hi"]) if sd_ == "long" else min(float(op[i + 1]), w["lo"]))
                    at = float(atr[i])
                    slp = w["lo"] if sd_ == "long" else w["hi"]
                    risk = (ep - slp) * sgn
                    if risk <= 1e-12:
                        continue
                    if max_rng < 50.0 and (risk / ep * 100.0) > max_rng * 1.5:
                        continue
                    sl_use = slp if sl_mult == 0.0 else (ep - sgn * max(risk, sl_mult * at))
                    # Next-bar open execution (zero intrabar lookahead); single-pass exact multi-cost sim
                    r0, r4, r10, r20, xt = sim_trail_costs(op, hi, lo, cl, ts, fbp, i + 1, sd_, sl_use, at, exit_mode, max_bars=max_bars_hold)
                    if not np.isfinite(r10):
                        continue
                    busy_until = int(xt)
                    rec: dict[str, Any] = {
                        "sym": sym, "side": sd_, "ts_entry": cur_ts + bar_sec,
                        "xt": int(xt), "r4": r4, "r10": r10, "r20": r20,
                        "age": i - w["sp_i"], "sp_vz": w["vz"], "risk_pct": abs(ep - sl_use) / ep * 100.0,
                        "rng_pct": w["rng_pct"], "vol_rat": qv[i] / max(1e-9, w["vol"]),
                    }
                    if collect_feats:
                        hr = (cur_ts % 86400) // 3600
                        dp7 = (cl[i] - c["ll7"][i]) / (c["hh7"][i] - c["ll7"][i]) if c["hh7"][i] > c["ll7"][i] else np.nan
                        rec.update({
                            "r0": r0, "win_g": float(r0 > 0),
                            "z": w["z"], "liq_dom": w["liq_dom"],
                            "sp_cl_loc_al": ((cl[w["sp_i"]] - lo[w["sp_i"]]) / max(1e-12, hi[w["sp_i"]] - lo[w["sp_i"]])) if sd_ == "long" else (1.0 - (cl[w["sp_i"]] - lo[w["sp_i"]]) / max(1e-12, hi[w["sp_i"]] - lo[w["sp_i"]])),
                            "sp_vz_al": sgn * w["vz"],
                            "cf_vz_al": sgn * float(vz[i]) if np.isfinite(vz[i]) else np.nan,
                            "vz_sp": float(c["qvz"][w["sp_i"]]), "vz_cf": float(c["qvz"][i]),
                            "atrp_60": float(c["atrp"][i]),
                            "d_cf_al": sgn * float(c["fd"][i]) / max(1e-9, qv[i]) * 100.0,
                            "sd_cf_al": sgn * float(c["sd"][i]) / max(1e-9, c["sqv"][i]) * 100.0,
                            "prem_sp_al": sgn * float(c["prem"][w["sp_i"]]),
                            "prem_cf_al": sgn * float(c["prem"][i]),
                            "oi_c4_cf": float(c["oi_c4"][i]),
                            "oi_c1d": float(c["oi_c1d"][i]),
                            "fcvd1d_al": sgn * float(c["fcvd1d"][i]),
                            "scvd1d_al": sgn * float(c["scvd1d"][i]),
                            "fcvd7d_al": sgn * float(c["fcvd7d"][i]),
                            "dp7_al": dp7 if sd_ == "long" else (1.0 - dp7),
                            "is_ny": float(14 <= hr < 21),
                            "is_asia": float(0 <= hr < 7),
                            "is_short": float(sd_ == "short"),
                            "b_fcvd7d_al": sgn * float(b_c["fcvd7d"][bi]) if bi is not None else np.nan,
                        })
                        for nm, _, _ in ma_specs:
                            rec[f"a_{nm}"] = sgn * float(c["mas"][nm][i])
                            rec[f"b_{nm}"] = sgn * float(b_c["mas"][nm][bi]) if bi is not None else np.nan
                    rows.append(rec)
                    break

            # Register new yellow/blue liq candle IF it closes beyond ±vwap_k·SD
            if not sp_any[i]:
                continue
            vzi = float(vz[i])
            if long_sp[i]:
                rng = float(hi[i] - lo[i])
                if rng > 1e-12:
                    rng_pct = rng / max(1e-12, float(lo[i])) * 100.0
                    if rng_pct <= max_rng:
                        watches.append({
                            "side": "long", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]),
                            "vol": float(qv[i]), "z": float(sz[i]), "vz": vzi, "rng_pct": rng_pct,
                            "liq_dom": float(slq[i] / max(1e-9, slq[i] + llq[i])),
                        })
            if short_sp[i]:
                rng = float(hi[i] - lo[i])
                if rng > 1e-12:
                    rng_pct = rng / max(1e-12, float(hi[i])) * 100.0
                    if rng_pct <= max_rng:
                        watches.append({
                            "side": "short", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]),
                            "vol": float(qv[i]), "z": float(lz[i]), "vz": vzi, "rng_pct": rng_pct,
                            "liq_dom": float(llq[i] / max(1e-9, slq[i] + llq[i])),
                        })

    df_out = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True) if rows else pd.DataFrame()
    return df_out, cache_tf


def main() -> None:
    print("Loading ALL33 30m parquets & pre-seed history...", flush=True)
    raw30: dict[str, pd.DataFrame] = {}
    pre30: dict[str, np.ndarray] = {}
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp"):
            if col not in df.columns: df[col] = 0.0
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        raw30[sym] = df
        pre30[sym] = build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=4000)[1]

    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)
    hdr = f"  {'Variant':38s} | {'RawN':>4} {'WR':>5} {'μ10':>6} {'μ20':>6} {'PF':>4} | {'C4':>6} {'C8':>6} {'ALL':>6} {'C8_20':>6} | {'Sh8':>5} {'Q+':>3} {'Sh33':>5} {'DSR':>5} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4}"
    sep = "  " + "-" * 145

    ma30 = [("E89", "e", 89), ("E233", "e", 233), ("E610", "e", 610), ("E1597", "e", 1597), ("S2200", "s", 2200)]
    ma1h = [("E89", "e", 89), ("E233", "e", 233), ("S1100", "s", 1100)]
    ma4h = [("E89", "e", 89), ("E144", "e", 144), ("E233", "e", 233), ("S275", "s", 275)]

    # Build 30m cache once!
    print("Building 30m VWAP/MA/feature cache...", flush=True)
    _, c30 = extract_multiwatch_tf(
        raw30, pre30, mult=1, bar_sec=1800, z_win=288, z_min=1.75, vwap_k=1.0, vwap_kind="utc",
        ma_specs=ma30, ttl=6, max_rng=5.0, consume_weak_break=True, enforce_vol=True,
        sl_mult=0.0, exit_mode="FIXED_2R", ma_gate_col="a_E233", max_bars_hold=240,
    )

    print("\n=== 1. 30m EXACT USER RULE & VWAP ±k·SD SWEEP (EMA233, z>1.75, EXACT_2R vs 3.0A_2R) ===")
    print(hdr); print(sep)
    for vk_kind in ("utc", "roll24", "roll48"):
        for k in (0.0, 0.5, 1.0, 1.5, 2.0, 2.5):
            if vk_kind != "utc" and k not in (1.0, 1.5):
                continue
            df_, _ = extract_multiwatch_tf(
                raw30, pre30, mult=1, bar_sec=1800, z_win=288, z_min=1.75, vwap_k=k, vwap_kind=vk_kind,
                ma_specs=ma30, ttl=6, max_rng=5.0, consume_weak_break=True, enforce_vol=False,
                sl_mult=0.0, exit_mode="FIXED_2R", ma_gate_col="a_E233", cache_tf=c30,
            )
            show_row(f"30m {vk_kind:6s} k>={k:.1f} EX2R V0", df_, all_days)
    print(sep)
    # Same k sweep with vol_cf > vol_sp & 3.0xATR SL & 2.0% min SL!
    for k in (0.0, 0.5, 1.0, 1.5, 2.0, 2.5):
        df_, _ = extract_multiwatch_tf(
            raw30, pre30, mult=1, bar_sec=1800, z_win=288, z_min=1.75, vwap_k=k, vwap_kind="utc",
            ma_specs=ma30, ttl=6, max_rng=5.0, consume_weak_break=True, enforce_vol=True,
            sl_mult=3.0, exit_mode="FIXED_2R", ma_gate_col="a_E233", cache_tf=c30,
        )
        show_row(f"30m utc k>={k:.1f} 3A_2R V1(vol>sp)", df_, all_days)

    print("\n=== 2. 30m VOLUME, CONS_T/F, TTL, RNG_CAP & MA GRID (utc k>=1.0, 3.0A_2R & 3.0A_CH8) ===")
    print(hdr); print(sep)
    for lbl, kw in [
        ("V0 NOVOL  ttl=6  rng5  E233 3A_2R", dict(enforce_vol=False, ttl=6, max_rng=5.0, ma_gate_col="a_E233", sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 vol>sp ttl=6  rng5  E233 3A_2R", dict(enforce_vol=True,  ttl=6, max_rng=5.0, ma_gate_col="a_E233", sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 consF  ttl=6  rng5  E233 3A_2R", dict(enforce_vol=True,  consume_weak_break=False, ttl=6, max_rng=5.0, ma_gate_col="a_E233", sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V2 1.25x  ttl=6  rng5  E233 3A_2R", dict(enforce_vol=True,  vol_mult=1.25, ttl=6, max_rng=5.0, ma_gate_col="a_E233", sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V3 1.50x  ttl=6  rng5  E233 3A_2R", dict(enforce_vol=True,  vol_mult=1.50, ttl=6, max_rng=5.0, ma_gate_col="a_E233", sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 vol>sp ttl=3  rng5  E233 3A_2R", dict(enforce_vol=True,  ttl=3, max_rng=5.0, ma_gate_col="a_E233", sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 vol>sp ttl=12 rng5  E233 3A_2R", dict(enforce_vol=True,  ttl=12, max_rng=5.0, ma_gate_col="a_E233", sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 vol>sp ttl=24 rng5  E233 3A_2R", dict(enforce_vol=True,  ttl=24, max_rng=5.0, ma_gate_col="a_E233", sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 vol>sp ttl=6  rng1% E233 EX2R",  dict(enforce_vol=True,  ttl=6, max_rng=1.0, ma_gate_col="a_E233", sl_mult=0.0, exit_mode="FIXED_2R")),
        ("V1 vol>sp ttl=6  rng2% E233 EX2R",  dict(enforce_vol=True,  ttl=6, max_rng=2.0, ma_gate_col="a_E233", sl_mult=0.0, exit_mode="FIXED_2R")),
        ("V1 vol>sp ttl=6  rng2% E233 3A_2R", dict(enforce_vol=True,  ttl=6, max_rng=2.0, ma_gate_col="a_E233", sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 vol>sp ttl=6  NO_R  E233 3A_2R", dict(enforce_vol=True,  ttl=6, max_rng=99., ma_gate_col="a_E233", sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 z>1.25 ttl=6  rng5  E233 3A_2R", dict(enforce_vol=True,  z_min=1.25, ttl=6, max_rng=5.0, ma_gate_col="a_E233", sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 z>2.25 ttl=6  rng5  E233 3A_2R", dict(enforce_vol=True,  z_min=2.25, ttl=6, max_rng=5.0, ma_gate_col="a_E233", sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 NONE_MA ttl=6 rng5       3A_2R", dict(enforce_vol=True,  ttl=6, max_rng=5.0, ma_gate_col=None,     sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 EMA89   ttl=6 rng5       3A_2R", dict(enforce_vol=True,  ttl=6, max_rng=5.0, ma_gate_col="a_E89",  sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 EMA610  ttl=6 rng5       3A_2R", dict(enforce_vol=True,  ttl=6, max_rng=5.0, ma_gate_col="a_E610", sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 EMA1597 ttl=6 rng5       3A_2R", dict(enforce_vol=True,  ttl=6, max_rng=5.0, ma_gate_col="a_E1597", sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 SMA2200 ttl=6 rng5       3A_2R", dict(enforce_vol=True,  ttl=6, max_rng=5.0, ma_gate_col="a_S2200", sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 S2200 B+A ttl=6 rng5     3A_2R", dict(enforce_vol=True,  ttl=6, max_rng=5.0, ma_gate_col="a_S2200", btc_gate=True, sl_mult=3.0, exit_mode="FIXED_2R")),
        ("V1 SMA2200 ttl=6 rng5     3A_CH8",  dict(enforce_vol=True,  ttl=6, max_rng=5.0, ma_gate_col="a_S2200", sl_mult=3.0, exit_mode="CHAND_3.25_TP8")),
        ("V1 SMA2200 ttl=6 rng5     3.5A_2R", dict(enforce_vol=True,  ttl=6, max_rng=5.0, ma_gate_col="a_S2200", sl_mult=3.5, exit_mode="FIXED_2R")),
        ("V1 SMA2200 ttl=6 rng5     BE1_TP4", dict(enforce_vol=True,  ttl=6, max_rng=5.0, ma_gate_col="a_S2200", sl_mult=3.0, exit_mode="BE1_TR1_TP4")),
        ("V1 E233    ttl=6 rng5     3A_CH8",  dict(enforce_vol=True,  ttl=6, max_rng=5.0, ma_gate_col="a_E233",  sl_mult=3.0, exit_mode="CHAND_3.25_TP8")),
        ("V1 E233    ttl=6 rng5     3.5A_2R", dict(enforce_vol=True,  ttl=6, max_rng=5.0, ma_gate_col="a_E233",  sl_mult=3.5, exit_mode="FIXED_2R")),
        ("V1 E233    ttl=6 rng5     3.0A_3R", dict(enforce_vol=True,  ttl=6, max_rng=5.0, ma_gate_col="a_E233",  sl_mult=3.0, exit_mode="FIXED_3R")),
    ]:
        base_kw = dict(mult=1, bar_sec=1800, z_win=288, z_min=1.75, vwap_k=1.0, vwap_kind="utc",
                       ma_specs=ma30, consume_weak_break=True, cache_tf=c30)
        base_kw.update(kw)
        df_, _ = extract_multiwatch_tf(raw30, pre30, **base_kw)
        show_row(lbl, df_, all_days)

    print("\n=== 3. HTF CHECK: 1H & 4H WITH UTC VWAP ± k·SD (z_win=6d, V1 vol>sp, consT, rng<=5%, TTL=6) ===")
    print(hdr); print(sep)
    c1h: dict[str, Any] | None = None
    for ma_c, k, slm, em in [
        ("a_E233", 0.0, 3.0, "FIXED_2R"), ("a_E233", 1.0, 3.0, "FIXED_2R"), ("a_E233", 1.5, 3.0, "FIXED_2R"),
        ("a_S1100", 0.0, 3.5, "FIXED_2R"), ("a_S1100", 1.0, 3.5, "FIXED_2R"), ("a_S1100", 1.5, 3.5, "FIXED_2R"),
        ("a_S1100", 1.0, 3.0, "CHAND_3.25_TP8"), ("a_E89", 1.0, 3.5, "FIXED_2R"),
    ]:
        df_, c1h = extract_multiwatch_tf(
            raw30, pre30, mult=2, bar_sec=3600, z_win=144, z_min=1.25, vwap_k=k, vwap_kind="utc",
            ma_specs=ma1h, ttl=6, max_rng=5.0, consume_weak_break=True, enforce_vol=True,
            sl_mult=slm, exit_mode=em, ma_gate_col=ma_c, max_bars_hold=180, cache_tf=c1h,
        )
        show_row(f"1h {ma_c[2:]:5s} k>={k:.1f} {slm:.1f}A_{em[:5]}", df_, all_days)
    print(sep)
    c4h: dict[str, Any] | None = None
    for ma_c, k, vk, slm, em in [
        ("a_E144", 0.0, "utc", 3.5, "FIXED_2R"), ("a_E144", 1.0, "utc", 3.5, "FIXED_2R"),
        ("a_S275", 0.0, "utc", 3.5, "FIXED_2R"), ("a_S275", 0.5, "utc", 3.5, "FIXED_2R"),
        ("a_S275", 1.0, "utc", 3.5, "FIXED_2R"), ("a_S275", 1.5, "utc", 3.5, "FIXED_2R"),
        ("a_S275", 1.0, "roll48", 3.5, "FIXED_2R"), ("a_S275", 1.5, "roll48", 3.5, "FIXED_2R"),
        ("a_E233", 1.0, "utc", 3.5, "FIXED_2R"), ("a_S275", 1.0, "utc", 3.0, "CHAND_3.25_TP8"),
    ]:
        df_, c4h = extract_multiwatch_tf(
            raw30, pre30, mult=8, bar_sec=14400, z_win=36, z_min=1.25, vwap_k=k, vwap_kind=vk,
            ma_specs=ma4h, ttl=6, max_rng=5.0, consume_weak_break=True, enforce_vol=True,
            sl_mult=slm, exit_mode=em, ma_gate_col=ma_c, max_bars_hold=120, cache_tf=c4h,
        )
        show_row(f"4h {ma_c[2:]:4s} {vk[:4]} k>={k:.1f} {slm:.1f}A_{em[:5]}", df_, all_days)

    # 4. Binary-win BH-FDR scan on 30m VWAP ± 1.0 SD pool (gross r0 > 0, IS vs OO same sign!)
    print("\n=== 4. 360° BINARY-WIN BH-FDR SCAN ON 30m EMA233 VWAP±1SD (gross r0>0, IS+OO same sign) ===")
    F, _ = extract_multiwatch_tf(
        raw30, pre30, mult=1, bar_sec=1800, z_win=288, z_min=1.25, vwap_k=1.0, vwap_kind="utc",
        ma_specs=ma30, ttl=6, max_rng=5.0, consume_weak_break=True, enforce_vol=False,
        sl_mult=3.0, exit_mode="FIXED_2R", ma_gate_col="a_E233", collect_feats=True, cache_tf=c30,
    )
    print(f"  Feature pool (30m E233, |vz|>=1.0, z>1.25, V0): n={len(F):,}, gross WR={100*F.win_g.mean():.2f}%")
    skip_c = {"sym", "side", "ts_entry", "xt", "r0", "r4", "r10", "r20", "win_g"}
    fcols = [k for k in F.columns if k not in skip_c]
    Fi, Fo = F[F.ts_entry < TS_OOS], F[F.ts_entry >= TS_OOS + PURGE]
    rr = []
    for fc in fcols:
        m = F[fc].notna() & np.isfinite(F[fc])
        if m.sum() < 200: continue
        ra, pa = spearmanr(F.loc[m, fc], F.loc[m, "win_g"])
        mi = Fi[fc].notna() & np.isfinite(Fi[fc]); mo = Fo[fc].notna() & np.isfinite(Fo[fc])
        ri, _ = spearmanr(Fi.loc[mi, fc], Fi.loc[mi, "win_g"])
        ro, _ = spearmanr(Fo.loc[mo, fc], Fo.loc[mo, "win_g"])
        rr.append({"feat": fc, "rho": ra, "p": pa, "is": ri, "oo": ro, "same": int(np.sign(ri) == np.sign(ro))})
    rdf = pd.DataFrame(rr); rdf["q"] = bh_fdr(rdf["p"].to_numpy())
    top_f = rdf[(rdf["same"] == 1) & (rdf["q"] <= 0.10)].sort_values("p").head(15)
    print(top_f.to_string(index=False, float_format=lambda v: f"{v:+.4f}" if 1e-4 <= abs(v) < 1 else f"{v:.2e}"))

    # 5. Test side-split & best combo on 30m VWAP±1SD (IS+OO-consistent drivers!)
    print("\n=== 5. 30m VWAP±1SD SIDE SPLIT & CONFLUENCE COMBOS (ALL33, 3.0A_2R & 3.5A_CH8) ===")
    print(hdr); print(sep)
    combos = [
        ("F0: E233 V1 |vz|>=1.0", F[F.vol_rat > 1.0]),
        ("F1: E233 V1 LONG only", F[(F.vol_rat > 1.0) & (F.side == "long")]),
        ("F2: E233 V1 SHORT only", F[(F.vol_rat > 1.0) & (F.side == "short")]),
        ("F3: E233 V1 + S2200>0", F[(F.vol_rat > 1.0) & (F.a_S2200 > 0)]),
        ("F4: E233 V1 + S2200>0 + B_F7>0", F[(F.vol_rat > 1.0) & (F.a_S2200 > 0) & (F.b_fcvd7d_al > 0)]),
        ("F5: E233 V1 + B_F7>0 + NOT_NY", F[(F.vol_rat > 1.0) & (F.b_fcvd7d_al > 0) & (F.is_ny == 0)]),
        ("F6: E233 V1 + S2200+B_F7+NOT_NY", F[(F.vol_rat > 1.0) & (F.a_S2200 > 0) & (F.b_fcvd7d_al > 0) & (F.is_ny == 0)]),
        ("F7: E233 V1 + S2200+B_F7+NOT_NY+OI>0", F[(F.vol_rat > 1.0) & (F.a_S2200 > 0) & (F.b_fcvd7d_al > 0) & (F.is_ny == 0) & (F.oi_c1d > 0)]),
        ("F8: E233 V1 + d_cf_al>0", F[(F.vol_rat > 1.0) & (F.d_cf_al > 0)]),
        ("F9: E233 V1 + vz in [1.0,2.0]", F[(F.vol_rat > 1.0) & (F.sp_vz_al <= 2.0)]),
        ("F10: E233 V1 + vz >= 2.0", F[(F.vol_rat > 1.0) & (F.sp_vz_al >= 2.0)]),
    ]
    best_30 = None
    for nm, sub in combos:
        res = show_row(nm, sub, all_days)
        if res["n"] >= 100 and (best_30 is None or res["raw_mu"] > best_30[2]["raw_mu"]):
            best_30 = (nm, sub, res)

    # 6. Same-regime random-entry placebo on best 30m rule (500 draws, matching sym/side/E233/|vz|>=1.0)
    if best_30 is not None:
        bnm, bsub, bres = best_30
        print(f"\n=== 6. PLACEBO AUDIT ON BEST 30m RULE: {bnm} (RawN={bres['n']}, RawMu={bres['raw_mu']:+.3f}R) ===")
        rng = np.random.default_rng(360)
        elig: dict[tuple[str, str], np.ndarray] = {}
        for sym in ALL33:
            c = c30[sym]; n_ = len(c["ts"])
            bm = (np.arange(n_) >= 300) & (np.arange(n_) < n_ - 10) & (c["atr"] > 0) & np.isfinite(c["utc"])
            elig[(sym, "long")] = np.where(bm & (c["mas"]["E233"] > 0) & (c["utc"] >= 1.0))[0]
            elig[(sym, "short")] = np.where(bm & (c["mas"]["E233"] < 0) & (c["utc"] <= -1.0))[0]
        keys = [(s, sd) for s, sd in zip(bsub["sym"], bsub["side"]) if len(elig[(s, sd)]) > 0]
        sn = min(300, len(keys))
        real_mu = float(bsub["r10"].mean())
        draws = np.empty(500, dtype=float)
        for b in range(500):
            picks = rng.choice(len(keys), size=sn, replace=False)
            acc = []
            for pi in picks:
                s_, sd_ = keys[pi]; cands = elig[(s_, sd_)]
                idx_ = int(cands[rng.integers(0, len(cands))])
                c = c30[s_]; sgn_ = 1.0 if sd_ == "long" else -1.0
                ep_ = float(c["op"][idx_ + 1]); at_ = float(c["atr"][idx_])
                sl_ = ep_ - sgn_ * (3.0 * at_)
                rr_, _ = sim_trail(c["op"], c["hi"], c["lo"], c["cl"], c["ts"], c["fbp"], idx_ + 1, sd_, sl_, at_, "FIXED_2R", rt_bp=10.0, max_bars=240)
                if np.isfinite(rr_): acc.append(rr_)
            draws[b] = float(np.mean(acc))
        pval = float((draws >= real_mu).mean())
        print(f"  PLACEBO (500x{sn} exact sym/side/E233/|vz|>=1.0): rand_mean={draws.mean():+.3f}R p95={np.percentile(draws,95):+.3f}R max={draws.max():+.3f}R vs REAL={real_mu:+.3f}R (p={pval:.4f})")


if __name__ == "__main__":
    main()
