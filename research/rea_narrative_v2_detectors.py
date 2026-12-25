"""Narrative-of-the-Day v2: 3 causal low-parameter regime detectors + 5 falsifiable experiments.

Companion to `research/AUDIT_792c4c38_findings.md` (adversarial audit @ 792c4c38e).
Runs on the same gitignored `historical_data/cryptohft_agg_liq/{SYM}_m30.parquet` enriched
files as `ab_h1_ema233_vs_h4_ema233.py` — pools are constructed IDENTICALLY (zero drift)
so every A/B below is comparable to the H4_BOTH / H1_BTC baselines.

Detectors (all strictly causal: rolling windows end at the evaluated bar; BTC regime values
are looked up at the confirming bar's ts, same convention as `btc_de233.get(int(ts[conf]))`):
  D1 FLOW_DIV_REGIME  market-aggregate spot-minus-perp delta, 4h (8 x 30m bars). 0 new params.
  D2 OI_PRICE_REGIME  BTC oi_chg4 sign x BTC 4h return sign -> 4 states. 0 new params.
  D3 LIQ_EXHAUSTION   market liq imbalance 1h vs 24h: cascade-active block / exhaustion arm.

Experiments (exact falsification criteria in the table printed at the end):
  E1_ADAPT_Z1   adaptive (C-EMA233_H1)/ATR14_H1 gate, IS-quantile-matched to H4(-5/+0.5)
                occupancy. Falsify: OOS PF < H4_BOTH OOS PF by >10% or n drops >30%.
                Expected failure: threshold instability if H1 sigma drifts (it was stable
                at ~3.5% 2025-07..2026-11, so fixed -5% likely already captures it).
  E2_OI_REGIME  D2 as lane veto on the baseline H4_BOTH pools. SHORT armed only in OI-down/
                P-up (short-covering squeeze); LONG armed only in OI-down/P-down (long flush).
                Falsify: VAL PF < 1.2 or IS/VAL/OOS sign inconsistency vs baseline.
                Expected failure: OI coverage is 98.3% on only 22 assets; BTC-only OI may be
                too noisy at 4h — if state occupancy is <10% per arm, the veto is dead.
  E3_LIQ_EXHAUST D3 timing veto: block SHORT entries while market 1h short-liq imbalance
                > +0.6 with 24h > +0.35 (squeeze still accelerating); mirror for LONG.
                Falsify: blocked trades must have LOWER avg R than allowed trades; if blocked
                avg R >= allowed avg R, the gate destroys edge -> kill.
                Expected failure: 1h window too twitchy -> too many blocks in Dec-2026-style
                multi-day squeezes.
  E4_CHOP_BREAKOUT dead-zone-only continuation lane: when -5% < BTC H4 de233 <= +0.5%,
                30m Donchian-20 breakout + oi_chg4 > 0, SL=1.5*ATR30, STRICT 2R TP, 5m-exact.
                Falsify: PF < 1.1 in ANY split, or total < 0 at 10bp costs.
                Expected failure: chop zone breakouts are exactly where whipsaw lives.
  E5 (bookkeeping, not strategy): every variant prints DSR at M in {45, 500, 5000}. The
                honest M is the cumulative count of scored configs across the repo (>=1000).

Usage:  python -m research.rea_narrative_v2_detectors [--m-honest 5000]
"""
from __future__ import annotations

import argparse
import glob
import math
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, compute_ema, fast_posmed_z, sim_5m_exit

CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
BF5_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "klines" / "5M"

TS_VAL = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS = int(pd.Timestamp("2026-08-01T00:00:00Z").timestamp())
TS_DEC05 = int(pd.Timestamp("2026-12-05T00:00:00Z").timestamp())
PURGE = 12 * 3600
DONCH = 20          # 30m bars = 10h Donchian window (E4)
E4_SL_ATR = 1.5     # E4 stop multiple
E4_TP_R = 2.0       # E4 target


