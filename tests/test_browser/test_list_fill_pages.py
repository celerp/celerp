# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (GEN-069, wave 4): the list pages brought onto the shared layout. On a tall, wide
window the rows scroll in their own box under a header that stays at its top and the footer is on
screen; on a 390px phone the page keeps its own scroll and nothing is wider than the screen."""
from __future__ import annotations

import re
import uuid

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser

# Every list page wave 4 brought onto the layout.
PAGES = ["/lists?type=quotation&preset=all", "/subscriptions?direction=sales", "/manufacturing",
         "/manufacturing/production", "/payments?preset=all", "/accounting?preset=all",
         "/reports/extended-journal?preset=all", "/docs/received", "/fixed-assets"]


@pytest.fixture(scope="module")
def many_quotations(api):
    tag = uuid.uuid4().hex[:5]
    for i in range(30):
        r = api.post("/lists", json={"list_type": "quotation", "contact_name": f"Fill {tag}", "ref": f"QF-{tag}-{i:02d}",
                                     "line_items": [{"name": f"Q {i}", "quantity": 1, "unit_price": 5.0, "line_total": 5.0}]})
        assert r.status_code in (200, 201), r.text
    return tag


@pytest.fixture(scope="module")
def one_asset(api):
    """Fixed assets started, with one asset on the register (an empty register shows its start panel)."""
    assert api.post("/fixed-assets/api/start", json={}).status_code == 200
    api.patch("/fixed-assets/api/settings", json={"first_managed_period": "2026-01-01"})
    cls = next(c for c in api.get("/fixed-assets/api/classes").json()["items"] if c["method"] != "none")
    body = {"name": "Fill van", "class_id": cls["id"], "cost": "1000", "kind": "opening",
            "available_date": "2025-06-01", "accumulated_depreciation": "0", "op_key": uuid.uuid4().hex}
    review = api.post("/fixed-assets/api/assets", json={**body, "preview": True})
    assert review.status_code == 200, review.text
    done = api.post("/fixed-assets/api/assets", json={**body, "fingerprint": review.json()["fingerprint"]})
    assert done.status_code == 200, done.text


def _open(page, ui_server, url, width=1440, height=900):
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{ui_server}{url}", wait_until="load")
    page.wait_for_timeout(300)


def test_quotation_rows_scroll_under_their_header_and_the_footer_stays_on_screen(page, ui_server, many_quotations):
    _open(page, ui_server, f"/lists?type=quotation&status=draft&per_page=50&q=Fill+{many_quotations}")
    wrap = page.locator("#list-content .table-scroll-wrap")
    expect(wrap).to_have_class(re.compile(r"\brows-scroll\b"), timeout=5000)
    assert page.evaluate("document.documentElement.scrollHeight <= innerHeight + 1")
    footer = page.locator("#list-content .list-footer").bounding_box()
    assert footer and footer["y"] + footer["height"] <= 900
    top = wrap.bounding_box()["y"]
    wrap.evaluate("w => { w.scrollTop = 400; }")
    page.wait_for_timeout(150)
    th = page.locator("#list-table thead th").first.bounding_box()
    assert abs(th["y"] - top) <= 2, (th, top)


@pytest.mark.parametrize("path", PAGES)
def test_each_page_has_the_fill_box_and_its_footer_on_a_desktop(page, ui_server, path, request):
    if path == "/fixed-assets":
        request.getfixturevalue("one_asset")
    _open(page, ui_server, path)
    box = page.locator("[data-list-fill]")
    expect(box).to_have_count(1)
    expect(box.locator(".list-footer")).to_be_visible()
    # The card ends on screen and its footer with it, however few the rows (GEN-094).
    footer = box.locator(".list-footer").bounding_box()
    assert footer and footer["y"] + footer["height"] <= 900


@pytest.mark.parametrize("path", PAGES)
def test_each_page_fits_a_390px_phone(page, ui_server, path, request):
    if path == "/fixed-assets":
        request.getfixturevalue("one_asset")
    _open(page, ui_server, path, 390, 844)
    expect(page.locator("[data-list-fill] .list-footer")).to_be_attached()
    # A narrow window keeps the page scroll: the rows box is not capped.
    assert page.evaluate("!document.querySelector('[data-list-fill] .table-scroll-wrap.rows-scroll')")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("path", ["/inventory?status=sold", "/inventory?status=archived", "/inventory?status=disposed"])
def test_inventory_status_views_keep_the_inventory_layout(page, ui_server, path):
    """INV-005: the same cards row, filter bar, table box and footer as Inventory."""
    _open(page, ui_server, path)
    expect(page.locator(".status-card")).to_have_count(1)
    expect(page.locator(".status-card--active")).to_have_count(1)
    expect(page.locator("#inventory-content .list-footer")).to_be_visible()
    expect(page.locator("[data-list-fill]")).to_have_count(1)


def test_contact_and_asset_pages_keep_to_the_detail_width(page, ui_server, api, one_asset):
    """GEN-026: a contact's page and a fixed asset's keep their content within 1040px (plus the
    box's side padding) on a wide window, as documents and items do; a phone keeps its width."""
    r = api.post("/crm/contacts", json={"name": f"Cap {uuid.uuid4().hex[:5]}", "contact_type": "customer"})
    assert r.status_code in (200, 201), r.text
    asset = api.get("/fixed-assets/api/assets").json()["items"][0]["id"]
    for path in (f"/contacts/{r.json()['id']}", f"/fixed-assets/assets/{asset}"):
        _open(page, ui_server, path, 1600, 900)
        width = page.evaluate("document.querySelector('.main-content').getBoundingClientRect().width")
        assert width <= 1040 + 56 + 1, (path, width)
        _open(page, ui_server, path, 390, 844)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), path


def test_a_search_shows_its_results_from_the_top_of_the_box(page, ui_server, api):
    """The planning board's search swaps the table inside its scroll box, which stays: a reader
    scrolled down the board sees the new results from their first row, not from the old offset."""
    def add(path, body):
        r = api.post(path, json=body)
        assert r.status_code in (200, 201), r.text
        return r.json()["id"]

    made = add("/items", {"status": "available", "sku": "TOP-RING", "name": "Top ring", "quantity": 0,
                          "sell_by": "piece"})
    metal = add("/items", {"status": "available", "sku": "TOP-GOLD", "name": "Top gold", "quantity": 100,
                           "sell_by": "piece", "inventory_type": "component"})
    r = api.put(f"/manufacturing/items/{made}/recipe", json={
        "output_qty": 1, "components": [{"item_id": metal, "quantity": 1}], "labor": [], "overhead": []})
    assert r.status_code == 200, r.text
    for _ in range(40):
        doc = add("/docs", {"doc_type": "invoice", "total": 10, "line_items": [
            {"item_id": made, "sku": "TOP-RING", "name": "Top ring", "quantity": 1, "unit_price": 10}]})
        assert api.post(f"/docs/{doc}/finalize").status_code in (200, 201)
    _open(page, ui_server, "/manufacturing")
    page.wait_for_selector("[data-list-fill] .table-scroll-wrap.rows-scroll", timeout=10000)
    box = "document.querySelector('[data-list-fill] .table-scroll-wrap')"
    assert page.evaluate(f"({box}.scrollTop = 600, {box}.scrollTop)") == 600
    with page.expect_response(lambda r: "/manufacturing/to-make-search" in r.url):
        page.locator("#search-input").fill("TOP-RING")
    page.wait_for_function(f"{box}.classList.contains('rows-scroll') && {box}.scrollTop === 0", timeout=5000)
