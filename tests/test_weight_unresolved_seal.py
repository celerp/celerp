# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""One rule for a weight-sold item's stored weight, whichever event writes it (issue #439).

A weight held in the sell unit follows the quantity, and stale fields are given the sell unit
by the event writer on every event that changes the item's measures (engine._seal_net_weight).
A weight an earlier release stored in another weight unit (2 gram on an item sold by the
carat) cannot be read as the quantity nor the quantity as it, so every write that keeps it
keeps it: an edit of another field, a sale, a return, a split, an adjustment, consumption or
production. Only a write that changes the weight or its unit resolves it."""
from __future__ import annotations

import uuid

import pytest

from celerp.models.projections import Projection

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


async def _left_as(session, auth, item_id: str, weight, weight_unit) -> None:
    """The item as an earlier release stored it (a released row, not a write)."""
    session.expire_all()
    row = await session.get(Projection, (auth["company_id"], item_id))
    row.state = {**row.state, "weight": weight, "weight_unit": weight_unit}
    await session.commit()


async def _legacy(client, auth, session, sku: str, qty=10) -> str:
    """v2.10.0's sell-unit change: 10 carat storing 2 gram."""
    item = await _create(client, auth, sku, qty)
    await _left_as(session, auth, item, 2, "gram")
    return item


async def _emit(session, auth, item_id: str, event_type: str, data: dict) -> bool:
    """Whether the event was written: one another guard refuses writes nothing."""
    from fastapi import HTTPException

    from celerp.events.engine import emit_event

    try:
            await emit_event(session, company_id=auth["company_id"], entity_id=item_id, entity_type="item",
                         event_type=event_type, data=data, actor_id=None, location_id=None,
                         source="test", idempotency_key=f"t:{uuid.uuid4()}")
    except HTTPException:
        await session.rollback()
        return False
    await session.commit()
    return True


def _measures(state: dict) -> tuple:
    return state.get("quantity"), state.get("weight"), state.get("weight_unit")


async def test_an_edit_of_another_field_keeps_a_weight_held_in_another_unit(client, auth, session):
    item = await _legacy(client, auth, session, "UNR-EDIT")
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": {
        "name": {"old": "UNR-EDIT", "new": "Renamed"}}})
    assert r.status_code == 200, r.text
    state = await _state(session, auth, item)
    assert state["name"] == "Renamed"
    assert _measures(state) == (10, 2, "gram")


async def test_an_edit_sending_the_stored_weight_back_is_accepted_and_keeps_it(client, auth, session):
    """An edit form sends every field it shows: the stored weight sent back unchanged is no
    contradiction, and the edit of the other field stands."""
    item = await _legacy(client, auth, session, "UNR-FORM")
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": {
        "name": {"old": "UNR-FORM", "new": "Formed"},
        "weight": {"old": 2, "new": 2}, "weight_unit": {"old": "gram", "new": "gram"}}})
    assert r.status_code == 200, r.text
    assert _measures(await _state(session, auth, item)) == (10, 2, "gram")


async def test_setting_the_weight_unit_to_the_sell_unit_resolves_it(client, auth, session):
    item = await _legacy(client, auth, session, "UNR-FIX")
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": {
        "weight_unit": {"old": "gram", "new": "carat"}}})
    assert r.status_code == 200, r.text
    assert _measures(await _state(session, auth, item)) == (10, 10, "carat")


async def test_a_consistent_item_edit_needs_no_extra_step(client, auth, session):
    item = await _create(client, auth, "UNR-OK", 5)
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": {
        "name": {"old": "UNR-OK", "new": "Fine"}}})
    assert r.status_code == 200, r.text
    assert _measures(await _state(session, auth, item)) == (5, 5, "carat")


# Data every item event's schema and projection read, so each can be applied to the same item.
_GENERIC = {
    "new_qty": 4, "quantity_fulfilled": 4, "quantity_restored": 4, "quantity_consumed": 1,
    "quantity_produced": 1, "original_qty": 4, "quantity": 1, "qty": 1, "quantities": [1],
    "restored_status": "available", "new_status": "available", "status": "available",
    "source_doc_id": "doc:census", "doc_number": "C-1", "fields_changed": {},
    "recipe": {}, "workflow": {}, "cost_total": 0, "unit_cost": 0, "parent_cost_total": 0, "child_cost_total": 0,
    "new_price": 0, "price_type": "retail_price", "inventory_account_code": "1200", "account": "5000",
    "consignor_payable_code": "2100", "consignor_id": "contact:census", "consignment_doc_id": "doc:c",
    "bill_doc_id": "doc:b", "source_bill_id": "doc:b", "kind": "freight", "child_id": "item:x",
    "parent_id": "item:y", "parent_sku": "P", "child_sku": "C", "child_category": "colored_stone",
    "category": "colored_stone", "child_ids": [], "merged_into": "item:z", "source_entity_ids": ["item:y"],
    "fulfilled_by": "census", "reversed_by": "census", "reason": "census", "entity_id": "item:x",
    "entity_type": "item", "file_id": "f1", "mime": "image/png", "size": 1, "document_tag": "other",
    "description": "d", "filename": "f.png", "from_account": "1200", "amount": 0,
}
_QUANTITIES = {"new_qty", "quantity_fulfilled", "quantity_restored", "quantity_consumed", "quantity_produced",
               "original_qty"}
