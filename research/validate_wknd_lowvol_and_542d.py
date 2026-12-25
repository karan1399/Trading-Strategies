"""Strict untouched 4.5Y holdout (2021-01..2025-06) + 542d aligned (sym, ts) ablation.

Validates:
  1. WKND_LOWVOL_UP_LONG (ret_16b >= +2.0% & relV4 < 0.65, Sat/Sun UTC)
     - Untouched holdout: binance_footprint/15M resampled to 30m (26 crypto perps, 2021-01..2025-06)
     - Controls: WEEKDAY_LOWVOL_UP, WKND_HIVOL_UP (momentum control), WKND_ALL (beta control),
                 WKND_LOWVOL_FLAT (low-vol control), US_HOLIDAY_LOWVOL_UP
     - Causal exits: Fixed horizon (4h/12h/24h) + Structural SL/TP/Chandelier (10bp & 20bp RT + 0.10R slip)
     - Yearly stability (2021..2026), asset breadth, BTC EMA233 regime, 2000x date-clustered bootstrap CI95.
  2. Full 542d cryptohft_agg_liq (48 assets) Champion C strictly aligned ablations:
     - PRE_125_m50 vs LIVE (exact (sym, ts)-aligned paired bootstrap + daily portfolio bootstrap)
     - C6 + ALTS<=4 vs C6 (daily portfolio paired bootstrap)
     - WKND_LOWVOL_UP veto on Champion C SHORTs (blocked subset stats + daily portfolio paired bootstrap)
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

HOLDOUT_END_TS = int(pd.Timestamp("2025-07-01T00:00:00Z").timestamp())
SPLIT_542_TS = int(pd.Timestamp("2026-06-01T00:00:00Z").timestamp())
PURGE_SEC = 24 * 1800  # 12h purge

EQ_TRADFI = {"NVDA", "GOOGL", "INTC", "MSTR", "QQQ", "TQQQ", "SPCX"}
CRYPTO_MAJ = {"BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "LTC", "BCH", "TRX"}
METALS = {"XAU", "XAG", "PAXG"}
ENERGY = {"CL", "BZ"}
TWINS = {"XAU": "GOLD", "PAXG": "GOLD", "CL": "OIL", "BZ": "OIL"}
MEME_EX = {"RIVER", "BEAT"}


def bucket_of(sym: str) -> str:
    if sym in METALS:
        return "GOLD_MET"
    if sym in ENERGY:
        return "OIL"
    if sym in EQ_TRADFI:
        return "EQUITY"
    if sym in CRYPTO_MAJ:
        return "CRYPTO_MAJ"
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
    n = len(arr)
    out = np.full(n, np.nan)
    pos_idx = np.flatnonzero(arr > 0)
    for i in pos_idx:
        if i < win:
            continue
        h = arr[i - win:i]
        p = h[h > 0]
        if len(p) < 10:
            continue
        med = float(np.median(p))
        if med <= 0:
            continue
        y = np.log1p(h / med)
        sd = max(0.15, float(np.std(y)))
        out[i] = (math.log1p(arr[i] / med) - float(np.mean(y))) / sd
    return out


def clustered_summary(df: pd.DataFrame, col: str, cluster_col: str = "day") -> dict[str, float]:
    if len(df) == 0:
        return {"n": 0, "nc": 0, "mean": 0.0, "med": 0.0, "wr": 0.0, "t": 0.0, "ci_lo": 0.0, "ci_hi": 0.0}
    vals = df[col].to_numpy(float)
    grp = df.groupby(cluster_col)[col].mean().to_numpy(float)
    m = float(np.mean(grp))
    se = float(np.std(grp, ddof=1) / math.sqrt(len(grp))) if len(grp) > 1 else 0.0
    t = m / se if se > 0 else 0.0
    # 2000x cluster bootstrap on mean of daily cluster means
    rng = np.random.default_rng(42)
    if len(grp) >= 5:
        idx = rng.integers(0, len(grp), size=(2000, len(grp)))
        bmeans = grp[idx].mean(axis=1)
        ci_lo, ci_hi = float(np.percentile(bmeans, 2.5)), float(np.percentile(bmeans, 97.5))
    else:
        ci_lo, ci_hi = np.nan, np.nan
    return {
        "n": int(len(vals)),
        "nc": int(len(grp)),
        "mean": float(np.mean(vals)),
        "med": float(np.median(vals)),
        "wr": 100.0 * float(np.mean(vals > 0)),
        "t": t,
        "ci_lo": ci_lo,
        "ci_hi": ci_hi,
    }


def load_30m_from_15m(fp: Path) -> pd.DataFrame:
    df = pd.read_parquet(fp, columns=["ts", "o", "h", "l", "c", "v"]).sort_values("ts").drop_duplicates("ts")
    df["b30"] = (df["ts"].to_numpy(np.int64) // 1800) * 1800
    g = df.groupby("b30", as_index=False).agg(
        open=("o", "first"),
        high=("h", "max"),
        low=("l", "min"),
        close=("c", "last"),
        vol=("v", "sum"),
        cnt=("ts", "count"),
    )
    g = g[g["cnt"] == 2].drop(columns=["cnt"]).rename(columns={"b30": "ts"}).reset_index(drop=True)
    # Approximate quote volume = vol * typical price (causal within bar)
    g["qvol"] = g["vol"] * (g["high"] + g["low"] + g["close"]) / 3.0
    return g


def is_us_holiday_arr(ts_arr: np.ndarray) -> np.ndarray:
    dt = pd.to_datetime(ts_arr, unit="s", utc=True)
    m = dt.month.to_numpy()
    d = dt.day.to_numpy()
    wd = dt.dayofweek.to_numpy()
    # Christmas window (Dec 24-26), New Year (Dec 31-Jan 2), July 4 (Jul 3-5), Thanksgiving (4th Thu Nov + Fri)
    xmas = (m == 12) & (d >= 24) & (d <= 26)
    ny = ((m == 12) & (d == 31)) | ((m == 1) & (d <= 2))
    jul4 = (m == 7) & (d >= 3) & (d <= 5)
    tg = (m == 11) & (d >= 22) & (d <= 29) & ((wd == 3) | (wd == 4))
    return xmas | ny | jul4 | tg


def sim_long_exit(
    op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, atr: np.ndarray,
    idx0: int, max_hold: int, sl_atr_mult: float, tp_r: float, rt_bp: float, slip_r: float,
    use_chand: bool = False,
) -> float:
    ep = op[idx0]
    a0 = atr[idx0 - 1]
    if not (np.isfinite(ep) and ep > 0 and np.isfinite(a0) and a0 > 0):
        return np.nan
    risk = sl_atr_mult * a0
    sl = ep - risk
    tp = ep + tp_r * risk
    cost_r = (rt_bp / 10000.0) * ep / risk
    max_r = 0.0
    end = min(len(cl), idx0 + max_hold)
    for k in range(idx0, end):
        # Conservative SL first intrabar
        if lo[k] <= sl:
            return (sl - ep) / risk - cost_r - slip_r
        if hi[k] >= tp:
            return tp_r - cost_r
        br = (hi[k] - ep) / risk
        if br > max_r:
            max_r = br
        if use_chand and max_r >= 2.0 and atr[k] > 0:
            max_hi = float(np.max(hi[max(idx0, k - 14):k + 1]))
            cand = max(ep + 0.35 * risk, max_hi - 3.25 * atr[k])
            if cand > sl + 0.15 * risk:
                sl = cand
    return (cl[end - 1] - ep) / risk - cost_r


def part1_untouched_6y_holdout() -> None:
    print("=" * 108)
    print("PART 1: UNTOUCHED 4.5Y HOLDOUT (2021-01-01..2025-06-30) + DISCOVERY (2025-07-01..2026-12-04)")
    print("Source: historical_data/binance_footprint/15M resampled to 30m (26 full-history crypto perps)")
    print("=" * 108)

    files = sorted(BF15_DIR.glob("*.parquet"))
    rows: list[dict[str, Any]] = []
    base_wknd: list[tuple[int, float, float, float]] = []
    base_wkdy: list[tuple[int, float, float, float]] = []
    full_syms = 0

    for fp in files:
        sym = fp.stem.replace("USDT", "")
        df = load_30m_from_15m(fp)
        if len(df) < 50000:  # exclude 2026-only TradFi metals/oil
            continue
        full_syms += 1
        ts = df["ts"].to_numpy(np.int64)
        op = df["open"].to_numpy(float)
        hi = df["high"].to_numpy(float)
        lo = df["low"].to_numpy(float)
        cl = df["close"].to_numpy(float)
        qv = df["qvol"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)

        # Causal 4H EMA233 (strictly previous closed 4H bar)
        h4_idx = ts // 14400
        h4_df = pd.DataFrame({"hb": h4_idx, "cl": cl}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
        ema_map = dict(zip(h4_df["hb"].to_numpy(np.int64), compute_ema(h4_df["cl"].to_numpy(float), 233)))
        e233 = np.array([ema_map.get(int(b) - 1, np.nan) for b in h4_idx], dtype=float)

        s_qv = pd.Series(qv)
        s_cl = pd.Series(cl)
        qv4 = s_qv.rolling(4).sum().to_numpy()
        qv_med96 = s_qv.rolling(96, min_periods=48).median().shift(1).to_numpy()
        rel_v4 = qv4 / np.maximum(1e-9, 4.0 * qv_med96)
        ret16 = (s_cl / s_cl.shift(16) - 1.0).to_numpy() * 100.0

        dt = pd.to_datetime(ts, unit="s", utc=True)
        dow = dt.dayofweek.to_numpy()
        is_wknd = (dow == 5) | (dow == 6)
        is_hol = is_us_holiday_arr(ts)
        years = dt.year.to_numpy()
        months = dt.month.to_numpy()
        days = (ts // 86400).astype(np.int64)

        n = len(df)
        f4 = np.full(n, np.nan); f12 = np.full(n, np.nan); f24 = np.full(n, np.nan)
        f4[:-9] = (cl[9:] / np.maximum(1e-12, op[1:-8]) - 1.0) * 10000.0
        f12[:-25] = (cl[25:] / np.maximum(1e-12, op[1:-24]) - 1.0) * 10000.0
        f24[:-49] = (cl[49:] / np.maximum(1e-12, op[1:-48]) - 1.0) * 10000.0

        # Sample unconditional baseline every 8 bars (4h non-overlap) for fast beta check
        for i in range(120, n - 50, 8):
            if np.isfinite(f4[i]) and np.isfinite(f12[i]) and np.isfinite(f24[i]):
                if is_wknd[i]:
                    base_wknd.append((int(ts[i]), float(f4[i]) - 10.0, float(f12[i]) - 10.0, float(f24[i]) - 10.0))
                else:
                    base_wkdy.append((int(ts[i]), float(f4[i]) - 10.0, float(f12[i]) - 10.0, float(f24[i]) - 10.0))

        # Non-overlapping cooldown = 4 bars (2h) per tag per asset
        last_fire: dict[str, int] = {}

        def record(tag: str, i: int) -> None:
            if i - last_fire.get(tag, -99) < 4:
                return
            if not (np.isfinite(f4[i]) and np.isfinite(f12[i]) and np.isfinite(f24[i])):
                return
            last_fire[tag] = i
            r_tp4_10 = sim_long_exit(op, hi, lo, cl, atr, i + 1, 48, 2.0, 4.0, 10.0, 0.10, False)
            r_tp4_20 = sim_long_exit(op, hi, lo, cl, atr, i + 1, 48, 2.0, 4.0, 20.0, 0.10, False)
            r_ch_10 = sim_long_exit(op, hi, lo, cl, atr, i + 1, 96, 2.0, 6.0, 10.0, 0.10, True)
            r_ch_20 = sim_long_exit(op, hi, lo, cl, atr, i + 1, 96, 2.0, 6.0, 20.0, 0.10, True)
            rows.append({
                "tag": tag, "sym": sym, "ts": int(ts[i]), "day": int(days[i]),
                "year": int(years[i]), "month": int(months[i]),
                "above_e233": int(np.isfinite(e233[i]) and cl[i] > e233[i]),
                "r4_10": float(f4[i]) - 10.0, "r12_10": float(f12[i]) - 10.0, "r24_10": float(f24[i]) - 10.0,
                "r12_20": float(f12[i]) - 20.0, "r24_20": float(f24[i]) - 20.0,
                "r_tp4_10": r_tp4_10, "r_tp4_20": r_tp4_20,
                "r_ch_10": r_ch_10, "r_ch_20": r_ch_20,
                "ret16": float(ret16[i]), "rel_v4": float(rel_v4[i]),
            })

        for i in range(120, n - 97):
            if not (np.isfinite(ret16[i]) and np.isfinite(rel_v4[i])):
                continue
            up2 = ret16[i] >= 2.0
            dn2 = ret16[i] <= -2.0
            lv = rel_v4[i] < 0.65
            hv = rel_v4[i] >= 1.50
            if up2 and lv:
                if is_wknd[i]:
                    record("WKND_LOWVOL_UP_L", i)
                else:
                    record("WKDY_LOWVOL_UP_L", i)
                if is_hol[i]:
                    record("HOL_LOWVOL_UP_L", i)
            elif up2 and hv and is_wknd[i]:
                record("WKND_HIVOL_UP_L", i)
            elif dn2 and lv and is_wknd[i]:
                record("WKND_LOWVOL_DN_L", i)
            elif abs(ret16[i]) < 0.5 and lv and is_wknd[i]:
                record("WKND_LOWVOL_FLAT_L", i)

    print(f"Loaded {full_syms} full-history crypto perps; total signal rows={len(rows)}")
    df_all = pd.DataFrame(rows)
    bw = pd.DataFrame(base_wknd, columns=["ts", "r4", "r12", "r24"])
    bd = pd.DataFrame(base_wkdy, columns=["ts", "r4", "r12", "r24"])
    bw["day"] = bw["ts"] // 86400
    bd["day"] = bd["ts"] // 86400

    print("\n--- Unconditional Beta Baselines (net 10bp RT, 4h-spaced sampling) ---")
    for lbl, bdf in [("WKND_ALL", bw), ("WKDY_ALL", bd)]:
        for sp_lbl, sub in [("UNTOUCHED_21_25", bdf[bdf["ts"] < HOLDOUT_END_TS]), ("DISC_25_26", bdf[bdf["ts"] >= HOLDOUT_END_TS])]:
            s12 = clustered_summary(sub, "r12")
            s24 = clustered_summary(sub, "r24")
            print(f"  {lbl:10s} | {sp_lbl:15s} | n={s12['n']:6d} d={s12['nc']:4d} | 12h={s12['mean']:+6.1f}bp (t={s12['t']:+5.2f}) | 24h={s24['mean']:+6.1f}bp (t={s24['t']:+5.2f})")

    print("\n--- Signal vs Control Markouts (net 10bp RT, day-clustered t-stat & 2000x CI95 on 24h) ---")
    print(f"{'Tag':20s} | {'Split':15s} | {'N':>6s} {'Days':>4s} | {'4h bp':>6s} {'t4':>5s} | {'12h bp':>6s} {'t12':>5s} | {'24h bp':>6s} {'t24':>5s} {'CI95_24h':>17s} | {'WR24%':>5s}")
    print("-" * 120)
    tags = ["WKND_LOWVOL_UP_L", "WKDY_LOWVOL_UP_L", "WKND_HIVOL_UP_L", "WKND_LOWVOL_DN_L", "WKND_LOWVOL_FLAT_L", "HOL_LOWVOL_UP_L"]
    for tag in tags:
        sub_t = df_all[df_all["tag"] == tag]
        for sp_lbl, sub in [("UNTOUCHED_21_25", sub_t[sub_t["ts"] < HOLDOUT_END_TS]), ("DISC_25_26", sub_t[sub_t["ts"] >= HOLDOUT_END_TS])]:
            s4 = clustered_summary(sub, "r4_10")
            s12 = clustered_summary(sub, "r12_10")
            s24 = clustered_summary(sub, "r24_10")
            ci = f"[{s24['ci_lo']:+6.1f},{s24['ci_hi']:+6.1f}]" if np.isfinite(s24["ci_lo"]) else "[nan]"
            print(f"{tag:20s} | {sp_lbl:15s} | {s12['n']:6d} {s12['nc']:4d} | {s4['mean']:+6.1f} {s4['t']:+5.2f} | {s12['mean']:+6.1f} {s12['t']:+5.2f} | {s24['mean']:+6.1f} {s24['t']:+5.2f} {ci:>17s} | {s24['wr']:5.1f}")

    # Same-tag 20bp RT stress + ex-Dec check + SL/TP/Chandelier R-multiples for WKND_LOWVOL_UP_L
    wk = df_all[df_all["tag"] == "WKND_LOWVOL_UP_L"].copy()
    print("\n--- WKND_LOWVOL_UP_L Deep Diagnostics (Untouched 2021-2025 vs 2025-2026) ---")
    for lbl, sub in [
        ("UNTOUCHED_ALL", wk[wk["ts"] < HOLDOUT_END_TS]),
        ("UNTOUCHED_EX_DEC", wk[(wk["ts"] < HOLDOUT_END_TS) & (wk["month"] != 12)]),
        ("UNTOUCHED_>E233", wk[(wk["ts"] < HOLDOUT_END_TS) & (wk["above_e233"] == 1)]),
        ("UNTOUCHED_<E233", wk[(wk["ts"] < HOLDOUT_END_TS) & (wk["above_e233"] == 0)]),
        ("DISC_ALL", wk[wk["ts"] >= HOLDOUT_END_TS]),
        ("DISC_EX_DEC", wk[(wk["ts"] >= HOLDOUT_END_TS) & (wk["month"] != 12)]),
    ]:
        s12_20 = clustered_summary(sub, "r12_20")
        s24_20 = clustered_summary(sub, "r24_20")
        s_tp4_10 = clustered_summary(sub.dropna(subset=["r_tp4_10"]), "r_tp4_10")
        s_tp4_20 = clustered_summary(sub.dropna(subset=["r_tp4_20"]), "r_tp4_20")
        s_ch_10 = clustered_summary(sub.dropna(subset=["r_ch_10"]), "r_ch_10")
        s_ch_20 = clustered_summary(sub.dropna(subset=["r_ch_20"]), "r_ch_20")
        print(f"  {lbl:17s} | n={s24_20['n']:5d} d={s24_20['nc']:3d} | 12h@20={s12_20['mean']:+5.1f}bp(t={s12_20['t']:+4.2f}) 24h@20={s24_20['mean']:+5.1f}bp(t={s24_20['t']:+4.2f}) | TP4@10={s_tp4_10['mean']:+.3f}R[{s_tp4_10['ci_lo']:+.3f},{s_tp4_10['ci_hi']:+.3f}] TP4@20={s_tp4_20['mean']:+.3f}R | CH@10={s_ch_10['mean']:+.3f}R CH@20={s_ch_20['mean']:+.3f}R")

    print("\n--- WKND_LOWVOL_UP_L Year-by-Year (net 10bp RT & CH@10bp+0.1R) ---")
    for yr in sorted(wk["year"].unique()):
        sub = wk[wk["year"] == yr]
        s12 = clustered_summary(sub, "r12_10")
        s24 = clustered_summary(sub, "r24_10")
        sch = clustered_summary(sub.dropna(subset=["r_ch_10"]), "r_ch_10")
        print(f"  {yr}: n={s12['n']:4d} d={s12['nc']:3d} | 12h={s12['mean']:+6.1f}bp (med={s12['med']:+5.1f}, t={s12['t']:+5.2f}) | 24h={s24['mean']:+6.1f}bp (t={s24['t']:+5.2f}) | CH@10={sch['mean']:+.3f}R (WR={sch['wr']:4.1f}%)")

    # Asset breadth on untouched 2021-2025
    u = wk[wk["ts"] < HOLDOUT_END_TS]
    by_s = u.groupby("sym").agg(n=("r24_10", "size"), m12=("r12_10", "mean"), m24=("r24_10", "mean"), ch10=("r_ch_10", "mean"))
    print(f"\n--- WKND_LOWVOL_UP_L Untouched 2021-2025 Asset Breadth ({len(by_s)} assets) ---")
    print(f"  pos_12h={(by_s['m12']>0).sum()}/{len(by_s)} | pos_24h={(by_s['m24']>0).sum()}/{len(by_s)} | pos_CH10={(by_s['ch10']>0).sum()}/{len(by_s)} | min/med/max 24h={by_s['m24'].min():+.1f}/{by_s['m24'].median():+.1f}/{by_s['m24'].max():+.1f}bp")


def part2_542d_aligned_ablation() -> None:
    print("\n" + "=" * 108)
    print("PART 2: FULL 542d cryptohft_agg_liq (48 ASSETS) — STRICT (sym, ts)-ALIGNED PAIRED BOOTSTRAP")
    print("=" * 108)

    # First verify WKND_LOWVOL_UP_L on full 48-asset 542d archive with real SL/TP/Chandelier
    wk_rows: list[dict[str, Any]] = []
    bdf = pd.read_parquet(LIQ_DIR / "BTC_m30.parquet").sort_values("ts").reset_index(drop=True)
    bc = bdf["close"].to_numpy(float)
    bts = bdf["ts"].to_numpy(np.int64)
    btc_r30 = {int(bts[i]): (bc[i] / bc[i - 1] - 1.0) * 100.0 for i in range(1, len(bc)) if bc[i - 1] > 0}

    bars_by_sym: dict[str, dict[str, np.ndarray]] = {}
    sigs: list[dict[str, Any]] = []

    for fp in sorted(glob.glob(str(LIQ_DIR / "*_m30.parquet"))):
        sym = Path(fp).name.replace("_m30.parquet", "")
        df = pd.read_parquet(fp).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if len(df) < 400:
            continue
        ts = df["ts"].to_numpy(np.int64)
        op = df["open"].to_numpy(float)
        hi = df["high"].to_numpy(float)
        lo = df["low"].to_numpy(float)
        cl = df["close"].to_numpy(float)
        qv = df["qvol"].to_numpy(float)
        slq = df["short_liq_usd"].to_numpy(float)
        fbp = df["fund_bp"].to_numpy(float) if "fund_bp" in df.columns else np.full(len(df), np.nan)
        atr = compute_atr14(hi, lo, cl)

        h4_idx = ts // 14400
        h4_df = pd.DataFrame({"hb": h4_idx, "cl": cl}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
        ema_map = dict(zip(h4_df["hb"].to_numpy(np.int64), compute_ema(h4_df["cl"].to_numpy(float), 233)))
        e233 = np.array([ema_map.get(int(b) - 1, np.nan) for b in h4_idx], dtype=float)

        sq = pd.Series(qv)
        s_cl = pd.Series(cl)
        qv4 = sq.rolling(4).sum().to_numpy()
        qv_med96 = sq.rolling(96, min_periods=48).median().shift(1).to_numpy()
        rel_v4 = qv4 / np.maximum(1e-9, 4.0 * qv_med96)
        ret16 = (s_cl / s_cl.shift(16) - 1.0).to_numpy() * 100.0
        dt = pd.to_datetime(ts, unit="s", utc=True)
        dow = dt.dayofweek.to_numpy()
        is_wknd = (dow == 5) | (dow == 6)
        months = dt.month.to_numpy()

        # Track WKND_LOWVOL_UP_L on 542d 48-asset universe
        last_w = -99
        for i in range(120, len(df) - 97):
            if is_wknd[i] and np.isfinite(ret16[i]) and np.isfinite(rel_v4[i]) and ret16[i] >= 2.0 and rel_v4[i] < 0.65:
                if i - last_w >= 4:
                    last_w = i
                    r24_10 = (cl[i + 49] / max(1e-12, op[i + 1]) - 1.0) * 10000.0 - 10.0
                    r_ch10 = sim_long_exit(op, hi, lo, cl, atr, i + 1, 96, 2.0, 6.0, 10.0, 0.10, True)
                    wk_rows.append({
                        "sym": sym, "ts": int(ts[i]), "day": int(ts[i] // 86400),
                        "month": int(months[i]), "r24_10": float(r24_10), "r_ch10": r_ch10,
                    })

        # Rolling vol_z (48) & day VWAP
        qv_mu = sq.rolling(48, min_periods=24).mean().shift(1).to_numpy()
        qv_sd = sq.rolling(48, min_periods=24).std().shift(1).to_numpy()
        vol_z = (qv - qv_mu) / np.maximum(1e-9, qv_sd)

        day = ts // 86400
        tp = (hi + lo + cl) / 3.0
        vwap = np.full(len(df), np.nan)
        vsd = np.full(len(df), np.nan)
        cv = cpv = cp2 = 0.0
        cur_d = -1
        for i in range(len(df)):
            if day[i] != cur_d:
                cur_d = int(day[i]); cv = cpv = cp2 = 0.0
            v = qv[i] if np.isfinite(qv[i]) and qv[i] > 0 else 0.0
            cv += v; cpv += tp[i] * v; cp2 += (tp[i] ** 2) * v
            if cv > 0:
                m = cpv / cv; vwap[i] = m; vsd[i] = math.sqrt(max(0.0, cp2 / cv - m * m))

        sz = fast_posmed_z(slq, 288)
        bars_by_sym[sym] = {"ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "atr": atr}
        ttl = 6 if sym in EQ_TRADFI else 12
        i = 288
        while i < len(df) - 3:
            if not (np.isfinite(sz[i]) and sz[i] > 1.75):
                i += 1; continue
            if not (np.isfinite(e233[i]) and cl[i] < e233[i] * 0.995):
                i += 1; continue
            if not (np.isfinite(vol_z[i]) and vol_z[i] >= 1.5):
                i += 1; continue
            if np.isfinite(fbp[i]) and fbp[i] < 0.0:
                i += 1; continue
            if not (np.isfinite(vwap[i]) and hi[i] >= vwap[i] + 1.1 * vsd[i]):
                i += 1; continue
            spk_lo = lo[i]; spk_hi = hi[i]
            conf = -1
            for j in range(i + 1, min(len(df) - 2, i + 1 + ttl)):
                if cl[j] < spk_lo:
                    conf = j; break
            if conf < 0:
                i += 1; continue
            ep = op[conf + 1]
            if not (np.isfinite(ep) and ep > 0 and atr[conf] > 0):
                i = conf + 1; continue
            if btc_r30.get(int(ts[conf]), 0.0) > 0.8:
                i = conf + 1; continue
            r_raw = spk_hi - ep
            if r_raw <= 0:
                i = conf + 1; continue
            risk = max(2.0 * atr[conf], min(4.5 * atr[conf], r_raw))
            r0b = (cl[conf] - lo[conf]) / max(1e-12, hi[conf] - lo[conf])
            if r0b <= 0.18:
                i = conf + 1; continue
            # Check WKND_LOWVOL_UP strictly at conf bar close (causal!)
            wknd_lvu = bool(is_wknd[conf] and np.isfinite(ret16[conf]) and np.isfinite(rel_v4[conf]) and ret16[conf] >= 2.0 and rel_v4[conf] < 0.65)
            wknd_lv_pos = bool(is_wknd[conf] and np.isfinite(ret16[conf]) and np.isfinite(rel_v4[conf]) and ret16[conf] >= 1.0 and rel_v4[conf] < 0.70)
            sigs.append({
                "sym": sym, "bucket": bucket_of(sym), "twin": TWINS.get(sym, sym),
                "ts": int(ts[conf + 1]), "day": int(ts[conf + 1] // 86400), "idx": conf + 1,
                "ep": float(ep), "sl0": float(ep + risk), "risk": float(risk), "tp": float(ep - 6.0 * risk),
                "spk_z": float(sz[i]), "wknd_lvu": wknd_lvu, "wknd_lv_pos": wknd_lv_pos,
            })
            i = conf + 2

    wkdf = pd.DataFrame(wk_rows)
    print("\n--- 542d 48-Asset WKND_LOWVOL_UP_L (ALL vs ex-RIVER/BEAT ex-Dec) ---")
    for lbl, sub in [
        ("ALL_48", wkdf),
        ("EX_MEME", wkdf[~wkdf["sym"].isin(MEME_EX)]),
        ("EX_MEME_EX_DEC", wkdf[(~wkdf["sym"].isin(MEME_EX)) & (wkdf["month"] != 12)]),
    ]:
        s24 = clustered_summary(sub, "r24_10")
        sch = clustered_summary(sub.dropna(subset=["r_ch10"]), "r_ch10")
        print(f"  {lbl:15s} | n={s24['n']:4d} d={s24['nc']:3d} | 24h={s24['mean']:+6.1f}bp [{s24['ci_lo']:+6.1f},{s24['ci_hi']:+6.1f}] (t={s24['t']:+5.2f}) | CH@10={sch['mean']:+.3f}R [{sch['ci_lo']:+.3f},{sch['ci_hi']:+.3f}]")

    # Simulate EVERY signal independently under BOTH exit rules (100% aligned by (sym, ts)!)
    sigs.sort(key=lambda x: (x["ts"], -x["spk_z"]))

    def sim_short(s: dict[str, Any], pre_rungs: list[tuple[float, float]]) -> tuple[float, int]:
        b = bars_by_sym[s["sym"]]
        hi, lo, cl, atr, ts = b["hi"], b["lo"], b["cl"], b["atr"], b["ts"]
        ep, risk, tp = s["ep"], s["risk"], s["tp"]
        sl = s["sl0"]
        max_r = 0.0
        cost_r = (10.0 / 10000.0) * ep / risk
        idx0 = s["idx"]
        for k in range(idx0, min(len(cl), idx0 + 240)):
            if hi[k] >= sl:
                return (ep - sl) / risk - cost_r - 0.10, int(ts[k])
            if lo[k] <= tp:
                return 6.0 - cost_r, int(ts[k])
            br = (ep - lo[k]) / risk
            if br > max_r:
                max_r = br
            for trig, lock in pre_rungs:
                if max_r >= trig:
                    cand = ep - lock * risk
                    if cand < sl:
                        sl = cand
            if max_r >= 2.0 and atr[k] > 0:
                min_lo = float(np.min(lo[max(idx0, k - 14):k + 1]))
                cand = min(ep - 0.35 * risk, min_lo + 3.25 * atr[k])
                if cand < sl - 0.15 * risk:
                    sl = cand
        end_k = min(len(cl) - 1, idx0 + 239)
        return (ep - cl[end_k]) / risk - cost_r, int(ts[end_k])

    live_rungs = [(1.75, 0.05), (1.50, -0.50)]
    pre125_rungs = [(1.75, 0.05), (1.25, -0.50)]

    sig_live = {}
    sig_p125 = {}
    for s in sigs:
        key = (s["sym"], s["ts"])
        sig_live[key] = sim_short(s, live_rungs)
        sig_p125[key] = sim_short(s, pre125_rungs)

    # 1. STRICTLY (sym, ts)-aligned trade-level comparison PRE125 vs LIVE (all raw signals, zero open_pos divergence)
    keys = list(sig_live.keys())
    d_rows = []
    for k in keys:
        d_rows.append({"day": k[1] // 86400, "ts": k[1], "dR": sig_p125[k][0] - sig_live[k][0], "rL": sig_live[k][0], "rP": sig_p125[k][0]})
    ddf = pd.DataFrame(d_rows)
    changed = int((ddf["dR"] != 0).sum())
    grp_d = ddf.groupby("day")["dR"].sum().to_numpy(float)
    rng = np.random.default_rng(42)
    b_tot = grp_d[rng.integers(0, len(grp_d), size=(2000, len(grp_d)))].sum(axis=1)
    lo95, hi95 = np.percentile(b_tot, [2.5, 97.5])
    print(f"\n--- ABLATION 1: STRICT (sym, ts)-ALIGNED PRE_125_m50 vs LIVE (ALL n={len(keys)} sigs, changed={changed}) ---")
    print(f"  RAW tot_LIVE={ddf['rL'].sum():+.2f}R | tot_PRE125={ddf['rP'].sum():+.2f}R | tot_dR={ddf['dR'].sum():+.2f}R | day-clustered CI95=[{lo95:+.2f}R, {hi95:+.2f}R] | P(dR>0)={np.mean(b_tot>0):.3f}")

    # 2. Portfolio simulations + daily paired bootstrap (all days union!)
    def run_port(label: str, exit_map: dict[tuple[str, int], tuple[float, int]], cap: int | None, alts_cap: int | None, veto_fn=None) -> pd.Series:
        open_pos: list[tuple[int, str, str]] = []
        res: list[tuple[int, int, float]] = []
        for s in sigs:
            if veto_fn is not None and veto_fn(s):
                continue
            open_pos = [p for p in open_pos if p[0] > s["ts"]]
            if any(p[1] == s["twin"] for p in open_pos):
                continue
            if cap is not None and len(open_pos) >= cap:
                continue
            if alts_cap is not None and s["bucket"] == "CRYPTO_ALTS" and sum(1 for p in open_pos if p[2] == "CRYPTO_ALTS") >= alts_cap:
                continue
            r, xts = exit_map[(s["sym"], s["ts"])]
            open_pos.append((xts, s["twin"], s["bucket"]))
            res.append((s["ts"], s["day"], r))
        rdf = pd.DataFrame(res, columns=["ts", "day", "r"])
        arr = rdf["r"].to_numpy(float)
        tis = rdf[rdf["ts"] < SPLIT_542_TS]["r"].to_numpy(float)
        toos = rdf[rdf["ts"] >= SPLIT_542_TS + PURGE_SEC]["r"].to_numpy(float)
        eq = np.cumsum(arr)
        mdd = float(np.max(np.maximum.accumulate(np.concatenate([[0.0], eq])) - np.concatenate([[0.0], eq]))) if len(arr) else 0.0
        pf = float(np.sum(arr[arr > 0]) / max(1e-9, abs(np.sum(arr[arr < 0])))) if len(arr) else 0.0
        pfo = float(np.sum(toos[toos > 0]) / max(1e-9, abs(np.sum(toos[toos < 0])))) if len(toos) else 0.0
        wr = 100.0 * float(np.mean(arr > 0)) if len(arr) else 0.0
        print(f"  {label:28s} | n={len(arr):4d} WR={wr:4.1f}% tot={np.sum(arr):+7.2f}R avg={np.mean(arr):+.3f}R PF={pf:4.2f} MDD={mdd:5.1f}R | IS={np.sum(tis):+6.1f}R OOS={np.sum(toos):+6.1f}R (PFO={pfo:4.2f})")
        return rdf.groupby("day")["r"].sum()

    print("\n--- PORTFOLIO SIMULATIONS (542d, 10bp RT + 0.10R slip) ---")
    p_c6_live = run_port("C6_LIVE", sig_live, 6, None)
    p_c6_p125 = run_port("C6_PRE125", sig_p125, 6, None)
    p_a4_live = run_port("C6_ALTS4_LIVE", sig_live, 6, 4)
    p_a4_p125 = run_port("C6_ALTS4_PRE125", sig_p125, 6, 4)
    p_v1_live = run_port("C6_LIVE_WKND_LVU_VETO", sig_live, 6, None, lambda s: s["wknd_lvu"])
    p_v2_live = run_port("C6_LIVE_WKND_LVPOS_VETO", sig_live, 6, None, lambda s: s["wknd_lv_pos"])

    print("\n--- DAILY PORTFOLIO PAIRED BOOTSTRAPS (2000x day-resampled tot dR) ---")
    def pair_boot(name: str, sa: pd.Series, sb: pd.Series) -> None:
        idx = sorted(set(sa.index) | set(sb.index))
        diff = (sb.reindex(idx, fill_value=0.0) - sa.reindex(idx, fill_value=0.0)).to_numpy(float)
        boots = diff[rng.integers(0, len(diff), size=(2000, len(diff)))].sum(axis=1)
        lo, hi = np.percentile(boots, [2.5, 97.5])
        print(f"  {name:34s} | dDays={len(diff):3d} tot_dR={diff.sum():+7.2f}R | CI95=[{lo:+7.2f}R, {hi:+7.2f}R] | P(dR>0)={np.mean(boots>0):.3f}")

    pair_boot("C6_PRE125 - C6_LIVE", p_c6_live, p_c6_p125)
    pair_boot("C6_ALTS4_LIVE - C6_LIVE", p_c6_live, p_a4_live)
    pair_boot("C6_ALTS4_PRE125 - C6_LIVE", p_c6_live, p_a4_p125)
    pair_boot("C6_WKND_LVU_VETO - C6_LIVE", p_c6_live, p_v1_live)
    pair_boot("C6_WKND_LVPOS_VETO - C6_LIVE", p_c6_live, p_v2_live)

    # Blocked subset diagnostics
    blk1 = [sig_live[(s["sym"], s["ts"])][0] for s in sigs if s["wknd_lvu"]]
    blk2 = [sig_live[(s["sym"], s["ts"])][0] for s in sigs if s["wknd_lv_pos"]]
    print(f"\n  Vetoed SHORT subset (wknd_lvu: ret16>=2%, relV4<0.65): n={len(blk1)}, avgR={np.mean(blk1) if blk1 else 0:+.3f}R, totR={np.sum(blk1):+.2f}R")
    print(f"  Vetoed SHORT subset (wknd_lv_pos: ret16>=1%, relV4<0.70): n={len(blk2)}, avgR={np.mean(blk2) if blk2 else 0:+.3f}R, totR={np.sum(blk2):+.2f}R")


if __name__ == "__main__":
    part1_untouched_6y_holdout()
    part2_542d_aligned_ablation()
