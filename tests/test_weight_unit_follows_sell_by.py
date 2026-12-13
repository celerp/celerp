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
@pytest.mark.parametrize("sent, refused", [
    ({}, False),
    ({"child_weight": 1000, "child_weight_unit": "carat"}, False),
    ({"child_weight": 3, "child_weight_unit": "carat"}, True),
    ({"child_weight_unit": "gram"}, True),
], ids=["no_weight", "matching_weight", "conflicting_weight", "conflicting_weight_unit"])
async def test_transform_into_a_weight_unit_takes_that_unit(client, session, auth, sent, refused):
    """The child sold by carat weighs its quantity in carats; a typed weight or weight unit
    that disagrees is refused, as every other item write refuses it, and nothing is written."""
    parent = await _gram_item(client, auth)
    r = await client.post(f"/items/{parent}/transform", headers=auth["headers"], json={
        "child_sku": f"WC-{uuid.uuid4().hex[:6]}", "child_category": "Gold", "child_sell_by": "carat",
        "child_quantity": 1000, **sent})
    session.expire_all()
    if refused:
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["message_key"] == "inventory.err_weight_is_quantity"
        assert (await _state(session, auth, parent))["status"] == "available"
        return
    assert r.status_code == 200, r.text
    child = r.json().get("child_id") or r.json().get("id")
    s = await _state(session, auth, child)
    assert (s["quantity"], s["sell_by"], s["weight"], s["weight_unit"]) == (1000, "carat", 1000, "carat")


@pytest.mark.asyncio
async def test_transform_into_pieces_keeps_the_weight_sent_for_the_child(client, session, auth):
    """A child sold by the piece is not weighed by its quantity: the weight typed for it is kept."""
    parent = await _gram_item(client, auth)
    r = await client.post(f"/items/{parent}/transform", headers=auth["headers"], json={
        "child_sku": f"WC-{uuid.uuid4().hex[:6]}", "child_category": "Gold", "child_sell_by": "piece",
        "child_quantity": 4, "child_weight": 2.5, "child_weight_unit": "carat"})
    assert r.status_code == 200, r.text
    session.expire_all()
    s = await _state(session, auth, r.json().get("child_id") or r.json().get("id"))
    assert (s["quantity"], s["sell_by"], s["weight"], s["weight_unit"]) == (4, "piece", 2.5, "carat")


@pytest.mark.asyncio
async def test_a_merge_of_a_lot_keeping_a_weight_in_another_unit_is_refused(client, session, auth):
    """A weight a lot holds in another weight unit is a measurement of its own (units.
    net_weight_in_other_unit): the merge is refused naming the units, never read across them."""
    a, b = await _gram_item(client, auth, 10), await _gram_item(client, auth, 20)
    for item in (a, b):
        await _patch(client, auth, item, sell_by="carat")
    # A lot a release before the fix left with its weight in grams.
    session.expire_all()
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": a})
    row.state = {**row.state, "weight_unit": "gram"}
    await session.commit()
    session.expire_all()
    before = [await _state(session, auth, item) for item in (a, b)]
    r = await merge_items(client, headers=auth["headers"],
                          json={"source_entity_ids": [a, b], "target_sku_from": a})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "inventory.err_merge_weight_units"
    session.expire_all()
    assert [await _state(session, auth, item) for item in (a, b)] == before


# The owner's contract for patch_item: the effective sell unit and quantity are resolved once
# from the stored item plus what the caller sent, then weight, weight_unit and pieces follow.

async def _refused(client, session, auth, item, **changes):
    session.expire_all()
    before = await _state(session, auth, item)
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={
        "fields_changed": {k: {"old": None, "new": v} for k, v in changes.items()}})
    assert r.status_code == 422, r.text
    session.expire_all()
    assert await _state(session, auth, item) == before


def _amounts(s):
    return (s.get("quantity"), s.get("sell_by"), s.get("weight"), s.get("weight_unit"))


@pytest.mark.asyncio
async def test_a_unit_only_correction_keeps_the_numbers_and_the_money(client, session, auth):
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"WU-{uuid.uuid4().hex[:6]}", "name": "Gold", "quantity": 200.0, "sell_by": "gram",
        "status": "available", "cost_total": 100.0, "retail_price": 7.5})
    assert r.status_code == 200, r.text
    item = r.json()["id"]
    await _patch(client, auth, item, sell_by="carat")
    s = await _state(session, auth, item)
    assert _amounts(s) == (200, "carat", 200, "carat")
    assert (float(s["cost_total"]), float(s["retail_price"])) == (100.0, 7.5)


@pytest.mark.asyncio
async def test_a_quantity_only_edit_keeps_a_weight_held_in_another_unit(client, session, auth):
    item = await _gram_item(client, auth)
    session.expire_all()
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": item})
    row.state = {**row.state, "sell_by": "carat"}
    await session.flush()
    await _patch(client, auth, item, quantity=150.25)
    assert _amounts(await _state(session, auth, item)) == (150.25, "carat", 200, "gram")


@pytest.mark.asyncio
async def test_unit_and_quantity_together_keep_both_requested_values(client, session, auth):
    item = await _gram_item(client, auth)
    await _patch(client, auth, item, sell_by="carat", quantity=1000)
    s = await _state(session, auth, item)
    assert _amounts(s) == (1000, "carat", 1000, "carat")
    assert float(s["cost_total"]) == 100.0


