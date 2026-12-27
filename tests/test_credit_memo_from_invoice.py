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
