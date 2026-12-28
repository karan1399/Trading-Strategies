"""Causal 407-asset backtest: 1D-Ray Liquidation Candle ORB (`5M close` vs `30M close`).

Unifies Rejection + Breach models into one ORB box `[lo30, hi30]` at any unbreached 1D Naked Ray:
  - Setup candle `i30`: 30m bar touches/crosses an unbreached 1D Naked Ray (`lo <= lvl*(1+tol) and hi >= lvl*(1-tol)`)
    with 30m `max(posmed_z(long_liq), posmed_z(short_liq)) > z_min` (win=288).
  - ORB range = `[lo30, hi30]`.
  - Variants tested side-by-side with matched No-Liq controls:
      ORB5_Z175_T24 : first completed 5M close > hi30 (LONG) or < lo30 (SHORT) within 24 x 5m (2h); entry = next 5m open.
      ORB5_Z175_T48 : same within 48 x 5m (4h).
      ORB5_Z125_T24 : same with Z > 1.25.
      ORB5_NOLIQ_T24: matched No-Liq 5M ORB control.
      ORB30_Z175_4B : first completed 30M close > hi30 (LONG) or < lo30 (SHORT) within 4 x 30m (2h); entry = next 30m open.
      ORB30_Z175_8B : same within 8 x 30m (4h).
      ORB30_NOLIQ_8B: matched No-Liq 30M ORB control.
  - SL = opposite ORB extreme +/- 0.25 * ATR14_30m; 2.0R and 3.0R Fixed TP; exact 5m SL-first replay + 8h funding + 12bp/24bp RT.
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

OUT_JSON = pathlib.Path(__file__).resolve().parent / "out_30m_ray_5m_orb.json"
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

    seen: set[tuple[str, int, int]] = set()
    cooldown: dict[str, int] = {}
    trades: list[dict[str, Any]] = []

    def classify_outcome(ray_kind: str, candle_mode: str, side_int: int) -> str:
        # SUP + L or RES + S -> REV; SUP + S or RES + L -> CONT
        is_rev = (ray_kind == "SUP" and side_int == 1) or (ray_kind == "RES" and side_int == -1)
        return f"{candle_mode}_{'REV' if is_rev else 'CONT'}"

    def trigger_orb_5m(
        vname: str, i30: int, ttl_5m: int, hi_i: float, lo_i: float, atr_i: float,
        regime: str, ray_kind: str, candle_mode: str, zmax: float,
    ) -> None:
        t_start = int(ts[i30]) + 1800
        if t_start <= cooldown.get(vname, -1):
            return
        j0 = int(np.searchsorted(ts5, t_start, side="left"))
        if j0 >= n5 - 1 or abs(int(ts5[j0]) - t_start) > 600:
            return
        end_j = min(n5 - 1, j0 + ttl_5m)
        for j in range(j0, end_j):
            cj = float(cl5[j])
            if cj > hi_i:
                side_int = 1
                sl_px = lo_i - bt.SL_PAD_ATR * atr_i
            elif cj < lo_i:
                side_int = -1
                sl_px = hi_i + bt.SL_PAD_ATR * atr_i
            else:
                continue
            entry_ts = int(ts5[j + 1])
            r2 = bt.replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, side_int, sl_px, 2.0, max_hold_sec)
            r3 = bt.replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, side_int, sl_px, 3.0, max_hold_sec)
            if r2 and r3:
                cooldown[vname] = entry_ts + 4 * 3600
                trades.append({
                    "v": vname, "sym": sym, "side": "L" if side_int == 1 else "S", "reg": regime,
                    "ray": ray_kind, "cmode": candle_mode,
                    "path": classify_outcome(ray_kind, candle_mode, side_int),
                    "zmax": round(zmax, 2),
                    "ts": entry_ts, "oos": int(entry_ts >= bt.SPLIT_TS),
                    "r2": r2[0], "r2s": r2[1], "r3": r3[0], "r3s": r3[1],
                })
            return

    def trigger_orb_30m(
        vname: str, i30: int, ttl_30m: int, hi_i: float, lo_i: float, atr_i: float,
        regime: str, ray_kind: str, candle_mode: str, zmax: float,
    ) -> None:
        t_start = int(ts[i30]) + 1800
        if t_start <= cooldown.get(vname, -1):
            return
        end_k = min(n - 1, i30 + 1 + ttl_30m)
        for k in range(i30 + 1, end_k):
            ck = float(cl[k])
            if ck > hi_i:
                side_int = 1
                sl_px = lo_i - bt.SL_PAD_ATR * atr_i
            elif ck < lo_i:
                side_int = -1
                sl_px = hi_i + bt.SL_PAD_ATR * atr_i
            else:
                continue
            entry_ts = int(ts[k + 1])
            r2 = bt.replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, side_int, sl_px, 2.0, max_hold_sec)
            r3 = bt.replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, side_int, sl_px, 3.0, max_hold_sec)
            if r2 and r3:
                cooldown[vname] = entry_ts + 4 * 3600
                trades.append({
                    "v": vname, "sym": sym, "side": "L" if side_int == 1 else "S", "reg": regime,
                    "ray": ray_kind, "cmode": candle_mode,
                    "path": classify_outcome(ray_kind, candle_mode, side_int),
                    "zmax": round(zmax, 2),
                    "ts": entry_ts, "oos": int(entry_ts >= bt.SPLIT_TS),
                    "r2": r2[0], "r2s": r2[1], "r3": r3[0], "r3s": r3[1],
                })
            return

    for i in range(bt.WIN_30M + 2, n - 2):
        if qvol24[i] < bt.MIN_QVOL24:
            continue
        dk = int(day_keys[i])
        st = daily_states.get(dk)
        if st is None:
            continue
        res_rays, sup_rays, _side_px = st
        hi_i, lo_i, ci = float(hi[i]), float(lo[i]), float(cl[i])
        if hi_i <= lo_i:
            continue

        # Find closest touched/crossed unbreached 1D ray (both REJECT and BREACH)
        best_ray: tuple[float, str, float, int, str] | None = None
        for r in sup_rays:
            lvl, rdk = float(r["lvl"]), int(r["dk"])
            if lo_i <= lvl * (1.0 + bt.TOL_PCT) and hi_i >= lvl * (1.0 - bt.TOL_PCT):
                cmode = "REJECT" if ci > lvl else "BREACH"
                dist = abs(ci - lvl)
                if best_ray is None or dist < best_ray[0]:
                    best_ray = (dist, "SUP", lvl, rdk, cmode)
        for r in res_rays:
            lvl, rdk = float(r["lvl"]), int(r["dk"])
            if hi_i >= lvl * (1.0 - bt.TOL_PCT) and lo_i <= lvl * (1.0 + bt.TOL_PCT):
                cmode = "REJECT" if ci < lvl else "BREACH"
                dist = abs(ci - lvl)
                if best_ray is None or dist < best_ray[0]:
                    best_ray = (dist, "RES", lvl, rdk, cmode)
        if best_ray is None:
            continue

        _, ray_kind, _lvl, rdk, cmode = best_ray
        zl = zl_cache.get(i)
        if zl is None:
            zl = bt.posmed_z_at(llq, i, bt.WIN_30M, bt.MIN_HIST_30M)
            zl_cache[i] = zl
        zs = zs_cache.get(i)
        if zs is None:
            zs = bt.posmed_z_at(slq, i, bt.WIN_30M, bt.MIN_HIST_30M)
            zs_cache[i] = zs
        zmax = max(zl if math.isfinite(zl) else -99.0, zs if math.isfinite(zs) else -99.0)

        e = ema4h[i]
        regime = ("BULL" if ci > e else "BEAR") if math.isfinite(e) else "NA"
        atr_i = float(atr[i]) if math.isfinite(atr[i]) and atr[i] > 0 else max(hi_i - lo_i, 1e-12)

        for vname, mode_tf, zmin, ttl in (
            ("ORB5_Z175_T24", "5M", 1.75, 24),
            ("ORB5_Z175_T48", "5M", 1.75, 48),
            ("ORB5_Z125_T24", "5M", 1.25, 24),
            ("ORB5_NOLIQ_T24", "5M", -99.0, 24),
            ("ORB30_Z175_4B", "30M", 1.75, 4),
            ("ORB30_Z175_8B", "30M", 1.75, 8),
            ("ORB30_NOLIQ_8B", "30M", -99.0, 8),
        ):
            if zmax > zmin and (vname, dk, rdk) not in seen:
                seen.add((vname, dk, rdk))
                if mode_tf == "5M":
                    trigger_orb_5m(vname, i, ttl, hi_i, lo_i, atr_i, regime, ray_kind, cmode, zmax)
                else:
                    trigger_orb_30m(vname, i, ttl, hi_i, lo_i, atr_i, regime, ray_kind, cmode, zmax)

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
                print(f"POISON_ORB_FAIL sym={sym} cut={cut}")
                return False
            for xa, xb in zip(a, b):
                max_diff = max(max_diff, abs(xa[3] - xb[3]), abs(xa[4] - xb[4]))
    print(f"POISON_ORB_PASS syms={len(syms)} cuts={len(cuts)} max_diff={max_diff:.6f}")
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

    def _row_stats(sub: list[dict[str, Any]], rkey: str) -> dict[str, Any]:
        s = bt.summarize(sub, rkey)
        df = pd.DataFrame(sub)
        df["day"] = pd.to_datetime(df["ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
        dm = df.groupby("day")[rkey].mean().values
        dsd = float(dm.std(ddof=1)) if len(dm) > 5 else 0.0
        dt_stat = (float(dm.mean()) / (dsd / math.sqrt(len(dm)))) if dsd > 0 else 0.0
        maj = df[df["sym"].isin(MAJORS32)]
        s["day_t"] = round(dt_stat, 2)
        s["maj32_tot"] = round(float(maj[rkey].sum()) if len(maj) else 0.0, 1)
        s["maj32_n"] = int(len(maj))
        return s

    out: dict[str, Any] = {}
    variants = ("ORB5_Z175_T24", "ORB5_Z175_T48", "ORB5_Z125_T24", "ORB5_NOLIQ_T24", "ORB30_Z175_4B", "ORB30_Z175_8B", "ORB30_NOLIQ_8B")
    for rkey, rlbl in (("r2", "2.0R"), ("r3", "3.0R")):
        print(f"\n=== UNIFIED 1D-RAY LIQ ORB: 5M vs 30M ({rlbl}, 12bp/24bp RT + Funding) ===")
        print(f"{'VARIANT':<15} {'SLICE':<14} {'N':>5} {'WR%':>5} {'PF':>5} {'AVG':>8} {'TOT':>8} {'IS':>7} {'OOS':>7} {'STR24':>7} {'dayT':>6} {'MAJ32':>7}")
        blk: dict[str, Any] = {}
        for v in variants:
            rows = by_v.get(v, [])
            slices = [
                ("ALL", lambda x: True),
                ("S|ALL", lambda x: x["side"] == "S"),
                ("L|ALL", lambda x: x["side"] == "L"),
                ("S|BEAR", lambda x: x["side"] == "S" and x["reg"] == "BEAR"),
                ("S|BULL", lambda x: x["side"] == "S" and x["reg"] == "BULL"),
                ("L|BULL", lambda x: x["side"] == "L" and x["reg"] == "BULL"),
                ("L|BEAR", lambda x: x["side"] == "L" and x["reg"] == "BEAR"),
                ("REJ_REV", lambda x: x["path"] == "REJECT_REV"),
                ("REJ_CONT", lambda x: x["path"] == "REJECT_CONT"),
                ("BRK_CONT", lambda x: x["path"] == "BREACH_CONT"),
                ("BRK_REV", lambda x: x["path"] == "BREACH_REV"),
                ("S|BEAR|REJ", lambda x: x["side"] == "S" and x["reg"] == "BEAR" and x["cmode"] == "REJECT"),
                ("S|BEAR|BRK", lambda x: x["side"] == "S" and x["reg"] == "BEAR" and x["cmode"] == "BREACH"),
            ]
            for sname, pred in slices:
                sub = [x for x in rows if pred(x)]
                if len(sub) < 20:
                    continue
                s = _row_stats(sub, rkey)
                blk[f"{v}|{sname}"] = s
                print(f"{v:<15} {sname:<14} {s['n']:>5} {s['wr']:>5.1f} {s['pf']:>5.2f} {s['avg']:>+8.4f} {s['tot']:>+8.1f} {s['is_tot']:>+7.1f} {s['oos_tot']:>+7.1f} {s['str_tot']:>+7.1f} {s['day_t']:>+6.2f} {s['maj32_tot']:>+7.1f}")
        out[rlbl] = blk
    OUT_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"Saved -> {OUT_JSON}")


if __name__ == "__main__":
    main()
