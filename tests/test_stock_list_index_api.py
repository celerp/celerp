# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""INV-026: the lists index says where a stock list's goods are and, to a role that may see
costs, what they are worth at cost. A count is at its own location; a write-off's goods are where
its items are; a transfer leaves from where its items are and, once moved, keeps where they left
from beside where they went. A role without view_inventory_costs never receives the value."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.asyncio


async def _location(client, h, name: str) -> str:
    r = await client.post("/companies/me/locations", headers=h, json={"name": name, "type": "warehouse"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _item(client, h, sku: str, location_id: str, qty: float, cost_total: float) -> str:
    r = await client.post("/items", headers=h, json={"sku": sku, "name": sku, "quantity": qty, "sell_by": "piece",
                                                      "location_id": location_id, "cost_total": cost_total, "status": "available"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _row(client, h, list_id: str) -> dict:
    rows = (await client.get("/lists?limit=200", headers=h)).json()["items"]
    return next(r for r in rows if r["id"] == list_id)


async def test_the_index_says_where_stock_lists_are_and_their_cost(client, session, auth):
    from test_company_settings_owners import _user_with_role
    h = auth["headers"]
    shop, store = await _location(client, h, "Front shop"), await _location(client, h, "Back store")
    ring = await _item(client, h, "IDX-RING", shop, 4, 40.0)   # 10 a unit
    bead = await _item(client, h, "IDX-BEAD", store, 10, 5.0)  # 0.5 a unit

    r = await client.post("/lists", headers=h, json={"list_type": "transfer", "line_items": [
        {"item_id": ring, "sku": "IDX-RING", "name": "IDX-RING", "quantity": 2}]})
    assert r.status_code == 200, r.text
    transfer = r.json()["id"]
    row = await _row(client, h, transfer)
    assert (row["locations"], row["to_location"]) == (["Front shop"], None)
    assert row["cost_value"] == "20.00"

    assert (await client.post(f"/lists/{transfer}/finalize", headers=h, json={})).status_code == 200
    r = await client.post(f"/lists/{transfer}/move", headers=h, json={"to_location_id": store})
    assert r.status_code == 200, r.text
    row = await _row(client, h, transfer)
    assert (row["locations"], row["to_location"]) == (["Front shop"], "Back store")

    r = await client.post("/lists/audit", headers=h, json={"location_id": store})
    assert r.status_code == 200, r.text
    row = await _row(client, h, r.json()["id"])
    assert (row["locations"], row["to_location"]) == (["Back store"], None)

    r = await client.post("/lists/writeoff", headers=h, json={"entity_ids": [bead], "quantities_from_selection": True})
    assert r.status_code == 200, r.text
    writeoff = r.json()["id"]
    row = await _row(client, h, writeoff)
    # Now both items are in the back store; the write-off's value is what it takes out.
    assert row["locations"] == ["Back store"]
    assert row["cost_value"] == "5.00"

    operator = await _user_with_role(client, session, h, "operator")
    row = await _row(client, operator, writeoff)
    assert row["locations"] == ["Back store"]
    assert "cost_value" not in row


async def test_a_repeated_move_keeps_where_the_goods_first_left_from(client, session, auth):
    """INV-026 (QA review): a move is repeatable, so a retry to the same place, or a further move,
    never records where the goods already went as where they left from; and a destination is never
    its own source, even when some of the goods already sit there."""
    h = auth["headers"]
    shop, store = await _location(client, h, "Front shop"), await _location(client, h, "Back store")
    ring = await _item(client, h, "RT-RING", shop, 4, 40.0)
    bead = await _item(client, h, "RT-BEAD", store, 2, 2.0)
    r = await client.post("/lists", headers=h, json={"list_type": "transfer", "line_items": [
        {"item_id": ring, "sku": "RT-RING", "name": "RT-RING", "quantity": 2},
        {"item_id": bead, "sku": "RT-BEAD", "name": "RT-BEAD", "quantity": 1}]})
    assert r.status_code == 200, r.text
    transfer = r.json()["id"]
    assert (await client.post(f"/lists/{transfer}/finalize", headers=h, json={})).status_code == 200
    for _ in range(2):
        r = await client.post(f"/lists/{transfer}/move", headers=h, json={"to_location_id": store})
        assert r.status_code == 200, r.text
        row = await _row(client, h, transfer)
        assert (row["locations"], row["to_location"]) == (["Front shop"], "Back store")
