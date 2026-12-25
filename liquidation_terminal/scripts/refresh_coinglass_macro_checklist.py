#!/usr/bin/env python3
"""4H Narrative CoinGlass + Cross-Asset Macro Checklist Refresher (Canonical Standard).

Fetches & decrypts verified live CoinGlass endpoints via `scripts/cg_client.py`
(ETF overview, BTC/ETH/SOL + top-32 spot netflows, Coinbase Premium, Puell,
Fear & Greed, AHR999, Bubble Index, BTC L/S ratio, 973-coin Funding Rates, and
1h/4h/12h/24h Liquidation info for BTC/ETH/SOL/XRP/DOGE/LTC/TAO) PLUS live
cross-asset macro quotes (DXY, VIX, US10Y, SPY, QQQ, GOLD, SILVER, OIL) via
public Yahoo Finance v8 chart JSON.

Writes canonical CSVs and `historical_data/coinglass_macro/checklist_4h.json`
with `T-1_FINALIZED_DAY_ONLY` lag policy on daily series (zero lookahead).
"""
from __future__ import annotations

import csv
import json
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.cg_client import fetch_decrypted  # noqa: E402

OUT_DIR = ROOT / "historical_data" / "coinglass_macro"
CHECKLIST_JSON = OUT_DIR / "checklist_4h.json"

ALL32 = [
    "BTC", "AAVE", "APT", "XRP", "ETC", "XLM", "XAU", "AVAX",
    "ADA", "OP", "FIL", "HBAR", "ETH", "XAG", "BNB", "DOGE",
    "SUI", "SOL", "TAO", "BCH", "DOT", "SEI", "UNI", "LINK",
    "TIA", "INJ", "NEAR", "LTC", "LDO", "TRX", "ARB", "ZEC",
]

ENDPOINTS = {
    "etf_overview": "https://capi.coinglass.com/api/etf/overview",
    "btc_spot_1d": "https://capi.coinglass.com/api/v2/kline?diff=false&minLimit=false&limit=300&interval=h24&symbol=ALL%23BTC%23aggregated_spot_buy_sell_usd",
    "btc_spot_1w": "https://capi.coinglass.com/api/v2/kline?diff=false&minLimit=false&limit=300&interval=w1&symbol=ALL%23BTC%23aggregated_spot_buy_sell_usd",
    "eth_spot_1d": "https://capi.coinglass.com/api/v2/kline?diff=false&minLimit=false&limit=300&interval=h24&symbol=ALL%23ETH%23aggregated_spot_buy_sell_usd",
    "sol_spot_1d": "https://capi.coinglass.com/api/v2/kline?diff=false&minLimit=false&limit=300&interval=h24&symbol=ALL%23SOL%23aggregated_spot_buy_sell_usd",
    "cb_prem_1d": "https://capi.coinglass.com/api/v2/kline?diff=false&minLimit=false&limit=300&interval=h24&symbol=Coinbase_BTCUSD%23Binance_BTCUSDT%23coinbase_premium_index",
    "fear_greed": "https://capi.coinglass.com/api/index/fearGreed",
    "ahr999": "https://capi.coinglass.com/api/index/ahr999",
    "puell": "https://capi.coinglass.com/api/index/puellMultiple",
    "bubble": "https://capi.coinglass.com/api/index/bitcoinBubbleIndex",
    "ls_ratio": "https://capi.coinglass.com/api/futures/longShortChart?symbol=BTC&timeType=4",
    "funding_home": "https://capi.coinglass.com/api/fundingRate/v2/home",
}

SPOT_EXTRA_SYMS = ["XRP", "BNB", "DOGE", "ADA", "AVAX", "LINK", "SUI", "LTC", "TAO", "BCH", "DOT", "UNI", "NEAR", "ARB", "OP", "FIL", "APT", "INJ", "HBAR", "AAVE", "ETC", "XLM", "SEI", "TIA", "LDO", "TRX", "ZEC"]
LIQ_INFO_SYMS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "ADA", "SUI", "LTC", "TAO"]
YAHOO_MACRO = [
    ("DXY", "DX-Y.NYB"),
    ("VIX", "^VIX"),
    ("US10Y", "^TNX"),
    ("SPY", "SPY"),
    ("QQQ", "QQQ"),
    ("GOLD", "GC=F"),
    ("SILVER", "SI=F"),
    ("OIL", "CL=F"),
]


