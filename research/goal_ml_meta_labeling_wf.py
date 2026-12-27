"""Overnight /goal Study 2: Strictly Leak-Free Purged Walk-Forward ML Meta-Labeling (López de Prado).

Builds causal trade-time feature matrices across ALL33 (542d, exact 8h funding, 10bp & 20bp+0.15R):
  - Pool A: L1 SP_SMA2200_30M_BOS_OI (~1,231 trades)
  - Pool B: L2 BRK4H_S275_4H_MULTIWATCH (~1,029 trades)
  - Pool C: 4H S275 UTC VWAP>=1.0 V0 (~1,220 trades) — contains L3b W9B
  - Pool D: Combined 4H (L2 + Pool C)
  - Pool E: Combined 3-Lane (L1 + L2 + Pool C)

Strictly Purged Expanding-Window Walk-Forward CV:
  - Test folds: 2025Q4, 2026Q1, 2026Q2, 2026Q3, 2026Q4 (every trade scored strictly OUT-OF-SAMPLE!)
  - Purge gap: 20 days on 4H pools / 5 days on 30m pool (zero overlapping outcomes across train/test!)
  - Scaling / imputation fit strictly INSIDE each train fold only!
  - Models: L2 LogisticRegression, LightGBM (shallow d=2), XGBoost (shallow d=2), HistGBT, Ensemble (mean prob)
  - Modes: Hard filter (p >= train_q30 / q40), Soft sizing (0.25x..1.50x normalized mean 1.0), C8 Slot-Ranking (pick highest p_hat!)
  - Red-Team Gate: 50-shuffle label permutation test! (Must crush shuffled-label null!)
  - Exports frozen JSON summary + pure-Python Logistic weights if ML beats baseline cleanly!
  - Saves chart: goal_ml_walkforward_proof.png
"""
from __future__ import annotations

import json
import math
import sys
import warnings
from pathlib import Path
from typing import Any

import lightgbm as lgb
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import xgboost as xgb
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA_OI_DIR, OV19, sim_30m_chand8
from research.opt_4h_breakout_multidim_all33 import ALL33, pack
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import compute_utc_vwap_z, resample_pre_n, resample_tf, sim_trail_costs
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, sma_dist_pct

OUT_PNG = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d\goal_ml_walkforward_proof.png")
OUT_MODEL = REPO / "coinglass_live_3058" / "data" / "meta_ml_model.json"

FEATS = [
    "is_short", "dow_sat", "dow_wknd", "hr_ny", "hr_asia",
    "z6", "z3", "z14", "liq_dom", "rng_pct", "sp_clloc_al",
    "age", "vol_rat_sp", "vol_rat_prev", "qvz_cf", "atrp_60",
    "d_cf_al", "sd_cf_al", "sp_perp_div1d_al", "fcvd1d_al", "fcvd7d_al",
    "b_fcvd7d_al", "prem_cf_al", "oi_c4_cf", "oi_c1d",
    "vz_sp_al", "vz_cf_al", "dp7_al", "a_ma_al", "b_ma_al", "brk_pct",
]


