#!/usr/bin/env python3
"""
scripts/ff_news_narrative_cron.py — Deep CoinGlass ETF + ForexFactory Narrative Engine

Connects fail-closed to open Chrome CDP (127.0.0.1:9222, never bypasses Cloudflare/CAPTCHA):
1. Visits `https://www.coinglass.com/etf` and every crypto ETF asset subpage (`/etf/bitcoin`,
   `/etf/ethereum`, `/etf/solana`, `/etf/xrp`, `/etf/hype`) + Coinbase Premium Index in USD,
   extracting market overview, AUM, 1d/2d/5d/10d/1m/3m net flows, and issuer divergence.
2. Reads all ForexFactory calendar releases (`/calendar?range=nov1.2026-dec31.2026`), High/Med
   Detail popups, and `/news` articles (plus fail-closed external article text + Yahoo GLD/SLV).
3. Fuses macro rate differentials, calendar/news evidence, and institutional ETF flows into
   conflict-aware `LONG` / `SHORT` / `MIXED` narratives in `data/macro_narrative.json`.
"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import copy
from copy import deepcopy
from datetime import datetime, timezone
import html
import json
import logging
import math
import time
from pathlib import Path
import re
import sys
import urllib.parse
import urllib.request
from typing import Any, Mapping

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from liquidation_terminal.engine.macro_narrative import MACRO_NARRATIVE_PATH, clean_narrative_symbol, narrative_write_lock

FF_DEEP_CACHE_PATH = REPO_ROOT / "data" / "ff_deep_cache.json"
LOG_PATH = REPO_ROOT / "logs" / "ff_narrative_cron.log"
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("ff_narrative_cron")

_DEFAULT_RATE_EVENT_MAP = {
    "Federal Funds Rate": "USD",
    "Official Bank Rate": "GBP",
    "Main Refinancing Rate": "EUR",
    "BOJ Policy Rate": "JPY",
    "SNB Policy Rate": "CHF",
    "Cash Rate": "AUD",
    "Overnight Rate": "CAD",
    "Official Cash Rate": "NZD",
}

_G8_CURRENCIES = ("USD", "EUR", "GBP", "JPY", "CHF", "AUD", "CAD", "NZD")

FF_CALENDAR_URL = "https://www.forexfactory.com/calendar?range=nov1.2026-dec31.2026"
COINGLASS_ETF_URL = "https://www.coinglass.com/etf"
COINGLASS_INFLOW_URL = "https://www.coinglass.com/inflow-outflow-history"
COINGLASS_CB_PREMIUM_URL = "https://www.coinglass.com/pro/i/coinbase-bitcoin-premium-index"
X_HOME_URL = "https://x.com/home"
X_NARRATIVE_HANDLES: tuple[str, ...] = (
    "DeItaone", "LiveSquawk", "StockMKTNewz", "unusual_whales", "financialjuice",
    "PeterLBrandt", "MarkMinervini", "charliebilello", "allstarcharts", "Qullamaggie",
    "elerianm", "ritholtz", "KobeissiLetter", "ZeroHedge", "robin_j_brooks",
    "blknoiz06", "CryptoMichNL", "Ashcryptoreal", "zachxbt", "lookonchain", "rektcapital", "AltcoinDaily",
    "coinglass_com", "SJosephBurns", "MikeBellafiore", "AdamMancini4", "elonmusk",
)

_CG_ETF_SLUG_TO_SYM = {
    "bitcoin": "BTC",
    "ethereum": "ETH",
    "solana": "SOL",
    "xrp": "XRP",
    "hype": "HYPE",
}

_USD_COMPACT_RE = re.compile(r"([+-])?\s*\$?\s*(\d[\d,]*(?:\.\d+)?)\s*([KMBT])?", re.I)


def _parse_usd_compact(raw: Any) -> float | None:
    """Parse compact currency strings like '-$197.20M', '+$50.43B', '+0', or '-15.54K' into USD floats."""
    txt = str(raw or "").replace("\xa0", " ").strip()
    if not txt or txt in ("-", "—", "N/A", "n/a", "--"):
        return None
    txt = txt.replace("−", "-")
    if txt in ("0", "+0", "-0", "+$0", "-$0", "$0"):
        return 0.0
    m = _USD_COMPACT_RE.search(txt)
    if not m:
        return None
    sign = -1.0 if (m.group(1) == "-" or txt.startswith(("-$", "-"))) else 1.0
    num = float(m.group(2).replace(",", ""))
    mult = {"": 1.0, "K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}[(m.group(3) or "").upper()]
    return round(sign * num * mult, 2)


def _fmt_usd_compact(val: float | None) -> str:
    if val is None:
        return "N/A"
    sign = "+" if val > 0 else ("-" if val < 0 else "")
    av = abs(float(val))
    if av >= 1e9:
        return f"{sign}${av / 1e9:.2f}B"
    if av >= 1e6:
        return f"{sign}${av / 1e6:.2f}M"
    if av >= 1e3:
        return f"{sign}${av / 1e3:.1f}K"
    return f"{sign}${av:.0f}"


def _open_or_find_cdp_tab(
    cdp_url: str,
    host_substr: str,
    create_url: str,
    *,
    exclude_substr: str = "",
) -> tuple[dict[str, Any] | None, str]:
    """Return an existing CDP page matching `host_substr` or open a new tab at `create_url`."""
    base = cdp_url.rstrip("/")
    try:
        with urllib.request.urlopen(f"{base}/json/list", timeout=3.0) as resp:
            if resp.status != 200:
                return None, f"cdp_http_{resp.status}"
            pages = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return None, f"cdp_unreachable:{exc}"

    tab = next(
        (
            pg for pg in (pages if isinstance(pages, list) else [])
            if isinstance(pg, Mapping)
            and pg.get("type") == "page"
            and host_substr in str(pg.get("url") or "").lower()
            and (not exclude_substr or exclude_substr.lower() not in str(pg.get("url") or "").lower())
            and pg.get("webSocketDebuggerUrl")
        ),
        None,
    )
    if tab is not None:
        return dict(tab), "ok"

    # Auto-open the target page in the active Chrome CDP session when no matching tab is open.
    try:
        new_endpoint = f"{base}/json/new?{urllib.parse.quote(create_url, safe=':/?=&')}"
        for method in ("PUT", "GET"):
            req = urllib.request.Request(new_endpoint, method=method)
            try:
                with urllib.request.urlopen(req, timeout=8.0) as resp:
                    if resp.status == 200:
                        created = json.loads(resp.read().decode("utf-8"))
                        if isinstance(created, Mapping) and created.get("webSocketDebuggerUrl"):
                            time.sleep(2.5)
                            return dict(created), "ok"
            except Exception:
                continue
    except Exception as exc:
        return None, f"cdp_open_tab_err:{exc}"
    return None, f"no_{host_substr}_tab"


def _cdp_eval_on_tab(
    ws_url: str,
    expression: str,
    *,
    navigate_url: str | None = None,
    reload_page: bool = False,
    wait_after_nav_s: float = 0.0,
    eval_timeout_s: float = 45.0,
) -> Any:
    """Connect to a CDP tab websocket, optionally navigate/reload, wake DOM, and evaluate JS."""
    from websockets.sync.client import connect as ws_connect

    with ws_connect(ws_url, open_timeout=6.0, close_timeout=2.0, max_size=64 * 1024 * 1024) as ws:
        req_seq = 0

        def _cdp_call(method: str, params: dict[str, Any] | None = None, timeout_s: float = 12.0) -> dict[str, Any]:
            nonlocal req_seq
            req_seq += 1
            cur_id = req_seq
            payload: dict[str, Any] = {"id": cur_id, "method": method}
            if params is not None:
                payload["params"] = params
            ws.send(json.dumps(payload))
            deadline = time.monotonic() + timeout_s
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"CDP {method} timed out after {timeout_s:.1f}s")
                msg = json.loads(ws.recv(timeout=rem))
                if msg.get("id") != cur_id:
                    continue
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                return msg

        _cdp_call("Page.bringToFront", timeout_s=5.0)
        if navigate_url:
            _cdp_call("Page.navigate", {"url": navigate_url}, timeout_s=20.0)
            time.sleep(max(0.5, wait_after_nav_s))
        if reload_page:
            _cdp_call("Page.reload", {"ignoreCache": True}, timeout_s=20.0)
            time.sleep(max(1.5, wait_after_nav_s))

        for _ in range(16):
            st = _cdp_call(
                "Runtime.evaluate",
                {"expression": "Boolean(document.title && document.readyState !== 'loading')", "returnByValue": True},
                timeout_s=5.0,
            )
            if ((st.get("result") or {}).get("result") or {}).get("value") is True:
                break
            time.sleep(0.4)

        ev_msg = _cdp_call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            timeout_s=eval_timeout_s,
        )
        ev_res = ev_msg.get("result") or {}
        if "exceptionDetails" in ev_res:
            raise RuntimeError(str(ev_res["exceptionDetails"]))
        return (ev_res.get("result") or {}).get("value")


def _clean_text(raw: Any) -> str:
    txt = html.unescape(str(raw or ""))
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = txt.replace("\x91", "'").replace("\x92", "'").replace("\x93", '"').replace("\x94", '"')
    txt = txt.replace("\x96", "-").replace("\x97", "—")
    return re.sub(r"\s+", " ", txt).strip()


def _parse_rate_pct(txt: str) -> float | None:
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", str(txt or ""))
    return float(m.group(1)) if m else None


def _load_deep_cache(cache_path: Path = FF_DEEP_CACHE_PATH) -> dict[str, Any]:
    try:
        if cache_path.exists():
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw.setdefault("event_details", {})
                raw.setdefault("news_articles", {})
                return raw
    except Exception:
        pass
    return {"event_details": {}, "news_articles": {}}


def _save_deep_cache(cache: Mapping[str, Any], cache_path: Path = FF_DEEP_CACHE_PATH) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cache, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(cache_path)


_JS_FF_DEEP_PULL = r"""async (arg) => {
  const cachedDetailSigs = arg?.cachedDetailSigs || {};
  const cachedNewsIds = new Set(arg?.cachedNewsIds || []);
  const maxArticleFetches = Number(arg?.maxArticleFetches ?? 120);
  const maxDetailFetches = Number(arg?.maxDetailFetches ?? 200);

  const out = {
    blocked: false,
    events: [],
    upcomingEvents: [],
    headlines: [],
    newsItems: [],
    newDetails: {},
    newArticles: {},
    calendarDays: 0,
  };

  const fetchSameOrigin = (url, hdrs) => fetch(url, {
    credentials: 'same-origin',
    headers: hdrs || undefined,
    signal: typeof AbortSignal !== 'undefined' && AbortSignal.timeout ? AbortSignal.timeout(8000) : undefined,
  });
  const calR = await fetchSameOrigin('/calendar?range=nov1.2026-dec31.2026');
  const calTxt = await calR.text();
  if (/verify you are human|just a moment/i.test(calTxt.slice(0, 1500))) {
    return { blocked: true };
  }

  const m = calTxt.match(/days:\s*(\[\{.*?\}\]),\s*time:/s);
  const detailsTodo = [];
  const relatedStoryQueue = [];
  const relatedSeen = new Set();

  if (m) {
    const days = JSON.parse(m[1]);
    const nowSec = Math.floor(Date.now() / 1000);
    const nowCutoff = nowSec + 43200;
    const seenDays = new Set();
    for (const d of days) {
      for (const e of (d.events || [])) {
        const ts = Number(e.dateline || 0);
        if (ts <= 0) continue;
        const row = {
          id: String(e.id || ''),
          siteId: Number(e.siteId || 1),
          dateline: ts,
          date: e.date,
          timeLabel: e.timeLabel || '',
          ccy: e.currency,
          impact: e.impactName,
          name: e.name,
          actual: e.actual,
          forecast: e.forecast,
          previous: e.previous,
          revision: e.revision || '',
          actualBetterWorse: e.actualBetterWorse,
          revisionBetterWorse: e.revisionBetterWorse || 0,
        };
        if (ts > nowCutoff) {
          if (e.impactName === 'high' || e.impactName === 'medium') {
            out.upcomingEvents.push(row);
          }
          continue;
        }
        seenDays.add(new Date(ts * 1000).toISOString().slice(0, 10));
        out.events.push(row);
        if (e.impactName === 'high' || e.impactName === 'medium') {
          const sig = `${e.actual || ''}|${e.revision || ''}|${e.forecast || ''}`;
          if (cachedDetailSigs[row.id] !== sig) {
            detailsTodo.push(row);
          }
        }
      }
    }
    out.calendarDays = seenDays.size;
  }

  // Fetch missing/updated High+Med calendar Detail popups (/calendar/details/<siteId>-<id>)
  for (let i = 0; i < Math.min(detailsTodo.length, maxDetailFetches); i += 6) {
    const batch = detailsTodo.slice(i, i + 6);
    const res = await Promise.all(batch.map(async (ev) => {
      try {
        const r = await fetchSameOrigin(`/calendar/details/${ev.siteId || 1}-${ev.id}`);
        if (!r.ok) return null;
        const t = await r.text();
        if (/verify you are human|just a moment/i.test(t.slice(0, 800))) {
          out.blocked = true;
          return null;
        }
        const j = JSON.parse(t);
        const data = j?.data || {};
        const specs = {};
        let latestReleaseUrl = '';
        for (const s of (data.specs || [])) {
          const title = String(s.title || '').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
          const text = String(s.html || '').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
          if (title) specs[title] = text;
          if (/Source/i.test(title)) {
            const lm = String(s.html || '').match(/href="([^"]+)"[^>]*>\s*latest release/i);
            if (lm) latestReleaseUrl = lm[1];
          }
        }
        const hist = (data.history?.events || []).slice(0, 15).map(h => ({
          event_id: String(h.event_id || ''),
          date: h.date || '',
          actual: h.actual || '',
          forecast: h.forecast || '',
          previous: h.previous || '',
          revision: h.revision || '',
          actualBetterWorse: h.actualBetterWorse || 0,
        }));
        const rel = (data.related_stories?.items || []).map(rs => ({
          id: String(rs.id || ''),
          ts: Number(rs.dateline || 0),
          url: rs.url || '',
          title: String(rs.title || ''),
          preview: String(rs.preview || ''),
          source: String(rs.source || ''),
        })).filter(rs => rs.id);
        return {
          id: ev.id,
          sig: `${ev.actual || ''}|${ev.revision || ''}|${ev.forecast || ''}`,
          dateline: ev.dateline,
          date: ev.date,
          ccy: ev.ccy,
          impact: ev.impact,
          name: ev.name,
          actual: ev.actual,
          forecast: ev.forecast,
          previous: ev.previous,
          revision: ev.revision,
          actualBetterWorse: ev.actualBetterWorse,
          revisionBetterWorse: ev.revisionBetterWorse,
          specs,
          latest_release_url: latestReleaseUrl,
          history: hist,
          related_stories: rel,
        };
      } catch {
        return null;
      }
    }));
    for (const det of res) {
      if (det) {
        out.newDetails[det.id] = det;
        for (const rs of (det.related_stories || [])) {
          if (rs.id && !cachedNewsIds.has(rs.id) && !relatedSeen.has(rs.id)) {
            relatedSeen.add(rs.id);
            relatedStoryQueue.push(rs);
          }
        }
      }
    }
    if (out.blocked) break;
  }

  // Paginate /news/block/1000 with display_format=stories (full preview + url) back to Nov 1
  const nov1Ts = Math.floor(Date.UTC(2026, 10, 1, 0, 0, 0) / 1000);
  const newsSeen = new Set();
  for (const cat of [0, 8, 107]) {
    let cursor = 0;
    for (let step = 0; step < 30; step++) {
      const url = `/news/block/1000?more=${cursor}&category=${cat}&display_format=stories&display_items=50&sort_by=latest&sort_period=12h&stream=false&instrument=&related_story=0&calendar_event=0&ebase_event=0`;
      const nr = await fetchSameOrigin(url, { 'X-Requested-With': 'XMLHttpRequest' });
      if (!nr.ok) break;
      const ntxt = await nr.text();
      if (/verify you are human|just a moment/i.test(ntxt.slice(0, 1200))) {
        out.blocked = true;
        break;
      }
      let nj = null;
      try { nj = JSON.parse(ntxt); } catch { break; }
      const items = Array.isArray(nj?.items) ? nj.items : [];
      if (!items.length) break;
      for (const s of items) {
        const sid = String(s.id || '');
        const sts = Number(s.dateline || 0);
        if (!sid || sts < nov1Ts || newsSeen.has(sid)) continue;
        newsSeen.add(sid);
        out.newsItems.push({
          id: sid,
          ts: sts,
          url: String(s.url || ''),
          title: String(s.title || '').replace(/\s+/g, ' ').trim(),
          preview: String(s.preview || '').replace(/\s+/g, ' ').trim(),
          source: String(s.source || ''),
          impact: String(s.impact || 'low'),
          comments: Number(s.comments || 0),
          calendar_linked: Boolean(s.calendar_linked),
        });
      }
      const lastTs = Number(items[items.length - 1]?.dateline || 0);
      if (lastTs > 0 && lastTs < nov1Ts) break;
      if (!nj.more && nj.more !== 0) break;
      cursor = (nj.more === cursor) ? (step + 1) : nj.more;
    }
    if (out.blocked) break;
  }

  out.newsItems.sort((a, b) => b.ts - a.ts);
  out.headlines = out.newsItems.map(x => x.title).filter(Boolean);

  // Build priority queue of un-cached full /news/... articles to open & read `.news__copy` + `.news__quote`
  const macroPat = /fed|fomc|warsh|powell|cook|waller|goolsbee|barkin|cpi|pce|ppi|inflation|payroll|nfp|jobs|gdp|retail|boe|bank of england|sterling|pound|uk |ecb|euro|lagarde|de cos|boj|ueda|yen|katayama|intervention|snb|swiss|rba|bullock|aussie|aud|boc|macklem|loonie|canad|rbnz|kiwi|gold|silver|xau|xag|bitcoin|btc|ether|eth|crypto|sol|xrp|treasury|yield|dxy|dollar|oil|iran|hormuz|tariff|rate hike|rate cut/i;
  const articleQueue = [];
  const qSeen = new Set();
  const pushQ = (it) => {
    const id = String(it?.id || '');
    if (!id || !it?.url || cachedNewsIds.has(id) || qSeen.has(id)) return;
    qSeen.add(id);
    articleQueue.push(it);
  };
  for (const rs of relatedStoryQueue) pushQ(rs);
  const cut10d = Math.floor(Date.now() / 1000) - 10 * 86400;
  for (const it of out.newsItems) {
    if (it.ts >= cut10d && (it.calendar_linked || macroPat.test((it.title || '') + ' ' + (it.preview || '')))) {
      pushQ(it);
    }
  }
  for (const it of out.newsItems) {
    if (it.ts >= cut10d) pushQ(it);
  }
  for (const it of out.newsItems) {
    if (macroPat.test((it.title || '') + ' ' + (it.preview || ''))) pushQ(it);
  }

  const parser = new DOMParser();
  const targets = articleQueue.slice(0, maxArticleFetches);
  for (let i = 0; i < targets.length; i += 8) {
    const batch = targets.slice(i, i + 8);
    const rs = await Promise.all(batch.map(async (it) => {
      try {
        const r = await fetchSameOrigin(it.url);
        if (!r.ok) return null;
        const txt = await r.text();
        if (/verify you are human|just a moment/i.test(txt.slice(0, 1200))) {
          out.blocked = true;
          return null;
        }
        const doc = parser.parseFromString(txt, 'text/html');
        const copyEl = doc.querySelector('.news__copy');
        const quoteEl = doc.querySelector('.news__quote');
        const ffCopy = (copyEl?.textContent || '').replace(/\s+/g, ' ').trim();
        const ffQuote = (quoteEl?.textContent || '').replace(/\s+/g, ' ').trim();
        let fullStoryUrl = '';
        if (copyEl) {
          for (const a of copyEl.querySelectorAll('a[href]')) {
            const h = a.getAttribute('href') || '';
            if (/^https?:\/\//i.test(h)) fullStoryUrl = h;
          }
        }
        return {
          id: String(it.id),
          ts: Number(it.ts || 0),
          url: String(it.url || ''),
          title: String(it.title || ''),
          source: String(it.source || ''),
          preview: String(it.preview || ''),
          ff_copy: ffCopy,
          ff_quote: ffQuote,
          full_story_url: fullStoryUrl,
          calendar_linked: Boolean(it.calendar_linked),
        };
      } catch {
        return null;
      }
    }));
    for (const art of rs) {
      if (art) out.newArticles[art.id] = art;
    }
    if (out.blocked) break;
  }

  return out;
}"""


def _fetch_external_article_text(url: str, timeout: float = 4.0) -> str:
    """Best-effort fail-closed fetch of external news article paragraphs (never bypasses blocks)."""
    if not url or not url.startswith(("http://", "https://")):
        return ""
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Accept": "text/html,application/xhtml+xml",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return ""
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "html" not in ctype and "text" not in ctype:
                return ""
            raw = resp.read(220_000).decode("utf-8", errors="ignore")
    except Exception:
        return ""

    if re.search(r"verify you are human|just a moment|attention required|captcha", raw[:2500], re.I):
        return ""
    # Drop script/style/nav blocks, extract readable paragraph text
    cleaned = re.sub(r"(?is)<(script|style|noscript|nav|header|footer|aside)[^>]*>.*?</\1>", " ", raw)
    paras = re.findall(r"(?is)<p[^>]*>(.*?)</p>", cleaned)
    good: list[str] = []
    for p in paras:
        t = _clean_text(p)
        if len(t) >= 45 and not re.search(r"cookie|subscribe|sign in|all rights reserved|privacy policy", t, re.I):
            good.append(t)
        if sum(len(x) for x in good) >= 2800:
            break
    return " ".join(good)[:3000]


def fetch_ff_live_via_cdp(
    cdp_url: str = "http://127.0.0.1:9222",
    *,
    cache_path: Path = FF_DEEP_CACHE_PATH,
    max_article_fetches: int = 120,
    max_external_fetches: int = 18,
) -> dict[str, Any]:
    """Read Nov 1+ ForexFactory calendar, High/Med Details, and full /news article bodies via CDP."""
    cache = _load_deep_cache(cache_path)
    event_details: dict[str, Any] = cache.get("event_details") or {}
    news_articles: dict[str, Any] = cache.get("news_articles") or {}

    ff_tab, tab_err = _open_or_find_cdp_tab(cdp_url, "forexfactory.com", FF_CALENDAR_URL)
    if ff_tab is None:
        return {
            "ok": False,
            "reason": tab_err or "no_forexfactory_tab",
            "events": [],
            "upcoming_events": [],
            "headlines": [],
            "news_items": [],
            "event_details": event_details,
            "news_articles": news_articles,
            "calendar_days": 0,
        }

    sigs = {eid: str(det.get("sig") or "") for eid, det in event_details.items() if isinstance(det, Mapping)}
    arg = {
        "cachedDetailSigs": sigs,
        "cachedNewsIds": list(news_articles.keys()),
        "maxArticleFetches": int(max_article_fetches),
        "maxDetailFetches": 220,
    }
    expr = f"({_JS_FF_DEEP_PULL})({json.dumps(arg)})"

    try:
        res = _cdp_eval_on_tab(str(ff_tab["webSocketDebuggerUrl"]), expr, eval_timeout_s=45.0)
        if not isinstance(res, dict):
            raise RuntimeError("empty Runtime.evaluate payload")
    except Exception as exc:
        return {"ok": False, "reason": f"cdp_eval_err:{exc}", "events": [], "upcoming_events": [], "headlines": [], "news_items": [], "event_details": event_details, "news_articles": news_articles, "calendar_days": 0}

    if res.get("blocked"):
        return {"ok": False, "reason": "cloudflare_challenge_visible", "events": [], "upcoming_events": [], "headlines": [], "news_items": [], "event_details": event_details, "news_articles": news_articles, "calendar_days": 0}

    # Merge newly fetched details & articles cleanly into persistent cache (HTML-unescaped)
    new_det_cnt = 0
    for eid, det in (res.get("newDetails") or {}).items():
        if not isinstance(det, Mapping):
            continue
        det_clean = dict(det)
        det_clean["name"] = _clean_text(det.get("name"))
        det_clean["specs"] = {str(k): _clean_text(v) for k, v in (det.get("specs") or {}).items()}
        det_clean["related_stories"] = [
            {
                **dict(rs),
                "title": _clean_text(rs.get("title")),
                "preview": _clean_text(rs.get("preview")),
            }
            for rs in (det.get("related_stories") or [])
        ]
        event_details[str(eid)] = det_clean
        new_det_cnt += 1

    # Also store related_stories previews as fallback articles if not already read in full
    for det in event_details.values():
        for rs in (det.get("related_stories") or []):
            sid = str(rs.get("id") or "")
            if sid and sid not in news_articles:
                news_articles[sid] = {
                    "id": sid,
                    "ts": int(rs.get("ts") or 0),
                    "url": str(rs.get("url") or ""),
                    "title": _clean_text(rs.get("title")),
                    "source": str(rs.get("source") or ""),
                    "preview": _clean_text(rs.get("preview")),
                    "ff_copy": _clean_text(rs.get("preview")),
                    "full_story_url": "",
                    "external_text": "",
                    "calendar_linked": True,
                }

    new_art_cnt = 0
    for sid, art in (res.get("newArticles") or {}).items():
        if not isinstance(art, Mapping):
            continue
        art_clean = {
            "id": str(sid),
            "ts": int(art.get("ts") or 0),
            "url": str(art.get("url") or ""),
            "title": _clean_text(art.get("title")),
            "source": str(art.get("source") or ""),
            "preview": _clean_text(art.get("preview")),
            "ff_copy": _clean_text(art.get("ff_copy")),
            "ff_quote": _clean_text(art.get("ff_quote")),
            "full_story_url": str(art.get("full_story_url") or ""),
            "external_text": str((news_articles.get(str(sid)) or {}).get("external_text") or ""),
            "calendar_linked": bool(art.get("calendar_linked")),
        }
        news_articles[str(sid)] = art_clean
        new_art_cnt += 1

    # Merge any unseen newsItems preview directly from /news/block/1000 stories feed
    news_items_clean: list[dict[str, Any]] = []
    for item in (res.get("newsItems") or []):
        sid = str(item.get("id") or "")
        clean_title = _clean_text(item.get("title"))
        clean_prev = _clean_text(item.get("preview"))
        news_items_clean.append({**dict(item), "title": clean_title, "preview": clean_prev})
        if sid and sid not in news_articles:
            news_articles[sid] = {
                "id": sid,
                "ts": int(item.get("ts") or 0),
                "url": str(item.get("url") or ""),
                "title": clean_title,
                "source": str(item.get("source") or ""),
                "preview": clean_prev,
                "ff_copy": "",
                "full_story_url": "",
                "external_text": "",
                "calendar_linked": bool(item.get("calendar_linked")),
            }

    # Best-effort external body read on newest macro-relevant articles without external_text yet
    macro_re = re.compile(
        r"fed|fomc|warsh|cook|waller|goolsbee|cpi|inflation|boe|bank of england|uk economy|ecb|boj|snb|rba|boc|rbnz|gold|silver|bitcoin|crypto|yield|iran|oil",
        re.I,
    )
    ext_candidates = sorted(
        [
            a for a in news_articles.values()
            if isinstance(a, Mapping)
            and a.get("full_story_url")
            and not a.get("external_text")
            and not a.get("external_tried")
            and macro_re.search(f"{a.get('title','')} {a.get('ff_copy','')}")
        ],
        key=lambda x: int(x.get("ts") or 0),
        reverse=True,
    )[:max_external_fetches]
    ext_ok = 0
    for art in ext_candidates:
        art["external_tried"] = True
        ext_txt = _fetch_external_article_text(str(art.get("full_story_url") or ""))
        if ext_txt:
            art["external_text"] = ext_txt
            ext_ok += 1

    cache["event_details"] = event_details
    cache["news_articles"] = news_articles
    cache["updated_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _save_deep_cache(cache, cache_path)
    log.info("FF deep pull: details_new=%d (cached=%d) articles_new=%d ext_ok=%d (cached=%d)", new_det_cnt, len(event_details), new_art_cnt, ext_ok, len(news_articles))

    return {
        "ok": True,
        "events": res.get("events") or [],
        "upcoming_events": res.get("upcomingEvents") or [],
        "headlines": [_clean_text(h) for h in (res.get("headlines") or [])],
        "news_items": news_items_clean,
        "event_details": event_details,
        "news_articles": news_articles,
        "calendar_days": int(res.get("calendarDays") or 0),
    }


_JS_CG_ETF_OVERVIEW = r"""async () => {
  const deadline = Date.now() + 8000;
  while (Date.now() < deadline) {
    const txt = (document.body && document.body.innerText) || '';
    if (/verify you are human|just a moment|attention required/i.test(txt.slice(0, 1500))) {
      return { blocked: true };
    }
    if (document.querySelectorAll('table').length >= 2 && txt.includes('Crypto ETF')) break;
    await new Promise(r => setTimeout(r, 300));
  }
  const text = (document.body && document.body.innerText) ? document.body.innerText.replace(/\r/g, '') : '';
  if (/verify you are human|just a moment|attention required/i.test(text.slice(0, 1500))) {
    return { blocked: true };
  }
  const slugs = [];
  const seen = new Set();
  for (const a of document.querySelectorAll('a[href^="/etf/"]')) {
    const href = String(a.getAttribute('href') || '').trim();
    const parts = href.split('/').filter(Boolean);
    if (parts.length === 2 && parts[0].toLowerCase() === 'etf') {
      const slug = parts[1].toLowerCase();
      if (['bitcoin', 'ethereum', 'solana', 'xrp', 'hype', 'litecoin', 'dogecoin', 'chainlink'].includes(slug) && !seen.has(slug)) {
        seen.add(slug);
        slugs.push(slug);
      }
    }
  }
  const tables = Array.from(document.querySelectorAll('table')).map(tb =>
    Array.from(tb.querySelectorAll('tr')).map(tr =>
      Array.from(tr.querySelectorAll('th,td')).map(c => (c.innerText || '').trim().replace(/\s+/g, ' '))
    ).filter(r => r.some(Boolean))
  );
  return { blocked: false, url: location.href, slugs, tables, text: text.slice(0, 60000) };
}"""

_JS_CG_ETF_ASSET = r"""async () => {
  const deadline = Date.now() + 9000;
  while (Date.now() < deadline) {
    const txt = (document.body && document.body.innerText) || '';
    if (/verify you are human|just a moment|attention required/i.test(txt.slice(0, 1500))) {
      return { blocked: true };
    }
    const tbs = document.querySelectorAll('table');
    if (tbs.length >= 2 && tbs[1].querySelectorAll('tr').length >= 3) break;
    await new Promise(r => setTimeout(r, 300));
  }
  const preText = (document.body && document.body.innerText) ? document.body.innerText.slice(0, 1500) : '';
  if (/verify you are human|just a moment|attention required/i.test(preText)) {
    return { blocked: true };
  }
  let usdClicked = false;
  for (const b of document.querySelectorAll('button, [role="tab"]')) {
    if ((b.innerText || '').trim() === 'USD') {
      b.click();
      usdClicked = true;
      break;
    }
  }
  if (usdClicked) {
    await new Promise(r => setTimeout(r, 900));
  }
  const tables = Array.from(document.querySelectorAll('table')).map(tb =>
    Array.from(tb.querySelectorAll('tr')).map(tr =>
      Array.from(tr.querySelectorAll('th,td')).map(c => (c.innerText || '').trim().replace(/\s+/g, ' '))
    ).filter(r => r.some(Boolean))
  );
  const text = (document.body && document.body.innerText) ? document.body.innerText.replace(/\r/g, '') : '';
  return { blocked: false, url: location.href, usdClicked, tables, text: text.slice(0, 60000) };
}"""

_JS_CG_COINBASE_PREMIUM = r"""async () => {
  const deadline = Date.now() + 7000;
  while (Date.now() < deadline) {
    const txt = (document.body && document.body.innerText) || '';
    if (/verify you are human|just a moment|attention required/i.test(txt.slice(0, 1500))) {
      return { blocked: true };
    }
    if (txt.includes('Current Premium') && txt.includes('Negative Streak')) break;
    await new Promise(r => setTimeout(r, 300));
  }
  const text = (document.body && document.body.innerText) ? document.body.innerText.replace(/\r/g, '') : '';
  if (/verify you are human|just a moment|attention required/i.test(text.slice(0, 1500))) {
    return { blocked: true };
  }
  return { blocked: false, url: location.href, text: text.slice(0, 8000) };
}"""


def _parse_cg_etf_overview_payload(raw: Mapping[str, Any]) -> dict[str, Any]:
    text = str(raw.get("text") or "")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    def _after(label: str) -> str | None:
        for i, ln in enumerate(lines):
            if ln == label and i + 1 < len(lines):
                return lines[i + 1]
        return None

    m_upd = re.search(r"Last update\s*:\s*([0-9]{4}-[0-9]{2}-[0-9]{2})", text)
    m_flash = re.search(r"(Crypto ETF Fund Flow Flash:.*?Trading Note:[^\n]+)", text, re.S)
    m_strong = re.search(r"Strongest month\s+([+\-$0-9.,KMB]+)\s+([0-9]{4}-[0-9]{1,2})", text)
    m_weak = re.search(r"Weakest month\s+([+\-$0-9.,KMB]+)\s+([0-9]{4}-[0-9]{1,2})", text)

    top_inst: list[dict[str, Any]] = []
    idx_inst = next((i for i, ln in enumerate(lines) if ln == "Top Institutions"), -1)
    if idx_inst >= 0:
        for i in range(idx_inst + 1, min(len(lines) - 2, idx_inst + 25), 3):
            if lines[i].startswith("Crypto ETF "):
                break
            name = lines[i]
            m_in = re.search(r"Total Net Inflow\s*:\s*([+\-$0-9.,KMB]+)", lines[i + 1])
            m_cnt = re.search(r"ETF Count\s*:\s*(\d+)", lines[i + 2])
            if m_in:
                top_inst.append({
                    "name": name,
                    "total_net_inflow_usd": _parse_usd_compact(m_in.group(1)),
                    "etf_count": int(m_cnt.group(1)) if m_cnt else 0,
                })

    asset_table: dict[str, dict[str, Any]] = {}
    tables = raw.get("tables") or []
    if len(tables) >= 2 and isinstance(tables[1], list):
        for r in tables[1][1:]:
            if len(r) < 4:
                continue
            aname = str(r[0]).strip().upper()
            sym = {"BITCOIN": "BTC", "ETHEREUM": "ETH", "SOLANA": "SOL", "XRP": "XRP", "HYPERLIQUID": "HYPE"}.get(aname, aname)
            asset_table[sym] = {
                "latest_netflow_usd": _parse_usd_compact(r[1]),
                "total_aum_usd": _parse_usd_compact(r[2]),
                "etf_count": int(re.sub(r"\D", "", str(r[3])) or 0),
            }

    return {
        "last_update": m_upd.group(1) if m_upd else None,
        "flash": re.sub(r"\s+", " ", m_flash.group(1)).strip() if m_flash else "",
        "daily_net_inflow_usd": _parse_usd_compact(_after("Crypto ETF Net Inflow")),
        "total_aum_usd": _parse_usd_compact(_after("Total Crypto ETF AUM")),
        "active_etf_count": int(re.sub(r"\D", "", _after("Number of Active Crypto ETFs") or "0") or 0),
        "active_issuer_count": int(re.sub(r"\D", "", _after("Active ETF Issuers") or "0") or 0),
        "last_week_usd": _parse_usd_compact(_after("Last Week")),
        "last_month_usd": _parse_usd_compact(_after("Last Month")),
        "last_quarter_usd": _parse_usd_compact(_after("Last Quarter")),
        "strongest_month": {"flow_usd": _parse_usd_compact(m_strong.group(1)), "month": m_strong.group(2)} if m_strong else None,
        "weakest_month": {"flow_usd": _parse_usd_compact(m_weak.group(1)), "month": m_weak.group(2)} if m_weak else None,
        "top_institutions": top_inst,
        "asset_summary_table": asset_table,
    }


def _parse_cg_etf_asset_payload(sym: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    text = str(raw.get("text") or "")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    def _after(label: str) -> str | None:
        for i, ln in enumerate(lines):
            if ln == label and i + 1 < len(lines):
                return lines[i + 1]
        return None

    m_upd = re.search(r"Last update(?:\(UTC\))?\s*:\s*([^\n]+)", text)
    tables = raw.get("tables") or []
    headers: list[str] = [str(c) for c in tables[0][0]] if (len(tables) >= 1 and tables[0]) else []
    body_rows: list[list[str]] = tables[1] if len(tables) >= 2 else []

    daily_rows: list[dict[str, Any]] = []
    cum_total_usd: float | None = None
    issuer_totals_10d: dict[str, float] = {}
    issuer_cols = headers[1:-1] if len(headers) >= 3 else []

    for r in body_rows:
        if not r:
            continue
        first = str(r[0]).strip()
        if first == "Total":
            cum_total_usd = _parse_usd_compact(r[-1])
            continue
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", first):
            tot_val = _parse_usd_compact(r[-1])
            issuers_day: dict[str, float] = {}
            for idx, col_name in enumerate(issuer_cols):
                if idx + 1 < len(r) - 1:
                    iv = _parse_usd_compact(r[idx + 1])
                    if iv is not None:
                        short_issuer = col_name.split()[0]
                        issuers_day[short_issuer] = iv
                        issuer_totals_10d[short_issuer] = round(issuer_totals_10d.get(short_issuer, 0.0) + iv, 2)
            daily_rows.append({"date": first, "total_usd": tot_val, "issuers": issuers_day})

    # Compute 1d, 2d, 5d, 10d and streak metrics across individual daily rows (ordered newest -> oldest)
    valid_daily = [d for d in daily_rows if d["total_usd"] is not None]
    latest_date = valid_daily[0]["date"] if valid_daily else None
    latest_day_usd = valid_daily[0]["total_usd"] if valid_daily else None
    prev_day_usd = valid_daily[1]["total_usd"] if len(valid_daily) >= 2 else None
    latest_2d_usd = round(sum(float(d["total_usd"]) for d in valid_daily[:2]), 2) if valid_daily else None
    flow_5d_usd = round(sum(float(d["total_usd"]) for d in valid_daily[:5]), 2) if valid_daily else None
    flow_10d_usd = round(sum(float(d["total_usd"]) for d in valid_daily[:10]), 2) if valid_daily else None

    # Active non-zero streak (positive = consecutive inflow days, negative = consecutive outflow days)
    active_streak = 0
    for d in valid_daily:
        val = float(d["total_usd"] or 0.0)
        if val == 0.0:
            continue
        sgn = 1 if val > 0 else -1
        if active_streak == 0:
            active_streak = sgn
        elif (active_streak > 0 and sgn > 0) or (active_streak < 0 and sgn < 0):
            active_streak += sgn
        else:
            break

    pos_10d = sum(1 for d in valid_daily[:10] if float(d["total_usd"] or 0.0) > 0.0)
    neg_10d = sum(1 for d in valid_daily[:10] if float(d["total_usd"] or 0.0) < 0.0)
    zero_10d = sum(1 for d in valid_daily[:10] if float(d["total_usd"] or 0.0) == 0.0)

    # 5d issuer breakdown (highlights e.g. BlackRock ETHA accumulating vs Fidelity FETH selling)
    issuer_5d: dict[str, float] = {}
    for d in valid_daily[:5]:
        for iss, iv in (d.get("issuers") or {}).items():
            issuer_5d[iss] = round(issuer_5d.get(iss, 0.0) + float(iv), 2)
    top_inflow_5d = max(issuer_5d.items(), key=lambda x: x[1], default=None)
    top_outflow_5d = min(issuer_5d.items(), key=lambda x: x[1], default=None)

    overview_funds: list[dict[str, Any]] = []
    if len(tables) >= 4:
        ov_head = [str(c) for c in (tables[2][0] if tables[2] else [])]
        for r in tables[3]:
            if len(r) < 11 or not str(r[0]).isdigit():
                continue
            overview_funds.append({
                "ticker": str(r[1]).split()[0],
                "name": str(r[2]),
                "price": str(r[3]),
                "change": str(r[4]),
                "volume_usd": _parse_usd_compact(r[5]),
                "aum_usd": _parse_usd_compact(r[9]) if len(r) > 9 else None,
                "mcap_usd": _parse_usd_compact(r[10]) if len(r) > 10 else None,
            })

    total_vol_usd = _parse_usd_compact(_after("Total Volume") or _after("Daily Trading Volume"))
    total_cap_usd = _parse_usd_compact(_after("Total Cap"))
    total_net_assets_usd = _parse_usd_compact(_after("Total Net Assets") or _after("Total AUM"))

    return {
        "sym": sym,
        "url": str(raw.get("url") or ""),
        "last_update": m_upd.group(1).strip() if m_upd else latest_date,
        "usd_mode": bool(raw.get("usdClicked")),
        "latest_day_date": latest_date,
        "latest_day_usd": latest_day_usd,
        "prev_day_usd": prev_day_usd,
        "latest_2d_usd": latest_2d_usd,
        "flow_5d_usd": flow_5d_usd,
        "flow_10d_usd": flow_10d_usd,
        "cum_total_usd": cum_total_usd,
        "total_aum_usd": total_net_assets_usd,
        "total_market_cap_usd": total_cap_usd,
        "daily_volume_usd": total_vol_usd,
        "active_streak_days": active_streak,
        "positive_days_10d": pos_10d,
        "negative_days_10d": neg_10d,
        "zero_days_10d": zero_10d,
        "issuer_5d_usd": issuer_5d,
        "top_inflow_issuer_5d": {"issuer": top_inflow_5d[0], "usd": top_inflow_5d[1]} if (top_inflow_5d and top_inflow_5d[1] > 0) else None,
        "top_outflow_issuer_5d": {"issuer": top_outflow_5d[0], "usd": top_outflow_5d[1]} if (top_outflow_5d and top_outflow_5d[1] < 0) else None,
        "recent_daily_rows": [{"date": d["date"], "total_usd": d["total_usd"]} for d in valid_daily[:30]],
        "top_funds": overview_funds[:12],
    }


def _parse_cg_coinbase_premium_payload(raw: Mapping[str, Any]) -> dict[str, Any]:
    text = str(raw.get("text") or "")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    def _pct_after(label: str) -> float | None:
        for i, ln in enumerate(lines):
            if ln == label and i + 1 < len(lines):
                return _parse_rate_pct(lines[i + 1])
        return None

    m_streak = re.search(r"Negative Streak\s+(\d+)\s*day", text, re.I)
    m_pstreak = re.search(r"Positive Streak\s+(\d+)\s*day", text, re.I)
    m_z = re.search(r"Z-Score \(1Y\)\s+([+-]?\d+(?:\.\d+)?)", text, re.I)
    return {
        "current_premium_pct": _pct_after("Current Premium"),
        "avg_30d_pct": _pct_after("30D Average"),
        "avg_1y_pct": _pct_after("1-Year Average"),
        "percentile_1y": _pct_after("1-Year Percentile"),
        "zscore_1y": float(m_z.group(1)) if m_z else None,
        "negative_streak_days": int(m_streak.group(1)) if m_streak else 0,
        "positive_streak_days": int(m_pstreak.group(1)) if m_pstreak else 0,
    }


def fetch_coinglass_etf_via_cdp(cdp_url: str = "http://127.0.0.1:9222") -> dict[str, Any]:
    """Deeply inspect CoinGlass `/etf` (all crypto asset ETF subpages + Coinbase Premium) via CDP."""
    cg_tab, tab_err = _open_or_find_cdp_tab(cdp_url, "coinglass.com/etf", COINGLASS_ETF_URL)
    if cg_tab is None:
        return {"ok": False, "reason": tab_err or "no_coinglass_tab", "assets": {}, "market": {}, "coinbase_premium": {}}

    ws_url = str(cg_tab["webSocketDebuggerUrl"])
    try:
        ov_raw = _cdp_eval_on_tab(ws_url, f"({_JS_CG_ETF_OVERVIEW})()", navigate_url=COINGLASS_ETF_URL, wait_after_nav_s=2.0, eval_timeout_s=25.0)
        if not isinstance(ov_raw, dict):
            raise RuntimeError("empty CoinGlass /etf overview payload")
        if ov_raw.get("blocked"):
            return {"ok": False, "reason": "cloudflare_challenge_visible", "assets": {}, "market": {}, "coinbase_premium": {}}
        market = _parse_cg_etf_overview_payload(ov_raw)

        slugs: list[str] = []
        for s in list(ov_raw.get("slugs") or []) + list(_CG_ETF_SLUG_TO_SYM.keys()):
            sl = str(s).lower()
            if sl in _CG_ETF_SLUG_TO_SYM and sl not in slugs:
                slugs.append(sl)

        assets_etf: dict[str, dict[str, Any]] = {}
        ov_table = market.get("asset_summary_table") or {}
        for slug in slugs:
            sym = _CG_ETF_SLUG_TO_SYM[slug]
            sub_raw = _cdp_eval_on_tab(
                ws_url,
                f"({_JS_CG_ETF_ASSET})()",
                navigate_url=f"{COINGLASS_ETF_URL}/{slug}",
                wait_after_nav_s=1.8,
                eval_timeout_s=25.0,
            )
            if not isinstance(sub_raw, dict):
                continue
            if sub_raw.get("blocked"):
                return {"ok": False, "reason": f"cloudflare_challenge_visible:{slug}", "assets": assets_etf, "market": market, "coinbase_premium": {}}
            parsed = _parse_cg_etf_asset_payload(sym, sub_raw)
            ov_row = ov_table.get(sym) or {}
            ov_aum = ov_row.get("total_aum_usd")
            if ov_aum is not None and float(ov_aum) > 0.0:
                parsed["overview_aum_usd"] = ov_aum
                if not parsed.get("total_aum_usd") or float(parsed["total_aum_usd"]) <= 0.0:
                    parsed["total_aum_usd"] = ov_aum
            elif parsed.get("total_aum_usd") is not None and float(parsed["total_aum_usd"]) <= 0.0:
                parsed["total_aum_usd"] = None
            if ov_row.get("etf_count"):
                parsed["etf_count"] = ov_row["etf_count"]
            assets_etf[sym] = parsed

        cb_prem: dict[str, Any] = {}
        try:
            cb_raw = _cdp_eval_on_tab(
                ws_url,
                f"({_JS_CG_COINBASE_PREMIUM})()",
                navigate_url=COINGLASS_CB_PREMIUM_URL,
                wait_after_nav_s=1.8,
                eval_timeout_s=20.0,
            )
            if isinstance(cb_raw, dict) and not cb_raw.get("blocked"):
                cb_prem = _parse_cg_coinbase_premium_payload(cb_raw)
        except Exception:
            pass

        # Leave CoinGlass tab restored cleanly on /etf
        try:
            _cdp_eval_on_tab(ws_url, "document.readyState", navigate_url=COINGLASS_ETF_URL, wait_after_nav_s=0.8, eval_timeout_s=12.0)
        except Exception:
            pass

        now_s = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        log.info(
            "CoinGlass ETF pull: assets=%d mkt_1d=%s mkt_5d=%s cb_prem=%s",
            len(assets_etf),
            _fmt_usd_compact(market.get("daily_net_inflow_usd")),
            _fmt_usd_compact(market.get("last_week_usd")),
            cb_prem.get("current_premium_pct"),
        )
        return {
            "ok": len(assets_etf) > 0,
            "reason": "ok" if assets_etf else "empty_etf_assets",
            "updated_at_utc": now_s,
            "market": market,
            "assets": assets_etf,
            "coinbase_premium": cb_prem,
        }
    except Exception as exc:
        return {"ok": False, "reason": f"cdp_etf_err:{exc}", "assets": {}, "market": {}, "coinbase_premium": {}}


_INFLOW_CORE_ASSETS = ("BTC", "ETH", "SOL", "XRP", "HYPE", "BNB", "XAU", "NVDA")
_INFLOW_ROTATION_FALLBACK = (
    "DOGE", "ADA", "AVAX", "LINK", "SUI", "TON", "DOT", "LTC", "UNI", "NEAR",
    "APT", "ARB", "OP", "INJ", "TIA", "ATOM", "AAVE", "ZEC", "BCH", "ETC",
    "FIL", "XLM", "TRX", "XAG", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOGL",
    "AMD", "COIN", "MSTR", "SPY", "QQQ", "SOXL",
)


_JS_CG_INFLOW_ROTATE = r"""async (coreAssets, poolAssets, rotOffset, batchSize) => {
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const bodyTxt = ((document.body && document.body.innerText) || "").slice(0, 600).toLowerCase();
  if (bodyTxt.includes("verify you are human") || (bodyTxt.includes("just a moment") && bodyTxt.length < 500)) {
    return { ok: false, reason: "cloudflare_challenge_visible", assets: {}, next_rotation_offset: rotOffset };
  }
  const inputs = Array.from(document.querySelectorAll("input.MuiAutocomplete-input"));
  const inp = inputs[1] || inputs[0];
  if (!inp) return { ok: false, reason: "no_autocomplete_input", assets: {}, next_rotation_offset: rotOffset };

  const setNativeValue = (el, val) => {
    const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value");
    if (desc && desc.set) desc.set.call(el, val);
    else el.value = val;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  };

  const openDropdown = async () => {
    const root = inp.closest(".MuiAutocomplete-root");
    const popBtn = root ? root.querySelector("button.MuiAutocomplete-popupIndicator, button[aria-label='Open']") : null;
    inp.focus();
    if (popBtn) popBtn.click();
    else {
      inp.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
      inp.click();
    }
    for (let t = 0; t < 8; t++) {
      await sleep(250);
      const found = Array.from(document.querySelectorAll("[role='option'], .MuiAutocomplete-option"))
        .map(o => (o.innerText || "").trim())
        .filter(Boolean);
      if (found.length > 0) return found;
    }
    return [];
  };

  const rawOpts = await openDropdown();
  document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
  const skipRe = /^\d+\s+(minute|hour|day|week)$/i;
  const avail = rawOpts.filter(o => o !== "Futures" && o !== "Spot" && !skipRe.test(o));
  const availSet = new Set(avail);
  if (!avail.length) {
    return { ok: false, reason: "empty_inflow_dropdown", assets: {}, next_rotation_offset: rotOffset };
  }

  const core = coreAssets.filter(s => availSet.has(s));
  const poolRaw = Array.from(new Set([...poolAssets, ...avail.slice(0, 120)]));
  const pool = poolRaw.filter(s => availSet.has(s) && !core.includes(s));
  let rotated = [];
  let nextOff = 0;
  if (pool.length) {
    const off = ((rotOffset % pool.length) + pool.length) % pool.length;
    const take = Math.min(batchSize, pool.length);
    for (let i = 0; i < take; i++) rotated.push(pool[(off + i) % pool.length]);
    nextOff = (off + rotated.length) % pool.length;
  }

  const headers = Array.from(document.querySelectorAll("table th")).map(th => (th.innerText || "").replace(/\s+/g, " ").trim().toLowerCase());
  const targets = [...core, ...rotated];
  const out = {};
  let prevSig = null;

  for (const sym of targets) {
    inp.focus();
    setNativeValue(inp, sym);
    await sleep(250);
    if (document.querySelectorAll("[role='option'], .MuiAutocomplete-option").length === 0) {
      const root = inp.closest(".MuiAutocomplete-root");
      const popBtn = root ? root.querySelector("button.MuiAutocomplete-popupIndicator, button[aria-label='Open']") : null;
      if (popBtn) popBtn.click();
      else inp.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
      await sleep(250);
    }
    const opts = Array.from(document.querySelectorAll("[role='option'], .MuiAutocomplete-option"));
    const match = opts.find(o => (o.innerText || "").trim().toUpperCase() === sym.toUpperCase());
    if (!match) {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      continue;
    }
    match.click();
    let rowVals = null;
    for (let k = 0; k < 8; k++) {
      await sleep(350);
      const trs = Array.from(document.querySelectorAll("table tbody tr")).slice(1, 3);
      if (trs.length) {
        const tds = Array.from(trs[0].querySelectorAll("td")).map(td => (td.innerText || "").replace(/\s+/g, " ").trim());
        if (tds.length >= 9 && tds[0]) {
          const sig = tds.slice(0, 6).join("|");
          if (sig !== prevSig) {
            rowVals = tds;
            prevSig = sig;
            break;
          }
        }
      }
    }
    if (rowVals) out[sym] = rowVals;
  }
  return {
    ok: Object.keys(out).length > 0,
    reason: Object.keys(out).length > 0 ? "ok" : "empty_inflow_rows",
    headers,
    rows_by_sym: out,
    core_assets: core,
    rotated_assets: rotated,
    next_rotation_offset: nextOff,
    pool_size: pool.length,
  };
}"""


def fetch_coinglass_inflow_outflow_via_cdp(
    cdp_url: str = "http://127.0.0.1:9222",
    *,
    rotation_offset: int = 0,
    batch_size: int = 10,
    catalog_symbols: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Scrape CoinGlass `/inflow-outflow-history` across core anchors + rotating catalog assets via lightweight WebSocket CDP."""
    cg_tab, tab_err = _open_or_find_cdp_tab(cdp_url, "inflow-outflow-history", COINGLASS_INFLOW_URL)
    if cg_tab is None:
        return {"ok": False, "reason": tab_err or "no_inflow_tab", "assets": {}, "next_rotation_offset": rotation_offset}

    ws_url = str(cg_tab["webSocketDebuggerUrl"])
    pool_candidates = list(dict.fromkeys([*(str(s).upper() for s in (catalog_symbols or ())), *_INFLOW_ROTATION_FALLBACK]))
    js_call = (
        f"({_JS_CG_INFLOW_ROTATE})("
        f"{json.dumps(list(_INFLOW_CORE_ASSETS))}, "
        f"{json.dumps(pool_candidates)}, "
        f"{int(rotation_offset)}, "
        f"{int(batch_size)})"
    )
    try:
        raw = _cdp_eval_on_tab(ws_url, js_call, navigate_url=COINGLASS_INFLOW_URL, wait_after_nav_s=3.0, eval_timeout_s=60.0)
        if not isinstance(raw, dict):
            return {"ok": False, "reason": "empty_inflow_payload", "assets": {}, "next_rotation_offset": rotation_offset}
        if not raw.get("ok"):
            return {
                "ok": False,
                "reason": str(raw.get("reason") or "inflow_failed"),
                "assets": {},
                "next_rotation_offset": int(raw.get("next_rotation_offset") or rotation_offset),
            }

        headers = [str(h).lower() for h in (raw.get("headers") or [])]
        col_map = {h: idx for idx, h in enumerate(headers)}
        rows_by_sym = raw.get("rows_by_sym") or {}
        assets_out: dict[str, dict[str, Any]] = {}
        for sym, row_vals in rows_by_sym.items():
            if not isinstance(row_vals, list) or not row_vals:
                continue

            def _col_usd(name: str) -> float | None:
                c_idx = col_map.get(name)
                if c_idx is None or c_idx >= len(row_vals):
                    return None
                return _parse_usd_compact(row_vals[c_idx])

            f1h = _col_usd("1 hour")
            f4h = _col_usd("4 hour")
            f24h = _col_usd("24 hour")
            f3d = _col_usd("3 day")
            f7d = _col_usd("7 day")
            f30d = _col_usd("30 day")
            if f24h is not None and f7d is not None:
                flow_bias = "INFLOW" if (f24h > 0 and f7d > 0) else ("OUTFLOW" if (f24h < 0 and f7d < 0) else "MIXED")
            else:
                flow_bias = "UNKNOWN"
            assets_out[sym] = {
                "time": row_vals[0],
                "1h_usd": f1h,
                "4h_usd": f4h,
                "24h_usd": f24h,
                "3d_usd": f3d,
                "7d_usd": f7d,
                "30d_usd": f30d,
                "flow_bias": flow_bias,
            }

        now_s = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        core = list(raw.get("core_assets") or [])
        rotated = list(raw.get("rotated_assets") or [])
        next_off = int(raw.get("next_rotation_offset") or 0)
        pool_sz = int(raw.get("pool_size") or 0)
        log.info(
            "CoinGlass Inflow/Outflow pull: assets=%d core=%d rotated=%d next_off=%d/%d",
            len(assets_out), len(core), len(rotated), next_off, pool_sz,
        )
        return {
            "ok": len(assets_out) > 0,
            "reason": "ok" if assets_out else "empty_inflow_rows",
            "updated_at_utc": now_s,
            "assets": assets_out,
            "core_assets": core,
            "rotated_assets": rotated,
            "next_rotation_offset": next_off,
            "pool_size": pool_sz,
        }
    except Exception as exc:
        return {"ok": False, "reason": f"cdp_inflow_err:{exc}", "assets": {}, "next_rotation_offset": rotation_offset}


