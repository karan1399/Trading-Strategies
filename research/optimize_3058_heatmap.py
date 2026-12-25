"""Multi-Dimensional Parameter Heatmap, Plateau Stability & Concept-Space Audit for Live :3058.

Exact Live Baseline (Champion C on 48 real CoinGlass assets):
  ModZ > 3.0 · Wick >= DayVWAP + 1.1σ · Close > DayVWAP · Spike VolZ >= 1.0 (0.0 if re-arm)
  · Confirm Close < Watch Low (1..12 bars) & VolZ >= -0.5
  · R0b: <= 18% from 4H E233, else (< 1H E233 & CUSUM >= 3.0)
  · SL = clamp(watch_hi + 0.25*ATR - entry, [2.0, 4.5]*ATR) · TP = 6.0R
  · Trail = CHAND(mult=3.25, start_r=2.0, floor_r=0.35, min_step_r=0.15)
  · Fee = 4bp round-trip (stress-tested at 8bp & 12bp)

Outputs:
  - historical_data/coinglass_fib360/opt3058_heatmap.json
  - <artifact_dir>/cg3058_multidim_heatmap.png (6-panel dark visual)
"""
from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy import stats

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.fib360_edge_study import load_all, OIFR_DIR  # noqa: E402

OUT_JSON = OIFR_DIR / "opt3058_heatmap.json"
OUT_PNG = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d\cg3058_multidim_heatmap.png")


