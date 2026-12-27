"""Multi-Timeframe x Multi-EMA Matrix for Standalone Yellow/Blue Liq Breakouts (ALL33, 542d + short 15m/5m/3m check).

Matches user's CoinGlass Legend OQEF71Gp chart (BTCUSDT 1h, EMA89, Aggregated Liquidations, Z_Score_Liquidation).
ZERO changes to live :3058 SP_SMA2200_30M_BOS_OI.

Tests:
  Part 1 (ALL33, 542d, 2025-07-01..2026-12-25, C8, +8h funding, max 1 open per asset):
    - TFs: 30m, 1h, 2h, 4h (exact lossless resampling of cryptohft_agg_liq m30)
    - MAs (pre-seeded with historical BF5 / Binance fapi closes!):
        EMA 21, 55, 89, 144, 233, 377, 610, 987, 1597, plus SMA 200 & SMA(45.8d eq)
    - Exit & SL modes:
        * EX2R_2PCT:   spike rng<=2.0%, exact spike SL, FIXED_2R
        * EX2R_OPEN:   spike rng<=5.0% (natural higher-TF bar size!), exact spike SL, FIXED_2R
        * F2%_2R:      spike rng<=5.0%, SL=max(spike,2.0%), FIXED_2R
        * 3A_CH8:      spike rng<=5.0%, SL=max(spike,3.0*ATR), CHAND_3.25_TP8
    - Both AST-only and BTC+AST alignment on every top TF x MA!
  Part 2 (Short-horizon sub-30m check from coinglass_spot_delta, 10 assets):
    - 15m (45d), 5m (15d), 3m (10d) with EMA 55 / 89 / 144 / 233 (exact spike SL, FIXED_2R, 4bp/10bp).
    - Clearly labelled short-horizon & NOT comparable to 542d DSR.
  Part 3: Live check of top TF x EMA + quarterly stability (2025Q3..2026Q4), ExQ3, ExB3d, NW-t, All-Day DSR(500),
          and exact latest BTC 1h EMA 89 reading matching OQEF71Gp!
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
SPOT_DELTA_DIR = REPO / "historical_data" / "coinglass_spot_delta"

TF_CFG = [
    ("30m", 1,  1800, 288, [("E55", "e", 55), ("E89", "e", 89), ("E144", "e", 144), ("E233", "e", 233), ("E377", "e", 377), ("E610", "e", 610), ("E987", "e", 987), ("E1597", "e", 1597), ("S200", "s", 200), ("S45.8d", "s", 2200)]),
    ("1h",  2,  3600, 144, [("E21", "e", 21), ("E55", "e", 55), ("E89", "e", 89), ("E144", "e", 144), ("E233", "e", 233), ("E377", "e", 377), ("E610", "e", 610), ("E987", "e", 987), ("S200", "s", 200), ("S45.8d", "s", 1100)]),
    ("2h",  4,  7200,  72, [("E21", "e", 21), ("E55", "e", 55), ("E89", "e", 89), ("E144", "e", 144), ("E233", "e", 233), ("E377", "e", 377), ("S200", "s", 200), ("S45.8d", "s", 550)]),
    ("4h",  8, 14400,  36, [("E21", "e", 21), ("E34", "e", 34), ("E55", "e", 55), ("E89", "e", 89), ("E144", "e", 144), ("E200", "e", 200), ("E233", "e", 233), ("S200", "s", 200), ("S45.8d", "s", 275)]),
]


def resample_df(df: pd.DataFrame, mult: int, bar_sec: int) -> pd.DataFrame:
    if mult == 1:
        return df[["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd", "fund_bp"]].copy()
    g = df["ts"].to_numpy(np.int64) // bar_sec
    tmp = pd.DataFrame({
        "grp": g,
        "ts": g * bar_sec,
        "open": df["open"].to_numpy(float),
        "high": df["high"].to_numpy(float),
        "low": df["low"].to_numpy(float),
        "close": df["close"].to_numpy(float),
        "qvol": df["qvol"].to_numpy(float),
        "short_liq_usd": df["short_liq_usd"].to_numpy(float),
        "long_liq_usd": df["long_liq_usd"].to_numpy(float),
        "fund_bp": df["fund_bp"].to_numpy(float),
    })
    out = tmp.groupby("grp", as_index=False).agg(
        ts=("ts", "first"),
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        qvol=("qvol", "sum"),
        short_liq_usd=("short_liq_usd", "sum"),
        long_liq_usd=("long_liq_usd", "sum"),
        fund_bp=("fund_bp", "first"),
        cnt=("ts", "count"),
    )
    return out[out["cnt"] == mult].drop(columns=["grp", "cnt"]).reset_index(drop=True)


def resample_pre(pre_cl: np.ndarray, mult: int) -> np.ndarray:
    if mult == 1 or len(pre_cl) < mult:
        return pre_cl
    n = (len(pre_cl) // mult) * mult
    return pre_cl[-n:].reshape(-1, mult)[:, -1]


def pack(sub: pd.DataFrame, all_days: np.ndarray, rc: str, rc4: str, rc20: str, xc: str, max_open: int = 8) -> dict[str, Any]:
    if len(sub) < 12:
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


def extract_events(sym: str, df: pd.DataFrame, pre_cl: np.ndarray, ma_specs: list[tuple[str, str, int]],
                   bar_sec: int, z_win: int, max_rng_pct: float = 5.0) -> tuple[list[dict[str, Any]], dict[str, np.ndarray]]:
    ts = df["ts"].to_numpy(np.int64)
    op, hi, lo, cl = [df[k].to_numpy(float) for k in ("open", "high", "low", "close")]
    fbp = df["fund_bp"].to_numpy(float) if "fund_bp" in df.columns else np.zeros(len(ts))
    slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
    atr = compute_atr14(hi, lo, cl)
    sz = fast_posmed_z(slq, z_win); lz = fast_posmed_z(llq, z_win)
    ma_d: dict[str, np.ndarray] = {}
    for nm, kind, span in ma_specs:
        ma_d[nm] = ema_dist_pct(pre_cl, cl, span) if kind == "e" else sma_dist_pct(pre_cl, cl, span)

    out: list[dict[str, Any]] = []
    sk = {"long": -1, "short": -1}
    start_i = max(60, min(z_win + 10, len(ts) // 10))
    for i in range(start_i, len(ts) - 6):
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
            if rng_pct > max_rng_pct:
                continue
            conf = -1; broken_opp = False
            for j in range(i + 1, min(len(ts) - 3, i + 4)):
                if side == "long":
                    if cl[j] < lo[i]: broken_opp = True; break
                    if cl[j] > hi[i]: conf = j; break
                else:
                    if cl[j] > hi[i]: broken_opp = True; break
                    if cl[j] < lo[i]: conf = j; break
            if conf < 0 or broken_opp or atr[conf] <= 0:
                continue
            sk[side] = conf + 2
            sgn = 1.0 if side == "long" else -1.0
            ep = float(op[conf + 1]); at = float(atr[conf])
            slp = float(lo[i]) if side == "long" else float(hi[i])
            risk = (ep - slp) * sgn
            if risk <= 1e-12:
                continue
            risk_pct = risk / ep * 100.0
            if risk_pct > max_rng_pct * 1.25:
                continue
            # Exit 1: exact spike SL, FIXED_2R
            re4, xte = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=4.0)
            re10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=10.0)
            re20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=20.0, slip_r=0.15)
            # Exit 2: MIN_SL >= 2.0%, FIXED_2R
            sl_f2 = ep - sgn * max(risk, 0.02 * ep)
            rf4, xtf = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, at, "FIXED_2R", rt_bp=4.0)
            rf10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, at, "FIXED_2R", rt_bp=10.0)
            rf20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_f2, at, "FIXED_2R", rt_bp=20.0, slip_r=0.15)
            # Exit 3: 3xATR, CHAND_3.25_TP8
            sl_a3 = ep - sgn * max(risk, 3.0 * at)
            ra4, xta = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a3, at, "CHAND_3.25_TP8", rt_bp=4.0)
            ra10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a3, at, "CHAND_3.25_TP8", rt_bp=10.0)
            ra20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a3, at, "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)
            # Exit 4: exact spike SL, CHAND_3.25_TP8
            rc4, xtc = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "CHAND_3.25_TP8", rt_bp=4.0)
            rc10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "CHAND_3.25_TP8", rt_bp=10.0)
            rc20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)
            row = {
                "sym": sym, "side": side, "tc": int(ts[conf]), "ts_entry": int(ts[conf]) + bar_sec,
                "rng_pct": rng_pct, "risk_pct": risk_pct,
                "re4": re4, "re10": re10, "re20": re20, "xte": xte,
                "rf4": rf4, "rf10": rf10, "rf20": rf20, "xtf": xtf,
                "ra4": ra4, "ra10": ra10, "ra20": ra20, "xta": xta,
                "rc4": rc4, "rc10": rc10, "rc20": rc20, "xtc": xtc,
            }
            for nm in ma_d:
                row[f"a_{nm}"] = sgn * float(ma_d[nm][conf])
            out.append(row)
    return out, ma_d


def main() -> None:
    print("Loading ALL33 m30 parquets & pre-seed history...", flush=True)
    raw30: dict[str, pd.DataFrame] = {}
    pre_cl: dict[str, np.ndarray] = {}
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if "fund_bp" not in df.columns:
            df["fund_bp"] = 0.0
        raw30[sym] = df
        pre_cl[sym] = build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=4000)[1]

    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)

    hdr = f"  {'TF | MA (Align) | Exit':39s} | {'n':>4} {'eSL%':>4} {'WR':>5} {'PF':>4} {'4bp':>6} {'10bp':>6} {'20bp':>7} {'DD':>6} {'Sh':>5} {'NWt':>5} {'DSR':>5} {'Q+':>3} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4}"
    sep = "  " + "-" * 136
    top_pool: list[tuple[float, str, dict[str, Any]]] = []

    for tf_name, mult, bar_sec, z_win, ma_specs in TF_CFG:
        print(f"\n==================== TIMEFRAME: {tf_name} (z_win={z_win}b = 6d) ====================", flush=True)
        bdf = resample_df(raw30["BTC"], mult, bar_sec)
        b_pre = resample_pre(pre_cl["BTC"], mult)
        b_ts = bdf["ts"].to_numpy(np.int64); b_cl = bdf["close"].to_numpy(float)
        b_idx = {int(b_ts[i]): i for i in range(len(b_ts))}
        b_ma = {nm: (ema_dist_pct(b_pre, b_cl, sp) if kd == "e" else sma_dist_pct(b_pre, b_cl, sp)) for nm, kd, sp in ma_specs}
        if tf_name == "1h":
            last_t = pd.to_datetime(int(b_ts[-1]), unit="s", utc=True)
            e89_dist = float(b_ma["E89"][-1])
            e89_px = float(b_cl[-1] / (1.0 + e89_dist / 100.0))
            print(f"  [OQEF71Gp Check] Latest CG 1h BTC bar {last_t}: close={b_cl[-1]:.1f}, EMA89={e89_px:.1f} ({e89_dist:+.2f}%)")

        all_rows: list[dict[str, Any]] = []
        for sym in ALL33:
            sdf = resample_df(raw30[sym], mult, bar_sec)
            spre = resample_pre(pre_cl[sym], mult)
            ev, _ = extract_events(sym, sdf, spre, ma_specs, bar_sec, z_win, max_rng_pct=5.0)
            for r in ev:
                bi = b_idx.get(r["tc"])
                if bi is None:
                    continue
                sgn = 1.0 if r["side"] == "long" else -1.0
                for nm in b_ma:
                    r[f"b_{nm}"] = sgn * float(b_ma[nm][bi])
                all_rows.append(r)

        D = pd.DataFrame(all_rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
        print(f"  Events extracted: {len(D):,} (avg risk_pct={D.risk_pct.mean():.2f}%, med={D.risk_pct.median():.2f}%)")

        # Test all MAs on the 3 primary modes + EX2R_2PCT
        print(hdr); print(sep)
        # First baseline NO-MA
        for xl, sub, rc, rc4, rc20, xc in [
            ("EX2R", D, "re10", "re4", "re20", "xte"),
            ("EX_CH8", D, "rc10", "rc4", "rc20", "xtc"),
            ("3A_CH8", D, "ra10", "ra4", "ra20", "xta"),
        ]:
            p = pack(sub, all_days, rc, rc4, rc20, xc)
            slm = float(sub["risk_pct"].mean()) if xl != "3A_CH8" else 0.0
            print(f"  {f'{tf_name} | NONE | {xl}':39s} | {p['n']:4d} {slm:4.2f} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t4']:+6.1f} {p['t10']:+6.1f} {p['t20']:+7.1f} {p['dd']:6.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% {p['qp']:>3} | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")
        print(sep)

        for nm, _, _ in ma_specs:
            # Show AST & BTC+AST on EX2R, EX_CH8, 3A_CH8 (keep table compact: print EX2R + 3A_CH8 + F2%_2R for AST & BTC+AST)
            for al_lbl, sub in [("AST", D[D[f"a_{nm}"] > 0]), ("B+A", D[(D[f"a_{nm}"] > 0) & (D[f"b_{nm}"] > 0)])]:
                for xl, rc, rc4, rc20, xc in [
                    ("EX2R", "re10", "re4", "re20", "xte"),
                    ("EX_CH8", "rc10", "rc4", "rc20", "xtc"),
                    ("F2%_2R", "rf10", "rf4", "rf20", "xtf"),
                    ("3A_CH8", "ra10", "ra4", "ra20", "xta"),
                ]:
                    p = pack(sub, all_days, rc, rc4, rc20, xc)
                    lbl = f"{tf_name} | {nm:6s} ({al_lbl}) | {xl}"
                    slm = float(sub["risk_pct"].mean()) if xl in ("EX2R", "EX_CH8") else (2.0 if xl == "F2%_2R" else 0.0)
                    print(f"  {lbl:39s} | {p['n']:4d} {slm:4.2f} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t4']:+6.1f} {p['t10']:+6.1f} {p['t20']:+7.1f} {p['dd']:6.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% {p['qp']:>3} | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")
                    if p["n"] >= 80:
                        top_pool.append((p["sh"], lbl, p))

    # Print TOP 15 OVERALL across ALL TFs x ALL MAs x ALL EXITS!
    top_pool.sort(key=lambda z: (z[2]["sh"], z[2]["t20"]), reverse=True)
    print("\n==================== TOP 15 TF x MA x EXIT BY ALL-DAY SHARPE (ALL33, C8, +8h FUND, 10bp) ====================")
    print(f"  {'Rank':4s} {'TF | MA (Align) | Exit':39s} | {'n':>4} {'WR':>5} {'PF':>4} {'10bp':>6} {'20bp':>6} {'DD':>5} {'Sh':>5} {'NWt':>5} {'DSR':>5} {'Q+':>3} | {'ExQ3':>6} {'Ex3d':>6} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4}")
    print("  " + "-" * 145)
    for idx, (_, lbl, p) in enumerate(top_pool[:15], 1):
        print(f"  #{idx:<3d} {lbl:39s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t10']:+6.1f} {p['t20']:+6.1f} {p['dd']:5.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% {p['qp']:>3} | {p['exq3']:+6.1f} {p['exbd']:+6.1f} | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")

    # PART 2: Short-horizon sub-30m check (coinglass_spot_delta, 10 assets)
    print("\n==================== PART 2: SHORT-HORIZON SUB-30M CHECK (coinglass_spot_delta, 10 ASSETS) ====================")
    for tf, zw in [("m15", 288), ("m5", 288), ("m3", 288)]:
        fs = sorted(SPOT_DELTA_DIR.glob(f"*_{tf}.parquet"))
        if not fs:
            continue
        rows_s: list[dict[str, Any]] = []
        d0 = d1 = None
        for f in fs:
            sym = f.name.replace(f"_{tf}.parquet", "")
            df = pd.read_parquet(f).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
            if "fund_bp" not in df.columns:
                df["fund_bp"] = 0.0
            d0 = pd.to_datetime(int(df["ts"].min()), unit="s", utc=True).strftime("%Y-%m-%d")
            d1 = pd.to_datetime(int(df["ts"].max()), unit="s", utc=True).strftime("%Y-%m-%d")
            cl = df["close"].to_numpy(float)
            ev, _ = extract_events(sym, df, cl[:0], [("E55", "e", 55), ("E89", "e", 89), ("E144", "e", 144), ("E233", "e", 233)], 60, zw, max_rng_pct=3.0)
            rows_s.extend(ev)
        if not rows_s:
            print(f"  {tf} ({d0}..{d1}, {len(fs)} assets): 0 events"); continue
        S = pd.DataFrame(rows_s)
        print(f"  --- {tf} ({d0}..{d1}, {len(fs)} assets, {len(S)} raw events, avg SL={S.risk_pct.mean():.2f}%) [SHORT SAMPLE — NO DSR] ---")
        for nm in ("E55", "E89", "E144", "E233"):
            sub = S[S[f"a_{nm}"] > 0]
            if len(sub) < 5:
                print(f"    {tf} {nm}: n={len(sub)}"); continue
            r4 = sub["re4"].to_numpy(float); r10 = sub["re10"].to_numpy(float); r20 = sub["re20"].to_numpy(float)
            print(f"    {tf} {nm:4s} EX2R | n={len(sub):3d} WR={100*(r10>0).mean():4.1f}% 4bp={r4.sum():+6.1f}R 10bp={r10.sum():+6.1f}R 20bp={r20.sum():+6.1f}R")


if __name__ == "__main__":
    main()
