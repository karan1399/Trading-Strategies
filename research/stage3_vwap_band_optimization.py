"""Stage-3 Exhaustive 32-Asset VWAP +-SD Band Optimization (Apples-to-Apples vs Champion B).

Reuses exact `precompute_all` and `sim_exit_ext` from Stage 1/2 so baseline matches
Champion B TIER (1x NY / 0.5x Off) identically on all 32 real CoinGlass assets (138,208 bars)
and Alpha-16. Evaluates Maker 4bp & Taker 10bp RT, IS/OOS (2026-11-07), Newey-West tHAC,
stationary block bootstrap P(DD>=20R), weekly consistency, asset breadth, and DSR.
"""
from __future__ import annotations

import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.optimize_coinglass_liq_bos_exhaustive import OUT_DIR, precompute_all
from research.stage2_deep_quant_audit import sim_exit_ext

OUT_JSON = OUT_DIR / "stage3_vwap_band_optimization.json"
CUR16 = [
    "XLM", "AAVE", "HBAR", "ADA", "BTC", "AVAX", "XRP", "DOGE",
    "ETC", "XAG", "ETH", "XAU", "APT", "BNB", "FIL", "OP",
]
CUR16_SET = set(CUR16)


def attach_vwap_sd(pre: list[dict[str, Any]]) -> None:
    """Attach exact UTC 00:00-reset volume-weighted SD of typical price (matching Legend overlay)."""
    for d in pre:
        ts = d["ts"]
        h = d["h"]
        l = d["l"]
        c = d["c"]
        qv = d["qv"]
        n = d["n"]
        vw = np.zeros(n, dtype=np.float64)
        vsd = np.zeros(n, dtype=np.float64)
        cur_day = -1
        spv = sp2v = sv = 0.0
        for i in range(n):
            day = int(ts[i]) // 86400
            if day != cur_day:
                cur_day = day
                spv = sp2v = sv = 0.0
            tp3 = (float(h[i]) + float(l[i]) + float(c[i])) / 3.0
            v = float(qv[i]) if float(qv[i]) >= 0.0 else 0.0
            spv += tp3 * v
            sp2v += tp3 * tp3 * v
            sv += v
            m = spv / sv if sv > 0.0 else float(c[i])
            var = max(0.0, sp2v / sv - m * m) if sv > 0.0 else 0.0
            vw[i] = m
            vsd[i] = math.sqrt(var)
        d["vwap_utc"] = vw
        d["vwap_sd"] = vsd


