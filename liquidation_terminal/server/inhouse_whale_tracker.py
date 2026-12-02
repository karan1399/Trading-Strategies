#!/usr/bin/env python3
"""
inhouse_whale_tracker.py — Live Hyperliquid / Hyperdash Whale Resting Orders & Position Tracker

Queries live Hyperliquid Mainnet Leaderboard (`stats-data.hyperliquid.xyz/Mainnet/leaderboard`)
and real-time account state (`api.hyperliquid.xyz/info`: `frontendOpenOrders`,
`clearinghouseState`, `allMids`) across both main crypto perps and `xyz` HIP-3 TradFi perps.

Displays each whale's verified leaderboard/custom name when available, falling back cleanly
to shortened/full wallet address (`0x1234…abcd`) with direct Hyperdash trader profile links.
"""

from __future__ import annotations

import concurrent.futures
import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests

PKG_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LB_CACHE_PATH = PKG_ROOT / "data" / "hl_leaderboard_cache.json"

HL_LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
HL_INFO_URL = "https://api.hyperliquid.xyz/info"

_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_SESSION = requests.Session()
_SESSION.headers.update({
    "User-Agent": "CG-Terminal-3057/1.0",
    "Accept": "application/json",
    "Accept-Encoding": "gzip, deflate",
})

# Verified addresses present in workspace scripts (`scripts/ops/repair_fills.py`, `scripts/desk/rounds/make_charts.py`)
# and live Hyperliquid Mainnet leaderboard observations (zero invented names).
KNOWN_WALLET_SEEDS: Dict[str, Dict[str, Any]] = {
    "0x76987ceada087975a0cedef7753f25bf86234480": {
        "name": "Selini Capital #3",
        "source": "verified_seed",
        "accountValueUsd": 2400000.0,
        "dayVlmUsd": 5000000.0,
        "allTimePnlUsd": 2400000.0,
    },
    "0x7fdafde5cfb5465924316eced2d3715494c517d1": {
        "name": "BobbyBigSize",
        "source": "hyperliquid_leaderboard",
        "accountValueUsd": 32288850.0,
        "dayVlmUsd": 73364416.0,
        "allTimePnlUsd": 184276826.0,
    },
    "0x7b7f72a28fe109fa703eeed7984f2a8a68fedee2": {
        "name": "beatmaker1@proton.me",
        "source": "hyperliquid_leaderboard",
        "accountValueUsd": 7383192.0,
        "dayVlmUsd": 214719510.0,
        "allTimePnlUsd": -25141661.0,
    },
}

_MAIN_COIN_MAP: Dict[str, str] = {
    "1000PEPE": "kPEPE",
    "PEPE": "kPEPE",
    "1000SHIB": "kSHIB",
    "SHIB": "kSHIB",
    "1000BONK": "kBONK",
    "BONK": "kBONK",
    "1000FLOKI": "kFLOKI",
    "FLOKI": "kFLOKI",
}

_XYZ_COIN_MAP: Dict[str, str] = {
    "XAU": "xyz:GOLD",
    "GOLD": "xyz:GOLD",
    "XAG": "xyz:SILVER",
    "SILVER": "xyz:SILVER",
    "XPT": "xyz:PLATINUM",
    "PLATINUM": "xyz:PLATINUM",
    "CL": "xyz:CL",
    "USO": "xyz:CL",
    "WTI": "xyz:CL",
    "UKO": "xyz:BRENTOIL",
    "BRENTOIL": "xyz:BRENTOIL",
    "NATGAS": "xyz:NATGAS",
    "SPX500": "xyz:SP500",
    "SP500": "xyz:SP500",
    "NDX100": "xyz:XYZ100",
    "XYZ100": "xyz:XYZ100",
    "JP225": "xyz:JP225",
    "AAPL": "xyz:AAPL",
    "AMZN": "xyz:AMZN",
    "GOOGL": "xyz:GOOGL",
    "GOOG": "xyz:GOOGL",
    "MSFT": "xyz:MSFT",
    "NVDA": "xyz:NVDA",
    "TSLA": "xyz:TSLA",
    "AMD": "xyz:AMD",
    "META": "xyz:META",
    "INTC": "xyz:INTC",
    "MU": "xyz:MU",
    "COIN": "xyz:COIN",
    "MSTR": "xyz:MSTR",
}

