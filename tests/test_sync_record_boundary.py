# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""One record a connected system sends in a form Celerp cannot read stops at itself: the
records around it come in, the run names it, and stock the system gave no figure for is
unknown, never none."""
from __future__ import annotations

import copy
import json
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from celerp.connectors.base import ConnectorContext
from celerp.connectors.quickbooks import QuickBooksConnector
from celerp.connectors.shopify import ShopifyConnector
from celerp.connectors.woocommerce import WooCommerceConnector
from celerp.connectors.xero import XeroConnector
from celerp_inventory import services as items
from connector_test_support import connector_session, item_state, seed_company, stand_in_execution  # noqa: F401
from test_shopify_graphql_connector import (
    GQL_CUSTOMERS, GQL_ORDERS, GQL_PRODUCTS_PAGE_1, GQL_PRODUCTS_PAGE_2, GRAPHQL, _conn)

WOO = "https://store.example.com/wp-json/wc/v3"
QBO = "https://quickbooks.api.intuit.com/v3/company/1234567890/query"


@pytest.fixture(autouse=True)
def _execution(monkeypatch):
    stand_in_execution(monkeypatch)
    monkeypatch.setattr("celerp.connectors.woocommerce.validate_public_base_url",
                        AsyncMock(side_effect=lambda value, **_: value.rstrip("/")))


def _woo_ctx(company="test-co"):
    return ConnectorContext(company_id=company, access_token="ck_x:cs_x", store_handle="https://store.example.com")


def _shopify_ctx(company="test-co"):
    return ConnectorContext(company_id=company, access_token="shpat_old", store_handle="test-store.myshopify.com")


@pytest.fixture
def imported(monkeypatch):
    """The SKUs the product import was handed, each with what it was told."""
    got: dict[str, dict] = {}

    async def _upsert(company_id, **fields):
        got[fields["sku"]] = fields
        return "created", f"item:{fields['sku']}"
    monkeypatch.setattr(items, "upsert_external_product", _upsert)
    monkeypatch.setattr("celerp.connectors.upsert.list_item_for_external_identity",
                        AsyncMock(return_value=[{"quantity": None}]))
    return got


def _woo_product(n: int, **fields) -> dict:
    return {"id": n, "type": "simple", "sku": f"W-{n}", "name": f"Product {n}", "manage_stock": True,
            "stock_quantity": 4, "regular_price": "5.00", **fields}


async def _woo_sync(products, **calls):
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{WOO}/products").mock(return_value=httpx.Response(200, json=products))
        for path, answer in calls.items():
            mock.get(f"{WOO}/products/{path.removeprefix('p')}/variations").mock(
                return_value=httpx.Response(200, json=answer))
        return await WooCommerceConnector().sync_products(_woo_ctx())


async def test_a_woocommerce_product_with_an_unreadable_quantity_comes_in_with_its_stock_unknown(imported, monkeypatch):
    monkeypatch.setattr(WooCommerceConnector, "_reconcile_missing_product_links", AsyncMock(return_value=0))
    result = await _woo_sync([_woo_product(1), _woo_product(2, stock_quantity="N/A"), _woo_product(3)])

    assert {sku: f["quantity"] for sku, f in imported.items()} == {"W-1": 4.0, "W-2": None, "W-3": 4.0}
    assert result.errors is None
    [entry] = result.attention
    assert (entry["id"], entry["label"], entry["kind"]) == ("2", "Product 2", "stock_unknown")
    assert entry["entity_id"] == "item:W-2"


async def test_a_flagged_quantity_clears_once_the_item_has_one_in_celerp(imported, monkeypatch):
    monkeypatch.setattr(WooCommerceConnector, "_reconcile_missing_product_links", AsyncMock(return_value=0))
    monkeypatch.setattr("celerp.connectors.upsert.list_item_for_external_identity",
                        AsyncMock(return_value=[{"quantity": 6.0}]))
    result = await _woo_sync([_woo_product(2, stock_quantity="N/A")])
    assert result.attention == [] and result.errors is None


async def test_a_malformed_woocommerce_product_or_variation_is_named_and_never_counts_as_deleted(imported, monkeypatch):
    reconciled = AsyncMock(return_value=0)
    monkeypatch.setattr(WooCommerceConnector, "_reconcile_missing_product_links", reconciled)
    result = await _woo_sync(
        [_woo_product(1), _woo_product(2, sku=["odd"]), _woo_product(3, type="variable"), _woo_product(4)],
        p3=[{"id": 31, "sku": "V-31", "manage_stock": False}, {"id": 32, "sku": {"odd": 1}}])

    assert sorted(imported) == ["V-31", "W-1", "W-4"]
    assert len(result.errors) == 2 and "Product 2" in result.errors[0] and "32" in result.errors[1]
    (_, seen, incomplete), _ = reconciled.await_args
    assert incomplete == {"2", "3"}


async def test_a_woocommerce_record_without_an_id_marks_no_product_deleted(imported, monkeypatch):
    reconciled = AsyncMock(return_value=0)
    monkeypatch.setattr(WooCommerceConnector, "_reconcile_missing_product_links", reconciled)
    result = await _woo_sync([_woo_product(1), {"sku": "NO-ID"}, "text"])
    assert list(imported) == ["W-1"]
    assert len(result.errors) == 2
    reconciled.assert_not_awaited()


def _shop(products=(), orders=(), customers=()):
    def answer(request):
        query = json.loads(request.content)["query"]
        for root, nodes in (("products", products), ("orders", orders), ("customers", customers)):
            if f"{root}(" in query:
                return httpx.Response(200, json={"data": {root: _conn(copy.deepcopy(list(nodes)))}})
        raise AssertionError(query[:200])
    return answer


async def _shopify(call, **store):
    with respx.mock as mock:
        mock.post(GRAPHQL).mock(side_effect=_shop(**store))
        return await getattr(ShopifyConnector(), call)(_shopify_ctx())


async def test_a_malformed_shopify_variant_or_product_leaves_the_others_to_come_in(imported):
    shirt, card = copy.deepcopy(GQL_PRODUCTS_PAGE_1[0]), copy.deepcopy(GQL_PRODUCTS_PAGE_2[0])
    card["variants"]["nodes"][0]["sku"] = "GC"
    shirt["variants"]["nodes"][0]["legacyResourceId"] = None
    broken = {**copy.deepcopy(card), "legacyResourceId": "103", "title": "No variants", "variants": None}
    result = await _shopify("sync_products", products=[shirt, broken, card])
    assert sorted(imported) == ["GC", "LS-L"]
    assert len(result.errors) == 2
    assert {name for name in ("LS-S", "No variants") for line in result.errors if name in line} == {
        "LS-S", "No variants"}


async def test_a_tracked_shopify_variant_without_a_quantity_has_unknown_stock_not_none(imported):
    shirt = copy.deepcopy(GQL_PRODUCTS_PAGE_1[0])
    shirt["variants"]["nodes"][0]["inventoryQuantity"] = None
    shirt["media"]["nodes"] = []
    result = await _shopify("sync_products", products=[shirt])
    assert imported["LS-S"]["quantity"] is None
    assert [(e["id"], e["kind"]) for e in result.attention] == [("101:1011", "stock_unknown")]
    with respx.mock as mock:
        mock.post(GRAPHQL).mock(side_effect=_shop(products=[shirt]))
        preview = await ShopifyConnector().preview_products(_shopify_ctx())
    assert [p.stock for p in preview] == [None, None]


async def test_a_malformed_shopify_order_or_customer_leaves_the_others_to_come_in(monkeypatch):
    orders, customers = AsyncMock(return_value="created"), AsyncMock(return_value="created")
    monkeypatch.setattr("celerp.connectors.upsert.upsert_order_from_shopify", orders)
    monkeypatch.setattr("celerp.connectors.upsert.upsert_contact_from_shopify", customers)
    monkeypatch.setattr("celerp.connectors.upsert.draw_shopify_order_stock", AsyncMock(return_value=[]))
    monkeypatch.setattr("celerp.connectors.upsert.invoices_awaiting_issue", AsyncMock(return_value=[]))
    result = await _shopify("sync_orders", orders=[{**GQL_ORDERS[0], "lineItems": None}, GQL_ORDERS[1]])
    assert result.created == 1 and len(result.errors) == 1 and "#1001" in result.errors[0]
    result = await _shopify("sync_contacts", customers=[{**GQL_CUSTOMERS[0], "legacyResourceId": "x"}, GQL_CUSTOMERS[1]])
    assert result.created == 1 and len(result.errors) == 1


def _accounting(monkeypatch, connector: str):
    """The accounting connector under test, its context and how each of its lists is answered."""
    if connector == "quickbooks":
        ctx = ConnectorContext(company_id="test-co", access_token="t", store_handle="1234567890",
                               extra={"realm_id": "1234567890"})
        return QuickBooksConnector(), ctx, lambda rows: monkeypatch.setattr(
            "celerp.connectors.quickbooks._query", AsyncMock(return_value=rows))
    ctx = ConnectorContext(company_id="test-co", access_token="t", store_handle="tenant")
    monkeypatch.setattr("celerp.connectors.outbound_queue.queued_payloads", AsyncMock(return_value=[]))
    return XeroConnector(), ctx, lambda rows: monkeypatch.setattr(
        XeroConnector, "_paginate", AsyncMock(return_value=rows))


_ROWS = {
    "quickbooks": {
        "sync_products": [{"Name": "No id", "Sku": "A", "Type": "Inventory"}, "text",
                          {"Id": "2", "Name": "Good", "Sku": "B", "Type": "Inventory"}],
        "sync_orders": [{"DocNumber": "1001"}, "text", {"Id": "2", "DocNumber": "1002"}],
        "sync_contacts": [{"DisplayName": "No id"}, "text", {"Id": "2", "DisplayName": "Good"}]},
    "xero": {
        "sync_products": [{"Code": "A", "Name": "No id"}, "text", {"ItemID": "2", "Code": "B", "Name": "Good"}],
        "sync_orders": [{"Type": "ACCREC", "InvoiceNumber": "1001"}, "text",
                        {"Type": "ACCREC", "InvoiceID": "2", "InvoiceNumber": "1002"}],
        "sync_contacts": [{"Name": "No id"}, "text", {"ContactID": "2", "Name": "Good"}]},
}


@pytest.mark.parametrize("entity", ["sync_products", "sync_orders", "sync_contacts"])
@pytest.mark.parametrize("platform", ["quickbooks", "xero"])
async def test_an_accounting_record_without_its_id_leaves_the_others_to_come_in(monkeypatch, platform, entity):
    connector, ctx, answer = _accounting(monkeypatch, platform)
    answer(_ROWS[platform][entity])
    monkeypatch.setattr("celerp.connectors.upsert.invoices_awaiting_issue", AsyncMock(return_value=[]))
    written = AsyncMock(return_value="created")
    for name in ("upsert_item", f"upsert_invoice_from_{platform}", f"upsert_contact_from_{platform}"):
        monkeypatch.setattr(f"celerp.connectors.upsert.{name}", written)

    result = await getattr(connector, entity)(ctx)

    assert result.created == 1 and written.await_count == 1
    assert len(result.errors) == 2
    named = "1001" if entity == "sync_orders" else "No id"
    assert named in result.errors[0]
    assert "2" in result.errors[1]  # the second record of the list, which has nothing to name it by


async def test_an_item_whose_stock_is_unknown_is_never_sent_to_the_store_as_none(connector_session):
    session = connector_session
    cid = await seed_company(session)
    outcome, eid = await items.upsert_external_product(
        str(cid), platform="woocommerce", product_id="2", variation_id=None, sku="W-2", name="Two",
        quantity=None, seed_quantity=True, link_fields={"manage_stock": True})
    assert outcome == "created" and "quantity" not in await item_state(session, cid, eid)

    with respx.mock(assert_all_called=False) as mock:
        put = mock.put(f"{WOO}/products/2").mock(return_value=httpx.Response(200, json={}))
        result = await WooCommerceConnector().sync_inventory_out(_woo_ctx(str(cid)))
    assert not put.called and result.errors is None and result.skipped == 1
    assert (await items.sellable_quantities(session, cid))[eid] is None
