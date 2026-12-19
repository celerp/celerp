# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
# Copyright (c) 2026 Noah Severs. All rights reserved.
"""
Browser tests for the AI module UI.

Tests the showcase page (non-cloud users), chat view (cloud users),
settings page, empty state, and drag-drop upload zone.

Run: pytest tests/test_browser/test_ai_page.py -m browser --tb=short
"""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import Page, expect

from .conftest import css_class, settled_boxes

# A fragment loaded by HTMX on page load is read once it has text, not after a fixed
# pause: its server read can take longer than any pause on a busy runner.
_LOADED = re.compile(r"\S")
_FRAGMENT_MS = 20_000

pytestmark = pytest.mark.browser


def _assert_no_crash(page: Page, context: str = "") -> None:
    body = page.locator("body").inner_text()
    assert "Internal Server Error" not in body, f"{context}: Internal Server Error"
    assert "Traceback (most recent call last)" not in body, f"{context}: Traceback"


# ── Showcase page (no session token = non-cloud user) ─────────────────────────

_PLAN_CARDS = ".ai-showcase__cta-cards > .ai-showcase__cta-card"


class TestShowcasePage:
    """AI showcase page renders for users without Cloud subscription."""

    def test_showcase_loads(self, page, ui_server):
        """AI page loads without crash."""
        resp = page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        assert resp.status != 500
        _assert_no_crash(page, "/ai")

    def test_showcase_has_headline(self, page, ui_server):
        """Hero headline is present and visible."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        headline = page.locator(".ai-showcase__headline")
        expect(headline).to_be_visible()
        expect(headline).to_have_text("Meet your AI operator")

    def test_showcase_has_subtitle(self, page, ui_server):
        """Subtitle describes the product."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        sub = page.locator(".ai-showcase__sub")
        expect(sub).to_be_visible()
        assert "manual data entry" in sub.inner_text()

    def test_showcase_no_duplicate_header(self, page, ui_server):
        """No redundant page-header H1 (removed in polish pass)."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        h1s = page.locator("h1")
        assert h1s.count() == 1, f"Expected 1 H1, got {h1s.count()}"

    def test_showcase_scenario_tabs(self, page, ui_server):
        """Five scenario tab buttons are rendered."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        tabs = page.locator(".ai-showcase__tab")
        assert tabs.count() == 5
        labels = [tabs.nth(i).inner_text() for i in range(5)]
        assert "Receipts to bills" in labels
        assert "Statement reconciliation" in labels
        assert "Smart Restock" in labels
        assert "Discrepancy Audit" in labels
        assert "Bulk Catalog Import" in labels

    def test_showcase_terminal_renders(self, page, ui_server):
        """Terminal window with title bar is present."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        terminal = page.locator(".ai-showcase__terminal")
        expect(terminal).to_be_visible()
        assert page.locator(".ai-showcase__dot--red").count() == 1
        assert page.locator(".ai-showcase__dot--yellow").count() == 1
        assert page.locator(".ai-showcase__dot--green").count() == 1
        expect(page.locator(".ai-showcase__term-title")).to_have_text("Celerp AI")

    def test_showcase_terminal_has_input_bar(self, page, ui_server):
        """Disabled input bar is inside the terminal (dark themed)."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        input_bar = page.locator(".ai-showcase__input")
        expect(input_bar).to_be_visible()
        terminal = page.locator(".ai-showcase__terminal")
        assert terminal.locator(".ai-showcase__input").count() == 1

    def test_showcase_carousel_auto_plays(self, page, ui_server):
        """Carousel starts automatically and shows messages."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        page.wait_for_timeout(3000)
        messages = page.locator("#showcase-messages .ai-msg")
        assert messages.count() >= 1, "Expected at least 1 message after 3s"

    def test_showcase_tab_click_switches_scenario(self, page, ui_server):
        """Clicking a tab switches the active scenario."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        page.wait_for_timeout(1000)
        tabs = page.locator(".ai-showcase__tab")
        tabs.nth(1).click()
        page.wait_for_timeout(500)
        expect(tabs.nth(1)).to_have_class(re.compile(r"ai-showcase__tab--active"))
        expect(tabs.nth(0)).not_to_have_class(css_class("ai-showcase__tab--active"))

    def test_showcase_cta_cards(self, page, ui_server):
        """The free account card sits above the two subscribe cards."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        assert page.locator(".ai-showcase__cta-card.ai-showcase__free").count() == 1
        assert page.locator(_PLAN_CARDS).count() == 2

    def test_showcase_cta_cloud_card(self, page, ui_server):
        """Celerp Connect card has correct content."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        cards = page.locator(_PLAN_CARDS)
        cloud_card = cards.first
        assert "Celerp Connect" in cloud_card.inner_text()
        assert "$29/mo" not in cloud_card.inner_text()
        assert "Start Here" in cloud_card.inner_text()
        assert "Cancel anytime" in cloud_card.inner_text()
        btn = cloud_card.locator(".btn")
        expect(btn).to_be_visible()
        assert btn.get_attribute("href").startswith("/commercial/checkout?intent=subscribe")

    def test_showcase_cta_ai_card(self, page, ui_server):
        """Connect + AI card has correct content and featured styling."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        cards = page.locator(_PLAN_CARDS)
        ai_card = cards.last
        assert "Celerp Connect + AI" in ai_card.inner_text()
        assert "$49/mo" not in ai_card.inner_text()
        assert "Recommended" in ai_card.inner_text()
        assert "Cancel anytime" in ai_card.inner_text()
        expect(ai_card).to_have_class(css_class("ai-showcase__cta-card--featured"))
        btn = ai_card.locator(".btn--accent")
        expect(btn).to_be_visible()

    def test_showcase_rechecks_entitlement_when_checkout_tab_returns(self, page, ui_server):
        """Returning from checkout reloads the stale showcase once entitlement is paid."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")

        page.route(
            "**/ai/quota-status",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"tier":"ai","remaining":200,"paid":true}',
            ),
        )
        page.route(
            f"{ui_server}/ai",
            lambda route: route.fulfill(
                status=200,
                content_type="text/html",
                body="<div id='paid-reload'>paid</div>",
            ),
        )

        # Arm the real click listener without leaving the test page, then model
        # the user returning focus from the checkout tab.
        page.eval_on_selector(
            ".ai-showcase__cta-card--featured a",
            "(a) => { a.href = '#'; a.target = '_self'; a.click(); }",
        )
        page.evaluate("window.dispatchEvent(new Event('focus'))")

        expect(page.locator("#paid-reload")).to_be_visible(timeout=5000)

    def test_showcase_feature_checkmarks(self, page, ui_server):
        """Feature items use CSS checkmark pseudo-elements. Without the relay's offer the
        question count lines are left out, so the four fixed features remain."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        features = page.locator(f"{_PLAN_CARDS} .ai-showcase__cta-feature")
        assert features.count() == 4, f"Expected 4 features, got {features.count()}"
        mark = features.first.evaluate("(el) => getComputedStyle(el, '::before').content")
        assert mark == '"\u2713"'

    def test_showcase_no_inline_styles_on_cta(self, page, ui_server):
        """CTA cards have no inline style attributes (all moved to CSS)."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        cards = page.locator(".ai-showcase__cta-card")
        for i in range(cards.count()):
            style = cards.nth(i).get_attribute("style")
            assert not style, f"CTA card {i} has inline style: {style}"

    def test_showcase_nav_active(self, page, ui_server):
        """AI nav item is highlighted in sidebar."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        active_link = page.locator(".nav-link--active")
        assert active_link.count() >= 1
        found = False
        for i in range(active_link.count()):
            if "AI Assistant" in active_link.nth(i).inner_text():
                found = True
                break
        assert found, "AI Assistant nav link not active"


def _long_thread(page: Page) -> None:
    """Fill the thread with more replies than the window holds."""
    page.evaluate("""() => { var m = document.getElementById('ai-messages');
        for (var i = 0; i < 14; i++) {
            var d = document.createElement('div');
            d.className = 'ai-msg ' + (i % 2 ? 'ai-msg--ai' : 'ai-msg--user');
            d.textContent = 'A reply that takes several lines to read. '.repeat(i % 2 ? 10 : 1);
            m.appendChild(d);
        } }""")


def _count_sends(page: Page):
    """Count the composer's sends, stopping each before it leaves the page."""
    page.evaluate("""() => { window.__aiSends = 0;
        document.addEventListener('submit', function (e) {
            if (e.target.id !== 'ai-chat-form') return;
            window.__aiSends += 1; e.preventDefault(); e.stopImmediatePropagation();
        }, true); }""")
    return lambda: page.evaluate("window.__aiSends")


