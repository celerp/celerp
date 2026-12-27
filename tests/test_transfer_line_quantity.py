# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A transfer moves the quantity its line states. A line below the lot's quantity splits that
part off and moves it, keeping the lot's expiry and unit cost; a line above it is refused with
the reason. Issuing needs a destination and holds the goods, so nothing else can sell them on the way."""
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


async def _draft(client, auth, to: str | None, *lines: dict) -> str:
    return (await _ok(client, auth, "POST", "/lists", {"list_type": "transfer", "to_location_id": to, "line_items": [
        {"sku": "TR", "name": "Lot", **line} for line in lines]}))["id"]


async def _transfer(client, auth, lot: str, qty: float, to: str) -> str:
    tr = await _draft(client, auth, to, {"item_id": lot, "quantity": qty})
    await _ok(client, auth, "POST", f"/lists/{tr}/finalize")
    return tr


async def _issue(client, auth, tr: str):
    return await client.post(f"/lists/{tr}/finalize", headers=auth["headers"])


async def test_a_transfer_without_a_destination_is_not_issued(session, client, auth):
    """Red statement: a transfer with no destination was issued and went in transit."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 5, here)
    tr = await _draft(client, auth, None, {"item_id": lot, "quantity": 5})
    r = await _issue(client, auth, tr)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "documents.err_transfer_destination"
    assert (await _state(session, auth, tr))["status"] == "draft"

    await _ok(client, auth, "PATCH", f"/lists/{tr}", {"fields_changed": {"to_location_id": {"new": there}}})
    assert (await _issue(client, auth, tr)).status_code == 200


@pytest.mark.parametrize("qty", [2, 5])
async def test_goods_in_transit_are_held_and_a_draft_gives_them_back(session, client, auth, qty):
    """Red statement: the goods of an issued transfer stayed available, so another document could take them."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 5, here)
    tr = await _transfer(client, auth, lot, qty, there)
    [line] = (await _state(session, auth, tr))["line_items"]
    goods = await _state(session, auth, line["item_id"])
    assert (goods["status"], goods["status_doc_id"], goods["quantity"], goods["location_id"]) == ("reserved", tr, qty, here)
    if qty < 5:
        rest = await _state(session, auth, lot)
        assert (rest["status"], rest["quantity"]) == ("available", 5 - qty)

    await _ok(client, auth, "POST", f"/lists/{tr}/revert-to-draft", {})
    assert (await _state(session, auth, line["item_id"]))["status"] == "available"


async def test_an_issued_transfer_made_another_type_gives_its_goods_back(session, client, auth):
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 5, here)
    tr = await _transfer(client, auth, lot, 5, there)
    await _ok(client, auth, "POST", f"/lists/{tr}/change-type", {"list_type": "quotation"})
    assert (await _state(session, auth, lot))["status"] == "available"


async def _move(client, auth, tr: str, to: str):
    return await client.post(f"/lists/{tr}/move", headers=auth["headers"], json={"to_location_id": to})


async def test_a_line_below_the_lot_moves_only_its_quantity(session, client, auth):
    """Red statement: the move took the whole lot of 50 for a line of 1."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 50, here)
    before = await _state(session, auth, lot)
    tr = await _transfer(client, auth, lot, 1, there)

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



@pytest.mark.parametrize("qty", [1, 5])
async def test_the_same_move_sent_twice_is_recorded_once(session, client, auth, qty):
    """Red statement: the second request wrote a second transfer of the goods and a second change of the list."""
    from sqlalchemy import func, select

    from celerp.models.ledger import LedgerEntry

    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    tr = await _transfer(client, auth, await _lot(client, auth, 5, here), qty, there)
    answers = [await _move(client, auth, tr, there) for _ in range(2)]
    assert [(a.status_code, a.json()["moved"]) for a in answers] == [(200, 1), (200, 1)]

    [line] = (await _state(session, auth, tr))["line_items"]

    async def count(entity_id, event_type):
        return await session.scalar(select(func.count()).select_from(LedgerEntry).where(
            LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == entity_id,
            LedgerEntry.event_type == event_type))
    assert await count(line["moved_entity_id"], "item.transferred") == 1
    assert await count(tr, "list.closed") == 1
    assert (await _state(session, auth, line["moved_entity_id"]))["status"] == "available"


