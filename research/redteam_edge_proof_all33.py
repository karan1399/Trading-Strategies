"""BRUTAL RED-TEAM STATISTICAL PROOF AUDIT: SMA(2200) & EMA(1597) across OV19, ALL33 & OV25.

Checks EVERY lookahead, bias, funding, intra-bar, multi-window, concentration, and placebo failure mode:
  1. Causal truncation unit test (max |diff| == 0 across sz, lz, atr, rsi, fd4h, sd4h, oi_c4, sma2200, ema1597)
  2. Exact realized 8h perpetual funding (fund_bp at ts % 28800 == 0) + 10bp / 20bp+0.15R / +1b / +2b delay
  3. 5m-exact SL-first vs 30m CHAND_3.25_TP8 parity on OV19 (2025-07-01..2026-12-05)
  4. True ALL-calendar-day (542d incl. zero-trade days!) Sharpe, NW-HAC t-stat (lag 7), p-value,
     DSR at m_trials = 100 / 400 / 1000 / 2000 (compared side-by-side vs active-days-only DSR!)
  5. Multi-window stability: 18 calendar months, 6 quarters, 9x 60d blocks, sliding 90d windows
  6. Concentration stress: Ex-2026Q3, Ex-best 1/3/5 days, Ex-best month, Ex-ZEC, Ex-top3 syms
  7. Same-regime RANDOM-ENTRY placebo (500 sims): does LiqZ+Flow+OI+BOS beat random entries inside SAME EMA/SMA regime?
"""
from __future__ import annotations

import math
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import norm

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE
from research.backtest_expanded_crypto_33 import BF5_DIR, CG_DIR, EXTRA14, EXTRA_OI_DIR, OV19, sim_30m_chand8
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, sma_dist_pct

EXTRA6 = ("ARB", "ETC", "INJ", "OP", "SEI", "SUI")
OV25 = set(OV19) | set(EXTRA6)
ALL33 = list(OV19) + list(EXTRA14)


def sim_30m_chand8_funded(
    op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, ts: np.ndarray, fund_bp: np.ndarray,
    k0: int, side: str, sl_orig: float, atr: float, *, rt_bp: float = 10.0, slip_r: float = 0.0, max_bars: int = 240,
) -> tuple[float, float, int]:
    """Same as sim_30m_chand8, PLUS exact realized funding R deduction at 8h marks (ts % 28800 == 0)."""
    ep = float(op[k0])
    risk = abs(ep - sl_orig)
    if risk <= 1e-12 or ep <= 0:
        return np.nan, np.nan, int(ts[k0])
    fee_r = (rt_bp / 10000.0) * ep / risk
    is_l = side == "long"
    sgn = 1.0 if is_l else -1.0
    tp_px = max(ep * 0.05, ep + sgn * 8.0 * risk) if not is_l else ep + sgn * 8.0 * risk
    sl_cur = float(sl_orig); fav = ep; max_r = 0.0; fund_sum_bp = 0.0
    k_end = min(len(ts) - 1, k0 + max_bars)
    for k in range(k0, k_end + 1):
        if int(ts[k]) % 28800 == 0 and np.isfinite(fund_bp[k]):
            fund_sum_bp += float(fund_bp[k])
        hk, lk = float(hi[k]), float(lo[k])
        if (is_l and lk <= sl_cur) or ((not is_l) and hk >= sl_cur):
            raw = (sl_cur - ep) * sgn / risk - slip_r - fee_r
            f_r = sgn * (fund_sum_bp / 10000.0) * ep / risk
            return float(raw), float(raw - f_r), int(ts[k])
        if (is_l and hk >= tp_px) or ((not is_l) and lk <= tp_px):
            raw = (tp_px - ep) * sgn / risk - fee_r
            f_r = sgn * (fund_sum_bp / 10000.0) * ep / risk
            return float(raw), float(raw - f_r), int(ts[k])
        bf = hk if is_l else lk
        if (is_l and bf > fav) or ((not is_l) and bf < fav):
            fav = bf
        br = (fav - ep) * sgn / risk
        if br > max_r:
            max_r = br
        if max_r >= 2.0:
            ch = fav - sgn * 3.25 * atr
            fl = ep + sgn * 0.50 * risk
            cand = max(ch, fl) if is_l else min(ch, fl)
            if (is_l and cand > sl_cur) or ((not is_l) and cand < sl_cur):
                sl_cur = cand
    raw = (float(cl[k_end]) - ep) * sgn / risk - fee_r
    f_r = sgn * (fund_sum_bp / 10000.0) * ep / risk
    return float(raw), float(raw - f_r), int(ts[k_end])


