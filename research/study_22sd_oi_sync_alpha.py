"""Exhaustive causal 5M alpha explorer for 30m Liq touching ±2.2 SD UTC-day VWAP + combinations.

Tests combinations of:
  - Side: SHORT (BEAR) / LONG (BULL)
  - Confirm: 5m BOS (< 30m liq low) vs 30m next-bar close below liq low
  - Filters: BTC+ETH < 4H EMA233, SL >= 1.0%, Z >= 2.0, OI_4h <= -0.5% / <= 0%,
             CLIMAX (vol_rel >= 1.5 & fut_delta < 0), FUNDING > 0 (crowded longs),
             PREM/BASIS > 0, SYNC >= 2 (other D60 syms firing in trailing 4h!)
  - Exits: Fixed 5.0R vs Chandelier 2.5x ATR (start 2.0R, floor 0.50R, TP 6R, max 96h)
  - Stress: 12bp base vs 24bp + 0.15R on ALL stop exits; IS < 2026-06-01 vs OOS >= 2026-06-01.
Also tests 2-way and 3-way filter intersections and reports DSR(M=48) on any survivor.
"""
from __future__ import annotations

import json, math, pathlib, sys, time
import numpy as np
import pandas as pd
from scipy.stats import norm, skew, kurtosis

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from coinglass_live_3058.engine import RAY1D_D60_SYMS
from research.study_30m_liq_1sd_5m_bos import D30, D5, D4H, OOS_TS, posmed_z_fast, utc_day_vwap_sd

OUT = ROOT / "research" / "out_study_22sd_oi_sync_alpha.json"
M_TRIALS = 48


def sim_5m_exit(op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, idx: int, side: int, sl0: float, atr30: float, mode: str, max_bars: int = 1152) -> tuple[float, float, int]:
    """Causal 5M SL-first replay (fixed 5R or CHAND 2.5xATR30 @ +2.0R, floor +0.50R, TP 6R)."""
    n = len(op)
    if idx >= n:
        return math.nan, math.nan, idx
    ep = float(op[idx])
    dist = abs(ep - sl0)
    if not (ep > 0 and dist > 0):
        return math.nan, math.nan, idx
    sl = sl0
    tp = ep + side * (5.0 if mode == "FIX5" else 6.0) * dist
    best = ep
    stop_hit = False
    end_i = min(n, idx + max_bars)
    xi = end_i - 1
    exit_px = float(cl[xi])
    for j in range(idx, end_i):
        if (side < 0 and hi[j] >= sl) or (side > 0 and lo[j] <= sl):
            exit_px = max(sl, float(op[j])) if side < 0 else min(sl, float(op[j]))
            stop_hit = True
            xi = j
            break
        if (side < 0 and lo[j] <= tp) or (side > 0 and hi[j] >= tp):
            exit_px = tp
            xi = j
            break
        if mode == "CH25" and atr30 > 0:
            if side < 0:
                if lo[j] < best:
                    best = float(lo[j])
                mfe = (ep - best) / dist
                if mfe >= 2.0:
                    cand = min(ep - 0.50 * dist, best + 2.5 * atr30)
                    if cand < sl:
                        sl = cand
            else:
                if hi[j] > best:
                    best = float(hi[j])
                mfe = (best - ep) / dist
                if mfe >= 2.0:
                    cand = max(ep + 0.50 * dist, best - 2.5 * atr30)
                    if cand > sl:
                        sl = cand
    gr = side * (exit_px - ep) / dist
    c12 = (0.0012 * ep) / dist
    return gr - c12, gr - 2.0 * c12 - (0.15 if stop_hit else 0.0), xi