async def test_receive_moves_the_goods_to_the_transfers_destination_and_completes_it(session, client, auth):
    """Red statement: after the move the transfer still read In transit, with no step that completes it."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 5, here)
    tr = await _transfer(client, auth, lot, 5, there)
    await _ok(client, auth, "POST", f"/lists/{tr}/move", {})

    goods, done = await _state(session, auth, lot), await _state(session, auth, tr)
    assert (goods["status"], goods["location_id"], goods.get("status_doc_id")) == ("available", there, None)
    assert (done["status"], done["result"], done["line_items"][0]["from_location_id"]) == ("closed", "received", here)

    r = await _move(client, auth, tr, here)
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "documents.err_transfer_received"


async def test_a_transfer_names_its_places_for_the_print_before_and_after_it_is_received(session, client, auth):
    here, there = await _location(client, auth, "Vault"), await _location(client, auth, "Showroom")
    tr = await _transfer(client, auth, await _lot(client, auth, 5, here), 5, there)
    in_transit = await _ok(client, auth, "GET", f"/lists/{tr}")
    await _ok(client, auth, "POST", f"/lists/{tr}/move", {})
    received = await _ok(client, auth, "GET", f"/lists/{tr}")
    for state in (in_transit, received):
        assert (state["from_location"], state["to_location"]) == ("Vault", "Showroom")


async def test_a_transfer_issued_without_a_destination_is_still_received(session, client, auth):
    """Transfers issued by an earlier version name no destination and hold nothing."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 5, here)
    tr = await _draft(client, auth, None, {"item_id": lot, "quantity": 2})
    await _issued_by_the_released_version(session, auth, tr)

    assert (await client.post(f"/lists/{tr}/move", headers=auth["headers"], json={})).status_code == 422
    assert (await _move(client, auth, tr, there)).status_code == 200
    done = await _state(session, auth, tr)
    part = await _state(session, auth, done["line_items"][0]["moved_entity_id"])
    assert (done["status"], part["quantity"], part["location_id"]) == ("closed", 2, there)


async def test_the_page_shows_from_and_to_and_asks_for_a_missing_destination():
    """Red statement: To Location could not be set on the page, only picked after issuing."""
    from fasthtml.common import to_xml

    from ui.routes.documents import _doc_detail

    def page(**state):
        return to_xml(_doc_detail(
            {"entity_id": "list:TRF-1", "doc_type": "list", "list_type": "transfer", "goods_locations": ["loc-1"],
             "line_items": [{"item_id": "item:1", "name": "Lot", "quantity": 1}], **state},
            locations=[{"id": "loc-1", "name": "Bangkok"}, {"id": "loc-2", "name": "Chiang Mai"}], role="owner"))

    draft = page(status="draft", to_location_id="loc-2")
    assert "/field/to_location_id/edit" in draft and "Bangkok" in draft and "Chiang Mai" in draft
    assert 'name="to_location_id"' not in page(status="finalized", to_location_id="loc-2")
    assert 'name="to_location_id"' in page(status="finalized")


async def test_the_move_form_sends_one_request_per_click():
    """Red statement: choosing the destination sent the move, and the Move button sent it again."""
    from fasthtml.common import to_xml

    from ui.routes.documents import _doc_detail

    html = to_xml(_doc_detail(
        {"entity_id": "list:TRF-1", "doc_type": "list", "list_type": "transfer", "status": "finalized", "line_items": []},
        locations=[{"id": "loc-1", "name": "There"}], role="owner"))
    form = html[:html.index("</form>", html.index("/action/move"))].rsplit("<form", 1)[1]
    assert 'name="to_location_id"' in form and "requestSubmit" not in form
    assert 'hx-disabled-elt="find button"' in form