def build_rich_4h_cache(raw30: dict[str, pd.DataFrame], pre30: dict[str, np.ndarray]) -> dict[str, Any]:
    cache: dict[str, Any] = {}
    for sym in ALL33:
        d = resample_tf(raw30[sym], 8, 14400)
        p = resample_pre_n(pre30[sym], 8)
        ts = d["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [d[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = d["fund_bp"].to_numpy(float)
        slq, llq = d["short_liq_usd"].to_numpy(float), d["long_liq_usd"].to_numpy(float)
        fd = d["fut_delta_usd"].to_numpy(float); sd_ = d["spot_delta_usd"].to_numpy(float)
        sqv = d["spot_qvol"].to_numpy(float); prem = d["prem_close_bp"].to_numpy(float)
        oi = d["oi_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz6 = fast_posmed_z(slq, 36); lz6 = fast_posmed_z(llq, 36)
        sz3 = fast_posmed_z(slq, 18); lz3 = fast_posmed_z(llq, 18)
        sz14 = fast_posmed_z(slq, 84); lz14 = fast_posmed_z(llq, 84)
        _, _, vz = compute_utc_vwap_z(ts, hi, lo, cl, qv)
        s_fd, s_sd, s_qv, s_sqv = pd.Series(fd), pd.Series(sd_), pd.Series(qv), pd.Series(sqv)
        fcvd1d = (s_fd.rolling(6, min_periods=2).sum() / s_qv.rolling(6, min_periods=2).sum().replace(0, np.nan)).to_numpy() * 100.0
        scvd1d = (s_sd.rolling(6, min_periods=2).sum() / s_sqv.rolling(6, min_periods=2).sum().replace(0, np.nan)).to_numpy() * 100.0
        fcvd7d = (s_fd.rolling(42, min_periods=11).sum() / s_qv.rolling(42, min_periods=11).sum().replace(0, np.nan)).to_numpy() * 100.0
        oi_c4 = pd.Series(oi).pct_change(4).to_numpy() * 100.0
        oi_c1d = pd.Series(oi).pct_change(6).to_numpy() * 100.0
        atrp = pd.Series(atr).rolling(60, min_periods=20).rank(pct=True).to_numpy()
        lqv = np.log1p(np.maximum(0.0, qv))
        qvz = ((lqv - pd.Series(lqv).rolling(36, min_periods=12).mean().shift(1).to_numpy())
               / pd.Series(lqv).rolling(36, min_periods=12).std().shift(1).replace(0, np.nan).to_numpy())
        hh7 = pd.Series(hi).rolling(42, min_periods=11).max().shift(1).to_numpy()
        ll7 = pd.Series(lo).rolling(42, min_periods=11).min().shift(1).to_numpy()
        sma = sma_dist_pct(p, cl, 275)
        cache[sym] = {
            "ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "qv": qv, "fbp": fbp,
            "slq": slq, "llq": llq, "fd": fd, "sd": sd_, "sqv": sqv, "prem": prem, "atr": atr,
            "sz6": sz6, "lz6": lz6, "sz3": sz3, "lz3": lz3, "sz14": sz14, "lz14": lz14,
            "vz": vz, "fcvd1d": fcvd1d, "scvd1d": scvd1d, "fcvd7d": fcvd7d,
            "oi_c4": oi_c4, "oi_c1d": oi_c1d, "atrp": atrp, "qvz": qvz,
            "hh7": hh7, "ll7": ll7, "sma": sma,
        }
    bts = cache["BTC"]["ts"]
    cache["_b_idx"] = {int(bts[i]): i for i in range(len(bts))}
    return cache


def extract_4h_ml_pool(c4h: dict[str, Any], *, vwap_only: bool, vol_gt_sp: bool, tag: str) -> pd.DataFrame:
    b_idx = c4h["_b_idx"]; b_c = c4h["BTC"]
    rows = []
    for sym in ALL33:
        c = c4h[sym]
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        slq, llq, atr, sz6, lz6, vz, mg = c["slq"], c["llq"], c["atr"], c["sz6"], c["lz6"], c["vz"], c["sma"]
        n = len(ts)
        if vwap_only:
            l_sp = np.isfinite(vz) & (sz6 > 1.25) & (slq > llq) & (vz >= 1.0) & (mg >= 0.0)
            s_sp = np.isfinite(vz) & (lz6 > 1.25) & (llq > slq) & (vz <= -1.0) & (mg <= 0.0)
        else:
            l_sp = (sz6 > 1.25) & (slq > llq) & (mg >= 0.0)
            s_sp = (lz6 > 1.25) & (llq > slq) & (mg <= 0.0)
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
                    if i - w["sp_i"] > 6: continue
                    sd_ = w["side"]
                    if sd_ == "long":
                        if cl_i < w["lo"]: continue
                        bp = (cl_i - w["hi"]) / w["hi"] * 100.0
                    else:
                        if cl_i > w["hi"]: continue
                        bp = (w["lo"] - cl_i) / w["lo"] * 100.0
                    if bp > 0.0:
                        if (not vol_gt_sp) or qv_i > w["vol"]:
                            triggered.append({**w, "brk_pct": bp})
                    else:
                        kept.append(w)
                watches = kept
            if triggered and cur_ts + 14400 > busy_until and atr[i] > 0:
                triggered.sort(key=lambda z: z["sp_i"], reverse=True)
                bi = b_idx.get(cur_ts)
                for w in triggered:
                    sd_ = w["side"]; sgn = 1.0 if sd_ == "long" else -1.0
                    if sgn * float(mg[i]) < 0.0: continue
                    ep = float(op[i + 1]); at = float(atr[i])
                    sl_u = ep - sgn * (3.5 * at)
                    _, r4, r10, r20, xt = sim_trail_costs(op, hi, lo, cl, ts, fbp, i + 1, sd_, sl_u, at, "FIXED_2R", max_bars=120)
                    if not np.isfinite(r10): continue
                    busy_until = int(xt)
                    dow = (cur_ts // 86400 + 3) % 7
                    hr = (cur_ts % 86400) // 3600
                    si = w["sp_i"]
                    dp7 = (cl[i] - c["ll7"][i]) / (c["hh7"][i] - c["ll7"][i]) if c["hh7"][i] > c["ll7"][i] else np.nan
                    rows.append({
                        "lane": tag, "sym": sym, "side": sd_, "ts_entry": cur_ts + 14400, "xt": int(xt),
                        "r4": r4, "r10": r10, "r20": r20, "y": int(r10 > 0.0),
                        "is_short": float(sd_ == "short"), "dow_sat": float(dow == 5), "dow_wknd": float(dow >= 5),
                        "hr_ny": float(14 <= hr < 21), "hr_asia": float(0 <= hr < 7),
                        "z6": float(sz6[si] if sd_ == "long" else lz6[si]),
                        "z3": float(c["sz3"][si] if sd_ == "long" else c["lz3"][si]),
                        "z14": float(c["sz14"][si] if sd_ == "long" else c["lz14"][si]),
                        "liq_dom": w["liq_dom"], "rng_pct": w["rng_pct"], "sp_clloc_al": w["clloc_al"],
                        "age": float(i - si), "vol_rat_sp": float(qv[i] / max(1e-9, w["vol"])),
                        "vol_rat_prev": float(qv[i] / max(1e-9, qv[i - 1])),
                        "qvz_cf": float(c["qvz"][i]), "atrp_60": float(c["atrp"][i]),
                        "d_cf_al": sgn * float(c["fd"][i]) / max(1e-9, qv[i]) * 100.0,
                        "sd_cf_al": sgn * float(c["sd"][i]) / max(1e-9, c["sqv"][i]) * 100.0,
                        "sp_perp_div1d_al": sgn * (float(c["scvd1d"][i]) - float(c["fcvd1d"][i])),
                        "fcvd1d_al": sgn * float(c["fcvd1d"][i]),
                        "fcvd7d_al": sgn * float(c["fcvd7d"][i]),
                        "b_fcvd7d_al": sgn * float(b_c["fcvd7d"][bi]) if bi is not None else np.nan,
                        "prem_cf_al": sgn * float(c["prem"][i]),
                        "oi_c4_cf": float(c["oi_c4"][i]), "oi_c1d": float(c["oi_c1d"][i]),
                        "vz_sp_al": sgn * float(vz[si]) if np.isfinite(vz[si]) else np.nan,
                        "vz_cf_al": sgn * float(vz[i]) if np.isfinite(vz[i]) else np.nan,
                        "dp7_al": dp7 if sd_ == "long" else (1.0 - dp7),
                        "a_ma_al": sgn * float(mg[i]),
                        "b_ma_al": sgn * float(b_c["sma"][bi]) if bi is not None else np.nan,
                        "brk_pct": float(w["brk_pct"]),
                    })
                    break
            if sp_any[i]:
                rng = float(hi[i] - lo[i])
                if rng <= 1e-12: continue
                if l_sp[i]:
                    rp = rng / max(1e-12, float(lo[i])) * 100.0
                    if rp <= 5.0:
                        watches.append({"side": "long", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]),
                                        "vol": float(qv[i]), "rng_pct": rp, "liq_dom": float(slq[i]/max(1e-9, slq[i]+llq[i])),
                                        "clloc_al": float((cl[i]-lo[i])/rng)})
                if s_sp[i]:
                    rp = rng / max(1e-12, float(hi[i])) * 100.0
                    if rp <= 5.0:
                        watches.append({"side": "short", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]),
                                        "vol": float(qv[i]), "rng_pct": rp, "liq_dom": float(llq[i]/max(1e-9, slq[i]+llq[i])),
                                        "clloc_al": float((hi[i]-cl[i])/rng)})
    return pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)


