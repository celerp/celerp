# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The Shopify connector reads and writes the store through the Admin GraphQL API
(2026-10). The same store, given once as REST JSON and once as GraphQL, must import
exactly the same products, orders and customers; a write Shopify refuses item by item
is named per item; a refused token is fetched again once, then the store must be
reconnected."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import httpx
import pytest
import respx
from unittest.mock import AsyncMock, patch

from celerp.connectors.base import ConnectorContext, SyncDirection, SyncEntity
from celerp.connectors.shopify import ShopifyConnector
from connector_test_support import inside_execution  # noqa: F401

GRAPHQL = "https://test-store.myshopify.com/admin/api/2026-10/graphql.json"
RECONNECT = "Reconnect the store in the Shopify app"


@pytest.fixture
def ctx():
    return ConnectorContext(company_id="test-co", access_token="shpat_old",
                            store_handle="test-store.myshopify.com")


def _gid(kind: str, n: int) -> str:
    return f"gid://shopify/{kind}/{n}"


def _conn(nodes: list, has_next: bool = False, cursor: str | None = None) -> dict:
    """A GraphQL connection carrying both the nodes and the edges forms."""
    return {"nodes": nodes, "edges": [{"node": n, "cursor": f"c{i}"} for i, n in enumerate(nodes)],
            "pageInfo": {"hasNextPage": has_next, "endCursor": cursor}}


def _money(amount: str, code: str = "USD") -> dict:
    return {"shopMoney": {"amount": amount, "currencyCode": code}}


# -- The same store as REST JSON (the shapes the connector imported until now) --

REST_PRODUCTS = [
    {"id": 101, "title": "Linen shirt", "updated_at": "2026-11-01T10:00:00+00:00",
     "images": [{"id": 902, "src": "https://cdn.example.com/b.jpg", "alt": "back", "position": 2},
                {"id": 901, "src": "https://cdn.example.com/a.jpg", "alt": "front", "position": 1}],
     "variants": [
         {"id": 1011, "title": "Small", "sku": "LS-S ", "price": "39.50",
          "updated_at": "2026-11-02T10:00:00+00:00", "inventory_quantity": 7, "inventory_management": "shopify"},
         {"id": 1012, "title": "Large", "sku": "LS-L", "price": "41.00",
          "updated_at": "2026-11-03T10:00:00+00:00", "inventory_quantity": 0, "inventory_management": None},
     ]},
    {"id": 102, "title": "Gift card", "updated_at": "2026-11-04T10:00:00+00:00", "images": [],
     "variants": [{"id": 1021, "title": "Default Title", "sku": "", "price": "25.00",
                   "updated_at": "2026-11-04T10:00:00+00:00", "inventory_quantity": 3,
                   "inventory_management": None}]},
]

REST_ORDERS = [
    {"id": 5001, "name": "#1001", "financial_status": "paid", "currency": "USD", "total_price": "81.00",
     "created_at": "2026-11-05T09:00:00+00:00",
     "line_items": [{"title": "Linen shirt", "quantity": 2, "price": "39.50"},
                    {"title": "Shipping box", "quantity": 1, "price": "2.00"}]},
    {"id": 5002, "name": "#1002", "financial_status": "pending", "currency": "EUR", "total_price": "25.00",
     "created_at": "2026-11-06T09:00:00+00:00",
     "line_items": [{"title": "Gift card", "quantity": 1, "price": "25.00"}]},
]

REST_CUSTOMERS = [
    {"id": 7001, "first_name": "Ada", "last_name": "Buyer", "email": "ada@example.com", "phone": None,
     "addresses": [{"phone": "+15550100", "city": "Springfield", "country": "United States"}]},
    {"id": 7002, "first_name": "", "last_name": "", "email": "b@example.com", "phone": "+15550101",
     "addresses": []},
]


# -- The same store as GraphQL --

