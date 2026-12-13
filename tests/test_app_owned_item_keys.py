# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The lots a merged lot came from are recorded by the merge itself. Item data entered from
outside the app (a create, an edit, an import) cannot name them, and an item's state never
carries them."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select

from celerp.events.engine import ProjectionEngine
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from test_cost_restatement import _item, _merge

pytestmark = pytest.mark.asyncio

KEY = "merged_from"


async def _events(session, auth) -> int:
    return (await session.execute(select(func.count()).select_from(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"]))).scalar_one()


def _refused(r) -> None:
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "item.app_owned_fields", r.text
    assert KEY in r.json()["detail"]["message"], r.text


def _given(where: str, value) -> dict:
    return {KEY: value} if where == "top" else {"attributes": {KEY: value}}


@pytest.mark.parametrize("where", ["top", "attributes"])
async def test_a_create_naming_an_app_owned_key_is_refused(client, auth, session, where):
    source = await _item(client, auth, 10.0)
    before = await _events(session, auth)
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"AO-C-{where}", "name": "Lot", "quantity": 1, "sell_by": "piece", "status": "available",
        **_given(where, [source])})
    _refused(r)
    assert await _events(session, auth) == before


@pytest.mark.parametrize("where", ["top", "attributes"])
async def test_an_edit_naming_an_app_owned_key_is_refused(client, auth, session, where):
    item = await _item(client, auth, 10.0)
    before = await _events(session, auth)
    edit = {KEY: {"new": [item]}} if where == "top" else {"attributes": {"new": {KEY: [item]}}}
    r = await client.patch(f"/items/{item}", headers=auth["headers"], json={"fields_changed": edit})
    _refused(r)
    assert await _events(session, auth) == before
    session.expire_all()
    state = (await session.get(Projection, (auth["company_id"], item))).state
    assert KEY not in state and KEY not in (state.get("attributes") or {})


@pytest.mark.parametrize("where", ["top", "attributes"])
async def test_an_import_record_naming_an_app_owned_key_is_rejected(client, auth, session, where):
    eid = f"item:ao-{where}-{uuid.uuid4().hex[:6]}"
    r = await client.post("/items/import/batch", headers=auth["headers"], json={"records": [{
        "entity_id": eid, "event_type": "item.snapshot", "source": "cif", "idempotency_key": f"ao:{eid}",
        "data": {"sku": eid[-6:], "name": "Lot", "quantity": 1, "sell_by": "piece", "status": "available",
                 **_given(where, ["item:x"])}}]})
    assert r.status_code == 200, r.text
    assert r.json()["created"] == 0 and "item.app_owned_fields" in r.text, r.text
    assert await session.get(Projection, (auth["company_id"], eid)) is None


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