# ── Chat view (with session token) ────────────────────────────────────────────

class TestChatView:
    """AI chat view for Cloud users (requires session token set)."""

    @pytest.fixture(autouse=True)
    def _set_session_token(self):
        """Temporarily set a fake session token + quota so the chat view renders.

        The /ai page gate asks the API's quota-status endpoint, which normally
        fetches from the cloud relay (unreachable in tests). The API server runs
        in-process, so patch get_quota_status at its call site to report an
        active cloud subscription.
        """
        from unittest.mock import AsyncMock, patch
        from celerp.gateway.state import set_session_token
        set_session_token("test-session-token-for-browser-tests")
        fake_status = {
            "allowed": True,
            "used": 0,
            "base_limit": 200,
            "topup_balance": 0,
            "remaining": 200,
            "limit": 200,
            "topup_credits": 0,
            "resets_at": None,
            "tier": "ai",
        }
        with patch("celerp.ai.quota.get_quota_status",
                   new=AsyncMock(return_value=fake_status)):
            yield
        set_session_token("")

    def test_chat_view_loads(self, page, ui_server):
        """Chat layout renders when session token is set."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        _assert_no_crash(page, "/ai (chat)")
        chat = page.locator(".ai-chat")
        expect(chat).to_be_visible()

    def test_chat_has_sidebar(self, page, ui_server):
        """Chat sidebar with conversation list is present."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        sidebar = page.locator(".ai-sidebar")
        expect(sidebar).to_be_visible()

    def test_chat_has_new_conversation_button(self, page, ui_server):
        """New conversation button exists in sidebar."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        btn = page.locator(".ai-sidebar__new")
        expect(btn).to_be_visible()
        assert "New" in btn.inner_text()
        assert btn.get_attribute("href") == "/ai"
        assert btn.get_attribute("hx-post") is None

    def test_chat_has_memory_button(self, page, ui_server):
        """Memory management button exists in sidebar."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        btn = page.locator(".ai-sidebar__memory-btn")
        expect(btn).to_be_visible()

    def test_chat_has_input_form(self, page, ui_server):
        """Chat input form with text field and send button."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        form = page.locator("#ai-chat-form")
        expect(form).to_be_visible()
        text_input = page.locator("#ai-query-input")
        expect(text_input).to_be_visible()
        assert text_input.get_attribute("placeholder") == "Ask anything about your business data\u2026"
        send_btn = form.locator(".ai-input__send")
        expect(send_btn).to_be_visible()
        assert form.get_attribute("hx-sync") == "this:drop"
        expect(form.locator(".ai-input__receipts")).to_be_disabled()

    def test_the_composer_counts_the_prompt_against_the_limit_and_keeps_a_longer_one(self, page, ui_server):
        """The counter under the box follows what is typed, counting characters (an emoji is
        one), and a prompt past the limit is marked, never cut short."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        count, field = page.locator("#ai-query-count"), page.locator("#ai-query-input")
        limit = int(count.get_attribute("data-limit"))
        field.fill("hello \U0001F44D")
        expect(count).to_have_text(f"7 / {limit}")
        expect(count).not_to_have_class(css_class("ai-input__count--over"))
        field.fill("x" * (limit + 1))
        expect(count).to_have_text(f"{limit + 1} / {limit}")
        expect(count).to_have_class(css_class("ai-input__count--over"))
        assert len(field.input_value()) == limit + 1

    def test_chat_has_file_input(self, page, ui_server):
        """Hidden file input for attachments exists."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        file_input = page.locator("#ai-file-input")
        assert file_input.count() == 1
        from celerp.ai.files import UPLOAD_ACCEPT

        assert file_input.get_attribute("accept") == UPLOAD_ACCEPT

    def test_chat_has_dropzone(self, page, ui_server):
        """Drop zone exists below the text input row."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        zone = page.locator("#ai-chat-dropzone")
        expect(zone).to_be_visible()
        assert "Drop files here" in zone.inner_text()
        assert zone.get_attribute("role") == "button"
        assert zone.get_attribute("tabindex") == "0"

    def test_chat_thread_scrolls_and_composer_stays_in_view(self, page, ui_server):
        """A long thread scrolls inside itself; the composer stays inside the window."""
        page.set_viewport_size({"width": 1280, "height": 720})
        page.goto(f"{ui_server}/ai", wait_until="load")
        page.evaluate("""() => { const m = document.getElementById('ai-messages');
            for (let i = 0; i < 60; i++) { const d = document.createElement('div');
              d.className = 'ai-msg ai-msg--ai'; d.textContent = 'line ' + i; m.appendChild(d); } }""")
        thread = page.locator("#ai-messages")
        assert thread.evaluate("e => e.scrollHeight > e.clientHeight")
        assert page.locator("#ai-chat-form").bounding_box()["y"] + \
            page.locator("#ai-chat-form").bounding_box()["height"] <= 720

    def test_chat_query_shift_enter_is_newline_and_grows(self, page, ui_server):
        """Shift+Enter adds a line to the query without sending; a long query grows the box."""
        page.goto(f"{ui_server}/ai", wait_until="load")
        sent = []
        page.on("request", lambda r: sent.append(r.url) if r.method == "POST" and "/ai/chat" in r.url else None)
        box = page.locator("#ai-query-input")
        box.click()
        before = box.bounding_box()["height"]
        box.type("first")
        # One line fits without a scrollbar: the grown height counts the border too.
        assert box.evaluate("e => e.scrollHeight <= e.clientHeight")
        box.press("Shift+Enter")
        box.type("second")
        assert box.input_value() == "first\nsecond"
        assert box.bounding_box()["height"] > before
        page.wait_for_timeout(300)
        assert sent == []

    def test_chat_composer_wraps_on_mobile(self, page, ui_server):
        page.set_viewport_size({"width": 390, "height": 844})
        # Measure after the stylesheet has loaded: at DOMContentLoaded the narrow-screen
        # rules may not apply yet, and the buttons sit on the field's row.
        page.goto(f"{ui_server}/ai", wait_until="load")
        field, send, receipts = settled_boxes(page, "#ai-query-input", ".ai-input__send", ".ai-input__receipts")
        assert send["y"] > field["y"]
        assert abs(send["y"] - receipts["y"]) <= 2

    @pytest.mark.parametrize("width,height", [(1366, 900), (390, 844)])
    def test_only_the_thread_scrolls_and_the_composer_stays_in_view(self, page, ui_server, width, height):
        page.set_viewport_size({"width": width, "height": height})
        page.goto(f"{ui_server}/ai", wait_until="load")
        _long_thread(page)
        box = page.evaluate("""() => {
            var m = document.getElementById('ai-messages');
            return {page: document.scrollingElement.scrollHeight, window: innerHeight,
                    composer: document.getElementById('ai-chat-form').getBoundingClientRect().bottom,
                    thread: m.scrollHeight, shown: m.clientHeight};
        }""")
        assert box["page"] <= box["window"], f"the page scrolls, not only the thread: {box}"
        assert box["composer"] <= box["window"], f"the composer runs past the window: {box}"
        assert box["thread"] > box["shown"], f"the long thread does not scroll in its own box: {box}"

    def test_enter_sends_and_shift_enter_starts_a_new_line(self, page, ui_server):
        page.goto(f"{ui_server}/ai", wait_until="load")
        sent = _count_sends(page)
        field = page.locator("#ai-query-input")
        field.click()
        field.type("first line")
        field.press("Shift+Enter")
        field.type("second line")
        assert field.input_value() == "first line\nsecond line"
        assert sent() == 0
        field.press("Enter")
        assert sent() == 1
        field.press("Control+Enter")
        field.press("Meta+Enter")
        assert sent() == 3

    def test_enter_while_typing_in_an_input_method_does_not_send(self, page, ui_server):
        page.goto(f"{ui_server}/ai", wait_until="load")
        sent = _count_sends(page)
        page.locator("#ai-query-input").fill("สวัสดี")
        page.evaluate("""() => document.getElementById('ai-query-input').dispatchEvent(
            new KeyboardEvent('keydown', {key: 'Enter', isComposing: true, bubbles: true, cancelable: true}))""")
        assert sent() == 0

    def test_a_long_prompt_grows_the_field_instead_of_clipping(self, page, ui_server):
        page.goto(f"{ui_server}/ai", wait_until="load")
        field = page.locator("#ai-query-input")
        one_line = field.bounding_box()["height"]
        field.fill("A long prompt that keeps going " * 12)
        grown = page.evaluate("""() => { var f = document.getElementById('ai-query-input');
            return {height: f.getBoundingClientRect().height, wide: f.scrollWidth, shown: f.clientWidth}; }""")
        assert grown["height"] > one_line * 1.5, f"the field stays one line high: {one_line} -> {grown}"
        assert grown["wide"] <= grown["shown"], f"the prompt runs off the side of the field: {grown}"
        field.fill("A line\n" * 60)
        tall = page.evaluate("""() => { var f = document.getElementById('ai-query-input');
            return {height: f.getBoundingClientRect().height, window: innerHeight,
                    scrolls: f.scrollHeight > f.clientHeight}; }""")
        assert tall["height"] < tall["window"] / 2 and tall["scrolls"], f"a very long prompt is not capped: {tall}"

    def test_chat_no_paperclip_button(self, page, ui_server):
        """Old paperclip attach button is removed; drop zone replaces it."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        # The old .ai-input__attach button should not exist
        assert page.locator(".ai-input__attach").count() == 0

    def test_chat_has_quota_display(self, page, ui_server):
        """Quota badge area exists in chat header."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        header = page.locator(".ai-chat__header")
        expect(header).to_be_visible()
        quota = page.locator("#ai-quota-display")
        assert quota.count() == 1

    def test_chat_messages_area(self, page, ui_server):
        """Messages container exists and contains empty state initially."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        messages = page.locator("#ai-messages")
        expect(messages).to_be_visible()

    def test_chat_empty_state_visible(self, page, ui_server):
        """Empty state with example query cards is shown before first message."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        empty_state = page.locator("#ai-empty-state")
        expect(empty_state).to_be_visible()
        expect(empty_state.locator(".ai-empty-state__heading")).to_have_text("How can I help?")
        cards = empty_state.locator(".ai-empty-state__card")
        assert cards.count() == 4

    def test_chat_empty_state_card_titles(self, page, ui_server):
        """Example query cards have correct titles."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        cards = page.locator(".ai-empty-state__card")
        titles = [cards.nth(i).locator(".ai-empty-state__card-title").inner_text() for i in range(4)]
        assert "Process receipts" in titles
        assert "Restock analysis" in titles
        assert "Audit discrepancies" in titles
        assert "Business summary" in titles

    def test_chat_empty_state_card_click_fills_input(self, page, ui_server):
        """Clicking an example card fills the query input."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        card = page.locator(".ai-empty-state__card").first
        card.click()
        page.wait_for_timeout(100)
        val = page.locator("#ai-query-input").input_value()
        assert len(val) > 0, "Expected query input to be filled after card click"

    def test_chat_memory_drawer_toggle(self, page, ui_server):
        """Memory drawer toggles open/closed on button click."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        drawer = page.locator("#ai-memory-drawer")
        expect(drawer).not_to_have_class(css_class("ai-memory-drawer--open"))
        page.locator(".ai-sidebar__memory-btn").click()
        page.wait_for_timeout(300)
        expect(drawer).to_have_class(css_class("ai-memory-drawer--open"))
        page.locator(".ai-sidebar__memory-btn").click()
        page.wait_for_timeout(300)
        expect(drawer).not_to_have_class(css_class("ai-memory-drawer--open"))

    def test_chat_conversations_list_loads(self, page, ui_server):
        """Conversation list HTMX endpoint loads."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        history = page.locator("#ai-history")
        expect(history).to_have_text(_LOADED, timeout=_FRAGMENT_MS)
        text = history.inner_text()
        assert len(text) > 0

    def test_chat_no_showcase_elements(self, page, ui_server):
        """Chat view does not render showcase elements."""
        page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        assert page.locator(".ai-showcase").count() == 0
        assert page.locator(".ai-showcase__terminal").count() == 0
        assert page.locator(".ai-showcase__cta-card").count() == 0


