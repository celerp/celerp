# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The first sync's preview: what starting it would do, read from both sides without
writing to either.

A connector reads its platform's products and orders (ConnectorBase.preview_products,
preview_orders); this module lays them against the company's catalog the way the first
sync will: products that match by SKU and how their values differ, products new to
Celerp, products with no SKU, Celerp products the store does not have, the store stock the
stock push would change, and the orders from the chosen date with what importing them
does to the books.
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import date, datetime, time

from celerp.connectors.base import (
    ConnectorBase,
    ConnectorContext,
    SyncDirection,
    entity_allowed,
    flow_direction,
    validate_directions,
)
from celerp.modules.boundary import needs_modules
from celerp.services.field_fingerprints import fingerprint, outgoing_fields
from ui.i18n import t


@dataclass
class FirstSyncPreview:
    directions: dict
    orders_from: date  # the day the person reviewed, which Start saves
    store: str | None = None  # the store it was read from, which Start binds (bind_reviewed_store)
    # Each list is newest first by when the platform (or Celerp) last changed it.
    matches: list[dict] = field(default_factory=list)     # store products Celerp has by SKU
    new: list[dict] = field(default_factory=list)         # store products new to Celerp
    no_sku: list[dict] = field(default_factory=list)      # store products that cannot import
    problems: list[dict] = field(default_factory=list)    # store products that cannot link
    to_publish: list[dict] = field(default_factory=list)  # Celerp products the store lacks
    orders: list[dict] = field(default_factory=list)
    unread: list[dict] = field(default_factory=list)      # records the lists above leave out, and why
    posting_orders: int = 0
    order_effect: str = ""
    start_notice: str = ""  # why the first day is later than the day picked, when it is
    stock_changes: int = 0  # matches whose store stock the first sync sets to Celerp's
    # What the directions read, walked over entity_flows: the lists above the first sync
    # fills (in that order), each record that is on whose imports no list counts before
    # they run, and each record that is on but only sends to the platform. All three
    # empty: the directions do nothing.
    tables: tuple[str, ...] = ()
    uncounted: tuple[str, ...] = ()
    sent: tuple[str, ...] = ()
    new_created: bool = False  # the products new to Celerp are created, not left out
    # The receipt Start must hand back: a digest of every row above, with the connection
    # and store it was read from (_version).
    version: str = ""

    @property
    def reviewed(self) -> dict[str, str | None]:
        """Each store product the person reviewed: the item it links to, None when the
        first sync creates it."""
        return {**{r["key"]: None for r in self.new}, **{r["key"]: r["entity_id"] for r in self.matches}}

    @property
    def reviewed_stock(self) -> dict[str, float]:
        """Each linked item whose store count the person saw beside Celerp's different one: the
        store figure they reviewed and where the store held it (the row's stock_change). Once
        the item sends its stock, the push sets Celerp's count over that figure only, and only
        where it was read."""
        return {r["entity_id"]: r["stock_change"] for r in self.matches if r.get("stock_change")}


def _apart(rows: list, preview: FirstSyncPreview) -> list:
    """The records a connector's preview read; those it left out go on ``preview.unread``."""
    from celerp.connectors.upsert import UnreadRecord

    preview.unread += [row.entry for row in rows if isinstance(row, UnreadRecord)]
    return [row for row in rows if not isinstance(row, UnreadRecord)]


def _newest_first(rows: list[dict], key: str = "modified") -> list[dict]:
    return sorted(rows, key=lambda r: (r.get(key) is not None, r.get(key) or 0), reverse=True)


def _differences(state: dict, images: list[dict], remote, *, goes_out: bool) -> dict:
    """Each product field whose value in Celerp, as a store is sent it, is not the store's:
    (Celerp's, the store's). While products go out (``goes_out``), a value the store has none
    for, or none was read, is among them with None for the store's; so are the names of the
    item's ``images``."""
    ours = {**outgoing_fields(state), "images": ", ".join(f.get("filename") or f["id"] for f in images)}
    remote_values = {"sku": remote.sku, "name": remote.name, "description": remote.description,
                     "sale_price": remote.price}
    return {
        key: (value, remote_values.get(key)) for key, value in ours.items()
        if (goes_out and value not in (None, "") if remote_values.get(key) is None
            else fingerprint(value) != fingerprint(remote_values[key]))
    }


