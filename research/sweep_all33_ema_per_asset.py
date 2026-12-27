"""All-33 Crypto Asset (OV19 + ALL 14 EXTRA14 w/ Real Binance OI) Multi-EMA Audit.

Checks whether ANY of the 8 currently excluded EXTRA14 assets (APT, GTC, HBAR, LDO, ONDO, STRK, TAO, TIA)
qualify under longer/shorter EMAs, AND reports full-33 portfolio metrics across 11 EMA spans!
"""
from __future__ import annotations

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
from research.backtest_expanded_crypto_33 import (
    CG_DIR, EXTRA14, EXTRA_OI_DIR, OV19, sim_30m_chand8,
)
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m

SPANS = (1000, 1440, 1597, 1800, 2000, 2200, 2584, 2880, 3200, 3600, 4181)
EXTRA6 = ("ARB", "ETC", "INJ", "OP", "SEI", "SUI")
EXTRA8 = ("APT", "GTC", "HBAR", "LDO", "ONDO", "STRK", "TAO", "TIA")
ALL33 = list(OV19) + list(EXTRA14)


def stats(d: pd.DataFrame, max_open: int = 8) -> dict[str, Any]:
    if len(d) < 10:
        return {"n": len(d), "wr": 0.0, "pf": 0.0, "tot": 0.0, "t20": 0.0, "dd": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0, "dsr": 0.0}
    x = run_c6_portfolio(d.dropna(subset=["r"]), "r", "xt", max_open=max_open).sort_values("xt").reset_index(drop=True)
    r = x["r"].to_numpy(float); r20 = x["r20"].to_numpy(float)
    te = x["ts_entry"].to_numpy(np.int64); xt = x["xt"].to_numpy(np.int64)
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    days = pd.Series(r).groupby(xt // 86400).sum()
    _, dsr = deflated_sharpe(days.to_numpy(float), m_trials=350)
    return {
        "n": len(r), "wr": round(100.0 * (r > 0).mean(), 1), "pf": round(pf, 2),
        "tot": round(float(r.sum()), 1), "t20": round(float(r20.sum()), 1), "dd": round(dd, 1),
        "is": round(float(r[te < TS_VAL].sum()), 1),
        "va": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
        "oo": round(float(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum()), 1),
        "dc": round(float(r[te >= TS_DEC05].sum()), 1),
        "dsr": round(100.0 * dsr, 1),
    }


def main() -> None:
    print("Pre-seeding ALL 33 crypto assets (OV19 BF5 + EXTRA14 Binance fapi)...", flush=True)
    pre_cl: dict[str, np.ndarray] = {}
    for sym in ALL33:
        if sym in OV19:
            _, pc = build_pre_ov19(sym)
        else:
            _, pc = fetch_pre_30m(sym, max_bars=10500)
        pre_cl[sym] = pc
    print("EXTRA14 seed bars:", ", ".join(f"{s}={len(pre_cl[s])}" for s in EXTRA14), flush=True)

    btc_df = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    bts = btc_df["ts"].to_numpy(np.int64); bcl = btc_df["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_ed = {sp: ema_dist_pct(pre_cl["BTC"], bcl, sp) for sp in SPANS}

    rows: list[dict[str, Any]] = []
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        upw = (hi - np.maximum(op, cl)) / np.maximum(1e-12, hi - lo)
        fd4h = pd.Series(df["fut_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(df["spot_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        prem_c = df["prem_close_bp"].to_numpy(float)
        sqv = df["spot_qvol"].to_numpy(float); sd_ = df["spot_delta_usd"].to_numpy(float)
        fu_imb1 = np.where(qv > 0, df["fut_delta_usd"].to_numpy(float) / qv, np.nan)
        sp_imb1 = np.where(sqv > 0, sd_ / sqv, np.nan)
        oi_c4 = pd.Series(df["oi_usd"].to_numpy(float)).pct_change(4).to_numpy() * 100.0
        dc = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))
        a_ed = {sp: ema_dist_pct(pre_cl[sym], cl, sp) for sp in SPANS}

        sks = skl = -1
        for i in range(300, len(ts) - 5):
            for side in ("short", "long"):
                if side == "short":
                    if not (i >= sks and np.isfinite(sz[i]) and sz[i] > 1.75 and fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35):
                        continue
                    conf = -1; ext = hi[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        ext = max(ext, hi[j])
                        if cl[j] < lo[i]: conf = j; break
                    sks = (conf if conf >= 0 else i) + 2
                    if conf < 0 or not (np.isfinite(oi_c4[conf]) and oi_c4[conf] <= -0.5):
                        continue
                else:
                    if not (i >= skl and np.isfinite(lz[i]) and lz[i] > 1.75 and rsi[i] > 52.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i] and np.isfinite(oi_c4[i]) and oi_c4[i] > 0.0):
                        continue
                    conf = -1; ext = lo[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        ext = min(ext, lo[j])
                        if cl[j] > hi[i]: conf = j; break
                    skl = (conf if conf >= 0 else i) + 2
                    if conf < 0 or not (np.isfinite(oi_c4[conf]) and oi_c4[conf] >= 0.0):
                        continue
                if atr[conf] <= 0:
                    continue
                tc = int(ts[conf]); bi = b_idx.get(tc)
                if bi is None:
                    continue
                ep = float(op[conf + 1]); at = float(atr[conf])
                d_sl = max(3.0 * at, ((ext + 0.25 * at) - ep) if side == "short" else (ep - (ext - 0.25 * at)))
                slp = ep + d_sl if side == "short" else ep - d_sl
                r10, xt = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, side, slp, at, rt_bp=10.0)
                r20, _ = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, side, slp, at, rt_bp=20.0, slip_r=0.15)
                rec: dict[str, Any] = {"sym": sym, "side": side, "ts_entry": tc + 1800, "xt": xt, "r": r10, "r20": r20}
                for sp in SPANS:
                    rec[f"b_e{sp}"] = float(b_ed[sp][bi])
                    rec[f"a_e{sp}"] = float(a_ed[sp][conf])
                rows.append(rec)

    D = pd.DataFrame(rows)
    S = D[D.side == "short"]; L = D[D.side == "long"]
    ov25 = set(OV19) | set(EXTRA6)
    print("\n=== ALL 33 CRYPTO (C8) vs OV25 (C8) ACROSS 11 EMA SPANS ===")
    for sp in SPANS:
        f = pd.concat([S[(S[f"b_e{sp}"] <= -5) & (S[f"a_e{sp}"] < 0)], L[(L[f"b_e{sp}"] > 0.5) & (L[f"a_e{sp}"] > 0.5)]])
        p33 = stats(f, 8)
        p25 = stats(f[f.sym.isin(ov25)], 8)
        p33_10 = stats(f, 10)
        print(f"  E{sp:4d} | ALL33 C8: n={p33['n']:3d} WR={p33['wr']:4.1f}% PF={p33['pf']:4.2f} Tot={p33['tot']:+6.1f}R 20bp={p33['t20']:+6.1f} DD={p33['dd']:5.1f} DSR={p33['dsr']:4.1f}% | C10={p33_10['tot']:+6.1f}R(DD={p33_10['dd']:5.1f}) | OV25 C8: Tot={p25['tot']:+6.1f}R PF={p25['pf']:4.2f} DD={p25['dd']:5.1f} DSR={p25['dsr']:4.1f}%")

    print("\n=== PER-ASSET BREAKDOWN OF EXTRA14 AT E1597 vs E2000 vs E2584 ===")
    for sym in EXTRA14:
        parts = []
        for sp in (1597, 2000, 2584):
            f = pd.concat([
                S[(S.sym == sym) & (S[f"b_e{sp}"] <= -5) & (S[f"a_e{sp}"] < 0)],
                L[(L.sym == sym) & (L[f"b_e{sp}"] > 0.5) & (L[f"a_e{sp}"] > 0.5)],
            ])
            r = f["r"].to_numpy(float) if len(f) else np.array([])
            r20 = f["r20"].to_numpy(float) if len(f) else np.array([])
            oo = f[f.ts_entry >= TS_OOS + PURGE]["r"].sum() if len(f) else 0.0
            pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum()))) if len(r) else 0.0
            parts.append(f"E{sp}: n={len(r):2d} {r.sum():+5.1f}R PF={pf:4.2f} 20={r20.sum():+5.1f} OO={oo:+5.1f}")
        grp = "IN " if sym in EXTRA6 else "EX8"
        print(f"  {sym:5s}[{grp}] | " + " | ".join(parts))

    print("\n=== PER-ASSET TOTAL (OV19) AT E1597 vs E2000 vs E2584 ===")
    for sym in OV19:
        parts = []
        for sp in (1597, 2000, 2584):
            f = pd.concat([
                S[(S.sym == sym) & (S[f"b_e{sp}"] <= -5) & (S[f"a_e{sp}"] < 0)],
                L[(L.sym == sym) & (L[f"b_e{sp}"] > 0.5) & (L[f"a_e{sp}"] > 0.5)],
            ])
            r = f["r"].to_numpy(float) if len(f) else np.array([])
            pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum()))) if len(r) else 0.0
            parts.append(f"E{sp}: n={len(r):2d} {r.sum():+5.1f}R PF={pf:4.2f}")
        print(f"  {sym:5s}     | " + " | ".join(parts))


if __name__ == "__main__":
    main()
