# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""An item sold by a weight unit keeps weight = quantity and weight_unit = sell_by, the way
the UI shows it (issue #439): changing its unit or quantity, or transforming into it, never
leaves a hidden stale weight unit, and merge reads such items as the UI does."""
from __future__ import annotations

import uuid

import pytest
from celerp.models.projections import Projection
from test_cost_restatement import _state
from test_helpers import merge_items


async def _gram_item(client, auth, qty=200.0):
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"WU-{uuid.uuid4().hex[:6]}", "name": "Gold", "quantity": qty, "sell_by": "gram",
        "weight": qty, "weight_unit": "gram", "status": "available", "cost_total": 100.0})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _patch(client, auth, item, **changes):
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={
        "fields_changed": {k: {"old": None, "new": v} for k, v in changes.items()}})
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_changing_sell_by_then_quantity_keeps_the_weight_unit_in_step(client, session, auth):
    item = await _gram_item(client, auth)
    await _patch(client, auth, item, sell_by="carat")
    assert (await _state(session, auth, item))["weight_unit"] == "carat"
    await _patch(client, auth, item, quantity=1000)
    s = await _state(session, auth, item)
    assert (s["quantity"], s["sell_by"], s["weight"], s["weight_unit"]) == (1000, "carat", 1000, "carat")


@pytest.mark.asyncio
async def test_transform_into_a_weight_unit_takes_that_unit(client, session, auth):
    parent = await _gram_item(client, auth)
    r = await client.post(f"/items/{parent}/transform", headers=auth["headers"], json={
        "child_sku": f"WC-{uuid.uuid4().hex[:6]}", "child_category": "Gold", "child_sell_by": "carat",
        "child_quantity": 1000})
    assert r.status_code == 200, r.text
    child = r.json().get("child_id") or r.json().get("id")
    s = await _state(session, auth, child)
    assert (s["sell_by"], s["weight"], s["weight_unit"]) == ("carat", 1000, "carat")


@pytest.mark.asyncio
async def test_merge_reads_a_stale_weight_unit_as_the_sell_unit(client, session, auth):
    a, b = await _gram_item(client, auth, 10), await _gram_item(client, auth, 20)
    for item in (a, b):
        await _patch(client, auth, item, sell_by="carat")
    # An item a release before the fix left with its old hidden unit.
    session.expire_all()
    for item, unit in ((a, "gram"), (b, "carat")):
        row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": item})
        row.state = {**row.state, "weight_unit": unit}
    await session.flush()
    r = await merge_items(client, headers=auth["headers"],
                          json={"source_entity_ids": [a, b], "target_sku_from": a})
    assert r.status_code == 200, r.text
