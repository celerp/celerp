# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (GEN-010, GEN-056): every document type has a Related tab with a count, listing the records
it came from and the records made from it, by readable number, with how each relates, its status chip
and amount. Direct links only."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from .conftest import open_tab
from .test_doc_header import _TYPES, _doc

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("doc_type", _TYPES)
def test_every_type_has_a_related_tab_with_a_count(page, ui_server, api, doc_type):
    doc_id = _doc(api, doc_type, "draft")
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    expect(page.locator("#dv-tab-related")).to_be_visible()
    # The pill shows once the section has loaded; a record with nothing related counts 0.
    expect(page.locator("#dv-tab-related .tab-count")).to_have_text(re.compile(r"^\d+$"))
    open_tab(page, "related")
    expect(page.locator("#dv-pane-related")).to_contain_text("Related records")


def test_a_credit_memo_and_its_invoice_list_each_other_by_readable_number(page, ui_server, api):
    inv = _doc(api, "invoice", "issued")
    inv_ref = api.get(f"/docs/{inv}").json()["ref_id"]
    r = api.post("/docs", json={"doc_type": "credit_note", "status": "draft", "original_doc_id": inv,
                                "line_items": [{"name": "A", "sku": "CR-1", "quantity": 1, "unit_price": 10.0,
                                                "line_total": 10.0}]})
    assert r.status_code in (200, 201), r.text
    cn = r.json()["id"]
    cn_ref = api.get(f"/docs/{cn}").json()["ref_id"]

    page.goto(f"{ui_server}/docs/{inv}", wait_until="load")
    open_tab(page, "related")
    row = page.locator("#dv-pane-related tbody tr").filter(has_text=cn_ref)
    expect(row).to_have_count(1)
    expect(row.locator("td").nth(1)).to_have_text("Created credit memo")
    link = row.locator("td").first.locator("a")
    expect(link).to_have_text(cn_ref)
    assert "doc:" not in link.inner_text()
    expect(row.locator(".status-chip")).to_have_count(1)
    # The invoice also lists the proforma it came from, so the pill counts both rows.
    expect(page.locator("#dv-tab-related .tab-count")).to_have_text(str(page.locator("#dv-pane-related tbody tr").count()))

    page.goto(f"{ui_server}/docs/{cn}", wait_until="load")
    open_tab(page, "related")
    row = page.locator("#dv-pane-related tbody tr").filter(has_text=inv_ref)
    expect(row).to_have_count(1)
    expect(row.locator("td").nth(1)).to_have_text("Source invoice")
    expect(row.locator("td").nth(4)).to_contain_text("10.00")
    heads = page.locator("#dv-pane-related thead th").all_inner_texts()
    assert [h.strip().lower() for h in heads] == ["document", "type", "date", "status", "amount"]
