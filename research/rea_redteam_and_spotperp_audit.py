"""Step 3: Institutional Red-Team, Regime-Matched Control, Spot-Perp Ablation,
522D Proxy Check, Monthly Breakdown, Portfolio C6 Simulation, Day-Clustered CI95, exTopD & DSR.

Zero OOS peeking during calibration. Tests exact 5m intrabar SL-first fills across:
  1. 105D/75D Overlap (2026-09-22 .. 2026-12-04, 5m-exact) + Pure Forward Extension (2026-12-05 .. 2026-12-21, 30m SL-first noted separately).
  2. 522D Deep Universe (2025-07-01 .. 2026-12-04, 22 assets x 5m-exact) with 17-month ledger, Portfolio C6, 20bp+0.15R stress, CI95, exTopD, DSR.
"""
from __future__ import annotations

import glob
import math
import sys
import time
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import norm
from sklearn.ensemble import ExtraTreesClassifier
from sklearn.impute import SimpleImputer
from sklearn.pipeline import make_pipeline

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.rea_pareto_reversal_frontier import (
    BF5_DIR,
    CG_DIR,
    CTX_DIR,
    PARQUET,
    PURGE,
    SD_DIR,
    TS_105_SPLIT,
    TS_OOS,
    TS_VAL,
    compute_strict_causal_waves,
    enrich_522d_structural_features,
)
from research.rea_reversal_70wr_lab import compute_atr14, compute_ema, fast_posmed_z, sim_5m_exit

TS_1205 = int(pd.Timestamp("2026-12-05T00:00:00Z").timestamp())


def day_bootstrap_ci(days: np.ndarray, vals: np.ndarray, n_boot: int = 4000, seed: int = 42) -> tuple[float, float, float, float]:
    """Return (ci_lo, ci_hi, ex_top_day_tot, per_day_sharpe_ann)."""
    valid = np.isfinite(vals)
    days = days[valid]; vals = vals[valid]
    if len(vals) < 10:
        return 0.0, 0.0, float(vals.sum()), 0.0
    s = pd.Series(vals).groupby(days).sum()
    dvals = s.to_numpy(float)
    nd = len(dvals)
    ex_top = float(vals.sum() - float(np.max(dvals))) if nd > 1 else float(vals.sum())
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, nd, size=(n_boot, nd))
    means = dvals[idx].mean(axis=1)
    lo = float(np.percentile(means, 2.5))
    hi = float(np.percentile(means, 97.5))
    sr = float(dvals.mean() / max(1e-9, dvals.std(ddof=1)) * math.sqrt(365.0)) if nd > 2 else 0.0
    return lo, hi, ex_top, sr


def deflated_sharpe(dvals: np.ndarray, m_trials: int = 65) -> tuple[float, float]:
    """Bailey & Lopez de Prado DSR on daily P&L series assuming M independent trials."""
    if len(dvals) < 15 or np.std(dvals, ddof=1) <= 1e-9:
        return 0.0, 0.0
    sr_hat = float(np.mean(dvals) / np.std(dvals, ddof=1))  # non-annualized daily SR
    T = len(dvals)
    skew = float(pd.Series(dvals).skew())
    kurt = float(pd.Series(dvals).kurt()) + 3.0  # Pearson kurtosis
    emc = 0.5772156649
    sr0 = math.sqrt(1.0 / max(1, T)) * 0.0  # wait: E[max(Z)] under H0 scaled by sqrt(V[SR]) = sqrt(1/T) roughly:
    z1 = norm.ppf(1.0 - 1.0 / max(2, m_trials))
    z2 = norm.ppf(1.0 - 1.0 / (max(2, m_trials) * math.e))
    e_max_z = (1.0 - emc) * z1 + emc * z2
    sr_bench = e_max_z * math.sqrt(1.0 / max(1, T - 1))
    denom = math.sqrt(max(1e-9, (1.0 - skew * sr_hat + ((kurt - 1.0) / 4.0) * sr_hat * sr_hat) / max(1, T - 1)))
    dsr_p = float(norm.cdf((sr_hat - sr_bench) / denom))
    return float(sr_hat * math.sqrt(365.0)), dsr_p


