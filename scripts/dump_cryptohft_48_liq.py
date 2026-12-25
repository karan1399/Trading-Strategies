"""Resumable, Append-Only, Multi-Exchange 48-Asset Liquidation Dumper (CryptoHFTData S3).

Architecture:
  - Uses CryptoHFTData S3 credentials (`POST /s3-credentials` via `X-API-Key` from .env — never printed).
  - Lists each UTC hour per exchange via `list_objects_v2` (skips 100% of 404s & unrelated symbols!).
  - Downloads matched `*_liquidations.parquet` files in parallel (`ThreadPoolExecutor`, pooled boto3).
  - Normalizes to CoinGlass-compatible 30m bars:
      * BUY forced order -> `short_liq_usd`, SELL forced order -> `long_liq_usd`
      * `okx_futures` multiplied by live OKX `ctVal` (`0.01 BTC, 0.1 ETH, 0.001 XAU, ...`)
      * Transparent Zstd decompression (`2025-07 .. 2026-06` legacy frames)
  - Atomic per-symbol Parquet merge (`.tmp` -> `.replace`), deduplicated on `ts` (latest wins).
  - Append-only `_manifest.json` tracks completed `(exchange, YYYY-MM-DD/HH)` keys so re-running
    only fetches NEW hours (or missing backfill ranges) and resumes cleanly after Ctrl+C / reboot!
  - Optional `--attach-ohlcv` merges Binance USDT-M 30m OHLCV + funding rates directly from `fapi.binance.com`
    so every `{SYM}_m30.parquet` is immediately analysis-ready.

Output layout:
  historical_data/cryptohft_agg_liq/{SYM}_m30.parquet
  historical_data/cryptohft_agg_liq/_manifest.json
"""
from __future__ import annotations

import argparse
import concurrent.futures
import io
import json
import sys
import threading
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import boto3
import numpy as np
import pandas as pd
import requests
from botocore.config import Config

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.alt_liq_aggregator import (  # noqa: E402
    _load_env_key,
    fetch_okx_ctval_map,
    format_chft_symbol,
    normalize_liq_events,
)

OUT_DIR = REPO_ROOT / "historical_data" / "cryptohft_agg_liq"
MANIFEST_PATH = OUT_DIR / "_manifest.json"
SUMMARY_PATH = REPO_ROOT / "historical_data" / "coinglass_real_90d" / "backtest_summary.json"

EX_PREFIX_MAP = {
    "binance_futures": "bn",
    "bybit": "byb",
    "okx_futures": "okx",
    "bitget_futures": "bg",
    "aster_futures": "ast",
}
DEFAULT_EXCHANGES = tuple(EX_PREFIX_MAP.keys())
BAR_SEC = 1800
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def _load_syms48() -> list[str]:
    d = json.loads(SUMMARY_PATH.read_text(encoding="utf-8"))
    return [str(s).upper().strip() for s in d["all48_syms"]]


def _build_key_target_map(syms48: list[str], exchanges: tuple[str, ...]) -> dict[str, dict[str, str]]:
    """Map exchange -> {filename_liquidations.parquet[.zst]: base_sym}."""
    out: dict[str, dict[str, str]] = {}
    for ex in exchanges:
        m: dict[str, str] = {}
        for s in syms48:
            base = f"{format_chft_symbol(ex, s)}_liquidations.parquet"
            m[base] = s
            m[f"{base}.zst"] = s
        out[ex] = m
    return out


class S3Pool:
    def __init__(self, api_key: str, max_pool: int = 48) -> None:
        self.api_key = api_key
        self._lock = threading.Lock()
        self.client: Any = None
        self.bucket: str = "cryptohftdata-processed"
        self.max_pool = max_pool
        self.refresh()

    def refresh(self) -> None:
        with self._lock:
            r = requests.post(
                "https://api.cryptohftdata.com/s3-credentials",
                headers={"X-API-Key": self.api_key},
                timeout=20,
            )
            r.raise_for_status()
            p = r.json()
            c = p["credentials"]
            self.bucket = str(p.get("bucket") or "cryptohftdata-processed")
            self.client = boto3.client(
                "s3",
                endpoint_url=p["endpoint"],
                region_name=p.get("region", "auto"),
                aws_access_key_id=c["access_key_id"],
                aws_secret_access_key=c["secret_access_key"],
                aws_session_token=c.get("session_token"),
                config=Config(max_pool_connections=self.max_pool, retries={"max_attempts": 4, "mode": "standard"}),
            )


