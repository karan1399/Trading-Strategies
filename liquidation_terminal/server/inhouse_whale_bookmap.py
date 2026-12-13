#!/usr/bin/env python3
"""
inhouse_whale_bookmap.py — Multi-Venue CoinGlass Large Orderbook & Bookmap Engine

Aggregates live open resting whale walls (`/api/largeTakerOrder/v3`), historical/cancelled
resting wall timelines (`/api/largeTakerOrder/finish/v3`), and executed large taker bubbles
(`/api/largeOrder`) across Binance, OKX, Bybit, Bitget, Gate, and Aster (Perp + Spot),
producing CoinGlass-parity Orderbook statistics plus Bookmap time-price liquidity bands.
"""

from __future__ import annotations

import concurrent.futures
import time
from typing import Any, Dict, List, Optional, Tuple


_DEFAULT_HISTORY_VENUES = ("Binance", "OKX", "Bybit", "Bitget", "Gate")

_TF_TO_CG = {
    "5m": "m5",
    "15m": "m15",
    "30m": "m30",
    "1h": "h1",
    "2h": "h2",
    "4h": "h4",
    "12h": "h12",
    "1d": "d1",
}

_WINDOW_TO_SEC = {
    "12h": 12 * 3600,
    "24h": 24 * 3600,
    "1d": 24 * 3600,
    "3d": 3 * 86400,
    "5d": 5 * 86400,
    "7d": 7 * 86400,
    "14d": 14 * 86400,
    "30d": 30 * 86400,
}


def _to_sec(raw_ts: Any) -> int:
    try:
        v = int(float(raw_ts or 0))
    except (TypeError, ValueError):
        return 0
    if v > 1_000_000_000_000:
        return v // 1000
    return v


def _clean_bookmap_sym(sym: str) -> str:
    s = str(sym or "").upper().strip()
    if s.endswith("USDT") and len(s) > 4:
        s = s[:-4]
    if s in ("GOLD", "XAUT"):
        return "XAU"
    if s in ("SILVER", "XAGT"):
        return "XAG"
    return s


def _parse_wall_row(
    row: Dict[str, Any],
    inst: Dict[str, Any],
    *,
    last_px: float,
    now_s: int,
    is_open: bool,
) -> Optional[Dict[str, Any]]:
    try:
        px = float(row.get("price") or 0.0)
    except (TypeError, ValueError):
        return None
    if px <= 0.0:
        return None

    ex_name = str(inst.get("exName") or row.get("exchange") or "Unknown")
    contract_type = str(inst.get("contractType") or "").strip()
    mkt_type = "Perp" if contract_type or int(inst.get("type") or 1) == 1 else "Spot"
    side_raw = int(row.get("side") or 1)
    side = "ask" if side_raw == 1 else "bid"

    start_at = _to_sec(row.get("startTime") or row.get("currentTime"))
    updated_at = _to_sec(row.get("currentTime") or row.get("startTime")) or start_at
    end_at = None if is_open else (_to_sec(row.get("endTime")) or updated_at)

    init_usd = round(float(row.get("startUsd") or 0.0), 2)
    rem_usd = round(float(row.get("currentUsd") or 0.0), 2)
    fill_usd = round(float(row.get("volUsd") or 0.0), 2)
    fills = int(row.get("count") or 0)
    state_code = int(row.get("state") or (1 if is_open else 2))

    usd = rem_usd if is_open else max(init_usd, rem_usd, fill_usd)
    if usd <= 0.0:
        return None

    if is_open:
        status = "Partially filled" if fill_usd > 0.0 else "Open"
    elif state_code == 3 or (fill_usd > 0.0 and rem_usd <= 0.0):
        status = "Filled"
    else:
        status = "Cancelled"

    dist_pct = round(((px / last_px) - 1.0) * 100.0, 2) if last_px > 0.0 else 0.0
    age_sec = max(0, (now_s if is_open else (end_at or now_s)) - start_at) if start_at > 0 else 0

    return {
        "id": f"{ex_name}:{mkt_type}:{row.get('id') or f'{side}:{px}:{start_at}'}",
        "exchange": ex_name,
        "marketType": mkt_type,
        "side": side,
        "price": px,
        "distPct": dist_pct,
        "initialUsd": init_usd,
        "remainingUsd": rem_usd,
        "filledUsd": fill_usd,
        "usd": round(usd, 2),
        "fillCount": fills,
        "startAt": start_at,
        "updatedAt": updated_at,
        "endAt": end_at,
        "ageSec": age_sec,
        "status": status,
        "isOpen": is_open,
    }


