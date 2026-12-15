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

from liquidation_terminal.engine.macro_narrative import MACRO_NARRATIVE_PATH, clean_narrative_symbol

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
COINGLASS_CB_PREMIUM_URL = "https://www.coinglass.com/pro/i/coinbase-bitcoin-premium-index"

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


def _open_or_find_cdp_tab(cdp_url: str, host_substr: str, create_url: str) -> tuple[dict[str, Any] | None, str]:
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
    wait_after_nav_s: float = 0.0,
    eval_timeout_s: float = 45.0,
) -> Any:
    """Connect to a CDP tab websocket, optionally navigate, wake DOM, and evaluate JS."""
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
        const hist = (data.history?.events || []).slice(0, 5).map(h => ({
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
  out.headlines = out.newsItems.map(x => x.title).filter(Boolean).slice(0, 60);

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
  return { blocked: false, url: location.href, slugs, tables, text: text.slice(0, 12000) };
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
  return { blocked: false, url: location.href, usdClicked, tables, text: text.slice(0, 12000) };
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
        "recent_daily_rows": [{"date": d["date"], "total_usd": d["total_usd"]} for d in valid_daily[:10]],
        "top_funds": overview_funds[:6],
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
    cg_tab, tab_err = _open_or_find_cdp_tab(cdp_url, "coinglass.com", COINGLASS_ETF_URL)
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


def fetch_macro_quotes() -> dict[str, float]:
    """Fetch latest DXY, US10Y, VIX, Gold/Silver futures & GLD/SLV ETF proxy (Yahoo) + BTC (Binance)."""
    out: dict[str, float] = {}
    for k, tk in (
        ("dxy", "DX-Y.NYB"),
        ("us10y", "^TNX"),
        ("vix", "^VIX"),
        ("xau", "GC=F"),
        ("xag", "SI=F"),
        ("wti", "CL=F"),
        ("gld", "GLD"),
        ("slv", "SLV"),
        ("spy", "SPY"),
        ("qqq", "QQQ"),
        ("hsi", "^HSI"),
        ("n225", "^N225"),
        ("fxi", "FXI"),
    ):
        try:
            u = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(tk)}?range=10d&interval=1d"
            req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
            j = json.loads(urllib.request.urlopen(req, timeout=8).read().decode("utf-8"))
            closes = [float(x) for x in j["chart"]["result"][0]["indicators"]["quote"][0]["close"] if x is not None]
            if closes:
                out[k] = round(closes[-1], 4)
                if k in ("gld", "slv", "spy", "qqq", "hsi", "n225", "fxi"):
                    if len(closes) >= 2 and closes[-2] > 0:
                        out[f"{k}_1d_pct"] = round((closes[-1] / closes[-2] - 1.0) * 100.0, 2)
                    base5 = closes[-6] if len(closes) >= 6 else closes[0]
                    if base5 > 0:
                        out[f"{k}_5d_pct"] = round((closes[-1] / base5 - 1.0) * 100.0, 2)
        except Exception:
            pass
    try:
        u_btc = "https://fapi.binance.com/fapi/v1/ticker/price?symbol=BTCUSDT"
        j_b = json.loads(urllib.request.urlopen(u_btc, timeout=6).read().decode("utf-8"))
        out["btc"] = round(float(j_b["price"]), 2)
    except Exception:
        pass
    return out


def _score_text_themes(
    articles: list[Mapping[str, Any]],
    now_ts: int,
) -> dict[str, dict[str, Any]]:
    """Read full article text (`title + ff_copy + external_text + preview`) to score macro drivers."""
    # Theme patterns: (bucket, direction (+1 bullish/hawkish for bucket, -1 bearish/dovish), regex, label, weight)
    rules: list[tuple[str, int, re.Pattern[str], str, float]] = [
        # USD / Fed
        ("USD", +1, re.compile(r"(?:fed|warsh|kashkari|cook|waller|goolsbee|mester|fomc|federal reserve).{0,100}(?:more hikes?|not enough|hawkish|rate hike|raise interest rates|tightening|appropriately hawkish|inflation.{0,30}worse|resolute|2027|dollar rally)", re.I), "Fed hawkish/more-hikes guidance", 2.0),
        ("USD", +1, re.compile(r"(?:hot cpi|core cpi|strong us jobs|blowout nfp|yields? rise|rate-hike economy|dollar rose for a|dollar rally extends)", re.I), "US inflation/growth/USD trend resilience", 1.5),
        ("USD", -1, re.compile(r"(?:fed|fomc|warsh).{0,90}(?:rate cut|dovish pivot|pause hikes?|losing control of the yield curve|stalls|cut \d+,\d+ jobs)", re.I), "Fed dovish/US labor slowdown", 1.6),
        # EUR / ECB
        ("EUR", +1, re.compile(r"(?:ecb|lagarde|de cos).{0,90}(?:telegraphed a rate hike|rate hike next week|25\s*bp hike to 2\.75%|supply shocks?.{0,30}larger|cannot renounce|to hike)", re.I), "ECB Dec 17 25bp hike telegraphed", 1.8),
        ("EUR", -1, re.compile(r"(?:euro\s*zone inflation eases|french.{0,30}cpi.{0,30}fell|italy.{0,30}slow lane|last hike in the cycle|europe doesn't need to follow|sharper manufacturing decline)", re.I), "EZ cooling inflation / last-hike / weak industry", 1.7),
        # GBP / BoE
        ("GBP", +1, re.compile(r"(?:boe|bank of england|mpc|standard chartered|ubs).{0,90}(?:raise interest rates next week|25-basis-point hike|more hikes?|inflation attitudes.{0,40}up|rises to year high|to hike)", re.I), "BoE Dec 17 hike consensus & rising inflation expectations", 2.0),
        ("GBP", -1, re.compile(r"(?:uk economy.{0,40}flatline|zero growth|services sector contracted|sterling.{0,40}lost|pound still fall)", re.I), "UK GDP 0.0% stagnation & sterling weakness", 1.8),
        # JPY / BoJ / MoF
        ("JPY", +1, re.compile(r"(?:katayama|japan officials?|mof|finance minister|verbal intervention).{0,90}(?:intervention|verbal warning|not hesitate|mid-160s|undervalued|cautioned|us support)", re.I), "MoF/Katayama JPY verbal intervention threat", 2.2),
        ("JPY", +1, re.compile(r"(?:boj|bank of japan|ueda|japan.{0,30}wholesale inflation).{0,100}(?:december rate hike|december 18|1\.5 percent|broadening wage gains|further interest-rate hikes|upside risks|case for further interest rate hikes)", re.I), "BoJ wage/wholesale inflation Dec 18 hike signal", 2.0),
        ("JPY", -1, re.compile(r"(?:yen is the weakest|jpy.{0,30}new lows|lowest level since the july)", re.I), "Spot JPY carry weakness", 1.3),
        # CHF / SNB
        ("CHF", -1, re.compile(r"(?:snb|swiss national bank).{0,90}(?:unchanged at 0%|0\.00%|deflation)", re.I), "SNB 0.00% zero-rate hold + low inflation", 2.0),
        # AUD / RBA
        ("AUD", +1, re.compile(r"(?:rba|bullock).{0,90}(?:unsure if policy is sufficiently restrictive|tilted to the upside|inflation rises more than expected)", re.I), "RBA upside inflation warning", 1.6),
        ("AUD", -1, re.compile(r"(?:australia keeps rates.{0,40}pausing|rba.{0,40}paus|unemployment rate surges to 4\.9|growth slows.{0,40}1\.9%|aud/usd bears)", re.I), "RBA Dec 8 pause + slowing AU growth/jobs", 2.0),
        # CAD / BoC
        ("CAD", +1, re.compile(r"(?:boc|bank of canada|macklem).{0,90}(?:raises key interest rate|second time in a row|rate hike|behind|trade deal)", re.I), "BoC back-to-back hike to 2.75% & strong Nov jobs", 2.1),
        ("CAD", -1, re.compile(r"(?:canadian household net wealth dips|canada.{0,30}gdp.{0,30}weaker)", re.I), "CAD Sep GDP / household wealth drag", 1.4),
        # NZD / RBNZ
        ("NZD", +1, re.compile(r"(?:rbnz|new zealand central bank).{0,90}(?:raises cash rate.{0,30}3\.0%|flags further hikes|short squeeze)", re.I), "RBNZ Dec 9 hike to 3.00%", 1.9),
        ("NZD", -1, re.compile(r"(?:conway|silk|rbnz).{0,90}(?:not starting an aggressive|measured rise|forecast, not a guarantee|jobless rate rises to 5\.7)", re.I), "RBNZ Conway measured-pace pushback & 5.7% UER", 2.0),
        # XAU / XAG
        ("METALS", -1, re.compile(r"(?:gold|silver|xau|xag).{0,90}(?:pressure|rout|dives|worst year|decline|weighs|slump|headwind|real yields weigh|tough week|fade-the-short-term-rally|fed.{0,30}limit)", re.I), "Hawkish Fed / real yields / strong USD pressuring metals", 2.0),
        ("METALS", +1, re.compile(r"(?:iran.{0,80}(?:naval blockade|escalation|strait of hormuz|attacks on ships)|(?:gold|silver|xau|xag).{0,50}(?:defies|safe.?haven|breakout|surge|rally))", re.I), "Hormuz escalation / resilient gold bid", 1.5),
        # CRYPTO
        ("CRYPTO", -1, re.compile(r"(?:bitcoin|btc|ether|eth|crypto|solana|xrp).{0,90}(?:tighter financial conditions|risk-off|outflows?|bleed|slump|hawkish fed|tariff)", re.I), "Tight liquidity / risk-off / ETF outflow drag", 1.9),
        ("CRYPTO", +1, re.compile(r"(?:bitcoin|btc|ether|eth|crypto|solana|xrp).{0,90}(?:etf inflows? surge|accumulation|breakout|all-time high|fed pivot|rate cut)", re.I), "Crypto ETF/liquidity tailwind", 1.8),
    ]

    buckets: dict[str, dict[str, Any]] = {}
    for b in (*_G8_CURRENCIES, "METALS", "CRYPTO"):
        buckets[b] = {"bull": 0.0, "bear": 0.0, "hits": [], "articles_matched": 0}

    for art in articles:
        ts = int(art.get("ts") or 0)
        age_days = max(0.0, (now_ts - ts) / 86400.0) if ts > 0 else 7.0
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
        base_map = {
            "BTC": f"Warsh Fed {usd_r:.2f}% (+2027 hike dot), VIX {vix:.2f} risk-off & BTC ${btc:,.0f} (<$48.5k)",
            "ETH": f"High-beta VIX drag ({vix:.2f}) & tight Fed {usd_r:.2f}% liquidity while BTC <$48.5k (${btc:,.0f})",
            "SOL": f"High-beta liquidity bleed tracking BTC (${btc:,.0f}) under VIX {vix:.2f} & Fed {usd_r:.2f}% tightening",
            "XRP": f"Macro deleveraging & BTC (${btc:,.0f}) pressure under Fed {usd_r:.2f}% tightening",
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


def _record_quotes_freshness(
    macro_st: dict[str, Any],
    quotes: Mapping[str, Any] | None,
    now_s: str,
) -> list[str]:
    """Always stamp macro_st['quotes_freshness'] even when quotes fetch fails (empty dict)."""
    q_map = quotes if isinstance(quotes, Mapping) else {}
    missing_q = [k for k in _EXPECTED_QUOTE_KEYS if k not in q_map]
    core_missing = [
        k for k in _REQUIRED_CORE_QUOTES
        if macro_st.get(k) is None or float(macro_st.get(k) or 0) <= 0
    ]
    macro_st["quotes_freshness"] = {
        "received_count": len(q_map),
        "missing_core": missing_q,
        "core_unavailable": core_missing,
        "stale": (len(q_map) == 0) or (len(missing_q) > 0 and all(k not in q_map for k in ("dxy", "us10y", "vix"))),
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
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Deterministically evaluate asset narratives using FF Details, full articles, CoinGlass ETFs, and macro quotes."""
    now_dt = datetime.fromisoformat(now_iso) if now_iso else datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    now_s = now_iso or now_dt.isoformat(timespec="seconds")
    now_ts = int(now_dt.timestamp())

    nxt = deepcopy(dict(cfg))
    macro_st = nxt.setdefault("macro_state", {})
    rates = macro_st.setdefault("policy_rates", {})
    processed = set(str(x) for x in (macro_st.get("processed_ff_ids") or []))
    assets = nxt.setdefault("assets", {})

    # 1. Ingest calendar events, revisions & policy rate changes
    new_surprises: dict[str, int] = {}
    for ev in events:
        eid = str(ev.get("id") or "")
        act = str(ev.get("actual") or "").strip()
        if not act:
            continue
        ccy = str(ev.get("ccy") or "").upper()
        name = _clean_text(ev.get("name"))
        if name in _DEFAULT_RATE_EVENT_MAP and ccy == _DEFAULT_RATE_EVENT_MAP[name]:
            parsed_r = _parse_rate_pct(act)
            if parsed_r is not None:
                rates[ccy] = parsed_r
        if eid and eid not in processed:
            processed.add(eid)
            bw = 1 if ev.get("actualBetterWorse") == 1 else (-1 if ev.get("actualBetterWorse") == 2 else 0)
            rev_bw = 1 if ev.get("revisionBetterWorse") == 1 else (-1 if ev.get("revisionBetterWorse") == 2 else 0)
            wt = 2 if ev.get("impact") == "high" else (1 if ev.get("impact") == "medium" else 0)
            if (bw != 0 or rev_bw != 0) and wt > 0 and ccy:
                new_surprises[ccy] = new_surprises.get(ccy, 0) + (bw * wt) + rev_bw

    # Update live quotes (including optional Yahoo GLD/SLV/SPY/QQQ ETF proxies)
    for qk in (
        "dxy", "us10y", "vix", "btc", "xau", "xag", "wti",
        "gld", "gld_1d_pct", "gld_5d_pct", "slv", "slv_1d_pct", "slv_5d_pct",
        "spy", "spy_1d_pct", "spy_5d_pct", "qqq", "qqq_1d_pct", "qqq_5d_pct",
        "hsi", "hsi_1d_pct", "hsi_5d_pct", "n225", "n225_1d_pct", "n225_5d_pct",
        "fxi", "fxi_1d_pct", "fxi_5d_pct",
    ):
        if qk in quotes and quotes[qk] is not None and (qk.endswith("_pct") or float(quotes[qk]) > 0):
            macro_st[qk] = quotes[qk]

    etf_assets_map: Mapping[str, Any] = {}
    etf_market: Mapping[str, Any] = {}
    etf_cb_prem: Mapping[str, Any] = {}
    if isinstance(etf_data, Mapping) and etf_data.get("ok"):
        etf_assets_map = etf_data.get("assets") or {}
        etf_market = etf_data.get("market") or {}
        etf_cb_prem = etf_data.get("coinbase_premium") or {}
        macro_st["coinglass_etf"] = {
            "updated_at_utc": etf_data.get("updated_at_utc") or now_s,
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
    elif isinstance(macro_st.get("coinglass_etf"), Mapping):
        cached_etf = macro_st["coinglass_etf"]
        etf_assets_map = cached_etf.get("assets") or {}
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
    joined_hl = " | ".join(clean_headlines).lower()
    jpy_warn = any(kw in joined_hl for kw in ("katayama", "undervalued", "not hesitate", "mid-160s", "intervention")) or bool(macro_st.get("jpy_intervention_alert", True))

    # 2. Compute Nov 1+ calendar digest including revisions & 7d/14d recency scores
    nov1_ts = int(datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc).timestamp())
    max_ev_ts = max((int(e.get("dateline") or 0) for e in events), default=now_ts)
    cut_14d = max_ev_ts - 14 * 86400
    cut_7d = max_ev_ts - 7 * 86400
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

    # 4. Score full article bodies (when deep articles are available)
    articles_list = sorted(
        [a for a in (news_articles or {}).values() if isinstance(a, Mapping)],
        key=lambda x: int(x.get("ts") or 0),
        reverse=True,
    )
    deep_mode_active = bool(event_details and articles_list)
    theme_scores = _score_text_themes(articles_list, now_ts) if articles_list else {}
    if articles_list:
        if float(theme_scores.get("JPY", {}).get("bull", 0.0)) >= 2.0:
            jpy_warn = True
        macro_st["detail_reading_coverage"] = {
            "calendar_events_total": len(events),
            "high_med_details_cached": len(event_details or {}),
            "high_med_details_matched": high_med_details_read,
            "news_articles_total": len(articles_list),
            "news_full_copy_read": sum(1 for a in articles_list if a.get("ff_copy")),
            "external_stories_read": sum(1 for a in articles_list if a.get("external_text")),
            "upcoming_high_events": sum(1 for u in up_evs if u.get("impact") == "high"),
            "last_deep_read_utc": now_s,
        }
        macro_st["currency_evidence"] = theme_scores
    macro_st["jpy_intervention_alert"] = jpy_warn

    up_cat_map = _build_upcoming_catalysts(up_evs, now_ts)
    changes: list[dict[str, str]] = []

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
        tradeable = bool(enabled and new_nav in ("SHORT", "LONG"))
        if new_nav != old_nav:
            changes.append({"sym": sk, "from": old_nav, "to": new_nav, "reason": reason, "ts": now_s})
            assets[sk]["updated_at_utc"] = now_s
        elif deep_mode_active and reason != old_reason:
            assets[sk]["updated_at_utc"] = now_s
        assets[sk]["narrative"] = new_nav
        assets[sk]["enabled"] = enabled
        assets[sk]["tradeable"] = tradeable
        assets[sk]["reason"] = reason
        if next_cat:
            assets[sk]["next_catalyst"] = next_cat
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
        if extra:
            items.append(extra)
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
            xau_reason = (
                f"Hawkish Fed ({usd_r:.2f}%, Kashkari/Cook/Waller/Goolsbee hike guidance), Core CPI 2.9% y/y, "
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
            xag_reason = f"DXY {dxy:.2f} + US10Y {us10y:.2f}% + elevated VIX {vix:.2f} & real yields weigh on silver{slv_note}."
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

        # B. Crypto ETFs + Majors + MT5-feasible High-EV Alts
        crypto_syms = ["BTC", "ETH", "SOL", "XRP"]
        for opt_cs in ("HYPE", "XMR", "DASH", "YFI", "AAVE", "BCH"):
            if opt_cs in assets or opt_cs in etf_assets_map:
                crypto_syms.append(opt_cs)
        for cs in crypto_syms:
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

            summary_map = {
                "EUR": f"DXY {dxy:.2f} + Fed {usd_r:.2f}% (+2027 hikes) retain +{int(round(spread_fwd*100))}bp edge over ECB even with Dec 17 25bp hike priced (2.90% 'likely final hike'); EZ Nov Core CPI cooled 2.4% & French CPI -0.7% m/m (EUR digest {full_surp}).",
                "GBP": f"DXY {dxy:.2f} + UK Oct GDP flatline (0.0%) weigh even against Dec 17 BoE hike pricing ({gbp_r:.2f}%->4.25%).",
                "AUD": f"RBA paused Dec 8 at {aud_r:.2f}% as Q3 GDP slowed (0.3% vs 0.5%) & AU jobs fell (-43.5K, 4.9% UER); high VIX ({vix:.2f}) & DXY ({dxy:.2f}) dominate prior Nov inflation print.",
                "NZD": f"RBNZ {nzd_r:.2f}% stays -125bp below Fed {usd_r:.2f}%; Dec 9 Conway/Silk pushed back ('not an aggressive hike cycle, measured rise') atop 5.7% decade-high UER & VIX {vix:.2f} risk-off.",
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

        # D. Global Equity Indices & Index ETFs
        spy_5d = macro_st.get("spy_5d_pct")
        qqq_5d = macro_st.get("qqq_5d_pct")
        hsi_5d = macro_st.get("hsi_5d_pct")
        n225_5d = macro_st.get("n225_5d_pct")
        fxi_5d = macro_st.get("fxi_5d_pct")
        for idx_sym, mom_5d, idx_lbl in (
            ("SPY", spy_5d, "S&P 500 (SP500.p proxy)"),
            ("SP500", spy_5d, "US SPX 500 Perp (SP500.p)"),
            ("SPX500", spy_5d, "US SPX 500 Perp (SP500.p)"),
            ("QQQ", qqq_5d, "Nasdaq 100 (NAS100.p proxy)"),
            ("NDX100", qqq_5d, "Nasdaq 100 Perp (NAS100.p)"),
            ("HK50", hsi_5d, "Hang Seng 50 CFD (HK50.p)"),
            ("CHINA50", fxi_5d, "China A50 CFD (CHINA50.p)"),
            ("JP225", n225_5d, "Nikkei 225 CFD (JP225.p)"),
            ("US2000", spy_5d, "US Russell 2000 CFD (US2000.p)"),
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
            )
            eq_net = round(eq_bull - eq_bear, 2)
            eq_conf = round(min(eq_bull, eq_bear) / max(eq_bull, eq_bear, 1e-6), 2)
            m_note = f"; 5d {float(mom_5d):+.2f}%" if mom_5d is not None else ""
            if eq_conf >= 0.65 and abs(eq_net) < 3.0:
                eq_nav = "MIXED"
                eq_reason = f"MIXED — {idx_lbl} Fed {usd_r:.2f}% / US10Y {us10y:.2f}% vs easing/flow offset (conflict {eq_conf:.2f}){m_note}."
            elif eq_net > 0:
                eq_nav = "LONG"
                eq_reason = f"Equity risk-on tailwind for {idx_lbl}: Fed {usd_r:.2f}%, US10Y {us10y:.2f}%, calm VIX {vix:.2f}{m_note}."
            else:
                eq_nav = "SHORT"
                eq_reason = f"Hawkish Fed ({usd_r:.2f}%), US10Y {us10y:.2f}%, DXY {dxy:.2f} & VIX {vix:.2f} risk-off weigh on {idx_lbl}{m_note}."
            _set_nav(
                idx_sym,
                eq_nav,
                eq_reason,
                next_cat=_cat_for("USD"),
                score=eq_net,
                evidence={"bull": eq_bull, "bear": eq_bear, "conflict": eq_conf, "mom_5d_pct": mom_5d},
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

        crypto_fb_syms = [cs for cs in ("BTC", "ETH", "SOL", "XRP", "HYPE", "XMR", "DASH", "YFI", "AAVE", "BCH") if cs in assets]
        if btc >= crypto_lv["btc_bull"] and vix < crypto_lv["vix_calm"]:
            for cs in crypto_fb_syms:
                _set_nav(cs, "MIXED", f"BTC ${btc:,.0f} >= {crypto_lv['btc_bull']:,.0f} with calm VIX ({vix:.1f}) — tightening downtrend paused (MIXED).")
        elif btc < crypto_lv["btc_bear"] and usd_r >= crypto_lv["usd_r_hawkish"] and vix_riskoff:
            for cs in crypto_fb_syms:
                cur_r = str(assets.get(cs, {}).get("reason") or f"Warsh tightening + elevated VIX ({vix:.2f}) risk-off.")
                _set_nav(cs, "SHORT", cur_r)
        else:
            for cs in crypto_fb_syms:
                _set_nav(cs, "MIXED", f"MIXED — BTC ${btc:,.0f}, Fed {usd_r:.2f}%, VIX {vix:.2f} transition band.")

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

        for idx_sym in ("SPY", "SP500", "SPX500", "QQQ", "NDX100", "HK50", "CHINA50", "JP225", "US2000"):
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
        nxt["latest_ff_headlines"] = clean_headlines[:25]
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
    max_article_fetches: int = 120,
    max_external_fetches: int = 18,
    dry_run: bool = False,
) -> dict[str, Any]:
    cfg = json.loads(json_path.read_text(encoding="utf-8"))
    ff_res = fetch_ff_live_via_cdp(
        cdp_url,
        max_article_fetches=max_article_fetches,
        max_external_fetches=max_external_fetches,
    )
    if ff_res.get("ok"):
        etf_res = fetch_coinglass_etf_via_cdp(cdp_url)
    else:
        etf_res = {"ok": False, "reason": "skipped_ff_failed", "assets": {}, "market": {}, "coinbase_premium": {}}

    quotes = fetch_macro_quotes()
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
    news_items = ff_res.get("news_items") or []
    news_span = None
    if news_items:
        ts_list = [int(x.get("ts") or 0) for x in news_items if int(x.get("ts") or 0) > 0]
        if ts_list:
            news_span = (
                f"{datetime.fromtimestamp(min(ts_list), tz=timezone.utc).strftime('%Y-%m-%d %H:%MZ')} -> "
                f"{datetime.fromtimestamp(max(ts_list), tz=timezone.utc).strftime('%Y-%m-%d %H:%MZ')}"
            )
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

    if not dry_run:
        tmp = json_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(nxt_cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(json_path)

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
        "reason": ff_res.get("reason", "ok"),
        "etf_reason": etf_res.get("reason", "ok"),
        "coverage": nxt_cfg.get("macro_state", {}).get("detail_reading_coverage", {}),
        "etf_summary": nxt_cfg.get("macro_state", {}).get("coinglass_etf", {}),
        "quotes": quotes,
        "changes": changes,
        "assets": summary_assets,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Deep CoinGlass ETF + ForexFactory Narrative Cron")
    ap.add_argument("--cdp-url", default="http://127.0.0.1:9222")
    ap.add_argument("--json-path", type=Path, default=MACRO_NARRATIVE_PATH)
    ap.add_argument("--max-articles", type=int, default=120)
    ap.add_argument("--max-external", type=int, default=18)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    res = run_once(
        json_path=args.json_path,
        cdp_url=args.cdp_url,
        max_article_fetches=args.max_articles,
        max_external_fetches=args.max_external,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
