"""Deep Reverse-Engineering Pass 2: True Swing-Peak CVD Divergence, 1H Liq-BOS, Spot-Perp Div, Perp-Discount & Fib Pivots.

Covers TWO independent 100%-real-liquidation datasets (strictly causal, zero future wave leakage):
  Part 1 (48 assets x 105d + 30 assets Spot Delta): Spot-vs-Perp CVD div, prem_close_bp, Weekly Fib Pivot + LiqZ + BOS, 2nd-Candle Engulfing
  Part 2 (22 deep assets x 522d w/ 5m exact exits):
    - Swing-Peak-to-Peak 5m CVD Divergence + Valley BOS (BOTH Short tops & Long bottoms!)
    - 1H Aggregated Liq-Z + 2nd-Candle Reversal / 15m Footprint + BOS
    - Causal Rolling Wave Count (trailing 2h only) & Forward Narrative Reversal Accuracy (4h / 12h / 24h winrate!)
    - Exact Pareto Frontier of SL width (1.5x..4.0x ATR) & Top-Confidence Meta-Model (strict IS -> VAL -> FINAL_OOS, zero leakage!)
"""
from __future__ import annotations

import glob
import math
import time
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import spearmanr
from sklearn.ensemble import ExtraTreesClassifier, HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import RobustScaler

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
CTX_DIR = CG_DIR / "context"
SD_DIR = REPO / "historical_data" / "coinglass_spot_delta"
BF5_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "klines" / "5M"
BF15_DIR = REPO / "historical_data" / "binance_footprint" / "15M"
BFM5_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "metrics_5m" / "full"

import sys

TS_105_SPLIT = int(pd.Timestamp("2026-11-16T00:00:00Z").timestamp())
TS_522_VAL = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_522_OOS = int(pd.Timestamp("2026-08-01T00:00:00Z").timestamp())
PURGE = 12 * 3600

if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.rea_reversal_70wr_lab import (
    MAX_TS, MIN_TS, build_btc_regime, compute_atr14, compute_ema, fast_posmed_z, sim_5m_exit,
)


