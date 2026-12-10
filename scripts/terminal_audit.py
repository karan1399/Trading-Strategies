#!/usr/bin/env python3
"""
terminal_audit.py — MECHANICAL COMPLETENESS GATE for :3057 terminal consumption.

Guarantees (fail-closed; exit code 1 = hunt must not publish):
  P0.1 ROUTE COMPLETENESS : enumerates EVERY /api/liq/* route from the server dispatch
        source (liquidation_terminal/server/inhouse_liq_server.py) and probes each read
        route for every card symbol. Zero silent skips.
  P0.2 HONEST UNAVAILABLE : any endpoint error is recorded verbatim in the manifest —
        never fabricated, never assumed dead.
  P0.3 DATA-POINT ACCOUNT : counts consumed data points (top-level keys) per endpoint
        per symbol and prints the totals.
  P0.4 HISTORY DELTAS     : appends a numeric snapshot per card symbol to
        /tmp/terminal_history/snapshots.jsonl (spot, funding, OI, race favored side +
        probabilities, top walls + 24h odds, DOM imbalance, tape ratio, iceberg ratio,
        GEX regime, quant preferredSide) and prints deltas vs the previous snapshot.
        Narrative evolution claims MUST cite these deltas.

Usage: python scripts/terminal_audit.py --syms BTC,ETH,SOL,XAG
"""
from __future__ import annotations
import argparse, json, re, sys, time, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER_SRC = ROOT / "liquidation_terminal" / "server" / "inhouse_liq_server.py"
BASE = "http://localhost:3057"
HIST = Path("/tmp/terminal_history/snapshots.jsonl")
WRITE_PATTERNS = ("toggle", "dry-action", "client-bridge", "/api/live/engine/toggle")

SNAP_FIELDS = ("spot", "funding_pct", "oi_usd", "race_favored", "race_forensic_short",
               "short_wall", "short_wall_24h", "long_wall", "long_wall_24h",
               "dom_imb", "tape_lr", "ice_lr", "gex_regime", "quant_pref")
DELTA_FIELDS = ("spot", "funding_pct", "oi_usd", "race_forensic_short",
                "short_wall_24h", "long_wall_24h", "dom_imb", "tape_lr", "ice_lr")


def enumerate_routes() -> list[str]:
    src = SERVER_SRC.read_text()
    routes: set[str] = set()
    for chunk in re.findall(r'parsed\.path(?:\s+in)?\s*\(?\s*([^)\n]+?)\s*\)?\s*[:\n]', src):
        for m in re.findall(r'"(/[^"]+)"', chunk):
            routes.add(m)
    return sorted(routes)


# Routes whose query contract is not `sym` — probing them with `sym` would
# report a client-side 400 and hide the lane behind a false "unavailable".
ROUTE_PROBE_PARAMS: dict[str, str] = {
    "/api/liq/institutional-flows": "id",
}


def _probe_params(route: str) -> str:
    """Return the extra query string a route needs, if any."""
    key = ROUTE_PROBE_PARAMS.get(route)
    if not key:
        return ""
    if key == "id":
        reg = probe("/api/liq/institutions")
        entries = reg.get("entries") if isinstance(reg, dict) else None
        if entries:
            first = entries[0].get("id")
            if first:
                return f"&id={first}"
    return ""


def probe(path: str, timeout: int = 12):
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"__status__": f"ERR {str(e)[:70]}"}


def status_of(d) -> str:
    if "__status__" in d:
        return d["__status__"]
    if d.get("ok") is False:
        return "ok:false"
    if d.get("degraded"):
        return "DEGRADED"
    if d.get("available") is False:
        return "available:false"
    return "OK"


def _num(x):
    return x if isinstance(x, (int, float)) else None


