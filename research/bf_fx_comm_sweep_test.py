#!/usr/bin/env python3
"""Strict Causal Backtest of Forex & Commodity Liquidation/Stop Sweeps (BF7 FX + BF7 Comm).

No lookahead: signal evaluated at bar i close -> fills at bar i+1 open.
Chronological split: IS < 2026-04-01 | 20d gap | OOS >= 2026-04-21.
Realistic CFD costs: FX 4bp fee/spread half-turn + 0.05R SL slip (Stress: 10bp + 0.15R); Comm 8bp + 0.06R (Stress: 18bp + 0.20R).
"""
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

from research.hf_02_micro_opt_l1_l6 import sim_exit_micro
from research.hf_04_ml_sizing_portfolio_bf import TS_IS_END, TS_OOS_START, hansen_spa_p

CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
UNI_JSON = REPO / "research" / "brightfunded_delta_universe.json"
OUT_JSON = REPO / "research" / "bf_fx_comm_sweep_report.json"


def hac_t_p(arr: np.ndarray, lags: int = 3) -> tuple[float, float]:
    n = len(arr)
    if n < 10:
        return 0.0, 1.0
    mu = float(arr.mean())
    e = arr - mu
    g0 = float(np.dot(e, e) / n)
    var = g0
    for l in range(1, min(lags + 1, n)):
        w = 1.0 - l / (lags + 1.0)
        gl = float(np.dot(e[l:], e[:-l]) / n)
        var += 2.0 * w * gl
    se = math.sqrt(max(1e-12, var / n))
    t = mu / se
    # Normal approx two-sided p
    p = math.erfc(abs(t) / math.sqrt(2.0))
    return round(t, 2), round(p, 4)


