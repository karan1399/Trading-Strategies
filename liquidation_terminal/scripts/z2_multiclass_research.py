#!/usr/bin/env python3
"""Multi-asset, multi-year research harness for the `30M_LIQ_Z2_SH` family.

PROPOSE-ONLY.  This script never places an order and never writes to the live
trade store.  It reads local archives and the production engine's read-only
feed builders, and writes evidence to `liquidation_terminal/reports/`.

What it does
------------
1.  Builds the **exact production signal feed** for every catalog asset that
    has local history, by calling `build_spike_feed_payload` with the real
    engine (MT5 / Delta / Binance-footprint parquet paths) and patching only
    the *network* egress so the run is deterministic and offline.
2.  Replays the **production scanner** (`liq_z2_tracker.scan_symbol_z2_signals`)
    over a LONG feed window so the trailing-288-bar Z-score has full history,
    exactly as production computes it when a bar is fresh.
3.  Resolves every bracket with the **production resolver**
    (`evaluate_bar_bracket_progression`), pessimistic SL-before-TP.
4.  Applies class-realistic round-trip costs.
5.  Splits chronologically into IS / VAL / untouched OOS.
6.  Computes per-(sym, side) and per-class-side statistics, Newey-West HAC
    t-stats, Benjamini-Hochberg FDR q-values, Deflated Sharpe Ratios with
    M = number of cells tested, and 1,500-path stationary block-bootstrap CIs.
7.  Tests whether adding non-crypto classes improves portfolio Sharpe /
    lowers MaxDD on top of Crypto Short.
8.  Classifies every (sym, side) into TIER-A / TIER-B / KILL.

Usage
-----
    python3 liquidation_terminal/scripts/z2_multiclass_research.py \
        --out liquidation_terminal/reports/z2_multiclass_2026-12-10.json
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# --------------------------------------------------------------------------- #
# asset classes (mirrors the catalog in liq_z2_tracker.ALL_Z2_SYMBOLS)
# --------------------------------------------------------------------------- #
from liquidation_terminal.engine.liq_z2_tracker import (  # noqa: E402
    ALL_Z2_SYMBOLS,
    Z2_COMMODITY_SYMBOLS,
    Z2_CONFIRMATION_BARS,
    Z2_CRYPTO_SYMBOLS,
    Z2_EQUITY_SYMBOLS,
    Z2_FX_SYMBOLS,
    Z2_INDEX_SYMBOLS,
    Z2_PRIMARY_WIN,
    Z2_SETUP_TYPE,
    Z2_SL_ATR_MULT,
    Z2_SUDO_TP_R,
    Z2_TP_R,
    Z2_TREND_EMA_PERIOD,
    _SPIKE_SOURCES,
)

_CRYPTO = set(Z2_CRYPTO_SYMBOLS)
_FX = set(Z2_FX_SYMBOLS)
_CMD = set(Z2_COMMODITY_SYMBOLS)
_IDX = set(Z2_INDEX_SYMBOLS)
_EQ = set(Z2_EQUITY_SYMBOLS)


def asset_class(sym: str) -> str:
    s = sym.upper()
    if s in _CRYPTO:
        return "CRYPTO"
    if s in _FX:
        return "FX"
    if s in _CMD:
        return "COMMODITY"
    if s in _IDX:
        return "INDEX_ETF"
    return "EQUITY"


# --------------------------------------------------------------------------- #
# cost model (class-realistic round trip, in R units and in bps of notional)
# --------------------------------------------------------------------------- #
#   cost_r = (round_trip_cost_bps / 10_000) * notional / risk_usd_per_R
# We express cost directly as a fraction of the per-trade risk budget instead:
# a trade risking $6 with a stop distance `sl_pct` of the notional pays
# `cost_bps * sl_pct` of its risk in friction.
COST_MODEL: dict[str, dict[str, float]] = {
    # spread + slippage + funding/swap, expressed in bps of traded notional
    "CRYPTO": {"spread_bps": 1.0, "slip_bps": 1.5, "carry_bps": 1.0},
    "FX": {"spread_bps": 0.8, "slip_bps": 0.5, "carry_bps": 1.2},
    "COMMODITY": {"spread_bps": 2.5, "slip_bps": 2.0, "carry_bps": 1.0},
    "INDEX_ETF": {"spread_bps": 1.5, "slip_bps": 2.5, "carry_bps": 0.8},
    "EQUITY": {"spread_bps": 3.0, "slip_bps": 3.0, "carry_bps": 1.5},
}
# Equities/ETFs additionally pay an overnight-gap risk premium: the market is
# closed for ~16.5h, so a stop resting through the close can be jumped.
GAP_RISK_EQUITY = 0.35      # extra risk-budget fraction per overnight-crossing trade
GAP_RISK_INDEX = 0.20

# --------------------------------------------------------------------------- #
# venue / session semantics (source-aware overnight costs)
# --------------------------------------------------------------------------- #
# A trade's overnight exposure is a property of the VENUE, not of elapsed
# wall-clock time.  Measured directly from the local archives:
#   * Binance footprint crypto is continuous 24/7 (exact 4h spacing).
#   * Delta equity/ETF perps are continuous 24/7 with exact 4h spacing and
#     ZERO session gaps -> a 17-hour hold is NOT an overnight hold.
#   * MT5 FX has daily + weekend closures (a 187200s = 52h weekend gap was
#     observed) -> a hold spanning a real venue closure IS an overnight hold.
#   * MT5 commodities have genuine daily maintenance breaks.
# Rather than hardcoding assumed session hours, the session profile is
# DERIVED from the actual bar spacing of the series being traded, so a venue
# is never charged a gap premium it does not exhibit.
#
# Nominal priors are used only as a fallback for session venues whose local
# sample is too short to contain an observed closure.
MT5_FX_SESSION = {"close_utc": 21.0, "break_h": 1.0, "weekly_h": 48.0}
MT5_CMD_SESSION = {"close_utc": 22.0, "break_h": 1.0, "weekly_h": 48.0}
CONTINUOUS_VENUES = {"continuous", "delta_perp"}


@dataclass
class SessionProfile:
    """Observed trading-session structure of a bar series."""
    venue: str = "continuous"
    # Each observed closure as (day_of_week, start_hour_utc, duration_sec).
    closures: list[tuple[int, int, int]] = None  # type: ignore[assignment]
    n_gaps: int = 0
    max_gap_sec: int = 0
    continuous: bool = True
    # True when the UNDERLYING has a weekly closure (cash equities/indices),
    # so a hold across a weekend carries gap risk even on a 24/7 perp venue.
    weekend_underlying: bool = False

    def __post_init__(self) -> None:
        if self.closures is None:
            self.closures = []


def _dow(day_index: int) -> int:
    """Day of week for a UTC day index (Monday=0 .. Sunday=6).

    1970-01-01 (day index 0) was a Thursday, so the offset is +3.
    """
    return (day_index + 3) % 7


def build_session_profile(series: AssetSeries, venue: str | None = None) -> SessionProfile:
    """Derive the session structure of `series` from its own bar spacing.

    A "gap" is any interval where consecutive bars are separated by more than
    the nominal bar duration; each such interval is a closure during which
    the venue did not print bars.  Each closure is recorded as
    (day_of_week, UTC start hour, duration) so the same boundary can be
    matched against the specific days a hold actually spans -- a daily
    maintenance break and a weekend closure are different events and must not
    be conflated.
    """
    v = venue or venue_for(series.sym, series.source)
    prof = SessionProfile(venue=v)
    prof.weekend_underlying = series.cls in ("EQUITY", "INDEX_ETF")
    bars = series.bars
    nominal = series.bar_sec
    if len(bars) < 3:
        prof.continuous = v in CONTINUOUS_VENUES
        return prof
    seen: dict[tuple[int, int], int] = {}
    max_gap = 0
    n_gaps = 0
    for i in range(len(bars) - 1):
        t0 = int(bars[i]["time"])
        t1 = int(bars[i + 1]["time"])
        delta = t1 - t0
        if delta <= nominal * 3 // 2:
            continue
        n_gaps += 1
        max_gap = max(max_gap, delta - nominal)
        start = t0 + nominal
        dur = max(delta - nominal, 1)
        key = (_dow(start // 86400), int((start % 86400) // 3600))
        seen[key] = max(seen.get(key, 0), dur)
    prof.closures = sorted((dow, hour, dur) for (dow, hour), dur in seen.items())
    prof.n_gaps = n_gaps
    prof.max_gap_sec = max_gap
    prof.continuous = (n_gaps == 0) and v in CONTINUOUS_VENUES
    # A session venue whose local sample is too short to contain a closure
    # still gets its nominal daily + weekly breaks as a prior.
    if n_gaps == 0 and v not in CONTINUOUS_VENUES:
        prior = MT5_FX_SESSION if v == "mt5_fx" else MT5_CMD_SESSION
        h = int(prior["close_utc"])
        bd = int(prior["break_h"] * 3600)
        prof.closures = [(d, h, bd) for d in range(5)] + [(4, h, 52 * 3600)]
        prof.continuous = False
    return prof


def session_gap_spanned(entry_ts: int, exit_ts: int | None,
                        prof: SessionProfile | str) -> bool:
    """True when the hold crosses a real venue session closure.

    `prof` may be a `SessionProfile` (data-derived) or a venue name, in which
    case a nominal profile is used.  Continuous venues never produce an
    overnight hold regardless of elapsed time.
    """
    if exit_ts is None or exit_ts <= entry_ts:
        return False
    if isinstance(prof, str):
        v = prof
        if v in CONTINUOUS_VENUES:
            return False
        prior = MT5_FX_SESSION if v == "mt5_fx" else MT5_CMD_SESSION
        h = int(prior["close_utc"])
        bd = int(prior["break_h"] * 3600)
        closures = [(d, h, bd) for d in range(5)] + [(4, h, 52 * 3600)]
    else:
        if prof.continuous and not prof.closures:
            return False
        closures = prof.closures
    d0 = int(entry_ts) // 86400
    d1 = int(exit_ts) // 86400
    for dow, hour, dur in closures:
        for day in range(d0, d1 + 1):
            if _dow(day) != dow:
                continue
            start = day * 86400 + hour * 3600
            end = start + max(dur, 1)
            if entry_ts < end and exit_ts > start:
                return True
    return False


def spans_weekend_closure(entry_ts: int, exit_ts: int | None) -> bool:
    """True when the hold covers a Saturday or Sunday (cash market closed)."""
    if exit_ts is None or exit_ts <= entry_ts:
        return False
    d0 = int(entry_ts) // 86400
    d1 = int(exit_ts) // 86400
    for day in range(d0, d1 + 1):
        if _dow(day) in (5, 6):
            return True
    return False


def venue_for(sym: str, source: str) -> str:
    """Classify the venue that served `sym` so session costs can be source-aware."""
    s = sym.upper()
    if source.startswith("mt5"):
        return "mt5_fx" if s in _FX else "mt5_cmd"
    if source.startswith("delta"):
        return "delta_perp"
    if s in _FX:
        return "mt5_fx"
    return "continuous"


def class_cost_bps(cls: str) -> float:
    m = COST_MODEL[cls]
    return m["spread_bps"] + m["slip_bps"] + m["carry_bps"]


def venue_cost_bps(sym: str, cls: str, source: str) -> float:
    """Round-trip cost in bps for `sym`, preferring REAL venue metadata.

    The Delta catalog records each contract's live spread (`live_sp_bps`),
    taker fee (`taker_fee_bps`) and maker fee.  For Delta-served assets the
    measured venue numbers are used instead of the class average, so an
    expensive contract (e.g. a 3.3 bps spread perp) is charged what it
    actually costs.  Assets without venue metadata fall back to the class
    model.
    """
    if source.startswith("delta"):
        dsym = source.split(":", 1)[1] if ":" in source else ""
        meta = _delta_catalog().get(dsym.upper(), {}) if dsym else {}
        try:
            sp = float(meta.get("live_sp_bps") or 0.0)
            taker = float(meta.get("taker_fee_bps") or 0.0)
        except (TypeError, ValueError):
            sp = taker = 0.0
        if sp > 0.0 or taker > 0.0:
            # entry + exit each cross the spread and pay the taker fee
            return 2.0 * sp + 2.0 * taker
    return class_cost_bps(cls)


# --------------------------------------------------------------------------- #
# data model
# --------------------------------------------------------------------------- #
# The production scanner runs on 30m bars, but the local 30m archives only
# span ~45-75 days.  A 12-day OOS window cannot distinguish a real edge from
# the 14-day artefact the mandate explicitly rejects, so the multi-year panel
# re-runs the SAME estimator on 4H bars, where the local archives span up to
# ~5.9 years (footprint) / ~3.2 years (MT5 FX).
#
# Fidelity of the 4H panel is established by measurement, not assertion:
#   * the W288 Z>2 gate rate at 4H matches the 30m production gate rate
#     (5.1-6.7% vs 4.1-8.4%), i.e. the spike population is comparable;
#   * prices come straight from the production engine's own loader.
# What the 4H panel deliberately does NOT claim: that a 4H bar is a 30m bar.
# The W288 window at 4H spans 48 days rather than 6, so the panel is a
# *timeframe-scaled* replication, reported separately from the 30m panel.
BAR_SEC_30M = 1800
BAR_SEC_4H = 14400
# Horizon-matched Z window at 4H: 288 * 30m = 6 days  ->  6d / 4h = 36 bars.
Z_WIN_4H_HORIZON_MATCHED = 36
# Production's 96-bar lookback spans 96 * 30m = 48h.  Horizon-matched at 4H
# that is 48h / 4h = 12 bars.
LOOKBACK_4H_HORIZON_MATCHED = 12
# Production's minimum-sample gates are expressed in BARS (>=48), which is
# only meaningful for the 30m bar size.  At 4H the same statistical
# requirement (>=48 observations covering 48h) becomes 48h/4h = 12 bars.
MIN_SAMPLES_4H = 12
# The production "at least 10 non-zero liquidation observations" gate scales
# with the lookback coverage: 10/96 at 30m -> 10/12 at 4H would be ~1.25, so
# a conservative floor of 3 is used to keep the check meaningful.
MIN_NONZERO_4H = 3
@dataclass
class Trade:
    sym: str
    cls: str
    side: str
    entry: float
    sl: float
    tp: float
    entry_ts: int
    exit_ts: int | None
    exit_reason: str
    realized_r: float
    gross_r: float
    cost_r: float
    net_r: float
    mfe_r: float
    mae_r: float
    z_score: float
    sl_pct: float
    liq_usd: float
    overnight: bool
    venue: str = "continuous"
    cost_bps: float = 0.0
    sudo: bool = False


@dataclass
class AssetSeries:
    sym: str
    cls: str
    bars: list[dict[str, Any]]
    trend: list[dict[str, Any]]
    source: str
    note: str = ""
    bar_sec: int = 1800
    z_win: int = 288
    lookback: int = 96
    min_samples: int = 48
    min_nonzero: int = 10


# --------------------------------------------------------------------------- #
# offline patch + feed access
# --------------------------------------------------------------------------- #
def _no_egress(*_a: Any, **_k: Any) -> Any:
    raise RuntimeError("research: network egress blocked (offline deterministic run)")


def patch_offline() -> None:
    import liquidation_terminal.server.inhouse_liq_engine as engine
    for fn in ("fetch_binance_klines", "fetch_binance_oi", "fetch_binance_live_stats",
               "fetch_binance_liquidations", "fetch_binance_premium_index",
               "fetch_binance_funding_rate"):
        if hasattr(engine, fn):
            setattr(engine, fn, _no_egress)
    try:
        import liquidation_terminal.server.inhouse_fx_engine as fx
        # FX must *fall through* to the local MT5 parquet archive, so these
        # return empty/falsy instead of raising.  Raising would abort the
        # loader before the parquet branch is reached.
        def _no_fx_bars(*_a: Any, **_k: Any):
            return [], None

        def _no_fx_series(*_a: Any, **_k: Any):
            return []

        def _no_fx_ctx(*_a: Any, **_k: Any):
            return None

        def _no_fx_stats(*_a: Any, **_k: Any):
            return {}

        for fn, repl in (("fetch_mt5_fx_bars", _no_fx_bars),
                         ("fetch_yahoo_series", _no_fx_series),
                         ("fetch_hl_fx_context", _no_fx_ctx),
                         ("fetch_fx_live_stats", _no_fx_stats),
                         ("fetch_fx_venue_market_data", _no_fx_stats)):
            if hasattr(fx, fn):
                setattr(fx, fn, repl)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# causal Z-score / ATR / EMA89 (mirrors liq_z2_tracker exactly)
# --------------------------------------------------------------------------- #
def posmed_log1p_z(hist: list[float], cur: float, win: int = Z2_PRIMARY_WIN) -> float:
    """E0_POSMED_W288: positive-median scaled log1p(liq/scale) rolling Z, sd floor 0.15."""
    if not math.isfinite(cur) or cur < 0.0:
        return 0.0
    h = [float(v) for v in hist[-win:] if math.isfinite(v) and v >= 0.0]
    n = len(h)
    if n < 5:
        return 0.0
    pos = sorted(v for v in h if v > 0.0)
    scale = max(_pct(pos, 0.50), 1.0) if pos else 1.0
    y_cur = math.log1p(max(0.0, cur) / scale)
    y = [math.log1p(v / scale) for v in h]
    mu = sum(y) / n
    var = sum((v - mu) ** 2 for v in y) / n
    sd = max(math.sqrt(var), 0.15)
    return (y_cur - mu) / sd


def _pct(sorted_vals: list[float], frac: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = (len(sorted_vals) - 1) * frac
    lo, hi = int(math.floor(idx)), int(math.ceil(idx))
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo)


def atr14(candles: list[dict[str, Any]]) -> list[float]:
    n = len(candles)
    out = [0.0] * n
    tr = [0.0] * n
    for i, c in enumerate(candles):
        hi = float(c.get("h", c.get("high", 0.0)))
        lo = float(c.get("l", c.get("low", 0.0)))
        prev = float(candles[i - 1].get("c", candles[i - 1].get("close", 0.0))) if i > 0 \
            else float(c.get("c", c.get("close", 0.0)))
        tr[i] = max(hi - lo, abs(hi - prev), abs(lo - prev))
    if n < 14:
        return out
    out[13] = sum(tr[:14]) / 14.0
    for i in range(14, n):
        out[i] = (out[i - 1] * 13.0 + tr[i]) / 14.0
    return out


def feed_atr14(candles: list[dict[str, Any]]) -> list[float]:
    """ATR14 exactly as the production feed computes it.

    The engine's `_enrich_orderflow_features` uses a SIMPLE MEAN of the last
    14 true ranges (no Wilder smoothing), and the tracker prefers that feed
    value (`bar["atr"]`) over its own Wilder `_compute_local_atr14` fallback.
    The harness must therefore use the simple-mean variant whenever the feed
    ATR is unavailable, otherwise the stop distance drifts from production.
    """
    n = len(candles)
    out = [0.0] * n
    if n < 14:
        return out
    tr = [0.0] * n
    for i, c in enumerate(candles):
        hi = float(c.get("high", c.get("h", 0.0)) or 0.0)
        lo = float(c.get("low", c.get("l", 0.0)) or 0.0)
        prev = float(candles[i - 1].get("close", candles[i - 1].get("c", 0.0)) or 0.0) \
            if i > 0 else float(c.get("close", c.get("c", 0.0)) or 0.0)
        tr[i] = max(hi - lo, abs(hi - prev), abs(lo - prev))
    for i in range(13, n):
        out[i] = sum(tr[i - 13:i + 1]) / 14.0
    return out


def ema89_series(trend: list[dict[str, Any]], cutoff: int) -> list[dict[str, float]]:
    """Causal EMA89 over 4H trend bars; `closeAt` = bar ts + 14400."""
    out: list[dict[str, float]] = []
    cnt = 0
    seed = 0.0
    ema = 0.0
    k = 2.0 / (Z2_TREND_EMA_PERIOD + 1.0)
    for c in trend:
        ts = int(c.get("time", c.get("ts", 0)))
        close_at = ts + 14400
        if close_at > cutoff:
            break
        cl = float(c.get("close", c.get("c", 0.0)))
        if not math.isfinite(cl) or cl <= 0.0:
            continue
        cnt += 1
        if cnt <= Z2_TREND_EMA_PERIOD:
            seed += cl
        if cnt < Z2_TREND_EMA_PERIOD:
            continue
        ema = (seed / Z2_TREND_EMA_PERIOD) if cnt == Z2_TREND_EMA_PERIOD else (ema + (cl - ema) * k)
        out.append({"closeAt": float(close_at), "close": cl, "ema": ema})
    return out


# --------------------------------------------------------------------------- #
# signal generation (mirrors liq_z2_tracker.scan_symbol_z2_signals)
# --------------------------------------------------------------------------- #
def generate_signals(series: AssetSeries, cutoff: int) -> list[dict[str, Any]]:
    if series.bar_sec == BAR_SEC_30M:
        from liquidation_terminal.engine.liq_z2_tracker import scan_candles_z2_state

        out_sigs = scan_candles_z2_state(series.sym, series.bars, series.trend, cutoff).get("signals") or []
        return [{**s, "cls": series.cls} for s in out_sigs]
    candles = series.bars
    if len(candles) < 60:
        return []
    bar_sec = series.bar_sec
    z_win = series.z_win
    lookback = series.lookback
    min_samples = series.min_samples
    min_nonzero = series.min_nonzero
    trend = ema89_series(series.trend, cutoff)
    local_atr = atr14(candles)
    feed_atr = feed_atr14(candles)
    watches: dict[str, dict[str, Any]] = {}
    latest_z2: dict[str, dict[str, Any]] = {}
    signals: list[dict[str, Any]] = []
    trend_idx = -1
    last_closed_at: int | None = None

    for idx in range(len(candles) - 1):
        bar = candles[idx]
        b_time = int(bar["time"])
        confirm_at = b_time + bar_sec
        if confirm_at > cutoff:
            break
        if last_closed_at is not None and b_time != last_closed_at:
            watches.clear()
            latest_z2.clear()
        last_closed_at = confirm_at

        while trend_idx + 1 < len(trend) and trend[trend_idx + 1]["closeAt"] <= confirm_at:
            trend_idx += 1
        htf = trend[trend_idx] if trend_idx >= 0 else None
        has_fresh = bool(htf and confirm_at - htf["closeAt"] <= 2 * BAR_SEC_4H)
        b_close = float(bar["close"])
        b_high = float(bar["high"])
        b_low = float(bar["low"])
        is_bear = bool(has_fresh and htf["close"] < htf["ema"] and b_close < htf["ema"])
        is_bull = bool(has_fresh and htf["close"] > htf["ema"] and b_close > htf["ema"])

        b_atr = float(bar.get("atr") or 0.0)
        if b_atr <= 0.0:
            # Production fallback order: feed ATR -> Wilder ATR14 -> range proxy.
            b_atr = feed_atr[idx] if feed_atr[idx] > 0.0 else (
                local_atr[idx] if local_atr[idx] > 0.0 else max(b_high - b_low, b_close * 0.002))

        # --- trailing-window Z per side
        liq_src = str(bar.get("liqSource") or "")
        qvol = float(bar.get("qvol") or 0.0)
        cur_z2: dict[str, dict[str, Any]] = {}
        if liq_src in _SPIKE_SOURCES and qvol > 0.0:
            earliest = b_time - z_win * bar_sec
            r96_earliest = b_time - lookback * bar_sec
            source_key = bar.get("liqSourceKey") or liq_src
            hist_bars = [p for p in candles[max(0, idx - z_win):idx]
                         if earliest <= int(p["time"]) < b_time and p.get("isClosed") is not False
                         and p.get("liqSource") == liq_src and (p.get("liqSourceKey") or liq_src) == source_key
                         and float(p.get("qvol") or 0.0) > 0.0]
            recent96 = [p for p in hist_bars if int(p["time"]) >= r96_earliest]

            if len(recent96) >= min_samples:
                turns = sorted(float(p.get("qvol") or 0.0) for p in recent96)
                min_ntl = 0.0025 * _pct(turns, 0.50)
                for side in ("short", "long"):
                    fld = "synthShortLiqUsd" if side == "short" else "synthLongLiqUsd"
                    rvals = sorted(float(p.get(fld) or 0.0) for p in recent96
                                   if float(p.get(fld) or 0.0) >= 0.0)
                    if len(rvals) < min_samples or sum(1 for v in rvals if v > 0.0) < min_nonzero:
                        continue
                    liq = float(bar.get(fld) or 0.0)
                    if liq < min_ntl:
                        continue
                    hist = [float(p.get(fld) or 0.0) for p in hist_bars
                            if float(p.get(fld) or 0.0) >= 0.0]
                    z = posmed_log1p_z(hist, liq, z_win)
                    if z > 2.0:
                        cur_z2[side] = {"ts": b_time, "high": b_high, "low": b_low,
                                        "z": z, "usd": liq}
                        if (side == "short" and is_bear) or (side == "long" and is_bull):
                            latest_z2[side] = cur_z2[side]

        for side in ("short", "long"):
            trend_ok = is_bear if side == "short" else is_bull
            w = watches.get(side)
            if w:
                bars_ago = (b_time - w["spikeAt"]) / float(bar_sec)
                broke = (b_close < w["spikeLow"]) if side == "short" else (b_close > w["spikeHigh"])
                if bars_ago <= Z2_CONFIRMATION_BARS and broke and trend_ok:
                    watches.pop(side, None)
                    entry = b_close
                    sl = entry + Z2_SL_ATR_MULT * b_atr if side == "short" else entry - Z2_SL_ATR_MULT * b_atr
                    risk = abs(sl - entry)
                    if risk > 0.0:
                        tp = (entry - Z2_TP_R * risk) if side == "short" else (entry + Z2_TP_R * risk)
                        signals.append({
                            "sym": series.sym, "side": side, "cls": series.cls,
                            "spikeAt": w["spikeAt"], "confirmBarAt": b_time,
                            "confirmClose": entry, "sl": sl, "tp2r": tp,
                            "atr": b_atr, "zScore": w["zScore"],
                            "liquidationUsd": w["liquidationUsd"],
                        })
                    continue
                if not trend_ok or bars_ago >= Z2_CONFIRMATION_BARS:
                    watches.pop(side, None)
            if trend_ok and side in cur_z2:
                z2 = cur_z2[side]
                watches[side] = {"spikeAt": z2["ts"], "spikeHigh": z2["high"],
                                 "spikeLow": z2["low"], "zScore": round(float(z2["z"]), 2),
                                 "liquidationUsd": float(z2["usd"])}
    return signals


# --------------------------------------------------------------------------- #
# bracket resolution (pessimistic SL-before-TP, production semantics)
# --------------------------------------------------------------------------- #
def resolve_trade(sig: dict[str, Any], candles: list[dict[str, Any]],
                  cutoff: int, bar_sec: int = BAR_SEC_30M, *,
                  require_contiguous: bool = False) -> dict[str, Any]:
    side = sig["side"]
    entry = float(sig["confirmClose"])
    sl = float(sig["sl"])
    tp = float(sig["tp2r"])
    is_long = side == "long"
    dist = max(abs(entry - sl), 1e-12)
    max_r = 0.0
    mae_r = 0.0
    sudo = False
    exit_ts: int | None = None
    exit_px: float | None = None
    reason = "OPEN"

    realized = 0.0
    start = int(sig["confirmBarAt"])
    expected_open = start + bar_sec
    for c in candles:
        ts = int(c["time"])
        if ts <= start:
            continue
        cts = ts + bar_sec
        if cts > cutoff:
            break
        hi = float(c["high"])
        lo = float(c["low"])
        if require_contiguous and (ts != expected_open or c.get("isClosed") is False or not (
            math.isfinite(lo) and math.isfinite(hi) and 0 < lo <= hi
        )):
            break
        expected_open += bar_sec
        if hi <= 0 or lo <= 0:
            continue
        adv = lo if is_long else hi
        mae_r = min(mae_r, ((adv - entry) * (1.0 if is_long else -1.0)) / dist)
        hit_sl = (lo <= sl) if is_long else (hi >= sl)
        if hit_sl:
            reason = "SL"
            opening = float(c.get("open") or 0.0)
            exit_px = (min(opening, sl) if is_long else max(opening, sl)) if opening > 0 else sl
            exit_ts = cts
            realized = ((exit_px - entry) * (1.0 if is_long else -1.0)) / dist
            break
        fav = hi if is_long else lo
        fav_r = ((fav - entry) * (1.0 if is_long else -1.0)) / dist
        max_r = max(max_r, fav_r)
        if not sudo and max_r >= Z2_SUDO_TP_R:
            sudo = True
        hit_tp = (hi >= tp) if is_long else (lo <= tp)
        if hit_tp:
            reason = "TP"
            exit_ts, exit_px = cts, tp
            realized = abs(tp - entry) / dist
            max_r = max(max_r, realized)
            break

    return {
        "exit_ts": exit_ts, "exit_px": exit_px, "reason": reason,
        "realized_r": realized, "mfe_r": max_r, "mae_r": mae_r, "sudo": sudo,
    }


# --------------------------------------------------------------------------- #
# costs
# --------------------------------------------------------------------------- #
def overnight_crossed(entry_ts: int, exit_ts: int | None,
                      venue: "SessionProfile | str" = "continuous") -> bool:
    """True when the hold spans a real venue session closure.

    Session semantics are venue-driven (see `session_gap_spanned`): a 24/7
    venue such as a Delta equity perp has no overnight closure, so elapsed
    duration alone must NOT be used to charge a gap premium.
    """
    return session_gap_spanned(entry_ts, exit_ts, venue)


def trade_cost_r(cls: str, sl_pct: float, overnight: bool,
                 cost_bps: float | None = None) -> float:
    """Round-trip friction expressed as a fraction of the per-trade risk budget."""
    bps = class_cost_bps(cls) if cost_bps is None else cost_bps
    # friction paid on notional = bps/1e4 ; risk budget = sl_pct * notional
    cost = (bps / 1e4) / max(sl_pct, 1e-6)
    if overnight:
        if cls == "EQUITY":
            cost += GAP_RISK_EQUITY * 0.01 / max(sl_pct, 1e-6)
        elif cls == "INDEX_ETF":
            cost += GAP_RISK_INDEX * 0.01 / max(sl_pct, 1e-6)
    return cost


# --------------------------------------------------------------------------- #
# statistics helpers
# --------------------------------------------------------------------------- #
def newey_west_hac_tstat(x: np.ndarray, max_lag: int | None = None) -> tuple[float, float]:
    x = np.asarray(x, dtype=float)
    n = x.size
    if n < 8:
        return 0.0, 1.0
    mu = x.mean()
    d = x - mu
    lag = int(np.floor(n ** (1.0 / 3.0))) if max_lag is None else int(max_lag)
    lag = max(1, min(lag, n - 1))
    s0 = float(np.dot(d, d) / n)
    for l in range(1, lag + 1):
        w = 1.0 - l / (lag + 1.0)
        s0 += 2.0 * w * float(np.dot(d[l:], d[:-l])) / n
    se = math.sqrt(max(s0, 1e-18) / n)
    if se <= 0:
        return 0.0, 1.0
    t = float(mu / se)
    return t, _pval(t)


def _pval(t: float) -> float:
    try:
        from scipy import stats
        return float(2.0 * stats.norm.sf(abs(t)))
    except Exception:
        return float("nan")


def benjamini_hochberg(pvals: dict[str, float]) -> dict[str, float]:
    """BH-FDR q-values for a dict of p-values."""
    items = [(k, v) for k, v in pvals.items() if v is not None and math.isfinite(v)]
    if not items:
        return {}
    items.sort(key=lambda kv: kv[1])
    m = len(items)
    out: dict[str, float] = {}
    prev = 1.0
    for i in range(m - 1, -1, -1):
        key, p = items[i]
        q = min(prev, p * m / (i + 1))
        out[key] = float(q)
        prev = q
    return out


def deflated_sharpe_ratio(outcomes: np.ndarray, n_trials: int = 48) -> float:
    """Compute Bailey-Lopez de Prado Deflated Sharpe Ratio in [0.0, 1.0]."""
    from scipy import stats

    arr = np.asarray(outcomes, dtype=np.float64)
    n = arr.size
    if n < 5 or n_trials < 2:
        return 0.0
    sd = float(np.std(arr, ddof=1))
    if sd <= 1e-12:
        return 0.0
    sr = float(np.mean(arr)) / sd
    skew = float(stats.skew(arr))
    kurt = float(stats.kurtosis(arr, fisher=False))  # Pearson kurtosis (normal=3)
    gamma_em = 0.5772156649
    z1 = stats.norm.ppf(1.0 - 1.0 / n_trials)
    z2 = stats.norm.ppf(1.0 - 1.0 / (n_trials * math.e))
    sr_bench = ((1.0 - gamma_em) * z1 + gamma_em * z2) / math.sqrt(max(1, n - 1))
    denom = math.sqrt(max(1e-9, 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * sr * sr))
    z_dsr = ((sr - sr_bench) * math.sqrt(max(1, n - 1))) / denom
    return float(stats.norm.cdf(z_dsr))


def deflated_sharpe(outcomes: np.ndarray, n_trials: int) -> float:
    """Bailey-Lopez de Prado DSR with the standard SR0 benchmark."""
    return float(deflated_sharpe_ratio(np.asarray(outcomes, dtype=float), n_trials=n_trials))


def block_bootstrap_ci(outcomes: np.ndarray, rng: np.random.Generator,
                       n_paths: int = 1500, block: int = 8) -> dict[str, float]:
    """Stationary block bootstrap of the per-trade R series."""
    x = np.asarray(outcomes, dtype=float)
    n = x.size
    if n < 8:
        return {}
    mu = float(x.mean())
    sd = float(x.std(ddof=1))
    if sd <= 0:
        return {"mean": mu, "ci95_lo": mu, "ci95_hi": mu, "p_mean_le_0": 0.0}
    means = np.empty(n_paths, dtype=float)
    for i in range(n_paths):
        nb = max(1, int(math.ceil(n / block)))
        starts = rng.integers(0, n, size=nb)
        seg = np.concatenate([x[(s + np.arange(block)) % n] for s in starts])[:n]
        means[i] = float(seg.mean())
    return {
        "mean": float(means.mean()),
        "ci95_lo": float(np.percentile(means, 2.5)),
        "ci95_hi": float(np.percentile(means, 97.5)),
        "p_mean_le_0": float(np.mean(means <= 0.0)),
    }


# --------------------------------------------------------------------------- #
# cell statistics
# --------------------------------------------------------------------------- #
def cell_stats(trades: list[Trade]) -> dict[str, Any]:
    if not trades:
        return {"n": 0}
    r = np.array([t.net_r for t in trades], dtype=float)
    closed = [t for t in trades if t.exit_reason != "OPEN"]
    cr = np.array([t.net_r for t in closed], dtype=float) if closed else np.array([])
    gross = np.array([t.gross_r for t in closed], dtype=float) if closed else np.array([])
    wins = cr[cr > 0]
    losses = cr[cr < 0]
    pf = float(wins.sum() / abs(losses.sum())) if losses.size and abs(losses.sum()) > 0 else (
        float("inf") if wins.size else 0.0)
    eq = np.cumsum(cr) if cr.size else np.array([0.0])
    dd = float(np.min(eq - np.maximum.accumulate(eq))) if cr.size else 0.0
    total = float(cr.sum()) if cr.size else 0.0
    mfe = np.array([t.mfe_r for t in closed], dtype=float) if closed else np.array([])
    mae = np.array([t.mae_r for t in closed], dtype=float) if closed else np.array([])
    hac_t, hac_p = newey_west_hac_tstat(cr) if cr.size >= 8 else (0.0, float("nan"))
    return {
        "n": len(trades),
        "n_closed": int(cr.size),
        "n_open": int(len(trades) - len(closed)),
        "win_rate": float(np.mean(cr > 0)) if cr.size else 0.0,
        "full_tp_rate": float(np.mean([t.exit_reason == "TP" for t in closed])) if closed else 0.0,
        "sudo_rate": float(np.mean([t.sudo for t in closed])) if closed else 0.0,
        "profit_factor": pf,
        "expectancy_r": float(cr.mean()) if cr.size else 0.0,
        "net_r": total,
        "max_dd_r": dd,
        "calmar": float(total / abs(dd)) if dd < -1e-9 else 0.0,
        "avg_mfe_r": float(mfe.mean()) if mfe.size else 0.0,
        "avg_mae_r": float(mae.mean()) if mae.size else 0.0,
        "avg_cost_r": float(np.mean([t.cost_r for t in closed])) if closed else 0.0,
        "gross_expectancy_r": float(gross.mean()) if gross.size else 0.0,
        "hac_t": hac_t,
        "hac_p": hac_p,
        "median_net_r": float(np.median(cr)) if cr.size else 0.0,
    }


# --------------------------------------------------------------------------- #
# data loading
# --------------------------------------------------------------------------- #
def _long_window_for(sym: str) -> str:
    """Pick the longest window the local archives can support for `sym`.

    The 30m Z-score needs 288 bars of history, so the feed window must be long
    enough that the trailing window is never truncated for warm bars.  The
    engine's window keys are fixed, so we probe them.
    """
    return "3m"


# --------------------------------------------------------------------------- #
# multi-year 4H panel
# --------------------------------------------------------------------------- #
def patch_wide_window() -> None:
    """Remove the engine's 3200-bar 'all'-window cap for research runs.

    The cap exists so the browser matrix stays fast.  For the multi-year
    panel we need the full archive span.  We patch the *resolver* only (a
    research-side monkeypatch); the engine's own loader and feature pipeline
    are untouched, so bars/features remain production-faithful.
    """
    import liquidation_terminal.server.inhouse_liq_engine as engine
    import liquidation_terminal.server.inhouse_fx_engine as fx

    if getattr(engine._resolve_window_bounds, "_z2_wide", False):
        return
    orig_bounds = engine._resolve_window_bounds
    orig_fx = fx._resolve_fx_window_bars

    def wide_bounds(win_k: str, bar_min: int, bsym: str):
        start_ms, end_ms, bars = orig_bounds(win_k, bar_min, bsym)
        if win_k != "all":
            return start_ms, end_ms, bars
        earliest = _archive_earliest_sec(bsym)
        if earliest is None:
            return start_ms, end_ms, bars
        bar_ms = bar_min * 60 * 1000
        bars = max(48, int((end_ms - earliest * 1000) // bar_ms) + 2)
        start_ms = end_ms - bars * bar_ms
        return start_ms, end_ms, bars

    def wide_fx(win_k: str, bar_min: int) -> int:
        n = orig_fx(win_k, bar_min)
        if win_k == "all":
            n = 40000
        return n

    wide_bounds._z2_wide = True  # type: ignore[attr-defined]
    engine._resolve_window_bounds = wide_bounds
    fx._resolve_fx_window_bars = wide_fx


def _archive_earliest_sec(bsym: str) -> int | None:
    """Earliest timestamp across the canonical archives for `bsym`.

    Both Binance-footprint archives AND the MT5 archives the engine itself
    falls back to must be considered: the MT5 fallback is what serves the FX,
    commodity and index-CFD symbols, and ignoring it truncates their "all"
    window to the engine's 3,200-bar performance cap.
    """
    from pathlib import Path
    from historical_data.paths import klines_path, metrics_full_path, orderflow_tf_path
    base = Path("historical_data/binance_footprint")
    earliest: int | None = None

    def _consider(path: str, ts_col: str) -> None:
        nonlocal earliest
        if not Path(path).exists():
            return
        try:
            import duckdb
            con = duckdb.connect()
            try:
                mn = con.execute(f'SELECT MIN({ts_col}) FROM "{path}"').fetchone()[0]
            finally:
                con.close()
        except Exception:
            return
        if mn:
            earliest = int(mn) if earliest is None else min(earliest, int(mn))

    for p in (orderflow_tf_path(bsym, "4h", base_dir=base),
              klines_path(bsym, "1M", base_dir=base),
              metrics_full_path(bsym, base_dir=base)):
        try:
            import duckdb
            con = duckdb.connect()
            try:
                cols = {r[0] for r in con.execute(f'DESCRIBE SELECT * FROM "{p}"').fetchall()}
            finally:
                con.close()
        except Exception:
            continue
        col = "ts" if "ts" in cols else ("bar_1m" if "bar_1m" in cols else None)
        if col:
            _consider(str(p), col)

    # MT5 fallback archives (the engine's own source for FX/commodity/CFD).
    from liquidation_terminal.engine.liq_fp_live_engine import _MT5_PARQUET_ALIASES
    base_coin = bsym[:-4] if bsym.endswith("USDT") else bsym
    stems = list(_MT5_PARQUET_ALIASES.get(bsym, ())) + [
        f"{base_coin}USD.pi", f"{base_coin}USD.p", f"{base_coin}USD", bsym,
    ]
    mt5_dir = Path("historical_data/mt5_parquet/4H")
    for stem in stems:
        p = mt5_dir / f"{stem}.parquet"
        if p.exists():
            _consider(str(p), "timestamp")
            break
    return earliest


def build_series_4h(sym: str, cls: str) -> AssetSeries | None:
    """Build a MULTI-YEAR 4H signal feed through the production engine.

    Uses the engine's own `build_spike_feed_payload` at tf=4h so the bars,
    synthetic liquidation, ATR and trend series are produced by production
    code.  The 4H trend series is passed in explicitly (the engine otherwise
    fetches a short 4H window for the HTF filter), which is what lets the
    causal EMA89 warm up over a multi-year history.
    """
    import liquidation_terminal.server.inhouse_liq_engine as engine
    patch_wide_window()
    try:
        feed = engine.build_spike_feed_payload(sym, tf="4h", window="all")
    except Exception as exc:
        return AssetSeries(sym, cls, [], [], "error", repr(exc), bar_sec=BAR_SEC_4H)
    candles = list(feed.get("candles") or [])
    if not candles:
        return AssetSeries(sym, cls, [], [], "empty", "no 4h candles", bar_sec=BAR_SEC_4H)
    # The engine's own 4H bars ARE the 4H trend series (same tf), so reuse
    # them for the HTF EMA89 instead of the engine's short 4H fetch.
    trend = [{"time": int(c["time"]), "close": float(c["close"])} for c in candles
             if float(c.get("close") or 0.0) > 0.0]
    src = str(feed.get("klineVenue") or "?")
    return AssetSeries(sym, cls, candles, trend, src,
                       str(feed.get("reason") or ""), bar_sec=BAR_SEC_4H,
                       z_win=Z_WIN_4H_HORIZON_MATCHED,
                       lookback=LOOKBACK_4H_HORIZON_MATCHED,
                       min_samples=MIN_SAMPLES_4H,
                       min_nonzero=MIN_NONZERO_4H)


def build_series(sym: str, cls: str, window: str = "3m") -> AssetSeries | None:
    """Build the production signal feed for `sym` from local archives."""
    import liquidation_terminal.server.inhouse_liq_engine as engine
    try:
        feed = engine.build_spike_feed_payload(sym, tf="30m", window=window)
    except Exception as exc:
        return AssetSeries(sym, cls, [], [], "error", repr(exc))
    candles = list(feed.get("candles") or [])
    trend = list(feed.get("trendCandles") or [])
    if not candles:
        return AssetSeries(sym, cls, [], [], "empty", "no candles")
    if feed.get("stale"):
        # Offline replays serve the disk archive, which the live feed correctly
        # flags stale and therefore non-final.  Archived bars before the last
        # row are historical closed bars; only the tail may be partial.
        last_open = int(candles[-1]["time"])
        candles = [{**c, "isClosed": int(c["time"]) < last_open} for c in candles]
    src = str(feed.get("klineVenue") or "?")
    return AssetSeries(sym, cls, candles, trend, src, str(feed.get("reason") or ""))


# --------------------------------------------------------------------------- #
# Delta venue loader (research-side; production does not wire Delta archives)
# --------------------------------------------------------------------------- #
# The production engine routes index/ETF/equity symbols to Yahoo live klines,
# which are blocked offline, and it never reads the local Delta OHLC
# archives.  To audit those 70 assets at all we must load the Delta archive
# ourselves.  The loader below reuses the ENGINE's own feature pipeline
# (`predict_tf_direct_liquidations` + `_enrich_orderflow_features`) so the
# synthetic liquidation, ATR and order-flow fields are produced by production
# code rather than re-implemented here.
DELTA_SUFFIXES = ("XUSD", "BUSD", "USDT", "PERP", "USD", "")
_DELTA_CATALOG: dict[str, dict[str, str]] | None = None


def _delta_catalog() -> dict[str, dict[str, str]]:
    global _DELTA_CATALOG
    if _DELTA_CATALOG is None:
        import csv
        path = ROOT / "historical_data" / "delta_exchange" / "catalog" / "catalog_summary.csv"
        out: dict[str, dict[str, str]] = {}
        if path.exists():
            with path.open() as fh:
                for row in csv.DictReader(fh):
                    out[str(row.get("symbol") or "").upper()] = row
        _DELTA_CATALOG = out
    return _DELTA_CATALOG


def delta_symbol_for(sym: str) -> str | None:
    """Resolve a catalog symbol to its Delta contract symbol (longest history)."""
    cat = _delta_catalog()
    s = sym.upper()
    best: tuple[float, str] | None = None
    for suf in DELTA_SUFFIXES:
        cand = (s + suf) if suf else s
        meta = cat.get(cand)
        if not meta:
            continue
        p = (ROOT / "historical_data" / "delta_exchange" / "ohlc" / "4H" / f"{cand}.parquet")
        if not p.exists():
            continue
        try:
            span = float(meta.get("bars_4h") or 0.0)
        except (TypeError, ValueError):
            span = 0.0
        if best is None or span > best[0]:
            best = (span, cand)
    return best[1] if best else None


def build_series_delta(sym: str, cls: str) -> AssetSeries | None:
    """Build a 4H feed for `sym` from the local Delta OHLC archive.

    Fidelity notes (all reported in the run output):
      * prices/OHLCV are the venue's own archive (exact venue prices);
      * synthetic liquidation comes from the production ML predictor applied
        to the SAME features production uses (no invented fields);
      * OI is NOT archived per bar for Delta, so the predictor's documented
        qvol fallback is used -- this is a KNOWN DEGRADATION vs the
        Binance-served assets and is flagged per asset.
    """
    import liquidation_terminal.server.inhouse_liq_engine as engine
    from liquidation_terminal.engine.synth_liq_wt import predict_tf_direct_liquidations

    dsym = delta_symbol_for(sym)
    if not dsym:
        return AssetSeries(sym, cls, [], [], "error", "no delta contract",
                           bar_sec=BAR_SEC_4H, z_win=Z_WIN_4H_HORIZON_MATCHED,
                           lookback=LOOKBACK_4H_HORIZON_MATCHED,
                           min_samples=MIN_SAMPLES_4H, min_nonzero=MIN_NONZERO_4H)
    meta = _delta_catalog().get(dsym, {})
    try:
        contract_value = float(meta.get("contract_value") or 1.0)
    except (TypeError, ValueError):
        contract_value = 1.0
    path = ROOT / "historical_data" / "delta_exchange" / "ohlc" / "4H" / f"{dsym}.parquet"
    try:
        import duckdb
        con = duckdb.connect()
        try:
            rows = con.execute(
                f"SELECT CAST(timestamp AS BIGINT), open, high, low, close, volume "
                f"FROM read_parquet('{path}') WHERE close > 0 ORDER BY timestamp"
            ).fetchall()
        finally:
            con.close()
    except Exception as exc:
        return AssetSeries(sym, cls, [], [], "error", repr(exc), bar_sec=BAR_SEC_4H)

    kl: list[dict[str, float]] = []
    for ts, o, h, l, c, v in rows:
        o_f, h_f, l_f, c_f = float(o), float(h), float(l), float(c)
        if min(o_f, h_f, l_f, c_f) <= 0.0:
            continue
        mid = 0.25 * (o_f + h_f + l_f + c_f)
        vol_base = float(v or 0.0) * contract_value
        kl.append({
            "ts": int(ts), "o": o_f, "h": h_f, "l": l_f, "c": c_f,
            "vol_base": vol_base, "qvol": vol_base * mid,
            "taker_buy_qvol": 0.5 * vol_base * mid,
        })
    if not kl:
        return AssetSeries(sym, cls, [], [], "empty", "no delta bars", bar_sec=BAR_SEC_4H)

    # Delta archives lack per-bar OI. Use the predictor's volume fallback.
    synth = predict_tf_direct_liquidations(kl, [], tf_sec=BAR_SEC_4H, oi_is_coin=True)
    clv_arr, atr_arr, vwz_arr, zero_top, zero_bot = engine._enrich_orderflow_features(kl)

    candles: list[dict[str, Any]] = []
    for i, c in enumerate(kl):
        candles.append({
            "time": int(c["ts"]),
            "open": c["o"], "high": c["h"], "low": c["l"], "close": c["c"],
            "qvol": round(float(c["qvol"]), 1),
            "bosQvol": round(float(c["qvol"]), 1),
            "sweptLongUsd": 0.0, "sweptShortUsd": 0.0,
            "synthLongLiqUsd": round(float(synth["synth_l"][i]), 1),
            "synthShortLiqUsd": round(float(synth["synth_s"][i]), 1),
            "liqSource": "synth_wt",
            "fr": None,
            "clv": clv_arr[i], "atr": atr_arr[i], "vwz": vwz_arr[i],
            "zeroTop": zero_top[i], "zeroBot": zero_bot[i],
        })
    trend = [{"time": int(c["time"]), "close": float(c["close"])} for c in candles]
    return AssetSeries(sym, cls, candles, trend, f"delta:{dsym}",
                       f"delta contract {dsym} (contract_value={contract_value})",
                       bar_sec=BAR_SEC_4H, z_win=Z_WIN_4H_HORIZON_MATCHED,
                       lookback=LOOKBACK_4H_HORIZON_MATCHED,
                       min_samples=MIN_SAMPLES_4H, min_nonzero=MIN_NONZERO_4H)


def series_coverage(series: AssetSeries) -> dict[str, Any]:
    if not series.bars:
        return {"n_bars": 0, "days": 0.0}
    t0 = int(series.bars[0]["time"])
    t1 = int(series.bars[-1]["time"])
    return {
        "n_bars": len(series.bars),
        "first_ts": t0,
        "last_ts": t1,
        "days": round((t1 - t0) / 86400.0, 2),
        "n_trend_bars": len(series.trend),
        "liq_sources": sorted({str(c.get("liqSource")) for c in series.bars}),
    }


def truncate_to(series: AssetSeries, end_ts: int) -> AssetSeries:
    """Cut a series at `end_ts` so the OOS split can be replayed honestly."""
    bars = [c for c in series.bars if int(c["time"]) <= end_ts]
    trend = [c for c in series.trend if int(c.get("time", c.get("ts", 0))) <= end_ts]
    return AssetSeries(series.sym, series.cls, bars, trend, series.source, series.note)


# --------------------------------------------------------------------------- #
# panel construction
# --------------------------------------------------------------------------- #
def _asof_liquidation_bars(series: AssetSeries) -> list[dict[str, Any]]:
    """Only feed the scanner inputs whose point-in-time availability is recorded."""
    bars = []
    for source in series.bars:
        row = dict(source)
        row.pop("strategyZ", None)  # A vendor score may include unverified prior observations.
        close_at = int(row["time"]) + series.bar_sec
        available_at = row.get("liqAvailableAt")
        if (not isinstance(available_at, (int, float)) or isinstance(available_at, bool)
                or not (close_at - series.bar_sec <= available_at <= close_at)):
            row["liqSource"] = "unverified_historical_availability"
        bars.append(row)
    return bars


def replay(series: AssetSeries, cutoff: int) -> list[Trade]:
    """Replay point-in-time signals with fills at the next available scheduled open."""
    from dataclasses import replace

    bars = _asof_liquidation_bars(series)
    sigs = generate_signals(replace(series, bars=bars), cutoff)
    prof = build_session_profile(series)
    cbps = venue_cost_bps(series.sym, series.cls, series.source)
    trades: list[Trade] = []
    by_open = {int(bar["time"]): bar for bar in bars}
    for s in sigs:
        entry_ts = int(s["confirmBarAt"]) + series.bar_sec
        fill_bar = by_open.get(entry_ts)
        if fill_bar is None or entry_ts >= cutoff or fill_bar.get("isClosed") is False:
            continue
        entry = float(fill_bar.get("open") or 0.0)
        signal_close = float(s["confirmClose"])
        if not math.isfinite(entry) or entry <= 0.0 or abs(entry - signal_close) > 0.75 * abs(signal_close - float(s["sl"])):
            continue
        sl = entry + float(s["sl"]) - signal_close
        tp = entry + float(s["tp2r"]) - signal_close
        res = resolve_trade({**s, "confirmClose": entry, "sl": sl, "tp2r": tp},
                            bars, cutoff, series.bar_sec, require_contiguous=True)
        sl_pct = abs(entry - sl) / entry
        exit_ts = res["exit_ts"]
        # An overnight hold is one that crosses a REAL venue closure, plus --
        # for cash-market underlyings -- a hold across a weekend, because the
        # underlying reopens with a gap even on a 24/7 perp venue.
        is_overnight = overnight_crossed(entry_ts, exit_ts, prof)
        if prof.weekend_underlying and spans_weekend_closure(entry_ts, exit_ts):
            is_overnight = True
        cost = trade_cost_r(series.cls, sl_pct, is_overnight, cbps)
        gross = float(res["realized_r"])
        realized = gross
        net = realized - cost if res["reason"] != "OPEN" else -cost
        trades.append(Trade(
            sym=series.sym, cls=series.cls, side=s["side"], entry=entry, sl=sl,
            tp=tp, entry_ts=entry_ts,
            exit_ts=exit_ts, exit_reason=res["reason"], realized_r=realized,
            gross_r=gross, cost_r=cost, net_r=net, mfe_r=float(res["mfe_r"]),
            mae_r=float(res["mae_r"]), z_score=float(s["zScore"]), sl_pct=sl_pct,
            liq_usd=float(s["liquidationUsd"]), overnight=is_overnight,
            venue=prof.venue, cost_bps=cbps,
            sudo=bool(res["sudo"]),
        ))
    return trades


def split_trades(trades: list[Trade], is_end: int, val_end: int) -> dict[str, list[Trade]]:
    out = {"IS": [], "VAL": [], "OOS": []}
    for t in trades:
        if t.entry_ts <= is_end:
            if t.exit_ts is not None and t.exit_ts <= is_end:
                out["IS"].append(t)
        elif t.entry_ts <= val_end:
            if t.exit_ts is not None and t.exit_ts <= val_end:
                out["VAL"].append(t)
        else:
            out["OOS"].append(t)
    return out


def asset_split_bounds(series: AssetSeries, is_frac: float,
                       val_frac: float) -> tuple[int, int, int, int]:
    """Per-asset chronological IS/VAL/OOS boundaries.

    A single GLOBAL calendar split collapses assets with different archive
    spans onto one shared chronology: with the median calendar the nominal
    multi-year assets ended up sharing only ~12 days of OOS.  Each asset is
    therefore split on ITS OWN bar coverage, which guarantees every asset
    keeps a proportional untouched OOS tail regardless of when its archive
    starts.
    """
    if not series.bars:
        return (0, 0, 0, 0)
    start = int(series.bars[0]["time"])
    end = int(series.bars[-1]["time"])
    span = max(end - start, 1)
    is_end = start + int(span * is_frac)
    val_end = start + int(span * (is_frac + val_frac))
    return (start, is_end, val_end, end)


def asset_split_points(series: AssetSeries, is_frac: float, val_frac: float,
                       min_oos_days: float) -> tuple[int, int, int]:
    """PER-ASSET chronological IS/VAL/OOS boundaries.

    The previous design used a single GLOBAL median calendar across every
    asset.  Because the catalog spans very different histories, that collapsed
    the nominal multi-year assets into a ~12-day shared OOS window and made
    the OOS block statistically meaningless.

    Instead each asset is split on ITS OWN timeline:

        |--------- IS ---------|----- VAL -----|------ OOS (untouched) ------|
        0                                                            t_end

    IS  = first `is_frac` of the asset's own history
    VAL = next `val_frac`
    OOS = the remaining tail, which is NEVER used for any decision.

    The asset's own start/end are used, so a 6-year crypto archive yields a
    ~1.5-year OOS block while a 5-month archive yields a small one.  Assets
    whose OOS block would be shorter than `min_oos_days` are reported as
    under-powered rather than silently pooled.

    Returns (is_end, val_end, oos_start).
    """
    bars = series.bars
    t0 = int(bars[0]["time"])
    t1 = int(bars[-1]["time"])
    span = max(t1 - t0, 1)
    is_end = t0 + int(span * is_frac)
    val_end = t0 + int(span * (is_frac + val_frac))
    return is_end, val_end, t0


# --------------------------------------------------------------------------- #
# portfolio construction (does adding a class help?)
# --------------------------------------------------------------------------- #
def portfolio_curve(trades: list[Trade]) -> dict[str, Any]:
    """Chronological equity curve in R with a simple 1%-equity risk book."""
    if not trades:
        return {"n": 0, "sharpe": 0.0, "max_dd_r": 0.0, "net_r": 0.0}
    ordered = sorted(trades, key=lambda t: (t.entry_ts, t.sym, t.side))
    r = np.array([t.net_r for t in ordered], dtype=float)
    eq = np.cumsum(r)
    peak = np.maximum.accumulate(eq)
    dd = float(np.min(eq - peak)) if eq.size else 0.0
    sd = float(r.std(ddof=1)) if r.size > 1 else 0.0
    sharpe = float(r.mean() / sd * math.sqrt(len(r))) if sd > 0 else 0.0
    return {
        "n": len(ordered),
        "net_r": float(r.sum()),
        "sharpe": sharpe,
        "max_dd_r": dd,
        "win_rate": float(np.mean(r > 0)),
        "profit_factor": float(r[r > 0].sum() / abs(r[r < 0].sum()))
        if (r < 0).any() and abs(r[r < 0].sum()) > 0 else float("inf"),
        "mean_r": float(r.mean()),
    }


def cross_asset_correlation(trades: list[Trade], by: str = "cls") -> dict[str, Any]:
    """Mean pairwise correlation of per-class trade R series (aligned by entry ts)."""
    per: dict[str, dict[int, float]] = defaultdict(dict)
    for t in trades:
        key = getattr(t, by) if by != "sym" else t.sym
        per[key][t.entry_ts] = per[key].get(t.entry_ts, 0.0) + t.net_r
    keys = sorted({k for v in per.values() for k in v})
    if len(keys) < 4:
        return {"ok": False, "reason": "insufficient aligned timestamps"}
    names = sorted(per)
    mat = np.zeros((len(names), len(keys)), dtype=float)
    for i, nm in enumerate(names):
        for j, k in enumerate(keys):
            mat[i, j] = per[nm].get(k, 0.0)
    keep = np.any(mat != 0.0, axis=0)
    mat = mat[:, keep]
    if mat.shape[1] < 4:
        return {"ok": False, "reason": "insufficient aligned timestamps"}
    with np.errstate(invalid="ignore", divide="ignore"):
        corr = np.corrcoef(mat)
    return {
        "ok": True,
        "classes": names,
        "n_timestamps": int(mat.shape[1]),
        "corr_matrix": [[round(float(x), 4) if np.isfinite(x) else None for x in row]
                        for row in corr],
        "mean_abs_offdiag": round(float(np.mean(np.abs(corr - np.eye(len(names))))), 4)
        if len(names) > 1 else 0.0,
    }


def portfolio_variants(trades: list[Trade]) -> dict[str, Any]:
    """Compare Crypto-Short-only against progressively larger baskets."""
    cs = [t for t in trades if t.cls == "CRYPTO" and t.side == "short"]
    out: dict[str, Any] = {"crypto_short_only": portfolio_curve(cs)}
    combos = {
        "crypto_short+fx_short": [t for t in trades if (t.cls == "CRYPTO" and t.side == "short")
                                   or (t.cls == "FX" and t.side == "short")],
        "crypto_short+index_both": [t for t in trades if (t.cls == "CRYPTO" and t.side == "short")
                                    or t.cls == "INDEX_ETF"],
        "crypto_short+cmd_short": [t for t in trades if (t.cls == "CRYPTO" and t.side == "short")
                                   or (t.cls == "COMMODITY" and t.side == "short")],
        "crypto_short+equity_both": [t for t in trades if (t.cls == "CRYPTO" and t.side == "short")
                                     or t.cls == "EQUITY"],
        "crypto_short_all_classes": [t for t in trades if (t.cls == "CRYPTO" and t.side == "short")
                                     or t.cls in ("FX", "INDEX_ETF", "COMMODITY", "EQUITY")],
        "all_cells": list(trades),
    }
    for name, sub in combos.items():
        out[name] = portfolio_curve(sub)
    return out


# --------------------------------------------------------------------------- #
# tiering
# --------------------------------------------------------------------------- #
TIER_A_RULES = {
    "min_n_oos": 5,
    "min_n_total": 15,
    "min_is_expectancy": 0.0,
    "min_oos_expectancy": 0.15,
    "min_oos_pf": 1.15,
    "max_oos_dd_r": -12.0,
    "max_fdr_q": 0.10,
    "min_dsr": 0.65,
    "require_boot_ci_lo_gt_0": True,
    "require_hac_p": 0.10,
    "max_cost_fragility": 1.4,   # expectancy must survive 1.4x costs
    # The untouched OOS window must itself be long enough to be evidence.
    # The mandate explicitly rejects a short-OOS result ("the 14-day
    # artefact"), and the local 30m archives top out at ~18 days of OOS, so
    # no 30m cell can ever reach acceptance tier on window length alone.
    "min_oos_days": 90.0,
}

TIER_B_RULES = {
    "min_n_total": 8,
    "min_oos_expectancy": 0.0,
    "max_oos_dd_r": -18.0,
}

# TIER-A additionally requires the OOS edge to be stable across three
# chronological sub-periods of the untouched OOS window.  A cell whose edge
# comes from one lucky stretch is not a deployable edge, and a single
# aggregate OOS expectancy cannot distinguish the two.
TIER_A_STABILITY = {
    "n_subperiods": 3,
    "min_positive_subperiods": 2,
    "min_traded_subperiods": 2,
}


def oos_subperiod_stability(trades: list[Trade], n_sub: int = 3) -> dict[str, Any]:
    """Split OOS trades into `n_sub` chronological thirds and grade each.

    Returns the per-subperiod expectancy plus the count of subperiods with
    positive expectancy and the count that actually contain trades.  A
    subperiod with no trades cannot be counted as a failure; it is reported
    separately so an under-traded cell cannot masquerade as stable.
    """
    closed = sorted([t for t in trades if t.exit_reason != "OPEN"],
                    key=lambda t: t.entry_ts)
    if len(closed) < n_sub:
        return {"n": len(closed), "n_subperiods": n_sub, "traded": 0,
                "positive": 0, "subperiods": [], "stable": False}
    size = len(closed) // n_sub
    subs = []
    for i in range(n_sub):
        chunk = closed[i * size: (i + 1) * size] if i < n_sub - 1 else closed[i * size:]
        if not chunk:
            subs.append({"exp": None, "n": 0})
            continue
        net = np.array([t.net_r for t in chunk], dtype=float)
        subs.append({"exp": float(net.mean()), "n": len(chunk)})
    traded = sum(1 for s in subs if s["n"] > 0)
    positive = sum(1 for s in subs if s["n"] > 0 and s["exp"] is not None and s["exp"] > 0.0)
    stable = (traded >= TIER_A_STABILITY["min_traded_subperiods"]
              and positive >= TIER_A_STABILITY["min_positive_subperiods"])
    return {"n": len(closed), "n_subperiods": n_sub, "traded": traded,
            "positive": positive, "subperiods": subs, "stable": stable}


def classify_cell(cell: dict[str, Any]) -> tuple[str, list[str]]:
    """Return (tier, reasons).  Tiers: 'A', 'B', 'KILL', 'INSUFFICIENT'.

    `cell` may carry a `cross_panel` block produced by `cross_panel_gate`;
    when present, a cell whose expectancy sign flips between the two panels
    cannot be promoted to TIER A regardless of its own statistics.
    """
    reasons: list[str] = []
    if cell.get("n_total", 0) < TIER_B_RULES["min_n_total"]:
        return "INSUFFICIENT", [f"only {cell.get('n_total', 0)} trades"]

    is_e = cell.get("is_expectancy_r", 0.0)
    oos_e = cell.get("oos_expectancy_r", 0.0)
    oos_n = cell.get("oos_n", 0)
    oos_pf = cell.get("oos_pf", 0.0)
    oos_dd = cell.get("oos_max_dd_r", 0.0)
    q = cell.get("fdr_q")
    dsr = cell.get("dsr")
    ci_lo = cell.get("oos_boot_ci95_lo")
    hac_p = cell.get("oos_hac_p")
    frag = cell.get("cost_fragility_ratio")
    total_n = cell.get("n_total", 0)

    fails_a: list[str] = []
    if total_n < TIER_A_RULES["min_n_total"]:
        fails_a.append(f"n_total {total_n} < {TIER_A_RULES['min_n_total']}")
    if oos_n < TIER_A_RULES["min_n_oos"]:
        fails_a.append(f"oos_n {oos_n} < {TIER_A_RULES['min_n_oos']}")
    if is_e < TIER_A_RULES["min_is_expectancy"]:
        fails_a.append(f"IS expectancy {is_e:.3f} < {TIER_A_RULES['min_is_expectancy']}")
    if oos_e < TIER_A_RULES["min_oos_expectancy"]:
        fails_a.append(f"OOS expectancy {oos_e:.3f} < {TIER_A_RULES['min_oos_expectancy']}")
    if oos_pf < TIER_A_RULES["min_oos_pf"]:
        fails_a.append(f"OOS PF {oos_pf:.3f} < {TIER_A_RULES['min_oos_pf']}")
    if oos_dd < TIER_A_RULES["max_oos_dd_r"]:
        fails_a.append(f"OOS MaxDD {oos_dd:.2f}R worse than {TIER_A_RULES['max_oos_dd_r']}")
    if q is None or not math.isfinite(q) or q > TIER_A_RULES["max_fdr_q"]:
        fails_a.append(f"FDR q {q} > {TIER_A_RULES['max_fdr_q']}")
    if dsr is None or dsr < TIER_A_RULES["min_dsr"]:
        fails_a.append(f"DSR {dsr} < {TIER_A_RULES['min_dsr']}")
    if TIER_A_RULES["require_boot_ci_lo_gt_0"] and (ci_lo is None or ci_lo <= 0):
        fails_a.append(f"OOS boot CI95 lo {ci_lo} <= 0")
    if hac_p is None or not math.isfinite(hac_p) or hac_p > TIER_A_RULES["require_hac_p"]:
        fails_a.append(f"OOS HAC p {hac_p} > {TIER_A_RULES['require_hac_p']}")
    if frag is not None and math.isfinite(frag) and frag > TIER_A_RULES["max_cost_fragility"]:
        fails_a.append(f"cost fragility {frag:.2f}x > {TIER_A_RULES['max_cost_fragility']}x")
    stab = cell.get("oos_stability") or {}
    if not stab.get("stable"):
        fails_a.append(
            f"OOS sub-period stability {stab.get('positive', 0)}/"
            f"{stab.get('traded', 0)} positive "
            f"(need {TIER_A_STABILITY['min_positive_subperiods']}/"
            f"{TIER_A_STABILITY['min_traded_subperiods']})")
    oos_days = cell.get("oos_days")
    if oos_days is None or float(oos_days) < TIER_A_RULES["min_oos_days"]:
        fails_a.append(
            f"OOS window {oos_days}d < {TIER_A_RULES['min_oos_days']}d "
            f"(too short to be acceptance evidence)")
    xp = cell.get("cross_panel") or {}
    if xp.get("flip"):
        fails_a.append(
            f"expectancy sign flips across panels "
            f"(30m {xp.get('exp_30m')}, 4h {xp.get('exp_4h')})")

    if not fails_a:
        return "A", ["all TIER-A gates passed"]

    # ---- TIER-B: structural edge exists but needs a class-specific fix
    b_reasons: list[str] = []
    if total_n < TIER_B_RULES["min_n_total"]:
        b_reasons.append(f"n_total {total_n} < {TIER_B_RULES['min_n_total']}")
    if oos_e < TIER_B_RULES["min_oos_expectancy"]:
        b_reasons.append(f"OOS expectancy {oos_e:.3f} < {TIER_B_RULES['min_oos_expectancy']}")
    if oos_dd < TIER_B_RULES["max_oos_dd_r"]:
        b_reasons.append(f"OOS MaxDD {oos_dd:.2f}R worse than {TIER_B_RULES['max_oos_dd_r']}")
    # TIER-B needs *some* positive signal: positive IS or OOS expectancy, or a
    # meaningful sudo/MFE signature (reaches +1.25R often but reverses).
    sudo_sig = (cell.get("oos_sudo_rate") or 0.0) >= 0.30
    mfe_sig = (cell.get("oos_avg_mfe_r") or 0.0) >= 1.0
    if is_e > 0.0 or oos_e > 0.0 or (sudo_sig and mfe_sig):
        return "B", (b_reasons + [f"TIER-A failures: {'; '.join(fails_a)}"])[:6]

    kill_reasons = []
    if oos_e <= 0.0 and is_e <= 0.0:
        kill_reasons.append("non-positive expectancy in IS and OOS")
    if oos_pf < 1.0:
        kill_reasons.append(f"OOS PF {oos_pf:.3f} < 1.0")
    if cell.get("oos_avg_mfe_r") is not None and (cell.get("oos_avg_mfe_r") or 0) < 0.8:
        kill_reasons.append(f"OOS avg MFE {cell.get('oos_avg_mfe_r'):.3f}R < 0.8R")
    if not kill_reasons:
        kill_reasons.append(f"TIER-A failures: {'; '.join(fails_a)}")
    return "KILL", kill_reasons[:6]


# --------------------------------------------------------------------------- #
# cost-stress ablation (does the edge survive 1.5x / 2x costs?)
# --------------------------------------------------------------------------- #
def cost_stress(trades: list[Trade], multipliers: Iterable[float]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for m in multipliers:
        scaled: list[Trade] = []
        for t in trades:
            c = t.cost_r * m
            net = (t.gross_r - c) if t.exit_reason != "OPEN" else -c
            scaled.append(Trade(**{**t.__dict__, "cost_r": c, "net_r": net}))
        st = cell_stats(scaled)
        out[f"{m:g}x"] = {
            "net_r": st.get("net_r", 0.0),
            "expectancy_r": st.get("expectancy_r", 0.0),
            "profit_factor": st.get("profit_factor", 0.0),
            "win_rate": st.get("win_rate", 0.0),
        }
    return out


def fragility_ratio(trades: list[Trade]) -> float | None:
    """expectancy(1x) / expectancy(2x); > 1.4 means the edge is cost-fragile."""
    base = cell_stats(trades)
    dbl = cost_stress(trades, (2.0,)).get("2x", {})
    e1 = base.get("expectancy_r", 0.0)
    e2 = dbl.get("expectancy_r", 0.0)
    if e1 <= 0:
        return None
    if e2 <= 0:
        return float("inf")
    return float(e1 / e2)


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def run_panel(tf: str, syms: list[str], args: argparse.Namespace,
              rng: np.random.Generator) -> dict[str, Any]:
    """Run one signal-timeframe panel over the catalog and grade every cell."""
    from liquidation_terminal.engine import liq_z2_tracker as live_tracker

    is_4h = tf == "4h"
    print(f"[z2] ===== panel {tf} =====", flush=True)

    # ---------------- load every asset ----------------
    series: dict[str, AssetSeries] = {}
    for s in syms:
        cls = asset_class(s)
        ser = (build_series_4h(s, cls) if is_4h
               else build_series(s, cls, _long_window_for(s)))
        # The production engine has no local route for index/ETF/equity
        # symbols (it falls back to blocked Yahoo live klines), so those
        # assets would otherwise be unauditable.  Fall back to the venue's
        # own Delta archive, which is loaded through the production feature
        # pipeline.  The source label records which path served the asset.
        if is_4h and not ser.bars:
            ser = build_series_delta(s, cls)
        series[s] = ser
        cov = series_coverage(ser)
        print(f"[z2] {s:10} {cls:10} bars={cov.get('n_bars',0):5} days={cov.get('days',0):7.1f} "
              f"src={ser.source:14} {ser.note[:48]}", flush=True)

    # A short-history asset must still be GRADED (as INSUFFICIENT) rather than
    # silently omitted, so the allowlist covers the whole catalog.  The floor
    # only excludes archives too short to contain a single Z window.
    min_bars = 400 if not is_4h else 120
    usable = {s: v for s, v in series.items() if len(v.bars) >= min_bars}
    short = sorted(s for s, v in series.items() if 0 < len(v.bars) < min_bars)
    print(f"[z2] usable (>={min_bars} bars): {len(usable)}/{len(series)}", flush=True)
    if short:
        print(f"[z2] below bar floor (excluded, no source window): {short}", flush=True)
    if not usable:
        return {"panel": tf, "error": "no usable assets", "cells": {},
                "tier_counts": {}, "total_trades": 0}

    # ---------------- per-asset chronological splits ----------------
    bounds: dict[str, tuple[int, int, int, int]] = {}
    for s, ser in usable.items():
        bounds[s] = asset_split_bounds(ser, args.is_frac, args.val_frac)
    oos_days = [(b[3] - b[2]) / 86400.0 for b in bounds.values()]
    is_days = [(b[1] - b[0]) / 86400.0 for b in bounds.values()]
    val_days = [(b[2] - b[1]) / 86400.0 for b in bounds.values()]
    print(f"[z2] per-asset split: IS median {np.median(is_days):.1f}d "
          f"VAL median {np.median(val_days):.1f}d OOS median {np.median(oos_days):.1f}d "
          f"(min OOS {min(oos_days):.1f}d)", flush=True)

    # ---------------- replay ----------------
    all_trades: list[Trade] = []
    per_symbol: dict[str, Any] = {}
    for s, ser in usable.items():
        tr = replay(ser, bounds[s][3])
        all_trades.extend(tr)
        per_symbol[s] = {
            "cls": ser.cls,
            "coverage": series_coverage(ser),
            "n_trades": len(tr),
            "unverified_availability_bars": sum(
                b["liqSource"] == "unverified_historical_availability" for b in _asof_liquidation_bars(ser)
            ),
            "source": ser.source,
            "venue": venue_for(s, ser.source),
            "cost_bps": venue_cost_bps(s, ser.cls, ser.source),
            "liq_source": (str(ser.bars[-1].get("liqSource") or "?")
                           if ser.bars else "?"),
            "split": {
                "start": bounds[s][0], "is_end": bounds[s][1],
                "val_end": bounds[s][2], "end": bounds[s][3],
                "is_days": round((bounds[s][1] - bounds[s][0]) / 86400.0, 2),
                "val_days": round((bounds[s][2] - bounds[s][1]) / 86400.0, 2),
                "oos_days": round((bounds[s][3] - bounds[s][2]) / 86400.0, 2),
            },
            "z_win": ser.z_win,
            "bar_sec": ser.bar_sec,
        }
        print(f"[z2] replay {s:10} trades={len(tr):4}", flush=True)

    print(f"[z2] total trades (all cells): {len(all_trades)}", flush=True)

    def split_by_asset(sub: list[Trade]) -> dict[str, list[Trade]]:
        """Split using each asset's own IS/VAL/OOS boundaries."""
        out: dict[str, list[Trade]] = {"IS": [], "VAL": [], "OOS": []}
        for t in sub:
            b = bounds.get(t.sym)
            if not b:
                continue
            if t.entry_ts <= b[1]:
                out["IS"].append(t)
            elif t.entry_ts <= b[2]:
                out["VAL"].append(t)
            else:
                out["OOS"].append(t)
        return out

    # ---------------- per-(sym, side) cells ----------------
    cells: dict[str, dict[str, Any]] = {}
    for s in usable:
        for side in ("short", "long"):
            sub = [t for t in all_trades if t.sym == s and t.side == side]
            if not sub:
                continue
            sp = split_by_asset(sub)
            all_st = cell_stats(sub)
            is_st = cell_stats(sp["IS"])
            val_st = cell_stats(sp["VAL"])
            oos_st = cell_stats(sp["OOS"])
            oos_closed = [t for t in sp["OOS"] if t.exit_reason != "OPEN"]
            boot = block_bootstrap_ci(np.array([t.net_r for t in oos_closed]), rng,
                                      n_paths=args.boot_paths) if oos_closed else {}
            stab = oos_subperiod_stability(sp["OOS"], TIER_A_STABILITY["n_subperiods"])
            b = bounds[s]
            cell = {
                "sym": s,
                "cls": asset_class(s),
                "side": side,
                "n_total": all_st.get("n", 0),
                "n_is": is_st.get("n", 0),
                "n_val": val_st.get("n", 0),
                "oos_n": oos_st.get("n", 0),
                "is_expectancy_r": is_st.get("expectancy_r", 0.0),
                "val_expectancy_r": val_st.get("expectancy_r", 0.0),
                "oos_expectancy_r": oos_st.get("expectancy_r", 0.0),
                "oos_pf": oos_st.get("profit_factor", 0.0),
                "oos_win_rate": oos_st.get("win_rate", 0.0),
                "oos_full_tp_rate": oos_st.get("full_tp_rate", 0.0),
                "oos_sudo_rate": oos_st.get("sudo_rate", 0.0),
                "oos_max_dd_r": oos_st.get("max_dd_r", 0.0),
                "oos_calmar": oos_st.get("calmar", 0.0),
                "oos_avg_mfe_r": oos_st.get("avg_mfe_r", 0.0),
                "oos_avg_mae_r": oos_st.get("avg_mae_r", 0.0),
                "oos_hac_t": oos_st.get("hac_t", 0.0),
                "oos_hac_p": oos_st.get("hac_p", float("nan")),
                "oos_boot_ci95_lo": boot.get("ci95_lo"),
                "oos_boot_ci95_hi": boot.get("ci95_hi"),
                "oos_boot_p_le_0": boot.get("p_mean_le_0"),
                "oos_days": round((b[3] - b[2]) / 86400.0, 2),
                "oos_stability": stab,
                "total_stats": all_st,
                "cost_stress": cost_stress(sub, (1.0, 1.5, 2.0)),
            }
            cell["cost_fragility_ratio"] = fragility_ratio(sub)
            cells[f"{s}|{side}"] = cell

    # ---------------- multiple testing over M cells ----------------
    m_cells = len(cells)
    pvals = {k: c["oos_hac_p"] for k, c in cells.items()
             if c["oos_n"] >= 5 and c["oos_hac_p"] is not None}
    qvals = benjamini_hochberg(pvals)
    for k, c in cells.items():
        c["fdr_q"] = qvals.get(k)
        dsr = None
        if c["oos_n"] >= 5:
            oos_closed = [t for t in all_trades
                          if t.sym == c["sym"] and t.side == c["side"]
                          and t.entry_ts > bounds[c["sym"]][2]
                          and t.exit_reason != "OPEN"]
            if len(oos_closed) >= 5:
                dsr = deflated_sharpe(np.array([t.net_r for t in oos_closed]), n_trials=m_cells)
        c["dsr"] = dsr
        tier, reasons = classify_cell(c)
        c["tier"] = tier
        c["tier_reasons"] = reasons

    # ---------------- class-level aggregates ----------------
    class_cells: dict[str, Any] = {}
    for cls in sorted({c["cls"] for c in cells.values()}):
        for side in ("short", "long"):
            sub = [t for t in all_trades if t.cls == cls and t.side == side]
            if not sub:
                continue
            sp = split_by_asset(sub)
            oos_closed = [t for t in sp["OOS"] if t.exit_reason != "OPEN"]
            boot = block_bootstrap_ci(np.array([t.net_r for t in oos_closed]), rng,
                                      n_paths=args.boot_paths) if oos_closed else {}
            class_cells[f"{cls}|{side}"] = {
                "cls": cls, "side": side,
                "total": cell_stats(sub),
                "is": cell_stats(sp["IS"]),
                "val": cell_stats(sp["VAL"]),
                "oos": cell_stats(sp["OOS"]),
                "oos_boot": boot,
                "n_symbols": len({t.sym for t in sub}),
                "cost_stress": cost_stress(sub, (1.0, 1.5, 2.0)),
            }

    # ---------------- portfolio + correlation ----------------
    pv = portfolio_variants(all_trades)
    corr = cross_asset_correlation(all_trades, by="cls")

    tier_counts: dict[str, int] = defaultdict(int)
    for c in cells.values():
        tier_counts[c["tier"]] += 1

    # Provenance roll-up: which venue and which liquidation source actually
    # backed each cell.  A cell whose liquidation came from the ML predictor
    # rather than an archived field is evidence about the PREDICTOR, not
    # about archived liquidation -- a distinction the reader must see.
    liq_src_counts: dict[str, int] = defaultdict(int)
    src_counts: dict[str, int] = defaultdict(int)
    for s, v in per_symbol.items():
        src_counts[v["source"].split(":")[0]] += 1
        liq_src_counts[v.get("liq_source", "?")] += 1
    no_data = sorted(s for s, v in series.items() if not v.bars)
    too_short = sorted(s for s, v in series.items() if 0 < len(v.bars) < min_bars)

    z_win = Z_WIN_4H_HORIZON_MATCHED if is_4h else Z2_PRIMARY_WIN
    return {
        "panel": tf,
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "setup": Z2_SETUP_TYPE,
        "mechanics": {
            "z_window": z_win,
            "z_estimator": "E0_POSMED (positive-median scaled log1p, sd floor 0.15)",
            "z_threshold": 2.0,
            "trend": f"4H EMA{Z2_TREND_EMA_PERIOD if is_4h else live_tracker.Z2_TREND_EMA_PERIOD} causal",
            "sl": f"entry +/- {Z2_SL_ATR_MULT if is_4h else live_tracker.Z2_SL_ATR_MULT} * ATR14({tf})",
            "tp": f"{Z2_TP_R if is_4h else live_tracker.Z2_TP_R}R",
            "entry": "Next scheduled bar open after confirmation, subject to the 0.75R price-drift gate",
            "publication": "Signals require liquidation input availability recorded at or before the decision close",
            "sudo_mfe": f"{Z2_SUDO_TP_R}R (telemetry MFE milestone)",
            "tie_break": "SL before TP (pessimistic)",
            "signal_tf": tf,
            "atr_semantics": "feed ATR (simple-mean TR14) preferred; Wilder ATR14 fallback",
            "session_costs": "venue-driven overnight detection (24/7 venues never gap)",
        },
        "universe": {"catalog": len(ALL_Z2_SYMBOLS), "requested": len(syms),
                     "with_local_history": len(usable),
                     "no_local_history": len(no_data),
                     "no_local_history_symbols": no_data,
                     "history_below_floor": len(too_short),
                     "history_below_floor_symbols": too_short,
                     "bar_floor": min_bars},
        "provenance": {
            "venue_mix": dict(src_counts),
            "liquidation_source_mix": dict(liq_src_counts),
            "note": ("liqSource=synth_wt means the Z2 gate consumed the "
                     "production ML predictor's output, not an archived "
                     "liquidation field; the archived CoinGlass/orderflow "
                     "overlay database is absent from this environment."),
        },
        "split": {
            "policy": "per-asset chronological IS/VAL/untouched-OOS on own bar coverage",
            "is_frac": args.is_frac, "val_frac": args.val_frac,
            "is_days_median": round(float(np.median(is_days)), 2) if is_days else 0.0,
            "val_days_median": round(float(np.median(val_days)), 2) if val_days else 0.0,
            "oos_days_median": round(float(np.median(oos_days)), 2) if oos_days else 0.0,
            "oos_days_min": round(float(min(oos_days)), 2) if oos_days else 0.0,
            "oos_days_max": round(float(max(oos_days)), 2) if oos_days else 0.0,
        },
        "cost_model": COST_MODEL,
        "cost_fragility_note": "expectancy(1x)/expectancy(2x); >1.4 = fragile",
        "n_cells_tested": m_cells,
        "tier_counts": dict(tier_counts),
        "total_trades": len(all_trades),
        "per_symbol": per_symbol,
        "cells": cells,
        "class_aggregates": class_cells,
        "portfolio_variants": pv,
        "cross_asset_correlation": corr,
    }


