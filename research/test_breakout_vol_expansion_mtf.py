"""Test User's Breakout Volume Expansion Hypothesis across ALL33 (542d) on 30m / 1h / 2h / 4h.

Matched to user's CoinGlass Legend OQEF71Gp screenshots (2026-11-12 11:00Z -> 13:00Z BTCUSDT 1h, below EMA89):
  - Spike candle (11:00Z):    Long Liq $13.82M, Vol 9.12K BTC (delta -1.48K)
  - Breakout candle (13:00Z): Long Liq $91.54M, Vol 17.65K BTC (1.94x!), delta -2.30K, closes below spike low!

Tests volume/liq/delta escalation at breakout bar vs spike bar across:
  - TFs: 30m, 1h, 2h, 4h (ALL33, C8, +8h funding, max 1 open per asset)
  - MAs: NONE, EMA 89 (AST), EMA 233 (AST), SMA 45.8d (AST)
  - Exits: EX2R (exact spike SL, 2R), F2%_2R (MIN_SL>=2%, 2R), 3A_CH8 (3xATR, CHAND_3.25_TP8)
  - Also computes exact artifact-free binary-win Spearman rho (IS vs OO sign) on vol_ratio, liq_ratio, delta_cf_al.
ZERO mutations to live :3058 SP_SMA2200_30M_BOS_OI.
"""
from __future__ import annotations

import math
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

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA14, OV19
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.redteam_edge_proof_all33 import nw_hac_tstat
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, sma_dist_pct
from research.test_30m_ema233_2r_trail_all33 import sim_mode

ALL33 = list(OV19) + list(EXTRA14)
TF_LIST = [
    ("30m", 1, 1800, 288, 2200),
    ("1h",  2, 3600, 144, 1100),
    ("2h",  4, 7200,  72,  550),
    ("4h",  8, 14400, 36,  275),
]


def resample_full(df: pd.DataFrame, mult: int, bar_sec: int) -> pd.DataFrame:
    if mult == 1:
        return df[["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd", "fut_delta_usd", "fund_bp"]].copy()
    g = df["ts"].to_numpy(np.int64) // bar_sec
    tmp = pd.DataFrame({
        "grp": g, "ts": g * bar_sec,
        "open": df["open"].to_numpy(float), "high": df["high"].to_numpy(float),
        "low": df["low"].to_numpy(float), "close": df["close"].to_numpy(float),
        "qvol": df["qvol"].to_numpy(float),
        "short_liq_usd": df["short_liq_usd"].to_numpy(float),
        "long_liq_usd": df["long_liq_usd"].to_numpy(float),
        "fut_delta_usd": df["fut_delta_usd"].to_numpy(float),
        "fund_bp": df["fund_bp"].to_numpy(float),
    })
    out = tmp.groupby("grp", as_index=False).agg(
        ts=("ts", "first"), open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"),
        qvol=("qvol", "sum"), short_liq_usd=("short_liq_usd", "sum"), long_liq_usd=("long_liq_usd", "sum"),
        fut_delta_usd=("fut_delta_usd", "sum"), fund_bp=("fund_bp", "first"), cnt=("ts", "count"),
    )
    return out[out["cnt"] == mult].drop(columns=["grp", "cnt"]).reset_index(drop=True)


