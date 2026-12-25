"""End-to-end quantitative study: CoinGlass Aggregated Spot Taker Buy/Sell Delta vs Liquidations & Z-Score.

Covers:
  - Part A: Data quality audit, Spearman/Pearson correlations, Lead-Lag CCF (-6..+6),
            Granger-style OLS (controlling for lagged returns & futures delta),
            Event study on Liq ModZ > 3.0 conditioned on Spot Delta,
            Scalping bps-range vs real Delta India fees (4bp maker / 10bp taker / 16bp stressed RT).
  - Part B: Multi-TF scalping & standalone sweeps (m1, m3, m5, m15, m30) across 10 majors (all trials M counted!).
  - Part C: 90d 30-crypto m30 study — (1) Spot Delta overlay filters on live Champion C Short (CHAND_3.25ATR),
            (2) New standalone Spot+Liq+Futures-Div strategies (IS/OOS, decorrelated daily basket, 2x cost, DSR, correlation to Champ C).
"""
from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from liquidation_terminal.engine import liq_z2_tracker as lz  # noqa: E402
from liquidation_terminal.engine.z2_scores import posmed_modz_log1p  # noqa: E402

DATA_DIR = REPO_ROOT / "historical_data" / "coinglass_spot_delta"
H4_DIR = REPO_ROOT / "historical_data" / "coinglass_real_90d"
OUT_JSON = DATA_DIR / "study_results.json"

