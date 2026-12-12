# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The books carry exactly the stock on hand after every step of the journeys that
move a lot onto or off them: Make Available and Revert to Draft, receiving goods and
undoing the receipt, receiving into a lot on hand, capitalising landed cost, taking goods
back on a return and undoing it, and merging lots and undoing the merge; and a receipt or
capitalisation the books could not store to the cent is refused with nothing moved. The other journeys check the same oracle in their own files.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from stock_books import assert_books_carry_stock
from test_cost_restatement import _state
from test_helpers import sell_item
from test_posting_roles_kept_stock import _available, _ok
from test_posting_roles_merge import _merged
from test_posting_roles_older_stock import _net
from test_landed_cost_merge_lineage import _like, _ordered
from test_landed_cost_removals import _seed
from test_receipt_accounting import _doc, _finalize, _receive

pytestmark = pytest.mark.asyncio


async def _carried(session, auth) -> dict:
    return await assert_books_carry_stock(session, auth["company_id"])


async def test_make_available_and_revert_to_draft(session, client, auth):
    lot = (await _ok(client, auth, "POST", "/items", {
        "sku": "ORC-DRAFT", "name": "Lot", "quantity": 2, "sell_by": "piece", "cost_total": 40.0}))["id"]
    assert sum((await _carried(session, auth)).values()) == 0
    for move, total in (("make-available", 40), ("revert-to-draft", 0), ("make-available", 40)):
        await _ok(client, auth, "POST", f"/items/bulk/{move}", {"entity_ids": [lot]})
        assert sum((await _carried(session, auth)).values()) == total, move


async def test_receiving_goods_and_undoing_the_receipt(session, client, auth):
    """An order books goods as they are received. A bill books its goods when it is
    finalized, arrived or not, so the books match the stock once a finalized bill's goods
    are in; undoing that receipt leaves the bill's own entry as it was."""
    po = await _doc(client, auth, "purchase_order",
                    [{"sku": "ORC-ORDER", "name": "Goods", "quantity": 2, "unit_price": 15.0}])
    r = await _receive(client, auth, po, {"po_line_index": 0, "sku": "ORC-ORDER", "name": "Goods",
                                          "quantity_received": 2})
    assert r.status_code == 200, r.text
    assert sum((await _carried(session, auth)).values()) == 30

    bill = await _doc(client, auth, "bill", [{"sku": "ORC-BILL", "name": "Goods", "quantity": 1, "unit_price": 20.0}])
    await _finalize(client, auth, bill)
    r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": "ORC-BILL", "name": "Goods",
                                            "quantity_received": 1})
    assert r.status_code == 200, r.text
    assert sum((await _carried(session, auth)).values()) == 50
    await _ok(client, auth, "DELETE", f"/docs/{bill}/receive")
    assert sum((await _net(session, auth, "1130-P", "1130-OB"))) == 50


async def test_taking_goods_back_on_a_return_and_undoing_it(session, client, auth):
    lot = await _available(client, auth, 100.0)
    inv = await sell_item(client, auth["headers"], lot)
    assert sum((await _carried(session, auth)).values()) == 0
    cn = (await _ok(client, auth, "POST", "/docs", {
        "doc_type": "credit_note", "original_doc_id": inv, "total": 150.0, "line_items": [
            {"entity_id": lot, "name": "Lot", "quantity": 1, "unit_price": 150.0, "sell_by": "piece"}]}))["id"]
    await _ok(client, auth, "POST", f"/docs/{cn}/finalize")
    sku = (await _state(session, auth, lot))["sku"]
    await _ok(client, auth, "POST", f"/docs/{cn}/receive-return", {"items": [{"sku": sku, "quantity": 1}]})
    assert sum((await _carried(session, auth)).values()) == 100
    await _ok(client, auth, "DELETE", f"/docs/{cn}/receive-return")
    assert sum((await _carried(session, auth)).values()) == 0


async def test_merging_lots_and_undoing_the_merge(session, client, auth):
    a, b = await _available(client, auth, 30.0), await _available(client, auth, 70.0)
    assert sum((await _carried(session, auth)).values()) == 100
    merged = (await _merged(client, auth, [a, b]))["id"]
    assert sum((await _carried(session, auth)).values()) == 100
    await _ok(client, auth, "POST", f"/items/{merged}/undo-merge")
    assert sum((await _carried(session, auth)).values()) == 100