@pytest.mark.asyncio
async def test_precision_is_checked_against_the_unit_the_item_ends_with(client, session, auth):
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"WU-{uuid.uuid4().hex[:6]}", "name": "Stone", "quantity": 5, "sell_by": "piece",
        "weight": 2.5, "weight_unit": "carat", "status": "available"})
    assert r.status_code == 200, r.text
    stone = r.json()["id"]
    await _patch(client, auth, stone, sell_by="carat", quantity=2.75)
    assert _amounts(await _state(session, auth, stone)) == (2.75, "carat", 2.75, "carat")
    gold = await _gram_item(client, auth)
    await _refused(client, session, auth, gold, sell_by="piece", quantity=2.5)
    kilo = await _gram_item(client, auth, 1.5)
    await _patch(client, auth, kilo, sell_by="kg", quantity=1.234)
    await _refused(client, session, auth, kilo, sell_by="gram")


@pytest.mark.asyncio
async def test_a_refused_unit_edit_leaves_the_item_as_it_was(client, session, auth):
    item = await _gram_item(client, auth)
    await _refused(client, session, auth, item, sell_by="carat", quantity=1.005)
    await _refused(client, session, auth, item, quantity=-1)
    assert _amounts(await _state(session, auth, item)) == (200, "gram", 200, "gram")


@pytest.mark.asyncio
async def test_a_weight_edit_on_a_weight_sold_item_cannot_split_quantity_and_weight(client, session, auth):
    item = await _gram_item(client, auth)
    await _refused(client, session, auth, item, quantity=300, weight=250)
    await _refused(client, session, auth, item, sell_by="carat", weight_unit="gram")
    await _refused(client, session, auth, item, weight=250)   # a weight alone never moves the quantity
    await _patch(client, auth, item, quantity=250)
    assert _amounts(await _state(session, auth, item)) == (250, "gram", 250, "gram")
    await _patch(client, auth, item, sell_by="carat", quantity=90, weight=90)
    assert _amounts(await _state(session, auth, item)) == (90, "carat", 90, "carat")


@pytest.mark.asyncio
async def test_a_new_weight_sold_item_takes_its_weight_from_its_quantity(client, session, auth):
    item = (await client.post("/items", headers=auth["headers"], json={
        "sku": f"WU-{uuid.uuid4().hex[:6]}", "name": "Gold", "quantity": 200.0, "sell_by": "gram",
        "status": "available"})).json()["id"]
    assert _amounts(await _state(session, auth, item)) == (200, "gram", 200, "gram")
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"WU-{uuid.uuid4().hex[:6]}", "name": "Gold", "quantity": 200.0, "sell_by": "gram",
        "weight": 150.0, "status": "available"})
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_a_unit_switch_with_a_new_weight_keeps_the_weight_sent(client, session, auth):
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"WU-{uuid.uuid4().hex[:6]}", "name": "Stone", "quantity": 5, "sell_by": "piece",
        "weight": 10.0, "weight_unit": "gram", "status": "available"})
    stone = r.json()["id"]
    await _patch(client, auth, stone, sell_by="gram", weight=50)
    assert _amounts(await _state(session, auth, stone)) == (50, "gram", 50, "gram")


@pytest.mark.asyncio
async def test_clearing_the_weight_of_a_weight_sold_item_is_refused(client, session, auth):
    item = await _gram_item(client, auth)
    await _refused(client, session, auth, item, weight="")
    await _refused(client, session, auth, item, weight=None)


@pytest.mark.asyncio
async def test_a_stale_weight_in_the_sell_unit_follows_the_next_write(client, session, auth):
    item = await _gram_item(client, auth)
    session.expire_all()
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": item})
    row.state = {**row.state, "weight": 150.0}
    await session.flush()
    await _patch(client, auth, item, name="Gold bar")
    assert _amounts(await _state(session, auth, item)) == (200, "gram", 200, "gram")
    await _patch(client, auth, item, sell_by="carat")
    assert _amounts(await _state(session, auth, item)) == (200, "carat", 200, "carat")


@pytest.mark.asyncio
async def test_stock_that_leaves_a_weight_sold_lot_takes_its_weight_with_it(client, session, auth):
    from test_bill_money_to_the_cent import _sell
    item = await _gram_item(client, auth)
    r = await client.post(f"/items/{item}/adjust", headers=auth["headers"], json={"new_qty": 180})
    assert r.status_code == 200, r.text
    assert _amounts(await _state(session, auth, item)) == (180, "gram", 180, "gram")
    await _sell(client, auth, item, 30, sell_by="gram")
    s = await _state(session, auth, item)
    assert s["quantity"] < 180 and _amounts(s)[2:] == (s["quantity"], "gram")


@pytest.mark.asyncio
async def test_a_split_of_a_weight_sold_lot_gives_each_part_its_own_weight_and_keeps_another_unit(client, session, auth):
    item = await _gram_item(client, auth)
    session.expire_all()
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": item})
    row.state = {**row.state, "weight_unit": "carat"}
    await session.flush()
    r = await client.post(f"/items/{item}/split", headers=auth["headers"], json={
        "children": [{"sku": f"WS-{uuid.uuid4().hex[:6]}", "quantity": 30}]})
    assert r.status_code == 200, r.text
    child = r.json()["children"][0]["id"]
    session.expire_all()
    assert _amounts(await _state(session, auth, child)) == (30, "gram", 30, "gram")
    assert _amounts(await _state(session, auth, item)) == (170, "gram", 200, "carat")


@pytest.mark.asyncio
async def test_a_split_part_whose_weight_is_not_its_quantity_is_refused(client, session, auth):
    item = await _gram_item(client, auth)
    session.expire_all()
    before = await _state(session, auth, item)
    for body in ({"children": [{"quantity": 30, "weight": 25}]},
                 {"children": [{"quantity": 30}], "mother_qty": 170, "mother_weight": 160}):
        r = await client.post(f"/items/{item}/split", headers=auth["headers"], json=body)
        assert r.status_code == 422, r.text
        session.expire_all()
        assert await _state(session, auth, item) == before


