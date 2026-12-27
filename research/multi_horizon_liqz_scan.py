"""Multi-Dimensional Parallel Liquidation Z-Score Study (1D, 3D, 6D, 7D, 14D, 30D).

Tests across 19 validated crypto assets (542d 30m + 522d 5m-exact, C6, USER_TRAIL):
  1. Single-window A/B: win = 48(1D), 144(3D), 288(6D baseline), 336(7D), 672(14D), 1440(30D)
  2. 2D Heatmap: window x Z-threshold [1.25, 1.50, 1.75, 2.00, 2.25, 2.50, 3.00]
  3. Parallel multi-horizon combos (all strictly causal, zero lookahead!):
       - Consensus AND: (1D & 7D), (3D & 14D), (1D & 7D & 14D), (7D & 30D)
       - Union OR:      (1D | 7D), (3D | 14D), (1D | 14D | 30D)
       - Multi-Z Vote:  count([1D,3D,7D,14D,30D] > 1.75) >= k (k=2,3,4,5)
       - Continuous:    MEAN_Z([1D,3D,7D,14D,30D]) > 1.75 / 2.0, MIN_Z > 1.75, MAX_Z > 2.25
       - Regime Spread: (Z_1D - Z_14D) > +0.5 (calm-market shock), < -0.5 (exhaustion inside vol spike)
  4. Unbiased symmetric +/-1.5 ATR barrier Spearman check for each window & vote count!
  5. Saves PNG heatmap + CSV -> research/multi_horizon_liqz_scan.csv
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
from scipy import stats

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE, lookup_ema_for_ts30
from research.exhaustive_coinglass_scan_542d import build_m30_ema_ext
from research.rea_542d_enriched_backtest import sim_30m_slfirst
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z, sim_5m_exit

CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
BF5_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "klines" / "5M"
ART_DIR = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d")
OUT_PNG = ART_DIR / "multi_horizon_liqz_heatmap.png"
OUT_CSV = REPO / "research" / "multi_horizon_liqz_scan.csv"

WINS: list[tuple[str, int]] = [
    ("1D", 48),
    ("3D", 144),
    ("6D", 288),
    ("7D", 336),
    ("14D", 672),
    ("30D", 1440),
]
CORE5 = ("1D", "3D", "7D", "14D", "30D")
THRS = [1.25, 1.50, 1.75, 2.00, 2.25, 2.50, 3.00]


def y_sym_15(hi: np.ndarray, lo: np.ndarray, k0: int, ep: float, at: float, is_s: bool) -> float:
    if k0 >= len(hi) - 2 or at <= 0:
        return np.nan
    tp = ep - 1.5 * at if is_s else ep + 1.5 * at
    sl = ep + 1.5 * at if is_s else ep - 1.5 * at
    for k in range(k0, min(len(hi), k0 + 96)):
        hs = (hi[k] >= sl) if is_s else (lo[k] <= sl)
        ht = (lo[k] <= tp) if is_s else (hi[k] >= tp)
        if hs:
            return 0.0
        if ht:
            return 1.0
    return np.nan


def pack(d: pd.DataFrame, *, use_c6: bool = True, m_trials: int = 120) -> dict[str, Any]:
    if len(d) < 5:
        return {"n": len(d), "wr": 0.0, "pf": 0.0, "tot": 0.0, "tot20": 0.0, "dd": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0, "dsr": 0.0, "ex_bd": 0.0, "avg": 0.0}
    x = run_c6_portfolio(d, "rw", "xtw", max_open=6) if use_c6 else d.copy()
    x = x.dropna(subset=["rw"]).sort_values("xtw").reset_index(drop=True)
    if len(x) < 5:
        return {"n": len(x), "wr": 0.0, "pf": 0.0, "tot": 0.0, "tot20": 0.0, "dd": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0, "dsr": 0.0, "ex_bd": 0.0, "avg": 0.0}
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
        "tot": float(r.sum()), "tot20": float(r20.sum()), "dd": float(dd), "avg": float(r.mean()),
        "is": float(x[x.ts_entry < TS_VAL]["rw"].sum()),
        "va": float(x[(x.ts_entry >= TS_VAL + PURGE) & (x.ts_entry < TS_OOS)]["rw"].sum()),
        "oo": float(x[(x.ts_entry >= TS_OOS + PURGE) & (x.ts_entry < TS_DEC05)]["rw"].sum()),
        "dc": float(x[x.ts_entry >= TS_DEC05]["rw"].sum()),
        "dsr": float(100.0 * dsr), "ex_bd": ex_bd,
    }


def main() -> None:
    bf5_syms = {Path(p).stem.replace("USDT", "") for p in glob.glob(str(BF5_DIR / "*.parquet"))}
    spot_syms = []
    for p in sorted(glob.glob(str(CG_DIR / "*_m30.parquet"))):
        s = Path(p).name.replace("_m30.parquet", "")
        if "spot_delta_usd" in pq.ParquetFile(p).schema.names:
            c = pd.read_parquet(p, columns=["spot_delta_usd"])["spot_delta_usd"]
            if len(c) >= 1000 and c.notna().mean() >= 0.85:
                spot_syms.append(s)
    ov19 = sorted(set(spot_syms) & bf5_syms)
    print(f"Computing 6 LiqZ windows {WINS} in parallel across {len(ov19)} assets...", flush=True)

    b5_btc = pd.read_parquet(BF5_DIR / "BTCUSDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    bts5 = b5_btc["ts"].to_numpy(np.int64); bcl5 = b5_btc["close"].to_numpy(float)
    btc_cg = pd.read_parquet(CG_DIR / "BTC_m30.parquet", columns=["ts", "close"]).sort_values("ts").reset_index(drop=True)
    bts30 = btc_cg["ts"].to_numpy(np.int64); bcl30 = btc_cg["close"].to_numpy(float)
    b_e1597 = lookup_ema_for_ts30(bts30, build_m30_ema_ext(bts5, bcl5, bts30, bcl30, 1597), 1800)
    b_map = {int(bts30[i]): float((bcl30[i] / b_e1597[i] - 1.0) * 100.0) for i in range(len(bts30)) if np.isfinite(b_e1597[i])}

    # Collect super-pool: ANY bar where ANY of the 6 windows has Z > 1.25 AND passes base non-Z SP_EMA1597_OI filters!
    # Plus separate raw pool for unbiased symmetric +/-1.5 ATR barrier test (sampled where ANY core window > 1.5)
    sp_rows30: list[dict[str, Any]] = []
    sp_rows5: list[dict[str, Any]] = []
    raw_rows: list[dict[str, Any]] = []

    for sym in ov19:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "open", "high", "low", "close"]).sort_values("ts").drop_duplicates("ts")
        ts5 = b5["ts"].to_numpy(np.int64); op5, hi5, lo5, cl5 = [b5[k].to_numpy(float) for k in ("open", "high", "low", "close")]
        idx5 = {int(ts5[k]): k for k in range(len(ts5))}
        ts = df["ts"].to_numpy(np.int64); n = len(df)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        fd, sd, sqv = df["fut_delta_usd"].to_numpy(float), df["spot_delta_usd"].to_numpy(float), df["spot_qvol"].to_numpy(float)
        prem_c = df["prem_close_bp"].to_numpy(float); oi = df["oi_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        upw = (hi - np.maximum(op, cl)) / np.maximum(1e-12, hi - lo)
        fd4h = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(sd).rolling(8, min_periods=4).sum().to_numpy()
        fu_imb1 = np.where(qv > 0, fd / qv, np.nan); sp_imb1 = np.where(sqv > 0, sd / sqv, np.nan)
        oi_c4 = pd.Series(oi).pct_change(4).to_numpy() * 100.0
        dc = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))
        a_e1597 = lookup_ema_for_ts30(ts, build_m30_ema_ext(ts5, cl5, ts, cl, 1597), 1800)

        sz_map = {lbl: fast_posmed_z(slq, w) for lbl, w in WINS}
        lz_map = {lbl: fast_posmed_z(llq, w) for lbl, w in WINS}
        s_max = np.nanmax(np.vstack([sz_map[lbl] for lbl, _ in WINS]), axis=0)
        l_max = np.nanmax(np.vstack([lz_map[lbl] for lbl, _ in WINS]), axis=0)

        # Bar-level non-Z filters
        s_pre = (fd4h > 0) & (sd4h < 0) & (prem_c < 0) & (upw >= 0.35)
        l_pre = (rsi > 52.0) & np.isfinite(oi_c4) & (oi_c4 > 0.0) & np.isfinite(sp_imb1) & np.isfinite(fu_imb1) & (sp_imb1 > fu_imb1)

        # Start at 1440? Wait — keep full 542d history using whatever windows are ready (start at 300; 14D/30D gracefully NaN early)
        # Note: for fair apples-to-apples comparisons we also evaluate on bars >= 1440!
        for i in range(300, n - 5):
            for side, zmax_arr, zmap, pre_ok, is_s in (
                ("short", s_max, sz_map, bool(s_pre[i]), True),
                ("long", l_max, lz_map, bool(l_pre[i]), False),
            ):
                zm = zmax_arr[i]
                if not (np.isfinite(zm) and zm > 1.25):
                    continue
                conf = -1; ext = hi[i] if is_s else lo[i]
                for j in range(i + 1, min(n - 4, i + 13)):
                    ext = max(ext, hi[j]) if is_s else min(ext, lo[j])
                    if (cl[j] < lo[i]) if is_s else (cl[j] > hi[i]):
                        conf = j; break
                if conf < 0 or not (atr[conf] > 0):
                    continue
                tc = int(ts[conf]); te = tc + 1800; at = float(atr[conf]); ep = float(op[conf + 1])
                zvals = {lbl: float(zmap[lbl][i]) if np.isfinite(zmap[lbl][i]) else np.nan for lbl, _ in WINS}
                if i >= 1440 and zm > 1.5 and (i % 3 == 0):  # fast unbiased sample for symmetric barrier
                    ys = y_sym_15(hi, lo, conf + 1, ep, at, is_s)
                    if np.isfinite(ys):
                        raw_rows.append({"side": side, "ys": ys, **{f"z_{k}": v for k, v in zvals.items()}})
                if not pre_ok:
                    continue
                bd15 = b_map.get(tc, np.nan)
                ad15 = ((ep / a_e1597[conf] - 1.0) * 100.0) if np.isfinite(a_e1597[conf]) else np.nan
                oi_cf = oi_c4[conf]
                if is_s:
                    if not (np.isfinite(bd15) and np.isfinite(ad15) and bd15 <= -5.0 and ad15 < 0.0 and np.isfinite(oi_cf) and oi_cf <= -0.5):
                        continue
                else:
                    if not (np.isfinite(bd15) and np.isfinite(ad15) and bd15 > 0.5 and ad15 > 0.5 and np.isfinite(oi_cf) and oi_cf >= 0.0):
                        continue
                d3 = max(3.0 * at, ((ext + 0.25 * at) - ep) if is_s else (ep - (ext - 0.25 * at)))
                sl0 = (ep + d3) if is_s else (ep - d3)
                rw, xt = sim_30m_slfirst(op, hi, lo, cl, ts, conf + 1, side, sl0, mode="USER_TRAIL", rt_bp=10.0)
                if not np.isfinite(rw):
                    continue
                rw20, _ = sim_30m_slfirst(op, hi, lo, cl, ts, conf + 1, side, sl0, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                row = {"sym": sym, "side": side, "i_bar": i, "ts_sp": int(ts[i]), "ts_cf": tc, "ts_entry": te, "xtw": xt, "rw": rw, "rw20": rw20,
                       **{f"z_{k}": v for k, v in zvals.items()}}
                sp_rows30.append(row)
                k0 = idx5.get(te)
                if k0 is not None and te < TS_DEC05 and k0 < len(ts5) - 10:
                    e5 = float(op5[k0]); d5 = max(3.0 * at, ((ext + 0.25 * at) - e5) if is_s else (e5 - (ext - 0.25 * at)))
                    r5, x5, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, side, e5 + d5 if is_s else e5 - d5, mode="USER_TRAIL")
                    r520, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, side, e5 + d5 if is_s else e5 - d5, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                    sp_rows5.append({**row, "xtw": x5, "rw": r5, "rw20": r520})

    P3 = pd.DataFrame(sp_rows30); P5 = pd.DataFrame(sp_rows5); RW = pd.DataFrame(raw_rows)
    print(f"Super-pool ready: SP30={len(P3)} (all>=1440: {(P3.i_bar>=1440).sum()}) | SP5={len(P5)} | RAW_SYM={len(RW)}", flush=True)

    def dedup_per_sym(df_sub: pd.DataFrame) -> pd.DataFrame:
        """Apply exact non-overlapping cooldown per (sym, side): skip until ts_sp > last_ts_cf + 3600."""
        if df_sub.empty:
            return df_sub
        out_idx = []
        for (_, _), g in df_sub.sort_values("ts_sp").groupby(["sym", "side"]):
            skip_ts = -1
            for idx, ts_sp, ts_cf in zip(g.index, g["ts_sp"].to_numpy(np.int64), g["ts_cf"].to_numpy(np.int64)):
                if ts_sp >= skip_ts:
                    out_idx.append(idx)
                    skip_ts = int(ts_cf) + 3600
        return df_sub.loc[out_idx]

    # 1. Symmetric +/-1.5 ATR barrier Spearman check (apples-to-apples i>=1440)
    print("\n=== 1. UNBIASED SYMMETRIC +/-1.5 ATR BARRIER SPEARMAN (i>=1440, 30D-WARMED) ===")
    for sd in ("short", "long"):
        sub = RW[RW.side == sd]
        parts = []
        for lbl, _ in WINS:
            s_ = sub[[f"z_{lbl}", "ys"]].dropna()
            rh, pv = stats.spearmanr(s_[f"z_{lbl}"], s_["ys"])
            parts.append(f"{lbl}:{rh:+.4f}(p={pv:.1e})")
        print(f"  {sd.upper():5s} (n={len(sub)}): " + " | ".join(parts))
        # Vote count & spread
        zm = sub[[f"z_{k}" for k in CORE5]].to_numpy(float)
        vc = np.nansum(zm > 1.75, axis=1)
        spr = sub["z_1D"].to_numpy(float) - sub["z_14D"].to_numpy(float)
        r_vc, p_vc = stats.spearmanr(vc, sub["ys"])
        ok = np.isfinite(spr)
        r_sp, p_sp = stats.spearmanr(spr[ok], sub["ys"].to_numpy(float)[ok])
        print(f"  {sd.upper():5s} COMBOS   : VOTE_1.75:{r_vc:+.4f}(p={p_vc:.1e}) | (Z_1D-Z_14D):{r_sp:+.4f}(p={p_sp:.1e})")

    # 2. 2D Heatmap: Window x Z-threshold (542d 30m C6, APPLES-TO-APPLES on common warmed range i>=1440!)
    P3W = P3[P3.i_bar >= 1440].copy()
    P5W = P5[P5.i_bar >= 1440].copy()
    mat_tot = np.zeros((len(WINS), len(THRS)))
    mat_pf = np.zeros((len(WINS), len(THRS)))
    mat_dsr = np.zeros((len(WINS), len(THRS)))
    mat_n = np.zeros((len(WINS), len(THRS)), dtype=int)
    print("\n=== 2. 2D HEATMAP: WINDOW x Z-THRESHOLD (OV19, COMMON i>=1440 = ~512D, 30M C6) ===")
    print("WIN  | " + " | ".join(f"{f'Z>{t:.2f}':^15s}" for t in THRS))
    scan_rows = []
    for iw, (lbl, w) in enumerate(WINS):
        cells = []
        for it, thr in enumerate(THRS):
            sub = dedup_per_sym(P3W[P3W[f"z_{lbl}"] > thr])
            pk = pack(sub, use_c6=True, m_trials=120)
            mat_tot[iw, it] = pk["tot"]; mat_pf[iw, it] = pk["pf"]; mat_dsr[iw, it] = pk["dsr"]; mat_n[iw, it] = pk["n"]
            cells.append(f"{pk['tot']:+4.0f}R/{pk['pf']:.2f}/{pk['n']:3d}")
            scan_rows.append({"kind": "SINGLE", "rule": f"{lbl}_Z>{thr:.2f}", "window": lbl, "thr": thr, **{k: round(v, 3) if isinstance(v, float) else v for k, v in pk.items()}})
        print(f"{lbl:4s} | " + " | ".join(f"{c:^15s}" for c in cells))

    # 3. Parallel Multi-Horizon Combos (tested on BOTH common i>=1440 30m & 5m-exact!)
    def _add_feats(df_: pd.DataFrame) -> pd.DataFrame:
        d = df_.copy()
        arr = d[[f"z_{k}" for k in CORE5]].to_numpy(float)
        d["z_mean5"] = np.nanmean(arr, axis=1)
        d["z_min5"] = np.nanmin(arr, axis=1)
        d["z_max5"] = np.nanmax(arr, axis=1)
        d["z_vote175"] = np.nansum(arr > 1.75, axis=1)
        d["z_vote200"] = np.nansum(arr > 2.00, axis=1)
        d["z_spr_1_14"] = d["z_1D"] - d["z_14D"]
        d["z_spr_3_30"] = d["z_3D"] - d["z_30D"]
        return d

    P3F = _add_feats(P3W); P5F = _add_feats(P5W)
    combos = [
        ("BASE: 6D > 1.75",             lambda d: d.z_6D > 1.75),
        ("SINGLE: 1D > 1.75",           lambda d: d.z_1D > 1.75),
        ("SINGLE: 3D > 1.75",           lambda d: d.z_3D > 1.75),
        ("SINGLE: 7D > 1.75",           lambda d: d.z_7D > 1.75),
        ("SINGLE: 14D > 1.75",          lambda d: d.z_14D > 1.75),
        ("SINGLE: 30D > 1.75",          lambda d: d.z_30D > 1.75),
        ("AND: 1D>1.75 & 7D>1.75",      lambda d: (d.z_1D > 1.75) & (d.z_7D > 1.75)),
        ("AND: 3D>1.75 & 14D>1.75",     lambda d: (d.z_3D > 1.75) & (d.z_14D > 1.75)),
        ("AND: 1D>1.75 & 7D>1.75 & 14D",lambda d: (d.z_1D > 1.75) & (d.z_7D > 1.75) & (d.z_14D > 1.75)),
        ("AND: 7D>1.75 & 30D>1.75",     lambda d: (d.z_7D > 1.75) & (d.z_30D > 1.75)),
        ("AND: 1D>1.5 & 14D>1.5",       lambda d: (d.z_1D > 1.50) & (d.z_14D > 1.50)),
        ("OR : 1D>1.75 | 14D>1.75",     lambda d: (d.z_1D > 1.75) | (d.z_14D > 1.75)),
        ("OR : 3D>1.75 | 30D>1.75",     lambda d: (d.z_3D > 1.75) | (d.z_30D > 1.75)),
        ("OR : 1D>2.0 | 7D>1.75 | 30D>2",lambda d: (d.z_1D > 2.00) | (d.z_7D > 1.75) | (d.z_30D > 2.00)),
        ("VOTE >= 2/5 (>1.75)",         lambda d: d.z_vote175 >= 2),
        ("VOTE >= 3/5 (>1.75)",         lambda d: d.z_vote175 >= 3),
        ("VOTE >= 4/5 (>1.75)",         lambda d: d.z_vote175 >= 4),
        ("VOTE == 5/5 (>1.75)",         lambda d: d.z_vote175 == 5),
        ("MEAN5 > 1.75",                lambda d: d.z_mean5 > 1.75),
        ("MEAN5 > 2.00",                lambda d: d.z_mean5 > 2.00),
        ("MIN5  > 1.50",                lambda d: d.z_min5 > 1.50),
        ("MAX5  > 2.25",                lambda d: d.z_max5 > 2.25),
        ("1D-14D > +0.5 (calm shock)",  lambda d: (d.z_7D > 1.50) & (d.z_spr_1_14 > 0.5)),
        ("1D-14D < -0.5 (vol spike)",   lambda d: (d.z_14D > 1.50) & (d.z_spr_1_14 < -0.5)),
        ("3D-30D < -0.5 (macro spike)", lambda d: (d.z_30D > 1.50) & (d.z_spr_3_30 < -0.5)),
    ]

    print("\n=== 3. PARALLEL MULTI-HORIZON COMBOS (COMMON i>=1440 = ~512D, 30M C6, m_trials=120) ===")
    for nm, fn in combos:
        sub3 = dedup_per_sym(P3F[fn(P3F)])
        pk3 = pack(sub3, use_c6=True, m_trials=120)
        sub5 = dedup_per_sym(P5F[fn(P5F)])
        pk5 = pack(sub5, use_c6=True, m_trials=120)
        print(f"  {nm:30s} | 30m: n={pk3['n']:3d} WR={pk3['wr']:4.1f}% PF={pk3['pf']:4.2f} tot={pk3['tot']:+6.1f}R(20:{pk3['tot20']:+5.1f}) DD={pk3['dd']:5.1f} DC={pk3['dc']:+5.1f} DSR={pk3['dsr']:4.1f}% | 5m: tot={pk5['tot']:+6.1f}R PF={pk5['pf']:4.2f} DSR={pk5['dsr']:4.1f}%")
        scan_rows.append({"kind": "COMBO_30M", "rule": nm, "window": "MULTI", "thr": 0.0, **{k: round(v, 3) if isinstance(v, float) else v for k, v in pk3.items()}})
        scan_rows.append({"kind": "COMBO_5M", "rule": nm, "window": "MULTI", "thr": 0.0, **{k: round(v, 3) if isinstance(v, float) else v for k, v in pk5.items()}})

    pd.DataFrame(scan_rows).to_csv(OUT_CSV, index=False)
    print(f"\nSaved CSV -> {OUT_CSV}")

    # Render clean dark-theme 2-panel figure (Window x Threshold heatmap + Top Combo bar comparison)
    plt.rcParams.update({
        "figure.facecolor": "#141413", "axes.facecolor": "#1c1c1a",
        "axes.edgecolor": "#3a3935", "axes.labelcolor": "#d9d6cc",
        "text.color": "#eae6dc", "xtick.color": "#c9c4b8", "ytick.color": "#c9c4b8",
        "font.size": 9.3,
    })
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(15.5, 6.4), gridspec_kw={"width_ratios": [1.15, 1.0], "wspace": 0.28})

    im = ax1.imshow(mat_tot, cmap="RdYlGn", aspect="auto", vmin=40, vmax=185)
    ax1.set_xticks(range(len(THRS))); ax1.set_xticklabels([f">{t:.2f}" for t in THRS])
    ax1.set_yticks(range(len(WINS))); ax1.set_yticklabels([f"{lbl}\n({w}b)" for lbl, w in WINS])
    ax1.set_xlabel("Liquidation Z Threshold"); ax1.set_ylabel("Rolling PosMed Window")
    ax1.set_title("Single-Window Heatmap (Tot R / PF / DSR%)", fontweight="bold", pad=10)
    for iw in range(len(WINS)):
        for it in range(len(THRS)):
            v = mat_tot[iw, it]
            tc = "#111111" if 85 < v < 155 else "#f5f2ea"
            ax1.text(it, iw, f"{v:+.0f}R\nPF {mat_pf[iw,it]:.2f}\nDSR {mat_dsr[iw,it]:.0f}%", ha="center", va="center", fontsize=7.6, color=tc, fontweight="bold")
    fig.colorbar(im, ax=ax1, shrink=0.85, label="Tot R (30m C6)")

    c30 = pd.DataFrame([r for r in scan_rows if r["kind"] == "COMBO_30M"]).sort_values("tot", ascending=True)
    y_pos = np.arange(len(c30))
    colors = ["#d97757" if "BASE" in r else ("#58b382" if r_tot >= 150 else "#7aa6c2") for r, r_tot in zip(c30["rule"], c30["tot"])]
    ax2.barh(y_pos, c30["tot"], color=colors, height=0.72, edgecolor="#262522", lw=0.4)
    ax2.set_yticks(y_pos); ax2.set_yticklabels(c30["rule"], fontsize=7.8)
    ax2.set_xlabel("Net R (30m C6, 10bp, common ~512d)")
    ax2.set_title("Parallel Multi-Horizon Combos vs 6D Baseline", fontweight="bold", pad=10)
    ax2.axvline(float(c30.loc[c30["rule"].str.startswith("BASE"), "tot"].iloc[0]), color="#d97757", ls="--", lw=1.1, alpha=0.8)
    ax2.grid(axis="x", color="#2b2a27", alpha=0.7)
    for yp, v, dsr_v in zip(y_pos, c30["tot"], c30["dsr"]):
        ax2.text(max(2.0, v + 2.0), yp, f"{v:+.0f}R ({dsr_v:.0f}%)", va="center", fontsize=7.0, color="#d9d6cc")

    fig.suptitle("Multi-Horizon Liquidation Z-Score Study: 1D · 3D · 6D · 7D · 14D · 30D (OV19, SP_EMA1597_OI)", fontsize=13.5, fontweight="bold", y=0.97)
    fig.subplots_adjust(left=0.07, right=0.97, top=0.87, bottom=0.12)
    fig.savefig(OUT_PNG, dpi=140, facecolor="#141413")
    plt.close(fig)
    print(f"Saved PNG -> {OUT_PNG}")


if __name__ == "__main__":
    main()
