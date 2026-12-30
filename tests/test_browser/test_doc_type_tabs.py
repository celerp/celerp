# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test: a purchase order's Receipts tab and a memo's and consignment in's Returns tab
(GEN-067) show each line's goods and a balance line, or say nothing has moved yet."""
from __future__ import annotations

import uuid

import pytest
from playwright.sync_api import expect

from .conftest import open_tab
from .test_doc_header import _doc

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("doc_type, title, empty", [
    ("purchase_order", "Receipts", "Nothing received yet."),
    ("memo", "Returns", "Nothing has come back yet."),
    ("consignment_in", "Returns", "Nothing received or sent back yet."),
])
def test_a_draft_says_nothing_moved(page, ui_server, api, doc_type, title, empty):
    doc_id = _doc(api, doc_type, "draft")
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    expect(page.locator("#dv-tab-type")).to_contain_text(title)
    open_tab(page, "type")
    expect(page.locator("#doc-line-balance .empty-section")).to_have_text(empty)


def test_a_received_purchase_order_lists_its_receipts(page, ui_server, api):
    # A purchase order is a draft until it becomes a bill, so its goods come in on the draft.
    sku = f"RCP-{uuid.uuid4().hex[:6]}"
    r = api.post("/docs", json={"doc_type": "purchase_order", "line_items": [
        {"sku": sku, "name": "Beads", "quantity": 10, "unit_price": 5.0, "line_total": 50.0}]})
    assert r.status_code in {200, 201}, r.text
    po = r.json()["id"]
    r = api.post(f"/docs/{po}/receive", json={"location_id": "", "received_items": [
        {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 6, "receive_as": "stock"}]})
    assert r.status_code in {200, 201}, r.text
    assert api.get(f"/docs/{po}").json()["doc_type"] == "purchase_order"
    page.goto(f"{ui_server}/docs/{po}", wait_until="load")
    open_tab(page, "type")
    row = page.locator("#doc-line-balance tbody tr").first
    expect(row).to_contain_text("Beads")
    cells = row.locator("td.cell--number").all_inner_texts()
    assert [c.split()[0] for c in cells] == ["10", "6", "0", "4"]
    expect(page.locator("#doc-line-balance .doc-line-balance")).to_have_text(
        "Received 6 of 10 ordered; 4 left to receive")


@pytest.mark.parametrize("state, shown", [("draft", False), ("issued", True), ("void", False)])
def test_an_issued_invoice_totals_say_paid_and_balance_due(page, ui_server, api, state, shown):
    doc_id = _doc(api, "invoice", state)
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    panel = page.locator("#doc-total-panel")
    expect(panel).to_be_attached()
    rows = panel.locator(".total-row--balance")
    if shown:
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text("Balance due")
        expect(panel).to_contain_text("Paid")
    else:
        expect(rows).to_have_count(0)
