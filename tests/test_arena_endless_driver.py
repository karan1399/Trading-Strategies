"""Unit tests for scripts/arena_endless_driver.py."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts import arena_endless_driver as drv  # noqa: E402


def _snap(**over):
    base = {
        "url": "https://arena.ai/agent/test",
        "hasStopButton": False,
        "hasComposer": True,
        "composerType": "tiptap",
        "visibleChallenge": False,
        "authBlocked": False,
        "confirmButtons": [],
        "dialogs": [],
        "bodyTail": "Bottom line idle",
    }
    base.update(over)
    return base


def test_classify_states_fail_closed_and_keep_working() -> None:
    assert drv.classify_arena_dom_state(_snap(visibleChallenge=True, hasStopButton=True)) == "BLOCKED_CAPTCHA_OR_AUTH"
    assert drv.classify_arena_dom_state(_snap(authBlocked=True)) == "BLOCKED_CAPTCHA_OR_AUTH"
    assert drv.classify_arena_dom_state(_snap(hasStopButton=True)) == "GENERATING"
    assert drv.classify_arena_dom_state(_snap(confirmButtons=["Yes", "No"])) == "NEEDS_ESC_CONFIRM"
    assert drv.classify_arena_dom_state(_snap(hasCloseReviewBtn=True, hasComposer=False)) == "NEEDS_ESC_CONFIRM"
    assert drv.classify_arena_dom_state(_snap(dialogs=["Keep working?"])) == "NEEDS_ESC_CONFIRM"
    assert drv.classify_arena_dom_state(_snap()) == "IDLE_DONE"
    assert drv.classify_arena_dom_state(_snap(hasComposer=False)) == "COMPOSER_MISSING"


def test_should_reprompt_respects_settle_and_cooldown() -> None:
    assert drv.should_reprompt("GENERATING", 5, 2, 0.0, 100.0, 45.0) is False
    assert drv.should_reprompt("BLOCKED_CAPTCHA_OR_AUTH", 5, 2, 0.0, 100.0, 45.0) is False
    assert drv.should_reprompt("IDLE_DONE", 1, 2, 0.0, 100.0, 45.0) is False
    assert drv.should_reprompt("IDLE_DONE", 2, 2, 80.0, 100.0, 45.0) is False
    assert drv.should_reprompt("NEEDS_ESC_CONFIRM", 2, 2, 10.0, 100.0, 45.0) is True
    assert drv.should_reprompt("IDLE_DONE", 2, 2, 10.0, 100.0, 45.0) is True


def test_send_esc_and_prompt_presses_esc_inserts_text_and_verifies() -> None:
    page = MagicMock()
    page.evaluate.side_effect = [
        _snap(bodyTail="before"),         # snap_after_esc (confirm cleared!)
        True,                             # clicked_send button
        _snap(hasStopButton=True),        # verification poll sees Stop generating
    ]
    tiptap_loc = MagicMock()
    tiptap_loc.count.return_value = 1
    tiptap_loc.is_visible.return_value = True
    page.locator.return_value.first = tiptap_loc

    ok, detail = drv.send_esc_and_prompt(page, "Scan all 112 assets", esc_count=2, verify_timeout_s=3.0)
    assert ok is True
    assert detail == "verified_generating_stop_visible"

    esc_calls = [c.args[0] for c in page.keyboard.press.call_args_list if c.args[0] == "Escape"]
    assert len(esc_calls) == 2
    page.keyboard.insert_text.assert_called_once_with("Scan all 112 assets")


def test_send_esc_and_prompt_aborts_if_captcha_appears() -> None:
    page = MagicMock()
    page.evaluate.return_value = _snap(visibleChallenge=True)

    ok, detail = drv.send_esc_and_prompt(page, "Test", esc_count=1, verify_timeout_s=1.0)
    assert ok is False
    assert detail == "blocked_by_captcha_or_auth_after_esc"
    page.keyboard.insert_text.assert_not_called()


def test_find_arena_page_skips_closed_and_matches_slugless_agent_url() -> None:
    closed_page = MagicMock()
    closed_page.is_closed.return_value = True
    closed_page.url = "https://arena.ai/agent/stale"

    active_page = MagicMock()
    active_page.is_closed.return_value = False
    active_page.url = "https://arena.ai/agent"

    ctx = MagicMock()
    ctx.pages = [closed_page, active_page]
    browser = MagicMock()
    browser.contexts = [ctx]

    assert drv.find_arena_page(browser, "arena.ai/agent") is active_page
    assert drv.should_reconnect_missing_tab(3) is False
    assert drv.should_reconnect_missing_tab(4) is True
