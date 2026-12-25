"""Offline diagnostics for the historical :3058 ablation, plus a query-only ledger snapshot."""

import ast
from itertools import combinations
import json
import math
from pathlib import Path
import sqlite3

import numpy as np
import pandas as pd
from scipy.stats import kurtosis, norm, rankdata, skew
import statsmodels.api as sm

from research.fib360_edge_study import load_all
from research.optimize_3058_heatmap import prep_fast
from research.sl_avoidance_deep_audit import build_btc_lookup, run_sim

ROOT = Path(__file__).resolve().parents[1]
DAY = 86400
BAR = 1800


def summarize(values):
    returns = np.asarray(values, dtype=float)
    equity = np.r_[0.0, returns.cumsum()]
    std = returns.std(ddof=1)
    return {"total_r": float(returns.sum()), "drawdown_r": float(np.max(np.maximum.accumulate(equity) - equity)),
            "annualized_sharpe": float(np.sqrt(365) * returns.mean() / std) if std else None}


def aggregate(trades, days, clock):
    series = trades.groupby((trades[clock] + BAR - 1) // DAY).exit_r.sum()
    return series.reindex(days, fill_value=0.0).to_numpy()


def marked_daily(trades, assets, days):
    increments = np.zeros(len(days))
    for symbol, group in trades.groupby("sym"):
        bars = assets[symbol]
        stamps = np.asarray(bars["ts"]) + BAR
        prices = np.asarray(bars["cl"])
        for trade in group.itertuples():
            opened = trade.et + BAR
            closed = trade.et_exit + BAR
            open_day = (opened - 1) // DAY
            close_day = (closed - 1) // DAY
            current = -0.0004 * trade.ent / trade.risk
            increments[open_day - days[0]] += current
            for day in range(open_day, close_day):
                cutoff = (day + 1) * DAY
                idx = np.searchsorted(stamps, cutoff, side="right") - 1
                value = (trade.ent - prices[idx]) / trade.risk - 0.0004 * trade.ent / trade.risk
                increments[day - days[0]] += value - current
                current = value
            increments[close_day - days[0]] += trade.exit_r - current
    if not np.isclose(increments.sum(), trades.exit_r.sum()):
        raise ValueError("Daily marked P&L does not reconcile")
    return increments


def archives():
    source = (ROOT / "research/sl_avoidance_deep_audit.py").read_text(encoding="utf-8")
    node = next(node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name) and node.target.id == "variants")
    return ast.literal_eval(node.value)


def finite_search(matrix):
    def sr(values):
        return values.mean(axis=0) / np.maximum(values.std(axis=0, ddof=1), 1e-12)

    dispers = float(sr(matrix).std(ddof=1))
    base = matrix[:, 0]
    observed = float(sr(base))
    denom = 1 - skew(base, bias=False) * observed + (kurtosis(base, fisher=False, bias=False) - 1) * observed**2 / 4
    dsr = {}
    for count in (matrix.shape[1], 283):
        expected = dispers * ((1 - np.euler_gamma) * norm.ppf(1 - 1 / count) + np.euler_gamma * norm.ppf(1 - 1 / (count * math.e)))
        dsr[count] = {"benchmark_daily_sr": float(expected), "dsr_iid_sensitivity": float(norm.cdf((observed - expected) * np.sqrt(len(base) - 1) / np.sqrt(denom)))}
    blocks = [block[2:-2] for block in np.array_split(np.arange(len(base)), 8)]
    percentiles = []
    for fit in combinations(range(8), 4):
        train = np.concatenate([blocks[idx] for idx in fit])
        test = np.concatenate([blocks[idx] for idx in range(8) if idx not in fit])
        winner = int(np.argmax(sr(matrix[train])))
        percentiles.append((rankdata(sr(matrix[test]))[winner] - .5) / matrix.shape[1])
    return {"daily_trial_sharpe_dispersion": dispers, "dsr": dsr, "cscv_splits": len(percentiles),
            "archived_variants_cscv_below_median": float(np.mean(np.array(percentiles) < .5))}


def beta_check(marked, by_symbol, days):
    factors = {}
    for sym in ("BTC", "QQQ", "XAU", "CL"):
        frame = by_symbol[sym]
        close = pd.Series(frame["cl"], index=pd.to_datetime(np.asarray(frame["ts"]) + BAR - 1, unit="s", utc=True))
        close = close.groupby(close.index.normalize()).last()
        idx = pd.to_datetime(np.r_[days[0]-1, days], unit="D", utc=True)
        sampled = close.reindex(idx, method="ffill")
        factors[sym] = 100 * np.log(sampled.where(sampled > 0)).diff().iloc[1:].to_numpy()
    factors = pd.DataFrame(factors, index=days)
    btc_total = float(factors.BTC.sum())
    complete = factors.notna().all(axis=1).to_numpy()
    marked, days, factors = marked[complete], days[complete], factors.loc[complete]
    fit = sm.OLS(marked, sm.add_constant(factors)).fit(cov_type="HAC", cov_kwds={"maxlags": 5})
    cutoff = int(pd.Timestamp("2026-11-07", tz="UTC").timestamp()) // DAY
    train = days < cutoff
    test = days >= cutoff + 2
    slopes = sm.OLS(marked[train], sm.add_constant(factors.loc[train])).fit().params.drop("const")
    forecast = factors.loc[test] @ slopes
    adjusted = marked[test] - forecast.to_numpy()
    return {"btc_window_log_return_pct": btc_total, "factor_complete_days": int(complete.sum()), "full_window_ex_post_r2": float(fit.rsquared),
            "full_window_slopes": fit.params.to_dict(), "full_window_intercept_hac_t": float(fit.tvalues["const"]),
            "full_window_factor_r": (factors.sum() * fit.params.drop("const")).to_dict(), "freeze_slopes": slopes.to_dict(),
            "test_days": int(test.sum()), "test_raw": summarize(marked[test]), "test_factor_adjusted": summarize(adjusted),
            "test_intercept_only_hac_t": float(sm.OLS(adjusted, np.ones(len(adjusted))).fit(cov_type="HAC", cov_kwds={"maxlags": 5}).tvalues[0])}