_JS_X_HOME_FEED = r"""async (targetPosts = 115) => {
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const checkBlocked = () => {
    const lower = ((document.body && document.body.innerText) || "").toLowerCase();
    return (
      lower.includes("authenticate your account") ||
      lower.includes("verify you are human") ||
      lower.includes("are you a robot") ||
      lower.includes("unusual login activity") ||
      lower.includes("sign in to x") ||
      !!document.querySelector('iframe[src*="arkose"], iframe[src*="captcha"], iframe[src*="turnstile"]')
    );
  };

  for (let w = 0; w < 20; w++) {
    if (checkBlocked()) return { blocked: true, posts: [], scrolledSteps: 0 };
    if (document.querySelector('[role="tab"]') || document.querySelector('article[data-testid="tweet"]')) break;
    await sleep(500);
  }
  if (checkBlocked()) return { blocked: true, posts: [], scrolledSteps: 0 };

  const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
  const folTab = tabs.find(el => /^following$/i.test((el.innerText || "").trim()));
  if (folTab && folTab.getAttribute("aria-selected") !== "true") {
    folTab.click();
    await sleep(1800);
  }
  window.scrollTo(0, 0);
  await sleep(600);

  const showNewBtn = Array.from(document.querySelectorAll('[role="button"]')).find(el =>
    /^show \d+ posts?$/i.test((el.innerText || "").trim())
  );
  if (showNewBtn) {
    showNewBtn.click();
    await sleep(800);
  }

  for (let w = 0; w < 12; w++) {
    if (document.querySelector('article[data-testid="tweet"]')) break;
    await sleep(500);
  }

  const seen = new Set();
  const posts = [];
  const collectVisible = () => {
    let added = 0;
    const cards = Array.from(document.querySelectorAll('article[data-testid="tweet"]'));
    for (const card of cards) {
      const cardText = card.innerText || "";
      if (/\nAd\n|^Ad$/m.test(cardText)) continue;
      const tEl = card.querySelector("time[datetime]");
      const iso = tEl ? (tEl.getAttribute("datetime") || "") : "";
      const statusLink = card.querySelector('a[href*="/status/"]');
      const href = statusLink ? (statusLink.getAttribute("href") || "") : "";
      const mStatus = href.match(/^\/([A-Za-z0-9_]+)\/status\/(\d+)/);
      let handle = mStatus ? mStatus[1] : "";
      if (!handle) {
        const uLink = card.querySelector('[data-testid="User-Name"] a[href^="/"]');
        const uHref = uLink ? (uLink.getAttribute("href") || "") : "";
        handle = uHref.replace(/^\//, "").split("/")[0] || "";
      }
      const statusId = mStatus ? mStatus[2] : "";
      const bodyEls = Array.from(card.querySelectorAll('[data-testid="tweetText"]'));
      const text = bodyEls.map(el => (el.innerText || "").trim()).filter(Boolean).join(" | ");
      if (!handle || !text) continue;
      const key = statusId || `${handle}:${iso}:${text.slice(0, 60)}`;
      if (seen.has(key)) continue;
      seen.add(key);
      posts.push({ id: statusId || key, handle, iso, text });
      added++;
    }
    return added;
  };

  let scrolledSteps = 0;
  let noNew = 0;
  for (let step = 0; step < 85; step++) {
    if (checkBlocked()) break;
    const added = collectVisible();
    noNew = added > 0 ? 0 : (noNew + 1);
    if (posts.length >= targetPosts || noNew >= 8) break;
    window.scrollBy(0, Math.max(850, Math.floor(window.innerHeight * 0.9)));
    scrolledSteps++;
    await sleep(650);
  }
  collectVisible();
  window.scrollTo(0, 0);

  return {
    blocked: false,
    url: location.href,
    followingSelected: folTab ? folTab.getAttribute("aria-selected") === "true" : null,
    scrolledSteps,
    posts,
  };
}"""