def _safe_fetch(url: str) -> Any:
    try:
        res = fetch_decrypted(url)
        if isinstance(res, dict) and ("http_status" in res or res.get("success") is False):
            return None
        return res
    except Exception:
        return None


def _fetch_yahoo_macro() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for name, tk in YAHOO_MACRO:
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(tk)}?interval=1d&range=15d"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            js = json.loads(urllib.request.urlopen(req, timeout=7).read())
            res = js["chart"]["result"][0]
            cl = [float(x) for x in res["indicators"]["quote"][0]["close"] if x is not None]
            if len(cl) >= 2:
                last = cl[-1]
                d1 = ((last / cl[-2]) - 1.0) * 100.0
                d5 = ((last / cl[max(0, len(cl) - 6)]) - 1.0) * 100.0
                out[name] = {"ticker": tk, "price": round(last, 4), "chg_1d_pct": round(d1, 2), "chg_5d_pct": round(d5, 2)}
        except Exception as exc:
            out[name] = {"ticker": tk, "error": str(exc)[:80]}
    return out


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    now_ts = int(time.time())
    today_day = now_ts // 86400
    snap: dict[str, Any] = {
        "updated_utc": datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat(),
        "lag_policy": "T-1_FINALIZED_DAY_ONLY",
        "standard": "4H_DEEP_DUAL_LAYOUT_32_V2",
        "items": {},
    }

    # Preserve prior deep browser digest fields so API refresh doesn't wipe them
    if CHECKLIST_JSON.exists():
        try:
            prev = json.loads(CHECKLIST_JSON.read_text(encoding="utf-8"))
            for keep_k in ("sources_checked", "deep_digest_counts", "deep_sentiment", "ff_x_digest"):
                if keep_k in prev:
                    snap[keep_k] = prev[keep_k]
        except Exception:
            pass

    # 1. Crypto ETF Net Flows -> canonical CSV used live by z2_live_executor.etf_5d_scaler!
    etf = _safe_fetch(ENDPOINTS["etf_overview"])
    if isinstance(etf, dict) and isinstance(etf.get("history"), list) and etf["history"]:
        rows = []
        for x in etf["history"]:
            t = int(x["date"] // 1000)
            mp = x.get("map") or {}
            btc_f = float((mp.get("BTC") or {}).get("changeUsd") or 0.0)
            eth_f = float((mp.get("ETH") or {}).get("changeUsd") or 0.0)
            sol_f = float((mp.get("SOL") or {}).get("changeUsd") or 0.0)
            xrp_f = float((mp.get("XRP") or {}).get("changeUsd") or 0.0)
            tot_f = sum(float((v or {}).get("changeUsd") or 0.0) for v in mp.values() if isinstance(v, dict))
            rows.append({
                "ts": t, "day": t // 86400,
                "date": datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d"),
                "etf_btc": btc_f, "etf_eth": eth_f, "etf_sol": sol_f, "etf_xrp": xrp_f, "etf_tot": tot_f,
            })
        rows.sort(key=lambda r: r["ts"])
        for i, r in enumerate(rows):
            r["etf_5d"] = sum(x["etf_tot"] for x in rows[max(0, i - 4):i + 1])
            r["etf_10d"] = sum(x["etf_tot"] for x in rows[max(0, i - 9):i + 1])
            r["btc_5d"] = sum(x["etf_btc"] for x in rows[max(0, i - 4):i + 1])
        csv_p = OUT_DIR / "crypto_etf_netflows_1d.csv"
        with csv_p.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=["ts", "day", "date", "etf_btc", "etf_eth", "etf_tot", "etf_5d", "etf_10d", "btc_5d"])
            w.writeheader()
            w.writerows([{k: r[k] for k in ("ts", "day", "date", "etf_btc", "etf_eth", "etf_tot", "etf_5d", "etf_10d", "btc_5d")} for r in rows])
        fin = [r for r in rows if r["day"] < today_day][-1]
        snap["items"]["etf_flows"] = {
            "date": fin["date"], "etf_1d_usd": round(fin["etf_tot"], 0),
            "etf_5d_usd": round(fin["etf_5d"], 0), "etf_10d_usd": round(fin["etf_10d"], 0),
            "btc_1d_usd": round(fin["etf_btc"], 0), "eth_1d_usd": round(fin["etf_eth"], 0),
            "sol_1d_usd": round(fin["etf_sol"], 0), "xrp_1d_usd": round(fin["etf_xrp"], 0),
            "btc_5d_usd": round(fin["btc_5d"], 0),
            "short_bias": "TAILWIND (1.15x)" if fin["etf_5d"] < 0 else "HEADWIND (0.85x)",
        }

    # 2. BTC / ETH / SOL Spot Taker Netflow 1D (+ canonical CSVs)
    for key, fname in (("btc_spot_1d", "btc_spot_netflow_1d.csv"), ("eth_spot_1d", "eth_spot_netflow_1d.csv"), ("sol_spot_1d", "sol_spot_netflow_1d.csv")):
        raw = _safe_fetch(ENDPOINTS[key])
        if isinstance(raw, list) and raw:
            rows = [{
                "ts": int(r[0]), "day": int(r[0]) // 86400,
                "date": datetime.fromtimestamp(int(r[0]), tz=timezone.utc).strftime("%Y-%m-%d"),
                "buy": float(r[1]), "sell": float(r[2]), "net": float(r[1]) - float(r[2]),
            } for r in raw if len(r) >= 3]
            rows.sort(key=lambda x: x["ts"])
            for i, r in enumerate(rows):
                r["net_5d"] = sum(x["net"] for x in rows[max(0, i - 4):i + 1])
            with (OUT_DIR / fname).open("w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=["ts", "day", "date", "buy", "sell", "net", "net_5d"])
                w.writeheader()
                w.writerows(rows)
            fin_list = [r for r in rows if r["day"] < today_day]
            if fin_list:
                fin = fin_list[-1]
                snap["items"][key] = {
                    "date": fin["date"], "net_1d_usd": round(fin["net"], 0), "net_5d_usd": round(fin["net_5d"], 0),
                    "note": "pos=bounce buying into resistance" if fin["net_5d"] > 0 else "neg=spot selling",
                }

    # 2b. Per-coin Spot Netflow 1D/5D across remaining crypto assets
    spot_map: dict[str, dict[str, Any]] = {}
    for sym in SPOT_EXTRA_SYMS:
        u = f"https://capi.coinglass.com/api/v2/kline?diff=false&minLimit=false&limit=10&interval=h24&symbol=ALL%23{sym}%23aggregated_spot_buy_sell_usd"
        raw = _safe_fetch(u)
        if isinstance(raw, list) and raw:
            fin_rows = [(int(r[0]), float(r[1]) - float(r[2])) for r in raw if len(r) >= 3 and int(r[0]) // 86400 < today_day]
            if fin_rows:
                fin_rows.sort(key=lambda x: x[0])
                net1 = fin_rows[-1][1]
                net5 = sum(v for _, v in fin_rows[-5:])
                spot_map[sym] = {"net_1d_m": round(net1 / 1e6, 2), "net_5d_m": round(net5 / 1e6, 2)}
    snap["spot_flows_30_m"] = spot_map

    # 3. Coinbase Premium 1D
    cb = _safe_fetch(ENDPOINTS["cb_prem_1d"])
    if isinstance(cb, list) and cb:
        fin_cb = [r for r in cb if int(r[0]) // 86400 < today_day]
        if fin_cb:
            last5 = fin_cb[-5:]
            pct1 = float(last5[-1][1])
            pct5 = sum(float(x[1]) for x in last5) / len(last5)
            snap["items"]["coinbase_premium"] = {
                "date": datetime.fromtimestamp(int(last5[-1][0]), tz=timezone.utc).strftime("%Y-%m-%d"),
                "pct_1d": round(pct1, 4), "pct_5d_avg": round(pct5, 4),
                "short_bias": "US_SELL_TAILWIND" if pct1 < 0 else "US_BUY_CAUTION",
            }

    # 4. Puell Multiple
    pu = _safe_fetch(ENDPOINTS["puell"])
    if isinstance(pu, list) and pu:
        fin_pu = [r for r in pu if r.get("createTime") and int(r["createTime"] // 1000) // 86400 < today_day]
        if fin_pu:
            pv = float(fin_pu[-1]["puellMultiple"])
            zone = "SWEET_SPOT_0.8_1.5" if 0.8 <= pv <= 1.5 else ("MINER_STRESS_LT_0.8" if pv < 0.8 else "EUPHORIA_GT_1.5")
            snap["items"]["puell"] = {"value": round(pv, 4), "zone": zone}

    # 5. Fear & Greed
    fg = _safe_fetch(ENDPOINTS["fear_greed"])
    if isinstance(fg, dict) and fg.get("values"):
        snap["items"]["fear_greed"] = {"value": float(fg["values"][-1])}

    # 6. AHR999
    ahr = _safe_fetch(ENDPOINTS["ahr999"])
    if isinstance(ahr, list) and ahr:
        snap["items"]["ahr999"] = {"date": ahr[-1].get("date"), "value": round(float(ahr[-1]["ahr999"]), 4)}

    # 7. Bitcoin Bubble Index
    bub = _safe_fetch(ENDPOINTS["bubble"])
    if isinstance(bub, list) and bub:
        last_b = bub[-1]
        if isinstance(last_b, dict) and "c" in last_b:
            snap["items"]["bubble_index"] = {"value": round(float(last_b["c"]), 4), "price": last_b.get("price")}

    # 8. BTC L/S Ratio
    ls = _safe_fetch(ENDPOINTS["ls_ratio"])
    if isinstance(ls, dict) and ls.get("longShortRateList"):
        snap["items"]["btc_ls_ratio"] = {"value": round(float(ls["longShortRateList"][-1]), 4)}

    # 9. Cross-Exchange Funding Rates (all 32 assets; uMarginList average + Binance)
    fr_raw = _safe_fetch(ENDPOINTS["funding_home"])
    fr_map: dict[str, dict[str, Any]] = {}
    if isinstance(fr_raw, list):
        by_sym = {str(x.get("symbol") or "").upper(): x for x in fr_raw if isinstance(x, dict)}
        for s in ALL32:
            lookup = "XAUT" if s == "XAU" else s
            row = by_sym.get(lookup)
            if not row:
                continue
            um = [e for e in (row.get("uMarginList") or []) if isinstance(e, dict) and e.get("rate") is not None]
            if not um:
                continue
            bn = next((e for e in um if e.get("exchangeName") == "Binance"), None)
            avg_r = sum(float(e["rate"]) for e in um) / len(um)
            fr_map[s] = {
                "bn_pct": round(float(bn["rate"]), 5) if bn else None,
                "avg_pct": round(avg_r, 5),
                "venues": len(um),
            }
    snap["funding_rates_32"] = fr_map

    # 10. Multi-horizon Liquidation Snapshot (1h / 4h / 12h / 24h)
    liq_map: dict[str, dict[str, Any]] = {}
    for s in LIQ_INFO_SYMS:
        lr = _safe_fetch(f"https://capi.coinglass.com/api/futures/liquidation/info?symbol={s}")
        inf = (lr or {}).get("info") if isinstance(lr, dict) else None
        if isinstance(inf, dict) and float(inf.get("h24TotalVolUsd") or 0) > 0:
            l1, s1 = float(inf.get("longVolUsd1h") or 0), float(inf.get("shortVolUsd1h") or 0)
            l4, s4 = float(inf.get("longVolUsd4h") or 0), float(inf.get("shortVolUsd4h") or 0)
            l24, s24 = float(inf.get("longVolUsd24h") or 0), float(inf.get("shortVolUsd24h") or 0)
            liq_map[s] = {
                "h1_long_m": round(l1 / 1e6, 2), "h1_short_m": round(s1 / 1e6, 2),
                "h4_long_m": round(l4 / 1e6, 2), "h4_short_m": round(s4 / 1e6, 2),
                "h24_long_m": round(l24 / 1e6, 2), "h24_short_m": round(s24 / 1e6, 2),
                "h24_long_share_pct": round(100.0 * l24 / max(1.0, l24 + s24), 1),
            }
    snap["liquidations_live"] = liq_map

    # 11. Cross-Asset TradFi Macro Quotes (DXY, VIX, US10Y, SPY, QQQ, GOLD, SILVER, OIL)
    macro = _fetch_yahoo_macro()
    snap["cross_asset_macro"] = macro

    # Combined Confluence Flags (strictly point-in-time)
    etf5 = (snap["items"].get("etf_flows") or {}).get("etf_5d_usd")
    spot5 = (snap["items"].get("btc_spot_1d") or {}).get("net_5d_usd")
    cb1 = (snap["items"].get("coinbase_premium") or {}).get("pct_1d")
    dxy5 = (macro.get("DXY") or {}).get("chg_5d_pct")
    tnx = (macro.get("US10Y") or {}).get("price")
    oil5 = (macro.get("OIL") or {}).get("chg_5d_pct")
    btc_liq24 = (liq_map.get("BTC") or {}).get("h24_long_share_pct")
    flags: list[str] = []
    if etf5 is not None and etf5 < 0: flags.append("ETF5_OUTFLOW")
    if spot5 is not None and spot5 > 0: flags.append("SPOT5_BOUNCE_BUY")
    if cb1 is not None and cb1 < 0: flags.append("CB_PREM_NEG")
    if etf5 is not None and spot5 is not None and etf5 < 0 and spot5 > 0: flags.append("DIST_TRAP_COMBO")
    if dxy5 is not None and dxy5 > 0.3: flags.append("DXY_STRONG_HEADWIND")
    if tnx is not None and tnx >= 4.5: flags.append("US10Y_HIGH_YIELD")
    if oil5 is not None and oil5 > 2.5: flags.append("OIL_GEOPOL_SPIKE")
    if btc_liq24 is not None and btc_liq24 >= 60.0: flags.append("BTC_LONG_FLUSH_DOM")
    snap["short_confluence_flags"] = flags

    CHECKLIST_JSON.write_text(json.dumps(snap, indent=2), encoding="utf-8")

    print(f"=== 4H COINGLASS + CROSS-ASSET MACRO CHECKLIST ({snap['updated_utc']}, T-1) ===")
    for k, v in snap["items"].items():
        print(f"  [x] {k:18s}: {v}")
    print(f"  [x] spot_flows_30_m   : {len(spot_map)} coins fetched")
    print(f"  [x] funding_rates_32  : {len(fr_map)}/32 coins fetched")
    print(f"  [x] liquidations_live : {len(liq_map)} coins (BTC 1h L=${(liq_map.get('BTC') or {}).get('h1_long_m')}M / S=${(liq_map.get('BTC') or {}).get('h1_short_m')}M)")
    print("  [x] cross_asset_macro : " + ", ".join(
        f"{k}={v.get('price')}({v.get('chg_1d_pct'):+.2f}%/{v.get('chg_5d_pct'):+.2f}%)"
        for k, v in macro.items() if "price" in v
    ))
    print(f"  SHORT CONFLUENCE      : {', '.join(flags) if flags else 'NONE'}")
    print(f"  Saved: {CHECKLIST_JSON}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
