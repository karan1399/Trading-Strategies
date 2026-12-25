"""Produce the offline benchmark, machine-readable audit, ranked notes and six-panel chart."""

import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
from matplotlib import pyplot as plt
import numpy as np
import pandas as pd
from scipy.stats import skew

from liquidation_terminal.research.initiation_replay import HORIZON, MODES, replay_frame
from liquidation_terminal.research.initiation_rules import BAR, COMMODITIES, DAY, DELTA, EMBARGO, FEATURES, METALS, RULES, YEARS, boundary, closed_ema, expanding_pc1, normalized_inputs, raw_signals
from liquidation_terminal.research.initiation_validation import BOOTSTRAPS, PATHS, STRESSES, allocate, bootstrap_totals, daily, dsr, effective_assets, feature_audit, mean_variance_weights, rho, scenario_metrics, sharpe, spread_fold, stats

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PANEL = Path.home() / ".gemini/antigravity/brain/4ed94c81-b1da-4868-8a7c-aec85386790d/scratch/q360_panel.parquet"
BUCKETS = ("ALL33", "UNSEEN22", "D11c")
BASE = "core_rescue"
PORTFOLIO_ZERO_RULE = "sweep20_oi"
EARLIEST = int(pd.Timestamp("2021-09-01", tz="UTC").timestamp())


def load_bars(path, stamp, cutoff, duration):
    frame = pd.read_parquet(path).sort_values(stamp)
    if frame[stamp].duplicated().any():
        raise ValueError(f"Duplicate timestamps: {path}")
    return frame[frame[stamp].add(duration).le(cutoff)].set_index(stamp)


def cached_baseline(frame, cache):
    close = frame.close
    h4 = closed_ema(frame, 8 * BAR, warmup=0, strict=False)
    h1 = closed_ema(frame, 2 * BAR, warmup=0, strict=False)
    ret = np.log(close).diff().fillna(0.0)
    scaled = ret / ret.shift(1).rolling(48, min_periods=24).std().clip(lower=1e-5)
    score = np.zeros(len(frame))
    acc = 0.0
    for idx, value in enumerate(scaled.fillna(0).to_numpy()):
        acc = max(0.0, acc + value - 0.5)
        score[idx] = acc
        if acc > 6:
            acc = 0.0
    idx = frame.index.get_indexer(cache.confirm_ts - BAR)
    spike = frame.index.get_indexer(cache.spike_ts)
    valid = (idx >= 0) & (spike >= 0)
    idx, spike = idx[valid], spike[valid]
    cache = cache.loc[valid].copy()
    price = close.to_numpy()[idx]
    e4 = h4.to_numpy()[idx]
    e1 = h1.to_numpy()[idx]
    stretch = (e4 - price) / price
    common = (cache.spk_above_vwap.eq(1) & cache.mv1h_atr.le(1.5) & cache.cfm_vwz.ge(-2.25) & cache.opp_trap.eq(0)
              & cache.vol_z.ge(1.0) & cache.oi_chg1.gt(-0.35) & cache.z_pm288.gt(1.3) & (stretch > 0))
    core = (stretch <= .15) & ((score[spike] >= 2.5) | cache.vol_comp.le(.85))
    rescue = (stretch > .15) & (price < e1) & (score[spike] >= 3.0)
    keep = common & (core | rescue)
    return cache.assign(signal_open=cache.confirm_ts - BAR, direction=-1, priority=-cache.z_pm288,
                        sleeve=np.where(core, "core", "rescue")).loc[keep]


