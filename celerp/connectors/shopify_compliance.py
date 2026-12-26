# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Shopify's privacy requests, delivered by Celerp Connect as ``shopify.compliance``.

Each request applies to the companies holding this installation's Shopify connection whose
store is the request's shop (or that has bound no store yet): customers/data_request tells
the company which contacts it holds for the customer, customers/redact anonymizes them, and
shop/redact removes the store link while the imported records stay in the books. Each is
safe to receive again, so a delivery acknowledged late is handled once in effect."""
from __future__ import annotations

import uuid

import sqlalchemy as sa

from celerp.connectors import upsert
from celerp.connectors.shopify import SETTINGS_PAGE, ShopifyConnector, shop_key

SHOPIFY = ShopifyConnector.name


async def _companies(shop: str) -> list[str]:
    from celerp.connectors.ownership import bound_store
    from celerp.db import SessionLocal
    from celerp.models.connector_config import ConnectorConfig
    async with SessionLocal() as session:
        ids = (await session.scalars(sa.select(ConnectorConfig.company_id).where(
            ConnectorConfig.connector == SHOPIFY))).all()
        return [cid for cid in ids
                if (bound := await bound_store(session, cid, SHOPIFY)) is None or shop_key(bound) == shop_key(shop)]


async def _tell(company_id: str, key: str, params: dict) -> None:
    from celerp.db import SessionLocal
    from celerp.notifications import service as notification_service
    async with SessionLocal() as session:
        await notification_service.notify_once_keyed(
            session, uuid.UUID(company_id), notification_service.INTEGRATIONS, key, params,
            action_url=SETTINGS_PAGE)
        await session.commit()


async def _remove_link(company_id: str) -> None:
    from celerp.connectors.ownership import lock_connector_operation, release_connector_ownership
    from celerp.db import SessionLocal
    async with SessionLocal() as session:
        await lock_connector_operation(session, company_id, SHOPIFY, require_owner=True, exclusive=True)
        await release_connector_ownership(session, company_id, SHOPIFY)
        await session.commit()


async def receive_compliance(payload: dict) -> bool:
    """Handle one Shopify privacy request; True once handled for every company it names."""
    topic, data = payload.get("topic"), payload.get("data") or {}
    shop = str(data.get("shop_domain") or "")
    customer = (data.get("customer") or {}).get("id")
    for company_id in await _companies(shop):
        if topic == "customers/data_request" and customer is not None:
            names = await upsert.shopify_customer_contacts(company_id, customer)
            await _tell(company_id, "notice.shopify_data_request",
                        {"shop": shop, "records": ", ".join(names) or "--"})
        elif topic == "customers/redact" and customer is not None:
            await upsert.redact_shopify_customer(company_id, customer)
        elif topic == "shop/redact":
            await _remove_link(company_id)
            await _tell(company_id, "notice.shopify_erased", {})
    return topic in ("customers/data_request", "customers/redact", "shop/redact")
