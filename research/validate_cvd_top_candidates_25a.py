"""Deep Validation & Mechanism Audit of Non-EMA CVD / Spot-vs-Futures / CVD-vs-Price Regimes (OV25, 542d).

1. Mechanism & sign audit (quartiles + quarterly stability + EMA-controlled partial check):
   - Why did SHORT show +rho on b_scvd_vs_px_30d, b_sp_m_fu_3d/30d, b_scvd_7d/14d?
   - Why did LONG show +0.220 on b_fcvd_30d (higher than b_bd1597 +0.199) and -0.163 on a_scvd_vs_px_3d?
2. Collinearity check vs EMA 1597 (`b_bd1597`).
3. Fixed-DOF comparison of:
   - Live REF (`EMA1597`)
   - Best standalone NON-EMA replacements (BTC FCVD_30d, DONPOS_30d, BTC FCVD_vs_PX_7d, combo)
   - Best EMA1597 + CVD hard filters AND soft-sizing overlays (keeping trade count & testing Calmar/Sharpe)
4. 10,000-resample paired 7-day block bootstrap: P(dTot > 0), P(dSharpe > 0), P(dMDD > 0) vs LIVE EMA1597.
"""
from __future__ import annotations

import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE, lookup_ema_for_ts30
from research.backtest_expanded_crypto_33 import BF5_DIR, CG_DIR, EXTRA_OI_DIR, OV19, sim_30m_chand8
from research.exhaustive_coinglass_scan_542d import build_m30_ema_ext
from research.explore_cvd_spot_perp_regimes_25a import SYMS25, build_asset_flows
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, compute_ema, fast_posmed_z


