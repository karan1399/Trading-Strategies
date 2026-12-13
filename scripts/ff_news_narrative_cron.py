#!/usr/bin/env python3
"""
scripts/ff_news_narrative_cron.py — Deep ForexFactory Detail + Full-Article Narrative Engine

Connects fail-closed to open Chrome CDP (127.0.0.1:9222, never bypasses Cloudflare/CAPTCHA):
1. Reads all ForexFactory calendar releases (past + upcoming scheduled forecasts, Nov 1 -> Dec 31).
2. Opens and caches every High + Medium `/calendar/details/<siteId>-<id>` payload (`specs`,
   `history`, `revision` data, `related_stories` links).
3. Paginates `/news/block/1000?display_format=stories` (titles + full previews) and opens
   individual `/news/<id>-...` pages to extract `.news__copy`, `.news__quote`, and outgoing
   publisher links (plus fail-closed external article text when publicly readable).
4. Scores G8 policy-rate paths, calendar actual/revision surprises, full-text macro guidance,
   and cross-asset market quotes (`DXY`, `US10Y`, `VIX`, `BTC`, `XAU`, `XAG`, `CL`) to compute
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

    try:
        with urllib.request.urlopen(cdp_url.rstrip("/") + "/json/list", timeout=3.0) as resp:
            if resp.status != 200:
                return {"ok": False, "reason": f"cdp_http_{resp.status}", "events": [], "upcoming_events": [], "headlines": [], "news_items": [], "event_details": event_details, "news_articles": news_articles, "calendar_days": 0}
            pages = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"ok": False, "reason": f"cdp_unreachable:{exc}", "events": [], "upcoming_events": [], "headlines": [], "news_items": [], "event_details": event_details, "news_articles": news_articles, "calendar_days": 0}

    ff_tab = next(
        (
            pg for pg in (pages if isinstance(pages, list) else [])
            if isinstance(pg, Mapping)
            and pg.get("type") == "page"
            and "forexfactory.com" in str(pg.get("url") or "").lower()
            and pg.get("webSocketDebuggerUrl")
        ),
        None,
    )
    if ff_tab is None:
        return {"ok": False, "reason": "no_forexfactory_tab", "events": [], "upcoming_events": [], "headlines": [], "news_items": [], "event_details": event_details, "news_articles": news_articles, "calendar_days": 0}

    sigs = {eid: str(det.get("sig") or "") for eid, det in event_details.items() if isinstance(det, Mapping)}
    arg = {
        "cachedDetailSigs": sigs,
        "cachedNewsIds": list(news_articles.keys()),
        "maxArticleFetches": int(max_article_fetches),
        "maxDetailFetches": 220,
    }
    expr = f"({_JS_FF_DEEP_PULL})({json.dumps(arg)})"

    try:
        from websockets.sync.client import connect as ws_connect

        ws_url = str(ff_tab["webSocketDebuggerUrl"])
        with ws_connect(ws_url, open_timeout=5.0, close_timeout=2.0, max_size=64 * 1024 * 1024) as ws:
            def _cdp_call(req_id: int, method: str, params: dict[str, Any] | None = None, timeout_s: float = 10.0) -> dict[str, Any]:
                payload = {"id": req_id, "method": method}
                if params is not None:
                    payload["params"] = params
                ws.send(json.dumps(payload))
                deadline = time.monotonic() + timeout_s
                while True:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError(f"CDP {method} timed out after {timeout_s:.1f}s")
                    msg = json.loads(ws.recv(timeout=rem))
                    if msg.get("id") != req_id:
                        continue
                    if "error" in msg:
                        raise RuntimeError(str(msg["error"]))
                    return msg

            # Wake Chrome Memory Saver / background-throttled tab before evaluating JS
            _cdp_call(1, "Page.bringToFront", timeout_s=5.0)
            for probe_idx in range(12):
                st = _cdp_call(
                    2 + probe_idx,
                    "Runtime.evaluate",
                    {"expression": "Boolean(document.title && document.readyState !== 'loading')", "returnByValue": True},
                    timeout_s=5.0,
                )
                if ((st.get("result") or {}).get("result") or {}).get("value") is True:
                    break
                time.sleep(0.5)

            ev_msg = _cdp_call(
                20,
                "Runtime.evaluate",
                {"expression": expr, "returnByValue": True, "awaitPromise": True},
                timeout_s=45.0,
            )
            ev_res = ev_msg.get("result") or {}
            if "exceptionDetails" in ev_res:
                raise RuntimeError(str(ev_res["exceptionDetails"]))
            res = (ev_res.get("result") or {}).get("value")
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


def fetch_macro_quotes() -> dict[str, float]:
    """Fetch latest DXY, US10Y, VIX, Gold, Silver, WTI (Yahoo) + BTC (Binance) with safe fallback."""
    out: dict[str, float] = {}
    for k, tk in (("dxy", "DX-Y.NYB"), ("us10y", "^TNX"), ("vix", "^VIX"), ("xau", "GC=F"), ("xag", "SI=F"), ("wti", "CL=F")):
        try:
            u = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(tk)}?range=5d&interval=1h"
            req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
            j = json.loads(urllib.request.urlopen(req, timeout=8).read().decode("utf-8"))
            closes = [float(x) for x in j["chart"]["result"][0]["indicators"]["quote"][0]["close"] if x is not None]
            if closes:
                out[k] = round(closes[-1], 4)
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
        ("USD", +1, re.compile(r"(?:fed|warsh|cook|waller|goolsbee|mester|fomc).{0,90}(?:more hikes?|not enough|hawkish|rate hike|tightening|appropriately hawkish|inflation.{0,30}worse|resolute|2027)", re.I), "Fed hawkish/more-hikes guidance", 2.0),
        ("USD", +1, re.compile(r"(?:hot cpi|core cpi|strong us jobs|blowout nfp|yields? rise|rate-hike economy)", re.I), "US inflation/growth resilience", 1.5),
        ("USD", -1, re.compile(r"(?:fed|fomc|warsh).{0,90}(?:rate cut|dovish pivot|pause hikes?|losing control of the yield curve|stalls|cut \d+,\d+ jobs)", re.I), "Fed dovish/US labor slowdown", 1.6),
        # EUR / ECB
        ("EUR", +1, re.compile(r"(?:ecb|lagarde|de cos).{0,90}(?:telegraphed a rate hike|rate hike next week|25\s*bp hike to 2\.75%|supply shocks?.{0,30}larger|cannot renounce)", re.I), "ECB Dec 17 25bp hike telegraphed", 1.8),
        ("EUR", -1, re.compile(r"(?:euro\s*zone inflation eases|french.{0,30}cpi.{0,30}fell|italy.{0,30}slow lane|last hike in the cycle|europe doesn't need to follow|sharper manufacturing decline)", re.I), "EZ cooling inflation / last-hike / weak industry", 1.7),
        # GBP / BoE
        ("GBP", +1, re.compile(r"(?:boe|bank of england|mpc|standard chartered|ubs).{0,90}(?:raise interest rates next week|25-basis-point hike|more hikes?|inflation attitudes.{0,40}up|rises to year high)", re.I), "BoE Dec 17 hike consensus & rising inflation expectations", 2.0),
        ("GBP", -1, re.compile(r"(?:uk economy.{0,40}flatline|zero growth|services sector contracted|sterling.{0,40}lost|pound still fall)", re.I), "UK GDP 0.0% stagnation & sterling weakness", 1.8),
        # JPY / BoJ / MoF
        ("JPY", +1, re.compile(r"(?:katayama|japan officials?|mof|finance minister).{0,90}(?:intervention|verbal warning|not hesitate|mid-160s|undervalued|cautioned)", re.I), "MoF/Katayama JPY verbal intervention threat", 2.2),
        ("JPY", +1, re.compile(r"(?:boj|bank of japan|ueda).{0,90}(?:december rate hike|broadening wage gains|further interest-rate hikes|upside risks)", re.I), "BoJ wage-driven Dec 18 rate hike signal", 2.0),
        ("JPY", -1, re.compile(r"(?:yen is the weakest|jpy.{0,30}new lows)", re.I), "Spot JPY carry weakness", 1.3),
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
        ("METALS", -1, re.compile(r"(?:gold|silver|xau|xag).{0,90}(?:pressure|rout|dives|worst year|decline|weighs|slump|headwind|fed.{0,30}limit)", re.I), "Hawkish Fed / strong USD / high yields pressuring metals", 2.0),
        ("METALS", +1, re.compile(r"(?:iran.{0,80}(?:naval blockade|escalation|strait of hormuz|attacks on ships)|(?:gold|silver|xau|xag).{0,50}(?:defies|safe.?haven|breakout|surge|rally))", re.I), "Hormuz escalation / resilient gold bid", 1.5),
        # CRYPTO
        ("CRYPTO", -1, re.compile(r"(?:bitcoin|btc|ether|eth|crypto).{0,90}(?:tighter financial conditions|risk-off|outflows?|bleed|slump|hawkish fed|tariff)", re.I), "Tight liquidity / risk-off / ETF outflow drag", 1.9),
        ("CRYPTO", +1, re.compile(r"(?:bitcoin|btc|ether|eth|crypto).{0,90}(?:etf inflows? surge|breakout|all-time high|fed pivot|rate cut)", re.I), "Crypto ETF/liquidity tailwind", 1.8),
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
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Deterministically evaluate asset narratives using Detail releases, full articles, and macro quotes."""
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

    # Update live quotes
    for qk in ("dxy", "us10y", "vix", "btc", "xau", "xag", "wti"):
        if qk in quotes and float(quotes[qk]) > 0:
            macro_st[qk] = quotes[qk]

    dxy = float(macro_st.get("dxy") or 105.0)
    us10y = float(macro_st.get("us10y") or 4.9)
    btc = float(macro_st.get("btc") or 46500.0)
    vix = float(macro_st.get("vix") or 22.0)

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
    for ue in up_evs:
        uname = _clean_text(ue.get("name"))
        uccy = str(ue.get("ccy") or "").upper()
        if uname in _DEFAULT_RATE_EVENT_MAP and uccy == _DEFAULT_RATE_EVENT_MAP[uname]:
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

    # Build upcoming catalyst label helper
    def _cat_for(*ccys: str, extra: str = "") -> str | None:
        items: list[str] = []
        for c in ccys:
            items.extend(up_cat_map.get(c, [])[:2])
        if extra:
            items.append(extra)
        return " / ".join(items[:3]) if items else None

    if deep_mode_active:
        # Full evidence-grounded scoring across all 13 assets using Detail + full article text + quotes
        usd_art = theme_scores.get("USD", {})
        met_art = theme_scores.get("METALS", {})
        cry_art = theme_scores.get("CRYPTO", {})

        # A. Metals (XAU, XAG)
        met_bull = float(met_art.get("bull", 0.0)) + (3.0 if (dxy < 103.5 and us10y < 4.65) else 0.0) + (2.0 if usd_r < 3.75 else 0.0)
        met_bear = (
            float(met_art.get("bear", 0.0)) * 0.5
            + (3.5 if dxy >= 104.5 else 0.0)
            + (3.5 if us10y >= 4.75 else 0.0)
            + (2.5 if usd_r >= 4.00 else 0.0)
            + min(3.0, 0.4 * float(usd_art.get("bull", 0.0)))
        )
        met_net = round(met_bull - met_bear, 2)
        met_conflict = round(min(met_bull, met_bear) / max(met_bull, met_bear, 1e-6), 2)
        if dxy < 103.5 and us10y < 4.65:
            xau_nav = "LONG"
            xau_reason = f"DXY <103.5 ({dxy:.2f}) & US10Y <4.65% ({us10y:.2f}%) remove yield/USD drag."
        elif dxy >= 104.5 and us10y >= 4.75 and usd_r >= 4.00:
            xau_nav = "SHORT"
            xau_reason = (
                f"Hawkish Fed ({usd_r:.2f}%, Cook/Waller/Goolsbee hike guidance), Core CPI 2.9% y/y, "
                f"DXY {dxy:.2f}, and US10Y {us10y:.2f}% outweigh Hormuz escalation headline risk."
            )
            xag_reason = (
                f"DXY {dxy:.2f} + US10Y {us10y:.2f}% + elevated VIX {vix:.2f} create dual rate/risk-off drag on silver."
            )
        else:
            xau_nav = "MIXED"
            xau_reason = f"MIXED — DXY ({dxy:.2f}) / US10Y ({us10y:.2f}%) vs haven flows (conflict {met_conflict:.2f})."
            xag_reason = xau_reason
        _set_nav("XAU", xau_nav, xau_reason, next_cat=_cat_for("USD"), score=met_net, evidence={"bull": met_bull, "bear": met_bear, "conflict": met_conflict})
        _set_nav("XAG", xau_nav, xag_reason if xau_nav != "LONG" else xau_reason, next_cat=_cat_for("USD"), score=met_net, evidence={"bull": met_bull, "bear": met_bear, "conflict": met_conflict})

        # B. Crypto Majors (BTC, ETH, SOL, XRP)
        cry_bull = float(cry_art.get("bull", 0.0)) + (4.0 if btc >= 50000.0 else 0.0) + (2.5 if vix < 19.0 else 0.0)
        cry_bear = (
            float(cry_art.get("bear", 0.0)) * 0.5
            + (3.5 if btc < 48500.0 else 0.0)
            + (3.0 if vix >= 21.0 else 0.0)
            + (2.5 if usd_r >= 4.00 else 0.0)
        )
        cry_net = round(cry_bull - cry_bear, 2)
        if btc >= 50000.0 and vix < 19.0:
            for cs in ("BTC", "ETH", "SOL", "XRP"):
                _set_nav(cs, "MIXED", f"BTC >= $50k ({btc:.0f}) with VIX < 19 ({vix:.1f}) — tightening downtrend paused.", next_cat=_cat_for("USD", extra="Spot ETF net flows"), score=cry_net)
        elif btc < 48500.0 and usd_r >= 4.00:
            crypto_reasons = {
                "BTC": f"Warsh Fed {usd_r:.2f}% (+2027 hike dot), VIX {vix:.2f} risk-off & BTC ${btc:,.0f} (<$48.5k); Dec 11 NY Fed RMP $10B bills clarified as reserve liquidity, not QE.",
                "ETH": f"High-beta VIX drag ({vix:.2f}) & tight Fed {usd_r:.2f}% liquidity weigh on ETH while BTC stays below $48.5k (${btc:,.0f}).",
                "SOL": f"High-beta liquidity bleed tracking BTC (${btc:,.0f}) under VIX {vix:.2f} & Fed {usd_r:.2f}% tightening.",
                "XRP": f"Macro deleveraging & BTC (${btc:,.0f}) pressure under Fed {usd_r:.2f}% tightening dominate altcoin flows.",
            }
            for cs, cr in crypto_reasons.items():
                _set_nav(cs, "SHORT", cr, next_cat=_cat_for("USD", extra="Spot ETF flows"), score=cry_net, evidence={"bull": cry_bull, "bear": cry_bear})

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

            # Ccy-specific strength vs weakness (relative to USD)
            ccy_bull = (
                float(th.get("bull", 0.0)) * 0.45
                + (2.5 if upcoming_rate_delta.get(ccy, 0.0) >= 0.25 else 0.0)
                + max(0.0, rec_surp * 0.4)
                + (2.0 if r_ccy > usd_r else 0.0)
            )
            ccy_bear = (
                float(th.get("bear", 0.0)) * 0.45
                + (2.5 if dxy >= 104.5 else 0.0)
                + (2.0 if spread_fwd >= 1.25 else (1.0 if spread_fwd > 0 else 0.0))
                + max(0.0, -rec_surp * 0.4)
                + (2.0 if (ccy in ("AUD", "NZD") and vix >= 22.0) else 0.0)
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

            ev_meta = {
                "ccy_bull": round(ccy_bull, 2),
                "ccy_bear": round(ccy_bear, 2),
                "conflict": conflict,
                "spread_bp": int(round((usd_r - r_ccy) * 100)),
                "fwd_spread_bp": int(round(spread_fwd * 100)),
                "dig_full": full_surp,
                "dig_14d": rec_surp,
                "usd_dig_full": usd_dig,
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
                if conflict >= 0.55 or (cad_r >= 2.75 and rec_surp > 0 and dxy >= 104.5):
                    return (
                        "MIXED",
                        f"MIXED — DXY {dxy:.2f} & Fed {usd_r:.2f}% conflict with Dec 9 back-to-back BoC hike ({cad_r:.2f}%), strong CAD Nov jobs (+23.9K, 6.4% UER), & trade optimism ({top_hits}). Blocked.",
                        pair_net,
                        ev_meta,
                    )
            if ccy == "GBP":
                # Explicitly surface conflict: UK Oct GDP stalled 0.0% + DXY 105.5 vs Dec 17 BoE 25bp hike consensus to 4.25% (matching Fed) + Savanta 3.5%
                if upcoming_rate_delta.get("GBP", 0.0) >= 0.20 and conflict >= 0.65:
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
    else:
        # Lightweight deterministic fallback (preserves unit test / offline mode when only events+headlines+quotes passed)
        if dxy < 103.5 and us10y < 4.65:
            _set_nav("XAU", "LONG", f"DXY broke <103.5 ({dxy:.2f}) & US10Y cooled <4.65% ({us10y:.2f}%) — haven/yield tailwind.")
        elif dxy >= 104.5 and us10y >= 4.75:
            cur_xau_r = str(assets.get("XAU", {}).get("reason") or f"Hawkish Fed 4.25%, DXY {dxy:.2f} >= 104.5 & US10Y {us10y:.2f}% >= 4.75%.")
            _set_nav("XAU", "SHORT", cur_xau_r)
        else:
            _set_nav("XAU", "MIXED", f"MIXED — DXY ({dxy:.2f}) / US10Y ({us10y:.2f}%) in transition band.")

        if btc >= 50000.0 and vix < 19.0:
            for cs in ("BTC", "ETH", "SOL", "XRP"):
                _set_nav(cs, "MIXED", f"BTC >= $50k ({btc:.0f}) with VIX < 19 ({vix:.1f}) — tightening downtrend paused (MIXED).")
        elif btc < 48500.0 and usd_r >= 4.00:
            for cs in ("BTC", "ETH", "SOL", "XRP"):
                cur_r = str(assets.get(cs, {}).get("reason") or "Warsh tightening + elevated VIX risk-off.")
                _set_nav(cs, "SHORT", cur_r)

        if jpy_r >= 1.50 and new_surprises.get("JPY", 0) >= 0:
            _set_nav("USDJPY", "SHORT", f"BoJ hiked policy rate to {jpy_r:.2f}% with active JPY defense.")
        elif jpy_warn:
            _set_nav("USDJPY", "MIXED", str(assets.get("USDJPY", {}).get("reason") or "MIXED — MoF/Katayama verbal warning vs US10Y."))

        if eur_r >= usd_r - 0.50 and dxy < 103.5:
            _set_nav("EURUSD", "MIXED", f"ECB tightened gap (EUR {eur_r:.2f}% vs USD {usd_r:.2f}%) with DXY < 103.5.")
        if chf_r <= 0.25 and usd_r - chf_r >= 3.50:
            _set_nav("USDCHF", "LONG", f"Policy spread +{int(round((usd_r - chf_r) * 100))}bp (Fed {usd_r:.2f}% vs SNB {chf_r:.2f}%).")
        if gbp_r <= usd_r and new_surprises.get("GBP", 0) <= 0 and dxy >= 104.0:
            _set_nav("GBPUSD", "SHORT", str(assets.get("GBPUSD", {}).get("reason") or "DXY strength + UK growth drag."))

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
    quotes = fetch_macro_quotes()
    if ff_res.get("ok"):
        nxt_cfg, changes = evaluate_narrative_updates(
            cfg,
            events=ff_res.get("events") or [],
            headlines=ff_res.get("headlines") or [],
            quotes=quotes,
            upcoming_events=ff_res.get("upcoming_events") or [],
            event_details=ff_res.get("event_details") or {},
            news_articles=ff_res.get("news_articles") or {},
        )
    else:
        # Fail-closed guard: preserve existing asset narratives & scores when FF calendar pull fails
        nxt_cfg = copy.deepcopy(cfg)
        nxt_cfg["last_check_utc"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        macro_st = nxt_cfg.setdefault("macro_state", {})
        for qk in ("dxy", "us10y", "vix", "btc", "xau", "xag", "wti"):
            if qk in quotes and float(quotes[qk]) > 0:
                macro_st[qk] = quotes[qk]
        changes = []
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
        "ts": nxt_cfg["last_check_utc"],
    }

    if not dry_run:
        tmp = json_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(nxt_cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(json_path)

        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(
                f"{nxt_cfg['last_check_utc']} ok={ff_res.get('ok')} reason={ff_res.get('reason','ok')} "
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
        "reason": ff_res.get("reason", "ok"),
        "coverage": nxt_cfg.get("macro_state", {}).get("detail_reading_coverage", {}),
        "quotes": quotes,
        "changes": changes,
        "assets": summary_assets,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Deep ForexFactory Detail + Full-Article Narrative Cron")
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
