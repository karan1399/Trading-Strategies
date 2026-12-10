#!/usr/bin/env python3
"""
scripts/arena_endless_driver.py — Chrome CDP Watchdog & Auto-Reprompter for Arena.ai

Attaches to an already-running Google Chrome DevTools port (default http://127.0.0.1:9222),
locates the Arena.ai agent tab, monitors generation state, and when Arena pauses/stops
(including showing "Keep working" / Yes-No confirmation bars):
  1. Verifies no visible CAPTCHA challenge or auth wall is active (never bypasses blocks).
  2. Presses `Escape` to dismiss any "Yes / No / Keep working" prompt overlay cleanly.
  3. Focuses Arena's TipTap ProseMirror composer (`div.tiptap.ProseMirror[contenteditable="true"]`),
     inserts the prompt without overwriting your Windows Clipboard, and submits it.
  4. Verifies Arena resumed generation before entering cooldown.

Usage:
  python scripts/arena_endless_driver.py --once --dry-run
  python scripts/arena_endless_driver.py --prompt-file desk/ARENA_ENDLESS_PROMPT.txt
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PROMPT_FILE = REPO_ROOT / "desk" / "ARENA_ENDLESS_PROMPT.txt"

FALLBACK_PROMPT = (
    "Continue autonomous end-to-end market scanning on :3057 across all 112 assets "
    "(Crypto 41, Forex 15, Commodities 8, Indices/ETFs 13, Equities 35) + CURATED 231. "
    "Evaluate multi-session auction levels (Today/PD/Weekly VAH-POC-VAL, nPOC, dPOC migration, VWAP bands), "
    "tick footprint (delta, absorption, exhaustion, trapped longs/shorts, finished/unfinished auctions), "
    "liquidation heatmap shelves + race odds, CVD, OI quadrant, Funding, DOM, GEX, and HAC/DSR stats. "
    "Push every ARMED/CONFIRMED setup and scan heartbeat to origin/main via desk/ARENA_LIVE_SIGNALS.md "
    "(PROPOSE-ONLY; strict <=900s freshness; never ask confirmation questions)."
)

# Read-only DOM probe executed inside the open Arena tab.
DOM_PROBE_JS = """() => {
  const stopBtn = Array.from(document.querySelectorAll('button')).find(b => {
    const r = b.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0 || b.disabled) return false;
    const aria = (b.getAttribute('aria-label') || '').toLowerCase();
    const txt = (b.innerText || '').trim().toLowerCase();
    return aria.includes('stop') || txt === 'stop' || txt === 'stop generating';
  });

  const tiptap = Array.from(document.querySelectorAll('div.tiptap.ProseMirror[contenteditable="true"]'))
    .find(el => { const r = el.getBoundingClientRect(); return r.width > 50 && r.height > 10; });
  const fallbackTa = Array.from(document.querySelectorAll('textarea:not(.g-recaptcha-response)'))
    .find(el => { const r = el.getBoundingClientRect(); return r.width > 50 && r.height > 10 && !el.disabled; });

  const visibleChallenge = Array.from(document.querySelectorAll('iframe')).some(f => {
    const src = (f.getAttribute('src') || '').toLowerCase();
    const title = (f.getAttribute('title') || '').toLowerCase();
    const r = f.getBoundingClientRect();
    const isCaptcha = src.includes('recaptcha') || src.includes('turnstile') || src.includes('hcaptcha') || title.includes('challenge');
    return isCaptcha && r.width > 40 && r.height > 40;
  });

  const closeReviewBtn = Array.from(document.querySelectorAll('button')).find(b => {
    const r = b.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && (b.getAttribute('aria-label') || '').toLowerCase().includes('close review panel');
  });

  const confirmBtns = Array.from(document.querySelectorAll('button')).filter(b => {
    const r = b.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const t = (b.innerText || '').trim().toLowerCase();
    return t === 'yes' || t === 'no' || t.includes('keep working') || t.includes('continue generating');
  }).map(b => (b.innerText || '').trim());

  const dialogs = Array.from(document.querySelectorAll('[role="dialog"], [role="alertdialog"]')).map(d => {
    const r = d.getBoundingClientRect();
    return r.width > 20 && r.height > 20 ? (d.innerText || '').trim().slice(0, 200) : '';
  }).filter(Boolean);

  const authBlocked = dialogs.some(t => /sign in|log in|verify you are human|captcha/i.test(t));
  const bodyTail = (document.body ? document.body.innerText : '').slice(-1800);

  return {
    url: location.href,
    hasStopButton: Boolean(stopBtn),
    hasComposer: Boolean(tiptap || fallbackTa),
    hasCloseReviewBtn: Boolean(closeReviewBtn),
    composerType: tiptap ? 'tiptap' : (fallbackTa ? 'textarea' : 'none'),
    visibleChallenge,
    authBlocked,
    confirmButtons: confirmBtns,
    dialogs,
    bodyTail,
  };
}"""


def stamp() -> str:
    return datetime.now().strftime("%H:%M:%S")


def tail_hash(body_tail: str) -> str:
    return hashlib.sha256(body_tail.encode("utf-8", errors="replace")).hexdigest()[:16]


def classify_arena_dom_state(snap: Mapping[str, Any]) -> str:
    """Classify Arena tab DOM state cleanly and fail-closed on challenges."""
    if snap.get("visibleChallenge") or snap.get("authBlocked"):
        return "BLOCKED_CAPTCHA_OR_AUTH"
    if snap.get("hasStopButton"):
        return "GENERATING"

    dialogs = snap.get("dialogs") or []
    confirm_btns = snap.get("confirmButtons") or []
    keep_working_dialog = any(
        any(kw in str(d).lower() for kw in ("keep working", "continue?", "yes", "continue generating"))
        for d in dialogs
    )
    if confirm_btns or keep_working_dialog or snap.get("hasCloseReviewBtn"):
        return "NEEDS_ESC_CONFIRM"
    if snap.get("hasComposer"):
        return "IDLE_DONE"
    return "COMPOSER_MISSING"


def should_reprompt(
    state: str,
    stable_idle_polls: int,
    settle_polls: int,
    last_sent_ts: float,
    now_ts: float,
    cooldown_s: float,
) -> bool:
    """Only reprompt after Arena stays non-generating for >= settle_polls & past cooldown."""
    if state not in ("IDLE_DONE", "NEEDS_ESC_CONFIRM"):
        return False
    if stable_idle_polls < settle_polls:
        return False
    return (now_ts - last_sent_ts) >= cooldown_s


def cdp_reachable(cdp_url: str, timeout_s: float = 3.0) -> bool:
    url = cdp_url.rstrip("/") + "/json/version"
    try:
        with urllib.request.urlopen(url, timeout=timeout_s) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, ValueError):
        return False


def find_arena_page(browser: Any, url_substr: str) -> Any | None:
    """Locate the open Arena agent page across all existing Chrome contexts."""
    needle = url_substr.lower()
    for ctx in browser.contexts:
        for page in ctx.pages:
            try:
                if hasattr(page, "is_closed") and page.is_closed():
                    continue
                if needle in (page.url or "").lower():
                    return page
            except Exception:
                continue
    return None


def should_reconnect_missing_tab(missing_tab_polls: int, threshold: int = 4) -> bool:
    """Trigger CDP reconnect when Playwright's cached context misses an open tab repeatedly."""
    return missing_tab_polls >= threshold


