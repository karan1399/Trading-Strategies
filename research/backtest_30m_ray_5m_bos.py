"""Causal 407-asset backtest: 30m Ray Rejection + Liq-Z > 1.75 -> 5m BOS Confirmation (L & S).

Matches user's LINKUSDT 2026-12-28 07:30Z (13:00 IST) setup:
  - 30m candle sweeps/touches unbreached 1D Naked Ray (+/- 0.15%) and closes back on safe side
    with 30m posmed_log1p_z > 1.75 (win=288).
  - Arms 5m Watch:
      LONG  (at 1D Support):    trigger = 5m CLOSE > 30m candle HIGH; invalidate if 5m close < 30m LOW.
      SHORT (at 1D Resistance): trigger = 5m CLOSE < 30m candle LOW;  invalidate if 5m close > 30m HIGH.
  - Entry at NEXT 5m bar OPEN; SL = 30m sweep wick extreme +/- 0.25 * ATR14_30m; 2.0R & 3.0R Fixed TP.
  - Exact 5m intrabar SL-first replay, 8h funding, 12bp/24bp RT, IS < 2026-06-01 vs OOS >= 2026-06-01.
  - Matched No-Liq controls, 4H EMA233 regime splits, day-clustered t-stat, and Poison-after-T test.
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

OUT_JSON = pathlib.Path(__file__).resolve().parent / "out_30m_ray_5m_bos.json"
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

    seen: set[tuple[str, int, int, int]] = set()
    cooldown: dict[tuple[str, int], int] = {}
    trades: list[dict[str, Any]] = []

    def try_trigger(vname: str, side: int, bos_lvl: float, inv_lvl: float, i30: int, ttl_5m: int, atr_i: float, regime: str):
        t_start = int(ts[i30]) + 1800  # first 5M bar strictly AFTER 30m candle closes
        cd_key = (vname, side)
        if t_start <= cooldown.get(cd_key, -1):
            return
        j0 = int(np.searchsorted(ts5, t_start, side="left"))
        if j0 >= n5 - 1 or abs(int(ts5[j0]) - t_start) > 600:
            return
        end_j = min(n5 - 1, j0 + ttl_5m)
        for j in range(j0, end_j):
            cj = float(cl5[j])
            if side == 1:
                if cj < inv_lvl:
                    return
                if cj > bos_lvl:
                    entry_ts = int(ts5[j + 1])
                    sl_px = inv_lvl - bt.SL_PAD_ATR * atr_i
                    r2 = bt.replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, 1, sl_px, 2.0, max_hold_sec)
                    r3 = bt.replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, 1, sl_px, 3.0, max_hold_sec)
                    if r2 and r3:
                        cooldown[cd_key] = entry_ts + 4 * 3600
                        trades.append({
                            "v": vname, "sym": sym, "side": "L", "reg": regime,
                            "ts": entry_ts, "oos": int(entry_ts >= bt.SPLIT_TS),
                            "r2": r2[0], "r2s": r2[1], "r3": r3[0], "r3s": r3[1],
                        })
                    return
            else:
                if cj > inv_lvl:
                    return
                if cj < bos_lvl:
                    entry_ts = int(ts5[j + 1])
                    sl_px = inv_lvl + bt.SL_PAD_ATR * atr_i
                    r2 = bt.replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, -1, sl_px, 2.0, max_hold_sec)
                    r3 = bt.replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, -1, sl_px, 3.0, max_hold_sec)
                    if r2 and r3:
                        cooldown[cd_key] = entry_ts + 4 * 3600
                        trades.append({
                            "v": vname, "sym": sym, "side": "S", "reg": regime,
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
        e = ema4h[i]
        regime = ("BULL" if cl[i] > e else "BEAR") if math.isfinite(e) else "NA"
        hi_i, lo_i, ci = float(hi[i]), float(lo[i]), float(cl[i])
        atr_i = float(atr[i]) if math.isfinite(atr[i]) and atr[i] > 0 else max(hi_i - lo_i, 1e-12)

        for ray in sup_rays:
            lvl, rdk = ray["lvl"], ray["dk"]
            if lo_i <= lvl * (1.0 + bt.TOL_PCT) and ci > lvl:
                zl = zl_cache.get(i)
                if zl is None:
                    zl = bt.posmed_z_at(llq, i, bt.WIN_30M, bt.MIN_HIST_30M)
                    zl_cache[i] = zl
                for vname, zmin, ttl5 in (
                    ("M5_Z175_T12", 1.75, 12),
                    ("M5_Z175_T24", 1.75, 24),
                    ("M5_Z125_T24", 1.25, 24),
                    ("M5_NOLIQ_T24", -99.0, 24),
                ):
                    if zl > zmin and (vname, 1, dk, rdk) not in seen:
                        seen.add((vname, 1, dk, rdk))
                        try_trigger(vname, 1, hi_i, lo_i, i, ttl5, atr_i, regime)

        for ray in res_rays:
            lvl, rdk = ray["lvl"], ray["dk"]
            if hi_i >= lvl * (1.0 - bt.TOL_PCT) and ci < lvl:
                zs = zs_cache.get(i)
                if zs is None:
                    zs = bt.posmed_z_at(slq, i, bt.WIN_30M, bt.MIN_HIST_30M)
                    zs_cache[i] = zs
                for vname, zmin, ttl5 in (
                    ("M5_Z175_T12", 1.75, 12),
                    ("M5_Z175_T24", 1.75, 24),
                    ("M5_Z125_T24", 1.25, 24),
                    ("M5_NOLIQ_T24", -99.0, 24),
                ):
                    if zs > zmin and (vname, -1, dk, rdk) not in seen:
                        seen.add((vname, -1, dk, rdk))
                        try_trigger(vname, -1, lo_i, hi_i, i, ttl5, atr_i, regime)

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
                print(f"POISON5_FAIL sym={sym} cut={cut}")
                return False
            for xa, xb in zip(a, b):
                max_diff = max(max_diff, abs(xa[3] - xb[3]), abs(xa[4] - xb[4]))
    print(f"POISON5_PASS syms={len(syms)} cuts={len(cuts)} max_diff={max_diff:.6f}")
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
        print(f"\n=== 30M RAY REJECT + LIQ-Z -> 5M BOS ({rlbl}, 12bp/24bp RT + Funding) ===")
        print(f"{'VARIANT':<15} {'SIDE':<4} {'REG':<4} {'N':>5} {'WR%':>5} {'PF':>5} {'AVG':>8} {'TOT':>8} {'IS':>7} {'OOS':>7} {'STR24':>7} {'dayT':>6} {'MAJ32_Tot':>9}")
        blk: dict[str, Any] = {}
        for v in ("M5_Z175_T12", "M5_Z175_T24", "M5_Z125_T24", "M5_NOLIQ_T24"):
            rows = by_v.get(v, [])
            for side, reg_f in (("ALL", None), ("S", None), ("L", None), ("S", "BEAR"), ("S", "BULL"), ("L", "BULL"), ("L", "BEAR")):
                sub = [x for x in rows if (side == "ALL" or x["side"] == side) and (reg_f is None or x["reg"] == reg_f)]
                if not sub:
                    continue
                s = bt.summarize(sub, rkey)
                df = pd.DataFrame(sub)
                df["day"] = pd.to_datetime(df["ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
                dm = df.groupby("day")[rkey].mean().values
                dsd = float(dm.std(ddof=1)) if len(dm) > 5 else 0.0
                dt_stat = (float(dm.mean()) / (dsd / math.sqrt(len(dm)))) if dsd > 0 else 0.0
                maj = df[df["sym"].isin(MAJORS32)]
                mtot = float(maj[rkey].sum()) if len(maj) else 0.0
                s["day_t"] = round(dt_stat, 2)
                s["maj32_tot"] = round(mtot, 1)
                s["maj32_n"] = int(len(maj))
                blk[f"{v}|{side}|{reg_f or 'ALL'}"] = s
                print(f"{v:<15} {side:<4} {(reg_f or 'ALL'):<4} {s['n']:>5} {s['wr']:>5.1f} {s['pf']:>5.2f} {s['avg']:>+8.4f} {s['tot']:>+8.1f} {s['is_tot']:>+7.1f} {s['oos_tot']:>+7.1f} {s['str_tot']:>+7.1f} {dt_stat:>+6.2f} {mtot:>+9.1f}")
        out[rlbl] = blk
    OUT_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"Saved -> {OUT_JSON}")


if __name__ == "__main__":
    main()