# Births give the item its fields (test_weight_sold_boundary); every other event is the census.
_BIRTHS = {"item.created", "item.snapshot"}


def _item_event_types() -> list[str]:
    from celerp.events.schemas import EVENT_SCHEMA_MAP

    return sorted(t for t in EVENT_SCHEMA_MAP if t.startswith("item.") and t not in _BIRTHS)


def _data(event_type: str, location_id: str = "census-location") -> dict:
    """The census data an event's schema declares, and every quantity a projection may read."""
    from celerp.events.schemas import EVENT_SCHEMA_MAP

    given = {**_GENERIC, "to_location_id": location_id}
    return {k: v for k, v in given.items() if k in EVENT_SCHEMA_MAP[event_type].model_fields or k in _QUANTITIES}


def _changes_measures(event_type: str) -> bool:
    from celerp_inventory.projections import apply_item_event

    before = {"sku": "S", "quantity": 10, "sell_by": "carat", "weight": None, "weight_unit": None,
              "status": "available"}
    after = apply_item_event(dict(before), event_type, _data(event_type))
    return any(after.get(k) != before.get(k) for k in ("quantity", "weight", "weight_unit"))


async def test_every_item_event_is_judged():
    """Each registered item event applies to the census data and passes its schema, so the
    census below judges every one of them."""
    from celerp.events.schemas import EVENT_SCHEMA_MAP

    for event_type in _item_event_types():
        EVENT_SCHEMA_MAP[event_type](**_data(event_type))
        _changes_measures(event_type)


async def test_the_census_finds_every_quantity_event():
    """The census below covers what sells, returns, splits, adjusts, consumes, produces and
    restores stock, read from the event registry, not listed by hand."""
    found = {t for t in _item_event_types() if _changes_measures(t)}
    assert {"item.quantity.adjusted", "item.fulfilled", "item.fulfillment_reversed", "item.consumed",
            "item.produced", "item.source_deactivated", "item.merge_undone"} <= found


@pytest.mark.parametrize("event_type", _item_event_types())
async def test_every_item_event_passes_the_seal(client, auth, session, event_type):
    """Every registered item event: an item whose stored weight fields lag (no weight unit, as
    a released row may hold) stores the sell unit and quantity after any event that changes
    its measures or edits it, and a weight held in another weight unit is kept as stored by
    every one of them. An event that changes neither leaves the stale row as it was."""
    r = await client.post("/companies/me/locations", headers=auth["headers"],
                          json={"name": f"Vault {event_type}", "type": "warehouse"})
    assert r.status_code == 200, r.text
    data = _data(event_type, r.json()["id"])
    stale = await _create(client, auth, f"CEN-S-{event_type}", 10)
    await _left_as(session, auth, stale, None, None)
    written = await _emit(session, auth, stale, event_type, dict(data))
    state = await _state(session, auth, stale)
    if written and (_changes_measures(event_type) or event_type in ("item.updated", "item.patched")):
        assert state["weight_unit"] == "carat" and state["weight"] == state["quantity"]
    else:
        assert (state["weight"], state["weight_unit"]) == (None, None)

    legacy = await _legacy(client, auth, session, f"CEN-L-{event_type}")
    await _emit(session, auth, legacy, event_type, dict(data))
    state = await _state(session, auth, legacy)
    assert (state["weight"], state["weight_unit"]) == (2, "gram")


async def test_a_split_keeps_the_mothers_weight_held_in_another_unit(client, auth, session):
    """A split takes carats off the mother; how her stored grams divide is not known, so they are
    kept as stored for a person to check, and the child stores her own carats."""
    mother = await _legacy(client, auth, session, "UNR-SPLIT")
    r = await client.post(f"/items/{mother}/split", headers=auth["headers"], json={
        "children": [{"sku": "UNR-SPLIT-A", "quantity": 3, "weight": 3}]})
    assert r.status_code == 200, r.text
    assert _measures(await _state(session, auth, mother)) == (7, 2, "gram")
    child = r.json()["children"][0]["id"]
    assert _measures(await _state(session, auth, child)) == (3, 3, "carat")


