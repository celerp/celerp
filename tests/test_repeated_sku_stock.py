# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""An item that repeats the SKU of one linked to a shop never stops the shop's stock: every
linked item whose quantity is known is sent, and an item left out is on the list with how to
mend it until it is mended."""
from __future__ import annotations

import json

import httpx
import pytest
import respx

from celerp.connectors.shopify import ShopifyConnector
from celerp.connectors.woocommerce import WooCommerceConnector
from celerp_inventory import services as items
from connector_test_support import add_item, connector_session, seed_company  # noqa: F401
from test_shopify_graphql_connector import GRAPHQL, _gid, _graphql_store, _variant
from test_sync_record_boundary import WOO, _execution, _shopify_ctx, _woo_ctx  # noqa: F401

pytestmark = pytest.mark.asyncio


class Shop:
    """Two items linked to a shop that holds 9 of each: Tee (3 here) and Mug (4 here)."""

    def __init__(self, session, cid, platform):
        self.session, self.cid, self.platform = session, cid, platform
        self.held = {1: 9, 2: 9}

    async def add(self, entity_id, sku, quantity, **fields):
        await add_item(self.session, self.cid, entity_id, sku, quantity=quantity, **fields)

    async def link(self, entity_id, n):
        link = {"product_id": str(n), "sync_enabled": True, "manage_stock": True}
        if self.platform == "shopify":
            link |= {"variant_id": str(1000 + n), "stock_agreed": {
                "inventory_item": _gid("InventoryItem", 3000 + n), "location": _gid("Location", 999), "available": 9}}
            await self.emit(entity_id, "shop.sync.enabled")
        await items.set_external_link(self.session, self.cid, entity_id, self.platform, link)
        await self.session.commit()

    async def emit(self, entity_id, event_type, **data):
        from celerp.connectors.ownership import lock_connector_operation
        from celerp.events.engine import emit_event

        if event_type.startswith("shop."):
            await lock_connector_operation(self.session, self.cid, "shopify", require_owner=False, exclusive=True)
        await emit_event(
            self.session, company_id=self.cid, entity_id=entity_id, entity_type="item", event_type=event_type,
            data=data, actor_id=None, location_id=None, source="test",
            idempotency_key=f"{event_type}:{entity_id}", metadata_={})
        await self.session.commit()

    async def push(self) -> tuple[dict, dict]:
        """What the shop holds of each product after a stock push, and the reasons listed."""
        held = self.held
        with respx.mock(assert_all_called=False) as mock:
            if self.platform == "shopify":
                stock = {(_gid("InventoryItem", 3000 + n), _gid("Location", 999)): held[n] for n in held}
                nodes = {_gid("ProductVariant", 1000 + n): {**_variant(n), "id": _gid("ProductVariant", 1000 + n)}
                         for n in held}
                mock.post(GRAPHQL).mock(side_effect=_graphql_store([], held=stock, stock_nodes=nodes))
                result = await ShopifyConnector().sync_inventory_out(_shopify_ctx(str(self.cid)))
                held.update({n: stock[(_gid("InventoryItem", 3000 + n), _gid("Location", 999))] for n in held})
            else:
                def put(request):
                    held[int(request.url.path.rsplit("/", 1)[1])] = json.loads(request.content)["stock_quantity"]
                    return httpx.Response(200, json={})
                mock.put(url__startswith=f"{WOO}/products/").mock(side_effect=put)
                result = await WooCommerceConnector().sync_inventory_out(_woo_ctx(str(self.cid)))
        assert not result.errors, result.errors
        self.session.expire_all()
        return dict(held), {e["id"]: e["reason"] for e in result.attention}


@pytest.fixture(params=["shopify", "woocommerce"])
async def shop(request, connector_session):  # noqa: F811
    shop = Shop(connector_session, await seed_company(connector_session), request.param)
    await shop.add("item:tee", "TEE", 3)
    await shop.add("item:mug", "MUG", 4)
    await shop.link("item:tee", 1)
    await shop.link("item:mug", 2)
    return shop


async def test_an_unlinked_item_with_a_linked_items_sku_is_listed_and_everything_linked_is_sent(shop):
    await shop.add("item:twin", " tee", 5)
    held, listed = await shop.push()
    assert held == {1: 3, 2: 4}
    assert list(listed) == ["item:twin"]
    assert "not linked" in listed["item:twin"] and "another SKU" in listed["item:twin"]
    await shop.emit("item:twin", "item.updated", fields_changed={"sku": {"old": " tee", "new": "TEE-2"}})
    assert await shop.push() == ({1: 3, 2: 4}, {})


async def test_stock_that_could_be_either_items_holds_only_that_item_until_mended(shop):
    """A received lot names only the SKU, so with two items under it nobody can say whose it is."""
    await shop.add("item:lot", "TEE", 2, barcode="4006381333931")
    await shop.add("item:twin", "TEE", 1)
    held, listed = await shop.push()
    assert held == {1: 9, 2: 4}
    assert set(listed) == {"item:tee", "item:twin"}
    assert "cannot tell" in listed["item:tee"]
    await shop.emit("item:twin", "item.status.set", new_status="deleted")
    assert await shop.push() == ({1: 5, 2: 4}, {})


async def test_two_linked_items_with_one_sku_are_both_sent(shop):
    await shop.emit("item:mug", "item.updated", fields_changed={"sku": {"old": "MUG", "new": "TEE"}})
    assert await shop.push() == ({1: 3, 2: 4}, {})


async def test_a_new_product_is_published_without_a_count_that_could_be_either_items(connector_session):  # noqa: F811
    """A product made in the shop from Celerp takes the count the stock push would send, so none
    while nobody can say whose stock it is."""
    from connector_test_support import connect

    session = connector_session
    cid = await seed_company(session)
    await connect(session, cid, "woocommerce", first_sync="completed")
    shop = Shop(session, cid, "woocommerce")
    await shop.add("item:tee", "TEE", 3)
    await shop.add("item:twin", "TEE", 1)
    await shop.add("item:lot", "TEE", 2, barcode="4006381333931")
    with respx.mock as mock:
        mock.get(f"{WOO}/products").mock(return_value=httpx.Response(200, json=[]))
        post = mock.post(f"{WOO}/products").mock(return_value=httpx.Response(201, json={
            "id": 1, "type": "simple", "sku": "TEE", "status": "publish", "manage_stock": True}))
        await WooCommerceConnector().ensure_product_link(_woo_ctx(str(cid)), "item:tee")
    assert "stock_quantity" not in json.loads(post.calls.last.request.content)
    shop.held = {1: 0}
    held, listed = await shop.push()
    assert held == {1: 0} and "cannot tell" in listed["item:tee"]
    await shop.emit("item:twin", "item.status.set", new_status="deleted")
    assert await shop.push() == ({1: 5}, {})
