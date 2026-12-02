"""Reusable CoinGlass Legend CDP Extraction & Parquet Builder for Multi-Asset Calibration.

Usage (two steps when you open any asset like BTC/SOL/XAU in CoinGlass Legend via Chrome CDP):
  1. Run CDP browser snippet (printed by `--print-js <PAIR>` or executed via Chrome DevTools MCP)
     inside the open Legend tab to paginate `kline`, `aggregated_liq_kline`, `usd#oi_kline`, `fr_kline`.
  2. Pass the captured JSON response file(s) to `--decode-json <path> --symbol BTC` to decrypt (`v=55/66/77`
     via `scripts/cg_client.py`), align `[ts, short_liq_usd, long_liq_usd]` tuples, write
     `data/cg-liq/legend_<sym>/<SYM>_legend_<tf>.parquet`, and optionally train `--train`.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Mapping, Sequence

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.cg_client import decrypt_response, fetch_decrypted  # noqa: E402


def build_cdp_fetch_js(
    pair: str = "Binance_ETHUSDT",
    intervals: Sequence[tuple[str, int]] = (("m5", 2), ("m15", 3), ("h1", 3), ("h4", 2), ("d1", 2)),
) -> str:
    """Return an async JS snippet to execute in an open Legend tab with XHR header capture."""
    iv_json = json.dumps([[tf, pg] for tf, pg in intervals])
    tpl = """async () => {
  const hdrs = window.__cgLastSignedHdrs || {};
  const tfSec = { m5: 300, m15: 900, h1: 3600, h4: 14400, d1: 86400 };
  const nowS = Math.floor(Date.now() / 1000);
  const intervals = __INTERVALS__;
  const out = {};
  async function getPage(symParam, tf, endTime) {
    const url = `https://fapi.coinglass.com/api/v2/kline?symbol=${encodeURIComponent(symParam)}&interval=${tf}${endTime ? '&endTime=' + endTime : ''}&minLimit=false`;
    const r = await fetch(url, { headers: hdrs, credentials: 'include' });
    const text = await r.text();
    const h = {};
    r.headers.forEach((v, k) => { h[k.toLowerCase()] = v; });
    return { url, headers: h, body: text, cacheTs: h['cache-ts-v2'] || '' };
  }
  for (const [tf, pages] of intervals) {
    out[tf] = {};
    const spanS = 1400 * (tfSec[tf] || 900);
    for (const tag of ['kline', 'aggregated_liq_kline', 'usd#oi_kline', 'fr_kline']) {
      out[tf][tag] = [];
      for (let p = 0; p < pages; p++) {
        const endT = p === 0 ? '' : String(nowS - p * spanS);
        const res = await getPage(`__PAIR__#${tag}`, tf, endT);
        out[tf][tag].push(res);
        if (!res.body) break;
        await new Promise(r => setTimeout(r, 250));
      }
    }
  }
  return out;
}"""
    return tpl.replace("__INTERVALS__", iv_json).replace("__PAIR__", pair)


def _decrypt_entry(entry: Mapping[str, Any]) -> Any:
    raw_body = entry.get("body", "")
    if not raw_body:
        return []
    parsed = json.loads(raw_body) if isinstance(raw_body, str) else raw_body
    if isinstance(parsed, dict) and isinstance(parsed.get("data"), list):
        return parsed["data"]
    hdrs = {str(k).lower(): str(v) for k, v in (entry.get("headers") or {}).items()}
    dec = decrypt_response(hdrs, raw_body if isinstance(raw_body, str) else json.dumps(raw_body), entry.get("cacheTs", ""), entry.get("url", ""))
    if isinstance(dec, dict):
        return dec.get("data") or []
    return dec if isinstance(dec, list) else []


def _sf(v: Any, default: float = float("nan")) -> float:
    if v is None or v == "":
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def parse_legend_kline_rows(rows: Sequence[Sequence[Any]]) -> pd.DataFrame:
    recs = []
    for r in rows:
        if len(r) < 6 or r[0] is None or r[4] is None:
            continue
        recs.append({
            "ts": int(r[0]),
            "o": _sf(r[1]), "h": _sf(r[2]), "l": _sf(r[3]), "c": _sf(r[4]),
            "qvol": _sf(r[5], 0.0),
        })
    return pd.DataFrame(recs).drop_duplicates("ts").sort_values("ts").reset_index(drop=True) if recs else pd.DataFrame(columns=["ts", "o", "h", "l", "c", "qvol"])


def parse_aggregated_liq_rows(rows: Sequence[Sequence[Any]]) -> pd.DataFrame:
    """Parse verified CoinGlass `#aggregated_liq_kline` tuple order: `[ts, short_liq_usd, long_liq_usd]`."""
    recs = []
    for r in rows:
        if len(r) < 3 or r[0] is None:
            continue
        recs.append({
            "ts": int(r[0]),
            "short_liq_usd": _sf(r[1], 0.0),
            "long_liq_usd": _sf(r[2], 0.0),
        })
    return pd.DataFrame(recs).drop_duplicates("ts").sort_values("ts").reset_index(drop=True) if recs else pd.DataFrame(columns=["ts", "short_liq_usd", "long_liq_usd"])


def parse_ohlc_metric_rows(rows: Sequence[Sequence[Any]], prefix: str) -> pd.DataFrame:
    recs = []
    for r in rows:
        if len(r) < 5 or r[0] is None:
            continue
        recs.append({
            "ts": int(r[0]),
            f"{prefix}_o": _sf(r[1]), f"{prefix}_h": _sf(r[2]),
            f"{prefix}_l": _sf(r[3]), f"{prefix}_c": _sf(r[4]),
        })
    return pd.DataFrame(recs).drop_duplicates("ts").sort_values("ts").reset_index(drop=True) if recs else pd.DataFrame(columns=["ts", f"{prefix}_o", f"{prefix}_h", f"{prefix}_l", f"{prefix}_c"])


def merge_legend_streams(
    kline_rows: Sequence[Sequence[Any]],
    liq_rows: Sequence[Sequence[Any]],
    oi_rows: Sequence[Sequence[Any]] = (),
    fr_rows: Sequence[Sequence[Any]] = (),
) -> pd.DataFrame:
    """Merge CoinGlass Legend price, aggregated liquidation, OI OHLC, and funding OHLC streams on `ts`."""
    df = parse_legend_kline_rows(kline_rows)
    if len(df) == 0:
        return df
    liq_df = parse_aggregated_liq_rows(liq_rows)
    df = df.merge(liq_df, on="ts", how="inner")
    if oi_rows:
        df = df.merge(parse_ohlc_metric_rows(oi_rows, "oi"), on="ts", how="left")
    if fr_rows:
        df = df.merge(parse_ohlc_metric_rows(fr_rows, "fr"), on="ts", how="left")
    return df.sort_values("ts").reset_index(drop=True)


def decode_capture_bundle(bundle_path: Path, symbol: str) -> dict[str, Path]:
    """Decode CDP capture JSON across timeframes and save `<SYM>_legend_<tf>.parquet`."""
    sym = symbol.upper().strip()
    out_dir = REPO_ROOT / "data" / "cg-liq" / f"legend_{sym.lower()}"
    out_dir.mkdir(parents=True, exist_ok=True)
    raw = json.loads(bundle_path.read_text(encoding="utf-8"))
    saved: dict[str, Path] = {}
    for tf, streams in raw.items():
        if not isinstance(streams, dict):
            continue
        kl, lq, oi, fr = [], [], [], []
        for item in streams.get("kline", []):
            kl.extend(_decrypt_entry(item))
        for item in streams.get("aggregated_liq_kline", []):
            lq.extend(_decrypt_entry(item))
        for item in streams.get("usd#oi_kline", []):
            oi.extend(_decrypt_entry(item))
        for item in streams.get("fr_kline", []):
            fr.extend(_decrypt_entry(item))
        df = merge_legend_streams(kl, lq, oi, fr)
        if len(df) > 0:
            p = out_dir / f"{sym}_legend_{tf}.parquet"
            df.to_parquet(p, index=False)
            saved[tf] = p
    return saved


def fetch_coinglass_series(
    sym_tag: str,
    interval: str,
    pages: int = 3,
    sleep_sec: float = 0.30,
) -> list[Any]:
    """Paginate `capi.coinglass.com/api/v2/kline` directly using `scripts/cg_client.py`."""
    rows_all: list[Any] = []
    seen_ts: set[int] = set()
    end_t: int | None = None
    enc = urllib.parse.quote(sym_tag, safe="")
    for _ in range(max(1, pages)):
        url = f"https://capi.coinglass.com/api/v2/kline?symbol={enc}&interval={interval}&minLimit=false"
        if end_t is not None:
            url += f"&endTime={end_t}"
        res: Any = None
        for attempt in range(3):
            res = fetch_decrypted(url)
            if isinstance(res, list):
                break
            time.sleep(1.2 * (attempt + 1))
        if not isinstance(res, list) or not res:
            break
        batch_ts = []
        for r in res:
            if not isinstance(r, (list, tuple)) or len(r) < 2:
                continue
            t_i = int(r[0])
            batch_ts.append(t_i)
            if t_i not in seen_ts:
                seen_ts.add(t_i)
                rows_all.append(r)
        if not batch_ts:
            break
        min_t = min(batch_ts)
        if end_t is not None and min_t >= end_t:
            break
        end_t = min_t - 1
        time.sleep(sleep_sec)
    rows_all.sort(key=lambda r: int(r[0]))
    return rows_all


def pull_legend_direct(
    symbol: str,
    pair: str | None = None,
    intervals: Sequence[tuple[str, int]] = (("m5", 3), ("m15", 4), ("h1", 4), ("h4", 2), ("d1", 2)),
    include_multi_venue: bool = True,
) -> dict[str, Path]:
    """Fetch price, aggregated_liq_kline, OI OHLC, funding OHLC (+ optional Bybit/OKX/Gate) directly."""
    sym = symbol.upper().strip()
    base_pair = pair or (f"Binance_{sym}USDT" if sym != "XAU" else "Binance_XAUTUSDT")
    out_dir = REPO_ROOT / "data" / "cg-liq" / f"legend_{sym.lower()}"
    out_dir.mkdir(parents=True, exist_ok=True)
    saved: dict[str, Path] = {}

    for tf, pg in intervals:
        kl = fetch_coinglass_series(f"{base_pair}#kline", tf, pages=pg)
        lq = fetch_coinglass_series(f"{base_pair}#aggregated_liq_kline", tf, pages=pg)
        oi = fetch_coinglass_series(f"{base_pair}#usd#oi_kline", tf, pages=pg)
        fr = fetch_coinglass_series(f"{base_pair}#fr_kline", tf, pages=pg)
        df = merge_legend_streams(kl, lq, oi, fr)
        if len(df) == 0:
            continue

        if include_multi_venue:
            by_sym = "XAUT" if sym in ("XAU", "XAUT") else sym
            ok_sym = "XAU" if sym in ("XAU", "XAUT") else sym
            gt_sym = "XAUT" if sym in ("XAU", "XAUT") else sym
            by_k = fetch_coinglass_series(f"Bybit_{by_sym}USDT#kline", tf, pages=pg)
            by_oi = fetch_coinglass_series(f"Bybit_{by_sym}USDT#usd#oi_kline", tf, pages=pg)
            ok_k = fetch_coinglass_series(f"OKX_{ok_sym}-USDT-SWAP#kline", tf, pages=pg)
            ok_oi = fetch_coinglass_series(f"OKX_{ok_sym}-USDT-SWAP#usd#oi_kline", tf, pages=pg)
            gt_oi = fetch_coinglass_series(f"Gate_{gt_sym}_USDT#usd#oi_kline", tf, pages=pg)
            if by_k:
                bk_df = parse_legend_kline_rows(by_k)[["ts", "h", "l", "qvol"]].rename(
                    columns={"h": "bybit_h", "l": "bybit_l", "qvol": "bybit_qvol"}
                )
                df = df.merge(bk_df, on="ts", how="left")
            if by_oi:
                df = df.merge(parse_ohlc_metric_rows(by_oi, "bybit_oi"), on="ts", how="left")
            if ok_k:
                ok_df = parse_legend_kline_rows(ok_k)[["ts", "h", "l", "qvol"]].rename(
                    columns={"h": "okx_h", "l": "okx_l", "qvol": "okx_qvol"}
                )
                df = df.merge(ok_df, on="ts", how="left")
            if ok_oi:
                df = df.merge(parse_ohlc_metric_rows(ok_oi, "okx_oi"), on="ts", how="left")
            if gt_oi:
                df = df.merge(parse_ohlc_metric_rows(gt_oi, "gate_oi"), on="ts", how="left")

        p = out_dir / f"{sym}_legend_{tf}.parquet"
        df.to_parquet(p, index=False)
        saved[tf] = p
        print(f"  [{sym} {tf}] saved {len(df)} rows -> {p.name}", flush=True)
    return saved


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Reusable CoinGlass Legend CDP & Direct API extractor/decoder.")
    parser.add_argument("--print-js", type=str, help="Print JS extraction snippet for exchange pair, e.g. Binance_BTCUSDT")
    parser.add_argument("--decode-json", type=Path, help="Decode saved CDP JSON capture into legend_<sym> parquets")
    parser.add_argument("--pull-direct", action="store_true", help="Pull directly from capi.coinglass.com via cg_client")
    parser.add_argument("--no-multi-venue", action="store_true", help="Skip Bybit/OKX/Gate auxiliary OI & klines")
    parser.add_argument("--symbol", type=str, default="ETH", help="Asset symbol, e.g. ETH, BTC, SOL")
    parser.add_argument("--pair", type=str, default=None, help="Override CoinGlass pair prefix, e.g. Binance_BTCUSDT")
    parser.add_argument("--train", action="store_true", help="Run synth_liq_orderflow calibration after pulling/decoding")
    args = parser.parse_args()

    if args.print_js:
        print(build_cdp_fetch_js(args.print_js))
    elif args.pull_direct:
        for sym_one in [s.strip() for s in args.symbol.split(",") if s.strip()]:
            paths = pull_legend_direct(
                sym_one, pair=args.pair, include_multi_venue=not args.no_multi_venue
            )
            if args.train and paths:
                from liquidation_terminal.engine.synth_liq_orderflow import train_and_calibrate_asset
                train_and_calibrate_asset(sym_one)
    elif args.decode_json:
        paths = decode_capture_bundle(args.decode_json, args.symbol)
        for tf_k, p in paths.items():
            print(f"Saved {tf_k}: {p}")
        if args.train and paths:
            from liquidation_terminal.engine.synth_liq_orderflow import train_and_calibrate_asset
            train_and_calibrate_asset(args.symbol)
