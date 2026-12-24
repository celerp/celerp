# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Goods sent back to the supplier take their share of everything the bill charged for them.

A return credits the bill for the goods at what the bill charged after its discount, plus
the tax the bill booked on them, so once every good has gone back the bill owes nothing for
them and accounts payable and input tax hold nothing for it. Freight the goods carried, the
bill's shipping among it, is a cost of goods that are gone: it is expensed, and the bill still
owes it.
"""
from __future__ import annotations

import uuid
from decimal import Decimal as D

import pytest

from stock_books import assert_settled
from test_cost_restatement import _state
from test_money_stock_and_contact_invariants import _account_net
from test_receipt_accounting import _doc, _finalize, _receive, _return

_VAT = {"doc_taxes": [{"code": "VAT", "rate": 7.0, "order": 1, "is_compound": False, "label": "VAT"}]}


async def _books(session, auth, *codes: str) -> dict[str, float]:
    return {c: round(await _account_net(session, auth["company_id"], c), 2) for c in codes}


async def _bill(client, session, auth, lines: list[dict], *, from_order: bool = False, **extra):
    doc = await _doc(client, auth, "purchase_order" if from_order else "bill", lines, **extra)
    if not from_order:
        await _finalize(client, auth, doc)
    st = await _state(session, auth, doc)
    goods = [{"po_line_index": i, "sku": li["sku"], "name": li["name"], "quantity_received": li["quantity"]}
             for i, (li, asked) in enumerate(zip(st["line_items"], lines)) if not asked.get("entity_id")]
    r = await _receive(client, auth, doc, *goods)
    assert r.status_code == 200, r.text
    if from_order:
        await _finalize(client, auth, doc)
    return doc, (await _state(session, auth, doc))["received_item_ids"]


def _goods(price: float = 12.0, qty: float = 10, **line) -> dict:
    return {"sku": f"RC-{uuid.uuid4().hex[:6]}", "name": "Beads", "quantity": qty, "unit_price": price, **line}


async def _outstanding(session, auth, doc) -> float:
    return (await _state(session, auth, doc))["amount_outstanding"]


@pytest.mark.parametrize("from_order", [False, True], ids=["bill", "order"])
async def test_a_full_return_takes_back_the_tax_the_bill_booked(client, session, auth, from_order):
    doc, [parcel] = await _bill(client, session, auth, [_goods()], from_order=from_order, **_VAT)
    assert await _books(session, auth, "1150", "2110") == {"1150": 8.4, "2110": -128.4}
    for q in (3, 3, 4):
        assert (await _return(client, auth, doc, parcel, q)).status_code == 200
    st = await _state(session, auth, doc)
    assert (st["status"], st["amount_outstanding"]) == ("returned", 0.0)
    assert await _books(session, auth, "1150", "2110", "1130-P") == {"1150": 0.0, "2110": 0.0, "1130-P": 0.0}
    await assert_settled(client, session, auth)


async def test_a_part_return_takes_back_its_share_of_the_tax(client, session, auth):
    doc, [parcel] = await _bill(client, session, auth, [_goods()], **_VAT)
    assert (await _return(client, auth, doc, parcel, 3)).status_code == 200
    # 3 of 10 at 12.00 is 36.00, and 7% of it is 2.52 of the 8.40 booked.
    assert await _outstanding(session, auth, doc) == 89.88
    assert await _books(session, auth, "1150", "2110") == {"1150": 5.88, "2110": -89.88}


async def test_each_line_takes_back_the_tax_on_that_line(client, session, auth):
    taxed = _goods(10.0, 10, taxes=[{"code": "VAT", "rate": 10.0, "order": 1, "is_compound": False, "label": "VAT"}])
    doc, parcels = await _bill(client, session, auth, [taxed, _goods(10.0, 10)])
    assert (await _state(session, auth, doc))["total"] == 210.0
    assert (await _return(client, auth, doc, parcels[0], 10)).status_code == 200
    assert await _outstanding(session, auth, doc) == 100.0
    assert await _books(session, auth, "1150", "2110") == {"1150": 0.0, "2110": -100.0}
    assert (await _return(client, auth, doc, parcels[1], 10)).status_code == 200
    assert await _outstanding(session, auth, doc) == 0.0
    assert await _books(session, auth, "1150", "2110") == {"1150": 0.0, "2110": 0.0}


async def test_voiding_a_returned_bill_with_tax_leaves_nothing_booked(client, session, auth):
    doc, [parcel] = await _bill(client, session, auth, [_goods()], **_VAT)
    assert (await _return(client, auth, doc, parcel, 10)).status_code == 200
    for action in ("void", "unvoid", "void"):
        r = await client.post(f"/docs/{doc}/{action}", headers=auth["headers"], json={})
        assert r.status_code == 200, (action, r.text)
        assert await _books(session, auth, "1150", "2110", "1130-P") == {
            "1150": 0.0, "2110": 0.0, "1130-P": 0.0}, action
        await assert_settled(client, session, auth)


@pytest.mark.parametrize("from_order", [False, True], ids=["bill", "order"])
async def test_a_return_credits_what_the_bill_charged_after_its_discount(client, session, auth, from_order):
    doc, [parcel] = await _bill(client, session, auth, [_goods()], from_order=from_order,
                                discount=10.0, discount_type="percentage")
    assert (await _return(client, auth, doc, parcel, 5)).status_code == 200
    assert await _outstanding(session, auth, doc) == 54.0
    assert await _books(session, auth, "2110") == {"2110": -54.0}
    assert (await _return(client, auth, doc, parcel, 5)).status_code == 200
    st = await _state(session, auth, doc)
    assert (st["status"], st["amount_outstanding"]) == ("returned", 0.0)
    # The discount never reaches profit and loss: stock gains and shrinkage stay untouched.
    assert await _books(session, auth, "2110", "1130-P", "4300", "6970") == {
        "2110": 0.0, "1130-P": 0.0, "4300": 0.0, "6970": 0.0}


async def _freight_item(client, auth) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "status": "available", "sku": f"FRT-{uuid.uuid4().hex[:6]}", "name": "Freight", "quantity": 0,
        "sell_by": "piece", "inventory_type": "freight", "landed_cost_kind": "freight"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def test_freight_on_goods_sent_back_is_expensed_and_still_owed(client, session, auth):
    freight = await _freight_item(client, auth)
    doc, [parcel] = await _bill(client, session, auth, [
        _goods(15.0, 2), {"entity_id": freight, "sku": "FRT", "name": "Freight", "quantity": 1, "unit_price": 5.0}])
    assert await _books(session, auth, "1130-FRT") == {"1130-FRT": 0.0}
    assert (await _return(client, auth, doc, parcel, 2)).status_code == 200
    st = await _state(session, auth, doc)
    assert (st["status"], st["amount_outstanding"]) == ("returned", 5.0)
    assert await _books(session, auth, "1130-FRT", "1130-P", "2110", "6970") == {
        "1130-FRT": 0.0, "1130-P": 0.0, "2110": -5.0, "6970": 5.0}
    await assert_settled(client, session, auth)
    for action in ("void", "unvoid", "void"):
        r = await client.post(f"/docs/{doc}/{action}", headers=auth["headers"], json={})
        assert r.status_code == 200, (action, r.text)
        want = ({"1130-FRT": 0.0, "1130-P": 0.0, "2110": 0.0, "6970": 0.0} if action == "void"
                else {"1130-FRT": 0.0, "1130-P": 0.0, "2110": -5.0, "6970": 5.0})
        assert await _books(session, auth, *want) == want, action
        await assert_settled(client, session, auth)


async def test_shipping_on_a_bill_whose_goods_all_went_back_is_expensed_and_still_owed(client, session, auth):
    doc, [parcel] = await _bill(client, session, auth, [_goods()], shipping=5.0)
    # The goods carry the shipping, so nothing waits on the freight clearing account.
    assert await _books(session, auth, "1130-FRT") == {"1130-FRT": 0.0}
    for q in (4, 6):
        assert (await _return(client, auth, doc, parcel, q)).status_code == 200
    st = await _state(session, auth, doc)
    assert (st["status"], st["amount_outstanding"]) == ("returned", 5.0)
    assert await _books(session, auth, "1130-FRT", "2110", "6970") == {"1130-FRT": 0.0, "2110": -5.0, "6970": 5.0}
    for action in ("void", "unvoid"):
        r = await client.post(f"/docs/{doc}/{action}", headers=auth["headers"], json={})
        assert r.status_code == 200, (action, r.text)
        want = ({"1130-FRT": 0.0, "2110": 0.0, "6970": 0.0} if action == "void"
                else {"1130-FRT": 0.0, "2110": -5.0, "6970": 5.0})
        assert await _books(session, auth, *want) == want, action


@pytest.mark.parametrize("revert", [False, True], ids=["returned", "reverted"])
async def test_a_return_with_funds_on_takes_payable_and_tax_back_in_each_lines_fund(client, session, auth, revert):
    """Funds on. An order's taxed line carries one fund and its untaxed line another; it is
    received and finalized, and 3 of the taxed line's 10 go back: payable and input tax come off
    in the taxed line's fund. Sending the rest back too and taking the bill back to its order
    reverses the returns' tax in that fund, so neither account holds anything for the document."""
    from test_booked_allocation import _doc_cells
    from test_fund_movements import _setup
    funds = await _setup(client, auth)
    vat = [{"code": "VAT", "rate": 10.0, "order": 1, "is_compound": False, "label": "VAT"}]
    doc, parcels = await _bill(client, session, auth, [_goods(10.0, 10, taxes=vat, fund_id=funds["U1"]),
                                                       _goods(10.0, 10, fund_id=funds["U2"])], from_order=True)
    assert (await _return(client, auth, doc, parcels[0], 3)).status_code == 200
    if revert:
        assert (await _return(client, auth, doc, parcels[0], 7)).status_code == 200
        assert (await _return(client, auth, doc, parcels[1], 10)).status_code == 200
        r = await client.post(f"/docs/{doc}/revert-to-draft", headers=auth["headers"], json={})
        assert r.status_code == 200, r.text
    cells = await _doc_cells(session, auth, doc)
    owed = {"returned": {("1150", funds["U1"]): D("7.00"), ("2110", funds["U1"]): D("-77.00"),
                         ("2110", funds["U2"]): D("-100.00")},
            "reverted": {}}
    assert {k: v for k, v in cells.items() if k[0] in ("1150", "2110")} == owed["reverted" if revert else "returned"]


