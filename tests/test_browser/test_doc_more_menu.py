# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test: a document's More menu (GEN-064) on a phone. Opened, it stays on the screen and
the page does not pan sideways; a click outside it closes it, and so does Escape, which hands
focus back to the More button."""
from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.browser


def _doc(api, doc_type: str) -> str:
    line = {"name": "A", "quantity": 1, "unit_price": 10.0, "line_total": 10.0,
            "sku": f"M-{uuid.uuid4().hex[:6]}"}
    r = api.post("/docs", json={"doc_type": doc_type, "status": "draft", "line_items": [line]})
    assert r.status_code in {200, 201}, r.text
    return r.json()["id"]


def _open(page):
    more = page.locator(".doc-actions-left .doc-more")
    more.locator(":scope > summary").click()
    menu = more.locator(":scope > .doc-more-menu")
    menu.wait_for(state="visible")
    return more, menu


@pytest.mark.parametrize("doc_type", ["invoice", "quotation"])
def test_more_menu_on_a_phone(page, ui_server, api, doc_type):
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{ui_server}/docs/{_doc(api, doc_type)}", wait_until="domcontentloaded")
    page.locator("h1.page-title").wait_for(timeout=10000)

    more, menu = _open(page)
    width = page.evaluate("innerWidth")
    assert page.evaluate("document.documentElement.scrollWidth") <= width
    box = menu.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= width + 0.5, box

    page.locator("h1.page-title").click()
    assert not more.evaluate("d => d.open")

    _open(page)
    page.keyboard.press("Escape")
    assert not more.evaluate("d => d.open")
    assert more.evaluate("d => document.activeElement === d.querySelector(':scope > summary')")


def _issued_invoice(api) -> str:
    doc_id = _doc(api, "invoice")
    r = api.post(f"/docs/{doc_id}/finalize")
    assert r.status_code in {200, 201}, r.text
    return doc_id


def test_escape_in_a_reason_field_backs_out_of_that_step_only(page, ui_server, api):
    """Escape in the Void reason field closes the Void step and leaves More open; a second
    Escape closes More and hands focus back to its button."""
    page.goto(f"{ui_server}/docs/{_issued_invoice(api)}", wait_until="domcontentloaded")
    page.locator("h1.page-title").wait_for(timeout=10000)
    more, menu = _open(page)
    void = menu.locator("details.void-section").filter(has=page.locator("input[name=reason]")).first
    void.locator(":scope > summary").click()
    void.locator("input[name=reason]").focus()
    page.keyboard.press("Escape")
    assert not void.evaluate("d => d.open")
    assert more.evaluate("d => d.open")

    page.keyboard.press("Escape")
    assert not more.evaluate("d => d.open")
    assert more.evaluate("d => document.activeElement === d.querySelector(':scope > summary')")


def test_reopened_more_starts_with_its_steps_collapsed(page, ui_server, api):
    """A confirmation opened inside More (Delete) is folded again when More closes, so the
    menu reopens on its list of actions rather than on a stale confirmation."""
    page.goto(f"{ui_server}/docs/{_doc(api, 'invoice')}", wait_until="domcontentloaded")
    page.locator("h1.page-title").wait_for(timeout=10000)
    more, menu = _open(page)
    delete = menu.locator("details.void-section").first
    delete.locator(":scope > summary").click()
    assert delete.evaluate("d => d.open")
    page.keyboard.press("Escape")
    assert not more.evaluate("d => d.open")

    _open(page)
    assert not delete.evaluate("d => d.open")
    assert delete.locator(":scope > summary").is_visible()


def test_a_menu_that_would_run_past_the_right_edge_lines_up_with_its_button(page, ui_server, api):
    """Opened where its left-aligned menu would leave the window, More lines up its menu with the
    button's right edge; with room to its right it stays left-aligned."""
    page.goto(f"{ui_server}/docs/{_issued_invoice(api)}", wait_until="domcontentloaded")
    page.locator("h1.page-title").wait_for(timeout=10000)
    page.evaluate("document.querySelector('.doc-actions-left .doc-more').style.cssText = 'position:fixed;top:80px;left:40px'")
    more, menu = _open(page)
    assert not menu.evaluate("m => m.classList.contains('doc-more-menu--end')")
    page.keyboard.press("Escape")

    page.evaluate("document.querySelector('.doc-actions-left .doc-more').style.cssText = 'position:fixed;top:80px;right:4px'")
    more, menu = _open(page)
    assert menu.evaluate("m => m.classList.contains('doc-more-menu--end')")
    box, button = menu.bounding_box(), more.locator(":scope > summary").bounding_box()
    assert abs((box["x"] + box["width"]) - (button["x"] + button["width"])) <= 1, (box, button)
