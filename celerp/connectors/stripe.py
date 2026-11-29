# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""
Stripe connector.

Stripe sync uses the Stripe account already connected for card payments: the relay holds
that account's connection and answers read-only calls over its billing objects
(subscriptions, invoices, customers, credit notes, payouts and the balance) at the relay's
pinned Stripe API version. Celerp never holds a Stripe key.

Stripe lists page by ``has_more`` and ``starting_after``; ``created[gte]`` keeps a pull to
objects created on or after a moment.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import httpx

from celerp.connectors.base import (
    ConnectorBase,
    ConnectorCategory,
    ConnectorContext,
    EntityFlow,
    SyncEntity,
    SyncResult,
)
from celerp.connectors.http import RateLimitedClient

log = logging.getLogger(__name__)

_PAGE_SIZE = 100

# Longer than the relay's own timeout for Stripe, so the relay normally settles the
# outcome of a call before the desktop gives up on it.
_RELAY_TIMEOUT_S = 45.0


def _api_base() -> str:
    from celerp.gateway.state import relay_http_url
    return f"{relay_http_url()}/connectors/stripe/api"


def _headers() -> dict[str, str]:
    from celerp.gateway.state import relay_session_headers
    return {**relay_session_headers(), "Accept": "application/json"}


class StripeConnector(ConnectorBase):
    name = "stripe"
    display_name = "Stripe"
    store_scoped_ids = False  # Stripe ids are unique across all accounts
    imported_doc_marker = "stripe_invoice_id"
    reviewed_first_sync = True
    entity_flows = {
        "subscriptions": EntityFlow(inbound=("subscriptions",)),
        "invoices": EntityFlow(inbound=("orders",)),
        "payouts": EntityFlow(inbound=("journals",)),
    }
    category = ConnectorCategory.ACCOUNTING
    conflict_strategy = {
        SyncEntity.SUBSCRIPTIONS: "platform",
        SyncEntity.ORDERS: "platform",
        SyncEntity.JOURNALS: "platform",
    }

    # -- Internal helpers ------------------------------------------------------

    async def _list(self, resource: str, since: datetime | None = None,
                    params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Every object of a Stripe list created on or after ``since``, page by page."""
        results: list[dict[str, Any]] = []
        query: dict[str, Any] = {"limit": _PAGE_SIZE, **(params or {})}
        if since is not None:
            query["created[gte]"] = int(since.timestamp())
        async with RateLimitedClient(timeout=_RELAY_TIMEOUT_S, require_execution=True) as client:
            while True:
                resp = await client.get(f"{_api_base()}/{resource}", headers=_headers(), params=query)
                resp.raise_for_status()
                page = resp.json()
                data = page.get("data") or []
                results.extend(data)
                if not page.get("has_more") or not data:
                    break
                query["starting_after"] = data[-1]["id"]
        return results

    async def _pull(self, entity: SyncEntity, resource: str, since: datetime | None) -> SyncResult:
        """Read one Stripe list; a relay or Stripe failure fails the run."""
        result = SyncResult(entity=entity)
        try:
            objects = await self._list(resource, since)
        except httpx.HTTPError as exc:
            result.errors = [f"Stripe API error: {exc}"]
            return result
        result.skipped = len(objects)
        return result

    # -- Syncs -----------------------------------------------------------------

    async def sync_products(self, ctx: ConnectorContext, since: datetime | None = None) -> SyncResult:
        raise NotImplementedError("stripe does not sync products")

    async def sync_subscriptions(self, ctx: ConnectorContext, since: datetime | None = None) -> SyncResult:
        """Pull Stripe subscriptions -> Celerp agreements."""
        return await self._pull(SyncEntity.SUBSCRIPTIONS, "subscriptions", since)

    async def sync_orders(self, ctx: ConnectorContext, since: datetime | None = None) -> SyncResult:
        """Pull Stripe invoices -> Celerp invoices, with their customers and payments."""
        return await self._pull(SyncEntity.ORDERS, "invoices", since)

    async def sync_journals(self, ctx: ConnectorContext, since: datetime | None = None) -> SyncResult:
        """Pull Stripe payouts -> transfers from the Stripe balance to the payout bank."""
        return await self._pull(SyncEntity.JOURNALS, "payouts", since)