@pytest.mark.asyncio
async def test_a_part_carved_off_a_weight_sold_lot_takes_its_weight_and_unit(client, session, auth):
    from celerp_inventory.routes import split_off_child
    item = await _gram_item(client, auth)
    session.expire_all()
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": item})
    # A lot an import left without a weight and with a stale weight unit.
    row.state = {k: v for k, v in row.state.items() if k != "weight"} | {"weight_unit": "carat"}
    await session.commit()
    child, _sku = await split_off_child(session, company_id=auth["company_id"], user_id=auth["user_id"],
                                        parent_proj=row, child_qty=30, action="ship")
    await session.commit()
    session.expire_all()
    assert _amounts(await _state(session, auth, child)) == (30, "gram", 30, "gram")
    assert _amounts(await _state(session, auth, item)) == (170, "gram", 170, "gram")


@pytest.mark.asyncio
async def test_a_merged_weight_sold_lot_weighs_its_resulting_quantity(client, session, auth):
    a, b = await _gram_item(client, auth, 10), await _gram_item(client, auth, 20)
    session.expire_all()
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": b})
    # One source an import left without a weight.
    row.state = {k: v for k, v in row.state.items() if k != "weight"}
    await session.commit()
    r = await merge_items(client, headers=auth["headers"], json={
        "source_entity_ids": [a, b], "target_sku_from": a, "resulting_quantity": 25})
    assert r.status_code == 200, r.text
    session.expire_all()
    assert _amounts(await _state(session, auth, r.json()["id"])) == (25, "gram", 25, "gram")


@pytest.mark.asyncio
async def test_a_merge_quantity_finer_than_its_unit_is_refused(client, session, auth):
    a, b = await _gram_item(client, auth, 10), await _gram_item(client, auth, 20)
    session.expire_all()
    before = [await _state(session, auth, x) for x in (a, b)]
    r = await merge_items(client, headers=auth["headers"], json={
        "source_entity_ids": [a, b], "target_sku_from": a, "resulting_quantity": 25.12345})
    assert r.status_code == 422, r.text
    session.expire_all()
    assert [await _state(session, auth, x) for x in (a, b)] == before


async def test_the_demo_items_sold_by_weight_weigh_their_quantity(client, session):
    from celerp.services.demo import seed_demo_items
    from test_tax_acceptance_matrix import _demo_company

    auth, _ = await _demo_company(client, session, "USD")
    await seed_demo_items(session, auth["company_id"], auth["user_id"], vertical="gemstones")
    await session.flush()
    body = (await client.get("/items?limit=200", headers=auth["headers"])).json()
    lots = [i for i in (body["items"] if isinstance(body, dict) else body) if i.get("sell_by") == "carat"]
    assert lots
    assert [(i["sku"], float(i.get("weight") or 0), i.get("weight_unit")) for i in lots] == [
        (i["sku"], float(i["quantity"]), "carat") for i in lots]


async def _lots_of(session, auth, field: str, value: str) -> list[dict]:
    from sqlalchemy import select
    session.expire_all()
    return [p.state for p in (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "item",
        Projection.state[field].as_string() == value))).scalars()]


@pytest.mark.asyncio
async def test_a_lot_produced_by_weight_weighs_its_quantity(client, session, auth):
    from mfg_runs import issue, product, receive, run
    from test_cost_restatement import _item
    part = await _item(client, auth, 10.0, qty=10, sku=f"WP-{uuid.uuid4().hex[:6]}")
    made = await product(client, auth, [(part, 1)])
    await _patch(client, auth, made, sell_by="gram", quantity=0)
    order = await run(client, auth, made, 2)
    assert (await issue(client, auth, order)).status_code == 200
    r = await receive(client, auth, order, 2)
    assert r.status_code == 200, r.text
    [lot] = await _lots_of(session, auth, "parent_item_id", made)
    assert _amounts(lot) == (2, "gram", 2, "gram")


@pytest.mark.asyncio
async def test_goods_returned_by_weight_weigh_their_quantity(client, session, auth):
    from test_cost_follows_goods import _invoice
    from test_credit_and_return_bounds import _cn, _return
    item = await _gram_item(client, auth)
    sku = (await _state(session, auth, item))["sku"]
    inv = await _invoice(client, auth, [(item, sku, 5)])
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": item, "qty": 5}])
    r = await _return(client, auth, cn, sku, 5, item)
    assert r.status_code == 200, r.text
    [back] = r.json()["received_items"]
    assert _amounts(await _state(session, auth, back["item_id"])) == (5, "gram", 5, "gram")


@pytest.mark.asyncio
async def test_a_historical_delivery_lot_sold_by_weight_weighs_its_quantity(client, session, auth):
    from celerp_docs.routes import record_historical_delivery
    from test_cost_follows_goods import _invoice
    item = await _gram_item(client, auth)
    session.expire_all()
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": item})
    row.state = {**row.state, "weight_unit": "carat"}  # a row an older release left stale
    await session.flush()
    sku = row.state["sku"]
    inv = await _invoice(client, auth, [(item, sku, 5)])
    lot = f"item:{uuid.uuid4()}"
    await record_historical_delivery(
        session, auth["company_id"], inv, actor_id=auth["user_id"], source="migration",
        idempotency_key=f"m:{inv}:delivered",
        lines=[{"line": 0, "item_id": item, "quantity": 5, "cost": 2.5, "lot_id": lot, "date": "2025-02-03"}])
    await session.commit()
    assert _amounts(await _state(session, auth, lot)) == (5, "gram", 5, "gram")


