# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""
Shopify connector.

OAuth model: CelERP relay service holds one registered Shopify app.
Paying customers authorize via relay -> relay returns a short-lived
access_token injected into ConnectorContext.

Self-hosters can bring their own Shopify app creds by setting:
  SHOPIFY_CLIENT_ID / SHOPIFY_CLIENT_SECRET
and running their own relay, or using direct token flow.

Reads and writes go through the Admin GraphQL API (2026-10). GraphQL nodes are
translated to the REST record shapes the imports and the webhooks share.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import partial
from typing import Any

import httpx

from celerp.connectors.http import RateLimitedClient, RequestRefused, raise_for_store_status
from celerp.connectors.execution import ExecutionRefused, store_context, stored_line
from celerp.connectors.images import pull_store_files, retry_unpulled_files
from celerp.connectors.product_links import INVENTORY
from celerp.connectors.base import (
    ConnectorBase,
    ConnectorCategory,
    ConnectorContext,
    EntityFlow,
    FirstSync,
    GovernedChange,
    IssueRefused,
    RemoteOrder,
    RemoteProduct,
    SyncDirection,
    SyncEntity,
    SyncResult,
    entity_allowed,
    follow_pages,
    listed,
    storable,
)
import celerp.connectors.upsert as _upsert
from celerp.accounting_roles import Refused, catalog_refusal
from ui.i18n import t
from celerp.modules.boundary import needs_modules
from celerp.services.money import to_float

log = logging.getLogger(__name__)

_API_VERSION = "2026-10"
# The desktop screen for the Shopify store link.
SETTINGS_PAGE = "/settings/connectors/shopify"


def customer_key(customer_id) -> str:
    """The import key a Shopify customer's contact carries: Shopify ids are unique across
    all stores, so the key alone says which store's customer the contact is."""
    return f"shopify:customer:{customer_id}"


def order_key(order_id) -> str:
    """The import key a Shopify order's invoice carries (``idempotency_key`` in its state)."""
    return f"shopify:order:{order_id}"


# The contact attribute naming the store a Shopify customer was imported from (shop_key form).
SHOPIFY_STORE = "shopify_store"

# The contact attributes a Shopify customer's import fills that an erasure takes out.
CUSTOMER_PLACE = ("city", "country")


def anonymized_customer(customer_id) -> dict:
    """The personal fields a Shopify customer's import writes, as its erasure leaves them:
    named by the customer's Shopify id as an import without a name is, no email or phone."""
    return {"name": f"shopify:{customer_id}", "email": None, "phone": None}


def shop_key(handle: str | None) -> str:
    """A Shopify store handle or shop domain in one form for comparison (no scheme, no
    trailing slash, no .myshopify.com suffix), so a stored handle and a webhook's or
    privacy request's shop compare equal whichever form each was given in."""
    s = (handle or "").strip().lower()
    for pre in ("https://", "http://"):
        s = s.removeprefix(pre)
    return s.rstrip("/").removesuffix(".myshopify.com")


_THROTTLE_RETRIES = 5


def _next_page(connection: dict, variables: dict) -> dict | None:
    """The variables that read the page after *connection*, or None after its last page."""
    info = connection["pageInfo"]
    return {**variables, "after": info["endCursor"]} if info.get("hasNextPage") else None


def _read_now(connection: dict) -> dict:
    """*connection* with each of its nodes marked with the time its page was read (``readAt``):
    an order placed up to then is counted in a stock figure the page gave, a later one is not."""
    now = datetime.now(timezone.utc).isoformat()
    for node in connection["nodes"]:
        if isinstance(node, dict):
            node["readAt"] = now
    return connection


def _when(value) -> datetime | None:
    """A Shopify ISO timestamp as a datetime, or None."""
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def _graphql_url(ctx: ConnectorContext) -> str:
    if not ctx.store_handle:
        raise ValueError("ConnectorContext.store_handle is required for Shopify")
    handle = ctx.store_handle.removesuffix(".myshopify.com")
    return f"https://{handle}.myshopify.com/admin/api/{_API_VERSION}/graphql.json"


def _headers(ctx: ConnectorContext) -> dict[str, str]:
    return {
        "X-Shopify-Access-Token": ctx.access_token,
        "Content-Type": "application/json",
    }


