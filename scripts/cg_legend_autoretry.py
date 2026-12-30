"""Real-time CoinGlass Legend Dual-Layout Auto-Retry, Background Keep-Alive & Live Pane Scraper (CDP).

Holds persistent CDP connections to ALL Legend tabs (`txUEEkvT` Layout_1 = 16 assets,
`vJPv8Gt3` Layout_2 = 16 assets, `IOrW8ObS` Layout_3 = 4 assets, plus `HZngHpOo` Backtest) on `http://127.0.0.1:9222`:
1. Prevents Chromium background throttling even when neither layout tab is active:
   - `Emulation.setFocusEmulationEnabled(true)`
   - `Emulation.setCPUThrottlingRate(1)`
   - `Page.setWebLifecycleState('active')` (re-asserted every cycle)
   - `Page.addScriptToEvaluateOnNewDocument` + live injection patching `document.hidden=false`,
     `visibilityState='visible'`, `document.hasFocus=()=>true`, blocking `visibilitychange`/`blur`,
     and keeping a safe fallback tick if native `requestAnimationFrame` pauses in hidden tabs.
2. Detects any `Retry` button (`Stopped` / `Script error` / `timed out`) and clicks sequentially.
3. Scrapes LIVE per-pair values (`Long$` / `Short$` + `Short Z` / `Short ModZ` / `Long Z (inv)` /
   `Long ModZ (inv)`) across all 36 unique pairs and atomically writes `legend_health.json` for `:3058`.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import websockets

REPO_ROOT = Path(__file__).resolve().parents[1]
HEALTH_PATH = REPO_ROOT / "historical_data" / "coinglass_real_90d" / "legend_health.json"
HEALTH_PATH_3058 = REPO_ROOT / "coinglass_live_3058" / "data" / "runtime" / "legend_health.json"
TRACKED_LAYOUTS = ("txUEEkvT", "vJPv8Gt3", "IOrW8ObS", "HZngHpOo", "OQEF71Gp")

KEEPALIVE_JS = """(() => {
  try {
    if (!window.__cgKeepAwakePatched) {
      window.__cgKeepAwakePatched = true;
      Object.defineProperty(document, 'hidden', { get: () => false, configurable: true });
      Object.defineProperty(document, 'webkitHidden', { get: () => false, configurable: true });
      Object.defineProperty(document, 'visibilityState', { get: () => 'visible', configurable: true });
      Object.defineProperty(document, 'webkitVisibilityState', { get: () => 'visible', configurable: true });
      document.hasFocus = () => true;
      document.addEventListener('visibilitychange', (e) => { e.stopImmediatePropagation(); }, true);
      document.addEventListener('webkitvisibilitychange', (e) => { e.stopImmediatePropagation(); }, true);
      window.addEventListener('blur', (e) => { e.stopImmediatePropagation(); }, true);
      // Guarded rAF fallback: if Chromium pauses native rAF on a hidden tab, drive queued callbacks via timer.
      const origRaf = window.requestAnimationFrame.bind(window);
      const origCaf = window.cancelAnimationFrame.bind(window);
      let nextId = 100000000;
      const pending = new Map();
      let lastNative = performance.now();
      const origTick = () => { lastNative = performance.now(); origRaf(origTick); };
      origRaf(origTick);
      window.requestAnimationFrame = (cb) => {
        if (performance.now() - lastNative < 300) {
          return origRaf((ts) => { lastNative = performance.now(); cb(ts); });
        }
        const id = nextId++;
        const t = setTimeout(() => {
          if (pending.has(id)) {
            pending.delete(id);
            try { cb(performance.now()); } catch (_) {}
          }
        }, 120);
        pending.set(id, t);
        return id;
      };
      window.cancelAnimationFrame = (id) => {
        if (pending.has(id)) {
          clearTimeout(pending.get(id));
          pending.delete(id);
          return;
        }
        return origCaf(id);
      };
    }
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('focus'));
  } catch (_) {}
  return true;
})()"""


def _parse_usd_abbrev(val: str) -> float:
    s = val.strip().upper().replace(",", "")
    mult = 1.0
    if s.endswith("B"):
        mult, s = 1e9, s[:-1]
    elif s.endswith("M"):
        mult, s = 1e6, s[:-1]
    elif s.endswith("K"):
        mult, s = 1e3, s[:-1]
    try:
        return float(s) * mult
    except ValueError:
        return 0.0


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    payload = json.dumps(data, indent=2)
    for attempt in range(5):
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05 * (attempt + 1))
    try:
        path.write_text(payload, encoding="utf-8")
    except Exception:
        pass


def _layout_tag(url: str) -> str:
    if "txUEEkvT" in url:
        return "TX"
    if "vJPv8Gt3" in url:
        return "VJ"
    if "IOrW8ObS" in url:
        return "L3"
    if "HZngHpOo" in url:
        return "HZ"
    if "OQEF71Gp" in url:
        return "MN"
    return "LG"


class PersistentTabKeeper:
    """Maintains one persistent CDP WebSocket per Legend tab so focus & unthrottled lifecycle persist."""

    def __init__(self, tab_id: str, ws_url: str, url: str) -> None:
        self.tab_id = tab_id
        self.ws_url = ws_url
        self.url = url
        self.tag = _layout_tag(url)
        self.ws: Any = None
        self._mid = 0
        self._keepalive_applied = False
        self._preload_cooldowns: dict[str, float] = {}

    async def ensure_connected(self) -> None:
        if self.ws is not None:
            return
        self.ws = await websockets.connect(self.ws_url, max_size=20_000_000, open_timeout=6, ping_interval=20)
        self._keepalive_applied = False
        try:
            await self._send("Page.enable")
        except Exception:
            pass
        await self._send("Emulation.setFocusEmulationEnabled", {"enabled": True})
        try:
            await self._send("Emulation.setCPUThrottlingRate", {"rate": 1})
        except Exception:
            pass
        try:
            await self._send("Page.setWebLifecycleState", {"state": "active"})
        except Exception:
            pass
        try:
            await self._send("Page.addScriptToEvaluateOnNewDocument", {"source": KEEPALIVE_JS})
        except Exception:
            pass
        await self._ev(KEEPALIVE_JS)
        self._keepalive_applied = True

    async def _send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._mid += 1
        mid = self._mid
        await self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=8))
            if msg.get("id") == mid:
                return msg

    async def _ev(self, expr: str) -> Any:
        msg = await self._send("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        return msg.get("result", {}).get("result", {}).get("value")

    async def close(self) -> None:
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None

    async def _drag_canvas(self, x0: float, x1: float, y: float) -> None:
        await self._send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x0, "y": y, "button": "left", "clickCount": 1})
        for s in range(1, 5):
            await self._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x0 + (x1 - x0) * s / 4, "y": y, "buttons": 1})
            await asyncio.sleep(0.035)
        await self._send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x1, "y": y, "button": "left"})

    async def maybe_preload_60d(self, max_drags: int = 5, cooldown_sec: float = 180.0) -> str:
        """Auto-pan left on Main chart (`OQEF71Gp`) when `Day_Pivot_Levels` reports `LTF d=<N><60`."""
        if self.tag != "MN":
            return ""
        info = await self._ev("""(() => {
            const title = document.title || '';
            const mSym = title.match(/\\s([A-Z0-9]+USDT)\\s/);
            const sym = mSym ? mSym[1] : '';
            const tfBtn = Array.from(document.querySelectorAll('button')).find(b => b.getAttribute('aria-pressed') === 'true' && /^(1m|3m|5m|15m|30m|1h|2h|4h|1D)$/.test((b.textContent||'').trim()));
            const tf = tfBtn ? tfBtn.textContent.trim() : '';
            const row = Array.from(document.querySelectorAll('[class*="indicator-legend_row"]')).find(x => (x.innerText||'').includes('Day_Pivot_Levels'));
            const txt = row ? row.innerText.replace(/\\s+/g,' ').trim() : '';
            const hasLtf = txt.includes('LTF d=');
            const loading = txt.includes('Loading');
            const c = Array.from(document.querySelectorAll('canvas')).sort((a,b) => b.width*b.height - a.width*a.height)[0];
            const rect = c ? c.getBoundingClientRect() : null;
            return {sym, tf, hasLtf, loading, txt: txt.slice(0, 120), rect: rect ? {l: rect.left, t: rect.top, w: rect.width, h: rect.height} : null};
        })()""")
        if not isinstance(info, dict) or not info.get("hasLtf") or info.get("loading") or not info.get("rect"):
            return ""
        key = f"{info.get('sym')}:{info.get('tf')}"
        now = time.time()
        if (now - self._preload_cooldowns.get(key, 0.0)) < cooldown_sec:
            return ""
        self._preload_cooldowns[key] = now
        rect = info["rect"]
        cy = rect["t"] + rect["h"] * 0.5
        xl = rect["l"] + rect["w"] * 0.25
        xr = rect["l"] + rect["w"] * 0.75
        drags = 0
        for i in range(1, max_drags + 1):
            await self._drag_canvas(xl, xr, cy)
            drags = i
            await asyncio.sleep(1.2)
            txt = await self._ev("""(() => {
                const row = Array.from(document.querySelectorAll('[class*="indicator-legend_row"]')).find(x => (x.innerText||'').includes('Day_Pivot_Levels'));
                return row ? row.innerText.replace(/\\s+/g,' ').trim() : '';
            })()""") or ""
            if i >= 3 and ("R " in txt or "S " in txt or "IB-" in txt) and "Loading" not in txt and "LTF d=" not in txt:
                break
        for _ in range(min(drags + 2, 8)):
            await self._drag_canvas(xr, xl, cy)
            await asyncio.sleep(0.25)
        return f"preloaded {key} ({drags} drags)"

    async def heal_and_scrape(
        self,
        retry_spacing_sec: float = 1.5,
        per_pair_retries: dict[str, int] | None = None,
        auto_preload: bool = True,
    ) -> dict[str, Any]:
        res: dict[str, Any] = {
            "url": self.url,
            "tag": self.tag,
            "ok": False,
            "keepalive": False,
            "unique_pairs": 0,
            "retry_clicked": 0,
            "retry_pairs": [],
            "retry_remaining": 0,
            "stopped": 0,
            "script_err": 0,
            "paused": 0,
            "loading": 0,
            "agg_liq": 0,
            "live_z": 0,
            "panes": {},
        }
        try:
            await self.ensure_connected()
            # Re-assert active lifecycle every cycle so Chrome never freezes background tabs
            try:
                await self._send("Page.setWebLifecycleState", {"state": "active"})
            except Exception:
                pass
            try:
                await self._send("Emulation.setFocusEmulationEnabled", {"enabled": True})
            except Exception:
                pass
            res["keepalive"] = self._keepalive_applied

            # If panes ever paused before keep-alive attached, nudge them once
            paused_now = await self._ev("(document.body.innerText.match(/Paused/g)||[]).length")
            if paused_now and int(paused_now) > 0:
                await self._ev("window.dispatchEvent(new Event('focus')); document.dispatchEvent(new Event('visibilitychange'));")
                await asyncio.sleep(0.8)

            # Click Retry (or crash-paused Run) buttons sequentially so CoinGlass workers don't contend
            for _ in range(16):
                pair_clicked = await self._ev("""(() => {
                    const b = Array.from(document.querySelectorAll('button')).find(x => {
                        const txt = (x.textContent || '').trim();
                        if (txt === 'Retry') return true;
                        if (txt !== 'Run') return false;
                        let r = x.parentElement;
                        while (r && r.querySelectorAll('.ChartTitle_pair__7OHIE').length === 0 && r.parentElement) r = r.parentElement;
                        return /Paused after the page closed unexpectedly/i.test(r?.innerText || '');
                    });
                    if (!b) return null;
                    let root = b.parentElement;
                    while (root && root.querySelectorAll('.ChartTitle_pair__7OHIE').length === 0 && root.parentElement) {
                        root = root.parentElement;
                    }
                    const p = root?.querySelector('.ChartTitle_pair__7OHIE')?.textContent?.trim() || 'UNKNOWN';
                    b.click();
                    return p;
                })()""")
                if not pair_clicked:
                    break
                res["retry_clicked"] += 1
                res["retry_pairs"].append(pair_clicked)
                if per_pair_retries is not None:
                    per_pair_retries[pair_clicked] = per_pair_retries.get(pair_clicked, 0) + 1
                await asyncio.sleep(retry_spacing_sec)

            if res["retry_clicked"] > 0:
                await asyncio.sleep(1.5)

            snap = await self._ev("""(() => {
                const titles = Array.from(document.querySelectorAll('.ChartTitle_pair__7OHIE'));
                const cells = [];
                for (const el of titles) {
                    const pair = el.textContent.trim();
                    let root = el.parentElement;
                    while (root && root.parentElement && root.parentElement.querySelectorAll('.ChartTitle_pair__7OHIE').length === 1) {
                        root = root.parentElement;
                    }
                    const txt = (root?.innerText || '').replace(/\\n+/g, ' | ');
                    cells.push({ pair, txt });
                }
                const t = document.body.innerText || '';
                return {
                    unique_pairs: new Set(cells.map(c => c.pair)).size,
                    retry_remaining: Array.from(document.querySelectorAll('button')).filter(x => (x.textContent || '').trim() === 'Retry').length,
                    stopped: (t.match(/Stopped|Calculation timed out/g) || []).length,
                    script_err: (t.match(/Script error/g) || []).length,
                    paused: (t.match(/Paused/g) || []).length,
                    loading: (t.match(/Loading[….]{1,3}/g) || []).length,
                    agg_liq: (t.match(/Aggregated Liquidations/g) || []).length,
                    live_z: (t.match(/Short Z\\s*[+-]?[0-9]/g) || []).length,
                    hidden_spoofed: document.hidden === false && document.visibilityState === 'visible',
                    cells,
                };
            })()""")
            if isinstance(snap, dict):
                cells = snap.pop("cells", [])
                res.update(snap)
                now_ts = int(time.time())
                for c in cells:
                    pair = c["pair"]
                    txt = c["txt"]
                    m_liq = re.search(r"Long\$([0-9.,]+[KMB]?)Short\$([0-9.,]+[KMB]?)", txt)
                    m_z = re.search(
                        r"Short Z\s*([+-]?[0-9.]+)\s*Short ModZ(?:\s*\([^)]*\))?\s*([+-]?[0-9.]+)\s*Long Z\s*\(inv\)\s*([+-]?[0-9.]+)(?:\s*Long ModZ(?:\s*\([^)]*\))?\s*([+-]?[0-9.]+))?",
                        txt,
                    )
                    m_sz = None if m_z else re.search(r"Short Z\s*([+-]?[0-9.]+)", txt)
                    m_smz = None if m_z else re.search(r"Short ModZ(?:\s*\([^)]*\))?\s*([+-]?[0-9.]+)", txt)
                    m_lz = None if m_z else re.search(r"Long Z\s*\(inv\)\s*([+-]?[0-9.]+)", txt)
                    m_lmz = None if m_z else re.search(r"Long ModZ(?:\s*\([^)]*\))?\s*([+-]?[0-9.]+)", txt)
                    m_px = re.search(r"\b30m\s*\|\s*·?\s*Binance\s*\|\s*([0-9.,]+)", txt) or re.search(
                        r"\b([0-9]+(?:\.[0-9]+)?)\s*[+-][0-9.]+%", txt
                    )
                    has_live_z = bool(m_z or m_sz or m_lz) and (
                        "Stopped" not in txt
                        and "timed out" not in txt
                        and "Script error" not in txt
                        and "Loading" not in txt
                        and "Paused" not in txt
                    )
                    pane_status = (
                        "LIVE" if has_live_z else (
                            "STOPPED" if ("Stopped" in txt or "timed out" in txt) else (
                                "ERR" if "Script error" in txt else ("LOADING" if "Loading" in txt else "PAUSED")
                            )
                        )
                    )
                    res["panes"][pair] = {
                        "layout": self.tag,
                        "status": pane_status,
                        "last_px": float(m_px.group(1).replace(",", "")) if m_px else None,
                        "long_liq_usd": _parse_usd_abbrev(m_liq.group(1)) if m_liq else None,
                        "short_liq_usd": _parse_usd_abbrev(m_liq.group(2)) if m_liq else None,
                        "short_z": float(m_z.group(1)) if m_z else (float(m_sz.group(1)) if m_sz else None),
                        "short_modz": float(m_z.group(2)) if m_z else (float(m_smz.group(1)) if m_smz else None),
                        "long_z_inv": float(m_z.group(3)) if m_z else (float(m_lz.group(1)) if m_lz else None),
                        "long_modz_inv": (
                            float(m_z.group(4)) if (m_z and m_z.group(4) is not None)
                            else (float(m_lmz.group(1)) if m_lmz else None)
                        ),
                        "updated_ts": now_ts,
                    }
                # Single source of truth: per-tab live_z matches parsed LIVE panes (same definition as live_z_total)
                res["live_z"] = sum(1 for v in res["panes"].values() if v.get("status") == "LIVE")
            if auto_preload and self.tag == "MN" and res["retry_remaining"] == 0:
                try:
                    pl_msg = await self.maybe_preload_60d()
                    if pl_msg:
                        res["preload"] = pl_msg
                except Exception:
                    pass
            res["ok"] = True
        except Exception as exc:
            res["error"] = str(exc)[:180]
            await self.close()
        return res


async def run_loop(cdp_port: int, interval: float, once: bool, auto_preload: bool = True) -> None:
    keepers: dict[str, PersistentTabKeeper] = {}
    last_good_panes: dict[str, dict[str, Any]] = {}
    total_retries = 0
    per_pair: dict[str, int] = {}
    try:
        while True:
            now_iso = datetime.now(timezone.utc).isoformat()
            out: dict[str, Any] = {
                "updated_utc": now_iso,
                "updated_ts": int(time.time()),
                "cdp_ok": False,
                "tabs": [],
                "all_panes": {},
                "layout_count": 0,
                "unique_pairs_total": 0,
                "live_z_total": 0,
                "stopped_total": 0,
                "total_auto_retries": total_retries,
                "per_pair_retries": dict(per_pair),
            }
            try:
                raw = urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=4).read()
                tabs = json.loads(raw)
                out["cdp_ok"] = True
                targets = [
                    t for t in tabs
                    if t.get("type") == "page" and any(f"coinglass.com/legend/{k}" in t.get("url", "") for k in TRACKED_LAYOUTS)
                ]
                active_ids = {t["id"] for t in targets}
                for old_id in list(keepers.keys()):
                    if old_id not in active_ids:
                        await keepers.pop(old_id).close()
                for t in targets:
                    k = keepers.get(t["id"])
                    if k is None or k.ws_url != t["webSocketDebuggerUrl"]:
                        if k is not None:
                            await k.close()
                        k = PersistentTabKeeper(t["id"], t["webSocketDebuggerUrl"], t["url"])
                        keepers[t["id"]] = k
                # Scrape all layouts concurrently in parallel!
                results = await asyncio.gather(
                    *(keepers[t["id"]].heal_and_scrape(retry_spacing_sec=1.5, per_pair_retries=per_pair, auto_preload=auto_preload) for t in targets),
                    return_exceptions=True,
                )
                merged: dict[str, dict[str, Any]] = {}
                for r in results:
                    if isinstance(r, Exception):
                        out["tabs"].append({"ok": False, "error": str(r)[:180], "panes": {}})
                        continue
                    total_retries += int(r.get("retry_clicked") or 0)
                    out["tabs"].append(r)
                    # Merge primary multi-chart layouts TX + VJ + L3 (never let single-chart HZ overwrite them)
                    if r.get("tag") in ("TX", "VJ", "L3"):
                        out["layout_count"] += 1
                        out["stopped_total"] += int(r.get("stopped") or 0)
                        for pair, pinfo in (r.get("panes") or {}).items():
                            merged[pair] = pinfo
                            if pinfo.get("status") == "LIVE":
                                last_good_panes[pair] = dict(pinfo)
                # Keep recently-LIVE panes marked STALE (<=60s) during transient tab re-hydration
                # so :3058 doesn't flash blank while live_z_total stays strictly honest.
                now_m = int(time.time())
                for pair, prev in list(last_good_panes.items()):
                    age_p = now_m - int(prev.get("updated_ts") or 0)
                    if age_p > 60:
                        last_good_panes.pop(pair, None)
                    elif pair not in merged:
                        merged[pair] = {**prev, "status": "STALE"}
                out["all_panes"] = merged
                out["unique_pairs_total"] = len(merged)
                out["live_z_total"] = sum(1 for v in merged.values() if v.get("status") == "LIVE")
            except Exception as exc:
                out["error"] = str(exc)[:180]
            out["total_auto_retries"] = total_retries
            out["per_pair_retries"] = dict(per_pair)
            _atomic_write(HEALTH_PATH, out)
            _atomic_write(HEALTH_PATH_3058, out)

            parts = [
                f"{t.get('tag','LG')}:liveZ={t.get('live_z')}/{t.get('unique_pairs')} stop={t.get('stopped')} pause={t.get('paused')} retry={t.get('retry_clicked')}/{t.get('retry_remaining')}"
                for t in out["tabs"]
            ]
            summary = ", ".join(parts) or f"cdp_ok={out.get('cdp_ok')}"
            print(
                f"[{out['updated_utc'][11:19]}Z] {summary} | TOT={out['live_z_total']}/{out['unique_pairs_total']} keepalive=ON healed={total_retries}",
                flush=True,
            )
            if once:
                break
            await asyncio.sleep(interval)
    finally:
        for k in keepers.values():
            await k.close()


def _ensure_headless_stdio(log_path: Path | None = None) -> None:
    """Redirect stdout/stderr safely under pythonw.exe / windowless WMI launches."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    target = log_path or (REPO_ROOT / "coinglass_live_3058" / "data" / "cg_legend_autoretry.log")
    target.parent.mkdir(parents=True, exist_ok=True)
    fh = open(target, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = fh
    if sys.stderr is None:
        sys.stderr = fh


def main() -> None:
    _ensure_headless_stdio()
    p = argparse.ArgumentParser(description="CoinGlass Legend Dual-Layout Keep-Alive & Auto-Retry Watchdog")
    p.add_argument("--cdp-port", type=int, default=9222)
    p.add_argument("--interval", type=float, default=6.0)
    p.add_argument("--once", action="store_true")
    p.add_argument("--no-auto-preload", action="store_true")
    args = p.parse_args()
    asyncio.run(run_loop(args.cdp_port, args.interval, args.once, auto_preload=not args.no_auto_preload))


if __name__ == "__main__":
    main()
