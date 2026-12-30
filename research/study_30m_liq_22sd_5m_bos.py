"""Causal 5M Backtest: 30m Liq Candle TOUCHES ±2.2 SD UTC-day VWAP -> 5m BOS (along 4H EMA233 trend & unfiltered).

Also tests ±2.0 / ±2.2 / ±2.5 / ±3.0 SD, Z>=1.75 vs Z>=2.0, SL>=1.0%, TP 2R/3R/5R,
and wick-rejection (close back inside 2.0 SD) under exact 12bp base vs 24bp + 0.15R stress.
IS < 2026-06-01 UTC | OOS >= 2026-06-01 UTC.
"""
from __future__ import annotations

import json, math, pathlib, sys, time
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from coinglass_live_3058.engine import RAY1D_D60_SYMS
from research.study_30m_liq_1sd_5m_bos import D30, D5, D4H, OOS_TS, posmed_z_fast, utc_day_vwap_sd, sim_trade_5m

OUT = ROOT / "research" / "out_study_30m_liq_22sd_5m_bos.json"


def summarize(sub: pd.DataFrame, lbl: str) -> dict:
    def _m(d: pd.DataFrame) -> dict:
        if len(d) == 0:
            return {"n": 0, "wr": 0.0, "base_r": 0.0, "str_r": 0.0, "avg_s": 0.0, "pf_b": 0.0, "pf_s": 0.0}
        b = d["rb"].to_numpy()
        s = d["rs"].to_numpy()
        pfb = float(b[b > 0].sum() / abs(b[b < 0].sum())) if (b < 0).any() else 99.0
        pfs = float(s[s > 0].sum() / abs(s[s < 0].sum())) if (s < 0).any() else 99.0
        return {
            "n": len(d), "wr": round(float((b > 0).mean() * 100.0), 1),
            "base_r": round(float(b.sum()), 1), "str_r": round(float(s.sum()), 1),
            "avg_s": round(float(s.mean()), 3),
            "pf_b": round(pfb, 2), "pf_s": round(pfs, 2),
        }
    return {"label": lbl, "is": _m(sub[sub["ts"] < OOS_TS]), "oos": _m(sub[sub["ts"] >= OOS_TS]), "all": _m(sub)}


