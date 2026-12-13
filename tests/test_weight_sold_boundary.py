# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""An item sold by a weight unit stores weight_unit = sell_by and weight = quantity after
every write (issue #439).

The rule lives where every item write passes: the event writer gives a created or edited
item the weight unit it is sold in, and the item's stored weight follows its quantity on
any change. So the tests also write item events directly, as any writer could. A user who
types a weight or weight unit that contradicts the item is told so, naming the field,
instead of the value being dropped."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from celerp.models.projections import Projection
from ui.i18n import refusal_text, t

pytestmark = pytest.mark.asyncio


async def _create(client, auth, sku: str, qty, sell_by: str = "carat") -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": sku, "name": sku, "quantity": qty, "sell_by": sell_by, "category": "colored_stone",
        "status": "available"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _state(session, auth, item_id: str) -> dict:
    session.expire_all()
    return (await session.get(Projection, (auth["company_id"], item_id))).state


async def _shown(session, auth, item_id: str) -> tuple:
    s = await _state(session, auth, item_id)
    return s.get("sell_by"), s.get("quantity"), s.get("weight"), s.get("weight_unit")


async def _emit(session, auth, item_id: str, event_type: str, data: dict) -> None:
    from celerp.events.engine import emit_event

    await emit_event(session, company_id=auth["company_id"], entity_id=item_id, entity_type="item",
                     event_type=event_type, data=data, actor_id=None, location_id=None,
                     source="test", idempotency_key=f"t:{uuid.uuid4()}")
    await session.commit()


async def test_a_quantity_change_carries_the_weight(client, auth, session):
    item = await _create(client, auth, "WB-ADJ", 10)
    await _emit(session, auth, item, "item.quantity.adjusted", {"new_qty": 8})
    assert await _shown(session, auth, item) == ("carat", 8, 8, "carat")


async def test_a_created_item_takes_its_sell_unit_whatever_it_inherits(client, auth, session):
    """A birth copies fields from a mother, a template or a category default; the sell unit
    wins, and an item created with no weight at all (the demo seeder) gets it too."""
    plain, inherited = f"item:{uuid.uuid4()}", f"item:{uuid.uuid4()}"
    await _emit(session, auth, plain, "item.created",
                {"sku": "WB-P", "name": "WB-P", "quantity": 5, "sell_by": "carat", "status": "draft"})
    await _emit(session, auth, inherited, "item.created",
                {"sku": "WB-I", "name": "WB-I", "quantity": 5, "sell_by": "carat", "status": "draft",
                 "weight": 3, "weight_unit": "gram"})
    assert await _shown(session, auth, plain) == ("carat", 5, 5, "carat")
    assert await _shown(session, auth, inherited) == ("carat", 5, 5, "carat")


async def test_an_edit_that_changes_the_sell_unit_stores_it_as_the_weight_unit(client, auth, session):
    from fastapi import HTTPException

    item = await _create(client, auth, "WB-SB", 200, sell_by="piece")
    with pytest.raises(HTTPException) as refused:
        await _emit(session, auth, item, "item.updated",
                    {"fields_changed": {"sell_by": {"old": "piece", "new": "carat"}}})
    await session.rollback()
    assert refused.value.status_code == 422
    assert refused.value.detail["message_key"] == "inventory.err_sell_unit_needs_quantity"
    assert (await _shown(session, auth, item))[:2] == ("piece", 200)
    await _emit(session, auth, item, "item.updated", {"fields_changed": {
        "sell_by": {"old": "piece", "new": "carat"}, "quantity": {"old": 200, "new": 1000}}})
    assert await _shown(session, auth, item) == ("carat", 1000, 1000, "carat")
    await _emit(session, auth, item, "item.patched", {"weight_unit": "gram", "weight": 3})
    assert await _shown(session, auth, item) == ("carat", 1000, 1000, "carat")


# 1e300 has more digits than a weight can be rounded to: it contradicts the stored weight too.
@pytest.mark.parametrize("field,value", [("weight_unit", "gram"), ("weight", 3), ("weight", 1e300)])
async def test_patch_refuses_a_weight_that_contradicts_the_sell_unit(client, auth, session, field, value):
    item = await _create(client, auth, f"WB-PATCH-{field}", 10)
    r = await client.patch(f"/items/{item}", headers=auth["headers"],
                           json={"fields_changed": {field: {"new": value}}})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["message_key"] == "inventory.err_weight_is_quantity"
    assert detail["params"]["field"] == {"weight_unit": "Net Weight Unit", "weight": "Net Weight"}[field]
    assert await _shown(session, auth, item) == ("carat", 10, 10, "carat")


async def test_patch_accepts_a_weight_that_matches(client, auth, session):
    item = await _create(client, auth, "WB-SAME", 10)
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": {
        "quantity": {"new": 7}, "weight": {"new": 7}, "weight_unit": {"new": "carat"}}})
    assert r.status_code == 200, r.text
    assert await _shown(session, auth, item) == ("carat", 7, 7, "carat")


