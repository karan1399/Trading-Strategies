"""Causal (sym, ts)-aligned 542d + 90d exit comparison:
Tests user hypothesis: 'close 1:2 R and then trailing SL for better winrate' vs current LIVE rule.

Exit families tested on exact same Champion C signal stream (48 assets, 542d real CryptoHFTData liq,
10bp RT taker cost + 0.10R stop slip, conservative intrabar SL-first, plus 20bp RT stress):
  1. LIVE_6R_CHAND      : pre-rungs (1.50->-0.50, 1.75->+0.05), CHAND 3.25ATR @2.0R (floor +0.35R), TP 6.0R
  2. FIXED_2R           : 100% close at TP 2.0R (with/without pre-rungs)
  3. FIXED_2R_NOPRE     : 100% close at TP 2.0R (no pre-rungs; clean 1:2 R:R)
  4. FIXED_3R           : 100% close at TP 3.0R (with pre-rungs)
  5. FIXED_4R           : 100% close at TP 4.0R (with pre-rungs)
  6. LOCK_2R_BE_CHAND   : 0% partial; just lock BE (+0.05R) at 2.0R + CHAND 3.25ATR, TP 6.0R (no pre-rungs)
  7. PART50_2R_BE_CHAND : 50% close at +2.0R, rem 50% SL->+0.05R + CHAND 3.25ATR, TP 6.0R (with pre-rungs)
  8. PART50_2R_035_CHAND: 50% close at +2.0R, rem 50% SL->+0.35R + CHAND 3.25ATR, TP 6.0R (with pre-rungs)
  9. PART50_2R_NOPRE_CH : 50% close at +2.0R, NO pre-rungs, rem 50% SL->+0.05R + CHAND 3.25ATR, TP 6.0R
 10. PART50_2R_CH_INF   : 50% close at +2.0R, rem 50% SL->+0.05R + CHAND 3.25ATR, NO TP cap (max 5d hold)
 11. PART75_2R_CHAND    : 75% close at +2.0R, rem 25% SL->+0.05R + CHAND 3.25ATR, TP 6.0R (with pre-rungs)
 12. PART33_2R_CHAND    : 33% close at +2.0R, rem 67% SL->+0.05R + CHAND 3.25ATR, TP 6.0R (with pre-rungs)
 13. LIVE_INF_CHAND     : LIVE pre-rungs + CHAND 3.25ATR, NO TP cap (max 5d hold)
 14. STEP_4R_6R         : pre-rungs + (2.0->+0.35, 2.5->+1.50, 3.5->+2.50), TP 6.0R
"""
from __future__ import annotations

import glob
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
LIQ_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
SPLIT_542_TS = int(pd.Timestamp("2026-06-01T00:00:00Z").timestamp())
TS_90D = int(pd.Timestamp("2026-09-14T00:00:00Z").timestamp())
PURGE_SEC = 24 * 1800

