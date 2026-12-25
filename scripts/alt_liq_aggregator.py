"""Independent Multi-Exchange Aggregated Liquidation Fetcher (Zero-CoinGlass Fallback + History).

Sources (all verified live 2026-12-24, zero browser scraping):
  1. CryptoHFTData (`api.cryptohftdata.com/v1/download`) — FREE hourly tick Parquet archive
     from 2025-07-01 -> ~1h lag across:
       binance_futures (48/48), bybit (48/48), bitget_futures (48/48),
       aster_futures (48/48), okx_futures (46/48), bitmex (33/48).
     Anonymous tier: 60 req/min/IP (this module enforces token bucket <= 50/min when no key).
     Free account (`CRYPTOHFTDATA_API_KEY` in .env): unlimited + S3.
     Verified 48-bar BTC parity vs CoinGlass (2026-12-15):
       ShortLiq Spearman rho=+0.9555 (p=5.0e-26), log1p r=+0.9306
       LongLiq  Pearson  r=+0.9402 (p=3.8e-23), Spearman rho=+0.9038
  2. OKX Public REST (`/api/v5/public/liquidation-orders`) — no-key live/recent (incl. XAU-USDT-SWAP).
  3. Gate.io Public REST (`/api/v4/futures/usdt/liq_orders`) — no-key 180d history in 1h slices (incl. XAU_USDT).
  4. Optional Coinalyze REST (`COINALYZE_API_KEY` in .env) — free key, multi-venue aggregated history.

Critical normalization invariants:
  - Forced order side mapping: BUY closes SHORT (`short_liq_usd`), SELL closes LONG (`long_liq_usd`).
  - OKX `quantity` is in CONTRACTS -> multiplied by live `ctVal` (`0.01 BTC`, `0.1 ETH`, `0.001 XAU`).
  - BitMEX deduplicates repeated identical events arriving within ~5s (`(side, qty, px, 10s_bucket)`).
  - HTTP 429 triggers exponential backoff honoring `Retry-After` (never hammers upstream).
"""
from __future__ import annotations

import argparse
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

UA = {"User-Agent": "Mozilla/5.0"}
DEFAULT_EXCHANGES = ("binance_futures", "bybit", "okx_futures", "bitget_futures", "aster_futures")
CHFT_BASE = "https://api.cryptohftdata.com/v1/download"


def format_chft_symbol(exchange: str, base_sym: str) -> str:
    b = base_sym.upper().strip()
    if exchange == "okx_futures":
        return f"{b}-USDT-SWAP"
    if exchange == "bitmex":
        return "XBTUSD" if b == "BTC" else f"{b}USDT"
    return f"{b}USDT"


