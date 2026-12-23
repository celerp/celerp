# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Shopify's privacy requests reach the desktop as Celerp Connect deliveries of type
``shopify.compliance``. The install declares the type in its hello, and each topic does
what the merchant's customers are owed: customers/redact anonymizes the contact,
customers/data_request tells the company which records it holds for that customer, and
shop/redact removes the store link while the imported records stay in the books.
Each delivery is acknowledged once handled.

These run on the real database, through the app's own sessions."""
from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa

from connector_test_support import connected
from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import store_owner  # noqa: F401 - fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("connector_modules_running", "signed_in_to_cloud")]

SHOP = "review-store.myshopify.com"
ERASED = ("Shopify erased this store's app data and the store link was removed. "
          "Records already imported stay in your books.")
CUSTOMER = {"id": 7001, "first_name": "Ada", "last_name": "Buyer", "email": "ada@example.com",
            "phone": "+15550100", "addresses": [{"city": "Springfield", "country": "United States"}]}


def _client():
    from celerp.gateway.client import GatewayClient
    client = GatewayClient.__new__(GatewayClient)
    sent: list[dict] = []

    async def send(ws, msg):
        sent.append(msg)

    client._ws = object()
    client._send = send
    client._spawn = lambda coro: coro  # awaited by the test
    return client, sent


async def _deliver(topic: str, data: dict) -> list[dict]:
    client, sent = _client()
    payload = {"delivery_id": str(uuid.uuid4()), "topic": topic, "data": {"shop_domain": SHOP, **data}}
    await client._handle_shopify_compliance(payload)
    return [m for m in sent if m.get("type") == "event.ack" and m["payload"]["delivery_id"] == payload["delivery_id"]]


async def _contacts(owner) -> list[dict]:
    r = await owner.api.get("/crm/contacts", headers={"Authorization": f"Bearer {owner.tok}"})
    assert r.status_code == 200, r.text
    return r.json()["items"]


async def _notes(engine, cid: str) -> list[str]:
    from celerp.models.notification import Notification
    async with engine.connect() as conn:
        rows = (await conn.execute(sa.select(Notification.title, Notification.body).where(
            Notification.company_id == uuid.UUID(cid)))).all()
    return [f"{title} {body}" for title, body in rows]


async def test_desktop_shopify_compliance_delivery(store_owner, real_engine):
    from celerp.connectors.upsert import upsert_contact_from_shopify
    from celerp.gateway.client import GatewayClient
    from celerp.models.connector_config import ConnectorConfig

    # The hello declares the delivery type, so Celerp Connect sends it to this install.
    assert "shopify.compliance" in GatewayClient._DELIVERIES
    assert GatewayClient._DELIVERIES["shopify.compliance"] == "_handle_shopify_compliance"

    await connected(store_owner.cid, "shopify", {"customers": "inbound"})
    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER)
    [held] = [c for c in await _contacts(store_owner) if c.get("email") == "ada@example.com"]

    # customers/data_request: the company is told which records it holds for the customer.
    acks = await _deliver("customers/data_request", {"customer": {"id": 7001, "email": "ada@example.com"},
                                                     "data_request": {"id": 9001}})
    assert len(acks) == 1
    notes = await _notes(real_engine, store_owner.cid)
    assert any("Ada Buyer" in n for n in notes), notes

    # customers/redact: the contact stays as a record but no longer names the customer.
    acks = await _deliver("customers/redact", {"customer": {"id": 7001, "email": "ada@example.com"},
                                               "orders_to_redact": []})
    assert len(acks) == 1
    after = {c["id"]: c for c in await _contacts(store_owner)}
    assert held["id"] in after
    redacted = after[held["id"]]
    assert "Ada" not in str(redacted.get("name")) and not redacted.get("email") and not redacted.get("phone")

    # shop/redact: the store link is removed, the records stay, and the company is told.
    acks = await _deliver("shop/redact", {"shop_id": 42})
    assert len(acks) == 1
    async with real_engine.connect() as conn:
        left = (await conn.execute(sa.select(ConnectorConfig.id).where(
            ConnectorConfig.company_id == store_owner.cid, ConnectorConfig.connector == "shopify"))).all()
    assert left == []
    assert held["id"] in {c["id"] for c in await _contacts(store_owner)}
    assert any(ERASED in n for n in await _notes(real_engine, store_owner.cid))
