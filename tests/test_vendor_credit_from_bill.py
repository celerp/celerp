"""A vendor credit memo made from a bill page credits what the bill charged, and a bill offers
Receive Goods only while the server takes goods in on it."""
from __future__ import annotations

import pytest

from test_credit_memo_from_invoice import _doc, _issue
from test_helpers import default_location_id
from test_list_old_rule_total_ui import _browser, _token
from test_money_stock_and_contact_invariants import _account_net
from test_receipt_undo_status import _owner, _receives_on_drafts

pytestmark = pytest.mark.asyncio

_VAT = {"code": "VAT", "rate": 7.0, "order": 1, "is_compound": False, "label": "VAT"}
_GOODS = {"sku": "VC-GOODS", "name": "Goods", "quantity": 1, "unit_price": 100.0, "receive_as": "stock"}
_FEE = {"description": "Courier", "quantity": 1, "unit_price": 100.0, "receive_as": "expense"}


async def _bill(client, auth, lines: list[dict], **fields) -> str:
    r = await client.post("/crm/contacts", headers=auth["headers"], json={
        "name": "Supplier", "contact_type": "vendor"})
    assert r.status_code == 200, r.text
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "bill", "contact_id": r.json()["id"], "line_items": [dict(li) for li in lines], **fields})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _credit_from(client, auth, bill: str) -> str:
    async with _browser(_token(auth)) as ui:
        r = await ui.post(f"/docs/{bill}/action/create-supplier-credit-note")
    assert "HX-Redirect" in r.headers, (r.status_code, r.headers)
    return r.headers["HX-Redirect"].rsplit("/", 1)[-1]


@pytest.mark.parametrize("lines, fields, credit, owed", [
    ([_GOODS, _FEE], {"discount": 10.0, "discount_type": "percentage"}, 90.0, 90.0),
    ([_GOODS, _FEE], {"discount": 20.0, "discount_type": "flat"}, 90.0, 90.0),
    ([_GOODS, _FEE], {"discount": 10.0, "discount_type": "percentage", "doc_taxes": [_VAT]}, 96.3, 96.3),
    ([_GOODS, {**_FEE, "taxes": [_VAT]}], {}, 107.0, 100.0),
    ([{**_GOODS, "taxes": [_VAT]}, {**_FEE, "unit_price": 107.0, "taxes": [_VAT]}],
     {"prices_include_tax": True, "discount": 10.0, "discount_type": "percentage"}, 96.3, 90.0),
    ([_GOODS, _FEE], {"tax": 14.0}, 107.0, 107.0),
    ([_GOODS, _FEE, {"description": "Allowance", "quantity": 1, "unit_price": -20.0, "receive_as": "expense"}],
     {}, 90.0, 90.0),
], ids=["percent discount", "flat discount", "discount and tax", "tax on the charge", "tax-inclusive prices",
        "tax with no rate", "allowance line"])
async def test_vendor_credit_copies_discounted_charge_share(client, session, auth, lines, fields, credit, owed):
    """The memo starts at what the bill charged for the expense, its share of the discount off and
    its tax on; issued, it leaves the bill owing the goods and the expense at nothing."""
    bill = await _bill(client, auth, lines, **fields)
    issued = await _issue(client, auth, bill)
    assert issued["total"] == pytest.approx(credit + owed), issued
    note = await _credit_from(client, auth, bill)
    draft = await _doc(client, auth, note)
    assert (draft["status"], draft["total"]) == ("draft", credit), draft
    assert [li.get("description") for li in draft["line_items"]] == ["Courier"]
    await _issue(client, auth, note)
    assert (await _doc(client, auth, bill))["amount_outstanding"] == owed
    assert float(await _account_net(session, auth["company_id"], "2110")) == -owed


_ALLOWANCE = {"description": "Allowance", "quantity": 1, "unit_price": -3.33, "receive_as": "expense"}