@pytest.mark.asyncio
async def test_a_migrated_item_sold_by_weight_weighs_its_opening_stock(client, session):
    from decimal import Decimal

    from celerp.importers.schema import CIFInventoryAdjustment, CIFItem
    from celerp.importers.sinks import sink_for
    from test_migration_sinks import _no_attachments, _persist_mappings, _sink_context

    _headers, context = await _sink_context(client, session, _no_attachments)
    item = CIFItem(source_system="manager_io", source_type="InventoryItem", source_external_id="wu-1",
                   sku="WU-MIG", name="Gold", status="available", sell_by="gram", weight=Decimal("9"))
    created = await sink_for("items").import_batch(context, [item])
    assert created.created == 1, created
    await _persist_mappings(context, created)
    opening = CIFInventoryAdjustment(
        source_system="manager_io", source_type="InventoryItem", source_external_id="wu-1-open",
        kind="opening", adjustment_date="2025-01-01", item_external_id="wu-1",
        quantity=Decimal("3"), value=Decimal("30"))
    result = await sink_for("inventory_adjustments").import_batch(context, [opening])
    assert result.created == 1, result
    session.expire_all()
    state = (await session.get(Projection, (context.company_id, created.mappings[0].target_entity_id))).state
    assert _amounts(state) == (3, "gram", 3, "gram")


async def _switch_lot(client, auth, direction: str, stored: bool) -> str:
    """A lot to switch kind of unit: carat 10 ct to piece (stored = it holds a piece count of 3),
    or piece 10 to carat (stored = it holds a weight of 2.5 ct)."""
    body = ({"sell_by": "carat", "quantity": 10.0} | ({"attributes": {"pieces": 3}} if stored else {})
            if direction == "w2p" else
            {"sell_by": "piece", "quantity": 10, "attributes": {"pieces": 10}}
            | ({"weight": 2.5, "weight_unit": "carat"} if stored else {}))
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"WU-{uuid.uuid4().hex[:6]}", "name": "Rubies", "status": "available", **body})
    assert r.status_code == 200, r.text
    return r.json()["id"]


_NEEDS_PIECES, _NEEDS_WEIGHT = "inventory.err_switch_needs_pieces", "inventory.err_switch_needs_weight"


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["edit", "import"])
@pytest.mark.parametrize("direction, stored, sent, expected", [
    # carat 10 ct -> piece: (quantity, weight, weight_unit, pieces) after, or the refusal's key.
    ("w2p", False, {}, _NEEDS_PIECES),
    ("w2p", False, {"weight": 0.5}, _NEEDS_PIECES),
    ("w2p", False, {"pieces": 4}, (4, 10.0, "carat", 4)),
    ("w2p", False, {"quantity": 5}, (5, 10.0, "carat", None)),
    ("w2p", True, {}, (3, 10.0, "carat", 3)),
    ("w2p", True, {"pieces": 4}, (4, 10.0, "carat", 4)),
    ("w2p", True, {"quantity": 5}, (5, 10.0, "carat", 3)),
    # piece 10 -> carat.
    ("p2w", False, {}, _NEEDS_WEIGHT),
    ("p2w", False, {"pieces": 12}, _NEEDS_WEIGHT),
    ("p2w", False, {"weight": 2.5}, (2.5, 2.5, "carat", 10)),
    ("p2w", False, {"quantity": 3}, (3, 3, "carat", 10)),
    ("p2w", True, {}, (2.5, 2.5, "carat", 10)),
    ("p2w", True, {"quantity": 3}, (3, 3, "carat", 10)),
    ("p2w", True, {"quantity": 3, "weight": 2.5}, "inventory.err_weight_is_quantity"),
])
async def test_a_switch_between_kinds_of_unit_takes_the_amount_sent_or_stored_else_is_refused(
        client, session, auth, door, direction, stored, sent, expected):
    # A switch between weight and pieces lands the same through an item edit and an import
    # record: an amount of the new kind that is sent wins, else the stored one; with neither the
    # quantity is unknown, so the switch is refused naming what to send and the lot is untouched.
    item = await _switch_lot(client, auth, direction, stored)
    changes = {"sell_by": "piece" if direction == "w2p" else "carat", **sent}
    session.expire_all()
    before = await _state(session, auth, item)
    if door == "edit":
        r = await client.patch(f"/items/{item}", headers=auth["headers"], json={
            "fields_changed": {k: {"old": None, "new": v} for k, v in changes.items()}})
        refused = r.json()["detail"]["message_key"] if r.status_code == 422 else None
        assert r.status_code in (200, 422), r.text
    else:
        r = await client.post("/items/import/batch", headers=auth["headers"], json={"records": [{
            "entity_id": item, "event_type": "item.patched", "source": "csv_import", "data": changes,
            "idempotency_key": f"csv:item:{item}:patch:{uuid.uuid4().hex}"}]})
        assert r.status_code == 200, r.text
        errors = r.json()["errors"]
        refused = errors[0]["params"]["refusal"]["message_key"] if errors else None
    session.expire_all()
    s = await _state(session, auth, item)
    if isinstance(expected, str):
        assert refused == expected, r.text
        assert s == before, s
    else:
        assert refused is None, r.text
        assert (s["quantity"], s.get("weight"), s.get("weight_unit"),
                (s.get("attributes") or {}).get("pieces")) == expected, s


