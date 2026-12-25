# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Goods a customer returned go back to the supplier from the bill that bought them.

A customer return brings sold goods back in a lot of their own, linked to the lot they were
sold from (returned_from). They are still the goods the bill bought, so a supplier return
from the bill takes them back to the receipt lot they came in as: against what the bill
still holds of it, at the bill's cost for that line and with that line's own tax. This holds
for an ordinary bill and for a bill a consignment was converted to after the goods came in.
"""
from __future__ import annotations

import uuid

import pytest

from test_consignment_in_sale import (
    AP, COGS, _books, _consign, _customer_return, _posted, _sell, _settled, _state,
)
from migration_support import real_client, real_engine  # noqa: F401  (fixtures)
from test_cost_restatement import _item

pytestmark = pytest.mark.asyncio


async def _return(client, auth, doc: str, lot: str, qty: float):
    return await client.post(f"/docs/{doc}/return-items", headers=auth["headers"],
                             json={"items": [{"item_id": lot, "quantity_returned": qty}]})


async def _bought(client, session, auth, kind: str, *, qty: float = 2) -> tuple[str, str]:
    """``qty`` units at 5 received on an ordinary bill, or on a consignment converted to a
    bill once the goods are in. -> (bill, receipt lot)."""
    if kind == "bill":
        return await _consign(client, session, auth, qty=qty, cost_price=5.0, doc_type="bill")
    con, lot = await _consign(client, session, auth, qty=qty, cost_price=4.0)
    r = await client.post(f"/docs/{con}/convert", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return r.json()["target_doc_id"], lot


async def _owed_on_ap(session, auth, bill: str) -> None:
    """Accounts payable carries exactly what the bill still owes."""
    owed = float((await _state(session, auth, bill))["amount_outstanding"])
    assert (await _books(session, auth, AP))[AP] == pytest.approx(-owed)


async def test_customer_return_after_conversion_goes_back_from_the_bill(client, session, auth):
    """Converted, then sold and returned by the customer: the goods go back from the bill,
    the loop closes with no stock, nothing owed and cost of sales left as the sale and the
    customer return made it."""
    bill, lot = await _bought(client, session, auth, "converted")
    doc = await _sell(client, session, auth, lot)
    ret = await _customer_return(client, session, auth, doc, lot, 2)
    cogs = (await _books(session, auth, COGS))[COGS]

    r = await _return(client, auth, bill, ret, 2)
    assert r.status_code == 200, r.text

    assert (await _state(session, auth, ret))["status"] == "disposed"
    assert (await _books(session, auth, COGS))[COGS] == cogs
    await _owed_on_ap(session, auth, bill)
    assert float((await _state(session, auth, bill))["amount_outstanding"]) == 0
    await _settled(client, session, auth)


async def test_customer_return_on_an_ordinary_bill_goes_back_from_the_bill(client, session, auth):
    """Received on a bill, sold and returned by the customer: the goods go back from the bill."""
    bill, lot = await _bought(client, session, auth, "bill")
    doc = await _sell(client, session, auth, lot)
    ret = await _customer_return(client, session, auth, doc, lot, 2)
    cogs = (await _books(session, auth, COGS))[COGS]

    r = await _return(client, auth, bill, ret, 2)
    assert r.status_code == 200, r.text

    assert (await _state(session, auth, ret))["status"] == "disposed"
    assert (await _books(session, auth, COGS))[COGS] == cogs
    await _owed_on_ap(session, auth, bill)
    assert float((await _state(session, auth, bill))["amount_outstanding"]) == 0
    await _settled(client, session, auth)


@pytest.mark.parametrize("kind", ["bill", "converted"])
async def test_a_customer_returned_lot_goes_back_no_more_than_it_holds(client, session, auth, kind):
    """1 of 2 sold and returned (R): asking for 2 of R, at once or in two parts, is refused
    and books nothing; 1 goes back, after which neither R nor its receipt lot can send more
    than the bill still holds."""
    bill, lot = await _bought(client, session, auth, kind)
    doc = await _sell(client, session, auth, lot, 1)
    sold = next(x["entity_id"] for x in (await _state(session, auth, doc))["line_items"])
    ret = await _customer_return(client, session, auth, doc, sold, 1)
    n = len(await _posted(session, auth))
    for items in ([{"item_id": ret, "quantity_returned": 2}],
                  [{"item_id": ret, "quantity_returned": 1}, {"item_id": ret, "quantity_returned": 1}]):
        r = await client.post(f"/docs/{bill}/return-items", headers=auth["headers"], json={"items": items})
        assert r.status_code in (409, 422), r.text
        # A refused request's session is discarded uncommitted; the test shares one session.
        await session.rollback()
        assert len(await _posted(session, auth)) == n
        assert (await _state(session, auth, ret))["status"] == "available"

    r = await _return(client, auth, bill, ret, 1)
    assert r.status_code == 200, r.text
    r = await _return(client, auth, bill, ret, 1)
    assert r.status_code in (409, 422), r.text
    await _owed_on_ap(session, auth, bill)
    await _settled(client, session, auth)


async def _two_lines(client, session, auth, doc_type: str, *, qty: int = 2) -> tuple[str, list[str]]:
    """Line 0 taxed 1.00, line 1 untaxed, ``qty`` units at 5 each received. -> (document, lots)."""
    skus, templates = [], []
    for _ in range(2):
        sku = f"CS-{uuid.uuid4().hex[:6]}"
        r = await client.post("/items", headers=auth["headers"], json={
            "sku": sku, "name": "Lot", "quantity": 0, "sell_by": "piece", "status": "available"})
        skus.append(sku)
        templates.append(r.json()["id"])
    lines = [
        {"item_id": templates[0], "sku": skus[0], "name": "Taxed", "quantity": qty, "unit_price": 5.0,
         "line_total": 5.0 * qty, "taxes": [{"code": "VAT", "rate": 20 / qty, "amount": 1.0}]},
        {"item_id": templates[1], "sku": skus[1], "name": "Free", "quantity": qty, "unit_price": 5.0,
         "line_total": 5.0 * qty},
    ]
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": doc_type, "contact_id": "supplier:1", "line_items": lines,
        "subtotal": 10.0 * qty, "tax": 1.0, "total": 10.0 * qty + 1.0})
    assert r.status_code == 200, r.text
    doc = r.json()["id"]
    assert (await client.post(f"/docs/{doc}/finalize", headers=auth["headers"])).status_code == 200
    items = [{"item_id": templates[i], "sku": skus[i], "name": "Lot", "quantity_received": qty,
              "po_line_index": i, "receive_as": "stock", "cost_price": 5.0} for i in range(2)]
    r = await client.post(f"/docs/{doc}/receive", headers=auth["headers"],
                          json={"location_id": "", "received_items": items})
    assert r.status_code == 200, r.text
    return doc, (await _state(session, auth, doc))["received_item_ids"]


@pytest.mark.parametrize("kind", ["bill", "converted"])
async def test_a_customer_returned_lot_takes_its_own_lines_tax_back(client, session, auth, kind):
    """Line 0 (10% tax) sold and returned (R): 1 of R back takes 5 and 0.50 tax off the bill,
    as 1 of line 0 still held would; the untaxed line is untouched."""
    doc, lots = await _two_lines(client, session, auth, "bill" if kind == "bill" else "consignment_in")
    if kind == "bill":
        bill = doc
    else:
        r = await client.post(f"/docs/{doc}/convert", headers=auth["headers"])
        assert r.status_code == 200, r.text
        bill = r.json()["target_doc_id"]
    sale = await _sell(client, session, auth, lots[0])
    ret = await _customer_return(client, session, auth, sale, lots[0], 2)

    r = await _return(client, auth, bill, ret, 1)
    assert r.status_code == 200, r.text
    state = await _state(session, auth, bill)
    assert (float(state["returned_credit"]), float(state["amount_outstanding"])) == (5.5, 15.5)
    await _owed_on_ap(session, auth, bill)
    await _settled(client, session, auth)


async def test_a_sold_lots_cost_is_shared_exactly_across_sequential_customer_returns(client, session, auth):
    """A lot of 7 costing 10.00 sold whole, then returned by the customer in seven separate
    receive-return calls of 1 each: each later call reads every unit and cost that came back
    on the earlier ones (fulfill.returned_from), so the parts take the sale's cost in the
    cumulative rounded shares (1.43, 2.86, 4.29, 5.71, ...) and sum to 10.00 exactly. Reading
    only one earlier return would charge 1.43 or more on every later call and overshoot,
    whatever order the earlier returns are read in."""
    lot = await _item(client, auth, 10.0, qty=7)
    doc = await _sell(client, session, auth, lot, 7)
    costs = []
    for _ in range(7):
        ret = await _customer_return(client, session, auth, doc, lot, 1)
        costs.append(float((await _state(session, auth, ret))["cost_total"]))
    assert costs == [1.43, 1.43, 1.43, 1.42, 1.43, 1.43, 1.43]
    assert round(sum(costs), 2) == 10.0


async def test_a_taxed_lines_tax_share_accumulates_across_sequential_supplier_returns(client, session, auth):
    """Line 0 (3 units, 1.00 tax) sold and returned whole (R): sending R back to the bill in
    three separate calls of 1 each takes the line's tax in parts that sum to its whole 1.00
    (0.33, 0.34, 0.33), never three equal thirds that leave a cent of tax on the bill."""
    bill, lots = await _two_lines(client, session, auth, "bill", qty=3)
    sale = await _sell(client, session, auth, lots[0], 3)
    ret = await _customer_return(client, session, auth, sale, lots[0], 3)

    credits = []
    for _ in range(3):
        r = await _return(client, auth, bill, ret, 1)
        assert r.status_code == 200, r.text
        credits.append(float((await _state(session, auth, bill))["returned_credit"]))
    assert credits == [5.33, 10.67, 16.0]
    assert float((await _state(session, auth, bill))["amount_outstanding"]) == 15.0
    await _owed_on_ap(session, auth, bill)
    await _settled(client, session, auth)


async def test_a_fully_discounted_lines_tax_share_is_zero_not_a_crash():
    """R33 U5: a line whose net (charged less discount) is zero or negative has no tax to
    share back - tax_share returns zero rather than dividing by that net."""
    from decimal import Decimal

    from celerp_docs.routes import _BillCharges

    charging = _BillCharges(lines={0: (Decimal("10.00"), Decimal("10.00"), Decimal("1.00"))}, lot_line={},
                            booked={0: Decimal(0)}, rate=Decimal(1), pending={0: Decimal("1.00")})
    assert charging.tax_share(0, Decimal(0), Decimal(0), "USD") == Decimal(0)
    assert charging.tax_share(0, Decimal(0), Decimal(0), "USD", pending=True) == Decimal(0)


async def _as_the_release_wrote_returns(session, auth, doc: str) -> None:
    """Strip what v2.10.0 never wrote on a supplier return (billed_returned) from every return
    the document holds, on its row and on the entries that recorded them."""
    from sqlalchemy import select, update

    from celerp.models.ledger import LedgerEntry
    from celerp.models.projections import Projection

    def strip(data: dict) -> dict:
        return {**data, "returned_items": [{k: v for k, v in x.items() if k != "billed_returned"}
                                           for x in data["returned_items"]]}

    row = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_id == doc))).scalar_one()
    await session.execute(update(Projection).where(
        Projection.company_id == row.company_id, Projection.entity_id == doc).values(state=strip(row.state)))
    for e in (await session.execute(select(LedgerEntry).where(
            LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == doc))).scalars().all():
        if "returned_items" in (e.data or {}):
            await session.execute(update(LedgerEntry).where(LedgerEntry.id == e.id).values(data=strip(e.data)))
    await session.commit()


@pytest.mark.parametrize("on_release", [1, 2])
async def test_supplier_returns_started_on_the_release_charge_the_full_return_tax(client, session, auth, on_release):
    """Line 0 (3 units, 1.00 tax): v2.10.0 sent ``on_release`` units back one by one, recording
    no billed amount; the head sends the rest back one by one. The returns take the line's tax in
    parts that sum to its whole 1.00, each within a cent of its share, and the bill settles."""
    bill, lots = await _two_lines(client, session, auth, "bill", qty=3)
    credits = [0.0]
    for n in range(3):
        if n == on_release:
            await _as_the_release_wrote_returns(session, auth, bill)
        r = await _return(client, auth, bill, lots[0], 1)
        assert r.status_code == 200, r.text
        session.expire_all()
        credits.append(float((await _state(session, auth, bill))["returned_credit"]))
    taxes = [round(b - a - 5.0, 2) for a, b in zip(credits, credits[1:])]
    assert all(abs(t - 1 / 3) <= 0.01 for t in taxes), taxes
    assert credits[-1] == 16.0, credits
    assert float((await _state(session, auth, bill))["amount_outstanding"]) == 15.0
    await _owed_on_ap(session, auth, bill)
    await _settled(client, session, auth)


async def test_a_voided_supplier_return_gives_its_tax_back_to_the_next_return(client, session, auth):
    """Line 0 (3 units, 1.00 tax) of a paid bill: two units sent back one by one, the second
    return's vendor credit memo voided (which undoes that return and puts its unit back in the
    lot it went back from), then the last two units sent back, the first twice with one key (the
    retry adds nothing). The returns standing take the line's whole 1.00 tax, the books settle
    and rebuilding from the events gives the stored states: an undone return leaves no billed share behind for the next one to count on."""
    bill, lots = await _two_lines(client, session, auth, "bill", qty=3)
    paid = float((await _state(session, auth, bill))["amount_outstanding"])
    r = await client.post(f"/docs/{bill}/payment", headers=auth["headers"],
                          json={"amount": paid, "payment_date": "2026-03-02", "bank_account": "1111"})
    assert r.status_code == 200, r.text
    notes = []
    for _ in range(2):
        r = await _return(client, auth, bill, lots[0], 1)
        assert r.status_code == 200, r.text
        notes.append(r.json()["supplier_credit_doc_id"])
    session.expire_all()
    undone = (await _state(session, auth, bill))["returned_items"][-1]
    undone = undone.get("returned_lot_id") or undone["item_id"]
    r = await client.post(f"/docs/{notes[1]}/void", headers=auth["headers"], json={"reason": "sent back by mistake"})
    assert r.status_code == 200, r.text
    session.expire_all()
    assert float((await _state(session, auth, bill))["returned_credit"]) == pytest.approx(5.33, abs=0.01)
    again = {"items": [{"item_id": undone, "quantity_returned": 1}], "idempotency_key": f"again-{uuid.uuid4().hex}"}
    for _ in range(2):
        r = await client.post(f"/docs/{bill}/return-items", headers=auth["headers"], json=again)
        assert r.status_code == 200, r.text
    r = await _return(client, auth, bill, lots[0], 1)
    assert r.status_code == 200, r.text
    session.expire_all()
    assert float((await _state(session, auth, bill))["returned_credit"]) == 16.0
    await _settled(client, session, auth)
    from test_unknown_cost_lifecycle import _replays
    await _replays(session, auth["company_id"])


async def test_supplier_returns_rebuild_and_restore_with_their_tax_shares(real_engine, real_client, tmp_path, monkeypatch):
    """Line 0 (3 units, 1.00 tax): two units sent back one by one. Rebuilding the company from
    its events gives the stored states, and its backup restores as a new company with the same
    states, in which sending the last unit back takes the rest of the line's tax: 16.00 back in
    all, as in the company it came from."""
    from migration_support import maker
    from test_company_backup import _bk_local, _bk_restore_new, _bk_setup
    from test_helpers import provision_company_books
    from test_unknown_cost_lifecycle import _normalized, _replays, _states

    from company_backup_support import download, token
    from celerp.services.lot_origin import place_company_stock

    _bk_local(monkeypatch, tmp_path)
    _user, cid, tok = await _bk_setup(real_engine)
    headers = {"Authorization": f"Bearer {tok}"}
    async with maker(real_engine)() as s:
        await provision_company_books(s, cid)
        await place_company_stock(s, cid)
        await s.commit()
        auth = {"headers": headers, "company_id": cid}
        bill, lots = await _two_lines(real_client, s, auth, "bill", qty=3)
        for _ in range(2):
            assert (await _return(real_client, auth, bill, lots[0], 1)).status_code == 200
        await _replays(s, cid)
        held = _normalized((await _states(s, cid)).values())

    copy = await _bk_restore_new(real_client, tok, await download(real_client, tok))
    async with maker(real_engine)() as s:
        assert _normalized((await _states(s, copy)).values()) == held
        await _replays(s, copy)
        rows = await _states(s, copy)
        bill_c = next(k for k, st in rows.items() if st.get("doc_type") == "bill")
        lot_c = next(x["item_id"] for x in rows[bill_c]["returned_items"])
    auth_c = {"headers": {"Authorization": f"Bearer {await token(real_engine, _user, copy)}"}, "company_id": copy}
    assert (await _return(real_client, auth_c, bill_c, lot_c, 1)).status_code == 200
    async with maker(real_engine)() as s:
        assert float((await _states(s, copy))[bill_c]["returned_credit"]) == 16.0
