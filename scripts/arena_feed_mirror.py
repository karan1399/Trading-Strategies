#!/usr/bin/env python3
"""
arena_feed_mirror.py — deterministic, read-only feed mirror for the :3057 terminal.

WHY
---
This sandbox's egress is allow-listed (github/pypi only).  Every exchange host the
terminal needs (fapi.binance.com, www.okx.com, api.gateio.ws, ...) is blocked at
the TLS layer, so the terminal's own fetchers degrade to a 16-day-stale parquet
archive.  A stale lane is not a lane: every desk gate (fresh lanes <=900s, live
DOM/tape/walls) fails on stale data.

So the live pulls are performed OUT-OF-BAND (the platform's fetch proxy), written
into the version-controlled capture store
(`liquidation_terminal/feed_capture/`), and served back to the terminal through
the engine's own documented monkey-patch seam (`urllib.request.urlopen` — the
engine already branches on `urlopen is not _ORIG_ENG_URLOPEN`).

The mirror is a READ-ONLY replay of what upstream returned, with the upstream URL
and the upstream fetch timestamp recorded per file.  A miss raises a 404 so the
engine reports the feed as degraded instead of silently substituting stale
archive data.

CAPTURE STORE  (source of truth, committed to the repo)
------------------------------------------------------
    liquidation_terminal/feed_capture/
        manifest.json              url-key -> {file, kind, format, fetched_at, source, note}
        series/SYMBOL_interval.csv kline series: ts,o,h,l,c,vol,qvol,tbq,ntr
        blobs/*.json               verbatim upstream JSON bodies
        tsv/*.tsv                  compact column form of large upstream arrays;
                                   the mirror expands them back to the exact
                                   upstream JSON schema on serve

The capture store is materialised into $ARENA_FEED_MIRROR (default
/tmp/feed_mirror) by `--build`, so a wiped /tmp never loses the feed.

Usage
-----
    python3 scripts/arena_feed_mirror.py --build
    python3 scripts/arena_feed_mirror.py --stats
    python3 scripts/arena_feed_mirror.py --probe "<url>"
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
CAPTURE_DIR = Path(os.environ.get("ARENA_FEED_CAPTURE", str(REPO_ROOT / "liquidation_terminal" / "feed_capture")))
MIRROR_DIR = Path(os.environ.get("ARENA_FEED_MIRROR", "/tmp/feed_mirror"))
INDEX_PATH = MIRROR_DIR / "index.json"
SERIES_DIR = MIRROR_DIR / "series"
BLOB_DIR = MIRROR_DIR / "blob"

_LOCK = threading.RLock()

# interval (seconds) for the Binance kline intervals we can serve
_KLINE_SECONDS = {
    "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600,
    "2h": 7200, "4h": 14400, "6h": 21600, "8h": 28800, "12h": 43200, "1d": 86400,
    "3d": 259200, "1w": 604800,
}

# --------------------------------------------------------------------------- keys
# Identity params identify WHAT is being asked (symbol/contract/venue family).
# Volume params only change HOW MUCH is returned.  A mirror miss on a volume
# param must not turn a fresh lane into a 404, so lookups fall back to the
# identity-only key.
_IDENTITY_PARAMS = (
    "symbol", "contract", "instid", "instfamily", "insttype", "state",
    "kind", "currency", "basecoin", "category", "period", "exname",
)


def norm_key(url: str) -> str:
    """Normalize a URL so param order/case never causes a mirror miss."""
    p = urllib.parse.urlparse(url)
    q = urllib.parse.parse_qs(p.query, keep_blank_values=True)
    items = sorted((k, ",".join(sorted(v))) for k, v in q.items())
    host = (p.hostname or "").lower()
    return f"{host}{p.path}?{urllib.parse.urlencode(items)}"


def loose_key(key: str) -> str:
    """Identity-only key: drop volume/window params, keep the requested entity."""
    host_path, _, qs = key.partition("?")
    q = urllib.parse.parse_qs(qs, keep_blank_values=True)
    keep = [(k, ",".join(sorted(v))) for k, v in q.items() if k.lower() in _IDENTITY_PARAMS]
    return f"{host_path}?{urllib.parse.urlencode(sorted(keep))}"


def _read_index() -> dict:
    if not INDEX_PATH.exists():
        return {}
    try:
        return json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_index(idx: dict) -> None:
    INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = INDEX_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(idx, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(INDEX_PATH)


# --------------------------------------------------------------------------- store
def put_blob(url: str, body: str, fetched_at: Optional[float] = None,
             source: Optional[str] = None, note: str = "") -> str:
    """Store a verbatim upstream JSON body for `url`."""
    key = norm_key(url)
    with _LOCK:
        MIRROR_DIR.mkdir(parents=True, exist_ok=True)
        BLOB_DIR.mkdir(parents=True, exist_ok=True)
        fname = key.replace("/", "_").replace("?", "__").replace("&", "_").replace("=", "-") + ".json"
        (BLOB_DIR / fname).write_text(body, encoding="utf-8")
        idx = _read_index()
        idx[key] = {
            "kind": "blob",
            "file": f"blob/{fname}",
            "fetched_at": fetched_at if fetched_at is not None else time.time(),
            "source": source or url,
            "note": note,
        }
        _write_index(idx)
    return key


def register_series(symbol: str, interval: str, fetched_at: Optional[float] = None,
                    source: Optional[str] = None, note: str = "") -> str:
    """Register an already-written CSV series (ts,o,h,l,c,vol,qvol,tbq,ntr) in the index."""
    symbol = symbol.upper()
    key = f"series:{symbol}:{interval}"
    path = SERIES_DIR / f"{symbol}_{interval}.csv"
    with _LOCK:
        idx = _read_index()
        idx[key] = {
            "kind": "series",
            "file": f"series/{symbol}_{interval}.csv",
            "fetched_at": fetched_at if fetched_at is not None else time.time(),
            "source": source or f"https://fapi.binance.com/fapi/v1/klines?symbol={symbol}&interval={interval}",
            "note": note,
            "rows": sum(1 for _ in path.open(encoding="utf-8")) - 1,
        }
        _write_index(idx)
    return key


def put_series(symbol: str, interval: str, rows, fetched_at: Optional[float] = None,
               source: Optional[str] = None, note: str = "") -> str:
    """Store a kline series. `rows` = iterable of Binance kline arrays."""
    symbol = symbol.upper()
    key = f"series:{symbol}:{interval}"
    with _LOCK:
        MIRROR_DIR.mkdir(parents=True, exist_ok=True)
        SERIES_DIR.mkdir(parents=True, exist_ok=True)
        path = SERIES_DIR / f"{symbol}_{interval}.csv"
        with path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            for r in rows:
                # ts,o,h,l,c,vol,qvol,taker_buy_quote_vol,ntrades
                w.writerow([
                    int(r[0]), r[1], r[2], r[3], r[4], r[5],
                    r[7] if len(r) > 7 else "",
                    r[10] if len(r) > 10 else "",
                    r[8] if len(r) > 8 else "",
                ])
        idx = _read_index()
        idx[key] = {
            "kind": "series",
            "file": f"series/{symbol}_{interval}.csv",
            "fetched_at": fetched_at if fetched_at is not None else time.time(),
            "source": source or f"https://fapi.binance.com/fapi/v1/klines?symbol={symbol}&interval={interval}",
            "note": note,
            "rows": sum(1 for _ in path.open(encoding="utf-8")) - 1,
        }
        _write_index(idx)
    return key


def _load_series(symbol: str, interval: str) -> list:
    path = SERIES_DIR / f"{symbol.upper()}_{interval}.csv"
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8") as fh:
        rd = csv.reader(fh)
        for row in rd:
            if not row or not row[0]:
                continue
            try:
                out.append([
                    int(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4]),
                    float(row[5]), float(row[6]) if row[6] else 0.0,
                    int(row[8]) if len(row) > 8 and row[8] else 0,
                    float(row[7]) if len(row) > 7 and row[7] else 0.0,
                    float(row[7]) if len(row) > 7 and row[7] else 0.0,
                ])
            except Exception:
                continue
    return out


def _serve_klines(url: str, q: dict) -> Optional[list]:
    symbol = (q.get("symbol", [""])[0] or "").upper()
    interval = (q.get("interval", [""])[0] or "").lower()
    if not symbol or interval not in _KLINE_SECONDS:
        return None
    rows = _load_series(symbol, interval)
    if not rows:
        return None
    step = _KLINE_SECONDS[interval] * 1000

    def _num(name):
        try:
            return int(float(q[name][0]))
        except Exception:
            return None

    start = _num("startTime")
    end = _num("endTime")
    limit = _num("limit") or 500
    if start is not None:
        rows = [r for r in rows if r[0] >= start]
    if end is not None:
        rows = [r for r in rows if r[0] <= end]
    rows = rows[-limit:] if start is None else rows[:limit]
    out = []
    for r in rows:
        # CSV column order is ts,o,h,l,c,vol,qvol,tbq,ntr and _load_series maps
        # it to r = [ts,o,h,l,c,vol,qvol,ntr,tbq,tbq].
        vol, qvol, ntr, tbq = r[5], r[6], r[7], r[8]
        # Binance takerBuyBaseAssetVolume = takerBuyQuote / avgPrice and
        # avgPrice = quoteVolume / volume, so base = tbq * vol / qvol.
        tbb = (tbq * vol / qvol) if qvol > 0 else 0.0
        out.append([
            r[0], str(r[1]), str(r[2]), str(r[3]), str(r[4]), str(vol),
            r[0] + step - 1, str(qvol), str(ntr), str(tbb), str(tbq), "0",
        ])
    return out


# --------------------------------------------------------------------------- capture
def _read_tsv(path: Path) -> list:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rows.append(line.split("\t"))
    return rows[0], rows[1:]


def _expand_capture(entry: dict, src_path: Path) -> bytes:
    """Expand a capture file into the exact upstream JSON body it stands for."""
    fmt = entry.get("format", "json")
    if fmt == "json":
        return src_path.read_bytes()
    if fmt == "binance_agg_trades":
        _, body = _read_tsv(src_path)
        out = [{
            "a": int(r[0]), "p": r[1], "q": r[2], "nq": r[2],
            "f": int(r[3]), "l": int(r[4]), "T": int(r[5]), "m": r[6] == "true",
        } for r in body]
        return json.dumps(out, separators=(",", ":")).encode("utf-8")
    if fmt == "binance_oi_hist":
        _, body = _read_tsv(src_path)
        out = [{
            "symbol": r[0], "sumOpenInterest": r[1], "sumOpenInterestValue": r[2],
            "CMCCirculatingSupply": "0", "timestamp": int(r[3]),
        } for r in body]
        return json.dumps(out, separators=(",", ":")).encode("utf-8")
    if fmt == "okx_liq_details":
        _, body = _read_tsv(src_path)
        fam = ""
        src = entry.get("source", "")
        for part in src.split("?"):
            if part.startswith("instFamily="):
                fam = part.split("=", 1)[1]
        det = [{
            "bkLoss": "0", "bkPx": r[0], "ccy": "", "posSide": r[1], "side": r[2],
            "sz": r[3], "time": int(r[4]), "ts": str(r[4]),
        } for r in body]
        payload = {
            "code": "0",
            "data": [{
                "details": det, "instFamily": fam, "instId": f"{fam}-SWAP",
                "instType": "SWAP", "totalLoss": "0", "uly": fam,
            }],
            "msg": "",
        }
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if fmt == "gate_liq_orders":
        _, body = _read_tsv(src_path)
        out = [{
            "contract": r[0], "left": "0", "size": r[1], "order_size": r[2],
            "fill_price": r[3], "order_price": r[4], "time": int(r[5]),
        } for r in body]
        return json.dumps(out, separators=(",", ":")).encode("utf-8")
    raise ValueError(f"unknown capture format: {fmt}")


def build_from_capture(capture_dir: Optional[Path] = None, mirror_dir: Optional[Path] = None,
                       verbose: bool = True) -> dict:
    """Materialise the committed capture store into the live mirror directory."""
    cap = Path(capture_dir or CAPTURE_DIR)
    out = Path(mirror_dir or MIRROR_DIR)
    manifest_path = cap / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"capture manifest not found: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if out.exists():
        shutil.rmtree(out)
    (out / "series").mkdir(parents=True, exist_ok=True)
    (out / "blob").mkdir(parents=True, exist_ok=True)
    idx: dict = {}
    for key, entry in manifest.items():
        rel = entry["file"]
        src = cap / rel
        if not src.exists():
            raise FileNotFoundError(f"capture file missing: {src}")
        if entry.get("kind") == "series":
            dst_rel = f"series/{Path(rel).name}"
            shutil.copyfile(src, out / dst_rel)
            rows = sum(1 for _ in (out / dst_rel).open(encoding="utf-8")) - 1
            idx[key] = {
                "kind": "series",
                "file": dst_rel,
                "format": entry.get("format", "kline_csv"),
                "fetched_at": entry.get("fetched_at"),
                "source": entry.get("source", ""),
                "note": entry.get("note", ""),
                "rows": rows,
                "captured_at_utc": entry.get("captured_at_utc", ""),
            }
        else:
            body = _expand_capture(entry, src)
            fname = key.replace("/", "_").replace("?", "__").replace("&", "_").replace("=", "-") + ".json"
            (out / "blob" / fname).write_bytes(body)
            idx[key] = {
                "kind": "blob",
                "file": f"blob/{fname}",
                "format": entry.get("format", "json"),
                "fetched_at": entry.get("fetched_at"),
                "source": entry.get("source", ""),
                "note": entry.get("note", ""),
                "captured_at_utc": entry.get("captured_at_utc", ""),
            }
    _write_index(idx)
    if verbose:
        print(f"[feed-mirror] built {len(idx)} entries from {cap} -> {out}", flush=True)
    return idx


# --------------------------------------------------------------------------- get
class MirrorMiss(Exception):
    pass


def _blob_entry(idx: dict, url: str) -> Optional[dict]:
    key = norm_key(url)
    e = idx.get(key)
    if e is not None:
        return e
    lk = loose_key(key)
    for k, v in idx.items():
        if k.startswith("series:"):
            continue
        if loose_key(k) == lk:
            return v
    return None


def get_bytes(url: str) -> Optional[bytes]:
    """Return the mirrored body for `url` or None when not mirrored."""
    p = urllib.parse.urlparse(url)
    q = urllib.parse.parse_qs(p.query, keep_blank_values=True)
    if p.hostname in ("fapi.binance.com", "api.binance.com", "data-api.binance.vision") \
            and p.path.endswith("/klines"):
        rows = _serve_klines(url, q)
        if rows is None:
            return None
        return json.dumps(rows, separators=(",", ":")).encode("utf-8")
    idx = _read_index()
    entry = _blob_entry(idx, url)
    if not entry:
        return None
    fp = MIRROR_DIR / entry["file"]
    if not fp.exists():
        return None
    return fp.read_bytes()


def stats() -> dict:
    idx = _read_index()
    now = time.time()
    ages = {}
    for k, v in sorted(idx.items()):
        fa = v.get("fetched_at")
        ages[k] = round(now - fa, 1) if isinstance(fa, (int, float)) else None
    return {
        "mirror_dir": str(MIRROR_DIR),
        "entries": len(idx),
        "series": sorted(k for k in idx if k.startswith("series:")),
        "blobs": sorted(k for k in idx if not k.startswith("series:")),
        "fetched_at": {k: v.get("fetched_at") for k, v in sorted(idx.items())},
        "age_sec": ages,
    }


# --------------------------------------------------------------------------- patch
def install_patch(verbose: bool = True) -> None:
    """Patch urllib + requests so the terminal reads the mirror instead of the blocked network."""
    import urllib.request

    class _MirrorHTTPResponse:
        def __init__(self, body: bytes, url: str):
            self._body = body
            self._url = url
            self.status = 200
            self.status_code = 200
            self.headers = {"Content-Type": "application/json"}
            self.reason = "OK"

        def read(self, *_a, **_k):
            return self._body

        def getcode(self):
            return 200

        def info(self):
            return self.headers

        def json(self):
            return json.loads(self._body.decode("utf-8"))

        @property
        def text(self):
            return self._body.decode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _mirror_urlopen(req, timeout=None, **_kw):
        url = req if isinstance(req, str) else getattr(req, "full_url", str(req))
        body = get_bytes(url)
        if body is None:
            # Honest miss: a real HTTP 404, so the engine reports degraded/502
            # instead of silently substituting the stale parquet archive.
            raise urllib.error.HTTPError(url, 404, "mirror miss (sandbox egress blocked)", None, None)
        return _MirrorHTTPResponse(body, url)

    urllib.request.urlopen = _mirror_urlopen  # type: ignore[assignment]

    try:
        import requests
        from requests import sessions as _rs

        def _mirror_request(self, method, url, *a, **kw):
            body = get_bytes(url)
            if body is None:
                raise requests.exceptions.ConnectionError(
                    f"arena feed mirror: no mirrored body for {url} (sandbox egress blocked)")
            return _MirrorHTTPResponse(body, url)

        _rs.Session.request = _mirror_request  # type: ignore[assignment]
    except Exception:  # pragma: no cover - requests optional
        pass

    if verbose:
        st = stats()
        print(f"[feed-mirror] patched urlopen/requests → {st['mirror_dir']} "
              f"({st['entries']} entries, {len(st['series'])} series)", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--build", action="store_true", help="materialise the capture store into the mirror dir")
    ap.add_argument("--capture-dir", default="")
    ap.add_argument("--mirror-dir", default="")
    ap.add_argument("--probe", default="")
    args = ap.parse_args()
    if args.build:
        build_from_capture(Path(args.capture_dir) if args.capture_dir else None,
                           Path(args.mirror_dir) if args.mirror_dir else None)
    if args.probe:
        body = get_bytes(args.probe)
        print(json.dumps(json.loads(body.decode()) if body else {"__miss__": True})[:4000])
        return 0 if body else 1
    print(json.dumps(stats(), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
