# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A stock change reviewed on a Shopify store's first sync reaches the store: Start turns
on the outbound sync of each item whose store count the person saw becoming Celerp's, and
of no other item."""
from __future__ import annotations

import asyncio
import copy
from unittest.mock import AsyncMock

import pytest
import respx

from celerp.services import background
from connector_test_support import add_item, connected
from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import _settled, store_owner  # noqa: F401
from test_shopify_graphql_connector import GQL_PRODUCTS_PAGE_1, GRAPHQL, _gid, _graphql_store, _variant

pytestmark = pytest.mark.asyncio

DIRECTIONS = {"products": "inbound", "stock": "outbound", "orders": "off", "customers": "off"}


def _tracked_products() -> list[dict]:
    """The store's shirt with both variants tracked at one location: Small holds 3, Large 5."""
    shirt = copy.deepcopy(GQL_PRODUCTS_PAGE_1[0])
    shirt["media"]["nodes"] = []
    small, large = shirt["variants"]["nodes"]
    large["inventoryItem"] = {**copy.deepcopy(small["inventoryItem"]), "id": _gid("InventoryItem", 3012)}
    small["inventoryQuantity"], large["inventoryQuantity"] = 3, 5
    return [shirt]


async def test_reviewed_stock_change_is_pushed(store_owner, real_engine, monkeypatch):
    import test_shopify_graphql_connector as store_data
    from celerp.connectors.base import ConnectorContext
    from celerp.models.projections import Projection

    monkeypatch.setattr(store_data, "GQL_PRODUCTS_PAGE_1", _tracked_products())
    monkeypatch.setattr(store_data, "GQL_PRODUCTS_PAGE_2", [])
    monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", AsyncMock(
        side_effect=lambda cid, *_a, **_k: ConnectorContext(
            company_id=str(cid), access_token="shpat_x", store_handle="test-store.myshopify.com")))
    monkeypatch.setattr("celerp.connectors.webhook_reconcile.reconcile_webhooks", AsyncMock())
    await connected(store_owner.cid, "shopify", DIRECTIONS, first_sync="pending")
    async with maker(real_engine)() as s:
        await add_item(s, store_owner.cid, "item:small", "LS-S", quantity=8)
        await add_item(s, store_owner.cid, "item:large", "LS-L", quantity=5)
        await s.commit()

    small, large = ((_gid("InventoryItem", n), _gid("Location", 999)) for n in (3011, 3012))
    held = {small: 3, large: 5}
    nodes = {_gid("ProductVariant", 1000 + n): {**_variant(n), "id": _gid("ProductVariant", 1000 + n)}
             for n in (11, 12)}
    headers = {"Authorization": f"Bearer {store_owner.tok}"}
    with respx.mock(assert_all_called=False) as mock:
        mock.post(GRAPHQL).mock(side_effect=_graphql_store([], held=held, stock_nodes=nodes))
        seen = await store_owner.api.get("/connectors/shopify/first-sync/preview", headers=headers)
        assert seen.status_code == 200, seen.text
        assert seen.json()["stock_changes"] == 1, seen.text
        before = set(background._BG_TASKS)
        r = await store_owner.api.post("/connectors/shopify/first-sync", headers=headers, json={
            "directions": DIRECTIONS, "match": "keep", "preview_version": seen.json()["version"]})
        assert r.status_code == 200, r.text
        await asyncio.wait_for(_settled(set(background._BG_TASKS) - before), 30)

    store_quantity = held[small]
    assert store_quantity == 8
    async with maker(real_engine)() as s:
        flags = {e: (await s.get(Projection, (store_owner.cid, e))).is_sync_to_shopify
                 for e in ("item:small", "item:large")}
    assert flags == {"item:small": True, "item:large": None}  # Large's count was not reviewed as a change
