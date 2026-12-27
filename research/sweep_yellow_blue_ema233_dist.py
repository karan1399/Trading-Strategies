"""Standalone Research: 30m EMA(233) % Distance Filter on Yellow/Blue Liq Breakouts (ALL33, 542d).

Tests user's standalone filter (separate from live :3058 SP_SMA2200_30M_BOS_OI):
  - LONG  (yellow short_liq_z>1.75, close > H): price >= +D% above 30m EMA(233)
  - SHORT (blue   long_liq_z>1.75,  close < L): price <= -D% below 30m EMA(233)
Distance grid: D in (0, 1, 2, 3, 4, 5, 7, 10) for Asset-only AND BTC+Asset.
Evaluated across 4 SL/exit regimes:
  1. EXACT_1PCT_2R:  rng<=1.0%, SL=spike L/H <=1.0%, TP=2R
  2. EXACT_2PCT_2R:  rng<=2.0%, SL=spike L/H <=2.0%, TP=2R
  3. MINSL2_2R:      rng<=2.0%, SL=max(spike, 2.0%), TP=2R  (logs exact eff_risk_pct!)
  4. WIDE_2_4_2R:    SL in [2.0%, 4.0%], TP=2R
  5. MINSL2_CHAND8:  rng<=2.0%, SL=max(spike, 2.0%), CHAND_3.25_TP8
Also checks asymmetric sweet spots (e.g. D_long vs D_short) side-split on top distance!
Max 1 open position per asset, C8 global cap, exact 8h perpetual funding, 4bp/10bp/20bp+0.15R,
true ALL-calendar-day Sharpe, NW-HAC t-stat, DSR (m=400), IS/VA/OO/DC splits.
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
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m
from research.test_30m_ema233_2r_trail_all33 import sim_mode

EXTRA6 = ("ARB", "ETC", "INJ", "OP", "SEI", "SUI")
OV25 = set(OV19) | set(EXTRA6)
ALL33 = list(OV19) + list(EXTRA14)
DISTS = (0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 7.0, 10.0)


def pack(sub: pd.DataFrame, all_days: np.ndarray, rc: str, rc4: str, rc20: str, xc: str, sl_col: str, max_open: int = 8) -> dict[str, Any]:
    if len(sub) < 10:
        return {"n": len(sub), "sl": 0.0, "wr": 0.0, "pf": 0.0, "t4": 0.0, "t10": 0.0, "t20": 0.0, "dd": 0.0, "sh": 0.0, "t": 0.0, "dsr": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0}
    x = run_c6_portfolio(sub.dropna(subset=[rc]), rc, xc, max_open=max_open).sort_values(xc).reset_index(drop=True)
    r = x[rc].to_numpy(float); r4 = x[rc4].to_numpy(float); r20 = x[rc20].to_numpy(float)
    te = x["ts_entry"].to_numpy(np.int64); xd = x[xc].to_numpy(np.int64) // 86400
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    dser = pd.Series(r).groupby(xd).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    sd = float(np.std(dser, ddof=1))
    sh = float(np.mean(dser) / sd * math.sqrt(365.0)) if sd > 0 else 0.0
    tnw, _ = nw_hac_tstat(dser, lags=7)
    _, dsr = deflated_sharpe(dser, m_trials=400)
    return {
        "n": len(r), "sl": round(float(x[sl_col].mean()), 2), "wr": round(100.0 * (r > 0).mean(), 1),
        "pf": round(pf, 2), "t4": round(float(r4.sum()), 1), "t10": round(float(r.sum()), 1), "t20": round(float(r20.sum()), 1),
        "dd": round(dd, 1), "sh": round(sh, 2), "t": round(tnw, 2), "dsr": round(100.0 * dsr, 1),
        "is": round(float(r[te < TS_VAL].sum()), 1),
        "va": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
        "oo": round(float(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum()), 1),
        "dc": round(float(r[te >= TS_DEC05].sum()), 1),
    }


def main() -> None:
    print("Pre-seeding ALL33 crypto assets...", flush=True)
    pre_cl = {s: (build_pre_ov19(s)[1] if s in OV19 else fetch_pre_30m(s, max_bars=4000)[1]) for s in ALL33}
    btc_df = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    bts = btc_df["ts"].to_numpy(np.int64); bcl = btc_df["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_e233 = ema_dist_pct(pre_cl["BTC"], bcl, 233)

    print("Extracting yellow/blue liq breakouts (ALL33, z>1.75, rng<=5.0%, TTL<=3)...", flush=True)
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
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        a_e233 = ema_dist_pct(pre_cl[sym], cl, 233)

        for i in range(300, len(ts) - 8):
            for side, zval, dom in (
                ("long", float(sz[i]) if np.isfinite(sz[i]) else -9.0, slq[i] > llq[i]),
                ("short", float(lz[i]) if np.isfinite(lz[i]) else -9.0, llq[i] > slq[i]),
            ):
                if zval <= 1.75 or not dom:
                    continue
                rng_pct = (hi[i] - lo[i]) / max(1e-12, lo[i] if side == "long" else hi[i]) * 100.0
                if rng_pct > 5.0:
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
                tc = int(ts[conf]); bi = b_idx.get(tc)
                if bi is None:
                    continue
                ep = float(op[conf + 1])
                slp = float(lo[i]) if side == "long" else float(hi[i])
                risk = (ep - slp) if side == "long" else (slp - ep)
                if risk <= 1e-12:
                    continue
                risk_pct = risk / ep * 100.0
                if risk_pct > 5.0:
                    continue
                # Raw SL (spike L/H)
                r4, xt = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "FIXED_2R", rt_bp=4.0)
                r10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "FIXED_2R", rt_bp=10.0)
                r20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "FIXED_2R", rt_bp=20.0, slip_r=0.15)
                # MIN_SL >= 2.0% floor
                d_f2 = max(risk, 0.02 * ep)
                eff_sl_pct = d_f2 / ep * 100.0
                sl_f2 = ep - d_f2 if side == "long" else ep + d_f2
                rf4, xtf = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, float(atr[conf]), "FIXED_2R", rt_bp=4.0)
                rf10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, float(atr[conf]), "FIXED_2R", rt_bp=10.0)
                rf20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, float(atr[conf]), "FIXED_2R", rt_bp=20.0, slip_r=0.15)
                # MIN_SL >= 2.0% + CHAND_3.25_TP8
                rc4, xtc = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, float(atr[conf]), "CHAND_3.25_TP8", rt_bp=4.0)
                rc10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, float(atr[conf]), "CHAND_3.25_TP8", rt_bp=10.0)
                rc20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, float(atr[conf]), "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)
                # Signed aligned distance: + means price is further in trend direction from EMA233
                sgn_d = 1.0 if side == "long" else -1.0
                rows.append({
                    "sym": sym, "side": side, "ts_entry": tc + 1800,
                    "rng_pct": rng_pct, "risk_pct": risk_pct, "eff_sl_pct": eff_sl_pct,
                    "a_dist_sp": sgn_d * float(a_e233[i]),
                    "a_dist_cf": sgn_d * float(a_e233[conf]),
                    "b_dist_cf": sgn_d * float(b_e233[bi]),
                    "r4": r4, "r10": r10, "r20": r20, "xt": xt,
                    "rf4": rf4, "rf10": rf10, "rf20": rf20, "xtf": xtf,
                    "rc4": rc4, "rc10": rc10, "rc20": rc20, "xtc": xtc,
                })

    D = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    all_days = np.arange(int(D["ts_entry"].min() // 86400), int(D["xtc"].max() // 86400) + 1)

    def show_grid(title: str, sub: pd.DataFrame, rc: str, rc4: str, rc20: str, xc: str, sl_col: str, btc_also: bool = False) -> None:
        print(f"=== {title} ===")
        print(f"  {'Min |dist| EMA233':20s} | {'n':>4} {'eSL%':>4} {'WR':>5} {'PF':>4} {'4bp':>6} {'10bp':>6} {'20bp':>7} {'DD':>6} {'Sh':>5} {'NWt':>5} {'DSR':>5} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4}")
        print("  " + "-" * 116)
        for thr in DISTS:
            f = sub[sub.a_dist_cf > thr]
            if btc_also:
                f = f[f.b_dist_cf > thr]
            p = pack(f, all_days, rc, rc4, rc20, xc, sl_col)
            lbl = f"{'BTC+' if btc_also else 'AST '}dist >= {thr:4.1f}%"
            print(f"  {lbl:20s} | {p['n']:4d} {p['sl']:4.2f} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t4']:+6.1f} {p['t10']:+6.1f} {p['t20']:+7.1f} {p['dd']:6.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")
        print("")

    show_grid("1. ALL33 · EXACT rng<=1% SL<=1% 2R (ASSET dist > D%)", D[(D.rng_pct <= 1.0) & (D.risk_pct <= 1.0)], "r10", "r4", "r20", "xt", "risk_pct", btc_also=False)
    show_grid("2. ALL33 · EXACT rng<=2% SL<=2% 2R (ASSET dist > D%)", D[(D.rng_pct <= 2.0) & (D.risk_pct <= 2.0)], "r10", "r4", "r20", "xt", "risk_pct", btc_also=False)
    show_grid("3. ALL33 · MIN_SL>=2% (rng<=2%) 2R (ASSET dist > D%)", D[D.rng_pct <= 2.0], "rf10", "rf4", "rf20", "xtf", "eff_sl_pct", btc_also=False)
    show_grid("4. ALL33 · MIN_SL>=2% (rng<=2%) CHAND8 (ASSET dist > D%)", D[D.rng_pct <= 2.0], "rc10", "rc4", "rc20", "xtc", "eff_sl_pct", btc_also=False)
    show_grid("5. ALL33 · BAND 2-4% 2R (ASSET dist > D%)", D[(D.risk_pct >= 2.0) & (D.risk_pct <= 4.0)], "r10", "r4", "r20", "xt", "risk_pct", btc_also=False)
    show_grid("6. ALL33 · MIN_SL>=2% (rng<=2%) 2R (BTC+ASSET dist > D%)", D[D.rng_pct <= 2.0], "rf10", "rf4", "rf20", "xtf", "eff_sl_pct", btc_also=True)
    show_grid("7. ALL33 · MIN_SL>=2% (rng<=2%) CHAND8 (BTC+ASSET dist > D%)", D[D.rng_pct <= 2.0], "rc10", "rc4", "rc20", "xtc", "eff_sl_pct", btc_also=True)

    # Check exact side split at D=2%, 3%, 5% for MINSL2_2R & MINSL2_CHAND8
    print("=== 8. SIDE SPLIT (ALL33, MIN_SL>=2% rng<=2%, ASSET dist > D%) ===")
    for thr in (2.0, 3.0, 5.0):
        for lbl, rc, rc4, rc20, xc in (("2R", "rf10", "rf4", "rf20", "xtf"), ("CH8", "rc10", "rc4", "rc20", "xtc")):
            sub = D[(D.rng_pct <= 2.0) & (D.a_dist_cf > thr)]
            for sd_ in ("long", "short"):
                p = pack(sub[sub.side == sd_], all_days, rc, rc4, rc20, xc, "eff_sl_pct")
                print(f"  D>={thr:.0f}% {lbl:3s} {sd_:5s} | n={p['n']:4d} eSL={p['sl']:4.2f}% WR={p['wr']:4.1f}% PF={p['pf']:4.2f} 4bp={p['t4']:+6.1f} 10bp={p['t10']:+6.1f} 20bp={p['t20']:+6.1f} DD={p['dd']:5.1f} Sh={p['sh']:+5.2f} DSR={p['dsr']:4.1f}%")

    # Also check BTC+ETH only at EXACT_1PCT_2R & MINSL2_2R
    print("\n=== 9. BTC+ETH ONLY (rng<=1% SL<=1% 2R & MIN_SL>=2% rng<=2% 2R, ASSET dist > D%) ===")
    BE = D[D.sym.isin({"BTC", "ETH"})]
    for lbl, sub, rc, rc4, rc20, xc, sc in [
        ("E1% 2R", BE[(BE.rng_pct <= 1.0) & (BE.risk_pct <= 1.0)], "r10", "r4", "r20", "xt", "risk_pct"),
        ("F2% 2R", BE[BE.rng_pct <= 2.0], "rf10", "rf4", "rf20", "xtf", "eff_sl_pct"),
    ]:
        for thr in (0.0, 1.0, 2.0, 3.0, 5.0):
            p = pack(sub[sub.a_dist_cf > thr], all_days, rc, rc4, rc20, xc, sc, max_open=2)
            print(f"  {lbl} D>={thr:.0f}% | n={p['n']:3d} eSL={p['sl']:4.2f}% WR={p['wr']:4.1f}% PF={p['pf']:4.2f} 10bp={p['t10']:+6.1f} 20bp={p['t20']:+6.1f} DD={p['dd']:5.1f} Sh={p['sh']:+5.2f} DSR={p['dsr']:4.1f}%")


if __name__ == "__main__":
    main()
