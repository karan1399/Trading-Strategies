#!/usr/bin/env python3
"""Build exact per-asset BrightFunded BF39 Alpha Baskets for all 8 strategies in :3058."""
from __future__ import annotations

import json
import math
import pickle
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "research") not in sys.path:
    sys.path.insert(0, str(REPO / "research"))

from research.bf39_quant_equity_study import filter_bf
from research.bf39_quant_equity_v2 import apply_exit_upgrade
from research.explore_chart_geometry_gann_elliott import DIR_4H, atr14, causal_pivots, sim_trade
from research.hf_02_micro_opt_l1_l6 import sim_exit_micro
from research.hf_04_ml_sizing_portfolio_bf import TS_OOS_START

CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
P2_PKL = REPO / "research" / "_hf_02_trades_pool.pkl"
P3_PKL = REPO / "research" / "_hf_03_trades_pool.pkl"
UNI_JSON = REPO / "research" / "brightfunded_delta_universe.json"
OUT_JSON = REPO / "coinglass_live_3058" / "data" / "runtime" / "alpha_baskets.json"

# Exact Strategy 1 live 25-asset set (intersection with BF32 = active BF crypto coins)
SP_SYMS_25 = {
    "AAVE", "ADA", "AVAX", "BCH", "BNB", "BTC", "DOGE", "DOT", "ETH", "FIL",
    "LINK", "LTC", "NEAR", "SOL", "TRX", "UNI", "XLM", "XRP", "ZEC",
    "ARB", "ETC", "INJ", "OP", "SEI", "SUI",
}


def summarize_per_asset(df: pd.DataFrame, universe: list[str], *, r_col: str = "r_real", note_map: dict[str, str] | None = None) -> list[dict[str, Any]]:
    rows = []
    for sym in sorted(universe):
        g = df[df["sym"] == sym] if (df is not None and not df.empty and "sym" in df.columns) else pd.DataFrame()
        n = int(len(g))
        if n > 0:
            rv = g[r_col].to_numpy(float)
            ts_e = g["ts_entry"].to_numpy(np.int64) if "ts_entry" in g.columns else np.zeros(n, dtype=np.int64)
            ro = rv[ts_e >= TS_OOS_START]
            tot_r = float(np.sum(rv))
            oos_r = float(np.sum(ro)) if len(ro) else 0.0
            wr = float(100.0 * np.mean(rv > 0.0))
            gw = float(rv[rv > 0.0].sum())
            gl = float(abs(rv[rv < 0.0].sum()))
            pf = round(gw / gl, 2) if gl > 1e-9 else (9.99 if gw > 0 else 0.0)
            # Empirical-Bayes shrunk score (prevents tiny N=2 from ranking #1)
            score = (tot_r / (n + 15.0)) * 100.0
            if n >= 5 and tot_r > 0 and oos_r > 0 and pf >= 1.40:
                tier = "TOP"
            elif tot_r > 0 or pf >= 1.0:
                tier = "CORE" if n >= 5 else "WATCH"
            else:
                tier = "PAUSE"
        else:
            tot_r = oos_r = wr = pf = score = 0.0
            tier = "WATCH"
        rows.append({
            "sym": sym,
            "tier": tier,
            "n": n,
            "wr_pct": round(wr, 1),
            "pf": round(pf, 2),
            "tot_r": round(tot_r, 1),
            "oos_r": round(oos_r, 1),
            "score": round(score, 1),
            "note": (note_map or {}).get(sym, ""),
        })
    tier_ord = {"TOP": 0, "CORE": 1, "WATCH": 2, "PAUSE": 3}
    rows.sort(key=lambda x: (tier_ord.get(x["tier"], 9), -x["score"], x["sym"]))
    return rows