async def test_a_line_above_the_lot_is_refused_and_nothing_moves(session, client, auth):
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 5, here)
    tr = await _draft(client, auth, there, {"item_id": lot, "quantity": 8})

    r = await _issue(client, auth, tr)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "documents.err_transfer_qty_over"
    assert (await _state(session, auth, lot))["location_id"] == here


async def test_part_of_a_lot_that_may_not_be_split_is_refused_with_the_reason(session, client, auth):
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 5, here, splitting=False)
    tr = await _draft(client, auth, there, {"item_id": lot, "quantity": 2})

    r = await _issue(client, auth, tr)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["message_key"] == "lots.splitting_off"
    kept = await _state(session, auth, lot)
    assert (kept["quantity"], kept["location_id"]) == (5, here)


async def test_a_refused_part_leaves_the_lines_before_it_free(session, client, auth):
    """An earlier line's hold does not survive a later part that may not be split off."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    whole, unsplit = await _lot(client, auth, 3, here), await _lot(client, auth, 5, here, splitting=False)
    tr = await _draft(client, auth, there, {"item_id": whole, "quantity": 3}, {"item_id": unsplit, "quantity": 2})

    r = await _issue(client, auth, tr)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["message_key"] == "lots.splitting_off"
    await session.rollback()
    for lot, qty in ((whole, 3), (unsplit, 5)):
        kept = await _state(session, auth, lot)
        assert (kept["status"], kept["quantity"], kept["location_id"]) == ("available", qty, here)
    assert (await _state(session, auth, tr))["status"] == "draft"


async def test_a_line_for_the_whole_lot_moves_the_lot_itself(session, client, auth):
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 5, here)
    tr = await _transfer(client, auth, lot, 5, there)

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
    tr = await _transfer(client, auth, lot, 1, there)

    assert (await _move(client, auth, tr, there)).status_code == 200
    [line] = (await _state(session, auth, tr))["line_items"]
    parent, part = await _state(session, auth, lot), await _state(session, auth, line["moved_entity_id"])
    assert (part["status"], part["location_id"]) == ("expired", there), "the part moved off an expired lot arrived Available"
    assert part.get(ON_BOOKS_FIELD) == parent.get(ON_BOOKS_FIELD) is True


async def test_two_lines_on_one_lot_move_each_its_own_quantity(session, client, auth):
    """The first line splits its part off; the second, for what the lot then holds, moves the lot itself."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 10, here)
    tr = await _draft(client, auth, there, *({"item_id": lot, "quantity": q} for q in (4, 6)))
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
    tr = await _draft(client, auth, None, {"item_id": lot, "quantity": 3})
    await _issued_by_the_released_version(session, auth, tr)
    await hold(session, client, auth, lot)
    before = await _state(session, auth, lot)
    assert before["status"] == status

    r = await _move(client, auth, tr, there)
    assert r.status_code == 422, f"a line of 3 split a part off a {status} lot: {r.text}"
    assert before["sku"] in r.text and before["status_doc_number"] in r.text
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
    tr = await _draft(client, auth, there, {"item_id": lot, "quantity": 3, "weight": 4})

    r = await _issue(client, auth, tr)
    assert r.status_code == 409, f"a line weighing 4 for 3 of a lot sold by weight ended in a server error: {r.text}"
    assert r.json()["detail"]["message_key"] == "lines.cannot_split"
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
    tr = await _draft(client, auth, there, {"item_id": lot, "quantity": 3, "weight": 8})

    r = await _issue(client, auth, tr)
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["message_key"] == "lines.cannot_split"
    assert detail["params"]["reason"]["message_key"] == "inventory.split_weight_exceeds_lot", detail
    await session.rollback()
    kept = await _state(session, auth, lot)
    assert (kept["quantity"], kept["location_id"]) == (10, here)


