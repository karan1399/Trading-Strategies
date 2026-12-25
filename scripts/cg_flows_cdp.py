#!/usr/bin/env python3
"""Read-only Debug Chrome CDP extractor for CoinGlass Futures & Spot Netflow tables.

Maintains at most ONE persistent tab each for:
  - Futures Netflow: https://www.coinglass.com/inflow-outflow
  - Spot Netflow   : https://www.coinglass.com/spot-inflow-outflow

Never opens duplicate tabs and NEVER closes Legend tabs (txUEEkvT, vJPv8Gt3,
IOrW8ObS, HZngHpOo) or localhost:3058. Fails closed if Cloudflare/CAPTCHA or
paywall appears; degrades gracefully if Debug Chrome (:9222) is offline.
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import websocket

REPO_ROOT = Path(__file__).resolve().parents[1]
OUT_PATH = REPO_ROOT / "historical_data" / "coinglass_macro" / "live_flows_cdp.json"
CDP_BASE = "http://127.0.0.1:9222"

FLOW_PAGES: dict[str, tuple[str, str]] = {
    "futures": ("coinglass.com/inflow-outflow", "https://www.coinglass.com/inflow-outflow"),
    "spot": ("coinglass.com/spot-inflow-outflow", "https://www.coinglass.com/spot-inflow-outflow"),
}

STABLECOINS: frozenset[str] = frozenset({
    "USDC", "USDT", "FDUSD", "TUSD", "DAI", "USDE", "BUSD", "PYUSD", "USDD", "FRAX", "CRVUSD",
})

_USD_RE = re.compile(r"([+-−]?)\s*\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*([KMBT]?)", re.I)
_MULT = {"": 1.0, "K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}


def parse_usd_flow(raw: str | None) -> float | None:
    """Parse '+$245.77M', '-$37.08M', '+$0', '−$1.2B' into exact signed USD float."""
    if not raw:
        return None
    s = str(raw).strip().replace("\u2212", "-")
    if s in ("-", "--", "N/A", ""):
        return None
    m = _USD_RE.search(s)
    if not m:
        return None
    sgn_s, num_s, suf = m.groups()
    try:
        val = float(num_s.replace(",", "")) * _MULT[suf.upper()]
    except Exception:
        return None
    return -val if sgn_s == "-" else val


def _list_tabs(cdp_base: str = CDP_BASE) -> list[dict[str, Any]]:
    return json.loads(urllib.request.urlopen(f"{cdp_base}/json/list", timeout=5).read().decode("utf-8"))


def _open_tab(url: str, cdp_base: str = CDP_BASE) -> dict[str, Any]:
    req = urllib.request.Request(
        f"{cdp_base}/json/new?{urllib.parse.quote(url, safe=':/?=&#')}",
        method="PUT",
    )
    return json.loads(urllib.request.urlopen(req, timeout=8).read().decode("utf-8"))


def _eval_tab(tab: dict[str, Any], expr: str, *, cdp_base: str = CDP_BASE) -> Any:
    tabs = _list_tabs(cdp_base)
    cur = next((t for t in tabs if t.get("id") == tab.get("id")), tab)
    ws = websocket.create_connection(cur["webSocketDebuggerUrl"], timeout=10)
    try:
        ws.send(json.dumps({
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {"expression": expr, "returnByValue": True},
        }))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == 1:
                return msg.get("result", {}).get("result", {}).get("value")
    finally:
        ws.close()


def summarize_flow_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize parsed CoinGlass flow rows across 15m/1h/4h/12h/24h excluding stablecoins."""
    non_st = [r for r in rows if r.get("symbol") not in STABLECOINS]
    by_sym = {r["symbol"]: r for r in rows}

    def _agg(sub: list[dict[str, Any]], col: str) -> float:
        return round(sum(float(r[col]) for r in sub if r.get(col) is not None), 2)

    tfs = ("15m", "1h", "4h", "12h", "24h")
    top20 = {tf: _agg(non_st, tf) for tf in tfs}
    ex_btc = {tf: _agg([r for r in non_st if r["symbol"] != "BTC"], tf) for tf in tfs}
    pos_cnt = {tf: sum(1 for r in non_st if (r.get(tf) or 0.0) > 0.0) for tf in tfs}
    neg_cnt = {tf: sum(1 for r in non_st if (r.get(tf) or 0.0) < 0.0) for tf in tfs}
    all3_pos_syms = [
        r["symbol"] for r in non_st
        if all((r.get(tf) or 0.0) > 0.0 for tf in ("4h", "12h", "24h"))
    ]

    majors: dict[str, dict[str, Any]] = {}
    for sym in ("BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "TAO", "XAU"):
        r = by_sym.get(sym)
        if not r:
            continue
        majors[sym] = {
            **{tf: r.get(tf) for tf in tfs},
            "all3_pos": all((r.get(tf) or 0.0) > 0.0 for tf in ("4h", "12h", "24h")),
            "all3_neg": all((r.get(tf) or 0.0) < 0.0 for tf in ("4h", "12h", "24h")),
        }

    btc = majors.get("BTC") or {}
    btc_all3_pos = bool(btc.get("all3_pos", False))
    top20_all3_pos = all(top20.get(tf, 0.0) > 0.0 for tf in ("4h", "12h", "24h"))
    top20_all3_neg = all(top20.get(tf, 0.0) < 0.0 for tf in ("4h", "12h", "24h"))
    short_turn_neg = ((top20.get("15m") or 0.0) < 0.0) and ((top20.get("1h") or 0.0) < 0.0)

    return {
        "n_rows": len(rows),
        "n_non_stable": len(non_st),
        "top20_usd": top20,
        "ex_btc_usd": ex_btc,
        "pos_cnt": pos_cnt,
        "neg_cnt": neg_cnt,
        "all3_pos_cnt": len(all3_pos_syms),
        "all3_pos_syms": all3_pos_syms,
        "btc_all3_pos": btc_all3_pos,
        "top20_all3_pos": top20_all3_pos,
        "top20_all3_neg": top20_all3_neg,
        "short_turn_neg": short_turn_neg,
        "majors": majors,
    }


def _scrape_single_flow_tab(kind: str, *, cdp_base: str = CDP_BASE, open_if_missing: bool = True) -> dict[str, Any]:
    substr, url = FLOW_PAGES[kind]
    try:
        tabs = _list_tabs(cdp_base)
    except Exception as exc:
        return {"status": f"ERR_CDP:{type(exc).__name__}", "summary": {}, "rows": []}

    tab = next((t for t in tabs if t.get("type") == "page" and substr in str(t.get("url") or "")), None)
    opened = False
    if tab is None:
        if not open_if_missing:
            return {"status": "TAB_NOT_OPEN", "summary": {}, "rows": []}
        try:
            tab = _open_tab(url, cdp_base=cdp_base)
            opened = True
            time.sleep(5.8)
        except Exception as exc:
            return {"status": f"ERR_OPEN:{type(exc).__name__}", "summary": {}, "rows": []}

    js = """(() => {
      const title = document.title || '';
      const curUrl = location.href || '';
      const bodyTxt = (document.body?.innerText || '').slice(0, 600);
      const ths = [...document.querySelectorAll('table thead th')].map(x => (x.innerText||'').replace(/\\s+/g,' ').trim());
      const rows = [...document.querySelectorAll('table tbody tr')].slice(0, 30).map(tr =>
        [...tr.querySelectorAll('td')].map(td => (td.innerText||'').replace(/\\s+/g,' ').trim())
      ).filter(r => r.length >= 10 && r.some(Boolean));
      const banner = (document.body?.innerText || '').match(/24h\\s+Volume[\\s\\S]{0,220}/i)?.[0]?.replace(/\\n+/g, ' | ') || '';
      return { title, curUrl, bodyTxt, ths, rows, banner };
    })()"""
    try:
        raw = _eval_tab(tab, js, cdp_base=cdp_base) or {}
    except Exception as exc:
        return {"status": f"ERR_EVAL:{type(exc).__name__}", "summary": {}, "rows": []}

    blob = (str(raw.get("title") or "") + " " + str(raw.get("bodyTxt") or "")).lower()
    if any(k in blob for k in ("just a moment", "verify you are human", "attention required")):
        return {"status": "BLOCKED_CHALLENGE", "summary": {}, "rows": []}
    if any(k in blob for k in ("upgrade to pro", "subscribe to unlock", "sign in to view")) and not raw.get("rows"):
        return {"status": "PRO_OR_LOGIN_GATED", "summary": {}, "rows": []}

    ths = [str(x).lower() for x in (raw.get("ths") or [])]
    col_map: dict[str, int] = {}
    aliases = {
        "symbol": ("symbol", "coin", "asset"),
        "5m": ("5 minute", "5m"),
        "15m": ("15 minute", "15m"),
        "30m": ("30 minute", "30m"),
        "1h": ("1 hour", "1h"),
        "4h": ("4 hour", "4h"),
        "12h": ("12 hour", "12h"),
        "24h": ("24 hour", "24h"),
        "1w": ("1 week", "7d"),
        "mcap": ("market cap",),
    }
    for idx, h in enumerate(ths):
        for k, pats in aliases.items():
            if k not in col_map and any(p == h or p in h for p in pats):
                col_map[k] = idx

    parsed_rows: list[dict[str, Any]] = []
    for tr in (raw.get("rows") or []):
        sym_idx = col_map.get("symbol", 1)
        if sym_idx >= len(tr):
            continue
        sym = re.sub(r"[^A-Z0-9]", "", str(tr[sym_idx] or "").upper())
        if not sym:
            continue
        rec: dict[str, Any] = {"symbol": sym}
        for k in ("5m", "15m", "30m", "1h", "4h", "12h", "24h", "1w", "mcap"):
            ci = col_map.get(k)
            rec[k] = parse_usd_flow(tr[ci]) if (ci is not None and ci < len(tr)) else None
        if any(rec.get(k) is not None for k in ("4h", "12h", "24h")):
            parsed_rows.append(rec)

    if not parsed_rows:
        return {"status": "EMPTY_ROWS", "opened_tab": opened, "banner": raw.get("banner", ""), "summary": {}, "rows": []}

    return {
        "status": "OK",
        "opened_tab": opened,
        "url": raw.get("url", raw.get("curUrl", "")),
        "banner": raw.get("banner", ""),
        "summary": summarize_flow_rows(parsed_rows),
        "rows": parsed_rows[:25],
    }


def read_coinglass_flows_cdp(
    *,
    cdp_base: str = CDP_BASE,
    open_if_missing: bool = True,
    save_path: Path | None = OUT_PATH,
) -> dict[str, Any]:
    """Read both Futures (/inflow-outflow) & Spot (/spot-inflow-outflow) netflows via permanent Chrome tabs."""
    now_iso = datetime.now(timezone.utc).isoformat()
    out: dict[str, Any] = {
        "updated_utc": now_iso,
        "futures": _scrape_single_flow_tab("futures", cdp_base=cdp_base, open_if_missing=open_if_missing),
        "spot": _scrape_single_flow_tab("spot", cdp_base=cdp_base, open_if_missing=open_if_missing),
    }
    if save_path is not None:
        save_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = save_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(out, indent=2), encoding="utf-8")
        tmp.replace(save_path)
    return out


if __name__ == "__main__":
    res = read_coinglass_flows_cdp(open_if_missing=True)
    for k in ("futures", "spot"):
        blk = res[k]
        sm = blk.get("summary") or {}
        print(f"{k.upper():7s}: status={blk.get('status')} rows={sm.get('n_rows')} top20={sm.get('top20_usd')} btc_all3+={sm.get('btc_all3_pos')} all3+_cnt={sm.get('all3_pos_cnt')}")
