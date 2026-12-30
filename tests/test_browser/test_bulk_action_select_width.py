"""The action dropdown in a selection bar is sized to its labels, never stretched across the bar,
and stays inside the bar on a phone (batch 15)."""
from __future__ import annotations

import pytest
from playwright.sync_api import Page

from .conftest import wait_for_topbar

pytestmark = pytest.mark.browser

# (page, row checkbox, toolbar, select)
_BARS = {
    "documents": ("/docs?type=invoice&view=drafts&preset=all", ".doc-row-select", "#doc-bulk-bar", "#doc-bulk-select"),
    "contacts": ("/contacts", "input.row-select:not([disabled])", "#contact-bulk-toolbar", "#contact-bulk-select"),
    "inventory": ("/inventory", "input.row-select:not([disabled])", "#bulk-toolbar", "#bulk-action-select"),
}


@pytest.mark.parametrize("width", [1280, 320])
@pytest.mark.parametrize("name", list(_BARS))
def test_selection_bar_action_select_is_not_full_width(page: Page, fresh_company, ui_server, name, width):
    fresh_company.post("/docs", json={"doc_type": "invoice", "status": "draft", "issue_date": "2026-11-01"})
    for url, body in (("/crm/contacts", {"name": "Bar Test Co"}),
                      ("/items", {"sku": "BAR-1", "name": "Bar item", "sell_by": "piece", "quantity": 1})):
        r = fresh_company.post(url, json=body)
        assert r.status_code in (200, 201), r.text
    path, row, bar, select = _BARS[name]
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(path)
    wait_for_topbar(page)
    page.locator(row).first.check()
    page.wait_for_selector(f"{bar}.is-active, {bar}:visible", timeout=8000)
    box = page.evaluate("""([bar, sel]) => {
      const b = document.querySelector(bar).getBoundingClientRect(), s = document.querySelector(sel).getBoundingClientRect();
      return {bar: b.width, select: s.width, left: s.left - b.left, right: b.right - s.right};
    }""", [bar, select])
    assert box["select"] >= 199, box
    assert box["left"] >= -0.5 and box["right"] >= -0.5, box
    if width >= 1280:
        assert box["select"] < box["bar"] * 0.6, box
