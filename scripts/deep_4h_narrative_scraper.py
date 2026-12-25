#!/usr/bin/env python3
"""Canonical Lean 4H Macro, ForexFactory & Dual-Flow Narrative Scraper (Debug Chrome CDP :9222).

V4 Architecture (Bulletproof Flow + Liq + ForexFactory):
  - REMOVED X scraping and 12 noisy CoinGlass Pro/ETF/Options/CFTC/Onchain tabs.
  - KEEPS ONLY ForexFactory (`news` + articles + `calendar` HIGH/MED + `market`) as
    temporary CDP tabs (guaranteed closed in `finally`).
  - READS NON-DESTRUCTIVELY from the 2 persistent Debug Chrome tabs:
      1. https://www.coinglass.com/inflow-outflow (Futures Netflow)
      2. https://www.coinglass.com/spot-inflow-outflow (Spot Netflow)
  - KEEPS auth-free REST Deribit Options (DVOL/P/C/MaxPain/<=24h alerts) + Binance Positioning.
  - GUARANTEES closing every temporary FF tab in `finally` (never touches
    localhost:3058, txUEEkvT, vJPv8Gt3, IOrW8ObS, HZngHpOo, inflow-outflow, spot-inflow-outflow).
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import websocket

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
OUT_DIR = REPO_ROOT / "historical_data" / "coinglass_macro"
DIGEST_PATH = OUT_DIR / "deep_4h_digest.json"
CHECKLIST_PATH = OUT_DIR / "checklist_4h.json"
CDP_BASE = "http://127.0.0.1:9222"
KEEP_SUBSTRS = (
    "localhost:3058",
    "coinglass.com/legend/txUEEkvT",
    "coinglass.com/legend/vJPv8Gt3",
    "coinglass.com/legend/IOrW8ObS",
    "coinglass.com/legend/HZngHpOo",
    "coinglass.com/inflow-outflow",
    "coinglass.com/spot-inflow-outflow",
)

ALL32 = [
    "BTC", "AAVE", "APT", "XRP", "ETC", "XLM", "XAU", "AVAX",
    "ADA", "OP", "FIL", "HBAR", "ETH", "XAG", "BNB", "DOGE",
    "SUI", "SOL", "TAO", "BCH", "DOT", "SEI", "UNI", "LINK",
    "TIA", "INJ", "NEAR", "LTC", "LDO", "TRX", "ARB", "ZEC",
    "CL", "BZ", "NVDA", "TQQQ",
    "ONDO", "STRK", "HYPE", "GTC", "GOOGL", "INTC", "SPCX", "MSTR",
    "RIVER", "BEAT", "PAXG", "QQQ",
]

X_SEARCHES = [
    ("btc_etf_liq", '(BTC OR Bitcoin) (ETF OR outflow OR inflow OR liquidation)'),
    ("fed_rates_dxy", '(Fed OR FOMC OR "Core PCE" OR Powell OR DXY OR "10Y") (market OR yield OR crypto OR BTC)'),
    ("geopol_oil_gold", '(Iran OR tariffs OR oil OR gold OR silver) (markets OR war OR crash OR rally OR crude)'),
    ("alts_flow", '(ETH OR SOL OR XRP OR LTC OR TAO OR SUI) (liquidation OR longs OR shorts OR funding)'),
    ("macro_equities", '(SPX OR SPY OR QQQ OR Nasdaq OR VIX) (selloff OR rally OR risk OR rotation OR yield)'),
    ("whale_onchain", '(BlackRock OR Saylor OR Strategy OR whale OR Bitfinex) (BTC OR ETH OR sold OR bought OR outflow)'),
]

X_CURATED_HANDLES = ("DeItaone", "KobeissiLetter", "coinglass_com")

CG_ETF_PAGES = [
    ("CG_etf", "https://www.coinglass.com/etf"),
    ("CG_etf_btc", "https://www.coinglass.com/etf/bitcoin"),
    ("CG_etf_eth", "https://www.coinglass.com/etf/ethereum"),
    ("CG_etf_sol", "https://www.coinglass.com/etf/solana"),
    ("CG_etf_xrp", "https://www.coinglass.com/etf/xrp"),
    ("CG_spot", "https://www.coinglass.com/spot-inflow-outflow"),
    ("CG_calendar", "https://www.coinglass.com/calendar"),
    ("CG_cftc", "https://www.coinglass.com/pro/cme/cftc"),
    ("CG_options", "https://www.coinglass.com/options"),
    ("CG_opt_netprem", "https://www.coinglass.com/pro/options/net-premium-strike-heatmap"),
    ("CG_opt_maxpain", "https://www.coinglass.com/pro/options/max-pain"),
    ("CG_onchain", "https://www.coinglass.com/pro/onchain"),
]

BEAR_KW = re.compile(r"\b(outflow|sold|sell[- ]?off|dump|crash|bearish|plunge|drop|fear|war|conflict|escalat|tariff|hawkish|liquidation|longs? wiped|resistance|reject|recession|stress|drawdown)\b", re.I)
BULL_KW = re.compile(r"\b(inflow|buy(?:ing|s)?|bullish|breakout|rally|surge|pump|accumulat|dovish|rate cut|support|ath|all[- ]time high|ceasefire|peace|easing|stimulus)\b", re.I)
RISK_KW = re.compile(r"\b(iran|war|missile|tariff|fomc|pce|cpi|nfp|boj|ueda|powell|shutdown|default|treasury auction|recession|doj|sanction|oil|crude)\b", re.I)
SPAM_RE = re.compile(r"(pump fun|turned \$\d+|airdrop|giveaway|dm me|whatsapp|telegram link|join my discord|free signals|copy my trades|referral|promo code|100x gem|seed phrase|\blearn\s+@unusual_whales\b|one api|full transcripts\.\s*\$0|trading strategy:\s*complete guide|complete guide\s+from\s+trading|performance report\.)", re.I)

# Tickers that collide with common English words require explicit $TICKER/#TICKER or unambiguous full name.
AMBIGUOUS_TICKERS = {"DOT", "NEAR", "OP", "LINK", "CL", "BZ", "BEAT", "RIVER"}

EXTRA_ALIASES: dict[str, str] = {
    "BTC": r"|\bbitcoin\b",
    "ETH": r"|\bethereum\b",
    "SOL": r"|\bsolana\b",
    "XRP": r"|\bripple\b",
    "XAU": r"|\bgold\b|\bxaut\b",
    "XAG": r"|\bsilver\b",
    "LTC": r"|\blitecoin\b",
    "ADA": r"|\bcardano\b",
    "LINK": r"|\bchainlink\b",
    "DOGE": r"|\bdogecoin\b",
    "DOT": r"|\bpolkadot\b",
    "NEAR": r"|\bnear protocol\b",
    "OP": r"|\boptimism\b",
    "CL": r"|\bwti\b|\bcrude oil\b|\buso\b",
    "BZ": r"|\bbrent\b|\buko\b",
    "NVDA": r"|\bnvidia\b",
    "TQQQ": r"|\bnasdaq\b|\bndx\b|\bqqq\b",
    "GOOGL": r"|\bgoogle\b|\balphabet\b",
    "INTC": r"|\bintel\b",
    "MSTR": r"|\bstrategy\b|\bmicrostrategy\b",
    "PAXG": r"|\bpax gold\b|\bpaxg\b",
    "HYPE": r"|\bhyperliquid\b",
}

ASSET_ALIASES: dict[str, re.Pattern[str]] = {
    s: re.compile(
        (rf"(?:[\$#]{s}\b" if s in AMBIGUOUS_TICKERS else rf"(?:[\$#]{s}\b|\b{s}\b")
        + EXTRA_ALIASES.get(s, "")
        + r")",
        re.I,
    )
    for s in ALL32
}

_REL_AGE_RE = re.compile(r"^\s*(\d+)\s*([smhd])\s*$", re.I)
_EXPLICIT_YEAR_RE = re.compile(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},\s*(\d{4})\b", re.I)


def _is_fresh_x_post(item: dict[str, str], *, max_age_h: float = 72.0, now_utc: datetime | None = None) -> bool:
    """Drop pinned tweets, explicit past-year tweets, and posts older than max_age_h."""
    now = now_utc or datetime.now(timezone.utc)
    txt = str(item.get("text") or "").lstrip()
    if txt.lower().startswith("pinned |") or txt.lower().startswith("pinned "):
        return False
    dt_raw = str(item.get("dt") or "").strip()
    if dt_raw:
        # 1. ISO-8601 datetime attribute from <time datetime="...">
        if "T" in dt_raw and ("Z" in dt_raw or "+" in dt_raw):
            try:
                parsed = datetime.fromisoformat(dt_raw.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                age_h = (now - parsed.astimezone(timezone.utc)).total_seconds() / 3600.0
                if age_h > max_age_h:
                    return False
                return True
            except Exception:
                pass
        # 2. Relative timestamp ("15h", "2d", "30m")
        m_rel = _REL_AGE_RE.match(dt_raw)
        if m_rel:
            qty = float(m_rel.group(1))
            unit = m_rel.group(2).lower()
            mult = {"s": 1 / 3600, "m": 1 / 60, "h": 1.0, "d": 24.0}[unit]
            return (qty * mult) <= max_age_h
    # 3. Check explicit year inside dt_raw or tweet header text (e.g., "Feb 19, 2025")
    for blob in (dt_raw, txt[:140]):
        my = _EXPLICIT_YEAR_RE.search(blob)
        if my:
            try:
                yr = int(my.group(1))
                if yr < now.year:
                    return False
            except Exception:
                pass
    return True


def _http_get_json(url: str, timeout: int = 12) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8"))


def _parse_deribit_expiry_utc(exp_code: str) -> datetime | None:
    """Parse Deribit expiry code like '25DEC26' -> 08:00 UTC datetime."""
    try:
        d = datetime.strptime(exp_code.upper(), "%d%b%y").replace(hour=8, minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
        return d
    except Exception:
        return None


def fetch_deribit_options_snapshot(now_utc: datetime | None = None) -> tuple[str, dict[str, Any]]:
    """Fetch live BTC & ETH Deribit options OI, P/C ratio, exact Max Pain, and <=24h expiry alerts."""
    now = now_utc or datetime.now(timezone.utc)
    out: dict[str, Any] = {"updated_utc": now.isoformat(), "currencies": {}, "expiry_alerts": []}
    ok_ccy = 0
    for ccy in ("BTC", "ETH"):
        try:
            idx = float(_http_get_json(f"https://www.deribit.com/api/v2/public/get_index_price?index_name={ccy.lower()}_usd")["result"]["index_price"])
            rows = _http_get_json(f"https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency={ccy}&kind=option")["result"]
            tot_c = 0.0
            tot_p = 0.0
            exps: dict[str, dict[str, Any]] = defaultdict(lambda: {"C": 0.0, "P": 0.0, "strikes": defaultdict(lambda: {"C": 0.0, "P": 0.0})})
            for x in rows:
                parts = str(x.get("instrument_name") or "").split("-")
                if len(parts) != 4:
                    continue
                _, exp, stk_s, cp = parts
                oi = float(x.get("open_interest") or 0.0)
                if oi <= 0 or cp not in ("C", "P"):
                    continue
                stk = float(stk_s)
                exps[exp][cp] += oi
                exps[exp]["strikes"][stk][cp] += oi
                if cp == "C":
                    tot_c += oi
                else:
                    tot_p += oi
            tot_oi = max(1e-9, tot_c + tot_p)
            top = sorted(exps.items(), key=lambda kv: kv[1]["C"] + kv[1]["P"], reverse=True)[:3]
            exp_list = []
            for exp, ed in top:
                strikes = sorted(ed["strikes"].keys())
                best_k, best_pain = None, None
                for t in strikes:
                    pain = sum(max(0.0, t - k) * ed["strikes"][k]["C"] + max(0.0, k - t) * ed["strikes"][k]["P"] for k in strikes)
                    if best_pain is None or pain < best_pain:
                        best_pain, best_k = pain, t
                oi_sum = ed["C"] + ed["P"]
                notional_b = round(oi_sum * idx / 1e9, 2)
                share_pct = round(100.0 * oi_sum / tot_oi, 1)
                pc = round(ed["P"] / max(1e-9, ed["C"]), 2)
                dist_pct = round(((best_k - idx) / idx) * 100.0, 2) if (best_k and idx > 0) else 0.0
                exp_dt = _parse_deribit_expiry_utc(exp)
                hrs_to = round((exp_dt - now).total_seconds() / 3600.0, 2) if exp_dt else None
                rec = {
                    "exp": exp,
                    "call_oi": round(ed["C"], 1),
                    "put_oi": round(ed["P"], 1),
                    "notional_b": notional_b,
                    "oi_share_pct": share_pct,
                    "pc_ratio": pc,
                    "max_pain": best_k,
                    "max_pain_dist_pct": dist_pct,
                    "hours_to_expiry": hrs_to,
                }
                exp_list.append(rec)
                if hrs_to is not None and -0.5 <= hrs_to <= 24.0 and (notional_b >= 1.0 or share_pct >= 25.0):
                    out["expiry_alerts"].append({
                        "ccy": ccy,
                        "exp": exp,
                        "exp_utc": exp_dt.isoformat() if exp_dt else None,
                        "hours_to_expiry": hrs_to,
                        "notional_b": notional_b,
                        "oi_share_pct": share_pct,
                        "pc_ratio": pc,
                        "max_pain": best_k,
                        "spot": round(idx, 2),
                    })
            out["currencies"][ccy] = {
                "spot": round(idx, 2),
                "total_call_oi": round(tot_c, 1),
                "total_put_oi": round(tot_p, 1),
                "total_pc": round(tot_p / max(1e-9, tot_c), 3),
                "top_expiries": exp_list,
            }
            ok_ccy += 1
        except Exception as e:
            out["currencies"][ccy] = {"err": str(e)[:120]}
    return ("OK" if ok_ccy == 2 else ("PARTIAL" if ok_ccy == 1 else "ERR")), out


def fetch_binance_positioning_snapshot(syms: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "XAUUSDT", "XAGUSDT", "CLUSDT")) -> tuple[str, dict[str, Any]]:
    """Fetch live Binance Futures mark/basis/funding/OI/L-S/taker/24h/7d returns."""
    out: dict[str, Any] = {"updated_utc": datetime.now(timezone.utc).isoformat(), "assets": {}}
    ok_n = 0
    for sym in syms:
        try:
            pr = _http_get_json(f"https://fapi.binance.com/fapi/v1/premiumIndex?symbol={sym}")
            oih = _http_get_json(f"https://fapi.binance.com/futures/data/openInterestHist?symbol={sym}&period=1h&limit=25")
            gls = _http_get_json(f"https://fapi.binance.com/futures/data/globalLongShortAccountRatio?symbol={sym}&period=1h&limit=2")
            tls = _http_get_json(f"https://fapi.binance.com/futures/data/topLongShortPositionRatio?symbol={sym}&period=1h&limit=2")
            tkr = _http_get_json(f"https://fapi.binance.com/futures/data/takerlongshortRatio?symbol={sym}&period=1h&limit=4")
            kl = _http_get_json(f"https://fapi.binance.com/fapi/v1/klines?symbol={sym}&interval=4h&limit=43")
            mark = float(pr["markPrice"])
            idxp = float(pr["indexPrice"])
            basis_bp = round((mark - idxp) / idxp * 10000.0, 2) if idxp > 0 else 0.0
            fund_bp = round(float(pr["lastFundingRate"]) * 10000.0, 2)
            oi_4h = round(((float(oih[-1]["sumOpenInterest"]) / float(oih[-5]["sumOpenInterest"])) - 1) * 100.0, 2) if len(oih) >= 5 else 0.0
            oi_24h = round(((float(oih[-1]["sumOpenInterest"]) / float(oih[0]["sumOpenInterest"])) - 1) * 100.0, 2) if len(oih) >= 2 else 0.0
            c_now = float(kl[-1][4]) if kl else mark
            c_24h = float(kl[-7][4]) if len(kl) >= 7 else c_now
            c_7d = float(kl[0][4]) if kl else c_now
            base = sym.replace("USDT", "")
            out["assets"][base] = {
                "mark": round(mark, 4),
                "basis_bp": basis_bp,
                "fund_bp": fund_bp,
                "oi_4h_pct": oi_4h,
                "oi_24h_pct": oi_24h,
                "global_ls": round(float(gls[-1]["longShortRatio"]), 2) if gls else None,
                "top_ls": round(float(tls[-1]["longShortRatio"]), 2) if tls else None,
                "taker_4h": round(sum(float(x["buySellRatio"]) for x in tkr) / max(1, len(tkr)), 2) if tkr else None,
                "ret_24h_pct": round((c_now / c_24h - 1) * 100.0, 2) if c_24h > 0 else 0.0,
                "ret_7d_pct": round((c_now / c_7d - 1) * 100.0, 2) if c_7d > 0 else 0.0,
            }
            ok_n += 1
        except Exception as e:
            out["assets"][sym.replace("USDT", "")] = {"err": str(e)[:120]}
    return ("OK" if ok_n >= len(syms) - 1 else ("PARTIAL" if ok_n > 0 else "ERR")), out


def _get_tabs() -> list[dict[str, Any]]:
    return json.loads(urllib.request.urlopen(f"{CDP_BASE}/json/list", timeout=5).read())


def _open_tab(url: str) -> dict[str, Any]:
    req = urllib.request.Request(
        f"{CDP_BASE}/json/new?{urllib.parse.quote(url, safe=':/?=&#')}",
        method="PUT",
    )
    return json.loads(urllib.request.urlopen(req, timeout=8).read())


def _close_tab(tid: str) -> None:
    try:
        urllib.request.urlopen(f"{CDP_BASE}/json/close/{tid}", timeout=4).read()
    except Exception:
        pass


def _ws_for(tab: dict[str, Any]) -> websocket.WebSocket:
    t_cur = next((x for x in _get_tabs() if x.get("id") == tab["id"]), tab)
    return websocket.create_connection(t_cur["webSocketDebuggerUrl"], timeout=12)


def _eval(ws: websocket.WebSocket, expr: str, mid: list[int]) -> Any:
    mid[0] += 1
    i = mid[0]
    ws.send(json.dumps({"id": i, "method": "Runtime.evaluate", "params": {"expression": expr, "returnByValue": True}}))
    while True:
        r = json.loads(ws.recv())
        if r.get("id") == i:
            return r.get("result", {}).get("result", {}).get("value")


def _gate_status(title: str, url: str, body: str) -> str:
    blob = (title + " " + body).lower()
    if any(m in blob for m in ("just a moment", "verify you are human", "attention required")):
        return "BLOCKED_CHALLENGE"
    if "i/flow/login" in url.lower():
        return "LOGIN_REQUIRED"
    return "OK"


def _scroll_and_collect_x(ws: websocket.WebSocket, mid: list[int], scrolls: int, pause: float = 1.3) -> tuple[str, list[dict[str, str]]]:
    meta = _eval(ws, "({title:document.title,url:location.href,body:(document.body?.innerText||'').slice(0,500)})", mid) or {}
    gate = _gate_status(meta.get("title", ""), meta.get("url", ""), meta.get("body", ""))
    if gate != "OK":
        return gate, []
    seen: dict[str, dict[str, str]] = {}
    for _ in range(scrolls):
        batch = _eval(ws, """(() => {
          return [...document.querySelectorAll('article')].map(a => {
            const raw = (a.innerText || '').trim();
            if (!raw || raw.length < 28) return null;
            if (/\\nAd\\n|^Ad\\n|\\bPromoted\\b/i.test(raw)) return null;
            const timeEl = a.querySelector('time');
            const dt = timeEl ? (timeEl.getAttribute('datetime') || timeEl.innerText) : '';
            const link = timeEl?.parentElement?.getAttribute('href') || '';
            const lines = raw.split('\\n').map(s=>s.trim()).filter(Boolean);
            const author = lines.slice(0, 2).join(' ');
            return { key: link || raw.slice(0, 80), author: author.slice(0, 60), dt, url: link ? 'https://x.com' + link : '', text: raw.replace(/\\n+/g, ' | ').slice(0, 420) };
          }).filter(Boolean);
        })()""", mid) or []
        for item in batch:
            k = item.get("key") or ""
            txt = item.get("text") or ""
            if k and k not in seen and not SPAM_RE.search(txt) and _is_fresh_x_post(item):
                seen[k] = {x: item[x] for x in ("author", "dt", "url", "text")}
        _eval(ws, "window.scrollBy(0, 1450); true;", mid)
        time.sleep(pause)
    return "OK", list(seen.values())


def _read_single_article(url: str, wait_s: float = 3.2) -> dict[str, str]:
    tab = None
    try:
        tab = _open_tab(url)
        time.sleep(wait_s)
        ws = _ws_for(tab)
        mid = [0]
        try:
            data = _eval(ws, """(() => {
              const title = document.title || '';
              const curUrl = location.href || '';
              const bodyEl = document.querySelector('.flexposts__story-body, .news__body, .story__body, article, main') || document.body;
              let body = (bodyEl?.innerText || '').trim().replace(/\\s+/g, ' ');
              // Strip repeated FF navbar prefix
              body = body.replace(/^Forums Trades News Calendar Market Brokers [^ ]+ Search [^ ]+\\s*/i, '');
              const ext = [...document.querySelectorAll('a[href^="http"]')].map(a => a.getAttribute('href') || '').find(h => /http/.test(h) && !/forexfactory\\.com|twitter\\.com|x\\.com|youtube\\.com|facebook\\.com|t\\.me/.test(h)) || '';
              return { title, curUrl, body: body.slice(0, 2800), ext };
            })()""", mid) or {}
            gate = _gate_status(data.get("title", ""), data.get("curUrl", ""), data.get("body", ""))
            body = "" if gate != "OK" else data.get("body", "")
            return {"url": data.get("curUrl", url), "status": gate, "ext_url": data.get("ext", ""), "body": body, "chars": len(body)}
        finally:
            ws.close()
    except Exception as e:
        return {"url": url, "status": f"ERR:{type(e).__name__}", "ext_url": "", "body": "", "chars": 0}
    finally:
        if tab is not None:
            _close_tab(tab["id"])


def _scrape_ff_news(wait_s: float = 4.8, max_articles: int = 12) -> tuple[str, dict[str, Any]]:
    tab = None
    try:
        tab = _open_tab("https://www.forexfactory.com/news")
        time.sleep(wait_s)
        ws = _ws_for(tab)
        mid = [0]
        try:
            meta = _eval(ws, "({title:document.title,url:location.href,body:(document.body?.innerText||'').slice(0,500)})", mid) or {}
            gate = _gate_status(meta.get("title", ""), meta.get("url", ""), meta.get("body", ""))
            if gate != "OK":
                return gate, {"stories": [], "cb_rates": ""}
            seen: dict[str, dict[str, str]] = {}
            for _ in range(5):
                stories = _eval(ws, """(() => {
                  const out = [];
                  const nodes = document.querySelectorAll('.flexposts__story-title a, li.flexposts__story > a, .flexposts__story .flexposts__caption a, h3.flexposts__story-title a');
                  for (const a of nodes) {
                    const href = a.getAttribute('href') || '';
                    if (!/^\\/news\\/\\d+-/.test(href) && !/^https?:\\/\\//.test(href)) continue;
                    const title = (a.innerText || '').trim().replace(/\\s+/g, ' ');
                    if (title.length < 18 || title.length > 180) continue;
                    if (/breaking news legend|subscribe|submit news|from [a-z0-9.-]+\\.[a-z]+/i.test(title)) continue;
                    if (a.closest('.flexposts__story-comment, .comments, .comment, .reply')) continue;
                    const card = a.closest('li, .flexposts__story, article') || a.parentElement;
                    const impEl = card?.querySelector('[class*="impact"], span[title*="Impact"]');
                    const imp = impEl ? (impEl.className + ' ' + (impEl.title||'')).toLowerCase() : '';
                    const tag = /high|red/.test(imp) ? 'HIGH' : (/med|ora/.test(imp) ? 'MED' : 'LOW');
                    const fullHref = href.startsWith('/') ? 'https://www.forexfactory.com' + href : href;
                    out.push({ title, imp: tag, href: fullHref, snippet: (card?.innerText||'').trim().replace(/\\s+/g,' ').slice(0,260) });
                  }
                  if (out.length < 8) {
                    for (const a of document.querySelectorAll('a[href*="/news/"]')) {
                      const href = a.getAttribute('href') || '';
                      if (!/^\\/news\\/\\d{5,}-/.test(href)) continue;
                      if (/#/.test(href) || a.closest('.comments, .comment, .thread, .flexposts__story-comments, [class*="comment"]')) continue;
                      const title = (a.innerText || '').trim().replace(/\\s+/g, ' ');
                      if (title.length < 22 || title.length > 160) continue;
                      if (/^from [a-z0-9.-]+/i.test(title)) continue;
                      out.push({ title, imp: 'UNK', href: 'https://www.forexfactory.com' + href, snippet: '' });
                    }
                  }
                  return out;
                })()""", mid) or []
                for s in stories:
                    if s["href"] not in seen:
                        seen[s["href"]] = s
                _eval(ws, "window.scrollBy(0, 1250); true;", mid)
                time.sleep(0.9)
            cb = _eval(ws, "(() => { const m=(document.body.innerText||'').match(/Central Bank Rates[\\s\\S]{0,220}/i); return m ? m[0].replace(/\\n+/g,' | ') : ''; })()", mid) or ""
        finally:
            ws.close()
    except Exception as e:
        return f"ERR:{type(e).__name__}", {"stories": [], "cb_rates": "", "err": str(e)[:120]}
    finally:
        if tab is not None:
            _close_tab(tab["id"])

    story_list = list(seen.values())[:max_articles]
    for s in story_list:
        art = _read_single_article(s["href"], wait_s=3.0)
        s["article_status"] = art["status"]
        s["article_chars"] = art["chars"]
        s["article_body"] = art["body"]
        s["ext_url"] = art["ext_url"]
        if art["status"] == "OK" and art["chars"] < 400 and art["ext_url"]:
            ext = _read_single_article(art["ext_url"], wait_s=3.8)
            s["ext_status"] = ext["status"]
            if ext["status"] == "OK" and ext["chars"] > art["chars"]:
                s["article_body"] = ext["body"]
                s["article_chars"] = ext["chars"]
    return "OK", {"stories": story_list, "cb_rates": cb, "articles_opened": len(story_list)}


def _scrape_ff_cal(wait_s: float = 4.8) -> tuple[str, list[dict[str, str]]]:
    tab = None
    try:
        tab = _open_tab("https://www.forexfactory.com/calendar")
        time.sleep(wait_s)
        ws = _ws_for(tab)
        mid = [0]
        try:
            meta = _eval(ws, "({title:document.title,url:location.href,body:(document.body?.innerText||'').slice(0,500)})", mid) or {}
            gate = _gate_status(meta.get("title", ""), meta.get("url", ""), meta.get("body", ""))
            if gate != "OK":
                return gate, []
            for _ in range(3):
                _eval(ws, "window.scrollBy(0, 1200); true;", mid)
                time.sleep(0.7)
            rows = _eval(ws, """(() => {
              let lastDate = '', lastTime = '';
              return [...document.querySelectorAll('tr.calendar__row')].map(r => {
                const dt = (r.querySelector('.calendar__date')?.innerText||'').trim().replace(/\\s+/g,' ');
                const tm = (r.querySelector('.calendar__time')?.innerText||'').trim();
                if (dt) lastDate = dt;
                if (tm) lastTime = tm;
                const cur = (r.querySelector('.calendar__currency')?.innerText||'').trim();
                const impEl = r.querySelector('.calendar__impact span');
                const impStr = (impEl?.title || impEl?.className || '').toLowerCase();
                const imp = /high|red/.test(impStr) ? 'HIGH' : (/med|ora/.test(impStr) ? 'MED' : 'LOW');
                const ev = (r.querySelector('.calendar__event')?.innerText||'').trim();
                const act = (r.querySelector('.calendar__actual')?.innerText||'').trim();
                const fc = (r.querySelector('.calendar__forecast')?.innerText||'').trim();
                const pv = (r.querySelector('.calendar__previous')?.innerText||'').trim();
                if (!ev) return null;
                return {dt: lastDate, tm: lastTime, cur, imp, ev, act, fc, pv};
              }).filter(x => x && (x.imp==='HIGH' || x.imp==='MED'));
            })()""", mid) or []
            return ("OK" if rows else "EMPTY_ROWS"), rows[:45]
        finally:
            ws.close()
    except Exception as e:
        return f"ERR:{type(e).__name__}", []
    finally:
        if tab is not None:
            _close_tab(tab["id"])


def _scrape_ff_market(wait_s: float = 4.5) -> tuple[str, dict[str, Any]]:
    tab = None
    try:
        tab = _open_tab("https://www.forexfactory.com/market")
        time.sleep(wait_s)
        ws = _ws_for(tab)
        mid = [0]
        try:
            meta = _eval(ws, "({title:document.title,url:location.href,body:(document.body?.innerText||'').slice(0,500)})", mid) or {}
            gate = _gate_status(meta.get("title", ""), meta.get("url", ""), meta.get("body", ""))
            if gate != "OK":
                return gate, {}
            rows = _eval(ws, """(() => {
              const out = [...document.querySelectorAll('table tbody tr, .market__row')].map(r => r.innerText.replace(/\\s+/g,' ').trim()).filter(s=>s.length>5).slice(0, 20);
              const lines = (document.body.innerText||'').split('\\n').map(s=>s.trim()).filter(s=>/EURUSD|USDJPY|GBPUSD|XAUUSD|BTC|SPX|Oil|Gold|Long|Short/i.test(s)).slice(0, 18);
              return { rows: out, lines };
            })()""", mid) or {}
            return ("OK" if rows.get("rows") or rows.get("lines") else "EMPTY_ROWS"), rows
        finally:
            ws.close()
    except Exception as e:
        return f"ERR:{type(e).__name__}", {}
    finally:
        if tab is not None:
            _close_tab(tab["id"])


def _scrape_cg_page(url: str, wait_s: float = 5.0) -> tuple[str, dict[str, Any]]:
    tab = None
    try:
        tab = _open_tab(url)
        time.sleep(wait_s)
        ws = _ws_for(tab)
        mid = [0]
        try:
            meta = _eval(ws, "({title:document.title,url:location.href,body:(document.body?.innerText||'').slice(0,500)})", mid) or {}
            gate = _gate_status(meta.get("title", ""), meta.get("url", ""), meta.get("body", ""))
            if gate != "OK":
                return gate, {}
            for _ in range(3):
                _eval(ws, "window.scrollBy(0, 1000); true;", mid)
                time.sleep(0.75)
            rows = _eval(ws, """(() => {
              const cands = [...document.querySelectorAll('main, [role="main"], .ant-layout-content, #__next main')];
              let root = document.body;
              let bestLen = 0;
              for (const el of cands) {
                const l = (el.innerText || '').trim().length;
                if (l > bestLen) { bestLen = l; root = el; }
              }
              if (bestLen < 400) root = document.body;
              const trs = [...root.querySelectorAll('table tbody tr, .ant-table-row')].map(r => r.innerText.replace(/\\n+/g, ' | ').trim()).filter(s => s.length > 8).slice(0, 24);
              const cards = [...root.querySelectorAll('.ant-card, [class*="statistic"], [class*="metric-card"], [class*="kpi"], [role="listitem"]')].map(c => (c.innerText || '').replace(/\\n+/g, ' | ').trim()).filter(s => s.length >= 10 && s.length <= 260 && /[$%0-9]/.test(s)).slice(0, 32);
              const hdrs = [...root.querySelectorAll('h1, h2, h3, .ant-statistic-title')].map(h => h.innerText.trim()).filter(Boolean).slice(0, 12);
              const canvases = document.querySelectorAll('canvas').length;
              const rawTxt = (root.innerText || '');
              const lines = rawTxt.split('\\n').map(s=>s.trim()).filter(s=>s.length>2 && /Total|AUM|Net Inflow|IBIT|FBTC|ETHA|Max Pain|Put\\/Call|Put|Call|P\\/C|Ratio|Premium|Net Position|Long|Short|MVRV|NUPL|SOPR|AHR|Pi Cycle|Reserve|CPI|FOMC|NFP|PCE|GDP|Fed|Powell|Strike|Expiry|Delta|Gamma|\\$[0-9,.]+[KMB]?|[0-9,.]+%/.test(s)).slice(0, 40);
              const excerpt = rawTxt.replace(/\\s+/g, ' ').trim().slice(0, 1800);
              return { hdrs, table_rows: trs, card_items: cards, summary_lines: lines, canvases, body_excerpt: excerpt };
            })()""", mid) or {}
            # Flag login-wall / paywall transparently (fail-closed)
            exc_l = str(rows.get("body_excerpt") or "").lower()
            n_tr = len(rows.get("table_rows", []))
            n_cd = len(rows.get("card_items", []))
            n_cv = int(rows.get("canvases") or 0)
            if n_tr == 0 and any(k in exc_l for k in ("upgrade to pro", "subscribe to unlock", "sign in to view")):
                return "PRO_OR_LOGIN_GATED", rows
            # Reject silent empty / navbar-only scrapes (never fake OK!)
            if n_tr == 0 and n_cd == 0 and len(str(rows.get("body_excerpt") or "")) < 400:
                return "EMPTY_OR_SELECTOR_FAIL", rows
            # Distinguish chart-canvas-only dashboards from true structured tables/cards honestly
            if n_tr == 0 and n_cd == 0 and n_cv > 0:
                return "CHART_CANVAS_ONLY", rows
            return "OK", rows
        finally:
            ws.close()
    except Exception as e:
        return f"ERR:{type(e).__name__}", {"err": str(e)[:120]}
    finally:
        if tab is not None:
            _close_tab(tab["id"])


def _score_sentiment(texts: list[str]) -> dict[str, Any]:
    bear = bull = risk = 0
    for t in texts:
        if BEAR_KW.search(t):
            bear += 1
        if BULL_KW.search(t):
            bull += 1
        if RISK_KW.search(t):
            risk += 1
    tot = max(1, bear + bull)
    return {"items_scored": len(texts), "bear_hits": bear, "bull_hits": bull, "risk_hits": risk, "bear_share_pct": round(100.0 * bear / tot, 1)}


def _tag_asset_catalysts(texts: list[str]) -> dict[str, dict[str, Any]]:
    hits: dict[str, dict[str, Any]] = {}
    for s in ALL32:
        pat = ASSET_ALIASES[s]
        b = u = c = 0
        sample = ""
        for t in texts:
            if pat.search(t):
                c += 1
                if not sample:
                    sample = t[:160]
                if BEAR_KW.search(t):
                    b += 1
                if BULL_KW.search(t):
                    u += 1
        if c > 0:
            hits[s] = {"mentions": c, "bear": b, "bull": u, "sample": sample}
    return hits


def main() -> int:
    t0 = time.time()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    sources: dict[str, str] = {}
    digest: dict[str, Any] = {
        "updated_utc": datetime.now(timezone.utc).isoformat(),
        "mode": "CANONICAL_LEAN_V4_FF_ONLY_PLUS_CG_FUTURES_SPOT_FLOWS_DERIBIT_BINANCE",
    }

    # 1. ForexFactory News (deep scroll + full article & external stub reading — ONLY external browser news kept)
    st, ff_n = _scrape_ff_news(wait_s=4.5, max_articles=10)
    sources["FF_news"] = st
    digest["ff_news"] = ff_n

    # 2. ForexFactory Calendar (full week HIGH + MED with actual/forecast/prev -> drives T-15m/T+15m timers)
    st, ff_c = _scrape_ff_cal(wait_s=4.5)
    sources["FF_cal"] = st
    digest["ff_cal_high_med"] = ff_c

    # 3. ForexFactory Market snapshot
    st, ff_m = _scrape_ff_market(wait_s=4.0)
    sources["FF_market"] = st
    digest["ff_market"] = ff_m

    # 4. Persistent CoinGlass Futures (/inflow-outflow) & Spot (/spot-inflow-outflow) tabs (read-only!)
    from scripts.cg_flows_cdp import read_coinglass_flows_cdp  # local import keeps module self-contained
    cg_flows = read_coinglass_flows_cdp(cdp_base=CDP_BASE, open_if_missing=True)
    sources["CG_futures_flow"] = (cg_flows.get("futures") or {}).get("status") or "ERR"
    sources["CG_spot_flow"] = (cg_flows.get("spot") or {}).get("status") or "ERR"
    digest["cg_flows"] = cg_flows
    digest["cg_pages"] = {}

    # 5. Auth-free Live Deribit Options + Binance Perp Positioning REST
    st_der, der_opt = fetch_deribit_options_snapshot()
    sources["DERIBIT_options"] = st_der
    digest["deribit_options"] = der_opt
    st_bn, bn_pos = fetch_binance_positioning_snapshot()
    sources["BINANCE_pos"] = st_bn
    digest["binance_positioning"] = bn_pos

    # Give Chrome 0.8s to finish async FF tab teardown before verifying STRAY == []
    time.sleep(0.8)
    rem_tabs = [t.get("url", "") for t in _get_tabs() if t.get("type") == "page"]
    stray = [u for u in rem_tabs if not any(k in u for k in KEEP_SUBSTRS)]

    all_texts = [s["title"] + " " + (s.get("article_body") or s.get("snippet", "")) for s in ff_n.get("stories", [])]
    for ev in ff_c[:15]:
        all_texts.append(f"[FF_CAL {ev.get('cur','')} {ev.get('imp','')}] {ev.get('ev','')} act={ev.get('act','')} fc={ev.get('fc','')}")

    sentiment = _score_sentiment(all_texts)
    asset_cats = _tag_asset_catalysts(all_texts)

    def _has_content(k: str) -> bool:
        if sources.get(k) != "OK":
            return False
        if k == "FF_news":
            return len(ff_n.get("stories", [])) > 0
        if k == "FF_cal":
            return len(ff_c) > 0
        if k == "FF_market":
            return bool(ff_m.get("rows") or ff_m.get("lines"))
        if k == "CG_futures_flow":
            return ((cg_flows.get("futures") or {}).get("summary") or {}).get("n_rows", 0) > 0
        if k == "CG_spot_flow":
            return ((cg_flows.get("spot") or {}).get("summary") or {}).get("n_rows", 0) > 0
        return True

    digest["sources_checked"] = sources
    digest["sentiment"] = sentiment
    digest["asset_catalysts"] = asset_cats
    digest["counts"] = {
        "sources_total": len(sources),
        "sources_ok": sum(1 for v in sources.values() if v == "OK"),
        "sources_content_ok": sum(1 for k in sources if _has_content(k)),
        "sources_canvas_only": 0,
        "ff_news_articles": len(ff_n.get("stories", [])),
        "ff_cal_high_med": len(ff_c),
        "ff_market_rows": len(ff_m.get("rows", [])),
        "cg_fut_flow_rows": ((cg_flows.get("futures") or {}).get("summary") or {}).get("n_rows", 0),
        "cg_spot_flow_rows": ((cg_flows.get("spot") or {}).get("summary") or {}).get("n_rows", 0),
        "assets_with_catalysts": len(asset_cats),
        "total_items_scored": len(all_texts),
    }
    digest["elapsed_sec"] = round(time.time() - t0, 1)
    digest["remaining_tabs"] = rem_tabs
    digest["stray_tabs"] = stray
    DIGEST_PATH.write_text(json.dumps(digest, indent=2), encoding="utf-8")

    # Merge summary pointer into checklist_4h.json
    if CHECKLIST_PATH.exists():
        ck = json.loads(CHECKLIST_PATH.read_text(encoding="utf-8"))
        ck["sources_checked"] = sources
        ck["deep_digest_counts"] = digest["counts"]
        ck["deep_sentiment"] = sentiment
        ck["cg_flows_summary"] = {
            "futures": (cg_flows.get("futures") or {}).get("summary") or {},
            "spot": (cg_flows.get("spot") or {}).get("summary") or {},
        }
        ck["ff_x_digest"] = {
            "updated_utc": digest["updated_utc"],
            "ff_news_top": [s["title"] for s in ff_n.get("stories", [])[:10]],
            "ff_cal_high_med": ff_c[:12],
            "asset_catalysts_summary": {k: {"n": v["mentions"], "b": v["bear"], "u": v["bull"]} for k, v in asset_cats.items()},
            "deribit_expiry_alerts": der_opt.get("expiry_alerts", []),
            "binance_positioning": bn_pos.get("assets", {}),
        }
        CHECKLIST_PATH.write_text(json.dumps(ck, indent=2), encoding="utf-8")

    print(f"=== CANONICAL LEAN V4 SCRAPE DONE in {digest['elapsed_sec']}s ===")
    print(f"SOURCES ({digest['counts']['sources_content_ok']}/{digest['counts']['sources_total']} content OK): {json.dumps(sources)}")
    print("COUNTS   :", json.dumps(digest["counts"]))
    print("SENTIMENT:", json.dumps(sentiment))
    print("REMAINING:", rem_tabs, "STRAY:", stray)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
