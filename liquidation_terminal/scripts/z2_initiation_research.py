"""Offline Z2+BOS initiation benchmark; no live-store or execution access."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import duckdb
from numba import njit
import numpy as np
import pandas as pd
from scipy.stats import kurtosis, norm, skew

from liquidation_terminal.engine.liq_fp_ml import ema_series
from liquidation_terminal.server.inhouse_quant_models import compute_ou_half_life, compute_variance_ratio

ROOT = Path(__file__).resolve().parents[2]
ARCHIVE = ROOT / "historical_data/binance_footprint/derived"
DATABASE = ROOT / "data/orderflow_liq.duckdb"
SPLITS = {"IS": (0, 1704067200), "VAL": (1704067200, 1735689600),
          "OOS1": (1735689600, 1767225600), "OOS2": (1767225600, 1798761600)}
HORIZON = 4320
DAY = 86400
STRESSES = (1.5, 2.0)
FEATURES = (
    "volComp", "gk_compression", "gjr_compression", "variance_ratio", "ou_persistence",
    "signed_flow", "bulk_toxicity", "kyle_accel", "liq_activity", "btc_lead", "hmm_expansion",
)


@njit
def minute_path(bars, stop, direction):
    """Next-open fill, fixed shelf, adverse gap/stop first, then TP, then update trail."""
    entry = bars[0, 0]
    risk = (entry - stop) * direction
    marks = np.empty(len(bars), dtype=np.float32)
    lows = np.empty(len(bars), dtype=np.float32)
    if entry <= 0 or risk <= 0:
        return entry, risk, marks[:0], lows[:0]
    lock = -1.0
    for index, (op, hi, lo, close) in enumerate(bars):
        open_r = direction * (op - entry) / risk
        favorable = direction * ((hi if direction > 0 else lo) - entry) / risk
        adverse = direction * ((lo if direction > 0 else hi) - entry) / risk
        if open_r <= lock or adverse <= lock:
            marks[index] = lows[index] = min(open_r, lock)
            return entry, risk, marks[:index + 1], lows[:index + 1]
        lows[index] = adverse
        if favorable >= 3.5:
            marks[index] = 3.5
            return entry, risk, marks[:index + 1], lows[:index + 1]
        marks[index] = direction * (close - entry) / risk
        if favorable >= 1.5:
            lock = -0.65
    return entry, risk, marks, lows


@njit
def forward_states(values, low_mean, high_mean, low_std, high_std):
    expansion = 0.5
    output = np.full(len(values), np.nan)
    for index, value in enumerate(values):
        if not np.isfinite(value):
            expansion = 0.5
            continue
        prior = 0.05 + 0.90 * expansion
        calm = math.exp(-0.5 * ((value - low_mean) / low_std) ** 2) / low_std
        active = math.exp(-0.5 * ((value - high_mean) / high_std) ** 2) / high_std
        denom = prior * active + (1 - prior) * calm
        expansion = prior * active / denom if denom > 0 else prior
        output[index] = expansion
    return output


@njit
def gjr_sigma(returns, initial_var):
    variance = initial_var
    result = np.full(len(returns), np.nan)
    for index, ret in enumerate(returns):
        if not np.isfinite(ret):
            variance = initial_var
            continue
        variance = 0.045 * initial_var + (0.06 + 0.05 * (ret < 0)) * ret * ret + 0.87 * variance
        result[index] = math.sqrt(variance)
    return result


def hourly_features(frame):
    hour = frame.set_index("close_ts").reindex(range(int(frame.close_ts.min()), int(frame.close_ts.max()) + 1, 3600))
    logged = np.log(hour.c.where(hour.c > 0))
    move = logged.diff()
    dollar_flow = (2 * hour.tbv_qvol - hour.qvol).where(hour.qvol.gt(0) & hour.tbv_qvol.between(0, hour.qvol))
    vol = hour.qvol.where(dollar_flow.notna()).rolling(24).sum()
    signed = dollar_flow.rolling(24).sum() / vol
    toxicity = dollar_flow.abs().rolling(24).sum() / vol
    impact = move.rolling(24).cov(dollar_flow) / dollar_flow.rolling(24).var().replace(0, np.nan)
    gk = (0.5 * np.log(hour.h / hour.l) ** 2 - (2 * np.log(2) - 1) * np.log(hour.c / hour.o) ** 2).clip(lower=0)
    activity = (hour.real_long_liq_usd + hour.real_short_liq_usd).where(hour.intake_ok.eq(True))
    activity = np.log1p(activity)
    features = pd.DataFrame({
        "gk_compression": -np.sqrt(gk.rolling(12).mean() / gk.rolling(96).mean().replace(0, np.nan)),
        "signed_flow": signed,
        "bulk_toxicity": toxicity - toxicity.shift(24),
        "kyle_accel": (impact - impact.shift(24)) * 1e9,
        "liq_activity": (activity.ewm(halflife=4, min_periods=48).mean() - activity.rolling(96).mean()).where(activity.rolling(96).max().gt(0)),
        "btc_lead": logged.diff(4).shift(1),
    })
    train = move.loc[move.index < SPLITS["IS"][1]].dropna().iloc[:720]
    if len(train) == 720 and train.var() > 0:
        sigma = pd.Series(gjr_sigma(move.to_numpy(), train.var()), index=move.index)
        features["gjr_compression"] = -sigma / sigma.rolling(96).mean().replace(0, np.nan)
        observed = np.log1p(move.abs() / math.sqrt(train.var()))
        train_observed = observed.loc[train.index]
        middle = train_observed.median()
        calm, active = train_observed[train_observed <= middle], train_observed[train_observed > middle]
        if calm.std() > 0 and active.std() > 0:
            features["hmm_expansion"] = forward_states(observed.to_numpy(), calm.mean(), active.mean(), calm.std(), active.std())
        features.loc[features.index <= train.index[-1], ["gjr_compression", "hmm_expansion"]] = np.nan
    return features, hour.c


def read_feature_panel():
    frame = pd.read_parquet(ARCHIVE / "z2_6y_signals_panel.parquet", columns=[
        "sym", "asset_class", "side", "spikeAt", "confirmBarAt", "confirmedAt", "sl", "zScore", "volComp",
    ]).sort_values(["confirmedAt", "sym", "side", "spikeAt"]).reset_index(drop=True)
    frame = frame[(frame.confirmedAt.eq(frame.confirmBarAt + 1800)) & frame.spikeAt.le(frame.confirmBarAt)
                  & np.where(frame.side.eq("long"), frame.zScore.gt(3), frame.zScore.gt(2))].reset_index(drop=True)
    with duckdb.connect(str(DATABASE), read_only=True) as db:
        bars = db.execute("""
            SELECT symbol, tf, close_ts, o,h,l,c,qvol,tbv_qvol,real_long_liq_usd,real_short_liq_usd,
                   TRUE AS intake_ok FROM orderflow_liq_bars
            WHERE tf IN ('h1','h4') AND is_closed AND close_ts=ts+CASE tf WHEN 'h1' THEN 3600 ELSE 14400 END
                AND observed_minutes=expected_minutes AND least(o,h,l,c)>0
            ORDER BY symbol,tf,close_ts
        """).df()
    btc, _ = hourly_features(bars[(bars.symbol.eq("BTC")) & bars.tf.eq("h1")])
    groups = []
    for sym, candidates in frame.groupby("sym", sort=False):
        hour, close = hourly_features(bars[bars.symbol.eq(sym) & bars.tf.eq("h1")])
        hour["btc_lead"] = btc.btc_lead if sym != "BTC" and candidates.asset_class.iloc[0] == "CRYPTO" else np.nan
        h4 = bars[bars.symbol.eq(sym) & bars.tf.eq("h4")].copy()
        h4["trend"] = np.sign(ema_series(h4.c.to_numpy(), 89) - ema_series(h4.c.to_numpy(), 233))
        h4.iloc[:232, h4.columns.get_loc("trend")] = np.nan
        aligned = pd.merge_asof(candidates, h4[["close_ts", "trend"]], left_on="confirmedAt", right_on="close_ts", tolerance=14399)
        aligned = aligned.rename(columns={"close_ts": "trend_asof_ts"})
        direction = np.where(aligned.side.eq("long"), 1, -1)
        aligned = aligned[aligned.trend.eq(direction)].copy()
        aligned = pd.merge_asof(aligned, hour.rename_axis("asof_ts").reset_index(), left_on="confirmedAt", right_on="asof_ts", tolerance=3599)
        aligned = aligned[aligned.asof_ts.notna()].copy()
        aligned["variance_ratio"] = np.nan
        aligned["ou_persistence"] = np.nan
        window_starts = close.index.get_indexer(aligned.asof_ts.to_numpy())
        for row_index, hour_index in enumerate(window_starts):
            if hour_index < 48:
                continue
            sample = close.iloc[hour_index - 48:hour_index + 1].to_numpy()
            if np.isfinite(sample).all():
                aligned.iat[row_index, aligned.columns.get_loc("variance_ratio")] = compute_variance_ratio(sample)[0]
                aligned.iat[row_index, aligned.columns.get_loc("ou_persistence")] = compute_ou_half_life(sample, 60)["halfLifeBars"]
        for feature in ("signed_flow", "btc_lead"):
            aligned[feature] *= np.where(aligned.side.eq("long"), 1, -1)
        groups.append(aligned)
    joined = pd.concat(groups, ignore_index=True)
    return joined.sort_values(["confirmedAt", "sym", "side", "spikeAt"]).reset_index(drop=True)


def replay_panel(frame):
    replayed = []
    for sym, group in frame.groupby("sym", sort=False):
        path = ARCHIVE / "m1_ohlc" / f"{sym}USDT_m1.parquet"
        if not path.exists():
            continue
        minute = pd.read_parquet(path)
        ts = minute.bar_1m.to_numpy(np.int64)
        prices = minute[["o", "h", "l", "c"]].to_numpy(np.float64)
        for row in group.itertuples(index=False):
            start = np.searchsorted(ts, row.confirmedAt)
            end = start + HORIZON
            if end > len(ts) or ts[start] != row.confirmedAt or np.any(np.diff(ts[start:end]) != 60):
                continue
            window = prices[start:end]
            if not (np.isfinite(window).all() and (window > 0).all()):
                continue
            entry, risk, marks, lows = minute_path(window, row.sl, 1 if row.side == "long" else -1)
            if len(marks):
                replayed.append({**row._asdict(), "fill": entry, "stop_risk_px": risk, "gross_r": float(marks[-1]),
                                 "exit_ts": row.confirmedAt + 60 * len(marks), "marks": marks, "lows": lows})
    return pd.DataFrame(replayed).sort_values(["confirmedAt", "sym", "side", "spikeAt"]).reset_index(drop=True)


def daily_r(frame, values, low, high):
    days = (frame.exit_ts.to_numpy(np.int64) - 1) // DAY - low // DAY
    return np.bincount(days, weights=values, minlength=math.ceil(high / DAY) - low // DAY)


def stats(values, daily, trial_sharpes):
    n = len(daily)
    mean = daily.mean()
    centered = daily - mean
    lag = min(5, n - 1)
    lrv = centered @ centered / n
    for step in range(1, lag + 1):
        lrv += 2 * (1 - step / (lag + 1)) * (centered[step:] @ centered[:-step]) / n
    path = np.r_[0.0, np.cumsum(daily)]
    dd = float(np.max(np.maximum.accumulate(path) - path))
    sharpe = mean / daily.std(ddof=1) if n > 1 and daily.std(ddof=1) > 0 else None
    dsr = None
    trials = len(trial_sharpes)
    if sharpe is not None and trials >= 2:
        expected_max = np.std(trial_sharpes, ddof=1) * (
            (1 - np.euler_gamma) * norm.ppf(1 - 1 / trials) + np.euler_gamma * norm.ppf(1 - 1 / (trials * math.e)))
        denom = 1 - skew(daily, bias=False) * sharpe + (kurtosis(daily, fisher=False, bias=False) - 1) * sharpe**2 / 4
        if denom > 0:
            dsr = float(norm.cdf((sharpe - expected_max) * math.sqrt((n - 1) / denom)))
    return {"n": len(values), "ev_r": float(np.mean(values)) if len(values) else None,
            "hac_daily_t": float(mean / math.sqrt(lrv / n)) if lrv > 0 else None,
            "calmar_r_annualized": float(mean * 365 / dd) if dd > 0 else None, "daily_dd_r": dd, "dsr": dsr,
            "dsr_effective_trial_sharpes": trials}


def benchmark(frame):
    results, finalists = {}, {}
    for asset_class, group in frame.groupby("asset_class"):
        masks = {"z2_bos_proxy": pd.Series(True, index=group.index)}
        thresholds = {}
        train = group[group.confirmedAt.add(HORIZON * 60).lt(SPLITS["IS"][1])]
        for feature in FEATURES:
            if feature == "btc_lead" and asset_class != "CRYPTO":
                continue
            values = train[feature].dropna() if feature in train else pd.Series(dtype=float)
            if len(values) >= 60 and values.nunique() >= 5:
                thresholds[feature] = float(values.quantile(0.60))
                masks[feature] = group[feature].ge(thresholds[feature])
        partitions = {}
        selection = "z2_bos_proxy"
        last_label = int(group.confirmedAt.max()) + HORIZON * 60 + 1
        for split, (low, high) in SPLITS.items():
            partition = group[group.confirmedAt.ge(low) & group.confirmedAt.add(HORIZON * 60).lt(high)]
            if partition.empty:
                partitions[split] = {"coverage": 0}
                continue
            low = max(low, int(group.confirmedAt.min()))
            high = min(high, last_label)
            cost_r = 0.0012 * partition.fill / partition.stop_risk_px
            table = {}
            for stress in STRESSES:
                returns = partition.gross_r - stress * cost_r
                sampled = {name: partition.loc[mask.reindex(partition.index)] for name, mask in masks.items()}
                daily = {name: daily_r(rows, returns.loc[rows.index], low, high) for name, rows in sampled.items()}
                sharpes = [series.mean() / series.std(ddof=1) if series.std(ddof=1) > 0 else 0.0 for series in daily.values()]
                table[str(stress)] = {name: stats(returns.loc[rows.index], daily[name], sharpes) for name, rows in sampled.items()}
            if split == "VAL":
                scores = table["2.0"]
                eligible = {name: score for name, score in scores.items() if name != selection and score["n"] >= 30
                            and score["hac_daily_t"] is not None and score["ev_r"] > scores[selection]["ev_r"]}
                if eligible:
                    selection = max(eligible, key=lambda name: eligible[name]["hac_daily_t"])
            partitions[split] = {"coverage": len(partition), "metrics": table}
        finalists[asset_class] = (group, selection, masks[selection])
        results[asset_class] = {"frozen_is_thresholds": thresholds, "val_selected": selection,
                                "trials_m_including_proxy": len(masks), "splits": partitions}
    return results, finalists


def main():
    from liquidation_terminal.scripts.z2_initiation_mc import CONTRACTS, scenario_grid

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--paths", type=int, default=10_000)
    parser.add_argument("--contracts", type=Path, default=CONTRACTS)
    args = parser.parse_args()
    if args.paths < 1:
        parser.error("paths must be positive")
    features = read_feature_panel()
    print("Causally joined trend-qualified rows:", features.groupby("asset_class").size().to_dict(), flush=True)
    panel = replay_panel(features)
    print("Minute replay rows:", panel.groupby("asset_class").size().to_dict(), flush=True)
    results, finalists = benchmark(panel)
    report = {
        "promotion": "BLOCKED: no timestamped historical Legend trap/BOS0 decisions or broker execution replay",
        "baseline": "Trend-qualified Z2+BOS proxy, not the active Legend baseline; inherited candidate universe, not a new entry generator",
        "protocol": "Closed H1 and H4 backward as-of joins; next minute open; 72h purges; IS quantile 60%; one VAL-selected candidate per class; no tuning on OOS. Archives were previously viewed, not pristine holdouts.",
        "statistics": "Round-trip cost 12 bps x stress / stop fraction. Newey-West Bartlett lag 5 on calendar daily R. DSR uses observed daily Sharpe dispersion across this report's trials, not lifetime research M.",
        "limitations": {"not_in_panel": ["FX", "INDICES/EQUITIES"], "not_reconstructed": [
            "historical Legend veto/risk boost", "quote-event MLOFI", "volume-clock VPIN", "event-time Hawkes",
            "matched spot/perp CVD and Coinbase premium", "resting-order cancellations/absorption", "DXY/US10Y/QQQ lead-lag",
        ], "proxies": "Time-bar toxicity, binned liquidation decay, fixed-coefficient GJR with IS variance, forward-only Gaussian HMM with fixed transitions."},
        "benchmark": results,
        "simulation": scenario_grid(finalists, args.paths, SPLITS, 60 * HORIZON, STRESSES, args.contracts),
    }
    args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(args.output, flush=True)


if __name__ == "__main__":
    main()