class ShopifyConnector(ConnectorBase):
    name = "shopify"
    display_name = "Shopify"
    reviewed_first_sync = True
    connects_by_link = True
    store_scoped_ids = False  # Shopify ids are unique across all stores
    imported_doc_marker = "shopify_order_id"
    entity_flows = {
        "products": EntityFlow(inbound=("products",), outbound=("products_out",)),
        "stock": EntityFlow(outbound=("inventory_out",)),
        "orders": EntityFlow(inbound=("orders",)),
        "customers": EntityFlow(inbound=("contacts",)),
    }
    # An order's payment state (financial_status), which the preview shows.
    order_statuses = {
        "pending": "pending", "authorized": "authorized", "partially_paid": "partially_paid", "paid": "paid",
        "partially_refunded": "partially_refunded", "refunded": "refunded", "voided": "voided",
        "expired": "expired",
    }
    category = ConnectorCategory.WEBSITE
    conflict_strategy = {
        SyncEntity.PRODUCTS: "newest",
        SyncEntity.ORDERS: "platform",
        SyncEntity.CONTACTS: "merge",
    }

    # -- Admin GraphQL ---------------------------------------------------------

    async def _graphql(self, ctx: ConnectorContext, client: RateLimitedClient, query: str,
                       variables: dict | None = None) -> dict:
        """The ``data`` of one Admin GraphQL request. A refused token is fetched again from
        the relay once; a second refusal (or no new token) means the store must be
        reconnected. A throttled request, which Shopify never ran, is sent again once the
        bucket holds its cost."""
        refetched = False
        throttled = 0
        while True:
            resp = await client.post(_graphql_url(ctx), headers=_headers(ctx), reads=query.startswith("query"),
                                     json={"query": query, "variables": variables or {}})
            if resp.status_code == 401:
                if refetched or not await self._refetch_token(ctx):
                    raise Refused("connectors.shopify_reconnect")
                refetched = True
                continue
            _raise_for_status(resp)
            body = resp.json()
            wait = _throttle_wait(body)
            if wait is not None and throttled < _THROTTLE_RETRIES:
                throttled += 1
                await asyncio.sleep(wait)
                continue
            if body.get("errors"):
                kind = ValueError if _error_codes(body) & _SERVICE_ERRORS else RequestRefused
                raise kind(f"Shopify refused the request: {_shopify_reason(body)}")
            return body.get("data") or {}

    async def _refetch_token(self, ctx: ConnectorContext) -> bool:
        """Fetch the store's token from the relay again, meeting its answers as the
        execution's own refusals (execution.store_context); True when it is a new token for
        the same store. A context for another store is never applied to this work: it
        stops, and its next attempt is admitted with that store's context."""
        fresh = await store_context(ctx.company_id, self.name)
        if fresh is None or not fresh.access_token or fresh.access_token == ctx.access_token:
            return False
        if shop_key(fresh.store_handle) != shop_key(ctx.store_handle):
            raise ExecutionRefused("store_unchecked")
        ctx.access_token = fresh.access_token
        return True

    async def _read_all(self, ctx: ConnectorContext, conn: "_Connection", search: str | None) -> list[dict]:
        """Every node of a top-level connection, page by page on its cursor, each nested
        connection (in the node, or in each entry of one of its lists) read to its end."""
        async with RateLimitedClient(require_execution=True) as client:
            async def ask(variables: dict) -> tuple[list, dict | None]:
                page = (await self._graphql(ctx, client, conn.query, variables)).get(conn.root)
                nodes = listed(page, "nodes", self.display_name)
                _read_now({"nodes": nodes})
                for node in nodes:
                    try:
                        for nested in conn.nested:
                            await self._read_rest_of(ctx, client, node, nested)
                        for field, nested in conn.listed:
                            for entry in node.get(field) or []:
                                await self._read_rest_of(ctx, client, entry, nested)
                    except (AttributeError, LookupError, TypeError):
                        # Part of this record is missing: it is read as malformed, never in part.
                        for nested in conn.nested if isinstance(node, dict) else ():
                            node[nested.field] = None
                return nodes, _next_page(page, variables)

            return await follow_pages(ask, {"after": None, "query": search})

    async def _read_rest_of(self, ctx: ConnectorContext, client: RateLimitedClient, node: dict,
                            nested: "_Nested") -> None:
        inner = node[nested.field]

        async def ask(variables: dict) -> tuple[list, dict | None]:
            more = _read_now(
                ((await self._graphql(ctx, client, nested.page_query, variables)).get("node") or {})[nested.field])
            return storable(more["nodes"]), _next_page(more, variables)

        first = _next_page(inner, {"id": node["id"]})
        if first is not None:
            inner["nodes"].extend(await follow_pages(ask, first))
            inner["pageInfo"] = {"hasNextPage": False}

    # -- Products --------------------------------------------------------------

    @needs_modules("celerp-inventory")
    async def sync_products(
        self,
        ctx: ConnectorContext,
        since: datetime | None = None,
        attention: list[dict] | None = None,
        first_sync: FirstSync | None = None,
        listed_only: bool = False,
    ) -> SyncResult:
        """
        Pull Shopify products into Celerp catalog product anchors (one per variant).

        Mapping:
          product.title + variant.title -> item.name
          variant.sku                   -> item.sku  (a variant without one waits on a person)
          variant.price                 -> item.sale_price
          variant.inventory_quantity    -> item.quantity (seeded once, for tracked variants; none given is flagged)
          product.id + variant.id       -> the item's Shopify link

        A first sync (``first_sync``) reads every product and follows its choices.
        ``listed_only`` reads and links only the products waiting on the list.
        """
        result = SyncResult(entity=SyncEntity.PRODUCTS)
        errors: list[str] = []
        failed: set[str] = set()
        pending: dict[str, dict] = {}
        processed: set[str] = set()
        from celerp.connectors.sync_runner import _directions

        # A created item holds Shopify's own figures, so its sync is on at once while stock goes out.
        shop_sync = entity_allowed(self, "inventory_out", await _directions(ctx.company_id, self.name))
        if first_sync is not None:
            since = None

        try:
            held, since = ((_upsert.listed_products(attention), None) if listed_only
                           else _upsert.to_retry(attention, since))
            products, unread = await self._store_products(ctx, since, held, listed_only)
        except (httpx.HTTPStatusError, ValueError) as exc:
            result.errors = [stored_line(exc, self.name, "Shopify API error")]
            return result

        _upsert.hold_unread(pending, unread)
        if listed_only:
            products = await _upsert.to_link(ctx, self, products, held)
        for remote in products:
            processed.add(remote.key)
            tracked = remote.extra["inventory_management"] == "shopify"
            entity_id = await _upsert.import_store_product(
                ctx, self, key=remote.key, label=remote.name, result=result, pending=pending,
                first_sync=first_sync, errors=errors, failed=failed,
                product_id=remote.product_id,
                variation_id=remote.variation_id,
                sku=remote.sku,
                name=remote.name,
                sale_price=remote.price,
                quantity=remote.stock,
                seed_quantity=tracked,
                stock_unknown=tracked and remote.stock is None,
                read_at=remote.extra["read_at"],
                listed_only=listed_only,
                shop_sync=shop_sync,
            )
            if entity_id is None:
                continue
            await pull_store_files(
                ctx, self, key=remote.key, label=remote.name, entity_id=entity_id,
                files=self._product_files(remote.extra["product"]), pending=pending, processed=processed,
                operation=first_sync and first_sync.operation)
        await retry_unpulled_files(ctx, self, attention, pending, processed)
        if listed_only:
            _upsert.settle_listed(attention, held, processed, failed)

        result.errors = errors or None
        await _upsert.hold_unknown_stock(ctx.company_id, attention, pending)
        result.attention = _upsert.carried_attention(attention, pending, processed, failed)
        log.info(
            "shopify.sync_products company=%s created=%d skipped=%d errors=%d",
            ctx.company_id, result.created, result.skipped, len(errors),
        )
        return result

    async def _store_products(
        self, ctx: ConnectorContext, since: datetime | None, held: Sequence[dict] = (), listed_only: bool = False,
    ) -> tuple[list[RemoteProduct], list[_upsert.UnreadRecord]]:
        """Every variant the store returns, those of the ``held`` entries too (with ``listed_only``
        no others), each a sellable product of its own, and the products and variants that could
        not be read."""
        products, unread = await self._records(ctx, _PRODUCTS, _search(updated_at=since), held, listed_only)
        out: list[RemoteProduct] = []
        for product in products:
            missed: list[_upsert.UnreadRecord] = []
            out += [variant for _, _, variant in _upsert.read_records(
                self, f"Product {product['title']} variant", product["variant_nodes"],
                id_field="legacyResourceId", name_field="sku", unread=missed,
                parse=partial(_variant_product, product))]
            unread += [replace(record, key=f"{product['id']}:{record.key}" if record.key else str(product["id"]))
                       for record in missed]
        return out, unread

    async def _records(self, ctx: ConnectorContext, conn: "_Connection",
                       search: str | None, held: Sequence[dict] = (), listed_only: bool = False,
                       ) -> tuple[list[dict], list[_upsert.UnreadRecord]]:
        """The records of a top-level connection as the imports read them, those of the ``held``
        entries too (with ``listed_only`` no others), and those that could not be read."""
        kind, name_field, parse = _RECORDS[conn.root]
        unread: list[_upsert.UnreadRecord] = []
        nodes = await _upsert.with_retries(
            self, [] if listed_only else await self._read_all(ctx, conn, search), held, "legacyResourceId",
            lambda chunk: self._read_all(ctx, conn, " OR ".join(f"id:{key}" for key in chunk)), unread)
        return [record for _, _, record in _upsert.read_records(
            self, kind, nodes, id_field="legacyResourceId",
            name_field=name_field, unread=unread, parse=parse)], unread

    async def preview_products(self, ctx: ConnectorContext) -> list[RemoteProduct]:
        products, unread = await self._store_products(ctx, None)
        return [*products, *unread]

    async def preview_orders(self, ctx: ConnectorContext, orders_from: datetime) -> list[RemoteOrder]:
        orders, unread = await self._records(ctx, _ORDERS, _search(created_at=orders_from))
        return [*(RemoteOrder(
            id=str(o["id"]), number=str(o.get("name") or o["id"]),
            status=str(o.get("financial_status") or ""), created=_when(o.get("created_at")),
            total=to_float(o.get("total_price"), tolerant=True), currency=o.get("currency"), posts=False,
        ) for o in orders), *unread]

    @staticmethod
    def _product_files(product: dict[str, Any]) -> list[dict]:
        """The images a Shopify product brings onto its item (images.pull_store_files), in
        the store's order, the first position the hero."""
        return [{"url": img["src"], "filename": img.get("alt") or f"product-{img.get('id', '')}.jpg",
                 "tag": "product_images", "is_hero": img.get("position", 99) == 1, "remote_id": img.get("id")}
                for img in sorted(product.get("images") or [], key=lambda x: x.get("position", 99)) if img.get("src")]

    # -- Orders ----------------------------------------------------------------

    @needs_modules("celerp-docs")
    async def sync_orders(
        self, ctx: ConnectorContext, since: datetime | None = None,
        orders_from: datetime | None = None, first_sync: FirstSync | None = None,
        attention: list[dict] | None = None,
    ) -> SyncResult:
        """
        Pull Shopify orders -> Celerp documents (type=invoice, status=unpaid/paid).
        Orders placed before ``orders_from``, the connection's earliest order date,
        are not fetched.
        An invoice issued under a tax authority obligation is never rewritten: a payment the
        platform reports is recorded on it, and a refund or a changed order goes on the
        result's attention list for a person; ``attention`` is the list the run before left.

        Mapping:
          order.name (#1001)          -> doc.reference
          line_items                  -> doc line items, after discounts
          shipping_lines, total_tax   -> doc shipping and tax
          financial_status            -> doc status (paid -> closed, pending -> open)
          total_outstanding           -> what the invoice still owes
          order.id                    -> idempotency_key
        No customer details are read, so an imported invoice names no one.
        """
        result = SyncResult(entity=SyncEntity.ORDERS)
        errors: list[str] = []
        failed: set[str] = set()

        try:
            held, since = _upsert.to_retry(attention, since)
            orders, unread = await self._records(
                ctx, _ORDERS, _search(updated_at=since, created_at=orders_from), held)
        except (httpx.HTTPStatusError, ValueError) as exc:
            result.errors = [stored_line(exc, self.name, "Shopify API error")]
            return result

        refused: dict[str, Any] = {}
        pending: dict[str, dict] = {}
        _upsert.hold_unread(pending, unread)
        processed: set[str] = set()
        stock: dict[str, dict] = {}

        async def draw(record_id: str, label: str) -> None:
            # The order's goods leave Celerp's stock; what cannot waits on the attention list,
            # and a later run draws it again whether or not it reads the order again.
            try:
                short = await _upsert.draw_shopify_order_stock(ctx.company_id, record_id)
            except Exception as exc:
                log.warning("shopify.sync_orders stock draw %s: %s", label, exc)
                short = [f"{label}: {exc}"]
            if short:
                stock[record_id] = {"id": record_id, "label": label, "doc_id": f"doc:{order_key(record_id)}",
                                    "kind": "stock_draw", "stock_draw": True,
                                    "reason": catalog_refusal("connectors.attention_stock_short", lines="; ".join(short))}

        for order in orders:
            record_id, label = str(order["id"]), str(order.get("name") or order["id"])
            processed.add(record_id)
            try:
                result.record(await _upsert.upsert_order_from_shopify(ctx.company_id, order, first_sync))
            except GovernedChange as change:
                _upsert.hold_issued_change(pending, attention, record_id, label, change)
            except IssueRefused as exc:
                # Kept as a draft: listed below with the refusal, and issued by a later run.
                refused[record_id] = exc.detail
            except Exception as exc:
                _upsert.hold_unwritten(exc, self, key=record_id, label=f"Order {label}", pending=pending, errors=errors, failed=failed)
                continue
            await draw(record_id, label)
        waits = _upsert.not_brought_in(pending, failed)
        for entry in attention or []:
            if entry.get("stock_draw") and str(entry.get("id")) in waits:
                stock[str(entry["id"])] = entry
            elif entry.get("stock_draw") and str(entry.get("id")) not in processed:
                await draw(str(entry["id"]), str(entry.get("label") or entry["id"]))

        result.errors = errors or None
        result.attention = await _upsert.invoices_awaiting_issue(
            ctx.company_id, self.name, refused
        ) + await _upsert.issued_change_attention(
            ctx.company_id, self, attention, pending, processed, failed) + list(stock.values())
        log.info(
            "shopify.sync_orders company=%s created=%d skipped=%d",
            ctx.company_id, result.created, result.skipped,
        )
        return result

    # -- Contacts --------------------------------------------------------------

    @needs_modules("celerp-contacts")
    async def sync_contacts(self, ctx: ConnectorContext, since: datetime | None = None,
                            attention: list[dict] | None = None) -> SyncResult:
        """Pull Shopify customers -> Celerp CRM contacts."""
        result = SyncResult(entity=SyncEntity.CONTACTS)
        errors: list[str] = []
        failed: set[str] = set()

        try:
            held, since = _upsert.to_retry(attention, since)
            customers, unread = await self._records(ctx, _CUSTOMERS, _search(updated_at=since), held)
        except (httpx.HTTPStatusError, ValueError) as exc:
            result.errors = [stored_line(exc, self.name, "Shopify API error")]
            return result

        pending: dict[str, dict] = {}
        _upsert.hold_unread(pending, unread)
        for customer in customers:
            try:
                result.record(await _upsert.unless_deleted(_upsert.upsert_contact_from_shopify(
                    ctx.company_id, customer, store=ctx.store_handle)))
            except Exception as exc:
                _upsert.hold_unwritten(exc, self, key=str(customer["id"]), label=f"Customer {customer['id']}",
                                       pending=pending, errors=errors, failed=failed)

        result.errors = errors or None
        result.attention = _upsert.carried_attention(attention, pending, set(), failed)
        return result

    # -- Outbound: Inventory push ----------------------------------------------

    @needs_modules("celerp-inventory")
    async def sync_inventory_out(self, ctx: ConnectorContext) -> SyncResult:
        """Push Celerp stock levels -> Shopify inventory levels (outbound).

        Named *_out so it is classified as an outbound entity and actually gets
        dispatched by the scheduler; as `sync_inventory` it was mis-typed as the
        inbound 'inventory' entity and never ran (Shopify has no inbound inventory
        pull; stock arrives via product variants).

        Each linked item's variant is looked up at push time for its inventory item, the
        locations Shopify stocks it at and the quantity available there. Celerp holds one
        quantity per item, so the quantity is set only where Shopify tracks the item at
        exactly one location; any other item is skipped and named in the attention list
        with its reason. Whether a quantity is sent is decided per variant by _stock_step:
        never over a store movement Celerp has not counted. A linked item whose sync no person
        has turned on or off sends nothing and is named in the list with how to decide, and so
        is an item whose stock stays here because another one has its SKU."""
        result = SyncResult(entity=SyncEntity.INVENTORY, direction=SyncDirection.OUTBOUND)
        errors: list[str] = []
        attention: list[dict] = []

        try:
            items = await _upsert.list_items_with_external_id(ctx.company_id, platform="shopify")
            reviewed = await _upsert.first_sync_reviewed_stock(ctx.company_id, "shopify")
            undecided = await _upsert.items_awaiting_shop_sync(ctx.company_id)
            repeated = await _upsert.repeated_sku_entries(ctx.company_id, "shopify", self.display_name)
        except Exception as exc:
            result.errors = [stored_line(exc, self.name, "Failed to load inventory")]
            result.attention = attention
            return result

        def skip(item: dict, reason: str, **figures) -> None:
            result.skipped += 1
            attention.append(_upsert.stock_entry(item, t(reason, service=self.display_name, **figures)))

        attention += repeated
        result.skipped += len(repeated)
        for item in undecided:
            skip(item, "connectors.shopify_stock_sync_unset")
        linked: list[dict] = []
        for item in items:
            if item.get("shopify_variant_id"):
                linked.append(item)
            else:
                skip(item, "connectors.shopify_stock_no_variant")

        async with RateLimitedClient(require_execution=True) as client:
            for start in range(0, len(linked), _STOCK_BATCH):
                batch = linked[start:start + _STOCK_BATCH]
                try:
                    data = await self._graphql(ctx, client, _STOCK_TARGETS, {
                        "ids": [_gid("ProductVariant", item["shopify_variant_id"]) for item in batch]})
                except Exception as exc:
                    errors.append(stored_line(exc, self.name, "Stock locations"))
                    continue
                nodes = data.get("nodes") or []
                for place, item in enumerate(batch):
                    try:
                        target, reason = _stock_target(nodes[place] if place < len(nodes) else None)
                        outcome = (reason, {}) if reason else await self._stock_step(
                            ctx, client, item, target, reviewed.get(str(item.get("entity_id"))))
                    except Exception as exc:
                        errors.append(stored_line(exc, self.name, f"Item {item.get('sku')}"))
                        continue
                    if outcome == _STOCK_SET:
                        result.updated += 1
                    elif outcome:
                        skip(item, outcome[0], **outcome[1])

        result.errors = errors or None
        result.attention = attention
        log.info(
            "shopify.sync_inventory_out company=%s updated=%d skipped=%d errors=%d",
            ctx.company_id, result.updated, result.skipped, len(errors),
        )
        return result

    async def _stock_step(self, ctx: ConnectorContext, client: RateLimitedClient, item: dict,
                          target: tuple[str, str, int], reviewed) -> str | tuple[str, dict] | None:
        """One linked variant's stock, decided from three figures at its one location:
        Celerp's quantity, the store's (read now) and the one both last held there (the
        link's stock_agreed). Celerp's quantity is set only as a change from the agreed
        figure while the store still holds it; for a link without one, the store figure the
        person reviewed on the first sync (``reviewed``) stands in, at the binding it was
        read at only. The same figure on both
        sides is an agreement and sends nothing. Any other store figure is a movement
        Celerp has not counted (a sale, a return, a count in Shopify): it is never
        overwritten, the variant waits with both figures, and no later read releases it,
        only the two figures agreeing again. A set waits on the link with its key before it
        is sent (stock_pending), and the next run sends that same request first, so a set
        whose answer was lost runs once and advances nothing until Shopify has answered it.
        A quantity Shopify cannot hold (not whole, or past its limit) is never truncated.
        Returns _STOCK_SET, None when nothing was to be sent, or the i18n key the variant
        waits with and its figures."""
        link = item.get("external_link") or {}
        celerp_qty = item.get("quantity", 0)
        if celerp_qty is None:  # stock Celerp was never given
            return None
        if not float(celerp_qty).is_integer() or abs(celerp_qty) > _STOCK_LIMIT:
            return _stock_conflict(None, _figure(celerp_qty))
        celerp_qty = int(celerp_qty)
        inventory_item, location, store = target
        binding = _binding(inventory_item, location)
        pending = link.get("stock_pending")
        if pending and _at(pending, binding):
            settled = await self._settle_stock(ctx, client, item, link, pending)
            target, reason = await self._read_stock(ctx, client, item)
            if reason:
                return reason, {}
            outcome = await self._stock_step(ctx, client, item, target, reviewed)
            return _STOCK_SET if settled and outcome is None else outcome
        if pending:  # set at a location the variant is no longer stocked at
            await self._record_stock(ctx, item, link, {"stock_pending": None})
        agreed = link.get("stock_agreed") or {}
        agreed = agreed.get("available") if _at(agreed, binding) else None
        if store == celerp_qty:
            if agreed != celerp_qty:
                await self._record_stock(ctx, item, link, {"stock_agreed": _agreement(binding, celerp_qty)})
            return None
        if agreed is None and reviewed and reviewed["at"] == binding and reviewed["store"] == store:
            agreed = store
        if agreed != store:
            return _stock_conflict(store, celerp_qty)
        intent = {"key": uuid.uuid4().hex, **binding, "from": store, "to": celerp_qty}
        await self._record_stock(ctx, item, link, {"stock_pending": intent})
        if await self._settle_stock(ctx, client, item, link, intent):
            return _STOCK_SET
        target, reason = await self._read_stock(ctx, client, item)
        if reason:
            return reason, {}
        if target[2] == celerp_qty and _at(binding, _binding(target[0], target[1])):
            await self._record_stock(ctx, item, link, {"stock_agreed": _agreement(binding, celerp_qty)})
            return None
        return _stock_conflict(target[2], celerp_qty)

    async def _settle_stock(self, ctx: ConnectorContext, client: RateLimitedClient, item: dict, link: dict,
                            intent: dict) -> bool:
        """Send one set as it waits on the link: its own @idempotent key, compare-and-set
        from its figure (changeFromQuantity), so Shopify runs it once however often it is
        sent. Once Shopify answered, the set no longer waits, and a set it ran is the new
        agreement. True when Shopify set it; False when the store figure had moved
        (CHANGE_FROM_QUANTITY_STALE); a refusal of any other kind raises with Shopify's
        words. A request with no answer raises and leaves the set waiting."""
        data = await self._graphql(ctx, client, _SET_QUANTITIES, {
            "input": {"name": "available", "reason": "correction", "quantities": [{
                "inventoryItemId": intent["inventory_item"], "locationId": intent["location"],
                "quantity": intent["to"], "changeFromQuantity": intent["from"]}]},
            "idempotencyKey": intent["key"]})
        errors = (data["inventorySetQuantities"] or {}).get("userErrors") or []
        if not errors:
            await self._record_stock(ctx, item, link, {"stock_pending": None, "stock_agreed": _agreement(
                _binding(intent["inventory_item"], intent["location"]), intent["to"])})
            return True
        await self._record_stock(ctx, item, link, {"stock_pending": None})
        if all(e.get("code") == _STALE for e in errors):
            return False
        raise ValueError(_user_errors(data["inventorySetQuantities"]))

    async def _read_stock(self, ctx: ConnectorContext, client: RateLimitedClient,
                          item: dict) -> tuple[tuple[str, str, int] | None, str | None]:
        nodes = (await self._graphql(ctx, client, _STOCK_TARGETS, {
            "ids": [_gid("ProductVariant", item["shopify_variant_id"])]})).get("nodes") or [None]
        return _stock_target(nodes[0])

    @needs_modules("celerp-inventory")
    async def _record_stock(self, ctx: ConnectorContext, item: dict, link: dict, updates: dict) -> None:
        """Store stock state on the item's link (refused when the link moved to another
        variant meanwhile), and keep this run's copy of the link in step with it."""
        await _upsert.record_link_push(ctx, "shopify", item, link, updates)
        link.update(updates)

    # -- Outbound: Products push -----------------------------------------------

    @needs_modules("celerp-inventory")
    async def sync_products_out(self, ctx: ConnectorContext) -> SyncResult:
        """Push Celerp item updates -> Shopify products. Only the fields Celerp changed since
        the link last agreed on them are sent (celerp.services.field_fingerprints), so an
        unchanged item sends nothing. The price goes to the item's own variant; the title
        and description belong to the product and go only from an item that is its
        product's one default variant, so a variant's name never retitles the product its
        siblings share. Each change is recorded on the link as soon as Shopify takes it, so one
        that fails later never loses it. Images go after the fields (_push_media) and never replace the
        product's other media; an image Shopify refuses or cannot process waits on a person
        with Shopify's reason and never holds back the fields."""
        from celerp.services.field_fingerprints import LINK_KEY, fingerprint, goes_out

        result = SyncResult(entity=SyncEntity.PRODUCTS, direction=SyncDirection.OUTBOUND)
        errors: list[str] = []
        attention: list[dict] = []

        try:
            items = await _upsert.list_items_modified_since_last_sync(ctx.company_id, platform="shopify")
        except Exception as exc:
            result.errors = [stored_line(exc, self.name, "Failed to load items")]
            return result

        async with RateLimitedClient(require_execution=True) as client:
            for item in items:
                product_id = item.get("shopify_product_id")
                if not product_id:
                    result.skipped += 1
                    continue
                product_gid = _gid("Product", product_id)
                label = item.get("name") or item.get("sku")
                link = dict(item.get("external_link") or {})
                agreed = dict(link.get(LINK_KEY) or {})
                values = {"name": item.get("name") or None, "description": item.get("description") or None,
                          "sale_price": item.get("sale_price") if item.get("shopify_variant_id") else None}
                send = {k: v for k, v in values.items() if v is not None and goes_out(link, k, v)}

                async def taken(*names: str) -> None:
                    agreed.update({k: fingerprint(send[k]) for k in names if k in send})
                    await _upsert.record_link_push(ctx, self.name, item, link, {LINK_KEY: agreed})

                try:
                    if {"name", "description"} & set(send):
                        product = (await self._graphql(ctx, client, _PRODUCT_SHAPE, {"id": product_gid}))["product"]
                        if not (product or {}).get("hasOnlyDefaultVariant"):
                            # A variant's own name: the product keeps its title, and the link
                            # keeps what it agreed on, so the store's title is not taken for it.
                            send.pop("name", None)
                            send.pop("description", None)
                    fields = {"id": product_gid, **({"title": send["name"]} if "name" in send else {}),
                              **({"descriptionHtml": send["description"]} if "description" in send else {})}
                    if len(fields) > 1:
                        data = await self._graphql(ctx, client, _PRODUCT_UPDATE, {"product": fields})
                        if refused := _user_errors(data["productUpdate"]):
                            raise ValueError(refused)
                        await taken("name", "description")
                    if "sale_price" in send:
                        data = await self._graphql(ctx, client, _VARIANT_PRICES, {
                            "productId": product_gid,
                            "variants": [{"id": _gid("ProductVariant", item["shopify_variant_id"]),
                                          "price": str(send["sale_price"])}]})
                        if refused := _user_errors(data["productVariantsBulkUpdate"]):
                            raise ValueError(refused)
                        await taken("sale_price")
                except Exception as exc:
                    errors.append(stored_line(exc, self.name, f"Product {product_id}"))
                    continue

                media = await self._push_media(ctx, client, item, item.get("files") or [], link, product_gid,
                                               label, attention)
                if not send and not media:
                    result.skipped += 1
                    continue
                try:
                    if media:
                        await _upsert.record_link_push(ctx, self.name, item, link, media)
                except Exception as exc:
                    errors.append(stored_line(exc, self.name, f"Product {product_id}"))
                    continue
                result.updated += 1

        result.errors = errors or None
        result.attention = attention
        log.info(
            "shopify.sync_products_out company=%s updated=%d skipped=%d errors=%d",
            ctx.company_id, result.updated, result.skipped, len(errors),
        )
        return result

    @needs_modules(INVENTORY)
    async def _push_media(self, ctx: ConnectorContext, client: RateLimitedClient, item: dict, item_files: list,
                          link: dict, product_gid: str, label, attention: list[dict]) -> dict:
        """Bring the product's media in line with the item's images without touching any
        other media, and return the link updates that record it (empty when nothing changed).

        An image the store already holds needs nothing. A new image becomes a file of its own
        (fileCreate, one image per request so the reply names it), under a name made from
        its Celerp id, and is added to the product once Shopify has processed it
        (fileUpdate referencesToAdd); until then it waits on the link's ``media_pending``,
        by the file's id, or by "" when Shopify's reply was lost and the file is found by its
        name before another is made. An image Celerp sent and a person removed from the item
        is taken off the product (referencesToRemove); media the store holds of its own are
        never removed. Each image stands alone: one that fails waits on a person and the
        others go on."""
        from celerp.connectors.images import product_image_files, store_image_name, store_images, store_media_id

        files = product_image_files(item_files)
        local = {f["id"] for f in files}
        before_ids, before_pending = dict(link.get("media_ids") or {}), dict(link.get("media_pending") or {})
        media_ids = dict(before_ids)
        pending = {fid: mid for fid, mid in before_pending.items() if fid in local}

        def wait(fid: str, detail) -> None:
            pending.pop(fid, None)
            attention.append({"id": str(_tail(product_gid)), "label": label, "kind": "image",
                              "reason": t("connectors.attention_image_refused", service=self.display_name,
                                          detail=detail)})

        async def references(change: str, file_gid: str) -> str | None:
            """None once the file's reference to the product is changed, else the error code."""
            data = (await self._graphql(ctx, client, _FILE_REFERENCES, {
                "input": [{"id": file_gid, change: [product_gid]}]}))["fileUpdate"]
            errors = data.get("userErrors") or []
            return (errors[0].get("code") or str(errors[0].get("message"))) if errors else None

        async def settle(fid: str, file: dict) -> None:
            """A created file (its id, fileStatus and fileErrors) that is READY is added to the
            product; one that FAILED waits on a person with Shopify's reason; any other stays
            pending."""
            file_gid, status = file["id"], file.get("fileStatus")
            if status == "FAILED":
                wait(fid, "; ".join(e.get("message", "") for e in file.get("fileErrors") or []) or status)
            elif status == "READY":
                code = await references("referencesToAdd", file_gid)
                if code is None:
                    pending.pop(fid, None)
                    media_ids[fid] = str(_tail(file_gid))
                elif code != _NOT_READY:
                    wait(fid, code)

        for fid, mid in list(before_ids.items()):
            if fid not in local:
                code = await references("referencesToRemove", _gid("MediaImage", mid))
                if code in (None, _NO_FILE):
                    media_ids.pop(fid)
        for fid, mid in list(pending.items()):
            if mid:
                node = (await self._graphql(ctx, client, _FILE_STATUS, {"id": _gid("MediaImage", mid)}))["node"]
                await settle(fid, {"id": _gid("MediaImage", mid), **(node or {})})
                continue
            found = (await self._graphql(ctx, client, _FILE_FIND, {"query": f"filename:{store_image_name(fid)}*"}))
            nodes = (found.get("found") or {}).get("nodes") or []
            if not nodes:
                pending.pop(fid)  # never made: made below
                continue
            pending[fid] = str(_tail(nodes[0]["id"]))
            await settle(fid, nodes[0])

        new = [f for f in files if f["id"] not in pending and f["id"] not in media_ids
               and store_media_id(f, self.name, link, ctx.store_handle) is None]
        images, unsent = await store_images(ctx, self.name, self.display_name, new, link) if new else ([], None)
        if unsent:
            attention.append({"id": str(_tail(product_gid)), "label": label, "kind": "image", "reason": unsent})
            images = []
        for file, image in zip(new, images):
            fid = file["id"]
            # Recorded before the request: a reply that never comes leaves the file to be found.
            # The images done so far go with it: they have just left the pending ones.
            pending[fid] = ""
            await _upsert.record_link_push(ctx, self.name, item, link,
                                           {"media_ids": dict(media_ids), "media_pending": dict(pending)})
            before_pending = dict(pending)
            try:
                data = (await self._graphql(ctx, client, _FILE_CREATE, {"input": [{
                    "originalSource": image["src"], "contentType": "IMAGE",
                    "filename": store_image_name(fid) + _extension(file), "alt": file.get("alt") or None}]}))["fileCreate"]
            except Exception:
                log.warning("shopify.file_create reply lost company=%s", ctx.company_id, exc_info=True)
                continue
            if refused := _user_errors(data):
                wait(fid, refused)
                continue
            [created] = data["made"]
            pending[fid] = str(_tail(created["id"]))
            await settle(fid, created)

        updates = {}
        if media_ids != before_ids:
            updates["media_ids"] = media_ids
        if pending != before_pending:
            updates["media_pending"] = pending
        return updates