_REVERSE_HL_COIN: Dict[str, str] = {
    "kPEPE": "1000PEPE",
    "kSHIB": "1000SHIB",
    "kBONK": "1000BONK",
    "kFLOKI": "1000FLOKI",
    "xyz:GOLD": "XAU",
    "xyz:SILVER": "XAG",
    "xyz:PLATINUM": "XPT",
    "xyz:CL": "CL",
    "xyz:BRENTOIL": "UKO",
    "xyz:SP500": "SPX500",
    "xyz:XYZ100": "NDX100",
}

_LB_LOCK = threading.Lock()
_LB_MEMORY: Dict[str, Any] = {"fetchedAt": 0.0, "wallets": []}
_LB_REFRESHING = False


def resolve_hl_coin(sym: str) -> Tuple[str, str]:
    """Map terminal ticker (`BTC`, `XAU`, `1000PEPE`) -> `(hl_coin, dex)`."""
    clean = str(sym or "BTC").upper().replace("USDT", "").strip() or "BTC"
    if clean.startswith("XYZ:"):
        coin = f"xyz:{clean.split(':', 1)[1]}"
        return coin, "xyz"
    if clean in _XYZ_COIN_MAP:
        return _XYZ_COIN_MAP[clean], "xyz"
    if clean in _MAIN_COIN_MAP:
        return _MAIN_COIN_MAP[clean], "main"
    return clean, "main"


def normalize_terminal_sym(hl_coin: str) -> str:
    """Convert Hyperliquid coin (`xyz:GOLD`, `kPEPE`, `BTC`) back to terminal symbol."""
    c = str(hl_coin or "").strip()
    if c in _REVERSE_HL_COIN:
        return _REVERSE_HL_COIN[c]
    if c.lower().startswith("xyz:"):
        return c.split(":", 1)[1].upper()
    return c.upper()


def short_wallet(addr: str) -> str:
    a = str(addr or "").strip()
    if len(a) >= 12 and a.startswith("0x"):
        return f"{a[:6]}…{a[-4:]}"
    return a


def parse_custom_wallets(raw: str) -> List[Dict[str, str]]:
    """Parse `?custom=0x...:Alias,0x...` strictly validating EVM hex addresses."""
    out: List[Dict[str, str]] = []
    seen = set()
    for part in str(raw or "").split(","):
        tok = part.strip()
        if not tok:
            continue
        if ":" in tok:
            addr_s, alias_s = tok.split(":", 1)
        else:
            addr_s, alias_s = tok, ""
        addr_c = addr_s.strip().lower()
        if not _ADDR_RE.match(addr_c) or addr_c in seen:
            continue
        seen.add(addr_c)
        alias_clean = re.sub(r"[\r\n\t<>`\"']", "", alias_s.strip())[:32]
        out.append({"address": addr_c, "label": alias_clean})
    return out