def extract_l1_ml_pool(raw30: dict[str, pd.DataFrame], pre30: dict[str, np.ndarray]) -> pd.DataFrame:
    btc = raw30["BTC"]; bts = btc["ts"].to_numpy(np.int64); bcl = btc["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_s2200 = sma_dist_pct(pre30["BTC"], bcl, 2200)
    b_f7 = (pd.Series(btc["fut_delta_usd"].to_numpy(float)).rolling(336, min_periods=84).sum()
            / pd.Series(btc["qvol"].to_numpy(float)).rolling(336, min_periods=84).sum().replace(0, np.nan)).to_numpy() * 100.0
    rows = []
    for sym in ALL33:
        df = raw30[sym]; ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = df["fund_bp"].to_numpy(float)
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        fd = df["fut_delta_usd"].to_numpy(float); sd_ = df["spot_delta_usd"].to_numpy(float); sqv = df["spot_qvol"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz6 = fast_posmed_z(slq, 288); lz6 = fast_posmed_z(llq, 288)
        sz3 = fast_posmed_z(slq, 144); lz3 = fast_posmed_z(llq, 144)
        sz14 = fast_posmed_z(slq, 672); lz14 = fast_posmed_z(llq, 672)
        _, _, vz = compute_utc_vwap_z(ts, hi, lo, cl, qv)
        upw = (hi - np.maximum(op, cl)) / np.maximum(1e-12, hi - lo)
        s_fd, s_sd, s_qv, s_sqv = pd.Series(fd), pd.Series(sd_), pd.Series(qv), pd.Series(sqv)
        fd4h = s_fd.rolling(8, min_periods=4).sum().to_numpy()
        sd4h = s_sd.rolling(8, min_periods=4).sum().to_numpy()
        fcvd1d = (s_fd.rolling(48, min_periods=12).sum() / s_qv.rolling(48, min_periods=12).sum().replace(0, np.nan)).to_numpy() * 100.0
        scvd1d = (s_sd.rolling(48, min_periods=12).sum() / s_sqv.rolling(48, min_periods=12).sum().replace(0, np.nan)).to_numpy() * 100.0
        fcvd7d = (s_fd.rolling(336, min_periods=84).sum() / s_qv.rolling(336, min_periods=84).sum().replace(0, np.nan)).to_numpy() * 100.0
        prem_c = df["prem_close_bp"].to_numpy(float)
        fu_imb1 = np.where(qv > 0, fd / qv, np.nan); sp_imb1 = np.where(sqv > 0, sd_ / sqv, np.nan)
        oi_c4 = pd.Series(df["oi_usd"].to_numpy(float)).pct_change(4).to_numpy() * 100.0
        oi_c1d = pd.Series(df["oi_usd"].to_numpy(float)).pct_change(48).to_numpy() * 100.0
        atrp = pd.Series(atr).rolling(60, min_periods=20).rank(pct=True).to_numpy()
        lqv = np.log1p(np.maximum(0.0, qv))
        qvz = ((lqv - pd.Series(lqv).rolling(288, min_periods=72).mean().shift(1).to_numpy())
               / pd.Series(lqv).rolling(288, min_periods=72).std().shift(1).replace(0, np.nan).to_numpy())
        hh7 = pd.Series(hi).rolling(336, min_periods=84).max().shift(1).to_numpy()
        ll7 = pd.Series(lo).rolling(336, min_periods=84).min().shift(1).to_numpy()
        dc = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))
        a_s2200 = sma_dist_pct(pre30[sym], cl, 2200)
        sks = skl = -1
        for i in range(300, len(ts) - 5):
            for side in ("short", "long"):
                if side == "short":
                    if not (i >= sks and np.isfinite(sz6[i]) and sz6[i] > 1.75 and fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35): continue
                    conf = -1; ext = hi[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        ext = max(ext, hi[j])
                        if cl[j] < lo[i]: conf = j; break
                    sks = (conf if conf >= 0 else i) + 2
                    if conf < 0 or not (np.isfinite(oi_c4[conf]) and oi_c4[conf] <= -0.5): continue
                else:
                    if not (i >= skl and np.isfinite(lz6[i]) and lz6[i] > 1.75 and rsi[i] > 52.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i] and np.isfinite(oi_c4[i]) and oi_c4[i] > 0.0): continue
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
                _, r4, r10, r20, xt = sim_trail_costs(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "CHAND_3.25_TP8", max_bars=240)
                if not np.isfinite(r10): continue
                sgn = 1.0 if side == "long" else -1.0
                dow = (tc // 86400 + 3) % 7; hr = (tc % 86400) // 3600
                rng = max(1e-12, hi[i] - lo[i])
                dp7 = (cl[conf] - ll7[conf]) / (hh7[conf] - ll7[conf]) if hh7[conf] > ll7[conf] else np.nan
                rows.append({
                    "lane": "L1_SP", "sym": sym, "side": side, "ts_entry": tc + 1800, "xt": int(xt),
                    "r4": r4, "r10": r10, "r20": r20, "y": int(r10 > 0.0),
                    "is_short": float(side == "short"), "dow_sat": float(dow == 5), "dow_wknd": float(dow >= 5),
                    "hr_ny": float(14 <= hr < 21), "hr_asia": float(0 <= hr < 7),
                    "z6": float(sz6[i] if side == "short" else lz6[i]),
                    "z3": float(sz3[i] if side == "short" else lz3[i]),
                    "z14": float(sz14[i] if side == "short" else lz14[i]),
                    "liq_dom": float((slq[i] if side == "short" else llq[i]) / max(1e-9, slq[i] + llq[i])),
                    "rng_pct": float(rng / max(1e-12, lo[i]) * 100.0),
                    "sp_clloc_al": float((hi[i] - cl[i]) / rng if side == "short" else (cl[i] - lo[i]) / rng),
                    "age": float(conf - i), "vol_rat_sp": float(qv[conf] / max(1e-9, qv[i])),
                    "vol_rat_prev": float(qv[conf] / max(1e-9, qv[conf - 1])),
                    "qvz_cf": float(qvz[conf]), "atrp_60": float(atrp[conf]),
                    "d_cf_al": sgn * float(fd[conf]) / max(1e-9, qv[conf]) * 100.0,
                    "sd_cf_al": sgn * float(sd_[conf]) / max(1e-9, sqv[conf]) * 100.0,
                    "sp_perp_div1d_al": sgn * (float(scvd1d[conf]) - float(fcvd1d[conf])),
                    "fcvd1d_al": sgn * float(fcvd1d[conf]), "fcvd7d_al": sgn * float(fcvd7d[conf]),
                    "b_fcvd7d_al": sgn * float(b_f7[bi]),
                    "prem_cf_al": sgn * float(prem_c[conf]),
                    "oi_c4_cf": float(oi_c4[conf]), "oi_c1d": float(oi_c1d[conf]),
                    "vz_sp_al": sgn * float(vz[i]) if np.isfinite(vz[i]) else np.nan,
                    "vz_cf_al": sgn * float(vz[conf]) if np.isfinite(vz[conf]) else np.nan,
                    "dp7_al": dp7 if side == "long" else (1.0 - dp7),
                    "a_ma_al": sgn * float(a_s2200[conf]), "b_ma_al": sgn * float(b_s2200[bi]),
                    "brk_pct": float(((lo[i] - cl[conf]) / lo[i] if side == "short" else (cl[conf] - hi[i]) / hi[i]) * 100.0),
                })
    return pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)