async def test_goods_on_another_issued_transfer_are_not_issued_again(session, client, auth):
    """Red statement: two transfers for one watch were both issued, and each moved it when received."""
    here, there, far = [await _location(client, auth, n) for n in ("Here", "There", "Far")]
    lot = await _lot(client, auth, 1, here, splitting=False)
    first, second = [await _draft(client, auth, to, {"item_id": lot, "quantity": 1}) for to in (there, far)]
    assert (await _issue(client, auth, first)).status_code == 200

    r = await _issue(client, auth, second)
    assert r.status_code == 422, r.text
    held = await _state(session, auth, lot)
    assert held["sku"] in r.text and held["status_doc_number"] in r.text
    assert held["status_doc_id"] == first
    assert (await _state(session, auth, second))["status"] == "draft"


async def _issued_by_the_released_version(session, auth, tr: str, **fields) -> None:
    """Issue ``tr`` as the released version recorded it: no destination, no hold. ``fields`` are
    what its Move then recorded on the list."""
    from celerp.events.engine import emit_event

    async def emit(event_type, data):
        await emit_event(session, company_id=auth["company_id"], entity_id=tr, entity_type="list",
                         event_type=event_type, data=data, actor_id=auth["user_id"], location_id=None,
                         source="api", idempotency_key=str(uuid.uuid4()), metadata_={})
    await emit("list.finalized", {"status": "finalized", "finalized_at": "2026-10-01T00:00:00+00:00",
                                  "issued_at": "2026-10-01T00:00:00+00:00"})
    if fields:
        await emit("list.updated", {"fields_changed": {k: {"new": v} for k, v in fields.items()},
                                    "totals": {"subtotal": 0, "tax": 0, "total": 0}})
    await session.commit()


@pytest.mark.parametrize("holder", ["transfer", "invoice"])
async def test_receive_never_moves_goods_another_document_holds(session, client, auth, holder):
    """Red statement: a transfer issued by the released version moved the whole lot another document held."""
    here, there, far = [await _location(client, auth, n) for n in ("Here", "There", "Far")]
    lot = await _lot(client, auth, 10, here)
    old = await _draft(client, auth, None, {"item_id": lot, "quantity": 10})
    await _issued_by_the_released_version(session, auth, old)
    if holder == "transfer":
        await _transfer(client, auth, lot, 10, far)
    else:
        await _reserved(session, client, auth, lot)
    before = await _state(session, auth, lot)

    r = await _move(client, auth, old, there)
    assert r.status_code == 422, r.text
    assert before["sku"] in r.text
    after = await _state(session, auth, lot)
    assert (after["location_id"], after["status_doc_id"]) == (here, before["status_doc_id"])
    assert (await _state(session, auth, old))["status"] == "finalized"


async def test_a_transfer_leaves_reserved_units_behind(session, client, auth):
    """Red statement: the part split off for a transfer copied the lot's reserved quantity, and the
    reserved units could be sent away."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 10, here)
    await _ok(client, auth, "POST", f"/items/{lot}/reserve", {"quantity": 3})
    over = await _draft(client, auth, there, {"item_id": lot, "quantity": 8})
    r = await _issue(client, auth, over)
    assert r.status_code == 422 and r.json()["detail"]["message_key"] == "documents.err_transfer_qty_over", r.text

    tr = await _transfer(client, auth, lot, 2, there)
    [line] = (await _state(session, auth, tr))["line_items"]
    assert not (await _state(session, auth, line["item_id"])).get("reserved_quantity")
    assert (await _state(session, auth, lot))["reserved_quantity"] == 3


@pytest.mark.parametrize("route,extra", [("set-available", {}), ("reserve-lines", {"new_status": "available"})])
async def test_an_issued_transfer_keeps_its_goods_until_it_is_received(session, client, auth, route, extra):
    """Red statement: Set as available on an issued transfer freed the goods while it still read In transit."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 5, here)
    tr = await _transfer(client, auth, lot, 5, there)
    r = await client.post(f"/lists/{tr}/{route}", headers=auth["headers"], json={
        "line_entity_ids": [lot], "idempotency_key": str(uuid.uuid4()), **extra})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["message_key"] == "documents.err_transfer_release"
    assert (await _state(session, auth, lot))["status_doc_id"] == tr