def _parse_x_feed_payload(
    raw: Mapping[str, Any] | None,
    *,
    now_ts: int | None = None,
    max_posts: int = 120,
    max_age_sec: int = 7 * 86400,
) -> dict[str, Any]:
    """Normalize extracted X timeline posts into clean timestamp-bounded records."""
    now_i = int(now_ts if now_ts is not None else time.time())
    if not isinstance(raw, Mapping):
        return {"ok": False, "reason": "empty_x_payload", "posts": [], "handles_seen": []}
    if raw.get("blocked"):
        return {"ok": False, "reason": "x_challenge_or_login_required", "posts": [], "handles_seen": []}
    curated = {h.lower(): h for h in X_NARRATIVE_HANDLES}
    clean_posts: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    handles_seen: list[str] = []
    seen_h: set[str] = set()
    for p in raw.get("posts") or []:
        if not isinstance(p, Mapping):
            continue
        handle = str(p.get("handle") or "").strip().lstrip("@")
        text = _clean_text(p.get("text"))
        iso = str(p.get("iso") or "").strip()
        pid = str(p.get("id") or "").strip()
        if not handle or not text or len(text) < 8:
            continue
        ts = 0
        if iso:
            try:
                ts = int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())
            except ValueError:
                ts = 0
        elif isinstance(p.get("ts"), (int, float)):
            ts = int(p["ts"])
        if ts <= 0 or ts > now_i + 60 or (now_i - ts) > max_age_sec:
            continue
        dedupe_k = pid or f"{handle.lower()}:{ts}:{text[:50]}"
        if dedupe_k in seen_ids:
            continue
        seen_ids.add(dedupe_k)
        hl_low = handle.lower()
        if hl_low not in seen_h:
            seen_h.add(hl_low)
            handles_seen.append(curated.get(hl_low, handle))
        clean_posts.append({
            "id": dedupe_k,
            "handle": curated.get(hl_low, handle),
            "curated": hl_low in curated,
            "ts": ts,
            "iso": iso or datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds"),
            "text": text[:600],
        })
        if len(clean_posts) >= max_posts:
            break
    clean_posts.sort(key=lambda x: int(x["ts"]), reverse=True)
    return {
        "ok": len(clean_posts) > 0,
        "reason": "ok" if clean_posts else "empty_x_posts",
        "posts": clean_posts,
        "handles_seen": handles_seen,
    }


def fetch_x_feed_via_cdp(
    cdp_url: str = "http://127.0.0.1:9222",
    *,
    max_posts: int = 240,
    reload_page: bool = True,
) -> dict[str, Any]:
    """Pull X Following timeline AND batched live handle search queries across all X_NARRATIVE_HANDLES via CDP."""
    import urllib.parse

    x_tab, tab_err = _open_or_find_cdp_tab(cdp_url, "x.com", X_HOME_URL, exclude_substr="/i/grok")
    if x_tab is None:
        return {"ok": False, "reason": tab_err or "no_x_tab", "posts": [], "handles_seen": []}

    ws_url = str(x_tab["webSocketDebuggerUrl"])
    merged_posts: list[dict[str, Any]] = []
    total_scrolls = 0
    any_blocked = False
    search_batches = [
        X_NARRATIVE_HANDLES[i : i + 10]
        for i in range(0, len(X_NARRATIVE_HANDLES), 10)
    ]

    try:
        # 1. Live curated-handle search batches (immune to Home Following virtual-scroll truncation)
        for batch in search_batches:
            q_expr = " OR ".join(f"from:{h}" for h in batch)
            search_url = f"https://x.com/search?q={urllib.parse.quote(f'({q_expr})')}&src=typed_query&f=live"
            raw_b = _cdp_eval_on_tab(
                ws_url,
                f"({_JS_X_HOME_FEED})(60)",
                navigate_url=search_url,
                reload_page=False,
                wait_after_nav_s=2.8,
                eval_timeout_s=50.0,
            )
            if isinstance(raw_b, Mapping):
                if raw_b.get("blocked"):
                    any_blocked = True
                total_scrolls += int(raw_b.get("scrolledSteps") or 0)
                merged_posts.extend(raw_b.get("posts") or [])

        # 2. Also refresh Home Following timeline and merge
        raw_home = _cdp_eval_on_tab(
            ws_url,
            f"({_JS_X_HOME_FEED})({int(max(80, max_posts // 2))})",
            navigate_url=X_HOME_URL,
            reload_page=reload_page,
            wait_after_nav_s=2.5,
            eval_timeout_s=60.0,
        )
        if isinstance(raw_home, Mapping):
            if raw_home.get("blocked"):
                any_blocked = True
            total_scrolls += int(raw_home.get("scrolledSteps") or 0)
            merged_posts.extend(raw_home.get("posts") or [])

        parsed = _parse_x_feed_payload(
            {"blocked": any_blocked and not merged_posts, "posts": merged_posts},
            max_posts=max_posts,
        )
        parsed["updated_at_utc"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        parsed["scrolled_steps"] = total_scrolls
        log.info(
            "X timeline+search pull: ok=%s reason=%s posts=%d handles=%d scrolls=%d batches=%d",
            parsed.get("ok"),
            parsed.get("reason"),
            len(parsed.get("posts") or []),
            len(parsed.get("handles_seen") or []),
            parsed["scrolled_steps"],
            len(search_batches),
        )
        return parsed
    except Exception as exc:
        return {"ok": False, "reason": f"cdp_x_err:{exc}", "posts": [], "handles_seen": []}


def fetch_macro_quotes() -> dict[str, float]:
    """Fetch latest DXY, US10Y, VIX, metals, energy, EM/G10 FX, global indices & equities (Yahoo) + BTC (Binance)."""
    from concurrent.futures import ThreadPoolExecutor

    symbols = (
        ("dxy", "DX-Y.NYB"),
        ("us10y", "^TNX"),
        ("vix", "^VIX"),
        ("btc_yf", "BTC-USD"),
        ("xau", "GC=F"),
        ("xag", "SI=F"),
        ("wti", "CL=F"),
        ("bz", "BZ=F"),
        ("gld", "GLD"),
        ("slv", "SLV"),
        ("spy", "SPY"),
        ("qqq", "QQQ"),
        ("dji", "^DJI"),
        ("rut", "^RUT"),
        ("dax", "^GDAXI"),
        ("ftse", "^FTSE"),
        ("cac", "^FCHI"),
        ("asx", "^AXJO"),
        ("smi", "^SSMI"),
        ("stoxx", "^STOXX50E"),
        ("aex", "^AEX"),
        ("hsi", "^HSI"),
        ("n225", "^N225"),
        ("fxi", "FXI"),
        ("usdcnh", "CNH=X"),
        ("usdsgd", "SGD=X"),
        ("usdmxn", "MXN=X"),
        ("aapl", "AAPL"),
        ("msft", "MSFT"),
        ("nvda", "NVDA"),
        ("googl", "GOOGL"),
        ("amzn", "AMZN"),
        ("meta", "META"),
        ("tsla", "TSLA"),
        ("amd", "AMD"),
        ("baba", "BABA"),
        ("mc", "MC.PA"),
        ("mbg", "MBG.DE"),
        ("ads", "ADS.DE"),
        ("bayn", "BAYN.DE"),
    )

    def _pull_one(item: tuple[str, str]) -> dict[str, float]:
        k, tk = item
        res: dict[str, float] = {}
        try:
            u = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(tk)}?range=10d&interval=1d"
            req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
            j = json.loads(urllib.request.urlopen(req, timeout=8).read().decode("utf-8"))
            result = j["chart"]["result"][0]
            now = time.time()
            closes = [
                float(close) for stamp, close in zip(result["timestamp"], result["indicators"]["quote"][0]["close"])
                if close is not None and math.isfinite(float(close)) and float(close) > 0 and 0 < float(stamp) <= now
            ]
            observed_at = float(result.get("meta", {}).get("regularMarketTime") or 0)
            if not _fresh_observation(observed_at, now, 96 * 3600):
                return res
            if closes:
                res[k] = round(closes[-1], 4)
                if k not in ("dxy", "us10y", "vix"):
                    if len(closes) >= 2 and closes[-2] > 0:
                        res[f"{k}_1d_pct"] = round((closes[-1] / closes[-2] - 1.0) * 100.0, 2)
                    if len(closes) >= 6:
                        res[f"{k}_5d_pct"] = round((closes[-1] / closes[-6] - 1.0) * 100.0, 2)
        except Exception:
            pass
        return res

    out: dict[str, float] = {}
    with ThreadPoolExecutor(max_workers=12) as pool:
        for partial in pool.map(_pull_one, symbols):
            out.update(partial)
    btc_yf = out.pop("btc_yf", None)
    out.pop("btc_yf_1d_pct", None)
    out.pop("btc_yf_5d_pct", None)
    for u_btc, ts_key, px_key in (
        ("https://fapi.binance.com/fapi/v1/ticker/price?symbol=BTCUSDT", "time", "price"),
        ("https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT", None, "price"),
        ("http://127.0.0.1:3057/api/liq/live?sym=BTC", None, "lastPrice"),
    ):
        if "btc" in out:
            break
        try:
            j_b = json.loads(urllib.request.urlopen(u_btc, timeout=6).read().decode("utf-8"))
            if ts_key and ts_key in j_b:
                if not _fresh_observation(float(j_b[ts_key]) / 1000, time.time(), 300):
                    continue
            price = float(j_b[px_key])
            if math.isfinite(price) and price > 0.0:
                out["btc"] = round(price, 2)
        except Exception:
            continue
    if "btc" not in out and isinstance(btc_yf, (int, float)) and math.isfinite(float(btc_yf)) and float(btc_yf) > 0.0:
        out["btc"] = round(float(btc_yf), 2)
    return out


