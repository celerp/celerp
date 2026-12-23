# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The line table of every document keeps its columns whatever else the page does: a tab
opened before a reload does not collapse it when the reader comes back to Items."""
from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.browser

WIDTHS = ("() => Object.fromEntries([...document.querySelectorAll('table.doc-lines thead th')]"
          ".map(h => [(h.className.match(/col-[a-z-]+/) || [''])[0], Math.round(h.getBoundingClientRect().width)]))")


def _item(api, quantity: float = 5) -> tuple[str, str]:
    tag = uuid.uuid4().hex[:6].upper()
    sku = f"DL-{tag}"
    r = api.post("/items", json={"status": "available", "sku": sku, "name": f"[DEMO] Line layout {tag}",
                                 "sell_by": "piece", "quantity": quantity})
    assert r.status_code in {200, 201}, r.text
    return sku, r.json()["id"]


def _doc(api, doc_type: str, item: tuple[str, str], finalize: bool = False) -> str:
    sku, item_id = item
    r = api.post("/docs", json={"doc_type": doc_type, "status": "draft", "line_items": [
        {"item_id": item_id, "sku": sku, "description": "[DEMO] Coconut Water 330ml", "quantity": 1, "unit_price": 3.5}]})
    assert r.status_code in {200, 201}, r.text
    doc_id = r.json()["id"]
    if finalize:
        assert api.post(f"/docs/{doc_id}/finalize").status_code == 200
    return doc_id


def _open(page, ui_server, doc_id: str, width: int = 1470) -> None:
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    page.wait_for_selector("table.doc-lines thead th.col-desc", timeout=8000)
    page.wait_for_timeout(300)


def test_the_line_table_keeps_its_widths_after_another_tab_was_open(page, ui_server, api):
    doc_id = _doc(api, "invoice", _item(api), finalize=True)
    _open(page, ui_server, doc_id)
    before = page.evaluate(WIDTHS)
    page.locator("#dv-tab-gl").click()
    # The page remembers the tab: it opens on GL impact after a reload, the lines hidden. A long
    # page is still loading when the first frame is drawn; hold frames until it has loaded, as
    # on such a page, so the lines are measured where they are hidden.
    page.add_init_script("""(() => { const raf = window.requestAnimationFrame.bind(window);
        window.requestAnimationFrame = cb => raf(() => document.readyState === 'loading'
            ? document.addEventListener('DOMContentLoaded', () => raf(cb)) : cb()); })();""")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(300)
    page.locator("#dv-tab-items").click()
    page.wait_for_timeout(300)
    after = page.evaluate(WIDTHS)
    assert after == before
