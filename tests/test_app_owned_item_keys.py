# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The lots a merged lot came from are recorded by the merge itself, and an item's net-weight
record by the event writer alone. Item data entered from outside the app (a create, an edit,
an import, a split, a merge, a document line, a receipt, a field definition) cannot name
either, and an item's state never carries the merge's sources."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select

from celerp.events.engine import ProjectionEngine
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from celerp.services.units import SEALED_NET_WEIGHT
from test_cost_restatement import _item, _merge
from test_receipt_accounting import _doc

pytestmark = pytest.mark.asyncio

KEY = "merged_from"


@pytest.fixture(params=[KEY, SEALED_NET_WEIGHT])
def key(request) -> str:
    """Each app-owned key the item doors refuse: the merge's sources and the event writer's
    net-weight record (field_schema.SYSTEM_ITEM_KEYS)."""
    return request.param


async def _events(session, auth) -> int:
    return (await session.execute(select(func.count()).select_from(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"]))).scalar_one()


def _refused(r, key: str) -> None:
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "item.app_owned_fields", r.text
    assert key in r.json()["detail"]["message"], r.text


def _given(key: str, where: str, value) -> dict:
    return {key: value} if where == "top" else {"attributes": {key: value}}


@pytest.mark.parametrize("where", ["top", "attributes"])
async def test_a_create_naming_an_app_owned_key_is_refused(client, auth, session, where, key):
    source = await _item(client, auth, 10.0)
    before = await _events(session, auth)
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"AO-C-{where}", "name": "Lot", "quantity": 1, "sell_by": "piece", "status": "available",
        **_given(key, where, [source])})
    _refused(r, key)
    assert await _events(session, auth) == before


@pytest.mark.parametrize("where", ["top", "attributes"])
async def test_an_edit_naming_an_app_owned_key_is_refused(client, auth, session, where, key):
    item = await _item(client, auth, 10.0)
    before = await _events(session, auth)
    edit = {key: {"new": [item]}} if where == "top" else {"attributes": {"new": {key: [item]}}}
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": edit})
    _refused(r, key)
    assert await _events(session, auth) == before
    session.expire_all()
    state = (await session.get(Projection, (auth["company_id"], item))).state
    assert key not in state and key not in (state.get("attributes") or {})


@pytest.mark.parametrize("where", ["top", "attributes"])
async def test_an_import_record_naming_an_app_owned_key_is_rejected(client, auth, session, where, key):
    eid = f"item:ao-{where}-{uuid.uuid4().hex[:6]}"
    r = await client.post("/items/import/batch", headers=auth["headers"], json={"records": [{
        "entity_id": eid, "event_type": "item.snapshot", "source": "cif", "idempotency_key": f"ao:{eid}",
        "data": {"sku": eid[-6:], "name": "Lot", "quantity": 1, "sell_by": "piece", "status": "available",
                 **_given(key, where, ["item:x"])}}]})
    assert r.status_code == 200, r.text
    assert r.json()["created"] == 0 and "item.app_owned_fields" in r.text, r.text
    assert await session.get(Projection, (auth["company_id"], eid)) is None
    assert (await session.execute(select(func.count()).select_from(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == eid))).scalar_one() == 0


async def test_a_split_child_naming_an_app_owned_key_is_refused(client, auth, session, key):
    parent = await _item(client, auth, 300.0, qty=3)
    before = await _events(session, auth)
    _refused(await client.post(f"/items/{parent}/split", headers=auth["headers"],
                               json={"children": [{"quantity": 1, "attributes": {key: [parent]}}]}), key)
    assert await _events(session, auth) == before


async def test_a_merge_resolving_an_app_owned_key_is_refused(client, auth, session, key):
    a, b = await _item(client, auth, 50.0), await _item(client, auth, 70.0)
    before = await _events(session, auth)
    with pytest.raises(AssertionError, match="item.app_owned_fields"):
        await _merge(client, auth, [a, b], resolved_attributes={key: ["item:x"]})
    assert await _events(session, auth) == before


def _goods_line(goods: str, **extra) -> dict:
    return {"entity_id": goods, "sku": "AO-BILL", "name": "Goods", "quantity": 4, "unit_price": 25.0,
            "line_total": 100.0, "sell_by": "piece", **extra}


async def test_a_document_line_naming_an_app_owned_key_is_refused(client, auth, session, key):
    goods = await _item(client, auth, None, qty=0, sku="AO-BILL")
    before = await _events(session, auth)
    _refused(await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "bill", "contact_id": "supplier:1", "total": 100.0,
        "line_items": [_goods_line(goods, attributes={key: [goods]})]}), key)
    assert await _events(session, auth) == before


async def test_a_receipt_naming_an_app_owned_key_is_refused(client, auth, session, key):
    h = auth["headers"]
    r = await client.post("/companies/me/locations", headers=h, json={"name": "Receiving", "type": "warehouse"})
    assert r.status_code == 200, r.text
    goods = await _item(client, auth, None, qty=0, sku="AO-BILL")
    bill = await _doc(client, auth, "bill", [_goods_line(goods)], total=100.0)
    assert (await client.post(f"/docs/{bill}/finalize", headers=h)).status_code == 200
    before = await _events(session, auth)
    _refused(await client.post(f"/docs/{bill}/receive", headers=h, json={"location_id": r.json()["id"], "received_items": [
        {"item_id": goods, "sku": "AO-BILL", "name": "Goods", "quantity_received": 4, "cost_price": 25,
         "receive_as": "stock", "attributes": {key: [goods]}}]}), key)
    assert await _events(session, auth) == before


@pytest.mark.parametrize("path", ["/companies/me/category-schema/Rings", "/companies/me/item-schema"])
async def test_a_field_keyed_as_an_app_owned_key_is_refused(client, auth, path, key):
    before = (await client.get(path, headers=auth["headers"])).json()
    fields = [f for f in (before if isinstance(before, list) else []) if isinstance(f, dict)]
    _refused(await client.patch(path, headers=auth["headers"], json={"fields": [
        *fields, {"key": key, "label": "Merged from", "type": "text"}]}), key)
    assert (await client.get(path, headers=auth["headers"])).json() == before


async def test_a_merge_records_its_sources_on_its_event_and_not_in_the_lot(client, auth, session):
    sources = [await _item(client, auth, 10.0), await _item(client, auth, 20.0)]
    merged = await _merge(client, auth, sources)
    created = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == merged,
        LedgerEntry.event_type == "item.created"))).scalar_one()
    assert sorted(created.metadata_[KEY]) == sorted(sources)
    session.expire_all()
    state = (await session.get(Projection, (auth["company_id"], merged))).state
    assert KEY not in state and KEY not in (state.get("attributes") or {})


@pytest.mark.parametrize("event_type, data", [
    ("item.created", {"sku": "AO-P", "quantity": 1, "sell_by": "piece", KEY: ["item:x"]}),
    ("item.created", {"sku": "AO-P", "quantity": 1, "sell_by": "piece", "attributes": {KEY: ["item:x"]}}),
    ("item.updated", {"fields_changed": {KEY: {"old": None, "new": ["item:x"]}}}),
    ("item.updated", {"fields_changed": {"attributes": {"old": {}, "new": {KEY: ["item:x"]}}}}),
], ids=["created-top", "created-attributes", "updated-top", "updated-attributes"])
async def test_an_item_event_never_lands_an_app_owned_key_in_state(event_type, data):
    before = {} if event_type == "item.created" else {"sku": "AO-P", "quantity": 1, "sell_by": "piece"}
    state = ProjectionEngine._apply(before, event_type, data)
    assert KEY not in state and KEY not in (state.get("attributes") or {})
