#!/usr/bin/env python3
"""Propose-only 10,000-path FundedNext Phase 2 Monte Carlo.

Reads the validated Z2 6y panel, reconstructs OOS crypto candidates at 1x/1.5x/2x
cost, and resamples whole UTC days in contiguous 3-day blocks. Contract rounding
uses standard crypto CFD specs (0.01 lot step, contract size 1); sizing follows the
live $15-$20 target band, $45 min-lot cap, four-position book, and $120 cap.
This script never touches the live store or places an order.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
PANEL = ROOT / "historical_data" / "binance_footprint" / "derived" / "z2_6y_signals_panel.parquet"
REPORT = ROOT / "liquidation_terminal" / "reports" / "z2_6y_propfirm_mc_2026-12-18.json"
SEED = 1818
TS_2025 = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())
TS_2026 = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())


def round_lot(raw_lots: float, *, minimum: float, step: float) -> float:
    if not np.isfinite(raw_lots) or raw_lots <= 0:
        return 0.0
    steps = int(np.floor((raw_lots + 1e-12) / step))
    return round(minimum + steps * step, 8) if steps >= 0 else 0.0


def size_trade(risk_px: float, entry: float, target_usd: float, *, contract_size: float = 1.0,
               minimum: float = 0.01, step: float = 0.01, min_lot_cap: float = 45.0,
               book_headroom: float = 120.0) -> tuple[float, float]:
    """Return MT5-rounded lots and actual stop risk, or (0, 0) when below the risk band."""
    stop_fraction = max(risk_px / max(entry, 1e-12), 1e-12)
    raw = target_usd / max(risk_px * contract_size, 1e-12)
    lots = round_lot(raw, minimum=minimum, step=step)
    risk = lots * risk_px * contract_size
    if minimum <= risk <= min_lot_cap and risk <= book_headroom:
        return lots, round(risk, 2)
    if raw < minimum:
        min_risk = minimum * risk_px * contract_size
        if min_risk <= min_lot_cap and min_risk <= book_headroom:
            return minimum, round(min_risk, 2)
    return 0.0, 0.0


def target_risk(z_score: float) -> float:
    scaled = np.clip((abs(float(z_score)) - 2.0) / 1.5, 0.0, 1.0)
    return round(15.0 + scaled * 5.0, 2)


def load_trades(cost_multiplier: float) -> pd.DataFrame:
    frame = pd.read_parquet(PANEL)
    frame = frame[(frame["asset_class"] == "CRYPTO") & (frame["confirmedAt"] >= TS_2025)].copy()
    stop_fraction = frame["risk_px"] / frame["entry"]
    frame["cost_r"] = 12.0 / 10_000.0 * stop_fraction
    frame["net_r"] = frame["live_cush_350"] - frame["cost_r"] * cost_multiplier
    frame["day"] = pd.to_datetime(frame["confirmedAt"], unit="s", utc=True).dt.date
    frame = frame[(frame["cost_r"] * cost_multiplier <= 0.18) & frame["net_r"].notna()].copy()
    frame["risk_target"] = frame["zScore"].map(target_risk)
    return frame.sort_values(["day", "confirmedAt", "sym", "side"]).reset_index(drop=True)


def simulate(frame: pd.DataFrame, *, daily_dd_pct: float, paths: int = 10_000,
             horizon_days: int = 90, start: float = 4_851.53,
             target_usd: float = 200.0) -> dict[str, Any]:
    grouped = [group.to_numpy(copy=True) for _, group in frame.groupby("day", sort=True)]
    day_counts = np.array([len(group) for group in grouped], dtype=np.int64)
    rng = np.random.default_rng(SEED)
    starts = rng.integers(0, len(grouped), size=(paths, horizon_days))
    breaks = rng.random((paths, horizon_days)) < 1.0 / 3.0
    for day_index in range(1, horizon_days):
        starts[:, day_index] = np.where(breaks[:, day_index], starts[:, day_index], starts[:, day_index - 1] + 1)
    sampled = starts % len(grouped)

    equity = np.full(paths, start, dtype=np.float64)
    high_water = np.full(paths, start, dtype=np.float64)
    breached = np.zeros(paths, dtype=bool)
    passed = np.zeros(paths, dtype=bool)
    pass_day = np.full(paths, np.nan)
    daily_limit = start * daily_dd_pct / 100.0
    trail_limit = start * 10.0 / 100.0

    for day_index in range(horizon_days):
        active = (~breached) & (~passed)
        if not active.any():
            break
        day_ids = sampled[active, day_index]
        active_path_ids = np.flatnonzero(active)
        day_pnl = np.zeros(active.sum(), dtype=np.float64)
        for unique_index in np.unique(day_ids):
            rows = grouped[unique_index]
            local_ids = np.flatnonzero(day_ids == unique_index)
            committed = 0.0
            taken = 0
            for row in rows:
                if taken >= 4 or committed >= 120.0:
                    break
                z_score = float(row[frame.columns.get_loc("zScore")])
                entry = float(row[frame.columns.get_loc("entry")])
                risk_px = float(row[frame.columns.get_loc("risk_px")])
                target = target_risk(z_score)
                lots, risk = size_trade(
                    risk_px, entry, target, book_headroom=120.0 - committed,
                )
                if risk < 15.0 or committed + risk > 120.0:
                    continue
                net_r = float(row[frame.columns.get_loc("net_r")])
                day_pnl[local_ids] += net_r * risk
                committed += risk
                taken += 1
        equity[active] += day_pnl
        day_start = equity[active] - day_pnl
        daily_breach = day_pnl <= -daily_limit
        high_water[active] = np.maximum(high_water[active], equity[active])
        trail_breach = equity[active] <= high_water[active] - trail_limit
        now_breached = active & (daily_breach | trail_breach)
        breached |= now_breached
        now_passed = active & (~now_breached) & (equity >= start + target_usd)
        passed |= now_passed
        pass_day[now_passed] = day_index + 1

    losses = start - equity
    worst_tail = losses[np.argsort(losses)[-max(1, paths // 100):]]
    return {
        "paths": paths,
        "horizon_days": horizon_days,
        "start_usd": start,
        "target_usd": target_usd,
        "daily_dd_pct": daily_dd_pct,
        "pass_prob": round(float(passed.mean()), 4),
        "breach_prob": round(float(breached.mean()), 4),
        "median_days_to_pass": float(np.median(pass_day[passed])) if passed.any() else None,
        "mean_trades_per_path": round(float(day_counts.mean() * horizon_days), 1),
        "cvar99_loss_usd": round(float(worst_tail.mean()), 2),
        "p95_loss_usd": round(float(np.quantile(losses, 0.95)), 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--paths", type=int, default=10_000)
    parser.add_argument("--horizon", type=int, default=90)
    args = parser.parse_args()
    output: dict[str, Any] = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "protocol": "OOS1 2025 + OOS2 2026; whole-UTC-day stationary 3-day block bootstrap; propose-only",
        "candidate_audits": {
            "baseline_live_cost18": {"oos_ev2": 0.1485, "calmar_proxy": 4.93, "dsr": 1.0},
            "markov_aligned": {"oos_ev2": 0.3364, "calmar_proxy": 4.81, "dsr": 0.999},
        },
        "simulations": {},
    }
    for candidate in ("baseline_live_cost18", "markov_aligned"):
        frame = load_trades(1.0)
        if candidate == "markov_aligned":
            frame = frame[frame["markovAligned"].astype(bool)].copy()
        for cost_multiplier in (1.0, 1.5, 2.0):
            stress = frame.copy()
            stress["net_r"] = frame["net_r"] - frame["cost_r"] * (cost_multiplier - 1.0)
            for daily_dd_pct in (3.5, 5.0):
                key = f"{candidate}:cost_{cost_multiplier:g}x:daily_{daily_dd_pct:g}pct"
                output["simulations"][key] = simulate(
                    stress, daily_dd_pct=daily_dd_pct, paths=args.paths, horizon_days=args.horizon,
                )
                print(key, output["simulations"][key], flush=True)
    REPORT.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
    print(f"report: {REPORT}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