def load_prompt(prompt_file: Path | None, inline_prompt: str | None) -> str:
    if inline_prompt and inline_prompt.strip():
        return inline_prompt.strip()
    if prompt_file and prompt_file.exists():
        txt = prompt_file.read_text(encoding="utf-8", errors="replace").strip()
        if txt:
            return txt
    return FALLBACK_PROMPT


def send_esc_and_prompt(
    page: Any,
    prompt_text: str,
    *,
    esc_count: int = 2,
    verify_timeout_s: float = 12.0,
) -> tuple[bool, str]:
    """Hit Escape (plus fallback close-review-panel click if still open), inject prompt, submit, verify."""
    # Ensure window/page focus so Escape reliably reaches React listeners even if Chrome is unfocused.
    try:
        page.bring_to_front()
    except Exception:
        pass
    for _ in range(max(1, esc_count)):
        page.keyboard.press("Escape")
        time.sleep(0.45)

    snap_after_esc = page.evaluate(DOM_PROBE_JS)
    post_state = classify_arena_dom_state(snap_after_esc)
    if post_state == "NEEDS_ESC_CONFIRM":
        # Background CDP window may ignore Escape; click the exact "Close review panel" (Esc ×) button.
        page.evaluate("""() => {
          const btn = document.querySelector('button[aria-label*="Close review panel" i]');
          if (btn) btn.click();
        }""")
        for _ in range(6):
            time.sleep(0.4)
            snap_after_esc = page.evaluate(DOM_PROBE_JS)
            post_state = classify_arena_dom_state(snap_after_esc)
            if post_state != "NEEDS_ESC_CONFIRM":
                break
    elif post_state == "COMPOSER_MISSING":
        for _ in range(5):
            time.sleep(0.3)
            snap_after_esc = page.evaluate(DOM_PROBE_JS)
            post_state = classify_arena_dom_state(snap_after_esc)
            if post_state != "COMPOSER_MISSING":
                break

    if post_state == "BLOCKED_CAPTCHA_OR_AUTH":
        return False, "blocked_by_captcha_or_auth_after_esc"
    if post_state == "GENERATING":
        return True, "already_generating_after_esc"
    if post_state == "COMPOSER_MISSING":
        return False, "composer_not_visible_after_esc"

    tiptap = page.locator('div.tiptap.ProseMirror[contenteditable="true"]').first
    if tiptap.count() > 0 and tiptap.is_visible():
        tiptap.click()
    else:
        ta = page.locator("textarea:not(.g-recaptcha-response)").first
        ta.click()

    time.sleep(0.2)
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    time.sleep(0.15)
    # insert_text handles multi-line prompts without sending premature Enter keystrokes
    page.keyboard.insert_text(prompt_text)
    time.sleep(0.4)

    clicked_send = page.evaluate("""() => {
      const candidates = Array.from(document.querySelectorAll('button'));
      const sendBtn = candidates.find(b => {
        const r = b.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0 || b.disabled) return false;
        const aria = (b.getAttribute('aria-label') || '').toLowerCase();
        const txt = (b.innerText || '').trim().toLowerCase();
        return aria.includes('send') || aria.includes('submit') || txt === 'send';
      });
      if (sendBtn) { sendBtn.click(); return true; }
      return false;
    }""")
    if not clicked_send:
        page.keyboard.press("Enter")

    before_hash = tail_hash(snap_after_esc.get("bodyTail", ""))
    deadline = time.time() + verify_timeout_s
    while time.time() < deadline:
        time.sleep(1.0)
        cur = page.evaluate(DOM_PROBE_JS)
        if cur.get("hasStopButton"):
            return True, "verified_generating_stop_visible"
        if tail_hash(cur.get("bodyTail", "")) != before_hash:
            return True, "verified_dom_changed"
    return False, "submitted_but_no_start_signal_within_timeout"