def run_vwap_cfg(
    pre: list[dict[str, Any]],
    *,
    vwap_mode: str = "CLOSE_GE",  # CLOSE_GE | HIGH_GE_CW | NONE
    vwap_sd_min: float = 0.0,
    s_min_mz: float = 3.0,
    r0b_pct: float = 0.18,
    sl_mult: float = 2.0,
    sl_pad: float = 0.25,
    tp_r: float = 4.0,
    trail_mode: str = "STEP3",
    sp_vz: float = 1.0,
    cf_vz: float = -0.5,
    cost_rt_bps: float = 4.0,
    ny_mult: float = 1.0,
    off_mult: float = 0.5,
) -> list[dict[str, Any]]:
    trades: list[dict[str, Any]] = []
    for d in pre:
        n = d["n"]
        sym = d["sym"]
        ts = d["ts"]
        h = d["h"]
        l = d["l"]
        cl = d["c"]
        atr = d["atr"]
        vwap = d["vwap_utc"]
        vsd = d["vwap_sd"]
        vz = d["vz"]
        smz = d["smz"]
        sz = d["sz"]
        slq = d["slq"]
        cu = d["cusum"]
        e1_arr = d["ema1_233"]
        ema_arr = d["ema4_233"]
        hour = d["hour"]
        wS = None
        open_until = -1
        for i in range(288, n - 1):
            px = float(cl[i])
            hi = float(h[i])
            lo = float(l[i])
            ai = float(atr[i])
            vzi = float(vz[i])
            vwi = float(vwap[i])
            sdi = float(vsd[i])
            e4 = float(ema_arr[i])
            d_e4 = abs(px - e4) / e4 if (not math.isnan(e4) and e4 > 0.0) else math.nan
            e1 = float(e1_arr[i])
            cui = float(cu[i])
            hri = int(hour[i])
            is_ny = 14 <= hri < 21
            t_ok = (not math.isnan(e4)) and px < e4
            confirmed = False
            if wS is not None:
                ago = i - wS["idx"]
                if ago > 12 or not t_ok:
                    wS = None
                elif px < wS["low"] and ago >= 1:
                    c_r0b = True
                    if r0b_pct > 0 and (not math.isnan(d_e4)) and d_e4 > r0b_pct:
                        c_r0b = (not math.isnan(e1)) and px < e1 and wS["cusum"] >= 3.0
                    if (not math.isnan(vzi)) and vzi >= cf_vz and c_r0b and i > open_until:
                        ds = abs((wS["high"] + sl_pad * ai) - px)
                        dist = max(sl_mult * ai, min(4.5 * ai, ds))
                        sl_px = px + dist
                        rn, rsn, hold = sim_exit_ext(
                            d, i, "short", px, sl_px, tp_r=tp_r, trail_mode=trail_mode, cost_rt_bps=cost_rt_bps
                        )
                        mult = ny_mult if is_ny else off_mult
                        trades.append({
                            "sym": sym, "ts": int(ts[i]), "r_raw": rn, "r": rn * mult,
                            "mult": mult, "reason": rsn, "hold": hold, "is_ny": is_ny,
                            "vw_z": (px - vwi) / sdi if sdi > 1e-12 else 0.0,
                        })
                        open_until = i + min(hold, 48)
                        confirmed = True
                    wS = None
            if vwap_mode == "NONE":
                vw_ok = True
            elif vwap_mode == "HIGH_GE_CW":
                vw_ok = (px > vwi) and (hi >= vwi + vwap_sd_min * sdi) if vwap_sd_min > 0 else (px > vwi)
            else:
                vw_ok = (sdi > 0.0 and px >= vwi + vwap_sd_min * sdi) if vwap_sd_min > 0 else (px > vwi)
            if (not confirmed) and t_ok and float(slq[i]) > 0.0 and vw_ok:
                mz = float(smz[i])
                z = float(sz[i])
                if (not math.isnan(mz)) and mz > s_min_mz:
                    need_vz = 0.0 if wS is not None else sp_vz
                    if (not math.isnan(vzi)) and vzi >= need_vz:
                        r0b_ok = True
                        if r0b_pct > 0 and (not math.isnan(d_e4)) and d_e4 > r0b_pct:
                            r0b_ok = (not math.isnan(e1)) and px < e1 and cui >= 3.0
                        if r0b_ok:
                            wS = {"idx": i, "low": lo, "high": hi, "z": z, "mz": mz, "cusum": cui}
    return trades


def _newey_west_t(rs: np.ndarray) -> float:
    n = len(rs)
    if n < 6:
        return 0.0
    mu = float(np.mean(rs))
    x = rs - mu
    lag = max(1, int(n ** (1.0 / 3.0)))
    g0 = float(np.dot(x, x)) / n
    var = g0
    for l in range(1, lag + 1):
        gl = float(np.dot(x[l:], x[:-l])) / n
        var += 2.0 * (1.0 - l / (lag + 1.0)) * gl
    if var <= 1e-12:
        return 0.0
    return mu / math.sqrt(var / n)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _dsr(rs: np.ndarray, m_trials: int) -> float:
    n = len(rs)
    if n < 10:
        return 0.0
    sd = float(np.std(rs, ddof=1))
    if sd <= 1e-12:
        return 0.0
    sr = float(np.mean(rs)) / sd
    xc = (rs - float(np.mean(rs))) / sd
    skew = float(np.mean(xc ** 3))
    kurt = float(np.mean(xc ** 4))
    # Standard approximation E[max SR] under iid null across M trials
    sr0 = math.sqrt(2.0 * math.log(max(2, m_trials))) / math.sqrt(n)
    denom = math.sqrt(max(1e-6, 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * sr * sr))
    return _norm_cdf(((sr - sr0) * math.sqrt(n - 1.0)) / denom)


