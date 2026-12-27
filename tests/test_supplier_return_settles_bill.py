# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Goods sent back to the supplier reduce what the bill owes by what the return took off
accounts payable, so the bill, the AP aging and the ledger show the same balance."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from celerp.models.projections import Projection
from celerp.services.money import money_total, to_float
from stock_books import assert_settled
from test_cost_restatement import _set_cost, _state
from test_lot_value_boundary import GAIN, SHRINKAGE, _role
from test_money_stock_and_contact_invariants import _account_net
from test_receipt_accounting import _doc, _finalize, _receive, _return
from test_receive_selected_lines import _stamp_line_ids
from ui.i18n import t, refusal_text


async def _aged(client, auth) -> float:
    r = await client.get("/reports/ap-aging", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return to_float(money_total(line["total"] for line in r.json()["lines"]))


async def _received_bill(client, session, auth, *, finalize_first: bool, unit_price: float = 14.0) -> tuple[str, str]:
    doc_type = "bill" if finalize_first else "purchase_order"
    doc = await _doc(client, auth, doc_type, [
        {"sku": f"RTN-{uuid.uuid4().hex[:6]}", "name": "Beads", "quantity": 10, "unit_price": unit_price}])
    if finalize_first:
        await _finalize(client, auth, doc)
    sku = (await _state(session, auth, doc))["line_items"][0]["sku"]
    r = await _receive(client, auth, doc, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 10})
    assert r.status_code == 200, r.text
    [parcel_id] = (await _state(session, auth, doc))["received_item_ids"]
    return doc, parcel_id


@pytest.mark.parametrize("finalize_first", [True, False])
@pytest.mark.asyncio
async def test_goods_sent_back_on_a_bill_that_charged_nothing_take_nothing_off_payables(client, session, auth, finalize_first):
    """A bill whose total is 0 owes nothing, so there is no share of it for a return to take."""
    doc, parcel_id = await _received_bill(client, session, auth, finalize_first=finalize_first, unit_price=0.0)
    r = await _return(client, auth, doc, parcel_id, 4)
    assert r.status_code == 200, r.text
    if not finalize_first:
        await _finalize(client, auth, doc)

    assert await _account_net(session, auth["company_id"], "2110") == 0.0
    bill = await _state(session, auth, doc)
    assert bill["total"] == 0.0
    assert bill.get("returned_credit") in (None, 0, 0.0)
    assert await _aged(client, auth) == 0.0


@pytest.mark.parametrize("finalize_first", [True, False])
@pytest.mark.asyncio
async def test_a_return_reduces_what_the_bill_owes_by_the_payable_it_clears(client, session, auth, finalize_first):
    doc, parcel_id = await _received_bill(client, session, auth, finalize_first=finalize_first)
    r = await _return(client, auth, doc, parcel_id, 4)
    assert r.status_code == 200, r.text
    if not finalize_first:
        await _finalize(client, auth, doc)

    assert await _account_net(session, auth["company_id"], "2110") == -84.0
    bill = await _state(session, auth, doc)
    assert bill["total"] == 140.0
    assert bill["amount_outstanding"] == 84.0
    assert await _aged(client, auth) == 84.0

    # Paying what the bill now shows clears it, and the ledger with it.
    r = await client.post(f"/docs/{doc}/payment", headers=auth["headers"],
                          json={"amount": 84.0, "payment_date": "2026-03-02", "bank_account": "1111"})
    assert r.status_code == 200, r.text
    bill = await _state(session, auth, doc)
    assert (bill["amount_outstanding"], bill["status"]) == (0.0, "paid")
    assert await _account_net(session, auth["company_id"], "2110") == 0.0
    assert await _aged(client, auth) == 0.0