def collect(dumps, minute_root, reference, cutoff):
    paths = sorted(dumps.glob("*.parquet"))
    if len(paths) != 33:
        raise ValueError(f"Expected ALL33; found {len(paths)} in {dumps}")
    major_series = []
    for sym in ("BTC", "ETH"):
        major = load_bars(dumps / f"{sym}.parquet", "ts", cutoff, BAR)
        move, flow = normalized_inputs(major)
        major_series.extend([move.rename(f"{sym.lower()}_r"), flow.rename(f"{sym.lower()}_flow")])
    leaders = pd.concat(major_series, axis=1).sort_index()
    leaders = leaders.reindex(range(int(leaders.index.min()), int(leaders.index.max()) + 1, BAR))
    market_returns = {}
    for path in paths:
        if path.stem not in COMMODITIES:
            inputs = pd.read_parquet(path, columns=["ts", "close"]).sort_values("ts").set_index("ts")
            close = inputs.close.loc[inputs.index + BAR <= cutoff]
            market_returns[path.stem] = np.log(close).diff().where(close.index.to_series().diff().eq(BAR))
    market_returns = pd.DataFrame(market_returns).sort_index()
    ref = pd.read_parquet(reference, columns=["sym", "side", "confirm_ts", "exit_ts", "spike_ts", "z_pm288", "spk_above_vwap", "mv1h_atr", "cfm_vwz", "opp_trap", "vol_z", "vol_comp", "oi_chg1", "cost_mk", "cost_tk", "r_step3"])
    ref = ref.loc[ref.side.eq("short") & ref.confirm_ts.le(cutoff)]
    raw, basis, published, coverage = [], [], [], {}
    for path in paths:
        sym = path.stem
        bars = load_bars(path, "ts", cutoff, BAR)
        minute = load_bars(minute_root / f"{sym}USDT_m1.parquet", "bar_1m", cutoff, 60)
        pc_residual = expanding_pc1(sym, market_returns).reindex(bars.index) if sym not in COMMODITIES | {"BTC", "ETH"} else np.full(len(bars), np.nan)
        signals, forecast_audit = raw_signals(sym, bars, leaders, pc_residual)
        baseline = cached_baseline(bars, ref[ref.sym.eq(sym)])
        pub = baseline.assign(entry_ts=baseline.confirm_ts, gross=baseline.r_step3 + baseline.cost_mk)
        published.append(pub)
        baseline = baseline[["sym", "signal_open", "direction", "priority", "sleeve"]]
        candidate = replay_frame(signals, bars, minute, sym, sym in METALS, ("step5",))
        replayed = replay_frame(baseline, bars, minute, sym, sym in METALS,
                                MODES if sym in DELTA else ("step5",), True)
        coverage[sym] = {"bars_30m": len(bars), "bars_1m": len(minute), "last_1m_open": int(minute.index[-1]),
                         "legend_liq_rows": int(bars.cg_long_liq_usd.notna().sum()), "synth_rows": int(bars.liq_source.str.startswith("synth_of").sum()),
                         "raw_candidates": len(signals), "raw_no_fill_or_replay": len(signals) - int(candidate.get("gross_step5", pd.Series(dtype=float)).notna().sum()),
                         "forecast_audit": forecast_audit,
                         "cached_reference_signals": len(baseline), "reference_no_fill_or_replay": len(baseline) - int(replayed.get("gross_step5", pd.Series(dtype=float)).notna().sum())}
        raw.append(candidate)
        basis.append(replayed)
        print(sym, coverage[sym], flush=True)
    return pd.concat(raw, ignore_index=True), pd.concat(basis, ignore_index=True), pd.concat(published, ignore_index=True), coverage


def strategy(frame, mode, priority=None):
    exists = frame[f"gross_{mode}"].notna()
    selected = frame.loc[exists, ["sym", "direction", "year", "entry_ts", "cost_mk", "cost_tk", f"gross_{mode}", f"exit_{mode}"]].copy()
    selected.columns = ["sym", "direction", "year", "entry_ts", "cost_mk", "cost_tk", "gross", "exit_ts"]
    selected["priority"] = 0.0 if priority is None else priority.loc[selected.index]
    return selected.reset_index(drop=True)


