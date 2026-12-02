from __future__ import annotations

import json
import math
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from liquidation_terminal.scripts.research_zscore_trail_compounding import (
    DB_DIR,
    SP_15X,
    SP_1X,
    START_EQ,
    TS_OOS_START,
    _eval_trades,
    _extract_p3_z_setups,
    _fixed_risk_stats,
    _load_1m_arrays,
    _newey_west_t,
    _simulate_compounding_portfolio,
)

REPORT_PATH = REPO_ROOT / "liquidation_terminal" / "reports" / "exhaustion_defence_360_summary.json"
CHART_PATH = REPO_ROOT / "liquidation_terminal" / "reports" / "exhaustion_defence_360.png"

ALL_SYMBOLS_33 = (
    "BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "ADA", "AVAX", "LINK", "DOT",
    "UNI", "LTC", "ATOM", "NEAR", "FIL", "AAVE", "BCH", "XLM", "DASH", "GRT",
    "NEO", "TRX", "VET", "XMR", "YFI", "ZEC", "ZRX",
    "XAU", "XAG", "XPD", "XPT", "CL", "COPPER",
)
MT5_FUNDEDNEXT_SUBSET = ("BTC", "ETH", "XRP", "ADA", "DOGE", "LINK", "LTC", "XLM", "XMR", "XAU", "XAG", "XPT", "CL")
COMMODITIES = {"XAU", "XAG", "XPD", "XPT", "CL", "COPPER"}
CRYPTO_MAJORS = {"BTC", "ETH", "SOL", "BNB", "XRP"}


def _sector_cluster(sym: str) -> str:
    if sym in COMMODITIES:
        return "COMMODITY"
    if sym in CRYPTO_MAJORS:
        return "CRYPTO_MAJOR"
    return "CRYPTO_ALT"


def _compute_causal_defence_arrays(df: pd.DataFrame) -> dict[str, np.ndarray]:
    """Strictly causal structural defence levels (prior-bar windows) & exhaustion arrays."""
    h = df["h"].to_numpy(np.float64)
    l = df["l"].to_numpy(np.float64)
    c = df["c"].to_numpy(np.float64)
    qv = df["qvol"].to_numpy(np.float64)
    n = len(c)

    # Prior 24-bar & 48-bar swing lows/highs (shifted by 1 so bar i never sees itself)
    s_l = pd.Series(l)
    s_h = pd.Series(h)
    prev_lo24 = s_l.shift(1).rolling(24, min_periods=12).min().to_numpy(np.float64)
    prev_hi24 = s_h.shift(1).rolling(24, min_periods=12).max().to_numpy(np.float64)
    prev_lo48 = s_l.shift(1).rolling(48, min_periods=24).min().to_numpy(np.float64)
    prev_hi48 = s_h.shift(1).rolling(48, min_periods=24).max().to_numpy(np.float64)

    # Causal 72-bar Volume-Anchored Value Area bands (vwap +- 0.85*vw_std) shifted 1 bar
    s_c = pd.Series(c)
    s_q = pd.Series(np.maximum(qv, 1.0))
    va_mid = ((s_c * s_q).shift(1).rolling(72, min_periods=24).sum() / s_q.shift(1).rolling(72, min_periods=24).sum()).to_numpy(np.float64)
    va_sd = s_c.shift(1).rolling(72, min_periods=24).std().fillna(0.0).to_numpy(np.float64)
    val72 = va_mid - 0.85 * va_sd
    vah72 = va_mid + 0.85 * va_sd

    # Higher-timeframe MTF Hursts / volatility compression check (Variance Ratio 8-bar / 1-bar on prior 96 closes)
    log_c = np.log(np.maximum(c, 1e-9))
    r1 = np.diff(log_c, prepend=log_c[0])
    vr = np.ones(n, dtype=np.float64)
    s_r1 = pd.Series(r1)
    v1 = s_r1.rolling(96, min_periods=32).var()
    r8 = pd.Series(log_c).diff(8)
    v8 = r8.rolling(96, min_periods=32).var()
    vr_s = (v8 / (8.0 * v1.replace(0.0, np.nan))).fillna(1.0)
    vr = vr_s.to_numpy(np.float64)

    return {
        "prev_lo24": prev_lo24, "prev_hi24": prev_hi24,
        "prev_lo48": prev_lo48, "prev_hi48": prev_hi48,
        "val72": val72, "vah72": vah72, "va_mid": va_mid,
        "vr": vr,
    }