def prep_fast(assets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert numpy arrays to plain Python lists for ~5x faster tight-loop sweeps."""
    fast = []
    for a in assets:
        ts = a["ts"]
        dts = pd.to_datetime(ts, unit="s", utc=True)
        # NY cash session: 13:30..20:30 UTC (matching engine tag)
        hm = (dts.hour * 60 + dts.minute).to_numpy(int)
        ny = ((hm >= 810) & (hm < 1230)).tolist()
        hr = dts.hour.to_numpy(int).tolist()
        fast.append(dict(
            s=a["s"], n=int(a["n"]),
            ts=ts.tolist(), o=a["o"].tolist(), hi=a["hi"].tolist(), lo=a["lo"].tolist(), cl=a["cl"].tolist(),
            atr=a["atr"].tolist(), cu=a["cu"].tolist(), h1e=a["h1e"].tolist(), e4=a["e4"].tolist(),
            vw=a["vw"].tolist(), vsd=a["vsd"].tolist(), vz=a["vz"].tolist(), smz=a["smz"].tolist(),
            fr_z=a["fr_z"].tolist(), oi_z4=a["oi_z4"].tolist(), ny=ny, hr=hr,
            d_ok=[bool(np.isfinite(a["e4"][i]) and a["e4"][i] > 0) for i in range(a["n"])],
            h1_ok=[bool(np.isfinite(a["h1e"][i])) for i in range(a["n"])],
            vz_ok=[bool(np.isfinite(a["vz"][i])) for i in range(a["n"])],
            smz_ok=[bool(np.isfinite(a["smz"][i])) for i in range(a["n"])],
        ))
    return fast


def sim_3058(
    fast: list[dict[str, Any]],
    *,
    modz_thr: float = 3.0,
    vwap_sd: float = 1.1,
    sl_min: float = 2.0,
    sl_max: float = 4.5,
    tp_r: float = 6.0,
    ch_mult: float = 3.25,
    ch_start: float = 2.0,
    ch_floor: float = 0.35,
    ch_step: float = 0.15,
    watch_ttl: int = 12,
    spk_vz: float = 1.0,
    cfm_vz: float = -0.5,
    r0b_max: float = 0.18,
    cusum_min: float = 3.0,
    ny_mult: float = 1.0,
    max_hold: int = 0,
    close_above_vw: bool = True,
    fee_bps: float = 4.0,
    entry_mode: str = "close",   # "close" | "vwap_retest"
    cfm_mode: str = "low",       # "low" | "close" | "mid"
    skip_hrs: tuple[int, ...] = (),
    return_trades: bool = False,
) -> dict[str, Any]:
    """Exact Champion C simulator with inline Chandelier trail (zero call overhead)."""
    fee_f = fee_bps / 10000.0
    trades = []
    for a in fast:
        n = a["n"]; ts = a["ts"]; hi = a["hi"]; lo = a["lo"]; cl = a["cl"]
        atr = a["atr"]; cu = a["cu"]; h1e = a["h1e"]; e4 = a["e4"]
        vw = a["vw"]; vsd = a["vsd"]; vz = a["vz"]; smz = a["smz"]
        d_ok = a["d_ok"]; h1_ok = a["h1_ok"]; vz_ok = a["vz_ok"]; smz_ok = a["smz_ok"]
        ny = a["ny"]; hr = a["hr"]
        w = None; pos = None
        for i in range(288, n):
            px = cl[i]; h = hi[i]; l = lo[i]
            at = atr[i] if atr[i] > 0.0 else (h - l if (h - l) > px * 0.002 else px * 0.002)
            if pos is not None:
                ent, slo, slc, tp, mxr, ei, wt, risk = pos
                if h >= slc:
                    r_val = ((ent - slc) / risk - fee_f * ent / risk) * wt
                    trades.append((ts[ei], ts[i], a["s"], r_val, wt)); pos = None
                elif l <= tp:
                    r_val = ((ent - tp) / risk - fee_f * ent / risk) * wt
                    trades.append((ts[ei], ts[i], a["s"], r_val, wt)); pos = None
                elif max_hold > 0 and (i - ei) >= max_hold:
                    r_val = ((ent - px) / risk - fee_f * ent / risk) * wt
                    trades.append((ts[ei], ts[i], a["s"], r_val, wt)); pos = None
                else:
                    fav_r = (ent - l) / risk
                    if fav_r > mxr:
                        mxr = fav_r
                    if mxr >= ch_start:
                        cur_lk = (ent - slc) / risk
                        best_fav = ent - mxr * risk
                        fl_sl = ent - ch_floor * risk
                        ch_sl = best_fav + ch_mult * at
                        cand = ch_sl if ch_sl < fl_sl else fl_sl
                        if cand < slc - 1e-12 and cand > px:
                            if (cur_lk < ch_floor - 1e-6) or (((slc - cand) / risk) >= ch_step - 1e-9):
                                slc = cand
                    pos = (ent, slo, slc, tp, mxr, ei, wt, risk)
                continue

            if not (d_ok[i] and px < e4[i]):
                w = None; continue
            d_e4 = (e4[i] - px) / e4[i]
            cfm = False
            if w is not None:
                wi, whi, wlvl, wcu = w
                if (i - wi) > watch_ttl:
                    w = None
                elif px < wlvl and (i - wi) >= 1:
                    r0b = True if d_e4 <= r0b_max else (h1_ok[i] and px < h1e[i] and wcu >= cusum_min)
                    if vz_ok[i] and vz[i] >= cfm_vz and r0b and (hr[i] not in skip_hrs):
                        sd = abs((whi + 0.25 * at) - px)
                        mn_s = sl_min * at; mx_s = sl_max * at
                        if sd < mn_s: sd = mn_s
                        elif sd > mx_s: sd = mx_s
                        wt = ny_mult if ny[i] else 1.0
                        pos = (px, px + sd, px + sd, px - tp_r * sd, 0.0, i, wt, sd)
                        cfm = True
                    w = None
            if (not cfm) and pos is None:
                r0b = True if d_e4 <= r0b_max else ((not (h1_ok[i] and px >= h1e[i])) and cu[i] >= cusum_min)
                vz_req = 0.0 if w is not None else spk_vz
                if smz_ok[i] and smz[i] > modz_thr and ((not close_above_vw) or px > vw[i]) and h >= vw[i] + vwap_sd * vsd[i] and vz_ok[i] and vz[i] >= vz_req and r0b:
                    wlvl = l if cfm_mode == "low" else (px if cfm_mode == "close" else 0.5 * (l + px))
                    w = (i, h, wlvl, cu[i])

    return {"trades": trades} if return_trades else _score(trades)


_DAYS: list[int] = []
_DIMAP: dict[int, int] = {}
_TQ1: int = 0
_TQ2: int = 0
_M_TOT: int = 1


def _score(trades: list[tuple]) -> dict[str, Any]:
    if len(trades) < 30:
        return dict(N=len(trades), WR=0.0, TotR=-999.0, PF=0.0, MDD=999.0, RoDD=-9.9, Sh=-9.9, IS=0.0, OOS=0.0, oSh=-9.9, DSR=0.0, meanR=0.0, wPos="0/0", sPos="0/0")
    nd = len(_DAYS)
    dr = np.zeros(nd, float)
    w_sum = 0.0
    rs = np.empty(len(trades), float)
    is_r = oos_r = 0.0
    dr_o = []
    by_s: dict[str, float] = {}
    by_w: dict[int, float] = {}
    for j, (et, _, s, r, wt) in enumerate(trades):
        rs[j] = r
        w_sum += wt
        dr[_DIMAP[et // 86400]] += r
        if et <= _TQ2: is_r += r
        else: oos_r += r
        by_s[s] = by_s.get(s, 0.0) + r
        wk = (et + 3 * 86400) // (7 * 86400)
        by_w[wk] = by_w.get(wk, 0.0) + r
    # Normalize daily risk to mean trade weight = 1.0 so ny_mult=0.5 comparisons are apples-to-apples!
    avg_wt = w_sum / len(trades)
    if abs(avg_wt - 1.0) > 1e-6:
        dr = dr / avg_wt
        rs = rs / avg_wt
        is_r /= avg_wt
        oos_r /= avg_wt
    eq = np.cumsum(dr)
    pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    mdd = float(np.max(pk - eq))
    tot = float(dr.sum())
    gw = float(rs[rs > 0].sum()); gl = float(-rs[rs <= 0].sum())
    sd = float(dr.std(ddof=1))
    sr = float(dr.mean() / sd) if sd > 0 else 0.0
    sh = sr * math.sqrt(365)
    # OOS daily Sharpe
    o_days = [j for j, d in enumerate(_DAYS) if d * 86400 > _TQ2]
    od = dr[o_days]
    osh = float(od.mean() / od.std(ddof=1) * math.sqrt(365)) if len(od) > 5 and od.std(ddof=1) > 0 else 0.0
    sk = float(stats.skew(dr)); ku = float(stats.kurtosis(dr, fisher=False)); emc = 0.5772156649
    M = max(2, _M_TOT)
    sr0 = ((1 - emc) * stats.norm.ppf(1 - 1.0 / M) + emc * stats.norm.ppf(1 - 1.0 / (M * math.e))) / math.sqrt(nd)
    denom = math.sqrt(max(1e-9, 1 - sk * sr + ((ku - 1) / 4.0) * sr * sr))
    dsr = float(stats.norm.cdf((sr - sr0) * math.sqrt(nd - 1) / denom))
    sp = sum(1 for v in by_s.values() if v > 0)
    wp = sum(1 for v in by_w.values() if v > 0)
    return dict(
        N=len(trades), WR=round(float((rs > 0).mean() * 100), 1),
        TotR=round(tot, 1), meanR=round(float(rs.mean()), 3),
        PF=round(gw / gl if gl > 0 else 99.0, 2), MDD=round(mdd, 1),
        RoDD=round(tot / mdd if mdd > 0 else 99.0, 2),
        Sh=round(sh, 2), IS=round(is_r, 1), OOS=round(oos_r, 1), oSh=round(osh, 2),
        DSR=round(dsr, 3), sPos=f"{sp}/{len(by_s)}", wPos=f"{wp}/{len(by_w)}",
    )


def plateau_score(mat: np.ndarray) -> np.ndarray:
    """Average of valid 3x3 neighborhood (penalizes brittle isolated spikes)."""
    rows, cols = mat.shape
    out = np.zeros_like(mat)
    for r in range(rows):
        for c in range(cols):
            vals = []
            for dr in (-1, 0, 1):
                for dc in (-1, 0, 1):
                    rr, cc = r + dr, c + dc
                    if 0 <= rr < rows and 0 <= cc < cols and np.isfinite(mat[rr, cc]):
                        vals.append(mat[rr, cc])
            out[r, c] = float(np.mean(vals)) if vals else -9.9
    return out


def main() -> None:
    global _DAYS, _DIMAP, _TQ1, _TQ2, _M_TOT
    t0 = time.time()
    assets = load_all()
    fast = prep_fast(assets)
    all_ts = np.concatenate([a["ts"][288:] for a in assets])
    _DAYS = sorted({int(t // 86400) for t in all_ts})
    _DIMAP = {d: j for j, d in enumerate(_DAYS)}
    _TQ1 = int(np.percentile(all_ts, 33.3))
    _TQ2 = int(np.percentile(all_ts, 66.7))

    # Define 5 2D grids + 1D structural/concept sweeps
    g1_mz = [2.25, 2.50, 2.75, 3.00, 3.25, 3.50, 4.00]
    g1_vw = [0.50, 0.80, 1.10, 1.40, 1.70, 2.00]

    g2_sl = [1.25, 1.50, 1.75, 2.00, 2.50, 3.00]
    g2_tp = [3.0, 4.0, 5.0, 6.0, 8.0, 10.0]

    g3_cm = [2.00, 2.50, 3.00, 3.25, 3.75, 4.50]
    g3_cs = [1.0, 1.5, 2.0, 2.5, 3.0]

    g4_tl = [4, 8, 12, 18, 24]
    g4_vz = [0.0, 0.5, 1.0, 1.5, 2.0]

    g5_rb = [0.12, 0.15, 0.18, 0.22, 0.28, 9.9]
    g5_fl = [0.00, 0.20, 0.35, 0.50, 0.75]

    extras = [
        ("LIVE_BASE_4bp",        dict()),
        ("LIVE_BASE_8bp",        dict(fee_bps=8.0)),
        ("LIVE_BASE_12bp",       dict(fee_bps=12.0)),
        ("NY_0.5x_norm",         dict(ny_mult=0.5)),
        ("NY_0.75x_norm",        dict(ny_mult=0.75)),
        ("NY_0.0x_SKIP_NY",      dict(skip_hrs=(14, 15, 16, 17, 18, 19))),
        ("SKIP_ASIA_00_06",      dict(skip_hrs=(0, 1, 2, 3, 4, 5))),
        ("SL_MAX_3.5",           dict(sl_max=3.5)),
        ("SL_MAX_6.0",           dict(sl_max=6.0)),
        ("CFM_MODE_CLOSE",       dict(cfm_mode="close")),
        ("CFM_MODE_MID",         dict(cfm_mode="mid")),
        ("CFM_VZ_0.0",           dict(cfm_vz=0.0)),
        ("CFM_VZ_M1.0",          dict(cfm_vz=-1.0)),
        ("NO_CLOSE_GT_VWAP",     dict(close_above_vw=False)),
        ("MAX_HOLD_48 (24h)",    dict(max_hold=48)),
        ("MAX_HOLD_96 (48h)",    dict(max_hold=96)),
        ("MAX_HOLD_192 (96h)",   dict(max_hold=192)),
        ("CUSUM_MIN_2.0",        dict(cusum_min=2.0)),
        ("CUSUM_MIN_4.0",        dict(cusum_min=4.0)),
        ("STEP_0.30R",           dict(ch_step=0.30)),
        ("STEP_0.05R",           dict(ch_step=0.05)),
    ]

    _M_TOT = len(g1_mz)*len(g1_vw) + len(g2_sl)*len(g2_tp) + len(g3_cm)*len(g3_cs) + len(g4_tl)*len(g4_vz) + len(g5_rb)*len(g5_fl) + len(extras)
    print(f"Running M={_M_TOT} causal configs across {len(fast)} assets ({len(_DAYS)} days, IS<={pd.to_datetime(_TQ2,unit='s',utc=True).strftime('%Y-%m-%d')}<OOS)...")

    all_pts = []
    def run_grid(name, xvals, yvals, mk_kw):
        m_rdd = np.zeros((len(yvals), len(xvals)))
        m_osh = np.zeros((len(yvals), len(xvals)))
        m_tot = np.zeros((len(yvals), len(xvals)))
        m_sh  = np.zeros((len(yvals), len(xvals)))
        rows = []
        for yi, yv in enumerate(yvals):
            for xi, xv in enumerate(xvals):
                kw = mk_kw(xv, yv)
                sc = sim_3058(fast, **kw)
                m_rdd[yi, xi] = sc["RoDD"]
                m_osh[yi, xi] = sc["oSh"]
                m_tot[yi, xi] = sc["TotR"]
                m_sh[yi, xi]  = sc["Sh"]
                rec = dict(grid=name, x=xv, y=yv, kw=kw, **sc)
                rows.append(rec); all_pts.append(rec)
        ps = plateau_score(m_rdd)
        best_i = np.unravel_index(np.argmax(m_rdd), m_rdd.shape)
        plat_i = np.unravel_index(np.argmax(ps), ps.shape)
        print(f"[{name}] Peak R/DD={m_rdd[best_i]:.2f} @ ({xvals[best_i[1]]},{yvals[best_i[0]]}) | Plateau R/DD={ps[plat_i]:.2f} @ ({xvals[plat_i[1]]},{yvals[plat_i[0]]})")
        return dict(name=name, xvals=xvals, yvals=yvals, rdd=m_rdd, osh=m_osh, tot=m_tot, sh=m_sh, plat=ps,
                    peak=(xvals[best_i[1]], yvals[best_i[0]], float(m_rdd[best_i])),
                    plateau=(xvals[plat_i[1]], yvals[plat_i[0]], float(ps[plat_i])))

    g1 = run_grid("ModZ x VWAP_SD",      g1_vw, g1_mz, lambda vw, mz: dict(modz_thr=mz, vwap_sd=vw))
    g2 = run_grid("TP_R x SL_min_ATR",   g2_tp, g2_sl, lambda tp, sl: dict(tp_r=tp, sl_min=sl))
    g3 = run_grid("CH_start x CH_mult",  g3_cs, g3_cm, lambda cs, cm: dict(ch_start=cs, ch_mult=cm))
    g4 = run_grid("SpkVolZ x WatchTTL",  g4_vz, g4_tl, lambda vz, tl: dict(spk_vz=vz, watch_ttl=tl))
    g5 = run_grid("FloorR x R0b_Max",    g5_fl, g5_rb, lambda fl, rb: dict(ch_floor=fl, r0b_max=rb))

    extra_out = []
    print("\n=== 1D STRUCTURAL & CONCEPT-SPACE SWEEPS (M=" + str(_M_TOT) + ") ===")
    print(f"{'NAME':22s} | {'N':4s} {'WR%':4s} {'TotR':6s} {'PF':4s} {'MDD':5s} {'R/DD':5s} {'Sh':5s} {'IS':6s} {'OOS':5s} {'oSh':5s} {'DSR':5s} {'wPos':5s}")
    print("-" * 108)
    for nm, kw in extras:
        sc = sim_3058(fast, **kw)
        extra_out.append(dict(name=nm, kw=kw, **sc))
        print(f"{nm:22s} | {sc['N']:4d} {sc['WR']:4.1f} {sc['TotR']:+6.1f} {sc['PF']:4.2f} {sc['MDD']:5.1f} {sc['RoDD']:5.2f} {sc['Sh']:+5.2f} {sc['IS']:+6.1f} {sc['OOS']:+5.1f} {sc['oSh']:+5.2f} {sc['DSR']:5.3f} {sc['wPos']:5s}")

    # Test Top Combined Plateau Candidate vs LIVE :3058 with 5-day paired block bootstrap!
    live_sc = next(x for x in extra_out if x["name"] == "LIVE_BASE_4bp")
    live_tr = sim_3058(fast, return_trades=True)["trades"]

    # Pick each grid's plateau winner (NOT raw spike!) and check combined candidate vs LIVE
    comb_cands = [
        ("LIVE_CURRENT",       dict()),
        ("PLATEAU_COMBO_A",    dict(modz_thr=g1["plateau"][1], vwap_sd=g1["plateau"][0], tp_r=g2["plateau"][0], sl_min=g2["plateau"][1], ch_start=g3["plateau"][0], ch_mult=g3["plateau"][1])),
        ("PLATEAU_COMBO_B",    dict(modz_thr=g1["plateau"][1], vwap_sd=g1["plateau"][0], tp_r=g2["plateau"][0], sl_min=g2["plateau"][1], ch_start=g3["plateau"][0], ch_mult=g3["plateau"][1], spk_vz=g4["plateau"][0], watch_ttl=int(g4["plateau"][1]), ch_floor=g5["plateau"][0], r0b_max=g5["plateau"][1])),
        ("TOP_OOS_SINGLE_G2",  dict(tp_r=g2["plateau"][0], sl_min=g2["plateau"][1])),
        ("TOP_OOS_SINGLE_G3",  dict(ch_start=g3["plateau"][0], ch_mult=g3["plateau"][1])),
        ("TOP_OOS_SINGLE_G1",  dict(modz_thr=g1["plateau"][1], vwap_sd=g1["plateau"][0])),
        ("TOP_OOS_SINGLE_G4",  dict(spk_vz=g4["plateau"][0], watch_ttl=int(g4["plateau"][1]))),
        ("TOP_OOS_SINGLE_G5",  dict(ch_floor=g5["plateau"][0], r0b_max=g5["plateau"][1])),
    ]
    def daily_vec(tr_list):
        d = np.zeros(len(_DAYS), float)
        ws = sum(t[4] for t in tr_list) / max(1, len(tr_list))
        for et, _, _, r, _ in tr_list:
            d[_DIMAP[et // 86400]] += r / ws
        return d

    d_live = daily_vec(live_tr)
    rng = np.random.default_rng(7)
    print("\n=== PLATEAU COMBOS vs LIVE :3058 (PAIRED 5-DAY BLOCK BOOTSTRAP, 1000 TRIALS) ===")
    combo_out = []
    for nm, kw in comb_cands:
        tr = sim_3058(fast, return_trades=True, **kw)["trades"]
        sc = _score(tr)
        dv = daily_vec(tr)
        diffs_r, diffs_sh = [], []
        nd = len(_DAYS)
        if nm != "LIVE_CURRENT":
            for _ in range(1000):
                idx = np.concatenate([np.arange(j, min(nd, j + 5)) for j in rng.integers(0, nd - 4, nd // 5 + 1)])[:nd]
                a_ = dv[idx]; b_ = d_live[idx]
                diffs_r.append(a_.sum() - b_.sum())
                diffs_sh.append((a_.mean()/max(1e-9, a_.std(ddof=1)) - b_.mean()/max(1e-9, b_.std(ddof=1))) * math.sqrt(365))
            lo_r, hi_r = float(np.percentile(diffs_r, 2.5)), float(np.percentile(diffs_r, 97.5))
            lo_s, hi_s = float(np.percentile(diffs_sh, 2.5)), float(np.percentile(diffs_sh, 97.5))
            sig = "SIG+" if lo_s > 0 else ("SIG-" if hi_s < 0 else "NO_SIG")
        else:
            lo_r = hi_r = lo_s = hi_s = 0.0; sig = "REF"
        print(f"  {nm:18s} | N={sc['N']:4d} TotR={sc['TotR']:+6.1f} MDD={sc['MDD']:4.1f} R/DD={sc['RoDD']:5.2f} Sh={sc['Sh']:4.2f} IS={sc['IS']:+5.1f} OOS={sc['OOS']:+5.1f} oSh={sc['oSh']:4.2f} | boot95(dR)=[{lo_r:+.1f},{hi_r:+.1f}] dSh=[{lo_s:+.2f},{hi_s:+.2f}] {sig}")
        combo_out.append(dict(name=nm, kw=kw, **sc, boot95_dR=[round(lo_r,1), round(hi_r,1)], boot95_dSh=[round(lo_s,2), round(hi_s,2)], sig=sig))

    # IS vs OOS rank correlation across all grid points (overfit diagnostic!)
    is_arr = np.array([p["IS"] for p in all_pts if p["TotR"] > -900])
    oos_arr = np.array([p["OOS"] for p in all_pts if p["TotR"] > -900])
    rho, rho_p = stats.spearmanr(is_arr, oos_arr)
    print(f"\nOVERFIT AUDIT: Spearman(IS, OOS) across {len(is_arr)} configs = {rho:+.3f} (p={rho_p:.2e})")

    # ===== RENDER 6-PANEL DARK-THEME MULTI-DIMENSIONAL HEATMAP =====
    plt.style.use("dark_background")
    fig, axes = plt.subplots(2, 3, figsize=(19, 10.5), facecolor="#0b0f17")
    fig.suptitle(f"Live :3058 Multi-Dimensional Optimization Heatmap  |  48 Real CoinGlass Assets  ·  {len(_DAYS)}d  ·  M={_M_TOT} Configs  ·  Spearman(IS,OOS)={rho:+.2f}",
                 fontsize=14, fontweight="bold", color="#f0f4f8", y=0.98)

    def draw_hm(ax, g, xlab, ylab, live_xy, title):
        mat = g["rdd"]
        im = ax.imshow(mat, aspect="auto", cmap="viridis", origin="lower")
        ax.set_xticks(range(len(g["xvals"])))
        ax.set_xticklabels([f"{v}" for v in g["xvals"]], fontsize=8.5, color="#cbd5e1")
        ax.set_yticks(range(len(g["yvals"])))
        ax.set_yticklabels([f"{v}" for v in g["yvals"]], fontsize=8.5, color="#cbd5e1")
        ax.set_xlabel(xlab, fontsize=9.5, color="#e2e8f0")
        ax.set_ylabel(ylab, fontsize=9.5, color="#e2e8f0")
        ax.set_title(title, fontsize=10.5, fontweight="bold", color="#e2e8f0", pad=8)
        vmax, vmin = float(np.nanmax(mat)), float(np.nanmin(mat))
        for yi in range(mat.shape[0]):
            for xi in range(mat.shape[1]):
                val = mat[yi, xi]
                col = "#0b0f17" if val > (vmin + 0.58 * (vmax - vmin)) else "#f8fafc"
                ax.text(xi, yi, f"{val:.1f}", ha="center", va="center", fontsize=7.5, color=col, fontweight="bold")
        # Mark LIVE ★ in amber
        lx, ly = live_xy
        if lx in g["xvals"] and ly in g["yvals"]:
            xi, yi = g["xvals"].index(lx), g["yvals"].index(ly)
            rect = plt.Rectangle((xi - 0.48, yi - 0.48), 0.96, 0.96, fill=False, edgecolor="#f59e0b", linewidth=2.6)
            ax.add_patch(rect)
            ax.text(xi, yi - 0.34, "LIVE", ha="center", va="center", fontsize=5.8, color="#f59e0b", fontweight="bold")
        # Mark Plateau Winner in cyan dashed
        px_, py_, _ = g["plateau"]
        xi, yi = g["xvals"].index(px_), g["yvals"].index(py_)
        rect2 = plt.Rectangle((xi - 0.44, yi - 0.44), 0.88, 0.88, fill=False, edgecolor="#22d3ee", linewidth=1.8, linestyle="--")
        ax.add_patch(rect2)
        cbar = fig.colorbar(im, ax=ax, fraction=0.046, pad=0.03)
        cbar.ax.tick_params(labelsize=7.5, colors="#cbd5e1")
        cbar.set_label("R / DD", fontsize=8, color="#cbd5e1")

    draw_hm(axes[0, 0], g1, "VWAP Band (SD σ)", "Short ModZ Threshold", (1.10, 3.00), "1. Trigger: ModZ × VWAP Band (R/DD)")
    draw_hm(axes[0, 1], g2, "Take Profit (R)", "Min Structural SL (×ATR14)", (6.0, 2.00), "2. Geometry: SL_min × TP_R (R/DD)")
    draw_hm(axes[0, 2], g3, "Trail Start (+R)", "Chandelier Mult (×ATR14)", (2.0, 3.25), "3. Trail: Start_R × CHAND_mult (R/DD)")
    draw_hm(axes[1, 0], g4, "Spike VolZ Min", "Watch TTL (30m bars)", (1.0, 12), "4. Watch: VolZ × TTL (R/DD)")
    draw_hm(axes[1, 1], g5, "BE Floor (+R)", "R0b Max 4H E233 Dist (9.9=Off)", (0.35, 0.18), "5. Guard: Floor_R × R0b (R/DD)")

    # Panel 6: Risk-Return Pareto Scatter (MDD vs Total R, colored by OOS Sharpe)
    ax6 = axes[1, 2]
    ax6.set_facecolor("#111827")
    valid = [p for p in all_pts if p["TotR"] > 0 and p["MDD"] < 200]
    mdds = np.array([p["MDD"] for p in valid])
    tots = np.array([p["TotR"] for p in valid])
    oshs = np.array([p["oSh"] for p in valid])
    sc_plot = ax6.scatter(mdds, tots, c=oshs, cmap="plasma", s=26, alpha=0.80, edgecolors="none")
    ax6.scatter([live_sc["MDD"]], [live_sc["TotR"]], s=180, marker="*", color="#f59e0b", edgecolor="#ffffff", linewidth=1.0, zorder=10, label=f"LIVE :3058 (R/DD {live_sc['RoDD']:.1f})")
    cb_c = next(x for x in combo_out if x["name"] == "PLATEAU_COMBO_A")
    ax6.scatter([cb_c["MDD"]], [cb_c["TotR"]], s=110, marker="D", color="#22d3ee", edgecolor="#0b0f17", linewidth=1.0, zorder=9, label=f"Plateau A (R/DD {cb_c['RoDD']:.1f})")
    ax6.set_xlabel("Max Drawdown (R)", fontsize=9.5, color="#e2e8f0")
    ax6.set_ylabel("Total Return (R, 4bp)", fontsize=9.5, color="#e2e8f0")
    ax6.set_title("6. Global Surface: MDD vs TotR (Color = OOS Sharpe)", fontsize=10.5, fontweight="bold", color="#e2e8f0", pad=8)
    ax6.grid(True, alpha=0.18, color="#64748b")
    ax6.legend(loc="lower right", fontsize=8.2, facecolor="#0b0f17", edgecolor="#334155")
    cb6 = fig.colorbar(sc_plot, ax=ax6, fraction=0.046, pad=0.03)
    cb6.set_label("OOS Sharpe", fontsize=8, color="#cbd5e1")
    cb6.ax.tick_params(labelsize=7.5, colors="#cbd5e1")

    fig.text(0.5, 0.012, "Amber solid box / ★ = Current Live :3058 (Champion C)   |   Cyan dashed box / ◆ = Highest 3×3 Plateau-Stable Neighbor (not isolated spike)   |   Backtest measurements, not live guarantees.",
             ha="center", fontsize=9, color="#94a3b8")
    plt.tight_layout(rect=[0, 0.03, 1, 0.945])
    OUT_PNG.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(OUT_PNG, dpi=150, facecolor="#0b0f17")
    plt.close(fig)

    out = dict(
        M_total=_M_TOT, elapsed_s=round(time.time() - t0, 1),
        spearman_is_oos=round(float(rho), 3),
        live=live_sc,
        grids={k: dict(xvals=g["xvals"], yvals=g["yvals"], peak=g["peak"], plateau=g["plateau"], rdd=g["rdd"].round(2).tolist(), osh=g["osh"].round(2).tolist())
               for k, g in [("g1", g1), ("g2", g2), ("g3", g3), ("g4", g4), ("g5", g5)]},
        extras=extra_out, combos=combo_out, png=str(OUT_PNG),
    )
    OUT_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"\nDONE in {time.time()-t0:.1f}s | PNG={OUT_PNG} | JSON={OUT_JSON}")


if __name__ == "__main__":
    main()
