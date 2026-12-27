"""Exact User Hypothesis Test: 30m EMA(233) + Yellow/Blue Liq Candle (Range<=1%) + Close Breakout + SL<=1% + 1:2 RR.

Reads exact parameters from user's 3 BTCUSDT 30m screenshots (2026-12-24 05:30 X vs 08:00 checkmark):
  - LONG : close > 30m EMA(233) + YELLOW candle (short_liq_z > thr & short_liq > long_liq)
           + candle range (H-L)/L <= rng_cap (1.0%) + 30m close > spike_high within TTL bars
           + SL below spike_low (risk = (ep - sl)/ep <= sl_cap (1.0%)) + TP = 2.0R
  - SHORT: close < 30m EMA(233) + BLUE candle (long_liq_z > thr & long_liq > short_liq)
           + candle range (H-L)/H <= rng_cap (1.0%) + 30m close < spike_low within TTL bars
           + SL above spike_high (risk = (sl - ep)/ep <= sl_cap (1.0%)) + TP = 2.0R
Tests across ALL33 (zero selection bias), OV25, BTC+ETH, and BTC alone, with:
  - Maker 4bp RT + 8h funding (optimistic Delta post_only)
  - Taker 10bp RT + 8h funding (realistic baseline)
  - Stress 20bp RT + 0.15R slip + 8h funding
  - True ALL-calendar-day Sharpe, NW-HAC t-stat (7 lags), DSR (m=400), IS/VA/OO/DC splits!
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
    if len(sub) < 5:
        return {"n": len(sub), "wr": 0.0, "pf": 0.0, "tot4": 0.0, "tot": 0.0, "t20": 0.0, "dd": 0.0, "sh": 0.0, "t": 0.0, "dsr": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0, "avg_risk_pct": 0.0}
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
        "n": len(r), "wr": round(100.0 * (r > 0).mean(), 1), "pf": round(pf, 2),
        "tot4": round(float(r4.sum()), 1), "tot": round(float(r.sum()), 1), "t20": round(float(r20.sum()), 1),
        "dd": round(dd, 1), "sh": round(sh, 2), "t": round(tnw, 2), "dsr": round(100.0 * dsr, 1),
        "is": round(float(r[te < TS_VAL].sum()), 1),
        "va": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
        "oo": round(float(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum()), 1),
        "dc": round(float(r[te >= TS_DEC05].sum()), 1),
        "avg_risk_pct": round(float(x["risk_pct"].mean()), 2),
    }


def main() -> None:
    print("Pre-seeding ALL33 crypto assets...", flush=True)
    pre_cl = {s: (build_pre_ov19(s)[1] if s in OV19 else fetch_pre_30m(s, max_bars=4000)[1]) for s in ALL33}
    btc_df = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    bts = btc_df["ts"].to_numpy(np.int64); bcl = btc_df["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_e233 = ema_dist_pct(pre_cl["BTC"], bcl, 233)
    b_s2200 = sma_dist_pct(pre_cl["BTC"], bcl, 2200)

    # Verify user's exact BTC Dec 24 08:00 UTC bar!
    t_u = int(pd.Timestamp("2026-12-24T08:00:00Z").timestamp())
    if t_u in b_idx:
        k = b_idx[t_u]
        blz = fast_posmed_z(btc_df["long_liq_usd"].to_numpy(float), 288)
        bsz = fast_posmed_z(btc_df["short_liq_usd"].to_numpy(float), 288)
        rng_u = (btc_df["high"].iat[k] - btc_df["low"].iat[k]) / btc_df["low"].iat[k] * 100.0
        print(f"CHECK USER BAR 2026-12-24 08:00Z: O={btc_df['open'].iat[k]:.1f} H={btc_df['high'].iat[k]:.1f} L={btc_df['low'].iat[k]:.1f} C={btc_df['close'].iat[k]:.1f} rng={rng_u:.2f}% short_z={bsz[k]:.2f} b_e233={b_e233[k]:+.2f}%", flush=True)

    # Extract ALL yellow/blue liq spike events with rng <= 2.0% and TTL <= 5 bars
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
            # YELLOW = short liq spike (dominant) -> LONG on close > hi[i]
            # BLUE   = long liq spike (dominant)  -> SHORT on close < lo[i]
            for side, zval, dom in (
                ("long", float(sz[i]) if np.isfinite(sz[i]) else -9.0, slq[i] > llq[i]),
                ("short", float(lz[i]) if np.isfinite(lz[i]) else -9.0, llq[i] > slq[i]),
            ):
                if zval <= 1.50 or not dom:
                    continue
                rng_pct = (hi[i] - lo[i]) / max(1e-12, lo[i] if side == "long" else hi[i]) * 100.0
                if rng_pct > 2.0:
                    continue
                # Find first bar j in [i+1 .. i+5] closing beyond spike high/low (fail if opposite extreme broken first? test pure close > H / < L like user chart!)
                conf = -1; broken_opp = False
                for j in range(i + 1, min(len(ts) - 5, i + 6)):
                    if side == "long":
                        if cl[j] < lo[i]: broken_opp = True; break
                        if cl[j] > hi[i]: conf = j; break
                    else:
                        if cl[j] > hi[i]: broken_opp = True; break
                        if cl[j] < lo[i]: conf = j; break
                if conf < 0 or broken_opp or atr[conf] <= 0:
                    continue
                tc = int(ts[conf]); bi = b_idx.get(tc); bi_sp = b_idx.get(int(ts[i]))
                if bi is None or bi_sp is None:
                    continue
                ep = float(op[conf + 1])
                slp = float(lo[i]) if side == "long" else float(hi[i])
                risk = (ep - slp) if side == "long" else (slp - ep)
                if risk <= 1e-12:
                    continue
                risk_pct = risk / ep * 100.0
                if risk_pct > 2.5:
                    continue
                r4, xt = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "FIXED_2R", rt_bp=4.0)
                r10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "FIXED_2R", rt_bp=10.0)
                r20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "FIXED_2R", rt_bp=20.0, slip_r=0.15)
                rc10, xtc = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "CHAND_3.25_TP8", rt_bp=10.0)
                rc4, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "CHAND_3.25_TP8", rt_bp=4.0)
                rc20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)
                rl10, xtl = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "LK2R_1R_TR1R", rt_bp=10.0)
                rl4, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "LK2R_1R_TR1R", rt_bp=4.0)
                rl20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, float(atr[conf]), "LK2R_1R_TR1R", rt_bp=20.0, slip_r=0.15)
                rows.append({
                    "sym": sym, "side": side, "ts_entry": tc + 1800, "z": zval,
                    "rng_pct": rng_pct, "risk_pct": risk_pct, "bars": conf - i,
                    "ae233_sp": float(a_e233[i]), "ae233_cf": float(a_e233[conf]),
                    "be233_cf": float(b_e233[bi]), "bs2200_cf": float(b_s2200[bi]), "as2200_cf": float(a_s2200[conf]),
                    "r4": r4, "r10": r10, "r20": r20, "xt": xt,
                    "rc4": rc4, "rc10": rc10, "rc20": rc20, "xtc": xtc,
                    "rl4": rl4, "rl10": rl10, "rl20": rl20, "xtl": xtl,
                })

    D = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    all_days = np.arange(int(D["ts_entry"].min() // 86400), int(D["xtc"].max() // 86400) + 1)
    print(f"Total tight yellow/blue liq breakout events (ALL33, z>1.5, rng<=2%, TTL<=5): {len(D):,} (L={(D.side=='long').sum():,}, S={(D.side=='short').sum():,})\n")

    def e233_mask(df_: pd.DataFrame, bt: bool = False) -> pd.DataFrame:
        m = ((df_.side == "long") & (df_.ae233_sp > 0)) | ((df_.side == "short") & (df_.ae233_sp < 0))
        if bt:
            m &= ((df_.side == "long") & (df_.be233_cf > 0)) | ((df_.side == "short") & (df_.be233_cf < 0))
        return df_[m]

    def s22_mask(df_: pd.DataFrame) -> pd.DataFrame:
        return df_[((df_.side == "long") & (df_.bs2200_cf > 0.5) & (df_.as2200_cf > 0.5)) | ((df_.side == "short") & (df_.bs2200_cf <= -5.0) & (df_.as2200_cf < 0.0))]

    variants = [
        ("U1 EXACT (z>1.75 rng<=1% sl<=1% TTL=2) 2R",   lambda d: e233_mask(d[(d.z > 1.75) & (d.rng_pct <= 1.0) & (d.risk_pct <= 1.0) & (d.bars <= 2)]), "r10", "r4", "r20", "xt"),
        ("U2 NEXT1 (z>1.75 rng<=1% sl<=1% TTL=1) 2R",   lambda d: e233_mask(d[(d.z > 1.75) & (d.rng_pct <= 1.0) & (d.risk_pct <= 1.0) & (d.bars == 1)]), "r10", "r4", "r20", "xt"),
        ("U3 TTL5  (z>1.75 rng<=1% sl<=1% TTL=5) 2R",   lambda d: e233_mask(d[(d.z > 1.75) & (d.rng_pct <= 1.0) & (d.risk_pct <= 1.0) & (d.bars <= 5)]), "r10", "r4", "r20", "xt"),
        ("U4 Z2.0  (z>2.00 rng<=1% sl<=1% TTL=3) 2R",   lambda d: e233_mask(d[(d.z > 2.00) & (d.rng_pct <= 1.0) & (d.risk_pct <= 1.0) & (d.bars <= 3)]), "r10", "r4", "r20", "xt"),
        ("U5 Z2.5  (z>2.50 rng<=1% sl<=1% TTL=3) 2R",   lambda d: e233_mask(d[(d.z > 2.50) & (d.rng_pct <= 1.0) & (d.risk_pct <= 1.0) & (d.bars <= 3)]), "r10", "r4", "r20", "xt"),
        ("U6 BTC+A (z>1.75 rng<=1% sl<=1% TTL=3) 2R",   lambda d: e233_mask(d[(d.z > 1.75) & (d.rng_pct <= 1.0) & (d.risk_pct <= 1.0) & (d.bars <= 3)], bt=True), "r10", "r4", "r20", "xt"),
        ("U7 RNG15 (z>1.75 rng<=1.5 sl<=1.5 TTL=3) 2R", lambda d: e233_mask(d[(d.z > 1.75) & (d.rng_pct <= 1.5) & (d.risk_pct <= 1.5) & (d.bars <= 3)]), "r10", "r4", "r20", "xt"),
        ("U8 SMA22 (z>1.75 rng<=1% sl<=1% TTL=3) 2R",   lambda d: s22_mask(d[(d.z > 1.75) & (d.rng_pct <= 1.0) & (d.risk_pct <= 1.0) & (d.bars <= 3)]), "r10", "r4", "r20", "xt"),
        ("U9  U1 + CHAND_3.25_TP8",                     lambda d: e233_mask(d[(d.z > 1.75) & (d.rng_pct <= 1.0) & (d.risk_pct <= 1.0) & (d.bars <= 2)]), "rc10", "rc4", "rc20", "xtc"),
        ("U10 U4 + LK2R_1R_TR1R",                       lambda d: e233_mask(d[(d.z > 2.00) & (d.rng_pct <= 1.0) & (d.risk_pct <= 1.0) & (d.bars <= 3)]), "rl10", "rl4", "rl20", "xtl"),
        ("U11 U6 + CHAND_3.25_TP8",                     lambda d: e233_mask(d[(d.z > 1.75) & (d.rng_pct <= 1.0) & (d.risk_pct <= 1.0) & (d.bars <= 3)], bt=True), "rc10", "rc4", "rc20", "xtc"),
        ("U12 U8(SMA22) + CHAND_3.25_TP8",              lambda d: s22_mask(d[(d.z > 1.75) & (d.rng_pct <= 1.0) & (d.risk_pct <= 1.0) & (d.bars <= 3)]), "rc10", "rc4", "rc20", "xtc"),
    ]

    for unm, subD, mo in [("ALL33 (ZERO SEL BIAS, C8)", D, 8), ("OV25 (C8)", D[D.sym.isin(OV25)], 8), ("BTC + ETH ONLY", D[D.sym.isin({"BTC", "ETH"})], 2), ("BTC ONLY", D[D.sym == "BTC"], 1)]:
        print(f"=== {unm} (4bp=maker | 10bp=taker | 20bp=+0.15R slip, ALL + 8h funding) ===")
        print(f"  {'Variant':44s} | {'n':>4} {'SL%':>4} {'WR':>5} {'PF':>4} {'4bp':>6} {'10bp':>6} {'20bp':>6} {'DD':>5} {'Sh':>5} {'NWt':>5} {'DSR':>5} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4}")
        print("  " + "-" * 138)
        for nm, fn, rc, rc4, rc20, xc in variants:
            p = pack(fn(subD), all_days, rc, rc4, rc20, xc, max_open=mo)
            print(f"  {nm:44s} | {p['n']:4d} {p['avg_risk_pct']:4.2f} {p['wr']:4.1f}% {p['pf']:4.2f} {p['tot4']:+6.1f} {p['tot']:+6.1f} {p['t20']:+6.1f} {p['dd']:5.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")
        print("")

    # Side split on U1, U4, U6 (ALL33)
    print("=== SIDE SPLIT (ALL33, 10bp + FUND) ===")
    for nm, sub in [
        ("U1 EXACT TTL=2 2R", e233_mask(D[(D.z > 1.75) & (D.rng_pct <= 1.0) & (D.risk_pct <= 1.0) & (D.bars <= 2)])),
        ("U4 Z2.0  TTL=3 2R", e233_mask(D[(D.z > 2.00) & (D.rng_pct <= 1.0) & (D.risk_pct <= 1.0) & (D.bars <= 3)])),
        ("U6 BTC+A TTL=3 2R", e233_mask(D[(D.z > 1.75) & (D.rng_pct <= 1.0) & (D.risk_pct <= 1.0) & (D.bars <= 3)], bt=True)),
        ("U11 BTC+A CHAND8",  e233_mask(D[(D.z > 1.75) & (D.rng_pct <= 1.0) & (D.risk_pct <= 1.0) & (D.bars <= 3)], bt=True)),
    ]:
        rc, rc4, rc20, xc = ("rc10", "rc4", "rc20", "xtc") if "CHAND8" in nm else ("r10", "r4", "r20", "xt")
        for sd_ in ("long", "short"):
            p = pack(sub[sub.side == sd_], all_days, rc, rc4, rc20, xc, max_open=8)
            print(f"  {nm:20s} {sd_:5s} | n={p['n']:4d} WR={p['wr']:4.1f}% PF={p['pf']:4.2f} 4bp={p['tot4']:+6.1f} 10bp={p['tot']:+6.1f} 20bp={p['t20']:+6.1f} DD={p['dd']:5.1f} Sh={p['sh']:+5.2f} DSR={p['dsr']:4.1f}%")


if __name__ == "__main__":
    main()