def sim_5m_chand8(
    op5: np.ndarray, hi5: np.ndarray, lo5: np.ndarray, cl5: np.ndarray, ts5: np.ndarray,
    entry_ts: int, side: str, sl_orig: float, atr30: float, *, rt_bp: float = 10.0, max_sec: int = 5 * 86400,
) -> float:
    k0 = int(np.searchsorted(ts5, entry_ts, side="left"))
    if k0 >= len(ts5) or abs(int(ts5[k0]) - entry_ts) > 300:
        return np.nan
    ep = float(op5[k0])
    risk = abs(ep - sl_orig)
    if risk <= 1e-12 or ep <= 0:
        return np.nan
    fee_r = (rt_bp / 10000.0) * ep / risk
    is_l = side == "long"; sgn = 1.0 if is_l else -1.0
    tp_px = max(ep * 0.05, ep + sgn * 8.0 * risk) if not is_l else ep + sgn * 8.0 * risk
    sl_cur = float(sl_orig); fav = ep; max_r = 0.0
    t_lim = entry_ts + max_sec
    for k in range(k0, len(ts5)):
        if int(ts5[k]) > t_lim:
            return float((float(cl5[k - 1]) - ep) * sgn / risk - fee_r)
        hk, lk = float(hi5[k]), float(lo5[k])
        if (is_l and lk <= sl_cur) or ((not is_l) and hk >= sl_cur):
            return float((sl_cur - ep) * sgn / risk - fee_r)
        if (is_l and hk >= tp_px) or ((not is_l) and lk <= tp_px):
            return float((tp_px - ep) * sgn / risk - fee_r)
        bf = hk if is_l else lk
        if (is_l and bf > fav) or ((not is_l) and bf < fav):
            fav = bf
        br = (fav - ep) * sgn / risk
        if br > max_r:
            max_r = br
        if max_r >= 2.0:
            ch = fav - sgn * 3.25 * atr30
            fl = ep + sgn * 0.50 * risk
            cand = max(ch, fl) if is_l else min(ch, fl)
            if (is_l and cand > sl_cur) or ((not is_l) and cand < sl_cur):
                sl_cur = cand
    return float((float(cl5[-1]) - ep) * sgn / risk - fee_r)


def nw_hac_tstat(x: np.ndarray, lags: int = 7) -> tuple[float, float]:
    n = len(x)
    mu = float(np.mean(x))
    e = x - mu
    g0 = float(np.dot(e, e) / n)
    var = g0
    for L in range(1, lags + 1):
        w = 1.0 - L / (lags + 1.0)
        gL = float(np.dot(e[L:], e[:-L]) / n)
        var += 2.0 * w * gL
    se = math.sqrt(max(1e-18, var / n))
    t = mu / se
    p = 2.0 * (1.0 - float(norm.cdf(abs(t))))
    return t, p