async def _carat_lot_of_three_stones(client, auth) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"WU-{uuid.uuid4().hex[:6]}", "name": "Rubies", "sell_by": "carat",
        "quantity": 10.0, "attributes": {"pieces": 3}, "status": "available"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _piece_lot_of_ten_stones(client, auth) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"WU-{uuid.uuid4().hex[:6]}", "name": "Rubies", "sell_by": "piece", "quantity": 10,
        "weight": 2.5, "weight_unit": "carat", "attributes": {"pieces": 10}, "status": "available",
        "cost_total": 100.0})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _batch_switch(client, auth, item, unit):
    r = await client.post("/items/import/batch", headers=auth["headers"], json={"records": [{
        "entity_id": item, "event_type": "item.patched", "source": "csv_import",
        "data": {"name": "Rubies", "sell_by": unit},
        "idempotency_key": f"csv:item:{item}:patch:{uuid.uuid4().hex}"}]})
    assert r.status_code == 200 and not r.json()["errors"], r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("make_lot, unit, expected", [
    # 10 stones weighing 2.5 ct, sold by carat: the lot holds its 2.5 ct, never 10 ct.
    (_piece_lot_of_ten_stones, "carat", ("carat", 2.5, 2.5, "carat", 10, 100.0)),
    # 3 stones weighing 10 ct, sold by the piece: the lot holds its 3 stones and keeps its weight.
    (_carat_lot_of_three_stones, "piece", ("piece", 3, 10.0, "carat", 3, None)),
], ids=["piece_to_carat", "carat_to_piece"])
async def test_a_unit_switch_with_no_amount_lands_the_same_through_import_and_item_edit(
        client, session, auth, make_lot, unit, expected):
    # A switch between kinds of unit that names no amount takes the lot's stored measure of the
    # new kind, whether it arrives as an import record, a CSV upsert row or an item edit.
    imported, upserted, edited = [await make_lot(client, auth) for _ in range(3)]
    await _batch_switch(client, auth, imported, unit)
    await _upsert(session, auth, {"sku": (await _state(session, auth, upserted))["sku"],
                                  "name": "Rubies", "sell_by": unit})
    await _patch(client, auth, edited, sell_by=unit)
    for item in (imported, upserted, edited):
        s = await _state(session, auth, item)
        assert (s["sell_by"], s["quantity"], s.get("weight"), s.get("weight_unit"),
                (s.get("attributes") or {}).get("pieces"), s.get("cost_total")) == expected, s


@pytest.mark.asyncio
async def test_a_csv_switch_divides_a_price_total_by_the_quantity_it_lands(client, session, auth):
    # 10 stones weighing 2.5 ct switched to carat by a CSV row with a retail total of 1000 and no
    # amount: the lot lands 2.5 ct, so the carat price is 1000 / 2.5, never 1000 / 10 stones.
    lot = await _piece_lot_of_ten_stones(client, auth)
    await _upsert(session, auth, {"sku": (await _state(session, auth, lot))["sku"], "name": "Rubies",
                                  "sell_by": "carat", "retail_price_total": "1000"})
    s = await _state(session, auth, lot)
    assert (s["sell_by"], s["quantity"], s.get("retail_price")) == ("carat", 2.5, 400.0), s


@pytest.mark.asyncio
async def test_an_item_edit_unit_switch_with_a_quantity_keeps_the_piece_count(client, session, auth):
    # The same switch on the item page with an explicit quantity keeps that quantity and the
    # stored piece count: the switch never rewrites pieces, only an edit of a piece-sold quantity does.
    item = await _carat_lot_of_three_stones(client, auth)
    await _patch(client, auth, item, sell_by="piece", quantity=5)
    s = await _state(session, auth, item)
    assert (s["sell_by"], s["quantity"], (s.get("attributes") or {}).get("pieces")) == ("piece", 5, 3), s
    await _patch(client, auth, item, quantity=4)
    s = await _state(session, auth, item)
    assert (s["quantity"], (s.get("attributes") or {}).get("pieces")) == (4, 4), s


@pytest.mark.asyncio
async def test_a_piece_item_created_with_a_weight_and_no_quantity_holds_nothing(client, session, auth):
    # A weight is the quantity only of an item sold by weight: a ring sold by the piece that
    # weighs 2.5 g starts with nothing on hand and keeps its weight as sent.
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"WU-{uuid.uuid4().hex[:6]}", "name": "Ring", "sell_by": "piece",
        "weight": 2.5, "weight_unit": "gram"})
    assert r.status_code == 200, r.text
    s = await _state(session, auth, r.json()["id"])
    assert (s["quantity"], s["weight"], s["weight_unit"]) == (0, 2.5, "gram"), s


async def _upsert(session, auth, row: dict):
    from celerp_inventory.services import import_items
    res = await import_items(session, auth["company_id"], auth["user_id"], "owner", {}, [row],
                             upsert=True, filename=None, idempotency_key=None)
    session.expire_all()
    return res


@pytest.mark.asyncio
async def test_an_import_upsert_with_no_amount_in_the_sell_unit_keeps_the_stock(client, session, auth):
    # A CSV row that updates only the piece count of a lot sold by carat carries no amount in
    # carats: the lot keeps its 10 ct, as an item edit of the piece count does. A row that does
    # give the weight in carats moves it, and a piece item given only a weight keeps its count.
    lot = await _carat_lot_of_three_stones(client, auth)
    sku = (await _state(session, auth, lot))["sku"]
    await _upsert(session, auth, {"sku": sku, "name": "Rubies", "pieces": "4"})
    s = await _state(session, auth, lot)
    assert (*_amounts(s), (s.get("attributes") or {}).get("pieces")) == (10, "carat", 10, "carat", 4), s
    await _upsert(session, auth, {"sku": sku, "name": "Rubies", "weight": "8", "weight_unit": "carat"})
    s = await _state(session, auth, lot)
    assert (*_amounts(s), (s.get("attributes") or {}).get("pieces")) == (8, "carat", 8, "carat", 4), s

    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"WU-{uuid.uuid4().hex[:6]}", "name": "Rings", "sell_by": "piece", "quantity": 5,
        "attributes": {"pieces": 5}, "status": "available"})
    ring = r.json()["id"]
    await _upsert(session, auth, {"sku": (await _state(session, auth, ring))["sku"], "name": "Rings",
                                  "weight": "2.5", "weight_unit": "gram"})
    s = await _state(session, auth, ring)
    assert (*_amounts(s), (s.get("attributes") or {}).get("pieces")) == (5, "piece", 2.5, "gram", 5), s


