"""Return to vendor on the item page: the same form sent twice counts once, the return finds the
document the goods stand on now, and goods with no one document go back on the item alone."""
from __future__ import annotations

import re

import pytest

from test_consignment_in_sale import _consign, _customer_return, _sell, _state
from test_list_old_rule_total_ui import _browser, _token
from test_return_to_vendor_from_item import _loose
from test_supplier_return_after_customer_return import _bought

pytestmark = pytest.mark.asyncio


async def _form(ui, lot: str) -> dict:
    """The fields of the item page's own Return to Vendor form."""
    page = (await ui.get(f"/inventory/{lot}")).text
    form = re.search(rf'<form[^>]*hx-post="/api/items/{re.escape(lot)}/return-to-vendor".*?</form>', page, re.S)
    assert form, "the page offers no return to vendor"
    fields = {}
    for tag in re.findall(r"<input[^>]*>", form.group(0)):
        value = re.search(r'value="([^"]*)"', tag)
        fields[re.search(r'name="([^"]*)"', tag).group(1)] = value.group(1) if value else ""
    return fields


async def _send(ui, lot: str, **typed) -> dict:
    sent = {**await _form(ui, lot), **typed}
    r = await ui.post(f"/api/items/{lot}/return-to-vendor", data=sent)
    assert r.status_code == 204, r.text
    return sent


async def _source(client, auth, lot: str) -> str | None:
    return (await client.get(f"/items/{lot}", headers=auth["headers"])).json().get("source_doc")


async def test_item_return_retry_after_lost_response_counts_once(client, session, auth):
    bill, lot = await _bought(client, session, auth, "bill", qty=10)
    loose = await _loose(client, auth, 10)
    async with _browser(_token(auth)) as ui:
        for item in (lot, loose):
            sent = await _send(ui, item, quantity="2")
            r = await ui.post(f"/api/items/{item}/return-to-vendor", data=sent)
            assert r.status_code == 204, r.text
            assert (await _state(session, auth, item))["quantity"] == 8
    assert float((await _state(session, auth, bill))["amount_outstanding"]) == 40


@pytest.mark.parametrize("kind", ["bill", "converted"])
async def test_item_vendor_return_after_customer_return_uses_original_bill(client, session, auth, kind):
    bill, lot = await _bought(client, session, auth, kind)
    owed = float((await _state(session, auth, bill))["amount_outstanding"])
    sale = await _sell(client, session, auth, lot)
    back = await _customer_return(client, session, auth, sale, lot, 2)
    assert await _source(client, auth, back) == bill
    async with _browser(_token(auth)) as ui:
        await _send(ui, back, quantity="2")
    assert (await _state(session, auth, back))["status"] == "disposed"
    assert owed > 0 and float((await _state(session, auth, bill))["amount_outstanding"]) == 0


async def _order_into(client, auth, lot: str, qty: float) -> str:
    """A purchase order whose ``qty`` units were received into the lot on hand ``lot``."""
    sku = (await client.get(f"/items/{lot}", headers=auth["headers"])).json()["sku"]
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "purchase_order", "contact_id": "supplier:1", "total": qty * 5,
        "line_items": [{"item_id": lot, "sku": sku, "name": "Lot", "quantity": qty, "unit_price": 5.0,
                        "line_total": qty * 5}]})
    assert r.status_code == 200, r.text
    po = r.json()["id"]
    r = await client.post(f"/docs/{po}/send", headers=auth["headers"], json={"sent_via": "manual"})
    assert r.status_code == 200, r.text
    r = await client.post(f"/docs/{po}/receive", headers=auth["headers"], json={"location_id": "", "received_items": [
        {"item_id": lot, "sku": sku, "name": "Lot", "quantity_received": qty, "po_line_index": 0,
         "receive_as": "stock", "cost_price": 5.0}]})
    assert r.status_code == 200, r.text
    return po


async def test_loose_and_multi_receipt_lots_offer_item_only_return(client, session, auth):
    loose, shared = await _loose(client, auth, 10), await _loose(client, auth, 4)
    orders = [await _order_into(client, auth, shared, 3) for _ in range(2)]
    before = [await _state(session, auth, po) for po in orders]
    assert (await _state(session, auth, shared))["quantity"] == 10
    async with _browser(_token(auth)) as ui:
        for lot in (loose, shared):
            await _send(ui, lot, quantity="2", reason="Wrong colour")
            assert (await _state(session, auth, lot))["quantity"] == 8
            assert "Wrong colour" in (await ui.get(f"/inventory/{lot}/history")).text
    assert [await _state(session, auth, po) for po in orders] == before


async def test_receiving_document_tracks_purchase_and_undo(client, session, auth):
    bill, lot = await _bought(client, session, auth, "converted", qty=3)
    assert await _source(client, auth, lot) == bill
    async with _browser(_token(auth)) as ui:
        await _send(ui, lot, quantity="1")
    assert (await _state(session, auth, lot))["quantity"] == 2

    shared = await _loose(client, auth, 4)
    undone = await _order_into(client, auth, shared, 3)
    r = await client.delete(f"/docs/{undone}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert await _source(client, auth, shared) is None
    again = await _order_into(client, auth, shared, 3)
    assert await _source(client, auth, shared) == again


async def test_partial_vendor_return_reason_visible_on_parent(client, session, auth):
    _con, lot = await _consign(client, session, auth, qty=10, cost_price=4.0)
    async with _browser(_token(auth)) as ui:
        await _send(ui, lot, quantity="2", reason="Damaged clasp")
        assert "Damaged clasp" in (await ui.get(f"/inventory/{lot}/history")).text