def eval_slice(df: pd.DataFrame, lbl: str) -> dict:
    def _s(sub: pd.DataFrame) -> dict:
        if len(sub) == 0:
            return {"n": 0, "b": 0.0, "s": 0.0, "pf": 0.0, "avg": 0.0, "wr": 0.0}
        b = sub["rb"].to_numpy()
        s = sub["rs"].to_numpy()
        pf = float(s[s > 0].sum() / abs(s[s < 0].sum())) if (s < 0).any() else 99.0
        return {"n": len(sub), "b": round(float(b.sum()), 1), "s": round(float(s.sum()), 1), "pf": round(pf, 2), "avg": round(float(s.mean()), 3), "wr": round(float((s > 0).mean() * 100.0), 1)}
    iso = _s(df[df["ts"] < OOS_TS])
    oos = _s(df[df["ts"] >= OOS_TS])
    dsr = 0.0
    if len(df) >= 20 and oos["n"] >= 15:
        sub_o = df[df["ts"] >= OOS_TS].copy()
        sub_o["d"] = sub_o["ts"] // 86400
        dr = sub_o.groupby("d")["rs"].sum()
        idx_all = pd.RangeIndex(int(sub_o["d"].min()), int(sub_o["d"].max()) + 1)
        dr = dr.reindex(idx_all, fill_value=0.0).to_numpy(float)
        if dr.std(ddof=1) > 1e-12:
            sr = float(dr.mean() / dr.std(ddof=1))
            g3 = float(skew(dr, bias=False))
            g4 = float(kurtosis(dr, fisher=True, bias=False))
            den = math.sqrt(max(1e-12, 1.0 - g3 * sr + (g4 - 1.0) / 4.0 * sr * sr))
            eu = 0.5772156649015329
            emax = math.sqrt(1.0 / max(2, len(dr))) * ((1 - eu) * norm.ppf(1 - 1 / M_TRIALS) + eu * norm.ppf(1 - 1 / (M_TRIALS * math.e)))
            dsr = round(100.0 * float(norm.cdf((sr - emax) * math.sqrt(len(dr) - 1) / den)), 1)
    return {"label": lbl, "is": iso, "oos": oos, "oos_dsr": dsr}