def _score_text_themes(
    articles: list[Mapping[str, Any]],
    now_ts: int,
    *,
    skip_labels: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Read full article text (`title + ff_copy + external_text + preview`) to score macro drivers."""
    # Theme patterns: (bucket, direction (+1 bullish/hawkish for bucket, -1 bearish/dovish), regex, label, weight)
    rules: list[tuple[str, int, re.Pattern[str], str, float]] = [
        # USD / Fed
        ("USD", +1, re.compile(r"(?:fed|warsh|kashkari|cook|waller|goolsbee|mester|fomc|federal reserve).{0,100}(?:more hikes?|not enough|hawkish|rate hike|raise interest rates|tightening|appropriately hawkish|inflation.{0,30}worse|resolute|2027|dollar rally)", re.I), "Fed hawkish/more-hikes guidance", 2.0),
        ("USD", +1, re.compile(r"(?:hot cpi|core cpi|strong us jobs|blowout nfp|yields? rise|rate-hike economy|dollar rose for a|dollar rally extends)", re.I), "US inflation/growth/USD trend resilience", 1.5),
        ("USD", +1, re.compile(r"(?:core ppi.{0,40}(?:0\.4%|hotter|beat)|sticky core|producer price.{0,50}(?:remain|stay).{0,25}(?:high|elevated)|empire state.{0,40}15\.9)", re.I), "Sticky US Core PPI / solid factory expansion", 1.5),
        ("USD", -1, re.compile(r"(?:fed|fomc|warsh).{0,90}(?:rate cut|dovish pivot|pause hikes?|losing control of the yield curve|stalls|cut \d+,\d+ jobs)", re.I), "Fed dovish/US labor slowdown", 1.6),
        # EUR / ECB
        ("EUR", +1, re.compile(r"(?:ecb|lagarde|de cos).{0,90}(?:telegraphed a rate hike|rate hike next week|25\s*bp hike to 2\.75%|supply shocks?.{0,30}larger|cannot renounce|to hike)", re.I), "ECB Dec 17 25bp hike telegraphed", 1.8),
        ("EUR", +1, re.compile(r"(?:wunsch|simkus|kaasik|german\s+producer\s+prices|ecb).{0,90}(?:more tightening may be needed|slowly than expected|last for longer|8\.5%\s+compared|strongest year-on-year|2\.90%|25-bp hike|quarter-point hike)", re.I), "ECB 2.90% hike / Wunsch-Simkus hawkish & German PPI +8.5%", 2.0),
        ("EUR", -1, re.compile(r"(?:euro\s*zone inflation eases|french.{0,30}cpi.{0,30}fell|italy.{0,30}slow lane|last hike in the cycle|europe doesn't need to follow|sharper manufacturing decline)", re.I), "EZ cooling inflation / last-hike / weak industry", 1.7),
        ("EUR", -1, re.compile(r"(?:1\.08 may cap|rehn.{0,90}too much uncertainty|cap rallies|too much uncertainty to comment on hikes)", re.I), "ECB Rehn caution / 1.08 resistance cap", 1.7),
        # GBP / BoE
        ("GBP", +1, re.compile(r"(?:boe|bank of england|mpc|standard chartered|ubs).{0,90}(?:raise interest rates next week|25-basis-point hike|more hikes?|inflation attitudes.{0,40}up|rises to year high|to hike)", re.I), "BoE Dec 17 hike consensus & rising inflation expectations", 2.0),
        ("GBP", -1, re.compile(r"(?:uk economy.{0,40}flatline|zero growth|services sector contracted|sterling.{0,40}lost|pound still fall|uk unemployment ticks up|average earnings.{0,30}3\.3)", re.I), "UK GDP/labor softening & sterling weakness", 1.8),
        ("GBP", -1, re.compile(r"(?:bank of england|boe|mpc|bailey).{0,90}(?:surprised markets.{0,40}holding|holding rates at 4\.00%|4-0-5|5-4 majority|favoured waiting|hold now)|sterling fell 1%", re.I), "BoE Dec 17 4.00% hold surprise (4-0-5) & Sterling -1%", 2.5),
        ("GBP", -1, re.compile(r"(?:gfk.{0,40}-?22|uk consumer morale unchanged|uk retail sales.{0,40}0\.1%)", re.I), "UK consumer morale (-22) & sluggish retail sales", 1.5),
        # JPY / BoJ / MoF
        ("JPY", +1, re.compile(r"(?:katayama|japan officials?|mof|finance minister|verbal intervention).{0,90}(?:intervention|verbal warning|not hesitate|mid-160s|undervalued|cautioned|us support)", re.I), "MoF/Katayama JPY verbal intervention threat", 2.2),
        ("JPY", +1, re.compile(r"(?:boj|bank of japan|ueda|japan.{0,30}wholesale inflation).{0,100}(?:december rate hike|december 18|1\.5 percent|broadening wage gains|further interest-rate hikes|upside risks|case for further interest rate hikes)", re.I), "BoJ wage/wholesale inflation Dec 18 hike signal", 2.0),
        ("JPY", +1, re.compile(r"(?:boj|bank of japan).{0,90}(?:31-year high|7-2 majority|pushing up borrowing costs|raised interest rates|hiked?.{0,30}1\.50%)", re.I), "BoJ Dec 18 7-2 hike to 1.50% (31-yr high)", 2.1),
        ("JPY", -1, re.compile(r"(?:yen is the weakest|jpy.{0,30}new lows|lowest level since the july)", re.I), "Spot JPY carry weakness", 1.3),
        ("JPY", -1, re.compile(r"(?:boj|ueda).{0,90}(?:failed to offer a firm timeline|leaving the yen flat|yen yawns|giving up on the yen)|(?:magnitude 7\.2|m7\.2).{0,50}(?:earthquake|hokkaido)", re.I), "BoJ vague 2027 timeline (yen flat) & Hokkaido M7.2 quake", 2.0),
        # CHF / SNB
        ("CHF", -1, re.compile(r"(?:snb|swiss national bank).{0,90}(?:unchanged at 0%|0\.00%|deflation)", re.I), "SNB 0.00% zero-rate hold + low inflation", 2.0),
        # AUD / RBA
        ("AUD", +1, re.compile(r"(?:rba|bullock).{0,90}(?:unsure if policy is sufficiently restrictive|tilted to the upside|inflation rises more than expected)", re.I), "RBA upside inflation warning", 1.6),
        ("AUD", -1, re.compile(r"(?:australia keeps rates.{0,40}pausing|rba.{0,40}paus|unemployment rate surges to 4\.9|growth slows.{0,40}1\.9%|aud/usd bears)", re.I), "RBA Dec 8 pause + slowing AU growth/jobs", 2.0),
        # CAD / BoC
        ("CAD", +1, re.compile(r"(?:boc|bank of canada|macklem).{0,90}(?:raises key interest rate|second time in a row|rate hike|behind|trade deal)", re.I), "BoC back-to-back hike to 2.75% & strong Nov jobs", 2.1),
        ("CAD", +1, re.compile(r"(?:oil-supported canadian dollar|crude.{0,50}support.{0,30}canadian dollar)", re.I), "Oil-supported CAD strength", 1.9),
        ("CAD", -1, re.compile(r"(?:canadian household net wealth dips|canada.{0,30}gdp.{0,30}weaker)", re.I), "CAD Sep GDP / household wealth drag", 1.4),
        ("CAD", -1, re.compile(r"canada retail trade.{0,60}-?1\.0%|retail sales decreased 1\.0%.{0,60}(?:subsectors|motor vehicle)", re.I), "Canada Oct retail sales -1.0% miss", 2.1),
        # NZD / RBNZ
        ("NZD", +1, re.compile(r"(?:rbnz|new zealand central bank).{0,90}(?:raises cash rate.{0,30}3\.0%|flags further hikes|short squeeze)", re.I), "RBNZ Dec 9 hike to 3.00%", 1.9),
        ("NZD", -1, re.compile(r"(?:conway|silk|rbnz).{0,90}(?:not starting an aggressive|measured rise|forecast, not a guarantee|jobless rate rises to 5\.7)", re.I), "RBNZ Conway measured-pace pushback & 5.7% UER", 2.0),
        # XAU / XAG
        ("METALS", -1, re.compile(r"(?:gold|silver|xau|xag).{0,90}(?:pressure|rout|dives|worst year|decline|weighs|slump|headwind|real yields weigh|tough week|fade-the-short-term-rally|fed.{0,30}limit|loses its shine)", re.I), "Hawkish Fed / real yields / strong USD pressuring metals", 2.0),
        ("METALS", -1, re.compile(r"(?:australia.{0,50}sale.{0,60}gold|chipped away at its gold|central bank.{0,40}gold.{0,30}sale)", re.I), "Central bank gold reserve sale headwind (RBA 36t)", 1.7),
        ("METALS", +1, re.compile(r"(?:iran.{0,80}(?:naval blockade|escalation|strait of hormuz|attacks on ships)|(?:gold|silver|xau|xag).{0,50}(?:defies|safe.?haven|breakout|surge|rally))", re.I), "Hormuz escalation / resilient gold bid", 1.5),
        # CRYPTO
        ("CRYPTO", -1, re.compile(r"(?:bitcoin|btc|ether|eth|crypto|solana|xrp|xlm|stellar).{0,90}(?:tighter financial conditions|risk-off|outflows?|bleed|slump|hawkish fed|tariff)", re.I), "Tight liquidity / risk-off / ETF outflow drag", 1.9),
        ("CRYPTO", +1, re.compile(r"(?:bitcoin|btc|ether|eth|crypto|solana|xrp|xlm|stellar).{0,90}(?:etf inflows? surge|accumulation|breakout|all-time high|fed pivot|rate cut)", re.I), "Crypto ETF/liquidity tailwind", 1.8),
        # ENERGY (CL WTI / BZ Brent)
        ("ENERGY", +1, re.compile(r"(?:oil|crude|brent|wti|opec|saudi|iran).{0,100}(?:hormuz|blockade|mines?|tanker|output cut|cuts? output|supply disruption|slashed output|drawdown)", re.I), "Middle East / Hormuz supply disruption & Saudi output cuts", 2.0),
        ("ENERGY", -1, re.compile(r"(?:oil|crude|brent|wti|iea|opec).{0,100}(?:surplus|oversupply|glut|demand slowdown|slowing demand|selling price|osp cut|weak.{0,25}growth|recession)", re.I), "IEA supply surplus & macro industrial demand drag", 1.9),
        # CHINA / CNH
        ("CNH", +1, re.compile(r"(?:xi.{0,40}trump|china.{0,50}(?:stimulus|consensus|fixing stronger|resilient)|pboc.{0,40}(?:support|defend))", re.I), "Xi-Trump consensus / PBOC defense / stimulus support", 1.8),
        ("CNH", -1, re.compile(r"(?:china.{0,60}(?:retail.{0,30}slow|deflation|property|weak|tariff|fixing weaker)|yuan.{0,40}weaker)", re.I), "China retail/macro softness & softer PBOC fixing", 1.8),
    ]

    buckets: dict[str, dict[str, Any]] = {}
    for b in (*_G8_CURRENCIES, "METALS", "CRYPTO", "ENERGY", "CNH"):
        buckets[b] = {"bull": 0.0, "bear": 0.0, "hits": [], "articles_matched": 0}

    for art in articles:
        ts = int(art.get("ts") or 0)
        if ts > now_ts:
            continue
        age_days = (now_ts - ts) / 86400.0 if ts > 0 else 7.0
        if age_days > 45.0:
            continue
        decay = 2.0 if age_days <= 3.0 else (1.5 if age_days <= 7.0 else (1.0 if age_days <= 14.0 else 0.5))
        title = _clean_text(art.get("title"))
        body = " ".join(
            x for x in (
                title,
                _clean_text(art.get("ff_copy")),
                _clean_text(art.get("ff_quote")),
                _clean_text(art.get("external_text")),
                _clean_text(art.get("preview")),
            ) if x
        )
        if not body:
            continue
        matched_this: set[str] = set()
        seen_labels: set[tuple[str, str]] = set()
        for bucket, sign, pat, label, base_w in rules:
            if skip_labels and label in skip_labels:
                continue
            if (bucket, label) in seen_labels:
                continue
            if pat.search(body):
                seen_labels.add((bucket, label))
                matched_this.add(bucket)
                pts = round(base_w * decay, 2)
                if sign > 0:
                    buckets[bucket]["bull"] = round(buckets[bucket]["bull"] + pts, 2)
                else:
                    buckets[bucket]["bear"] = round(buckets[bucket]["bear"] + pts, 2)
                if len(buckets[bucket]["hits"]) < 6:
                    buckets[bucket]["hits"].append({
                        "id": str(art.get("id") or ""),
                        "date": datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d") if ts else "",
                        "sign": "+" if sign > 0 else "-",
                        "label": label,
                        "title": title[:110],
                        "weight": pts,
                    })
        for b in matched_this:
            buckets[b]["articles_matched"] += 1
    return buckets


def _build_upcoming_catalysts(upcoming_events: list[Mapping[str, Any]], now_ts: int) -> dict[str, list[str]]:
    by_ccy: dict[str, list[str]] = {}
    for ev in sorted(upcoming_events, key=lambda x: int(x.get("dateline") or 0)):
        if str(ev.get("impact") or "") != "high":
            continue
        ts = int(ev.get("dateline") or 0)
        if ts <= now_ts:
            continue
        ccy = str(ev.get("ccy") or "").upper()
        if not ccy:
            continue
        ds = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%b %d %H:%MZ")
        fc = f" (fc {ev.get('forecast')})" if ev.get("forecast") else ""
        entry = f"{ccy} {_clean_text(ev.get('name'))}{fc} [{ds}]"
        lst = by_ccy.setdefault(ccy, [])
        if len(lst) < 3:
            lst.append(entry)
    return by_ccy


# Absolute crypto regime thresholds (BTC $, VIX, Fed %, DXY). Defaults preserve the
# historical calibration; override per-deployment via macro_narrative.json:
#   {"macro_state": {"regime_thresholds": {"btc_bull": 95000.0, "btc_bear": 92000.0, ...}}}
# AUDIT NOTE (ed0dfb1 review): absolute BTC levels silently mis-calibrate as price
# drifts far from the 48.5k-50k band — recalibrate to the live regime or replace with
# momentum-relative gates before trusting the crypto narrative output.
_CRYPTO_REGIME_DEFAULTS: dict[str, float] = {
    "btc_bull": 50000.0,
    "btc_bear": 48500.0,
    "vix_calm": 19.0,
    "vix_riskoff": 21.0,
    "usd_r_dovish": 3.75,
    "usd_r_hawkish": 4.00,
    "dxy_soft": 103.5,
    "dxy_strong": 104.5,
    "dxy_long_cap": 104.0,
}


def _crypto_regime_levels(cfg: Mapping[str, Any] | None) -> dict[str, float]:
    """Merge `macro_state.regime_thresholds` overrides onto the crypto regime defaults."""
    overrides: dict[str, float] = {}
    try:
        ms = cfg.get("macro_state") if isinstance(cfg, Mapping) else None
        if isinstance(ms, Mapping):
            ov = ms.get("regime_thresholds")
            if isinstance(ov, Mapping):
                overrides = {
                    str(k): float(v)
                    for k, v in ov.items()
                    if k in _CRYPTO_REGIME_DEFAULTS and isinstance(v, (int, float)) and not isinstance(v, bool)
                }
    except Exception:
        overrides = {}
    return {**_CRYPTO_REGIME_DEFAULTS, **overrides}


def _score_crypto_with_etf(
    sym: str,
    *,
    btc: float,
    vix: float,
    usd_r: float,
    dxy: float,
    cry_art: Mapping[str, Any],
    sym_etf: Mapping[str, Any] | None,
    mkt_etf: Mapping[str, Any] | None,
    cb_prem: Mapping[str, Any] | None,
    dxy_strong: bool | None = None,
    vix_riskoff: bool | None = None,
    levels: Mapping[str, float] | None = None,
) -> tuple[str, str, float, dict[str, Any]]:
    """Fuse macro liquidity regime, CoinGlass ETF multi-horizon flows (% AUM), and Coinbase Premium."""
    lv = dict(_CRYPTO_REGIME_DEFAULTS if levels is None else levels)
    eff_dxy_strong = (dxy >= lv["dxy_strong"]) if dxy_strong is None else bool(dxy_strong)
    eff_vix_riskoff = (vix >= lv["vix_riskoff"]) if vix_riskoff is None else bool(vix_riskoff)
    macro_bull = (
        float(cry_art.get("bull", 0.0)) * 0.25
        + (4.0 if btc >= lv["btc_bull"] else 0.0)
        + (2.5 if vix < lv["vix_calm"] else 0.0)
        + (1.5 if usd_r < lv["usd_r_dovish"] else 0.0)
        + (1.0 if dxy < lv["dxy_soft"] else 0.0)
    )
    macro_bear = (
        min(3.5, float(cry_art.get("bear", 0.0)) * 0.25)
        + (3.5 if btc < lv["btc_bear"] else 0.0)
        + (3.0 if eff_vix_riskoff else 0.0)
        + (2.5 if usd_r >= lv["usd_r_hawkish"] else 0.0)
        + (0.8 if eff_dxy_strong else 0.0)
    )

    etf_bull = 0.0
    etf_bear = 0.0
    ev: dict[str, Any] = {
        "macro_bull": round(macro_bull, 2),
        "macro_bear": round(macro_bear, 2),
    }

    has_etf = isinstance(sym_etf, Mapping) and (
        sym_etf.get("flow_5d_usd") is not None
        or sym_etf.get("flow_10d_usd") is not None
        or sym_etf.get("latest_day_usd") is not None
    )
    etf_frag = ""

    if has_etf and isinstance(sym_etf, Mapping):
        aum = float(sym_etf.get("total_aum_usd") or 0.0)
        mcap = float(sym_etf.get("total_market_cap_usd") or 0.0)
        base_cap = aum if aum > 0 else mcap
        if base_cap <= 0:
            base_cap = 1e9

        f1 = sym_etf.get("latest_day_usd")
        f2 = sym_etf.get("latest_2d_usd")
        f5 = sym_etf.get("flow_5d_usd")
        f10 = sym_etf.get("flow_10d_usd")
        fcum = sym_etf.get("cum_total_usd")

        pct1 = (float(f1) / base_cap * 100.0) if f1 is not None else 0.0
        pct2 = (float(f2) / base_cap * 100.0) if f2 is not None else 0.0
        pct5 = (float(f5) / base_cap * 100.0) if f5 is not None else 0.0
        pct10 = (float(f10) / base_cap * 100.0) if f10 is not None else 0.0

        if f1 is not None:
            fv1 = float(f1)
            if fv1 > 0 and (pct1 >= 0.05 or fv1 >= 20e6):
                etf_bull += min(2.0, max(0.5, pct1 * 2.5))
            elif fv1 < 0 and (pct1 <= -0.05 or fv1 <= -20e6):
                etf_bear += min(2.0, max(0.5, abs(pct1) * 2.5))

        if f2 is not None:
            fv2 = float(f2)
            if fv2 >= 100e6 or pct2 >= 0.15:
                etf_bull += 0.8
            elif fv2 <= -100e6 or pct2 <= -0.15:
                etf_bear += 0.8

        if f5 is not None:
            fv5 = float(f5)
            if fv5 > 0 and (pct5 >= 0.15 or fv5 >= 50e6):
                etf_bull += min(2.5, max(0.5, pct5 * 1.6))
            elif fv5 < 0 and (pct5 <= -0.10 or fv5 <= -10e6):
                etf_bear += min(2.5, max(0.6, abs(pct5) * 1.6))

        if f10 is not None:
            fv10 = float(f10)
            if fv10 > 0 and (pct10 >= 0.25 or fv10 >= 100e6):
                etf_bull += min(2.5, max(0.6, pct10 * 1.1))
            elif fv10 < 0 and (pct10 <= -0.20 or fv10 <= -15e6):
                etf_bear += min(2.5, max(0.6, abs(pct10) * 1.1))

        # Young staking/spot ETFs whose net cumulative launch flow is negative retain launch overhang
        if fcum is not None and float(fcum) <= -2e6 and float(fcum) / base_cap <= -0.005:
            etf_bear += 0.6

        mkt_1m = float((mkt_etf or {}).get("last_month_usd") or 0.0)
        if mkt_1m <= -1e9:
            etf_bear += 1.0
        elif mkt_1m >= 1e9:
            etf_bull += 1.0

        neg_streak = int((cb_prem or {}).get("negative_streak_days") or 0)
        pos_streak = int((cb_prem or {}).get("positive_streak_days") or 0)
        cb_30d = (cb_prem or {}).get("avg_30d_pct")
        cb_cur = (cb_prem or {}).get("current_premium_pct")
        cb_sizing_cue = "NEUTRAL"
        if neg_streak >= 14 or (cb_30d is not None and float(cb_30d) <= -0.05):
            etf_bear += 1.2
            cb_sizing_cue = "REDUCE_LONG_BIAS_SIZE"
        elif pos_streak >= 5 or (cb_cur is not None and float(cb_cur) >= 0.05):
            etf_bull += 1.2
            cb_sizing_cue = "FULL_SIZE_OK"

        ev.update({
            "etf_bull": round(etf_bull, 2),
            "etf_bear": round(etf_bear, 2),
            "etf_latest_usd": f1,
            "etf_5d_usd": f5,
            "etf_10d_usd": f10,
            "etf_cum_usd": fcum,
            "etf_aum_usd": sym_etf.get("total_aum_usd"),
            "etf_5d_pct_aum": round(pct5, 3),
            "etf_10d_pct_aum": round(pct10, 3),
            "cb_prem_pct": cb_cur,
            "cb_neg_streak_days": neg_streak,
            "cb_sizing_cue": cb_sizing_cue,
        })

        parts = [
            f"CoinGlass ETF ({sym_etf.get('latest_day_date') or 'latest'} {_fmt_usd_compact(f1)}, "
            f"5d {_fmt_usd_compact(f5)}, 10d {_fmt_usd_compact(f10)}, cum {_fmt_usd_compact(fcum)})"
        ]
        top_in = sym_etf.get("top_inflow_issuer_5d")
        top_out = sym_etf.get("top_outflow_issuer_5d")
        if isinstance(top_in, Mapping) and isinstance(top_out, Mapping):
            parts.append(
                f"issuers 5d ({top_in['issuer']} {_fmt_usd_compact(top_in['usd'])} vs {top_out['issuer']} {_fmt_usd_compact(top_out['usd'])})"
            )
        if cb_cur is not None and neg_streak > 0:
            parts.append(f"CB Prem {float(cb_cur):+.2f}% ({neg_streak}d neg streak)")
        etf_frag = "; ".join(parts)

    total_bull = round(macro_bull + etf_bull, 2)
    total_bear = round(macro_bear + etf_bear, 2)
    net = round(total_bull - total_bear, 2)
    conflict = round(min(total_bull, total_bear) / max(total_bull, total_bear, 1e-6), 2)
    ev.update({"bull": total_bull, "bear": total_bear, "conflict": conflict})

    strong_etf_inflow = bool(
        has_etf
        and isinstance(sym_etf, Mapping)
        and (float(sym_etf.get("flow_5d_usd") or 0.0) > 0.0)
        and (float(sym_etf.get("flow_10d_usd") or 0.0) > 0.0)
        and etf_bull >= 3.2
    )

    # Preserve backwards-compatible BTC >= bull-level & calm-VIX pause unless strong institutional ETF flows confirm LONG
    if btc >= lv["btc_bull"] and vix < lv["vix_calm"]:
        if strong_etf_inflow and net >= 3.0 and conflict < 0.55:
            reason = f"BTC ${btc:,.0f} >= {lv['btc_bull']:,.0f}, VIX {vix:.1f} & sustained ETF inflows — {etf_frag}."
            return "LONG", reason, net, ev
        reason = f"BTC ${btc:,.0f} >= {lv['btc_bull']:,.0f} with calm VIX ({vix:.1f}) — tightening downtrend paused{(' (' + etf_frag + ')') if etf_frag else ''}."
        return "MIXED", reason, net, ev

    if conflict >= 0.68 and abs(net) < 2.5:
        reason = f"MIXED — Macro/Fed ({usd_r:.2f}%, VIX {vix:.2f}) clashes with {etf_frag or 'bounce flows'} (conflict {conflict:.2f})."
        return "MIXED", reason, net, ev

    if net <= -2.0 and (btc < lv["btc_bear"] or usd_r >= lv["usd_r_hawkish"] or etf_bear > etf_bull):
        vix_lbl = f"VIX {vix:.2f} risk-off" if vix >= lv["vix_riskoff"] else f"VIX {vix:.2f}"
        base_map = {
            "BTC": f"Warsh Fed {usd_r:.2f}% (+2027 hike dot), {vix_lbl} & BTC ${btc:,.0f} (<$48.5k)",
            "ETH": f"High-beta VIX drag ({vix:.2f}) & tight Fed {usd_r:.2f}% liquidity while BTC <$48.5k (${btc:,.0f})",
            "SOL": f"High-beta liquidity bleed tracking BTC (${btc:,.0f}) under VIX {vix:.2f} & Fed {usd_r:.2f}% tightening",
            "XRP": f"Macro deleveraging & BTC (${btc:,.0f}) pressure under Fed {usd_r:.2f}% tightening",
            "XLM": f"High-beta crypto lag vs XRP (no US spot ETF; BTC ${btc:,.0f}, VIX {vix:.2f}, Fed {usd_r:.2f}%)",
            "HYPE": f"Macro liquidity headwind (BTC ${btc:,.0f}, VIX {vix:.2f}, Fed {usd_r:.2f}%)",
        }
        prefix = base_map.get(sym, f"Macro tight liquidity (BTC ${btc:,.0f}, Fed {usd_r:.2f}%)")
        reason = f"{prefix}; {etf_frag}." if etf_frag else f"{prefix}."
        return "SHORT", reason, net, ev

    if net >= 2.5 and dxy < lv["dxy_long_cap"] and conflict < 0.55:
        reason = f"Macro easing (DXY {dxy:.2f}, Fed {usd_r:.2f}%) + positive {etf_frag or 'flows'}."
        return "LONG", reason, net, ev

    return "MIXED", f"MIXED — Transitional crypto macro/ETF balance (net {net:+.1f}; {etf_frag or 'pending ETF clarity'}).", net, ev


_EXPECTED_QUOTE_KEYS = ("dxy", "us10y", "vix", "btc", "gld_5d_pct", "slv_5d_pct", "spy_5d_pct", "qqq_5d_pct")
_REQUIRED_CORE_QUOTES = ("dxy", "us10y", "vix", "btc")
_ETF_CACHE_TTL_SEC = 8 * 3600
_ETF_FLOW_MAX_AGE_DAYS = 4
_JPY_ALERT_TTL_SEC = 72 * 3600


def _fresh_observation(observed_at: float, as_of: float, max_age: int) -> bool:
    return observed_at > 0 and -60.0 <= as_of - observed_at <= max_age


def _quote_inputs(quotes: Mapping[str, Any] | None) -> dict[str, float]:
    valid = {}
    for key, raw in (quotes or {}).items():
        if not isinstance(raw, (int, float)) or isinstance(raw, bool):
            continue
        value = float(raw)
        if math.isfinite(value) and (key.endswith("_pct") or value > 0.0):
            valid[key] = value
    return valid


def _is_recent_etf_flow(entry: Mapping[str, Any], as_of: datetime) -> bool:
    try:
        reported_day = datetime.fromisoformat(str(entry.get("latest_day_date"))).date()
    except ValueError:
        return False
    return 0 <= (as_of.astimezone(timezone.utc).date() - reported_day).days <= _ETF_FLOW_MAX_AGE_DAYS


def _record_quotes_freshness(
    macro_st: dict[str, Any],
    quotes: Mapping[str, Any] | None,
    now_s: str,
) -> list[str]:
    """Always stamp macro_st['quotes_freshness'] even when quotes fetch fails (empty dict)."""
    q_map = _quote_inputs(quotes)
    missing_q = [k for k in _EXPECTED_QUOTE_KEYS if k not in q_map]
    core_missing = [k for k in _REQUIRED_CORE_QUOTES if k not in q_map]
    macro_st["quotes_freshness"] = {
        "received_count": len(q_map),
        "missing_core": missing_q,
        "core_unavailable": core_missing,
        "stale": bool(core_missing),
        "updated_at_utc": now_s,
    }
    return core_missing


def evaluate_narrative_updates(
    cfg: Mapping[str, Any],
    *,
    events: list[Mapping[str, Any]],
    headlines: list[str],
    quotes: Mapping[str, float],
    now_iso: str | None = None,
    upcoming_events: list[Mapping[str, Any]] | None = None,
    event_details: Mapping[str, Any] | None = None,
    news_articles: Mapping[str, Any] | None = None,
    etf_data: Mapping[str, Any] | None = None,
    x_data: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Deterministically evaluate asset narratives using FF Details, full articles, CoinGlass ETFs, X feed, and macro quotes."""
    now_dt = datetime.fromisoformat(now_iso) if now_iso else datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    now_s = now_iso or now_dt.isoformat(timespec="seconds")
    now_ts = int(now_dt.timestamp())
    events = [
        event
        for event in events
        if ("dateline" not in event or event.get("dateline") is None)
        or 0 < int(event.get("dateline") or 0) <= now_ts + 60
    ]

    nxt = deepcopy(dict(cfg))
    macro_st = nxt.setdefault("macro_state", {})
    rates = macro_st.setdefault("policy_rates", {})
    processed = set(str(x) for x in (macro_st.get("processed_ff_ids") or []))
    assets = nxt.setdefault("assets", {})

    # 1. Ingest calendar events, revisions & policy rate changes
    new_surprises: dict[str, int] = {}
    cb_latest_outcome: dict[str, tuple[int, float, float | None]] = {}
    latest_ev_by_key: dict[tuple[str, str], tuple[int, str, str, str]] = {}
    for ev in events:
        eid = str(ev.get("id") or "")
        act = str(ev.get("actual") or "").strip()
        if not act:
            continue
        ccy = str(ev.get("ccy") or "").upper()
        name = _clean_text(ev.get("name"))
        ev_ts = int(ev.get("dateline") or 0)
        if ccy and name:
            prev_ev = latest_ev_by_key.get((ccy, name))
            if prev_ev is None or ev_ts >= prev_ev[0]:
                latest_ev_by_key[(ccy, name)] = (ev_ts, act, str(ev.get("forecast") or "").strip(), str(ev.get("previous") or "").strip())
        if name in _DEFAULT_RATE_EVENT_MAP and ccy == _DEFAULT_RATE_EVENT_MAP[name]:
            parsed_r = _parse_rate_pct(act)
            if parsed_r is not None:
                rates[ccy] = parsed_r
                parsed_fc = _parse_rate_pct(str(ev.get("forecast") or ""))
                prev_cb = cb_latest_outcome.get(ccy)
                if prev_cb is None or ev_ts >= prev_cb[0]:
                    cb_latest_outcome[ccy] = (ev_ts, parsed_r, parsed_fc)
        if eid and eid not in processed:
            processed.add(eid)
            bw = 1 if ev.get("actualBetterWorse") == 1 else (-1 if ev.get("actualBetterWorse") == 2 else 0)
            rev_bw = 1 if ev.get("revisionBetterWorse") == 1 else (-1 if ev.get("revisionBetterWorse") == 2 else 0)
            wt = 2 if ev.get("impact") == "high" else (1 if ev.get("impact") == "medium" else 0)
            if (bw != 0 or rev_bw != 0) and wt > 0 and ccy:
                new_surprises[ccy] = new_surprises.get(ccy, 0) + (bw * wt) + rev_bw

    # Update live quotes (core + ETF/index/EM FX/equity Yahoo proxies)
    valid_quotes = _quote_inputs(quotes)
    for quote_key in list(macro_st):
        if quote_key.endswith(("_1d_pct", "_5d_pct")) and quote_key not in valid_quotes:
            macro_st.pop(quote_key)
    macro_st.update(valid_quotes)

    previous_etf = macro_st.get("coinglass_etf")
    known_etf_syms = set((previous_etf.get("tracked_symbols") or previous_etf.get("assets") or ())) if isinstance(previous_etf, Mapping) else set()
    etf_assets_map: Mapping[str, Any] = {}
    etf_market: Mapping[str, Any] = {}
    etf_cb_prem: Mapping[str, Any] = {}
    etf_until: float | None = None
    if isinstance(etf_data, Mapping) and etf_data.get("ok"):
        try:
            observed = datetime.fromisoformat(str(etf_data.get("updated_at_utc") or now_s))
            if observed.tzinfo is not None and _fresh_observation(observed.timestamp(), now_dt.timestamp(), _ETF_CACHE_TTL_SEC):
                etf_until = observed.timestamp() + _ETF_CACHE_TTL_SEC
        except ValueError:
            pass
        known_etf_syms.update(etf_data.get("assets") or {})
    if etf_until is not None:
        etf_assets_map = {
            key: entry for key, entry in (etf_data.get("assets") or {}).items()
            if isinstance(entry, Mapping) and _is_recent_etf_flow(entry, now_dt)
        }
        etf_market = etf_data.get("market") or {}
        etf_cb_prem = etf_data.get("coinbase_premium") or {}
        macro_st["coinglass_etf"] = {
            "updated_at_utc": etf_data.get("updated_at_utc") or now_s,
            "tracked_symbols": sorted(known_etf_syms),
            "last_update": etf_market.get("last_update"),
            "flash": etf_market.get("flash", ""),
            "daily_net_inflow_usd": etf_market.get("daily_net_inflow_usd"),
            "total_aum_usd": etf_market.get("total_aum_usd"),
            "last_week_usd": etf_market.get("last_week_usd"),
            "last_month_usd": etf_market.get("last_month_usd"),
            "last_quarter_usd": etf_market.get("last_quarter_usd"),
            "coinbase_premium": dict(etf_cb_prem),
            "assets": {
                k: {
                    "latest_day_date": v.get("latest_day_date"),
                    "latest_day_usd": v.get("latest_day_usd"),
                    "flow_5d_usd": v.get("flow_5d_usd"),
                    "flow_10d_usd": v.get("flow_10d_usd"),
                    "cum_total_usd": v.get("cum_total_usd"),
                    "total_aum_usd": v.get("total_aum_usd"),
                    "total_market_cap_usd": v.get("total_market_cap_usd"),
                    "active_streak_days": v.get("active_streak_days"),
                    "top_inflow_issuer_5d": v.get("top_inflow_issuer_5d"),
                    "top_outflow_issuer_5d": v.get("top_outflow_issuer_5d"),
                }
                for k, v in etf_assets_map.items()
                if isinstance(v, Mapping)
            },
        }
        # Surface newly tracked CoinGlass ETF assets (e.g. HYPE) cleanly without auto-enabling trading
        if "HYPE" in etf_assets_map and "HYPE" not in assets:
            assets["HYPE"] = {
                "narrative": "MIXED",
                "group": "crypto_major",
                "enabled": False,
                "tradeable": False,
                "reason": "Initialized from CoinGlass HYPE ETF tracker (toggle ON to trade).",
                "updated_at_utc": now_s,
            }
    elif isinstance(previous_etf, Mapping):
        cached_etf = previous_etf
        try:
            observed = datetime.fromisoformat(str(cached_etf.get("updated_at_utc")))
            fresh_etf = observed.tzinfo is not None and _fresh_observation(observed.timestamp(), now_dt.timestamp(), _ETF_CACHE_TTL_SEC)
        except ValueError:
            fresh_etf = False
        if fresh_etf:
            etf_until = observed.timestamp() + _ETF_CACHE_TTL_SEC
            etf_assets_map = {
                key: entry for key, entry in (cached_etf.get("assets") or {}).items()
                if isinstance(entry, Mapping) and _is_recent_etf_flow(entry, now_dt)
            }
            etf_market = cached_etf
            etf_cb_prem = cached_etf.get("coinbase_premium") or {}

    core_missing = _record_quotes_freshness(macro_st, quotes, now_s)
    quotes_stale = bool((macro_st.get("quotes_freshness") or {}).get("stale"))
    if not core_missing and not quotes_stale:
        dxy = float(macro_st["dxy"])
        us10y = float(macro_st["us10y"])
        btc = float(macro_st["btc"])
        vix = float(macro_st["vix"])

        # Asymmetric hysteresis bands to prevent border-line whipsaws around macro thresholds.
        prev_hyst = macro_st.get("hysteresis") if isinstance(macro_st.get("hysteresis"), Mapping) else {}
        dxy_strong = True if dxy >= 104.5 else (False if dxy < 104.0 else bool(prev_hyst.get("dxy_strong", dxy >= 104.25)))
        us10y_elevated = True if us10y >= 4.75 else (False if us10y < 4.65 else bool(prev_hyst.get("us10y_elevated", us10y >= 4.70)))
        vix_riskoff = True if vix >= 22.0 else (False if vix <= 20.0 else bool(prev_hyst.get("vix_riskoff", vix >= 21.0)))
        macro_st["hysteresis"] = {
            "dxy_strong": dxy_strong,
            "us10y_elevated": us10y_elevated,
            "vix_riskoff": vix_riskoff,
            "updated_at_utc": now_s,
        }
    else:
        dxy = us10y = btc = vix = 0.0
        dxy_strong = us10y_elevated = vix_riskoff = False

    clean_headlines = [_clean_text(h) for h in headlines if _clean_text(h)]
    x_posts_in = [
        p for p in ((x_data or {}).get("posts") or [])
        if isinstance(p, Mapping) and 0 < int(p.get("ts") or 0) <= now_ts + 60 and (now_ts - int(p.get("ts") or 0)) <= 7 * 86400
    ]
    x_headlines = [f"X @{p['handle']}: {_clean_text(p.get('text'))[:140]}" for p in x_posts_in if p.get("handle") and p.get("text")]
    joined_hl = " | ".join(clean_headlines + x_headlines).lower()
    jpy_live_evidence = any(kw in joined_hl for kw in ("katayama", "undervalued", "not hesitate", "mid-160s", "intervention"))
    jpy_prev_until = macro_st.get("jpy_intervention_alert_until")
    jpy_prev_until_ok = isinstance(jpy_prev_until, (int, float)) and not isinstance(jpy_prev_until, bool) and math.isfinite(jpy_prev_until)
    # A latched alert survives only inside its TTL.  A legacy latch without a stamp is honoured
    # once and stamped below, so it decays unless fresh headlines re-confirm it.
    jpy_latched = bool(macro_st.get("jpy_intervention_alert", False)) and (
        (jpy_prev_until_ok and jpy_prev_until > now_ts) or jpy_prev_until is None
    )
    jpy_warn = jpy_live_evidence or jpy_latched

    # 2. Compute Nov 1+ calendar digest including revisions & 7d/14d recency scores
    nov1_ts = int(datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc).timestamp())
    cut_14d = now_ts - 14 * 86400
    cut_7d = now_ts - 7 * 86400
    ccy_scores: dict[str, dict[str, Any]] = {}
    days_seen: set[str] = set()
    high_med_details_read = 0
    for e in events:
        ets = int(e.get("dateline") or 0)
        if ets < nov1_ts:
            continue
        eid = str(e.get("id") or "")
        if event_details and eid in event_details:
            high_med_details_read += 1
        days_seen.add(datetime.fromtimestamp(ets, tz=timezone.utc).strftime("%Y-%m-%d"))
        cc = str(e.get("ccy") or "").upper()
        if not cc:
            continue
        sc = ccy_scores.setdefault(
            cc,
            {"events": 0, "high": 0, "med": 0, "beats": 0, "misses": 0, "rev_beats": 0, "rev_misses": 0, "full_score": 0, "recent_14d_score": 0, "recent_7d_score": 0},
        )
        sc["events"] += 1
        imp = str(e.get("impact") or "low")
        wt = 2 if imp == "high" else (1 if imp == "medium" else 0)
        if imp == "high":
            sc["high"] += 1
        elif imp == "medium":
            sc["med"] += 1
        bw_v = e.get("actualBetterWorse")
        rev_v = e.get("revisionBetterWorse")
        delta = 0
        if bw_v in (1, 2) and wt > 0:
            delta += wt if bw_v == 1 else -wt
            if bw_v == 1:
                sc["beats"] += 1
            else:
                sc["misses"] += 1
        if rev_v in (1, 2) and wt > 0:
            rdelta = 1 if rev_v == 1 else -1
            delta += rdelta
            if rev_v == 1:
                sc["rev_beats"] += 1
            else:
                sc["rev_misses"] += 1
        if delta != 0:
            sc["full_score"] += delta
            if ets >= cut_14d:
                sc["recent_14d_score"] += delta
            if ets >= cut_7d:
                sc["recent_7d_score"] += delta

    if days_seen:
        macro_st["nov1_onwards_digest"] = {
            "range_start": "2026-11-01",
            "range_end": max(days_seen),
            "calendar_days": len(days_seen),
            "events_count": sum(v["events"] for v in ccy_scores.values()),
            "currency_scores": {k: ccy_scores[k] for k in _G8_CURRENCIES if k in ccy_scores},
            "updated_at_utc": now_s,
        }

    # 3. Upcoming priced rate hikes/cuts from upcoming High-impact calendar forecasts
    up_evs = list(upcoming_events or [])
    priced_next_rate: dict[str, float] = {c: float(rates.get(c, 0.0)) for c in _G8_CURRENCIES}
    upcoming_rate_delta: dict[str, float] = {c: 0.0 for c in _G8_CURRENCIES}
    upcoming_cb_hours: dict[str, float] = {}
    for ue in up_evs:
        uname = _clean_text(ue.get("name"))
        uccy = str(ue.get("ccy") or "").upper()
        if uname in _DEFAULT_RATE_EVENT_MAP and uccy == _DEFAULT_RATE_EVENT_MAP[uname]:
            uts = int(ue.get("dateline") or 0)
            if uts > now_ts:
                hrs = round((uts - now_ts) / 3600.0, 1)
                if uccy not in upcoming_cb_hours or hrs < upcoming_cb_hours[uccy]:
                    upcoming_cb_hours[uccy] = hrs
            fc_r = _parse_rate_pct(str(ue.get("forecast") or ""))
            if fc_r is not None:
                cur_r = float(rates.get(uccy, fc_r))
                upcoming_rate_delta[uccy] = round(fc_r - cur_r, 3)
                priced_next_rate[uccy] = fc_r

    # 4. Score full article bodies (when deep articles or fresh X posts are available)
    ff_articles_list = sorted(
        [a for a in (news_articles or {}).values() if isinstance(a, Mapping)],
        key=lambda x: int(x.get("ts") or 0),
        reverse=True,
    )
    x_articles = [
        {
            "id": f"x:{p.get('id') or idx}",
            "ts": int(p.get("ts") or 0),
            "title": f"X @{p.get('handle')}: {_clean_text(p.get('text'))[:120]}",
            "external_text": _clean_text(p.get("text")),
            "source": "x",
        }
        for idx, p in enumerate(x_posts_in)
    ]
    articles_list = ff_articles_list + x_articles
    deep_mode_active = bool(event_details and ff_articles_list)
    cb_hold_miss: set[str] = {
        c
        for c, (_ets, act_r, fc_r) in cb_latest_outcome.items()
        if fc_r is not None and act_r < fc_r and upcoming_rate_delta.get(c, 0.0) <= 0.0
    }
    skip_theme_labels: set[str] = set()
    if "GBP" in cb_hold_miss or (
        float(rates.get("GBP", 4.00)) <= 4.00
        and upcoming_rate_delta.get("GBP", 0.0) <= 0.0
        and upcoming_cb_hours.get("GBP") is None
        and any(
            "holding rates at 4.00%" in str(a.get("preview") or "").lower()
            or "4-0-5" in str(a.get("ff_copy") or "").lower()
            or "hold now, hike later" in str(a.get("title") or "").lower()
            for a in articles_list[:80]
        )
    ):
        cb_hold_miss.add("GBP")
        skip_theme_labels.add("BoE Dec 17 hike consensus & rising inflation expectations")
    if float(rates.get("EUR", 2.65)) >= 2.90 and upcoming_rate_delta.get("EUR", 0.0) <= 0.0 and upcoming_cb_hours.get("EUR") is None:
        skip_theme_labels.add("ECB Dec 17 25bp hike telegraphed")
    if float(rates.get("JPY", 1.25)) >= 1.50 and upcoming_rate_delta.get("JPY", 0.0) <= 0.0 and upcoming_cb_hours.get("JPY") is None:
        skip_theme_labels.add("BoJ wage/wholesale inflation Dec 18 hike signal")
    theme_scores = _score_text_themes(articles_list, now_ts, skip_labels=skip_theme_labels) if articles_list else {}
    if articles_list:
        if float(theme_scores.get("JPY", {}).get("bull", 0.0)) >= 2.0:
            jpy_warn = True
            jpy_live_evidence = True
        macro_st["detail_reading_coverage"] = {
            "calendar_events_total": len(events),
            "high_med_details_cached": len(event_details or {}),
            "high_med_details_matched": high_med_details_read,
            "news_articles_total": len(ff_articles_list),
            "news_full_copy_read": sum(1 for a in ff_articles_list if a.get("ff_copy")),
            "external_stories_read": sum(1 for a in ff_articles_list if a.get("external_text")),
            "x_posts_scored": len(x_articles),
            "upcoming_high_events": sum(1 for u in up_evs if u.get("impact") == "high"),
            "last_deep_read_utc": now_s,
        }
        macro_st["currency_evidence"] = theme_scores
    if x_posts_in:
        nxt["latest_x_posts"] = [
            {
                "id": str(p.get("id") or ""),
                "handle": str(p.get("handle") or ""),
                "iso": str(p.get("iso") or ""),
                "ts": int(p.get("ts") or 0),
                "text": _clean_text(p.get("text"))[:600],
            }
            for p in sorted(x_posts_in, key=lambda item: int(item.get("ts") or 0), reverse=True)[:200]
        ]
    macro_st["jpy_intervention_alert"] = jpy_warn
    if jpy_live_evidence or (jpy_warn and not jpy_prev_until_ok):
        macro_st["jpy_intervention_alert_until"] = now_ts + _JPY_ALERT_TTL_SEC
    elif not jpy_warn:
        macro_st.pop("jpy_intervention_alert_until", None)

    up_cat_map = _build_upcoming_catalysts(up_evs, now_ts)
    changes: list[dict[str, str]] = []
    cat_stamp_re = re.compile(r"\[([A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}Z)\]")

    def _is_catalyst_expired(cat_text: str) -> bool:
        stamps = cat_stamp_re.findall(cat_text or "")
        if not stamps:
            return False
        now_year = datetime.fromtimestamp(now_ts, tz=timezone.utc).year
        parsed: list[int] = []
        for s in stamps:
            best_ts: int | None = None
            best_dist: int | None = None
            for yr in (now_year - 1, now_year, now_year + 1):
                try:
                    dt = datetime.strptime(f"{yr} {s}", "%Y %b %d %H:%MZ").replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                cand = int(dt.timestamp())
                dist = abs(cand - now_ts)
                if best_dist is None or dist < best_dist:
                    best_dist = dist
                    best_ts = cand
            if best_ts is not None:
                parsed.append(best_ts)
        return bool(parsed) and all(ts <= now_ts for ts in parsed)

    def _set_nav(
        sym: str,
        new_nav: str,
        reason: str,
        *,
        next_cat: str | None = None,
        score: float | None = None,
        evidence: Mapping[str, Any] | None = None,
    ) -> None:
        sk = clean_narrative_symbol(sym)
        if sk not in assets:
            return
        old_nav = str(assets[sk].get("narrative") or "MIXED").upper()
        old_reason = str(assets[sk].get("reason") or "")
        enabled = bool(assets[sk].get("enabled", True))
        markov_bidir_on = bool(nxt.get("markov_bidir", False))
        tradeable = bool(enabled and (markov_bidir_on or new_nav in ("SHORT", "LONG")))
        if new_nav != old_nav:
            changes.append({"sym": sk, "from": old_nav, "to": new_nav, "reason": reason, "ts": now_s})
            assets[sk]["updated_at_utc"] = now_s
        elif deep_mode_active and reason != old_reason:
            assets[sk]["updated_at_utc"] = now_s
        assets[sk]["last_evaluated_utc"] = now_s
        assets[sk]["narrative"] = new_nav
        assets[sk]["enabled"] = enabled
        assets[sk]["tradeable"] = tradeable
        assets[sk]["reason"] = reason
        assets[sk].pop("evidence_valid_until", None)
        if next_cat:
            assets[sk]["next_catalyst"] = next_cat
        elif _is_catalyst_expired(str(assets[sk].get("next_catalyst") or "")):
            fallback_usd = up_cat_map.get("USD") or []
            assets[sk]["next_catalyst"] = fallback_usd[0] if fallback_usd else "No upcoming high-impact release in window"
        if score is not None:
            assets[sk]["conviction_score"] = round(float(score), 1)
        if evidence is not None:
            assets[sk]["evidence_summary"] = dict(evidence)

    usd_r = float(rates.get("USD", 4.25))
    eur_r = float(rates.get("EUR", 2.65))
    gbp_r = float(rates.get("GBP", 4.00))
    jpy_r = float(rates.get("JPY", 1.25))
    chf_r = float(rates.get("CHF", 0.00))
    aud_r = float(rates.get("AUD", 4.85))
    cad_r = float(rates.get("CAD", 2.75))
    nzd_r = float(rates.get("NZD", 3.00))

    # Config-driven crypto regime levels (override via macro_state.regime_thresholds)
    crypto_lv = _crypto_regime_levels(nxt)
    macro_st["regime_thresholds_effective"] = dict(crypto_lv)

    # Build upcoming catalyst label helper
    def _cat_for(*ccys: str, extra: str = "") -> str | None:
        items: list[str] = []
        for c in ccys:
            items.extend(up_cat_map.get(c, [])[:2])
        if not items and "USD" not in ccys and up_cat_map.get("USD"):
            items.extend(up_cat_map["USD"][:1])
        if extra:
            items.append(extra)
        items = list(dict.fromkeys(items))
        return " / ".join(items[:3]) if items else None

    if core_missing or quotes_stale:
        missing_lbl = ", ".join(core_missing) if core_missing else "live macro quotes stale/empty"
        fail_reason = f"MIXED — Fail-closed: unavailable live core macro quotes ({missing_lbl})."
        for sym in list(assets.keys()):
            _set_nav(sym, "MIXED", fail_reason, score=0.0)
        nxt["regime_summary"] = f"FAIL-CLOSED — unavailable live macro quotes ({missing_lbl})"
        if clean_headlines:
            nxt["latest_ff_headlines"] = clean_headlines[:25]
        macro_st["processed_ff_ids"] = sorted(processed)[-1500:]
        macro_st["last_failed_check_utc"] = now_s
        if changes:
            nxt["updated_at_utc"] = now_s
            macro_st["last_changes"] = (changes + list(macro_st.get("last_changes") or []))[:30]
        return nxt, changes

    gld_5d = macro_st.get("gld_5d_pct")
    slv_5d = macro_st.get("slv_5d_pct")
    if deep_mode_active:
        # Full evidence-grounded scoring across all assets using Detail + full articles + CoinGlass ETFs + quotes
        usd_art = theme_scores.get("USD", {})
        met_art = theme_scores.get("METALS", {})
        cry_art = theme_scores.get("CRYPTO", {})

        # A. Metals (XAU, XAG) — independent GLD vs SLV & silver industrial risk-off weighting
        gld_bear_adj = 0.8 if (gld_5d is not None and float(gld_5d) <= -1.0) else 0.0
        slv_bear_adj = (1.5 if (slv_5d is not None and float(slv_5d) <= -2.5) else 0.0) + (0.8 if vix_riskoff else 0.0)
        gld_bull_adj = 0.8 if (gld_5d is not None and float(gld_5d) >= 1.5) else 0.0
        slv_bull_adj = 1.0 if (slv_5d is not None and float(slv_5d) >= 2.0) else 0.0

        base_met_bull = float(met_art.get("bull", 0.0)) + (3.0 if (not dxy_strong and not us10y_elevated) else 0.0) + (2.0 if usd_r < 3.75 else 0.0)
        base_met_bear = (
            float(met_art.get("bear", 0.0)) * 0.5
            + (3.5 if dxy_strong else 0.0)
            + (3.5 if us10y_elevated else 0.0)
            + (2.5 if usd_r >= 4.00 else 0.0)
            + min(3.0, 0.4 * float(usd_art.get("bull", 0.0)))
        )
        xau_bull = base_met_bull + gld_bull_adj
        xau_bear = base_met_bear + gld_bear_adj
        xau_net = round(xau_bull - xau_bear, 2)
        xau_conflict = round(min(xau_bull, xau_bear) / max(xau_bull, xau_bear, 1e-6), 2)

        xag_bull = base_met_bull + slv_bull_adj
        xag_bear = base_met_bear + slv_bear_adj
        xag_net = round(xag_bull - xag_bear, 2)
        xag_conflict = round(min(xag_bull, xag_bear) / max(xag_bull, xag_bear, 1e-6), 2)

        gld_note = f"; GLD ETF 5d {float(gld_5d):+.2f}%" if gld_5d is not None else ""
        slv_note = f"; SLV ETF 5d {float(slv_5d):+.2f}%" if slv_5d is not None else ""
        if (dxy < 103.5) and (us10y < 4.65) and (not dxy_strong) and (not us10y_elevated):
            xau_nav = "LONG"
            xau_reason = f"DXY <103.5 ({dxy:.2f}) & US10Y <4.65% ({us10y:.2f}%) remove yield/USD drag{gld_note}."
        elif dxy_strong and us10y_elevated and usd_r >= 4.00 and xau_net <= -2.0:
            xau_nav = "SHORT"
            met_hits = {str(h.get("label") or "") for h in (met_art.get("hits") or [])}
            usd_hits = {str(h.get("label") or "") for h in (usd_art.get("hits") or [])}
            ppi_clause = ", hot Core PPI (+0.4% vs 0.2% fc)" if "Sticky US Core PPI / solid factory expansion" in usd_hits else ""
            rba_clause = " & RBA 36t gold sale" if "Central bank gold reserve sale headwind (RBA 36t)" in met_hits else ""
            xau_reason = (
                f"Hawkish Fed ({usd_r:.2f}%, Kashkari/Cook/Waller/Goolsbee hike guidance), Core CPI 2.9% y/y{ppi_clause}{rba_clause}, "
                f"DXY {dxy:.2f}, and US10Y {us10y:.2f}% outweigh Hormuz escalation headline risk{gld_note}."
            )
        else:
            xau_nav = "MIXED"
            xau_reason = f"MIXED — DXY ({dxy:.2f}) / US10Y ({us10y:.2f}%) vs haven flows (conflict {xau_conflict:.2f}){gld_note}."

        if (dxy < 103.5) and (us10y < 4.65) and (not dxy_strong) and (not us10y_elevated) and xag_net >= 1.5:
            xag_nav = "LONG"
            xag_reason = f"DXY <103.5 ({dxy:.2f}) & US10Y <4.65% ({us10y:.2f}%) lift industrial/precious silver{slv_note}."
        elif dxy_strong and us10y_elevated and usd_r >= 4.00 and xag_net <= -2.0:
            xag_nav = "SHORT"
            xag_vix_str = f"elevated VIX {vix:.2f}" if vix_riskoff else f"VIX {vix:.2f}"
            xag_reason = f"DXY {dxy:.2f} + US10Y {us10y:.2f}% + {xag_vix_str} & real yields weigh on silver{slv_note}."
        else:
            xag_nav = "MIXED"
            xag_reason = f"MIXED — DXY ({dxy:.2f}) / US10Y ({us10y:.2f}%) / VIX ({vix:.2f}) vs silver flows (conflict {xag_conflict:.2f}){slv_note}."

        _set_nav("XAU", xau_nav, xau_reason, next_cat=_cat_for("USD"), score=xau_net, evidence={"bull": round(xau_bull, 2), "bear": round(xau_bear, 2), "conflict": xau_conflict, "gld_5d_pct": gld_5d})
        _set_nav(
            "XAG",
            xag_nav,
            xag_reason,
            next_cat=_cat_for("USD"),
            score=xag_net,
            evidence={"bull": round(xag_bull, 2), "bear": round(xag_bear, 2), "conflict": xag_conflict, "slv_5d_pct": slv_5d},
        )

        # A2. Energy (WTI CL / Brent BZ)
        en_art = theme_scores.get("ENERGY", {"bull": 0.0, "bear": 0.0, "hits": [], "articles_matched": 0})
        en_bull = min(4.0, float(en_art.get("bull", 0.0)) * 0.25)
        en_bear = min(4.0, float(en_art.get("bear", 0.0)) * 0.25)
        if usd_r >= 4.00 and dxy_strong:
            en_bear += 1.0
        elif usd_r < 3.75 and not dxy_strong:
            en_bull += 0.8
        if float(theme_scores.get("EUR", {}).get("bear", 0.0)) >= 2.0 or float(theme_scores.get("CNH", {}).get("bear", 0.0)) >= 1.5:
            en_bear += 0.7
        for esym, eqk, elbl in (("CL", "wti", "WTI Crude"), ("BZ", "bz", "Brent Crude")):
            px_val = macro_st.get(eqk)
            e_5d = macro_st.get(f"{eqk}_5d_pct")
            e_1d = macro_st.get(f"{eqk}_1d_pct")
            eb, eb_r = en_bull, en_bear
            if e_5d is not None:
                if float(e_5d) >= 1.5:
                    eb += 0.8
                elif float(e_5d) <= -1.5:
                    eb_r += 0.8
            eb = round(eb, 2)
            eb_r = round(eb_r, 2)
            en_net = round(eb - eb_r, 2)
            en_conf = round(min(eb, eb_r) / max(eb, eb_r, 0.1), 2)
            px_s = f" @ ${float(px_val):.2f}" if px_val else ""
            pct_s = f" ({float(e_1d):+.2f}% 1d / {float(e_5d):+.2f}% 5d)" if (e_1d is not None and e_5d is not None) else ""
            top_bull = next((h["label"] for h in en_art.get("hits", []) if h.get("sign") == "+"), "Hormuz shipping/Saudi output-cut tail risk")
            top_bear = next((h["label"] for h in en_art.get("hits", []) if h.get("sign") == "-"), "IEA 2027 surplus & Fed/DXY demand drag")
            if en_conf >= 0.45 or abs(en_net) < 1.8:
                en_nav = "MIXED"
                en_reason = f"MIXED — {elbl}{px_s}{pct_s}: {top_bull} clashes with {top_bear} (conflict {en_conf:.2f})."
            elif en_net > 0:
                en_nav = "LONG"
                en_reason = f"{elbl}{px_s}{pct_s} net bullish: {top_bull}."
            else:
                en_nav = "SHORT"
                en_reason = f"{elbl}{px_s}{pct_s} net bearish: {top_bear} & DXY {dxy:.2f}."
            _set_nav(
                esym,
                en_nav,
                en_reason,
                next_cat=_cat_for("USD", extra="Weekly EIA Crude Inventories & Hormuz shipping headlines"),
                score=en_net,
                evidence={"bull": eb, "bear": eb_r, "conflict": en_conf, "px": px_val, "mom_5d_pct": e_5d},
            )

        # B. Crypto ETFs + Majors + MT5-feasible High-EV Alts
        crypto_syms = ["BTC", "ETH", "XLM", "SOL", "XRP"]
        for opt_cs in ("HYPE", "XMR", "DASH", "YFI", "AAVE", "BCH"):
            if opt_cs in assets or opt_cs in etf_assets_map:
                crypto_syms.append(opt_cs)
        for cs in crypto_syms:
            if cs in known_etf_syms and cs not in etf_assets_map:
                _set_nav(cs, "MIXED", "MIXED — ETF flow observations are unavailable or expired.", score=0.0)
                continue
            c_nav, c_reason, c_score, c_ev = _score_crypto_with_etf(
                cs,
                btc=btc,
                vix=vix,
                usd_r=usd_r,
                dxy=dxy,
                cry_art=cry_art,
                sym_etf=etf_assets_map.get(cs) if isinstance(etf_assets_map, Mapping) else None,
                mkt_etf=etf_market,
                cb_prem=etf_cb_prem,
                dxy_strong=dxy_strong,
                vix_riskoff=vix_riskoff,
                levels=crypto_lv,
            )
            cat_extra = f"CoinGlass {cs} ETF" if cs in etf_assets_map else "Spot ETF flows"
            _set_nav(cs, c_nav, c_reason, next_cat=_cat_for("USD", extra=cat_extra), score=c_score, evidence=c_ev)
            if cs in etf_assets_map and cs in assets:
                assets[cs]["evidence_valid_until"] = etf_until

        # C. G8 Major FX Pairs (Quote is USD except USDJPY, USDCAD, USDCHF)
        def _score_usd_vs(ccy: str, base_is_usd: bool) -> tuple[str, str, float, dict[str, Any]]:
            th = theme_scores.get(ccy, {})
            dig = ccy_scores.get(ccy, {})
            r_ccy = float(rates.get(ccy, 0.0))
            next_r_ccy = float(priced_next_rate.get(ccy, r_ccy))
            spread_now = usd_r - r_ccy
            spread_fwd = usd_r - next_r_ccy
            rec_surp = int(dig.get("recent_14d_score", 0))
            full_surp = int(dig.get("full_score", 0))
            usd_dig = int(ccy_scores.get("USD", {}).get("full_score", 0))

            usd_theme_net = float(usd_art.get("bull", 0.0)) - float(usd_art.get("bear", 0.0))
            usd_art_edge = round(min(2.0, max(0.0, usd_theme_net * 0.012)), 2)

            # Positive FX carry cushion vs USD is reduced under risk-off VIX unwind regimes
            carry_bull = (1.0 if vix_riskoff else 2.0) if r_ccy > usd_r else 0.0

            # Ccy-specific strength vs weakness (relative to USD)
            ccy_bull = (
                float(th.get("bull", 0.0)) * 0.45
                + (2.5 if upcoming_rate_delta.get(ccy, 0.0) >= 0.25 else 0.0)
                + max(0.0, rec_surp * 0.4)
                + carry_bull
            )
            ccy_bear = (
                float(th.get("bear", 0.0)) * 0.45
                + (2.5 if dxy_strong else 0.0)
                + usd_art_edge
                + (2.0 if spread_fwd >= 1.25 else (1.0 if spread_fwd > 0 else 0.0))
                + max(0.0, -rec_surp * 0.4)
                + (2.0 if (ccy in ("AUD", "NZD") and vix_riskoff) else 0.0)
            )
            # Note: if spread_now == 0 and spread_fwd <= 0 (e.g. BoE hiking to 4.25% matching Fed 4.25%) -> strong hawkish parity support!
            if ccy == "GBP" and next_r_ccy >= usd_r:
                ccy_bull += 2.0
            if ccy == "JPY" and jpy_warn:
                ccy_bull += 3.0
            if ccy == "USDCHF" or ccy == "CHF":
                if chf_r <= 0.25 and spread_now >= 3.50:
                    ccy_bear += 3.5

            conflict = round(min(ccy_bull, ccy_bear) / max(ccy_bull, ccy_bear, 1e-6), 2)
            # Net directional bias for the MT5 pair symbol:
            # For USDXXX (USDJPY/USDCAD/USDCHF): USD stronger / ccy weaker => LONG; ccy stronger => SHORT
            # For XXXUSD (EURUSD/GBPUSD/AUDUSD/NZDUSD): ccy weaker / USD stronger => SHORT; ccy stronger => LONG
            raw_net = round(ccy_bull - ccy_bear, 2)
            pair_net = -raw_net if base_is_usd else raw_net
            cb_hrs = upcoming_cb_hours.get(ccy)

            ev_meta = {
                "ccy_bull": round(ccy_bull, 2),
                "ccy_bear": round(ccy_bear, 2),
                "conflict": conflict,
                "spread_bp": int(round((usd_r - r_ccy) * 100)),
                "fwd_spread_bp": int(round(spread_fwd * 100)),
                "dig_full": full_surp,
                "dig_14d": rec_surp,
                "usd_dig_full": usd_dig,
                "upcoming_cb_hours": cb_hrs,
            }
            top_hits_list = list(dict.fromkeys(f"{h['sign']}{h['label']}" for h in (th.get("hits") or [])))[:3]
            top_hits = "; ".join(top_hits_list)

            # Decide LONG / SHORT / MIXED strictly from empirical conflict & net edge
            if ccy == "JPY":
                if jpy_r >= 1.50 and int(dig.get("recent_7d_score", 0)) >= 0:
                    return "SHORT", f"BoJ hiked to {jpy_r:.2f}% with wage-driven normalization & MoF defense.", pair_net, ev_meta
                return (
                    "MIXED",
                    f"MIXED — US10Y {us10y:.2f}% / Fed {usd_r:.2f}% carry clashes directly with Dec 18 BoJ hike risk (fc <1.50%), broadening wage survey, & MoF/Katayama verbal intervention at 162. Blocked.",
                    pair_net,
                    ev_meta,
                )
            if ccy == "CHF":
                if chf_r <= 0.25 and spread_now >= 3.50:
                    return (
                        "LONG",
                        f"Cleanest G8 divergence: SNB held {chf_r:.2f}% Dec 10 with Swiss CPI -0.3% m/m vs Fed {usd_r:.2f}% (+{int(round(spread_now*100))}bp carry spread, zero SNB hike priced).",
                        pair_net,
                        ev_meta,
                    )
            if ccy == "CAD":
                if conflict >= 0.55 or (cad_r >= 2.75 and rec_surp > 0 and dxy_strong):
                    return (
                        "MIXED",
                        f"MIXED — DXY {dxy:.2f} & Fed {usd_r:.2f}% conflict with Dec 9 back-to-back BoC hike ({cad_r:.2f}%), strong CAD Nov jobs (+23.9K, 6.4% UER), & trade optimism ({top_hits}). Blocked.",
                        pair_net,
                        ev_meta,
                    )
            if ccy == "EUR":
                if (upcoming_rate_delta.get("EUR", 0.0) >= 0.20 or (cb_hrs is not None and cb_hrs <= 96.0)) and (dxy_strong or conflict >= 0.55):
                    return (
                        "MIXED",
                        f"MIXED — DXY {dxy:.2f} + Fed {usd_r:.2f}% (+{int(round(spread_fwd*100))}bp forward spread) & EZ Nov Core CPI 2.4% / French CPI -0.7% clash with Dec 17 ECB +25bp hike to {priced_next_rate.get('EUR', 2.90):.2f}%. Blocked.",
                        pair_net,
                        ev_meta,
                    )
            if ccy == "GBP":
                # Explicitly surface conflict: UK Oct GDP stalled 0.0% + DXY 105.5 vs Dec 17 BoE 25bp hike consensus to 4.25% (matching Fed) + Savanta 3.5%
                if (upcoming_rate_delta.get("GBP", 0.0) >= 0.20 or (cb_hrs is not None and cb_hrs <= 96.0)) and (dxy_strong or conflict >= 0.55):
                    return (
                        "MIXED",
                        f"MIXED — UK Oct GDP stalled 0.0% (services -0.1%) & DXY {dxy:.2f} clash with Stanchart/UBS & calendar-priced Dec 17 BoE +25bp hike to 4.25% (matching Fed) + Savanta 1y inflation jumping to 3.5%. Blocked.",
                        pair_net,
                        ev_meta,
                    )
            if conflict >= 0.72 and abs(raw_net) < 2.2:
                return (
                    "MIXED",
                    f"MIXED — Opposing {ccy} vs USD forces (conflict={conflict:.2f}: {top_hits}). Blocked.",
                    pair_net,
                    ev_meta,
                )

            if base_is_usd:
                nav = "LONG" if pair_net > 0 else "SHORT"
            else:
                nav = "LONG" if raw_net > 0 else "SHORT"

            if nav == "LONG" and not base_is_usd:
                long_map = {
                    "EUR": f"ECB tightening ({eur_r:.2f}%->{priced_next_rate.get('EUR', eur_r):.2f}%) & DXY cooling ({dxy:.2f}) lift EUR ({top_hits}).",
                    "GBP": f"BoE hawkish parity ({gbp_r:.2f}%->{priced_next_rate.get('GBP', gbp_r):.2f}%) & softer USD ({dxy:.2f}) lift GBP ({top_hits}).",
                }
                return nav, long_map.get(ccy, f"{ccy} net strength (+{pair_net:.1f}: {top_hits})."), pair_net, ev_meta

            vix_tag = f"VIX {vix:.2f} risk-off" if vix_riskoff else f"VIX {vix:.2f}"
            eur_post_hike = eur_r >= 2.90 and upcoming_rate_delta.get("EUR", 0.0) <= 0.0 and upcoming_cb_hours.get("EUR") is None
            aud_emp_ev = latest_ev_by_key.get(("AUD", "Employment Change"))
            aud_uer_ev = latest_ev_by_key.get(("AUD", "Unemployment Rate"))
            if aud_emp_ev and not aud_emp_ev[1].startswith("-") and aud_uer_ev:
                aud_jobs_txt = f"Dec 17 AU jobs {aud_emp_ev[1]} (vs {aud_emp_ev[2] or '21.5K'} fc, {aud_uer_ev[1]} UER)"
            else:
                aud_jobs_txt = "AU jobs fell (-43.5K, 4.9% UER)"
            summary_map = {
                "EUR": (
                    f"DXY {dxy:.2f} + Fed {usd_r:.2f}% (Williams hawkish) retain +{int(round(spread_now*100))}bp edge over ECB {eur_r:.2f}% hike despite German PPI +8.5% y/y & Wunsch hawkish remarks (EUR digest {full_surp})."
                    if eur_post_hike
                    else f"DXY {dxy:.2f} + Fed {usd_r:.2f}% (+2027 hikes) retain +{int(round(spread_fwd*100))}bp edge over ECB even with Dec 17 25bp hike priced (2.90% 'likely final hike'); EZ Nov Core CPI cooled 2.4% & French CPI -0.7% m/m (EUR digest {full_surp})."
                ),
                "GBP": (
                    f"DXY {dxy:.2f} + BoE Dec 17 {gbp_r:.2f}% hold surprise (4-0-5 vs 4.25% fc), Sterling -1% selloff & stalled UK growth weigh vs Fed {usd_r:.2f}%."
                    if "GBP" in cb_hold_miss
                    else f"DXY {dxy:.2f} + UK Oct GDP flatline (0.0%) weigh even against Dec 17 BoE hike pricing ({gbp_r:.2f}%->4.25%)."
                ),
                "AUD": f"RBA paused Dec 8 at {aud_r:.2f}% as Q3 GDP slowed (0.3% vs 0.5%) & {aud_jobs_txt}; {vix_tag} & DXY ({dxy:.2f}) dominate prior Nov inflation print.",
                "NZD": f"RBNZ {nzd_r:.2f}% stays -125bp below Fed {usd_r:.2f}%; Dec 9 Conway/Silk pushed back ('not an aggressive hike cycle, measured rise') atop 5.7% decade-high UER & {vix_tag}.",
            }
            return nav, summary_map.get(ccy, f"{ccy} net score {pair_net:+.1f} ({top_hits})."), pair_net, ev_meta

        for pair, ccy, base_usd in (
            ("EURUSD", "EUR", False),
            ("GBPUSD", "GBP", False),
            ("USDJPY", "JPY", True),
            ("AUDUSD", "AUD", False),
            ("USDCAD", "CAD", True),
            ("USDCHF", "CHF", True),
            ("NZDUSD", "NZD", False),
        ):
            p_nav, p_reason, p_score, p_ev = _score_usd_vs(ccy, base_usd)
            _set_nav(pair, p_nav, p_reason, next_cat=_cat_for(ccy, "USD"), score=p_score, evidence=p_ev)

        # C2. FundedNext G8 Crosses & Pegged Pairs (scored from intrinsic currency policy/theme divergence)
        def _g8_intrinsic(ccy: str) -> tuple[float, float, str]:
            th_c = theme_scores.get(ccy, {})
            dig_c = ccy_scores.get(ccy, {})
            r_c = float(rates.get(ccy, 0.0))
            nxt_c = float(priced_next_rate.get(ccy, r_c))
            surp_c = int(dig_c.get("recent_14d_score", 0))
            th_net = (float(th_c.get("bull", 0.0)) - float(th_c.get("bear", 0.0))) * 0.45
            hike_b = 2.5 if upcoming_rate_delta.get(ccy, 0.0) >= 0.20 else 0.0
            dovish_pen = -3.5 if (ccy == "CHF" and chf_r <= 0.25) else (-1.8 if ccy in ("AUD", "NZD") and vix_riskoff else 0.0)
            if ccy == "AUD" and aud_r >= 4.50:
                dovish_pen -= 1.0  # RBA paused Dec 8 on weak GDP/jobs
            if ccy == "NZD" and r_c <= 3.10:
                dovish_pen -= 1.25  # RBNZ pushback + high unemployment
            hits_c = "; ".join(list(dict.fromkeys(f"{h['sign']}{h['label']}" for h in (th_c.get("hits") or [])))[:2])
            return round(th_net + hike_b + max(-2.0, min(2.0, surp_c * 0.4)) + dovish_pen, 2), nxt_c, hits_c

        for pair_x in (
            "EURGBP", "EURJPY", "GBPJPY", "AUDJPY", "EURCHF", "CADJPY", "NZDJPY", "EURAUD",
            "GBPCAD", "GBPAUD", "CHFJPY", "EURCAD", "GBPNZD", "GBPCHF", "EURNZD",
            "AUDCAD", "NZDCAD", "AUDNZD", "CADCHF", "AUDCHF", "NZDCHF",
        ):
            if pair_x not in assets:
                continue
            ba, qu = pair_x[:3], pair_x[3:]
            sa, nxt_a, hits_a = _g8_intrinsic(ba)
            sb, nxt_b, hits_b = _g8_intrinsic(qu)
            rate_edge = round((nxt_a - nxt_b) * 0.75, 2)
            diff = round((sa - sb) + rate_edge, 2)
            cb_a = upcoming_cb_hours.get(ba)
            cb_b = upcoming_cb_hours.get(qu)
            cb_imminent = (cb_a is not None and cb_a <= 96.0) or (cb_b is not None and cb_b <= 96.0)
            jpy_cross_block = ("JPY" in (ba, qu)) and jpy_warn and (jpy_r < 1.50 or diff > 0)
            both_bull_clash = sa >= 2.0 and sb >= 2.0
            if jpy_cross_block or cb_imminent or both_bull_clash or abs(diff) < 2.5:
                x_nav = "MIXED"
                reason_tail = (
                    "clashes with imminent CB/BoJ risk"
                    if (jpy_cross_block or cb_imminent)
                    else ("clashes with opposing hawkish drivers" if both_bull_clash else f"lacks clean divergence (net {diff:+.2f})")
                )
                x_reason = (
                    f"MIXED — {ba} ({nxt_a:.2f}%, score {sa:+.1f}) vs {qu} ({nxt_b:.2f}%, score {sb:+.1f}) "
                    + reason_tail
                    + ". Blocked."
                )
            else:
                x_nav = "LONG" if diff > 0 else "SHORT"
                x_reason = (
                    f"{ba} ({nxt_a:.2f}%, {hits_a or f'score {sa:+.1f}'}) vs "
                    f"{qu} ({nxt_b:.2f}%, {hits_b or f'score {sb:+.1f}'}) — net divergence {diff:+.2f}."
                )
            _set_nav(
                pair_x,
                x_nav,
                x_reason,
                next_cat=_cat_for(ba, qu),
                score=diff,
                evidence={"base_score": sa, "quote_score": sb, "rate_diff_pct": round(nxt_a - nxt_b, 2), "net": diff},
            )

        if "USDDKK" in assets and "EURUSD" in assets:
            eu_e = assets["EURUSD"]
            dkk_nav = {"SHORT": "LONG", "LONG": "SHORT"}.get(str(eu_e.get("narrative") or "MIXED").upper(), "MIXED")
            _set_nav("USDDKK", dkk_nav, f"ERM-II DKK peg mirrors inverse EURUSD ({eu_e.get('reason','')[:120]})", next_cat=_cat_for("EUR", "USD"), score=-float(eu_e.get("conviction_score") or 0.0))
        if "EURHKD" in assets and "EURUSD" in assets:
            eu_e = assets["EURUSD"]
            _set_nav("EURHKD", str(eu_e.get("narrative") or "MIXED").upper(), f"HKD USD-peg mirrors EURUSD ({eu_e.get('reason','')[:120]})", next_cat=_cat_for("EUR", "USD"), score=float(eu_e.get("conviction_score") or 0.0))

        # C3. EM & SGD FX Crosses (USDCNH, USDMXN, EURSGD, SGDJPY, GBPSGD, AUDSGD, NZDSGD)
        cnh_art = theme_scores.get("CNH", {"bull": 0.0, "bear": 0.0, "hits": [], "articles_matched": 0})
        cnh_bull = min(3.0, float(cnh_art.get("bull", 0.0)) * 0.35)
        cnh_bear = min(3.0, float(cnh_art.get("bear", 0.0)) * 0.35)
        usd_th_net = float(theme_scores.get("USD", {}).get("bull", 0.0)) - float(theme_scores.get("USD", {}).get("bear", 0.0))
        usd_sc = round(max(-4.0, min(4.0, usd_th_net * 0.4)) + (2.0 if dxy_strong else (-1.5 if dxy < 103.5 else 0.0)) + (1.5 if usd_r >= 4.00 else (-1.5 if usd_r < 3.75 else 0.0)), 2)
        usdcnh_px = macro_st.get("usdcnh")
        usdcnh_5d = macro_st.get("usdcnh_5d_pct")
        cnh_bull_pair = max(0.0, usd_sc * 0.55) + cnh_bear
        cnh_bear_pair = max(0.0, -usd_sc * 0.55) + cnh_bull
        if usdcnh_5d is not None:
            if float(usdcnh_5d) >= 0.3:
                cnh_bull_pair += 0.8
            elif float(usdcnh_5d) <= -0.3:
                cnh_bear_pair += 0.8
        cnh_net = round(cnh_bull_pair - cnh_bear_pair, 2)
        cnh_conf = round(min(cnh_bull_pair, cnh_bear_pair) / max(cnh_bull_pair, cnh_bear_pair, 0.1), 2)
        cnh_px_s = f" @ {float(usdcnh_px):.4f}" if usdcnh_px else ""
        cnh_flat = usdcnh_5d is not None and abs(float(usdcnh_5d)) < 0.25 and cnh_bull >= 1.5
        if cnh_conf >= 0.38 or abs(cnh_net) < 1.8 or cnh_flat:
            _set_nav(
                "USDCNH",
                "MIXED",
                f"MIXED — USDCNH{cnh_px_s} (5d {float(usdcnh_5d or 0.0):+.2f}%): DXY {dxy:.2f}/Fed {usd_r:.2f}% & softer China data clash with Xi-Trump consensus & PBOC parity defense (conflict {cnh_conf:.2f}).",
                next_cat=_cat_for("USD", extra="PBOC Daily Fixing & China activity prints"),
                score=cnh_net,
                evidence={"bull": round(cnh_bull_pair, 2), "bear": round(cnh_bear_pair, 2), "conflict": cnh_conf, "mom_5d_pct": usdcnh_5d},
            )
        elif cnh_net > 0:
            _set_nav("USDCNH", "LONG", f"USDCNH{cnh_px_s}: DXY {dxy:.2f}/Fed {usd_r:.2f}% & China retail drag lift USD/CNH.", next_cat=_cat_for("USD"), score=cnh_net, evidence={"mom_5d_pct": usdcnh_5d})
        else:
            _set_nav("USDCNH", "SHORT", f"USDCNH{cnh_px_s}: PBOC CNH support & Xi-Trump consensus weigh on USD/CNH.", next_cat=_cat_for("USD"), score=cnh_net, evidence={"mom_5d_pct": usdcnh_5d})

        # USDMXN (Fed vs Banxico easing cycle; inspect upcoming MXN high-impact/rate event)
        mxn_cb_hrs = None
        for ue in up_evs:
            if str(ue.get("ccy") or "").upper() == "MXN" and "rate" in _clean_text(ue.get("name")).lower():
                uts = int(ue.get("dateline") or 0)
                if uts > now_ts:
                    hrs = round((uts - now_ts) / 3600.0, 1)
                    if mxn_cb_hrs is None or hrs < mxn_cb_hrs:
                        mxn_cb_hrs = hrs
        usdmxn_px = macro_st.get("usdmxn")
        usdmxn_5d = macro_st.get("usdmxn_5d_pct")
        mxn_px_s = f" @ {float(usdmxn_px):.4f}" if usdmxn_px else ""
        if mxn_cb_hrs is not None and mxn_cb_hrs <= 96.0:
            _set_nav(
                "USDMXN",
                "MIXED",
                f"MIXED — USDMXN{mxn_px_s}: Banxico rate decision in {mxn_cb_hrs:.0f}h (easing toward 6.00%) vs Fed {usd_r:.2f}% hawkishness & high EM carry.",
                next_cat=_cat_for("USD", extra=f"Banxico Rate Decision ({mxn_cb_hrs:.0f}h)"),
                score=0.0,
                evidence={"mxn_cb_hours": mxn_cb_hrs, "mom_5d_pct": usdmxn_5d},
            )
        else:
            mxn_carry = 2.5  # Banxico high real yield carry (~6.25% vs Fed 4.25%) offsets DXY strength when 5d is rangebound
            mxn_mom = 1.2 if (usdmxn_5d is not None and float(usdmxn_5d) >= 0.5) else (-1.2 if (usdmxn_5d is not None and float(usdmxn_5d) <= -0.5) else 0.0)
            mxn_net = round((usd_sc * 0.5) - mxn_carry + mxn_mom, 2)
            mxn_flat = usdmxn_5d is not None and abs(float(usdmxn_5d)) < 0.35
            if mxn_flat or abs(mxn_net) < 1.8:
                mxn_nav = "MIXED"
                mxn_reason = f"MIXED — USDMXN{mxn_px_s} (5d {float(usdmxn_5d or 0.0):+.2f}%): Fed {usd_r:.2f}% / DXY {dxy:.2f} & Banxico easing conflict with +200bp MXN carry cushion."
            else:
                mxn_nav = "LONG" if mxn_net > 0 else "SHORT"
                mxn_reason = f"USDMXN{mxn_px_s} (5d {float(usdmxn_5d or 0.0):+.2f}%): Fed {usd_r:.2f}% / DXY {dxy:.2f} vs Banxico easing."
            _set_nav(
                "USDMXN",
                mxn_nav,
                mxn_reason,
                next_cat=_cat_for("USD"),
                score=mxn_net,
                evidence={"mom_5d_pct": usdmxn_5d, "net": mxn_net},
            )

        # SGD Crosses (MAS S$NEER trades as ~0.55-beta USD basket; inherit G8 thesis + CB gates)
        sgd_px = macro_st.get("usdsgd")
        sgd_offset = round(usd_sc * 0.55, 2)
        for xs_sym, peer_sym, base_c, quote_c in (
            ("EURSGD", "EURUSD", "EUR", "SGD"),
            ("GBPSGD", "GBPUSD", "GBP", "SGD"),
            ("AUDSGD", "AUDUSD", "AUD", "SGD"),
            ("NZDSGD", "NZDUSD", "NZD", "SGD"),
            ("SGDJPY", "USDJPY", "SGD", "JPY"),
        ):
            if xs_sym not in assets:
                continue
            p_ent = assets.get(peer_sym) or {}
            p_nav = str(p_ent.get("narrative") or "MIXED").upper()
            base_c_sc = max(-6.0, min(6.0, _g8_intrinsic(base_c)[0])) if base_c != "SGD" else sgd_offset
            jpy_sc_c = max(-6.0, min(6.0, _g8_intrinsic("JPY")[0]))
            xs_score = round(sgd_offset - jpy_sc_c, 2) if base_c == "SGD" else round(base_c_sc - sgd_offset, 2)
            cb_blk = [c for c in (base_c, quote_c) if c in upcoming_cb_hours and upcoming_cb_hours[c] <= 96.0]
            if base_c == "SGD" and jpy_warn:
                xs_nav = "MIXED"
                xs_reason = f"MIXED — SGDJPY mirrors USDJPY defense (USDSGD ~{float(sgd_px):.4f} MAS steady vs Katayama JPY warning & BoJ {jpy_r:.2f}%)." if sgd_px else "MIXED — SGDJPY blocked by active MoF/Katayama JPY intervention warning."
            elif cb_blk:
                c0 = cb_blk[0]
                xs_nav = "MIXED"
                xs_reason = f"MIXED — {base_c}/{quote_c}: {c0} CB decision in {upcoming_cb_hours[c0]:.0f}h overrides MAS S$NEER basket drift."
            elif p_nav in ("SHORT", "LONG") and abs(xs_score) >= 2.2:
                xs_nav = p_nav
                xs_reason = f"{base_c} weakness vs MAS S$NEER stability ({peer_sym} {p_nav}, net {xs_score:+.1f})." if xs_nav == "SHORT" else f"{base_c} strength vs MAS S$NEER ({peer_sym} {p_nav}, net {xs_score:+.1f})."
            else:
                xs_nav = "MIXED"
                xs_reason = f"MIXED — {base_c}/{quote_c} balanced (MAS S$NEER steady vs {base_c} score {xs_score:+.1f}; {peer_sym} {p_nav})."
            _set_nav(xs_sym, xs_nav, xs_reason, next_cat=_cat_for(base_c, "USD"), score=xs_score, evidence={"peer": peer_sym, "peer_nav": p_nav, "usdsgd": sgd_px})

        # D. Global Equity Indices & Index ETFs (per-region Yahoo 1d/5d + regional CB/PMI drivers)
        spy_5d, spy_1d = macro_st.get("spy_5d_pct"), macro_st.get("spy_1d_pct")
        qqq_5d, qqq_1d = macro_st.get("qqq_5d_pct"), macro_st.get("qqq_1d_pct")
        dji_5d, dji_1d = macro_st.get("dji_5d_pct"), macro_st.get("dji_1d_pct")
        rut_5d, rut_1d = macro_st.get("rut_5d_pct"), macro_st.get("rut_1d_pct")
        dax_5d, dax_1d = macro_st.get("dax_5d_pct"), macro_st.get("dax_1d_pct")
        ftse_5d, ftse_1d = macro_st.get("ftse_5d_pct"), macro_st.get("ftse_1d_pct")
        cac_5d, cac_1d = macro_st.get("cac_5d_pct"), macro_st.get("cac_1d_pct")
        asx_5d, asx_1d = macro_st.get("asx_5d_pct"), macro_st.get("asx_1d_pct")
        smi_5d, smi_1d = macro_st.get("smi_5d_pct"), macro_st.get("smi_1d_pct")
        stoxx_5d, stoxx_1d = macro_st.get("stoxx_5d_pct"), macro_st.get("stoxx_1d_pct")
        aex_5d, aex_1d = macro_st.get("aex_5d_pct"), macro_st.get("aex_1d_pct")
        hsi_5d, hsi_1d = macro_st.get("hsi_5d_pct"), macro_st.get("hsi_1d_pct")
        fxi_5d, fxi_1d = macro_st.get("fxi_5d_pct"), macro_st.get("fxi_1d_pct")
        n225_5d, n225_1d = macro_st.get("n225_5d_pct"), macro_st.get("n225_1d_pct")
        for idx_sym, mom_1d, mom_5d, idx_lbl, reg_ccy in (
            ("SPY", spy_1d, spy_5d, "S&P 500 (SP500.p proxy)", "USD"),
            ("SP500", spy_1d, spy_5d, "US SPX 500 Perp (SP500.p)", "USD"),
            ("SPX500", spy_1d, spy_5d, "US SPX 500 Perp (SP500.p)", "USD"),
            ("QQQ", qqq_1d, qqq_5d, "Nasdaq 100 (NAS100.p proxy)", "USD"),
            ("NDX100", qqq_1d, qqq_5d, "Nasdaq 100 Perp (NAS100.p)", "USD"),
            ("HK50", hsi_1d, hsi_5d, "Hang Seng 50 CFD (HK50.p)", "USD"),
            ("CHINA50", fxi_1d, fxi_5d, "China A50 CFD (CHINA50.p)", "USD"),
            ("JP225", n225_1d, n225_5d, "Nikkei 225 CFD (JP225.p)", "JPY"),
            ("US2000", rut_1d, rut_5d, "US Russell 2000 CFD (US2000.p)", "USD"),
            ("US30", dji_1d, dji_5d, "Dow Jones 30 CFD (US30)", "USD"),
            ("DJ30", dji_1d, dji_5d, "Dow Jones 30 CFD (US30)", "USD"),
            ("GER30", dax_1d, dax_5d, "Germany 40 / DAX CFD (GER30)", "EUR"),
            ("GER40", dax_1d, dax_5d, "Germany 40 / DAX CFD (GER30)", "EUR"),
            ("UK100", ftse_1d, ftse_5d, "UK FTSE 100 CFD (UK100)", "GBP"),
            ("FR40", cac_1d, cac_5d, "France CAC 40 CFD (FRA40)", "EUR"),
            ("AU200", asx_1d, asx_5d, "Australia ASX 200 CFD (AUS200)", "AUD"),
            ("SWISS20", smi_1d, smi_5d, "Swiss SMI 20 CFD (SWI20)", "CHF"),
            ("STOXX50", stoxx_1d, stoxx_5d, "Euro Stoxx 50 CFD (EUSTX50)", "EUR"),
            ("NETH25", aex_1d, aex_5d, "Netherlands AEX 25 CFD (NTH25)", "EUR"),
        ):
            if idx_sym not in assets:
                continue
            eq_bull = (
                (3.0 if usd_r < 3.75 else 0.0)
                + (3.0 if us10y < 4.50 else 0.0)
                + (2.5 if vix < 18.0 else 0.0)
                + min(3.0, 0.4 * float(usd_art.get("bear", 0.0)))
                + (1.5 if (mom_5d is not None and float(mom_5d) >= 1.5) else 0.0)
            )
            eq_bear = (
                (3.0 if usd_r >= 4.00 else 0.0)
                + (3.0 if us10y >= 4.75 else 0.0)
                + (3.0 if vix >= 21.0 else (1.5 if vix >= 18.5 else 0.0))
                + min(3.0, 0.4 * float(usd_art.get("bull", 0.0)))
                + (1.2 if (mom_5d is not None and float(mom_5d) <= -1.0) else 0.0)
                + (0.7 if (mom_1d is not None and float(mom_1d) <= -0.8) else 0.0)
            )
            if reg_ccy in ("EUR", "GBP") and float(theme_scores.get(reg_ccy, {}).get("bear", 0.0)) >= 1.5:
                eq_bear += 0.8
            elif reg_ccy == "AUD" and float(theme_scores.get("AUD", {}).get("bear", 0.0)) >= 1.5:
                eq_bear += 0.7
            elif reg_ccy == "JPY" and jpy_r >= 1.00:
                eq_bear += 0.6
            eq_net = round(eq_bull - eq_bear, 2)
            eq_conf = round(min(eq_bull, eq_bear) / max(eq_bull, eq_bear, 1e-6), 2)
            m_note = f"; 1d {float(mom_1d):+.2f}% / 5d {float(mom_5d):+.2f}%" if (mom_1d is not None and mom_5d is not None) else (f"; 5d {float(mom_5d):+.2f}%" if mom_5d is not None else "")
            if eq_conf >= 0.65 and abs(eq_net) < 3.0:
                eq_nav = "MIXED"
                eq_reason = f"MIXED — {idx_lbl} Fed {usd_r:.2f}% / US10Y {us10y:.2f}% vs easing/flow offset (conflict {eq_conf:.2f}){m_note}."
            elif eq_net > 0:
                eq_nav = "LONG"
                eq_reason = f"Equity risk-on tailwind for {idx_lbl}: Fed {usd_r:.2f}%, US10Y {us10y:.2f}%, calm VIX {vix:.2f}{m_note}."
            else:
                eq_nav = "SHORT"
                eq_vix_tag = f"VIX {vix:.2f} risk-off" if vix_riskoff else f"VIX {vix:.2f}"
                eq_reason = f"Hawkish Fed ({usd_r:.2f}%), US10Y {us10y:.2f}%, DXY {dxy:.2f} & {eq_vix_tag} weigh on {idx_lbl}{m_note}."
            _set_nav(
                idx_sym,
                eq_nav,
                eq_reason,
                next_cat=_cat_for(reg_ccy if reg_ccy != "USD" else "USD", "USD"),
                score=eq_net,
                evidence={"bull": round(eq_bull, 2), "bear": round(eq_bear, 2), "conflict": eq_conf, "mom_1d_pct": mom_1d, "mom_5d_pct": mom_5d},
            )

        # E. Single-Stock Equities (13 Tight-Spread FundedNext Stocks — regional macro + news hits + 1d/5d trend)
        eq_corpus = " ".join(
            [str(h) for h in clean_headlines[:40]]
            + [
                _clean_text(a.get("title")) + " " + _clean_text(a.get("preview"))
                for a in articles_list[:60]
            ]
        )
        stock_specs = (
            ("NVDA", "nvda", "NVIDIA (NVDA)", "US_TECH", r"nvidia|nvda|jensen huang|ai chip|blackwell|rubin"),
            ("MSFT", "msft", "Microsoft (MSFT)", "US_TECH", r"microsoft|msft|azure|copilot"),
            ("AAPL", "aapl", "Apple (AAPL)", "US_TECH", r"\bapple\b|aapl|iphone"),
            ("GOOGL", "googl", "Alphabet (GOOGL)", "US_TECH", r"alphabet|googl|\bgoogle\b|waymo"),
            ("AMZN", "amzn", "Amazon (AMZN)", "US_TECH", r"amazon|amzn|\baws\b"),
            ("META", "meta", "Meta Platforms (META)", "US_TECH", r"meta platforms|\bmeta\b|instagram|whatsapp"),
            ("TSLA", "tsla", "Tesla (TSLA)", "US_TECH", r"tesla|tsla|musk"),
            ("AMD", "amd", "AMD (AMD)", "US_TECH", r"\bamd\b|advanced micro|lisa su"),
            ("BABA", "baba", "Alibaba (BABA)", "CHINA_ADR", r"alibaba|baba|china tech"),
            ("MC", "mc", "LVMH (MC.PA)", "EU_LUX", r"\blvmh\b|louis vuitton|bernard arnault|french luxury|luxury"),
            ("MBG", "mbg", "Mercedes-Benz (MBG.DE)", "EU_CYC", r"mercedes|daimler|\bmbg\b|german auto|car sales"),
            ("ADS", "ads", "Adidas (ADS.DE)", "EU_CYC", r"adidas|\bads\b"),
            ("BAYN", "bayn", "Bayer (BAYN.DE)", "EU_PHARMA", r"bayer|asundexian|bayn|stroke|roundup"),
        )
        for s_sym, qk, s_lbl, bucket_grp, news_pat in stock_specs:
            if s_sym not in assets:
                continue
            s_px = macro_st.get(qk)
            s_1d = macro_st.get(f"{qk}_1d_pct")
            s_5d = macro_st.get(f"{qk}_5d_pct")
            sb, sb_r = 0.0, 0.0
            if bucket_grp == "US_TECH":
                if usd_r >= 4.00 and us10y_elevated:
                    sb_r += 1.4
                if vix_riskoff:
                    sb_r += 1.1
                elif vix < 18.0:
                    sb += 0.9
                if qqq_5d is not None and float(qqq_5d) <= -1.2:
                    sb_r += 0.8
            elif bucket_grp == "CHINA_ADR":
                if hsi_5d is not None and float(hsi_5d) <= -1.2:
                    sb_r += 1.0
                if float(cnh_art.get("bull", 0.0)) >= 1.5:
                    sb += 1.0
                if float(cnh_art.get("bear", 0.0)) >= 1.5:
                    sb_r += 0.9
                if dxy_strong:
                    sb_r += 0.7
            else:
                if us10y_elevated or vix_riskoff:
                    sb_r += 1.1
                if float(theme_scores.get("EUR", {}).get("bear", 0.0)) >= 1.5:
                    sb_r += 1.0
                if bucket_grp == "EU_LUX" and float(cnh_art.get("bear", 0.0)) >= 1.0:
                    sb_r += 0.6

            if s_5d is not None:
                if float(s_5d) <= -3.0:
                    sb_r += 1.8
                elif float(s_5d) <= -1.0:
                    sb_r += 0.9
                elif float(s_5d) >= 1.0:
                    sb += 1.5
            if s_1d is not None:
                if float(s_1d) <= -1.5:
                    sb_r += 1.1
                elif float(s_1d) <= -0.5:
                    sb_r += 0.5
                elif float(s_1d) >= 1.0:
                    sb += 1.5
                elif float(s_1d) >= 0.3:
                    sb += 0.7

            s_hits = [m.group(0) for m in re.finditer(news_pat, eq_corpus, re.I)]
            hit_s = f" (FF mentions: {', '.join(dict.fromkeys(h.lower() for h in s_hits[:2]))})" if s_hits else ""

            sb = round(sb, 2)
            sb_r = round(sb_r, 2)
            s_net = round(sb - sb_r, 2)
            s_conf = round(min(sb, sb_r) / max(sb, sb_r, 0.1), 2)
            s_px_s = f" @ EUR {float(s_px):.2f}" if (s_px and bucket_grp.startswith("EU_")) else (f" @ ${float(s_px):.2f}" if s_px else "")
            s_pct_s = f" ({float(s_1d):+.2f}% 1d / {float(s_5d):+.2f}% 5d)" if (s_1d is not None and s_5d is not None) else ""
            opposite_sign = (s_1d is not None and s_5d is not None and float(s_1d) * float(s_5d) < 0 and (abs(float(s_1d)) >= 0.3 and abs(float(s_5d)) >= 0.4))
            weekly_flat = s_5d is not None and abs(float(s_5d)) < 0.5
            if opposite_sign or weekly_flat or s_conf >= 0.42 or abs(s_net) < 2.2:
                s_nav = "MIXED"
                s_reason = f"MIXED — {s_lbl}{s_px_s}{s_pct_s}: macro pressure (Fed {usd_r:.2f}%, US10Y {us10y:.2f}%, VIX {vix:.2f}) vs intraday/5d divergence{hit_s} (conflict {s_conf:.2f})."
            elif s_net <= -2.2:
                s_nav = "SHORT"
                s_reason = f"{s_lbl}{s_px_s}{s_pct_s}: Hawkish/contraction backdrop (US10Y {us10y:.2f}%, VIX {vix:.2f}) aligns with dual 1d/5d breakdown{hit_s}."
            else:
                s_nav = "LONG"
                s_reason = f"{s_lbl}{s_px_s}{s_pct_s}: Outperforming macro pressure with aligned 1d/5d strength{hit_s}."
            _set_nav(
                s_sym,
                s_nav,
                s_reason,
                next_cat=_cat_for("EUR" if bucket_grp.startswith("EU_") else "USD", "USD"),
                score=s_net,
                evidence={"bull": sb, "bear": sb_r, "conflict": s_conf, "px": s_px, "mom_1d_pct": s_1d, "mom_5d_pct": s_5d},
            )
    else:
        # Lightweight deterministic fallback (preserves unit test / offline mode when only events+headlines+quotes passed)
        if not dxy_strong and not us10y_elevated:
            _set_nav("XAU", "LONG", f"DXY cooled <103.5 ({dxy:.2f}) & US10Y <4.65% ({us10y:.2f}%) — haven/yield tailwind.")
            _set_nav("XAG", "LONG", f"DXY cooled <103.5 ({dxy:.2f}) & US10Y <4.65% ({us10y:.2f}%) — silver tailwind.")
        elif dxy_strong and us10y_elevated:
            cur_xau_r = str(assets.get("XAU", {}).get("reason") or f"Hawkish Fed {usd_r:.2f}%, DXY {dxy:.2f} >= 104.5 & US10Y {us10y:.2f}% >= 4.75%.")
            cur_xag_r = str(assets.get("XAG", {}).get("reason") or f"Hawkish Fed {usd_r:.2f}%, DXY {dxy:.2f}, US10Y {us10y:.2f}% & VIX {vix:.2f} drag.")
            _set_nav("XAU", "SHORT", cur_xau_r)
            _set_nav("XAG", "SHORT", cur_xag_r)
        else:
            _set_nav("XAU", "MIXED", f"MIXED — DXY ({dxy:.2f}) / US10Y ({us10y:.2f}%) in transition band.")
            _set_nav("XAG", "MIXED", f"MIXED — DXY ({dxy:.2f}) / US10Y ({us10y:.2f}%) in transition band.")

        crypto_fb_syms = [cs for cs in ("BTC", "ETH", "XLM", "SOL", "XRP", "HYPE", "XMR", "DASH", "YFI", "AAVE", "BCH") if cs in assets]
        if btc >= crypto_lv["btc_bull"] and vix < crypto_lv["vix_calm"]:
            for cs in crypto_fb_syms:
                _set_nav(cs, "MIXED", f"BTC ${btc:,.0f} >= {crypto_lv['btc_bull']:,.0f} with calm VIX ({vix:.1f}) — tightening downtrend paused (MIXED).")
                assets[cs].pop("evidence_valid_until", None)
        elif btc < crypto_lv["btc_bear"] and usd_r >= crypto_lv["usd_r_hawkish"] and vix_riskoff:
            for cs in crypto_fb_syms:
                cur_r = str(assets.get(cs, {}).get("reason") or f"Warsh tightening + elevated VIX ({vix:.2f}) risk-off.")
                _set_nav(cs, "SHORT", cur_r)
                assets[cs].pop("evidence_valid_until", None)
        else:
            for cs in crypto_fb_syms:
                _set_nav(cs, "MIXED", f"MIXED — BTC ${btc:,.0f}, Fed {usd_r:.2f}%, VIX {vix:.2f} transition band.")
                assets[cs].pop("evidence_valid_until", None)

        if jpy_r >= 1.50 and new_surprises.get("JPY", 0) >= 0:
            _set_nav("USDJPY", "SHORT", f"BoJ hiked policy rate to {jpy_r:.2f}% with active JPY defense.")
        elif jpy_warn:
            _set_nav("USDJPY", "MIXED", str(assets.get("USDJPY", {}).get("reason") or "MIXED — MoF/Katayama verbal warning vs US10Y."))

        if eur_r >= usd_r - 0.50 and dxy < 103.5:
            _set_nav("EURUSD", "MIXED", f"ECB tightened gap (EUR {eur_r:.2f}% vs USD {usd_r:.2f}%) with DXY < 103.5.")
        if chf_r <= 0.25 and usd_r - chf_r >= 3.50:
            _set_nav("USDCHF", "LONG", f"Policy spread +{int(round((usd_r - chf_r) * 100))}bp (Fed {usd_r:.2f}% vs SNB {chf_r:.2f}%).")
        if gbp_r <= usd_r and new_surprises.get("GBP", 0) <= 0 and dxy_strong:
            _set_nav("GBPUSD", "SHORT", str(assets.get("GBPUSD", {}).get("reason") or "DXY strength + UK growth drag."))

        for idx_sym in ("SPY", "SP500", "SPX500", "QQQ", "NDX100", "US30", "DJ30", "GER30", "GER40", "UK100", "FR40", "AU200", "SWISS20", "STOXX50", "NETH25", "HK50", "CHINA50", "JP225", "US2000"):
            if idx_sym in assets:
                if usd_r < 3.75 and not us10y_elevated and vix < 18.0:
                    _set_nav(idx_sym, "LONG", f"Dovish Fed {usd_r:.2f}%, US10Y {us10y:.2f}% & low VIX {vix:.2f} risk-on tailwind.")
                elif usd_r >= 4.00 and us10y_elevated and vix_riskoff:
                    cur_ir = str(assets.get(idx_sym, {}).get("reason") or f"Hawkish Fed {usd_r:.2f}%, US10Y {us10y:.2f}% & VIX {vix:.2f} risk-off.")
                    _set_nav(idx_sym, "SHORT", cur_ir)
                else:
                    _set_nav(idx_sym, "MIXED", f"MIXED — US10Y {us10y:.2f}% / VIX {vix:.2f} transition band.")

    # Dynamically refresh top-level regime_summary so it never drifts behind macro_state
    nxt["regime_summary"] = (
        f"Fed {usd_r:.2f}%, DXY {dxy:.2f}, US10Y {us10y:.2f}%, VIX {vix:.2f}, "
        f"BTC ${btc:,.0f}, SNB {chf_r:.2f}% ({'+' if chf_r <= 0.25 else ''}{int(round((usd_r - chf_r) * 100))}bp)"
        + (", Katayama JPY defense" if jpy_warn else "")
    )

    if clean_headlines:
        nxt["latest_ff_headlines"] = clean_headlines[:150]
    macro_st["processed_ff_ids"] = sorted(processed)[-1500:]
    if changes:
        nxt["updated_at_utc"] = now_s
        macro_st["last_changes"] = (changes + list(macro_st.get("last_changes") or []))[:30]
    nxt["last_check_utc"] = now_s
    return nxt, changes