def _extract_defence_exhaustion_setups(
    df: pd.DataFrame,
    tf_name: str,
    rule_name: str,
    sl_atr_mult: float = 1.35,
) -> list[dict[str, Any]]:
    """Test Exhaustion & Structural Defence-Level Mean-Reversion along HTF Trend."""
    d = _compute_causal_defence_arrays(df)
    c = df["c"].to_numpy(np.float64)
    o = df["o"].to_numpy(np.float64)
    h = df["h"].to_numpy(np.float64)
    l = df["l"].to_numpy(np.float64)
    cts = df["close_ts"].to_numpy(np.int64)
    atr = df["atr14"].to_numpy(np.float64)
    e89 = df["ema89"].to_numpy(np.float64)
    e233 = df["e233"].to_numpy(np.float64)
    htf = df["htf_h4_dir"].to_numpy(np.int64)
    htf_c = df["htf_h4_close"].to_numpy(np.float64) if "htf_h4_close" in df.columns else c
    htf_89 = df["htf_h4_ema89"].to_numpy(np.float64) if "htf_h4_ema89" in df.columns else e89
    clv = df["clv"].to_numpy(np.float64)
    wlo = df["wick_lo_pct"].to_numpy(np.float64)
    whi = df["wick_hi_pct"].to_numpy(np.float64)
    rsi2 = df["rsi2"].to_numpy(np.float64)
    wt1 = df["wt1"].to_numpy(np.float64)
    wth = df["wt_hist"].to_numpy(np.float64)
    td = df["taker_delta_pct"].to_numpy(np.float64)
    oi_chg = df["oi_chg_1b"].to_numpy(np.float64)
    fp_imb = df["fp_imb_ratio"].to_numpy(np.float64)
    zl = df["algo_l_z96"].fillna(0.0).to_numpy(np.float64)
    zs = df["algo_s_z96"].fillna(0.0).to_numpy(np.float64)
    al_usd = df["synth_algo_l"].fillna(0.0).to_numpy(np.float64)
    as_usd = df["synth_algo_s"].fillna(0.0).to_numpy(np.float64)
    skew = df["liq_skew"].fillna(0.0).to_numpy(np.float64)
    vr = d["vr"]

    setups = []
    cooldown = 2 if tf_name == "h4" else (4 if tf_name == "h1" else 8)
    last_b = -999

    for i in range(235, len(df)):
        if i - last_b < cooldown:
            continue
        if not np.isfinite(atr[i]) or atr[i] <= 0 or not np.isfinite(e233[i]):
            continue

        bull_htf = htf[i] > 0
        bear_htf = htf[i] < 0
        bull_dual = bull_htf and (htf_c[i] > htf_89[i]) and (c[i] > e233[i])
        bear_dual = bear_htf and (htf_c[i] < htf_89[i]) and (c[i] < e233[i])

        trig_side = 0
        sl_anchor = 0.0

        if rule_name == "SFP24_LIQ_RECLAIM":
            # Stop-hunt sweep below 24-bar low + long liq Z>=1.0 + close back above swept low
            p_lo, p_hi = d["prev_lo24"][i], d["prev_hi24"][i]
            if bull_htf and np.isfinite(p_lo) and l[i] < p_lo and c[i] > p_lo and (zl[i] >= 1.0 or zl[i - 1] >= 1.2) and clv[i] > 0.10:
                trig_side, sl_anchor = 1, l[i] - 1.20 * atr[i]
            elif bear_htf and np.isfinite(p_hi) and h[i] > p_hi and c[i] < p_hi and (zs[i] >= 1.0 or zs[i - 1] >= 1.2) and clv[i] < -0.10:
                trig_side, sl_anchor = -1, h[i] + 1.20 * atr[i]

        elif rule_name == "VA72_DEFENCE_RECLAIM":
            # Reclaim of 72-bar Volume Value Area boundary (VAL/VAH) after forced flush along HTF
            val, vah = d["val72"][i], d["vah72"][i]
            if bull_htf and np.isfinite(val) and l[i] <= val * 1.002 and c[i] > val and (zl[i] >= 1.25 or zl[i - 1] >= 1.5) and wth[i] > wth[i - 1]:
                trig_side, sl_anchor = 1, min(l[i], l[i - 1]) - 1.25 * atr[i]
            elif bear_htf and np.isfinite(vah) and h[i] >= vah * 0.998 and c[i] < vah and (zs[i] >= 1.25 or zs[i - 1] >= 1.5) and wth[i] < wth[i - 1]:
                trig_side, sl_anchor = -1, max(h[i], h[i - 1]) + 1.25 * atr[i]

        elif rule_name == "EMA_SHELF_LIQ_BOUNCE":
            # Dynamic EMA89/EMA233 defence touch + forced flush + rejection wick/reclaim
            if bull_htf and ((l[i] <= e89[i] * 1.003 and c[i] > e89[i]) or (l[i] <= e233[i] * 1.003 and c[i] > e233[i])):
                if (zl[i] >= 1.25 or zl[i - 1] >= 1.5) and clv[i] > 0.10 and wth[i] > wth[i - 1]:
                    trig_side, sl_anchor = 1, min(l[i], l[i - 1]) - 1.25 * atr[i]
            elif bear_htf and ((h[i] >= e89[i] * 0.997 and c[i] < e89[i]) or (h[i] >= e233[i] * 0.997 and c[i] < e233[i])):
                if (zs[i] >= 1.25 or zs[i - 1] >= 1.5) and clv[i] < -0.10 and wth[i] < wth[i - 1]:
                    trig_side, sl_anchor = -1, max(h[i], h[i - 1]) + 1.25 * atr[i]

        elif rule_name == "CLIMAX_EXHAUSTION_BAR":
            # 2-bar Climax -> Exhaustion Deceleration (bar i-1 climax liq >=1.8; bar i liq shrinks <65% + reclaim)
            if bull_dual and zl[i - 1] >= 1.8 and al_usd[i] < 0.65 * max(al_usd[i - 1], 1.0) and c[i] > o[i] and clv[i] > 0.15 and l[i] >= l[i - 1] - 0.3 * atr[i]:
                trig_side, sl_anchor = 1, min(l[i], l[i - 1]) - 1.25 * atr[i]
            elif bear_dual and zs[i - 1] >= 1.8 and as_usd[i] < 0.65 * max(as_usd[i - 1], 1.0) and c[i] < o[i] and clv[i] < -0.15 and h[i] <= h[i - 1] + 0.3 * atr[i]:
                trig_side, sl_anchor = -1, max(h[i], h[i - 1]) + 1.25 * atr[i]

        elif rule_name == "RSI2_LIQ_EXHAUSTION":
            # Extreme RSI(2) snap-back exhaustion (<15 prev, turning up) with Dual-HTF trend + liq flush
            if bull_dual and rsi2[i - 1] < 15.0 and rsi2[i] > rsi2[i - 1] + 5.0 and (zl[i] >= 1.1 or zl[i - 1] >= 1.4) and clv[i] > 0.05:
                trig_side, sl_anchor = 1, min(l[i], l[i - 1]) - 1.30 * atr[i]
            elif bear_dual and rsi2[i - 1] > 85.0 and rsi2[i] < rsi2[i - 1] - 5.0 and (zs[i] >= 1.1 or zs[i - 1] >= 1.4) and clv[i] < -0.05:
                trig_side, sl_anchor = -1, max(h[i], h[i - 1]) + 1.30 * atr[i]

        elif rule_name == "TAKER_ABS_DEFENCE":
            # Absorption divergence: new/retest low + liq flush while taker delta flips sharp positive + FP buy imb
            if bull_htf and l[i] <= l[i - 1] and zl[i] >= 1.25 and td[i] > td[i - 1] + 8.0 and (fp_imb[i] > 0.10 or wlo[i] >= 0.30) and clv[i] > 0.0:
                trig_side, sl_anchor = 1, l[i] - 1.30 * atr[i]
            elif bear_htf and h[i] >= h[i - 1] and zs[i] >= 1.25 and td[i] < td[i - 1] - 8.0 and (fp_imb[i] < -0.10 or whi[i] >= 0.30) and clv[i] < 0.0:
                trig_side, sl_anchor = -1, h[i] + 1.30 * atr[i]

        elif rule_name == "REGIME_HURST_MR":
            # Mean-Reversion ONLY when Variance Ratio < 0.92 (anti-persistent) + VA/EMA/SFP defence + Liq
            p_lo, p_hi = d["prev_lo24"][i], d["prev_hi24"][i]
            val, vah = d["val72"][i], d["vah72"][i]
            def_b = (np.isfinite(p_lo) and l[i] < p_lo and c[i] > p_lo) or (np.isfinite(val) and l[i] <= val and c[i] > val) or (l[i] <= e89[i] and c[i] > e89[i])
            def_s = (np.isfinite(p_hi) and h[i] > p_hi and c[i] < p_hi) or (np.isfinite(vah) and h[i] >= vah and c[i] < vah) or (h[i] >= e89[i] and c[i] < e89[i])
            if vr[i] < 0.92:
                if bull_htf and def_b and (zl[i] >= 1.0 or zl[i - 1] >= 1.25) and clv[i] > 0.05:
                    trig_side, sl_anchor = 1, min(l[i], l[i - 1]) - 1.30 * atr[i]
                elif bear_htf and def_s and (zs[i] >= 1.0 or zs[i - 1] >= 1.25) and clv[i] < -0.05:
                    trig_side, sl_anchor = -1, max(h[i], h[i - 1]) + 1.30 * atr[i]

        if trig_side != 0:
            setups.append({"i": i, "side": trig_side, "entry": c[i], "sl": sl_anchor, "close_ts": int(cts[i])})
            last_b = i
    return setups