@pytest.mark.parametrize("value", ["abc", 1e308, None, True, "nan"])
async def test_patch_refuses_a_quantity_that_is_not_a_number(client, auth, session, value):
    item = await _create(client, auth, f"WB-Q-{uuid.uuid4().hex[:6]}", 10)
    r = await client.patch(f"/items/{item}", headers=auth["headers"],
                           json={"fields_changed": {"quantity": {"new": value}}})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] in {"inventory.err_price_not_number", "quantity.too_large"}
    assert await _shown(session, auth, item) == ("carat", 10, 10, "carat")


async def _patch_sell_by(client, auth, item_id: str, unit: str):
    return await client.patch(f"/items/{item_id}", headers=auth["headers"],
                              json={"fields_changed": {"sell_by": {"new": unit}}})


async def test_a_piece_item_weighed_in_another_unit_needs_its_quantity_to_sell_by_weight(client, auth, session):
    """2 gram is 10 carat: a piece item weighed 2 gram is never sold as 2 carat, and its 2 gram
    is never replaced unread by the quantity it is given in carat: the move is refused naming
    the weight unit until the weight comes in carat or is cleared with it."""
    item = await _create(client, auth, "WB-PG", 1, sell_by="piece")
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": {
        "weight": {"new": 2}, "weight_unit": {"new": "gram"}}})
    assert r.status_code == 200, r.text
    r = await _patch_sell_by(client, auth, item, "carat")
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "inventory.err_sell_unit_needs_quantity"
    assert await _shown(session, auth, item) == ("piece", 1, 2, "gram")
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": {
        "sell_by": {"new": "carat"}, "quantity": {"new": 10}}})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["message_key"] == "inventory.err_weight_is_quantity"
    assert (detail["params"]["field"], detail["params"]["unit"]) == ("Net Weight Unit", "carat")
    assert await _shown(session, auth, item) == ("piece", 1, 2, "gram")
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": {
        "sell_by": {"new": "carat"}, "quantity": {"new": 10}, "weight": {"new": 10}, "weight_unit": {"new": "carat"}}})
    assert r.status_code == 200, r.text
    assert await _shown(session, auth, item) == ("carat", 10, 10, "carat")
    cleared = await _create(client, auth, "WB-PG-CLR", 1, sell_by="piece")
    r = await client.patch(f"/items/{cleared}", headers=auth["headers"], json={"fields_changed": {
        "weight": {"new": 2}, "weight_unit": {"new": "gram"}}})
    assert r.status_code == 200, r.text
    r = await client.patch(f"/items/{cleared}", headers=auth["headers"], json={"fields_changed": {
        "sell_by": {"new": "carat"}, "quantity": {"new": 10}, "weight": {"new": None}}})
    assert r.status_code == 200, r.text
    assert await _shown(session, auth, cleared) == ("carat", 10, 10, "carat")


async def test_a_piece_item_weighed_in_the_new_unit_sells_its_weight(client, auth, session):
    item = await _create(client, auth, "WB-PC", 1, sell_by="piece")
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": {
        "weight": {"new": 2.5}, "weight_unit": {"new": "carat"}}})
    assert r.status_code == 200, r.text
    r = await _patch_sell_by(client, auth, item, "carat")
    assert r.status_code == 200, r.text
    assert await _shown(session, auth, item) == ("carat", 2.5, 2.5, "carat")


