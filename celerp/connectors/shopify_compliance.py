# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Shopify's privacy requests, delivered by Celerp Connect as ``shopify.compliance``.

A customer request applies to every company holding a contact imported for the customer,
whether or not it is linked to Shopify now (Shopify ids are unique across stores, so the
imported record proves the store): customers/data_request tells the company which contacts
it holds for the customer and customers/redact anonymizes them. shop/redact is for an
ended store link: a company's Shopify connection is removed only when the relay links this
install to no store now, so a connection to another store, or to the same store installed
again, stays; the imported records stay in the books. Each is safe to receive again, so a
delivery acknowledged late is handled once in effect."""
from __future__ import annotations

import uuid

import sqlalchemy as sa

from celerp.connectors import upsert
from celerp.connectors.shopify import SETTINGS_PAGE, ShopifyConnector, customer_key
from celerp.modules.boundary import ModuleRefused

SHOPIFY = ShopifyConnector.name
CUSTOMER_TOPICS = ("customers/data_request", "customers/redact")


async def _holding_companies(customer_id) -> list[str]:
    """The companies holding a contact imported for the customer, linked to Shopify now or
    not, read from the records alone so Contacts need not be running to find them."""
    from celerp.db import SessionLocal
    from celerp.importers.schema import CIFEntityType
    from celerp.models.projections import Projection
    from ui.components.operation_key import FIELD
    async with SessionLocal() as session:
        ids = (await session.scalars(sa.select(Projection.company_id).distinct().where(
            Projection.entity_type == CIFEntityType.CONTACT.value,
            Projection.state[FIELD].as_string() == customer_key(customer_id)))).all()
    return sorted(str(cid) for cid in ids)


async def _shopify_companies() -> list[str]:
    """The companies with a Shopify connection on this install."""
    from celerp.db import SessionLocal
    from celerp.models.connector_config import ConnectorConfig
    async with SessionLocal() as session:
        return list((await session.scalars(sa.select(ConnectorConfig.company_id).where(
            ConnectorConfig.connector == SHOPIFY))).all())


async def _tell(company_id: str, key: str, params: dict) -> None:
    from celerp.db import SessionLocal
    from celerp.notifications import service as notification_service
    async with SessionLocal() as session:
        await notification_service.notify_once_keyed(
            session, uuid.UUID(company_id), notification_service.INTEGRATIONS, key, params,
            action_url=SETTINGS_PAGE)
        await session.commit()


async def _connection(company_id: str):
    from celerp.db import SessionLocal
    from celerp.models.connector_config import ConnectorConfig
    async with SessionLocal() as session:
        return await session.scalar(sa.select(ConnectorConfig.id).where(
            ConnectorConfig.company_id == company_id, ConnectorConfig.connector == SHOPIFY))


async def _remove_ended_link(company_id: str) -> bool | None:
    """Remove the company's Shopify connection when the relay links this install to no
    store now: True when removed, False when a link stays (another store, or the erased one
    installed again), None while the relay cannot say. The relay is asked with no
    transaction open; the connection is then removed under the exclusive ownership lock
    only when it is still the one that was checked."""
    from celerp.connectors.execution import ExecutionRefused, store_context
    from celerp.connectors.ownership import (
        ConnectorOwnershipError, lock_connector_operation, release_connector_ownership)
    from celerp.db import SessionLocal
    checked = await _connection(company_id)
    if checked is None:
        return False
    try:
        if await store_context(company_id, SHOPIFY) is not None:
            return False
    except ExecutionRefused as exc:
        if exc.reason == "relay_unavailable":
            return None
        return False  # the relay holds a link it refuses to sync now: it is not the erased one
    async with SessionLocal() as session:
        try:
            row = await lock_connector_operation(session, company_id, SHOPIFY, exclusive=True)
        except ConnectorOwnershipError:
            return False
        if row is None or row.id != checked:
            return False
        await release_connector_ownership(session, company_id, SHOPIFY)
        await session.commit()
    return True


async def receive_compliance(payload: dict) -> bool:
    """Handle one Shopify privacy request; True once handled for every company it applies
    to, False while the relay cannot say which store a connection is linked to."""
    topic, data = payload.get("topic"), payload.get("data") or {}
    shop = str(data.get("shop_domain") or "")
    customer = (data.get("customer") or {}).get("id")
    if topic in CUSTOMER_TOPICS and customer is not None:
        done = True
        for company_id in await _holding_companies(customer):
            try:
                if topic == "customers/data_request":
                    names = await upsert.shopify_customer_contacts(company_id, customer)
                    await _tell(company_id, "notice.shopify_data_request",
                                {"shop": shop, "records": ", ".join(names) or "--"})
                else:
                    await upsert.redact_shopify_customer(company_id, customer)
            except ModuleRefused:
                # Contacts is off here: the request stays unacknowledged, so it comes again,
                # and the company is told once, naming no one, what to turn on.
                await _tell(company_id, "notice.shopify_privacy_waits", {})
                done = False
        return done
    if topic == "shop/redact":
        decided = True
        for company_id in await _shopify_companies():
            removed = await _remove_ended_link(company_id)
            if removed:
                await _tell(company_id, "notice.shopify_erased", {})
            decided = decided and removed is not None
        return decided
    return topic in CUSTOMER_TOPICS
