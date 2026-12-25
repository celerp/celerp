# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The Payments page offers the same row actions as the document's Payments tab.

Initial conditions: a newly registered company signed in to the UI (owner_ui), one finalized
invoice with one bank payment. The Payments page row for that payment carries the void form the
invoice tab carries; voiding from the Payments page keeps the user on the Payments page, and the
voided row offers no action."""
from __future__ import annotations

import re

import pytest

pytestmark = pytest.mark.asyncio

PAGE = "/payments?tab=all&preset=all"


async def _paid_invoice(api) -> str:
    r = await api.post("/docs", json={
        "doc_type": "invoice", "line_items": [{"name": "Service", "quantity": 1, "unit_price": 3.5}], "total": 3.5})
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    assert (await api.post(f"/docs/{doc_id}/finalize")).status_code == 200
    r = await api.post(f"/docs/{doc_id}/payment", json={
        "amount": 3.5, "payment_date": "2026-03-02", "bank_account": "1111"})
    assert r.status_code == 200, r.text
    return doc_id


def _void_forms(html: str, doc_id: str) -> list[str]:
    return re.findall(rf'<form[^>]*hx-post="/docs/{re.escape(doc_id)}/void-payment"[^>]*>.*?</form>', html, re.S)


async def test_the_payments_page_voids_a_payment_and_stays_on_the_page(owner_ui):
    doc_id = await _paid_invoice(owner_ui.api)

    page = (await owner_ui.get(PAGE)).text
    forms = _void_forms(page, doc_id)
    assert len(forms) == 1, "the Payments page row had no void action"
    assert 'name="payment_index" value="0"' in forms[0] and 'name="void_reason"' in forms[0]

    r = await owner_ui.post(f"/docs/{doc_id}/void-payment",
                            data={"payment_index": "0", "void_reason": "Entered twice"},
                            headers={"HX-Request": "true", "HX-Current-URL": f"http://testserver{PAGE}"})
    assert r.status_code == 204, r.text
    assert r.headers["HX-Redirect"] == PAGE

    page = (await owner_ui.get(PAGE)).text
    assert _void_forms(page, doc_id) == []
    assert "badge--void" in page


async def test_voiding_from_the_invoice_still_returns_to_the_invoice(owner_ui):
    doc_id = await _paid_invoice(owner_ui.api)
    r = await owner_ui.post(f"/docs/{doc_id}/void-payment", data={"payment_index": "0"},
                            headers={"HX-Request": "true", "HX-Current-URL": f"http://testserver/docs/{doc_id}"})
    assert r.status_code == 204, r.text
    assert r.headers["HX-Redirect"] == f"/docs/{doc_id}"
