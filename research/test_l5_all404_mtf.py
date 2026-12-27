"""ALL-407 Asset Class x Multi-TF Structural Trendline Break & Sweep-Reversal Audit.

Uses the full `historical_data/cryptohft_agg_liq/{15M,30M,1H,4H}/` universe (CRYPTO +
COMMODITY + INDEX_EQUITY + FOREX) WITHOUT staying restricted to 33 legacy files:
  Part A (Full 546d OHLCV+OI+Flow, 2025-06-28..2026-12-26 across all 400+ assets):
    - Pure Structural Trendline Break (`4H->1H`, `4H->4H`, `1D->4H`, `4H->30M`) w/ OI1d<0 & Vol
    - Trendline Wick-Sweep Reversal (`4H->1H`, `4H->4H`, `1D->4H`) w/ Close Reclaim + Vol
    - Full IS (< Apr 1) vs OOS (>= Apr 21) + Asset-Class breakdown (`CRYPTO / COMMOD / IDX_EQ / FX`)
  Part B (31.2d Continuous S3 Liquidation Window across all 399 Binance assets):
    - Trendline Break + LiqZ>1.25 + W9 vs Sweep Reversal + LiqZ>1.25 across all 4 classes
"""
from __future__ import annotations

import concurrent.futures
import json
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.goal_opt_all4_multiclass import _dist_ema, _dist_sma, _stats_line
from research.goal_revisit_all_ideas_multidim import sim_exit_flex
from research.goal_trendline_wedge_audit import extract_causal_pivots
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z

DATA_ROOT = REPO / "historical_data" / "cryptohft_agg_liq"
UNI_PATH = DATA_ROOT / "universe.json"
TS_TRAIN_END = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())


