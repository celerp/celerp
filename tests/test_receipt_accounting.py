# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Receiving goods books what arrived, once.

A purchase order receipt books the goods it brings in, priced the same way the
lot's cost is; the bill then books whatever its receipts have not. Receiving
before or after finalizing ends in the same books and the same lot costs.
"""
from __future__ import annotations

import asyncio
import types
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from celerp.events.engine import emit_event
from celerp.models.projections import Projection
from test_cost_restatement import _item, _state
from test_helpers import remove_company
from test_money_stock_and_contact_invariants import (
    _account_net,
    _seed_chart,
    _seed_company,
    _seed_item,
    _seed_user,
)
from ui.i18n import refusal_text


_OPENING = 100.0  # the lot each test starts with, booked as opening stock when it was created


async def _doc(client, auth, doc_type: str, lines: list[dict], **extra) -> str:
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": doc_type, "contact_id": "supplier:1", "line_items": lines, **extra,
    })
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _receive(client, auth, doc_id: str, *items: dict):
    return await client.post(f"/docs/{doc_id}/receive", headers=auth["headers"], json={
        "location_id": "",
        "received_items": [{"receive_as": "stock", **it} for it in items],
    })


async def _finalize(client, auth, doc_id: str) -> None:
    r = await client.post(f"/docs/{doc_id}/finalize", headers=auth["headers"])
    assert r.status_code == 200, r.text


async def _books(session, auth, *accounts: str) -> dict[str, float]:
    return {a: await _account_net(session, auth["company_id"], a) for a in accounts}


async def _parcels(session, auth, doc_id: str) -> list[dict]:
    doc = await _state(session, auth, doc_id)
    return [await _state(session, auth, i) for i in doc.get("received_item_ids") or []]


@pytest.mark.asyncio
async def test_partial_po_receipt_books_only_the_goods_received(client, session, auth):
    item_id = await _item(client, auth, 100.0, qty=10)
    po = await _doc(client, auth, "purchase_order",
                    [{"item_id": item_id, "name": "Lot", "quantity": 10, "unit_price": 14.0}])
    r = await _receive(client, auth, po, {"po_line_index": 0, "item_id": item_id, "quantity_received": 4})
    assert r.status_code == 200, r.text
    assert await _books(session, auth, "1130-OB", "2110") == {"1130-OB": _OPENING + 56.0, "2110": -56.0}
    assert (await _state(session, auth, item_id))["cost_base"] == 156.0

    r = await _receive(client, auth, po, {"po_line_index": 0, "item_id": item_id, "quantity_received": 6})
    assert r.status_code == 200, r.text
    assert await _books(session, auth, "1130-OB", "2110") == {"1130-OB": _OPENING + 140.0, "2110": -140.0}
    state = await _state(session, auth, item_id)
    assert (state["quantity"], state["cost_base"]) == (20, 240.0)


@pytest.mark.parametrize("order", ["receive_first", "finalize_first", "split"])
@pytest.mark.asyncio
async def test_receiving_before_or_after_finalizing_books_the_same(client, session, auth, order):
    po = await _doc(client, auth, "purchase_order", [
        {"sku": f"NEW-{uuid.uuid4().hex[:6]}", "name": "Beads", "quantity": 10, "unit_price": 14.0},
    ])
    sku = (await _state(session, auth, po))["line_items"][0]["sku"]

    async def receive(qty: float) -> None:
        r = await _receive(client, auth, po, {"po_line_index": 0, "sku": sku, "name": "Beads",
                                              "quantity_received": qty})
        assert r.status_code == 200, r.text

    if order == "receive_first":
        await receive(10)
        await _finalize(client, auth, po)
    elif order == "finalize_first":
        await _finalize(client, auth, po)
        await receive(10)
    else:
        await receive(4)
        await _finalize(client, auth, po)
        await receive(6)

    assert await _books(session, auth, "1130-P", "2110") == {"1130-P": 140.0, "2110": -140.0}
    parcels = await _parcels(session, auth, po)
    assert sum(p["quantity"] for p in parcels) == 10
    assert sum(p["cost_total"] for p in parcels) == 140.0


@pytest.mark.asyncio
async def test_new_parcel_takes_its_cost_from_the_order_line(client, session, auth):
    sku = f"TPL-{uuid.uuid4().hex[:6]}"
    await _item(client, auth, 99.0, qty=1, sku=sku)
    po = await _doc(client, auth, "purchase_order",
                    [{"sku": sku, "name": "Beads", "quantity": 4, "unit_price": 12.5}])
    r = await _receive(client, auth, po, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 4})
    assert r.status_code == 200, r.text
    [parcel] = await _parcels(session, auth, po)
    assert (parcel["quantity"], parcel["cost_total"]) == (4, 50.0)
    assert await _books(session, auth, "1130-P", "2110") == {"1130-P": 50.0, "2110": -50.0}


@pytest.mark.parametrize("doc_type", ["purchase_order", "bill"])
@pytest.mark.asyncio
async def test_stock_nothing_prices_is_refused(client, session, auth, doc_type):
    doc = await _doc(client, auth, doc_type, [{"sku": "LISTED", "name": "Listed", "quantity": 1, "unit_price": 5.0}])
    if doc_type == "bill":
        await _finalize(client, auth, doc)
    before = await _books(session, auth, "1130-P", "2110")
    r = await _receive(client, auth, doc, {"sku": "UNLISTED", "name": "Unlisted", "quantity_received": 2})
    assert r.status_code == 422, r.text
    assert "is not on this" in refusal_text(r.json()["detail"])
    assert (await _state(session, auth, doc)).get("received_item_ids") in (None, [])
    assert await _books(session, auth, "1130-P", "2110") == before


@pytest.mark.asyncio
async def test_undoing_a_bill_receipt_keeps_the_bill_booked(client, session, auth):
    r = await client.post("/items", headers=auth["headers"], json={
        "status": "available", "sku": "FRT", "name": "Freight", "quantity": 0, "sell_by": "piece",
        "inventory_type": "freight", "landed_cost_kind": "freight"})
    assert r.status_code == 200, r.text
    bill = await _doc(client, auth, "bill", [
        {"sku": "GOODS", "name": "Goods", "quantity": 2, "unit_price": 15.0},
        {"entity_id": r.json()["id"], "sku": "FRT", "name": "Freight", "quantity": 1, "unit_price": 10.0},
    ])
    await _finalize(client, auth, bill)
    booked = {"1130-P": 30.0, "1130-FRT": 10.0, "2110": -40.0}
    assert await _books(session, auth, *booked) == booked

    r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": "GOODS", "name": "Goods", "quantity_received": 2})
    assert r.status_code == 200, r.text
    assert await _books(session, auth, *booked) == {"1130-P": 40.0, "1130-FRT": 0.0, "2110": -40.0}

    r = await client.delete(f"/docs/{bill}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert await _books(session, auth, *booked) == booked

    r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": "GOODS", "name": "Goods", "quantity_received": 2})
    assert r.status_code == 200, r.text
    assert await _books(session, auth, *booked) == {"1130-P": 40.0, "1130-FRT": 0.0, "2110": -40.0}


@pytest.mark.asyncio
async def test_goods_added_to_stock_on_hand_can_be_sent_back_and_the_bill_reverted(client, session, auth):
    item_id = await _item(client, auth, 100.0, qty=10)
    po = await _doc(client, auth, "purchase_order", [
        {"item_id": item_id, "name": "Lot", "quantity": 5, "unit_price": 14.0},
        {"sku": "FRESH", "name": "Fresh", "quantity": 2, "unit_price": 3.0},
    ])
    r = await _receive(client, auth, po,
                       {"po_line_index": 0, "item_id": item_id, "quantity_received": 5},
                       {"po_line_index": 1, "sku": "FRESH", "name": "Fresh", "quantity_received": 2})
    assert r.status_code == 200, r.text
    await _finalize(client, auth, po)
    [parcel_id] = (await _state(session, auth, po))["received_item_ids"]
    booked = {"1130-OB": _OPENING + 70.0, "1130-P": 6.0, "2110": -76.0}
    assert await _books(session, auth, *booked) == booked

    r = await client.delete(f"/docs/{po}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert (await _state(session, auth, parcel_id))["status"] == "archived"
    lot = await _state(session, auth, item_id)
    assert (lot["quantity"], lot["cost_base"]) == (10, 100.0)
    # The lot's account holds the lot again; the bill still owes for every good it booked.
    assert await _books(session, auth, *booked) == {"1130-OB": _OPENING, "1130-P": 76.0, "2110": -76.0}

    r = await client.post(f"/docs/{po}/revert-to-draft", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    doc = await _state(session, auth, po)
    assert (doc["doc_type"], doc["status"]) == ("purchase_order", "draft")
    assert await _books(session, auth, *booked) == {"1130-OB": _OPENING, "1130-P": 0.0, "2110": 0.0}


@pytest.mark.asyncio
async def test_undoing_a_receipt_on_a_line_with_its_own_account_moves_nothing_twice(client, session, auth):
    item_id = await _item(client, auth, _OPENING, qty=10)
    po = await _doc(client, auth, "purchase_order", [
        {"item_id": item_id, "name": "Lot", "quantity": 5, "unit_price": 14.0, "account_code": "6950"},
    ])
    r = await _receive(client, auth, po, {"po_line_index": 0, "item_id": item_id, "quantity_received": 5})
    assert r.status_code == 200, r.text
    await _finalize(client, auth, po)
    # The bill books the line on its own account, taking the goods off the lot's account.
    booked = {"1130-OB": _OPENING, "6950": 70.0, "2110": -70.0}
    assert await _books(session, auth, *booked) == booked

    r = await client.delete(f"/docs/{po}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    lot = await _state(session, auth, item_id)
    assert (lot["quantity"], lot["cost_base"]) == (10, _OPENING)
    assert await _books(session, auth, *booked) == booked


@pytest.mark.asyncio
async def test_undoing_a_receipt_onto_a_purchased_lot_moves_nothing(client, session, auth):
    sku = f"PL-{uuid.uuid4().hex[:6]}"
    bill = await _doc(client, auth, "bill", [{"sku": sku, "name": "Bought", "quantity": 10, "unit_price": 10.0}])
    await _finalize(client, auth, bill)
    r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": sku, "name": "Bought", "quantity_received": 10})
    assert r.status_code == 200, r.text
    [item_id] = (await _state(session, auth, bill))["received_item_ids"]
    assert await _books(session, auth, "1130-OB", "1130-P", "2110") == {"1130-OB": 0.0, "1130-P": 100.0, "2110": -100.0}

    po = await _doc(client, auth, "purchase_order", [{"item_id": item_id, "name": "Bought", "quantity": 5, "unit_price": 14.0}])
    r = await _receive(client, auth, po, {"po_line_index": 0, "item_id": item_id, "quantity_received": 5})
    assert r.status_code == 200, r.text
    await _finalize(client, auth, po)
    # The lot's own account is where the bill books its goods, so the undo has nothing to move.
    booked = {"1130-OB": 0.0, "1130-P": 170.0, "2110": -170.0}
    assert await _books(session, auth, *booked) == booked

    r = await client.delete(f"/docs/{po}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    lot = await _state(session, auth, item_id)
    assert (lot["quantity"], lot["cost_base"]) == (10, 100.0)
    assert await _books(session, auth, *booked) == booked


@pytest.mark.asyncio
async def test_a_receipt_with_goods_sent_back_cannot_be_undone(client, session, auth):
    item_id = await _item(client, auth, 100.0, qty=10)
    po = await _doc(client, auth, "purchase_order",
                    [{"item_id": item_id, "name": "Lot", "quantity": 5, "unit_price": 14.0}])
    r = await _receive(client, auth, po, {"po_line_index": 0, "item_id": item_id, "quantity_received": 5})
    assert r.status_code == 200, r.text
    r = await _return(client, auth, po, item_id, 2)
    assert r.status_code == 200, r.text
    await _finalize(client, auth, po)
    kept = {"1130-OB": _OPENING + 42.0, "2110": -42.0}
    assert await _books(session, auth, *kept) == kept
    lot = await _state(session, auth, item_id)

    r = await client.delete(f"/docs/{po}/receive", headers=auth["headers"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["message_key"] == "docs.undo_receipt_after_return"
    assert await _state(session, auth, item_id) == lot
    assert await _books(session, auth, *kept) == kept


@pytest.mark.parametrize("doc_type", ["purchase_order", "bill"])
@pytest.mark.asyncio
async def test_a_receipt_cost_other_than_the_document_line_is_refused(client, session, auth, doc_type):
    doc = await _doc(client, auth, doc_type, [{"sku": "PRICED", "name": "Priced", "quantity": 1, "unit_price": 100.0}])
    if doc_type == "bill":
        await _finalize(client, auth, doc)
    before = await _books(session, auth, "1130-P", "2110")
    r = await _receive(client, auth, doc, {"po_line_index": 0, "sku": "PRICED", "name": "Priced",
                                           "quantity_received": 1, "cost_price": 120})
    assert r.status_code == 422, r.text
    assert "landed cost" in refusal_text(r.json()["detail"])
    assert (await _state(session, auth, doc)).get("received_item_ids") in (None, [])
    assert await _books(session, auth, "1130-P", "2110") == before

    r = await _receive(client, auth, doc, {"po_line_index": 0, "sku": "PRICED", "name": "Priced",
                                           "quantity_received": 1, "cost_price": 100})
    assert r.status_code == 200, r.text
    [parcel] = await _parcels(session, auth, doc)
    assert parcel["cost_total"] == 100.0


async def _return(client, auth, doc_id: str, item_id: str, qty: float, key: str | None = None):
    body = {"items": [{"item_id": item_id, "quantity_returned": qty}]}
    if key:
        body["idempotency_key"] = key
    return await client.post(f"/docs/{doc_id}/return-items", headers=auth["headers"], json=body)


@pytest.mark.asyncio
async def test_goods_sent_back_to_the_supplier_leave_the_books(client, session, auth):
    po = await _doc(client, auth, "purchase_order", [
        {"sku": f"NEW-{uuid.uuid4().hex[:6]}", "name": "Beads", "quantity": 10, "unit_price": 14.0},
    ])
    sku = (await _state(session, auth, po))["line_items"][0]["sku"]
    r = await _receive(client, auth, po, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 10})
    assert r.status_code == 200, r.text
    [parcel_id] = (await _state(session, auth, po))["received_item_ids"]

    key = str(uuid.uuid4())
    for _ in range(2):
        r = await _return(client, auth, po, parcel_id, 4, key=key)
        assert r.status_code == 200, r.text
    kept = {"1130-P": 84.0, "2110": -84.0}
    assert await _books(session, auth, *kept) == kept
    parcel = await _state(session, auth, parcel_id)
    assert (parcel["quantity"], parcel["cost_total"]) == (6, 84.0)

    await _finalize(client, auth, po)
    assert await _books(session, auth, *kept) == kept


@pytest.mark.asyncio
async def test_goods_sent_back_from_stock_on_hand_leave_at_what_they_were_received_for(client, session, auth):
    item_id = await _item(client, auth, 100.0, qty=10)
    po = await _doc(client, auth, "purchase_order",
                    [{"item_id": item_id, "name": "Lot", "quantity": 5, "unit_price": 14.0}])
    r = await _receive(client, auth, po, {"po_line_index": 0, "item_id": item_id, "quantity_received": 5})
    assert r.status_code == 200, r.text

    r = await _return(client, auth, po, item_id, 5)
    assert r.status_code == 200, r.text
    lot = await _state(session, auth, item_id)
    assert (lot["quantity"], lot["cost_base"], lot.get("consignment_flag")) == (10, 100.0, None)
    assert await _books(session, auth, "1130-OB", "2110") == {"1130-OB": _OPENING, "2110": 0.0}

    await _finalize(client, auth, po)
    assert await _books(session, auth, "1130-OB", "2110") == {"1130-OB": _OPENING, "2110": 0.0}


@pytest.mark.asyncio
async def test_goods_sent_back_on_a_bill_expense_their_landed_cost(client, session, auth):
    r = await client.post("/items", headers=auth["headers"], json={
        "status": "available", "sku": "FRT", "name": "Freight", "quantity": 0, "sell_by": "piece",
        "inventory_type": "freight", "landed_cost_kind": "freight"})
    assert r.status_code == 200, r.text
    bill = await _doc(client, auth, "bill", [
        {"sku": "GOODS", "name": "Goods", "quantity": 2, "unit_price": 15.0},
        {"entity_id": r.json()["id"], "sku": "FRT", "name": "Freight", "quantity": 1, "unit_price": 10.0},
    ])
    await _finalize(client, auth, bill)
    r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": "GOODS", "name": "Goods", "quantity_received": 2})
    assert r.status_code == 200, r.text
    [parcel_id] = (await _state(session, auth, bill))["received_item_ids"]

    r = await _return(client, auth, bill, parcel_id, 1)
    assert r.status_code == 200, r.text
    assert (await _state(session, auth, parcel_id))["cost_total"] == 20.0
    # The freight the goods carried is a cost of goods that are gone, and the bill still owes it.
    want = {"1130-P": 20.0, "1130-FRT": 0.0, "2110": -25.0, "6970": 5.0}
    assert await _books(session, auth, *want) == want

    r = await client.delete(f"/docs/{bill}/receive", headers=auth["headers"])
    assert r.status_code == 409, r.text
    assert await _books(session, auth, *want) == want


@pytest.mark.asyncio
async def test_a_freight_credit_line_lowers_the_landed_cost_and_no_receipt_takes_less_than_nothing(client, session, auth):
    """A bill for 10 goods at 10.00 with freight 10.00 and a freight credit of -3.00 (total
    107.00) books the credit as a discount over the lines it reduces: goods 97.27, freight
    clearing 9.73. A receipt of 4 capitalises 3.89 of it, its undo gives that back, and receipts
    of 4 and 6 capitalise 3.89 and the exact 5.84 left, so clearing empties and the parcels
    carry the whole 107.00. Sending 3 back expenses the 2.92 of freight those units carried and
    takes their goods off the bill (R49 L2: every line's landed share and every receipt's take
    is non-negative, so no allocation runs past a signed booked amount)."""
    r = await client.post("/items", headers=auth["headers"], json={
        "status": "available", "sku": "FRT", "name": "Freight", "quantity": 0, "sell_by": "piece",
        "inventory_type": "freight", "landed_cost_kind": "freight"})
    assert r.status_code == 200, r.text
    bill = await _doc(client, auth, "bill", [
        {"sku": "GOODS", "name": "Goods", "quantity": 10, "unit_price": 10.0},
        {"entity_id": r.json()["id"], "sku": "FRT", "name": "Freight", "quantity": 1, "unit_price": 10.0},
        {"entity_id": r.json()["id"], "sku": "FRT", "name": "Freight credit", "quantity": 1, "unit_price": -3.0},
    ])
    await _finalize(client, auth, bill)
    booked = {"1130-P": 97.27, "1130-FRT": 9.73, "2110": -107.0, "6970": 0.0}
    assert await _books(session, auth, *booked) == booked
    goods = {"po_line_index": 0, "sku": "GOODS", "name": "Goods"}

    assert (await _receive(client, auth, bill, {**goods, "quantity_received": 4})).status_code == 200
    assert await _books(session, auth, *booked) == {**booked, "1130-P": 101.16, "1130-FRT": 5.84}
    assert (await client.delete(f"/docs/{bill}/receive", headers=auth["headers"])).status_code == 200
    assert await _books(session, auth, *booked) == booked

    for quantity, books in ((4, {"1130-P": 101.16, "1130-FRT": 5.84}), (6, {"1130-P": 107.0, "1130-FRT": 0.0})):
        assert (await _receive(client, auth, bill, {**goods, "quantity_received": quantity})).status_code == 200
        assert await _books(session, auth, *booked) == {**booked, **books}
    parcels = (await _state(session, auth, bill))["received_item_ids"]
    assert [(await _state(session, auth, p))["cost_total"] for p in parcels] == [42.8, 64.2]

    assert (await _return(client, auth, bill, parcels[0], 3)).status_code == 200
    assert [(await _state(session, auth, p))["cost_total"] for p in parcels] == [10.7, 64.2]
    assert await _books(session, auth, *booked) == {"1130-P": 74.9, "1130-FRT": 0.0, "2110": -77.82, "6970": 2.92}


@pytest.mark.asyncio
async def test_receiving_more_than_the_line_orders_is_refused(client, session, auth):
    po = await _doc(client, auth, "purchase_order", [
        {"sku": f"NEW-{uuid.uuid4().hex[:6]}", "name": "Beads", "quantity": 10, "unit_price": 14.0},
    ])
    sku = (await _state(session, auth, po))["line_items"][0]["sku"]
    line = {"po_line_index": 0, "sku": sku, "name": "Beads"}
    r = await _receive(client, auth, po, {**line, "quantity_received": 15})
    assert r.status_code == 422, r.text
    assert "10" in r.json()["detail"]["message"]
    r = await _receive(client, auth, po, {**line, "quantity_received": 6})
    assert r.status_code == 200, r.text
    r = await _receive(client, auth, po, {**line, "quantity_received": 5})
    assert r.status_code == 422, r.text

    # Goods sent back are credited against the line, so they do not make room for more.
    [parcel_id] = (await _state(session, auth, po))["received_item_ids"]
    r = await _return(client, auth, po, parcel_id, 2)
    assert r.status_code == 200, r.text
    r = await _receive(client, auth, po, {**line, "quantity_received": 5})
    assert r.status_code == 422, r.text
    r = await _receive(client, auth, po, {**line, "quantity_received": 4})
    assert r.status_code == 200, r.text
    await _finalize(client, auth, po)
    held = sum(p["cost_total"] for p in await _parcels(session, auth, po))
    assert held == 112.0
    assert await _books(session, auth, "1130-P", "2110") == {"1130-P": held, "2110": -held}


@pytest.mark.asyncio
async def test_an_order_line_received_as_an_expense_leaves_stock_alone(client, session, auth):
    item_id = await _item(client, auth, 100.0, qty=10)
    po = await _doc(client, auth, "purchase_order",
                    [{"item_id": item_id, "name": "Lot", "quantity": 5, "unit_price": 14.0,
                      "receive_as": "expense"}])
    r = await _receive(client, auth, po, {"po_line_index": 0, "item_id": item_id, "quantity_received": 5,
                                          "receive_as": "expense"})
    assert r.status_code == 200, r.text
    lot = await _state(session, auth, item_id)
    assert (lot["quantity"], lot["cost_base"]) == (10, 100.0)
    assert await _books(session, auth, "1130-P", "6950", "2110") == {"1130-P": 0.0, "6950": 70.0, "2110": -70.0}


@pytest.mark.asyncio
async def test_sending_goods_back_one_at_a_time_clears_them_to_the_cent(client, session, auth):
    po = await _doc(client, auth, "purchase_order", [
        {"sku": f"NEW-{uuid.uuid4().hex[:6]}", "name": "Beads", "quantity": 3, "unit_price": 10.0 / 3,
         "line_total": 10.0},
    ])
    sku = (await _state(session, auth, po))["line_items"][0]["sku"]
    r = await _receive(client, auth, po, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 3})
    assert r.status_code == 200, r.text
    [parcel_id] = (await _state(session, auth, po))["received_item_ids"]
    for _ in range(3):
        r = await _return(client, auth, po, parcel_id, 1)
        assert r.status_code == 200, r.text
    assert await _books(session, auth, "1130-P", "2110") == {"1130-P": 0.0, "2110": 0.0}


@pytest.mark.asyncio
async def test_doctor_finds_nothing_missing_on_a_received_order(client, session, auth):
    item_id = await _item(client, auth, 100.0, qty=10)
    po = await _doc(client, auth, "purchase_order",
                    [{"item_id": item_id, "name": "Lot", "quantity": 10, "unit_price": 14.0}])
    r = await _receive(client, auth, po, {"po_line_index": 0, "item_id": item_id, "quantity_received": 4})
    assert r.status_code == 200, r.text

    r = await client.post("/admin/doctor?checks=missing_jes&fix=true", headers=auth["headers"])
    assert r.status_code == 200, r.text
    missing = next(c for c in r.json()["results"] if c["check"] == "missing_jes")
    assert [d for d in missing["details"] if d.get("doc_id") == po] == []
    assert await _books(session, auth, "1130-OB", "2110") == {"1130-OB": _OPENING + 56.0, "2110": -56.0}


@pytest.mark.asyncio
async def test_concurrent_receipts_both_count(_db_engine):
    from celerp_docs.routes import ReceiveBody, receive_po

    factory = async_sessionmaker(bind=_db_engine, class_=AsyncSession, expire_on_commit=False)
    company_id = await _seed_company(factory)
    user_id = await _seed_user(factory)
    await _seed_chart(factory, company_id)
    item_id, po = "item:RCV-RACE", "doc:PO-RCV-RACE"
    await _seed_item(factory, company_id, item_id, qty=10, cost_total=100)
    async with factory() as s:
        await emit_event(
            s, company_id=company_id, entity_id=po, entity_type="doc", event_type="doc.created",
            data={"doc_type": "purchase_order", "status": "final", "ref_id": "PO-RCV-RACE", "currency": "USD",
                  "line_items": [{"item_id": item_id, "sku": "RCV-RACE", "name": "RCV-RACE",
                                  "quantity": 10, "unit_price": 14.0}],
                  "subtotal": 140.0, "total": 140.0},
            actor_id=user_id, location_id=None, source="test",
            idempotency_key=str(uuid.uuid4()), metadata_={},
        )
        await s.commit()

    def body() -> ReceiveBody:
        return ReceiveBody(location_id="", received_items=[
            {"po_line_index": 0, "item_id": item_id, "quantity_received": 5}])

    first, second = factory(), factory()
    release = asyncio.Event()
    commit = first.commit

    async def held_commit() -> None:
        await release.wait()
        await commit()

    first.commit = held_commit
    user = types.SimpleNamespace(id=user_id)
    try:
        a = asyncio.create_task(receive_po(po, body(), company_id=company_id, _=None, user=user, session=first))
        await asyncio.sleep(0.3)
        b = asyncio.create_task(receive_po(po, body(), company_id=company_id, _=None, user=user, session=second))
        await asyncio.sleep(0.3)
        release.set()
        await asyncio.wait_for(asyncio.gather(a, b), timeout=10)
        async with factory() as s:
            row = await s.get(Projection, {"company_id": company_id, "entity_id": item_id})
            assert (row.state["quantity"], row.state["cost_base"]) == (20, 240.0)
            assert await _account_net(s, company_id, "1130-OB") == _OPENING + 140.0
    finally:
        await first.close()
        await second.close()
        await remove_company(factory, company_id, user_id)
