#!/usr/bin/env python3
"""
arena_feed_capture_manifest.py — build the capture-store manifest.

The capture store (`liquidation_terminal/feed_capture/`) holds the raw upstream
payloads that the sandbox could not pull from inside the container.  This
script derives `manifest.json` from those payloads so that every entry carries a
TRUTHFUL upstream timestamp:

  * blobs        — the newest upstream event timestamp carried by the payload
                    (Binance `time`/`closeTime`/`E`, OKX `ts`, Gate `time`,
                    aggTrades `T`, OI-hist `timestamp`).
  * kline series — the capture-staging time of the upstream pull (file mtime).
                    Binance klines carry no "as of" field, so the honest label
                    is "upstream pull completed at", not a bar-derived time.

Nothing is invented: if a payload carries no upstream timestamp, the entry is
written with `fetched_at = null` and a note saying so.

Usage:
    python3 scripts/arena_feed_capture_manifest.py            # write manifest.json
    python3 scripts/arena_feed_capture_manifest.py --check    # verify it is current
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CAPTURE_DIR = REPO_ROOT / "liquidation_terminal" / "feed_capture"
MANIFEST = CAPTURE_DIR / "manifest.json"


def _utc(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tsv(path: Path) -> list[list[str]]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(line.split("\t"))
    return rows[0], rows[1:]


def _max_ts(tsv: Path, col: int, div: float = 1000.0) -> float:
    """Newest upstream event timestamp in a capture, normalised to epoch seconds."""
    _, body = _tsv(tsv)
    return max(int(r[col]) for r in body) / div


def build(capture: Path = CAPTURE_DIR) -> dict:
    man: dict = {}

    # ---- kline series -----------------------------------------------------
    series_spec = [
        ("BTCUSDT", "15m", 100, "https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=15m&limit=100"),
        ("BTCUSDT", "1h", 72, "https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=1h&limit=72"),
        ("BTCUSDT", "4h", 60, "https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=4h&limit=60"),
        ("ETHUSDT", "15m", 100, "https://fapi.binance.com/fapi/v1/klines?symbol=ETHUSDT&interval=15m&limit=100"),
        ("ETHUSDT", "1h", 72, "https://fapi.binance.com/fapi/v1/klines?symbol=ETHUSDT&interval=1h&limit=72"),
        ("ETHUSDT", "4h", 60, "https://fapi.binance.com/fapi/v1/klines?symbol=ETHUSDT&interval=4h&limit=60"),
    ]
    for sym, iv, _limit, src in series_spec:
        p = capture / "series" / f"{sym}_{iv}.csv"
        raw = [ln.split(",") for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
        rows = len(raw)
        fa = p.stat().st_mtime
        step_ms = {"15m": 900000, "1h": 3600000, "4h": 14400000}[iv]
        step_s = step_ms / 1000.0
        # Binance returns the still-forming bar as the last kline row. A capture
        # taken mid-bar therefore ends on a FORMING bar whose close price and
        # volume are partial. `data_as_of` must therefore be the close of the
        # last SETTLED bar, and the forming bar is described separately.
        last_open = int(raw[-1][0]) / 1000.0
        last_close = last_open + step_s
        forming = fa < last_close
        if forming:
            data_as_of = (int(raw[-2][0]) / 1000.0) + step_s if len(raw) >= 2 else last_close
            forming_desc = {
                "open_ts_utc": _utc(last_open),
                "close_ts_utc": _utc(last_close),
                "close_snapshot": float(raw[-1][4]),
                "volume_so_far": float(raw[-1][5]),
                "state": "FORMING at capture time — partial close and volume; "
                         "must be excluded from any settled-bar statistic",
            }
        else:
            data_as_of = last_close
            forming_desc = None
        man[f"series:{sym}:{iv}"] = {
            "kind": "series",
            "format": "kline_csv",
            "file": f"series/{sym}_{iv}.csv",
            "fetched_at": round(fa, 3),
            "captured_at_utc": _utc(fa),
            "data_as_of": round(data_as_of, 3),
            "data_as_of_utc": _utc(data_as_of),
            "data_as_of_semantics": "close timestamp of the newest SETTLED bar",
            "forming_bar": forming_desc,
            "source": src,
            "note": ("Binance USD-M perp klines captured upstream out-of-band "
                     "(sandbox egress is allow-listed to github/pypi only). "
                     "fetched_at is the capture-store write time of the newest "
                     "upstream pull; data_as_of is the close of the newest "
                     "SETTLED bar. Binance includes the still-forming bar as the "
                     "last row — it is described under `forming_bar` and is NOT "
                     "covered by data_as_of. Older rows carry earlier capture times."),
            "rows": rows,
        }

    # ---- small verbatim JSON blobs ---------------------------------------
    blob_spec = [
        ("blobs/binance_btc_ticker24h.json", "json", "https://fapi.binance.com/fapi/v1/ticker/24hr?symbol=BTCUSDT", "closeTime", 1000.0),
        ("blobs/binance_eth_ticker24h.json", "json", "https://fapi.binance.com/fapi/v1/ticker/24hr?symbol=ETHUSDT", "closeTime", 1000.0),
        ("blobs/binance_btc_premium_index.json", "json", "https://fapi.binance.com/fapi/v1/premiumIndex?symbol=BTCUSDT", "time", 1000.0),
        ("blobs/binance_eth_premium_index.json", "json", "https://fapi.binance.com/fapi/v1/premiumIndex?symbol=ETHUSDT", "time", 1000.0),
        ("blobs/binance_btc_open_interest.json", "json", "https://fapi.binance.com/fapi/v1/openInterest?symbol=BTCUSDT", "time", 1000.0),
        ("blobs/binance_eth_open_interest.json", "json", "https://fapi.binance.com/fapi/v1/openInterest?symbol=ETHUSDT", "time", 1000.0),
        ("blobs/binance_btc_depth.json", "json", "https://fapi.binance.com/fapi/v1/depth?symbol=BTCUSDT&limit=20", "E", 1000.0),
        ("blobs/binance_eth_depth.json", "json", "https://fapi.binance.com/fapi/v1/depth?symbol=ETHUSDT&limit=20", "E", 1000.0),
    ]
    for rel, fmt, src, field, div in blob_spec:
        p = capture / rel
        payload = json.loads(p.read_text(encoding="utf-8"))
        fa = float(payload.get(field, 0)) / div if field else None
        man[_key(src)] = {
            "kind": "blob",
            "format": fmt,
            "file": rel,
            "fetched_at": round(fa, 3) if fa else None,
            "captured_at_utc": _utc(fa) if fa else "",
            "source": src,
            "note": f"verbatim upstream JSON body; fetched_at is the payload's own '{field}' timestamp",
        }

    # ---- compact TSV captures --------------------------------------------
    # (file, format, upstream url, timestamp column, ms->s divisor)
    tsv_spec = [
        ("tsv/binance_btc_agg_trades.tsv", "binance_agg_trades", "https://fapi.binance.com/fapi/v1/aggTrades?symbol=BTCUSDT&limit=100", 5, 1000.0),
        ("tsv/binance_eth_agg_trades.tsv", "binance_agg_trades", "https://fapi.binance.com/fapi/v1/aggTrades?symbol=ETHUSDT&limit=100", 5, 1000.0),
        ("tsv/okx_btc_liq_details.tsv", "okx_liq_details", "https://www.okx.com/api/v5/public/liquidation-orders?instType=SWAP&instFamily=BTC-USDT&state=filled", 4, 1000.0),
        ("tsv/okx_eth_liq_details.tsv", "okx_liq_details", "https://www.okx.com/api/v5/public/liquidation-orders?instType=SWAP&instFamily=ETH-USDT&state=filled", 4, 1000.0),
        ("tsv/gate_btc_liq_orders.tsv", "gate_liq_orders", "https://api.gateio.ws/api/v4/futures/usdt/liq_orders?contract=BTC_USDT&limit=20", 5, 1.0),
        ("tsv/gate_eth_liq_orders.tsv", "gate_liq_orders", "https://api.gateio.ws/api/v4/futures/usdt/liq_orders?contract=ETH_USDT&limit=20", 5, 1.0),
        ("tsv/binance_btc_oi_hist.tsv", "binance_oi_hist", "https://fapi.binance.com/futures/data/openInterestHist?symbol=BTCUSDT&period=1h&limit=30", 3, 1000.0),
        ("tsv/binance_eth_oi_hist.tsv", "binance_oi_hist", "https://fapi.binance.com/futures/data/openInterestHist?symbol=ETHUSDT&period=1h&limit=30", 3, 1000.0),
    ]
    for rel, fmt, src, col, div in tsv_spec:
        p = capture / rel
        fa = _max_ts(p, col, div)
        man[_key(src)] = {
            "kind": "blob",
            "format": fmt,
            "file": rel,
            "fetched_at": round(fa, 3),
            "captured_at_utc": _utc(fa),
            "source": src,
            "note": ("compact column capture of the upstream array; the mirror "
                     "expands it back to the exact upstream JSON schema. "
                     "fetched_at is the newest upstream event timestamp in the payload."),
        }
    return man


def _key(url: str) -> str:
    import urllib.parse
    p = urllib.parse.urlparse(url)
    q = urllib.parse.parse_qs(p.query, keep_blank_values=True)
    items = sorted((k, ",".join(sorted(v))) for k, v in q.items())
    return f"{(p.hostname or '').lower()}{p.path}?{urllib.parse.urlencode(items)}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    man = build()
    blob = json.dumps(man, indent=1, sort_keys=True)
    if args.check:
        if not MANIFEST.exists():
            print("manifest.json missing")
            return 1
        cur = MANIFEST.read_text(encoding="utf-8")
        if cur.strip() != blob.strip():
            print("manifest.json is STALE — rerun without --check")
            return 1
        print(f"manifest.json current ({len(man)} entries)")
        return 0
    MANIFEST.write_text(blob + "\n", encoding="utf-8")
    print(f"wrote {MANIFEST} ({len(man)} entries)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
