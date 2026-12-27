# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A record's History and the activity feed show field, old and new value by readable names."""

from __future__ import annotations

import re

import pytest
from fasthtml.common import to_xml

from celerp.projections.engine import ProjectionEngine
from ui.components.activity import activity_table, history_rows


async def _setup(client):
    token = (await client.post("/auth/register", json={
        "company_name": "Acme", "email": "admin@acme.example", "name": "Admin", "password": "pwvalid1"})).json()["access_token"]
    h = {"Authorization": f"Bearer {token}"}
    vault, shop = [(await client.post("/companies/me/locations", json={"name": n, "type": "warehouse"}, headers=h)).json()["id"]
                   for n in ("Vault", "Showroom")]
    item = (await client.post("/items", json={"status": "available", "sku": "HR-1", "name": "Rice", "quantity": 5.0,
                                              "sell_by": "piece", "location_id": vault}, headers=h)).json()["id"]
    return h, vault, shop, item


async def _history(client, h, entity_id, **params):
    r = await client.get("/ledger", params={"entity_id": entity_id, "resolve": True, "history": True, **params}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()["items"]


def _change(rows, field):
    return [(r["old"], r["new"]) for r in rows if r["field"] == field]


@pytest.mark.asyncio
async def test_status_and_location_changes_show_field_old_and_new(client):
    h, _vault, shop, item = await _setup(client)
    assert (await client.post(f"/items/{item}/transfer", json={"to_location_id": shop}, headers=h)).status_code == 200
    r = await client.post(f"/items/{item}/status", json={"new_status": "archived"}, headers=h)
    assert r.status_code == 200, r.text
    rows = history_rows(await _history(client, h, item))
    assert ("Vault", "Showroom") in _change(rows, "Location")
    assert ("Available", "Archived") in _change(rows, "Status")
    assert not any("Rice" in to_xml(r["content"]) for r in rows)  # the page is the item's own

    facets = (await client.get("/ledger/facets", params={"entity_id": item}, headers=h)).json()
    assert {"status", "location_id"} <= set(facets["fields"])
    assert {e["event_type"] for e in await _history(client, h, item, field="status")} == {"item.status.set"}


@pytest.mark.asyncio
async def test_a_counted_quantity_shows_old_and_new_and_is_found_by_field(client):
    h, vault, _shop, item = await _setup(client)
    lst = (await client.post("/lists", json={"list_type": "audit", "location_id": vault, "line_items": [
        {"item_id": item, "name": "Rice", "sku": "HR-1", "quantity": 5, "counted_qty": 3}]}, headers=h)).json()["id"]
    for step in ("finalize", "adjust"):
        r = await client.post(f"/lists/{lst}/{step}", json={}, headers=h)
        assert r.status_code == 200, r.text
    assert (await client.post(f"/items/{item}/adjust", json={"new_qty": 2}, headers=h)).status_code == 200
    rows = history_rows(await _history(client, h, item))
    # An adjustment that did not record the quantity it replaced says so instead of guessing it.
    assert sorted(_change(rows, "Quantity")) == [("--", "2"), ("5", "3")]
    assert "quantity" in (await client.get("/ledger/facets", params={"entity_id": item}, headers=h)).json()["fields"]
    assert {e["event_type"] for e in await _history(client, h, item, field="quantity")} == {"item.quantity.adjusted"}


@pytest.mark.asyncio
async def test_a_price_change_is_found_by_its_price(client):
    h, _vault, _shop, item = await _setup(client)
    for price_type, new_price in (("retail_price", 30), ("wholesale_price", 20), ("cost_price", 10)):
        r = await client.post(f"/items/{item}/price", json={"price_type": price_type, "new_price": new_price}, headers=h)
        assert r.status_code == 200, r.text
    fields = (await client.get("/ledger/facets", params={"entity_id": item}, headers=h)).json()["fields"]
    assert {"retail_price", "wholesale_price", "cost_price"} <= set(fields)
    found = await _history(client, h, item, field="retail_price")
    assert [e["data"]["price_type"] for e in found] == ["retail_price"]


@pytest.mark.asyncio
async def test_a_received_transfer_names_its_locations_everywhere(client):
    h, _vault, shop, item = await _setup(client)
    lst = (await client.post("/lists", json={"list_type": "transfer", "to_location_id": shop, "line_items": [
        {"item_id": item, "name": "Rice", "sku": "HR-1", "quantity": 5}]}, headers=h)).json()["id"]
    for step, body in (("finalize", None), ("move", {})):
        r = await client.post(f"/lists/{lst}/{step}", json=body, headers=h)
        assert r.status_code == 200, r.text
    assert ("Vault", "Showroom") in _change(history_rows(await _history(client, h, item)), "Location")
    feed = (await client.get("/dashboard/activity", params={"limit": 50}, headers=h)).json()["activities"]
    texts = [to_xml(activity_table(feed))] + [
        f"{r['field']} {r['old']} {r['new']}" for r in history_rows(await _history(client, h, lst))]
    for text in texts:
        assert not re.search(r">[^<]*[0-9a-f]{8}-[0-9a-f]{4}-", text if "<" in text else f">{text}")
        assert not re.search(r"\dT\d\d:\d\d", text)
        assert "Moved" not in text or "Id" not in text


@pytest.mark.asyncio
async def test_created_stays_the_first_events_day_after_a_rebuild(client, session):
    from sqlalchemy import select, update
    from celerp.models.ledger import LedgerEntry
    from celerp.models.projections import Projection
    from celerp.services.company_lock import lock_company
    from datetime import datetime, timezone

    _h, _vault, _shop, item = await _setup(client)
    added = datetime(2026, 1, 13, 9, tzinfo=timezone.utc)
    company = await session.scalar(select(Projection.company_id).where(Projection.entity_id == item))
    await session.execute(update(LedgerEntry).where(LedgerEntry.entity_id == item).values(ts=added))
    await session.commit()
    await lock_company(session, company)
    await ProjectionEngine.rebuild(session, company_id=company)
    assert await session.scalar(select(Projection.created_at).where(Projection.entity_id == item)) == added