def _http_get_json(url: str, timeout: float = 20.0) -> Any:
    resp = _SESSION.get(url, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _http_post_info(payload: Dict[str, Any], timeout: float = 7.0) -> Any:
    resp = _SESSION.post(HL_INFO_URL, json=payload, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _window_perf(row: Dict[str, Any], name: str) -> Tuple[float, float]:
    for w_name, vals in row.get("windowPerformances") or []:
        if w_name == name and isinstance(vals, dict):
            return float(vals.get("pnl") or 0.0), float(vals.get("vlm") or 0.0)
    return 0.0, 0.0


def _select_active_leaderboard_wallets(rows: Iterable[Dict[str, Any]], max_named: int = 24, max_unnamed: int = 12) -> List[Dict[str, Any]]:
    named_cands: List[Dict[str, Any]] = []
    unnamed_cands: List[Dict[str, Any]] = []
    seen = set()

    for row in rows:
        addr = str(row.get("ethAddress") or "").strip().lower()
        if not _ADDR_RE.match(addr) or addr in seen:
            continue
        seen.add(addr)
        eq = float(row.get("accountValue") or 0.0)
        day_pnl, day_vlm = _window_perf(row, "day")
        month_pnl, month_vlm = _window_perf(row, "month")
        all_pnl, _ = _window_perf(row, "allTime")
        dname = re.sub(r"[\r\n\t]+", " ", str(row.get("displayName") or "")).strip()[:40]

        if eq < 150_000.0 or day_vlm < 150_000.0:
            continue

        item = {
            "address": addr,
            "displayName": dname,
            "hasName": bool(dname),
            "nameSource": "hyperliquid_leaderboard" if dname else "wallet",
            "accountValueUsd": round(eq, 2),
            "dayVlmUsd": round(day_vlm, 2),
            "dayPnlUsd": round(day_pnl, 2),
            "monthPnlUsd": round(month_pnl, 2),
            "monthVlmUsd": round(month_vlm, 2),
            "allTimePnlUsd": round(all_pnl, 2),
            "score": round(0.35 * min(eq, 100_000_000.0) + 0.65 * min(day_vlm, 500_000_000.0), 2),
        }
        if dname:
            named_cands.append(item)
        elif eq >= 1_500_000.0 and day_vlm >= 2_500_000.0:
            unnamed_cands.append(item)

    named_cands.sort(key=lambda x: (-x["score"], -x["accountValueUsd"]))
    unnamed_cands.sort(key=lambda x: (-x["score"], -x["accountValueUsd"]))
    selected = named_cands[:max_named] + unnamed_cands[:max_unnamed]

    selected_addrs = {w["address"] for w in selected}
    for seed_addr, meta in KNOWN_WALLET_SEEDS.items():
        if seed_addr not in selected_addrs:
            selected.append({
                "address": seed_addr,
                "displayName": str(meta["name"]),
                "hasName": True,
                "nameSource": str(meta.get("source") or "verified_seed"),
                "accountValueUsd": float(meta.get("accountValueUsd") or 0.0),
                "dayVlmUsd": float(meta.get("dayVlmUsd") or 0.0),
                "dayPnlUsd": 0.0,
                "monthPnlUsd": 0.0,
                "monthVlmUsd": 0.0,
                "allTimePnlUsd": float(meta.get("allTimePnlUsd") or 0.0),
                "score": float(meta.get("accountValueUsd") or 0.0),
            })
    return selected


def refresh_leaderboard_cache(cache_path: Path = DEFAULT_LB_CACHE_PATH, ttl_sec: float = 2700.0) -> List[Dict[str, Any]]:
    raw = _http_get_json(HL_LEADERBOARD_URL, timeout=22.0)
    rows = raw.get("leaderboardRows") if isinstance(raw, dict) else []
    wallets = _select_active_leaderboard_wallets(rows or [])
    now_s = time.time()
    payload = {"fetchedAt": now_s, "wallets": wallets}
    with _LB_LOCK:
        _LB_MEMORY["fetchedAt"] = now_s
        _LB_MEMORY["wallets"] = wallets
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(payload), encoding="utf-8")
    except OSError:
        pass
    return wallets


def _trigger_async_lb_refresh(cache_path: Path, ttl_sec: float) -> None:
    global _LB_REFRESHING
    with _LB_LOCK:
        if _LB_REFRESHING:
            return
        _LB_REFRESHING = True

    def _run() -> None:
        global _LB_REFRESHING
        try:
            refresh_leaderboard_cache(cache_path=cache_path, ttl_sec=ttl_sec)
        except Exception:
            pass
        finally:
            with _LB_LOCK:
                _LB_REFRESHING = False

    threading.Thread(target=_run, daemon=True, name="hl-lb-refresh").start()


def get_tracked_wallets(
    cache_path: Path = DEFAULT_LB_CACHE_PATH,
    ttl_sec: float = 2700.0,
    custom_wallets: Optional[List[Dict[str, str]]] = None,
) -> Tuple[List[Dict[str, Any]], float]:
    """Return `(wallets, leaderboard_age_sec)` using memory + disk cache without blocking steady-state polling."""
    now_s = time.time()
    wallets: List[Dict[str, Any]] = []
    fetched_at = 0.0

    with _LB_LOCK:
        if _LB_MEMORY["wallets"]:
            wallets = list(_LB_MEMORY["wallets"])
            fetched_at = float(_LB_MEMORY["fetchedAt"] or 0.0)

    if not wallets and cache_path.is_file():
        try:
            disk = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(disk, dict) and isinstance(disk.get("wallets"), list):
                wallets = list(disk["wallets"])
                fetched_at = float(disk.get("fetchedAt") or 0.0)
                with _LB_LOCK:
                    _LB_MEMORY["wallets"] = wallets
                    _LB_MEMORY["fetchedAt"] = fetched_at
        except Exception:
            wallets = []

    if not wallets:
        try:
            wallets = refresh_leaderboard_cache(cache_path=cache_path, ttl_sec=ttl_sec)
            fetched_at = time.time()
        except Exception:
            wallets = [
                {
                    "address": a,
                    "displayName": m["name"],
                    "hasName": True,
                    "nameSource": str(m.get("source") or "verified_seed"),
                    "accountValueUsd": float(m.get("accountValueUsd") or 0.0),
                    "dayVlmUsd": float(m.get("dayVlmUsd") or 0.0),
                    "dayPnlUsd": 0.0,
                    "monthPnlUsd": 0.0,
                    "monthVlmUsd": 0.0,
                    "allTimePnlUsd": float(m.get("allTimePnlUsd") or 0.0),
                }
                for a, m in KNOWN_WALLET_SEEDS.items()
            ]
            fetched_at = now_s
    elif (now_s - fetched_at) > ttl_sec:
        _trigger_async_lb_refresh(cache_path, ttl_sec)

    by_addr = {w["address"]: dict(w) for w in wallets}
    for cw in custom_wallets or []:
        caddr = cw["address"]
        clbl = cw.get("label") or ""
        if caddr in by_addr:
            if clbl:
                by_addr[caddr]["displayName"] = clbl
                by_addr[caddr]["hasName"] = True
                by_addr[caddr]["nameSource"] = "custom"
                by_addr[caddr]["isCustom"] = True
        else:
            by_addr[caddr] = {
                "address": caddr,
                "displayName": clbl,
                "hasName": bool(clbl),
                "nameSource": "custom" if clbl else "wallet",
                "isCustom": True,
                "accountValueUsd": 0.0,
                "dayVlmUsd": 0.0,
                "dayPnlUsd": 0.0,
                "monthPnlUsd": 0.0,
                "monthVlmUsd": 0.0,
                "allTimePnlUsd": 0.0,
            }

    age_s = max(0.0, round(now_s - fetched_at, 1)) if fetched_at > 0 else 0.0
    return list(by_addr.values()), age_s


def _fetch_wallet_dex_state(addr: str, dex: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    req_orders: Dict[str, Any] = {"type": "frontendOpenOrders", "user": addr}
    req_state: Dict[str, Any] = {"type": "clearinghouseState", "user": addr}
    if dex == "xyz":
        req_orders["dex"] = "xyz"
        req_state["dex"] = "xyz"
    try:
        orders_raw = _http_post_info(req_orders, timeout=6.0)
    except Exception:
        orders_raw = []
    try:
        state_raw = _http_post_info(req_state, timeout=6.0)
    except Exception:
        state_raw = {}
    orders = orders_raw if isinstance(orders_raw, list) else []
    state = state_raw if isinstance(state_raw, dict) else {}
    return orders, state


def fetch_live_whale_orders(
    sym: str = "BTC",
    scope: str = "sym",
    min_usd: float = 25000.0,
    limit: int = 120,
    named_only: bool = False,
    custom_raw: str = "",
    cache_path: Path = DEFAULT_LB_CACHE_PATH,
) -> Dict[str, Any]:
    """
    Fetch live resting open limit/trigger orders & open perp positions from named and
    top-equity Hyperliquid / Hyperdash wallets.
    """
    sym_u = str(sym or "BTC").upper().replace("USDT", "").strip() or "BTC"
    scope_norm = "all" if str(scope or "sym").lower() == "all" else "sym"
    hl_coin, dex = resolve_hl_coin(sym_u)
    floor_usd = max(1000.0, float(min_usd))
    max_rows = max(10, min(250, int(limit)))

    custom_list = parse_custom_wallets(custom_raw)
    wallets, lb_age = get_tracked_wallets(cache_path=cache_path, custom_wallets=custom_list)
    if named_only:
        wallets = [w for w in wallets if w.get("hasName")]

    # Fetch live mid prices cleanly for distance-% calculations
    mids_map: Dict[str, float] = {}
    for dex_q in (["main", "xyz"] if (scope_norm == "all" or dex == "xyz") else ["main"]):
        try:
            payload: Dict[str, Any] = {"type": "allMids"}
            if dex_q == "xyz":
                payload["dex"] = "xyz"
            raw_mids = _http_post_info(payload, timeout=5.0)
            if isinstance(raw_mids, dict):
                for k, v in raw_mids.items():
                    try:
                        mids_map[str(k)] = float(v)
                    except (TypeError, ValueError):
                        pass
        except Exception:
            pass

    query_dexes = ["xyz"] if (scope_norm == "sym" and dex == "xyz") else (["main", "xyz"] if scope_norm == "all" else ["main"])
    jobs: List[Tuple[Dict[str, Any], str]] = []
    for w in wallets:
        jobs.append((w, query_dexes[0]))
        if len(query_dexes) > 1 and (w.get("isCustom") or w.get("accountValueUsd", 0.0) >= 1_000_000.0):
            jobs.append((w, "xyz"))

    def _run_job(item: Tuple[Dict[str, Any], str]) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any]]:
        w, d = item
        ords, st = _fetch_wallet_dex_state(w["address"], d)
        return w, ords, st

    wallet_orders_map: Dict[str, List[Dict[str, Any]]] = {}
    wallet_states_map: Dict[str, Dict[str, Any]] = {}
    wallet_meta_map: Dict[str, Dict[str, Any]] = {w["address"]: w for w in wallets}

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        for w, ords, st in ex.map(_run_job, jobs):
            addr = w["address"]
            wallet_orders_map.setdefault(addr, []).extend(ords)
            if st:
                prev_st = wallet_states_map.get(addr) or {}
                merged_ap = list(prev_st.get("assetPositions") or []) + list(st.get("assetPositions") or [])
                msum = st.get("marginSummary") or prev_st.get("marginSummary") or {}
                wallet_states_map[addr] = {"marginSummary": msum, "assetPositions": merged_ap}

    all_order_rows: List[Dict[str, Any]] = []
    wallet_summaries: List[Dict[str, Any]] = []

    for addr, meta in wallet_meta_map.items():
        st = wallet_states_map.get(addr) or {}
        live_eq = float(((st.get("marginSummary") or {}).get("accountValue")) or meta.get("accountValueUsd") or 0.0)
        pos_by_coin: Dict[str, Dict[str, Any]] = {}
        open_positions: List[Dict[str, Any]] = []

        for ap in st.get("assetPositions") or []:
            pos = ap.get("position") if isinstance(ap, dict) else None
            if not isinstance(pos, dict):
                continue
            szi = float(pos.get("szi") or 0.0)
            if abs(szi) <= 0.0:
                continue
            coin = str(pos.get("coin") or "")
            pos_val = abs(float(pos.get("positionValue") or 0.0))
            epx = float(pos.get("entryPx") or 0.0)
            lpx = float(pos.get("liquidationPx") or 0.0)
            upnl = float(pos.get("unrealizedPnl") or 0.0)
            lev_raw = pos.get("leverage")
            lev = float(lev_raw.get("value") or 0.0) if isinstance(lev_raw, dict) else float(lev_raw or 0.0)
            p_info = {
                "coin": coin,
                "sym": normalize_terminal_sym(coin),
                "side": "long" if szi > 0 else "short",
                "size": round(abs(szi), 6),
                "usd": round(pos_val, 2),
                "entryPx": round(epx, 6),
                "liqPx": round(lpx, 6) if lpx > 0 else None,
                "upnlUsd": round(upnl, 2),
                "leverage": round(lev, 1) if lev > 0 else None,
            }
            pos_by_coin[coin] = p_info
            if scope_norm == "all" or coin == hl_coin:
                open_positions.append(p_info)

        raw_ords = wallet_orders_map.get(addr) or []
        by_coin_sides: Dict[str, Dict[str, float]] = {}
        for o in raw_ords:
            if not isinstance(o, dict) or o.get("reduceOnly") or o.get("isPositionTpsl") or o.get("isTrigger"):
                continue
            c = str(o.get("coin") or "")
            if c.startswith("@") or c.startswith("#"):
                continue
            px = float(o.get("limitPx") or 0.0)
            sz = float(o.get("sz") or 0.0)
            if px <= 0 or sz <= 0:
                continue
            side_k = "buy" if str(o.get("side") or "").upper() == "B" else "sell"
            bucket = by_coin_sides.setdefault(c, {"buy": 0.0, "sell": 0.0})
            bucket[side_k] += px * sz

        disp_name = str(meta.get("displayName") or "").strip()
        has_name = bool(disp_name)
        s_addr = short_wallet(addr)
        hd_url = f"https://hyperdash.com/trader/{addr}"

        w_buy_usd = 0.0
        w_sell_usd = 0.0
        w_matching_ords = 0

        for o in raw_ords:
            if not isinstance(o, dict):
                continue
            c = str(o.get("coin") or "")
            if not c or c.startswith("@") or c.startswith("#"):
                continue
            if scope_norm == "sym" and c != hl_coin:
                continue

            px = float(o.get("limitPx") or 0.0)
            trig_px = float(o.get("triggerPx") or 0.0)
            eff_px = px if px > 0 else trig_px
            sz = float(o.get("sz") or 0.0)
            orig_sz = float(o.get("origSz") or sz)
            if eff_px <= 0 or sz <= 0:
                continue
            usd = eff_px * sz
            if usd < floor_usd:
                continue

            side = "buy" if str(o.get("side") or "").upper() == "B" else "sell"
            is_tpsl = bool(o.get("reduceOnly") or o.get("isPositionTpsl") or o.get("isTrigger"))
            coin_bal = by_coin_sides.get(c, {"buy": 0.0, "sell": 0.0})
            mx_side = max(coin_bal["buy"], coin_bal["sell"])
            mn_side = min(coin_bal["buy"], coin_bal["sell"])
            is_two_sided = bool(mx_side > 0 and mn_side >= 0.20 * mx_side)
            style_tag = "TPSL" if is_tpsl else ("MM" if is_two_sided else "DIR")

            mid_px = float(mids_map.get(c) or 0.0)
            dist_pct = round(((eff_px - mid_px) / mid_px) * 100.0, 2) if mid_px > 0 else None

            if side == "buy":
                w_buy_usd += usd
            else:
                w_sell_usd += usd
            w_matching_ords += 1

            p_ctx = pos_by_coin.get(c)
            all_order_rows.append({
                "id": f"hl:{addr}:{o.get('oid') or int(eff_px * 100)}:{side}",
                "address": addr,
                "shortAddress": s_addr,
                "displayName": disp_name if has_name else s_addr,
                "hasName": has_name,
                "nameSource": meta.get("nameSource") or ("hyperliquid_leaderboard" if has_name else "wallet"),
                "hyperdashUrl": hd_url,
                "accountValueUsd": round(live_eq, 2),
                "dayVlmUsd": round(float(meta.get("dayVlmUsd") or 0.0), 2),
                "allTimePnlUsd": round(float(meta.get("allTimePnlUsd") or 0.0), 2),
                "coin": c,
                "sym": normalize_terminal_sym(c),
                "side": side,
                "price": round(eff_px, 6),
                "sz": round(sz, 6),
                "origSz": round(orig_sz, 6),
                "usd": round(usd, 2),
                "orderType": str(o.get("orderType") or "Limit"),
                "isTrigger": bool(o.get("isTrigger")),
                "triggerPx": round(trig_px, 6) if trig_px > 0 else None,
                "reduceOnly": bool(o.get("reduceOnly")),
                "isPositionTpsl": bool(o.get("isPositionTpsl")),
                "isTwoSided": is_two_sided,
                "styleTag": style_tag,
                "distPct": dist_pct,
                "timestamp": int(o.get("timestamp") or 0),
                "posSide": p_ctx["side"] if p_ctx else None,
                "posUsd": p_ctx["usd"] if p_ctx else None,
                "posEntryPx": p_ctx["entryPx"] if p_ctx else None,
                "posLiqPx": p_ctx["liqPx"] if p_ctx else None,
                "posUpnlUsd": p_ctx["upnlUsd"] if p_ctx else None,
            })

        if w_matching_ords > 0 or open_positions:
            open_positions.sort(key=lambda x: -x["usd"])
            wallet_summaries.append({
                "address": addr,
                "shortAddress": s_addr,
                "displayName": disp_name if has_name else s_addr,
                "hasName": has_name,
                "nameSource": meta.get("nameSource") or ("hyperliquid_leaderboard" if has_name else "wallet"),
                "hyperdashUrl": hd_url,
                "accountValueUsd": round(live_eq, 2),
                "dayVlmUsd": round(float(meta.get("dayVlmUsd") or 0.0), 2),
                "allTimePnlUsd": round(float(meta.get("allTimePnlUsd") or 0.0), 2),
                "orderCount": w_matching_ords,
                "buyOrdersUsd": round(w_buy_usd, 2),
                "sellOrdersUsd": round(w_sell_usd, 2),
                "positions": open_positions[:8],
            })

    # Prioritize non-TP/SL resting limit orders first, then largest USD notional
    all_order_rows.sort(key=lambda r: (1 if r["styleTag"] != "TPSL" else 0, r["usd"]), reverse=True)
    all_order_rows = all_order_rows[:max_rows]
    wallet_summaries.sort(key=lambda w: (w["orderCount"] > 0, w["buyOrdersUsd"] + w["sellOrdersUsd"], w["accountValueUsd"]), reverse=True)

    buy_tot = round(sum(r["usd"] for r in all_order_rows if r["side"] == "buy"), 2)
    sell_tot = round(sum(r["usd"] for r in all_order_rows if r["side"] == "sell"), 2)

    return {
        "ok": True,
        "sym": sym_u,
        "hlCoin": hl_coin,
        "dex": dex,
        "scope": scope_norm,
        "midPrice": round(float(mids_map.get(hl_coin) or 0.0), 6) if mids_map.get(hl_coin) else None,
        "trackedWallets": len(wallet_meta_map),
        "namedWallets": sum(1 for w in wallet_meta_map.values() if w.get("hasName")),
        "activeWalletsWithOrders": sum(1 for w in wallet_summaries if w["orderCount"] > 0),
        "count": len(all_order_rows),
        "buyOrdersUsd": buy_tot,
        "sellOrdersUsd": sell_tot,
        "orders": all_order_rows,
        "wallets": wallet_summaries,
        "leaderboardAgeSec": lb_age,
        "generatedAt": int(time.time()),
    }
