# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test: a document's sections as tabs (GEN-065) or as a list of cards (GEN-066), on every
document type in draft, issued and void; the reader's tab and view survive a reload."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from .conftest import open_tab
from .test_doc_header import _TYPES, _doc

pytestmark = pytest.mark.browser


def _toggle(page):
    page.locator(".detail-view-toggle").click()


@pytest.mark.parametrize("state", ["draft", "issued", "void"])
@pytest.mark.parametrize("doc_type", _TYPES)
def test_both_views(page, ui_server, api, doc_type, state):
    if doc_type == "purchase_order" and state != "draft":
        pytest.skip("Finalizing a purchase order makes it a vendor bill, covered by the bill cases.")
    doc_id = _doc(api, doc_type, state)
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    page.evaluate("localStorage.removeItem('celerp_detail_view')")
    page.reload(wait_until="load")
    tabs = page.locator(".detail-tabs [role=tab]")
    expect(page.locator(".detail-tabs")).to_be_visible()
    expect(tabs.first).to_have_attribute("aria-selected", "true")
    expect(tabs.first).to_have_attribute("data-pane", "items")
    assert page.locator(".detail-pane:visible").count() == 1
    expect(page.locator("#dv-tab-history")).to_be_visible()

    _toggle(page)
    expect(page.locator(".detail-tabs")).to_be_hidden()
    assert page.locator(".detail-pane:visible").count() == tabs.count()
    page.reload(wait_until="load")
    expect(page.locator(".detail-views")).to_have_class("detail-views detail-views--list")
    _toggle(page)
    expect(page.locator(".detail-tabs")).to_be_visible()


def test_tab_keys_reload_and_list_tools(page, ui_server, api):
    doc_id = _doc(api, "invoice", "draft")
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    page.evaluate("localStorage.removeItem('celerp_detail_view')")
    page.reload(wait_until="load")
    first = page.locator(".detail-tabs [role=tab]").first
    first.focus()
    page.keyboard.press("ArrowRight")
    second = page.locator(".detail-tabs [role=tab]").nth(1)
    expect(second).to_have_attribute("aria-selected", "true")
    expect(second).to_be_focused()
    page.keyboard.press("End")
    expect(page.locator(".detail-tabs [role=tab]").last).to_have_attribute("aria-selected", "true")
    open_tab(page, "history")
    page.reload(wait_until="load")
    expect(page.locator("#dv-tab-history")).to_have_attribute("aria-selected", "true")
    expect(page.locator("#dv-pane-history")).to_be_visible()

    _toggle(page)
    page.get_by_role("button", name="Collapse all").click()
    assert page.locator(".detail-pane--closed").count() == page.locator(".detail-pane").count()
    page.get_by_role("button", name="Expand all").click()
    assert page.locator(".detail-pane--closed").count() == 0
    head = page.locator("#dv-pane-files > .detail-pane-head")
    head.click()
    expect(head).to_have_attribute("aria-expanded", "false")
    _toggle(page)


def test_a_draft_still_saves_from_a_tab(page, ui_server, api):
    doc_id = _doc(api, "invoice", "draft")
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    open_tab(page, "terms")
    box = page.locator("textarea[name='customer_note']")
    box.fill("Deliver after 10")
    open_tab(page, "items")
    open_tab(page, "terms")
    expect(box).to_have_value("Deliver after 10")
    with page.expect_response(lambda r: "/field/customer_note" in r.url and r.request.method == "POST"):
        box.blur()
    assert api.get(f"/docs/{doc_id}").json().get("customer_note") == "Deliver after 10"


def test_a_link_into_a_tab_opens_it(page, ui_server, api):
    doc_id = _doc(api, "invoice", "issued")
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    page.locator(".doc-actions a[href='#doc-payments']").click()
    expect(page.locator("#dv-tab-type")).to_have_attribute("aria-selected", "true")