def _read_pq(raw: bytes) -> pd.DataFrame:
    if raw[:4] == ZSTD_MAGIC:
        import zstandard  # type: ignore
        with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(raw)) as rdr:
            raw = rdr.read()
    return pd.read_parquet(io.BytesIO(raw))


def _load_manifest() -> dict[str, Any]:
    if MANIFEST_PATH.exists():
        try:
            return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"done_hours": {}, "updated_utc": None, "total_bars_written": 0}


def _save_manifest(mf: dict[str, Any]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    mf["updated_utc"] = datetime.now(timezone.utc).isoformat()
    tmp = MANIFEST_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(mf, indent=2), encoding="utf-8")
    tmp.replace(MANIFEST_PATH)


def merge_symbol_parquet(sym: str, new_df: pd.DataFrame) -> int:
    """Append/merge new 30m aggregated rows into `{SYM}_m30.parquet` atomically, deduping on `ts`."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    fp = OUT_DIR / f"{sym}_m30.parquet"
    cols = ["ts", "short_liq_usd", "long_liq_usd", "ex_count"]
    for pfx in EX_PREFIX_MAP.values():
        cols.extend([f"{pfx}_short_usd", f"{pfx}_long_usd"])

    if new_df is None or len(new_df) == 0:
        return 0
    for c in cols:
        if c not in new_df.columns:
            new_df[c] = 0.0 if c not in ("ts", "ex_count") else 0
    new_df = new_df[cols].copy()
    new_df["ts"] = new_df["ts"].astype("int64")

    if fp.exists():
        old_df = pd.read_parquet(fp)
        # Preserve any attached OHLCV/funding columns if already present
        extra_cols = [c for c in old_df.columns if c not in cols]
        for c in cols:
            if c not in old_df.columns:
                old_df[c] = 0.0 if c not in ("ts", "ex_count") else 0
        # For overlapping timestamps, keep the NEW exchange sums (latest dump wins) while retaining extra cols
        if extra_cols:
            extras = old_df[["ts"] + extra_cols].drop_duplicates(subset=["ts"], keep="last")
            comb = pd.concat([old_df[cols], new_df], ignore_index=True)
            comb = comb.drop_duplicates(subset=["ts"], keep="last").sort_values("ts").reset_index(drop=True)
            comb = comb.merge(extras, on="ts", how="left")
        else:
            comb = pd.concat([old_df[cols], new_df], ignore_index=True)
            comb = comb.drop_duplicates(subset=["ts"], keep="last").sort_values("ts").reset_index(drop=True)
    else:
        comb = new_df.drop_duplicates(subset=["ts"], keep="last").sort_values("ts").reset_index(drop=True)

    # Recompute totals & ex_count strictly from per-exchange columns (impossible to double-count on re-run!)
    s_cols = [f"{p}_short_usd" for p in EX_PREFIX_MAP.values()]
    l_cols = [f"{p}_long_usd" for p in EX_PREFIX_MAP.values()]
    comb[s_cols + l_cols] = comb[s_cols + l_cols].fillna(0.0)
    comb["short_liq_usd"] = comb[s_cols].sum(axis=1)
    comb["long_liq_usd"] = comb[l_cols].sum(axis=1)
    ex_hit = np.zeros(len(comb), dtype="int32")
    for p in EX_PREFIX_MAP.values():
        ex_hit += ((comb[f"{p}_short_usd"] + comb[f"{p}_long_usd"]) > 0).astype("int32").to_numpy()
    comb["ex_count"] = ex_hit

    tmp = fp.with_suffix(".parquet.tmp")
    comb.to_parquet(tmp, index=False)
    tmp.replace(fp)
    return len(comb)


def merge_hour_batch_into_frames(
    sym_frames: dict[str, dict[int, dict[str, float]]],
    sym: str,
    ex_pfx: str,
    norm_df: pd.DataFrame,
) -> None:
    d = sym_frames[sym]
    for ts_i, s_u, l_u in zip(norm_df["ts"], norm_df["short_liq_usd"], norm_df["long_liq_usd"]):
        rec = d.setdefault(int(ts_i), {})
        rec[f"{ex_pfx}_short_usd"] = rec.get(f"{ex_pfx}_short_usd", 0.0) + float(s_u)
        rec[f"{ex_pfx}_long_usd"] = rec.get(f"{ex_pfx}_long_usd", 0.0) + float(l_u)


def _fetch_one_s3_key(pool: S3Pool, key: str) -> tuple[str, bytes | None]:
    """Fetch an S3 key, distinguishing missing objects from transient failures.

    Returns ("OK", raw_bytes), ("NOT_FOUND", None), or ("ERROR", None).
    """
    for att in range(5):
        try:
            obj = pool.client.get_object(Bucket=pool.bucket, Key=key)
            return ("OK", obj["Body"].read())
        except Exception as e:
            msg = str(e)
            if "NoSuchKey" in msg or "404" in msg:
                return ("NOT_FOUND", None)
            if "ExpiredToken" in msg or "InvalidAccessKeyId" in msg:
                pool.refresh()
            elif att == 4:
                return ("ERROR", None)
            time.sleep(min(8.0, 0.4 * (2 ** att)))
    return ("ERROR", None)


def _list_hour_matches(pool: S3Pool, ex: str, hour_tag: str, targets: dict[str, str]) -> list[tuple[str, str]]:
    """Return list of (s3_key, base_sym) for matching liquidation Parquets (`.parquet` and `.parquet.zst`) inside `{ex}/{hour_tag}/`."""
    pref = f"{ex}/{hour_tag}/"
    out: list[tuple[str, str]] = []
    token = None
    for _ in range(30):
        kw: dict[str, Any] = {"Bucket": pool.bucket, "Prefix": pref, "MaxKeys": 1000}
        if token:
            kw["ContinuationToken"] = token
        resp = pool.client.list_objects_v2(**kw)
        for o in resp.get("Contents") or []:
            k = o["Key"]
            fn = k.rsplit("/", 1)[-1]
            sym = targets.get(fn)
            if sym is None and fn.endswith(".zst"):
                sym = targets.get(fn[:-4])
            if sym is not None:
                out.append((k, sym))
        if not resp.get("IsTruncated"):
            break
        token = resp.get("NextContinuationToken")
    return out


def dump_range(
    start_dt: datetime,
    end_dt: datetime,
    *,
    exchanges: tuple[str, ...] = DEFAULT_EXCHANGES,
    workers: int = 28,
    flush_hours: int = 24,
    force: bool = False,
) -> None:
    api_key = _load_env_key("CRYPTOHFTDATA_API_KEY")
    if not api_key:
        raise SystemExit("CRYPTOHFTDATA_API_KEY missing in .env")
    syms48 = _load_syms48()
    target_map = _build_key_target_map(syms48, exchanges)
    okx_ct = fetch_okx_ctval_map()
    pool = S3Pool(api_key=api_key, max_pool=max(32, workers + 16))
    mf = _load_manifest()
    done_hours: dict[str, list[str]] = mf.setdefault("done_hours", {})
    done_sets = {ex: set(done_hours.get(ex) or []) for ex in exchanges}

    # Build ordered list of complete UTC hours from start_dt -> end_dt (inclusive of start, exclusive of end)
    hours: list[str] = []
    cur = start_dt.replace(minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    end_c = end_dt.replace(minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    while cur < end_c:
        hours.append(cur.strftime("%Y-%m-%d/%H"))
        cur += timedelta(hours=1)
    # Process NEWEST first? No — flush by day cleanly from newest->oldest so parity window completes immediately!
    hours.reverse()

    todo = [(ex, h) for h in hours for ex in exchanges if force or (h not in done_sets[ex])]
    print(f"[DUMP] syms=48 ex={len(exchanges)} total_hours={len(hours)} todo_ex_hours={len(todo)} (skipped={len(hours)*len(exchanges)-len(todo)}) workers={workers}", flush=True)
    if not todo:
        print("[DUMP] Everything already up to date!", flush=True)
        return

    t0 = time.monotonic()
    completed_pairs = 0
    files_dl = 0
    sym_frames: dict[str, dict[int, dict[str, float]]] = defaultdict(dict)
    pending_hour_tags: dict[str, list[str]] = defaultdict(list)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex_pool:
        # Process in chunks of `flush_hours` UTC hours (i.e. `flush_hours * len(exchanges)` tasks)
        chunk_sz = max(1, flush_hours * len(exchanges))
        for ci in range(0, len(todo), chunk_sz):
            batch = todo[ci:ci + chunk_sz]
            # Step 1: parallel S3 list_objects_v2 across the batch (skips 100% of 404s!)
            list_futs = {
                ex_pool.submit(_list_hour_matches, pool, ex, h, target_map[ex]): (ex, h)
                for ex, h in batch
            }
            dl_jobs: list[tuple[str, str, str, str]] = []  # (ex, h, s3_key, base_sym)
            for fut in concurrent.futures.as_completed(list_futs):
                ex, h = list_futs[fut]
                try:
                    hits = fut.result()
                except Exception as e:
                    print(f"  WARN list {ex}/{h}: {e}", flush=True)
                    continue
                for s3k, bsym in hits:
                    dl_jobs.append((ex, h, s3k, bsym))
                pending_hour_tags[ex].append(h)

            # Step 2: parallel download of ONLY matched target files
            failed_pairs: set[tuple[str, str]] = set()
            dl_futs = {
                ex_pool.submit(_fetch_one_s3_key, pool, s3k): (ex, h, s3k, bsym)
                for ex, h, s3k, bsym in dl_jobs
            }
            ok_files = 0
            err_files = 0
            for fut in concurrent.futures.as_completed(dl_futs):
                ex, h, s3k, bsym = dl_futs[fut]
                try:
                    status, raw = fut.result()
                except Exception as e:
                    print(f"  WARN dl_exc {s3k}: {e}", flush=True)
                    failed_pairs.add((ex, h))
                    err_files += 1
                    continue
                if status == "NOT_FOUND":
                    continue
                if status != "OK" or not raw:
                    print(f"  WARN dl_fail {s3k} (hour {ex}/{h} will retry on next run)", flush=True)
                    failed_pairs.add((ex, h))
                    err_files += 1
                    continue
                ok_files += 1
                try:
                    df_r = _read_pq(raw)
                    ct_v = okx_ct.get(format_chft_symbol(ex, bsym), 1.0) if ex == "okx_futures" else 1.0
                    norm = normalize_liq_events(df_r, ex, ct_val=ct_v, bar_sec=BAR_SEC)
                    if len(norm):
                        merge_hour_batch_into_frames(sym_frames, bsym, EX_PREFIX_MAP[ex], norm)
                except Exception as e:
                    print(f"  WARN parse {s3k}: {e} (hour {ex}/{h} will retry on next run)", flush=True)
                    failed_pairs.add((ex, h))
                    err_files += 1

            # Ensure only completely succeeded hours are marked done in manifest (failed hours retry automatically!)
            files_dl += ok_files
            completed_pairs += len(batch)

            # Step 3: atomic flush of all updated symbols + manifest
            n_syms_w = 0
            for sym, ts_map in sym_frames.items():
                if not ts_map:
                    continue
                rows = [{"ts": t, **vals} for t, vals in ts_map.items()]
                merge_symbol_parquet(sym, pd.DataFrame(rows))
                n_syms_w += 1
            sym_frames.clear()
            for ex, hs in pending_hour_tags.items():
                good_hs = [h for h in hs if (ex, h) not in failed_pairs]
                if good_hs:
                    done_sets[ex].update(good_hs)
                    done_hours[ex] = sorted(done_sets[ex])
            pending_hour_tags.clear()
            _save_manifest(mf)
            dt_s = time.monotonic() - t0
            rate = completed_pairs / max(0.1, dt_s)
            eta = (len(todo) - completed_pairs) / max(0.01, rate)
            err_tag = f" | fail_hrs={len(failed_pairs)}" if failed_pairs else ""
            print(
                f"  [CHUNK] {completed_pairs:5d}/{len(todo)} ex-hrs | files={files_dl:6d} | syms_upd={n_syms_w:2d}{err_tag} | "
                f"{dt_s:5.1f}s ({rate:4.1f} ex-hr/s, ETA {eta/60:4.1f}m)",
                flush=True,
            )


def _fapi_get_json(sess: requests.Session, url: str, params: dict[str, Any]) -> Any:
    for att in range(6):
        time.sleep(0.18)
        try:
            r = sess.get(url, params=params, timeout=15)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 418, 502, 503, 504):
                ra = r.headers.get("Retry-After")
                wait = float(ra) if (ra and ra.isdigit()) else min(45.0, 2.5 * (att + 1))
                time.sleep(wait)
                continue
            return None
        except Exception:
            if att == 5:
                return None
            time.sleep(1.5 * (att + 1))
    return None


def attach_binance_ohlcv_and_funding(days_back: int = 560) -> None:
    """Attach Binance USDT-M 30m OHLCV + funding bps on a strict continuous 1800s grid onto `{SYM}_m30.parquet`."""
    syms48 = _load_syms48()
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - days_back * 86400 * 1000
    sess = requests.Session()
    ok = 0
    for sym in syms48:
        fp = OUT_DIR / f"{sym}_m30.parquet"
        if not fp.exists():
            continue
        df = pd.read_parquet(fp)
        if len(df) == 0:
            continue
        t_min = int(df["ts"].min()) * 1000
        t_max = (int(df["ts"].max()) + 1800) * 1000
        cur = max(start_ms, t_min)
        krows = []
        try:
            while cur < t_max:
                arr = _fapi_get_json(
                    sess,
                    "https://fapi.binance.com/fapi/v1/klines",
                    {"symbol": f"{sym}USDT", "interval": "30m", "startTime": cur, "endTime": t_max, "limit": 1500},
                )
                if not isinstance(arr, list) or not arr:
                    break
                for k in arr:
                    krows.append((int(k[0]) // 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[7])))
                last_t = int(arr[-1][0])
                if last_t <= cur:
                    break
                cur = last_t + 1800 * 1000
            if not krows:
                continue
            kdf = pd.DataFrame(krows, columns=["ts", "open", "high", "low", "close", "qvol"]).drop_duplicates("ts", keep="last").sort_values("ts")
            # Funding rates (<=1000 per call, 8h steps; start 16h early so zero leading NaNs)
            frows = []
            fc = max(start_ms, t_min) - 16 * 3600 * 1000
            while fc < t_max:
                farr = _fapi_get_json(
                    sess,
                    "https://fapi.binance.com/fapi/v1/fundingRate",
                    {"symbol": f"{sym}USDT", "startTime": fc, "endTime": t_max, "limit": 1000},
                )
                if not isinstance(farr, list) or not farr:
                    break
                for f in farr:
                    frows.append((int(f["fundingTime"]) // 1000, float(f["fundingRate"]) * 10000.0))
                lf = int(farr[-1]["fundingTime"])
                if lf <= fc:
                    break
                fc = lf + 1
            # Strict dense 30m grid from klines left-joined with liquidation sums (0 where no liq event!)
            g_min = (int(kdf["ts"].min()) // BAR_SEC) * BAR_SEC
            g_max = (int(kdf["ts"].max()) // BAR_SEC) * BAR_SEC
            grid = pd.DataFrame({"ts": np.arange(g_min, g_max + BAR_SEC, BAR_SEC, dtype="int64")})
            liq_cols = [c for c in df.columns if c not in ("open", "high", "low", "close", "qvol", "fund_bp")]
            merged = grid.merge(kdf, on="ts", how="left").merge(df[liq_cols], on="ts", how="left").sort_values("ts").reset_index(drop=True)
            k_miss = int(merged["close"].isna().sum())
            if k_miss > 0:
                print(f"  WARN ohlcv_gap {sym}: {k_miss} missing 30m klines in [{g_min},{g_max}]", flush=True)
            for c in liq_cols:
                if c != "ts":
                    merged[c] = merged[c].fillna(0.0)
            merged["ex_count"] = merged["ex_count"].astype(int)
            if frows:
                fdf = pd.DataFrame(frows, columns=["fts", "fund_bp"]).drop_duplicates("fts").sort_values("fts")
                merged = pd.merge_asof(merged.sort_values("ts"), fdf, left_on="ts", right_on="fts", direction="backward").drop(columns=["fts"])
            else:
                merged["fund_bp"] = np.nan
            tmp = fp.with_suffix(".parquet.tmp")
            merged.to_parquet(tmp, index=False)
            tmp.replace(fp)
            ok += 1
        except Exception as e:
            print(f"  WARN ohlcv {sym}: {e}", flush=True)
    print(f"[OHLCV+FUND] attached {ok}/{len(syms48)} symbols", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description="Resumable S3 48-asset CryptoHFTData liquidation dumper")
    ap.add_argument("--start", default="", help="Start UTC ISO (default: 2025-07-01T00:00:00Z or --days)")
    ap.add_argument("--end", default="", help="End UTC ISO (default: now - 1h)")
    ap.add_argument("--days", type=int, default=0, help="If >0, override --start to end - days")
    ap.add_argument("--workers", type=int, default=28)
    ap.add_argument("--flush-hours", type=int, default=24)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--attach-ohlcv", action="store_true")
    ap.add_argument("--ohlcv-only", action="store_true")
    args = ap.parse_args()

    if args.ohlcv_only:
        attach_binance_ohlcv_and_funding()
        return

    end_dt = (
        datetime.fromisoformat(args.end.replace("Z", "+00:00")).astimezone(timezone.utc)
        if args.end else (datetime.now(timezone.utc) - timedelta(hours=1))
    )
    if args.days > 0:
        start_dt = end_dt - timedelta(days=args.days)
    elif args.start:
        start_dt = datetime.fromisoformat(args.start.replace("Z", "+00:00")).astimezone(timezone.utc)
    else:
        start_dt = datetime(2025, 7, 1, 0, 0, tzinfo=timezone.utc)

    dump_range(start_dt, end_dt, workers=args.workers, flush_hours=args.flush_hours, force=args.force)
    if args.attach_ohlcv:
        attach_binance_ohlcv_and_funding()


if __name__ == "__main__":
    main()
