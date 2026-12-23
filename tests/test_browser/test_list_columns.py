# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (GEN-096): the Columns button of the Invoices list hides a column, and the
column stays hidden when a search swaps the rows in again and when the page loads again."""
from __future__ import annotations

import uuid

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser


@pytest.fixture
def invoices(api):
    """Two issued invoices with one tag in their customer's name, so a search finds both."""
    tag = uuid.uuid4().hex[:6]
    r = api.post("/crm/contacts", json={"name": f"Cols {tag}", "contact_type": "customer"})
    assert r.status_code in (200, 201), r.text
    contact_id = r.json()["id"]
    for _ in range(2):
        r = api.post("/docs", json={"doc_type": "invoice", "contact_id": contact_id,
                                    "line_items": [{"name": "Work", "quantity": 1, "unit_price": 50, "line_total": 50}]})
        assert r.status_code in (200, 201), r.text
        assert api.post(f"/docs/{r.json()['id']}/finalize").status_code == 200
    yield tag
    assert api.patch("/companies/me/column-prefs", json={"prefs": {"docs": None}}).status_code == 200


def _contact_shown(page) -> list[bool]:
    return page.evaluate("""() => Array.from(document.querySelectorAll(
        '#doc-table th[data-key=contact], #doc-table td[data-col=contact]')).map(e => e.style.display !== 'none')""")


def test_a_hidden_column_stays_hidden_after_a_search_and_a_reload(page, ui_server, invoices):
    page.set_viewport_size({"width": 1470, "height": 900})
    page.goto(f"{ui_server}/docs?type=invoice&preset=all", wait_until="load")
    assert all(_contact_shown(page))
    page.locator("#col-mgr-btn").click()
    with page.expect_response(lambda r: "/column-prefs" in r.url):
        page.locator("#col-mgr-menu input[value=contact]").uncheck()
    assert not any(_contact_shown(page))
    page.locator("body").click(position={"x": 5, "y": 5})
    with page.expect_response(lambda r: "/docs/search" in r.url):
        page.locator("#search-input").fill(f"Cols {invoices}")
    expect(page.locator("#doc-table tbody tr.data-row")).to_have_count(2)
    page.wait_for_timeout(200)
    shown = _contact_shown(page)
    assert shown and not any(shown), shown
    page.reload(wait_until="load")
    shown = _contact_shown(page)
    assert shown and not any(shown), shown


def test_a_column_the_saved_order_does_not_name_keeps_its_place(page, ui_server, api, invoices):
    """The documents pages share one setup: an order saved on issued invoices (with Due) leaves
    the drafts view's Last updated where it stands, not ahead of the number."""
    r = api.post("/docs", json={"doc_type": "invoice", "line_items": [
        {"name": "Work", "quantity": 1, "unit_price": 5, "line_total": 5}]})
    assert r.status_code in (200, 201), r.text
    order = ["contact", "number", "type", "date", "due", "total", "outstanding", "status", "accounting_sync"]
    assert api.patch("/companies/me/column-prefs", json={"prefs": {"docs": {"order": order}}}).status_code == 200
    page.set_viewport_size({"width": 1470, "height": 900})
    page.goto(f"{ui_server}/docs?type=invoice&view=drafts", wait_until="load")
    keys = page.evaluate("() => [...document.querySelectorAll('#doc-table thead th[data-key]')].map(h => h.dataset.key)")
    assert keys[:5] == ["contact", "number", "type", "date", "updated"], keys
    cells = page.evaluate("""() => [...document.querySelector('#doc-table tbody tr.data-row').querySelectorAll('td[data-col]')]
        .map(td => td.dataset.col)""")
    assert cells == keys, cells
