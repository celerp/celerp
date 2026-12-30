# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (INV-037): the Columns menu of a list closes on Escape the way More filters does,
handing focus back to its button, and a long Columns menu scrolls inside the window instead of
running past its bottom edge."""
from __future__ import annotations

import uuid

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser


@pytest.fixture
def lists(api):
    api.post("/items", json={"sku": f"CM-{uuid.uuid4().hex[:8]}", "name": "Menu Item",
                             "quantity": 1, "sell_by": "piece"}).raise_for_status()
    api.post("/crm/contacts", json={"name": f"Menu Contact {uuid.uuid4().hex[:6]}", "type": "customer"}).raise_for_status()


def _open_columns(page):
    page.locator("#col-mgr-btn").click()
    menu = page.locator("#col-mgr-menu")
    expect(menu).to_be_visible()
    return menu


@pytest.mark.parametrize("path", ["/inventory", "/contacts/customers"])
def test_escape_closes_the_columns_menu(page, ui_server, lists, path):
    page.goto(f"{ui_server}{path}", wait_until="load")
    menu = _open_columns(page)
    page.keyboard.press("Escape")
    expect(menu).to_be_hidden()
    assert page.evaluate("document.activeElement.id") == "col-mgr-btn"

    # Escape with a column's box focused inside the menu closes it too.
    menu = _open_columns(page)
    menu.locator("input[type=checkbox]").first.focus()
    page.keyboard.press("Escape")
    expect(menu).to_be_hidden()


def test_escape_still_closes_more_filters(page, ui_server, lists):
    page.goto(f"{ui_server}/inventory", wait_until="load")
    more = page.locator(".filter-more")
    more.locator(":scope > summary").click()
    expect(more.locator(":scope > .doc-more-menu")).to_be_visible()
    page.keyboard.press("Escape")
    expect(more.locator(":scope > .doc-more-menu")).to_be_hidden()


def test_a_long_columns_menu_scrolls_inside_the_window(page, ui_server, lists):
    page.set_viewport_size({"width": 1470, "height": 802})
    page.goto(f"{ui_server}/inventory", wait_until="load")
    menu = _open_columns(page)
    fit = menu.evaluate("m => ({bottom: m.getBoundingClientRect().bottom, view: document.documentElement.clientHeight,"
                        " scroll: m.scrollHeight, client: m.clientHeight, overflow: getComputedStyle(m).overflowY})")
    assert fit["bottom"] <= fit["view"], fit
    assert fit["scroll"] > fit["client"] and fit["overflow"] in ("auto", "scroll"), fit
    # The last option scrolls into view inside the menu, and the page itself does not grow for it.
    last = menu.locator("label[data-col]").last
    last.scroll_into_view_if_needed()
    expect(last).to_be_in_viewport()
    assert menu.evaluate("m => m.getBoundingClientRect().bottom") <= fit["view"]
