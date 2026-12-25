#!/usr/bin/env python3
"""Read-only 4H Market-Maker / Operator Positioning Collector (CoinGlass via Chrome CDP :9222).

Collects compact quantitative metrics (no raw bin dumping) across ALL 48 :3058 assets:
  1. Exchange Liquidation Map (`api/index/2/exLiqMap`, Binance + OKX + Bybit) across
     all API-supported requested horizons:
       - 1D -> interval=1d
       - 3D -> interval=3
       - 7D -> interval=7d
       - 30D -> interval=30d
     (Note: 14D returns CoinGlass code 40001 on both `14` and `14d`; optional `--with-90d` adds `90d`.)
  2. Hyperliquid Whale Top-Position Liq Map (`api/hyperliquid/topPosition/liqMap`) for BTC/ETH.
  3. Large Orderbook Statistics (`coinglass.com/large-orderbook-statistics/BTC`) — reads open
     user tab read-only when present, otherwise opens a temp tab closed in `finally`.

Persists:
  - Latest summary: `historical_data/coinglass_macro/operator_positioning_4h.json`
  - Append-only compact time series: `historical_data/coinglass_macro/exliq_term_structure.jsonl`

Advisory context only: does NOT override :3058 execution gates or hard risk limits.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import requests
import websocket

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.cg_client import decrypt_response  # noqa: E402

CDP_BASE = "http://127.0.0.1:9222"
OUT_DIR = REPO_ROOT / "historical_data" / "coinglass_macro"
OUT_PATH = OUT_DIR / "operator_positioning_4h.json"
TS_PATH = OUT_DIR / "exliq_term_structure.jsonl"

# Exact CoinGlass API tokens verified live on 2026-12-22 (14/14d return code 40001).
DEFAULT_HORIZONS: tuple[tuple[str, str], ...] = (
    ("1D", "1d"),
    ("3D", "3"),
    ("7D", "7d"),
    ("30D", "30d"),
)
UNSUPPORTED_HORIZONS: tuple[str, ...] = ("14D",)

ALL48 = [
    "BTC", "AAVE", "APT", "XRP", "ETC", "XLM", "XAU", "AVAX",
    "ADA", "OP", "FIL", "HBAR", "ETH", "XAG", "BNB", "DOGE",
    "SUI", "SOL", "TAO", "BCH", "DOT", "SEI", "UNI", "LINK",
    "TIA", "INJ", "NEAR", "LTC", "LDO", "TRX", "ARB", "ZEC",
    "CL", "BZ", "NVDA", "TQQQ",
    "ONDO", "STRK", "HYPE", "GTC", "GOOGL", "INTC", "SPCX", "MSTR",
    "RIVER", "BEAT", "PAXG", "QQQ",
]


def _cdp_call(ws: Any, method: str, params: dict[str, Any] | None = None, msg_id: int = 1) -> dict[str, Any]:
    ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
    while True:
        msg = json.loads(ws.recv())
        if msg.get("id") == msg_id:
            return msg


def _open_temp_tab(url: str) -> dict[str, Any]:
    req = urllib.request.Request(f"{CDP_BASE}/json/new?{urllib.parse.quote(url, safe=':/?=&#')}", method="PUT")
    return json.loads(urllib.request.urlopen(req, timeout=8).read())


def _close_tab(tab_id: str) -> None:
    try:
        urllib.request.urlopen(f"{CDP_BASE}/json/close/{tab_id}", timeout=5).read()
    except Exception:
        pass


def _get_cg_session_headers() -> dict[str, str]:
    req_hdrs: dict[str, str] = {}
    cookies: dict[str, str] = {}
    # Attempt 1: short-lived temp tab to sniff exLiqMap request headers + cookies
    tab: dict[str, Any] | None = None
    try:
        tab = _open_temp_tab("https://www.coinglass.com/pro/futures/LiquidationMap")
        ws = websocket.create_connection(tab["webSocketDebuggerUrl"], timeout=15)
        try:
            mid = 1
            _cdp_call(ws, "Network.enable", msg_id=mid); mid += 1
            t0 = time.time()
            while time.time() - t0 < 7.0 and not req_hdrs.get("User-Agent"):
                ws.settimeout(0.6)
                try:
                    msg = json.loads(ws.recv())
                    if msg.get("method") == "Network.requestWillBeSent":
                        u = msg["params"]["request"]["url"]
                        if "exLiqMap" in u:
                            req_hdrs = msg["params"]["request"].get("headers") or {}
                except Exception:
                    pass
            ws.settimeout(10)
            ck = _cdp_call(ws, "Network.getCookies", {"urls": ["https://capi.coinglass.com", "https://www.coinglass.com"]}, msg_id=mid)
            cookies = {c["name"]: c["value"] for c in (ck.get("result") or {}).get("cookies", [])}
        finally:
            try:
                ws.close()
            except Exception:
                pass
    except Exception:
        cookies = {}
    finally:
        if tab and tab.get("id"):
            _close_tab(tab["id"])
    # Fallback: read cookies from a permanent CoinGlass Legend tab (never close permanent tabs!)
    if not cookies:
        try:
            tabs = json.loads(urllib.request.urlopen(f"{CDP_BASE}/json/list", timeout=5).read())
            perm = next(
                (t for t in tabs if t.get("type") == "page" and any(k in t.get("url", "") for k in ("txUEEkvT", "vJPv8Gt3", "IOrW8ObS"))),
                None,
            ) or next((t for t in tabs if t.get("type") == "page" and "coinglass.com" in t.get("url", "")), None)
            if perm and perm.get("webSocketDebuggerUrl"):
                ws2 = websocket.create_connection(perm["webSocketDebuggerUrl"], timeout=10)
                try:
                    ck2 = _cdp_call(ws2, "Network.getCookies", {"urls": ["https://capi.coinglass.com", "https://www.coinglass.com"]}, msg_id=1)
                    cookies = {c["name"]: c["value"] for c in (ck2.get("result") or {}).get("cookies", [])}
                finally:
                    try:
                        ws2.close()
                    except Exception:
                        pass
        except Exception:
            pass
    return {
        "User-Agent": req_hdrs.get("User-Agent", "Mozilla/5.0"),
        "Referer": "https://www.coinglass.com/",
        "Origin": "https://www.coinglass.com",
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items()),
        "language": "en",
        "cache-ts-v2": str(int(time.time() * 1000)),
        "encryption": "true",
    }


def _parse_exliq_compact(dec: Any) -> dict[str, Any] | None:
    if not isinstance(dec, dict) or not isinstance(dec.get("data"), list):
        return None
    last_px = float(dec.get("lastPrice") or 0.0)
    if last_px <= 0:
        return None
    l_all = s_all = 0.0
    l_3 = s_3 = 0.0
    l_5 = s_5 = 0.0
    bins_lo: dict[float, float] = {}
    bins_hi: dict[float, float] = {}
    ex_tot: dict[str, dict[str, float]] = {}

    for ex_obj in dec["data"]:
        ex_name = str((ex_obj.get("instrument") or {}).get("exName") or "unk")
        lm = ex_obj.get("liqMapV2") or {}
        ex_l = ex_s = 0.0
        for p_str, arr in lm.items():
            try:
                px = float(p_str)
            except Exception:
                continue
            u = sum(float(r[1]) for r in (arr or []) if isinstance(r, (list, tuple)) and len(r) >= 2)
            if u <= 0:
                continue
            dist_pct = (px - last_px) / last_px * 100.0
            if px < last_px:
                l_all += u
                ex_l += u
                if abs(dist_pct) <= 3.0:
                    l_3 += u
                if abs(dist_pct) <= 5.0:
                    l_5 += u
                bins_lo[px] = bins_lo.get(px, 0.0) + u
            elif px > last_px:
                s_all += u
                ex_s += u
                if abs(dist_pct) <= 3.0:
                    s_3 += u
                if abs(dist_pct) <= 5.0:
                    s_5 += u
                bins_hi[px] = bins_hi.get(px, 0.0) + u
        if ex_l + ex_s > 0:
            ex_tot[ex_name] = {"L_M": round(ex_l / 1e6, 3), "S_M": round(ex_s / 1e6, 3)}

    tot = l_all + s_all
    if tot <= 0:
        return None
    top_lo = max(bins_lo.items(), key=lambda kv: kv[1]) if bins_lo else (0.0, 0.0)
    top_hi = max(bins_hi.items(), key=lambda kv: kv[1]) if bins_hi else (0.0, 0.0)
    ratio = l_all / max(s_all, 1.0)
    imb = (l_all - s_all) / tot
    imb_3 = ((l_3 - s_3) / (l_3 + s_3)) if (l_3 + s_3) > 0 else 0.0
    imb_5 = ((l_5 - s_5) / (l_5 + s_5)) if (l_5 + s_5) > 0 else 0.0
    log_ls = math.log(max(l_all, 1.0) / max(s_all, 1.0))

    return {
        "px": round(last_px, 6),
        "range": [round(float(dec.get("rangeLow") or 0.0), 6), round(float(dec.get("rangeHigh") or 0.0), 6)],
        "L_below_M": round(l_all / 1e6, 3),
        "S_above_M": round(s_all / 1e6, 3),
        "tot_M": round(tot / 1e6, 3),
        "L_over_S": round(ratio, 3),
        "log_ls": round(log_ls, 4),
        "imb": round(imb, 4),
        "imb_3pct": round(imb_3, 4),
        "imb_5pct": round(imb_5, 4),
        "L_3pct_M": round(l_3 / 1e6, 3),
        "S_3pct_M": round(s_3 / 1e6, 3),
        "L_5pct_M": round(l_5 / 1e6, 3),
        "S_5pct_M": round(s_5 / 1e6, 3),
        "top_L_px": round(top_lo[0], 5),
        "top_L_M": round(top_lo[1] / 1e6, 3),
        "top_L_dist_pct": round((top_lo[0] - last_px) / last_px * 100.0, 2) if top_lo[0] > 0 else None,
        "top_S_px": round(top_hi[0], 5),
        "top_S_M": round(top_hi[1] / 1e6, 3),
        "top_S_dist_pct": round((top_hi[0] - last_px) / last_px * 100.0, 2) if top_hi[0] > 0 else None,
        "ex": ex_tot,
    }


def _parse_hl(dec: Any) -> dict[str, Any] | None:
    if not isinstance(dec, dict) or not isinstance(dec.get("list"), list):
        return None
    px = float(dec.get("price") or 0.0)
    if px <= 0:
        return None
    l_usd = s_usd = 0.0
    l_liqs: list[tuple[float, float]] = []
    s_liqs: list[tuple[float, float]] = []
    for p in dec["list"]:
        u = float(p.get("positionUsd") or 0.0)
        lp = float(p.get("liquidationPrice") or 0.0)
        if u <= 0 or lp <= 0:
            continue
        if lp < px:
            l_usd += u; l_liqs.append((lp, u))
        else:
            s_usd += u; s_liqs.append((lp, u))
    if l_usd + s_usd <= 0:
        return None
    l_liqs.sort(key=lambda x: x[1], reverse=True)
    s_liqs.sort(key=lambda x: x[1], reverse=True)
    return {
        "px": px,
        "n_whales_usd": len(l_liqs) + len(s_liqs),
        "whale_L_M": round(l_usd / 1e6, 2),
        "whale_S_M": round(s_usd / 1e6, 2),
        "L_share_pct": round(l_usd / (l_usd + s_usd) * 100.0, 1),
        "top_L_liq": [{"px": round(p, 4), "M": round(u / 1e6, 1)} for p, u in l_liqs[:3]],
        "top_S_liq": [{"px": round(p, 4), "M": round(u / 1e6, 1)} for p, u in s_liqs[:3]],
    }


def _scrape_large_orderbook_btc() -> dict[str, Any]:
    tabs = json.loads(urllib.request.urlopen(f"{CDP_BASE}/json/list", timeout=5).read())
    existing = next((t for t in tabs if t.get("type") == "page" and "large-orderbook-statistics/BTC" in t.get("url", "")), None)
    opened_temp = False
    tab = existing
    if tab is None:
        tab = _open_temp_tab("https://www.coinglass.com/large-orderbook-statistics/BTC")
        opened_temp = True
        time.sleep(5.5)
    ws = websocket.create_connection(tab["webSocketDebuggerUrl"], timeout=12)
    try:
        js = r"""(() => {
          const main = document.querySelector('main') || document.body;
          const txt = (main.innerText || '');
          const iTop = txt.indexOf('BTC large orders');
          const iCand = txt.indexOf('Candles');
          const iEx = txt.indexOf('By exchange');
          const iDet = txt.indexOf('Order details');
          return JSON.stringify({
            top: iTop >= 0 ? txt.slice(iTop, iCand > iTop ? iCand : iTop + 1200) : txt.slice(0, 1200),
            by_ex: iEx >= 0 ? txt.slice(iEx, iDet > iEx ? iDet : iEx + 1200) : '',
          });
        })()"""
        r = _cdp_call(ws, "Runtime.evaluate", {"expression": js, "returnByValue": True}, msg_id=1)
        data = json.loads(r["result"]["result"]["value"])
        top = data.get("top") or ""
        by_ex = data.get("by_ex") or ""

        def _parse_usd(tok: str) -> float:
            m = re.search(r"\$([\d.]+)\s*([BMK]?)", tok)
            if not m:
                return 0.0
            v = float(m.group(1))
            u = m.group(2)
            return v * (1e3 if u == "B" else (1.0 if u == "M" else 1e-3 if u == "K" else 1e-6))

        bid_m = ask_m = 0.0
        ex_rows: dict[str, dict[str, float]] = {}
        for m in re.finditer(r"(Binance|OKX|Bybit|Bitget|Gate|Aster|Coinbase|Kraken|Hyperliquid)\s+Perp\s+Net walls\s+[+−-]?\$(?:[\d.]+[BMK]?)\s+Bid walls\s+(\$[\d.]+[BMK]?)\s+Ask walls\s+(\$[\d.]+[BMK]?)", by_ex):
            exn, bm, am = m.group(1), _parse_usd(m.group(2)), _parse_usd(m.group(3))
            # Flag implausible single-venue drop (< $10M on Binance BTC perp) explicitly
            bid_m += bm; ask_m += am
            ex_rows[exn] = {"bid_M": round(bm, 2), "ask_M": round(am, 2)}

        binance_suspect = ex_rows.get("Binance", {}).get("bid_M", 999.0) < 50.0 or ex_rows.get("Binance", {}).get("ask_M", 999.0) < 50.0
        m_struct = re.search(r"Wall structure\s*·\s*last\s*\d+\s*\n([^\n]+)\n([^\n]+)", top)
        m_large = re.search(r"Largest wall\s*\n(\$[\d.]+[BMK]?)\s*\n([^\n]+)", top)
        m_nb = re.search(r"Nearest bid wall\s*\n([\d,.]+)\s*\n([^\n]+)", top)
        m_na = re.search(r"Nearest ask wall\s*\n([\d,.]+)\s*\n([^\n]+)", top)
        m_px = re.search(r"Last price\s*\n([\d,.]+)", top)
        return {
            "ok": True,
            "last_price": float(m_px.group(1).replace(",", "")) if m_px else None,
            "total_bid_M": round(bid_m, 2),
            "total_ask_M": round(ask_m, 2),
            "bid_pct": round(bid_m / (bid_m + ask_m) * 100.0, 1) if (bid_m + ask_m) > 0 else None,
            "binance_suspect_glitch": binance_suspect,
            "by_exchange": ex_rows,
            "largest_wall": f"{m_large.group(1)} ({m_large.group(2)})" if m_large else None,
            "nearest_bid": f"{m_nb.group(1)} ({m_nb.group(2)})" if m_nb else None,
            "nearest_ask": f"{m_na.group(1)} ({m_na.group(2)})" if m_na else None,
            "wall_structure_label": m_struct.group(1).strip() if m_struct else None,
            "wall_structure_stats": m_struct.group(2).strip() if m_struct else None,
            "source_tab": "TEMP" if opened_temp else "EXISTING_READONLY",
        }
    except Exception as exc:
        return {"ok": False, "err": str(exc)}
    finally:
        ws.close()
        if opened_temp:
            _close_tab(tab["id"])


def compute_quant_analysis(horizons: dict[str, dict[str, Any]], h_labels: list[str]) -> dict[str, Any]:
    """Compute cross-asset Z-scores, term-structure slopes, ±3%/±5% proximity skew, and narrative alignment."""
    # Pull live :3058 narrative + 4H E233 distance if available
    by_sym_3058: dict[str, Any] = {}
    try:
        st = json.loads(urllib.request.urlopen("http://127.0.0.1:3058/api/status", timeout=6).read().decode("utf-8"))
        by_sym_3058 = {a["sym"]: a for a in (st.get("assets") or [])}
    except Exception:
        pass

    z_maps: dict[str, dict[str, float]] = {}
    h_stats: dict[str, dict[str, Any]] = {}
    for hl in h_labels:
        d = horizons.get(hl) or {}
        if not d:
            continue
        syms = sorted(d.keys())
        logs = np.array([d[s]["log_ls"] for s in syms], dtype=float)
        imbs = np.array([d[s]["imb"] for s in syms], dtype=float)
        i3s = np.array([d[s]["imb_3pct"] for s in syms], dtype=float)
        i5s = np.array([d[s]["imb_5pct"] for s in syms], dtype=float)
        mu, sd = float(np.mean(logs)), max(float(np.std(logs, ddof=1)) if len(logs) > 1 else 1.0, 1e-6)
        z_maps[hl] = {s: round((d[s]["log_ls"] - mu) / sd, 2) for s in syms}
        h_stats[hl] = {
            "n": len(syms),
            "mean_imb": round(float(np.mean(imbs)), 3),
            "median_imb": round(float(np.median(imbs)), 3),
            "mean_imb_3pct": round(float(np.mean(i3s)), 3),
            "mean_imb_5pct": round(float(np.mean(i5s)), 3),
            "pct_short_stacked": round(float(np.mean(imbs < -0.10)) * 100.0, 1),
            "pct_long_crowded": round(float(np.mean(imbs > 0.10)) * 100.0, 1),
            "mean_log_ls": round(mu, 3),
            "std_log_ls": round(sd, 3),
        }

    # Term-structure table across all 48 assets
    rows: list[dict[str, Any]] = []
    short_h, long_h = h_labels[0], h_labels[-1]
    for s in ALL48:
        a3058 = by_sym_3058.get(s) or {}
        narr = str(a3058.get("narrative") or "UNKNOWN")
        de4 = float(a3058.get("d_ema233_pct") or 0.0) if a3058 else None
        per_h = {}
        imbs_seq = []
        for hl in h_labels:
            x = (horizons.get(hl) or {}).get(s)
            if x:
                per_h[hl] = {
                    "ls": x["L_over_S"],
                    "imb": x["imb"],
                    "i3": x["imb_3pct"],
                    "i5": x["imb_5pct"],
                    "z": z_maps.get(hl, {}).get(s),
                    "L_M": x["L_below_M"],
                    "S_M": x["S_above_M"],
                    "topL_d": x["top_L_dist_pct"],
                    "topS_d": x["top_S_dist_pct"],
                }
                imbs_seq.append(x["imb"])
        slope = round(per_h[long_h]["imb"] - per_h[short_h]["imb"], 3) if (short_h in per_h and long_h in per_h) else None
        mean_imb = round(float(np.mean(imbs_seq)), 3) if imbs_seq else None
        # Structural regime classification
        if len(imbs_seq) == len(h_labels) and all(v >= 0.10 for v in imbs_seq):
            ts_state = "ALL_TF_LONG_CROWDED"
        elif len(imbs_seq) == len(h_labels) and all(v <= -0.10 for v in imbs_seq):
            ts_state = "ALL_TF_SHORT_STACKED"
        elif slope is not None and slope >= 0.30:
            ts_state = "STEEPENING_LONG_OVERHANG"
        elif slope is not None and slope <= -0.30:
            ts_state = "STEEPENING_SHORT_STACK"
        else:
            ts_state = "MIXED_TERM_STRUCT"
        # Proximity asymmetry on 30D (±3% close band vs far)
        d30 = per_h.get("30D") or per_h.get(long_h) or {}
        d1 = per_h.get("1D") or per_h.get(short_h) or {}
        closer_side = None
        if d1.get("topL_d") is not None and d1.get("topS_d") is not None:
            closer_side = "LONG_CLOSER" if abs(d1["topL_d"]) < abs(d1["topS_d"]) else "SHORT_CLOSER"
        rows.append({
            "sym": s,
            "narr": narr,
            "dE233_pct": round(de4, 2) if de4 is not None else None,
            "mean_imb": mean_imb,
            "slope_30_1": slope,
            "ts_state": ts_state,
            "closer_1d": closer_side,
            "z_30d": d30.get("z"),
            "z_1d": d1.get("z"),
            "horizons": per_h,
        })

    # Compute cross-sectional Spearman correlation between 30D imb and 4H EMA233 distance
    corr_e233 = None
    pairs = [(r["dE233_pct"], r["horizons"]["30D"]["imb"]) for r in rows if r["dE233_pct"] is not None and "30D" in r["horizons"]]
    if len(pairs) >= 10:
        from scipy.stats import spearmanr
        xs, ys = zip(*pairs)
        rc, pv = spearmanr(xs, ys)
        corr_e233 = {"n": len(pairs), "spearman_r": round(float(rc), 3), "p_value": round(float(pv), 5)}

    return {
        "horizon_stats": h_stats,
        "spearman_dE233_vs_30D_imb": corr_e233,
        "assets": rows,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Multi-horizon 48-asset CoinGlass operator positioning collector")
    ap.add_argument("--with-90d", action="store_true", help="Also sweep 90D (~1.7m extra)")
    ap.add_argument("--sleep", type=float, default=2.15, help="Per-request sleep seconds (CoinGlass ~30 req/min limit)")
    args = ap.parse_args()

    h_spec = list(DEFAULT_HORIZONS) + ([("90D", "90d")] if args.with_90d else [])
    h_labels = [lbl for lbl, _ in h_spec]

    hdrs = _get_cg_session_headers()
    sess = requests.Session()
    sess.headers.update(hdrs)

    def _fetch_exliq(sym: str, itv: str) -> dict[str, Any] | None:
        u = f"https://capi.coinglass.com/api/index/2/exLiqMap?merge=true&symbol={sym}&interval={itv}&limit=1500"
        for attempt in range(3):
            ts_ms = str(int(time.time() * 1000))
            try:
                rr = sess.get(u, headers={"cache-ts-v2": ts_ms}, timeout=12)
                dec = decrypt_response({k.lower(): v for k, v in rr.headers.items()}, rr.text, ts_ms, u)
                parsed = _parse_exliq_compact(dec)
                if parsed:
                    return parsed
                if isinstance(dec, dict) and str(dec.get("code")) not in ("40000", "429", "None"):
                    return None
            except Exception:
                pass
            if attempt < 2:
                time.sleep(15.0 * (attempt + 1))
        return None

    horizons: dict[str, dict[str, Any]] = {}
    fails: dict[str, list[str]] = {}
    total_calls = len(h_spec) * len(ALL48)
    print(f"Sweeping {len(ALL48)} assets x {h_labels} = {total_calls} calls @ {args.sleep:.2f}s (~{total_calls*args.sleep/60:.1f}m)...", flush=True)

    for lbl, itv in h_spec:
        h_map: dict[str, Any] = {}
        h_fail: list[str] = []
        for sym in ALL48:
            parsed = _fetch_exliq(sym, itv)
            if parsed:
                h_map[sym] = parsed
            else:
                h_fail.append(sym)
            time.sleep(args.sleep)
        horizons[lbl] = h_map
        fails[lbl] = h_fail
        print(f"  {lbl:3s} complete: {len(h_map)}/{len(ALL48)} OK (fail={h_fail})", flush=True)

    hl_whales: dict[str, Any] = {}
    for sym in ("BTC", "ETH"):
        ts_ms = str(int(time.time() * 1000))
        u = f"https://capi.coinglass.com/api/hyperliquid/topPosition/liqMap?symbol={sym}"
        try:
            rr = sess.get(u, headers={"cache-ts-v2": ts_ms}, timeout=12)
            dec = decrypt_response({k.lower(): v for k, v in rr.headers.items()}, rr.text, ts_ms, u)
            parsed = _parse_hl(dec)
            if parsed:
                hl_whales[sym] = parsed
        except Exception:
            pass
        time.sleep(0.5)

    ob_btc = _scrape_large_orderbook_btc()
    quant = compute_quant_analysis(horizons, h_labels)

    now_ts = int(time.time())
    now_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # Append compact time-series rows (no raw bins — ~150 bytes/row)
    with TS_PATH.open("a", encoding="utf-8") as fh:
        for hl in h_labels:
            for sym, d in sorted((horizons.get(hl) or {}).items()):
                rec = {
                    "ts": now_ts,
                    "sym": sym,
                    "h": hl,
                    "px": d["px"],
                    "L_M": d["L_below_M"],
                    "S_M": d["S_above_M"],
                    "ls": d["L_over_S"],
                    "imb": d["imb"],
                    "i3": d["imb_3pct"],
                    "i5": d["imb_5pct"],
                    "topL_d": d["top_L_dist_pct"],
                    "topS_d": d["top_S_dist_pct"],
                }
                fh.write(json.dumps(rec, separators=(",", ":")) + "\n")

    out = {
        "generated_at_utc": now_iso,
        "horizons_collected": h_labels,
        "unsupported_horizons": list(UNSUPPORTED_HORIZONS),
        "coverage": {lbl: f"{len(horizons[lbl])}/{len(ALL48)}" for lbl in h_labels},
        "fails": fails,
        "quant_analysis": quant,
        "ex_liq_map": horizons,
        "hyperliquid_whales": hl_whales,
        "large_orderbook_btc": ob_btc,
    }
    tmp = OUT_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, indent=2), encoding="utf-8")
    tmp.replace(OUT_PATH)

    print(f"DONE @ {now_iso} | coverage={out['coverage']} | fails={fails}")
    print("HORIZON STATS:", json.dumps(quant["horizon_stats"], indent=2))
    print("SPEARMAN(dE233% vs 30D imb):", quant["spearman_dE233_vs_30D_imb"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
