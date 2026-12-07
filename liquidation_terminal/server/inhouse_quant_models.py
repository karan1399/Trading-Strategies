#!/usr/bin/env python3
"""
inhouse_quant_models.py — Institutional Quantitative & Market-Maker Equation Engine

Implements empirical, zero-mock-data models verified on live Crypto, TradFi, and FX series:
  1. Volatility Term Structure: Close-to-Close, Parkinson, Garman-Klass, EWMA (0.94),
     and asymmetric GJR-GARCH(1,1,1) conditional forecast + 60-bar ATR percentile & kurtosis.
  2. Time-Series Regime: Rescaled-Range Hurst (H), Lo-MacKinlay Variance Ratio VR(q),
     Ornstein-Uhlenbeck half-life (t_1/2), and Session VWAP Z-Score.
  3. Microstructure: Avellaneda-Stoikov passive reservation price & optimal limit offset,
     Kyle's lambda price impact, Roll effective spread, and Bulk VPIN toxicity.
  4. First-Passage Barrier Odds: Drifted reflection fill probability P_fill(8h/24h),
     absorbing P(TP < SL) (zero-drift & drifted), 4-bar block bootstrap (1200 paths),
     and spread-adjusted net R_eff & EV_R.
  5. Macro & FX Equations: BIS policy carry-to-vol, MT5 swaps, CFTC TFF COT 3y Z-score,
     CME basis bps, triangular parity residual, and rolling OLS DXY/10Y/VIX betas.
  6. Risk Budgeting: Historical 95% VaR / 99% CVaR & bounded Half-Kelly sizing (<= 1% cap).
"""

from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from scipy import optimize, special, stats


