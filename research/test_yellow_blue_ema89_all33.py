"""Standalone Research: 30m EMA(89) Filter on Yellow/Blue Liq Breakouts (ALL33, 542d).

Standalone ONLY — ZERO changes to live :3058 SP_SMA2200_30M_BOS_OI.
Compares EMA(89) vs EMA(233) vs EMA(89)+EMA(233) vs SMA(2200) across:
  1. Exact 1% / 2% / MIN_SL>=2% / 3xATR30 (FIXED_2R & CHAND_3.25_TP8)
  2. EMA(89) distance grid (0..7%) for AST & BTC+AST
  3. Side split (LONG vs SHORT) checking distance asymmetry
  4. Combined with IS+OO-consistent BH-FDR drivers (B_FCVD7D>0, NOT_NY, OI1d>0, ATRP<=0.40, DON24/DON7)
  5. Quarterly stability (2025Q3..2026Q4), NW-HAC t-stat, All-Day DSR (m=500), Ex-Q3, Ex-B3d.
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
DISTS = (0.0, 0.5, 1.0, 2.0, 3.0, 4.0, 5.0, 7.0)


def pack(sub: pd.DataFrame, all_days: np.ndarray, rc: str, rc4: str, rc20: str, xc: str, max_open: int = 8) -> dict[str, Any]:
    if len(sub) < 15:
        return {"n": len(sub), "wr": 0.0, "pf": 0.0, "t4": 0.0, "t10": 0.0, "t20": 0.0, "dd": 0.0,
                "sh": 0.0, "t": 0.0, "dsr": 0.0, "qp": "0/0", "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0,
                "exq3": 0.0, "exbd": 0.0, "qmap": {}}
    x = run_c6_portfolio(sub.dropna(subset=[rc]), rc, xc, max_open=max_open).sort_values(xc).reset_index(drop=True)
    r = x[rc].to_numpy(float); r4 = x[rc4].to_numpy(float); r20 = x[rc20].to_numpy(float)
    te = x["ts_entry"].to_numpy(np.int64); xd = x[xc].to_numpy(np.int64) // 86400
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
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
    exbd = float(r.sum() - ds.sort_values(ascending=False).iloc[:3].sum())
    return {
        "n": len(r), "wr": round(100.0 * (r > 0).mean(), 1), "pf": round(pf, 2),
        "t4": round(float(r4.sum()), 1), "t10": round(float(r.sum()), 1), "t20": round(float(r20.sum()), 1),
        "dd": round(dd, 1), "sh": round(sh, 2), "t": round(tnw, 2), "dsr": round(100.0 * dsr, 1),
        "qp": qp, "is": round(float(r[te < TS_VAL].sum()), 1),
        "va": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
        "oo": round(float(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum()), 1),
        "dc": round(float(r[te >= TS_DEC05].sum()), 1),
        "exq3": round(exq3, 1), "exbd": round(exbd, 1), "qmap": qmap,
    }


def main() -> None:
    print("Pre-seeding ALL33 & BTC context for EMA 89 study...", flush=True)
    pre_cl = {s: (build_pre_ov19(s)[1] if s in OV19 else fetch_pre_30m(s, max_bars=4000)[1]) for s in ALL33}
    btc_df = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    bts = btc_df["ts"].to_numpy(np.int64); bcl = btc_df["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_e89 = ema_dist_pct(pre_cl["BTC"], bcl, 89)
    b_e233 = ema_dist_pct(pre_cl["BTC"], bcl, 233)
    b_s2200 = sma_dist_pct(pre_cl["BTC"], bcl, 2200)
    b_qv = pd.Series(btc_df["qvol"].to_numpy(float))
    b_fd = pd.Series(btc_df["fut_delta_usd"].to_numpy(float))
    b_fcvd7d = (b_fd.rolling(336, min_periods=84).sum() / b_qv.rolling(336, min_periods=84).sum().replace(0, np.nan)).to_numpy() * 100
    b_fcvd30d = (b_fd.rolling(1440, min_periods=360).sum() / b_qv.rolling(1440, min_periods=360).sum().replace(0, np.nan)).to_numpy() * 100

    rows: list[dict[str, Any]] = []
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl = [df[k].to_numpy(float) for k in ("open", "high", "low", "close")]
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
        a_e89 = ema_dist_pct(pre_cl[sym], cl, 89)
        a_e233 = ema_dist_pct(pre_cl[sym], cl, 233)
        a_s2200 = sma_dist_pct(pre_cl[sym], cl, 2200)

        sk = {"long": -1, "short": -1}
        for i in range(300, len(ts) - 8):
            for side, zval, dom in (
                ("long", float(sz[i]) if np.isfinite(sz[i]) else -9.0, slq[i] > llq[i]),
                ("short", float(lz[i]) if np.isfinite(lz[i]) else -9.0, llq[i] > slq[i]),
            ):
                if i < sk[side] or zval <= 1.75 or not dom:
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
                risk_pct = risk / ep * 100.0
                # 1. Exact SL 2R
                re4, xte = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=4.0)
                re10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=10.0)
                re20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=20.0, slip_r=0.15)
                # 2. MIN_SL>=2% 2R
                sl_f2 = ep - sgn * max(risk, 0.02 * ep)
                rf4, xtf = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, at, "FIXED_2R", rt_bp=4.0)
                rf10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, at, "FIXED_2R", rt_bp=10.0)
                rf20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, at, "FIXED_2R", rt_bp=20.0, slip_r=0.15)
                # 3. MIN_SL>=2% CHAND8
                rc4, xtc = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, at, "CHAND_3.25_TP8", rt_bp=4.0)
                rc10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, at, "CHAND_3.25_TP8", rt_bp=10.0)
                rc20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, at, "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)
                # 4. 3xATR30 CHAND8
                sl_a3 = ep - sgn * max(risk, 3.0 * at)
                ra4, xta = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a3, at, "CHAND_3.25_TP8", rt_bp=4.0)
                ra10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a3, at, "CHAND_3.25_TP8", rt_bp=10.0)
                ra20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a3, at, "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)

                hr = (tc % 86400) // 3600
                dp24 = (cl[conf] - ll24[conf]) / (hh24[conf] - ll24[conf]) if hh24[conf] > ll24[conf] else np.nan
                dp7 = (cl[conf] - ll7[conf]) / (hh7[conf] - ll7[conf]) if hh7[conf] > ll7[conf] else np.nan
                rows.append({
                    "sym": sym, "side": side, "ts_entry": tc + 1800,
                    "rng_pct": rng_pct, "risk_pct": risk_pct, "is_ny": float(14 <= hr < 21),
                    "atrp_60": float(atrp[conf]),
                    "dp24_al": dp24 if side == "long" else (1.0 - dp24),
                    "dp7_al": dp7 if side == "long" else (1.0 - dp7),
                    "oi_c1d": float(oi_c1d[conf]),
                    "a_e89_al": sgn * float(a_e89[conf]), "b_e89_al": sgn * float(b_e89[bi]),
                    "a_e233_al": sgn * float(a_e233[conf]), "b_e233_al": sgn * float(b_e233[bi]),
                    "a_s2200_al": sgn * float(a_s2200[conf]), "b_s2200_al": sgn * float(b_s2200[bi]),
                    "b_fcvd7d_al": sgn * float(b_fcvd7d[bi]), "b_fcvd30d_al": sgn * float(b_fcvd30d[bi]),
                    "re4": re4, "re10": re10, "re20": re20, "xte": xte,
                    "rf4": rf4, "rf10": rf10, "rf20": rf20, "xtf": xtf,
                    "rc4": rc4, "rc10": rc10, "rc20": rc20, "xtc": xtc,
                    "ra4": ra4, "ra10": ra10, "ra20": ra20, "xta": xta,
                })

    D = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    all_days = np.arange(int(D["ts_entry"].min() // 86400), int(D["xta"].max() // 86400) + 1)
    print(f"Total ALL33 yellow/blue breakout events (rng<=2%, TTL<=3): {len(D):,}\n")

    def row_pr(lbl: str, sub: pd.DataFrame, rc: str, rc4: str, rc20: str, xc: str, show_q: bool = False) -> None:
        p = pack(sub, all_days, rc, rc4, rc20, xc)
        print(f"  {lbl:42s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t4']:+6.1f} {p['t10']:+6.1f} {p['t20']:+7.1f} {p['dd']:6.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% {p['qp']:>3} | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")
        if show_q:
            print(f"      Q={p['qmap']} ExQ3={p['exq3']:+.1f} ExB3d={p['exbd']:+.1f}")

    hdr = f"  {'Variant':42s} | {'n':>4} {'WR':>5} {'PF':>4} {'4bp':>6} {'10bp':>6} {'20bp':>7} {'DD':>6} {'Sh':>5} {'NWt':>5} {'DSR':>5} {'Q+':>3} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4}"
    sep = "  " + "-" * 131

    print("=== 1. TREND FILTER HEAD-TO-HEAD (ALL33, rng<=2%, C8, +8h FUND) ===")
    print(hdr); print(sep)
    for gn, gm in [
        ("NONE (no MA filter)", D),
        ("EMA 89 (AST)", D[D.a_e89_al > 0]),
        ("EMA 89 (BTC+AST)", D[(D.a_e89_al > 0) & (D.b_e89_al > 0)]),
        ("EMA 233 (AST)", D[D.a_e233_al > 0]),
        ("EMA 89 + EMA 233 (AST)", D[(D.a_e89_al > 0) & (D.a_e233_al > 0)]),
        ("EMA 89 + EMA 233 (BTC+AST)", D[(D.a_e89_al > 0) & (D.a_e233_al > 0) & (D.b_e89_al > 0) & (D.b_e233_al > 0)]),
        ("SMA 2200 (AST)", D[D.a_s2200_al > 0]),
        ("SMA 2200 (BTC+AST)", D[(D.a_s2200_al > 0) & (D.b_s2200_al > 0)]),
        ("EMA 89 + SMA 2200 (BTC+AST)", D[(D.a_e89_al > 0) & (D.b_e89_al > 0) & (D.a_s2200_al > 0) & (D.b_s2200_al > 0)]),
    ]:
        row_pr(f"{gn[:31]:31s} | EX2R", gm, "re10", "re4", "re20", "xte")
        row_pr(f"{gn[:31]:31s} | F2%_2R", gm, "rf10", "rf4", "rf20", "xtf")
        row_pr(f"{gn[:31]:31s} | 3A_CH8", gm, "ra10", "ra4", "ra20", "xta")

    print("\n=== 2. EMA(89) % DISTANCE GRID (AST dist > D%, ALL33) ===")
    print(hdr); print(sep)
    for title, sub, rc, rc4, rc20, xc in [
        ("E1% 2R", D[(D.rng_pct <= 1.0) & (D.risk_pct <= 1.0)], "re10", "re4", "re20", "xte"),
        ("F2% 2R", D, "rf10", "rf4", "rf20", "xtf"),
        ("3A_CH8", D, "ra10", "ra4", "ra20", "xta"),
    ]:
        for thr in DISTS:
            row_pr(f"EMA89 AST>={thr:3.1f}% | {title}", sub[sub.a_e89_al > thr], rc, rc4, rc20, xc)
        print(sep)

    print("\n=== 3. EMA(89) % DISTANCE GRID (BTC+AST dist > D%, ALL33, F2%_2R & 3A_CH8) ===")
    print(hdr); print(sep)
    for title, rc, rc4, rc20, xc in [("F2% 2R", "rf10", "rf4", "rf20", "xtf"), ("3A_CH8", "ra10", "ra4", "ra20", "xta")]:
        for thr in DISTS:
            row_pr(f"EMA89 BTC+AST>={thr:3.1f}% | {title}", D[(D.a_e89_al > thr) & (D.b_e89_al > thr)], rc, rc4, rc20, xc, show_q=(thr >= 5.0))
        print(sep)

    print("\n=== 4. SIDE SPLIT ON EMA(89) DISTANCE (3A_CH8 & F2%_2R) ===")
    print(hdr); print(sep)
    for thr in (0.0, 2.0, 4.0):
        for sd_ in ("long", "short"):
            sub = D[(D.side == sd_) & (D.a_e89_al > thr)]
            row_pr(f"E89>={thr:.0f}% {sd_:5s} | F2%_2R", sub, "rf10", "rf4", "rf20", "xtf")
            row_pr(f"E89>={thr:.0f}% {sd_:5s} | 3A_CH8", sub, "ra10", "ra4", "ra20", "xta")

    print("\n=== 5. EMA(89) + ARTIFACT-FREE BH-FDR DRIVERS (ALL33, 3A_CH8, C8, +8h FUND) ===")
    print(hdr); print(sep)
    E89 = D[D.a_e89_al > 0]
    for nm, sub in [
        ("E89 + B_FCVD7D>0", E89[E89.b_fcvd7d_al > 0]),
        ("E89 + B_FCVD7D>0 + NOT_NY", E89[(E89.b_fcvd7d_al > 0) & (E89.is_ny == 0)]),
        ("E89 + B_FCVD7D>0 + NOT_NY + OI1d>0", E89[(E89.b_fcvd7d_al > 0) & (E89.is_ny == 0) & (E89.oi_c1d > 0)]),
        ("E89 + B_FCVD7D>0 + NOT_NY + rng<=1.2", E89[(E89.b_fcvd7d_al > 0) & (E89.is_ny == 0) & (E89.rng_pct <= 1.2)]),
        ("E89 + B_FCVD30D>0", E89[E89.b_fcvd30d_al > 0]),
        ("E89 + ATRP<=0.40 + D24>=0.75 + F30>0", E89[(E89.atrp_60 <= 0.40) & (E89.dp24_al >= 0.75) & (E89.b_fcvd30d_al > 0)]),
        ("E89 + ATRP<=0.40 + D24>=0.75 + F7>0+noNY", E89[(E89.atrp_60 <= 0.40) & (E89.dp24_al >= 0.75) & (E89.b_fcvd7d_al > 0) & (E89.is_ny == 0)]),
        ("E89 + S<=4% / L:D7>=0.7 + F7>0 + noNY", E89[(E89.b_fcvd7d_al > 0) & (E89.is_ny == 0) & (((E89.side == "short") & (E89.a_e89_al <= 4.0)) | ((E89.side == "long") & (E89.dp7_al >= 0.70)))]),
        ("E89+E233 + B_FCVD7D>0 + NOT_NY", E89[(E89.a_e233_al > 0) & (E89.b_fcvd7d_al > 0) & (E89.is_ny == 0)]),
        ("E89+S2200 + B_FCVD7D>0 + NOT_NY", E89[(E89.a_s2200_al > 0) & (E89.b_s2200_al > 0) & (E89.b_fcvd7d_al > 0) & (E89.is_ny == 0)]),
        ("BTC+ETH E89 F2%_2R (max2)", D[D.sym.isin({"BTC", "ETH"}) & (D.a_e89_al > 0)]),
    ]:
        if "BTC+ETH" in nm:
            p = pack(sub, all_days, "rf10", "rf4", "rf20", "xtf", max_open=2)
            print(f"  {nm:42s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t4']:+6.1f} {p['t10']:+6.1f} {p['t20']:+7.1f} {p['dd']:6.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% {p['qp']:>3} | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")
        else:
            row_pr(nm, sub, "ra10", "ra4", "ra20", "xta", show_q=("F30" in nm or "S<=4%" in nm or "noNY" in nm))


if __name__ == "__main__":
    main()
