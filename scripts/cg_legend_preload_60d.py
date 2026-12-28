#!/usr/bin/env python3
"""Preload >=60d of history on CoinGlass Legend intraday tabs via CDP 9222.

Why this exists:
  CoinGlass Legend initially loads only ~1,000 bars per chart (1D=999d, 4h=166d,
  1h=41d, 30m=20d, 15m=10d, 5m=3d) and resets the bar cache whenever you switch TF.
  Because `bar` grows when you pan left, panning left until `Day_Pivot_Levels` clears
  its `LTF d=<N><60` tag restores the full 1D naked liquidation rays right on 30m/1h.

Usage:
  python scripts/cg_legend_preload_60d.py --port 9222 --layout OQEF71Gp --max-drags 10
"""
from __future__ import annotations

import argparse
import base64
import json
import time
import urllib.request

import websocket


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=9222)
    ap.add_argument("--layout", default="OQEF71Gp")
    ap.add_argument("--min-drags", type=int, default=4)
    ap.add_argument("--max-drags", type=int, default=5)
    ap.add_argument("--screenshot", default="")
    args = ap.parse_args()

    tabs = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{args.port}/json/list", timeout=5).read())
    cg = next((t for t in tabs if args.layout in t.get("url", "")), None)
    if not cg:
        print(f"ERROR: no tab matching layout {args.layout}")
        return 1

    ws = websocket.create_connection(cg["webSocketDebuggerUrl"], timeout=25)
    seq = 0

    def send_cdp(method: str, params: dict | None = None) -> dict:
        nonlocal seq
        seq += 1
        my = seq
        ws.send(json.dumps({"id": my, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == my:
                return msg

    def eval_js(expr: str):
        r = send_cdp("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        return r.get("result", {}).get("result", {}).get("value")

    def read_dpl() -> str:
        eval_js("""(() => {
          const b = Array.from(document.querySelectorAll('button')).find(x => /^Indicators \\d+/.test((x.innerText||'').trim()));
          if (b && b.getAttribute('aria-expanded') !== 'true') b.click();
        })()""")
        time.sleep(0.15)
        return eval_js("""(() => {
          const r = Array.from(document.querySelectorAll('[class*="indicator-legend_row"]')).find(x => (x.innerText||'').includes('Day_Pivot_Levels'));
          return r ? r.innerText.replace(/\\s+/g,' ').trim() : 'NONE';
        })()""") or "NONE"

    def drag(x0: float, x1: float, y: float) -> None:
        send_cdp("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x0, "y": y, "button": "left", "clickCount": 1})
        for s in range(1, 6):
            send_cdp("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x0 + (x1 - x0) * s / 5, "y": y, "buttons": 1})
            time.sleep(0.04)
        send_cdp("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x1, "y": y, "button": "left"})

    send_cdp("Emulation.setFocusEmulationEnabled", {"enabled": True})
    send_cdp("Page.setWebLifecycleState", {"state": "active"})

    rect = eval_js("""(() => {
      const c = Array.from(document.querySelectorAll('canvas')).sort((a,b) => b.width*b.height - a.width*a.height)[0];
      if (!c) return null;
      const r = c.getBoundingClientRect();
      return {left: r.left, top: r.top, w: r.width, h: r.height};
    })()""")
    if not rect:
        print("ERROR: no chart canvas found")
        ws.close()
        return 1

    print("Title:", eval_js("document.title"))
    before = read_dpl()
    print("Before:", before)

    cy = rect["top"] + rect["h"] * 0.5
    x_left = rect["left"] + rect["w"] * 0.25
    x_right = rect["left"] + rect["w"] * 0.75

    drags_done = 0
    for i in range(1, args.max_drags + 1):
        # Drag canvas right to fetch older history pages
        drag(x_left, x_right, cy)
        drags_done = i
        time.sleep(1.5)
        txt = read_dpl()
        has_rays = ("R " in txt) or ("S " in txt)
        if i >= args.min_drags and has_rays and "Loading" not in txt and "LTF d=" not in txt and "NONE" not in txt:
            print(f"Cleared LTF depth warning after {i} drag(s)! -> {txt[:140]}")
            break
        print(f"  drag {i}: {txt[:140]}")

    # Return viewport to live edge and wait for full recompute
    for _ in range(min(drags_done + 2, 12)):
        drag(x_right, x_left, cy)
        time.sleep(0.35)
    time.sleep(2.5)
    for _ in range(6):
        after = read_dpl()
        if "Loading" not in after:
            break
        time.sleep(1.0)
    print("After :", after)

    if args.screenshot:
        res = send_cdp("Page.captureScreenshot", {"format": "png"})
        with open(args.screenshot, "wb") as f:
            f.write(base64.b64decode(res["result"]["data"]))
        print("Screenshot saved:", args.screenshot)

    ws.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
