# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from celerp.gateway.client import GatewayClient
from celerp.models.company import User
from celerp.modules.api import ai_query
from test_helpers import invite_user, notice_in, register_admin, seed_member, signed_request
from ui.i18n import refusal_text


@pytest.mark.asyncio
async def test_install_owner_can_transfer_and_old_owner_loses_authority(client, session):
    admin_token = await register_admin(client)
    admin_h = {"Authorization": f"Bearer {admin_token}"}
    next_token = await invite_user(
        client, session, admin_h, "next-owner@example.test", "owner")
    users = (await client.get("/companies/me/users", headers=admin_h)).json()["items"]
    target = next(u for u in users if u["email"] == "next-owner@example.test")
    # The id as a value: a request answered with an error rolls back the session the client shares
    # with this test, which expires every object it loaded.
    current_id = (await session.execute(
        select(User.id).where(User.email == "admin@perm.example")
    )).scalar_one()

    r = await client.post(
        f"/companies/me/users/{target['id']}/installation-owner", headers=admin_h)
    assert r.status_code == 200, r.text

    old_retry = await client.post(
        f"/companies/me/users/{current_id}/installation-owner", headers=admin_h)
    assert old_retry.status_code == 403

    new_h = {"Authorization": f"Bearer {next_token}"}
    deactivate_owner = await client.patch(
        f"/companies/me/users/{target['id']}",
        headers=new_h,
        json={"is_active": False},
    )
    assert deactivate_owner.status_code == 400
    assert "installation owner" in refusal_text(deactivate_owner.json()["detail"]).lower()

    transfer_back = await client.post(
        f"/companies/me/users/{current_id}/installation-owner", headers=new_h)
    assert transfer_back.status_code == 200, transfer_back.text

    rows = (await session.execute(
        select(User).where(User.is_install_owner.is_(True))
    )).scalars().all()
    assert len(rows) == 1
    assert rows[0].id == current_id


@pytest.mark.asyncio
async def test_module_ai_api_keeps_explicit_session_contract(session, monkeypatch):
    monkeypatch.setattr("celerp.session_gate.get_session_token", lambda: "session-1")
    ask = AsyncMock(return_value={"status": "completed", "job_id": str(uuid.uuid4()), "answer": "ok",
                                  "model_used": "test", "tools_called": [], "error": None})
    monkeypatch.setattr("celerp.ai.jobs.ask", ask)
    company_id, user_id = await seed_member(session)

    async with signed_request(session, company_id, user_id):
        result = await ai_query(
            query="hello", company_id=str(company_id),
            session_token="session-1", db_session=session)
        assert result["answer"] == "ok"
        ask.assert_awaited_once()

        with pytest.raises(HTTPException) as exc:
            await ai_query(
                query="hello", company_id=str(company_id),
                session_token="wrong", db_session=session)
    assert exc.value.status_code == 401


class _WS:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        import json
        self.sent.append(json.loads(raw))


_DELIVERY = {"company_id": "company-1", "entity_id": "invoice-1", "reference": "pi_1",
             "amount_minor": 1000, "currency": "USD", "delivery_id": "delivery-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded,acked", [
    (AsyncMock(return_value=True), True),
    (AsyncMock(return_value=False), False),
    (AsyncMock(side_effect=RuntimeError("write failed")), False),
], ids=["recorded", "names-no-payment", "recording-fails"])
async def test_invoice_delivery_is_acked_only_once_recorded(monkeypatch, recorded, acked):
    client = GatewayClient("key", "instance", "ws://example.test")
    monkeypatch.setattr("celerp.services.payments.receive_payment", recorded)
    client._ws = _WS()

    await client._handle_invoice_payment(dict(_DELIVERY))

    recorded.assert_awaited_once_with(_DELIVERY)
    assert client._ws.sent == ([{"type": "event.ack", "id": client._ws.sent[0]["id"],
                                 "payload": {"delivery_id": "delivery-1", "delivery_revision": 0}}]
                                if acked else [])


@pytest.mark.asyncio
async def test_invoice_delivery_ack_names_the_revision_it_recorded(monkeypatch):
    """A delivery the relay rewrote carries its revision; the acknowledgement names it, so
    the relay never settles a newer revision with the acknowledgement of an older one."""
    client = GatewayClient("key", "instance", "ws://example.test")
    monkeypatch.setattr("celerp.services.payments.receive_refund", AsyncMock(return_value=True))
    client._ws = _WS()

    await client._handle_invoice_refund({**_DELIVERY, "delivery_revision": 2})

    assert client._ws.sent[0]["payload"] == {"delivery_id": "delivery-1", "delivery_revision": 2}


@pytest.mark.asyncio
async def test_invoice_delivery_ack_names_revision_0_for_a_delivery_never_rewritten(monkeypatch):
    """A delivery carrying no revision is the one first queued: its acknowledgement names
    revision 0, so the relay never reads it as the acknowledgement of a later rewrite."""
    client = GatewayClient("key", "instance", "ws://example.test")
    monkeypatch.setattr("celerp.services.payments.receive_refund", AsyncMock(return_value=True))
    client._ws = _WS()

    await client._handle_invoice_refund(dict(_DELIVERY))

    assert client._ws.sent[0]["payload"] == {"delivery_id": "delivery-1", "delivery_revision": 0}