@pytest.mark.asyncio
async def test_supplier_return_after_partial_bill_payment(client, session, auth):
    doc, parcel_id = await _received_bill(client, session, auth, finalize_first=True)
    paid = await client.post(
        f"/docs/{doc}/payment", headers=auth["headers"],
        json={"amount": 20.0, "payment_date": "2026-03-02", "bank_account": "1111"},
    )
    assert paid.status_code == 200, paid.text
    assert (await _state(session, auth, doc))["status"] == "partial"

    returned = await _return(client, auth, doc, parcel_id, 4)
    assert returned.status_code == 200, returned.text
    assert (await _state(session, auth, doc))["amount_outstanding"] == 64.0
    assert await _account_net(session, auth["company_id"], "2110") == -64.0
    assert await _aged(client, auth) == 64.0
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_a_payment_cannot_exceed_what_the_bill_owes_after_a_return(client, session, auth):
    doc, parcel_id = await _received_bill(client, session, auth, finalize_first=True)
    r = await _return(client, auth, doc, parcel_id, 4)
    assert r.status_code == 200, r.text
    r = await client.post(f"/docs/{doc}/payment", headers=auth["headers"],
                          json={"amount": 140.0, "payment_date": "2026-03-02", "bank_account": "1111"})
    assert r.status_code == 409, r.text
    assert refusal_text(r.json()["detail"]) == t("documents.err_payment_too_much", "en", amount=140.0, outstanding=84.0)
    assert await _account_net(session, auth["company_id"], "2110") == -84.0


@pytest.mark.asyncio
async def test_returning_everything_leaves_nothing_owed(client, session, auth):
    doc, parcel_id = await _received_bill(client, session, auth, finalize_first=True)
    r = await _return(client, auth, doc, parcel_id, 10)
    assert r.status_code == 200, r.text
    bill = await _state(session, auth, doc)
    assert (bill["status"], bill["amount_outstanding"]) == ("returned", 0.0)
    assert await _account_net(session, auth["company_id"], "2110") == 0.0
    assert await _aged(client, auth) == 0.0


async def _restated_bill(client, session, auth, *, from_order: bool, cost: float) -> tuple[str, str, str]:
    """A bill for 10 at 12 whose goods were received into one parcel, the parcel's cost
    then corrected to ``cost``. ``from_order``: received on a purchase order that then
    became the bill. -> (doc id, line id, parcel id)."""
    doc = await _doc(client, auth, "purchase_order" if from_order else "bill", [
        {"sku": f"RST-{uuid.uuid4().hex[:6]}", "name": "Beads", "quantity": 10, "unit_price": 12.0}])
    if not from_order:
        await _finalize(client, auth, doc)
    [line_id] = await _stamp_line_ids(session, auth, doc)
    sku = (await _state(session, auth, doc))["line_items"][0]["sku"]
    r = await _receive(client, auth, doc, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 10})
    assert r.status_code == 200, r.text
    if from_order:
        await _finalize(client, auth, doc)
    [parcel] = (await _state(session, auth, doc))["received_item_ids"]
    r = await _set_cost(client, auth, parcel, cost)
    assert r.status_code == 200, r.text
    return doc, line_id, parcel


async def _send_back(client, auth, doc: str, line_id: str, parcel: str, qty: float, by: str):
    if by == "line":
        return await client.post(f"/docs/{doc}/return-items", headers=auth["headers"],
                                 json={"lines": [{"line_id": line_id, "quantity_returned": qty}]})
    return await _return(client, auth, doc, parcel, qty)


async def _owes(client, session, auth, doc: str, amount: float) -> None:
    """The bill, the AP aging and accounts payable all show ``amount`` owed."""
    assert (await _state(session, auth, doc))["amount_outstanding"] == amount
    assert await _account_net(session, auth["company_id"], "2110") == -amount
    assert await _aged(client, auth) == amount


@pytest.mark.parametrize("by", ["lot", "line"])
@pytest.mark.parametrize("from_order", [False, True], ids=["bill", "order"])
@pytest.mark.parametrize("cost, role", [(300.0, GAIN), (50.0, SHRINKAGE)], ids=["raised", "lowered"])
async def test_returning_restated_goods_clears_the_bill_at_its_price(
        client, session, auth, from_order, by, cost, role):
    """Goods whose cost was corrected after they came in go back off accounts payable at what
    the bill charged for them. The correction leaves with them through the account it was
    booked to, so nothing stays owed, the stock accounts carry the stock, and the stock gain
    or shrinkage the correction booked is undone."""
    doc, line_id, parcel = await _restated_bill(client, session, auth, from_order=from_order, cost=cost)
    restated = await _account_net(session, auth["company_id"], await _role(session, auth, role))
    assert restated != 0.0

    r = await _send_back(client, auth, doc, line_id, parcel, 10, by)

    assert r.status_code == 200, r.text
    assert (await _state(session, auth, doc))["status"] == "returned"
    await _owes(client, session, auth, doc, 0.0)
    assert await _account_net(session, auth["company_id"], await _role(session, auth, role)) == 0.0
    await assert_settled(client, session, auth)