def metrics_book(raw, baseline, published, coverage, last):
    full_cols = np.arange(EARLIEST // DAY, (last + DAY - 1) // DAY)
    oos_cols = full_cols[full_cols >= boundary(2023) // DAY]
    is_cols = full_cols[full_cols < boundary(2023) // DAY]
    fixed = {BASE: strategy(baseline, "step5", baseline.priority), **{key: strategy(raw.loc[raw[key].eq(True)], "step5") for key in RULES}}
    exits = {name: strategy(baseline, name, baseline.priority) for name in MODES}
    strict_oos = {key: pd.concat([spread_fold(frame, year, last) for year in YEARS]) for key, frame in fixed.items()}
    details, chart_paths = {}, {}
    trial_count = len(fixed) + len(MODES) - 1 + 2
    stress_trials = 100
    for bucket in BUCKETS:
        legs = {key: allocate(frame, bucket) for key, frame in strict_oos.items()}
        runs = {key: daily(leg, leg.gross - leg.cost_mk, oos_cols) for key, leg in legs.items()}
        estimates = [sharpe(series) for series in runs.values() if np.isfinite(sharpe(series))]
        for name, trades in exits.items():
            if name != "step5":
                leg = allocate(pd.concat([spread_fold(trades, year, last) for year in YEARS]), bucket)
                sr = sharpe(daily(leg, leg.gross - leg.cost_mk, oos_cols))
                if np.isfinite(sr):
                    estimates.append(sr)
        dispersion = float(np.std(estimates, ddof=1)) if len(estimates) >= 2 else None
        table = {}
        for key, leg in legs.items():
            recent = {}
            for label, (mult, col) in STRESSES.items():
                ret = leg.gross - mult * leg[col]
                series = daily(leg, ret, oos_cols)
                recent[label] = stats(ret, series, stress_trials, dispersion, ci=label in ("maker", "maker2", "taker"))
                recent[label]["dsr_local"] = dsr(series, trial_count, dispersion)
            years = {}
            for year in range(2021, 2027):
                subset = leg[leg.year.eq(year)] if year in YEARS else allocate(fixed[key].loc[fixed[key].year.eq(year) & fixed[key].exit_ts.le(boundary(year + 1))], bucket)
                days = full_cols[(full_cols >= boundary(year) // DAY) & (full_cols < boundary(year + 1) // DAY)]
                years[str(year)] = stats(subset.gross - subset.cost_mk, daily(subset, subset.gross - subset.cost_mk, days))
            before = allocate(fixed[key].loc[fixed[key].entry_ts.add(HORIZON * 60).lt(boundary(2023) - EMBARGO)], bucket)
            historical = stats(before.gross - before.cost_mk, daily(before, before.gross - before.cost_mk, is_cols))
            mixed = None
            if key != BASE:
                candidates = pd.concat([strict_oos[BASE], strict_oos[key].assign(priority=1.0)], ignore_index=True)
                allocated_mix = allocate(candidates, bucket)
                portfolio = daily(allocated_mix, allocated_mix.gross - allocated_mix.cost_mk, oos_cols)
                delta = portfolio - runs[BASE]
                before_mix, after_mix = stats(np.empty(0), runs[BASE]), stats(np.empty(0), portfolio)
                mixed = {"return_corr": rho(runs[key], runs[BASE]), "admitted_incremental_r": float(delta.sum()),
                         "incremental_r_ci95": bootstrap_totals(delta), "delta_dd_r": after_mix["daily_dd_r"] - before_mix["daily_dd_r"],
                         **{f"delta_{field}": after_mix[field] - before_mix[field] if None not in (after_mix[field], before_mix[field]) else None for field in ("calmar_r", "hac_t")}}
            table[key] = {"oos": recent, "is": historical, "years": years, "orthogonality": mixed,
                          "asset_diversity": effective_assets(leg, oos_cols) if not leg.empty else None}
        details[bucket] = table
        if bucket == "D11c":
            chart_paths = runs
    ref_metrics = {}
    archived_universe = allocate(published, "ALL33")
    for bucket in BUCKETS:
        leg = allocate(archived_universe, "D11c", release_on_exit=True) if bucket == "D11c" else (
            archived_universe if bucket == "ALL33" else archived_universe.loc[~archived_universe.sym.isin(DELTA)])
        last_reference_day = max(full_cols[-1], (int(leg.exit_ts.max()) - 1) // DAY)
        reference_days = np.arange(full_cols[0], last_reference_day + 1)
        ref_metrics[bucket] = stats(leg.r_step3, daily(leg, leg.r_step3, reference_days))
    audit = feature_audit(raw.loc[raw.breakout_control.eq(True) | raw.sweep20_oi.eq(True) | raw.sweep48_oi.eq(True)], FEATURES)
    return details, audit, ref_metrics, trial_count, stress_trials, fixed, exits, oos_cols, chart_paths


def portfolios(baseline, fixed, exits, last, days):
    sample = {}
    for name, trades in exits.items():
        if name == "bellman":
            matched = exits["step5"].merge(trades[["sym", "entry_ts", "direction"]].drop_duplicates(), on=["sym", "entry_ts", "direction"])
            sample["step5_bellman_support"] = matched
        sample[name] = trades
    results = {}
    for name, trades in sample.items():
        leg = allocate(pd.concat([spread_fold(trades, year, last) for year in YEARS]), "D11c")
        net = leg.gross - leg.cost_tk
        series = daily(leg, net, days)
        results[name] = {"taker": stats(net, series, ci=True), "scenario": scenario_metrics(series * .005)}
    sleeves = [strategy(baseline.loc[baseline.sleeve.eq(name)], "step5", baseline.priority) for name in ("core", "rescue")]
    sleeves.append(fixed[PORTFOLIO_ZERO_RULE])
    folds, pooled = {}, np.zeros(len(days))
    fixed_pooled = pooled.copy()
    for year in YEARS:
        cutoff = boundary(year)
        train_days = np.arange(EARLIEST // DAY, (cutoff - EMBARGO) // DAY)
        test_mask = (days >= cutoff // DAY) & (days < boundary(year + 1) // DAY)
        def aligned(split):
            candidates = []
            for index, sleeve in enumerate(sleeves):
                sub = sleeve[sleeve.entry_ts.add(HORIZON * 60).lt(cutoff - EMBARGO)] if split == "train" else spread_fold(sleeve, year, last)
                candidates.append(sub.assign(sleeve=index, priority=np.where(index == 2, 1, sub.priority)))
            admitted = allocate(pd.concat(candidates, ignore_index=True), "D11c")
            grid = []
            for index in range(len(sleeves)):
                leg = admitted[admitted.sleeve.eq(index)]
                grid.append(daily(leg, leg.gross - leg.cost_tk, train_days if split == "train" else days[test_mask]))
            return np.column_stack(grid) * .005
        weights, status = mean_variance_weights(aligned("train"))
        out = aligned("test")
        pooled[test_mask] = out @ weights
        fixed_pooled[test_mask] = out.mean(axis=1)
        folds[str(year)] = {"weights_core_rescue_zero": weights.tolist(), "optimizer": status}
    return {"exit_scenarios": results, "weights": folds, "equal_weight_scenarios": scenario_metrics(fixed_pooled),
            "optimized_scenarios": scenario_metrics(pooled)}


def long_diagnostics(fixed, last, days):
    output = {}
    for name in ("breakout_control", "sweep20_oi", "long_capitulation"):
        data = fixed[name]
        test = pd.concat([spread_fold(data, year, last) for year in YEARS])
        for side, rows in test.groupby("direction"):
            leg = allocate(rows, "ALL33")
            gross = leg.gross.to_numpy()
            positive = gross[gross > 0]
            negative = gross[gross < 0]
            net = gross - leg.cost_tk.to_numpy()
            output[f"{name}:{'long' if side > 0 else 'short'}"] = {
                "gross_mean_r": float(gross.mean()), "gross_skew": float(skew(gross, bias=False)) if len(gross) > 2 else None,
                "win_contribution_r": float(positive.sum() / len(gross)), "loss_contribution_r": float(negative.sum() / len(gross)),
                "taker": stats(net, daily(leg, net, days), ci=True),
            }
    return output


def tape_inventory():
    files = ROOT / "liquidation_terminal/feed_capture/tsv"
    output = {}
    for path in sorted(files.glob("*.tsv")):
        if "_liq_" not in path.stem:
            continue
        records = pd.read_csv(path, sep="\t")
        stamps = records["ts"] / 1000 if "ts" in records else records["time"]
        output[path.name] = {"rows": len(records), "span_seconds": float(stamps.max() - stamps.min()),
                             "timestamp_ties": int(stamps.duplicated().sum()), "usable_for_yearly_inference": False}
    return output


def ranking(details):
    output = []
    for key, (rule, mechanism) in RULES.items():
        row = details["ALL33"][key]
        data = row["oos"]
        maker, taker = data["maker"], data["taker"]
        delta = details["D11c"][key]["orthogonality"]
        losses = []
        if (maker["hac_t"] is None or maker["hac_t"] < 2.5 or maker["pf"] is None or maker["pf"] < 1.25):
            losses.append("PF/HAC")
        if taker["net_r"] <= 0 or data["maker2"]["net_r"] <= 0:
            losses.append("cost stress")
        if details["UNSEEN22"][key]["oos"]["taker"]["net_r"] <= 0 or details["D11c"][key]["oos"]["taker"]["net_r"] <= 0:
            losses.append("basket transport")
        if sum(yr["net_r"] > 0 for yr in row["years"].values()) < 5 or row["is"]["net_r"] <= 0 or maker["net_r"] <= 0:
            losses.append("IS/year consistency")
        if maker["dsr"] is None or maker["dsr"] < .95 or maker["ci95_r"][0] <= 0:
            losses.append("DSR/bootstrap")
        if None in (maker["hac_t"], maker["calmar_r"]) or maker["hac_t"] <= 5 or maker["calmar_r"] <= 2.60:
            losses.append("reported hurdle")
        if delta["delta_calmar_r"] is None or delta["delta_calmar_r"] <= 0 or delta["delta_hac_t"] is None or delta["delta_hac_t"] <= 0 or delta["delta_dd_r"] >= 0 or delta["incremental_r_ci95"][0] <= 0:
            losses.append("capped increment")
        output.append({"name": key, "rule": rule, "mechanism": mechanism, "maker": maker, "taker_r": taker["net_r"], "failed": losses})
    return sorted(output, key=lambda record: (record["name"] == "breakout_control", len(record["failed"]), -(record["maker"]["hac_t"] or -100)))


def render(report, measures, index, target):
    plt.style.use("dark_background")
    figure, axes = plt.subplots(3, 2, figsize=(16, 13), layout="constrained", facecolor="#070c16")
    axes = axes.ravel()
    eligible = [row["name"] for row in report["ranked"][:4]]
    dates = pd.to_datetime(index, unit="D", utc=True)
    colors = ["#e5eefc", "#51e2c2", "#57b6ff", "#ffce72", "#ef82ab"]
    for color, key in zip(colors, [BASE] + eligible):
        axes[0].plot(dates, measures[key].cumsum(), label=key, c=color, lw=1.6)
    axes[0].legend(fontsize=8, loc="best")
    axes[0].set_title("Capped OOS realized equity · Maker R")
    names = [item["name"] for item in report["ranked"]]
    positions = np.arange(len(names))
    all_rows = report["benchmark"]["ALL33"]
    axes[1].barh(positions, [all_rows[name]["oos"]["maker2"]["net_r"] for name in names], color="#57b6ff", height=.38, label="2× maker")
    axes[1].barh(positions + .4, [all_rows[name]["oos"]["taker"]["net_r"] for name in names], color="#ffce72", height=.38, label="Taker")
    axes[1].set(yticks=positions + .2, yticklabels=names, title="Cost survival · ALL33 OOS R")
    axes[1].legend(fontsize=8)
    data = [[all_rows[name]["years"][str(year)]["net_r"] for year in YEARS] for name in names]
    bound = max(abs(np.asarray(data)).max(), 1.)
    show = axes[2].imshow(data, aspect="auto", cmap="RdBu", vmin=-bound, vmax=bound)
    axes[2].set(xticks=np.arange(len(YEARS)), xticklabels=YEARS, yticks=positions, yticklabels=names, title="Purged yearly folds · Maker R")
    figure.colorbar(show, ax=axes[2], shrink=.75)
    features = report["feature_audit"]["-1"]["OOS"]
    for key, values in features.items():
        if values["gross_ic"] is not None and values["net_ic"] is not None:
            axes[3].scatter(values["gross_ic"], values["net_ic"], color="#51e2c2")
            axes[3].annotate(key, (values["gross_ic"], values["net_ic"]), fontsize=7, xytext=(4, 4), textcoords="offset points")
    axes[3].axvline(0, color="#8491a8", lw=.7)
    axes[3].axhline(0, color="#8491a8", lw=.7)
    axes[3].set(xlabel="Gross IC", ylabel="Maker net IC", title="Fee-denominator audit · short OOS")
    for name in names:
        delta = report["benchmark"]["D11c"][name]["orthogonality"]
        if None not in (delta["delta_dd_r"], delta["delta_hac_t"]):
            axes[4].scatter(delta["delta_dd_r"], delta["delta_hac_t"], color="#ef82ab")
            axes[4].annotate(name, (delta["delta_dd_r"], delta["delta_hac_t"]), fontsize=7, xytext=(4, 4), textcoords="offset points")
    axes[4].axvline(0, color="#8491a8", lw=.7)
    axes[4].axhline(0, color="#8491a8", lw=.7)
    axes[4].set(xlabel="Δ drawdown R (lower better)", ylabel="Δ HAC t", title="Increment after shared position caps")
    scenarios = report["portfolio"]["exit_scenarios"]
    nums = [scenarios[key]["scenario"]["target_0.08_overall_0.1"]["pass_probability"] * 100 for key in scenarios]
    axes[5].barh(list(scenarios), nums, color="#51e2c2")
    axes[5].set(xlabel="Simulated pass (%)", title="Capped exit sensitivity · +8% / −10% · EOD only")
    for axis in axes:
        axis.set_facecolor("#10192a")
        axis.grid(alpha=.12)
    figure.suptitle("Liquidation Initiation | Frozen hypotheses, no live promotion", fontsize=20, fontweight="bold")
    figure.savefig(target, dpi=140)
    plt.close(figure)


def write_summary(report, path):
    def number(value):
        return "n/a" if value is None else f"{value:.3f}"
    lines = ["# Liquidation initiation — offline proposal", "", f"**Disposition:** {report['disposition']}", "",
             f"Minute archive ends at `{report['sources']['last_1m_close_utc']}`. [JSON]({path.with_suffix('.json').name}) · [Six-panel chart]({path.with_suffix('.png').name})", "",
             "Reproduce from the repository root:", "", "```powershell",
             f"python -m liquidation_terminal.research.liquidation_initiation --out liquidation_terminal/reports/{path.stem}", "```", "",
             "| Exact rule | Economic mechanism | ALL33 OOS Maker R / PF / HAC t; Taker R | What broke |", "| --- | --- | --- | --- |"]
    for row in report["ranked"]:
        maker = row["maker"]
        lines.append(f"| `{row['name']}`: {row['rule']} | {row['mechanism']} | {number(maker['net_r'])} / {number(maker['pf'])} / {number(maker['hac_t'])}; {number(row['taker_r'])} | {', '.join(row['failed']) or 'Research-only data limits'} |")
    lines.extend(["", "## ALL33 Yearly Maker R", "", "| Rule | 2023 | 2024 | 2025 | 2026 |", "| --- | ---: | ---: | ---: | ---: |"])
    for name, row in report["benchmark"]["ALL33"].items():
        lines.append(f"| `{name}` | " + " | ".join(number(row["years"][str(year)]["net_r"]) for year in YEARS) + " |")
    lines.extend(["", "## D11c Exit Scenarios", "", "| Exit | Taker R | +8% pass (EOD scenario) | Median days if passed | CVaR99 peak DD |", "| --- | ---: | ---: | ---: | ---: |"])
    for name, row in report["portfolio"]["exit_scenarios"].items():
        case = row["scenario"]["target_0.08_overall_0.1"]
        lines.append(f"| `{name}` | {number(row['taker']['net_r'])} | {case['pass_probability']:.2%} | {number(case['median_days_conditional'])} | {case['cvar99_peak_dd']:.2%} |")
    lines += ["", "## Limits", ""] + [f"- {value}" for value in report["limitations"]]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dumps", type=Path, default=ROOT / "historical_data/terminal_liq_dump/30M")
    parser.add_argument("--minute", type=Path, default=ROOT / "historical_data/binance_footprint/derived/m1_ohlc")
    parser.add_argument("--panel", type=Path, default=DEFAULT_PANEL, help="Archived Z2 baseline only; never used for zero-Z entries")
    parser.add_argument("--out", type=Path, required=True, help="Artifact prefix in the research or reports directory")
    parser.add_argument("--cutoff", default="2026-12-19T00:00:00Z")
    args = parser.parse_args()
    out = args.out.resolve()
    allowed = (ROOT / "liquidation_terminal/research", ROOT / "liquidation_terminal/reports")
    if not any(out.is_relative_to(folder) for folder in allowed):
        parser.error("--out must be under liquidation_terminal/research or reports")
    last = int(pd.Timestamp(args.cutoff).timestamp())
    raw, baseline, published, coverage = collect(args.dumps, args.minute, args.panel, last)
    last = min(last, max(row["last_1m_open"] for row in coverage.values()) + 60)
    benchmark, ic, archived, local_trials, stress_trials, fixed, exits, days, paths = metrics_book(raw, baseline, published, coverage, last)
    report = {
        "disposition": "No all-gates breakthrough can be certified from this snapshot. Offline / propose-only.",
        "sources": {"dumps": str(args.dumps), "minute": str(args.minute), "baseline_panel_only": str(args.panel), "last_1m_close_utc": pd.Timestamp(last, unit="s", tz="UTC").isoformat()},
        "protocol": {"fresh_features": "Fixed signs/structure; no threshold sweep. ARX and Bellman refit from expanding past; lagged state resets on invalid data as applicable.",
                     "replay": "New entries earliest exact next-minute open. Reference keeps cached study's confirmation-close entry convention; strict no-gap labels. Stops first, adverse gaps at open, trailing changes effective next minute.",
                     "calendar": "UTC exit-day realized R, one symbol until previous exit; D11 shared 2C+1M. OOS labels must fit maximum horizon inside each fold; 48h entry/fit embargo. Alphabetical new-entry tie break. The separate archived D11 reference replicates the prior sequential per-symbol filter, then slot cap; it is not the research allocator.",
                     "bootstrap_count": BOOTSTRAPS, "bootstrap_block_days": 14, "scenario_paths": PATHS, "scenario_horizon_days": 180,
                     "local_trial_count": local_trials, "dsr_trial_count_sensitivity": stress_trials,
                     "dsr": "Expected-max Sharpe uses local OOS unannualized daily trial dispersion. dsr_local uses this run's registered strategy/exit/allocator count; dsr uses an assumed wider search count as sensitivity, not a measured lifetime trial count."},
        "method_references": ["Adams and MacKay, Bayesian Online Changepoint Detection, arXiv:0710.3742 (finite tail approximation here)",
                              "Bailey and López de Prado, The Deflated Sharpe Ratio, SSRN:2460551 (dependence and search-history caveats here)"],
        "limitations": [
            "Canonical liquidation inputs are synthetic order-flow estimates from archived bundles whose point-in-time training provenance is not established, not liquidation executions. CoinGlass bars cannot identify event order; OKX/Gate captures are endpoint snapshots without continuous exposure. No true Hawkes MLE or physical causal identification is reported. ARX is predictive, not structural Granger proof.",
            "No synchronized Coinbase basis, spot/perp venue tape or hedge-leg cost history. BTC/ETH beta and leave-one-out PCA residuals select directional laggards; no hedge legs are simulated. OI changes use USD OI divided by price as a position-unit proxy.",
            "Reference is a cache-derived reconstruction of the written Core + Rescue recipe, not a live account audit. Strict replay censors missing minutes before exit; archived counts and failure rates are separate. Passive execution and modeled full-taker costs do not include funding, latency or unobserved market impact.",
            "Publicized calendar folds are not untouched OOS. DSR trial counts across prior research are incomplete and the available archived histories omit the named December 13 example. A negative long result is not a proof that longs cannot work.",
            "Bellman is an empirical finite-horizon discretization with static entry compression regime, not a continuous HJB calibrated to quotes. Exits replay minute bars, but scenario paths mark only daily realized P&L: no intraday floating breach, MT5 sizing or program-rule parity. scenario risk is normalized at 0.5% per R, no compounding.",
        ],
        "coverage": coverage, "tape_inventory": tape_inventory(), "archived_reference": archived, "benchmark": benchmark, "feature_audit": ic,
        "long_diagnostics": long_diagnostics(fixed, last, days),
        "ranked": ranking(benchmark), "portfolio": portfolios(baseline, fixed, exits, last, days),
    }
    out.with_suffix(".json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    write_summary(report, out.with_suffix(".md"))
    render(report, paths, days, out.with_suffix(".png"))
    print(out, flush=True)


if __name__ == "__main__":
    main()