def resample_pre(pre_cl: np.ndarray, mult: int) -> np.ndarray:
    if mult == 1 or len(pre_cl) < mult:
        return pre_cl
    n = (len(pre_cl) // mult) * mult
    return pre_cl[-n:].reshape(-1, mult)[:, -1]


def pack(sub: pd.DataFrame, all_days: np.ndarray, rc: str, rc4: str, rc20: str, xc: str, max_open: int = 8) -> dict[str, Any]:
    if len(sub) < 15:
        return {"n": len(sub), "wr": 0.0, "pf": 0.0, "t4": 0.0, "t10": 0.0, "t20": 0.0, "dd": 0.0,
                "sh": 0.0, "t": 0.0, "dsr": 0.0, "qp": "0/0", "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0, "exq3": 0.0, "exbd": 0.0}
    x = run_c6_portfolio(sub.dropna(subset=[rc]), rc, xc, max_open=max_open).sort_values(xc).reset_index(drop=True)
    r = x[rc].to_numpy(float); r4 = x[rc4].to_numpy(float); r20 = x[rc20].to_numpy(float)
    te = x["ts_entry"].to_numpy(np.int64); xd = x[xc].to_numpy(np.int64) // 86400
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    ds = pd.Series(r).groupby(xd).sum().reindex(all_days, fill_value=0.0)
    dser = ds.to_numpy(float); sd = float(np.std(dser, ddof=1))
    sh = float(np.mean(dser) / sd * math.sqrt(365.0)) if sd > 0 else 0.0
    tnw, _ = nw_hac_tstat(dser, lags=7)
    _, dsr = deflated_sharpe(dser, m_trials=500)
    pq = pd.to_datetime(x[xc], unit="s", utc=True).dt.to_period("Q").astype(str)
    qmap = {k: float(v) for k, v in pd.Series(r).groupby(pq).sum().items()}
    return {
        "n": len(r), "wr": round(100.0 * (r > 0).mean(), 1), "pf": round(pf, 2),
        "t4": round(float(r4.sum()), 1), "t10": round(float(r.sum()), 1), "t20": round(float(r20.sum()), 1),
        "dd": round(dd, 1), "sh": round(sh, 2), "t": round(tnw, 2), "dsr": round(100.0 * dsr, 1),
        "qp": f"{sum(v > 0 for v in qmap.values())}/{len(qmap)}",
        "is": round(float(r[te < TS_VAL].sum()), 1),
        "va": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
        "oo": round(float(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum()), 1),
        "dc": round(float(r[te >= TS_DEC05].sum()), 1),
        "exq3": round(float(sum(v for k, v in qmap.items() if k != "2026Q3")), 1),
        "exbd": round(float(r.sum() - ds.sort_values(ascending=False).iloc[:3].sum()), 1),
    }


def main() -> None:
    print("Loading ALL33 m30 parquets & pre-seed history...", flush=True)
    raw30: dict[str, pd.DataFrame] = {}
    pre_cl: dict[str, np.ndarray] = {}
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for c in ("fund_bp", "fut_delta_usd"):
            if c not in df.columns: df[c] = 0.0
        raw30[sym] = df
        pre_cl[sym] = build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=4000)[1]

    # Verify user's 2026-11-12 11:00Z & 13:00Z BTC 1h screenshot bars
    btc_1h = resample_full(raw30["BTC"], 2, 3600)
    b_e89 = ema_dist_pct(resample_pre(pre_cl["BTC"], 2), btc_1h["close"].to_numpy(float), 89)
    btc_1h["dt"] = pd.to_datetime(btc_1h["ts"], unit="s", utc=True)
    btc_1h["e89_pct"] = b_e89
    print("=== [SCREENSHOT MATCH] BTC 1h 2026-11-12 10:00Z..14:00Z ===")
    m = (btc_1h["dt"] >= "2026-11-12 10:00:00+00:00") & (btc_1h["dt"] <= "2026-11-12 14:00:00+00:00")
    for _, rw in btc_1h[m].iterrows():
        print(f"  {rw['dt']} O={rw['open']:.1f} H={rw['high']:.1f} L={rw['low']:.1f} C={rw['close']:.1f} qvol=${rw['qvol']/1e6:.0f}M L_liq=${rw['long_liq_usd']/1e6:.2f}M S_liq=${rw['short_liq_usd']/1e6:.2f}M d=${rw['fut_delta_usd']/1e6:+.1f}M E89%={rw['e89_pct']:+.2f}%")

    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)
    hdr = f"  {'Filter':30s} | {'n':>4} {'WR':>5} {'PF':>4} {'4bp':>6} {'10bp':>6} {'20bp':>7} {'DD':>6} {'Sh':>5} {'NWt':>5} {'DSR':>5} {'Q+':>3} | {'ExQ3':>6} {'Ex3d':>6} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4}"
    sep = "  " + "-" * 138

    for tf_name, mult, bar_sec, z_win, s_span in TF_LIST:
        rows: list[dict[str, Any]] = []
        for sym in ALL33:
            sdf = resample_full(raw30[sym], mult, bar_sec)
            spre = resample_pre(pre_cl[sym], mult)
            ts = sdf["ts"].to_numpy(np.int64)
            op, hi, lo, cl, qv = [sdf[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
            fd = sdf["fut_delta_usd"].to_numpy(float); fbp = sdf["fund_bp"].to_numpy(float)
            slq, llq = sdf["short_liq_usd"].to_numpy(float), sdf["long_liq_usd"].to_numpy(float)
            atr = compute_atr14(hi, lo, cl)
            sz = fast_posmed_z(slq, z_win); lz = fast_posmed_z(llq, z_win)
            a_e89 = ema_dist_pct(spre, cl, 89)
            a_e233 = ema_dist_pct(spre, cl, 233)
            a_s45 = sma_dist_pct(spre, cl, s_span)

            sk = {"long": -1, "short": -1}
            start_i = max(60, min(z_win + 10, len(ts) // 10))
            for i in range(start_i, len(ts) - 6):
                for side, zval, dom_liq, opp_liq, zarr, dom_arr in (
                    ("long", float(sz[i]) if np.isfinite(sz[i]) else -9.0, slq[i], llq[i], sz, slq),
                    ("short", float(lz[i]) if np.isfinite(lz[i]) else -9.0, llq[i], slq[i], lz, llq),
                ):
                    if i < sk[side] or zval <= 1.75 or not (dom_liq > opp_liq):
                        continue
                    rng = hi[i] - lo[i]
                    if rng <= 1e-12: continue
                    rng_pct = rng / max(1e-12, lo[i] if side == "long" else hi[i]) * 100.0
                    if rng_pct > 5.0: continue
                    conf = -1; broken_opp = False
                    for j in range(i + 1, min(len(ts) - 3, i + 4)):
                        if side == "long":
                            if cl[j] < lo[i]: broken_opp = True; break
                            if cl[j] > hi[i]: conf = j; break
                        else:
                            if cl[j] > hi[i]: broken_opp = True; break
                            if cl[j] < lo[i]: conf = j; break
                    if conf < 0 or broken_opp or atr[conf] <= 0: continue
                    sk[side] = conf + 2
                    sgn = 1.0 if side == "long" else -1.0
                    ep = float(op[conf + 1]); at = float(atr[conf])
                    slp = float(lo[i]) if side == "long" else float(hi[i])
                    risk = (ep - slp) * sgn
                    if risk <= 1e-12 or risk / ep * 100.0 > 6.25: continue
                    r0, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=0.0)
                    re4, xte = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=4.0)
                    re10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=10.0)
                    re20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=20.0, slip_r=0.15)
                    sl_a3 = ep - sgn * max(risk, 3.0 * at)
                    ra4, xta = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a3, at, "CHAND_3.25_TP8", rt_bp=4.0)
                    ra10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a3, at, "CHAND_3.25_TP8", rt_bp=10.0)
                    ra20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a3, at, "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)
                    vol_rat = float(qv[conf] / max(1e-9, qv[i]))
                    liq_rat = float(dom_arr[conf] / max(1.0, dom_liq))
                    z_cf = float(zarr[conf]) if np.isfinite(zarr[conf]) else -9.0
                    d_sp_al = sgn * float(fd[i])
                    d_cf_al = sgn * float(fd[conf])
                    rows.append({
                        "sym": sym, "side": side, "ts_entry": int(ts[conf]) + bar_sec,
                        "win_g": float(r0 > 0), "vol_rat": vol_rat, "liq_rat": liq_rat,
                        "z_cf": z_cf, "d_cf_al": d_cf_al, "d_esc": float(d_cf_al > 0 and d_cf_al > d_sp_al),
                        "a_e89": sgn * float(a_e89[conf]), "a_e233": sgn * float(a_e233[conf]), "a_s45": sgn * float(a_s45[conf]),
                        "re4": re4, "re10": re10, "re20": re20, "xte": xte,
                        "ra4": ra4, "ra10": ra10, "ra20": ra20, "xta": xta,
                    })

        D = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
        Di = D[D.ts_entry < TS_OOS]; Do = D[D.ts_entry >= TS_OOS + PURGE]
        print(f"\n==================== {tf_name} BREAKOUT VOLUME/LIQ/DELTA ESCALATION (ALL33, n={len(D):,}) ====================")
        # 1. Binary-win Spearman check (gross r0 > 0)
        for fn in ("vol_rat", "liq_rat", "d_cf_al", "z_cf"):
            ra, pa = spearmanr(D[fn], D["win_g"])
            ri, _ = spearmanr(Di[fn], Di["win_g"])
            ro, _ = spearmanr(Do[fn], Do["win_g"])
            print(f"  Spearman {fn:8s} vs gross_win: rho={ra:+.4f} p={pa:.2e} | IS={ri:+.4f} OO={ro:+.4f} {'SAME' if np.sign(ri)==np.sign(ro) else 'FLIP'}")

        for ma_lbl, mdf in [("NONE", D), ("E89", D[D.a_e89 > 0]), ("E233", D[D.a_e233 > 0]), ("S45.8d", D[D.a_s45 > 0])]:
            for xl, rc, rc4, rc20, xc in [("EX2R", "re10", "re4", "re20", "xte"), ("3A_CH8", "ra10", "ra4", "ra20", "xta")]:
                if ma_lbl not in ("NONE", "E89", "S45.8d") and xl == "EX2R":
                    continue
                print(f"\n  --- {tf_name} | {ma_lbl} | {xl} ---")
                print(hdr); print(sep)
                for fn, sub in [
                    ("V0: ALL (baseline)", mdf),
                    ("V1: vol_cf > vol_sp (>=1.0x)", mdf[mdf.vol_rat > 1.0]),
                    ("V2: vol_cf >= 1.25x vol_sp", mdf[mdf.vol_rat >= 1.25]),
                    ("V3: vol_cf >= 1.50x vol_sp", mdf[mdf.vol_rat >= 1.50]),
                    ("V4: vol_cf >= 2.00x vol_sp", mdf[mdf.vol_rat >= 2.00]),
                    ("V5: vol_cf <= vol_sp (CTRL)", mdf[mdf.vol_rat <= 1.0]),
                    ("V6: V1 + liq_cf > liq_sp", mdf[(mdf.vol_rat > 1.0) & (mdf.liq_rat > 1.0)]),
                    ("V7: V1 + delta_esc (al & >sp)", mdf[(mdf.vol_rat > 1.0) & (mdf.d_esc == 1)]),
                    ("V8: V1 + liq>sp + delta_al>0", mdf[(mdf.vol_rat > 1.0) & (mdf.liq_rat > 1.0) & (mdf.d_cf_al > 0)]),
                    ("V9: V1 + z_cf > 1.75 (2nd liq)", mdf[(mdf.vol_rat > 1.0) & (mdf.z_cf > 1.75)]),
                ]:
                    p = pack(sub, all_days, rc, rc4, rc20, xc)
                    print(f"  {fn:30s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t4']:+6.1f} {p['t10']:+6.1f} {p['t20']:+7.1f} {p['dd']:6.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% {p['qp']:>3} | {p['exq3']:+6.1f} {p['exbd']:+6.1f} | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")


if __name__ == "__main__":
    main()