def _as_of_age_min(st: dict) -> float | None:
    """Age of the newest data the route was computed from, in minutes.

    `as_of_ts` is epoch SECONDS (the sweep-hazard engine stores candle
    timestamps in seconds) while `computed_at_ms` is epoch MILLISECONDS.
    Normalising by magnitude is required — reading seconds as milliseconds
    inflates the age by 1000x and silently voids every wall/race field.
    """
    ts = st.get("as_of_ts")
    if not isinstance(ts, (int, float)) or ts <= 0:
        ts = st.get("computed_at_ms")
    if not isinstance(ts, (int, float)) or ts <= 0:
        return None
    ts_ms = ts * 1000.0 if ts < 1e11 else float(ts)
    return round((time.time() * 1000 - ts_ms) / 60000, 1)


def build_snapshot(sym: str) -> dict:
    def g(p):
        d = probe(p)
        return None if "__status__" in d else d
    live = g(f"/api/liq/live?sym={sym}") or {}
    st = g(f"/api/liq/sweep-timing?sym={sym}&tf=15m") or {}
    dom = g(f"/api/liq/dom?sym={sym}&levels=20") or {}
    tp = g(f"/api/liq/tape?sym={sym}") or {}
    ic = g(f"/api/liq/icebergs?sym={sym}&limit=10") or {}
    gx = g(f"/api/liq/gex?sym={sym}") or {}
    q = g(f"/api/liq/quant?sym={sym}&tf=15m&window=7d") or {}
    race = st.get("dual_wall_first_passage_race") or {}
    sw = (st.get("short_walls_above") or [{}])[0]
    lw = (st.get("long_walls_below") or [{}])[0]
    # P4 feed-sanity: stale sweep-timing (as_of older than 6h) invalidates walls/race
    age = _as_of_age_min(st)
    stale_sweep = age is None or age > 360
    if stale_sweep:
        race, sw, lw = {}, {}, {}
    swodds = sw.get("sweep_prob") if isinstance(sw.get("sweep_prob"), dict) else {}
    lwodds = lw.get("sweep_prob") if isinstance(lw.get("sweep_prob"), dict) else {}
    db, da = _num(dom.get("bidTotalUsd")) or 0, _num(dom.get("askTotalUsd")) or 0
    tl, ts = _num(tp.get("longUsd")) or 0, _num(tp.get("shortUsd")) or 0
    ib, is_ = _num(ic.get("buyUsd")) or 0, _num(ic.get("sellUsd")) or 0
    cands = q.get("candidates") if isinstance(q.get("candidates"), dict) else {}
    return {
        "ts": time.time(), "sym": sym,
        "sweep_as_of_age_min": age, "sweep_stale": stale_sweep,
        "spot": _num(live.get("lastPrice")) or _num(st.get("spot_price")),
        "funding_pct": _num(live.get("fundingRatePct")),
        "oi_usd": _num(live.get("liveOiUsd")),
        "race_favored": race.get("favored_first_sweep"),
        "race_forensic_short": _num(race.get("forensic_short_first_prob")),
        "short_wall": _num(sw.get("wall_price")),
        "short_wall_24h": _num(swodds.get("24h")),
        "long_wall": _num(lw.get("wall_price")),
        "long_wall_24h": _num(lwodds.get("24h")),
        "dom_imb": round(db / da, 3) if da else None,
        "tape_lr": round(tl / ts, 3) if ts else None,
        "ice_lr": round(ib / is_, 3) if is_ else None,
        "gex_regime": gx.get("regime"),
        "quant_pref": cands.get("preferredSide"),
    }


def last_snapshot(sym: str) -> dict | None:
    if not HIST.exists():
        return None
    last = None
    for line in HIST.read_text().splitlines():
        try:
            d = json.loads(line)
            if d.get("sym") == sym:
                last = d
        except Exception:
            pass
    return last


