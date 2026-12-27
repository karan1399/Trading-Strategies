"""EMA-Free Alternative Regime Exploration: CVD, Spot vs Futures, CVD-vs-Price, Basis, OI & Breadth (OV25, 542d).

Tests 3 core questions on ALL 25 validated crypto assets (`OV19 + ARB, ETC, INJ, OP, SEI, SUI`)
with 100% real Spot Delta, Futures Delta, Premium bp, and Binance OI:
  1. Artifact-free binary-win (`r > 0`) Spearman + BH-FDR discovery on UNFILTERED PURE_OI BOS events (NO EMA!)
  2. STANDALONE replacement: can non-EMA indicators (CVD, Spot-vs-Futures, CVD-vs-Price, Donchian, Breadth, OI, Basis)
     match or beat live `EMA 1597` (`+276.4R, PF 1.86, 20bp +167.7R, DSR 88.0%`)?
  3. ORTHOGONAL add-on: does combining the best CVD/Spot-vs-Futures signal WITH `EMA 1597` improve PF, DD, 20bp, DSR,
     or Dec 05-25 holdout?

Strictly causal rolling windows; zero lookahead; pessimistic SL-first 30m CHAND_3.25_TP8 simulation.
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
from research.backtest_expanded_crypto_33 import (
    BF5_DIR, CG_DIR, EXTRA_OI_DIR, OV19, sim_30m_chand8,
)
from research.exhaustive_coinglass_scan_542d import build_m30_ema_ext
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, compute_ema, fast_posmed_z

EXTRA6 = ("ARB", "ETC", "INJ", "OP", "SEI", "SUI")
SYMS25 = list(OV19) + list(EXTRA6)
WINDOWS = (("1d", 48), ("3d", 144), ("7d", 336), ("14d", 672), ("30d", 1440))


def bh_fdr(pvals: np.ndarray) -> np.ndarray:
    m = len(pvals)
    order = np.argsort(pvals)
    q = np.empty(m, dtype=float)
    prev = 1.0
    for i in range(m - 1, -1, -1):
        val = min(prev, pvals[order[i]] * m / (i + 1))
        q[order[i]] = val
        prev = val
    return q


def build_asset_flows(df: pd.DataFrame) -> dict[str, np.ndarray]:
    """Strictly causal rolling CVD imbalance, Spot-vs-Futures spread, returns, basis, OI, Donchian pos."""
    cl = df["close"].to_numpy(float)
    hi = df["high"].to_numpy(float)
    lo = df["low"].to_numpy(float)
    qv = df["qvol"].to_numpy(float)
    sqv = df["spot_qvol"].to_numpy(float)
    fd = df["fut_delta_usd"].to_numpy(float)
    sd = df["spot_delta_usd"].to_numpy(float)
    prem = df["prem_close_bp"].to_numpy(float)
    oi = df["oi_usd"].to_numpy(float)

    out: dict[str, np.ndarray] = {}
    s_fd = pd.Series(fd); s_sd = pd.Series(sd)
    s_qv = pd.Series(qv); s_sqv = pd.Series(sqv)
    s_cl = pd.Series(cl); s_prem = pd.Series(prem); s_oi = pd.Series(oi)
    for wlbl, wb in WINDOWS:
        mp = max(12, wb // 4)
        scvd = (s_sd.rolling(wb, min_periods=mp).sum() / s_sqv.rolling(wb, min_periods=mp).sum().replace(0, np.nan)).to_numpy() * 100.0
        fcvd = (s_fd.rolling(wb, min_periods=mp).sum() / s_qv.rolling(wb, min_periods=mp).sum().replace(0, np.nan)).to_numpy() * 100.0
        ret = s_cl.pct_change(wb).to_numpy() * 100.0
        out[f"scvd_{wlbl}"] = scvd
        out[f"fcvd_{wlbl}"] = fcvd
        out[f"sp_m_fu_{wlbl}"] = scvd - fcvd  # Spot vs Futures CVD spread!
        out[f"ret_{wlbl}"] = ret
        # CVD-vs-Price divergence proxies (normalized using rolling std of 30d=1440 bars, strictly causal!)
        r_std = pd.Series(ret).rolling(1440, min_periods=200).std().replace(0, np.nan).to_numpy()
        s_std = pd.Series(scvd).rolling(1440, min_periods=200).std().replace(0, np.nan).to_numpy()
        f_std = pd.Series(fcvd).rolling(1440, min_periods=200).std().replace(0, np.nan).to_numpy()
        out[f"scvd_vs_px_{wlbl}"] = (scvd / s_std) - (ret / r_std)  # + = bullish spot absorption; - = bearish spot distribution
        out[f"fcvd_vs_px_{wlbl}"] = (fcvd / f_std) - (ret / r_std)  # + = apes buying dip / trapped longs; - = short covering / disbelieved rally
        out[f"prem_{wlbl}"] = s_prem.rolling(wb, min_periods=mp).mean().to_numpy()
        out[f"oi_c_{wlbl}"] = s_oi.pct_change(wb).to_numpy() * 100.0
        if wlbl in ("7d", "14d", "30d"):
            hh = pd.Series(hi).rolling(wb, min_periods=mp).max().to_numpy()
            ll = pd.Series(lo).rolling(wb, min_periods=mp).min().to_numpy()
            out[f"donpos_{wlbl}"] = np.where(hh > ll, (cl - ll) / (hh - ll), np.nan)
    return out


def pack(d: pd.DataFrame, max_open: int = 8) -> dict[str, Any]:
    if len(d) < 15:
        return {"n": len(d), "wr": 0.0, "pf": 0.0, "tot": 0.0, "tot20": 0.0, "dd": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0, "dsr": 0.0}
    x = run_c6_portfolio(d.dropna(subset=["r"]), "r", "xt", max_open=max_open).sort_values("xt").reset_index(drop=True)
    r = x["r"].to_numpy(float); r20 = x["r20"].to_numpy(float)
    te = x["ts_entry"].to_numpy(np.int64); xt = x["xt"].to_numpy(np.int64)
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    days = pd.Series(r).groupby(xt // 86400).sum()
    _, dsr = deflated_sharpe(days.to_numpy(float), m_trials=300)
    return {
        "n": len(r), "wr": round(100.0 * (r > 0).mean(), 1), "pf": round(pf, 2),
        "tot": round(float(r.sum()), 1), "tot20": round(float(r20.sum()), 1), "dd": round(dd, 1),
        "is": round(float(r[te < TS_VAL].sum()), 1),
        "va": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
        "oo": round(float(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum()), 1),
        "dc": round(float(r[te >= TS_DEC05].sum()), 1),
        "dsr": round(100.0 * dsr, 1),
    }


def main() -> None:
    print("Building BTC flows & cross-sectional market breadth...", flush=True)
    btc_df = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    bts = btc_df["ts"].to_numpy(np.int64); bcl = btc_df["close"].to_numpy(float)
    b5_btc = pd.read_parquet(BF5_DIR / "BTCUSDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    b_e1597 = lookup_ema_for_ts30(bts, build_m30_ema_ext(b5_btc["ts"].to_numpy(np.int64), b5_btc["close"].to_numpy(float), bts, bcl, 1597), 1800)
    b_flows = build_asset_flows(btc_df)
    b_flows["bd1597"] = np.where(np.isfinite(b_e1597), (bcl / b_e1597 - 1.0) * 100.0, np.nan)
    b_idx = {int(bts[i]): i for i in range(len(bts))}

    # Cross-sectional market breadth (% of OV25 assets with 7d return > 0 / 14d return > 0)
    ret7_mat = []
    ret14_mat = []
    scvd7_mat = []
    sym_dfs: dict[str, pd.DataFrame] = {}
    for sym in SYMS25:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        sym_dfs[sym] = df
        s_map = df.set_index("ts")
        ret7_mat.append(s_map["close"].pct_change(336).reindex(bts).to_numpy() > 0)
        ret14_mat.append(s_map["close"].pct_change(672).reindex(bts).to_numpy() > 0)
        sd_s = s_map["spot_delta_usd"].rolling(336, min_periods=84).sum()
        sqv_s = s_map["spot_qvol"].rolling(336, min_periods=84).sum()
        scvd7_mat.append((sd_s / sqv_s.replace(0, np.nan)).reindex(bts).to_numpy() > 0)
    breadth_r7 = np.nanmean(np.vstack(ret7_mat), axis=0) * 100.0
    breadth_r14 = np.nanmean(np.vstack(ret14_mat), axis=0) * 100.0
    breadth_scvd7 = np.nanmean(np.vstack(scvd7_mat), axis=0) * 100.0
    b_flows["mkt_br_r7"] = breadth_r7
    b_flows["mkt_br_r14"] = breadth_r14
    b_flows["mkt_br_scvd7"] = breadth_scvd7

    # Also store key BTC flow cols for fast event attachment
    btc_keep = [
        "bd1597", "mkt_br_r7", "mkt_br_r14", "mkt_br_scvd7",
        "scvd_1d", "scvd_3d", "scvd_7d", "scvd_14d", "scvd_30d",
        "fcvd_1d", "fcvd_3d", "fcvd_7d", "fcvd_14d", "fcvd_30d",
        "sp_m_fu_1d", "sp_m_fu_3d", "sp_m_fu_7d", "sp_m_fu_14d", "sp_m_fu_30d",
        "scvd_vs_px_3d", "scvd_vs_px_7d", "scvd_vs_px_14d", "scvd_vs_px_30d",
        "fcvd_vs_px_3d", "fcvd_vs_px_7d", "fcvd_vs_px_14d", "fcvd_vs_px_30d",
        "ret_7d", "ret_14d", "ret_30d", "prem_3d", "prem_7d", "oi_c_7d", "oi_c_14d",
        "donpos_7d", "donpos_14d", "donpos_30d",
    ]
    ast_keep = [
        "scvd_3d", "scvd_7d", "scvd_14d", "fcvd_3d", "fcvd_7d", "fcvd_14d",
        "sp_m_fu_3d", "sp_m_fu_7d", "sp_m_fu_14d",
        "scvd_vs_px_3d", "scvd_vs_px_7d", "scvd_vs_px_14d",
        "fcvd_vs_px_3d", "fcvd_vs_px_7d", "fcvd_vs_px_14d",
        "ret_7d", "ret_14d", "ret_30d", "prem_3d", "prem_7d", "oi_c_7d", "donpos_14d", "donpos_30d",
    ]

    print("Extracting raw PURE_OI BOS events across OV25...", flush=True)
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
            a_e1597 = compute_ema(cl, 1597)
            a_e1597[:300] = np.nan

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
                }
                for k in btc_keep:
                    row[f"b_{k}"] = float(b_flows[k][bi])
                for k in ast_keep:
                    row[f"a_{k}"] = float(a_fl[k][conf])
                rows.append(row)

    D = pd.DataFrame(rows)
    D["win"] = (D["r"] > 0).astype(float)
    print(f"Raw UNFILTERED PURE_OI BOS events (OV25, NO EMA!): {len(D):,} (S={sum(D.side=='short'):,}, L={sum(D.side=='long'):,})")

    # 1. Artifact-free binary-win Spearman + BH-FDR scan per side!
    cand_cols = [c for c in D.columns if c.startswith(("b_", "a_")) or c == "ad1597"]
    for side in ("short", "long"):
        X = D[D.side == side]
        Xi = X[X.ts_entry < TS_OOS]
        Xo = X[X.ts_entry >= TS_OOS + PURGE]
        res = []
        for col in cand_cols:
            m = X[col].notna() & np.isfinite(X[col])
            if m.sum() < 100: continue
            ra, pa = spearmanr(X.loc[m, col], X.loc[m, "win"])
            mi = Xi[col].notna() & np.isfinite(Xi[col])
            mo = Xo[col].notna() & np.isfinite(Xo[col])
            ri, _ = spearmanr(Xi.loc[mi, col], Xi.loc[mi, "win"])
            ro, _ = spearmanr(Xo.loc[mo, col], Xo.loc[mo, "win"])
            res.append({"feat": col, "rho_w": ra, "p": pa, "rho_is": ri, "rho_oo": ro, "same": int(np.sign(ri) == np.sign(ro))})
        rdf = pd.DataFrame(res)
        rdf["q"] = bh_fdr(rdf["p"].to_numpy())
        top = rdf[(rdf["same"] == 1) & (rdf["q"] <= 0.10)].sort_values("p").head(14)
        print(f"\n=== 1. ARTIFACT-FREE BINARY-WIN SCAN ({side.upper()}, same IS/OO sign, BH-FDR q<=0.10) ===")
        print(top.to_string(index=False, float_format=lambda v: f"{v:+.4f}" if abs(v) < 1 and abs(v) >= 1e-4 else f"{v:.2e}"))

    # 2. STANDALONE REPLACEMENTS (NO EMA AT ALL!) vs LIVE EMA1597
    S = D[D.side == "short"]; L = D[D.side == "long"]
    print("\n=== 2. STANDALONE NON-EMA REGIMES vs LIVE EMA1597 (OV25 C8, 542D) ===")
    combos = [
        ("REF: EMA1597 (LIVE)",           pd.concat([S[(S.b_bd1597 <= -5.0) & (S.ad1597 < 0)], L[(L.b_bd1597 > 0.5) & (L.ad1597 > 0.5)]])),
        ("NO FILTER (PURE_OI only)",      D),
        ("A1: BTC SCVD_7d (S<0 / L>0)",   pd.concat([S[S.b_scvd_7d < 0], L[L.b_scvd_7d > 0]])),
        ("A2: BTC SCVD_14d (S<0 / L>0)",  pd.concat([S[S.b_scvd_14d < 0], L[L.b_scvd_14d > 0]])),
        ("A3: BTC SCVD_30d (S<0 / L>0)",  pd.concat([S[S.b_scvd_30d < 0], L[L.b_scvd_30d > 0]])),
        ("A4: BTC FCVD_7d (S<0 / L>0)",   pd.concat([S[S.b_fcvd_7d < 0], L[L.b_fcvd_7d > 0]])),
        ("A5: BTC FCVD_14d (S<0 / L>0)",  pd.concat([S[S.b_fcvd_14d < 0], L[L.b_fcvd_14d > 0]])),
        ("B1: BTC SP-FU_7d (S<0 / L>0)",  pd.concat([S[S.b_sp_m_fu_7d < 0], L[L.b_sp_m_fu_7d > 0]])),
        ("B2: BTC SP-FU_14d (S<0 / L>0)", pd.concat([S[S.b_sp_m_fu_14d < 0], L[L.b_sp_m_fu_14d > 0]])),
        ("B3: AST SP-FU_7d (S<0 / L>0)",  pd.concat([S[S.a_sp_m_fu_7d < 0], L[L.a_sp_m_fu_7d > 0]])),
        ("C1: BTC SCVD_vs_PX_7d (S<0/L>0)",  pd.concat([S[S.b_scvd_vs_px_7d < 0], L[L.b_scvd_vs_px_7d > 0]])),
        ("C2: BTC SCVD_vs_PX_14d (S<0/L>0)", pd.concat([S[S.b_scvd_vs_px_14d < 0], L[L.b_scvd_vs_px_14d > 0]])),
        ("C3: BTC FCVD_vs_PX_7d (S>0/L<0)",  pd.concat([S[S.b_fcvd_vs_px_7d > 0], L[L.b_fcvd_vs_px_7d < 0]])),
        ("C4: AST SCVD_vs_PX_7d (S<0/L>0)",  pd.concat([S[S.a_scvd_vs_px_7d < 0], L[L.a_scvd_vs_px_7d > 0]])),
        ("D1: BTC RET_14d (S<-3% / L>+1%)",  pd.concat([S[S.b_ret_14d < -3.0], L[L.b_ret_14d > 1.0]])),
        ("D2: BTC RET_30d (S<-5% / L>+1%)",  pd.concat([S[S.b_ret_30d < -5.0], L[L.b_ret_30d > 1.0]])),
        ("D3: BTC DONPOS_30d (S<.35/L>.55)", pd.concat([S[S.b_donpos_30d < 0.35], L[L.b_donpos_30d > 0.55]])),
        ("D4: MKT BREADTH_14d (S<35%/L>60%)",pd.concat([S[S.b_mkt_br_r14 < 35], L[L.b_mkt_br_r14 > 60]])),
        ("D5: MKT BREADTH_SCVD7 (S<40/L>60)",pd.concat([S[S.b_mkt_br_scvd7 < 40], L[L.b_mkt_br_scvd7 > 60]])),
        ("D6: BTC OI_14d (S<0 / L>0)",       pd.concat([S[S.b_oi_c_14d < 0], L[L.b_oi_c_14d > 0]])),
        ("D7: BTC PREM_7d (S<-2bp / L>-1bp)",pd.concat([S[S.b_prem_7d < -2.0], L[L.b_prem_7d > -1.0]])),
    ]
    for nm, sub in combos:
        p = pack(sub)
        print(f"  {nm:35s} | n={p['n']:4d} WR={p['wr']:4.1f}% PF={p['pf']:4.2f} Tot={p['tot']:+6.1f}R(20:{p['tot20']:+6.1f}) DD={p['dd']:5.1f} | IS={p['is']:+5.1f} VA={p['va']:+5.1f} OO={p['oo']:+5.1f} DC={p['dc']:+5.1f} | DSR={p['dsr']:4.1f}%")

    # 3. ORTHOGONAL ADD-ONS ON TOP OF LIVE EMA1597!
    print("\n=== 3. ORTHOGONAL ADD-ONS: LIVE EMA1597 + CVD / SPOT-VS-FUT / CVD-VS-PRICE / BREADTH ===")
    es = S[(S.b_bd1597 <= -5.0) & (S.ad1597 < 0)]
    el = L[(L.b_bd1597 > 0.5) & (L.ad1597 > 0.5)]
    addons = [
        ("REF: EMA1597 alone",               pd.concat([es, el])),
        ("+ BTC SCVD_14d (S<0 / L>0)",       pd.concat([es[es.b_scvd_14d < 0], el[el.b_scvd_14d > 0]])),
        ("+ BTC FCVD_14d (S<0 / L>0)",       pd.concat([es[es.b_fcvd_14d < 0], el[el.b_fcvd_14d > 0]])),
        ("+ BTC SP-FU_7d (S<0 / L>0)",       pd.concat([es[es.b_sp_m_fu_7d < 0], el[el.b_sp_m_fu_7d > 0]])),
        ("+ BTC SCVD_vs_PX_7d (S<0 / L>0)",  pd.concat([es[es.b_scvd_vs_px_7d < 0], el[el.b_scvd_vs_px_7d > 0]])),
        ("+ BTC FCVD_vs_PX_7d (S>0 / L<0)",  pd.concat([es[es.b_fcvd_vs_px_7d > 0], el[el.b_fcvd_vs_px_7d < 0]])),
        ("+ AST SCVD_vs_PX_7d (S<0 / L>0)",  pd.concat([es[es.a_scvd_vs_px_7d < 0], el[el.a_scvd_vs_px_7d > 0]])),
        ("+ MKT BREADTH_14d (S<45% / L>50%)",pd.concat([es[es.b_mkt_br_r14 < 45], el[el.b_mkt_br_r14 > 50]])),
        ("+ BTC DONPOS_30d (S<.40 / L>.50)", pd.concat([es[es.b_donpos_30d < 0.40], el[el.b_donpos_30d > 0.50]])),
        ("+ BTC OI_14d (S<0 / L>0)",         pd.concat([es[es.b_oi_c_14d < 0], el[el.b_oi_c_14d > 0]])),
        ("+ BTC SCVD_30d (S<0 / L>0)",       pd.concat([es[es.b_scvd_30d < 0], el[el.b_scvd_30d > 0]])),
        ("+ S only: BTC SCVD_7d<0 | L full", pd.concat([es[es.b_scvd_7d < 0], el])),
        ("+ L only: BTC SCVD_7d>0 | S full", pd.concat([es, el[el.b_scvd_7d > 0]])),
    ]
    for nm, sub in addons:
        p = pack(sub)
        print(f"  {nm:35s} | n={p['n']:4d} WR={p['wr']:4.1f}% PF={p['pf']:4.2f} Tot={p['tot']:+6.1f}R(20:{p['tot20']:+6.1f}) DD={p['dd']:5.1f} | IS={p['is']:+5.1f} VA={p['va']:+5.1f} OO={p['oo']:+5.1f} DC={p['dc']:+5.1f} | DSR={p['dsr']:4.1f}%")


if __name__ == "__main__":
    main()