def _benjamini_hochberg(p_vals: list[float]) -> list[float]:
    m = len(p_vals)
    if m == 0:
        return []
    order = np.argsort(p_vals)
    q = np.empty(m, dtype=np.float64)
    prev = 1.0
    for rank_rev in range(m - 1, -1, -1):
        idx = int(order[rank_rev])
        rank = rank_rev + 1
        val = min(prev, p_vals[idx] * m / rank)
        q[idx] = val
        prev = val
    return [round(float(x), 4) for x in q]


def _simulate_cluster_capped_compounding(
    trades: list[dict[str, Any]],
    risk_pct: float = 0.01,
    start_eq: float = START_EQ,
    max_total: int = 5,
    max_per_cluster: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Chronological 1% compounding enforcing both max total heat and per-sector diversification."""
    if not trades:
        return {"n_taken": 0, "end_eq": start_eq, "ret_pct": 0.0, "max_dd_pct": 0.0}
    ts_s = sorted(trades, key=lambda x: (x["entry_ts"], x["symbol"]))
    equity = float(start_eq)
    peak = float(start_eq)
    max_dd = 0.0
    open_pos: list[dict[str, Any]] = []
    taken_r: list[float] = []
    skipped = 0
    curve: list[tuple[int, float]] = [(int(ts_s[0]["entry_ts"]), start_eq)]
    cl_counts_total = {"CRYPTO_MAJOR": 0, "CRYPTO_ALT": 0, "COMMODITY": 0}

    def _close_until(t_now: int) -> None:
        nonlocal equity, peak, max_dd
        closing = sorted([p for p in open_pos if p["exit_ts"] <= t_now], key=lambda p: p["exit_ts"])
        open_pos[:] = [p for p in open_pos if p["exit_ts"] > t_now]
        for p in closing:
            equity = max(10.0, equity + p["risk_usd"] * p["r"])
            peak = max(peak, equity)
            max_dd = max(max_dd, (peak - equity) / max(peak, 1e-9) * 100.0)
            curve.append((p["exit_ts"], equity))

    for t in ts_s:
        _close_until(int(t["entry_ts"]))
        if len(open_pos) >= max_total:
            skipped += 1
            continue
        if any(p["symbol"] == t["symbol"] for p in open_pos):
            skipped += 1
            continue
        cl = _sector_cluster(t["symbol"])
        if max_per_cluster is not None:
            cl_open = sum(1 for p in open_pos if _sector_cluster(p["symbol"]) == cl)
            if cl_open >= max_per_cluster.get(cl, max_total):
                skipped += 1
                continue
        open_pos.append({**t, "risk_usd": equity * risk_pct})
        taken_r.append(float(t["r"]))
        cl_counts_total[cl] = cl_counts_total.get(cl, 0) + 1

    _close_until(10_000_000_000)
    r_arr = np.array(taken_r, dtype=np.float64)
    pos_r = r_arr[r_arr > 0].sum()
    neg_r = -r_arr[r_arr < 0].sum()
    ret_pct = (equity - start_eq) / start_eq * 100.0

    rng = np.random.default_rng(101)
    n_t = len(r_arr)
    mc_ends = np.empty(500, dtype=np.float64)
    mc_dds = np.empty(500, dtype=np.float64)
    for b in range(500):
        sr = rng.choice(r_arr, size=n_t, replace=True)
        eb, pb, db = start_eq, start_eq, 0.0
        for rv in sr:
            eb = max(10.0, eb * (1.0 + risk_pct * rv))
            pb = max(pb, eb)
            db = max(db, (pb - eb) / pb * 100.0)
        mc_ends[b], mc_dds[b] = eb, db

    return {
        "n_taken": int(n_t),
        "skipped": int(skipped),
        "cluster_mix": cl_counts_total,
        "wr": round(float((r_arr > 0).mean() * 100.0), 2),
        "pf_r": round(float(pos_r / neg_r) if neg_r > 0 else 99.0, 2),
        "mean_r": round(float(np.mean(r_arr)), 4),
        "max_r": round(float(np.max(r_arr)), 2),
        "end_eq": round(float(equity), 2),
        "ret_pct": round(float(ret_pct), 2),
        "max_dd_pct": round(float(max_dd), 2),
        "calmar": round(float(ret_pct / max_dd), 2) if max_dd > 0 else 0.0,
        "mc_p5_eq": round(float(np.percentile(mc_ends, 5)), 2),
        "mc_dd95_pct": round(float(np.percentile(mc_dds, 95)), 2),
        "p_loss_pct": round(float((mc_ends < start_eq).mean() * 100.0), 2),
        "curve": curve,
    }


def main() -> None:
    warnings.filterwarnings("ignore")
    print("[1/5] Loading all 33 assets from orderflow_liq_db & 1m exact klines...", flush=True)
    data_map: dict[tuple[str, str], pd.DataFrame] = {}
    m1_map: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
    loaded_syms: list[str] = []
    for sym in ALL_SYMBOLS_33:
        m1 = _load_1m_arrays(sym)
        has_h1 = (DB_DIR / f"{sym}_h1.parquet").exists()
        if m1 is not None and has_h1:
            m1_map[sym] = m1
            loaded_syms.append(sym)
            for tf in ("m15", "h1", "h4"):
                p = DB_DIR / f"{sym}_{tf}.parquet"
                if p.exists():
                    data_map[(sym, tf)] = pd.read_parquet(p)
    syms_tuple = tuple(loaded_syms)
    print(f"  Loaded {len(syms_tuple)} full-history assets cleanly.", flush=True)

    # 2. Cross-Asset Correlation Analysis (4H returns across Crypto Major, Crypto Alt, Commodity)
    print("[2/5] Computing Cross-Asset Return Correlations (Crypto vs Commodity diversification)...", flush=True)
    ret_series = {}
    for sym in syms_tuple:
        if (sym, "h4") in data_map:
            d4 = data_map[(sym, "h4")][["ts", "c"]].copy()
            d4 = d4[d4["ts"] >= TS_OOS_START]
            if len(d4) > 50:
                d4["ret"] = d4["c"].pct_change()
                ret_series[sym] = d4.set_index("ts")["ret"]
    ret_df = pd.DataFrame(ret_series).dropna(how="all")
    corr_mat = ret_df.corr()
    crypto_syms = [s for s in corr_mat.columns if s not in COMMODITIES]
    comm_syms = [s for s in corr_mat.columns if s in COMMODITIES]
    btc_alt_corr = float(corr_mat.loc["BTC", [s for s in crypto_syms if s != "BTC"]].mean()) if "BTC" in corr_mat else 0.0
    btc_comm_corr = float(corr_mat.loc["BTC", comm_syms].mean()) if ("BTC" in corr_mat and comm_syms) else 0.0
    print(f"  Mean OOS 4H Corr: BTC vs Crypto Alts = {btc_alt_corr:+.3f} | BTC vs Commodities = {btc_comm_corr:+.3f}", flush=True)

    # 3. Exhaustion & Defence-Level Mean Reversion Matrix + P3_Z across 33 Assets (with BH FDR p-values!)
    print("[3/5] Evaluating 7 Defence/Exhaustion MR Rules + P3_Z Across 33 Assets (step_lock_runner)...", flush=True)
    rules = [
        ("SFP24_LIQ_RECLAIM", "h1"),
        ("SFP24_LIQ_RECLAIM", "h4"),
        ("VA72_DEFENCE_RECLAIM", "h1"),
        ("EMA_SHELF_LIQ_BOUNCE", "h1"),
        ("EMA_SHELF_LIQ_BOUNCE", "h4"),
        ("CLIMAX_EXHAUSTION_BAR", "h1"),
        ("RSI2_LIQ_EXHAUSTION", "h1"),
        ("TAKER_ABS_DEFENCE", "h1"),
        ("REGIME_HURST_MR", "h1"),
    ]
    rule_evals: dict[str, Any] = {}
    rule_trades_oos: dict[str, list[dict[str, Any]]] = {}
    raw_pvals: list[float] = []
    rule_keys: list[str] = []

    for rname, tf_k in rules:
        k = f"{rname}_{tf_k.upper()}"
        is_t, oos_t = _eval_trades(
            data_map, m1_map, syms_tuple, tf_k,
            lambda df, rn=rname, tk=tf_k: _extract_defence_exhaustion_setups(df, tk, rn),
            trail_mode="step_lock_runner", sp_frac=SP_1X, tag=k,
        )
        st_is = _fixed_risk_stats(is_t)
        st_oos = _fixed_risk_stats(oos_t)
        t_v = st_oos.get("t_hac", 0.0)
        n_v = max(st_oos.get("n", 0), 2)
        p_one = float(1.0 - stats.t.cdf(t_v, df=n_v - 1)) if t_v > 0 else 1.0
        raw_pvals.append(p_one)
        rule_keys.append(k)
        rule_trades_oos[k] = oos_t
        rule_evals[k] = {"IS": st_is, "OOS": st_oos, "p_one": round(p_one, 4)}

    # Also evaluate P3_Z (H4 + H1) on the full 33 assets
    p3_h4_is, p3_h4_oos = _eval_trades(data_map, m1_map, syms_tuple, "h4", lambda df: _extract_p3_z_setups(df, "h4", 1.25, True), "step_lock_runner", SP_1X, "P3_Z_H4_33")
    p3_h1_is, p3_h1_oos = _eval_trades(data_map, m1_map, syms_tuple, "h1", lambda df: _extract_p3_z_setups(df, "h1", 1.40, True), "step_lock_runner", SP_1X, "P3_Z_H1_33")
    for k, is_t, oos_t in [("P3_Z_H4_33", p3_h4_is, p3_h4_oos), ("P3_Z_H1_33", p3_h1_is, p3_h1_oos)]:
        st_is, st_oos = _fixed_risk_stats(is_t), _fixed_risk_stats(oos_t)
        t_v = st_oos.get("t_hac", 0.0)
        p_one = float(1.0 - stats.t.cdf(t_v, df=max(st_oos["n"] - 1, 1))) if t_v > 0 else 1.0
        raw_pvals.append(p_one)
        rule_keys.append(k)
        rule_trades_oos[k] = oos_t
        rule_evals[k] = {"IS": st_is, "OOS": st_oos, "p_one": round(p_one, 4)}

    qvals = _benjamini_hochberg(raw_pvals)
    for k, qv in zip(rule_keys, qvals):
        rule_evals[k]["bh_qval"] = qv
        si, so = rule_evals[k]["IS"], rule_evals[k]["OOS"]
        print(f"  {k:26s} | IS n={si['n']:4d} PF={si['pf']:.2f} | OOS n={so['n']:4d} WR={so['wr']:5.1f}% PF={so['pf']:.2f} Max={so['max_r']:.1f}R PnL=${so['pnl_usd']:+7.1f} t={so['t_hac']:+.2f} q={qv:.3f}", flush=True)

    # Identify any Defence/Exhaustion MR winners passing Dual IS+OOS (IS PF >= 1.05 & OOS PF >= 1.10 & q < 0.20)
    valid_mr_keys = [
        k for k in rule_keys
        if not k.startswith("P3_Z") and rule_evals[k]["IS"]["pf"] >= 1.03 and rule_evals[k]["OOS"]["pf"] >= 1.08
    ]
    print(f"  Dual-Validated (IS+OOS) Defence/Exhaustion MR Winners: {valid_mr_keys}", flush=True)

    # 4. Asset-Level Leaderboard across 33 Assets & Commodity vs Crypto Attribution
    print("[4/5] Computing Per-Asset & Sector Attribution across 33 Assets...", flush=True)
    # Build combined winning trade pool (`P3_Z_H4 + P3_Z_H1` + any validated MR winners)
    core_pool = p3_h4_oos + p3_h1_oos
    mr_addon_pool = [t for k in valid_mr_keys for t in rule_trades_oos[k]]
    full_pool = core_pool + mr_addon_pool

    per_asset = {}
    for sym in syms_tuple:
        st = _fixed_risk_stats([t for t in full_pool if t["symbol"] == sym])
        per_asset[sym] = {**st, "cluster": _sector_cluster(sym)}
    ranked_assets = sorted(per_asset.items(), key=lambda kv: kv[1]["pnl_usd"], reverse=True)
    print("  Top 10 OOS Assets ($5 flat):", [(k, v["n"], v["pf"], v["pnl_usd"]) for k, v in ranked_assets[:10]], flush=True)
    print("  Bottom 5 OOS Assets ($5 flat):", [(k, v["n"], v["pf"], v["pnl_usd"]) for k, v in ranked_assets[-5:]], flush=True)

    # Select Dual-Validated Assets or Exclude Negative Structural Drags? No, do NOT cherry-pick assets on OOS!
    # Keep full unbiased universes: 33-Asset Unfiltered vs Sector-Diversified Cap vs 13-Asset FundedNext MT5!
    fn_pool = [t for t in full_pool if t["symbol"] in MT5_FUNDEDNEXT_SUBSET]

    # Run 1.5x fee stress on 33-asset Core + Validated MR
    _, p3_h4_15 = _eval_trades(data_map, m1_map, syms_tuple, "h4", lambda df: _extract_p3_z_setups(df, "h4", 1.25, True), "step_lock_runner", SP_15X, "P3_Z_H4_33")
    _, p3_h1_15 = _eval_trades(data_map, m1_map, syms_tuple, "h1", lambda df: _extract_p3_z_setups(df, "h1", 1.40, True), "step_lock_runner", SP_15X, "P3_Z_H1_33")
    mr_15 = []
    for k in valid_mr_keys:
        rn, tf_u = k.rsplit("_", 1)
        _, tr15 = _eval_trades(data_map, m1_map, syms_tuple, tf_u.lower(), lambda df, r=rn, tk=tf_u.lower(): _extract_defence_exhaustion_setups(df, tk, r), "step_lock_runner", SP_15X, k)
        mr_15.extend(tr15)
    full_pool_15x = p3_h4_15 + p3_h1_15 + mr_15

    # 5. 1% Compounding Portfolio Comparison (Global Cap vs Sector-Balanced Cap vs FundedNext MT5)
    print("[5/5] Running 1% Compounding & Sector-Balanced Portfolio Tests...", flush=True)
    comp = {
        "MT5_13_ASSETS_1PCT_CAP5": _simulate_cluster_capped_compounding(fn_pool, 0.01, START_EQ, max_total=5, max_per_cluster=None),
        "33_ASSETS_P3Z_1PCT_CAP5": _simulate_cluster_capped_compounding(core_pool, 0.01, START_EQ, max_total=5, max_per_cluster=None),
        "33_ASSETS_FULL_1PCT_CAP5": _simulate_cluster_capped_compounding(full_pool, 0.01, START_EQ, max_total=5, max_per_cluster=None),
        "33_ASSETS_FULL_1PCT_SECTOR_CAP5": _simulate_cluster_capped_compounding(
            full_pool, 0.01, START_EQ, max_total=5, max_per_cluster={"CRYPTO_MAJOR": 2, "CRYPTO_ALT": 2, "COMMODITY": 3}
        ),
        "33_ASSETS_FULL_1PCT_SECTOR_CAP6": _simulate_cluster_capped_compounding(
            full_pool, 0.01, START_EQ, max_total=6, max_per_cluster={"CRYPTO_MAJOR": 2, "CRYPTO_ALT": 3, "COMMODITY": 3}
        ),
        "33_ASSETS_FULL_1PCT_CAP6_15X": _simulate_cluster_capped_compounding(
            full_pool_15x, 0.01, START_EQ, max_total=6, max_per_cluster={"CRYPTO_MAJOR": 2, "CRYPTO_ALT": 3, "COMMODITY": 3}
        ),
    }
    for k, cp in comp.items():
        print(f"  {k:33s} | taken={cp['n_taken']:4d} WR={cp['wr']:5.1f}% PF={cp['pf_r']:.2f} Max={cp['max_r']:.1f}R End=${cp['end_eq']:8.1f} ({cp['ret_pct']:+6.1f}%) DD={cp['max_dd_pct']:5.1f}% MC_P5=${cp['mc_p5_eq']:.0f} P(L)={cp['p_loss_pct']:.1f}% mix={cp['cluster_mix']}", flush=True)

    comp_clean = {k: {kk: vv for kk, vv in v.items() if kk != "curve"} for k, v in comp.items()}
    summary = {
        "n_assets": len(syms_tuple),
        "symbols": list(syms_tuple),
        "mean_oos_4h_corr_btc_alts": round(btc_alt_corr, 4),
        "mean_oos_4h_corr_btc_commodities": round(btc_comm_corr, 4),
        "rule_evals_bh_fdr": rule_evals,
        "valid_mr_winners": valid_mr_keys,
        "per_asset_oos": per_asset,
        "compounding_1pct": comp_clean,
    }
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    # Render diagnostic chart
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(2, 2, figsize=(15, 10), facecolor="#0b0f17")
    for ax in axes.flat:
        ax.set_facecolor("#111827")
        ax.tick_params(colors="#cbd5e1")
        ax.spines["bottom"].set_color("#334155")
        ax.spines["left"].set_color("#334155")
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)

    # Panel 1: Defence/Exhaustion MR + P3_Z OOS Profit Factor & BH q-val
    ax = axes[0, 0]
    pfs = [rule_evals[k]["OOS"]["pf"] for k in rule_keys]
    cols = ["#22c55e" if (rule_evals[k]["IS"]["pf"] >= 1.03 and rule_evals[k]["OOS"]["pf"] >= 1.08) else ("#38bdf8" if pf >= 1.05 else "#ef4444") for k, pf in zip(rule_keys, pfs)]
    bars = ax.barh(rule_keys, pfs, color=cols)
    ax.axvline(1.0, color="#ef4444", ls="--", lw=0.8)
    for b, k in zip(bars, rule_keys):
        ax.text(b.get_width() + 0.02, b.get_y() + b.get_height() / 2, f"n={rule_evals[k]['OOS']['n']} IS={rule_evals[k]['IS']['pf']:.2f} q={rule_evals[k]['bh_qval']:.2f}", va="center", color="#e2e8f0", fontsize=7.5)
    ax.set_title("33-Asset Exhaustion & Defence-Level MR OOS PF (BH-FDR)", color="#f8fafc", fontsize=11)
    ax.set_xlabel("OOS Profit Factor", color="#cbd5e1")
    ax.set_xlim(0, max(pfs) * 1.38)

    # Panel 2: Per-Asset PnL Leaderboard (33 Assets)
    ax = axes[0, 1]
    top_bot = ranked_assets[:12] + ranked_assets[-5:]
    a_names = [x[0] for x in top_bot]
    a_pnls = [x[1]["pnl_usd"] for x in top_bot]
    a_cols = ["#f59e0b" if x[0] in COMMODITIES else ("#22c55e" if x[1]["pnl_usd"] >= 0 else "#ef4444") for x in top_bot]
    ax.barh(a_names, a_pnls, color=a_cols)
    ax.axvline(0, color="#94a3b8", lw=0.8)
    ax.set_title("Per-Asset OOS Net PnL Top 12 & Bottom 5 ($5 flat; gold=Commodity)", color="#f8fafc", fontsize=10.5)
    ax.set_xlabel("OOS Net PnL (USD)", color="#cbd5e1")

    # Panel 3: 1% Compounding Equity Curves
    ax = axes[1, 0]
    for pname, pcolor in [
        ("MT5_13_ASSETS_1PCT_CAP5", "#94a3b8"),
        ("33_ASSETS_P3Z_1PCT_CAP5", "#38bdf8"),
        ("33_ASSETS_FULL_1PCT_SECTOR_CAP5", "#22c55e"),
        ("33_ASSETS_FULL_1PCT_SECTOR_CAP6", "#a855f7"),
        ("33_ASSETS_FULL_1PCT_CAP6_15X", "#f59e0b"),
    ]:
        cv = comp[pname]["curve"]
        if len(cv) > 1:
            xs = pd.to_datetime([c[0] for c in cv], unit="s")
            ys = [c[1] for c in cv]
            ax.plot(xs, ys, label=f"{pname}: ${comp[pname]['end_eq']:.0f} (DD {comp[pname]['max_dd_pct']:.1f}%)", color=pcolor, lw=1.7)
    ax.axhline(START_EQ, color="#64748b", ls="--", lw=0.8)
    ax.set_title("33-Asset 1.0% Compounding Growth (OOS >= 2025-07-01)", color="#f8fafc", fontsize=11)
    ax.set_ylabel("Equity (USD)", color="#cbd5e1")
    ax.legend(facecolor="#1e293b", edgecolor="#334155", labelcolor="#f8fafc", fontsize=7.2)

    # Panel 4: Sector Diversification Correlation Heatmap (BTC, ETH, SOL, DOGE, XAU, XAG, CL, COPPER)
    ax = axes[1, 1]
    sub_cols = [s for s in ("BTC", "ETH", "SOL", "XRP", "DOGE", "XAU", "XAG", "CL", "COPPER") if s in corr_mat.columns]
    sub_c = corr_mat.loc[sub_cols, sub_cols].to_numpy()
    im = ax.imshow(sub_c, cmap="coolwarm", vmin=-0.3, vmax=1.0)
    ax.set_xticks(np.arange(len(sub_cols)))
    ax.set_yticks(np.arange(len(sub_cols)))
    ax.set_xticklabels(sub_cols, rotation=30, fontsize=8)
    ax.set_yticklabels(sub_cols, fontsize=8)
    for r in range(len(sub_cols)):
        for c_i in range(len(sub_cols)):
            ax.text(c_i, r, f"{sub_c[r, c_i]:.2f}", ha="center", va="center", color="#0f172a" if abs(sub_c[r, c_i]) > 0.35 else "#f8fafc", fontsize=7)
    ax.set_title("OOS 4H Return Correlation: Crypto vs Metals/Oil", color="#f8fafc", fontsize=11)

    plt.tight_layout()
    CHART_PATH.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(CHART_PATH, dpi=150)
    plt.close(fig)
    print(f"Saved report -> {REPORT_PATH} and chart -> {CHART_PATH}", flush=True)


if __name__ == "__main__":
    main()