def _resample_1d(df4: pd.DataFrame) -> pd.DataFrame:
    w = df4.copy()
    w["b"] = (w["ts"].to_numpy(np.int64) // 86400) * 86400
    return w.groupby("b", sort=True).agg(
        open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"),
        qvol=("qvol", "sum"), short_liq_usd=("short_liq_usd", "sum"), long_liq_usd=("long_liq_usd", "sum"),
        oi_usd=("oi_usd", "last"), fund_bp=("fund_bp", "last"), fut_delta_usd=("fut_delta_usd", "sum"),
    ).reset_index().rename(columns={"b": "ts"})


def _prep_tl(df: pd.DataFrame, piv_k: int, min_sep: int, max_age: int) -> dict[str, np.ndarray]:
    ts = df["ts"].to_numpy(np.int64)
    hi = df["high"].to_numpy(float)
    lo = df["low"].to_numpy(float)
    cl = df["close"].to_numpy(float)
    ph_list, pl_list = extract_causal_pivots(hi, lo, k=piv_k)
    n = len(ts)
    u = np.full(n, np.nan); l = np.full(n, np.nan)
    shi = np.full(n, np.nan); slo = np.full(n, np.nan)
    hp = lp = 0
    kh: list[tuple[int, float]] = []; kl: list[tuple[int, float]] = []
    for i in range(n):
        while hp < len(ph_list) and ph_list[hp][0] <= i:
            kh.append((ph_list[hp][1], ph_list[hp][2])); hp += 1
        while lp < len(pl_list) and pl_list[lp][0] <= i:
            kl.append((pl_list[lp][1], pl_list[lp][2])); lp += 1
        if len(kh) < 2 or len(kl) < 2:
            continue
        ph1, h1 = kh[-2]; ph2, h2 = kh[-1]
        pl1, l1 = kl[-2]; pl2, l2 = kl[-1]
        if (ph2 - ph1) < min_sep or (pl2 - pl1) < min_sep or (i - ph1) > max_age or (i - pl1) > max_age:
            continue
        mh = (h2 - h1) / (ph2 - ph1); ml = (l2 - l1) / (pl2 - pl1)
        ui = h2 + mh * (i - ph2); li = l2 + ml * (i - pl2)
        px = float(cl[i])
        if np.isfinite(ui) and np.isfinite(li) and li < ui and px > 0 and 0.6 <= (ui - li) / px * 100.0 <= 35.0:
            u[i] = ui; l[i] = li; shi[i] = mh / px * 100.0; slo[i] = ml / px * 100.0
    return {"ts": ts, "u": u, "l": l, "s_hi": shi, "s_lo": slo}


def load_all_assets(uni: dict[str, Any]) -> dict[str, dict[str, Any]]:
    def _one(sym_meta: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, Any] | None]:
        sym, meta = sym_meta
        p1 = DATA_ROOT / "1H" / f"{sym}.parquet"
        p4 = DATA_ROOT / "4H" / f"{sym}.parquet"
        p30 = DATA_ROOT / "30M" / f"{sym}.parquet"
        if not (p1.exists() and p4.exists() and p30.exists()):
            return sym, None
        d4 = pd.read_parquet(p4, columns=["ts", "open", "high", "low", "close", "qvol", "fut_delta_usd", "oi_usd", "fund_bp", "short_liq_usd", "long_liq_usd"]).sort_values("ts").reset_index(drop=True)
        d1 = pd.read_parquet(p1, columns=["ts", "open", "high", "low", "close", "qvol", "fut_delta_usd", "oi_usd", "fund_bp", "short_liq_usd", "long_liq_usd"]).sort_values("ts").reset_index(drop=True)
        d30 = pd.read_parquet(p30, columns=["ts", "open", "high", "low", "close", "qvol", "oi_usd", "fund_bp", "short_liq_usd", "long_liq_usd"]).sort_values("ts").reset_index(drop=True)
        if len(d4) < 80 or len(d1) < 200:
            return sym, None
        dd = _resample_1d(d4)

        def _prep_ent(df: pd.DataFrame, sec: int, ma_span: int, ma_kind: str) -> dict[str, Any]:
            ts = df["ts"].to_numpy(np.int64)
            op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
            slq = df["short_liq_usd"].fillna(0.0).to_numpy(float)
            llq = df["long_liq_usd"].fillna(0.0).to_numpy(float)
            zw = max(12, (6 * 86400) // sec)
            n7 = max(4, (7 * 86400) // sec)
            f7 = (pd.Series(df["fut_delta_usd"].fillna(0.0).to_numpy(float)).rolling(n7, min_periods=max(2, n7 // 4)).sum()
                  / pd.Series(qv).rolling(n7, min_periods=max(2, n7 // 4)).sum().replace(0, np.nan)).to_numpy() * 100.0 if "fut_delta_usd" in df.columns else np.zeros(len(ts))
            return {
                "ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "qv": qv,
                "fbp": df["fund_bp"].fillna(0.0).to_numpy(float),
                "atr": compute_atr14(hi, lo, cl),
                "sz": fast_posmed_z(slq, zw), "lz": fast_posmed_z(llq, zw),
                "oi1d": pd.Series(df["oi_usd"].to_numpy(float)).pct_change(max(1, 86400 // sec)).to_numpy() * 100.0,
                "medv20": pd.Series(qv).rolling(20, min_periods=8).median().to_numpy(float),
                "ma": _dist_ema(cl, ma_span) if ma_kind == "ema" else _dist_sma(cl, ma_span),
                "f7": f7,
            }

        return sym, {
            "ac": str(meta["asset_class"]),
            "src": str(meta["source"]),
            "tl_4h": _prep_tl(d4, 3, 4, 140),
            "tl_1d": _prep_tl(dd, 2, 3, 60),
            "e_30m": _prep_ent(d30, 1800, 233, "ema"),
            "e_1h": _prep_ent(d1, 3600, 233, "ema"),
            "e_4h": _prep_ent(d4, 14400, 275, "sma"),
        }

    out: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for sym, res in ex.map(_one, uni.items()):
            if res is not None:
                out[sym] = res
    return out


def eval_all_assets(
    assets: dict[str, dict[str, Any]],
    *,
    tl_key: str, tl_sec: int, ent_key: str, ent_sec: int,
    mode: str, ac_filter: set[str] | None, trend_mode: str,
    vol_mult: float, oi_neg: bool, bf7_ok: bool,
    req_liq: bool, liq_win: int, t_start: int, max_bars: int, exit_mode: str = "FIXED_2R",
) -> pd.DataFrame:
    btc_ent = assets["BTC"][ent_key]
    b_idx = {int(t): idx for idx, t in enumerate(btc_ent["ts"])}
    b_f7 = btc_ent["f7"]
    rows = []
    for sym, a in assets.items():
        if ac_filter and a["ac"] not in ac_filter:
            continue
        tl = a[tl_key]; c = a[ent_key]
        tl_close = tl["ts"] + tl_sec
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        atr, sz, lz, oi1d, medv, ma = c["atr"], c["sz"], c["lz"], c["oi1d"], c["medv20"], c["ma"]
        busy_until = -1
        for i in range(60, len(ts) - 4):
            cur_ts = int(ts[i])
            if cur_ts < t_start:
                continue
            cur_close = cur_ts + ent_sec
            if cur_close <= busy_until:
                continue
            k = int(np.searchsorted(tl_close, cur_close, side="right")) - 1
            kp = int(np.searchsorted(tl_close, cur_ts, side="right")) - 1
            if k < 1 or kp < 0:
                continue
            ui, li, shi, slo = tl["u"][k], tl["l"][k], tl["s_hi"][k], tl["s_lo"][k]
            up, lp = tl["u"][kp], tl["l"][kp]
            if not (np.isfinite(ui) and np.isfinite(li) and np.isfinite(up) and np.isfinite(lp)):
                continue
            if not (atr[i] > 0 and np.isfinite(atr[i]) and np.isfinite(ma[i])):
                continue
            fire_side = None
            if mode == "TL_BREAK":
                if shi < -1e-4 and cl[i] > ui * 1.001 and cl[i - 1] <= up * 1.001:
                    fire_side = "long"
                elif slo > 1e-4 and cl[i] < li * 0.999 and cl[i - 1] >= lp * 0.999:
                    fire_side = "short"
            elif mode == "SWEEP_REV":
                ls = lo[i] < li * 0.9995 and cl[i] >= li
                ss = hi[i] > ui * 1.0005 and cl[i] <= ui
                if ls and not ss:
                    fire_side = "long"
                elif ss and not ls:
                    fire_side = "short"
            if fire_side is None:
                continue
            sgn = 1.0 if fire_side == "long" else -1.0
            if trend_mode == "with_trend" and sgn * float(ma[i]) < 0.0:
                continue
            if vol_mult > 0 and not (np.isfinite(medv[i]) and medv[i] > 0 and qv[i] > vol_mult * medv[i]):
                continue
            if oi_neg and (not np.isfinite(oi1d[i]) or oi1d[i] >= 0.0):
                continue
            if bf7_ok:
                bi = b_idx.get(cur_ts)
                if bi is None or not np.isfinite(b_f7[bi]) or sgn * float(b_f7[bi]) < 0.0:
                    continue
            if req_liq:
                i0 = max(0, i - liq_win + 1)
                mxz = max(float(np.nanmax(sz[i0:i + 1])), float(np.nanmax(lz[i0:i + 1])))
                if not (np.isfinite(mxz) and mxz > 1.25):
                    continue
            ep = float(op[i + 1]); at = float(atr[i])
            if not np.isfinite(ep) or ep <= 0:
                continue
            _, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, i + 1, fire_side, ep - sgn * 3.5 * at, at, exit_mode, max_bars=max_bars)
            if np.isfinite(r10):
                busy_until = int(xt)
                rows.append({"sym": sym, "asset_class": a["ac"], "side": fire_side, "ts_entry": cur_close, "xt": int(xt), "r10": float(r10), "r20": float(r20)})
    return pd.DataFrame(rows)


def main() -> None:
    uni = json.loads(UNI_PATH.read_text(encoding="utf-8"))["assets"]
    print("Loading ALL available multi-TF parquets (400+ assets across CRYPTO/COMMOD/IDX_EQ/FOREX)...", flush=True)
    assets = load_all_assets(uni)
    cls_cnt: dict[str, int] = {}
    for a in assets.values():
        cls_cnt[a["ac"]] = cls_cnt.get(a["ac"], 0) + 1
    print(f"Loaded {len(assets)} assets: {cls_cnt}", flush=True)

    # Active S3 liq start
    b5 = pd.read_parquet(DATA_ROOT / "5M" / "BTC.parquet", columns=["ts", "short_liq_usd", "long_liq_usd"])
    act = b5[(b5["short_liq_usd"] + b5["long_liq_usd"]) > 0]
    liq_t0 = int(act["ts"].min()) if not act.empty else 0

    hdr = f"  {'Config':48s} | {'N':>4} {'WR':>5} {'μ10':>6} {'PF':>4} {'Tot10':>7} {'Tot20':>7} | {'CRYPTO':>11} {'COMMOD':>11} {'IDX_EQ':>11} | IS->OOS"
    print("\n=== PART A: FULL ~546d OHLCV+OI MULTI-TF TRENDLINE x CROSS-TF ENTRY (ALL ASSETS, NO LIQ WAIT!) ===", flush=True)
    print(hdr, flush=True)
    for lbl, tk, ts_, ek, es_, md, acf, tm, vm, oin, bf7, rl, lw, t0, mb, exm in [
        ("ALL 4H->1H TL_BRK E233 Vol1.25",         "tl_4h", 14400, "e_1h", 3600,  "TL_BREAK",  None, "with_trend", 1.25, False, False, False, 0, 0, 240, "FIXED_2R"),
        ("ALL 4H->1H TL_BRK E233 Vol1.25+OI1d<0",  "tl_4h", 14400, "e_1h", 3600,  "TL_BREAK",  None, "with_trend", 1.25, True,  False, False, 0, 0, 240, "FIXED_2R"),
        ("ALL 4H->4H TL_BRK S275 Vol1.25+OI1d<0",  "tl_4h", 14400, "e_4h", 14400, "TL_BREAK",  None, "with_trend", 1.25, True,  False, False, 0, 0, 120, "FIXED_2R"),
        ("ALL 1D->4H TL_BRK S275 Vol1.25",         "tl_1d", 86400, "e_4h", 14400, "TL_BREAK",  None, "with_trend", 1.25, False, False, False, 0, 0, 120, "FIXED_2R"),
        ("ALL 1D->1H TL_BRK E233 Vol1.25+OI1d<0",  "tl_1d", 86400, "e_1h", 3600,  "TL_BREAK",  None, "with_trend", 1.25, True,  False, False, 0, 0, 240, "FIXED_2R"),
        ("ALL 4H->30M SWEEP_REV E233 Vol1.25",     "tl_4h", 14400, "e_30m", 1800, "SWEEP_REV", None, "with_trend", 1.25, False, False, False, 0, 0, 240, "FIXED_2R"),
        ("ALL 4H->1H SWEEP_REV E233 Vol1.25",      "tl_4h", 14400, "e_1h", 3600,  "SWEEP_REV", None, "with_trend", 1.25, False, False, False, 0, 0, 240, "FIXED_2R"),
        ("ALL 1D->4H SWEEP_REV S275 anyTrend",     "tl_1d", 86400, "e_4h", 14400, "SWEEP_REV", None, "any",        0.00, False, False, False, 0, 0, 120, "FIXED_2R"),
    ]:
        df = eval_all_assets(assets, tl_key=tk, tl_sec=ts_, ent_key=ek, ent_sec=es_, mode=md, ac_filter=acf, trend_mode=tm, vol_mult=vm, oi_neg=oin, bf7_ok=bf7, req_liq=rl, liq_win=lw, t_start=t0, max_bars=mb, exit_mode=exm)
        is_r = df[df["xt"] < TS_TRAIN_END]["r10"].sum() if not df.empty else 0.0
        oo_r = df[df["ts_entry"] >= TS_OOS_START]["r10"].sum() if not df.empty else 0.0
        print(f"  {lbl:48s} | {_stats_line(df)} | {is_r:+.0f}/{oo_r:+.0f}R", flush=True)

    print("\n=== PART B: 31.2d S3-LIQUIDATION-GATED MTF TRENDLINE x CROSS-TF (399 BINANCE ASSETS) ===", flush=True)
    print(hdr, flush=True)
    for lbl, tk, ts_, ek, es_, md, acf, tm, vm, oin, bf7, rl, lw, mb in [
        ("399 4H->4H TL_BRK + LIQ6 + W9",         "tl_4h", 14400, "e_4h", 14400, "TL_BREAK",  {"CRYPTO"}, "with_trend", 0.0, True, True, True, 6, 120),
        ("399 4H->1H TL_BRK + LIQ24 + W9",        "tl_4h", 14400, "e_1h", 3600,  "TL_BREAK",  {"CRYPTO"}, "with_trend", 0.0, True, True, True, 24, 240),
        ("399 1D->4H TL_BRK + LIQ6 + W9",         "tl_1d", 86400, "e_4h", 14400, "TL_BREAK",  {"CRYPTO"}, "with_trend", 0.0, True, True, True, 6, 120),
        ("399 4H->30M SWEEP_REV + LIQ2",          "tl_4h", 14400, "e_30m", 1800, "SWEEP_REV", None,       "with_trend", 0.0, False, False, True, 2, 240),
        ("399 4H->1H SWEEP_REV + LIQ2",           "tl_4h", 14400, "e_1h", 3600,  "SWEEP_REV", None,       "with_trend", 0.0, False, False, True, 2, 240),
        ("399 1D->4H SWEEP_REV + LIQ2",           "tl_1d", 86400, "e_4h", 14400, "SWEEP_REV", None,       "with_trend", 0.0, False, False, True, 2, 120),
    ]:
        df = eval_all_assets(assets, tl_key=tk, tl_sec=ts_, ent_key=ek, ent_sec=es_, mode=md, ac_filter=acf, trend_mode=tm, vol_mult=vm, oi_neg=oin, bf7_ok=bf7, req_liq=rl, liq_win=lw, t_start=liq_t0, max_bars=mb, exit_mode="FIXED_2R")
        print(f"  {lbl:48s} | {_stats_line(df)} | (31.2d)", flush=True)


if __name__ == "__main__":
    main()
