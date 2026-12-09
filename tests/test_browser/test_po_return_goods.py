# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test: a fully received purchase order still offers Return Goods (PUR-004), each row
names what came in, what went back and what can still go, and the page will not send more."""
from __future__ import annotations

import uuid

import pytest

from .conftest import answer_confirms

pytestmark = pytest.mark.browser


def _received_po(api, received: float = 10) -> str:
    sku = f"RET-{uuid.uuid4().hex[:6]}"
    r = api.post("/docs", json={"doc_type": "purchase_order", "line_items": [
        {"sku": sku, "name": "Beads", "quantity": 10, "unit_price": 5.0, "line_total": 50.0}]})
    assert r.status_code in {200, 201}, r.text
    po = r.json()["id"]
    assert api.post(f"/docs/{po}/finalize", json={}).status_code in {200, 201}
    if received:
        r = api.post(f"/docs/{po}/receive", json={"location_id": "", "received_items": [
            {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": received,
             "receive_as": "stock"}]})
        assert r.status_code in {200, 201}, r.text
    return po


def _open_return(page, ui_server, po):
    page.goto(f"{ui_server}/docs/{po}", wait_until="domcontentloaded")
    page.locator(".li-select").first.check()
    page.locator("#li-bulk-select").select_option(value="li-revert")
    form = page.locator("#li-bulk-revert-btn")
    form.wait_for(state="visible", timeout=5000)
    return form


def test_fully_received_po_returns_three_then_shows_seven_left(page, ui_server, api):
    po = _received_po(api)
    page.goto(f"{ui_server}/docs/{po}", wait_until="domcontentloaded")
    assert page.locator("#li-bulk-select option[value='li-fulfill']").count() == 0
    form = _open_return(page, ui_server, po)
    assert "Received 10" in form.inner_text() and "Returnable 10" in form.inner_text()
    qty = form.locator("input[name='qty_0']")
    assert qty.input_value() == "10"
    qty.fill("3")
    answer_confirms(page)
    form.locator("button[type=submit]").click()
    for _ in range(40):
        if api.get(f"/docs/{po}").json()["status"] == "partial_returned":
            break
        page.wait_for_timeout(250)
    assert api.get(f"/docs/{po}").json()["status"] == "partial_returned"
    form = _open_return(page, ui_server, po)
    assert "Returned 3" in form.inner_text() and "Returnable 7" in form.inner_text()


def test_over_return_with_enter_sends_nothing(page, ui_server, api):
    po = _received_po(api)
    form = _open_return(page, ui_server, po)
    answer_confirms(page)
    qty = form.locator("input[name='qty_0']")
    qty.fill("11")
    qty.press("Enter")
    page.wait_for_timeout(1000)
    assert not api.get(f"/docs/{po}").json().get("returned_items")


def test_nothing_received_offers_no_return(page, ui_server, api):
    po = _received_po(api, received=0)
    page.goto(f"{ui_server}/docs/{po}", wait_until="domcontentloaded")
    page.locator("table.doc-lines").wait_for(timeout=10000)
    assert page.locator("#li-bulk-select option[value='li-revert']").count() == 0


def _return_offered(page, ui_server, po) -> bool:
    page.goto(f"{ui_server}/docs/{po}", wait_until="domcontentloaded")
    page.locator("table.doc-lines").wait_for(timeout=10000)
    return page.locator("#li-bulk-select option[value='li-revert']").count() > 0


def test_return_goods_is_offered_when_received_and_not_on_a_draft_or_a_void(page, ui_server, api):
    """PUR-004: a received PO offers Return Goods; a draft has nothing to send back, and a voided
    PO has no receipts left to return."""
    assert _return_offered(page, ui_server, _received_po(api))
    draft = api.post("/docs", json={"doc_type": "purchase_order", "line_items": [
        {"sku": "DRAFT-1", "name": "Beads", "quantity": 4, "unit_price": 5.0, "line_total": 20.0}]}).json()["id"]
    assert api.get(f"/docs/{draft}").json()["status"] == "draft"
    assert not _return_offered(page, ui_server, draft)
    voided = _received_po(api, received=0)
    assert api.post(f"/docs/{voided}/void", json={}).status_code in {200, 201}
    assert api.get(f"/docs/{voided}").json()["status"] == "void"
    assert not _return_offered(page, ui_server, voided)
