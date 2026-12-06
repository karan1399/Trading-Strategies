#!/usr/bin/env python3
"""
Full 6-Year Walk-Forward Validation of the 3-Sleeve Institutional Alpha Suite (2021-01-01 -> 2026-12-05).

Every sleeve enforces causal 1H EMA 89 & 1H EMA 233 HTF trend alignment:
  - Sleeve 1 (LQB): Liquidation Squeeze & Cascade Reclaim Continuation
  - Sleeve 2 (KRJ): Bidirectional 1H EMA 89/233 Shelf Kiss & Reject + Footprint Zero/Absorption/Imbalance
  - Sleeve 3 (OFB): 1H EMA 89/233 + 48H Donchian Orderflow Initiative Expansion Breakout

Outputs IS (2021-2024) vs OOS (2025-2026), Year-by-Year (2021..2026), Per-Asset, Cost-Stress (16bps & 24bps),
Cross-Sleeve Daily PnL Correlation, Portfolio Governance Simulation, and Bailey-Lopez de Prado Deflated Sharpe Ratio.
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
from numba import njit
from scipy import stats

from historical_data.paths import BINANCE_DIR, orderflow_tf_path

IS_2021_START = 1609459200  # 2021-01-01 00:00 UTC
IS_END_TS = 1735689600      # 2025-01-01 00:00 UTC

SYMS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT",
    "ADAUSDT", "AVAXUSDT", "LINKUSDT", "AAVEUSDT", "ZECUSDT", "XAUUSDT",
]


def ema_np(arr: np.ndarray, span: int) -> np.ndarray:
    out = np.empty(len(arr), np.float64)
    k = 2.0 / (span + 1.0)
    out[0] = arr[0]
    for i in range(1, len(arr)):
        out[i] = arr[i] * k + out[i - 1] * (1.0 - k)
    return out


def wavetrend_hist(h: np.ndarray, l: np.ndarray, c: np.ndarray) -> np.ndarray:
    ap = (h + l + c) / 3.0
    esa = ema_np(ap, 10)
    d = np.maximum(ema_np(np.abs(ap - esa), 10), 1e-12)
    ci = (ap - esa) / (0.015 * d)
    wt1 = ema_np(ci, 21)
    wt2 = pd.Series(wt1).rolling(4, min_periods=1).mean().to_numpy(np.float64)
    return wt1 - wt2


@njit(cache=True)
def sim_chandelier_detailed(sig_idx, sig_side, sl_dist_arr, chand_mult, hard_tp_r, max_hold, o, h, l, c, atr, ts, rt_cost_pct):
    n_sig = len(sig_idx)
    n_bars = len(c)
    out_entry_ts = np.empty(n_sig, np.int64)
    out_exit_ts = np.empty(n_sig, np.int64)
    out_side = np.empty(n_sig, np.int64)
    out_r = np.empty(n_sig, np.float64)
    out_keep = np.zeros(n_sig, np.int64)
    busy_until = -1

    for k in range(n_sig):
        i = sig_idx[k]
        if i + 1 >= n_bars or i <= busy_until:
            continue
        side = sig_side[k]
        entry = o[i + 1]
        risk = sl_dist_arr[k]
        if entry <= 0.0 or risk <= 0.0 or risk / entry < 0.012 or risk / entry > 0.085:
            continue
        sl = entry - side * risk
        tp = entry + side * hard_tp_r * risk
        best_px = entry
        exit_px = c[min(n_bars - 1, i + 1 + max_hold)]
        exit_bar = min(n_bars - 1, i + 1 + max_hold)

        for j in range(i + 1, min(n_bars, i + 1 + max_hold + 1)):
            hj, lj = h[j], l[j]
            if side == 1:
                if lj <= sl:
                    exit_px = sl
                    exit_bar = j
                    break
                if hj >= tp:
                    exit_px = tp
                    exit_bar = j
                    break
                if hj > best_px:
                    best_px = hj
                if chand_mult > 0.0 and atr[j] > 0:
                    c_sl = best_px - chand_mult * atr[j]
                    if c_sl > sl:
                        sl = c_sl
            else:
                if hj >= sl:
                    exit_px = sl
                    exit_bar = j
                    break
                if lj <= tp:
                    exit_px = tp
                    exit_bar = j
                    break
                if lj < best_px:
                    best_px = lj
                if chand_mult > 0.0 and atr[j] > 0:
                    c_sl = best_px + chand_mult * atr[j]
                    if c_sl < sl:
                        sl = c_sl
            if j == min(n_bars - 1, i + 1 + max_hold):
                exit_px = c[j]
                exit_bar = j
                break

        out_entry_ts[k] = ts[i + 1]
        out_exit_ts[k] = ts[exit_bar]
        out_side[k] = side
        out_r[k] = side * (exit_px - entry) / risk - (rt_cost_pct * entry) / risk
        out_keep[k] = 1
        busy_until = exit_bar

    m = out_keep == 1
    return out_entry_ts[m], out_exit_ts[m], out_side[m], out_r[m]


def newey_west_t(r: np.ndarray, lags: int = 4) -> float:
    n = len(r)
    if n < 10:
        return 0.0
    mu = float(np.mean(r))
    d = r - mu
    lrv = float(np.mean(d * d))
    for k in range(1, min(lags, n - 1) + 1):
        gk = float(np.mean(d[k:] * d[:-k]))
        lrv += 2.0 * (1.0 - k / (lags + 1.0)) * gk
    se = math.sqrt(max(lrv, 1e-12) / n)
    return mu / se if se > 0 else 0.0


def deflated_sharpe_prob(r: np.ndarray, n_trials: int = 16) -> float:
    """Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio probability."""
    n = len(r)
    if n < 30:
        return 0.0
    sr = float(np.mean(r)) / max(float(np.std(r, ddof=1)), 1e-9)
    skew = float(stats.skew(r))
    kurt = float(stats.kurtosis(r, fisher=False))
    emc = 0.5772156649
    z1 = stats.norm.ppf(1.0 - 1.0 / max(n_trials, 2))
    z2 = stats.norm.ppf(1.0 - 1.0 / (max(n_trials, 2) * math.e))
    sr0 = ((1.0 - emc) * z1 + emc * z2) / math.sqrt(n)
    denom = math.sqrt(max(1.0 - skew * sr + ((kurt - 1.0) / 4.0) * sr * sr, 1e-9))
    z = (sr - sr0) * math.sqrt(n - 1) / denom
    return float(stats.norm.cdf(z))


def summarize_df(tdf: pd.DataFrame, years: float) -> dict:
    if tdf.empty:
        return {"n": 0}
    tdf = tdf.sort_values("entry_ts")
    r = tdf["r"].to_numpy(np.float64)
    n = len(r)
    wr = float(np.mean(r > 0)) * 100.0
    avg_r = float(np.mean(r))
    gw = float(np.sum(r[r > 0]))
    gl = float(-np.sum(r[r < 0]))
    pf = gw / gl if gl > 0 else 99.0
    t_hac = newey_west_t(r, lags=4)
    p_val = float(1.0 - stats.t.cdf(t_hac, df=max(n - 1, 1)))
    eq = np.cumsum(r)
    pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    max_dd = float(np.max(pk - eq))
    sharpe = (avg_r / max(float(np.std(r, ddof=1)), 1e-9)) * math.sqrt(n / max(years, 0.25))
    dsr = deflated_sharpe_prob(r, n_trials=16)
    sym_grp = tdf.groupby("sym")["r"].agg(["count", "mean"])
    valid_syms = sym_grp[sym_grp["count"] >= 3]
    breadth = f"{int((valid_syms['mean'] > 0).sum())}/{len(valid_syms)}"
    return {
        "n": int(n),
        "wr_pct": round(wr, 2),
        "exp_r": round(avg_r, 4),
        "tot_r": round(float(np.sum(r)), 2),
        "pf": round(pf, 3),
        "sharpe": round(sharpe, 2),
        "t_hac": round(t_hac, 2),
        "p_val": round(p_val, 6),
        "dsr": round(dsr, 4),
        "max_dd_r": round(max_dd, 2),
        "breadth": breadth,
    }


def govern_portfolio(tdf: pd.DataFrame, max_conc: int = 5) -> pd.DataFrame:
    tdf = tdf.sort_values("entry_ts").reset_index(drop=True)
    active: list[tuple[int, str]] = []
    kept = []
    for row in tdf.itertuples():
        active = [a for a in active if a[0] > row.entry_ts]
        if len(active) >= max_conc or any(a[1] == row.sym for a in active):
            continue
        active.append((row.exit_ts, row.sym))
        kept.append(row._asdict())
    return pd.DataFrame(kept)


def resolve_1h_parquet(sym: str, base_dir: Path) -> Path:
    flat_1h = base_dir / "1H" / f"{sym}.parquet"
    if flat_1h.exists():
        return flat_1h
    return orderflow_tf_path(sym, "1H", base_dir=base_dir)


def run_validation(base_dir: Path) -> dict:
    all_trades: dict[int, list[dict]] = {16: [], 24: []}

    for sym in SYMS:
        pq = resolve_1h_parquet(sym, base_dir)
        if not pq.exists():
            continue
        df = pd.read_parquet(pq)
        c, h, l, o = df["c"].values, df["h"].values, df["l"].values, df["o"].values
        ts = df["ts"].values.astype(np.int64)
        e89, e233 = df["ema89"].values, df["ema233"].values
        e932 = ema_np(c, 932)
        atr = pd.Series(df["tr"].values).ewm(alpha=1 / 14, adjust=False).mean().values
        clv, dp, cvd_z = df["clv"].values, df["d_pct"].values, df["cvd_z24"].values
        zb, zt = df["zero_bot"].values, df["zero_top"].values
        abs_b, abs_s = df["cg_abs_b"].values, df["cg_abs_s"].values
        trap_b, trap_s = df["cg_trap_b"].values, df["cg_trap_s"].values
        bi, si_imb = df["buy_imb"].values, df["sell_imb"].values
        wt_h = wavetrend_hist(h, l, c)
        mid = 0.25 * (o + h + l + c)
        qv = df["v"].values * mid
        vol_ma = pd.Series(qv).rolling(24).mean().values
        don_hi = pd.Series(h).shift(1).rolling(48).max().values
        don_lo = pd.Series(l).shift(1).rolling(48).min().values

        safe_o = np.maximum(o, 1e-9)
        dn_shock = np.maximum(0.0, (o - l) / safe_o) * (qv / np.maximum(vol_ma, 1.0))
        up_shock = np.maximum(0.0, (h - o) / safe_o) * (qv / np.maximum(vol_ma, 1.0))
        cur_rk_l = pd.Series(dn_shock).rolling(240, min_periods=48).rank(pct=True).fillna(0.0).values
        cur_rk_s = pd.Series(up_shock).rolling(240, min_periods=48).rank(pct=True).fillna(0.0).values

        s1_i, s1_s, s1_sl = [], [], []
        s2_i, s2_s, s2_sl = [], [], []
        s3_i, s3_s, s3_sl = [], [], []

        for i in range(1000, len(c) - 2):
            if atr[i] <= 0 or math.isnan(vol_ma[i]) or vol_ma[i] <= 0:
                continue
            bull = c[i] > e89[i] and e89[i] > e233[i] and e233[i] > e932[i]
            bear = c[i] < e89[i] and e89[i] < e233[i] and e233[i] < e932[i]
            sl_dist = c[i] * max((atr[i] / c[i]) * 2.5, 0.014)

            if bull and wt_h[i] > 0.0 and wt_h[i - 1] <= 0.0 and clv[i] >= 0.25 and dp[i] > 1.0:
                if np.max(cur_rk_s[i - 12 : i]) >= 0.95 or np.max(cur_rk_l[i - 6 : i + 1]) >= 0.95:
                    s1_i.append(i); s1_s.append(1); s1_sl.append(sl_dist)
            elif bear and wt_h[i] < 0.0 and wt_h[i - 1] >= 0.0 and clv[i] <= -0.25 and dp[i] < -1.0:
                if np.max(cur_rk_l[i - 12 : i]) >= 0.95 or np.max(cur_rk_s[i - 6 : i + 1]) >= 0.95:
                    s1_i.append(i); s1_s.append(-1); s1_sl.append(sl_dist)

            if bull and e89[i] > e89[i - 8]:
                dwell = np.sum(c[i - 12 : i] > e233[i - 12 : i])
                kiss = min(l[i], l[i - 1]) <= e89[i] + 0.25 * atr[i] and min(l[i], l[i - 1]) >= e233[i] - 0.35 * atr[i]
                fp = zb[i] or abs_b[i] > 0 or trap_b[i] > 0 or bi[i] >= 3
                if dwell >= 11 and kiss and fp and clv[i] >= 0.35 and dp[i] > 2.0:
                    s2_i.append(i); s2_s.append(1); s2_sl.append(sl_dist)
            elif bear and e89[i] < e89[i - 8]:
                dwell = np.sum(c[i - 12 : i] < e233[i - 12 : i])
                kiss = max(h[i], h[i - 1]) >= e89[i] - 0.25 * atr[i] and max(h[i], h[i - 1]) <= e233[i] + 0.35 * atr[i]
                fp = zt[i] or abs_s[i] > 0 or trap_s[i] > 0 or si_imb[i] >= 3
                if dwell >= 11 and kiss and fp and clv[i] <= -0.35 and dp[i] < -2.0:
                    s2_i.append(i); s2_s.append(-1); s2_sl.append(sl_dist)

            if not math.isnan(don_hi[i]) and qv[i] >= 1.35 * vol_ma[i]:
                if bull and c[i] > don_hi[i] and clv[i] >= 0.45 and dp[i] > 3.0 and (cvd_z[i] > 0.5 or bi[i] >= 2):
                    s3_i.append(i); s3_s.append(1); s3_sl.append(sl_dist)
                elif bear and c[i] < don_lo[i] and clv[i] <= -0.45 and dp[i] < -3.0 and (cvd_z[i] < -0.5 or si_imb[i] >= 2):
                    s3_i.append(i); s3_s.append(-1); s3_sl.append(sl_dist)

        for bps, cost_pct in [(16, 0.0016), (24, 0.0024)]:
            for s_name, idx_l, side_l, sl_l in [
                ("LQB_Squeeze_Reclaim", s1_i, s1_s, s1_sl),
                ("KRJ_EMA89_233_Shelf", s2_i, s2_s, s2_sl),
                ("OFB_Donchian48_Orderflow", s3_i, s3_s, s3_sl),
            ]:
                if not idx_l:
                    continue
                et, xt, sd, rr = sim_chandelier_detailed(
                    np.array(idx_l, np.int64), np.array(side_l, np.int64), np.array(sl_l, np.float64),
                    5.5, 25.0, 360, o, h, l, c, atr, ts, cost_pct,
                )
                for e_t, x_t, s_d, r_v in zip(et, xt, sd, rr):
                    if e_t >= IS_2021_START:
                        all_trades[bps].append({
                            "sleeve": s_name, "sym": sym, "entry_ts": int(e_t), "exit_ts": int(x_t),
                            "side": int(s_d), "r": float(r_v),
                            "year": datetime.datetime.fromtimestamp(int(e_t), tz=datetime.timezone.utc).year,
                        })

    df16 = pd.DataFrame(all_trades[16])
    df24 = pd.DataFrame(all_trades[24])
    if df16.empty:
        return {"error": f"No 1H parquet files found under {base_dir}"}

    port16 = govern_portfolio(df16, max_conc=5)
    port24 = govern_portfolio(df24, max_conc=5)

    report: dict = {"sleeves_16bps": {}, "sleeves_24bps_stress": {}}
    for s_name in ["LQB_Squeeze_Reclaim", "KRJ_EMA89_233_Shelf", "OFB_Donchian48_Orderflow"]:
        sub16 = df16[df16["sleeve"] == s_name]
        sub24 = df24[df24["sleeve"] == s_name]
        report["sleeves_16bps"][s_name] = {
            "IS_2021_2024": summarize_df(sub16[sub16["entry_ts"] < IS_END_TS], 4.0),
            "OOS_2025_2026": summarize_df(sub16[sub16["entry_ts"] >= IS_END_TS], 1.93),
            "FULL_6Y": summarize_df(sub16, 5.93),
        }
        report["sleeves_24bps_stress"][s_name] = {
            "IS_2021_2024": summarize_df(sub24[sub24["entry_ts"] < IS_END_TS], 4.0),
            "OOS_2025_2026": summarize_df(sub24[sub24["entry_ts"] >= IS_END_TS], 1.93),
        }

    report["governed_portfolio_16bps"] = {
        "IS_2021_2024": summarize_df(port16[port16["entry_ts"] < IS_END_TS], 4.0),
        "OOS_2025_2026": summarize_df(port16[port16["entry_ts"] >= IS_END_TS], 1.93),
        "FULL_6Y": summarize_df(port16, 5.93),
        "by_year": {
            str(yr): summarize_df(port16[port16["year"] == yr], 1.0)
            for yr in sorted(port16["year"].unique())
        },
        "by_asset_OOS": {
            sym: round(float(g["r"].sum()), 2)
            for sym, g in port16[port16["entry_ts"] >= IS_END_TS].groupby("sym")
        },
    }
    report["governed_portfolio_24bps_stress"] = {
        "IS_2021_2024": summarize_df(port24[port24["entry_ts"] < IS_END_TS], 4.0),
        "OOS_2025_2026": summarize_df(port24[port24["entry_ts"] >= IS_END_TS], 1.93),
        "FULL_6Y": summarize_df(port24, 5.93),
    }

    daily_piv = df16.assign(day=df16["entry_ts"] // 86400).pivot_table(
        index="day", columns="sleeve", values="r", aggfunc="sum",
    ).fillna(0.0)
    report["sleeve_daily_correlation"] = daily_piv.corr().round(3).to_dict()
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="Validate 6-year 3-sleeve 1H EMA89/233 portfolio")
    ap.add_argument("--data-dir", type=Path, default=BINANCE_DIR, help="Root binance_footprint directory")
    args = ap.parse_args()
    print(json.dumps(run_validation(args.data_dir), indent=2))


if __name__ == "__main__":
    main()