def _extension(file: dict) -> str:
    import os.path
    return os.path.splitext(file.get("filename") or "")[1] or ".jpg"


def _raise_for_status(resp: httpx.Response) -> None:
    """Raise for a failed Shopify reply with Shopify's own errors."""
    raise_for_store_status(resp, _shopify_reason)


def _shopify_reason(body) -> str | None:
    errors = body.get("errors") if isinstance(body, dict) else None
    if isinstance(errors, dict):
        return "; ".join(f"{field}: {', '.join(map(str, v)) if isinstance(v, list) else v}"
                         for field, v in errors.items())
    if isinstance(errors, list):
        return "; ".join(str(e.get("message") if isinstance(e, dict) else e) for e in errors)
    return str(errors) if errors else None


def _user_errors(payload: dict | None) -> str | None:
    """The messages of a mutation's userErrors, or None when Shopify took it."""
    errors = (payload or {}).get("userErrors") or []
    return "; ".join(str(e.get("message")) for e in errors) or None


# The error codes of an answer that says nothing about the request itself.
_SERVICE_ERRORS = {"THROTTLED", "INTERNAL_SERVER_ERROR", "ACCESS_DENIED", "SHOP_INACTIVE"}


def _error_codes(body) -> set:
    """The codes of the errors in an Admin GraphQL answer."""
    errors = body.get("errors") if isinstance(body, dict) else None
    return {(e.get("extensions") or {}).get("code") for e in errors if isinstance(e, dict)
            } if isinstance(errors, list) else set()