def build_fib_gp_df(bf32: set[str], c4: dict[str, Any]) -> pd.DataFrame:
    rows = []
    for sym in sorted(bf32):
        p = DIR_4H / f"{sym}.parquet"
        if not p.exists():
            continue
        df = pd.read_parquet(p).sort_values("ts").reset_index(drop=True)
        ts = df["ts"].to_numpy(np.int64)
        if ts.max() > 1e12:
            ts = ts // 1000
        op = df["open"].to_numpy(float)
        hi = df["high"].to_numpy(float)
        lo = df["low"].to_numpy(float)
        cl = df["close"].to_numpy(float)
        qv = df["qvol"].to_numpy(float)
        fbp = df["fund_bp"].fillna(0.0).to_numpy(float) if "fund_bp" in df else np.zeros(len(df))
        if len(df) < 300:
            continue
        e233 = pd.Series(cl).ewm(span=233, adjust=False).mean().to_numpy(float)
        a14 = atr14(hi, lo, cl)
        qv24 = pd.Series(qv).rolling(6).sum().fillna(0.0).to_numpy(float)
        piv_hi, piv_lo = causal_pivots(hi, lo, k=3)
        hi_p: list[tuple[int, float]] = []
        lo_p: list[tuple[int, float]] = []
        busy = -1
        for i in range(6, len(df) - 2):
            pk = i - 3
            if piv_hi[pk]:
                hi_p.append((pk, float(hi[pk])))
            if piv_lo[pk]:
                lo_p.append((pk, float(lo[pk])))
            if i < 245 or np.isnan(a14[i]) or a14[i] <= 0 or not hi_p or not lo_p or qv24[i] < 15e6:
                continue
            ph1, ph1_v = hi_p[-1]
            pl1, pl1_v = lo_p[-1]
            if i > busy and ph1 < pl1 and (ph1_v - pl1_v) >= 3.0 * a14[i] and (i - pl1) <= 36 and cl[i] < e233[i] and e233[i] < e233[i - 5]:
                sw = ph1_v - pl1_v
                if hi[i] >= pl1_v + 0.618 * sw and cl[i] <= (pl1_v + 0.786 * sw) * 1.005 and cl[i] < cl[i - 1]:
                    sl_px = (pl1_v + 0.786 * sw) + 1.5 * a14[i]
                    qval = float(qv24[i])
                    fee_bp = 12.0 if qval >= 50e6 else 20.0
                    sl_slip = 0.08 if qval >= 50e6 else 0.12
                    rb = sim_trade(op, hi, lo, cl, ts, fbp, i, "short", cl[i], sl_px, 2.5, 42, cost_bp=fee_bp, slip_sl_r=sl_slip)
                    if rb:
                        busy = rb[1]
                        rows.append({
                            "sym": sym, "side": "short",
                            "ts_entry": int(ts[i]), "xt": int(ts[rb[1]]),
                            "entry_px": float(cl[i]), "sl_px": float(sl_px),
                            "atr": float(a14[i]), "atr_pct": float(a14[i] / cl[i] * 100.0),
                            "qvol24": qval, "r10": float(rb[0]), "r_real": float(rb[0]),
                        })
    df_raw = pd.DataFrame(rows)
    if df_raw.empty:
        return df_raw
    return apply_exit_upgrade(df_raw, c4, 14400, 42, tp_r=8.0, tr_atr=2.0, tr_at=2.5, floor_r=0.0)


