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
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from celerp.connectors.http import RateLimitedClient, raise_for_store_status
from celerp.connectors.execution import ExecutionRefused, store_context, stored_line
from celerp.connectors.images import pull_store_files, retry_unpulled_files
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
    follow_pages,
)
import celerp.connectors.upsert as _upsert
from celerp.accounting_roles import Refused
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


def shop_key(handle: str | None) -> str:
    """A Shopify store handle or shop domain in one form for comparison (no scheme, no
    trailing slash, no .myshopify.com suffix), so a stored handle and a webhook's or
    privacy request's shop compare equal whichever form each was given in."""
    s = (handle or "").strip().lower()
    for pre in ("https://", "http://"):
        s = s.removeprefix(pre)
    return s.rstrip("/").removesuffix(".myshopify.com")


def _next_page(connection: dict, variables: dict) -> dict | None:
    """The variables that read the page after *connection*, or None after its last page."""
    info = connection["pageInfo"]
    return {**variables, "after": info["endCursor"]} if info.get("hasNextPage") else None
_THROTTLE_RETRIES = 5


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
                raise ValueError(f"Shopify refused the request: {_shopify_reason(body)}")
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
        connection read to its end."""
        async with RateLimitedClient(require_execution=True) as client:
            async def ask(variables: dict) -> tuple[list, dict | None]:
                page = (await self._graphql(ctx, client, conn.query, variables))[conn.root]
                for node in page["nodes"]:
                    for nested in conn.nested:
                        await self._read_rest_of(ctx, client, node, nested)
                return page["nodes"], _next_page(page, variables)

            return await follow_pages(ask, {"after": None, "query": search})

    async def _read_rest_of(self, ctx: ConnectorContext, client: RateLimitedClient, node: dict,
                            nested: "_Nested") -> None:
        inner = node[nested.field]

        async def ask(variables: dict) -> tuple[list, dict | None]:
            more = ((await self._graphql(ctx, client, nested.page_query, variables)).get("node") or {})[nested.field]
            return more["nodes"], _next_page(more, variables)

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
    ) -> SyncResult:
        """
        Pull Shopify products into Celerp catalog product anchors (one per variant).

        Mapping:
          product.title + variant.title -> item.name
          variant.sku                   -> item.sku  (a variant without one waits on a person)
          variant.price                 -> item.sale_price
          variant.inventory_quantity    -> item.quantity (seeded once, for tracked variants)
          product.id + variant.id       -> the item's Shopify link

        A first sync (``first_sync``) reads every product and follows its choices.
        """
        result = SyncResult(entity=SyncEntity.PRODUCTS)
        errors: list[str] = []
        pending: dict[str, dict] = {}
        processed: set[str] = set()
        if first_sync is not None:
            since = None

        try:
            products = await self._store_products(ctx, since)
        except (httpx.HTTPStatusError, ValueError) as exc:
            result.errors = [stored_line(exc, self.name, "Shopify API error")]
            return result

        for remote in products:
            processed.add(remote.key)
            entity_id = await _upsert.import_store_product(
                ctx, self, key=remote.key, label=remote.name, result=result, pending=pending,
                first_sync=first_sync, errors=errors,
                product_id=remote.product_id,
                variation_id=remote.variation_id,
                sku=remote.sku,
                name=remote.name,
                sale_price=remote.price,
                quantity=float(remote.extra["inventory_quantity"] or 0),
                seed_quantity=remote.extra["inventory_management"] == "shopify",
            )
            if entity_id is None:
                continue
            await pull_store_files(
                ctx, self, key=remote.key, label=remote.name, entity_id=entity_id,
                files=self._product_files(remote.extra["product"]), pending=pending, processed=processed,
                operation=first_sync and first_sync.operation)
        await retry_unpulled_files(ctx, self, attention, pending, processed)

        result.errors = errors or None
        result.attention = _upsert.carried_attention(attention, pending, processed)
        log.info(
            "shopify.sync_products company=%s created=%d skipped=%d errors=%d",
            ctx.company_id, result.created, result.skipped, len(errors),
        )
        return result

    async def _store_products(self, ctx: ConnectorContext, since: datetime | None) -> list[RemoteProduct]:
        """Every variant the store returns, each a sellable product of its own."""
        products = [_product_record(node) for node in await self._read_all(
            ctx, _PRODUCTS, _search(updated_at=since))]
        out: list[RemoteProduct] = []
        for product in products:
            for variant in product.get("variants", []):
                variant_title = variant.get("title", "")
                name = product["title"]
                if variant_title and variant_title.lower() != "default title":
                    name = f"{name} - {variant_title}"
                out.append(RemoteProduct(
                    key=f"{product['id']}:{variant['id']}", product_id=str(product["id"]),
                    variation_id=str(variant["id"]), sku=(variant.get("sku") or "").strip(),
                    name=name, description=None, price=to_float(variant.get("price"), tolerant=True),
                    modified=_when(variant.get("updated_at") or product.get("updated_at")),
                    stock=(float(variant.get("inventory_quantity") or 0)
                           if variant.get("inventory_management") == "shopify" else None),
                    extra={"inventory_quantity": variant.get("inventory_quantity"),
                           "inventory_management": variant.get("inventory_management"),
                           "product": product},
                ))
        return out

    async def preview_products(self, ctx: ConnectorContext) -> list[RemoteProduct]:
        return await self._store_products(ctx, None)

    async def preview_orders(self, ctx: ConnectorContext, orders_from: datetime) -> list[RemoteOrder]:
        orders = [_order_record(node) for node in await self._read_all(
            ctx, _ORDERS, _search(created_at=orders_from))]
        return [RemoteOrder(
            id=str(o["id"]), number=str(o.get("name") or o["id"]),
            status=str(o.get("financial_status") or ""), created=_when(o.get("created_at")),
            total=to_float(o.get("total_price"), tolerant=True), currency=o.get("currency"), posts=False,
        ) for o in orders]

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
          line_items                  -> doc line items
          financial_status            -> doc status (paid -> closed, pending -> open)
          order.id                    -> idempotency_key
        No customer details are read, so an imported invoice names no one.
        """
        result = SyncResult(entity=SyncEntity.ORDERS)
        errors: list[str] = []

        try:
            orders = [_order_record(node) for node in await self._read_all(
                ctx, _ORDERS, _search(updated_at=since, created_at=orders_from))]
        except (httpx.HTTPStatusError, ValueError) as exc:
            result.errors = [stored_line(exc, self.name, "Shopify API error")]
            return result

        refused: dict[str, Any] = {}
        pending: dict[str, dict] = {}
        processed: set[str] = set()
        for order in orders:
            processed.add(str(order["id"]))
            try:
                result.record(await _upsert.upsert_order_from_shopify(ctx.company_id, order, first_sync))
            except GovernedChange as change:
                _upsert.hold_issued_change(
                    pending, attention, str(order["id"]), str(order.get("name") or order["id"]), change)
            except IssueRefused as exc:
                # Kept as a draft: listed below with the refusal, and issued by a later run.
                refused[str(order["id"])] = exc.detail
            except Exception as exc:
                msg = f"Order {order.get('name')}: {exc}"
                log.warning("shopify.sync_orders error: %s", msg)
                errors.append(msg)

        result.errors = errors or None
        result.attention = await _upsert.invoices_awaiting_issue(
            ctx.company_id, self.name, refused
        ) + await _upsert.issued_change_attention(ctx.company_id, self, attention, pending, processed)
        log.info(
            "shopify.sync_orders company=%s created=%d skipped=%d",
            ctx.company_id, result.created, result.skipped,
        )
        return result

    # -- Contacts --------------------------------------------------------------

    @needs_modules("celerp-contacts")
    async def sync_contacts(self, ctx: ConnectorContext, since: datetime | None = None) -> SyncResult:
        """Pull Shopify customers -> Celerp CRM contacts."""
        result = SyncResult(entity=SyncEntity.CONTACTS)
        errors: list[str] = []

        try:
            customers = [_customer_record(node) for node in await self._read_all(
                ctx, _CUSTOMERS, _search(updated_at=since))]
        except (httpx.HTTPStatusError, ValueError) as exc:
            result.errors = [stored_line(exc, self.name, "Shopify API error")]
            return result

        for customer in customers:
            try:
                result.record(await _upsert.upsert_contact_from_shopify(ctx.company_id, customer))
            except Exception as exc:
                errors.append(stored_line(exc, self.name, f"Customer {customer.get('id')}"))

        result.errors = errors or None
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
        with its reason. The set is compare-and-set against the quantity just read (the
        Admin API 2026-10 contract of inventorySetQuantities, see _set_stock)."""
        result = SyncResult(entity=SyncEntity.INVENTORY, direction=SyncDirection.OUTBOUND)
        errors: list[str] = []
        attention: list[dict] = []

        try:
            items = await _upsert.list_items_with_external_id(ctx.company_id, platform="shopify")
        except Exception as exc:
            result.errors = [stored_line(exc, self.name, "Failed to load inventory")]
            result.attention = attention
            return result

        def skip(item: dict, reason: str) -> None:
            result.skipped += 1
            attention.append({"id": str(item.get("entity_id") or ""), "label": item.get("name") or item.get("sku") or "",
                              "kind": "stock", "reason": t(reason, service=self.display_name)})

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
                        if not reason:
                            reason = await self._set_stock(ctx, client, item, target)
                    except Exception as exc:
                        errors.append(stored_line(exc, self.name, f"Item {item.get('sku')}"))
                        continue
                    if reason:
                        skip(item, reason)
                    else:
                        result.updated += 1

        result.errors = errors or None
        result.attention = attention
        log.info(
            "shopify.sync_inventory_out company=%s updated=%d skipped=%d errors=%d",
            ctx.company_id, result.updated, result.skipped, len(errors),
        )
        return result

    async def _set_stock(self, ctx: ConnectorContext, client: RateLimitedClient, item: dict,
                         target: tuple[str, str, int]) -> str | None:
        """Set one item's quantity at its one location, compare-and-set against the
        quantity read there (changeFromQuantity). Each set is minted its own @idempotent key
        when it is decided: Shopify runs a set once per key, so a resend of that request (a
        throttled answer, a token fetched again) is run once, and a later set with the same
        numbers is a new set Shopify runs. A store quantity that moved since the read (a
        sale) is read again once and set again once; a second move is never overwritten:
        the i18n key of the stock conflict is returned for the attention list. A refusal of
        any other kind raises with Shopify's words."""
        quantity = int(item.get("quantity", 0))
        for attempt in range(2):
            inventory_item, location, available = target
            data = await self._graphql(ctx, client, _SET_QUANTITIES, {
                "input": {"name": "available", "reason": "correction", "quantities": [{
                    "inventoryItemId": inventory_item, "locationId": location,
                    "quantity": quantity, "changeFromQuantity": available}]},
                "idempotencyKey": uuid.uuid4().hex})
            errors = (data["inventorySetQuantities"] or {}).get("userErrors") or []
            if not errors:
                return None
            if attempt or any(e.get("code") != _STALE for e in errors):
                break
            nodes = (await self._graphql(ctx, client, _STOCK_TARGETS, {
                "ids": [_gid("ProductVariant", item["shopify_variant_id"])]})).get("nodes") or [None]
            target, reason = _stock_target(nodes[0])
            if reason:
                return reason
        if all(e.get("code") == _STALE for e in errors):
            return "connectors.shopify_stock_conflict"
        raise ValueError(_user_errors(data["inventorySetQuantities"]))

    # -- Outbound: Products push -----------------------------------------------

    @needs_modules("celerp-inventory")
    async def sync_products_out(self, ctx: ConnectorContext) -> SyncResult:
        """Push Celerp item updates -> Shopify products. Images go in a request of their
        own after the fields, by Shopify's own id when Shopify holds them and by a
        short-lived public link otherwise, so an image Shopify refuses (or one whose
        link it cannot fetch) never holds back the fields; it waits on a person with
        Shopify's reason. The ids Shopify returns are recorded on the link, so the next
        run sends ids and never uploads an image again."""
        from celerp.connectors.images import product_image_files, store_images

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
                fields: dict = {"id": product_gid}
                if item.get("name"):
                    fields["title"] = item["name"]
                if item.get("description"):
                    fields["descriptionHtml"] = item["description"]
                try:
                    data = await self._graphql(ctx, client, _PRODUCT_UPDATE, {"product": fields})
                    if refused := _user_errors(data["productUpdate"]):
                        raise ValueError(refused)
                    if item.get("sale_price") is not None and item.get("shopify_variant_id"):
                        data = await self._graphql(ctx, client, _VARIANT_PRICES, {
                            "productId": product_gid,
                            "variants": [{"id": _gid("ProductVariant", item["shopify_variant_id"]),
                                          "price": str(item["sale_price"])}]})
                        if refused := _user_errors(data["productVariantsBulkUpdate"]):
                            raise ValueError(refused)
                except Exception as exc:
                    errors.append(stored_line(exc, self.name, f"Product {product_id}"))
                    continue
                result.updated += 1

                link = dict(item.get("external_link") or {})
                images, unsent = await store_images(ctx, self.name, self.display_name, item.get("files") or [], link)
                if unsent:
                    attention.append({"id": str(product_id), "label": label, "kind": "image", "reason": unsent})
                    continue
                if not images:
                    continue  # an item with no images of its own never clears Shopify's
                files = [{"id": _gid("MediaImage", image["id"])} if "id" in image
                         else {"originalSource": image["src"], "contentType": "IMAGE"} for image in images]
                try:
                    data = await self._graphql(ctx, client, _PRODUCT_FILES,
                                               {"input": {"id": product_gid, "files": files}})
                    if refused := _user_errors(data["productSet"]):
                        raise ValueError(refused)
                except Exception as exc:
                    attention.append({"id": str(product_id), "label": label, "kind": "image",
                                      "reason": t("connectors.attention_image_refused",
                                                  service=self.display_name, detail=exc)})
                    continue
                image_ids = [f["id"] for f in product_image_files(item.get("files") or [])]
                returned = (((data["productSet"].get("product") or {}).get("media") or {}).get("nodes")) or []
                media_ids = {**(link.get("media_ids") or {}),
                             **{fid: str(_tail(m["id"])) for fid, m in zip(image_ids, returned) if m.get("id")}}
                try:
                    await _upsert.record_link_push(ctx, self.name, item, link, {"media_ids": media_ids})
                except Exception as exc:
                    errors.append(stored_line(exc, self.name, f"Product {product_id}"))

        result.errors = errors or None
        result.attention = attention
        log.info(
            "shopify.sync_products_out company=%s updated=%d skipped=%d errors=%d",
            ctx.company_id, result.updated, result.skipped, len(errors),
        )
        return result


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


