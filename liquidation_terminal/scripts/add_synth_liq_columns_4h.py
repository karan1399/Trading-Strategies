"""Add synthetic Long/Short liquidation USD columns to the 4H Binance footprint parquets.

Uses the TF-Direct synthetic aggregated-liquidation model
(`predict_tf_direct_liquidations`, tf_sec=14400) — the same model the live engine
uses — to produce two new columns on every 4H footprint parquet:

    synthLongLiqUsd   — predicted long-side liquidation USD for the 4H bar
    synthShortLiqUsd  — predicted short-side liquidation USD for the 4H bar

These are strictly causal (zero lookahead): the model consumes only bars
strictly before the target bar plus the bar's own OHLCV/OI. The two columns let
the liquidation-spike reclaim validation (and any downstream study) run directly
on the cached footprint data without re-running the model.

Idempotent: re-running overwrites the two columns in place.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from liquidation_terminal.engine.synth_liq_wt import predict_tf_direct_liquidations  # noqa: E402

TF_DIR = ROOT / "historical_data" / "binance_footprint" / "4H"
TF_SEC = 14400  # 4H
L_COL = "synthLongLiqUsd"
S_COL = "synthShortLiqUsd"


def parquet_to_candles(df: pd.DataFrame) -> list[dict]:
    candles = []
    for r in df.itertuples(index=False):
        candles.append({
            "time": int(r.ts),
            "o": float(r.o), "h": float(r.h), "l": float(r.l), "c": float(r.c),
            "vol": float(r.v),
            "qvol": float(r.v) * float(r.c),
            "tbv": float(r.bv) * float(r.c),
        })
    return candles


def process(path: Path) -> dict:
    df = pd.read_parquet(path)
    oi = df["oi_usd"].to_numpy(dtype=np.float64) if "oi_usd" in df.columns else None
    candles = parquet_to_candles(df)
    res = predict_tf_direct_liquidations(candles, oi, tf_sec=TF_SEC, oi_is_coin=False)
    df[L_COL] = np.asarray(res["synth_l"], dtype=np.float64)
    df[S_COL] = np.asarray(res["synth_s"], dtype=np.float64)
    df.to_parquet(path, index=False)
    return {
        "sym": path.stem,
        "rows": len(df),
        "long_mean": float(np.nanmean(df[L_COL])),
        "long_max": float(np.nanmax(df[L_COL])),
        "short_mean": float(np.nanmean(df[S_COL])),
        "short_max": float(np.nanmax(df[S_COL])),
    }


def main() -> None:
    files = sorted(TF_DIR.glob("*.parquet"))
    print(f"Found {len(files)} 4H footprint parquets in {TF_DIR}")
    summary = []
    for f in files:
        try:
            info = process(f)
            summary.append(info)
            print(f"  ✓ {info['sym']:<12} rows={info['rows']:<6} "
                  f"long μ=${info['long_mean']:,.0f} max=${info['long_max']:,.0f} | "
                  f"short μ=${info['short_mean']:,.0f} max=${info['short_max']:,.0f}")
        except Exception as exc:  # noqa: BLE001
            print(f"  ✗ {f.stem}: {exc}")
    print(f"\nDone: {len(summary)}/{len(files)} parquets updated with {L_COL} + {S_COL}.")


if __name__ == "__main__":
    main()
