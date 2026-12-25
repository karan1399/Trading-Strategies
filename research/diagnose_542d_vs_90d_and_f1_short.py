"""Fast 2-part diagnostic:
  A) Why did WKND_LOWVOL_UP_L fail untouched 2021-2025? Test exact SHORT side (F1_VOL_DISINT_SHORT)
     with exact day-mean vs trade-mean consistency, per-year (2021..2026), and causal SL/TP/CHAND exits.
     Check if F1_VOL_DISINT_SHORT (Weekend AND Weekday) is a real, durable edge or 2021-22 bear-beta mirage.
  B) Why is Champion C C6_LIVE -6.08R over 542d (IS -44.2R / OOS +32.2R) vs +150.8R over recent 90d?
     Decompose 542d C6_LIVE by month, quarter, asset bucket, and BTC regime (and compare exact live params!).
"""
from __future__ import annotations

import glob
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
BF15_DIR = REPO / "historical_data" / "binance_footprint" / "15M"
LIQ_DIR = REPO / "historical_data" / "cryptohft_agg_liq"

EQ_TRADFI = {"NVDA", "GOOGL", "INTC", "MSTR", "QQQ", "TQQQ", "SPCX"}
CRYPTO_MAJ = {"BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "LTC", "BCH", "TRX"}
METALS = {"XAU", "XAG", "PAXG"}
ENERGY = {"CL", "BZ"}
TWINS = {"XAU": "GOLD", "PAXG": "GOLD", "CL": "OIL", "BZ": "OIL"}


def bucket_of(sym: str) -> str:
    if sym in METALS: return "GOLD_MET"
    if sym in ENERGY: return "OIL"
    if sym in EQ_TRADFI: return "EQUITY"
    if sym in CRYPTO_MAJ: return "CRYPTO_MAJ"
    return "CRYPTO_ALTS"


def compute_atr14(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray) -> np.ndarray:
    n = len(cl)
    tr = np.zeros(n)
    tr[0] = hi[0] - lo[0]
    tr[1:] = np.maximum(hi[1:] - lo[1:], np.maximum(np.abs(hi[1:] - cl[:-1]), np.abs(lo[1:] - cl[:-1])))
    atr = np.zeros(n)
    if n >= 14:
        atr[13] = tr[:14].mean()
        for i in range(14, n):
            atr[i] = (atr[i - 1] * 13.0 + tr[i]) / 14.0
    return atr


def compute_ema(vals: np.ndarray, span: int = 233) -> np.ndarray:
    a = 2.0 / (span + 1.0)
    out = np.empty_like(vals, dtype=float)
    out[0] = vals[0]
    for i in range(1, len(vals)):
        out[i] = a * vals[i] + (1.0 - a) * out[i - 1]
    return out


def fast_posmed_z(arr: np.ndarray, win: int = 288) -> np.ndarray:
    n = len(arr); out = np.full(n, np.nan)
    for i in np.flatnonzero(arr > 0):
        if i < win: continue
        h = arr[i - win:i]; p = h[h > 0]
        if len(p) < 10: continue
        med = float(np.median(p))
        if med <= 0: continue
        y = np.log1p(h / med)
        out[i] = (math.log1p(arr[i] / med) - float(np.mean(y))) / max(0.15, float(np.std(y)))
    return out


def load_30m(fp: Path) -> pd.DataFrame:
    df = pd.read_parquet(fp, columns=["ts", "o", "h", "l", "c", "v"]).sort_values("ts").drop_duplicates("ts")
    df["b30"] = (df["ts"].to_numpy(np.int64) // 1800) * 1800
    g = df.groupby("b30", as_index=False).agg(
        open=("o", "first"), high=("h", "max"), low=("l", "min"), close=("c", "last"),
        vol=("v", "sum"), cnt=("ts", "count")
    )
    g = g[g["cnt"] == 2].drop(columns=["cnt"]).rename(columns={"b30": "ts"}).reset_index(drop=True)
    g["qvol"] = g["vol"] * (g["high"] + g["low"] + g["close"]) / 3.0
    return g


def sim_short_atr(op, hi, lo, cl, atr, idx0, max_hold, sl_m, tp_r, rt_bp, slip_r, use_chand=False):
    ep = op[idx0]; a0 = atr[idx0 - 1]
    if not (np.isfinite(ep) and ep > 0 and np.isfinite(a0) and a0 > 0):
        return np.nan
    risk = sl_m * a0
    sl = ep + risk; tp = ep - tp_r * risk
    cost_r = (rt_bp / 10000.0) * ep / risk
    max_r = 0.0
    end = min(len(cl), idx0 + max_hold)
    for k in range(idx0, end):
        if hi[k] >= sl:
            return (ep - sl) / risk - cost_r - slip_r
        if lo[k] <= tp:
            return tp_r - cost_r
        br = (ep - lo[k]) / risk
        if br > max_r: max_r = br
        if use_chand and max_r >= 2.0 and atr[k] > 0:
            mlo = float(np.min(lo[max(idx0, k - 14):k + 1]))
            cand = min(ep - 0.35 * risk, mlo + 3.25 * atr[k])
            if cand < sl - 0.15 * risk:
                sl = cand
    return (ep - cl[end - 1]) / risk - cost_r


def part_a_short_fade() -> None:
    print("=== PART A: EXACT SHORT-FADE (F1_VOL_DISINT_SHORT: ret16>=2% & relV4<0.65) — 27 PERPS 2021-2026 ===")
    rows = []
    for fp in sorted(BF15_DIR.glob("*.parquet")):
        sym = fp.stem.replace("USDT", "")
        df = load_30m(fp)
        if len(df) < 50000:
            continue
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[c].to_numpy(float) for c in ("open", "high", "low", "close", "qvol")]
        atr = compute_atr14(hi, lo, cl)
        sq = pd.Series(qv); sc = pd.Series(cl)
        rel_v4 = sq.rolling(4).sum().to_numpy() / np.maximum(1e-9, 4.0 * sq.rolling(96, min_periods=48).median().shift(1).to_numpy())
        ret16 = (sc / sc.shift(16) - 1.0).to_numpy() * 100.0
        dt = pd.to_datetime(ts, unit="s", utc=True)
        dow = dt.dayofweek.to_numpy()
        is_wknd = (dow == 5) | (dow == 6)
        years = dt.year.to_numpy()

        # Also check strict non-overlap cooldown = 12b (6h) to avoid burst double-count
        last_w = last_d = -99
        for i in range(120, len(df) - 97):
            if not (np.isfinite(ret16[i]) and np.isfinite(rel_v4[i]) and ret16[i] >= 2.0 and rel_v4[i] < 0.65):
                continue
            tag = "WKND_S" if is_wknd[i] else "WKDY_S"
            if is_wknd[i]:
                if i - last_w < 12: continue
                last_w = i
            else:
                if i - last_d < 12: continue
                last_d = i
            s12 = -(cl[i + 25] / max(1e-12, op[i + 1]) - 1.0) * 10000.0 - 10.0
            s24 = -(cl[i + 49] / max(1e-12, op[i + 1]) - 1.0) * 10000.0 - 10.0
            r_t3 = sim_short_atr(op, hi, lo, cl, atr, i + 1, 48, 2.0, 3.0, 10.0, 0.10, False)
            r_ch = sim_short_atr(op, hi, lo, cl, atr, i + 1, 96, 2.0, 6.0, 10.0, 0.10, True)
            r_ch20 = sim_short_atr(op, hi, lo, cl, atr, i + 1, 96, 2.0, 6.0, 20.0, 0.10, True)
            rows.append((tag, sym, int(ts[i] // 86400), int(years[i]), s12, s24, r_t3, r_ch, r_ch20))

    rdf = pd.DataFrame(rows, columns=["tag", "sym", "day", "year", "s12", "s24", "r_t3", "r_ch", "r_ch20"])
    for tag in ["WKND_S", "WKDY_S"]:
        print(f"\n  [{tag}] (6h cooldown, day-equal-weighted mean vs trade mean):")
        sub = rdf[rdf["tag"] == tag]
        for lbl, s in [("ALL_21_26", sub), ("2021_2024", sub[sub["year"] <= 2024]), ("2025_2026", sub[sub["year"] >= 2025])]:
            dgrp = s.groupby("day")[["s12", "s24", "r_ch"]].mean()
            m_d24 = float(dgrp["s24"].mean())
            se_d24 = float(dgrp["s24"].std(ddof=1) / math.sqrt(len(dgrp)))
            m_dch = float(dgrp["r_ch"].mean())
            se_dch = float(dgrp["r_ch"].std(ddof=1) / math.sqrt(len(dgrp)))
            rng = np.random.default_rng(42)
            bv = dgrp["r_ch"].to_numpy(float)
            bs = bv[rng.integers(0, len(bv), size=(2000, len(bv)))].mean(axis=1)
            lo, hi = np.percentile(bs, [2.5, 97.5])
            print(f"    {lbl:10s} | n={len(s):5d} d={len(dgrp):4d} | trd24={s['s24'].mean():+5.1f}bp day24={m_d24:+5.1f}bp(t={m_d24/se_d24:+4.2f}) | trdCH={s['r_ch'].mean():+.3f}R dayCH={m_dch:+.3f}R(t={m_dch/se_dch:+4.2f}, CI=[{lo:+.3f},{hi:+.3f}]) | CH20={s['r_ch20'].mean():+.3f}R")
        for yr in sorted(sub["year"].unique()):
            sy = sub[sub["year"] == yr]
            dgrp = sy.groupby("day")[["s24", "r_ch"]].mean()
            print(f"      {yr}: n={len(sy):4d} d={len(dgrp):3d} | trd24={sy['s24'].mean():+6.1f}bp day24={dgrp['s24'].mean():+6.1f}bp | trdCH={sy['r_ch'].mean():+.3f}R dayCH={dgrp['r_ch'].mean():+.3f}R (WR={100*(sy['r_ch']>0).mean():4.1f}%)")


def part_b_542d_champion_c_decomp() -> None:
    print("\n=== PART B: CHAMPION C 542d C6_LIVE DECOMPOSITION (MONTHLY / BUCKET / REALITY CHECK) ===")
    bdf = pd.read_parquet(LIQ_DIR / "BTC_m30.parquet").sort_values("ts").reset_index(drop=True)
    bc = bdf["close"].to_numpy(float); bts = bdf["ts"].to_numpy(np.int64)
    btc_r30 = {int(bts[i]): (bc[i] / bc[i - 1] - 1.0) * 100.0 for i in range(1, len(bc)) if bc[i - 1] > 0}
    bars = {}; sigs = []
    for fp in sorted(glob.glob(str(LIQ_DIR / "*_m30.parquet"))):
        sym = Path(fp).name.replace("_m30.parquet", "")
        df = pd.read_parquet(fp).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if len(df) < 400: continue
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv, slq = [df[c].to_numpy(float) for c in ("open", "high", "low", "close", "qvol", "short_liq_usd")]
        fbp = df["fund_bp"].to_numpy(float) if "fund_bp" in df.columns else np.full(len(df), np.nan)
        atr = compute_atr14(hi, lo, cl)
        h4_idx = ts // 14400
        h4_df = pd.DataFrame({"hb": h4_idx, "cl": cl}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
        ema_map = dict(zip(h4_df["hb"].to_numpy(np.int64), compute_ema(h4_df["cl"].to_numpy(float), 233)))
        e233 = np.array([ema_map.get(int(b) - 1, np.nan) for b in h4_idx], dtype=float)
        sq = pd.Series(qv)
        vol_z = (qv - sq.rolling(48, min_periods=24).mean().shift(1).to_numpy()) / np.maximum(1e-9, sq.rolling(48, min_periods=24).std().shift(1).to_numpy())
        day = ts // 86400; tp = (hi + lo + cl) / 3.0
        vwap = np.full(len(df), np.nan); vsd = np.full(len(df), np.nan)
        cv = cpv = cp2 = 0.0; cur_d = -1
        for i in range(len(df)):
            if day[i] != cur_d: cur_d = int(day[i]); cv = cpv = cp2 = 0.0
            v = qv[i] if np.isfinite(qv[i]) and qv[i] > 0 else 0.0
            cv += v; cpv += tp[i] * v; cp2 += tp[i] * tp[i] * v
            if cv > 0: m = cpv / cv; vwap[i] = m; vsd[i] = math.sqrt(max(0.0, cp2 / cv - m * m))
        sz = fast_posmed_z(slq, 288)
        bars[sym] = (ts, hi, lo, cl, atr)
        ttl = 6 if sym in EQ_TRADFI else 12
        i = 288
        while i < len(df) - 3:
            if not (np.isfinite(sz[i]) and sz[i] > 1.75): i += 1; continue
            if not (np.isfinite(e233[i]) and cl[i] < e233[i] * 0.995): i += 1; continue
            if not (np.isfinite(vol_z[i]) and vol_z[i] >= 1.5): i += 1; continue
            if np.isfinite(fbp[i]) and fbp[i] < 0.0: i += 1; continue
            if not (np.isfinite(vwap[i]) and hi[i] >= vwap[i] + 1.1 * vsd[i]): i += 1; continue
            spk_lo = lo[i]; spk_hi = hi[i]; conf = -1
            for j in range(i + 1, min(len(df) - 2, i + 1 + ttl)):
                if cl[j] < spk_lo: conf = j; break
            if conf < 0: i += 1; continue
            ep = op[conf + 1]
            if not (np.isfinite(ep) and ep > 0 and atr[conf] > 0): i = conf + 1; continue
            if btc_r30.get(int(ts[conf]), 0.0) > 0.8: i = conf + 1; continue
            r_raw = spk_hi - ep
            if r_raw <= 0: i = conf + 1; continue
            risk = max(2.0 * atr[conf], min(4.5 * atr[conf], r_raw))
            if (cl[conf] - lo[conf]) / max(1e-12, hi[conf] - lo[conf]) <= 0.18: i = conf + 1; continue
            sigs.append({"sym": sym, "bucket": bucket_of(sym), "twin": TWINS.get(sym, sym), "ts": int(ts[conf + 1]),
                         "idx": conf + 1, "ep": float(ep), "sl0": float(ep + risk), "risk": float(risk),
                         "tp": float(ep - 6.0 * risk), "sz": float(sz[i]), "has_fbp": bool(np.isfinite(fbp[i]))})
            i = conf + 2

    sigs.sort(key=lambda x: (x["ts"], -x["sz"]))
    open_pos = []; trades = []
    for s in sigs:
        open_pos = [p for p in open_pos if p[0] > s["ts"]]
        if any(p[1] == s["twin"] for p in open_pos) or len(open_pos) >= 6: continue
        ts, hi, lo, cl, atr = bars[s["sym"]]
        ep, risk, tp, sl = s["ep"], s["risk"], s["tp"], s["sl0"]
        cost_r = (10.0 / 10000.0) * ep / risk; max_r = 0.0; xts = int(ts[min(len(cl) - 1, s["idx"] + 239)])
        r = (ep - cl[min(len(cl) - 1, s["idx"] + 239)]) / risk - cost_r
        for k in range(s["idx"], min(len(cl), s["idx"] + 240)):
            if hi[k] >= sl: r = (ep - sl) / risk - cost_r - 0.10; xts = int(ts[k]); break
            if lo[k] <= tp: r = 6.0 - cost_r; xts = int(ts[k]); break
            br = (ep - lo[k]) / risk
            if br > max_r: max_r = br
            for trig, lock in ((1.75, 0.05), (1.50, -0.50)):
                if max_r >= trig and ep - lock * risk < sl: sl = ep - lock * risk
            if max_r >= 2.0 and atr[k] > 0:
                cand = min(ep - 0.35 * risk, float(np.min(lo[max(s["idx"], k - 14):k + 1])) + 3.25 * atr[k])
                if cand < sl - 0.15 * risk: sl = cand
        open_pos.append((xts, s["twin"]))
        ym = pd.to_datetime(s["ts"], unit="s", utc=True).strftime("%Y-%m")
        trades.append({**s, "r": r, "ym": ym})

    tdf = pd.DataFrame(trades)
    print(f"  Total C6_LIVE trades={len(tdf)}, totR={tdf['r'].sum():+.2f}R, has_fbp={tdf['has_fbp'].sum()}/{len(tdf)}")
    print("\n  --- By Month ---")
    for ym, g in tdf.groupby("ym"):
        print(f"    {ym}: n={len(g):3d} WR={100*(g['r']>0).mean():4.1f}% totR={g['r'].sum():+6.2f}R avgR={g['r'].mean():+.3f}R")
    print("\n  --- By Bucket ---")
    for b, g in tdf.groupby("bucket"):
        print(f"    {b:12s}: n={len(g):3d} WR={100*(g['r']>0).mean():4.1f}% totR={g['r'].sum():+6.2f}R avgR={g['r'].mean():+.3f}R")
    print("\n  --- By Pure Z Threshold (all raw C6 trades) ---")
    for zmin in [1.75, 2.0, 2.5, 3.0]:
        g = tdf[tdf["sz"] >= zmin]
        print(f"    sz>={zmin:4.2f}: n={len(g):4d} WR={100*(g['r']>0).mean():4.1f}% totR={g['r'].sum():+6.2f}R avgR={g['r'].mean():+.3f}R")
    print("\n  --- Recent 90d (>=2026-09-14) ---")
    t90 = tdf[tdf["ts"] >= int(pd.Timestamp("2026-09-14T00:00:00Z").timestamp())]
    print(f"    n={len(t90)} WR={100*(t90['r']>0).mean():4.1f}% totR={t90['r'].sum():+6.2f}R avgR={t90['r'].mean():+.3f}R")
    print("\n  --- Note: Also check MISSING fbp (fail-open) vs PRESENT fbp ---")
    for k, g in tdf.groupby("has_fbp"):
        print(f"    has_fbp={k}: n={len(g):4d} WR={100*(g['r']>0).mean():4.1f}% totR={g['r'].sum():+6.2f}R avgR={g['r'].mean():+.3f}R")


if __name__ == "__main__":
    part_a_short_fade()
    part_b_542d_champion_c_decomp()