def run_loop(
    *,
    cdp_url: str,
    url_substr: str,
    prompt_text: str,
    poll_s: float,
    settle_polls: int,
    cooldown_s: float,
    dry_run: bool,
    once: bool,
    now_fn: Callable[[], float] = time.time,
) -> int:
    from playwright.sync_api import sync_playwright

    if not cdp_reachable(cdp_url):
        print(f"[{stamp()}] ERROR: Chrome DevTools unreachable at {cdp_url}", file=sys.stderr)
        return 2

    last_tail_h = ""
    stable_idle_polls = 0
    missing_tab_polls = 0
    last_sent_ts = 0.0
    consecutive_errors = 0

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(cdp_url)
        try:
            while True:
                try:
                    page = find_arena_page(browser, url_substr)
                    if page is None:
                        missing_tab_polls += 1
                        print(f"[{stamp()}] WAITING ({missing_tab_polls}): No tab matching {url_substr!r}", flush=True)
                        stable_idle_polls = 0
                        if should_reconnect_missing_tab(missing_tab_polls):
                            print(f"[{stamp()}] Reconnecting CDP to refresh stale tab list...", flush=True)
                            try:
                                browser.close()
                            except Exception:
                                pass
                            browser = pw.chromium.connect_over_cdp(cdp_url)
                            missing_tab_polls = 0
                    else:
                        missing_tab_polls = 0
                        snap = page.evaluate(DOM_PROBE_JS)
                        state = classify_arena_dom_state(snap)
                        cur_h = tail_hash(snap.get("bodyTail", ""))

                        if state in ("IDLE_DONE", "NEEDS_ESC_CONFIRM") and cur_h == last_tail_h:
                            stable_idle_polls += 1
                        elif state in ("IDLE_DONE", "NEEDS_ESC_CONFIRM"):
                            stable_idle_polls = 1
                        else:
                            stable_idle_polls = 0
                        last_tail_h = cur_h

                        print(
                            f"[{stamp()}] state={state} stable={stable_idle_polls}/{settle_polls} "
                            f"composer={snap.get('composerType')} confirm={snap.get('confirmButtons')} "
                            f"url={snap.get('url')}",
                            flush=True,
                        )

                        if state == "BLOCKED_CAPTCHA_OR_AUTH":
                            print(
                                f"[{stamp()}] PAUSED (human action needed): visible CAPTCHA/auth challenge on Arena.",
                                flush=True,
                            )
                        elif should_reprompt(state, stable_idle_polls, settle_polls, last_sent_ts, now_fn(), cooldown_s):
                            if dry_run:
                                print(
                                    f"[{stamp()}] DRY-RUN: would press Esc x2 & send {len(prompt_text)}-char prompt.",
                                    flush=True,
                                )
                            else:
                                live_prompt = load_prompt(DEFAULT_PROMPT_FILE, None) if prompt_text == load_prompt(DEFAULT_PROMPT_FILE, None) else prompt_text
                                ok, detail = send_esc_and_prompt(page, live_prompt)
                                last_sent_ts = now_fn()
                                stable_idle_polls = 0
                                print(f"[{stamp()}] REPROMPT ok={ok} detail={detail}", flush=True)
                    consecutive_errors = 0
                except KeyboardInterrupt:
                    print(f"[{stamp()}] Stopped by user.", flush=True)
                    return 0
                except Exception as exc:
                    consecutive_errors += 1
                    print(f"[{stamp()}] WARN ({consecutive_errors}): {exc}", flush=True)
                    if consecutive_errors >= 10:
                        print(f"[{stamp()}] Reconnecting CDP after 10 errors...", flush=True)
                        browser = pw.chromium.connect_over_cdp(cdp_url)
                        consecutive_errors = 0

                if once:
                    return 0
                time.sleep(poll_s)
        finally:
            try:
                browser.close()
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cdp-url", default=os.environ.get("CHROME_CDP_URL", "http://127.0.0.1:9222"))
    ap.add_argument("--url-substr", default="arena.ai/agent")
    ap.add_argument("--prompt-file", type=Path, default=DEFAULT_PROMPT_FILE)
    ap.add_argument("--prompt", default=None, help="Inline prompt override (takes precedence over --prompt-file)")
    ap.add_argument("--poll-seconds", type=float, default=5.0)
    ap.add_argument("--settle-polls", type=int, default=2, help="Consecutive stable idle polls before pressing Esc")
    ap.add_argument("--cooldown-seconds", type=float, default=45.0, help="Minimum seconds between prompt submissions")
    ap.add_argument("--dry-run", action="store_true", help="Inspect state without pressing Esc or sending prompt")
    ap.add_argument("--once", action="store_true", help="Run a single poll cycle and exit")
    args = ap.parse_args(argv)

    prompt_text = load_prompt(args.prompt_file, args.prompt)
    print(
        f"[{stamp()}] Arena Endless Driver | cdp={args.cdp_url} target={args.url_substr} "
        f"prompt_chars={len(prompt_text)} dry_run={args.dry_run}",
        flush=True,
    )
    return run_loop(
        cdp_url=args.cdp_url,
        url_substr=args.url_substr,
        prompt_text=prompt_text,
        poll_s=args.poll_seconds,
        settle_polls=args.settle_polls,
        cooldown_s=args.cooldown_seconds,
        dry_run=args.dry_run,
        once=args.once,
    )


if __name__ == "__main__":
    raise SystemExit(main())
