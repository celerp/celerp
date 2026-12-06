# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Regression tests for https://github.com/celerp/celerp/issues/439.

An item sold by a weight unit shows its quantity as its net weight in that unit, so the
weight fields it stores follow: weight = quantity, weight_unit = sell_by. Changing the sell
unit, changing the quantity, a transform and item creation store exactly that; merge reads
each item's net weight as the item page shows it, so an item an earlier release left with a
stale unit still merges; and a one-time startup pass repairs those items.
"""

from __future__ import annotations

from sqlalchemy import func, select, text

from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from test_helpers import merge_items


async def _create(client, auth, sku: str, qty: float, sell_by: str, status: str = "available") -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": sku, "name": sku, "quantity": qty, "sell_by": sell_by, "category": "colored_stone",
        "status": status})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _make_available(client, auth, item_id: str) -> None:
    r = await client.post("/items/bulk/make-available", headers=auth["headers"], json={"entity_ids": [item_id]})
    assert r.status_code == 200, r.text


async def _patch(client, auth, item_id: str, **changes) -> None:
    r = await client.patch(f"/items/{item_id}", headers=auth["headers"],
                           json={"fields_changed": {k: {"new": v} for k, v in changes.items()}})
    assert r.status_code == 200, r.text


async def _state(session, auth, item_id: str) -> dict:
    session.expire_all()
    return (await session.get(Projection, (auth["company_id"], item_id))).state


async def _weight(session, auth, item_id: str) -> tuple:
    state = await _state(session, auth, item_id)
    return state.get("weight"), state.get("weight_unit")


async def _merge(client, auth, ids: list[str]):
    return await merge_items(client, headers=auth["headers"],
                             json={"source_entity_ids": ids, "target_sku_from": ids[0]})


async def test_changing_the_sell_unit_then_the_quantity_stores_the_new_unit(client, auth, session):
    """Case 1 of the issue: a gram item changed to carat. The 200 gram are never relabelled
    200 carat: the change alone is refused, naming the item and asking for the carat quantity,
    and the change made with it stores the carat weight."""
    item = await _create(client, auth, "STONE-A", 200, "gram", status="draft")
    assert await _weight(session, auth, item) == (200, "gram")
    r = await client.patch(f"/items/{item}", headers=auth["headers"],
                           json={"fields_changed": {"sell_by": {"new": "carat"}}})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["message_key"] == "inventory.err_sell_unit_needs_quantity"
    assert "STONE-A" in detail["message"] and "carat" in detail["message"]
    assert await _weight(session, auth, item) == (200, "gram")
    await _patch(client, auth, item, sell_by="carat", quantity=1000)
    assert await _weight(session, auth, item) == (1000, "carat")
    await _make_available(client, auth, item)

    other = await _create(client, auth, "STONE-B", 50, "carat")
    r = await _merge(client, auth, [item, other])
    assert r.status_code == 200, r.text
    merged = await _state(session, auth, r.json()["id"])
    assert (merged["quantity"], merged["weight"], merged["weight_unit"]) == (1050, 1050, "carat")


async def test_a_quantity_given_with_a_new_sell_unit_stands(client, auth, session):
    item = await _create(client, auth, "STONE-C", 200, "gram", status="draft")
    await _patch(client, auth, item, sell_by="carat", quantity=1000)
    state = await _state(session, auth, item)
    assert (state["quantity"], state["weight"], state["weight_unit"]) == (1000, 1000, "carat")


async def test_creating_a_weight_sold_item_stores_its_sell_unit(client, auth, session):
    """A category default weight unit never outranks the unit the item is sold by, and a
    typed weight in another unit is refused naming the field, never dropped."""
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": "STONE-D", "name": "STONE-D", "quantity": 12, "sell_by": "carat", "category": "colored_stone"})
    assert r.status_code == 200, r.text
    assert await _weight(session, auth, r.json()["id"]) == (12, "carat")
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": "STONE-E", "name": "STONE-E", "quantity": 12, "sell_by": "carat",
        "weight": 2.4, "weight_unit": "gram", "category": "colored_stone"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["params"]["field"] == "Net Weight Unit"


async def test_transform_to_a_carat_child_stores_carats(client, auth, session):
    """Case 2 of the issue: the web form sends no child weight unit."""
    parent = await _create(client, auth, "ROUGH", 200, "gram")
    r = await client.post(f"/items/{parent}/transform", headers=auth["headers"], json={
        "child_sku": "CUT", "child_category": "colored_stone", "child_sell_by": "carat",
        "child_quantity": 1000, "child_weight": 200})
    assert r.status_code == 200, r.text
    child = r.json()["child_id"]
    assert await _weight(session, auth, child) == (1000, "carat")

    other = await _create(client, auth, "CUT-2", 5, "carat")
    r = await _merge(client, auth, [child, other])
    assert r.status_code == 200, r.text


async def _as_an_earlier_release_left_it(session, auth, item_id: str) -> None:
    """A carat item an earlier release stored with a weight its quantity moved away from (a
    stale number in the sell unit): the repair stores the quantity."""
    session.expire_all()
    row = await session.get(Projection, (auth["company_id"], item_id))
    row.state = {**row.state, "weight": 200, "weight_unit": "carat"}
    await session.commit()


async def test_merge_reads_the_net_weight_each_item_shows(client, auth, session):
    stale = await _create(client, auth, "OLD", 1000, "carat")
    await _as_an_earlier_release_left_it(session, auth, stale)
    fresh = await _create(client, auth, "NEW", 50, "carat")
    r = await _merge(client, auth, [stale, fresh])
    assert r.status_code == 200, r.text
    merged = await _state(session, auth, r.json()["id"])
    assert (merged["weight"], merged["weight_unit"]) == (1050, "carat")


async def _reset_marker(session) -> None:
    from celerp.migrations._data_reconcile import get_meta
    from celerp_inventory.weight_unit_repair import WEIGHT_UNIT_REPAIR_KEY

    conn = await session.connection()
    await conn.run_sync(lambda c: get_meta(c, WEIGHT_UNIT_REPAIR_KEY))  # creates the table on a fresh database
    await session.execute(text("DELETE FROM instance_meta WHERE key = :k"), {"k": WEIGHT_UNIT_REPAIR_KEY})
    await session.commit()


async def _start(session) -> None:
    from celerp_inventory.weight_unit_repair import weight_unit_repair_hook

    await weight_unit_repair_hook(session=session)
    await session.commit()


async def _repairs(session, auth) -> int:
    return (await session.execute(select(func.count()).select_from(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.source == "system",
        LedgerEntry.event_type == "item.updated"))).scalar_one()


async def test_startup_repairs_a_stale_unit_once_and_is_idempotent(client, auth, session):
    from celerp.migrations._data_reconcile import get_meta
    from celerp_inventory.weight_unit_repair import WEIGHT_UNIT_REPAIR_KEY

    stale = await _create(client, auth, "OLD", 1000, "carat")
    await _as_an_earlier_release_left_it(session, auth, stale)
    pieces = await _create(client, auth, "BEADS", 7, "piece")
    before = await _state(session, auth, pieces)

    await _reset_marker(session)
    await _start(session)
    assert await _weight(session, auth, stale) == (1000, "carat")
    assert await _state(session, auth, pieces) == before
    assert await _repairs(session, auth) == 1
    conn = await session.connection()
    assert await conn.run_sync(lambda c: get_meta(c, WEIGHT_UNIT_REPAIR_KEY)) == "done"

    await _reset_marker(session)
    await _start(session)
    assert await _repairs(session, auth) == 1


async def _notices(session, auth) -> list:
    from celerp.models.notification import Notification

    return (await session.execute(select(Notification).where(
        Notification.company_id == auth["company_id"], Notification.i18n.isnot(None)))).scalars().all()


async def test_startup_repair_tells_the_company_once(client, auth, session):
    """An automatic correction is told to the company, once, naming how many items it
    corrected and where to see them (the inventory list, each item's history)."""
    stale = await _create(client, auth, "OLD-N", 1000, "carat")
    await _as_an_earlier_release_left_it(session, auth, stale)
    await _reset_marker(session)
    await _start(session)
    told = [n for n in await _notices(session, auth) if n.i18n["title"] == "notice.weight_unit_repair.title"]
    assert len(told) == 1
    assert told[0].action_url == "/inventory"
    assert [p["message_key"] for p in told[0].i18n["params"]["parts"]] == ["notice.weight_unit_repair.corrected_one"]
    assert told[0].i18n["params"]["parts"][0]["params"]["count"] == 1

    await _reset_marker(session)
    await _start(session)
    assert len([n for n in await _notices(session, auth) if n.i18n["title"] == "notice.weight_unit_repair.title"]) == 1


async def test_a_weight_stored_in_another_weight_unit_is_named_never_relabelled(client, auth, session):
    """An item sold by one weight unit that stores its weight in another cannot be read in its
    sell unit (units carry no conversion): v2.10.0's sell-unit change left a 2 gram stone as
    {quantity 2, sell_by carat, weight 2, weight_unit gram} (2 gram is 10 carat, not 2), and a
    transform left 1000 carat storing 200 gram. Neither is written; each is named with the
    weight it stores for a person to check, once, and neither holds the marker, since no start
    can correct it. A stale number in the sell unit beside them is still corrected."""
    v2_10 = await _create(client, auth, "SYNCED", 2, "carat")
    transformed = await _create(client, auth, "CUT-OLD", 1000, "carat")
    stale = await _create(client, auth, "SOLD-DOWN", 1000, "carat")
    for item, weight in ((v2_10, 2), (transformed, 200)):
        session.expire_all()
        row = await session.get(Projection, (auth["company_id"], item))
        row.state = {**row.state, "weight": weight, "weight_unit": "gram"}
        await session.commit()
    await _as_an_earlier_release_left_it(session, auth, stale)
    kept = {item: await _state(session, auth, item) for item in (v2_10, transformed)}

    await _reset_marker(session)
    await _start(session)
    for item, state in kept.items():
        assert await _state(session, auth, item) == state
    assert await _weight(session, auth, stale) == (1000, "carat")
    assert await _repairs(session, auth) == 1
    assert await _marker(session) == "done"
    told = await _repair_notices(session, auth)
    assert len(told) == 1
    parts = {p["message_key"]: p["params"] for p in told[0].i18n["params"]["parts"]}
    assert parts["notice.weight_unit_repair.corrected_one"]["count"] == 1
    check = parts["notice.weight_unit_repair.check_many"]
    assert check["count"] == 2
    assert sorted(check["items"].split(", ")) == ["CUT-OLD (200 gram)", "SYNCED (2 gram)"]
    assert "Celerp cannot tell which figure is right" in told[0].body

    await _reset_marker(session)
    await _start(session)
    assert await _repairs(session, auth) == 1
    assert len(await _repair_notices(session, auth)) == 2  # the re-run names the items to check alone, once
    await _start(session)
    assert len(await _repair_notices(session, auth)) == 2



async def test_a_weight_kept_in_another_weight_unit_exports_as_stored(client, auth, session):
    """The CSV export writes the weight the list shows: 2 gram kept on an item sold by the carat
    exports as 2 gram, never as 2 carat a re-import would write over the recorded weight."""
    import csv
    import io

    item = await _create(client, auth, "SYNCED-CSV", 2, "carat")
    session.expire_all()
    row = await session.get(Projection, (auth["company_id"], item))
    row.state = {**row.state, "weight": 2, "weight_unit": "gram"}
    await session.commit()
    r = await client.get("/items/export/csv", headers=auth["headers"],
                         params={"cols": "sku,sell_by,quantity,weight,weight_unit", "q": "SYNCED-CSV"})
    assert r.status_code == 200, r.text
    [exported] = list(csv.DictReader(io.StringIO(r.text)))
    assert (exported["sell_by"], float(exported["weight"]), exported["weight_unit"]) == ("carat", 2.0, "gram")

async def _marker(session):
    from celerp.migrations._data_reconcile import get_meta
    from celerp_inventory.weight_unit_repair import WEIGHT_UNIT_REPAIR_KEY

    session.expire_all()
    conn = await session.connection()
    return await conn.run_sync(lambda c: get_meta(c, WEIGHT_UNIT_REPAIR_KEY))


async def _repair_notices(session, auth) -> list:
    return [n for n in await _notices(session, auth) if n.i18n["title"] == "notice.weight_unit_repair.title"]


async def _ok(client, auth, path: str, body: dict | None = None) -> dict:
    r = await client.post(path, headers=auth["headers"], json=body or {})
    assert r.status_code == 200, r.text
    return r.json()


async def _out_on_memo(client, auth, item_id: str, qty: float) -> str:
    memo = (await _ok(client, auth, "/docs", {"doc_type": "memo", "line_items": [
        {"entity_id": item_id, "name": "Lot", "quantity": qty, "unit_price": 10.0, "sell_by": "carat"}]}))["id"]
    await _ok(client, auth, f"/docs/{memo}/finalize")
    await _ok(client, auth, f"/docs/{memo}/fulfill-lines", {"line_entity_ids": [item_id]})
    return memo


async def test_a_lot_held_on_a_memo_is_named_retried_and_repaired_once_it_is_back(client, auth, session):
    """A lot out on a memo refuses a change to its measures: the repair names it, the marker
    stays unset, a repeated start retries it without telling the company again, and once the
    memo takes it back the next start repairs it and, with nothing left, sets the marker."""
    held = await _create(client, auth, "HELD", 1000, "carat")
    fine = await _create(client, auth, "FINE", 40, "carat")
    memo = await _out_on_memo(client, auth, held, 1000)
    for item in (held, fine):
        await _as_an_earlier_release_left_it(session, auth, item)

    await _reset_marker(session)
    await _start(session)
    assert await _weight(session, auth, fine) == (40, "carat")
    assert await _weight(session, auth, held) == (200, "carat")
    assert await _marker(session) is None
    told = await _repair_notices(session, auth)
    assert len(told) == 1
    parts = {p["message_key"]: p["params"] for p in told[0].i18n["params"]["parts"]}
    assert parts["notice.weight_unit_repair.skipped_one"]["items"] == "HELD"
    assert parts["notice.weight_unit_repair.corrected_one"]["count"] == 1

    await _start(session)
    assert await _marker(session) is None
    assert len(await _repair_notices(session, auth)) == 2  # the retry names the held lot alone, once
    await _start(session)
    assert len(await _repair_notices(session, auth)) == 2

    r = await client.post(f"/docs/{memo}/revert-lines", headers=auth["headers"], json={"line_entity_ids": [held]})
    assert r.status_code == 200, r.text
    assert (await _state(session, auth, held))["status"] == "available"
    await _start(session)
    assert await _weight(session, auth, held) == (1000, "carat")
    assert await _marker(session) == "done"


async def test_a_transient_failure_is_retried_and_never_named(client, auth, session, monkeypatch):
    """A failure that is not a refusal (the database dropped the write) names nothing to the
    company and keeps the marker unset; the next start repairs the item."""
    from celerp_inventory import weight_unit_repair

    flaky = await _create(client, auth, "FLAKY", 1000, "carat")
    fine = await _create(client, auth, "STEADY", 40, "carat")
    for item in (flaky, fine):
        await _as_an_earlier_release_left_it(session, auth, item)
    real = weight_unit_repair.emit_event

    async def drop_flaky(session_, **kw):
        if kw["entity_id"] == flaky:
            raise ConnectionResetError("connection reset")
        return await real(session_, **kw)

    monkeypatch.setattr(weight_unit_repair, "emit_event", drop_flaky)
    await _reset_marker(session)
    await _start(session)
    assert await _weight(session, auth, fine) == (40, "carat")
    assert await _marker(session) is None
    told = await _repair_notices(session, auth)
    assert [p["message_key"] for p in told[0].i18n["params"]["parts"]] == ["notice.weight_unit_repair.corrected_one"]

    monkeypatch.setattr(weight_unit_repair, "emit_event", real)
    await _start(session)
    assert await _weight(session, auth, flaky) == (1000, "carat")
    assert await _marker(session) == "done"


async def test_a_restored_company_is_kept_as_recorded(client, auth, session):
    """A restore keeps the backup's history and weights as recorded: the restore hooks write
    no repair and tell nothing, so a stale weight stays as the backup holds it."""
    from celerp.modules.slots import fire_lifecycle

    await _reset_marker(session)
    await _start(session)
    assert await _marker(session) == "done"
    stale = await _create(client, auth, "BACKED-UP", 1000, "carat")
    await _as_an_earlier_release_left_it(session, auth, stale)
    session.expire_all()
    before = await _weight(session, auth, stale)

    assert not await fire_lifecycle("on_company_restored", session=session, company_id=auth["company_id"])
    await session.commit()
    session.expire_all()
    assert await _repairs(session, auth) == 0
    assert await _weight(session, auth, stale) == before != (1000, "carat")
    assert await _repair_notices(session, auth) == []


async def test_a_kept_stale_weight_reads_as_the_quantity(client, auth, session):
    """A weight-sold lot still holding the stale weight an earlier release left (kept as recorded by
    a restore) reads as its quantity in its sell unit wherever the item is read: the item, the item
    list and the return-lot row of a bill (units.item_net_weight)."""
    from celerp_docs.routes import _return_lot
    from celerp.services.units import build_unit_map, read_company_units

    stale = await _create(client, auth, "KEPT-STALE", 1000, "carat")
    await _as_an_earlier_release_left_it(session, auth, stale)
    session.expire_all()
    assert await _weight(session, auth, stale) != (1000, "carat")
    item = (await client.get(f"/items/{stale}", headers=auth["headers"])).json()
    assert (item["weight"], item["weight_unit"]) == (1000, "carat")
    listed = (await client.get("/items", headers=auth["headers"], params={"q": "KEPT-STALE"})).json()["items"]
    assert [(i["weight"], i["weight_unit"]) for i in listed if i["id"] == stale] == [(1000, "carat")]
    state = (await session.get(Projection, {"company_id": auth["company_id"], "entity_id": stale})).state
    unit_map = build_unit_map(await read_company_units(session, auth["company_id"]))
    lot = _return_lot(stale, 5.0, state, {}, unit_map)
    assert (lot["weight"], lot["weight_unit"]) == (1000, "carat")


async def test_split_refuses_a_child_weight_that_contradicts_its_quantity(client, auth, session):
    """A weight-sold child stores its quantity as its weight: a different typed weight is
    refused naming the field, never dropped; an agreeing one splits."""
    parent = await _create(client, auth, "PARCEL", 10, "carat")
    r = await client.post(f"/items/{parent}/split", headers=auth["headers"],
                          json={"children": [{"quantity": 4, "weight": 9}]})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "inventory.err_weight_is_quantity"
    assert r.json()["detail"]["params"]["field"] == "Net Weight"
    assert (await _state(session, auth, parent))["quantity"] == 10
    r = await client.post(f"/items/{parent}/split", headers=auth["headers"],
                          json={"children": [{"quantity": 4, "weight": 4}]})
    assert r.status_code == 200, r.text


async def test_transform_refuses_a_child_weight_unit_that_contradicts_its_sell_unit(client, auth, session):
    """A unit typed for a weight-sold child must be its sell unit, and a weight stated in
    that unit must be its quantity; with no unit the child weight measures the yield in the
    mother's unit (the web form) and stands."""
    parent = await _create(client, auth, "ROUGH-2", 20, "carat")
    body = {"child_sku": "CUT-3", "child_category": "colored_stone", "child_sell_by": "carat",
            "child_quantity": 8}
    for extra, field in (({"child_weight": 3, "child_weight_unit": "gram"}, "Net Weight Unit"),
                         ({"child_weight": 3, "child_weight_unit": "carat"}, "Net Weight")):
        r = await client.post(f"/items/{parent}/transform", headers=auth["headers"], json={**body, **extra})
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["params"]["field"] == field
    assert (await _state(session, auth, parent))["status"] == "available"


async def test_a_repair_that_finds_nothing_left_to_correct_sends_no_notice(client, auth, session, monkeypatch):
    """An item another writer corrected between the scan and the re-read is not counted, and
    a company with nothing corrected and nothing skipped gets no notice (never an empty one)."""
    from celerp.services import migrations
    from celerp_inventory import weight_unit_repair

    item = await _create(client, auth, "RACED", 1000, "carat")
    await _as_an_earlier_release_left_it(session, auth, item)
    real_stale, real_staged = weight_unit_repair._stale_fields, migrations.is_company_migration_staged
    scanned = {"done": False}

    async def staged_then_corrected(session_, company_id):
        scanned["done"] = True  # runs after the scan: from here the re-read finds it clean
        return await real_staged(session_, company_id)

    monkeypatch.setattr(migrations, "is_company_migration_staged", staged_then_corrected)
    monkeypatch.setattr(weight_unit_repair, "_stale_fields",
                        lambda state, unit_map: {} if scanned["done"] else real_stale(state, unit_map))
    await _reset_marker(session)
    await _start(session)
    assert scanned["done"]
    assert await _repairs(session, auth) == 0
    assert not [n for n in await _notices(session, auth) if n.i18n["title"] == "notice.weight_unit_repair.title"]


async def test_a_weight_recorded_on_a_custom_unit_survives_every_change_and_a_replay(client, auth, session):
    """A company whose own unit "ct" counts pieces, holding an item sold by "ct" that records a
    weight of 2.5 "ct" (as an older release could store a carat weight): the item is not sold by a
    weight unit (the company's unit types say so), so a change of quantity and a rebuild of the
    item from its history both keep the weight it records, never its count."""
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company

    units = (await client.get("/companies/me/units", headers=auth["headers"])).json()
    units.append({"name": "ct", "label": "Count", "decimals": 0, "unit_type": "pieces"})
    r = await client.put("/companies/me/units", headers=auth["headers"], json={"units": units})
    assert r.status_code == 200, r.text
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": "COUNTED", "name": "COUNTED", "quantity": 4, "sell_by": "ct", "weight": 2.5, "weight_unit": "ct",
        "status": "available"})
    assert r.status_code == 200, r.text
    item = r.json()["id"]
    r = await client.post(f"/items/{item}/adjust", headers=auth["headers"], json={"new_qty": 3})
    assert r.status_code == 200, r.text
    await _patch(client, auth, item, notes="recounted")
    state = await _state(session, auth, item)
    assert (state["quantity"], state["weight"], state["weight_unit"]) == (3, 2.5, "ct")
    await lock_company(session, auth["company_id"])
    await ProjectionEngine.rebuild(session, auth["company_id"])
    await session.commit()
    state = await _state(session, auth, item)
    assert (state["quantity"], state["weight"], state["weight_unit"]) == (3, 2.5, "ct")