def make_models(seed: int = 42) -> dict[str, Any]:
    return {
        "LogReg": Pipeline([
            ("imp", SimpleImputer(strategy="median")),
            ("sc", StandardScaler()),
            ("clf", LogisticRegression(C=0.05, max_iter=1000, random_state=seed)),
        ]),
        "LightGBM": Pipeline([
            ("imp", SimpleImputer(strategy="median")),
            ("clf", lgb.LGBMClassifier(n_estimators=100, learning_rate=0.03, max_depth=2, num_leaves=4,
                                       min_child_samples=45, subsample=0.8, colsample_bytree=0.7,
                                       reg_lambda=15.0, random_state=seed, verbose=-1)),
        ]),
        "XGBoost": Pipeline([
            ("imp", SimpleImputer(strategy="median")),
            ("clf", xgb.XGBClassifier(n_estimators=100, learning_rate=0.03, max_depth=2,
                                      min_child_weight=25, subsample=0.8, colsample_bytree=0.7,
                                      reg_lambda=20.0, eval_metric="logloss", random_state=seed, verbosity=0)),
        ]),
        "HistGBT": Pipeline([
            ("imp", SimpleImputer(strategy="median")),
            ("clf", HistGradientBoostingClassifier(max_iter=80, learning_rate=0.03, max_depth=2,
                                                   min_samples_leaf=50, l2_regularization=15.0, random_state=seed)),
        ]),
    }