def _throttle_wait(body) -> float | None:
    """Seconds until Shopify's cost bucket holds a throttled request's cost, or None when
    the request was not throttled."""
    errors = body.get("errors") if isinstance(body, dict) else None
    if not isinstance(errors, list) or not any(
            isinstance(e, dict) and (e.get("extensions") or {}).get("code") == "THROTTLED" for e in errors):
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


def _tail(gid) -> int:
    """The numeric id at the end of a Shopify global id."""
    return int(str(gid).rsplit("/", 1)[-1])


def _search(*, updated_at: datetime | None = None, created_at: datetime | None = None) -> str | None:
    """A Shopify search query on the given lower bounds, or None for everything."""
    terms = [f"{field}:>='{when.isoformat()}'" for field, when in
             (("updated_at", updated_at), ("created_at", created_at)) if when]
    return " AND ".join(terms) or None


def _money_amount(money_set: dict | None):
    return ((money_set or {}).get("shopMoney") or {}).get("amount")


def _product_record(node: dict) -> dict:
    """A GraphQL Product as the REST product record the imports read."""
    images = [m for m in node["media"]["nodes"] if m.get("image")]
    return {
        "id": int(node["legacyResourceId"]), "title": node["title"], "updated_at": node.get("updatedAt"),
        "images": [{"id": _tail(m["id"]), "src": m["image"]["url"], "alt": m["image"].get("altText"),
                    "position": position} for position, m in enumerate(images, 1)],
        "variants": [{
            "id": int(v["legacyResourceId"]), "title": v.get("title", ""), "sku": v.get("sku"),
            "price": v.get("price"), "updated_at": v.get("updatedAt"),
            "inventory_quantity": v.get("inventoryQuantity"),
            "inventory_management": "shopify" if (v.get("inventoryItem") or {}).get("tracked") else None,
        } for v in node["variants"]["nodes"]],
    }


