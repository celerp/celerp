# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Return Goods on a purchase order (PUR-004): goods go back once received, whatever is left to
receive, never more than came in, once per idempotency key, and only for a user who may."""
from __future__ import annotations

import uuid

import pytest

from test_cost_restatement import _state
from test_helpers import invite_user
from test_receipt_accounting import _books, _doc, _receive, _return


async def _received_po(client, session, auth, ordered: float = 10, received: float = 10):
    po = await _doc(client, auth, "purchase_order", [
        {"sku": f"RET-{uuid.uuid4().hex[:6]}", "name": "Beads", "quantity": ordered, "unit_price": 5.0},
    ])
    if received:
        sku = (await _state(session, auth, po))["line_items"][0]["sku"]
        r = await _receive(client, auth, po, {"po_line_index": 0, "sku": sku, "name": "Beads",
                                               "quantity_received": received})
        assert r.status_code == 200, r.text
    return po


@pytest.mark.asyncio
async def test_return_three_then_seven_moves_status_and_books(client, session, auth):
    po = await _received_po(client, session, auth)
    [lot] = (await _state(session, auth, po))["received_item_ids"]

    line = (await client.get(f"/docs/{po}", headers=auth["headers"])).json()["line_items"][0]
    assert (line["quantity_received"], line["quantity_sent_back"], line["returnable_quantity"]) == (10, 0, 10)

    assert (await _return(client, auth, po, lot, 3)).status_code == 200
    doc = (await client.get(f"/docs/{po}", headers=auth["headers"])).json()
    assert doc["status"] == "partial_returned"
    line = doc["line_items"][0]
    assert (line["quantity_sent_back"], line["returnable_quantity"]) == (3, 7)
    # Goods going back are Dr AP / Cr Inventory, at what they came in for.
    assert await _books(session, auth, "1130-P", "2110") == {"1130-P": 35.0, "2110": -35.0}

    assert (await _return(client, auth, po, lot, 7)).status_code == 200
    assert (await client.get(f"/docs/{po}", headers=auth["headers"])).json()["status"] == "returned"
    assert await _books(session, auth, "1130-P", "2110") == {"1130-P": 0.0, "2110": 0.0}


@pytest.mark.asyncio
async def test_over_return_is_refused(client, session, auth):
    po = await _received_po(client, session, auth)
    [lot] = (await _state(session, auth, po))["received_item_ids"]
    r = await _return(client, auth, po, lot, 11)
    assert r.status_code == 422, r.text
    assert (await _state(session, auth, po)).get("returned_items") in (None, [])


@pytest.mark.asyncio
async def test_nothing_received_offers_and_takes_nothing(client, session, auth):
    po = await _received_po(client, session, auth, received=0)
    line = (await client.get(f"/docs/{po}", headers=auth["headers"])).json()["line_items"][0]
    assert not line.get("returnable_quantity")
    r = await client.post(f"/docs/{po}/return-items", headers=auth["headers"],
                          json={"lines": [{"line_id": line.get("line_id") or "x", "quantity_returned": 1}]})
    assert r.status_code in (409, 422), r.text


@pytest.mark.asyncio
async def test_same_idempotency_key_returns_once(client, session, auth):
    po = await _received_po(client, session, auth)
    [lot] = (await _state(session, auth, po))["received_item_ids"]
    key = str(uuid.uuid4())
    for _ in range(2):
        assert (await _return(client, auth, po, lot, 4, key=key)).status_code == 200
    assert sum(x["quantity_returned"] for x in (await _state(session, auth, po))["returned_items"]) == 4


@pytest.mark.asyncio
async def test_viewer_may_not_return(client, session, auth):
    po = await _received_po(client, session, auth)
    [lot] = (await _state(session, auth, po))["received_item_ids"]
    viewer = await invite_user(client, session, auth["headers"], f"v{uuid.uuid4().hex[:6]}@ret.test", "viewer")
    r = await client.post(f"/docs/{po}/return-items", headers={"Authorization": f"Bearer {viewer}"},
                          json={"items": [{"item_id": lot, "quantity_returned": 1}]})
    assert r.status_code == 403, r.text


@pytest.mark.asyncio
async def test_lines_sharing_a_lot_each_count_their_own_returns(client, session, auth):
    """Two lines of one product can land in one lot; what went back is counted once, not per line."""
    sku = f"RET-{uuid.uuid4().hex[:6]}"
    po = await _doc(client, auth, "purchase_order", [
        {"sku": sku, "name": "Beads", "quantity": 4, "unit_price": 5.0},
        {"sku": sku, "name": "Beads", "quantity": 6, "unit_price": 5.0}])
    for index, qty in ((0, 4), (1, 6)):
        r = await _receive(client, auth, po, {"po_line_index": index, "sku": sku, "name": "Beads", "quantity_received": qty})
        assert r.status_code == 200, r.text
    lot = (await _state(session, auth, po))["received_item_ids"][0]
    assert (await _return(client, auth, po, lot, 3)).status_code == 200
    lines = (await client.get(f"/docs/{po}", headers=auth["headers"])).json()["line_items"]
    traced = [l for l in lines if "quantity_sent_back" in l]
    assert sum(l["quantity_sent_back"] for l in traced) == 3
    assert [l["quantity_brought_in"] for l in traced] == [4, 6][:len(traced)]
