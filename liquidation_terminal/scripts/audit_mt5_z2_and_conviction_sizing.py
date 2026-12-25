#!/usr/bin/env python3
"""2-Year MT5 Z2+BOS Parity Audit (FX + Indices + Gold) & Net-of-Cost Conviction Sizing Verification."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.engine.liq_z2_tracker import Z2_TREND_BAR_SEC, scan_candles_z2_state
from liquidation_terminal.scripts.beyond_horizon_discovery import (
    CRYPTO_COST_BPS_1X,
    PANEL_PATH,
    TS_2025,
    _perf_summary,
    join_15m_microstructure,
    simulate_fundednext_bootstrap,
)

OUT_JSON = ROOT / "liquidation_terminal" / "reports" / "mt5_z2_and_conviction_2026-12-18.json"


def audit_mt5_z2_exact() -> dict[str, Any]:
    """Run exact scan_candles_z2_state over 2 years (~35,000 M30 bars) of live MT5 FX/Index/Metals."""
    import MetaTrader5 as mt5

    if not mt5.initialize():
        return {"error": "MT5 init failed"}

    syms = [
        ("EURUSD", "FX", 0.5), ("GBPUSD", "FX", 0.6), ("USDJPY", "FX", 0.7), ("EURJPY", "FX", 0.9),
        ("GBPJPY", "FX", 1.2), ("AUDUSD", "FX", 0.7), ("USDCAD", "FX", 0.7), ("USDCHF", "FX", 1.2),
        ("NZDUSD", "FX", 0.8), ("SPX500", "IDX", 1.5), ("NDX100", "IDX", 1.2), ("UK100", "IDX", 2.0),
        ("XAUUSD", "METAL", 1.8),
    ]
    all_sigs: list[dict[str, Any]] = []
    try:
        for sym, scls, floor_bps in syms:
            r30 = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_M30, 0, 35000)
            r4h = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_H4, 0, 5000)
            info = mt5.symbol_info(sym)
            if r30 is None or len(r30) < 2000 or r4h is None or len(r4h) < 300 or info is None:
                continue
            cur_sp = ((info.ask - info.bid) / max(info.bid, 1e-9)) * 10000.0 if info.bid > 0 else floor_bps

            # Build exact candle dicts expected by scan_candles_z2_state (using proxy sweep liquidation from tick_volume * range)
            tv = np.maximum(r30["tick_volume"].astype(np.float64), 1.0)
            closes = r30["close"].astype(np.float64)
            highs = r30["high"].astype(np.float64)
            lows = r30["low"].astype(np.float64)
            opens = r30["open"].astype(np.float64)
            times = r30["time"].astype(np.int64)

            candles: list[dict[str, Any]] = []
            for k in range(len(r30)):
                # Mirror FX/Index pool notional stress proxy: up-wick spike traps longs / dn-wick spike traps shorts
                rng = max(highs[k] - lows[k], 1e-12)
                up_wick = max(0.0, highs[k] - max(opens[k], closes[k])) / rng
                dn_wick = max(0.0, min(opens[k], closes[k]) - lows[k]) / rng
                base_liq = tv[k] * closes[k] * (rng / max(closes[k], 1e-12))
                candles.append({
                    "time": int(times[k]),
                    "open": float(opens[k]),
                    "high": float(highs[k]),
                    "low": float(lows[k]),
                    "close": float(closes[k]),
                    "qvol": float(tv[k] * closes[k]),
                    "liqLong": float(base_liq * (1.0 + 2.0 * dn_wick)) if closes[k] < opens[k] or dn_wick > 0.35 else float(base_liq * 0.25),
                    "liqShort": float(base_liq * (1.0 + 2.0 * up_wick)) if closes[k] > opens[k] or up_wick > 0.35 else float(base_liq * 0.25),
                    "liqSource": "fx_swept_pools",
                    "isClosed": True,
                })

            htf_trend: list[dict[str, Any]] = []
            ema = float(r4h[0]["close"])
            alpha = 2.0 / 234.0
            for k in range(len(r4h)):
                c4 = float(r4h[k]["close"])
                ema = alpha * c4 + (1.0 - alpha) * ema if k > 0 else c4
                t4 = int(r4h[k]["time"])
                htf_trend.append({"time": t4, "closeAt": t4 + Z2_TREND_BAR_SEC, "close": c4, "ema": ema})

            cutoff = int(times[-1]) + 1800
            scanned = scan_candles_z2_state(
                sym if scls != "METAL" else "XAU",
                candles,
                htf_trend,
                cutoff,
                narrative_bias=None,
                allow_sqz=False,
                markov_bidir=True,
            )
            sigs = scanned.get("signals") or []
            # Replay exact R outcomes over M30 forward bars using live_cush_350 rules
            t_idx_map = {int(times[k]): k for k in range(len(times))}
            split_cut = int(times[int(len(times) * 0.60)])
            for sg in sigs:
                cb = int(sg.get("confirmBarAt") or 0)
                idx0 = t_idx_map.get(cb)
                if idx0 is None or idx0 + 2 >= len(times):
                    continue
                ent = float(sg["confirmClose"])
                sl_px = float(sg["sl"])
                sl_d = abs(ent - sl_px)
                if sl_d <= 0 or ent <= 0:
                    continue
                rbps = (sl_d / ent) * 10000.0
                cbps = max(floor_bps, cur_sp) + (1.0 if scls == "FX" else 2.0)
                if cbps / rbps > 0.18:
                    continue
                c1 = cbps / rbps
                sgn = 1.0 if sg["side"] == "long" else -1.0
                sl_lvl = -1.0
                g = None
                end_k = min(len(times) - 1, idx0 + 1 + 144)
                for j in range(idx0 + 1, end_k + 1):
                    fav = ((highs[j] - ent) / sl_d) if sgn > 0 else ((ent - lows[j]) / sl_d)
                    adv = ((ent - lows[j]) / sl_d) if sgn > 0 else ((highs[j] - ent) / sl_d)
                    if adv >= -sl_lvl:
                        g = sl_lvl
                        break
                    if fav >= 3.50:
                        g = 3.50
                        break
                    if fav >= 1.50:
                        sl_lvl = max(sl_lvl, -0.65)
                if g is None:
                    g = ((closes[end_k] - ent) * sgn) / sl_d
                all_sigs.append({
                    "sym": sym, "cls": scls, "side": sg["side"], "ts": cb,
                    "split": "IS" if cb < split_cut else "OOS",
                    "r_1x": g - c1, "r_2x": g - 2.0 * c1,
                })
    finally:
        mt5.shutdown()

    dt = pd.DataFrame(all_sigs)
    res: dict[str, Any] = {"total_sigs": int(len(dt)), "by_class": {}, "by_split": {}}
    if dt.empty:
        return res
    for sp in ("IS", "OOS"):
        sub = dt[dt["split"] == sp]
        res["by_split"][f"{sp}_1x"] = _perf_summary(sub["r_1x"].to_numpy(), 6)
        res["by_split"][f"{sp}_2x"] = _perf_summary(sub["r_2x"].to_numpy(), 6)
    for cls, grp in dt.groupby("cls"):
        sub_o = grp[grp["split"] == "OOS"]
        res["by_class"][str(cls)] = {
            "IS_1x": _perf_summary(grp[grp["split"] == "IS"]["r_1x"].to_numpy(), 6),
            "OOS_1x": _perf_summary(sub_o["r_1x"].to_numpy(), 6),
            "OOS_2x": _perf_summary(sub_o["r_2x"].to_numpy(), 6),
        }
    return res


def simulate_weighted_fundednext(
    ts: np.ndarray,
    r_net: np.ndarray,
    risk_vec: np.ndarray,
    *,
    target_usd: float = 200.0,
    daily_loss_usd: float = 250.0,
    max_dd_usd: float = 500.0,
    start_bal: float = 5000.0,
    dd_throttle_at: float = -150.0,
    paths: int = 10000,
) -> dict[str, Any]:
    """Bootstrap FundedNext $5k with dynamic conviction-based per-trade dollar risk + DD throttle."""
    order = np.argsort(ts)
    ts_s, r_s, rk_s = ts[order], r_net[order], risk_vec[order]
    days = (ts_s // 86400).astype(np.int64)
    d0, d1 = int(days.min()), int(days.max())
    n_days = max(1, d1 - d0 + 1)
    buckets: list[list[tuple[float, float]]] = [[] for _ in range(n_days)]
    for di, rv, rku in zip(days, r_s, rk_s):
        if math.isfinite(rv):
            buckets[int(di - d0)].append((float(rv), float(rku)))
    blocks = [buckets[s : s + 7] for s in range(0, max(1, n_days - 6), 7)]
    rng = np.random.default_rng(42)
    passes = breaches = d_breaches = 0
    d_pass, t_pass = [], []
    pnls = np.empty(paths, dtype=np.float64)
    mdds = np.empty(paths, dtype=np.float64)
    need_b = int(math.ceil(90.0 / 7.0))

    for pi in range(paths):
        eq = start_bal
        wdd = 0.0
        st = "TIMEOUT"
        dc = tc = 0
        for bi in rng.integers(0, len(blocks), size=need_b):
            for dl in blocks[int(bi)]:
                dc += 1
                dstart = eq
                for rv, rku in dl:
                    eff = rku * 0.5 if (dd_throttle_at < 0 and (eq - start_bal) <= dd_throttle_at) else rku
                    eq += rv * eff
                    tc += 1
                    wdd = min(wdd, eq - start_bal)
                    if eq - dstart <= -daily_loss_usd:
                        st = "DAILY_BREACH"
                        break
                    if eq - start_bal <= -max_dd_usd:
                        st = "MAX_BREACH"
                        break
                    if eq - start_bal >= target_usd:
                        st = "PASS"
                        break
                if st != "TIMEOUT" or dc >= 90:
                    break
            if st != "TIMEOUT" or dc >= 90:
                break
        if st == "PASS":
            passes += 1
            d_pass.append(dc)
            t_pass.append(tc)
        elif st == "DAILY_BREACH":
            d_breaches += 1
            breaches += 1
        elif st == "MAX_BREACH":
            breaches += 1
        pnls[pi] = eq - start_bal
        mdds[pi] = wdd

    return {
        "paths": paths, "target_usd": target_usd,
        "pass_prob": round(passes / paths, 4),
        "breach_prob": round(breaches / paths, 4),
        "daily_breach_prob": round(d_breaches / paths, 4),
        "median_days": round(float(np.median(d_pass)), 1) if d_pass else None,
        "mean_pnl_usd": round(float(np.mean(pnls)), 2),
        "cvar99_dd_usd": round(float(np.mean(np.sort(mdds)[: max(1, paths // 100)])), 2),
    }


def main() -> int:
    print("[1/2] Auditing real 2-Year MT5 Z2+BOS Parity across 13 FX/Index/Metals...", flush=True)
    mt5_audit = audit_mt5_z2_exact()
    print("MT5 Z2+BOS Audit:", json.dumps(mt5_audit, indent=2))

    print("\n[2/2] Running TRUE 1x & 2x NET FundedNext $5k Bootstrap with Conviction Sizing + DD Throttle...", flush=True)
    panel = pd.read_parquet(PANEL_PATH)
    crypto = panel[panel["asset_class"] == "CRYPTO"].copy().reset_index(drop=True)
    df = join_15m_microstructure(crypto)
    c1 = CRYPTO_COST_BPS_1X / np.maximum(df["risk_bps"].to_numpy(dtype=np.float64), 10.0)
    r_net1 = df["live_cush_350"].to_numpy(dtype=np.float64) - c1
    r_net2 = df["live_cush_350"].to_numpy(dtype=np.float64) - 2.0 * c1

    ts = df["confirmBarAt"].to_numpy(dtype=np.int64)
    oos = (ts >= TS_2025) & (c1 <= 0.18)
    no_flush = oos & (df["spkOiChg1b"].fillna(0.0).to_numpy() > -0.35)
    # Institutional multi-factor tier: Hawkes burst + VPIN elevated + Markov/VolComp confluence -> scale up safely
    aplus = (
        (df["volComp"].fillna(0.0).to_numpy() >= 0.85)
        & (df["vpin_rank"].fillna(0.0).to_numpy() >= 0.45)
        & (df["hawkes_nt_ratio"].fillna(1.0).to_numpy() >= 1.00)
    )
    mkv = df["markovAligned"].fillna(False).to_numpy(dtype=bool)
    rk_adaptive = np.where(mkv, 18.0, np.where(aplus, 15.0, 10.0))

    sims = {
        "NET1x_Base_Fixed20_NoThr": simulate_weighted_fundednext(ts[oos], r_net1[oos], np.full(int(oos.sum()), 20.0), dd_throttle_at=0.0),
        "NET1x_Fixed15_Thr150": simulate_weighted_fundednext(ts[oos], r_net1[oos], np.full(int(oos.sum()), 15.0), dd_throttle_at=-150.0),
        "NET1x_NoFlush_Fixed14_Thr150": simulate_weighted_fundednext(ts[no_flush], r_net1[no_flush], np.full(int(no_flush.sum()), 14.0), dd_throttle_at=-150.0),
        "NET1x_NoFlush_ConvictionSplit_Thr150": simulate_weighted_fundednext(ts[no_flush], r_net1[no_flush], rk_adaptive[no_flush], dd_throttle_at=-150.0),
        "NET2x_NoFlush_ConvictionSplit_Thr150": simulate_weighted_fundednext(ts[no_flush], r_net2[no_flush], rk_adaptive[no_flush], dd_throttle_at=-150.0),
        "NET1x_NoFlush_Conviction_P1_400": simulate_weighted_fundednext(ts[no_flush], r_net1[no_flush], rk_adaptive[no_flush], target_usd=400.0, dd_throttle_at=-150.0),
    }
    print("\n=== TRUE NET-OF-COST FUNDEDNEXT $5,000 PASS PROBS (10,000 PATHS) ===")
    for k, v in sims.items():
        print(f"{k:38s} | Tgt=+${v['target_usd']:.0f} Pass={v['pass_prob']*100:5.2f}% Breach={v['breach_prob']*100:5.2f}% (Daily {v['daily_breach_prob']*100:4.2f}%) MedDays={v['median_days']} PnL=+${v['mean_pnl_usd']:.2f}")

    OUT_JSON.write_text(json.dumps({"mt5_z2": mt5_audit, "net_fundednext": sims}, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
