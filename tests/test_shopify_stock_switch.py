# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""While stock goes out to Shopify, every linked item either sends its stock or is on the
connector page's list with the action that turns it on. An item a person switched off stays
off and is not listed."""
from __future__ import annotations

import asyncio
import copy
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
import respx

from celerp.services import background
from connector_test_support import add_item, connected
from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import _settled, store_owner  # noqa: F401
from test_shopify_graphql_connector import GRAPHQL, _gid, _graphql_store, _variant
from test_shopify_reviewed_stock import DIRECTIONS, _tracked_products

pytestmark = pytest.mark.asyncio

BOTH_WAYS = {**DIRECTIONS, "products": "both"}
CREATED = "item:shopify:101:1012"  # Large, when the sync creates it


@pytest_asyncio.fixture
async def shop(store_owner, real_engine, monkeypatch):
    """A store holding Small (3) and Large (5), and Celerp's side of it."""
    import test_shopify_graphql_connector as store_data
    from celerp.connectors.base import ConnectorContext

    monkeypatch.setattr(store_data, "GQL_PRODUCTS_PAGE_1", _tracked_products())
    monkeypatch.setattr(store_data, "GQL_PRODUCTS_PAGE_2", [])
    monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", AsyncMock(
        side_effect=lambda cid, *_a, **_k: ConnectorContext(
            company_id=str(cid), access_token="shpat_x", store_handle="test-store.myshopify.com")))
    monkeypatch.setattr("celerp.connectors.webhook_reconcile.reconcile_webhooks", AsyncMock())
    small, large = ((_gid("InventoryItem", n), _gid("Location", 999)) for n in (3011, 3012))
    held, calls = {small: 3, large: 5}, []
    nodes = {_gid("ProductVariant", 1000 + n): {**_variant(n), "id": _gid("ProductVariant", 1000 + n)}
             for n in (11, 12)}
    cid, headers = store_owner.cid, {"Authorization": f"Bearer {store_owner.tok}"}

    async def add(entity_id, sku, **fields):
        async with maker(real_engine)() as s:
            await add_item(s, cid, entity_id, sku, **fields)

    async def emit(entity_id, event_type, data=None, source="connector_ui"):
        from celerp.connectors.ownership import lock_connector_operation
        from celerp.events.engine import emit_event

        async with maker(real_engine)() as s:
            await lock_connector_operation(s, cid, "shopify", require_owner=False, exclusive=True)
            await emit_event(s, company_id=cid, entity_id=entity_id, entity_type="item", event_type=event_type,
                             data=data or {}, actor_id=None, location_id=None, source=source,
                             idempotency_key=str(uuid.uuid4()), metadata_={})
            await s.commit()

    async def switch(entity_id):
        from celerp.models.projections import Projection

        async with maker(real_engine)() as s:
            return (await s.get(Projection, (uuid.UUID(cid), entity_id))).is_sync_to_shopify

    async def start(directions=DIRECTIONS, match="keep"):
        """The first sync from its preview, which is returned."""
        seen = await store_owner.api.get("/connectors/shopify/first-sync/preview", headers=headers)
        assert seen.status_code == 200, seen.text
        before = set(background._BG_TASKS)
        r = await store_owner.api.post("/connectors/shopify/first-sync", headers=headers, json={
            "directions": directions, "match": match, "preview_version": seen.json()["version"]})
        assert r.status_code == 200, r.text
        await asyncio.wait_for(_settled(set(background._BG_TASKS) - before), 30)
        return seen.json()

    async def sync():
        from celerp.connectors import registry
        from celerp.connectors.sync_runner import run_connector_sync

        await run_connector_sync(registry.get("shopify"), cid, purpose="manual_sync")

    async def listed():
        from celerp.connectors.sync_runner import attention_entries

        return [e["id"] for e in await attention_entries(cid, "shopify", "inventory_out")]

    async def press(entity_id, action):
        """What the item's Push to Shopify ("resume") and Stop pushing ("stop") record."""
        from celerp.connectors.ownership import lock_connector_operation
        from celerp.models.projections import Projection
        from celerp_connectors.routes import _set_shopify_sync

        async with maker(real_engine)() as s:
            await lock_connector_operation(s, cid, "shopify", require_owner=True)
            item = await s.get(Projection, (uuid.UUID(cid), entity_id))
            assert await _set_shopify_sync(s, uuid.UUID(cid), item, action == "resume", None)
            await s.commit()

    with respx.mock(assert_all_called=False) as mock:
        mock.post(GRAPHQL).mock(side_effect=_graphql_store(calls, held=held, stock_nodes=nodes))
        yield SimpleNamespace(
            cid=cid, add=add, emit=emit, switch=switch, start=start, sync=sync, listed=listed, press=press,
            count=lambda which: held[{"small": small, "large": large}[which]],
            product_writes=lambda: [q for _, q, _ in calls if "productUpdate" in q or "fileCreate" in q],
            prices_sent=lambda: [v["variants"][0]["price"] for _, q, v in calls if "productVariantsBulkUpdate" in q])


