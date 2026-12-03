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
    item = await _create(client, auth, "WB-SB", 200, sell_by="gram")
    await _emit(session, auth, item, "item.updated",
                {"fields_changed": {"sell_by": {"old": "gram", "new": "carat"}}})
    assert await _shown(session, auth, item) == ("carat", 200, 200, "carat")
    await _emit(session, auth, item, "item.patched", {"weight_unit": "gram", "weight": 3})
    assert await _shown(session, auth, item) == ("carat", 200, 200, "carat")


@pytest.mark.parametrize("field,value", [("weight_unit", "gram"), ("weight", 3)])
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


async def test_patch_refuses_a_sell_unit_change_with_no_quantity(client, auth, session):
    item = await _create(client, auth, "WB-SBQ", 200, sell_by="gram")
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": {
        "sell_by": {"new": "carat"}, "quantity": {"new": None}}})
    assert r.status_code == 422, r.text
    assert await _shown(session, auth, item) == ("gram", 200, 200, "gram")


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
