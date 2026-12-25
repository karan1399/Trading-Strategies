"""Fib360 Final Verification Gauntlet:
1. 20-seed shifted-level placebo test for H1_NO_LIQ_6R_BOS & H1_WOPEN<P+<4H (is Weekly Fib P real vs luck?).
2. Pure ablation: Weekly Fib P vs prev_week_MID vs prev_week_CLOSE vs 7d_VWAP vs 7d_SMA vs Monthly Fib P vs Daily Fib P.
3. Exact stop-hunt sweep-reclaim at P (H >= P + 0.25*ATR, C < P) + BTC < Weekly P cross-asset filter.
4. Deep audit of the 2 empirical discoveries inside BASE(48): FR_Z > 0.5 (p=0.001) & w_open < W_P (p=0.027),
   including Crypto-only vs TradFi-only, T1/T2/T3, day-clustered t-stat, week-by-week win rate, symbol breadth,
   correlation/interaction (2x2 table), and exact BASE(48) vol-matched portfolio comparison!
5. Save historical_data/coinglass_fib360/fib360_final_pass.json.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.fib360_edge_study import load_all, build_fib_full, build_rand_fib, sim_trades, eval_metrics, OIFR_DIR  # noqa: E402
from coinglass_live_3058.store import compute_chand_trail  # noqa: E402

TRADFI_SYMS = {"XAU", "XAG", "PAXG", "QQQ", "TQQQ", "SPX", "SPCX", "NDX", "NVDA", "GOOGL", "INTC", "MSTR", "TSLA", "AAPL", "META", "MSFT", "AMZN", "AMD", "COIN", "NFLX", "AVGO", "TSM", "CRCL", "DRAM", "SNDK", "SOXL", "MU", "NBIS", "CL", "BZ", "WTI", "UKO", "HK50", "JP225", "EURUSD", "GBPUSD", "USDJPY", "PLTR"}
# Exact check: assets with TradFi-like suffix or inTRADFI set
OUT_JSON = OIFR_DIR / "fib360_final_pass.json"


def _add_extra_levels(assets):
    for a in assets:
        n = a["n"]; ts = a["ts"]; hi = a["hi"]; lo = a["lo"]; cl = a["cl"]
        # Weekly prev_mid, prev_close, 7d rolling VWAP-like (qv weighted), 7d SMA (336 bars)
        pid = (ts + 3 * 86400) // (7 * 86400)
        wmid = np.full(n, np.nan); wcls = np.full(n, np.nan)
        cur_p = int(pid[0]); ph = hi[0]; pl = lo[0]; pc = cl[0]; has = False; md = cs = np.nan
        for i in range(n):
            p = int(pid[i])
            if p != cur_p:
                md = 0.5 * (ph + pl); cs = pc; has = True
                cur_p = p; ph = hi[i]; pl = lo[i]; pc = cl[i]
            else:
                if hi[i] > ph: ph = hi[i]
                if lo[i] < pl: pl = lo[i]
                pc = cl[i]
            if has:
                wmid[i] = md; wcls[i] = cs
        # Put single-column benchmarks into [n, 7] matrix slot 3 so sim_trades works identically
        def wrap(col):
            m = np.full((n, 7), np.nan)
            m[:, 3] = col
            return m
        a["lv_wmid"] = wrap(wmid)
        a["lv_wcls"] = wrap(wcls)
        a["lv_sma7d"] = wrap(pd.Series(cl).rolling(336, min_periods=168).mean().shift(1).to_numpy(float))
        # Rolling 7d midpoint (prev completed 336 bars)
        rh = pd.Series(hi).rolling(336, min_periods=168).max().shift(1).to_numpy(float)
        rl = pd.Series(lo).rolling(336, min_periods=168).min().shift(1).to_numpy(float)
        a["lv_rmid7d"] = wrap(0.5 * (rh + rl))
        # Monthly Fib (calendar UTC month approximation: use exact YYYY-MM via pandas)
        dts = pd.to_datetime(ts, unit="s", utc=True)
        mpid = np.array([d.year * 12 + d.month for d in dts], int)
        mf = np.full((n, 7), np.nan); m_open = np.full(n, np.nan)
        cur_m = int(mpid[0]); mph = hi[0]; mpl = lo[0]; mpc = cl[0]; mhas = False; mlv = None; mop = np.nan
        for i in range(n):
            mm = int(mpid[i])
            if mm != cur_m:
                rng = mph - mpl; tp = (mph + mpl + mpc) / 3.0
                mlv = (tp - rng, tp - 0.618 * rng, tp - 0.382 * rng, tp, tp + 0.382 * rng, tp + 0.618 * rng, tp + rng)
                mop = cl[i]; mhas = True; cur_m = mm; mph = hi[i]; mpl = lo[i]; mpc = cl[i]
            else:
                if hi[i] > mph: mph = hi[i]
                if lo[i] < mpl: mpl = lo[i]
                mpc = cl[i]
            if mhas:
                mf[i] = mlv; m_open[i] = mop
        a["mf"] = mf; a["m_open"] = m_open
        # Rolling 7d P = (rh + rl + prev_cl)/3 (non-calendar rolling weekly Fib P!)
        rc = pd.Series(cl).shift(1).to_numpy(float)
        a["lv_rp7d"] = wrap((rh + rl + rc) / 3.0)
        # Also 48h/12h momentum check & BTC regime mapping filled after loop
        a["is_tradfi"] = a["s"] in TRADFI_SYMS
        a["p_wmid"] = wmid
        a["p_wcls"] = wcls
        a["p_wret"] = np.full(n, np.nan)
        # Fill p_wret properly
        cur_p = int(pid[0]); po = cl[0]; pc = cl[0]; has = False; wr = np.nan
        for i in range(n):
            p = int(pid[i])
            if p != cur_p:
                wr = (pc - po) / max(1e-9, po); has = True; cur_p = p; po = cl[i]; pc = cl[i]
            else:
                pc = cl[i]
            if has: a["p_wret"][i] = wr

    # Cross-asset BTC < Weekly P map by ts
    btc = next(x for x in assets if x["s"] == "BTC")
    btc_lt_wp = {int(btc["ts"][i]): bool(np.isfinite(btc["wf"][i, 3]) and btc["cl"][i] < btc["wf"][i, 3]) for i in range(btc["n"])}
    btc_wop_lt_wp = {int(btc["ts"][i]): bool(np.isfinite(btc["wf"][i, 3]) and np.isfinite(btc["w_open"][i]) and btc["w_open"][i] < btc["wf"][i, 3]) for i in range(btc["n"])}
    for a in assets:
        a["btc_lt_wp"] = np.array([btc_lt_wp.get(int(t), False) for t in a["ts"]], bool)
        a["btc_wop_lt_wp"] = np.array([btc_wop_lt_wp.get(int(t), False) for t in a["ts"]], bool)


def rej_dn(a, i, lvm, idxs=(3,)):
    h, c = a["hi"][i], a["cl"][i]
    return any(np.isfinite(lvm[i, j]) and h >= lvm[i, j] and c < lvm[i, j] for j in idxs)


def stats_extra(tr, all_days, di_map, t_q1, t_q2, base_t=None, M=120):
    m = eval_metrics(tr, all_days, di_map, t_q2, base_trades=base_t, M=M)
    if not m:
        return None
    t1 = sum(x[3] for x in tr if x[0] < t_q1)
    t2 = sum(x[3] for x in tr if t_q1 <= x[0] <= t_q2)
    t3 = sum(x[3] for x in tr if x[0] > t_q2)
    # Day-level NW HAC t-stat (L=5)
    dr = np.zeros(len(all_days))
    for et, _, _, r in tr: dr[di_map[et // 86400]] += r
    # Symbol breadth
    by_s: dict[str, float] = {}
    for _, _, s, r in tr: by_s[s] = by_s.get(s, 0.0) + r
    s_pos = sum(1 for v in by_s.values() if v > 0)
    # Week breadth
    by_w: dict[int, float] = {}
    for et, _, _, r in tr:
        wk = int((et + 3 * 86400) // (7 * 86400))
        by_w[wk] = by_w.get(wk, 0.0) + r
    w_pos = sum(1 for v in by_w.values() if v > 0)
    # NOV T1/T2/T3 + Wilcoxon
    nov_t1 = nov_t2 = nov_t3 = 0.0; nov_wp = 1.0
    if base_t is not None:
        b_by_s: dict[str, list[tuple[int, int]]] = {}
        for et, xt, s, _ in base_t: b_by_s.setdefault(s, []).append((et, xt))
        nov = [t for t in tr if not any(not (t[1] <= b0 or t[0] >= b1) for b0, b1 in b_by_s.get(t[2], []))]
        nov_t1 = sum(x[3] for x in nov if x[0] < t_q1)
        nov_t2 = sum(x[3] for x in nov if t_q1 <= x[0] <= t_q2)
        nov_t3 = sum(x[3] for x in nov if x[0] > t_q2)
        nd = np.zeros(len(all_days))
        for et, _, _, r in nov: nd[di_map[et // 86400]] += r
        nz = nd[nd != 0]
        nov_wp = float(stats.wilcoxon(nz).pvalue) if len(nz) > 5 else 1.0
    m.update(T1=round(t1, 1), T2=round(t2, 1), T3=round(t3, 1),
             sPos=f"{s_pos}/{len(by_s)}", wPos=f"{w_pos}/{len(by_w)}",
             novT1=round(nov_t1, 1), novT2=round(nov_t2, 1), novT3=round(nov_t3, 1), novWilcP=round(nov_wp, 3))
    return m


def collect_base(assets):
    base_t = []
    for a in assets:
        n = a["n"]; ts = a["ts"]; hi = a["hi"]; lo = a["lo"]; cl = a["cl"]; atr = a["atr"]; cu = a["cu"]; h1e = a["h1e"]
        e4 = a["e4"]; vw = a["vw"]; vsd = a["vsd"]; vz = a["vz"]; smz = a["smz"]; wf = a["wf"]
        w = None; pos = None
        for i in range(288, n):
            px = float(cl[i]); h = float(hi[i]); l = float(lo[i]); at = float(atr[i]) if atr[i] > 0 else max(h - l, px * 0.002)
            if pos is not None:
                ent, slo, slc, tp, mxr, ei, meta = pos; risk = slo - ent
                if h >= slc: base_t.append((int(ts[ei]), int(ts[i]), a["s"], (ent - slc)/risk - 0.0004*ent/risk, meta)); pos = None
                elif l <= tp: base_t.append((int(ts[ei]), int(ts[i]), a["s"], (ent - tp)/risk - 0.0004*ent/risk, meta)); pos = None
                else:
                    slc, mxr, _, _ = compute_chand_trail(side="short", entry_px=ent, sl_orig=slo, sl_cur=slc, fav_px=l, atr=at, max_r_seen=mxr, cur_px=px)
                    pos = (ent, slo, slc, tp, mxr, ei, meta)
                continue
            t_ok = np.isfinite(e4[i]) and px < e4[i]; d_e4 = abs(px - e4[i])/e4[i] if (np.isfinite(e4[i]) and e4[i] > 0) else 0.0; cfm = False
            if w is not None:
                wi, whi, wlo, wcu = w
                if (i - wi) > 12 or not t_ok: w = None
                elif px < wlo and (i - wi) >= 1:
                    r0b = True if d_e4 <= 0.18 else (np.isfinite(h1e[i]) and px < h1e[i] and wcu >= 3.0)
                    if np.isfinite(vz[i]) and vz[i] >= -0.5 and r0b:
                        sd = max(2.0*at, min(4.5*at, abs((whi + 0.25*at) - px)))
                        meta = dict(
                            is_tradfi=bool(a["is_tradfi"]),
                            wopen_lt_wp=bool(np.isfinite(a["w_open"][i]) and np.isfinite(wf[i, 3]) and a["w_open"][i] < wf[i, 3]),
                            pw_dn=bool(np.isfinite(a["p_wret"][i]) and a["p_wret"][i] < 0),
                            fr_z=float(a["fr_z"][i]) if np.isfinite(a["fr_z"][i]) else np.nan,
                            fr_pos=bool(np.isfinite(a["fr_z"][i]) and a["fr_z"][i] > 0.5),
                            fr_0=bool(np.isfinite(a["fr"][i]) and a["fr"][i] > 0),
                            btc_lt_wp=bool(a["btc_lt_wp"][i]),
                            btc_wop_lt_wp=bool(a["btc_wop_lt_wp"][i]),
                            m_lt_mp=bool(np.isfinite(a["mf"][i, 3]) and px < a["mf"][i, 3]),
                            mopen_lt_mp=bool(np.isfinite(a["m_open"][i]) and np.isfinite(a["mf"][i, 3]) and a["m_open"][i] < a["mf"][i, 3]),
                        )
                        pos = (px, px + sd, px + sd, px - 6.0*sd, 0.0, i, meta); cfm = True
                    w = None
            if (not cfm) and pos is None and t_ok:
                r0b = True if d_e4 <= 0.18 else ((not (np.isfinite(h1e[i]) and px >= h1e[i])) and cu[i] >= 3.0)
                if np.isfinite(smz[i]) and smz[i] > 3.0 and px > vw[i] and h >= vw[i]+1.1*vsd[i] and np.isfinite(vz[i]) and vz[i] >= (0.0 if w else 1.0) and r0b:
                    w = (i, h, l, cu[i])
    return base_t


def main() -> None:
    assets = load_all()
    _add_extra_levels(assets)
    all_ts = np.concatenate([a["ts"][288:] for a in assets])
    all_days = sorted({int(t // 86400) for t in all_ts})
    di_map = {d: j for j, d in enumerate(all_days)}
    t_q1, t_q2 = int(np.percentile(all_ts, 33.3)), int(np.percentile(all_ts, 66.7))

    base_full = collect_base(assets)
    base4 = [(t[0], t[1], t[2], t[3]) for t in base_full]
    bm = stats_extra(base4, all_days, di_map, t_q1, t_q2, M=120)
    print(f"BASE(48): N={bm['N']} WR={bm['WR']}% TotR={bm['TotR']:+.1f} PF={bm['PF']} MDD={bm['MDD']} R/DD={bm['RoDD']} Sh={bm['Sh']} DSR(120)={bm['DSR']} | T1={bm['T1']:+.1f} T2={bm['T2']:+.1f} T3={bm['T3']:+.1f} | s={bm['sPos']} w={bm['wPos']}")

    # ===== PART 1: EXACT ABLATION OF H1_NO_LIQ_6R_BOS (IS WEEKLY FIB P REAL OR JUST ANY ANCHOR / PREV MID?) =====
    print("\n=== PART 1: H1 + NO_LIQ_6R_BOS ABLATION ACROSS ANCHORS (SHORT, bos_confirm=True, TP=6R, CHAND, 4bp) ===")
    abl_specs = [
        ("WP_ORIG (wop<WP)",       "wf",        lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,))),
        ("WP_ORIG + <4H_E233",     "wf",        lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,))),
        ("WP_ORIG + SWP0.25A",     "wf",        lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]<lv[i,3] and a["hi"][i]>=lv[i,3]+0.25*a["atr"][i] and a["cl"][i]<lv[i,3]),
        ("WP_NO_GAP (any wop)",    "wf",        lambda a,i,lv: rej_dn(a,i,lv,(3,))),
        ("WP_NO_GAP + <4H_E233",   "wf",        lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and rej_dn(a,i,lv,(3,))),
        ("PREV_WEEK_MID (NO_P)",   "lv_wmid",   lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,))),
        ("PREV_WEEK_CLOSE (NO_P)", "lv_wcls",   lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,))),
        ("ROLL_7D_MID (NO_CAL)",   "lv_rmid7d", lambda a,i,lv: np.isfinite(lv[i,3]) and a["cl"][i-1]<lv[i,3] and rej_dn(a,i,lv,(3,))),
        ("ROLL_7D_P (NO_CAL)",     "lv_rp7d",   lambda a,i,lv: np.isfinite(lv[i,3]) and a["cl"][i-1]<lv[i,3] and rej_dn(a,i,lv,(3,))),
        ("SMA_7D (NO_FIB)",        "lv_sma7d",  lambda a,i,lv: np.isfinite(lv[i,3]) and rej_dn(a,i,lv,(3,))),
        ("MONTHLY_FIB_P (mop<MP)", "mf",        lambda a,i,lv: np.isfinite(a["m_open"][i]) and np.isfinite(lv[i,3]) and a["m_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,))),
        ("MONTHLY_FIB_P + <4H",    "mf",        lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and np.isfinite(lv[i,3]) and rej_dn(a,i,lv,(3,))),
        ("DAILY_FIB_P (dop<DP)",   "df",        lambda a,i,lv: np.isfinite(a["d_open"][i]) and np.isfinite(lv[i,3]) and a["d_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,))),
        ("WP_ORIG + BTC<WP",       "wf",        lambda a,i,lv: a["btc_lt_wp"][i] and np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,))),
        ("WP_ORIG + 8bp COST",     "wf",        lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,))),
    ]
    print(f"{'NAME':24s} | {'N':4s} {'WR%':4s} {'TotR':6s} {'PF':4s} {'MDD':5s} {'R/DD':5s} {'T1':5s} {'T2':6s} {'T3':5s} {'Sh':5s} {'DSR':5s} | {'sPos':6s} {'wPos':5s} {'NOV_R':6s} {'nT1/T2/T3':16s} {'wP':5s}")
    print("-" * 148)
    abl_out = {}
    for nm, tk, fn in abl_specs:
        fee = 8.0 if "8bp" in nm else 4.0
        tr = sim_trades(assets, "short", fn, tf_key=tk, tp_mode="6R", bos_confirm=True, fee_bps=fee)
        m = stats_extra(tr, all_days, di_map, t_q1, t_q2, base_t=base4, M=120)
        if not m: continue
        abl_out[nm] = m
        nt = f"{m['novT1']:+.0f}/{m['novT2']:+.0f}/{m['novT3']:+.0f}"
        print(f"{nm:24s} | {m['N']:4d} {m['WR']:4.1f} {m['TotR']:+6.1f} {m['PF']:4.2f} {m['MDD']:5.1f} {m['RoDD']:5.2f} {m['T1']:+5.1f} {m['T2']:+6.1f} {m['T3']:+5.1f} {m['Sh']:+5.2f} {m['DSR']:5.3f} | {m['sPos']:6s} {m['wPos']:5s} {m['nov_r']:+6.1f} {nt:16s} {m['novWilcP']:.3f}")

    # ===== PART 2: 20-SEED SHIFTED WEEKLY FIB PLACEBO DISTRIBUTION =====
    print("\n=== PART 2: 20-SEED SHIFTED WEEKLY-P PLACEBO (SAME EXACT RULES: wop<REAL_WP, rej_dn(SHIFTED_P), 6R BOS) ===")
    p_tots, p_pfs, p_t3s, p_novs, p_shs = [], [], [], [], []
    p_nogap_tots, p_nogap_t3s = [], []
    for sd_i in range(20):
        for a in assets:
            a["wfr_s"] = build_rand_fib(a["wf"], a["w_rng"], seed=1000 + sd_i * 97 + (abs(hash(a["s"])) % 97))
        tr_p = sim_trades(assets, "short", lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(a["wf"][i,3]) and a["w_open"][i]<a["wf"][i,3] and rej_dn(a,i,lv,(3,)), tf_key="wfr_s", tp_mode="6R", bos_confirm=True, fee_bps=4.0)
        mp = stats_extra(tr_p, all_days, di_map, t_q1, t_q2, base_t=base4, M=120)
        p_tots.append(mp["TotR"]); p_pfs.append(mp["PF"]); p_t3s.append(mp["T3"]); p_novs.append(mp["nov_r"]); p_shs.append(mp["Sh"])
        tr_ng = sim_trades(assets, "short", lambda a,i,lv: rej_dn(a,i,lv,(3,)), tf_key="wfr_s", tp_mode="6R", bos_confirm=True, fee_bps=4.0)
        mng = stats_extra(tr_ng, all_days, di_map, t_q1, t_q2, base_t=base4, M=120)
        p_nogap_tots.append(mng["TotR"]); p_nogap_t3s.append(mng["T3"])

    real_h1 = abl_out["WP_ORIG (wop<WP)"]
    real_ng = abl_out["WP_NO_GAP (any wop)"]
    pct_tot = sum(1 for x in p_tots if x >= real_h1["TotR"]) / 20.0
    pct_t3 = sum(1 for x in p_t3s if x >= real_h1["T3"]) / 20.0
    pct_nov = sum(1 for x in p_novs if x >= real_h1["nov_r"]) / 20.0
    pct_sh = sum(1 for x in p_shs if x >= real_h1["Sh"]) / 20.0
    print(f"  REAL WP_ORIG (6R BOS) : TotR={real_h1['TotR']:+.1f} PF={real_h1['PF']:.2f} T3={real_h1['T3']:+.1f} Sh={real_h1['Sh']:.2f} NOV_R={real_h1['nov_r']:+.1f}")
    print(f"  20-SEED PLAC (wop<WP) : TotR={np.mean(p_tots):+.1f}±{np.std(p_tots):.1f} [max {max(p_tots):+.1f}] (emp p={pct_tot:.2f}) | PF={np.mean(p_pfs):.2f} | T3={np.mean(p_t3s):+.1f}±{np.std(p_t3s):.1f} (emp p={pct_t3:.2f}) | Sh={np.mean(p_shs):.2f} (p={pct_sh:.2f}) | NOV={np.mean(p_novs):+.1f} (p={pct_nov:.2f})")
    print(f"  REAL WP_NO_GAP        : TotR={real_ng['TotR']:+.1f} T3={real_ng['T3']:+.1f}")
    print(f"  20-SEED PLAC (no gap) : TotR={np.mean(p_nogap_tots):+.1f}±{np.std(p_nogap_tots):.1f} (emp p={sum(1 for x in p_nogap_tots if x>=real_ng['TotR'])/20:.2f}) | T3={np.mean(p_nogap_t3s):+.1f}±{np.std(p_nogap_t3s):.1f} (emp p={sum(1 for x in p_nogap_t3s if x>=real_ng['T3'])/20:.2f})")

    # ===== PART 3: DEEP AUDIT OF BASE(48) FR_Z>0.5 (p=0.001) & w_open<W_P (p=0.027) =====
    print("\n=== PART 3: DEEP AUDIT OF FR_Z>0.5 & w_open<W_P INSIDE BASE(48) ===")
    # 3a. Crypto vs TradFi split
    for grp_nm, g_pred in [("ALL(48)", lambda m: True), ("CRYPTO", lambda m: not m["is_tradfi"]), ("TRADFI", lambda m: m["is_tradfi"])]:
        print(f"  [{grp_nm}]")
        for fn_nm, f_pred in [("FR_Z>0.5", lambda m: m["fr_pos"]), ("FR_Z<=0.5", lambda m: not m["fr_pos"]),
                              ("wop<WP", lambda m: m["wopen_lt_wp"]), ("wop>=WP", lambda m: not m["wopen_lt_wp"]),
                              ("BTC<WP", lambda m: m["btc_lt_wp"]), ("BTC>=WP", lambda m: not m["btc_lt_wp"]),
                              ("m<MP", lambda m: m["m_lt_mp"]), ("m>=MP", lambda m: not m["m_lt_mp"])]:
            sub = [t for t in base_full if g_pred(t[4]) and f_pred(t[4])]
            if len(sub) < 5: continue
            rs = np.array([t[3] for t in sub])
            t1 = sum(t[3] for t in sub if t[0] < t_q1)
            t2 = sum(t[3] for t in sub if t_q1 <= t[0] <= t_q2)
            t3 = sum(t[3] for t in sub if t[0] > t_q2)
            print(f"    {fn_nm:10s}: N={len(rs):4d} WR={(rs>0).mean()*100:4.1f}% meanR={rs.mean():+.3f} TotR={rs.sum():+6.1f} | T1={t1:+5.1f} T2={t2:+6.1f} T3={t3:+5.1f}")

    # 3b. 2x2 interaction (FR_Z>0.5 × wopen_lt_wp)
    print("\n  [2x2 INTERACTION: w_open < W_P × FR_Z > 0.5]")
    for wv in (True, False):
        for fv in (True, False):
            sub = [t for t in base_full if t[4]["wopen_lt_wp"] == wv and t[4]["fr_pos"] == fv]
            rs = np.array([t[3] for t in sub])
            t3 = sum(t[3] for t in sub if t[0] > t_q2)
            print(f"    wop<WP={str(wv):5s} FR>0.5={str(fv):5s}: N={len(rs):3d} WR={(rs>0).mean()*100:4.1f}% meanR={rs.mean():+.3f} TotR={rs.sum():+6.1f} T3={t3:+5.1f}")

    # 3c. Day-clustered paired test for FR_Z>0.5 and wopen<WP (kills cross-asset same-day correlation illusion!)
    print("\n  [DAY-CLUSTERED & WEEK-BY-WEEK CHECKS ON BASE(48)]")
    for k_nm, k in [("FR_Z>0.5", "fr_pos"), ("wop<WP", "wopen_lt_wp"), ("BTC<WP", "btc_lt_wp"), ("FR>0(raw)", "fr_0")]:
        wk_d = []
        wks = sorted({int((t[0] + 3 * 86400) // (7 * 86400)) for t in base_full})
        for wk in wks:
            w1 = [t[3] for t in base_full if int((t[0] + 3 * 86400) // (7 * 86400)) == wk and t[4][k]]
            w0 = [t[3] for t in base_full if int((t[0] + 3 * 86400) // (7 * 86400)) == wk and not t[4][k]]
            if len(w1) >= 3 and len(w0) >= 3:
                wk_d.append((wk, np.mean(w1), np.mean(w0), np.mean(w1) - np.mean(w0)))
        diffs = np.array([x[3] for x in wk_d])
        pos_w = int((diffs > 0).sum())
        wt = stats.ttest_1samp(diffs, 0.0) if len(diffs) >= 4 else None
        wp_str = f"t={wt.statistic:+.2f} p={wt.pvalue:.3f}" if wt else "n/a"
        # Daily mean diff
        dd = []
        for d in all_days:
            d1 = [t[3] for t in base_full if (t[0] // 86400) == d and t[4][k]]
            d0 = [t[3] for t in base_full if (t[0] // 86400) == d and not t[4][k]]
            if d1 and d0: dd.append(np.mean(d1) - np.mean(d0))
        dd = np.array(dd)
        dt = stats.ttest_1samp(dd, 0.0) if len(dd) >= 5 else None
        dp_str = f"t={dt.statistic:+.2f} p={dt.pvalue:.3f}" if dt else "n/a"
        print(f"    {k_nm:10s}: PairedDays={len(dd):2d} meanD={dd.mean():+.3f}R ({dp_str}) | PairedWks={len(wk_d):2d} winW={pos_w}/{len(wk_d)} meanW={diffs.mean():+.3f}R ({wp_str})")

    # 3d. Combined Risk-Normalized Portfolio (BASE + wop<WP + FR_Z>0.5 — avg risk = 1.00x)
    print("\n  [RISK-NORMALIZED PORTFOLIO COMPARISON (AVG RISK=1.00x)]")
    for nm, fn in [
        ("FLAT 1.0x (BASE)",          lambda m: 1.0),
        ("FR>0.5 1.35x/0.75x",        lambda m: 1.35 if m["fr_pos"] else 0.75),
        ("wop<WP 1.35x/0.75x",        lambda m: 1.35 if m["wopen_lt_wp"] else 0.75),
        ("wop<WP+FR>0.5 (tier)",      lambda m: 1.45 if (m["wopen_lt_wp"] and m["fr_pos"]) else (1.0 if (m["wopen_lt_wp"] or m["fr_pos"]) else 0.55)),
        ("DROP wop>=WP & FR<=0.5",    lambda m: 1.0 if (m["wopen_lt_wp"] or m["fr_pos"]) else 0.0),
        ("ONLY FR>0.5 (keep)",        lambda m: 1.0 if m["fr_pos"] else 0.0),
    ]:
        ws = np.array([fn(t[4]) for t in base_full], float)
        nz = ws > 0
        ws = ws / ws[nz].mean() if "DROP" in nm or "ONLY" in nm else ws / ws.mean()
        ord_t = sorted(zip(base_full, ws), key=lambda x: x[0][0])
        rs = np.array([t[3] * w for t, w in ord_t], float)
        eq = np.cumsum(rs); pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
        mdd = float(np.max(pk - eq))
        t1 = sum(t[3] * w for t, w in ord_t if t[0] < t_q1)
        t2 = sum(t[3] * w for t, w in ord_t if t_q1 <= t[0] <= t_q2)
        t3 = sum(t[3] * w for t, w in ord_t if t[0] > t_q2)
        dr = np.zeros(len(all_days))
        for t, w in ord_t: dr[di_map[t[0] // 86400]] += t[3] * w
        sh = float(dr.mean() / dr.std(ddof=1) * math.sqrt(365))
        print(f"    {nm:26s}: N={int(nz.sum()):4d} TotR={rs.sum():+6.1f} MDD={mdd:4.1f} R/DD={rs.sum()/mdd:5.2f} Sh={sh:.2f} | T1={t1:+5.1f} T2={t2:+6.1f} T3={t3:+5.1f}")

    # 3e. Also check BTC<WP regime inside BASE(48) and risk-normalized!
    OUT_JSON.write_text(json.dumps({
        "base": bm,
        "ablation": abl_out,
        "placebo_20seed": {
            "wop_lt_wp": {"real_tot": real_h1["TotR"], "plac_mean": round(float(np.mean(p_tots)), 1), "plac_std": round(float(np.std(p_tots)), 1), "plac_max": round(float(max(p_tots)), 1), "emp_p_tot": pct_tot,
                          "real_t3": real_h1["T3"], "plac_t3_mean": round(float(np.mean(p_t3s)), 1), "emp_p_t3": pct_t3,
                          "real_nov": real_h1["nov_r"], "plac_nov_mean": round(float(np.mean(p_novs)), 1), "emp_p_nov": pct_nov},
            "no_gap": {"real_tot": real_ng["TotR"], "plac_mean": round(float(np.mean(p_nogap_tots)), 1), "emp_p_tot": sum(1 for x in p_nogap_tots if x >= real_ng["TotR"]) / 20.0,
                       "real_t3": real_ng["T3"], "plac_t3_mean": round(float(np.mean(p_nogap_t3s)), 1), "emp_p_t3": sum(1 for x in p_nogap_t3s if x >= real_ng["T3"]) / 20.0},
        },
    }, indent=2), encoding="utf-8")
    print(f"\nSAVED {OUT_JSON}")


if __name__ == "__main__":
    main()
