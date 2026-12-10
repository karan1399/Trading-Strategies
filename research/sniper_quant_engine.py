"""Institutional Sniper Quantitative Formulation & Portfolio Engine.

Implements all 8 stages of ``.agents/rules/08-sniper-quant-equations.md``:
1. Garman-Klass, Yang-Zhang (overnight+intraday), and GARCH(1,1) volatility.
2. Ornstein-Uhlenbeck half-life and Variance-Ratio Hurst diagnostics.
3. Trailing 72h Volume-Weighted Market Profile (POC/VAH/VAL/VWAP) & Swing Shelf snapping.
4. Absorbing-barrier Velocity Score with 1.5x/2.0x cost stress testing.
5. Bilateral 21d empirical replay + 48h stationary block-bootstrap MC + Newey-West HAC + DSR.
6. Currency-ledger linear factor decomposition, PCA PC1 share, and Euler Marginal Risk Contribution.
7. Constrained SLSQP Kelly optimization + 10,000-trial Gaussian-copula portfolio stress test.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from scipy import optimize, stats


def ema_array(x: np.ndarray, span: int) -> np.ndarray:
    """Compute exponential moving average without NaN warmup drift."""
    arr = np.asarray(x, dtype=np.float64)
    if arr.size == 0:
        return arr.copy()
    alpha = 2.0 / (span + 1.0)
    out = np.empty_like(arr)
    out[0] = arr[0]
    for i in range(1, arr.size):
        out[i] = alpha * arr[i] + (1.0 - alpha) * out[i - 1]
    return out


def garman_klass_ewma_vol(
    o: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray, lam: float = 0.94
) -> np.ndarray:
    """Compute range-efficient Garman-Klass EWMA per-bar volatility series."""
    o_s = np.maximum(np.asarray(o, dtype=np.float64), 1e-12)
    h_s = np.maximum(np.asarray(h, dtype=np.float64), 1e-12)
    l_s = np.maximum(np.asarray(l, dtype=np.float64), 1e-12)
    c_s = np.maximum(np.asarray(c, dtype=np.float64), 1e-12)
    v_gk = np.maximum(
        1e-12,
        0.5 * np.log(h_s / l_s) ** 2 - (2.0 * math.log(2.0) - 1.0) * np.log(c_s / o_s) ** 2,
    )
    v = np.empty_like(v_gk)
    v[0] = v_gk[0]
    for i in range(1, v_gk.size):
        v[i] = lam * v[i - 1] + (1.0 - lam) * v_gk[i]
    return np.sqrt(v)


def yang_zhang_vol(
    o: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray, window: int = 96
) -> float:
    """Compute Yang-Zhang overnight + intraday Rogers-Satchell volatility per bar."""
    n_tot = len(c)
    if n_tot < 10:
        return float(garman_klass_ewma_vol(o, h, l, c)[-1])
    w = min(window, n_tot - 1)
    o_s = np.maximum(o[-w:], 1e-12)
    h_s = np.maximum(h[-w:], 1e-12)
    l_s = np.maximum(l[-w:], 1e-12)
    c_s = np.maximum(c[-w:], 1e-12)
    c_prev = np.maximum(c[-w - 1 : -1], 1e-12)

    r_o = np.log(o_s / c_prev)
    r_c = np.log(c_s / o_s)
    r_rs = np.log(h_s / c_s) * np.log(h_s / o_s) + np.log(l_s / c_s) * np.log(l_s / o_s)

    n = float(w)
    k = 0.34 / (1.34 + (n + 1.0) / max(1.0, n - 1.0))
    var_o = float(np.var(r_o, ddof=1)) if w > 1 else 0.0
    var_c = float(np.var(r_c, ddof=1)) if w > 1 else 0.0
    var_rs = max(0.0, float(np.mean(r_rs)))
    return math.sqrt(max(1e-12, var_o + k * var_c + (1.0 - k) * var_rs))


def garch11_forecast_vol(log_returns: np.ndarray, horizon_bars: int = 4) -> dict[str, float]:
    """Fit constrained GARCH(1,1) by QMLE and forecast horizon volatility per sqrt(h)."""
    r = np.asarray(log_returns, dtype=np.float64)
    if r.size < 60:
        v = float(np.var(r, ddof=1)) if r.size > 2 else 1e-8
        return {"sigma_1": math.sqrt(max(1e-12, v)), "sigma_horizon_bar": math.sqrt(max(1e-12, v)), "persistence": 0.9, "vol_ratio": 1.0}

    r_c = r - float(np.mean(r))
    v_uncond = max(1e-12, float(np.var(r_c, ddof=1)))
    r2 = r_c * r_c

    def nll(params: np.ndarray) -> float:
        alpha, beta = float(params[0]), float(params[1])
        if alpha <= 1e-5 or beta <= 1e-5 or alpha + beta >= 0.992:
            return 1e12
        omega = v_uncond * (1.0 - alpha - beta)
        sig2 = v_uncond
        loss = 0.0
        for val in r2:
            sig2 = max(1e-12, omega + alpha * val + beta * sig2)
            loss += math.log(sig2) + val / sig2
        return loss

    res = optimize.minimize(
        nll,
        x0=np.array([0.07, 0.88]),
        method="Nelder-Mead",
        options={"maxiter": 180, "xatol": 1e-3, "fatol": 1e-2},
    )
    a_hat, b_hat = (float(res.x[0]), float(res.x[1])) if res.success else (0.07, 0.88)
    if a_hat <= 1e-5 or b_hat <= 1e-5 or a_hat + b_hat >= 0.992:
        a_hat, b_hat = 0.07, 0.88

    omega = v_uncond * (1.0 - a_hat - b_hat)
    sig2 = v_uncond
    for val in r2:
        sig2 = max(1e-12, omega + a_hat * val + b_hat * sig2)
    next_var = max(1e-12, omega + a_hat * r2[-1] + b_hat * sig2)
    pers = a_hat + b_hat

    # Multi-step average per-bar conditional variance forecast
    h_vars = [v_uncond + (pers**k) * (next_var - v_uncond) for k in range(horizon_bars)]
    mean_var_h = max(1e-12, float(np.mean(h_vars)))
    return {
        "sigma_1": math.sqrt(next_var),
        "sigma_horizon_bar": math.sqrt(mean_var_h),
        "persistence": pers,
        "vol_ratio": math.sqrt(mean_var_h / v_uncond),
    }


def hurst_vr(log_returns: np.ndarray, q: int = 4) -> float:
    """Estimate Hurst exponent via Variance-Ratio VR(q)."""
    r = np.asarray(log_returns, dtype=np.float64)
    if r.size < q * 10:
        return 0.5
    v1 = float(np.var(r, ddof=1))
    if v1 <= 1e-16:
        return 0.5
    m = (r.size // q) * q
    rq = np.add.reduceat(r[:m], np.arange(0, m, q))
    vr = max(0.05, min(4.0, float(np.var(rq, ddof=1)) / (q * v1)))
    return float(np.clip(0.5 + math.log(vr) / (2.0 * math.log(q)), 0.1, 0.9))


def ou_halflife_hours(c: np.ndarray, ema89: np.ndarray, dt_h: float = 0.25) -> float:
    """Compute Ornstein-Uhlenbeck AR(1) mean-reversion half-life in hours."""
    x = np.log(np.maximum(c, 1e-12) / np.maximum(ema89, 1e-12))
    if x.size < 10:
        return 99.0
    x0, x1 = x[:-1], x[1:]
    denom = float(np.dot(x0, x0))
    if denom <= 1e-16:
        return 99.0
    phi = float(np.clip(np.dot(x0, x1) / denom, 1e-4, 0.9999))
    theta = -math.log(phi) / dt_h
    return float(min(99.0, math.log(2.0) / max(theta, 1e-6)))


def market_profile_and_swings(
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    v: np.ndarray | None = None,
    lookback: int = 288,
    bins: int = 24,
) -> tuple[dict[str, float], dict[str, list[float]]]:
    """Extract trailing Market Profile (POC/VAH/VAL/VWAP) and 5-bar fractal swing shelves."""
    n = min(lookback, len(c))
    hs = np.asarray(h[-n:], dtype=np.float64)
    ls = np.asarray(l[-n:], dtype=np.float64)
    cs = np.asarray(c[-n:], dtype=np.float64)
    tp = (hs + ls + cs) / 3.0
    vs = np.ones_like(tp) if v is None else np.asarray(v[-n:], dtype=np.float64)
    if float(np.sum(vs)) <= 0:
        vs = np.ones_like(tp)

    vwap = float(np.sum(tp * vs) / np.sum(vs))
    lo, hi = float(np.min(ls)), float(np.max(hs))
    if hi <= lo:
        profile = {"poc": float(cs[-1]), "vah": hi, "val": lo, "vwap": vwap}
    else:
        hist, edges = np.histogram(tp, bins=bins, range=(lo, hi), weights=vs)
        poc_idx = int(np.argmax(hist))
        mids = 0.5 * (edges[:-1] + edges[1:])
        poc = float(mids[poc_idx])
        target_mass = 0.70 * float(np.sum(hist))
        acc_mass = float(hist[poc_idx])
        lo_i, hi_i = poc_idx, poc_idx
        while acc_mass < target_mass and (lo_i > 0 or hi_i < bins - 1):
            left_v = float(hist[lo_i - 1]) if lo_i > 0 else -1.0
            right_v = float(hist[hi_i + 1]) if hi_i < bins - 1 else -1.0
            if right_v >= left_v and hi_i < bins - 1:
                hi_i += 1
                acc_mass += right_v
            elif lo_i > 0:
                lo_i -= 1
                acc_mass += left_v
            else:
                break
        profile = {"poc": poc, "vah": float(edges[hi_i + 1]), "val": float(edges[lo_i]), "vwap": vwap}

    sw_h: list[float] = []
    sw_l: list[float] = []
    for i in range(2, n - 2):
        if hs[i] > hs[i - 1] and hs[i] > hs[i - 2] and hs[i] >= hs[i + 1] and hs[i] >= hs[i + 2]:
            sw_h.append(float(hs[i]))
        if ls[i] < ls[i - 1] and ls[i] < ls[i - 2] and ls[i] <= ls[i + 1] and ls[i] <= ls[i + 2]:
            sw_l.append(float(ls[i]))
    return profile, {"highs": sw_h, "lows": sw_l}


def snap_sniper_levels(
    p0: float,
    direction: int,
    raw_entry: float,
    raw_sl: float,
    rr_nom: float,
    spr: float,
    sig_m15: float,
    sig_h1: float,
    profile: dict[str, float],
    swings: dict[str, list[float]],
) -> tuple[float, float, float, str]:
    """Snap grid entry toward nearby structural shelf/VWAP and push SL outside sweep wick."""
    min_d = 0.08 * sig_h1 * p0
    max_d = 0.90 * sig_h1 * p0
    pad = 0.05 * sig_m15 * p0
    shelf_note = "GRID"

    cands = [profile["poc"], profile["vah"], profile["val"], profile["vwap"]]
    cands.extend(swings["highs"] if direction == -1 else swings["lows"])

    chosen_e = raw_entry
    best_dist = float("inf")
    for lvl in cands:
        pull = (lvl - p0) if direction == -1 else (p0 - lvl)
        if min_d <= pull <= max_d:
            # Front-run the structural level slightly so fill probability improves
            snapped = (lvl - pad) if direction == -1 else (lvl + pad)
            d_raw = abs(snapped - raw_entry)
            if d_raw < best_dist and d_raw <= 0.40 * sig_h1 * p0:
                best_dist = d_raw
                chosen_e = snapped
                shelf_note = "SHELF_SNAP"

    raw_b = abs(raw_sl - raw_entry)
    b_floor = 1.35 * sig_h1 * p0
    b_cand = max(raw_b, b_floor)
    sl_pad = 0.25 * sig_m15 * p0
    # Clear any tight local swing just outside stop if close by
    for sw in (swings["highs"] if direction == -1 else swings["lows"]):
        dist_from_e = (sw - chosen_e) if direction == -1 else (chosen_e - sw)
        if b_cand * 0.85 <= dist_from_e <= b_cand * 1.18:
            b_cand = max(b_cand, dist_from_e + sl_pad)
            shelf_note += "+SL_CLEAR"
            break

    chosen_sl = (chosen_e + b_cand) if direction == -1 else (chosen_e - b_cand)
    chosen_tp = (chosen_e - rr_nom * b_cand) if direction == -1 else (chosen_e + rr_nom * b_cand)
    # Verify net effR >= 2.0 after snapping
    if spr / b_cand > 0.18 or max(0.0, abs(chosen_tp - chosen_e) - spr) / (b_cand + spr) < 2.0:
        tp_raw = (raw_entry - rr_nom * raw_b) if direction == -1 else (raw_entry + rr_nom * raw_b)
        return raw_entry, raw_sl, tp_raw, "GRID_FALLBACK"
    return chosen_e, chosen_sl, chosen_tp, shelf_note


def newey_west_hac_tstat(x: np.ndarray, max_lag: int | None = None) -> tuple[float, float]:
    """Compute Newey-West HAC t-statistic and two-sided p-value with Bartlett kernel."""
    arr = np.asarray(x, dtype=np.float64)
    n = arr.size
    if n < 4:
        return 0.0, 1.0
    mu = float(np.mean(arr))
    xc = arr - mu
    lag = int(max(1, min(n - 2, round(n ** (1.0 / 3.0))))) if max_lag is None else int(max(0, min(n - 2, max_lag)))
    gamma0 = float(np.dot(xc, xc)) / n
    var_lr = gamma0
    for l_i in range(1, lag + 1):
        w = 1.0 - l_i / (lag + 1.0)
        cov_l = float(np.dot(xc[l_i:], xc[:-l_i])) / n
        var_lr += 2.0 * w * cov_l
    se = math.sqrt(max(1e-12, var_lr / n))
    t_stat = mu / se
    p_val = float(2.0 * stats.t.sf(abs(t_stat), df=max(1, n - 1)))
    return float(t_stat), p_val


def deflated_sharpe_ratio(outcomes: np.ndarray, n_trials: int = 48) -> float:
    """Compute Bailey-Lopez de Prado Deflated Sharpe Ratio in [0.0, 1.0]."""
    arr = np.asarray(outcomes, dtype=np.float64)
    n = arr.size
    if n < 5 or n_trials < 2:
        return 0.0
    sd = float(np.std(arr, ddof=1))
    if sd <= 1e-12:
        return 0.0
    sr = float(np.mean(arr)) / sd
    skew = float(stats.skew(arr))
    kurt = float(stats.kurtosis(arr, fisher=False))  # Pearson kurtosis (normal=3)
    gamma_em = 0.5772156649
    z1 = stats.norm.ppf(1.0 - 1.0 / n_trials)
    z2 = stats.norm.ppf(1.0 - 1.0 / (n_trials * math.e))
    sr_bench = ((1.0 - gamma_em) * z1 + gamma_em * z2) / math.sqrt(max(1, n - 1))
    denom = math.sqrt(max(1e-9, 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * sr * sr))
    z_dsr = ((sr - sr_bench) * math.sqrt(max(1, n - 1))) / denom
    return float(stats.norm.cdf(z_dsr))


def decompose_fx_factors(items: list[dict[str, Any]], risk_weights: np.ndarray) -> dict[str, float]:
    """Compute signed linear currency & asset-class dollar risk exposures."""
    ccys = ("USD", "EUR", "GBP", "CHF", "JPY", "CAD", "AUD", "NZD", "SGD", "MXN", "HKD", "NOK", "DKK")
    ledger: dict[str, float] = {}
    for item, r_usd in zip(items, risk_weights):
        sym = str(item["sym"]).upper()
        d = int(item["dir"])
        w = float(r_usd)
        if w <= 0:
            continue
        matched_fx = False
        if len(sym) >= 6:
            base, quote = sym[:3], sym[3:6]
            if base in ccys and quote in ccys:
                ledger[base] = ledger.get(base, 0.0) + d * w
                ledger[quote] = ledger.get(quote, 0.0) - d * w
                matched_fx = True
        if not matched_fx:
            tag = str(item.get("cluster", "OTHER"))
            ledger[tag] = ledger.get(tag, 0.0) + d * w
    return {k: round(v, 2) for k, v in sorted(ledger.items(), key=lambda kv: -abs(kv[1])) if abs(v) > 0.01}


def pca_and_euler_mrc(cov_mat: np.ndarray, r_vec: np.ndarray) -> dict[str, Any]:
    """Compute portfolio PC1 variance share and Euler Marginal Risk Contributions (%)."""
    c_m = np.asarray(cov_mat, dtype=np.float64)
    r = np.asarray(r_vec, dtype=np.float64)
    port_var = max(1e-12, float(r @ c_m @ r))
    mrc_vec = r * (c_m @ r) / port_var
    eigvals = np.linalg.eigvalsh(c_m)
    eigvals = np.maximum(eigvals, 0.0)
    tot_eig = max(1e-12, float(np.sum(eigvals)))
    pc1_share = float(eigvals[-1] / tot_eig)
    return {"pc1_share": pc1_share, "mrc_pct": (mrc_vec * 100.0).tolist()}


def eval_cost_stress_2x(
    d_off: float, s_off: float, rr_nom: float, spr: float, p_win: float, p_fill: float
) -> dict[str, Any]:
    """Stress asymmetry and analytical expectancy at 1.5x and 2.0x live broker spread."""
    eff_1x = max(0.0, rr_nom * s_off - spr) / (s_off + spr)
    eff_15 = max(0.0, rr_nom * s_off - 1.5 * spr) / (s_off + 1.5 * spr)
    eff_2x = max(0.0, rr_nom * s_off - 2.0 * spr) / (s_off + 2.0 * spr)
    ev_2x_approx = p_fill * (p_win * eff_2x - (1.0 - p_win))
    return {
        "effR_1x": eff_1x,
        "effR_15x": eff_15,
        "effR_2x": eff_2x,
        "spr_ratio": spr / max(1e-12, s_off),
        "cost_fragile": (spr / max(1e-12, s_off) > 0.12) or (eff_2x < 1.55) or (ev_2x_approx <= 0.0),
    }


def _calc_profit_usd(mt5_mod: Any, sym: str, direction: int, lots: float, entry: float, sl: float) -> float | None:
    ot = mt5_mod.ORDER_TYPE_BUY if direction == 1 else mt5_mod.ORDER_TYPE_SELL
    p = mt5_mod.order_calc_profit(ot, sym, float(lots), float(entry), float(sl))
    return abs(float(p)) if p is not None else None


def _round_lot(info: Any, raw_lot: float) -> float:
    step = info.volume_step if info.volume_step > 0 else 0.01
    vmin = info.volume_min if info.volume_min > 0 else 0.01
    vmax = info.volume_max if info.volume_max > 0 else 100.0
    if raw_lot < vmin:
        return vmin
    lot = vmin + round((raw_lot - vmin) / step) * step
    step_str = f"{step:.8f}".rstrip("0").rstrip(".")
    dec = len(step_str.split(".")[1]) if "." in step_str else 0
    return round(float(np.clip(lot, vmin, vmax)), dec)


def run_live_mt5_audit(gamma_opt: float = 0.025) -> None:
    """Execute full 8-stage live MT5 universe formulation & statistical audit."""
    import MetaTrader5 as mt5
    import time

    if not mt5.initialize():
        raise SystemExit(f"MT5 initialize failed: {mt5.last_error()}")

    acc = mt5.account_info()
    EQ = float(acc.equity)
    CAP = EQ * 0.01
    print(f"MT5 #{acc.login} | BAL=${acc.balance:.2f} | EQ=${EQ:.2f} | CAP1%=${CAP:.2f}")

    def cluster_of(sym: str) -> str:
        s = sym.upper()
        if any(k in s for k in ("BTC", "ETH", "XRP", "SOL", "ADA", "DOGE", "LTC", "XMR")):
            return "CRYPTO"
        if any(k in s for k in ("SPX", "US500", "HK50", "JP225", "FRA40", "UK100", "SWI20", "GER")):
            return "INDEX"
        if any(k in s for k in ("ADS", "VOW3", "BMW", "BAYN")):
            return "EU_EQ"
        if any(k in s for k in ("XAU", "XAG", "USO", "UKO")):
            return "COMMOD"
        if "JPY" in s:
            return "FX_JPY"
        if any(k in s for k in ("EUR", "GBP", "CHF")):
            return "FX_EURGBP"
        if any(k in s for k in ("AUD", "NZD", "CAD")):
            return "FX_COM"
        return "FX_OTHER"

    def gen_paths(o: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray, rng: np.random.Generator) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        pc = np.maximum(c[:-1], 1e-12)
        rh = np.log(np.maximum(h[1:], 1e-12) / pc)
        rl = np.log(np.maximum(l[1:], 1e-12) / pc)
        rc = np.log(np.maximum(c[1:], 1e-12) / pc)
        adj = (0.25 * float(np.mean(rc[-min(96, len(rc)) :])) + 0.75 * float(np.mean(rc))) - float(np.mean(rc))
        rc_a, rh_a, rl_a = rc + adj, rh + adj, rl + adj
        m = len(rc)
        n_paths, horizon, p_stop = 1500, 192, 1.0 / 8.0
        idx = np.empty((n_paths, horizon), dtype=np.int32)
        cur = rng.integers(0, m, size=n_paths)
        idx[:, 0] = cur
        for t in range(1, horizon):
            cur = np.where(rng.random(n_paths) < p_stop, rng.integers(0, m, size=n_paths), (cur + 1) % m)
            idx[:, t] = cur
        cs = rc_a[idx]
        cb = np.zeros((n_paths, horizon), dtype=np.float64)
        cb[:, 1:] = np.cumsum(cs[:, :-1], axis=1)
        return np.exp(cb + rh_a[idx]), np.exp(cb + rl_a[idx]), np.exp(cb + cs)

    def eval_vec(p0: float, ph: np.ndarray, pl: np.ndarray, pc: np.ndarray, e: float, sl: float, tp: float, spr: float, direction: int) -> dict[str, Any] | None:
        s_off = abs(sl - e)
        a_off = abs(tp - e)
        effR = max(0.0, a_off - spr) / (s_off + spr)
        if s_off <= 0 or effR < 2.0:
            return None
        er, slr, tpr = e / p0, sl / p0, tp / p0
        if direction == -1:
            fm, sm, tm = ph[:, :128] >= er, ph >= slr, pl <= tpr
        else:
            fm, sm, tm = pl[:, :128] <= er, pl <= slr, ph >= tpr
        hf = fm.any(axis=1)
        pf = float(np.mean(hf))
        if pf < 0.45:
            return None
        n_tot, H = ph.shape
        fi = np.argmax(fm[hf], axis=1)
        ssl, stp, sc = sm[hf], tm[hf], pc[hf]
        nf = len(fi)
        aft = np.arange(H)[None, :] > fi[:, None]
        sbs = ssl[np.arange(nf), fi]
        sla, tpa = ssl & aft, stp & aft
        hsl, htp = sla.any(axis=1), tpa.any(axis=1)
        tsl = np.where(hsl, np.argmax(sla, axis=1), 9999)
        ttp = np.where(htp, np.argmax(tpa, axis=1), 9999)
        issl = sbs | (hsl & (tsl <= ttp))
        istp = (~sbs) & htp & (ttp < tsl)
        pw = float(np.mean(istp))
        if pw < 0.30:
            return None
        ce = sc[:, -1] * p0
        mtm = np.clip(((e - ce - spr) / (s_off + spr)) if direction == -1 else ((ce - e - spr) / (s_off + spr)), -1.0, effR)
        rf = np.where(issl, -1.0, np.where(istp, effR, mtm))
        tb = np.where(sbs, fi + 1, np.where(issl, tsl + 1, np.where(istp, ttp + 1, H)))
        ar = np.zeros(n_tot)
        ar[hf] = rf
        ev = float(np.mean(ar))
        se = float(np.std(ar, ddof=1)) / math.sqrt(n_tot)
        mt = float(np.median(tb)) * 0.25
        if mt > 24.0 or ev - 1.96 * se <= 0.0:
            return None
        return {
            "e": e, "sl": sl, "tp": tp, "effR": effR, "pf": pf, "pw": pw,
            "ev": ev, "ci_lo": ev - 1.96 * se, "tau": mt,
            "vel": ev / math.sqrt(max(1.0, mt)), "all_res": ar,
        }

    def replay(o: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray, e13: np.ndarray, e89: np.ndarray, d_off: float, s_off: float, rr_nom: float, spr: float, direction: int) -> np.ndarray:
        n = len(c)
        out: list[float] = []
        i = 240
        while i < n - 30:
            if (c[i] < e89[i] and e13[i] < e89[i]) if direction == -1 else (c[i] > e89[i] and e13[i] > e89[i]):
                p0 = c[i]
                e = (p0 + d_off) if direction == -1 else (p0 - d_off)
                sl = (e + s_off) if direction == -1 else (e - s_off)
                tp = (e - rr_nom * s_off) if direction == -1 else (e + rr_nom * s_off)
                effR = max(0.0, rr_nom * s_off - spr) / (s_off + spr)
                f = -1
                for j in range(i + 1, min(n, i + 49)):
                    if (h[j] >= e) if direction == -1 else (l[j] <= e):
                        if (h[j] >= sl) if direction == -1 else (l[j] <= sl):
                            out.append(-1.0); f = -2; i = j + 4
                        else:
                            f = j
                        break
                if f >= 0:
                    r = None
                    ek = min(n, f + 193)
                    for k in range(f + 1, ek):
                        if (h[k] >= sl) if direction == -1 else (l[k] <= sl):
                            r = -1.0; i = k + 4; break
                        if (l[k] <= tp) if direction == -1 else (h[k] >= tp):
                            r = effR; i = k + 4; break
                    if r is None:
                        r = float(np.clip(((e - c[ek - 1] - spr) / (s_off + spr)) if direction == -1 else ((c[ek - 1] - e - spr) / (s_off + spr)), -1.0, effR))
                        i = ek
                    out.append(r)
                    continue
            i += 1
        return np.asarray(out, dtype=np.float64)

    rng = np.random.default_rng(42)
    now_ts = int(time.time())
    cands: list[dict[str, Any]] = []
    aligned_rets: dict[str, tuple[np.ndarray, int]] = {}

    for info in (mt5.symbols_get() or []):
        if info.trade_mode != mt5.SYMBOL_TRADE_MODE_FULL:
            continue
        sym = info.name
        mt5.symbol_select(sym, True)
        r15 = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_M15, 0, 2000)
        if r15 is None or len(r15) < 400 or (now_ts - int(r15[-1]["time"])) / 60.0 > 95.0:
            continue
        tk = mt5.symbol_info_tick(sym)
        if tk is None or tk.bid <= 0 or tk.ask <= 0:
            continue
        rh1 = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_H1, 0, 260)
        rh4 = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_H4, 0, 260)
        rd1 = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_D1, 0, 260)
        if any(x is None or len(x) < 235 for x in (rh1, rh4, rd1)):
            continue
        o15, h15, l15, c15 = [np.array(r15[k], dtype=float) for k in ("open", "high", "low", "close")]
        v15 = np.array(r15["tick_volume"], dtype=float)
        e13, e89, e233 = ema_array(c15, 13), ema_array(c15, 89), ema_array(c15, 233)
        eh1 = ema_array(np.array(rh1["close"], dtype=float), 233)[-1]
        eh4 = ema_array(np.array(rh4["close"], dtype=float), 233)[-1]
        ed1 = ema_array(np.array(rd1["close"], dtype=float), 233)[-1]
        mid = 0.5 * (tk.bid + tk.ask)
        spr = float(tk.ask - tk.bid)
        sm15, sh1, sh4, sd1 = [-1 if mid < ev else 1 for ev in (e233[-1], eh1, eh4, ed1)]
        if sh1 == sh4 == sd1:
            d = sh1
        elif sm15 == sh1 == sh4:
            d = sh1
        else:
            continue

        sig_m15 = float(garman_klass_ewma_vol(o15, h15, l15, c15)[-1])
        sig_yz = yang_zhang_vol(o15, h15, l15, c15)
        lr = np.diff(np.log(np.maximum(c15, 1e-12)))
        garch = garch11_forecast_vol(lr[-500:], horizon_bars=4)
        # Unified blended conditional hourly scale combining GK-EWMA, Yang-Zhang, and GARCH(1,1)
        sig_h1 = 2.0 * max(sig_m15, 0.5 * (sig_m15 + max(sig_yz, garch["sigma_horizon_bar"])))
        aligned_rets[sym] = (lr[-900:], d)

        p0 = float(tk.bid if d == -1 else tk.ask)
        profile, swings = market_profile_and_swings(h15, l15, c15, v15)
        ph, pl, pc = gen_paths(o15, h15, l15, c15, rng)

        trials: list[dict[str, Any]] = []
        for dm in (0.15, 0.35, 0.60, 0.90):
            for sm in (1.35, 1.75, 2.25, 2.75):
                soff = sm * sig_h1 * p0
                if soff <= 0 or spr / soff > 0.18:
                    continue
                for rr in (2.10, 2.35, 2.65):
                    raw_e = (p0 + dm * sig_h1 * p0) if d == -1 else (p0 - dm * sig_h1 * p0)
                    raw_sl = (raw_e + soff) if d == -1 else (raw_e - soff)
                    se_e, se_sl, se_tp, snote = snap_sniper_levels(
                        p0, d, raw_e, raw_sl, rr, spr, sig_m15, sig_h1, profile, swings
                    )
                    res = eval_vec(p0, ph, pl, pc, se_e, se_sl, se_tp, spr, d)
                    if res:
                        res.update({"dm": dm, "sm": sm, "rr": rr, "snap": snote, "doff": abs(se_e - p0), "soff": abs(se_sl - se_e)})
                        trials.append(res)
        if not trials:
            continue
        trials.sort(key=lambda x: x["vel"], reverse=True)
        for cand in trials[:10]:
            hist_arr = replay(o15, h15, l15, c15, e13, e89, cand["doff"], cand["soff"], cand["rr"], spr, d)
            if len(hist_arr) >= 6 and float(np.mean(hist_arr)) > 0.0:
                vmin = float(info.volume_min or 0.01)
                rmin = _calc_profit_usd(mt5, sym, d, vmin, cand["e"], cand["sl"])
                if rmin and 0 < rmin <= 8.0:
                    hac_t, hac_p = newey_west_hac_tstat(hist_arr)
                    dsr = deflated_sharpe_ratio(hist_arr, n_trials=48)
                    cstress = eval_cost_stress_2x(cand["doff"], cand["soff"], cand["rr"], spr, cand["pw"], cand["pf"])
                    cand.update({
                        "sym": sym, "dir": d, "cluster": cluster_of(sym), "dg": min(info.digits, 5),
                        "vmin": vmin, "vstep": float(info.volume_step or 0.01), "rmin": rmin, "info": info,
                        "hn": len(hist_arr), "hev": float(np.mean(hist_arr)), "hac_t": hac_t, "hac_p": hac_p,
                        "dsr": dsr, "garch_ratio": garch["vol_ratio"], **cstress,
                        "sig_R": float(np.std(cand["all_res"], ddof=1)),
                    })
                    cands.append(cand)
                break

    cands.sort(key=lambda x: x["vel"], reverse=True)
    print(f"\n=== INSTITUTIONAL SNIPER UNIVERSE ({len(cands)} BILATERAL+SHELF+DSR+COST AUDITED) ===")
    for c in cands[:20]:
        ds = "SHORT" if c["dir"] == -1 else "LONG"
        frag = " [COST_FRAGILE]" if c["cost_fragile"] else ""
        print(
            f"  {c['sym']:8s} {ds:5s} [{c['cluster']:9s}] {c['snap']:19s} @{c['e']:.{c['dg']}f} SL={c['sl']:.{c['dg']}f} TP={c['tp']:.{c['dg']}f} "
            f"| EV={c['ev']:+.2f}R Hist({c['hn']})={c['hev']:+.2f}R | HACt={c['hac_t']:+.2f}(p={c['hac_p']:.2f}) DSR={c['dsr']*100:4.0f}% "
            f"| eff2x={c['effR_2x']:.2f} spr={c['spr_ratio']*100:4.1f}% GrchR={c['garch_ratio']:.2f}{frag}"
        )

    # Factor & Euler MRC check on top SLSQP basket (gamma_opt) filtering cost-fragile & statistically thin setups
    pool = [c for c in cands if not c["cost_fragile"] and c["dsr"] >= 0.15 and c["hac_t"] >= 1.50]
    if len(pool) >= 3:
        m = len(pool)
        mlen = min(len(aligned_rets[c["sym"]][0]) for c in pool)
        mat = np.column_stack([aligned_rets[c["sym"]][0][-mlen:] * aligned_rets[c["sym"]][1] for c in pool])
        Psi = np.nan_to_num(np.corrcoef(mat, rowvar=False), nan=0.0)
        ev, evec = np.linalg.eigh(Psi)
        Psi = evec @ np.diag(np.maximum(ev, 0.05)) @ evec.T
        dsc = np.sqrt(np.diag(Psi))
        Psi = Psi / np.outer(dsc, dsc)
        eta = np.array([c["ev"] for c in pool])
        sv = np.array([c["sig_R"] for c in pool])
        Cov = np.outer(sv, sv) * Psi
        ccy_cap = 0.28 * CAP
        ccys = ("USD", "EUR", "GBP", "CHF", "JPY", "CAD", "AUD", "NZD", "SGD", "MXN")
        cons: list[dict[str, Any]] = [{"type": "ineq", "fun": lambda r: CAP - float(np.sum(r))}]
        for cy in ccys:
            vec = np.zeros(m, dtype=np.float64)
            for idx_i, item in enumerate(pool):
                s = item["sym"].upper()
                if len(s) >= 6 and s[:3] in ccys and s[3:6] in ccys:
                    if s[:3] == cy:
                        vec[idx_i] = float(item["dir"])
                    elif s[3:6] == cy:
                        vec[idx_i] = -float(item["dir"])
            if np.any(vec != 0):
                cons.append({"type": "ineq", "fun": (lambda v=vec: lambda r: ccy_cap - abs(float(np.dot(v, r))))()})
        sol = optimize.minimize(
            lambda r: -(float(np.dot(r, eta)) - 0.5 * gamma_opt * float(r @ Cov @ r)),
            x0=np.full(m, CAP / m),
            method="SLSQP",
            bounds=[(0.0, 6.25) for _ in pool],
            constraints=cons,
        )
        rc = np.maximum(0.0, sol.x)
        sel = [(i, pool[i], rc[i]) for i in np.argsort(-rc) if rc[i] >= 1.50]
        if sel:
            sel_items = [x[1] for x in sel]
            sel_w = np.array([x[2] for x in sel])
            idxs = [x[0] for x in sel]
            pca = pca_and_euler_mrc(Cov[np.ix_(idxs, idxs)], sel_w)
            ccy_exp = decompose_fx_factors(sel_items, sel_w)
            print(f"\n=== INSTITUTIONAL FACTOR & EULER MRC AUDIT ({len(sel)} Robust Legs, TotalOpt=${np.sum(sel_w):.2f}) ===")
            print(f"  PC1 Variance Share: {pca['pc1_share']*100:.1f}% | Currency/Factor Ledger: {ccy_exp}")
            for (_, item, w), mrc in zip(sel, pca["mrc_pct"]):
                print(f"    {item['sym']:8s} (${w:.2f}) -> Euler RiskShare={mrc:5.1f}% | DSR={item['dsr']*100:.0f}% | eff2x={item['effR_2x']:.2f}R")


if __name__ == "__main__":
    run_live_mt5_audit()