EQ_TRADFI = {"NVDA", "GOOGL", "INTC", "MSTR", "QQQ", "TQQQ", "SPCX"}
CRYPTO_MAJ = {"BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "LTC", "BCH", "TRX"}
METALS = {"XAU", "XAG", "PAXG"}
ENERGY = {"CL", "BZ"}
TWINS = {"XAU": "GOLD", "PAXG": "GOLD", "CL": "OIL", "BZ": "OIL"}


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


def build_signals():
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
            sigs.append({
                "sym": sym, "twin": TWINS.get(sym, sym), "ts": int(ts[conf + 1]),
                "day": int(ts[conf + 1] // 86400), "idx": conf + 1,
                "ep": float(ep), "sl0": float(ep + risk), "risk": float(risk), "sz": float(sz[i]),
            })
            i = conf + 2
    sigs.sort(key=lambda x: (x["ts"], -x["sz"]))
    return bars, sigs


def sim_exit(
    bars: dict[str, Any], s: dict[str, Any],
    *,
    pre_rungs: tuple[tuple[float, float], ...],
    partial_frac: float = 0.0,
    partial_r: float = 2.0,
    partial_lock_r: float = 0.05,
    use_chand: bool = True,
    chand_floor_r: float = 0.35,
    chand_mult: float = 3.25,
    step_rungs: tuple[tuple[float, float], ...] = (),
    tp_r: float | None = 6.0,
    rt_bp: float = 10.0,
    slip_r: float = 0.10,
    max_hold: int = 240,
) -> tuple[float, int, float]:
    """Returns (net_r, exit_ts, max_r_hit). Conservative SL-first intrabar."""
    ts, hi, lo, cl, atr = bars[s["sym"]]
    ep, risk = s["ep"], s["risk"]
    sl = s["sl0"]
    tp = (ep - tp_r * risk) if tp_r is not None else -1e18
    cost_r = (rt_bp / 10000.0) * ep / risk
    rem = 1.0
    realized = 0.0
    partial_done = False
    max_r = 0.0
    idx0 = s["idx"]
    end_idx = min(len(cl), idx0 + max_hold)
    for k in range(idx0, end_idx):
        # 1. Conservative intrabar: check stop first
        if hi[k] >= sl:
            realized += rem * ((ep - sl) / risk - cost_r - slip_r)
            return realized, int(ts[k]), max_r
        # 2. Check partial TP at partial_r (if before final TP)
        if partial_frac > 0.0 and not partial_done:
            p_px = ep - partial_r * risk
            if lo[k] <= p_px:
                realized += partial_frac * (partial_r - cost_r)
                rem -= partial_frac
                partial_done = True
                # Tighten stop on remaining piece immediately (does not take effect until next bar unless worse)
                cand_sl = ep - partial_lock_r * risk
                if cand_sl < sl:
                    sl = cand_sl
        # 3. Check final TP on remaining position
        if tp_r is not None and lo[k] <= tp:
            realized += rem * (tp_r - cost_r)
            return realized, int(ts[k]), max(max_r, tp_r)
        br = (ep - lo[k]) / risk
        if br > max_r:
            max_r = br
        # 4. Pre-rungs
        for trig, lck in pre_rungs:
            if max_r >= trig:
                cand = ep - lck * risk
                if cand < sl:
                    sl = cand
        # 5. Step rungs (optional)
        for trig, lck in step_rungs:
            if max_r >= trig:
                cand = ep - lck * risk
                if cand < sl - 0.05 * risk:
                    sl = cand
        # 6. Chandelier trail after max_r >= 2.0
        if use_chand and max_r >= 2.0 and atr[k] > 0:
            mlo = float(np.min(lo[max(idx0, k - 14):k + 1]))
            cand = min(ep - chand_floor_r * risk, mlo + chand_mult * atr[k])
            if cand < sl - 0.15 * risk:
                sl = cand
    end_k = end_idx - 1
    realized += rem * ((ep - cl[end_k]) / risk - cost_r)
    return realized, int(ts[end_k]), max_r


def summarize(name: str, res: list[tuple[int, int, float]], base_map: dict[tuple[str, int], float] | None = None, sig_keys=None):
    df = pd.DataFrame(res, columns=["ts", "day", "r"])
    arr = df["r"].to_numpy(float)
    tis = df[df["ts"] < SPLIT_542_TS]["r"].to_numpy(float)
    toos = df[df["ts"] >= SPLIT_542_TS + PURGE_SEC]["r"].to_numpy(float)
    t90 = df[df["ts"] >= TS_90D]["r"].to_numpy(float)
    eq = np.cumsum(arr)
    dd_arr = np.maximum.accumulate(np.concatenate([[0.0], eq])) - np.concatenate([[0.0], eq])
    mdd = float(np.max(dd_arr))
    pf = float(np.sum(arr[arr > 0]) / max(1e-9, abs(np.sum(arr[arr < 0]))))
    wr = 100.0 * float(np.mean(arr > 0))
    wr90 = 100.0 * float(np.mean(t90 > 0)) if len(t90) else 0.0
    print(f"{name:22s} | n={len(arr):4d} WR={wr:4.1f}% (90d:{wr90:4.1f}%) | tot={arr.sum():+7.1f}R avg={arr.mean():+.3f}R PF={pf:4.2f} MDD={mdd:5.1f}R | IS={tis.sum():+6.1f}R OOS={toos.sum():+6.1f}R 90d={t90.sum():+5.1f}R")
    return df.groupby("day")["r"].sum()


def main():
    bars, sigs = build_signals()
    print(f"Loaded Champion C raw signals: n={len(sigs)} (IS={sum(1 for s in sigs if s['ts']<SPLIT_542_TS)}, OOS={sum(1 for s in sigs if s['ts']>=SPLIT_542_TS+PURGE_SEC)}, 90d={sum(1 for s in sigs if s['ts']>=TS_90D)})")

    PRE = ((1.75, 0.05), (1.50, -0.50))
    NONE = ()
    STEP4 = ((3.5, 2.50), (2.5, 1.50), (2.0, 0.35))

    variants = [
        ("LIVE_6R_CHAND",        dict(pre_rungs=PRE, partial_frac=0.0, use_chand=True, chand_floor_r=0.35, tp_r=6.0)),
        ("LIVE_INF_CHAND",       dict(pre_rungs=PRE, partial_frac=0.0, use_chand=True, chand_floor_r=0.35, tp_r=None)),
        ("FIXED_2R_PRE",         dict(pre_rungs=PRE, partial_frac=0.0, use_chand=False, tp_r=2.0)),
        ("FIXED_2R_NOPRE",       dict(pre_rungs=NONE, partial_frac=0.0, use_chand=False, tp_r=2.0)),
        ("FIXED_3R_PRE",         dict(pre_rungs=PRE, partial_frac=0.0, use_chand=False, tp_r=3.0)),
        ("FIXED_4R_PRE",         dict(pre_rungs=PRE, partial_frac=0.0, use_chand=False, tp_r=4.0)),
        ("LOCK_2R_BE_CHAND",     dict(pre_rungs=NONE, partial_frac=0.0, use_chand=True, chand_floor_r=0.05, tp_r=6.0)),
        ("PART50_2R_BE_CH",      dict(pre_rungs=PRE, partial_frac=0.50, partial_r=2.0, partial_lock_r=0.05, use_chand=True, chand_floor_r=0.05, tp_r=6.0)),
        ("PART50_2R_035_CH",     dict(pre_rungs=PRE, partial_frac=0.50, partial_r=2.0, partial_lock_r=0.35, use_chand=True, chand_floor_r=0.35, tp_r=6.0)),
        ("PART50_2R_NOPRE_CH",   dict(pre_rungs=NONE, partial_frac=0.50, partial_r=2.0, partial_lock_r=0.05, use_chand=True, chand_floor_r=0.05, tp_r=6.0)),
        ("PART50_2R_CH_INF",     dict(pre_rungs=PRE, partial_frac=0.50, partial_r=2.0, partial_lock_r=0.05, use_chand=True, chand_floor_r=0.05, tp_r=None)),
        ("PART75_2R_CHAND",      dict(pre_rungs=PRE, partial_frac=0.75, partial_r=2.0, partial_lock_r=0.05, use_chand=True, chand_floor_r=0.05, tp_r=6.0)),
        ("PART33_2R_CHAND",      dict(pre_rungs=PRE, partial_frac=0.33, partial_r=2.0, partial_lock_r=0.05, use_chand=True, chand_floor_r=0.05, tp_r=6.0)),
        ("STEP_4R_6R",           dict(pre_rungs=PRE, partial_frac=0.0, use_chand=False, step_rungs=STEP4, tp_r=6.0)),
        # Also test exact 1:2 partial with BE (+0.05R) and NO chandelier (just pure 6R runner after 2R)
        ("PART50_2R_BE_6R",      dict(pre_rungs=PRE, partial_frac=0.50, partial_r=2.0, partial_lock_r=0.05, use_chand=False, tp_r=6.0)),
    ]

    for cost_lbl, rt_bp in [("10bp RT + 0.10R slip", 10.0), ("20bp RT + 0.10R slip", 20.0)]:
        print("\n" + "=" * 128)
        print(f"ALL RAW SIGNALS (STRICTLY (sym, ts)-ALIGNED, n={len(sigs)}, {cost_lbl})")
        print("=" * 128)
        res_maps: dict[str, dict[tuple[str, int], tuple[float, int]]] = {}
        day_series: dict[str, pd.Series] = {}
        for name, kw in variants:
            rows = []
            rmap = {}
            for s in sigs:
                r, xts, _ = sim_exit(bars, s, rt_bp=rt_bp, **kw)
                rows.append((s["ts"], s["day"], r))
                rmap[(s["sym"], s["ts"])] = (r, xts)
            res_maps[name] = rmap
            day_series[name] = summarize(name, rows)

        if rt_bp == 10.0:
            # Paired day-clustered bootstrap vs LIVE_6R_CHAND (100% aligned by exact (sym, ts))
            print("\n--- PAIRED DAY-CLUSTERED BOOTSTRAP vs LIVE_6R_CHAND (2000x, ALL n=1388 aligned) ---")
            rng = np.random.default_rng(42)
            base_map = res_maps["LIVE_6R_CHAND"]
            for name, _ in variants[1:]:
                cmp_map = res_maps[name]
                d_by_day: dict[int, float] = {}
                for s in sigs:
                    k = (s["sym"], s["ts"])
                    d_by_day[s["day"]] = d_by_day.get(s["day"], 0.0) + (cmp_map[k][0] - base_map[k][0])
                dvals = np.array([d_by_day[d] for d in sorted(d_by_day)], float)
                boots = dvals[rng.integers(0, len(dvals), size=(2000, len(dvals)))].sum(axis=1)
                lo, hi = np.percentile(boots, [2.5, 97.5])
                ppos = float(np.mean(boots > 0))
                print(f"  {name:22s} - LIVE | tot_dR={dvals.sum():+7.2f}R | CI95=[{lo:+7.2f}R, {hi:+7.2f}R] | P(dR>0)={ppos:.3f}")

            # C6 Portfolio Simulation (cap=6, twin dedup)
            print("\n--- C6 PORTFOLIO SIMULATION (cap=6, twin dedup, 10bp RT + 0.10R slip) ---")
            port_days: dict[str, pd.Series] = {}
            for name, _ in variants:
                rmap = res_maps[name]
                open_pos = []
                prows = []
                for s in sigs:
                    open_pos = [p for p in open_pos if p[0] > s["ts"]]
                    if any(p[1] == s["twin"] for p in open_pos) or len(open_pos) >= 6:
                        continue
                    r, xts = rmap[(s["sym"], s["ts"])]
                    open_pos.append((xts, s["twin"]))
                    prows.append((s["ts"], s["day"], r))
                port_days[name] = summarize(name, prows)

            print("\n--- C6 DAILY PORTFOLIO BOOTSTRAP vs LIVE_6R_CHAND ---")
            sa = port_days["LIVE_6R_CHAND"]
            for name, _ in variants[1:]:
                sb = port_days[name]
                idx = sorted(set(sa.index) | set(sb.index))
                diff = (sb.reindex(idx, fill_value=0.0) - sa.reindex(idx, fill_value=0.0)).to_numpy(float)
                boots = diff[rng.integers(0, len(diff), size=(2000, len(diff)))].sum(axis=1)
                lo, hi = np.percentile(boots, [2.5, 97.5])
                print(f"  {name:22s} - LIVE | tot_dR={diff.sum():+7.2f}R | CI95=[{lo:+7.2f}R, {hi:+7.2f}R] | P(dR>0)={np.mean(boots>0):.3f}")

            # Hit-rate funnel (how many Champion C trades even reach +1R, +2R, +3R, +4R, +6R!)
            print("\n--- CHAMPION C MFE FUNNEL (before initial SL hit, exact same 1388 sigs) ---")
            mfes = []
            for s in sigs:
                _, _, m = sim_exit(bars, s, pre_rungs=NONE, use_chand=False, tp_r=None, rt_bp=0.0, slip_r=0.0)
                mfes.append(m)
            ma = np.array(mfes)
            for thr in [1.0, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0, 6.0]:
                print(f"  Reach >= {thr:4.2f}R before initial SL: {int((ma>=thr).sum()):4d}/{len(ma)} ({100*(ma>=thr).mean():5.1f}%)")


if __name__ == "__main__":
    main()
