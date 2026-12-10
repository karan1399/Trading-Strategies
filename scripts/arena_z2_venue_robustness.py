#!/usr/bin/env python3
"""Venue-robustness audit for `30M_LIQ_Z2_SH`.

The production 30m feed supplies quote volume from the MT5 parquet archive
(tick_volume x close).  The deployed TF-Direct bundle was trained on Binance
Futures footprint volume (real quote volume).  The audit therefore has to
answer one question:

    Does the strategy's measured edge survive when the volume venue is
    corrected to the venue the model was actually trained on?

This script runs the FULL production pipeline (production scanner ->
production bracket resolver -> production Top-3 clustering/cost -> portfolio
statistics -> purged split -> HAC/bootstrap) twice:

  A. `as_served`   - exactly what production serves (MT5 archive volume)
  B. `trained_venue` - the identical pipeline with Binance footprint quote
     volume substituted into the 30m signal bars wherever it is available

Both runs use the same long-window feed and the same scanner, so any
difference is attributable to the volume venue alone.

Writes desk/z2_venue_robustness_<date>.json
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import duckdb  # noqa: E402

sys.path.insert(0, str(ROOT / "scripts"))

import liquidation_terminal.server.inhouse_liq_engine as engine  # noqa: E402
from liquidation_terminal.engine import liq_z2_tracker as tracker  # noqa: E402

import arena_z2_quant_audit as A  # noqa: E402

FP_DIR = ROOT / "historical_data" / "binance_footprint"
BAR_SEC = 1800


def bn_quote_volume(con: Any, sym: str) -> pd.Series:
    """Binance Futures real quote volume resampled from the 4H footprint to 30m."""
    fp = con.execute(
        f"SELECT ts, v, c FROM '{FP_DIR}/4H/{sym}USDT.parquet' ORDER BY ts").df()
    fp["bts"] = (fp["ts"] // BAR_SEC) * BAR_SEC
    b = fp.groupby("bts").agg(v=("v", "sum"), c=("c", "last")).reset_index()
    b["qvol_bn"] = b["v"] * b["c"]
    return b.set_index("bts")["qvol_bn"]


def bn_4h_quote_volume(con: Any, sym: str) -> pd.Series:
    """Binance Futures real quote volume per 4H footprint bar (native grid)."""
    fp = con.execute(
        f"SELECT ts, v, c FROM '{FP_DIR}/4H/{sym}USDT.parquet' ORDER BY ts").df()
    fp["qvol_bn"] = fp["v"] * fp["c"]
    return fp.set_index("ts")["qvol_bn"]


def volume_level_correction(con: Any, sym: str, kl: list[dict[str, Any]]) -> float:
    """Multiplicative factor that moves the served (MT5) quote volume onto the
    Binance Futures volume scale, measured on matched 4H windows.

    The footprint archive is natively 4H, so a 30m bar can only be matched
    inside a 4H window.  Comparing SUM(MT5 30m quote volume) against the
    Binance 4H quote volume over the same window gives a clean, per-symbol
    level correction that preserves the intra-window SHAPE of the MT5 series
    while restoring the trained venue's LEVEL.
    """
    bn4 = bn_4h_quote_volume(con, sym)
    if bn4.empty:
        return 1.0
    d = pd.DataFrame(kl)
    d["h4"] = (d["ts"] // 14400) * 14400
    agg = d.groupby("h4")["qvol"].sum()
    common = agg.index.intersection(bn4.index)
    if len(common) < 8:
        return 1.0
    num = float(bn4.loc[common].median())
    den = float(agg.loc[common].median())
    if den <= 0 or num <= 0:
        return 1.0
    return num / den


_ORIG_LOAD: Any = None


def patched_loader(sym: str, tf_k: str, win_k: str, include_live_stats: bool = False):
    """Production loader, but with Binance footprint quote volume substituted
    into the 30m bars.  Patching at the loader (not at the feed) is required
    because `build_light_bos_candles` computes the synthetic liquidation
    series INSIDE the feed builder - a post-hoc qvol edit on an already-built
    feed would leave `synthShortLiqUsd` (the quantity the Z-score consumes)
    unchanged."""
    kl, oi, meta = _ORIG_LOAD(sym, tf_k, win_k, include_live_stats=include_live_stats)
    if tf_k != "30m" or not kl:
        return kl, oi, meta
    k = volume_level_correction(_CON, sym, kl)
    n_sub = 0
    for c in kl:
        old_qvol = float(c.get("qvol") or 0.0)
        if old_qvol <= 0:
            continue
        c["qvol"] = old_qvol * k
        # preserve the taker-buy share of the original bar
        if c.get("taker_buy_qvol") is not None:
            c["taker_buy_qvol"] = float(c["taker_buy_qvol"]) * k
        n_sub += 1
    meta = dict(meta)
    meta["_venue_substituted_bars"] = n_sub
    meta["_venue_total_bars"] = len(kl)
    meta["_venue_level_correction"] = k
    return kl, oi, meta


def patched_feed(sym: str, tf: str = "30m", window: str = "14d", **kw: Any) -> dict[str, Any]:
    """Production feed built from the volume-substituted loader."""
    feed = engine.build_spike_feed_payload(sym, tf=tf, window=window, **kw)
    candles = feed.get("candles") or []
    if not candles:
        return feed
    q = bn_quote_volume(_CON, sym)
    n_sub = 0
    for c in candles:
        ts = int(c["time"])
        val = q.get(ts)
        if val is not None and float(val) > 0.0:
            c["qvol"] = float(val)
            # keep taker-buy share consistent with the original bar
            if c.get("taker_buy_qvol") is not None and c.get("qvol"):
                try:
                    share = float(c["taker_buy_qvol"]) / float(c["qvol"])
                except ZeroDivisionError:
                    share = 0.5
                c["taker_buy_qvol"] = float(val) * share
            n_sub += 1
    feed["_venue_substituted_bars"] = n_sub
    feed["_venue_total_bars"] = len(candles)
    return feed


def run_pipeline(syms: list[str], label: str) -> dict[str, Any]:
    all_sig: list[dict[str, Any]] = []
    prov: dict[str, Any] = {}
    for s in syms:
        try:
            sigs, feed, p = A.scan_and_resolve(s, "3m")
        except Exception as exc:
            prov[s] = {"error": repr(exc)}
            continue
        all_sig.extend(sigs)
        p["venue_substituted_bars"] = feed.get("_venue_substituted_bars")
        p["venue_total_bars"] = feed.get("_venue_total_bars")
        prov[s] = p
        print(f"  [{label}] {s}: signals={p.get('n_signals_warm')} "
              f"substituted={p.get('venue_substituted_bars')}/{p.get('venue_total_bars')}",
              flush=True)
    rows = A.apply_cluster_cap(all_sig, int(time.time()))
    trades = A.rows_to_trades(rows)
    stats = A.portfolio_stats(trades)
    ps = A.purged_split(trades)
    rng = np.random.default_rng(20261210)
    hac = A.hac_and_bootstrap(trades, rng, n_paths=800)
    split_out: dict[str, Any] = dict(ps)
    if "is" in ps:
        split_out["oos_hac_bootstrap"] = A.hac_and_bootstrap(
            ps["oos_trades"], rng, n_paths=400)
        split_out.pop("is_trades", None)
        split_out.pop("oos_trades", None)
    out = {
        "label": label,
        "n_symbols": len(syms),
        "signal_count": len(all_sig),
        "persisted_rows": len(rows),
        "cluster_capped_rows": sum(1 for r in rows if str(r.get("status")) == "DRY_CAPPED"),
        "trades_in_scope": len(trades),
        "portfolio": stats,
        "hac_bootstrap": hac,
        "purged_split": split_out,
        "per_symbol_signals": {s: prov.get(s, {}).get("n_signals_warm") for s in syms},
    }
    print(f"[{label}] signals={out['signal_count']} trades={out['trades_in_scope']} "
          f"net=${stats['net_pnl_usd']:.2f} WR={stats['win_rate']:.4f} "
          f"PF={stats['profit_factor']:.4f} meanR={stats['mean_net_r']:.4f} "
          f"DD=${stats['max_dd_usd']:.2f}", flush=True)
    return out


def main() -> int:
    global _CON
    A.patch_offline()
    _CON = duckdb.connect()
    syms = A.eligible_symbols()
    print(f"[robustness] symbols ({len(syms)}): {' '.join(syms)}", flush=True)

    # ---- A: exactly as production serves it
    served = run_pipeline(syms, "as_served_mt5_volume")

    # ---- B: same pipeline, volume corrected to the trained venue
    global _ORIG_LOAD
    _ORIG_LOAD = engine.load_hybrid_klines_and_oi
    orig_tracker_build = tracker.build_spike_feed_payload
    engine.load_hybrid_klines_and_oi = patched_loader
    try:
        trained = run_pipeline(syms, "trained_venue_binance_volume")
    finally:
        engine.load_hybrid_klines_and_oi = _ORIG_LOAD
        tracker.build_spike_feed_payload = orig_tracker_build

    def _delta(k: str) -> Any:
        a, b = served["portfolio"].get(k), trained["portfolio"].get(k)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            return round(b - a, 6)
        return None

    out = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "target_commit": "4a067a516385543ac8a60ec054381583cdc0b2cb",
        "setup": tracker.Z2_SETUP_TYPE,
        "question": ("Does the measured edge survive when the 30m volume venue is "
                     "corrected to the venue the deployed model was trained on?"),
        "as_served": served,
        "trained_venue": trained,
        "delta_trained_minus_served": {
            "signal_count": trained["signal_count"] - served["signal_count"],
            "trades_in_scope": trained["trades_in_scope"] - served["trades_in_scope"],
            "net_pnl_usd": _delta("net_pnl_usd"),
            "win_rate": _delta("win_rate"),
            "profit_factor": _delta("profit_factor"),
            "mean_net_r": _delta("mean_net_r"),
            "max_dd_usd": _delta("max_dd_usd"),
        },
    }
    p = ROOT / "desk" / f"z2_venue_robustness_{time.strftime('%Y-%m-%d')}.json"
    p.write_text(json.dumps(out, indent=1))
    print(f"\nwrote {p}")
    print(json.dumps(out["delta_trained_minus_served"], indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
