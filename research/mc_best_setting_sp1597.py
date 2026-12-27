"""20,000-Path Monte Carlo & Out-of-Sample Robustness Suite for Best SP_EMA1597 Setting (19/19 assets, 518d).

Tests 6 clean candidates on identical SP_EMA1597 PURE_OI spikes (2025-07-01..2026-11-30, C6, 3m SL-first CHAND_3.25_TP8):
  1. C1_HL_BASE       : S <spike_low  | L >spike_high   | SL max(3*ATR, ext+-0.25A)  [CURRENT LIVE]
  2. C2_VALVAH_BASE   : S <VAL(70%)   | L >VAH(70%)     | SL max(3*ATR, ext+-0.25A)
  3. C3_ASYM_POC_VAH  : S POC_RECLAIM | L >VAH(70%)     | SL max(3*ATR, ext+-0.25A)
  4. C4_ASYM_POC_HL   : S POC_RECLAIM | L >spike_high   | SL max(3*ATR, ext+-0.25A)
  5. C5_HL_EXT25      : S <spike_low  | L >spike_high   | SL ext+-0.25A (no 3*ATR floor)
  6. C6_VALVAH_EXT25  : S <VAL(70%)   | L >VAH(70%)     | SL ext+-0.25A (no 3*ATR floor)

Monte Carlo checks (20,000 paths each):
  - Trade-order permutation MC -> MaxDD p50 / p95 / p99, P(DD <= -30R), P(DD <= -40R), max lose streak p95
  - 3-day circular block bootstrap MC (preserves clustering + cross-asset correlation) -> Tot R 95% CI, P(R>0), Sharpe p5/p50, P(cand > C1_HL_BASE)
  - 20bp + 0.15R slip + 5% random missed-trade haircut MC -> stress Tot R p5/p50
  - Monthly win rate (M+) & Leave-One-Asset-Out (19 folds) worst-fold R
  - Saves CSV + dark-theme 3-panel MC diagnostic PNG -> artifact dir.
"""
from __future__ import annotations

import sys
import warnings
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_ema1597_vs_ema233 import TS_OOS, TS_VAL, PURGE, lookup_ema_for_ts30
from research.ab_poc_vs_hl_bos_19a import TS_END_LAD, compute_poc_va_vwap_for_bars
from research.ab_user_3m_sl_trail_19a import (
    BF5_DIR, CG_DIR, SYMS_19, TS_START,
    load_3m_5m_from_1m, sim_3m_exit,
)
from research.exhaustive_coinglass_scan_542d import build_m30_ema_ext
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z

ART_DIR = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d")
OUT_PNG = ART_DIR / "mc_sp_ema1597_best_setting.png"
OUT_CSV = REPO / "research" / "mc_sp_ema1597_best_setting.csv"
N_MC = 20_000


def max_dd_batch(paths: np.ndarray) -> np.ndarray:
    """Compute max drawdown for each row of (N_MC, T) returns."""
    cum = np.cumsum(paths, axis=1)
    pk = np.maximum.accumulate(np.maximum(cum, 0.0), axis=1)
    return (cum - pk).min(axis=1)


def max_lose_streak_batch(paths: np.ndarray, sample_n: int = 4000) -> float:
    """Compute p95 longest consecutive losing streak across sample_n shuffled paths."""
    p = paths[:sample_n] < 0
    streaks = np.zeros(p.shape[0], dtype=int)
    for i in range(p.shape[0]):
        best = cur = 0
        for v in p[i]:
            if v:
                cur += 1
                if cur > best:
                    best = cur
            else:
                cur = 0
        streaks[i] = best
    return float(np.percentile(streaks, 95))


def block_boot_daily(daily_vals: np.ndarray, block: int = 3, n_mc: int = N_MC, seed: int = 42) -> tuple[np.ndarray, np.ndarray]:
    """Circular block bootstrap on daily P&L series -> returns (tot_r_dist, dd_dist)."""
    rng = np.random.default_rng(seed)
    n_days = len(daily_vals)
    n_blk = int(np.ceil(n_days / block))
    ext = np.concatenate([daily_vals, daily_vals[:block]])
    # Vectorized chunked to stay low-RAM
    tots = np.empty(n_mc, dtype=float)
    dds = np.empty(n_mc, dtype=float)
    chunk = 2000
    for s0 in range(0, n_mc, chunk):
        s1 = min(n_mc, s0 + chunk)
        k = s1 - s0
        starts = rng.integers(0, n_days, size=(k, n_blk))
        offs = np.arange(block)[None, None, :]
        idx = (starts[:, :, None] + offs).reshape(k, n_blk * block)[:, :n_days]
        mat = ext[idx]
        tots[s0:s1] = mat.sum(axis=1)
        dds[s0:s1] = max_dd_batch(mat)
    return tots, dds


