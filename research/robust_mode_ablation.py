"""Empirically test pre-rungs & bucket/wave concurrency caps on live Champion C 90D 48-asset panel.

Strict causal execution:
  - Uses exact live rules: Pure Z>1.75 (win=288), VolZ>=1.5, Fund>=0bp (fail-open if missing),
    wick >= VWAP + 1.1*SD, 30m BOS < spike low, TTL 6h (EQ 3h), R0b > 18%, StructSL [2.0,4.5]*ATR14,
    TP 6.0R, CHAND_3.25ATR (start 2.0R, floor +0.35R, minStep 0.15R), BTC30 <= +0.8%, factor-twin dedup.
  - Cost stress: 10bp RT fee + 0.10R adverse stop slippage on every stop-out.
  - Splits chronologically IS (< 2026-11-07) / OOS (>= 2026-11-07), also reports excl-top-day R!
"""
from __future__ import annotations

import glob
import math
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
CG_DIR = REPO / "historical_data" / "coinglass_real_90d"
CTX_DIR = REPO / "historical_data" / "cryptohft_agg_liq" / "context"

EQ_TRADFI = {"NVDA", "GOOGL", "INTC", "MSTR", "QQQ", "TQQQ", "SPCX"}
CRYPTO_MAJ = {"BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "LTC", "BCH", "TRX"}
METALS = {"XAU", "XAG", "PAXG"}
ENERGY = {"CL", "BZ"}
TWINS = {"XAU": "GOLD", "PAXG": "GOLD", "CL": "OIL", "BZ": "OIL"}
SPLIT_TS = int(pd.Timestamp("2026-11-07T00:00:00Z").timestamp())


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


def posmed_z_vec(arr: np.ndarray, win: int = 288) -> np.ndarray:
    n = len(arr)
    out = np.full(n, np.nan)
    for i in range(win, n):
        cur = arr[i]
        if cur <= 0:
            continue
        h = arr[i - win:i]
        pos = h[h > 0]
        if len(pos) < 10:
            continue
        med = float(np.median(pos))
        if med <= 0:
            continue
        y = np.log1p(h / med)
        sd = max(0.15, float(np.std(y)))
        out[i] = (math.log1p(cur / med) - float(np.mean(y))) / sd
    return out


def compute_atr14(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray) -> np.ndarray:
    n = len(cl)
    tr = np.zeros(n)
    tr[0] = hi[0] - lo[0]
    for i in range(1, n):
        tr[i] = max(hi[i] - lo[i], abs(hi[i] - cl[i - 1]), abs(lo[i] - cl[i - 1]))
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


def load_signals() -> tuple[list[dict[str, Any]], dict[str, pd.DataFrame]]:
    m30_files = sorted(glob.glob(str(CG_DIR / "*_m30.parquet")))
    # Load BTC 30m ret for BTC30<=+0.8% veto
    btc_ret30: dict[int, float] = {}
    btc_fp = CG_DIR / "BTC_m30.parquet"
    if btc_fp.exists():
        bdf = pd.read_parquet(btc_fp).sort_values("ts").reset_index(drop=True)
        bc = bdf["close"].to_numpy(float)
        bts = bdf["ts"].to_numpy(np.int64)
        for i in range(1, len(bc)):
            if bc[i - 1] > 0:
                btc_ret30[int(bts[i])] = (bc[i] / bc[i - 1] - 1.0) * 100.0

    # Load funding bps from context files
    fund_map: dict[str, dict[int, float]] = {}
    for fp in glob.glob(str(CTX_DIR / "*_ctx_m30.parquet")):
        s = Path(fp).name.replace("_ctx_m30.parquet", "")
        cdf = pd.read_parquet(fp, columns=["ts", "fund_bp"])
        fund_map[s] = dict(zip(cdf["ts"].astype(np.int64), cdf["fund_bp"].astype(float)))

    bars_by_sym: dict[str, pd.DataFrame] = {}
    sigs: list[dict[str, Any]] = []
    for fp in m30_files:
        sym = Path(fp).name.replace("_m30.parquet", "")
        if "backup" in sym.lower():
            continue
        h4_fp = CG_DIR / f"{sym}_h4.parquet"
        if not h4_fp.exists():
            continue
        df = pd.read_parquet(fp).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        h4 = pd.read_parquet(h4_fp).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if len(df) < 350 or len(h4) < 50:
            continue
        bars_by_sym[sym] = df
        ts = df["ts"].to_numpy(np.int64)
        hi = df["high"].to_numpy(float)
        lo = df["low"].to_numpy(float)
        cl = df["close"].to_numpy(float)
        qv = df["qvol"].to_numpy(float) if "qvol" in df.columns else np.ones(len(df))
        s_col = "short_liq_usd" if "short_liq_usd" in df.columns else "short_liq"
        slq = df[s_col].fillna(0.0).to_numpy(float)

        h4_cts = h4["ts"].to_numpy(np.int64) + 14400
        h4_e233 = compute_ema(h4["close"].to_numpy(float), 233)
        atr = compute_atr14(hi, lo, cl)
        sz = posmed_z_vec(slq, 288)
        lqv = np.log1p(np.maximum(0.0, qv))
        vz = np.full(len(df), np.nan)
        for i in range(48, len(df)):
            w = lqv[i - 48:i]
            sd = float(np.std(w))
            if sd > 1e-6:
                vz[i] = (lqv[i] - float(np.mean(w))) / sd

        # Daily VWAP causal
        dv = np.zeros(len(df))
        vsd = np.zeros(len(df))
        cd, spv, sp2v, sv = -1, 0.0, 0.0, 0.0
        for i in range(len(df)):
            d = int(ts[i]) // 86400
            if d != cd:
                cd, spv, sp2v, sv = d, 0.0, 0.0, 0.0
            tp3 = (hi[i] + lo[i] + cl[i]) / 3.0
            q = max(0.0, qv[i])
            spv += tp3 * q
            sp2v += tp3 * tp3 * q
            sv += q
            dv[i] = spv / sv if sv > 0 else cl[i]
            vsd[i] = max(0.0, sp2v / sv - dv[i] * dv[i]) ** 0.5 if sv > 0 else 0.0

        f_d = fund_map.get(sym, {})
        max_w = 6 if sym in EQ_TRADFI else 12
        h4_i = -1
        watch = None
        for i in range(288, len(df) - 2):
            t = int(ts[i])
            while h4_i + 1 < len(h4_cts) and h4_cts[h4_i + 1] <= t + 1800:
                h4_i += 1
            e4 = h4_e233[h4_i] if h4_i >= 0 else None
            if e4 is None or e4 <= 0 or cl[i] >= e4:
                watch = None
                continue
            if watch is not None:
                ago = i - watch["idx"]
                if ago > max_w:
                    watch = None
                elif cl[i] < watch["low"] and ago >= 1:
                    r0b_pct = (e4 - cl[i]) / e4
                    br30 = btc_ret30.get(t) if sym != "BTC" else None
                    fb = f_d.get(t)
                    ok_vz = (not np.isnan(vz[i])) and vz[i] >= -0.5
                    ok_f = (fb is None or np.isnan(fb) or fb >= 0.0)
                    # Live R0b: allow when <=18% below 4H EMA233 (skip extreme >18% stretched shorts conservatively here)
                    if ok_vz and ok_f and r0b_pct <= 0.18 and (br30 is None or br30 <= 0.8) and atr[i] > 0:
                        d_st = abs((watch["high"] + 0.25 * atr[i]) - cl[i])
                        sd = max(2.0 * atr[i], min(4.5 * atr[i], d_st))
                        sigs.append({
                            "sym": sym, "bucket": bucket_of(sym), "twin": TWINS.get(sym),
                            "entry_idx": i, "entry_ts": t, "entry_px": cl[i],
                            "sl_orig": cl[i] + sd, "tp_px": cl[i] - 6.0 * sd,
                            "risk": sd, "z": watch["z"], "vz": watch["vz"],
                            "rank": watch["z"] * max(0.5, watch["vz"]),
                        })
                    watch = None
                    continue
            if watch is None and not np.isnan(sz[i]) and sz[i] > 1.75:
                if (not np.isnan(vz[i])) and vz[i] >= 1.5 and vsd[i] > 0 and cl[i] > dv[i] and hi[i] >= dv[i] + 1.1 * vsd[i]:
                    fb = f_d.get(t)
                    if fb is None or np.isnan(fb) or fb >= 0.0:
                        watch = {"idx": i, "low": lo[i], "high": hi[i], "z": float(sz[i]), "vz": float(vz[i])}
    sigs.sort(key=lambda s: (s["entry_ts"], -s["rank"], s["sym"]))
    return sigs, bars_by_sym


def sim_trade(sig: dict[str, Any], df: pd.DataFrame, pre_rungs: tuple[tuple[float, float], ...], max_bars: int = 960) -> tuple[int, float]:
    ts = df["ts"].to_numpy(np.int64)
    hi = df["high"].to_numpy(float)
    lo = df["low"].to_numpy(float)
    cl = df["close"].to_numpy(float)
    atr = compute_atr14(hi, lo, cl)
    i0 = sig["entry_idx"]
    ent = sig["entry_px"]
    risk = sig["risk"]
    sl_cur = sig["sl_orig"]
    tp = sig["tp_px"]
    max_r = 0.0
    cost_r = (0.0010 * ent) / risk
    exit_ts = int(ts[min(len(ts) - 1, i0 + 1)])
    r_out = 0.0

    for j in range(i0 + 1, min(len(df), i0 + 1 + max_bars)):
        exit_ts = int(ts[j])
        # Conservative intra-bar SL check first
        if hi[j] >= sl_cur:
            r_raw = (ent - sl_cur) / risk
            r_out = r_raw - cost_r - 0.10
            return exit_ts, r_out
        if lo[j] <= tp:
            return exit_ts, 6.0 - cost_r
        fav_r = (ent - lo[j]) / risk
        if fav_r > max_r:
            max_r = fav_r
        if max_r < 2.0:
            for trig, lck in pre_rungs:
                if max_r >= trig:
                    cand = ent - lck * risk
                    if cand < sl_cur and cand > cl[j]:
                        sl_cur = cand
                    break
        else:
            best_fav = ent - max_r * risk
            a_j = atr[j] if atr[j] > 0 else risk / 3.0
            cand = min(best_fav + 3.25 * a_j, ent - 0.35 * risk)
            if cand < sl_cur - 0.15 * risk and cand > cl[j]:
                sl_cur = cand
    r_out = (ent - cl[min(len(df) - 1, i0 + max_bars)]) / risk - cost_r
    return exit_ts, r_out


def eval_portfolio(label: str, trades: list[dict[str, Any]], cap: int = 0, alt_cap: int = 0, wave_cap: int = 0) -> None:
    open_list: list[tuple[int, str, str | None, str]] = []  # (exit_ts, sym, twin, bucket)
    wave_cnt: Counter[int] = Counter()
    taken = []
    for t in sorted(trades, key=lambda x: (x["entry_ts"], -x["rank"])):
        open_list = [o for o in open_list if o[0] > t["entry_ts"]]
        if any(o[1] == t["sym"] for o in open_list):
            continue
        if t["twin"] and any(o[2] == t["twin"] for o in open_list):
            continue
        if cap > 0 and len(open_list) >= cap:
            continue
        if alt_cap > 0 and t["bucket"] == "CRYPTO_ALTS" and sum(1 for o in open_list if o[3] == "CRYPTO_ALTS") >= alt_cap:
            continue
        if wave_cap > 0 and wave_cnt[t["entry_ts"]] >= wave_cap:
            continue
        open_list.append((t["exit_ts"], t["sym"], t["twin"], t["bucket"]))
        wave_cnt[t["entry_ts"]] += 1
        taken.append(t)

    if not taken:
        print(f"  {label:30s}: EMPTY")
        return
    rs = np.array([x["r"] for x in taken], dtype=float)
    taken_e = sorted(taken, key=lambda x: x["exit_ts"])
    cum = np.cumsum([x["r"] for x in taken_e])
    peak = np.maximum.accumulate(np.concatenate([[0.0], cum]))[1:]
    mdd = float(np.max(peak - cum)) if len(cum) else 0.0
    gw = float(rs[rs > 0].sum())
    gl = float(abs(rs[rs < 0].sum()))
    pf = gw / gl if gl > 1e-9 else 99.0
    wr = float((rs > 0).mean() * 100.0)
    tot = float(rs.sum())
    is_r = float(sum(x["r"] for x in taken if x["entry_ts"] < SPLIT_TS))
    oos_r = float(sum(x["r"] for x in taken if x["entry_ts"] >= SPLIT_TS))
    by_day: dict[int, float] = {}
    for x in taken:
        d = x["entry_ts"] // 86400
        by_day[d] = by_day.get(d, 0.0) + x["r"]
    top_d_r = max(by_day.values()) if by_day else 0.0
    ex_top = tot - top_d_r
    rdd = tot / mdd if mdd > 0.1 else 99.0
    print(f"  {label:30s} | n={len(taken):3d} WR={wr:4.1f}% tot={tot:+6.1f}R avg={tot/len(taken):+.3f} PF={pf:4.2f} MDD={mdd:4.1f} R/DD={rdd:4.2f} | exTop={ex_top:+6.1f}R | IS={is_r:+5.1f} OOS={oos_r:+5.1f}")


def main() -> None:
    sigs, bars = load_signals()
    print(f"Loaded {len(sigs)} raw Champion C (Pure Z>1.75, VZ>=1.5, Fund>=0bp, 30m BOS) signals across {len(bars)} assets\n")

    print("=== 1. PRE-RUNG ABLATION (10bp + 0.10R SL slip, UNLIM & CAP=6) ===")
    rungs_cfg = [
        ("LIVE (1.75->+0.05,1.50->-0.50)", ((1.75, 0.05), (1.50, -0.50))),
        ("NONE (pure CHAND @2.0R)", ()),
        ("PRE_125_m50 (+1.25->-0.50)", ((1.75, 0.05), (1.25, -0.50))),
        ("PRE_125_m25 (+1.25->-0.25)", ((1.75, 0.05), (1.25, -0.25))),
        ("PRE_100_m50 (+1.00->-0.50)", ((1.75, 0.05), (1.00, -0.50))),
        ("PRE_150_00  (+1.50-> 0.00)", ((1.50, 0.00),)),
    ]
    live_trades = []
    for name, rc in rungs_cfg:
        tr = []
        for s in sigs:
            ex_ts, rv = sim_trade(s, bars[s["sym"]], rc)
            tr.append({**s, "exit_ts": ex_ts, "r": rv})
        if name.startswith("LIVE"):
            live_trades = tr
        eval_portfolio(name + " [C6]", tr, cap=6)

    print("\n=== 2. BUCKET & WAVE CONCURRENCY CAPS (LIVE PRE-RUNGS, 10bp+0.10R) ===")
    eval_portfolio("UNLIM", live_trades, cap=0)
    eval_portfolio("CAP=6 (no bucket/wave cap)", live_trades, cap=6)
    eval_portfolio("CAP=6 + ALTS<=4", live_trades, cap=6, alt_cap=4)
    eval_portfolio("CAP=6 + ALTS<=3", live_trades, cap=6, alt_cap=3)
    eval_portfolio("CAP=6 + ALTS<=2", live_trades, cap=6, alt_cap=2)
    eval_portfolio("CAP=6 + WAVE<=2", live_trades, cap=6, wave_cap=2)
    eval_portfolio("CAP=6 + ALTS<=3 + WAVE<=2", live_trades, cap=6, alt_cap=3, wave_cap=2)
    eval_portfolio("CAP=4 (global)", live_trades, cap=4)
    eval_portfolio("CAP=4 + ALTS<=2", live_trades, cap=4, alt_cap=2)


if __name__ == "__main__":
    main()
