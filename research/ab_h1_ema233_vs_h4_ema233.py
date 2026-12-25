"""A/B Test: Prior Closed H1 EMA233 vs H4 EMA233 Trend Gate (30m Entries Unchanged, 5m-Exact SL-First, 522d x 19 Assets).

Compares strictly causal prior-completed-bar EMA233 variants on identical 30m LiqZ>1.75 + 30m BOS entries:
  1. H4_BOTH   : BTC H4 EMA233 + Asset H4 EMA233  (baseline: C6 +145.1R, PF 1.47, MaxDD -20.1R)
  2. H1_BOTH   : BTC H1 EMA233 + Asset H1 EMA233  (same -5.0% / +0.5% thresholds)
  3. H1_SCALED : BTC H1 EMA233 + Asset H1 EMA233  (H1 thresholds matched to same quantile / shorter lookback: -2.0% / +0.25%, -2.5% / +0.25%, -3.0% / +0.5%)
  4. H1_BTC_H4A: BTC H1 EMA233 (-5/+0.5%) + Asset H4 EMA233
  5. H4_BTC_H1A: BTC H4 EMA233 (-5/+0.5%) + Asset H1 EMA233
  6. H1_BOTH_NO_PCT: Pure sign/light filter BTC_H1 < -1% / > 0% + Asset H1 < 0% / > 0%
Also outputs monotonic H1 EMA233 bucket stats (baseline SHORT & LONG) and a clean Claude-dark side-by-side PNG!
"""
from __future__ import annotations

import glob
import math
import sys
import warnings
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import pyarrow.parquet as pq

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.rea_redteam_and_spotperp_audit import day_bootstrap_ci, deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, compute_ema, fast_posmed_z, sim_5m_exit

CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
BF5_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "klines" / "5M"
ART_DIR = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d")
OUT_PNG = ART_DIR / "ab_h1_vs_h4_ema233_522d.png"

TS_VAL = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS = int(pd.Timestamp("2026-08-01T00:00:00Z").timestamp())
TS_DEC05 = int(pd.Timestamp("2026-12-05T00:00:00Z").timestamp())
PURGE = 12 * 3600


def causal_tf_ema233(ts: np.ndarray, cl: np.ndarray, tf_sec: int) -> np.ndarray:
    """Strictly causal prior-completed-bar EMA233 at timeframe tf_sec (3600=H1, 14400=H4)."""
    bk = ts // tf_sec
    g = pd.DataFrame({"bk": bk, "cl": cl}).groupby("bk", as_index=False)["cl"].last().sort_values("bk")
    emap = dict(zip(g["bk"].to_numpy(np.int64), compute_ema(g["cl"].to_numpy(float), 233)))
    return np.array([emap.get(int(b) - 1, np.nan) for b in bk], float)