def _throttle_wait(body) -> float | None:
    """Seconds until Shopify's cost bucket holds a throttled request's cost, or None when
    the request was not throttled."""
    if "THROTTLED" not in _error_codes(body):
        return None
    cost = (body.get("extensions") or {}).get("cost") or {}
    status = cost.get("throttleStatus") or {}
    try:
        needed_points = float(cost.get("requestedQueryCost") or 0)
        available_points = float(status.get("currentlyAvailable") or 0)
        restore_rate = float(status["restoreRate"])
        return max((needed_points - available_points) / restore_rate, 1.0)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return 1.0


def _gid(kind: str, value) -> str:
    return f"gid://shopify/{kind}/{value}"


def _stock_target(variant: dict | None) -> tuple[tuple[str, str, int] | None, str | None]:
    """The (inventory item gid, location gid, available quantity there) a variant's stock
    is set at, or None and the i18n key of why it cannot be: the variant is gone, Shopify
    does not track it, or it is stocked at no location or at more than one."""
    inventory = (variant or {}).get("inventoryItem")
    if not inventory:
        return None, "connectors.shopify_stock_variant_gone"
    if not inventory.get("tracked"):
        return None, "connectors.shopify_stock_not_tracked"
    levels = (inventory.get("inventoryLevels") or {}).get("nodes") or []
    if not levels:
        return None, "connectors.shopify_stock_no_location"
    if len(levels) > 1:
        return None, "connectors.shopify_stock_many_locations"
    available = [q["quantity"] for q in levels[0].get("quantities") or [] if q.get("name") == "available"]
    if not available:
        raise ValueError("Shopify did not answer the available quantity at the item's location")
    return (inventory["id"], levels[0]["stockedAt"]["id"], int(available[0])), None


