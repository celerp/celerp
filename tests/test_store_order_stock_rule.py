# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Which orders of a store draw the stock of an item linked to its product, for every kind of link:
an order draws once, unless the count the item started from already left its goods out.

The store's figure leaves out every order the store had taken when it was read. Celerp's own count
is what lay on the shelf when the item was linked: goods shipped by then are not in it, goods still
to ship are. ``_wanted`` states that rule by itself; each case below is compared with it."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

import celerp.connectors.upsert as u
from celerp.connectors.shopify import _order_record
from celerp.connectors.woocommerce import WooCommerceConnector
from celerp.events.engine import emit_event
from celerp_docs.doc_service import WooCommerceReconciliationRequired
from celerp_inventory import services as items
from connector_test_support import connector_session, seed_company  # noqa: F401
from test_shopify_order_stock_draw import _sellable as shopify_sellable, db  # noqa: F401
from test_sync_attention_real_import import WOOCOMMERCE, store  # noqa: F401
from test_sync_record_boundary import WOO, _execution, _woo_ctx, _woo_product  # noqa: F401
from test_woocommerce_order_stock_draw import _import as woo_import, _sent

QTY, PART, OWN, STORES = 3, 1, 10, 8
PLACED = {"before": -7200, "after": 3600}
# When goods left, in seconds from the link: (all of them, or PART of them, the time stated).
SHIPPED = {"shipped_before": (QTY, -3600), "shipped_after": (QTY, 7200),
           "part_before": (PART, -3600), "part_after": (PART, 7200),
           "untimed_before": (QTY, -1800), "untimed_after": (QTY, 7200),
           "kept_refund_shipped_before": (QTY, -3600)}
RESTOCKED = {"cancelled", "restocked_refund"}
OWN_COUNTS = {"own_match", "own_publish", "own_order"}


def _wanted(count: str, taken: str, state: str, reading: str) -> int:
    """How many of the order's QTY leave the item's count, by the rule alone."""
    if count not in OWN_COUNTS:
        draws = 0 if taken == "before" else QTY
    elif reading == "changed":
        draws = QTY  # read open, so drawn whole: a later reading never undoes that
    else:
        left, at = SHIPPED.get(state, (0, 0))
        draws = QTY - (left if at <= 0 else 0)
    return 0 if state in RESTOCKED else draws


def _cases(counts, states, unread=()):
    """Every case that can happen. ``reading``: the order is read after the link, before it and
    again after, read open and again in ``state``, or read in ``state`` and again as open."""
    out = []
    for count in counts:
        for taken in PLACED:
            for state in states:
                for reading in ("once", "seen_first", "changed", "undone"):
                    if taken == "after" and (count == "own_order" or reading == "seen_first"
                                             or SHIPPED.get(state, (0, 1))[1] <= 0):
                        continue  # goods of an order cannot leave, nor be read, before it is placed
                    if reading == "seen_first" and count in ("released", "moved", "own_order"):
                        continue
                    if reading == "changed" and state == "open" or reading == "undone" and state not in SHIPPED:
                        continue
                    if reading == "undone" and state == "kept_refund_shipped_before":
                        continue
                    out.append(pytest.param(count, taken, state, reading, id="-".join((count, taken, state, reading))))
    return out