def metrics(trades: list[dict[str, Any]], mid_ts: int, m_trials: int = 40, do_mc: bool = False) -> dict[str, Any]:
    if not trades:
        return {"n": 0, "wr": 0.0, "tot_r": 0.0, "pf": 0.0, "mdd": 0.0, "rdd": 0.0, "t_hac": 0.0, "is_r": 0.0, "oos_r": 0.0, "oos_n": 0, "sym_pos": 0, "sym_tot": 0, "wk_pos": 0, "wk_tot": 0, "dsr": 0.0}
    tr = sorted(trades, key=lambda x: x["ts"])
    rs = np.array([x["r"] for x in tr], dtype=np.float64)
    n = len(rs)
    tot = float(np.sum(rs))
    wr = float(np.mean(rs > 0.0) * 100.0)
    gp = float(np.sum(rs[rs > 0.0]))
    gl = float(-np.sum(rs[rs < 0.0]))
    pf = gp / gl if gl > 1e-12 else 99.0
    eq = np.cumsum(rs)
    pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    dd = float(np.max(pk - eq))
    rdd = tot / dd if dd > 1e-9 else 0.0
    is_rs = [x["r"] for x in tr if x["ts"] < mid_ts]
    oos_rs = [x["r"] for x in tr if x["ts"] >= mid_ts]
    by_sym: dict[str, float] = {}
    wks: dict[tuple[int, int], float] = {}
    for x in tr:
        by_sym[x["sym"]] = by_sym.get(x["sym"], 0.0) + x["r"]
        iso = datetime.fromtimestamp(x["ts"], tz=timezone.utc).isocalendar()
        wks[(iso[0], iso[1])] = wks.get((iso[0], iso[1]), 0.0) + x["r"]
    out: dict[str, Any] = {
        "n": n, "wr": round(wr, 1), "tot_r": round(tot, 2), "avg_r": round(tot / n, 3),
        "pf": round(pf, 2), "mdd": round(dd, 2), "rdd": round(rdd, 2),
        "t_hac": round(_newey_west_t(rs), 2),
        "is_n": len(is_rs), "is_r": round(sum(is_rs), 2),
        "oos_n": len(oos_rs), "oos_r": round(sum(oos_rs), 2),
        "oos_rdd": round(sum(oos_rs) / max(0.01, float(np.max(np.maximum.accumulate(np.concatenate([[0.0], np.cumsum(oos_rs)]))[1:] - np.cumsum(oos_rs)))) if oos_rs else 0.0, 2),
        "sym_pos": sum(1 for v in by_sym.values() if v > 0), "sym_tot": len(by_sym),
        "wk_pos": sum(1 for v in wks.values() if v > 0), "wk_tot": len(wks),
        "dsr": round(_dsr(rs, m_trials), 3),
    }
    if do_mc and n >= 12:
        rng = np.random.default_rng(42)
        blk = 6
        nb = math.ceil(n / blk)
        starts = rng.integers(0, n, size=(4000, nb))
        bidx = ((starts[:, :, None] + np.arange(blk)[None, None, :]) % n).reshape(4000, -1)[:, :n]
        paths = rs[bidx]
        eqp = np.cumsum(paths, axis=1)
        pkp = np.maximum.accumulate(np.maximum(0.0, eqp), axis=1)
        dds = (pkp - eqp).max(axis=1)
        out["p_dd20r"] = round(float((dds >= 20.0).mean()), 3)
        out["mc_p95_dd"] = round(float(np.percentile(dds, 95)), 1)
        out["ci95_lo"] = round(float(np.percentile(paths.sum(axis=1), 2.5)), 1)
    return out


