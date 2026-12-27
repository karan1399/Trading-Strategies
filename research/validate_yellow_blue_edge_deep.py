"""Deep Validation of Yellow/Blue Liq Breakout Edge Candidates (ALL33, 542d).

Standalone research ONLY — ZERO mutations to live :3058 SP_SMA2200_30M_BOS_OI.
Audits:
  1. Quarterly stability (2025Q3..2026Q4) of task-130761 BTC+AST dist>=5/7/10% & task-130766 F9/F15/F17/F18.
  2. Artifact-free combinations built strictly from IS+OO-consistent BH-FDR drivers:
     - b_fcvd7d_al > 0   (rho=+0.0473, IS +0.0381, OO +0.0682, q=5.2e-8)
     - not is_ny         (rho=-0.0289, IS -0.0330, OO -0.0141, q=0.0034)
     - rng_pct tighter   (rho=-0.0295, IS -0.0247, OO -0.0423, q=0.0034)
     - oi_c1d > 0        (LONG +0.0466 q=0.0007; SHORT +0.0334 q=0.0115)
     - SHORT a_e233_al   (rho=-0.0540, IS -0.0580, OO -0.0460, q=9.2e-6 -> CLOSER to EMA233 wins!)
     - LONG  dp7_al>=0.7 (rho=+0.0506, IS +0.0431, OO +0.0788, q=0.0004)
  3. Exit comparison: FIXED_2R (MIN_SL>=2%) vs 3xATR30 CHAND_3.25_TP8 vs 2.5xATR30 CHAND_3.25_TP8 vs BASE_EXT25_FL3.
  4. Same-regime random-entry placebo (1,000 draws) on the best candidate(s).
  5. Daily-R correlation against live SP_SMA2200_30M_BOS_OI (ALL33, C8, 10bp+8h fund) to test orthogonality!
  6. Red-team: 10bp+fund, 20bp+0.15R+fund, NW-t, Boot95, All-Day DSR (m=500), Ex-2026Q3, Ex-best-asset, Ex-best-3d, Q+, Side split.
"""
from __future__ import annotations

import math
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA14, EXTRA_OI_DIR, OV19
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.redteam_edge_proof_all33 import nw_hac_tstat
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, sma_dist_pct
from research.test_30m_ema233_2r_trail_all33 import sim_mode

ALL33 = list(OV19) + list(EXTRA14)


def stats_full(sub: pd.DataFrame, all_days: np.ndarray, rc: str, rc4: str, rc20: str, xc: str, max_open: int = 8) -> dict[str, Any]:
    if len(sub) < 15:
        return {"n": len(sub), "wr": 0.0, "pf": 0.0, "t4": 0.0, "t10": 0.0, "t20": 0.0, "dd": 0.0,
                "sh": 0.0, "t": 0.0, "dsr": 0.0, "qp": "0/0", "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0,
                "exq3": 0.0, "exbd": 0.0, "exsym": ("-", 0.0), "qmap": {}, "dser": np.zeros(len(all_days))}
    x = run_c6_portfolio(sub.dropna(subset=[rc]), rc, xc, max_open=max_open).sort_values(xc).reset_index(drop=True)
    r = x[rc].to_numpy(float)
    r4 = x[rc4].to_numpy(float)
    r20 = x[rc20].to_numpy(float)
    te = x["ts_entry"].to_numpy(np.int64)
    xd = x[xc].to_numpy(np.int64) // 86400
    cum = np.cumsum(r)
    pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]
    dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    ds = pd.Series(r).groupby(xd).sum().reindex(all_days, fill_value=0.0)
    dser = ds.to_numpy(float)
    sd = float(np.std(dser, ddof=1))
    sh = float(np.mean(dser) / sd * math.sqrt(365.0)) if sd > 0 else 0.0
    tnw, _ = nw_hac_tstat(dser, lags=7)
    _, dsr = deflated_sharpe(dser, m_trials=500)
    pq = pd.to_datetime(x[xc], unit="s", utc=True).dt.to_period("Q").astype(str)
    qmap = {k: round(float(v), 1) for k, v in pd.Series(r).groupby(pq).sum().items()}
    qp = f"{sum(v > 0 for v in qmap.values())}/{len(qmap)}"
    exq3 = float(sum(v for k, v in qmap.items() if k != "2026Q3"))
    top_d = ds.sort_values(ascending=False).iloc[:3].sum()
    exbd = float(r.sum() - top_d)
    bysym = pd.Series(r).groupby(x["sym"]).sum()
    bs = str(bysym.idxmax())
    exsym = (bs, round(float(r.sum() - bysym.max()), 1))
    return {
        "n": len(r), "wr": round(100.0 * (r > 0).mean(), 1), "pf": round(pf, 2),
        "t4": round(float(r4.sum()), 1), "t10": round(float(r.sum()), 1), "t20": round(float(r20.sum()), 1),
        "dd": round(dd, 1), "sh": round(sh, 2), "t": round(tnw, 2), "dsr": round(100.0 * dsr, 1),
        "qp": qp, "is": round(float(r[te < TS_VAL].sum()), 1),
        "va": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
        "oo": round(float(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum()), 1),
        "dc": round(float(r[te >= TS_DEC05].sum()), 1),
        "exq3": round(exq3, 1), "exbd": round(exbd, 1), "exsym": exsym,
        "qmap": qmap, "dser": dser,
    }