def _stocked_at(inventory: dict | None) -> dict:
    """The binding a product read's stock count was read at: the inventory item at its one
    location; empty when it is stocked at none or at more than one."""
    levels = ((inventory or {}).get("inventoryLevels") or {}).get("nodes") or []
    return _binding(inventory["id"], levels[0]["stockedAt"]["id"]) if len(levels) == 1 else {}


def _at(state: dict, binding: dict) -> bool:
    """Whether stock state on a link is at this inventory item and location."""
    return all(state.get(key) == value for key, value in binding.items())


def _binding(inventory_item: str, location: str) -> dict:
    """Where a variant's stock is held in Shopify: its inventory item at one location."""
    return {"inventory_item": inventory_item, "location": location}


def _agreement(binding: dict, available: int) -> dict:
    """The link's stock_agreed: the quantity both sides last held at that binding."""
    return {**binding, "available": available}


def _stock_conflict(store, celerp) -> tuple[str, dict]:
    """The i18n key and figures a variant waits with: Celerp's quantity Shopify cannot hold
    (``store`` None), or a store figure Celerp has not counted."""
    if store is None:
        return "connectors.shopify_stock_fractional", {"celerp": celerp}
    return "connectors.shopify_stock_conflict", {"store": store, "celerp": celerp}


def _figure(quantity) -> str:
    """A quantity as the merchant reads it: whole numbers without a decimal point."""
    return str(int(quantity)) if float(quantity).is_integer() else f"{float(quantity):g}"


