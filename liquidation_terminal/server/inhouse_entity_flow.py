"""Real-time institutional, whale, and retail entity attribution & push-exhaustion engine.

Combines public zero-key order-flow telemetry across:
1. Binance Futures cohort positioning (Top Trader Positions/Accounts, Global Accounts, Taker Buy/Sell,
   Open Interest 15m history, 5m Kyle's lambda / VPIN, and 4-tier aggTrades size segmentation).
2. Hyperliquid on-chain `recentTrades` buyer/seller address attribution matched against cached
   leaderboard aliases + verified smart-money wallets, plus optional live HL open positions.
3. Cross-venue lead/lag & basis for commodities/XAU (MT5 Spot, Binance Perp, PAXG Spot, COMEX Futures, ETF).
4. CFTC Disaggregated Commitments of Traders (`72hh-3qpy.json`) for Gold, Silver, WTI Crude, and Copper.
"""
from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol
from liquidation_terminal.server.inhouse_liq_engine import (
    _INDEX_CFD_ONLY_BASES,
    _NON_BINANCE_PERP_BASES,
    _YAHOO_ONLY_ETFS,
    _binance_symbol,
    _fetch_mt5_non_binance_quote,
)
from liquidation_terminal.server.inhouse_whale_tracker import (
    DEFAULT_LB_CACHE_PATH,
    KNOWN_WALLET_SEEDS,
    _http_post_info,
    fetch_live_whale_orders,
    get_tracked_wallets,
    resolve_hl_coin,
    short_wallet,
)

_CFTC_ENDPOINT = "https://publicreporting.cftc.gov/resource/72hh-3qpy.json"
_CFTC_COMMODITY_CODES: Dict[str, Tuple[str, str]] = {
    "XAU": ("088691", "COMEX Gold"),
    "GOLD": ("088691", "COMEX Gold"),
    "XAG": ("084691", "COMEX Silver"),
    "SILVER": ("084691", "COMEX Silver"),
    "CL": ("067651", "NYMEX WTI Crude"),
    "USWTI": ("067651", "NYMEX WTI Crude"),
    "WTI": ("067651", "NYMEX WTI Crude"),
    "COPPER": ("085692", "COMEX Copper"),
    "HG": ("085692", "COMEX Copper"),
}
_CROSS_VENUE_MAP: Dict[str, Dict[str, str]] = {
    "XAU": {"futures": "GC=F", "etf": "GLD", "paxg": "PAXGUSDT", "mt5": "XAU"},
    "GOLD": {"futures": "GC=F", "etf": "GLD", "paxg": "PAXGUSDT", "mt5": "XAU"},
    "XAG": {"futures": "SI=F", "etf": "SLV", "mt5": "XAG"},
    "SILVER": {"futures": "SI=F", "etf": "SLV", "mt5": "XAG"},
    "CL": {"futures": "CL=F", "etf": "USO", "mt5": "CL"},
    "USWTI": {"futures": "CL=F", "etf": "USO", "mt5": "USWTI"},
    "COPPER": {"futures": "HG=F", "mt5": "COPPER"},
    "HG": {"futures": "HG=F", "mt5": "COPPER"},
}

_TTL_CACHE: Dict[Tuple[Any, ...], Tuple[float, Any]] = {}


def _cache_get(key: Tuple[Any, ...], ttl_s: float) -> Any:
    hit = _TTL_CACHE.get(key)
    if hit and (time.time() - hit[0]) < ttl_s:
        return hit[1]
    return None


def _cache_set(key: Tuple[Any, ...], val: Any) -> Any:
    _TTL_CACHE[key] = (time.time(), val)
    return val