def build_comm7_df(comm7: list[str]) -> pd.DataFrame:
    def _z(arr: np.ndarray, win: int = 36) -> np.ndarray:
        s = pd.Series(arr)
        mu = s.rolling(win, min_periods=10).mean().shift(1).to_numpy(float)
        sd = s.rolling(win, min_periods=10).std(ddof=1).shift(1).to_numpy(float)
        return np.where(np.isfinite(sd) & (sd > 1e-9), (arr - mu) / sd, 0.0)

    rows = []
    for sym in sorted(comm7):
        p = DIR_4H / f"{sym}.parquet"
        if not p.exists():
            continue
        df = pd.read_parquet(p).sort_values("ts").reset_index(drop=True)
        ts = df["ts"].to_numpy(np.int64)
        if ts.max() > 1e12:
            ts = ts // 1000
        op = df["open"].to_numpy(float)
        hi = df["high"].to_numpy(float)
        lo = df["low"].to_numpy(float)
        cl = df["close"].to_numpy(float)
        fbp = np.zeros(len(ts), dtype=float)
        slq = np.nan_to_num(df["bn_short_usd"].to_numpy(float), nan=0.0)
        llq = np.nan_to_num(df["bn_long_usd"].to_numpy(float), nan=0.0)
        if float((slq + llq > 0).sum()) < 20:
            continue
        tr = np.empty(len(ts))
        tr[0] = hi[0] - lo[0]
        tr[1:] = np.maximum.reduce([hi[1:] - lo[1:], np.abs(hi[1:] - cl[:-1]), np.abs(lo[1:] - cl[:-1])])
        atr = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy(float)
        ema_m = pd.Series(cl).ewm(span=233, adjust=False).mean().to_numpy(float)
        d_ema = (cl - ema_m) / np.maximum(1e-12, ema_m)
        sz = _z(slq, 36)
        lz = _z(llq, 36)
        watches: list[tuple[int, str, float]] = []
        cool = -1
        for i in range(41, len(ts) - 4):
            fired = None
            kept = []
            for exp_i, sd_w, tgt in watches:
                if i > exp_i:
                    continue
                if sd_w == "long" and cl[i] > tgt and d_ema[i] > 0:
                    fired = "long"
                    break
                if sd_w == "short" and cl[i] < tgt and d_ema[i] < 0:
                    fired = "short"
                    break
                kept.append((exp_i, sd_w, tgt))
            watches = kept if fired is None else []
            if fired is not None and i >= cool:
                sgn = 1.0 if fired == "long" else -1.0
                ep = float(op[i + 1])
                at = float(atr[i])
                if ep > 0 and math.isfinite(at) and at > 0:
                    sl_px = ep - sgn * 3.0 * at
                    r10, xt, _, hb = sim_exit_micro(op, hi, lo, cl, ts, fbp, i + 1, fired, sl_px, at, bar_sec=14400, fee_bp=0.0, tp_r=3.0, max_bars=60)
                    if math.isfinite(r10):
                        rf = max(0.002, abs(ep - sl_px) / ep)
                        rr = r10 - (8.0 / 10000.0) / rf - (0.06 if r10 <= 0 else 0.0)
                        cool = i + min(hb, 8)
                        rows.append({
                            "sym": sym, "side": fired,
                            "ts_entry": int(ts[i + 1]), "xt": int(xt),
                            "r_real": float(rr),
                        })
            if math.isfinite(sz[i]) and sz[i] > 1.5 and slq[i] > llq[i] and slq[i] > 0:
                watches.append((i + 6, "long", float(hi[i])))
            if math.isfinite(lz[i]) and lz[i] > 1.5 and llq[i] > slq[i] and llq[i] > 0:
                watches.append((i + 6, "short", float(lo[i])))
    return pd.DataFrame(rows)