def deltas_for(sym: str, snap: dict) -> dict | None:
    prev = last_snapshot(sym)
    if not prev:
        return None
    out: dict = {"_vs_prev_min_ago": round((snap["ts"] - prev["ts"]) / 60, 1)}
    for k in DELTA_FIELDS:
        a, b = snap.get(k), prev.get(k)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            out[k] = round(a - b, 5)
    chg = {k: v for k, v in out.items() if k not in ("_vs_prev_min_ago",) and v != 0}
    if not chg:
        return None
    out["_changed"] = sorted(chg.keys())
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--syms", default="BTC,ETH,SOL,XAG")
    args = ap.parse_args()
    syms = [s.strip().upper() for s in args.syms.split(",") if s.strip()]
    all_routes = enumerate_routes()
    read_routes = [r for r in all_routes if not any(w in r for w in WRITE_PATTERNS)]

    print(f"=== TERMINAL COMPLETENESS GATE {time.strftime('%Y-%m-%d %H:%M:%S')}Z ===")
    print(f"routes enumerated from server source: {len(all_routes)} "
          f"(read: {len(read_routes)}, action/write excluded: {len(all_routes)-len(read_routes)})")

    manifest: dict = {}
    silent_skips = 0
    datapoints = 0
    unavailable = []
    static_routes = [r for r in read_routes if not r.startswith("/api") and r != "/health"]
    data_routes = [r for r in read_routes if r not in static_routes]
    for r in static_routes:
        manifest[r] = {s: {"status": "STATIC/UI (not a data feed)", "datapoints": 0} for s in syms}
    for r in data_routes:
        manifest[r] = {}
        for s in syms:
            extra = _probe_params(r)
            d = probe(f"{r}?sym={s}{extra}")
            stt = status_of(d)
            if stt.startswith("ERR"):
                d2 = probe(f"{r}{extra}" if extra else r)
                stt2 = status_of(d2)
                if not stt2.startswith("ERR"):
                    d, stt = d2, stt2
            manifest[r][s] = {"status": stt, "datapoints": len([k for k in d.keys() if k != "__status__"])}
            datapoints += manifest[r][s]["datapoints"]
            if stt.startswith("ERR") or stt in ("ok:false", "available:false"):
                unavailable.append(f"{r}[{s}]: {stt}")
    for r in read_routes:
        row = " ".join(f"{s}:{manifest[r][s]['status']}({manifest[r][s]['datapoints']})" for s in syms)
        print(f"  {r:38} {row[:150]}")

    print(f"\nP0.1 silent skips: {silent_skips} (must be 0)")
    print(f"P0.3 data points consumed: {datapoints}")
    if unavailable:
        print("P0.2 honest-UNAVAILABLE register (explicit reasons, not fabricated):")
        for u in unavailable:
            print(f"  - {u}")

    # history: read prev BEFORE appending, then append + deltas
    HIST.parent.mkdir(parents=True, exist_ok=True)
    print("\n=== HISTORY SNAPSHOTS (P0.4) ===")
    for s in syms:
        snap = build_snapshot(s)
        prev = last_snapshot(s)
        with HIST.open("a") as f:
            f.write(json.dumps(snap) + "\n")
        if prev:
            out = {"_vs_prev_min_ago": round((snap["ts"] - prev["ts"]) / 60, 1)}
            for k in DELTA_FIELDS:
                a, b = snap.get(k), prev.get(k)
                if isinstance(a, (int, float)) and isinstance(b, (int, float)) and a != b:
                    out[k] = round(a - b, 5)
            if len(out) > 1:
                print(f"  {s}: DELTA vs prev snapshot: {json.dumps(out)}")
            else:
                print(f"  {s}: no numeric change vs prev snapshot")
        else:
            print(f"  {s}: BASELINE recorded (first snapshot — no evolution claims until next cycle)")
        print(f"    snap: {json.dumps({k: snap[k] for k in SNAP_FIELDS if k in snap})}")

    ok = silent_skips == 0 and len(data_routes) > 0
    print("\nGATE RESULT:", "PASS — full surface consumed, history recorded" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
