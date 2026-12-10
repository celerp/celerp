"""A document of a governed type is issued only through the check before issuing: every other
entry point that could leave one issued is refused, and the document stays as it was."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from l10n_b_support import zz_company
from l10n_c_support import data_dir, first_location, governed  # noqa: F401 (fixture)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from migration_support import maker, real_client, real_engine  # noqa: F401 (fixture)
from tax_money_support import doc, get, line, post

pytestmark = pytest.mark.usefixtures("zz_modules", "data_dir")


async def _send_a_draft(client, auth, loc) -> None:
    doc_id = await doc(client, auth, "invoice", [line(100.0)], from_location_id=loc)
    r = await post(client, auth, f"/docs/{doc_id}/send", {"sent_via": "manual"})
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "compliance.issue_unchecked", r.text
    assert (await get(client, auth, doc_id))["status"] == "draft"


async def _shopify_order(client, auth, loc) -> None:
    from celerp.connectors.upsert import upsert_order_from_shopify
    await upsert_order_from_shopify(str(auth["company_id"]), {
        "id": 9001, "name": "#9001", "financial_status": "pending", "currency": "USD", "total_price": "100.00",
        "line_items": [{"title": "Service", "quantity": 1, "price": "100.00"}]})


async def _quickbooks_invoice(client, auth, loc) -> None:
    from celerp.connectors.upsert import upsert_invoice_from_quickbooks
    await upsert_invoice_from_quickbooks(str(auth["company_id"]), {
        "Id": "qb-9001", "DocNumber": "QB-9001", "TotalAmt": 100, "Balance": 100, "CurrencyRef": {"value": "USD"},
        "Line": [{"DetailType": "SalesItemLineDetail", "Amount": 100, "Description": "Service",
                  "SalesItemLineDetail": {"Qty": 1, "UnitPrice": 100}}]})


async def _xero_invoice(client, auth, loc) -> None:
    from celerp.connectors.upsert import upsert_invoice_from_xero
    await upsert_invoice_from_xero(str(auth["company_id"]), {
        "InvoiceID": "xero-9001", "Type": "ACCREC", "InvoiceNumber": "XR-9001", "Status": "AUTHORISED",
        "Total": 100, "AmountDue": 100, "CurrencyCode": "USD", "Contact": {"ContactID": "c-1"},
        "LineItems": [{"Description": "Service", "Quantity": 1.0, "UnitAmount": 100.0, "LineAmount": 100.0}]})


async def _import_as_issued(client, auth, loc) -> None:
    r = await post(client, auth, "/docs/import", {
        "entity_id": f"doc:{uuid.uuid4().hex[:8]}", "event_type": "doc.created", "source": "import",
        "idempotency_key": uuid.uuid4().hex,
        "data": {"doc_type": "invoice", "status": "final", "ref_id": "IMP-9001", "issue_date": "2026-09-10",
                 "currency": "USD", "total": 100.0, "line_items": [line(100.0)]}})
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "compliance.issue_import_draft", r.text


ENTRIES = {"send_a_draft": _send_a_draft, "shopify_order": _shopify_order, "quickbooks_invoice": _quickbooks_invoice,
           "xero_invoice": _xero_invoice, "import_as_issued": _import_as_issued}


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", sorted(ENTRIES))
async def test_governed_type_is_issued_only_through_the_check_before_issuing(real_client, real_engine, entry):
    """Sending a draft, a shop order, an invoice synchronized from an accounting system and an
    import as issued leave no invoice issued in a governed company: each is refused."""
    from fastapi import HTTPException

    from celerp.models.projections import Projection
    async with maker(real_engine)() as s:
        auth = await zz_company(real_client, s, "zzPH")
    await governed(real_client, auth, "zzPH")
    loc = await first_location(real_client, auth)

    refused = None
    try:
        await ENTRIES[entry](real_client, auth, loc)
    except HTTPException as e:
        refused = e
    assert entry in ("send_a_draft", "import_as_issued") or (
        refused is not None and refused.status_code == 409
        and refused.detail["message_key"] == "compliance.issue_unchecked"), refused

    async with maker(real_engine)() as s:
        rows = (await s.execute(select(Projection).where(
            Projection.company_id == auth["company_id"], Projection.entity_type == "doc"))).scalars().all()
    unchecked = [(r.entity_id, r.state.get("status")) for r in rows
                 if r.state.get("doc_type") in ("invoice", "credit_note")
                 and r.state.get("status") not in ("draft", "void") and not r.state.get("legal_facts")]
    assert unchecked == []
