# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Goods sent back to the supplier from the item page: the return is made on the document that
brought them in and keeps the reason typed; and a document unvoided after its goods went back to
stock does not say they are shipped."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from celerp.events.engine import emit_event
from celerp.models.ledger import LedgerEntry
from test_consignment_in_sale import _consign, _state
from test_credit_note_settlement_owned import _svc_invoice
from ui.components.activity import detail_from_entry

pytestmark = pytest.mark.asyncio


async def _event(session, auth, entity_id: str, event_type: str) -> dict:
    session.expire_all()
    return (await session.execute(select(LedgerEntry.data).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == entity_id,
        LedgerEntry.event_type == event_type).order_by(LedgerEntry.id.desc()))).scalars().first()


async def test_an_item_names_the_document_that_brought_it_in_and_the_return_keeps_its_reason(client, session, auth):
    con, lot = await _consign(client, session, auth, qty=3, cost_price=4.0)
    item = (await client.get(f"/items/{lot}", headers=auth["headers"])).json()
    assert item["source_doc"] == con
    r = await client.post(f"/docs/{con}/return-items", headers=auth["headers"], json={
        "items": [{"item_id": lot, "quantity_returned": 3}], "notes": "Damaged"})
    assert r.status_code == 200, r.text
    data = await _event(session, auth, lot, "item.returned_to_supplier")
    assert (data["source_doc_id"], data["reason"]) == (con, "Damaged")
    assert "Damaged" in detail_from_entry(data, "item.returned_to_supplier")


async def _loose(client, auth, qty: float) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"RV-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": qty, "sell_by": "piece",
        "status": "available"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def test_goods_no_document_brought_in_go_back_with_their_reason_and_never_below_zero(client, session, auth):
    lot = await _loose(client, auth, 10)
    assert "source_doc" not in (await client.get(f"/items/{lot}", headers=auth["headers"])).json()

    async def back(qty, key=None):
        return await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={
            "returned_qty": qty, "reason": "Wrong colour", "idempotency_key": key})

    for _ in range(2):  # sent again with the same key, it counts once
        r = await back(7, "return-once")
        assert r.status_code == 200, r.text
    assert (await _state(session, auth, lot))["quantity"] == 3
    assert (await _event(session, auth, lot, "item.quantity.adjusted"))["reason"] == "Wrong colour"
    assert "Wrong colour" in detail_from_entry(await _event(session, auth, lot, "item.quantity.adjusted"),
                                               "item.quantity.adjusted")
    r = await back(4)
    assert r.status_code == 422, r.text
    assert (await _state(session, auth, lot))["quantity"] == 3


@pytest.mark.parametrize("before", ["fulfilled", "partial"])
async def test_unvoid_does_not_say_shipped_for_goods_the_void_put_back(client, session, auth, before):
    """An older release put the goods of a shipped invoice back in stock when it was voided."""
    inv = await _svc_invoice(client, auth, 100.0)
    await emit_event(session, company_id=auth["company_id"], entity_id=inv, entity_type="doc",
                     event_type="doc.voided", data={"pre_void_status": "final", "pre_void_fulfillment": before},
                     actor_id=auth["user_id"], location_id=None, source="api",
                     idempotency_key=f"older-void-{uuid.uuid4().hex}")
    await session.commit()
    r = await client.post(f"/docs/{inv}/unvoid", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    state = await _state(session, auth, inv)
    assert state["status"] == "final"
    assert state.get("fulfillment_status") in (None, "unfulfilled")


@pytest.mark.parametrize("method,path,body,counts", [
    ("POST", "/adjust", {"returned_qty": 1, "reason": "Damaged"}, False),
    ("POST", "/adjust", {"returned_qty": 1}, False),
    ("POST", "/adjust", {"new_qty": 8, "reason": "Recount"}, True),
    ("PATCH", "", {"fields_changed": {"quantity": {"old": 10, "new": 8}}}, True),
    ("PATCH", "", {"fields_changed": {"name": {"old": "Lot", "new": "Tray"}}}, False),
], ids=["return", "return_without_reason", "adjusted", "quantity_field", "another_field"])
async def test_only_a_set_quantity_says_what_lies_on_the_shelf(client, session, auth, method, path, body, counts):
    """Which shop orders draw an item turns on when a person last counted it."""
    from celerp.models.projections import Projection
    from celerp_inventory.services import _last_person_count

    lot = await _loose(client, auth, 10)
    r = await client.request(method, f"/items/{lot}{path}", headers=auth["headers"], json=body)
    assert r.status_code == 200, r.text
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": lot})
    assert (await _last_person_count(session, row) is not None) == counts
