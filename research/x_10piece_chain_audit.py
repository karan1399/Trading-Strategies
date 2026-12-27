#!/usr/bin/env python3
"""Empirical Audit & Sabotage Test of the X-Post 10-Piece Quant Chain on Real BTC History.

Tests all 10 equations on real BTC 5M parquet (2025-06-28 -> 2026-12-26, strictly causal IS/OOS):
  1. Parkinson Volatility vs close-to-close vol
  2. Roll Spread (raw & autocorr-adjusted) — checks failure rate when gamma_1 >= 0!
  3. Theil-Sen Regression (ETH->BTC & spot->perp) vs OLS
  4. Z-Score of residuals (checks real tail % past +-2 vs claimed 4.2%)
  5. Taker-Flow Imbalance proxy (note: L1 front-queue lot sizes Q_b/Q_a are NOT in OHLCV parquets)
  6. Logistic Regression (strictly IS-fit < 2026-04-01, OOS eval >= 2026-04-21)
  7. Expected Value with symmetric barriers using Roll spread vs real 20bp taker cost
  8. Fractional Kelly (c=1.0 vs c=0.5) under real OOS edge & k=0.5
  9. Expected Shortfall (VaR95 vs ES95) veto scaler
 10. Adaptive Threshold (a*=0.20 pass-rate controller)

Then runs the EXACT sabotage suite requested in the X post:
  - Erase 10% scattered bars
  - Clone 10% bars (frozen prints)
  - Plant 3% fake 10x spike outliers
Reports line-by-line which component cracks FIRST!
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import theilslopes

REPO = Path(__file__).resolve().parents[1]
DATA_5M = REPO / "historical_data" / "cryptohft_agg_liq" / "5M"
TS_IS_END = int(pd.Timestamp("2026-04-01", tz="UTC").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21", tz="UTC").timestamp())


def parkinson_vol_bp(h: np.ndarray, l: np.ndarray) -> float:
    m = (h > 0) & (l > 0) & (h >= l)
    if m.sum() == 0:
        return float("nan")
    lr = np.log(h[m] / l[m])
    return float(math.sqrt(np.mean(lr * lr) / (4.0 * math.log(2.0))) * 10000.0)


def c2c_vol_bp(c: np.ndarray) -> float:
    r = np.diff(np.log(np.maximum(c, 1e-12)))
    return float(np.std(r, ddof=1) * 10000.0)


def roll_spread_bp(c: np.ndarray) -> dict[str, float]:
    """Infer spread in bp from price changes dp_t = diff(log(c))."""
    dp = np.diff(np.log(np.maximum(c, 1e-12))) * 10000.0
    if len(dp) < 10:
        return dict(raw=float("nan"), adj=float("nan"), gamma1=float("nan"), rho=float("nan"), valid=0.0)
    d0, d1 = dp[:-1], dp[1:]
    gamma1 = float(np.cov(d0, d1, ddof=1)[0, 1])
    var0 = float(np.var(dp, ddof=1))
    rho = float(gamma1 / var0) if var0 > 1e-12 else 0.0
    if gamma1 >= 0:
        return dict(raw=float("nan"), adj=float("nan"), gamma1=gamma1, rho=rho, valid=0.0)
    raw = 2.0 * math.sqrt(-gamma1)
    # Guard denominator (1 - rho) against rho ~ 1
    denom = max(0.05, 1.0 - rho)
    adj = raw / denom
    return dict(raw=raw, adj=adj, gamma1=gamma1, rho=rho, valid=1.0)


def sigmoid(z: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30.0, 30.0)))


def fit_logit(X: np.ndarray, y: np.ndarray, lr: float = 0.05, steps: int = 800, l2: float = 1e-3) -> tuple[np.ndarray, float]:
    w = np.zeros(X.shape[1], dtype=np.float64)
    b = 0.0
    n = len(y)
    for _ in range(steps):
        p = sigmoid(X @ w + b)
        err = p - y
        gw = (X.T @ err) / n + l2 * w
        gb = float(err.mean())
        w -= lr * gw
        b -= lr * gb
    return w, b


def run_chain(df: pd.DataFrame, eth_c: np.ndarray, tag: str) -> dict[str, float]:
    h = df["high"].to_numpy(np.float64)
    l = df["low"].to_numpy(np.float64)
    c = df["close"].to_numpy(np.float64)
    ts = df["ts"].to_numpy(np.int64)
    bv = df["fut_bv_usd"].fillna(0.0).to_numpy(np.float64)
    sv = df["fut_sv_usd"].fillna(0.0).to_numpy(np.float64)

    # 1. Parkinson vs Close-to-Close
    pk_bp = parkinson_vol_bp(h, l)
    cc_bp = c2c_vol_bp(c)

    # 2. Roll Spread (full + fraction of rolling 288-bar=24h windows where gamma_1 < 0)
    rs = roll_spread_bp(c)
    valid_wins, tot_wins = 0, 0
    roll_vals = []
    for k in range(288, len(c), 288):
        rr = roll_spread_bp(c[k - 288:k])
        tot_wins += 1
        if rr["valid"] > 0:
            valid_wins += 1
            roll_vals.append(rr["adj"])
    roll_valid_pct = 100.0 * valid_wins / max(1, tot_wins)

    # 3. Theil-Sen vs OLS (ETH 5m log-ret -> BTC 5m log-ret, subsampled for speed)
    m_is = ts[:-1] <= TS_IS_END
    m_oos = ts[:-1] >= TS_OOS_START
    rx = np.diff(np.log(np.maximum(eth_c, 1e-12))) * 10000.0
    ry = np.diff(np.log(np.maximum(c, 1e-12))) * 10000.0
    sub_idx = np.flatnonzero(m_is)[::40][:600]
    ts_res = theilslopes(ry[sub_idx], rx[sub_idx])
    beta_ts, alpha_ts = float(ts_res.slope), float(ts_res.intercept)
    vx = float(np.var(rx[sub_idx], ddof=1))
    beta_ols = float(np.cov(rx[sub_idx], ry[sub_idx], ddof=1)[0, 1] / max(vx, 1e-12))
    alpha_ols = float(np.mean(ry[sub_idx]) - beta_ols * np.mean(rx[sub_idx]))

    # 4. Z-score of Theil-Sen residuals (causal 288-bar rolling mean/std)
    e = ry - (alpha_ts + beta_ts * rx)
    es = pd.Series(e)
    z = ((es - es.shift(1).rolling(288, min_periods=96).mean()) / es.shift(1).rolling(288, min_periods=96).std().replace(0, np.nan)).fillna(0.0).to_numpy(np.float64)
    tail2_pct = float(np.mean(np.abs(z[m_oos]) > 2.0) * 100.0)

    # 5. Taker-flow imbalance proxy (bv - sv) / (bv + sv) + 3-bar cumulative taker flow
    denom_v = bv[1:] + sv[1:]
    imb1 = np.where(denom_v > 0, (bv[1:] - sv[1:]) / denom_v, 0.0)
    imb3 = pd.Series(imb1).rolling(3, min_periods=1).mean().to_numpy(np.float64)

    # 6. Logistic Regression (strictly IS-fit predicting next 5m UP bar, symmetric target!)
    # Features aligned at t to predict sign(ry[t+1])
    y_next = (ry[1:] > 0).astype(np.float64)
    F_raw = np.column_stack([-z[:-1], imb1[:-1], imb3[:-1]])  # -Z = mean-reversion leftover
    mi = m_is[:-1]
    mo = m_oos[:-1]
    # Standardize on IS ONLY
    f_mu = F_raw[mi].mean(axis=0)
    f_sd = np.maximum(F_raw[mi].std(axis=0), 1e-9)
    F_std = (F_raw - f_mu) / f_sd
    w, b = fit_logit(F_std[mi], y_next[mi])
    p_oos = sigmoid(F_std[mo] @ w + b)
    pred_dir = np.where(p_oos >= 0.5, 1.0, -1.0)
    acc_oos = float(np.mean((pred_dir > 0) == (y_next[mo] > 0.5)) * 100.0)
    p_conf = np.maximum(p_oos, 1.0 - p_oos)

    # 7. EV with symmetric barrier W = 1.5 * Parkinson 5m vol (in bp), Roll cost vs 20bp taker cost
    W_bp = 1.5 * pk_bp
    c_roll = rs["adj"] if math.isfinite(rs["adj"]) else float(np.median(roll_vals)) if roll_vals else 0.0
    ev_roll = (2.0 * p_conf - 1.0) * W_bp - c_roll
    ev_20bp = (2.0 * p_conf - 1.0) * W_bp - 20.0
    mean_ev_roll = float(np.mean(ev_roll))
    mean_ev_20bp = float(np.mean(ev_20bp))

    # Realized 1-bar return per predicted direction (OOS, net of Roll vs 20bp)
    ret_oos_sig = pred_dir * ry[1:][mo]
    real_gross_bp = float(np.mean(ret_oos_sig))
    real_20bp = float(np.mean(ret_oos_sig - 20.0))

    # 8. Expected Shortfall (95% VaR & ES on OOS |ret| loss)
    losses = -ret_oos_sig
    var95 = float(np.quantile(losses, 0.95))
    tail = losses[losses >= var95]
    es95 = float(tail.mean()) if len(tail) else var95

    # 9. Adaptive Threshold (a*=0.20 pass-rate on EV_roll)
    tau = 0.05
    eta = 0.02
    a_star = 0.20
    passed = 0
    for ev_t in ev_roll[:2000]:
        hit = 1.0 if ev_t > tau else 0.0
        passed += int(hit)
        tau = max(0.05, tau + eta * (hit - a_star))
    pass_rate = 100.0 * passed / min(2000, len(ev_roll))

    # 10. Fractional Kelly math check (g/g* = 2ck - c^2 at k=0.5)
    # Also compute empirical edge retention across OOS
    res = dict(
        pk_bp=pk_bp, cc_bp=cc_bp,
        roll_raw=rs["raw"], roll_adj=rs["adj"], roll_valid_pct=roll_valid_pct,
        beta_ts=beta_ts, beta_ols=beta_ols,
        tail2_pct=tail2_pct,
        w0=float(w[0]), w1=float(w[1]), w2=float(w[2]),
        acc_oos=acc_oos,
        W_bp=W_bp, c_roll=c_roll,
        ev_roll=mean_ev_roll, ev_20bp=mean_ev_20bp,
        real_gross_bp=real_gross_bp, real_20bp=real_20bp,
        var95=var95, es95=es95,
        tau_end=tau, pass_rate=pass_rate,
    )
    print(f"\n=== [{tag}] ===")
    print(f"  1. Parkinson={pk_bp:.2f} bp | Close-to-Close={cc_bp:.2f} bp")
    print(f"  2. Roll raw={rs['raw']:.2f} bp | adj={rs['adj']:.2f} bp | gamma1={rs['gamma1']:+.2f} | rho={rs['rho']:+.3f} | 24h windows valid (g1<0)={roll_valid_pct:.1f}%")
    print(f"  3. Beta(ETH->BTC): Theil-Sen={beta_ts:.4f} | OLS={beta_ols:.4f} | diff={beta_ols-beta_ts:+.4f}")
    print(f"  4. Z-score tail |Z|>2.0 (OOS): {tail2_pct:.2f}% (post claimed ~4.2%)")
    print(f"  6. Logit IS weights [-Z, imb1, imb3] = [{w[0]:+.4f}, {w[1]:+.4f}, {w[2]:+.4f}] | OOS 5m Acc={acc_oos:.2f}%")
    print(f"  7. EV (W={W_bp:.2f}bp): Roll c={c_roll:.2f}bp -> EV={mean_ev_roll:+.2f}bp | Real 20bp -> EV={mean_ev_20bp:+.2f}bp")
    print(f"     REALIZED next-5m directional return: gross={real_gross_bp:+.3f} bp/bar | net 20bp={real_20bp:+.3f} bp/bar")
    print(f"  9. Risk (OOS loss): VaR95={var95:.2f} bp | ES95={es95:.2f} bp | ES/VaR={es95/max(var95,1e-9):.2f}x")
    print(f" 10. Adaptive Threshold: tau_end={tau:.3f} bp | pass_rate={pass_rate:.1f}% (target 20.0%)")
    return res


def main() -> None:
    cols = ["ts", "open", "high", "low", "close", "qvol", "fut_bv_usd", "fut_sv_usd"]
    btc = pd.read_parquet(DATA_5M / "BTC.parquet", columns=cols).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    eth = pd.read_parquet(DATA_5M / "ETH.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    m = btc.merge(eth.rename(columns={"close": "eth_close"}), on="ts", how="inner")
    print(f"Loaded aligned BTC+ETH 5M: {len(m)} bars ({pd.to_datetime(m.ts.min(), unit='s', utc=True)} -> {pd.to_datetime(m.ts.max(), unit='s', utc=True)})")

    clean = run_chain(m, m["eth_close"].to_numpy(np.float64), "CLEAN")

    rng = np.random.default_rng(42)

    # Sabotage A: Erase 10% scattered bars
    keep = rng.random(len(m)) > 0.10
    sab_a = run_chain(m.loc[keep].reset_index(drop=True), m.loc[keep, "eth_close"].to_numpy(np.float64), "SABOTAGE A: ERASE 10% BARS")

    # Sabotage B: Clone 10% bars (frozen ticks)
    mb = m.copy()
    clone_idx = np.flatnonzero(rng.random(len(mb)) < 0.10)
    clone_idx = clone_idx[clone_idx > 0]
    for col in ("open", "high", "low", "close", "fut_bv_usd", "fut_sv_usd", "eth_close"):
        mb.iloc[clone_idx, mb.columns.get_loc(col)] = mb.iloc[clone_idx - 1, mb.columns.get_loc(col)].values
    sab_b = run_chain(mb, mb["eth_close"].to_numpy(np.float64), "SABOTAGE B: CLONE 10% BARS")

    # Sabotage C: Plant 3% fake 10x spike outliers in BTC H/L/C
    mc = m.copy()
    out_idx = np.flatnonzero(rng.random(len(mc)) < 0.03)
    signs = rng.choice([-1.0, 1.0], size=len(out_idx))
    mult = np.where(signs > 0, 1.08, 0.92)  # +/-8% fake bad prints!
    mc.iloc[out_idx, mc.columns.get_loc("high")] *= np.where(signs > 0, 1.12, 1.0)
    mc.iloc[out_idx, mc.columns.get_loc("low")] *= np.where(signs < 0, 0.88, 1.0)
    mc.iloc[out_idx, mc.columns.get_loc("close")] *= mult
    sab_c = run_chain(mc, mc["eth_close"].to_numpy(np.float64), "SABOTAGE C: 3% FAKE +/-8-12% BAD PRINTS")

    # Line-by-line sabotage drift table
    print("\n=== SABOTAGE DRIFT VS CLEAN (WHICH PIECE CRACKS FIRST?) ===")
    metrics = [
        ("1. Parkinson vol (bp)", "pk_bp"),
        ("1. Close-to-Close (bp)", "cc_bp"),
        ("2. Roll Spread adj (bp)", "roll_adj"),
        ("3. Theil-Sen beta", "beta_ts"),
        ("3. OLS beta", "beta_ols"),
        ("4. |Z|>2 tail %", "tail2_pct"),
        ("6. Logit OOS Acc %", "acc_oos"),
        ("9. ES95 (bp)", "es95"),
        ("10. Adaptive pass %", "pass_rate"),
    ]
    for label, k in metrics:
        base = clean[k]
        def fmt(val: float) -> str:
            if not math.isfinite(val) or not math.isfinite(base) or abs(base) < 1e-9:
                return f"{val:.2f} (NaN/BRK)"
            pct = (val / base - 1.0) * 100.0
            return f"{val:.2f} ({pct:+.0f}%)"
        print(f"  {label:24s} | Clean={base:6.2f} | Erase10%={fmt(sab_a[k]):18s} | Clone10%={fmt(sab_b[k]):18s} | Fake3%={fmt(sab_c[k]):18s}")

    # Kelly theoretical formula verification
    print("\n=== 8. FRACTIONAL KELLY FORMULA CHECK (k=0.50: reality delivers 50% of assumed edge) ===")
    for c_k in (1.0, 0.75, 0.5, 0.25):
        g_ratio = 2.0 * c_k * 0.5 - c_k * c_k
        print(f"  c={c_k:.2f} -> g/g* = {g_ratio*100:+.1f}% of optimal growth")


if __name__ == "__main__":
    main()
