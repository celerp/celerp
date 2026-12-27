# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Splitting or transforming an item never makes stock that cannot exist.

From an item of 10 pieces weighing 100 g, a split cannot make a new item of no or negative
goods, pieces or weight, or new items heavier than the original. A new item nobody weighed is
allowed: the weight left is then unknown and the answer says so. A transformed product counts
its own pieces, never those of the item it came from.
"""
from __future__ import annotations

import pytest

from test_lot_split_invariants import _new_item, _pieces, _st

pytestmark = pytest.mark.asyncio

_LOT = {"quantity": 10, "weight": 100, "weight_unit": "gram", "attributes": {"pieces": 10}}


async def _split(client, auth, eid, *children, **kw):
    return await client.post(f"/items/{eid}/split", headers=auth["headers"], json={"children": list(children), **kw})


@pytest.mark.parametrize("children, says", [
    ([{"quantity": -3}], "greater than zero"),
    ([{"quantity": 0, "weight": 20}], "greater than zero"),
    ([{"quantity": 3, "weight": -5}], "below zero"),
    ([{"quantity": 3, "attributes": {"pieces": -3}}], "split_pieces_not_whole"),
    ([{"quantity": 3, "weight": 120}], "120"),
    ([{"quantity": 3, "weight": 60}, {"quantity": 3, "weight": 60}], "120"),
])
async def test_a_split_that_cannot_exist_is_refused_and_changes_nothing(client, session, auth, children, says):
    eid = await _new_item(client, auth, **_LOT)
    before = await _st(session, auth, eid)
    r = await _split(client, auth, eid, *children)
    assert r.status_code == 422, r.text
    assert says in r.text
    assert await _st(session, auth, eid) == before


@pytest.mark.parametrize("child, kw", [
    ({"quantity": 3}, {}),
    ({"quantity": 3, "weight": 0}, {"mother_weight": 100}),   # what the split form posts untouched
])
async def test_an_unweighed_new_item_leaves_the_rest_unknown_and_says_so(client, session, auth, child, kw):
    eid = await _new_item(client, auth, **_LOT)
    r = await _split(client, auth, eid, child, idempotency_key="split-once", **kw)
    assert r.status_code == 200, r.text
    assert [n["message_key"] for n in r.json()["notices"]] == ["inventory.split_rest_unweighed"]
    lot, new = await _st(session, auth, eid), await _st(session, auth, r.json()["children"][0]["id"])
    assert (lot["quantity"], lot.get("weight")) == (7, None)
    assert (new["quantity"], new.get("weight")) == (3, None)
    again = await _split(client, auth, eid, child, idempotency_key="split-once", **kw)
    assert again.json()["notices"] == r.json()["notices"]


async def test_the_rest_weighed_again_keeps_its_measured_weight(client, session, auth):
    eid = await _new_item(client, auth, **_LOT)
    r = await _split(client, auth, eid, {"quantity": 3}, mother_weight=68)
    assert r.status_code == 200, r.text
    assert r.json()["notices"] == []
    assert (await _st(session, auth, eid))["weight"] == 68


async def test_weighed_new_items_leave_the_remainder(client, session, auth):
    eid = await _new_item(client, auth, **_LOT)
    r = await _split(client, auth, eid, {"quantity": 3, "weight": 30}, {"quantity": 2, "weight": 20})
    assert r.status_code == 200, r.text
    lot = await _st(session, auth, eid)
    assert (lot["quantity"], lot["weight"], _pieces(lot), r.json()["notices"]) == (5, 50, 5, [])


async def test_one_uncounted_new_item_leaves_the_piece_count_unknown(client, session, auth):
    eid = await _new_item(client, auth, sell_by="gram", quantity=100, attributes={"pieces": 10})
    r = await _split(client, auth, eid, {"quantity": 30, "pieces": 3}, {"quantity": 20})
    assert r.status_code == 200, r.text
    assert _pieces(await _st(session, auth, eid)) is None


@pytest.mark.parametrize("body, pieces", [
    ({"child_sell_by": "piece", "child_quantity": 4}, 4),
    ({"child_sell_by": "gram", "child_quantity": 80}, None),
    ({"child_sell_by": "gram", "child_quantity": 80, "child_pieces": 6}, 6),
])
async def test_a_transformed_product_has_its_own_piece_count(client, session, auth, body, pieces):
    eid = await _new_item(client, auth, **_LOT)
    r = await client.post(f"/items/{eid}/transform", headers=auth["headers"],
                          json={"child_sku": "MADE", "child_category": "Processed", **body})
    assert r.status_code == 200, r.text
    assert _pieces(await _st(session, auth, r.json()["child_id"])) == pieces


async def test_a_transformed_product_cannot_weigh_less_than_nothing(client, auth):
    eid = await _new_item(client, auth, **_LOT)
    r = await client.post(f"/items/{eid}/transform", headers=auth["headers"], json={
        "child_sku": "MADE", "child_category": "Processed", "child_sell_by": "piece", "child_quantity": 4,
        "child_weight": -5})
    assert r.status_code == 422, r.text