def _parse_large_trade(row: Dict[str, Any], default_ex: str) -> Optional[Dict[str, Any]]:
    try:
        px = float(row.get("price") or 0.0)
        usd = float(row.get("volUsd") or row.get("quoteVol") or 0.0)
    except (TypeError, ValueError):
        return None
    ts = _to_sec(row.get("createTime") or row.get("turnoverTime"))
    if px <= 0.0 or usd <= 0.0 or ts <= 0:
        return None
    side = "sell" if int(row.get("side") or 1) == 1 else "buy"
    return {
        "id": str(row.get("id") or f"{ts}:{px}:{usd}"),
        "ts": ts,
        "price": px,
        "usd": round(usd, 2),
        "side": side,
        "exchange": str(row.get("exchangeName") or default_ex),
    }


def build_whale_bookmap_payload(
    sym: str,
    tf: str = "15m",
    window: str = "3d",
    min_usd: float = 250_000.0,
    market: str = "all",
    exchange: str = "all",
    band_pct: float = 2.0,
) -> Dict[str, Any]:
    """Build CoinGlass Multi-Venue Large Orderbook + Bookmap Bands/Bubbles payload for `sym`."""
    from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol
    from liquidation_terminal.server.inhouse_liq_engine import _cg_fetch_decrypted, load_hybrid_klines_and_oi

    now_s = int(time.time())
    sym_u = _clean_bookmap_sym(sym)
    min_floor = max(10_000.0, float(min_usd or 10_000.0))
    mkt_f = str(market or "all").lower().strip()
    if mkt_f not in ("all", "futures", "spot"):
        mkt_f = "all"
    ex_f = str(exchange or "all").strip()
    tf_k = str(tf or "15m").lower().strip()
    cg_itv = _TF_TO_CG.get(tf_k, "m15")
    win_k = str(window or "3d").lower().strip()
    span_s = _WINDOW_TO_SEC.get(win_k, 3 * 86400)
    start_s = now_s - span_s
    band_lim = max(0.0, float(band_pct or 0.0))

    empty_base: Dict[str, Any] = {
        "ok": True,
        "sym": sym_u,
        "tf": tf_k,
        "window": win_k,
        "minUsd": min_floor,
        "market": mkt_f,
        "exchange": ex_f,
        "bandPct": band_lim,
        "supported": False,
        "reason": "",
        "lastPrice": 0.0,
        "supportedExchanges": [],
        "imbalance": {"bidUsd": 0.0, "askUsd": 0.0, "totalBidUsd": 0.0, "totalAskUsd": 0.0, "bidPct": 50.0, "askPct": 50.0, "bandPct": band_lim},
        "nearestAsk": None,
        "nearestBid": None,
        "largestWall": None,
        "openCount": 0,
        "historyCount": 0,
        "placed1h": 0,
        "cancelled1h": 0,
        "wallStructure": "Unavailable",
        "byExchange": [],
        "openWalls": [],
        "historyWalls": [],
        "bookmapBands": [],
        "largeTrades": [],
        "generatedAt": now_s,
    }

    if not sym_u or is_fx_symbol(sym_u):
        empty_base["reason"] = f"{sym_u or sym} is spot OTC FX with no CoinGlass orderbook stream"
        return empty_base

    sup = _cg_fetch_decrypted(f"https://fapi.coinglass.com/api/largeTakerOrder/support/v3?symbol={sym_u}", ttl_s=600.0)
    if not isinstance(sup, dict):
        empty_base["reason"] = f"Could not reach CoinGlass largeTakerOrder support registry for {sym_u}"
        return empty_base

    fut_list = sup.get("futures") or []
    spot_list = sup.get("spot") or []
    fut_exs = [str(x.get("exchange")) for x in fut_list if x.get("exchange")]
    spot_exs = [str(x.get("exchange")) for x in spot_list if x.get("exchange")]

    if mkt_f == "futures":
        candidate_exs = fut_exs
    elif mkt_f == "spot":
        candidate_exs = spot_exs
    else:
        seen_e = set()
        candidate_exs = []
        for e in fut_exs + spot_exs:
            if e not in seen_e:
                seen_e.add(e)
                candidate_exs.append(e)

    if ex_f.lower() != "all":
        candidate_exs = [e for e in candidate_exs if e.lower() == ex_f.lower()]

    if not candidate_exs:
        empty_base["reason"] = f"No supported exchanges on CoinGlass large orderbook for {sym_u} ({mkt_f})"
        return empty_base

    # Resolve reference last price from local/hybrid klines first
    last_px = 0.0
    try:
        kl, _, _ = load_hybrid_klines_and_oi(sym_u, tf_k if tf_k in _TF_TO_CG else "15m", "24h", include_live_stats=False)
        if kl:
            last_px = float(kl[-1].get("c") or kl[-1].get("close") or 0.0)
    except Exception:
        last_px = 0.0

    # Pick CoinGlass largeOrder taker-bubbles instrument symbol
    large_order_sym = f"Binance_{sym_u}USDT"
    for entry in fut_list:
        if str(entry.get("exchange") or "").lower() == "binance":
            insts = entry.get("instruments") or []
            if insts and insts[0].get("instrumentId"):
                large_order_sym = f"Binance_{insts[0]['instrumentId']}"
            break
    else:
        for entry in fut_list:
            insts = entry.get("instruments") or []
            if entry.get("exchange") and insts and insts[0].get("instrumentId"):
                large_order_sym = f"{entry['exchange']}_{insts[0]['instrumentId']}"
                break

    hist_exs = [e for e in candidate_exs if e in _DEFAULT_HISTORY_VENUES] or candidate_exs[:4]
    hist_exs = hist_exs[:5]

    tasks: List[Tuple[str, str, str]] = []
    for ex in candidate_exs[:7]:
        tasks.append((
            "open",
            ex,
            f"https://fapi.coinglass.com/api/largeTakerOrder/v3?exchange={ex}&symbol={sym_u}&market={mkt_f}&limit=400&minVolUsd={int(min_floor)}",
        ))
    for ex in hist_exs:
        tasks.append((
            "finish",
            ex,
            f"https://fapi.coinglass.com/api/largeTakerOrder/finish/v3?exchange={ex}&symbol={sym_u}&market={mkt_f}&limit=300&minVolUsd={int(min_floor)}&startTime={start_s}&endTime={now_s}",
        ))
    tasks.append((
        "trades",
        "Binance",
        f"https://capi.coinglass.com/api/largeOrder?symbol={large_order_sym}&interval={cg_itv}&startTime={start_s}&endTime={now_s}&minLimit=false",
    ))

    results: List[Tuple[str, str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(_cg_fetch_decrypted, u, 8.0): (kind, ex) for kind, ex, u in tasks}
        for fut in concurrent.futures.as_completed(futs):
            kind, ex = futs[fut]
            try:
                results.append((kind, ex, fut.result()))
            except Exception:
                results.append((kind, ex, None))

    raw_open: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    raw_finish: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    large_trades: List[Dict[str, Any]] = []

    for kind, ex, payload in results:
        if not isinstance(payload, list):
            continue
        if kind == "open":
            for blk in payload:
                inst = blk.get("instrument") or {"exName": ex}
                for row in (blk.get("list") or []):
                    raw_open.append((row, inst))
        elif kind == "finish":
            for blk in payload:
                inst = blk.get("instrument") or {"exName": ex}
                for row in (blk.get("list") or []):
                    raw_finish.append((row, inst))
        elif kind == "trades":
            for blk in payload:
                ex_n = str((blk.get("instrument") or {}).get("exName") or ex)
                for row in (blk.get("list") or []):
                    tr = _parse_large_trade(row, ex_n)
                    if tr is not None:
                        large_trades.append(tr)

    # Derive fallback last_px if klines weren't cached yet
    if last_px <= 0.0 and raw_open:
        asks = [float(r["price"]) for r, _ in raw_open if int(r.get("side") or 1) == 1 and float(r.get("price") or 0) > 0]
        bids = [float(r["price"]) for r, _ in raw_open if int(r.get("side") or 1) == 2 and float(r.get("price") or 0) > 0]
        if asks and bids:
            last_px = 0.5 * (min(asks) + max(bids))
        elif asks:
            last_px = min(asks)
        elif bids:
            last_px = max(bids)

    open_walls_map: Dict[str, Dict[str, Any]] = {}
    for row, inst in raw_open:
        parsed = _parse_wall_row(row, inst, last_px=last_px, now_s=now_s, is_open=True)
        if parsed and parsed["remainingUsd"] >= min_floor:
            open_walls_map[parsed["id"]] = parsed

    hist_walls_map: Dict[str, Dict[str, Any]] = {}
    for row, inst in raw_finish:
        parsed = _parse_wall_row(row, inst, last_px=last_px, now_s=now_s, is_open=False)
        if parsed and parsed["usd"] >= min_floor and parsed["id"] not in open_walls_map:
            hist_walls_map[parsed["id"]] = parsed

    open_walls = sorted(open_walls_map.values(), key=lambda w: (-w["price"], -w["remainingUsd"]))
    history_walls = sorted(hist_walls_map.values(), key=lambda w: -(w["endAt"] or w["updatedAt"]))

    # Summary imbalance (inside +-bandPct when > 0, plus full-book totals)
    tot_bid = sum(w["remainingUsd"] for w in open_walls if w["side"] == "bid")
    tot_ask = sum(w["remainingUsd"] for w in open_walls if w["side"] == "ask")
    if band_lim > 0.0 and last_px > 0.0:
        band_bid = sum(w["remainingUsd"] for w in open_walls if w["side"] == "bid" and abs(w["distPct"]) <= band_lim)
        band_ask = sum(w["remainingUsd"] for w in open_walls if w["side"] == "ask" and abs(w["distPct"]) <= band_lim)
    else:
        band_bid, band_ask = tot_bid, tot_ask

    band_sum = band_bid + band_ask
    if band_sum > 0.0:
        bid_pct = round(band_bid / band_sum * 100.0, 1)
        ask_pct = round(100.0 - bid_pct, 1)
    else:
        bid_pct, ask_pct = 50.0, 50.0

    asks_sorted = sorted([w for w in open_walls if w["side"] == "ask"], key=lambda w: w["price"])
    bids_sorted = sorted([w for w in open_walls if w["side"] == "bid"], key=lambda w: -w["price"])
    nearest_ask = asks_sorted[0] if asks_sorted else None
    nearest_bid = bids_sorted[0] if bids_sorted else None
    largest_wall = max(open_walls, key=lambda w: w["remainingUsd"], default=None)

    one_h_cut = now_s - 3600
    placed_1h = sum(1 for w in open_walls if w["startAt"] >= one_h_cut) + sum(
        1 for w in history_walls if w["startAt"] >= one_h_cut
    )
    cancelled_1h = sum(1 for w in history_walls if (w["endAt"] or 0) >= one_h_cut and w["status"] == "Cancelled")

    if band_bid > band_ask * 1.35:
        structure = "Bid-heavy · net buying"
    elif band_ask > band_bid * 1.35:
        structure = "Ask-heavy · net selling"
    elif tot_bid > tot_ask:
        structure = "Balanced · net buying"
    elif tot_ask > tot_bid:
        structure = "Balanced · net selling"
    else:
        structure = "Balanced"

    by_ex: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for w in open_walls:
        key = (w["exchange"], w["marketType"])
        cur = by_ex.setdefault(key, {
            "exchange": w["exchange"],
            "marketType": w["marketType"],
            "bidUsd": 0.0,
            "askUsd": 0.0,
            "netUsd": 0.0,
            "count": 0,
        })
        if w["side"] == "bid":
            cur["bidUsd"] += w["remainingUsd"]
        else:
            cur["askUsd"] += w["remainingUsd"]
        cur["netUsd"] = cur["bidUsd"] - cur["askUsd"]
        cur["count"] += 1
    by_ex_list = sorted(
        (
            {
                **v,
                "bidUsd": round(v["bidUsd"], 2),
                "askUsd": round(v["askUsd"], 2),
                "netUsd": round(v["netUsd"], 2),
            }
            for v in by_ex.values()
        ),
        key=lambda x: -(x["bidUsd"] + x["askUsd"]),
    )

    # Bookmap bands: combine open walls + top historical bands in timeframe for crisp canvas overlay
    hist_top = sorted(history_walls, key=lambda w: -w["usd"])[:180]
    bookmap_bands = [*open_walls[:140], *hist_top]

    # Executed large trades sorted chronologically; union of newest + largest so current candles always show bubbles
    trade_floor = max(min_floor * 0.25, 25_000.0)
    cand_trades = [t for t in large_trades if t["usd"] >= trade_floor]
    if not cand_trades and large_trades:
        cand_trades = list(large_trades)
    newest_t = sorted(cand_trades, key=lambda t: -t["ts"])[:130]
    biggest_t = sorted(cand_trades, key=lambda t: -t["usd"])[:130]
    seen_t = set()
    filt_trades: List[Dict[str, Any]] = []
    for t in [*newest_t, *biggest_t]:
        tid = t["id"]
        if tid in seen_t:
            continue
        seen_t.add(tid)
        filt_trades.append(t)
        if len(filt_trades) >= 240:
            break
    filt_trades.sort(key=lambda t: t["ts"])

    return {
        "ok": True,
        "sym": sym_u,
        "tf": tf_k,
        "window": win_k,
        "minUsd": min_floor,
        "market": mkt_f,
        "exchange": ex_f,
        "bandPct": band_lim,
        "supported": True,
        "reason": "",
        "lastPrice": round(last_px, 6),
        "supportedExchanges": candidate_exs,
        "imbalance": {
            "bidUsd": round(band_bid, 2),
            "askUsd": round(band_ask, 2),
            "totalBidUsd": round(tot_bid, 2),
            "totalAskUsd": round(tot_ask, 2),
            "bidPct": bid_pct,
            "askPct": ask_pct,
            "bandPct": band_lim,
        },
        "nearestAsk": nearest_ask,
        "nearestBid": nearest_bid,
        "largestWall": largest_wall,
        "openCount": len(open_walls),
        "historyCount": len(history_walls),
        "placed1h": placed_1h,
        "cancelled1h": cancelled_1h,
        "wallStructure": structure,
        "byExchange": by_ex_list,
        "openWalls": open_walls[:300],
        "historyWalls": history_walls[:250],
        "bookmapBands": bookmap_bands,
        "largeTrades": filt_trades,
        "generatedAt": now_s,
    }