def _tail(gid) -> int:
    """The numeric id at the end of a Shopify global id."""
    return int(str(gid).rsplit("/", 1)[-1])


def _search(*, updated_at: datetime | None = None, created_at: datetime | None = None) -> str | None:
    """A Shopify search query on the given lower bounds, or None for everything."""
    terms = [f"{field}:>='{when.isoformat()}'" for field, when in
             (("updated_at", updated_at), ("created_at", created_at)) if when]
    return " AND ".join(terms) or None


def _money_amount(money_set: dict | None, currency: str | None = None):
    """A MoneyBag's shop-money amount; None when it names a currency other than ``currency``,
    the order's, since such a figure proves nothing about the order."""
    money = (money_set or {}).get("shopMoney") or {}
    if currency is not None and money.get("currencyCode") not in (None, currency):
        return None
    return money.get("amount")


def _paid_on(transactions: list[dict] | None) -> str | None:
    """When the shop last took money for the order: its latest successful sale or capture."""
    taken = [t.get("processedAt") for t in transactions or []
             if t.get("kind") in ("SALE", "CAPTURE") and t.get("status") == "SUCCESS" and t.get("processedAt")]
    return max(taken, default=None)


def _product_record(node: dict) -> dict:
    """A GraphQL Product as the REST product record the imports read, its variants apart
    (_variant_record): one that cannot be read leaves the others."""
    images = [m for m in node["media"]["nodes"] if m.get("image")]
    return {
        "id": int(node["legacyResourceId"]), "title": node["title"], "updated_at": node.get("updatedAt"),
        "images": [{"id": _tail(m["id"]), "src": m["image"]["url"], "alt": m["image"].get("altText"),
                    "position": position} for position, m in enumerate(images, 1)],
        "read_at": node.get("readAt"), "variant_nodes": listed(node["variants"], "nodes", "Shopify"),
    }


