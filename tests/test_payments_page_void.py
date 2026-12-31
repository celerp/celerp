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


@pytest.mark.parametrize("action, data", [
    ("refund", {"payment_index": "0", "amount": "1.00", "payment_date": "2026-03-03"}),
    ("delete-payment", {"payment_index": "0"}),
])
async def test_a_refund_or_return_taken_on_the_payments_page_stays_on_the_page(owner_ui, action, data):
    doc_id = await _paid_invoice(owner_ui.api)
    r = await owner_ui.post(f"/docs/{doc_id}/{action}", data=data,
                            headers={"HX-Request": "true", "HX-Current-URL": f"http://testserver{PAGE}"})
    assert r.status_code == 204, r.text
    assert r.headers["HX-Redirect"] == PAGE


async def test_the_voided_tab_lists_only_voided_payments(owner_ui):
    voided, standing = await _paid_invoice(owner_ui.api), await _paid_invoice(owner_ui.api)
    r = await owner_ui.post(f"/docs/{voided}/void-payment", data={"payment_index": "0"},
                            headers={"HX-Request": "true", "HX-Current-URL": f"http://testserver{PAGE}"})
    assert r.status_code == 204, r.text

    page = (await owner_ui.get("/payments?tab=voided&preset=all")).text
    assert "badge--void" in page
    assert _void_forms(page, standing) == [], "a standing payment was listed under Voided"
    assert len(_void_forms((await owner_ui.get(PAGE)).text, standing)) == 1


async def test_the_invoice_tab_shows_a_voided_payment_with_its_reason_and_a_refunded_one_without_refund(owner_ui):
    """The invoice's Payments tab uses the same action cell: a voided payment carries only its badge
    (the reason on hover); a payment refunded in full can still be voided but not refunded again."""
    voided, refunded = await _paid_invoice(owner_ui.api), await _paid_invoice(owner_ui.api)
    here = {"HX-Request": "true", "HX-Current-URL": "http://testserver/docs"}
    assert (await owner_ui.post(f"/docs/{voided}/void-payment", headers=here,
                                data={"payment_index": "0", "void_reason": "Entered twice"})).status_code == 204
    assert (await owner_ui.post(f"/docs/{refunded}/refund", headers=here, data={
        "payment_index": "0", "amount": "3.50", "payment_date": "2026-03-03"})).status_code == 204

    page = await owner_ui.get(f"/docs/{voided}")
    assert page.status_code == 200, page.text
    assert _void_forms(page.text, voided) == [] and 'title="Entered twice"' in page.text

    page = await owner_ui.get(f"/docs/{refunded}")
    assert page.status_code == 200, page.text
    assert len(_void_forms(page.text, refunded)) == 1
    assert f'hx-post="/docs/{refunded}/refund"' not in page.text


async def test_an_unmatched_payment_offers_return_and_a_viewer_gets_an_empty_cell():
    """A payment recorded from the unmatched list is offered back to it, not voided or refunded; a
    viewer's row still has its action cell, empty, so the columns line up."""
    from fasthtml.common import to_xml

    from ui.routes.documents import _payment_actions

    p = {"index": 0, "amount": 3.5, "status": "active", "method": "bank_transfer", "unmatched": True}
    cell = to_xml(_payment_actions("doc:x", p, "USD", True, "2026-03-03"))
    assert 'hx-post="/docs/doc:x/delete-payment"' in cell and "void-payment" not in cell and "/refund" not in cell
    assert to_xml(_payment_actions("doc:x", p | {"unmatched": False}, "USD", False, "2026-03-03")).strip() == "<td></td>"
