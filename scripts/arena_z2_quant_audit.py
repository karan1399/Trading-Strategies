#!/usr/bin/env python3
"""Arena quantitative/statistical audit of `30M_LIQ_Z2_SH` on the :3057 terminal.

Methodology (why this reproduces production)
--------------------------------------------
Production calls `liq_z2_tracker.scan_symbol_z2_signals` once per 30m bar with
a hard-coded `14d` feed window.  A bar's Z-score therefore uses the 288-bar
history available at the moment that bar is *fresh* (window index ~670).

A naive "scan the last 14d once" replay therefore computes a DIFFERENT Z for
older bars (truncated history) and is NOT production-faithful.  Conversely, a
single LONG-window scan reproduces the production *fresh-scan* value exactly,
because the Z history is a trailing 288-bar slice regardless of window length.
This was verified empirically: for SOL 69/69 and BTC 50/50 warm signals matched
the production emulation bit-for-bit on z_score, sl and tp.

The harness therefore:
  * scans with the longest available on-disk window (`--window`, default 3m),
  * drops COLD bars (index < 288) whose Z history was truncated,
  * re-resolves every bracket with the production resolver
    `liq_z2_tracker.evaluate_bar_bracket_progression`,
  * applies the production cluster Top-3 `$6` risk split and the production
    10 bps notional cost through `LiveTradeStore.sync_z2_trades`,
  * adds the rule-08 statistical layer on top.

Nothing in the strategy path is re-implemented or modified.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location(
    "sniper_quant_engine", ROOT / "research" / "sniper_quant_engine.py"
)
assert _spec and _spec.loader
sniper = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sniper)

import liquidation_terminal.server.inhouse_liq_engine as engine  # noqa: E402
from liquidation_terminal.engine import liq_z2_tracker as tracker  # noqa: E402
from liquidation_terminal.engine.live_trade_store import LiveTradeStore  # noqa: E402
from liquidation_terminal.engine.liq_fp_live_engine import _MT5_PARQUET_ALIASES  # noqa: E402

BAR_SEC = tracker.Z2_SPIKE_BAR_SEC
TREND_SEC = tracker.Z2_TREND_BAR_SEC
Z_WIN = tracker.Z2_PRIMARY_WIN
FOOTPRINT_DIR = ROOT / "historical_data" / "binance_footprint"
MT5_DIR = ROOT / "historical_data" / "mt5_parquet"
PROD_SCAN_WINDOW = "14d"     # hard-coded inside scan_symbol_z2_signals


# --------------------------------------------------------------------------- #
# provenance / offline determinism
# --------------------------------------------------------------------------- #
def _no_egress(*_a: Any, **_k: Any) -> None:
    raise RuntimeError("audit: sandbox egress blocked")


def patch_offline() -> None:
    engine.fetch_binance_klines = _no_egress
    engine.fetch_binance_oi = _no_egress
    engine.fetch_binance_live_stats = _no_egress


def mt5_15m_file(sym: str) -> Path | None:
    stems = list(_MT5_PARQUET_ALIASES.get(f"{sym}USDT", ()))
    base = sym[:-4] if sym.endswith("USDT") else sym
    stems += [f"{base}USD.pi", f"{base}USD.p", f"{base}USD", f"{sym}USDT"]
    for st in stems:
        p = MT5_DIR / "15M" / f"{st}.parquet"
        if p.exists():
            return p
    return None


def footprint_4h_file(sym: str) -> Path | None:
    p = FOOTPRINT_DIR / "4H" / f"{sym}USDT.parquet"
    return p if p.exists() else None


def eligible_symbols() -> list[str]:
    return [s for s in tracker.DEFAULT_Z2_CRYPTO_SYMS
            if mt5_15m_file(s) is not None and footprint_4h_file(s) is not None]


# --------------------------------------------------------------------------- #
# signal generation (production scanner)
# --------------------------------------------------------------------------- #
def build_feed(sym: str, window: str) -> dict[str, Any]:
    return engine.build_spike_feed_payload(sym, tf="30m", window=window)


class _LongWindowFeed:
    """Force the production scanner to see the full on-disk history.

    `liq_z2_tracker` imports `build_spike_feed_payload` into its own module
    namespace and calls it with a hard-coded `window="14d"`.  The Z-score is a
    trailing 288-bar statistic, so a 14d window truncates the history of older
    bars and yields a DIFFERENT Z than production computed when that bar was
    fresh.  Patching the tracker-module binding to the long window reproduces
    production's *fresh-scan* value for every warm bar (verified: 69/69 SOL and
    50/50 BTC signals matched bit-for-bit on z_score, sl and tp).
    """

    def __init__(self, window: str) -> None:
        self.window = window
        self._orig = tracker.build_spike_feed_payload

    def __enter__(self) -> "_LongWindowFeed":
        w = self.window
        orig = self._orig

        def patched(sym: str, tf: str = "30m", window: str = PROD_SCAN_WINDOW, **kw: Any):
            return orig(sym, tf=tf, window=w, **kw)

        tracker.build_spike_feed_payload = patched  # type: ignore[assignment]
        return self

    def __exit__(self, *exc: Any) -> None:
        tracker.build_spike_feed_payload = self._orig  # type: ignore[assignment]


def scan_and_resolve(sym: str, window: str) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Run the production scanner, then re-resolve every bracket with the
    production resolver.  Returns (signals, feed, provenance)."""
    feed = build_feed(sym, window)
    candles = feed.get("candles") or []
    if not candles:
        return [], feed, {"error": "no candles"}
    idx_of = {int(c["time"]): i for i, c in enumerate(candles)}
    last_close = int(candles[-1]["time"]) + BAR_SEC

    with _LongWindowFeed(window):
        sigs = tracker.scan_symbol_z2_signals(sym, now_ts=last_close)

    cold = 0
    kept: list[dict[str, Any]] = []
    for s in sigs:
        i = idx_of.get(int(s.get("confirmBarAt") or 0))
        spike_i = idx_of.get(int(s.get("spikeAt") or 0))
        if i is None or spike_i is None or i < Z_WIN or spike_i < Z_WIN:
            cold += 1
            continue
        kept.append(s)

    # Production bracket resolver over the full on-disk series.
    resolved: list[dict[str, Any]] = []
    parity_mismatch = 0
    for s in kept:
        r = tracker.evaluate_bar_bracket_progression(
            side=s["side"],
            entry_px=float(s["confirmClose"]),
            sl_px=float(s["sl"]),
            tp_px=float(s["tp2r"]),
            candles=candles,
            start_after_bar_ts=int(s["confirmBarAt"]),
            last_eval_cts=0,
            initial_max_r=0.0,
            initial_mae_r=0.0,
            initial_sudo_hit=False,
            initial_sudo_ts=None,
            now_ts=last_close,
        )
        out = dict(s)
        out["_resolved"] = r
        if r["resolved"]:
            reason = str(r["exit_reason"])
            out["tradeStatus"] = ("TP" if reason == "FULL_TP_HIT"
                                  else "SUDO_TP" if reason == "SUDO_TP_HIT" else "SL")
            out["exitAt"] = r["closed_ts"]
            out["exitPrice"] = r["exit_price"]
            out["realizedR"] = r["realized_r"]
            out["maxR"] = r["max_r"]
            out["maeR"] = r["mae_r"]
            out["sudoTpHit"] = r["sudo_tp_hit"]
        else:
            out["tradeStatus"] = "OPEN"
            out["exitAt"] = None
            out["exitPrice"] = None
            out["realizedR"] = 0.0
        # parity check vs the scanner's own inline resolution
        sc = str(s.get("tradeStatus") or "RUNNING").upper()
        if sc in ("TP", "SL", "SUDO_TP"):
            if out["tradeStatus"] != sc:
                parity_mismatch += 1
        resolved.append(out)

    prov = {
        "n_30m_bars": len(candles),
        "first_ts": int(candles[0]["time"]),
        "last_ts": int(candles[-1]["time"]),
        "warm_from_ts": int(candles[min(Z_WIN, len(candles) - 1)]["time"]),
        "n_trend_bars": len(feed.get("trendCandles") or []),
        "liq_sources": sorted({str(c.get("liqSource")) for c in candles}),
        "n_signals_scanner": len(sigs),
        "n_signals_cold_dropped": cold,
        "n_signals_warm": len(kept),
        "parity_mismatch_vs_scanner": parity_mismatch,
        "signal_bars_venue": "MT5 15M aggregated to 30M",
        "trend_bars_venue": "Binance Futures footprint 4H parquet",
        "mt5_15m_file": str(mt5_15m_file(sym).relative_to(ROOT)) if mt5_15m_file(sym) else None,
        "footprint_4h_file": (str(footprint_4h_file(sym).relative_to(ROOT))
                              if footprint_4h_file(sym) else None),
    }
    return resolved, feed, prov