@pytest.mark.asyncio
async def test_an_import_unit_switch_with_no_amount_in_the_new_unit_is_refused_whole(client, session, auth):
    # Switching a piece item to carat with only a piece count gives no carat amount: the row is
    # refused and the item is left as it was, never switched to an empty lot.
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"WU-{uuid.uuid4().hex[:6]}", "name": "Stones", "sell_by": "piece", "quantity": 3,
        "attributes": {"pieces": 3}, "status": "available"})
    item = r.json()["id"]
    before = await _state(session, auth, item)
    from celerp_inventory.services import ImportRejected
    with pytest.raises(ImportRejected) as refused:
        await _upsert(session, auth, {"sku": before["sku"], "name": "Stones", "sell_by": "carat", "pieces": "3"})
    assert [e["code"] for e in refused.value.errors] == ["switch_needs_weight"], refused.value.errors
    session.expire_all()
    s = await _state(session, auth, item)
    assert (*_amounts(s), (s.get("attributes") or {}).get("pieces")) == (*_amounts(before), 3), s


@pytest.mark.asyncio
async def test_a_unit_switch_replayed_or_delivered_twice_leaves_the_item_as_it_was(client, session, auth):
    # A unit correction on the item page (item.updated), then an import row that switches the unit
    # back with a new quantity (item.patched): delivering each again under its idempotency key
    # writes nothing, and a rebuild of the projections from the ledger lands on the same
    # quantity, weight, units and cost as the live writes did.
    from sqlalchemy import func, select

    from celerp.events.engine import emit_event
    from celerp.models.ledger import LedgerEntry
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company

    item = await _gram_item(client, auth)
    await _patch(client, auth, item, sell_by="carat")
    sku = (await _state(session, auth, item))["sku"]
    await _upsert(session, auth, {"sku": sku, "name": "Gold", "sell_by": "gram", "quantity": "150"})
    live = await _state(session, auth, item)
    assert (*_amounts(live), live.get("cost_total")) == (150, "gram", 150, "gram", 100.0), live

    of_item = select(LedgerEntry).where(LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == item)
    count = select(func.count()).select_from(of_item.subquery())
    events = await session.scalar(count)
    for event_type in ("item.updated", "item.patched"):
        last = (await session.execute(of_item.where(LedgerEntry.event_type == event_type)
                                      .order_by(LedgerEntry.id.desc()).limit(1))).scalar_one()
        await emit_event(session, company_id=auth["company_id"], entity_id=item, entity_type="item",
                         event_type=last.event_type, data=dict(last.data), actor_id=last.actor_id,
                         location_id=last.location_id, source=last.source, idempotency_key=last.idempotency_key)
    await session.commit()
    session.expire_all()
    assert await session.scalar(count) == events
    assert await _state(session, auth, item) == live

    await lock_company(session, auth["company_id"])
    await ProjectionEngine.rebuild(session, auth["company_id"])
    await session.commit()
    session.expire_all()
    rebuilt = await _state(session, auth, item)
    assert (*_amounts(rebuilt), rebuilt.get("cost_total")) == (*_amounts(live), live.get("cost_total")), rebuilt


@pytest.mark.asyncio
async def test_a_unit_correction_after_an_adjustment_keeps_the_adjusted_number_through_a_rebuild(client, session, auth):
    # A carat lot adjusted to 30.25, then corrected to gram with no amount: the number stays
    # (no carat to gram conversion), the weight follows it in the new unit, and a rebuild of the
    # projections from the ledger lands on the same state.
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company

    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"WU-{uuid.uuid4().hex[:6]}", "name": "Parcel", "quantity": 10, "sell_by": "carat",
        "status": "available", "cost_total": 100.0})
    assert r.status_code == 200, r.text
    item = r.json()["id"]
    r = await client.post(f"/items/{item}/adjust", headers=auth["headers"], json={"new_qty": 30.25})
    assert r.status_code == 200, r.text
    cost = (await _state(session, auth, item)).get("cost_total")
    await _patch(client, auth, item, sell_by="gram")
    live = await _state(session, auth, item)
    assert (*_amounts(live), live.get("cost_total")) == (30.25, "gram", 30.25, "gram", cost), live

    await lock_company(session, auth["company_id"])
    await ProjectionEngine.rebuild(session, auth["company_id"])
    await session.commit()
    session.expire_all()
    rebuilt = await _state(session, auth, item)
    assert (*_amounts(rebuilt), rebuilt.get("cost_total")) == (*_amounts(live), live.get("cost_total")), rebuilt


@pytest.mark.asyncio
async def test_a_csv_unit_switch_is_undone_by_switching_back_on_the_item(client, session, auth):
    # A CSV upsert that only changes items records no Import History entry to undo; the switch is
    # undone where it is shown, on the item, and switching back lands the lot exactly as it was.
    lot = await _switch_lot(client, auth, "p2w", True)

    def measures(s):
        return (s["sell_by"], s["quantity"], s.get("weight"), s.get("weight_unit"),
                (s.get("attributes") or {}).get("pieces"), s.get("cost_total"))

    before = measures(await _state(session, auth, lot))
    res = await _upsert(session, auth, {"sku": (await _state(session, auth, lot))["sku"],
                                        "name": "Rubies", "sell_by": "carat"})
    assert (res.batch_id, res.reversible) == (None, False), res
    assert measures(await _state(session, auth, lot)) == ("carat", 2.5, 2.5, "carat", 10, None)
    await _patch(client, auth, lot, sell_by="piece")
    assert measures(await _state(session, auth, lot)) == before == ("piece", 10, 2.5, "carat", 10, None)