@pytest.mark.parametrize("from_order", [False, True], ids=["bill", "order"])
async def test_part_of_restated_goods_goes_back_at_the_bill_price(client, session, auth, from_order):
    """Each part sent back takes what the bill charged for it off what the bill owes, and
    undoes its own part of the correction: the goods still held keep the rest of it."""
    doc, line_id, parcel = await _restated_bill(client, session, auth, from_order=from_order, cost=300.0)
    gain = await _role(session, auth, GAIN)

    for qty, owed, kept in ((4, 72.0, -108.0), (3, 36.0, -54.0), (3, 0.0, 0.0)):
        r = await _return(client, auth, doc, parcel, qty)
        assert r.status_code == 200, r.text
        await _owes(client, session, auth, doc, owed)
        assert await _account_net(session, auth["company_id"], gain) == kept
        await assert_settled(client, session, auth)


async def _pay(client, auth, doc: str, amount: float):
    r = await client.post(f"/docs/{doc}/payment", headers=auth["headers"],
                          json={"amount": amount, "payment_date": "2026-03-02", "bank_account": "1111"})
    assert r.status_code == 200, r.text


async def supplier_credits(session, auth, doc: str) -> list[dict]:
    """The supplier credit notes raised against ``doc``, each state with its ``id``."""
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "doc",
        Projection.state["doc_type"].as_string() == "debit_note",
        Projection.state["original_doc_id"].as_string() == doc,
    ))).scalars().all()
    return [{**r.state, "id": r.entity_id} for r in rows]


async def journal(session, auth, prefix: str) -> dict[str, dict]:
    """The posted journal entries whose id starts with ``prefix``."""
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
        Projection.entity_id.startswith(prefix)))).scalars().all()
    return {r.entity_id: r.state for r in rows if r.state.get("status") == "posted"}


async def paid_bill_returned(client, session, auth, *, paid: float = 140.0, qty: float = 10,
                             finalize_first: bool = True) -> tuple[str, str]:
    """A bill of 10 at 14 received into one parcel, ``paid`` paid, then ``qty`` sent back.
    -> (bill, parcel)."""
    doc, parcel = await _received_bill(client, session, auth, finalize_first=finalize_first)
    await _pay(client, auth, doc, paid)
    r = await _return(client, auth, doc, parcel, qty)
    assert r.status_code == 200, r.text
    return doc, parcel


async def test_return_on_part_paid_bill_reduces_owed_first(client, session, auth):
    """Goods sent back on a part-paid bill take what they cost off what is still owed; while
    the bill owes more than that, no supplier credit is raised."""
    doc, _parcel = await paid_bill_returned(client, session, auth, paid=60.0, qty=2)
    bill = await _state(session, auth, doc)
    assert bill["amount_outstanding"] == 52.0
    assert await supplier_credits(session, auth, doc) == []
    assert await _account_net(session, auth["company_id"], "2110") == -52.0
    assert await _aged(client, auth) == 52.0
    await assert_settled(client, session, auth)


async def test_return_on_paid_bill_creates_supplier_credit_for_paid_part(client, session, auth):
    doc, _parcel = await paid_bill_returned(client, session, auth)
    bill = await _state(session, auth, doc)
    assert (bill["amount_outstanding"], bill["status"]) == (0.0, "returned")
    [note] = await supplier_credits(session, auth, doc)
    assert (note["total"], note["amount_outstanding"], note["status"]) == (140.0, 140.0, "final")
    assert (note["contact_id"], note["currency"]) == (bill["contact_id"], bill["currency"])
    assert note["ref_id"].startswith("SCN")
    # The supplier owes the company what it was paid for goods it took back.
    assert await _account_net(session, auth["company_id"], "2110") == 140.0
    await assert_settled(client, session, auth)


async def test_return_beyond_owed_splits_owed_and_credit(client, session, auth):
    doc, _parcel = await paid_bill_returned(client, session, auth, paid=100.0, qty=5)
    assert (await _state(session, auth, doc))["amount_outstanding"] == 0.0
    [note] = await supplier_credits(session, auth, doc)
    assert (note["total"], note["amount_outstanding"]) == (30.0, 30.0)
    assert await _account_net(session, auth["company_id"], "2110") == 30.0
    assert await _aged(client, auth) == -30.0