GQL_PRODUCTS_PAGE_1 = [
    {"id": _gid("Product", 101), "legacyResourceId": "101", "title": "Linen shirt",
     "updatedAt": "2026-11-01T10:00:00Z",
     "media": _conn([{"id": _gid("MediaImage", 901), "image": {"url": "https://cdn.example.com/a.jpg", "altText": "front"}},
                     {"id": _gid("MediaImage", 902), "image": {"url": "https://cdn.example.com/b.jpg", "altText": "back"}}]),
     "variants": _conn([
         {"id": _gid("ProductVariant", 1011), "legacyResourceId": "1011", "title": "Small", "sku": "LS-S ",
          "price": "39.50", "updatedAt": "2026-11-02T10:00:00Z", "inventoryQuantity": 7,
          "inventoryItem": {"id": _gid("InventoryItem", 3011), "tracked": True}},
         {"id": _gid("ProductVariant", 1012), "legacyResourceId": "1012", "title": "Large", "sku": "LS-L",
          "price": "41.00", "updatedAt": "2026-11-03T10:00:00Z", "inventoryQuantity": 0,
          "inventoryItem": {"id": _gid("InventoryItem", 3012), "tracked": False}},
     ])},
]
GQL_PRODUCTS_PAGE_2 = [
    {"id": _gid("Product", 102), "legacyResourceId": "102", "title": "Gift card",
     "updatedAt": "2026-11-04T10:00:00Z", "media": _conn([]),
     "variants": _conn([{"id": _gid("ProductVariant", 1021), "legacyResourceId": "1021", "title": "Default Title",
                         "sku": "", "price": "25.00", "updatedAt": "2026-11-04T10:00:00Z",
                         "inventoryQuantity": 3,
                         "inventoryItem": {"id": _gid("InventoryItem", 3021), "tracked": False}}])},
]

GQL_ORDERS = [
    {"id": _gid("Order", 5001), "legacyResourceId": "5001", "name": "#1001", "displayFinancialStatus": "PAID",
     "currencyCode": "USD", "createdAt": "2026-11-05T09:00:00Z", "totalPriceSet": _money("81.00"),
     "lineItems": _conn([{"title": "Linen shirt", "quantity": 2, "originalUnitPriceSet": _money("39.50")},
                         {"title": "Shipping box", "quantity": 1, "originalUnitPriceSet": _money("2.00")}])},
    {"id": _gid("Order", 5002), "legacyResourceId": "5002", "name": "#1002", "displayFinancialStatus": "PENDING",
     "currencyCode": "EUR", "createdAt": "2026-11-06T09:00:00Z", "totalPriceSet": _money("25.00", "EUR"),
     "lineItems": _conn([{"title": "Gift card", "quantity": 1, "originalUnitPriceSet": _money("25.00", "EUR")}])},
]

GQL_CUSTOMERS = [
    {"id": _gid("Customer", 7001), "legacyResourceId": "7001", "firstName": "Ada", "lastName": "Buyer",
     "defaultEmailAddress": {"emailAddress": "ada@example.com"}, "defaultPhoneNumber": None,
     "addressesV2": _conn([{"phone": "+15550100", "city": "Springfield", "country": "United States"}])},
    {"id": _gid("Customer", 7002), "legacyResourceId": "7002", "firstName": "", "lastName": "",
     "defaultEmailAddress": {"emailAddress": "b@example.com"}, "defaultPhoneNumber": {"phoneNumber": "+15550101"},
     "addressesV2": _conn([])},
]


