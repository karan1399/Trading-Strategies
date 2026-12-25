#!/usr/bin/env python3
"""FX COT Asset-Manager Fade + 20D Donchian Breakout Fade — Live Shadow Scanner.

Validated research model (`D1_FADE20_NOBOS_COT_AM`):
  - Data: 100% REAL CFTC TFF Asset Manager positioning (`gpe5-46if`, +4d release lag)
          + live MetaTrader 5 D1 OHLCV + live broker spreads & overnight swaps.
  - Setup: When a pair closes ABOVE its prior 20-day high (with `AM_Z52 >= +0.75`) -> SHADOW SHORT.
           When a pair closes BELOW its prior 20-day low  (with `AM_Z52 <= -0.75`) -> SHADOW LONG.
  - Stops/Targets: `SL = 1.5 * ATR(14)`, `TP = 2.0R`, max hold `25` trading days.
  - Broker Swap Guard: Marks pairs whose annualized live swap on the trade side is
    `< -5.0%/yr` as `BLOCKED_SWAP` (prevents massive MT5 financing bleed on JPY/CHF/majors).

Strictly advisory / shadow mode — NEVER places broker orders.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from research.fx_model_lab import CANON_28, DATA_DIR, ema, load_pit_cot, point_for

OUT_JSON = ROOT / "historical_data" / "fx_live_archive" / "fx_cot_am_signals.json"
DEFAULT_Z_THR = 0.75
DEFAULT_SL_ATR = 1.5
DEFAULT_TP_R = 2.0
MAX_NEG_SWAP_ANN_PCT = -5.0


def evaluate_pair_signal(
    sym: str,
    df_d1: pd.DataFrame,
    cot_map: dict[str, pd.DataFrame],
    swap_long_pts: float,
    swap_short_pts: float,
    spread_pips: float,
    z_thr: float = DEFAULT_Z_THR,
    sl_atr: float = DEFAULT_SL_ATR,
    tp_r: float = DEFAULT_TP_R,
    max_neg_swap_ann_pct: float = MAX_NEG_SWAP_ANN_PCT,
) -> dict[str, Any]:
    """Evaluate the latest CLOSED D1 bar of one FX pair for D1_FADE20_NOBOS_COT_AM."""
    tcol = "time" if "time" in df_d1.columns else "timestamp"
    df = df_d1[df_d1["close"] > 0].sort_values(tcol).drop_duplicates(subset=[tcol]).reset_index(drop=True)
    if len(df) < 40:
        return {"sym": sym, "state": "INSUFFICIENT_DATA"}

    # Use strictly the last CLOSED D1 bar (-2 if latest bar is forming today UTC)
    now_ts = int(datetime.now(timezone.utc).timestamp())
    last_bar_ts = int(df[tcol].iloc[-1])
    use_idx = -2 if (now_ts - last_bar_ts) < 86400 else -1

    ts_arr = df[tcol].to_numpy(dtype=np.int64)
    h = df["high"].to_numpy(dtype=np.float64)
    l = df["low"].to_numpy(dtype=np.float64)
    c = df["close"].to_numpy(dtype=np.float64)
    tr = np.empty(len(c))
    tr[0] = h[0] - l[0]
    tr[1:] = np.maximum.reduce([h[1:] - l[1:], np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])])
    atr = ema(tr, 14)

    prh20 = pd.Series(h).rolling(20, min_periods=10).max().shift(1).to_numpy(dtype=np.float64)
    prl20 = pd.Series(l).rolling(20, min_periods=10).min().shift(1).to_numpy(dtype=np.float64)

    i = use_idx if use_idx >= 0 else len(c) + use_idx
    bar_ts = int(ts_arr[i])
    cl_i, cl_prev = float(c[i]), float(c[i - 1])
    hi20, lo20, atr_i = float(prh20[i]), float(prl20[i]), float(atr[i])
    point = point_for(sym)

    # Strictly PIT CFTC Asset Manager 52w Z-score (base - quote)
    def _latest_am_z(ccy: str) -> tuple[float, str | None]:
        if ccy == "USD" or ccy not in cot_map:
            return 0.0, None
        g = cot_map[ccy]
        sub = g[g["pub_ts"] <= bar_ts]
        if len(sub) == 0:
            return 0.0, None
        return float(sub["am_z52"].iloc[-1]), str(sub["report_date"].iloc[-1])

    bz, b_dt = _latest_am_z(sym[:3])
    qz, q_dt = _latest_am_z(sym[3:])
    am_z = round(bz - qz, 3)

    ann_swap_l = round((swap_long_pts * point / max(cl_i, 1e-12)) * 365.0 * 100.0, 2)
    ann_swap_s = round((swap_short_pts * point / max(cl_i, 1e-12)) * 365.0 * 100.0, 2)

    brk_up = np.isfinite(hi20) and cl_i > hi20 and cl_prev <= hi20
    brk_dn = np.isfinite(lo20) and cl_i < lo20 and cl_prev >= lo20

    signal = None
    side_swap = None
    if brk_up and am_z >= z_thr:
        signal = "SHORT"
        side_swap = ann_swap_s
    elif brk_dn and am_z <= -z_thr:
        signal = "LONG"
        side_swap = ann_swap_l

    state = "IDLE"
    sl_px = tp_px = None
    if signal is not None:
        if side_swap is not None and side_swap < max_neg_swap_ann_pct:
            state = "BLOCKED_SWAP"
        else:
            state = f"SHADOW_{signal}"
        risk = sl_atr * atr_i
        if signal == "SHORT":
            sl_px = round(cl_i + risk, 5 if not sym.endswith("JPY") else 3)
            tp_px = round(cl_i - tp_r * risk, 5 if not sym.endswith("JPY") else 3)
        else:
            sl_px = round(cl_i - risk, 5 if not sym.endswith("JPY") else 3)
            tp_px = round(cl_i + tp_r * risk, 5 if not sym.endswith("JPY") else 3)
    elif am_z >= z_thr:
        dist_pct = (hi20 - cl_i) / max(atr_i, 1e-12)
        if dist_pct <= 1.0:
            state = "WATCH_SHORT_BRK20"
    elif am_z <= -z_thr:
        dist_pct = (cl_i - lo20) / max(atr_i, 1e-12)
        if dist_pct <= 1.0:
            state = "WATCH_LONG_BRK20"

    return {
        "sym": sym,
        "bar_utc": datetime.fromtimestamp(bar_ts, tz=timezone.utc).strftime("%Y-%m-%d"),
        "close": round(cl_i, 5 if not sym.endswith("JPY") else 3),
        "hi20": round(hi20, 5 if not sym.endswith("JPY") else 3),
        "lo20": round(lo20, 5 if not sym.endswith("JPY") else 3),
        "atr14": round(atr_i, 5 if not sym.endswith("JPY") else 3),
        "am_z52": am_z,
        "cot_asof": b_dt or q_dt,
        "spread_pips": round(float(spread_pips), 2),
        "ann_swap_long_pct": ann_swap_l,
        "ann_swap_short_pct": ann_swap_s,
        "swap_ok": (ann_swap_l >= max_neg_swap_ann_pct and ann_swap_s >= max_neg_swap_ann_pct),
        "state": state,
        "signal": signal,
        "sl_px": sl_px,
        "tp_px": tp_px,
    }


def scan_all(use_live_mt5: bool = False) -> dict[str, Any]:
    cot_map = load_pit_cot()
    specs_p = DATA_DIR / "mt5_fx_specs.json"
    specs = json.loads(specs_p.read_text(encoding="utf-8")) if specs_p.exists() else {}

    mt5_mod = None
    if use_live_mt5:
        try:
            import MetaTrader5 as mt5  # type: ignore
            if mt5.initialize():
                mt5_mod = mt5
        except Exception:
            mt5_mod = None

    rows: list[dict[str, Any]] = []
    try:
        for sym in CANON_28:
            sp_info = specs.get(sym, {})
            sw_l = float(sp_info.get("swap_long", 0.0))
            sw_s = float(sp_info.get("swap_short", 0.0))
            sp_pips = float(sp_info.get("spread_pips", 1.0))
            df = None
            if mt5_mod is not None:
                msym = str(sp_info.get("mt5_sym") or sym)
                si = mt5_mod.symbol_info(msym)
                if si is not None:
                    sw_l = float(si.swap_long)
                    sw_s = float(si.swap_short)
                    sp_pips = float(si.spread) * float(si.point) / (0.01 if sym.endswith("JPY") else 0.0001)
                rates = mt5_mod.copy_rates_from_pos(msym, mt5_mod.TIMEFRAME_D1, 0, 120)
                if rates is not None and len(rates) > 40:
                    df = pd.DataFrame(rates)
            if df is None:
                pq = DATA_DIR / f"{sym}_D1.parquet"
                if pq.exists():
                    df = pd.read_parquet(pq).tail(120).reset_index(drop=True)
            if df is None:
                continue
            rows.append(evaluate_pair_signal(sym, df, cot_map, sw_l, sw_s, sp_pips))
    finally:
        if mt5_mod is not None:
            mt5_mod.shutdown()

    payload = {
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": "D1_FADE20_NOBOS_COT_AM",
        "mode": "SHADOW_ONLY_NO_ORDERS",
        "source": "LIVE_MT5" if mt5_mod is not None else "CACHED_PARQUET",
        "params": {"z_thr": DEFAULT_Z_THR, "sl_atr": DEFAULT_SL_ATR, "tp_r": DEFAULT_TP_R, "max_neg_swap_ann_pct": MAX_NEG_SWAP_ANN_PCT},
        "total_pairs": len(rows),
        "signals": [r for r in rows if r["state"].startswith("SHADOW_")],
        "blocked_swap": [r for r in rows if r["state"] == "BLOCKED_SWAP"],
        "watches": [r for r in rows if r["state"].startswith("WATCH_")],
        "pairs": rows,
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def main() -> int:
    ap = argparse.ArgumentParser(description="Shadow scanner for D1_FADE20_NOBOS_COT_AM FX model.")
    ap.add_argument("--live-mt5", action="store_true", help="Refresh D1 bars & live swaps directly from MT5.")
    args = ap.parse_args()
    res = scan_all(use_live_mt5=args.live_mt5)
    print(
        f"FX_SHADOW {res['generated_utc']} src={res['source']} pairs={res['total_pairs']} "
        f"signals={len(res['signals'])} blocked_swap={len(res['blocked_swap'])} watches={len(res['watches'])}"
    )
    for r in res["signals"] + res["blocked_swap"]:
        print(f"  [{r['state']}] {r['sym']} cl={r['close']} amZ={r['am_z52']:+.2f} sl={r['sl_px']} tp={r['tp_px']} swL={r['ann_swap_long_pct']:+.2f}% swS={r['ann_swap_short_pct']:+.2f}%")
    if res["watches"]:
        print("  WATCHES:")
        for r in sorted(res["watches"], key=lambda x: abs(x["am_z52"]), reverse=True)[:10]:
            tag = "LOW-SW" if r["swap_ok"] else "HI-SW"
            print(f"    {r['state']:18s} {r['sym']:7s} cl={r['close']} hi20={r['hi20']} lo20={r['lo20']} amZ={r['am_z52']:+.2f} ({tag})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