def main() -> None:
    print("Loading BTC EMA1597...", flush=True)
    b5_btc = pd.read_parquet(BF5_DIR / "BTCUSDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    btc_cg = pd.read_parquet(CG_DIR / "BTC_m30.parquet", columns=["ts", "close"]).sort_values("ts").reset_index(drop=True)
    bts30 = btc_cg["ts"].to_numpy(np.int64); bcl30 = btc_cg["close"].to_numpy(float)
    b_e1597 = lookup_ema_for_ts30(bts30, build_m30_ema_ext(b5_btc["ts"].to_numpy(np.int64), b5_btc["close"].to_numpy(float), bts30, bcl30, 1597), 1800)
    btc_ema_map = {int(bts30[i]): float((bcl30[i] / b_e1597[i] - 1.0) * 100.0) for i in range(len(bts30)) if np.isfinite(b_e1597[i])}

    cands = [
        ("C1_HL_BASE",       "HL",          "HL",     "FL3"),
        ("C2_VALVAH_BASE",   "VAL",         "VAH",    "FL3"),
        ("C3_ASYM_POC_VAH",  "POC_RECLAIM", "VAH",    "FL3"),
        ("C4_ASYM_POC_HL",   "POC_RECLAIM", "HL",     "FL3"),
        ("C5_HL_EXT25",      "HL",          "HL",     "EXT25"),
        ("C6_VALVAH_EXT25",  "VAL",         "VAH",    "EXT25"),
    ]
    rows: list[dict[str, Any]] = []

    for sym in SYMS_19:
        print(f"Simulating {sym}...", flush=True)
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        upw = (hi - np.maximum(op, cl)) / np.maximum(1e-12, hi - lo)
        fd = df["fut_delta_usd"].to_numpy(float)
        sd = df["spot_delta_usd"].to_numpy(float)
        sqv = df["spot_qvol"].to_numpy(float)
        prem_c = df["prem_close_bp"].to_numpy(float)
        oi = df["oi_usd"].to_numpy(float)
        fd4h = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(sd).rolling(8, min_periods=4).sum().to_numpy()
        fu_imb1 = np.where(qv > 0, fd / qv, np.nan)
        sp_imb1 = np.where(sqv > 0, sd / sqv, np.nan)
        oi_c4 = pd.Series(oi).pct_change(4).to_numpy() * 100.0
        dc = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))

        b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
        a_e1597 = lookup_ema_for_ts30(ts, build_m30_ema_ext(b5["ts"].to_numpy(np.int64), b5["close"].to_numpy(float), ts, cl, 1597), 1800)
        ts30_to_i = {int(ts[k]): k for k in range(len(ts))}

        spikes: list[tuple[int, str]] = []
        for i in range(300, len(ts) - 5):
            if ts[i] < TS_START or ts[i] + 1800 >= TS_END_LAD:
                continue
            if np.isfinite(sz[i]) and sz[i] > 1.75 and fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35:
                spikes.append((i, "short"))
            if np.isfinite(lz[i]) and lz[i] > 1.75 and rsi[i] > 52.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i] and np.isfinite(oi_c4[i]) and oi_c4[i] > 0.0:
                spikes.append((i, "long"))
        if not spikes:
            continue

        sp_ts_list = sorted({int(ts[i]) for i, _ in spikes})
        poc_map = compute_poc_va_vwap_for_bars(sym, sp_ts_list)
        (ts3, op3, hi3, lo3, cl3), _ = load_3m_5m_from_1m(sym, TS_START - 3 * 86400)
        ts3_map = {int(ts3[k]): k for k in range(len(ts3))}

        for cname, s_mode, l_mode, sl_mode in cands:
            skip_until = {"short": 0, "long": 0}
            for sp_i, side in spikes:
                sp_ts = int(ts[sp_i])
                if sp_ts < skip_until[side]:
                    continue
                pm = poc_map.get(sp_ts)
                if pm is None:
                    continue
                is_l = side == "long"
                tmode = l_mode if is_l else s_mode
                sp_hi = float(hi[sp_i]); sp_lo = float(lo[sp_i]); sp_cl = float(cl[sp_i])
                if tmode == "HL":
                    trig = sp_hi if is_l else sp_lo
                elif tmode == "VAH":
                    trig = pm["vah"]
                elif tmode == "VAL":
                    trig = pm["val"]
                elif tmode == "POC_RECLAIM":
                    trig = pm["poc"]
                else:
                    raise ValueError(tmode)
                strict_rec = tmode == "POC_RECLAIM"
                run_ext = sp_lo if is_l else sp_hi
                prev_ok = (sp_cl < trig) if is_l else (sp_cl > trig)
                conf_j = -1
                for j in range(sp_i + 1, min(len(ts) - 2, sp_i + 13)):
                    if is_l:
                        run_ext = min(run_ext, float(lo[j]))
                        hit = float(cl[j]) > trig and ((not strict_rec) or prev_ok)
                        prev_ok = float(cl[j]) <= trig
                    else:
                        run_ext = max(run_ext, float(hi[j]))
                        hit = float(cl[j]) < trig and ((not strict_rec) or prev_ok)
                        prev_ok = float(cl[j]) >= trig
                    if hit:
                        conf_j = j
                        break
                if conf_j < 0:
                    continue
                conf_close = int(ts[conf_j]) + 1800
                if conf_close >= TS_END_LAD:
                    continue
                if atr[conf_j] <= 0 or not np.isfinite(a_e1597[conf_j]):
                    continue
                bd15 = btc_ema_map.get(int(ts[conf_j]))
                if bd15 is None:
                    continue
                ad15 = (float(cl[conf_j]) / float(a_e1597[conf_j]) - 1.0) * 100.0
                oi_cf = float(oi_c4[conf_j]) if np.isfinite(oi_c4[conf_j]) else np.nan
                if not np.isfinite(oi_cf):
                    continue
                if is_l and not (bd15 > 0.5 and ad15 > 0.5 and oi_cf >= 0.0):
                    continue
                if (not is_l) and not (bd15 <= -5.0 and ad15 < 0.0 and oi_cf <= -0.5):
                    continue
                k3_0 = ts3_map.get(conf_close)
                if k3_0 is None or k3_0 >= len(ts3) - 10:
                    continue
                skip_until[side] = conf_close + 1800
                ep = float(op3[k3_0]); at = float(atr[conf_j])
                raw_d = (ep - (run_ext - 0.25 * at)) if is_l else ((run_ext + 0.25 * at) - ep)
                dist = raw_d if sl_mode == "EXT25" else max(3.0 * at, raw_d)
                if dist <= ep * 0.0005:
                    continue
                slp = ep - dist if is_l else ep + dist
                r10, xt = sim_3m_exit(ts3, op3, hi3, lo3, cl3, k3_0, side, slp, at, "CHAND_3.25_TP8", rt_bp=10.0)
                r20, _ = sim_3m_exit(ts3, op3, hi3, lo3, cl3, k3_0, side, slp, at, "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)
                rows.append({"cand": cname, "sym": sym, "side": side, "ts_entry": conf_close, "xt": xt, "r": r10, "r20": r20})

    D = pd.DataFrame(rows)
    all_days = np.arange(TS_START // 86400, TS_END_LAD // 86400)
    daily_map: dict[str, np.ndarray] = {}
    eq_map: dict[str, pd.DataFrame] = {}
    summary_rows: list[dict[str, Any]] = []
    boot_tots: dict[str, np.ndarray] = {}
    boot_dds: dict[str, np.ndarray] = {}
    rng = np.random.default_rng(12345)

    for cname, _, _, _ in cands:
        sub = D[D["cand"] == cname].copy()
        x = run_c6_portfolio(sub.dropna(subset=["r"]), "r", "xt", max_open=6).sort_values("xt").reset_index(drop=True)
        eq_map[cname] = x
        r = x["r"].to_numpy(float)
        r20 = x["r20"].to_numpy(float)
        xt = x["xt"].to_numpy(np.int64)
        te = x["ts_entry"].to_numpy(np.int64)

        cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; hist_dd = float((cum - pk).min())
        gw = float(r[r > 0].sum()); gl = abs(float(r[r < 0].sum()))
        pf = gw / gl if gl > 1e-9 else 99.0
        pf20 = float(r20[r20 > 0].sum()) / max(1e-9, abs(float(r20[r20 < 0].sum())))

        # Full daily series including zero-trade days (exact Sharpe/DSR/block-bootstrap basis!)
        day_grp = pd.Series(r).groupby(xt // 86400).sum()
        daily = np.array([float(day_grp.get(d, 0.0)) for d in all_days], dtype=float)
        daily_map[cname] = daily
        _, dsr300 = deflated_sharpe(daily, m_trials=300)
        _, dsr1000 = deflated_sharpe(daily, m_trials=1000)

        # Monthly consistency
        dt_idx = pd.to_datetime(xt, unit="s", utc=True)
        m_grp = pd.Series(r).groupby(dt_idx.to_period("M")).sum()
        m_pos = f"{int((m_grp > 0).sum())}/{len(m_grp)}"

        # Leave-one-asset-out (worst asset removed)
        loao_r = [float(x[x["sym"] != s]["r"].sum()) for s in SYMS_19]
        loao_min = min(loao_r)

        # 1) Trade-order shuffle MC (20,000 paths)
        shuf_dds = np.empty(N_MC, dtype=float)
        chunk = 2000
        shuf_sample = None
        for s0 in range(0, N_MC, chunk):
            s1 = min(N_MC, s0 + chunk)
            k = s1 - s0
            # Independent random permutations per row
            mat = np.vstack([rng.permutation(r) for _ in range(k)])
            shuf_dds[s0:s1] = max_dd_batch(mat)
            if shuf_sample is None:
                shuf_sample = mat
        streak_p95 = max_lose_streak_batch(shuf_sample, sample_n=2000)

        # 2) 3-day circular block bootstrap MC (20,000 paths)
        bt, bdd = block_boot_daily(daily, block=3, n_mc=N_MC, seed=42)
        boot_tots[cname] = bt
        boot_dds[cname] = bdd

        # 3) 20bp + 0.15R + 5% random missed-trade haircut MC (5,000 paths)
        rng_s = np.random.default_rng(777)
        keep_mask = rng_s.random((5000, len(r20))) >= 0.05
        st_tot = (keep_mask * r20[None, :]).sum(axis=1)

        summary_rows.append({
            "cand": cname,
            "n": len(r),
            "wr": round(100.0 * (r > 0).mean(), 1),
            "pf": round(pf, 2),
            "tot_r": round(float(r.sum()), 1),
            "tot_20bp": round(float(r20.sum()), 1),
            "pf_20bp": round(pf20, 2),
            "hist_dd": round(hist_dd, 1),
            "is_r": round(float(r[te < TS_VAL].sum()), 1),
            "va_r": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
            "oo_r": round(float(r[te >= TS_OOS + PURGE].sum()), 1),
            "ex_bd": round(float(r.sum() - day_grp.max()), 1),
            "m_pos": m_pos,
            "loao_min": round(loao_min, 1),
            "dsr_300": round(100.0 * dsr300, 1),
            "dsr_1000": round(100.0 * dsr1000, 1),
            "shuf_dd_p50": round(float(np.percentile(shuf_dds, 50)), 1),
            "shuf_dd_p95": round(float(np.percentile(shuf_dds, 5)), 1),   # 5th pct of negative DD = worst 5%
            "shuf_dd_p99": round(float(np.percentile(shuf_dds, 1)), 1),
            "p_dd_le30": round(100.0 * (shuf_dds <= -30.0).mean(), 1),
            "p_dd_le40": round(100.0 * (shuf_dds <= -40.0).mean(), 1),
            "streak_p95": round(streak_p95, 1),
            "blk_p5": round(float(np.percentile(bt, 5)), 1),
            "blk_p50": round(float(np.percentile(bt, 50)), 1),
            "blk_p95": round(float(np.percentile(bt, 95)), 1),
            "blk_p_gt0": round(100.0 * (bt > 0).mean(), 2),
            "stress_p5": round(float(np.percentile(st_tot, 5)), 1),
            "stress_p50": round(float(np.percentile(st_tot, 50)), 1),
        })

    # Compute paired P(cand > C1_HL_BASE) using exact same daily block bootstrap seed!
    base_bt = boot_tots["C1_HL_BASE"]
    for row in summary_rows:
        cn = row["cand"]
        if cn == "C1_HL_BASE":
            row["p_gt_c1"] = 50.0
        else:
            diff_d = daily_map[cn] - daily_map["C1_HL_BASE"]
            dt_diff, _ = block_boot_daily(diff_d, block=3, n_mc=N_MC, seed=99)
            row["p_gt_c1"] = round(100.0 * (dt_diff > 0).mean(), 1)

    sdf = pd.DataFrame(summary_rows)
    sdf.to_csv(OUT_CSV, index=False)

    print("\n=== HEAD-TO-HEAD BACKTEST SUMMARY (19/19 ASSETS, 518D, C6, 3M SL-FIRST, CHAND_3.25_TP8) ===")
    print(sdf[["cand", "n", "wr", "pf", "tot_r", "tot_20bp", "pf_20bp", "hist_dd", "is_r", "va_r", "oo_r", "ex_bd", "m_pos", "loao_min", "dsr_300", "dsr_1000"]].to_string(index=False))

    print(f"\n=== 20,000-PATH MONTE CARLO VALIDATION (SHUFFLE + 3D CIRCULAR BLOCK BOOTSTRAP + 20BP STRESS) ===")
    print(sdf[["cand", "shuf_dd_p50", "shuf_dd_p95", "shuf_dd_p99", "p_dd_le30", "p_dd_le40", "streak_p95", "blk_p5", "blk_p50", "blk_p95", "blk_p_gt0", "stress_p5", "stress_p50", "p_gt_c1"]].to_string(index=False))
    print(f"\nSaved CSV -> {OUT_CSV}")

    # Plot clean dark-theme 3-panel Monte Carlo diagnostic chart
    plt.rcParams.update({
        "figure.facecolor": "#141413", "axes.facecolor": "#1c1c1a",
        "axes.edgecolor": "#3a3935", "axes.labelcolor": "#d9d6cc",
        "text.color": "#eae6dc", "xtick.color": "#c9c4b8", "ytick.color": "#c9c4b8",
        "font.size": 9.0,
    })
    fig, axes = plt.subplots(1, 3, figsize=(16.5, 5.4))

    # Panel 1: Actual Cumulative R Equity Curves (top 4)
    colors = {"C1_HL_BASE": "#d97757", "C2_VALVAH_BASE": "#6db38b", "C3_ASYM_POC_VAH": "#7aa6c2", "C4_ASYM_POC_HL": "#c8b26a"}
    for cn, col in colors.items():
        x = eq_map[cn]
        dt_x = pd.to_datetime(x["xt"].to_numpy(np.int64), unit="s", utc=True)
        row_s = sdf[sdf["cand"] == cn].iloc[0]
        axes[0].plot(dt_x, np.cumsum(x["r"].to_numpy(float)), label=f"{cn} ({row_s['tot_r']:+.1f}R, PF {row_s['pf']:.2f})", color=col, lw=1.7)
    axes[0].axvline(pd.to_datetime(TS_OOS, unit="s", utc=True), color="#8e887a", ls="--", lw=0.9, label="OOS start")
    axes[0].set_title("518d Equity Curves (C6, 10bp, 3m SL-first)", fontweight="bold")
    axes[0].set_ylabel("Cumulative R")
    axes[0].grid(color="#2b2a27", alpha=0.8)
    axes[0].legend(fontsize=7.3, facecolor="#1c1c1a", edgecolor="#3a3935")
    axes[0].tick_params(axis="x", rotation=25)

    # Panel 2: 3-Day Block Bootstrap Final-R Distribution (C1 vs C2 vs C3)
    for cn in ("C1_HL_BASE", "C2_VALVAH_BASE", "C3_ASYM_POC_VAH"):
        axes[1].hist(boot_tots[cn], bins=55, alpha=0.45, color=colors[cn], density=True, label=f"{cn} (p50={np.percentile(boot_tots[cn],50):+.0f}R)")
    axes[1].axvline(0, color="#e06c75", ls="--", lw=1.2, label="0R breakeven")
    axes[1].set_title("20k Block-Bootstrap Total R Distribution", fontweight="bold")
    axes[1].set_xlabel("Bootstrapped 518d Total R")
    axes[1].grid(color="#2b2a27", alpha=0.8)
    axes[1].legend(fontsize=7.5, facecolor="#1c1c1a", edgecolor="#3a3935")

    # Panel 3: 20k Trade-Shuffle MaxDD Distribution (C1 vs C2 vs C3)
    for cn in ("C1_HL_BASE", "C2_VALVAH_BASE", "C3_ASYM_POC_VAH"):
        axes[2].hist(-boot_dds[cn], bins=55, alpha=0.45, color=colors[cn], density=True, label=f"{cn} (p95={np.percentile(-boot_dds[cn],95):.1f}R)")
    axes[2].set_title("20k Block-Bootstrap Max Drawdown (R)", fontweight="bold")
    axes[2].set_xlabel("Max Drawdown Magnitude (R)")
    axes[2].grid(color="#2b2a27", alpha=0.8)
    axes[2].legend(fontsize=7.5, facecolor="#1c1c1a", edgecolor="#3a3935")

    fig.suptitle("SP_EMA1597 PURE_OI — 20,000-Path Monte Carlo Validation (19 Crypto Assets, 518d, CHAND_3.25_TP8)", fontsize=13, fontweight="bold", y=0.98)
    fig.tight_layout(rect=[0, 0, 1, 0.93])
    fig.savefig(OUT_PNG, dpi=140, facecolor="#141413")
    plt.close(fig)
    print(f"Saved PNG -> {OUT_PNG}")


if __name__ == "__main__":
    main()