async def test_a_transfer_the_released_version_moved_is_received_and_never_moves_again(session, client, auth):
    """Red statement: after the upgrade it read In transit, and Receive took the goods back from
    where they had gone since."""
    from celerp.services.company_lock import lock_company
    from celerp.projections.engine import ProjectionEngine

    here, there, far = [await _location(client, auth, n) for n in ("Here", "There", "Far")]
    lot = await _lot(client, auth, 1, here)
    tr = await _draft(client, auth, None, {"item_id": lot, "quantity": 1})
    await _issued_by_the_released_version(session, auth, tr, moved_to_location_id=there,
                                          moved_at="2026-10-02T00:00:00+00:00")
    await _ok(client, auth, "POST", f"/items/{lot}/transfer", {"to_location_id": far})
    await lock_company(session, auth["company_id"])
    await ProjectionEngine.rebuild(session, auth["company_id"])
    await session.commit()

    done = await _state(session, auth, tr)
    assert (done["status"], done["result"], done["to_location_id"]) == ("closed", "received", there)
    assert (await _move(client, auth, tr, there)).status_code == 200
    assert (await _move(client, auth, tr, here)).status_code == 409
    assert (await _state(session, auth, lot))["location_id"] == far
    [shown] = (await _ok(client, auth, "GET", "/lists?list_type=transfer"))["items"]
    assert (shown["from_location"], shown["to_location"]) == (None, "There")


async def test_a_moved_transfer_the_released_version_reopened_is_not_received():
    """The released version could put a moved transfer back to draft, or give it another type."""
    from celerp_docs.doc_projections import apply_list_event as apply

    def after(*events):
        state = {"list_type": "transfer", "status": "finalized", "line_items": []}
        for kind, data in [("list.updated", {"fields_changed": {"moved_to_location_id": {"new": "b"}}}), *events]:
            state = apply(state, kind, data)
        return state["status"], state.get("result"), state.get("to_location_id")

    assert after() == ("closed", "received", "b")
    assert after(("list.reverted", {"status": "draft"})) == ("draft", None, None)
    assert after(("list.reverted", {}), ("list.finalized", {})) == ("finalized", None, None)
    assert after(("list.updated", {"fields_changed": {"list_type": {"new": "quotation"}}})) == ("finalized", None, None)


