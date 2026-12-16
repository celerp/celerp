# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A document accepted when it is written can post. Its taxes post by role (output tax on a sale or
a credit note, input tax on a bill, the tax a customer withholds on the whole document), and a role
whose taxes add up below zero cannot post: a positive rate on a discount line or an allowance larger
than what it sits beside gives that. Such a document is refused when it is written, at every door
that writes one (created, edited, converted from a list, imported, migrated, received as an
e-invoice), naming the tax and what to change, and nothing is kept. A negative group beside a larger
positive one on the same role adds up above zero and posts as before."""
import uuid
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from l10n_b_support import zz_company
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_money_support import ISSUE, SUPPLIER, code, codes, company, get, line, ok, patch_doc, post, roles

REFUSED = "documents.err_tax_role_negative"
RATE = 1.1  # a foreign document's conversion rate to the books' currency (USD)
# Each case's lines as (price, code names): the role's taxes add up above zero, to zero, below zero,
# or hold a negative group beside a larger positive one (control).
NETS = {
    "above": [(100.0, "v")],
    "zero": [(10.0, "v"), (-10.0, "v"), (100.0, "e")],
    "below": [(10.0, "v"), (-20.0, "v"), (100.0, "e")],
    "control": [(100.0, "v"), (-20.0, "r")],
}
WITHHELD = {
    "below": [(100.0, "v"), (-30.0, "v", "w"), (10.0, "e")],
    "control": [(100.0, "v", "w"), (-30.0, "v", "w")],
}
# The role a document type's tax posts to, and the sign its balance (debit less credit) carries.
ROLE = {"invoice": ("tax_output", -1), "credit_note": ("tax_output", 1), "bill": ("tax_input", 1)}


async def _codes(client, auth, side: str) -> dict:
    listed = ok(await client.get(f"/companies/me/{'purchasing' if side == 'purchase' else 'sales'}-taxes",
                                 headers=auth["headers"])) if side == "purchase" else []
    rows = [code("v", 12, side), code("r", 5, side), code("e", 0, side, "exempt")]
    if side == "sales":
        rows.append(code("w", 2, side, "withholding", withholding_point="document"))
    saved = await codes(client, auth, [*listed, *rows], side)
    return {name: row["id"] for name, row in saved.items()}


def _lines(rows: list[tuple], ids: dict) -> list[dict]:
    return [line(price, *(ids[n] for n in names)) for price, *names in rows]


def _body(doc_type: str, lines: list[dict], currency: str) -> dict:
    body = {"doc_type": doc_type, "issue_date": ISSUE, "line_items": lines, "currency": currency}
    if currency != "USD":
        body["conversion_rate"] = RATE
    if doc_type == "bill":
        body["contact_id"] = SUPPLIER
    return body


async def _docs(session, auth) -> list[dict]:
    from celerp.models.projections import Projection
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "doc"))).scalars().all()
    return [row.state for row in rows]


def _refused(r) -> None:
    assert r.status_code == 422, (r.status_code, r.text[:300])
    assert r.json()["detail"]["message_key"] == REFUSED, r.text[:300]


async def _posts(client, session, auth, doc_id: str, role: str, sign: int, figure: str = "tax") -> None:
    """Finalize answers 200 and the role's balance is the document's figure in the books' currency."""
    cur = await get(client, auth, doc_id)
    r = await post(client, auth, f"/docs/{doc_id}/finalize")
    assert r.status_code == 200, f"accepted when written, never posts: {r.text[:300]}"
    rate = float(cur.get("conversion_rate") or 1)
    expected = round(float(cur.get(figure) or 0) * rate, 2)
    assert abs(round((await roles(session, auth)).get(role, 0), 2) - sign * expected) <= 0.01, (
        role, await roles(session, auth), cur.get(figure))


@pytest.mark.parametrize("currency", ["USD", "EUR"])
@pytest.mark.parametrize("net", list(NETS))
@pytest.mark.parametrize("doc_type", list(ROLE))
async def test_a_written_document_posts_its_tax_on_each_role_or_is_refused(client, session, doc_type, net, currency):
    auth = await company(session, "USD")
    ids = await _codes(client, auth, "purchase" if doc_type == "bill" else "sales")
    r = await client.post("/docs", headers=auth["headers"], json=_body(doc_type, _lines(NETS[net], ids), currency))
    if net == "below":
        _refused(r)
        assert await _docs(session, auth) == []
        return
    assert r.status_code == 200, r.text[:300]
    await _posts(client, session, auth, r.json()["id"], *ROLE[doc_type])