def test_install_owner_backfill_uses_existing_data_reconcile_path():
    from celerp.migrations._data_reconcile import data_backfill_scripts

    revisions = {script.revision for script in data_backfill_scripts()}
    assert "h5c6d7e8f9a0" in revisions


def test_install_owner_migration_prefers_usable_owner_over_oldest_user(monkeypatch):
    import datetime as dt
    import sqlalchemy as sa
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from celerp.migrations.versions import g4b5c6d7e8f9_add_install_owner as schema_migration
    from celerp.migrations.versions import h5c6d7e8f9a0_backfill_install_owner as data_migration

    engine = sa.create_engine("sqlite:///:memory:")
    try:
        meta = sa.MetaData()
        users = sa.Table(
            "users", meta,
            sa.Column("id", sa.String, primary_key=True),
            sa.Column("is_active", sa.Boolean, nullable=False),
            sa.Column("created_at", sa.DateTime, nullable=False),
        )
        links = sa.Table(
            "user_companies", meta,
            sa.Column("id", sa.String, primary_key=True),
            sa.Column("user_id", sa.String, nullable=False),
            sa.Column("company_id", sa.String, nullable=False),
            sa.Column("role", sa.String, nullable=False),
            sa.Column("is_active", sa.Boolean, nullable=False),
        )
        meta.create_all(engine)
        now = dt.datetime(2026, 1, 1)
        with engine.begin() as conn:
            conn.execute(users.insert(), [
                {"id": "old", "is_active": False, "created_at": now},
                {"id": "admin", "is_active": True, "created_at": now + dt.timedelta(seconds=1)},
                {"id": "owner", "is_active": True, "created_at": now + dt.timedelta(seconds=2)},
            ])
            conn.execute(links.insert(), [
                {"id": "a", "user_id": "admin", "company_id": "c", "role": "admin", "is_active": True},
                {"id": "o", "user_id": "owner", "company_id": "c", "role": "owner", "is_active": True},
            ])
            ctx = MigrationContext.configure(conn)
            operations = Operations(ctx)
            monkeypatch.setattr(schema_migration, "op", operations)
            monkeypatch.setattr(data_migration, "op", operations)
            schema_migration.upgrade()
            data_migration.upgrade()
            data_migration.upgrade()
            selected = conn.execute(sa.text(
                "SELECT id FROM users WHERE is_install_owner IS TRUE"
            )).scalars().all()
    finally:
        engine.dispose()
    assert selected == ["owner"]


@pytest.mark.asyncio
async def test_transfer_to_a_user_not_active_in_this_company_says_so(client, session):
    """A user whose account is active but who is off in this company is refused with
    the reason that applies: they are not an active user of this company."""
    admin_token = await register_admin(client)
    admin_h = {"Authorization": f"Bearer {admin_token}"}
    await invite_user(client, session, admin_h, "elsewhere@example.test", "owner")
    users = (await client.get("/companies/me/users", headers=admin_h)).json()["items"]
    target = next(u for u in users if u["email"] == "elsewhere@example.test")
    off = await client.patch(
        f"/companies/me/users/{target['id']}", headers=admin_h, json={"is_active": False})
    assert off.status_code == 200, off.text

    r = await client.post(
        f"/companies/me/users/{target['id']}/installation-owner", headers=admin_h)
    assert r.status_code == 400
    assert refusal_text(r.json()["detail"]) == "Installation owner must be an active user in this company."


@pytest.mark.asyncio
async def test_handover_tells_the_new_owner_and_the_users_list_names_the_owner(client, session):
    admin_token = await register_admin(client)
    admin_h = {"Authorization": f"Bearer {admin_token}"}
    next_token = await invite_user(client, session, admin_h, "heir@example.test", "viewer")
    next_h = {"Authorization": f"Bearer {next_token}"}

    async def owners() -> list[str]:
        users = (await client.get("/companies/me/users", headers=admin_h)).json()["items"]
        return [u["email"] for u in users if u["is_install_owner"] is True]

    assert await owners() == ["admin@perm.example"]
    target = next(u for u in (await client.get("/companies/me/users", headers=admin_h)).json()["items"]
                  if u["email"] == "heir@example.test")
    r = await client.post(f"/companies/me/users/{target['id']}/installation-owner", headers=admin_h)
    assert r.status_code == 200, r.text
    assert await owners() == ["heir@example.test"]

    told = (await client.get("/notifications", headers=next_h)).json()["items"]
    # The API carries readable text and the message key the UI translates from.
    assert [n["title"] for n in told] == ["You are now the installation owner"]
    assert "hand ownership on" in told[0]["body"]
    assert told[0]["i18n"]["title"] == "notif.install_owner.title"
    assert set(told[0]["i18n"]["params"]) == {"name"}
    german = notice_in("de", told[0])
    assert german["title"] == "Sie sind jetzt der Installationsinhaber"
    assert "Einstellungen > Benutzer" in german["body"]
    assert told[0]["action_url"] == "/settings/general?tab=users"
    others = (await client.get("/notifications", headers=admin_h)).json()["items"]
    assert "notif.install_owner.title" not in [(n["i18n"] or {}).get("title") for n in others]