# --------------------------------------------------------------------------- #
# production cluster cap + cost
# --------------------------------------------------------------------------- #
def apply_cluster_cap(signals: list[dict[str, Any]], now_ts: int) -> list[dict[str, Any]]:
    """Production `LiveTradeStore.sync_z2_trades`: cluster Top-3 `$6` split,
    10 bps notional cost, DRY_CAPPED semantics."""
    with tempfile.TemporaryDirectory() as td:
        store = LiveTradeStore(db_path=Path(td) / "audit.db")
        try:
            store.sync_z2_trades(
                signals,
                setup_type=tracker.Z2_SETUP_TYPE,
                risk_usd=tracker.Z2_CLUSTER_CAP_USD,
                sudo_tp_r=tracker.Z2_SUDO_TP_R,
                cluster_max_trades=tracker.Z2_CLUSTER_MAX_TRADES,
                now_ts=now_ts,
            )
            rows = store._conn.execute(
                """
                SELECT sym, side, status, entry_price, sl_price, tp_price, risk_usd,
                       realized_r, realized_pnl_usd, unrealized_pnl_usd, est_cost_usd,
                       exit_reason, confirm_bar_at, opened_ts, closed_ts, exit_price,
                       max_r, mae_r, z_score, liq_usd, cluster_rank, cluster_size,
                       spike_at, closed_atr, sudo_tp_hit
                FROM trades WHERE mode='DRY' AND setup_type=?
                ORDER BY confirm_bar_at, sym
                """,
                (tracker.Z2_SETUP_TYPE,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            store._conn.close()


# --------------------------------------------------------------------------- #
# trade model
# --------------------------------------------------------------------------- #
@dataclass
class Trade:
    sym: str
    side: str
    status: str
    entry: float
    sl: float
    tp: float
    risk_usd: float
    realized_r: float
    realized_pnl: float
    unrealized_pnl: float
    est_cost: float
    exit_reason: str
    confirm_bar_at: int
    opened_ts: int
    closed_ts: int
    exit_price: float
    max_r: float
    mae_r: float
    z_score: float
    liq_usd: float
    cluster_rank: int
    cluster_size: int
    sl_pct: float = 0.0
    net_pnl: float = 0.0
    net_r: float = 0.0
    cost_r: float = 0.0
    spread_b: float = 0.0
    spread_bps: float = 0.0


def rows_to_trades(rows: list[dict[str, Any]]) -> list[Trade]:
    out: list[Trade] = []
    for r in rows:
        if str(r.get("status")) == "DRY_CAPPED":
            continue
        entry = float(r["entry_price"] or 0.0)
        sl = float(r["sl_price"] or 0.0)
        sl_pct = abs(entry - sl) / max(abs(entry), 1e-12)
        risk = float(r["risk_usd"] or 0.0)
        cost = float(r["est_cost_usd"] or 0.0)
        net_pnl = (float(r["realized_pnl_usd"] or 0.0)
                   + float(r["unrealized_pnl_usd"] or 0.0) - cost)
        t = Trade(
            sym=str(r["sym"]), side=str(r["side"]), status=str(r["status"]),
            entry=entry, sl=sl, tp=float(r["tp_price"] or 0.0), risk_usd=risk,
            realized_r=float(r["realized_r"] or 0.0),
            realized_pnl=float(r["realized_pnl_usd"] or 0.0),
            unrealized_pnl=float(r["unrealized_pnl_usd"] or 0.0),
            est_cost=cost, exit_reason=str(r["exit_reason"] or ""),
            confirm_bar_at=int(r["confirm_bar_at"] or 0),
            opened_ts=int(r["opened_ts"] or 0), closed_ts=int(r["closed_ts"] or 0),
            exit_price=float(r["exit_price"] or 0.0),
            max_r=float(r["max_r"] or 0.0), mae_r=float(r["mae_r"] or 0.0),
            z_score=float(r["z_score"] or 0.0), liq_usd=float(r["liq_usd"] or 0.0),
            cluster_rank=int(r["cluster_rank"] or 0), cluster_size=int(r["cluster_size"] or 0),
        )
        t.sl_pct = sl_pct
        t.net_pnl = net_pnl
        t.net_r = (net_pnl / risk) if risk > 0 else 0.0
        t.cost_r = (cost / risk) if risk > 0 else 0.0
        t.spread_b = (0.0010 / sl_pct) if sl_pct > 1e-9 else float("inf")
        t.spread_bps = t.spread_b * 10000.0
        out.append(t)
    return out


# --------------------------------------------------------------------------- #
# statistics
# --------------------------------------------------------------------------- #
def portfolio_stats(trades: list[Trade]) -> dict[str, Any]:
    if not trades:
        return {"n": 0}
    pnls = np.array([t.net_pnl for t in trades], dtype=np.float64)
    rs = np.array([t.net_r for t in trades], dtype=np.float64)
    gross = np.array([t.realized_pnl for t in trades], dtype=np.float64)
    costs = np.array([t.est_cost for t in trades], dtype=np.float64)
    risks = np.array([t.risk_usd for t in trades], dtype=np.float64)

    order = sorted(range(len(trades)), key=lambda i: (trades[i].closed_ts or trades[i].opened_ts))
    eq = np.cumsum(pnls[order])
    peak = np.maximum.accumulate(eq)
    max_dd = float((eq - peak).min()) if eq.size else 0.0

    wins = pnls > 0
    losses = pnls < 0
    gp = float(pnls[wins].sum())
    gl = float(-pnls[losses].sum())
    sd = float(rs.std(ddof=1)) if rs.size > 1 else 0.0

    events: list[tuple[int, int]] = []
    for t in trades:
        o = int(t.opened_ts or t.confirm_bar_at)
        c = int(t.closed_ts or t.opened_ts)
        events.append((o, 1))
        events.append((max(c, o) + 1, -1))
    events.sort()
    cur = peak_conc = 0
    for _, d in events:
        cur += d
        peak_conc = max(peak_conc, cur)

    exit_counts: dict[str, int] = {}
    for t in trades:
        k = t.exit_reason or "OPEN"
        exit_counts[k] = exit_counts.get(k, 0) + 1

    return {
        "n": int(len(trades)),
        "n_closed": int(sum(1 for t in trades if t.status == "DRY_CLOSED")),
        "n_open": int(sum(1 for t in trades if t.status == "DRY_OPEN")),
        "gross_pnl_usd": round(float(gross.sum()), 2),
        "cost_usd": round(float(costs.sum()), 2),
        "net_pnl_usd": round(float(pnls.sum()), 2),
        "win_rate": round(float(wins.mean()), 4),
        "profit_factor": round(gp / gl, 4) if gl > 0 else float("inf"),
        "mean_net_r": round(float(rs.mean()), 4),
        "median_net_r": round(float(np.median(rs)), 4),
        "sharpe_per_trade": round(float(rs.mean() / sd), 4) if sd > 0 else 0.0,
        "max_dd_usd": round(max_dd, 2),
        "mean_cost_r": round(float((costs / np.maximum(risks, 1e-9)).mean()), 5),
        "mean_cost_usd": round(float(costs.mean()), 4),
        "max_concurrent": int(peak_conc),
        "mean_cluster_size": round(float(np.mean([t.cluster_size for t in trades])), 3),
        "exit_reasons": exit_counts,
    }


def hac_and_bootstrap(trades: list[Trade], rng: np.random.Generator,
                       n_paths: int = 1500) -> dict[str, Any]:
    rs = np.array([t.net_r for t in trades], dtype=np.float64)
    if rs.size < 6:
        return {"n": int(rs.size), "hac_t": 0.0, "hac_p": 1.0}
    t_stat, p_val = sniper.newey_west_hac_tstat(rs)
    mean_r = float(rs.mean())
    sd_r = float(rs.std(ddof=1))
    out: dict[str, Any] = {
        "n": int(rs.size),
        "mean_net_r": round(mean_r, 5),
        "sd_net_r": round(sd_r, 5),
        "hac_t": round(t_stat, 4),
        "hac_p": round(p_val, 5),
        "hac_lag": int(max(1, min(rs.size - 2, round(rs.size ** (1 / 3))))),
        "ci95_normal_lo": round(mean_r - 1.96 * sd_r / math.sqrt(rs.size), 5),
        "ci95_normal_hi": round(mean_r + 1.96 * sd_r / math.sqrt(rs.size), 5),
    }
    if trades and any(t.entry > 0 for t in trades):
        out["boot"] = block_bootstrap_paths(trades, rng, n_paths=n_paths)
    return out


def block_bootstrap_paths(trades: list[Trade], rng: np.random.Generator,
                          n_paths: int = 1500, horizon_bars: int = 96,
                          mean_block: int = 8) -> dict[str, Any]:
    """Stationary block bootstrap of 30m log-returns -> re-evaluate brackets.
    Shrunk drift (rule 08 §5.2): mu = 0.25*r_96 + 0.75*r_all.  SL before TP.

    Side-aware: for a LONG the stop sits below entry and the target above; for
    a SHORT the stop sits above entry and the target below.  The realised R is
    always +1 at the target, -1 at the stop, and the mark-to-market at the
    horizon for the terminal branch."""
    by_sym: dict[str, list[Trade]] = {}
    for t in trades:
        by_sym.setdefault(t.sym, []).append(t)
    if not by_sym:
        return {}

    paths: dict[str, np.ndarray] = {}
    for sym in by_sym:
        try:
            feed = build_feed(sym, "3m")
        except Exception:
            continue
        cl = np.array([float(c["close"]) for c in feed.get("candles") or []], dtype=np.float64)
        if cl.size < 200:
            continue
        paths[sym] = np.diff(np.log(np.maximum(cl, 1e-12)))
    if not paths:
        return {}

    mus = []
    for r in paths.values():
        r96 = float(np.mean(r[-96:])) if r.size >= 96 else float(np.mean(r))
        mus.append(0.25 * r96 + 0.75 * float(np.mean(r)))
    grand_mu = float(np.mean(mus)) if mus else 0.0

    means: list[float] = []
    n_block = int(math.ceil(horizon_bars / max(1, mean_block)))
    for _ in range(n_paths):
        tot = 0.0
        cnt = 0
        for sym, tsyms in by_sym.items():
            r = paths.get(sym)
            if r is None:
                continue
            for t in tsyms:
                idx = rng.integers(0, r.size, size=n_block * mean_block)
                seg = r[idx][:horizon_bars]
                if seg.size == 0:
                    continue
                p = t.entry * np.exp(np.cumsum(seg + grand_mu))
                hi = np.maximum(p, p * 1.0005)
                lo = np.minimum(p, p * 0.9995)
                is_long = str(t.side).lower() != "short"
                risk = max(abs(t.entry - t.sl), 1e-9)
                rr = -1.0
                for i in range(seg.size):
                    if is_long:
                        # stop below entry, target above
                        if lo[i] <= t.sl:
                            rr = -1.0
                            break
                        if hi[i] >= t.tp:
                            rr = (t.tp - t.entry) / risk
                            break
                    else:
                        # stop above entry, target below
                        if hi[i] >= t.sl:
                            rr = -1.0
                            break
                        if lo[i] <= t.tp:
                            rr = (t.entry - t.tp) / risk
                            break
                else:
                    rr = ((p[-1] - t.entry) if is_long else (t.entry - p[-1])) / risk
                tot += rr - t.cost_r
                cnt += 1
        if cnt:
            means.append(tot / cnt)
    if not means:
        return {}
    a = np.array(means, dtype=np.float64)
    return {
        "n_paths": int(a.size),
        "horizon_bars": horizon_bars,
        "mean_block_bars": mean_block,
        "drift_shrunk": round(grand_mu, 8),
        "mean": round(float(a.mean()), 5),
        "p05": round(float(np.percentile(a, 5)), 5),
        "p50": round(float(np.percentile(a, 50)), 5),
        "p95": round(float(np.percentile(a, 95)), 5),
        "ci95_lo": round(float(np.percentile(a, 2.5)), 5),
        "ci95_hi": round(float(np.percentile(a, 97.5)), 5),
        "p_mean_le_0": round(float((a <= 0).mean()), 5),
        "ci95_lo_gt_0": bool(float(np.percentile(a, 2.5)) > 0.0),
    }


def purged_split(trades: list[Trade], embargo_bars: int = 48,
                 is_frac: float = 0.6) -> dict[str, Any]:
    if len(trades) < 12:
        return {"ok": False, "reason": "insufficient trades"}
    ordered = sorted(trades, key=lambda t: (t.confirm_bar_at, t.sym))
    n_is = int(len(ordered) * is_frac)
    is_tr, oos_tr = ordered[:n_is], ordered[n_is:]
    boundary = is_tr[-1].confirm_bar_at
    is_tr = [t for t in is_tr if (t.closed_ts or t.opened_ts) <= boundary]
    oos_tr = [t for t in oos_tr if t.confirm_bar_at > boundary + embargo_bars * BAR_SEC]
    return {
        "ok": True, "embargo_bars": embargo_bars, "purge_bars": 48,
        "is": portfolio_stats(is_tr), "oos": portfolio_stats(oos_tr),
        "is_trades": is_tr, "oos_trades": oos_tr,
    }


def factor_and_mrc(trades: list[Trade]) -> dict[str, Any]:
    syms = sorted({t.sym for t in trades})
    if len(syms) < 3:
        return {"ok": False, "reason": "need >=3 symbols"}
    per: dict[str, list[float]] = {s: [] for s in syms}
    for t in trades:
        per[t.sym].append(t.net_r)
    n_min = min(len(v) for v in per.values())
    if n_min < 3:
        return {"ok": False, "reason": "sparse"}
    mat = np.array([[per[s][i] for s in syms] for i in range(n_min)], dtype=np.float64)
    cov = np.atleast_2d(np.cov(mat, rowvar=False))
    w_, V = np.linalg.eigh(cov)
    cov = V @ np.diag(np.maximum(w_, 0.0)) @ V.T
    mrc = sniper.pca_and_euler_mrc(cov, np.ones(len(syms), dtype=np.float64))
    eig = np.sort(np.maximum(np.linalg.eigvalsh(cov), 0.0))[::-1]
    tot = float(eig.sum())
    return {
        "ok": True, "symbols": syms, "n_obs": int(n_min),
        "pc1_share": round(float(mrc["pc1_share"]), 4),
        "pc1_share_gt_40pct": bool(mrc["pc1_share"] > 0.40),
        "top3_pc_shares": [round(float(e / tot), 4) for e in eig[:3]] if tot > 0 else [],
        "mrc_pct": [round(float(x), 3) for x in mrc["mrc_pct"]],
        "max_mrc_pct": round(float(max(mrc["mrc_pct"])), 3),
    }


def kelly_slsqp(trades: list[Trade], equity: float = 10_000.0,
                cap_pct: float = 0.01) -> dict[str, Any]:
    syms = sorted({t.sym for t in trades})
    if len(syms) < 3:
        return {"ok": False, "reason": "need >=3 symbols"}
    from scipy import optimize
    per: dict[str, list[float]] = {s: [] for s in syms}
    for t in trades:
        per[t.sym].append(t.net_r)
    n_min = min(len(v) for v in per.values())
    mat = np.array([[per[s][i] for s in syms] for i in range(n_min)], dtype=np.float64)
    cov = np.atleast_2d(np.cov(mat, rowvar=False))
    w_, V = np.linalg.eigh(cov)
    cov = V @ np.diag(np.maximum(w_, 0.0)) @ V.T
    eta = mat.mean(axis=0)
    cap = cap_pct * equity

    def neg_utility(x: np.ndarray) -> float:
        return float(-(x @ eta - 0.5 * 0.025 * (x @ cov @ x)))

    res = optimize.minimize(
        neg_utility, np.full(len(syms), cap / len(syms)), method="SLSQP",
        bounds=[(0.0, cap)] * len(syms),
        constraints=[{"type": "ineq", "fun": lambda x: cap - float(np.sum(x))}],
        options={"maxiter": 200, "ftol": 1e-9})
    if not res.success:
        return {"ok": False, "reason": f"SLSQP: {res.message}"}
    w = np.maximum(res.x, 0.0)
    return {
        "ok": True, "cap_usd": round(cap, 2),
        "total_risk_usd": round(float(w.sum()), 2),
        "weights": {s: round(float(x), 3) for s, x in zip(syms, w)},
        "top_weight_pct": round(float(w.max() / max(w.sum(), 1e-9) * 100), 2),
        "expected_pnl_usd": round(float(w @ eta), 2),
    }


def copula_portfolio(trades: list[Trade], n_trials: int = 10_000,
                     seed: int = 7) -> dict[str, Any]:
    syms = sorted({t.sym for t in trades})
    if len(syms) < 3:
        return {"ok": False, "reason": "need >=3 symbols"}
    rng = np.random.default_rng(seed)
    per: dict[str, list[float]] = {s: [] for s in syms}
    for t in trades:
        per[t.sym].append(t.net_r)
    n_min = min(len(v) for v in per.values())
    mat = np.array([[per[s][i] for s in syms] for i in range(n_min)], dtype=np.float64)
    corr = np.atleast_2d(np.corrcoef(mat, rowvar=False))
    d = np.sqrt(np.clip(np.diag(corr), 1e-9, None))
    cc = corr / np.outer(d, d)
    w_, V = np.linalg.eigh(cc)
    cc = V @ np.diag(np.maximum(w_, 1e-12)) @ V.T
    dd = np.sqrt(np.clip(np.diag(cc), 1e-12, None))
    cc = cc / np.outer(dd, dd)
    L = np.linalg.cholesky(cc + 1e-9 * np.eye(len(syms)))
    mu = mat.mean(axis=0)
    sd = np.maximum(mat.std(axis=0, ddof=1), 1e-9)
    port = (mu + (rng.standard_normal((n_trials, len(syms))) @ L.T) * sd) @ (np.ones(len(syms)) / len(syms))
    eq = np.cumsum(port)
    peak = np.maximum.accumulate(eq)
    psd = float(port.std(ddof=1))
    sharpe = float(port.mean() / psd) if psd > 0 else 0.0
    indiv = mu / np.maximum(sd, 1e-9)
    return {
        "ok": True, "n_trials": int(n_trials), "n_symbols": len(syms),
        "portfolio_sharpe": round(sharpe, 4),
        "diversification_ratio": round(sharpe, 4),
        "effective_independent_bets": round(float((indiv.sum() ** 2) / max((indiv ** 2).sum(), 1e-12)), 3),
        "var95": round(float(np.percentile(port, 5)), 5),
        "cvar99": round(float(np.percentile(port, 1)), 5),
        "mean": round(float(port.mean()), 5),
        "p_port_leq_0": round(float((port <= 0).mean()), 5),
        "worst_drawdown_r": round(float((eq - peak).min()), 4),
    }


def cost_stress(trades: list[Trade]) -> dict[str, Any]:
    if not trades:
        return {}
    ratios = np.array([t.spread_b for t in trades if np.isfinite(t.spread_b)])
    sl_pcts = np.array([t.sl_pct for t in trades])
    rr = tracker.Z2_TP_R
    med = float(np.median(ratios))
    p_win = float(np.mean([t.net_r > 0 for t in trades]))
    out: dict[str, Any] = {
        "median_sl_pct": round(float(np.median(sl_pcts)), 6),
        "p90_sl_pct": round(float(np.percentile(sl_pcts, 90)), 6),
        "median_spread_over_b": round(med, 4),
        "p90_spread_over_b": round(float(np.percentile(ratios, 90)), 4),
        "frac_spread_over_b_gt_012": round(float((ratios > 0.12).mean()), 4),
        "frac_spread_over_b_gt_018": round(float((ratios > 0.18).mean()), 4),
    }
    cs = sniper.eval_cost_stress_2x(1.0, 1.0, rr, med, p_win, 1.0)
    out["rule08_cost_stress"] = {k: (round(v, 5) if isinstance(v, float) else v)
                                 for k, v in cs.items()}
    for k in (1.0, 1.5, 2.0):
        s = k * med
        out[f"effR_{k:g}x"] = round(max(0.0, rr - s) / (1.0 + s), 4)
    out["cost_fragile_frac"] = out["frac_spread_over_b_gt_012"]
    return out


def regime_diagnostics(sym: str, feed: dict[str, Any]) -> dict[str, Any]:
    candles = feed.get("candles") or []
    if len(candles) < 200:
        return {"ok": False}
    o = np.array([float(c["open"]) for c in candles])
    h = np.array([float(c["high"]) for c in candles])
    l = np.array([float(c["low"]) for c in candles])
    c = np.array([float(c["close"]) for c in candles])
    v = np.array([float(c.get("qvol") or 0.0) for c in candles])
    r = np.diff(np.log(np.maximum(c, 1e-12)))
    from scipy import stats as _st
    return {
        "ok": True, "n_bars": int(len(c)),
        "gk_ewma_vol": round(float(sniper.garman_klass_ewma_vol(o, h, l, c)[-1]), 6),
        "yang_zhang_vol_96": round(float(sniper.yang_zhang_vol(o, h, l, c, window=96)), 6),
        "garch_sigma_1": round(sniper.garch11_forecast_vol(r, horizon_bars=4)["sigma_1"], 8),
        "garch_persistence": round(sniper.garch11_forecast_vol(r, horizon_bars=4)["persistence"], 4),
        "garch_vol_ratio": round(sniper.garch11_forecast_vol(r, horizon_bars=4)["vol_ratio"], 4),
        "excess_kurtosis": round(float(_st.kurtosis(r, fisher=True)), 4),
        "skew": round(float(_st.skew(r)), 4),
        "cvar99_bar": round(float(np.percentile(r, 1)), 6),
        "hurst_vr4": round(float(sniper.hurst_vr(r, q=4)), 4),
        "ou_halflife_hours": round(float(sniper.ou_halflife_hours(
            c, sniper.ema_array(c, 89), dt_h=0.5)), 4),
        "n_swings_high": len(sniper.market_profile_and_swings(h, l, c, v, lookback=288, bins=24)[1]["highs"]),
    }


# --------------------------------------------------------------------------- #
# sweeps
# --------------------------------------------------------------------------- #
def run_config(syms: list[str], window: str, now_ts: int,
               params: dict[str, Any]) -> list[Trade]:
    saved = {k: getattr(tracker, k) for k in
             ("Z2_TP_R", "Z2_SUDO_TP_R", "Z2_SL_ATR_MULT", "Z2_PRIMARY_WIN",
              "Z2_CONFIRMATION_BARS", "Z2_CLUSTER_CAP_USD", "Z2_CLUSTER_MAX_TRADES")}
    try:
        for k, v in params.items():
            setattr(tracker, k, v)
        all_sig: list[dict[str, Any]] = []
        for s in syms:
            try:
                sigs, _feed, _prov = scan_and_resolve(s, window)
            except Exception:
                continue
            all_sig.extend(sigs)
        return rows_to_trades(apply_cluster_cap(all_sig, now_ts))
    finally:
        for k, v in saved.items():
            setattr(tracker, k, v)


def sweep(syms: list[str], window: str, now_ts: int) -> dict[str, Any]:
    grids = {
        "tp_r": ("Z2_TP_R", [2.0, 3.0, 4.0]),
        "sl_atr_mult": ("Z2_SL_ATR_MULT", [1.0, 1.25, 1.5]),
        "sudo_tp_r": ("Z2_SUDO_TP_R", [1.0, 1.25, 1.5]),
        "z_window": ("Z2_PRIMARY_WIN", [96, 288, 672]),
        "confirm_bars": ("Z2_CONFIRMATION_BARS", [24, 48, 96]),
        "cluster_max_trades": ("Z2_CLUSTER_MAX_TRADES", [1, 2, 3]),
        "cluster_cap_usd": ("Z2_CLUSTER_CAP_USD", [3.0, 6.0, 12.0]),
    }
    out: dict[str, Any] = {}
    for name, (key, values) in grids.items():
        rows = []
        for v in values:
            tr = run_config(syms, window, now_ts, {key: v})
            st = portfolio_stats(tr)
            rows.append({"value": v, **{k: st.get(k) for k in
                                        ("n", "net_pnl_usd", "win_rate", "profit_factor",
                                         "mean_net_r", "max_dd_usd", "max_concurrent")}})
        out[name] = rows
    return out


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--syms", default="")
    ap.add_argument("--window", default="3m")
    ap.add_argument("--out", default="desk/z2_quant_audit")
    ap.add_argument("--skip-sweeps", action="store_true")
    ap.add_argument("--boot-paths", type=int, default=1500)
    args = ap.parse_args()

    patch_offline()
    rng = np.random.default_rng(20261210)

    syms = [s for s in args.syms.split(",") if s] or eligible_symbols()
    print(f"[audit] eligible symbols ({len(syms)}): {' '.join(syms)}", flush=True)

    all_sig: list[dict[str, Any]] = []
    feeds: dict[str, dict[str, Any]] = {}
    prov: dict[str, Any] = {}
    for s in syms:
        t0 = time.time()
        try:
            sigs, feed, p = scan_and_resolve(s, args.window)
        except Exception as exc:  # pragma: no cover
            prov[s] = {"error": repr(exc)}
            print(f"[audit] {s}: ERROR {exc!r}", flush=True)
            continue
        feeds[s] = feed
        all_sig.extend(sigs)
        p["elapsed_s"] = round(time.time() - t0, 2)
        prov[s] = p
        print(f"[audit] {s}: bars={p['n_30m_bars']} scanner_signals={p['n_signals_scanner']} "
              f"warm={p['n_signals_warm']} parity_mismatch={p['parity_mismatch_vs_scanner']} "
              f"({p['elapsed_s']}s)", flush=True)

    now_ts = int(time.time())
    rows = apply_cluster_cap(all_sig, now_ts)
    trades = rows_to_trades(rows)
    n_capped = sum(1 for r in rows if str(r.get("status")) == "DRY_CAPPED")

    result: dict[str, Any] = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "target_commit": "4a067a516385543ac8a60ec054381583cdc0b2cb",
        "setup": tracker.Z2_SETUP_TYPE,
        "replay_window": args.window,
        "prod_scan_window": PROD_SCAN_WINDOW,
        "z_window_bars": Z_WIN,
        "universe": syms,
        "provenance": prov,
        "signal_count": len(all_sig),
        "persisted_rows": len(rows),
        "cluster_capped_rows": n_capped,
        "trades_in_scope": len(trades),
    }

    print("[audit] portfolio statistics ...", flush=True)
    result["portfolio"] = portfolio_stats(trades)
    result["cost_stress"] = cost_stress(trades)
    result["hac_bootstrap"] = hac_and_bootstrap(trades, rng, n_paths=args.boot_paths)

    print("[audit] purged split ...", flush=True)
    ps = purged_split(trades)
    if ps.get("ok"):
        result["purged_split"] = {
            "embargo_bars": ps["embargo_bars"], "purge_bars": ps["purge_bars"],
            "is": ps["is"], "oos": ps["oos"],
        }
        result["purged_split"]["oos_hac_bootstrap"] = hac_and_bootstrap(
            ps["oos_trades"], rng, n_paths=max(500, args.boot_paths // 3))
    else:
        result["purged_split"] = {"ok": False, "reason": ps.get("reason")}

    print("[audit] factor / MRC / Kelly / copula / DSR ...", flush=True)
    result["factor_mrc"] = factor_and_mrc(trades)
    result["kelly_slsqp"] = kelly_slsqp(trades)
    result["copula"] = copula_portfolio(trades)
    n_trials = max(2, len(syms) * 7)
    rs = np.array([t.net_r for t in trades]) if trades else np.zeros(1)
    dsr = float(sniper.deflated_sharpe_ratio(rs, n_trials=n_trials))
    result["dsr"] = {"n_trials": n_trials, "dsr_full": round(dsr, 4), "dsr_ge_065": bool(dsr >= 0.65)}

    result["regime"] = {s: regime_diagnostics(s, feeds[s]) for s in syms[: min(6, len(syms))] if s in feeds}

    if not args.skip_sweeps:
        print("[audit] sweeps ...", flush=True)
        result["sweeps"] = sweep(syms, args.window, now_ts)

    out_base = ROOT / args.out
    out_base.parent.mkdir(parents=True, exist_ok=True)
    with open(str(out_base) + ".json", "w") as fh:
        json.dump(result, fh, indent=1, default=str)
    print(f"[audit] wrote {out_base}.json", flush=True)
    print(json.dumps({k: result[k] for k in ("portfolio", "cost_stress", "dsr")},
                     indent=1, default=str)[:2500])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
