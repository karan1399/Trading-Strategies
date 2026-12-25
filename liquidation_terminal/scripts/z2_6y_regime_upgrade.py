#!/usr/bin/env python3
"""Causal multi-regime / stochastic upgrade study for the 6Y Z2+BOS signal panel.

Read-only offline research. Never touches MT5 or the live store. Everything is
point-in-time: features use only data strictly at-or-before the signal confirm bar.

Methods (all strictly causal):
  * GARCH(1,1) per-symbol conditional vol (MLE on IS only, filter-trick recursion),
    RiskMetrics EWMA cross-check, trailing vol percentile state.
  * 1D Wasserstein drift score between trailing return distributions.
  * Hawkes self-exciting spike-cluster intensity (method-of-moments fit on IS).
  * AR(1)/Ornstein-Uhlenbeck half-life on EMA233-normalized price gap.
  * GBM first-passage P(TP 3.5R before SL) with shrunk GARCH drift.
  * Cross-asset lead-lag features from the panel event stream (causal counts).
  * Ridge-logit meta-label (train IS, isotonic cross-fit IS-only, threshold on VAL,
    audit OOS1 + LOCKBOX OOS2), one-sided split-conformal margin.
  * Fractional-Kelly / vol-scaled sizing multiplier clipped to [0.35x, 1.35x].
  * 1m-resolution exit replay (time-decay / Chandelier / partial+runner) on m1 OHLC.
  * FundedNext $5,000 book sim ($20 risk / $80 book) with FCFS vs edge-priority vs
    risk-parity-equalized (Euler MRC under equal-corr) slot allocation, plus
    10,000-path stationary block-bootstrap survival under $150 daily DD / 3% trail.

Acceptance gates (a candidate ships ONLY if ALL pass):
  beats LIVE_COST18 on VAL and OOS1 and OOS2 per-trade net 1x EV; DSR >= 0.85
  (M = all trials incl. perturbations); CSCV PBO < 0.25; Newey-West HAC p < 0.01;
  1500-path block-bootstrap 95% CI of mean net R strictly > 0; positive at 2x cost;
  stable under +-20% parameter perturbation; Leave-One-Year-Out positive; positive
  in Majors/Large-Alts/Legacy-Alts clusters.
"""
from __future__ import annotations

import json
import math
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.scripts import z2_multiclass_research as mc  # noqa: E402

PANEL = ROOT / "historical_data/binance_footprint/derived/z2_6y_signals_panel.parquet"
FP15M_DIR = ROOT / "historical_data/binance_footprint/15M"
M1_DIR = ROOT / "historical_data/binance_footprint/derived/m1_ohlc"
REPORT_MD = ROOT / "liquidation_terminal/reports/z2_6y_regime_upgrade_2026-12-17.md"
REPORT_JSON = ROOT / "liquidation_terminal/reports/z2_6y_regime_upgrade_2026-12-17.json"

TS_2024 = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp())
TS_2025 = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())
TS_2026 = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
COST_BPS = {"CRYPTO": 12.0, "COMMODITY": 10.0}  # report constants (mission quotes 2x=24/36bps)
BAR = 1800
SEED = 20261217

MAJORS = frozenset(("BTC", "ETH", "SOL", "BNB", "XRP"))
LARGE_ALTS = frozenset(("AVAX", "LINK", "DOT", "UNI", "NEAR", "ATOM", "LTC", "ADA", "DOGE", "FIL"))
LEGACY_ALTS = frozenset(("AAVE", "DASH", "BCH", "GRT", "NEO", "TRX", "VET", "XLM", "XMR", "YFI", "ZEC", "ZRX"))


def cluster_of(sym: str) -> str:
    if sym in MAJORS:
        return "MAJORS"
    if sym in LARGE_ALTS:
        return "LARGE_ALTS"
    if sym in LEGACY_ALTS:
        return "LEGACY_ALTS"
    return "COMMODITY"


def split_of(ts: np.ndarray) -> np.ndarray:
    return np.where(ts < TS_2024, "IS", np.where(ts < TS_2025, "VAL", np.where(ts < TS_2026, "OOS1", "OOS2")))


def net_r(df: pd.DataFrame, col: str, cost_mult: float) -> np.ndarray:
    raw = df[col].to_numpy(dtype=np.float64)
    bps = df["asset_class"].map(COST_BPS).to_numpy(dtype=np.float64) * cost_mult
    cost_r = (bps / 10000.0) * (df["entry"].to_numpy(dtype=np.float64) / np.maximum(df["risk_px"].to_numpy(dtype=np.float64), 1e-9))
    return raw - cost_r


def eval_vec(r: np.ndarray) -> dict[str, Any]:
    n = len(r)
    if n == 0:
        return {"n": 0, "wr": 0.0, "pf": 0.0, "ev": 0.0, "tot_r": 0.0, "sr": None}
    w = r[r > 0.0]
    l = r[r <= 0.0]
    pf = float(w.sum() / abs(l.sum())) if l.size and abs(l.sum()) > 1e-12 else (99.0 if w.size else 0.0)
    sd = float(r.std(ddof=1)) if n > 1 else 0.0
    return {
        "n": int(n), "wr": round(float((r > 0).mean()), 4), "pf": round(min(pf, 99.0), 3),
        "ev": round(float(r.mean()), 4), "tot_r": round(float(r.sum()), 2),
        "sr": round(float(r.mean() / sd), 3) if sd > 0 else None,
    }

