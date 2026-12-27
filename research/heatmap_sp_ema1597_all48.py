"""End-to-End Parameter Heatmap Backtest: SP_EMA1597 + BTC r24h + Confirm-Bar OI (oi_c4_cf) across ALL 48 Assets.

Produces:
  1. SHORT 2D Heatmap (19A, 542d 30m C6): btc_r24h max x oi_c4_cf max
  2. LONG  2D Heatmap (19A, 542d 30m C6): btc_r24h min x oi_c4_cf min
  3. Per-asset scorecard across ALL 48 assets (19 OI22+Spot, 15 EXTRA Spot, 14 TradFi/Perp-only)
  4. 522d 5m-exact verification + Best-Day removal + DSR(m_trials=250)
  5. Dark-theme 3-panel heatmap PNG -> artifact dir
  6. CSV -> research/heatmap_sp_ema1597_per_asset.csv
"""
from __future__ import annotations

import glob
import math
import sys
import warnings
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import pyarrow.parquet as pq

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_ema1597_vs_ema233 import SEED_TS, TS_DEC05, TS_OOS, TS_VAL, PURGE, lookup_ema_for_ts30
from research.exhaustive_coinglass_scan_542d import build_m30_ema_ext
from research.rea_542d_enriched_backtest import sim_30m_slfirst
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, compute_ema, fast_posmed_z, sim_5m_exit

CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
BF5_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "klines" / "5M"
ART_DIR = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d")
OUT_PNG = ART_DIR / "heatmap_sp_ema1597_all48.png"
OUT_CSV = REPO / "research" / "heatmap_sp_ema1597_per_asset.csv"


def _ema_cg_only(ts: np.ndarray, cl: np.ndarray, span: int = 1597) -> np.ndarray:
    """Fallback EMA1597 seeded causally on CG m30 alone when BF_5M is absent (flagged!)."""
    e = compute_ema(cl, span)
    out = np.full(len(cl), np.nan)
    if len(cl) >= 200:
        out[200:] = e[200:]
    return out


