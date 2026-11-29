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
from datetime import datetime, timedelta, timezone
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


# Events older than this may be gone from Stripe (it keeps them 30 days).
_EVENT_RETENTION = timedelta(days=29)
_EVENT_OVERLAP = timedelta(minutes=10)

# resource -> the change events whose objects its sync reads again (the relay's allowlist).
# invoice_payment.paid names the invoice it pays; credit notes are read with their invoice.
_EVENTS: dict[str, tuple[str, ...]] = {
    "invoices": ("invoice.finalized", "invoice.paid", "invoice.updated", "invoice.voided",
                 "invoice.marked_uncollectible", "invoice_payment.paid",
                 "credit_note.created", "credit_note.voided", "customer.updated"),
    "subscriptions": ("customer.subscription.updated", "customer.subscription.deleted"),
    "payouts": ("payout.paid", "payout.failed", "payout.canceled", "payout.updated"),
}
_RESOURCE_OF = {"invoice": "invoices", "credit_note": "credit_notes", "customer": "customers",
                "subscription": "subscriptions", "payout": "payouts"}

_GONE = "No longer in Stripe"
_RELISTED = "Re-read everything since {date}: the last sync was over 29 days ago"
_EVERYTHING = "the start"


def _event_object(event: dict[str, Any]) -> tuple[str, str] | None:
    """(resource, id) of the object an event asks to read again, or None."""
    obj = (event.get("data") or {}).get("object") or {}
    kind, object_id = obj.get("object"), obj.get("id")
    if kind == "invoice_payment":
        kind, object_id = "invoice", obj.get("invoice")
    resource = _RESOURCE_OF.get(kind)
    return (resource, object_id) if resource and isinstance(object_id, str) else None


def _object_missing(resp: httpx.Response) -> bool:
    """The relay's answer for an object Stripe does not have (not a relay with no account)."""
    try:
        detail = resp.json().get("detail")
    except ValueError:
        return False
    return isinstance(detail, dict) and detail.get("code") == "object_missing"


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

    async def _get(self, client: RateLimitedClient, resource: str, object_id: str) -> dict[str, Any] | None:
        """One Stripe object's current state, or None when Stripe no longer has it."""
        resp = await client.get(f"{_api_base()}/{resource}/{object_id}", headers=_headers())
        if resp.status_code == 404 and _object_missing(resp):
            return None
        resp.raise_for_status()
        return resp.json()

    async def _changed(self, resource: str, since: datetime, result: SyncResult) -> list[dict[str, Any]]:
        """The current state of every object a change event since ``since`` names, each read
        once; an object Stripe no longer has is listed for a person instead."""
        refs: dict[tuple[str, str], None] = {}
        for ev in await self._list("events", since, {"types[]": list(_EVENTS[resource])}):
            ref = _event_object(ev)
            if ref is not None:
                refs[ref] = None
        objects: list[dict[str, Any]] = []
        async with RateLimitedClient(timeout=_RELAY_TIMEOUT_S, require_execution=True) as client:
            for kind, object_id in refs:
                obj = await self._get(client, kind, object_id)
                if obj is None:
                    result.attention.append({"id": object_id, "label": object_id, "reason": _GONE})
                else:
                    objects.append(obj)
        return objects

    async def _pull(self, entity: SyncEntity, resource: str, since: datetime | None,
                    orders_from: datetime | None) -> SyncResult:
        """What changed in one Stripe resource since the watermark ``since``: objects created
        since then from the resource's list, changes to older ones from Stripe's event list.
        Stripe keeps events for 30 days, so with no watermark, or one too old for the events
        to cover, every object created since ``orders_from`` is read again. A relay or Stripe
        failure fails the run, which keeps the watermark."""
        result = SyncResult(entity=entity, attention=[])
        if since is not None and since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        try:
            if since is None or since < datetime.now(timezone.utc) - _EVENT_RETENTION:
                objects = await self._list(resource, orders_from)
                if since is not None:
                    result.attention.append({"id": "relisted", "label": resource, "reason": _RELISTED.format(
                        date=orders_from.date().isoformat() if orders_from else _EVERYTHING)})
            else:
                # Clock skew between Stripe and this machine: re-reads are keyed, so reading
                # a few minutes twice changes nothing.
                start = since - _EVENT_OVERLAP
                objects = await self._list(resource, start) + await self._changed(resource, start, result)
        except httpx.HTTPError as exc:
            result.errors = [f"Stripe API error: {exc}"]
            return result
        result.skipped = len(objects)
        return result

    # -- Syncs -----------------------------------------------------------------

    async def sync_products(self, ctx: ConnectorContext, since: datetime | None = None) -> SyncResult:
        raise NotImplementedError("stripe does not sync products")

    async def sync_subscriptions(self, ctx: ConnectorContext, since: datetime | None = None,
                    orders_from: datetime | None = None) -> SyncResult:
        """Pull Stripe subscriptions -> Celerp agreements."""
        return await self._pull(SyncEntity.SUBSCRIPTIONS, "subscriptions", since, orders_from)

    async def sync_orders(self, ctx: ConnectorContext, since: datetime | None = None,
                    orders_from: datetime | None = None) -> SyncResult:
        """Pull Stripe invoices -> Celerp invoices, with their customers and payments."""
        return await self._pull(SyncEntity.ORDERS, "invoices", since, orders_from)

    async def sync_journals(self, ctx: ConnectorContext, since: datetime | None = None,
                    orders_from: datetime | None = None) -> SyncResult:
        """Pull Stripe payouts -> transfers from the Stripe balance to the payout bank."""
        return await self._pull(SyncEntity.JOURNALS, "payouts", since, orders_from)