async def test_first_sync_items_send_their_later_stock(shop):
    """Matched with the same count, and created by the first sync: both send from then on."""
    await connected(shop.cid, "shopify", DIRECTIONS, first_sync="pending")
    await shop.add("item:small", "LS-S", quantity=3)
    preview = await shop.start()
    assert preview["stock_changes"] == 0
    assert [r["sends_stock"] for r in preview["matches"] + preview["new"]] == [True, True]
    assert (await shop.switch("item:small"), await shop.switch(CREATED)) == (True, True)
    for entity_id in ("item:small", CREATED):
        await shop.emit(entity_id, "item.quantity.adjusted", {"new_qty": 2.0}, source="test")
    await shop.sync()
    assert (shop.count("small"), shop.count("large")) == (2, 2)
    assert await shop.listed() == []


@pytest.mark.parametrize("unseen", [
    {"description": "Celerp's own words"},
    {"files": [{"id": "f1", "mime": "image/png", "is_hero": True, "filename": "a.png"}]},
], ids=["description", "image"])
@pytest.mark.parametrize("quantity", [3, 8], ids=["same-count", "count-differs"])
@pytest.mark.parametrize("match", ["keep", "take"])
async def test_an_item_whose_unseen_content_would_go_out_is_listed_instead(shop, unseen, quantity, match):
    """Products go out too: the switch would send a description or image the preview never
    showed, so the item is listed, once per run however often it runs, until switched on.
    A differing count stays as it was until then, and is not announced as a change."""
    await connected(shop.cid, "shopify", BOTH_WAYS, first_sync="pending")
    await shop.add("item:small", "LS-S", quantity=quantity, **unseen)
    preview = await shop.start(BOTH_WAYS, match)
    assert [r["sends_stock"] for r in preview["matches"]] == [False]
    assert preview["stock_changes"] == 0
    assert await shop.switch("item:small") is None
    assert await shop.listed() == ["item:small"]
    for _ in range(2):
        await shop.sync()
        assert await shop.listed() == ["item:small"]
    assert (shop.product_writes(), shop.count("small")) == ([], 3)
    await shop.press("item:small", "resume")
    await shop.sync()
    assert (await shop.listed(), shop.count("small")) == ([], quantity)


@pytest.mark.parametrize("match", ["keep", "take"])
async def test_an_item_with_nothing_unseen_is_turned_on_by_start(shop, match):
    await connected(shop.cid, "shopify", BOTH_WAYS, first_sync="pending")
    await shop.add("item:small", "LS-S", quantity=8)
    preview = await shop.start(BOTH_WAYS, match)
    assert (preview["stock_changes"], preview["matches"][0]["sends_stock"]) == (1, True)
    assert (await shop.switch("item:small"), shop.count("small")) == (True, 8)


@pytest.mark.parametrize("quantity", [3, 8], ids=["same-count", "count-differs"])
@pytest.mark.parametrize("prices, shown", [
    ({"retail_price": 99.0}, [99.0, 39.5]),
    ({"sale_price": 99.0}, [99.0, 39.5]),
    ({"sale_price": 99.0, "retail_price": 120.0}, [99.0, 39.5]),
    ({"sale_price": 39.5, "retail_price": 120.0}, None),
    ({"retail_price": 39.5}, None),
    ({}, [None, 39.5]),
], ids=["retail", "sale", "both", "sale-equal", "retail-equal", "neither"])
async def test_the_price_start_sends_is_the_one_the_preview_showed(shop, prices, shown, quantity):
    await connected(shop.cid, "shopify", BOTH_WAYS, first_sync="pending")
    await shop.add("item:small", "LS-S", quantity=quantity, name="Linen shirt - Small", **prices)
    preview = await shop.start(BOTH_WAYS, "keep")
    assert preview["matches"][0]["differences"] == ({"sale_price": shown} if shown else {})
    assert shop.prices_sent() == ([str(shown[0])] if shown and shown[0] is not None else [])
    assert (await shop.switch("item:small"), shop.count("small")) == (True, quantity)