def main() -> None:
    uni = json.loads(UNI_JSON.read_text(encoding="utf-8"))
    bf32 = set(uni["bf_crypto_cache"])
    comm7 = sorted(uni["bf_commodities_cache"])
    sp_bf = sorted(bf32 & SP_SYMS_25)

    P = pickle.load(CACHE_PKL.open("rb"))
    P2 = pickle.load(P2_PKL.open("rb"))
    P3 = pickle.load(P3_PKL.open("rb"))
    c4, c1, c6, c30 = P["c4"], P["c1"], P["c6"], P["c30"]

    print("Building per-asset Alpha Baskets strictly on BF39...", flush=True)
    # Inspect available keys in P2 and P3 safely
    print("P2 keys:", sorted(P2.keys()))
    print("P3 keys:", sorted(P3.keys()))

    df_l1 = apply_exit_upgrade(filter_bf(P2["L1_live_4h_mkt030"], set(sp_bf)), c30, 1800, 192, tp_r=8.0, tr_atr=4.0, tr_at=2.5, floor_r=1.0)
    k_l2 = next((k for k in P2 if "L2" in k), None)
    df_l2 = filter_bf(P2[k_l2], bf32) if k_l2 else pd.DataFrame()
    k_l3 = next((k for k in P2 if "L3" in k), None)
    df_l3 = filter_bf(P2[k_l3], bf32) if k_l3 else pd.DataFrame()
    df_l4 = apply_exit_upgrade(filter_bf(P2["L4_A33_S183_base"], bf32), c6, 21600, 80, tp_r=8.0, tr_atr=2.0, tr_at=2.5, floor_r=0.0)
    df_l5 = apply_exit_upgrade(filter_bf(P2["L5_CRY_6H_e4_p2"], bf32), c6, 21600, 80, tp_r=8.0, tr_atr=2.0, tr_at=2.5, floor_r=0.0)
    df_l6 = apply_exit_upgrade(filter_bf(P2["L6_UPG_6x_BF7_e4"], bf32), c1, 3600, 240, tp_r=3.5, early_cut_hours=24, early_cut_mfe=0.25)
    df_l7 = build_fib_gp_df(bf32, c4)
    df_l8 = build_comm7_df(comm7)

    l1_notes = {s: "MT5 + Delta live" if s in ("BTC", "ETH", "XLM") else "Delta live only" for s in sp_bf}
    l8_notes = {
        "XAU": "OOS negative (-3.7R) — watch only",
        "BZ": "Top OOS earner (+15.4R)",
        "XAG": "Strong OOS (+13.7R)",
        "XPD": "Thin liq — watch spread",
        "NATGAS": "Thin liq — watch spread",
        "XPT": "Thin liq — watch spread",
        "CL": "Liquid energy perp (+4.7R OOS)",
    }

    baskets = {
        "DRY_SP": summarize_per_asset(df_l1, sp_bf, note_map=l1_notes),
        "LIVE_DELTA": summarize_per_asset(df_l1, sp_bf, note_map=l1_notes),
        "LIVE_MT5": summarize_per_asset(df_l1, ["BTC", "ETH", "XLM"], note_map=l1_notes),
        "LIVE_TOTAL": summarize_per_asset(df_l1, sp_bf, note_map=l1_notes),
        "DRY_BRK4H": summarize_per_asset(df_l2, sorted(bf32)),
        "DRY_VWAP4H": summarize_per_asset(df_l3, sorted(bf32)),
        "DRY_VWAP6H": summarize_per_asset(df_l4, sorted(bf32)),
        "DRY_TL4H": summarize_per_asset(df_l5, sorted(bf32)),
        "DRY_NEST": summarize_per_asset(df_l6, sorted(bf32)),
        "DRY_FIB_GP": summarize_per_asset(df_l7, sorted(bf32)),
        "DRY_COMM7": summarize_per_asset(df_l8, comm7, note_map=l8_notes),
    }

    for k, rows in baskets.items():
        top_n = sum(1 for r in rows if r["tier"] == "TOP")
        core_n = sum(1 for r in rows if r["tier"] == "CORE")
        pause_n = sum(1 for r in rows if r["tier"] == "PAUSE")
        print(f"  {k:12s}: {len(rows):2d} assets | TOP={top_n} CORE={core_n} PAUSE={pause_n} | top3={[(r['sym'], r['tot_r']) for r in rows[:3]]}")

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(
        json.dumps(
            {
                "generated_utc": datetime.now(timezone.utc).isoformat(),
                "universe": "BF39 (32 BF Crypto + 7 BF Commodities)",
                "baskets": baskets,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"Saved alpha baskets -> {OUT_JSON}")


if __name__ == "__main__":
    main()