def compute_hurst_rs(prices: np.ndarray) -> Optional[float]:
    """Compute log-log Rescaled Range (R/S) Hurst exponent on log returns."""
    if len(prices) < 40:
        return None
    r = np.diff(np.log(np.maximum(prices, 1e-12)))
    n = len(r)
    lags = [k for k in (8, 12, 16, 24, 32, 48, 64, 96) if k <= n // 2]
    if len(lags) < 3:
        return None
    rs_vals: List[float] = []
    used_lags: List[int] = []
    for lag in lags:
        chunks = n // lag
        if chunks < 2:
            continue
        sub_rs: List[float] = []
        for c in range(chunks):
            seg = r[c * lag : (c + 1) * lag]
            dev = seg - np.mean(seg)
            cum = np.cumsum(dev)
            rng = float(np.max(cum) - np.min(cum))
            sd = float(np.std(seg, ddof=1))
            if sd > 1e-12 and rng > 0:
                sub_rs.append(rng / sd)
        if sub_rs:
            rs_vals.append(float(np.mean(sub_rs)))
            used_lags.append(lag)
    if len(rs_vals) < 3:
        return None
    slope, _ = np.polyfit(np.log(used_lags), np.log(rs_vals), 1)
    return round(float(np.clip(slope, 0.05, 0.95)), 3)


def compute_variance_ratio(prices: np.ndarray, q: int = 4) -> Tuple[Optional[float], Optional[float]]:
    """Lo-MacKinlay Variance Ratio VR(q) and heteroskedasticity-robust Z-stat."""
    r = np.diff(np.log(np.maximum(prices, 1e-12)))
    n = len(r)
    if n < max(32, q * 6):
        return None, None
    mu = float(np.mean(r))
    v1 = float(np.var(r, ddof=1))
    if v1 <= 1e-16:
        return None, None
    rq = np.log(np.maximum(prices[q:], 1e-12)) - np.log(np.maximum(prices[:-q], 1e-12))
    vq = float(np.var(rq - q * mu, ddof=1)) / q
    vr = vq / v1
    # Asymptotic variance under heteroskedasticity
    delta = (r - mu) ** 2
    denom_sq = (np.sum(delta)) ** 2
    phi = 0.0
    if denom_sq > 0:
        for k in range(1, q):
            weight = (2.0 * (q - k) / q) ** 2
            num = float(n * np.sum(delta[k:] * delta[:-k]))
            phi += weight * (num / denom_sq)
    z_stat = (vr - 1.0) / math.sqrt(max(phi, 2.0 * (2 * q - 1) * (q - 1) / (3.0 * q * n)))
    return round(float(vr), 3), round(float(z_stat), 2)


def compute_ou_half_life(prices: np.ndarray, bar_minutes: int) -> Dict[str, Any]:
    """Fit AR(1) / Ornstein-Uhlenbeck dS = theta*(mu - S)*dt + sigma dW to estimate half-life."""
    if len(prices) < 30:
        return {"theta": None, "halfLifeBars": None, "halfLifeHours": None, "stationary": False}
    y = np.log(np.maximum(prices, 1e-12))
    y_lag = y[:-1]
    dy = np.diff(y)
    var_x = float(np.var(y_lag))
    if var_x <= 1e-16:
        return {"theta": None, "halfLifeBars": None, "halfLifeHours": None, "stationary": False}
    b = float(np.cov(y_lag, dy)[0, 1] / var_x)
    theta = -b
    if theta <= 1e-4 or theta >= 1.5:
        return {"theta": round(theta, 5), "halfLifeBars": None, "halfLifeHours": None, "stationary": False}
    hl_bars = math.log(2.0) / theta
    return {
        "theta": round(theta, 5),
        "halfLifeBars": round(hl_bars, 2),
        "halfLifeHours": round(hl_bars * bar_minutes / 60.0, 2),
        "stationary": True,
    }


def compute_volatility_suite(candles: List[Dict[str, float]], bar_minutes: int, trading_days_year: float = 252.0) -> Dict[str, Any]:
    """Compute CC, Parkinson, Garman-Klass, EWMA (0.94), GJR-GARCH(1,1,1), ATR%ile, Kurtosis & Skew."""
    n = len(candles)
    if n < 20:
        return {
            "sigmaCcBarPct": 0.0, "sigmaParkinsonBarPct": 0.0, "sigmaGkBarPct": 0.0,
            "ewmaBarPct": 0.0, "gjrGarchBarPct": 0.0, "annVolPct": 0.0,
            "volRatio1d7d": 1.0, "atrPercentile60": 50.0, "excessKurtosis": 0.0, "skewness": 0.0,
        }
    o = np.array([max(float(c["o"]), 1e-12) for c in candles], dtype=np.float64)
    h = np.array([max(float(c["h"]), 1e-12) for c in candles], dtype=np.float64)
    l = np.array([max(float(c["l"]), 1e-12) for c in candles], dtype=np.float64)
    c = np.array([max(float(c["c"]), 1e-12) for c in candles], dtype=np.float64)

    ret = np.diff(np.log(c))
    mu_r = float(np.mean(ret))
    res = ret - mu_r
    sigma_cc = float(np.std(ret, ddof=1)) if len(ret) > 1 else 0.0

    hl_log = np.log(np.maximum(h / l, 1.0))
    co_log = np.log(c / o)
    park_var = float(np.mean(hl_log[-60:] ** 2) / (4.0 * math.log(2.0)))
    sigma_park = math.sqrt(max(park_var, 0.0))

    gk_terms = 0.5 * (hl_log[-60:] ** 2) - (2.0 * math.log(2.0) - 1.0) * (co_log[-60:] ** 2)
    gk_var = float(np.mean(np.maximum(gk_terms, 0.0)))
    sigma_gk = math.sqrt(max(gk_var, 1e-16))

    # EWMA (RiskMetrics lambda = 0.94)
    lam = 0.94
    ewma_v = float(np.var(res)) if len(res) else 1e-8
    for r_i in res[-120:]:
        ewma_v = lam * ewma_v + (1.0 - lam) * (float(r_i) ** 2)
    sigma_ewma = math.sqrt(max(ewma_v, 1e-16))

    # Fast constrained GJR-GARCH(1,1,1) MLE (or EWMA fallback when sample is small)
    sigma_gjr = sigma_ewma
    gjr_params = {"alpha": 0.06, "gamma": 0.05, "beta": 0.87, "fitted": False}
    if len(res) >= 80 and sigma_cc > 1e-8:
        v0 = float(np.var(res))
        r_tail = res[-240:]

        def _nll(params: np.ndarray) -> float:
            w, a, g, b = params
            if w <= 1e-12 or a < 0 or g < 0 or b < 0 or (a + b + 0.5 * g) >= 0.996:
                return 1e9
            ht = v0
            nll = 0.0
            for rt in r_tail:
                ht = max(w + (a + (g if rt < 0 else 0.0)) * (rt * rt) + b * ht, 1e-12)
                nll += math.log(ht) + (rt * rt) / ht
            return nll

        try:
            opt = optimize.minimize(
                _nll,
                x0=np.array([v0 * 0.04, 0.06, 0.04, 0.86]),
                bounds=[(v0 * 1e-4, v0 * 0.5), (0.001, 0.35), (0.0, 0.35), (0.4, 0.96)],
                method="L-BFGS-B",
                options={"maxiter": 40},
            )
            if opt.success and np.isfinite(opt.fun):
                w_f, a_f, g_f, b_f = [float(x) for x in opt.x]
                if (a_f + b_f + 0.5 * g_f) < 0.998:
                    ht = v0
                    for rt in r_tail:
                        ht = max(w_f + (a_f + (g_f if rt < 0 else 0.0)) * (rt * rt) + b_f * ht, 1e-12)
                    sigma_gjr = math.sqrt(ht)
                    gjr_params = {"alpha": round(a_f, 4), "gamma": round(g_f, 4), "beta": round(b_f, 4), "fitted": True}
        except Exception:
            pass

    bars_1d = max(4, int(round(1440.0 / max(1, bar_minutes))))
    bars_7d = min(n - 1, bars_1d * 7)
    s_1d = float(np.std(ret[-bars_1d:], ddof=1)) if len(ret) >= bars_1d + 1 else sigma_cc
    s_7d = float(np.std(ret[-bars_7d:], ddof=1)) if len(ret) >= 12 else sigma_cc
    vol_ratio = s_1d / max(s_7d, 1e-12)

    tr_pct = (h - l) / np.maximum(c, 1e-12) * 100.0
    win_tr = tr_pct[-60:]
    atr_pctile = float(stats.percentileofscore(win_tr, float(win_tr[-1]))) if len(win_tr) >= 5 else 50.0

    kurt = float(stats.kurtosis(ret, fisher=True, bias=False)) if len(ret) >= 12 and np.std(ret) > 0 else 0.0
    skew = float(stats.skew(ret, bias=False)) if len(ret) >= 12 and np.std(ret) > 0 else 0.0

    bars_per_year = (trading_days_year * 24.0 * 60.0) / max(1, bar_minutes)
    eff_bar_vol = 0.55 * sigma_gjr + 0.45 * sigma_gk
    ann_vol = eff_bar_vol * math.sqrt(bars_per_year) * 100.0

    return {
        "sigmaCcBarPct": round(sigma_cc * 100.0, 4),
        "sigmaParkinsonBarPct": round(sigma_park * 100.0, 4),
        "sigmaGkBarPct": round(sigma_gk * 100.0, 4),
        "ewmaBarPct": round(sigma_ewma * 100.0, 4),
        "gjrGarchBarPct": round(sigma_gjr * 100.0, 4),
        "effBarVolPct": round(eff_bar_vol * 100.0, 4),
        "annVolPct": round(ann_vol, 2),
        "volRatio1d7d": round(vol_ratio, 3),
        "atrPercentile60": round(atr_pctile, 1),
        "excessKurtosis": round(kurt, 2),
        "skewness": round(skew, 2),
        "gjrParams": gjr_params,
        "tradingDaysBasis": int(trading_days_year),
    }


def compute_microstructure_metrics(
    candles: List[Dict[str, float]],
    last_px: float,
    eff_bar_vol: float,
    spread_bps: float = 0.5,
    depth_imbalance_pct: float = 0.0,
    kappa_book: Optional[float] = None,
    bar_minutes: int = 15,
    decimals: int = 4,
) -> Dict[str, Any]:
    """Compute Avellaneda-Stoikov passive reservation & limit offset, Kyle lambda, Roll spread & VPIN."""
    n = len(candles)
    c = np.array([float(x["c"]) for x in candles], dtype=np.float64)
    qv = np.array([max(float(x.get("qvol") or 1000.0), 1.0) for x in candles], dtype=np.float64)
    tb = np.array([float(x.get("taker_buy_qvol") or 0.5 * qv[i]) for i, x in enumerate(candles)], dtype=np.float64)

    dp = np.diff(c)
    dp_pct = np.diff(np.log(np.maximum(c, 1e-12)))

    # 1. Roll Effective Spread (bps): 2 * sqrt(max(0, -Cov(dp_t, dp_{t-1}))) / P * 10^4
    roll_bps = 0.0
    if len(dp) >= 12:
        cov1 = float(np.cov(dp[1:], dp[:-1])[0, 1])
        if cov1 < 0 and last_px > 0:
            roll_bps = (2.0 * math.sqrt(-cov1) / last_px) * 10000.0

    # 2. Kyle's Lambda (price impact bps per $100k net signed dollar flow)
    signed_usd = (2.0 * tb - qv)[1:]
    kyle_bps_100k = 0.0
    if len(signed_usd) >= 12 and np.var(signed_usd) > 1e-6:
        # OLS slope dp_pct / signed_usd
        lam_raw = float(np.cov(dp_pct, signed_usd)[0, 1] / np.var(signed_usd))
        kyle_bps_100k = max(0.0, lam_raw * 100000.0 * 10000.0)

    # 3. Bulk VPIN Flow Toxicity [0, 1] over trailing 24 bars
    win_tb = tb[-24:]
    win_qv = qv[-24:]
    vpin = float(np.sum(np.abs(2.0 * win_tb - win_qv)) / max(float(np.sum(win_qv)), 1.0))

    # 4. Avellaneda-Stoikov Reservation Price & Optimal Passive Offset
    # q in [-1, 1] derived from live orderbook imbalance; gamma = risk aversion; tau = 1h normalized
    q_inv = float(np.clip(-depth_imbalance_pct / 100.0, -1.0, 1.0))
    gamma = 0.25
    tau_bars = max(1.0, 60.0 / max(1, bar_minutes))
    sigma_px_rel = max(eff_bar_vol, 1e-5)
    kappa = float(np.clip(kappa_book if kappa_book and kappa_book > 0 else (25.0 if last_px < 200 else 15.0), 1.0, 150.0))
    # Fractional optimal half-offset in return units
    res_shift_rel = -q_inv * gamma * (sigma_px_rel ** 2) * tau_bars
    half_spread_rel = 0.5 * gamma * (sigma_px_rel ** 2) * tau_bars + (1.0 / gamma) * math.log(1.0 + gamma / kappa) * 0.0025
    half_spread_bps = max(spread_bps * 0.5, min(sigma_px_rel * 15000.0, half_spread_rel * 10000.0))
    opt_bid = last_px * (1.0 + res_shift_rel - half_spread_bps / 10000.0)
    opt_ask = last_px * (1.0 + res_shift_rel + half_spread_bps / 10000.0)

    return {
        "kyleLambdaBpsPer100k": round(kyle_bps_100k, 4),
        "rollSpreadBps": round(roll_bps, 3),
        "quotedSpreadBps": round(spread_bps, 3),
        "vpinToxicity": round(vpin, 3),
        "vpinRegime": "HIGH_CASCADE_RISK" if vpin >= 0.58 else ("ELEVATED" if vpin >= 0.38 else "BALANCED"),
        "avellanedaStoikov": {
            "reservationPrice": round(last_px * (1.0 + res_shift_rel), decimals),
            "optimalHalfOffsetBps": round(half_spread_bps, 2),
            "optimalPassiveBid": round(opt_bid, decimals),
            "optimalPassiveAsk": round(opt_ask, decimals),
            "gamma": gamma,
            "kappa": round(kappa, 2),
            "inventoryQ": round(q_inv, 3),
        },
    }


def evaluate_barrier_candidate(
    side: str,
    spot: float,
    entry: float,
    sl: float,
    tp: float,
    spread_px: float,
    sigma_bar: float,
    mu_bar: float,
    bar_minutes: int,
    log_returns: np.ndarray,
    seed_ts: int = 0,
    decimals: int = 4,
) -> Dict[str, Any]:
    """
    Evaluate spread-adjusted effR, analytical reflection fill odds, drifted double-barrier P(TP<SL),
    and deterministic 4-bar circular block bootstrap (1200 empirical paths over 24h).
    """
    s_l = "long" if str(side).lower().startswith("l") else "short"
    d_sl = abs(entry - sl)
    d_tp = abs(tp - entry)
    if spot <= 0 or entry <= 0 or d_sl <= 1e-12 or d_tp <= 1e-12 or sigma_bar <= 1e-9:
        return {"ok": False, "side": s_l, "verdict": "INVALID"}

    raw_r = d_tp / d_sl
    eff_r = max(0.0, d_tp - spread_px) / (d_sl + spread_px)

    # Distance to fill in log-space from current spot
    d_fill = abs(math.log(max(entry, 1e-12) / max(spot, 1e-12)))
    # If entry is already at/through spot for limit, fill is immediate ~1.0
    Immediate = (s_l == "long" and entry >= spot) or (s_l == "short" and entry <= spot)

    def _p_fill_h(hours: float) -> float:
        if Immediate:
            return 1.0
        n_b = max(1.0, (hours * 60.0) / max(1, bar_minutes))
        sig_t = sigma_bar * math.sqrt(n_b)
        drift_signed = (-mu_bar if entry < spot else mu_bar) * n_b
        # Brownian reflection principle with drift: Phi((-d + m)/s) + exp(2*m*d/s^2)*Phi((-d - m)/s)
        p1 = 0.5 * float(special.erfc((d_fill - drift_signed) / max(sig_t * math.sqrt(2.0), 1e-12)))
        exp_arg = float(np.clip((2.0 * drift_signed * d_fill) / max(sig_t * sig_t, 1e-12), -30.0, 20.0))
        p2 = math.exp(exp_arg) * 0.5 * float(special.erfc((d_fill + drift_signed) / max(sig_t * math.sqrt(2.0), 1e-12)))
        return float(np.clip(p1 + p2, 0.0, 1.0))

    p_fill_8h = _p_fill_h(8.0)
    p_fill_24h = _p_fill_h(24.0)

    # Double barrier win probability (Zero-Drift & Drift-Adjusted Brownian)
    a_log = abs(math.log(max(entry + d_sl if s_l == "short" else entry - d_sl, 1e-12) / entry))
    b_log = abs(math.log(max(entry - d_tp if s_l == "short" else entry + d_tp, 1e-12) / entry))
    p_win_zero = a_log / max(a_log + b_log, 1e-12)

    mu_dir = mu_bar if s_l == "long" else -mu_bar
    sig2 = max(sigma_bar * sigma_bar, 1e-12)
    z_parm = (2.0 * mu_dir) / sig2
    if abs(z_parm * max(a_log, b_log)) < 1e-4:
        p_win_drift = p_win_zero
    else:
        ea = math.exp(float(np.clip(-z_parm * a_log, -25.0, 25.0)))
        eb = math.exp(float(np.clip(z_parm * b_log, -25.0, 25.0)))
        denom = ea - eb
        p_win_drift = p_win_zero if abs(denom) < 1e-12 else float(np.clip((ea - 1.0) / denom, 0.01, 0.99))

    # Empirical 4-bar Circular Block Bootstrap (1,200 paths over 24h) preserving tail & vol clustering
    bs_fill_24 = p_fill_24h
    bs_win = p_win_drift
    horizon_bars = max(8, min(192, int(round(24.0 * 60.0 / max(1, bar_minutes)))))
    if len(log_returns) >= 24:
        n_paths = 1200
        blk = 4
        n_ret = len(log_returns)
        rng = np.random.default_rng(abs(int(seed_ts)) % (2**31 - 1) or 42)
        n_blks = (horizon_bars + blk - 1) // blk
        starts = rng.integers(0, n_ret, size=(n_paths, n_blks))
        idx = (starts[:, :, None] + np.arange(blk)[None, None, :]) % n_ret
        paths_r = idx.reshape(n_paths, n_blks * blk)[:, :horizon_bars]
        sim_r = log_returns[paths_r]
        cum_px = spot * np.exp(np.cumsum(sim_r, axis=1))
        if Immediate:
            filled = np.ones(n_paths, dtype=bool)
            fill_bar = np.zeros(n_paths, dtype=int)
        else:
            hit_fill = (cum_px <= entry) if s_l == "long" else (cum_px >= entry)
            filled = np.any(hit_fill, axis=1)
            fill_bar = np.argmax(hit_fill, axis=1)
        bs_fill_24 = float(np.mean(filled))
        wins = 0
        decided = 0
        for pi in np.where(filled)[0]:
            sub_px = cum_px[pi, fill_bar[pi] :]
            if s_l == "long":
                tp_hits = np.where(sub_px >= tp)[0]
                sl_hits = np.where(sub_px <= sl)[0]
            else:
                tp_hits = np.where(sub_px <= tp)[0]
                sl_hits = np.where(sub_px >= sl)[0]
            t_i = int(tp_hits[0]) if len(tp_hits) else 10**9
            s_i = int(sl_hits[0]) if len(sl_hits) else 10**9
            if min(t_i, s_i) < 10**9:
                decided += 1
                if t_i < s_i:
                    wins += 1
        if decided >= 25:
            bs_win = wins / decided

    p_win_blend = 0.50 * bs_win + 0.30 * p_win_drift + 0.20 * p_win_zero
    ev_r = p_win_blend * eff_r - (1.0 - p_win_blend)
    ev_weighted = p_fill_24h * ev_r

    fails: List[str] = []
    if eff_r < 2.0:
        fails.append(f"effR={eff_r:.2f}<2.0")
    if p_fill_24h < 0.25:
        fails.append(f"P_fill(24h)={p_fill_24h*100:.0f}%<25%")
    if ev_r <= 0.0:
        fails.append(f"EV_R={ev_r:+.2f}<=0")
    verdict = "PASS" if not fails else ("CONDITIONAL" if len(fails) == 1 and ev_r > 0 else "REJECT")

    return {
        "ok": True,
        "side": s_l,
        "entry": round(entry, decimals),
        "sl": round(sl, decimals),
        "tp": round(tp, decimals),
        "rawR": round(raw_r, 2),
        "effR": round(eff_r, 2),
        "pFill8h": round(p_fill_8h, 3),
        "pFill24h": round(p_fill_24h, 3),
        "pWinZeroDrift": round(p_win_zero, 3),
        "pWinDrifted": round(p_win_drift, 3),
        "pWinBootstrap": round(bs_win, 3),
        "bsFill24h": round(bs_fill_24, 3),
        "pWinBlend": round(p_win_blend, 3),
        "evR": round(ev_r, 3),
        "fillAdjEvR": round(ev_weighted, 3),
        "verdict": verdict,
        "failReasons": fails,
    }


def _rolling_macro_betas(candles: List[Dict[str, float]], decimals: int = 4) -> Dict[str, Any]:
    """Compute empirical OLS betas against Yahoo `DX-Y.NYB` (DXY), `^TNX` (US10Y), and `^VIX` on 1h closed returns."""
    from liquidation_terminal.server.inhouse_fx_engine import fetch_yahoo_series

    out: Dict[str, Any] = {"betaDxy": None, "betaUs10y": None, "betaVix": None, "sampleBars": 0}
    if len(candles) < 20:
        return out
    asset_ret: Dict[int, float] = {}
    for i in range(1, len(candles)):
        c0, c1 = float(candles[i - 1]["c"]), float(candles[i]["c"])
        ts_hr = (int(candles[i]["ts"]) // 3600) * 3600
        if c0 > 0 and c1 > 0:
            asset_ret[ts_hr] = asset_ret.get(ts_hr, 0.0) + math.log(c1 / c0)

    def _beta_vs(ticker: str) -> Optional[Tuple[float, int]]:
        rows = fetch_yahoo_series(ticker, interval="1h", rng="1mo")
        if len(rows) < 20:
            return None
        xs: List[float] = []
        ys: List[float] = []
        for i in range(1, len(rows)):
            ts_hr = (int(rows[i]["ts"]) // 3600) * 3600
            if ts_hr in asset_ret and rows[i - 1]["c"] > 0 and rows[i]["c"] > 0:
                xs.append(math.log(rows[i]["c"] / rows[i - 1]["c"]))
                ys.append(asset_ret[ts_hr])
        if len(xs) < 16 or np.var(xs) <= 1e-14:
            return None
        b = float(np.cov(ys, xs)[0, 1] / np.var(xs))
        return round(b, 3), len(xs)

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=3) as macro_pool:
        fut_dxy = macro_pool.submit(_beta_vs, "DX-Y.NYB")
        fut_tnx = macro_pool.submit(_beta_vs, "^TNX")
        fut_vix = macro_pool.submit(_beta_vs, "^VIX")
        res_dxy = fut_dxy.result()
        res_tnx = fut_tnx.result()
        res_vix = fut_vix.result()
    if res_dxy:
        out["betaDxy"], out["sampleBars"] = res_dxy
    if res_tnx:
        out["betaUs10y"] = res_tnx[0]
        out["sampleBars"] = max(out["sampleBars"], res_tnx[1])
    if res_vix:
        out["betaVix"] = res_vix[0]
    return out


def build_quant_telemetry(
    sym: str,
    tf: str = "15m",
    window: str = "7d",
    equity_usd: float = 0.0,
    max_book_risk_usd: float = 25.0,
    preloaded_chart: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build full Hedge-Fund Quant & Market-Maker analytical payload for Crypto, TradFi, or Forex."""
    from liquidation_terminal.server.inhouse_fx_engine import (
        fetch_bis_policy_rates,
        fetch_fx_cot_positioning,
        fetch_mt5_fx_snapshot,
        fetch_yahoo_series,
        get_fx_spec,
        is_fx_symbol,
    )
    from liquidation_terminal.server.inhouse_liq_engine import (
        TF_MINUTES,
        WINDOW_DAYS,
        build_chart_payload,
        fetch_live_dom_snapshot,
        load_hybrid_klines_and_oi,
    )

    # Unknown/invalid account values must never produce a positive risk sleeve.
    equity_usd = float(equity_usd) if math.isfinite(float(equity_usd)) and float(equity_usd) > 0 else 0.0
    max_book_risk_usd = float(max_book_risk_usd) if math.isfinite(float(max_book_risk_usd)) and float(max_book_risk_usd) > 0 else 0.0
    t0 = time.time()
    tf_k = tf.lower().strip() if tf.lower().strip() in TF_MINUTES else "15m"
    win_k = window.lower().strip() if window.lower().strip() in WINDOW_DAYS else "7d"
    bar_min = TF_MINUTES[tf_k]
    is_fx = is_fx_symbol(sym)
    fx_spec = get_fx_spec(sym) if is_fx else None
    decimals = fx_spec["decimals"] if fx_spec else 4

    has_full_preloaded = (
        isinstance(preloaded_chart, dict)
        and isinstance(preloaded_chart.get("candles"), list)
        and len(preloaded_chart.get("candles") or []) >= 12
        and bool(preloaded_chart.get("keyLevels"))
    )
    if has_full_preloaded:
        chart_data = preloaded_chart
        kl = [
            {
                "ts": int(r.get("ts", r.get("time", 0))),
                "o": float(r.get("o", r.get("open", 0.0))),
                "h": float(r.get("h", r.get("high", 0.0))),
                "l": float(r.get("l", r.get("low", 0.0))),
                "c": float(r.get("c", r.get("close", 0.0))),
                "qvol": float(r.get("qvol") or 0.0),
                "taker_buy_qvol": float(r.get("taker_buy_qvol", r.get("takerBuyQvol", 0.0)) or 0.0),
            }
            for r in preloaded_chart["candles"]
        ]
        src_meta = {
            "liveStats": preloaded_chart.get("liveStats") or {},
            **(preloaded_chart.get("sources") or {}),
        }
    else:
        kl, _oi, src_meta = load_hybrid_klines_and_oi(sym, tf_k, win_k)
    if len(kl) < 12:
        raise ValueError(f"Insufficient candles for quant analysis on {sym}")

    from concurrent.futures import ThreadPoolExecutor

    def _safe_dom() -> Optional[Dict[str, Any]]:
        try:
            return fetch_live_dom_snapshot(sym, levels=16)
        except Exception:
            return None

    need_chart = not (isinstance(preloaded_chart, dict) and preloaded_chart.get("keyLevels"))
    with ThreadPoolExecutor(max_workers=3) as q_pool:
        fut_chart = (
            q_pool.submit(build_chart_payload, sym, tf=tf_k, window=win_k, model_id=1, mode="coin")
            if need_chart
            else None
        )
        fut_dom = q_pool.submit(_safe_dom)
        fut_betas = q_pool.submit(_rolling_macro_betas, kl, decimals)
        chart_data = fut_chart.result() if fut_chart is not None else preloaded_chart
        dom = fut_dom.result()
        betas = fut_betas.result()
    last_px = float(chart_data.get("lastPrice") or kl[-1]["c"])
    if not is_fx:
        decimals = 1 if last_px >= 1000 else (2 if last_px >= 20 else (4 if last_px >= 1 else 6))

    closes = np.array([float(c["c"]) for c in kl], dtype=np.float64)
    log_ret = np.diff(np.log(np.maximum(closes, 1e-12)))
    mu_bar = float(np.mean(log_ret[-48:])) if len(log_ret) >= 12 else 0.0

    vol_suite = compute_volatility_suite(kl, bar_min, trading_days_year=252.0 if is_fx else 365.0)
    hurst = compute_hurst_rs(closes)
    vr4, vr4_z = compute_variance_ratio(closes, q=4)
    vr16, vr16_z = compute_variance_ratio(closes, q=16)
    ou = compute_ou_half_life(closes, bar_min)

    # Session/Window VWAP Z-Score
    qvols = np.array([max(float(c.get("qvol") or 1.0), 1.0) for c in kl[-96:]], dtype=np.float64)
    cl_tail = closes[-len(qvols) :]
    vwap = float(np.sum(cl_tail * qvols) / np.sum(qvols))
    vwap_sd = float(np.sqrt(np.sum(qvols * (cl_tail - vwap) ** 2) / np.sum(qvols)))
    vwap_z = (last_px - vwap) / max(vwap_sd, 1e-12)

    if hurst is not None and hurst < 0.45 and (vr4 or 1.0) < 0.92:
        reg_lbl = "MEAN_REVERTING"
    elif hurst is not None and hurst > 0.55 and (vr4 or 1.0) > 1.05:
        reg_lbl = "PERSISTENT_TREND"
    elif vol_suite["atrPercentile60"] <= 18.0:
        reg_lbl = "COMPRESSION_COIL"
    elif vol_suite["volRatio1d7d"] >= 1.35 or vol_suite["atrPercentile60"] >= 85.0:
        reg_lbl = "VOL_EXPANSION"
    else:
        reg_lbl = "BALANCED_DIFFUSIVE"

    # Live DOM snapshot + kappa book decay proxy
    spread_bps = float((src_meta.get("liveStats") or {}).get("spreadBps") or 0.8)
    imb_pct = 0.0
    kappa_book = None
    if dom and dom.get("ok"):
        if dom.get("spreadBps") and dom["spreadBps"] > 0:
            spread_bps = float(dom["spreadBps"])
        imb_pct = float(dom.get("imbalancePct") or 0.0)
        tot_depth = float(dom.get("bidTotalUsd", 0.0)) + float(dom.get("askTotalUsd", 0.0))
        if tot_depth > 0:
            kappa_book = float(np.clip(math.log10(max(tot_depth, 100.0)) * 8.0, 4.0, 120.0))

    eff_vol_bar = max(vol_suite["effBarVolPct"] / 100.0, 1e-5)
    micro = compute_microstructure_metrics(
        kl,
        last_px=last_px,
        eff_bar_vol=eff_vol_bar,
        spread_bps=spread_bps,
        depth_imbalance_pct=imb_pct,
        kappa_book=kappa_book,
        bar_minutes=bar_min,
        decimals=decimals,
    )

    # Construct Long & Short candidates from top liquidity shelves + Avellaneda-Stoikov passive entry
    atr_px = float(np.mean([float(x["h"]) - float(x["l"]) for x in kl[-14:]]))
    spread_px = last_px * (spread_bps / 10000.0)
    abv = chart_data.get("keyLevels", {}).get("above") or []
    bel = chart_data.get("keyLevels", {}).get("below") or []
    opt_bid = float(micro["avellanedaStoikov"]["optimalPassiveBid"])
    opt_ask = float(micro["avellanedaStoikov"]["optimalPassiveAsk"])

    long_entry = min(opt_bid, float(bel[0]["price"]) if bel else opt_bid) if bel and abs(bel[0]["price"] / last_px - 1.0) <= 0.015 else opt_bid
    short_entry = max(opt_ask, float(abv[0]["price"]) if abv else opt_ask) if abv and abs(abv[0]["price"] / last_px - 1.0) <= 0.015 else opt_ask
    deepest_bel = float(bel[-1]["price"]) if bel else (long_entry - 1.8 * atr_px)
    deepest_abv = float(abv[-1]["price"]) if abv else (short_entry + 1.8 * atr_px)

    long_sl = min(deepest_bel - 0.5 * atr_px, long_entry - max(1.2 * atr_px, spread_px * 4.0))
    long_tp = max(float(abv[-1]["price"]) if abv else (long_entry + 2.4 * abs(long_entry - long_sl)), long_entry + 2.2 * abs(long_entry - long_sl))

    short_sl = max(deepest_abv + 0.5 * atr_px, short_entry + max(1.2 * atr_px, spread_px * 4.0))
    short_tp = min(float(bel[-1]["price"]) if bel else (short_entry - 2.4 * abs(short_sl - short_entry)), short_entry - 2.2 * abs(short_sl - short_entry))

    ts_seed = int(kl[-1]["ts"])
    cand_long = evaluate_barrier_candidate("long", last_px, long_entry, long_sl, long_tp, spread_px, eff_vol_bar, mu_bar, bar_min, log_ret, ts_seed + 1, decimals)
    cand_short = evaluate_barrier_candidate("short", last_px, short_entry, short_sl, short_tp, spread_px, eff_vol_bar, mu_bar, bar_min, log_ret, ts_seed + 2, decimals)

    # Risk / Tail CVaR & Half-Kelly Sizing
    var95_pct = float(-np.percentile(log_ret, 5.0) * 100.0) if len(log_ret) >= 20 else eff_vol_bar * 1.645 * 100.0
    tail_1pct = log_ret[log_ret <= np.percentile(log_ret, 1.0)] if len(log_ret) >= 40 else log_ret[:1]
    cvar99_pct = float(-np.mean(tail_1pct) * 100.0) if len(tail_1pct) > 0 else eff_vol_bar * 2.665 * 100.0

    best_cand = cand_long if cand_long.get("evR", -9) >= cand_short.get("evR", -9) else cand_short
    best_ev = float(best_cand.get("evR") or 0.0)
    p_w = float(best_cand.get("pWinBlend") or 0.5)
    r_e = max(float(best_cand.get("effR") or 2.0), 0.1)
    kelly_full = max(0.0, (p_w * (r_e + 1.0) - 1.0) / r_e)
    half_kelly_pct = round(min(2.5, kelly_full * 0.5 * 100.0), 2)
    # Never recommend positive dollar risk on unknown equity or negative-EV / zero-Kelly setups.
    if equity_usd <= 0.0 or max_book_risk_usd <= 0.0 or kelly_full <= 0.0 or best_ev <= 0.0:
        rec_risk_usd = 0.0
    else:
        raw_risk_usd = equity_usd * min(0.0025, max(0.0005, (kelly_full * 0.5) * 0.05))
        # The preferred sleeve floor cannot override account/book caps. Round down
        # to cents so even a sub-dollar account cannot exceed the 1% ceiling.
        risk_cap = min(6.0, max_book_risk_usd * 0.5, equity_usd * 0.01)
        rec_risk_usd = math.floor(min(risk_cap, max(2.50, raw_risk_usd)) * 100) / 100.0

    fx_macro: Dict[str, Any] = {"supported": is_fx, "betas": betas}
    if is_fx and fx_spec:
        with ThreadPoolExecutor(max_workers=4) as fx_pool:
            f_bis = fx_pool.submit(fetch_bis_policy_rates)
            f_snap = fx_pool.submit(fetch_mt5_fx_snapshot, fx_spec["pair"])
            f_cot = fx_pool.submit(fetch_fx_cot_positioning, fx_spec["pair"])
            f_fut = (
                fx_pool.submit(fetch_yahoo_series, fx_spec["cme_fut"], "15m", "1d")
                if fx_spec.get("cme_fut")
                else None
            )
            bis = f_bis.result()
            mt5_snap = f_snap.result()
            cot = f_cot.result()
            fut_rows = f_fut.result() if f_fut is not None else None
        b_rate = bis.get(fx_spec["bis"][0], {}).get("rate")
        q_rate = bis.get(fx_spec["bis"][1], {}).get("rate")
        policy_diff = round(float(b_rate) - float(q_rate), 3) if (b_rate is not None and q_rate is not None) else None
        carry_to_vol = round(policy_diff / max(vol_suite["annVolPct"], 0.1), 3) if policy_diff is not None else None

        # CME futures spot basis in bps
        cme_basis_bps = None
        if fut_rows and last_px > 0:
            fut_px = (1.0 / fut_rows[-1]["c"]) if (fx_spec.get("cme_inv") and fut_rows[-1]["c"] > 0) else fut_rows[-1]["c"]
            cme_basis_bps = round((fut_px / last_px - 1.0) * 10000.0, 2)

        # Triangular consistency check for EURUSD/USDJPY/EURJPY
        tri_res_bps = None
        if fx_spec["pair"] in ("EURUSD", "USDJPY", "EURJPY"):
            e1 = fetch_mt5_fx_snapshot("EURUSD")
            e2 = fetch_mt5_fx_snapshot("USDJPY")
            e3 = fetch_mt5_fx_snapshot("EURJPY")
            if e1 and e2 and e3 and e3["mid"] > 0:
                tri_res_bps = round((e1["mid"] * e2["mid"] / e3["mid"] - 1.0) * 10000.0, 2)

        fx_macro.update({
            "pair": fx_spec["pair"],
            "policyRateBasePct": b_rate,
            "policyRateQuotePct": q_rate,
            "policyDiffPct": policy_diff,
            "carryToVol": carry_to_vol,
            "mt5SwapLong": mt5_snap.get("swapLong") if mt5_snap else None,
            "mt5SwapShort": mt5_snap.get("swapShort") if mt5_snap else None,
            "cmeBasisBps": cme_basis_bps,
            "triArbResidualBps": tri_res_bps,
            "cot": cot,
        })

    quant_out: Dict[str, Any] = {
        "ok": True,
        "sym": (fx_spec["pair"] if fx_spec else sym.upper().strip()),
        "assetClass": "forex" if is_fx else "crypto_tradfi",
        "tf": tf_k,
        "window": win_k,
        "spotPrice": round(last_px, decimals),
        "priceDecimals": decimals,
        "volatility": vol_suite,
        "regime": {
            "label": reg_lbl,
            "hurst": hurst,
            "vr4": vr4,
            "vr4Z": vr4_z,
            "vr16": vr16,
            "vr16Z": vr16_z,
            "ouHalfLife": ou,
            "vwap": round(vwap, decimals),
            "vwapZScore": round(vwap_z, 2),
        },
        "microstructure": micro,
        "candidates": {
            "long": cand_long,
            "short": cand_short,
            "preferredSide": best_cand.get("side") if best_ev > 0.0 else None,
        },
        "fxMacro": fx_macro,
        "sizing": {
            "var95BarPct": round(var95_pct, 4),
            "cvar99BarPct": round(cvar99_pct, 4),
            "halfKellyPct": half_kelly_pct,
            "recommendedRiskUsd": rec_risk_usd,
            "bookCapUsd": max_book_risk_usd,
            "equityUsd": equity_usd,
        },
        "computeMs": round((time.time() - t0) * 1000.0, 1),
        "generatedAt": int(time.time()),
    }
    if src_meta.get("stale") or chart_data.get("stale"):
        quant_out["stale"] = True
        quant_out["staleAgeSec"] = src_meta.get("staleAgeSec") or chart_data.get("staleAgeSec") or 0.0
        quant_out["degraded"] = True
        quant_out["reason"] = src_meta.get("reason") or chart_data.get("reason")
    return quant_out
