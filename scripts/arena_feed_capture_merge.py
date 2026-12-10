#!/usr/bin/env python3
"""
arena_feed_capture_merge.py — merge a fresh upstream kline pull into the capture store.

The capture store holds kline series as `ts,o,h,l,c,vol,qvol,tbq,ntr` CSV rows
(Binance USD-M perp).  A refresh pull overlaps the tail of the stored series;
this script merges by timestamp (the fresh pull wins), keeps the configured
window depth, and re-validates the result:

  * strictly increasing timestamps, no gaps
  * low <= min(open, close) <= max(open, close) <= high
  * 0 <= taker_buy_quote / quote_volume <= 1
  * quote_volume consistent with volume x price (tolerance 0.5%)

Usage:
    python3 scripts/arena_feed_capture_merge.py --pull <json-file> --symbol BTCUSDT --interval 15m
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SERIES_DIR = REPO_ROOT / "liquidation_terminal" / "feed_capture" / "series"

# rows to keep per interval (matches the upstream limit used at capture time)
DEPTH = {"15m": 100, "1h": 72, "4h": 60, "5m": 288, "30m": 96}


def validate(rows: list[list[str]], step_ms: int) -> list[str]:
    issues: list[str] = []
    ts = [int(r[0]) for r in rows]
    for i in range(1, len(ts)):
        if ts[i] <= ts[i - 1]:
            issues.append(f"non-increasing ts at row {i}: {ts[i-1]} -> {ts[i]}")
        elif ts[i] - ts[i - 1] != step_ms:
            issues.append(f"gap at row {i}: {ts[i-1]} -> {ts[i]} (expected {step_ms} ms)")
    for r in rows:
        t = int(r[0]); o, h, l, c = (float(x) for x in r[1:5])
        vol, qvol, tbq = float(r[5]), float(r[6]), float(r[7])
        if not (l <= min(o, c) and max(o, c) <= h):
            issues.append(f"invalid OHLC at {t}: o={o} h={h} l={l} c={c}")
        if vol <= 0 or qvol <= 0:
            issues.append(f"non-positive volume at {t}: vol={vol} qvol={qvol}")
        if qvol > 0:
            share = tbq / qvol
            if not (0.0 <= share <= 1.0):
                issues.append(f"taker-buy share out of range at {t}: {share:.4f}")
            # The bar's VWAP lies inside [low, high], so quote_volume must lie
            # inside [vol*low, vol*high] (0.1% tolerance for rounding).
            lo_q, hi_q = vol * l, vol * h
            tol = max(hi_q, 1.0) * 0.001
            if not (lo_q - tol <= qvol <= hi_q + tol):
                issues.append(
                    f"quote-volume {qvol:.2f} outside [{lo_q:.2f}, {hi_q:.2f}] at {t}")
    return issues


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pull", required=True, help="JSON file with the upstream kline array")
    ap.add_argument("--symbol", required=True)
    ap.add_argument("--interval", required=True)
    ap.add_argument("--step-ms", type=int, required=True)
    ap.add_argument("--keep", type=int, default=0)
    args = ap.parse_args()

    sym = args.symbol.upper()
    iv = args.interval
    path = SERIES_DIR / f"{sym}_{iv}.csv"
    rows: dict[int, list[str]] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                p = line.split(",")
                rows[int(p[0])] = p
    upstream = json.loads(Path(args.pull).read_text(encoding="utf-8"))
    for r in upstream:
        ts = int(r[0])
        rows[ts] = [
            str(ts), str(r[1]), str(r[2]), str(r[3]), str(r[4]), str(r[5]),
            str(r[7]), str(r[10]), str(r[8]),
        ]
    keep = args.keep or DEPTH.get(iv, 100)
    merged = [rows[t] for t in sorted(rows)][-keep:]
    issues = validate(merged, args.step_ms)
    if issues:
        print(f"MERGE REFUSED for {sym} {iv}: {len(issues)} validation issue(s)")
        for i in issues[:20]:
            print("  -", i)
        return 1
    # atomic write: a failed write must never truncate the stored series
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for r in merged:
            fh.write(",".join(r) + "\n")
    tmp.replace(path)
    print(f"merged {sym} {iv}: {len(merged)} rows, "
          f"first={merged[0][0]} last={merged[-1][0]}, 0 validation issues")
    return 0


if __name__ == "__main__":
    sys.exit(main())