def _variant_product(product: dict, node: dict) -> RemoteProduct:
    """One GraphQL ProductVariant of ``product`` (_product_record) as a sellable product. A
    tracked variant Shopify gives no quantity for has unknown stock, never none."""
    product_id, variant_id = str(product["id"]), str(int(node["legacyResourceId"]))
    title = node.get("title") or ""
    tracked = bool((node.get("inventoryItem") or {}).get("tracked"))
    return RemoteProduct(
        key=f"{product_id}:{variant_id}", product_id=product_id, variation_id=variant_id,
        sku=(node.get("sku") or "").strip(),
        name=f"{product['title']} - {title}" if title and title.lower() != "default title" else product["title"],
        description=None, price=to_float(node.get("price"), tolerant=True),
        modified=_when(node.get("updatedAt") or product["updated_at"]),
        stock=to_float(node.get("inventoryQuantity"), tolerant=True) if tracked else None,
        stock_at=_stocked_at(node.get("inventoryItem")),
        extra={"inventory_quantity": node.get("inventoryQuantity"),
               "inventory_management": "shopify" if tracked else None,
               "read_at": node.get("readAt") or product["read_at"], "product": product},
    )


def _order_record(node: dict) -> dict:
    """A GraphQL Order as the REST order record the invoice import reads, with the store's own
    settlement figures in shop money (upsert_order_from_shopify decides what they prove)."""
    currency = node.get("currencyCode")
    return {
        "id": int(node["legacyResourceId"]), "name": node.get("name"),
        "financial_status": (node.get("displayFinancialStatus") or "pending").lower(),
        "currency": currency, "total_price": _money_amount(node.get("totalPriceSet")),
        "current_total_price": _money_amount(node.get("currentTotalPriceSet"), currency),
        "total_received": _money_amount(node.get("totalReceivedSet"), currency),
        "total_refunded": _money_amount(node.get("totalRefundedSet"), currency),
        "total_outstanding": _money_amount(node.get("totalOutstandingSet"), currency),
        "cancelled_at": node.get("cancelledAt"), "paid_on": _paid_on(node.get("transactions")),
        "refunds": [{"id": int(r["legacyResourceId"]), "refund_line_items": [
            {"line_item_id": (rl.get("lineItem") or {}).get("id"), "quantity": rl.get("quantity"),
             "restock_type": (rl.get("restockType") or "").lower()}
            for rl in (r.get("refundLineItems") or {}).get("nodes") or []]}
            for r in node.get("refunds") or []],
        "created_at": node.get("createdAt"), "updated_at": node.get("updatedAt"),
        "fulfillment_status": (node.get("displayFulfillmentStatus") or "").lower(),
        "fulfillments": [{"created_at": f.get("createdAt"), "line_items": [
            {"id": (fl.get("lineItem") or {}).get("id"), "quantity": fl.get("quantity")}
            for fl in (f.get("fulfillmentLineItems") or {}).get("nodes") or []]}
            for f in node.get("fulfillments") or [] if f.get("status") == "SUCCESS"],
        "taxes_included": bool(node.get("taxesIncluded")),
        "total_tax": _money_amount(node.get("totalTaxSet"), currency),
        "total_duties": _money_amount(node.get("originalTotalDutiesSet"), currency),
        "total_additional_fees": _money_amount(node.get("originalTotalAdditionalFeesSet"), currency),
        "shipping_lines": [{"title": sl.get("title", ""),
                            "discounted_price": _money_amount(sl.get("discountedPriceSet"), currency),
                            "tax_lines": _tax_lines(sl, currency)}
                           for sl in (node.get("shippingLines") or {}).get("nodes") or []],
        "line_items": [{"id": li.get("id"), "title": li.get("title", ""), "quantity": li.get("quantity"),
                        "product_id": ((li.get("variant") or {}).get("product") or {}).get("legacyResourceId"),
                        "variant_id": (li.get("variant") or {}).get("legacyResourceId"), "sku": li.get("sku"),
                        "price": _money_amount(li.get("originalUnitPriceSet")),
                        "discount_allocations": [{"amount": _money_amount(d.get("allocatedAmountSet"), currency)}
                                                 for d in li.get("discountAllocations") or []],
                        "tax_lines": _tax_lines(li, currency)}
                       for li in node["lineItems"]["nodes"]],
    }


def _tax_lines(node: dict, currency: str | None) -> list[dict]:
    """The taxes a line or a shipping line was charged, as the REST record states them."""
    return [{"price": _money_amount(t.get("priceSet"), currency)} for t in node.get("taxLines") or []]


