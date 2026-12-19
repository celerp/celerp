# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Every physical inventory change keeps what each inventory account carries equal to the stock
recorded on it, measured on the lots as they are persisted after the change: two lots that
each book to the cent merge into one lot the account still carries to the cent, and a merged
value the books cannot store is refused with nothing written."""
from __future__ import annotations

import uuid

import pytest

from stock_books import assert_settled
from test_helpers import merge_items

pytestmark = pytest.mark.asyncio


async def _lot(client, auth, cost: str) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"PSV-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 1, "sell_by": "piece",
        "status": "available", "cost_total": cost})
    assert r.status_code == 200, r.text
    return r.json()["id"]


@pytest.mark.parametrize(("cost", "status"), [("0.004", 200), ("0.005", 200), ("450000000000000.06", 422)])
async def test_merge_keeps_each_account_equal_to_its_stock(client, session, auth, cost, status):
    lots = [await _lot(client, auth, cost), await _lot(client, auth, cost)]
    await assert_settled(client, session, auth)
    r = await merge_items(client, headers=auth["headers"], json={"source_entity_ids": lots, "target_sku_from": lots[0]})
    assert r.status_code == status, r.text
    if status == 422:
        assert "900,000,000,000,000.12" in r.text or "900000000000000.12" in r.text, r.text
        await assert_settled(client, session, auth)
        return
    await assert_settled(client, session, auth)
    r = await client.post(f"/items/{r.json()['id']}/undo-merge", headers=auth["headers"])
    assert r.status_code == 200, r.text
    await assert_settled(client, session, auth)


@pytest.mark.parametrize("cost", ["0.015", "0.005", "100"])
async def test_cost_edit_count_split_and_transform_keep_each_account_equal_to_its_stock(client, session, auth, cost):
    """The same relation through every other physical change of one lot: a cost edit, a count
    down and back, a split and a transform at a restated cost, each at values whose cents do
    not divide evenly."""
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"PSV-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 3, "sell_by": "piece",
        "status": "available", "cost_total": 1})
    assert r.status_code == 200, r.text
    lot = r.json()["id"]
    r = await client.patch(f"/items/{lot}", headers=auth["headers"], json={"fields_changed": {"cost_total": {"new": float(cost)}}})
    assert r.status_code == 200, r.text
    await assert_settled(client, session, auth)
    for qty in (2, 3, 2, 3):
        r = await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": qty})
        assert r.status_code == 200, r.text
        await assert_settled(client, session, auth)
    r = await client.post(f"/items/{lot}/split", headers=auth["headers"], json={"children": [{"quantity": 1}]})
    assert r.status_code == 200, r.text
    await assert_settled(client, session, auth)
    r = await client.post(f"/items/{lot}/transform", headers=auth["headers"], json={
        "child_sku": f"PSV-{uuid.uuid4().hex[:6]}", "child_category": "Processed", "child_sell_by": "piece",
        "child_quantity": 2, "child_cost_total": 0.005})
    assert r.status_code == 200, r.text
    await assert_settled(client, session, auth)


async def test_a_count_writes_off_lots_whose_total_a_float_cannot_hold(client, session, auth):
    """Two lots of 450,000,000,000,000.06 counted to zero post shrinkage of exactly their sum:
    the posting step writes the total as the parts a stored float keeps, as fulfilment does."""
    r = await client.post("/companies/me/locations", headers=auth["headers"], json={"name": f"PSV-{uuid.uuid4().hex[:6]}", "type": "warehouse"})
    assert r.status_code == 200, r.text
    loc = r.json()["id"]
    lots = []
    for _ in range(2):
        r = await client.post("/items", headers=auth["headers"], json={
            "sku": f"PSV-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 1, "sell_by": "piece",
            "status": "available", "cost_total": "450000000000000.06", "location_id": loc})
        assert r.status_code == 200, r.text
        lots.append(r.json()["id"])
    r = await client.post("/lists/audit", headers=auth["headers"], json={"location_id": loc})
    assert r.status_code == 200, r.text
    audit = r.json()["id"]
    assert (await client.post(f"/lists/{audit}/finalize", headers=auth["headers"])).status_code == 200
    for lot in lots:
        r = await client.patch(f"/lists/{audit}/line/{lot}", headers=auth["headers"], json={"counted_qty": 0})
        assert r.status_code == 200, r.text
    r = await client.post(f"/lists/{audit}/adjust", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert r.json()["shrinkage_value"] == "900000000000000.12"
    await assert_settled(client, session, auth)