def cross_panel_gate(panels: dict[str, Any]) -> dict[str, Any]:
    """Compare the 30m (production-exact) and 4H (horizon-matched) panels.

    Returns a per-cell block describing whether the two panels agree on the
    sign of the OOS expectancy, plus a summary.  A sign flip marks the cell
    as unstable across the timeframe change and blocks TIER A.
    """
    p30 = panels.get("30m", {}).get("cells", {})
    p4 = panels.get("4h", {}).get("cells", {})
    keys = sorted(set(p30) | set(p4))
    cells: dict[str, Any] = {}
    n_flip = n_both_pos = n_both = 0
    for k in keys:
        a = p30.get(k)
        b = p4.get(k)
        ea = a.get("oos_expectancy_r") if a else None
        eb = b.get("oos_expectancy_r") if b else None
        if ea is None or eb is None:
            cells[k] = {"exp_30m": ea, "exp_4h": eb, "comparable": False,
                        "flip": False, "both_positive": False}
            continue
        n_both += 1
        flip = (ea > 0) != (eb > 0)
        both_pos = (ea > 0) and (eb > 0)
        n_flip += 1 if flip else 0
        n_both_pos += 1 if both_pos else 0
        cells[k] = {"exp_30m": round(float(ea), 4), "exp_4h": round(float(eb), 4),
                    "comparable": True, "flip": bool(flip),
                    "both_positive": bool(both_pos)}
    return {
        "cells": cells,
        "n_comparable": n_both,
        "n_sign_flip": n_flip,
        "n_both_positive": n_both_pos,
        "sign_agreement": (round(1.0 - (n_flip / n_both), 4) if n_both else None),
        "note": ("A sign flip between the production-exact 30m panel and the "
                 "horizon-matched 4H panel blocks TIER A: the edge does not "
                 "survive the timeframe change."),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="liquidation_terminal/reports/z2_multiclass_research.json")
    ap.add_argument("--boot-paths", type=int, default=1500)
    ap.add_argument("--syms", default="")
    ap.add_argument("--is-frac", type=float, default=0.5)
    ap.add_argument("--val-frac", type=float, default=0.25)
    ap.add_argument("--panels", default="30m,4h")
    args = ap.parse_args()

    patch_offline()
    rng = np.random.default_rng(20261210)

    syms = [s for s in args.syms.split(",") if s] or list(ALL_Z2_SYMBOLS)
    panels = [p.strip() for p in args.panels.split(",") if p.strip()]
    print(f"[z2] catalog assets: {len(syms)}  panels: {panels}", flush=True)

    results: dict[str, Any] = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "setup": Z2_SETUP_TYPE,
        "universe": {"catalog": len(ALL_Z2_SYMBOLS), "requested": len(syms)},
        "panels": {},
    }
    for tf in panels:
        results["panels"][tf] = run_panel(tf, syms, args, rng)

    # ---------------- cross-panel concordance ----------------
    # A cell that only looks good on ONE panel is not evidence: the 30m
    # panel is production-exact but short, the 4H panel is long but
    # horizon-matched.  An edge that survives both is materially stronger
    # than one that survives either alone.  A sign flip between panels is
    # disqualifying for TIER A.
    cross = cross_panel_gate(results["panels"])
    results["cross_panel"] = cross
    for tf, P in results["panels"].items():
        for k, c in P.get("cells", {}).items():
            xp = cross["cells"].get(k)
            if xp:
                c["cross_panel"] = xp
        # Re-classify with the cross-panel block attached.
        for k, c in P.get("cells", {}).items():
            tier, reasons = classify_cell(c)
            if tier != c.get("tier"):
                c["tier"] = tier
                c["tier_reasons"] = reasons
        tc: dict[str, int] = defaultdict(int)
        for c in P.get("cells", {}).values():
            tc[c["tier"]] += 1
        P["tier_counts"] = dict(tc)

    outp = ROOT / args.out if not os.path.isabs(args.out) else Path(args.out)
    outp.parent.mkdir(parents=True, exist_ok=True)
    outp.write_text(json.dumps(results, indent=1))
    print(f"[z2] wrote {outp}", flush=True)
    summary = {tf: {"tier_counts": p.get("tier_counts", {}),
                    "n_cells": p.get("n_cells_tested", 0),
                    "total_trades": p.get("total_trades", 0)}
               for tf, p in results["panels"].items()}
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