def run_sweep_variant(
    cache_tf: dict[str, Any],
    syms: list[str],
    bar_sec: int,
    *,
    don_win: int = 20,
    min_wick: float = 0.50,
    vol_z_min: float | None = None,
    req_oi_drop: bool = False,
    ma_mode: str = "ANY",     # ANY | WITH_EMA233 | COUNTER_EMA233
    sess_only: bool = False,  # London/NY hours 7..16 UTC
    tp_r: float = 2.0,
    sl_atr: float = 1.5,
    sl_mode: str = "ATR",     # ATR | SWEEP_WICK
    use_chand: bool = False,
    fee_bp: float = 4.0,
    sl_slip: float = 0.05,
    stress_bp: float = 10.0,
    stress_slip: float = 0.15,
) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for sym in syms:
        c = cache_tf.get(sym)
        if not c or len(c["ts"]) < 60:
            continue
        ts = c["ts"]
        op, hi, lo, cl = c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float)
        atr = c["atr"].astype(float)
        qv = c["qv"].astype(float)
        mg = c["ma"]["EMA233"]
        oi4 = c["oi4h"] if "oi4h" in c else np.full(len(ts), np.nan)
        fbp = np.zeros(len(ts), dtype=float)  # spot FX / Comm (swap guard checked separately; zero Binance funding)

        prh = pd.Series(hi).rolling(don_win, min_periods=max(5, don_win // 2)).max().shift(1).to_numpy(float)
        prl = pd.Series(lo).rolling(don_win, min_periods=max(5, don_win // 2)).min().shift(1).to_numpy(float)
        qv_s = pd.Series(qv)
        v_mu = qv_s.rolling(30, min_periods=10).mean().shift(1).to_numpy(float)
        v_sd = qv_s.rolling(30, min_periods=10).std(ddof=1).shift(1).to_numpy(float)
        vz = np.where(np.isfinite(v_sd) & (v_sd > 1e-9), (qv - v_mu) / v_sd, 0.0)
        hrs = pd.to_datetime(ts, unit="s", utc=True).hour.to_numpy(int)

        cool = -1
        for i in range(max(40, don_win + 5), len(ts) - 5):
            if i < cool or not (math.isfinite(atr[i]) and atr[i] > 0 and math.isfinite(prh[i]) and math.isfinite(prl[i])):
                continue
            if sess_only and not (7 <= hrs[i] <= 17):
                continue
            rng = hi[i] - lo[i]
            if rng <= 1e-12:
                continue
            if vol_z_min is not None and vz[i] < vol_z_min:
                continue
            if req_oi_drop and not (math.isfinite(oi4[i]) and oi4[i] < 0.0):
                continue

            up_wick = (hi[i] - max(op[i], cl[i])) / rng
            dn_wick = (min(op[i], cl[i]) - lo[i]) / rng

            sd_ = None
            # Bear sweep above prior high, close back below prior high
            if hi[i] > prh[i] and cl[i] < prh[i] and up_wick >= min_wick:
                sd_ = "short"
                ext_px = hi[i]
            # Bull sweep below prior low, close back above prior low
            elif lo[i] < prl[i] and cl[i] > prl[i] and dn_wick >= min_wick:
                sd_ = "long"
                ext_px = lo[i]
            if sd_ is None:
                continue

            sgn = 1.0 if sd_ == "long" else -1.0
            if ma_mode == "WITH_EMA233":
                if not (math.isfinite(mg[i]) and sgn * mg[i] > 0):
                    continue
            elif ma_mode == "COUNTER_EMA233":
                if not (math.isfinite(mg[i]) and sgn * mg[i] < 0):
                    continue

            ep = float(op[i + 1]); at = float(atr[i])
            if ep <= 0:
                continue
            if sl_mode == "SWEEP_WICK":
                dist = max(abs(ep - ext_px) + 0.25 * at, 0.75 * at)
                sl_px = ep - sgn * dist
            else:
                sl_px = ep - sgn * sl_atr * at

            ekw = {"tp_r": 4.0, "tr_atr": 2.0, "tr_at": 1.5, "floor_r": 0.25, "max_bars": 60} if use_chand else {"tp_r": tp_r, "max_bars": 48}
            r_raw, xt, mfe, hb = sim_exit_micro(op, hi, lo, cl, ts, fbp, i + 1, sd_, sl_px, at, bar_sec=bar_sec, fee_bp=0.0, **ekw)
            if not math.isfinite(r_raw):
                continue
            rf = max(0.0008, abs(ep - sl_px) / ep)
            neg = r_raw <= 0.0
            r_real = r_raw - (fee_bp / 10000.0) / rf - (sl_slip if neg else 0.0)
            r_stress = r_raw - (stress_bp / 10000.0) / rf - (stress_slip if neg else 0.0)
            cool = i + max(2, min(hb, 8))
            rows.append({
                "sym": sym, "side": sd_, "ts_entry": int(ts[i + 1]), "xt": xt,
                "r_raw": r_raw, "r_real": r_real, "r_stress": r_stress,
            })
    return pd.DataFrame(rows)


def summarize(name: str, df: pd.DataFrame, all_days: np.ndarray) -> dict[str, Any]:
    if df.empty or len(df) < 15:
        return {"name": name, "n": len(df)}
    ra = df["r_real"].to_numpy(float)
    rs = df["r_stress"].to_numpy(float)
    xt = df["xt"].to_numpy(np.int64)
    te = df["ts_entry"].to_numpy(np.int64)
    is_r = ra[xt < TS_IS_END]
    oo_r = ra[te >= TS_OOS_START]
    oo_df = df[df["ts_entry"] >= TS_OOS_START]

    dr = pd.Series(ra).groupby(xt // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    oo_days = all_days[all_days >= (TS_OOS_START // 86400)]
    odr = pd.Series(oo_r).groupby(oo_df["xt"].to_numpy(np.int64) // 86400).sum().reindex(oo_days, fill_value=0.0).to_numpy(float)

    pf = float(ra[ra > 0].sum() / max(1e-9, abs(ra[ra < 0].sum())))
    st_pf = float(rs[rs > 0].sum() / max(1e-9, abs(rs[rs < 0].sum())))
    is_pf = float(is_r[is_r > 0].sum() / max(1e-9, abs(is_r[is_r < 0].sum()))) if len(is_r) else 0.0
    oo_pf = float(oo_r[oo_r > 0].sum() / max(1e-9, abs(oo_r[oo_r < 0].sum()))) if len(oo_r) else 0.0
    sh = float(dr.mean() / dr.std(ddof=1) * math.sqrt(252.0)) if dr.std(ddof=1) > 0 else 0.0
    oo_sh = float(odr.mean() / odr.std(ddof=1) * math.sqrt(252.0)) if len(odr) > 5 and odr.std(ddof=1) > 0 else 0.0

    # HAC t-stat on per-trade R + bootstrap 95% CI on mean R
    t_hac, p_hac = hac_t_p(ra, lags=3)
    rng = np.random.default_rng(42)
    boots = [float(rng.choice(ra, size=len(ra), replace=True).mean()) for _ in range(1000)]
    ci_lo, ci_hi = float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))
    dt = pd.to_datetime(xt, unit="s", utc=True)
    qm = df.assign(q=dt.year.astype(str) + "Q" + dt.quarter.astype(str)).groupby("q")["r_real"].sum()
    return {
        "name": name, "n": len(ra), "n_is": len(is_r), "n_oos": len(oo_r),
        "wr_pct": round(100.0 * float((ra > 0).mean()), 1),
        "pf": round(pf, 2), "st_pf": round(st_pf, 2),
        "tot_r": round(float(ra.sum()), 1),
        "is_r": round(float(is_r.sum()), 1), "is_pf": round(is_pf, 2),
        "oos_r": round(float(oo_r.sum()), 1), "oos_pf": round(oo_pf, 2),
        "sh": round(sh, 2), "oo_sh": round(oo_sh, 2),
        "spa_oos": hansen_spa_p(odr) if len(oo_r) >= 15 else 1.0,
        "t_hac": t_hac, "p_hac": p_hac,
        "mean_r_ci95": [round(ci_lo, 4), round(ci_hi, 4)],
        "q_pos": int((qm > 0).sum()), "q_tot": int(len(qm)),
    }


def main() -> None:
    t0 = time.time()
    uni = json.loads(UNI_JSON.read_text(encoding="utf-8"))
    fx_syms = sorted(uni["bf_fx_cache"])
    comm_syms = sorted(uni["bf_commodities_cache"])
    P = pickle.load(CACHE_PKL.open("rb"))
    c4, c1 = P["c4"], P["c1"]
    h4_grid = c4["BTC"]["ts"]
    all_days = np.arange(int(h4_grid[0] // 86400), int(h4_grid[-1] // 86400) + 1, dtype=np.int64)

    fx_tests = [
        ("FX_4H_SWEEP_ANY_2R",       c4, 14400, dict(don_win=20, min_wick=0.45, tp_r=2.0, sl_atr=1.5)),
        ("FX_4H_SWEEP_TREND_2R",     c4, 14400, dict(don_win=20, min_wick=0.45, ma_mode="WITH_EMA233", tp_r=2.0, sl_atr=1.5)),
        ("FX_4H_SWEEP_WICKSL_2R",    c4, 14400, dict(don_win=20, min_wick=0.50, sl_mode="SWEEP_WICK", tp_r=2.0)),
        ("FX_4H_SWEEP_VOLZ125_2R",   c4, 14400, dict(don_win=20, min_wick=0.45, vol_z_min=1.25, tp_r=2.0, sl_atr=1.5)),
        ("FX_4H_SWEEP_VOL_TREND",    c4, 14400, dict(don_win=20, min_wick=0.45, vol_z_min=1.0, ma_mode="WITH_EMA233", tp_r=2.0, sl_atr=1.5)),
        ("FX_4H_SWEEP_OI_DROP",      c4, 14400, dict(don_win=20, min_wick=0.45, req_oi_drop=True, tp_r=2.0, sl_atr=1.5)),
        ("FX_1H_SWEEP_SESS_2R",      c1,  3600, dict(don_win=24, min_wick=0.50, sess_only=True, tp_r=2.0, sl_atr=1.5)),
        ("FX_1H_SWEEP_SESS_TREND",   c1,  3600, dict(don_win=24, min_wick=0.50, sess_only=True, ma_mode="WITH_EMA233", tp_r=2.0, sl_atr=1.5)),
        ("FX_1H_SWEEP_SESS_VOL15",   c1,  3600, dict(don_win=24, min_wick=0.50, sess_only=True, vol_z_min=1.5, tp_r=2.0, sl_atr=1.5)),
        ("FX_1H_SWEEP_SESS_WICKSL",  c1,  3600, dict(don_win=24, min_wick=0.50, sess_only=True, sl_mode="SWEEP_WICK", tp_r=2.0)),
    ]

    comm_tests = [
        ("COMM_4H_SWEEP_ANY_2R",     c4, 14400, dict(don_win=20, min_wick=0.45, tp_r=2.0, sl_atr=1.5, fee_bp=8.0, sl_slip=0.06, stress_bp=18.0, stress_slip=0.20)),
        ("COMM_4H_SWEEP_TREND_2R",   c4, 14400, dict(don_win=20, min_wick=0.45, ma_mode="WITH_EMA233", tp_r=2.0, sl_atr=1.5, fee_bp=8.0, sl_slip=0.06, stress_bp=18.0, stress_slip=0.20)),
        ("COMM_1H_SWEEP_SESS_TREND", c1,  3600, dict(don_win=24, min_wick=0.50, sess_only=True, ma_mode="WITH_EMA233", tp_r=2.0, sl_atr=1.5, fee_bp=8.0, sl_slip=0.06, stress_bp=18.0, stress_slip=0.20)),
    ]

    print(f"=== FOREX SWEEP TEST ({len(fx_syms)} pairs: {fx_syms}) ===", flush=True)
    print(f"  {'Variant':24s} | {'N':>4s} {'WR%':>5s} {'PF':>4s} {'stPF':>4s} {'TotR':>6s} | {'IS_R':>6s}({ 'PF':>4s}) {'OOS_R':>6s}({'PF':>4s}) | {'Sh':>5s} {'OO_Sh':>5s} {'t_HAC':>5s} {'p_HAC':>6s} {'SPAo':>5s} {'Q+':>3s}")
    fx_res = {}
    for nm, cc, bs, kw in fx_tests:
        df = run_sweep_variant(cc, fx_syms, bs, **kw)
        s = summarize(nm, df, all_days)
        fx_res[nm] = s
        if s["n"] >= 15:
            print(f"  {nm:24s} | {s['n']:4d} {s['wr_pct']:5.1f} {s['pf']:4.2f} {s['st_pf']:4.2f} {s['tot_r']:+6.1f} | {s['is_r']:+6.1f}({s['is_pf']:4.2f}) {s['oos_r']:+6.1f}({s['oos_pf']:4.2f}) | {s['sh']:+5.2f} {s['oo_sh']:+5.2f} {s['t_hac']:+5.2f} {s['p_hac']:6.4f} {s['spa_oos']:5.3f} {s['q_pos']}/{s['q_tot']}", flush=True)
        else:
            print(f"  {nm:24s} | N={s['n']} (<15 trades)", flush=True)

    print(f"\n=== COMMODITIES SWEEP TEST ({len(comm_syms)}: {comm_syms}) ===", flush=True)
    comm_res = {}
    for nm, cc, bs, kw in comm_tests:
        df = run_sweep_variant(cc, comm_syms, bs, **kw)
        s = summarize(nm, df, all_days)
        comm_res[nm] = s
        if s["n"] >= 15:
            print(f"  {nm:24s} | {s['n']:4d} {s['wr_pct']:5.1f} {s['pf']:4.2f} {s['st_pf']:4.2f} {s['tot_r']:+6.1f} | {s['is_r']:+6.1f}({s['is_pf']:4.2f}) {s['oos_r']:+6.1f}({s['oos_pf']:4.2f}) | {s['sh']:+5.2f} {s['oo_sh']:+5.2f} {s['t_hac']:+5.2f} {s['p_hac']:6.4f} {s['spa_oos']:5.3f} {s['q_pos']}/{s['q_tot']}", flush=True)
        else:
            print(f"  {nm:24s} | N={s['n']} (<15 trades)", flush=True)

    OUT_JSON.write_text(json.dumps({"elapsed_sec": round(time.time() - t0, 1), "fx": fx_res, "comm": comm_res}, indent=2), encoding="utf-8")
    print(f"\nDONE in {time.time()-t0:.1f}s -> {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()