@pytest.mark.parametrize("prices, inclusive, discount, charged, sent_back", [
    # 100 at 20% beside 100 with no tax.
    ((10.0, 10.0), False, 0.0, (220.0, 20.0), {0: (60.0, 10.0), 1: (100.0, 0.0)}),
    # The same figures in prices holding their tax: 120 is 100 and 20.
    ((12.0, 10.0), True, 0.0, (220.0, 20.0), {0: (60.0, 10.0), 1: (100.0, 0.0)}),
    # 20 off 200 leaves 90 at 20%, tax 18, beside 90 with no tax.
    ((10.0, 10.0), False, 20.0, (198.0, 18.0), {0: (54.0, 9.0), 1: (90.0, 0.0)}),
], ids=["tax on top", "tax in the prices", "discount"])
async def test_goods_taxed_by_a_bare_rate_go_back_with_their_own_tax(
        client, session, auth, prices, inclusive, discount, charged, sent_back):
    """A line whose tax is only a rate keeps that tax: half its goods sent back credit half of it,
    and the untaxed line's goods credit no tax."""
    total, tax = charged
    lines = [{"sku": f"RTN-{uuid.uuid4().hex[:6]}", "name": "Beads", "quantity": 10, "unit_price": price}
             for price in prices]
    lines[0]["tax_rate"] = 20
    doc = await _doc(client, auth, "bill", lines, prices_include_tax=inclusive, discount_amount=discount,
                     discount=discount, discount_type="flat")
    await _finalize(client, auth, doc)
    bill = await _state(session, auth, doc)
    assert (bill["total"], bill["tax"]) == charged
    r = await _receive(client, auth, doc, *({"po_line_index": n, "sku": line["sku"], "name": "Beads", "quantity_received": 10}
                                            for n, line in enumerate(lines)))
    assert r.status_code == 200, r.text
    parcels = (await _state(session, auth, doc))["received_item_ids"]
    await _pay(client, auth, doc, total)
    held = await _role(session, auth, "tax_input")
    assert await _account_net(session, auth["company_id"], held) == tax

    credited = back = 0.0
    for n, qty in ((0, 5), (1, 10)):
        r = await _return(client, auth, doc, parcels[n], qty)
        assert r.status_code == 200, r.text
        credited, back = credited + sent_back[n][0], back + sent_back[n][1]
        assert sum(note["total"] for note in await supplier_credits(session, auth, doc)) == credited
        assert await _account_net(session, auth["company_id"], "2110") == credited
        assert await _account_net(session, auth["company_id"], held) == tax - back
    await assert_settled(client, session, auth)


async def test_return_created_supplier_credit_posts_no_second_je(client, session, auth):
    """The return's own entry already moved accounts payable; the note it raises books nothing."""
    doc, _parcel = await paid_bill_returned(client, session, auth)
    [note] = await supplier_credits(session, auth, doc)
    assert await journal(session, auth, f"je:auto:{note['id']}:") == {}
    [entry] = (await journal(session, auth, f"je:auto:{doc}:rtn:")).values()
    assert sum(e.get("debit") or 0 for e in entry["entries"] if e["account"] == "2110") == 140.0


async def test_replayed_return_creates_one_supplier_credit(client, session, auth):
    doc, parcel = await _received_bill(client, session, auth, finalize_first=True)
    await _pay(client, auth, doc, 140.0)
    for _ in range(2):
        r = await _return(client, auth, doc, parcel, 10, key="return-once")
        assert r.status_code == 200, r.text
    assert len(await supplier_credits(session, auth, doc)) == 1
    assert len(await journal(session, auth, f"je:auto:{doc}:rtn:")) == 1
    assert await _account_net(session, auth["company_id"], "2110") == 140.0


async def test_return_on_paid_po_creates_supplier_credit(client, session, auth):
    """A purchase order paid before it became a bill follows the bill's rule."""
    doc, _parcel = await paid_bill_returned(client, session, auth, finalize_first=False)
    [note] = await supplier_credits(session, auth, doc)
    assert note["total"] == 140.0
    assert await _account_net(session, auth["company_id"], "2110") == 140.0
    await assert_settled(client, session, auth)


async def test_ap_aging_open_supplier_credit_is_negative(client, session, auth):
    await paid_bill_returned(client, session, auth)
    assert await _aged(client, auth) == -140.0
    assert await _aged(client, auth) == -(await _account_net(session, auth["company_id"], "2110"))
