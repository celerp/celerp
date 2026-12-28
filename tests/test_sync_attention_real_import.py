# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The list of records needing attention, through real imports and real sync runs: what puts a
record on it, what takes it off, and what is sent to the store meanwhile."""
from __future__ import annotations

import copy
import json
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from celerp.connectors.shopify import ShopifyConnector
from celerp.connectors.sync_runner import attention_entries, run_sync
from celerp.connectors.woocommerce import WooCommerceConnector
from celerp.events.engine import emit_event
from celerp_inventory import services as items
from connector_test_support import _gql_product, connect, connector_session, item_state, seed_company  # noqa: F401
from test_sync_record_boundary import WOO, _execution, _shopify_ctx, _woo_ctx, _woo_product  # noqa: F401


def _shopify_product(n: int, **variant) -> dict:
    return _gql_product({"id": n, "title": f"Product {n}", "updated_at": "2026-05-01T00:00:00Z", "variants": [
        {"id": n * 10, "title": "Default Title", "sku": f"S-{n}", "price": "5.00",
         "inventory_management": "shopify", "inventory_quantity": 4, **variant}]})


class Store:
    """A connected store: ``products`` is what it holds, ``changed`` what its change feed names."""

    def __init__(self, session, company_id, connector):
        self.session, self.cid, self.connector = session, company_id, connector
        self.products: list[dict] = []
        self.changed: list[dict] = []

    def _woo_products(self, request):
        query = dict(request.url.params)
        rows = self.changed if "modified_after" in query else self.products
        if "include" in query:
            rows = [p for p in self.products if str(p["id"]) in query["include"].split(",")]
        return httpx.Response(200, json=copy.deepcopy(rows), headers={"X-WP-TotalPages": "1"})

    async def shopify_read(self, _connector, ctx, conn, search):
        if conn.root != "products":
            return []
        if search is None:
            return copy.deepcopy(self.products)
        if "updated_at" in search:
            return copy.deepcopy(self.changed)
        return [copy.deepcopy(p) for p in self.products if p["legacyResourceId"] in search]

    async def sync(self, **options):
        with respx.mock(assert_all_called=False) as mock:
            mock.get(f"{WOO}/products").mock(side_effect=self._woo_products)
            result = await run_sync(self.connector, str(self.cid), "products", purpose="manual_sync", **options)
        self.session.expire_all()
        return result, await attention_entries(str(self.cid), self.connector.name, "products")

    async def count(self, entity_id: str, quantity: float) -> None:
        """A person gives the item its quantity in Celerp."""
        await emit_event(
            self.session, company_id=self.cid, entity_id=entity_id, entity_type="item",
            event_type="item.quantity.adjusted", data={"new_qty": quantity}, actor_id=None, location_id=None,
            source="api", idempotency_key=f"count:{entity_id}:{quantity}", metadata_={})
        await self.session.commit()


@pytest.fixture
async def store(request, connector_session, monkeypatch):  # noqa: F811
    connector, ctx = {"shopify": (ShopifyConnector(), _shopify_ctx),
                      "woocommerce": (WooCommerceConnector(), _woo_ctx)}[request.param]
    cid = await seed_company(connector_session)
    await connect(connector_session, cid, connector.name, {"products": "both", "stock": "outbound"},
                  first_sync="completed")
    monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", AsyncMock(return_value=ctx(str(cid))))
    shop = Store(connector_session, cid, connector)
    monkeypatch.setattr(ShopifyConnector, "_read_all", lambda self, *a: shop.shopify_read(self, *a))
    return shop


SHOPIFY, WOOCOMMERCE = (pytest.mark.parametrize("store", [name], indirect=True) for name in ("shopify", "woocommerce"))
BOTH = pytest.mark.parametrize("store,product,none,some", [
    ("shopify", _shopify_product, {"inventory_quantity": None}, {"inventory_quantity": 9}),
    ("woocommerce", _woo_product, {"stock_quantity": "N/A"}, {"stock_quantity": 9}),
], indirect=["store"], ids=["shopify", "woocommerce"])


@BOTH
async def test_unknown_stock_is_listed_until_the_item_has_a_quantity(store, product, none, some):
    store.products = [product(1, **none), product(2)]
    result, listed = await store.sync()
    assert result.ok and [e["kind"] for e in listed] == ["stock_unknown"], (result.errors, listed)
    [entry] = listed
    assert (await item_state(store.session, store.cid, entry["entity_id"])).get("quantity") is None

    # The store's own figure does not reach an item already in Celerp: it still has none.
    store.products[0] = product(1, **some)
    store.changed = [store.products[0]]
    result, listed = await store.sync()
    assert result.ok and listed == [entry]

    # Nothing changes in the store; the person sets the quantity.
    store.changed = []
    await store.count(entry["entity_id"], 7)
    result, listed = await store.sync()
    assert result.ok and listed == []


@pytest.mark.parametrize("counted", [None, 3])
async def test_an_item_is_published_with_the_quantity_celerp_has_or_none(connector_session, counted):  # noqa: F811
    session = connector_session
    cid = await seed_company(session)
    await connect(session, cid, "woocommerce", first_sync="completed")
    _, item = await items.upsert_external_product(
        str(cid), platform="shopify", product_id="2", variation_id="20", sku="S-2", name="Two",
        quantity=counted, seed_quantity=True, link_fields={})
    with respx.mock as mock:
        mock.get(f"{WOO}/products").mock(return_value=httpx.Response(200, json=[]))
        post = mock.post(f"{WOO}/products").mock(return_value=httpx.Response(201, json={
            "id": 9, "type": "simple", "sku": "S-2", "status": "publish", "manage_stock": True}))
        await WooCommerceConnector().ensure_product_link(_woo_ctx(str(cid)), item)
    sent = json.loads(post.calls.last.request.content)
    # The store counts it either way, so the quantity set later is sent.
    assert sent["manage_stock"] is True and sent.get("stock_quantity") == counted
    assert ("stock_quantity" in sent) is (counted is not None)


@BOTH
async def test_unknown_stock_of_an_item_deleted_in_celerp_leaves_the_list(store, product, none, some):
    store.products = [product(1, **none)]
    _, [entry] = await store.sync()
    await emit_event(
        store.session, company_id=store.cid, entity_id=entry["entity_id"], entity_type="item",
        event_type="item.status.set", data={"new_status": "deleted"}, actor_id=None, location_id=None,
        source="api", idempotency_key="deleted", metadata_={})
    await store.session.commit()
    assert (await item_state(store.session, store.cid, entry["entity_id"]))["status"] == "deleted"
    result, listed = await store.sync()
    assert result.ok and listed == []


@SHOPIFY
async def test_reading_a_listed_variant_again_leaves_the_others_of_its_product_alone(store):
    from celerp.models.connector_config import ConnectorConfig
    from sqlalchemy import select

    def variants(price: str, sku: str) -> dict:
        return _gql_product({"id": 1, "title": "Product 1", "updated_at": "2026-05-01T00:00:00Z", "variants": [
            {"id": 10, "title": "Red", "sku": "S-1", "price": price, "inventory_management": None},
            {"id": 11, "title": "Blue", "sku": sku, "price": "5.00", "inventory_management": None}]})

    store.products = [variants("5.00", "")]
    await store.sync()
    entity_id = "item:shopify:1:10"
    await emit_event(
        store.session, company_id=store.cid, entity_id=entity_id, entity_type="item", event_type="item.updated",
        data={"fields_changed": {"sale_price": {"old": 5.0, "new": 6.0}}}, actor_id=None, location_id=None,
        source="api", idempotency_key="priced", metadata_={})
    await store.session.commit()
    store.products = store.changed = [variants("8.00", "")]
    _, before = await store.sync()
    assert sorted(e["kind"] for e in before) == ["conflict", "no_sku"]

    # Products only go out from here on, and the variant without a SKU gets one.
    config = await store.session.scalar(select(ConnectorConfig).where(ConnectorConfig.company_id == str(store.cid)))
    config.entity_directions = {**config.entity_directions, "products": "outbound"}
    await store.session.commit()
    store.products = [variants("9.00", "S-NEW")]
    result, after = await store.sync()
    assert result.ok and after == [e for e in before if e["kind"] == "conflict"], (result.errors, after)
    assert (await item_state(store.session, store.cid, entity_id))["sale_price"] == 6.0
    assert await items.resolve_external_product(store.session, store.cid, "shopify", "1", "11") is None


@BOTH
async def test_a_product_without_a_sku_leaves_the_list_once_the_store_deleted_it(store, product, none, some):
    store.products = store.changed = [product(1, sku=""), product(2)]
    _, listed = await store.sync()
    assert [e["kind"] for e in listed] == ["no_sku"]

    store.changed = []
    _, listed = await store.sync()
    assert [e["kind"] for e in listed] == ["no_sku"]

    store.products = [product(2)]
    result, listed = await store.sync()
    assert result.ok and listed == [], (result.errors, listed)


@SHOPIFY
async def test_each_product_and_variant_without_an_id_is_listed(store):
    rings = [_shopify_product(n) | {"legacyResourceId": None, "id": None, "title": "Ring"} for n in (1, 2)]
    pair = _gql_product({"id": 3, "title": "Pair", "updated_at": "2026-05-01T00:00:00Z", "variants": [
        {"id": 30 + n, "title": "One", "sku": f"P-{n}", "price": "5.00", "inventory_management": None} for n in (1, 2)]})
    for variant in pair["variants"]["nodes"]:
        variant["legacyResourceId"] = variant["id"] = None
    store.products = [*rings, pair, _shopify_product(4)]
    result, listed = await store.sync()
    assert result.ok and result.created == 1
    assert sorted(e["label"] for e in listed) == [
        "Product Pair variant P-1", "Product Pair variant P-2", "Product Ring", "Product Ring"]
    assert len({e["id"] for e in listed}) == 4

    # Corrected in the store: read again, each comes in and none stays listed.
    store.products = [_shopify_product(n) for n in (1, 2, 3, 4)]
    result, listed = await store.sync()
    assert result.ok and listed == [], (result.errors, listed)


def test_a_button_on_a_listed_record_redraws_the_row_it_is_on():
    """A product and an order, or an item and an invoice, can carry the same number."""
    from fasthtml.common import to_xml
    from ui.routes.settings_connectors import _attention_item

    conflict = {"id": "7:5", "label": "Ring", "kind": "conflict", "fields": {"name": {"celerp": "a", "remote": "b"}}}
    order = {"id": "7", "label": "Order 7", "reason": "x", "signature": "s"}
    product = {"id": "7", "label": "Clay pot", "kind": "no_sku", "reason": "No SKU"}
    for entry, buttons in ((conflict, 2), (order, 1), (product, 0)):
        html = to_xml(_attention_item("woocommerce", entry, "en"))
        assert html.count('hx-target="closest li"') == html.count("<button") == buttons
        assert ' id="' not in html
