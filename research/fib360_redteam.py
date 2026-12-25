"""Merciless Red-Team Audit of H1_WK_OPEN_LT_P_S, B1_WF_FR_POS_S, E4_DF_DIV_TRAP_S, and BASE(48) Regime Integration."""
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

from research.fib360_edge_study import load_all, sim_trades, eval_metrics, OIFR_DIR  # noqa: E402
from coinglass_live_3058.store import compute_chand_trail  # noqa: E402


def main() -> None:
    assets = load_all()
    all_ts = np.concatenate([a["ts"][288:] for a in assets])
    all_days = sorted({int(t // 86400) for t in all_ts})
    di_map = {d: j for j, d in enumerate(all_days)}
    t_q1, t_q2 = int(np.percentile(all_ts, 33.3)), int(np.percentile(all_ts, 66.7))
    syms = [a["s"] for a in assets]

    # Precompute exact weekly prev-close position, prev-week return, and rolling 1w SMA for red-team ablations!
    for a in assets:
        n = a["n"]; ts = a["ts"]; cl = a["cl"]; hi = a["hi"]; lo = a["lo"]
        pid = (ts + 3 * 86400) // (7 * 86400)
        p_wret = np.full(n, np.nan)
        p_wmid = np.full(n, np.nan)
        p_wcl_pos = np.full(n, np.nan)  # (prev_C - prev_L) / (prev_H - prev_L) in [0, 1]
        cur_p = int(pid[0]); po = cl[0]; ph = hi[0]; pl = lo[0]; pc = cl[0]
        has = False; wr = mid = cp = np.nan
        for i in range(n):
            p = int(pid[i])
            if p != cur_p:
                wr = (pc - po) / max(1e-9, po)
                mid = 0.5 * (ph + pl)
                cp = (pc - pl) / max(1e-9, ph - pl)
                has = True; cur_p = p; po = cl[i]; ph = hi[i]; pl = lo[i]; pc = cl[i]
            else:
                if hi[i] > ph: ph = hi[i]
                if lo[i] < pl: pl = lo[i]
                pc = cl[i]
            if has:
                p_wret[i] = wr; p_wmid[i] = mid; p_wcl_pos[i] = cp
        a["p_wret"] = p_wret; a["p_wmid"] = p_wmid; a["p_wcl_pos"] = p_wcl_pos

    # 1. Exact BASE(48) trade list tagged with Weekly Fib Open<P, prev_wret, prev_cl_pos, FR_z, and E4 state!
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
                wi, whi, wlo, wcu, wm = w
                if (i - wi) > 12 or not t_ok: w = None
                elif px < wlo and (i - wi) >= 1:
                    r0b = True if d_e4 <= 0.18 else (np.isfinite(h1e[i]) and px < h1e[i] and wcu >= 3.0)
                    if np.isfinite(vz[i]) and vz[i] >= -0.5 and r0b:
                        sd = max(2.0*at, min(4.5*at, abs((whi + 0.25*at) - px)))
                        wm2 = dict(wm)
                        wm2["conf_lt_wp"] = bool(np.isfinite(wf[i, 3]) and px < wf[i, 3])
                        wm2["wopen_lt_wp"] = bool(np.isfinite(a["w_open"][i]) and np.isfinite(wf[i, 3]) and a["w_open"][i] < wf[i, 3])
                        wm2["pw_dn"] = bool(np.isfinite(a["p_wret"][i]) and a["p_wret"][i] < 0)
                        wm2["pw_lowhalf"] = bool(np.isfinite(a["p_wcl_pos"][i]) and a["p_wcl_pos"][i] < 0.5)
                        wm2["fr_pos"] = bool(np.isfinite(a["fr_z"][i]) and a["fr_z"][i] > 0.5)
                        wm2["fr_hi"] = bool(np.isfinite(a["fr_z"][i]) and a["fr_z"][i] > 1.0)
                        wm2["d_wp_rng"] = float((px - wf[i, 3]) / max(1e-9, a["w_rng"][i])) if np.isfinite(wf[i, 3]) else np.nan
                        wm2["oi_up"] = bool(np.isfinite(a["oi_z4"][i]) and a["oi_z4"][i] > 0.5)
                        pos = (px, px + sd, px + sd, px - 6.0*sd, 0.0, i, wm2); cfm = True
                    w = None
            if (not cfm) and pos is None and t_ok:
                r0b = True if d_e4 <= 0.18 else ((not (np.isfinite(h1e[i]) and px >= h1e[i])) and cu[i] >= 3.0)
                if np.isfinite(smz[i]) and smz[i] > 3.0 and px > vw[i] and h >= vw[i]+1.1*vsd[i] and np.isfinite(vz[i]) and vz[i] >= (0.0 if w else 1.0) and r0b:
                    w = (i, h, l, cu[i], {"spk_ge_wp": bool(np.isfinite(wf[i, 3]) and h >= wf[i, 3])})

    base4 = [(t[0], t[1], t[2], t[3]) for t in base_t]
    print("=== RED-TEAM TEST 1: IS H1_WK_OPEN_LT_P_S JUST A DISGUISED 'PREV WEEK DOWN' / '<4H E233' / 'REJECTION OF P'? ===")
    def rej_dn(a, i, lv, idxs):
        return any(np.isfinite(lv[i, j]) and a["hi"][i] >= lv[i, j] and a["cl"][i] < lv[i, j] for j in idxs)

    rt_specs = [
        ("H1_WK_OPEN_LT_P (ORIG)",  lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,)), "wf"),
        ("H1_FIXED_NO_P_WOPEN<MID", lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(a["p_wmid"][i]) and a["w_open"][i]<a["p_wmid"][i] and rej_dn(a,i,lv,(3,)), "wf"),
        ("H1_ONLY_REJ_P (NO GAP)",  lambda a,i,lv: rej_dn(a,i,lv,(3,)), "wf"),
        ("H1_OPP: WOPEN >= P!",     lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]>=lv[i,3] and rej_dn(a,i,lv,(3,)), "wf"),
        ("H1_WOPEN<P + <4H_E233",   lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,)), "wf"),
        ("H1_WOPEN>=P + <4H_E233",  lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]>=lv[i,3] and rej_dn(a,i,lv,(3,)), "wf"),
        ("H1_ONLY_REJ_P + <4H_E233",lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and rej_dn(a,i,lv,(3,)), "wf"),
        ("PLAC_RAND_REJ_P+<4H_E233",lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and rej_dn(a,i,lv,(3,)), "wfr"),
        ("PLAC_RAND_WOPEN<P(same)", lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(a["wf"][i,3]) and a["w_open"][i]<a["wf"][i,3] and rej_dn(a,i,lv,(3,)), "wfr"),
        ("H1_PW_RET<0 + REJ_P",     lambda a,i,lv: np.isfinite(a["p_wret"][i]) and a["p_wret"][i]<0 and rej_dn(a,i,lv,(3,)), "wf"),
        ("H1_PW_RET>=0 + REJ_P",    lambda a,i,lv: np.isfinite(a["p_wret"][i]) and a["p_wret"][i]>=0 and rej_dn(a,i,lv,(3,)), "wf"),
        ("H1_PW_RET<0 + <4H_E233",  lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and np.isfinite(a["p_wret"][i]) and a["p_wret"][i]<0 and rej_dn(a,i,lv,(3,)), "wf"),
        ("H1_PW_RET<0 + PLAC_RAND", lambda a,i,lv: np.isfinite(a["p_wret"][i]) and a["p_wret"][i]<0 and rej_dn(a,i,lv,(3,)), "wfr"),
        # Also test H1 with Liq/Vol filters
        ("H1 + VOLZ>1.0",           lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,)) and np.isfinite(a["vz"][i]) and a["vz"][i]>1.0, "wf"),
        ("H1 + SMZ>2.0",            lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,)) and np.isfinite(a["smz"][i]) and a["smz"][i]>2.0, "wf"),
        ("H1 + FR_Z>0.5",           lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,)) and np.isfinite(a["fr_z"][i]) and a["fr_z"][i]>0.5, "wf"),
        ("H1 + NO_LIQ_6R_BOS",      lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,)), "wf"),
        ("B1_FR>1.5 + <4H_E233",    lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and rej_dn(a,i,lv,(3,4,5,6)) and np.isfinite(a["fr_z"][i]) and a["fr_z"][i]>1.5, "wf"),
        ("B1_FR>1.5 + PLAC_RAND",   lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and rej_dn(a,i,lv,(3,4,5,6)) and np.isfinite(a["fr_z"][i]) and a["fr_z"][i]>1.5, "wfr"),
        ("B1_NO_FIB_FR>1.5+<4H",    lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and np.isfinite(a["fr_z"][i]) and a["fr_z"][i]>1.5, "wf"),
        ("H1 + PREV_HIGH_HALF_REV", lambda a,i,lv: np.isfinite(a["p_wcl_pos"][i]) and a["p_wcl_pos"][i]>=0.5 and rej_dn(a,i,lv,(3,)), "wf"),
        ("H1 + <4H + R1_TO_S1_6R",  lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,4)), "wf"),
    ]
    print(f"{'NAME':26s} | {'N':4s} {'WR%':4s} {'meanR':6s} {'TotR':6s} {'PF':4s} {'MDD':5s} {'R/DD':5s} {'T12':6s} {'T3':5s} {'Sh':5s} {'ov%':4s} {'NOV_R':6s} {'nPF':4s}")
    print("-" * 120)
    h1_bos = None
    for nm, fn, tk in rt_specs:
        bos = "BOS" in nm
        tp = "6R" if ("6R" in nm) else "4R"
        tr = sim_trades(assets, "short", fn, tf_key=tk, tp_mode=tp, bos_confirm=bos, fee_bps=4.0)
        m = eval_metrics(tr, all_days, di_map, t_q2, base_trades=base4, M=84)
        if not m: continue
        print(f"{nm:26s} | {m['N']:4d} {m['WR']:4.1f} {m['meanR']:+6.3f} {m['TotR']:+6.1f} {m['PF']:4.2f} {m['MDD']:5.1f} {m['RoDD']:5.2f} {m['T12']:+6.1f} {m['T3']:+5.1f} {m['Sh']:+5.2f} {m['ov_pct']:4.1f} {m['nov_r']:+6.1f} {m['nov_pf']:4.2f}")
        if nm == "H1_WOPEN<P + <4H_E233":
            h1_bos = tr

    # 2. Check BASE(48) splits by H1 Weekly Open < P vs prev_week_down vs Funding vs conf < P!
    print("\n=== RED-TEAM TEST 2: BASE(48) SPLIT BY WEEKLY REGIME FEATURES (N=1008) ===")
    for lbl, pred in [
        ("ALL BASE(48)",        lambda m: True),
        ("w_open < W_P",        lambda m: m["wopen_lt_wp"]),
        ("w_open >= W_P",       lambda m: not m["wopen_lt_wp"]),
        ("prev_week_ret < 0",   lambda m: m["pw_dn"]),
        ("prev_week_ret >= 0",  lambda m: not m["pw_dn"]),
        ("prev_close < W_MID",  lambda m: m["pw_lowhalf"]),
        ("prev_close >= W_MID", lambda m: not m["pw_lowhalf"]),
        ("conf_px < W_P",       lambda m: m["conf_lt_wp"]),
        ("conf_px >= W_P",      lambda m: not m["conf_lt_wp"]),
        ("FR_Z > 0.5 (crowd L)",lambda m: m["fr_pos"]),
        ("FR_Z <= 0.5",         lambda m: not m["fr_pos"]),
        ("FR_Z > 1.0",          lambda m: m["fr_hi"]),
        ("FR_Z <= 1.0",         lambda m: not m["fr_hi"]),
        ("OI_Z4 > 0.5 (build)", lambda m: m["oi_up"]),
        ("OI_Z4 <= 0.5",        lambda m: not m["oi_up"]),
    ]:
        sub = [t for t in base_t if pred(t[4])]
        rs = np.array([t[3] for t in sub], float)
        gw = float(rs[rs>0].sum()); gl = float(-rs[rs<=0].sum())
        t12 = float(sum(t[3] for t in sub if t[0] <= t_q2)); t3 = float(sum(t[3] for t in sub if t[0] > t_q2))
        print(f"  {lbl:22s}: N={len(rs):4d} WR={float((rs>0).mean()*100):4.1f}% meanR={rs.mean():+.3f} TotR={rs.sum():+6.1f} PF={gw/gl if gl else 0:4.2f} T12={t12:+6.1f} T3={t3:+5.1f}")

    # Welch t-tests on key splits inside BASE(48)
    print("\n=== WELCH & T3 HOLDOUT TESTS INSIDE BASE(48) ===")
    for nm, k in [("wopen_lt_wp", "wopen_lt_wp"), ("pw_dn", "pw_dn"), ("pw_lowhalf", "pw_lowhalf"), ("conf_lt_wp", "conf_lt_wp"), ("fr_pos", "fr_pos"), ("fr_hi", "fr_hi"), ("oi_up", "oi_up")]:
        a1 = np.array([t[3] for t in base_t if t[4][k]])
        a0 = np.array([t[3] for t in base_t if not t[4][k]])
        b1 = np.array([t[3] for t in base_t if t[4][k] and t[0] > t_q2])
        b0 = np.array([t[3] for t in base_t if (not t[4][k]) and t[0] > t_q2])
        tt = stats.ttest_ind(a1, a0, equal_var=False)
        mw = stats.mannwhitneyu(a1, a0)
        print(f"  {nm:12s}: dAll={a1.mean()-a0.mean():+.3f}R (t={tt.statistic:+.2f}, p={tt.pvalue:.3f}, MW={mw.pvalue:.3f}) | T3: {b1.mean():+.3f} ({len(b1)}) vs {b0.mean():+.3f} ({len(b0)})")

    # 3. Direct risk-normalized portfolio check of BEST splits inside BASE(48) + T1/T2/T3 breakdown!
    print("\n=== RISK-NORMALIZED (AVG RISK=1.00x) PORTFOLIO TESTS ON BASE(48) ===")
    for nm, fn in [
        ("FLAT 1.0x (BASE)",       lambda m: 1.0),
        ("wopen<WP 1.5x / 0.5x",   lambda m: 1.5 if m["wopen_lt_wp"] else 0.5),
        ("wopen<WP 1.25x / 0.75x", lambda m: 1.25 if m["wopen_lt_wp"] else 0.75),
        ("pw_dn 1.5x / 0.5x",      lambda m: 1.5 if m["pw_dn"] else 0.5),
        ("conf<WP 1.5x / 0.5x",    lambda m: 1.5 if m["conf_lt_wp"] else 0.5),
        ("fr_hi 1.5x / 1.0x",      lambda m: 1.5 if m["fr_hi"] else 1.0),
        ("fr_pos 1.35x / 0.75x",   lambda m: 1.35 if m["fr_pos"] else 0.75),
    ]:
        ws = np.array([fn(t[4]) for t in base_t], float)
        ws = ws / ws.mean()
        ord_t = sorted(zip(base_t, ws), key=lambda x: x[0][0])
        rs = np.array([t[3]*w for t, w in ord_t], float)
        eq = np.cumsum(rs); pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
        mdd = float(np.max(pk - eq))
        t1 = float(sum(t[3]*w for t, w in ord_t if t[0] < t_q1))
        t2 = float(sum(t[3]*w for t, w in ord_t if t_q1 <= t[0] <= t_q2))
        t3 = float(sum(t[3]*w for t, w in ord_t if t[0] > t_q2))
        dr = np.zeros(len(all_days))
        for t, w in ord_t: dr[di_map[t[0] // 86400]] += t[3]*w
        sh = float(dr.mean() / dr.std(ddof=1) * math.sqrt(365))
        print(f"  {nm:24s}: TotR={rs.sum():+6.1f} MDD={mdd:4.1f} R/DD={rs.sum()/mdd:5.2f} Sh={sh:.2f} | T1={t1:+5.1f} T2={t2:+5.1f} T3={t3:+5.1f}")

    # 4. Also check B1_WF_FR_POS_S per-week / T1/T2/T3 / 2x-cost / NOV-only stats + H1_WOPEN<P + <4H_E233!
    print("\n=== CHECKING COMB(BASE + 0.35x H1_WOPEN<P+<4H_E233) & COMB(BASE + 0.35x B1_FR>1.5) ===")
    for nm, tr_s in [
        ("H1_WOPEN<P+<4H", h1_bos),
        ("B1_FR>1.5_WF", sim_trades(assets, "short", lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and rej_dn(a,i,lv,(3,4,5,6)) and np.isfinite(a["fr_z"][i]) and a["fr_z"][i]>1.5, tf_key="wf", tp_mode="4R")),
        ("B1_FR>1.5_NO_FIB", sim_trades(assets, "short", lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and np.isfinite(a["fr_z"][i]) and a["fr_z"][i]>1.5, tf_key="wf", tp_mode="4R")),
        ("B1_FR>1.5_RAND", sim_trades(assets, "short", lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and rej_dn(a,i,lv,(3,4,5,6)) and np.isfinite(a["fr_z"][i]) and a["fr_z"][i]>1.5, tf_key="wfr", tp_mode="4R")),
    ]:
        if not tr_s: continue
        bd = np.zeros(len(all_days)); sd = np.zeros(len(all_days))
        for et, _, _, r in base4: bd[di_map[et // 86400]] += r
        for et, _, _, r in tr_s: sd[di_map[et // 86400]] += r
        # Same-budget comparison: normalize combined average daily vol vs BASE? Report raw 0.35x and vol-matched!
        cb = bd + 0.35 * sd
        c_sh = float(cb.mean() / cb.std(ddof=1) * math.sqrt(365))
        b_sh = float(bd.mean() / bd.std(ddof=1) * math.sqrt(365))
        # NOV-only Wilcoxon
        b_by_s = {}
        for et, xt, s, _ in base4: b_by_s.setdefault(s, []).append((et, xt))
        nov = [t for t in tr_s if not any(not (t[1] <= b0 or t[0] >= b1) for b0, b1 in b_by_s.get(t[2], []))]
        nd = np.zeros(len(all_days))
        for et, _, _, r in nov: nd[di_map[et // 86400]] += r
        nz = nd[nd != 0]; wp = float(stats.wilcoxon(nz).pvalue) if len(nz) > 5 else 1.0
        n_t3 = sum(t[3] for t in nov if t[0] > t_q2)
        print(f"  {nm:18s}: NOV N={len(nov):3d} Tot={sum(x[3] for x in nov):+6.1f} T3={n_t3:+5.1f} wilcP={wp:.3f} | CombSh={c_sh:.2f} (vs BASE {b_sh:.2f})")


if __name__ == "__main__":
    main()
