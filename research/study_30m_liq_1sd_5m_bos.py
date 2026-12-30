"""Causal 5M Backtest: 30m Liquidation Candle closing outside ±1 SD UTC-day VWAP -> 5m BOS (along 4H EMA233 trend).

Hypothesis from user screenshot (SOLUSDT 30m, 2026-12-30 05:00/06:00 UTC):
  - SHORT (BEAR trend only: closed 4H close < EMA233):
      30m short-liquidation candle (short_liq_z >= 1.75) closes ABOVE +1.0 SD UTC-day VWAP
      -> wait up to W=6..12 closed 5m bars for a 5m close BELOW the 30m liq candle's LOW -> enter SHORT at next 5m open.
      SL = 30m liq candle HIGH + 0.1*ATR (min 1.0% floor). TP = 2.0R / 3.0R / 4.0R (SL-first exact 5m replay).
  - LONG (BULL trend only: closed 4H close > EMA233):
      Vice versa: 30m long-liq candle (long_liq_z >= 1.75) closes BELOW -1.0 SD UTC-day VWAP
      -> 5m close ABOVE 30m liq candle's HIGH -> enter LONG.
  - Also test BOTH:
      (a) FADE (short-liq > +1SD -> SHORT, long-liq < -1SD -> LONG) along 4H EMA233 trend
      (b) WITHOUT trend filter (counter+with)
      (c) Z>=2.0, SD>=1.0 vs SD>=1.5 vs SD>=2.0
      (d) Exact 12bp base vs 24bp + 0.15R adverse-stop stress; IS < 2026-06-01 vs OOS >= 2026-06-01 UTC.
"""
from __future__ import annotations

import json
import math
import pathlib
import sys
import time
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from coinglass_live_3058.engine import RAY1D_D60_SYMS

D30 = ROOT / "historical_data" / "cryptohft_agg_liq" / "30M"
D5 = ROOT / "historical_data" / "cryptohft_agg_liq" / "5M"
D4H = ROOT / "historical_data" / "cryptohft_agg_liq" / "4H"
OUT = ROOT / "research" / "out_study_30m_liq_1sd_5m_bos.json"
OOS_TS = int(pd.Timestamp("2026-06-01T00:00:00Z").timestamp())


def posmed_z_fast(x: np.ndarray, win: int = 288) -> np.ndarray:
    """Strictly causal log1p positive-only Z-score matching ray_tracker (window excludes current bar)."""
    n = len(x)
    y = np.log1p(np.maximum(0.0, np.where(np.isfinite(x), x, 0.0)))
    out = np.full(n, np.nan, dtype=np.float64)
    if n <= win:
        return out
    cs = np.concatenate(([0.0], np.cumsum(y)))
    cs2 = np.concatenate(([0.0], np.cumsum(y * y)))
    s1 = cs[win:n] - cs[:n - win]
    s2 = cs2[win:n] - cs2[:n - win]
    mu = s1 / win
    var = np.maximum(0.0, s2 / win - mu * mu)
    sd = np.maximum(0.15, np.sqrt(var))
    out[win:] = (y[win:] - mu) / sd
    return out


