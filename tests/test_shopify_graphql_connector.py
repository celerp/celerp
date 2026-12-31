# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The Shopify connector reads and writes the store through the Admin GraphQL API
(2026-10). The same store, given once as REST JSON and once as GraphQL, must import
exactly the same products, orders and customers; a write Shopify refuses item by item
is named per item; a refused token is fetched again once, then the store must be
reconnected."""
from __future__ import annotations

import copy
import json
import os
import random
from types import SimpleNamespace

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import httpx
import pytest
import respx
from unittest.mock import AsyncMock, patch

from celerp.connectors.base import ConnectorContext, SyncDirection, SyncEntity
from celerp.connectors.shopify import ShopifyConnector
from connector_test_support import connector_session, inside_execution  # noqa: F401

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
    {"id": 5003, "name": "#1003", "financial_status": "partially_refunded", "currency": "USD",
     "total_price": "60.00", "total_outstanding": "20.00", "created_at": "2026-11-07T09:00:00+00:00",
     "refunds": [{"id": 8801}, {"id": 8802}],
     "line_items": [{"title": "Linen shirt", "quantity": 1, "price": "60.00"}]},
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
          "inventoryItem": {"id": _gid("InventoryItem", 3011), "tracked": True,
                            "inventoryLevels": _conn([{"stockedAt": {"id": _gid("Location", 999)}}])}},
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
     "shippingLines": _conn([]), "lineItems": _conn([{"title": "Linen shirt", "quantity": 2, "originalUnitPriceSet": _money("39.50")},
                         {"title": "Shipping box", "quantity": 1, "originalUnitPriceSet": _money("2.00")}])},
    {"id": _gid("Order", 5002), "legacyResourceId": "5002", "name": "#1002", "displayFinancialStatus": "PENDING",
     "currencyCode": "EUR", "createdAt": "2026-11-06T09:00:00Z", "totalPriceSet": _money("25.00", "EUR"),
     "shippingLines": _conn([]), "lineItems": _conn([{"title": "Gift card", "quantity": 1, "originalUnitPriceSet": _money("25.00", "EUR")}])},
    {"id": _gid("Order", 5003), "legacyResourceId": "5003", "name": "#1003",
     "displayFinancialStatus": "PARTIALLY_REFUNDED", "currencyCode": "USD", "createdAt": "2026-11-07T09:00:00Z",
     "totalPriceSet": _money("60.00"), "totalOutstandingSet": _money("20.00"),
     "refunds": [{"id": _gid("Refund", 8801), "legacyResourceId": "8801", "refundLineItems": _conn([])},
                 {"id": _gid("Refund", 8802), "legacyResourceId": "8802", "refundLineItems": _conn([])}],
     "shippingLines": _conn([]), "lineItems": _conn([{"title": "Linen shirt", "quantity": 1, "originalUnitPriceSet": _money("60.00")}])},
]

GQL_CUSTOMERS = [
    {"id": _gid("Customer", 7001), "legacyResourceId": "7001", "firstName": "Ada", "lastName": "Buyer",
     "defaultEmailAddress": {"emailAddress": "ada@example.com"}, "defaultPhoneNumber": None,
     "addressesV2": _conn([{"phone": "+15550100", "city": "Springfield", "country": "United States"}])},
    {"id": _gid("Customer", 7002), "legacyResourceId": "7002", "firstName": "", "lastName": "",
     "defaultEmailAddress": {"emailAddress": "b@example.com"}, "defaultPhoneNumber": {"phoneNumber": "+15550101"},
     "addressesV2": _conn([])},
]


def _graphql_store(calls: list, *, refuse_tokens=(), inventory_errors=None, stock_nodes=None, sales=None, held=None):
    """A respx side effect answering the Admin GraphQL endpoint for this store. Each call
    is recorded as (token, query, variables). ``stock_nodes`` maps a variant gid to what
    Shopify answers for it in a ``nodes`` read (absent: null, the variant is gone), each
    level answering the available quantity the store holds; ``inventory_errors`` maps an
    inventory item gid to Shopify's refusal of its quantity; ``sales`` maps an inventory
    item gid to how many reads of it are each followed by a sale of one in the store.
    A stock set is held to the Admin GraphQL 2026-10 contract of inventorySetQuantities:
    without the @idempotent key or a changeFromQuantity on each quantity it is refused, and
    a changeFromQuantity other than the held quantity is answered CHANGE_FROM_QUANTITY_STALE.
    ``held`` is the store's quantities, kept across runs when the caller passes its own."""
    held = {} if held is None else held
    sales = dict(sales or {})

    def level_view(level: dict, item: str) -> dict:
        place = (item, level["stockedAt"]["id"])
        held.setdefault(place, level["available"])
        return {"stockedAt": level["stockedAt"],
                "quantities": [{"name": "available", "quantity": held[place]}]}

    def variant_view(node):
        if not node:
            return node
        inventory = dict(node["inventoryItem"])
        inventory["inventoryLevels"] = {"nodes": [
            level_view(level, inventory["id"]) for level in inventory["inventoryLevels"]["nodes"]]}
        for level in inventory["inventoryLevels"]["nodes"]:
            if sales.get(inventory["id"]):
                sales[inventory["id"]] -= 1
                held[(inventory["id"], level["stockedAt"]["id"])] -= 1
        return {**node, "inventoryItem": inventory}

    def set_quantities(query: str, variables: dict) -> httpx.Response:
        quantities = variables["input"]["quantities"]
        if ("@idempotent(key: $idempotencyKey)" not in query or not variables.get("idempotencyKey")
                or "ignoreCompareQuantity" in variables["input"]
                or any("changeFromQuantity" not in q for q in quantities)):
            return httpx.Response(200, json={"errors": [{"message": "inventorySetQuantities 2026-10 body required"}]})
        item = quantities[0]["inventoryItemId"]
        refused = (inventory_errors or {}).get(item)
        place = (item, quantities[0]["locationId"])
        if not refused and quantities[0]["changeFromQuantity"] != held.get(place):
            refused = [{"field": ["input", "quantities", "0", "changeFromQuantity"], "code": "CHANGE_FROM_QUANTITY_STALE",
                        "message": "The quantity has changed since it was read"}]
        if not refused:
            held[place] = quantities[0]["quantity"]
        return httpx.Response(200, json={"data": {"inventorySetQuantities": {
            "inventoryAdjustmentGroup": None if refused else {"id": "gid://shopify/InventoryAdjustmentGroup/1"},
            "userErrors": refused or []}}})

    def answer(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("X-Shopify-Access-Token")
        body = json.loads(request.content or b"{}")
        query, variables = body.get("query", ""), body.get("variables") or {}
        calls.append((token, query, variables))
        if token in refuse_tokens:
            return httpx.Response(401, json={"errors": "[API] Invalid API key or access token"})
        if "nodes(" in query:
            return httpx.Response(200, json={"data": {"nodes": [
                variant_view((stock_nodes or {}).get(gid)) for gid in variables["ids"]]}})
        if "inventorySetQuantities" in query:
            return set_quantities(query, variables)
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
            "name": p.name, "price": p.price, "stock": p.stock, "stock_at": p.stock_at,
            "modified": p.modified.timestamp() if p.modified else None,
            "inventory_quantity": p.extra.get("inventory_quantity"),
            "tracked": p.extra.get("inventory_management") == "shopify", "files": files}


