"""Percentage Ladder Sweep (0.5%..4.0% + Min-SL Floors) for 30m EMA(233) Yellow/Blue Liq Breakouts.

Directly tests user request: explore 1% to 2% (and wider/banded ranges + min-SL floors) to see whether
ANY candle-range / stop-size setting beats fee drag and works statistically across ALL33, OV25, and BTC+ETH.
Strictly causal, exact 8h perpetual funding, 4bp maker / 10bp taker / 20bp+0.15R slip stress,
true all-calendar-day Sharpe, NW-HAC t-stat, DSR (m=400), IS/VA/OO/DC splits.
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

EXTRA6 = ("ARB", "ETC", "INJ", "OP", "SEI", "SUI")
OV25 = set(OV19) | set(EXTRA6)
ALL33 = list(OV19) + list(EXTRA14)


def pack(sub: pd.DataFrame, all_days: np.ndarray, rc: str, rc4: str, rc20: str, xc: str, max_open: int = 8) -> dict[str, Any]:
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
        "n": len(r), "sl": round(float(x["risk_pct"].mean()), 2), "wr": round(100.0 * (r > 0).mean(), 1),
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
    b_s2200 = sma_dist_pct(pre_cl["BTC"], bcl, 2200)

    print("Extracting yellow/blue liq breakouts (z>1.75, rng<=5.0%, TTL<=3)...", flush=True)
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
        a_s2200 = sma_dist_pct(pre_cl[sym], cl, 2200)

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
                if risk_pct > 6.0:
                    continue
                # Raw 2R
                r4, xt = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "FIXED_2R", rt_bp=4.0)
                r10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "FIXED_2R", rt_bp=10.0)
                r20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "FIXED_2R", rt_bp=20.0, slip_r=0.15)
                # CHAND_3.25_TP8
                rc4, xtc = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "CHAND_3.25_TP8", rt_bp=4.0)
                rc10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "CHAND_3.25_TP8", rt_bp=10.0)
                rc20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)
                # Min-SL 2.0% floor test (for tight candles only!)
                d_f2 = max(risk, 0.02 * ep)
                sl_f2 = ep - d_f2 if side == "long" else ep + d_f2
                rf10, xtf = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, float(atr[conf]), "FIXED_2R", rt_bp=10.0)
                rf4, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, float(atr[conf]), "FIXED_2R", rt_bp=4.0)
                rf20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, float(atr[conf]), "FIXED_2R", rt_bp=20.0, slip_r=0.15)
                rows.append({
                    "sym": sym, "side": side, "ts_entry": tc + 1800,
                    "rng_pct": rng_pct, "risk_pct": risk_pct,
                    "ae233_sp": float(a_e233[i]), "be233_cf": float(b_e233[bi]),
                    "bs2200_cf": float(b_s2200[bi]), "as2200_cf": float(a_s2200[conf]),
                    "r4": r4, "r10": r10, "r20": r20, "xt": xt,
                    "rc4": rc4, "rc10": rc10, "rc20": rc20, "xtc": xtc,
                    "rf4": rf4, "rf10": rf10, "rf20": rf20, "xtf": xtf,
                })

    D = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    all_days = np.arange(int(D["ts_entry"].min() // 86400), int(D["xtc"].max() // 86400) + 1)
    # Asset-side EMA233 filter
    E233 = D[((D.side == "long") & (D.ae233_sp > 0)) | ((D.side == "short") & (D.ae233_sp < 0))].copy()
    E233_BT = E233[((E233.side == "long") & (E233.be233_cf > 0)) | ((E233.side == "short") & (E233.be233_cf < 0))].copy()
    S22 = D[((D.side == "long") & (D.bs2200_cf > 0.5) & (D.as2200_cf > 0.5)) | ((D.side == "short") & (D.bs2200_cf <= -5.0) & (D.as2200_cf < 0.0))].copy()

    def show_table(title: str, df_in: pd.DataFrame, specs: list[tuple[str, Any, str, str, str, str]], mo: int = 8) -> None:
        print(f"=== {title} ===")
        print(f"  {'Band / Rule':34s} | {'n':>4} {'SL%':>4} {'WR':>5} {'PF':>4} {'4bp':>6} {'10bp':>6} {'20bp':>7} {'DD':>6} {'Sh':>5} {'NWt':>5} {'DSR':>5} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4}")
        print("  " + "-" * 129)
        for nm, fn, rc, rc4, rc20, xc in specs:
            p = pack(fn(df_in), all_days, rc, rc4, rc20, xc, max_open=mo)
            print(f"  {nm:34s} | {p['n']:4d} {p['sl']:4.2f} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t4']:+6.1f} {p['t10']:+6.1f} {p['t20']:+7.1f} {p['dd']:6.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")
        print("")

    cap_specs = [
        ("CAP <= 0.75% (rng & SL)   2R", lambda d: d[(d.rng_pct <= 0.75) & (d.risk_pct <= 0.75)], "r10", "r4", "r20", "xt"),
        ("CAP <= 1.00% (rng & SL)   2R", lambda d: d[(d.rng_pct <= 1.00) & (d.risk_pct <= 1.00)], "r10", "r4", "r20", "xt"),
        ("CAP <= 1.25% (rng & SL)   2R", lambda d: d[(d.rng_pct <= 1.25) & (d.risk_pct <= 1.25)], "r10", "r4", "r20", "xt"),
        ("CAP <= 1.50% (rng & SL)   2R", lambda d: d[(d.rng_pct <= 1.50) & (d.risk_pct <= 1.50)], "r10", "r4", "r20", "xt"),
        ("CAP <= 1.75% (rng & SL)   2R", lambda d: d[(d.rng_pct <= 1.75) & (d.risk_pct <= 1.75)], "r10", "r4", "r20", "xt"),
        ("CAP <= 2.00% (rng & SL)   2R", lambda d: d[(d.rng_pct <= 2.00) & (d.risk_pct <= 2.00)], "r10", "r4", "r20", "xt"),
        ("CAP <= 2.50% (rng & SL)   2R", lambda d: d[(d.rng_pct <= 2.50) & (d.risk_pct <= 2.50)], "r10", "r4", "r20", "xt"),
        ("CAP <= 3.00% (rng & SL)   2R", lambda d: d[(d.rng_pct <= 3.00) & (d.risk_pct <= 3.00)], "r10", "r4", "r20", "xt"),
        ("CAP <= 4.00% (rng & SL)   2R", lambda d: d[(d.rng_pct <= 4.00) & (d.risk_pct <= 4.00)], "r10", "r4", "r20", "xt"),
    ]
    band_specs = [
        ("BAND 0.50% - 1.00%  2R", lambda d: d[(d.risk_pct >= 0.50) & (d.risk_pct < 1.00)], "r10", "r4", "r20", "xt"),
        ("BAND 1.00% - 1.50%  2R", lambda d: d[(d.risk_pct >= 1.00) & (d.risk_pct < 1.50)], "r10", "r4", "r20", "xt"),
        ("BAND 1.50% - 2.00%  2R", lambda d: d[(d.risk_pct >= 1.50) & (d.risk_pct < 2.00)], "r10", "r4", "r20", "xt"),
        ("BAND 2.00% - 3.00%  2R", lambda d: d[(d.risk_pct >= 2.00) & (d.risk_pct < 3.00)], "r10", "r4", "r20", "xt"),
        ("BAND 3.00% - 5.00%  2R", lambda d: d[(d.risk_pct >= 3.00) & (d.risk_pct <= 5.00)], "r10", "r4", "r20", "xt"),
        ("BAND 1.00% - 2.00%  2R", lambda d: d[(d.risk_pct >= 1.00) & (d.risk_pct <= 2.00)], "r10", "r4", "r20", "xt"),
        ("BAND 1.50% - 2.50%  2R", lambda d: d[(d.risk_pct >= 1.50) & (d.risk_pct <= 2.50)], "r10", "r4", "r20", "xt"),
        ("BAND 1.50% - 3.00%  2R", lambda d: d[(d.risk_pct >= 1.50) & (d.risk_pct <= 3.00)], "r10", "r4", "r20", "xt"),
        ("BAND 2.00% - 4.00%  2R", lambda d: d[(d.risk_pct >= 2.00) & (d.risk_pct <= 4.00)], "r10", "r4", "r20", "xt"),
        ("MIN_SL>=2% (rng<=1%) 2R", lambda d: d[d.rng_pct <= 1.0], "rf10", "rf4", "rf20", "xtf"),
        ("MIN_SL>=2% (rng<=2%) 2R", lambda d: d[d.rng_pct <= 2.0], "rf10", "rf4", "rf20", "xtf"),
    ]
    chand_specs = [
        ("BAND 1.00% - 2.00%  CHAND8", lambda d: d[(d.risk_pct >= 1.00) & (d.risk_pct <= 2.00)], "rc10", "rc4", "rc20", "xtc"),
        ("BAND 1.50% - 2.50%  CHAND8", lambda d: d[(d.risk_pct >= 1.50) & (d.risk_pct <= 2.50)], "rc10", "rc4", "rc20", "xtc"),
        ("BAND 1.50% - 3.00%  CHAND8", lambda d: d[(d.risk_pct >= 1.50) & (d.risk_pct <= 3.00)], "rc10", "rc4", "rc20", "xtc"),
        ("BAND 2.00% - 4.00%  CHAND8", lambda d: d[(d.risk_pct >= 2.00) & (d.risk_pct <= 4.00)], "rc10", "rc4", "rc20", "xtc"),
        ("BAND 3.00% - 5.00%  CHAND8", lambda d: d[(d.risk_pct >= 3.00) & (d.risk_pct <= 5.00)], "rc10", "rc4", "rc20", "xtc"),
    ]

    show_table("1. ALL33 · EMA233 ASSET-ONLY — CUMULATIVE CAP LADDER (0.75%..4.0%)", E233, cap_specs)
    show_table("2. ALL33 · EMA233 ASSET-ONLY — DISJOINT SL% BANDS + MIN_SL=2% FLOOR", E233, band_specs)
    show_table("3. ALL33 · EMA233 ASSET-ONLY — SL% BANDS + CHAND_3.25_TP8", E233, chand_specs)
    show_table("4. ALL33 · EMA233 BTC+ASSET — BEST BANDS (2R & CHAND8)", E233_BT, band_specs[4:] + chand_specs)
    show_table("5. ALL33 · SMA2200 (-5/0 & +.5) — BANDS (2R & CHAND8)", S22, band_specs[5:9] + chand_specs)
    show_table("6. OV25  · EMA233 BTC+ASSET — BEST BANDS (2R & CHAND8)", E233_BT[E233_BT.sym.isin(OV25)], band_specs[5:9] + chand_specs)
    show_table("7. BTC+ETH · EMA233 ASSET-ONLY — BANDS (0.5..3%)", E233[E233.sym.isin({"BTC", "ETH"})], band_specs[:5] + [band_specs[-1]], mo=2)


if __name__ == "__main__":
    main()