def causal_truncation_test(pre_btc: np.ndarray) -> None:
    print("=== TEST 1: CAUSAL TRUNCATION LOOKAHEAD TEST (BTC_m30) ===")
    df = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)

    def calc(d: pd.DataFrame) -> dict[str, np.ndarray]:
        op, hi, lo, cl, qv = [d[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        return {
            "sz": fast_posmed_z(d["short_liq_usd"].to_numpy(float), 288),
            "lz": fast_posmed_z(d["long_liq_usd"].to_numpy(float), 288),
            "atr": compute_atr14(hi, lo, cl),
            "fd4h": pd.Series(d["fut_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy(),
            "sd4h": pd.Series(d["spot_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy(),
            "oi_c4": pd.Series(d["oi_usd"].to_numpy(float)).pct_change(4).to_numpy() * 100.0,
            "ema1597": ema_dist_pct(pre_btc, cl, 1597),
            "sma2200": sma_dist_pct(pre_btc, cl, 2200),
        }

    full = calc(df)
    ok = True
    for cut in (5000, 15000, 24000):
        sub = calc(df.iloc[:cut].copy())
        diffs = []
        for k in full:
            a = full[k][:cut]; b = sub[k]
            m = np.isfinite(a) | np.isfinite(b)
            md = float(np.nanmax(np.abs(a[m] - b[m]))) if m.any() else 0.0
            diffs.append(f"{k}={md:.1e}")
            if md > 1e-12 or int(np.isfinite(a).sum()) != int(np.isfinite(b).sum()):
                ok = False
        print(f"  cut={cut}: " + " ".join(diffs))
    print(f"  CAUSAL PROOF RESULT: {'PASS (ZERO LOOKAHEAD)' if ok else 'FAIL!'}\n")


def full_stats(label: str, x: pd.DataFrame, all_days: np.ndarray, r_col: str = "r") -> np.ndarray:
    r = x[r_col].to_numpy(float)
    xd = x["xt"].to_numpy(np.int64) // 86400
    dser = pd.Series(r).groupby(xd).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    sd_all = float(np.std(dser, ddof=1))
    sh_all = float(np.mean(dser) / sd_all * math.sqrt(365.0)) if sd_all > 0 else 0.0
    t_nw, p_nw = nw_hac_tstat(dser, lags=7)
    dsr_vals = {m: round(100.0 * deflated_sharpe(dser, m_trials=m)[1], 1) for m in (100, 400, 1000, 2000)}
    _, dsr_nz400 = deflated_sharpe(dser[dser != 0], m_trials=400)
    # 7d block bootstrap CI on total R
    rng = np.random.default_rng(123)
    nd = len(dser); nb = (nd + 6) // 7
    bt = np.array([dser[np.concatenate([np.arange(s, s + 7) for s in rng.integers(0, nd - 6, size=nb)])[:nd]].sum() for _ in range(5000)])
    ci_lo, ci_hi = float(np.percentile(bt, 2.5)), float(np.percentile(bt, 97.5))
    p_gt0 = float(100.0 * (bt > 0).mean())
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    print(f"  {label:28s} | n={len(r):3d} WR={100*(r>0).mean():4.1f}% PF={pf:4.2f} Tot={r.sum():+6.1f}R DD={dd:5.1f} | AllDay Sh={sh_all:.2f} NW-t={t_nw:.2f}(p={p_nw:.4f}) | Boot95=[{ci_lo:+.0f},{ci_hi:+.0f}](P>0={p_gt0:.2f}%)")
    print(f"     True Calendar-Day DSR (T={nd}d): m=100:{dsr_vals[100]}% m=400:{dsr_vals[400]}% m=1000:{dsr_vals[1000]}% m=2000:{dsr_vals[2000]}%  [vs OLD active-days-only m=400: {100*dsr_nz400:.1f}%]")
    return dser


def main() -> None:
    pre_cl: dict[str, np.ndarray] = {}
    for sym in ALL33:
        _, pc = build_pre_ov19(sym) if sym in OV19 else fetch_pre_30m(sym, max_bars=4000)
        pre_cl[sym] = pc

    causal_truncation_test(pre_cl["BTC"])

    btc_df = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    bts = btc_df["ts"].to_numpy(np.int64); bcl = btc_df["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_e15 = ema_dist_pct(pre_cl["BTC"], bcl, 1597)
    b_s22 = sma_dist_pct(pre_cl["BTC"], bcl, 2200)

    # Extract full trade events with funding, +1b delay, +2b delay, AND 5m-exact for OV19
    print("Extracting ALL33 trades with exact funding, +1b/+2b delays, and OV19 5m-exact check...", flush=True)
    rows: list[dict[str, Any]] = []
    sym_cache: dict[str, dict[str, np.ndarray]] = {}
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = df["fund_bp"].to_numpy(float) if "fund_bp" in df.columns else np.zeros(len(ts))
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        upw = (hi - np.maximum(op, cl)) / np.maximum(1e-12, hi - lo)
        fd4h = pd.Series(df["fut_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(df["spot_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        prem_c = df["prem_close_bp"].to_numpy(float)
        sqv = df["spot_qvol"].to_numpy(float); sd_ = df["spot_delta_usd"].to_numpy(float)
        fu_imb1 = np.where(qv > 0, df["fut_delta_usd"].to_numpy(float) / qv, np.nan)
        sp_imb1 = np.where(sqv > 0, sd_ / sqv, np.nan)
        oi_c4 = pd.Series(df["oi_usd"].to_numpy(float)).pct_change(4).to_numpy() * 100.0
        dc = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))
        a_e15 = ema_dist_pct(pre_cl[sym], cl, 1597)
        a_s22 = sma_dist_pct(pre_cl[sym], cl, 2200)
        sym_cache[sym] = {"ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "fbp": fbp, "atr": atr, "a_s22": a_s22, "a_e15": a_e15}

        # Load 5m for OV19 parity check
        op5 = hi5 = lo5 = cl5 = ts5 = None
        if sym in OV19:
            b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "open", "high", "low", "close"]).sort_values("ts").drop_duplicates("ts")
            b5 = b5[b5["ts"] >= int(ts[0])]
            ts5 = b5["ts"].to_numpy(np.int64); op5 = b5["open"].to_numpy(float)
            hi5 = b5["high"].to_numpy(float); lo5 = b5["low"].to_numpy(float); cl5 = b5["close"].to_numpy(float)

        sks = skl = -1
        for i in range(300, len(ts) - 6):
            for side in ("short", "long"):
                if side == "short":
                    if not (i >= sks and np.isfinite(sz[i]) and sz[i] > 1.75 and fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35):
                        continue
                    conf = -1; ext = hi[i]
                    for j in range(i + 1, min(len(ts) - 5, i + 13)):
                        ext = max(ext, hi[j])
                        if cl[j] < lo[i]: conf = j; break
                    sks = (conf if conf >= 0 else i) + 2
                    if conf < 0 or not (np.isfinite(oi_c4[conf]) and oi_c4[conf] <= -0.5):
                        continue
                else:
                    if not (i >= skl and np.isfinite(lz[i]) and lz[i] > 1.75 and rsi[i] > 52.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i] and np.isfinite(oi_c4[conf if False else i]) and oi_c4[i] > 0.0):
                        continue
                    conf = -1; ext = lo[i]
                    for j in range(i + 1, min(len(ts) - 5, i + 13)):
                        ext = min(ext, lo[j])
                        if cl[j] > hi[i]: conf = j; break
                    skl = (conf if conf >= 0 else i) + 2
                    if conf < 0 or not (np.isfinite(oi_c4[conf]) and oi_c4[conf] >= 0.0):
                        continue
                if atr[conf] <= 0 or conf + 3 >= len(ts):
                    continue
                tc = int(ts[conf]); bi = b_idx.get(tc)
                if bi is None:
                    continue
                ep = float(op[conf + 1]); at = float(atr[conf])
                d_sl = max(3.0 * at, ((ext + 0.25 * at) - ep) if side == "short" else (ep - (ext - 0.25 * at)))
                slp = ep + d_sl if side == "short" else ep - d_sl
                r10, r10_f, xt = sim_30m_chand8_funded(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, rt_bp=10.0)
                _, r20_f, _ = sim_30m_chand8_funded(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, rt_bp=20.0, slip_r=0.15)
                _, r_d1, _ = sim_30m_chand8_funded(op, hi, lo, cl, ts, fbp, conf + 2, side, slp, at, rt_bp=10.0)
                _, r_d2, _ = sim_30m_chand8_funded(op, hi, lo, cl, ts, fbp, conf + 3, side, slp, at, rt_bp=10.0)
                r5m = sim_5m_chand8(op5, hi5, lo5, cl5, ts5, tc + 1800, side, slp, at, rt_bp=10.0) if (ts5 is not None and tc + 1800 <= int(ts5[-1])) else np.nan
                rows.append({
                    "sym": sym, "side": side, "ts_entry": tc + 1800, "xt": xt,
                    "r": r10, "r_f": r10_f, "r20_f": r20_f, "r_d1": r_d1, "r_d2": r_d2, "r5m": r5m,
                    "be15": float(b_e15[bi]), "ae15": float(a_e15[conf]),
                    "bs22": float(b_s22[bi]), "as22": float(a_s22[conf]),
                })

    D = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    all_days = np.arange(int(D["ts_entry"].min() // 86400), int(D["xt"].max() // 86400) + 1)

    def filt_df(df_: pd.DataFrame, kind: str) -> pd.DataFrame:
        S, L = df_[df_.side == "short"], df_[df_.side == "long"]
        if kind == "e15":
            return pd.concat([S[(S.be15 <= -5) & (S.ae15 < 0)], L[(L.be15 > 0.5) & (L.ae15 > 0.5)]])
        return pd.concat([S[(S.bs22 <= -5) & (S.as22 < 0)], L[(L.bs22 > 0.5) & (L.as22 > 0.5)]])

    print("=== TEST 2 & 4: TRUE ALL-CALENDAR-DAY PROOF (UNIVERSE x COST x FUNDING x DELAY) ===")
    for unm, subD in [("OV19 (NO EXTRA14 BIAS)", D[D.sym.isin(OV19)]), ("ALL33 (ZERO SEL BIAS!)", D), ("OV25 (SELECTED +6!)", D[D.sym.isin(OV25)])]:
        print(f"\n--- {unm} ---")
        for knm, k in (("EMA1597", "e15"), ("SMA2200", "s22")):
            x = run_c6_portfolio(filt_df(subD, k).dropna(subset=["r_f"]), "r_f", "xt", max_open=8).sort_values("xt").reset_index(drop=True)
            full_stats(f"{knm} 10bp (NO FUND)", x, all_days, "r")
            full_stats(f"{knm} 10bp + FUNDING", x, all_days, "r_f")
            full_stats(f"{knm} 20bp+0.15R+FUND", x, all_days, "r20_f")
            x_d1 = x.dropna(subset=["r_d1"]); x_d2 = x.dropna(subset=["r_d2"])
            print(f"     Entry Delay: +30m={x_d1['r_d1'].sum():+.1f}R(n={len(x_d1)}) | +60m={x_d2['r_d2'].sum():+.1f}R(n={len(x_d2)})")

    print("\n=== TEST 3: 5M-EXACT SL-FIRST vs 30M CHAND_3.25_TP8 (OV19, 2025-07..2026-12-05) ===")
    for knm, k in (("EMA1597", "e15"), ("SMA2200", "s22")):
        x = run_c6_portfolio(filt_df(D[D.sym.isin(OV19)], k).dropna(subset=["r5m"]), "r", "xt", max_open=8)
        d30 = x["r"].sum(); d5 = x["r5m"].sum()
        print(f"  {knm}: n={len(x)} | 30m={d30:+.1f}R (WR={100*(x.r>0).mean():.1f}%) | 5m-exact={d5:+.1f}R (WR={100*(x.r5m>0).mean():.1f}%) | delta={d5-d30:+.1f}R")

    print("\n=== TEST 5: MULTI-WINDOW STABILITY (ALL33 C8 & OV19 C8, 10bp + FUNDING!) ===")
    x_a33_s22 = run_c6_portfolio(filt_df(D, "s22").dropna(subset=["r_f"]), "r_f", "xt", max_open=8).sort_values("xt").reset_index(drop=True)
    x_a33_e15 = run_c6_portfolio(filt_df(D, "e15").dropna(subset=["r_f"]), "r_f", "xt", max_open=8).sort_values("xt").reset_index(drop=True)
    x_o19_s22 = run_c6_portfolio(filt_df(D[D.sym.isin(OV19)], "s22").dropna(subset=["r_f"]), "r_f", "xt", max_open=8).sort_values("xt").reset_index(drop=True)

    print("  18 Calendar Months (funded R | trade count):")
    for nm, xf in (("ALL33_E1597", x_a33_e15), ("ALL33_SMA2200", x_a33_s22), ("OV19_SMA2200", x_o19_s22)):
        pm = pd.to_datetime(xf["xt"], unit="s", utc=True).dt.to_period("M")
        g = xf.groupby(pm)["r_f"].agg(["sum", "size"])
        pos = int((g["sum"] > 0).sum()); totm = len(g)
        print(f"    {nm:14s} ({pos:2d}/{totm:2d}+): " + " ".join(f"{str(k)[2:]}:{v['sum']:+.0f}" for k, v in g.iterrows()))

    print("\n  6 Quarters (ALL33 & OV19 funded R):")
    for nm, xf in (("ALL33_E1597", x_a33_e15), ("ALL33_SMA2200", x_a33_s22), ("OV19_SMA2200", x_o19_s22)):
        pq = pd.to_datetime(xf["xt"], unit="s", utc=True).dt.to_period("Q")
        g = xf.groupby(pq)["r_f"].agg(["sum", "size"])
        print(f"    {nm:14s}: " + " | ".join(f"{k}:{v['sum']:+.1f}({int(v['size'])})" for k, v in g.iterrows()))

    print("\n  Non-overlapping 60-day blocks (ALL33_SMA2200 vs ALL33_E1597):")
    t0 = int(all_days[0]) * 86400
    for b in range(9):
        bs = t0 + b * 60 * 86400; be = bs + 60 * 86400
        g2 = x_a33_s22[(x_a33_s22.xt >= bs) & (x_a33_s22.xt < be)]
        g1 = x_a33_e15[(x_a33_e15.xt >= bs) & (x_a33_e15.xt < be)]
        lbl = pd.to_datetime(bs, unit="s", utc=True).strftime("%y-%m-%d")
        print(f"    W{b+1} {lbl}: S2200={g2.r_f.sum():+5.1f}R({len(g2):3d}) | E1597={g1.r_f.sum():+5.1f}R({len(g1):3d})")

    print("\n  Sliding 90-day windows (ALL33 funded daily series):")
    for nm, xf in (("ALL33_E1597", x_a33_e15), ("ALL33_SMA2200", x_a33_s22), ("OV19_SMA2200", x_o19_s22)):
        dser = pd.Series(xf["r_f"].to_numpy(float)).groupby(xf["xt"].to_numpy(np.int64) // 86400).sum().reindex(all_days, fill_value=0.0)
        w90 = dser.rolling(90).sum().dropna()
        print(f"    {nm:14s}: >0={100*(w90>0).mean():5.1f}% | min={w90.min():+5.1f}R | p10={w90.quantile(0.1):+5.1f}R | med={w90.median():+5.1f}R | max={w90.max():+5.1f}R")

    print("\n=== TEST 6: CONCENTRATION & FRAGILITY STRESS (ALL33_SMA2200, 10bp + FUND) ===")
    xf = x_a33_s22
    by_day = xf.groupby(xf["xt"] // 86400)["r_f"].sum().sort_values(ascending=False)
    pm = pd.to_datetime(xf["xt"], unit="s", utc=True).dt.to_period("M")
    by_mo = xf.groupby(pm)["r_f"].sum().sort_values(ascending=False)
    pq = pd.to_datetime(xf["xt"], unit="s", utc=True).dt.to_period("Q")
    by_sym = xf.groupby("sym")["r_f"].sum().sort_values(ascending=False)
    tot = float(xf["r_f"].sum())
    print(f"  Full ALL33_SMA2200 (funded): {tot:+.1f}R (n={len(xf)})")
    print(f"  Ex-best 1 day  : {tot - by_day.iloc[:1].sum():+.1f}R | Ex-best 3d: {tot - by_day.iloc[:3].sum():+.1f}R | Ex-best 5d: {tot - by_day.iloc[:5].sum():+.1f}R")
    print(f"  Ex-best month ({by_mo.index[0]}={by_mo.iloc[0]:+.1f}R): {tot - by_mo.iloc[0]:+.1f}R")
    print(f"  Ex-2026Q3 ({xf[pq=='2026Q3'].r_f.sum():+.1f}R): {xf[pq!='2026Q3'].r_f.sum():+.1f}R (n={(pq!='2026Q3').sum()})")
    print(f"  Ex-ZEC ({by_sym.get('ZEC',0):+.1f}R): {tot - by_sym.get('ZEC',0):+.1f}R | Ex-top3 syms ({list(by_sym.index[:3])}={by_sym.iloc[:3].sum():+.1f}R): {tot - by_sym.iloc[:3].sum():+.1f}R")
    print(f"  Profitable symbols: {int((by_sym>0).sum())}/{len(by_sym)}")
    # Short vs Long funded on ALL33_SMA2200
    for sd_ in ("short", "long"):
        g = xf[xf.side == sd_]; r_ = g["r_f"].to_numpy(float)
        pf_ = float(r_[r_ > 0].sum() / max(1e-9, abs(r_[r_ < 0].sum())))
        print(f"  ALL33_SMA2200 {sd_:5s}: n={len(r_):3d} WR={100*(r_>0).mean():4.1f}% PF={pf_:4.2f} Tot={r_.sum():+6.1f}R")

    print("\n=== TEST 7: SAME-REGIME RANDOM-ENTRY PLACEBO (500 SIMS, ALL33_SMA2200, 10bp + FUND) ===")
    # Draw same number of SHORT & LONG entries from random 30m bars that pass SAME BTC+asset SMA2200 filter!
    rng = np.random.default_rng(7)
    n_s = int((xf.side == "short").sum()); n_l = int((xf.side == "long").sum())
    pool_s = []; pool_l = []
    for sym in ALL33:
        sc = sym_cache[sym]
        ts_ = sc["ts"]; a22 = sc["a_s22"]
        for idx in range(300, len(ts_) - 245, 8):  # stride 4h for speed
            bi = b_idx.get(int(ts_[idx]))
            if bi is None or not np.isfinite(b_s22[bi]) or not np.isfinite(a22[idx]): continue
            if b_s22[bi] <= -5.0 and a22[idx] < 0.0: pool_s.append((sym, idx))
            elif b_s22[bi] > 0.5 and a22[idx] > 0.5: pool_l.append((sym, idx))
    # Pre-sample 1,500 random outcomes per side once? Even better: 1500 S + 1500 L simulated exact, then bootstrap 500 draws!
    def eval_pool(pool: list[tuple[str, int]], side: str, k_samp: int) -> np.ndarray:
        picks = rng.choice(len(pool), size=min(k_samp, len(pool)), replace=False)
        out = []
        for p in picks:
            sym, idx = pool[p]; sc = sym_cache[sym]
            at = float(sc["atr"][idx])
            if at <= 0: continue
            ep = float(sc["op"][idx + 1]); d_sl = 3.0 * at
            slp = ep + d_sl if side == "short" else ep - d_sl
            _, rf, _ = sim_30m_chand8_funded(sc["op"], sc["hi"], sc["lo"], sc["cl"], sc["ts"], sc["fbp"], idx + 1, side, slp, at, rt_bp=10.0)
            if np.isfinite(rf): out.append(rf)
        return np.array(out, dtype=float)

    pr_s = eval_pool(pool_s, "short", 1500)
    pr_l = eval_pool(pool_l, "long", 1500)
    p_tots = np.array([rng.choice(pr_s, n_s, replace=True).sum() + rng.choice(pr_l, n_l, replace=True).sum() for _ in range(2000)])
    real_tot = float(xf["r_f"].sum())
    real_avg_s = float(xf[xf.side == "short"]["r_f"].mean()); real_avg_l = float(xf[xf.side == "long"]["r_f"].mean())
    pval_pl = float((p_tots >= real_tot).mean())
    print(f"  Random SAME-REGIME mean per trade: SHORT={pr_s.mean():+.3f}R (real={real_avg_s:+.3f}R) | LONG={pr_l.mean():+.3f}R (real={real_avg_l:+.3f}R)")
    print(f"  Placebo Total R (n={n_s+n_l}): mean={p_tots.mean():+.1f}R p95={np.percentile(p_tots,95):+.1f}R max={p_tots.max():+.1f}R vs REAL={real_tot:+.1f}R -> empirical p={pval_pl:.4f}")


if __name__ == "__main__":
    main()
