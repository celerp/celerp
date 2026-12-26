# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Shopify's privacy requests, delivered by Celerp Connect as ``shopify.compliance``.

A customer request names the customer by Shopify id or, failing that, by email. It applies
to every company holding a contact imported for the customer, whether or not it is linked
to Shopify now (Shopify ids are unique across stores, so the imported record proves the
store). customers/data_request tells the company, naming no one, that the store's customer
asked for their data, and links to a download of what it holds for them (customer_export):
the contacts the customer was imported as and the imported orders the request names.
customers/redact anonymizes the contacts. An imported order holds no customer details (its
reference, lines, totals, currency and status), so it stays in the books as it is. shop/redact
is for an ended store link: a company's Shopify connection is removed only when the relay
links this install to no store now, so a connection to another store, or to the same store
installed again, stays; the imported records stay in the books. Each is safe to receive
again, so a delivery acknowledged late is handled once in effect."""
from __future__ import annotations

import json
import uuid
from urllib.parse import urlencode

import sqlalchemy as sa

from celerp.connectors import upsert
from celerp.connectors.shopify import SETTINGS_PAGE, ShopifyConnector, customer_key, order_key
from celerp.modules.boundary import ModuleRefused

SHOPIFY = ShopifyConnector.name
CUSTOMER_TOPICS = ("customers/data_request", "customers/redact")


async def _holding_companies(customer: dict) -> dict[str, list[str]]:
    """By company, the Shopify ids of the customers a request names that the company holds a
    contact imported for, linked to Shopify now or not: the request's customer id, or when it
    gives none, every customer imported with its email in any letter case. Read from the
    records alone, so Contacts need not be running to find them."""
    from celerp.db import SessionLocal
    from celerp.importers.schema import CIFEntityType
    from celerp.models.projections import Projection
    from ui.components.operation_key import FIELD
    key = Projection.state[FIELD].as_string()
    if customer.get("id") is not None:
        named = key == customer_key(customer["id"])
    elif str(customer.get("email") or "").strip():
        named = sa.and_(key.startswith(customer_key(""), autoescape=True),
                        sa.func.lower(Projection.state["email"].as_string()) == customer["email"].strip().lower())
    else:
        return {}
    held: dict[str, set[str]] = {}
    async with SessionLocal() as session:
        for cid, k in (await session.execute(sa.select(Projection.company_id, key).distinct().where(
                Projection.entity_type == CIFEntityType.CONTACT.value, named))).all():
            held.setdefault(str(cid), set()).add(k[len(customer_key("")):])
    return {cid: sorted(ids) for cid, ids in sorted(held.items())}


EXPORT_PAGE = f"{SETTINGS_PAGE}/privacy-export"
EXPORT_COLUMNS = ("record", "field", "value")


def _fields(state: dict, prefix: str = ""):
    """Every field a record holds, nested ones named by their path, lists as JSON."""
    for name, value in sorted(state.items()):
        if isinstance(value, dict):
            yield from _fields(value, f"{prefix}{name}.")
        else:
            yield f"{prefix}{name}", json.dumps(value) if isinstance(value, list) else value


async def customer_export(company_id: str, customers: list[str], orders: list[str]) -> list[dict]:
    """What the company holds for the Shopify customers a data request names, one row per
    field of each record: every contact they were imported as (upsert.shopify_customer_contacts,
    so only while Contacts runs) and every imported order the request names."""
    from celerp.db import SessionLocal
    from celerp.models.projections import Projection
    from ui.components.operation_key import FIELD
    held: dict[str, dict] = {}
    for customer in customers:
        held.update(await upsert.shopify_customer_contacts(company_id, customer))
    async with SessionLocal() as session:
        held.update((await session.execute(sa.select(Projection.entity_id, Projection.state).where(
            Projection.company_id == uuid.UUID(str(company_id)),
            Projection.state[FIELD].as_string().in_([order_key(o) for o in orders]))
            .order_by(Projection.entity_id))).all())
    return [dict(zip(EXPORT_COLUMNS, (eid, *field))) for eid, state in held.items() for field in _fields(state)]


def _export_link(customers: list[str], orders: list) -> str:
    return f"{EXPORT_PAGE}?{urlencode([('customer', c) for c in customers] + [('order', o) for o in orders])}"


async def _shopify_companies() -> list[str]:
    """The companies with a Shopify connection on this install."""
    from celerp.db import SessionLocal
    from celerp.models.connector_config import ConnectorConfig
    async with SessionLocal() as session:
        return list((await session.scalars(sa.select(ConnectorConfig.company_id).where(
            ConnectorConfig.connector == SHOPIFY))).all())


async def _tell(company_id: str, key: str, params: dict, action_url: str = SETTINGS_PAGE) -> None:
    from celerp.db import SessionLocal
    from celerp.notifications import service as notification_service
    async with SessionLocal() as session:
        await notification_service.notify_once_keyed(
            session, uuid.UUID(company_id), notification_service.INTEGRATIONS, key, params,
            action_url=action_url)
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
    customer = data.get("customer") or {}
    if topic in CUSTOMER_TOPICS:
        done = True
        request = (data.get("data_request") or {}).get("id") or "--"
        for company_id, customers in (await _holding_companies(customer)).items():
            try:
                if topic == "customers/data_request":
                    for held in customers:
                        await upsert.shopify_customer_contacts(company_id, held)
                    await _tell(company_id, "notice.shopify_data_request", {"shop": shop, "request": request},
                                _export_link(customers, data.get("orders_requested") or []))
                else:
                    for held in customers:
                        await upsert.redact_shopify_customer(company_id, held)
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
    return False