@pytest.mark.asyncio
@pytest.mark.parametrize("sell_by, quantity, weight, received, expected", [
    ("carat", 2, 2, 3.5, (3.5, "carat", 3.5, "carat")),
    ("piece", 2, 1.5, 3, (3, "piece", None, "gram")),
], ids=["sold_by_weight_takes_the_sell_unit", "sold_by_pieces_keeps_the_stored_unit"])
async def test_a_receipt_reads_the_reference_weight_unit_as_stored_not_sent(
        client, session, auth, sell_by, quantity, weight, received, expected):
    # The weight unit a receipt copies from its reference item is that item's stored value, not
    # one the user sent: sold by weight, the parcel weighs its quantity in the sell unit even
    # when the reference holds a stale gram; sold by pieces, the copied unit is kept.
    from celerp.events.engine import emit_event
    from test_receipt_accounting import _doc, _finalize, _parcels, _receive
    sku, item = f"RS-{uuid.uuid4().hex[:6]}", f"item:{uuid.uuid4()}"
    await emit_event(session, company_id=auth["company_id"], entity_id=item, entity_type="item",
                     event_type="item.created", data={
                         "sku": sku, "name": "Rough", "quantity": quantity, "sell_by": sell_by,
                         "weight": weight, "weight_unit": "gram", "status": "available", "cost_price": 10},
                     actor_id=None, location_id=None, source="api", idempotency_key=f"ref:{item}")
    await session.commit()
    bill = await _doc(client, auth, "bill", [{"sku": sku, "name": "Rough", "quantity": received, "unit_price": 10.0}])
    await _finalize(client, auth, bill)
    r = await _receive(client, auth, bill, {"po_line_index": 0, "quantity_received": received})
    assert r.status_code == 200, r.text
    [parcel] = await _parcels(session, auth, bill)
    assert _amounts(parcel) == expected, parcel


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["edit", "import"])
async def test_a_sent_weight_unit_that_disagrees_with_the_sell_unit_is_refused(client, session, auth, door):
    # A weight unit the user sends for an item sold by carat must be carat, at every door.
    item = await _switch_lot(client, auth, "w2p", False)
    session.expire_all()
    before = await _state(session, auth, item)
    if door == "edit":
        r = await client.patch(f"/items/{item}", headers=auth["headers"], json={
            "fields_changed": {"weight_unit": {"old": "carat", "new": "gram"}}})
        assert r.status_code == 422, r.text
        refused = r.json()["detail"]["message_key"]
    else:
        r = await client.post("/items/import/batch", headers=auth["headers"], json={"records": [{
            "entity_id": item, "event_type": "item.patched", "source": "csv_import", "data": {"weight_unit": "gram"},
            "idempotency_key": f"csv:item:{item}:patch:{uuid.uuid4().hex}"}]})
        assert r.status_code == 200, r.text
        refused = r.json()["errors"][0]["params"]["refusal"]["message_key"]
    assert refused == "inventory.err_weight_is_quantity", r.text
    session.expire_all()
    assert await _state(session, auth, item) == before


def _ui_client(monkeypatch, auth):
    """The UI app with its API calls answered by the API app in process."""
    import httpx
    import celerp.main
    import ui.api_client as api
    from ui.app import app as ui_app

    def make(token=None, *, timeout=10.0, follow_redirects=True, bulk=False, headers=None):
        merged = {**(headers or {}), **({"Authorization": f"Bearer {token}"} if token else {})}
        return httpx.AsyncClient(base_url="http://api", headers=merged, timeout=timeout,
                                 transport=httpx.ASGITransport(app=celerp.main.app), follow_redirects=follow_redirects)

    monkeypatch.setattr(api, "_local_client", make)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_app), base_url="http://localhost",
                             cookies={"celerp_token": auth["headers"]["Authorization"][7:]})


async def _switch_through(door, client, ui, auth, write_upload, item, sku, unit):
    """Switch ``item`` to ``unit`` through one door, sending no amount: the refusal's catalog
    key (the UI shows its English text, CSV names it by code and the sell_by column), or None."""
    import re
    from celerp.services.auth import decode_access_token
    from ui.i18n import t
    key = None
    if door == "edit":
        r = await client.patch(f"/items/{item}", headers=auth["headers"], json={
            "fields_changed": {"sell_by": {"old": None, "new": unit}}})
        assert r.status_code in (200, 422), r.text
        key = r.json()["detail"]["message_key"] if r.status_code == 422 else None
    elif door == "ui":
        r = await ui.patch(f"/api/items/{item}/field/sell_by", data={"value": unit}, headers={"HX-Request": "true"})
        assert r.status_code == 200, r.text[:300]
        shown = re.search(r'class="cell-error">([^<]*)<', r.text)
        key = shown and next(k for k in (_NEEDS_WEIGHT, _NEEDS_PIECES) if t(k, "en", unit=unit) == shown.group(1))
    elif door == "batch":
        r = await client.post("/items/import/batch", headers=auth["headers"], json={"upsert": True, "records": [{
            "entity_id": item, "event_type": "item.patched", "source": "csv_import", "data": {"sell_by": unit},
            "idempotency_key": f"csv:item:{item}:patch:{uuid.uuid4().hex}"}]})
        assert r.status_code == 200, r.text
        errors = r.json()["errors"]
        key = errors[0]["params"]["refusal"]["message_key"] if errors else None
    else:
        if door == "rows":
            r = await client.post("/items/import/rows", headers=auth["headers"], json={
                "rows": [{"sku": sku, "name": "Rubies", "sell_by": unit}], "upsert": True,
                "idempotency_key": uuid.uuid4().hex})
        else:
            user = decode_access_token(auth["headers"]["Authorization"].split()[1])["sub"]
            fid = write_upload(str(auth["company_id"]), user, f"sku,name,sell_by\n{sku},Rubies,{unit}\n")
            p = await client.post("/items/import/preview", headers=auth["headers"], json={"file_id": fid, "upsert": True})
            assert p.status_code == 200, p.text[:300]
            r = await client.post("/items/import/commit", headers=auth["headers"], json={
                "file_id": fid, "upsert": True, "preview_hash": p.json().get("preview_hash")})
        assert r.status_code in (200, 422), r.text[:300]
        if r.status_code == 422:
            error = r.json()["detail"]["errors"][0]
            assert error["field"] == "sell_by", error
            key = f"inventory.err_{error['code']}"
    return key


