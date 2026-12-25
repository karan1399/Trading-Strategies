"""Automated UI verification for :3058 using Anthropic webapp-testing Playwright pattern.

Run directly against live :3058:
  python scripts/verify_3058_ui_playwright.py
Or via Anthropic's with_server.py lifecycle wrapper for isolated testing.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright


def verify_3058(url: str, screenshot_path: str | None = None) -> int:
    console_errors: list[str] = []
    http_errors: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("response", lambda r: http_errors.append(f"{r.status} {r.url}") if r.status >= 400 else None)

        page.goto(url, wait_until="networkidle", timeout=20000)
        page.wait_for_selector("#liveCards .scard", timeout=10000)
        page.wait_for_selector("#dryCards .scard", timeout=10000)
        page.wait_for_timeout(800)

        live_cards = page.locator("#liveCards .scard").count()
        dry_cards = page.locator("#dryCards .scard").count()
        assert live_cards == 3, f"Expected 3 LIVE cards, got {live_cards}"
        assert dry_cards == 4, f"Expected 4 DRY cards, got {dry_cards}"

        # Check DRY card .scard-meta spans do not wrap onto 2 lines (height <= 20px)
        max_meta_h = page.evaluate("""() => {
            const spans = Array.from(document.querySelectorAll('#dryCards .scard-meta span'));
            return Math.max(0, ...spans.map(s => s.getBoundingClientRect().height));
        }""")

        # Check SVG Y-axis text labels have zero vertical overlap
        y_overlaps = page.evaluate("""() => {
            const txts = Array.from(document.querySelectorAll('#ecWrap svg text'))
                .filter(t => t.getBoundingClientRect().x < 120);
            const rects = txts.map(t => ({ txt: t.textContent, r: t.getBoundingClientRect() }));
            let bad = [];
            for (let i = 0; i < rects.length; i++) {
                for (let j = i + 1; j < rects.length; j++) {
                    const a = rects[i].r, b = rects[j].r;
                    const overlapY = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
                    const overlapX = Math.min(a.right, b.right) - Math.max(a.left, b.left);
                    if (overlapY > 1 && overlapX > 1) bad.push([rects[i].txt, rects[j].txt]);
                }
            }
            return bad;
        }""")

        # Click Delta India LIVE card and assert chart + Trades Explorer filter update
        page.locator("#liveCards .scard").nth(1).click()
        page.wait_for_timeout(300)
        chart_title_delta = page.locator("#chartTitle").inner_text()
        assert "Delta India" in chart_title_delta, f"Unexpected chart title: {chart_title_delta}"

        # Expand first trade row and assert detail drawer appears
        before_rows = page.locator("#tbTrades tr").count()
        page.locator("#tbTrades tr.clickable").first.click()
        page.wait_for_timeout(200)
        after_rows = page.locator("#tbTrades tr").count()
        assert after_rows == before_rows + 1, f"Trade drawer did not expand ({before_rows} -> {after_rows})"

        # Check 90D Baseline tab and back to Live vs DRY
        page.get_by_role("button", name="90D Baseline").click()
        page.wait_for_timeout(250)
        assert "90-Day Equity Curve" in page.locator("#chartTitle").inner_text()
        page.get_by_role("button", name="Live vs DRY").click()
        page.wait_for_timeout(250)

        # Capture dark screenshot after polish
        if screenshot_path:
            Path(screenshot_path).parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=screenshot_path, full_page=False)

        # Verify Light <-> Dark theme switch
        page.locator("#themeBtn").click()
        page.wait_for_timeout(200)
        assert page.evaluate("() => document.documentElement.getAttribute('data-theme')") == "light"
        page.locator("#themeBtn").click()
        page.wait_for_timeout(200)
        assert page.evaluate("() => document.documentElement.getAttribute('data-theme')") == "dark"

        # Check Trades Explorer horizontal overflow inside its wrapper at 1440px
        te_overflow = page.evaluate("""() => {
            const w = document.querySelector('#tbTrades')?.closest('.tbl-wrap');
            return w ? { scrollW: w.scrollWidth, clientW: w.clientWidth } : null;
        }""")

        browser.close()

    print(f"UI_VERIFY: live_cards={live_cards} dry_cards={dry_cards} max_dry_meta_h={max_meta_h:.1f}px y_overlaps={y_overlaps} drawer={before_rows}->{after_rows} te_overflow={te_overflow}")
    print(f"CONSOLE_ERRORS={len(console_errors)} HTTP_ERRORS={len(http_errors)}")
    if console_errors:
        print("  CONSOLE_ERR_SAMPLE:", console_errors[:5])
    if http_errors:
        print("  HTTP_ERR_SAMPLE:", http_errors[:5])

    ok = (not console_errors and not http_errors and not y_overlaps and max_meta_h <= 22.0)
    return 0 if ok else 1


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:3058/")
    ap.add_argument("--screenshot", default="")
    args = ap.parse_args()
    sys.exit(verify_3058(args.url, args.screenshot or None))


if __name__ == "__main__":
    main()
