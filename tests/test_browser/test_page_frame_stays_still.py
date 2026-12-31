# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser tests: the top bar and side menu hold still while a page loads and between pages."""
from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from .conftest import wait_for_topbar

pytestmark = pytest.mark.browser

_FRAME = """() => ['.topbar-help__btn', '.notif-bell-btn', '#main-content'].map(s => {
    const r = document.querySelector(s).getBoundingClientRect();
    return [s, Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]; })"""


@pytest.fixture(autouse=True)
def _desktop(page: Page, fresh_company):
    page.set_viewport_size({"width": 1440, "height": 700})


def test_a_load_warning_lies_over_the_page(page: Page):
    held = []
    page.route("**/health/system", lambda route: held.append(route))
    page.goto("/dashboard")
    wait_for_topbar(page)
    before = page.evaluate(_FRAME)
    assert held
    held[0].fulfill(json={"overall": "warning", "cpu": {"status": "warning", "message": "Busy."}})
    banner = page.locator("#sys-health-banner")
    expect(banner).to_be_visible()
    assert page.evaluate(_FRAME) == before
    banner.get_by_role("button").click()
    expect(banner).to_be_hidden()


def test_help_holds_its_place_before_it_loads(page: Page):
    held = []
    page.route("**/help/for-page*", lambda route: held.append(route))
    page.goto("/dashboard")
    page.wait_for_selector("#topbar-company-switcher", state="detached")
    before = page.evaluate(_FRAME)
    assert held
    held[0].continue_()
    wait_for_topbar(page)
    assert page.evaluate(_FRAME) == before


def test_the_bell_count_holds_until_the_inbox_answers(page: Page):
    inbox = "**/notifications?unread_only=true"
    page.route(inbox, lambda route: route.fulfill(json={"items": [], "unread_count": 3}))
    page.goto("/dashboard")
    badge = page.locator("#notif-badge")
    expect(badge).to_have_text("3")
    held = []
    page.unroute(inbox)
    page.route(inbox, lambda route: held.append(route))
    page.goto("/contacts/customers")
    page.evaluate("window.celerpSetUpdateBell(true)")
    expect(badge).to_be_visible()
    assert badge.inner_text() == "3"
    held[0].fulfill(json={"items": [], "unread_count": 3})
    expect(badge).to_have_text("4")


def test_the_side_menu_keeps_its_scroll_position(page: Page):
    page.goto("/dashboard")
    page.evaluate("document.querySelector('.sidebar').scrollTop = 200")
    page.locator(".sidebar a.nav-link[href='/inventory']").click()
    page.wait_for_url("**/inventory**")
    assert page.evaluate("document.querySelector('.sidebar').scrollTop") == 200