async def test_a_weight_item_moved_to_another_weight_unit_alone_keeps_its_numbers(client, auth, session):
    """Changing between weight sell units alone is a unit correction, not a conversion: the
    quantity, weight, cost and prices stay as they are. A quantity given with it stands."""
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": "WB-CG", "name": "WB-CG", "quantity": 10, "sell_by": "carat", "category": "colored_stone",
        "status": "available", "cost_total": 75, "retail_price": 40, "wholesale_price": 30})
    assert r.status_code == 200, r.text
    item = r.json()["id"]
    money = {k: (await _state(session, auth, item)).get(k) for k in ("cost_total", "cost_price", "retail_price", "wholesale_price")}
    r = await _patch_sell_by(client, auth, item, "gram")
    assert r.status_code == 200, r.text
    assert await _shown(session, auth, item) == ("gram", 10, 10, "gram")
    assert {k: (await _state(session, auth, item)).get(k) for k in money} == money
    assert (money["cost_total"], money["retail_price"], money["wholesale_price"]) == (75, 40, 30)
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": {
        "sell_by": {"new": "carat"}, "quantity": {"new": 50}}})
    assert r.status_code == 200, r.text
    assert await _shown(session, auth, item) == ("carat", 50, 50, "carat")


async def test_a_weight_unit_correction_on_an_item_holding_another_weight_needs_its_quantity(client, auth, session):
    """10 carat storing 2 gram moved to gram alone would lose one of the two figures (10 gram
    or 2 gram): the quantity in gram comes with the change."""
    item = await _create(client, auth, "WB-CGW", 10, sell_by="carat")
    session.expire_all()
    row = await session.get(Projection, (auth["company_id"], item))
    row.state = {**row.state, "weight": 2, "weight_unit": "gram"}
    await session.commit()
    r = await _patch_sell_by(client, auth, item, "gram")
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "inventory.err_sell_unit_needs_quantity"
    assert await _shown(session, auth, item) == ("carat", 10, 2, "gram")
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": {
        "sell_by": {"new": "gram"}, "quantity": {"new": 2}}})
    assert r.status_code == 200, r.text
    assert await _shown(session, auth, item) == ("gram", 2, 2, "gram")


async def test_patch_refuses_a_sell_unit_change_with_no_quantity(client, auth, session):
    item = await _create(client, auth, "WB-SBQ", 200, sell_by="piece")
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": {
        "sell_by": {"new": "carat"}, "quantity": {"new": None}}})
    assert r.status_code == 422, r.text
    assert (await _shown(session, auth, item))[:2] == ("piece", 200)


async def _preview(client, auth, rows, upsert):
    r = await client.post("/items/import/rows/preview", headers=auth["headers"], json={
        "rows": rows, "upsert": upsert, "idempotency_key": f"op-{uuid.uuid4()}", "decisions": {}})
    assert r.status_code == 200, r.text
    return r.json()["errors"]


async def test_import_refuses_a_row_whose_weight_contradicts_the_sell_unit(client, auth, session):
    item = await _create(client, auth, "WB-UPS", 10)
    errors = await _preview(client, auth, [{"sku": "WB-UPS", "name": "WB-UPS", "quantity": "10",
                                            "weight": "3", "weight_unit": "gram"}], upsert=True)
    assert [(e["row"], e["field"]) for e in errors] == [(1, "weight_unit")], errors
    errors = await _preview(client, auth, [{"sku": "WB-NEW", "name": "WB-NEW", "sell_by": "carat", "location_name": "Annex",
                                            "quantity": "1", "weight": "100", "weight_unit": "gram"}], upsert=False)
    assert ("weight_unit" in {e["field"] for e in errors}), errors
    assert await _shown(session, auth, item) == ("carat", 10, 10, "carat")


async def test_import_accepts_an_exported_weight_sold_row(client, auth, session):
    item = await _create(client, auth, "WB-RT", 10)
    errors = await _preview(client, auth, [{"sku": "WB-RT", "name": "WB-RT", "quantity": "6",
                                            "weight": "6", "weight_unit": "carat"}], upsert=True)
    assert errors == []
    assert (await session.execute(select(Projection.entity_id).where(
        Projection.entity_id == item))).scalar_one() == item


_ORACLE_UNITS = ("piece", "carat", "gram", "liter")


def _needs_quantity(old: str, new: str, given: bool) -> bool:
    """Reference: a sell unit change between a weight unit and any other unit carries a
    measure across kinds unless the quantity in the new unit comes with it; one between two
    weight units is a unit correction that keeps the numbers."""
    weights = {"carat", "gram"}
    return not given and (old in weights) != (new in weights)


