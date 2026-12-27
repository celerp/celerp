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


@pytest.mark.parametrize("qty", [1, 5])
async def test_the_same_move_sent_twice_is_recorded_once(session, client, auth, qty):
    """Red statement: the second request wrote a second transfer of the goods and a second change of the list."""
    from sqlalchemy import func, select

    from celerp.models.ledger import LedgerEntry

    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    tr = await _transfer(client, auth, await _lot(client, auth, 5, here), qty)
    answers = [await _move(client, auth, tr, there) for _ in range(2)]
    assert [(a.status_code, a.json()["moved"]) for a in answers] == [(200, 1), (200, 1)]

    [line] = (await _state(session, auth, tr))["line_items"]

    async def count(entity_id, event_type):
        return await session.scalar(select(func.count()).select_from(LedgerEntry).where(
            LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == entity_id,
            LedgerEntry.event_type == event_type))
    assert await count(line["moved_entity_id"], "item.transferred") == 1
    assert await count(tr, "list.updated") == 1


async def test_the_move_form_sends_one_request_per_click():
    """Red statement: choosing the destination sent the move, and the Move button sent it again."""
    from fasthtml.common import to_xml

    from ui.routes.documents import _doc_detail

    html = to_xml(_doc_detail(
        {"entity_id": "list:TRF-1", "doc_type": "list", "list_type": "transfer", "status": "finalized", "line_items": []},
        locations=[{"id": "loc-1", "name": "There"}], role="owner"))
    form = html[:html.index("</form>", html.index('name="to_location_id"'))].rsplit("<form", 1)[1]
    assert "/action/move" in form and "requestSubmit" not in form
    assert 'hx-disabled-elt="find button"' in form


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


