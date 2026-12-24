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


async def _forge(session, auth, doc_id: str, **fields) -> None:
    """Write ``fields`` onto the document's stored state by an update event, as a path that
    bypasses the edit check would."""
    state = await _state(session, auth, doc_id)
    await emit_event(session, company_id=auth["company_id"], entity_id=doc_id, entity_type="doc",
                     event_type="doc.updated",
                     data={"fields_changed": {k: {"old": state.get(k), "new": v} for k, v in fields.items()}},
                     actor_id=auth["user_id"], location_id=None, source="api",
                     idempotency_key=f"forge-{uuid.uuid4().hex}")
    await session.commit()


async def test_a_receipt_undo_never_touches_a_lot_its_receipts_did_not_bring_in(client, session, auth):
    """A bill's stored receipts name an unrelated parcel and a top-up of an unrelated lot beside
    the parcel its receipt made: undoing the receipt archives only its own parcel and leaves the
    unrelated parcel and lot as they were."""
    from test_receipt_accounting import _doc, _finalize, _receive

    sku = f"URU-{uuid.uuid4().hex[:4]}"
    bill = await _doc(client, auth, "bill", [{"sku": sku, "name": "Fresh", "quantity": 3, "unit_price": 4.0}])
    await _finalize(client, auth, bill)
    r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": sku, "name": "Fresh", "quantity_received": 3})
    assert r.status_code == 200, r.text
    doc = await _state(session, auth, bill)
    [own] = doc["received_item_ids"]
    parcel = await _lot(client, auth, f"{sku}-P", 2, 20.0)
    topped = await _lot(client, auth, f"{sku}-T", 5, 50.0)
    unrelated = [*await _lot_entries(session, auth, parcel), *await _lot_entries(session, auth, topped)]
    entry = doc["received_items"][0]
    await _forge(session, auth, bill,
                 received_item_ids=[own, parcel],
                 received_items=[entry, {**entry, "sku": f"{sku}-P", "quantity_received": 2},
                                 {**entry, "item_id": topped, "sku": f"{sku}-T", "quantity_received": 1,
                                  "lot_quantity_added": 1.0, "lot_cost_added": 10.0}])

    u = await client.delete(f"/docs/{bill}/receive", headers=auth["headers"])
    assert u.status_code == 200, u.text
    assert u.json()["item_ids"] == [own], u.text
    assert (await _state(session, auth, own))["status"] == "archived"
    assert (await _state(session, auth, parcel))["status"] == "available"
    lot = await _state(session, auth, topped)
    assert float(lot["quantity"]) == 5.0, lot
    assert await _journals_naming(session, auth, unrelated) == []


async def test_a_receipt_undo_on_goods_no_receipt_of_its_own_brought_in_is_refused(client, session, auth):
    """A bill holding goods received on another document, with no receipt of its own (as a bill
    bought from a consignment holds them): undoing its receipt is refused and the goods stay."""
    from test_receipt_accounting import _doc, _finalize

    sku = f"URN-{uuid.uuid4().hex[:4]}"
    bill = await _doc(client, auth, "bill", [{"sku": sku, "name": "Bought", "quantity": 2, "unit_price": 4.0}])
    await _finalize(client, auth, bill)
    parcel = await _lot(client, auth, sku, 2, 8.0)
    await _forge(session, auth, bill, received_item_ids=[parcel], received_items=[
        {"po_line_index": 0, "sku": sku, "name": "Bought", "quantity_received": 2, "receive_as": "stock"}])

    u = await client.delete(f"/docs/{bill}/receive", headers=auth["headers"])
    assert u.status_code == 409, u.text
    assert "docs.undo_receipt_not_its_own" in u.text, u.text
    assert (await _state(session, auth, parcel))["status"] == "available"


