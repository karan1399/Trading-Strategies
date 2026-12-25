"""Calendar-clustered inference, chronological allocation and paired scenario paths."""

import math

import numpy as np
import pandas as pd
from numba import njit
from scipy.stats import kurtosis, norm, rankdata, skew

from liquidation_terminal.research.initiation_rules import DAY, DELTA, EMBARGO, METALS, YEARS, boundary
from liquidation_terminal.research.initiation_replay import HORIZON

STRESSES = {"gross": (0, "cost_mk"), "maker": (1, "cost_mk"), "maker2": (2, "cost_mk"), "taker": (1, "cost_tk")}
BOOTSTRAPS = 6000
PATHS = 10000
SEED = 545102
BLOCK = 14


def eligibility(frame, bucket):
    if bucket == "D11c":
        return frame[frame.sym.isin(DELTA)]
    if bucket == "UNSEEN22":
        return frame[~frame.sym.isin(DELTA)]
    return frame


def allocate(frame, bucket, release_on_exit=False):
    frame = eligibility(frame, bucket).sort_values(["entry_ts", "priority", "sym", "direction"], kind="stable")
    open_until = {}
    picked = []
    for row in frame.itertuples():
        open_until = {symbol: ends for symbol, ends in open_until.items() if ends > row.entry_ts or (ends == row.entry_ts and not release_on_exit)}
        metal = row.sym in METALS
        if row.sym in open_until or (bucket == "D11c" and sum((sym in METALS) == metal for sym in open_until) >= (1 if metal else 2)):
            continue
        open_until[row.sym] = row.exit_ts
        picked.append(row.Index)
    return frame.loc[picked].copy()


def spread_fold(frame, year, last):
    start = boundary(year)
    end = min(boundary(year + 1), last)
    return frame.loc[frame.entry_ts.ge(start + EMBARGO) & frame.entry_ts.add(HORIZON * 60).lt(end)]


def daily(frame, values, days):
    keys = (frame.exit_ts.to_numpy(dtype=np.int64) - 1) // DAY
    amounts = np.asarray(values, dtype=np.float64)
    if not np.isin(keys, days).all():
        raise ValueError("Trade exits outside the metrics calendar")
    daily_values = pd.Series(amounts, index=keys).groupby(level=0).sum()
    return daily_values.reindex(days, fill_value=0.0).to_numpy()


def dd(series):
    curve = np.r_[0.0, np.cumsum(series)]
    return float(np.max(np.maximum.accumulate(curve) - curve))


def sharpe(series):
    std = np.std(series, ddof=1) if len(series) > 1 else 0
    return float(series.mean() / std) if std > 0 else np.nan


def dsr(series, trials, dispersion):
    sr = sharpe(series)
    if not np.isfinite(sr) or trials <= 1 or dispersion is None:
        return None
    euler = 0.5772156649015329
    hurdle = dispersion * ((1 - euler) * norm.ppf(1 - 1.0 / trials) + euler * norm.ppf(1 - 1.0 / (math.e * trials)))
    standard = 1 - skew(series, bias=False) * sr + (kurtosis(series, fisher=False, bias=False) - 1) * sr**2 / 4
    return float(norm.cdf((sr - hurdle) * math.sqrt((len(series) - 1) / standard))) if standard > 0 else None