async def test_receiving_into_a_lot_on_hand_and_capitalising_landed_cost(session, client, auth):
    """A receipt adding goods to a lot already on hand moves the books by the goods' cost, and
    finalizing an order's bill that carries shipping moves them by the shipping it capitalises."""
    await _seed(session, auth)
    lot = await _available(client, auth, 100.0)
    base = sum((await _carried(session, auth)).values())
    po = await _doc(client, auth, "purchase_order", [{"item_id": lot, "name": "Lot", "quantity": 1, "unit_price": 15.0}])
    r = await client.post(f"/docs/{po}/receive", headers=auth["headers"], json={"location_id": "", "received_items": [
        {"po_line_index": 0, "item_id": lot, "quantity_received": 1, "receive_as": "stock"}]})
    assert r.status_code == 200, r.text
    assert sum((await _carried(session, auth)).values()) == base + 15
    doc, _ = await _ordered(client, session, auth, qty=10, freight=30.0)
    assert sum((await _carried(session, auth)).values()) == base + 115
    await _finalize(client, auth, doc)
    assert sum((await _carried(session, auth)).values()) == base + 145

async def _journal_count(session, auth) -> int:
    from sqlalchemy import func, select

    from celerp.models.projections import Projection
    return (await session.execute(select(func.count()).select_from(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry"))).scalar_one()


async def test_a_receipt_the_books_could_not_store_to_the_cent_is_refused_and_changes_nothing(session, client, auth):
    """A lot worth 900,000,000,000,000.10 taking 0.02 more on an order would be worth
    900,000,000,000,000.12, a figure no stored float keeps (it reads back .10): the receipt
    is refused naming the figure, and neither the lot nor the books move."""
    po = await _doc(client, auth, "purchase_order",
                    [{"sku": "ORC-BIG", "name": "Goods", "quantity": 1, "unit_price": 900000000000000.10}])
    r = await _receive(client, auth, po, {"po_line_index": 0, "sku": "ORC-BIG", "name": "Goods",
                                          "quantity_received": 1})
    assert r.status_code == 200, r.text
    lot = r.json()["created_items"][0] if "created_items" in r.json() else None
    carried = await _carried(session, auth)
    assert sum(carried.values()) == Decimal("900000000000000.10")
    lot = lot or next(iter((await _lots(session, auth, "ORC-BIG"))))
    before, entries = await _state(session, auth, lot), await _journal_count(session, auth)
    po2 = await _doc(client, auth, "purchase_order", [{"item_id": lot, "name": "Goods", "quantity": 1, "unit_price": 0.02}])
    r = await client.post(f"/docs/{po2}/receive", headers=auth["headers"], json={"location_id": "", "received_items": [
        {"po_line_index": 0, "item_id": lot, "quantity_received": 1, "receive_as": "stock"}]})
    assert r.status_code == 422, r.text
    assert (r.json()["detail"]["message_key"], r.json()["detail"]["params"]["amount"]) == (
        "money.err_total_unstorable", "900000000000000.12")
    session.expire_all()
    assert await _state(session, auth, lot) == before
    assert await _journal_count(session, auth) == entries
    assert await _carried(session, auth) == carried


async def test_landed_cost_the_books_could_not_store_to_the_cent_is_refused_and_changes_nothing(session, client, auth):
    """An order's goods merged into a lot worth 900,000,000,000,000.10, then the order made a
    bill carrying 0.02 of shipping: capitalising it would put the lot at
    900,000,000,000,000.12. Finalizing is refused naming the figure; the order, the lot and
    the books stay as they were."""
    await _seed(session, auth)
    doc, lot = await _ordered(client, session, auth, qty=1, freight=0.02)
    other = await _like(client, session, auth, lot, 1, 899999999999990.10)
    pv = await client.post("/items/merge/preview", headers=auth["headers"], json={"source_entity_ids": [lot, other], "target_sku_from": lot})
    assert pv.status_code == 200, pv.text
    x = (await _merged(client, auth, [lot, other]))["id"]
    carried = await _carried(session, auth)
    before, entries = await _state(session, auth, x), await _journal_count(session, auth)
    order = await _state(session, auth, doc)
    r = await client.post(f"/docs/{doc}/finalize", headers=auth["headers"])
    assert r.status_code == 422, r.text
    assert (r.json()["detail"]["message_key"], r.json()["detail"]["params"]["amount"]) == (
        "money.err_total_unstorable", "900000000000000.12")
    session.expire_all()
    assert await _state(session, auth, x) == before
    assert await _state(session, auth, doc) == order
    assert await _journal_count(session, auth) == entries
    assert await _carried(session, auth) == carried


async def _lots(session, auth, sku: str) -> list[str]:
    from sqlalchemy import select

    from celerp.models.projections import Projection
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "item"))).scalars()
    return [r.entity_id for r in rows if (r.state or {}).get("sku") == sku]