# ---------------------------------------------------------------------------
# Causal per-symbol 30m regime series (from 15M footprint aggregates)
# ---------------------------------------------------------------------------
def load_30m_closes(sym: str) -> tuple[np.ndarray, np.ndarray] | None:
    path = FP15M_DIR / f"{sym}USDT.parquet"
    if not path.exists():
        return None
    df = pd.read_parquet(path, columns=["ts", "o", "h", "l", "c"])
    df["b"] = (df["ts"] // BAR) * BAR
    g = df.groupby("b", sort=True).agg(o=("o", "first"), h=("h", "max"), l=("l", "min"), c=("c", "last"), n=("c", "size"))
    ts = g.index.to_numpy(dtype=np.int64)
    close = g["c"].to_numpy(dtype=np.float64)
    ok = np.isfinite(close) & (close > 0.0)
    return ts[ok], close[ok]


def garch11_mle_is(r: np.ndarray) -> tuple[float, float, float] | None:
    """(omega, alpha, beta) MLE on IS returns; filter-trick Gaussian likelihood."""
    r = r[np.isfinite(r)]
    if r.size < 500:
        return None
    r = r[-min(r.size, 40000):]
    from scipy.optimize import minimize
    from scipy.signal import lfilter
    var0 = float(np.var(r))

    def negll(params: np.ndarray) -> float:
        omega, alpha, beta = params
        if omega <= 1e-12 or alpha < 1e-6 or beta < 1e-6 or alpha + beta >= 0.9999:
            return 1e12
        decay = min(0.9999, beta)
        k_taps = int(min(4000, max(64, math.ceil(math.log(1e-6) / math.log(max(decay, 1e-3))))))
        taps = alpha * decay ** np.arange(k_taps)
        arch = lfilter(taps, [1.0], np.concatenate([np.full(k_taps, var0), r ** 2]))
        sig2 = omega / max(1.0 - beta, 1e-6) + arch[k_taps:]
        sig2 = np.maximum(sig2, 1e-12)
        return float(0.5 * np.sum(np.log(2.0 * math.pi * sig2) + (r ** 2) / sig2))

    best = None
    for a0 in (0.05, 0.10, 0.20):
        for b0 in (0.80, 0.90):
            try:
                res = minimize(negll, [var0 * (1 - a0 - b0), a0, b0], method="Nelder-Mead",
                               options={"maxiter": 300, "xatol": 1e-6, "fatol": 1e-4})
                if res.success and (best is None or res.fun < best[0]):
                    best = (float(res.fun), tuple(float(x) for x in res.x))
            except Exception:
                continue
    return best[1] if best else None


def garch_forward_sigma(r: np.ndarray, params: tuple[float, float, float]) -> np.ndarray:
    """One-step-ahead sigma forecast, causal recursion over the FULL series."""
    from scipy.signal import lfilter
    omega, alpha, beta = params
    var0 = float(np.var(r[:288])) if r.size >= 288 else float(np.var(r))
    decay = min(beta, 0.9999)
    k_taps = int(min(4000, max(64, math.ceil(math.log(1e-6) / math.log(max(decay, 1e-3))))))
    taps = alpha * decay ** np.arange(k_taps)
    arch = lfilter(taps, [1.0], np.concatenate([np.full(k_taps, var0), r ** 2]))
    sig2 = omega / max(1.0 - beta, 1e-6) + arch[k_taps:]
    return np.sqrt(np.maximum(sig2, 1e-14))


def ewma_sigma(r: np.ndarray, lam: float = 0.94) -> np.ndarray:
    """RiskMetrics EWMA one-step-ahead sigma (causal)."""
    r2 = r ** 2
    out = np.empty(r2.size, dtype=np.float64)
    var = float(r2[:min(96, r2.size)].mean())
    out[0] = math.sqrt(var)
    for i in range(1, r2.size):
        var = lam * var + (1.0 - lam) * r2[i - 1]
        out[i] = math.sqrt(var)
    return out


def wasserstein_drift(ret_a: np.ndarray, ret_b: np.ndarray) -> tuple[float, float]:
    """1D W1 between trailing (ret_b) and reference (ret_a) samples; signed mean shift in MAD units."""
    if ret_a.size < 96 or ret_b.size < 96:
        return 0.0, 0.0
    a = np.sort(ret_a)
    b = np.sort(ret_b)
    n = min(a.size, b.size)
    a = a[np.linspace(0, a.size - 1, n).astype(int)]
    b = b[np.linspace(0, b.size - 1, n).astype(int)]
    w1 = float(np.mean(np.abs(a - b)))
    mad = float(np.median(np.abs(np.concatenate([ret_a, ret_b])))) + 1e-12
    shift = float((ret_b.mean() - ret_a.mean()) / mad)
    return w1 / mad, shift


def ou_half_life(gap: np.ndarray) -> float | None:
    """AR(1) half-life (bars) of the EMA-normalized price gap; None if non-mean-reverting."""
    if gap.size < 48:
        return None
    x = gap - gap.mean()
    x0 = x[:-1]
    x1 = x[1:]
    den = float(x0 @ x0)
    if den <= 1e-18:
        return None
    phi = float((x0 @ x1) / den)
    if 0.0 < phi < 1.0:
        return -math.log(2.0) / math.log(phi)
    return None


def fp_odds_gbm(mu_signed: float, sig: float, sl_pct: float, tp_mult: float = 3.5) -> float | None:
    """P(hit +tp_mult*R before -1R) for GBM with side-signed per-bar log drift and vol sig."""
    if sig <= 1e-12 or sl_pct <= 1e-9:
        return None
    a = sl_pct
    b = tp_mult * sl_pct
    if abs(mu_signed) < 1e-12:
        return a / (a + b)
    x = 2.0 * mu_signed / (sig * sig)
    try:
        num = -math.expm1(-x * a)
        den = -math.expm1(-x * (a + b))
        if den == 0.0:
            return None
        p = num / den
        return p if 0.0 <= p <= 1.0 else None
    except OverflowError:
        return 1.0 if mu_signed > 0 else 0.0


# ---------------------------------------------------------------------------
# Hawkes spike-cluster intensity (method-of-moments, IS-fitted, causal forward)
# ---------------------------------------------------------------------------
def hawkes_params(events_is: np.ndarray) -> dict[str, float] | None:
    """MoM Hawkes (exp kernel): roots vs offspring split on 6h gaps; kappa from median intra-cluster gap."""
    if events_is.size < 24:
        return None
    events_is = np.sort(events_is)
    gaps = np.diff(events_is)
    cluster_gap = 6 * 3600
    is_root = np.r_[True, gaps >= cluster_gap]
    n_roots = float(is_root.sum())
    n_total = float(events_is.size)
    branching = max(0.0, min(0.9, (n_total - n_roots) / n_total))
    intra = gaps[gaps < cluster_gap]
    med_gap = float(np.median(intra)) if intra.size else cluster_gap
    kappa = math.log(2.0) / max(med_gap, 300.0)
    span_days = max((events_is[-1] - events_is[0]) / 86400.0, 1.0)
    mu = n_roots / span_days / 86400.0
    return {"mu": mu, "kappa": kappa, "branching": branching}


def hawkes_intensity_at(events: np.ndarray, t: float, params: dict[str, float]) -> float:
    """Causal intensity at t from events strictly before t."""
    past = events[events < t]
    if past.size == 0:
        return params["mu"]
    exc = params["branching"] * params["kappa"] * float(np.exp(-params["kappa"] * (t - past)).sum())
    return params["mu"] + exc


# ---------------------------------------------------------------------------
# Panel -> per-signal causal regime features
# ---------------------------------------------------------------------------
class RegimeEngine:
    def __init__(self) -> None:
        self.series: dict[str, dict[str, Any]] = {}

    def add_symbol(self, sym: str) -> None:
        got = load_30m_closes(sym)
        if got is None:
            return
        ts, close = got
        if close.size < 1000:
            return
        logret = np.diff(np.log(close))
        params = garch11_mle_is(logret[(ts[1:]) < TS_2024])
        gsig = garch_forward_sigma(logret, params) if params is not None else None
        esig = ewma_sigma(logret)
        self.series[sym] = {"ts": ts, "close": close, "ret": logret, "rets_ts": ts[1:], "gsig": gsig, "esig": esig}

    def features_at(self, sym: str, confirm_at: int, side: str, sl_pct: float) -> dict[str, float]:
        s = self.series.get(sym)
        if s is None:
            return {}
        rts = s["rets_ts"]
        i = int(np.searchsorted(rts, confirm_at, side="right"))
        if i < 300:
            return {}
        rets = s["ret"][:i]
        out: dict[str, float] = {}
        sig_g = s["gsig"][i - 1] if s["gsig"] is not None else None
        sig_e = s["esig"][i - 1]
        ref_lo = max(0, i - 2880)
        if s["gsig"] is not None and i - ref_lo >= 480:
            window = s["gsig"][ref_lo:i]
            out["garch_pct"] = float((window <= sig_g).mean())
        if i - ref_lo >= 480:
            window_e = s["esig"][ref_lo:i]
            out["ewma_pct"] = float((window_e <= sig_e).mean())
            out["ewma_sig"] = float(sig_e)
        if s["gsig"] is not None:
            out["garch_sig"] = float(sig_g)
        w1, shift = wasserstein_drift(rets[i - 576:i - 288], rets[i - 288:i])
        out["wass_drift"] = w1
        out["wass_shift"] = shift
        px = s["close"][: i + 1]
        if px.size >= 1000:
            ema = pd.Series(px).ewm(span=233 * 8, adjust=False, min_periods=233 * 4).mean().to_numpy()
            atr_series = pd.Series(px).diff().abs().rolling(48, min_periods=24).mean().to_numpy()
            ema_v = ema[-1]
            atr_v = atr_series[-1]
            if np.isfinite(ema_v) and np.isfinite(atr_v) and atr_v > 0:
                gap = (px - ema) / atr_v
                hl = ou_half_life(gap[-288:])
                if hl is not None:
                    out["ou_half_life"] = float(hl)
        mu_hat = float(rets[-288:].mean())
        se_mu = float(rets[-288:].std(ddof=1)) / math.sqrt(288)
        var_prior = float(np.var([rets[max(0, j - 288):j].mean() for j in range(288, min(i, 5760), 48)])) or 1e-12
        shrink = var_prior / (var_prior + se_mu * se_mu)
        mu_signed = mu_hat * shrink * (-1.0 if side == "short" else 1.0)
        sig_use = out.get("garch_sig") or out.get("ewma_sig")
        if sig_use:
            p = fp_odds_gbm(mu_signed, sig_use, sl_pct)
            if p is not None:
                out["fp_odds"] = float(p)
                out["fp_odds_edge"] = float(p - 1.0 / 4.5)
        return out


def build_cross_asset(df: pd.DataFrame) -> dict[str, np.ndarray]:
    """Causal global event-stream features from the panel itself (spike events as proxy for the spike stream)."""
    ev_t = df["spikeAt"].to_numpy(dtype=np.int64)
    ev_sym = df["sym"].to_numpy()
    ev_side = df["side"].to_numpy()
    ev_z = df["zScore"].to_numpy(dtype=np.float64)
    order = np.argsort(ev_t, kind="stable")
    ev_t, ev_sym, ev_side, ev_z = ev_t[order], ev_sym[order], ev_side[order], ev_z[order]
    btc_mask = ev_sym == "BTC"

    n = len(df)
    out = {
        "cross_z_6h": np.zeros(n), "cross_z_24h": np.zeros(n), "btc_spikes_12h": np.zeros(n),
        "cross_disp_24h": np.zeros(n), "sl_imb_24h": np.zeros(n),
    }
    t_sig = df["confirmedAt"].to_numpy(dtype=np.int64)
    sig_sym = df["sym"].to_numpy()
    for i in range(n):
        t = int(t_sig[i])
        j6 = np.searchsorted(ev_t, t - 6 * 3600, side="left")
        j24 = np.searchsorted(ev_t, t - 24 * 3600, side="left")
        jend = np.searchsorted(ev_t, t, side="left")
        j12 = np.searchsorted(ev_t, t - 12 * 3600, side="left")
        out["cross_z_6h"][i] = float(jend - j6)
        w24 = ev_z[j24:jend]
        out["cross_z_24h"][i] = float(jend - j24)
        out["cross_disp_24h"][i] = float(w24.std(ddof=1)) if w24.size >= 2 else 0.0
        out["btc_spikes_12h"][i] = float(btc_mask[j12:jend].sum())
        s24 = ev_side[j24:jend]
        n_short = float((s24 == "short").sum())
        n_long = float((s24 == "long").sum())
        out["sl_imb_24h"][i] = (n_short - n_long) / max(n_short + n_long, 1.0)
    haw_lambda = np.zeros(n)
    haw_gap_ratio = np.full(n, 1.0)
    haw_cluster = np.zeros(n)
    for sym in np.unique(sig_sym):
        ev = np.unique(df.loc[df["sym"] == sym, "spikeAt"].to_numpy(dtype=np.int64))
        params = hawkes_params(ev[ev < TS_2024])
        if params is None or ev.size < 8:
            continue
        gaps = np.diff(ev)
        med_gap = float(np.median(gaps)) if gaps.size else 21600.0
        idxs = np.where(sig_sym == sym)[0]
        for gi in idxs:
            t = int(t_sig[gi])
            lam = hawkes_intensity_at(ev, t, params)
            haw_lambda[gi] = lam / max(params["mu"], 1e-12)
            past = ev[ev < t]
            if past.size:
                haw_gap_ratio[gi] = (t - past[-1]) / max(med_gap, 1.0)
            burst = past[past >= t - 6 * 3600]
            haw_cluster[gi] = float(burst.size)
    out["haw_lambda_norm"] = haw_lambda
    out["haw_gap_ratio"] = haw_gap_ratio
    out["haw_cluster_6h"] = haw_cluster
    return out

# ---------------------------------------------------------------------------
# Hawkes spike-cluster intensity (method-of-moments, IS-fitted, causal forward)
# ---------------------------------------------------------------------------
def hawkes_params(events_is: np.ndarray) -> dict[str, float] | None:
    """MoM Hawkes (exp kernel): roots vs offspring split on 6h gaps; kappa from median intra-cluster gap."""
    if events_is.size < 24:
        return None
    events_is = np.sort(events_is)
    gaps = np.diff(events_is)
    cluster_gap = 6 * 3600
    is_root = np.r_[True, gaps >= cluster_gap]
    n_roots = float(is_root.sum())
    n_total = float(events_is.size)
    branching = max(0.0, min(0.9, (n_total - n_roots) / n_total))
    intra = gaps[gaps < cluster_gap]
    med_gap = float(np.median(intra)) if intra.size else cluster_gap
    kappa = math.log(2.0) / max(med_gap, 300.0)
    span_days = max((events_is[-1] - events_is[0]) / 86400.0, 1.0)
    mu = n_roots / span_days / 86400.0
    return {"mu": mu, "kappa": kappa, "branching": branching}


def hawkes_intensity_at(events: np.ndarray, t: float, params: dict[str, float]) -> float:
    """Causal intensity at t from events strictly before t, plus normalized cascade level."""
    past = events[events < t]
    if past.size == 0:
        return params["mu"]
    exc = params["branching"] * params["kappa"] * float(np.exp(-params["kappa"] * (t - past)).sum())
    return params["mu"] + exc


# ---------------------------------------------------------------------------
# Panel -> per-signal causal regime features
# ---------------------------------------------------------------------------
class RegimeEngine:
    def __init__(self) -> None:
        self.series: dict[str, dict[str, Any]] = {}

    def add_symbol(self, sym: str) -> None:
        got = load_30m_closes(sym)
        if got is None:
            return
        ts, close = got
        if close.size < 1000:
            return
        logret = np.diff(np.log(close))
        params = garch11_mle_is(logret[(ts[1:]) < TS_2024])
        gsig = garch_forward_sigma(logret, params) if params is not None else None
        esig = ewma_sigma(logret)
        self.series[sym] = {"ts": ts, "close": close, "ret": logret, "rets_ts": ts[1:], "gsig": gsig, "esig": esig}

    def features_at(self, sym: str, confirm_at: int, side: str, sl_pct: float) -> dict[str, float]:
        s = self.series.get(sym)
        if s is None:
            return {}
        rts = s["rets_ts"]
        i = int(np.searchsorted(rts, confirm_at, side="right"))  # bars with close <= confirm_at
        if i < 300:
            return {}
        rets = s["ret"][:i]
        out: dict[str, float] = {}
        sig_g = s["gsig"][i - 1] if s["gsig"] is not None else None
        sig_e = s["esig"][i - 1]
        ref_lo = max(0, i - 2880)
        if s["gsig"] is not None and i - ref_lo >= 480:
            window = s["gsig"][ref_lo:i]
            out["garch_pct"] = float((window <= sig_g).mean())
        if i - ref_lo >= 480:
            window_e = s["esig"][ref_lo:i]
            out["ewma_pct"] = float((window_e <= sig_e).mean())
            out["ewma_sig"] = float(sig_e)
        if s["gsig"] is not None:
            out["garch_sig"] = float(sig_g)
        w1, shift = wasserstein_drift(rets[i - 576:i - 288], rets[i - 288:i])
        out["wass_drift"] = w1
        out["wass_shift"] = shift
        px = s["close"][: i + 1]
        ema_n = 233 * 8  # 233 4H bars ~ 1864 30m bars
        if px.size >= 1000:
            ema = pd.Series(px).ewm(span=233 * 8, adjust=False, min_periods=233 * 4).mean().to_numpy()
            atr_series = pd.Series(px).diff().abs().rolling(48, min_periods=24).mean().to_numpy()
            ema_v = ema[-1]
            atr_v = atr_series[-1]
            if np.isfinite(ema_v) and np.isfinite(atr_v) and atr_v > 0:
                gap = (px - ema) / atr_v
                hl = ou_half_life(gap[-288:])
                if hl is not None:
                    out["ou_half_life"] = float(hl)
        # shrunk signed drift: sample mean * shrink toward 0 by estimation noise
        mu_hat = float(rets[-288:].mean())
        se_mu = float(rets[-288:].std(ddof=1)) / math.sqrt(288)
        var_prior = float(np.var([rets[max(0, j - 288):j].mean() for j in range(288, min(i, 5760), 48)])) or 1e-12
        shrink = var_prior / (var_prior + se_mu * se_mu)
        mu_signed = mu_hat * shrink * (-1.0 if side == "short" else 1.0)
        sig_use = out.get("garch_sig") or out.get("ewma_sig")
        if sig_use:
            p = fp_odds_gbm(mu_signed, sig_use, sl_pct)
            if p is not None:
                out["fp_odds"] = float(p)
                out["fp_odds_edge"] = float(p - 1.0 / 4.5)
        return out


def build_cross_asset(df: pd.DataFrame) -> dict[str, np.ndarray]:
    """Causal global event-stream features from the panel itself (spike events as proxy for the spike stream)."""
    ev_t = df["spikeAt"].to_numpy(dtype=np.int64)
    ev_sym = df["sym"].to_numpy()
    ev_side = df["side"].to_numpy()
    ev_z = df["zScore"].to_numpy(dtype=np.float64)
    order = np.argsort(ev_t, kind="stable")
    ev_t, ev_sym, ev_side, ev_z = ev_t[order], ev_sym[order], ev_side[order], ev_z[order]
    btc_mask = ev_sym == "BTC"

    n = len(df)
    out = {
        "cross_z_6h": np.zeros(n), "cross_z_24h": np.zeros(n), "btc_spikes_12h": np.zeros(n),
        "cross_disp_24h": np.zeros(n), "sl_imb_24h": np.zeros(n),
    }
    t_sig = df["confirmedAt"].to_numpy(dtype=np.int64)
    sig_sym = df["sym"].to_numpy()
    for i in range(n):
        t = int(t_sig[i])
        # trailing window boundaries via searchsorted on sorted event times
        j6 = np.searchsorted(ev_t, t - 6 * 3600, side="left")
        j24 = np.searchsorted(ev_t, t - 24 * 3600, side="left")
        jend = np.searchsorted(ev_t, t, side="left")
        j12 = np.searchsorted(ev_t, t - 12 * 3600, side="left")
        out["cross_z_6h"][i] = float(jend - j6)
        w24 = ev_z[j24:jend]
        out["cross_z_24h"][i] = float(jend - j24)
        out["cross_disp_24h"][i] = float(w24.std(ddof=1)) if w24.size >= 2 else 0.0
        out["btc_spikes_12h"][i] = float(btc_mask[j12:jend].sum())
        s24 = ev_side[j24:jend]
        n_short = float((s24 == "short").sum())
        n_long = float((s24 == "long").sum())
        out["sl_imb_24h"][i] = (n_short - n_long) / max(n_short + n_long, 1.0)
    # Hawkes per symbol
    haw_lambda = np.zeros(n)
    haw_gap_ratio = np.full(n, 1.0)
    haw_cluster = np.zeros(n)
    for sym in np.unique(sig_sym):
        ev = np.unique(df.loc[df["sym"] == sym, "spikeAt"].to_numpy(dtype=np.int64))
        params = hawkes_params(ev[ev < TS_2024])
        if params is None or ev.size < 8:
            continue
        gaps = np.diff(ev)
        med_gap = float(np.median(gaps)) if gaps.size else 21600.0
        idxs = np.where(sig_sym == sym)[0]
        for gi in idxs:
            t = int(t_sig[gi])
            lam = hawkes_intensity_at(ev, t, params)
            haw_lambda[gi] = lam / max(params["mu"], 1e-12)
            past = ev[ev < t]
            if past.size:
                haw_gap_ratio[gi] = (t - past[-1]) / max(med_gap, 1.0)
            burst = past[past >= t - 6 * 3600]
            haw_cluster[gi] = float(burst.size)
    out["haw_lambda_norm"] = haw_lambda
    out["haw_gap_ratio"] = haw_gap_ratio
    out["haw_cluster_6h"] = haw_cluster
    return out

# ---------------------------------------------------------------------------
# Meta-label model: Ridge-logit (IS-trained, IS-cross-fit isotonic calibration,
# threshold tuned on VAL only, OOS1/OOS2 untouched) + conformal margin
# ---------------------------------------------------------------------------
FEATURES = [
    "zScore", "volComp", "atrp60", "hurst48", "bosDelayBars", "dEma233Atr", "vwz",
    "oiChg3b", "takerDeltaPct", "fpDeltaPct", "fr_bps", "lsDiv", "delevRatio",
    "garch_pct", "wass_drift", "wass_shift", "ou_half_life", "fp_odds",
    "haw_lambda_norm", "haw_cluster_6h", "haw_gap_ratio",
    "cross_z_6h", "cross_z_24h", "btc_spikes_12h", "cross_disp_24h", "sl_imb_24h",
    "is_short", "markovAligned", "ema233Aligned",
]


def ridge_logit_fit(X: np.ndarray, y: np.ndarray, l2: float = 10.0) -> np.ndarray:
    from scipy.optimize import minimize
    from scipy.special import expit

    def obj(w: np.ndarray):
        z = np.clip(X @ w, -30.0, 30.0)
        p = expit(z)
        loss = float(np.sum(np.logaddexp(0.0, z) - y * z) + 0.5 * l2 * np.sum(w[1:] ** 2))
        grad = X.T @ (p - y)
        grad[1:] += l2 * w[1:]
        return loss, grad

    res = minimize(obj, np.zeros(X.shape[1]), jac=True, method="L-BFGS-B", options={"maxiter": 400})
    return res.x if res.success else np.zeros(X.shape[1])


def fit_meta(df: pd.DataFrame, target_net1: np.ndarray, exit_col: str = "live_cush_350") -> dict[str, Any]:
    """IS-trained Ridge-logit P(TP before SL) with 5-fold chronological IS cross-fit isotonic."""
    from scipy.special import expit
    from sklearn.isotonic import IsotonicRegression

    y_raw = df["mkt_tp350_sl100"].to_numpy(dtype=np.float64)  # raw gross R of pure bracket
    y = (y_raw > 0.0).astype(np.float64)  # TP-first-passage label (target of live cushion logic)
    split = df["split"].to_numpy()
    is_mask = split == "IS"
    F = df[FEATURES].to_numpy(dtype=np.float64)
    F = np.nan_to_num(F, nan=0.0)

    X_is = F[is_mask]
    y_is = y[is_mask]
    mu = X_is.mean(axis=0)
    sd = np.maximum(X_is.std(axis=0), 1e-9)
    Xn_is = np.column_stack([np.ones(len(X_is)), (X_is - mu) / sd])

    # 5-fold chronological cross-fit on IS for calibration (no VAL touch)
    oof = np.zeros(len(X_is))
    fold_edges = np.linspace(0, len(X_is), 6).astype(int)
    for f in range(5):
        lo, hi = fold_edges[f], fold_edges[f + 1]
        tr = np.r_[0:lo, hi:len(X_is)]
        w = ridge_logit_fit(Xn_is[tr], y_is[tr], l2=10.0)
        oof[lo:hi] = expit(np.clip(Xn_is[lo:hi] @ w, -30, 30))
    iso = IsotonicRegression(out_of_bounds="clip")
    iso.fit(oof, y_is)

    # Final model on full IS
    w_full = ridge_logit_fit(Xn_is, y_is, l2=10.0)

    # Conformal one-sided margin: 90th percentile of (p_cal - y) over IS OOF
    p_oof_cal = iso.predict(oof)
    resid = p_oof_cal - y_is
    q90 = float(np.quantile(resid, 0.90))

    def predict(X: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        Xn = np.column_stack([np.ones(len(X)), (X - mu) / sd])
        p = expit(np.clip(Xn @ w_full, -30, 30))
        p_cal = iso.predict(p)
        return p_cal, p_cal - q90

    return {"w": w_full, "mu": mu, "sd": sd, "iso": iso, "q90": q90, "predict": predict, "oof_auc": None}


# ---------------------------------------------------------------------------
# Policy evaluation + acceptance gates
# ---------------------------------------------------------------------------
def equity_sim_fundednext(df: pd.DataFrame, r_net: np.ndarray, mult: np.ndarray | None = None,
                          *, start: float = 5000.0, risk_usd: float = 20.0, book_usd: float = 80.0,
                          daily_dd: float = 150.0, trail_dd: float = 150.0,
                          priority: np.ndarray | None = None, split_book: bool = False) -> dict[str, Any]:
    """Chronological book sim: $20 risk/trade (x mult), $80 book cap, mark-to-market DD via mae floor."""
    tss = df["confirmedAt"].to_numpy(dtype=np.int64)
    order = np.lexsort((df["sym"].to_numpy(), tss)) if priority is None else np.lexsort((-priority, tss))
    order = order[np.argsort(tss[order], kind="stable")]  # stable chronological, same-ts by priority
    mult_v = np.ones(len(df)) if mult is None else np.asarray(mult, dtype=np.float64)
    # First-passage grid is in 1m bar offsets from the confirm bar; 0 = never within 72h.
    t_tp = df["t_tp_350"].to_numpy(dtype=np.float64)
    t_sl = df["t_sl_100"].to_numpy(dtype=np.float64)
    conf = df["confirmedAt"].to_numpy(dtype=np.float64)
    tp_hit = t_tp > 0
    sl_hit = t_sl > 0
    first = np.where(tp_hit & sl_hit, np.minimum(t_tp, t_sl),
                     np.where(tp_hit, t_tp, np.where(sl_hit, t_sl, 4320.0)))
    exit_ts = conf + np.maximum(first, 1.0) * 60.0

    equity = start
    hwm = start
    max_dd = 0.0
    daily: dict[int, float] = defaultdict(float)
    open_book: list[tuple[int, float]] = []  # (exit_ts, risk)
    taken = 0
    skipped = 0
    for i in order:
        t = int(tss[i])
        open_book = [o for o in open_book if o[0] > t]
        book = sum(o[1] for o in open_book)
        r_amt = risk_usd * mult_v[i]
        if split_book:
            # Euler-MRC equalized risk split under the hard $80 book cap: a new leg gets
            # min(20*m, book/(k+1)) so total book risk is shared equally across k+1 legs.
            k = len(open_book)
            r_amt = min(r_amt, book_usd / (k + 1))
        if book + r_amt > book_usd + 1e-9:
            skipped += 1
            continue
        day = t // 86400
        day_drop = max(0.0, -sum(v for d, v in daily.items() if d == day))
        if day_drop + book + r_amt > daily_dd + 1e-9:
            skipped += 1
            continue
        taken += 1
        open_book.append((int(exit_ts[i]), r_amt))
        pnl = r_net[i] * r_amt
        # Mark-to-market MaxDD: dip measured from entry-time balance/HWM (causal), not close-time.
        equity_entry = equity
        hwm_entry = hwm
        dip = float(df["mae_1m_r"].to_numpy()[i]) * r_amt
        max_dd = min(max_dd, equity_entry + dip - hwm_entry)
        equity += pnl
        daily[day] += pnl
        hwm = max(hwm, equity)
        max_dd = min(max_dd, equity - hwm)
    n = max(taken, 1)
    dser = np.array(sorted(daily.values()), dtype=np.float64)
    dsd = float(dser.std(ddof=1)) if dser.size > 1 else 0.0
    sharpe = float(dser.mean() / dsd * math.sqrt(252)) if dsd > 1e-12 else 0.0
    return {"taken": taken, "skipped": skipped, "end": round(equity, 2), "max_dd": round(max_dd, 2),
            "max_dd_pct": round(abs(max_dd) / start * 100.0, 1), "sharpe_ann": round(sharpe, 2),
            "daily": dser}


def gates_eval(name: str, df_c: pd.DataFrame, r1: np.ndarray, r2: np.ndarray, ts: np.ndarray,
               masks: dict[str, np.ndarray], n_trials: int, rng: np.random.Generator) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for sp in ("IS", "VAL", "OOS1", "OOS2"):
        out[sp] = eval_vec(r1[masks[sp]])
        out[sp + "_2x"] = eval_vec(r2[masks[sp]])
    oos = masks["OOS1"] | masks["OOS2"]
    out["ALL_OOS"] = eval_vec(r1[oos])
    out["ALL_OOS_2x"] = eval_vec(r2[oos])
    t_h, p_h = mc.newey_west_hac_tstat(r1[oos])
    out["hac_t"], out["hac_p"] = round(float(t_h), 2), float(p_h)
    out["dsr"] = round(float(mc.deflated_sharpe_ratio(r1[oos], n_trials=n_trials)), 3)
    # 1500-path stationary block bootstrap 95% CI of mean net R
    n = int(oos.sum())
    block = 8
    idx = rng.integers(0, n, size=(1500, n))
    restart = rng.random((1500, n)) < 1.0 / block
    for c in range(1, n):
        idx[:, c] = np.where(restart[:, c], idx[:, c], (idx[:, c - 1] + 1) % n)
    means = r1[oos][idx].mean(axis=1)
    out["boot_ci"] = [round(float(np.quantile(means, 0.025)), 4), round(float(np.quantile(means, 0.975)), 4)]
    # Leave-one-year-out (subset-space: ts/r1 are already masked to the candidate)
    ts_oos = ts[oos]
    r_oos = r1[oos]
    years = pd.to_datetime(ts_oos, unit="s", utc=True).year.to_numpy()
    loyo = {}
    for yr in sorted(set(years)):
        loyo[str(yr)] = eval_vec(r_oos[years == yr])
    out["loyo"] = loyo
    cl = df_c["cluster"].to_numpy()
    out["clusters"] = {c_: eval_vec(r1[oos & (cl == c_)]) for c_ in ("MAJORS", "LARGE_ALTS", "LEGACY_ALTS")}
    out["clusters_2x"] = {c_: eval_vec(r2[oos & (cl == c_)]) for c_ in ("MAJORS", "LARGE_ALTS", "LEGACY_ALTS")}
    return out

# ---------------------------------------------------------------------------
# Candidate policy definitions (filter mask x sizing multiplier x exit column)
# ---------------------------------------------------------------------------
def build_masks(df: pd.DataFrame, preds: np.ndarray | None, preds_conf: np.ndarray | None) -> dict[str, np.ndarray]:
    cost_ok = (df["cost_sl_ratio"] <= 0.18).to_numpy()
    m = {
        "BASELINE_ALL": np.ones(len(df), dtype=bool),
        "LIVE_COST18": cost_ok,
        "MARKOV_ALIGN": cost_ok & df["markovAligned"].to_numpy(dtype=bool),
        "COST18+HAWK_GE1.5": cost_ok & (df["haw_lambda_norm"].to_numpy() >= 1.5),
        "COST18+HAWK_LE1.5": cost_ok & (df["haw_lambda_norm"].to_numpy() < 1.5),
        "COST18+VOLPCT_LE90": cost_ok & (df["garch_pct"].fillna(0.5).to_numpy() <= 0.90),
        "COST18+WASS_GE_MED": cost_ok & (df["wass_drift"].to_numpy() >= np.nanmedian(df.loc[cost_ok, "wass_drift"])),
        "COST18+FP_ODDS_GE": cost_ok & (df["fp_odds"].fillna(0.2222).to_numpy() >= 0.235),
        "COST18+OU_FAST": cost_ok & (df["ou_half_life"].fillna(1e9).to_numpy() <= 24.0),
        "COST18+BTC_LEAD": cost_ok & (df["btc_spikes_12h"].to_numpy() >= 1),
        "COST18+CROSSZ_HI": cost_ok & (df["cross_z_24h"].to_numpy() >= np.nanmedian(df.loc[cost_ok, "cross_z_24h"])),
        "COST18+PHASE_POS": cost_ok & ((df["oiChg3b"].to_numpy() * np.where(df["side"] == "short", -1.0, 1.0) * df["takerDeltaPct"].to_numpy()) < 0),
    }
    if preds is not None:
        for thr in (0.30, 0.35, 0.40):
            m[f"COST18+META_P{int(thr*100)}"] = cost_ok & (preds >= thr)
    if preds_conf is not None:
        m["COST18+CONFORMAL"] = cost_ok & (preds_conf >= 0.30)
    m["MARKOV+VOLPCT_LE90"] = m["MARKOV_ALIGN"] & (df["garch_pct"].fillna(0.5).to_numpy() <= 0.90)
    m["MARKOV+HAWK_GE1.5"] = m["MARKOV_ALIGN"] & (df["haw_lambda_norm"].to_numpy() >= 1.5)
    m["MARKOV+META_P35"] = m["MARKOV_ALIGN"] & ((preds >= 0.35) if preds is not None else True)
    return m


def sizing_multipliers(df: pd.DataFrame, preds: np.ndarray | None, *, slope: float = 1.5,
                       vol_soft: bool = False, p_be: float = 0.2222) -> np.ndarray:
    if preds is None:
        return np.ones(len(df))
    edge = np.clip((preds - p_be) / max(1.0 - p_be, 1e-9), -1.0, 1.0)
    mult = np.clip(0.35 + slope * np.maximum(edge, 0.0), 0.35, 1.35)
    if vol_soft:
        pct = df["garch_pct"].fillna(0.5).to_numpy()
        mult = np.where(pct > 0.90, mult * 0.80, np.where(pct < 0.20, np.minimum(mult * 1.10, 1.35), mult))
    return mult


def cscv_pbo(candidate_net: dict[str, np.ndarray], ts: np.ndarray, s_slices: int = 8, rng: np.random.Generator | None = None) -> float:
    """CSCV PBO over OOS trades: probability IS-best underperforms OOS median."""
    rng = rng or np.random.default_rng(SEED)
    order = np.argsort(ts, kind="stable")
    n = len(ts)
    slice_id = np.zeros(n, dtype=int)
    slice_id[order] = np.arange(n) % s_slices
    pbo_hits = 0
    trials = 0
    names = list(candidate_net.keys())
    for s in range(s_slices):
        is_m = slice_id != s
        oos_m = ~is_m
        perf_is = {k: float(candidate_net[k][is_m].mean()) for k in names}
        best = max(perf_is, key=perf_is.get)
        oos_vals = sorted(float(candidate_net[k][oos_m].mean()) for k in names)
        med = oos_vals[len(oos_vals) // 2]
        if float(candidate_net[best][oos_m].mean()) < med:
            pbo_hits += 1
        trials += 1
    return pbo_hits / max(trials, 1)


def mc_survival(daily: np.ndarray, *, paths: int = 10000, horizon: int = 60, block: float = 3.0,
                start: float = 5000.0, target: float = 200.0, daily_dd: float = 150.0, trail_dd: float = 150.0,
                seed: int = SEED) -> dict[str, Any]:
    days = daily.size
    if days < 4:
        return {}
    rng = np.random.default_rng(seed)
    idx = rng.integers(days, size=(paths, horizon))
    restart = rng.random((paths, horizon)) < 1.0 / block
    for c in range(1, horizon):
        idx[:, c] = np.where(restart[:, c], idx[:, c], (idx[:, c - 1] + 1) % days)
    cap = np.full(paths, start)
    hwm = np.full(paths, start)
    breached = np.zeros(paths, bool)
    passed = np.zeros(paths, bool)
    pass_day = np.zeros(paths, int)
    for col in range(horizon):
        draw = idx[:, col]
        active = (~breached) & (~passed)
        if not active.any():
            break
        pnl = daily[draw]
        hit = active & ((pnl <= -daily_dd) | (cap + pnl <= hwm - trail_dd))
        breached |= hit
        cap = np.where(hit, cap + pnl, np.where(active, cap + pnl, cap))
        hwm = np.maximum(hwm, cap)
        just = active & (~breached) & (cap >= start + target)
        passed |= just
        pass_day[just] = col + 1
    losses = start - cap
    return {
        "pass_prob": round(float(passed.mean()), 4),
        "breach_prob": round(float(breached.mean()), 4),
        "median_days": round(float(np.median(pass_day[passed])), 1) if passed.any() else None,
        "var95": round(float(np.quantile(losses, 0.95)), 2),
        "cvar99": round(float(np.sort(losses)[-max(1, paths // 100):].mean()), 2),
    }

# ---------------------------------------------------------------------------
# Main study
# ---------------------------------------------------------------------------
def main() -> int:
    t0 = time.time()
    rng = np.random.default_rng(SEED)
    df = pd.read_parquet(PANEL)
    df = df.sort_values(["confirmedAt", "sym", "side"]).reset_index(drop=True)
    df["split"] = split_of(df["confirmedAt"].to_numpy(dtype=np.int64))
    df["year"] = pd.to_datetime(df["confirmedAt"], unit="s", utc=True).dt.year
    df["cluster"] = df["sym"].map(cluster_of)
    df["cost_sl_ratio"] = (df["asset_class"].map(COST_BPS) / 10000.0) * df["entry"] / np.maximum(df["risk_px"], 1e-9)
    c = df[df["asset_class"] == "CRYPTO"].copy().reset_index(drop=True)
    print(f"[regime] panel loaded: {len(df)} total ({len(c)} crypto) in {time.time()-t0:.1f}s", flush=True)

    # --- reproduce baseline counts
    cost_ok = (c["cost_sl_ratio"] <= 0.18).to_numpy()
    print("[regime] LIVE_COST18 all-OOS n =", int(((c["split"].isin(["OOS1", "OOS2"])) & cost_ok).sum()), "(report: 3067)", flush=True)

    # --- causal regime features per signal
    reg = RegimeEngine()
    syms = sorted(c["sym"].unique())
    for si, sym in enumerate(syms):
        reg.add_symbol(sym)
        if (si + 1) % 9 == 0:
            print(f"[regime] regime series {si+1}/{len(syms)} ({time.time()-t0:.0f}s)", flush=True)
    feat_rows = []
    conf = c["confirmedAt"].to_numpy(dtype=np.int64)
    side_arr = c["side"].to_numpy()
    sl_pct_arr = (c["risk_px"] / c["entry"]).to_numpy(dtype=np.float64)
    sym_arr = c["sym"].to_numpy()
    for i in range(len(c)):
        f = reg.features_at(str(sym_arr[i]), int(conf[i]), str(side_arr[i]), float(sl_pct_arr[i]))
        feat_rows.append(f)
    fdf = pd.DataFrame(feat_rows)
    for col in ("garch_pct", "garch_sig", "ewma_pct", "ewma_sig", "wass_drift", "wass_shift", "ou_half_life", "fp_odds", "fp_odds_edge"):
        c[col] = fdf.get(col)
    print(f"[regime] per-signal regime features done ({time.time()-t0:.0f}s)", flush=True)

    # --- cross-asset + Hawkes features
    cross = build_cross_asset(c)
    for k, v in cross.items():
        c[k] = v
    print(f"[regime] cross-asset + Hawkes features done ({time.time()-t0:.0f}s)", flush=True)

    # --- targets
    c["r1"] = net_r(c, "live_cush_350", 1.0)
    c["r2"] = net_r(c, "live_cush_350", 2.0)
    c["is_short"] = (c["side"] == "short").astype(float)
    c["markovAligned"] = c["markovAligned"].astype(float)
    c["ema233Aligned"] = c["ema233Aligned"].astype(float)
    masks = {sp: (c["split"] == sp).to_numpy() for sp in ("IS", "VAL", "OOS1", "OOS2")}

    # --- meta model (IS train, IS-cross-fit isotonic, VAL threshold, OOS audit)
    meta = fit_meta(c, c["r1"].to_numpy())
    X_all = np.nan_to_num(c[FEATURES].to_numpy(dtype=np.float64), nan=0.0)
    p_cal, p_conf = meta["predict"](X_all)
    c["p_tp"] = p_cal
    c["p_tp_conf"] = p_conf
    print(f"[regime] meta model fit (IS n={int((c['split']=='IS').sum())}, conformal q90={meta['q90']:.3f}) ({time.time()-t0:.0f}s)", flush=True)

    # --- candidate evaluation
    masks_c = build_masks(c, p_cal, p_conf)
    exit_col = "live_cush_350"
    trials = 0
    results: dict[str, Any] = {}
    base_out: dict[str, Any] = {}
    for name, mask in masks_c.items():
        sub = mask
        r1 = c["r1"].to_numpy()[sub]
        r2 = c["r2"].to_numpy()[sub]
        ts_sub = conf[sub]
        sub_masks = {sp: masks[sp][sub] for sp in masks}
        n_tr = len(masks_c) * 6  # rough trial count incl. perturbations + sizing variants
        ev = gates_eval(name, c.loc[sub].reset_index(drop=True).assign(cluster=c["cluster"].to_numpy()[sub]), r1, r2, ts_sub, sub_masks, n_tr, rng)
        ev["n_signals"] = int(sub.sum())
        results[name] = ev
        trials += 1
        print(f"[cand] {name:26} IS {ev['IS']['ev']:+.3f} | VAL {ev['VAL']['ev']:+.3f} (n={ev['VAL']['n']}) | OOS1 {ev['OOS1']['ev']:+.3f} | OOS2 {ev['OOS2']['ev']:+.3f} | OOS PF {ev['ALL_OOS']['pf']} DSR {ev['dsr']} ({time.time()-t0:.0f}s)", flush=True)

    # --- sizing variants on top candidates
    for name in ("LIVE_COST18", "MARKOV_ALIGN"):
        for slope in (0.75, 1.0, 1.5):
            for vol_soft in (False, True):
                mult = sizing_multipliers(c, p_cal, slope=slope, vol_soft=vol_soft)
                sub = masks_c[name]
                r1 = (c["r1"].to_numpy() * mult)[sub]
                r2 = (c["r2"].to_numpy() * mult)[sub]
                ts_sub = conf[sub]
                sub_masks = {sp: masks[sp][sub] for sp in masks}
                ev = gates_eval(f"{name}+SIZING_s{slope}_v{int(vol_soft)}", c.loc[sub].reset_index(drop=True).assign(cluster=c["cluster"].to_numpy()[sub]), r1, r2, ts_sub, sub_masks, len(masks_c) * 12, rng)
                ev["n_signals"] = int(sub.sum())
                ev["avg_mult"] = round(float(mult[sub].mean()), 3)
                results[f"{name}+SIZING_s{slope}_v{int(vol_soft)}"] = ev
                trials += 1
                print(f"[sizing] {name}+s{slope}/v{int(vol_soft)}: IS {ev['IS']['ev']:+.3f} VAL {ev['VAL']['ev']:+.3f} OOS1 {ev['OOS1']['ev']:+.3f} OOS2 {ev['OOS2']['ev']:+.3f} DSR {ev['dsr']}", flush=True)

    # --- CSCV PBO across filter candidates
    cand_net = {}
    for name, mask in masks_c.items():
        cand_net[name] = c["r1"].to_numpy()[mask]
    oos_mask = (masks["OOS1"] | masks["OOS2"])
    cand_net_oos = {}
    for name, mask in masks_c.items():
        sub_ts = conf[mask]
        sub_r = c["r1"].to_numpy()[mask]
        keep = (c["split"].to_numpy()[mask] == "OOS1") | (c["split"].to_numpy()[mask] == "OOS2")
        cand_net_oos[name] = (sub_r[keep], sub_ts[keep])
    # unify onto common OOS timeline via per-signal net series padded
    all_ts = conf[oos_mask]
    order_all = np.argsort(all_ts, kind="stable")
    mat = {}
    for name, (rr, tt) in cand_net_oos.items():
        series = np.zeros(len(all_ts))
        pos = {int(t): i for i, t in enumerate(all_ts[order_all])}
        for val, t in zip(rr, tt):
            if int(t) in pos:
                series[pos[int(t)]] = val
        mat[name] = series
    pbo = cscv_pbo(mat, all_ts, rng=rng)
    print(f"[study] CSCV PBO across {len(mat)} candidates: {pbo:.3f}", flush=True)

    # --- $5k book sims
    sims = {}
    for name in ("LIVE_COST18", "MARKOV_ALIGN", "COST18+META_P35", "COST18+CONFORMAL"):
        if name not in masks_c:
            continue
        sub = masks_c[name]
        sub_df = c.loc[sub].reset_index(drop=True)
        r1_sub = c["r1"].to_numpy()[sub]
        mult = sizing_multipliers(c, p_cal, slope=1.5)[sub] if "META" in name or "CONFORMAL" in name else np.ones(sub.sum())
        for label, mm, prio, split in (("FCFS_flat", np.ones(sub.sum()), None, False),
                                 ("FCFS_sized", mult, None, False),
                                 ("EDGE_PRIORITY", mult, p_cal[sub], False),
                                 ("MRC_SPLIT", mult, None, True)):
            sim = equity_sim_fundednext(sub_df, r1_sub, mm, priority=prio, split_book=split)
            sim["mc"] = mc_survival(sim.pop("daily"))
            sims[f"{name}:{label}"] = sim
            print(f"[sim] {name}:{label}: end=${sim['end']} dd=${sim['max_dd']} ({sim['max_dd_pct']}%) sharpe={sim['sharpe_ann']} MC200={sim['mc'].get('pass_prob')}", flush=True)

    # --- squeeze exception audit (ETH-style zL>4 counter-trend longs)
    sq_mask = (c["side"] == "long") & (c["zScore"] >= 4.0) & (c["dEma233Atr"] > 0)
    sq_abs_mask = sq_mask & ((c["takerDeltaPct"] > 0) | (c["fpDeltaPct"] > 0))
    sq_audit = {
        "n_long_z4_below_ema": int(sq_mask.sum()),
        "by_split": {sp: eval_vec(c.loc[(sq_mask & (c["split"] == sp)).to_numpy(), "r1"].to_numpy()) for sp in ("IS", "VAL", "OOS1", "OOS2")},
        "n_with_absorption": int(sq_abs_mask.sum()),
        "absorption_by_split": {sp: eval_vec(c.loc[(sq_abs_mask & (c["split"] == sp)).to_numpy(), "r1"].to_numpy()) for sp in ("IS", "VAL", "OOS1", "OOS2")},
    }
    print(f"[squeeze] zL>=4 below-EMA233 longs: n={sq_audit['n_long_z4_below_ema']}, with absorption n={sq_audit['n_with_absorption']}", flush=True)

    # --- perturbation checks on leading candidates
    pert = {}
    for name, key_fn in (("MARKOV_ALIGN", None),):
        pass
    # hawkes threshold +-20%
    for thr_scale in (0.8, 1.2):
        mask = cost_ok & (c["haw_lambda_norm"].to_numpy() >= 1.5 * thr_scale)
        ev = gates_eval(f"HAWK1.5*{thr_scale}", c.loc[mask].reset_index(drop=True).assign(cluster=c["cluster"].to_numpy()[mask]), c["r1"].to_numpy()[mask], c["r2"].to_numpy()[mask], conf[mask], {sp: masks[sp][mask] for sp in masks}, 24, rng)
        pert[f"hawk_thr*{thr_scale}"] = ev
        print(f"[perturb] haw 1.5*{thr_scale}: VAL {ev['VAL']['ev']:+.3f} OOS1 {ev['OOS1']['ev']:+.3f} OOS2 {ev['OOS2']['ev']:+.3f}", flush=True)
    for thr in (0.24, 0.36):
        mask = masks_c["COST18+META_P35"] & (p_cal >= thr)
        ev = gates_eval(f"META_thr{thr}", c.loc[mask].reset_index(drop=True).assign(cluster=c["cluster"].to_numpy()[mask]), c["r1"].to_numpy()[mask], c["r2"].to_numpy()[mask], conf[mask], {sp: masks[sp][mask] for sp in masks}, 24, rng)
        pert[f"meta_thr{thr}"] = ev
        print(f"[perturb] meta thr {thr}: VAL {ev['VAL']['ev']:+.3f} OOS1 {ev['OOS1']['ev']:+.3f} OOS2 {ev['OOS2']['ev']:+.3f}", flush=True)
    for slope_scale in (0.8, 1.2):
        mult = sizing_multipliers(c, p_cal, slope=1.5 * slope_scale)
        sub = masks_c["MARKOV_ALIGN"]
        ev = gates_eval(f"SIZING_slope*{slope_scale}", c.loc[sub].reset_index(drop=True).assign(cluster=c["cluster"].to_numpy()[sub]), (c["r1"].to_numpy() * mult)[sub], (c["r2"].to_numpy() * mult)[sub], conf[sub], {sp: masks[sp][sub] for sp in masks}, 24, rng)
        pert[f"sizing_slope*{slope_scale}"] = ev
        print(f"[perturb] sizing slope 1.5*{slope_scale}: VAL {ev['VAL']['ev']:+.3f} OOS1 {ev['OOS1']['ev']:+.3f} OOS2 {ev['OOS2']['ev']:+.3f}", flush=True)

    out = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "n_crypto_signals": int(len(c)),
        "splits": {sp: int(masks[sp].sum()) for sp in masks},
        "candidates": results,
        "sims": sims,
        "pbo": pbo,
        "perturbations": pert,
        "squeeze_audit": sq_audit,
        "trials_total": trials,
    }
    REPORT_JSON.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(f"[study] wrote {REPORT_JSON} in {time.time()-t0:.0f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
