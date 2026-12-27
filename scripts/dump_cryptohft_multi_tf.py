"""Unified All-Asset Multi-Timeframe (5M / 15M / 30M / 1H / 4H) CryptoHFT + Binance Pipeline.

Builds continuous, live-parity market datasets across Crypto, Commodities, Indices/Equities, and Forex:
  1. Universe (`universe.json`):
     - CRYPTO: Active Binance USDT Perpetuals >= min_crypto_vol (default $2M/24h) + all 48 `:3058` core assets
     - COMMODITY: All Binance Commodity perps (XAU, XAG, CL, BZ, NATGAS, XPT, XPD, COPPER) + PAXG + Lighter BRENTOIL
     - INDEX_EQUITY: Active Binance Index/Equity/PreMarket perps >= min_tradfi_vol (default $0.2M/24h)
     - FOREX: Binance FX (USDBRL) + Lighter CryptoHFT FX (EURUSD, GBPUSD, USDJPY, AUDUSD, NZDUSD, USDCAD, USDCHF)
  2. Native 5M Base Layer (`historical_data/cryptohft_agg_liq/5M/{SYM}.parquet`):
     - Binance Futures 5m OHLCV + taker buy/sell delta + mark_close + prem_*_bp + 5m OI & L/S metrics + Spot OHLCV/delta
       from `data.binance.vision` CDN + live `fapi.binance.com` / `api.binance.com` tail (zero schema mismatch vs live :3058)
     - CryptoHFTData S3 `open_interest` fallback where Binance Vision metrics are absent (e.g., pre-listing / gaps)
     - CryptoHFTData S3 5-exchange forced liquidations (`binance_futures`, `bybit`, `okx_futures`, `bitget_futures`, `aster_futures`)
       aggregated natively at 300s (`5M`), using live OKX `ctVal` multipliers and transparent Zstd decompression
     - Lighter FX (`trades`, `open_interest`, `mark_price`) aggregated natively at 300s (`5M`)
  3. Deterministic Rollup (`15M`, `30M`, `1H`, `4H`):
     - Every higher timeframe is derived identically from native `5M` base bars (`open=first`, `high=max`, `low=min`,
       `close=last`, volumes/liqs/trades=`sum`, `oi/ls/mark/prem/spot_close/fund_bp`=`last`, `basis_bp` recomputed).

Resumable via manifests (`_manifest_binance.json`, `_manifest_s3_liq.json`, `_manifest_lighter.json`).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import io
import json
import sys
import threading
import time
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import boto3
import numpy as np
import pandas as pd
import requests
import urllib3
from botocore.config import Config
from requests.adapters import HTTPAdapter

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.alt_liq_aggregator import (  # noqa: E402
    _load_env_key,
    fetch_okx_ctval_map,
    format_chft_symbol,
    normalize_liq_events,
)

OUT_ROOT = REPO_ROOT / "historical_data" / "cryptohft_agg_liq"
STAGE_RAW = OUT_ROOT / "_stage_5m"
STAGE_LIQ_PARTS = STAGE_RAW / "liq_chunks"
UNIVERSE_PATH = OUT_ROOT / "universe.json"
MANIFEST_BINANCE = OUT_ROOT / "_manifest_binance.json"
MANIFEST_LIQ = OUT_ROOT / "_manifest_s3_liq.json"
MANIFEST_LIGHTER = OUT_ROOT / "_manifest_lighter.json"
RUNTIME_SUMMARY = REPO_ROOT / "coinglass_live_3058" / "data" / "runtime" / "backtest_summary.json"

VISION = "https://data.binance.vision/data"
FAPI = "https://fapi.binance.com"
SAPI = "https://api.binance.com"

EX_PREFIX_MAP = {
    "binance_futures": "bn",
    "bybit": "byb",
    "okx_futures": "okx",
    "bitget_futures": "bg",
    "aster_futures": "ast",
}
DEFAULT_EXCHANGES = tuple(EX_PREFIX_MAP.keys())
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
BAR_5M = 300
ROLLUP_TFS: tuple[tuple[str, int], ...] = (
    ("15M", 900),
    ("30M", 1800),
    ("1H", 3600),
    ("4H", 14400),
)
LIGHTER_FX_SYMS: tuple[tuple[str, str], ...] = (
    ("EURUSD", "FOREX"),
    ("GBPUSD", "FOREX"),
    ("USDJPY", "FOREX"),
    ("AUDUSD", "FOREX"),
    ("NZDUSD", "FOREX"),
    ("USDCAD", "FOREX"),
    ("USDCHF", "FOREX"),
    ("BRENTOIL", "COMMODITY"),
)

_THREAD_LOCAL = threading.local()
_FAPI_LOCK = threading.Lock()
_LAST_FAPI_T = 0.0


def _http_sess(pool: int = 64) -> requests.Session:
    s = getattr(_THREAD_LOCAL, "sess", None)
    if s is None:
        s = requests.Session()
        ad = HTTPAdapter(pool_connections=pool, pool_maxsize=pool)
        s.mount("https://", ad)
        _THREAD_LOCAL.sess = s
    return s


def _load_json(path: Path, default: Any) -> Any:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def _save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def _atomic_to_parquet(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".parquet.tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(path)


def _core48_syms() -> set[str]:
    if RUNTIME_SUMMARY.exists():
        try:
            d = json.loads(RUNTIME_SUMMARY.read_text(encoding="utf-8"))
            return {str(s).upper().strip() for s in d.get("all48_syms") or []}
        except Exception:
            pass
    return set()


def build_universe(
    *,
    min_crypto_vol_usd: float = 2_000_000.0,
    min_tradfi_vol_usd: float = 200_000.0,
    save: bool = True,
) -> dict[str, Any]:
    """Build multi-class asset universe across Crypto, Commodities, Indices/Equities, and Forex."""
    core48 = _core48_syms()
    ei = requests.get(f"{FAPI}/fapi/v1/exchangeInfo", timeout=20).json()
    tk = {r["symbol"]: float(r.get("quoteVolume") or 0.0) for r in requests.get(f"{FAPI}/fapi/v1/ticker/24hr", timeout=20).json()}
    try:
        spot_ei = requests.get(f"{SAPI}/api/v3/exchangeInfo", timeout=20).json()
        spot_pairs = {s["symbol"] for s in spot_ei.get("symbols", []) if s.get("quoteAsset") == "USDT" and s.get("status") == "TRADING"}
    except Exception:
        spot_pairs = set()

    assets: dict[str, dict[str, Any]] = {}
    for s in ei.get("symbols", []):
        if s.get("quoteAsset") != "USDT" or s.get("status") != "TRADING":
            continue
        if s.get("contractType") not in ("PERPETUAL", "TRADIFI_PERPETUAL"):
            continue
        pair = s["symbol"]
        sym = pair[:-4]  # strip USDT
        utype = str(s.get("underlyingType") or "COIN").upper()
        vol24 = tk.get(pair, 0.0)
        onboard_ms = int(s.get("onboardDate") or 0)

        if utype == "COIN":
            if sym in ("PAXG",):
                aclass = "COMMODITY"
            else:
                aclass = "CRYPTO"
            keep = (sym in core48) or (vol24 >= min_crypto_vol_usd)
        elif utype == "COMMODITY":
            aclass = "COMMODITY"
            keep = True
        elif utype == "FX":
            aclass = "FOREX"
            keep = True
        else:
            aclass = "INDEX_EQUITY"
            keep = (sym in core48) or (vol24 >= min_tradfi_vol_usd)

        if not keep:
            continue
        assets[sym] = {
            "sym": sym,
            "asset_class": aclass,
            "source": "binance_futures",
            "binance_pair": pair,
            "spot_pair": pair if pair in spot_pairs else None,
            "lighter_sym": None,
            "vol24_usd": round(vol24, 1),
            "onboard_ts": onboard_ms // 1000,
        }

    # Add Lighter Forex & Brent Oil (crypto-native zero-CG FX/commodity perps on CryptoHFTData)
    for lsym, aclass in LIGHTER_FX_SYMS:
        if lsym not in assets:
            assets[lsym] = {
                "sym": lsym,
                "asset_class": aclass,
                "source": "lighter",
                "binance_pair": None,
                "spot_pair": None,
                "lighter_sym": lsym,
                "vol24_usd": None,
                "onboard_ts": int(datetime(2026, 4, 1, tzinfo=timezone.utc).timestamp()),
            }

    counts: dict[str, int] = defaultdict(int)
    for a in assets.values():
        counts[a["asset_class"]] += 1

    doc = {
        "updated_utc": datetime.now(timezone.utc).isoformat(),
        "total": len(assets),
        "counts": dict(sorted(counts.items())),
        "assets": dict(sorted(assets.items())),
    }
    if save:
        _save_json(UNIVERSE_PATH, doc)
    print(f"[UNIVERSE] total={doc['total']} counts={doc['counts']}", flush=True)
    return doc


# -------------------- Stage 1: Binance Vision + FAPI Tail (5M Base) --------------------

def _dl_zip_csv(url: str, *, header: int | None = 0) -> pd.DataFrame | None:
    sess = _http_sess()
    for att in range(3):
        try:
            r = sess.get(url, timeout=20)
            if r.status_code == 404:
                return None
            if r.status_code == 200:
                with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
                    nm = zf.namelist()[0]
                    return pd.read_csv(zf.open(nm), header=header)
            if r.status_code in (429, 500, 502, 503):
                time.sleep(0.5 * (att + 1))
        except Exception:
            time.sleep(0.3 * (att + 1))
    return None


def _norm_ts_sec(arr: pd.Series) -> np.ndarray:
    v = pd.to_numeric(arr, errors="coerce").fillna(0).to_numpy(dtype="int64")
    return np.where(
        v > 10**17,
        v // 1_000_000_000,
        np.where(v > 10**14, v // 1_000_000, np.where(v > 10**11, v // 1_000, v)),
    )


def _month_day_tags(start_d: date, end_d: date) -> tuple[list[str], list[str]]:
    """Use monthly ZIPs for closed prior months, and daily ZIPs for current month through yesterday."""
    today = datetime.now(timezone.utc).date()
    cur_month_start = date(today.year, today.month, 1)
    months: list[str] = []
    y, m = start_d.year, start_d.month
    while date(y, m, 1) < cur_month_start:
        months.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1
    days: list[str] = []
    d = max(start_d, cur_month_start)
    end_excl = min(end_d + timedelta(days=1), today)
    while d < end_excl:
        days.append(d.strftime("%Y-%m-%d"))
        d += timedelta(days=1)
    return months, days


def _fetch_binance_kline_df(pair: str, subpath: str, months: list[str], days: list[str], *, spot: bool = False) -> pd.DataFrame | None:
    """Download monthly+daily 5m ZIPs for klines / markPriceKlines / premiumIndexKlines / spot."""
    cols = [
        "open_time", "open", "high", "low", "close", "volume", "close_time",
        "quote_volume", "count", "taker_buy_volume", "taker_buy_quote_volume", "ignore",
    ]
    urls: list[str] = []
    base = f"{VISION}/spot" if spot else f"{VISION}/futures/um"
    for mo in months:
        urls.append(f"{base}/monthly/{subpath}/{pair}/5m/{pair}-5m-{mo}.zip")
    for dy in days:
        urls.append(f"{base}/daily/{subpath}/{pair}/5m/{pair}-5m-{dy}.zip")

    frames: list[pd.DataFrame] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as kp:
        for df in kp.map(lambda u: _dl_zip_csv(u, header=None if spot else 0), urls):
            if df is None or df.empty:
                continue
            if spot:
                if df.shape[1] < 11:
                    continue
                df.columns = cols[:df.shape[1]]
            elif "open_time" not in df.columns:
                if df.shape[1] >= 11:
                    df.columns = cols[:df.shape[1]]
                else:
                    continue
            if str(df["open_time"].iloc[0]).isalpha():
                df = df[pd.to_numeric(df["open_time"], errors="coerce").notna()].copy()
            if df.empty:
                continue
            frames.append(df)
    if not frames:
        return None
    all_df = pd.concat(frames, ignore_index=True)
    ts = (_norm_ts_sec(all_df["open_time"]) // BAR_5M) * BAR_5M
    all_df["ts"] = ts
    for c in ("open", "high", "low", "close", "quote_volume", "taker_buy_quote_volume", "count"):
        if c in all_df.columns:
            all_df[c] = pd.to_numeric(all_df[c], errors="coerce")
    return all_df.drop_duplicates("ts", keep="last").sort_values("ts").reset_index(drop=True)


def _fetch_vision_metrics_5m(pair: str, start_d: date, end_d: date) -> pd.DataFrame | None:
    """Binance Vision provides daily metrics ZIPs (`sum_open_interest`, `sum_open_interest_value`, L/S)."""
    today = datetime.now(timezone.utc).date()
    end_excl = min(end_d + timedelta(days=1), today)
    urls = []
    d = start_d
    while d < end_excl:
        urls.append(f"{VISION}/futures/um/daily/metrics/{pair}/{pair}-metrics-{d.strftime('%Y-%m-%d')}.zip")
        d += timedelta(days=1)
    frames = []
    # Fast thread-bounded fetch inside symbol worker using shared keep-alive session pool
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as mp:
        for df in mp.map(lambda u: _dl_zip_csv(u, header=0), urls):
            if df is not None and not df.empty and "create_time" in df.columns:
                frames.append(df)
    if not frames:
        return None
    raw = pd.concat(frames, ignore_index=True)
    ct = pd.to_datetime(raw["create_time"], utc=True, errors="coerce")
    ct_sec = ct.dt.as_unit("s").astype("int64")
    raw["ts"] = (ct_sec // BAR_5M) * BAR_5M
    out = pd.DataFrame({
        "ts": raw["ts"],
        "oi_coin": pd.to_numeric(raw.get("sum_open_interest"), errors="coerce"),
        "oi_usd": pd.to_numeric(raw.get("sum_open_interest_value"), errors="coerce"),
        "top_ls": pd.to_numeric(raw.get("sum_toptrader_long_short_ratio"), errors="coerce"),
        "global_ls": pd.to_numeric(raw.get("count_long_short_ratio"), errors="coerce"),
        "taker_ls": pd.to_numeric(raw.get("sum_taker_long_short_vol_ratio"), errors="coerce"),
    }).dropna(subset=["ts"]).drop_duplicates("ts", keep="last").sort_values("ts").reset_index(drop=True)
    return out


def _fapi_get(base: str, path: str, params: dict[str, Any]) -> Any:
    global _LAST_FAPI_T
    sess = _http_sess()
    for att in range(5):
        with _FAPI_LOCK:
            wait = 0.11 - (time.monotonic() - _LAST_FAPI_T)
            if wait > 0:
                time.sleep(wait)
            _LAST_FAPI_T = time.monotonic()
        try:
            r = sess.get(f"{base}{path}", params=params, timeout=15)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (400, 404):
                return None
            if r.status_code in (429, 418, 502, 503):
                ra = r.headers.get("Retry-After")
                time.sleep(float(ra) if (ra and ra.isdigit()) else min(30.0, 2.0 * (att + 1)))
                continue
            return None
        except Exception:
            time.sleep(1.0 * (att + 1))
    return None


def _fetch_fapi_tail_and_funding(pair: str, has_spot: bool, start_ms: int, end_ms: int) -> dict[str, pd.DataFrame]:
    """Fetch recent ~48h 5m klines/mark/prem/OI + full-range fundingRate via Binance REST (same live endpoints as :3058)."""
    out: dict[str, pd.DataFrame] = {}
    tail_ms = max(start_ms, end_ms - 3 * 86400 * 1000)

    def _kl(base: str, path: str, p: str) -> list[list[Any]]:
        rows: list[list[Any]] = []
        cur = tail_ms
        while cur < end_ms:
            arr = _fapi_get(base, path, {"symbol": p, "interval": "5m", "startTime": cur, "endTime": end_ms, "limit": 1500 if base == FAPI else 1000})
            if not isinstance(arr, list) or not arr:
                break
            rows.extend(arr)
            lt = int(arr[-1][0])
            if lt <= cur:
                break
            cur = lt + BAR_5M * 1000
        return rows

    k_fut = _kl(FAPI, "/fapi/v1/klines", pair)
    if k_fut:
        out["fut_tail"] = pd.DataFrame([
            (int(k[0]) // 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[7]), float(k[10]), max(0.0, float(k[7]) - float(k[10])), 2 * float(k[10]) - float(k[7]), int(k[8]))
            for k in k_fut
        ], columns=["ts", "open", "high", "low", "close", "qvol", "fut_bv_usd", "fut_sv_usd", "fut_delta_usd", "fut_trades"])

    k_mk = _kl(FAPI, "/fapi/v1/markPriceKlines", pair)
    if k_mk:
        out["mark_tail"] = pd.DataFrame([(int(k[0]) // 1000, float(k[4])) for k in k_mk], columns=["ts", "mark_close"])

    k_pr = _kl(FAPI, "/fapi/v1/premiumIndexKlines", pair)
    if k_pr:
        out["prem_tail"] = pd.DataFrame([
            (int(k[0]) // 1000, float(k[1]) * 10000.0, float(k[2]) * 10000.0, float(k[3]) * 10000.0, float(k[4]) * 10000.0)
            for k in k_pr
        ], columns=["ts", "prem_open_bp", "prem_high_bp", "prem_low_bp", "prem_close_bp"])

    if has_spot:
        k_sp = _kl(SAPI, "/api/v3/klines", pair)
        if k_sp:
            out["spot_tail"] = pd.DataFrame([
                (int(k[0]) // 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[7]), float(k[10]), max(0.0, float(k[7]) - float(k[10])), 2 * float(k[10]) - float(k[7]), int(k[8]))
                for k in k_sp
            ], columns=["ts", "spot_open", "spot_high", "spot_low", "spot_close", "spot_qvol", "spot_bv_usd", "spot_sv_usd", "spot_delta_usd", "spot_trades"])

    # Live 5m OI + L/S last ~48h (up to 500 bars = 41.6h)
    oi_arr = _fapi_get(FAPI, "/futures/data/openInterestHist", {"symbol": pair, "period": "5m", "limit": 500})
    if isinstance(oi_arr, list) and oi_arr:
        oi_df = pd.DataFrame([
            ((int(x["timestamp"]) // 1000 // BAR_5M) * BAR_5M, float(x["sumOpenInterest"]), float(x["sumOpenInterestValue"]))
            for x in oi_arr
        ], columns=["ts", "oi_coin", "oi_usd"]).drop_duplicates("ts", keep="last")
        tls = _fapi_get(FAPI, "/futures/data/topLongShortPositionRatio", {"symbol": pair, "period": "5m", "limit": 500})
        if isinstance(tls, list) and tls:
            oi_df = oi_df.merge(pd.DataFrame([((int(x["timestamp"]) // 1000 // BAR_5M) * BAR_5M, float(x["longShortRatio"])) for x in tls], columns=["ts", "top_ls"]).drop_duplicates("ts", keep="last"), on="ts", how="left")
        gls = _fapi_get(FAPI, "/futures/data/globalLongShortAccountRatio", {"symbol": pair, "period": "5m", "limit": 500})
        if isinstance(gls, list) and gls:
            oi_df = oi_df.merge(pd.DataFrame([((int(x["timestamp"]) // 1000 // BAR_5M) * BAR_5M, float(x["longShortRatio"])) for x in gls], columns=["ts", "global_ls"]).drop_duplicates("ts", keep="last"), on="ts", how="left")
        tkr = _fapi_get(FAPI, "/futures/data/takerlongshortRatio", {"symbol": pair, "period": "5m", "limit": 500})
        if isinstance(tkr, list) and tkr:
            oi_df = oi_df.merge(pd.DataFrame([((int(x["timestamp"]) // 1000 // BAR_5M) * BAR_5M, float(x["buySellRatio"])) for x in tkr], columns=["ts", "taker_ls"]).drop_duplicates("ts", keep="last"), on="ts", how="left")
        out["oi_tail"] = oi_df

    # Full-range 8h settled funding rates (~2 requests total!)
    frows = []
    fc = start_ms - 16 * 3600 * 1000
    while fc < end_ms:
        farr = _fapi_get(FAPI, "/fapi/v1/fundingRate", {"symbol": pair, "startTime": fc, "endTime": end_ms, "limit": 1000})
        if not isinstance(farr, list) or not farr:
            break
        for f in farr:
            frows.append((int(f["fundingTime"]) // 1000, float(f["fundingRate"]) * 10000.0))
        lf = int(farr[-1]["fundingTime"])
        if lf <= fc:
            break
        fc = lf + 1
    if frows:
        out["fund"] = pd.DataFrame(frows, columns=["fts", "fund_bp"]).drop_duplicates("fts", keep="last").sort_values("fts")
    return out


def _merge_prefer_new(base: pd.DataFrame, add: pd.DataFrame | None) -> pd.DataFrame:
    if add is None or add.empty:
        return base
    add = add.drop_duplicates("ts", keep="last")
    add_cols = [c for c in add.columns if c != "ts"]
    m = base.merge(add, on="ts", how="left", suffixes=("", "__n"))
    for c in add_cols:
        nc = f"{c}__n"
        if nc in m.columns:
            m[c] = m[nc].combine_first(m[c])
            m = m.drop(columns=[nc])
    return m


def _build_one_binance_5m(item: dict[str, Any], start_dt: datetime, end_dt: datetime, *, include_spot: bool = True, skip_metrics: bool = False) -> dict[str, Any]:
    sym = item["sym"]
    pair = item["binance_pair"]
    has_spot = include_spot and bool(item.get("spot_pair"))
    onboard_d = datetime.fromtimestamp(max(int(start_dt.timestamp()), int(item.get("onboard_ts") or 0)), tz=timezone.utc).date()
    start_d = max(start_dt.date(), onboard_d)
    end_d = end_dt.date()
    months, days = _month_day_tags(start_d, end_d)

    fut_raw = _fetch_binance_kline_df(pair, "klines", months, days, spot=False)
    tail_map = _fetch_fapi_tail_and_funding(pair, has_spot, int(start_dt.timestamp()) * 1000, int(end_dt.timestamp()) * 1000)

    if fut_raw is not None and not fut_raw.empty:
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
        if "fut_tail" in tail_map:
            fut_df = pd.concat([fut_df, tail_map["fut_tail"]], ignore_index=True).drop_duplicates("ts", keep="last").sort_values("ts")
    elif "fut_tail" in tail_map:
        fut_df = tail_map["fut_tail"].drop_duplicates("ts", keep="last").sort_values("ts")
    else:
        return {"sym": sym, "ok": False, "rows": 0}

    # Dense 300s grid aligned to actual klines range
    g0 = (int(fut_df["ts"].min()) // BAR_5M) * BAR_5M
    g1 = (int(fut_df["ts"].max()) // BAR_5M) * BAR_5M
    df = pd.DataFrame({"ts": np.arange(g0, g1 + BAR_5M, BAR_5M, dtype="int64")}).merge(fut_df, on="ts", how="left")

    # Mark & Premium
    mk_raw = _fetch_binance_kline_df(pair, "markPriceKlines", months, days, spot=False)
    mk_df = pd.DataFrame({"ts": mk_raw["ts"].astype("int64"), "mark_close": mk_raw["close"].astype("float64")}) if (mk_raw is not None and not mk_raw.empty) else pd.DataFrame(columns=["ts", "mark_close"])
    if "mark_tail" in tail_map:
        mk_df = pd.concat([mk_df, tail_map["mark_tail"]], ignore_index=True).drop_duplicates("ts", keep="last")
    df = df.merge(mk_df, on="ts", how="left")

    pr_raw = _fetch_binance_kline_df(pair, "premiumIndexKlines", months, days, spot=False)
    pr_df = pd.DataFrame({
        "ts": pr_raw["ts"].astype("int64"),
        "prem_open_bp": pr_raw["open"].astype("float64") * 10000.0,
        "prem_high_bp": pr_raw["high"].astype("float64") * 10000.0,
        "prem_low_bp": pr_raw["low"].astype("float64") * 10000.0,
        "prem_close_bp": pr_raw["close"].astype("float64") * 10000.0,
    }) if (pr_raw is not None and not pr_raw.empty) else pd.DataFrame(columns=["ts", "prem_open_bp", "prem_high_bp", "prem_low_bp", "prem_close_bp"])
    if "prem_tail" in tail_map:
        pr_df = pd.concat([pr_df, tail_map["prem_tail"]], ignore_index=True).drop_duplicates("ts", keep="last")
    df = df.merge(pr_df, on="ts", how="left")

    # Spot 5m
    if has_spot:
        sp_raw = _fetch_binance_kline_df(pair, "klines", months, days, spot=True)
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
        if "spot_tail" in tail_map:
            sp_df = pd.concat([sp_df, tail_map["spot_tail"]], ignore_index=True).drop_duplicates("ts", keep="last")
        df = df.merge(sp_df, on="ts", how="left")
    else:
        for c in ("spot_open", "spot_high", "spot_low", "spot_close", "spot_qvol", "spot_bv_usd", "spot_sv_usd", "spot_delta_usd", "spot_trades"):
            df[c] = np.nan

    df["basis_bp"] = np.where((df["spot_close"] > 0) & (df["close"] > 0), (df["close"] / df["spot_close"] - 1.0) * 10000.0, np.nan)

    # 5m Metrics (OI + Top/Global/Taker L/S)
    met_df = None if skip_metrics else _fetch_vision_metrics_5m(pair, start_d, end_d)
    if met_df is None:
        met_df = pd.DataFrame(columns=["ts", "oi_coin", "oi_usd", "top_ls", "global_ls", "taker_ls"])
    if "oi_tail" in tail_map:
        met_df = pd.concat([met_df, tail_map["oi_tail"]], ignore_index=True).drop_duplicates("ts", keep="last")
    df = df.merge(met_df, on="ts", how="left")

    # Causal 8h settled funding asof
    if "fund" in tail_map and len(tail_map["fund"]):
        df = pd.merge_asof(df.sort_values("ts"), tail_map["fund"], left_on="ts", right_on="fts", direction="backward").drop(columns=["fts"])
    else:
        df["fund_bp"] = np.nan

    out_p = STAGE_RAW / f"{sym}_bin5m.parquet"
    _atomic_to_parquet(df.sort_values("ts").reset_index(drop=True), out_p)
    return {
        "sym": sym,
        "ok": True,
        "rows": int(len(df)),
        "cov_oi": round(100.0 * float(df["oi_usd"].notna().mean()), 1) if len(df) else 0.0,
        "cov_spot": round(100.0 * float(df["spot_close"].notna().mean()), 1) if len(df) else 0.0,
    }


def run_binance_5m_stage(universe: dict[str, Any], start_dt: datetime, end_dt: datetime, *, workers: int = 8, force: bool = False, skip_metrics: bool = False) -> None:
    STAGE_RAW.mkdir(parents=True, exist_ok=True)
    mf = _load_json(MANIFEST_BINANCE, {"done": []})
    done = set(mf.get("done") or []) if not force else set()
    targets = [it for it in universe["assets"].values() if it["source"] == "binance_futures" and (force or it["sym"] not in done or not (STAGE_RAW / f"{it['sym']}_bin5m.parquet").exists())]
    print(f"[BINANCE-5M] todo={len(targets)}/{sum(1 for it in universe['assets'].values() if it['source']=='binance_futures')} workers={workers}", flush=True)
    if not targets:
        return
    t0 = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_build_one_binance_5m, it, start_dt, end_dt, skip_metrics=skip_metrics): it["sym"] for it in targets}
        for idx, fut in enumerate(concurrent.futures.as_completed(futs), 1):
            sym = futs[fut]
            try:
                res = fut.result()
                if res.get("ok"):
                    done.add(sym)
                    if idx % 10 == 0 or idx == len(targets):
                        mf["done"] = sorted(done)
                        mf["updated_utc"] = datetime.now(timezone.utc).isoformat()
                        _save_json(MANIFEST_BINANCE, mf)
                dt_s = time.monotonic() - t0
                print(f"  [BIN {idx:3d}/{len(targets)}] {sym:12s} ok={res.get('ok')} rows={res.get('rows',0):6d} oi={res.get('cov_oi',0):5.1f}% spot={res.get('cov_spot',0):5.1f}% ({dt_s:.0f}s)", flush=True)
            except Exception as exc:
                print(f"  [BIN {idx:3d}/{len(targets)}] {sym:12s} ERR={exc}", flush=True)
    mf["done"] = sorted(done)
    mf["updated_utc"] = datetime.now(timezone.utc).isoformat()
    _save_json(MANIFEST_BINANCE, mf)


# -------------------- Stage 2: CryptoHFT S3 Pool + Liquidations (5M) + Lighter FX --------------------

class S3Pool:
    def __init__(self, api_key: str, max_pool: int = 64) -> None:
        self.api_key = api_key
        self._lock = threading.Lock()
        self.client: Any = None
        self.bucket = "cryptohftdata-processed"
        self.max_pool = max_pool
        self.refresh()

    def refresh(self) -> None:
        with self._lock:
            r = requests.post("https://api.cryptohftdata.com/s3-credentials", headers={"X-API-Key": self.api_key}, timeout=20)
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


def _read_s3_pq(pool: S3Pool, key: str) -> tuple[str, pd.DataFrame | None]:
    for att in range(5):
        try:
            raw = pool.client.get_object(Bucket=pool.bucket, Key=key)["Body"].read()
            if raw[:4] == ZSTD_MAGIC:
                import zstandard  # type: ignore
                with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(raw)) as rdr:
                    raw = rdr.read()
            return ("OK", pd.read_parquet(io.BytesIO(raw)))
        except Exception as e:
            msg = str(e)
            if "NoSuchKey" in msg or "404" in msg:
                return ("NOT_FOUND", None)
            if "ExpiredToken" in msg or "InvalidAccessKeyId" in msg:
                pool.refresh()
            elif att == 4:
                return ("ERROR", None)
            time.sleep(min(6.0, 0.35 * (2 ** att)))
    return ("ERROR", None)


def _list_s3_matches(pool: S3Pool, prefix: str, target_map: dict[str, str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    token = None
    for _ in range(40):
        kw: dict[str, Any] = {"Bucket": pool.bucket, "Prefix": prefix, "MaxKeys": 1000}
        if token:
            kw["ContinuationToken"] = token
        resp = pool.client.list_objects_v2(**kw)
        for o in resp.get("Contents") or []:
            k = o["Key"]
            fn = k.rsplit("/", 1)[-1]
            sym = target_map.get(fn)
            if sym is None and fn.endswith(".zst"):
                sym = target_map.get(fn[:-4])
            if sym is not None:
                out.append((k, sym))
        if not resp.get("IsTruncated"):
            break
        token = resp.get("NextContinuationToken")
    return out


def run_s3_liq_5m_stage(
    universe: dict[str, Any],
    start_dt: datetime,
    end_dt: datetime,
    *,
    workers: int = 36,
    flush_hours: int = 24,
    force: bool = False,
    shard_idx: int = -1,
    num_shards: int = 1,
) -> None:
    """Dump 5-exchange CryptoHFTData liquidations natively at 300s (`5M`) into compact daily-chunked parquet parts."""
    api_key = _load_env_key("CRYPTOHFTDATA_API_KEY")
    if not api_key:
        raise SystemExit("CRYPTOHFTDATA_API_KEY missing in .env")
    STAGE_LIQ_PARTS.mkdir(parents=True, exist_ok=True)
    bin_syms = [it["sym"] for it in universe["assets"].values() if it["source"] == "binance_futures"]
    target_map: dict[str, dict[str, str]] = {}
    for ex in DEFAULT_EXCHANGES:
        m: dict[str, str] = {}
        for s in bin_syms:
            base = f"{format_chft_symbol(ex, s)}_liquidations.parquet"
            m[base] = s
            m[f"{base}.zst"] = s
        target_map[ex] = m

    sharded = num_shards > 1 and 0 <= shard_idx < num_shards
    manifest_path = (OUT_ROOT / f"_manifest_s3_liq_s{shard_idx}.json") if sharded else MANIFEST_LIQ
    chunk_prefix = f"s{shard_idx}_chunk_" if sharded else "chunk_"

    okx_ct = fetch_okx_ctval_map()
    pool = S3Pool(api_key=api_key, max_pool=max(48, workers + 16))
    master_mf = _load_json(MANIFEST_LIQ, {"done_hours": {}, "part_idx": 0})
    mf = _load_json(manifest_path, {"done_hours": {}, "part_idx": 0}) if sharded else master_mf
    done_hours: dict[str, list[str]] = mf.setdefault("done_hours", {})
    master_done = master_mf.get("done_hours") or {}
    done_sets = {
        ex: (set() if force else (set(done_hours.get(ex) or []) | set(master_done.get(ex) or [])))
        for ex in DEFAULT_EXCHANGES
    }
    part_idx = int(mf.get("part_idx") or 0) if not force else 0
    if force:
        for old_p in STAGE_LIQ_PARTS.glob(f"{chunk_prefix}*.parquet"):
            old_p.unlink(missing_ok=True)

    hours: list[str] = []
    cur = start_dt.replace(minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    end_c = end_dt.replace(minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    while cur < end_c:
        hours.append(cur.strftime("%Y-%m-%d/%H"))
        cur += timedelta(hours=1)
    hours.reverse()  # newest first

    todo = [
        (ex, h)
        for hi, h in enumerate(hours)
        if (not sharded or (hi % num_shards) == shard_idx)
        for ex in DEFAULT_EXCHANGES
        if (h not in done_sets[ex])
    ]
    tag = f"S{shard_idx}/{num_shards}" if sharded else "SINGLE"
    print(f"[S3-LIQ-5M:{tag}] syms={len(bin_syms)} ex={len(DEFAULT_EXCHANGES)} todo_ex_hrs={len(todo)}/{len(hours)*len(DEFAULT_EXCHANGES)} workers={workers}", flush=True)
    if not todo:
        return

    t0 = time.monotonic()
    chunk_sz = max(1, flush_hours * len(DEFAULT_EXCHANGES))
    done_pairs = 0
    files_dl = 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex_pool:
        for ci in range(0, len(todo), chunk_sz):
            batch = todo[ci:ci + chunk_sz]
            list_futs = {ex_pool.submit(_list_s3_matches, pool, f"{ex}/{h}/", target_map[ex]): (ex, h) for ex, h in batch}
            dl_jobs: list[tuple[str, str, str, str]] = []
            pending_hrs: dict[str, list[str]] = defaultdict(list)
            for fut in concurrent.futures.as_completed(list_futs):
                ex, h = list_futs[fut]
                try:
                    for k, bsym in fut.result():
                        dl_jobs.append((ex, h, k, bsym))
                    pending_hrs[ex].append(h)
                except Exception:
                    pass

            failed: set[tuple[str, str]] = set()
            dl_futs = {ex_pool.submit(_read_s3_pq, pool, k): (ex, h, k, bsym) for ex, h, k, bsym in dl_jobs}
            rows_acc: dict[tuple[str, int], dict[str, float]] = {}
            for fut in concurrent.futures.as_completed(dl_futs):
                ex, h, k, bsym = dl_futs[fut]
                try:
                    st, df_r = fut.result()
                except Exception:
                    failed.add((ex, h))
                    continue
                if st == "NOT_FOUND":
                    continue
                if st != "OK" or df_r is None:
                    failed.add((ex, h))
                    continue
                files_dl += 1
                try:
                    ct_v = okx_ct.get(format_chft_symbol(ex, bsym), 1.0) if ex == "okx_futures" else 1.0
                    norm = normalize_liq_events(df_r, ex, ct_val=ct_v, bar_sec=BAR_5M)
                    pfx = EX_PREFIX_MAP[ex]
                    for ts_i, s_u, l_u in zip(norm["ts"], norm["short_liq_usd"], norm["long_liq_usd"]):
                        rec = rows_acc.setdefault((bsym, int(ts_i)), {})
                        rec[f"{pfx}_short_usd"] = rec.get(f"{pfx}_short_usd", 0.0) + float(s_u)
                        rec[f"{pfx}_long_usd"] = rec.get(f"{pfx}_long_usd", 0.0) + float(l_u)
                except Exception:
                    failed.add((ex, h))

            if rows_acc:
                part_idx += 1
                chunk_rows = []
                for (sym, ts_i), vals in rows_acc.items():
                    vals["sym"] = sym
                    vals["ts"] = ts_i
                    chunk_rows.append(vals)
                cdf = pd.DataFrame(chunk_rows)
                for pfx in EX_PREFIX_MAP.values():
                    for c in (f"{pfx}_short_usd", f"{pfx}_long_usd"):
                        if c not in cdf.columns:
                            cdf[c] = 0.0
                _atomic_to_parquet(cdf, STAGE_LIQ_PARTS / f"{chunk_prefix}{part_idx:05d}.parquet")

            done_pairs += len(batch)
            for ex, hs in pending_hrs.items():
                good = [h for h in hs if (ex, h) not in failed]
                if good:
                    done_sets[ex].update(good)
                    done_hours[ex] = sorted(done_sets[ex])
            mf["part_idx"] = part_idx
            mf["updated_utc"] = datetime.now(timezone.utc).isoformat()
            _save_json(manifest_path, mf)
            dt_s = time.monotonic() - t0
            rate = done_pairs / max(0.1, dt_s)
            eta = (len(todo) - done_pairs) / max(0.01, rate)
            print(f"  [S3:{tag}] {done_pairs:5d}/{len(todo)} ex-hrs | files={files_dl:6d} | rows={len(rows_acc):5d} | {dt_s:5.0f}s ({rate:.1f}/s, ETA {eta/60:.1f}m)", flush=True)


def run_lighter_fx_5m_stage(universe: dict[str, Any], start_dt: datetime, end_dt: datetime, *, workers: int = 24, force: bool = False) -> None:
    """Dump Lighter CryptoHFTData 5m FX + Brent Oil (`trades`, `open_interest`, `mark_price`) -> `{SYM}_bin5m.parquet`."""
    api_key = _load_env_key("CRYPTOHFTDATA_API_KEY")
    if not api_key:
        raise SystemExit("CRYPTOHFTDATA_API_KEY missing in .env")
    lt_syms = [it["sym"] for it in universe["assets"].values() if it["source"] == "lighter"]
    if not lt_syms:
        return
    mf = _load_json(MANIFEST_LIGHTER, {"done_hours": []})
    done = set() if force else set(mf.get("done_hours") or [])
    pool = S3Pool(api_key=api_key, max_pool=max(32, workers + 12))

    lt_start = max(start_dt, datetime(2026, 4, 1, 0, 0, tzinfo=timezone.utc))
    hours: list[str] = []
    cur = lt_start.replace(minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    end_c = end_dt.replace(minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    while cur < end_c:
        h = cur.strftime("%Y-%m-%d/%H")
        if h not in done:
            hours.append(h)
        cur += timedelta(hours=1)
    hours.reverse()
    print(f"[LIGHTER-FX] syms={len(lt_syms)} todo_hours={len(hours)} workers={workers}", flush=True)
    if not hours:
        return

    sym_set = set(lt_syms)
    target_files: dict[str, str] = {}
    for s in lt_syms:
        for suf in ("_trades.parquet", "_open_interest.parquet", "_mark_price.parquet"):
            target_files[f"{s}{suf}"] = s
            target_files[f"{s}{suf}.zst"] = s

    # Load existing per-symbol frames if resuming
    acc_tr: dict[str, list[pd.DataFrame]] = defaultdict(list)
    acc_oi: dict[str, list[pd.DataFrame]] = defaultdict(list)
    acc_mk: dict[str, list[pd.DataFrame]] = defaultdict(list)

    t0 = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex_pool:
        for ci in range(0, len(hours), 72):
            batch = hours[ci:ci + 72]
            lfuts = {ex_pool.submit(_list_s3_matches, pool, f"lighter/{h}/", target_files): h for h in batch}
            jobs = []
            for fut in concurrent.futures.as_completed(lfuts):
                h = lfuts[fut]
                try:
                    for k, sym in fut.result():
                        jobs.append((h, k, sym))
                except Exception:
                    pass
            dfuts = {ex_pool.submit(_read_s3_pq, pool, k): (h, k, sym) for h, k, sym in jobs}
            bad_h: set[str] = set()
            for fut in concurrent.futures.as_completed(dfuts):
                h, k, sym = dfuts[fut]
                st, df_r = fut.result()
                if st == "NOT_FOUND":
                    continue
                if st != "OK" or df_r is None or df_r.empty:
                    if st != "OK":
                        bad_h.add(h)
                    continue
                if "_trades.parquet" in k:
                    ts_s = (_norm_ts_sec(df_r["event_time"]) // BAR_5M) * BAR_5M
                    px = pd.to_numeric(df_r["price"], errors="coerce").fillna(0.0)
                    qty = pd.to_numeric(df_r["quantity"], errors="coerce").fillna(0.0)
                    ibm = df_r["is_buyer_maker"].astype(bool)
                    usd = px * qty
                    tr = pd.DataFrame({
                        "ts": ts_s, "px": px, "usd": usd,
                        "bv": np.where(~ibm, usd, 0.0), "sv": np.where(ibm, usd, 0.0), "n": 1,
                    })
                    tr = tr[tr["px"] > 0]
                    if not tr.empty:
                        g = tr.groupby("ts", as_index=False).agg(
                            open=("px", "first"), high=("px", "max"), low=("px", "min"), close=("px", "last"),
                            qvol=("usd", "sum"), fut_bv_usd=("bv", "sum"), fut_sv_usd=("sv", "sum"), fut_trades=("n", "sum"),
                        )
                        g["fut_delta_usd"] = g["fut_bv_usd"] - g["fut_sv_usd"]
                        acc_tr[sym].append(g)
                elif "_open_interest.parquet" in k:
                    ts_s = (_norm_ts_sec(df_r["timestamp"]) // BAR_5M) * BAR_5M
                    oi = pd.DataFrame({
                        "ts": ts_s,
                        "oi_coin": pd.to_numeric(df_r.get("sum_open_interest"), errors="coerce"),
                        "oi_usd": pd.to_numeric(df_r.get("sum_open_interest_value"), errors="coerce"),
                    }).groupby("ts", as_index=False).last()
                    acc_oi[sym].append(oi)
                elif "_mark_price.parquet" in k:
                    ts_s = (_norm_ts_sec(df_r["event_time"]) // BAR_5M) * BAR_5M
                    mk = pd.DataFrame({
                        "ts": ts_s,
                        "mark_close": pd.to_numeric(df_r.get("mark_price"), errors="coerce"),
                        "spot_close": pd.to_numeric(df_r.get("index_price"), errors="coerce"),
                        "fund_bp": pd.to_numeric(df_r.get("funding_rate"), errors="coerce") * 10000.0,
                    }).groupby("ts", as_index=False).last()
                    acc_mk[sym].append(mk)
            done.update(h for h in batch if h not in bad_h)
            if (ci // 72) % 4 == 0 or (ci + 72) >= len(hours):
                mf["done_hours"] = sorted(done)
                _save_json(MANIFEST_LIGHTER, mf)
                print(f"  [LT] {min(ci+72, len(hours)):4d}/{len(hours)} hrs ({time.monotonic()-t0:.0f}s)", flush=True)

    for sym in sorted(sym_set):
        out_p = STAGE_RAW / f"{sym}_bin5m.parquet"
        old = pd.read_parquet(out_p) if out_p.exists() else None
        if not acc_mk.get(sym) and not acc_tr.get(sym) and old is None:
            continue
        mk_df = pd.concat(acc_mk[sym], ignore_index=True).drop_duplicates("ts", keep="last").sort_values("ts") if acc_mk.get(sym) else None
        tr_df = pd.concat(acc_tr[sym], ignore_index=True).groupby("ts", as_index=False).agg(
            open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"),
            qvol=("qvol", "sum"), fut_bv_usd=("fut_bv_usd", "sum"), fut_sv_usd=("fut_sv_usd", "sum"), fut_trades=("fut_trades", "sum"),
        ) if acc_tr.get(sym) else None
        if tr_df is not None:
            tr_df["fut_delta_usd"] = tr_df["fut_bv_usd"] - tr_df["fut_sv_usd"]
        oi_df = pd.concat(acc_oi[sym], ignore_index=True).drop_duplicates("ts", keep="last").sort_values("ts") if acc_oi.get(sym) else None

        # Use mark_close as continuous OHLC fallback when Lighter trades are sparse on low-vol 5m FX bars
        base = mk_df if mk_df is not None else tr_df
        if tr_df is not None and mk_df is not None:
            base = pd.DataFrame({"ts": sorted(set(mk_df["ts"]) | set(tr_df["ts"]))}).merge(tr_df, on="ts", how="left").merge(mk_df, on="ts", how="left")
        elif mk_df is not None:
            base = mk_df.copy()
        if "close" not in base.columns:
            base["close"] = base.get("mark_close", np.nan)
        for oc in ("open", "high", "low"):
            if oc not in base.columns:
                base[oc] = base["close"]
            else:
                base[oc] = base[oc].combine_first(base["close"]).combine_first(base.get("mark_close"))
        base["close"] = base["close"].combine_first(base.get("mark_close"))
        for zc in ("qvol", "fut_bv_usd", "fut_sv_usd", "fut_delta_usd", "fut_trades"):
            if zc not in base.columns:
                base[zc] = 0.0
            else:
                base[zc] = base[zc].fillna(0.0)
        if oi_df is not None:
            base = base.merge(oi_df, on="ts", how="left")
        if old is not None and not old.empty:
            base = pd.concat([old, base], ignore_index=True).drop_duplicates("ts", keep="last")
        base = base.dropna(subset=["close"]).sort_values("ts").reset_index(drop=True)
        _atomic_to_parquet(base, out_p)
        print(f"  [LT-SAVE] {sym:10s} rows={len(base)}", flush=True)


# -------------------- Stage 3: Materialize 5M & Deterministic 15M/30M/1H/4H Rollup --------------------

def _rollup_from_5m(df5: pd.DataFrame, tf_sec: int) -> pd.DataFrame:
    if df5.empty:
        return df5.copy()
    w = df5.copy()
    w["_b"] = (w["ts"].to_numpy(dtype="int64") // tf_sec) * tf_sec
    agg_map: dict[str, str] = {}
    first_cols = {"open", "prem_open_bp", "spot_open"}
    max_cols = {"high", "prem_high_bp", "spot_high"}
    min_cols = {"low", "prem_low_bp", "spot_low"}
    sum_cols = {
        "qvol", "short_liq_usd", "long_liq_usd",
        "bn_short_usd", "bn_long_usd", "byb_short_usd", "byb_long_usd",
        "okx_short_usd", "okx_long_usd", "bg_short_usd", "bg_long_usd",
        "ast_short_usd", "ast_long_usd",
        "fut_bv_usd", "fut_sv_usd", "fut_delta_usd", "fut_trades",
        "spot_qvol", "spot_bv_usd", "spot_sv_usd", "spot_delta_usd", "spot_trades",
    }
    last_cols = {
        "close", "fund_bp", "mark_close", "prem_close_bp",
        "spot_close", "basis_bp", "oi_coin", "oi_usd", "top_ls", "global_ls", "taker_ls",
    }
    for c in w.columns:
        if c in ("ts", "_b", "ex_count"):
            continue
        if c in first_cols:
            agg_map[c] = "first"
        elif c in max_cols:
            agg_map[c] = "max"
        elif c in min_cols:
            agg_map[c] = "min"
        elif c in sum_cols:
            agg_map[c] = "sum"
        elif c in last_cols:
            agg_map[c] = "last"
        else:
            agg_map[c] = "last"

    out = w.groupby("_b", as_index=False).agg(agg_map).rename(columns={"_b": "ts"}).sort_values("ts").reset_index(drop=True)
    # Recompute ex_count cleanly from exchange columns
    ex_hit = np.zeros(len(out), dtype="int32")
    for p in EX_PREFIX_MAP.values():
        sc, lc = f"{p}_short_usd", f"{p}_long_usd"
        if sc in out.columns and lc in out.columns:
            ex_hit += ((out[sc].fillna(0.0) + out[lc].fillna(0.0)) > 0).astype("int32").to_numpy()
    out["ex_count"] = ex_hit
    if "spot_close" in out.columns and "close" in out.columns:
        out["basis_bp"] = np.where((out["spot_close"] > 0) & (out["close"] > 0), (out["close"] / out["spot_close"] - 1.0) * 10000.0, np.nan)
    return out


def materialize_all_timeframes(universe: dict[str, Any]) -> None:
    """Combine `STAGE_RAW/{SYM}_bin5m.parquet` + `STAGE_LIQ_PARTS/chunk_*.parquet` -> 5M & 15M/30M/1H/4H."""
    liq_cols = ["short_liq_usd", "long_liq_usd", "ex_count"]
    for pfx in EX_PREFIX_MAP.values():
        liq_cols.extend([f"{pfx}_short_usd", f"{pfx}_long_usd"])
    s_cols = [f"{p}_short_usd" for p in EX_PREFIX_MAP.values()]
    l_cols = [f"{p}_long_usd" for p in EX_PREFIX_MAP.values()]

    # Index all liquidation chunks cleanly by symbol once (both legacy chunk_*.parquet and s*_chunk_*.parquet)
    parts = sorted(STAGE_LIQ_PARTS.glob("*chunk_*.parquet"))
    sym_liq_map: dict[str, list[pd.DataFrame]] = defaultdict(list)
    if parts:
        print(f"[MATERIALIZE] Loading {len(parts)} 5M liquidation chunks...", flush=True)
        for pp in parts:
            cdf = pd.read_parquet(pp)
            for sym, grp in cdf.groupby("sym"):
                sym_liq_map[str(sym)].append(grp.drop(columns=["sym"]))

    ok = 0
    syms = sorted(universe["assets"].keys())
    for idx, sym in enumerate(syms, 1):
        bp = STAGE_RAW / f"{sym}_bin5m.parquet"
        if not bp.exists():
            continue
        df5 = pd.read_parquet(bp).sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)
        if df5.empty:
            continue

        # Merge native 5M multi-exchange liquidations
        if sym in sym_liq_map:
            ldf = pd.concat(sym_liq_map[sym], ignore_index=True)
            num_cols = [c for c in ldf.columns if c != "ts"]
            ldf = ldf.groupby("ts", as_index=False)[num_cols].sum()
            # Drop stale liq cols if re-materializing
            for lc in liq_cols:
                if lc in df5.columns:
                    df5 = df5.drop(columns=[lc])
            df5 = df5.merge(ldf, on="ts", how="left")
        for c in s_cols + l_cols:
            if c not in df5.columns:
                df5[c] = 0.0
            else:
                df5[c] = df5[c].fillna(0.0)
        df5["short_liq_usd"] = df5[s_cols].sum(axis=1)
        df5["long_liq_usd"] = df5[l_cols].sum(axis=1)
        ex_hit = np.zeros(len(df5), dtype="int32")
        for p in EX_PREFIX_MAP.values():
            ex_hit += ((df5[f"{p}_short_usd"] + df5[f"{p}_long_usd"]) > 0).astype("int32").to_numpy()
        df5["ex_count"] = ex_hit

        _atomic_to_parquet(df5, OUT_ROOT / "5M" / f"{sym}.parquet")
        for tf_name, tf_sec in ROLLUP_TFS:
            df_tf = _rollup_from_5m(df5, tf_sec)
            _atomic_to_parquet(df_tf, OUT_ROOT / tf_name / f"{sym}.parquet")
        ok += 1
        if idx % 25 == 0 or idx == len(syms):
            print(f"  [MAT {idx:3d}/{len(syms)}] written={ok} (last={sym} 5M_rows={len(df5)})", flush=True)
    print(f"[MATERIALIZE_DONE] wrote 5M/15M/30M/1H/4H for {ok}/{len(syms)} assets in {OUT_ROOT}", flush=True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="All-Asset 5M->4H CryptoHFTData + Binance Data Pipeline")
    ap.add_argument("--start", default="2025-07-01T00:00:00Z")
    ap.add_argument("--end", default="")
    ap.add_argument("--days", type=int, default=0)
    ap.add_argument("--min-crypto-vol", type=float, default=2_000_000.0)
    ap.add_argument("--min-tradfi-vol", type=float, default=200_000.0)
    ap.add_argument("--bin-workers", type=int, default=8)
    ap.add_argument("--s3-workers", type=int, default=36)
    ap.add_argument("--flush-hours", type=int, default=24)
    ap.add_argument("--shard-idx", type=int, default=-1)
    ap.add_argument("--num-shards", type=int, default=1)
    ap.add_argument("--skip-metrics", action="store_true")
    ap.add_argument("--stages", default="universe,binance,lighter,liq,materialize", help="Comma subset of stages")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    stages = {s.strip().lower() for s in args.stages.split(",") if s.strip()}
    end_dt = (
        datetime.fromisoformat(args.end.replace("Z", "+00:00")).astimezone(timezone.utc)
        if args.end else (datetime.now(timezone.utc) - timedelta(hours=1))
    )
    start_dt = (end_dt - timedelta(days=args.days)) if args.days > 0 else datetime.fromisoformat(args.start.replace("Z", "+00:00")).astimezone(timezone.utc)

    if "universe" in stages or not UNIVERSE_PATH.exists():
        uni = build_universe(min_crypto_vol_usd=args.min_crypto_vol, min_tradfi_vol_usd=args.min_tradfi_vol, save=True)
    else:
        uni = json.loads(UNIVERSE_PATH.read_text(encoding="utf-8"))

    if "binance" in stages:
        run_binance_5m_stage(uni, start_dt, end_dt, workers=args.bin_workers, force=args.force, skip_metrics=args.skip_metrics)
    if "lighter" in stages:
        run_lighter_fx_5m_stage(uni, start_dt, end_dt, workers=24, force=args.force)
    if "liq" in stages:
        run_s3_liq_5m_stage(
            uni, start_dt, end_dt,
            workers=args.s3_workers, flush_hours=args.flush_hours, force=args.force,
            shard_idx=args.shard_idx, num_shards=args.num_shards,
        )
    if "materialize" in stages:
        materialize_all_timeframes(uni)


if __name__ == "__main__":
    main()
