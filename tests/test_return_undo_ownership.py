"""An undo takes back only what its own document did.

A credit memo's goods received are written by the receipt itself: no edit, import or other
write from outside can set them, and an undo reverses only the lots its standing receipts
created and the postings on those lots, whatever the memo's stored fields say. A receipt as
earlier releases recorded it (the same events) still undoes."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from celerp.events.engine import emit_event
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from celerp_docs.doc_constants import LIFECYCLE_OWNED_FIELDS
from stock_books import assert_settled
from test_cost_follows_goods import _invoice, _ship
from test_cost_restatement import _set_cost, _state
from test_credit_and_return_bounds import _cn, _return
from test_invoice_unshipped_books import _lot

pytestmark = pytest.mark.asyncio


async def _sold_and_returned(client, auth, sku: str) -> tuple[str, str]:
    lot = await _lot(client, auth, sku, 1, 30.0)
    inv = await _invoice(client, auth, [(lot, sku, 1)])
    await _ship(client, auth, inv, lot)
    cn = await _cn(client, auth, inv, [{"sku": sku, "qty": 1}])
    r = await _return(client, auth, cn, sku, 1)
    assert r.status_code == 200, r.text
    return cn, r.json()["received_items"][0]["item_id"]


async def _journals_naming(session, auth, entry_ids: list[str]) -> list[str]:
    """The journal entries that reverse any of ``entry_ids``."""
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry"))).scalars().all()
    return [r.entity_id for r in rows if set((r.state or {}).get("reverses") or []) & set(entry_ids)
            or set(((r.state or {}).get("metadata") or {}).get("reverses") or []) & set(entry_ids)]


async def _lot_entries(session, auth, lot: str) -> list[str]:
    from celerp.services.ledger_sources import lot_entry_ids
    session.expire_all()
    return await lot_entry_ids(session, auth["company_id"], [lot])


async def test_an_edit_cannot_set_what_a_lifecycle_action_owns(client, session, auth):
    """Every field only a lifecycle action writes is refused by name on an edit of a document
    or a List, issued or draft, so no edit can point an undo at goods it never received."""
    sku = f"UOE-{uuid.uuid4().hex[:4]}"
    cn, _ = await _sold_and_returned(client, auth, sku)
    draft = await _cn(client, auth, None, [{"sku": sku, "qty": 1}], finalize=False)
    lst = await client.post("/lists", headers=auth["headers"], json={"list_type": "quotation", "ref_id": f"L-{uuid.uuid4().hex[:6]}"})
    assert lst.status_code == 200, lst.text
    targets = [f"/docs/{cn}", f"/docs/{draft}", f"/lists/{lst.json()['id']}"]
    for field in sorted(LIFECYCLE_OWNED_FIELDS):
        for path in targets:
            r = await client.patch(path, headers=auth["headers"], json={
                "fields_changed": {field: {"old": None, "new": [{"item_id": "item:x", "quantity": 1}]}}})
            assert r.status_code == 422, (field, path, r.status_code, r.text)
            assert field in r.text, (field, path, r.text)


async def test_an_undo_never_touches_a_lot_its_receipt_did_not_create(client, session, auth):
    """The memo's stored goods received name an unrelated lot beside its own (written by any
    path that bypasses the edit check): the undo archives only the lot its receipt created and
    reverses none of the unrelated lot's postings."""
    sku = f"UOU-{uuid.uuid4().hex[:4]}"
    cn, own = await _sold_and_returned(client, auth, sku)
    other = await _lot(client, auth, f"{sku}-X", 1, 50.0)
    r = await _set_cost(client, auth, other, 80.0)
    assert r.status_code == 200, r.text
    other_entries = await _lot_entries(session, auth, other)
    assert other_entries, "the unrelated lot carries a posting of its own"
    held = (await _state(session, auth, cn))["return_received_items"]
    await emit_event(session, company_id=auth["company_id"], entity_id=cn, entity_type="doc",
                     event_type="doc.updated",
                     data={"fields_changed": {"return_received_items": {
                         "old": held, "new": [*held, {"item_id": other, "sku": f"{sku}-X", "quantity": 1.0,
                                                      "cost_total": 80.0}]}}},
                     actor_id=auth["user_id"], location_id=None, source="api",
                     idempotency_key=f"forge-{uuid.uuid4().hex}")
    await session.commit()

    u = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert u.status_code == 200, u.text
    assert u.json()["item_ids"] == [own], u.text
    assert (await _state(session, auth, other))["status"] == "available"
    assert (await _state(session, auth, own))["status"] == "archived"
    assert await _journals_naming(session, auth, other_entries) == []
    await assert_settled(client, session, auth)


async def test_an_undo_with_only_a_forged_lot_left_has_nothing_to_undo(client, session, auth):
    """After its own receipt is undone, a memo whose stored goods name a lot no receipt of it
    created has nothing to undo: refused, and the lot stays as it was."""
    sku = f"UOF-{uuid.uuid4().hex[:4]}"
    cn, _ = await _sold_and_returned(client, auth, sku)
    u = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert u.status_code == 200, u.text
    other = await _lot(client, auth, f"{sku}-X", 1, 50.0)
    await emit_event(session, company_id=auth["company_id"], entity_id=cn, entity_type="doc",
                     event_type="doc.updated",
                     data={"fields_changed": {"return_received_items": {
                         "old": [], "new": [{"item_id": other, "sku": f"{sku}-X", "quantity": 1.0}]}}},
                     actor_id=auth["user_id"], location_id=None, source="api",
                     idempotency_key=f"forge-{uuid.uuid4().hex}")
    await session.commit()
    again = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert again.status_code == 409, again.text
    assert (await _state(session, auth, other))["status"] == "available"


async def test_a_receipt_as_earlier_releases_recorded_it_still_undoes(client, session, auth):
    """Receipts recorded before this release carry the same events (the lot's creation names
    the memo, the memo's receipt lists the lot): undo, receive again and undo again all hold."""
    sku = f"UOH-{uuid.uuid4().hex[:4]}"
    cn, own = await _sold_and_returned(client, auth, sku)
    session.expire_all()
    made = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == own,
        LedgerEntry.event_type == "item.created"))).scalar_one()
    assert made.metadata_["source_return_cn"] == cn
    u = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert u.status_code == 200 and u.json()["item_ids"] == [own], u.text
    r = await _return(client, auth, cn, sku, 1)
    assert r.status_code == 200, r.text
    second = r.json()["received_items"][0]["item_id"]
    u = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert u.status_code == 200 and u.json()["item_ids"] == [second], u.text
    await assert_settled(client, session, auth)