@pytest.mark.parametrize("old_tab", ["details", "pricing", "manufacturing", "activity"])
def test_item_page_uses_the_same_views(page, ui_server, api, old_tab):
    """GEN-025: the item page shows every section in the shared tab and list views; an old
    ?tab= link still opens that tab, and the item's own controls are all still there."""
    # A component, so its Manufacturing tab applies (INV-013) and every view has every tab.
    item = api.post("/items", json={"sku": f"DV-{old_tab}", "name": "Views", "quantity": 3, "inventory_type": "component",
                                    "sell_by": "piece"}).json()["id"]
    page.goto(f"{ui_server}/inventory/{item}?tab={old_tab}", wait_until="load")
    page.evaluate("localStorage.removeItem('celerp_detail_view'); sessionStorage.clear()")
    page.reload(wait_until="load")
    expect(page.locator(f"#dv-tab-{old_tab}")).to_have_attribute("aria-selected", "true")
    expect(page.locator(f"#dv-pane-{old_tab}")).to_be_visible()
    assert page.locator(".detail-pane:visible").count() == 1
    expect(page.locator(".page-title .status-chip")).to_be_visible()
    keys = page.locator(".detail-tabs [role=tab]").evaluate_all("ts => ts.map(t => t.dataset.pane)")
    assert keys == ["details", "pricing", "manufacturing", "files", "activity"]
    # Every section is in the page in either view: the item's operations, print controls and files.
    for sel in ('a[href$="/worksheet/print"]', ".print-label-wrapper", '[id^="files-section-"]',
                "#item-attributes-section", "#recipe-section"):
        assert page.locator(sel).count() >= 1, sel

    _toggle(page)
    assert page.locator(".detail-pane:visible").count() == len(keys)
    page.reload(wait_until="load")
    expect(page.locator(".detail-views")).to_have_class("detail-views detail-views--list")
    _toggle(page)
    expect(page.locator(".detail-tabs")).to_be_visible()


@pytest.mark.parametrize("kind", ["document", "item"])
def test_detail_pages_keep_to_1040px(page, ui_server, api, kind):
    """A detail page's content is at most 1040px wide on a wide window, and still fits a phone."""
    if kind == "document":
        url = f"/docs/{_doc(api, 'invoice', 'issued')}"
    else:
        url = "/inventory/" + api.post("/items", json={"sku": "DV-WIDTH", "name": "Width", "quantity": 1,
                                                       "sell_by": "piece"}).json()["id"]
    page.set_viewport_size({"width": 1920, "height": 1000})
    page.goto(f"{ui_server}{url}", wait_until="load")
    width = page.evaluate("""() => { const m = document.querySelector('#main-content'), s = getComputedStyle(m);
        return m.clientWidth - parseFloat(s.paddingLeft) - parseFloat(s.paddingRight); }""")
    assert 1000 <= width <= 1040, width
    assert page.locator(".detail-views").bounding_box()["width"] <= 1040.5
    page.set_viewport_size({"width": 390, "height": 844})
    page.reload(wait_until="load")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_list_view_names_each_section_once_and_keeps_the_header_in_view(page, ui_server, api):
    """INV-033: in list view each section's title shows once (its card's head, never again inside
    it: History, Related records, Files, Payments, GL impact), and switching from tabs to list keeps the
    page's header and the switch button where they were, in view."""
    doc_id = _doc(api, "invoice", "issued")
    page.set_viewport_size({"width": 1470, "height": 900})
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    page.evaluate("localStorage.removeItem('celerp_detail_view')")
    page.reload(wait_until="load")
    # The lazy sections (history, related records, GL impact) have arrived.
    page.wait_for_function("() => !document.querySelector('.detail-pane [hx-trigger=load]')", timeout=10000)
    page.evaluate("scrollTo(0, 0)")
    _toggle(page)
    page.wait_for_timeout(300)
    assert page.evaluate("scrollY") == 0
    for sel in ("h1.page-title", ".detail-view-toggle"):
        box = page.locator(sel).bounding_box()
        assert box["y"] >= 0 and box["y"] + box["height"] <= 900, (sel, box)
    repeats = page.evaluate("""() => Array.from(document.querySelectorAll('.detail-views--list > .detail-pane')).map(p => {
        const head = p.querySelector(':scope > .detail-pane-head');
        const pill = head.querySelector('.tab-count');
        const title = head.textContent.replace(pill ? pill.textContent : '', '').trim().toLowerCase();
        const again = Array.from(p.querySelectorAll('.section-title')).filter(
            el => el.offsetParent !== null && el.textContent.trim().toLowerCase() === title);
        return [title, again.length];
    }).filter(([, n]) => n)""")
    assert repeats == [], repeats
    for key in ("history", "related", "files"):
        assert page.locator(f"#dv-pane-{key} > .detail-pane-head").is_visible()
