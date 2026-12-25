# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A transfer moves the quantity its line states. A line below the lot's quantity splits that
part off and moves it, keeping the lot's expiry and unit cost; a line above it is refused with
the reason; moving the transfer again moves the same part, not a new one."""
from __future__ import annotations

import uuid

import pytest

from celerp.services.auto_je import lot_unit_cost
from test_cost_restatement import _state
from test_posting_roles_kept_stock import _ok

pytestmark = pytest.mark.asyncio


async def _location(client, auth, name: str) -> str:
    return (await _ok(client, auth, "POST", "/companies/me/locations", {"name": name, "type": "warehouse"}))["id"]


async def _lot(client, auth, qty: float, location: str, *, splitting: bool = True) -> str:
    lot = (await _ok(client, auth, "POST", "/items", {
        "sku": f"TR-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": qty, "sell_by": "piece",
        "cost_total": 100.0, "location_id": location, "expires_at": "2027-07-01",
        "allow_splitting": splitting}))["id"]
    await _ok(client, auth, "POST", "/items/bulk/make-available", {"entity_ids": [lot]})
    return lot


async def _transfer(client, auth, lot: str, qty: float) -> str:
    tr = (await _ok(client, auth, "POST", "/lists", {
        "list_type": "transfer", "line_items": [{"item_id": lot, "sku": "TR", "name": "Lot", "quantity": qty}]}))["id"]
    await _ok(client, auth, "POST", f"/lists/{tr}/finalize")
    return tr


async def _move(client, auth, tr: str, to: str):
    return await client.post(f"/lists/{tr}/move", headers=auth["headers"], json={"to_location_id": to})


async def test_a_line_below_the_lot_moves_only_its_quantity(session, client, auth):
    """Red statement: the move took the whole lot of 50 for a line of 1."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 50, here)
    before = await _state(session, auth, lot)
    tr = await _transfer(client, auth, lot, 1)

    r = await _move(client, auth, tr, there)
    assert r.status_code == 200, r.text
    kept = await _state(session, auth, lot)
    assert (kept["quantity"], kept["location_id"]) == (49, here)
    [line] = (await _state(session, auth, tr))["line_items"]
    part = line["moved_entity_id"]
    assert part != lot and line["quantity"] == 1
    moved = await _state(session, auth, part)
    assert (moved["quantity"], moved["location_id"], moved["expires_at"]) == (1, there, before["expires_at"])
    assert lot_unit_cost(moved) == lot_unit_cost(before)

    # Moving the transfer again moves the same part back, and splits nothing more off.
    assert (await _move(client, auth, tr, here)).status_code == 200
    assert (await _state(session, auth, part))["location_id"] == here
    assert (await _state(session, auth, lot))["quantity"] == 49
    [line] = (await _state(session, auth, tr))["line_items"]
    assert line["moved_entity_id"] == part


async def test_a_line_above_the_lot_is_refused_and_nothing_moves(session, client, auth):
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 5, here)
    tr = await _transfer(client, auth, lot, 8)

    r = await _move(client, auth, tr, there)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "documents.err_transfer_qty_over"
    assert (await _state(session, auth, lot))["location_id"] == here


async def test_part_of_a_lot_that_may_not_be_split_is_refused_with_the_reason(session, client, auth):
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 5, here, splitting=False)
    tr = await _transfer(client, auth, lot, 2)

    r = await _move(client, auth, tr, there)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["message_key"] == "lots.splitting_off"
    kept = await _state(session, auth, lot)
    assert (kept["quantity"], kept["location_id"]) == (5, here)


async def test_a_line_for_the_whole_lot_moves_the_lot_itself(session, client, auth):
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 5, here)
    tr = await _transfer(client, auth, lot, 5)

    assert (await _move(client, auth, tr, there)).status_code == 200
    moved = await _state(session, auth, lot)
    assert (moved["quantity"], moved["location_id"]) == (5, there)
    [line] = (await _state(session, auth, tr))["line_items"]
    assert line["moved_entity_id"] == lot


async def test_part_of_an_expired_lot_arrives_expired_and_still_on_the_books(session, client, auth):
    """Red statement: the part moved off an expired lot arrived Available."""
    from celerp.services.lot_origin import ON_BOOKS_FIELD

    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 50, here)
    await _ok(client, auth, "POST", f"/items/{lot}/expire")
    tr = await _transfer(client, auth, lot, 1)

    assert (await _move(client, auth, tr, there)).status_code == 200
    [line] = (await _state(session, auth, tr))["line_items"]
    parent, part = await _state(session, auth, lot), await _state(session, auth, line["moved_entity_id"])
    assert (part["status"], part["location_id"]) == ("expired", there), "the part moved off an expired lot arrived Available"
    assert part.get(ON_BOOKS_FIELD) == parent.get(ON_BOOKS_FIELD) is True


async def test_two_lines_on_one_lot_move_each_its_own_quantity(session, client, auth):
    """The first line splits its part off; the second, for what the lot then holds, moves the lot itself."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 10, here)
    tr = (await _ok(client, auth, "POST", "/lists", {"list_type": "transfer", "line_items": [
        {"item_id": lot, "sku": "TR", "name": "Lot", "quantity": q} for q in (4, 6)]}))["id"]
    await _ok(client, auth, "POST", f"/lists/{tr}/finalize")

    assert (await _move(client, auth, tr, there)).status_code == 200
    first, second = (await _state(session, auth, tr))["line_items"]
    part = await _state(session, auth, first["moved_entity_id"])
    assert first["moved_entity_id"] != lot and (part["quantity"], part["location_id"]) == (4, there)
    assert second["moved_entity_id"] == lot
    kept = await _state(session, auth, lot)
    assert (kept["quantity"], kept["location_id"]) == (6, there)