def _version(connector: ConnectorBase, ctx: ConnectorContext, config_id: int, preview: FirstSyncPreview) -> str:
    """The preview's receipt: the same choices, connection, store and rows give the same
    digest, and any change to one of them gives another. It reads every field of every row
    of every list the preview shows, whatever order they are listed in; the counts and the
    sentence about the books follow from those rows."""
    import hashlib
    import json

    facts = {
        "connector": connector.name, "config": config_id, "store": ctx.store_handle,
        "directions": preview.directions, "orders_from": preview.orders_from.isoformat(),
        **{name: sorted(json.dumps(row, sort_keys=True, default=str) for row in getattr(preview, name))
           for name in _LISTS},
    }
    return hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()


_LISTS = tuple(f.name for f in fields(FirstSyncPreview) if f.default_factory is list)
# The lists each sync fills, so a record is counted by the rows its syncs show. Linking
# products (the matches, new, no-SKU and problem lists) runs whenever products are on.
_SYNC_LISTS = {"products": ("matches", "new", "no_sku", "problems"), "products_out": ("to_publish",),
               "orders": ("orders",)}


def order_effect(posting: int, total: int, service: str) -> str:
    """What the first sync does to the books with the orders it imports: issued as invoices
    when any posts, else recorded; one order is counted in the singular."""
    if posting:
        return t("connectors.preview_orders_post" + ("_one" if posting == 1 else ""), n=posting, service=service)
    return t("connectors.preview_orders_record" + ("_one" if total == 1 else ""), n=total, service=service)

def _status_key(connector: ConnectorBase, status: str) -> str | None:
    """The key of the label an order's status reads by, or None for a status the
    connector does not name (a store's own custom status)."""
    label = connector.order_statuses.get(status)
    return f"connectors.order_status_{label}" if label else None


async def orders_start_day(session, company_id, orders_from: date | None, *,
                           not_before: datetime | None) -> date | None:
    """The first day a connection's first import reads, the same for its preview and its
    Start: the day ``orders_from`` the person picked, but never on or before the company's
    opening balance date, whose balances already hold what happened up to it, so a settled
    amount is counted once, in the opening figure or as a record, and never on or before the
    day of ``not_before`` (floor_day). None when none is set.
    Imports after the first keep the day Start saved (import_start)."""
    from datetime import timedelta

    import sqlalchemy as sa

    from celerp.models.company import Company

    settings = await session.scalar(sa.select(Company.settings).where(Company.id == company_id)) or {}
    opening = settings.get("opening_balance_date")
    days = [d for d in (orders_from, opening and date.fromisoformat(opening) + timedelta(days=1),
                        await floor_day(session, company_id, not_before)) if d]
    return max(days) if days else None


async def floor_day(session, company_id, not_before: datetime | None) -> date | None:
    """The first whole day of the company's business time zone after the instant
    ``not_before`` (the relay context's import_not_before: before it the account held money
    of another company, which reaches this one only inside the balance carried). None for none."""
    from datetime import timedelta

    from celerp.services.business_time import company_timezone

    if not_before is None:
        return None
    return not_before.astimezone(await company_timezone(session, company_id)).date() + timedelta(days=1)


async def day_start(session, company_id, day: date | None) -> datetime | None:
    """Midnight starting ``day`` in the company's business time zone at the time of the
    request, so the day stays the one the person picked when the zone changes. None for no day."""
    from celerp.services.business_time import company_timezone

    return day and datetime.combine(day, time(), tzinfo=await company_timezone(session, company_id))


