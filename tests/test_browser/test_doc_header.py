# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test: the document header (GEN-064). Every type reads "{Type} {Number}" with one
status chip, offers at most one primary button, keeps its other actions in More with the
destructive ones last, and shows a bordered strip of facts with its key amount last."""
from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.browser

_TYPES = ("quotation", "invoice", "memo", "credit_note", "purchase_order", "bill", "debit_note",
          "consignment_in")
_FACTS = {"quotation": 6, "invoice": 6, "bill": 6, "memo": 5, "consignment_in": 5,
          "credit_note": 5, "debit_note": 5, "purchase_order": 5}


def _doc(api, doc_type: str, state: str) -> str:
    # A vendor credit memo adjusts a charge, not stock, so its line names no item.
    line = {"name": "A", "quantity": 1, "unit_price": 10.0, "line_total": 10.0}
    if doc_type != "debit_note":
        line["sku"] = f"H-{uuid.uuid4().hex[:6]}"
    r = api.post("/docs", json={"doc_type": doc_type, "status": "draft", "line_items": [line]})
    assert r.status_code in {200, 201}, r.text
    doc_id = r.json()["id"]
    if state in ("issued", "void"):
        r = api.post(f"/docs/{doc_id}/finalize", json={})
        assert r.status_code in {200, 201}, r.text
    if state == "void":
        r = api.post(f"/docs/{doc_id}/void", json={"reason": "test"})
        assert r.status_code in {200, 201}, r.text
    return doc_id


@pytest.mark.parametrize("state", ["draft", "issued", "void"])
@pytest.mark.parametrize("doc_type", _TYPES)
def test_header_and_strip(page, ui_server, api, doc_type, state):
    if doc_type == "purchase_order" and state != "draft":
        pytest.skip("Finalizing a purchase order makes it a vendor bill, covered by the bill cases.")
    doc_id = _doc(api, doc_type, state)
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    title = page.locator("h1.page-title")
    title.wait_for(timeout=10000)
    chip = title.locator(".status-chip")
    assert chip.count() == 1
    tone = chip.get_attribute("class")
    if state in ("draft", "void"):
        assert "status-chip--gray" in tone, tone
    else:
        assert "status-chip--gray" not in tone, tone
    assert " - " not in title.inner_text()

    actions = page.locator(".doc-actions-left")
    assert actions.locator(":scope > .btn--primary").count() <= 1
    if state == "draft":
        assert actions.locator(":scope > .btn--primary").count() == 1
    if state == "void":
        assert actions.locator(":scope > .btn--primary").count() == 0
    menu = actions.locator(".doc-more")
    if menu.count():
        menu.locator("summary").first.click()
        items = menu.locator(".doc-more-menu > *")
        last = items.nth(items.count() - 1)
        if state == "issued" and menu.locator(".doc-more-menu summary.btn--danger").count():
            assert "btn--danger" in (last.locator("summary").first.get_attribute("class") or "")

    strip = page.locator(".doc-summary-strip")
    assert strip.count() == 1
    facts = strip.locator(".doc-summary-fact")
    assert facts.count() == _FACTS[doc_type]
    assert "doc-summary-fact--key" in facts.nth(facts.count() - 1).get_attribute("class")
    assert "--" not in [facts.nth(i).locator(".meta-value").inner_text().strip() for i in range(facts.count())]


def _stock_list(api, list_type: str, state: str, line: dict | None = None) -> str:
    lines = [line] if line else []
    r = api.post("/lists", json={"list_type": list_type, "status": "draft", "line_items": lines})
    assert r.status_code in {200, 201}, r.text
    list_id = r.json()["id"]
    if state == "issued":
        r = api.post(f"/lists/{list_id}/finalize", json={})
        assert r.status_code in {200, 201}, r.text
    return list_id


@pytest.mark.parametrize("state", ["draft", "issued"])
@pytest.mark.parametrize("list_type", ["transfer", "audit", "writeoff"])
def test_a_stock_list_has_the_shared_strip(page, ui_server, api, list_type, state):
    """INV-016, INV-034: a transfer, a stock count and a write-off show one strip (document number,
    issue date, From and To or Location, reference, items last and key); no fact shows twice, and the
    status shows once, as the chip beside the title."""
    line = {"name": "A", "quantity": 1, "sku": f"T-{uuid.uuid4().hex[:6]}"}
    list_id = _stock_list(api, list_type, state, line)
    page.goto(f"{ui_server}/lists/{list_id}", wait_until="domcontentloaded")
    page.locator("h1.page-title").wait_for(timeout=10000)
    strip = page.locator(".doc-summary-strip")
    assert strip.count() == 1
    facts = strip.locator(".doc-summary-fact")
    n = facts.count()
    assert n == (6 if list_type == "transfer" else 5)
    assert "doc-summary-fact--key" in facts.nth(n - 1).get_attribute("class")
    assert facts.nth(n - 1).locator(".meta-value").inner_text().strip() == "1"
    assert "--" not in [facts.nth(i).locator(".meta-value").inner_text().strip() for i in range(n)]
    labels = page.locator(".doc-summary-strip .meta-label, .doc-meta-bar .meta-label").all_inner_texts()
    norm = [l.strip().rstrip(":").lower() for l in labels]
    assert len(norm) == len(set(norm)), norm
    assert page.locator(".page-title .status-chip").count() == 1
    assert page.locator(".doc-detail .status-chip").count() == 0


@pytest.mark.parametrize("list_type", ["transfer", "audit"])
def test_a_scanned_line_counts_in_the_strip_without_a_reload(page, ui_server, api, list_type):
    """INV-034: the strip's item count follows the lines: a scan that adds a line redraws it."""
    sku = f"SC-{uuid.uuid4().hex[:6].upper()}"
    r = api.post("/items", json={"status": "available", "sku": sku, "name": sku, "sell_by": "piece", "quantity": 3})
    assert r.status_code in {200, 201}, r.text
    list_id = _stock_list(api, list_type, "draft")
    page.goto(f"{ui_server}/lists/{list_id}", wait_until="domcontentloaded")
    page.wait_for_selector("#scan-bar-input", timeout=8000)
    count = page.locator('.doc-summary-strip [data-mirror="line-count"]')
    assert count.inner_text().strip() == "0"
    page.evaluate("window.__noReload = 1")
    page.locator("#scan-bar-input").fill(sku)
    page.locator("#scan-bar-add").click()
    page.wait_for_selector(f'#line-body [data-name="sku"][value="{sku}"]', timeout=8000)
    page.wait_for_function("() => document.querySelector('.doc-summary-strip [data-mirror=\"line-count\"]').textContent.trim() === '1'",
                           timeout=8000)
    assert page.evaluate("window.__noReload") == 1