def _order_record(node: dict) -> dict:
    """A GraphQL Order as the REST order record the invoice import reads."""
    return {
        "id": int(node["legacyResourceId"]), "name": node.get("name"),
        "financial_status": (node.get("displayFinancialStatus") or "pending").lower(),
        "currency": node.get("currencyCode"), "total_price": _money_amount(node.get("totalPriceSet")),
        "total_outstanding": _money_amount(node.get("totalOutstandingSet")),
        "refunds": [{"id": int(r["legacyResourceId"])} for r in node.get("refunds") or []],
        "created_at": node.get("createdAt"),
        "line_items": [{"title": li.get("title", ""), "quantity": li.get("quantity"),
                        "price": _money_amount(li.get("originalUnitPriceSet"))}
                       for li in node["lineItems"]["nodes"]],
    }


def _customer_record(node: dict) -> dict:
    """A GraphQL Customer as the REST customer record the contact import reads."""
    return {
        "id": int(node["legacyResourceId"]), "first_name": node.get("firstName"),
        "last_name": node.get("lastName"),
        "email": (node.get("defaultEmailAddress") or {}).get("emailAddress"),
        "phone": (node.get("defaultPhoneNumber") or {}).get("phoneNumber"),
        "addresses": node["addressesV2"]["nodes"],
    }