async def settled_from(session, company_id, start: datetime | None) -> datetime | None:
    """The instant from which an amount Stripe settles is a record of its own rather than part of
    the opening figure: the import start ``start`` (import_start), or the end of the company's
    opening balance date when that is later (a date set after the connection imported). The
    opening figure is Stripe's balance at this instant, so each settled amount is counted once.
    None when neither bounds it."""
    from datetime import timedelta

    import sqlalchemy as sa

    from celerp.models.company import Company

    settings = await session.scalar(sa.select(Company.settings).where(Company.id == company_id)) or {}
    opening = settings.get("opening_balance_date")
    cut = opening and await day_start(session, company_id, date.fromisoformat(opening) + timedelta(days=1))
    return max(t for t in (start, cut) if t) if start or cut else None


async def import_start(session, company_id, config, *, not_before: datetime | None) -> datetime | None:
    """The earliest order time the connection ``config`` reads, None for no lower bound. Its
    first import fixes the day: Start saves orders_start_day of the day picked as
    ``config.orders_from``, and every import after keeps that day, whatever later happens to
    the opening balance date, so the records the connection already took keep getting their
    updates. Only a connection whose first import has not started (or no connection yet)
    takes orders_start_day now. A connection with no first-sync record keeps its saved day.
    Every import starts after ``not_before`` (floor_day), whenever it began: what the account
    held before then is not this company's to import."""
    picked = config.orders_from if config is not None else None
    if config is not None and config.first_sync_state != "pending":
        floor = await floor_day(session, company_id, not_before)
        return await day_start(session, company_id, max(d for d in (picked, floor) if d) if picked or floor else None)
    return await day_start(session, company_id,
                           await orders_start_day(session, company_id, picked, not_before=not_before))


async def build_preview(
    connector: ConnectorBase, ctx: ConnectorContext, directions: dict, orders_from: date, start: datetime,
    config_id: int,
) -> FirstSyncPreview:
    """What a first sync in ``directions``, importing from the day ``orders_from``
    (starting at ``start``, day_start), would do on the connection ``config_id``. Reads only: nothing is written to Celerp or to the
    platform. The directions are read as the full map Start saves, so the same choices
    give the same version however they were named."""
    directions = validate_directions(connector, directions)
    preview = FirstSyncPreview(directions=directions, orders_from=orders_from, store=ctx.store_handle)
    runs = {key: flow.runs(SyncDirection(directions[key])) for key, flow in connector.entity_flows.items()}
    syncs = {sync for each in runs.values() for sync in each}
    tables = set()
    if flow_direction(connector, "products", directions) != SyncDirection.OFF:
        preview.new_created = "products" in syncs
        await _preview_products(connector, ctx, directions, preview)
        tables |= set(_SYNC_LISTS["products"])
    tables |= {name for sync in syncs for name in _SYNC_LISTS.get(sync, ())}
    preview.tables = tuple(name for name in _LISTS if name in tables)
    # Only an import is bounded by the day above; a flow that only sends to the platform is not uncounted.
    pulled = {key: [sync for sync in each if sync in connector.entity_flows[key].inbound] for key, each in runs.items()}
    preview.uncounted = tuple(key for key, each in pulled.items()
                              if each and not any(sync in _SYNC_LISTS for sync in each))
    preview.sent = tuple(key for key, each in runs.items() if each and not pulled[key])

    if "orders" in syncs:
        orders = _apart(await connector.preview_orders(ctx, start), preview)
        preview.orders = _newest_first([
            {"id": o.id, "number": o.number, "status": o.status, "created": o.created,
             "status_key": _status_key(connector, o.status),
             "total": o.total, "currency": o.currency, "posts": o.posts} for o in orders
        ], key="created")
        preview.posting_orders = sum(1 for o in orders if o.posts)
        preview.order_effect = order_effect(preview.posting_orders, len(orders), connector.display_name)
    preview.version = _version(connector, ctx, config_id, preview)
    return preview