@pytest.mark.parametrize("currency", ["USD", "EUR"])
@pytest.mark.parametrize("net", list(WITHHELD))
async def test_a_written_invoice_posts_the_tax_withheld_on_it_or_is_refused(client, session, net, currency):
    auth = await company(session, "USD")
    ids = await _codes(client, auth, "sales")
    r = await client.post("/docs", headers=auth["headers"], json=_body("invoice", _lines(WITHHELD[net], ids), currency))
    if net == "below":
        _refused(r)
        assert await _docs(session, auth) == []
        return
    assert r.status_code == 200, r.text[:300]
    await _posts(client, session, auth, r.json()["id"], "tax_withheld_credit", 1, "withheld")


@pytest.mark.parametrize("net", ["below", "control"])
async def test_an_edited_draft_whose_tax_adds_up_below_zero_is_refused(client, session, net):
    auth = await company(session, "USD")
    ids = await _codes(client, auth, "sales")
    r = await client.post("/docs", headers=auth["headers"], json=_body("invoice", _lines(NETS["above"], ids), "USD"))
    assert r.status_code == 200, r.text[:300]
    doc_id = r.json()["id"]
    before = await get(client, auth, doc_id)
    r = await patch_doc(client, auth, doc_id, "line_items", _lines(NETS[net], ids))
    if net == "below":
        _refused(r)
        after = await get(client, auth, doc_id)
        assert (after["tax"], after["line_items"]) == (before["tax"], before["line_items"])
        return
    assert r.status_code == 200, r.text[:300]
    await _posts(client, session, auth, doc_id, *ROLE["invoice"])


@pytest.mark.parametrize("net", ["below", "control"])
async def test_a_list_whose_tax_adds_up_below_zero_never_becomes_an_invoice(client, session, net):
    auth = await company(session, "USD")
    rates = {"v": 12.0, "r": 5.0}
    lines = [{"description": "Service", "quantity": 1, "unit_price": price,
              "taxes": [{"code": n, "rate": rates[n], "amount": round(price * rates[n] / 100, 2)} for n in names
                        if n in rates]} for price, *names in NETS[net]]
    made = await client.post("/lists", headers=auth["headers"], json={
        "list_type": "quotation", "currency": "USD", "line_items": lines})
    if made.status_code == 422:
        assert net == "below", made.text[:300]
        _refused(made)
        return
    assert made.status_code in (200, 201), made.text[:300]
    list_id = made.json().get("id") or made.json().get("entity_id")
    assert (await client.post(f"/lists/{list_id}/finalize", headers=auth["headers"])).status_code == 200
    r = await client.post(f"/lists/{list_id}/convert", headers=auth["headers"], json={"target_type": "invoice"})
    if net == "below":
        _refused(r)
        assert await _docs(session, auth) == []
        return
    assert r.status_code == 200, r.text[:300]
    await _posts(client, session, auth, r.json()["target_doc_id"], *ROLE["invoice"])


def _imported_line(price: float, amount: float | None) -> dict:
    taxes = [{"code": "VAT", "rate": 12.0, "amount": amount}] if amount is not None else []
    return {"description": "Service", "quantity": 1, "unit_price": price, "line_total": price, "taxes": taxes}


@pytest.mark.parametrize("door", ["single", "batch"])
@pytest.mark.parametrize("net", ["below", "control"])
async def test_an_imported_document_whose_tax_adds_up_below_zero_is_refused(client, session, zz_modules, door, net):
    auth = await zz_company(client, session, "zzPH", "USD")
    lines = ([_imported_line(10.0, 1.2), _imported_line(-20.0, -2.4), _imported_line(100.0, None)] if net == "below"
             else [_imported_line(100.0, 12.0), _imported_line(-20.0, -2.4)])
    tax = sum(t["amount"] for li in lines for t in li["taxes"])
    total = sum(li["line_total"] for li in lines) + tax
    rec = {"entity_id": f"doc:INV-IMP-{uuid.uuid4().hex[:6]}", "event_type": "doc.created", "source": "test",
           "idempotency_key": uuid.uuid4().hex,
           "data": {"doc_type": "invoice", "status": "draft", "currency": "USD", "issue_date": ISSUE,
                    "line_items": lines, "subtotal": total - tax, "tax": tax, "total": total,
                    "amount_outstanding": total}}
    if door == "batch":
        r = await client.post("/docs/import/batch", headers=auth["headers"], json={"records": [rec]})
        assert r.status_code == 200, r.text[:300]
        if net == "below":
            assert r.json()["created"] == 0 and REFUSED in r.text, r.text[:300]
    else:
        r = await client.post("/docs/import", headers=auth["headers"], json=rec)
        if net == "below":
            _refused(r)
    if net == "below":
        assert (await client.get(f"/docs/{rec['entity_id']}", headers=auth["headers"])).status_code == 404
        return
    assert r.status_code == 200, r.text[:300]
    await _posts(client, session, auth, rec["entity_id"], *ROLE["invoice"])