async def test_voiding_a_vendor_credit_memo_undoes_only_the_return_that_raised_it(client, session, auth):
    """No new vendor credit memo can name the return it was raised for, and one whose stored state
    names a return another memo was raised for cannot undo that return when it is voided: the
    return stays, and voiding the memo the return raised still undoes it."""
    from test_receipt_accounting import _finalize, _return
    from test_supplier_return_settles_bill import _restated_bill

    doc, _, parcel = await _restated_bill(client, session, auth, from_order=False, cost=300.0)
    r = await client.post(f"/docs/{doc}/payment", headers=auth["headers"],
                          json={"amount": 50.0, "bank_account": "1111",
                                "payment_date": (await _state(session, auth, doc))["issue_date"]})
    assert r.status_code == 200, r.text
    r = await _return(client, auth, doc, parcel, 10)
    assert r.status_code == 200, r.text
    note = r.json()["supplier_credit_doc_id"]
    raised = await _state(session, auth, note)
    sent_back = await _state(session, auth, parcel)
    memo = {"doc_type": "debit_note", "contact_id": raised.get("contact_id") or "supplier:1",
            "original_doc_id": doc, "line_items": [{"name": "Credit", "quantity": 1, "unit_price": 1.0}]}
    r = await client.post("/docs", headers=auth["headers"], json={**memo, "source_return": raised["source_return"]})
    assert r.status_code == 422 and "source_return" in r.text, r.text
    r = await client.post("/docs", headers=auth["headers"], json=memo)
    assert r.status_code == 200, r.text
    other = r.json()["id"]
    await _finalize(client, auth, other)
    await _forge(session, auth, other, source_return=raised["source_return"])

    r = await client.post(f"/docs/{other}/void", headers=auth["headers"], json={})
    assert r.status_code == 409, r.text
    assert await _state(session, auth, parcel) == sent_back
    assert (await _state(session, auth, doc))["amount_outstanding"] == 0.0

    r = await client.post(f"/docs/{note}/void", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    assert (await _state(session, auth, doc))["amount_outstanding"] == 70.0
    assert (await _state(session, auth, parcel))["status"] != sent_back["status"]


async def test_a_write_off_undo_puts_back_only_what_its_own_run_disposed(client, session, auth):
    """A write-off undo puts back the lots its own write-off events disposed: a line edited to
    carry a disposal mark for another lot cannot make the undo put that lot back."""
    from test_posting_roles_kept_stock import _available, _ok, _single_status
    lot = await _available(client, auth, 10.0)
    other = await _available(client, auth, 10.0)
    assert (await _single_status(client, auth, other, "archived")).status_code == 200
    wo = (await _ok(client, auth, "POST", "/lists/writeoff", {"entity_ids": [lot]}))["id"]
    listed = await _ok(client, auth, "GET", f"/lists/{wo}")
    forged = [*listed["line_items"], {"item_id": other, "quantity": 1, "adjusted": True, "disposed_entity_id": other}]
    await _ok(client, auth, "PATCH", f"/lists/{wo}", {
        "fields_changed": {"line_items": {"new": forged}}, "expected_version": listed["version"]})
    await _ok(client, auth, "POST", f"/lists/{wo}/writeoff-line", {"item_id": lot, "qty_out": 1, "account": "6950"})
    await _ok(client, auth, "POST", f"/lists/{wo}/write-off")
    assert (await _state(session, auth, lot))["status"] == "disposed"

    await _ok(client, auth, "POST", f"/lists/{wo}/undo-write-off")
    assert (await _state(session, auth, lot))["status"] == "available"
    assert (await _state(session, auth, other))["status"] == "archived"
    assert not any(k in l for l in (await _state(session, auth, wo))["line_items"]
                   for k in ("adjusted", "disposed_entity_id", "disposed_qty"))


async def test_a_written_off_lot_takes_no_later_activity_so_its_undo_overwrites_none(client, session, auth):
    """Write-off and vendor credit memo void undos put a lot back with no check of what happened
    to it since, because a lot off the books ("disposed") takes no activity until that undo:
    a status edit or a quantity adjustment is refused with the way back."""
    from test_posting_roles_kept_stock import _available, _ok, _patch_status, _single_status
    from ui.i18n import refusal_text
    lot = await _available(client, auth, 10.0)
    wo = (await _ok(client, auth, "POST", "/lists/writeoff", {"entity_ids": [lot]}))["id"]
    await _ok(client, auth, "POST", f"/lists/{wo}/writeoff-line", {"item_id": lot, "qty_out": 1, "account": "6950"})
    await _ok(client, auth, "POST", f"/lists/{wo}/write-off")
    before = await _state(session, auth, lot)
    assert before["status"] == "disposed"
    for r in (await _single_status(client, auth, lot, "available"), await _patch_status(client, auth, lot, "available"),
              await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": 3})):
        assert r.status_code in (409, 422), r.text
        assert "Undo write-off" in refusal_text(r.json()["detail"]), r.text
    assert await _state(session, auth, lot) == before

    await _ok(client, auth, "POST", f"/lists/{wo}/undo-write-off")
    after = await _state(session, auth, lot)
    assert (after["status"], after["quantity"]) == ("available", before["quantity"])


async def test_a_count_undo_resets_only_what_its_own_count_moved(client, session, auth):
    """A stock count's undo sets back the lots its own adjustment events moved, to the quantity
    each event records: a line edited to carry an adjustment mark for a lot the count never moved
    cannot make the undo reset that lot."""
    from test_posting_roles_kept_stock import _ok
    loc = (await _ok(client, auth, "POST", "/companies/me/locations", {"name": f"W-{uuid.uuid4().hex[:4]}", "type": "warehouse"}))["id"]
    made = {}
    for name, qty in (("lot", 5), ("other", 3)):
        made[name] = (await _ok(client, auth, "POST", "/items", {
            "status": "available", "sku": f"CU-{uuid.uuid4().hex[:6]}", "name": name, "quantity": qty,
            "sell_by": "piece", "location_id": loc, "cost_total": qty * 10.0}))["id"]
    audit = (await _ok(client, auth, "POST", "/lists/audit", {"location_id": loc}))["id"]
    listed = await _ok(client, auth, "GET", f"/lists/{audit}")
    forged = [{**l, "adjusted": True, "prior_qty": 50, "counted_qty": 3, "adjustment_unit_cost": 10.0}
              if l.get("item_id") == made["other"] else l for l in listed["line_items"]]
    await _ok(client, auth, "PATCH", f"/lists/{audit}", {
        "fields_changed": {"line_items": {"new": forged}}, "expected_version": listed["version"]})
    await _ok(client, auth, "POST", f"/lists/{audit}/finalize")
    await _ok(client, auth, "PATCH", f"/lists/{audit}/line/{made['lot']}", {"counted_qty": 4})
    await _ok(client, auth, "POST", f"/lists/{audit}/adjust")
    assert (await _state(session, auth, made["lot"]))["quantity"] == 4

    await _ok(client, auth, "POST", f"/lists/{audit}/undo-adjust")
    assert (await _state(session, auth, made["lot"]))["quantity"] == 5
    assert (await _state(session, auth, made["other"]))["quantity"] == 3
