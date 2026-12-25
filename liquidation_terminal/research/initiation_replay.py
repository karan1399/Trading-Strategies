"""Adverse-first minute replay and a deliberately simple discrete stopping model."""

import numpy as np
import pandas as pd
from numba import njit

from liquidation_terminal.research.initiation_rules import BAR, EMBARGO, YEARS, boundary

HORIZON = 7200
MODES = ("step5", "step3", "chandelier", "partial", "bellman")
MARK_GRID = np.arange(-1.0, 5.01, 0.25)


def fit_boundary(frame):
    """Backward induction with a risk-neutral value objective and one-bar waiting penalty."""
    trend = np.sign(frame.close - frame.close.ewm(span=233 * 8, min_periods=233 * 8, adjust=False).mean())
    step = ((frame.close.shift(-1) - frame.close) * trend / (2.25 * frame.atr14)).where(frame.index.to_series().diff(-1).eq(-BAR))
    comp = frame.vol_comp.le(0.85)
    values = {}
    for year in YEARS:
        train = (frame.index + 2 * BAR <= boundary(year) - EMBARGO) & step.notna().to_numpy()
        for regime in (0, 1):
            sample = step.loc[train & (comp == bool(regime))].to_numpy()
            if len(sample) < 480:
                continue
            shifts = np.clip(np.rint(sample * 4).astype(int), -24, 24)
            weights = np.bincount(shifts + 24, minlength=49) / len(sample)
            destinations = np.clip(np.arange(len(MARK_GRID))[:, None] + np.arange(-24, 25)[None, :], 0, len(MARK_GRID) - 1)
            value = MARK_GRID.copy()
            exercise = np.zeros((241, len(value)), dtype=bool)
            for bar in range(1, 241):
                continuation = np.sum(value[destinations] * weights, axis=1) - 0.0025
                exercise[bar] = MARK_GRID >= continuation
                value = np.maximum(MARK_GRID, continuation)
                value[0], value[-1] = MARK_GRID[0], MARK_GRID[-1]
            values[(year, regime)] = exercise
    return values


@njit(cache=True)
def replay(ts, prices, bar_ts, atr, first, bar, direction, mode, entry, policy, limit):
    risk = 2.25 * atr[bar]
    if first >= len(ts) or ts[first] != bar_ts[bar] + BAR or risk <= 0 or not np.isfinite(risk):
        return np.nan, 0, 0
    stop = -1.0
    best = 0.0
    bank, remaining = 0.0, 1.0
    target = 3.0 if mode == 1 else (np.inf if mode == 2 else 5.0)
    trail_atr = atr[bar]
    max_minutes = min(HORIZON, limit)
    for elapsed in range(max_minutes):
        idx = first + elapsed
        if idx >= len(ts) or ts[idx] != ts[first] + elapsed * 60:
            return np.nan, 0, 0
        op, hi, lo, close = prices[idx]
        if not (np.isfinite(op + hi + lo + close) and lo > 0 and lo <= min(op, close) and hi >= max(op, close)):
            return np.nan, 0, 0
        if elapsed and elapsed % 30 == 0:
            while bar + 1 < len(bar_ts) and bar_ts[bar + 1] + BAR <= ts[idx]:
                bar += 1
                if np.isfinite(atr[bar]) and atr[bar] > 0:
                    trail_atr = atr[bar]
            if mode == 4:
                previous = direction * (prices[idx - 1, 3] - entry) / risk
                state = min(24, max(0, int(np.rint((previous + 1) * 4))))
                if previous > 0 and policy[240 - elapsed // 30, state]:
                    return bank + remaining * direction * (op - entry) / risk, ts[idx], elapsed
        op_r = direction * (op - entry) / risk
        adverse = direction * ((lo if direction > 0 else hi) - entry) / risk
        favorable = direction * ((hi if direction > 0 else lo) - entry) / risk
        if adverse <= stop:
            return bank + remaining * min(op_r, stop), ts[idx] + 60, elapsed + 1
        if mode == 3 and remaining == 1.0 and favorable >= 2.0:
            bank, remaining = 1.0, 0.5
        if favorable >= target:
            return bank + remaining * target, ts[idx] + 60, elapsed + 1
        best = max(best, favorable)
        if mode == 2:
            if best >= 1.5:
                stop = max(stop, best - 3.0 * trail_atr / risk)
        else:
            if best >= 3.0:
                stop = max(stop, 1.50, best - max(1.5 * trail_atr / risk, 0.50))
            elif best >= 2.0:
                stop = max(stop, 0.35)
            elif best >= 1.5:
                stop = max(stop, -0.65)
    last = first + max_minutes - 1
    return bank + remaining * direction * (prices[last, 3] - entry) / risk, ts[last] + 60, max_minutes


TAKER = {"BTC": 10.11, "ETH": 10.67, "SOL": 11.94, "XRP": 12.61, "XAU": 2.08, "XAG": 4.34,
         "LINK": 12.58, "AAVE": 13.17, "UNI": 17.06, "LTC": 14.85, "BCH": 11.69}
NULL_POLICY = np.zeros((241, 25), dtype=np.bool_)


def replay_frame(candidates, frame, minute, symbol, metal, modes, baseline=False):
    cts = candidates.signal_open.to_numpy(np.int64) + BAR
    starts = np.searchsorted(minute.index.to_numpy(), cts)
    indices = frame.index.get_indexer(candidates.signal_open)
    bar_ts = frame.index.to_numpy(np.int64)
    minute_ts = minute.index.to_numpy(np.int64)
    prices = minute[["o", "h", "l", "c"]].to_numpy(np.float64)
    atr = frame.atr14.to_numpy(np.float64)
    policies = fit_boundary(frame) if "bellman" in modes else {}
    output = []
    for slot, row in enumerate(candidates.itertuples(index=False)):
        index, first, stamp = indices[slot], starts[slot], cts[slot]
        if index < 0 or first >= len(minute_ts) or minute_ts[first] != stamp or not np.isfinite(atr[index]) or atr[index] <= 0:
            continue
        entry = float(frame.close.iloc[index]) if baseline else prices[first, 0]
        if entry <= 0 or not np.isfinite(entry):
            continue
        regime = int(frame.vol_comp.iloc[index] <= 0.85)
        year = int(pd.Timestamp(stamp, unit="s", tz="UTC").year)
        maker_bps = 2.0 if metal else 4.0
        taker_bps = TAKER.get(symbol, 4.0 if metal else 12.5)
        result = {**row._asdict(), "entry_ts": int(stamp), "entry_px": entry, "year": year,
                  "atr_pct": atr[index] / entry, "bar_index": int(index), "first_minute": int(first),
                  "cost_mk": maker_bps * entry / (22500 * atr[index]), "cost_tk": taker_bps * entry / (22500 * atr[index])}
        for name in modes:
            policy = policies.get((year, regime), NULL_POLICY)
            if name == "bellman" and policy is NULL_POLICY:
                result[f"gross_{name}"] = np.nan
                result[f"exit_{name}"] = 0
                continue
            gross, exit_ts, _ = replay(minute_ts, prices, bar_ts, atr, int(first), int(index), row.direction,
                                         MODES.index(name), entry, policy, HORIZON)
            result[f"gross_{name}"] = gross
            result[f"exit_{name}"] = exit_ts
        output.append(result)
    return pd.DataFrame(output)