def utc_day_vwap_sd(ts: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray, qv: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Strictly causal UTC-day cumulative VWAP and volume-weighted SD at bar close."""
    tp = (h + l + c) / 3.0
    v = np.maximum(0.0, np.where(np.isfinite(qv), qv, 0.0))
    dk = ts // 86400
    n = len(ts)
    vw = np.full(n, np.nan)
    sd = np.full(n, np.nan)
    cur_d = -1
    sv = sp = sp2 = 0.0
    for i in range(n):
        if dk[i] != cur_d:
            cur_d = dk[i]
            sv = sp = sp2 = 0.0
        vi = float(v[i])
        tpi = float(tp[i])
        sv += vi
        sp += vi * tpi
        sp2 += vi * tpi * tpi
        if sv > 0.0:
            m = sp / sv
            vw[i] = m
            sd[i] = math.sqrt(max(0.0, sp2 / sv - m * m))
    return vw, sd


def sim_trade_5m(op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, idx: int, side: int, sl: float, tp_r: float, max_bars: int = 576) -> tuple[float, float, int]:
    """Exact 5M SL-first replay starting at next 5m open `idx`. Returns (base_r, stress_r, exit_idx)."""
    n = len(op)
    if idx >= n:
        return math.nan, math.nan, idx
    ep = float(op[idx])
    dist = abs(ep - sl)
    if not (ep > 0 and dist > 0):
        return math.nan, math.nan, idx
    tp = ep + side * tp_r * dist
    stop_hit = False
    exit_px = float(cl[min(n - 1, idx + max_bars - 1)])
    end_i = min(n, idx + max_bars)
    xi = end_i - 1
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
    gross_r = side * (exit_px - ep) / dist
    cost_r_12 = (0.0012 * ep) / dist
    r_base = gross_r - cost_r_12
    r_str = gross_r - 2.0 * cost_r_12 - (0.15 if stop_hit else 0.0)
    return r_base, r_str, xi


def summarize(df: pd.DataFrame, label: str) -> dict:
    if len(df) == 0:
        return {"label": label, "n": 0}
    iso = df[df["ts"] < OOS_TS]
    oos = df[df["ts"] >= OOS_TS]
    def _m(sub: pd.DataFrame) -> dict:
        if len(sub) == 0:
            return {"n": 0, "wr": 0.0, "base_r": 0.0, "str_r": 0.0, "pf_b": 0.0, "pf_s": 0.0}
        b = sub["rb"].to_numpy()
        s = sub["rs"].to_numpy()
        pfb = float(b[b > 0].sum() / abs(b[b < 0].sum())) if (b < 0).any() else 99.0
        pfs = float(s[s > 0].sum() / abs(s[s < 0].sum())) if (s < 0).any() else 99.0
        return {
            "n": len(sub), "wr": round(float((b > 0).mean() * 100.0), 1),
            "base_r": round(float(b.sum()), 1), "str_r": round(float(s.sum()), 1),
            "avg_str": round(float(s.mean()), 3),
            "pf_b": round(pfb, 2), "pf_s": round(pfs, 2),
        }
    return {"label": label, "is": _m(iso), "oos": _m(oos), "all": _m(df)}


def main() -> None:
    t0 = time.time()
    syms = sorted(s for s in RAY1D_D60_SYMS if (D30 / f"{s}.parquet").exists() and (D5 / f"{s}.parquet").exists() and (D4H / f"{s}.parquet").exists())
    print(f"Scanning {len(syms)} D60 symbols on 30M+5M+4H...", flush=True)
    trades_all: list[dict] = []
    for sym in syms:
        d30 = pd.read_parquet(D30 / f"{sym}.parquet", columns=["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd"])
        d5 = pd.read_parquet(D5 / f"{sym}.parquet", columns=["ts", "open", "high", "low", "close"])
        d4 = pd.read_parquet(D4H / f"{sym}.parquet", columns=["ts", "close"])
        if len(d30) < 500 or len(d5) < 2000 or len(d4) < 250:
            continue
        t30 = d30["ts"].to_numpy(np.int64)
        h30 = d30["high"].to_numpy(np.float64)
        l30 = d30["low"].to_numpy(np.float64)
        c30 = d30["close"].to_numpy(np.float64)
        qv30 = d30["qvol"].to_numpy(np.float64)
        sz = posmed_z_fast(d30["short_liq_usd"].to_numpy(np.float64), 288)
        lz = posmed_z_fast(d30["long_liq_usd"].to_numpy(np.float64), 288)
        vw, sd = utc_day_vwap_sd(t30, h30, l30, c30, qv30)
        # Strictly causal closed 4H EMA233 mapped to 30m close
        t4 = d4["ts"].to_numpy(np.int64) + 14400
        e4 = d4["close"].ewm(span=233, adjust=False).mean().to_numpy(np.float64)
        idx4 = np.searchsorted(t4, t30 + 1800, side="right") - 1
        tr_bear = np.zeros(len(t30), dtype=bool)
        tr_bull = np.zeros(len(t30), dtype=bool)
        ok4 = idx4 >= 233
        tr_bear[ok4] = c30[ok4] < e4[idx4[ok4]]
        tr_bull[ok4] = c30[ok4] > e4[idx4[ok4]]

        t5 = d5["ts"].to_numpy(np.int64)
        o5 = d5["open"].to_numpy(np.float64)
        h5 = d5["high"].to_numpy(np.float64)
        l5 = d5["low"].to_numpy(np.float64)
        c5 = d5["close"].to_numpy(np.float64)

        # Find 30m liquidation candles closing outside ±1.0 SD VWAP (bar open time t30[i], close time t30[i]+1800)
        sd_ok = np.isfinite(vw) & np.isfinite(sd) & (sd > 0)
        short_sig = sd_ok & np.isfinite(sz) & (sz >= 1.75) & (c30 > vw + sd)
        long_sig = sd_ok & np.isfinite(lz) & (lz >= 1.75) & (c30 < vw - sd)

        last_s = last_l = -1
        for side_lbl, mask, side_i, z_arr in (("S", short_sig, -1, sz), ("L", long_sig, 1, lz)):
            idxs = np.flatnonzero(mask)
            for i in idxs:
                # Avoid overlapping identical spike cluster within 4 bars (2h)
                if side_i < 0 and (i - last_s) < 4:
                    continue
                if side_i > 0 and (i - last_l) < 4:
                    continue
                t_close = int(t30[i]) + 1800
                p5_start = int(np.searchsorted(t5, t_close, side="left"))
                if p5_start >= len(t5) - 2:
                    continue
                trig_i = -1
                bos_win = 12  # up to 60 min (12 closed 5m bars) for 5m BOS
                for k in range(p5_start, min(len(t5) - 1, p5_start + bos_win)):
                    if side_i < 0 and c5[k] < l30[i]:
                        trig_i = k
                        break
                    if side_i > 0 and c5[k] > h30[i]:
                        trig_i = k
                        break
                if trig_i < 0:
                    continue
                ep_i = trig_i + 1
                ep_est = float(o5[ep_i])
                sl = float(h30[i]) * 1.0005 if side_i < 0 else float(l30[i]) * 0.9995
                if (side_i < 0 and sl <= ep_est) or (side_i > 0 and sl >= ep_est):
                    continue
                sl_pct = abs(sl - ep_est) / ep_est * 100.0
                if sl_pct < 0.35 or sl_pct > 8.0:
                    continue
                if side_i < 0:
                    last_s = i
                else:
                    last_l = i
                z_val = float(z_arr[i])
                sd_mult = float(abs(c30[i] - vw[i]) / sd[i])
                trend_ok = bool(tr_bear[i]) if side_i < 0 else bool(tr_bull[i])
                for tp_r in (2.0, 3.0):
                    rb, rs, _ = sim_trade_5m(o5, h5, l5, c5, ep_i, side_i, sl, tp_r, max_bars=576)
                    if math.isfinite(rb):
                        trades_all.append({
                            "sym": sym, "ts": int(t5[ep_i]), "side": side_lbl,
                            "trend_ok": trend_ok, "z": z_val, "sd_mult": sd_mult,
                            "sl_pct": sl_pct, "tp_r": tp_r, "rb": rb, "rs": rs,
                        })

    df = pd.DataFrame(trades_all)
    print(f"Total raw signals (tp 2R+3R): {len(df)} ({time.time()-t0:.1f}s)", flush=True)
    rows = []
    for tp_r in (2.0, 3.0):
        dt = df[df["tp_r"] == tp_r]
        specs = [
            (f"TP{int(tp_r)}R_ALL_TREND", dt[dt["trend_ok"]]),
            (f"TP{int(tp_r)}R_SHORT_BEAR", dt[(dt["side"] == "S") & dt["trend_ok"]]),
            (f"TP{int(tp_r)}R_LONG_BULL", dt[(dt["side"] == "L") & dt["trend_ok"]]),
            (f"TP{int(tp_r)}R_SHORT_BEAR_SL1", dt[(dt["side"] == "S") & dt["trend_ok"] & (dt["sl_pct"] >= 1.0)]),
            (f"TP{int(tp_r)}R_SHORT_BEAR_Z2_SD15", dt[(dt["side"] == "S") & dt["trend_ok"] & (dt["z"] >= 2.0) & (dt["sd_mult"] >= 1.5)]),
            (f"TP{int(tp_r)}R_LONG_BULL_Z2_SD15", dt[(dt["side"] == "L") & dt["trend_ok"] & (dt["z"] >= 2.0) & (dt["sd_mult"] >= 1.5)]),
            (f"TP{int(tp_r)}R_ALL_NOTREND", dt),
        ]
        for lbl, sub in specs:
            s = summarize(sub, lbl)
            rows.append(s)
            if s["n"] if "n" in s else s["all"]["n"] > 0:
                print(
                    f"  {lbl:28s} | IS N={s['is']['n']:4d} B={s['is']['base_r']:+6.1f} S={s['is']['str_r']:+6.1f} PF={s['is']['pf_s']:.2f} | "
                    f"OOS N={s['oos']['n']:4d} B={s['oos']['base_r']:+6.1f} S={s['oos']['str_r']:+6.1f} PF={s['oos']['pf_s']:.2f} avg={s['oos']['avg_str']:+.3f}R",
                    flush=True,
                )
    OUT.write_text(json.dumps({"elapsed_s": round(time.time() - t0, 1), "syms": len(syms), "results": rows}, indent=2), encoding="utf-8")
    print(f"SAVED -> {OUT}", flush=True)


if __name__ == "__main__":
    main()