async def test_the_preview_shows_a_description_and_images_the_store_values_were_not_read_for(shop):
    """An item already switched on sends them at Start, so the preview shows them as well."""
    await connected(shop.cid, "shopify", BOTH_WAYS, first_sync="pending")
    await shop.add("item:small", "LS-S", quantity=3, name="Linen shirt - Small", sale_price=39.5,
                   description="Celerp's own words",
                   files=[{"id": "f1", "mime": "image/png", "is_hero": True, "filename": "a.png"}])
    preview = await shop.start(BOTH_WAYS)
    assert preview["matches"][0]["differences"] == {
        "description": ["Celerp's own words", None], "images": ["a.png", None]}


async def test_an_item_a_person_switched_off_stays_off(shop):
    await connected(shop.cid, "shopify", DIRECTIONS, first_sync="pending")
    await shop.add("item:small", "LS-S", quantity=8)
    await shop.emit("item:small", "shop.sync.disabled")
    preview = await shop.start()
    assert (preview["stock_changes"], preview["matches"][0]["sends_stock"]) == (0, False)
    assert await shop.switch("item:small") is False
    await shop.sync()
    assert shop.count("small") == 3
    assert await shop.listed() == []


async def test_an_item_a_restore_switched_off_is_turned_on_by_start(shop):
    await connected(shop.cid, "shopify", DIRECTIONS, first_sync="pending")
    await shop.add("item:small", "LS-S", quantity=8)
    await shop.emit("item:small", "shop.sync.disabled", source="restore")
    await shop.start()
    assert await shop.switch("item:small") is True
    assert shop.count("small") == 8


@pytest.mark.parametrize("restored", [False, True], ids=["never-set", "restored"])
async def test_an_item_a_later_sync_matches_is_listed_until_a_person_decides(shop, restored):
    """The later sync creates Large with Shopify's own figures, which sends; Small is
    Celerp's own item, whose values nobody saw beside the store's."""
    await connected(shop.cid, "shopify", DIRECTIONS)
    await shop.add("item:small", "LS-S", quantity=3)
    if restored:
        await shop.emit("item:small", "shop.sync.disabled", source="restore")
    for _ in range(3):
        await shop.sync()
        assert await shop.listed() == ["item:small"]
    assert await shop.switch(CREATED) is True
    assert await shop.switch("item:small") is (False if restored else None)
    if not restored:
        await shop.press("item:small", "stop")  # the person's own off ends the notice
        await shop.sync()
        assert await shop.switch("item:small") is False
        assert await shop.listed() == []


@pytest.mark.parametrize("restored", [False, True], ids=["never-set", "restored"])
async def test_a_deleted_item_is_not_listed(shop, restored):
    """There is nothing left to decide for it."""
    await connected(shop.cid, "shopify", DIRECTIONS)
    await shop.add("item:small", "LS-S", quantity=3)
    if restored:
        await shop.emit("item:small", "shop.sync.disabled", source="restore")
    await shop.sync()
    assert await shop.listed() == ["item:small"]
    await shop.emit("item:small", "item.status.set", {"new_status": "deleted"}, source="test")
    await shop.sync()
    assert "item:small" not in await shop.listed()


async def test_a_deleted_item_decides_nothing_for_another(shop):
    """An item deleted while its sync was on leaves the item that now carries its product waiting."""
    from celerp_inventory.services import items_awaiting_shop_sync

    link = {"external_links": {"shopify": {"product_id": "101", "variant_id": "1011"}}}
    await shop.add("item:old", "LS-S", quantity=3, **link)
    await shop.emit("item:old", "shop.sync.enabled")
    await shop.add("item:new", "LS-S-2", quantity=3, **link)
    assert await items_awaiting_shop_sync(shop.cid) == [], "one decided item answers for the product"
    await shop.emit("item:old", "item.status.set", {"new_status": "deleted"}, source="test")
    assert [i["entity_id"] for i in await items_awaiting_shop_sync(shop.cid)] == ["item:new"]


async def test_nothing_is_switched_on_or_listed_while_stock_does_not_go_out(shop):
    await connected(shop.cid, "shopify", {**DIRECTIONS, "stock": "off"})
    await shop.add("item:small", "LS-S", quantity=3)
    await shop.sync()
    assert (await shop.switch("item:small"), await shop.switch(CREATED)) == (None, None)
    assert await shop.listed() == []


async def test_a_catalog_file_update_keeps_the_switch(shop):
    await connected(shop.cid, "shopify", DIRECTIONS, first_sync="pending")
    await shop.add("item:small", "LS-S", quantity=3)
    await shop.start()
    await shop.emit("item:small", "item.patched", {"name": "Small, renamed"}, source="test")
    assert await shop.switch("item:small") is True
