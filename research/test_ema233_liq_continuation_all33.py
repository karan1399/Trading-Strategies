"""30m EMA(233) Trend-Join Liquidation Candle Breakout/Breakdown Test (ALL33 + OV25, 542d).

Tests user's exact continuation hypothesis (NO reversal wait):
  - Price < 30m EMA(233) -> SHORT when 30m close < liquidation spike candle LOW (TTL=12)
  - Price > 30m EMA(233) -> LONG  when 30m close > liquidation spike candle HIGH (TTL=12)
Compares 3 spike definitions cleanly:
  - SAME_SIDE (classic cascade join): SHORT after long_liq_z>1.75 | LONG after short_liq_z>1.75
  - OPP_SIDE  (failed squeeze break): SHORT after short_liq_z>1.75 | LONG after long_liq_z>1.75
  - ANY_LIQ   (any liq z > 1.75)
And 3 trend gates:
  - E233_AST (asset only)
  - E233_BT  (BTC + asset)
  - SMA2200  (BTC <=-5/>+0.5 + asset <0/>+0.5, apples-to-apples vs live reversal!)
Plus pre-specified flow-confirmed continuation (`FLOW`: S: fd4h<0 & oi_chg4<=0, L: fd4h>0 & oi_chg4>=0).
Plus correlation check vs live reversal (`SMA2200 PURE_OI BOS`)!
Strictly causal, exact 8h perpetual funding, 10bp & 20bp+0.15R stress, true all-calendar-day DSR & NW-HAC t-stat.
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
EXITS = ("FIXED_2R", "LK2R_1R_TR1R", "CHAND_3.25_TP8", "PART50_2R_CH325")


def pack(df_: pd.DataFrame, all_days: np.ndarray, rc: str, rc20: str, xc: str) -> tuple[np.ndarray, dict[str, Any]]:
    if len(df_) < 15:
        return np.zeros(len(all_days)), {"n": len(df_), "wr": 0.0, "pf": 0.0, "tot": 0.0, "t20": 0.0, "dd": 0.0, "sh": 0.0, "t": 0.0, "dsr": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0}
    x = run_c6_portfolio(df_.dropna(subset=[rc]), rc, xc, max_open=8).sort_values(xc).reset_index(drop=True)
    r = x[rc].to_numpy(float); r20 = x[rc20].to_numpy(float)
    te = x["ts_entry"].to_numpy(np.int64); xd = x[xc].to_numpy(np.int64) // 86400
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    dser = pd.Series(r).groupby(xd).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    sd = float(np.std(dser, ddof=1))
    sh = float(np.mean(dser) / sd * math.sqrt(365.0)) if sd > 0 else 0.0
    tnw, _ = nw_hac_tstat(dser, lags=7)
    _, dsr = deflated_sharpe(dser, m_trials=400)
    return dser, {
        "n": len(r), "wr": round(100.0 * (r > 0).mean(), 1), "pf": round(pf, 2),
        "tot": round(float(r.sum()), 1), "t20": round(float(r20.sum()), 1), "dd": round(dd, 1),
        "sh": round(sh, 2), "t": round(tnw, 2), "dsr": round(100.0 * dsr, 1),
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

    print("Extracting ALL33 liquidation breakout/breakdown continuation candidates...", flush=True)
    rows: list[dict[str, Any]] = []
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = df["fund_bp"].to_numpy(float) if "fund_bp" in df.columns else np.zeros(len(ts))
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        fd4h = pd.Series(df["fut_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(df["spot_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        prem_c = df["prem_close_bp"].to_numpy(float)
        oi_c4 = pd.Series(df["oi_usd"].to_numpy(float)).pct_change(4).to_numpy() * 100.0
        a_e233 = ema_dist_pct(pre_cl[sym], cl, 233)
        a_s2200 = sma_dist_pct(pre_cl[sym], cl, 2200)

        sk_s = sk_l = -1
        for i in range(300, len(ts) - 5):
            s_ok = np.isfinite(sz[i]) and sz[i] > 1.75
            l_ok = np.isfinite(lz[i]) and lz[i] > 1.75
            if not (s_ok or l_ok):
                continue
            # Check breakdown (short) & breakout (long) of spike candle L/H (no direction bias on liq side yet!)
            for side, sk_flag in (("short", i >= sk_s), ("long", i >= sk_l)):
                if not sk_flag:
                    continue
                conf = -1
                ext = hi[i] if side == "short" else lo[i]
                for j in range(i + 1, min(len(ts) - 4, i + 13)):
                    if side == "short":
                        ext = max(ext, hi[j])
                        if cl[j] < lo[i]: conf = j; break
                    else:
                        ext = min(ext, lo[j])
                        if cl[j] > hi[i]: conf = j; break
                if side == "short":
                    sk_s = (conf if conf >= 0 else i) + 2
                else:
                    sk_l = (conf if conf >= 0 else i) + 2
                if conf < 0 or atr[conf] <= 0:
                    continue
                tc = int(ts[conf]); bi = b_idx.get(tc)
                if bi is None:
                    continue
                # Classify spike type
                same_liq = bool((side == "short" and l_ok) or (side == "long" and s_ok))
                opp_liq = bool((side == "short" and s_ok) or (side == "long" and l_ok))
                # Continuation flow confirmation (causal!)
                flow_ok = bool(
                    (side == "short" and fd4h[i] < 0 and np.isfinite(oi_c4[conf]) and oi_c4[conf] <= 0.0)
                    or (side == "long" and fd4h[i] > 0 and np.isfinite(oi_c4[conf]) and oi_c4[conf] >= 0.0)
                )
                spot_flow_ok = bool(
                    (side == "short" and sd4h[i] < 0 and prem_c[i] < 0)
                    or (side == "long" and sd4h[i] > 0 and prem_c[i] > 0)
                )
                ep = float(op[conf + 1]); at = float(atr[conf])
                d_sl = max(3.0 * at, ((ext + 0.25 * at) - ep) if side == "short" else (ep - (ext - 0.25 * at)))
                slp = ep + d_sl if side == "short" else ep - d_sl
                rec: dict[str, Any] = {
                    "sym": sym, "side": side, "ts_entry": tc + 1800,
                    "same_liq": same_liq, "opp_liq": opp_liq,
                    "flow_ok": flow_ok, "spot_flow_ok": spot_flow_ok,
                    "be233": float(b_e233[bi]), "ae233": float(a_e233[conf]),
                    "bs2200": float(b_s2200[bi]), "as2200": float(a_s2200[conf]),
                    "be233_s": float(b_e233[bi]), "ae233_i": float(a_e233[i]),
                }
                for m in EXITS:
                    r10, xt = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, m, rt_bp=10.0)
                    r20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, m, rt_bp=20.0, slip_r=0.15)
                    rec[f"r_{m}"] = r10; rec[f"r20_{m}"] = r20; rec[f"xt_{m}"] = xt
                rows.append(rec)

    D = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    all_days = np.arange(int(D["ts_entry"].min() // 86400), int(D["xt_CHAND_3.25_TP8"].max() // 86400) + 1)
    print(f"Total raw breakout/breakdown liq events (ALL33): {len(D):,} (S={(D.side=='short').sum():,}, L={(D.side=='long').sum():,})\n")

    S, L = D[D.side == "short"], D[D.side == "long"]
    configs: list[tuple[str, pd.DataFrame]] = [
        ("E233_AST | SAME_LIQ (S:L_liq / L:S_liq)", pd.concat([S[(S.ae233 < 0) & S.same_liq], L[(L.ae233 > 0) & L.same_liq]])),
        ("E233_AST | OPP_LIQ  (S:S_liq / L:L_liq)", pd.concat([S[(S.ae233 < 0) & S.opp_liq],  L[(L.ae233 > 0) & L.opp_liq]])),
        ("E233_AST | ANY_LIQ",                      pd.concat([S[S.ae233 < 0], L[L.ae233 > 0]])),
        ("E233_BT  | SAME_LIQ",                     pd.concat([S[(S.be233 < 0) & (S.ae233 < 0) & S.same_liq], L[(L.be233 > 0) & (L.ae233 > 0) & L.same_liq]])),
        ("E233_BT  | OPP_LIQ",                      pd.concat([S[(S.be233 < 0) & (S.ae233 < 0) & S.opp_liq],  L[(L.be233 > 0) & (L.ae233 > 0) & L.opp_liq]])),
        ("E233_BT  | ANY_LIQ",                      pd.concat([S[(S.be233 < 0) & (S.ae233 < 0)], L[(L.be233 > 0) & (L.ae233 > 0)]])),
        ("E233_BT  | SAME_LIQ + FLOW(fd+OI)",       pd.concat([S[(S.be233 < 0) & (S.ae233 < 0) & S.same_liq & S.flow_ok], L[(L.be233 > 0) & (L.ae233 > 0) & L.same_liq & L.flow_ok]])),
        ("E233_BT  | SAME_LIQ + SPOT+PREM",         pd.concat([S[(S.be233 < 0) & (S.ae233 < 0) & S.same_liq & S.spot_flow_ok], L[(L.be233 > 0) & (L.ae233 > 0) & L.same_liq & L.spot_flow_ok]])),
        ("SMA2200  | SAME_LIQ (no extra filt)",     pd.concat([S[(S.bs2200 <= -5) & (S.as2200 < 0) & S.same_liq], L[(L.bs2200 > 0.5) & (L.as2200 > 0.5) & L.same_liq]])),
        ("SMA2200  | OPP_LIQ  (no extra filt)",     pd.concat([S[(S.bs2200 <= -5) & (S.as2200 < 0) & S.opp_liq],  L[(L.bs2200 > 0.5) & (L.as2200 > 0.5) & L.opp_liq]])),
        ("SMA2200  | SAME_LIQ + FLOW(fd+OI)",       pd.concat([S[(S.bs2200 <= -5) & (S.as2200 < 0) & S.same_liq & S.flow_ok], L[(L.bs2200 > 0.5) & (L.as2200 > 0.5) & L.same_liq & L.flow_ok]])),
        ("SMA2200  | SAME_LIQ + SPOT+PREM",         pd.concat([S[(S.bs2200 <= -5) & (S.as2200 < 0) & S.same_liq & S.spot_flow_ok], L[(L.bs2200 > 0.5) & (L.as2200 > 0.5) & L.same_liq & L.spot_flow_ok]])),
    ]

    print("=== ALL33 (ZERO SEL BIAS, C8, 10bp + FUNDING) — CONTINUATION BREAKOUT/BREAKDOWN ===")
    print(f"  {'Config | Exit':53s} | {'n':>4} {'WR':>5} {'PF':>4} {'Tot':>7} {'20bp':>6} {'DD':>6} {'Sh':>4} {'NWt':>4} {'DSR':>5} | {'IS':>6} {'VA':>5} {'OO':>6} {'DC':>5}")
    print("  " + "-" * 135)
    for cnm, cdf in configs:
        for m in ("FIXED_2R", "CHAND_3.25_TP8"):
            _, p = pack(cdf, all_days, f"r_{m}", f"r20_{m}", f"xt_{m}")
            print(f"  {cnm[:40]:40s} | {m[:10]:10s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['tot']:+6.1f}R {p['t20']:+6.1f} {p['dd']:5.1f} {p['sh']:4.2f} {p['t']:4.2f} {p['dsr']:4.1f}% | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+5.1f}")

    print("\n=== SIDE SPLIT ON BEST E233 & SMA2200 CONTINUATION (CHAND_3.25_TP8, ALL33) ===")
    for nm, cdf in [
        ("E233_AST SAME_LIQ", configs[0][1]),
        ("E233_BT  SAME_LIQ", configs[3][1]),
        ("E233_BT  SAME_LIQ+FLOW", configs[6][1]),
        ("E233_BT  SAME_LIQ+SPOT", configs[7][1]),
        ("SMA2200  SAME_LIQ+FLOW", configs[10][1]),
        ("SMA2200  SAME_LIQ+SPOT", configs[11][1]),
    ]:
        for sd_ in ("short", "long"):
            _, p = pack(cdf[cdf.side == sd_], all_days, "r_CHAND_3.25_TP8", "r20_CHAND_3.25_TP8", "xt_CHAND_3.25_TP8")
            print(f"  {nm:24s} {sd_:5s} | n={p['n']:4d} WR={p['wr']:4.1f}% PF={p['pf']:4.2f} Tot={p['tot']:+6.1f}R 20={p['t20']:+6.1f} DD={p['dd']:5.1f} Sh={p['sh']:4.2f} DSR={p['dsr']:4.1f}%")

    print("\n=== OV25 CHECK (COMPARABLE TO LIVE) — CHAND_3.25_TP8 & FIXED_2R ===")
    for nm, cdf in [
        ("E233_AST SAME_LIQ", configs[0][1]),
        ("E233_BT  SAME_LIQ", configs[3][1]),
        ("E233_BT  OPP_LIQ",  configs[4][1]),
        ("E233_BT  SAME_LIQ+SPOT", configs[7][1]),
        ("SMA2200  SAME_LIQ+SPOT", configs[11][1]),
    ]:
        sub = cdf[cdf.sym.isin(OV25)]
        for m in ("FIXED_2R", "CHAND_3.25_TP8"):
            _, p = pack(sub, all_days, f"r_{m}", f"r20_{m}", f"xt_{m}")
            print(f"  {nm:24s} {m[:10]:10s} | n={p['n']:4d} WR={p['wr']:4.1f}% PF={p['pf']:4.2f} Tot={p['tot']:+6.1f}R 20={p['t20']:+6.1f} DD={p['dd']:5.1f} Sh={p['sh']:4.2f} DSR={p['dsr']:4.1f}%")


if __name__ == "__main__":
    main()