@pytest.mark.parametrize("door", ["api", "engine"])
async def test_every_sell_unit_change_keeps_its_weight_in_its_unit(client, auth, session, door):
    """Every pair of units, with and without a quantity, through the API and straight to the
    event writer as any writer could: refused iff a weight would cross units unconverted,
    never a server error, and an accepted weight-sold item stores its quantity as its weight."""
    from fastapi import HTTPException

    n = 0
    for old in _ORACLE_UNITS:
        for new in (u for u in _ORACLE_UNITS if u != old):
            for given in (False, True):
                n += 1
                item = await _create(client, auth, f"WB-OR-{door}-{n}", 3, sell_by=old)
                change = {"sell_by": {"old": old, "new": new}, **({"quantity": {"old": 3, "new": 4}} if given else {})}
                if door == "api":
                    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": change})
                    assert r.status_code in (200, 422), r.text
                    refused = r.status_code == 422
                else:
                    try:
                        await _emit(session, auth, item, "item.updated", {"fields_changed": change})
                        refused = False
                    except HTTPException as exc:
                        await session.rollback()
                        assert exc.status_code == 422
                        refused = True
                case = (door, old, new, given)
                assert refused == _needs_quantity(old, new, given), case
                shown = await _shown(session, auth, item)
                if refused:
                    assert shown[:2] == (old, 3), case
                    continue
                assert shown[:2] == (new, 4 if given else 3), case
                if new in ("carat", "gram"):
                    assert shown[2:] == shown[1:2] + (new,), case
    assert n == 24


async def test_a_sell_unit_sent_unchanged_keeps_the_quantity(client, auth, session):
    item = await _create(client, auth, "WB-SAME", 1, sell_by="piece")
    r = await _patch_sell_by(client, auth, item, "piece")
    assert r.status_code == 200, r.text
    assert (await _shown(session, auth, item))[:2] == ("piece", 1)


@pytest.mark.parametrize("cleared", [None, ""])
async def test_clearing_the_sell_unit_of_a_weight_item_asks_for_a_unit(client, auth, session, cleared):
    """A weight-sold item whose sell unit is cleared is refused asking for the unit it is sold
    by (units.net_weight_refusal), never naming the missing unit as "None" or a blank."""
    item = await _create(client, auth, f"WB-CLR-{cleared!r}", 10, sell_by="carat")
    r = await _patch_sell_by(client, auth, item, cleared)
    assert r.status_code == 422, r.text
    assert refusal_text(r.json()["detail"]) == t("inventory.err_sell_by_required", "en")
    assert await _shown(session, auth, item) == ("carat", 10, 10, "carat")


async def test_a_weight_item_moved_to_pieces_needs_its_count(client, auth, session):
    """10 carat is never stored as 10 pieces: with no pieces count held, the count comes with the change."""
    item = await _create(client, auth, "WB-CP", 10, sell_by="carat")
    r = await _patch_sell_by(client, auth, item, "piece")
    assert r.status_code == 422, r.text
    assert await _shown(session, auth, item) == ("carat", 10, 10, "carat")
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": {
        "sell_by": {"new": "piece"}, "quantity": {"new": 1}}})
    assert r.status_code == 200, r.text
    assert await _shown(session, auth, item) == ("piece", 1, 10, "carat")


async def test_import_judges_a_row_moving_the_sell_unit_without_its_quantity(client, auth, session):
    """The CSV door decides as every door (units.sell_unit_needs_quantity): a row moving a
    piece item onto a weight unit alone is refused asking for its quantity; one moving a
    carat item to gram alone is a unit correction and previews clean."""
    piece = await _create(client, auth, "WB-IMP", 3, sell_by="piece")
    errors = await _preview(client, auth, [{"sku": "WB-IMP", "name": "WB-IMP", "sell_by": "carat"}], upsert=True)
    assert [(e["row"], e["field"], e.get("message_key")) for e in errors] == [
        (1, "quantity", "inventory.err_sell_unit_needs_quantity")], errors
    assert (await _shown(session, auth, piece))[:2] == ("piece", 3)
    item = await _create(client, auth, "WB-IMQ", 10)
    assert await _preview(client, auth, [{"sku": "WB-IMQ", "name": "WB-IMQ", "sell_by": "gram"}], upsert=True) == []
    errors = await _preview(client, auth, [{"sku": "WB-IMQ", "name": "WB-IMQ", "sell_by": "gram",
                                            "weight": "10", "weight_unit": "carat"}], upsert=True)
    assert errors and all(e["row"] == 1 for e in errors), errors
    assert await _shown(session, auth, item) == ("carat", 10, 10, "carat")


