#!/usr/bin/env python3
"""Overnight HF Phase 2: Micro-level optimization of L1-L6 (strict IS->OOS, TIER_REAL, zero-leakage)."""
from __future__ import annotations

import json
import math
import pickle
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.opt_4h_breakout_multidim_all33 import ALL33 as OPT_ALL33
from research.sim_5k_25usd_equity import OV25

CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
OUT_JSON = REPO / "research" / "hf_02_micro_opt_report.json"
OUT_TRADES = REPO / "research" / "_hf_02_trades_pool.pkl"

TS_IS_END = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())


def sim_exit_micro(
    op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, ts: np.ndarray, fbp: np.ndarray,
    ei: int, side: str, sl_px: float, atr_e: float, *,
    tp_r: float = 3.0, tr_atr: float = 0.0, tr_at: float = 2.0, floor_r: float = 0.5,
    be_at: float = 999.0, partial_2r: bool = False,
    early_cut_bars: int = 0, early_cut_mfe: float = 0.3,
    max_bars: int = 120, bar_sec: int = 14400, fee_bp: float = 10.0,
) -> tuple[float, int, float, int]:
    """Causal SL-first micro-exit sim with BE lock, partial 2R+runner, Chandelier, early dead-trade cut, exact 8h funding.
    Returns (r_gross_after_fee, xt, mfe_r, hold_bars).
    """
    sgn = 1.0 if side == "long" else -1.0
    ep = float(op[ei])
    risk = (ep - sl_px) * sgn
    if risk <= 1e-12 or ep <= 0:
        return float("nan"), int(ts[ei]), 0.0, 0
    cur_sl = float(sl_px)
    tp_px = ep + sgn * tp_r * risk
    p2_px = ep + sgn * 2.0 * risk
    took_p2 = False
    f_at_p2 = 0.0
    best_px = ep
    mfe_r = 0.0
    fsum = 0.0
    end_i = min(len(ts) - 1, ei + max_bars - 1)
    exit_px = float(cl[end_i])
    xt = int(ts[end_i])
    hb = end_i - ei + 1

    for k in range(ei, end_i + 1):
        tk = int(ts[k])
        n_fev = ((tk + bar_sec - 1) // 28800) - ((tk - 1) // 28800)
        if n_fev > 0:
            fv = float(fbp[k])
            if math.isfinite(fv):
                fsum += fv * float(n_fev)
        bh, bl = float(hi[k]), float(lo[k])
        if (sgn > 0 and bl <= cur_sl) or (sgn < 0 and bh >= cur_sl):
            exit_px = cur_sl; xt = tk; hb = k - ei + 1; break
        if partial_2r and not took_p2 and ((sgn > 0 and bh >= p2_px) or (sgn < 0 and bl <= p2_px)):
            took_p2 = True
            f_at_p2 = fsum
            cur_sl = max(cur_sl, ep) if sgn > 0 else min(cur_sl, ep)
        if (sgn > 0 and bh >= tp_px) or (sgn < 0 and bl <= tp_px):
            exit_px = tp_px; xt = tk; hb = k - ei + 1; break
        if sgn > 0:
            if bh > best_px: best_px = bh
        else:
            if bl < best_px: best_px = bl
        mfe_r = max(mfe_r, ((best_px - ep) * sgn) / risk)
        if mfe_r >= be_at:
            cur_sl = max(cur_sl, ep) if sgn > 0 else min(cur_sl, ep)
        if tr_atr > 0.0 and mfe_r >= tr_at:
            fl_px = ep + sgn * floor_r * risk
            cand = (best_px - tr_atr * atr_e) if sgn > 0 else (best_px + tr_atr * atr_e)
            cur_sl = max(cur_sl, fl_px, cand) if sgn > 0 else min(cur_sl, fl_px, cand)
        if early_cut_bars > 0 and (k - ei + 1) >= early_cut_bars and mfe_r < early_cut_mfe:
            exit_px = float(cl[k]); xt = tk; hb = k - ei + 1; break

    rf = risk / ep
    fee_r = (fee_bp / 10000.0) / rf
    if partial_2r and took_p2:
        r_leg1 = 2.0 - fee_r - (sgn * (f_at_p2 / 10000.0) / rf)
        r_leg2 = ((exit_px - ep) * sgn) / risk - fee_r - (sgn * (fsum / 10000.0) / rf)
        r_net = 0.5 * r_leg1 + 0.5 * r_leg2
    else:
        r_net = ((exit_px - ep) * sgn) / risk - fee_r - (sgn * (fsum / 10000.0) / rf)
    return float(r_net), xt, float(mfe_r), hb


def add_tier_costs(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df.copy()
    d = df.copy()
    qv = d["qvol24"].fillna(0.0).to_numpy(float)
    ep = d["entry_px"].to_numpy(float)
    sl = d["sl_px"].to_numpy(float)
    r10 = d["r10"].to_numpy(float)
    rf = np.maximum(0.002, np.abs(ep - sl) / np.maximum(1e-12, ep))
    fee_bp = np.where(qv >= 50e6, 12.0, np.where(qv >= 15e6, 20.0, np.where(qv >= 5e6, 35.0, 60.0)))
    sl_slip = np.where(qv >= 50e6, 0.08, np.where(qv >= 15e6, 0.12, np.where(qv >= 5e6, 0.18, 0.25)))
    neg = r10 <= 0.0
    d["r_real"] = r10 - ((fee_bp - 10.0) / 10000.0) / rf - np.where(neg, sl_slip, 0.0)
    d["r_stress"] = r10 - (fee_bp / 10000.0) / rf - np.where(neg, sl_slip + 0.15, 0.0)
    return d


def eval_c8(df: pd.DataFrame, all_days: np.ndarray, *, cap: int = 8, min_qvol24: float = 0.0, cd_sec: int = 0, r_col: str = "r_real", m_trials: int = 100) -> dict[str, Any]:
    if df.empty:
        return {"n": 0, "tot_r": 0.0, "is_r": 0.0, "oos_r": 0.0, "pf": 0.0, "sh": 0.0, "dsr": 0.0, "q_pos": 0}
    d = df.copy()
    if min_qvol24 > 0.0:
        d = d[d["qvol24"].fillna(0.0) >= min_qvol24]
    if d.empty:
        return {"n": 0, "tot_r": 0.0, "is_r": 0.0, "oos_r": 0.0, "pf": 0.0, "sh": 0.0, "dsr": 0.0, "q_pos": 0}
    d = d.sort_values(["ts_entry", "qvol24", "sym"], ascending=[True, False, True]).reset_index(drop=True)
    op_t: list[tuple[int, str, float]] = []
    cd_m: dict[str, int] = {}
    keep = []
    for idx, row in enumerate(d.itertuples(index=False)):
        te = int(row.ts_entry)
        still = []
        for xt, s, rv in op_t:
            if xt <= te:
                if rv <= 0 and cd_sec > 0:
                    cd_m[s] = max(cd_m.get(s, -1), xt + cd_sec)
            else:
                still.append((xt, s, rv))
        op_t = still
        if len(op_t) >= cap or any(os == row.sym for _, os, _ in op_t) or te < cd_m.get(row.sym, -1):
            continue
        rv = float(getattr(row, r_col))
        op_t.append((int(row.xt), row.sym, rv))
        keep.append(idx)
    tk = d.iloc[keep].reset_index(drop=True)
    if tk.empty:
        return {"n": 0, "tot_r": 0.0, "is_r": 0.0, "oos_r": 0.0, "pf": 0.0, "sh": 0.0, "dsr": 0.0, "q_pos": 0}
    ra = tk[r_col].to_numpy(float)
    ta = tk["xt"].to_numpy(np.int64)
    dr = pd.Series(ra).groupby(ta // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    sh = float(dr.mean() / dr.std(ddof=1) * math.sqrt(365.0)) if dr.std(ddof=1) > 0 else 0.0
    _, dsr = deflated_sharpe(pd.Series(dr, index=all_days), m_trials=m_trials)
    eq = np.cumsum(dr); pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    is_r = float(tk[tk["xt"] < TS_IS_END][r_col].sum())
    oo = tk[tk["ts_entry"] >= TS_OOS_START]
    ora = oo[r_col].to_numpy(float)
    oo_days = all_days[all_days >= (TS_OOS_START // 86400)]
    odr = pd.Series(ora).groupby(oo["xt"].to_numpy(np.int64) // 86400).sum().reindex(oo_days, fill_value=0.0).to_numpy(float)
    oo_sh = float(odr.mean() / odr.std(ddof=1) * math.sqrt(365.0)) if len(odr) > 5 and odr.std(ddof=1) > 0 else 0.0
    dt = pd.to_datetime(ta, unit="s", utc=True)
    qmap = tk.assign(q=dt.year.astype(str) + "Q" + dt.quarter.astype(str)).groupby("q")[r_col].sum().to_dict()
    return {
        "n": len(tk), "n_oos": len(oo), "wr": round(100.0 * float((ra > 0).mean()), 1),
        "pf": round(float(ra[ra > 0].sum() / max(1e-9, abs(ra[ra < 0].sum()))), 2),
        "exp_r": round(float(ra.mean()), 3), "tot_r": round(float(ra.sum()), 2),
        "is_r": round(is_r, 2), "oos_r": round(float(ora.sum()), 2), "oos_sh": round(oo_sh, 2),
        "sh": round(sh, 2), "dsr": round(100.0 * float(dsr), 1), "dd": round(float((eq - pk).min()), 2),
        "q_pos": int(sum(1 for v in qmap.values() if v > 0)), "q_tot": len(qmap),
        "taken_df": tk,
    }


def _mkt_imb_at(ts_arr: np.ndarray, mkt_ts: np.ndarray, mkt_imb: np.ndarray) -> np.ndarray:
    ks = np.searchsorted(mkt_ts + 14400, ts_arr, side="right") - 1
    return np.where(ks >= 0, mkt_imb[np.maximum(0, ks)], 0.0)


def collect_l1(c30: dict[str, Any], syms: list[str], mkt_ts: np.ndarray, mkt_imb: np.ndarray, *, oi_key: str, b_short: float, b_long: float, a_long: float, rsi_thr: float, spike_oi_pos: bool, use_funding: bool, mkt_short_max: float | None, exit_kw: dict[str, Any]) -> pd.DataFrame:
    b_idx = c30["_b_idx"]
    b_ma = c30["BTC"]["ma"]["s2200"]
    rows = []
    for sym in syms:
        c = c30.get(sym)
        if not c or len(c["ts"]) < 30: continue
        ts, op, hi, lo, cl = c["ts"], c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float)
        fbp = c["fbp"].astype(float) if use_funding else np.zeros(len(ts), dtype=float)
        atr, sz, lz, upw, rsi, a_ma = c["atr"], c["sz"], c["lz"], c["upw"], c["rsi"], c["ma"]["s2200"]
        oi_src = c[oi_key]
        qv24_a, prem24_a, ls_a, ex_a, bns_a = c["qvol24"], c["prem24"], c["ls_ratio"], c["ex_count"], c["bn_share"]
        imb_a = _mkt_imb_at(ts + 1800, mkt_ts, mkt_imb)
        for side in ("short", "long"):
            sk = -1
            for i in range(2, len(ts) - 5):
                if i < sk: continue
                if side == "short":
                    if not (np.isfinite(sz[i]) and sz[i] > 1.75 and upw[i] >= 0.35): continue
                    if spike_oi_pos and not (np.isfinite(oi_src[i]) and oi_src[i] > 0.0): continue
                    conf = -1; ext = hi[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        if hi[j] > ext: ext = hi[j]
                        if cl[j] < lo[i]: conf = j; break
                    sk = (conf if conf >= 0 else i) + 2
                    if conf < 0: continue
                    if not (np.isfinite(oi_src[conf]) and oi_src[conf] <= -0.5): continue
                    if mkt_short_max is not None and imb_a[conf] > mkt_short_max: continue
                    bi = b_idx.get(int(ts[conf]))
                    if bi is None or not np.isfinite(b_ma[bi]) or not np.isfinite(a_ma[conf]): continue
                    if not (b_ma[bi] <= b_short and rsi[conf] < (100.0 - rsi_thr)): continue
                    slp = float(max(ext, hi[conf]) + 0.5 * atr[conf])
                else:
                    if not (np.isfinite(lz[i]) and lz[i] > 1.75): continue
                    if spike_oi_pos and not (np.isfinite(oi_src[i]) and oi_src[i] > 0.0): continue
                    conf = -1; ext = lo[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        if lo[j] < ext: ext = lo[j]
                        if cl[j] > hi[i]: conf = j; break
                    sk = (conf if conf >= 0 else i) + 2
                    if conf < 0: continue
                    if not (np.isfinite(oi_src[conf]) and oi_src[conf] <= 0.0): continue
                    bi = b_idx.get(int(ts[conf]))
                    if bi is None or not np.isfinite(b_ma[bi]) or not np.isfinite(a_ma[conf]): continue
                    if not (b_ma[bi] >= b_long and a_ma[conf] >= a_long and rsi[conf] > rsi_thr): continue
                    slp = float(min(ext, lo[conf]) - 0.5 * atr[conf])
                at = float(atr[conf]); ep = float(op[conf + 1])
                if not math.isfinite(at) or at <= 0 or ep <= 0: continue
                r10, xt, mfe, hb = sim_exit_micro(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, bar_sec=1800, **exit_kw)
                if math.isfinite(r10):
                    rows.append({
                        "sym": sym, "side": side, "ts_entry": int(ts[conf]) + 1800, "xt": xt, "r10": r10,
                        "qvol24": float(qv24_a[conf]) if np.isfinite(qv24_a[conf]) else 0.0,
                        "entry_px": ep, "sl_px": slp, "atr": at, "mfe": mfe, "hb": hb,
                        "prem24": float(prem24_a[conf]) if np.isfinite(prem24_a[conf]) else np.nan,
                        "oi1d": float(c["oi1d"][conf]) if np.isfinite(c["oi1d"][conf]) else np.nan,
                        "fbp24": float(c["fbp24"][conf]) if np.isfinite(c["fbp24"][conf]) else np.nan,
                        "ls_ratio": float(ls_a[conf]) if np.isfinite(ls_a[conf]) else np.nan,
                        "top_ls": float(c["top_ls"][conf]) if np.isfinite(c["top_ls"][conf]) else np.nan,
                        "taker_ls": float(c["taker_ls"][conf]) if np.isfinite(c["taker_ls"][conf]) else np.nan,
                        "ex_count": float(ex_a[conf]), "bn_share": float(bns_a[conf]) if np.isfinite(bns_a[conf]) else np.nan,
                        "atr_pct": float(c["atr_pct"][conf]) if np.isfinite(c["atr_pct"][conf]) else np.nan,
                        "bbw_pct": float(c["bbw_pct"][conf]) if np.isfinite(c["bbw_pct"][conf]) else np.nan,
                        "e233_slp": float(c["e233_slp"][conf]) if np.isfinite(c["e233_slp"][conf]) else np.nan,
                        "liq_z": float(sz[i] if side == "short" else lz[i]),
                        "mkt_imb": float(imb_a[conf]),
                        "btc_ma": float(b_ma[b_idx[int(ts[conf])]]),
                        "a_ma": float(a_ma[conf]),
                        "hour_utc": int((int(ts[conf]) + 1800) % 86400 // 3600),
                        "dow": int(((int(ts[conf]) + 1800) // 86400 + 3) % 7),
                    })
    return add_tier_costs(pd.DataFrame(rows))


def collect_brk_micro(cache: dict[str, Any], c4_all: dict[str, Any], syms: list[str], bar_sec: int, mkt_ts: np.ndarray, mkt_imb: np.ndarray, *, ma_name: str, dist_thr: float, z_min: float, rng_max: float, ttl: int, use_vwap: bool, vz_min: float, vz_max: float, brk_min: float, brk_max: float, enforce_vol: bool, vol_mult: float, oi_neg: bool, bf7_ok: bool, sl_mult: float, sl_wick: bool, req_e4_slp: bool, long_prem_min: float | None, min_ex_cnt: int, exit_kw: dict[str, Any]) -> pd.DataFrame:
    b_idx = cache["_b_idx"]
    b_f7 = cache["BTC"]["f7"]
    rows = []
    for sym in syms:
        c = cache.get(sym)
        if not c or len(c["ts"]) < 25: continue
        ts, op, hi, lo, cl, qv = c["ts"], c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float), c["qv"].astype(float)
        fbp = c["fbp"].astype(float)
        atr, sz, lz, oi1d, md = c["atr"], c["sz"], c["lz"], c["oi1d"], c["ma"][ma_name]
        vz = c["v_utc"] if use_vwap else np.zeros(len(ts))
        e4 = c4_all.get(sym)
        e4_cl = (e4["ts"] + 14400) if e4 is not None else None
        e4_slp = e4["e233_slp"] if e4 is not None else None
        imb_a = _mkt_imb_at(ts + bar_sec, mkt_ts, mkt_imb)
        watches: list[dict[str, Any]] = []
        for i in range(1, len(ts) - 4):
            cur_ts = int(ts[i])
            triggered, kept = [], []
            for w in watches:
                if i - w["sp_i"] > ttl: continue
                sd_ = w["side"]
                if sd_ == "long":
                    if cl[i] < w["lo"]: continue
                    bp_v = (cl[i] - w["hi"]) / max(1e-12, w["hi"]) * 100.0
                else:
                    if cl[i] > w["hi"]: continue
                    bp_v = (w["lo"] - cl[i]) / max(1e-12, w["lo"]) * 100.0
                if brk_min < bp_v <= brk_max:
                    if (not enforce_vol) or qv[i] > w["vol"] * vol_mult:
                        triggered.append({**w, "bp_v": bp_v, "v_rat": qv[i] / max(1e-9, w["vol"])})
                elif bp_v <= brk_min:
                    kept.append(w)
            watches = kept
            if triggered and np.isfinite(atr[i]) and atr[i] > 0 and np.isfinite(md[i]):
                triggered.sort(key=lambda x: x["sp_i"], reverse=True)
                w = triggered[0]
                sd_ = w["side"]; sgn = 1.0 if sd_ == "long" else -1.0
                ok = (sgn * md[i] >= dist_thr)
                if ok and oi_neg:
                    ok = bool(np.isfinite(oi1d[i]) and oi1d[i] < 0.0)
                if ok and bf7_ok:
                    bi = b_idx.get(cur_ts)
                    ok = bool(bi is not None and np.isfinite(b_f7[bi]) and sgn * b_f7[bi] >= 0.0)
                if ok and req_e4_slp and e4_cl is not None:
                    k4 = int(np.searchsorted(e4_cl, cur_ts + bar_sec, side="right")) - 1
                    ok = bool(k4 >= 0 and np.isfinite(e4_slp[k4]) and sgn * float(e4_slp[k4]) > 0.0)
                if ok and sd_ == "long" and long_prem_min is not None:
                    p24 = float(c["prem24"][i])
                    ok = bool(np.isfinite(p24) and p24 >= long_prem_min)
                if ok and min_ex_cnt > 0:
                    ok = bool(c["ex_count"][w["sp_i"]] >= min_ex_cnt)
                if ok:
                    ep = float(op[i + 1]); at = float(atr[i])
                    if sl_wick:
                        d_sl = max(0.75 * at, (ep - w["lo"] + 0.25 * at) if sgn > 0 else (w["hi"] - ep + 0.25 * at))
                        d_sl = min(d_sl, sl_mult * at)
                    else:
                        d_sl = sl_mult * at
                    slp = ep - sgn * d_sl
                    r10, xt, mfe, hb = sim_exit_micro(op, hi, lo, cl, ts, fbp, i + 1, sd_, slp, at, bar_sec=bar_sec, **exit_kw)
                    if math.isfinite(r10):
                        k4 = int(np.searchsorted(e4_cl, cur_ts + bar_sec, side="right")) - 1 if e4_cl is not None else -1
                        rows.append({
                            "sym": sym, "side": sd_, "ts_entry": cur_ts + bar_sec, "xt": xt, "r10": r10,
                            "qvol24": float(c["qvol24"][i]) if np.isfinite(c["qvol24"][i]) else 0.0,
                            "entry_px": ep, "sl_px": slp, "atr": at, "mfe": mfe, "hb": hb,
                            "age": i - w["sp_i"], "brk_pct": float(w["bp_v"]), "v_rat": float(w["v_rat"]),
                            "liq_z": float(w["z"]), "vz_sp": float(w["vz"]),
                            "prem24": float(c["prem24"][i]) if np.isfinite(c["prem24"][i]) else np.nan,
                            "oi1d": float(oi1d[i]) if np.isfinite(oi1d[i]) else np.nan,
                            "fbp24": float(c["fbp24"][i]) if np.isfinite(c["fbp24"][i]) else np.nan,
                            "ls_ratio": float(c["ls_ratio"][i]) if np.isfinite(c["ls_ratio"][i]) else np.nan,
                            "top_ls": float(c["top_ls"][i]) if np.isfinite(c["top_ls"][i]) else np.nan,
                            "taker_ls": float(c["taker_ls"][i]) if np.isfinite(c["taker_ls"][i]) else np.nan,
                            "ex_count": float(c["ex_count"][w["sp_i"]]),
                            "bn_share": float(c["bn_share"][w["sp_i"]]) if np.isfinite(c["bn_share"][w["sp_i"]]) else np.nan,
                            "atr_pct": float(c["atr_pct"][i]) if np.isfinite(c["atr_pct"][i]) else np.nan,
                            "bbw_pct": float(c["bbw_pct"][i]) if np.isfinite(c["bbw_pct"][i]) else np.nan,
                            "e4_slp": float(e4_slp[k4]) if (k4 >= 0 and np.isfinite(e4_slp[k4])) else np.nan,
                            "mkt_imb": float(imb_a[i]), "a_ma": float(md[i]),
                            "hour_utc": int((cur_ts + bar_sec) % 86400 // 3600),
                            "dow": int(((cur_ts + bar_sec) // 86400 + 3) % 7),
                        })
            rng_p = (hi[i] - lo[i]) / max(1e-12, lo[i]) * 100.0
            if rng_p > rng_max: continue
            if np.isfinite(sz[i]) and sz[i] > z_min and c["slq"][i] > c["llq"][i]:
                if (not use_vwap) or (np.isfinite(vz[i]) and vz_min <= vz[i] < vz_max):
                    watches.append({"sp_i": i, "side": "long", "hi": hi[i], "lo": lo[i], "vol": qv[i], "z": float(sz[i]), "vz": float(vz[i]) if use_vwap else 0.0})
            if np.isfinite(lz[i]) and lz[i] > z_min and c["llq"][i] > c["slq"][i]:
                if (not use_vwap) or (np.isfinite(vz[i]) and -vz_max < vz[i] <= -vz_min):
                    watches.append({"sp_i": i, "side": "short", "hi": hi[i], "lo": lo[i], "vol": qv[i], "z": float(lz[i]), "vz": float(vz[i]) if use_vwap else 0.0})
    return add_tier_costs(pd.DataFrame(rows))


def collect_l5_micro(tls: dict[str, Any], tl_key: str, tl_sec: int, ec: dict[str, Any], c4_all: dict[str, Any], ent_sec: int, syms: list[str], mkt_ts: np.ndarray, mkt_imb: np.ndarray, *, ma_key: str, z_min: float, liq_win: int, oi_neg: bool, bf7_ok: bool, req_e4_slp: bool, long_prem_min: float | None, exit_kw: dict[str, Any]) -> pd.DataFrame:
    b_idx = ec["_b_idx"]; b_f7 = ec["BTC"]["f7"]
    rows = []
    for sym in syms:
        if sym not in tls or sym not in ec: continue
        tl = tls[sym][tl_key]; c = ec[sym]
        tl_cl = tl["ts"] + tl_sec
        ts, op, hi, lo, cl = c["ts"], c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float)
        fbp = c["fbp"].astype(float); atr = c["atr"]; sz = c["sz"]; lz = c["lz"]; oi1d = c["oi1d"]; mg = c["ma"][ma_key]
        e4 = c4_all.get(sym); e4_cl = (e4["ts"] + 14400) if e4 is not None else None; e4_slp = e4["e233_slp"] if e4 is not None else None
        imb_a = _mkt_imb_at(ts + ent_sec, mkt_ts, mkt_imb)
        for i in range(60, len(ts) - 4):
            cur_ts = int(ts[i]); cur_cl = cur_ts + ent_sec
            k = int(np.searchsorted(tl_cl, cur_cl, side="right")) - 1
            kp = int(np.searchsorted(tl_cl, cur_ts, side="right")) - 1
            if k < 1 or kp < 0: continue
            ui, li, shi, slo = tl["u"][k], tl["l"][k], tl["s_hi"][k], tl["s_lo"][k]
            up, lp = tl["u"][kp], tl["l"][kp]
            if not (np.isfinite(ui) and np.isfinite(li) and np.isfinite(up) and np.isfinite(lp)): continue
            if tl_sec > ent_sec:
                px_k = cl[i]
                ui += (shi / 100.0) * px_k * ((cur_cl - int(tl_cl[k])) / float(tl_sec))
                li += (slo / 100.0) * px_k * ((cur_cl - int(tl_cl[k])) / float(tl_sec))
                up += (tl["s_hi"][kp] / 100.0) * px_k * max(0.0, (cur_ts - int(tl_cl[kp])) / float(tl_sec))
                lp += (tl["s_lo"][kp] / 100.0) * px_k * max(0.0, (cur_ts - int(tl_cl[kp])) / float(tl_sec))
            sd_ = None
            if cl[i] < li * 0.999 and cl[i - 1] >= lp * 0.999 and np.isfinite(mg[i]) and cl[i] <= cl[i] / (1.0 + mg[i] / 100.0):
                sd_ = "short"
            elif cl[i] > ui * 1.001 and cl[i - 1] <= up * 1.001 and np.isfinite(mg[i]) and mg[i] >= 0.0:
                sd_ = "long"
            if sd_ is None: continue
            sgn = 1.0 if sd_ == "long" else -1.0
            if sgn * float(mg[i]) < 0.0: continue
            j0 = max(0, i - liq_win + 1)
            mxz = float(np.nanmax(np.maximum(sz[j0:i + 1], lz[j0:i + 1])))
            if not (np.isfinite(mxz) and mxz > z_min): continue
            if oi_neg and not (np.isfinite(oi1d[i]) and oi1d[i] < 0.0): continue
            if bf7_ok:
                bi = b_idx.get(cur_ts)
                if bi is None or not np.isfinite(b_f7[bi]) or sgn * b_f7[bi] < 0.0: continue
            k4 = int(np.searchsorted(e4_cl, cur_cl, side="right")) - 1 if e4_cl is not None else -1
            if req_e4_slp and not (k4 >= 0 and np.isfinite(e4_slp[k4]) and sgn * float(e4_slp[k4]) > 0.0): continue
            if sd_ == "long" and long_prem_min is not None and not (np.isfinite(c["prem24"][i]) and c["prem24"][i] >= long_prem_min): continue
            at = float(atr[i]); ep = float(op[i + 1])
            if not math.isfinite(at) or at <= 0 or ep <= 0: continue
            slp = ep - sgn * 3.5 * at
            r10, xt, mfe, hb = sim_exit_micro(op, hi, lo, cl, ts, fbp, i + 1, sd_, slp, at, bar_sec=ent_sec, **exit_kw)
            if math.isfinite(r10):
                rows.append({
                    "sym": sym, "side": sd_, "ts_entry": cur_cl, "xt": xt, "r10": r10,
                    "qvol24": float(c["qvol24"][i]) if np.isfinite(c["qvol24"][i]) else 0.0,
                    "entry_px": ep, "sl_px": slp, "atr": at, "mfe": mfe, "hb": hb,
                    "liq_z": mxz, "prem24": float(c["prem24"][i]) if np.isfinite(c["prem24"][i]) else np.nan,
                    "oi1d": float(oi1d[i]) if np.isfinite(oi1d[i]) else np.nan,
                    "fbp24": float(c["fbp24"][i]) if np.isfinite(c["fbp24"][i]) else np.nan,
                    "ls_ratio": float(c["ls_ratio"][i]) if np.isfinite(c["ls_ratio"][i]) else np.nan,
                    "top_ls": float(c["top_ls"][i]) if np.isfinite(c["top_ls"][i]) else np.nan,
                    "taker_ls": float(c["taker_ls"][i]) if np.isfinite(c["taker_ls"][i]) else np.nan,
                    "ex_count": float(c["ex_count"][i]),
                    "bn_share": float(c["bn_share"][i]) if np.isfinite(c["bn_share"][i]) else np.nan,
                    "atr_pct": float(c["atr_pct"][i]) if np.isfinite(c["atr_pct"][i]) else np.nan,
                    "bbw_pct": float(c["bbw_pct"][i]) if np.isfinite(c["bbw_pct"][i]) else np.nan,
                    "e4_slp": float(e4_slp[k4]) if (k4 >= 0 and np.isfinite(e4_slp[k4])) else np.nan,
                    "mkt_imb": float(imb_a[i]), "a_ma": float(mg[i]),
                    "hour_utc": int(cur_cl % 86400 // 3600), "dow": int((cur_cl // 86400 + 3) % 7),
                })
    return add_tier_costs(pd.DataFrame(rows))


def collect_l6_micro(tls: dict[str, Any], out_k: str, out_s: int, inn_k: str, inn_s: int, ec: dict[str, Any], c4_all: dict[str, Any], ent_s: int, syms: list[str], mkt_ts: np.ndarray, mkt_imb: np.ndarray, *, ma_key: str, steep: float, liq_win: int, z_min: float, oi_neg: bool, bf7_ok: bool, req_e4_slp: bool, long_prem_min: float | None, sl_mult: float, norm_4x: bool, exit_kw: dict[str, Any]) -> pd.DataFrame:
    b_idx = ec["_b_idx"]; b_f7 = ec["BTC"]["f7"]
    sdiv = (float(out_s) / float(inn_s)) if norm_4x else 1.0
    rows = []
    for sym in syms:
        if sym not in tls or sym not in ec: continue
        to = tls[sym][out_k]; ti = tls[sym][inn_k]; c = ec[sym]
        ts, op, hi, lo, cl = c["ts"], c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float)
        n = len(ts)
        if n < 65: continue
        fbp = c["fbp"].astype(float); atr = c["atr"]; sz = c["sz"]; lz = c["lz"]; oi1d = c["oi1d"]; mg = c["ma"][ma_key]
        out_cl = to["ts"] + out_s; inn_cl = ti["ts"] + inn_s
        ko = np.searchsorted(out_cl, ts + ent_s, side="right") - 1
        ki = np.searchsorted(inn_cl, ts + ent_s, side="right") - 1
        kip = np.searchsorted(inn_cl, ts, side="right") - 1
        ok = (np.arange(n) >= 60) & (np.arange(n) < n - 4) & (ko >= 1) & (ki >= 1) & (kip >= 0) & np.isfinite(atr) & (atr > 0) & np.isfinite(mg)
        kos = np.maximum(0, ko); kis = np.maximum(0, ki); kips = np.maximum(0, kip)
        uo, lo_, soh, sol = to["u"][kos], to["l"][kos], to["s_hi"][kos], to["s_lo"][kos]
        ui, li, sih, sil = ti["u"][kis], ti["l"][kis], ti["s_hi"][kis], ti["s_lo"][kis]
        uip, lip = ti["u"][kips], ti["l"][kips]
        ok &= np.isfinite(uo) & np.isfinite(lo_) & np.isfinite(ui) & np.isfinite(li) & np.isfinite(uip) & np.isfinite(lip)
        ok &= (li > lo_ * 0.995) & (ui < uo * 1.005)
        clp = np.roll(cl, 1); clp[0] = cl[0]
        sm = ok & (sil > 0) & (sil >= steep * np.maximum(0.01 / sdiv, np.abs(sol) / sdiv)) & (cl < li * 0.999) & (clp >= lip * 0.999) & (cl < uo) & (mg <= 0)
        lm = ok & (sih < 0) & (np.abs(sih) >= steep * np.maximum(0.01 / sdiv, np.abs(soh) / sdiv)) & (cl > ui * 1.001) & (clp <= uip * 1.001) & (cl > lo_) & (mg >= 0)
        mxz = pd.Series(np.maximum(np.nan_to_num(sz, nan=0.0), np.nan_to_num(lz, nan=0.0))).rolling(liq_win, min_periods=1).max().to_numpy()
        sm &= (mxz > z_min); lm &= (mxz > z_min)
        if oi_neg:
            om = np.isfinite(oi1d) & (oi1d < 0.0)
            sm &= om; lm &= om
        idxs = np.where(sm | lm)[0]
        if len(idxs) == 0: continue
        e4 = c4_all.get(sym); e4_cl = (e4["ts"] + 14400) if e4 is not None else None; e4_slp = e4["e233_slp"] if e4 is not None else None
        imb_a = _mkt_imb_at(ts + ent_s, mkt_ts, mkt_imb)
        for i in idxs:
            sd_ = "short" if sm[i] else "long"
            sgn = 1.0 if sd_ == "long" else -1.0
            cur_ts = int(ts[i]); cur_cl = cur_ts + ent_s
            if bf7_ok:
                bi = b_idx.get(cur_ts)
                if bi is None or not np.isfinite(b_f7[bi]) or sgn * b_f7[bi] < 0.0: continue
            k4 = int(np.searchsorted(e4_cl, cur_cl, side="right")) - 1 if e4_cl is not None else -1
            if req_e4_slp and not (k4 >= 0 and np.isfinite(e4_slp[k4]) and sgn * float(e4_slp[k4]) > 0.0): continue
            if sd_ == "long" and long_prem_min is not None and not (np.isfinite(c["prem24"][i]) and c["prem24"][i] >= long_prem_min): continue
            ep = float(op[i + 1]); at = float(atr[i]); slp = ep - sgn * sl_mult * at
            r10, xt, mfe, hb = sim_exit_micro(op, hi, lo, cl, ts, fbp, i + 1, sd_, slp, at, bar_sec=ent_s, **exit_kw)
            if math.isfinite(r10):
                rows.append({
                    "sym": sym, "side": sd_, "ts_entry": cur_cl, "xt": xt, "r10": r10,
                    "qvol24": float(c["qvol24"][i]) if np.isfinite(c["qvol24"][i]) else 0.0,
                    "entry_px": ep, "sl_px": slp, "atr": at, "mfe": mfe, "hb": hb,
                    "liq_z": float(mxz[i]), "prem24": float(c["prem24"][i]) if np.isfinite(c["prem24"][i]) else np.nan,
                    "oi1d": float(oi1d[i]) if np.isfinite(oi1d[i]) else np.nan,
                    "fbp24": float(c["fbp24"][i]) if np.isfinite(c["fbp24"][i]) else np.nan,
                    "ls_ratio": float(c["ls_ratio"][i]) if np.isfinite(c["ls_ratio"][i]) else np.nan,
                    "top_ls": float(c["top_ls"][i]) if np.isfinite(c["top_ls"][i]) else np.nan,
                    "taker_ls": float(c["taker_ls"][i]) if np.isfinite(c["taker_ls"][i]) else np.nan,
                    "ex_count": float(c["ex_count"][i]),
                    "bn_share": float(c["bn_share"][i]) if np.isfinite(c["bn_share"][i]) else np.nan,
                    "atr_pct": float(c["atr_pct"][i]) if np.isfinite(c["atr_pct"][i]) else np.nan,
                    "bbw_pct": float(c["bbw_pct"][i]) if np.isfinite(c["bbw_pct"][i]) else np.nan,
                    "e4_slp": float(e4_slp[k4]) if (k4 >= 0 and np.isfinite(e4_slp[k4])) else np.nan,
                    "mkt_imb": float(imb_a[i]), "a_ma": float(mg[i]),
                    "hour_utc": int(cur_cl % 86400 // 3600), "dow": int((cur_cl // 86400 + 3) % 7),
                })
    return add_tier_costs(pd.DataFrame(rows))


def main() -> None:
    t0 = time.time()
    print(f"Loading cache {CACHE_PKL}...", flush=True)
    with CACHE_PKL.open("rb") as f:
        P = pickle.load(f)
    c30, c1, c4, c6, tls, ac_map = P["c30"], P["c1"], P["c4"], P["c6"], P["tls"], P["ac_map"]
    mkt_ts, mkt_imb = P["mkt_imb_4h_ts"], P["mkt_imb_4h"]
    all_days = np.arange(int(c4["BTC"]["ts"][0] // 86400), int(c4["BTC"]["ts"][-1] // 86400) + 1, dtype=np.int64)
    cry = sorted([s for s, a in ac_map.items() if a == "CRYPTO"])
    a33 = [s for s in OPT_ALL33 if s in c4]
    ov25 = [s for s in sorted(OV25) if s in c30]
    print(f"Loaded in {time.time()-t0:.1f}s | CRY={len(cry)} ALL33={len(a33)} OV25={len(ov25)}", flush=True)

    rep: dict[str, Any] = {"experiments": {}, "winners": {}}
    pool: dict[str, pd.DataFrame] = {}

    def _run_exp(lane: str, tag: str, df: pd.DataFrame, min_q: float = 0.0, cd: int = 0) -> dict[str, Any]:
        st = eval_c8(df, all_days, cap=8, min_qvol24=min_q, cd_sec=cd, r_col="r_real", m_trials=300)
        st_s = eval_c8(df, all_days, cap=8, min_qvol24=min_q, cd_sec=cd, r_col="r_stress", m_trials=300)
        tk = st.pop("taken_df", pd.DataFrame()); st_s.pop("taken_df", None)
        rec = {k: v for k, v in st.items()}
        rec["st_pf"] = st_s["pf"]; rec["st_r"] = st_s["tot_r"]
        rep["experiments"].setdefault(lane, {})[tag] = rec
        print(f"  [{lane}] {tag:34s} | N={rec['n']:4d} WR={rec.get('wr',0):4.1f}% PF={rec['pf']:.2f} R={rec['tot_r']:+6.1f} (IS {rec['is_r']:+5.1f} / OOS {rec['oos_r']:+5.1f}) Sh={rec['sh']:+.2f} Q+={rec['q_pos']}/{rec.get('q_tot',0)} stPF={rec['st_pf']:.2f}", flush=True)
        return rec

    # ── L1: Fixed 0-funding baseline + 2h/4h OI + exit micro + mkt_imb gate ──
    print("\n=== L1 MICRO-OPT ===", flush=True)
    l1_specs = [
        ("base_res_0fund", "oi2h", 0.0, 0.0, 0.0, 50.0, False, False, None, dict(tp_r=8.0, tr_atr=3.25, tr_at=2.0, floor_r=0.5, max_bars=192)),
        ("base_res_fund",  "oi2h", 0.0, 0.0, 0.0, 50.0, False, True,  None, dict(tp_r=8.0, tr_atr=3.25, tr_at=2.0, floor_r=0.5, max_bars=192)),
        ("live_2h_CH8",    "oi2h", -5.0, 0.5, 0.5, 52.0, True, True,  None, dict(tp_r=8.0, tr_atr=3.25, tr_at=2.0, floor_r=0.5, max_bars=192)),
        ("live_4h_CH8",    "oi4h", -5.0, 0.5, 0.5, 52.0, True, True,  None, dict(tp_r=8.0, tr_atr=3.25, tr_at=2.0, floor_r=0.5, max_bars=192)),
        ("live_4h_mkt030", "oi4h", -5.0, 0.5, 0.5, 52.0, True, True,  0.30, dict(tp_r=8.0, tr_atr=3.25, tr_at=2.0, floor_r=0.5, max_bars=192)),
        ("live_4h_cut24",  "oi4h", -5.0, 0.5, 0.5, 52.0, True, True,  None, dict(tp_r=8.0, tr_atr=3.25, tr_at=2.0, floor_r=0.5, early_cut_bars=48, early_cut_mfe=0.35, max_bars=192)),
        ("live_4h_BE15",   "oi4h", -5.0, 0.5, 0.5, 52.0, True, True,  None, dict(tp_r=8.0, tr_atr=3.25, tr_at=2.0, floor_r=0.5, be_at=1.5, max_bars=192)),
        ("live_4h_PART2R", "oi4h", -5.0, 0.5, 0.5, 52.0, True, True,  None, dict(tp_r=8.0, tr_atr=3.25, tr_at=2.0, floor_r=0.5, partial_2r=True, max_bars=192)),
        ("live_4h_F4R",    "oi4h", -5.0, 0.5, 0.5, 52.0, True, True,  None, dict(tp_r=4.0, max_bars=192)),
    ]
    for tag, oik, bs, bl, al, rt, sp, uf, mk, ex in l1_specs:
        df_ = collect_l1(c30, ov25, mkt_ts, mkt_imb, oi_key=oik, b_short=bs, b_long=bl, a_long=al, rsi_thr=rt, spike_oi_pos=sp, use_funding=uf, mkt_short_max=mk, exit_kw=ex)
        _run_exp("L1", tag, df_, min_q=0.0)
        if tag in ("live_4h_CH8", "live_4h_mkt030", "live_4h_cut24", "live_2h_CH8"):
            pool[f"L1_{tag}"] = df_

    # ── L2: 4H Breakout (EMA/dist/rng/vRat/e4_slp/prem24/exits) ──
    print("\n=== L2 MICRO-OPT ===", flush=True)
    l2_specs = [
        ("A33_S275_base",     a33, "SMA275", 0.0, 1.25, 5.0, 1.0, False, None, 0, dict(tp_r=2.0, max_bars=120)),
        ("A33_S275_F3R",      a33, "SMA275", 0.0, 1.25, 5.0, 1.0, False, None, 0, dict(tp_r=3.0, max_bars=120)),
        ("A33_S275_e4slp",    a33, "SMA275", 0.0, 1.25, 5.0, 1.0, True,  -2.0, 0, dict(tp_r=2.5, max_bars=120)),
        ("A33_E233_v125_e4",  a33, "EMA233", 0.0, 1.25, 5.0, 1.25, True, -2.0, 0, dict(tp_r=2.5, max_bars=120)),
        ("A33_E144_d2_e4",    a33, "EMA144", 2.0, 1.25, 5.0, 1.0, True,  -2.0, 0, dict(tp_r=2.5, max_bars=120)),
        ("A33_S275_r2_e4",    a33, "SMA275", 0.0, 1.25, 2.0, 1.0, True,  -2.0, 0, dict(tp_r=2.5, max_bars=120)),
        ("CRY_E233_v125_e4",  cry, "EMA233", 0.0, 1.50, 5.0, 1.25, True, -2.0, 0, dict(tp_r=3.0, max_bars=120)),
        ("CRY_E233_PART_e4",  cry, "EMA233", 0.0, 1.50, 5.0, 1.25, True, -2.0, 0, dict(tp_r=6.0, tr_atr=3.25, tr_at=2.0, partial_2r=True, max_bars=120)),
    ]
    for tag, sy, ma, dt, zm, rm, vm, es, lp, mex, ex in l2_specs:
        df_ = collect_brk_micro(c4, c4, sy, 14400, mkt_ts, mkt_imb, ma_name=ma, dist_thr=dt, z_min=zm, rng_max=rm, ttl=6, use_vwap=False, vz_min=0, vz_max=99, brk_min=0, brk_max=99, enforce_vol=True, vol_mult=vm, oi_neg=False, bf7_ok=False, sl_mult=3.5, sl_wick=True, req_e4_slp=es, long_prem_min=lp, min_ex_cnt=mex, exit_kw=ex)
        _run_exp("L2", tag, df_, min_q=15e6, cd=43200)
        if tag in ("A33_S275_base", "A33_S275_e4slp", "CRY_E233_v125_e4"):
            pool[f"L2_{tag}"] = df_

    # ── L3: 4H VWAP-Band W9B (e4_slp + prem24 + CRY + exit micro) ──
    print("\n=== L3 MICRO-OPT ===", flush=True)
    l3_specs = [
        ("A33_E233_base",     a33, "EMA233", True,  False, None, 0, dict(tp_r=3.0, max_bars=120)),
        ("A33_E233_e4_p2",    a33, "EMA233", True,  True,  -2.0, 0, dict(tp_r=3.0, max_bars=120)),
        ("A33_E233_noBF7_e4", a33, "EMA233", False, True,  -2.0, 0, dict(tp_r=3.0, max_bars=120)),
        ("CRY_E233_noBF7_e4", cry, "EMA233", False, True,  -2.0, 0, dict(tp_r=3.0, max_bars=120)),
        ("CRY_E233_BF7_e4",   cry, "EMA233", True,  True,  -2.0, 0, dict(tp_r=3.0, max_bars=120)),
        ("CRY_E233_cut24",    cry, "EMA233", True,  True,  -2.0, 0, dict(tp_r=3.5, early_cut_bars=12, early_cut_mfe=0.35, max_bars=120)),
        ("CRY_S275_e4_CH",    cry, "SMA275", False, True,  -2.0, 0, dict(tp_r=6.0, tr_atr=3.25, tr_at=2.0, floor_r=0.5, max_bars=120)),
    ]
    for tag, sy, ma, bf, es, lp, mex, ex in l3_specs:
        df_ = collect_brk_micro(c4, c4, sy, 14400, mkt_ts, mkt_imb, ma_name=ma, dist_thr=0.0, z_min=1.25, rng_max=5.0, ttl=6, use_vwap=True, vz_min=1.0, vz_max=2.5, brk_min=0.25, brk_max=1.5, enforce_vol=False, vol_mult=1.0, oi_neg=True, bf7_ok=bf, sl_mult=3.5, sl_wick=False, req_e4_slp=es, long_prem_min=lp, min_ex_cnt=mex, exit_kw=ex)
        _run_exp("L3", tag, df_, min_q=15e6)
        if tag in ("A33_E233_base", "CRY_E233_BF7_e4", "CRY_E233_noBF7_e4"):
            pool[f"L3_{tag}"] = df_

    # ── L4: 6H VWAP-Band W9B (our #1 Sharpe lane!) ──
    print("\n=== L4 MICRO-OPT ===", flush=True)
    l4_specs = [
        ("A33_S183_base",     a33, "SMA183", True,  False, None, dict(tp_r=2.0, max_bars=80)),
        ("A33_S183_F3R",      a33, "SMA183", True,  False, None, dict(tp_r=3.0, max_bars=80)),
        ("A33_S183_e4_p2",    a33, "SMA183", True,  True,  -2.0, dict(tp_r=2.5, max_bars=80)),
        ("CRY_S183_BF7_e4",   cry, "SMA183", True,  True,  -2.0, dict(tp_r=2.5, max_bars=80)),
        ("CRY_S183_noBF7_e4", cry, "SMA183", False, True,  -2.0, dict(tp_r=2.5, max_bars=80)),
        ("CRY_E144_BF7_e4",   cry, "EMA144", True,  True,  -2.0, dict(tp_r=2.5, max_bars=80)),
        ("CRY_S183_BE12",     cry, "SMA183", True,  True,  -2.0, dict(tp_r=3.0, be_at=1.2, max_bars=80)),
        ("CRY_S183_PART",     cry, "SMA183", True,  True,  -2.0, dict(tp_r=6.0, tr_atr=3.25, tr_at=2.0, partial_2r=True, max_bars=80)),
    ]
    for tag, sy, ma, bf, es, lp, ex in l4_specs:
        df_ = collect_brk_micro(c6, c4, sy, 21600, mkt_ts, mkt_imb, ma_name=ma, dist_thr=0.0, z_min=1.25, rng_max=5.0, ttl=6, use_vwap=True, vz_min=1.0, vz_max=2.5, brk_min=0.25, brk_max=1.5, enforce_vol=False, vol_mult=1.0, oi_neg=True, bf7_ok=bf, sl_mult=3.5, sl_wick=False, req_e4_slp=es, long_prem_min=lp, min_ex_cnt=0, exit_kw=ex)
        _run_exp("L4", tag, df_, min_q=15e6)
        if tag in ("A33_S183_base", "CRY_S183_BF7_e4", "CRY_S183_noBF7_e4", "CRY_E144_BF7_e4"):
            pool[f"L4_{tag}"] = df_

    # ── L5: 4H/6H/1D Trendline Break ──
    print("\n=== L5 MICRO-OPT ===", flush=True)
    l5_specs = [
        ("A33_4H_base",      "tl_4h", 14400, c4, 14400, a33, "SMA275", True,  False, None, dict(tp_r=3.0, max_bars=120)),
        ("A33_4H_e4_p2",     "tl_4h", 14400, c4, 14400, a33, "SMA275", True,  True,  -2.0, dict(tp_r=3.0, max_bars=120)),
        ("CRY_4H_noBF7_e4",  "tl_4h", 14400, c4, 14400, cry, "EMA233", False, True,  -2.0, dict(tp_r=3.0, max_bars=120)),
        ("CRY_4H_BF7_e4",    "tl_4h", 14400, c4, 14400, cry, "EMA233", True,  True,  -2.0, dict(tp_r=3.0, max_bars=120)),
        ("CRY_1D4H_e4_p2",   "tl_1d", 86400, c4, 14400, cry, "EMA233", False, True,  -2.0, dict(tp_r=3.0, max_bars=120)),
        ("CRY_6H_e4_p2",     "tl_6h", 21600, c6, 21600, cry, "SMA183", False, True,  -2.0, dict(tp_r=2.5, max_bars=80)),
        ("CRY_4H_cut12",     "tl_4h", 14400, c4, 14400, cry, "EMA233", False, True,  -2.0, dict(tp_r=3.5, early_cut_bars=12, early_cut_mfe=0.35, max_bars=120)),
    ]
    for tag, tk, ts_, ec, es_, sy, mk, bf, e4s, lp, ex in l5_specs:
        df_ = collect_l5_micro(tls, tk, ts_, ec, c4, es_, sy, mkt_ts, mkt_imb, ma_key=mk, z_min=1.25, liq_win=6, oi_neg=True, bf7_ok=bf, req_e4_slp=e4s, long_prem_min=lp, exit_kw=ex)
        _run_exp("L5", tag, df_, min_q=15e6)
        if tag in ("A33_4H_base", "CRY_4H_noBF7_e4", "CRY_1D4H_e4_p2", "CRY_6H_e4_p2"):
            pool[f"L5_{tag}"] = df_

    # ── L6: Nested 4H->1H Dual-Scale Wedge ──
    print("\n=== L6 MICRO-OPT ===", flush=True)
    l6_specs = [
        ("UPG_6x_E233_F3R",   cry, "EMA233", 1.5, 24, False, True, -2.0, 3.5, False, 15e6, dict(tp_r=3.0, max_bars=240)),
        ("UPG_6x_q25M_F3R",   cry, "EMA233", 1.5, 24, False, True, -2.0, 3.5, False, 25e6, dict(tp_r=3.0, max_bars=240)),
        ("UPG_6x_q50M_F3R",   cry, "EMA233", 1.5, 24, False, True, -2.0, 3.5, False, 50e6, dict(tp_r=3.0, max_bars=240)),
        ("UPG_6x_F4R",        cry, "EMA233", 1.5, 24, False, True, -2.0, 3.5, False, 15e6, dict(tp_r=4.0, max_bars=240)),
        ("UPG_6x_CHAND",      cry, "EMA233", 1.5, 24, False, True, -2.0, 3.5, False, 15e6, dict(tp_r=8.0, tr_atr=3.25, tr_at=2.0, floor_r=0.5, max_bars=240)),
        ("UPG_6x_PART2R",     cry, "EMA233", 1.5, 24, False, True, -2.0, 3.5, False, 15e6, dict(tp_r=6.0, tr_atr=3.25, tr_at=2.0, partial_2r=True, max_bars=240)),
        ("UPG_6x_cut48",      cry, "EMA233", 1.5, 24, False, True, -2.0, 3.5, False, 15e6, dict(tp_r=3.5, early_cut_bars=48, early_cut_mfe=0.35, max_bars=240)),
        ("UPG_6x_BE15",       cry, "EMA233", 1.5, 24, False, True, -2.0, 3.5, False, 15e6, dict(tp_r=3.5, be_at=1.5, max_bars=240)),
        ("UPG_6x_E144",       cry, "EMA144", 1.5, 24, False, True, -2.0, 3.5, False, 15e6, dict(tp_r=3.0, max_bars=240)),
        ("UPG_6x_st20",       cry, "EMA233", 2.0, 24, False, True, -2.0, 3.5, False, 15e6, dict(tp_r=3.0, max_bars=240)),
        ("UPG_6x_BF7_e4",     cry, "EMA233", 1.5, 24, True,  True, -2.0, 3.5, False, 15e6, dict(tp_r=3.0, max_bars=240)),
        ("UPG_6x_max120",     cry, "EMA233", 1.5, 24, False, True, -2.0, 3.5, False, 15e6, dict(tp_r=3.0, max_bars=120)),
    ]
    for tag, sy, mk, stp, lw, bf, e4s, lp, slm, n4, mq, ex in l6_specs:
        df_ = collect_l6_micro(tls, "tl_4h", 14400, "tl_1h", 3600, c1, c4, 3600, sy, mkt_ts, mkt_imb, ma_key=mk, steep=stp, liq_win=lw, z_min=1.25, oi_neg=True, bf7_ok=bf, req_e4_slp=e4s, long_prem_min=lp, sl_mult=slm, norm_4x=n4, exit_kw=ex)
        _run_exp("L6", tag, df_, min_q=mq)
        if tag in ("UPG_6x_E233_F3R", "UPG_6x_q25M_F3R", "UPG_6x_F4R", "UPG_6x_CHAND", "UPG_6x_cut48", "UPG_6x_BF7_e4"):
            pool[f"L6_{tag}"] = df_

    # Save JSON + raw trade pool
    rep["elapsed_sec"] = round(time.time() - t0, 1)
    OUT_JSON.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    with OUT_TRADES.open("wb") as f:
        pickle.dump(pool, f, protocol=pickle.HIGHEST_PROTOCOL)
    print(f"\nDONE hf_02 in {time.time()-t0:.1f}s -> {OUT_JSON} & {OUT_TRADES} ({len(pool)} pools)", flush=True)


if __name__ == "__main__":
    main()