async def test_a_split_of_a_stale_mother_stores_her_sell_unit(client, auth, session):
    mother = await _create(client, auth, "STALE-SPLIT", 10)
    await _left_as(session, auth, mother, None, None)
    r = await client.post(f"/items/{mother}/split", headers=auth["headers"], json={
        "children": [{"sku": "STALE-SPLIT-A", "quantity": 3, "weight": 3}]})
    assert r.status_code == 200, r.text
    assert _measures(await _state(session, auth, mother)) == (7, 7, "carat")


async def _merge(client, auth, ids: list[str]):
    from test_helpers import merge_items

    return await merge_items(client, headers=auth["headers"],
                             json={"source_entity_ids": ids, "target_sku_from": ids[0]})


async def test_a_merge_sums_a_weight_its_sources_keep_in_another_unit(client, auth, session):
    """Two lots sold by the carat that each keep their grams merge into one keeping both: the
    carats summed as its quantity and the grams summed beside them; undoing the merge gives
    each lot back its own pair."""
    a = await _legacy(client, auth, session, "UNR-MRG-A", qty=4)
    b = await _legacy(client, auth, session, "UNR-MRG-B", qty=6)
    r = await _merge(client, auth, [a, b])
    assert r.status_code == 200, r.text
    merged = r.json()["id"]
    assert _measures(await _state(session, auth, merged)) == (10, 4, "gram")
    r = await client.post(f"/items/{merged}/undo-merge", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert _measures(await _state(session, auth, a)) == (4, 2, "gram")
    assert _measures(await _state(session, auth, b)) == (6, 2, "gram")


@pytest.mark.parametrize("sell_by, held, way_out", [
    ("carat", [(2, "gram"), (3, "gram"), None], "carat"),   # most keep grams: only the sell unit is accepted
    ("piece", [(2, "gram"), (3, "gram"), (1, "carat")], "gram"),   # weight apart from the quantity: the unit most hold
])
async def test_a_merge_of_weights_in_two_units_is_refused_with_a_way_out_that_works(client, auth, session, sell_by, held, way_out):
    """Grams cannot be added to carats: the merge is refused, naming each item and its weight unit,
    and nothing is merged. The refusal names the one unit to set each other item's weight in,
    and doing so lets the merge through."""
    ids = []
    for n, pair in enumerate(held):
        ids.append(await _create(client, auth, f"UNR-MIX-{sell_by}-{n}", 4, sell_by=sell_by))
        if pair:
            await _left_as(session, auth, ids[-1], *pair)
    r = await _merge(client, auth, ids)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert f"unr-mix-{sell_by}-0 (gram)" in detail["message"].lower()
    assert detail["message"].endswith(f"set its weight in {way_out}.")
    assert (await _state(session, auth, ids[0])).get("status") != "merged"
    for item in ids:
        state = await _state(session, auth, item)
        if (state.get("weight_unit") or state.get("sell_by")) != way_out:
            r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": {
                "weight": {"old": state.get("weight"), "new": state["quantity"]},
                "weight_unit": {"old": state.get("weight_unit"), "new": way_out}}})
            assert r.status_code == 200, r.text
    r = await _merge(client, auth, ids)
    assert r.status_code == 200, r.text


async def test_a_merge_sums_weights_recorded_in_one_unit(client, auth, session):
    """Lots sold by the piece that record their weight in one unit merge with the weights summed."""
    ids = []
    for sku in ("PCS-MRG-A", "PCS-MRG-B"):
        item = await _create(client, auth, sku, 1, sell_by="piece")
        await _left_as(session, auth, item, 2, "gram")
        ids.append(item)
    r = await _merge(client, auth, ids)
    assert r.status_code == 200, r.text
    assert _measures(await _state(session, auth, r.json()["id"])) == (2, 4, "gram")


async def test_a_part_carved_off_a_lot_keeps_its_weight_held_in_another_unit(client, auth, session):
    """A document that takes part of a lot (an invoice line on part of a parcel) carves carats
    off it; the mother keeps her grams as stored, as a split does."""
    from celerp_inventory.routes import split_off_child

    mother = await _legacy(client, auth, session, "UNR-CARVE")
    session.expire_all()
    row = await session.get(Projection, (auth["company_id"], mother))
    await split_off_child(session, company_id=auth["company_id"], user_id=None, parent_proj=row,
                          child_qty=4, action="invoice")
    await session.commit()
    assert _measures(await _state(session, auth, mother)) == (6, 2, "gram")


