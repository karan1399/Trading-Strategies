"""Prepend 2025-06-28..2025-06-30 Binance 5M history onto existing _stage_5m parquets.

Aligns Binance futures + mark + premium + spot + Vision metrics + 8h funding
start dates with CryptoHFTData's earliest liquidation history (2025-06-28) without
re-downloading all 18 months of existing _stage_5m data.
"""
from __future__ import annotations

import concurrent.futures
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.dump_cryptohft_multi_tf import (  # noqa: E402
    BAR_5M,
    FAPI,
    STAGE_RAW,
    UNIVERSE_PATH,
    _atomic_to_parquet,
    _fapi_get,
    _fetch_binance_kline_df,
    _fetch_vision_metrics_5m,
)

TARGET_START_TS = int(datetime(2025, 6, 28, 0, 0, tzinfo=timezone.utc).timestamp())
JULY1_TS = int(datetime(2025, 7, 1, 0, 0, tzinfo=timezone.utc).timestamp())
DAYS = ["2025-06-28", "2025-06-29", "2025-06-30"]


def _prepend_one(item: dict[str, Any]) -> dict[str, Any]:
    sym = item["sym"]
    pair = item["binance_pair"]
    has_spot = bool(item.get("spot_pair"))
    out_p = STAGE_RAW / f"{sym}_bin5m.parquet"
    if not out_p.exists():
        return {"sym": sym, "status": "missing"}

    existing = pd.read_parquet(out_p)
    if existing.empty:
        return {"sym": sym, "status": "empty"}

    cur_min = int(existing["ts"].min())
    if cur_min <= TARGET_START_TS:
        return {"sym": sym, "status": "already_at_target", "added": 0}
    if cur_min > JULY1_TS:
        return {"sym": sym, "status": "listed_after_july1", "added": 0}

    fut_raw = _fetch_binance_kline_df(pair, "klines", [], DAYS, spot=False)
    if fut_raw is None or fut_raw.empty:
        return {"sym": sym, "status": "no_june_klines", "added": 0}
    fut_raw = fut_raw[(fut_raw["ts"] >= TARGET_START_TS) & (fut_raw["ts"] < cur_min)].copy()
    if fut_raw.empty:
        return {"sym": sym, "status": "no_new_rows", "added": 0}

    qv = fut_raw["quote_volume"].to_numpy(dtype="float64")
    bv = fut_raw["taker_buy_quote_volume"].to_numpy(dtype="float64")
    sv = np.maximum(0.0, qv - bv)
    fut_df = pd.DataFrame({
        "ts": fut_raw["ts"].astype("int64"),
        "open": fut_raw["open"].astype("float64"),
        "high": fut_raw["high"].astype("float64"),
        "low": fut_raw["low"].astype("float64"),
        "close": fut_raw["close"].astype("float64"),
        "qvol": qv,
        "fut_bv_usd": bv,
        "fut_sv_usd": sv,
        "fut_delta_usd": bv - sv,
        "fut_trades": pd.to_numeric(fut_raw["count"], errors="coerce").fillna(0).astype("int64"),
    })

    g0 = max(TARGET_START_TS, (int(fut_df["ts"].min()) // BAR_5M) * BAR_5M)
    g1 = cur_min - BAR_5M
    if g1 < g0:
        return {"sym": sym, "status": "nothing_to_prepend", "added": 0}

    df = pd.DataFrame({"ts": np.arange(g0, g1 + BAR_5M, BAR_5M, dtype="int64")}).merge(fut_df, on="ts", how="left")

    mk_raw = _fetch_binance_kline_df(pair, "markPriceKlines", [], DAYS, spot=False)
    mk_df = (
        pd.DataFrame({"ts": mk_raw["ts"].astype("int64"), "mark_close": mk_raw["close"].astype("float64")})
        if (mk_raw is not None and not mk_raw.empty)
        else pd.DataFrame(columns=["ts", "mark_close"])
    )
    df = df.merge(mk_df, on="ts", how="left")

    pr_raw = _fetch_binance_kline_df(pair, "premiumIndexKlines", [], DAYS, spot=False)
    pr_df = (
        pd.DataFrame({
            "ts": pr_raw["ts"].astype("int64"),
            "prem_open_bp": pr_raw["open"].astype("float64") * 10000.0,
            "prem_high_bp": pr_raw["high"].astype("float64") * 10000.0,
            "prem_low_bp": pr_raw["low"].astype("float64") * 10000.0,
            "prem_close_bp": pr_raw["close"].astype("float64") * 10000.0,
        })
        if (pr_raw is not None and not pr_raw.empty)
        else pd.DataFrame(columns=["ts", "prem_open_bp", "prem_high_bp", "prem_low_bp", "prem_close_bp"])
    )
    df = df.merge(pr_df, on="ts", how="left")

    if has_spot:
        sp_raw = _fetch_binance_kline_df(pair, "klines", [], DAYS, spot=True)
        if sp_raw is not None and not sp_raw.empty:
            sqv = sp_raw["quote_volume"].to_numpy(dtype="float64")
            sbv = sp_raw["taker_buy_quote_volume"].to_numpy(dtype="float64")
            ssv = np.maximum(0.0, sqv - sbv)
            sp_df = pd.DataFrame({
                "ts": sp_raw["ts"].astype("int64"),
                "spot_open": sp_raw["open"].astype("float64"),
                "spot_high": sp_raw["high"].astype("float64"),
                "spot_low": sp_raw["low"].astype("float64"),
                "spot_close": sp_raw["close"].astype("float64"),
                "spot_qvol": sqv,
                "spot_bv_usd": sbv,
                "spot_sv_usd": ssv,
                "spot_delta_usd": sbv - ssv,
                "spot_trades": pd.to_numeric(sp_raw["count"], errors="coerce").fillna(0).astype("int64"),
            })
        else:
            sp_df = pd.DataFrame(columns=["ts", "spot_open", "spot_high", "spot_low", "spot_close", "spot_qvol", "spot_bv_usd", "spot_sv_usd", "spot_delta_usd", "spot_trades"])
        df = df.merge(sp_df, on="ts", how="left")
    else:
        for c in ("spot_open", "spot_high", "spot_low", "spot_close", "spot_qvol", "spot_bv_usd", "spot_sv_usd", "spot_delta_usd", "spot_trades"):
            df[c] = np.nan

    df["basis_bp"] = np.where((df["spot_close"] > 0) & (df["close"] > 0), (df["close"] / df["spot_close"] - 1.0) * 10000.0, np.nan)

    met_df = _fetch_vision_metrics_5m(pair, date(2025, 6, 28), date(2025, 6, 30))
    if met_df is None:
        met_df = pd.DataFrame(columns=["ts", "oi_coin", "oi_usd", "top_ls", "global_ls", "taker_ls"])
    df = df.merge(met_df, on="ts", how="left")

    farr = _fapi_get(
        FAPI,
        "/fapi/v1/fundingRate",
        {"symbol": pair, "startTime": (TARGET_START_TS - 16 * 3600) * 1000, "endTime": JULY1_TS * 1000, "limit": 100},
    )
    if isinstance(farr, list) and farr:
        fdf = pd.DataFrame(
            [(int(x["fundingTime"]) // 1000, float(x["fundingRate"]) * 10000.0) for x in farr],
            columns=["fts", "fund_bp"],
        ).drop_duplicates("fts", keep="last").sort_values("fts")
        df = pd.merge_asof(df.sort_values("ts"), fdf, left_on="ts", right_on="fts", direction="backward").drop(columns=["fts"])
    else:
        df["fund_bp"] = np.nan

    for c in existing.columns:
        if c not in df.columns:
            df[c] = np.nan
    df = df[list(existing.columns)]

    merged = pd.concat([df, existing], ignore_index=True).drop_duplicates("ts", keep="last").sort_values("ts").reset_index(drop=True)
    for c in ("fut_trades", "spot_trades"):
        if c in merged.columns:
            merged[c] = pd.to_numeric(merged[c], errors="coerce").fillna(0).astype("int64")
    merged["ts"] = merged["ts"].astype("int64")
    _atomic_to_parquet(merged, out_p)
    return {
        "sym": sym,
        "status": "prepended",
        "added": int(len(df)),
        "new_min": datetime.fromtimestamp(int(merged["ts"].min()), tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "oi_pct": round(100.0 * float(df["oi_usd"].notna().mean()), 1),
    }


def main() -> None:
    u = json.loads(UNIVERSE_PATH.read_text(encoding="utf-8"))
    targets = [it for it in u["assets"].values() if it.get("source") == "binance_futures"]
    print(f"[PREPEND-JUN28] checking {len(targets)} binance_futures assets...", flush=True)
    stats: dict[str, int] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(_prepend_one, it): it["sym"] for it in targets}
        done_n = 0
        for fut in concurrent.futures.as_completed(futs):
            done_n += 1
            res = fut.result()
            st = res["status"]
            stats[st] = stats.get(st, 0) + 1
            if st == "prepended" and (stats[st] <= 10 or stats[st] % 25 == 0):
                print(f"  [{done_n:3d}/{len(targets)}] {res['sym']:12s} +{res['added']} bars -> min={res['new_min']} oi={res['oi_pct']}%", flush=True)
    print(f"[PREPEND-JUN28 DONE] {stats}", flush=True)


if __name__ == "__main__":
    main()
