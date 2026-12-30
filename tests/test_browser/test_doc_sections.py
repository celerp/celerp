# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (GEN-068): a document's History counts what it shows and opens all of it, and
an issued document's Terms & notes are read-only while a draft's are editable."""
from __future__ import annotations

import pytest

from .conftest import open_tab

pytestmark = pytest.mark.browser


def _invoice(api) -> str:
    r = api.post("/docs", json={"doc_type": "invoice", "status": "draft", "line_items": [
        {"name": "A", "quantity": 1, "unit_price": 10.0, "line_total": 10.0}]})
    assert r.status_code in {200, 201}, r.text
    return r.json()["id"]


def test_history_shows_n_of_total_and_show_all(page, ui_server, api):
    doc = _invoice(api)
    for i in range(12):
        assert api.patch(f"/docs/{doc}", json={"fields_changed": {"reference": {"old": None, "new": f"R{i}"}}}).status_code == 200
    page.goto(f"{ui_server}/docs/{doc}", wait_until="domcontentloaded")
    open_tab(page, "history")
    count = page.locator(".history-count")
    count.wait_for(timeout=10000)
    text = count.inner_text()
    assert "Showing 10 of" in text, text
    count.get_by_role("button", name="Show all").click()
    page.wait_for_function("() => !document.querySelector('.history-count button')", timeout=10000)
    assert "Showing 10 of" not in page.locator(".history-count").inner_text()


def test_terms_are_editable_on_a_draft_and_read_only_once_issued(page, ui_server, api):
    doc = _invoice(api)
    page.goto(f"{ui_server}/docs/{doc}", wait_until="domcontentloaded")
    open_tab(page, "terms")
    page.locator("textarea[name='terms_text']").wait_for(timeout=10000)
    assert page.get_by_text("Printed on the PDF").count() == 1
    assert page.get_by_text("Not visible to the customer").count() == 1
    assert api.post(f"/docs/{doc}/finalize", json={}).status_code in {200, 201}
    page.goto(f"{ui_server}/docs/{doc}", wait_until="domcontentloaded")
    page.locator("h1.page-title").wait_for(timeout=10000)
    assert page.locator("textarea[name='terms_text']").count() == 0
    assert page.locator("textarea[name='customer_note']").count() == 0


def test_a_vendor_document_names_the_vendor_and_has_no_commission(page, ui_server, api):
    r = api.post("/docs", json={"doc_type": "bill", "status": "draft"})
    page.goto(f"{ui_server}/docs/{r.json()['id']}", wait_until="domcontentloaded")
    page.locator("h1.page-title").wait_for(timeout=10000)
    assert page.get_by_text("Note to vendor").count() == 1
    assert page.get_by_text("Not visible to the vendor").count() == 1
    assert page.get_by_text("Sales Commissions", exact=False).count() == 0
