"""Offline minute-marked block-bootstrap scenario, not MT5 execution parity."""
from __future__ import annotations

import json
import math
from pathlib import Path

from numba import njit
import numpy as np

MINUTES = 1440
DAY = MINUTES * 60
BLOCK_DAYS = 7
HORIZON_DAYS = 90
START_BALANCE = 5000.0
ENTRY_DAILY_CAP = 175.0
CONTRACTS = Path(__file__).resolve().parents[1] / "reports/mt5_symbol_parity_audit_2026-12-17.json"


def grid_risk(risk_per_lot, minimum, step, desired, cap, fallback_cap):
    if min(risk_per_lot, minimum, step, desired, cap) <= 0:
        return 0.0
    min_risk = minimum * risk_per_lot
    if min_risk > cap:
        return min_risk if min_risk <= fallback_cap else 0.0
    budget = min(cap, max(min_risk, desired))
    steps = max(0, math.floor((budget / risk_per_lot - minimum) / step + 1e-9))
    chosen = round(minimum + steps * step, 8) * risk_per_lot
    if chosen < 15:
        chosen = round(minimum + (steps + 1) * step, 8) * risk_per_lot
    return chosen if 15 <= chosen <= cap + 1e-8 else 0.0


def block_books(group, low, high, stress, contracts):
    anchor = math.floor(low / DAY) * DAY
    block_count = int((high - anchor) // (BLOCK_DAYS * DAY))
    block_minutes = BLOCK_DAYS * MINUTES
    books = np.zeros((block_count, block_minutes, 5), dtype=np.float32)
    open_by_block = [[] for _ in range(block_count)]
    admitted = excluded_specs = 0
    for row in group.itertuples(index=False):
        block, minute = divmod((row.confirmedAt - anchor) // 60, block_minutes)
        if block < 0 or block >= block_count:
            continue
        spec = contracts.get(row.sym)
        if not spec:
            excluded_specs += 1
            continue
        contract_size, vol_min, vol_step, spread_bps = spec
        if minute >= block_minutes - 1:
            continue
        book = books[block]
        positions = [pos for pos in open_by_block[block] if pos[0] >= minute]
        open_by_block[block] = positions
        if len(positions) >= 4 or any(pos[1] == row.sym for pos in positions):
            continue
        book_room = 120.0 - sum(pos[2] for pos in positions)
        day_open = minute // MINUTES * MINUTES
        opening_balance = float(book[day_open - 1, 2]) if day_open else 0.0
        prev_equity = float(book[minute - 1, 1]) if minute else 0.0
        guard_room = ENTRY_DAILY_CAP - max(0.0, opening_balance - prev_equity) - (120.0 - book_room)
        cap = min(20.0, book_room, guard_room)
        if cap < 15.0:
            continue
        base_cost_bps = max(12.0, spread_bps + 3.0)
        spread_sl = spread_bps * 0.0001 * row.fill / row.stop_risk_px
        if spread_sl > 0.20:
            continue
        desired = 15 + 5 * np.clip((abs(row.zScore) - 2.0) / 1.5, 0, 1)
        risk = grid_risk(row.stop_risk_px * contract_size, vol_min, vol_step, desired, cap,
                         min(45.0, book_room, guard_room))
        if risk == 0:
            continue
        length = min(len(row.marks), block_minutes - minute)
        last = minute + length - 1
        cost = stress * base_cost_bps * 0.0001 * row.fill / row.stop_risk_px
        exit_pnl = (float(row.marks[length - 1]) - cost) * risk
        book[minute:last + 1, 0] += (row.lows[:length] - cost) * risk
        book[minute:last + 1, 1] += (row.marks[:length] - cost) * risk
        book[last + 1:, :2] += exit_pnl
        book[last:, 2] += exit_pnl
        book[minute:, 3] += 1
        book[minute:last, 4] += 1
        positions.append((last, row.sym, risk))
        admitted += 1
    return books, {"historical_admissions": admitted, "signals_missing_contract_metadata": excluded_specs, "full_calendar_blocks": block_count}


@njit
def walk_paths(books, events, draws, target, daily_limit):
    outcomes = np.zeros((len(draws), 5))
    size = books.shape[1]
    for path in range(len(draws)):
        balance_offset = 0.0
        high_water = 0.0
        max_dd = 0.0
        day_anchor = 0.0
        trades = 0.0
        for block_index, block in enumerate(draws[path]):
            for minute in events[block]:
                if minute < 0:
                    break
                elapsed = block_index * size + minute
                if elapsed >= HORIZON_DAYS * MINUTES:
                    break
                low, close, balance, fills, open_count = books[block, minute]
                if minute % MINUTES == 0:
                    day_anchor = balance_offset + (books[block, minute - 1, 2] if minute else 0.0)
                portfolio_low = balance_offset + low
                mark = balance_offset + close
                max_dd = max(max_dd, high_water - portfolio_low)
                daily = day_anchor - portfolio_low >= daily_limit
                maximum = -portfolio_low >= 0.10 * START_BALANCE
                if daily or maximum:
                    outcomes[path, 0] = 4 if daily and maximum else 2 if daily else 3
                elif balance_offset + balance >= target and open_count == 0:
                    outcomes[path, 0] = 1
                outcomes[path, 1] = (elapsed + 1) / MINUTES
                outcomes[path, 2] = trades + fills
                outcomes[path, 3] = max_dd
                outcomes[path, 4] = mark
                if outcomes[path, 0] != 0:
                    break
                high_water = max(high_water, mark)
            if outcomes[path, 0] != 0:
                break
            balance_offset += books[block, size - 1, 2]
            trades += books[block, size - 1, 3]
    return outcomes


def book_events(books):
    changed = np.any(books[:, 1:] != books[:, :-1], axis=2)
    keep = np.column_stack((np.ones(len(books), dtype=bool), changed))
    keep[:, ::MINUTES] = True
    keep[:, MINUTES - 1::MINUTES] = True
    rows = [np.flatnonzero(row) for row in keep]
    events = np.full((len(rows), max(map(len, rows))), -1, dtype=np.int32)
    for index, row in enumerate(rows):
        events[index, :len(row)] = row
    return events


def summarize(outcomes):
    outcome, days, trades, drawdown, terminal = outcomes.T
    passed = outcome == 1
    tail_size = max(1, math.ceil(len(outcome) * .01))
    return {"paths": len(outcome), "pass_probability": float(passed.mean()),
            "breach_probability": float((outcome >= 2).mean()),
            "daily_breach_probability": float(np.isin(outcome, [2, 4]).mean()),
            "max_breach_probability": float(np.isin(outcome, [3, 4]).mean()),
            "timeout_probability": float((outcome == 0).mean()),
            "mean_days_to_pass_conditional": float(days[passed].mean()) if passed.any() else None,
            "mean_trades_to_pass_conditional": float(trades[passed].mean()) if passed.any() else None,
            "mean_trades_all_paths": float(trades.mean()), "mean_terminal_pnl_usd": float(terminal.mean()),
            "cvar99_peak_drawdown_usd": float(np.partition(drawdown, -tail_size)[-tail_size:].mean())}


def scenario_grid(finalists, paths, splits, embargo_seconds, stresses, contract_path=CONTRACTS):
    if "CRYPTO" not in finalists or not contract_path.exists():
        return {"status": "unavailable: no crypto replay or dated MT5 contract audit"}
    dataset = json.loads(contract_path.read_text(encoding="utf-8"))
    contracts = {}
    for row in dataset["symbols"]:
        symbol = str(row.get("msym", "")).partition(".")[0]
        if not symbol.endswith("USD") or row.get("trade_mode") != 4:
            continue
        values = [row.get(key) for key in ("contract_size", "vol_min", "vol_step", "spread_bps")]
        if all(isinstance(value, (int, float)) and math.isfinite(value) and value > 0 for value in values):
            contracts[row["sym"]] = tuple(values)
    group, selected, mask = finalists["CRYPTO"]
    contenders = {"z2_bos_proxy": group}
    if selected != "z2_bos_proxy":
        contenders[f"z2_bos_proxy_{selected}_observable"] = group.loc[group[selected].notna()]
        contenders[selected] = group.loc[mask]
    results = {}
    for split in ("OOS1", "OOS2"):
        begin, end = splits[split]
        high = min(end, math.floor((group.confirmedAt.max() + embargo_seconds) / DAY) * DAY)
        base = group[group.confirmedAt.ge(begin) & group.confirmedAt.add(embargo_seconds).lt(end)]
        if base.empty:
            continue
        low = max(begin, int(base.confirmedAt.min()) // DAY * DAY)
        for candidate, subset in contenders.items():
            partition = subset.loc[subset.index.intersection(base.index)]
            for stress in stresses:
                books, coverage = block_books(partition, low, high, stress, contracts)
                if not len(books):
                    continue
                events = book_events(books)
                draws = np.random.default_rng(20261218).integers(0, len(books), (paths, math.ceil(HORIZON_DAYS / BLOCK_DAYS)))
                for phase, target in (("P1", 500.0), ("P2", 200.0)):
                    for daily_pct in (3.5, 5.0):
                        key = f"{split}:{candidate}:{stress:g}x:{phase}:{daily_pct:g}%"
                        results[key] = {**coverage, **summarize(walk_paths(books, events, draws, target, START_BALANCE * daily_pct / 100))}
                print(f"  {split} {candidate} {stress:g}x: {coverage}", flush=True)
        print(f"Monte Carlo done: {split}", flush=True)
    return {"protocol": "Crypto-only, matched bootstrap draws; contiguous seven UTC-calendar-day blocks, flat at seams, 90-calendar-day horizon, normalized $5000 starting balance. Static 10% overall floor, UTC prior closed balance daily anchor, at most four concurrent legs, one per symbol. Candidate-observable proxy controls for feature availability.",
            "limitations": "Scenario, not program odds: no verified phase baseline, broker minute bid/ask, historical max lot/currency valuation, exact fees/swap, synchronized intraminute portfolio marks, broker reset and profit/day eligibility rules, or active Legend baseline. Minute adverse sums can overstate drawdown; seam closes alter exits. Targets use the requested absolute scenarios, not advertised plan terms.",
            "contract_audit_timestamp": dataset.get("generated_utc"),
            "crypto_contract_symbols": sorted(set(group.sym) & contracts.keys()), "scenarios": results}
