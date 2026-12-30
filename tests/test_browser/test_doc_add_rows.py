# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test: every document type built in the shared editor lets a draft add rows, even
with an empty table, and an issued document offers no Add item control (SAL-017)."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.browser

_TYPES = ("quotation", "invoice", "memo", "credit_note", "purchase_order", "bill",
          "consignment_in", "transfer")


def _make(api, doc_type: str, lines: bool) -> str:
    body = {"doc_type": doc_type, "status": "draft"}
    if lines:
        body["line_items"] = [{"name": "A", "sku": "A1", "quantity": 1, "unit_price": 10.0,
                               "line_total": 10.0}]
    r = api.post("/docs", json=body)
    assert r.status_code in {200, 201}, r.text
    return r.json()["id"]


@pytest.mark.parametrize("doc_type", _TYPES)
def test_empty_draft_adds_a_row(page, ui_server, api, doc_type):
    doc_id = _make(api, doc_type, lines=False)
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    add = page.locator(".line-actions button", has_text="Add item")
    add.wait_for(timeout=10000)
    before = page.locator("table.doc-lines tbody tr").count()
    add.click()
    page.wait_for_function(
        "(n) => document.querySelectorAll('table.doc-lines tbody tr').length > n", arg=before,
        timeout=5000)


@pytest.mark.parametrize("doc_type", _TYPES)
def test_issued_document_offers_no_add_item(page, ui_server, api, doc_type):
    doc_id = _make(api, doc_type, lines=True)
    r = api.post(f"/docs/{doc_id}/finalize", json={})
    assert r.status_code in {200, 201}, r.text
    assert api.get(f"/docs/{doc_id}").json().get("status") != "draft"
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    page.locator("table.doc-lines").wait_for(timeout=10000)
    assert page.locator("button", has_text="Add item").count() == 0
    assert page.evaluate("typeof celerpAddLine") == "undefined"
