#!/usr/bin/env python3
"""Beyond-Horizon Round 2: Soft-Runner Exits, Causal ML Ensemble (Microstructure+BTC),
MT5 Non-BE Orthogonal Sleeves, and FundedNext $5k Fast-Pass Risk Architecture.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
from typing import Any

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

try:
    import lightgbm as lgb
except Exception:
    lgb = None

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.scripts.beyond_horizon_discovery import (
    CRYPTO_COST_BPS_1X,
    FP15_DIR,
    PANEL_PATH,
    TS_2024,
    TS_2025,
    TS_2026,
    _perf_summary,
    join_15m_microstructure,
    simulate_fundednext_bootstrap,
)

M1_DIR = ROOT / "historical_data" / "binance_footprint" / "derived" / "m1_ohlc"
OUT_JSON = ROOT / "liquidation_terminal" / "reports" / "beyond_horizon_round2_2026-12-18.json"


def eval_soft_runner_1m(df: pd.DataFrame) -> tuple[dict[str, Any], dict[str, np.ndarray], dict[str, np.ndarray]]:
    """Test soft-cushion runner extensions strictly on real 1m M1 OHLC bars."""
    # (name, trig1, lock1, trig2, lock2, tp_r)
    specs = (
        ("cush_150_m065_tp350", 1.50, -0.65, 99.0, -0.65, 3.50),
        ("cush_150_m065_tp400", 1.50, -0.65, 99.0, -0.65, 4.00),
        ("cush_150_m065_2step_p050_tp350", 1.50, -0.65, 2.50, 0.50, 3.50),
        ("cush_150_m065_2step_p100_tp350", 1.50, -0.65, 2.50, 1.00, 3.50),
        ("cush_150_m065_2step_p075_tp400", 1.50, -0.65, 2.50, 0.75, 4.00),
        ("cush_125_m050_tp350", 1.25, -0.50, 99.0, -0.50, 3.50),
        ("cush_175_m040_tp350", 1.75, -0.40, 99.0, -0.40, 3.50),
        ("pure_tp400_sl100", 99.0, -1.00, 99.0, -1.00, 4.00),
    )
    n = len(df)
    arr1 = {s[0]: np.full(n, np.nan, dtype=np.float64) for s in specs}
    arr2 = {s[0]: np.full(n, np.nan, dtype=np.float64) for s in specs}

    for sym, grp in df.groupby("sym", sort=False):
        m1p = M1_DIR / f"{sym}USDT_m1.parquet"
        if not m1p.exists():
            continue
        m1 = pd.read_parquet(m1p)
        m1_ts = m1["bar_1m"].to_numpy(dtype=np.int64)
        m1_h = m1["h"].to_numpy(dtype=np.float64)
        m1_l = m1["l"].to_numpy(dtype=np.float64)
        m1_c = m1["c"].to_numpy(dtype=np.float64)

        for idx in grp.index:
            row = df.loc[idx]
            pos0 = int(np.searchsorted(m1_ts, int(row["confirmedAt"]), side="left"))
            if pos0 >= len(m1_ts):
                continue
            entry = float(row["entry"])
            risk_px = float(row["risk_px"])
            risk_bps = max(float(row["risk_bps"]), 10.0)
            c1 = CRYPTO_COST_BPS_1X / risk_bps
            sgn = 1.0 if row["side"] == "long" else -1.0
            end_pos = min(len(m1_ts), pos0 + 4320)
            hs, ls, cs = m1_h[pos0:end_pos], m1_l[pos0:end_pos], m1_c[pos0:end_pos]
            if len(hs) == 0 or risk_px <= 0:
                continue
            if sgn > 0:
                fav_r = (hs - entry) / risk_px
                adv_r = (entry - ls) / risk_px
                cls_r = (cs - entry) / risk_px
            else:
                fav_r = (entry - ls) / risk_px
                adv_r = (hs - entry) / risk_px
                cls_r = (entry - cs) / risk_px

            L = len(fav_r)
            for name, t1, l1, t2, l2, tp in specs:
                sl = -1.0
                g = None
                for k in range(L):
                    if adv_r[k] >= -sl:
                        g = sl
                        break
                    if fav_r[k] >= tp:
                        g = tp
                        break
                    if fav_r[k] >= t2:
                        sl = max(sl, l2)
                    elif fav_r[k] >= t1:
                        sl = max(sl, l1)
                if g is None:
                    g = float(cls_r[L - 1])
                arr1[name][idx] = g - c1
                arr2[name][idx] = g - 2.0 * c1

    ts = df["confirmBarAt"].to_numpy(dtype=np.int64)
    c18 = df["bh_cost_r18"].to_numpy(dtype=bool)
    is_m = (ts < TS_2024) & c18
    val_m = (ts >= TS_2024) & (ts < TS_2025) & c18
    oos1_m = (ts >= TS_2025) & (ts < TS_2026) & c18
    oos2_m = (ts >= TS_2026) & c18
    oos_all = oos1_m | oos2_m
    res = {}
    for s in specs:
        nm = s[0]
        r1, r2 = arr1[nm], arr2[nm]
        res[nm] = {
            "IS_1x": _perf_summary(r1[is_m], 8),
            "VAL_1x": _perf_summary(r1[val_m], 8),
            "OOS1_1x": _perf_summary(r1[oos1_m], 8),
            "OOS2_1x": _perf_summary(r1[oos2_m], 8),
            "ALL_OOS_1x": _perf_summary(r1[oos_all], 8),
            "ALL_OOS_2x": _perf_summary(r2[oos_all], 8),
        }
    return res, arr1, arr2


def run_beyond_horizon_ml_and_filters(df: pd.DataFrame, target_r: np.ndarray, cost2_r: np.ndarray) -> dict[str, Any]:
    """Audit Beyond-Horizon Microstructure filters + 72h-Purged Causal ML Ensemble on live_cush_350."""
    ts = df["confirmBarAt"].to_numpy(dtype=np.int64)
    c18 = df["bh_cost_r18"].to_numpy(dtype=bool)
    is_m = (ts < TS_2024 - 72 * 3600) & c18
    val_m = (ts >= TS_2024) & (ts < TS_2025) & c18
    oos1_m = (ts >= TS_2025) & (ts < TS_2026) & c18
    oos2_m = (ts >= TS_2026) & c18
    oos_all = oos1_m | oos2_m

    # Test single & composite beyond-horizon microstructure filters directly on target_r (live_cush_350)
    filters = {
        "F0_LIVE_COST18": c18,
        "F1_OI_NO_FLUSH": c18 & (df["spkOiChg1b"].fillna(0.0).to_numpy() > -0.35),
        "F2_HAWKES_105": c18 & (df["hawkes_nt_ratio"].fillna(1.0).to_numpy() >= 1.05),
        "F3_VPIN_ELEVATED_45": c18 & (df["vpin_rank"].fillna(0.5).to_numpy() >= 0.45),
        "F4_BTC_RET_ALIGN": c18 & (df["bh_btc_ret_dir"].to_numpy() > 0.0),
        "F5_POC_ALIGN": c18 & (df["bh_poc_dir"].to_numpy() > 0.0),
        "F6_AUCTION_IMB": c18 & (df["bh_imb_dir"].to_numpy() >= 0.0),
        "F7_NO_OPP_TRAP": c18 & (~df["bh_trap_opp"].to_numpy(dtype=bool)),
        "F8_VOLCOMP_085": c18 & (df["volComp"].fillna(0.0).to_numpy() >= 0.85),
        "F9_MARKOV_ALIGNED": c18 & (df["markovAligned"].fillna(False).to_numpy(dtype=bool)),
        "F10_COST15_NO_FLUSH": ((CRYPTO_COST_BPS_1X / np.maximum(df["risk_bps"].to_numpy(), 10.0)) <= 0.15) & (df["spkOiChg1b"].fillna(0.0).to_numpy() > -0.35),
        "F11_HAWKES_OR_OI_RELOAD": c18 & ((df["hawkes_nt_ratio"].fillna(1.0).to_numpy() >= 1.05) | (df["spkOiChg1b"].fillna(-1.0).to_numpy() > 0.0)),
    }
    flt_out = {}
    for fn, fm in filters.items():
        flt_out[fn] = {
            "IS_1x": _perf_summary(target_r[is_m & fm], len(filters)),
            "VAL_1x": _perf_summary(target_r[val_m & fm], len(filters)),
            "OOS1_1x": _perf_summary(target_r[oos1_m & fm], len(filters)),
            "OOS2_1x": _perf_summary(target_r[oos2_m & fm], len(filters)),
            "ALL_OOS_1x": _perf_summary(target_r[oos_all & fm], len(filters)),
            "ALL_OOS_2x": _perf_summary(cost2_r[oos_all & fm], len(filters)),
        }

    # Build strictly causal Beyond-Horizon ML feature matrix (OHLCV + 15M Real Footprint + Hawkes + VPIN + BTC Leader + OI)
    sgn = np.where(df["side"] == "long", 1.0, -1.0)
    feat_df = pd.DataFrame({
        "is_long": (df["side"] == "long").astype(float),
        "zScore": df["zScore"].astype(float),
        "volZ": df["volZ"].astype(float),
        "bosDelayBars": df["bosDelayBars"].astype(float),
        "dEma233Atr": df["dEma233Atr"].astype(float),
        "atrPct": df["atrPct"].astype(float),
        "atrp60": df["atrp60"].astype(float),
        "volComp": df["volComp"].astype(float),
        "kurt48": df["kurt48"].astype(float),
        "hurst48": df["hurst48"].astype(float),
        "dir_vwz": df["vwz"].astype(float) * sgn,
        "dir_ema21": df["ema21DistAtr"].astype(float) * sgn,
        "dir_ret24": df["ret24hAtr"].astype(float) * sgn,
        "dir_fr": df["fr_bps"].astype(float) * sgn,
        "dir_ls_crowd": np.where(df["side"] == "long", 1.0 - df["topLs"], df["topLs"] - 1.0),
        "spkOiChg1b": df["spkOiChg1b"].astype(float),
        "delevRatio": df["delevRatio"].astype(float),
        "lsDiv": df["lsDiv"].astype(float) * sgn,
        "hawkes_nt_ratio": df["hawkes_nt_ratio"].astype(float),
        "vpin12": df["vpin12"].astype(float),
        "vpin_rank": df["vpin_rank"].astype(float),
        "dvpin3": df["dvpin3"].astype(float),
        "avg_sz_rk": df["avg_sz_rk"].astype(float),
        "bh_imb_dir": df["bh_imb_dir"].astype(float),
        "bh_poc_dir": df["bh_poc_dir"].astype(float),
        "bh_cvd_dir": df["bh_cvd_dir"].astype(float),
        "bh_btc_cvd_dir": df["bh_btc_cvd_dir"].astype(float),
        "bh_btc_ret_dir": df["bh_btc_ret_dir"].astype(float),
        "btc_hawkes": df["btc_hawkes"].astype(float),
        "btc_vpin_rank": df["btc_vpin_rank"].astype(float),
        "risk_bps": df["risk_bps"].astype(float),
    }, index=df.index)

    y = (target_r > 0.0).astype(int)
    X_all = feat_df.to_numpy(dtype=np.float64)

    # Purged IS Fit (< 2024 - 72h), untouched VAL=2024 calibration, untouched OOS1/OOS2 evaluation
    pipe_lr = make_pipeline(SimpleImputer(strategy="median"), StandardScaler(), LogisticRegression(C=0.02, max_iter=1000))
    pipe_hgb = make_pipeline(SimpleImputer(strategy="median"), HistGradientBoostingClassifier(max_depth=3, learning_rate=0.03, max_iter=120, min_samples_leaf=80, l2_regularization=5.0, random_state=42))
    pipe_lr.fit(X_all[is_m], y[is_m])
    pipe_hgb.fit(X_all[is_m], y[is_m])
    p_lr = pipe_lr.predict_proba(X_all)[:, 1]
    p_hgb = pipe_hgb.predict_proba(X_all)[:, 1]
    if lgb is not None:
        clf_lgb = lgb.LGBMClassifier(max_depth=3, num_leaves=7, learning_rate=0.03, n_estimators=120, min_child_samples=80, reg_lambda=5.0, subsample=0.8, colsample_bytree=0.7, random_state=42, verbose=-1)
        meds = np.nanmedian(X_all[is_m], axis=0)
        X_imp = np.where(np.isfinite(X_all), X_all, meds)
        clf_lgb.fit(X_imp[is_m], y[is_m])
        p_lgb = clf_lgb.predict_proba(X_imp)[:, 1]
        p_ens = (p_lr + p_hgb + p_lgb) / 3.0
    else:
        p_ens = 0.5 * (p_lr + p_hgb)

    # Calibrate quantiles ONLY on VAL
    val_probs = p_ens[val_m]
    ml_out = {}
    for q_pct in (20, 35, 50, 65):
        thr = float(np.percentile(val_probs, q_pct))
        qm = c18 & (p_ens >= thr)
        ml_out[f"BH_ML31_q{q_pct}"] = {
            "thr": round(thr, 4),
            "VAL_1x": _perf_summary(target_r[val_m & qm], 4),
            "OOS1_1x": _perf_summary(target_r[oos1_m & qm], 4),
            "OOS2_1x": _perf_summary(target_r[oos2_m & qm], 4),
            "ALL_OOS_1x": _perf_summary(target_r[oos_all & qm], 4),
            "ALL_OOS_2x": _perf_summary(cost2_r[oos_all & qm], 4),
        }
    return {"filters": flt_out, "ml_ensemble": ml_out, "prob_ens": p_ens}


def run_crypto_15m_orthogonal_softcush(z2_daily: pd.Series) -> dict[str, Any]:
    """Test Non-Z2 Crypto 15M Alphas WITH soft cushion (+1.50R -> -0.65R) instead of choking BE=1.0!"""
    syms = [
        "BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOGE", "AVAX", "DOT", "LINK",
        "UNI", "LTC", "ATOM", "NEAR", "FIL", "AAVE", "BCH", "TRX", "ETC", "XLM",
    ]
    trades_by_st: dict[str, list[dict[str, Any]]] = {
        "FP_SOFT_TREND_CVD_IMB": [],
        "FP_SOFT_OI_SQUEEZE_CONT": [],
        "FP_SOFT_VWAP_PULLBACK": [],
    }
    for sym in syms:
        fp_p = FP15_DIR / f"{sym}USDT.parquet"
        if not fp_p.exists():
            continue
        fp = pd.read_parquet(fp_p).sort_values("ts").reset_index(drop=True)
        n = len(fp)
        if n < 5000:
            continue
        ts = fp["ts"].to_numpy(dtype=np.int64)
        o, h, l, c = fp["o"].to_numpy(), fp["h"].to_numpy(), fp["l"].to_numpy(), fp["c"].to_numpy()
        atr = fp["atr"].fillna(0.0).to_numpy()
        ema89, ema233 = fp["ema89"].fillna(0.0).to_numpy(), fp["ema233"].fillna(0.0).to_numpy()
        cvd = fp["cvd_z24"].fillna(0.0).to_numpy()
        vwz = fp["vwz48"].fillna(0.0).to_numpy()
        b_imb, s_imb = fp["buy_imb"].fillna(0).to_numpy(), fp["sell_imb"].fillna(0).to_numpy()
        oi = fp["oi_usd"].fillna(0.0).to_numpy()
        oi_chg4 = np.concatenate((np.zeros(4), (oi[4:] - oi[:-4]) / np.maximum(oi[:-4], 1.0)))
        fr = fp["fund_bp"].fillna(0.0).to_numpy()
        hi20 = pd.Series(h).rolling(20).max().shift(1).to_numpy()
        lo20 = pd.Series(l).rolling(20).min().shift(1).to_numpy()
        last_i = {k: -100 for k in trades_by_st}

        def _sim_soft(st: str, i: int, side: str, sl_d: float) -> None:
            if i + 2 >= n or sl_d <= 0:
                return
            ent = o[i + 1]
            rbps = (sl_d / max(ent, 1e-12)) * 10000.0
            if rbps < 45.0 or (12.0 / rbps) > 0.18:
                return
            c1 = 12.0 / rbps
            sgn = 1.0 if side == "long" else -1.0
            sl_lvl = -1.0
            gross = None
            end_k = min(n - 1, i + 1 + 192)
            for k in range(i + 1, end_k + 1):
                fav = ((h[k] - ent) * sgn) / sl_d if sgn > 0 else ((ent - l[k]) * sgn) / sl_d
                # Wait: compute fav & adv cleanly
                fav_k = ((h[k] - ent) / sl_d) if sgn > 0 else ((ent - l[k]) / sl_d)
                adv_k = ((ent - l[k]) / sl_d) if sgn > 0 else ((h[k] - ent) / sl_d)
                if adv_k >= -sl_lvl:
                    gross = sl_lvl
                    break
                if fav_k >= 3.50:
                    gross = 3.50
                    break
                if fav_k >= 1.50:
                    sl_lvl = max(sl_lvl, -0.65)
            if gross is None:
                gross = ((c[end_k] - ent) * sgn) / sl_d
            sp = "IS" if ts[i] < TS_2024 else ("VAL" if ts[i] < TS_2025 else ("OOS1" if ts[i] < TS_2026 else "OOS2"))
            trades_by_st[st].append({"sym": sym, "ts": int(ts[i]), "split": sp, "r_1x": gross - c1, "r_2x": gross - 2 * c1})

        for i in range(250, n - 10):
            at = atr[i]
            if at <= 0 or ema233[i] <= 0:
                continue
            # 1) FP_SOFT_TREND_CVD_IMB
            if i - last_i["FP_SOFT_TREND_CVD_IMB"] >= 32 and math.isfinite(hi20[i]) and math.isfinite(lo20[i]):
                if c[i] > hi20[i] and ema89[i] > ema233[i] and cvd[i] >= 1.5 and b_imb[i] >= 4:
                    _sim_soft("FP_SOFT_TREND_CVD_IMB", i, "long", 2.25 * at)
                    last_i["FP_SOFT_TREND_CVD_IMB"] = i
                elif c[i] < lo20[i] and ema89[i] < ema233[i] and cvd[i] <= -1.5 and s_imb[i] >= 4:
                    _sim_soft("FP_SOFT_TREND_CVD_IMB", i, "short", 2.25 * at)
                    last_i["FP_SOFT_TREND_CVD_IMB"] = i
            # 2) FP_SOFT_OI_SQUEEZE_CONT: Rising OI + crowd funding against break
            if i - last_i["FP_SOFT_OI_SQUEEZE_CONT"] >= 32:
                if oi_chg4[i] >= 0.015 and fr[i] < 0.0 and c[i] > ema89[i] > ema233[i] and cvd[i] >= 1.0:
                    _sim_soft("FP_SOFT_OI_SQUEEZE_CONT", i, "long", 2.25 * at)
                    last_i["FP_SOFT_OI_SQUEEZE_CONT"] = i
                elif oi_chg4[i] >= 0.015 and fr[i] > 0.5 and c[i] < ema89[i] < ema233[i] and cvd[i] <= -1.0:
                    _sim_soft("FP_SOFT_OI_SQUEEZE_CONT", i, "short", 2.25 * at)
                    last_i["FP_SOFT_OI_SQUEEZE_CONT"] = i
            # 3) FP_SOFT_VWAP_PULLBACK: Trend pullback -2sd <= vwz <= -1sd + buy imbalance
            if i - last_i["FP_SOFT_VWAP_PULLBACK"] >= 24:
                if c[i] > ema89[i] > ema233[i] and -2.5 <= vwz[i] <= -1.0 and b_imb[i] >= 3 and c[i] > o[i]:
                    _sim_soft("FP_SOFT_VWAP_PULLBACK", i, "long", 2.25 * at)
                    last_i["FP_SOFT_VWAP_PULLBACK"] = i
                elif c[i] < ema89[i] < ema233[i] and 1.0 <= vwz[i] <= 2.5 and s_imb[i] >= 3 and c[i] < o[i]:
                    _sim_soft("FP_SOFT_VWAP_PULLBACK", i, "short", 2.25 * at)
                    last_i["FP_SOFT_VWAP_PULLBACK"] = i

    res = {}
    for st, trs in trades_by_st.items():
        dt = pd.DataFrame(trs)
        if dt.empty:
            continue
        oos = dt[dt["split"].isin(["OOS1", "OOS2"])].copy()
        oos["day"] = pd.to_datetime(oos["ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
        sd = oos.groupby("day")["r_1x"].sum()
        common = sd.index.intersection(z2_daily.index)
        rho = round(float(np.corrcoef(sd.loc[common], z2_daily.loc[common])[0, 1]), 3) if len(common) >= 20 else None
        res[st] = {
            "IS_1x": _perf_summary(dt[dt["split"] == "IS"]["r_1x"].to_numpy(), 6),
            "VAL_1x": _perf_summary(dt[dt["split"] == "VAL"]["r_1x"].to_numpy(), 6),
            "OOS1_1x": _perf_summary(dt[dt["split"] == "OOS1"]["r_1x"].to_numpy(), 6),
            "OOS2_1x": _perf_summary(dt[dt["split"] == "OOS2"]["r_1x"].to_numpy(), 6),
            "ALL_OOS_1x": _perf_summary(oos["r_1x"].to_numpy(), 6),
            "ALL_OOS_2x": _perf_summary(oos["r_2x"].to_numpy(), 6),
            "rho_vs_z2": rho,
        }
    return res


def run_mt5_softcush_and_session() -> dict[str, Any]:
    """Re-test MT5 FX/Index/Metals WITHOUT tight BE (soft cushion +1.50R->-0.65R, TP=3.5R)."""
    import MetaTrader5 as mt5

    if not mt5.initialize():
        return {}
    syms = [
        ("EURUSD", "FX", 0.5), ("GBPUSD", "FX", 0.6), ("USDJPY", "FX", 0.7), ("EURJPY", "FX", 0.9),
        ("AUDUSD", "FX", 0.7), ("SPX500", "IDX", 1.5), ("NDX100", "IDX", 1.2), ("XAUUSD", "METAL", 1.8),
    ]
    trades_m: dict[str, list[dict[str, Any]]] = {"MT5_H1_TREND_SOFT35": [], "MT5_H1_SESSION_CONT_SOFT35": []}
    try:
        for sym, scls, floor_bps in syms:
            rates = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_H1, 0, 12000)
            info = mt5.symbol_info(sym)
            if rates is None or len(rates) < 4000 or info is None:
                continue
            cur_sp = ((info.ask - info.bid) / max(info.bid, 1e-9)) * 10000.0 if info.bid > 0 else floor_bps
            df = pd.DataFrame(rates)
            n = len(df)
            t, o, h, l, c = df["time"].to_numpy(dtype=np.int64), df["open"].to_numpy(), df["high"].to_numpy(), df["low"].to_numpy(), df["close"].to_numpy()
            prev_c = np.concatenate(([c[0]], c[:-1]))
            tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))
            atr = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy()
            ema50 = pd.Series(c).ewm(span=50, adjust=False).mean().to_numpy()
            ema200 = pd.Series(c).ewm(span=200, adjust=False).mean().to_numpy()
            hi24 = pd.Series(h).rolling(24).max().shift(1).to_numpy()
            lo24 = pd.Series(l).rolling(24).min().shift(1).to_numpy()
            i_val, i_oos = int(n * 0.50), int(n * 0.70)
            hr_arr = ((t % 86400) // 3600).astype(np.int32)

            def _sim(st: str, i: int, side: str, sl_d: float) -> None:
                if i + 2 >= n or sl_d <= 0:
                    return
                ent = o[i + 1]
                rbps = (sl_d / max(ent, 1e-12)) * 10000.0
                if rbps < 8.0:
                    return
                cbps = max(floor_bps, cur_sp) + (1.0 if scls == "FX" else 2.0)
                if cbps / rbps > 0.18:
                    return
                c1 = cbps / rbps
                sgn = 1.0 if side == "long" else -1.0
                sl_lvl = -1.0
                g = None
                end_j = min(n - 1, i + 1 + 96)
                for j in range(i + 1, end_j + 1):
                    fav = ((h[j] - ent) / sl_d) if sgn > 0 else ((ent - l[j]) / sl_d)
                    adv = ((ent - l[j]) / sl_d) if sgn > 0 else ((h[j] - ent) / sl_d)
                    if adv >= -sl_lvl:
                        g = sl_lvl
                        break
                    if fav >= 3.50:
                        g = 3.50
                        break
                    if fav >= 1.50:
                        sl_lvl = max(sl_lvl, -0.65)
                if g is None:
                    g = ((c[end_j] - ent) * sgn) / sl_d
                sp = "IS" if i < i_val else ("VAL" if i < i_oos else "OOS")
                trades_m[st].append({"sym": sym, "ts": int(t[i]), "split": sp, "r_1x": g - c1, "r_2x": g - 2 * c1})

            last_i = {k: -100 for k in trades_m}
            for i in range(210, n - 5):
                at = atr[i]
                if at <= 0 or not math.isfinite(hi24[i]):
                    continue
                if i - last_i["MT5_H1_TREND_SOFT35"] >= 16:
                    if c[i] > hi24[i] and ema50[i] > ema200[i] and c[i] > o[i]:
                        _sim("MT5_H1_TREND_SOFT35", i, "long", 2.25 * at)
                        last_i["MT5_H1_TREND_SOFT35"] = i
                    elif c[i] < lo24[i] and ema50[i] < ema200[i] and c[i] < o[i]:
                        _sim("MT5_H1_TREND_SOFT35", i, "short", 2.25 * at)
                        last_i["MT5_H1_TREND_SOFT35"] = i
                if i - last_i["MT5_H1_SESSION_CONT_SOFT35"] >= 12 and hr_arr[i] in (7, 8, 13, 14):
                    if c[i] > ema50[i] > ema200[i] and c[i] > h[i - 1]:
                        _sim("MT5_H1_SESSION_CONT_SOFT35", i, "long", 2.25 * at)
                        last_i["MT5_H1_SESSION_CONT_SOFT35"] = i
                    elif c[i] < ema50[i] < ema200[i] and c[i] < l[i - 1]:
                        _sim("MT5_H1_SESSION_CONT_SOFT35", i, "short", 2.25 * at)
                        last_i["MT5_H1_SESSION_CONT_SOFT35"] = i
    finally:
        mt5.shutdown()

    out = {}
    for st, trs in trades_m.items():
        dt = pd.DataFrame(trs)
        if dt.empty:
            continue
        out[st] = {
            "IS_1x": _perf_summary(dt[dt["split"] == "IS"]["r_1x"].to_numpy(), 4),
            "VAL_1x": _perf_summary(dt[dt["split"] == "VAL"]["r_1x"].to_numpy(), 4),
            "OOS_1x": _perf_summary(dt[dt["split"] == "OOS"]["r_1x"].to_numpy(), 4),
            "OOS_2x": _perf_summary(dt[dt["split"] == "OOS"]["r_2x"].to_numpy(), 4),
        }
    return out


def main() -> int:
    print("[1/4] Joining 15M Microstructure & Replaying Soft-Runner 1M Exits...", flush=True)
    panel = pd.read_parquet(PANEL_PATH)
    crypto = panel[panel["asset_class"] == "CRYPTO"].copy().reset_index(drop=True)
    df = join_15m_microstructure(crypto)

    soft_sum, soft_arr1, soft_arr2 = eval_soft_runner_1m(df)
    print("\n=== SOFT-RUNNER 1M REPLAY ===")
    for k, m in soft_sum.items():
        ao, ao2 = m["ALL_OOS_1x"], m["ALL_OOS_2x"]
        print(f"{k:32s} | IS={m['IS_1x']['ev']:+.3f}R VAL={m['VAL_1x']['ev']:+.3f}R OOS1={m['OOS1_1x']['ev']:+.3f}R OOS2={m['OOS2_1x']['ev']:+.3f}R | WR={ao['wr']*100:4.1f}% PF={ao['pf']:.2f} DD={ao['mddR']:+5.0f}R Cal={ao['calmar']:5.2f} t={ao['hac_t']:.2f} 2x={ao2['ev']:+.3f}R")

    print("\n[2/4] Auditing Beyond-Horizon Microstructure Filters + 31-Feature Causal ML on live_cush_350...", flush=True)
    r1_cush = df["live_cush_350"].to_numpy(dtype=np.float64)
    r2_cush = r1_cush - (CRYPTO_COST_BPS_1X / np.maximum(df["risk_bps"].to_numpy(dtype=np.float64), 10.0))
    bh_res = run_beyond_horizon_ml_and_filters(df, r1_cush, r2_cush)
    print("\n=== BEYOND-HORIZON FILTERS ON live_cush_350 ===")
    for k, m in bh_res["filters"].items():
        ao, ao2 = m["ALL_OOS_1x"], m["ALL_OOS_2x"]
        print(f"{k:24s} | VAL={m['VAL_1x']['ev']:+.3f}R({m['VAL_1x']['n']}) | OOS n={ao['n']:4d} PF={ao['pf']:.2f} EV={ao['ev']:+.3f}R DD={ao['mddR']:+5.0f}R Cal={ao['calmar']:5.2f} t={ao['hac_t']:.2f} 2x={ao2['ev']:+.3f}R DSR={ao['dsr']:.2f}")
    print("\n=== CAUSAL 31-FEATURE ML ENSEMBLE ON live_cush_350 ===")
    for k, m in bh_res["ml_ensemble"].items():
        ao, ao2 = m["ALL_OOS_1x"], m["ALL_OOS_2x"]
        print(f"{k:16s} | VAL={m['VAL_1x']['ev']:+.3f}R({m['VAL_1x']['n']}) | OOS1={m['OOS1_1x']['ev']:+.3f}R OOS2={m['OOS2_1x']['ev']:+.3f}R | n={ao['n']:4d} PF={ao['pf']:.2f} EV={ao['ev']:+.3f}R DD={ao['mddR']:+5.0f}R Cal={ao['calmar']:5.2f} t={ao['hac_t']:.2f} 2x={ao2['ev']:+.3f}R")

    ts = df["confirmBarAt"].to_numpy(dtype=np.int64)
    c18 = df["bh_cost_r18"].to_numpy(dtype=bool)
    oos_all = (ts >= TS_2025) & c18
    oos_df = pd.DataFrame({"ts": ts[oos_all], "r_cush": r1_cush[oos_all]})
    oos_df["day"] = pd.to_datetime(oos_df["ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
    z2_daily = oos_df.groupby("day")["r_cush"].sum()

    print("\n[3/4] Testing Non-Z2 Crypto 15M Alphas WITH Soft Cushion (+1.50R->-0.65R)...", flush=True)
    fp_soft = run_crypto_15m_orthogonal_softcush(z2_daily)
    for k, m in fp_soft.items():
        ao, ao2 = m["ALL_OOS_1x"], m["ALL_OOS_2x"]
        print(f"{k:28s} | IS={m['IS_1x']['ev']:+.3f}R VAL={m['VAL_1x']['ev']:+.3f}R | n={ao['n']} WR={ao['wr']*100:4.1f}% PF={ao['pf']:.2f} EV={ao['ev']:+.3f}R t={ao['hac_t']:.2f} 2x={ao2['ev']:+.3f}R rho={m['rho_vs_z2']}")

    print("\n[4/4] Testing MT5 H1 Soft Cushion + FundedNext $5k Capital-Velocity Grid...", flush=True)
    mt5_soft = run_mt5_softcush_and_session()
    for k, m in mt5_soft.items():
        o1, o2 = m["OOS_1x"], m["OOS_2x"]
        print(f"{k:28s} | IS={m['IS_1x']['ev']:+.3f}R VAL={m['VAL_1x']['ev']:+.3f}R | OOS n={o1['n']} PF={o1['pf']:.2f} EV={o1['ev']:+.3f}R t={o1['hac_t']:.2f} 2x={o2['ev']:+.3f}R")

    # FundedNext Grid on exact live_cush_350 + filters + ML + sizing
    p_ens = bh_res["prob_ens"]
    val_q35 = bh_res["ml_ensemble"]["BH_ML31_q35"]["thr"]
    no_flush_m = oos_all & (df["spkOiChg1b"].fillna(0.0).to_numpy() > -0.35)
    ml_q35_m = oos_all & (p_ens >= val_q35)
    grid = [
        ("Base_live_cush_20_NoThr", oos_all, 20.0, False, r1_cush),
        ("live_cush_15_Thr", oos_all, 15.0, True, r1_cush),
        ("live_cush_12_Thr", oos_all, 12.0, True, r1_cush),
        ("NoFlush_cush_15_Thr", no_flush_m, 15.0, True, r1_cush),
        ("NoFlush_cush_12_Thr", no_flush_m, 12.0, True, r1_cush),
        ("BH_ML31_q35_cush_15_Thr", ml_q35_m, 15.0, True, r1_cush),
        ("2step_p075_tp400_15_Thr", oos_all, 15.0, True, soft_arr1["cush_150_m065_2step_p075_tp400"]),
    ]
    fn_out = {}
    print("\n=== FUNDEDNEXT $5,000 FAST-PASS OPTIMIZER (10,000 PATHS, P2 +$200) ===")
    for nm, msk, rk, thr, r_vec in grid:
        din = pd.DataFrame({"ts": ts[msk], "r": r_vec[msk]}).dropna()
        b = simulate_fundednext_bootstrap(din, "r", risk_usd=rk, target_usd=200.0, dd_throttle=thr, paths=10000)
        fn_out[nm] = b
        print(f"{nm:28s} | Pass={b['pass_prob']*100:5.2f}% Breach={b['breach_prob']*100:5.2f}% (Daily {b['daily_breach_prob']*100:4.2f}%) MedDays={b['median_days_to_pass']} PnL=+${b['mean_pnl_usd']:.2f} CVaR99=${b['cvar99_dd_usd']:.2f}")

    OUT_JSON.write_text(json.dumps({
        "soft_runner": soft_sum,
        "filters": bh_res["filters"],
        "ml_ensemble": bh_res["ml_ensemble"],
        "fp_soft": fp_soft,
        "mt5_soft": mt5_soft,
        "fundednext": fn_out,
    }, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