TOP10 = ("BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "ADA", "AVAX", "SUI", "LINK")
TFS = ("m1", "m3", "m5", "m15", "m30")
WIN = 288
SPLIT_90D_TS = int(datetime.fromisoformat("2026-11-07T00:00:00+00:00").timestamp())
FEE_MAKER_RT = 4.0   # Delta India 0.02% x 2 verified live via /v2/products
FEE_TAKER_RT = 10.0  # Delta India 0.05% x 2 verified live via /v2/products
FEE_STRESS_RT = 16.0 # Taker + 18% GST (~11.8bp) + ~4.2bp spread/slippage


def nw_tstat(x: np.ndarray) -> float:
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 10:
        return 0.0
    m = float(x.mean())
    xc = x - m
    lb = int(max(1, min(n - 1, round(n ** (1.0 / 3.0)))))
    v = float(np.dot(xc, xc)) / n
    for lag in range(1, lb + 1):
        v += 2.0 * (1.0 - lag / (lb + 1.0)) * float(np.dot(xc[lag:], xc[:-lag])) / n
    return m / math.sqrt(v / n) if v > 1e-18 else 0.0


def deflated_sharpe(rs: np.ndarray, m_trials: int) -> float:
    """Bailey-Lopez de Prado DSR using per-trade (or daily) return array rs and total trial count M."""
    rs = np.asarray(rs, dtype=float)
    rs = rs[np.isfinite(rs)]
    n = len(rs)
    if n < 10 or m_trials < 2:
        return 0.0
    sd = float(rs.std(ddof=1))
    if sd <= 1e-12:
        return 0.0
    sr = float(rs.mean()) / sd
    skew = float(stats.skew(rs))
    kurt = float(stats.kurtosis(rs, fisher=False))
    emc = 0.5772156649
    sr0 = math.sqrt(1.0 / max(n - 1, 1)) * (
        (1.0 - emc) * float(stats.norm.ppf(1.0 - 1.0 / m_trials))
        + emc * float(stats.norm.ppf(1.0 - 1.0 / (m_trials * math.e)))
    )
    denom = math.sqrt(max(1e-12, 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * sr * sr))
    return float(stats.norm.cdf((sr - sr0) * math.sqrt(n - 1) / denom))


def rolling_z_causal(arr: np.ndarray, win: int = WIN) -> np.ndarray:
    """Strictly causal rolling z-score using prior [i-win : i]."""
    s = pd.Series(arr, dtype=float)
    mu = s.shift(1).rolling(win, min_periods=max(48, win // 4)).mean()
    sd = s.shift(1).rolling(win, min_periods=max(48, win // 4)).std(ddof=0)
    out = (s - mu) / sd.replace(0.0, np.nan)
    return out.to_numpy(dtype=float)


def compute_features(df: pd.DataFrame, tf: str) -> dict[str, Any]:
    df = df.sort_values("ts").reset_index(drop=True)
    n = len(df)
    ts = df["ts"].to_numpy(dtype=np.int64)
    o = df["open"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    qv = df["qvol"].to_numpy(dtype=float)
    s_liq = df["short_liq_usd"].to_numpy(dtype=float)
    l_liq = df["long_liq_usd"].to_numpy(dtype=float)
    sp_b = df["spot_buy_usd"].to_numpy(dtype=float)
    sp_s = df["spot_sell_usd"].to_numpy(dtype=float)
    sp_d = df["spot_delta_usd"].to_numpy(dtype=float)
    fu_b = df["fut_buy_usd"].to_numpy(dtype=float)
    fu_s = df["fut_sell_usd"].to_numpy(dtype=float)
    fu_d = df["fut_delta_usd"].to_numpy(dtype=float)

    sp_tot = sp_b + sp_s
    fu_tot = fu_b + fu_s
    sp_imb = np.where(sp_tot > 0, sp_d / np.maximum(sp_tot, 1.0), np.nan)
    fu_imb = np.where(fu_tot > 0, fu_d / np.maximum(fu_tot, 1.0), np.nan)
    sp_share = np.where((sp_tot + fu_tot) > 0, sp_tot / np.maximum(sp_tot + fu_tot, 1.0), np.nan)

    # Bar return and range in bps
    ret = np.full(n, np.nan)
    ret[1:] = np.log(np.maximum(c[1:], 1e-12) / np.maximum(c[:-1], 1e-12)) * 10000.0
    rng_bps = ((h - l) / np.maximum(c, 1e-12)) * 10000.0

    # Causal ATR14
    tr = np.empty(n, dtype=float)
    tr[0] = max(h[0] - l[0], c[0] * 0.001)
    tr[1:] = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])))
    atr = pd.Series(tr).rolling(14, min_periods=1).mean().to_numpy(dtype=float)

    # Causal rolling z-scores (strictly shift(1))
    sp_z = rolling_z_causal(sp_d, WIN)
    sp_imb_z = rolling_z_causal(sp_imb, WIN)
    fu_z = rolling_z_causal(fu_d, WIN)
    fu_imb_z = rolling_z_causal(fu_imb, WIN)
    div_sf = sp_z - fu_z

    # Exact short/long liq ModZ (prior 288 bars) - computed fast via numpy rank/log1p approximation OR exact helper
    s_mz = np.full(n, np.nan)
    l_mz = np.full(n, np.nan)
    for i in range(WIN, n):
        if s_liq[i] > 0.0:
            hs = s_liq[i - WIN:i]
            if int((hs > 0.0).sum()) >= 10:
                mv = posmed_modz_log1p(hs.tolist(), float(s_liq[i]), win=WIN)
                if mv is not None:
                    s_mz[i] = float(mv)
        if l_liq[i] > 0.0:
            hl = l_liq[i - WIN:i]
            if int((hl > 0.0).sum()) >= 10:
                mv = posmed_modz_log1p(hl.tolist(), float(l_liq[i]), win=WIN)
                if mv is not None:
                    l_mz[i] = float(mv)

    # Signed log liquidation imbalance (for correlation): log1p(short_liq) - log1p(long_liq)
    liq_signed = np.log1p(np.maximum(s_liq, 0.0)) - np.log1p(np.maximum(l_liq, 0.0))
    tot_liq = np.log1p(np.maximum(s_liq + l_liq, 0.0))
    liq_s_log = np.log1p(np.maximum(s_liq, 0.0))
    liq_l_log = np.log1p(np.maximum(l_liq, 0.0))

    # 6-bar CVD change & price change z-scores (for absorption / divergence)
    sp_d6 = pd.Series(sp_d).rolling(6, min_periods=6).sum().to_numpy(dtype=float)
    ret6 = pd.Series(ret).rolling(6, min_periods=6).sum().to_numpy(dtype=float)
    sp_d6_z = rolling_z_causal(sp_d6, WIN)
    ret6_z = rolling_z_causal(ret6, WIN)
    cvd_div6 = ret6_z - sp_d6_z  # >0 = price up faster than spot CVD (bearish absorption)

    # Day VWAP UTC 00:00 + SD
    day_arr = ts // 86400
    tp3 = (h + l + c) / 3.0
    vwap = np.full(n, np.nan)
    vw_sd = np.full(n, np.nan)
    wd, spv, sp2v, sv = -1, 0.0, 0.0, 0.0
    for i in range(n):
        d = int(day_arr[i])
        if d != wd:
            wd, spv, sp2v, sv = d, 0.0, 0.0, 0.0
        w = max(0.0, qv[i])
        spv += tp3[i] * w
        sp2v += tp3[i] * tp3[i] * w
        sv += w
        if sv > 0:
            dv = spv / sv
            vwap[i] = dv
            vw_sd[i] = math.sqrt(max(0.0, sp2v / sv - dv * dv))

    # Causal rolling volume z-score (log1p qvol) matching Champion C
    lv = np.log1p(np.maximum(qv, 0.0))
    vz = rolling_z_causal(lv, WIN)

    return {
        "tf": tf, "n": n, "ts": ts, "open": o, "high": h, "low": l, "close": c, "qvol": qv,
        "atr": atr, "ret": ret, "rng_bps": rng_bps, "vz": vz,
        "s_liq": s_liq, "l_liq": l_liq, "liq_s_log": liq_s_log, "liq_l_log": liq_l_log,
        "liq_signed": liq_signed, "tot_liq": tot_liq, "s_mz": s_mz, "l_mz": l_mz,
        "sp_b": sp_b, "sp_s": sp_s, "sp_d": sp_d, "sp_tot": sp_tot, "sp_imb": sp_imb, "sp_share": sp_share,
        "fu_d": fu_d, "fu_tot": fu_tot, "fu_imb": fu_imb,
        "sp_z": sp_z, "sp_imb_z": sp_imb_z, "fu_z": fu_z, "fu_imb_z": fu_imb_z, "div_sf": div_sf,
        "sp_d6_z": sp_d6_z, "ret6_z": ret6_z, "cvd_div6": cvd_div6,
        "vwap": vwap, "vw_sd": vw_sd,
    }


def _safe_corr(a: np.ndarray, b: np.ndarray, method: str = "spearman") -> tuple[float, int]:
    m = np.isfinite(a) & np.isfinite(b)
    n = int(m.sum())
    if n < 50:
        return float("nan"), n
    x, y = a[m], b[m]
    if np.std(x) < 1e-12 or np.std(y) < 1e-12:
        return float("nan"), n
    if method == "spearman":
        return float(stats.spearmanr(x, y).statistic), n
    return float(stats.pearsonr(x, y).statistic), n


def _ols_granger(y: np.ndarray, x: np.ndarray, ctrl: np.ndarray | None = None, lags: int = 3) -> tuple[float, float, float]:
    """Return (sum_beta_x, f_like_r2_gain, p_val) testing whether x[t-1..t-lags] predicts y[t] controlling for y lags & ctrl lags."""
    n = len(y)
    rows_y, cols = [], []
    # Build lagged matrix
    idx = np.arange(lags, n)
    Y = y[idx]
    mats = [np.ones((len(idx), 1))]
    for l in range(1, lags + 1):
        mats.append(y[idx - l].reshape(-1, 1))
    if ctrl is not None:
        for l in range(1, lags + 1):
            mats.append(ctrl[idx - l].reshape(-1, 1))
    Xr = np.hstack(mats)
    Xx = np.hstack([x[idx - l].reshape(-1, 1) for l in range(1, lags + 1)])
    Xu = np.hstack([Xr, Xx])
    mask = np.isfinite(Y) & np.all(np.isfinite(Xu), axis=1)
    if mask.sum() < 100:
        return 0.0, 0.0, 1.0
    Ym, Xrm, Xum = Y[mask], Xr[mask], Xu[mask]
    # Standardize Y and columns (except intercept) for comparable betas
    Ym = (Ym - Ym.mean()) / max(Ym.std(), 1e-12)
    Xrm[:, 1:] = (Xrm[:, 1:] - Xrm[:, 1:].mean(axis=0)) / np.maximum(Xrm[:, 1:].std(axis=0), 1e-12)
    Xum[:, 1:] = (Xum[:, 1:] - Xum[:, 1:].mean(axis=0)) / np.maximum(Xum[:, 1:].std(axis=0), 1e-12)
    br, *_ = np.linalg.lstsq(Xrm, Ym, rcond=None)
    bu, *_ = np.linalg.lstsq(Xum, Ym, rcond=None)
    rss_r = float(np.sum((Ym - Xrm @ br) ** 2))
    rss_u = float(np.sum((Ym - Xum @ bu) ** 2))
    df1 = lags
    df2 = len(Ym) - Xum.shape[1]
    if df2 <= 5 or rss_u <= 1e-12:
        return 0.0, 0.0, 1.0
    f_stat = ((rss_r - rss_u) / df1) / (rss_u / df2)
    p_val = float(1.0 - stats.f.cdf(max(0.0, f_stat), df1, df2))
    sum_beta = float(np.sum(bu[-lags:]))
    dr2 = float((rss_r - rss_u) / np.sum(Ym ** 2))
    return sum_beta, dr2, p_val


def run_part_a(panels: dict[str, dict[str, dict[str, Any]]]) -> dict[str, Any]:
    print("\n================ PART A: CORRELATION, LEAD-LAG CCF, GRANGER & EVENT STUDY ================", flush=True)
    res_a: dict[str, Any] = {"by_tf": {}, "granger_m30": {}, "event_m30": {}, "bar_range_bps": {}}

    for tf in TFS:
        syms = [s for s in TOP10 if s in panels[tf]]
        # Data summary & bar range vs Delta fees
        rngs, sp_shares, liq_pcts, ns = [], [], [], []
        contemp = {k: [] for k in (
            "spZ_vs_ret", "spZ_vs_futZ", "spZ_vs_sLiq", "spZ_vs_lLiq",
            "spZ_vs_liqSign", "spZ_vs_totLiq", "futZ_vs_ret", "futZ_vs_sLiq", "futZ_vs_lLiq",
            "spImb_vs_ret", "spImb_vs_liqSign", "divSF_vs_ret", "divSF_vs_liqSign",
        )}
        ccf_sp_liq = {lag: [] for lag in range(-6, 7)}
        ccf_sp_ret = {lag: [] for lag in range(-6, 7)}
        ccf_fu_ret = {lag: [] for lag in range(-6, 7)}
        ccf_div_ret = {lag: [] for lag in range(-6, 7)}
        ccf_smz_ret = {lag: [] for lag in range(-6, 7)}
        ccf_sp_sliq = {lag: [] for lag in range(-6, 7)}

        for s in syms:
            d = panels[tf][s]
            ns.append(d["n"])
            rngs.append(float(np.nanmedian(d["rng_bps"])))
            sp_shares.append(float(np.nanmedian(d["sp_share"]) * 100.0))
            liq_pcts.append(float(((d["s_liq"] > 0) | (d["l_liq"] > 0)).mean() * 100.0))
            for key, a, b in [
                ("spZ_vs_ret", d["sp_z"], d["ret"]),
                ("spZ_vs_futZ", d["sp_z"], d["fu_z"]),
                ("spZ_vs_sLiq", d["sp_z"], d["liq_s_log"]),
                ("spZ_vs_lLiq", d["sp_z"], d["liq_l_log"]),
                ("spZ_vs_liqSign", d["sp_z"], d["liq_signed"]),
                ("spZ_vs_totLiq", d["sp_z"], d["tot_liq"]),
                ("futZ_vs_ret", d["fu_z"], d["ret"]),
                ("futZ_vs_sLiq", d["fu_z"], d["liq_s_log"]),
                ("futZ_vs_lLiq", d["fu_z"], d["liq_l_log"]),
                ("spImb_vs_ret", d["sp_imb"], d["ret"]),
                ("spImb_vs_liqSign", d["sp_imb"], d["liq_signed"]),
                ("divSF_vs_ret", d["div_sf"], d["ret"]),
                ("divSF_vs_liqSign", d["div_sf"], d["liq_signed"]),
            ]:
                cv, _ = _safe_corr(a, b, "spearman")
                if np.isfinite(cv):
                    contemp[key].append(cv)

            # Lead-lag: corr(X[t], Y[t+lag]); lag > 0 means X LEADS Y!
            for lag in range(-6, 7):
                if lag == 0:
                    xs, ys_ls, ys_sl, ys_r = d["sp_z"], d["liq_signed"], d["liq_s_log"], d["ret"]
                    xf, xd, xm = d["fu_z"], d["div_sf"], np.nan_to_num(d["s_mz"], nan=0.0)
                elif lag > 0:
                    xs, ys_ls, ys_sl, ys_r = d["sp_z"][:-lag], d["liq_signed"][lag:], d["liq_s_log"][lag:], d["ret"][lag:]
                    xf, xd, xm = d["fu_z"][:-lag], d["div_sf"][:-lag], np.nan_to_num(d["s_mz"][:-lag], nan=0.0)
                else:
                    k = -lag
                    xs, ys_ls, ys_sl, ys_r = d["sp_z"][k:], d["liq_signed"][:-k], d["liq_s_log"][:-k], d["ret"][:-k]
                    xf, xd, xm = d["fu_z"][k:], d["div_sf"][k:], np.nan_to_num(d["s_mz"][k:], nan=0.0)
                for dct, xa, ya in [
                    (ccf_sp_liq, xs, ys_ls), (ccf_sp_sliq, xs, ys_sl),
                    (ccf_sp_ret, xs, ys_r), (ccf_fu_ret, xf, ys_r),
                    (ccf_div_ret, xd, ys_r), (ccf_smz_ret, xm, ys_r),
                ]:
                    cv, _ = _safe_corr(xa, ya, "spearman")
                    if np.isfinite(cv):
                        dct[lag].append(cv)

        med_rng = float(np.median(rngs))
        med_sh = float(np.median(sp_shares))
        med_liq_nz = float(np.median(liq_pcts))
        c_summary = {k: round(float(np.mean(v)), 4) if v else None for k, v in contemp.items()}
        res_a["bar_range_bps"][tf] = {
            "med_bars": int(np.median(ns)), "med_range_bps": round(med_rng, 2),
            "spot_vol_share_pct": round(med_sh, 2), "liq_nonzero_pct": round(med_liq_nz, 1),
            "taker_fee_pct_of_range": round(FEE_TAKER_RT / max(med_rng, 0.1) * 100.0, 1),
            "maker_fee_pct_of_range": round(FEE_MAKER_RT / max(med_rng, 0.1) * 100.0, 1),
        }
        res_a["by_tf"][tf] = {
            "contemp_spearman_mean": c_summary,
            "ccf_spZ_to_liqSigned": {str(k): round(float(np.mean(v)), 4) for k, v in ccf_sp_liq.items()},
            "ccf_spZ_to_sLiq": {str(k): round(float(np.mean(v)), 4) for k, v in ccf_sp_sliq.items()},
            "ccf_spZ_to_ret": {str(k): round(float(np.mean(v)), 4) for k, v in ccf_sp_ret.items()},
            "ccf_futZ_to_ret": {str(k): round(float(np.mean(v)), 4) for k, v in ccf_fu_ret.items()},
            "ccf_divSF_to_ret": {str(k): round(float(np.mean(v)), 4) for k, v in ccf_div_ret.items()},
            "ccf_sModZ_to_ret": {str(k): round(float(np.mean(v)), 4) for k, v in ccf_smz_ret.items()},
        }
        print(f"\n[{tf}] n~{int(np.median(ns))} | medRange={med_rng:.1f}bp (taker 10bp = {FEE_TAKER_RT/med_rng*100:.0f}% of bar!) | spotShare={med_sh:.1f}% | liqNZ={med_liq_nz:.1f}%")
        print(f"  Contemp Spearman (10 majors avg): spZ↔ret={c_summary['spZ_vs_ret']:+.3f} | futZ↔ret={c_summary['futZ_vs_ret']:+.3f} | spZ↔futZ={c_summary['spZ_vs_futZ']:+.3f} | spZ↔sLiq={c_summary['spZ_vs_sLiq']:+.3f} | spZ↔lLiq={c_summary['spZ_vs_lLiq']:+.3f} | spZ↔liqSign={c_summary['spZ_vs_liqSign']:+.3f} | divSF↔ret={c_summary['divSF_vs_ret']:+.3f}")
        lags_show = [-3, -2, -1, 0, 1, 2, 3, 6]
        print("  Lead-Lag spZ[t] → ret[t+k]     :", " ".join(f"{k:+d}:{res_a['by_tf'][tf]['ccf_spZ_to_ret'][str(k)]:+.4f}" for k in lags_show))
        print("  Lead-Lag futZ[t] → ret[t+k]    :", " ".join(f"{k:+d}:{res_a['by_tf'][tf]['ccf_futZ_to_ret'][str(k)]:+.4f}" for k in lags_show))
        print("  Lead-Lag divSF[t] → ret[t+k]   :", " ".join(f"{k:+d}:{res_a['by_tf'][tf]['ccf_divSF_to_ret'][str(k)]:+.4f}" for k in lags_show))
        print("  Lead-Lag spZ[t] → liqSign[t+k] :", " ".join(f"{k:+d}:{res_a['by_tf'][tf]['ccf_spZ_to_liqSigned'][str(k)]:+.4f}" for k in lags_show))
        print("  Lead-Lag sModZ[t] → ret[t+k]   :", " ".join(f"{k:+d}:{res_a['by_tf'][tf]['ccf_sModZ_to_ret'][str(k)]:+.4f}" for k in lags_show))

    # Granger tests on all 30 crypto m30 assets
    g_tests = [
        ("spZ->liqSigned|ctrl=futZ", "liq_signed", "sp_z", "fu_z"),
        ("futZ->liqSigned|ctrl=spZ", "liq_signed", "fu_z", "sp_z"),
        ("spZ->ret|ctrl=futZ",       "ret",        "sp_z", "fu_z"),
        ("futZ->ret|ctrl=spZ",       "ret",        "fu_z", "sp_z"),
        ("liqSigned->spZ|ctrl=ret",  "sp_z",       "liq_signed", "ret"),
        ("spZ->sLiq|ctrl=ret",       "liq_s_log",  "sp_z", "ret"),
        ("spZ->lLiq|ctrl=ret",       "liq_l_log",  "sp_z", "ret"),
    ]
    print("\n--- GRANGER CAUSALITY (30 crypto m30, 90d, lags=3) ---")
    for lbl, yk, xk, ck in g_tests:
        betas, dr2s, sig_cnt, pos_cnt = [], [], 0, 0
        for s, d in sorted(panels["m30"].items()):
            sb, dr2, pv = _ols_granger(d[yk], d[xk], d[ck], lags=3)
            betas.append(sb)
            dr2s.append(dr2)
            if pv < 0.05:
                sig_cnt += 1
            if sb > 0:
                pos_cnt += 1
        out_g = {"mean_sum_beta": round(float(np.mean(betas)), 4), "mean_dR2_pct": round(float(np.mean(dr2s) * 100.0), 4), "sig_p05": f"{sig_cnt}/{len(betas)}", "pos_beta": f"{pos_cnt}/{len(betas)}"}
        res_a["granger_m30"][lbl] = out_g
        print(f"  {lbl:28s}: sumBeta={out_g['mean_sum_beta']:+.4f} | dR2={out_g['mean_dR2_pct']:.3f}% | p<0.05={out_g['sig_p05']} | pos={out_g['pos_beta']}")

    # Event study on 30 crypto m30: when Short Liq ModZ > 3.0 (or Long Liq ModZ > 3.0), fwd returns in bps conditioned on Spot Delta!
    print("\n--- EVENT STUDY (30 crypto m30, 90d): Liq ModZ>3.0 Forward Returns (bps) by Spot Delta ---")
    ev_rows = {"short_liq": [], "long_liq": []}
    for s, d in sorted(panels["m30"].items()):
        c = d["close"]
        n = d["n"]
        for i in range(WIN, n - 32):
            for kind, mz_arr in (("short_liq", d["s_mz"]), ("long_liq", d["l_mz"])):
                if np.isfinite(mz_arr[i]) and mz_arr[i] > 3.0 and np.isfinite(d["sp_z"][i]) and np.isfinite(d["fu_z"][i]):
                    f1 = (c[i + 1] / c[i] - 1.0) * 10000.0
                    f4 = (c[i + 4] / c[i] - 1.0) * 10000.0
                    f16 = (c[i + 16] / c[i] - 1.0) * 10000.0
                    f32 = (c[i + 32] / c[i] - 1.0) * 10000.0
                    ev_rows[kind].append({
                        "sym": s, "ts": int(d["ts"][i]), "sp_z": float(d["sp_z"][i]),
                        "sp_imb": float(d["sp_imb"][i]), "fu_z": float(d["fu_z"][i]),
                        "div_sf": float(d["div_sf"][i]), "cvd_div6": float(d["cvd_div6"][i]) if np.isfinite(d["cvd_div6"][i]) else 0.0,
                        "f1": f1, "f4": f4, "f16": f16, "f32": f32,
                    })
    for kind in ("short_liq", "long_liq"):
        edf = pd.DataFrame(ev_rows[kind])
        res_a["event_m30"][kind] = {}
        print(f"  [{kind.upper()} ModZ>3.0] N={len(edf)}")
        buckets = [
            ("ALL", edf),
            ("sp_z < -0.5 (spot sell)", edf[edf["sp_z"] < -0.5]),
            ("-0.5 <= sp_z <= 0.5", edf[(edf["sp_z"] >= -0.5) & (edf["sp_z"] <= 0.5)]),
            ("sp_z > +0.5 (spot buy)", edf[edf["sp_z"] > 0.5]),
            ("sp_z > +2.0 (spot surge)", edf[edf["sp_z"] > 2.0]),
            ("sp_imb < 0", edf[edf["sp_imb"] < 0]),
            ("sp_imb > 0", edf[edf["sp_imb"] > 0]),
            ("div_sf < -1 (perp>spot)", edf[edf["div_sf"] < -1.0]),
            ("div_sf > +1 (spot>perp)", edf[edf["div_sf"] > 1.0]),
            ("cvd_div6 > 1 (bear abs)", edf[edf["cvd_div6"] > 1.0]),
            ("cvd_div6 < -1 (bull abs)", edf[edf["cvd_div6"] < -1.0]),
        ]
        for bnm, sub in buckets:
            if len(sub) < 20:
                continue
            row = {k: round(float(sub[k].mean()), 2) for k in ("f1", "f4", "f16", "f32")}
            row["n"] = int(len(sub))
            row["t16"] = round(nw_tstat(sub["f16"].to_numpy()), 2)
            row["t32"] = round(nw_tstat(sub["f32"].to_numpy()), 2)
            res_a["event_m30"][kind][bnm] = row
            print(f"    {bnm:26s} N={row['n']:5d} | f1={row['f1']:+6.1f}bp f4={row['f4']:+6.1f}bp f16(8h)={row['f16']:+6.1f}bp(t={row['t16']:+.2f}) f32(16h)={row['f32']:+6.1f}bp(t={row['t32']:+.2f})")

    return res_a


def _sim_trade(d: dict[str, Any], i: int, side: int, sl_dist: float, tp_r: float, max_hold: int, fee_rt_bps: float) -> tuple[float, int]:
    """Causal pessimistic SL-first exit simulator. side=+1 long, -1 short. Entry at close[i], exits start i+1."""
    c, h, l = d["close"], d["high"], d["low"]
    px = c[i]
    sl_px = px - side * sl_dist
    tp_px = px + side * tp_r * sl_dist
    end_i = min(d["n"] - 1, i + max_hold)
    er = None
    ei = end_i
    for j in range(i + 1, end_i + 1):
        if side == 1:
            if l[j] <= sl_px:
                er = -1.0; ei = j; break
            if h[j] >= tp_px:
                er = tp_r; ei = j; break
        else:
            if h[j] >= sl_px:
                er = -1.0; ei = j; break
            if l[j] <= tp_px:
                er = tp_r; ei = j; break
    if er is None:
        er = side * (c[end_i] - px) / sl_dist
    cost_r = (fee_rt_bps * 1e-4 * px) / sl_dist
    return float(er - cost_r), ei


def _summarize_trades(trades: list[dict[str, Any]], split_ts: int, m_trials: int) -> dict[str, Any]:
    if not trades:
        return {"n": 0, "wr": 0.0, "tot_r": 0.0, "pf": 0.0, "mdd": 0.0, "t": 0.0, "is_r": 0.0, "oos_r": 0.0, "oos_t": 0.0, "dsr": 0.0}
    trades = sorted(trades, key=lambda x: (x["ts"], x["sym"]))
    rs = np.array([x["r"] for x in trades], dtype=float)
    wins = float(rs[rs > 0].sum())
    losses = float(-rs[rs < 0].sum())
    eq = np.cumsum(rs)
    pk = np.maximum.accumulate(np.insert(eq, 0, 0.0))[1:]
    mdd = float((pk - eq).max())
    is_rs = np.array([x["r"] for x in trades if x["ts"] < split_ts], dtype=float)
    oo_rs = np.array([x["r"] for x in trades if x["ts"] >= split_ts], dtype=float)
    # De-correlated daily basket
    by_day: dict[int, float] = {}
    for x in trades:
        dy = x["ts"] // 86400
        by_day[dy] = by_day.get(dy, 0.0) + x["r"]
    oo_days = [v for k, v in sorted(by_day.items()) if k * 86400 >= split_ts]
    return {
        "n": int(len(rs)),
        "wr": round(float((rs > 0).mean() * 100.0), 1),
        "tot_r": round(float(rs.sum()), 2),
        "pf": round(wins / max(losses, 1e-9), 2),
        "mdd": round(mdd, 2),
        "rdd": round(float(rs.sum()) / max(mdd, 0.01), 2),
        "t": round(nw_tstat(rs), 2),
        "is_r": round(float(is_rs.sum()), 2) if len(is_rs) else 0.0,
        "oos_r": round(float(oo_rs.sum()), 2) if len(oo_rs) else 0.0,
        "oos_n": int(len(oo_rs)),
        "oos_t": round(nw_tstat(oo_rs), 2) if len(oo_rs) >= 10 else 0.0,
        "oos_day_t": round(nw_tstat(np.array(oo_days)), 2) if len(oo_days) >= 5 else 0.0,
        "dsr": round(deflated_sharpe(rs, m_trials), 3),
        "mean_bps": round(float(np.mean([x["bps"] for x in trades])), 2),
    }


def run_part_b(panels: dict[str, dict[str, dict[str, Any]]]) -> tuple[dict[str, Any], int]:
    print("\n================ PART B: MULTI-TF SCALPING & STANDALONE SWEEP (10 MAJORS) ================", flush=True)
    # Enumerate exact signal specs cleanly (all counted in M!)
    specs = [
        ("S1_SPOT_MOM_Z2.5",      lambda d, i: 1 if d["sp_z"][i] > 2.5 else (-1 if d["sp_z"][i] < -2.5 else 0)),
        ("S1_SPOT_MOM_Z3.0",      lambda d, i: 1 if d["sp_z"][i] > 3.0 else (-1 if d["sp_z"][i] < -3.0 else 0)),
        ("S2_SPOT_FADE_Z2.5",     lambda d, i: -1 if d["sp_z"][i] > 2.5 else (1 if d["sp_z"][i] < -2.5 else 0)),
        ("S2_SPOT_FADE_Z3.0",     lambda d, i: -1 if d["sp_z"][i] > 3.0 else (1 if d["sp_z"][i] < -3.0 else 0)),
        ("S3_LIQ_SPOT_ABSORB",    lambda d, i: -1 if (d["s_mz"][i] > 3.0 and d["sp_imb"][i] < 0) else (1 if (d["l_mz"][i] > 3.0 and d["sp_imb"][i] > 0) else 0)),
        ("S4_SPOT_FUT_DIV_1.5",   lambda d, i: -1 if (d["fu_z"][i] > 1.5 and d["sp_z"][i] < -0.5) else (1 if (d["fu_z"][i] < -1.5 and d["sp_z"][i] > 0.5) else 0)),
        ("S4_SPOT_FUT_DIV_2.0",   lambda d, i: -1 if (d["fu_z"][i] > 2.0 and d["sp_z"][i] < -0.5) else (1 if (d["fu_z"][i] < -2.0 and d["sp_z"][i] > 0.5) else 0)),
        ("S5_LIQ_CVD6_ABSORB",    lambda d, i: -1 if (d["s_mz"][i] > 3.0 and d["cvd_div6"][i] > 1.0) else (1 if (d["l_mz"][i] > 3.0 and d["cvd_div6"][i] < -1.0) else 0)),
        ("S6_LIQ_SPOT_CONT",      lambda d, i: 1 if (d["s_mz"][i] > 3.0 and d["sp_z"][i] > 1.5) else (-1 if (d["l_mz"][i] > 3.0 and d["sp_z"][i] < -1.5) else 0)),
        ("S7_LIQ_ONLY_FADE_CTL",  lambda d, i: -1 if d["s_mz"][i] > 3.0 else (1 if d["l_mz"][i] > 3.0 else 0)),
        ("S8_FUT_MOM_Z2.5_CTL",   lambda d, i: 1 if d["fu_z"][i] > 2.5 else (-1 if d["fu_z"][i] < -2.5 else 0)),
    ]
    m_b = len(TFS) * len(specs)
    res_b: dict[str, Any] = {"m_trials": m_b, "by_tf": {}}
    print(f"Total Part B trials counted: M={m_b} (5 TFs x {len(specs)} strategies; ATR SL=2.0x, TP=2.0R, hold=24 bars)")

    for tf in TFS:
        syms = [s for s in TOP10 if s in panels[tf]]
        all_ts = sorted(int(panels[tf][s]["ts"][panels[tf][s]["n"] // 2]) for s in syms)
        split_ts = int(np.median(all_ts))
        res_b["by_tf"][tf] = {}
        print(f"\n--- [{tf}] (10 majors, SL=2.0*ATR14, TP=2.0R, hold=24b, IS/OOS split={datetime.fromtimestamp(split_ts, tz=timezone.utc).strftime('%m-%d %H:%M')}) ---")
        print(f"  {'STRATEGY':22s} {'N':>4s} {'WR%':>5s} {'MKR4_R':>7s} {'PF':>5s} {'tHAC':>5s} {'OOS_R':>7s} {'TKR10_R':>7s} {'STR16_R':>7s} {'DSR':>5s} {'BPS/T':>6s}")
        for nm, fn in specs:
            tr_m, tr_t, tr_s = [], [], []
            for s in syms:
                d = panels[tf][s]
                busy = -1
                for i in range(WIN, d["n"] - 2):
                    if i <= busy:
                        continue
                    if not (np.isfinite(d["sp_z"][i]) and np.isfinite(d["fu_z"][i]) and np.isfinite(d["atr"][i]) and d["atr"][i] > 0):
                        continue
                    side = fn(d, i)
                    if side == 0:
                        continue
                    sl_dist = max(2.0 * d["atr"][i], d["close"][i] * 0.0005)
                    rm, ei = _sim_trade(d, i, side, sl_dist, 2.0, 24, FEE_MAKER_RT)
                    rt, _ = _sim_trade(d, i, side, sl_dist, 2.0, 24, FEE_TAKER_RT)
                    rs, _ = _sim_trade(d, i, side, sl_dist, 2.0, 24, FEE_STRESS_RT)
                    bps = (rm * sl_dist / d["close"][i]) * 10000.0
                    t_i = int(d["ts"][i])
                    tr_m.append({"sym": s, "ts": t_i, "r": rm, "bps": bps})
                    tr_t.append({"sym": s, "ts": t_i, "r": rt, "bps": (rt * sl_dist / d["close"][i]) * 10000.0})
                    tr_s.append({"sym": s, "ts": t_i, "r": rs, "bps": (rs * sl_dist / d["close"][i]) * 10000.0})
                    busy = ei
            sm = _summarize_trades(tr_m, split_ts, m_b)
            st = _summarize_trades(tr_t, split_ts, m_b)
            ss = _summarize_trades(tr_s, split_ts, m_b)
            res_b["by_tf"][tf][nm] = {"maker4": sm, "taker10": st, "stress16": ss}
            print(f"  {nm:22s} {sm['n']:4d} {sm['wr']:5.1f} {sm['tot_r']:7.2f} {sm['pf']:5.2f} {sm['t']:5.2f} {sm['oos_r']:7.2f} {st['tot_r']:7.2f} {ss['tot_r']:7.2f} {sm['dsr']:5.3f} {sm['mean_bps']:+6.1f}")
    return res_b, m_b


def _load_h4_ema(sym: str) -> tuple[list[int], list[float]]:
    p = H4_DIR / f"{sym}_h4.parquet"
    if not p.exists():
        return [], []
    h4 = pd.read_parquet(p).sort_values("ts").reset_index(drop=True)
    ts4 = [int(t) // 1000 if int(t) > 1_000_000_000_000 else int(t) for t in h4["ts"]]
    cl4 = [float(x) for x in h4["close"]]
    if len(cl4) < 233:
        return [], []
    k = 2.0 / 234.0
    e = sum(cl4[:233]) / 233.0
    ht, he = [], []
    for idx, cv in enumerate(cl4):
        if idx >= 233:
            e = cv * k + e * (1.0 - k)
        if idx >= 232:
            ht.append(ts4[idx] + 14400)
            he.append(float(e))
    return ht, he


def _sim_chand325(d: dict[str, Any], i: int, sd: float, side: int, fee_rt_bps: float, tp_r: float = 6.0) -> tuple[float, int]:
    """Exact live :3058 CHAND_3.25ATR exit (start 2.0R, 3.25xATR14, minStep 0.15R, floor +0.35R)."""
    h, l, c, a = d["high"], d["low"], d["close"], d["atr"]
    px = c[i]
    atr0 = a[i] if a[i] > 0 else max(h[i] - l[i], px * 0.002)
    sl_cur = px - side * sd
    tp_px = px + side * tp_r * sd
    max_r = 0.0
    best_fav = px
    end_i = min(d["n"] - 1, i + 480)
    er = None
    ei = end_i
    for j in range(i + 1, end_i + 1):
        if side == -1:
            if h[j] >= sl_cur:
                er = (px - sl_cur) / sd; ei = j; break
            if l[j] <= tp_px:
                er = tp_r; ei = j; break
            fav_r = (px - l[j]) / sd
            if fav_r > max_r:
                max_r = fav_r
            if l[j] < best_fav:
                best_fav = l[j]
            if max_r >= 2.0:
                a_j = a[j] if a[j] > 0 else atr0
                floor_sl = px - 0.35 * sd
                cand = min(best_fav + 3.25 * a_j, floor_sl)
                if cand < sl_cur and cand > c[j]:
                    cur_lck = (px - sl_cur) / sd
                    if cur_lck < 0.349 or (sl_cur - cand) / sd >= 0.15:
                        sl_cur = cand
        else:
            if l[j] <= sl_cur:
                er = (sl_cur - px) / sd; ei = j; break
            if h[j] >= tp_px:
                er = tp_r; ei = j; break
            fav_r = (h[j] - px) / sd
            if fav_r > max_r:
                max_r = fav_r
            if h[j] > best_fav:
                best_fav = h[j]
            if max_r >= 2.0:
                a_j = a[j] if a[j] > 0 else atr0
                floor_sl = px + 0.35 * sd
                cand = max(best_fav - 3.25 * a_j, floor_sl)
                if cand > sl_cur and cand < c[j]:
                    cur_lck = (sl_cur - px) / sd
                    if cur_lck < 0.349 or (cand - sl_cur) / sd >= 0.15:
                        sl_cur = cand
    if er is None:
        er = side * (c[end_i] - px) / sd
    cost_r = (fee_rt_bps * 1e-4 * px) / sd
    return float(er - cost_r), ei


def run_part_c(m30: dict[str, dict[str, Any]], m_prev: int) -> dict[str, Any]:
    print("\n================ PART C: 90D 30-CRYPTO m30 OVERLAY & NEW STRATEGY DESIGN ================", flush=True)
    # Precompute h4 EMA233, 1h EMA233, CUSUM up for all 30 crypto assets
    prep: dict[str, dict[str, Any]] = {}
    for s, d in sorted(m30.items()):
        cs = [{"time": int(d["ts"][k]), "open": float(d["open"][k]), "high": float(d["high"][k]), "low": float(d["low"][k]), "close": float(d["close"][k]), "qvol": float(d["qvol"][k])} for k in range(d["n"])]
        cus = np.asarray(lz._compute_cusum_up_series(cs), dtype=float)
        h1_e = np.array([np.nan if x is None else float(x) for x in lz._compute_1h_ema233_series(cs)], dtype=float)
        ht, he = _load_h4_ema(s)
        e4 = np.full(d["n"], np.nan)
        h4_i = -1
        for i in range(d["n"]):
            t = int(d["ts"][i])
            while h4_i + 1 < len(ht) and ht[h4_i + 1] <= t + 1800:
                h4_i += 1
            if h4_i >= 0:
                e4[i] = he[h4_i]
        prep[s] = {"cus": cus, "h1_e": h1_e, "e4": e4}

    overlays = [
        ("CC_BASE (no spot filter)",   lambda d, w_i, b_i: 1.0),
        ("CC_SPIKE_SP_IMB_NEG",        lambda d, w_i, b_i: 1.0 if (np.isfinite(d["sp_imb"][w_i]) and d["sp_imb"][w_i] < 0.0) else 0.0),
        ("CC_BOS_SP_IMB_NEG",          lambda d, w_i, b_i: 1.0 if (np.isfinite(d["sp_imb"][b_i]) and d["sp_imb"][b_i] < 0.0) else 0.0),
        ("CC_VETO_SP_SURGE_1.5",       lambda d, w_i, b_i: 0.0 if (np.isfinite(d["sp_z"][w_i]) and d["sp_z"][w_i] > 1.5) else 1.0),
        ("CC_VETO_SP_SURGE_2.0",       lambda d, w_i, b_i: 0.0 if (np.isfinite(d["sp_z"][w_i]) and d["sp_z"][w_i] > 2.0) else 1.0),
        ("CC_VETO_BOS_SP_Z1.0",        lambda d, w_i, b_i: 0.0 if (np.isfinite(d["sp_z"][b_i]) and d["sp_z"][b_i] > 1.0) else 1.0),
        ("CC_SPIKE_SP_LT_FUT",         lambda d, w_i, b_i: 1.0 if (np.isfinite(d["div_sf"][w_i]) and d["div_sf"][w_i] < 0.0) else 0.0),
        ("CC_BOS_SP_LT_FUT",           lambda d, w_i, b_i: 1.0 if (np.isfinite(d["div_sf"][b_i]) and d["div_sf"][b_i] < 0.0) else 0.0),
        ("CC_SPIKE_CVD6_DIV_POS",      lambda d, w_i, b_i: 1.0 if (np.isfinite(d["cvd_div6"][w_i]) and d["cvd_div6"][w_i] > 0.0) else 0.0),
        ("CC_SIZE_TIER_SP",            lambda d, w_i, b_i: 1.25 if (np.isfinite(d["sp_z"][b_i]) and d["sp_z"][b_i] < 0.0) else (0.5 if (np.isfinite(d["sp_z"][b_i]) and d["sp_z"][b_i] > 1.0) else 1.0)),
    ]

    # New standalone 90d m30 strategies (trend-aligned below 4H EMA233 AND both-way!)
    new_strats = [
        ("NEW1_SPOT_LIQ_DIV_SHORT_BOS",  "short_below_e4", "s_liq_sp_neg"),
        ("NEW2_SPOT_FUT_DIV_SHORT_VWAP", "short_below_e4", "sp_fut_div"),
        ("NEW3_SPOT_EXH_VWAP_SHORT",     "short_below_e4", "sp_exh_vwap"),
        ("NEW4_SPOT_FUT_DIV_BOTH_VWAP",  "both",           "sp_fut_div"),
        ("NEW5_SPOT_LIQ_ABSORB_BOTH",    "both",           "liq_sp_absorb"),
        ("NEW6_SPOT_CVD_CONT_TREND",     "trend_aligned",  "sp_cvd_cont"),
    ]
    m_total = m_prev + len(overlays) + len(new_strats)
    res_c: dict[str, Any] = {"m_trials_total": m_total, "overlays": {}, "new_strats": {}}

    print(f"Total cumulative trials across Parts B+C: M={m_total} (Split={datetime.fromtimestamp(SPLIT_90D_TS, tz=timezone.utc).strftime('%Y-%m-%d')})")
    print("\n--- 1) SPOT DELTA OVERLAY ON LIVE CHAMPION C SHORT (CHAND_3.25ATR, 30 crypto m30) ---")
    print(f"  {'OVERLAY':28s} {'N':>4s} {'WR%':>5s} {'TOT_R':>7s} {'PF':>5s} {'MDD':>6s} {'R/DD':>6s} {'tHAC':>5s} {'IS_R':>7s} {'OOS_R':>7s} {'2x_R':>7s} {'DSR':>5s}")
    base_days: dict[int, float] = {}
    for nm, f_mult in overlays:
        tr4, tr8 = [], []
        for s, d in sorted(m30.items()):
            p = prep[s]
            w = None
            busy = -1
            for i in range(WIN, d["n"]):
                px = d["close"][i]; hi = d["high"][i]; lo = d["low"][i]; e4 = p["e4"][i]
                if not np.isfinite(e4) or e4 <= 0 or px >= e4:
                    w = None; continue
                d_e4 = (px - e4) / e4
                vz = d["vz"][i]
                atr = d["atr"][i] if d["atr"][i] > 0 else max(hi - lo, px * 0.002)
                cfm = False
                if w is not None:
                    ago = i - w["idx"]
                    if ago > 12:
                        w = None
                    elif px < w["low"] and ago >= 1:
                        c_r0b = True
                        if abs(d_e4) > 0.18:
                            e1 = p["h1_e"][i]
                            c_r0b = np.isfinite(e1) and px < e1 and w["cusum"] >= 3.0
                        if np.isfinite(vz) and vz >= -0.5 and c_r0b and i > busy:
                            wt = f_mult(d, w["idx"], i)
                            if wt > 0.0:
                                sd = max(2.0 * atr, min(4.5 * atr, abs((w["high"] + 0.25 * atr) - px)))
                                r4, ei = _sim_chand325(d, i, sd, -1, FEE_MAKER_RT)
                                r8, _ = _sim_chand325(d, i, sd, -1, 8.0)
                                t_i = int(d["ts"][i])
                                tr4.append({"sym": s, "ts": t_i, "r": r4 * wt, "bps": (r4 * sd / px) * 10000.0})
                                tr8.append({"sym": s, "ts": t_i, "r": r8 * wt, "bps": (r8 * sd / px) * 10000.0})
                                busy = ei
                            cfm = True
                        w = None
                if not cfm:
                    mz = d["s_mz"][i]
                    if d["s_liq"][i] > 0 and np.isfinite(mz) and mz > 3.0 and d["vw_sd"][i] > 0 and px > d["vwap"][i] and hi >= d["vwap"][i] + 1.1 * d["vw_sd"][i] and np.isfinite(vz) and vz >= 1.0:
                        r0b_ok = True
                        if abs(d_e4) > 0.18:
                            e1 = p["h1_e"][i]
                            r0b_ok = np.isfinite(e1) and px < e1 and p["cus"][i] >= 3.0
                        if r0b_ok:
                            w = {"idx": i, "low": lo, "high": hi, "cusum": float(p["cus"][i])}
        sm4 = _summarize_trades(tr4, SPLIT_90D_TS, m_total)
        sm8 = _summarize_trades(tr8, SPLIT_90D_TS, m_total)
        res_c["overlays"][nm] = {"maker4": sm4, "cost8": sm8}
        if nm.startswith("CC_BASE"):
            for x in tr4:
                dy = x["ts"] // 86400
                base_days[dy] = base_days.get(dy, 0.0) + x["r"]
        print(f"  {nm:28s} {sm4['n']:4d} {sm4['wr']:5.1f} {sm4['tot_r']:7.2f} {sm4['pf']:5.2f} {sm4['mdd']:6.2f} {sm4['rdd']:6.2f} {sm4['t']:5.2f} {sm4['is_r']:7.2f} {sm4['oos_r']:7.2f} {sm8['tot_r']:7.2f} {sm4['dsr']:5.3f}")

    print("\n--- 2) NEW STANDALONE 90D m30 STRATEGIES (30 crypto, CHAND_3.25ATR, maker 4bp & 2x 8bp) ---")
    print(f"  {'STRATEGY':29s} {'N':>4s} {'WR%':>5s} {'TOT_R':>7s} {'PF':>5s} {'MDD':>6s} {'tHAC':>5s} {'IS_R':>7s} {'OOS_R':>7s} {'OOSdT':>5s} {'2x_R':>7s} {'DSR':>5s} {'rCC':>5s}")
    for nm, mode, kind in new_strats:
        tr4, tr8 = [], []
        for s, d in sorted(m30.items()):
            p = prep[s]
            busy = -1
            for i in range(WIN, d["n"] - 2):
                if i <= busy:
                    continue
                px = d["close"][i]; hi = d["high"][i]; lo = d["low"][i]; e4 = p["e4"][i]
                if not (np.isfinite(e4) and e4 > 0 and np.isfinite(d["sp_z"][i]) and np.isfinite(d["fu_z"][i]) and d["vw_sd"][i] > 0):
                    continue
                atr = d["atr"][i] if d["atr"][i] > 0 else max(hi - lo, px * 0.002)
                side = 0
                if kind == "s_liq_sp_neg":
                    if px < e4 and np.isfinite(d["s_mz"][i]) and d["s_mz"][i] > 3.0 and d["sp_imb"][i] < 0 and hi >= d["vwap"][i] + 1.1 * d["vw_sd"][i] and d["close"][i] < d["open"][i]:
                        side = -1
                elif kind == "sp_fut_div":
                    if (mode in ("short_below_e4", "both")) and (mode != "short_below_e4" or px < e4):
                        if d["fu_z"][i] > 1.8 and d["sp_z"][i] < -0.3 and hi >= d["vwap"][i] + 1.0 * d["vw_sd"][i]:
                            side = -1
                    if side == 0 and mode == "both":
                        if d["fu_z"][i] < -1.8 and d["sp_z"][i] > 0.3 and lo <= d["vwap"][i] - 1.0 * d["vw_sd"][i]:
                            side = 1
                elif kind == "sp_exh_vwap":
                    if px < e4 and d["sp_z"][i] > 2.5 and hi >= d["vwap"][i] + 1.5 * d["vw_sd"][i] and d["close"][i] < d["open"][i]:
                        side = -1
                elif kind == "liq_sp_absorb":
                    if np.isfinite(d["s_mz"][i]) and d["s_mz"][i] > 3.0 and d["sp_imb"][i] < 0 and hi >= d["vwap"][i] + 1.1 * d["vw_sd"][i]:
                        side = -1
                    elif np.isfinite(d["l_mz"][i]) and d["l_mz"][i] > 3.0 and d["sp_imb"][i] > 0 and lo <= d["vwap"][i] - 1.1 * d["vw_sd"][i]:
                        side = 1
                elif kind == "sp_cvd_cont":
                    if px < e4 and d["sp_z"][i] < -2.0 and d["fu_z"][i] < -1.0 and px < d["vwap"][i]:
                        side = -1
                    elif px > e4 and d["sp_z"][i] > 2.0 and d["fu_z"][i] > 1.0 and px > d["vwap"][i]:
                        side = 1
                if side == 0:
                    continue
                sd = max(2.0 * atr, min(4.5 * atr, 2.5 * atr))
                r4, ei = _sim_chand325(d, i, sd, side, FEE_MAKER_RT, tp_r=6.0 if side == -1 and mode != "both" else 3.0)
                r8, _ = _sim_chand325(d, i, sd, side, 8.0, tp_r=6.0 if side == -1 and mode != "both" else 3.0)
                t_i = int(d["ts"][i])
                tr4.append({"sym": s, "ts": t_i, "r": r4, "bps": (r4 * sd / px) * 10000.0})
                tr8.append({"sym": s, "ts": t_i, "r": r8, "bps": (r8 * sd / px) * 10000.0})
                busy = ei
        sm4 = _summarize_trades(tr4, SPLIT_90D_TS, m_total)
        sm8 = _summarize_trades(tr8, SPLIT_90D_TS, m_total)
        s_days: dict[int, float] = {}
        for x in tr4:
            dy = x["ts"] // 86400
            s_days[dy] = s_days.get(dy, 0.0) + x["r"]
        all_d = sorted(set(base_days) | set(s_days))
        r_cc = float(np.corrcoef([base_days.get(k, 0.0) for k in all_d], [s_days.get(k, 0.0) for k in all_d])[0, 1]) if len(all_d) >= 10 else 0.0
        if not np.isfinite(r_cc):
            r_cc = 0.0
        res_c["new_strats"][nm] = {"maker4": sm4, "cost8": sm8, "corr_to_champ_c_daily": round(r_cc, 3)}
        print(f"  {nm:29s} {sm4['n']:4d} {sm4['wr']:5.1f} {sm4['tot_r']:7.2f} {sm4['pf']:5.2f} {sm4['mdd']:6.2f} {sm4['t']:5.2f} {sm4['is_r']:7.2f} {sm4['oos_r']:7.2f} {sm4['oos_day_t']:+5.2f} {sm8['tot_r']:7.2f} {sm4['dsr']:5.3f} {r_cc:+5.2f}")

    return res_c


def main() -> None:
    print("Loading parquet datasets from", DATA_DIR, flush=True)
    panels: dict[str, dict[str, dict[str, Any]]] = {tf: {} for tf in TFS}
    for tf in TFS:
        for p in sorted(DATA_DIR.glob(f"*_{tf}.parquet")):
            sym = p.name.split("_")[0]
            df = pd.read_parquet(p)
            if len(df) >= 400:
                panels[tf][sym] = compute_features(df, tf)
        print(f"  Loaded {tf:3s}: {len(panels[tf]):2d} assets", flush=True)

    res_a = run_part_a(panels)
    res_b, m_b = run_part_b(panels)
    res_c = run_part_c(panels["m30"], m_b)
    out = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "delta_fees_bps_rt": {"maker": FEE_MAKER_RT, "taker": FEE_TAKER_RT, "stressed_gst_slip": FEE_STRESS_RT},
        "part_a": res_a,
        "part_b": res_b,
        "part_c": res_c,
    }
    OUT_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"\nSAVED full study JSON -> {OUT_JSON}")


if __name__ == "__main__":
    main()