def _http_get_json(url: str, timeout: float = 4.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "CG-OrderFlow-Terminal/1.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        out = float(val)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def _post_hl_info(payload: Dict[str, Any], timeout: float = 4.0) -> Any:
    return _http_post_info(payload, timeout=timeout)


def _supports_binance_perp(sym_u: str) -> Optional[str]:
    if not sym_u or is_fx_symbol(sym_u):
        return None
    bsym = _binance_symbol(sym_u)
    base_u = bsym[:-4] if bsym.endswith("USDT") else bsym
    if base_u in _NON_BINANCE_PERP_BASES or base_u in _INDEX_CFD_ONLY_BASES or base_u in _YAHOO_ONLY_ETFS:
        return None
    return bsym


def classify_oi_quadrant(price_delta_pct: float, oi_delta_pct: float) -> str:
    """Classify price + Open Interest regime quadrant."""
    if abs(price_delta_pct) < 0.01 and abs(oi_delta_pct) < 0.03:
        return "FLAT"
    if price_delta_pct >= 0.0 and oi_delta_pct >= 0.0:
        return "NEW_LONGS"
    if price_delta_pct < 0.0 and oi_delta_pct >= 0.0:
        return "NEW_SHORTS"
    if price_delta_pct >= 0.0 and oi_delta_pct < 0.0:
        return "SHORT_COVERING"
    return "LONG_LIQUIDATION"


def segment_aggtrades(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Segment Binance Futures aggTrades into 4 USD size tiers + first-half/second-half acceleration."""
    buckets: Dict[str, Dict[str, float]] = {
        "retail": {"minUsd": 0.0, "maxUsd": 10_000.0, "buyUsd": 0.0, "sellUsd": 0.0, "count": 0},
        "mid": {"minUsd": 10_000.0, "maxUsd": 50_000.0, "buyUsd": 0.0, "sellUsd": 0.0, "count": 0},
        "shark": {"minUsd": 50_000.0, "maxUsd": 100_000.0, "buyUsd": 0.0, "sellUsd": 0.0, "count": 0},
        "whale": {"minUsd": 100_000.0, "maxUsd": 0.0, "buyUsd": 0.0, "sellUsd": 0.0, "count": 0},
    }
    ordered = sorted(
        (t for t in trades if isinstance(t, dict)),
        key=lambda t: int(t.get("T") or t.get("time") or 0),
    )
    if not ordered:
        return {
            "tradeCount": 0,
            "windowMin": 0.0,
            "totalUsd": 0.0,
            "netUsd": 0.0,
            "whaleNetUsd": 0.0,
            "whaleSharePct": 0.0,
            "priorBigNetUsd": 0.0,
            "recentBigNetUsd": 0.0,
            "tiers": [
                {
                    "key": k,
                    "label": lbl,
                    "buyUsd": 0.0,
                    "sellUsd": 0.0,
                    "netUsd": 0.0,
                    "totalUsd": 0.0,
                    "count": 0,
                    "buyPct": 50.0,
                }
                for k, lbl in (
                    ("whale", ">=$100k"),
                    ("shark", "$50k-$100k"),
                    ("mid", "$10k-$50k"),
                    ("retail", "<$10k"),
                )
            ],
        }

    t_first = int(ordered[0].get("T") or ordered[0].get("time") or 0)
    t_last = int(ordered[-1].get("T") or ordered[-1].get("time") or t_first)
    t_mid = (t_first + t_last) * 0.5
    prior_big_net = 0.0
    recent_big_net = 0.0
    total_buy = 0.0
    total_sell = 0.0

    for t in ordered:
        px = _safe_float(t.get("p"))
        qty = _safe_float(t.get("q"))
        usd = px * qty
        if usd <= 0.0:
            continue
        is_taker_sell = bool(t.get("m"))
        ts_ms = int(t.get("T") or t.get("time") or t_first)
        if usd >= 100_000.0:
            bkey = "whale"
        elif usd >= 50_000.0:
            bkey = "shark"
        elif usd >= 10_000.0:
            bkey = "mid"
        else:
            bkey = "retail"
        b = buckets[bkey]
        b["count"] += 1
        if is_taker_sell:
            b["sellUsd"] += usd
            total_sell += usd
            signed = -usd
        else:
            b["buyUsd"] += usd
            total_buy += usd
            signed = usd
        if usd >= 50_000.0:
            if ts_ms >= t_mid:
                recent_big_net += signed
            else:
                prior_big_net += signed

    total_usd = total_buy + total_sell
    tiers: List[Dict[str, Any]] = []
    for k, lbl in (("whale", ">=$100k"), ("shark", "$50k-$100k"), ("mid", "$10k-$50k"), ("retail", "<$10k")):
        b = buckets[k]
        buy_u = b["buyUsd"]
        sell_u = b["sellUsd"]
        tot_u = buy_u + sell_u
        tiers.append(
            {
                "key": k,
                "label": lbl,
                "buyUsd": round(buy_u, 2),
                "sellUsd": round(sell_u, 2),
                "netUsd": round(buy_u - sell_u, 2),
                "totalUsd": round(tot_u, 2),
                "count": int(b["count"]),
                "buyPct": round((buy_u / tot_u) * 100.0, 1) if tot_u > 0.0 else 50.0,
            }
        )

    big_total = (
        buckets["whale"]["buyUsd"]
        + buckets["whale"]["sellUsd"]
        + buckets["shark"]["buyUsd"]
        + buckets["shark"]["sellUsd"]
    )
    big_net = (buckets["whale"]["buyUsd"] - buckets["whale"]["sellUsd"]) + (
        buckets["shark"]["buyUsd"] - buckets["shark"]["sellUsd"]
    )
    window_min = round(max(0.0, (t_last - t_first) / 60_000.0), 1)
    return {
        "tradeCount": len(ordered),
        "windowMin": window_min,
        "totalUsd": round(total_usd, 2),
        "netUsd": round(total_buy - total_sell, 2),
        "whaleNetUsd": round(big_net, 2),
        "whaleSharePct": round((big_total / total_usd) * 100.0, 1) if total_usd > 0.0 else 0.0,
        "priorBigNetUsd": round(prior_big_net, 2),
        "recentBigNetUsd": round(recent_big_net, 2),
        "tiers": tiers,
    }


def _ols_kyle_bps_per_m(deltas_m: List[float], ret_bps: List[float]) -> Optional[float]:
    n = min(len(deltas_m), len(ret_bps))
    if n < 6:
        return None
    xs = deltas_m[-n:]
    ys = ret_bps[-n:]
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = sum((x - mx) ** 2 for x in xs)
    if den <= 1e-9:
        return None
    return round(num / den, 3)


def compute_kyle_vpin(klines_5m: List[List[Any]], buckets_n: int = 12) -> Dict[str, Any]:
    """Compute Binance Futures 5m Kyle's lambda (bps/$1M), VPIN toxicity, and momentum/delta decay."""
    if not klines_5m:
        return {
            "lastClose": None,
            "pct1h": 0.0,
            "pct4h": 0.0,
            "kyleLambdaRecentBpsPerM": None,
            "kyleLambdaPriorBpsPerM": None,
            "kyleImpactRatio": None,
            "vpinPct": None,
            "vol1hUsd": 0.0,
            "delta1hUsd": 0.0,
            "deltaPrior1hUsd": 0.0,
            "volRatioRecentVsPrior": None,
        }

    closes: List[float] = []
    qvols: List[float] = []
    qdeltas: List[float] = []
    rets_bps: List[float] = []
    for i, row in enumerate(klines_5m):
        o = _safe_float(row[1])
        c = _safe_float(row[4])
        qv = _safe_float(row[7])
        tbq = _safe_float(row[10])
        prev_c = closes[-1] if i > 0 and closes[-1] > 0.0 else o
        r_bps = ((c - prev_c) / prev_c) * 10_000.0 if prev_c > 0.0 else 0.0
        closes.append(c)
        qvols.append(qv)
        qdeltas.append((2.0 * tbq) - qv)
        rets_bps.append(r_bps)

    last_close = closes[-1] if closes else 0.0
    c_1h = closes[-13] if len(closes) >= 13 else closes[0]
    c_4h = closes[-49] if len(closes) >= 49 else closes[0]
    pct_1h = ((last_close - c_1h) / c_1h) * 100.0 if c_1h > 0.0 else 0.0
    pct_4h = ((last_close - c_4h) / c_4h) * 100.0 if c_4h > 0.0 else 0.0

    deltas_m = [d / 1_000_000.0 for d in qdeltas]
    split = min(24, max(0, len(deltas_m) - 24))
    kyle_recent = _ols_kyle_bps_per_m(deltas_m[-24:], rets_bps[-24:])
    kyle_prior = _ols_kyle_bps_per_m(deltas_m[-48:-24], rets_bps[-48:-24]) if split >= 8 else None
    kyle_ratio: Optional[float] = None
    if kyle_recent is not None and kyle_prior is not None and abs(kyle_prior) > 0.05:
        kyle_ratio = round(kyle_recent / kyle_prior, 3)

    v_slice_q = qvols[-buckets_n:]
    v_slice_d = qdeltas[-buckets_n:]
    tot_qv = sum(v_slice_q)
    vpin_pct = round((sum(abs(d) for d in v_slice_d) / tot_qv) * 100.0, 1) if tot_qv > 0.0 else None

    vol_1h = sum(qvols[-12:])
    delta_1h = sum(qdeltas[-12:])
    prior_q = qvols[-24:-12]
    prior_d = qdeltas[-24:-12]
    delta_prior_1h = sum(prior_d) if prior_d else 0.0
    vol_recent_3 = sum(qvols[-3:]) / max(1, len(qvols[-3:]))
    vol_avg_12 = (sum(qvols[-15:-3]) / max(1, len(qvols[-15:-3]))) if len(qvols) > 3 else 0.0
    vol_ratio = round(vol_recent_3 / vol_avg_12, 2) if vol_avg_12 > 0.0 else None

    return {
        "lastClose": round(last_close, 6) if last_close > 0.0 else None,
        "pct1h": round(pct_1h, 3),
        "pct4h": round(pct_4h, 3),
        "kyleLambdaRecentBpsPerM": kyle_recent,
        "kyleLambdaPriorBpsPerM": kyle_prior,
        "kyleImpactRatio": kyle_ratio,
        "vpinPct": vpin_pct,
        "vol1hUsd": round(vol_1h, 2),
        "delta1hUsd": round(delta_1h, 2),
        "deltaPrior1hUsd": round(delta_prior_1h, 2),
        "volRatioRecentVsPrior": vol_ratio,
    }


def attribute_hl_recent_trades(
    trades: List[Dict[str, Any]],
    wallet_meta: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """Aggregate Hyperliquid recentTrades by on-chain buyer and seller addresses."""
    per_wallet: Dict[str, Dict[str, Any]] = {}
    total_usd = 0.0
    taker_buy_usd = 0.0
    taker_sell_usd = 0.0

    def _slot(addr: str) -> Dict[str, Any]:
        rec = per_wallet.get(addr)
        if rec is not None:
            return rec
        meta = wallet_meta.get(addr, {})
        seed = KNOWN_WALLET_SEEDS.get(addr, {})
        alias = str(meta.get("displayName") or seed.get("name") or "").strip()
        rec = {
            "address": addr,
            "alias": alias or short_wallet(addr),
            "hasAlias": bool(alias),
            "tierTag": str(meta.get("tierTag") or ("SEED" if seed else "ONCHAIN")),
            "isSmartMoney": bool(meta.get("isSmartMoney")),
            "accountValueUsd": round(_safe_float(meta.get("accountValueUsd")), 0),
            "allTimePnlUsd": round(_safe_float(meta.get("allTimePnlUsd")), 0),
            "buyUsd": 0.0,
            "sellUsd": 0.0,
            "takerBuyUsd": 0.0,
            "takerSellUsd": 0.0,
            "makerBuyUsd": 0.0,
            "makerSellUsd": 0.0,
            "trades": 0,
            "lastTsMs": 0,
        }
        per_wallet[addr] = rec
        return rec

    for tr in trades:
        if not isinstance(tr, dict):
            continue
        px = _safe_float(tr.get("px"))
        sz = _safe_float(tr.get("sz"))
        usd = px * sz
        users = tr.get("users")
        if usd <= 0.0 or not isinstance(users, (list, tuple)) or len(users) < 2:
            continue
        buyer = str(users[0] or "").strip().lower()
        seller = str(users[1] or "").strip().lower()
        side = str(tr.get("side") or "").upper()
        ts_ms = int(tr.get("time") or 0)
        total_usd += usd
        if side == "B":
            taker_buy_usd += usd
        elif side == "A":
            taker_sell_usd += usd

        if buyer:
            b = _slot(buyer)
            b["buyUsd"] += usd
            if side == "B":
                b["takerBuyUsd"] += usd
            else:
                b["makerBuyUsd"] += usd
            b["trades"] += 1
            b["lastTsMs"] = max(b["lastTsMs"], ts_ms)
        if seller:
            s_rec = _slot(seller)
            s_rec["sellUsd"] += usd
            if side == "A":
                s_rec["takerSellUsd"] += usd
            else:
                s_rec["makerSellUsd"] += usd
            s_rec["trades"] += 1
            s_rec["lastTsMs"] = max(s_rec["lastTsMs"], ts_ms)

    rows: List[Dict[str, Any]] = []
    named_count = 0
    for rec in per_wallet.values():
        net_usd = rec["buyUsd"] - rec["sellUsd"]
        tot = rec["buyUsd"] + rec["sellUsd"]
        if rec["hasAlias"]:
            named_count += 1
        if rec["takerBuyUsd"] > rec["makerBuyUsd"] * 1.4 and net_usd > 0:
            role = "AGGRESSOR_BUY"
        elif rec["takerSellUsd"] > rec["makerSellUsd"] * 1.4 and net_usd < 0:
            role = "AGGRESSOR_SELL"
        elif rec["makerBuyUsd"] > rec["takerBuyUsd"] * 1.4 and net_usd > 0:
            role = "ABSORB_BID"
        elif rec["makerSellUsd"] > rec["takerSellUsd"] * 1.4 and net_usd < 0:
            role = "ABSORB_ASK"
        else:
            role = "TWO_SIDED"
        rows.append(
            {
                **rec,
                "buyUsd": round(rec["buyUsd"], 2),
                "sellUsd": round(rec["sellUsd"], 2),
                "netUsd": round(net_usd, 2),
                "totalUsd": round(tot, 2),
                "takerBuyUsd": round(rec["takerBuyUsd"], 2),
                "takerSellUsd": round(rec["takerSellUsd"], 2),
                "role": role,
            }
        )

    buyers = sorted((r for r in rows if r["netUsd"] > 0.0), key=lambda r: r["netUsd"], reverse=True)[:8]
    sellers = sorted((r for r in rows if r["netUsd"] < 0.0), key=lambda r: r["netUsd"])[:8]
    return {
        "tradeCount": len(trades),
        "uniqueWallets": len(rows),
        "namedWallets": named_count,
        "totalUsd": round(total_usd, 2),
        "takerBuyUsd": round(taker_buy_usd, 2),
        "takerSellUsd": round(taker_sell_usd, 2),
        "takerNetUsd": round(taker_buy_usd - taker_sell_usd, 2),
        "buyers": buyers,
        "sellers": sellers,
    }


def _parse_cftc_disagg_row(
    rows: List[Dict[str, Any]],
    contract_label: str,
    contract_code: str,
) -> Dict[str, Any]:
    if not rows:
        return {"available": False, "contractCode": contract_code, "contractLabel": contract_label}
    latest = rows[0]
    oi = _safe_float(latest.get("open_interest_all"))
    mm_l = _safe_float(latest.get("m_money_positions_long_all"))
    mm_s = _safe_float(latest.get("m_money_positions_short_all"))
    swap_l = _safe_float(latest.get("swap_positions_long_all"))
    swap_s = _safe_float(latest.get("swap__positions_short_all"))
    prod_l = _safe_float(latest.get("prod_merc_positions_long"))
    prod_s = _safe_float(latest.get("prod_merc_positions_short"))
    other_l = _safe_float(latest.get("other_rept_positions_long"))
    other_s = _safe_float(latest.get("other_rept_positions_short"))

    mm_chg = _safe_float(latest.get("change_in_m_money_long_all")) - _safe_float(latest.get("change_in_m_money_short_all"))
    swap_chg = _safe_float(latest.get("change_in_swap_long_all")) - _safe_float(latest.get("change_in_swap_short_all"))
    prod_chg = _safe_float(latest.get("change_in_prod_merc_long")) - _safe_float(latest.get("change_in_prod_merc_short"))
    other_chg = _safe_float(latest.get("change_in_other_rept_long")) - _safe_float(latest.get("change_in_other_rept_short"))

    mm_net = mm_l - mm_s
    swap_net = swap_l - swap_s
    if mm_chg > 2500 and swap_chg < -2500:
        weekly_bias = "FUNDS_ADDING_LONG_DEALERS_ABSORBING"
    elif mm_chg < -2500 and swap_chg > 2500:
        weekly_bias = "FUNDS_UNWINDING_DEALERS_COVERING"
    elif mm_net > 0 and mm_chg > 0:
        weekly_bias = "MANAGED_MONEY_ACCUMULATING"
    elif mm_net < 0 or mm_chg < -1500:
        weekly_bias = "MANAGED_MONEY_REDUCING"
    else:
        weekly_bias = "MIXED_COT_FLOW"

    return {
        "available": True,
        "contractCode": contract_code,
        "contractLabel": contract_label,
        "reportDate": str(latest.get("report_date_as_yyyy_mm_dd") or "")[:10],
        "openInterest": int(oi),
        "oiChange": int(_safe_float(latest.get("change_in_open_interest_all"))),
        "weeklyBias": weekly_bias,
        "top4NetLongPct": round(_safe_float(latest.get("conc_net_le_4_tdr_long_all")), 1),
        "top4NetShortPct": round(_safe_float(latest.get("conc_net_le_4_tdr_short_all")), 1),
        "top8GrossShortPct": round(_safe_float(latest.get("conc_gross_le_8_tdr_short")), 1),
        "cohorts": [
            {
                "name": "Managed Money",
                "long": int(mm_l),
                "short": int(mm_s),
                "net": int(mm_net),
                "weeklyNetChange": int(mm_chg),
                "pctOiLong": round(_safe_float(latest.get("pct_of_oi_m_money_long_all")), 1),
                "pctOiShort": round(_safe_float(latest.get("pct_of_oi_m_money_short_all")), 1),
                "tradersLong": int(_safe_float(latest.get("traders_m_money_long_all"))),
                "tradersShort": int(_safe_float(latest.get("traders_m_money_short_all"))),
            },
            {
                "name": "Swap Dealers",
                "long": int(swap_l),
                "short": int(swap_s),
                "net": int(swap_net),
                "weeklyNetChange": int(swap_chg),
                "pctOiLong": round(_safe_float(latest.get("pct_of_oi_swap_long_all")), 1),
                "pctOiShort": round(_safe_float(latest.get("pct_of_oi_swap_short_all")), 1),
                "tradersLong": int(_safe_float(latest.get("traders_swap_long_all"))),
                "tradersShort": int(_safe_float(latest.get("traders_swap_short_all"))),
            },
            {
                "name": "Other Reportables",
                "long": int(other_l),
                "short": int(other_s),
                "net": int(other_l - other_s),
                "weeklyNetChange": int(other_chg),
                "pctOiLong": round(_safe_float(latest.get("pct_of_oi_other_rept_long")), 1),
                "pctOiShort": round(_safe_float(latest.get("pct_of_oi_other_rept_short")), 1),
                "tradersLong": int(_safe_float(latest.get("traders_other_rept_long_all"))),
                "tradersShort": int(_safe_float(latest.get("traders_other_rept_short"))),
            },
            {
                "name": "Prod / Merchant",
                "long": int(prod_l),
                "short": int(prod_s),
                "net": int(prod_l - prod_s),
                "weeklyNetChange": int(prod_chg),
                "pctOiLong": round(_safe_float(latest.get("pct_of_oi_prod_merc_long")), 1),
                "pctOiShort": round(_safe_float(latest.get("pct_of_oi_prod_merc_short")), 1),
                "tradersLong": int(_safe_float(latest.get("traders_prod_merc_long_all"))),
                "tradersShort": int(_safe_float(latest.get("traders_prod_merc_short_all"))),
            },
        ],
    }


def detect_push_exhaustion(
    kline_metrics: Dict[str, Any],
    agg_seg: Dict[str, Any],
    cohorts: Dict[str, Any],
    hl_recent: Dict[str, Any],
    cross_venue: Dict[str, Any],
) -> Dict[str, Any]:
    """Evaluate 5 quantitative signals deciding whether dominant entities are pushing or stopping."""
    pct_1h = _safe_float(kline_metrics.get("pct1h"))
    pct_4h = _safe_float(kline_metrics.get("pct4h"))
    big_net = _safe_float(agg_seg.get("whaleNetUsd"))
    hl_net = _safe_float(hl_recent.get("takerNetUsd"))
    prior_big = _safe_float(agg_seg.get("priorBigNetUsd"))
    recent_big = _safe_float(agg_seg.get("recentBigNetUsd"))
    top_pos_delta = _safe_float(cohorts.get("topPosRatioDelta1h"))
    glbl_delta = _safe_float(cohorts.get("globalRatioDelta1h"))
    oi_delta_1h = _safe_float(cohorts.get("oiDelta1hPct"))
    quadrant = str(cohorts.get("oiQuadrant") or "FLAT")
    taker_ratio = _safe_float(cohorts.get("takerBuySellRatio"), 1.0)
    kyle_recent = kline_metrics.get("kyleLambdaRecentBpsPerM")
    kyle_prior = kline_metrics.get("kyleLambdaPriorBpsPerM")
    kyle_ratio = kline_metrics.get("kyleImpactRatio")
    basis_bps = cross_venue.get("comexBasisBps")

    move_score = pct_4h * 0.6 + pct_1h * 0.8 + ((big_net + hl_net) / 2_000_000.0) * 0.25
    if pct_4h >= 0.12 or (pct_1h >= 0.08 and (big_net > 0.0 or top_pos_delta > 0.005)):
        push_dir = "UP"
    elif pct_4h <= -0.12 or (pct_1h <= -0.08 and (big_net < 0.0 or top_pos_delta < -0.005)):
        push_dir = "DOWN"
    elif abs(move_score) >= 0.15:
        push_dir = "UP" if move_score > 0 else "DOWN"
    else:
        push_dir = "BALANCED"

    s1_trig = False
    if push_dir == "UP" and abs(prior_big) >= 50_000.0:
        s1_trig = (prior_big > 0 and (recent_big < prior_big * 0.45 or recent_big < 0.0)) or big_net < -100_000.0
    elif push_dir == "DOWN" and abs(prior_big) >= 50_000.0:
        s1_trig = (prior_big < 0 and (recent_big > prior_big * 0.45 or recent_big > 0.0)) or big_net > 100_000.0
    s1_detail = f"Prior >=$50k: ${prior_big:+,.0f} vs Recent: ${recent_big:+,.0f}"

    s2_trig = bool(kyle_ratio is not None and kyle_ratio <= 0.60 and kyle_prior is not None and kyle_prior > 0.0)
    s2_detail = (
        f"Kyle λ recent {kyle_recent} vs prior {kyle_prior} bps/$1M (ratio {kyle_ratio}x)"
        if kyle_recent is not None and kyle_prior is not None
        else "Insufficient 5m bars for Kyle λ comparison"
    )

    if push_dir == "UP":
        s3_trig = oi_delta_1h < -0.08 or quadrant == "SHORT_COVERING"
    elif push_dir == "DOWN":
        s3_trig = oi_delta_1h < -0.08 or quadrant == "LONG_LIQUIDATION"
    else:
        s3_trig = False
    s3_detail = f"1h OI Δ {oi_delta_1h:+.2f}% · {quadrant}"

    if push_dir == "UP":
        s4_trig = top_pos_delta < -0.015 and glbl_delta > 0.005
    elif push_dir == "DOWN":
        s4_trig = top_pos_delta > 0.015 and glbl_delta < -0.005
    else:
        s4_trig = False
    s4_detail = f"TopPosR Δ {top_pos_delta:+.3f} vs Retail GlbAccR Δ {glbl_delta:+.3f}"

    if basis_bps is not None:
        if push_dir == "UP":
            s5_trig = float(basis_bps) <= -20.0
        elif push_dir == "DOWN":
            s5_trig = float(basis_bps) >= 20.0
        else:
            s5_trig = False
        s5_label = "Cross-Venue COMEX Basis Lag"
        s5_detail = f"BN Perp vs COMEX GC=F basis {float(basis_bps):+.1f} bps"
    else:
        if push_dir == "UP":
            s5_trig = taker_ratio <= 0.90
        elif push_dir == "DOWN":
            s5_trig = taker_ratio >= 1.10
        else:
            s5_trig = False
        s5_label = "Taker Aggression Flip"
        s5_detail = f"15m Taker Buy/Sell Ratio {taker_ratio:.3f}"

    signals = [
        {"id": "WHALE_DELTA_DECEL", "label": "Big-Flow (>=50k) Exhaustion", "triggered": s1_trig, "weight": 25, "detail": s1_detail},
        {"id": "KYLE_LAMBDA_ABSORB", "label": "Kyle λ Price-Impact Decay", "triggered": s2_trig, "weight": 25, "detail": s2_detail},
        {"id": "OI_EXHAUSTION", "label": "OI Cover / Unwind Regime", "triggered": s3_trig, "weight": 20, "detail": s3_detail},
        {"id": "TOP_WHALE_UNWIND", "label": "Whale Dist vs Retail Chase", "triggered": s4_trig, "weight": 20, "detail": s4_detail},
        {"id": "CROSS_VENUE_OR_TAKER", "label": s5_label, "triggered": s5_trig, "weight": 10, "detail": s5_detail},
    ]

    stop_score = sum(int(sig["weight"]) for sig in signals if sig["triggered"])
    if push_dir == "UP":
        if stop_score >= 60:
            status = "STOPPED_UP_PUSH"
        elif stop_score >= 35:
            status = "SLOWING_UP_PUSH"
        else:
            status = "PUSHING_UP"
    elif push_dir == "DOWN":
        if stop_score >= 60:
            status = "STOPPED_DOWN_PUSH"
        elif stop_score >= 35:
            status = "SLOWING_DOWN_PUSH"
        else:
            status = "PUSHING_DOWN"
    else:
        status = "ABSORBING" if stop_score >= 45 else "BALANCED"

    # Dominant pusher attribution string
    if status == "STOPPED_UP_PUSH":
        pusher = "Buyers exhausting into passive ask absorption (Retail chasing)" if s4_trig else "Upward push stalling / passive sellers absorbing"
    elif status == "STOPPED_DOWN_PUSH":
        pusher = "Sellers exhausting into passive bid absorption"
    elif quadrant == "SHORT_COVERING" and push_dir == "UP":
        pusher = "Short Covering Squeeze (OI falling, no fresh whale longs)"
    elif quadrant == "LONG_LIQUIDATION" and push_dir == "DOWN":
        pusher = "Long Liquidation Cascade (OI unwinding)"
    elif push_dir == "UP":
        pusher = "Perp Whales (>=50k) + HL Smart Buyers" if big_net > 0 and hl_net >= 0 else "Leveraged Perp Buyers (BN New Longs)"
    elif push_dir == "DOWN":
        pusher = "Perp Whales (>=50k) + HL Sellers" if big_net < 0 and hl_net <= 0 else "Aggressive Perp Shorts (BN New Shorts)"
    else:
        pusher = "Two-sided balanced order flow"

    return {
        "pushDirection": push_dir,
        "pushStatus": status,
        "stopConfidenceScore": stop_score,
        "dominantPusher": pusher,
        "stoppingSignals": signals,
    }


def _fetch_binance_bundle(bsym: str) -> Dict[str, Any]:
    base_f = "https://fapi.binance.com"
    urls = {
        "klines": f"{base_f}/fapi/v1/klines?symbol={bsym}&interval=5m&limit=60",
        "oi": f"{base_f}/futures/data/openInterestHist?symbol={bsym}&period=15m&limit=12",
        "top_pos": f"{base_f}/futures/data/topLongShortPositionRatio?symbol={bsym}&period=15m&limit=12",
        "top_acc": f"{base_f}/futures/data/topLongShortAccountRatio?symbol={bsym}&period=15m&limit=12",
        "glbl_acc": f"{base_f}/futures/data/globalLongShortAccountRatio?symbol={bsym}&period=15m&limit=12",
        "taker": f"{base_f}/futures/data/takerlongshortRatio?symbol={bsym}&period=15m&limit=12",
        "agg": f"{base_f}/fapi/v1/aggTrades?symbol={bsym}&limit=1000",
    }

    def _get(url: str) -> Any:
        try:
            return _http_get_json(url, timeout=4.0)
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=7) as ex:
        futs = {k: ex.submit(_get, u) for k, u in urls.items()}
        raw = {k: fut.result() for k, fut in futs.items()}

    klines = raw.get("klines") if isinstance(raw.get("klines"), list) else []
    agg = raw.get("agg") if isinstance(raw.get("agg"), list) else []
    oi_rows = raw.get("oi") if isinstance(raw.get("oi"), list) else []
    top_pos_rows = raw.get("top_pos") if isinstance(raw.get("top_pos"), list) else []
    top_acc_rows = raw.get("top_acc") if isinstance(raw.get("top_acc"), list) else []
    glbl_rows = raw.get("glbl_acc") if isinstance(raw.get("glbl_acc"), list) else []
    taker_rows = raw.get("taker") if isinstance(raw.get("taker"), list) else []

    kline_metrics = compute_kyle_vpin(klines)
    agg_seg = segment_aggtrades(agg)

    def _latest_and_delta(rows: List[Dict[str, Any]], key: str, back: int = 4) -> Tuple[Optional[float], float]:
        if not rows:
            return None, 0.0
        cur = _safe_float(rows[-1].get(key))
        idx = max(0, len(rows) - 1 - back)
        prev = _safe_float(rows[idx].get(key), cur)
        return round(cur, 4), round(cur - prev, 4)

    top_pos_r, top_pos_d = _latest_and_delta(top_pos_rows, "longShortRatio")
    top_acc_r, top_acc_d = _latest_and_delta(top_acc_rows, "longShortRatio")
    glbl_r, glbl_d = _latest_and_delta(glbl_rows, "longShortRatio")
    taker_r, taker_d = _latest_and_delta(taker_rows, "buySellRatio", back=1)

    oi_usd = round(_safe_float(oi_rows[-1].get("sumOpenInterestValue")), 2) if oi_rows else None
    oi_prev_usd = _safe_float(oi_rows[max(0, len(oi_rows) - 5)].get("sumOpenInterestValue")) if oi_rows else 0.0
    oi_delta_1h_pct = round(((oi_usd - oi_prev_usd) / oi_prev_usd) * 100.0, 3) if oi_usd and oi_prev_usd > 0 else 0.0

    last_ts = int(klines[-1][6]) if klines else 0
    return {
        "available": bool(klines or agg or oi_rows),
        "binanceSymbol": bsym,
        "updatedAtMs": last_ts,
        "klineMetrics": kline_metrics,
        "aggTradesBuckets": agg_seg,
        "cohorts": {
            "topPosRatio": top_pos_r,
            "topPosRatioDelta1h": top_pos_d,
            "topAccRatio": top_acc_r,
            "topAccRatioDelta1h": top_acc_d,
            "globalAccRatio": glbl_r,
            "globalRatioDelta1h": glbl_d,
            "takerBuySellRatio": taker_r,
            "takerBuySellDelta": taker_d,
            "oiUsd": oi_usd,
            "oiDelta1hPct": oi_delta_1h_pct,
            "oiQuadrant": classify_oi_quadrant(_safe_float(kline_metrics.get("pct1h")), oi_delta_1h_pct),
            "vpinPct": kline_metrics.get("vpinPct"),
            "kyleLambdaRecentBpsPerM": kline_metrics.get("kyleLambdaRecentBpsPerM"),
            "kyleLambdaPriorBpsPerM": kline_metrics.get("kyleLambdaPriorBpsPerM"),
            "kyleImpactRatio": kline_metrics.get("kyleImpactRatio"),
        },
    }


def _fetch_hl_recent_bundle(hl_coin: str) -> Dict[str, Any]:
    if not hl_coin:
        return {"available": False, "hlCoin": "", "tradeCount": 0, "uniqueWallets": 0, "namedWallets": 0, "totalUsd": 0.0, "takerBuyUsd": 0.0, "takerSellUsd": 0.0, "takerNetUsd": 0.0, "buyers": [], "sellers": []}
    try:
        trades = _post_hl_info({"type": "recentTrades", "coin": hl_coin}, timeout=4.5)
    except Exception:
        trades = []
    if not isinstance(trades, list):
        trades = []
    try:
        wallets, _age = get_tracked_wallets(cache_path=DEFAULT_LB_CACHE_PATH)
        wallet_meta = {str(w.get("address") or "").lower(): w for w in wallets if w.get("address")}
    except Exception:
        wallet_meta = {}
    out = attribute_hl_recent_trades(trades, wallet_meta)
    out["available"] = bool(trades)
    out["hlCoin"] = hl_coin
    return out


def _fetch_hl_open_positions(sym_u: str) -> List[Dict[str, Any]]:
    try:
        payload = fetch_live_whale_orders(sym_u, scope="sym", min_usd=10_000.0, limit=12, named_only=False, smart_only=False)
        rows = []
        for w in payload.get("wallets") or []:
            for pos in w.get("positions") or []:
                rows.append(
                    {
                        "alias": w.get("displayName") or short_wallet(str(w.get("address") or "")),
                        "address": w.get("address") or "",
                        "tierTag": w.get("tierTag") or "WHALE",
                        "isSmartMoney": bool(w.get("isSmartMoney")),
                        "side": pos.get("side") or "",
                        "usd": round(_safe_float(pos.get("usd")), 0),
                        "upnlUsd": round(_safe_float(pos.get("upnlUsd")), 0),
                        "entryPx": _safe_float(pos.get("entryPx")),
                        "liqPx": _safe_float(pos.get("liqPx")) if pos.get("liqPx") else None,
                    }
                )
        rows.sort(key=lambda r: r["usd"], reverse=True)
        return rows[:10]
    except Exception:
        return []


def _fetch_cftc_cot(sym_u: str) -> Dict[str, Any]:
    spec = _CFTC_COMMODITY_CODES.get(sym_u)
    if not spec:
        return {"available": False, "reason": "CFTC Disaggregated COT covers physical commodities (XAU, XAG, CL, COPPER)."}
    code, label = spec
    cached = _cache_get(("cftc", code), ttl_s=3600.0)
    if cached is not None:
        return cached
    url = f"{_CFTC_ENDPOINT}?cftc_contract_market_code={code}&%24order=report_date_as_yyyy_mm_dd%20DESC&%24limit=2"
    try:
        rows = _http_get_json(url, timeout=5.0)
        if not isinstance(rows, list):
            return {"available": False, "contractCode": code, "contractLabel": label}
        return _cache_set(("cftc", code), _parse_cftc_disagg_row(rows, label, code))
    except Exception as exc:
        return {"available": False, "contractCode": code, "contractLabel": label, "reason": str(exc)}


def _fetch_same_scale_mt5_quote(base_u: str) -> Optional[Dict[str, Any]]:
    """Prefer full-troy-ounce XAUUSD on MT5 for cross-venue basis comparison (avoid 1g GAUUSD scale mismatch)."""
    if base_u in ("XAU", "GOLD"):
        try:
            import MetaTrader5 as mt5  # type: ignore
            from liquidation_terminal.server.inhouse_fx_engine import _MT5_CALL_LOCK

            with _MT5_CALL_LOCK:
                if mt5.initialize():
                    for cand in ("XAUUSD.pi", "XAUUSD.p", "XAUUSD"):
                        if mt5.symbol_info(cand) is not None:
                            mt5.symbol_select(cand, True)
                            tk = mt5.symbol_info_tick(cand)
                            bid = _safe_float(getattr(tk, "bid", 0.0))
                            ask = _safe_float(getattr(tk, "ask", 0.0)) or bid
                            if bid > 0.0:
                                mid = 0.5 * (bid + ask)
                                sp_bps = round(((ask - bid) / mid) * 10_000.0, 3) if mid > 0 else 0.0
                                return {"mt5Symbol": cand, "bid": bid, "ask": ask, "mid": mid, "spreadBps": sp_bps}
        except Exception:
            pass
    mt5_q = _fetch_mt5_non_binance_quote(base_u)
    if mt5_q and base_u in ("XAU", "GOLD") and "GAU" in str(mt5_q.get("mt5Symbol") or "").upper():
        return None
    return mt5_q


def _fetch_cross_venue(sym_u: str, bn_last_px: Optional[float]) -> Dict[str, Any]:
    cfg = _CROSS_VENUE_MAP.get(sym_u)
    if not cfg:
        return {"available": False}
    cache_key = ("xvenue", sym_u)
    cached = _cache_get(cache_key, ttl_s=20.0)
    if cached is not None:
        out = dict(cached)
    else:
        out = {
            "available": False,
            "futuresSymbol": cfg.get("futures"),
            "futuresPrice": None,
            "etfSymbol": cfg.get("etf"),
            "etfPrice": None,
            "etf5mVol": None,
            "etfVolRatio": None,
            "paxgPrice": None,
            "mt5SpotBid": None,
            "mt5SpotAsk": None,
            "mt5SpotMid": None,
            "mt5SpreadBps": None,
        }
        try:
            mt5_q = _fetch_same_scale_mt5_quote(cfg.get("mt5", sym_u))
            if mt5_q:
                out["mt5Symbol"] = mt5_q.get("mt5Symbol")
                out["mt5SpotBid"] = mt5_q.get("bid")
                out["mt5SpotAsk"] = mt5_q.get("ask")
                out["mt5SpotMid"] = mt5_q.get("mid")
                out["mt5SpreadBps"] = mt5_q.get("spreadBps")
                out["available"] = True
        except Exception:
            pass
        if cfg.get("paxg"):
            try:
                tk = _http_get_json(f"https://api.binance.com/api/v3/ticker/price?symbol={cfg['paxg']}", timeout=3.0)
                px = _safe_float((tk or {}).get("price"))
                if px > 0.0:
                    out["paxgPrice"] = round(px, 2)
                    out["available"] = True
            except Exception:
                pass
        try:
            import yfinance as yf  # type: ignore

            fut_sym = cfg.get("futures")
            if fut_sym:
                h_fut = yf.Ticker(fut_sym).history(period="1d", interval="5m")
                if h_fut is not None and not h_fut.empty:
                    out["futuresPrice"] = round(float(h_fut["Close"].iloc[-1]), 3)
                    out["available"] = True
            etf_sym = cfg.get("etf")
            if etf_sym:
                h_etf = yf.Ticker(etf_sym).history(period="1d", interval="5m")
                if h_etf is not None and not h_etf.empty:
                    vols = h_etf["Volume"].dropna().tolist()
                    out["etfPrice"] = round(float(h_etf["Close"].iloc[-1]), 3)
                    if vols:
                        cur_v = float(vols[-1])
                        avg_v = sum(float(v) for v in vols[:-1]) / max(1, len(vols) - 1) if len(vols) > 1 else cur_v
                        out["etf5mVol"] = int(cur_v)
                        out["etfVolRatio"] = round(cur_v / avg_v, 2) if avg_v > 0 else None
                    out["available"] = True
        except Exception:
            pass
        _cache_set(cache_key, out)

    ref_px = bn_last_px or out.get("mt5SpotMid")
    fut_px = out.get("futuresPrice")
    mt5_px = out.get("mt5SpotMid")
    out["bnPrice"] = bn_last_px
    out["comexBasisBps"] = (
        round(((bn_last_px - fut_px) / fut_px) * 10_000.0, 2)
        if bn_last_px and fut_px and fut_px > 0.0
        else None
    )
    out["mt5BasisBps"] = (
        round(((bn_last_px - mt5_px) / mt5_px) * 10_000.0, 2)
        if bn_last_px and mt5_px and mt5_px > 0.0
        else None
    )
    out["paxgBasisBps"] = (
        round(((out["paxgPrice"] - ref_px) / ref_px) * 10_000.0, 2)
        if ref_px and out.get("paxgPrice")
        else None
    )
    return out


def build_entity_flow_payload(sym: str, *, include_hl_positions: bool = True) -> Dict[str, Any]:
    """Assemble the complete real-time entity attribution & push-exhaustion payload for `<SYM>`."""
    sym_u = (sym or "XAU").upper().strip().replace("USDT", "")
    if not sym_u:
        sym_u = "XAU"

    if is_fx_symbol(sym_u):
        return {
            "ok": True,
            "sym": sym_u,
            "supported": False,
            "reason": "Entity attribution covers perp & commodity futures (spot FX pairs omitted).",
            "pushStatus": "UNSUPPORTED",
            "pushDirection": "BALANCED",
            "stopConfidenceScore": 0,
            "dominantPusher": "Spot FX OTC (no centralized perp tape)",
            "stoppingSignals": [],
            "cohorts": {},
            "klineMetrics": {},
            "aggTradesBuckets": segment_aggtrades([]),
            "hlRecentEntities": _fetch_hl_recent_bundle(""),
            "hlOpenPositions": [],
            "crossVenue": {"available": False},
            "cot": {"available": False},
            "generatedAt": int(time.time()),
        }

    bsym = _supports_binance_perp(sym_u)
    hl_coin, hl_dex = resolve_hl_coin(sym_u)

    with ThreadPoolExecutor(max_workers=5) as ex:
        fut_bn = ex.submit(_fetch_binance_bundle, bsym) if bsym else None
        fut_hl = ex.submit(_fetch_hl_recent_bundle, hl_coin) if hl_coin else None
        fut_cot = ex.submit(_fetch_cftc_cot, sym_u)
        fut_pos = ex.submit(_fetch_hl_open_positions, sym_u) if include_hl_positions else None

        bn_data = fut_bn.result() if fut_bn else {"available": False, "klineMetrics": compute_kyle_vpin([]), "aggTradesBuckets": segment_aggtrades([]), "cohorts": {}}
        hl_data = fut_hl.result() if fut_hl else _fetch_hl_recent_bundle("")
        cot_data = fut_cot.result()
        hl_positions = fut_pos.result() if fut_pos else []

    bn_last = (bn_data.get("klineMetrics") or {}).get("lastClose")
    cross_venue = _fetch_cross_venue(sym_u, bn_last)
    supported = bool(bn_data.get("available") or hl_data.get("available") or cot_data.get("available") or cross_venue.get("available"))

    if not supported:
        return {
            "ok": True,
            "sym": sym_u,
            "supported": False,
            "reason": f"No Binance perp, Hyperliquid, or CFTC feed mapped for {sym_u}.",
            "pushStatus": "UNSUPPORTED",
            "pushDirection": "BALANCED",
            "stopConfidenceScore": 0,
            "dominantPusher": "No attribution feed",
            "stoppingSignals": [],
            "cohorts": {},
            "klineMetrics": compute_kyle_vpin([]),
            "aggTradesBuckets": segment_aggtrades([]),
            "hlRecentEntities": hl_data,
            "hlOpenPositions": [],
            "crossVenue": cross_venue,
            "cot": cot_data,
            "generatedAt": int(time.time()),
        }

    verdict = detect_push_exhaustion(
        bn_data.get("klineMetrics") or {},
        bn_data.get("aggTradesBuckets") or {},
        bn_data.get("cohorts") or {},
        hl_data,
        cross_venue,
    )

    return {
        "ok": True,
        "sym": sym_u,
        "supported": True,
        "binanceSymbol": bsym,
        "hlCoin": hl_coin,
        "hlDex": hl_dex,
        "pushStatus": verdict["pushStatus"],
        "pushDirection": verdict["pushDirection"],
        "stopConfidenceScore": verdict["stopConfidenceScore"],
        "dominantPusher": verdict["dominantPusher"],
        "stoppingSignals": verdict["stoppingSignals"],
        "cohorts": bn_data.get("cohorts") or {},
        "klineMetrics": bn_data.get("klineMetrics") or {},
        "aggTradesBuckets": bn_data.get("aggTradesBuckets") or {},
        "hlRecentEntities": hl_data,
        "hlOpenPositions": hl_positions,
        "crossVenue": cross_venue,
        "cot": cot_data,
        "generatedAt": int(time.time()),
    }