def _order_view(o: dict) -> dict:
    """The fields the invoice import reads from an order (celerp_docs upsert_order_from_shopify)."""
    return {"id": str(o["id"]), "name": o.get("name"), "financial_status": o.get("financial_status", "pending"),
            "currency": o.get("currency"), "total_price": str(o.get("total_price")),
            "total_outstanding": o.get("total_outstanding"),
            "refunds": [str(r.get("id")) for r in o.get("refunds") or []],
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
        got, _ = await ShopifyConnector()._store_products(ctx, None)

    # The REST view of the same store, reduced exactly as the connector reduced it until now.
    expected = [
        {"key": "101:1011", "product_id": "101", "variation_id": "1011", "sku": "LS-S", "name": "Linen shirt - Small",
         "price": 39.5, "stock": 7.0,
         "stock_at": {"inventory_item": _gid("InventoryItem", 3011), "location": _gid("Location", 999)},
         "inventory_quantity": 7, "tracked": True},
        {"key": "101:1012", "product_id": "101", "variation_id": "1012", "sku": "LS-L", "name": "Linen shirt - Large",
         "price": 41.0, "stock": None, "stock_at": {}, "inventory_quantity": 0, "tracked": False},
        {"key": "102:1021", "product_id": "102", "variation_id": "1021", "sku": "", "name": "Gift card",
         "price": 25.0, "stock": None, "stock_at": {}, "inventory_quantity": 3, "tracked": False},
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

    async def take_customer(company_id, customer, *, store):
        assert store == ctx.store_handle
        customers_seen.append(customer)
        return "created"

    monkeypatch.setattr("celerp.connectors.upsert.upsert_order_from_shopify", take_order)
    monkeypatch.setattr("celerp.connectors.upsert.upsert_contact_from_shopify", take_customer)

    async def no_drafts(company_id, connector, refused=None):
        return []

    # The document store is stubbed, so no draft waits for Issue.
    monkeypatch.setattr("celerp.connectors.upsert.invoices_awaiting_issue", no_drafts)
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
    # What the import reads of a partly paid or refunded order is asked of the store.
    assert all("totalOutstandingSet" in q and "refunds" in q for _, q, _ in calls if "orders(" in q), calls


def test_an_order_states_what_the_shop_received_refunded_and_still_has_owing():
    """The order record carries the store's own settlement figures in its shop currency: the
    current total after edits and returns, what it received before returns, what it refunded,
    what is still owing, a cancellation, and the day of the last successful sale or capture. A
    figure in another currency proves nothing and is left out, never read as the order's."""
    from celerp.connectors.shopify import _ORDERS, _order_record

    query = _ORDERS.query
    for field in ("currentTotalPriceSet", "totalReceivedSet", "totalRefundedSet", "totalOutstandingSet",
                  "cancelledAt", "transactions"):
        assert field in query, field
    node = {"id": _gid("Order", 5004), "legacyResourceId": "5004", "name": "#1004",
            "displayFinancialStatus": "PARTIALLY_REFUNDED", "currencyCode": "USD",
            "createdAt": "2026-11-08T09:00:00Z", "cancelledAt": None,
            "totalPriceSet": _money("100.00"), "currentTotalPriceSet": _money("70.00"),
            "totalReceivedSet": _money("100.00"), "totalRefundedSet": _money("30.00"),
            "totalOutstandingSet": _money("0.00", "EUR"),
            "transactions": [
                {"kind": "AUTHORIZATION", "status": "SUCCESS", "processedAt": "2026-11-08T09:00:00Z"},
                {"kind": "CAPTURE", "status": "SUCCESS", "processedAt": "2026-11-09T10:00:00Z"},
                {"kind": "CAPTURE", "status": "FAILURE", "processedAt": "2026-11-11T10:00:00Z"},
                {"kind": "REFUND", "status": "SUCCESS", "processedAt": "2026-11-12T10:00:00Z"}],
            "refunds": [{"legacyResourceId": "8803"}],
            "shippingLines": _conn([]), "lineItems": _conn([{"title": "Linen shirt", "quantity": 1, "originalUnitPriceSet": _money("100.00")}])}
    record = _order_record(node)
    assert (record["total_price"], record["current_total_price"], record["total_received"],
            record["total_refunded"], record["total_outstanding"], record["cancelled_at"],
            record["paid_on"]) == ("100.00", "70.00", "100.00", "30.00", None, None, "2026-11-09T10:00:00Z")


def test_an_order_states_each_part_of_what_it_charged():
    """The order record carries what each part of the order charged in shop money, so the invoice
    can add up to the total: every discount allocated to a line, the taxes on a line and on
    shipping, each shipping line after its discount, the order's tax, duties and other fees, and
    whether its prices include tax. A figure in another currency is left out."""
    from celerp.connectors.shopify import _ORDERS, _order_record

    query = _ORDERS.query + " ".join(n.page_query for n in _ORDERS.nested)
    for field in ("taxesIncluded", "totalTaxSet", "originalTotalDutiesSet", "originalTotalAdditionalFeesSet",
                  "shippingLines", "discountedPriceSet", "discountAllocations", "allocatedAmountSet", "taxLines"):
        assert field in query, field
    node = {"id": _gid("Order", 5005), "legacyResourceId": "5005", "name": "#1005",
            "displayFinancialStatus": "PENDING", "currencyCode": "USD", "createdAt": "2026-11-08T09:00:00Z",
            "totalPriceSet": _money("121.00"), "taxesIncluded": False, "totalTaxSet": _money("6.00"),
            "originalTotalDutiesSet": _money("4.00"), "originalTotalAdditionalFeesSet": _money("1.00", "EUR"),
            "shippingLines": _conn([{"title": "Post", "discountedPriceSet": _money("5.00"),
                                     "taxLines": [{"priceSet": _money("1.00")}]}]),
            "lineItems": _conn([{"title": "Linen shirt", "quantity": 2, "originalUnitPriceSet": _money("60.00"),
                                 "discountAllocations": [{"allocatedAmountSet": _money("10.00")}],
                                 "taxLines": [{"priceSet": _money("5.00")}]}])}
    record = _order_record(node)
    assert (record["taxes_included"], record["total_tax"], record["total_duties"],
            record["total_additional_fees"]) == (False, "6.00", "4.00", None)
    assert record["shipping_lines"] == [{"title": "Post", "discounted_price": "5.00", "tax_lines": [{"price": "1.00"}]}]
    [line] = record["line_items"]
    assert (line["price"], line["discount_allocations"], line["tax_lines"]) == (
        "60.00", [{"amount": "10.00"}], [{"price": "5.00"}])


def _stock_row(n: int, quantity: float, *, variant: int | None = None, sku: str | None = None,
               agreed: int | None = None, location: int = 999, link: dict | None = None) -> dict:
    """An outbound row as the stock push receives it, built by its one producer from an
    item linked to Shopify product 100+n, variant ``variant`` (none: linked without one).
    ``agreed`` is the quantity Celerp and the store last both held at the variant's
    inventory item and ``location``; ``link`` is a stored link to build the row from."""
    from celerp_inventory.services import _outbound_row
    if link is None:
        link = {"product_id": str(100 + n), "sync_enabled": True}
        if variant is not None:
            link["variant_id"] = str(variant)
        if agreed is not None:
            link["stock_agreed"] = {"inventory_item": _gid("InventoryItem", 3000 + variant),
                                    "location": _gid("Location", location), "available": agreed}
    item = SimpleNamespace(entity_id=f"item:{n}", state={
        "sku": sku or f"A{n}", "name": f"Mug {n}", "quantity": quantity,
        "external_links": {"shopify": copy.deepcopy(link)}})
    return _outbound_row(item, "shopify", float(quantity))


def _variant(n: int, *, tracked=True, locations=(999,), available=7) -> dict:
    """A variant as the store holds it, ``available`` in stock at each of its locations."""
    return {"id": _gid("ProductVariant", n), "inventoryItem": {
        "id": _gid("InventoryItem", 3000 + n), "tracked": tracked,
        "inventoryLevels": {"nodes": [{"stockedAt": {"id": _gid("Location", loc)}, "available": available}
                                      for loc in locations]}}}


class _Book:
    """Celerp's side across runs and restarts: each item's sellable quantity and its stored
    Shopify link. ``record`` keeps record_link_push's contract: refused for a link moved to
    another store variant, otherwise the updates are merged into the stored link."""

    def __init__(self, *rows: dict):
        self.quantity = {r["entity_id"]: r["quantity"] for r in rows}
        self.links = {r["entity_id"]: copy.deepcopy(r["external_link"]) for r in rows}
        self.records: list[tuple[str, dict]] = []

    def rows(self) -> list[dict]:
        return [_stock_row(int(eid.split(":")[1]), self.quantity[eid], link=self.links[eid]) for eid in self.links]

    async def record(self, ctx, platform, item, link, updates):
        stored = self.links[item["entity_id"]]
        if platform != "shopify" or (stored["product_id"], stored.get("variant_id")) != (
                link["product_id"], link.get("variant_id")):
            raise ValueError("the link moved to another store variant")
        self.records.append((item["entity_id"], copy.deepcopy(updates)))
        stored.update(copy.deepcopy(updates))

    def agreed(self, n: int):
        return (self.links[f"item:{n}"].get("stock_agreed") or {}).get("available")

    def pending(self, n: int):
        return self.links[f"item:{n}"].get("stock_pending")


async def _push_stock(ctx, book, calls, *, reviewed=None, answer=None, **store):
    """One stock push run over ``book`` (a _Book, or rows a fresh one is made of) against
    the store; ``reviewed`` is the first sync's reviewed store figure per item; ``answer``
    wraps the store's answer (a lost answer, Shopify's idempotency)."""
    book = book if isinstance(book, _Book) else _Book(*book)
    side_effect = _graphql_store(calls, **store)
    if answer is not None:
        side_effect = answer(side_effect)
    with patch("celerp.connectors.upsert.list_items_with_external_id", new=AsyncMock(return_value=book.rows())), \
            patch("celerp.connectors.upsert.record_link_push", new=book.record), \
            patch("celerp.connectors.upsert.items_awaiting_shop_sync", new=AsyncMock(return_value=[])), \
            patch("celerp.connectors.upsert.repeated_sku_entries", new=AsyncMock(return_value=[])), \
            patch("celerp.connectors.upsert.first_sync_reviewed_stock", create=True,
                  new=AsyncMock(return_value=reviewed or {})):
        with respx.mock(assert_all_called=False) as mock:
            mock.post(GRAPHQL).mock(side_effect=side_effect)
            return await ShopifyConnector.sync_inventory_out.__wrapped__(ShopifyConnector(), ctx)


def _sets_sent(calls) -> list[tuple[str, dict]]:
    return [(q, v) for _, q, v in calls if "inventorySetQuantities" in q]


def _quantities_sent(calls) -> list[dict]:
    return [v["input"]["quantities"][0] for _, v in _sets_sent(calls)]


@pytest.mark.usefixtures("inside_execution")
async def test_stock_push_sets_each_linked_item_at_its_one_location(ctx):
    """Celerp's quantity changed since the store and Celerp last agreed, and the store has
    not moved: the quantity is set once, compare-and-set against the agreed figure, and the
    agreement advances to what was set."""
    book = _Book(_stock_row(1, 10, variant=11, agreed=7), _stock_row(2, 5, variant=12, agreed=4, location=998))
    calls: list = []
    result = await _push_stock(ctx, book, calls, stock_nodes={
        _gid("ProductVariant", 11): _variant(11),
        _gid("ProductVariant", 12): _variant(12, locations=(998,), available=4)})

    assert result.entity == SyncEntity.INVENTORY and result.direction == SyncDirection.OUTBOUND
    assert result.updated == 2 and result.skipped == 0
    assert result.errors is None and result.attention == []
    assert _quantities_sent(calls) == [
        {"inventoryItemId": _gid("InventoryItem", 3011), "locationId": _gid("Location", 999), "quantity": 10,
         "changeFromQuantity": 7},
        {"inventoryItemId": _gid("InventoryItem", 3012), "locationId": _gid("Location", 998), "quantity": 5,
         "changeFromQuantity": 4}]
    reads = [v["ids"] for _, q, v in calls if "nodes(" in q]
    assert reads == [[_gid("ProductVariant", 11), _gid("ProductVariant", 12)]]
    assert (book.agreed(1), book.agreed(2)) == (10, 5)
    assert book.links["item:2"]["stock_agreed"] == {
        "inventory_item": _gid("InventoryItem", 3012), "location": _gid("Location", 998), "available": 5}
    assert book.pending(1) is None and book.pending(2) is None


@pytest.mark.usefixtures("inside_execution")
async def test_stock_push_sends_the_2026_10_inventory_set_body(ctx):
    """The Admin GraphQL 2026-10 inventorySetQuantities contract: every quantity carries
    changeFromQuantity, the request carries the @idempotent key, and the pre-2026-07
    ignoreCompareQuantity opt-out is gone. The key names one intended set: a later push
    is a new set with its own key, even with the same item, location, target and read."""
    calls: list = []
    await _push_stock(ctx, [_stock_row(1, 10, variant=11, agreed=7)], calls,
                      stock_nodes={_gid("ProductVariant", 11): _variant(11)})
    again: list = []
    await _push_stock(ctx, [_stock_row(1, 10, variant=11, agreed=7)], again,
                      stock_nodes={_gid("ProductVariant", 11): _variant(11)})
    other_read: list = []
    await _push_stock(ctx, [_stock_row(1, 10, variant=11, agreed=6)], other_read,
                      stock_nodes={_gid("ProductVariant", 11): _variant(11, available=6)})
    other_target: list = []
    await _push_stock(ctx, [_stock_row(1, 9, variant=11, agreed=7)], other_target,
                      stock_nodes={_gid("ProductVariant", 11): _variant(11)})

    [(query, variables)] = _sets_sent(calls)
    assert "$idempotencyKey: String!" in query and "@idempotent(key: $idempotencyKey)" in query
    assert "ignoreCompareQuantity" not in variables["input"]
    assert variables["input"]["name"] == "available"
    assert [q["changeFromQuantity"] for q in variables["input"]["quantities"]] == [7]
    key = variables["idempotencyKey"]
    assert key and _sets_sent(again)[0][1]["idempotencyKey"] != key
    assert _sets_sent(other_read)[0][1]["idempotencyKey"] != key
    assert _sets_sent(other_target)[0][1]["idempotencyKey"] != key


def _executed_once(inner, executed: list, seen: dict):
    """Shopify's idempotency rule on top of the store: a stock set whose key was already
    executed (``seen``) is answered with the first result and changes nothing."""
    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        key = (body.get("variables") or {}).get("idempotencyKey")
        if "inventorySetQuantities" not in body.get("query", ""):
            return inner(request)
        if key in seen:
            return httpx.Response(200, json=seen[key])
        response = inner(request)
        seen[key] = response.json()
        executed.append(key)
        return response
    return answer


@pytest.mark.usefixtures("inside_execution")
async def test_a_later_stock_set_with_the_same_numbers_reaches_shopify(ctx):
    """Shopify executes a request once per idempotency key. A later push with the same
    item, location, target and read (both agreed at 3 again, Celerp received 2 more) is a
    new set: Shopify runs it, so the push never counts an update Shopify never made."""
    executed: list = []
    seen: dict = {}
    for _ in range(2):
        result = await _push_stock(ctx, [_stock_row(1, 5, variant=11, agreed=3)], [],
                                   answer=lambda inner: _executed_once(inner, executed, seen),
                                   stock_nodes={_gid("ProductVariant", 11): _variant(11, available=3)})
        assert result.updated == 1
    assert len(executed) == 2 and len(set(executed)) == 2


@pytest.mark.usefixtures("inside_execution")
async def test_a_resent_stock_set_keeps_its_key(ctx):
    """A set Shopify throttled (never ran) is sent again as the same request: the same
    idempotency key, so Shopify runs the one set once."""
    calls: list = []
    throttled: list = []

    def answer(inner):
        def throttle(request: httpx.Request) -> httpx.Response:
            if "inventorySetQuantities" in json.loads(request.content)["query"] and not throttled:
                throttled.append(json.loads(request.content)["variables"]["idempotencyKey"])
                return httpx.Response(200, json={"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}]})
            return inner(request)
        return throttle

    with patch("celerp.connectors.shopify.asyncio.sleep", new=AsyncMock()):
        result = await _push_stock(ctx, [_stock_row(1, 10, variant=11, agreed=7)], calls, answer=answer,
                                   stock_nodes={_gid("ProductVariant", 11): _variant(11)})

    assert result.updated == 1 and result.errors is None
    [(_, variables)] = _sets_sent(calls)
    assert throttled == [variables["idempotencyKey"]]


def _conflict(result, n: int) -> str:
    [entry] = [e for e in result.attention if e["id"] == f"item:{n}"]
    assert (entry["label"], entry["kind"]) == (f"Mug {n}", "stock")
    assert "{" not in entry["reason"]
    return entry["reason"]


@pytest.mark.usefixtures("inside_execution")
async def test_stock_push_holds_a_variant_whose_store_quantity_moved_during_the_set(ctx):
    """A sale in the store between the read and the set answers CHANGE_FROM_QUANTITY_STALE.
    The moved figure is no permission to overwrite the sale: no second set, the variant is
    held with both figures, the agreement stays, and a later run that reads the store
    again does not release it."""
    book = _Book(_stock_row(1, 10, variant=11, agreed=7))
    calls: list = []
    held: dict = {}
    result = await _push_stock(ctx, book, calls, held=held, sales={_gid("InventoryItem", 3011): 1},
                               stock_nodes={_gid("ProductVariant", 11): _variant(11)})

    assert [q["changeFromQuantity"] for q in _quantities_sent(calls)] == [7]
    assert result.updated == 0 and result.skipped == 1 and result.errors is None
    reason = _conflict(result, 1)
    assert "changed in Shopify" in reason and "6" in reason and "10" in reason
    assert book.agreed(1) == 7 and book.pending(1) is None
    assert held[(_gid("InventoryItem", 3011), _gid("Location", 999))] == 6

    again: list = []
    result = await _push_stock(ctx, book, again, held=held, stock_nodes={_gid("ProductVariant", 11): _variant(11)})
    assert _sets_sent(again) == [] and result.skipped == 1 and _conflict(result, 1)
    assert held[(_gid("InventoryItem", 3011), _gid("Location", 999))] == 6


@pytest.mark.usefixtures("inside_execution")
async def test_a_store_sale_since_the_last_agreement_is_never_overwritten(ctx):
    """Celerp and the store agreed at 10; the store sold one (9) and Celerp still holds 10.
    Neither this run nor any later one restores 10: the variant waits with both figures
    while the other variants sync. Once Celerp counts the sale (9) the two agree again
    without a set, and Celerp's next change (12) is set once from 9."""
    book = _Book(_stock_row(1, 10, variant=11, agreed=10), _stock_row(2, 5, variant=12, agreed=7))
    held = {(_gid("InventoryItem", 3011), _gid("Location", 999)): 9}
    nodes = {_gid("ProductVariant", 11): _variant(11), _gid("ProductVariant", 12): _variant(12)}
    for _ in range(3):
        calls: list = []
        result = await _push_stock(ctx, book, calls, held=held, stock_nodes=nodes)
        assert [q["inventoryItemId"] for q in _quantities_sent(calls)] in (
            [_gid("InventoryItem", 3012)], [])
        reason = _conflict(result, 1)
        assert "9" in reason and "10" in reason and "changed in Shopify" in reason
    assert held[(_gid("InventoryItem", 3011), _gid("Location", 999))] == 9
    assert held[(_gid("InventoryItem", 3012), _gid("Location", 999))] == 5 and book.agreed(2) == 5
    assert book.agreed(1) == 10

    book.quantity["item:1"] = 9.0
    calls = []
    result = await _push_stock(ctx, book, calls, held=held, stock_nodes=nodes)
    assert _sets_sent(calls) == [] and result.attention == [] and book.agreed(1) == 9

    book.quantity["item:1"] = 12.0
    calls = []
    result = await _push_stock(ctx, book, calls, held=held, stock_nodes=nodes)
    assert [(q["changeFromQuantity"], q["quantity"]) for q in _quantities_sent(calls)] == [(9, 12)]
    assert result.updated == 1 and book.agreed(1) == 12
    assert held[(_gid("InventoryItem", 3011), _gid("Location", 999))] == 12


@pytest.mark.usefixtures("inside_execution")
async def test_matching_figures_record_the_agreement_and_send_nothing(ctx):
    """A link from before agreements were kept, where the store and Celerp hold the same
    figure: nothing is sent, nothing is counted, and the agreement is recorded from the
    match, so Celerp's later changes sync without anyone reviewing the catalog again."""
    book = _Book(_stock_row(1, 7, variant=11))
    calls: list = []
    result = await _push_stock(ctx, book, calls, stock_nodes={_gid("ProductVariant", 11): _variant(11)})
    assert _sets_sent(calls) == [] and (result.updated, result.skipped) == (0, 0) and result.attention == []
    assert book.agreed(1) == 7

    calls = []
    result = await _push_stock(ctx, book, calls, stock_nodes={_gid("ProductVariant", 11): _variant(11)})
    assert _sets_sent(calls) == [] and len(book.records) == 1

    book.quantity["item:1"] = 8.0
    result = await _push_stock(ctx, book, calls, stock_nodes={_gid("ProductVariant", 11): _variant(11)})
    assert [(q["changeFromQuantity"], q["quantity"]) for q in _quantities_sent(calls)] == [(7, 8)]


@pytest.mark.usefixtures("inside_execution")
async def test_a_link_without_an_agreement_holds_differing_figures(ctx):
    """No agreement and no reviewed figure, and the two sides differ: nothing proves which
    is right, so nothing is sent and the variant waits with both figures."""
    book = _Book(_stock_row(1, 10, variant=11))
    calls: list = []
    result = await _push_stock(ctx, book, calls, stock_nodes={_gid("ProductVariant", 11): _variant(11)})
    assert _sets_sent(calls) == [] and result.skipped == 1 and book.records == []
    reason = _conflict(result, 1)
    assert "7" in reason and "10" in reason


@pytest.mark.usefixtures("inside_execution")
async def test_the_first_sync_reviewed_store_figure_lets_celerp_stock_through(ctx):
    """The person reviewed on the first sync's preview that the store's 7 becomes Celerp's
    10: the store still holds 7, so 10 is set once. Another item's store figure moved
    since the review (4 reviewed, 3 now): that sale is not overwritten."""
    book = _Book(_stock_row(1, 10, variant=11), _stock_row(2, 5, variant=12))
    calls: list = []
    result = await _push_stock(ctx, book, calls, reviewed={"item:1": _reviewed(11, 7), "item:2": _reviewed(12, 4)},
                               stock_nodes={
        _gid("ProductVariant", 11): _variant(11), _gid("ProductVariant", 12): _variant(12, available=3)})
    assert [(q["inventoryItemId"], q["changeFromQuantity"], q["quantity"]) for q in _quantities_sent(calls)] == [
        (_gid("InventoryItem", 3011), 7, 10)]
    assert book.agreed(1) == 10 and book.agreed(2) is None
    reason = _conflict(result, 2)
    assert "3" in reason and "5" in reason


def _reviewed(n: int, available: float, location: int = 999) -> dict:
    """The store figure the first sync's preview showed for variant ``n``, with where it was read."""
    return {"store": available, "celerp": 0, "at": {"inventory_item": _gid("InventoryItem", 3000 + n),
                                                     "location": _gid("Location", location)}}


@pytest.mark.usefixtures("inside_execution")
async def test_reviewed_figure_never_agrees_at_another_location(ctx):
    """The person reviewed the store's 7 at one location; the variant is now stocked only at
    another, which happens to hold 7 too. The review says nothing about that location, so
    Celerp's 10 is not set over it: the variant waits with both figures."""
    book = _Book(_stock_row(1, 10, variant=11))
    calls: list = []
    result = await _push_stock(ctx, book, calls, reviewed={"item:1": _reviewed(11, 7, location=998)},
                               stock_nodes={_gid("ProductVariant", 11): _variant(11)})
    assert _sets_sent(calls) == [] and result.skipped == 1 and book.agreed(1) is None
    reason = _conflict(result, 1)
    assert "7" in reason and "10" in reason


@pytest.mark.usefixtures("inside_execution")
async def test_a_moved_location_is_a_new_binding(ctx):
    """The agreement was at another location: it says nothing about this one. Differing
    figures wait; the same figure is a new agreement at the new location."""
    book = _Book(_stock_row(1, 10, variant=11, agreed=7, location=998))
    calls: list = []
    result = await _push_stock(ctx, book, calls, stock_nodes={_gid("ProductVariant", 11): _variant(11)})
    assert _sets_sent(calls) == [] and result.skipped == 1 and _conflict(result, 1)

    result = await _push_stock(ctx, book, calls, stock_nodes={_gid("ProductVariant", 11): _variant(11, available=10)})
    assert _sets_sent(calls) == [] and result.attention == []
    assert book.links["item:1"]["stock_agreed"] == {
        "inventory_item": _gid("InventoryItem", 3011), "location": _gid("Location", 999), "available": 10}


@pytest.mark.usefixtures("inside_execution")
async def test_a_quantity_shopify_cannot_hold_is_not_sent(ctx):
    """Shopify holds whole quantities up to a billion: 2.5 is never truncated to 2, and
    two billion is never sent. Each waits with its figure; the others sync."""
    book = _Book(_stock_row(1, 2.5, variant=11, agreed=7), _stock_row(2, 2_000_000_000, variant=12, agreed=7),
                 _stock_row(3, 4, variant=13, agreed=7))
    calls: list = []
    result = await _push_stock(ctx, book, calls, stock_nodes={
        _gid("ProductVariant", n): _variant(n) for n in (11, 12, 13)})
    assert [q["inventoryItemId"] for q in _quantities_sent(calls)] == [_gid("InventoryItem", 3013)]
    assert (result.updated, result.skipped) == (1, 2)
    assert "2.5" in _conflict(result, 1) and "whole" in _conflict(result, 1)
    assert "whole" in _conflict(result, 2)
    assert (book.agreed(1), book.agreed(2)) == (7, 7)


def _lost_once(executed: list, seen: dict, *, reaches: bool):
    """Shopify's idempotency rule, and the first stock set's answer lost on the way back
    (``reaches``: Shopify ran it) or the request lost on the way there (it did not)."""
    lost: list = []
    sent: list = []

    def wrap(inner):
        once = _executed_once(inner, executed, seen)

        def answer(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if "inventorySetQuantities" in body["query"]:
                sent.append(body["variables"]["idempotencyKey"])
            if "inventorySetQuantities" in body["query"] and not lost:
                lost.append(json.loads(request.content)["variables"]["idempotencyKey"])
                if reaches:
                    once(request)
                    raise httpx.ReadTimeout("answer lost", request=request)
                raise httpx.ConnectError("request lost", request=request)
            return once(request)
        return answer
    return wrap, lost, sent


@pytest.mark.usefixtures("inside_execution")
async def test_an_accepted_set_whose_answer_was_lost_is_resent_with_its_key(ctx):
    """Shopify ran the set but its answer was lost: the set waits on the link with its key,
    nothing advances, and the next run sends that same request first, which Shopify runs
    once. A sale after the lost answer is then held, never overwritten."""
    book = _Book(_stock_row(1, 10, variant=11, agreed=7))
    held: dict = {}
    executed: list = []
    seen: dict = {}
    wrap, lost, sent = _lost_once(executed, seen, reaches=True)
    nodes = {_gid("ProductVariant", 11): _variant(11)}
    result = await _push_stock(ctx, book, [], held=held, answer=wrap, stock_nodes=nodes)
    assert result.errors and result.updated == 0
    assert book.agreed(1) == 7 and book.pending(1)["key"] == lost[0]
    place = (_gid("InventoryItem", 3011), _gid("Location", 999))
    assert held[place] == 10

    held[place] = 9  # a sale in the store
    calls: list = []
    result = await _push_stock(ctx, book, calls, held=held, answer=wrap, stock_nodes=nodes)
    assert sent == [lost[0], lost[0]]
    assert executed == [lost[0]] and held[place] == 9
    assert book.agreed(1) == 10 and book.pending(1) is None
    assert "9" in _conflict(result, 1)


@pytest.mark.usefixtures("inside_execution")
async def test_a_set_that_never_reached_shopify_is_sent_again_with_its_key(ctx):
    book = _Book(_stock_row(1, 10, variant=11, agreed=7))
    held: dict = {}
    executed: list = []
    wrap, lost, sent = _lost_once(executed, {}, reaches=False)
    nodes = {_gid("ProductVariant", 11): _variant(11)}
    result = await _push_stock(ctx, book, [], held=held, answer=wrap, stock_nodes=nodes)
    assert result.errors and executed == [] and book.pending(1)["key"] == lost[0]

    result = await _push_stock(ctx, book, [], held=held, answer=wrap, stock_nodes=nodes)
    assert executed == [lost[0]] and result.updated == 1 and result.errors is None
    assert book.agreed(1) == 10 and book.pending(1) is None
    assert held[(_gid("InventoryItem", 3011), _gid("Location", 999))] == 10


@pytest.mark.usefixtures("inside_execution")
async def test_a_newer_celerp_quantity_follows_the_unresolved_set(ctx):
    """Celerp changed again (12) while a set to 10 was unresolved: the old set is settled
    with its own key first, then 12 is a new set with a new key from the 10 it left."""
    book = _Book(_stock_row(1, 10, variant=11, agreed=7))
    held: dict = {}
    executed: list = []
    wrap, lost, sent = _lost_once(executed, {}, reaches=True)
    nodes = {_gid("ProductVariant", 11): _variant(11)}
    await _push_stock(ctx, book, [], held=held, answer=wrap, stock_nodes=nodes)
    book.quantity["item:1"] = 12.0
    calls: list = []
    result = await _push_stock(ctx, book, calls, held=held, answer=wrap, stock_nodes=nodes)
    assert sent[:2] == [lost[0], lost[0]] and len(sent) == 3
    assert [(q["changeFromQuantity"], q["quantity"]) for q in _quantities_sent(calls)][-1] == (10, 12)
    assert len(executed) == 2 and len(set(executed)) == 2
    assert result.updated == 1 and book.agreed(1) == 12 and book.pending(1) is None
    assert held[(_gid("InventoryItem", 3011), _gid("Location", 999))] == 12


@pytest.mark.usefixtures("inside_execution")
async def test_an_unresolved_set_at_a_former_location_is_dropped(ctx):
    """The variant is stocked elsewhere now: a set left unresolved at its old location is
    never sent to the new one; the new location is decided on its own figures."""
    row = _stock_row(1, 10, variant=11, agreed=7, location=998)
    row["external_link"]["stock_pending"] = {
        "key": "k-old", "inventory_item": _gid("InventoryItem", 3011), "location": _gid("Location", 998),
        "from": 7, "to": 10}
    book = _Book(row)
    calls: list = []
    result = await _push_stock(ctx, book, calls, stock_nodes={_gid("ProductVariant", 11): _variant(11, available=10)})
    assert _sets_sent(calls) == [] and result.attention == []
    assert book.pending(1) is None and book.links["item:1"]["stock_agreed"]["location"] == _gid("Location", 999)


@pytest.mark.usefixtures("inside_execution")
@pytest.mark.parametrize("seed", range(40))
async def test_seeded_histories_never_overwrite_a_store_movement(ctx, seed):
    """Random histories of Celerp changes, store sales, sales between read and set, answers
    lost either way, restarts (every run starts from the stored link) and a person counting
    the store's sales into Celerp. Oracle: Shopify never runs a set while a store sale is
    not yet counted in Celerp, never runs one key twice, and once both sides are counted
    and Celerp changes, one run brings the store to Celerp's figure."""
    rng = random.Random(seed)
    place = (_gid("InventoryItem", 3011), _gid("Location", 999))
    book = _Book(_stock_row(1, 10, variant=11, agreed=10))
    held = {place: 10}
    nodes = {_gid("ProductVariant", 11): _variant(11)}
    state = {"uncounted": 0}
    executed: list = []
    seen: dict = {}

    def oracle(inner):
        def check(request: httpx.Request) -> httpx.Response:
            ran = len(executed)
            response = inner(request)
            if len(executed) > ran and not response.json()["data"]["inventorySetQuantities"]["userErrors"]:
                assert state["uncounted"] == 0, (seed, "a set ran over an uncounted store sale")
            return response
        return check

    def store(kind: str):
        def wrap(inner):
            once = oracle(_executed_once(inner, executed, seen))
            fired: list = []

            def answer(request: httpx.Request) -> httpx.Response:
                is_set = "inventorySetQuantities" in json.loads(request.content)["query"]
                if is_set and not fired and kind != "push":
                    fired.append(kind)
                    if kind == "race":
                        held[place] -= 1
                        state["uncounted"] += 1
                    elif kind == "lost":
                        once(request)
                        raise httpx.ReadTimeout("answer lost", request=request)
                    elif kind == "dropped":
                        raise httpx.ConnectError("request lost", request=request)
                return once(request)
            return answer
        return wrap

    for _ in range(14):
        event = rng.choice(["local", "sale", "push", "race", "lost", "dropped", "count"])
        if event == "local":
            book.quantity["item:1"] = float(max(0, int(book.quantity["item:1"]) + rng.choice([-2, -1, 1, 2, 3])))
        elif event == "sale":
            held[place] -= 1
            state["uncounted"] += 1
        elif event == "count":
            book.quantity["item:1"] = float(held[place])
            state["uncounted"] = 0
        else:
            await _push_stock(ctx, book, [], held=held, answer=store(event), stock_nodes=nodes)
    assert len(executed) == len(set(executed))

    book.quantity["item:1"] = float(held[place])
    state["uncounted"] = 0
    await _push_stock(ctx, book, [], held=held, answer=store("push"), stock_nodes=nodes)
    book.quantity["item:1"] = float(held[place] + 1)
    result = await _push_stock(ctx, book, [], held=held, answer=store("push"), stock_nodes=nodes)
    assert held[place] == int(book.quantity["item:1"]) and result.attention == [], seed
    assert book.agreed(1) == held[place] and book.pending(1) is None


@pytest.mark.usefixtures("inside_execution")
async def test_the_stock_agreement_lives_on_the_item_link(connector_session):
    """On the real database: the first sync's reviewed store figure lets Celerp's quantity
    through once, the agreement is stored on the item's Shopify link and read back with
    the item by the next run, which sends nothing."""
    from sqlalchemy import update

    from celerp.models.connector_first_sync import ConnectorFirstSync
    from celerp.connectors.product_links import external_link_for_state
    from connector_test_support import add_item, connect, item_state, seed_company

    session = connector_session
    cid = await seed_company(session, "StockAgree")
    await add_item(session, cid, "item:agree", "AG-1", quantity=10, external_links={"shopify": {
        "product_id": "101", "variant_id": "11", "sync_enabled": True}})
    from celerp.connectors.ownership import lock_connector_key
    from celerp.events.engine import emit_event
    await lock_connector_key(session, "shopify")  # as set_item_sync does: the Shopify fence first
    await emit_event(session, company_id=cid, entity_id="item:agree", entity_type="item",
                     event_type="shop.sync.enabled", data={}, actor_id=None, location_id=None, source="api",
                     idempotency_key="sync-agree", metadata_={})
    await session.commit()  # a person turning on the item's sync is its own request
    await connect(session, cid, "shopify", {"products": "off", "stock": "outbound", "orders": "off",
                                            "customers": "off"}, first_sync="completed")
    await session.execute(update(ConnectorFirstSync).where(ConnectorFirstSync.company_id == str(cid))
                          .values(reviewed_stock={"item:agree": _reviewed(11, 7)}))
    await session.commit()
    ctx = ConnectorContext(company_id=str(cid), access_token="shpat_old", store_handle="test-store.myshopify.com")
    held: dict = {}
    nodes = {_gid("ProductVariant", 11): _variant(11)}
    for expected_sets in (1, 0):
        calls: list = []
        with respx.mock(assert_all_called=False) as mock:
            mock.post(GRAPHQL).mock(side_effect=_graphql_store(calls, held=held, stock_nodes=nodes))
            result = await ShopifyConnector.sync_inventory_out.__wrapped__(ShopifyConnector(), ctx)
        assert len(_sets_sent(calls)) == expected_sets and result.attention == [], result
    link = external_link_for_state(await item_state(session, cid, "item:agree"), "shopify")
    assert link["stock_agreed"] == {"inventory_item": _gid("InventoryItem", 3011),
                                    "location": _gid("Location", 999), "available": 10}
    assert held[(_gid("InventoryItem", 3011), _gid("Location", 999))] == 10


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
    rows = [_stock_row(1, 10, variant=11, agreed=7), _stock_row(2, 5, variant=12, agreed=7)]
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
        got, _ = await ShopifyConnector()._store_products(ctx, None)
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