# ---------------------------------------------------------------------------
# Causal timeframe machinery (same conventions as ab_h1_ema233_vs_h4_ema233.py:49-54)
# ---------------------------------------------------------------------------
def causal_tf_ema233(ts: np.ndarray, cl: np.ndarray, tf_sec: int) -> np.ndarray:
    bk = ts // tf_sec
    g = pd.DataFrame({"bk": bk, "cl": cl}).groupby("bk", as_index=False)["cl"].last().sort_values("bk")
    emap = dict(zip(g["bk"].to_numpy(np.int64), compute_ema(g["cl"].to_numpy(float), 233)))
    return np.array([emap.get(int(b) - 1, np.nan) for b in bk], float)


def wilder_atr(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, n: int = 14) -> np.ndarray:
    tr = np.maximum(hi - lo, np.maximum(np.abs(hi - np.roll(cl, 1)), np.abs(lo - np.roll(cl, 1))))
    tr[0] = hi[0] - lo[0]
    atr = np.zeros(len(cl))
    if len(cl) > n:
        atr[n] = tr[: n + 1].mean()
        for i in range(n + 1, len(cl)):
            atr[i] = (atr[i - 1] * (n - 1) + tr[i]) / n
    return atr


def causal_tf_atr(ts: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, tf_sec: int, n: int = 14) -> np.ndarray:
    """ATR14 over COMPLETED tf-buckets, mapped from the prior closed bucket (causal)."""
    bk = ts // tf_sec
    g = (pd.DataFrame({"bk": bk, "hi": hi, "lo": lo, "cl": cl})
         .groupby("bk", as_index=False).agg(hi=("hi", "last"), lo=("lo", "last"), cl=("cl", "last"))
         .sort_values("bk"))
    a = wilder_atr(g["hi"].to_numpy(float), g["lo"].to_numpy(float), g["cl"].to_numpy(float), n)
    amap = dict(zip(g["bk"].to_numpy(np.int64), a))
    return np.array([amap.get(int(b) - 1, np.nan) for b in bk], float)