def run_c6_portfolio(events_df: pd.DataFrame, r_col: str, exit_ts_col: str, max_open: int = 6) -> pd.DataFrame:
    """Apply chronological Portfolio C6 cap (max_open=6 globally, max 1 active position per sym)."""
    if len(events_df) == 0:
        return events_df
    ev = events_df.dropna(subset=[r_col]).sort_values("ts_entry").reset_index(drop=True)
    open_list: list[tuple[str, int]] = []  # (sym, exit_ts)
    keep = []
    for idx, row in ev.iterrows():
        t = int(row["ts_entry"])
        sym = str(row["sym"])
        open_list = [(s, xt) for (s, xt) in open_list if xt > t]
        if len(open_list) >= max_open:
            continue
        if any(s == sym for (s, _) in open_list):
            continue
        xt = int(row[exit_ts_col]) if exit_ts_col in ev.columns and np.isfinite(row[exit_ts_col]) else (t + 4 * 3600)
        open_list.append((sym, xt))
        keep.append(idx)
    return ev.loc[keep].reset_index(drop=True)


def report_redteam_block(name: str, sub: pd.DataFrame, *, r_col: str = "ru", r2_col: str = "rs", r20_col: str = "ru20", exit_ts_col: str = "xt", m_trials: int = 65) -> None:
    if len(sub) < 5:
        print(f"  {name:34s} | n={len(sub):3d} (sparse)")
        return
    r = sub[r_col].to_numpy(float)
    r2 = sub[r2_col].to_numpy(float)
    r20 = sub[r20_col].to_numpy(float)
    days = (sub["ts_entry"].to_numpy(np.int64) // 86400)
    gw = float(r[r > 0].sum()); gl = abs(float(r[r < 0].sum()))
    pf = gw / gl if gl > 1e-9 else 99.0
    ci_lo, ci_hi, ex_top, sr_ann = day_bootstrap_ci(days, r)
    dvals = pd.Series(r).groupby(days).sum().to_numpy(float)
    _, dsr_p = deflated_sharpe(dvals, m_trials=m_trials)
    sym_pos = int((sub.groupby("sym")[r_col].sum() > 0).sum())
    sym_tot = int(sub["sym"].nunique())

    # Portfolio C6 subset
    c6 = run_c6_portfolio(sub, r_col, exit_ts_col, max_open=6)
    rc6 = c6[r_col].to_numpy(float)
    pf_c6 = rc6[rc6 > 0].sum() / max(1e-9, abs(rc6[rc6 < 0].sum())) if len(rc6) else 0.0
    print(
        f"  {name:34s} | n={len(r):4d} WR={100*(r>0).mean():4.1f}%(2R:{100*(r2>0).mean():4.1f}%) avg={r.mean():+.3f}R PF={pf:4.2f} tot={r.sum():+6.1f}R "
        f"| 20bp={r20.mean():+.3f} | exTopD={ex_top:+5.1f}R | dayCI=[{ci_lo:+.2f},{ci_hi:+.2f}] DSR={100*dsr_p:4.1f}% Syms={sym_pos}/{sym_tot} "
        f"| C6:n={len(rc6):3d},WR={100*(rc6>0).mean():4.1f}%,avg={rc6.mean():+.3f},PF={pf_c6:4.2f},tot={rc6.sum():+5.1f}R"
    )


def test1_regime_matched_spotperp_ablation(cache5: dict[str, dict[str, Any]]) -> None:
    print("\n=== TEST 1: REGIME-MATCHED ABLATION (EXACT SAME WINDOW 2026-09-22..2026-12-04 & ASSETS, 5M-EXACT SL-FIRST) ===", flush=True)
    sd_syms = sorted(Path(p).name.replace("_m30.parquet", "") for p in glob.glob(str(SD_DIR / "*_m30.parquet")))
    overlap = [s for s in sd_syms if s in cache5 and (CTX_DIR / f"{s}_ctx_m30.parquet").exists()]
    print(f"Overlap assets with REAL CG_CTX + CG_SPOT_DELTA + BF_5M: {len(overlap)} ({overlap})")

    all_recs: list[dict[str, Any]] = []
    fwd_recs: list[dict[str, Any]] = []  # untouched 2026-12-05 .. 2026-12-21 (30m SL-first noted!)

    for sym in overlap:
        c = pd.read_parquet(CTX_DIR / f"{sym}_ctx_m30.parquet").sort_values("ts").drop_duplicates("ts")
        l = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet", columns=["ts", "short_liq_usd", "long_liq_usd"]).sort_values("ts").drop_duplicates("ts")
        s = pd.read_parquet(SD_DIR / f"{sym}_m30.parquet", columns=["ts", "spot_delta_usd"]).sort_values("ts").drop_duplicates("ts")
        m = c.merge(l, on="ts", how="inner").merge(s, on="ts", how="inner").sort_values("ts").reset_index(drop=True)
        if len(m) < 400: continue

        ts = m["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [m[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = m["short_liq_usd"].to_numpy(float), m["long_liq_usd"].to_numpy(float)
        fd, sd_usd, prem = m["fut_delta_usd"].to_numpy(float), m["spot_delta_usd"].to_numpy(float), m["prem_close_bp"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        fd4h = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(sd_usd).rolling(8, min_periods=4).sum().to_numpy()
        rng = np.maximum(1e-12, hi - lo)
        upw = (hi - np.maximum(op, cl)) / rng
        dnw = (np.minimum(op, cl) - lo) / rng
        be = np.abs(cl - op) / rng

        h4_b = ts // 14400
        hg = pd.DataFrame({"hb": h4_b, "cl": cl}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
        emap = dict(zip(hg["hb"].to_numpy(np.int64), compute_ema(hg["cl"].to_numpy(float), 233)))
        e233 = np.array([emap.get(int(b) - 1, np.nan) for b in h4_b], float)
        s_qv = pd.Series(np.log1p(np.maximum(0.0, qv)))
        vz = ((s_qv - s_qv.rolling(48, min_periods=24).mean().shift(1)) / s_qv.rolling(48, min_periods=24).std().shift(1).clip(lower=0.15)).to_numpy(float)

        c5 = cache5[sym]
        op5, hi5, lo5, cl5, ts5, idx5 = c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], c5["idx5"]

        # Scan every 30m Short LiqZ > 1.75 + BOS (record all features at signal time for strict ablation!)
        skip_s = -1; skip_l = -1
        for i in range(290, len(m) - 16):
            # Track 2nd-candle engulfing separately too
            if i >= skip_s and np.isfinite(sz[i]) and sz[i] > 1.75:
                conf = -1; hi_e = hi[i]
                for j in range(i + 1, min(len(m) - 4, i + 13)):
                    hi_e = max(hi_e, hi[j])
                    if cl[j] < lo[i]:
                        conf = j; break
                if conf >= 0 and atr[conf] > 0:
                    ts_ent = int(ts[conf]) + 1800
                    k0 = idx5.get(ts_ent)
                    at = float(atr[conf])
                    if k0 is not None and k0 < len(ts5) - 10 and ts_ent < TS_1205:
                        ep = float(op5[k0])
                        d_std = max(2.0 * at, min(4.5 * at, (hi_e + 0.25 * at) - ep))
                        d_w3 = max(3.0 * at, (hi_e + 0.25 * at) - ep)
                        ru, xt, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", ep + d_std, mode="USER_TRAIL")
                        rs, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", ep + d_std, mode="STRICT_2R")
                        ru20, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", ep + d_std, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                        rw, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", ep + d_w3, mode="USER_TRAIL")
                        # Next 4h & 12h forward reversal direction
                        fut4 = -(cl[min(len(m)-1, conf+9)] / ep - 1.0) * 100.0
                        all_recs.append({
                            "sym": sym, "side": "short", "ts_entry": ts_ent, "xt": xt,
                            "sz": float(sz[i]), "trend": int(np.isfinite(e233[conf]) and ep < e233[conf]),
                            "fd_pos": int(fd4h[i] > 0), "sd_neg": int(sd4h[i] < 0), "prem_neg": int(prem[i] < 0),
                            "prem_conf_neg": int(prem[conf] < 0), "wick35": int(upw[i] >= 0.35),
                            "ru": ru, "rs": rs, "ru20": ru20, "rw": rw, "fut4": fut4,
                        })
                    elif ts_ent >= TS_1205:
                        # Pure Dec 5 .. Dec 21 extension (30m SL-first!)
                        ep = float(op[conf + 1]); d_std = max(2.0 * at, min(4.5 * at, (hi_e + 0.25 * at) - ep))
                        sl0 = ep + d_std; mx_r = 0.0; ru30 = np.nan; rs30 = np.nan; sgn = -1.0; cost_r = (0.001 * ep) / d_std
                        tp2 = ep - 2.0 * d_std
                        for kk in range(conf + 1, min(len(m), conf + 241)):
                            bh, bl = float(hi[kk]), float(lo[kk])
                            if bh >= sl0:
                                ru30 = ((sl0 - ep) * sgn) / d_std - 0.10 - cost_r
                                if np.isnan(rs30): rs30 = -1.10 - cost_r
                                break
                            if bl <= tp2 and np.isnan(rs30): rs30 = 2.0 - cost_r
                            br = ((ep - bl)) / d_std
                            if br > mx_r: mx_r = br
                            if mx_r >= 2.0: sl0 = min(sl0, ep - max(0.5, mx_r - 0.5) * d_std)
                            elif mx_r >= 1.5: sl0 = min(sl0, ep - 0.5 * d_std)
                        if np.isnan(ru30): ru30 = ((ep - cl[min(len(m)-1, conf+240)]) / d_std) - cost_r
                        if np.isnan(rs30): rs30 = ru30
                        fwd_recs.append({
                            "sym": sym, "ts_entry": ts_ent, "xt": ts_ent + 4*3600,
                            "trend": int(np.isfinite(e233[conf]) and ep < e233[conf]),
                            "fd_pos": int(fd4h[i] > 0), "sd_neg": int(sd4h[i] < 0), "prem_neg": int(prem[i] < 0),
                            "ru": ru30, "rs": rs30, "ru20": ru30 - cost_r,
                        })
                    skip_s = conf + 2

            # Also test symmetric LONG Mirror inside same exact overlap
            if i >= skip_l and np.isfinite(lz[i]) and lz[i] > 1.75:
                conf = -1; lo_e = lo[i]
                for j in range(i + 1, min(len(m) - 4, i + 13)):
                    lo_e = min(lo_e, lo[j])
                    if cl[j] > hi[i]:
                        conf = j; break
                if conf >= 0 and atr[conf] > 0:
                    ts_ent = int(ts[conf]) + 1800
                    k0 = idx5.get(ts_ent)
                    at = float(atr[conf])
                    if k0 is not None and k0 < len(ts5) - 10 and ts_ent < TS_1205:
                        ep = float(op5[k0])
                        d_std = max(2.0 * at, min(4.5 * at, ep - (lo_e - 0.25 * at)))
                        ru, xt, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "long", ep - d_std, mode="USER_TRAIL")
                        rs, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "long", ep - d_std, mode="STRICT_2R")
                        ru20, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "long", ep - d_std, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                        all_recs.append({
                            "sym": sym, "side": "long", "ts_entry": ts_ent, "xt": xt,
                            "sz": float(lz[i]), "trend": int(np.isfinite(e233[conf]) and ep > e233[conf]),
                            "fd_pos": int(fd4h[i] < 0), "sd_neg": int(sd4h[i] > 0), "prem_neg": int(prem[i] > 0),
                            "prem_conf_neg": int(prem[conf] < 0), "wick35": int(dnw[i] >= 0.35),
                            "ru": ru, "rs": rs, "ru20": ru20, "rw": ru, "fut4": (cl[min(len(m)-1, conf+9)] / ep - 1.0) * 100.0,
                        })
                    skip_l = conf + 2

    df = pd.DataFrame(all_recs)
    sh = df[df["side"] == "short"].copy()
    lg = df[df["side"] == "long"].copy()

    print("\n--- SHORT REGIME-MATCHED ABLATION (ALL 5M-EXACT OVERLAP 2026-09-22..2026-12-04) ---")
    ablations = [
        ("0. BASE_SHORT (sz>1.75+BOS)", np.ones(len(sh), bool)),
        ("1. BASE_SHORT + H4_TREND", sh["trend"] == 1),
        ("2. BASE + fd4h>0 (PerpBuy)", sh["fd_pos"] == 1),
        ("3. BASE + sd4h<0 (SpotSell)", sh["sd_neg"] == 1),
        ("4. BASE + prem<0 (PerpDisc)", sh["prem_neg"] == 1),
        ("5. SPOTPERP_DIV ONLY (fd>0,sd<0)", (sh["fd_pos"] == 1) & (sh["sd_neg"] == 1)),
        ("6. SPOTPERP + PREM<0 (ALL)", (sh["fd_pos"] == 1) & (sh["sd_neg"] == 1) & (sh["prem_neg"] == 1)),
        ("6b. SPOTPERP + PREM<0 [IS]", (sh["fd_pos"] == 1) & (sh["sd_neg"] == 1) & (sh["prem_neg"] == 1) & (sh["ts_entry"] < TS_105_SPLIT)),
        ("6c. SPOTPERP + PREM<0 [OOS]", (sh["fd_pos"] == 1) & (sh["sd_neg"] == 1) & (sh["prem_neg"] == 1) & (sh["ts_entry"] >= TS_105_SPLIT + PURGE)),
        ("7. SPOTPERP + PREM<0 + TREND", (sh["fd_pos"] == 1) & (sh["sd_neg"] == 1) & (sh["prem_neg"] == 1) & (sh["trend"] == 1)),
        ("8. SPOTPERP + PREM<0 + WICK35", (sh["fd_pos"] == 1) & (sh["sd_neg"] == 1) & (sh["prem_neg"] == 1) & (sh["wick35"] == 1)),
        ("9. COMPLEMENT (NOT SPOTPERP+PREM)", ~((sh["fd_pos"] == 1) & (sh["sd_neg"] == 1) & (sh["prem_neg"] == 1))),
    ]
    for nm, msk in ablations:
        sub = sh[msk].copy()
        report_redteam_block(nm, sub, m_trials=12)

    print("\n--- SPOTPERP+PREM WIDE STOP >=3.0A & 4H FORWARD DIRECTION ACCURACY ---")
    sp_sub = sh[(sh["fd_pos"] == 1) & (sh["sd_neg"] == 1) & (sh["prem_neg"] == 1)]
    non_sp = sh[~((sh["fd_pos"] == 1) & (sh["sd_neg"] == 1) & (sh["prem_neg"] == 1))]
    print(f"  SPOTPERP+PREM SL>=3.0A: n={len(sp_sub)} WR={100*(sp_sub['rw']>0).mean():.1f}% avg={sp_sub['rw'].mean():+.3f}R | 4hDirWR={100*(sp_sub['fut4']>0).mean():.1f}% (avg={sp_sub['fut4'].mean():+.2f}%)")
    print(f"  COMPLEMENT    SL>=3.0A: n={len(non_sp)} WR={100*(non_sp['rw']>0).mean():.1f}% avg={non_sp['rw'].mean():+.3f}R | 4hDirWR={100*(non_sp['fut4']>0).mean():.1f}% (avg={non_sp['fut4'].mean():+.2f}%)")

    print("\n--- LONG MIRROR (lz>1.75 + BOS) IN SAME WINDOW ---")
    for nm, msk in [
        ("0. BASE_LONG (lz>1.75+BOS)", np.ones(len(lg), bool)),
        ("1. LONG + H4_TREND + SpotBuy+PerpSell", (lg["trend"] == 1) & (lg["fd_pos"] == 1) & (lg["sd_neg"] == 1)),
    ]:
        report_redteam_block(nm, lg[msk].copy(), m_trials=12)

    if len(fwd_recs) > 0:
        fdf = pd.DataFrame(fwd_recs)
        print(f"\n--- UNTOUCHED FORWARD EXTENSION (2026-12-05 .. 2026-12-21, NOTE: 30M SL-FIRST BARS ONLY) ---")
        report_redteam_block("DEC05-21 BASE_SHORT", fdf, r2_col="rs", r20_col="ru20", m_trials=12)
        report_redteam_block("DEC05-21 SPOTPERP+PREM<0", fdf[(fdf["fd_pos"] == 1) & (fdf["sd_neg"] == 1) & (fdf["prem_neg"] == 1)].copy(), r2_col="rs", r20_col="ru20", m_trials=12)


