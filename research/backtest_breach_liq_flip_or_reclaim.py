"""Causal 407-asset backtest: SOLUSDT Breach-Liquidation Dual Resolution Model.

When a 30m Liquidation candle `i0` (`Z > 1.75` or `1.25` or `No-Liq` control) closes past an unbreached 1D Naked Ray:
  - Broken SUP (`cl[i0] < lvl` with Long-Liq Z > zmin): box = `[breach_lo, breach_hi]`.
      1. FLIP_DIRECT   : Before price closes back > `lvl`, first 30m bar touching `lvl*(1-tol)` and closing < `lvl` -> SHORT next open.
      2. FLIP_BEAR     : Same, requiring bearish close / >=30% upper rejection wick -> SHORT next open.
      3. FLIP_5M_BOS   : After that rejection 30m bar `k`, arm 5M Short trigger `< lo[k]` (12 x 5m = 1h) -> SHORT next 5m open.
      4. RECLAIM_30M   : Once price closes back > `lvl`, wait for 30m close > `breach_hi` -> LONG next open (failed-breakdown squeeze).
      5. RECLAIM_5M    : Wait directly on 5M bars for 5m close > `breach_hi` (after reclaiming `lvl`) -> LONG next 5m open.
  - Broken RES (`cl[i0] > lvl` with Short-Liq Z > zmin): exact symmetric mirror (`FLIP_LONG` / `RECLAIM_SHORT`).

Evaluated via exact 5m intrabar SL-first replay, 8h funding, 12bp/24bp RT, IS < 2026-06-01 vs OOS >= 2026-06-01, 4H EMA233 regime, and Poison-after-T.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import math
import os
import pathlib
import sys
import time
from typing import Any

import numpy as np
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import backtest_30m_retest_and_bos as bt

OUT_JSON = pathlib.Path(__file__).resolve().parent / "out_breach_liq_flip_reclaim.json"
MAJORS32 = frozenset({
    "BTC", "ETH", "SOL", "XRP", "BNB", "ADA", "DOGE", "LINK", "AVAX", "DOT", "NEAR", "LTC",
    "UNI", "SUI", "APT", "ARB", "OP", "ATOM", "TIA", "INJ", "AAVE", "TON", "TRX", "BCH",
    "ETC", "FIL", "HBAR", "ALGO", "XLM", "VET", "ICP", "STX",
})


def _run_sym(sym: str, df30: pd.DataFrame, df5: pd.DataFrame, max_ts: int | None = None) -> list[dict[str, Any]]:
    ts = df30["ts"].values.astype(np.int64)
    if max_ts is not None:
        df30 = df30.loc[ts <= max_ts]
        ts = df30["ts"].values.astype(np.int64)
    n = len(ts)
    if n < bt.WIN_30M + 500:
        return []

    op = df30["open"].values.astype(np.float64)
    hi = df30["high"].values.astype(np.float64)
    lo = df30["low"].values.astype(np.float64)
    cl = df30["close"].values.astype(np.float64)
    qv = df30["qvol"].values.astype(np.float64)
    llq = np.nan_to_num(df30["long_liq_usd"].values.astype(np.float64), nan=0.0)
    slq = np.nan_to_num(df30["short_liq_usd"].values.astype(np.float64), nan=0.0)

    qv_cs = np.concatenate(([0.0], np.cumsum(np.nan_to_num(qv, nan=0.0))))
    qvol24 = np.zeros(n, dtype=np.float64)
    qvol24[48:] = qv_cs[48:-1] - qv_cs[:-49]

    atr = bt.wilder_atr14(hi, lo, cl)
    ema4h = bt.causal_4h_ema233(ts, cl)
    daily_states = bt.build_daily_state_map(ts, hi, lo, cl, llq, slq)
    if not daily_states:
        return []

    ts5 = df5["ts"].values.astype(np.int64)
    if max_ts is not None:
        df5 = df5.loc[ts5 <= max_ts]
        ts5 = df5["ts"].values.astype(np.int64)
    n5 = len(ts5)
    op5 = df5["open"].values.astype(np.float64)
    hi5 = df5["high"].values.astype(np.float64)
    lo5 = df5["low"].values.astype(np.float64)
    cl5 = df5["close"].values.astype(np.float64)
    fund5 = df5["fund_bp"].values.astype(np.float64) if "fund_bp" in df5.columns else np.zeros(n5, dtype=np.float64)

    zl_cache: dict[int, float] = {}
    zs_cache: dict[int, float] = {}
    day_keys = (ts // 86400) * 86400
    max_hold_sec = bt.MAX_HOLD_30M * 1800

    # Active watch lists per mode track up to 16h (32 bars) forward from breach candle i0
    watches: list[dict[str, Any]] = []
    seen_brk: set[tuple[str, str, int, int]] = set()
    cooldown: dict[tuple[str, str], int] = {}
    trades: list[dict[str, Any]] = []

    def emit_trade(vname: str, side_s: str, entry_ts: int, sl_px: float, regime: str, z_orig: float) -> None:
        cd_k = (vname, side_s)
        if entry_ts <= cooldown.get(cd_k, -1):
            return
        si = 1 if side_s == "L" else -1
        r2 = bt.replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, si, sl_px, 2.0, max_hold_sec)
        r3 = bt.replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, si, sl_px, 3.0, max_hold_sec)
        if r2 and r3:
            cooldown[cd_k] = entry_ts + 4 * 3600
            trades.append({
                "v": vname, "sym": sym, "side": side_s, "reg": regime, "z0": round(z_orig, 2),
                "ts": entry_ts, "oos": int(entry_ts >= bt.SPLIT_TS),
                "r2": r2[0], "r2s": r2[1], "r3": r3[0], "r3s": r3[1],
            })

    def scan_5m_bos(branch: str, side_s: str, t_start: int, ttl_5m: int, trig_px: float, inv_px: float, sl_px: float, regime: str, z_orig: float) -> None:
        j0 = int(np.searchsorted(ts5, t_start, side="left"))
        if j0 >= n5 - 1 or abs(int(ts5[j0]) - t_start) > 600:
            return
        end_j = min(n5 - 1, j0 + ttl_5m)
        for j in range(j0, end_j):
            cj = float(cl5[j])
            if side_s == "L":
                if cj < inv_px:
                    return
                if cj > trig_px:
                    emit_trade(branch, "L", int(ts5[j + 1]), sl_px, regime, z_orig)
                    return
            else:
                if cj > inv_px:
                    return
                if cj < trig_px:
                    emit_trade(branch, "S", int(ts5[j + 1]), sl_px, regime, z_orig)
                    return

    for i in range(bt.WIN_30M + 2, n - 2):
        if qvol24[i] < bt.MIN_QVOL24:
            continue
        dk = int(day_keys[i])
        st = daily_states.get(dk)
        if st is None:
            continue
        res_rays, sup_rays, _side_px = st
        oi, hi_i, lo_i, ci = float(op[i]), float(hi[i]), float(lo[i]), float(cl[i])
        rng = max(hi_i - lo_i, 1e-12)
        atr_i = float(atr[i]) if math.isfinite(atr[i]) and atr[i] > 0 else rng
        e = ema4h[i]
        regime = ("BULL" if ci > e else "BEAR") if math.isfinite(e) else "NA"

        # 1) Advance active Breach watches
        next_w = []
        for w in watches:
            if i > w["exp_i"]:
                continue
            lvl = w["lvl"]
            btype = w["btype"]  # "SUP_BRK" or "RES_BRK"
            ztag = w["ztag"]
            z0 = w["z0"]

            if btype == "SUP_BRK":
                if ci > lvl and not w["reclaimed"]:
                    w["reclaimed"] = True
                    # Once reclaimed back above lvl on 30m, test RECLAIM_5M from next bar for up to 16x5m
                    if not w["did_reclaim5"]:
                        w["did_reclaim5"] = True
                        scan_5m_bos(f"REC5_{ztag}", "L", int(ts[i]) + 1800, 18, w["brk_hi"], w["brk_lo"], w["brk_lo"] - bt.SL_PAD_ATR * w["atr0"], regime, z0)
                if w["reclaimed"]:
                    if ci > w["brk_hi"] and not w["did_reclaim30"]:
                        w["did_reclaim30"] = True
                        emit_trade(f"REC30_{ztag}", "L", int(ts[i + 1]), w["brk_lo"] - bt.SL_PAD_ATR * w["atr0"], regime, z0)
                        continue
                else:
                    # Still below broken SUP: check pullback retest touching lvl from below
                    if hi_i >= lvl * (1.0 - bt.TOL_PCT) and ci < lvl and not w["did_flip"]:
                        w["did_flip"] = True
                        sl_f = hi_i + bt.SL_PAD_ATR * atr_i
                        emit_trade(f"FLIP_DIR_{ztag}", "S", int(ts[i + 1]), sl_f, regime, z0)
                        up_wick = (hi_i - max(oi, ci)) / rng
                        if ci <= oi or up_wick >= 0.30:
                            emit_trade(f"FLIP_BEAR_{ztag}", "S", int(ts[i + 1]), sl_f, regime, z0)
                        scan_5m_bos(f"FLIP_5M_{ztag}", "S", int(ts[i]) + 1800, 12, lo_i, hi_i, sl_f, regime, z0)
                        continue
            else:  # RES_BRK (price broke above 1D RES)
                if ci < lvl and not w["reclaimed"]:
                    w["reclaimed"] = True
                    if not w["did_reclaim5"]:
                        w["did_reclaim5"] = True
                        scan_5m_bos(f"REC5_{ztag}", "S", int(ts[i]) + 1800, 18, w["brk_lo"], w["brk_hi"], w["brk_hi"] + bt.SL_PAD_ATR * w["atr0"], regime, z0)
                if w["reclaimed"]:
                    if ci < w["brk_lo"] and not w["did_reclaim30"]:
                        w["did_reclaim30"] = True
                        emit_trade(f"REC30_{ztag}", "S", int(ts[i + 1]), w["brk_hi"] + bt.SL_PAD_ATR * w["atr0"], regime, z0)
                        continue
                else:
                    if lo_i <= lvl * (1.0 + bt.TOL_PCT) and ci > lvl and not w["did_flip"]:
                        w["did_flip"] = True
                        sl_f = lo_i - bt.SL_PAD_ATR * atr_i
                        emit_trade(f"FLIP_DIR_{ztag}", "L", int(ts[i + 1]), sl_f, regime, z0)
                        dn_wick = (min(oi, ci) - lo_i) / rng
                        if ci >= oi or dn_wick >= 0.30:
                            emit_trade(f"FLIP_BEAR_{ztag}", "L", int(ts[i + 1]), sl_f, regime, z0)
                        scan_5m_bos(f"FLIP_5M_{ztag}", "L", int(ts[i]) + 1800, 12, hi_i, lo_i, sl_f, regime, z0)
                        continue
            next_w.append(w)
        watches = next_w

        # 2) Detect new Breach Liquidation candles on unbreached 1D rays
        prev_c = float(cl[i - 1])
        for r in sup_rays:
            lvl, rdk = float(r["lvl"]), int(r["dk"])
            if prev_c >= lvl > ci:
                zl = zl_cache.get(i)
                if zl is None:
                    zl = bt.posmed_z_at(llq, i, bt.WIN_30M, bt.MIN_HIST_30M)
                    zl_cache[i] = zl
                for ztag, zmin in (("Z175", 1.75), ("Z125", 1.25), ("NOLIQ", -99.0)):
                    if (zl > zmin or zmin < 0) and (ztag, "SUP_BRK", dk, rdk) not in seen_brk:
                        seen_brk.add((ztag, "SUP_BRK", dk, rdk))
                        watches.append({
                            "ztag": ztag, "btype": "SUP_BRK", "lvl": lvl,
                            "brk_hi": hi_i, "brk_lo": lo_i, "atr0": atr_i,
                            "z0": float(zl) if math.isfinite(zl) else 0.0,
                            "reclaimed": False, "did_flip": False,
                            "did_reclaim30": False, "did_reclaim5": False,
                            "exp_i": i + 32,
                        })
        for r in res_rays:
            lvl, rdk = float(r["lvl"]), int(r["dk"])
            if prev_c <= lvl < ci:
                zs = zs_cache.get(i)
                if zs is None:
                    zs = bt.posmed_z_at(slq, i, bt.WIN_30M, bt.MIN_HIST_30M)
                    zs_cache[i] = zs
                for ztag, zmin in (("Z175", 1.75), ("Z125", 1.25), ("NOLIQ", -99.0)):
                    if (zs > zmin or zmin < 0) and (ztag, "RES_BRK", dk, rdk) not in seen_brk:
                        seen_brk.add((ztag, "RES_BRK", dk, rdk))
                        watches.append({
                            "ztag": ztag, "btype": "RES_BRK", "lvl": lvl,
                            "brk_hi": hi_i, "brk_lo": lo_i, "atr0": atr_i,
                            "z0": float(zs) if math.isfinite(zs) else 0.0,
                            "reclaimed": False, "did_flip": False,
                            "did_reclaim30": False, "did_reclaim5": False,
                            "exp_i": i + 32,
                        })

    return trades


def _worker(sym: str) -> list[dict[str, Any]]:
    p30 = bt.DATA_30M / f"{sym}.parquet"
    p5 = bt.DATA_5M / f"{sym}.parquet"
    if not (p30.exists() and p5.exists()):
        return []
    try:
        df30 = pd.read_parquet(p30, columns=["ts", "open", "high", "low", "close", "qvol", "long_liq_usd", "short_liq_usd"])
        df5 = pd.read_parquet(p5, columns=["ts", "open", "high", "low", "close", "fund_bp"])
    except Exception:
        return []
    return _run_sym(sym, df30, df5)


def poison_check() -> bool:
    syms = ["BTC", "ETH", "SOL", "LINK", "DOGE"]
    cuts = [
        int(datetime.datetime(2025, 12, 1, tzinfo=datetime.timezone.utc).timestamp()),
        int(datetime.datetime(2026, 4, 1, tzinfo=datetime.timezone.utc).timestamp()),
        int(datetime.datetime(2026, 8, 1, tzinfo=datetime.timezone.utc).timestamp()),
    ]
    max_diff = 0.0
    for sym in syms:
        df30 = pd.read_parquet(bt.DATA_30M / f"{sym}.parquet", columns=["ts", "open", "high", "low", "close", "qvol", "long_liq_usd", "short_liq_usd"])
        df5 = pd.read_parquet(bt.DATA_5M / f"{sym}.parquet", columns=["ts", "open", "high", "low", "close", "fund_bp"])
        full = _run_sym(sym, df30, df5)
        for cut in cuts:
            d30p, d5p = df30.copy(), df5.copy()
            for c in ("open", "high", "low", "close", "qvol", "long_liq_usd", "short_liq_usd"):
                d30p.loc[d30p["ts"] > cut, c] = float("nan")
            for c in ("open", "high", "low", "close", "fund_bp"):
                d5p.loc[d5p["ts"] > cut, c] = 999999.0
            pois = _run_sym(sym, d30p, d5p)
            safe_ts = cut - bt.MAX_HOLD_30M * 1800 - 3600
            a = [(t["v"], t["side"], t["ts"], round(t["r2"], 8), round(t["r3"], 8)) for t in full if t["ts"] <= safe_ts]
            b = [(t["v"], t["side"], t["ts"], round(t["r2"], 8), round(t["r3"], 8)) for t in pois if t["ts"] <= safe_ts]
            if a != b:
                print(f"POISON_FLIP_FAIL sym={sym} cut={cut}")
                return False
            for xa, xb in zip(a, b):
                max_diff = max(max_diff, abs(xa[3] - xb[3]), abs(xa[4] - xb[4]))
    print(f"POISON_FLIP_PASS syms={len(syms)} cuts={len(cuts)} max_diff={max_diff:.6f}")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--poison-check", action="store_true")
    ap.add_argument("--workers", type=int, default=max(2, min(8, os.cpu_count() or 4)))
    args = ap.parse_args()
    if args.poison_check:
        sys.exit(0 if poison_check() else 1)

    t0 = time.time()
    syms = sorted(p.stem for p in bt.DATA_30M.glob("*.parquet") if (bt.DATA_5M / p.name).exists())
    all_t: list[dict[str, Any]] = []
    with concurrent.futures.ProcessPoolExecutor(max_workers=args.workers) as ex:
        for res in ex.map(_worker, syms):
            if res:
                all_t.extend(res)
    print(f"Done {len(syms)} assets in {time.time()-t0:.1f}s | rows={len(all_t)}")

    by_v: dict[str, list[dict[str, Any]]] = {}
    for t in all_t:
        by_v.setdefault(t["v"], []).append(t)

    out: dict[str, Any] = {}
    for rkey, rlbl in (("r2", "2.0R"), ("r3", "3.0R")):
        print(f"\n=== SOL BREACH-LIQ S/R-FLIP vs RECLAIM-BOS ({rlbl}, 12bp/24bp RT + Funding) ===")
        print(f"{'VARIANT':<16} {'SLICE':<8} {'N':>5} {'WR%':>5} {'PF':>5} {'AVG':>8} {'TOT':>8} {'IS':>7} {'OOS':>7} {'STR24':>7} {'dayT':>6} {'Maj':>7}")
        blk: dict[str, Any] = {}
        for v in sorted(by_v.keys()):
            rows = by_v[v]
            for sname, pred in (
                ("ALL", lambda x: True),
                ("S|ALL", lambda x: x["side"] == "S"),
                ("L|ALL", lambda x: x["side"] == "L"),
                ("S|BEAR", lambda x: x["side"] == "S" and x["reg"] == "BEAR"),
                ("S|BULL", lambda x: x["side"] == "S" and x["reg"] == "BULL"),
                ("L|BULL", lambda x: x["side"] == "L" and x["reg"] == "BULL"),
                ("L|BEAR", lambda x: x["side"] == "L" and x["reg"] == "BEAR"),
            ):
                sub = [x for x in rows if pred(x)]
                if len(sub) < 15:
                    continue
                s = bt.summarize(sub, rkey)
                df = pd.DataFrame(sub)
                df["day"] = pd.to_datetime(df["ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
                dm = df.groupby("day")[rkey].mean().values
                dsd = float(dm.std(ddof=1)) if len(dm) > 5 else 0.0
                dt_stat = (float(dm.mean()) / (dsd / math.sqrt(len(dm)))) if dsd > 0 else 0.0
                maj = df[df["sym"].isin(MAJORS32)]
                s["day_t"] = round(dt_stat, 2)
                s["maj32_tot"] = round(float(maj[rkey].sum()) if len(maj) else 0.0, 1)
                blk[f"{v}|{sname}"] = s
                if any(k in v for k in ("Z175", "NOLIQ")):
                    print(f"{v:<16} {sname:<8} {s['n']:>5} {s['wr']:>5.1f} {s['pf']:>5.2f} {s['avg']:>+8.4f} {s['tot']:>+8.1f} {s['is_tot']:>+7.1f} {s['oos_tot']:>+7.1f} {s['str_tot']:>+7.1f} {dt_stat:>+6.2f} {s['maj32_tot']:>+7.1f}")
        out[rlbl] = blk
    OUT_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"Saved -> {OUT_JSON}")


if __name__ == "__main__":
    main()