async def _set_line_fund(client, session, auth, doc: str, fund: str):
    lines = [{**li, "fund_id": fund} for li in (await _state(session, auth, doc))["line_items"]]
    version = (await client.get(f"/docs/{doc}", headers=auth["headers"])).json()["version"]
    return await client.patch(f"/docs/{doc}", headers=auth["headers"], json={
        "fields_changed": {"line_items": {"new": lines}}, "expected_version": version})


async def test_a_lines_fund_stays_what_its_receipts_posted_with_through_returns_and_a_revert(client, session, auth):
    """Funds on. An order's line carries a fund and part of it is received: from then on the
    line's fund cannot change, on the order, on its bill, or on the order the bill went back to
    after every good was returned. So every entry that names the line names one fund, and goods
    received and returned again after the revert leave no account holding anything in any fund."""
    from test_booked_allocation import _doc_cells
    from test_fund_movements import _setup
    funds = await _setup(client, auth)
    line = _goods(10.0, 10, taxes=[{"code": "VAT", "rate": 10.0, "order": 1, "is_compound": False, "label": "VAT"}],
                  fund_id=funds["U1"])
    doc = await _doc(client, auth, "purchase_order", [line])
    goods = {"po_line_index": 0, "sku": line["sku"], "name": "Beads"}
    assert (await _receive(client, auth, doc, {**goods, "quantity_received": 6})).status_code == 200

    async def refused() -> None:
        r = await _set_line_fund(client, session, auth, doc, funds["U2"])
        assert r.status_code == 409 and r.json()["detail"]["message_key"] == "documents.err_line_field_finalized", r.text

    await refused()
    await _finalize(client, auth, doc)
    await refused()
    [parcel] = (await _state(session, auth, doc))["received_item_ids"]
    assert (await _return(client, auth, doc, parcel, 6)).status_code == 200
    r = await client.post(f"/docs/{doc}/revert-to-draft", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    assert (await _state(session, auth, doc))["doc_type"] == "purchase_order"
    await refused()
    assert (await _receive(client, auth, doc, {**goods, "quantity_received": 4})).status_code == 200
    await _finalize(client, auth, doc)
    cells = await _doc_cells(session, auth, doc)
    assert {fund for _, fund in cells} == {funds["U1"]}
    later = [i for i in (await _state(session, auth, doc))["received_item_ids"] if i != parcel]
    for item in later or [parcel]:
        assert (await _return(client, auth, doc, item, 4)).status_code == 200
    assert await _doc_cells(session, auth, doc) == {}


async def test_return_charges_reverse_on_the_payable_account_the_order_was_received_on(client, session, auth):
    """Funds on. An order with a taxed line in one fund and an untaxed line in another is
    received, then accounts payable is mapped to another account. Its bill, the returns of all
    its goods and the bill going back to its order all stay on the account the receipts booked
    the payable on, fund by fund: neither payable account nor input tax holds anything for it."""
    from celerp.services.account_roles import set_role
    from test_booked_allocation import _doc_cells
    from test_fund_movements import _setup
    funds = await _setup(client, auth)
    vat = [{"code": "VAT", "rate": 10.0, "order": 1, "is_compound": False, "label": "VAT"}]
    lines = [_goods(10.0, 10, taxes=vat, fund_id=funds["U1"]), _goods(10.0, 10, fund_id=funds["U2"])]
    doc = await _doc(client, auth, "purchase_order", lines)
    r = await _receive(client, auth, doc, *({"po_line_index": i, "sku": li["sku"], "name": "Beads", "quantity_received": 10}
                                           for i, li in enumerate(lines)))
    assert r.status_code == 200, r.text
    r = await client.post("/accounting/accounts", headers=auth["headers"], json={
        "code": "2111", "name": "Trade creditors", "account_type": "liability", "parent_code": "2100"})
    assert r.status_code == 200, r.text
    await set_role(session, auth["company_id"], "payable", "2111")
    await session.commit()
    await _finalize(client, auth, doc)
    parcels = (await _state(session, auth, doc))["received_item_ids"]
    r = await _return(client, auth, doc, parcels[0], 4)
    assert r.status_code == 200, r.text
    cells = await _doc_cells(session, auth, doc)
    assert {k: v for k, v in cells.items() if k[0] in ("1150", "2110", "2111")} == {
        ("1150", funds["U1"]): D("6.00"), ("2110", funds["U1"]): D("-66.00"), ("2110", funds["U2"]): D("-100.00")}
    assert (await _return(client, auth, doc, parcels[0], 6)).status_code == 200
    assert (await _return(client, auth, doc, parcels[1], 10)).status_code == 200
    for _ in range(2):  # back to its order, finalized again, back again
        r = await client.post(f"/docs/{doc}/revert-to-draft", headers=auth["headers"], json={})
        assert r.status_code == 200, r.text
        assert await _doc_cells(session, auth, doc) == {}
        await _finalize(client, auth, doc)
        assert await _doc_cells(session, auth, doc) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("named, refused_line", [
    ([("F1", [1, 2]), ("F1", [1]), (None, [3])], None),
    ([("F1", [1]), ("F2", [2]), ("F2", [1])], 1),
    ([("F1", [2]), (None, [2])], 2),
])
async def test_a_line_its_entries_name_on_two_funds_is_refused_never_given_the_last_one_read(
        session, monkeypatch, named, refused_line):
    """The reader of a line's posted fund answers only where every entry naming the line
    agrees. Entries that disagree, also one with a fund against one with none, are refused
    naming the line, in whatever order they are read."""
    from types import SimpleNamespace

    from fastapi import HTTPException

    from celerp.services import auto_je

    for order in (named, named[::-1]):
        rows = [SimpleNamespace(state={"entries": [{"account": "1130", "source_lines": lines,
                                                    **({"fund_id": fund} if fund else {})}]})
                for fund, lines in order]

        async def posted(*a, _rows=rows, **k):
            return _rows

        monkeypatch.setattr(auto_je, "_doc_auto_jes", posted)
        if refused_line is None:
            assert await auto_je._posted_line_funds(session, uuid.uuid4(), "doc:X") == {1: "F1", 2: "F1", 3: None}
            continue
        with pytest.raises(HTTPException) as refusal:
            await auto_je._posted_line_funds(session, uuid.uuid4(), "doc:X")
        assert refusal.value.status_code == 409, refusal.value.detail
        assert refusal.value.detail["message_key"] == "posting.fund.line_on_several", refusal.value.detail
        assert refusal.value.detail["params"] == {"line": refused_line, "document": "doc:X"}, refusal.value.detail