@pytest.mark.parametrize("lines, fields, total", [
    ([{**_FEE, "unit_price": 107.0}], {"prices_include_tax": True, "doc_taxes": [_VAT]}, 107.0),
    ([{**_FEE, "unit_price": 107.0}], {"prices_include_tax": True, "tax_rate": 7.0}, 107.0),
    ([{**_FEE, "taxes": [_VAT]}, _ALLOWANCE], {}, 103.67),
    ([{**_FEE, "quantity": 0.5, "unit_price": 99.99, "taxes": [_VAT]}],
     {"prices_include_tax": True, "discount": 5.0, "discount_type": "percentage"}, 47.5),
    ([{**_FEE, "unit_price": 4.0}], {"tax": 4.56, "discount": 4.44, "discount_type": "flat"}, 4.56),
], ids=["inclusive document tax", "inclusive rate", "untaxed allowance", "rounding", "flat tax past the discount"])
async def test_vendor_credit_of_a_bill_of_charges_credits_it_whole(client, session, auth, lines, fields, total):
    bill = await _bill(client, auth, lines, **fields)
    assert (await _issue(client, auth, bill))["total"] == total
    note = await _credit_from(client, auth, bill)
    assert (await _doc(client, auth, note))["total"] == total
    await _issue(client, auth, note)
    assert (await _doc(client, auth, bill))["amount_outstanding"] == 0
    for account in ("2110", "1150", "6950"):
        assert float(await _account_net(session, auth["company_id"], account)) == 0, account


@pytest.mark.parametrize("fields, credit", [
    ({"prices_include_tax": True, "doc_taxes": [_VAT]}, 107.0),
    ({"prices_include_tax": True, "tax_rate": 7.0, "discount": 10.0, "discount_type": "percentage"}, 96.3),
], ids=["document tax", "rate and discount"])
async def test_vendor_credit_beside_goods_holds_the_charges_included_tax(client, auth, fields, credit):
    lines = [{**_GOODS, "unit_price": 107.0}, {**_FEE, "unit_price": 107.0}]
    bill = await _bill(client, auth, lines, **fields)
    assert (await _issue(client, auth, bill))["total"] == 2 * credit
    note = await _doc(client, auth, await _credit_from(client, auth, bill))
    assert note["total"] == credit
    assert [li["description"] for li in note["line_items"]] == ["Courier"]


async def test_vendor_credit_beside_goods_leaves_taxed_shipping_out(client, auth):
    lines = [{**_GOODS, "taxes": [_VAT]}, {**_FEE, "taxes": [_VAT]}]
    bill = await _bill(client, auth, lines, shipping=10.0, shipping_taxes=[_VAT])
    assert (await _issue(client, auth, bill))["total"] == 224.7
    assert (await _doc(client, auth, await _credit_from(client, auth, bill)))["total"] == 107.0


async def test_unissued_bill_with_goods_in_has_no_receive_action(client, monkeypatch):
    """A bill an earlier release received goods on before it was issued takes no more goods until
    it is issued, so its page does not offer to; the goods in can still go back."""
    auth = {"headers": await _owner(client)}
    bill = await _bill(client, auth, [{**_GOODS, "quantity": 5}])
    loc = await default_location_id(client, auth["headers"])
    body = {"location_id": loc, "received_items": [
        {"po_line_index": 0, "sku": "VC-GOODS", "name": "Goods", "quantity_received": 2, "receive_as": "stock"}]}
    with monkeypatch.context() as earlier:
        _receives_on_drafts(earlier)
        r = await client.post(f"/docs/{bill}/receive", headers=auth["headers"], json=body)
        assert r.status_code == 200, r.text
    state = await _doc(client, auth, bill)
    assert (state["status"], state["pre_receipt_status"]) == ("partially_received", "draft")
    r = await client.post(f"/docs/{bill}/receive", headers=auth["headers"], json=body)
    assert (r.status_code, r.json()["detail"]["message_key"]) == (409, "docs.receive_draft_bill")
    async with _browser(_token(auth)) as ui:
        page = (await ui.get(f"/docs/{bill}")).text
    assert 'data-line-action="li-fulfill"' not in page and 'value="li-fulfill"' not in page
    assert 'data-line-action="li-revert"' in page and 'value="li-revert"' in page


async def test_issued_bill_offers_receive_goods(client, auth):
    bill = await _bill(client, auth, [{**_GOODS, "quantity": 5}])
    await _issue(client, auth, bill)
    async with _browser(_token(auth)) as ui:
        page = (await ui.get(f"/docs/{bill}")).text
    assert 'data-line-action="li-fulfill"' in page and 'value="li-fulfill"' in page
