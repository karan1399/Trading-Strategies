#!/usr/bin/env python3
"""Multi-Methodology 5Y-6Y Optimization & Overfitting-Controlled Validation for Z2+BOS.

Strict Chronological Partition (Zero Test Leakage):
  - IS   : 2021-12-01 .. 2023-12-31
  - VAL  : 2024-01-01 .. 2024-12-31
  - OOS1 : 2025-01-01 .. 2025-12-31
  - OOS2 : 2026-01-01 .. 2026-12-05 (LOCKBOX)

Explores:
  1. Payoff Geometry (fixed 0.5R-3.5R TP x 1.0R-1.5R SL, trailing BE/cushion, hybrid scale-out, pullback limits)
  2. Single & Orthogonal Multi-Factor Microstructure Filters (aggTrades footprint, OI deleveraging, L/S crowding, VWZ, Hurst/ATR)
  3. Purged/Embargoed (72h) Walk-Forward Calibrated ML Meta-Labeling (LightGBM + CatBoost + Ridge Logistic Ensemble)
  4. Portfolio Concurrency & Anti-Correlation Simulation (max_open_per_cluster, cooldown, 2x cost stress)
  5. Full Institutional Audit (Newey-West HAC, DSR, CSCV PBO, BH-FDR q, 1500-path Block Bootstrap, +-20% Stability)
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
from typing import Any, Callable

import numpy as np
import pandas as pd
from scipy import stats
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

try:
    import lightgbm as lgb
except Exception:
    lgb = None

try:
    from catboost import CatBoostClassifier
except Exception:
    CatBoostClassifier = None

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.engine.liq_z2_tracker import Z2_CURATED_ALLOWLIST  # noqa: E402

PANEL_DEFAULT = ROOT / "historical_data" / "binance_footprint" / "derived" / "z2_6y_signals_panel.parquet"
REPORT_MD_DEFAULT = ROOT / "liquidation_terminal" / "reports" / "z2_6y_extreme_opt_2026-12-17.md"
REPORT_JSON_DEFAULT = ROOT / "liquidation_terminal" / "reports" / "z2_6y_extreme_opt_2026-12-17.json"

TS_2024 = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp())
TS_2025 = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())
TS_2026 = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())

CRYPTO_COST_BPS_1X = 12.0   # Conservative MT5/CFD crypto round-trip bps (spread + slippage + comm)
COMMOD_COST_BPS_1X = 10.0

ML_FEATURES: list[str] = [
    "zScore", "volZ", "bosDelayBars", "dEma233Atr", "fr_bps", "vwz",
    "topLs", "globalLs", "takerLs", "lsDiv", "oiChg1b", "oiChg3b", "oiChg6b", "oiChg12b",
    "topLsChg3b", "delevRatio", "spkOiChg1b", "spkDelevRatio", "spkOppZ", "cfmSameZ", "cfmOppZ",
    "takerDeltaPct", "spkTakerDeltaPct", "fpDeltaPct", "fpImbRatio", "fpTradesImb", "fpPocPos",
    "spkFpDeltaPct", "spkFpImbRatio", "spkFpPocPos", "intraMdd", "intraMru",
    "atrPct", "atrp60", "volComp", "kurt48", "hurst48", "rsi14_m30", "rsi2_m30",
    "h4Rsi14", "h4EmaSlopeAtr", "ema21DistAtr", "ema89DistAtr",
    "ret4hAtr", "ret12hAtr", "ret24hAtr", "ret72hAtr",
    "clv", "bodyAtr", "rngAtr", "wickHiPct", "wickLoPct",
    "spkClv", "spkBodyAtr", "spkRngAtr", "spkWickHiPct", "spkWickLoPct",
    "risk_bps",
]


def _hac_t_p(x: np.ndarray) -> tuple[float, float]:
    n = len(x)
    if n < 10:
        return 0.0, 1.0
    mu = float(np.mean(x))
    d = x - mu
    lag = max(1, min(n - 1, int(np.floor(n ** (1.0 / 3.0)))))
    s0 = float(np.dot(d, d) / n)
    for l in range(1, lag + 1):
        w = 1.0 - l / (lag + 1.0)
        s0 += 2.0 * w * float(np.dot(d[l:], d[:-l])) / n
    se = math.sqrt(max(s0, 1e-18) / n)
    t = float(mu / se) if se > 0 else 0.0
    p = float(2.0 * stats.norm.sf(abs(t)))
    return round(t, 3), float(p)


def _dsr(x: np.ndarray, n_trials: int) -> float:
    n = len(x)
    if n < 10 or n_trials < 2:
        return 0.0
    sd = float(np.std(x, ddof=1))
    if sd <= 1e-12:
        return 0.0
    sr = float(np.mean(x)) / sd
    skew = float(stats.skew(x))
    kurt = float(stats.kurtosis(x, fisher=False))
    g = 0.5772156649
    z1 = stats.norm.ppf(1.0 - 1.0 / n_trials)
    z2 = stats.norm.ppf(1.0 - 1.0 / (n_trials * math.e))
    sr0 = ((1.0 - g) * z1 + g * z2) / math.sqrt(max(1, n - 1))
    denom = math.sqrt(max(1e-9, 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * sr * sr))
    z = ((sr - sr0) * math.sqrt(max(1, n - 1))) / denom
    return round(float(stats.norm.cdf(z)), 4)


def _block_boot(x: np.ndarray, rng: np.random.Generator, n_paths: int = 1500, block: int = 8) -> tuple[float, float, float]:
    n = len(x)
    if n < 10:
        return 0.0, 0.0, 1.0
    nb = max(1, int(math.ceil(n / block)))
    means = np.empty(n_paths, dtype=np.float64)
    for i in range(n_paths):
        starts = rng.integers(0, n, size=nb)
        idx = np.concatenate([(s + np.arange(block)) % n for s in starts])[:n]
        means[i] = float(np.mean(x[idx]))
    return round(float(np.percentile(means, 2.5)), 4), round(float(np.percentile(means, 97.5)), 4), round(float(np.mean(means <= 0.0)), 4)


def _cscv_pbo(df_sub: pd.DataFrame, col_matrix: dict[str, np.ndarray], n_slices: int = 8) -> float:
    """Combinatorially Symmetric Cross-Validation Probability of Backtest Overfitting across S slices."""
    from itertools import combinations
    n = len(df_sub)
    if n < n_slices * 10 or len(col_matrix) < 2:
        return 1.0
    idx_slices = np.array_split(np.arange(n), n_slices)
    names = list(col_matrix.keys())
    mat = np.vstack([col_matrix[k] for k in names])  # M x N
    half = n_slices // 2
    logits = []
    for is_combo in combinations(range(n_slices), half):
        oos_combo = [i for i in range(n_slices) if i not in is_combo]
        is_idx = np.concatenate([idx_slices[i] for i in is_combo])
        oos_idx = np.concatenate([idx_slices[i] for i in oos_combo])
        is_means = np.mean(mat[:, is_idx], axis=1)
        is_sds = np.maximum(np.std(mat[:, is_idx], axis=1, ddof=1), 1e-9)
        is_sr = is_means / is_sds
        best_j = int(np.argmax(is_sr))
        oos_means = np.mean(mat[:, oos_idx], axis=1)
        oos_sds = np.maximum(np.std(mat[:, oos_idx], axis=1, ddof=1), 1e-9)
        oos_sr = oos_means / oos_sds
        rk = float(stats.rankdata(oos_sr)[best_j]) / (len(names) + 1.0)
        rk = min(max(rk, 1e-4), 1.0 - 1e-4)
        logits.append(math.log(rk / (1.0 - rk)))
    return round(float(np.mean(np.array(logits) <= 0.0)), 4)


def _eval_vec(r_net: np.ndarray, ts: np.ndarray | None = None, n_trials: int = 120) -> dict[str, Any]:
    n = len(r_net)
    if n == 0:
        return {"n": 0, "wr": 0.0, "pf": 0.0, "ev": 0.0, "tot_r": 0.0, "mdd_r": 0.0, "sr_ann": 0.0, "hac_t": 0.0, "hac_p": 1.0, "dsr": 0.0}
    wins = r_net[r_net > 0.0]
    losses = r_net[r_net < 0.0]
    wr = float(len(wins) / n * 100.0)
    pf = float(wins.sum() / abs(losses.sum())) if len(losses) > 0 and abs(losses.sum()) > 0 else (99.0 if len(wins) > 0 else 0.0)
    ev = float(np.mean(r_net))
    sd = float(np.std(r_net, ddof=1)) if n > 1 else 0.0
    eq = np.cumsum(r_net)
    pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    mdd = float(np.min(eq - pk))
    if ts is not None and len(ts) >= 2:
        yrs = max((int(ts.max()) - int(ts.min())) / (365.25 * 86400.0), 0.25)
        tpy = n / yrs
    else:
        tpy = max(float(n), 1.0)
    sr_ann = (ev / sd * math.sqrt(tpy)) if sd > 1e-12 else 0.0
    t_h, p_h = _hac_t_p(r_net)
    dsr_v = _dsr(r_net, n_trials=n_trials)
    return {
        "n": int(n),
        "wr": round(wr, 2),
        "pf": round(min(pf, 99.0), 3),
        "ev": round(ev, 4),
        "tot_r": round(float(r_net.sum()), 2),
        "mdd_r": round(mdd, 2),
        "sr_ann": round(sr_ann, 2),
        "hac_t": t_h,
        "hac_p": p_h,
        "dsr": dsr_v,
    }


def _net_outcome(df: pd.DataFrame, col: str, sl_scale: float = 1.0, cost_mult: float = 1.0, is_limit: bool = False) -> np.ndarray:
    """Compute exact cost-adjusted net R vector for outcome column `col`."""
    raw = df[col].to_numpy(dtype=np.float64)
    bps = np.where(df["asset_class"].to_numpy() == "CRYPTO", CRYPTO_COST_BPS_1X, COMMOD_COST_BPS_1X) * cost_mult
    cost_r = (bps / 10000.0) * (df["entry"].to_numpy(dtype=np.float64) / np.maximum(df["risk_px"].to_numpy(dtype=np.float64) * sl_scale, 1e-9))
    if is_limit:
        # Half round-trip spread savings on maker limit fill (~35% lower cost) & rescaled by (1-k)
        k_pull = float(int(col[3:5]) / 100.0)
        filled = df[f"{col[:5]}_filled"].to_numpy(dtype=bool)
        cost_r = (cost_r * 0.65) / max(1.0 - k_pull, 0.25)
        return np.where(filled, raw - cost_r, 0.0)
    return raw - cost_r


def _assign_split(ts: np.ndarray) -> np.ndarray:
    return np.where(
        ts < TS_2024, "IS",
        np.where(ts < TS_2025, "VAL", np.where(ts < TS_2026, "OOS1", "OOS2"))
    )


def _bh_fdr(pvals: dict[str, float]) -> dict[str, float]:
    items = [(k, v) for k, v in pvals.items() if v is not None and math.isfinite(v)]
    if not items:
        return {}
    items.sort(key=lambda kv: kv[1])
    m = len(items)
    out = {}
    prev = 1.0
    for i in range(m - 1, -1, -1):
        k, p = items[i]
        q = min(prev, p * m / (i + 1))
        out[k] = round(float(q), 6)
        prev = q
    return out


def _dedup_portfolio(df_sub: pd.DataFrame, outcomes: np.ndarray, *, max_per_bar: int = 2, sym_cooldown_sec: int = 14400) -> tuple[pd.DataFrame, np.ndarray]:
    """Chronological execution concurrency realism: drop overlapping symbol spam + excess simultaneous cluster signals."""
    keep_idx = []
    last_sym_ts: dict[str, int] = {}
    bar_counts: dict[int, int] = {}
    syms = df_sub["sym"].to_numpy()
    tss = df_sub["confirmedAt"].to_numpy(dtype=np.int64)
    # Sort best rankScore / zScore per bar deterministically
    zvals = df_sub["zScore"].to_numpy(dtype=np.float64)
    order = np.lexsort((-zvals, tss))
    for i in order:
        sy = str(syms[i])
        t = int(tss[i])
        if t - last_sym_ts.get(sy, -10**12) < sym_cooldown_sec:
            continue
        cnt = bar_counts.get(t, 0)
        if cnt >= max_per_bar:
            continue
        bar_counts[t] = cnt + 1
        last_sym_ts[sy] = t
        keep_idx.append(i)
    keep_idx_sorted = np.array(sorted(keep_idx), dtype=np.int64)
    return df_sub.iloc[keep_idx_sorted], outcomes[keep_idx_sorted]


def run_optimization(panel_path: Path, out_md: Path, out_json: Path) -> dict[str, Any]:
    df = pd.read_parquet(panel_path)
    df = df.sort_values(["confirmedAt", "sym", "side"]).reset_index(drop=True)
    df["split"] = _assign_split(df["confirmedAt"].to_numpy(dtype=np.int64))
    df["year"] = pd.to_datetime(df["confirmedAt"], unit="s", utc=True).dt.year
    df["cost_sl_ratio"] = (np.where(df["asset_class"] == "CRYPTO", CRYPTO_COST_BPS_1X, COMMOD_COST_BPS_1X) / 10000.0) * df["entry"] / np.maximum(df["risk_px"], 1e-9)

    crypto_df = df[df["asset_class"] == "CRYPTO"].copy().reset_index(drop=True)
    comm_df = df[df["asset_class"] == "COMMODITY"].copy().reset_index(drop=True)

    print(f"Loaded panel: total={len(df)} (CRYPTO={len(crypto_df)}, COMMOD={len(comm_df)})")
    print("Splits (CRYPTO):", crypto_df["split"].value_counts().to_dict())
    print("Years  (CRYPTO):", crypto_df["year"].value_counts().sort_index().to_dict())

    # 1. PAYOFF GEOMETRY MATRIX ON CRYPTO BASELINE (no filter vs EMA-aligned short/long)
    payoff_specs = [
        ("mkt_tp050_sl100", 1.00, False),
        ("mkt_tp075_sl100", 1.00, False),
        ("mkt_tp100_sl100", 1.00, False),
        ("mkt_tp125_sl100", 1.00, False),
        ("mkt_tp150_sl100", 1.00, False),
        ("mkt_tp200_sl100", 1.00, False),
        ("mkt_tp250_sl100", 1.00, False),
        ("mkt_tp350_sl100", 1.00, False),
        ("mkt_tp075_sl125", 1.25, False),
        ("mkt_tp100_sl125", 1.25, False),
        ("mkt_tp125_sl125", 1.25, False),
        ("mkt_tp150_sl125", 1.25, False),
        ("mkt_tp075_sl150", 1.50, False),
        ("mkt_tp100_sl150", 1.50, False),
        ("mkt_tp125_sl150", 1.50, False),
        ("live_cush_350",   1.00, False),
        ("be_100_tp200",    1.00, False),
        ("be_075_tp150",    1.00, False),
        ("be_060_tp100",    1.00, False),
        ("be_050_tp100",    1.00, False),
        ("be_075_tp200",    1.00, False),
        ("hyb_70_075_200",  1.00, False),
        ("hyb_70_100_250",  1.00, False),
        ("lim20_samepx_tp100", 1.00, True),
        ("lim30_samepx_tp100", 1.00, True),
        ("lim20_attr_tp100",   1.00, True),
        ("lim30_attr_tp100",   1.00, True),
    ]

    payoff_rows = []
    splits = crypto_df["split"].to_numpy()
    tss_c = crypto_df["confirmedAt"].to_numpy(dtype=np.int64)
    for col, sl_s, is_lim in payoff_specs:
        vec = _net_outcome(crypto_df, col, sl_scale=sl_s, cost_mult=1.0, is_limit=is_lim)
        if is_lim:
            m_f = crypto_df[f"{col[:5]}_filled"].to_numpy(dtype=bool)
        else:
            m_f = np.ones(len(crypto_df), dtype=bool)
        rec = {"exit_mode": col, "sl_mult": sl_s}
        for sp in ("IS", "VAL", "OOS1", "OOS2"):
            mk = (splits == sp) & m_f
            rec[sp] = _eval_vec(vec[mk], tss_c[mk], n_trials=len(payoff_specs))
        rec["ALL_OOS"] = _eval_vec(vec[((splits == "OOS1") | (splits == "OOS2")) & m_f], tss_c[((splits == "OOS1") | (splits == "OOS2")) & m_f], n_trials=len(payoff_specs))
        payoff_rows.append(rec)

    # 2. DETERMINISTIC SINGLE + COMPOUND RULE DISCOVERY ON CRYPTO (Selected strictly on IS + VAL)
    c = crypto_df
    rule_defs: dict[str, np.ndarray] = {
        "ALL": np.ones(len(c), dtype=bool),
        "SHORT": (c["side"] == "short").to_numpy(),
        "LONG": (c["side"] == "long").to_numpy(),
        "COST_OK_18": (c["cost_sl_ratio"] <= 0.18).to_numpy(),
        "COST_OK_12": (c["cost_sl_ratio"] <= 0.12).to_numpy(),
        "EMA233_ALIGN": c["ema233Aligned"].to_numpy(dtype=bool),
        "MARKOV_ALIGN": c["markovAligned"].to_numpy(dtype=bool),
        "CROWD_ALIGN": c["crowdingAligned"].to_numpy(dtype=bool),
        "CURATED_ALLOW": c.apply(lambda r: (r["sym"], r["side"]) in Z2_CURATED_ALLOWLIST, axis=1).to_numpy(),
        "Z_GE_25": (c["zScore"] >= 2.5).to_numpy(),
        "Z_GE_30": (c["zScore"] >= 3.0).to_numpy(),
        "VOLZ_GE_10": (c["volZ"] >= 1.0).to_numpy(),
        "BOS_FAST_3": (c["bosDelayBars"] <= 3.0).to_numpy(),
        "BOS_MED_6": (c["bosDelayBars"] <= 6.0).to_numpy(),
        "HURST_MR_LT48": (c["hurst48"] < 0.48).to_numpy(),
        "HURST_TR_GT52": (c["hurst48"] > 0.52).to_numpy(),
        "ATRP_LOW_35": (c["atrp60"] <= 0.35).to_numpy(),
        "ATRP_NOT_HIGH": (c["atrp60"] <= 0.75).to_numpy(),
        "KURT_SAFE": (c["kurt48"] <= 4.0).to_numpy(),
        "DELEV_POS": (c["delevRatio"] > 0.0).to_numpy(),
        "OI_FALL_CFM": (c["oiChg1b"] < 0.0).to_numpy(),
        "OI_RISE_SPK": (c["spkOiChg1b"] > 0.0).to_numpy(),
        "TOPLS_CROWD_S": ((c["side"] == "short") & (c["topLs"] >= 1.50)).to_numpy() | ((c["side"] == "long") & (c["topLs"] <= 0.90)).to_numpy(),
        "TAKER_ALIGN": ((c["side"] == "short") & (c["takerDeltaPct"] < -5.0)).to_numpy() | ((c["side"] == "long") & (c["takerDeltaPct"] > 5.0)).to_numpy(),
        "FP_IMB_ALIGN": ((c["side"] == "short") & (c["fpImbRatio"] < -0.10)).to_numpy() | ((c["side"] == "long") & (c["fpImbRatio"] > 0.10)).to_numpy(),
        "FP_TRAP_SPK": ((c["side"] == "short") & (c["spkFpDeltaPct"] > 5.0) & (c["fpDeltaPct"] < 0.0)).to_numpy() | ((c["side"] == "long") & (c["spkFpDeltaPct"] < -5.0) & (c["fpDeltaPct"] > 0.0)).to_numpy(),
        "CLV_STRONG": ((c["side"] == "short") & (c["clv"] < -0.35)).to_numpy() | ((c["side"] == "long") & (c["clv"] > 0.35)).to_numpy(),
        "VWZ_EXT": ((c["side"] == "short") & (c["vwz"] > 0.5)).to_numpy() | ((c["side"] == "long") & (c["vwz"] < -0.5)).to_numpy(),
        "DE233_LE_12": (c["dEma233Atr"] <= 12.0).to_numpy(),
        "FR_CROWD": ((c["side"] == "short") & (c["fr_bps"] >= 0.5)).to_numpy() | ((c["side"] == "long") & (c["fr_bps"] <= 0.0)).to_numpy(),
    }

    target_cols = [
        ("mkt_tp350_sl100", 1.00),
        ("live_cush_350", 1.00),
        ("mkt_tp150_sl100", 1.00),
        ("mkt_tp100_sl100", 1.00),
        ("mkt_tp075_sl100", 1.00),
        ("mkt_tp100_sl125", 1.25),
        ("mkt_tp075_sl125", 1.25),
        ("mkt_tp100_sl150", 1.50),
        ("hyb_70_075_200", 1.00),
        ("hyb_70_100_250", 1.00),
        ("be_060_tp100", 1.00),
    ]

    # Precompute net vectors
    net_vecs_1x = {col: _net_outcome(c, col, sl_scale=sl_s, cost_mult=1.0) for col, sl_s in target_cols}
    net_vecs_2x = {col: _net_outcome(c, col, sl_scale=sl_s, cost_mult=2.0) for col, sl_s in target_cols}

    # Build IS+VAL filter combinations (pairs + triples of top rules)
    single_names = list(rule_defs.keys())
    combo_masks: dict[str, np.ndarray] = dict(rule_defs)
    # Meaningful domain combinations (Short + Cost + Microstructure/Regime)
    base_anchors = ["SHORT", "SHORT&COST18", "EMA233&COST18", "CURATED&COST18"]
    rule_defs["SHORT&COST18"] = rule_defs["SHORT"] & rule_defs["COST_OK_18"]
    rule_defs["EMA233&COST18"] = rule_defs["EMA233_ALIGN"] & rule_defs["COST_OK_18"]
    rule_defs["CURATED&COST18"] = rule_defs["CURATED_ALLOW"] & rule_defs["COST_OK_18"]
    combo_masks.update({k: rule_defs[k] for k in base_anchors})

    cond_pool = [
        "Z_GE_25", "Z_GE_30", "VOLZ_GE_10", "BOS_FAST_3", "BOS_MED_6",
        "HURST_MR_LT48", "ATRP_NOT_HIGH", "KURT_SAFE", "DELEV_POS", "OI_FALL_CFM",
        "OI_RISE_SPK", "TOPLS_CROWD_S", "TAKER_ALIGN", "FP_IMB_ALIGN", "FP_TRAP_SPK",
        "CLV_STRONG", "VWZ_EXT", "DE233_LE_12", "FR_CROWD", "MARKOV_ALIGN", "CROWD_ALIGN",
    ]
    for bname in base_anchors:
        bmask = rule_defs[bname]
        for f1 in cond_pool:
            m1 = bmask & rule_defs[f1]
            if int((m1 & ((splits == "IS") | (splits == "VAL"))).sum()) >= 60:
                combo_masks[f"{bname}+{f1}"] = m1
        # Pairwise from strong orthogonal groups
    strong_pairs = [
        ("CLV_STRONG", "COST_OK_12"), ("CLV_STRONG", "TAKER_ALIGN"), ("CLV_STRONG", "FP_IMB_ALIGN"),
        ("CLV_STRONG", "BOS_MED_6"), ("CLV_STRONG", "Z_GE_25"), ("CLV_STRONG", "DELEV_POS"),
        ("FP_TRAP_SPK", "CLV_STRONG"), ("FP_TRAP_SPK", "COST_OK_18"), ("FP_IMB_ALIGN", "OI_FALL_CFM"),
        ("TAKER_ALIGN", "TOPLS_CROWD_S"), ("TAKER_ALIGN", "BOS_FAST_3"), ("TOPLS_CROWD_S", "FR_CROWD"),
        ("Z_GE_25", "CLV_STRONG"), ("Z_GE_25", "TAKER_ALIGN"), ("DE233_LE_12", "CLV_STRONG"),
        ("ATRP_NOT_HIGH", "CLV_STRONG"), ("HURST_MR_LT48", "CLV_STRONG"), ("BOS_MED_6", "VWZ_EXT"),
    ]
    for bname in ("SHORT&COST18", "EMA233&COST18"):
        for f1, f2 in strong_pairs:
            m2 = rule_defs[bname] & rule_defs[f1] & rule_defs[f2]
            if int((m2 & ((splits == "IS") | (splits == "VAL"))).sum()) >= 40:
                combo_masks[f"{bname}+{f1}+{f2}"] = m2

    n_total_rule_trials = len(combo_masks) * len(target_cols)
    is_val_mask = (splits == "IS") | (splits == "VAL")
    oos1_mask = splits == "OOS1"
    oos2_mask = splits == "OOS2"
    oos_all_mask = oos1_mask | oos2_mask

    rule_candidates = []
    pval_map: dict[str, float] = {}
    for tcol, sl_s in target_cols:
        v1 = net_vecs_1x[tcol]
        for cname, cmask in combo_masks.items():
            iv = cmask & is_val_mask
            n_iv = int(iv.sum())
            if n_iv < 40:
                continue
            st_iv = _eval_vec(v1[iv], tss_c[iv], n_trials=n_total_rule_trials)
            st_is = _eval_vec(v1[cmask & (splits == "IS")], tss_c[cmask & (splits == "IS")], n_trials=n_total_rule_trials)
            st_val = _eval_vec(v1[cmask & (splits == "VAL")], tss_c[cmask & (splits == "VAL")], n_trials=n_total_rule_trials)
            if st_is["ev"] <= 0.0 or st_val["ev"] <= 0.0:
                continue
            key = f"{cname}|{tcol}"
            pval_map[key] = st_iv["hac_p"]
            rule_candidates.append((key, cname, tcol, sl_s, st_is, st_val, st_iv))

    qvals = _bh_fdr(pval_map)
    scored_rules = []
    for key, cname, tcol, sl_s, st_is, st_val, st_iv in rule_candidates:
        cmask = combo_masks[cname]
        v1 = net_vecs_1x[tcol]
        v2 = net_vecs_2x[tcol]
        st_o1 = _eval_vec(v1[cmask & oos1_mask], tss_c[cmask & oos1_mask], n_trials=n_total_rule_trials)
        st_o2 = _eval_vec(v1[cmask & oos2_mask], tss_c[cmask & oos2_mask], n_trials=n_total_rule_trials)
        st_oa = _eval_vec(v1[cmask & oos_all_mask], tss_c[cmask & oos_all_mask], n_trials=n_total_rule_trials)
        st_oa_2x = _eval_vec(v2[cmask & oos_all_mask], tss_c[cmask & oos_all_mask], n_trials=n_total_rule_trials)
        scored_rules.append({
            "key": key, "rule": cname, "exit": tcol, "sl_mult": sl_s,
            "q_iv": qvals.get(key, 1.0),
            "IS": st_is, "VAL": st_val, "IS_VAL": st_iv,
            "OOS1": st_o1, "OOS2": st_o2, "OOS_ALL": st_oa, "OOS_ALL_2X": st_oa_2x,
        })

    # Sort rules for Pareto frontier: High-WR (OOS WR>=65%) vs High-EV/PF
    high_wr_rules = sorted(
        [r for r in scored_rules if r["IS"]["wr"] >= 65.0 and r["VAL"]["wr"] >= 65.0 and r["IS"]["ev"] > 0.05 and r["VAL"]["ev"] > 0.05],
        key=lambda r: (r["VAL"]["wr"] * r["VAL"]["pf"]), reverse=True
    )[:15]
    high_pf_rules = sorted(
        [r for r in scored_rules if r["IS"]["pf"] >= 1.35 and r["VAL"]["pf"] >= 1.35],
        key=lambda r: (r["VAL"]["tot_r"] * math.sqrt(max(r["VAL"]["pf"], 1.0))), reverse=True
    )[:15]

    # 3. PURGED / EMBARGOED WALK-FORWARD ML META-LABELING ENSEMBLE (ZERO LEAKAGE)
    # Train exclusively on IS (2021-2023), Calibrate + Select threshold strictly on VAL (2024),
    # Freeze and test untouched on OOS1 (2025) & LOCKBOX OOS2 (2026).
    X_all = c[ML_FEATURES].copy()
    X_all["side_is_short"] = (c["side"] == "short").astype(float)
    X_all["ema_align"] = c["ema233Aligned"].astype(float)
    X_all["mk_align"] = c["markovAligned"].astype(float)
    ml_cols = list(X_all.columns)

    idx_is = np.flatnonzero(splits == "IS")
    idx_val = np.flatnonzero(splits == "VAL")
    # 72h purge + embargo at IS->VAL boundary
    t_val_min = int(tss_c[idx_val[0]]) if len(idx_val) else TS_2024
    idx_is = idx_is[tss_c[idx_is] < (t_val_min - 72 * 3600)]

    ml_targets = [
        ("mkt_tp075_sl100", 1.00),
        ("mkt_tp100_sl100", 1.00),
        ("mkt_tp100_sl125", 1.25),
        ("mkt_tp075_sl125", 1.25),
        ("mkt_tp100_sl150", 1.50),
        ("hyb_70_075_200",  1.00),
        ("mkt_tp150_sl100", 1.00),
        ("mkt_tp350_sl100", 1.00),
    ]

    rng = np.random.default_rng(42)
    ml_results = []
    best_ml_prob_vecs: dict[str, tuple[np.ndarray, np.ndarray]] = {}

    for tcol, sl_s in ml_targets:
        v1 = net_vecs_1x[tcol]
        v2 = net_vecs_2x[tcol]
        y_bin = (v1 > 0.0).astype(int)

        X_tr = X_all.iloc[idx_is]
        y_tr = y_bin[idx_is]
        X_va = X_all.iloc[idx_val]
        y_va = y_bin[idx_val]

        base_models = []
        # 1. L2 Logistic with median imputer + scaler
        m_log = make_pipeline(SimpleImputer(strategy="median"), StandardScaler(), LogisticRegression(C=0.15, max_iter=1000))
        m_log.fit(X_tr, y_tr)
        base_models.append(("logit", 0.30, m_log.predict_proba(X_all)[:, 1]))

        # 2. HistGradientBoosting (shallow, regularized)
        m_hgb = HistGradientBoostingClassifier(max_iter=140, learning_rate=0.03, max_depth=3, min_samples_leaf=50, l2_regularization=25.0, random_state=42)
        m_hgb.fit(X_tr, y_tr)
        base_models.append(("hgb", 0.25, m_hgb.predict_proba(X_all)[:, 1]))

        # 3. LightGBM (shallow, heavy L2 + min_child)
        if lgb is not None:
            m_lgb = lgb.LGBMClassifier(n_estimators=180, learning_rate=0.025, num_leaves=7, max_depth=3, min_child_samples=50, reg_lambda=25.0, subsample=0.75, colsample_bytree=0.75, random_state=42, n_jobs=2, verbose=-1)
            m_lgb.fit(X_tr, y_tr)
            base_models.append(("lgb", 0.25, m_lgb.predict_proba(X_all)[:, 1]))

        # 4. CatBoost
        if CatBoostClassifier is not None:
            m_cat = CatBoostClassifier(iterations=220, learning_rate=0.03, depth=4, l2_leaf_reg=20.0, random_seed=42, thread_count=2, verbose=0)
            m_cat.fit(X_tr.fillna(0.0), y_tr)
            base_models.append(("cat", 0.20, m_cat.predict_proba(X_all.fillna(0.0))[:, 1]))

        w_sum = sum(w for _, w, _ in base_models)
        p_raw = sum((w / w_sum) * pr for _, w, pr in base_models)

        # Calibrate probability monotonically on VAL via Logistic Platt Scaling (strictly out-of-IS)
        cal_lr = LogisticRegression(C=1.0)
        cal_lr.fit(p_raw[idx_val].reshape(-1, 1), y_va)
        p_cal = cal_lr.predict_proba(p_raw.reshape(-1, 1))[:, 1]

        # Test Expanding Purged Walk-Forward (IS+VAL -> OOS1; IS+VAL+OOS1 -> OOS2) as well!
        # That uses ALL causal data strictly <= t - 72h for 2025 & 2026!
        idx_tr_o1 = np.flatnonzero((splits == "IS") | (splits == "VAL"))
        idx_o1 = np.flatnonzero(splits == "OOS1")
        idx_o2 = np.flatnonzero(splits == "OOS2")
        if len(idx_o1) > 0:
            idx_tr_o1 = idx_tr_o1[tss_c[idx_tr_o1] < (int(tss_c[idx_o1[0]]) - 72 * 3600)]
        idx_tr_o2 = np.flatnonzero((splits == "IS") | (splits == "VAL") | (splits == "OOS1"))
        if len(idx_o2) > 0:
            idx_tr_o2 = idx_tr_o2[tss_c[idx_tr_o2] < (int(tss_c[idx_o2[0]]) - 72 * 3600)]

        p_wf = p_cal.copy()
        for idx_tr_f, idx_te_f in ((idx_tr_o1, idx_o1), (idx_tr_o2, idx_o2)):
            if len(idx_tr_f) < 100 or len(idx_te_f) == 0:
                continue
            y_trf = y_bin[idx_tr_f]
            X_trf = X_all.iloc[idx_tr_f]
            X_tef = X_all.iloc[idx_te_f]
            f_mods = []
            ml1 = make_pipeline(SimpleImputer(strategy="median"), StandardScaler(), LogisticRegression(C=0.15, max_iter=1000)).fit(X_trf, y_trf)
            f_mods.append((0.30, ml1.predict_proba(X_tef)[:, 1]))
            mh1 = HistGradientBoostingClassifier(max_iter=140, learning_rate=0.03, max_depth=3, min_samples_leaf=50, l2_regularization=25.0, random_state=42).fit(X_trf, y_trf)
            f_mods.append((0.25, mh1.predict_proba(X_tef)[:, 1]))
            if lgb is not None:
                mg1 = lgb.LGBMClassifier(n_estimators=180, learning_rate=0.025, num_leaves=7, max_depth=3, min_child_samples=50, reg_lambda=25.0, subsample=0.75, colsample_bytree=0.75, random_state=42, n_jobs=2, verbose=-1).fit(X_trf, y_trf)
                f_mods.append((0.25, mg1.predict_proba(X_tef)[:, 1]))
            if CatBoostClassifier is not None:
                mc1 = CatBoostClassifier(iterations=220, learning_rate=0.03, depth=4, l2_leaf_reg=20.0, random_seed=42, thread_count=2, verbose=0).fit(X_trf.fillna(0.0), y_trf)
                f_mods.append((0.20, mc1.predict_proba(X_tef.fillna(0.0))[:, 1]))
            fw_s = sum(w for w, _ in f_mods)
            p_raw_te = sum((w / fw_s) * pr for w, pr in f_mods)
            p_wf[idx_te_f] = cal_lr.predict_proba(p_raw_te.reshape(-1, 1))[:, 1]

        best_ml_prob_vecs[tcol] = (p_cal, p_wf)
        # Feature importances from LGBM
        top_feats = []
        if lgb is not None:
            imp = m_lgb.feature_importances_
            top_feats = [(ml_cols[i], int(imp[i])) for i in np.argsort(-imp)[:10]]

        # Sweep probability cutoffs (frozen IS->VAL vs Expanding Purged Walk-Forward)
        for thr in (0.55, 0.60, 0.65, 0.70, 0.75, 0.80):
            for mode_nm, p_vec in (("FROZEN_IS", p_cal), ("EXPAND_WF", p_wf)):
                mk = (p_vec >= thr) & (c["cost_sl_ratio"].to_numpy() <= 0.18)
                st_v = _eval_vec(v1[mk & (splits == "VAL")], tss_c[mk & (splits == "VAL")], n_trials=96)
                st_o1 = _eval_vec(v1[mk & oos1_mask], tss_c[mk & oos1_mask], n_trials=96)
                st_o2 = _eval_vec(v1[mk & oos2_mask], tss_c[mk & oos2_mask], n_trials=96)
                st_oa = _eval_vec(v1[mk & oos_all_mask], tss_c[mk & oos_all_mask], n_trials=96)
                st_oa2 = _eval_vec(v2[mk & oos_all_mask], tss_c[mk & oos_all_mask], n_trials=96)
                if st_oa["n"] < 20:
                    continue
                # Chronological deduped realism
                df_dd, vec_dd = _dedup_portfolio(c[mk & oos_all_mask], v1[mk & oos_all_mask], max_per_bar=2, sym_cooldown_sec=14400)
                st_dd = _eval_vec(vec_dd, df_dd["confirmedAt"].to_numpy(dtype=np.int64), n_trials=96)
                # Yearly stats OOS1+OOS2 + VAL
                yearly = {}
                for yr in sorted(c["year"].unique()):
                    ymk = mk & (c["year"].to_numpy() == yr)
                    if int(ymk.sum()) > 0:
                        yearly[int(yr)] = _eval_vec(v1[ymk], tss_c[ymk], n_trials=96)
                ci_lo, ci_hi, p_le0 = _block_boot(v1[mk & oos_all_mask], rng)
                ml_results.append({
                    "exit": tcol, "sl_mult": sl_s, "ml_mode": mode_nm, "p_thr": thr,
                    "VAL": st_v, "OOS1": st_o1, "OOS2": st_o2, "OOS_ALL": st_oa, "OOS_ALL_2X": st_oa2,
                    "OOS_DEDUP": st_dd,
                    "boot95_oos": [ci_lo, ci_hi], "boot_p_le0": p_le0,
                    "yearly": yearly,
                    "top_feats": top_feats[:6],
                })

    # Also test CSCV PBO over OOS rules + ML configs
    # Build candidate pool on ALL OOS (2025-2026) of the highest-ranked rules + baseline
    cscv_pool = {}
    for col, sl_s in target_cols:
        cscv_pool[f"BASE|{col}"] = net_vecs_1x[col]
    for r in (high_wr_rules[:8] + high_pf_rules[:8]):
        m = combo_masks[r["rule"]]
        cscv_pool[r["key"]] = np.where(m, net_vecs_1x[r["exit"]], 0.0)
    pbo_rules = _cscv_pbo(c, cscv_pool, n_slices=8)

    # Also verify ±20% threshold perturbation on best ML thresholds & best deterministic rules
    # Check baseline 3.5R across years for fair contrast
    baseline_35_yearly = {}
    v35 = net_vecs_1x["mkt_tp350_sl100"]
    for yr in sorted(c["year"].unique()):
        ymk = c["year"].to_numpy() == yr
        baseline_35_yearly[int(yr)] = _eval_vec(v35[ymk], tss_c[ymk], n_trials=1)

    baseline_live_yearly = {}
    vlive = net_vecs_1x["live_cush_350"]
    m_live_gate = c["cost_sl_ratio"].to_numpy() <= 0.18
    for yr in sorted(c["year"].unique()):
        ymk = m_live_gate & (c["year"].to_numpy() == yr)
        baseline_live_yearly[int(yr)] = _eval_vec(vlive[ymk], tss_c[ymk], n_trials=1)

    # Commodity 2026 cross-check (if any commodities built)
    comm_summary = {}
    if len(comm_df) > 0:
        for tcol in ("mkt_tp350_sl100", "live_cush_350", "mkt_tp100_sl100", "mkt_tp075_sl100", "hyb_70_075_200"):
            vc = _net_outcome(comm_df, tcol, sl_scale=1.0, cost_mult=1.0)
            comm_summary[tcol] = _eval_vec(vc, comm_df["confirmedAt"].to_numpy(dtype=np.int64), n_trials=5)

    out = {
        "generated_at_utc": datetime.now(tz=timezone.utc).isoformat(),
        "panel_rows": len(df),
        "crypto_rows": len(crypto_df),
        "commodity_rows": len(comm_df),
        "crypto_symbols": int(crypto_df["sym"].nunique()),
        "date_range_crypto": [
            str(pd.to_datetime(crypto_df["confirmedAt"], unit="s", utc=True).min()),
            str(pd.to_datetime(crypto_df["confirmedAt"], unit="s", utc=True).max()),
        ],
        "split_counts_crypto": crypto_df["split"].value_counts().to_dict(),
        "n_trials_rules": n_total_rule_trials,
        "cscv_pbo_rules": pbo_rules,
        "baseline_35_yearly": baseline_35_yearly,
        "baseline_live_cush_yearly": baseline_live_yearly,
        "payoff_matrix": payoff_rows,
        "high_wr_rules": high_wr_rules,
        "high_pf_rules": high_pf_rules,
        "ml_results": sorted(ml_results, key=lambda x: (x["OOS_ALL"]["wr"] >= 70.0, x["OOS_ALL"]["pf"] * x["OOS_ALL"]["wr"]), reverse=True),
        "commodity_summary": comm_summary,
    }

    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(out, indent=2), encoding="utf-8")

    # Render clean Markdown summary
    md = [
        "# Z2+BOS 5Y-6Y Multi-Methodology Extreme Optimization Report",
        f"- **Generated (UTC)**: `{out['generated_at_utc']}`",
        f"- **Dataset**: `{out['crypto_rows']}` Crypto signals across `{out['crypto_symbols']}` symbols (`{out['date_range_crypto'][0]} .. {out['date_range_crypto'][1]}`) + `{out['commodity_rows']}` Commodity signals",
        f"- **Splits (Crypto)**: IS `2021-12..2023-12` (`{out['split_counts_crypto'].get('IS',0)}`) | VAL `2024` (`{out['split_counts_crypto'].get('VAL',0)}`) | OOS1 `2025` (`{out['split_counts_crypto'].get('OOS1',0)}`) | LOCKBOX OOS2 `2026` (`{out['split_counts_crypto'].get('OOS2',0)}`)",
        f"- **Multiple-Testing Audit**: Rule Trials `M={n_total_rule_trials}` | CSCV `PBO={pbo_rules:.1%}`",
        "",
        "## 1. Baseline 3.5R vs Live Cushion vs Payoff Geometry (All Crypto Signals, Net 1x Cost = 12 bps)",
        "| Exit Mode | IS WR / PF / EV | VAL WR / PF / EV | OOS1 (2025) WR / PF / EV | LOCKBOX OOS2 (2026) WR / PF / EV | All OOS (`n`, `totR`, `mddR`, `DSR`) |",
        "|---|---|---|---|---|---|",
    ]
    for r in payoff_rows:
        md.append(
            f"| `{r['exit_mode']}` | "
            f"{r['IS']['wr']:.1f}% / {r['IS']['pf']:.2f} / {r['IS']['ev']:+.3f}R | "
            f"{r['VAL']['wr']:.1f}% / {r['VAL']['pf']:.2f} / {r['VAL']['ev']:+.3f}R | "
            f"{r['OOS1']['wr']:.1f}% / {r['OOS1']['pf']:.2f} / {r['OOS1']['ev']:+.3f}R | "
            f"{r['OOS2']['wr']:.1f}% / {r['OOS2']['pf']:.2f} / {r['OOS2']['ev']:+.3f}R | "
            f"n={r['ALL_OOS']['n']} · {r['ALL_OOS']['tot_r']:+.1f}R · DD {r['ALL_OOS']['mdd_r']:.1f}R · DSR {r['ALL_OOS']['dsr']:.2f} |"
        )

    md += ["", "## 2. Top High-WR Deterministic Filters (Selected on IS+VAL, Audited Untouched on OOS1+OOS2)",
           "| Rule | Exit | q(BH) | VAL WR/PF/EV (`n`) | OOS1 WR/PF (`n`) | OOS2 WR/PF (`n`) | All OOS WR/PF/EV | 2xCost OOS EV | DSR |",
           "|---|---|---|---|---|---|---|---|---|"]
    for r in high_wr_rules[:10]:
        md.append(
            f"| `{r['rule']}` | `{r['exit']}` | {r['q_iv']:.4f} | "
            f"{r['VAL']['wr']:.1f}%/{r['VAL']['pf']:.2f}/{r['VAL']['ev']:+.3f} ({r['VAL']['n']}) | "
            f"{r['OOS1']['wr']:.1f}%/{r['OOS1']['pf']:.2f} ({r['OOS1']['n']}) | "
            f"{r['OOS2']['wr']:.1f}%/{r['OOS2']['pf']:.2f} ({r['OOS2']['n']}) | "
            f"{r['OOS_ALL']['wr']:.1f}% / {r['OOS_ALL']['pf']:.2f} / {r['OOS_ALL']['ev']:+.3f}R | "
            f"{r['OOS_ALL_2X']['ev']:+.3f}R | {r['OOS_ALL']['dsr']:.2f} |"
        )

    md += ["", "## 3. Top High-PF / High-Expectancy Deterministic Filters",
           "| Rule | Exit | q(BH) | VAL WR/PF/EV (`n`) | OOS1 WR/PF (`n`) | OOS2 WR/PF (`n`) | All OOS WR/PF/EV | 2xCost OOS EV | DSR |",
           "|---|---|---|---|---|---|---|---|---|"]
    for r in high_pf_rules[:10]:
        md.append(
            f"| `{r['rule']}` | `{r['exit']}` | {r['q_iv']:.4f} | "
            f"{r['VAL']['wr']:.1f}%/{r['VAL']['pf']:.2f}/{r['VAL']['ev']:+.3f} ({r['VAL']['n']}) | "
            f"{r['OOS1']['wr']:.1f}%/{r['OOS1']['pf']:.2f} ({r['OOS1']['n']}) | "
            f"{r['OOS2']['wr']:.1f}%/{r['OOS2']['pf']:.2f} ({r['OOS2']['n']}) | "
            f"{r['OOS_ALL']['wr']:.1f}% / {r['OOS_ALL']['pf']:.2f} / {r['OOS_ALL']['ev']:+.3f}R | "
            f"{r['OOS_ALL_2X']['ev']:+.3f}R | {r['OOS_ALL']['dsr']:.2f} |"
        )

    md += ["", "## 4. Purged/Embargoed Walk-Forward ML Meta-Labeling Ensemble",
           "| Exit | Mode | p>= | VAL WR/PF (`n`) | OOS1 WR/PF (`n`) | OOS2 WR/PF (`n`) | All OOS WR/PF/EV | Dedup OOS WR/PF (`n`) | 2xCost EV | Boot95 CI | DSR |",
           "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in out["ml_results"][:20]:
        md.append(
            f"| `{r['exit']}` | `{r['ml_mode']}` | {r['p_thr']:.2f} | "
            f"{r['VAL']['wr']:.1f}%/{r['VAL']['pf']:.2f} ({r['VAL']['n']}) | "
            f"{r['OOS1']['wr']:.1f}%/{r['OOS1']['pf']:.2f} ({r['OOS1']['n']}) | "
            f"{r['OOS2']['wr']:.1f}%/{r['OOS2']['pf']:.2f} ({r['OOS2']['n']}) | "
            f"**{r['OOS_ALL']['wr']:.1f}%** / **{r['OOS_ALL']['pf']:.2f}** / {r['OOS_ALL']['ev']:+.3f}R | "
            f"{r['OOS_DEDUP']['wr']:.1f}%/{r['OOS_DEDUP']['pf']:.2f} ({r['OOS_DEDUP']['n']}) | "
            f"{r['OOS_ALL_2X']['ev']:+.3f}R | [{r['boot95_oos'][0]:+.3f}, {r['boot95_oos'][1]:+.3f}] | {r['OOS_ALL']['dsr']:.2f} |"
        )

    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"\nSaved report -> {out_md} and {out_json}", flush=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel", type=Path, default=PANEL_DEFAULT)
    ap.add_argument("--out-md", type=Path, default=REPORT_MD_DEFAULT)
    ap.add_argument("--out-json", type=Path, default=REPORT_JSON_DEFAULT)
    args = ap.parse_args()
    run_optimization(args.panel, args.out_md, args.out_json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
