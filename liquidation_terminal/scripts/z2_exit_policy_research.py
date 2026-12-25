#!/usr/bin/env python3
"""Exit-policy, regime and correlation forensics for the 30M `Z2 + BOS` family.

PROPOSE-ONLY / READ-ONLY.  Never places an order and never touches the live
trade store.  Signals come from the production scanner replayed offline by
`z2_multiclass_research` (point-in-time liquidation availability, next-bar-open
fills, same drift veto).  Entries are identical for every exit policy, so every
comparison is a PAIRED comparison on the same trades.

Protocol (no hindsight tuning)
------------------------------
* Each asset is split on its own bar coverage: TRAIN = first 75% (IS+VAL),
  OOS = untouched last 25%.
* The candidate exit grid is fixed in `POLICIES` before any data is read.
* The policy is selected on TRAIN net expectancy only; OOS is reported for the
  selected policy, the live policy and the plain bracket.
* Costs are the harness venue costs in R, stressed 1.0x / 1.5x / 2.0x.

Usage
-----
    python liquidation_terminal/scripts/z2_exit_policy_research.py \
        --out liquidation_terminal/reports/z2_exit_policy_research.json
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.engine.z2_live_executor import _symbol_factor_bucket  # noqa: E402
from liquidation_terminal.scripts import z2_multiclass_research as mc  # noqa: E402

TP_R = float(mc.Z2_TP_R)
MAX_HOLD_BARS = 480
SESSIONS = (("ASIA", 0, 7), ("LONDON", 7, 13), ("NY", 13, 21), ("LATE", 21, 24))
PORTFOLIO_MAX_OPEN = 3
CORR_WINDOW_BARS = 240
CORR_MIN_SAMPLES = 60
# Fixed before any data is read: (rule, signed-correlation ceiling).
PORTFOLIO_RULES: tuple[tuple[str, float], ...] = (
    ("UNCAPPED", 0.0), ("STATIC_BUCKET", 0.0),
    ("ROLLING_CORR", 0.5), ("ROLLING_CORR", 0.6), ("ROLLING_CORR", 0.7),
    ("BUCKET+ROLLING_CORR", 0.5), ("BUCKET+ROLLING_CORR", 0.6), ("BUCKET+ROLLING_CORR", 0.7),
)


def contiguous_returns(bars: list[dict[str, Any]], bar_sec: int) -> tuple[np.ndarray, np.ndarray]:
    """30m log returns keyed by bar open time, only across contiguous bars."""
    times = np.asarray([int(b["time"]) for b in bars], dtype=np.int64)
    closes = np.asarray([float(b.get("close") or 0.0) for b in bars], dtype=float)
    ok = (np.diff(times) == bar_sec) & (closes[1:] > 0.0) & (closes[:-1] > 0.0)
    return times[1:][ok], np.log(closes[1:][ok] / closes[:-1][ok])


def rolling_corr(ret_a: tuple[np.ndarray, np.ndarray], ret_b: tuple[np.ndarray, np.ndarray], as_of: int) -> float | None:
    """Correlation of the two return series over the trailing window strictly before `as_of`."""
    lo = as_of - CORR_WINDOW_BARS * 1800
    parts = []
    for times, rets in (ret_a, ret_b):
        i0, i1 = np.searchsorted(times, lo, side="left"), np.searchsorted(times, as_of - 1800, side="left")
        parts.append((times[i0:i1], rets[i0:i1]))
    _, ia, ib = np.intersect1d(parts[0][0], parts[1][0], assume_unique=True, return_indices=True)
    if ia.size < CORR_MIN_SAMPLES:
        return None
    xa, xb = parts[0][1][ia], parts[1][1][ib]
    if xa.std() <= 0.0 or xb.std() <= 0.0:
        return None
    return float(np.corrcoef(xa, xb)[0, 1])


def portfolio_admit(trades: list[dict[str, Any]], exit_ts: list[int], rule: str, rho_max: float,
                    returns: dict[str, tuple[np.ndarray, np.ndarray]]) -> np.ndarray:
    """Sequential admission under a 3-position book; returns the admitted mask."""
    admitted = np.zeros(len(trades), dtype=bool)
    book: list[tuple[int, str, float, str]] = []
    for i, t in enumerate(trades):
        book = [o for o in book if o[0] > t["entry_ts"]]
        sign = 1.0 if t["side"] == "long" else -1.0
        bucket = _symbol_factor_bucket(t["sym"])
        if len(book) >= PORTFOLIO_MAX_OPEN or any(o[1] == t["sym"] for o in book):
            continue
        blocked = False
        for _exit, o_sym, o_sign, o_bucket in book:
            same_bucket = o_bucket == bucket
            if rule in ("STATIC_BUCKET", "BUCKET+ROLLING_CORR") and same_bucket:
                blocked = True
            elif rule in ("ROLLING_CORR", "BUCKET+ROLLING_CORR"):
                rho = rolling_corr(returns[t["sym"]], returns[o_sym], t["entry_ts"])
                # Unknown correlation (too few common bars) falls back to the static bucket.
                if (rho is None and same_bucket) or (rho is not None and rho * sign * o_sign >= rho_max):
                    blocked = True
            if blocked:
                break
        if blocked:
            continue
        admitted[i] = True
        book.append((exit_ts[i], t["sym"], sign, bucket))
    return admitted


@dataclass(frozen=True)
class Policy:
    name: str
    be_trigger_r: float = 0.0
    be_lock_r: float = 0.0
    runner_trigger_r: float = 0.0
    runner_floor_r: float = 0.0
    runner_atr_mult: float = 1.5
    time_stop_bars: int = 0
    time_stop_min_mfe_r: float = 0.0


POLICIES: tuple[Policy, ...] = (
    Policy("BRACKET_3.5R"),
    Policy("LIVE_BE2.00_LOCK0.35_RUN2.75", 2.0, 0.35, 2.75, 1.5),
    Policy("BE1.00_LOCK0.05", 1.0, 0.05),
    Policy("BE1.25_LOCK0.05", 1.25, 0.05),
    Policy("BE1.50_LOCK0.05", 1.5, 0.05),
    Policy("BE1.25_LOCK0.05_RUN2.75", 1.25, 0.05, 2.75, 1.5),
    Policy("BE1.50_LOCK0.35_RUN2.75", 1.5, 0.35, 2.75, 1.5),
    Policy("TIME16_MFE0.5", time_stop_bars=16, time_stop_min_mfe_r=0.5),
    Policy("TIME32_MFE0.5", time_stop_bars=32, time_stop_min_mfe_r=0.5),
    Policy("TIME48_MFE1.0", time_stop_bars=48, time_stop_min_mfe_r=1.0),
    Policy("LIVE+TIME32_MFE0.5", 2.0, 0.35, 2.75, 1.5, 1.5, 32, 0.5),
    Policy("BE1.25_LOCK0.05+TIME32_MFE0.5", 1.25, 0.05, time_stop_bars=32, time_stop_min_mfe_r=0.5),
)
BASELINE = "BRACKET_3.5R"
LIVE = "LIVE_BE2.00_LOCK0.35_RUN2.75"
HYPOTHESIS = "BE1.25_LOCK0.05"


def simulate_exit(open_r: np.ndarray, fav_r: np.ndarray, adv_r: np.ndarray, close_r: np.ndarray,
                  atr_r: float, pol: Policy) -> tuple[float, int, str, float, float]:
    """Closed-bar trailing in R space; pessimistic SL-before-TP inside a bar.

    Stop updates take effect on the NEXT bar, exactly like the live executor,
    which only trails on a closed 30m bar.  Returns (gross_r, bars, reason, mfe, mae).
    """
    stop = -1.0
    mfe = 0.0
    mae = 0.0
    n = len(open_r)
    for i in range(n):
        if open_r[i] <= stop:
            return float(open_r[i]), i + 1, "GAP_STOP", mfe, min(mae, float(open_r[i]))
        mae = min(mae, float(adv_r[i]))
        if adv_r[i] <= stop:
            return float(stop), i + 1, ("SL" if stop <= -1.0 + 1e-9 else "TRAIL_STOP"), mfe, mae
        if fav_r[i] >= TP_R:
            return TP_R, i + 1, "TP", max(mfe, TP_R), mae
        mfe = max(mfe, float(fav_r[i]))
        if pol.be_trigger_r > 0.0 and mfe >= pol.be_trigger_r:
            stop = max(stop, pol.be_lock_r)
        if pol.runner_trigger_r > 0.0 and mfe >= pol.runner_trigger_r:
            chand = mfe - max(pol.runner_atr_mult * atr_r, 0.5)
            stop = max(stop, pol.runner_floor_r, chand)
        if pol.time_stop_bars > 0 and (i + 1) >= pol.time_stop_bars and mfe < pol.time_stop_min_mfe_r:
            return float(close_r[i]), i + 1, "TIME_STOP", mfe, mae
    return (float(close_r[-1]) if n else 0.0), n, "OPEN_MTM", mfe, mae


def session_of(ts: int) -> str:
    hour = (int(ts) % 86400) / 3600.0
    return next(name for name, lo, hi in SESSIONS if lo <= hour < hi)


RETURNS: dict[str, tuple[np.ndarray, np.ndarray]] = {}


def collect_trades(sym: str, asof: str = "strict") -> tuple[list[dict[str, Any]], dict[str, Any]]:
    cls = mc.asset_class(sym)
    series = mc.build_series(sym, cls, mc._long_window_for(sym))
    if series is None or len(series.bars) < 400:
        return [], {"sym": sym, "cls": cls, "bars": len(series.bars) if series else 0, "source": getattr(series, "source", "none")}
    start, is_end, val_end, end = mc.asset_split_bounds(series, 0.5, 0.25)
    strict_bars = mc._asof_liquidation_bars(series)
    unverified = sum(b["liqSource"] == "unverified_historical_availability" for b in strict_bars)
    # `archive` keeps the archived liquidation estimate of bars whose point-in-time
    # availability stamp is missing.  It is labelled UNVERIFIED in the report.
    bars = strict_bars if asof == "strict" else [{k: v for k, v in b.items() if k != "strategyZ"} for b in series.bars]
    sigs = mc.generate_signals(replace(series, bars=bars), end)
    cbps = mc.venue_cost_bps(sym, cls, series.source)
    idx_by_open = {int(b["time"]): i for i, b in enumerate(bars)}
    ema_by_close = [(int(t["closeAt"]), float(t["ema"])) for t in mc.ema89_series(series.trend, end)] if series.trend else []
    out: list[dict[str, Any]] = []
    for sig in sigs:
        entry_ts = int(sig["confirmBarAt"]) + series.bar_sec
        i0 = idx_by_open.get(entry_ts)
        if i0 is None or bars[i0].get("isClosed") is False:
            continue
        entry = float(bars[i0].get("open") or 0.0)
        sig_close = float(sig["confirmClose"])
        dist = abs(sig_close - float(sig["sl"]))
        if not (math.isfinite(entry) and entry > 0.0 and dist > 0.0) or abs(entry - sig_close) > 0.75 * dist:
            continue
        sign = 1.0 if sig["side"] == "long" else -1.0
        path = []
        expect = entry_ts
        for bar in bars[i0:i0 + MAX_HOLD_BARS]:
            if int(bar["time"]) != expect or bar.get("isClosed") is False:
                break
            expect += series.bar_sec
            o, h, l, c = (float(bar.get(k) or 0.0) for k in ("open", "high", "low", "close"))
            if not (0.0 < l <= h and o > 0.0 and c > 0.0):
                break
            fav = h if sign > 0 else l
            adv = l if sign > 0 else h
            path.append(((o - entry) * sign / dist, (fav - entry) * sign / dist, (adv - entry) * sign / dist, (c - entry) * sign / dist))
        if not path:
            continue
        arr = np.asarray(path, dtype=float)
        ema_now = next((ema for close_at, ema in reversed(ema_by_close) if close_at <= entry_ts), 0.0)
        atr = float(sig.get("atr") or dist / mc.Z2_SL_ATR_MULT)
        out.append({
            "sym": sym, "cls": cls, "side": sig["side"], "entry_ts": entry_ts,
            "split": "OOS" if entry_ts > val_end else "TRAIN",
            "z": float(sig["zScore"]), "sl_pct": dist / entry, "atr_r": atr / dist,
            "cost_r": (cbps / 1e4) / max(dist / entry, 1e-9),
            "ema_ext_atr": (abs(entry - ema_now) / atr) if (ema_now > 0.0 and atr > 0.0) else float("nan"),
            "session": session_of(entry_ts), "open_r": arr[:, 0], "fav_r": arr[:, 1], "adv_r": arr[:, 2], "close_r": arr[:, 3],
        })
    RETURNS[sym] = contiguous_returns(series.bars, series.bar_sec)
    meta = {"sym": sym, "cls": cls, "bars": len(series.bars), "source": series.source, "signals": len(sigs), "trades": len(out),
            "days": round((end - start) / 86400.0, 1), "cost_bps": cbps, "unverified_availability_bars": unverified}
    return out, meta


def stats(values: np.ndarray) -> dict[str, Any]:
    n = int(values.size)
    if n == 0:
        return {"n": 0}
    wins = values[values > 0.0]
    losses = values[values <= 0.0]
    pf = float(wins.sum() / abs(losses.sum())) if losses.size and abs(losses.sum()) > 1e-12 else float("inf")
    sd = float(values.std(ddof=1)) if n > 1 else 0.0
    return {"n": n, "exp_r": round(float(values.mean()), 4), "win_rate": round(float((values > 0.0).mean()), 4),
            "pf": round(pf, 3) if math.isfinite(pf) else None, "sum_r": round(float(values.sum()), 2),
            "t": round(float(values.mean() / (sd / math.sqrt(n))), 2) if sd > 0.0 else None}


def paired_boot(delta: np.ndarray, rng: np.random.Generator, paths: int = 4000) -> dict[str, Any]:
    n = int(delta.size)
    if n < 5:
        return {"n": n}
    means = delta[rng.integers(0, n, size=(paths, n))].mean(axis=1)
    return {"n": n, "mean_delta_r": round(float(delta.mean()), 4), "ci95": [round(float(np.quantile(means, 0.025)), 4), round(float(np.quantile(means, 0.975)), 4)],
            "p_delta_le_0": round(float((means <= 0.0).mean()), 4)}


def max_dd(values: np.ndarray) -> float:
    if values.size == 0:
        return 0.0
    eq = np.cumsum(values)
    return round(float((np.maximum.accumulate(np.maximum(eq, 0.0)) - eq).max()), 2)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="liquidation_terminal/reports/z2_exit_policy_research.json")
    ap.add_argument("--syms", default="")
    ap.add_argument("--narrative", default="data/macro_narrative.json")
    ap.add_argument("--asof", choices=("strict", "archive"), default="strict",
                    help="strict: only bars with a recorded liqAvailableAt; archive: archived estimates (availability UNVERIFIED)")
    args = ap.parse_args()
    mc.patch_offline()
    rng = np.random.default_rng(20261217)
    syms = [s.strip().upper() for s in args.syms.split(",") if s.strip()]
    if not syms:
        cfg = json.loads((ROOT / args.narrative).read_text(encoding="utf-8"))
        syms = [k.upper() for k, v in (cfg.get("assets") or {}).items() if isinstance(v, dict)]
    trades: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] = []
    for sym in syms:
        t0 = time.time()
        try:
            got, meta = collect_trades(sym, args.asof)
        except Exception as exc:  # research harness: record and continue
            got, meta = [], {"sym": sym, "error": repr(exc)[:160]}
        meta["sec"] = round(time.time() - t0, 1)
        coverage.append(meta)
        trades.extend(got)
        print(f"[exit] {sym:9} {meta}", flush=True)
    trades.sort(key=lambda t: (t["entry_ts"], t["sym"]))
    print(f"[exit] trades={len(trades)} train={sum(t['split'] == 'TRAIN' for t in trades)} oos={sum(t['split'] == 'OOS' for t in trades)}", flush=True)

    res: dict[str, np.ndarray] = {}
    detail: dict[str, list[tuple[float, int, str, float, float]]] = {}
    for pol in POLICIES:
        rows = [simulate_exit(t["open_r"], t["fav_r"], t["adv_r"], t["close_r"], t["atr_r"], pol) for t in trades]
        detail[pol.name] = rows
        res[pol.name] = np.asarray([r[0] for r in rows], dtype=float)
    cost = np.asarray([t["cost_r"] for t in trades], dtype=float)
    is_train = np.asarray([t["split"] == "TRAIN" for t in trades], dtype=bool)
    is_oos = ~is_train

    table: dict[str, Any] = {}
    for pol in POLICIES:
        row: dict[str, Any] = {}
        for label, mask in (("TRAIN", is_train), ("OOS", is_oos)):
            row[label] = {f"cost_{m:g}x": {**stats(res[pol.name][mask] - m * cost[mask]), "max_dd_r": max_dd(res[pol.name][mask] - m * cost[mask])}
                          for m in (1.0, 1.5, 2.0)}
        reasons: dict[str, int] = {}
        for r in detail[pol.name]:
            reasons[r[2]] = reasons.get(r[2], 0) + 1
        row["exit_reasons"] = reasons
        row["avg_bars_held"] = round(float(np.mean([r[1] for r in detail[pol.name]])), 1) if trades else 0.0
        table[pol.name] = row
    selected = max((p.name for p in POLICIES), key=lambda nm: (table[nm]["TRAIN"]["cost_1x"].get("exp_r", -9.0), nm == BASELINE)) if trades else BASELINE
    paired = {
        f"{nm}_minus_{ref}": {label: paired_boot((res[nm] - res[ref])[mask], rng) for label, mask in (("TRAIN", is_train), ("OOS", is_oos))}
        for nm, ref in ((selected, BASELINE), (selected, LIVE), (LIVE, BASELINE), (HYPOTHESIS, LIVE), (HYPOTHESIS, BASELINE))
    }

    base_rows = detail[BASELINE]
    base_net = res[BASELINE] - cost
    mfe = np.asarray([r[3] for r in base_rows], dtype=float)
    mae = np.asarray([r[4] for r in base_rows], dtype=float)
    reason = np.asarray([r[2] for r in base_rows])
    losers = np.isin(reason, ("SL", "GAP_STOP"))
    winners = reason == "TP"
    forensics: dict[str, Any] = {
        "loser_mfe_before_stop": {f"reached_{thr:g}R": round(float((mfe[losers] >= thr).mean()), 4) if losers.any() else None for thr in (0.5, 1.0, 1.25, 1.5, 2.0, 2.75)},
        "loser_mfe_quantiles": {q: round(float(np.quantile(mfe[losers], float(q))), 3) for q in ("0.25", "0.5", "0.75", "0.9")} if losers.any() else {},
        "winner_mae_quantiles": {q: round(float(np.quantile(mae[winners], float(q))), 3) for q in ("0.1", "0.25", "0.5", "0.75")} if winners.any() else {},
        "winner_pullback_below_lock_after_trigger": {},
        "n_losers": int(losers.sum()), "n_winners": int(winners.sum()),
    }
    for trig, lock in ((1.0, 0.05), (1.25, 0.05), (1.5, 0.05), (2.0, 0.35)):
        cut = 0
        for t, ok in zip(trades, winners):
            if not ok:
                continue
            hit = np.flatnonzero(t["fav_r"] >= trig)
            if hit.size and (t["adv_r"][hit[0] + 1:] <= lock).any():
                cut += 1
        forensics["winner_pullback_below_lock_after_trigger"][f"trigger_{trig:g}R_lock_{lock:g}R"] = round(cut / max(int(winners.sum()), 1), 4)

    def bucket(key_fn: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        keys = [key_fn(t) for t in trades]
        for key in sorted(set(keys)):
            sel = np.asarray([k == key for k in keys], dtype=bool)
            out[str(key)] = {"TRAIN": stats(base_net[sel & is_train]), "OOS": stats(base_net[sel & is_oos]),
                             "LIVE_OOS": stats((res[LIVE] - cost)[sel & is_oos])}
        return out

    forensics["by_session_utc"] = bucket(lambda t: t["session"])
    forensics["by_class"] = bucket(lambda t: t["cls"])
    forensics["by_side"] = bucket(lambda t: t["side"])
    forensics["by_z"] = bucket(lambda t: "z>=3" if t["z"] >= 3.0 else "2<z<3")
    forensics["by_cost_r"] = bucket(lambda t: "cost>0.10R" if t["cost_r"] > 0.10 else ("cost 0.05-0.10R" if t["cost_r"] > 0.05 else "cost<=0.05R"))
    forensics["by_ema233_extension"] = bucket(lambda t: "ext_unknown" if not math.isfinite(t["ema_ext_atr"]) else ("ext>=20ATR" if t["ema_ext_atr"] >= 20.0 else ("ext 8-20ATR" if t["ema_ext_atr"] >= 8.0 else "ext<8ATR")))

    # Outcome co-movement of simultaneously open, same-direction trades (factor stacking).
    pairs_same: list[tuple[float, float]] = []
    pairs_cross: list[tuple[float, float]] = []
    hold = [r[1] * 1800 for r in base_rows]
    for i, a in enumerate(trades):
        for j in range(i + 1, len(trades)):
            b = trades[j]
            if b["entry_ts"] >= a["entry_ts"] + hold[i]:
                break
            if a["sym"] == b["sym"] or a["side"] != b["side"]:
                continue
            (pairs_same if a["cls"] == b["cls"] else pairs_cross).append((float(base_net[i]), float(base_net[j])))

    def pair_stats(pairs: list[tuple[float, float]]) -> dict[str, Any]:
        if len(pairs) < 8:
            return {"n_pairs": len(pairs)}
        arr = np.asarray(pairs, dtype=float)
        return {"n_pairs": len(pairs), "outcome_corr": round(float(np.corrcoef(arr[:, 0], arr[:, 1])[0, 1]), 3),
                "both_lose": round(float(((arr[:, 0] < 0) & (arr[:, 1] < 0)).mean()), 4),
                "p_lose_single": round(float((arr < 0).mean()), 4)}

    forensics["overlapping_same_direction_pairs"] = {"same_class": pair_stats(pairs_same), "cross_class": pair_stats(pairs_cross)}

    # Portfolio admission: static factor buckets vs rolling signed return correlation.
    # One global chronological cut (first 75% of entries = TRAIN) because a book is a calendar object.
    exit_ts = [t["entry_ts"] + r[1] * 1800 for t, r in zip(trades, base_rows)]
    cut_ts = int(np.quantile([t["entry_ts"] for t in trades], 0.75)) if trades else 0
    cal_train = np.asarray([t["entry_ts"] <= cut_ts for t in trades], dtype=bool)
    portfolio: dict[str, Any] = {}
    for rule, rho_max in PORTFOLIO_RULES:
        mask = portfolio_admit(trades, exit_ts, rule, rho_max, RETURNS)
        row = {}
        for label, split in (("TRAIN", cal_train), ("OOS", ~cal_train)):
            vals = base_net[mask & split]
            dd = max_dd(vals)
            row[label] = {**stats(vals), "max_dd_r": dd, "sum_r_per_dd": round(float(vals.sum()) / dd, 2) if dd > 0 else None}
        portfolio[f"{rule}@{rho_max:g}" if rho_max else rule] = row
    portfolio_selected = max(portfolio, key=lambda k: (portfolio[k]["TRAIN"].get("sum_r_per_dd") or -9.0)) if trades else "STATIC_BUCKET"

    out = {
        "portfolio_admission": {"selected_on_train": portfolio_selected, "max_open": PORTFOLIO_MAX_OPEN,
                                "corr_window_bars": CORR_WINDOW_BARS, "rules": portfolio},
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "asof_mode": args.asof,
        "liquidation_availability": "VERIFIED point-in-time" if args.asof == "strict" else "UNVERIFIED (archive rows without liqAvailableAt)",
        "protocol": "per-asset chronological split; TRAIN=first 75%, OOS=last 25%; policy selected on TRAIN cost_1x expectancy only",
        "n_trades": len(trades), "n_train": int(is_train.sum()), "n_oos": int(is_oos.sum()),
        "selected_on_train": selected, "policies": table, "paired": paired, "forensics": forensics, "coverage": coverage,
    }
    outp = ROOT / args.out
    outp.parent.mkdir(parents=True, exist_ok=True)
    outp.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(f"[exit] wrote {outp}", flush=True)
    print(f"[exit] selected_on_train={selected}")
    print(f"{'policy':34} {'TRAIN n':>7} {'exp':>7} {'OOS n':>6} {'exp1x':>7} {'exp1.5x':>8} {'exp2x':>7} {'PF':>6} {'win':>6} {'DD_R':>6}")
    for pol in POLICIES:
        tr, oo = table[pol.name]["TRAIN"], table[pol.name]["OOS"]
        print(f"{pol.name:34} {tr['cost_1x'].get('n', 0):7d} {tr['cost_1x'].get('exp_r', 0):7.3f} {oo['cost_1x'].get('n', 0):6d} "
              f"{oo['cost_1x'].get('exp_r', 0):7.3f} {oo['cost_1.5x'].get('exp_r', 0):8.3f} {oo['cost_2x'].get('exp_r', 0):7.3f} "
              f"{(oo['cost_1x'].get('pf') or 0):6.2f} {oo['cost_1x'].get('win_rate', 0):6.3f} {oo['cost_1x'].get('max_dd_r', 0):6.2f}")
    print(f"[exit] portfolio selected_on_train={portfolio_selected}")
    print(f"{'admission rule':26} {'TRAIN n':>7} {'sumR':>7} {'DD':>6} {'R/DD':>6} {'OOS n':>6} {'sumR':>7} {'exp':>6} {'DD':>6} {'R/DD':>6}")
    for name, row in portfolio.items():
        tr, oo = row["TRAIN"], row["OOS"]
        print(f"{name:26} {tr.get('n', 0):7d} {tr.get('sum_r', 0):7.1f} {tr.get('max_dd_r', 0):6.1f} {(tr.get('sum_r_per_dd') or 0):6.2f} "
              f"{oo.get('n', 0):6d} {oo.get('sum_r', 0):7.1f} {oo.get('exp_r', 0):6.3f} {oo.get('max_dd_r', 0):6.1f} {(oo.get('sum_r_per_dd') or 0):6.2f}")
    print(json.dumps({"paired": paired, "forensics": forensics}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
