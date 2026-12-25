"""Append-Only 48-Asset 30m Derivatives Context Dumper (runs cleanly alongside S3 liq dumper).

Outputs separate files in `historical_data/cryptohft_agg_liq/context/{SYM}_ctx_m30.parquet`
(zero write contention with `dump_cryptohft_48_liq.py`!).

Fetches from Binance Futures public REST (no API key):
  - 30m OHLCV + taker buy/sell quote volume (`bv_usd`, `sv_usd`, `fut_delta_usd`) — full 105d+
  - 30m `markPriceKlines` (`mark_close`) — full 105d+
  - 30m `premiumIndexKlines` (`prem_close_bp`) — full 105d+
  - `fundingRate` (`fund_bp`, asof backward onto 30m bars) — full 105d+
  - 30m `openInterestHist` (`oi_coin`, `oi_usd`) — latest 30d Binance retention
  - 30m `globalLongShortAccountRatio` (`global_ls`) — latest 30d
  - 30m `topLongShortPositionRatio` (`top_ls`) — latest 30d
  - 30m `takerlongshortRatio` (`taker_ls`) — latest 30d

Re-running appends only newer timestamps (atomic `.tmp` -> `.replace`, deduped on `ts`).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

REPO_ROOT = Path(__file__).resolve().parents[1]
SUMMARY_PATH = REPO_ROOT / "historical_data" / "coinglass_real_90d" / "backtest_summary.json"
CTX_DIR = REPO_ROOT / "historical_data" / "cryptohft_agg_liq" / "context"
FAPI = "https://fapi.binance.com"


def _load_syms48() -> list[str]:
    return [str(s).upper().strip() for s in json.loads(SUMMARY_PATH.read_text(encoding="utf-8"))["all48_syms"]]


def _get_json(sess: requests.Session, path: str, params: dict[str, Any]) -> Any:
    for att in range(6):
        time.sleep(0.22)
        try:
            r = sess.get(f"{FAPI}{path}", params=params, timeout=15)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 418, 502, 503, 504):
                ra = r.headers.get("Retry-After")
                wait = float(ra) if (ra and ra.isdigit()) else min(45.0, 2.5 * (att + 1))
                print(f"    WAIT {r.status_code} {params.get('symbol')} {path} sleep={wait:.1f}s", flush=True)
                time.sleep(wait)
                continue
            print(f"    HTTP {r.status_code} {params.get('symbol')} {path}: {r.text[:80]}", flush=True)
            return None
        except Exception as exc:
            if att == 5:
                print(f"    ERR {params.get('symbol')} {path}: {str(exc)[:80]}", flush=True)
                return None
            time.sleep(1.5 * (att + 1))
    return None


def _page_klines(sess: requests.Session, path: str, symbol: str, start_ms: int, end_ms: int, is_ohlc: bool) -> pd.DataFrame:
    rows = []
    cur = start_ms
    while cur < end_ms:
        arr = _get_json(sess, path, {"symbol": symbol, "interval": "30m", "startTime": cur, "endTime": end_ms, "limit": 1500})
        if not isinstance(arr, list) or not arr:
            break
        for k in arr:
            ts = int(k[0]) // 1000
            if is_ohlc:
                qvol = float(k[7])
                bv = float(k[10])
                sv = max(0.0, qvol - bv)
                rows.append((ts, float(k[1]), float(k[2]), float(k[3]), float(k[4]), qvol, bv, sv, bv - sv))
            else:
                rows.append((ts, float(k[4])))
        lt = int(arr[-1][0])
        if lt <= cur:
            break
        cur = lt + 1800 * 1000
    cols = ["ts", "open", "high", "low", "close", "qvol", "bv_usd", "sv_usd", "fut_delta_usd"] if is_ohlc else ["ts", "val"]
    return pd.DataFrame(rows, columns=cols).drop_duplicates("ts", keep="last") if rows else pd.DataFrame(columns=cols)


def _fetch_ratio(sess: requests.Session, path: str, symbol: str, val_key: str, out_col: str, start_ms: int, end_ms: int) -> pd.DataFrame:
    # Binance /futures/data/* caps at ~30d history, limit=500 per page
    rows = []
    cur = max(start_ms, end_ms - 29 * 86400 * 1000)
    while cur < end_ms:
        arr = _get_json(sess, path, {"symbol": symbol, "period": "30m", "startTime": cur, "endTime": end_ms, "limit": 500})
        if not isinstance(arr, list) or not arr:
            break
        for x in arr:
            ts = (int(x["timestamp"]) // 1000 // 1800) * 1800
            if out_col == "oi":
                rows.append((ts, float(x["sumOpenInterest"]), float(x["sumOpenInterestValue"])))
            else:
                rows.append((ts, float(x[val_key])))
        lt = int(arr[-1]["timestamp"])
        if lt <= cur:
            break
        cur = lt + 1800 * 1000
    cols = ["ts", "oi_coin", "oi_usd"] if out_col == "oi" else ["ts", out_col]
    return pd.DataFrame(rows, columns=cols).drop_duplicates("ts", keep="last") if rows else pd.DataFrame(columns=cols)


def fetch_symbol(sym: str, days: int) -> tuple[str, int, str]:
    CTX_DIR.mkdir(parents=True, exist_ok=True)
    fp = CTX_DIR / f"{sym}_ctx_m30.parquet"
    now_ms = int(time.time() * 1000)
    end_ms = (now_ms // (1800 * 1000)) * (1800 * 1000)
    old_df = pd.read_parquet(fp) if fp.exists() else None
    if old_df is not None and len(old_df):
        if len(old_df) >= 5000 and (end_ms // 1000 - int(old_df["ts"].max())) <= 7200:
            return sym, len(old_df), "ALREADY_FULL"
        start_ms = max(end_ms - days * 86400 * 1000, (int(old_df["ts"].max()) - 3600) * 1000)
    else:
        start_ms = end_ms - days * 86400 * 1000

    pair = f"{sym}USDT"
    sess = requests.Session()
    kl = _page_klines(sess, "/fapi/v1/klines", pair, start_ms, end_ms, True)
    if len(kl) == 0:
        return sym, 0, "NO_KLINES"
    mk = _page_klines(sess, "/fapi/v1/markPriceKlines", pair, start_ms, end_ms, False).rename(columns={"val": "mark_close"})
    pr = _page_klines(sess, "/fapi/v1/premiumIndexKlines", pair, start_ms, end_ms, False).rename(columns={"val": "prem_close_bp"})
    if len(pr):
        pr["prem_close_bp"] = pr["prem_close_bp"] * 10000.0

    # Funding rate (<=1000/call) — start 16h earlier so backward asof leaves zero leading NaNs
    frows = []
    fc = start_ms - 16 * 3600 * 1000
    while fc < end_ms:
        arr = _get_json(sess, "/fapi/v1/fundingRate", {"symbol": pair, "startTime": fc, "endTime": end_ms, "limit": 1000})
        if not isinstance(arr, list) or not arr:
            break
        for f in arr:
            frows.append((int(f["fundingTime"]) // 1000, float(f["fundingRate"]) * 10000.0))
        lf = int(arr[-1]["fundingTime"])
        if lf <= fc:
            break
        fc = lf + 1

    oi = _fetch_ratio(sess, "/futures/data/openInterestHist", pair, "", "oi", start_ms, end_ms)
    gls = _fetch_ratio(sess, "/futures/data/globalLongShortAccountRatio", pair, "longShortRatio", "global_ls", start_ms, end_ms)
    tls = _fetch_ratio(sess, "/futures/data/topLongShortPositionRatio", pair, "longShortRatio", "top_ls", start_ms, end_ms)
    tkr = _fetch_ratio(sess, "/futures/data/takerlongshortRatio", pair, "buySellRatio", "taker_ls", start_ms, end_ms)

    m = kl.merge(mk, on="ts", how="left").merge(pr, on="ts", how="left")
    for rdf in (oi, gls, tls, tkr):
        if len(rdf):
            m = m.merge(rdf, on="ts", how="left")
    if frows:
        fdf = pd.DataFrame(frows, columns=["fts", "fund_bp"]).drop_duplicates("fts").sort_values("fts")
        m = pd.merge_asof(m.sort_values("ts"), fdf, left_on="ts", right_on="fts", direction="backward").drop(columns=["fts"])
    else:
        m["fund_bp"] = np.nan

    if old_df is not None and len(old_df):
        comb = pd.concat([old_df, m], ignore_index=True).drop_duplicates(subset=["ts"], keep="last").sort_values("ts").reset_index(drop=True)
    else:
        comb = m.sort_values("ts").reset_index(drop=True)

    tmp = fp.with_suffix(".parquet.tmp")
    comb.to_parquet(tmp, index=False)
    tmp.replace(fp)
    return sym, len(comb), f"oi={len(oi)} gls={len(gls)}"


def repair_symbol_nans(sym: str) -> tuple[str, int, str]:
    """Backfill NaN spans in mark_close, prem_close_bp, and fund_bp without altering healthy columns."""
    fp = CTX_DIR / f"{sym}_ctx_m30.parquet"
    if not fp.exists():
        return sym, 0, "MISSING_FILE"
    df = pd.read_parquet(fp).sort_values("ts").reset_index(drop=True)
    need_mark = "mark_close" in df.columns and df["mark_close"].isna().any()
    need_prem = "prem_close_bp" in df.columns and df["prem_close_bp"].isna().any()
    need_fund = "fund_bp" in df.columns and df["fund_bp"].isna().any()
    if not (need_mark or need_prem or need_fund):
        return sym, len(df), "CLEAN"

    pair = f"{sym}USDT"
    sess = requests.Session()
    start_ms = int(df["ts"].min()) * 1000
    end_ms = (int(df["ts"].max()) + 1800) * 1000
    fixed_notes: list[str] = []

    if need_mark:
        before = int(df["mark_close"].isna().sum())
        mk = _page_klines(sess, "/fapi/v1/markPriceKlines", pair, start_ms, end_ms, False).rename(columns={"val": "_mk"})
        if len(mk):
            df = df.merge(mk, on="ts", how="left")
            df["mark_close"] = df["mark_close"].combine_first(df["_mk"])
            df = df.drop(columns=["_mk"])
        after = int(df["mark_close"].isna().sum())
        fixed_notes.append(f"mark:{before}->{after}")

    if need_prem:
        before = int(df["prem_close_bp"].isna().sum())
        pr = _page_klines(sess, "/fapi/v1/premiumIndexKlines", pair, start_ms, end_ms, False).rename(columns={"val": "_pr"})
        if len(pr):
            pr["_pr"] = pr["_pr"] * 10000.0
            df = df.merge(pr, on="ts", how="left")
            df["prem_close_bp"] = df["prem_close_bp"].combine_first(df["_pr"])
            df = df.drop(columns=["_pr"])
        after = int(df["prem_close_bp"].isna().sum())
        fixed_notes.append(f"prem:{before}->{after}")

    if need_fund:
        before = int(df["fund_bp"].isna().sum())
        frows = []
        fc = start_ms - 16 * 3600 * 1000
        while fc < end_ms:
            arr = _get_json(sess, "/fapi/v1/fundingRate", {"symbol": pair, "startTime": fc, "endTime": end_ms, "limit": 1000})
            if not isinstance(arr, list) or not arr:
                break
            for f in arr:
                frows.append((int(f["fundingTime"]) // 1000, float(f["fundingRate"]) * 10000.0))
            lf = int(arr[-1]["fundingTime"])
            if lf <= fc:
                break
            fc = lf + 1
        if frows:
            fdf = pd.DataFrame(frows, columns=["fts", "_fb"]).drop_duplicates("fts").sort_values("fts")
            m_f = pd.merge_asof(df[["ts"]].sort_values("ts"), fdf, left_on="ts", right_on="fts", direction="backward")
            df = df.merge(m_f[["ts", "_fb"]], on="ts", how="left")
            df["fund_bp"] = df["fund_bp"].combine_first(df["_fb"])
            df = df.drop(columns=["_fb"])
        after = int(df["fund_bp"].isna().sum())
        fixed_notes.append(f"fund:{before}->{after}")

    tmp = fp.with_suffix(".parquet.tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(fp)
    return sym, len(df), " ".join(fixed_notes)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=105)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--repair-nans", action="store_true")
    args = ap.parse_args()
    syms = _load_syms48()
    ok = 0
    fn = (lambda s: repair_symbol_nans(s)) if args.repair_nans else (lambda s: fetch_symbol(s, args.days))
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        for sym, n, note in ex.map(fn, syms):
            if n > 0:
                ok += 1
            if note != "CLEAN":
                print(f"  {sym:6s} rows={n:5d} {note}", flush=True)
    tag = "CTX_REPAIR_DONE" if args.repair_nans else "CTX_DUMP_DONE"
    print(f"[{tag}] {ok}/{len(syms)} symbols saved -> {CTX_DIR}", flush=True)


if __name__ == "__main__":
    main()
