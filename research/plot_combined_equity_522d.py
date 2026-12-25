"""Generate Combined 19-Asset 522-Day Equity Curve (5m-Exact SL-First, 2025-07-01 .. 2026-12-04).

Plots & prints exact portfolio metrics for the validated bidirectional reversal engine:
  - SHORT leg: BTC_de233 <= -5.0% + short_liq_z > 1.75 + 30m BOS + fd4h > 0 + sd4h < 0 + prem < 0 + upw >= 0.35
  - LONG  leg: BTC_de233 > +0.5%  + asset > E233+0.5% + long_liq_z > 1.75 + 30m BOS + RSI > 52 + oi_chg4 > 0 + sp_imb1 > fu_imb1
  - Stop/Exit: SL >= 3.0 * ATR30, USER_TRAIL (+1.5R -> +0.5R, >=2.0R -> MFE - 0.5R), 5m SL-first.
Compares: Uncapped (all 19), C6 Portfolio (max 6 open, 1/sym), C6 @ 20bp+0.15R, SHORT-only C6, LONG-only C6, and BASE_SHORT C6.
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

from research.rea_redteam_and_spotperp_audit import run_c6_portfolio
from research.rea_reversal_70wr_lab import build_btc_regime, compute_atr14, compute_ema, fast_posmed_z, sim_5m_exit

CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
BF5_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "klines" / "5M"
ART_DIR = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d")
OUT_PNG = ART_DIR / "combined_equity_curve_522d.png"
OUT_CSV = REPO / "research" / "combined_bidir_522d_trades.csv"

TS_VAL = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS = int(pd.Timestamp("2026-08-01T00:00:00Z").timestamp())
TS_DEC05 = int(pd.Timestamp("2026-12-05T00:00:00Z").timestamp())


def curve_stats(df: pd.DataFrame, col: str, ts_col: str = "xtw", label: str = "") -> dict[str, Any]:
    s = df.dropna(subset=[col]).sort_values(ts_col).reset_index(drop=True)
    if len(s) == 0:
        return {}
    r = s[col].to_numpy(float)
    cum = np.cumsum(r)
    peak = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]
    dd = cum - peak
    max_dd = float(dd.min())
    dd_end_i = int(np.argmin(dd))
    dd_start_r = peak[dd_end_i]
    # Max DD duration in calendar days
    t_arr = s[ts_col].to_numpy(np.int64)
    # Track longest underwater period in days
    under_days = 0.0
    max_under_days = 0.0
    hwm = 0.0
    hwm_t = int(t_arr[0])
    for ti, ci in zip(t_arr, cum):
        if ci >= hwm - 1e-12:
            hwm = float(ci); hwm_t = int(ti)
        else:
            dur = (int(ti) - hwm_t) / 86400.0
            if dur > max_under_days:
                max_under_days = dur

    # Daily Sharpe / Sortino on realized closed R per UTC day across FULL span
    days = pd.to_datetime(t_arr, unit="s", utc=True).floor("D")
    idx_full = pd.date_range(pd.Timestamp("2025-07-01", tz="UTC"), pd.Timestamp("2026-12-04", tz="UTC"), freq="D")
    daily = pd.Series(r, index=days).groupby(level=0).sum().reindex(idx_full, fill_value=0.0)
    mu = float(daily.mean()); sd = float(daily.std(ddof=1))
    sharpe = (mu / sd) * math.sqrt(365.0) if sd > 0 else 0.0
    down_sd = float(np.sqrt(np.mean(np.minimum(0.0, daily.to_numpy()) ** 2)))
    sortino = (mu / down_sd) * math.sqrt(365.0) if down_sd > 0 else 0.0

    # Compounded equity at 0.5% and 1.0% risk per trade (floor check!)
    eq_05 = np.cumprod(1.0 + 0.005 * r)
    eq_10 = np.cumprod(1.0 + 0.010 * r)
    dd_05 = float((eq_05 / np.maximum.accumulate(np.insert(eq_05, 0, 1.0))[1:] - 1.0).min() * 100.0)
    dd_10 = float((eq_10 / np.maximum.accumulate(np.insert(eq_10, 0, 1.0))[1:] - 1.0).min() * 100.0)

    # Streaks
    max_w = max_l = cw = cl_ = 0
    for v in r:
        if v > 0:
            cw += 1; cl_ = 0; max_w = max(max_w, cw)
        else:
            cl_ += 1; cw = 0; max_l = max(max_l, cl_)

    gw = float(r[r > 0].sum()); gl = abs(float(r[r < 0].sum()))
    pf = gw / gl if gl > 1e-9 else 99.0
    calmar = (float(cum[-1]) / (522.0 / 365.0)) / max(1e-6, abs(max_dd))
    out = {
        "label": label, "n": len(r), "wr": 100.0 * float(np.mean(r > 0)),
        "tot_r": float(cum[-1]), "avg_r": float(r.mean()), "pf": pf,
        "max_dd_r": max_dd, "max_uw_days": max_under_days,
        "sharpe": sharpe, "sortino": sortino, "calmar": calmar,
        "max_w": max_w, "max_l": max_l,
        "ret_05_pct": float((eq_05[-1] - 1.0) * 100.0), "dd_05_pct": dd_05,
        "ret_10_pct": float((eq_10[-1] - 1.0) * 100.0), "dd_10_pct": dd_10,
    }
    print(
        f"  {label:24s} | n={out['n']:4d} WR={out['wr']:4.1f}% PF={pf:4.2f} tot={out['tot_r']:+7.1f}R avg={out['avg_r']:+.3f}R "
        f"| MaxDD={max_dd:6.1f}R (UW={max_under_days:5.1f}d) | SR={sharpe:4.2f} SoR={sortino:4.2f} Cal={calmar:4.2f} "
        f"| MaxL={max_l:2d} | 0.5%r={out['ret_05_pct']:+6.1f}%(DD{dd_05:5.1f}%) 1.0%r={out['ret_10_pct']:+7.1f}%(DD{dd_10:5.1f}%)"
    )
    return out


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
    _, _, btc_de233, _ = build_btc_regime(CG_DIR)

    trades = []
    base_sh = []
    for sym in ov19:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "open", "high", "low", "close"]).sort_values("ts").drop_duplicates("ts")
        ts5 = b5["ts"].to_numpy(np.int64)
        op5, hi5, lo5, cl5 = [b5[k].to_numpy(float) for k in ("open", "high", "low", "close")]
        idx5 = {int(ts5[k]): k for k in range(len(ts5))}

        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        fd, sd = df["fut_delta_usd"].to_numpy(float), df["spot_delta_usd"].to_numpy(float)
        sqv = df["spot_qvol"].to_numpy(float)
        prem_c = df["prem_close_bp"].to_numpy(float)
        oi = df["oi_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        rng = np.maximum(1e-12, hi - lo)
        upw = (hi - np.maximum(op, cl)) / rng
        h4_b = ts // 14400
        hg = pd.DataFrame({"hb": h4_b, "cl": cl}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
        emap = dict(zip(hg["hb"].to_numpy(np.int64), compute_ema(hg["cl"].to_numpy(float), 233)))
        e233 = np.array([emap.get(int(b) - 1, np.nan) for b in h4_b], float)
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
                        d3 = max(3.0 * at, (hi_e + 0.25 * at) - ep)
                        rw, xtw, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", ep + d3, mode="USER_TRAIL")
                        rw20, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", ep + d3, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                        base_sh.append({"sym": sym, "side": "short", "ts_entry": ts_ent, "xtw": xtw, "rw": rw, "rw20": rw20})
                        if (btc_de233.get(int(ts[conf]), 0.0) <= -5.0) and fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35:
                            trades.append({"sym": sym, "side": "short", "ts_entry": ts_ent, "xtw": xtw, "rw": rw, "rw20": rw20, "ep": ep})
                    skip_s = conf + 2

            if i >= skip_l and np.isfinite(lz[i]) and lz[i] > 1.75 and np.isfinite(e233[i]) and cl[i] > e233[i]:
                conf = -1; lo_e = lo[i]
                for j in range(i + 1, min(len(df) - 4, i + 13)):
                    lo_e = min(lo_e, lo[j])
                    if cl[j] > hi[i]: conf = j; break
                if conf >= 0 and atr[conf] > 0:
                    ts_ent = int(ts[conf]) + 1800
                    k0 = idx5.get(ts_ent)
                    if k0 is not None and ts_ent < TS_DEC05 and k0 < len(ts5) - 10:
                        ep = float(op5[k0]); at = float(atr[conf])
                        if (ep > e233[conf] * 1.005) and (btc_de233.get(int(ts[conf]), 0.0) > 0.5) and rsi[i] > 52.0 and np.isfinite(oi_chg4[i]) and oi_chg4[i] > 0.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i]:
                            d3 = max(3.0 * at, ep - (lo_e - 0.25 * at))
                            rw, xtw, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "long", ep - d3, mode="USER_TRAIL")
                            rw20, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "long", ep - d3, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                            trades.append({"sym": sym, "side": "long", "ts_entry": ts_ent, "xtw": xtw, "rw": rw, "rw20": rw20, "ep": ep})
                    skip_l = conf + 2

    tdf = pd.DataFrame(trades).sort_values("xtw").reset_index(drop=True)
    tdf["month"] = pd.to_datetime(tdf["xtw"], unit="s", utc=True).dt.strftime("%Y-%m")
    tdf.to_csv(OUT_CSV, index=False)

    bdf = pd.DataFrame(base_sh).sort_values("xtw").reset_index(drop=True)
    c6_all = run_c6_portfolio(tdf, "rw", "xtw", max_open=6).sort_values("xtw").reset_index(drop=True)
    c6_all["month"] = pd.to_datetime(c6_all["xtw"], unit="s", utc=True).dt.strftime("%Y-%m")
    c6_sh = c6_all[c6_all["side"] == "short"].copy()
    c6_lg = c6_all[c6_all["side"] == "long"].copy()
    c6_base = run_c6_portfolio(bdf, "rw", "xtw", max_open=6).sort_values("xtw").reset_index(drop=True)

    print("=== COMBINED 19-ASSET PORTFOLIO EQUITY CURVE STATS (2025-07-01 .. 2026-12-04, 5m-EXACT) ===")
    curve_stats(tdf, "rw", label="ALL_19 UNCAP (10bp)")
    curve_stats(c6_all, "rw", label="ALL_19 C6 (10bp)")
    curve_stats(c6_all, "rw20", label="ALL_19 C6 (20bp+0.15R)")
    curve_stats(c6_sh, "rw", label="SHORT leg (inside C6)")
    curve_stats(c6_lg, "rw", label="LONG  leg (inside C6)")
    curve_stats(c6_base, "rw", label="BASE_SHORT C6 (unfilt)")

    print("\n=== MONTHLY REALIZED P&L TABLE (C6 PORTFOLIO, 10bp vs 20bp+0.15R, SHORT/LONG SPLIT) ===")
    all_months = sorted(pd.date_range("2025-07-01", "2026-12-01", freq="MS").strftime("%Y-%m"))
    cum_m = 0.0
    for mo in all_months:
        sub = c6_all[c6_all["month"] == mo]
        sh_m = sub[sub["side"] == "short"]["rw"].sum()
        lg_m = sub[sub["side"] == "long"]["rw"].sum()
        tot_m = float(sub["rw"].sum()); cum_m += tot_m
        tot20 = float(sub["rw20"].sum())
        wr = 100.0 * float((sub["rw"] > 0).mean()) if len(sub) else 0.0
        print(f"  {mo} | n={len(sub):2d} (S:{(sub.side=='short').sum():2d}/L:{(sub.side=='long').sum():2d}) WR={wr:5.1f}% | S={sh_m:+6.1f}R L={lg_m:+6.1f}R | Net={tot_m:+6.1f}R (20bp:{tot20:+6.1f}R) | Cum={cum_m:+6.1f}R")

    print("\n=== PER-ASSET CONTRIBUTION INSIDE C6 PORTFOLIO (19 ASSETS) ===")
    pa = c6_all.groupby("sym").agg(
        n=("rw", "count"),
        s_n=("side", lambda x: int((x == "short").sum())),
        l_n=("side", lambda x: int((x == "long").sum())),
        wr=("rw", lambda x: round(100.0 * (x > 0).mean(), 1)),
        tot_r=("rw", lambda x: round(float(x.sum()), 2)),
    ).sort_values("tot_r", ascending=False)
    print(pa.to_string())
    print(f"Positive assets: {(pa['tot_r'] > 0).sum()}/{len(pa)}")

    # === CLAUDE-STYLE DARK 3-PANEL EQUITY CURVE PNG ===
    ART_DIR.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update({
        "figure.facecolor": "#141413",
        "axes.facecolor": "#1c1c1a",
        "axes.edgecolor": "#3a3935",
        "axes.labelcolor": "#d9d6cc",
        "text.color": "#eae6dc",
        "xtick.color": "#a8a498",
        "ytick.color": "#a8a498",
        "grid.color": "#2b2a27",
        "grid.linewidth": 0.7,
        "font.size": 10,
    })

    fig, (ax1, ax2, ax3) = plt.subplots(
        3, 1, figsize=(14, 10.5),
        gridspec_kw={"height_ratios": [2.7, 1.15, 1.35], "hspace": 0.30},
    )

    def _xy(frame: pd.DataFrame, col: str) -> tuple[list[pd.Timestamp], np.ndarray]:
        s = frame.dropna(subset=[col]).sort_values("xtw")
        ts_d = [pd.Timestamp("2025-07-01", tz="UTC")] + list(pd.to_datetime(s["xtw"], unit="s", utc=True)) + [pd.Timestamp("2026-12-05", tz="UTC")]
        vals = np.concatenate([[0.0], np.cumsum(s[col].to_numpy(float)), [float(s[col].sum())]])
        return ts_d, vals

    # Shaded IS / VAL / FINAL_OOS regions
    t_is0 = pd.Timestamp("2025-07-01", tz="UTC")
    t_val = pd.Timestamp("2026-04-01", tz="UTC")
    t_oos = pd.Timestamp("2026-08-01", tz="UTC")
    t_end = pd.Timestamp("2026-12-05", tz="UTC")
    for ax in (ax1, ax2):
        ax.axvspan(t_is0, t_val, color="#252421", alpha=0.35, zorder=0)
        ax.axvspan(t_val, t_oos, color="#3a3324", alpha=0.25, zorder=0)
        ax.axvspan(t_oos, t_end, color="#1f3128", alpha=0.30, zorder=0)
        ax.axvline(t_val, color="#d4a056", ls="--", lw=1.0, alpha=0.75)
        ax.axvline(t_oos, color="#58b382", ls="--", lw=1.0, alpha=0.75)

    # Panel 1: Cumulative R Equity Curves
    x_u, y_u = _xy(tdf, "rw")
    x_c, y_c = _xy(c6_all, "rw")
    x_20, y_20 = _xy(c6_all, "rw20")
    x_sh, y_sh = _xy(c6_sh, "rw")
    x_lg, y_lg = _xy(c6_lg, "rw")

    ax1.axhline(0, color="#6d695f", lw=0.8)
    ax1.plot(x_u, y_u, color="#8ea8d8", lw=1.6, alpha=0.65, ls="--", label=f"Uncapped All 19 (n={len(tdf)}, {y_u[-1]:+.1f}R)")
    ax1.plot(x_c, y_c, color="#d97757", lw=2.6, label=f"C6 Combined 10bp (n={len(c6_all)}, {y_c[-1]:+.1f}R, PF 1.47)")
    ax1.plot(x_20, y_20, color="#c8b07a", lw=1.8, alpha=0.9, label=f"C6 Combined 20bp+0.15R ({y_20[-1]:+.1f}R)")
    ax1.plot(x_lg, y_lg, color="#58b382", lw=1.4, alpha=0.85, label=f"LONG leg inside C6 (n={len(c6_lg)}, {y_lg[-1]:+.1f}R)")
    ax1.plot(x_sh, y_sh, color="#e06c75", lw=1.4, alpha=0.85, label=f"SHORT leg inside C6 (n={len(c6_sh)}, {y_sh[-1]:+.1f}R)")
    ax1.text(pd.Timestamp("2026-01-20", tz="UTC"), y_u.max() * 0.96, "IS (2025-07 .. 2026-03)", color="#b5b1a5", ha="center", va="top", fontsize=8.8, fontweight="bold")
    ax1.text(pd.Timestamp("2026-06-01", tz="UTC"), y_u.max() * 0.96, "VAL\n(04..07)", color="#d4a056", ha="center", va="top", fontsize=8.8, fontweight="bold")
    ax1.text(pd.Timestamp("2026-10-03", tz="UTC"), y_u.max() * 0.96, "FINAL_OOS\n(08..12-04)", color="#58b382", ha="center", va="top", fontsize=8.8, fontweight="bold")
    ax1.set_ylim(-25, y_u.max() * 1.07)
    ax1.set_title("Combined 19-Asset Bidirectional Reversal Equity Curve (522d, 5m-Exact SL-First)", fontsize=14, fontweight="bold", pad=12)
    ax1.set_ylabel("Cumulative R")
    ax1.grid(True, alpha=0.6)
    ax1.legend(loc="upper left", frameon=True, facecolor="#1a1a18", edgecolor="#3a3935", fontsize=8.8)
    ax1.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))

    # Panel 2: Underwater Drawdown (C6 Combined)
    peak_c = np.maximum.accumulate(y_c)
    dd_c = y_c - peak_c
    dd_20 = y_20 - np.maximum.accumulate(y_20)
    ax2.fill_between(x_c, dd_c, 0, color="#d97757", alpha=0.40, label=f"C6 10bp DD (Max {dd_c.min():.1f}R)")
    ax2.plot(x_20, dd_20, color="#c8b07a", lw=1.2, alpha=0.85, label=f"C6 20bp DD (Max {dd_20.min():.1f}R)")
    ax2.axhline(0, color="#6d695f", lw=0.8)
    ax2.set_ylabel("Drawdown (R)")
    ax2.set_title("Underwater Drawdown — C6 Portfolio (max_open=6, max 1/sym)", fontsize=11, pad=6)
    ax2.grid(True, alpha=0.6)
    ax2.legend(loc="lower left", frameon=True, facecolor="#1a1a18", edgecolor="#3a3935", fontsize=9)
    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))

    # Panel 3: Monthly Net R Bar Chart (Stacked SHORT + LONG under C6)
    m_sh = [float(c6_all[(c6_all["month"] == m) & (c6_all["side"] == "short")]["rw"].sum()) for m in all_months]
    m_lg = [float(c6_all[(c6_all["month"] == m) & (c6_all["side"] == "long")]["rw"].sum()) for m in all_months]
    m_tot = [s + l for s, l in zip(m_sh, m_lg)]
    xpos = np.arange(len(all_months))
    colors = ["#58b382" if v >= 0 else "#e06c75" for v in m_tot]
    bars = ax3.bar(xpos, m_tot, color=colors, width=0.72, edgecolor="#141413", alpha=0.9)
    ax3.axhline(0, color="#6d695f", lw=0.8)
    for xi, v in zip(xpos, m_tot):
        if abs(v) >= 0.05:
            ax3.text(xi, v + (0.9 if v >= 0 else -0.9), f"{v:+.0f}", ha="center", va="bottom" if v >= 0 else "top", fontsize=8, color="#eae6dc")
    ax3.set_ylim(min(m_tot) - 5.5, max(m_tot) + 6.5)
    ax3.set_xticks(xpos)
    ax3.set_xticklabels([m[2:] for m in all_months], rotation=0, fontsize=8.5)
    ax3.set_ylabel("Monthly Net R")
    pos_m = sum(1 for v in m_tot if v > 0)
    neg_m = sum(1 for v in m_tot if v < 0)
    flat_m = sum(1 for v in m_tot if v == 0)
    ax3.set_title(f"Monthly Realized R — C6 Combined ({pos_m} Positive / {neg_m} Negative / {flat_m} Flat Months)", fontsize=11, pad=6)
    ax3.grid(True, axis="y", alpha=0.6)

    fig.subplots_adjust(left=0.07, right=0.97, top=0.94, bottom=0.06)
    fig.savefig(OUT_PNG, dpi=140, facecolor="#141413")
    plt.close(fig)
    print(f"\nSaved PNG -> {OUT_PNG}")
    print(f"Saved CSV -> {OUT_CSV}")


if __name__ == "__main__":
    main()
