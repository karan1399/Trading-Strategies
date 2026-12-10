"""Thread-safe, schema-validated TTL cache for browser-relayed public exchange data.

Used strictly as a fallback when the backend process is running inside a network-restricted
container (such as Arena's preview sandbox) where direct Python outbound connections to
crypto/FX exchanges are blocked, while the user's browser has direct CORS access to public
exchange REST & WebSocket feeds. Never consulted when direct backend fetches succeed.
"""
from __future__ import annotations

import math
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

_LOCK = threading.Lock()
_SYM_RE = re.compile(r"^[A-Z0-9]{1,16}$")
_VALID_TFS = {"1m", "5m", "15m", "30m", "1h", "2h", "4h", "12h", "1d"}
_VALID_VENUES = {"binance", "bybit", "okx", "hyperliquid", "kraken"}

_KLINES: Dict[Tuple[str, str], Tuple[float, List[Dict[str, float]]]] = {}
_OI: Dict[Tuple[str, str], Tuple[float, Dict[int, float]]] = {}
_LIVE_STATS: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_VENUE_MARKET: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_LIQ_TAPE: Tuple[float, List[Dict[str, Any]]] = (0.0, [])
_GEX_RAW: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_WHALES_RAW: Tuple[float, Dict[str, Any]] = (0.0, {})
_INSTITUTIONAL_RAW: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def _norm_sym(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    s = raw.strip().upper()
    if s.endswith("USDT") and len(s) > 4:
        s = s[:-4]
    return s if _SYM_RE.match(s) else None


def _fin(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def clear_bridge_cache() -> None:
    global _LIQ_TAPE, _WHALES_RAW
    with _LOCK:
        _KLINES.clear()
        _OI.clear()
        _LIVE_STATS.clear()
        _VENUE_MARKET.clear()
        _LIQ_TAPE = (0.0, [])
        _GEX_RAW.clear()
        _WHALES_RAW = (0.0, {})
        _INSTITUTIONAL_RAW.clear()


def has_recent_bridge_activity(max_age_s: float = 120.0) -> bool:
    now = time.time()
    with _LOCK:
        if _LIQ_TAPE[0] and (now - _LIQ_TAPE[0]) <= max_age_s:
            return True
        if _WHALES_RAW[0] and (now - _WHALES_RAW[0]) <= max_age_s:
            return True
        for ts_v, _ in _LIVE_STATS.values():
            if (now - ts_v) <= max_age_s:
                return True
        for ts_v, _ in _KLINES.values():
            if (now - ts_v) <= max_age_s:
                return True
    return False


def store_bridge_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and store browser-relayed market data; returns summary of accepted keys."""
    global _LIQ_TAPE, _WHALES_RAW
    if not isinstance(payload, dict):
        raise ValueError("Bridge payload must be a JSON object")

    now = time.time()
    touched_syms: set[str] = set()
    accepted = {
        "klines": 0,
        "oi": 0,
        "liveStats": 0,
        "venueMarket": 0,
        "liqTape": 0,
        "gex": 0,
        "whales": 0,
        "institutional": 0,
    }

    # 1. Klines: {"SOL": {"1h": [{ts, o, h, l, c, vol_base, qvol, taker_buy_qvol}, ...]}}
    raw_klines = payload.get("klines")
    if isinstance(raw_klines, dict):
        for sym_k, tf_map in list(raw_klines.items())[:25]:
            sym_u = _norm_sym(sym_k)
            if not sym_u or not isinstance(tf_map, dict):
                continue
            for tf_k, rows in list(tf_map.items())[:10]:
                tf_s = str(tf_k).strip().lower()
                if tf_s not in _VALID_TFS or not isinstance(rows, list):
                    continue
                by_ts: Dict[int, Dict[str, float]] = {}
                for r in rows[-800:]:
                    if not isinstance(r, dict):
                        continue
                    ts_f = _fin(r.get("ts"))
                    o_f = _fin(r.get("o"))
                    h_f = _fin(r.get("h"))
                    l_f = _fin(r.get("l"))
                    c_f = _fin(r.get("c"))
                    if (
                        ts_f is None or o_f is None or h_f is None or l_f is None or c_f is None
                        or ts_f <= 946684800 or ts_f > now + 86400
                        or o_f <= 0 or h_f <= 0 or l_f <= 0 or c_f <= 0
                        or h_f < max(o_f, c_f) * 0.9999 or l_f > min(o_f, c_f) * 1.0001
                    ):
                        continue
                    vb = max(0.0, _fin(r.get("vol_base")) or 0.0)
                    qv = max(0.0, _fin(r.get("qvol")) or (vb * c_f))
                    tbq = max(0.0, min(qv if qv > 0 else 1e18, _fin(r.get("taker_buy_qvol")) or (0.5 * qv)))
                    ts_i = int(ts_f)
                    by_ts[ts_i] = {
                        "ts": ts_i,
                        "o": o_f,
                        "h": max(h_f, o_f, c_f),
                        "l": min(l_f, o_f, c_f),
                        "c": c_f,
                        "vol_base": vb,
                        "qvol": qv,
                        "taker_buy_qvol": tbq,
                    }
                if by_ts:
                    clean_rows = [by_ts[k] for k in sorted(by_ts.keys())]
                    with _LOCK:
                        prev = _KLINES.get((sym_u, tf_s))
                        if prev and (now - prev[0]) < 300.0:
                            merged = {c["ts"]: c for c in prev[1]}
                            merged.update({c["ts"]: c for c in clean_rows})
                            clean_rows = [merged[k] for k in sorted(merged.keys())[-800:]]
                        _KLINES[(sym_u, tf_s)] = (now, clean_rows)
                    touched_syms.add(sym_u)
                    accepted["klines"] += len(clean_rows)

    # 2. Open Interest: {"SOL": {"1h": {"1796600000": 12345.6, ...}}}
    raw_oi = payload.get("oi")
    if isinstance(raw_oi, dict):
        for sym_k, tf_map in list(raw_oi.items())[:25]:
            sym_u = _norm_sym(sym_k)
            if not sym_u or not isinstance(tf_map, dict):
                continue
            for tf_k, pts in list(tf_map.items())[:10]:
                tf_s = str(tf_k).strip().lower()
                if tf_s not in _VALID_TFS or not isinstance(pts, dict):
                    continue
                clean_oi: Dict[int, float] = {}
                for ts_str, v_raw in list(pts.items())[:1000]:
                    ts_f = _fin(ts_str)
                    oi_f = _fin(v_raw)
                    if ts_f is not None and oi_f is not None and ts_f > 946684800 and oi_f > 0:
                        clean_oi[int(ts_f)] = oi_f
                if clean_oi:
                    with _LOCK:
                        prev_oi = _OI.get((sym_u, tf_s))
                        if prev_oi and (now - prev_oi[0]) < 300.0:
                            merged_oi = dict(prev_oi[1])
                            merged_oi.update(clean_oi)
                            if len(merged_oi) > 1200:
                                for old_k in sorted(merged_oi.keys())[:-1000]:
                                    merged_oi.pop(old_k, None)
                            clean_oi = merged_oi
                        _OI[(sym_u, tf_s)] = (now, clean_oi)
                    touched_syms.add(sym_u)
                    accepted["oi"] += len(clean_oi)

    # 3. Live Stats: {"SOL": {lastPrice, markPrice, pct24h, vol24hUsd, liveOiCoin, liveOiUsd, fundingRatePct, nextFundingTimeMs}}
    raw_ls = payload.get("liveStats")
    if isinstance(raw_ls, dict):
        for sym_k, st_obj in list(raw_ls.items())[:25]:
            sym_u = _norm_sym(sym_k)
            if not sym_u or not isinstance(st_obj, dict):
                continue
            lp = _fin(st_obj.get("lastPrice")) or _fin(st_obj.get("markPrice"))
            if lp is None or lp <= 0:
                continue
            mp = _fin(st_obj.get("markPrice"))
            pct = _fin(st_obj.get("pct24h"))
            vol_u = _fin(st_obj.get("vol24hUsd"))
            oi_c = _fin(st_obj.get("liveOiCoin"))
            oi_u = _fin(st_obj.get("liveOiUsd"))
            fr = _fin(st_obj.get("fundingRatePct"))
            nft = _fin(st_obj.get("nextFundingTimeMs"))
            clean_st = {
                "binanceSymbol": f"{sym_u}USDT",
                "lastPrice": lp,
                "markPrice": mp if (mp is not None and mp > 0) else lp,
                "pct24h": round(pct, 3) if pct is not None else None,
                "vol24hUsd": round(vol_u, 2) if (vol_u is not None and vol_u >= 0) else None,
                "liveOiCoin": round(oi_c, 4) if (oi_c is not None and oi_c > 0) else None,
                "liveOiUsd": round(oi_u, 2) if (oi_u is not None and oi_u > 0) else (round(oi_c * lp, 2) if (oi_c is not None and oi_c > 0) else None),
                "fundingRatePct": round(fr, 5) if fr is not None else None,
                "nextFundingTimeMs": int(nft) if (nft is not None and nft > 0) else None,
            }
            with _LOCK:
                _LIVE_STATS[sym_u] = (now, clean_st)
            touched_syms.add(sym_u)
            accepted["liveStats"] += 1

    # 4. Multi-Venue Depth & Trades: {"SOL": {"binance": {"bids": [[px, qty], ...], "asks": [...], "trades": [{t, price, qty, side}]}}}
    raw_vm = payload.get("venueMarket")
    if isinstance(raw_vm, dict):
        for sym_k, v_map in list(raw_vm.items())[:10]:
            sym_u = _norm_sym(sym_k)
            if not sym_u or not isinstance(v_map, dict):
                continue
            clean_venues: Dict[str, Dict[str, Any]] = {}
            for v_name, v_data in v_map.items():
                vn = str(v_name).strip().lower()
                if vn not in _VALID_VENUES or not isinstance(v_data, dict):
                    continue
                bids_out: List[Tuple[float, float]] = []
                asks_out: List[Tuple[float, float]] = []
                trades_out: List[Dict[str, Any]] = []
                for row in (v_data.get("bids") or [])[:60]:
                    if isinstance(row, (list, tuple)) and len(row) >= 2:
                        px, q = _fin(row[0]), _fin(row[1])
                        if px is not None and q is not None and px > 0 and q > 0:
                            bids_out.append((px, q))
                for row in (v_data.get("asks") or [])[:60]:
                    if isinstance(row, (list, tuple)) and len(row) >= 2:
                        px, q = _fin(row[0]), _fin(row[1])
                        if px is not None and q is not None and px > 0 and q > 0:
                            asks_out.append((px, q))
                bids_out.sort(key=lambda x: -x[0])
                asks_out.sort(key=lambda x: x[0])
                if bids_out and asks_out and bids_out[0][0] >= asks_out[0][0]:
                    bids_out, asks_out = [], []
                for tr in (v_data.get("trades") or [])[:1000]:
                    if not isinstance(tr, dict):
                        continue
                    t_f = _fin(tr.get("t"))
                    px_f = _fin(tr.get("price"))
                    q_f = _fin(tr.get("qty"))
                    sd = str(tr.get("side") or "").lower()
                    if t_f and px_f and q_f and t_f > 0 and px_f > 0 and q_f > 0 and sd in ("buy", "sell"):
                        trades_out.append({"t": int(t_f), "price": px_f, "qty": q_f, "side": sd})
                if bids_out or asks_out or trades_out:
                    clean_venues[vn] = {"bids": bids_out, "asks": asks_out, "trades": trades_out}
            if clean_venues:
                with _LOCK:
                    _VENUE_MARKET[sym_u] = (now, clean_venues)
                touched_syms.add(sym_u)
                accepted["venueMarket"] += len(clean_venues)

    # 5. Liquidation Tape: {"checked": true, "events": [{t, sym, venue, side, price, qty, usd}]}
    raw_tape = payload.get("liqTape")
    if isinstance(raw_tape, dict) and raw_tape.get("checked") is True:
        ev_in = raw_tape.get("events")
        if isinstance(ev_in, list):
            clean_evs: List[Dict[str, Any]] = []
            for ev in ev_in[:300]:
                if not isinstance(ev, dict):
                    continue
                t_f = _fin(ev.get("t"))
                px_f = _fin(ev.get("price"))
                q_f = _fin(ev.get("qty"))
                u_f = _fin(ev.get("usd"))
                ev_sym = _norm_sym(ev.get("sym"))
                sd = str(ev.get("side") or "").lower()
                vn = str(ev.get("venue") or "okx").lower()[:16]
                if t_f and px_f and ev_sym and t_f > 0 and px_f > 0 and sd in ("long", "short"):
                    qty_v = q_f if (q_f is not None and q_f > 0) else ((u_f / px_f) if (u_f and u_f > 0) else 0.0)
                    usd_v = u_f if (u_f is not None and u_f > 0) else (qty_v * px_f)
                    if qty_v > 0 and usd_v > 0:
                        clean_evs.append({
                            "t": int(t_f),
                            "sym": ev_sym,
                            "venue": vn,
                            "side": sd,
                            "price": px_f,
                            "qty": qty_v,
                            "usd": round(usd_v, 2),
                        })
            with _LOCK:
                prev_t, prev_evs = _LIQ_TAPE
                merged_map: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
                if prev_t and (now - prev_t) < 600.0:
                    for e0 in prev_evs:
                        merged_map[(e0["sym"], e0["venue"], e0["side"], round(e0["price"], 5), e0["t"] // 1000)] = e0
                for e1 in clean_evs:
                    merged_map[(e1["sym"], e1["venue"], e1["side"], round(e1["price"], 5), e1["t"] // 1000)] = e1
                merged_list = sorted(merged_map.values(), key=lambda x: (-x["t"], -x["usd"]))[:300]
                _LIQ_TAPE = (now, merged_list)
            accepted["liqTape"] = len(clean_evs) + 1

    # 6. Options GEX Raw: {"SOL": {"deribit": [...], "bybit": [...]}}
    raw_gex = payload.get("gexRaw")
    if isinstance(raw_gex, dict):
        for sym_k, g_obj in list(raw_gex.items())[:8]:
            sym_u = _norm_sym(sym_k)
            if not sym_u or not isinstance(g_obj, dict):
                continue
            out_g: Dict[str, Any] = {}
            if isinstance(g_obj.get("deribit"), list):
                out_g["deribit"] = {"result": g_obj["deribit"][:2500]}
            if isinstance(g_obj.get("bybit"), list):
                out_g["bybit"] = {"retCode": 0, "result": {"list": g_obj["bybit"][:2500]}}
            if out_g:
                with _LOCK:
                    _GEX_RAW[sym_u] = (now, out_g)
                touched_syms.add(sym_u)
                accepted["gex"] += 1

    # 7. Hyperliquid Whales Raw: {"mids": {...}, "xyzMids": {...}, "wallets": [{"address": ..., "dex": "main", "orders": [...], "state": {...}}]}
    raw_whales = payload.get("whalesRaw")
    if isinstance(raw_whales, dict) and isinstance(raw_whales.get("wallets"), list):
        mids_clean: Dict[str, float] = {}
        for mk, mv in list((raw_whales.get("mids") or {}).items())[:600]:
            fv = _fin(mv)
            if isinstance(mk, str) and fv is not None and fv > 0:
                mids_clean[mk[:24]] = fv
        xyz_mids_clean: Dict[str, float] = {}
        for mk, mv in list((raw_whales.get("xyzMids") or {}).items())[:300]:
            fv = _fin(mv)
            if isinstance(mk, str) and fv is not None and fv > 0:
                xyz_mids_clean[mk[:24]] = fv
        wallets_clean: Dict[Tuple[str, str], Tuple[List[Dict[str, Any]], Dict[str, Any]]] = {}
        for w in raw_whales["wallets"][:40]:
            if not isinstance(w, dict):
                continue
            addr = str(w.get("address") or "").strip().lower()
            dex = str(w.get("dex") or "main").strip().lower()
            if not re.match(r"^0x[0-9a-f]{40}$", addr) or dex not in ("main", "xyz"):
                continue
            orders = w.get("orders") if isinstance(w.get("orders"), list) else []
            state = w.get("state") if isinstance(w.get("state"), dict) else {}
            wallets_clean[(addr, dex)] = (orders[:300], state)
        if wallets_clean:
            with _LOCK:
                _WHALES_RAW = (now, {"mids": mids_clean, "xyzMids": xyz_mids_clean, "wallets": wallets_clean})
            accepted["whales"] = len(wallets_clean)

    # 8. Institutional BTC chain snapshot: {"blackrock-ibit-btc": {"blocks": [...], "address": {...}, "txs": [...]}}
    raw_inst = payload.get("institutionalRaw")
    if isinstance(raw_inst, dict):
        for entry_id, i_obj in list(raw_inst.items())[:8]:
            if not isinstance(entry_id, str) or not re.match(r"^[a-z0-9\-]{3,48}$", entry_id) or not isinstance(i_obj, dict):
                continue
            if isinstance(i_obj.get("blocks"), list) and isinstance(i_obj.get("address"), dict) and isinstance(i_obj.get("txs"), list):
                with _LOCK:
                    _INSTITUTIONAL_RAW[entry_id] = (now, {
                        "blocks": i_obj["blocks"][:5],
                        "address": i_obj["address"],
                        "txs": i_obj["txs"][:60],
                    })
                accepted["institutional"] += 1

    return {"accepted": accepted, "touchedSyms": sorted(touched_syms)}


def _resample_bridge_klines(rows: List[Dict[str, float]], bucket_s: int) -> List[Dict[str, float]]:
    if not rows or bucket_s <= 0:
        return []
    buckets: Dict[int, Dict[str, float]] = {}
    for row in sorted(rows, key=lambda c: int(c["ts"])):
        bts = int(row["ts"]) - (int(row["ts"]) % bucket_s)
        cur = buckets.get(bts)
        if cur is None:
            buckets[bts] = {
                "ts": bts,
                "o": float(row["o"]),
                "h": float(row["h"]),
                "l": float(row["l"]),
                "c": float(row["c"]),
                "vol_base": float(row.get("vol_base") or 0.0),
                "qvol": float(row.get("qvol") or 0.0),
                "taker_buy_qvol": float(row.get("taker_buy_qvol") or 0.0),
            }
        else:
            cur["h"] = max(cur["h"], float(row["h"]))
            cur["l"] = min(cur["l"], float(row["l"]))
            cur["c"] = float(row["c"])
            cur["vol_base"] += float(row.get("vol_base") or 0.0)
            cur["qvol"] += float(row.get("qvol") or 0.0)
            cur["taker_buy_qvol"] += float(row.get("taker_buy_qvol") or 0.0)
    return [buckets[k] for k in sorted(buckets.keys())]


def get_bridge_klines(sym: str, tf: str, max_age_s: float = 120.0) -> List[Dict[str, float]]:
    sym_u = _norm_sym(sym)
    if not sym_u:
        return []
    tf_s = str(tf).strip().lower()
    resample_map = {"30m": ("15m", 1800), "4h": ("1h", 14400)}
    with _LOCK:
        hit = _KLINES.get((sym_u, tf_s))
        if hit and (time.time() - hit[0]) <= max_age_s:
            return [dict(c) for c in hit[1]]
        fb = resample_map.get(tf_s)
        if fb:
            src_tf, bucket_s = fb
            src_hit = _KLINES.get((sym_u, src_tf))
            if src_hit and (time.time() - src_hit[0]) <= max_age_s:
                return _resample_bridge_klines(src_hit[1], bucket_s)
    return []


def get_bridge_oi(sym: str, tf: str, max_age_s: float = 120.0) -> Dict[int, float]:
    sym_u = _norm_sym(sym)
    if not sym_u:
        return {}
    tf_s = str(tf).strip().lower()
    with _LOCK:
        hit = _OI.get((sym_u, tf_s))
        if hit and (time.time() - hit[0]) <= max_age_s:
            return dict(hit[1])
    return {}


def get_bridge_live_stats(sym: str, max_age_s: float = 45.0) -> Optional[Dict[str, Any]]:
    sym_u = _norm_sym(sym)
    if not sym_u:
        return None
    with _LOCK:
        hit = _LIVE_STATS.get(sym_u)
        if hit and (time.time() - hit[0]) <= max_age_s:
            return dict(hit[1])
    return None


def get_bridge_venue_market(sym: str, max_age_s: float = 45.0) -> Optional[Dict[str, Dict[str, Any]]]:
    sym_u = _norm_sym(sym)
    if not sym_u:
        return None
    with _LOCK:
        hit = _VENUE_MARKET.get(sym_u)
        if hit and (time.time() - hit[0]) <= max_age_s:
            return dict(hit[1])
    return None


def get_bridge_liq_tape(max_age_s: float = 60.0) -> Optional[List[Dict[str, Any]]]:
    with _LOCK:
        ts_v, evs = _LIQ_TAPE
        if ts_v and (time.time() - ts_v) <= max_age_s:
            return [dict(e) for e in evs]
    return None


def get_bridge_gex_raw(sym: str, max_age_s: float = 120.0) -> Optional[Dict[str, Any]]:
    sym_u = _norm_sym(sym)
    if not sym_u:
        return None
    with _LOCK:
        hit = _GEX_RAW.get(sym_u)
        if hit and (time.time() - hit[0]) <= max_age_s:
            return dict(hit[1])
    return None


def get_bridge_whales_raw(max_age_s: float = 90.0) -> Optional[Dict[str, Any]]:
    with _LOCK:
        ts_v, data = _WHALES_RAW
        if ts_v and (time.time() - ts_v) <= max_age_s:
            return dict(data)
    return None


def get_bridge_institutional_raw(entry_id: str, max_age_s: float = 150.0) -> Optional[Dict[str, Any]]:
    with _LOCK:
        hit = _INSTITUTIONAL_RAW.get(entry_id)
        if hit and (time.time() - hit[0]) <= max_age_s:
            return dict(hit[1])
    return None