async def test_a_refused_part_takes_back_the_lines_moved_before_it(session, client, auth):
    """An earlier line's move does not survive a later part that may not be split off."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    whole, held = await _lot(client, auth, 3, here), await _lot(client, auth, 5, here, splitting=False)
    tr = (await _ok(client, auth, "POST", "/lists", {"list_type": "transfer", "line_items": [
        {"item_id": whole, "sku": "TR", "name": "Lot", "quantity": 3},
        {"item_id": held, "sku": "TR", "name": "Lot", "quantity": 2}]}))["id"]
    await _ok(client, auth, "POST", f"/lists/{tr}/finalize")

    r = await _move(client, auth, tr, there)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["message_key"] == "lots.splitting_off"
    await session.rollback()
    assert (await _state(session, auth, whole))["location_id"] == here
    kept = await _state(session, auth, held)
    assert (kept["quantity"], kept["location_id"]) == (5, here)
    assert not any(l.get("moved_entity_id") for l in (await _state(session, auth, tr))["line_items"])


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


async def _memo(client, auth, lot: str, qty: float) -> str:
    memo = (await _ok(client, auth, "POST", "/docs", {"doc_type": "memo", "line_items": [
        {"entity_id": lot, "name": "Lot", "quantity": qty, "unit_price": 15.0, "sell_by": "piece"}]}))["id"]
    await _ok(client, auth, "POST", f"/docs/{memo}/finalize")
    return memo


async def _sold(session, client, auth, lot: str) -> None:
    inv = (await _ok(client, auth, "POST", "/docs", {"doc_type": "invoice", "line_items": [
        {"entity_id": lot, "name": "Lot", "quantity": 10, "unit_price": 15.0, "sell_by": "piece"}]}))["id"]
    await _ok(client, auth, "POST", f"/docs/{inv}/finalize")
    await _ok(client, auth, "POST", f"/docs/{inv}/fulfill-lines", {"line_entity_ids": [lot]})


async def _on_memo(session, client, auth, lot: str) -> None:
    memo = await _memo(client, auth, lot, 10)
    await _ok(client, auth, "POST", f"/docs/{memo}/fulfill-lines", {"line_entity_ids": [lot]})


async def _reserved(session, client, auth, lot: str) -> None:
    memo = await _memo(client, auth, lot, 10)
    [line] = (await _state(session, auth, memo))["line_items"]
    await _ok(client, auth, "POST", f"/docs/{memo}/reserve-lines", {"line_ids": [line["line_id"]], "new_status": "reserved"})


@pytest.mark.parametrize("hold,status", [(_sold, "sold"), (_on_memo, "memo_out"), (_reserved, "reserved")])
async def test_part_of_a_lot_off_the_books_or_held_by_a_document_is_refused(session, client, auth, hold, status):
    """Red statement: a line of 3 split an Available part off a lot that was sold, out on memo or reserved."""
    from stock_books import assert_books_carry_stock

    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 10, here)
    await hold(session, client, auth, lot)
    before = await _state(session, auth, lot)
    assert before["status"] == status
    tr = await _transfer(client, auth, lot, 3)

    r = await _move(client, auth, tr, there)
    assert r.status_code == 409, f"a line of 3 split a part off a {status} lot: {r.text}"
    detail = r.json()["detail"]
    assert (detail["message_key"], detail["params"]["lot_status"]) == ("documents.err_transfer_part_held", status)
    await session.rollback()
    kept = await _state(session, auth, lot)
    assert (kept["status"], kept["quantity"], kept["location_id"]) == (status, 10, here)
    [line] = (await _state(session, auth, tr))["line_items"]
    assert not line.get("moved_entity_id")
    await assert_books_carry_stock(session, auth["company_id"])


async def test_a_part_whose_measures_do_not_fit_the_lot_is_refused_with_the_reason(session, client, auth):
    """Red statement: a line weighing 4 for 3 of a lot sold by weight ended in a server error."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = (await _ok(client, auth, "POST", "/items", {
        "sku": f"TR-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 10, "weight": 10, "sell_by": "kg",
        "cost_total": 100.0, "location_id": here, "allow_splitting": True}))["id"]
    await _ok(client, auth, "POST", "/items/bulk/make-available", {"entity_ids": [lot]})
    tr = (await _ok(client, auth, "POST", "/lists", {"list_type": "transfer", "line_items": [
        {"item_id": lot, "sku": "TR", "name": "Lot", "quantity": 3, "weight": 4}]}))["id"]
    await _ok(client, auth, "POST", f"/lists/{tr}/finalize")

    r = await _move(client, auth, tr, there)
    assert r.status_code == 409, f"a line weighing 4 for 3 of a lot sold by weight ended in a server error: {r.text}"
    assert r.json()["detail"]["message_key"] == "documents.err_transfer_split_failed"
    await session.rollback()
    kept = await _state(session, auth, lot)
    assert (kept["quantity"], kept["location_id"]) == (10, here)


async def test_a_part_the_lot_cannot_be_split_into_keeps_the_reason_it_was_refused(session, client, auth):
    """Red statement: the split's own refusal reached the person as English text with its key lost."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = (await _ok(client, auth, "POST", "/items", {
        "sku": f"TR-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 10, "weight": 5, "sell_by": "piece",
        "cost_total": 100.0, "location_id": here, "allow_splitting": True}))["id"]
    await _ok(client, auth, "POST", "/items/bulk/make-available", {"entity_ids": [lot]})
    tr = (await _ok(client, auth, "POST", "/lists", {"list_type": "transfer", "line_items": [
        {"item_id": lot, "sku": "TR", "name": "Lot", "quantity": 3, "weight": 8}]}))["id"]
    await _ok(client, auth, "POST", f"/lists/{tr}/finalize")

    r = await _move(client, auth, tr, there)
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["message_key"] == "documents.err_transfer_split_failed"
    assert detail["params"]["error"]["message_key"] == "inventory.split_weight_exceeds_lot", detail
    await session.rollback()
    kept = await _state(session, auth, lot)
    assert (kept["quantity"], kept["location_id"]) == (10, here)