def stats_line(label: str, df: pd.DataFrame, *, use_c6: bool = True) -> dict[str, Any]:
    s = run_c6_portfolio(df, "rw", "xtw", max_open=6) if use_c6 else df.copy()
    s = s.dropna(subset=["rw"]).sort_values("xtw").reset_index(drop=True)
    if len(s) < 5:
        print(f"  {label:28s} | n={len(s):3d} (sparse)")
        return {}
    r = s["rw"].to_numpy(float)
    r20 = s["rw20"].to_numpy(float)
    cum = np.cumsum(r)
    peak = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]
    max_dd = float((cum - peak).min())
    t_arr = s["xtw"].to_numpy(np.int64)
    hwm = 0.0; hwm_t = int(t_arr[0]); max_uw = 0.0
    for ti, ci in zip(t_arr, cum):
        if ci >= hwm - 1e-12: hwm = float(ci); hwm_t = int(ti)
        else: max_uw = max(max_uw, (int(ti) - hwm_t) / 86400.0)
    gw = float(r[r > 0].sum()); gl = abs(float(r[r < 0].sum()))
    pf = gw / gl if gl > 1e-9 else 99.0
    days = pd.to_datetime(t_arr, unit="s", utc=True).floor("D")
    idx_full = pd.date_range(pd.Timestamp("2025-07-01", tz="UTC"), pd.Timestamp("2026-12-04", tz="UTC"), freq="D")
    daily = pd.Series(r, index=days).groupby(level=0).sum().reindex(idx_full, fill_value=0.0)
    sr = float(daily.mean() / max(1e-9, daily.std(ddof=1)) * math.sqrt(365.0))
    cal = (float(cum[-1]) / (522.0 / 365.0)) / max(1e-6, abs(max_dd))
    # Split totals
    r_is = float(s[s.ts_entry < TS_VAL]["rw"].sum())
    r_va = float(s[(s.ts_entry >= TS_VAL + PURGE) & (s.ts_entry < TS_OOS)]["rw"].sum())
    r_oo = float(s[s.ts_entry >= TS_OOS + PURGE]["rw"].sum())
    sh_n = int((s.side == "short").sum()); lg_n = int((s.side == "long").sum())
    d_days = (s["ts_entry"].to_numpy(np.int64) // 86400)
    ci_lo, ci_hi, ex_top, _ = day_bootstrap_ci(d_days, r)
    dv = pd.Series(r).groupby(d_days).sum().to_numpy(float)
    _, dsr = deflated_sharpe(dv, m_trials=45)
    sym_p = int((s.groupby("sym")["rw"].sum() > 0).sum()); sym_t = int(s["sym"].nunique())
    print(
        f"  {label:28s} | n={len(r):4d}({sh_n:3d}S/{lg_n:3d}L) WR={100*(r>0).mean():4.1f}% PF={pf:4.2f} "
        f"tot={cum[-1]:+6.1f}R (20bp:{r20.sum():+6.1f}R) | DD={max_dd:5.1f}R UW={max_uw:5.1f}d SR={sr:4.2f} Cal={cal:4.2f} "
        f"| IS={r_is:+5.1f} VAL={r_va:+5.1f} OOS={r_oo:+5.1f} | DSR={100*dsr:4.1f}% Sym={sym_p}/{sym_t}"
    )
    return {"label": label, "df": s, "tot": float(cum[-1]), "pf": pf, "dd": max_dd, "sr": sr, "n": len(r)}


def main() -> None:
    bf5_syms = {Path(p).stem.replace("USDT", "") for p in glob.glob(str(BF5_DIR / "*.parquet"))}
    spot_syms = []
    for p in sorted(glob.glob(str(CG_DIR / "*_m30.parquet"))):
        s = Path(p).name.replace("_m30.parquet", "")
        if "spot_delta_usd" in pq.ParquetFile(p).schema.names:
            c = pd.read_parquet(p, columns=["spot_delta_usd"])["spot_delta_usd"]
            if len(c) >= 1000 and c.notna().mean() >= 0.85:
                spot_syms.append(s)
    ov19 = sorted(set(spot_syms) & bf5_syms)

    # Build BTC H4 & H1 prior-closed EMA233 distance maps
    bdf = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").reset_index(drop=True)
    bts = bdf["ts"].to_numpy(np.int64); bcl = bdf["close"].to_numpy(float)
    be_h4 = causal_tf_ema233(bts, bcl, 14400)
    be_h1 = causal_tf_ema233(bts, bcl, 3600)
    btc_h4 = {int(bts[i]): float((bcl[i] / be_h4[i] - 1.0) * 100.0) for i in range(len(bts)) if np.isfinite(be_h4[i]) and be_h4[i] > 0}
    btc_h1 = {int(bts[i]): float((bcl[i] / be_h1[i] - 1.0) * 100.0) for i in range(len(bts)) if np.isfinite(be_h1[i]) and be_h1[i] > 0}

    # Check amplitude quantiles of H4 vs H1 BTC_de233 over the 522d window
    s_h4 = pd.Series([v for t, v in btc_h4.items() if t < TS_DEC05])
    s_h1 = pd.Series([v for t, v in btc_h1.items() if t < TS_DEC05])
    print("=== BTC DISTANCE FROM EMA233 DISTRIBUTION (522D, 30m bars) ===")
    for nm, sr_v in [("H4_EMA233 (~38.8d)", s_h4), ("H1_EMA233 (~9.7d)", s_h1)]:
        qs = np.percentile(sr_v.dropna(), [5, 10, 20, 25, 50, 75, 80, 90, 95])
        print(f"  {nm:20s}: std={sr_v.std():.2f}% | p5={qs[0]:+.2f}% p10={qs[1]:+.2f}% p20={qs[2]:+.2f}% p25={qs[3]:+.2f}% p50={qs[4]:+.2f}% p75={qs[5]:+.2f}% p90={qs[7]:+.2f}% p95={qs[8]:+.2f}%")
    q_bear_h4 = float((s_h4 <= -5.0).mean())
    q_bull_h4 = float((s_h4 > 0.5).mean())
    h1_eq_bear = float(np.quantile(s_h1.dropna(), q_bear_h4))
    h1_eq_bull = float(np.quantile(s_h1.dropna(), 1.0 - q_bull_h4))
    print(f"  Quantile-matched H4(-5.0%={100*q_bear_h4:.1f}%, +0.5%={100*q_bull_h4:.1f}%) -> H1 equivalent: bear={h1_eq_bear:+.2f}%, bull={h1_eq_bull:+.2f}%\n")

    # Collect ALL candidate 30m LiqZ>1.75 + 30m BOS events passing entry-side non-trend filters (for instant zero-drift A/B!)
    sh_pool = []
    lg_pool = []
    sh_base = []
    lg_base = []

    for sym in ov19:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "open", "high", "low", "close"]).sort_values("ts").drop_duplicates("ts")
        ts5 = b5["ts"].to_numpy(np.int64)
        op5, hi5, lo5, cl5 = [b5[k].to_numpy(float) for k in ("open", "high", "low", "close")]
        idx5 = {int(ts5[k]): k for k in range(len(ts5))}

        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        fd, sd, sqv = df["fut_delta_usd"].to_numpy(float), df["spot_delta_usd"].to_numpy(float), df["spot_qvol"].to_numpy(float)
        prem_c = df["prem_close_bp"].to_numpy(float)
        oi = df["oi_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        rng = np.maximum(1e-12, hi - lo)
        upw = (hi - np.maximum(op, cl)) / rng
        e233_h4 = causal_tf_ema233(ts, cl, 14400)
        e233_h1 = causal_tf_ema233(ts, cl, 3600)
        fd4h = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(sd).rolling(8, min_periods=4).sum().to_numpy()
        fu_imb1 = np.where(qv > 0, fd / qv, np.nan)
        sp_imb1 = np.where(sqv > 0, sd / sqv, np.nan)
        oi_chg4 = pd.Series(oi).pct_change(4).to_numpy() * 100.0
        d_cl = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(d_cl > 0, d_cl, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(d_cl < 0, -d_cl, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))

        skip_s = -1; skip_l = -1
        for i in range(300, len(df) - 16):
            # SHORT 30m LiqZ>1.75 + 30m BOS
            if i >= skip_s and np.isfinite(sz[i]) and sz[i] > 1.75:
                conf = -1; hi_e = hi[i]
                for j in range(i + 1, min(len(df) - 4, i + 13)):
                    hi_e = max(hi_e, hi[j])
                    if cl[j] < lo[i]: conf = j; break
                if conf >= 0 and atr[conf] > 0:
                    ts_ent = int(ts[conf]) + 1800
                    k0 = idx5.get(ts_ent)
                    if k0 is not None and ts_ent < TS_DEC05 and k0 < len(ts5) - 10:
                        ep = float(op5[k0]); at = float(atr[conf])
                        t_c = int(ts[conf])
                        bh4 = btc_h4.get(t_c, np.nan); bh1 = btc_h1.get(t_c, np.nan)
                        ah4 = ((ep / e233_h4[conf] - 1.0) * 100.0) if (np.isfinite(e233_h4[conf]) and e233_h4[conf] > 0) else np.nan
                        ah1 = ((ep / e233_h1[conf] - 1.0) * 100.0) if (np.isfinite(e233_h1[conf]) and e233_h1[conf] > 0) else np.nan
                        d3 = max(3.0 * at, (hi_e + 0.25 * at) - ep)
                        rw, xtw, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", ep + d3, mode="USER_TRAIL")
                        rw20, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", ep + d3, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                        sh_base.append({"bh1": bh1, "bh4": bh4, "rw": rw})
                        if fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35:
                            sh_pool.append({"sym": sym, "side": "short", "ts_entry": ts_ent, "xtw": xtw, "rw": rw, "rw20": rw20,
                                            "bh4": bh4, "bh1": bh1, "ah4": ah4, "ah1": ah1})
                    skip_s = conf + 2

            # LONG 30m LiqZ>1.75 + 30m BOS (no pre-trend filter so H1 & H4 both tested cleanly!)
            if i >= skip_l and np.isfinite(lz[i]) and lz[i] > 1.75:
                conf = -1; lo_e = lo[i]
                for j in range(i + 1, min(len(df) - 4, i + 13)):
                    lo_e = min(lo_e, lo[j])
                    if cl[j] > hi[i]: conf = j; break
                if conf >= 0 and atr[conf] > 0:
                    ts_ent = int(ts[conf]) + 1800
                    k0 = idx5.get(ts_ent)
                    if k0 is not None and ts_ent < TS_DEC05 and k0 < len(ts5) - 10:
                        ep = float(op5[k0]); at = float(atr[conf])
                        t_c = int(ts[conf])
                        bh4 = btc_h4.get(t_c, np.nan); bh1 = btc_h1.get(t_c, np.nan)
                        ah4 = ((ep / e233_h4[conf] - 1.0) * 100.0) if (np.isfinite(e233_h4[conf]) and e233_h4[conf] > 0) else np.nan
                        ah1 = ((ep / e233_h1[conf] - 1.0) * 100.0) if (np.isfinite(e233_h1[conf]) and e233_h1[conf] > 0) else np.nan
                        # Only simulate full 5m exit if baseline LONG non-trend filter OR for base table on subset
                        if rsi[i] > 52.0 and np.isfinite(oi_chg4[i]) and oi_chg4[i] > 0.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i]:
                            d3 = max(3.0 * at, ep - (lo_e - 0.25 * at))
                            rw, xtw, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "long", ep - d3, mode="USER_TRAIL")
                            rw20, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "long", ep - d3, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                            lg_pool.append({"sym": sym, "side": "long", "ts_entry": ts_ent, "xtw": xtw, "rw": rw, "rw20": rw20,
                                            "bh4": bh4, "bh1": bh1, "ah4": ah4, "ah1": ah1})
                    skip_l = conf + 2

    sb = pd.DataFrame(sh_base)
    print("=== BASELINE SHORT (ALL 30m LiqZ>1.75+BOS, WIDE_3A) BY BTC H1_EMA233 BUCKET ===")
    bins = [-100, -5, -3, -1, 0, 1, 3, 100]
    labels = ["<-5%", "-5..-3%", "-3..-1%", "-1..0%", "0..+1%", "+1..+3%", ">+3%"]
    sb["b1"] = pd.cut(sb["bh1"], bins=bins, labels=labels)
    g1 = sb.groupby("b1", observed=False).agg(n=("rw", "count"), wr=("rw", lambda x: round(100 * (x > 0).mean(), 1) if len(x) else 0), avg=("rw", lambda x: round(float(x.mean()), 3) if len(x) else 0), tot=("rw", lambda x: round(float(x.sum()), 1) if len(x) else 0))
    print(g1.to_string())

    sp = pd.DataFrame(sh_pool); lp = pd.DataFrame(lg_pool)

    def _comb(s_cond, l_cond):
        return pd.concat([sp[s_cond], lp[l_cond]], ignore_index=True)

    # Compare H4 Baseline vs H1 Same-Pct vs H1 Quantile-Scaled vs Hybrid!
    variants = [
        ("H4_BOTH (-5/+0.5, A>0.5)",       (sp.bh4 <= -5.0),                              (lp.bh4 > 0.5) & (lp.ah4 > 0.5)),
        ("H1_BOTH SAME (-5/+0.5, A>0.5)",  (sp.bh1 <= -5.0),                              (lp.bh1 > 0.5) & (lp.ah1 > 0.5)),
        ("H1_BOTH_TREND (-5/+0.5,A<0/>0.5)",(sp.bh1 <= -5.0) & (sp.ah1 < 0),              (lp.bh1 > 0.5) & (lp.ah1 > 0.5)),
        ("H1_QUANT_EQ",                    (sp.bh1 <= h1_eq_bear) & (sp.ah1 < 0),         (lp.bh1 > h1_eq_bull) & (lp.ah1 > 0.5)),
        ("H1_BTC(-3/+0.5) + H1_A",         (sp.bh1 <= -3.0) & (sp.ah1 < 0),               (lp.bh1 > 0.5) & (lp.ah1 > 0.5)),
        ("H1_BTC(-2/+0.25) + H1_A",        (sp.bh1 <= -2.0) & (sp.ah1 < 0),               (lp.bh1 > 0.25) & (lp.ah1 > 0.25)),
        ("H1_BTC(0/0) PURE_SIGN",          (sp.bh1 < 0.0) & (sp.ah1 < 0.0),               (lp.bh1 > 0.0) & (lp.ah1 > 0.0)),
        ("H1_BTC(-5/+0.5) + H4_ASSET",     (sp.bh1 <= -5.0),                              (lp.bh4 > 0.5) & (lp.ah4 > 0.5)),
        ("H4_BTC(-5/+0.5) + H1_ASSET",     (sp.bh4 <= -5.0) & (sp.ah1 < 0.0),             (lp.bh4 > 0.5) & (lp.ah1 > 0.5)),
        ("HYBRID: H4&H1 AGREE",            (sp.bh4 <= -5.0) & (sp.bh1 < 0.0),             (lp.bh4 > 0.5) & (lp.bh1 > 0.0) & (lp.ah4 > 0.5) & (lp.ah1 > 0.0)),
    ]

    print("\n=== C6 PORTFOLIO A/B (max_open=6, max 1/sym, 30m ENTRIES, 5m-EXACT SL-FIRST, 522D x 19 ASSETS) ===")
    saved = {}
    for nm, sc, lc in variants:
        res = stats_line(nm, _comb(sc, lc), use_c6=True)
        if res:
            saved[nm] = res

    print("\n=== UNCAPPED A/B (ALL 19 ASSETS, KEY VARIANTS) ===")
    for nm, sc, lc in variants[:4] + [variants[-1]]:
        stats_line(nm + " [U]", _comb(sc, lc), use_c6=False)

    print("\n=== SHORT LEG ONLY vs LONG LEG ONLY (C6, KEY VARIANTS) ===")
    for nm, sc, lc in [variants[0], variants[1], variants[3], variants[4], variants[9]]:
        stats_line(f"  S: {nm[:22]}", sp[sc], use_c6=True)
        stats_line(f"  L: {nm[:22]}", lp[lc], use_c6=True)

    # Render clean dark comparison PNG
    plt.rcParams.update({
        "figure.facecolor": "#141413", "axes.facecolor": "#1c1c1a",
        "axes.edgecolor": "#3a3935", "axes.labelcolor": "#d9d6cc",
        "text.color": "#eae6dc", "xtick.color": "#a8a498", "ytick.color": "#a8a498",
        "grid.color": "#2b2a27", "grid.linewidth": 0.7, "font.size": 10,
    })
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(13.5, 8.2), gridspec_kw={"height_ratios": [2.4, 1.1], "hspace": 0.28})
    t_is0 = pd.Timestamp("2025-07-01", tz="UTC"); t_val = pd.Timestamp("2026-04-01", tz="UTC")
    t_oos = pd.Timestamp("2026-08-01", tz="UTC"); t_end = pd.Timestamp("2026-12-05", tz="UTC")
    for ax in (ax1, ax2):
        ax.axvspan(t_is0, t_val, color="#252421", alpha=0.35, zorder=0)
        ax.axvspan(t_val, t_oos, color="#3a3324", alpha=0.25, zorder=0)
        ax.axvspan(t_oos, t_end, color="#1f3128", alpha=0.30, zorder=0)
        ax.axvline(t_val, color="#d4a056", ls="--", lw=1.0, alpha=0.7)
        ax.axvline(t_oos, color="#58b382", ls="--", lw=1.0, alpha=0.7)
        ax.axhline(0, color="#6d695f", lw=0.8)

    plot_keys = [
        ("H4_BOTH (-5/+0.5, A>0.5)", "#d97757", 2.4, "-"),
        ("H1_BTC(-5/+0.5) + H4_ASSET", "#58b382", 2.3, "-"),
        ("H1_BOTH SAME (-5/+0.5, A>0.5)", "#66b3ff", 1.8, "-"),
        ("H1_QUANT_EQ", "#c8b07a", 1.6, "--"),
        ("H1_BTC(0/0) PURE_SIGN", "#a78bfa", 1.3, ":"),
    ]
    ymax = 0.0
    for pk, col, lw, ls in plot_keys:
        if pk not in saved: continue
        s = saved[pk]["df"]
        xs = [t_is0] + list(pd.to_datetime(s["xtw"], unit="s", utc=True)) + [t_end]
        ys = np.concatenate([[0.0], np.cumsum(s["rw"].to_numpy(float)), [float(s["rw"].sum())]])
        ymax = max(ymax, float(ys.max()))
        ax1.plot(xs, ys, color=col, lw=lw, ls=ls, label=f"{pk}  (n={saved[pk]['n']}, {saved[pk]['tot']:+.1f}R, PF {saved[pk]['pf']:.2f}, DD {saved[pk]['dd']:.1f}R)")
        dd = ys - np.maximum.accumulate(ys)
        ax2.plot(xs, dd, color=col, lw=max(1.2, lw * 0.75), ls=ls, label=pk)

    ax1.text(pd.Timestamp("2026-02-25", tz="UTC"), ymax * 0.97, "IS (07..03)", color="#b5b1a5", ha="center", va="top", fontsize=8.8, fontweight="bold")
    ax1.text(pd.Timestamp("2026-06-01", tz="UTC"), ymax * 0.97, "VAL (04..07)", color="#d4a056", ha="center", va="top", fontsize=8.8, fontweight="bold")
    ax1.text(pd.Timestamp("2026-10-03", tz="UTC"), ymax * 0.97, "FINAL_OOS (08..12-04)", color="#58b382", ha="center", va="top", fontsize=8.8, fontweight="bold")
    ax1.set_ylim(-25, ymax * 1.12)
    ax1.set_title("A/B Trend Gate: H1 EMA233 vs H4 EMA233 (30m Entries Unchanged, C6, 522d x 19 Assets)", fontsize=13.5, fontweight="bold", pad=10)
    ax1.set_ylabel("Cumulative R")
    ax1.legend(loc="upper left", frameon=True, facecolor="#1a1a18", edgecolor="#3a3935", fontsize=8.3)
    ax1.grid(True, alpha=0.6); ax1.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    ax2.set_ylabel("Drawdown (R)")
    ax2.set_title("Underwater Drawdown Comparison (C6 Portfolio)", fontsize=11, pad=6)
    ax2.grid(True, alpha=0.6); ax2.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    fig.subplots_adjust(left=0.07, right=0.97, top=0.93, bottom=0.07)
    fig.savefig(OUT_PNG, dpi=140, facecolor="#141413")
    plt.close(fig)
    print(f"\nSaved PNG -> {OUT_PNG}")


if __name__ == "__main__":
    main()
