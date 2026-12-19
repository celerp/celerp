# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A repeat delivery of a merge gets the first merge's result, but once that merge was undone its
result no longer exists as stock: the repeat is refused, and the lots stay as the undo left them."""
from __future__ import annotations

import uuid

import pytest

from stock_books import assert_settled
from test_cost_restatement import _state
from test_posting_roles_merge import _lot
from ui.i18n import refusal_text


@pytest.mark.asyncio
async def test_replaying_an_undone_merge_is_refused(session, client, auth):
    h = auth["headers"]
    a, b = await _lot(client, auth, 10.0), await _lot(client, auth, 20.0)
    body = {"source_entity_ids": [a, b], "target_sku_from": a, "idempotency_key": f"k-{uuid.uuid4().hex}"}
    fp = (await client.post("/items/merge/preview", headers=h, json=body)).json()["plan_fingerprint"]
    first = await client.post("/items/merge", headers=h, json={**body, "plan_fingerprint": fp})
    assert first.status_code == 200, first.text
    merged = first.json()["id"]
    again = await client.post("/items/merge", headers=h, json={**body, "plan_fingerprint": fp})
    assert (again.status_code, again.json()["id"]) == (200, merged), again.text
    assert (await client.post(f"/items/{merged}/undo-merge", headers=h)).status_code == 200

    r = await client.post("/items/merge", headers=h, json={**body, "plan_fingerprint": fp})
    assert r.status_code == 409, r.text
    assert refusal_text(r.json()["detail"]) == "This merge was undone. Review the merge again."
    assert (await _state(session, auth, merged))["status"] == "archived"
    for lot in (a, b):
        assert (await _state(session, auth, lot))["status"] == "available"
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_a_merge_whose_item_changed_since_is_not_undone(session, client, auth):
    """Undo merge never overwrites what happened after the merge: once the merged item has
    changed, the undo is refused and every lot stays as it is; the merged-away lots take no
    adjustment meanwhile, so they come back as they left."""
    h = auth["headers"]
    a, b = await _lot(client, auth, 10.0), await _lot(client, auth, 20.0)
    body = {"source_entity_ids": [a, b], "target_sku_from": a, "idempotency_key": f"k-{uuid.uuid4().hex}"}
    fp = (await client.post("/items/merge/preview", headers=h, json=body)).json()["plan_fingerprint"]
    r = await client.post("/items/merge", headers=h, json={**body, "plan_fingerprint": fp})
    assert r.status_code == 200, r.text
    merged = r.json()["id"]
    r = await client.post(f"/items/{a}/adjust", headers=h, json={"new_qty": 0})
    assert r.status_code == 422 and r.json()["detail"]["message_key"] == "inventory.err_left_books_merged", r.text
    qty = (await _state(session, auth, merged))["quantity"]
    assert (await client.post(f"/items/{merged}/adjust", headers=h, json={"new_qty": qty - 1})).status_code == 200
    before = {lot: await _state(session, auth, lot) for lot in (merged, a, b)}

    r = await client.post(f"/items/{merged}/undo-merge", headers=h)
    assert r.status_code == 409, r.text
    assert refusal_text(r.json()["detail"]) == (
        "This merge can no longer be undone: the merged item has changed since it was made.")
    assert {lot: await _state(session, auth, lot) for lot in (merged, a, b)} == before
    await assert_settled(client, session, auth)