# -- Queries -------------------------------------------------------------------

_PAGE_INFO = "pageInfo { hasNextPage endCursor }"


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

    @property
    def query(self) -> str:
        inner = " ".join([self.selection, *(n.connection() for n in self.nested)])
        return (f"query($after: String, $query: String) {{ {self.root}(first: {self.first}, after: $after, "
                f"query: $query) {{ nodes {{ {inner} }} {_PAGE_INFO} }} }}")


_PRODUCTS = _Connection("products", 4, "id legacyResourceId title updatedAt", (
    _Nested("Product", "media", 20, "id ... on MediaImage { image { url altText } }"),
    _Nested("Product", "variants", 100, "id legacyResourceId title sku price updatedAt inventoryQuantity "
                                        "inventoryItem { id tracked }"),
))
_ORDERS = _Connection("orders", 5, "id legacyResourceId name displayFinancialStatus currencyCode createdAt "
                                   "totalPriceSet { shopMoney { amount currencyCode } } "
                                   "totalOutstandingSet { shopMoney { amount currencyCode } } "
                                   "refunds { legacyResourceId }", (
    _Nested("Order", "lineItems", 50, "title quantity originalUnitPriceSet { shopMoney { amount currencyCode } }"),
))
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
_PRODUCT_UPDATE = """mutation($product: ProductUpdateInput!) {
  productUpdate(product: $product) { product { id } userErrors { field message } }
}"""
_VARIANT_PRICES = """mutation($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkUpdate(productId: $productId, variants: $variants) { userErrors { field message } }
}"""
_PRODUCT_FILES = """mutation($input: ProductSetInput!) {
  productSet(input: $input) { product { id media(first: 250) { nodes { id } } } userErrors { field message } }
}"""