def _at(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _released(session, cid, platform: str, link: dict, sku: str, lot: bool) -> str:
    """An item an earlier release linked, holding the store's figure: its link records no moment.
    With ``lot`` the link was kept on a lot of the item."""
    base = {"sku": sku, "name": "Tee", "sell_by": "piece"}
    held = {**base, "quantity": float(STORES), "external_links": {platform: {**link, "sync_enabled": True}}}
    rows = {"item:old": held} if not lot else {"item:old": base, "item:old-lot": {
        **held, "lot": True, "parent_item_id": "item:old", "allow_splitting": True}}
    for entity_id, data in rows.items():
        await emit_event(session, company_id=cid, entity_id=entity_id, entity_type="item", event_type="item.created",
                         data=data, actor_id=None, location_id=None, source="connector", idempotency_key=entity_id,
                         metadata_={})
    await session.commit()
    return "item:old"


async def _own_item(cid, sku: str, elsewhere: str) -> str:
    """An item with OWN of Celerp's own count, known to another store."""
    return (await items.upsert_external_product(
        str(cid), platform=elsewhere, product_id="55", variation_id=None, sku=sku, name="Tee",
        quantity=OWN, seed_quantity=True, link_fields={}))[1]


# -- Shopify -------------------------------------------------------------------

LINE = "gid://shopify/LineItem/61"


def _shopify_order(taken: str, state: str) -> dict:
    """The order as Shopify's API states it, read by the connector's own mapping."""
    quantity, at = SHIPPED.get(state, (0, 0))
    refund = {"cancelled": "CANCEL", "restocked_refund": "RETURN"}.get(
        state, "NO_RESTOCK" if state.startswith("kept_refund") else None)
    return _order_record({
        "id": "gid://shopify/Order/6001", "legacyResourceId": "6001", "name": "#2001", "currencyCode": "USD",
        "displayFinancialStatus": "REFUNDED" if refund else "PAID", "createdAt": _at(PLACED[taken]),
        "updatedAt": _at(at if quantity else PLACED[taken]), "cancelledAt": _at(0) if state == "cancelled" else None,
        "displayFulfillmentStatus": {0: "UNFULFILLED", PART: "PARTIALLY_FULFILLED", QTY: "FULFILLED"}[quantity],
        "fulfillments": [{"createdAt": _at(at), "status": "SUCCESS", "fulfillmentLineItems": {"nodes": [
            {"quantity": quantity, "lineItem": {"id": LINE}}]}}] if quantity and "untimed" not in state else [],
        "totalPriceSet": {"shopMoney": {"amount": "30.00", "currencyCode": "USD"}},
        "lineItems": {"nodes": [{"id": LINE, "title": "Tee", "quantity": QTY, "sku": "TEE-S", "variant": {
            "legacyResourceId": "7011", "product": {"legacyResourceId": "701"}},
            "originalUnitPriceSet": {"shopMoney": {"amount": "10.00", "currencyCode": "USD"}}}]},
        "refunds": [{"legacyResourceId": "9101", "refundLineItems": {"nodes": [
            {"quantity": QTY, "restockType": refund, "lineItem": {"id": LINE}}]}}] if refund else [],
    })


async def _shopify_link(session, cid, count: str) -> str:
    link = {"product_id": "701", "variant_id": "7011"}
    if count in ("released", "moved"):
        root = await _released(session, cid, "shopify", link, "TEE-S", lot=count == "moved")
        if count == "released":
            return root
    elif count == "own_match":
        await _own_item(cid, "TEE-S", "woocommerce")
    return (await items.upsert_external_product(
        str(cid), platform="shopify", product_id="701", variation_id="7011", sku="TEE-S", name="Tee",
        quantity=STORES, seed_quantity=True, link_only=True, link_fields={}, read_at=_at(0)))[1]


@pytest.mark.asyncio
@pytest.mark.usefixtures("connector_modules_running")
@pytest.mark.parametrize("count,taken,state,reading", _cases(
    ("store", "own_match", "released", "moved"),
    ("open", "shipped_before", "shipped_after", "part_before", "part_after", "untimed_before", "untimed_after",
     "cancelled", "restocked_refund", "kept_refund", "kept_refund_shipped_before")))
async def test_shopify_orders_draw_by_the_rule(db, count, taken, state, reading):  # noqa: F811
    async def read(as_state: str) -> None:
        await u.upsert_order_from_shopify(str(cid), _shopify_order(taken, as_state))
        assert await u.draw_shopify_order_stock(str(cid), "6001") == []

    cid = await seed_company(db, "ShopRule")
    if reading == "seen_first":
        await read(state)
    root = await _shopify_link(db, cid, count)
    if reading == "changed":
        await read("open")
    for _ in range(2):  # reading an order again draws nothing more
        await read(state)
    if reading == "undone":
        await read("open")
    start = OWN if count in OWN_COUNTS else STORES
    assert await shopify_sellable(db, cid, root) == start - _wanted(count, taken, state, reading)


@pytest.mark.asyncio
@pytest.mark.usefixtures("connector_modules_running")
async def test_a_partly_shipped_line_keeps_its_amounts_and_counts_as_one_line(db):  # noqa: F811
    """The part that had left before the link is a line of its own: the invoice adds up to the
    same amount, and the order does not read as changed."""
    from celerp.models.projections import Projection
    from celerp_docs.doc_service import _as_ordered

    async def lines() -> dict:
        db.expire_all()
        return (await db.get(Projection, {"company_id": cid, "entity_id": "doc:shopify:order:6001"})).state

    cid = await seed_company(db, "ShopSplit")
    order = _shopify_order("before", "part_before")
    await u.upsert_order_from_shopify(str(cid), order)
    whole = await lines()
    await _shopify_link(db, cid, "own_match")
    for _ in range(2):
        await u.upsert_order_from_shopify(str(cid), order)
        assert await u.draw_shopify_order_stock(str(cid), "6001") == []
        split = await lines()
        assert [(li["quantity"], li["line_total"], bool(li.get("item_id"))) for li in split["line_items"]] == [
            (PART, 10.0, False), (QTY - PART, 20.0, True)]
        assert split["total"] == whole["total"] and _as_ordered(split) == _as_ordered(whole)


# -- WooCommerce ---------------------------------------------------------------


def _woo_order(taken: str, state: str) -> dict:
    """The order as WooCommerce states it: a completed order's goods have left."""
    status = {"open": "processing", "on_hold": "on-hold", "cancelled": "cancelled", "refunded": "refunded"}.get(
        state, "completed")
    _, at = SHIPPED.get(state, (0, PLACED[taken]))
    placed = _at(PLACED[taken]).rstrip("Z")
    return {"id": 900, "number": "900", "status": status, "currency": "USD", "total": "15.00", "total_tax": "0",
            "date_created_gmt": placed, "date_paid_gmt": None if state == "on_hold" else placed,
            "date_modified_gmt": _at(at).rstrip("Z"),
            "date_completed_gmt": _at(at).rstrip("Z") if state.startswith("shipped") else None,
            "payment_method": "bacs" if state == "on_hold" else "stripe", "shipping_lines": [], "fee_lines": [],
            "line_items": [{"product_id": 1, "variation_id": 0, "sku": "W-1", "name": "One",
                            "quantity": QTY, "total": "15.00", "total_tax": "0"}]}


async def _woo_link(store, count: str) -> str:  # noqa: F811
    cid = store.cid
    if count in ("released", "moved"):
        root = await _released(store.session, cid, "woocommerce", {"product_id": "1", "manage_stock": True}, "W-1",
                               lot=count == "moved")
        if count == "released":
            return root
    elif count != "store":
        root = await _own_item(cid, "W-1", "shopify")
        if count == "own_order":
            return root  # its first order links it, by SKU
    if count == "own_publish":
        with respx.mock(assert_all_called=False) as mock:
            mock.get(url__regex=f"{WOO}/products").mock(side_effect=lambda request: httpx.Response(
                200, json=_shown if request.url.path.endswith("/1") else [_shown]))
            return await WooCommerceConnector().ensure_product_link(_woo_ctx(str(cid)), root, confirm_remote="1")
    return await _woo_read_product(store)


async def _woo_read_product(store) -> str:  # noqa: F811
    return (await items.upsert_external_product(
        str(store.cid), platform="woocommerce", product_id="1", variation_id=None, sku="W-1", name="One",
        quantity=STORES, seed_quantity=True, link_only=True, link_fields={"manage_stock": True}, read_at=_at(0)))[1]


_shown = _woo_product(1, manage_stock=True, stock_quantity=STORES, status="publish")


@WOOCOMMERCE
@pytest.mark.parametrize("count,taken,state,reading", _cases(
    ("store", "own_match", "own_publish", "own_order", "released", "moved"),
    ("open", "on_hold", "shipped_before", "shipped_after", "untimed_before", "untimed_after", "cancelled",
     "refunded")))
async def test_woocommerce_orders_draw_by_the_rule(store, count, taken, state, reading):  # noqa: F811
    async def read(as_state: str) -> None:
        nonlocal waits
        waits = False
        try:
            await woo_import(store, _woo_order(taken, as_state))
        except WooCommerceReconciliationRequired:
            waits = True

    waits = False
    if reading == "seen_first":
        with pytest.raises(ValueError):
            await woo_import(store, _woo_order(taken, state))
        await store.session.rollback()
    item = await _woo_link(store, count)
    store.session.expire_all()
    if reading == "changed":
        await read("open")
    for _ in range(2):
        await read(state)
    if reading == "undone":
        await read("open")
    if count == "own_order":
        await _woo_read_product(store)  # its link says how the store counts it once the product is read
        store.session.expire_all()
    # WooCommerce does not say whether a refund put the goods back: what was drawn stays, a refund
    # met first draws nothing, and a person settles either.
    wanted = 0 if state == "refunded" and reading != "changed" else _wanted(count, taken, state, reading)
    left = (OWN if count in OWN_COUNTS else STORES) - wanted
    assert (await items.sellable_quantities(store.session, store.cid))[item] == left
    sent = await _sent(store)
    assert sent == [left] or waits and sent == []
