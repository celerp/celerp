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

API version: 2024-01 (stable)
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import httpx

from celerp.connectors.http import RateLimitedClient, raise_for_store_status
from celerp.connectors.execution import stored_line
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
)
import celerp.connectors.upsert as _upsert
from ui.i18n import t
from celerp.modules.boundary import needs_modules
from celerp.services.money import to_float

log = logging.getLogger(__name__)

_API_VERSION = "2024-01"
_PAGE_LIMIT = 250  # Shopify max per page


def _when(value) -> datetime | None:
    """A Shopify ISO timestamp as a datetime, or None."""
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def _base_url(ctx: ConnectorContext) -> str:
    if not ctx.store_handle:
        raise ValueError("ConnectorContext.store_handle is required for Shopify")
    handle = ctx.store_handle.removesuffix(".myshopify.com")
    return f"https://{handle}.myshopify.com/admin/api/{_API_VERSION}"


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

    # -- Internal helpers ------------------------------------------------------

    async def _paginate(self, ctx: ConnectorContext, path: str, key: str, params: dict | None = None) -> list[dict[str, Any]]:
        """Fetch all pages for a resource using cursor-based pagination."""
        results: list[dict[str, Any]] = []
        base_params: dict | None = {"limit": _PAGE_LIMIT, **(params or {})}
        url = f"{_base_url(ctx)}{path}"
        async with RateLimitedClient(require_execution=True) as client:
            while url:
                resp = await client.get(url, headers=_headers(ctx), params=base_params)
                resp.raise_for_status()
                data = resp.json()
                results.extend(data.get(key, []))
                url = _next_page_url(resp.headers.get("Link", ""), _base_url(ctx))
                base_params = None  # subsequent pages use the full URL from Link header
        return results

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
        products = await self._paginate(
            ctx, "/products.json", "products",
            params={"updated_at_min": since.isoformat()} if since else None)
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
        orders = await self._paginate(ctx, "/orders.json", "orders", params={
            "status": "any", "created_at_min": orders_from.isoformat(),
            "fields": "id,name,financial_status,created_at,total_price,currency",
        })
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
          order.email / billing_address -> contact lookup/create
          line_items                  -> doc line items
          financial_status            -> doc status (paid -> closed, pending -> open)
          order.id                    -> idempotency_key
        """
        result = SyncResult(entity=SyncEntity.ORDERS)
        errors: list[str] = []

        try:
            params: dict = {"status": "any"}
            if since:
                params["updated_at_min"] = since.isoformat()
            if orders_from:
                params["created_at_min"] = orders_from.isoformat()
            orders = await self._paginate(ctx, "/orders.json", "orders", params=params)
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
            customers = await self._paginate(ctx, "/customers.json", "customers", params={"updated_at_min": since.isoformat()} if since else None)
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
        pull — stock arrives via product variants)."""
        result = SyncResult(entity=SyncEntity.INVENTORY, direction=SyncDirection.OUTBOUND)
        errors: list[str] = []

        try:
            items = await _upsert.list_items_with_external_id(ctx.company_id, platform="shopify")
        except Exception as exc:
            result.errors = [stored_line(exc, self.name, "Failed to load inventory")]
            return result

        async with RateLimitedClient(require_execution=True) as client:
            for item in items:
                variant_id = item.get("shopify_variant_id")
                location_id = item.get("shopify_location_id")
                if not variant_id or not location_id:
                    result.skipped += 1
                    continue
                try:
                    resp = await client.post(
                        f"{_base_url(ctx)}/inventory_levels/set.json",
                        headers=_headers(ctx),
                        json={
                            "location_id": location_id,
                            "inventory_item_id": variant_id,
                            "available": int(item.get("quantity", 0)),
                        },
                    )
                    resp.raise_for_status()
                    result.updated += 1
                except Exception as exc:
                    errors.append(stored_line(exc, self.name, f"Item {item.get('sku')}"))

        result.errors = errors or None
        log.info(
            "shopify.sync_inventory_out company=%s updated=%d skipped=%d errors=%d",
            ctx.company_id, result.updated, result.skipped, len(errors),
        )
        return result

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
                url = f"{_base_url(ctx)}/products/{product_id}.json"
                label = item.get("name") or item.get("sku")
                fields: dict = {}
                if item.get("name"):
                    fields["title"] = item["name"]
                if item.get("description"):
                    fields["body_html"] = item["description"]
                if item.get("sale_price") is not None:
                    fields["variants"] = [{"price": str(item["sale_price"])}]
                try:
                    _raise_for_status(await client.put(url, headers=_headers(ctx), json={"product": fields}))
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
                try:
                    resp = await client.put(url, headers=_headers(ctx),
                                            json={"product": {"id": int(product_id), "images": images}})
                    _raise_for_status(resp)
                except Exception as exc:
                    attention.append({"id": str(product_id), "label": label, "kind": "image",
                                      "reason": t("connectors.attention_image_refused",
                                                  service=self.display_name, detail=exc)})
                    continue
                image_ids = [f["id"] for f in product_image_files(item.get("files") or [])]
                returned = (resp.json().get("product") or {}).get("images") or []
                media_ids = {**(link.get("media_ids") or {}),
                             **{fid: str(img["id"]) for fid, img in zip(image_ids, returned) if img.get("id")}}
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
    return str(errors) if errors else None


# -- Pagination helper ---------------------------------------------------------

def _next_page_url(link_header: str, base_url: str) -> str | None:
    """The next page named by Shopify's Link header, or None on the last page. The store's
    token goes with it, so a link that leaves the store's admin API over https (another
    scheme, host or path) is refused before anything is sent."""
    from urllib.parse import urlsplit

    for part in link_header.split(","):
        part = part.strip()
        if 'rel="next"' in part:
            url = part.split(";")[0].strip().strip("<>")
            link, base = urlsplit(url), urlsplit(base_url)
            if (link.scheme, link.netloc) != ("https", base.netloc) or not link.path.startswith("/admin/api/"):
                raise ValueError(f"Shopify named a next page outside the store's admin API: {url}")
            return url
    return None