def cluster_check(trades, days):
    values = trades.exit_r.to_numpy()
    counts = trades.groupby("et").size().to_numpy()
    group = (trades.et + BAR - 1) // DAY
    centered = trades.assign(centered=values - values.mean()).groupby(group).centered.sum().reindex(days, fill_value=0).to_numpy()
    size = trades.groupby(group).size().reindex(days, fill_value=0).to_numpy()
    result = {}
    for length in (3, 5, 10):
        starts = np.random.default_rng(3058).integers(0, len(days), (10000, math.ceil(len(days) / length)))
        pick = ((starts[..., None] + np.arange(length)) % len(days)).reshape(len(starts), -1)[:, :len(days)]
        means = values.mean() + centered[pick].sum(axis=1) / size[pick].sum(axis=1)
        result[length] = {"variance_equivalent_trade_n": float(values.var(ddof=1) / means.var(ddof=1)),
                          "mean_r_ci95": np.quantile(means, [.025, .975]).tolist()}
    return {"entry_bars": len(counts), "max_entries_per_bar": int(counts.max()),
            "perfect_within_bar_dependence_kish_n": float(counts.sum()**2 / (counts @ counts)),
            "trades_entered_in_multi_trade_bars_pct": float(100 * counts[counts > 1].sum() / counts.sum()),
            "block_sensitivity": result}


def ledger():
    uri = (ROOT / "coinglass_live_3058/data/cg3058.db").as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        trades = pd.read_sql_query("SELECT * FROM trades WHERE mode='LIVE' AND status='CLOSED'", conn)
    funded = trades.loc[~trades.exit_reason.str.startswith("CANCELLED", na=False)]
    complete = funded.loc[funded.exit_px.notna()]
    result = {}
    for venue, rows in funded.groupby("venue"):
        result[venue] = {"filled_or_unresolved_count": len(rows), "r": float(rows.realized_r.sum()), "usd": float(rows.realized_usd.sum()),
                         "min_risk": float(rows.risk_usd.min()), "max_risk": float(rows.risk_usd.max()), "mean_risk": float(rows.risk_usd.mean())}
    result["book"] = {"usd_at_flat_one_dollar_per_stored_r": float(funded.realized_r.sum()), "recorded_usd": float(funded.realized_usd.sum()),
                      "stored_r_weighted_usd": float((funded.risk_usd * funded.realized_r).sum()),
                      "net_usd_when_exit_price_present_only": float(complete.realized_usd.sum()),
                      "weighted_r_using_stored_usd": float(funded.realized_usd.sum() / funded.risk_usd.sum())}
    return result


def main():
    fast = prep_fast(load_all())
    btc = build_btc_lookup(fast)
    by_symbol = {asset["s"]: asset for asset in fast}
    observed = np.concatenate([np.asarray(asset["ts"][288:]) for asset in fast])
    days = np.arange(observed.min() // DAY, (observed.max() + BAR - 1) // DAY + 1)
    variants = {name: pd.DataFrame(run_sim(fast, btc, **opts)) for name, opts in archives()}
    base = variants["BASE_LIVE"]
    net = base.exit_r
    conservative = base.assign(exit_r=net - 0.0006 * base.ent / base.risk - 0.10 * (base.reason == "SL"))
    base_marked = marked_daily(base, by_symbol, days)
    matrix = np.column_stack([aggregate(frame, days, "et_exit") for frame in variants.values()])
    output = {"bars_universe": len(fast), "calendar_days": len(days), "first_day": str(pd.Timestamp(days[0] * DAY, unit="s", tz="UTC").date()),
              "last_day": str(pd.Timestamp(days[-1] * DAY, unit="s", tz="UTC").date()),
              "replay": {"trades": len(base), "entry_attributed": summarize(aggregate(base, days, "et")),
                         "exit_realized": summarize(matrix[:, 0]), "mtm_eod_30m_proxy": summarize(base_marked),
                         "10bp_and_0p1r_extra_on_sl_reason": summarize(aggregate(conservative, days, "et_exit")),
                         "p95_hold_days": float(np.quantile((base.et_exit - base.et) / DAY, .95)),
                         "max_hold_days": float((base.et_exit - base.et).max() / DAY)},
              "clusters": cluster_check(base, days), "beta": beta_check(base_marked, by_symbol, days),
              "joint_search": finite_search(matrix), "ledger": ledger()}
    focus = ("BASE_LIVE", "F5_FRZ>0.5", "F1_PART50_1.5R_BE", "F6_MAX_PER_BAR_3", "F6_MAX_OPEN_10")
    output["variants"] = {}
    for name in focus:
        rows = variants[name]
        values = rows.exit_r
        common = base.merge(rows, on=["sym", "et"], suffixes=("_base", "_variant"))
        output["variants"][name] = {"n": len(rows), "pf": float(values[values > 0].sum() / -values[values < 0].sum()),
                                    "mean_r": float(values.mean()), "exit_realized": summarize(aggregate(rows, days, "et_exit")),
                                    "same_symbol_and_entry_bar": len(common),
                                    "paired_total_r_delta": float((common.exit_r_variant - common.exit_r_base).sum())}
    print(json.dumps(output, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