# ---------------------------------------------------------------------------
# Market-wide regime series (D1/D2/D3), all keyed by 30m bar ts, causal at bar close
# ---------------------------------------------------------------------------
def build_regimes(spot_syms: list[str]) -> dict[str, Any]:
    # BTC factor series
    bdf = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").reset_index(drop=True)
    bts = bdf["ts"].to_numpy(np.int64)
    bcl = bdf["close"].to_numpy(float)
    bhi, blo = bdf["high"].to_numpy(float), bdf["low"].to_numpy(float)
    boi = bdf["oi_usd"].to_numpy(float) if "oi_usd" in bdf.columns else np.full(len(bdf), np.nan)
    be_h4 = causal_tf_ema233(bts, bcl, 14400)
    be_h1 = causal_tf_ema233(bts, bcl, 3600)
    atr_h1 = causal_tf_atr(bts, bhi, blo, bcl, 3600)
    de_h4 = (bcl / be_h4 - 1.0) * 100.0
    de_h1 = (bcl / be_h1 - 1.0) * 100.0
    z_h1 = (bcl - be_h1) / np.maximum(1e-9, atr_h1)
    r4h = np.full(len(bcl), np.nan)
    r4h[8:] = (bcl[8:] / bcl[:-8] - 1.0) * 100.0
    oi_chg4 = pd.Series(boi).pct_change(4).to_numpy() * 100.0

    out: dict[int, dict[str, float]] = {}
    for i in range(len(bts)):
        out[int(bts[i])] = {
            "bh4": float(de_h4[i]) if np.isfinite(de_h4[i]) else np.nan,
            "bh1": float(de_h1[i]) if np.isfinite(de_h1[i]) else np.nan,
            "z1": float(z_h1[i]) if np.isfinite(z_h1[i]) else np.nan,
            "r4h": float(r4h[i]) if np.isfinite(r4h[i]) else np.nan,
            "oi_chg4": float(oi_chg4[i]) if np.isfinite(oi_chg4[i]) else np.nan,
        }

    # D1: market-aggregate spot vs perp delta (fixed asset set = spot_syms)
    parts_sd, parts_fd, parts_slq, parts_llq = [], [], [], []
    for s in spot_syms:
        d = pd.read_parquet(CG_DIR / f"{s}_m30.parquet", columns=["ts", "spot_delta_usd", "fut_delta_usd", "short_liq_usd", "long_liq_usd"])
        parts_sd.append(d[["ts", "spot_delta_usd"]])
        parts_fd.append(d[["ts", "fut_delta_usd"]])
        parts_slq.append(d[["ts", "short_liq_usd"]])
        parts_llq.append(d[["ts", "long_liq_usd"]])
    mkt = (pd.concat(parts_sd).groupby("ts")["spot_delta_usd"].sum().sort_index().rename("sd")
           .to_frame()
           .join(pd.concat(parts_fd).groupby("ts")["fut_delta_usd"].sum().rename("fd"))
           .join(pd.concat(parts_slq).groupby("ts")["short_liq_usd"].sum().rename("slq"))
           .join(pd.concat(parts_llq).groupby("ts")["long_liq_usd"].sum().rename("llq")))
    mkt["sd4"] = mkt["sd"].rolling(8, min_periods=8).sum()
    mkt["fd4"] = mkt["fd"].rolling(8, min_periods=8).sum()
    mkt["flow_div_4h"] = mkt["sd4"] - mkt["fd4"]
    mkt["imb1h"] = (mkt["slq"].rolling(2, min_periods=2).sum() - mkt["llq"].rolling(2, min_periods=2).sum()) / \
        np.maximum(1.0, mkt["slq"].rolling(2, min_periods=2).sum() + mkt["llq"].rolling(2, min_periods=2).sum())
    mkt["imb24h"] = (mkt["slq"].rolling(48, min_periods=48).sum() - mkt["llq"].rolling(48, min_periods=48).sum()) / \
        np.maximum(1.0, mkt["slq"].rolling(48, min_periods=48).sum() + mkt["llq"].rolling(48, min_periods=48).sum())
    for t, row in mkt.iterrows():
        if int(t) in out:
            out[int(t)].update({
                "flow_div_4h": float(row["flow_div_4h"]) if np.isfinite(row["flow_div_4h"]) else np.nan,
                "imb1h": float(row["imb1h"]) if np.isfinite(row["imb1h"]) else np.nan,
                "imb24h": float(row["imb24h"]) if np.isfinite(row["imb24h"]) else np.nan,
            })
    return out