def _received(case: str):
    from test_einvoice_category_conservation import _invoice

    return {
        "allowance above its group": _invoice((("10.00", "S", 21), ("100.00", "E", 0)), allowances=(("20.00", "S", 21),)),
        "allowance in a group with no line": _invoice((("100.00", "E", 0),), allowances=(("20.00", "S", 21),)),
        "control: allowance above every line, inside its group": _invoice(
            (("10.00", "S", 21), ("5.00", "S", 21), ("100.00", "E", 0)), allowances=(("12.00", "S", 21),)),
        "control: allowance equal to its group": _invoice(
            (("10.00", "S", 21), ("100.00", "E", 0)), allowances=(("10.00", "S", 21),)),
        "control: zero-rate allowance above its group": _invoice(
            (("10.00", "Z", 0), ("100.00", "S", 21)), allowances=(("20.00", "Z", 0),)),
    }[case]


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize("case", ["allowance above its group", "allowance in a group with no line",
                                  "control: allowance above every line, inside its group",
                                  "control: allowance equal to its group",
                                  "control: zero-rate allowance above its group"])
async def test_a_received_e_invoice_whose_tax_adds_up_below_zero_is_refused_at_receipt(client, session, fmt, case):
    from test_einvoice_category_conservation import _book, _import, _written

    auth = await zz_company(client, session, "zzES", "EUR")
    r = await _import(client, auth, _written(fmt, _received(case)))
    if not case.startswith("control"):
        _refused(r)
        assert ok(await client.get("/docs/received", headers=auth["headers"]))["items"] == []
        return
    assert r.status_code == 302, r.text[:300]
    bill = await _book(client, auth, r.headers["location"].rsplit("/", 1)[-1])
    await _posts(client, session, auth, bill["id"], *ROLE["bill"])


def test_a_migrated_document_whose_tax_adds_up_below_zero_is_refused():
    from datetime import date
    from types import SimpleNamespace

    from celerp.importers.schema import CIFDocument, CIFLineItem, CIFLineTax
    from celerp_docs.migration_sink import DocImportRecord, _doc_record

    vat = {"name": "VAT", "tax_type": "purchase", "category": "standard", "versions": [{"rate": 12.0}]}

    def taxed(price: str, tax: str | None) -> CIFLineItem:
        return CIFLineItem(account_external_id="5000", description="Consulting", quantity=D("1"), unit_price=D(price),
                           total_price=D(price), taxes=[CIFLineTax(tax_code_external_id="t1", tax_account_external_id="2100", amount=D(tax))]
                           if tax else [])

    def migrated(lines: list[CIFLineItem]):
        tax = sum((t.amount for li in lines for t in li.taxes), D(0))
        total = sum((li.total_price for li in lines), D(0)) + tax
        record = CIFDocument(
            source_system="odoo", source_type="Bill", source_external_id="bill-1", doc_type="bill",
            status="awaiting_payment", ref="BILL-1", issue_date="2024-03-04", total=total, tax_total=tax,
            amount_paid=D("0"), amount_outstanding=total, line_items=lines)
        context = SimpleNamespace(run_id=uuid.uuid4(), company_id=uuid.uuid4(), idempotency_key=lambda r, op: f"k:{op}")
        return _doc_record(context, record, "USD", {}, {}, {}, {"5000": "5000", "2100": "2100"}, {"t1": vat}, date(2024, 3, 4), {})

    assert isinstance(migrated([taxed("100.00", "12.00"), taxed("-20.00", "-2.40")]), DocImportRecord)
    refused = migrated([taxed("10.00", "1.20"), taxed("-20.00", "-2.40"), taxed("100.00", None)])
    assert isinstance(refused, dict) and refused["message_key"] == REFUSED, refused
