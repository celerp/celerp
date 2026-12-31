# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A first Shopify sync that matches an item keeping Celerp's own count sends what its preview
said: orders whose goods had left before the match change nothing, those still to ship are drawn."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
import respx

import test_shopify_graphql_connector as shop
from celerp.connectors.base import ConnectorContext
from celerp.services import background
from celerp_inventory.services import sellable_quantities
from connector_test_support import add_item, connected
from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import _settled, store_owner  # noqa: F401
from test_shopify_graphql_connector import GRAPHQL, _conn, _gid, _graphql_store, _money, _variant
from test_shopify_reviewed_stock import _tracked_products

DIRECTIONS = {"products": "inbound", "stock": "outbound", "orders": "inbound", "customers": "off"}


def _order(number: int, placed: datetime, quantity: int, shipped: bool = True) -> dict:
    at, line = placed.strftime("%Y-%m-%dT%H:%M:%SZ"), _gid("LineItem", number)
    return {"id": _gid("Order", number), "legacyResourceId": str(number), "name": f"#{number}",
            "displayFinancialStatus": "PAID", "currencyCode": "USD", "createdAt": at, "updatedAt": at,
            "displayFulfillmentStatus": "FULFILLED" if shipped else "UNFULFILLED", "fulfillments": [{
                "id": _gid("Fulfillment", number), "createdAt": at, "status": "SUCCESS",
                "fulfillmentLineItems": _conn([{"quantity": quantity, "lineItem": {"id": line}}])}] if shipped else [],
            "totalPriceSet": _money(f"{10 * quantity}.00"), "shippingLines": _conn([]),
            "lineItems": _conn([{"id": line, "title": "Linen shirt", "quantity": quantity, "sku": "LS-S",
                                 "variant": {"legacyResourceId": "1011", "product": {"legacyResourceId": "101"}},
                                 "originalUnitPriceSet": _money("10.00")}])}


@pytest.mark.asyncio
@pytest.mark.parametrize("in_store,to_ship", [(3, 0), (8, 0), (3, 2)])
async def test_the_first_sync_sends_the_count_its_preview_showed(
        store_owner, real_engine, monkeypatch, in_store, to_ship):  # noqa: F811
    now = datetime.now(timezone.utc)
    products = _tracked_products()
    products[0]["variants"]["nodes"][0]["inventoryQuantity"] = in_store
    monkeypatch.setattr(shop, "GQL_PRODUCTS_PAGE_1", products)
    monkeypatch.setattr(shop, "GQL_PRODUCTS_PAGE_2", [])
    monkeypatch.setattr(shop, "GQL_ORDERS", [
        *(_order(5001 + i, now - timedelta(days=days), 2) for i, days in enumerate((20, 15, 10))),
        *([_order(5004, now - timedelta(days=5), to_ship, shipped=False)] if to_ship else [])])
    monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", AsyncMock(
        side_effect=lambda cid, *_a, **_k: ConnectorContext(
            company_id=str(cid), access_token="shpat_x", store_handle="test-store.myshopify.com")))
    monkeypatch.setattr("celerp.connectors.webhook_reconcile.reconcile_webhooks", AsyncMock())
    await connected(store_owner.cid, "shopify", DIRECTIONS, first_sync="pending")
    async with maker(real_engine)() as session:
        await add_item(session, store_owner.cid, "item:small", "LS-S", quantity=8)
        await add_item(session, store_owner.cid, "item:large", "LS-L", quantity=5)
        await session.commit()
    small, large = ((_gid("InventoryItem", n), _gid("Location", 999)) for n in (3011, 3012))
    held = {small: in_store, large: 5}
    nodes = {_gid("ProductVariant", 1000 + n): {**_variant(n), "id": _gid("ProductVariant", 1000 + n)}
             for n in (11, 12)}
    headers, start = {"Authorization": f"Bearer {store_owner.tok}"}, (now - timedelta(days=21)).date().isoformat()
    with respx.mock(assert_all_called=False) as mock:
        mock.post(GRAPHQL).mock(side_effect=_graphql_store([], held=held, stock_nodes=nodes))
        preview = (await store_owner.api.get(
            f"/connectors/shopify/first-sync/preview?orders_from={start}", headers=headers)).json()
        before = set(background._BG_TASKS)
        started = await store_owner.api.post("/connectors/shopify/first-sync", headers=headers, json={
            "directions": DIRECTIONS, "match": "keep", "preview_version": preview["version"], "orders_from": start})
        assert started.status_code == 200, started.text
        await asyncio.wait_for(_settled(set(background._BG_TASKS) - before), 60)
    async with maker(real_engine)() as session:
        assert (await sellable_quantities(session, store_owner.cid))["item:small"] == 8 - to_ship
    # The preview states Celerp's count, less the imported orders still to ship.
    assert held[small] == 8 - to_ship and preview["stock_changes"] == (0 if in_store == 8 else 1)
