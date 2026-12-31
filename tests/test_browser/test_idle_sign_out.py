# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The idle sign-out ends the session of every tab, so it waits until no tab is being used."""
from __future__ import annotations

import time

import pytest

from .conftest import htmx_idle

pytestmark = pytest.mark.browser

IDLE_SECONDS = 4


def test_work_in_one_tab_keeps_an_untouched_tab_signed_in(page, browser_context, ui_server, monkeypatch):
    monkeypatch.setattr("celerp.config.effective_idle_logout_minutes", lambda: IDLE_SECONDS / 60)
    sign_outs: list[str] = []

    def signed_out(route):
        # The suite shares one session, so the sign-out is recorded and not carried out.
        sign_outs.append(route.request.url)
        route.fulfill(body="signed out")

    browser_context.route("**/logout?*", signed_out)
    other = browser_context.new_page()
    try:
        other.goto(f"{ui_server}/settings/general", wait_until="domcontentloaded")
        page.goto(f"{ui_server}/settings/general", wait_until="domcontentloaded")
        until = time.monotonic() + IDLE_SECONDS * 2
        x = 100
        while time.monotonic() < until:
            x += 1
            page.mouse.move(x, 200)
            page.wait_for_timeout(250)
        assert sign_outs == [], "an untouched tab signed out the person working in another"
        page.wait_for_url("**/logout?reason=idle*", timeout=IDLE_SECONDS * 3000)
    finally:
        other.close()
        browser_context.unroute("**/logout?*", signed_out)


@pytest.fixture
def waiting_page(page, ui_server, monkeypatch):
    monkeypatch.setattr("celerp.config.effective_idle_logout_minutes", lambda: IDLE_SECONDS / 60)
    page.route("**/logout?*", lambda route: route.fulfill(body="signed out"))
    page.goto(f"{ui_server}/settings/system-recovery", wait_until="load")
    htmx_idle(page)
    page.evaluate("celerpKeepPage('waiting')")
    return page


def test_an_answered_recovery_allows_another_tab_to_time_out(waiting_page, browser_context, ui_server):
    waiting_page.evaluate("celerpKeepPage('answered')")
    other = browser_context.new_page()
    try:
        other.route("**/logout?*", lambda route: route.fulfill(body="signed out"))
        other.goto(f"{ui_server}/settings/general", wait_until="domcontentloaded")
        other.wait_for_url("**/logout?reason=idle*", timeout=IDLE_SECONDS * 2000)
        assert waiting_page.url == f"{ui_server}/settings/system-recovery"
        assert waiting_page.evaluate("celerpPageKept()")
    finally:
        other.close()


def test_activity_on_an_answered_recovery_is_not_shared(waiting_page):
    # Move past the interval between updates even if the answer came straight away.
    waiting_page.evaluate("""ms => {
        celerpKeepPage('answered');
        localStorage.removeItem('celerp:last-activity');
        const now = Date.now;
        Date.now = () => now() + ms;
    }""", IDLE_SECONDS * 1000)
    waiting_page.mouse.move(100, 200)
    assert waiting_page.evaluate("localStorage.getItem('celerp:last-activity')") is None


def test_a_waiting_recovery_still_shares_activity_on_the_idle_check(waiting_page):
    last = waiting_page.evaluate("Number(localStorage.getItem('celerp:last-activity'))")
    assert last > 0
    waiting_page.wait_for_function("last => Number(localStorage.getItem('celerp:last-activity')) > last",
                                   arg=last, timeout=IDLE_SECONDS * 2000)
    assert waiting_page.evaluate("celerpPageKept()")
