# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The page frame reads the same on every page: sizes, titles, breadcrumbs, footer and tooltips."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.browser

LIST_PAGES = ("/inventory", "/docs?type=invoice", "/lists?type=quotation", "/contacts/customers", "/accounting",
              "/reports", "/payments")
INNER_PAGES = ("/finance/company-details", "/settings/general", "/settings/accounting?tab=chart", "/settings/sales",
               "/settings/labels", "/modules", "/ai/settings", "/reports/trial-balance", "/reports/ar-aging")


@pytest.fixture(scope="module")
def stocked_item(api):
    """One item, so the inventory list has rows with editable cells."""
    r = api.post("/items", json={"sku": "GAP-SHELL-1", "name": "Shelf bracket", "quantity": 4, "sell_by": "piece"})
    assert r.status_code in (200, 201, 409), r.text


def _open(page, ui_server, path):
    page.goto(f"{ui_server}{path}", wait_until="load")


@pytest.mark.parametrize("width", [1280, 1470])
def test_the_side_menu_and_top_bar_keep_their_planned_size_and_the_logo_fits(page, ui_server, width):
    page.set_viewport_size({"width": width, "height": 800})
    _open(page, ui_server, "/dashboard")
    got = page.evaluate("""() => {
      const box = s => document.querySelector(s).getBoundingClientRect();
      const bar = box('.topbar'), menu = box('#sidebar'), wrap = box('.sidebar-logo-wrap'), logo = box('.sidebar-logo');
      return {menu: menu.width, bar: bar.height, wrap: wrap.height,
              inside: logo.left >= wrap.left && logo.right <= wrap.right && logo.top >= wrap.top && logo.bottom <= wrap.bottom,
              over: document.documentElement.scrollWidth - document.documentElement.clientWidth};
    }""")
    assert got == {"menu": 240, "bar": 56, "wrap": 56, "inside": True, "over": 0}


def test_every_menu_entry_opens_a_page_with_its_own_name_as_the_only_title(page, ui_server):
    _open(page, ui_server, "/dashboard")
    entries = page.evaluate("""() => [...document.querySelectorAll('#sidebar .nav-link')]
      .map(a => [a.textContent.trim(), a.getAttribute('href')])""")
    assert len(entries) > 20
    wrong = []
    for name, href in entries:
        _open(page, ui_server, href)
        titles = page.evaluate("() => [...document.querySelectorAll('h1')].map(e => e.textContent.trim())")
        if titles != [name]:
            wrong.append((name, href, titles))
    assert wrong == []


def test_every_page_shows_one_breadcrumb(page, ui_server):
    # GEN-093: list pages show Dashboard > the page, as inner pages show their own trail.
    got = {}
    for path in (*LIST_PAGES, *INNER_PAGES):
        _open(page, ui_server, path)
        got[path] = page.locator(".breadcrumbs").count()
    assert got == {p: 1 for p in (*LIST_PAGES, *INNER_PAGES)}


def test_the_footer_is_the_same_line_on_every_page(page, ui_server):
    seen = set()
    for path in ("/dashboard", "/inventory", "/reports", "/settings/general"):
        _open(page, ui_server, path)
        page.wait_for_timeout(300)
        seen.add(page.locator(".brand-footer").inner_html())
    assert len(seen) == 1 and "GitHub" not in seen.pop()


def test_the_connection_dot_and_the_bell_explain_themselves_to_mouse_and_keyboard(page, ui_server):
    _open(page, ui_server, "/dashboard")
    bubble = page.locator("#info-tip-bubble.info-tip-bubble--open")
    dot = page.locator("#relay-dot-wrap a")
    dot.wait_for()
    dot.hover()
    bubble.wait_for(state="visible")
    assert bubble.inner_text().strip()
    page.keyboard.press("Escape")
    bubble.wait_for(state="hidden")
    page.mouse.move(0, 0)
    page.locator(".notif-bell-btn").focus()
    bubble.wait_for(state="visible")
    assert page.locator(".notif-bell-btn").get_attribute("aria-describedby") == "info-tip-bubble"
    # Clicking into a search box opens no bubble over what the user types; tabbing to it does.
    page.keyboard.press("Escape")
    _open(page, ui_server, "/docs")
    page.locator("#search-input").click()
    page.mouse.move(0, 0)
    page.keyboard.type("a")
    page.wait_for_timeout(300)
    assert bubble.count() == 0
    _open(page, ui_server, "/dashboard")
    # A tooltip never swallows the click of the control it explains.
    page.locator(".notif-bell-btn").click()
    page.locator("#notif-panel").wait_for(state="visible")


@pytest.mark.parametrize("path", ["/inventory", "/docs", "/docs?type=purchase_order", "/lists?type=quotation", "/manufacturing",
                                  "/manufacturing/production", "/settings/accounting?tab=chart", "/settings/labels"])
def test_help_text_is_never_a_native_tooltip(page, ui_server, stocked_item, path):
    _open(page, ui_server, path)
    left = page.evaluate("""() => [...document.querySelectorAll('#main-content [title], .topbar [title]')]
      .filter(e => e.title).map(e => e.tagName + ' ' + e.title)""")
    assert left == []
