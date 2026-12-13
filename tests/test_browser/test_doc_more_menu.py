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