async def test_an_issued_list_made_a_transfer_is_a_draft_to_issue(session, client, auth):
    """Red statement: it read In transit with no destination and nothing held."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 5, here)
    tr = (await _ok(client, auth, "POST", "/lists", {
        "list_type": "quotation", "line_items": [{"item_id": lot, "sku": "TR", "name": "Lot", "quantity": 5}]}))["id"]
    await _ok(client, auth, "POST", f"/lists/{tr}/finalize")
    await _ok(client, auth, "POST", f"/lists/{tr}/change-type", {"list_type": "transfer"})
    state = await _state(session, auth, tr)
    assert (state["status"], state["issue_again"]) == ("draft", True)

    await _ok(client, auth, "PATCH", f"/lists/{tr}", {"fields_changed": {"to_location_id": {"new": there}}})
    await _ok(client, auth, "POST", f"/lists/{tr}/finalize")
    assert not (await _state(session, auth, tr)).get("issue_again")
    assert (await _state(session, auth, lot))["status_doc_id"] == tr


@pytest.mark.parametrize("batch", [False, True])
async def test_an_imported_issued_transfer_is_a_draft_to_issue(session, client, auth, batch):
    """Red statement: an imported transfer read In transit with nothing held."""
    tr = f"list:TRF-{uuid.uuid4().hex[:6]}"
    record = {"entity_id": tr, "event_type": "list.created", "source": "import", "idempotency_key": str(uuid.uuid4()),
              "data": {"list_type": "transfer", "status": "finalized", "issued_at": "2026-10-01T00:00:00+00:00",
                       "line_items": [{"name": "Lot", "quantity": 1}]}}
    if batch:
        assert (await _ok(client, auth, "POST", "/lists/import/batch", {"records": [record]}))["created"] == 1
    else:
        await _ok(client, auth, "POST", "/lists/import", record)
    state = await _state(session, auth, tr)
    assert (state["status"], state["issue_again"], state["issued_at"]) == ("draft", True, "2026-10-01T00:00:00+00:00")


async def test_receive_from_an_outdated_page_moves_nothing(session, client, auth):
    """A transfer changed and issued again after the page loaded is not received from that page;
    a receive that already went through answers the same when it is sent again."""
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 5, here)
    tr = await _transfer(client, auth, lot, 5, there)
    seen = (await client.get(f"/lists/{tr}", headers=auth["headers"])).json()["version"]
    await _ok(client, auth, "POST", f"/lists/{tr}/revert-to-draft", {})
    assert (await _issue(client, auth, tr)).status_code == 200

    r = await client.post(f"/lists/{tr}/move", headers=auth["headers"], json={"expected_version": seen})
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "documents.err_list_changed", r.text
    assert (await _state(session, auth, tr))["status"] == "finalized"

    now = (await client.get(f"/lists/{tr}", headers=auth["headers"])).json()["version"]
    for _ in range(2):
        assert (await _ok(client, auth, "POST", f"/lists/{tr}/move", {"expected_version": now}))["moved"] == 1


async def test_receive_sends_the_version_the_page_shows():
    from fasthtml.common import to_xml

    from ui.routes.documents import _doc_detail

    html = to_xml(_doc_detail(
        {"entity_id": "list:TRF-1", "doc_type": "list", "list_type": "transfer", "status": "finalized",
         "to_location_id": "loc-1", "line_items": [], "version": 7},
        locations=[{"id": "loc-1", "name": "There"}], role="owner"))
    form = html[:html.index("</form>", html.index("/action/move"))].rsplit("<form", 1)[1]
    assert 'name="expected_version"' in form and 'value="7"' in form


@pytest.mark.parametrize("legacy", [False, True])
async def test_a_transferred_part_is_named_by_its_own_lot_and_barcode(session, client, auth, legacy):
    """The line of a part names the part: its id and its barcode, never the remainder left
    behind, so a duplicate of a received transfer moves on the goods that arrived. History names
    the change by barcode, not by item ids."""
    from ui.components.activity import line_diff

    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    lot = await _lot(client, auth, 10, here)
    code = (await _state(session, auth, lot)).get("barcode")
    if not code:
        code = "20260001"
        await _ok(client, auth, "PATCH", f"/items/{lot}", {"fields_changed": {"barcode": {"new": code}}})
    tr = await _draft(client, auth, there, {"item_id": lot, "quantity": 2, "barcode": code})
    before = (await _state(session, auth, tr))["line_items"]
    if legacy:  # issued by a version that split a part off only at Receive
        await _issued_by_the_released_version(session, auth, tr)
    else:
        assert (await _issue(client, auth, tr)).status_code == 200
    await _ok(client, auth, "POST", f"/lists/{tr}/move", {})

    after = (await _state(session, auth, tr))["line_items"]
    part = after[0]["moved_entity_id"]
    assert part != lot and after[0]["item_id"] == part
    assert after[0]["barcode"] == (await _state(session, auth, part)).get("barcode") != code
    shown = {f for change in line_diff(before, after).changes for f in change.fields}
    assert "barcode" in shown and not shown & {"item_id", "entity_id"}

    copy = (await client.post(f"/lists/{tr}/duplicate", headers=auth["headers"])).json()["id"]
    assert (await _state(session, auth, copy))["line_items"][0]["item_id"] == part