async def test_stock_added_to_a_lot_keeps_its_weight_held_in_another_unit(client, auth, session):
    """Receiving or taking back carats onto a lot moves its quantity; the grams it keeps stay."""
    from celerp.services.units import build_unit_map, units_of
    from celerp.models.company import Company
    from celerp_inventory.routes import restock_measures

    lot = await _legacy(client, auth, session, "UNR-RESTOCK")
    state = await _state(session, auth, lot)
    unit_map = build_unit_map(units_of(await session.get(Company, auth["company_id"])))
    await restock_measures(session, company_id=auth["company_id"], user_id=None, lot_id=lot, lot_state=state,
                           new_qty=12, unit_map=unit_map, source="test", idempotency_key=f"t:{uuid.uuid4()}",
                           metadata={})
    await session.commit()
    assert _measures(await _state(session, auth, lot)) == (10, 2, "gram")


async def test_the_event_writer_judges_a_sell_unit_change_without_its_quantity(client, auth, session):
    """Any writer, not only the item routes: an event that moves an item onto another sell
    unit without its quantity in that unit, where keeping the numbers would misstate them (10
    carat storing 2 gram moved to gram), is refused by the event writer itself, and the item
    keeps its measures. A move between two weight units alone otherwise is a unit correction
    that keeps them. A weight a writer passes that contradicts the quantity is not refused
    there: it is replaced by the sealed one."""
    from fastapi import HTTPException

    from celerp.events.engine import emit_event

    def to_gram(entity_id):
        return emit_event(session, company_id=auth["company_id"], entity_id=entity_id, entity_type="item",
                          event_type="item.updated", data={"fields_changed": {"sell_by": {"old": "carat", "new": "gram"}}},
                          actor_id=None, location_id=None, source="test", idempotency_key=f"t:{uuid.uuid4()}")

    legacy = await _legacy(client, auth, session, "SEAL-UNIT-G")
    with pytest.raises(HTTPException) as refused:
        await to_gram(legacy)
    await session.rollback()
    assert refused.value.status_code == 422
    assert refused.value.detail["message_key"] == "inventory.err_sell_unit_needs_quantity", refused.value.detail
    assert _measures(await _state(session, auth, legacy)) == (10, 2, "gram")

    corrected = await _create(client, auth, "SEAL-UNIT-C", 10)
    await to_gram(corrected)
    await session.commit()
    assert _measures(await _state(session, auth, corrected)) == (10, 10, "gram")

    item = await _create(client, auth, "SEAL-UNIT", 10)

    assert await _emit(session, auth, item, "item.updated", {"fields_changed": {"weight": {"old": 10, "new": 3}}})
    assert _measures(await _state(session, auth, item)) == (10, 10, "carat")


@pytest.mark.parametrize("changes, refused, way_out, after", [
    # The weight cell saved unchanged: 2 is the gram weight shown, so nothing moves.
    ({"weight": {"old": 2, "new": 2}}, None, None, (10, 2, "gram")),
    # 3 typed there is 3 gram, never 3 carat: refused naming the unit the weight is the quantity in,
    # and setting that unit resolves the lot as test_setting_the_weight_unit_to_the_sell_unit_resolves_it does.
    ({"weight": {"old": 2, "new": 3}}, ("inventory.err_weight_is_quantity", "weight_unit"),
     {"weight_unit": {"old": "gram", "new": "carat"}}, (10, 10, "carat")),
    # Corrected to gram with no amount: the 10 would replace the 2 gram recorded, so the weight in
    # gram is asked for, and given with the change it lands as the lot's quantity.
    ({"sell_by": {"old": "carat", "new": "gram"}}, ("inventory.err_switch_needs_weight", None),
     {"sell_by": {"old": "carat", "new": "gram"}, "weight": {"old": 2, "new": 2}}, (2, 2, "gram")),
], ids=["weight_sent_back", "new_weight", "unit_onto_the_kept_weight"])
async def test_a_weight_kept_in_another_unit_is_never_read_as_the_quantity(
        client, auth, session, changes, refused, way_out, after):
    item = await _legacy(client, auth, session, f"UNR-K{uuid.uuid4().hex[:4]}")
    before = _measures(await _state(session, auth, item))
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": changes})
    if refused is None:
        assert r.status_code == 200, r.text
    else:
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["message_key"] == refused[0], detail
        # The field is named by its label (Net Weight Unit).
        assert refused[1] is None or refused[1] in detail["params"]["field"].lower().replace(" ", "_"), detail
        assert _measures(await _state(session, auth, item)) == before
        r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": way_out})
        assert r.status_code == 200, r.text
    assert _measures(await _state(session, auth, item)) == after