def main() -> None:
    t0 = time.time()
    syms = sorted(s for s in RAY1D_D60_SYMS if (D30 / f"{s}.parquet").exists() and (D5 / f"{s}.parquet").exists() and (D4H / f"{s}.parquet").exists())
    rows_out: list[dict] = []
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
        # Strictly causal closed 4H EMA233
        t4 = d4["ts"].to_numpy(np.int64) + 14400
        e4 = d4["close"].ewm(span=233, adjust=False).mean().to_numpy(np.float64)
        idx4 = np.searchsorted(t4, t30 + 1800, side="right") - 1
        ok4 = idx4 >= 233
        tr_bear = np.zeros(len(t30), dtype=bool)
        tr_bull = np.zeros(len(t30), dtype=bool)
        tr_bear[ok4] = c30[ok4] < e4[idx4[ok4]]
        tr_bull[ok4] = c30[ok4] > e4[idx4[ok4]]

        t5 = d5["ts"].to_numpy(np.int64)
        o5 = d5["open"].to_numpy(np.float64)
        h5 = d5["high"].to_numpy(np.float64)
        l5 = d5["low"].to_numpy(np.float64)
        c5 = d5["close"].to_numpy(np.float64)

        sd_ok = np.isfinite(vw) & np.isfinite(sd) & (sd > 0)
        # Trigger candidates: ANY 30m liq (Z>=1.75) whose WICK/HIGH touches >= +2.0 SD (or LOW <= -2.0 SD)
        s_mask = sd_ok & np.isfinite(sz) & (sz >= 1.75) & (h30 >= vw + 2.0 * sd)
        l_mask = sd_ok & np.isfinite(lz) & (lz >= 1.75) & (l30 <= vw - 2.0 * sd)

        last_s = last_l = -1
        for side_lbl, mask, side_i, z_arr in (("S", s_mask, -1, sz), ("L", l_mask, 1, lz)):
            for i in np.flatnonzero(mask):
                if side_i < 0 and (i - last_s) < 4:
                    continue
                if side_i > 0 and (i - last_l) < 4:
                    continue
                t_close = int(t30[i]) + 1800
                p5_start = int(np.searchsorted(t5, t_close, side="left"))
                if p5_start >= len(t5) - 2:
                    continue
                trig_i = -1
                for k in range(p5_start, min(len(t5) - 1, p5_start + 12)):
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
                touch_sd = float(((h30[i] - vw[i]) if side_i < 0 else (vw[i] - l30[i])) / sd[i])
                rej_in = bool(c30[i] < vw[i] + 2.0 * sd[i]) if side_i < 0 else bool(c30[i] > vw[i] - 2.0 * sd[i])
                trend_ok = bool(tr_bear[i]) if side_i < 0 else bool(tr_bull[i])
                for tp_r in (2.0, 3.0, 5.0):
                    rb, rs, _ = sim_trade_5m(o5, h5, l5, c5, ep_i, side_i, sl, tp_r, max_bars=576)
                    if math.isfinite(rb):
                        rows_out.append({
                            "sym": sym, "ts": int(t5[ep_i]), "side": side_lbl, "trend_ok": trend_ok,
                            "z": float(z_arr[i]), "touch_sd": touch_sd, "rej_in": rej_in,
                            "sl_pct": sl_pct, "tp_r": tp_r, "rb": rb, "rs": rs,
                        })

    df = pd.DataFrame(rows_out)
    print(f"Scanned {len(syms)} D60 syms | {len(df)} rows ({time.time()-t0:.1f}s)", flush=True)
    res = []
    for tp_r in (2.0, 3.0, 5.0):
        dt = df[df["tp_r"] == tp_r]
        specs = [
            (f"TP{int(tp_r)}R_TOUCH22_ALL_TREND", dt[dt["trend_ok"] & (dt["touch_sd"] >= 2.2)]),
            (f"TP{int(tp_r)}R_TOUCH22_S_BEAR", dt[(dt["side"] == "S") & dt["trend_ok"] & (dt["touch_sd"] >= 2.2)]),
            (f"TP{int(tp_r)}R_TOUCH22_L_BULL", dt[(dt["side"] == "L") & dt["trend_ok"] & (dt["touch_sd"] >= 2.2)]),
            (f"TP{int(tp_r)}R_TOUCH22_S_BEAR_SL1", dt[(dt["side"] == "S") & dt["trend_ok"] & (dt["touch_sd"] >= 2.2) & (dt["sl_pct"] >= 1.0)]),
            (f"TP{int(tp_r)}R_TOUCH22_S_BEAR_Z2_SL1", dt[(dt["side"] == "S") & dt["trend_ok"] & (dt["touch_sd"] >= 2.2) & (dt["z"] >= 2.0) & (dt["sl_pct"] >= 1.0)]),
            (f"TP{int(tp_r)}R_TOUCH22_S_BEAR_REJ", dt[(dt["side"] == "S") & dt["trend_ok"] & (dt["touch_sd"] >= 2.2) & dt["rej_in"] & (dt["sl_pct"] >= 1.0)]),
            (f"TP{int(tp_r)}R_TOUCH25_S_BEAR_SL1", dt[(dt["side"] == "S") & dt["trend_ok"] & (dt["touch_sd"] >= 2.5) & (dt["sl_pct"] >= 1.0)]),
            (f"TP{int(tp_r)}R_TOUCH30_S_BEAR_SL1", dt[(dt["side"] == "S") & dt["trend_ok"] & (dt["touch_sd"] >= 3.0) & (dt["sl_pct"] >= 1.0)]),
            (f"TP{int(tp_r)}R_TOUCH22_ALL_NOTREND", dt[dt["touch_sd"] >= 2.2]),
        ]
        for lbl, sub in specs:
            s = summarize(sub, lbl)
            res.append(s)
            if s["all"]["n"] > 0:
                print(
                    f"  {lbl:32s} | IS N={s['is']['n']:4d} B={s['is']['base_r']:+6.1f} S={s['is']['str_r']:+6.1f} PF={s['is']['pf_s']:.2f} | "
                    f"OOS N={s['oos']['n']:4d} B={s['oos']['base_r']:+6.1f} S={s['oos']['str_r']:+6.1f} PF={s['oos']['pf_s']:.2f} avg={s['oos']['avg_s']:+.3f}R",
                    flush=True,
                )
    OUT.write_text(json.dumps({"elapsed_s": round(time.time() - t0, 1), "syms": len(syms), "results": res}, indent=2), encoding="utf-8")
    print(f"SAVED -> {OUT}", flush=True)


if __name__ == "__main__":
    main()