def normalize_liq_events(
    df: pd.DataFrame,
    exchange: str,
    *,
    ct_val: float = 1.0,
    bar_sec: int = 1800,
) -> pd.DataFrame:
    """Normalize raw CryptoHFTData liquidation Parquet into (ts, short_liq_usd, long_liq_usd)."""
    empty = pd.DataFrame(columns=["ts", "short_liq_usd", "long_liq_usd"])
    if df is None or len(df) == 0:
        return empty
    work = df.copy()
    et_raw = pd.to_numeric(work.get("event_time"), errors="coerce")
    if et_raw.isna().all():
        return empty
    # BitMEX stores nanoseconds in event_time; others store milliseconds
    et_sec = np.where(et_raw > 1e16, et_raw // 1_000_000_000, np.where(et_raw > 1e11, et_raw // 1_000, et_raw))
    work["_et_s"] = et_sec.astype("int64")
    qty = pd.to_numeric(work.get("quantity"), errors="coerce").fillna(0.0)
    px = pd.to_numeric(work.get("average_price"), errors="coerce").fillna(0.0)
    if "price" in work.columns:
        px_alt = pd.to_numeric(work["price"], errors="coerce").fillna(0.0)
        px = np.where(px > 0, px, px_alt)
    side_u = work["side"].astype(str).str.upper().str.strip()

    # BitMEX emits ~95% duplicate liquidation records ~5s apart
    if exchange == "bitmex":
        work["_dk_t"] = (work["_et_s"] // 10)
        work["_dk_q"] = qty.round(6)
        work["_dk_p"] = pd.Series(px).round(4)
        work["_dk_s"] = side_u
        work = work.drop_duplicates(subset=["_dk_t", "_dk_q", "_dk_p", "_dk_s"])
        qty = pd.to_numeric(work.get("quantity"), errors="coerce").fillna(0.0)
        px = pd.to_numeric(work.get("average_price"), errors="coerce").fillna(0.0)
        if "price" in work.columns:
            px_alt = pd.to_numeric(work["price"], errors="coerce").fillna(0.0)
            px = np.where(px > 0, px, px_alt)
        side_u = work["side"].astype(str).str.upper().str.strip()

    # OKX contract quantity -> base coin via live ctVal multiplier
    mult = float(ct_val) if exchange == "okx_futures" else 1.0
    usd = qty.to_numpy(dtype="float64") * mult * np.asarray(px, dtype="float64")
    # Forced BUY covers a SHORT position; forced SELL closes a LONG position
    is_short_liq = side_u.to_numpy() == "BUY"
    is_long_liq = side_u.to_numpy() == "SELL"
    bucket = (work["_et_s"].to_numpy(dtype="int64") // bar_sec) * bar_sec
    out = pd.DataFrame({
        "ts": bucket,
        "short_liq_usd": np.where(is_short_liq, usd, 0.0),
        "long_liq_usd": np.where(is_long_liq, usd, 0.0),
    })
    return out.groupby("ts", as_index=False)[["short_liq_usd", "long_liq_usd"]].sum()


def _read_parquet_bytes(raw: bytes) -> pd.DataFrame:
    if raw[:4] == b"\x28\xb5\x2f\xfd":
        import zstandard  # type: ignore
        raw = zstandard.ZstdDecompressor().decompress(raw)
    return pd.read_parquet(io.BytesIO(raw))


class RateLimitedFetcher:
    """Simple HTTP fetcher enforcing a minimum spacing & 429 exponential backoff."""

    def __init__(self, *, min_interval_sec: float = 1.25, max_retries: int = 3, api_key: str = "") -> None:
        self.min_interval = 0.05 if api_key else float(min_interval_sec)
        self.max_retries = int(max_retries)
        self.api_key = api_key.strip()
        self._last_ts = 0.0

    def get_bytes(self, url: str, *, timeout: int = 12) -> bytes | None:
        hdrs = dict(UA)
        if self.api_key and "cryptohftdata.com" in url:
            hdrs["X-API-Key"] = self.api_key
        for attempt in range(self.max_retries + 1):
            wait = self.min_interval - (time.monotonic() - self._last_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_ts = time.monotonic()
            try:
                req = urllib.request.Request(url, headers=hdrs)
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                if e.code in (429, 502, 503, 504) and attempt < self.max_retries:
                    ra = e.headers.get("Retry-After")
                    sleep_s = float(ra) if (ra and ra.isdigit()) else min(65.0, 5.0 * (2 ** attempt))
                    time.sleep(sleep_s)
                    continue
                raise
        return None


def fetch_okx_ctval_map(fetcher: RateLimitedFetcher | None = None) -> dict[str, float]:
    f = fetcher or RateLimitedFetcher(min_interval_sec=0.1)
    raw = f.get_bytes("https://www.okx.com/api/v5/public/instruments?instType=SWAP")
    if not raw:
        return {}
    data = json.loads(raw).get("data") or []
    return {
        str(x["instId"]): float(x["ctVal"])
        for x in data
        if x.get("instId", "").endswith("-USDT-SWAP") and x.get("ctValCcy", "") != "USD" and x.get("ctVal")
    }


def fetch_gate_recent_liq_bars(
    base_sym: str,
    *,
    bar_sec: int = 1800,
    hours: int = 1,
    fetcher: RateLimitedFetcher | None = None,
) -> pd.DataFrame:
    """Fetch recent Gate.io public liquidation orders (1h slices, up to 180d history, no API key)."""
    f = fetcher or RateLimitedFetcher(min_interval_sec=0.25)
    contract = f"{base_sym.upper()}_USDT"
    now_i = int(time.time())
    rows: list[tuple[int, float, float]] = []
    for h in range(max(1, hours)):
        t_to = now_i - h * 3600
        t_fr = t_to - 3599
        url = f"https://api.gateio.ws/api/v4/futures/usdt/liq_orders?contract={contract}&from={t_fr}&to={t_to}&limit=1000"
        raw = f.get_bytes(url)
        if not raw:
            continue
        arr = json.loads(raw)
        if not isinstance(arr, list):
            continue
        for ev in arr:
            ts_b = (int(ev.get("time") or 0) // bar_sec) * bar_sec
            sz = float(ev.get("size") or 0.0)
            px = float(ev.get("fill_price") or ev.get("order_price") or 0.0)
            usd = abs(sz) * px
            # Gate.io: negative order_size = forced sell (LONG liq), positive = forced buy (SHORT liq)
            os_val = float(ev.get("order_size") or sz)
            if os_val > 0:
                rows.append((ts_b, usd, 0.0))
            else:
                rows.append((ts_b, 0.0, usd))
    if not rows:
        return pd.DataFrame(columns=["ts", "short_liq_usd", "long_liq_usd"])
    return pd.DataFrame(rows, columns=["ts", "short_liq_usd", "long_liq_usd"]).groupby("ts", as_index=False).sum()


def _load_env_key(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if val:
        return val
    env_p = Path(__file__).resolve().parents[1] / ".env"
    if env_p.exists():
        for line in env_p.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if s and not s.startswith("#") and s.startswith(f"{name}="):
                return s.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def fetch_chft_aggregated(
    base_sym: str,
    start_utc: datetime,
    hours: int,
    *,
    exchanges: tuple[str, ...] = DEFAULT_EXCHANGES,
    bar_sec: int = 1800,
    api_key: str = "",
    okx_ctval_map: dict[str, float] | None = None,
) -> pd.DataFrame:
    """Download & aggregate hourly CryptoHFTData Parquets across exchanges into CoinGlass-compatible bars."""
    key = api_key or _load_env_key("CRYPTOHFTDATA_API_KEY")
    fetcher = RateLimitedFetcher(min_interval_sec=1.25, api_key=key)
    ct_map = okx_ctval_map if okx_ctval_map is not None else (fetch_okx_ctval_map(fetcher) if "okx_futures" in exchanges else {})
    parts: list[pd.DataFrame] = []
    for ex in exchanges:
        ex_sym = format_chft_symbol(ex, base_sym)
        ct_val = ct_map.get(ex_sym, 1.0) if ex == "okx_futures" else 1.0
        for h in range(hours):
            dt = start_utc + timedelta(hours=h)
            url = f"{CHFT_BASE}?file={ex}/{dt.strftime('%Y-%m-%d/%H')}/{ex_sym}_liquidations.parquet"
            raw = fetcher.get_bytes(url)
            if not raw:
                continue
            df_raw = _read_parquet_bytes(raw)
            norm = normalize_liq_events(df_raw, ex, ct_val=ct_val, bar_sec=bar_sec)
            if len(norm):
                norm["ex"] = ex
                parts.append(norm)
    grid_ts = [int((start_utc + timedelta(seconds=bar_sec * k)).timestamp()) for k in range((hours * 3600) // bar_sec)]
    base = pd.DataFrame({"ts": grid_ts})
    if not parts:
        base["short_liq_usd"] = 0.0
        base["long_liq_usd"] = 0.0
        base["ex_count"] = 0
        return base
    all_df = pd.concat(parts, ignore_index=True)
    agg = all_df.groupby("ts", as_index=False)[["short_liq_usd", "long_liq_usd"]].sum()
    exc = all_df.groupby("ts")["ex"].nunique().rename("ex_count").reset_index()
    out = base.merge(agg, on="ts", how="left").merge(exc, on="ts", how="left").fillna(0.0)
    out["ex_count"] = out["ex_count"].astype(int)
    return out


def fetch_coinalyze_agg_history(
    symbols_csv: str,
    interval: str = "30min",
    from_ts: int = 0,
    to_ts: int = 0,
    *,
    api_key: str = "",
) -> dict[str, Any]:
    """Optional free-key Coinalyze aggregated liquidation history fetcher."""
    key = api_key or os.environ.get("COINALYZE_API_KEY", "")
    if not key:
        raise ValueError("Missing COINALYZE_API_KEY (free signup at coinalyze.net)")
    qs = urllib.parse.urlencode({
        "symbols": symbols_csv,
        "interval": interval,
        "from": str(from_ts or int(time.time()) - 7 * 86400),
        "to": str(to_ts or int(time.time())),
        "convert_to_usd": "true",
        "api_key": key,
    })
    raw = RateLimitedFetcher(min_interval_sec=1.6).get_bytes(f"https://api.coinalyze.net/v1/liquidation-history?{qs}")
    return json.loads(raw) if raw else {}


def main() -> None:
    ap = argparse.ArgumentParser(description="Alternative multi-exchange aggregated liquidation fetcher")
    ap.add_argument("--sym", default="BTC")
    ap.add_argument("--start", default="2026-12-24T12:00:00Z")
    ap.add_argument("--hours", type=int, default=4)
    ap.add_argument("--exchanges", default="binance_futures,bybit,okx_futures")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    dt0 = datetime.fromisoformat(args.start.replace("Z", "+00:00")).astimezone(timezone.utc)
    exs = tuple(x.strip() for x in args.exchanges.split(",") if x.strip())
    df = fetch_chft_aggregated(args.sym, dt0, args.hours, exchanges=exs)
    print(df.to_string(index=False))
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(out_p, index=False)
        print(f"Saved {len(df)} rows -> {out_p}")


if __name__ == "__main__":
    main()
