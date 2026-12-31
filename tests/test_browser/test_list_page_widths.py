# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser tests: a list page keeps its parts in line, and its tables in reach, on a narrow window."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from .conftest import css_class
from .test_mobile_reflow import seed_main_pages

pytestmark = pytest.mark.browser

_CARDS = """() => { const rows = {}, over = [];
    for (const c of document.querySelectorAll('.status-cards .status-card')) {
        const box = c.getBoundingClientRect(), top = Math.round(box.top);
        (rows[top] = rows[top] || []).push(Math.round(box.height));
        const text = document.createRange(); text.selectNodeContents(c.querySelector('.status-card-label'));
        if (text.getBoundingClientRect().right > box.right) over.push(c.textContent);
    }
    return {rows: Object.values(rows), over}; }"""


@pytest.mark.parametrize("width,rows", [(1440, [7]), (1100, [4, 3]), (950, [4, 3]), (600, [4, 3])])
def test_status_cards_fall_into_even_rows(page, ui_server, fresh_company, width, rows):
    page.context.add_cookies([{"name": "celerp_lang", "value": "de", "url": ui_server}])
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{ui_server}/docs?type=purchase_order", wait_until="load")
    seen = page.evaluate(_CARDS)
    assert [len(r) for r in seen["rows"]] == rows, seen
    assert all(len(set(r)) == 1 for r in seen["rows"]), seen
    assert not seen["over"], seen


def test_the_filter_box_lines_up_with_the_page(page, ui_server, fresh_company):
    page.set_viewport_size({"width": 600, "height": 900})
    page.goto(f"{ui_server}/docs?type=invoice", wait_until="load")
    edges = page.evaluate("""() => ['.status-cards', '.list-filters'].map(s => {
        const r = document.querySelector(s).getBoundingClientRect(); return [Math.round(r.left), Math.round(r.right)]; })""")
    assert edges[0] == edges[1], edges


def test_a_wide_document_table_scrolls_in_its_own_box(page, ui_server, fresh_company):
    ids = seed_main_pages(fresh_company)
    assert fresh_company.post(f"/docs/{ids['doc']}/finalize").status_code == 200
    page.set_viewport_size({"width": 950, "height": 900})
    for url, table in (("/docs?type=invoice", "#doc-table table.data-table"), (f"/docs/{ids['doc']}", "table.doc-lines")):
        page.goto(ui_server + url, wait_until="load")
        box = page.locator(table).locator("xpath=..")
        expect(box).to_have_class(css_class("scroll-more-right"))
        assert box.evaluate("b => b.getBoundingClientRect().right <= innerWidth")
        box.evaluate("b => b.scrollLeft = b.scrollWidth")
        expect(box).not_to_have_class(css_class("scroll-more-right"))


def test_the_menu_opens_on_the_first_click_and_closes_on_the_page(page, ui_server, fresh_company):
    page.set_viewport_size({"width": 600, "height": 900})
    page.goto(f"{ui_server}/docs?type=invoice", wait_until="load")
    page.locator(".sidebar-toggle").click()
    expect(page.locator(".sidebar .nav-link--active")).to_be_in_viewport()
    page.mouse.click(500, 850)
    expect(page.locator(".sidebar .nav-link--active")).not_to_be_in_viewport()