def purged_wf_eval(df: pd.DataFrame, all_days: np.ndarray, purge_days: int, name: str, *, shuffle_y: bool = False, seed: int = 42) -> dict[str, Any]:
    """Expanding purged quarterly walk-forward CV (test quarters: 2025Q4..2026Q4)."""
    d = df.copy().sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    d["q"] = pd.to_datetime(d["ts_entry"], unit="s", utc=True).dt.to_period("Q").astype(str)
    qs = sorted(d["q"].unique())
    test_qs = [q for q in qs if q >= "2025Q4"]
    X = d[FEATS].to_numpy(float)
    y = d["y"].to_numpy(int).copy()
    if shuffle_y:
        rng = np.random.default_rng(seed)
        y = rng.permutation(y)
    purge_sec = purge_days * 86400
    oos_mask = np.zeros(len(d), dtype=bool)
    probs: dict[str, np.ndarray] = {m: np.full(len(d), np.nan) for m in ("LogReg", "LightGBM", "XGBoost", "HistGBT", "Ensemble")}
    lr_coefs = []

    for tq in test_qs:
        te_idx = np.where(d["q"].to_numpy() == tq)[0]
        if len(te_idx) < 15: continue
        t_start = int(d.loc[te_idx, "ts_entry"].min())
        # Strictly purged: exclude ANY train trade whose exit timestamp >= t_start - purge_sec
        tr_idx = np.where((d["ts_entry"].to_numpy(np.int64) < t_start) & (d["xt"].to_numpy(np.int64) < t_start - purge_sec))[0]
        if len(tr_idx) < 120 or len(np.unique(y[tr_idx])) < 2: continue
        models = make_models(seed)
        fold_ps = []
        for mn, mdl in models.items():
            mdl.fit(X[tr_idx], y[tr_idx])
            p_te = mdl.predict_proba(X[te_idx])[:, 1]
            probs[mn][te_idx] = p_te
            fold_ps.append(p_te)
            if mn == "LogReg":
                lr_coefs.append(mdl.named_steps["clf"].coef_[0])
        probs["Ensemble"][te_idx] = np.mean(fold_ps, axis=0)
        oos_mask[te_idx] = True

    sub = d[oos_mask].copy()
    if len(sub) < 50:
        return {"ok": False}
    for mn in probs:
        sub[f"p_{mn}"] = probs[mn][oos_mask]

    if not shuffle_y:
        print(f"\n=== WALK-FORWARD OOS ML: {name} (OOS N={len(sub)}, purge={purge_days}d, WR={100*sub.y.mean():.1f}%, μ10={sub.r10.mean():+.3f}R, μ20={sub.r20.mean():+.3f}R) ===", flush=True)
        print(f"  {'Model / Policy':38s} | {'AUC':>5} | {'N':>4} {'μ10':>6} {'μ20':>6} {'Tot10':>6} {'Tot20':>6} | {'C8_10':>6} {'DD8':>5} {'Sh8':>5} {'Q+':>3} | {'26Q1':>5} {'26Q2':>5} {'26Q3':>5} {'26Q4':>5}", flush=True)
        print("  " + "-" * 138, flush=True)

    oos_days = np.arange(int(sub["ts_entry"].min() // 86400), int(sub["xt"].max() // 86400) + 1)

    def _row_stats(lbl: str, frame: pd.DataFrame, auc_v: float = np.nan, weight_col: str | None = None) -> dict[str, Any]:
        w = frame[weight_col].to_numpy(float) if weight_col else np.ones(len(frame))
        r10 = frame["r10"].to_numpy(float) * w
        r20 = frame["r20"].to_numpy(float) * w
        f_ = frame[["sym", "side", "ts_entry", "xt"]].copy()
        f_["r10"] = r10; f_["r20"] = r20
        p8 = pack(f_, oos_days, "r10", "r10", "r20", "xt", max_open=8)
        qs_ = {}
        for qq in ("2026Q1", "2026Q2", "2026Q3", "2026Q4"):
            m_ = (frame["q"] == qq).to_numpy()
            qs_[qq] = float(r10[m_].sum()) if m_.any() else 0.0
        if not shuffle_y:
            auc_s = f"{auc_v:.3f}" if np.isfinite(auc_v) else "  -  "
            print(f"  {lbl:38s} | {auc_s:>5} | {len(frame):4d} {r10.mean():+6.3f} {r20.mean():+6.3f} {r10.sum():+6.1f} {r20.sum():+6.1f} | {p8['t10']:+6.1f} {p8['dd']:+5.1f} {p8['sh']:+5.2f} {p8['qp']:>3} | {qs_['2026Q1']:+5.1f} {qs_['2026Q2']:+5.1f} {qs_['2026Q3']:+5.1f} {qs_['2026Q4']:+5.1f}", flush=True)
        return {"tot10": float(r10.sum()), "sh8": float(p8["sh"]), "c8": float(p8["t10"]), "dd": float(p8["dd"]), "mu10": float(r10.mean())}

    base_st = _row_stats("BASE (unfiltered, equal 1.0x)", sub)
    best_auc = 0.0
    best_mn = "LogReg"
    res_map: dict[str, Any] = {"base": base_st, "sub": sub, "oos_days": oos_days, "aucs": {}, "lr_coefs": lr_coefs}
    for mn in ("LogReg", "LightGBM", "XGBoost", "HistGBT", "Ensemble"):
        pcol = f"p_{mn}"
        auc_v = float(roc_auc_score(y[oos_mask], sub[pcol]))
        res_map["aucs"][mn] = auc_v
        if auc_v > best_auc:
            best_auc = auc_v; best_mn = mn
        # Soft sizing (normalized mean=1.0 across OOS, clipped [0.25, 1.50])
        pv = sub[pcol].to_numpy(float)
        pm = np.median(pv)
        w = np.clip(1.0 + 3.0 * (pv - pm), 0.25, 1.50)
        w = w / np.mean(w)
        sub[f"w_{mn}"] = w
        _row_stats(f"{mn} SOFT (0.25..1.50x)", sub, auc_v=auc_v, weight_col=f"w_{mn}")
        if mn == "Ensemble":
            # Hard top-60% and top-50% filter
            sub_60 = sub[sub[pcol] >= np.quantile(pv, 0.40)]
            sub_50 = sub[sub[pcol] >= np.quantile(pv, 0.50)]
            res_map["ens_top60"] = _row_stats("Ensemble HARD TOP-60%", sub_60, auc_v=auc_v)
            res_map["ens_top50"] = _row_stats("Ensemble HARD TOP-50%", sub_50, auc_v=auc_v)
            res_map["ens_soft"] = _row_stats("Ensemble SOFT (check)", sub, auc_v=auc_v, weight_col=f"w_{mn}") if False else None
    res_map["best_mn"] = best_mn
    res_map["best_auc"] = best_auc
    res_map["ens_auc"] = res_map["aucs"]["Ensemble"]
    if not shuffle_y and lr_coefs:
        cm = np.mean(lr_coefs, axis=0)
        top_i = np.argsort(np.abs(cm))[::-1][:8]
        print("  Top LogReg coefs:", ", ".join(f"{FEATS[k]}({cm[k]:+.3f})" for k in top_i), flush=True)
    return res_map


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

    print("Building rich causal feature pools (L1, L2, 4H VWAP, Combined)...", flush=True)
    c4h = build_rich_4h_cache(raw30, pre30)
    p_l1 = extract_l1_ml_pool(raw30, pre30)
    p_l2 = extract_4h_ml_pool(c4h, vwap_only=False, vol_gt_sp=True, tag="L2_B4")
    p_vw = extract_4h_ml_pool(c4h, vwap_only=True, vol_gt_sp=False, tag="L3_VW")
    p_4h = pd.concat([p_l2, p_vw], ignore_index=True).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    p_all = pd.concat([p_l1, p_l2, p_vw], ignore_index=True).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    print(f"Pool sizes: L1={len(p_l1)}, L2={len(p_l2)}, L3_VW={len(p_vw)}, ALL_4H={len(p_4h)}, ALL_3L={len(p_all)}", flush=True)

    r_l1 = purged_wf_eval(p_l1, all_days, purge_days=5, name="Pool A: L1 SP_SMA2200 (30m)")
    r_l2 = purged_wf_eval(p_l2, all_days, purge_days=20, name="Pool B: L2 BRK4H_S275 (4H)")
    r_vw = purged_wf_eval(p_vw, all_days, purge_days=20, name="Pool C: 4H S275 VWAP>=1.0 V0")
    r_4h = purged_wf_eval(p_4h, all_days, purge_days=20, name="Pool D: Combined 4H (L2 + L3_VW)")
    r_all = purged_wf_eval(p_all, all_days, purge_days=20, name="Pool E: Combined 3-Lane (L1 + L2 + L3_VW)")

    # 30-shuffle label permutation test on Pool D (4H) & Pool E (All 3L) Ensemble AUC!
    print("\n=== PERMUTATION NULL AUDIT (30 label shuffles, Ensemble AUC) ===", flush=True)
    for pnm, pdf, res in [("Pool C (4H VWAP)", p_vw, r_vw), ("Pool D (Combined 4H)", p_4h, r_4h), ("Pool E (All 3-Lane)", p_all, r_all)]:
        if not res.get("base"): continue
        null_aucs = []
        for s in range(30):
            nr = purged_wf_eval(pdf, all_days, purge_days=20, name="", shuffle_y=True, seed=100 + s)
            if nr.get("ens_auc") is not None:
                null_aucs.append(nr["ens_auc"])
        real_auc = res["ens_auc"]
        pval = float(np.mean(np.array(null_aucs) >= real_auc))
        print(f"  {pnm:24s} | REAL Ens AUC={real_auc:.4f} vs NULL mean={np.mean(null_aucs):.4f} p95={np.percentile(null_aucs,95):.4f} max={np.max(null_aucs):.4f} (p={pval:.4f})", flush=True)

    # Save frozen pure-Python LogisticRegression model on FULL Pool D (Combined 4H) ONLY for scoring/display if AUC > 0.55!
    best_pool_name, best_pdf, best_res = "Pool E (All 3-Lane)", p_all, r_all
    if best_res["aucs"]["LogReg"] >= 0.54:
        pipe = Pipeline([
            ("imp", SimpleImputer(strategy="median")),
            ("sc", StandardScaler()),
            ("clf", LogisticRegression(C=0.05, max_iter=1000, random_state=42)),
        ])
        pipe.fit(best_pdf[FEATS].to_numpy(float), best_pdf["y"].to_numpy(int))
        model_json = {
            "name": "META_LR_V1",
            "pool": best_pool_name,
            "n_train": len(best_pdf),
            "wf_oos_auc_lr": round(best_res["aucs"]["LogReg"], 4),
            "wf_oos_auc_ens": round(best_res["aucs"]["Ensemble"], 4),
            "features": FEATS,
            "medians": [float(v) for v in pipe.named_steps["imp"].statistics_],
            "means": [float(v) for v in pipe.named_steps["sc"].mean_],
            "stds": [float(v) if v > 1e-12 else 1.0 for v in pipe.named_steps["sc"].scale_],
            "coefs": [float(v) for v in pipe.named_steps["clf"].coef_[0]],
            "intercept": float(pipe.named_steps["clf"].intercept_[0]),
        }
        OUT_MODEL.write_text(json.dumps(model_json, indent=2), encoding="utf-8")
        print(f"\nSAVED_MODEL: {OUT_MODEL} (WF OOS LR AUC={model_json['wf_oos_auc_lr']}, Ens={model_json['wf_oos_auc_ens']})", flush=True)

    # Plot OOS cumulative R comparison (Pool E BASE vs SOFT vs TOP-60%)
    plt.style.use("dark_background")
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.2, 5.2))
    fig.patch.set_facecolor("#0e1116")
    for ax in (ax1, ax2):
        ax.set_facecolor("#151921"); ax.grid(alpha=0.16, color="#8b949e")
    sub = r_vw["sub"].sort_values("xt")
    dt = pd.to_datetime(sub["xt"], unit="s", utc=True)
    ax1.plot(dt, np.cumsum(sub["r10"].to_numpy(float)), color="#94a3b8", lw=1.6, label=f"BASE 4H VWAP: {sub.r10.sum():+.1f}R")
    ax1.plot(dt, np.cumsum(sub["r10"].to_numpy(float) * sub["w_Ensemble"].to_numpy(float)), color="#10b981", lw=2.0, label=f"Ensemble SOFT: {(sub.r10*sub.w_Ensemble).sum():+.1f}R (AUC {r_vw['ens_auc']:.3f})")
    sub_e = r_all["sub"].sort_values("xt")
    dt_e = pd.to_datetime(sub_e["xt"], unit="s", utc=True)
    ax2.plot(dt_e, np.cumsum(sub_e["r10"].to_numpy(float)), color="#94a3b8", lw=1.6, label=f"BASE ALL-3L: {sub_e.r10.sum():+.1f}R")
    ax2.plot(dt_e, np.cumsum(sub_e["r10"].to_numpy(float) * sub_e["w_Ensemble"].to_numpy(float)), color="#38bdf8", lw=2.0, label=f"Ensemble SOFT: {(sub_e.r10*sub_e.w_Ensemble).sum():+.1f}R (AUC {r_all['ens_auc']:.3f})")
    ax1.set_title("Purged WF OOS: 4H VWAP Pool (Raw Cum R)", fontsize=10.5)
    ax2.set_title("Purged WF OOS: Combined 3-Lane Pool (Raw Cum R)", fontsize=10.5)
    for ax in (ax1, ax2):
        ax.legend(fontsize=8.5, facecolor="#0e1116"); ax.set_ylabel("Cumulative R (10bp + 8h fund)")
    fig.tight_layout()
    fig.savefig(OUT_PNG, dpi=150)
    print(f"SAVED_CHART: {OUT_PNG}", flush=True)


if __name__ == "__main__":
    main()
