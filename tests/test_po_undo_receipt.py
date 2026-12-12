# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Goods received on a purchase order can be undone, the same way as on a bill.

A receipt made by mistake on the order (one of four received) is taken back whole: the
parcel it made is archived, a lot it topped up gives the units back, the books it moved go
back, and the order reads as it did before the receipt. Goods that already left stock keep
the receipt in place: they go back by a return to the supplier.
"""
from __future__ import annotations

import uuid

import pytest
from fasthtml.common import to_xml

from test_cost_restatement import _item, _state
from test_receipt_accounting import _OPENING, _books, _doc, _finalize, _receive
from test_undo_receipt_moved_on import _sell_one, _split_one




async def _sent_po(client, auth, lines: list[dict]) -> str:
    po = await _doc(client, auth, "purchase_order", lines)
    r = await client.post(f"/docs/{po}/send", headers=auth["headers"], json={"sent_via": "manual"})
    assert r.status_code == 200, r.text
    return po


@pytest.mark.asyncio
async def test_undo_a_partial_po_receipt_into_a_new_parcel(client, session, auth):
    sku = f"POU-{uuid.uuid4().hex[:6]}"
    po = await _sent_po(client, auth, [{"sku": sku, "name": "Beads", "quantity": 4, "unit_price": 10.0}])
    assert (await _state(session, auth, po))["status"] == "sent"
    r = await _receive(client, auth, po, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 1})
    assert r.status_code == 200, r.text
    doc = await _state(session, auth, po)
    assert doc["status"] == "partially_received"
    [parcel] = doc["received_item_ids"]
    assert await _books(session, auth, "1130-P", "2110") == {"1130-P": 10.0, "2110": -10.0}

    r = await client.delete(f"/docs/{po}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert (await _state(session, auth, parcel))["status"] == "archived"
    doc = await _state(session, auth, po)
    assert (doc["doc_type"], doc["status"]) == ("purchase_order", "sent")
    assert doc["received_items"] == [] and doc["received_item_ids"] == []
    assert doc["line_items"][0]["quantity_received"] == 0
    assert await _books(session, auth, "1130-P", "2110") == {"1130-P": 0.0, "2110": 0.0}

    # The order can be received again, as if the mistake never happened.
    r = await _receive(client, auth, po, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 4})
    assert r.status_code == 200, r.text
    assert (await _state(session, auth, po))["status"] == "received"
    assert await _books(session, auth, "1130-P", "2110") == {"1130-P": 40.0, "2110": -40.0}


@pytest.mark.asyncio
async def test_undo_a_po_receipt_onto_a_lot_on_hand(client, session, auth):
    lot = await _item(client, auth, _OPENING, qty=10)
    po = await _doc(client, auth, "purchase_order", [{"item_id": lot, "name": "Lot", "quantity": 4, "unit_price": 14.0}])
    r = await _receive(client, auth, po, {"po_line_index": 0, "item_id": lot, "quantity_received": 1})
    assert r.status_code == 200, r.text
    assert (await _state(session, auth, po))["status"] == "partially_received"
    assert await _books(session, auth, "1130-OB", "2110") == {"1130-OB": _OPENING + 14.0, "2110": -14.0}

    r = await client.delete(f"/docs/{po}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    state = await _state(session, auth, lot)
    assert (state["quantity"], state["cost_base"]) == (10, _OPENING)
    assert (await _state(session, auth, po))["status"] == "draft"
    assert await _books(session, auth, "1130-OB", "2110") == {"1130-OB": _OPENING, "2110": 0.0}


@pytest.mark.asyncio
async def test_undo_a_po_receipt_is_refused_once_its_goods_left_stock(client, session, auth):
    po = await _sent_po(client, auth, [{"sku": "UNDO-G", "name": "Goods", "quantity": 4, "unit_price": 10.0}])
    r = await _receive(client, auth, po, {"po_line_index": 0, "sku": "UNDO-G", "name": "Goods", "quantity_received": 2})
    assert r.status_code == 200, r.text
    [parcel] = (await _state(session, auth, po))["received_item_ids"]
    await _sell_one(client, auth, parcel)

    r = await client.delete(f"/docs/{po}/receive", headers=auth["headers"])
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "docs.undo_receipt_units_sold"
    doc = await _state(session, auth, po)
    assert (doc["status"], doc["received_item_ids"]) == ("partially_received", [parcel])


@pytest.mark.asyncio
async def test_po_finalized_after_an_undone_receipt_books_only_what_was_not_received(client, session, auth):
    sku = f"POF-{uuid.uuid4().hex[:6]}"
    po = await _sent_po(client, auth, [{"sku": sku, "name": "Beads", "quantity": 4, "unit_price": 10.0}])

    async def receive(qty):
        r = await _receive(client, auth, po, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": qty})
        assert r.status_code == 200, r.text

    await receive(1)
    assert (await client.delete(f"/docs/{po}/receive", headers=auth["headers"])).status_code == 200
    await receive(3)
    assert await _books(session, auth, "1130-P", "2110") == {"1130-P": 30.0, "2110": -30.0}
    await _finalize(client, auth, po)
    doc = await _state(session, auth, po)
    assert doc["doc_type"] == "bill"
    # The bill books the one unit still to come; the three received are booked once.
    assert await _books(session, auth, "1130-P", "2110") == {"1130-P": 40.0, "2110": -40.0}
    assert doc["amount_outstanding"] == pytest.approx(40.0)



@pytest.mark.asyncio
async def test_undo_a_po_receipt_in_a_closed_period_reverses_on_the_next_open_day(client, session, auth, monkeypatch):
    # The receipt's entry stays in the closed period it was booked in; the undo reverses it on
    # the first open business day, as any void of a locked entry does (posting_dates.void_reversal).
    from datetime import date, datetime, timedelta, timezone

    from celerp.services.auto_je import _doc_receipt_jes
    from celerp.services.company_lock import locked_company
    from test_posting_roles_older_stock import _clock

    sku = f"POU-{uuid.uuid4().hex[:6]}"
    po = await _sent_po(client, auth, [{"sku": sku, "name": "Beads", "quantity": 4, "unit_price": 10.0}])
    r = await _receive(client, auth, po, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 2})
    assert r.status_code == 200, r.text
    [entry] = [row.entity_id for row in await _doc_receipt_jes(session, auth["company_id"], po)]
    booked_on = (await _state(session, auth, entry))["ts"][:10]
    company = await locked_company(session, auth["company_id"])
    company.settings = {**company.settings, "timezone": "UTC", "lock_date": booked_on}
    await session.commit()
    next_day = date.fromisoformat(booked_on) + timedelta(days=1)
    _clock(monkeypatch, datetime(next_day.year, next_day.month, next_day.day, 12, tzinfo=timezone.utc), next_day)

    r = await client.delete(f"/docs/{po}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    session.expire_all()
    voided = await _state(session, auth, entry)
    assert (voided["status"], voided["ts"][:10], voided["reversed_on"]) == ("void", booked_on, next_day.isoformat()), voided
    assert await _books(session, auth, "1130-P", "2110") == {"1130-P": 0.0, "2110": 0.0}
    assert (await _state(session, auth, po))["line_items"][0]["quantity_received"] == 0

def _po_page(**state) -> str:
    from ui.routes.documents import _doc_detail

    return to_xml(_doc_detail({
        "entity_id": "doc:PO-1", "doc_type": "purchase_order", "ref_id": "PO-1",
        "line_items": [{"quantity": 4, "quantity_received": 1, "name": "Beads", "line_id": "l1", "sku": "B"}],
        **state,
    }, role="owner"))


def test_po_page_offers_undo_receipt_after_a_partial_receive():
    html = _po_page(status="partially_received", received_items=[{"quantity_received": 1, "sku": "B"}],
                    undo_receipt_refused=False)
    assert 'hx-delete="/docs/doc:PO-1/receive"' in html
    assert "Undo receipt" in html


def test_undo_receipt_confirm_names_the_document_it_is_on():
    from ui.i18n import t
    from ui.routes.documents import _doc_detail

    received = [{"quantity_received": 1, "sku": "B"}]
    po = _po_page(status="partially_received", received_items=received, undo_receipt_refused=False)
    assert "Undo everything received on this purchase order?" in po
    assert "bill" not in t("documents.undo_receipt_confirm_po")
    bill = to_xml(_doc_detail({"entity_id": "doc:BILL-1", "doc_type": "bill", "ref_id": "BILL-1", "status": "final",
                               "line_items": [{"quantity": 4, "name": "Beads"}], "received_items": received,
                               "undo_receipt_refused": False},
                              role="owner"))
    assert "Undo everything received on this bill?" in bill


def test_po_page_has_no_undo_receipt_when_nothing_was_received():
    html = _po_page(status="sent", received_items=[], line_items=[{"quantity": 4, "name": "Beads", "line_id": "l1"}])
    assert 'hx-delete="/docs/doc:PO-1/receive"' not in html


def test_po_page_has_no_undo_receipt_when_the_api_would_refuse():
    html = _po_page(status="partial_returned", received_items=[{"quantity_received": 1, "sku": "B"}],
                    undo_receipt_refused=True)
    assert 'hx-delete="/docs/doc:PO-1/receive"' not in html


@pytest.mark.asyncio
@pytest.mark.parametrize("doc_type", ["purchase_order", "bill"])
@pytest.mark.parametrize("take", [_sell_one, _split_one])
async def test_no_undo_receipt_control_once_received_goods_moved_on(client, session, auth, doc_type, take):
    from ui.routes.documents import _doc_detail

    lines = [{"sku": "UNDO-G", "name": "Goods", "quantity": 4, "unit_price": 10.0}]
    if doc_type == "purchase_order":
        doc_id = await _sent_po(client, auth, lines)
    else:
        doc_id = await _doc(client, auth, "bill", lines)
        await _finalize(client, auth, doc_id)
    r = await _receive(client, auth, doc_id,
                       {"po_line_index": 0, "sku": "UNDO-G", "name": "Goods", "quantity_received": 2})
    assert r.status_code == 200, r.text
    [parcel] = (await _state(session, auth, doc_id))["received_item_ids"]

    async def page() -> str:
        doc = (await client.get(f"/docs/{doc_id}", headers=auth["headers"])).json()
        return to_xml(_doc_detail(doc, role="owner"))

    assert f'hx-delete="/docs/{doc_id}/receive"' in await page()

    await take(client, auth, parcel)
    assert f'hx-delete="/docs/{doc_id}/receive"' not in await page()
    # The page offers no control exactly because the API refuses.
    r = await client.delete(f"/docs/{doc_id}/receive", headers=auth["headers"])
    assert r.status_code in (409, 422), r.text


def test_po_page_has_no_undo_receipt_without_permission():
    from ui.routes.documents import _doc_detail

    html = to_xml(_doc_detail({
        "entity_id": "doc:PO-1", "doc_type": "purchase_order", "ref_id": "PO-1", "status": "partially_received",
        "line_items": [{"quantity": 4, "quantity_received": 1, "name": "Beads"}],
        "received_items": [{"quantity_received": 1}],
    }, role="viewer"))
    assert 'hx-delete="/docs/doc:PO-1/receive"' not in html
