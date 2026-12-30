# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (GEN-069): on a tall, wide window a list page fills it and only the table rows
scroll, under a header that stays at the top of their box; a short or narrow window keeps the
page scroll. While rows are selected the footer says "N selected" with their own totals."""
from __future__ import annotations

import re
import uuid

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser


@pytest.fixture(scope="module")
def many_items(api):
    tag = uuid.uuid4().hex[:5]
    for i in range(30):
        api.post("/items", json={"sku": f"FILL-{tag}-{i:02d}", "name": f"Fill {i}", "quantity": 2,
                                 "sell_by": "piece"})
    return tag


def _open(page, ui_server, url, width=1440, height=900):
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{ui_server}{url}", wait_until="load")
    page.wait_for_timeout(300)


def test_only_the_rows_scroll_and_the_header_stays(page, ui_server, many_items):
    _open(page, ui_server, "/inventory?per_page=50")
    wrap = page.locator("#inventory-content .table-scroll-wrap")
    expect(wrap).to_have_class(re.compile(r"\brows-scroll\b"), timeout=5000)
    # The page fills the window: it does not scroll, the footer is on screen.
    assert page.evaluate("document.documentElement.scrollHeight <= innerHeight + 1")
    footer = page.locator("#inventory-content .list-footer").bounding_box()
    assert footer and footer["y"] + footer["height"] <= 900
    # The rows scroll in their box and the header stays at its top.
    top = wrap.bounding_box()["y"]
    wrap.evaluate("w => { w.scrollTop = 400; }")
    page.wait_for_timeout(150)
    th = page.locator("#data-table thead th[data-key]").first.bounding_box()
    assert abs(th["y"] - top) <= 2, (th, top)
    assert not page.evaluate("document.querySelector('#data-table').classList.contains('hdr-pinned')")


@pytest.mark.parametrize("width, height", [(390, 900), (1440, 700)])
def test_a_small_window_keeps_the_page_scroll(page, ui_server, many_items, width, height):
    _open(page, ui_server, "/inventory?per_page=50", width, height)
    expect(page.locator("#inventory-content .table-scroll-wrap")).not_to_have_class(re.compile(r"\brows-scroll\b"))
    assert page.evaluate("document.documentElement.scrollHeight > innerHeight")


def test_selected_items_show_their_own_totals(page, ui_server, many_items):
    _open(page, ui_server, f"/inventory?q=FILL-{many_items}")
    totals = page.locator("#inventory-content .list-footer-totals")
    selected = page.locator("#inventory-content .list-footer-selected")
    expect(totals).to_be_visible()
    expect(selected).to_be_hidden()
    boxes = page.locator("#data-table tbody .row-select")
    boxes.nth(0).check()
    boxes.nth(1).check()
    expect(selected).to_be_visible()
    expect(selected).to_contain_text("2 selected")
    expect(selected).to_contain_text("Quantity (piece): 4")
    expect(totals).to_be_hidden()
    boxes.nth(0).uncheck()
    boxes.nth(1).uncheck()
    expect(selected).to_be_hidden()
    expect(totals).to_be_visible()


def test_selected_documents_show_their_own_totals(page, ui_server, api):
    tag = uuid.uuid4().hex[:5]
    for price in (100.0, 50.0):
        r = api.post("/docs", json={"doc_type": "invoice", "ref": f"SEL-{tag}", "line_items": [
            {"name": f"Sel {tag}", "sku": f"SEL-{tag}", "quantity": 1, "unit_price": price, "line_total": price}]})
        assert r.status_code in (200, 201), r.text
        assert api.post(f"/docs/{r.json()['id']}/finalize", json={}).status_code in (200, 201)
    _open(page, ui_server, f"/docs?type=invoice&q=SEL-{tag}")
    boxes = page.locator("#doc-table .doc-row-select")
    expect(boxes).to_have_count(2)
    boxes.nth(0).check()
    boxes.nth(1).check()
    selected = page.locator("#doc-content .list-footer-selected")
    expect(selected).to_contain_text("2 selected")
    expect(selected).to_contain_text("Total: 150.00")
    expect(page.locator("#docs-summary")).to_be_hidden()


def test_document_list_rows_scroll_too(page, ui_server, api):
    tag = uuid.uuid4().hex[:5]
    for i in range(30):
        api.post("/docs", json={"doc_type": "invoice", "ref": f"FILLDOC-{tag}", "line_items": [
            {"name": f"Fill {i}", "quantity": 1, "unit_price": 10.0, "line_total": 10.0}]})
    _open(page, ui_server, f"/docs?type=invoice&view=drafts&per_page=50&q=FILLDOC-{tag}")
    wrap = page.locator("#doc-content .table-scroll-wrap")
    expect(wrap).to_have_class(re.compile(r"\brows-scroll\b"), timeout=5000)
    assert page.evaluate("document.documentElement.scrollHeight <= innerHeight + 1")
    top = wrap.bounding_box()["y"]
    wrap.evaluate("w => { w.scrollTop = 300; }")
    page.wait_for_timeout(150)
    th = page.locator("#doc-table thead th").nth(1).bounding_box()
    assert abs(th["y"] - top) <= 2, (th, top)


@pytest.fixture(scope="module")
def many_contacts(api):
    tag = uuid.uuid4().hex[:5]
    for i in range(30):
        r = api.post("/crm/contacts", json={"name": f"FillContact {tag} {i:02d}", "contact_type": "customer"})
        assert r.status_code in (200, 201), r.text
    return tag


def test_contacts_list_fills_the_window_and_only_rows_scroll(page, ui_server, many_contacts):
    _open(page, ui_server, f"/contacts/customers?per_page=50&q=FillContact+{many_contacts}")
    wrap = page.locator("#contacts-content .table-scroll-wrap")
    expect(wrap).to_have_class(re.compile(r"\brows-scroll\b"), timeout=5000)
    assert page.evaluate("document.documentElement.scrollHeight <= innerHeight + 1")
    footer = page.locator("#contacts-content .list-footer").bounding_box()
    assert footer and footer["y"] + footer["height"] <= 900
    top = wrap.bounding_box()["y"]
    wrap.evaluate("w => { w.scrollTop = 400; }")
    page.wait_for_timeout(150)
    th = page.locator("#data-table thead th[data-key]").first.bounding_box()
    assert abs(th["y"] - top) <= 2, (th, top)
    assert not page.evaluate("document.querySelector('#data-table').classList.contains('hdr-pinned')")


def test_contacts_footer_counts_matches_then_the_selection(page, ui_server, many_contacts):
    _open(page, ui_server, f"/contacts/customers?q=FillContact+{many_contacts}")
    totals = page.locator("#contacts-content .list-footer-totals")
    selected = page.locator("#contacts-content .list-footer-selected")
    expect(totals).to_contain_text("Customers: 30")
    expect(selected).to_be_hidden()
    # Rows per page, the range and the pager sit in the footer too.
    footer = page.locator("#contacts-content .list-footer")
    expect(footer.locator("select")).to_be_visible()
    expect(footer).to_contain_text("1-30 of 30")
    boxes = page.locator("#data-table tbody .row-select")
    boxes.nth(0).check()
    boxes.nth(1).check()
    expect(selected).to_have_text("2 selected")
    expect(totals).to_be_hidden()
    boxes.nth(0).uncheck()
    boxes.nth(1).uncheck()
    expect(selected).to_be_hidden()
    expect(totals).to_be_visible()


@pytest.mark.parametrize("width, height", [(390, 900), (1440, 700)])
def test_contacts_small_window_keeps_the_page_scroll(page, ui_server, many_contacts, width, height):
    _open(page, ui_server, f"/contacts/customers?per_page=50&q=FillContact+{many_contacts}", width, height)
    expect(page.locator("#contacts-content .table-scroll-wrap")).not_to_have_class(re.compile(r"\brows-scroll\b"))
    assert page.evaluate("document.documentElement.scrollHeight > innerHeight")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
