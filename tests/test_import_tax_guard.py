# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A document import writes taxes under the same rules as a document made in the app: a tax below
zero is refused, and so is a tax with no code that sets what only a tax code decides (its own
account). The single import answers 422 as creating the document does and the batch import refuses that
record with the same refusal; nothing is stored and nothing is posted."""
import uuid

import pytest

from l10n_b_support import zz_company
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_money_support import ISSUE

BANK = "1111"
NEGATIVE = {"code": "Old WHT", "rate": -3.0, "amount": -3.0}
OWN_ACCOUNT = {"code": "VAT", "rate": 7.0, "amount": 7.0, "account": BANK}


def _line(tax: dict) -> dict:
    return {"description": "Consulting", "quantity": 1, "unit_price": 100.0, "line_total": 100.0, "taxes": [tax]}


def _sent(tax: dict) -> dict:
    total = 100.0 + tax["amount"]
    return {"doc_type": "invoice", "status": "sent", "currency": "USD", "issue_date": ISSUE,
            "line_items": [_line(tax)], "subtotal": 100.0, "tax": tax["amount"], "total": total,
            "amount_outstanding": total}


async def _import(client, auth, data: dict, door: str):
    rec = {"entity_id": f"doc:INV-IMP-{uuid.uuid4().hex[:6]}", "event_type": "doc.created", "data": data,
           "source": "test", "idempotency_key": uuid.uuid4().hex}
    if door == "batch":
        r = await client.post("/docs/import/batch", headers=auth["headers"], json={"records": [rec]})
    else:
        r = await client.post("/docs/import", headers=auth["headers"], json=rec)
    return rec["entity_id"], r


async def _credited(session, auth, account: str) -> float:
    from celerp.services.ledger_rows import journal_rows
    return sum(float(entry.get("credit") or 0) for _, state, _ in await journal_rows(session, auth["company_id"])
               for entry in state.get("entries") or () if entry.get("account") == account)


@pytest.mark.parametrize("door", ["single", "batch"])
@pytest.mark.parametrize("tax, key", [(NEGATIVE, "documents.err_tax_negative"),
                                      (OWN_ACCOUNT, "documents.err_tax_needs_code")])
async def test_import_refuses_the_taxes_create_refuses(client, session, zz_modules, door, tax, key):
    auth = await zz_company(client, session, "zzPH", "USD")
    made = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "currency": "USD", "issue_date": ISSUE, "line_items": [_line(tax)]})
    assert made.status_code == 422 and key in made.text, made.text[:300]

    doc_id, r = await _import(client, auth, _sent(tax), door)
    if door == "batch":
        # The batch answers per record: this one is refused with the same refusal, none is created.
        body = r.json()
        assert r.status_code == 200 and body["created"] == 0 and len(body["errors"]) == 1, r.text[:300]
        assert key in r.text, r.text
    else:
        assert r.status_code == 422 and key in r.text, (r.status_code, r.text[:300])
    assert (await client.get(f"/docs/{doc_id}", headers=auth["headers"])).status_code == 404
    assert await _credited(session, auth, BANK) == 0


async def test_import_of_a_draft_priced_from_its_lines_refuses_a_negative_rate(client, session, zz_modules):
    """A draft with no totals is priced from its lines; a tax-inclusive line at -100% has no price."""
    auth = await zz_company(client, session, "zzPH", "USD")
    data = {"doc_type": "invoice", "status": "draft", "currency": "USD", "issue_date": ISSUE,
            "prices_include_tax": True, "line_items": [_line({"code": "Old WHT", "rate": -100.0})]}
    _, r = await _import(client, auth, data, "single")
    assert r.status_code == 422 and "documents.err_tax_negative" in r.text, (r.status_code, r.text[:300])


@pytest.mark.parametrize("held", [{"tax": -3.0}, {"line_tax": NEGATIVE}])
async def test_a_list_turned_into_an_invoice_carries_no_tax_below_zero(client, session, zz_modules, held):
    """A list is turned into a document by the same rule: a tax below zero never reaches the invoice."""
    auth = await zz_company(client, session, "zzPH", "USD")
    line = _line(held["line_tax"]) if "line_tax" in held else {**_line(NEGATIVE), "taxes": []}
    made = await client.post("/lists", headers=auth["headers"], json={
        "list_type": "quotation", "currency": "USD", "line_items": [line], "tax": held.get("tax", 0)})
    if made.status_code == 422:
        assert "documents.err_tax_negative" in made.text, made.text[:300]
        return
    assert made.status_code in (200, 201), made.text[:300]
    list_id = made.json().get("id") or made.json().get("entity_id")
    done = await client.post(f"/lists/{list_id}/finalize", headers=auth["headers"])
    assert done.status_code == 200, done.text[:300]
    r = await client.post(f"/lists/{list_id}/convert", headers=auth["headers"], json={"target_type": "invoice"})
    assert r.status_code == 422 and "documents.err_tax_negative" in r.text, (r.status_code, r.text[:400])


def test_a_migrated_document_with_a_tax_below_zero_is_refused():
    """The migration sink writes a document's taxes under the same rule: a source document
    whose tax is below zero with no tax code giving it a rate is refused for that record."""
    from datetime import date
    from decimal import Decimal
    from types import SimpleNamespace

    from celerp.importers.schema import CIFDocument, CIFLineItem
    from celerp_docs.migration_sink import DocImportRecord, _doc_record

    def migrated(tax: str, total: str):
        record = CIFDocument(
            source_system="odoo", source_type="Bill", source_external_id="bill-1", doc_type="bill",
            status="awaiting_payment", ref="BILL-1", issue_date="2024-03-04", total=Decimal(total),
            tax_total=Decimal(tax), amount_paid=Decimal("0"), amount_outstanding=Decimal(total),
            line_items=[CIFLineItem(account_external_id="5000", description="Consulting", quantity=Decimal("1"),
                                    unit_price=Decimal("100.00"), total_price=Decimal("100.00"))])
        context = SimpleNamespace(run_id=uuid.uuid4(), company_id=uuid.uuid4(),
                                  idempotency_key=lambda r, op: f"k:{op}")
        return _doc_record(context, record, "USD", {}, {}, {}, {"5000": "5000"}, {}, date(2024, 3, 4), {})

    assert isinstance(migrated("7.00", "107.00"), DocImportRecord)
    refused = migrated("-3.00", "97.00")
    assert isinstance(refused, dict) and refused["message_key"] == "documents.err_tax_negative", refused
