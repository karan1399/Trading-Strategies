#!/usr/bin/env python3
"""Check Binance-only vs Aggregated liquidation coverage & A/B performance on BF39 (XAU/Commodities + BF32 Crypto)."""
from __future__ import annotations

import json
import math
import pickle
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.hf_02_micro_opt_l1_l6 import add_tier_costs, sim_exit_micro
from research.hf_04_ml_sizing_portfolio_bf import TS_IS_END, TS_OOS_START, hansen_spa_p

DATA_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
UNI_JSON = REPO / "research" / "brightfunded_delta_universe.json"
CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
OUT_JSON = REPO / "research" / "binance_vs_agg_liq_report.json"


def _zscore_causal(arr: np.ndarray, win: int = 36) -> np.ndarray:
    s = pd.Series(arr)
    mu = s.rolling(win, min_periods=10).mean().shift(1).to_numpy(float)
    sd = s.rolling(win, min_periods=10).std(ddof=1).shift(1).to_numpy(float)
    return np.where(np.isfinite(sd) & (sd > 1e-9), (arr - mu) / sd, 0.0)


def ab_test_liq_breakout(
    syms: list[str],
    tf: str,
    bar_sec: int,
    *,
    liq_mode: str,   # "AGG" | "BN"
    z_win: int = 36,
    z_min: float = 1.5,
    ma_span: int = 233,
    tp_r: float = 3.0,
    sl_atr: float = 3.0,
    is_comm: bool = False,
) -> dict[str, Any]:
    rows = []
    for sym in syms:
        p = DATA_DIR / tf / f"{sym}.parquet"
        if not p.exists():
            continue
        df = pd.read_parquet(p).sort_values("ts").reset_index(drop=True)
        if len(df) < 60:
            continue
        ts = df["ts"].to_numpy(np.int64)
        op = df["open"].to_numpy(float); hi = df["high"].to_numpy(float)
        lo = df["low"].to_numpy(float); cl = df["close"].to_numpy(float)
        qv = df["qvol"].to_numpy(float)
        fbp = np.zeros(len(ts), dtype=float) if is_comm else np.nan_to_num(df["fund_bp"].to_numpy(float), nan=0.0)

        if liq_mode == "BN":
            slq = np.nan_to_num(df["bn_short_usd"].to_numpy(float), nan=0.0)
            llq = np.nan_to_num(df["bn_long_usd"].to_numpy(float), nan=0.0)
        else:
            slq = np.nan_to_num(df["short_liq_usd"].to_numpy(float), nan=0.0)
            llq = np.nan_to_num(df["long_liq_usd"].to_numpy(float), nan=0.0)

        if float((slq + llq > 0).sum()) < 20:
            continue

        tr = np.empty(len(ts))
        tr[0] = hi[0] - lo[0]
        tr[1:] = np.maximum.reduce([hi[1:] - lo[1:], np.abs(hi[1:] - cl[:-1]), np.abs(lo[1:] - cl[:-1])])
        atr = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy(float)
        ema_m = pd.Series(cl).ewm(span=ma_span, adjust=False).mean().to_numpy(float)
        d_ema = (cl - ema_m) / np.maximum(1e-12, ema_m)
        sz = _zscore_causal(slq, win=z_win)
        lz = _zscore_causal(llq, win=z_win)
        qvol24 = pd.Series(qv).rolling(max(1, 86400 // bar_sec), min_periods=1).sum().to_numpy(float)

        # Multi-watch TTL=6 causal breakout: spike on i -> confirm close breaks spike H/L on j in (i+1..i+6)
        watches: list[tuple[int, str, float]] = []
        cool = -1
        for i in range(max(40, z_win + 5), len(ts) - 4):
            # 1) Check active watches on closed bar i
            fired = None
            kept = []
            for exp_i, sd_w, tgt_px in watches:
                if i > exp_i:
                    continue
                if sd_w == "long" and cl[i] > tgt_px and d_ema[i] > 0:
                    fired = "long"; break
                if sd_w == "short" and cl[i] < tgt_px and d_ema[i] < 0:
                    fired = "short"; break
                kept.append((exp_i, sd_w, tgt_px))
            watches = kept if fired is None else []

            if fired is not None and i >= cool:
                sgn = 1.0 if fired == "long" else -1.0
                ep = float(op[i + 1]); at = float(atr[i])
                if ep > 0 and math.isfinite(at) and at > 0:
                    sl_px = ep - sgn * sl_atr * at
                    r10, xt, mfe, hb = sim_exit_micro(op, hi, lo, cl, ts, fbp, i + 1, fired, sl_px, at, bar_sec=bar_sec, fee_bp=0.0 if is_comm else 10.0, tp_r=tp_r, max_bars=60)
                    if math.isfinite(r10):
                        qv_i = float(qvol24[i])
                        rf = max(0.002, abs(ep - sl_px) / ep)
                        if is_comm:
                            rr = r10 - (8.0 / 10000.0) / rf - (0.06 if r10 <= 0 else 0.0)
                            rs = r10 - (18.0 / 10000.0) / rf - (0.20 if r10 <= 0 else 0.0)
                        else:
                            fbp_t = 12.0 if qv_i >= 50e6 else (20.0 if qv_i >= 15e6 else 35.0)
                            sl_s = 0.08 if qv_i >= 50e6 else (0.12 if qv_i >= 15e6 else 0.18)
                            rr = r10 - ((fbp_t - 10.0) / 10000.0) / rf - (sl_s if r10 <= 0 else 0.0)
                            rs = r10 - (fbp_t / 10000.0) / rf - ((sl_s + 0.15) if r10 <= 0 else 0.0)
                        cool = i + min(hb, 8)
                        rows.append({
                            "sym": sym, "side": fired, "ts_entry": int(ts[i + 1]), "xt": xt,
                            "qvol24": qv_i, "r_real": rr, "r_stress": rs,
                        })

            # 2) Arm new watch on bar i if spike qualifies
            if math.isfinite(sz[i]) and sz[i] > z_min and slq[i] > llq[i] and slq[i] > 0:
                watches.append((i + 6, "long", hi[i]))
            if math.isfinite(lz[i]) and lz[i] > z_min and llq[i] > slq[i] and llq[i] > 0:
                watches.append((i + 6, "short", lo[i]))

    df_out = pd.DataFrame(rows)
    if not is_comm and not df_out.empty:
        df_out = df_out[df_out["qvol24"] >= 15e6].reset_index(drop=True)
    if df_out.empty:
        return {"n": 0}
    ra = df_out["r_real"].to_numpy(float); rs = df_out["r_stress"].to_numpy(float)
    xt = df_out["xt"].to_numpy(np.int64); te = df_out["ts_entry"].to_numpy(np.int64)
    is_r = ra[xt < TS_IS_END]; oo_r = ra[te >= TS_OOS_START]
    pf = float(ra[ra > 0].sum() / max(1e-9, abs(ra[ra < 0].sum())))
    st_pf = float(rs[rs > 0].sum() / max(1e-9, abs(rs[rs < 0].sum())))
    oo_pf = float(oo_r[oo_r > 0].sum() / max(1e-9, abs(oo_r[oo_r < 0].sum()))) if len(oo_r) else 0.0
    # Daily Sharpe
    d0 = int(xt.min() // 86400); d1 = int(xt.max() // 86400)
    days = np.arange(d0, d1 + 1, dtype=np.int64)
    dr = pd.Series(ra).groupby(xt // 86400).sum().reindex(days, fill_value=0.0).to_numpy(float)
    sh = float(dr.mean() / dr.std(ddof=1) * math.sqrt(365.0)) if dr.std(ddof=1) > 0 else 0.0
    return {
        "n": len(ra), "n_is": len(is_r), "n_oos": len(oo_r),
        "wr_pct": round(100.0 * float((ra > 0).mean()), 1),
        "pf": round(pf, 2), "st_pf": round(st_pf, 2),
        "tot_r": round(float(ra.sum()), 1), "is_r": round(float(is_r.sum()), 1),
        "oos_r": round(float(oo_r.sum()), 1), "oos_pf": round(oo_pf, 2),
        "sh": round(sh, 2),
    }


def main() -> None:
    t0 = time.time()
    uni = json.loads(UNI_JSON.read_text(encoding="utf-8"))
    bf32 = sorted(uni["bf_crypto_cache"])
    bf7 = sorted(uni["bf_commodities_cache"])

    print("=== 1. COMMODITIES (USDT PERPS?) COVERAGE IN cryptohft_agg_liq/4H ===", flush=True)
    cov_comm = {}
    for sym in bf7:
        p = DATA_DIR / "4H" / f"{sym}.parquet"
        df = pd.read_parquet(p).sort_values("ts").reset_index(drop=True)
        ts = df["ts"].to_numpy(np.int64)
        t_start = pd.to_datetime(int(ts[0]), unit="s", utc=True).strftime("%Y-%m-%d")
        t_end = pd.to_datetime(int(ts[-1]), unit="s", utc=True).strftime("%Y-%m-%d")
        agg = (np.nan_to_num(df["short_liq_usd"], nan=0.0) + np.nan_to_num(df["long_liq_usd"], nan=0.0))
        bn = (np.nan_to_num(df["bn_short_usd"], nan=0.0) + np.nan_to_num(df["bn_long_usd"], nan=0.0))
        oi = np.nan_to_num(df["oi_usd"], nan=0.0)
        ex = df["ex_count"].to_numpy(float) if "ex_count" in df.columns else np.zeros(len(df))
        # Check last 30d Binance share too!
        c30d = ts >= (int(ts[-1]) - 30 * 86400)
        bn_share_30d = float(bn[c30d].sum() / max(1e-9, agg[c30d].sum()))
        cov_comm[sym] = {
            "bars": len(df), "window": f"{t_start}..{t_end}",
            "agg_nz_pct": round(100.0 * float((agg > 0).mean()), 1),
            "bn_nz_pct": round(100.0 * float((bn > 0).mean()), 1),
            "bn_sum_m": round(float(bn.sum()) / 1e6, 2),
            "agg_sum_m": round(float(agg.sum()) / 1e6, 2),
            "bn_share_30d": round(100.0 * bn_share_30d, 1),
            "oi_fin_pct": round(100.0 * float((oi > 0).mean()), 1),
            "med_ex_cnt": round(float(np.nanmedian(ex)), 1),
        }
        print(f"  {sym:7s}: {cov_comm[sym]}", flush=True)

    # Check BN vs AGG on BF32 Crypto (sample metrics + total coverage)
    bn_cov = []
    for sym in bf32:
        df = pd.read_parquet(DATA_DIR / "4H" / f"{sym}.parquet")
        agg = (np.nan_to_num(df["short_liq_usd"], nan=0.0) + np.nan_to_num(df["long_liq_usd"], nan=0.0))
        bn = (np.nan_to_num(df["bn_short_usd"], nan=0.0) + np.nan_to_num(df["bn_long_usd"], nan=0.0))
        bn_cov.append((sym, round(100 * float((agg > 0).mean()), 1), round(100 * float((bn > 0).mean()), 1), round(100 * float(bn.sum() / max(1e-9, agg.sum())), 1)))
    print(f"\n=== 2. BF32 CRYPTO BN vs AGG COVERAGE (sample 8): {bn_cov[:8]} ===", flush=True)
    print(f"  Mean BN share of Agg Liq across BF32: {np.mean([x[3] for x in bn_cov]):.1f}% (min {min(x[3] for x in bn_cov):.1f}%, max {max(x[3] for x in bn_cov):.1f}%)", flush=True)

    # Check live Binance_XAUUSDT parity in engine.py context!
    print("\n=== 3. A/B BACKTEST: AGGREGATED LIQ vs BINANCE-ONLY LIQ (Identical 4H/1H Breakout Engine) ===", flush=True)
    tests = [
        ("XAU_4H_AGG",   ["XAU"],  "4H", 14400, "AGG", True),
        ("XAU_4H_BN",    ["XAU"],  "4H", 14400, "BN",  True),
        ("XAU_1H_AGG",   ["XAU"],  "1H",  3600, "AGG", True),
        ("XAU_1H_BN",    ["XAU"],  "1H",  3600, "BN",  True),
        ("COMM7_4H_AGG", bf7,      "4H", 14400, "AGG", True),
        ("COMM7_4H_BN",  bf7,      "4H", 14400, "BN",  True),
        ("COMM7_1H_AGG", bf7,      "1H",  3600, "AGG", True),
        ("COMM7_1H_BN",  bf7,      "1H",  3600, "BN",  True),
        ("BF32_4H_AGG",  bf32,     "4H", 14400, "AGG", False),
        ("BF32_4H_BN",   bf32,     "4H", 14400, "BN",  False),
        ("BF32_1H_AGG",  bf32,     "1H",  3600, "AGG", False),
        ("BF32_1H_BN",   bf32,     "1H",  3600, "BN",  False),
    ]
    ab_res = {}
    for nm, syms, tf, bs, lm, ic in tests:
        r = ab_test_liq_breakout(syms, tf, bs, liq_mode=lm, is_comm=ic)
        ab_res[nm] = r
        print(f"  {nm:14s}: {r}", flush=True)

    OUT_JSON.write_text(json.dumps({"elapsed_sec": round(time.time() - t0, 1), "comm_cov": cov_comm, "bf32_bn_sample": bn_cov, "ab_results": ab_res}, indent=2), encoding="utf-8")
    print(f"\nDONE in {time.time()-t0:.1f}s -> {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()