def run_once(
    json_path: Path = MACRO_NARRATIVE_PATH,
    cdp_url: str = "http://127.0.0.1:9222",
    *,
    max_article_fetches: int = 250,
    max_external_fetches: int = 30,
    dry_run: bool = False,
) -> dict[str, Any]:
    ff_res = fetch_ff_live_via_cdp(
        cdp_url,
        max_article_fetches=max_article_fetches,
        max_external_fetches=max_external_fetches,
    )
    if ff_res.get("ok"):
        etf_res = fetch_coinglass_etf_via_cdp(cdp_url)
        try:
            _prev_cfg = json.loads(json_path.read_text(encoding="utf-8"))
            _prev_inflow = (_prev_cfg.get("macro_state") or {}).get("coinglass_inflow_outflow") or {}
            _rot_off = int(_prev_inflow.get("rotation_offset") or 0)
            _cat_syms = list((_prev_cfg.get("assets") or {}).keys())
        except Exception:
            _rot_off = 0
            _cat_syms = []
        inflow_res = fetch_coinglass_inflow_outflow_via_cdp(
            cdp_url,
            rotation_offset=_rot_off,
            batch_size=10,
            catalog_symbols=_cat_syms,
        )
        try:
            x_res = fetch_x_feed_via_cdp(cdp_url)
        except Exception as exc:
            x_res = {"ok": False, "reason": f"cdp_x_exc:{exc}", "posts": [], "handles_seen": []}
    else:
        etf_res = {"ok": False, "reason": "skipped_ff_failed", "assets": {}, "market": {}, "coinbase_premium": {}}
        inflow_res = {"ok": False, "reason": "skipped_ff_failed", "assets": {}, "next_rotation_offset": 0}
        x_res = {"ok": False, "reason": "skipped_ff_failed", "posts": [], "handles_seen": []}

    quotes = fetch_macro_quotes()
    with (nullcontext() if dry_run else narrative_write_lock(json_path)):
        cfg = json.loads(json_path.read_text(encoding="utf-8"))
        attempt_ts = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        if ff_res.get("ok"):
            nxt_cfg, changes = evaluate_narrative_updates(
                cfg,
                events=ff_res.get("events") or [],
                headlines=ff_res.get("headlines") or [],
                quotes=quotes,
                upcoming_events=ff_res.get("upcoming_events") or [],
                event_details=ff_res.get("event_details") or {},
                news_articles=ff_res.get("news_articles") or {},
                etf_data=etf_res,
                x_data=x_res,
            )
        else:
            # Fail-closed guard: preserve existing narratives, scores & last_check_utc so
            # consecutive FF pull failures cannot mask staleness past NARRATIVE_STALE_TTL_SEC.
            nxt_cfg = copy.deepcopy(cfg)
            macro_st = nxt_cfg.setdefault("macro_state", {})
            macro_st["last_failed_check_utc"] = attempt_ts
            for qk in (
                "dxy", "us10y", "vix", "btc", "xau", "xag", "wti",
                "gld", "gld_1d_pct", "gld_5d_pct", "slv", "slv_1d_pct", "slv_5d_pct",
                "spy", "spy_1d_pct", "spy_5d_pct", "qqq", "qqq_1d_pct", "qqq_5d_pct",
            ):
                if qk in quotes and quotes[qk] is not None and (qk.endswith("_pct") or float(quotes[qk]) > 0):
                    macro_st[qk] = quotes[qk]
            _record_quotes_freshness(macro_st, quotes, attempt_ts)
            changes = []

        poll_ts = str(nxt_cfg.get("last_check_utc") or attempt_ts) if ff_res.get("ok") else attempt_ts
        nxt_cfg.setdefault("macro_state", {})["last_etf_poll"] = {
            "ok": bool(etf_res.get("ok")),
            "reason": etf_res.get("reason", "ok"),
            "assets_count": len(etf_res.get("assets") or {}),
            "daily_net_inflow_usd": (etf_res.get("market") or {}).get("daily_net_inflow_usd"),
            "last_week_usd": (etf_res.get("market") or {}).get("last_week_usd"),
            "ts": poll_ts,
        }
        prev_inflow_st = dict((nxt_cfg.get("macro_state") or {}).get("coinglass_inflow_outflow") or {})
        merged_inflow_assets = dict(prev_inflow_st.get("assets") or {})
        if inflow_res.get("ok"):
            for sym_k, sym_v in (inflow_res.get("assets") or {}).items():
                merged_inflow_assets[sym_k] = sym_v
            nxt_cfg.setdefault("macro_state", {})["coinglass_inflow_outflow"] = {
                "updated_at_utc": inflow_res.get("updated_at_utc") or poll_ts,
                "rotation_offset": int(inflow_res.get("next_rotation_offset") or 0),
                "pool_size": int(inflow_res.get("pool_size") or 0),
                "last_batch": list((inflow_res.get("assets") or {}).keys()),
                "assets": merged_inflow_assets,
            }
        nxt_cfg.setdefault("macro_state", {})["last_inflow_poll"] = {
            "ok": bool(inflow_res.get("ok")),
            "reason": inflow_res.get("reason", "ok"),
            "batch_count": len(inflow_res.get("assets") or {}),
            "total_tracked": len(merged_inflow_assets),
            "rotation_offset": int(inflow_res.get("next_rotation_offset") or 0),
            "ts": poll_ts,
        }
        x_posts_seen = x_res.get("posts") or []
        nxt_cfg.setdefault("macro_state", {})["last_x_poll"] = {
            "ok": bool(x_res.get("ok")),
            "reason": x_res.get("reason", "ok"),
            "posts_seen": len(x_posts_seen),
            "handles_seen": list(x_res.get("handles_seen") or [])[:30],
            "latest_post_utc": x_posts_seen[0].get("iso") if x_posts_seen else None,
            "ts": poll_ts,
        }
        news_items = ff_res.get("news_items") or []
        news_span = None
        if news_items:
            ts_list = [int(x.get("ts") or 0) for x in news_items if int(x.get("ts") or 0) > 0]
            if ts_list:
                news_span = (
                    f"{datetime.fromtimestamp(min(ts_list), tz=timezone.utc).strftime('%Y-%m-%d %H:%MZ')} -> "
                    f"{datetime.fromtimestamp(max(ts_list), tz=timezone.utc).strftime('%Y-%m-%d %H:%MZ')}"
                )
        nxt_cfg.setdefault("macro_state", {})["upcoming_events"] = [
            {
                "dateline": int(ev.get("dateline") or 0),
                "ccy": str(ev.get("ccy") or "").upper(),
                "impact": str(ev.get("impact") or "").lower(),
                "name": str(ev.get("name") or "")[:120],
            }
            for ev in sorted(ff_res.get("upcoming_events") or [], key=lambda x: int(x.get("dateline") or 0))
            if int(ev.get("dateline") or 0) > 0 and str(ev.get("impact") or "").lower() in ("high", "medium")
        ][:200] if ff_res.get("ok") else list((nxt_cfg.get("macro_state") or {}).get("upcoming_events") or [])
        nxt_cfg.setdefault("macro_state", {})["last_ff_poll"] = {
            "ok": bool(ff_res.get("ok")),
            "reason": ff_res.get("reason", "ok"),
            "calendar_days": int(ff_res.get("calendar_days") or 0),
            "events_seen": len(ff_res.get("events") or []),
            "upcoming_high_med": len(ff_res.get("upcoming_events") or []),
            "headlines_seen": len(news_items) if news_items else len(ff_res.get("headlines") or []),
            "details_cached": len(ff_res.get("event_details") or {}),
            "articles_cached": len(ff_res.get("news_articles") or {}),
            "news_span": news_span,
            "ts": poll_ts,
        }
        etf_cnt = len(etf_res.get("assets") or {})
        inflow_batch_cnt = len(inflow_res.get("assets") or {})
        inflow_tot_cnt = len(merged_inflow_assets)
        x_cnt = len(x_posts_seen)
        ff_ev_cnt = len(ff_res.get("events") or [])
        ff_art_cnt = len(ff_res.get("news_articles") or {})
        checklist_obj = {
            "etf": {"checked": bool(etf_res.get("ok")) and etf_cnt >= 4, "assets_count": etf_cnt},
            "inflow_outflow_history": {
                "checked": bool(inflow_res.get("ok")) and inflow_batch_cnt >= 5,
                "batch_count": inflow_batch_cnt,
                "total_tracked": inflow_tot_cnt,
                "rotation_offset": int(inflow_res.get("next_rotation_offset") or 0),
            },
            "x": {"checked": bool(x_res.get("ok")) and x_cnt >= 100, "posts_seen": x_cnt},
            "forexfactory": {"checked": bool(ff_res.get("ok")) and ff_ev_cnt > 0, "events_seen": ff_ev_cnt, "articles_cached": ff_art_cnt},
        }
        checklist_lines = [
            f"[{'x' if checklist_obj['etf']['checked'] else ' '}] CoinGlass ETFs ({etf_cnt} assets)",
            f"[{'x' if checklist_obj['inflow_outflow_history']['checked'] else ' '}] CoinGlass Inflow/Outflow History ({inflow_batch_cnt} rotated / {inflow_tot_cnt} tracked)",
            f"[{'x' if checklist_obj['x']['checked'] else ' '}] X Feed ({x_cnt} posts)",
            f"[{'x' if checklist_obj['forexfactory']['checked'] else ' '}] ForexFactory ({ff_ev_cnt} events, {ff_art_cnt} articles)",
        ]
        nxt_cfg.setdefault("macro_state", {})["narrative_checklist"] = {
            "ts": poll_ts,
            "sources": checklist_obj,
            "lines": checklist_lines,
        }

        if not dry_run:
            tmp = json_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(nxt_cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            tmp.replace(json_path)

    if not dry_run:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(
                f"{poll_ts} ok={ff_res.get('ok')} reason={ff_res.get('reason','ok')} "
                f"events={len(ff_res.get('events') or [])} details={len(ff_res.get('event_details') or {})} "
                f"articles={len(ff_res.get('news_articles') or {})} quotes={quotes} changes={changes}\n"
            )

    summary_assets = {
        k: {"narrative": v.get("narrative"), "tradeable": v.get("tradeable"), "score": v.get("conviction_score")}
        for k, v in (nxt_cfg.get("assets") or {}).items()
    }
    return {
        "ok": True,
        "dry_run": dry_run,
        "ff_ok": ff_res.get("ok"),
        "etf_ok": bool(etf_res.get("ok")),
        "inflow_ok": bool(inflow_res.get("ok")),
        "x_ok": bool(x_res.get("ok")),
        "reason": ff_res.get("reason", "ok"),
        "etf_reason": etf_res.get("reason", "ok"),
        "inflow_reason": inflow_res.get("reason", "ok"),
        "x_reason": x_res.get("reason", "ok"),
        "x_posts_seen": len(x_res.get("posts") or []),
        "narrative_checklist": nxt_cfg.get("macro_state", {}).get("narrative_checklist", {}),
        "coverage": nxt_cfg.get("macro_state", {}).get("detail_reading_coverage", {}),
        "etf_summary": nxt_cfg.get("macro_state", {}).get("coinglass_etf", {}),
        "inflow_summary": nxt_cfg.get("macro_state", {}).get("last_inflow_poll", {}),
        "x_summary": nxt_cfg.get("macro_state", {}).get("last_x_poll", {}),
        "quotes": quotes,
        "changes": changes,
        "assets": summary_assets,
    }


def _ema_last(vals: list[float], period: int) -> float | None:
    if len(vals) < period:
        return None
    alpha = 2.0 / (period + 1.0)
    prev = sum(vals[:period]) / float(period)
    for v in vals[period:]:
        prev = alpha * v + (1.0 - alpha) * prev
    return prev


def _fetch_json_pub(url: str, timeout_s: float = 4.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "AntigravityNarrativeV2/1.0"})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_binance_fast_inputs(sym: str) -> tuple[dict[str, Any] | None, str | None]:
    """Zero-CDP public Binance Futures telemetry -> `(fast_inputs, ema233_dir)` (graceful N/A on error)."""
    from liquidation_terminal.engine.narrative_v2 import rolling_zscore_last

    pair = f"{sym}USDT"
    fast_in: dict[str, Any] = {}
    ema233_dir: str | None = None
    try:
        k30 = _fetch_json_pub(f"https://fapi.binance.com/fapi/v1/klines?symbol={pair}&interval=30m&limit=260")
        if isinstance(k30, list) and len(k30) >= 240:
            # Drop still-forming tail bar for causal stability
            closed = k30[:-1]
            closes = [float(x[4]) for x in closed]
            highs = [float(x[2]) for x in closed]
            lows = [float(x[3]) for x in closed]
            vols = [float(x[5]) for x in closed]
            tbvs = [float(x[9]) for x in closed]
            # 1) Fast trend slope: (EMA89 - EMA233) / ATR14
            e89 = _ema_last(closes, 89)
            e233 = _ema_last(closes, 233)
            trs = [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])) for i in range(1, len(closes))]
            atr14 = _ema_last(trs, 14) or (highs[-1] - lows[-1])
            if e89 is not None and e233 is not None and atr14 and atr14 > 0.0:
                fast_in["fast_slope_atr"] = round(max(-6.0, min(6.0, (e89 - e233) / atr14)), 4)
            # 2) Rolling taker delta / volume imbalance z-score (48-bar CVD proxy)
            deltas = [(2.0 * tbvs[i] - vols[i]) / max(vols[i], 1e-9) for i in range(max(0, len(closes) - 64), len(closes))]
            cz = rolling_zscore_last(deltas, min_samples=16)
            if cz is not None:
                fast_in["cvd_div_z"] = round(cz, 4)
            # Store 2-bar price return sign for OI quadrant
            px_ret_1h = (closes[-1] - closes[-3]) / max(closes[-3], 1e-9) if len(closes) >= 3 else 0.0
        else:
            px_ret_1h = 0.0
    except Exception:
        return None, None

    try:
        k4h = _fetch_json_pub(f"https://fapi.binance.com/fapi/v1/klines?symbol={pair}&interval=4h&limit=245")
        if isinstance(k4h, list) and len(k4h) >= 235:
            c4 = [float(x[4]) for x in k4h[:-1]]
            e4 = _ema_last(c4, 233)
            if e4 is not None and e4 > 0.0:
                ema233_dir = "SHORT" if c4[-1] < e4 else "LONG"
    except Exception:
        pass

    try:
        oih = _fetch_json_pub(f"https://fapi.binance.com/futures/data/openInterestHist?symbol={pair}&period=30m&limit=6")
        if isinstance(oih, list) and len(oih) >= 3:
            oi0 = float(oih[-3]["sumOpenInterestValue"])
            oi1 = float(oih[-1]["sumOpenInterestValue"])
            oi_chg = (oi1 - oi0) / max(oi0, 1e-9)
            if abs(oi_chg) > 0.0005 and abs(px_ret_1h) > 0.0005:
                if px_ret_1h > 0 and oi_chg > 0:
                    fast_in["oi_quadrant"] = 1.0   # New longs
                elif px_ret_1h > 0 and oi_chg < 0:
                    fast_in["oi_quadrant"] = 0.5   # Short covering
                elif px_ret_1h < 0 and oi_chg < 0:
                    fast_in["oi_quadrant"] = -0.5  # Long liquidation
                else:
                    fast_in["oi_quadrant"] = -1.0  # New shorts
            else:
                fast_in["oi_quadrant"] = 0.0
    except Exception:
        pass

    try:
        fr_rows = _fetch_json_pub(f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={pair}&limit=60")
        if isinstance(fr_rows, list) and len(fr_rows) >= 15:
            rates = [float(x["fundingRate"]) for x in fr_rows]
            fz = rolling_zscore_last(rates, min_samples=12)
            if fz is not None:
                # Crowded positive funding increases long-squeeze fragility -> contrarian tilt when paired with CVD/OI
                fast_in["funding_z"] = round(-fz, 4)
    except Exception:
        pass

    return (fast_in if fast_in else None), ema233_dir


def run_fast_v2_cycle(
    *,
    json_path: Path = MACRO_NARRATIVE_PATH,
    dry_run: bool = False,
    fetch_live_binance: bool = True,
    binance_syms: tuple[str, ...] = ("BTC", "ETH", "SOL", "XRP", "LINK", "AAVE", "UNI", "LTC", "BCH", "XAU", "XAG", "ADA", "AVAX", "DOGE", "BNB"),
) -> dict[str, Any]:
    """Zero-CDP fast narrative enrichment: live Binance `s_fast` + cached CoinGlass ETF/CB `s_slow` + PIT JSONL."""
    from concurrent.futures import ThreadPoolExecutor
    from liquidation_terminal.engine.narrative_v2 import (
        NARRATIVE_HISTORY_PATH,
        append_narrative_history,
        compute_asset_narrative_v2,
    )

    now_ts = time.time()
    cfg = json.loads(json_path.read_text(encoding="utf-8")) if json_path.is_file() else {"assets": {}}
    assets = cfg.get("assets") or {}
    macro_st = cfg.get("macro_state") or {}
    upcoming = macro_st.get("upcoming_events") or []
    cg_etf = macro_st.get("coinglass_etf") or {}
    cg_assets = cg_etf.get("assets") or {}
    cb_prem = cg_etf.get("coinbase_premium") or {}
    cb_z = cb_prem.get("zscore_1y")
    etf_age_s: float | None = None
    if cg_etf.get("updated_at_utc"):
        try:
            dt_e = datetime.fromisoformat(str(cg_etf["updated_at_utc"]))
            if dt_e.tzinfo is None:
                dt_e = dt_e.replace(tzinfo=timezone.utc)
            etf_age_s = max(0.0, now_ts - dt_e.timestamp())
        except Exception:
            etf_age_s = None

    fast_map: dict[str, tuple[dict[str, Any] | None, str | None]] = {}
    if fetch_live_binance:
        targets = [s for s in binance_syms if s in assets]
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {s: ex.submit(_fetch_binance_fast_inputs, s) for s in targets}
            for s, fut in futs.items():
                try:
                    fast_map[s] = fut.result(timeout=15.0)
                except Exception:
                    fast_map[s] = (None, None)

    crypto_set = {"BTC", "ETH", "SOL", "XRP", "HYPE", "LINK", "AAVE", "UNI", "LTC", "BCH", "ADA", "DOGE", "AVAX", "BNB", "DOT", "NEAR", "ATOM", "FIL", "XLM", "XMR", "ZEC", "DASH", "TRX", "NEO", "VET", "GRT", "YFI", "ZRX"}
    btc_etf = cg_assets.get("BTC") or {}
    records: list[dict[str, Any]] = []
    for sym, entry in sorted(assets.items()):
        if not isinstance(entry, Mapping):
            continue
        sk = clean_narrative_symbol(sym)
        if not sk:
            continue
        is_metal = sk in ("XAU", "XAG", "XPT", "XPD")
        is_crypto = sk in crypto_set
        ac = "METALS" if is_metal else ("CRYPTO" if is_crypto else "FX")

        slow_in: dict[str, Any] = {}
        if is_crypto:
            src_etf = cg_assets.get(sk) or (btc_etf if sk != "BTC" else None)
            if isinstance(src_etf, Mapping) and src_etf.get("flow_5d_usd") is not None:
                aum = float(src_etf.get("total_aum_usd") or src_etf.get("total_market_cap_usd") or 1e9)
                pct5 = float(src_etf["flow_5d_usd"]) / max(aum, 1e6) * 100.0
                scale_w = 1.0 if sk in cg_assets else 0.5
                slow_in["etf_5d_aum_z"] = max(-3.5, min(3.5, pct5 * scale_w))
            if cb_z is not None:
                slow_in["cb_prem_3d_z"] = max(-3.5, min(3.5, float(cb_z)))
        elif is_metal:
            m_pct = macro_st.get("gld_5d_pct") if sk == "XAU" else (macro_st.get("slv_5d_pct") if sk == "XAG" else None)
            if m_pct is not None:
                slow_in["etf_flow_z"] = max(-3.5, min(3.5, float(m_pct) / 2.0))

        fast_in, e233_dir = fast_map.get(sk, (None, None))
        v2 = compute_asset_narrative_v2(
            sk,
            asset_class=ac,
            now_ts=now_ts,
            slow_inputs=slow_in or None,
            slow_age_sec=(etf_age_s if (slow_in and etf_age_s is not None) else (0.0 if slow_in else None)),
            fast_inputs=fast_in,
            fast_age_sec=(0.0 if fast_in else None),
            ema233_dir=e233_dir,
            upcoming_events=upcoming,
        )
        records.append(v2)
        if not dry_run:
            entry["score"] = v2["score"]
            entry["confidence"] = v2["confidence"]
            entry["conflict"] = v2["conflict"]
            entry["s_slow"] = v2["s_slow"]
            entry["s_event"] = v2["s_event"]
            entry["s_fast"] = v2["s_fast"]
            entry["layer_health"] = v2["layer_health"]
            entry["flash_reversal"] = v2["flash_reversal"]
            entry["event_blackout"] = v2["event_blackout"]
            entry["event_blackout_reason"] = v2["event_blackout_reason"]
    if not dry_run and records:
        cfg["version"] = "macro-news-narrative-v2"
        cfg.setdefault("narrative_policy", "shadow")
        cfg["fast_check_utc"] = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat()
        with narrative_write_lock(json_path):
            tmp = json_path.with_suffix(".json.v2.tmp")
            tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            tmp.replace(json_path)
        append_narrative_history(records, NARRATIVE_HISTORY_PATH)
    live_fast_cnt = sum(1 for r in records if r["s_fast"] is not None)
    live_slow_cnt = sum(1 for r in records if r["s_slow"] is not None)
    flash_syms = [r["sym"] for r in records if r["flash_reversal"]]
    return {
        "ok": True,
        "mode": "FAST_V2",
        "dry_run": dry_run,
        "assets_scored": len(records),
        "live_fast_count": live_fast_cnt,
        "live_slow_count": live_slow_cnt,
        "flash_reversals": flash_syms,
        "sample": [r for r in records if r["sym"] in ("BTC", "ETH", "SOL", "XRP", "XAU")][:5],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Deep CoinGlass ETF + ForexFactory Narrative Cron")
    ap.add_argument("--cdp-url", default="http://127.0.0.1:9222")
    ap.add_argument("--json-path", type=Path, default=MACRO_NARRATIVE_PATH)
    ap.add_argument("--max-articles", type=int, default=250)
    ap.add_argument("--max-external", type=int, default=30)
    ap.add_argument("--fast-only", action="store_true", help="Run zero-CDP Narrative v2 fast scoring & PIT JSONL append.")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--loop", action="store_true", help="Run continuously on interval as background narrative cron")
    ap.add_argument("--interval-sec", type=int, default=900, help="Cycle interval in seconds when --loop is active (min 120)")
    args = ap.parse_args()
    if args.fast_only:
        res = run_fast_v2_cycle(json_path=args.json_path, dry_run=args.dry_run)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    interval = max(120, int(args.interval_sec))
    if not args.loop:
        res = run_once(
            json_path=args.json_path,
            cdp_url=args.cdp_url,
            max_article_fetches=args.max_articles,
            max_external_fetches=args.max_external,
            dry_run=args.dry_run,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    log.info("Starting continuous narrative cron daemon (interval=%ds, max_articles=%d)", interval, args.max_articles)
    while True:
        t_start = time.monotonic()
        try:
            res = run_once(
                json_path=args.json_path,
                cdp_url=args.cdp_url,
                max_article_fetches=args.max_articles,
                max_external_fetches=args.max_external,
                dry_run=args.dry_run,
            )
            log.info(
                "Narrative cycle done: ff=%s etf=%s x=%s(%s posts) changes=%d",
                res.get("ff_ok"),
                res.get("etf_ok"),
                res.get("x_ok"),
                res.get("x_posts_seen"),
                len(res.get("changes") or []),
            )
        except Exception as exc:
            log.exception("Narrative cycle error (continuing after sleep): %s", exc)
        elapsed = time.monotonic() - t_start
        sleep_s = max(30.0, float(interval) - elapsed)
        time.sleep(sleep_s)


if __name__ == "__main__":
    raise SystemExit(main())
