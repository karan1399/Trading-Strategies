"""Repair nanosecond-scaled timestamps (>1e10s) in Lighter FX/BrentOil _stage_5m parquets."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.dump_cryptohft_multi_tf import BAR_5M, STAGE_RAW, _atomic_to_parquet

LIGHTER_SYMS = ["AUDUSD", "BRENTOIL", "EURUSD", "GBPUSD", "NZDUSD", "USDCAD", "USDCHF", "USDJPY"]


def fix_one(sym: str) -> None:
    p = STAGE_RAW / f"{sym}_bin5m.parquet"
    if not p.exists():
        print(f"  {sym}: missing", flush=True)
        return
    df = pd.read_parquet(p)
    raw_ts = df["ts"].to_numpy(dtype="int64")
    sec = np.where(raw_ts > 10**10, raw_ts // 1000, raw_ts)
    df["ts"] = (sec // BAR_5M) * BAR_5M
    df = df.sort_values("ts").reset_index(drop=True)

    tr = df[df["qvol"] > 0]
    tr_g = (
        tr.groupby("ts", sort=True)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            qvol=("qvol", "sum"),
            fut_bv_usd=("fut_bv_usd", "sum"),
            fut_sv_usd=("fut_sv_usd", "sum"),
            fut_trades=("fut_trades", "sum"),
            fut_delta_usd=("fut_delta_usd", "sum"),
        )
        .reset_index()
    )
    mk_g = (
        df.groupby("ts", sort=True)[["mark_close", "spot_close", "fund_bp", "oi_coin", "oi_usd"]]
        .last()
        .reset_index()
    )
    all_ts = pd.DataFrame({"ts": np.sort(df["ts"].unique())})
    out = all_ts.merge(tr_g, on="ts", how="left").merge(mk_g, on="ts", how="left")
    out["close"] = out["close"].combine_first(out["mark_close"])
    for c in ("open", "high", "low"):
        out[c] = out[c].combine_first(out["close"]).combine_first(out["mark_close"])
    for c in ("qvol", "fut_bv_usd", "fut_sv_usd", "fut_trades", "fut_delta_usd"):
        out[c] = out[c].fillna(0.0)
    out = out.dropna(subset=["close"]).sort_values("ts").reset_index(drop=True)
    _atomic_to_parquet(out, p)
    t0 = pd.to_datetime(int(out["ts"].min()), unit="s", utc=True).strftime("%Y-%m-%d %H:%M")
    t1 = pd.to_datetime(int(out["ts"].max()), unit="s", utc=True).strftime("%Y-%m-%d %H:%M")
    print(f"  [FIXED] {sym:10s} rows={len(out):6d} ({t0}..{t1}) oi_cov={100*out['oi_usd'].notna().mean():5.1f}% mk_cov={100*out['mark_close'].notna().mean():5.1f}%", flush=True)


if __name__ == "__main__":
    for s in LIGHTER_SYMS:
        fix_one(s)