def regime_state(r: dict[str, float]) -> dict[str, Any]:
    """Map raw regime values to detector states at one bar. All thresholds pre-registered."""
    def _f(key: str) -> float:
        v = r.get(key)
        return float(v) if v is not None else float("nan")

    # D2 OI x PRICE (sign only)
    oi_up = _f("oi_chg4"); pr = _f("r4h")
    if np.isfinite(oi_up) and np.isfinite(pr):
        d2 = ("OI_dn_P_up" if (oi_up <= 0 and pr > 0) else
              "OI_dn_P_dn" if (oi_up <= 0 and pr <= 0) else
              "OI_up_P_up" if (oi_up > 0 and pr > 0) else "OI_up_P_dn")
    else:
        d2 = "NA"
    # D3 cascade-active / exhaustion
    i1, i24 = _f("imb1h"), _f("imb24h")
    if np.isfinite(i1) and np.isfinite(i24):
        cascade_up = (i1 > 0.6) and (i24 > 0.35)     # short-squeeze still accelerating
        cascade_dn = (i1 < -0.6) and (i24 < -0.35)   # long-flush still accelerating
        d3 = "CASCADE_UP" if cascade_up else ("CASCADE_DN" if cascade_dn else "ARMED")
    else:
        d3 = "NA"
    # D1 flow divergence
    fdiv = _f("flow_div_4h")
    d1 = "NA"  # sign-only on flow_div (0 params beyond fixed 4h window)
    if np.isfinite(fdiv):
        d1 = "SPOT_LED" if fdiv > 0 else "PERP_LED"
    return {"d1": d1, "d2": d2, "d3": d3}


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def stats_line(label: str, df: pd.DataFrame, m_grid: list[int]) -> None:
    s = run_c6_portfolio(df, "rw", "xtw", max_open=6) if len(df) else df
    s = s.dropna(subset=["rw"]).sort_values("xtw").reset_index(drop=True)
    if len(s) < 5:
        print(f"  {label:34s} | n={len(s):3d} (sparse)")
        return
    r = s["rw"].to_numpy(float)
    gw = float(r[r > 0].sum()); gl = abs(float(r[r < 0].sum()))
    pf = gw / gl if gl > 1e-9 else 99.0
    cum = np.cumsum(r)
    dd = float((cum - np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]).min())
    r_is = float(s[s.ts_entry < TS_VAL]["rw"].sum())
    r_va = float(s[(s.ts_entry >= TS_VAL + PURGE) & (s.ts_entry < TS_OOS)]["rw"].sum())
    r_oo = float(s[s.ts_entry >= TS_OOS + PURGE]["rw"].sum())
    days = (s["ts_entry"].to_numpy(np.int64) // 86400)
    dvals = pd.Series(r).groupby(days).sum().to_numpy(float)
    dsrs = ", ".join(f"M{m}:{100 * deflated_sharpe(dvals, m_trials=m)[1]:.0f}%" for m in m_grid)
    sh_n = int((s.side == "short").sum()); lg_n = int((s.side == "long").sum())
    print(f"  {label:34s} | n={len(r):4d}({sh_n:3d}S/{lg_n:3d}L) WR={100 * (r > 0).mean():4.1f}% PF={pf:4.2f} "
          f"tot={cum[-1]:+6.1f}R DD={dd:5.1f}R | IS={r_is:+5.1f} VAL={r_va:+5.1f} OOS={r_oo:+5.1f} | DSR[{dsrs}]")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--m-honest", type=int, default=5000, help="honest DSR trials count for the headline column")
    args = ap.parse_args()
    m_grid = [45, 500, args.m_honest]

    bf5_syms = {Path(p).stem.replace("USDT", "") for p in glob.glob(str(BF5_DIR / "*.parquet"))}
    spot_syms = []
    for p in sorted(glob.glob(str(CG_DIR / "*_m30.parquet"))):
        s = Path(p).name.replace("_m30.parquet", "")
        if "spot_delta_usd" in pq.ParquetFile(p).schema.names:
            c = pd.read_parquet(p, columns=["spot_delta_usd"])["spot_delta_usd"]
            if len(c) >= 1000 and c.notna().mean() >= 0.85:
                spot_syms.append(s)
    ov19 = sorted(set(spot_syms) & bf5_syms)
    print(f"Assets: {len(spot_syms)} spot-enriched, {len(ov19)} with 5m klines (pools identical to ab_h1)")

    reg = build_regimes(spot_syms)

    # E1 thresholds: IS-quantile-matched z1 to H4(-5/+0.5) occupancy (price-only, no pool leakage)
    zs = np.array([reg[t]["z1"] for t in sorted(reg) if np.isfinite(reg[t].get("z1", np.nan)) and t < TS_VAL], float)
    hs = np.array([reg[t]["bh4"] for t in sorted(reg) if np.isfinite(reg[t].get("bh4", np.nan)) and t < TS_VAL], float)
    q_lo = float(np.quantile(zs, (hs <= -5.0).mean()))
    q_hi = float(np.quantile(zs, 1.0 - (hs > 0.5).mean()))
    print(f"E1 z1 thresholds (IS-quantile-matched to H4 -5%/+0.5%): lo={q_lo:.2f} hi={q_hi:+.2f}")

    sh_pool: list[dict[str, Any]] = []
    lg_pool: list[dict[str, Any]] = []
    e4_rows: list[dict[str, Any]] = []

    for sym in ov19:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "open", "high", "low", "close"]).sort_values("ts").drop_duplicates("ts")
        ts5 = b5["ts"].to_numpy(np.int64)
        op5, hi5, lo5, cl5 = [b5[k].to_numpy(float) for k in ("open", "high", "low", "close")]
        idx5 = {int(ts5[k]): k for k in range(len(ts5))}

        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        fd, sd, sqv = df["fut_delta_usd"].to_numpy(float), df["spot_delta_usd"].to_numpy(float), df["spot_qvol"].to_numpy(float)
        prem_c = df["prem_close_bp"].to_numpy(float)
        oi = df["oi_usd"].to_numpy(float) if "oi_usd" in df.columns else np.full(len(df), np.nan)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        rng = np.maximum(1e-12, hi - lo)
        upw = (hi - np.maximum(op, cl)) / rng
        e233_h4 = causal_tf_ema233(ts, cl, 14400)
        e233_h1 = causal_tf_ema233(ts, cl, 3600)
        fd4h = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(sd).rolling(8, min_periods=4).sum().to_numpy()
        fu_imb1 = np.where(qv > 0, fd / qv, np.nan)
        sp_imb1 = np.where(sqv > 0, sd / sqv, np.nan)
        oi_chg4 = pd.Series(oi).pct_change(4).to_numpy() * 100.0
        d_cl = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(d_cl > 0, d_cl, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(d_cl < 0, -d_cl, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))
        don_hi = pd.Series(hi).shift(1).rolling(DONCH).max().to_numpy()
        don_lo = pd.Series(lo).shift(1).rolling(DONCH).min().to_numpy()

        def _reg_at(t: int) -> dict[str, float]:
            return reg.get(int(t), {})

        skip_s = -1; skip_l = -1; skip_e4 = -1
        for i in range(300, len(df) - 16):
            # ---- SHORT pool (identical entry filters to ab_h1:186) ----
            if i >= skip_s and np.isfinite(sz[i]) and sz[i] > 1.75:
                conf = -1; hi_e = hi[i]
                for j in range(i + 1, min(len(df) - 4, i + 13)):
                    hi_e = max(hi_e, hi[j])
                    if cl[j] < lo[i]: conf = j; break
                if conf >= 0 and atr[conf] > 0:
                    ts_ent = int(ts[conf]) + 1800
                    k0 = idx5.get(ts_ent)
                    if k0 is not None and ts_ent < TS_DEC05 and k0 < len(ts5) - 10:
                        ep = float(op5[k0]); at = float(atr[conf])
                        if fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35:
                            d3 = max(3.0 * at, (hi_e + 0.25 * at) - ep)
                            rw, xtw, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", ep + d3, mode="USER_TRAIL")
                            rw20, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", ep + d3, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                            r = _reg_at(ts[conf]); st = regime_state(r)
                            ah4 = ((ep / e233_h4[conf] - 1.0) * 100.0) if (np.isfinite(e233_h4[conf]) and e233_h4[conf] > 0) else np.nan
                            ah1 = ((ep / e233_h1[conf] - 1.0) * 100.0) if (np.isfinite(e233_h1[conf]) and e233_h1[conf] > 0) else np.nan
                            sh_pool.append({"sym": sym, "side": "short", "ts_entry": ts_ent, "xtw": xtw, "rw": rw, "rw20": rw20,
                                            "bh4": r.get("bh4", np.nan), "bh1": r.get("bh1", np.nan), "z1": r.get("z1", np.nan),
                                            "ah4": ah4, "ah1": ah1,
                                            "d1": st["d1"], "d2": st["d2"], "d3": st["d3"]})
                    skip_s = conf + 2

            # ---- LONG pool (identical entry filters to ab_h1:207) ----
            if i >= skip_l and np.isfinite(lz[i]) and lz[i] > 1.75:
                conf = -1; lo_e = lo[i]
                for j in range(i + 1, min(len(df) - 4, i + 13)):
                    lo_e = min(lo_e, lo[j])
                    if cl[j] > hi[i]: conf = j; break
                if conf >= 0 and atr[conf] > 0:
                    ts_ent = int(ts[conf]) + 1800
                    k0 = idx5.get(ts_ent)
                    if k0 is not None and ts_ent < TS_DEC05 and k0 < len(ts5) - 10:
                        ep = float(op5[k0]); at = float(atr[conf])
                        if rsi[i] > 52.0 and np.isfinite(oi_chg4[i]) and oi_chg4[i] > 0.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i]:
                            d3 = max(3.0 * at, ep - (lo_e - 0.25 * at))
                            rw, xtw, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "long", ep - d3, mode="USER_TRAIL")
                            rw20, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "long", ep - d3, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                            r = _reg_at(ts[conf]); st = regime_state(r)
                            ah4 = ((ep / e233_h4[conf] - 1.0) * 100.0) if (np.isfinite(e233_h4[conf]) and e233_h4[conf] > 0) else np.nan
                            ah1 = ((ep / e233_h1[conf] - 1.0) * 100.0) if (np.isfinite(e233_h1[conf]) and e233_h1[conf] > 0) else np.nan
                            lg_pool.append({"sym": sym, "side": "long", "ts_entry": ts_ent, "xtw": xtw, "rw": rw, "rw20": rw20,
                                            "bh4": r.get("bh4", np.nan), "bh1": r.get("bh1", np.nan), "z1": r.get("z1", np.nan),
                                            "ah4": ah4, "ah1": ah1,
                                            "d1": st["d1"], "d2": st["d2"], "d3": st["d3"]})
                    skip_l = conf + 2

            # ---- E4: dead-zone Donchian continuation lane ----
            if i >= skip_e4 and i > DONCH and np.isfinite(atr[i]) and atr[i] > 0:
                r = _reg_at(ts[i])
                bh4 = r.get("bh4", np.nan)
                if np.isfinite(bh4) and -5.0 < bh4 <= 0.5:
                    brk_up = np.isfinite(don_hi[i]) and cl[i] > don_hi[i] and np.isfinite(oi_chg4[i]) and oi_chg4[i] > 0
                    brk_dn = np.isfinite(don_lo[i]) and cl[i] < don_lo[i] and np.isfinite(oi_chg4[i]) and oi_chg4[i] > 0
                    if brk_up or brk_dn:
                        ts_ent = int(ts[i]) + 1800
                        k0 = idx5.get(ts_ent)
                        if k0 is not None and ts_ent < TS_DEC05 and k0 < len(ts5) - 10:
                            ep = float(op5[k0]); at = float(atr[i])
                            side = "long" if brk_up else "short"
                            sl0 = ep - E4_SL_ATR * at if brk_up else ep + E4_SL_ATR * at
                            rw, xtw, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, side, sl0, mode="STRICT_2R")
                            sp = "IS" if ts_ent < TS_VAL else ("VAL" if ts_ent < TS_OOS else "OOS")
                            e4_rows.append({"sym": sym, "side": side, "ts_entry": ts_ent, "xtw": xtw, "rw": rw, "split": sp})
                            skip_e4 = i + 8  # 4h cooldown per asset on the breakout lane

    sp_ = pd.DataFrame(sh_pool); lp_ = pd.DataFrame(lg_pool)
    print(f"\nPools: short n={len(sp_)} long n={len(lp_)} (compare: ab_h1 baselines)")
    if not (len(sp_) and len(lp_)):
        print("[ABORT] empty pools -- enriched parquets + 5m klines must exist locally (gitignored).")
        return

    def _comb(sc, lc):
        return pd.concat([sp_[sc], lp_[lc]], ignore_index=True)

    print("\n=== BASELINES (must reproduce ab_h1 within the +6.9R placement tolerance) ===")
    stats_line("B0 H4_BOTH (-5/+0.5, A>+0.5)", _comb(sp_.bh4 <= -5.0, (lp_.bh4 > 0.5) & (lp_.ah4 > 0.5)), m_grid)
    stats_line("B1 H1_BTC(-5/+0.5) + H4_ASSET", _comb(sp_.bh1 <= -5.0, (lp_.bh4 > 0.5) & (lp_.ah4 > 0.5)), m_grid)

    print("\n=== E1: ADAPTIVE VOL-NORMALIZED z1 = (C-EMA233_H1)/ATR14_H1 (IS-matched thresholds) ===")
    stats_line(f"E1 z1({q_lo:.1f}/{q_hi:+.2f}) BTC-only", _comb(sp_.z1 <= q_lo, lp_.z1 > q_hi), m_grid)
    stats_line("E1b z1(-5.0/+0.5) raw sigma units", _comb(sp_.z1 <= -5.0, lp_.z1 > 0.5), m_grid)

    print("\n=== E2: OI x PRICE 4h REGIME (D2) as lane veto on baseline pools ===")
    stats_line("E2 SHORT OI_dn_P_up + base LONG", _comb(sp_.d2 == "OI_dn_P_up", (lp_.bh4 > 0.5) & (lp_.ah4 > 0.5)), m_grid)
    stats_line("E2 base SHORT + LONG OI_dn_P_dn", _comb(sp_.bh4 <= -5.0, (lp_.d2 == "OI_dn_P_dn") & (lp_.ah4 > 0.5)), m_grid)
    stats_line("E2 both lanes", _comb(sp_.d2 == "OI_dn_P_up", (lp_.d2 == "OI_dn_P_dn") & (lp_.ah4 > 0.5)), m_grid)
    print("  [D2 state occupancy on pools]:",
          " SHORT:", sp_.d2.value_counts().to_dict(), " LONG:", lp_.d2.value_counts().to_dict())

    print("\n=== E3: LIQ EXHAUSTION TIMING (D3): block entries while cascade accelerating ===")
    blocked_s = sp_[sp_.d3 == "CASCADE_UP"]; allowed_s = sp_[sp_.d3 != "CASCADE_UP"]
    blocked_l = lp_[lp_.d3 == "CASCADE_DN"]; allowed_l = lp_[lp_.d3 != "CASCADE_DN"]
    print(f"  SHORT blocked n={len(blocked_s)} avg={blocked_s.rw.mean() if len(blocked_s) else float('nan'):+.3f}R | "
          f"allowed n={len(allowed_s)} avg={allowed_s.rw.mean() if len(allowed_s) else float('nan'):+.3f}R  "
          f"(gate is GOOD only if blocked avg < allowed avg)")
    print(f"  LONG  blocked n={len(blocked_l)} avg={blocked_l.rw.mean() if len(blocked_l) else float('nan'):+.3f}R | "
          f"allowed n={len(allowed_l)} avg={allowed_l.rw.mean() if len(allowed_l) else float('nan'):+.3f}R")
    stats_line("E3 baseline minus cascade blocks",
               pd.concat([allowed_s[allowed_s.bh4 <= -5.0], allowed_l[(allowed_l.bh4 > 0.5) & (allowed_l.ah4 > 0.5)]], ignore_index=True), m_grid)

    print("\n=== D1 (informational): SPOT_LED vs PERP_LED flow divergence on baseline pools ===")
    print("  SHORT:", sp_.groupby("d1")["rw"].agg(["count", "mean"]).round(3).to_dict("index"))
    print("  LONG :", lp_.groupby("d1")["rw"].agg(["count", "mean"]).round(3).to_dict("index"))

    print("\n=== E4: DEAD-ZONE DONCHIAN-20 BREAKOUT LANE (OI_chg4>0, SL 1.5ATR, STRICT 2R) ===")
    e4 = pd.DataFrame(e4_rows)
    if len(e4):
        for split in ("IS", "VAL", "OOS"):
            s = e4[e4.split == split]
            if len(s):
                gw = s.rw[s.rw > 0].sum(); gl = abs(s.rw[s.rw < 0].sum())
                print(f"  {split:4s} n={len(s):4d} WR={100 * (s.rw > 0).mean():4.1f}% PF={gw / max(1e-9, gl):4.2f} tot={s.rw.sum():+6.1f}R")
        print(f"  FULL n={len(e4)} tot={e4.rw.sum():+.1f}R  -> FALSIFIED if PF<1.1 in any split or tot<0")

    print("\nFalsification summary (see module docstring): kill any detector that fails its criterion "
          "on IS *and* VAL; only survivors get an OOS claim, and DSR must be read at the honest M.")


if __name__ == "__main__":
    main()