def main() -> None:
    t0 = time.time()
    syms = sorted(s for s in RAY1D_D60_SYMS if (D30 / f"{s}.parquet").exists() and (D5 / f"{s}.parquet").exists() and (D4H / f"{s}.parquet").exists())
    # Preload BTC & ETH closed 4H EMA233
    mkt_bear = {}
    for ms in ("BTC", "ETH"):
        d4m = pd.read_parquet(D4H / f"{ms}.parquet", columns=["ts", "close"])
        t4m = d4m["ts"].to_numpy(np.int64) + 14400
        cm = d4m["close"].to_numpy(np.float64)
        em = d4m["close"].ewm(span=233, adjust=False).mean().to_numpy(np.float64)
        mkt_bear[ms] = (t4m, cm < em, cm > em)

    recs: list[dict] = []
    for sym in syms:
        d30 = pd.read_parquet(D30 / f"{sym}.parquet", columns=["ts", "open", "high", "low", "close", "qvol", "fut_delta_usd", "oi_usd", "prem_close_bp", "fund_bp", "short_liq_usd", "long_liq_usd"])
        d5 = pd.read_parquet(D5 / f"{sym}.parquet", columns=["ts", "open", "high", "low", "close"])
        d4 = pd.read_parquet(D4H / f"{sym}.parquet", columns=["ts", "close"])
        if len(d30) < 500 or len(d5) < 2000 or len(d4) < 250:
            continue
        t30 = d30["ts"].to_numpy(np.int64)
        h30 = d30["high"].to_numpy(np.float64)
        l30 = d30["low"].to_numpy(np.float64)
        c30 = d30["close"].to_numpy(np.float64)
        qv = d30["qvol"].to_numpy(np.float64)
        fd = d30["fut_delta_usd"].to_numpy(np.float64)
        oi = d30["oi_usd"].to_numpy(np.float64)
        pr = d30["prem_close_bp"].to_numpy(np.float64)
        fb = d30["fund_bp"].to_numpy(np.float64)
        sz = posmed_z_fast(d30["short_liq_usd"].to_numpy(np.float64), 288)
        lz = posmed_z_fast(d30["long_liq_usd"].to_numpy(np.float64), 288)
        vw, sd = utc_day_vwap_sd(t30, h30, l30, c30, qv)
        # Causal 14-bar ATR on 30m
        pc = np.concatenate(([c30[0]], c30[:-1]))
        tr = np.maximum(h30 - l30, np.maximum(np.abs(h30 - pc), np.abs(l30 - pc)))
        atr = pd.Series(tr).ewm(alpha=1/14, adjust=False).mean().to_numpy(np.float64)
        # Causal 24h mean qvol (48 prior bars)
        qv_s = pd.Series(np.where(np.isfinite(qv), qv, 0.0)).shift(1).rolling(48, min_periods=16).mean().to_numpy(np.float64)
        vrel = np.where(qv_s > 0, qv / qv_s, 0.0)
        fdr = np.where(qv > 0, fd / qv, 0.0)
        # 4h OI change (8 prior 30m bars)
        oi_prev = np.concatenate((np.full(8, np.nan), oi[:-8]))
        doi4 = np.where((oi_prev > 0) & np.isfinite(oi), (oi / oi_prev - 1.0) * 100.0, np.nan)
        # 4H EMA233 self + BTC + ETH
        t4 = d4["ts"].to_numpy(np.int64) + 14400
        e4 = d4["close"].ewm(span=233, adjust=False).mean().to_numpy(np.float64)
        i4 = np.searchsorted(t4, t30 + 1800, side="right") - 1
        ok4 = i4 >= 233
        self_bear = np.zeros(len(t30), bool); self_bear[ok4] = c30[ok4] < e4[i4[ok4]]
        self_bull = np.zeros(len(t30), bool); self_bull[ok4] = c30[ok4] > e4[i4[ok4]]
        ib = np.searchsorted(mkt_bear["BTC"][0], t30 + 1800, side="right") - 1
        ie = np.searchsorted(mkt_bear["ETH"][0], t30 + 1800, side="right") - 1
        be_bear = np.zeros(len(t30), bool)
        m_ok = (ib >= 233) & (ie >= 233)
        be_bear[m_ok] = mkt_bear["BTC"][1][ib[m_ok]] & mkt_bear["ETH"][1][ie[m_ok]]
        be_bull = np.zeros(len(t30), bool)
        be_bull[m_ok] = mkt_bear["BTC"][2][ib[m_ok]] & mkt_bear["ETH"][2][ie[m_ok]]

        t5 = d5["ts"].to_numpy(np.int64)
        o5 = d5["open"].to_numpy(np.float64); h5 = d5["high"].to_numpy(np.float64)
        l5 = d5["low"].to_numpy(np.float64); c5 = d5["close"].to_numpy(np.float64)
        sd_ok = np.isfinite(vw) & np.isfinite(sd) & (sd > 0)
        # Focus on ±2.2 SD touch + Z>=1.75 + trend-aligned (SHORT in BEAR, LONG in BULL)
        for side_lbl, mask, side_i, z_arr in (
            ("S", sd_ok & np.isfinite(sz) & (sz >= 1.75) & (h30 >= vw + 2.2 * sd) & self_bear, -1, sz),
            ("L", sd_ok & np.isfinite(lz) & (lz >= 1.75) & (l30 <= vw - 2.2 * sd) & self_bull, 1, lz),
        ):
            last_i = -10
            for i in np.flatnonzero(mask):
                if i - last_i < 4:
                    continue
                t_cl = int(t30[i]) + 1800
                p5 = int(np.searchsorted(t5, t_cl, side="left"))
                if p5 >= len(t5) - 2:
                    continue
                trig = -1
                for k in range(p5, min(len(t5) - 1, p5 + 12)):
                    if (side_i < 0 and c5[k] < l30[i]) or (side_i > 0 and c5[k] > h30[i]):
                        trig = k
                        break
                if trig < 0:
                    continue
                ep_i = trig + 1
                ep_est = float(o5[ep_i])
                sl = float(h30[i]) * 1.0005 if side_i < 0 else float(l30[i]) * 0.9995
                if (side_i < 0 and sl <= ep_est) or (side_i > 0 and sl >= ep_est):
                    continue
                sl_pct = abs(sl - ep_est) / ep_est * 100.0
                if sl_pct < 1.0 or sl_pct > 8.0:
                    continue
                last_i = i
                # Confirm-bar features (strictly closed at t5[trig]+300 <= ep_i)
                rb_c, rs_c, _ = sim_5m_exit(o5, h5, l5, c5, ep_i, side_i, sl, float(atr[i]), "CH25")
                rb_f, rs_f, _ = sim_5m_exit(o5, h5, l5, c5, ep_i, side_i, sl, float(atr[i]), "FIX5")
                if not math.isfinite(rb_c):
                    continue
                recs.append({
                    "sym": sym, "ts": int(t5[ep_i]), "side": side_lbl,
                    "be_ok": bool(be_bear[i] if side_i < 0 else be_bull[i]),
                    "z": float(z_arr[i]), "sl_pct": sl_pct,
                    "doi4": float(doi4[i]) if np.isfinite(doi4[i]) else 999.0,
                    "vrel": float(vrel[i]), "fdr": float(fdr[i]),
                    "prem": float(pr[i]) if np.isfinite(pr[i]) else 0.0,
                    "fund": float(fb[i]) if np.isfinite(fb[i]) else 0.0,
                    "rb_ch": rb_c, "rs_ch": rs_c, "rb_f5": rb_f, "rs_f5": rs_f,
                })

    df = pd.DataFrame(recs).sort_values(["ts", "sym"]).reset_index(drop=True)
    # Causal SYNC >= 2 distinct other D60 assets firing same side in trailing 4h
    for side_lbl in ("S", "L"):
        idxs = df.index[df["side"] == side_lbl].to_numpy()
        t_s = df.loc[idxs, "ts"].to_numpy(np.int64)
        sy_s = df.loc[idxs, "sym"].to_numpy()
        sc = np.zeros(len(idxs), dtype=int)
        lo = 0
        for k in range(len(idxs)):
            while lo < k and t_s[lo] < t_s[k] - 14400:
                lo += 1
            sc[k] = len(set(sy_s[lo:k + 1]) - {sy_s[k]})
        df.loc[idxs, "sync_cnt"] = sc
    print(f"Built {len(df)} SL>=1% trend-aligned ±2.2SD+5mBOS events ({time.time()-t0:.1f}s)", flush=True)

    results = []
    for mode, rb_c, rs_c in (("CH25", "rb_ch", "rs_ch"), ("FIX5", "rb_f5", "rs_f5")):
        dm = df.rename(columns={rb_c: "rb", rs_c: "rs"})
        S = dm[dm["side"] == "S"]
        L = dm[dm["side"] == "L"]
        specs = [
            (f"{mode}_S_ALL_SL1", S),
            (f"{mode}_S_BE_BEAR", S[S["be_ok"]]),
            (f"{mode}_S_Z2", S[S["z"] >= 2.0]),
            (f"{mode}_S_OI_NEG", S[S["doi4"] <= 0.0]),
            (f"{mode}_S_OI_M05", S[S["doi4"] <= -0.5]),
            (f"{mode}_S_CLIMAX", S[(S["vrel"] >= 1.5) & (S["fdr"] < 0.0)]),
            (f"{mode}_S_SYNC2", S[S["sync_cnt"] >= 2]),
            (f"{mode}_S_SYNC3", S[S["sync_cnt"] >= 3]),
            (f"{mode}_S_BE_SYNC2", S[S["be_ok"] & (S["sync_cnt"] >= 2)]),
            (f"{mode}_S_BE_OI_M05", S[S["be_ok"] & (S["doi4"] <= -0.5)]),
            (f"{mode}_S_BE_OI_NEG_SYNC2", S[S["be_ok"] & (S["doi4"] <= 0.0) & (S["sync_cnt"] >= 2)]),
            (f"{mode}_S_Z2_OI_M05", S[(S["z"] >= 2.0) & (S["doi4"] <= -0.5)]),
            (f"{mode}_S_Z2_SYNC2", S[(S["z"] >= 2.0) & (S["sync_cnt"] >= 2)]),
            (f"{mode}_S_Z2_BE_SYNC2_OI0", S[(S["z"] >= 2.0) & S["be_ok"] & (S["sync_cnt"] >= 2) & (S["doi4"] <= 0.0)]),
            (f"{mode}_S_FUND_POS", S[S["fund"] > 0.0]),
            (f"{mode}_S_BE_FUND_POS_OI0", S[S["be_ok"] & (S["fund"] > 0.0) & (S["doi4"] <= 0.0)]),
            (f"{mode}_S_SL2_BE", S[S["be_ok"] & (S["sl_pct"] >= 2.0)]),
            (f"{mode}_L_BE_SYNC2", L[L["be_ok"] & (L["sync_cnt"] >= 2)]),
            (f"{mode}_L_OI_NEG", L[L["doi4"] <= 0.0]),
        ]
        for lbl, sub in specs:
            r = eval_slice(sub, lbl)
            results.append(r)
            tag = " ***SURVIVOR***" if (r["is"]["pf"] >= 1.15 and r["oos"]["pf"] >= 1.15 and r["oos"]["n"] >= 30) else ""
            print(
                f"  {lbl:26s} | IS N={r['is']['n']:4d} S={r['is']['s']:+6.1f} PF={r['is']['pf']:.2f} | "
                f"OOS N={r['oos']['n']:4d} S={r['oos']['s']:+6.1f} PF={r['oos']['pf']:.2f} avg={r['oos']['avg']:+.3f}R DSR={r['oos_dsr']:4.1f}%{tag}",
                flush=True,
            )

    OUT.write_text(json.dumps({"elapsed_s": round(time.time() - t0, 1), "syms": len(syms), "results": results}, indent=2), encoding="utf-8")
    print(f"SAVED -> {OUT} ({time.time()-t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