from test_import_preflight_invariants import write_upload  # noqa: E402,F401  (fixture)


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["edit", "ui", "batch", "rows", "file"])
@pytest.mark.parametrize("stored, unit, expected", [
    # 10 stones weighing 2.5 ct, switched to carat: the weight held in carat is the quantity.
    ({"sell_by": "piece", "weight": 2.5, "weight_unit": "carat"}, "carat", ("carat", 2.5, 2.5, "carat")),
    # 10 stones weighing 2 g, switched to carat: 2 g is never read as 2 ct, nor converted.
    ({"sell_by": "piece", "weight": 2, "weight_unit": "gram"}, "carat", _NEEDS_WEIGHT),
    # 10 stones with no weight: no carat quantity is known.
    ({"sell_by": "piece"}, "carat", _NEEDS_WEIGHT),
    # 5 g sold by the gram, corrected to carat: the unit changes, the number does not.
    ({"sell_by": "gram", "quantity": 5, "weight": 5, "weight_unit": "gram"}, "carat", ("carat", 5, 5, "carat")),
], ids=["reused", "other_unit_refused", "none_refused", "weight_to_weight"])
async def test_a_switch_to_a_weight_unit_reuses_only_a_weight_held_in_that_unit(
        client, session, auth, monkeypatch, write_upload, door, stored, unit, expected):
    # Every door that can switch a sell unit lands the same outcome: a stored weight is the new
    # quantity only when it is held in the unit switched to; else the switch is refused naming
    # the weight to give, and the item is left as it was.
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"WU-{uuid.uuid4().hex[:6]}", "name": "Rubies", "status": "available", "quantity": 10,
        "attributes": {"pieces": 10}, **stored})
    assert r.status_code == 200, r.text
    item = r.json()["id"]
    session.expire_all()
    before = await _state(session, auth, item)
    async with _ui_client(monkeypatch, auth) as ui:
        refused = await _switch_through(door, client, ui, auth, write_upload, item, before["sku"], unit)
    session.expire_all()
    s = await _state(session, auth, item)
    if isinstance(expected, str):
        assert refused == expected, (door, refused)
        assert s == before, s
    else:
        assert refused is None, (door, refused)
        assert (s["sell_by"], s["quantity"], s.get("weight"), s.get("weight_unit")) == expected, s


@pytest.mark.asyncio
@pytest.mark.parametrize("stored, unit, lands", [
    ({"sell_by": "piece", "weight": 2, "weight_unit": "gram"}, "carat", False),   # inventory.err_switch_needs_weight
    ({"sell_by": "piece"}, "carat", True),                                         # inventory.err_switch_needs_weight
    ({"sell_by": "carat", "quantity": 2.5}, "piece", True),                        # inventory.err_switch_needs_pieces
], ids=["weight_in_other_unit", "no_weight", "no_pieces"])
async def test_a_switch_refused_in_the_qty_cell_asks_for_the_quantity_it_names(
        client, session, auth, monkeypatch, stored, unit, lands):
    # The refusal tells the person to give the quantity in the new unit with the change, so the
    # cell that shows it is the quantity box carrying that unit, and what they give there lands.
    # A weight the lot records in another weight unit is never replaced by that quantity
    # (units.net_weight_refusal): the quantity cell then names the weight unit and nothing moves.
    import html as html_
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"WU-{uuid.uuid4().hex[:6]}", "name": "Rubies", "status": "available", "quantity": 10, **stored})
    assert r.status_code == 200, r.text
    item = r.json()["id"]
    async with _ui_client(monkeypatch, auth) as ui:
        r = await ui.patch(f"/api/items/{item}/field/sell_by", data={"value": unit}, headers={"HX-Request": "true"})
        shown = html_.unescape(r.text)
        assert f'hx-patch="/api/items/{item}/field/quantity"' in shown and f'"sell_by": "{unit}"' in shown, shown[:600]
        assert "cell-error" in shown
        session.expire_all()
        before = await _state(session, auth, item)
        r = await ui.patch(f"/api/items/{item}/field/quantity", data={"value": "3", "sell_by": unit},
                           headers={"HX-Request": "true"})
        assert r.status_code == 200 and ("cell-error" not in r.text) == lands, r.text[:300]
    session.expire_all()
    s = await _state(session, auth, item)
    if lands:
        assert (s["sell_by"], s["quantity"]) == (unit, 3), s
    else:
        assert "Net Weight Unit" in html_.unescape(r.text) and s == before, s