def test2_522d_monthly_and_survivor_redteam(df: pd.DataFrame, cache5: dict[str, dict[str, Any]]) -> None:
    print("\n=== TEST 2: 522D (22 ASSETS x 17 MONTHS, 5M-EXACT) SURVIVOR RED-TEAM, C6 PORTFOLIO, CI95, exTopD & DSR ===", flush=True)

    # First attach exact exit_ts AND 4h fut_delta_4h + 20bp+0.15R stress onto 30m events
    ts_map_fd4h: dict[tuple[str, int], float] = {}
    for sym in sorted(df["sym"].unique()):
        c5 = cache5[sym]
        # Compute 4h fut delta proxy directly from 5m BF5 already on disk? Wait: reload minimal columns from BF5 for fd4h!
        b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "quote_volume", "taker_buy_quote_vol"]).sort_values("ts").drop_duplicates("ts")
        b5["t30"] = (b5["ts"].to_numpy(np.int64) // 1800) * 1800
        b5["d5"] = 2.0 * b5["taker_buy_quote_vol"] - b5["quote_volume"]
        g30 = b5.groupby("t30")["d5"].sum().sort_index()
        fd4h_s = g30.rolling(8, min_periods=4).sum()
        for t, val in fd4h_s.items():
            ts_map_fd4h[(sym, int(t))] = float(val) if np.isfinite(val) else 0.0

    sub30 = df[df["bos_tf"] == "30m"].copy().reset_index(drop=True)
    sub30["fd4h"] = [ts_map_fd4h.get((str(r["sym"]), int(r["ts_spk"])), np.nan) for _, r in sub30.iterrows()]
    sub30["month"] = pd.to_datetime(sub30["ts_entry"], unit="s", utc=True).dt.strftime("%Y-%m")
    sub30["vwap_ext"] = np.where(sub30["side"] == "short", sub30["hi_vwz"], -sub30["lo_vwz"])
    sub30["conf_flip_s"] = np.where(sub30["side"] == "short", -sub30["conf_d_imb"], sub30["conf_d_imb"])

    # Compute exact exit_ts AND W3 (SL>=3.0*ATR) + 20bp+0.15R stress for all sub30 rows!
    xt_std = np.zeros(len(sub30), dtype=np.int64)
    ru20_15 = np.full(len(sub30), np.nan)
    rw3 = np.full(len(sub30), np.nan)
    rw3_s2 = np.full(len(sub30), np.nan)
    rw3_20 = np.full(len(sub30), np.nan)
    xt_w3 = np.zeros(len(sub30), dtype=np.int64)

    for idx, ev in sub30.iterrows():
        c5 = cache5[str(ev["sym"])]
        k0 = int(ev["k0_5m"]); at = float(ev["atr30_s"])
        if k0 < 0 or not (at > 0): continue
        ep = float(c5["op5"][k0]); side = str(ev["side"]); is_s = side == "short"
        raw_d = ((ev["hi_spk"] + 0.25 * at) - ep) if is_s else (ep - (ev["lo_spk"] - 0.25 * at))
        d2 = max(2.0 * at, min(4.5 * at, raw_d))
        d3 = max(3.0 * at, raw_d)
        _, xt, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, side, ep + (d2 if is_s else -d2), mode="USER_TRAIL")
        r20, _, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, side, ep + (d2 if is_s else -d2), mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
        w3u, xtw, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, side, ep + (d3 if is_s else -d3), mode="USER_TRAIL")
        w3s, _, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, side, ep + (d3 if is_s else -d3), mode="STRICT_2R")
        w320, _, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, side, ep + (d3 if is_s else -d3), mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
        xt_std[idx] = xt; ru20_15[idx] = r20
        rw3[idx] = w3u; rw3_s2[idx] = w3s; rw3_20[idx] = w320; xt_w3[idx] = xtw

    sub30["xt_std"] = xt_std; sub30["ru20_15"] = ru20_15
    sub30["rw3"] = rw3; sub30["rw3_s2"] = rw3_s2; sub30["rw3_20"] = rw3_20; sub30["xt_w3"] = xt_w3

    # Fit causal ExtraT_d4 strictly on IS Shorts to attach p_extrat without leakage!
    feat_cols = [
        "liq_z", "opp_liq_z", "s_vs_l", "ex_cnt", "vol_z", "d_e233", "rsi",
        "vwap_z_spk", "hi_vwz", "lo_vwz", "spk_wick", "spk_body_eff", "spk_clv",
        "spk_rev_color", "spk_rng_atr", "sweep24", "sweep12", "new_ext24", "new_ext48",
        "ret4", "ret16", "ret48", "fund_bp", "d_imb_spk", "cvd_div12", "cvd_div24",
        "cvd_div48", "intra_cvd_div", "cvd_z24_15", "poc_trapped", "fp_any", "fp_div",
        "fp_abs", "fp_trap", "fp_imb_rev", "vpin_rk", "avg_sz_rk", "oi_chg1", "oi_chg4",
        "oi_chg8", "top_ls", "glob_ls", "tkr_ls", "smart_div4", "btc_r30", "btc_r4h",
        "btc_de233", "mkt_imb24", "bos_bars", "risk_pct", "cost_r", "conf_d_imb",
        "conf_oi1", "conf_tkr", "conf_be", "conf_r0b",
        "c_wave_spk2h", "c_wave_ent2h", "c_wave_net2h", "btc_same_2h",
        "wf_p_dist", "wf_r1_dist", "wf_sw", "pdh_sw", "atrp60", "vr8", "kurt48",
    ]
    sh30 = sub30[sub30["side"] == "short"].copy()
    is_sh = sh30[sh30["ts_entry"] < TS_VAL]
    va_sh = sh30[(sh30["ts_entry"] >= TS_VAL + PURGE) & (sh30["ts_entry"] < TS_OOS)]
    oo_sh = sh30[sh30["ts_entry"] >= TS_OOS + PURGE]
    mdl = make_pipeline(SimpleImputer(strategy="median"), ExtraTreesClassifier(n_estimators=250, max_depth=4, min_samples_leaf=80, random_state=42, n_jobs=-1))
    mdl.fit(is_sh[feat_cols].to_numpy(float), (is_sh["r_utr"].to_numpy(float) > 0).astype(int))
    sh30["p_et"] = mdl.predict_proba(sh30[feat_cols].to_numpy(float))[:, 1]
    thr90 = float(np.percentile(sh30.loc[va_sh.index, "p_et"], 90))
    thr80 = float(np.percentile(sh30.loc[va_sh.index, "p_et"], 80))

    lg30 = sub30[sub30["side"] == "long"].copy()

    # Define finalist masks
    cand_rules = [
        ("S_BASE_ALL", sh30, np.ones(len(sh30), bool), "r_utr", "r_s2r", "ru20_15", "xt_std"),
        ("S_TREND_BASE (E233<0,VZ>=1.5,VW>=1.1,F>=0)", sh30, (sh30["d_e233"]<0)&(sh30["vol_z"]>=1.5)&(sh30["vwap_ext"]>=1.1)&((sh30["fund_bp"].isna())|(sh30["fund_bp"]>=0)), "r_utr", "r_s2r", "ru20_15", "xt_std"),
        ("S_TREND_BASE [WIDE_3A]", sh30, (sh30["d_e233"]<0)&(sh30["vol_z"]>=1.5)&(sh30["vwap_ext"]>=1.1)&((sh30["fund_bp"].isna())|(sh30["fund_bp"]>=0)), "rw3", "rw3_s2", "rw3_20", "xt_w3"),
        ("S_FUND_DISC_FD4H (fd4h>0, fund<=-0.5bp)", sh30, (sh30["fd4h"]>0)&(sh30["fund_bp"]<=-0.5), "r_utr", "r_s2r", "ru20_15", "xt_std"),
        ("S_FUND_DISC_FD4H [WIDE_3A]", sh30, (sh30["fd4h"]>0)&(sh30["fund_bp"]<=-0.5), "rw3", "rw3_s2", "rw3_20", "xt_w3"),
        ("S_ExtraT_TOP20 [WIDE_3A]", sh30, sh30["p_et"] >= thr80, "rw3", "rw3_s2", "rw3_20", "xt_w3"),
        ("S_ExtraT_TOP10 [WIDE_3A]", sh30, sh30["p_et"] >= thr90, "rw3", "rw3_s2", "rw3_20", "xt_w3"),
        ("L_UPTREND_PULLBACK [STD]", lg30, (lg30["d_e233"]>0.5)&(lg30["btc_de233"]>0)&(lg30["rsi"]>52)&(lg30["oi_chg4"]>0), "r_utr", "r_s2r", "ru20_15", "xt_std"),
        ("L_UPTREND_PULLBACK [WIDE_3A]", lg30, (lg30["d_e233"]>0.5)&(lg30["btc_de233"]>0)&(lg30["rsi"]>52)&(lg30["oi_chg4"]>0), "rw3", "rw3_s2", "rw3_20", "xt_w3"),
    ]

    for nm, base_df, msk, rc, r2c, r20c, xtc in cand_rules:
        s_all = base_df[msk].copy()
        print(f"\n--- {nm} ---")
        for sp_n, sp_m in [
            ("IS", s_all["ts_entry"] < TS_VAL),
            ("VAL", (s_all["ts_entry"] >= TS_VAL + PURGE) & (s_all["ts_entry"] < TS_OOS)),
            ("FINAL_OOS", s_all["ts_entry"] >= TS_OOS + PURGE),
            ("VAL+OOS (NON-IS)", s_all["ts_entry"] >= TS_VAL + PURGE),
        ]:
            report_redteam_block(f"  {sp_n}", s_all[sp_m].copy(), r_col=rc, r2_col=r2c, r20_col=r20c, exit_ts_col=xtc, m_trials=65)

    # Monthly P&L Regime Audit across ALL 17 months (why did VAL struggle while FINAL_OOS won?)
    print("\n--- 17-MONTH REGIME P&L AUDIT (S_BASE, S_TREND_BASE[W3], S_FUND_DISC_FD4H[W3], L_UPTREND_PB[W3]) ---")
    months = sorted(sub30["month"].unique())
    for m in months:
        sb = sh30[sh30["month"] == m]
        st = sh30[(sh30["month"] == m) & (sh30["d_e233"]<0)&(sh30["vol_z"]>=1.5)&(sh30["vwap_ext"]>=1.1)&((sh30["fund_bp"].isna())|(sh30["fund_bp"]>=0))]
        sf = sh30[(sh30["month"] == m) & (sh30["fd4h"]>0)&(sh30["fund_bp"]<=-0.5)]
        sl = lg30[(lg30["month"] == m) & (lg30["d_e233"]>0.5)&(lg30["btc_de233"]>0)&(lg30["rsi"]>52)&(lg30["oi_chg4"]>0)]
        btc_m = float(sb["btc_de233"].median()) if len(sb) else 0.0
        print(
            f"  {m} (BTC_de233_med={btc_m:+5.1f}%) | "
            f"S_BASE:n={len(sb):3d},WR={100*(sb['r_utr']>0).mean():4.1f}%,tot={sb['r_utr'].sum():+6.1f}R | "
            f"S_TREND_W3:n={len(st):3d},tot={st['rw3'].sum():+5.1f}R | "
            f"S_FD4H_FNEG_W3:n={len(sf):3d},WR={100*(sf['rw3']>0).mean() if len(sf) else 0:4.1f}%,tot={sf['rw3'].sum():+5.1f}R | "
            f"L_PB_W3:n={len(sl):3d},WR={100*(sl['rw3']>0).mean() if len(sl) else 0:4.1f}%,tot={sl['rw3'].sum():+5.1f}R"
        )


def main() -> None:
    t0 = time.time()
    raw = pd.read_parquet(PARQUET)
    df = compute_strict_causal_waves(raw)
    df, aux = enrich_522d_structural_features(df)
    cache5 = aux["cache5"]
    print(f"Prepared 522D cache & causal waves in {time.time()-t0:.1f}s", flush=True)
    test1_regime_matched_spotperp_ablation(cache5)
    test2_522d_monthly_and_survivor_redteam(df, cache5)


if __name__ == "__main__":
    main()