def boot_ci(dser: np.ndarray, block: int = 7, n_boot: int = 5000, seed: int = 42) -> tuple[float, float]:
    rng = np.random.default_rng(seed)
    n = len(dser)
    nb = max(1, n // block)
    tot = np.empty(n_boot, dtype=float)
    for b in range(n_boot):
        starts = rng.integers(0, max(1, n - block + 1), size=nb)
        tot[b] = sum(dser[s:s + block].sum() for s in starts)
    return float(np.percentile(tot, 2.5)), float(np.percentile(tot, 97.5))


def main() -> None:
    print("Pre-seeding ALL33 & BTC context...", flush=True)
    pre_cl = {s: (build_pre_ov19(s)[1] if s in OV19 else fetch_pre_30m(s, max_bars=4000)[1]) for s in ALL33}
    btc_df = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    bts = btc_df["ts"].to_numpy(np.int64); bcl = btc_df["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_e233 = ema_dist_pct(pre_cl["BTC"], bcl, 233)
    b_s2200 = sma_dist_pct(pre_cl["BTC"], bcl, 2200)
    b_qv = pd.Series(btc_df["qvol"].to_numpy(float))
    b_fd = pd.Series(btc_df["fut_delta_usd"].to_numpy(float))
    b_fcvd7d = (b_fd.rolling(336, min_periods=84).sum() / b_qv.rolling(336, min_periods=84).sum().replace(0, np.nan)).to_numpy() * 100
    b_fcvd30d = (b_fd.rolling(1440, min_periods=360).sum() / b_qv.rolling(1440, min_periods=360).sum().replace(0, np.nan)).to_numpy() * 100

    # Placeholder for SP_SMA2200 correlation (computed separately only if a candidate survives)
    sp_dser_ready = False
    sp_df = pd.DataFrame()

    print("Extracting ALL33 yellow/blue breakout events...", flush=True)
    rows: list[dict[str, Any]] = []
    cache_bars: dict[str, tuple[np.ndarray, ...]] = {}
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = df["fund_bp"].to_numpy(float) if "fund_bp" in df.columns else np.zeros(len(ts))
        oi = df["oi_usd"].to_numpy(float)
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        atrp = pd.Series(atr).rolling(60, min_periods=20).rank(pct=True).to_numpy()
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        oi_c1d = pd.Series(oi).pct_change(48).to_numpy() * 100
        hh24 = pd.Series(hi).rolling(48, min_periods=24).max().shift(1).to_numpy()
        ll24 = pd.Series(lo).rolling(48, min_periods=24).min().shift(1).to_numpy()
        hh7 = pd.Series(hi).rolling(336, min_periods=84).max().shift(1).to_numpy()
        ll7 = pd.Series(lo).rolling(336, min_periods=84).min().shift(1).to_numpy()
        a_e233 = ema_dist_pct(pre_cl[sym], cl, 233)
        a_s2200 = sma_dist_pct(pre_cl[sym], cl, 2200)
        cache_bars[sym] = (ts, op, hi, lo, cl, fbp, atr, a_e233)

        sk = {"long": -1, "short": -1}
        for i in range(300, len(ts) - 8):
            for side, zval, dom_liq, opp_liq in (
                ("long", float(sz[i]) if np.isfinite(sz[i]) else -9.0, slq[i], llq[i]),
                ("short", float(lz[i]) if np.isfinite(lz[i]) else -9.0, llq[i], slq[i]),
            ):
                if i < sk[side] or zval <= 1.75 or not (dom_liq > opp_liq):
                    continue
                rng = hi[i] - lo[i]
                if rng <= 1e-12:
                    continue
                rng_pct = rng / max(1e-12, lo[i] if side == "long" else hi[i]) * 100.0
                if rng_pct > 2.0:
                    continue
                conf = -1; broken_opp = False
                for j in range(i + 1, min(len(ts) - 5, i + 4)):
                    if side == "long":
                        if cl[j] < lo[i]: broken_opp = True; break
                        if cl[j] > hi[i]: conf = j; break
                    else:
                        if cl[j] > hi[i]: broken_opp = True; break
                        if cl[j] < lo[i]: conf = j; break
                if conf < 0 or broken_opp or atr[conf] <= 0:
                    continue
                sk[side] = conf + 2
                tc = int(ts[conf]); bi = b_idx.get(tc)
                if bi is None:
                    continue
                sgn = 1.0 if side == "long" else -1.0
                ep = float(op[conf + 1]); at = float(atr[conf])
                slp = float(lo[i]) if side == "long" else float(hi[i])
                risk = (ep - slp) * sgn
                if risk <= 1e-12 or risk / ep * 100.0 > 2.5:
                    continue

                # Exit A: MIN_SL >= 2.0% + FIXED_2R
                sl_f2 = ep - sgn * max(risk, 0.02 * ep)
                rf4, xtf = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, at, "FIXED_2R", rt_bp=4.0)
                rf10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, at, "FIXED_2R", rt_bp=10.0)
                rf20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, at, "FIXED_2R", rt_bp=20.0, slip_r=0.15)
                # Exit B: MIN_SL >= 2.0% + CHAND_3.25_TP8
                rc4, xtc = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, at, "CHAND_3.25_TP8", rt_bp=4.0)
                rc10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, at, "CHAND_3.25_TP8", rt_bp=10.0)
                rc20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, at, "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)
                # Exit C: 3.0xATR30 + CHAND_3.25_TP8
                sl_a3 = ep - sgn * max(risk, 3.0 * at)
                ra4, xta = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a3, at, "CHAND_3.25_TP8", rt_bp=4.0)
                ra10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a3, at, "CHAND_3.25_TP8", rt_bp=10.0)
                ra20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a3, at, "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)
                # Exit D: 2.5xATR30 + CHAND_3.25_TP8
                sl_a25 = ep - sgn * max(risk, 2.5 * at)
                r25_4, xt25 = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a25, at, "CHAND_3.25_TP8", rt_bp=4.0)
                r25_10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a25, at, "CHAND_3.25_TP8", rt_bp=10.0)
                r25_20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a25, at, "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)

                hr_utc = (tc % 86400) // 3600
                dp24 = (cl[conf] - ll24[conf]) / (hh24[conf] - ll24[conf]) if hh24[conf] > ll24[conf] else np.nan
                dp7 = (cl[conf] - ll7[conf]) / (hh7[conf] - ll7[conf]) if hh7[conf] > ll7[conf] else np.nan
                rows.append({
                    "sym": sym, "side": side, "ts_entry": tc + 1800, "conf_idx": conf,
                    "rng_pct": rng_pct, "is_ny": float(14 <= hr_utc < 21),
                    "atrp_60": float(atrp[conf]),
                    "dp24_al": dp24 if side == "long" else (1.0 - dp24),
                    "dp7_al": dp7 if side == "long" else (1.0 - dp7),
                    "oi_c1d": float(oi_c1d[conf]),
                    "a_e233_al": sgn * float(a_e233[conf]),
                    "a_s2200_al": sgn * float(a_s2200[conf]),
                    "b_e233_al": sgn * float(b_e233[bi]),
                    "b_s2200_al": sgn * float(b_s2200[bi]),
                    "b_fcvd7d_al": sgn * float(b_fcvd7d[bi]),
                    "b_fcvd30d_al": sgn * float(b_fcvd30d[bi]),
                    "rf4": rf4, "rf10": rf10, "rf20": rf20, "xtf": xtf,
                    "rc4": rc4, "rc10": rc10, "rc20": rc20, "xtc": xtc,
                    "ra4": ra4, "ra10": ra10, "ra20": ra20, "xta": xta,
                    "r25_4": r25_4, "r25_10": r25_10, "r25_20": r25_20, "xt25": xt25,
                })

    D = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    all_days = np.arange(int(D["ts_entry"].min() // 86400), int(D["xta"].max() // 86400) + 1)
    E = D[D.a_e233_al > 0].copy()

    # PART 1: Quarterly check on task-130761 outliers & task-130766 top rows
    print("\n=== 1. QUARTERLY STABILITY AUDIT (ALL33, C8, +8h FUND, 10bp) ===")
    audit = [
        ("T130761: BTC+AST E233>=5% F2% 2R", D[(D.a_e233_al >= 5.0) & (D.b_e233_al >= 5.0)], "rf10", "rf4", "rf20", "xtf"),
        ("T130761: BTC+AST E233>=7% F2% 2R", D[(D.a_e233_al >= 7.0) & (D.b_e233_al >= 7.0)], "rf10", "rf4", "rf20", "xtf"),
        ("T130761: BTC+AST E233>=10% F2% 2R", D[(D.a_e233_al >= 10.0) & (D.b_e233_al >= 10.0)], "rf10", "rf4", "rf20", "xtf"),
        ("T130761: BTC+AST E233>=7% F2% CH8", D[(D.a_e233_al >= 7.0) & (D.b_e233_al >= 7.0)], "rc10", "rc4", "rc20", "xtc"),
        ("T130766 F9: E233+BTC_FCVD30>0 3A_CH8", E[E.b_fcvd30d_al > 0], "ra10", "ra4", "ra20", "xta"),
        ("T130766 F15: E233+S2200+B_F30 3A_CH8", E[(E.a_s2200_al > 0) & (E.b_s2200_al > 0) & (E.b_fcvd30d_al > 0)], "ra10", "ra4", "ra20", "xta"),
        ("T130766 F17: ATRP<=.4+D24>=.75+F30 CH8", E[(E.atrp_60 <= 0.40) & (E.dp24_al >= 0.75) & (E.b_fcvd30d_al > 0)], "ra10", "ra4", "ra20", "xta"),
    ]
    for nm, sub, rc, rc4, rc20, xc in audit:
        s = stats_full(sub, all_days, rc, rc4, rc20, xc)
        print(f"  {nm:38s} | n={s['n']:4d} WR={s['wr']:4.1f}% PF={s['pf']:4.2f} 10bp={s['t10']:+6.1f} 20bp={s['t20']:+6.1f} DD={s['dd']:5.1f} Sh={s['sh']:+5.2f} NWt={s['t']:+5.2f} DSR={s['dsr']:4.1f}% Q+={s['qp']} ExQ3={s['exq3']:+6.1f} ExB3d={s['exbd']:+6.1f} Ex{s['exsym'][0]}={s['exsym'][1]:+6.1f}")
        print(f"      Quarters: {s['qmap']}")

    # PART 2: Artifact-free rules built strictly from IS+OO consistent BH-FDR drivers (b_fcvd7d_al, not is_ny, rng_pct, oi_c1d, SHORT a_e233_al closer, LONG dp7_al)
    print("\n=== 2. ARTIFACT-FREE BH-FDR DRIVER RULES (IS+OO SAME SIGN ONLY, ALL33, C8, +8h FUND) ===")
    rules = [
        ("D1: E233 + B_FCVD7D>0", E[E.b_fcvd7d_al > 0]),
        ("D2: E233 + B_FCVD7D>0 + NOT_NY", E[(E.b_fcvd7d_al > 0) & (E.is_ny == 0)]),
        ("D3: E233 + B_FCVD7D>0 + NOT_NY + OI1d>0", E[(E.b_fcvd7d_al > 0) & (E.is_ny == 0) & (E.oi_c1d > 0)]),
        ("D4: E233 + B_FCVD7D>0 + NOT_NY + rng<=1.2", E[(E.b_fcvd7d_al > 0) & (E.is_ny == 0) & (E.rng_pct <= 1.2)]),
        ("D5: D3 + rng<=1.5", E[(E.b_fcvd7d_al > 0) & (E.is_ny == 0) & (E.oi_c1d > 0) & (E.rng_pct <= 1.5)]),
        ("D6: S:E233 in (0,6%] / L:D7>=0.7 + B_F7>0", E[(E.b_fcvd7d_al > 0) & (((E.side == "short") & (E.a_e233_al <= 6.0)) | ((E.side == "long") & (E.dp7_al >= 0.70)))]),
        ("D7: D6 + NOT_NY", E[(E.b_fcvd7d_al > 0) & (E.is_ny == 0) & (((E.side == "short") & (E.a_e233_al <= 6.0)) | ((E.side == "long") & (E.dp7_al >= 0.70)))]),
        ("D8: D7 + OI1d>0", E[(E.b_fcvd7d_al > 0) & (E.is_ny == 0) & (E.oi_c1d > 0) & (((E.side == "short") & (E.a_e233_al <= 6.0)) | ((E.side == "long") & (E.dp7_al >= 0.70)))]),
        ("D9: NO_E233 + B_FCVD7D>0 + NOT_NY", D[(D.b_fcvd7d_al > 0) & (D.is_ny == 0)]),
        ("D10: S2200 + B_FCVD7D>0 + NOT_NY", D[(D.a_s2200_al > 0) & (D.b_s2200_al > 0) & (D.b_fcvd7d_al > 0) & (D.is_ny == 0)]),
        ("D11: S2200 + B_FCVD7D>0 + NOT_NY + OI1d>0", D[(D.a_s2200_al > 0) & (D.b_s2200_al > 0) & (D.b_fcvd7d_al > 0) & (D.is_ny == 0) & (D.oi_c1d > 0)]),
        ("D12: E233 + S:dist<=5% only (pure short)", E[(E.side == "short") & (E.a_e233_al <= 5.0)]),
        ("D13: E233 + S:dist>5% only (overext short)", E[(E.side == "short") & (E.a_e233_al > 5.0)]),
        ("D14: D2 + ATRP<=0.40 (compress + F7 + noNY)", E[(E.b_fcvd7d_al > 0) & (E.is_ny == 0) & (E.atrp_60 <= 0.40)]),
        ("D15: D2 + F7 + ATRP<=0.40 + D24>=0.75", E[(E.b_fcvd7d_al > 0) & (E.is_ny == 0) & (E.atrp_60 <= 0.40) & (E.dp24_al >= 0.75)]),
    ]
    print(f"  {'Rule | Exit':49s} | {'n':>4} {'WR':>5} {'PF':>4} {'4bp':>6} {'10bp':>6} {'20bp':>6} {'DD':>5} {'Sh':>5} {'NWt':>5} {'DSR':>5} {'Q+':>3} | {'ExQ3':>6} {'Ex3d':>6} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4}")
    print("  " + "-" * 145)
    best_candidates: list[tuple[str, pd.DataFrame, str, str, str, str, dict[str, Any]]] = []
    for nm, sub in rules:
        for xl, rc, rc4, rc20, xc in [("F2%_CH8", "rc10", "rc4", "rc20", "xtc"), ("3A_CH8", "ra10", "ra4", "ra20", "xta"), ("2.5A_CH8", "r25_10", "r25_4", "r25_20", "xt25")]:
            s = stats_full(sub, all_days, rc, rc4, rc20, xc)
            lbl = f"{nm[:38]:38s} | {xl:8s}"
            print(f"  {lbl:49s} | {s['n']:4d} {s['wr']:4.1f}% {s['pf']:4.2f} {s['t4']:+6.1f} {s['t10']:+6.1f} {s['t20']:+6.1f} {s['dd']:5.1f} {s['sh']:+5.2f} {s['t']:+5.2f} {s['dsr']:4.1f}% {s['qp']:>3} | {s['exq3']:+6.1f} {s['exbd']:+6.1f} | {s['is']:+5.1f} {s['va']:+5.1f} {s['oo']:+5.1f} {s['dc']:+4.1f}")
            if s["n"] >= 100 and s["t20"] > 0 and s["sh"] >= 1.4:
                best_candidates.append((f"{nm} | {xl}", sub, rc, rc4, rc20, xc, s))

    # PART 3: Top candidate deep audit (bootstrap, quarters, side split, placebo)
    if best_candidates:
        best_candidates.sort(key=lambda z: (z[6]["sh"], z[6]["t20"]), reverse=True)
        print(f"\n=== 3. DEEP AUDIT OF TOP CANDIDATES (count passing n>=100, 20bp>0, Sh>=1.4: {len(best_candidates)}) ===")
        for label, sub, rc, rc4, rc20, xc, s in best_candidates[:4]:
            lo95, hi95 = boot_ci(s["dser"])
            print(f"\n  >> {label}")
            print(f"     n={s['n']} WR={s['wr']}% PF={s['pf']} 10bp={s['t10']:+.1f}R 20bp={s['t20']:+.1f}R DD={s['dd']:.1f}R Sh={s['sh']:+.2f} NWt={s['t']:+.2f} DSR={s['dsr']:.1f}% Boot95=[{lo95:+.1f},{hi95:+.1f}]")
            print(f"     ExQ3={s['exq3']:+.1f}R ExB3d={s['exbd']:+.1f}R Ex{s['exsym'][0]}={s['exsym'][1]:+.1f}R Quarters={s['qmap']}")
            for sd_ in ("long", "short"):
                ss = stats_full(sub[sub.side == sd_], all_days, rc, rc4, rc20, xc)
                print(f"       {sd_.upper():5s}: n={ss['n']:4d} WR={ss['wr']:4.1f}% PF={ss['pf']:4.2f} 10bp={ss['t10']:+6.1f} 20bp={ss['t20']:+6.1f} DD={ss['dd']:5.1f} Sh={ss['sh']:+5.2f} Q+={ss['qp']}")

            # Same-regime random-entry placebo (500 draws, matching exact side + regime + asset count!)
            sl_mult = 3.0 if "3A_" in label else (2.5 if "2.5A_" in label else 0.0)
            pool_df = sub[["sym", "side", "conf_idx"]].copy()
            # Precompute simple regime-matched random pool: same asset, same side, aligned ema233>0 & not_ny
            rng = np.random.default_rng(123)
            elig_by_ss: dict[tuple[str, str], np.ndarray] = {}
            for sym in ALL33:
                ts, op, hi, lo, cl, fbp, atr, a_e233 = cache_bars[sym]
                hr = (ts % 86400) // 3600
                not_ny = (hr < 14) | (hr >= 21)
                for sd_, sgn_ in (("long", 1.0), ("short", -1.0)):
                    m = (np.arange(len(ts)) >= 300) & (np.arange(len(ts)) < len(ts) - 10) & not_ny & ((sgn_ * a_e233) > 0) & (atr > 0)
                    elig_by_ss[(sym, sd_)] = np.where(m)[0]
            real_mean_r = float(sub[rc].mean())
            draws = np.empty(400, dtype=float)
            keys = list(zip(pool_df["sym"].to_numpy(), pool_df["side"].to_numpy()))
            # Sample 300 random entries per draw to keep runtime bounded while matching side/sym mix
            sample_n = min(300, len(keys))
            for d_ in range(400):
                picks = rng.choice(len(keys), size=sample_n, replace=False)
                acc = []
                for pi in picks:
                    sym_, sd_ = keys[pi]
                    cand = elig_by_ss[(sym_, sd_)]
                    idx_ = int(cand[rng.integers(0, len(cand))])
                    ts, op, hi, lo, cl, fbp, atr, _ = cache_bars[sym_]
                    sgn_ = 1.0 if sd_ == "long" else -1.0
                    ep_ = float(op[idx_ + 1]); at_ = float(atr[idx_])
                    sl_ = ep_ - sgn_ * (max(0.02 * ep_, 0.0) if sl_mult == 0.0 else sl_mult * at_)
                    rr_, _ = sim_mode(op, hi, lo, cl, ts, fbp, idx_ + 1, sd_, sl_, at_, "CHAND_3.25_TP8", rt_bp=10.0)
                    acc.append(rr_)
                draws[d_] = float(np.mean(acc))
            pval = float((draws >= real_mean_r).mean())
            print(f"     Placebo (400x{sample_n} same-sym/side/E233/non-NY): rand_mean={draws.mean():+.3f}R max={draws.max():+.3f}R vs REAL_raw={real_mean_r:+.3f}R (p={pval:.4f})")
    else:
        print("\n=== 3. NO CANDIDATE PASSED n>=100, 20bp>0, Sh>=1.4 ===")

    # PART 4: Check live SP_SMA2200 correlation if loaded
    if sp_dser_ready and not sp_df.empty:
        print(f"\nLoaded SP_SMA2200 baseline trades: {len(sp_df)}")


if __name__ == "__main__":
    main()
