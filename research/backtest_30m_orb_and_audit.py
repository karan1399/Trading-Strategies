"""Setup C (ORB on 30m Liq-Z break candle: Continuation + Reversal) + Adversarial Audit for Setup B.

User hypothesis (XRPUSDT 30m 2026-12-28 07:00Z / 12:30 IST):
  When a 30m Liq-Z candle (|Z| > 1.75, win=288) breaches a 1D naked ray, box its [Low, High]:
    - 30m close ABOVE ORB High -> LONG  (SUP break: reversal BOS; RES break: continuation)
    - 30m close BELOW ORB Low  -> SHORT (SUP break: continuation;  RES break: reversal BOS)

Includes:
  - Exact 5M intrabar SL-first replay, 12bp/24bp RT + 8h funding.
  - Matched No-Liq control for Setup C (same ORB box without Z > 1.75).
  - Poison-after-T check (`--poison-check`) asserting 0.0 diff.
  - Full adversarial audit (day-clustered t-stat & active Sharpe, quarterly breakdown,
    top-3 symbol share, top-3 days share, Majors32 subset) for BOTH Setup B winners and Setup C.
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

OUT_JSON = pathlib.Path(__file__).resolve().parent / "out_30m_orb_and_audit.json"
MAJORS32 = frozenset({
    "BTC", "ETH", "SOL", "XRP", "BNB", "ADA", "DOGE", "LINK", "AVAX", "DOT", "NEAR", "LTC",
    "UNI", "SUI", "APT", "ARB", "OP", "ATOM", "TIA", "INJ", "AAVE", "TON", "TRX", "BCH",
    "ETC", "FIL", "HBAR", "ALGO", "XLM", "VET", "ICP", "STX",
})


def _run_setup_c_symbol(sym: str, df30: pd.DataFrame, df5: pd.DataFrame, max_ts: int | None = None) -> list[dict[str, Any]]:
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
    op5 = df5["open"].values.astype(np.float64)
    hi5 = df5["high"].values.astype(np.float64)
    lo5 = df5["low"].values.astype(np.float64)
    cl5 = df5["close"].values.astype(np.float64)
    fund5 = df5["fund_bp"].values.astype(np.float64) if "fund_bp" in df5.columns else np.zeros(len(ts5), dtype=np.float64)

    z_l_cache: dict[int, float] = {}
    z_s_cache: dict[int, float] = {}

    def get_zl(idx: int) -> float:
        v = z_l_cache.get(idx)
        if v is None:
            v = bt.posmed_z_at(llq, idx, bt.WIN_30M, bt.MIN_HIST_30M)
            z_l_cache[idx] = v
        return v

    def get_zs(idx: int) -> float:
        v = z_s_cache.get(idx)
        if v is None:
            v = bt.posmed_z_at(slq, idx, bt.WIN_30M, bt.MIN_HIST_30M)
            z_s_cache[idx] = v
        return v

    # Armed ORB boxes per filter ("Z175", "NOLIQ")
    # Each box: {hi, lo, brk_side (-1=SUP broke down, +1=RES broke up), exp, grp}
    armed: dict[str, list[dict[str, Any]]] = {"Z175": [], "NOLIQ": []}
    seen: set[tuple[str, int, int, int]] = set()
    cooldown: dict[tuple[str, int], int] = {}
    trades: list[dict[str, Any]] = []
    day_keys = (ts // 86400) * 86400
    max_hold_sec = bt.MAX_HOLD_30M * 1800

    def rec(vname: str, side: int, i: int, sl_px: float, regime: str):
        if i + 1 >= n:
            return
        ck = (vname, side)
        if i <= cooldown.get(ck, -999):
            return
        entry_ts = int(ts[i + 1])
        r2 = bt.replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, side, sl_px, 2.0, max_hold_sec)
        if r2 is None:
            return
        r3 = bt.replay_5m(ts5, op5, hi5, lo5, cl5, fund5, entry_ts, side, sl_px, 3.0, max_hold_sec)
        if r3 is None:
            return
        cooldown[ck] = i + 8
        trades.append({
            "v": vname,
            "sym": sym,
            "side": "L" if side == 1 else "S",
            "reg": regime,
            "ts": entry_ts,
            "oos": int(entry_ts >= bt.SPLIT_TS),
            "r2": r2[0], "r2s": r2[1],
            "r3": r3[0], "r3s": r3[1],
        })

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
        hi_i, lo_i, ci = hi[i], lo[i], cl[i]
        atr_i = atr[i] if math.isfinite(atr[i]) and atr[i] > 0 else max(hi_i - lo_i, 1e-12)

        # 1) Resolve armed ORB boxes
        for grp in ("Z175", "NOLIQ"):
            wlist = armed[grp]
            if not wlist:
                continue
            nxt = []
            for w in wlist:
                if i > w["exp"]:
                    continue
                if ci > w["hi"]:
                    # Break above ORB High -> LONG
                    kind = "CONT" if w["brk_side"] == 1 else "REV"
                    rec(f"C_{grp}_{kind}", 1, i, w["lo"] - bt.SL_PAD_ATR * atr_i, regime)
                    continue
                if ci < w["lo"]:
                    # Break below ORB Low -> SHORT
                    kind = "CONT" if w["brk_side"] == -1 else "REV"
                    rec(f"C_{grp}_{kind}", -1, i, w["hi"] + bt.SL_PAD_ATR * atr_i, regime)
                    continue
                nxt.append(w)
            armed[grp] = nxt

        # 2) Arm new ORB boxes on first 30m break of a 1D ray
        prev_cl = cl[i - 1]
        for ray in sup_rays:
            lvl, rdk = ray["lvl"], ray["dk"]
            if prev_cl >= lvl and ci < lvl:
                zl = get_zl(i)
                for grp, zmin in (("Z175", 1.75), ("NOLIQ", -99.0)):
                    skey = (grp, -1, dk, rdk)
                    if skey not in seen and zl > zmin:
                        seen.add(skey)
                        armed[grp].append({"hi": float(hi_i), "lo": float(lo_i), "brk_side": -1, "exp": i + bt.TTL_BARS})
        for ray in res_rays:
            lvl, rdk = ray["lvl"], ray["dk"]
            if prev_cl <= lvl and ci > lvl:
                zs = get_zs(i)
                for grp, zmin in (("Z175", 1.75), ("NOLIQ", -99.0)):
                    skey = (grp, 1, dk, rdk)
                    if skey not in seen and zs > zmin:
                        seen.add(skey)
                        armed[grp].append({"hi": float(hi_i), "lo": float(lo_i), "brk_side": 1, "exp": i + bt.TTL_BARS})

    return trades


def _worker_both(sym: str) -> list[dict[str, Any]]:
    p30 = bt.DATA_30M / f"{sym}.parquet"
    p5 = bt.DATA_5M / f"{sym}.parquet"
    if not (p30.exists() and p5.exists()):
        return []
    cols30 = ["ts", "open", "high", "low", "close", "qvol", "long_liq_usd", "short_liq_usd"]
    cols5 = ["ts", "open", "high", "low", "close", "fund_bp"]
    try:
        df30 = pd.read_parquet(p30, columns=cols30)
        df5 = pd.read_parquet(p5, columns=cols5)
    except Exception:
        return []
    out = _run_setup_c_symbol(sym, df30, df5)
    for t in bt._run_symbol_variants(sym, df30, df5):
        if t["v"] in ("B_Z175_PREV", "B_Z175_SW3", "B_Z175_LIQ", "B_NOLIQ_PREV", "B_NOLIQ_SW3", "BASE_RAND"):
            out.append(t)
    return out


def poison_check_c() -> bool:
    syms = ["BTC", "ETH", "SOL", "XRP", "LINK"]
    cuts = [
        int(datetime.datetime(2025, 12, 1, tzinfo=datetime.timezone.utc).timestamp()),
        int(datetime.datetime(2026, 4, 1, tzinfo=datetime.timezone.utc).timestamp()),
        int(datetime.datetime(2026, 8, 1, tzinfo=datetime.timezone.utc).timestamp()),
    ]
    cols30 = ["ts", "open", "high", "low", "close", "qvol", "long_liq_usd", "short_liq_usd"]
    cols5 = ["ts", "open", "high", "low", "close", "fund_bp"]
    max_diff = 0.0
    for sym in syms:
        df30 = pd.read_parquet(bt.DATA_30M / f"{sym}.parquet", columns=cols30)
        df5 = pd.read_parquet(bt.DATA_5M / f"{sym}.parquet", columns=cols5)
        full = _run_setup_c_symbol(sym, df30, df5)
        for cut in cuts:
            d30p, d5p = df30.copy(), df5.copy()
            for c in ("open", "high", "low", "close", "qvol", "long_liq_usd", "short_liq_usd"):
                d30p.loc[d30p["ts"] > cut, c] = float("nan")
            for c in ("open", "high", "low", "close", "fund_bp"):
                d5p.loc[d5p["ts"] > cut, c] = 999999.0
            pois = _run_setup_c_symbol(sym, d30p, d5p)
            safe_ts = cut - bt.MAX_HOLD_30M * 1800 - 3600
            a = [(t["v"], t["side"], t["ts"], round(t["r2"], 8), round(t["r3"], 8)) for t in full if t["ts"] <= safe_ts]
            b = [(t["v"], t["side"], t["ts"], round(t["r2"], 8), round(t["r3"], 8)) for t in pois if t["ts"] <= safe_ts]
            if a != b:
                print(f"POISON_C_FAIL sym={sym} cut={cut} len_a={len(a)} len_b={len(b)}")
                return False
            for xa, xb in zip(a, b):
                max_diff = max(max_diff, abs(xa[3] - xb[3]), abs(xa[4] - xb[4]))
    print(f"POISON_C_PASS syms={len(syms)} cuts={len(cuts)} max_diff={max_diff:.6f}")
    return True


def audit_block(label: str, sub: list[dict[str, Any]], rkey: str = "r3") -> dict[str, Any]:
    if not sub:
        return {"n": 0}
    df = pd.DataFrame(sub)
    df["day"] = pd.to_datetime(df["ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
    df["qtr"] = pd.to_datetime(df["ts"], unit="s", utc=True).dt.to_period("Q").astype(str)
    daily = df.groupby("day")[rkey].agg(["count", "mean", "sum"])
    dm = daily["mean"].values
    d_sd = float(dm.std(ddof=1)) if len(dm) > 5 else 0.0
    d_t = (float(dm.mean()) / (d_sd / math.sqrt(len(dm)))) if d_sd > 0 else 0.0
    d_sh = (float(dm.mean()) / d_sd) * math.sqrt(365) if d_sd > 0 else 0.0
    tot = float(df[rkey].sum())
    by_sym = df.groupby("sym")[rkey].sum().sort_values(ascending=False)
    top3_s = float(by_sym.head(3).sum())
    top3_d = float(daily["sum"].sort_values(ascending=False).head(3).sum())
    maj = df[df["sym"].isin(MAJORS32)]
    qtrs = {k: {"n": int(v["count"]), "avg": round(float(v["mean"]), 3), "tot": round(float(v["sum"]), 1)} for k, v in df.groupby("qtr")[rkey].agg(["count", "mean", "sum"]).iterrows()}
    print(f"\n=== AUDIT {label} ({rkey}) ===")
    print(f"  n={len(df)} days={len(daily)} WR={(df[rkey]>0).mean()*100:.1f}% Avg={df[rkey].mean():+.4f}R Tot={tot:+.1f}R IS={df[df['oos']==0][rkey].sum():+.1f} OOS={df[df['oos']==1][rkey].sum():+.1f} Str24={df[rkey+'s'].sum():+.1f}R")
    print(f"  DAY-CLUSTERED: avg_day={dm.mean():+.4f}R win_days={(dm>0).mean()*100:.1f}% day_t={d_t:+.2f} ann_Sh(active)={d_sh:+.2f}")
    print(f"  CONC: top3_syms={dict(by_sym.head(3).round(1))} ({top3_s/max(1e-9,abs(tot))*100:.1f}%) | top3_days={top3_d:+.1f}R ({top3_d/max(1e-9,abs(tot))*100:.1f}%)")
    print(f"  QTRS: {qtrs}")
    if len(maj):
        print(f"  MAJORS32: n={len(maj)} WR={(maj[rkey]>0).mean()*100:.1f}% Avg={maj[rkey].mean():+.4f}R Tot={maj[rkey].sum():+.1f}R IS={maj[maj['oos']==0][rkey].sum():+.1f} OOS={maj[maj['oos']==1][rkey].sum():+.1f} Str24={maj[rkey+'s'].sum():+.1f}R")
    return {
        "n": int(len(df)), "days": int(len(daily)),
        "wr": round(float((df[rkey] > 0).mean() * 100.0), 1),
        "avg": round(float(df[rkey].mean()), 4), "tot": round(tot, 1),
        "is_tot": round(float(df[df["oos"] == 0][rkey].sum()), 1),
        "oos_tot": round(float(df[df["oos"] == 1][rkey].sum()), 1),
        "str24": round(float(df[rkey + "s"].sum()), 1),
        "day_avg": round(float(dm.mean()), 4), "day_t": round(d_t, 2), "day_sh": round(d_sh, 2),
        "qtrs": qtrs,
        "maj32": {"n": int(len(maj)), "tot": round(float(maj[rkey].sum()), 1), "avg": round(float(maj[rkey].mean()), 4)} if len(maj) else {},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--poison-check", action="store_true")
    ap.add_argument("--workers", type=int, default=max(2, min(8, os.cpu_count() or 4)))
    args = ap.parse_args()
    if args.poison_check:
        sys.exit(0 if poison_check_c() else 1)

    t0 = time.time()
    syms = sorted(p.stem for p in bt.DATA_30M.glob("*.parquet") if (bt.DATA_5M / p.name).exists())
    print(f"Running Setup C + Setup B Audit across {len(syms)} assets on {args.workers} workers...")
    all_t: list[dict[str, Any]] = []
    with concurrent.futures.ProcessPoolExecutor(max_workers=args.workers) as ex:
        for res in ex.map(_worker_both, syms):
            if res:
                all_t.extend(res)
    print(f"Done in {time.time()-t0:.1f}s | rows={len(all_t)}")

    by_v: dict[str, list[dict[str, Any]]] = {}
    for t in all_t:
        by_v.setdefault(t["v"], []).append(t)

    print("\n=== SETUP C (ORB ON 30M LIQ-Z BREAK CANDLE) — 3.0R & 2.0R ===")
    print(f"{'VARIANT':<16} {'SIDE':<5} {'REG':<5} {'N':>6} {'WR%':>5} {'PF':>5} {'AVG':>8} {'TOT':>8} {'IS':>8} {'OOS':>8} {'STR24':>8} {'SPF':>5}")
    c_summary: dict[str, Any] = {}
    for rkey, rlbl in (("r2", "2.0R"), ("r3", "3.0R")):
        print(f"-- {rlbl} --")
        for v in ("C_Z175_CONT", "C_Z175_REV", "C_NOLIQ_CONT", "C_NOLIQ_REV"):
            rows = by_v.get(v, [])
            for side, reg_f in (("ALL", None), ("S", None), ("L", None), ("S", "BEAR"), ("L", "BULL")):
                sub = [x for x in rows if (side == "ALL" or x["side"] == side) and (reg_f is None or x["reg"] == reg_f)]
                s = bt.summarize(sub, rkey)
                if s["n"] == 0:
                    continue
                c_summary[f"{rlbl}|{v}|{side}|{reg_f or 'ALL'}"] = s
                print(f"{v:<16} {side:<5} {(reg_f or 'ALL'):<5} {s['n']:>6} {s['wr']:>5.1f} {s['pf']:>5.2f} {s['avg']:>+8.4f} {s['tot']:>+8.1f} {s['is_tot']:>+8.1f} {s['oos_tot']:>+8.1f} {s['str_tot']:>+8.1f} {s['str_pf']:>5.2f}")

    audits: dict[str, Any] = {}
    for lbl, v, side, reg in [
        ("B_Z175_PREV|S|BEAR", "B_Z175_PREV", "S", "BEAR"),
        ("B_Z175_SW3|S|BEAR", "B_Z175_SW3", "S", "BEAR"),
        ("B_Z175_LIQ|S|BEAR", "B_Z175_LIQ", "S", "BEAR"),
        ("B_Z175_PREV|S|BULL", "B_Z175_PREV", "S", "BULL"),
        ("B_NOLIQ_PREV|S|BEAR", "B_NOLIQ_PREV", "S", "BEAR"),
        ("C_Z175_CONT|S|BEAR", "C_Z175_CONT", "S", "BEAR"),
        ("C_Z175_REV|S|BEAR", "C_Z175_REV", "S", "BEAR"),
        ("C_Z175_CONT|L|BULL", "C_Z175_CONT", "L", "BULL"),
        ("C_Z175_REV|L|BULL", "C_Z175_REV", "L", "BULL"),
        ("BASE_RAND|S|BEAR", "BASE_RAND", "S", "BEAR"),
    ]:
        sub = [x for x in by_v.get(v, []) if x["side"] == side and x["reg"] == reg]
        audits[lbl] = audit_block(lbl, sub, "r3")

    OUT_JSON.write_text(json.dumps({"setup_c": c_summary, "audits": audits}, indent=2), encoding="utf-8")
    print(f"\nSaved -> {OUT_JSON}")


if __name__ == "__main__":
    main()