@needs_modules("celerp-inventory")
async def _preview_products(
    connector: ConnectorBase, ctx: ConnectorContext, directions: dict, preview: FirstSyncPreview
) -> None:
    """The products part of ``preview``: the store's products against Celerp's items,
    and the items that would go out."""
    import uuid

    from celerp.db import get_session_ctx
    from celerp_inventory.services import (
        catalog_product_rows,
        normalize_sku,
        read_catalog_items,
        resolve_external_product,
        sellable_quantities,
        shop_sync_unset,
    )
    from celerp.connectors.execution import stored_refusal
    from celerp.connectors.images import product_image_files
    from celerp.connectors.product_links import external_link_for_state

    remote_products = _apart(await connector.preview_products(ctx), preview)
    cid = uuid.UUID(str(ctx.company_id))
    store_skus = set()
    stock_goes_out = entity_allowed(connector, "inventory_out", directions)
    products_go_out = entity_allowed(connector, "products_out", directions)
    async with get_session_ctx() as session:
        sellable = await sellable_quantities(session, cid)
        items = await read_catalog_items(session, cid)
        undecided = await shop_sync_unset(session, cid, items.rows) if connector.name == "shopify" else set()
        for remote in remote_products:
            row = {"key": remote.key, "sku": remote.sku or None, "name": remote.name or None,
                   "modified": remote.modified, "price": remote.price, "stock": remote.stock}
            if remote.sku:
                store_skus.add(normalize_sku(remote.sku))
            # The link comes before the SKU: an item linked to a store product that has no SKU
            # is sent to it as any linked item is, so it is shown with the matches.
            try:
                found = await resolve_external_product(
                    session, cid, connector.name, remote.product_id, remote.variation_id, sku=remote.sku,
                    items=items)
            except ValueError as exc:
                preview.problems.append({**row, "reason": stored_refusal(exc, connector.name)})
                continue
            if found is None and not remote.sku:
                preview.no_sku.append(row)
                continue
            if found is None:
                preview.new.append({**row, "sends_stock": stock_goes_out and preview.new_created})
                continue
            state = found.state or {}
            celerp_stock = sellable.get(found.entity_id)
            if connector.name == "shopify":
                sends = found.is_sync_to_shopify or found.entity_id in undecided
            else:
                sends = external_link_for_state(state, connector.name).get("sync_enabled") is not False
            # The stock push sets the store's count to Celerp's sellable quantity, for an item
            # that waits for a person once they turn it on.
            stock_change = ({"store": remote.stock, "celerp": celerp_stock, "at": remote.stock_at}
                            if stock_goes_out and sends and None not in (remote.stock, celerp_stock)
                            and remote.stock != celerp_stock
                            else None)
            images = product_image_files(state.get("files") or [])
            # A Shopify item's switch sends its product too: one whose description or images,
            # which this preview cannot compare with the store's, would go out waits for a person (sync_inventory_out).
            unseen = (connector.name == "shopify" and products_go_out and not found.is_sync_to_shopify
                      and (state.get("description") or images))
            sends = stock_goes_out and sends and not unseen
            preview.stock_changes += sends and stock_change is not None
            preview.matches.append({**row, "entity_id": found.entity_id,
                                    "celerp_name": state.get("name"),
                                    "differences": _differences(state, images, remote, goes_out=products_go_out),
                                    "celerp_stock": celerp_stock, "stock_change": stock_change, "sends_stock": sends})
        if products_go_out:
            for item in await catalog_product_rows(session, cid):
                state = item.state or {}
                if (not state.get("sku") or normalize_sku(state["sku"]) in store_skus
                        or external_link_for_state(state, connector.name)):
                    continue
                preview.to_publish.append({"entity_id": item.entity_id, "sku": state["sku"],
                                           "name": state.get("name"), "modified": item.updated_at})
    preview.matches = _newest_first(preview.matches)
    preview.new = _newest_first(preview.new)
    preview.no_sku = _newest_first(preview.no_sku)
    preview.problems = _newest_first(preview.problems)
    preview.to_publish = _newest_first(preview.to_publish)