def bootstrap_totals(series, paths=BOOTSTRAPS):
    padded = np.r_[series, series[:BLOCK - 1]]
    sums = np.convolve(padded, np.ones(BLOCK), "valid")
    draw = np.random.default_rng(SEED).integers(0, len(series), (paths, len(series) // BLOCK))
    totals = sums[draw].sum(axis=1)
    tail = len(series) % BLOCK
    if tail:
        rest = np.convolve(padded, np.ones(tail), "valid")[:len(series)]
        totals += rest[np.random.default_rng(SEED + 1).integers(0, len(series), paths)]
    return np.quantile(totals, [0.025, 0.975]).tolist()


def hac(series):
    if len(series) < 8:
        return None
    centered = series - series.mean()
    lag = min(7, len(series) - 1)
    variance = (centered @ centered) / len(series)
    for step in range(1, lag + 1):
        variance += 2 * (1 - step / (lag + 1)) * (centered[step:] @ centered[:-step]) / len(series)
    return float(series.mean() / math.sqrt(variance / len(series))) if variance > 0 else None


def stats(values, series, trials=1, dispersion=None, ci=False):
    gains = values[values > 0].sum()
    losses = -values[values < 0].sum()
    drawdown = dd(series)
    return {"n": int(len(values)), "net_r": float(np.sum(values)), "daily_dd_r": drawdown,
            "calmar_r": float(series.mean() * 365.25 / drawdown) if drawdown > 0 else None,
            "hac_t": hac(series), "pf": float(gains / losses) if losses > 0 else None,
            "wr": float((values > 0).mean()) if len(values) else None,
            "dsr": dsr(series, trials, dispersion), "ci95_r": bootstrap_totals(series) if ci else None}


def rho(left, right, ranks=False):
    ok = np.isfinite(left) & np.isfinite(right)
    left, right = np.asarray(left)[ok], np.asarray(right)[ok]
    if len(left) < 20 or np.std(left) == 0 or np.std(right) == 0:
        return None
    if ranks:
        left, right = rankdata(left), rankdata(right)
    return float(np.corrcoef(left, right)[0, 1])


def feature_audit(data, features):
    output = {}
    for side, group in data.groupby("direction"):
        output[str(side)] = {}
        for split, part in (("IS", group[group.year.lt(2023)]), ("OOS", group[group.year.ge(2023)])):
            result = {}
            for name in features:
                observed = part.loc[part[name].notna() & part.gross_step5.notna()]
                sig = observed[name]
                gross = observed.gross_step5
                cost = observed.cost_mk
                result[name] = {"n": len(observed), "gross_ic": rho(sig, gross, True), "net_ic": rho(sig, gross - cost, True),
                                "net_2x_ic": rho(sig, gross - 2 * cost, True), "corr_cost_mk": rho(sig, cost),
                                "corr_atr_pct": rho(sig, observed.atr_pct)}
            output[str(side)][split] = result
    return output


def effective_assets(trades, days):
    if trades.sym.nunique() < 2:
        return None
    grid = trades.assign(day=(trades.exit_ts - 1) // DAY, pnl=trades.gross - trades.cost_mk)
    grid = grid.pivot_table(index="day", columns="sym", values="pnl", aggfunc="sum").reindex(days).fillna(0.0)
    grid = grid.loc[:, grid.std().gt(0)]
    if grid.shape[1] < 2:
        return None
    eigen = np.linalg.eigvalsh(grid.corr()).clip(0)
    return {"active_assets": grid.shape[1], "participation_ratio_of_daily_pnl": float(eigen.sum()**2 / (eigen @ eigen)),
            "pc1_share": float(eigen[-1] / eigen.sum())}


def mean_variance_weights(matrix):
    from scipy.optimize import minimize

    dimensions = matrix.shape[1]
    mu = matrix.mean(axis=0)
    cov = np.cov(matrix, rowvar=False)
    def loss(weights):
        return -(weights @ mu - 8 * (weights @ cov @ weights))
    res = minimize(loss, np.full(dimensions, 1.0 / dimensions), bounds=[(0.0, 1.0)] * dimensions,
                   constraints=[{"type": "ineq", "fun": lambda w: 1.0 - w.sum()},
                                {"type": "ineq", "fun": lambda w: 0.05 - dd(matrix @ w)}],
                   method="SLSQP", options={"maxiter": 150, "ftol": 1e-11})
    if res.success and res.x.sum() <= 1.0 + 1e-8 and dd(matrix @ res.x) <= 0.05000001:
        return res.x, "solved"
    return np.zeros(dimensions), f"cash fallback: {res.message}"


@njit(cache=True)
def simulate(series, draws, horizon, target, daily_limit, overall):
    out = np.zeros((len(draws), 4))
    for path in range(len(draws)):
        equity = high = maxdd = 0.0
        for day in range(horizon):
            index = (draws[path, day // BLOCK] + day % BLOCK) % len(series)
            change = series[index]
            equity += change
            high = max(high, equity)
            maxdd = max(maxdd, high - equity)
            out[path, 1] = day + 1
            if -change >= daily_limit or equity <= -overall:
                out[path, 0] = 2 if -change >= daily_limit else 3
                break
            if equity >= target:
                out[path, 0] = 1
                break
        out[path, 2], out[path, 3] = equity, maxdd
    return out


def scenario_metrics(series):
    horizon = 180
    draws = np.random.default_rng(SEED).integers(0, len(series), (PATHS, math.ceil(horizon / BLOCK)))
    table = {}
    for target in (0.05, 0.08, 0.10):
        for stop in (0.08, 0.10):
            values = simulate(series, draws, horizon, target, 0.05, stop)
            status, days, _, peak_dd = values.T
            passed = status == 1
            tail = math.ceil(len(status) * .01)
            table[f"target_{target}_overall_{stop}"] = {
                "pass_probability": float(passed.mean()), "median_days_conditional": float(np.median(days[passed])) if passed.any() else None,
                "daily_stop_probability": float((status == 2).mean()), "overall_stop_probability": float((status == 3).mean()),
                "timeout_probability": float((status == 0).mean()), "var95_peak_dd": float(np.quantile(peak_dd, .95)),
                "cvar99_peak_dd": float(np.partition(peak_dd, -tail)[-tail:].mean()),
            }
    return table
