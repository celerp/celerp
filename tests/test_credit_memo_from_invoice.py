"""A credit memo made from an invoice page: only for an invoice that was issued, and starting at
the invoice's own total."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from celerp.models.projections import Projection
from test_list_old_rule_total_ui import _browser, _token, _toast

pytestmark = pytest.mark.asyncio

_LINE = {"name": "Advice", "sell_by": "service", "quantity": 1, "unit_price": 100.0, "line_total": 100.0}
_VAT = [{"code": "VAT", "rate": 7.0}]


async def _draft(client, auth, **fields) -> str:
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "line_items": [dict(_LINE)], "total": 100.0, **fields})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _issue(client, auth, doc: str) -> dict:
    r = await client.post(f"/docs/{doc}/finalize", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    return await _doc(client, auth, doc)


async def _doc(client, auth, doc: str) -> dict:
    return (await client.get(f"/docs/{doc}", headers=auth["headers"])).json()


async def _notes(session, auth) -> list:
    session.expire_all()
    return [d for d in (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "doc"))).scalars()
        if d.state.get("doc_type") == "credit_note"]


async def test_sent_unissued_proforma_cannot_be_credited(client, session, auth):
    """A pro forma that was sent before it was issued has nothing to credit: its page offers no
    credit memo and the server refuses one with the reason. Once issued, both work."""
    inv = await _draft(client, auth)
    assert (await client.post(f"/docs/{inv}/send", headers=auth["headers"], json={})).status_code == 200
    before = await _doc(client, auth, inv)
    assert before["status"] == "sent" and before["ref_id"].startswith("PF")
    action = f"/docs/{inv}/action/create-credit-note"
    async with _browser(_token(auth)) as ui:
        assert action not in (await ui.get(f"/docs/{inv}")).text
        refused = _toast(await ui.post(action))
        assert before["ref_id"] in refused["message"] and "Issue the invoice first" in refused["message"], refused
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "credit_note", "original_doc_id": inv, "line_items": [dict(_LINE)], "total": 100.0})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "credit_note.original_sent_not_issued", r.text
    assert await _notes(session, auth) == []
    assert (await _doc(client, auth, inv))["amount_outstanding"] == before["amount_outstanding"]

    await _issue(client, auth, inv)
    assert (await client.post(f"/docs/{inv}/send", headers=auth["headers"], json={})).status_code == 200
    async with _browser(_token(auth)) as ui:
        assert action in (await ui.get(f"/docs/{inv}")).text
        assert "HX-Redirect" in (await ui.post(action)).headers


@pytest.mark.parametrize("fields, total", [
    ({"discount": 10.0, "discount_type": "percentage"}, 90.0),
    ({"discount": 15.0, "discount_type": "flat"}, 85.0),
    ({"shipping": 20.0, "shipping_taxes": []}, 120.0),
    ({"prices_include_tax": True, "line_items": [{**_LINE, "taxes": _VAT}]}, 100.0),
], ids=["percent discount", "flat discount", "shipping", "tax-inclusive prices"])
async def test_a_credit_memo_starts_at_the_total_of_its_invoice(client, session, auth, fields, total):
    """The memo made from an unpaid invoice is a draft at the invoice's total, tax included, and
    issuing it leaves nothing to pay."""
    inv = await _draft(client, auth, **fields)
    issued = await _issue(client, auth, inv)
    assert issued["total"] == total, issued
    async with _browser(_token(auth)) as ui:
        r = await ui.post(f"/docs/{inv}/action/create-credit-note")
    assert "HX-Redirect" in r.headers, r.headers
    [note] = await _notes(session, auth)
    assert (note.state["status"], note.state["total"], note.state["tax"]) == ("draft", total, issued["tax"])
    await _issue(client, auth, note.entity_id)
    assert (await _doc(client, auth, inv))["amount_outstanding"] == 0.0


async def _sales(client, auth) -> tuple[float, float, float]:
    r = await client.get("/dashboard/kpis", headers=auth["headers"])
    assert r.status_code == 200, r.text
    sales = r.json()["sales"]
    return float(sales["revenue_mtd"]), float(sales["revenue_ytd"]), float(sales["revenue_trend"][-1]["total"])


async def _credit(client, auth, inv: str, amount: float, **fields) -> str:
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "credit_note", "original_doc_id": inv, "total": amount,
        "line_items": [{**_LINE, "unit_price": amount, "line_total": amount}], **fields})
    assert r.status_code == 200, r.text
    await _issue(client, auth, r.json()["id"])
    return r.json()["id"]


async def test_sending_issued_documents_preserves_revenue_and_credit_state(client, session, auth):
    """Sending an issued invoice or credit memo changes neither the revenue nor how the memo's
    credit reads; a pro forma sent before it is issued is no revenue."""
    from ui.components.table import doc_status_shown

    async def send(doc: str) -> dict:
        assert (await client.post(f"/docs/{doc}/send", headers=auth["headers"], json={})).status_code == 200
        return await _doc(client, auth, doc)

    inv = await _draft(client, auth)
    await send(inv)
    assert await _sales(client, auth) == (0.0, 0.0, 0.0)
    await _issue(client, auth, inv)
    await send(inv)
    assert await _sales(client, auth) == (100.0, 100.0, 100.0)
    paid = await client.post(f"/docs/{inv}/payment", headers=auth["headers"], json={
        "amount": 100.0, "payment_date": "2026-10-09", "bank_account": "1111"})
    assert paid.status_code == 200, paid.text
    memo = await _credit(client, auth, inv, 30.0)
    assert await _sales(client, auth) == (70.0, 70.0, 70.0)
    assert doc_status_shown(await _doc(client, auth, memo)) == "open"
    assert doc_status_shown(await send(memo)) == "open"
    assert await _sales(client, auth) == (70.0, 70.0, 70.0)
    refund = await client.post(f"/docs/{memo}/cn-refund", headers=auth["headers"], json={
        "amount": 30.0, "date": "2026-10-09", "bank_account": "1111"})
    assert refund.status_code == 200, refund.text
    assert doc_status_shown(await send(memo)) == "refunded"


async def test_dashboard_revenue_converts_invoice_and_credit_at_document_rates(client, session, auth):
    """An invoice of EUR 100 and its credit memo of EUR 30, both at 1.20, are revenue of USD 84."""
    inv = await _draft(client, auth, currency="EUR", conversion_rate=1.2)
    await _issue(client, auth, inv)
    await _credit(client, auth, inv, 30.0, currency="EUR", conversion_rate=1.2)
    assert await _sales(client, auth) == (84.0, 84.0, 84.0)


async def test_a_document_with_no_rate_is_left_out_of_revenue_and_the_dashboard_says_so(client, session, auth):
    """A foreign invoice whose rate is not known is never added as company currency: revenue
    leaves it out and the dashboard counts it."""
    from sqlalchemy.orm.attributes import flag_modified

    await _issue(client, auth, await _draft(client, auth))
    inv = await _draft(client, auth, currency="EUR", conversion_rate=1.2)
    await _issue(client, auth, inv)
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": inv})
    row.state = {k: v for k, v in row.state.items() if k != "conversion_rate"}
    flag_modified(row, "state")
    await session.commit()
    assert await _sales(client, auth) == (100.0, 100.0, 100.0)
    async with _browser(_token(auth)) as ui:
        page = (await ui.get("/dashboard")).text
    assert "1 not in the totals (no exchange rate or amount)" in page


async def test_tax_inclusive_invoice_with_taxed_shipping_is_credited_whole(client, session):
    """A tax on shipping is added to it even where the prices hold theirs, so the memo made from the
    invoice carries it as the invoice does, issues and leaves nothing owed."""
    from tax_money_support import code, codes, company, contact

    auth = await company(session, "USD")
    vat = (await codes(client, auth, [code("VAT", 7)]))["VAT"]
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "contact_id": await contact(client, auth, "Customer", "customer"),
        "prices_include_tax": True, "shipping": 10.0, "line_items": [
            {"description": "Advice", "quantity": 1, "unit_price": 107.0, "taxes": [{"code_id": vat["id"]}]}]})
    assert r.status_code == 200, r.text
    inv = r.json()["id"]
    assert (await _issue(client, auth, inv))["total"] == 117.7
    async with _browser(_token(auth)) as ui:
        made = await ui.post(f"/docs/{inv}/action/create-credit-note")
    assert "HX-Redirect" in made.headers, made.headers
    memo = made.headers["HX-Redirect"].rsplit("/", 1)[-1]
    assert (await _doc(client, auth, memo))["total"] == 117.7
    await _issue(client, auth, memo)
    assert (await _doc(client, auth, inv))["amount_outstanding"] == 0