async def test_a_batch_import_judges_a_sell_unit_change_as_every_door(client, auth, session):
    """The import batch door (units.sell_unit_needs_quantity): a record moving a carat item to
    gram alone keeps its numbers; one moving a piece item onto carat alone is refused and the
    item is left as it was."""
    def record(entity_id, data, key):
        return {"entity_id": entity_id, "event_type": "item.created", "data": data, "source": "csv",
                "idempotency_key": key}

    carat, piece = f"item:wb-bc-{uuid.uuid4().hex[:8]}", f"item:wb-bp-{uuid.uuid4().hex[:8]}"
    r = await client.post("/items/import/batch", headers=auth["headers"], json={"records": [
        record(carat, {"sku": carat, "name": "WB-BC", "sell_by": "carat", "quantity": 10}, carat),
        record(piece, {"sku": piece, "name": "WB-BP", "sell_by": "piece", "quantity": 3}, piece)]})
    assert r.status_code == 200 and r.json()["created"] == 2, r.text
    r = await client.post("/items/import/batch", headers=auth["headers"], json={"upsert": True, "records": [
        record(carat, {"sku": carat, "sell_by": "gram"}, carat),
        record(piece, {"sku": piece, "sell_by": "carat"}, piece)]})
    assert r.status_code == 200, r.text
    assert r.json()["updated"] == 1 and len(r.json()["errors"]) == 1, r.text
    assert await _shown(session, auth, carat) == ("gram", 10, 10, "gram")
    assert (await _shown(session, auth, piece))[:2] == ("piece", 3)


# The weight a lot records before a sell unit move that comes with its quantity (4 in the new
# unit): (sell unit, quantity, weight, weight unit). carat-gram is an earlier release's lot
# sold by the carat that keeps a weight held in gram. piece-none has no weight, only the
# weight unit its category gives it; piece-nounit and piece-liter record a weight with no unit
# or in a unit that is not a weight unit. oz is a third weight unit no state holds.
_HELD = {"piece-carat": ("piece", 1, 5, "carat"), "piece-gram": ("piece", 1, 5, "gram"),
         "piece-none": ("piece", 1, None, "gram"), "piece-nounit": ("piece", 1, 5, None),
         "piece-liter": ("piece", 1, 5, "liter"), "carat-gram": ("carat", 10, 2, "gram")}
_HELD_MOVES = ("carat", "gram", "oz", "liter")


def _held_outcome(state: str, new: str):
    """Reference (CONTRACT-2042 rule 3): a lot sold by a weight unit stores its quantity as its
    weight, but a weight recorded in another weight unit is never replaced unread. One that a
    lot sold by a weight unit already keeps stays; any other is refused (None), the lot left as
    it was. A lot sold by any other unit keeps its weight as recorded."""
    sell, _, weight, unit = _HELD[state]
    weight_units = ("carat", "gram", "oz")
    if new not in weight_units:
        return (new, 4, weight, unit)
    if weight is None or unit == new:
        return (new, 4, 4, new)
    return (new, 4, weight, unit) if sell in weight_units else None


async def _held_item(client, auth, session, state: str, sku: str) -> str:
    sell, qty, weight, unit = _HELD[state]
    if sell == "piece" and (weight is None or unit in ("carat", "gram")):  # a weight with no weight unit is stored as found
        r = await client.post("/items", headers=auth["headers"], json={
            "sku": sku, "name": sku, "quantity": qty, "sell_by": sell, "category": "colored_stone",
            "status": "available", **({"weight": weight, "weight_unit": unit} if weight is not None else {})})
        assert r.status_code == 200, r.text
        return r.json()["id"]
    item = await _create(client, auth, sku, qty, sell_by=sell)
    session.expire_all()
    row = await session.get(Projection, (auth["company_id"], item))
    row.state = {**row.state, "weight": weight, "weight_unit": unit}
    await session.commit()
    return item


