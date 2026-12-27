"""A/B Test: Fibonacci EMA1597 (15m / 30m / H1) vs EMA233 (H4 / H1) Trend Gate.

Seeded causally from BF_5M history starting 2024-06-01 so ZERO early 2025-07..09 trades are lost to warmup!
All entries kept strictly at 30m LiqZ>1.75 + 30m BOS, SL>=3.0*ATR30, USER_TRAIL, 5m-exact SL-first (19 assets x 522d).

Effective lookbacks:
  - 15m EMA1597 ≈ 16.6 days
  - 30m EMA1597 ≈ 33.3 days  (closest single-TF match to H4 EMA233 ≈ 38.8 days!)
  - H1  EMA1597 ≈ 66.5 days  (~2.2 months)
  - H4  EMA233  ≈ 38.8 days  (baseline)
  - H1  EMA233  ≈  9.7 days  (prior A/B)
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
OUT_PNG = ART_DIR / "ab_ema1597_vs_ema233_522d.png"

SEED_TS = int(pd.Timestamp("2024-06-01T00:00:00Z").timestamp())
TS_VAL = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS = int(pd.Timestamp("2026-08-01T00:00:00Z").timestamp())
TS_DEC05 = int(pd.Timestamp("2026-12-05T00:00:00Z").timestamp())
PURGE = 12 * 3600


def causal_seeded_ema_map(ts5: np.ndarray, cl5: np.ndarray, tf_sec: int, span: int) -> dict[int, float]:
    """Compute strictly causal prior-completed-bar EMA(span) on tf_sec, seeded from BF_5M >= 2024-06-01.

    Returns dict keyed by closed-30m-bar timestamp `t30`:
      value = EMA(span) of the last completed `tf_sec` bar strictly finishing <= t30 + 1800.
    """
    m = ts5 >= SEED_TS
    t = ts5[m]; c = cl5[m]
    bk = t // tf_sec
    # Last close per bucket
    g = pd.DataFrame({"bk": bk, "cl": c}).groupby("bk", as_index=False)["cl"].last().sort_values("bk")
    b_arr = g["bk"].to_numpy(np.int64)
    e_arr = compute_ema(g["cl"].to_numpy(float), span)
    # Only emit once >= span warmup bars passed (Wait: seeded from 2024-06-01 gives >9000 H1 / >18000 30m bars before 2025-07!)
    return {int(b): float(e) for b, e in zip(b_arr, e_arr)}


def lookup_ema_for_ts30(ts30: np.ndarray, emap: dict[int, float], tf_sec: int) -> np.ndarray:
    """At 30m bar open `t` (closing at `t+1800`), return EMA of latest `tf_sec` bar completed by `t+1800` -> bucket `((t+1800)//tf_sec) - 1`."""
    out = np.full(len(ts30), np.nan)
    for i, t in enumerate(ts30):
        b = (int(t) + 1800) // tf_sec - 1
        v = emap.get(b)
        if v is not None and v > 0:
            out[i] = v
    return out


def stats_line(label: str, df: pd.DataFrame, *, use_c6: bool = True) -> dict[str, Any]:
    s = run_c6_portfolio(df, "rw", "xtw", max_open=6) if use_c6 else df.copy()
    s = s.dropna(subset=["rw"]).sort_values("xtw").reset_index(drop=True)
    if len(s) < 5:
        print(f"  {label:30s} | n={len(s):3d} (sparse)")
        return {}
    r = s["rw"].to_numpy(float); r20 = s["rw20"].to_numpy(float)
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
    r_is = float(s[s.ts_entry < TS_VAL]["rw"].sum())
    r_va = float(s[(s.ts_entry >= TS_VAL + PURGE) & (s.ts_entry < TS_OOS)]["rw"].sum())
    r_oo = float(s[s.ts_entry >= TS_OOS + PURGE]["rw"].sum())
    sh_n = int((s.side == "short").sum()); lg_n = int((s.side == "long").sum())
    d_days = (s["ts_entry"].to_numpy(np.int64) // 86400)
    dv = pd.Series(r).groupby(d_days).sum().to_numpy(float)
    _, dsr = deflated_sharpe(dv, m_trials=60)
    sym_p = int((s.groupby("sym")["rw"].sum() > 0).sum()); sym_t = int(s["sym"].nunique())
    print(
        f"  {label:30s} | n={len(r):4d}({sh_n:3d}S/{lg_n:3d}L) WR={100*(r>0).mean():4.1f}% PF={pf:4.2f} "
        f"tot={cum[-1]:+6.1f}R(20bp:{r20.sum():+5.1f}) | DD={max_dd:5.1f}R UW={max_uw:5.1f}d SR={sr:4.2f} Cal={cal:4.2f} "
        f"| IS={r_is:+5.1f} VAL={r_va:+5.1f} OOS={r_oo:+5.1f} | DSR={100*dsr:4.1f}% Sym={sym_p}/{sym_t}"
    )
    return {"label": label, "df": s, "tot": float(cum[-1]), "pf": pf, "dd": max_dd, "sr": sr, "cal": cal, "n": len(r)}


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

    # Seed BTC EMAs cleanly from BF_5M >= 2024-06-01
    b5_btc = pd.read_parquet(BF5_DIR / "BTCUSDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    bts5 = b5_btc["ts"].to_numpy(np.int64); bcl5 = b5_btc["close"].to_numpy(float)
    btc_cfg = {
        "h4_233": (causal_seeded_ema_map(bts5, bcl5, 14400, 233), 14400),
        "h1_233": (causal_seeded_ema_map(bts5, bcl5, 3600, 233), 3600),
        "m30_1597": (causal_seeded_ema_map(bts5, bcl5, 1800, 1597), 1800),
        "h1_1597": (causal_seeded_ema_map(bts5, bcl5, 3600, 1597), 3600),
        "m15_1597": (causal_seeded_ema_map(bts5, bcl5, 900, 1597), 900),
    }
    btc_cg = pd.read_parquet(CG_DIR / "BTC_m30.parquet", columns=["ts", "close"]).sort_values("ts").reset_index(drop=True)
    bts30 = btc_cg["ts"].to_numpy(np.int64); bcl30 = btc_cg["close"].to_numpy(float)
    btc_d: dict[str, dict[int, float]] = {}
    print("=== BTC DISTANCE FROM EMA DISTRIBUTION (522D, SEEDED FROM 2024-06-01) ===")
    eq_thr: dict[str, tuple[float, float]] = {}
    q_b = q_u = None
    for k, (emap, tf_s) in btc_cfg.items():
        ev = lookup_ema_for_ts30(bts30, emap, tf_s)
        dist = (bcl30 / ev - 1.0) * 100.0
        btc_d[k] = {int(bts30[i]): float(dist[i]) for i in range(len(bts30)) if np.isfinite(dist[i])}
        sv = pd.Series([dist[i] for i in range(len(bts30)) if bts30[i] < TS_DEC05 and np.isfinite(dist[i])])
        if k == "h4_233":
            q_b = float((sv <= -5.0).mean()); q_u = float((sv > 0.5).mean())
        eb = float(np.quantile(sv, q_b)); eu = float(np.quantile(sv, 1.0 - q_u))
        eq_thr[k] = (eb, eu)
        print(f"  {k:9s}: std={sv.std():5.2f}% | p10={sv.quantile(0.10):+6.2f}% p25={sv.quantile(0.25):+6.2f}% p50={sv.quantile(0.50):+6.2f}% p75={sv.quantile(0.75):+6.2f}% p90={sv.quantile(0.90):+6.2f}% | Q-eq=({eb:+.2f}% / {eu:+.2f}%)")

    # Collect pools (same clean 30m entries across all 19 assets!)
    sh_pool = []; lg_pool = []; sh_base = []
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
        rng = np.maximum(1e-12, hi - lo); upw = (hi - np.maximum(op, cl)) / rng
        fd4h = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(sd).rolling(8, min_periods=4).sum().to_numpy()
        fu_imb1 = np.where(qv > 0, fd / qv, np.nan); sp_imb1 = np.where(sqv > 0, sd / sqv, np.nan)
        oi_chg4 = pd.Series(oi).pct_change(4).to_numpy() * 100.0
        d_cl = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(d_cl > 0, d_cl, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(d_cl < 0, -d_cl, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))

        a_ema = {
            "h4_233": lookup_ema_for_ts30(ts, causal_seeded_ema_map(ts5, cl5, 14400, 233), 14400),
            "h1_233": lookup_ema_for_ts30(ts, causal_seeded_ema_map(ts5, cl5, 3600, 233), 3600),
            "m30_1597": lookup_ema_for_ts30(ts, causal_seeded_ema_map(ts5, cl5, 1800, 1597), 1800),
            "h1_1597": lookup_ema_for_ts30(ts, causal_seeded_ema_map(ts5, cl5, 3600, 1597), 3600),
            "m15_1597": lookup_ema_for_ts30(ts, causal_seeded_ema_map(ts5, cl5, 900, 1597), 900),
        }

        skip_s = -1; skip_l = -1
        for i in range(300, len(df) - 16):
            if i >= skip_s and np.isfinite(sz[i]) and sz[i] > 1.75:
                conf = -1; hi_e = hi[i]
                for j in range(i + 1, min(len(df) - 4, i + 13)):
                    hi_e = max(hi_e, hi[j])
                    if cl[j] < lo[i]: conf = j; break
                if conf >= 0 and atr[conf] > 0:
                    ts_ent = int(ts[conf]) + 1800; k0 = idx5.get(ts_ent)
                    if k0 is not None and ts_ent < TS_DEC05 and k0 < len(ts5) - 10:
                        ep = float(op5[k0]); at = float(atr[conf]); tc = int(ts[conf])
                        d3 = max(3.0 * at, (hi_e + 0.25 * at) - ep)
                        rw, xtw, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", ep + d3, mode="USER_TRAIL")
                        rw20, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", ep + d3, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                        rec_b = {"rw": rw}
                        for kk in btc_d: rec_b[f"b_{kk}"] = btc_d[kk].get(tc, np.nan)
                        sh_base.append(rec_b)
                        if fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35:
                            rec = {"sym": sym, "side": "short", "ts_entry": ts_ent, "xtw": xtw, "rw": rw, "rw20": rw20}
                            for kk in btc_d:
                                rec[f"b_{kk}"] = btc_d[kk].get(tc, np.nan)
                                rec[f"a_{kk}"] = ((ep / a_ema[kk][conf] - 1.0) * 100.0) if np.isfinite(a_ema[kk][conf]) else np.nan
                            sh_pool.append(rec)
                    skip_s = conf + 2

            if i >= skip_l and np.isfinite(lz[i]) and lz[i] > 1.75:
                conf = -1; lo_e = lo[i]
                for j in range(i + 1, min(len(df) - 4, i + 13)):
                    lo_e = min(lo_e, lo[j])
                    if cl[j] > hi[i]: conf = j; break
                if conf >= 0 and atr[conf] > 0:
                    ts_ent = int(ts[conf]) + 1800; k0 = idx5.get(ts_ent)
                    if k0 is not None and ts_ent < TS_DEC05 and k0 < len(ts5) - 10:
                        if rsi[i] > 52.0 and np.isfinite(oi_chg4[i]) and oi_chg4[i] > 0.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i]:
                            ep = float(op5[k0]); at = float(atr[conf]); tc = int(ts[conf])
                            d3 = max(3.0 * at, ep - (lo_e - 0.25 * at))
                            rw, xtw, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "long", ep - d3, mode="USER_TRAIL")
                            rw20, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "long", ep - d3, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                            rec = {"sym": sym, "side": "long", "ts_entry": ts_ent, "xtw": xtw, "rw": rw, "rw20": rw20}
                            for kk in btc_d:
                                rec[f"b_{kk}"] = btc_d[kk].get(tc, np.nan)
                                rec[f"a_{kk}"] = ((ep / a_ema[kk][conf] - 1.0) * 100.0) if np.isfinite(a_ema[kk][conf]) else np.nan
                            lg_pool.append(rec)
                    skip_l = conf + 2

    sb = pd.DataFrame(sh_base)
    print("\n=== BASELINE SHORT (ALL 30m LiqZ>1.75+BOS, WIDE_3A) BY BTC 30m_EMA1597 & H1_EMA1597 ===")
    for col in ("b_m30_1597", "b_h1_1597"):
        bins = [-100, -10, -5, -2, 0.5, 5, 100]
        labels = ["<-10%", "-10..-5%", "-5..-2%", "-2..+0.5%", "+0.5..+5%", ">+5%"]
        g = sb.groupby(pd.cut(sb[col], bins=bins, labels=labels), observed=False).agg(
            n=("rw", "count"), wr=("rw", lambda x: round(100 * (x > 0).mean(), 1) if len(x) else 0),
            avg=("rw", lambda x: round(float(x.mean()), 3) if len(x) else 0), tot=("rw", lambda x: round(float(x.sum()), 1) if len(x) else 0),
        )
        print(f"  --- {col} ---")
        print(g.to_string())

    sp = pd.DataFrame(sh_pool); lp = pd.DataFrame(lg_pool)
    def _c(sc, lc): return pd.concat([sp[sc], lp[lc]], ignore_index=True)

    variants = [
        ("H4_233 BOTH (baseline)",       sp.b_h4_233 <= -5.0,                 (lp.b_h4_233 > 0.5) & (lp.a_h4_233 > 0.5)),
        ("H1_233_BTC + H4_233_A",        sp.b_h1_233 <= -5.0,                 (lp.b_h1_233 > 0.5) & (lp.a_h4_233 > 0.5)),
        ("30m_1597 BOTH (-5/+0.5)",      sp.b_m30_1597 <= -5.0,               (lp.b_m30_1597 > 0.5) & (lp.a_m30_1597 > 0.5)),
        ("30m_1597 BOTH+A_TREND",        (sp.b_m30_1597 <= -5.0) & (sp.a_m30_1597 < 0), (lp.b_m30_1597 > 0.5) & (lp.a_m30_1597 > 0.5)),
        ("30m_1597 Q-EQ",                sp.b_m30_1597 <= eq_thr["m30_1597"][0], (lp.b_m30_1597 > eq_thr["m30_1597"][1]) & (lp.a_m30_1597 > 0.5)),
        ("H1_1597 BOTH (-5/+0.5)",       sp.b_h1_1597 <= -5.0,                (lp.b_h1_1597 > 0.5) & (lp.a_h1_1597 > 0.5)),
        ("H1_1597 Q-EQ",                 sp.b_h1_1597 <= eq_thr["h1_1597"][0], (lp.b_h1_1597 > eq_thr["h1_1597"][1]) & (lp.a_h1_1597 > 0.5)),
        ("15m_1597 BOTH (-5/+0.5)",      sp.b_m15_1597 <= -5.0,               (lp.b_m15_1597 > 0.5) & (lp.a_m15_1597 > 0.5)),
        ("15m_1597 Q-EQ",                sp.b_m15_1597 <= eq_thr["m15_1597"][0], (lp.b_m15_1597 > eq_thr["m15_1597"][1]) & (lp.a_m15_1597 > 0.5)),
        ("30m_1597_BTC + H4_233_A",      sp.b_m30_1597 <= -5.0,               (lp.b_m30_1597 > 0.5) & (lp.a_h4_233 > 0.5)),
        ("H1_1597_BTC + H4_233_A",       sp.b_h1_1597 <= -5.0,                (lp.b_h1_1597 > 0.5) & (lp.a_h4_233 > 0.5)),
        ("H1_233_BTC + 30m_1597_A",      sp.b_h1_233 <= -5.0,                 (lp.b_h1_233 > 0.5) & (lp.a_m30_1597 > 0.5)),
    ]

    print("\n=== C6 PORTFOLIO A/B: EMA1597 (15m/30m/H1) vs EMA233 (H4/H1) — 30m ENTRIES, 5m-EXACT SL-FIRST ===")
    saved = {}
    for nm, sc, lc in variants:
        r = stats_line(nm, _c(sc, lc), use_c6=True)
        if r: saved[nm] = r

    print("\n=== LEG DECOMPOSITION (SHORT vs LONG, C6) ===")
    for nm, sc, lc in [variants[0], variants[1], variants[2], variants[5], variants[7], variants[11]]:
        stats_line(f"  S: {nm[:24]}", sp[sc], use_c6=True)
        stats_line(f"  L: {nm[:24]}", lp[lc], use_c6=True)

    # Render clean comparison PNG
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
        ("H4_233 BOTH (baseline)", "#d97757", 2.3, "-"),
        ("H1_233_BTC + H4_233_A", "#58b382", 2.2, "-"),
        ("30m_1597 BOTH (-5/+0.5)", "#66b3ff", 2.1, "-"),
        ("H1_1597 BOTH (-5/+0.5)", "#c8b07a", 1.8, "--"),
        ("15m_1597 BOTH (-5/+0.5)", "#a78bfa", 1.5, ":"),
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
        ax2.plot(xs, dd, color=col, lw=max(1.2, lw * 0.75), ls=ls)

    ax1.text(pd.Timestamp("2026-02-25", tz="UTC"), ymax * 0.97, "IS (07..03)", color="#b5b1a5", ha="center", va="top", fontsize=8.8, fontweight="bold")
    ax1.text(pd.Timestamp("2026-06-01", tz="UTC"), ymax * 0.97, "VAL (04..07)", color="#d4a056", ha="center", va="top", fontsize=8.8, fontweight="bold")
    ax1.text(pd.Timestamp("2026-10-03", tz="UTC"), ymax * 0.97, "FINAL_OOS (08..12-04)", color="#58b382", ha="center", va="top", fontsize=8.8, fontweight="bold")
    ax1.set_ylim(-25, ymax * 1.12)
    ax1.set_title("EMA1597 (15m / 30m / H1) vs EMA233 (H4 / H1) — 30m Entries, C6, 522d x 19 Assets", fontsize=13.5, fontweight="bold", pad=10)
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
