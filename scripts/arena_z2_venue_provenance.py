#!/usr/bin/env python3
"""Venue / provenance audit for the `30M_LIQ_Z2_SH` 30m signal path.

Establishes, for every symbol in the production universe:
  * which on-disk archive supplies the 30m SIGNAL bars (price/ATR/Z inputs),
  * which archive supplies the 4h TREND bars (EMA89 / bearish-alignment),
  * the price-basis gap between the two venues on the SAME close,
  * whether the bearish-alignment verdict (`close < EMA89`) flips because of it,
  * the volume-basis gap, which drives the synthetic-liquidation model and
    therefore the Z-score that gates every entry.

Writes desk/z2_venue_provenance_<date>.json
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

import liquidation_terminal.server.inhouse_liq_engine as engine  # noqa: E402
from liquidation_terminal.engine import liq_z2_tracker as tracker  # noqa: E402
from liquidation_terminal.engine.liq_fp_live_engine import _MT5_PARQUET_ALIASES  # noqa: E402

MT5_DIR = ROOT / "historical_data" / "mt5_parquet"
FP_DIR = ROOT / "historical_data" / "binance_footprint"
BAR_SEC = tracker.Z2_SPIKE_BAR_SEC
TREND_SEC = tracker.Z2_TREND_BAR_SEC


def _no_egress(*_a: Any, **_k: Any) -> None:
    raise RuntimeError("audit: sandbox egress blocked")


def mt5_file(sym: str) -> Path | None:
    stems = list(_MT5_PARQUET_ALIASES.get(f"{sym}USDT", ()))
    base = sym[:-4] if sym.endswith("USDT") else sym
    stems += [f"{base}USD.pi", f"{base}USD.p", f"{base}USD", f"{sym}USDT"]
    for st in stems:
        p = MT5_DIR / "15M" / f"{st}.parquet"
        if p.exists():
            return p
    return None


def main() -> int:
    engine.fetch_binance_klines = _no_egress
    engine.fetch_binance_oi = _no_egress
    engine.fetch_binance_live_stats = _no_egress
    con = duckdb.connect()

    syms = [s for s in tracker.DEFAULT_Z2_CRYPTO_SYMS
            if mt5_file(s) is not None and (FP_DIR / "4H" / f"{s}USDT.parquet").exists()]

    rows: list[dict[str, Any]] = []
    for sym in syms:
        try:
            kl30 = pd.DataFrame(engine.load_hybrid_klines_and_oi(
                sym, "30m", "3m", include_live_stats=False)[0])
            kl4 = pd.DataFrame(engine.load_hybrid_klines_and_oi(
                sym, "4h", "90d", include_live_stats=False)[0])
            fp = con.execute(
                f"SELECT ts, c, v FROM '{FP_DIR}/4H/{sym}USDT.parquet' ORDER BY ts").df()
        except Exception as exc:
            rows.append({"sym": sym, "error": repr(exc)})
            continue

        # ---- price basis: MT5 30m close vs Binance 4h close, time-aligned ----
        fp["close_ts"] = fp["ts"] + TREND_SEC
        m = kl30.merge(fp[["close_ts", "c", "v"]], left_on="ts", right_on="close_ts",
                       how="inner", suffixes=("_mt5", "_bn"))
        basis = pd.Series(dtype=float)
        if len(m):
            basis = (m["c_mt5"] - m["c_bn"]).abs() / m["c_bn"].replace(0, np.nan)

        # ---- volume basis: MT5 tick-volume proxy vs Binance real quote vol ----
        vol_ratio = pd.Series(dtype=float)
        if len(m):
            fp4 = fp.copy()
            fp4["bts"] = (fp4["ts"] // BAR_SEC) * BAR_SEC
            b30 = fp4.groupby("bts").agg(v=("v", "sum"), c=("c", "last")).reset_index()
            b30["qvol_bn"] = b30["v"] * b30["c"]
            mv = kl30.merge(b30[["bts", "qvol_bn"]], left_on="ts", right_on="bts", how="inner")
            if len(mv):
                vol_ratio = (mv["qvol"] / mv["qvol_bn"].replace(0, np.nan)).replace(
                    [np.inf, -np.inf], np.nan).dropna()

        # ---- bearish-alignment flip caused by the venue mix ----
        # Production compares the 30m (MT5) close against a Binance 4h EMA89.
        # Recompute with the same 4h close series but the MT5 close substituted.
        flips = tot = 0
        if len(m) and len(kl4):
            k4 = kl4.merge(fp[["ts", "c"]].rename(columns={"c": "c_bn"}), on="ts", how="inner")
            if len(k4):
                ema = k4["c_bn"].ewm(span=tracker.Z2_TREND_EMA_PERIOD, adjust=False).mean()
                mt5_close = kl30.set_index("ts")["c"]
                for i in range(len(k4)):
                    bar_ts = int(k4["ts"].iloc[i]) + TREND_SEC - BAR_SEC
                    if bar_ts not in mt5_close.index:
                        continue
                    tot += 1
                    e = float(ema.iloc[i])
                    mt5v = float(mt5_close.loc[bar_ts])
                    bnv = float(k4["c_bn"].iloc[i])
                    if (mt5v < e) != (bnv < e):
                        flips += 1

        rows.append({
            "sym": sym,
            "mt5_alias_file": str(mt5_file(sym).relative_to(ROOT)) if mt5_file(sym) else None,
            "signal_bars_venue": "MT5 15M -> 30M",
            "trend_bars_venue": "Binance Futures footprint 4H",
            "n_30m_bars": int(len(kl30)),
            "n_4h_bars": int(len(kl4)),
            "n_price_overlap": int(len(m)),
            "price_basis_median": round(float(basis.median()), 6) if len(basis) else None,
            "price_basis_p90": round(float(basis.quantile(0.90)), 6) if len(basis) else None,
            "price_basis_max": round(float(basis.max()), 6) if len(basis) else None,
            "vol_basis_median": round(float(vol_ratio.median()), 4) if len(vol_ratio) else None,
            "vol_basis_p10": round(float(vol_ratio.quantile(0.10)), 4) if len(vol_ratio) else None,
            "vol_basis_p90": round(float(vol_ratio.quantile(0.90)), 4) if len(vol_ratio) else None,
            "bearish_align_bars_compared": tot,
            "bearish_align_verdict_flips": flips,
            "bearish_align_flip_pct": round(100.0 * flips / tot, 3) if tot else None,
        })
        print(f"{sym:6} basis_med={rows[-1]['price_basis_median']} "
              f"vol_med={rows[-1]['vol_basis_median']} flips={rows[-1]['bearish_align_flip_pct']}%",
              flush=True)

    pm = np.array([r["price_basis_median"] for r in rows if r.get("price_basis_median") is not None])
    vm = np.array([r["vol_basis_median"] for r in rows if r.get("vol_basis_median") is not None])
    fpct = np.array([r["bearish_align_flip_pct"] for r in rows
                     if r.get("bearish_align_flip_pct") is not None])
    out = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "target_commit": "4a067a516385543ac8a60ec054381583cdc0b2cb",
        "setup": tracker.Z2_SETUP_TYPE,
        "n_symbols": len(rows),
        "summary": {
            "price_basis_median_min": round(float(pm.min()), 6) if pm.size else None,
            "price_basis_median_max": round(float(pm.max()), 6) if pm.size else None,
            "vol_basis_median_min": round(float(vm.min()), 4) if vm.size else None,
            "vol_basis_median_max": round(float(vm.max()), 4) if vm.size else None,
            "bearish_flip_pct_max": round(float(fpct.max()), 3) if fpct.size else None,
            "bearish_flip_pct_mean": round(float(fpct.mean()), 3) if fpct.size else None,
            "symbols_with_any_flip": int(sum(1 for x in fpct if x > 0)),
        },
        "per_symbol": rows,
    }
    p = ROOT / "desk" / f"z2_venue_provenance_{time.strftime('%Y-%m-%d')}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1))
    print(f"\nwrote {p}")
    print(json.dumps(out["summary"], indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
