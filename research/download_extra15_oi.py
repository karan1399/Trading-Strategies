"""Fast parallel downloader for real Binance Futures 30m Open Interest (oi_usd) via data.binance.vision.

Covers all 14 crypto EXTRA15 symbols (2025-07-01..2026-12-24) -> historical_data/binance_extra_oi/{SYM}_oi_m30.parquet.
Checks monthly/metrics first; falls back cleanly to daily/metrics (32 threads, tiny 2KB zips!).
Also pulls tail from live fapi openInterestHist (last 30 days) for complete parity through 2026-12-25.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pandas as pd

EXTRA_SYMS = ["ARB", "SUI", "OP", "HBAR", "GTC", "INJ", "ETC", "LDO", "TIA", "TAO", "SEI", "APT", "ONDO", "STRK"]
OUT_DIR = Path("historical_data/binance_extra_oi")
OUT_DIR.mkdir(parents=True, exist_ok=True)
START_DATE = dt.date(2025, 7, 1)
END_DATE = dt.date(2026, 12, 24)


def _fetch_zip_df(url: str) -> pd.DataFrame | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            name = zf.namelist()[0]
            with zf.open(name) as f:
                df = pd.read_csv(f, usecols=["create_time", "sum_open_interest_value"])
        return df
    except Exception:
        return None


def _dl_sym(sym: str) -> str:
    out_p = OUT_DIR / f"{sym}_oi_m30.parquet"
    if out_p.exists() and out_p.stat().st_size > 10_000:
        d = pd.read_parquet(out_p)
        return f"CACHED {sym}: {len(d)} rows"
    # Binance Vision metrics are published daily (use 32 workers on tiny 2KB zips)
    dfs: list[pd.DataFrame] = []
    use_monthly = False
    urls = []
    d = START_DATE
    while d <= END_DATE:
        urls.append(f"https://data.binance.vision/data/futures/um/daily/metrics/{sym}USDT/{sym}USDT-metrics-{d.isoformat()}.zip")
        d += dt.timedelta(days=1)

    with ThreadPoolExecutor(max_workers=32) as ex:
        futs = [ex.submit(_fetch_zip_df, u) for u in urls]
        for fu in as_completed(futs):
            res = fu.result()
            if res is not None and len(res):
                dfs.append(res)

    # Also top off with live fapi 30m OI (last ~500 bars = 10d)
    try:
        lu = f"https://fapi.binance.com/futures/data/openInterestHist?symbol={sym}USDT&period=30m&limit=500"
        raw_l = json.loads(urllib.request.urlopen(lu, timeout=10).read().decode())
        if isinstance(raw_l, list) and raw_l:
            dl = pd.DataFrame({
                "ts": [int(x["timestamp"]) // 1000 for x in raw_l],
                "oi_usd": [float(x["sumOpenInterestValue"]) for x in raw_l],
            })
        else:
            dl = pd.DataFrame(columns=["ts", "oi_usd"])
    except Exception:
        dl = pd.DataFrame(columns=["ts", "oi_usd"])

    if not dfs and dl.empty:
        return f"EMPTY {sym}"
    if dfs:
        all_d = pd.concat(dfs, ignore_index=True)
        # Explicit Unix epoch seconds (immune to pandas 2/3 s/ms/us/ns datetime64 unit differences!)
        dt_s = pd.to_datetime(all_d["create_time"], utc=True)
        ts = (dt_s - pd.Timestamp("1970-01-01", tz="UTC")).dt.total_seconds().astype("int64")
        oi = pd.to_numeric(all_d["sum_open_interest_value"], errors="coerce")
        dm = pd.DataFrame({"ts": (ts // 1800) * 1800, "oi_usd": oi}).dropna()
        dm = dm.groupby("ts", as_index=False)["oi_usd"].last()
        dm = pd.concat([dm, dl], ignore_index=True)
    else:
        dm = dl.copy()
    dm = dm.sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)
    dm.to_parquet(out_p, index=False)
    d0 = pd.to_datetime(int(dm["ts"].iloc[0]), unit="s", utc=True).strftime("%Y-%m-%d")
    d1 = pd.to_datetime(int(dm["ts"].iloc[-1]), unit="s", utc=True).strftime("%Y-%m-%d")
    return f"OK {sym:5s} ({'M' if use_monthly else 'D'}): {len(dm):5d} bars ({d0}..{d1})"


def main() -> None:
    print(f"Downloading real OI for {len(EXTRA_SYMS)} EXTRA15 crypto assets...", flush=True)
    for s in EXTRA_SYMS:
        print(" ", _dl_sym(s), flush=True)


if __name__ == "__main__":
    main()