def main() -> None:
    t0 = time.time()
    pre, start_ts, mid_ts, end_ts = precompute_all()
    attach_vwap_sd(pre)
    print(f"Loaded {len(pre)} real CoinGlass 90d assets (split={datetime.fromtimestamp(mid_ts, timezone.utc).strftime('%Y-%m-%d')})")

    sweep_1d = []
    print("\n=== 1D SWEEP: UTC 00:00 VWAP +-SD (CHAMPION B: ModZ>3.0, R0b>18%, StructSL>=2.0A, TP4 STEP3, TIER 1x/.5x) ===")
    print(f"{'MODE':10s} {'SD':>4s} | {'A32 N':>5s} {'WR%':>5s} {'NetR':>7s} {'PF':>4s} {'DD':>5s} {'R/DD':>5s} {'tHAC':>5s} {'OOS_R':>7s} {'S+':>5s} | {'A16 N':>5s} {'WR%':>5s} {'NetR':>7s} {'PF':>4s} {'DD':>5s} {'R/DD':>5s} {'tHAC':>5s} {'IS_R':>6s} {'OOS_R':>7s} {'TK_R':>7s}")
    cfgs_1d = [("NONE", 0.0)] + [("CLOSE_GE", k) for k in [0.0, 0.25, 0.5, 0.75, 0.85, 1.0, 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.75, 2.0, 2.2]] + [("HIGH_GE_CW", k) for k in [1.0, 1.1, 1.25, 1.5, 1.75, 2.0]]
    for mode, k in cfgs_1d:
        tr32 = run_vwap_cfg(pre, vwap_mode=mode, vwap_sd_min=k, cost_rt_bps=4.0)
        tr32_tk = run_vwap_cfg(pre, vwap_mode=mode, vwap_sd_min=k, cost_rt_bps=10.0)
        tr16 = [x for x in tr32 if x["sym"] in CUR16_SET]
        tr16_tk = [x for x in tr32_tk if x["sym"] in CUR16_SET]
        m32 = metrics(tr32, mid_ts, m_trials=len(cfgs_1d))
        m16 = metrics(tr16, mid_ts, m_trials=len(cfgs_1d))
        m16tk = metrics(tr16_tk, mid_ts, m_trials=len(cfgs_1d))
        print(f"{mode:10s} {k:4.2f} | {m32['n']:5d} {m32['wr']:5.1f} {m32['tot_r']:+7.2f} {m32['pf']:4.2f} {m32['mdd']:5.2f} {m32['rdd']:5.2f} {m32['t_hac']:5.2f} {m32['oos_r']:+7.2f} {m32['sym_pos']:2d}/{m32['sym_tot']:2d} | {m16['n']:5d} {m16['wr']:5.1f} {m16['tot_r']:+7.2f} {m16['pf']:4.2f} {m16['mdd']:5.2f} {m16['rdd']:5.2f} {m16['t_hac']:5.2f} {m16['is_r']:+6.1f} {m16['oos_r']:+7.2f} {m16tk['tot_r']:+7.2f}")
        sweep_1d.append({"mode": mode, "sd": k, "a32": m32, "a16": m16, "a16_taker": m16tk["tot_r"]})

    # 2D Interaction check: VWAP SD x ModZ x R0b x Session Tier (compact, principled!)
    print("\n=== 2D ROBUSTNESS MATRIX (ALPHA-16 & ALL-32, MAKER 4bp RT) ===")
    grid_2d = []
    for mode, sd in [("CLOSE_GE", 0.0), ("CLOSE_GE", 1.1), ("CLOSE_GE", 1.25), ("CLOSE_GE", 1.4), ("CLOSE_GE", 1.5), ("CLOSE_GE", 1.6), ("HIGH_GE_CW", 1.5), ("HIGH_GE_CW", 1.75)]:
        for mz in [2.5, 3.0, 3.5]:
            for tp_r in [4.0, 5.0]:
                tr32 = run_vwap_cfg(pre, vwap_mode=mode, vwap_sd_min=sd, s_min_mz=mz, tp_r=tp_r, cost_rt_bps=4.0)
                tr16 = [x for x in tr32 if x["sym"] in CUR16_SET]
                m32 = metrics(tr32, mid_ts, m_trials=48)
                m16 = metrics(tr16, mid_ts, m_trials=48)
                grid_2d.append({"mode": mode, "sd": sd, "mz": mz, "tp_r": tp_r, "a32": m32, "a16": m16})
    grid_2d_sorted = sorted(grid_2d, key=lambda x: (x["a32"]["oos_rdd"] * 0.5 + x["a32"]["rdd"] * 0.5), reverse=True)
    for row in grid_2d_sorted[:14]:
        m32 = row["a32"]; m16 = row["a16"]
        print(f"{row['mode']:10s} sd={row['sd']:4.2f} mz={row['mz']:3.1f} tp={row['tp_r']:3.1f} | A32: N={m32['n']:4d} R={m32['tot_r']:+6.1f} PF={m32['pf']:4.2f} DD={m32['mdd']:5.1f} R/DD={m32['rdd']:5.2f} OOS_R={m32['oos_r']:+6.1f} t={m32['t_hac']:4.2f} DSR={m32['dsr']:.2f} | A16: N={m16['n']:3d} R={m16['tot_r']:+6.1f} PF={m16['pf']:4.2f} DD={m16['mdd']:5.1f} R/DD={m16['rdd']:5.2f}")

    # Test Tier weights on top candidates (0.0 vs 1.1 vs 1.4 vs 1.5 vs 1.6 vs HIGH_GE_CW 1.5)
    print("\n=== SESSION TIER & MONTE CARLO AUDIT ON TOP CANDIDATES (ALPHA-16 + ALL-32) ===")
    cands = [
        ("BASE_0.0_TIER_1/.5", "CLOSE_GE", 0.0, 3.0, 4.0, 1.0, 0.5),
        ("VW1.1_TIER_1/.5",    "CLOSE_GE", 1.1, 3.0, 4.0, 1.0, 0.5),
        ("VW1.25_TIER_1/.5",   "CLOSE_GE", 1.25, 3.0, 4.0, 1.0, 0.5),
        ("VW1.4_TIER_1/.5",    "CLOSE_GE", 1.4, 3.0, 4.0, 1.0, 0.5),
        ("VW1.5_TIER_1/.5",    "CLOSE_GE", 1.5, 3.0, 4.0, 1.0, 0.5),
        ("VW1.5_FLAT_1/1",     "CLOSE_GE", 1.5, 3.0, 4.0, 1.0, 1.0),
        ("VW1.5_TIER_1/.75",   "CLOSE_GE", 1.5, 3.0, 4.0, 1.0, 0.75),
        ("VW1.5_MZ3.0_TP5",    "CLOSE_GE", 1.5, 3.0, 5.0, 1.0, 0.5),
        ("VW1.5_MZ2.5_TP4",    "CLOSE_GE", 1.5, 2.5, 4.0, 1.0, 0.5),
        ("VW1.5_MZ3.5_TP4",    "CLOSE_GE", 1.5, 3.5, 4.0, 1.0, 0.5),
        ("HI_VW1.5_TIER_1/.5", "HIGH_GE_CW", 1.5, 3.0, 4.0, 1.0, 0.5),
        ("HI_VW1.75_TIER_1/.5","HIGH_GE_CW", 1.75, 3.0, 4.0, 1.0, 0.5),
    ]
    cand_out = []
    for label, mode, sd, mz, tp_r, nym, offm in cands:
        tr32 = run_vwap_cfg(pre, vwap_mode=mode, vwap_sd_min=sd, s_min_mz=mz, tp_r=tp_r, ny_mult=nym, off_mult=offm, cost_rt_bps=4.0)
        tr32_tk = run_vwap_cfg(pre, vwap_mode=mode, vwap_sd_min=sd, s_min_mz=mz, tp_r=tp_r, ny_mult=nym, off_mult=offm, cost_rt_bps=10.0)
        tr16 = [x for x in tr32 if x["sym"] in CUR16_SET]
        tr16_tk = [x for x in tr32_tk if x["sym"] in CUR16_SET]
        m32 = metrics(tr32, mid_ts, m_trials=48, do_mc=True)
        m16 = metrics(tr16, mid_ts, m_trials=48, do_mc=True)
        m16tk = metrics(tr16_tk, mid_ts, m_trials=48)
        m32tk = metrics(tr32_tk, mid_ts, m_trials=48)
        print(f"{label:22s} | A32: N={m32['n']:4d} WR={m32['wr']:4.1f}% R={m32['tot_r']:+6.1f} PF={m32['pf']:4.2f} DD={m32['mdd']:5.1f} R/DD={m32['rdd']:5.2f} t={m32['t_hac']:4.2f} P(DD>=20)={m32.get('p_dd20r',0):.3f} | A16: N={m16['n']:3d} WR={m16['wr']:4.1f}% R={m16['tot_r']:+6.1f} TK={m16tk['tot_r']:+6.1f} PF={m16['pf']:4.2f} DD={m16['mdd']:5.1f} R/DD={m16['rdd']:5.2f} t={m16['t_hac']:4.2f} P(DD>=20)={m16.get('p_dd20r',0):.3f} Wk={m16['wk_pos']}/{m16['wk_tot']} S={m16['sym_pos']}/{m16['sym_tot']}")
        cand_out.append({"label": label, "mode": mode, "sd": sd, "mz": mz, "tp_r": tp_r, "ny_mult": nym, "off_mult": offm, "a32": m32, "a32_taker": m32tk["tot_r"], "a16": m16, "a16_taker": m16tk["tot_r"]})

    # Per-asset VWAP-SD overfit test (choose best sd in IS per asset, evaluate blind in OOS vs global!)
    sds = [0.0, 0.5, 1.0, 1.1, 1.5, 2.0]
    tr_by_sd = {sd: run_vwap_cfg(pre, vwap_mode="CLOSE_GE", vwap_sd_min=sd, cost_rt_bps=4.0) for sd in sds}
    oos_per_asset_fit = 0.0
    for d in pre:
        sym = d["sym"]
        best_sd = 0.0
        best_is = -1e9
        for sd in sds:
            is_r = sum(x["r"] for x in tr_by_sd[sd] if x["sym"] == sym and x["ts"] < mid_ts)
            if is_r > best_is:
                best_is = is_r
                best_sd = sd
        oos_per_asset_fit += sum(x["r"] for x in tr_by_sd[best_sd] if x["sym"] == sym and x["ts"] >= mid_ts)
    print("\n=== OVERFIT CHECK (ALL 32 ASSETS BLIND OOS) ===")
    for sd in [0.0, 1.0, 1.1, 1.5]:
        print(f"  Global fixed sd={sd:3.1f}: OOS={sum(x['r'] for x in tr_by_sd[sd] if x['ts'] >= mid_ts):+.2f}R")
    print(f"  Per-asset IS-fit sd : OOS={oos_per_asset_fit:+.2f}R")

    # Per-asset breakdown at sd=1.1 and sd=1.5 vs sd=0.0 across ALL 32 assets
    print("\n=== ALL 32 ASSETS BREAKDOWN (0.0 vs 1.1 vs 1.5 SD, TIER 1x/.5x, MAKER 4bp) ===")
    tr0 = tr_by_sd[0.0]
    tr11 = tr_by_sd[1.1]
    tr15 = tr_by_sd[1.5]
    per32 = []
    for d in pre:
        sym = d["sym"]
        def _sm(tl):
            rs = [x["r"] for x in tl if x["sym"] == sym]
            return len(rs), round(sum(rs), 2), round(sum(x["r"] for x in tl if x["sym"] == sym and x["ts"] >= mid_ts), 2)
        n0, r0, o0 = _sm(tr0)
        n11, r11, o11 = _sm(tr11)
        n15, r15, o15 = _sm(tr15)
        tag = "*A16" if sym in CUR16_SET else "    "
        print(f"  {sym:5s} {tag} | 0.0: {n0:2d}T {r0:+6.2f}R (OOS {o0:+6.2f}) | 1.1: {n11:2d}T {r11:+6.2f}R (OOS {o11:+6.2f}) | 1.5: {n15:2d}T {r15:+6.2f}R (OOS {o15:+6.2f})")
        per32.append({"sym": sym, "in_a16": sym in CUR16_SET, "sd0": [n0, r0, o0], "sd11": [n11, r11, o11], "sd15": [n15, r15, o15]})

    res = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "split_utc": datetime.fromtimestamp(mid_ts, timezone.utc).strftime("%Y-%m-%d"),
        "sweep_1d": sweep_1d,
        "grid_2d_top14": grid_2d_sorted[:14],
        "candidates": cand_out,
        "oos_per_asset_fit_32": round(oos_per_asset_fit, 2),
        "per_asset_32": per32,
        "elapsed_sec": round(time.time() - t0, 1),
    }
    OUT_JSON.write_text(json.dumps(res, indent=2), encoding="utf-8")
    print(f"\nSaved {OUT_JSON} in {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
