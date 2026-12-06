#!/usr/bin/env python3
"""Reproducible OOS Validation & Q-6 Overlap Audit for P3 (4H WT_LIQ_TREND_CONT + 1H WT_LIQ_1H_CONT).

Generates:
  - liquidation_terminal/reports/p3_oos_trades.csv
  - liquidation_terminal/reports/p3_oos_summary.json

Compares untouched OOS (TS >= 2025-07-01 UTC) across:
  1. 4H_CONT_P99_CHAND (standalone 4H P99 tier)
  2. P3_UNTHROTTLED (4H P98/P99 + 1H P97_K1)
  3. P3_Q6_THROTTLED (4H P98/P99 + 1H with <=4h same-direction cooldown & 0.5x active-4H risk throttle)
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import sys
from typing import Any

import duckdb
import numpy as np
import pandas as pd

SCRIPT_DIR = Path(__file__).resolve().parent
PKG_ROOT = SCRIPT_DIR.parent
ROOT = PKG_ROOT.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.engine.liq_fp_live_engine import BINANCE_FP_DIR, CORE_UNIVERSE  # noqa: E402
from liquidation_terminal.engine.liq_fp_ml import (  # noqa: E402
    OFFLINE_CONTRACT,
    TS_OOS_START,
    _df_to_unified_bars,
    _load_v3_sym_tf,
    _sim_chandelier_1m_trade,
    _simulate_oos_portfolio_v3,
    compute_er_target_risk_usd,
    ema_series,
)
from liquidation_terminal.engine.synth_liq_wt import (  # noqa: E402
    extract_wt_liq_cont_setups_at,
    load_synth_liq_bundle,
    predict_tf_direct_liquidations,
)

REPORT_DIR = PKG_ROOT / "reports"
SYMS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")


def _simulate_with_q6_throttle(
    df_sub: pd.DataFrame,
    start_eq: float = 2500.0,
    spread_mult: float = 1.0,
    cooldown_sec: int = 4 * 3600,
    n_mc: int = 20000,
) -> dict[str, Any]:
    """Chronological P3 portfolio simulation applying Q-6 same-direction 4H->1H cooldown & 0.5x throttle."""
    if df_sub.empty:
        return _simulate_oos_portfolio_v3(df_sub, start_eq=start_eq, spread_mult=spread_mult, n_mc=n_mc)

    events = df_sub.sort_values("fill_ts").reset_index(drop=True)
    last_4h: dict[str, tuple[int, str]] = {}
    eq = float(start_eq)
    peak_eq = eq
    max_dd = 0.0
    active: list[tuple[int, int, float, float, str, str, str, str]] = []
    closed_pnls: list[float] = []
    closed_rs: list[float] = []
    skipped_q6 = 0

    def settle(until_ts: int) -> None:
        nonlocal eq, peak_eq, max_dd
        active.sort(key=lambda x: x[1])
        while active and active[0][1] <= until_ts:
            _, _, _, pnl, _, _, _, _ = active.pop(0)
            eq += pnl
            if eq > peak_eq:
                peak_eq = eq
            dd = (peak_eq - eq) / max(peak_eq, 1e-9) * 100.0
            if dd > max_dd:
                max_dd = dd
            closed_pnls.append(pnl)

    for r in events.itertuples():
        now_t = int(r.fill_ts)
        settle(now_t)
        sym = str(r.sym)
        tf_s = str(r.tf)
        styp = str(r.setup_type)
        side = str(r.side)

        sym_live = [x for x in active if x[5] == sym]
        if len(sym_live) >= 2 or any(x[6] == styp for x in sym_live):
            continue

        if tf_s == "1H" and styp == "WT_LIQ_1H_CONT":
            prev4 = last_4h.get(sym)
            if prev4 and (int(r.bar_ts) - prev4[0]) <= cooldown_sec and prev4[1] == side:
                skipped_q6 += 1
                continue

        open_risk = sum(x[2] for x in active if x[0] > now_t)
        cap_eff = min(25.0, eq * 0.01)
        target_usd, headroom, _ = compute_er_target_risk_usd(eq, float(r.expected_r), float(r.er_thr), open_risk, cap_usd=cap_eff)
        if tf_s == "1H" and any(x[4] == "4H" and x[7] == side for x in active):
            target_usd *= 0.5
        if headroom <= 0.0:
            continue

        vmin, vstep, units = OFFLINE_CONTRACT[sym]
        stressed_unit = 1.05 * float(r.entry) * float(r.sl_pct) * units
        min_lot_risk = vmin * stressed_unit
        if min_lot_risk > headroom:
            continue
        lots = max(vmin, math.floor((target_usd / max(stressed_unit, 1e-9)) / vstep) * vstep)
        actual_risk = lots * float(r.entry) * float(r.sl_pct) * units
        stressed_risk = lots * stressed_unit
        if stressed_risk > headroom:
            lots = vmin
            actual_risk = vmin * float(r.entry) * float(r.sl_pct) * units
            stressed_risk = min_lot_risk

        extra_sp_r = ((spread_mult - 1.0) * float(r.sp_frac)) / max(float(r.sl_pct), 1e-9)
        net_r = float(r.ret_r) - extra_sp_r
        pnl_usd = net_r * actual_risk
        active.append((int(r.be_ts), int(r.ex_ts), stressed_risk, pnl_usd, tf_s, sym, styp, side))
        closed_rs.append(net_r)
        if tf_s == "4H" and styp == "WT_LIQ_TREND_CONT":
            last_4h[sym] = (int(r.bar_ts), side)

    settle(10**12)
    wins = sum(1 for rx in closed_rs if rx > 0)
    gp = sum(p for p in closed_pnls if p > 0)
    gl = -sum(p for p in closed_pnls if p < 0)

    rng = np.random.default_rng(42)
    n_tr = len(closed_pnls)
    p5_v, dd95_v, p_loss_v = start_eq, 0.0, 0.0
    if n_tr >= 5:
        pnl_arr = np.asarray(closed_pnls, dtype=np.float64)
        idx = rng.integers(0, n_tr, size=(n_mc, n_tr))
        paths = float(start_eq) + np.cumsum(pnl_arr[idx], axis=1)
        finals = paths[:, -1]
        peaks = np.maximum.accumulate(np.hstack([np.full((n_mc, 1), start_eq), paths]), axis=1)[:, 1:]
        dds = np.max((peaks - paths) / np.maximum(peaks, 1e-9) * 100.0, axis=1)
        p5_v = round(float(np.percentile(finals, 5)), 2)
        dd95_v = round(float(np.percentile(dds, 95)), 2)
        p_loss_v = round(float(np.mean(finals < start_eq) * 100.0), 1)

    return {
        "start_eq": round(start_eq, 2),
        "end_eq": round(eq, 2),
        "ret_pct": round((eq / start_eq - 1.0) * 100.0, 2),
        "max_dd_pct": round(max_dd, 2),
        "trades": n_tr,
        "skipped_q6": skipped_q6,
        "wr_pct": round(wins / max(n_tr, 1) * 100.0, 1),
        "mean_r": round(float(np.mean(closed_rs)) if closed_rs else 0.0, 3),
        "pf": round(gp / max(gl, 1e-9), 2),
        "mc_20k": {"p5": p5_v, "dd95": dd95_v, "p_loss_pct": p_loss_v, "n_sims": n_mc},
    }


def run_reproduction(data_dir: Path = BINANCE_FP_DIR, report_dir: Path = REPORT_DIR) -> dict[str, Any]:
    con = duckdb.connect()
    bundle = load_synth_liq_bundle()
    rows: list[dict[str, Any]] = []

    from historical_data.paths import funding_path, klines_path, metrics_full_path

    for sym in SYMS:
        sp_frac = float(CORE_UNIVERSE[sym]["default_sp_bps"]) / 10000.0
        p1 = str(klines_path(sym, "1M", base_dir=data_dir))
        pm = str(metrics_full_path(sym, base_dir=data_dir))
        pf = str(funding_path(sym, base_dir=data_dir))
        df_m = con.execute(f"SELECT ts AS mts, oi_coin, oi_usd, top_ls, global_ls, taker_ls FROM '{pm}' ORDER BY ts").fetchdf()
        df_fr = con.execute(f"SELECT ts AS fts, funding_rate FROM '{pf}' ORDER BY ts").fetchdf()
        df1m = con.execute(f"SELECT bar_1m AS ts, high, low, close FROM '{p1}' ORDER BY bar_1m").fetchdf()
        m1_ts = df1m["ts"].to_numpy(np.int64)
        m1_hi = df1m["high"].to_numpy(np.float64)
        m1_lo = df1m["low"].to_numpy(np.float64)
        m1_cl = df1m["close"].to_numpy(np.float64)
        del df1m

        df4h = _load_v3_sym_tf(sym, 14400, data_dir=data_dir, df_m=df_m, df_fr=df_fr, min_ts=0)
        bars4h = _df_to_unified_bars(df4h)
        oi4h = [float(b.get("oi", 0.0) or 0.0) for b in bars4h]
        cl4h = np.array([b["c"] for b in bars4h], dtype=np.float64)
        e233_4h = ema_series(cl4h, 233)
        cts4h = np.array([int(b["close_ts"]) for b in bars4h], dtype=np.int64)

        df1h = _load_v3_sym_tf(sym, 3600, data_dir=data_dir, df_m=df_m, df_fr=df_fr, min_ts=0)
        bars1h = _df_to_unified_bars(df1h)
        oi1h = [float(b.get("oi", 0.0) or 0.0) for b in bars1h]

        for tf_name, tf_sec, bars, oi_vals in (("4H", 14400, bars4h, oi4h), ("1H", 3600, bars1h, oi1h)):
            synth_res = predict_tf_direct_liquidations(bars, oi_vals, tf_sec=tf_sec, oi_is_coin=True, bundle=bundle)
            tf_cts = np.array([int(b["close_ts"]) for b in bars], dtype=np.int64)
            tf_atr = synth_res["atr14"]

            for i in range(250, len(bars) - 1):
                cts_i = int(bars[i]["close_ts"])
                if cts_i < TS_OOS_START:
                    continue
                htf_dir = None
                if tf_name == "1H":
                    h_idx = int(np.searchsorted(cts4h, cts_i, side="right")) - 1
                    if h_idx >= 235:
                        htf_dir = 1 if cl4h[h_idx] > e233_4h[h_idx] else -1
                cands = extract_wt_liq_cont_setups_at(sym, tf_name, tf_sec, bars, synth_res, i, sp_frac, htf_dir=htf_dir)
                if not cands:
                    continue
                t0_m1 = int(np.searchsorted(m1_ts, cts_i, side="left"))
                if t0_m1 >= len(m1_ts):
                    continue
                for cnd in cands:
                    sim = _sim_chandelier_1m_trade(
                        m1_ts, m1_hi, m1_lo, m1_cl, t0_m1,
                        float(cnd["entry"]), float(cnd["sl"]), int(cnd["d"]),
                        int(cnd["ttl_h"]) * 3600, sp_frac, tf_cts, tf_atr,
                        is_market=True, be_r=1.25, step2_r=2.0, trail_atr_mult=3.5, max_tp_r=5.0,
                    )
                    if sim is None:
                        continue
                    rows.append({
                        "sym": sym,
                        "tf": tf_name,
                        "setup_type": cnd["setup_type"],
                        "tier": cnd["tier"],
                        "side": cnd["side"],
                        "bar_ts": int(bars[i]["ts"]),
                        "bar_close_ts": cts_i,
                        "fill_ts": int(sim[1]),
                        "be_ts": int(sim[2]),
                        "ex_ts": int(sim[3]),
                        "ret_r": float(sim[0]),
                        "entry": float(cnd["entry"]),
                        "sl": float(cnd["sl"]),
                        "sl_pct": float(cnd["sl_pct"]),
                        "sp_frac": sp_frac,
                        "expected_r": float(cnd["expected_r"]),
                        "er_thr": float(cnd["er_thr"]),
                    })

    df = pd.DataFrame(rows).sort_values("fill_ts").reset_index(drop=True) if rows else pd.DataFrame()
    report_dir.mkdir(parents=True, exist_ok=True)
    csv_path = report_dir / "p3_oos_trades.csv"
    df.to_csv(csv_path, index=False)

    df_4h_p99 = df[(df["tf"] == "4H") & (df["tier"] == "P99")] if not df.empty else df
    summary = {
        "oos_start_ts": TS_OOS_START,
        "oos_end_ts": int(df["bar_close_ts"].max()) if not df.empty else 0,
        "raw_candidates_total": int(len(df)),
        "4H_CONT_P99_1x": _simulate_oos_portfolio_v3(df_4h_p99, start_eq=2500.0, spread_mult=1.0),
        "P3_UNTHROTTLED_1x": _simulate_oos_portfolio_v3(df, start_eq=2500.0, spread_mult=1.0),
        "P3_UNTHROTTLED_15x": _simulate_oos_portfolio_v3(df, start_eq=2500.0, spread_mult=1.5),
        "P3_Q6_THROTTLED_1x": _simulate_with_q6_throttle(df, start_eq=2500.0, spread_mult=1.0),
        "P3_Q6_THROTTLED_15x": _simulate_with_q6_throttle(df, start_eq=2500.0, spread_mult=1.5),
        "csv_path": str(csv_path),
    }
    json_path = report_dir / "p3_oos_summary.json"
    json_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


if __name__ == "__main__":
    print(json.dumps(run_reproduction(), indent=2))