# ── Settings page ─────────────────────────────────────────────────────────────

class TestSettingsPage:
    """AI settings page at /ai/settings."""

    def test_settings_loads(self, page, ui_server):
        """Settings page loads without crash."""
        resp = page.goto(f"{ui_server}/ai/settings", wait_until="domcontentloaded")
        assert resp.status != 500
        _assert_no_crash(page, "/ai/settings")

    def test_settings_title(self, page, ui_server):
        """Page title is AI Settings."""
        page.goto(f"{ui_server}/ai/settings", wait_until="domcontentloaded")
        assert "AI Settings" in page.title()

    def test_settings_nav_active(self, page, ui_server):
        """AI nav item is active on settings page."""
        page.goto(f"{ui_server}/ai/settings", wait_until="domcontentloaded")
        active_link = page.locator(".nav-link--active")
        found = False
        for i in range(active_link.count()):
            if "AI" in active_link.nth(i).inner_text():
                found = True
                break
        assert found, "AI nav link not active on settings page"

    def test_settings_content_loads(self, page, ui_server):
        """HTMX settings content fragment loads."""
        page.goto(f"{ui_server}/ai/settings", wait_until="domcontentloaded")
        content = page.locator("#ai-settings-content")
        expect(content).to_have_text(_LOADED, timeout=_FRAGMENT_MS)
        # Should have loaded content (not empty)
        assert len(content.inner_text()) > 0

    def test_settings_local_install_message(self, page, ui_server):
        """Without session token, shows local install message."""
        # No session token set → local install
        page.goto(f"{ui_server}/ai/settings", wait_until="domcontentloaded")
        expect(page.locator("#ai-settings-content")).to_have_text(_LOADED, timeout=_FRAGMENT_MS)
        body = page.locator("body").inner_text()
        assert "local install" in body.lower() or "AI Settings" in body

    def test_settings_redirects_unauthenticated(self, unauthed_page, ui_server):
        """Unauthenticated /ai/settings redirects to login."""
        unauthed_page.goto(f"{ui_server}/ai/settings", wait_until="domcontentloaded")
        assert "/login" in unauthed_page.url

    @pytest.fixture(autouse=False)
    def _set_session_token(self):
        from celerp.gateway.state import set_session_token
        set_session_token("test-session-token-for-browser-tests")
        yield
        set_session_token("")

    def test_settings_with_session_has_quota_section(self, page, ui_server, _set_session_token):
        """With session token, quota section is rendered."""
        page.goto(f"{ui_server}/ai/settings", wait_until="domcontentloaded")
        content = page.locator("#ai-settings-content")
        expect(content).to_have_text(_LOADED, timeout=_FRAGMENT_MS)
        text = content.inner_text()
        # Should have quota-related content or error message
        assert len(text) > 10


# ── Auth wall ─────────────────────────────────────────────────────────────────

class TestAuthWall:
    """Unauthenticated users are redirected to login."""

    def test_ai_redirects_to_login(self, unauthed_page, ui_server):
        """Unauthenticated /ai request redirects to /login."""
        unauthed_page.goto(f"{ui_server}/ai", wait_until="domcontentloaded")
        assert "/login" in unauthed_page.url