def build_events() -> pd.DataFrame:
    btc_df = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    bts = btc_df["ts"].to_numpy(np.int64)
    bcl = btc_df["close"].to_numpy(float)
    b5_btc = pd.read_parquet(BF5_DIR / "BTCUSDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    b_e1597 = lookup_ema_for_ts30(bts, build_m30_ema_ext(b5_btc["ts"].to_numpy(np.int64), b5_btc["close"].to_numpy(float), bts, bcl, 1597), 1800)
    b_flows = build_asset_flows(btc_df)
    b_flows["bd1597"] = np.where(np.isfinite(b_e1597), (bcl / b_e1597 - 1.0) * 100.0, np.nan)
    b_idx = {int(bts[i]): i for i in range(len(bts))}

    # Rolling 7d/14d/30d pure-sign cross-sectional breadth
    sym_dfs: dict[str, pd.DataFrame] = {}
    r14_m = []
    for sym in SYMS25:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        sym_dfs[sym] = df
        r14_m.append(df.set_index("ts")["close"].pct_change(672).reindex(bts).to_numpy() > 0)
    b_flows["mkt_br_r14"] = np.nanmean(np.vstack(r14_m), axis=0) * 100.0

    # Check collinearity on the 30m BTC time series itself!
    print("=== COLLINEARITY ON BTC 30M SERIES (Spearman rho vs b_bd1597) ===")
    bd_s = pd.Series(b_flows["bd1597"])
    for k in ("fcvd_7d", "fcvd_14d", "fcvd_30d", "scvd_7d", "scvd_14d", "scvd_30d",
              "sp_m_fu_3d", "sp_m_fu_7d", "sp_m_fu_30d", "scvd_vs_px_3d", "scvd_vs_px_30d",
              "fcvd_vs_px_3d", "fcvd_vs_px_7d", "fcvd_vs_px_30d", "donpos_30d", "ret_14d", "ret_30d", "mkt_br_r14"):
        s = pd.Series(b_flows[k])
        m = bd_s.notna() & s.notna()
        rho, _ = spearmanr(bd_s[m], s[m])
        print(f"  {k:18s}: rho_vs_EMA1597 = {rho:+.3f} (n={int(m.sum()):,})")

    b_keys = ("bd1597", "mkt_br_r14", "scvd_7d", "scvd_14d", "scvd_30d",
              "fcvd_3d", "fcvd_7d", "fcvd_14d", "fcvd_30d",
              "sp_m_fu_3d", "sp_m_fu_7d", "sp_m_fu_30d",
              "scvd_vs_px_3d", "scvd_vs_px_7d", "scvd_vs_px_30d",
              "fcvd_vs_px_3d", "fcvd_vs_px_7d", "fcvd_vs_px_30d",
              "ret_7d", "ret_14d", "ret_30d", "donpos_30d")
    rows: list[dict[str, Any]] = []
    for sym in SYMS25:
        df = sym_dfs[sym]
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        upw = (hi - np.maximum(op, cl)) / np.maximum(1e-12, hi - lo)
        fd4h = pd.Series(df["fut_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(df["spot_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        prem_c = df["prem_close_bp"].to_numpy(float)
        fu_imb1 = np.where(qv > 0, df["fut_delta_usd"].to_numpy(float) / qv, np.nan)
        sp_imb1 = np.where(df["spot_qvol"].to_numpy(float) > 0, df["spot_delta_usd"].to_numpy(float) / df["spot_qvol"].to_numpy(float), np.nan)
        oi_c4 = pd.Series(df["oi_usd"].to_numpy(float)).pct_change(4).to_numpy() * 100.0
        dc = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))
        a_fl = build_asset_flows(df)
        if sym in OV19:
            b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
            a_e1597 = lookup_ema_for_ts30(ts, build_m30_ema_ext(b5["ts"].to_numpy(np.int64), b5["close"].to_numpy(float), ts, cl, 1597), 1800)
        else:
            a_e1597 = compute_ema(cl, 1597); a_e1597[:300] = np.nan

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
                row: dict[str, Any] = {
                    "sym": sym, "side": side, "ts_entry": tc + 1800, "xt": xt, "r": r10, "r20": r20,
                    "ad1597": ((ep / a_e1597[conf] - 1.0) * 100.0) if np.isfinite(a_e1597[conf]) else np.nan,
                    "a_scvd_vs_px_3d": float(a_fl["scvd_vs_px_3d"][conf]),
                    "a_fcvd_30d": float(a_fl["fcvd_30d"][conf]),
                    "a_scvd_30d": float(a_fl["scvd_30d"][conf]),
                }
                for k in b_keys:
                    row[f"b_{k}"] = float(b_flows[k][bi])
                rows.append(row)
    D = pd.DataFrame(rows)
    D["qtr"] = pd.to_datetime(D["ts_entry"], unit="s", utc=True).dt.to_period("Q").astype(str)
    D["win"] = (D["r"] > 0).astype(float)
    D["day"] = D["xt"] // 86400
    return D


def daily_vec(sub: pd.DataFrame, all_days: np.ndarray, wcol: str | None = None, max_open: int = 8) -> tuple[np.ndarray, dict[str, Any]]:
    if len(sub) < 15:
        return np.zeros(len(all_days)), {"n": len(sub), "wr": 0.0, "pf": 0.0, "tot": 0.0, "tot20": 0.0, "dd": 0.0, "sh": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0, "dsr": 0.0, "ex_top": 0.0}
    x = run_c6_portfolio(sub.dropna(subset=["r"]), "r", "xt", max_open=max_open).sort_values("xt").reset_index(drop=True)
    w = x[wcol].to_numpy(float) if wcol else np.ones(len(x))
    r = x["r"].to_numpy(float) * w
    r20 = x["r20"].to_numpy(float) * w
    te = x["ts_entry"].to_numpy(np.int64)
    xd = x["xt"].to_numpy(np.int64) // 86400
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    dser = pd.Series(r).groupby(xd).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    sd = float(np.std(dser, ddof=1))
    sh = float(np.mean(dser) / sd * np.sqrt(365.0)) if sd > 0 else 0.0
    nz_days = dser[dser != 0]
    _, dsr = deflated_sharpe(nz_days, m_trials=300)
    return dser, {
        "n": len(r), "wr": round(100.0 * (r > 0).mean(), 1), "pf": round(pf, 2),
        "tot": round(float(r.sum()), 1), "tot20": round(float(r20.sum()), 1), "dd": round(dd, 1),
        "sh": round(sh, 2), "is": round(float(r[te < TS_VAL].sum()), 1),
        "va": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
        "oo": round(float(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum()), 1),
        "dc": round(float(r[te >= TS_DEC05].sum()), 1), "dsr": round(100.0 * dsr, 1),
        "ex_top": round(float(dser.sum() - dser.max()), 1),
        "m_pos": int((pd.Series(r).groupby(pd.to_datetime(x["xt"], unit="s", utc=True).dt.to_period("M")).sum() > 0).sum()),
        "m_tot": int(pd.to_datetime(x["xt"], unit="s", utc=True).dt.to_period("M").nunique()),
        "risk_u": round(float(w.sum()), 1),
    }


def paired_boot_7d(d_cand: np.ndarray, d_ref: np.ndarray, n_boot: int = 10000, blk: int = 7, seed: int = 42) -> tuple[float, float, float]:
    rng = np.random.default_rng(seed)
    n = len(d_ref)
    nblk = (n + blk - 1) // blk
    win_tot = win_sh = win_dd = 0
    for _ in range(n_boot):
        starts = rng.integers(0, n - blk + 1, size=nblk)
        idx = np.concatenate([np.arange(s, s + blk) for s in starts])[:n]
        a = d_cand[idx]; b = d_ref[idx]
        if a.sum() > b.sum(): win_tot += 1
        sa = a.mean() / (a.std(ddof=1) + 1e-12)
        sb = b.mean() / (b.std(ddof=1) + 1e-12)
        if sa > sb: win_sh += 1
        ca = np.cumsum(a); dda = (ca - np.maximum.accumulate(np.insert(ca, 0, 0.0))[1:]).min()
        cb = np.cumsum(b); ddb = (cb - np.maximum.accumulate(np.insert(cb, 0, 0.0))[1:]).min()
        if dda > ddb: win_dd += 1
    return 100.0 * win_tot / n_boot, 100.0 * win_sh / n_boot, 100.0 * win_dd / n_boot


def main() -> None:
    D = build_events()
    S = D[D.side == "short"].copy()
    L = D[D.side == "long"].copy()
    all_days = np.arange(int(D["day"].min()), int(D["day"].max()) + 1)

    print("\n=== MECHANISM AUDIT: QUARTILE WIN-RATE & AVG-R (RAW UNFILTERED EVENTS) ===")
    for lbl, df_s, col in [
        ("SHORT b_scvd_vs_px_30d", S, "b_scvd_vs_px_30d"),
        ("SHORT b_sp_m_fu_30d",    S, "b_sp_m_fu_30d"),
        ("SHORT b_scvd_30d",       S, "b_scvd_30d"),
        ("SHORT b_fcvd_vs_px_7d",  S, "b_fcvd_vs_px_7d"),
        ("SHORT b_bd1597",         S, "b_bd1597"),
        ("LONG  b_fcvd_30d",       L, "b_fcvd_30d"),
        ("LONG  b_fcvd_7d",        L, "b_fcvd_7d"),
        ("LONG  b_bd1597",         L, "b_bd1597"),
        ("LONG  b_fcvd_vs_px_30d", L, "b_fcvd_vs_px_30d"),
        ("LONG  a_scvd_vs_px_3d",  L, "a_scvd_vs_px_3d"),
    ]:
        z = df_s.dropna(subset=[col]).copy()
        z["q"] = pd.qcut(z[col], 4, labels=["Q1", "Q2", "Q3", "Q4"], duplicates="drop")
        g = z.groupby("q", observed=True).agg(n=("r", "size"), med=(col, "median"), wr=("win", "mean"), avgR=("r", "mean"), sumR=("r", "sum"))
        line = " | ".join(f"{idx}:{int(row.n):3d} med={row.med:+.2f} WR={100*row.wr:4.1f}% avg={row.avgR:+.2f}" for idx, row in g.iterrows())
        print(f"  {lbl:24s} -> {line}")

    print("\n=== EMA-CONTROLLED SIGN CHECK ON SHORT (INSIDE LIVE b_bd1597<=-5 & ad1597<0) ===")
    es = S[(S.b_bd1597 <= -5.0) & (S.ad1597 < 0)].copy()
    el = L[(L.b_bd1597 > 0.5) & (L.ad1597 > 0.5)].copy()
    for lbl, sub, col in [
        ("ES b_scvd_vs_px_30d", es, "b_scvd_vs_px_30d"),
        ("ES b_sp_m_fu_30d",    es, "b_sp_m_fu_30d"),
        ("ES b_sp_m_fu_3d",     es, "b_sp_m_fu_3d"),
        ("ES b_scvd_7d",        es, "b_scvd_7d"),
        ("ES b_scvd_30d",       es, "b_scvd_30d"),
        ("ES b_fcvd_vs_px_7d",  es, "b_fcvd_vs_px_7d"),
        ("EL b_fcvd_30d",       el, "b_fcvd_30d"),
        ("EL b_fcvd_7d",        el, "b_fcvd_7d"),
        ("EL b_scvd_30d",       el, "b_scvd_30d"),
        ("EL a_scvd_vs_px_3d",  el, "a_scvd_vs_px_3d"),
    ]:
        z = sub.dropna(subset=[col])
        neg = z[z[col] < 0]; pos = z[z[col] >= 0]
        rho, pv = spearmanr(z[col], z["win"])
        print(f"  {lbl:20s}: rho_w={rho:+.3f}(p={pv:.3f}) | <0: n={len(neg):3d} WR={100*neg.win.mean() if len(neg) else 0:4.1f}% sum={neg.r.sum():+6.1f}R | >=0: n={len(pos):3d} WR={100*pos.win.mean() if len(pos) else 0:4.1f}% sum={pos.r.sum():+6.1f}R")

    print("\n=== QUARTERLY CHECK: SHORT b_scvd_30d & b_scvd_vs_px_30d (INSIDE ES) ===")
    for qtr, g in es.groupby("qtr"):
        p_sv = g[g.b_scvd_vs_px_30d >= 0]; n_sv = g[g.b_scvd_vs_px_30d < 0]
        p_sc = g[g.b_scvd_30d >= 0]; n_sc = g[g.b_scvd_30d < 0]
        print(f"  {qtr}: n={len(g):3d} sum={g.r.sum():+5.1f}R | scvdPx<0:{n_sv.r.sum():+5.1f}({len(n_sv):2d}) >=0:{p_sv.r.sum():+5.1f}({len(p_sv):2d}) | scvd30<0:{n_sc.r.sum():+5.1f}({len(n_sc):2d}) >=0:{p_sc.r.sum():+5.1f}({len(p_sc):2d})")

    print("\n=== QUARTERLY CHECK: LONG b_fcvd_30d (ALL L vs EL) ===")
    for qtr, g in L.groupby("qtr"):
        p_f = g[g.b_fcvd_30d >= 0]; n_f = g[g.b_fcvd_30d < 0]
        ge = el[el.qtr == qtr]
        print(f"  {qtr}: allL={len(g):3d} sum={g.r.sum():+6.1f}R | fcvd30<0:{n_f.r.sum():+6.1f}({len(n_f):3d}) >=0:{p_f.r.sum():+6.1f}({len(p_f):3d}) | LIVE EL:{ge.r.sum():+6.1f}({len(ge):3d})")

    # Build paired daily comparisons
    ref_df = pd.concat([es, el])
    d_ref, p_ref = daily_vec(ref_df, all_days)

    print("\n=== HEAD-TO-HEAD WITH 10,000x PAIRED 7D-BLOCK BOOTSTRAP vs LIVE EMA1597 ===")
    hdr = f"  {'Candidate':40s} | {'n':>4} {'WR':>5} {'PF':>4} {'Tot':>7} {'20bp':>6} {'DD':>6} {'Sh':>4} {'IS':>6} {'VA':>5} {'OO':>6} {'DC':>5} {'DSR':>5} {'M+':>5} | {'P>Tot':>5} {'P>Sh':>5} {'P>DD':>5}"
    print(hdr)
    print("  " + "-" * (len(hdr) - 2))

    # Helper for soft sizing
    def with_w(df_in: pd.DataFrame, fn) -> pd.DataFrame:
        z = df_in.copy()
        z["w"] = fn(z)
        return z

    tests: list[tuple[str, pd.DataFrame, str | None]] = [
        ("REF: LIVE EMA1597 (OV25 C8)",           ref_df, None),
        # Standalone NON-EMA
        ("NE1: BTC FCVD_30d (S<0 / L>0)",         pd.concat([S[S.b_fcvd_30d < 0], L[L.b_fcvd_30d > 0]]), None),
        ("NE2: BTC FCVD_30d + SCVD_30d (S<0/L>0)",pd.concat([S[(S.b_fcvd_30d < 0) & (S.b_scvd_30d < 0)], L[(L.b_fcvd_30d > 0) & (L.b_scvd_30d > 0)]]), None),
        ("NE3: BTC DONPOS_30d (S<.35 / L>.55)",   pd.concat([S[S.b_donpos_30d < 0.35], L[L.b_donpos_30d > 0.55]]), None),
        ("NE4: S:DON<.35&FPx>0 | L:FCVD30>0",     pd.concat([S[(S.b_donpos_30d < 0.35) & (S.b_fcvd_vs_px_7d > 0)], L[L.b_fcvd_30d > 0]]), None),
        ("NE5: S:DON<.35&SPx30>0 | L:FCVD30>0",   pd.concat([S[(S.b_donpos_30d < 0.35) & (S.b_scvd_vs_px_30d > 0)], L[L.b_fcvd_30d > 0]]), None),
        ("NE6: S:DON<.35 | L:FCVD30>0&DON>.50",   pd.concat([S[S.b_donpos_30d < 0.35], L[(L.b_fcvd_30d > 0) & (L.b_donpos_30d > 0.50)]]), None),
        ("NE7: S:DON<.35 | L:a_scvdPx3<0&FCVD>0", pd.concat([S[S.b_donpos_30d < 0.35], L[(L.b_fcvd_30d > 0) & (L.a_scvd_vs_px_3d < 0)]]), None),
        ("NE8: S:SCVD30<0&FPx7>0 | L:FCVD30>0",   pd.concat([S[(S.b_scvd_30d < 0) & (S.b_fcvd_vs_px_7d > 0)], L[L.b_fcvd_30d > 0]]), None),
        # Hard-filter add-ons on EMA1597
        ("A1: EMA + BTC FCVD_30d (S<0 / L>0)",    pd.concat([es[es.b_fcvd_30d < 0], el[el.b_fcvd_30d > 0]]), None),
        ("A2: EMA + L:FCVD30>0 (S untouched)",    pd.concat([es, el[el.b_fcvd_30d > 0]]), None),
        ("A3: EMA + BTC SCVD_30d (S<0 / L>0)",    pd.concat([es[es.b_scvd_30d < 0], el[el.b_scvd_30d > 0]]), None),
        ("A4: EMA + L:SCVD30>0 (S untouched)",    pd.concat([es, el[el.b_scvd_30d > 0]]), None),
        ("A5: EMA + S:SPx30>0 (L untouched)",     pd.concat([es[es.b_scvd_vs_px_30d > 0], el]), None),
        ("A6: EMA + S:FPx7>0 (L untouched)",      pd.concat([es[es.b_fcvd_vs_px_7d > 0], el]), None),
        ("A7: EMA + S:FPx7>0 | L:FCVD30>0",       pd.concat([es[es.b_fcvd_vs_px_7d > 0], el[el.b_fcvd_30d > 0]]), None),
        ("A8: EMA + L:a_scvdPx3<0 (S untouch)",   pd.concat([es, el[el.a_scvd_vs_px_3d < 0]]), None),
        # Soft-sizing overlays on EMA1597 (0.5x vs 1.0x or 0.75x vs 1.25x — neutral mean ~1R risk)
        ("S1: EMA w=1.0/0.5 on BTC SCVD_30d",     with_w(ref_df, lambda z: np.where(((z.side == "short") & (z.b_scvd_30d < 0)) | ((z.side == "long") & (z.b_scvd_30d > 0)), 1.0, 0.5)), "w"),
        ("S2: EMA w=1.0/0.5 on FCVD_vs_PX_7d",    with_w(ref_df, lambda z: np.where(((z.side == "short") & (z.b_fcvd_vs_px_7d > 0)) | ((z.side == "long") & (z.b_fcvd_vs_px_7d < 0)), 1.0, 0.5)), "w"),
        ("S3: EMA w=1.0/0.5 on L:FCVD30>0",       with_w(ref_df, lambda z: np.where((z.side == "short") | (z.b_fcvd_30d > 0), 1.0, 0.5)), "w"),
        ("S4: EMA w=1.25/0.5 on S:SCVD<0&L:FCVD", with_w(ref_df, lambda z: np.where(((z.side == "short") & (z.b_scvd_30d < 0)) | ((z.side == "long") & (z.b_fcvd_30d > 0)), 1.25, 0.5)), "w"),
        ("S5: EMA w=1.25/0.5 on S:SPx30>0&L:FCVD",with_w(ref_df, lambda z: np.where(((z.side == "short") & (z.b_scvd_vs_px_30d > 0)) | ((z.side == "long") & (z.b_fcvd_30d > 0)), 1.25, 0.5)), "w"),
        ("S6: EMA w=1.0/0.5 on S:SP-FU30>0",      with_w(ref_df, lambda z: np.where((z.side == "long") | (z.b_sp_m_fu_30d > 0), 1.0, 0.5)), "w"),
        # Union / Hybrid: EMA1597 OR strong CVD?
        ("H1: EMA1597 OR (L:FCVD30>0.5 & DON>.6)",pd.concat([ref_df, L[(~((L.b_bd1597 > 0.5) & (L.ad1597 > 0.5))) & (L.b_fcvd_30d > 0.5) & (L.b_donpos_30d > 0.60)]]), None),
    ]
    for nm, sub, wcol in tests:
        d_c, p = daily_vec(sub, all_days, wcol=wcol)
        if nm.startswith("REF:"):
            pt, ps, pd_ = 50.0, 50.0, 50.0
        else:
            pt, ps, pd_ = paired_boot_7d(d_c, d_ref)
        print(f"  {nm:40s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['tot']:+6.1f}R {p['tot20']:+6.1f} {p['dd']:5.1f} {p['sh']:4.2f} {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+5.1f} {p['dsr']:4.1f}% {p['m_pos']:2d}/{p['m_tot']:2d} | {pt:4.1f}% {ps:4.1f}% {pd_:4.1f}%")


if __name__ == "__main__":
    main()