def _customer_record(node: dict) -> dict:
    """A GraphQL Customer as the REST customer record the contact import reads."""
    return {
        "id": int(node["legacyResourceId"]), "first_name": node.get("firstName"),
        "last_name": node.get("lastName"),
        "email": (node.get("defaultEmailAddress") or {}).get("emailAddress"),
        "phone": (node.get("defaultPhoneNumber") or {}).get("phoneNumber"),
        "addresses": node["addressesV2"]["nodes"],
    }


# How each top-level connection's records are named and read.
_RECORDS = {
    "products": ("Product", "title", _product_record),
    "orders": ("Order", "name", _order_record),
    "customers": ("Customer", "legacyResourceId", _customer_record),
}


# -- Queries -------------------------------------------------------------------

_PAGE_INFO = "pageInfo { hasNextPage endCursor }"
_SHOP_MONEY = "{ shopMoney { amount currencyCode } }"
_TAX_LINES = f"taxLines {{ priceSet {_SHOP_MONEY} }}"


@dataclass(frozen=True)
class _Nested:
    """A connection inside each node, read to its end through node(id)."""
    kind: str
    field: str
    first: int
    selection: str

    def connection(self, after: str = "") -> str:
        return f"{self.field}(first: {self.first}{after}) {{ nodes {{ {self.selection} }} {_PAGE_INFO} }}"

    @property
    def page_query(self) -> str:
        return (f"query($id: ID!, $after: String) {{ node(id: $id) {{ ... on {self.kind} "
                f"{{ {self.connection(', after: $after')} }} }} }}")


@dataclass(frozen=True)
class _Connection:
    """A top-level connection; page sizes keep one page's cost under Shopify's 1000."""
    root: str
    first: int
    selection: str
    nested: tuple[_Nested, ...] = ()
    # Connections inside each entry of a list field of the node (field, connection), read
    # to their end on the entry's own id.
    listed: tuple[tuple[str, _Nested], ...] = ()

    @property
    def query(self) -> str:
        inner = " ".join([self.selection, *(n.connection() for n in self.nested)])
        return (f"query($after: String, $query: String) {{ {self.root}(first: {self.first}, after: $after, "
                f"query: $query) {{ nodes {{ {inner} }} {_PAGE_INFO} }} }}")


_PRODUCTS = _Connection("products", 4, "id legacyResourceId title updatedAt", (
    _Nested("Product", "media", 20, "id ... on MediaImage { image { url altText } }"),
    _Nested("Product", "variants", 100, "id legacyResourceId title sku price updatedAt inventoryQuantity "
                                        "inventoryItem { id tracked inventoryLevels(first: 2) { nodes { "
                                        "stockedAt: location { id } } } }"),
))
_REFUND_LINES = _Nested("Refund", "refundLineItems", 50, "quantity restockType lineItem { id }")
_FULFILLED_LINES = _Nested("Fulfillment", "fulfillmentLineItems", 10, "quantity lineItem { id }")
_ORDERS = _Connection("orders", 3, "id legacyResourceId name displayFinancialStatus currencyCode createdAt "
                                   "updatedAt displayFulfillmentStatus "
                                   "totalPriceSet { shopMoney { amount currencyCode } } "
                                   "currentTotalPriceSet { shopMoney { amount currencyCode } } "
                                   "totalReceivedSet { shopMoney { amount currencyCode } } "
                                   "totalRefundedSet { shopMoney { amount currencyCode } } "
                                   "totalOutstandingSet { shopMoney { amount currencyCode } } "
                                   "cancelledAt transactions(first: 100) { kind status processedAt } "
                                   f"refunds {{ id legacyResourceId {_REFUND_LINES.connection()} }} taxesIncluded "
                                   f"fulfillments(first: 10) {{ id createdAt status {_FULFILLED_LINES.connection()} }} "
                                   f"totalTaxSet {_SHOP_MONEY} originalTotalDutiesSet {_SHOP_MONEY} "
                                   f"originalTotalAdditionalFeesSet {_SHOP_MONEY}", (
    _Nested("Order", "lineItems", 50, f"id title quantity sku "
                                      f"variant {{ legacyResourceId product {{ legacyResourceId }} }} originalUnitPriceSet {_SHOP_MONEY} "
                                      f"discountAllocations {{ allocatedAmountSet {_SHOP_MONEY} }} {_TAX_LINES}"),
    _Nested("Order", "shippingLines", 10, f"title discountedPriceSet {_SHOP_MONEY} {_TAX_LINES}"),
), listed=(("refunds", _REFUND_LINES), ("fulfillments", _FULFILLED_LINES)))
_CUSTOMERS = _Connection("customers", 50, "id legacyResourceId firstName lastName "
                                          "defaultEmailAddress { emailAddress } defaultPhoneNumber { phoneNumber }", (
    _Nested("Customer", "addressesV2", 1, "phone city country"),
))

_STOCK_BATCH = 50
_STOCK_TARGETS = """query($ids: [ID!]!) {
  nodes(ids: $ids) { ... on ProductVariant { id inventoryItem { id tracked inventoryLevels(first: 2) { nodes {
    stockedAt: location { id } quantities(names: ["available"]) { name quantity } } } } } }
}"""
# Admin API 2026-10: changeFromQuantity on every quantity and the @idempotent key are required.
_SET_QUANTITIES = """mutation($input: InventorySetQuantitiesInput!, $idempotencyKey: String!) {
  inventorySetQuantities(input: $input) @idempotent(key: $idempotencyKey) {
    inventoryAdjustmentGroup { id } userErrors { code field message } }
}"""
_STALE = "CHANGE_FROM_QUANTITY_STALE"
_STOCK_SET = "set"  # _stock_step's outcome when Shopify set the quantity
_STOCK_LIMIT = 1_000_000_000  # the largest quantity Shopify holds at a location
_PRODUCT_UPDATE = """mutation($product: ProductUpdateInput!) {
  productUpdate(product: $product) { product { id } userErrors { field message } }
}"""
_VARIANT_PRICES = """mutation($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkUpdate(productId: $productId, variants: $variants) { userErrors { field message } }
}"""
_PRODUCT_SHAPE = """query($id: ID!) { product(id: $id) { hasOnlyDefaultVariant } }"""
# Admin API 2026-10: a file made from a link is processed later (fileStatus); it is added
# to a product, or taken off one, by fileUpdate's references, which leaves every other
# media of the product as it is.
_FILE_CREATE = """mutation($input: [FileCreateInput!]!) {
  fileCreate(files: $input) { made: files { id fileStatus fileErrors { message } } userErrors { field message code } }
}"""
_FILE_FIND = """query($query: String!) {
  found: files(first: 1, query: $query) { nodes { id fileStatus fileErrors { message } } }
}"""
_FILE_STATUS = """query($id: ID!) {
  node(id: $id) { ... on MediaImage { id fileStatus fileErrors { message } } }
}"""
_FILE_REFERENCES = """mutation($input: [FileUpdateInput!]!) {
  fileUpdate(files: $input) { userErrors { field message code } }
}"""
_NOT_READY = "NON_READY_STATE"
_NO_FILE = "FILE_DOES_NOT_EXIST"
