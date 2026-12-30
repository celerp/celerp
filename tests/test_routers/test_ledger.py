# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

from __future__ import annotations

import pytest
from sqlalchemy import select


async def _headers(client) -> dict:
    r = await client.post(
        "/auth/register",
        json={"company_name": "Acme", "email": "admin@acme.example", "name": "Admin", "password": "pwvalid1"},
    )
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.mark.asyncio
async def test_ledger_list_get_and_rebuild(client):
    headers = await _headers(client)

    r = await client.post("/items", json={"sku": "SKU1", "name": "Thing", "quantity": 2, "sell_by": "piece"}, headers=headers)
    assert r.status_code == 200
    entity_id = r.json()["id"]

    r = await client.get("/ledger", headers=headers)
    assert r.status_code == 200
    entries = r.json()["items"]
    assert entries

    entry_id = entries[0]["id"]
    r = await client.get(f"/ledger/{entry_id}", headers=headers)
    assert r.status_code == 200
    assert r.json()["id"]

    r = await client.get(f"/ledger?entity_id={entity_id}", headers=headers)
    assert r.status_code == 200

    r = await client.post("/ledger/rebuild", headers=headers)
    assert r.status_code == 200
    assert r.json()["ok"] is True


@pytest.mark.asyncio
async def test_a_rebuild_keeps_a_record_whose_entries_fall_in_several_batches(client, session, monkeypatch):
    """A record's later entries are replayed onto what its earlier batch left: the rebuilt
    record is the one the person had, with every change they made."""
    from celerp.models.projections import Projection
    monkeypatch.setattr("celerp.projections.engine.REPLAY_BATCH", 2)
    headers = await _headers(client)
    r = await client.post("/items", json={"sku": "SKU1", "name": "Thing", "quantity": 2, "sell_by": "piece"}, headers=headers)
    assert r.status_code == 200, r.text
    entity_id = r.json()["id"]
    for change in ({"name": "Second"}, {"description": "Blue"}, {"name": "Fourth"}):
        r = await client.patch(f"/items/{entity_id}", headers=headers, json={
            "fields_changed": {k: {"old": None, "new": v} for k, v in change.items()}})
        assert r.status_code == 200, r.text

    async def records() -> dict:
        session.expire_all()
        return {row.entity_id: (row.version, row.state) for row in await session.scalars(select(Projection))}

    before = await records()
    assert (before[entity_id][1]["name"], before[entity_id][1]["description"]) == ("Fourth", "Blue")
    r = await client.post("/ledger/rebuild", headers=headers)
    assert r.status_code == 200, r.text
    assert await records() == before


@pytest.mark.asyncio
async def test_ledger_rebuild_requires_company_lifecycle_permission(client, session):
    """A full rebuild deletes and replays every projection on the unbounded
    lifecycle session, so it is gated on the owner-only manage_company_lifecycle
    permission. An operator holds no maintenance permission and is refused; the
    owner succeeds."""
    from test_helpers import register_admin, invite_user

    owner_h = {"Authorization": f"Bearer {await register_admin(client)}"}
    op_tok = await invite_user(client, session, owner_h, "operator@acme.test", "operator")
    op_h = {"Authorization": f"Bearer {op_tok}"}

    r = await client.post("/ledger/rebuild", headers=op_h)
    assert r.status_code == 403, r.text

    r = await client.post("/ledger/rebuild", headers=owner_h)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True


@pytest.mark.asyncio
async def test_ledger_get_missing_404(client):
    headers = await _headers(client)
    r = await client.get("/ledger/9999", headers=headers)
    assert r.status_code == 404
