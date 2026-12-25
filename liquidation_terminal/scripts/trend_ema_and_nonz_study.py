#!/usr/bin/env python3
"""Head-to-Head Study:
  Part 1: Trend Filter & Stretch Geometry (4H EMA233 vs 1H EMA233 vs 4H EMA89 vs
          1H EMA89 vs 30M EMA233 vs D1 EMA55 vs Dual/Hybrid stretch caps).
  Part 2: Non-Z-Score Liquidation & Microstructure Triggers (Liq/Vol, Liq/OI,
          Hawkes, SweepHigh20/48/96, BB Upper, Delta-Flip, CUSUM, and Hybrid).
  Part 3: Pure ZERO-Z-Score SweepHigh48 + BOS exact 1m scan on DELTA11 (zero
          selection bias from q360_panel.parquet!).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import time
import warnings

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from historical_data.paths import BINANCE_DIR, TERMINAL_DUMP_DIR, terminal_dump_path  # noqa: E402
from liquidation_terminal.scripts import quant_360_round2_audit as r2  # noqa: E402
from liquidation_terminal.scripts import z2_delta_mtf_backtest as bt  # noqa: E402

BAR_SEC = 1800
ART_DIR = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d")
CACHE_PATH = ART_DIR / "scratch" / "q360_panel.parquet"
REP_JSON = ROOT / "liquidation_terminal" / "reports" / "trend_ema_and_nonz_2026-12-19.json"
OUT_PNG = ART_DIR / "trend_ema_and_nonz_study.png"
DELTA11 = sorted(bt.DELTA_11)
TRAIN_END = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp())
VAL_END = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())


def _ema(arr: np.ndarray, span: int) -> np.ndarray:
    return pd.Series(arr, dtype=np.float64).ewm(span=span, adjust=False).mean().to_numpy(np.float64)


def _resample_ema_causal(ts30: np.ndarray, c30: np.ndarray, h30: np.ndarray, l30: np.ndarray, tf_sec: int, span: int):
    """Strictly causal closed-HTF EMA & own-TF ATR mapped onto 30m bars (uses last CLOSED HTF bar)."""
    g = pd.DataFrame({"ts": ts30, "h": h30, "l": l30, "c": c30})
    g["b"] = (g["ts"] // tf_sec) * tf_sec
    ht = g.groupby("b", sort=True).agg(h=("h", "max"), l=("l", "min"), c=("c", "last")).reset_index()
    hc = ht["c"].to_numpy(np.float64)
    hh = ht["h"].to_numpy(np.float64)
    hl = ht["l"].to_numpy(np.float64)
    hb = ht["b"].to_numpy(np.int64) + tf_sec  # close timestamp!
    he = _ema(hc, span)
    he_prev = np.roll(he, 1); he_prev[0] = he[0]
    slope = (he - he_prev) / np.maximum(hc, 1e-9)
    tr = np.maximum(hh - hl, np.maximum(np.abs(hh - np.roll(hc, 1)), np.abs(hl - np.roll(hc, 1))))
    tr[0] = hh[0] - hl[0]
    ha = pd.Series(tr).rolling(14, min_periods=1).mean().to_numpy(np.float64)
    # Map strictly closed HTF bar (close_ts <= ts30_bar_close)
    idx = np.searchsorted(hb, ts30 + BAR_SEC, side="right") - 1
    ok = idx >= 0
    ic = np.maximum(0, idx)
    out_e = np.where(ok, he[ic], np.nan)
    out_s = np.where(ok, slope[ic], np.nan)
    out_a = np.where(ok, ha[ic], np.nan)
    return out_e, out_s, out_a


def _enrich_panel(df: pd.DataFrame) -> pd.DataFrame:
    t0 = time.time()
    parts = []
    for sym, grp in df.groupby("sym", sort=False):
        p = terminal_dump_path(sym, "30M", TERMINAL_DUMP_DIR)
        d = pd.read_parquet(p, columns=[
            "ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd",
            "atr14", "ema89", "ema233", "h4_ema233", "oi_usd", "delta", "bv", "sv",
        ]).sort_values("ts").reset_index(drop=True)
        ts = d["ts"].to_numpy(np.int64)
        op = d["open"].to_numpy(np.float64)
        hi = d["high"].to_numpy(np.float64)
        lo = d["low"].to_numpy(np.float64)
        cl = d["close"].to_numpy(np.float64)
        qv = np.maximum(d["qvol"].to_numpy(np.float64), 1.0)
        sl = np.nan_to_num(d["short_liq_usd"].to_numpy(np.float64), nan=0.0)
        oi = np.nan_to_num(d["oi_usd"].to_numpy(np.float64), nan=0.0)
        atr = np.maximum(d["atr14"].to_numpy(np.float64), 1e-12)
        e30_89 = d["ema89"].to_numpy(np.float64)
        e30_233 = d["ema233"].to_numpy(np.float64)

        # Causal multi-TF EMAs
        e1h_233, s1h_233, a1h = _resample_ema_causal(ts, cl, hi, lo, 3600, 233)
        e1h_89,  s1h_89,  _   = _resample_ema_causal(ts, cl, hi, lo, 3600, 89)
        e4h_233, s4h_233, a4h = _resample_ema_causal(ts, cl, hi, lo, 14400, 233)
        e4h_89,  s4h_89,  _   = _resample_ema_causal(ts, cl, hi, lo, 14400, 89)
        ed1_55,  sd1_55,  ad1 = _resample_ema_causal(ts, cl, hi, lo, 86400, 55)

        # Non-Z-score forced-flow / price-action metrics (strictly causal on closed bar i!)
        liq_vol_bps = (sl / qv) * 1e4
        liq_vol_p90 = pd.Series(liq_vol_bps).shift(1).rolling(288, min_periods=48).quantile(0.90).to_numpy()
        liq_vol_p95 = pd.Series(liq_vol_bps).shift(1).rolling(288, min_periods=48).quantile(0.95).to_numpy()
        liq_oi_bps = np.where(oi > 0, (sl / np.maximum(oi, 1.0)) * 1e4, np.nan)
        liq_oi_p90 = pd.Series(liq_oi_bps).shift(1).rolling(288, min_periods=48).quantile(0.90).to_numpy()

        # Sweep prior N-bar high (strictly shifted by 1!)
        hs = pd.Series(hi)
        swp_h20 = (hi > hs.shift(1).rolling(20, min_periods=10).max().to_numpy()).astype(np.int8)
        swp_h48 = (hi > hs.shift(1).rolling(48, min_periods=24).max().to_numpy()).astype(np.int8)
        swp_h96 = (hi > hs.shift(1).rolling(96, min_periods=48).max().to_numpy()).astype(np.int8)

        # Bollinger Band Z-score (20) on close & high wick
        cs = pd.Series(cl)
        bm = cs.rolling(20, min_periods=10).mean().to_numpy()
        bsd = np.maximum(cs.rolling(20, min_periods=10).std().to_numpy(), 1e-12)
        bb_hi_z = (hi - bm) / bsd
        bb_cl_z = (cl - bm) / bsd

        # CUSUM upside shock (causal 20-bar cumulative positive log-return / ATR)
        lr = np.log(np.maximum(cl, 1e-9))
        ret1 = np.zeros_like(lr); ret1[1:] = np.diff(lr)
        sig = np.maximum(pd.Series(ret1).shift(1).rolling(48, min_periods=24).std().to_numpy(), 1e-5)
        cusum_up = np.zeros(len(cl), np.float64)
        k_c = 0.5
        acc = 0.0
        for i in range(1, len(cl)):
            z1 = ret1[i] / sig[i] if math.isfinite(sig[i]) else 0.0
            acc = max(0.0, acc + z1 - k_c)
            cusum_up[i] = acc
            if acc > 6.0:
                acc = 0.0

        # Exact timestamp lookup for spike_ts AND confirm_ts (-BAR_SEC)
        g = grp.copy()
        pi = np.clip(np.searchsorted(ts, g["spike_ts"].to_numpy(np.int64)), 0, len(ts) - 1)
        pc = np.clip(np.searchsorted(ts, g["confirm_ts"].to_numpy(np.int64) - BAR_SEC), 0, len(ts) - 1)
        cc = cl[pc]
        ac = atr[pc]

        def _feat(e_arr, s_arr, oa_arr, tag):
            ev = e_arr[pc]
            g[f"below_{tag}"] = (cc < ev).astype(np.int8)
            g[f"slope_{tag}_dn"] = (s_arr[pc] < 0).astype(np.int8)
            g[f"d_{tag}_atr30"] = (ev - cc) / ac
            g[f"d_{tag}_pct"] = (ev - cc) / np.maximum(cc, 1e-9) * 100.0
            g[f"d_{tag}_ownatr"] = (ev - cc) / np.maximum(oa_arr[pc], 1e-12)

        _feat(e4h_233, s4h_233, a4h, "h4e233")
        _feat(e4h_89,  s4h_89,  a4h, "h4e89")
        _feat(e1h_233, s1h_233, a1h, "h1e233")
        _feat(e1h_89,  s1h_89,  a1h, "h1e89")
        _feat(ed1_55,  sd1_55,  ad1, "d1e55")
        g["below_m30e233"] = (cc < e30_233[pc]).astype(np.int8)
        g["d_m30e233_atr30"] = (e30_233[pc] - cc) / ac
        g["below_m30e89"] = (cc < e30_89[pc]).astype(np.int8)

        # Attach non-Z spike metrics
        g["liq_vol_bps"] = liq_vol_bps[pi]
        g["lv_gt_p90"] = (liq_vol_bps[pi] >= np.nan_to_num(liq_vol_p90[pi], nan=1e9)).astype(np.int8)
        g["lv_gt_p95"] = (liq_vol_bps[pi] >= np.nan_to_num(liq_vol_p95[pi], nan=1e9)).astype(np.int8)
        g["liq_oi_bps"] = liq_oi_bps[pi]
        g["lo_gt_p90"] = (np.nan_to_num(liq_oi_bps[pi], nan=-1.0) >= np.nan_to_num(liq_oi_p90[pi], nan=1e9)).astype(np.int8)
        g["swp_h20"] = swp_h20[pi]
        g["swp_h48"] = swp_h48[pi]
        g["swp_h96"] = swp_h96[pi]
        g["bb_hi_z"] = bb_hi_z[pi]
        g["bb_cl_z"] = bb_cl_z[pi]
        g["cusum_up"] = cusum_up[pi]
        g["delta_flip"] = ((grp["delta_n"].to_numpy() < -0.05) & (grp["delta_n_cfm"].to_numpy() > 0.05)).astype(np.int8)
        parts.append(g)
    res = pd.concat(parts, ignore_index=True)
    print(f"Enriched {len(res)} SHORT rows in {time.time()-t0:.1f}s")
    return res


def _run_pure_zero_z_sweep_d11() -> dict:
    """Part 3: ZERO Z-score required! Pure SweepHigh48 + VolZ>=1.0 + BOS (+optional 1H/4H EMA & Liq/Vol) on DELTA11 with exact 1m replay."""
    t0 = time.time()
    all_rows = []
    for sym in DELTA11:
        d = pd.read_parquet(terminal_dump_path(sym, "30M", TERMINAL_DUMP_DIR),
                            columns=["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "atr14", "atr_pct", "vol_z", "vol_comp", "oi_usd"]).sort_values("ts").reset_index(drop=True)
        m1 = pd.read_parquet(BINANCE_DIR / f"{sym}_1m.parquet", columns=["ts", "open", "high", "low", "close"]).sort_values("ts")
        m1_ts = m1["ts"].to_numpy(np.int64)
        m1_o = m1["open"].to_numpy(np.float64)
        m1_h = m1["high"].to_numpy(np.float64)
        m1_l = m1["low"].to_numpy(np.float64)
        m1_c = m1["close"].to_numpy(np.float64)

        ts = d["ts"].to_numpy(np.int64)
        hi = d["high"].to_numpy(np.float64)
        lo = d["low"].to_numpy(np.float64)
        cl = d["close"].to_numpy(np.float64)
        qv = np.maximum(d["qvol"].to_numpy(np.float64), 1.0)
        sl = np.nan_to_num(d["short_liq_usd"].to_numpy(np.float64), nan=0.0)
        oi = np.nan_to_num(d["oi_usd"].to_numpy(np.float64), nan=0.0)
        atr = d["atr14"].to_numpy(np.float64)
        atrp = d["atr_pct"].to_numpy(np.float64)
        vz = np.nan_to_num(d["vol_z"].to_numpy(np.float64), nan=0.0)
        vc = np.nan_to_num(d["vol_comp"].to_numpy(np.float64), nan=1.0)
        oi_c1 = pd.Series(np.where(oi > 0, oi, np.nan)).pct_change(1).fillna(0.0).to_numpy() * 100.0
        lv_bps = (sl / qv) * 1e4
        lo_bps = np.where(oi > 0, (sl / np.maximum(oi, 1.0)) * 1e4, 0.0)
        lv_p90 = pd.Series(lv_bps).shift(1).rolling(288, min_periods=48).quantile(0.90).fillna(1e9).to_numpy()

        # Hawkes intensity (NO Z-score!)
        lt = pd.Series(np.log1p(np.maximum(0.0, sl)))
        hk = (lt.ewm(span=3, adjust=False).mean() / lt.ewm(span=24, adjust=False).mean().clip(lower=1e-6)).fillna(1.0).to_numpy()

        e1h233, _, _ = _resample_ema_causal(ts, cl, hi, lo, 3600, 233)
        e4h233, _, _ = _resample_ema_causal(ts, cl, hi, lo, 14400, 233)
        hs = pd.Series(hi)
        swp48 = hi > hs.shift(1).rolling(48, min_periods=24).max().to_numpy()
        # UTC Day VWAP
        days = ts // 86400
        tp = (hi + lo + cl) / 3.0
        vw = np.zeros_like(cl)
        chg = np.flatnonzero(np.diff(days, prepend=-1))
        for s_i, e_i in zip(chg, np.append(chg[1:], len(ts))):
            cw = np.cumsum(qv[s_i:e_i])
            vw[s_i:e_i] = np.cumsum(qv[s_i:e_i] * tp[s_i:e_i]) / cw

        mk_bp = bt.MAKER_RT_BPS.get(sym, 2.0 if sym in bt.METALS_SET else 4.0)
        is_metal = int(sym in bt.METALS_SET)

        # Candidate bar: SweepHigh48 AND VolZ >= 1.0 AND close > DayVWAP (NO Z-SCORE!)
        idxs = np.flatnonzero(swp48 & (vz >= 1.0) & (cl > vw) & (oi_c1 > -0.35))
        last_ex = 0
        for i in idxs:
            if i < 100 or not math.isfinite(e1h233[i]):
                continue
            spk_lo = float(lo[i])
            cfm_j = -1
            for step in range(1, 13):
                j = i + step
                if j >= len(ts) or int(ts[j]) - int(ts[j - 1]) != BAR_SEC:
                    break
                if cl[j] < spk_lo:
                    cfm_j = j
                    break
            if cfm_j < 0:
                continue
            cts = int(ts[cfm_j]) + BAR_SEC
            if cts <= last_ex:
                continue
            if not (math.isfinite(atrp[cfm_j]) and atrp[cfm_j] <= bt.MAX_ATR_PCT):
                continue
            entry = float(cl[cfm_j]); ai = float(atr[cfm_j])
            risk = 2.25 * ai
            if risk <= 1e-9:
                continue
            cm = (mk_bp / 1e4) / max(risk / entry, 1e-6)
            if cm > bt.MAX_COST_SL_RATIO:
                continue
            # Fast 1m STEP3 (5.0R) replay — matches z2_delta_mtf_backtest exactly!
            k0 = int(np.searchsorted(m1_ts, cts, side="left"))
            if k0 >= len(m1_ts) - 10:
                continue
            k1 = min(len(m1_ts), k0 + 7200)
            sl_px = entry + risk
            tp_px = entry - 5.0 * risk
            sh1 = np.flatnonzero(m1_h[k0:k1] >= sl_px)
            th1 = np.flatnonzero(m1_l[k0:k1] <= tp_px)
            # Check +1.25R lock (sudo TP) -> 0.35R lock, +2.0R -> 0.35R, +3.0R -> 1.5R
            r_val = float((entry - m1_c[k1 - 1]) / risk)
            ex_ts = int(m1_ts[k1 - 1]) + 60
            cur_sl = sl_px; phase = 0
            hs_arr = m1_h[k0:k1]; ls_arr = m1_l[k0:k1]; os_arr = m1_o[k0:k1]; ts_arr = m1_ts[k0:k1]
            # Vectorized phase checks in chunks for speed
            t125 = entry - 1.25 * risk; t20 = entry - 2.0 * risk; t30 = entry - 3.0 * risk
            s0 = int(sh1[0]) if len(sh1) else 10**9
            p1 = np.flatnonzero(ls_arr <= t125); p1i = int(p1[0]) if len(p1) else 10**9
            if s0 <= p1i and s0 < 10**9:
                r_val = -1.0; ex_ts = int(ts_arr[s0]) + 60
            elif p1i < 10**9:
                # Reached +1.25R -> lock +0.35R (matches STEP3!)
                lock1 = entry - 0.35 * risk
                p3 = np.flatnonzero(ls_arr[p1i:] <= t30); p3i = (p1i + int(p3[0])) if len(p3) else 10**9
                sh_l = np.flatnonzero(hs_arr[p1i:] >= lock1); sli = (p1i + int(sh_l[0])) if len(sh_l) else 10**9
                if sli <= p3i and sli < 10**9:
                    r_val = 0.35; ex_ts = int(ts_arr[sli]) + 60
                elif p3i < 10**9:
                    lock3 = entry - 1.5 * risk
                    t5i = int(th1[0]) if len(th1) else 10**9
                    sh_3 = np.flatnonzero(hs_arr[p3i:] >= lock3); s3i = (p3i + int(sh_3[0])) if len(sh_3) else 10**9
                    if s3i <= t5i and s3i < 10**9:
                        r_val = 1.5; ex_ts = int(ts_arr[s3i]) + 60
                    elif t5i < 10**9:
                        r_val = 5.0; ex_ts = int(ts_arr[t5i]) + 60
            all_rows.append({
                "sym": sym, "is_metal": is_metal, "confirm_ts": cts, "exit_ts": ex_ts,
                "r_step3": r_val - cm, "vol_comp": float(vc[i]),
                "b_h1e233": int(cl[cfm_j] < e1h233[cfm_j]),
                "b_h4e233": int(cl[cfm_j] < e4h233[cfm_j]),
                "lv_p90": int(lv_bps[i] >= lv_p90[i]),
                "lv_gt10": int(lv_bps[i] >= 10.0),
                "lo_gt2": int(lo_bps[i] >= 2.0),
                "hk_ge11": int(hk[i] >= 1.10),
                "hk_ge12": int(hk[i] >= 1.20),
                "year": datetime.fromtimestamp(cts, tz=timezone.utc).year,
            })
            last_ex = ex_ts
    sdf = pd.DataFrame(all_rows)
    print(f"\n=== [PART 3] PURE ZERO-Z SWEEPHIGH48 + BOS (DELTA11 exact 1m replay, {time.time()-t0:.1f}s, N={len(sdf)}) ===")
    out3 = {}
    for lbl, m in [
        ("Z0_SWP48_All", np.ones(len(sdf), bool)),
        ("Z0_SWP48_1H_E233", sdf["b_h1e233"] == 1),
        ("Z0_SWP48_4H_E233", sdf["b_h4e233"] == 1),
        ("Z0_SWP48_1H+4H", (sdf["b_h1e233"] == 1) & (sdf["b_h4e233"] == 1)),
        ("Z0_SWP48_1H+LV_P90", (sdf["b_h1e233"] == 1) & (sdf["lv_p90"] == 1)),
        ("Z0_SWP48_1H+LV>=10bp", (sdf["b_h1e233"] == 1) & (sdf["lv_gt10"] == 1)),
        ("Z0_SWP48_1H+LO>=2bp", (sdf["b_h1e233"] == 1) & (sdf["lo_gt2"] == 1)),
        ("Z0_SWP48_1H+HK>=1.1", (sdf["b_h1e233"] == 1) & (sdf["hk_ge11"] == 1)),
        ("Z0_SWP48_1H+HK>=1.2", (sdf["b_h1e233"] == 1) & (sdf["hk_ge12"] == 1)),
        ("Z0_SWP48_1H+VC<=0.85", (sdf["b_h1e233"] == 1) & (sdf["vol_comp"] <= 0.85)),
        ("Z0_SWP48_4H+LV_P90", (sdf["b_h4e233"] == 1) & (sdf["lv_p90"] == 1)),
        ("Z0_SWP48_4H+HK>=1.1", (sdf["b_h4e233"] == 1) & (sdf["hk_ge11"] == 1)),
        ("Z0_SWP48_4H+VC<=0.85", (sdf["b_h4e233"] == 1) & (sdf["vol_comp"] <= 0.85)),
    ]:
        sub = sdf[m]
        st = r2._stats(sub["r_step3"].to_numpy(), 5.26, 13)
        dc = r2._cap_portfolio(sub, 2, 1, 1)
        sd = r2._stats(dc["r_step3"].to_numpy(), 5.26, 13)
        yp = sum(1 for _, g in sub.groupby("year") if g["r_step3"].sum() > 0)
        yt = sub["year"].nunique()
        out3[lbl] = {"d11_raw": st, "d11_cap": sd, "yr_pos": f"{yp}/{yt}"}
        print(f"  {lbl:22s} | N={st['n']:4d} PF={st['pf']:.3f} {st['net_r']:+7.1f}R DD={st['dd']:5.1f} Cal={st['cal']:4.2f} t={st['t']:+.2f} {yp}/{yt}y | Cap={sd['net_r']:+6.1f}R(PF {sd['pf']:.2f}, DD {sd['dd']:4.1f}, Cal {sd['cal']:4.2f}, t={sd['t']:+.2f})")
    return out3


def main():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    df = pd.read_parquet(CACHE_PATH)
    sh = df[df["side"] == "short"].copy()
    sh = _enrich_panel(sh)
    sh["split"] = np.where(sh["confirm_ts"] < TRAIN_END, "IS", np.where(sh["confirm_ts"] < VAL_END, "VAL", "OOS"))

    # Common base (NO EMA filter, NO d_e233 cap!)
    com = (sh["spk_above_vwap"] == 1) & (sh["mv1h_atr"] <= 1.5) & (sh["cfm_vwz"] >= -2.25) & (sh["opp_trap"] == 0) & (sh["vol_z"] >= 1.0) & (sh["oi_chg1"] > -0.35)
    z13 = com & (sh["z_pm288"] > 1.3)

    print("\n=== [PART 1] TREND EMA & STRETCH GEOMETRY HEAD-TO-HEAD (Z>1.3, V>=1.0, OI>-0.35%, ALL33 + D11c) ===")
    p1_defs = [
        ("T0_4H_E233_dATR<=30 (LIVE)",  z13 & (sh["below_h4e233"] == 1) & (sh["d_h4e233_atr30"].abs() <= 30)),
        ("T1_4H_E233_dATR<=50",         z13 & (sh["below_h4e233"] == 1) & (sh["d_h4e233_atr30"].abs() <= 50)),
        ("T2_4H_E233_NO_CAP",           z13 & (sh["below_h4e233"] == 1)),
        ("T3_4H_E233_dPct<=15%",        z13 & (sh["below_h4e233"] == 1) & (sh["d_h4e233_pct"].abs() <= 15)),
        ("T4_4H_E233_d4H_ATR<=12",      z13 & (sh["below_h4e233"] == 1) & (sh["d_h4e233_ownatr"].abs() <= 12)),
        ("T5_4H_E233_d4H_ATR<=18",      z13 & (sh["below_h4e233"] == 1) & (sh["d_h4e233_ownatr"].abs() <= 18)),
        ("T6_4H_E89_NO_CAP",            z13 & (sh["below_h4e89"] == 1)),
        ("T7_4H_E89_dATR<=30",          z13 & (sh["below_h4e89"] == 1) & (sh["d_h4e89_atr30"].abs() <= 30)),
        ("T8_1H_E233_NO_CAP",           z13 & (sh["below_h1e233"] == 1)),
        ("T9_1H_E233_dATR<=30",         z13 & (sh["below_h1e233"] == 1) & (sh["d_h1e233_atr30"].abs() <= 30)),
        ("T10_1H_E233_dATR<=20",        z13 & (sh["below_h1e233"] == 1) & (sh["d_h1e233_atr30"].abs() <= 20)),
        ("T11_1H_E233_d1H_ATR<=10",     z13 & (sh["below_h1e233"] == 1) & (sh["d_h1e233_ownatr"].abs() <= 10)),
        ("T12_1H_E89_NO_CAP",           z13 & (sh["below_h1e89"] == 1)),
        ("T13_30M_E233_NO_CAP",         z13 & (sh["below_m30e233"] == 1)),
        ("T14_D1_E55_NO_CAP",           z13 & (sh["below_d1e55"] == 1)),
        ("T15_DUAL_4H&1H_E233",         z13 & (sh["below_h4e233"] == 1) & (sh["below_h1e233"] == 1)),
        ("T16_DUAL_4H&1H_d1H<=15",      z13 & (sh["below_h4e233"] == 1) & (sh["below_h1e233"] == 1) & (sh["d_h1e233_atr30"].abs() <= 15)),
        ("T17_DUAL_4H&1H_d1H<=10",      z13 & (sh["below_h4e233"] == 1) & (sh["below_h1e233"] == 1) & (sh["d_h1e233_atr30"].abs() <= 10)),
        ("T18_OR_4H_or_1H_E233",        z13 & ((sh["below_h4e233"] == 1) | (sh["below_h1e233"] == 1))),
        ("T19_4H_SlopeDn+1H_E233",      z13 & (sh["slope_h4e233_dn"] == 1) & (sh["below_h1e233"] == 1)),
        ("T20_RESCUE_4H|SlopeDn+1H<=15",z13 & (sh["below_h4e233"] == 1) & ((sh["d_h4e233_atr30"].abs() <= 30) | ((sh["below_h1e233"] == 1) & (sh["slope_h4e233_dn"] == 1) & (sh["d_h1e233_atr30"].abs() <= 15)))),
    ]
    print(f"  {'Trend Rule':28s} | {'N':>5s} {'PF':>5s} {'NetR':>8s} {'DD':>5s} {'Cal':>4s} {'t':>5s} {'Y+':>3s} | {'D11c_R':>6s} {'D_PF':>5s} {'D_DD':>5s} {'D_Cal':>4s} {'D_t':>5s} | {'IS/OOS':>14s}")
    p1_out = {}
    for lbl, m in p1_defs:
        no = r2._non_overlap(sh[m])
        sa = r2._stats(no["r_step3"].to_numpy(), 5.26, 21)
        si = r2._stats(no[no["split"] == "IS"]["r_step3"].to_numpy(), 2.33, 21)
        so = r2._stats(no[no["split"] == "OOS"]["r_step3"].to_numpy(), 1.92, 21)
        dc = r2._cap_portfolio(no[no["in_d11"] == 1], 2, 1, 1)
        sd = r2._stats(dc["r_step3"].to_numpy(), 5.26, 21)
        yp = int(sum(1 for _, g in no.groupby("year") if g["r_step3"].sum() > 0))
        yt = int(no["year"].nunique())
        p1_out[lbl] = {"all33": sa, "d11_cap": sd, "is": si, "oos": so, "yr_pos": f"{yp}/{yt}"}
        print(f"  {lbl:28s} | {sa['n']:5d} {sa['pf']:5.3f} {sa['net_r']:+8.1f} {sa['dd']:5.1f} {sa['cal']:4.2f} {sa['t']:+5.2f} {yp}/{yt} | {sd['net_r']:+6.1f} {sd['pf']:5.3f} {sd['dd']:5.1f} {sd['cal']:4.2f} {sd['t']:+5.2f} | {si['net_r']:+5.0f}/{so['net_r']:+5.0f}R")

    print("\n=== [PART 2] NON-Z-SCORE TRIGGERS (on DUAL 4H&1H E233 vs 1H E233, zero Z threshold!) ===")
    base_d = com & (sh["below_h4e233"] == 1) & (sh["below_h1e233"] == 1) & (sh["d_h1e233_atr30"].abs() <= 15)
    base_1h = com & (sh["below_h1e233"] == 1)
    p2_defs = [
        ("NZ0_Z13_Dual_d1H<=15 (ref)",  base_d & (sh["z_pm288"] > 1.3)),
        ("NZ1_LiqVol>=P90 (no Z)",      base_d & (sh["lv_gt_p90"] == 1)),
        ("NZ2_LiqVol>=P95 (no Z)",      base_d & (sh["lv_gt_p95"] == 1)),
        ("NZ3_LiqOI>=P90 (no Z)",       base_d & (sh["lo_gt_p90"] == 1)),
        ("NZ4_SweepH20 (no Z)",         base_d & (sh["swp_h20"] == 1)),
        ("NZ5_SweepH48 (no Z)",         base_d & (sh["swp_h48"] == 1)),
        ("NZ6_SweepH96 (no Z)",         base_d & (sh["swp_h96"] == 1)),
        ("NZ7_BB_Hi>=2.0 (no Z)",       base_d & (sh["bb_hi_z"] >= 2.0)),
        ("NZ8_CUSUM>=3.0 (no Z)",       base_d & (sh["cusum_up"] >= 3.0)),
        ("NZ9_Hawkes>=1.15 (no Z)",     base_d & (sh["hawkes_r"] >= 1.15)),
        ("NZ10_Hawkes>=1.25 (no Z)",    base_d & (sh["hawkes_r"] >= 1.25)),
        ("NZ11_DeltaFlip (no Z)",       base_d & (sh["delta_flip"] == 1)),
        ("NZ12_LiqVolP90+HK>=1.1",      base_d & (sh["lv_gt_p90"] == 1) & (sh["hawkes_r"] >= 1.10)),
        ("NZ13_SweepH48+LiqVolP90",     base_d & (sh["swp_h48"] == 1) & (sh["lv_gt_p90"] == 1)),
        ("NZ14_SweepH48+HK>=1.1",       base_d & (sh["swp_h48"] == 1) & (sh["hawkes_r"] >= 1.10)),
        ("NZ15_Z13+HK>=1.1+Dual",       base_d & (sh["z_pm288"] > 1.3) & (sh["hawkes_r"] >= 1.10)),
        ("NZ16_Z13+VC<=0.85+Dual",      base_d & (sh["z_pm288"] > 1.3) & (sh["vol_comp"] <= 0.85)),
        ("NZ17_1H_ONLY+HK>=1.2",        base_1h & (sh["hawkes_r"] >= 1.20)),
        ("NZ18_1H_ONLY+SweepH48+HK1.1", base_1h & (sh["swp_h48"] == 1) & (sh["hawkes_r"] >= 1.10)),
        ("NZ19_1H_ONLY+Z13+HK1.1",      base_1h & (sh["z_pm288"] > 1.3) & (sh["hawkes_r"] >= 1.10)),
    ]
    print(f"  {'Trigger':28s} | {'N':>5s} {'PF':>5s} {'NetR':>8s} {'DD':>5s} {'Cal':>4s} {'t':>5s} {'TkR':>7s} {'Y+':>3s} | {'D11c_R':>6s} {'D_PF':>5s} {'D_DD':>5s} {'D_Cal':>4s}")
    p2_out = {}
    for lbl, m in p2_defs:
        no = r2._non_overlap(sh[m])
        sa = r2._stats(no["r_step3"].to_numpy(), 5.26, 20)
        st = r2._stats(no["r_step3_tk"].to_numpy(), 5.26, 20)
        dc = r2._cap_portfolio(no[no["in_d11"] == 1], 2, 1, 1)
        sd = r2._stats(dc["r_step3"].to_numpy(), 5.26, 20)
        yp = int(sum(1 for _, g in no.groupby("year") if g["r_step3"].sum() > 0))
        yt = int(no["year"].nunique())
        p2_out[lbl] = {"all33": sa, "taker": st, "d11_cap": sd, "yr_pos": f"{yp}/{yt}"}
        print(f"  {lbl:28s} | {sa['n']:5d} {sa['pf']:5.3f} {sa['net_r']:+8.1f} {sa['dd']:5.1f} {sa['cal']:4.2f} {sa['t']:+5.2f} {st['net_r']:+7.1f} {yp}/{yt} | {sd['net_r']:+6.1f} {sd['pf']:5.3f} {sd['dd']:5.1f} {sd['cal']:4.2f}")

    # Part 3: Pure ZERO-Z exact 1m scan on DELTA11!
    p3_out = _run_pure_zero_z_sweep_d11()

    REP_JSON.parent.mkdir(parents=True, exist_ok=True)
    REP_JSON.write_text(json.dumps({"part1_trend_ema": p1_out, "part2_nonz_triggers": p2_out, "part3_pure_zero_z_d11": p3_out}, indent=2), encoding="utf-8")
    print(f"\nSaved JSON: {REP_JSON}")

    # Crisp 2x2 chart
    plt.rcParams.update({"figure.facecolor": "#0b0f19", "axes.facecolor": "#111827", "axes.edgecolor": "#374151",
                         "text.color": "#e5e7eb", "axes.labelcolor": "#d1d5db", "xtick.color": "#9ca3af",
                         "ytick.color": "#9ca3af", "grid.color": "#1f2937", "font.size": 8.5})
    fig, axes = plt.subplots(2, 2, figsize=(14, 10))
    fig.suptitle("Trend EMA (4H vs 1H vs Dual) & Non-Z-Score Liquidation Triggers (2021–2026)", fontsize=13, fontweight="bold", y=0.98)

    ax = axes[0, 0]
    k1 = ["T0_4H_E233_dATR<=30 (LIVE)", "T2_4H_E233_NO_CAP", "T3_4H_E233_dPct<=15%", "T6_4H_E89_NO_CAP",
          "T8_1H_E233_NO_CAP", "T9_1H_E233_dATR<=30", "T12_1H_E89_NO_CAP", "T14_D1_E55_NO_CAP",
          "T15_DUAL_4H&1H_E233", "T16_DUAL_4H&1H_d1H<=15", "T20_RESCUE_4H|SlopeDn+1H<=15"]
    y = np.arange(len(k1))
    ax.barh(y - 0.18, [p1_out[k]["all33"]["net_r"] for k in k1], 0.35, color="#10b981", label="ALL33 Net R")
    ax.barh(y + 0.18, [p1_out[k]["all33"]["dd"] for k in k1], 0.35, color="#f43f5e", alpha=0.85, label="ALL33 Max DD")
    ax.set_yticks(y); ax.set_yticklabels([k[:24] for k in k1], fontsize=7.5); ax.invert_yaxis()
    ax.set_title("1. Trend EMA Comparison: Return vs Drawdown (ALL33)")
    ax.legend(fontsize=7); ax.grid(True, axis="x", alpha=0.4)

    ax = axes[0, 1]
    cals = [p1_out[k]["all33"]["cal"] for k in k1]
    dcals = [p1_out[k]["d11_cap"]["cal"] for k in k1]
    ax.barh(y - 0.18, cals, 0.35, color="#38bdf8", label="ALL33 Calmar")
    ax.barh(y + 0.18, dcals, 0.35, color="#f59e0b", label="DELTA11 2C+1M Calmar")
    ax.set_yticks(y); ax.set_yticklabels([k[:24] for k in k1], fontsize=7.5); ax.invert_yaxis()
    ax.set_title("2. Trend EMA Calmar Ratio (Higher = Better Funded Account)")
    ax.legend(fontsize=7); ax.grid(True, axis="x", alpha=0.4)

    ax = axes[1, 0]
    k2 = ["NZ0_Z13_Dual_d1H<=15 (ref)", "NZ1_LiqVol>=P90 (no Z)", "NZ3_LiqOI>=P90 (no Z)", "NZ5_SweepH48 (no Z)",
          "NZ7_BB_Hi>=2.0 (no Z)", "NZ9_Hawkes>=1.15 (no Z)", "NZ10_Hawkes>=1.25 (no Z)", "NZ12_LiqVolP90+HK>=1.1",
          "NZ14_SweepH48+HK>=1.1", "NZ15_Z13+HK>=1.1+Dual", "NZ16_Z13+VC<=0.85+Dual"]
    y2 = np.arange(len(k2))
    ax.barh(y2 - 0.18, [p2_out[k]["all33"]["pf"] for k in k2], 0.35, color="#22d3ee", label="ALL33 PF")
    ax.barh(y2 + 0.18, [p2_out[k]["d11_cap"]["pf"] for k in k2], 0.35, color="#a78bfa", label="D11 2C+1M PF")
    ax.axvline(1.0, color="#9ca3af", lw=0.8, ls="--")
    ax.set_yticks(y2); ax.set_yticklabels([k[:24] for k in k2], fontsize=7.5); ax.invert_yaxis()
    ax.set_xlim(0.95, 1.55)
    ax.set_title("3. Non-Z-Score Tools Profit Factor (Dual 4H+1H E233)")
    ax.legend(fontsize=7); ax.grid(True, axis="x", alpha=0.4)

    ax = axes[1, 1]
    k3 = list(p3_out.keys())
    y3 = np.arange(len(k3))
    ax.barh(y3, [p3_out[k]["d11_cap"]["net_r"] for k in k3], color=["#10b981" if p3_out[k]["d11_cap"]["net_r"] > 0 else "#f43f5e" for k in k3])
    ax.axvline(0, color="#9ca3af", lw=0.8)
    ax.set_yticks(y3); ax.set_yticklabels([k[:22] for k in k3], fontsize=7.5); ax.invert_yaxis()
    ax.set_title("4. PURE ZERO-Z SweepHigh48 + BOS (DELTA11 2C+1M Net R)")
    ax.grid(True, axis="x", alpha=0.4)

    fig.tight_layout(rect=[0, 0, 1, 0.96])
    fig.savefig(OUT_PNG, dpi=140)
    plt.close(fig)
    print(f"Saved PNG: {OUT_PNG}")


if __name__ == "__main__":
    main()