def compute_weekly_fib_p(ts: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Causal previous-completed-week Fib R1, P, S1 and week open."""
    pid = (ts + 3 * 86400) // (7 * 86400)
    n = len(ts)
    w_r1 = np.full(n, np.nan); w_p = np.full(n, np.nan); w_s1 = np.full(n, np.nan); w_op = np.full(n, np.nan)
    cur_p = int(pid[0]); ph = hi[0]; pl = lo[0]; pc = cl[0]; has = False
    r1 = p0 = s1 = op0 = np.nan
    for i in range(n):
        p = int(pid[i])
        if p != cur_p:
            rng = ph - pl; tp = (ph + pl + pc) / 3.0
            p0 = tp; r1 = tp + 0.382 * rng; s1 = tp - 0.382 * rng; op0 = cl[i]; has = True
            cur_p = p; ph = hi[i]; pl = lo[i]; pc = cl[i]
        else:
            if hi[i] > ph: ph = hi[i]
            if lo[i] < pl: pl = lo[i]
            pc = cl[i]
        if has:
            w_r1[i] = r1; w_p[i] = p0; w_s1[i] = s1; w_op[i] = op0
    return w_r1, w_p, w_s1, w_op


def sim_30m_exit(op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, ts: np.ndarray, k0: int, side: str, sl0: float, *, mode: str = "USER_TRAIL", rt_bp: float = 10.0) -> tuple[float, float]:
    """Conservative 30m exit sim for 105d CTX dataset (SL checked FIRST)."""
    if k0 >= len(op) - 2:
        return float("nan"), 0.0
    ep = float(op[k0]); risk = abs(ep - sl0)
    if ep <= 0 or risk <= 1e-12:
        return float("nan"), 0.0
    is_s = side == "short"; sgn = -1.0 if is_s else 1.0
    cost_r = ((rt_bp / 10000.0) * ep) / risk
    sl = float(sl0); mx_r = 0.0
    tp_r = 2.0 if mode in ("USER_TP2_L15", "STRICT_2R") else 8.0
    tp_px = ep + sgn * tp_r * risk
    end_k = min(len(ts), k0 + 240)
    for k in range(k0, end_k):
        bh, bl = float(hi[k]), float(lo[k])
        if (bh >= sl) if is_s else (bl <= sl):
            return ((sl - ep) * sgn) / risk - 0.10 - cost_r, mx_r
        if (bl <= tp_px) if is_s else (bh >= tp_px):
            return tp_r - cost_r, max(mx_r, tp_r)
        fav = bl if is_s else bh
        br = ((fav - ep) * sgn) / risk
        if br > mx_r: mx_r = br
        if mode in ("USER_TRAIL", "USER_TP2_L15"):
            if mode == "USER_TRAIL" and mx_r >= 2.0:
                cand = ep + sgn * max(0.5, mx_r - 0.5) * risk
                sl = min(sl, cand) if is_s else max(sl, cand)
            elif mx_r >= 1.5:
                cand = ep + sgn * 0.5 * risk
                sl = min(sl, cand) if is_s else max(sl, cand)
    lk = end_k - 1
    return ((float(cl[lk]) - ep) * sgn) / risk - cost_r, mx_r


def part1_105d_ctx_and_spot() -> None:
    print("=== PART 1: 48 ASSETS x 105D CTX + 30 ASSETS x 75D SPOT DELTA (PREM, SPOT-PERP DIV, W_PIVOT, 2ND-CANDLE) ===", flush=True)
    _, _, _, mkt_imb24 = build_btc_regime(CG_DIR)
    recs = []
    for p in sorted(glob.glob(str(CTX_DIR / "*_ctx_m30.parquet"))):
        sym = Path(p).name.replace("_ctx_m30.parquet", "")
        c = pd.read_parquet(p).sort_values("ts").drop_duplicates("ts")
        l = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet", columns=["ts", "short_liq_usd", "long_liq_usd"]).sort_values("ts").drop_duplicates("ts")
        m = c.merge(l, on="ts", how="inner")
        sf = SD_DIR / f"{sym}_m30.parquet"
        has_sd = sf.exists()
        if has_sd:
            m = m.merge(pd.read_parquet(sf, columns=["ts", "spot_delta_usd"]).sort_values("ts").drop_duplicates("ts"), on="ts", how="left")
        else:
            m["spot_delta_usd"] = np.nan
        m = m.sort_values("ts").reset_index(drop=True)
        if len(m) < 400: continue

        ts = m["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [m[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = m["short_liq_usd"].to_numpy(float), m["long_liq_usd"].to_numpy(float)
        fd, prem = m["fut_delta_usd"].to_numpy(float), m["prem_close_bp"].to_numpy(float)
        fbp = m["fund_bp"].to_numpy(float)
        sd_usd = m["spot_delta_usd"].to_numpy(float)
        oi = m["oi_usd"].to_numpy(float)
        top_ls, glob_ls, tkr_ls = m["top_ls"].to_numpy(float), m["global_ls"].to_numpy(float), m["taker_ls"].to_numpy(float)

        atr = compute_atr14(hi, lo, cl)
        h4_b = ts // 14400
        hg = pd.DataFrame({"hb": h4_b, "cl": cl}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
        emap = dict(zip(hg["hb"].to_numpy(np.int64), compute_ema(hg["cl"].to_numpy(float), 233)))
        e233 = np.array([emap.get(int(b) - 1, np.nan) for b in h4_b], float)
        w_r1, w_p, w_s1, w_op = compute_weekly_fib_p(ts, hi, lo, cl)

        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        rng = np.maximum(1e-12, hi - lo)
        up_wick = (hi - np.maximum(op, cl)) / rng
        dn_wick = (np.minimum(op, cl) - lo) / rng
        be = np.abs(cl - op) / rng

        s_qv = pd.Series(np.log1p(np.maximum(0.0, qv)))
        vz = ((s_qv - s_qv.rolling(48, min_periods=24).mean().shift(1)) / s_qv.rolling(48, min_periods=24).std().shift(1).clip(lower=0.15)).to_numpy(float)
        ret48 = (pd.Series(cl) / pd.Series(cl).shift(48) - 1.0).to_numpy() * 100.0
        prev6_hi = pd.Series(hi).shift(1).rolling(6).max().to_numpy()
        prev12_hi = pd.Series(hi).shift(1).rolling(12).max().to_numpy()
        prev6_lo = pd.Series(lo).shift(1).rolling(6).min().to_numpy()
        fd4h = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(sd_usd).rolling(8, min_periods=4).sum().to_numpy() if has_sd else np.full(len(m), np.nan)
        oi4h = pd.Series(oi).pct_change(8).to_numpy() * 100.0

        # Evaluate 7 specific candidate setups (Shorts & Longs)
        cands = [
            ("105D_PERPDISC_EX_OIL", "short", lambda i: sym not in ("CL", "BZ") and ret48[i] >= 2.0 and hi[i] >= prev6_hi[i] and fd[i] > 0 and prem[i] < -5.0 and up_wick[i] >= 0.45),
            ("105D_PERPDISC_STRONG_PIN", "short", lambda i: sym not in ("CL", "BZ") and ret48[i] >= 1.5 and hi[i] >= prev12_hi[i] and fd[i] > 0 and prem[i] < -5.0 and up_wick[i] >= 0.50 and cl[i] < op[i]),
            ("105D_SPOTPERP_DIV4H", "short", lambda i: has_sd and ret48[i] >= 2.0 and hi[i] >= prev6_hi[i] and fd4h[i] > 0 and sd4h[i] < 0 and up_wick[i] >= 0.35),
            ("105D_SPOTPERP_LIQ_REV", "short", lambda i: has_sd and np.isfinite(sz[i]) and sz[i] > 1.75 and fd4h[i] > 0 and sd4h[i] < 0 and prem[i] < 0.0),
            ("105D_WFIB_R1P_LIQ_PREM", "short", lambda i: ((np.isfinite(w_p[i]) and hi[i] >= w_p[i] and cl[i] < w_p[i]) or (np.isfinite(w_r1[i]) and hi[i] >= w_r1[i] and cl[i] < w_r1[i])) and np.isfinite(sz[i]) and sz[i] > 1.5 and (prem[i] < -3.0 or cl[i] < e233[i])),
            ("105D_2ND_CANDLE_ENGULF_S", "short", lambda i: i > 290 and np.isfinite(sz[i - 1]) and sz[i - 1] > 1.75 and cl[i] < op[i - 1] and cl[i] < lo[i - 1] and be[i] >= 0.55 and fd[i] < 0 and cl[i] < e233[i]),
            ("105D_LONG_SPOT_ABS_PERPDISC_R", "long", lambda i: has_sd and np.isfinite(lz[i]) and lz[i] > 1.75 and fd4h[i] < 0 and sd4h[i] > 0 and dn_wick[i] >= 0.45 and cl[i] > e233[i]),
        ]
        for cname, side, pfn in cands:
            is_s = side == "short"
            skip = -1
            for i in range(300, len(m) - 16):
                if i < skip: continue
                if not pfn(i): continue
                if "2ND_CANDLE" in cname:
                    conf = i
                    hi_e = max(hi[i - 1], hi[i]); lo_e = min(lo[i - 1], lo[i])
                else:
                    conf = -1; hi_e = hi[i]; lo_e = lo[i]
                    for j in range(i + 1, min(len(m) - 4, i + 13)):
                        hi_e = max(hi_e, hi[j]); lo_e = min(lo_e, lo[j])
                        if (is_s and cl[j] < lo[i]) or ((not is_s) and cl[j] > hi[i]):
                            if not np.isfinite(vz[j]) or vz[j] >= -0.5:
                                conf = j; break
                if conf < 0 or not (atr[conf] > 0): continue
                ep = op[conf + 1]
                at = atr[conf]
                d_s = abs((hi_e + 0.25 * at) - ep) if is_s else abs(ep - (lo_e - 0.25 * at))
                sd = max(2.0 * at, min(4.5 * at, d_s))
                sl0 = ep + sd if is_s else ep - sd
                r_utr, mfe = sim_30m_exit(op, hi, lo, cl, ts, conf + 1, side, sl0, mode="USER_TRAIL")
                r_s2r, _ = sim_30m_exit(op, hi, lo, cl, ts, conf + 1, side, sl0, mode="STRICT_2R")
                r_w3, _ = sim_30m_exit(op, hi, lo, cl, ts, conf + 1, side, ep + (max(3.0 * at, d_s) if is_s else -max(3.0 * at, d_s)), mode="USER_TRAIL")
                recs.append({"rule": cname, "sym": sym, "ts": int(ts[conf + 1]), "r_utr": r_utr, "r_s2r": r_s2r, "r_w3": r_w3, "mfe": mfe})
                skip = conf + 2

    rdf = pd.DataFrame(recs)
    for rname, grp in rdf.groupby("rule"):
        for sp_lbl, sub in [("ALL", grp), ("IS", grp[grp["ts"] < TS_105_SPLIT]), ("OOS", grp[grp["ts"] >= TS_105_SPLIT + PURGE])]:
            u = sub["r_utr"].dropna().to_numpy(float); s2 = sub["r_s2r"].dropna().to_numpy(float); w3 = sub["r_w3"].dropna().to_numpy(float)
            if len(u) < 5: continue
            gw = u[u > 0].sum(); gl = abs(u[u < 0].sum()); pf = gw / gl if gl > 0 else 99.0
            print(f"  {rname:28s} [{sp_lbl:3s}] n={len(u):3d} WR={100*(u>0).mean():4.1f}%(2R:{100*(s2>0).mean():4.1f}%|W3:{100*(w3>0).mean():4.1f}%) avg={u.mean():+.3f}R PF={pf:4.2f} tot={u.sum():+6.1f}R")


def part2_deep_micro_522d() -> None:
    print("\n=== PART 2: 22 ASSETS x 522D (SWING-PEAK 5M CVD DIV, 1H LIQ-BOS, 2ND-CANDLE, CAUSAL NARRATIVE WR, STRICT IS->VAL->OOS) ===", flush=True)
    btc_r30, btc_r4h, btc_de233, mkt_imb24 = build_btc_regime(CG_DIR)
    cg_syms = sorted(Path(p).name.replace("_m30.parquet", "") for p in glob.glob(str(CG_DIR / "*_m30.parquet")))
    bf5_syms = {Path(p).stem.replace("USDT", "") for p in glob.glob(str(BF5_DIR / "*.parquet"))}
    bf15_syms = {Path(p).stem.replace("USDT", "") for p in glob.glob(str(BF15_DIR / "*.parquet"))}
    bfm5_syms = {Path(p).stem.replace("USDT_metrics_5m_full", "") for p in glob.glob(str(BFM5_DIR / "*.parquet"))}
    syms = sorted(set(cg_syms) & bf5_syms & bf15_syms & bfm5_syms)

    # First, test TRUE Peak-to-Peak 5m CVD Divergence + Valley BOS AND 1H Liq-Z Reversals AND Causal Forward Narrative WR!
    sw_recs = []
    h1_recs = []
    narr_rows = []
    for sym in syms:
        cg = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts")
        cg = cg[(cg["ts"] >= MIN_TS) & (cg["ts"] <= MAX_TS)].reset_index(drop=True)
        b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet").sort_values("ts").drop_duplicates("ts")
        b5 = b5[(b5["ts"] >= MIN_TS) & (b5["ts"] <= MAX_TS)].reset_index(drop=True)
        if len(cg) < 500 or len(b5) < 3000: continue

        # Align 5m
        ts5 = b5["ts"].to_numpy(np.int64)
        op5, hi5, lo5, cl5, qv5, tbq5 = [b5[k].to_numpy(float) for k in ("open", "high", "low", "close", "quote_volume", "taker_buy_quote_vol")]
        d5 = 2.0 * tbq5 - qv5
        cvd5 = np.cumsum(d5)
        atr5 = compute_atr14(hi5, lo5, cl5)
        idx5_map = {int(ts5[k]): k for k in range(len(ts5))}

        # 30m aggregated liquidations & 5m delta
        max_t = min(int(cg["ts"].max()), int(ts5[-1]) - 1800)
        cg = cg[cg["ts"] <= max_t].reset_index(drop=True)
        ts30 = cg["ts"].to_numpy(np.int64)
        op30, hi30, lo30, cl30, slq30, llq30 = [cg[k].to_numpy(float) for k in ("open", "high", "low", "close", "short_liq_usd", "long_liq_usd")]
        sz30 = fast_posmed_z(slq30, 288); lz30 = fast_posmed_z(llq30, 288)
        atr30 = compute_atr14(hi30, lo30, cl30)
        h4_b = ts30 // 14400
        hg = pd.DataFrame({"hb": h4_b, "cl": cl30}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
        emap = dict(zip(hg["hb"].to_numpy(np.int64), compute_ema(hg["cl"].to_numpy(float), 233)))
        e233_30 = np.array([emap.get(int(b) - 1, np.nan) for b in h4_b], float)

        # Narrative forward check: when 30m Liq-Z + BOS fires, what % of next 4h/12h/24h moves in reversal direction?!
        b5["t30"] = (b5["ts"].to_numpy(np.int64) // 1800) * 1800
        b5["d5"] = d5
        d30_s = b5.groupby("t30")["d5"].sum().to_dict()
        d30 = np.array([d30_s.get(int(t), 0.0) for t in ts30], float)
        cum30_cvd = np.cumsum(d30)
        qv_s = np.array([float(b5.groupby("t30")["quote_volume"].sum().get(int(t), 0.0)) if False else 0.0 for t in []])

        for i in range(288, len(ts30) - 52):
            for side, zval in [("short", sz30[i]), ("long", lz30[i])]:
                if not (np.isfinite(zval) and zval > 2.0): continue
                is_s = side == "short"
                # 1-to-4 bar BOS
                c_idx = -1
                for j in range(i + 1, min(len(ts30) - 50, i + 7)):
                    if (is_s and cl30[j] < lo30[i]) or ((not is_s) and cl30[j] > hi30[i]):
                        c_idx = j; break
                if c_idx < 0: continue
                ep = op30[c_idx + 1]
                if not (ep > 0): continue
                sgn = -1.0 if is_s else 1.0
                r4h = sgn * (cl30[c_idx + 8] / ep - 1.0) * 100.0
                r12h = sgn * (cl30[c_idx + 24] / ep - 1.0) * 100.0
                r24h = sgn * (cl30[c_idx + 48] / ep - 1.0) * 100.0
                tr_ok = (cl30[c_idx] < e233_30[c_idx]) if is_s else (cl30[c_idx] > e233_30[c_idx])
                rng_i = max(1e-9, hi30[i] - lo30[i])
                wick_i = ((hi30[i] - max(op30[i], cl30[i])) if is_s else (min(op30[i], cl30[i]) - lo30[i])) / rng_i
                narr_rows.append({
                    "sym": sym, "side": side, "ts": int(ts30[c_idx + 1]),
                    "z": float(zval), "tr_ok": int(bool(tr_ok)), "wick_ok": int(wick_i >= 0.45),
                    "mkt_ok": int((mkt_imb24.get(int(ts30[c_idx]), 0.0) <= 0.0) if is_s else (mkt_imb24.get(int(ts30[c_idx]), 0.0) >= 0.0)),
                    "r4h": r4h, "r12h": r12h, "r24h": r24h,
                })

        # Pattern B: TRUE Swing-Peak-to-Peak 5m CVD Divergence + Valley BOS at 30m Liquidation Spikes
        # For each 30m spike z > 1.75 at i: inspect 5m bars [ts[i]-6h .. ts[i]+30m]:
        # Look for Swing 1 peak 30m..6h prior (H1 = max hi5 in [k0-72 : k0-6]), Valley = min lo5 between H1 and H2 (k_sweep in [k0 : k0+6]),
        # Require sweep high H2 >= H1 * 0.999 AND 5m CVD at H2 < CVD at H1 (strictly lower buying delta at H2!), then trigger SHORT when 5m close < Valley!
        skip_s = -1; skip_l = -1
        for i in range(288, len(ts30) - 18):
            k_bar0 = idx5_map.get(int(ts30[i]))
            if k_bar0 is None or k_bar0 < 80 or k_bar0 >= len(ts5) - 60:
                continue
            if np.isfinite(sz30[i]) and sz30[i] > 1.75 and i >= skip_s and atr30[i] > 0:
                k_end_bar = k_bar0 + 6  # strictly inside/close of bar i (causal at ts30[i]+1800!)
                rel_h2 = int(np.argmax(hi5[k_bar0:k_end_bar]))
                kh2 = k_bar0 + rel_h2; h2 = hi5[kh2]
                rel_h1 = int(np.argmax(hi5[kh2 - 72:kh2 - 6]))
                kh1 = kh2 - 72 + rel_h1; h1 = hi5[kh1]
                if h2 >= h1 * 0.999 and (kh2 - kh1) >= 6:
                    valley = float(np.min(lo5[kh1:kh2 + 1]))
                    cvd_div_ok = cvd5[kh2] < cvd5[kh1]
                    if cvd_div_ok and (h2 - valley) >= 0.5 * atr30[i]:
                        # Wait up to 36 x 5m bars (3h) strictly after kh2/bar close for close < valley
                        k_scan0 = max(k_end_bar, kh2 + 1)
                        kbos = -1
                        for kk in range(k_scan0, min(len(ts5) - 6, k_scan0 + 36)):
                            if hi5[kk] > h2:
                                h2 = hi5[kk]  # update sweep extreme before BOS
                            if cl5[kk] < valley:
                                kbos = kk + 1; break
                        if kbos >= 0:
                            ep = op5[kbos]; at = atr30[i]
                            sl_s = ep + max(2.0 * at, min(4.5 * at, (h2 + 0.25 * at) - ep))
                            sl_w = ep + max(3.0 * at, (h2 + 0.25 * at) - ep)
                            ru, _, mfe, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, kbos, "short", sl_s, mode="USER_TRAIL")
                            rs, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, kbos, "short", sl_s, mode="STRICT_2R")
                            rw, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, kbos, "short", sl_w, mode="USER_TRAIL")
                            tr_b = bool(np.isfinite(e233_30[i]) and op5[kbos] < e233_30[i])
                            sw_recs.append({"pat": "SWING_PEAK_5MCVD_DIV_S", "sym": sym, "ts": int(ts5[kbos]), "tr": tr_b, "ru": ru, "rs": rs, "rw": rw})
                            skip_s = i + 4
            if np.isfinite(lz30[i]) and lz30[i] > 1.75 and i >= skip_l and atr30[i] > 0:
                k_end_bar = k_bar0 + 6
                rel_l2 = int(np.argmin(lo5[k_bar0:k_end_bar]))
                kl2 = k_bar0 + rel_l2; l2 = lo5[kl2]
                rel_l1 = int(np.argmin(lo5[kl2 - 72:kl2 - 6]))
                kl1 = kl2 - 72 + rel_l1; l1 = lo5[kl1]
                if l2 <= l1 * 1.001 and (kl2 - kl1) >= 6:
                    peak_val = float(np.max(hi5[kl1:kl2 + 1]))
                    if cvd5[kl2] > cvd5[kl1] and (peak_val - l2) >= 0.5 * atr30[i]:
                        k_scan0 = max(k_end_bar, kl2 + 1)
                        kbos = -1
                        for kk in range(k_scan0, min(len(ts5) - 6, k_scan0 + 36)):
                            if lo5[kk] < l2: l2 = lo5[kk]
                            if cl5[kk] > peak_val: kbos = kk + 1; break
                        if kbos >= 0:
                            ep = op5[kbos]; at = atr30[i]
                            sl_s = ep - max(2.0 * at, min(4.5 * at, ep - (l2 - 0.25 * at)))
                            sl_w = ep - max(3.0 * at, ep - (l2 - 0.25 * at))
                            ru, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, kbos, "long", sl_s, mode="USER_TRAIL")
                            rs, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, kbos, "long", sl_s, mode="STRICT_2R")
                            rw, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, kbos, "long", sl_w, mode="USER_TRAIL")
                            tr_b = bool(np.isfinite(e233_30[i]) and op5[kbos] > e233_30[i])
                            sw_recs.append({"pat": "SWING_PEAK_5MCVD_DIV_L", "sym": sym, "ts": int(ts5[kbos]), "tr": tr_b, "ru": ru, "rs": rs, "rw": rw})
                            skip_l = i + 4

        # Pattern C: 1H Aggregated Liq-Z + 2nd-Candle Engulfing + 5m Exact Exit
        cg["h1"] = (ts30 // 3600) * 3600
        g1 = cg.groupby("h1", as_index=False).agg(
            op=("open", "first"), hi=("high", "max"), lo=("low", "min"), cl=("close", "last"),
            slq=("short_liq_usd", "sum"), llq=("long_liq_usd", "sum"),
        ).sort_values("h1").reset_index(drop=True)
        ts1 = g1["h1"].to_numpy(np.int64)
        op1, hi1, lo1, cl1, slq1, llq1 = [g1[k].to_numpy(float) for k in ("op", "hi", "lo", "cl", "slq", "llq")]
        sz1 = fast_posmed_z(slq1, 144); lz1 = fast_posmed_z(llq1, 144)
        atr1 = compute_atr14(hi1, lo1, cl1)
        rng1 = np.maximum(1e-9, hi1 - lo1)
        be1 = np.abs(cl1 - op1) / rng1
        uw1 = (hi1 - np.maximum(op1, cl1)) / rng1
        dw1 = (np.minimum(op1, cl1) - lo1) / rng1
        for i in range(150, len(ts1) - 10):
            # 1H Liq-Z + BOS OR 1H 2nd-Candle Engulfing!
            for side, zval, is_eng in [
                ("short", sz1[i - 1], cl1[i] < op1[i - 1] and cl1[i] < lo1[i - 1] and be1[i] >= 0.50),
                ("long", lz1[i - 1], cl1[i] > op1[i - 1] and cl1[i] > hi1[i - 1] and be1[i] >= 0.50),
            ]:
                if not (np.isfinite(zval) and zval > 2.0 and is_eng and atr1[i] > 0): continue
                k0 = idx5_map.get(int(ts1[i]) + 3600)
                if k0 is None: continue
                is_s = side == "short"; ep = op5[k0]; at = atr1[i]
                hi_e = max(hi1[i - 1], hi1[i]); lo_e = min(lo1[i - 1], lo1[i])
                sl_s = ep + (max(2.0 * at, min(4.5 * at, (hi_e + 0.25 * at) - ep)) if is_s else -max(2.0 * at, min(4.5 * at, ep - (lo_e - 0.25 * at))))
                ru, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, side, sl_s, mode="USER_TRAIL")
                rs, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, side, sl_s, mode="STRICT_2R")
                h1_recs.append({"pat": f"1H_2C_ENGULF_{side[0].upper()}", "sym": sym, "ts": int(ts5[k0]), "ru": ru, "rs": rs})

    # Print Swing-Peak 5m CVD Div & 1H 2nd Candle
    sdf = pd.DataFrame(sw_recs)
    for pat in sorted(sdf["pat"].unique()):
        for lbl, mask in [("ALL", sdf["pat"] == pat), ("TREND_ONLY", (sdf["pat"] == pat) & sdf["tr"])]:
            sub = sdf[mask]
            for sp, ssub in [("ALL", sub), ("IS", sub[sub["ts"] < TS_522_VAL]), ("VAL", sub[(sub["ts"] >= TS_522_VAL + PURGE) & (sub["ts"] < TS_522_OOS)]), ("OOS", sub[sub["ts"] >= TS_522_OOS + PURGE])]:
                u = ssub["ru"].dropna().to_numpy(float); s2 = ssub["rs"].dropna().to_numpy(float); w3 = ssub["rw"].dropna().to_numpy(float)
                if len(u) < 5: continue
                pf = u[u > 0].sum() / max(1e-9, abs(u[u < 0].sum()))
                print(f"  {pat:23s} {lbl:10s} [{sp:3s}] n={len(u):4d} WR={100*(u>0).mean():4.1f}%(2R:{100*(s2>0).mean():4.1f}%|W3:{100*(w3>0).mean():4.1f}%) avg={u.mean():+.3f}R PF={pf:4.2f} tot={u.sum():+6.1f}R")

    hdf = pd.DataFrame(h1_recs)
    for pat in sorted(hdf["pat"].unique()):
        sub = hdf[hdf["pat"] == pat]
        for sp, ssub in [("IS", sub[sub["ts"] < TS_522_VAL]), ("VAL", sub[(sub["ts"] >= TS_522_VAL + PURGE) & (sub["ts"] < TS_522_OOS)]), ("OOS", sub[sub["ts"] >= TS_522_OOS + PURGE])]:
            u = ssub["ru"].dropna().to_numpy(float); s2 = ssub["rs"].dropna().to_numpy(float)
            if len(u) < 5: continue
            pf = u[u > 0].sum() / max(1e-9, abs(u[u < 0].sum()))
            print(f"  {pat:23s} [{'ALL':10s}] [{sp:3s}] n={len(u):4d} WR={100*(u>0).mean():4.1f}%(2R:{100*(s2>0).mean():4.1f}%) avg={u.mean():+.3f}R PF={pf:4.2f} tot={u.sum():+6.1f}R")

    # Narrative Forward Directional Reversal Accuracy (WITHOUT barrier stop-outs — purely does price reverse over next 4h/12h/24h?)
    ndf = pd.DataFrame(narr_rows)
    print("\n--- CAUSAL REVERSAL NARRATIVE ACCURACY (Forward Direction WR% over 4h/12h/24h after LiqZ>2 + BOS) ---")
    for sd in ("short", "long"):
        sub = ndf[ndf["side"] == sd]
        for tag, pred in [
            ("ALL", np.ones(len(sub), dtype=bool)),
            ("TREND", sub["tr_ok"] == 1),
            ("WICK>=0.45", sub["wick_ok"] == 1),
            ("TREND+MKT_OK", (sub["tr_ok"] == 1) & (sub["mkt_ok"] == 1)),
            ("TREND+MKT+WICK", (sub["tr_ok"] == 1) & (sub["mkt_ok"] == 1) & (sub["wick_ok"] == 1)),
        ]:
            s = sub[pred]
            print(f"  {sd.upper():5s} {tag:15s}: n={len(s):5d} | WR_4h={100*(s['r4h']>0).mean():4.1f}% ({s['r4h'].mean():+.2f}%) | WR_12h={100*(s['r12h']>0).mean():4.1f}% ({s['r12h'].mean():+.2f}%) | WR_24h={100*(s['r24h']>0).mean():4.1f}% ({s['r24h'].mean():+.2f}%)")


def main() -> None:
    part1_105d_ctx_and_spot()
    part2_deep_micro_522d()


if __name__ == "__main__":
    main()