def _metric_pack(d: pd.DataFrame, *, use_c6: bool = True, m_trials: int = 250) -> dict[str, Any]:
    if len(d) < 5:
        return {"n": len(d), "wr": 0.0, "pf": 0.0, "tot": 0.0, "tot20": 0.0, "dd": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0, "dsr": 0.0, "ex_bd": 0.0}
    x = run_c6_portfolio(d, "rw", "xtw", max_open=6) if use_c6 else d.copy()
    x = x.dropna(subset=["rw"]).sort_values("xtw").reset_index(drop=True)
    if len(x) < 5:
        return {"n": len(x), "wr": 0.0, "pf": 0.0, "tot": 0.0, "tot20": 0.0, "dd": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0, "dsr": 0.0, "ex_bd": 0.0}
    r = x["rw"].to_numpy(float); r20 = x["rw20"].to_numpy(float)
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    gw = float(r[r > 0].sum()); gl = abs(float(r[r < 0].sum()))
    pf = gw / gl if gl > 1e-9 else 99.0
    ta = x["xtw"].to_numpy(np.int64)
    day_s = pd.Series(r).groupby(ta // 86400).sum()
    ex_bd = float(r.sum() - day_s.max()) if len(day_s) else 0.0
    _, dsr = deflated_sharpe(day_s.to_numpy(float), m_trials=m_trials)
    return {
        "n": int(len(r)), "wr": float(100.0 * (r > 0).mean()), "pf": float(pf),
        "tot": float(r.sum()), "tot20": float(r20.sum()), "dd": float(dd),
        "is": float(x[x.ts_entry < TS_VAL]["rw"].sum()),
        "va": float(x[(x.ts_entry >= TS_VAL + PURGE) & (x.ts_entry < TS_OOS)]["rw"].sum()),
        "oo": float(x[(x.ts_entry >= TS_OOS + PURGE) & (x.ts_entry < TS_DEC05)]["rw"].sum()),
        "dc": float(x[x.ts_entry >= TS_DEC05]["rw"].sum()),
        "dsr": float(100.0 * dsr), "ex_bd": ex_bd,
    }


def main() -> None:
    all_pq = sorted(glob.glob(str(CG_DIR / "*_m30.parquet")))
    bf5_syms = {Path(p).stem.replace("USDT", "") for p in glob.glob(str(BF5_DIR / "*.parquet"))}

    # Classify ALL 48 assets
    ov19_set = set(); spot_set = set(); oi_set = set()
    for p in all_pq:
        s = Path(p).name.replace("_m30.parquet", "")
        cols = set(pq.ParquetFile(p).schema.names)
        if "spot_delta_usd" in cols:
            c = pd.read_parquet(p, columns=["spot_delta_usd"])["spot_delta_usd"]
            if len(c) >= 1000 and c.notna().mean() >= 0.85:
                spot_set.add(s)
        if "oi_usd" in cols:
            c = pd.read_parquet(p, columns=["oi_usd"])["oi_usd"]
            if len(c) >= 1000 and c.notna().mean() >= 0.85:
                oi_set.add(s)
    ov19_set = spot_set & bf5_syms
    extra15_set = spot_set - ov19_set
    trad14_set = {Path(p).name.replace("_m30.parquet", "") for p in all_pq} - spot_set
    print(f"ALL 48 classified: OV19={len(ov19_set)} | EXTRA15={len(extra15_set)} | TRAD14={len(trad14_set)} | OI_cov={len(oi_set)}", flush=True)

    # BTC seeded 30m EMA1597 & r24h
    b5_btc = pd.read_parquet(BF5_DIR / "BTCUSDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    bts5 = b5_btc["ts"].to_numpy(np.int64); bcl5 = b5_btc["close"].to_numpy(float)
    btc_cg = pd.read_parquet(CG_DIR / "BTC_m30.parquet", columns=["ts", "close"]).sort_values("ts").reset_index(drop=True)
    bts30 = btc_cg["ts"].to_numpy(np.int64); bcl30 = btc_cg["close"].to_numpy(float)
    b_e1597 = lookup_ema_for_ts30(bts30, build_m30_ema_ext(bts5, bcl5, bts30, bcl30, 1597), 1800)
    b_r24 = pd.Series(bcl30).pct_change(48).to_numpy() * 100.0
    btc_map = {
        int(bts30[i]): (float((bcl30[i] / b_e1597[i] - 1.0) * 100.0) if np.isfinite(b_e1597[i]) else np.nan, float(b_r24[i]))
        for i in range(len(bts30))
    }

    rows30: list[dict[str, Any]] = []
    rows5: list[dict[str, Any]] = []
    for p in all_pq:
        sym = Path(p).name.replace("_m30.parquet", "")
        grp = "OV19" if sym in ov19_set else ("EXTRA15" if sym in extra15_set else "TRAD14")
        has_spot = sym in spot_set
        has_oi = sym in oi_set
        has_bf5 = sym in bf5_syms
        df = pd.read_parquet(p).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        n = len(df)
        if n < 320:
            continue
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        upw = (hi - np.maximum(op, cl)) / np.maximum(1e-12, hi - lo)
        fd = df["fut_delta_usd"].to_numpy(float) if "fut_delta_usd" in df.columns else np.full(n, np.nan)
        sd = df["spot_delta_usd"].to_numpy(float) if "spot_delta_usd" in df.columns else np.full(n, np.nan)
        sqv = df["spot_qvol"].to_numpy(float) if "spot_qvol" in df.columns else np.full(n, np.nan)
        prem_c = df["prem_close_bp"].to_numpy(float) if "prem_close_bp" in df.columns else np.full(n, np.nan)
        oi = df["oi_usd"].to_numpy(float) if "oi_usd" in df.columns else np.full(n, np.nan)
        fd4h = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(sd).rolling(8, min_periods=4).sum().to_numpy()
        fu_imb1 = np.where(qv > 0, fd / qv, np.nan)
        sp_imb1 = np.where(sqv > 0, sd / sqv, np.nan)
        oi_c4 = pd.Series(oi).pct_change(4).to_numpy() * 100.0
        dc = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))

        if has_bf5:
            b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "open", "high", "low", "close"]).sort_values("ts").drop_duplicates("ts")
            ts5 = b5["ts"].to_numpy(np.int64); op5, hi5, lo5, cl5 = [b5[k].to_numpy(float) for k in ("open", "high", "low", "close")]
            idx5 = {int(ts5[k]): k for k in range(len(ts5))}
            a_e1597 = lookup_ema_for_ts30(ts, build_m30_ema_ext(ts5, cl5, ts, cl, 1597), 1800)
        else:
            ts5 = op5 = hi5 = lo5 = cl5 = None; idx5 = {}
            a_e1597 = _ema_cg_only(ts, cl, 1597)

        sks = skl = -1
        for i in range(300, n - 5):
            # SHORT base gate (falls back to perp-only prem<0+upw>=0.35 for TRAD14 to inspect honestly!)
            if i >= sks and np.isfinite(sz[i]) and sz[i] > 1.75:
                s_ok = (fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35) if has_spot else (prem_c[i] < 0 and upw[i] >= 0.35)
                if s_ok:
                    conf = -1; hie = hi[i]
                    for j in range(i + 1, min(n - 4, i + 13)):
                        hie = max(hie, hi[j])
                        if cl[j] < lo[i]: conf = j; break
                    if conf >= 0 and atr[conf] > 0:
                        tc = int(ts[conf]); te = tc + 1800; at = float(atr[conf]); ep = float(op[conf + 1])
                        bd15, br24 = btc_map.get(tc, (np.nan, np.nan))
                        ad15 = ((ep / a_e1597[conf] - 1.0) * 100.0) if np.isfinite(a_e1597[conf]) else np.nan
                        if np.isfinite(bd15) and np.isfinite(ad15) and bd15 <= -5.0 and ad15 < 0.0:
                            d3 = max(3.0 * at, (hie + 0.25 * at) - ep)
                            rw, xt = sim_30m_slfirst(op, hi, lo, cl, ts, conf + 1, "short", ep + d3, mode="USER_TRAIL", rt_bp=10.0)
                            rw20, _ = sim_30m_slfirst(op, hi, lo, cl, ts, conf + 1, "short", ep + d3, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                            row = {"sym": sym, "grp": grp, "side": "short", "ts_entry": te, "xtw": xt, "rw": rw, "rw20": rw20, "br24": br24, "oi_cf": oi_c4[conf], "has_oi": int(has_oi)}
                            rows30.append(row)
                            if has_bf5 and te < TS_DEC05:
                                k0 = idx5.get(te)
                                if k0 is not None and k0 < len(ts5) - 10:
                                    e5 = float(op5[k0]); d5 = max(3.0 * at, (hie + 0.25 * at) - e5)
                                    r5, x5, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", e5 + d5, mode="USER_TRAIL")
                                    r520, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", e5 + d5, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                                    rows5.append({**row, "xtw": x5, "rw": r5, "rw20": r520})
                        sks = conf + 2

            # LONG base gate (requires Spot for sp_imb1>fu_imb1; inspects OI-gated on OI assets vs no-OI on EXTRA15)
            if has_spot and i >= skl and np.isfinite(lz[i]) and lz[i] > 1.75:
                l_ok = (rsi[i] > 52.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i] and ((not has_oi) or (np.isfinite(oi_c4[i]) and oi_c4[i] > 0.0)))
                if l_ok:
                    conf = -1; loe = lo[i]
                    for j in range(i + 1, min(n - 4, i + 13)):
                        loe = min(loe, lo[j])
                        if cl[j] > hi[i]: conf = j; break
                    if conf >= 0 and atr[conf] > 0:
                        tc = int(ts[conf]); te = tc + 1800; at = float(atr[conf]); ep = float(op[conf + 1])
                        bd15, br24 = btc_map.get(tc, (np.nan, np.nan))
                        ad15 = ((ep / a_e1597[conf] - 1.0) * 100.0) if np.isfinite(a_e1597[conf]) else np.nan
                        if np.isfinite(bd15) and np.isfinite(ad15) and bd15 > 0.5 and ad15 > 0.5:
                            d3 = max(3.0 * at, ep - (loe - 0.25 * at))
                            rw, xt = sim_30m_slfirst(op, hi, lo, cl, ts, conf + 1, "long", ep - d3, mode="USER_TRAIL", rt_bp=10.0)
                            rw20, _ = sim_30m_slfirst(op, hi, lo, cl, ts, conf + 1, "long", ep - d3, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                            row = {"sym": sym, "grp": grp, "side": "long", "ts_entry": te, "xtw": xt, "rw": rw, "rw20": rw20, "br24": br24, "oi_cf": oi_c4[conf], "has_oi": int(has_oi)}
                            rows30.append(row)
                            if has_bf5 and te < TS_DEC05:
                                k0 = idx5.get(te)
                                if k0 is not None and k0 < len(ts5) - 10:
                                    e5 = float(op5[k0]); d5 = max(3.0 * at, e5 - (loe - 0.25 * at))
                                    r5, x5, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "long", e5 - d5, mode="USER_TRAIL")
                                    r520, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "long", e5 - d5, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                                    rows5.append({**row, "xtw": x5, "rw": r5, "rw20": r520})
                        skl = conf + 2

    D3 = pd.DataFrame(rows30); D5 = pd.DataFrame(rows5)
    S19 = D3[(D3.grp == "OV19") & (D3.side == "short")].copy()
    L19 = D3[(D3.grp == "OV19") & (D3.side == "long")].copy()

    # 1. SHORT 2D Heatmap (r24h max x oi_c4_cf max)
    s_r24_grid = [0.0, 0.5, 1.0, 1.5, 2.0, 3.0, None]
    s_oi_grid = [-1.5, -1.0, -0.5, 0.0, 0.5, None]
    mat_s_tot = np.zeros((len(s_r24_grid), len(s_oi_grid)))
    mat_s_pf = np.zeros((len(s_r24_grid), len(s_oi_grid)))
    mat_s_dc = np.zeros((len(s_r24_grid), len(s_oi_grid)))
    mat_s_n = np.zeros((len(s_r24_grid), len(s_oi_grid)), dtype=int)
    print("\n=== SHORT 2D HEATMAP (OV19, 542D 30M C6): TOT_R / PF / DC ===")
    hdr = "r24\\oi | " + " | ".join(f"{'NONE' if o is None else f'<={o:+.1f}%':^15s}" for o in s_oi_grid)
    print(hdr)
    for ir, rv in enumerate(s_r24_grid):
        line = f"{'NONE' if rv is None else f'<={rv:+.1f}%':6s} | "
        cells = []
        for io, ov in enumerate(s_oi_grid):
            m = pd.Series(True, index=S19.index)
            if rv is not None: m &= (S19.br24 <= rv)
            if ov is not None: m &= (S19.oi_cf <= ov)
            pk = _metric_pack(S19[m], use_c6=True)
            mat_s_tot[ir, io] = pk["tot"]; mat_s_pf[ir, io] = pk["pf"]; mat_s_dc[ir, io] = pk["dc"]; mat_s_n[ir, io] = pk["n"]
            cells.append(f"{pk['tot']:+4.0f}R/{pk['pf']:.2f}/{pk['dc']:+3.0f}")
        print(line + " | ".join(f"{c:^15s}" for c in cells))

    # 2. LONG 2D Heatmap (r24h min x oi_c4_cf min)
    l_r24_grid = [None, -2.0, -1.0, 0.0, 0.5, 1.0, 2.0]
    l_oi_grid = [None, -0.5, 0.0, 0.5, 1.0]
    mat_l_tot = np.zeros((len(l_r24_grid), len(l_oi_grid)))
    mat_l_pf = np.zeros((len(l_r24_grid), len(l_oi_grid)))
    mat_l_n = np.zeros((len(l_r24_grid), len(l_oi_grid)), dtype=int)
    print("\n=== LONG 2D HEATMAP (OV19, 542D 30M C6): TOT_R / PF / n ===")
    hdr_l = "r24\\oi | " + " | ".join(f"{'NONE' if o is None else f'>={o:+.1f}%':^15s}" for o in l_oi_grid)
    print(hdr_l)
    for ir, rv in enumerate(l_r24_grid):
        line = f"{'NONE' if rv is None else f'>={rv:+.1f}%':6s} | "
        cells = []
        for io, ov in enumerate(l_oi_grid):
            m = pd.Series(True, index=L19.index)
            if rv is not None: m &= (L19.br24 >= rv)
            if ov is not None: m &= (L19.oi_cf >= ov)
            pk = _metric_pack(L19[m], use_c6=True)
            mat_l_tot[ir, io] = pk["tot"]; mat_l_pf[ir, io] = pk["pf"]; mat_l_n[ir, io] = pk["n"]
            cells.append(f"{pk['tot']:+4.0f}R/{pk['pf']:.2f}/{pk['n']:3d}")
        print(line + " | ".join(f"{c:^15s}" for c in cells))

    # 3. Compare key candidate configs (OV19 vs EXTRA15 vs TRAD14, 542d 30m & 522d 5m-exact!)
    print("\n=== COMBINED CANDIDATE COMPARISON (OV19, C6, m_trials=250) ===")
    cands = [
        ("BASE (no r24/oi_cf)",            None, None, None, None),
        ("S_r24<=+1.0%",                    1.0, None, None, None),
        ("S_oi<=-0.5%",                    None, -0.5, None, None),
        ("S_r24<=+1.0% + L_oi>=0.0%",       1.0, None, None,  0.0),
        ("S_r24<=+1.0% + L_r24>=0.0%",      1.0, None,  0.0, None),
        ("S_r24<=+1.0% + S_oi<=-0.5%",      1.0, -0.5, None, None),
        ("FULL_PLAT(S:r<=1,oi<=-.5|L:r>=0,oi>=0)", 1.0, -0.5, 0.0, 0.0),
        ("LIGHT_PLAT(S:r<=1|L:r>=0,oi>=0)", 1.0, None,  0.0,  0.0),
        ("PURE_OI(S:oi<=-.5|L:oi>=0)",     None, -0.5, None,  0.0),
        ("S_r<=1.5 + L_r>=-1.0 + L_oi>=0",  1.5, None, -1.0,  0.0),
    ]
    for nm, sr, so, lr, lo_ in cands:
        for tag, D_use in (("542d30m", D3[D3.grp == "OV19"]), ("522d5m", D5[D5.grp == "OV19"])):
            ms = D_use.side == "short"
            ml = D_use.side == "long"
            if sr is not None: ms &= (D_use.br24 <= sr)
            if so is not None: ms &= (D_use.oi_cf <= so)
            if lr is not None: ml &= (D_use.br24 >= lr)
            if lo_ is not None: ml &= (D_use.oi_cf >= lo_)
            pk = _metric_pack(D_use[ms | ml], use_c6=True, m_trials=250)
            dc_s = f" DC={pk['dc']:+5.1f}" if tag == "542d30m" else ""
            print(f"  {nm:38s} [{tag:7s}] | n={pk['n']:3d} WR={pk['wr']:4.1f}% PF={pk['pf']:4.2f} tot={pk['tot']:+6.1f}R(20:{pk['tot20']:+5.1f}) exBD={pk['ex_bd']:+5.1f} DD={pk['dd']:5.1f} | IS={pk['is']:+5.1f} VA={pk['va']:+5.1f} OO={pk['oo']:+5.1f}{dc_s} | DSR={pk['dsr']:4.1f}%")

    # 4. Check EXTRA15 & TRAD14 under LIGHT_PLAT (S:r<=1|L:r>=0,oi>=0) and S:r<=1
    print("\n=== ALL-48 SUB-UNIVERSE CHECK (542D 30M C6) ===")
    for gname in ("OV19", "EXTRA15", "TRAD14"):
        Dg = D3[D3.grp == gname]
        pb = _metric_pack(Dg, use_c6=True)
        ms = (Dg.side == "short") & (Dg.br24 <= 1.0)
        ml = (Dg.side == "long") & (Dg.br24 >= 0.0) & (Dg.oi_cf >= 0.0) if gname == "OV19" else ((Dg.side == "long") & (Dg.br24 >= 0.0))
        pf_ = _metric_pack(Dg[ms | ml], use_c6=True)
        ms_s = (Dg.side == "short") & (Dg.br24 <= 1.0)
        ps = _metric_pack(Dg[ms_s], use_c6=True)
        print(f"  {gname:8s} BASE: n={pb['n']:3d} WR={pb['wr']:4.1f}% PF={pb['pf']:4.2f} tot={pb['tot']:+6.1f}R(20:{pb['tot20']:+5.1f}) DC={pb['dc']:+5.1f}")
        print(f"  {gname:8s} FILT: n={pf_['n']:3d} WR={pf_['wr']:4.1f}% PF={pf_['pf']:4.2f} tot={pf_['tot']:+6.1f}R(20:{pf_['tot20']:+5.1f}) DC={pf_['dc']:+5.1f} | SHORT_only(r<=1): n={ps['n']:3d} tot={ps['tot']:+5.1f}R PF={ps['pf']:.2f}")

    # 5. Per-asset scorecard across ALL 48 assets (LIGHT_PLAT: S r24<=1.0 | L r24>=0.0 & oi_cf>=0.0 on OI assets)
    asset_rows = []
    all_syms = sorted({Path(p).name.replace("_m30.parquet", "") for p in all_pq})
    for sym in all_syms:
        grp = "OV19" if sym in ov19_set else ("EXTRA15" if sym in extra15_set else "TRAD14")
        ds = D3[D3.sym == sym]
        pb = _metric_pack(ds, use_c6=False)
        ms = (ds.side == "short") & (ds.br24 <= 1.0)
        ml = (ds.side == "long") & (ds.br24 >= 0.0) & ((ds.oi_cf >= 0.0) if sym in oi_set else True)
        pf_ = _metric_pack(ds[ms | ml], use_c6=False)
        asset_rows.append({
            "sym": sym, "grp": grp, "has_oi": int(sym in oi_set),
            "base_n": pb["n"], "base_r": round(pb["tot"], 1), "base_pf": round(pb["pf"], 2),
            "filt_n": pf_["n"], "filt_wr": round(pf_["wr"], 1), "filt_r": round(pf_["tot"], 1),
            "filt_r20": round(pf_["tot20"], 1), "filt_pf": round(pf_["pf"], 2),
            "is_r": round(pf_["is"], 1), "va_r": round(pf_["va"], 1),
            "oo_r": round(pf_["oo"], 1), "dc_r": round(pf_["dc"], 1),
        })
    adf = pd.DataFrame(asset_rows).sort_values(["grp", "filt_r"], ascending=[True, False]).reset_index(drop=True)
    adf.to_csv(OUT_CSV, index=False)
    print(f"\n=== PER-ASSET OV19 SCORECARD (LIGHT_PLAT: S r24<=+1.0% | L r24>=0.0% & oi_cf>=0.0%) ===")
    ov_df = adf[adf.grp == "OV19"]
    print(ov_df.to_string(index=False))
    print(f"\nOV19 positive: {(ov_df.filt_r > 0).sum()}/{len(ov_df)} | EXTRA15 positive: {(adf[adf.grp=='EXTRA15'].filt_r > 0).sum()}/15 | TRAD14 positive: {(adf[adf.grp=='TRAD14'].filt_r > 0).sum()}/14")
    print(f"Saved CSV -> {OUT_CSV}")

    # 6. Render clean 3-panel dark-theme heatmap PNG
    plt.rcParams.update({
        "figure.facecolor": "#141413", "axes.facecolor": "#1c1c1a",
        "axes.edgecolor": "#3a3935", "axes.labelcolor": "#d9d6cc",
        "text.color": "#eae6dc", "xtick.color": "#c9c4b8", "ytick.color": "#c9c4b8",
        "font.size": 9.2,
    })
    fig = plt.figure(figsize=(15.5, 9.5))
    gs = fig.add_gridspec(2, 2, height_ratios=[1.1, 1.3], hspace=0.35, wspace=0.25)
    ax1 = fig.add_subplot(gs[0, 0])
    ax2 = fig.add_subplot(gs[0, 1])
    ax3 = fig.add_subplot(gs[1, :])

    im1 = ax1.imshow(mat_s_tot, cmap="RdYlGn", aspect="auto", vmin=-20, vmax=80)
    ax1.set_xticks(range(len(s_oi_grid))); ax1.set_xticklabels(["NONE" if o is None else f"<={o:+.1f}%" for o in s_oi_grid])
    ax1.set_yticks(range(len(s_r24_grid))); ax1.set_yticklabels(["NONE" if r is None else f"<={r:+.1f}%" for r in s_r24_grid])
    ax1.set_xlabel("Confirm-bar 2h OI% (oi_c4_cf)"); ax1.set_ylabel("BTC 24h Return (btc_r24h)")
    ax1.set_title("SHORT Heatmap (OV19, 542d C6): Tot R / PF / Dec05-25", fontweight="bold", pad=8)
    for i in range(len(s_r24_grid)):
        for j in range(len(s_oi_grid)):
            v = mat_s_tot[i, j]
            tc = "#111111" if 5 < v < 65 else "#f5f2ea"
            ax1.text(j, i, f"{v:+.0f}R\nPF {mat_s_pf[i,j]:.2f}\nDC {mat_s_dc[i,j]:+.0f}", ha="center", va="center", fontsize=7.6, color=tc, fontweight="bold")
    fig.colorbar(im1, ax=ax1, shrink=0.85, label="Tot R")

    im2 = ax2.imshow(mat_l_tot, cmap="RdYlGn", aspect="auto", vmin=10, vmax=95)
    ax2.set_xticks(range(len(l_oi_grid))); ax2.set_xticklabels(["NONE" if o is None else f">={o:+.1f}%" for o in l_oi_grid])
    ax2.set_yticks(range(len(l_r24_grid))); ax2.set_yticklabels(["NONE" if r is None else f">={r:+.1f}%" for r in l_r24_grid])
    ax2.set_xlabel("Confirm-bar 2h OI% (oi_c4_cf)"); ax2.set_ylabel("BTC 24h Return (btc_r24h)")
    ax2.set_title("LONG Heatmap (OV19, 542d C6): Tot R / PF / n", fontweight="bold", pad=8)
    for i in range(len(l_r24_grid)):
        for j in range(len(l_oi_grid)):
            v = mat_l_tot[i, j]
            tc = "#111111" if 35 < v < 80 else "#f5f2ea"
            ax2.text(j, i, f"{v:+.0f}R\nPF {mat_l_pf[i,j]:.2f}\nn={mat_l_n[i,j]}", ha="center", va="center", fontsize=7.8, color=tc, fontweight="bold")
    fig.colorbar(im2, ax=ax2, shrink=0.85, label="Tot R")

    # Panel 3: ALL 48 assets bar chart colored by group (positive green / negative red)
    adf_plot = adf.sort_values("filt_r", ascending=False).reset_index(drop=True)
    cols_bar = ["#58b382" if (g == "OV19" and v > 0) else ("#d97757" if g == "OV19" else ("#7aa6c2" if g == "EXTRA15" else "#8e887a"))
                for g, v in zip(adf_plot["grp"], adf_plot["filt_r"])]
    ax3.bar(range(len(adf_plot)), adf_plot["filt_r"], color=cols_bar, width=0.78, edgecolor="#262522", linewidth=0.5)
    ax3.axhline(0, color="#9a9385", lw=0.9)
    ax3.set_xticks(range(len(adf_plot)))
    ax3.set_xticklabels(adf_plot["sym"], rotation=65, ha="right", fontsize=7.8)
    ax3.set_ylabel("Net R (542d, 10bp)")
    ax3.set_title("ALL 48 Assets Per-Symbol Net R — SP_EMA1597 + LIGHT_PLAT (Green=OV19+, Terracotta=OV19-, Blue=EXTRA15, Gray=TRAD14)", fontweight="bold", pad=8)
    ax3.grid(axis="y", color="#2b2a27", alpha=0.7)
    fig.suptitle("SP_EMA1597 Parameter Heatmap & All-48 Asset Scorecard (542d, 30m LiqZ>1.75 + BOS, USER_TRAIL)", fontsize=14, fontweight="bold", y=0.97)
    fig.subplots_adjust(left=0.06, right=0.97, top=0.90, bottom=0.11)
    fig.savefig(OUT_PNG, dpi=140, facecolor="#141413")
    plt.close(fig)
    print(f"Saved PNG -> {OUT_PNG}")


if __name__ == "__main__":
    main()