def _graphql_store(calls: list, *, refuse_tokens=(), inventory_errors=None, stock_nodes=None):
    """A respx side effect answering the Admin GraphQL endpoint for this store. Each call
    is recorded as (token, query, variables). ``stock_nodes`` maps a variant gid to what
    Shopify answers for it in a ``nodes`` read (absent: null, the variant is gone);
    ``inventory_errors`` maps an inventory item gid to Shopify's refusal of its quantity."""

    def answer(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("X-Shopify-Access-Token")
        body = json.loads(request.content or b"{}")
        query, variables = body.get("query", ""), body.get("variables") or {}
        calls.append((token, query, variables))
        if token in refuse_tokens:
            return httpx.Response(401, json={"errors": "[API] Invalid API key or access token"})
        if "nodes(" in query:
            return httpx.Response(200, json={"data": {"nodes": [
                (stock_nodes or {}).get(gid) for gid in variables["ids"]]}})
        if "inventorySetQuantities" in query:
            item = variables["input"]["quantities"][0]["inventoryItemId"]
            refused = (inventory_errors or {}).get(item)
            return httpx.Response(200, json={"data": {"inventorySetQuantities": {
                "inventoryAdjustmentGroup": None if refused else {"id": "gid://shopify/InventoryAdjustmentGroup/1"},
                "userErrors": refused or []}}})
        if "products" in query:
            second = bool(variables.get("after"))
            nodes = GQL_PRODUCTS_PAGE_2 if second else GQL_PRODUCTS_PAGE_1
            return httpx.Response(200, json={"data": {"products": _conn(
                nodes, has_next=not second, cursor=None if second else "p1")}})
        if "orders" in query:
            return httpx.Response(200, json={"data": {"orders": _conn(GQL_ORDERS)}})
        if "customers" in query:
            return httpx.Response(200, json={"data": {"customers": _conn(GQL_CUSTOMERS)}})
        return httpx.Response(400, json={"errors": [{"message": "unexpected query"}]})

    return answer


def _product_view(p) -> dict:
    """Everything an imported variant carries, the product's images as the item's files."""
    files = [{**f, "remote_id": str(f["remote_id"])}
             for f in ShopifyConnector._product_files(p.extra["product"])]
    return {"key": p.key, "product_id": p.product_id, "variation_id": p.variation_id, "sku": p.sku,
            "name": p.name, "price": p.price, "stock": p.stock,
            "modified": p.modified.timestamp() if p.modified else None,
            "inventory_quantity": p.extra.get("inventory_quantity"),
            "tracked": p.extra.get("inventory_management") == "shopify", "files": files}


def _order_view(o: dict) -> dict:
    """The fields the invoice import reads from an order (celerp_docs upsert_order_from_shopify)."""
    return {"id": str(o["id"]), "name": o.get("name"), "financial_status": o.get("financial_status", "pending"),
            "currency": o.get("currency"), "total_price": str(o.get("total_price")),
            "line_items": [{"title": li.get("title", ""), "quantity": li.get("quantity"),
                            "price": str(li.get("price"))} for li in o.get("line_items", [])]}


def _customer_view(c: dict) -> dict:
    """The fields the contact import reads from a customer (celerp_contacts upsert_contact_from_shopify)."""
    addr = (c.get("addresses") or [{}])[0]
    return {"id": str(c["id"]), "first_name": c.get("first_name", ""), "last_name": c.get("last_name", ""),
            "email": c.get("email"), "phone": c.get("phone") or addr.get("phone"),
            "city": addr.get("city"), "country": addr.get("country")}


async def test_graphql_products_parity(ctx):
    calls: list = []
    with respx.mock(assert_all_called=False) as mock:
        mock.post(GRAPHQL).mock(side_effect=_graphql_store(calls))
        got = await ShopifyConnector()._store_products(ctx, None)

    # The REST view of the same store, reduced exactly as the connector reduced it until now.
    expected = [
        {"key": "101:1011", "product_id": "101", "variation_id": "1011", "sku": "LS-S", "name": "Linen shirt - Small",
         "price": 39.5, "stock": 7.0, "inventory_quantity": 7, "tracked": True},
        {"key": "101:1012", "product_id": "101", "variation_id": "1012", "sku": "LS-L", "name": "Linen shirt - Large",
         "price": 41.0, "stock": None, "inventory_quantity": 0, "tracked": False},
        {"key": "102:1021", "product_id": "102", "variation_id": "1021", "sku": "", "name": "Gift card",
         "price": 25.0, "stock": None, "inventory_quantity": 3, "tracked": False},
    ]
    files_101 = [{"url": "https://cdn.example.com/a.jpg", "filename": "front", "tag": "product_images",
                  "is_hero": True, "remote_id": "901"},
                 {"url": "https://cdn.example.com/b.jpg", "filename": "back", "tag": "product_images",
                  "is_hero": False, "remote_id": "902"}]
    views = [_product_view(p) for p in got]
    assert [{k: v for k, v in view.items() if k not in ("files", "modified")} for view in views] == expected
    assert views[0]["files"] == files_101 and views[1]["files"] == files_101 and views[2]["files"] == []
    rest_modified = [1793613600.0, 1793700000.0, 1793786400.0]  # the variants' updated_at
    assert [view["modified"] for view in views] == rest_modified
    assert all(c[0] == "shpat_old" for c in calls) and len(calls) == 2
    assert calls[1][2].get("after") == "p1"  # the second page follows the cursor, not a Link header


async def test_graphql_orders_contacts_parity(ctx, monkeypatch):
    calls: list = []
    orders_seen: list[dict] = []
    customers_seen: list[dict] = []

    async def take_order(company_id, order, first_sync=None):
        orders_seen.append(order)
        return "created"

    async def take_customer(company_id, customer):
        customers_seen.append(customer)
        return "created"

    monkeypatch.setattr("celerp.connectors.upsert.upsert_order_from_shopify", take_order)
    monkeypatch.setattr("celerp.connectors.upsert.upsert_contact_from_shopify", take_customer)
    connector = ShopifyConnector()
    with respx.mock(assert_all_called=False) as mock:
        mock.post(GRAPHQL).mock(side_effect=_graphql_store(calls))
        # The module guard (needs_modules) is not what this test is about: call past it.
        orders = await ShopifyConnector.sync_orders.__wrapped__(connector, ctx)
        contacts = await ShopifyConnector.sync_contacts.__wrapped__(connector, ctx)

    assert orders.errors is None and contacts.errors is None
    assert [_order_view(o) for o in orders_seen] == [_order_view(o) for o in REST_ORDERS]
    assert [_customer_view(c) for c in customers_seen] == [_customer_view(c) for c in REST_CUSTOMERS]
    assert any("orders" in q for _, q, _ in calls) and any("customers" in q for _, q, _ in calls)


def _stock_row(n: int, quantity: int, *, variant: int | None = None, sku: str | None = None) -> dict:
    """An outbound row as the stock push receives it, built by its one producer from an
    item linked to Shopify product 100+n, variant ``variant`` (none: linked without one)."""
    from celerp_inventory.services import _outbound_row
    link = {"product_id": str(100 + n), "sync_enabled": True}
    if variant is not None:
        link["variant_id"] = str(variant)
    item = SimpleNamespace(entity_id=f"item:{n}", state={
        "sku": sku or f"A{n}", "name": f"Mug {n}", "quantity": quantity, "external_links": {"shopify": link}})
    return _outbound_row(item, "shopify", float(quantity), 1)


def _variant(n: int, *, tracked=True, locations=(999,)) -> dict:
    return {"id": _gid("ProductVariant", n), "inventoryItem": {
        "id": _gid("InventoryItem", 3000 + n), "tracked": tracked,
        "inventoryLevels": {"nodes": [{"stockedAt": {"id": _gid("Location", loc)}} for loc in locations]}}}


async def _push_stock(ctx, rows, calls, **store):
    with patch("celerp.connectors.upsert.list_items_with_external_id", new=AsyncMock(return_value=rows)):
        with respx.mock(assert_all_called=False) as mock:
            mock.post(GRAPHQL).mock(side_effect=_graphql_store(calls, **store))
            return await ShopifyConnector.sync_inventory_out.__wrapped__(ShopifyConnector(), ctx)


def _quantities_sent(calls) -> list[dict]:
    return [v["input"]["quantities"][0] for _, q, v in calls if "inventorySetQuantities" in q]


@pytest.mark.usefixtures("inside_execution")
async def test_stock_push_sets_each_linked_item_at_its_one_location(ctx):
    rows = [_stock_row(1, 10, variant=11), _stock_row(2, 5, variant=12)]
    calls: list = []
    result = await _push_stock(ctx, rows, calls, stock_nodes={
        _gid("ProductVariant", 11): _variant(11), _gid("ProductVariant", 12): _variant(12, locations=(998,))})

    assert result.entity == SyncEntity.INVENTORY and result.direction == SyncDirection.OUTBOUND
    assert result.updated == 2 and result.skipped == 0
    assert result.errors is None and result.attention == []
    assert _quantities_sent(calls) == [
        {"inventoryItemId": _gid("InventoryItem", 3011), "locationId": _gid("Location", 999), "quantity": 10},
        {"inventoryItemId": _gid("InventoryItem", 3012), "locationId": _gid("Location", 998), "quantity": 5}]
    reads = [v["ids"] for _, q, v in calls if "nodes(" in q]
    assert reads == [[_gid("ProductVariant", 11), _gid("ProductVariant", 12)]]


@pytest.mark.usefixtures("inside_execution")
async def test_stock_push_reports_each_skipped_item_with_its_reason(ctx):
    rows = [_stock_row(1, 10), _stock_row(2, 4, variant=12), _stock_row(3, 4, variant=13),
            _stock_row(4, 4, variant=14), _stock_row(5, 4, variant=15)]
    calls: list = []
    result = await _push_stock(ctx, rows, calls, stock_nodes={
        _gid("ProductVariant", 13): _variant(13, tracked=False),
        _gid("ProductVariant", 14): _variant(14, locations=()),
        _gid("ProductVariant", 15): _variant(15, locations=(998, 999))})

    assert result.updated == 0 and result.skipped == 5 and result.errors is None
    assert _quantities_sent(calls) == []
    assert [(e["id"], e["label"], e["kind"]) for e in result.attention] == [
        (f"item:{n}", f"Mug {n}", "stock") for n in range(1, 6)]
    reasons = [e["reason"] for e in result.attention]
    assert "not to one of its variants" in reasons[0]
    assert "no longer exists" in reasons[1]
    assert "does not track stock" in reasons[2]
    assert "at any location" in reasons[3]
    assert "more than one location" in reasons[4]
    assert all("Shopify" in r and "{" not in r for r in reasons)


@pytest.mark.usefixtures("inside_execution")
async def test_graphql_inventory_set_user_errors_reported(ctx):
    rows = [_stock_row(1, 10, variant=11), _stock_row(2, 5, variant=12)]
    refusal = [{"field": ["input", "quantities", "0", "quantity"], "message": "Quantity exceeds the maximum",
                "code": "INVALID_QUANTITY"}]
    calls: list = []
    result = await _push_stock(ctx, rows, calls, inventory_errors={_gid("InventoryItem", 3011): refusal},
                               stock_nodes={_gid("ProductVariant", 11): _variant(11),
                                            _gid("ProductVariant", 12): _variant(12)})

    assert len(_quantities_sent(calls)) == 2
    assert result.updated == 1
    assert result.errors and len(result.errors) == 1
    assert "A1" in result.errors[0] and "Quantity exceeds the maximum" in result.errors[0]


@pytest.mark.usefixtures("inside_execution")
async def test_stock_push_names_a_failed_location_read_and_sends_nothing(ctx):
    calls: list = []
    with patch("celerp.connectors.relay_token.fetch_context", new=AsyncMock(return_value=None)):
        result = await _push_stock(ctx, [_stock_row(1, 10, variant=11)], calls, refuse_tokens=("shpat_old",))

    assert result.updated == 0 and _quantities_sent(calls) == []
    assert result.errors and len(result.errors) == 1 and RECONNECT in result.errors[0]


async def test_graphql_401_refetches_token_once(ctx, monkeypatch):
    refreshed = ConnectorContext(company_id="test-co", access_token="shpat_new",
                                 store_handle="test-store.myshopify.com")
    refetch = AsyncMock(return_value=refreshed)
    monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", refetch)

    # The old token is refused, the fetched one works: one refetch, the read succeeds.
    calls: list = []
    with respx.mock(assert_all_called=False) as mock:
        mock.post(GRAPHQL).mock(side_effect=_graphql_store(calls, refuse_tokens={"shpat_old"}))
        got = await ShopifyConnector()._store_products(ctx, None)
    assert refetch.await_count == 1
    assert refetch.await_args.args[:2] == ("test-co", "shopify")
    assert [c[0] for c in calls][:2] == ["shpat_old", "shpat_new"]
    assert len(got) == 3

    # The fetched token is kept for the rest of the run.
    assert ctx.access_token == "shpat_new"

    # Both tokens refused: one refetch, then the store must be reconnected.
    ctx = ConnectorContext(company_id="test-co", access_token="shpat_old",
                           store_handle="test-store.myshopify.com")
    refetch.reset_mock()
    calls.clear()
    monkeypatch.setattr("celerp.connectors.upsert.upsert_contact_from_shopify", AsyncMock(return_value="created"))
    with respx.mock(assert_all_called=False) as mock:
        mock.post(GRAPHQL).mock(side_effect=_graphql_store(calls, refuse_tokens={"shpat_old", "shpat_new"}))
        result = await ShopifyConnector.sync_contacts.__wrapped__(ShopifyConnector(), ctx)
    assert refetch.await_count == 1
    assert [c[0] for c in calls] == ["shpat_old", "shpat_new"]
    assert result.errors and any(RECONNECT in e for e in result.errors)