@pytest.mark.parametrize("door", ["api", "engine", "csv", "batch"])
async def test_a_weight_held_in_another_unit_is_kept_or_refused_at_every_door(client, auth, session, door):
    """Every recorded weight state x every sell unit move with its quantity, through the item
    edit, straight to the event writer, the CSV rows and the import batch: the outcome is the
    reference's, a refusal names the weight unit and leaves the lot as it was, never a weight
    silently replaced by the quantity in another unit."""
    from fastapi import HTTPException

    n = 0
    for state in _HELD:
        for new in _HELD_MOVES:
            n += 1
            sku = f"WB-HELD-{door}-{n}"
            item = await _held_item(client, auth, session, state, sku)
            before = _HELD[state]
            assert await _shown(session, auth, item) == before, (door, state)
            change = {**({"sell_by": {"old": before[0], "new": new}} if new != before[0] else {}),
                      "quantity": {"old": before[1], "new": 4}}
            expected, case = _held_outcome(state, new), (door, state, new)
            if door in ("api", "engine"):
                if door == "api":
                    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": change})
                    assert r.status_code in (200, 422), (case, r.text)
                    detail = r.json().get("detail") if r.status_code == 422 else None
                else:
                    try:
                        await _emit(session, auth, item, "item.updated", {"fields_changed": change})
                        detail = None
                    except HTTPException as exc:
                        await session.rollback()
                        assert exc.status_code == 422, case
                        detail = exc.detail
                assert (detail is not None) == (expected is None), (case, detail)
                if detail is not None:
                    assert detail["message_key"] == "inventory.err_weight_is_quantity", (case, detail)
                    assert detail["params"]["field"] in ("weight_unit", "Net Weight Unit"), (case, detail)
                    assert detail["params"]["unit"] == new, (case, detail)
            elif door == "csv":
                errors = await _preview(client, auth, [{"sku": sku, "name": sku, "sell_by": new, "quantity": "4"}],
                                        upsert=True)
                assert bool(errors) == (expected is None), (case, errors)
                if errors:
                    assert [(e["field"], e.get("message_key")) for e in errors] == [
                        ("weight_unit", "inventory.err_weight_is_quantity")], (case, errors)
                assert await _shown(session, auth, item) == before, case
                continue
            else:
                r = await client.post("/items/import/batch", headers=auth["headers"], json={"upsert": True, "records": [
                    {"entity_id": item, "event_type": "item.patched", "source": "csv",
                     "idempotency_key": f"held-{uuid.uuid4()}", "data": {"sku": sku, "sell_by": new, "quantity": 4}}]})
                assert r.status_code == 200, (case, r.text)
                assert len(r.json()["errors"]) == (1 if expected is None else 0), (case, r.text)
                if expected is None:
                    assert "inventory.err_weight_is_quantity" in r.text, (case, r.text)
            assert await _shown(session, auth, item) == (before if expected is None else expected), case
    assert n == 24

@pytest.mark.parametrize("where", ["top", "attributes"])
async def test_a_legacy_weight_g_is_judged_as_the_weight_it_lands(client, auth, session, where):
    """A weight written under the old preset key weight_g lands on the item's weight
    (projections._fold_legacy_category_fields). On a weight-sold item it is judged as that
    weight, whatever its number: one that is not the quantity is refused naming the key, one
    that is lands in the sell unit; a piece-sold item keeps it as the gram weight it gives."""
    def body(sku, qty, weight_g, sell_by="carat"):
        given = {"weight_g": weight_g} if where == "top" else {"attributes": {"weight_g": weight_g}}
        return {"sku": sku, "name": sku, "quantity": qty, "sell_by": sell_by, "category": "colored_stone",
                "status": "available", **given}

    r = await client.post("/items", headers=auth["headers"], json=body(f"WG-NO-{where}", 10, 2))
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "inventory.err_weight_is_quantity"
    assert r.json()["detail"]["params"]["field"] == "weight_g"
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "item"))).scalars().all()
    assert not [p for p in rows if p.state.get("sku") == f"WG-NO-{where}"]

    r = await client.post("/items", headers=auth["headers"], json=body(f"WG-OK-{where}", 10, 10))
    assert r.status_code == 200, r.text
    agreed = await _state(session, auth, r.json()["id"])
    assert (agreed["quantity"], agreed["weight"], agreed["weight_unit"]) == (10, 10, "carat")
    assert "weight_g" not in (agreed.get("attributes") or {})

    r = await client.post("/items", headers=auth["headers"], json=body(f"WG-PC-{where}", 3, 2, "piece"))
    assert r.status_code == 200, r.text
    assert await _shown(session, auth, r.json()["id"]) == ("piece", 3, 2, "gram")

    item = await _create(client, auth, f"WG-EDIT-{where}", 10)
    edits = {"weight_g": {"new": 2}} if where == "top" else {"attributes": {"new": {"weight_g": 2}}}
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": edits})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["params"]["field"] == "weight_g"
    assert await _shown(session, auth, item) == ("carat", 10, 10, "carat")
    edits = {"weight_g": {"new": 7}, "quantity": {"new": 7}} if where == "top" else {
        "attributes": {"new": {"weight_g": 7}}, "quantity": {"new": 7}}
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": edits})
    assert r.status_code == 200, r.text
    assert await _shown(session, auth, item) == ("carat", 7, 7, "carat")
