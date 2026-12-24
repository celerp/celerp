# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (SAL-024): opening a document's contact field puts the cursor in its search box;
moving between the Items, Terms and notes and GL impact tabs leaves the tab row where it is; and
the GL impact table fits its card at a 1470px wide window, nothing cut off on the right."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from .conftest import open_tab
from .test_doc_header import _doc

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("kind", ["docs", "lists"])
def test_opening_the_contact_field_puts_the_cursor_in_its_search(page, ui_server, api, kind):
    if kind == "docs":
        rec = _doc(api, "invoice", "draft")
    else:
        rec = api.post("/lists", json={"list_type": "quotation", "line_items": []}).json()["id"]
    page.goto(f"{ui_server}/{kind}/{rec}", wait_until="load")
    page.locator(".doc-card-party [hx-get*='field/contact_id/edit']").first.click()
    inp = page.locator(".doc-card-party .combobox-wrap .combobox-input").first
    expect(inp).to_be_visible(timeout=5000)
    expect(inp).to_be_focused(timeout=5000)


def test_switching_tabs_leaves_the_tab_row_in_place(page, ui_server, api):
    doc_id = _doc(api, "invoice", "issued")
    page.set_viewport_size({"width": 1470, "height": 900})
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    page.evaluate("localStorage.removeItem('celerp_detail_view'); sessionStorage.clear()")
    page.reload(wait_until="load")
    page.wait_for_function("() => !document.querySelector('.detail-pane [hx-trigger=load]')", timeout=10000)
    # The tab row near the top of the window, as a reader who scrolled down to the sections has it.
    page.evaluate("() => { const r = document.querySelector('.detail-tabs').getBoundingClientRect();"
                  " scrollBy(0, r.top - 80); }")

    def row() -> float:
        return page.evaluate("() => document.querySelector('.detail-tabs').getBoundingClientRect().top")

    start = row()
    for key in ("terms", "gl", "items", "gl", "terms"):
        open_tab(page, key)
        page.wait_for_timeout(200)
        assert abs(row() - start) <= 1, (key, start, row())


def test_the_gl_impact_table_is_not_cut_off_at_1470(page, ui_server, api):
    doc_id = _doc(api, "invoice", "issued")
    page.set_viewport_size({"width": 1470, "height": 900})
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    open_tab(page, "gl")
    page.locator("#dv-pane-gl table").wait_for(timeout=10000)
    fit = page.evaluate("""() => { const card = document.querySelector('#dv-pane-gl .doc-section');
        const wrap = card.querySelector('.table-scroll-wrap'), table = wrap.querySelector('table');
        return {wrap: [wrap.scrollWidth, wrap.clientWidth], table: table.getBoundingClientRect().right,
                card: card.getBoundingClientRect().right}; }""")
    assert fit["wrap"][0] <= fit["wrap"][1], fit
    assert fit["table"] <= fit["card"] + 0.5, fit
