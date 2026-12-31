# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""One record a connected system sends in a form Celerp cannot read stops at itself: the
records around it come in, the run names it, and stock the system gave no figure for is
unknown, never none."""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from celerp.connectors.base import ConnectorContext
from celerp.connectors.quickbooks import QuickBooksConnector
from celerp.connectors.shopify import ShopifyConnector
from celerp.connectors.upsert import UnreadRecord
from celerp.connectors.woocommerce import WooCommerceConnector
from celerp.connectors.xero import XeroConnector
from celerp_inventory import services as items
from connector_test_support import connector_session, item_state, seed_company, stand_in_execution  # noqa: F401
from test_shopify_graphql_connector import (
    GQL_CUSTOMERS, GQL_ORDERS, GQL_PRODUCTS_PAGE_1, GQL_PRODUCTS_PAGE_2, GRAPHQL, _conn)

# A sync reads its connection's directions from the database, so every test here needs its tables.
pytestmark = pytest.mark.usefixtures("_db_engine")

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
    monkeypatch.setattr(items, "sellable_quantities",
                        AsyncMock(side_effect=lambda *_: {f"item:{sku}": None for sku in got}))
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


async def test_a_malformed_woocommerce_product_or_variation_is_named_and_never_counts_as_deleted(imported, monkeypatch):
    reconciled = AsyncMock(return_value=0)
    monkeypatch.setattr(WooCommerceConnector, "_reconcile_missing_product_links", reconciled)
    result = await _woo_sync(
        [_woo_product(1), _woo_product(2, sku=["odd"]), _woo_product(3, type="variable"), _woo_product(4)],
        p3=[{"id": 31, "sku": "V-31", "manage_stock": False}, {"id": 32, "sku": {"odd": 1}}])

    assert sorted(imported) == ["V-31", "W-1", "W-4"]
    assert result.errors is None
    assert [(e["id"], e["kind"]) for e in result.attention] == [("2", "unwritten"), ("3:32", "unwritten")]
    assert "Product 2" in result.attention[0]["label"]
    (_, seen, incomplete), _ = reconciled.await_args
    assert incomplete == {"2", "3"}


async def test_a_woocommerce_record_without_an_id_marks_no_product_deleted(imported, monkeypatch):
    reconciled = AsyncMock(return_value=0)
    monkeypatch.setattr(WooCommerceConnector, "_reconcile_missing_product_links", reconciled)
    result = await _woo_sync([_woo_product(1), {"sku": "NO-ID"}, "text"])
    assert list(imported) == ["W-1"]
    assert result.errors is None and len(result.attention) == 2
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
    unread = [e["label"] for e in result.attention if e["kind"] == "unwritten"]
    assert result.errors is None and len(unread) == 2
    assert {name for name in ("LS-S", "No variants") for label in unread if name in label} == {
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
    assert result.created == 1 and result.errors is None and "#1001" in result.attention[0]["label"]
    result = await _shopify("sync_contacts", customers=[{**GQL_CUSTOMERS[0], "legacyResourceId": "x"}, GQL_CUSTOMERS[1]])
    assert result.created == 1 and result.errors is None and len(result.attention) == 1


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
        "sync_orders": [{"DocNumber": "1001"}, "text", {"Id": "2", "DocNumber": "1002", "TotalAmt": 20, "Balance": 20}],
        "sync_contacts": [{"DisplayName": "No id"}, "text", {"Id": "2", "DisplayName": "Good"}]},
    "xero": {
        "sync_products": [{"Code": "A", "Name": "No id"}, "text", {"ItemID": "2", "Code": "B", "Name": "Good"}],
        "sync_orders": [{"Type": "ACCREC", "InvoiceNumber": "1001"}, "text",
                        {"Type": "ACCREC", "InvoiceID": "2", "InvoiceNumber": "1002", "Total": 20, "AmountDue": 20}],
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
    assert result.errors is None
    listed = [e["label"] for e in result.attention if e["kind"] == "unwritten"]
    assert len(listed) == 2
    named = "1001" if entity == "sync_orders" else "No id"
    assert named in listed[0]
    assert "2" in listed[1]  # the second record of the list, which has nothing to name it by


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


# -- A record that cannot be written waits on the list and is read again by its id ----------------

SINCE = datetime(2026, 5, 1, tzinfo=timezone.utc)
_WRITERS = {
    ("shopify", "sync_orders"): "upsert_order_from_shopify", ("shopify", "sync_contacts"): "upsert_contact_from_shopify",
    ("quickbooks", "sync_products"): "upsert_item", ("quickbooks", "sync_orders"): "upsert_invoice_from_quickbooks",
    ("quickbooks", "sync_contacts"): "upsert_contact_from_quickbooks",
    ("xero", "sync_products"): "upsert_item", ("xero", "sync_orders"): "upsert_invoice_from_xero",
    ("xero", "sync_contacts"): "upsert_contact_from_xero",
}


def _platform(monkeypatch, name: str, entity: str):
    """The connector, its context, the id of the one record the platform holds, and the reads made
    of it: a read since a moment finds nothing changed, one by id or of everything finds it."""
    reads: list[str] = []
    monkeypatch.setattr("celerp.connectors.upsert.invoices_awaiting_issue", AsyncMock(return_value=[]))
    monkeypatch.setattr("celerp.connectors.upsert.draw_shopify_order_stock", AsyncMock(return_value=[]))
    if name == "shopify":
        async def read_all(self, ctx, conn, search):
            reads.append(search or "all")
            return [] if "updated_at" in (search or "") else copy.deepcopy(
                [GQL_ORDERS[1] if conn.root == "orders" else GQL_CUSTOMERS[1]])
        monkeypatch.setattr(ShopifyConnector, "_read_all", read_all)
        row = GQL_ORDERS[1] if entity == "sync_orders" else GQL_CUSTOMERS[1]
        return ShopifyConnector(), _shopify_ctx(), str(row["legacyResourceId"]), reads
    connector, ctx, _ = _accounting(monkeypatch, name)
    row = _ROWS[name][entity][-1]
    if name == "quickbooks":
        async def query(ctx, sql):
            reads.append(sql)
            return [] if "LastUpdatedTime" in sql else [row]
        monkeypatch.setattr("celerp.connectors.quickbooks._query", query)
    else:
        async def paginate(self, ctx, path, key, since=None, paginated=True, where=None):
            reads.append(where or ("since" if since else "all"))
            return [] if since else [row]
        monkeypatch.setattr(XeroConnector, "_paginate", paginate)
    return connector, ctx, "2", reads


@pytest.mark.parametrize("name,entity", list(_WRITERS))
async def test_a_record_that_cannot_be_written_is_listed_and_read_again_by_its_id(monkeypatch, name, entity):
    connector, ctx, record_id, reads = _platform(monkeypatch, name, entity)
    writer = AsyncMock(side_effect=ValueError("The date is locked"))
    monkeypatch.setattr(f"celerp.connectors.upsert.{_WRITERS[name, entity]}", writer)

    first = await getattr(connector, entity)(ctx)
    assert first.ok
    [entry] = first.attention
    assert (entry["id"], entry["kind"], entry["reason"]) == (record_id, "unwritten", "The date is locked")

    again = await getattr(connector, entity)(ctx, since=SINCE, attention=first.attention)
    assert again.ok and [e["id"] for e in again.attention] == [record_id]

    writer.side_effect, writer.return_value = None, "created"
    last = await getattr(connector, entity)(ctx, since=SINCE, attention=again.attention)
    assert (last.ok, last.created, last.attention) == (True, 1, [])
    if (name, entity) != ("xero", "sync_products"):  # its one answer holds every item
        assert record_id in reads[-1]


@pytest.mark.parametrize("name,entity", list(_WRITERS))
async def test_a_database_failure_fails_the_run_and_keeps_the_record_listed(monkeypatch, name, entity):
    connector, ctx, record_id, _ = _platform(monkeypatch, name, entity)
    lost = OperationalError("SELECT 1", {}, ConnectionResetError("gone"))
    monkeypatch.setattr(f"celerp.connectors.upsert.{_WRITERS[name, entity]}", AsyncMock(side_effect=lost))
    listed = [{"id": record_id, "label": "It", "kind": "unwritten", "reason": "The date is locked"}]

    result = await getattr(connector, entity)(ctx, since=SINCE, attention=listed)
    assert not result.ok and result.attention == listed
    fresh = await getattr(connector, entity)(ctx)
    assert not fresh.ok and fresh.attention == []


def _refused(monkeypatch, name: str, entity: str, record_id: str, how: str) -> None:
    """The record is answered, and comes in no further than ``how`` says."""
    if how == "unreadable":
        async def read_all(self, ctx, conn, search):
            return [{**copy.deepcopy(GQL_ORDERS[1]), "lineItems": None}]
        monkeypatch.setattr(ShopifyConnector, "_read_all", read_all)
        return
    failure = {"refused": ValueError("The date is locked"),
               "database": OperationalError("SELECT 1", {}, ConnectionResetError("gone"))}[how]
    monkeypatch.setattr(f"celerp.connectors.upsert.{_WRITERS[name, entity]}", AsyncMock(side_effect=failure))


@pytest.mark.parametrize("name,how", [
    ("shopify", "unreadable"), *((name, how) for name in ("shopify", "quickbooks", "xero")
                                 for how in ("refused", "database"))])
async def test_an_order_whose_update_did_not_come_in_keeps_what_was_waiting_on_it(monkeypatch, name, how):
    """Its older payment is not recorded while its newer state is unknown, and both reasons are shown."""
    connector, ctx, record_id, _ = _platform(monkeypatch, name, "sync_orders")
    written = AsyncMock()
    monkeypatch.setattr("celerp_docs.doc_service.record_waiting_payment", written)
    monkeypatch.setattr("celerp.connectors.upsert.draw_shopify_order_stock", written)
    waits = [{"id": record_id, "label": "It", "doc_id": "doc:1", "reason": "No deposit account",
              "signature": "s1", "reconciled": True, "payment": {"paid": "20", "paid_on": None}}]
    if name == "shopify":
        waits.append({"id": record_id, "label": "It", "doc_id": "doc:1", "kind": "stock_draw", "stock_draw": True,
                      "reason": "Not enough stock"})
    _refused(monkeypatch, name, "sync_orders", record_id, how)

    listed = waits
    for _ in range(2):  # the second run starts from the list the first one left
        result = await connector.sync_orders(ctx, attention=listed)
        listed = result.attention
        assert result.ok is (how != "database")
        assert [entry for entry in listed if entry.get("kind") != "unwritten"] == waits
        assert [entry["id"] for entry in listed if entry.get("kind") == "unwritten"] == (
            [] if how == "database" else [record_id])
        assert listed[0] == waits[0]  # what a person decides on is found by the order's id
    written.assert_not_awaited()


@pytest.mark.parametrize("name,entity", [key for key in _WRITERS if key[0] != "shopify"])
async def test_a_record_that_came_in_leaves_the_list_while_another_fails(monkeypatch, name, entity):
    connector, ctx, answer = _accounting(monkeypatch, name)
    monkeypatch.setattr("celerp.connectors.upsert.invoices_awaiting_issue", AsyncMock(return_value=[]))
    row = _ROWS[name][entity][-1]
    [id_field] = [field for field in ("Id", "ItemID", "InvoiceID", "ContactID") if field in row]
    answer([{**row, id_field: "71"}, {**row, id_field: "72"}])
    lost = OperationalError("SELECT 1", {}, ConnectionResetError("gone"))
    monkeypatch.setattr(f"celerp.connectors.upsert.{_WRITERS[name, entity]}", AsyncMock(side_effect=["created", lost]))
    listed = [{"id": n, "label": n, "kind": "unwritten", "reason": "The date is locked"} for n in ("71", "72")]

    result = await getattr(connector, entity)(ctx, attention=listed)
    assert (result.ok, result.created, result.attention) == (False, 1, listed[1:])


def _answered(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://example.com")
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=httpx.Response(status, request=request))


_BY_ID = [key for key in _WRITERS if key != ("xero", "sync_products")] + [
    ("shopify", "sync_products"), ("woocommerce", "sync_products"), ("woocommerce", "sync_orders")]


def _by_id_fails(monkeypatch, name: str, entity: str, failure: Exception):
    """The connector and its context: a read since a moment finds one record that comes in, and
    the read by id of record 99 meets ``failure``."""
    if entity == "sync_products" and name != "quickbooks":
        monkeypatch.setattr(WooCommerceConnector, "_reconcile_missing_product_links", AsyncMock(return_value=0))
        monkeypatch.setattr(items, "upsert_external_product", AsyncMock(return_value=("created", None)))
    if name == "woocommerce":
        monkeypatch.setattr("celerp.connectors.upsert.upsert_order_from_woocommerce", AsyncMock(return_value="created"))
        monkeypatch.setattr("celerp.connectors.upsert.woocommerce_reconciliation_signature", lambda order: "s")
        row = _woo_product(7) if entity == "sync_products" else {"id": 7, "number": "7"}

        async def paginate(self, ctx, path, params=None):
            if "include" in (params or {}):
                raise failure
            return [row]
        monkeypatch.setattr(WooCommerceConnector, "_paginate", paginate)
        return WooCommerceConnector(), _woo_ctx()
    if (name, entity) in _WRITERS:
        connector, ctx, _, _ = _platform(monkeypatch, name, entity)
        monkeypatch.setattr(f"celerp.connectors.upsert.{_WRITERS[name, entity]}", AsyncMock(return_value="created"))
    else:
        connector, ctx = ShopifyConnector(), _shopify_ctx()
    if name == "shopify":
        rows = {"orders": GQL_ORDERS[1], "customers": GQL_CUSTOMERS[1], "products": GQL_PRODUCTS_PAGE_2[0]}

        async def read_all(self, ctx, conn, search):
            if "id:99" in search:
                raise failure
            return [copy.deepcopy(rows[conn.root])]
        monkeypatch.setattr(ShopifyConnector, "_read_all", read_all)
        monkeypatch.setitem(GQL_PRODUCTS_PAGE_2[0]["variants"]["nodes"][0], "sku", "GC")
    elif name == "quickbooks":
        async def query(ctx, sql):
            if "'99'" in sql:
                raise failure
            return [_ROWS[name][entity][-1]]
        monkeypatch.setattr("celerp.connectors.quickbooks._query", query)
    else:
        async def xero(self, ctx, path, key, since=None, paginated=True, where=None):
            if "guid" in (where or ""):
                raise failure
            return [_ROWS[name][entity][-1]]
        monkeypatch.setattr(XeroConnector, "_paginate", xero)
    return connector, ctx


_LISTED = [{"id": "99", "label": "The old one", "kind": "unwritten", "reason": "The date is locked"}]


@pytest.mark.parametrize("name,entity", _BY_ID)
async def test_a_refused_read_by_id_keeps_the_record_listed_and_the_others_come_in(monkeypatch, name, entity):
    connector, ctx = _by_id_fails(monkeypatch, name, entity, _answered(400))
    result = await getattr(connector, entity)(ctx, since=SINCE, attention=_LISTED)
    assert (result.ok, result.created) == (True, 1)
    [entry] = result.attention
    assert (entry["id"], entry["label"], entry["kind"]) == ("99", "The old one", "unwritten")
    assert entry["reason"]["message_key"] == "connectors.attention_reread_refused"


@pytest.mark.parametrize("status", [401, 403, 429, 503])
@pytest.mark.parametrize("name,entity", _BY_ID)
async def test_a_service_failure_in_the_read_by_id_fails_the_run_and_keeps_the_list(monkeypatch, name, entity, status):
    connector, ctx = _by_id_fails(monkeypatch, name, entity, _answered(status))
    result = await getattr(connector, entity)(ctx, since=SINCE, attention=_LISTED)
    assert not result.ok
    assert result.attention is None or result.attention == _LISTED  # None leaves the stored list as it is


async def test_a_refused_read_keeps_what_a_person_chose_for_a_woocommerce_order(monkeypatch):
    connector, ctx = _by_id_fails(monkeypatch, "woocommerce", "sync_orders", _answered(400))
    missing = AsyncMock(return_value=None)
    monkeypatch.setattr("celerp.connectors.upsert.hold_missing_woocommerce_order", missing)
    done = {"id": "98", "label": "Order 98", "reason": "Changed", "signature": "s", "reconciled": True}
    saved = {"id": "7", "label": "Order 7", "kind": "unwritten", "reason": "The date is locked"}
    result = await connector.sync_orders(ctx, since=SINCE, attention=[done, saved])
    assert result.ok and result.created == 1  # order 7 was saved in the store, so it was read as changed
    assert result.attention == [done]
    missing.assert_not_awaited()


@respx.mock
@pytest.mark.parametrize("code,ok", [(None, True), ("INTERNAL_SERVER_ERROR", False), ("ACCESS_DENIED", False)])
async def test_only_a_request_shopify_does_not_accept_counts_as_a_refused_read(monkeypatch, code, ok):
    monkeypatch.setattr("celerp.connectors.upsert.upsert_contact_from_shopify", AsyncMock(return_value="created"))

    def answer(request):
        if "id:99" in json.dumps(json.loads(request.content)["variables"]):
            return httpx.Response(200, json={"errors": [
                {"message": "No", **({"extensions": {"code": code}} if code else {})}]})
        return httpx.Response(200, json={"data": {"customers": _conn([GQL_CUSTOMERS[1]])}})
    respx.post(GRAPHQL).mock(side_effect=answer)
    result = await ShopifyConnector().sync_contacts(_shopify_ctx(), since=SINCE, attention=_LISTED)
    assert result.ok is ok


@respx.mock
@pytest.mark.parametrize("entity,path,key", [
    ("sync_orders", "/Invoices", "Invoices"), ("sync_contacts", "/Contacts", "Contacts")])
async def test_xero_is_asked_for_listed_records_with_a_filter_the_relay_passes_on(monkeypatch, entity, path, key):
    connector, ctx, _ = _accounting(monkeypatch, "xero")
    monkeypatch.setattr("celerp.connectors.upsert.invoices_awaiting_issue", AsyncMock(return_value=[]))
    route = respx.get(url__regex=rf".*{path}(\?.*)?$").mock(return_value=httpx.Response(200, json={key: []}))
    listed = [_LISTED[0] | {"id": record_id} for record_id in ("a-1", "b-2")]
    assert (await getattr(connector, entity)(ctx, since=SINCE, attention=listed)).ok
    asked = route.calls.last.request
    assert set(asked.url.params) <= {"page", "pageSize", "where", "summaryOnly"}  # what the relay lets through
    field = key.removesuffix("s") + "ID"
    assert asked.url.params["where"] == f'{field}==guid("a-1") OR {field}==guid("b-2")'
    assert "If-Modified-Since" not in asked.headers


async def test_a_value_a_writer_trips_over_is_explained_in_plain_words(monkeypatch):
    connector, ctx, _, _ = _platform(monkeypatch, "xero", "sync_contacts")
    monkeypatch.setattr("celerp.connectors.upsert.upsert_contact_from_xero",
                        AsyncMock(side_effect=TypeError("'NoneType' object is not subscriptable")))
    [entry] = (await connector.sync_contacts(ctx)).attention
    assert entry["reason"]["message_key"] == "connectors.record_unreadable"


async def test_a_record_without_an_id_is_looked_for_in_the_whole_list_until_it_can_be_read(monkeypatch):
    connector, ctx, _, reads = _platform(monkeypatch, "quickbooks", "sync_contacts")
    monkeypatch.setattr("celerp.connectors.upsert.upsert_contact_from_quickbooks", AsyncMock(return_value="created"))
    listed = [UnreadRecord(None, "Customer No id", "QuickBooks").entry]
    result = await connector.sync_contacts(ctx, since=SINCE, attention=listed)
    assert result.attention == [] and "LastUpdatedTime" not in reads[0]


@pytest.mark.parametrize("platform", ["shopify", "woocommerce"])
async def test_a_store_product_that_cannot_be_written_is_listed_and_read_again_by_its_id(monkeypatch, platform):
    monkeypatch.setattr(WooCommerceConnector, "_reconcile_missing_product_links", AsyncMock(return_value=0))
    writer = AsyncMock(side_effect=ValueError("The date is locked"))
    monkeypatch.setattr(items, "upsert_external_product", writer)
    asked: list[str] = []

    async def woo(self, ctx, path, params=None):
        asked.append(str(params))
        return [] if "modified_after" in (params or {}) else [_woo_product(7)]

    async def shopify(self, ctx, conn, search):
        asked.append(str(search))
        return [] if "updated_at" in (search or "") else copy.deepcopy([GQL_PRODUCTS_PAGE_2[0]])
    monkeypatch.setattr(WooCommerceConnector, "_paginate", woo)
    monkeypatch.setattr(ShopifyConnector, "_read_all", shopify)
    connector, ctx = ((ShopifyConnector(), _shopify_ctx()) if platform == "shopify"
                      else (WooCommerceConnector(), _woo_ctx()))
    if platform == "shopify":
        monkeypatch.setitem(GQL_PRODUCTS_PAGE_2[0]["variants"]["nodes"][0], "sku", "GC")

    first = await connector.sync_products(ctx)
    [entry] = first.attention
    assert first.ok and (entry["kind"], entry["reason"]) == ("unwritten", "The date is locked")
    writer.side_effect, writer.return_value = None, ("created", None)
    last = await connector.sync_products(ctx, since=SINCE, attention=first.attention)
    assert last.ok and last.created == 1 and last.attention == []
    assert entry["id"].partition(":")[0] in asked[-1]


async def test_a_woocommerce_order_that_cannot_be_read_is_listed_and_the_others_come_in(monkeypatch):
    monkeypatch.setattr("celerp.connectors.upsert.upsert_order_from_woocommerce", AsyncMock(return_value="created"))
    asked = AsyncMock(return_value=[{"number": "55"}, "text", {"id": 9, "number": "9"}])
    monkeypatch.setattr(WooCommerceConnector, "_paginate", asked)
    first = await WooCommerceConnector().sync_orders(_woo_ctx())
    assert first.ok and first.created == 1
    assert [e["label"] for e in first.attention] == ["Order 55", "Order at position 2"]
    asked.return_value = [{"id": 8, "number": "55"}]
    last = await WooCommerceConnector().sync_orders(_woo_ctx(), since=SINCE, attention=first.attention)
    assert last.ok and last.created == 1 and last.attention == []
    assert asked.await_args.kwargs["params"] is None  # all of them: neither had an id to be read by


def _woo_orders(monkeypatch, *, by_id=(), changed=(), written=None):
    """The store answers ``by_id`` for the orders asked for by id and ``changed`` otherwise;
    ``written`` takes the place of the writer."""
    async def paginate(self, ctx, path, params=None):
        return copy.deepcopy(list(by_id if "include" in (params or {}) else changed))
    monkeypatch.setattr(WooCommerceConnector, "_paginate", paginate)
    monkeypatch.setattr("celerp.connectors.upsert.upsert_order_from_woocommerce",
                        written or AsyncMock(return_value="created"))


_ODD_ORDERS = pytest.mark.parametrize("odd", [
    {"line_items": None}, {"line_items": [None]}, {"shipping_lines": None}, {"fee_lines": ["text"]},
    {"refunds": ["text"]}], ids=["no-lines", "empty-line", "no-shipping", "text-fee", "text-refund"])


@_ODD_ORDERS
async def test_a_woocommerce_order_with_odd_details_stops_only_itself(connector_session, monkeypatch, odd):
    from celerp.models.projections import Projection

    def order(n: int) -> dict:
        return {"id": n, "number": str(n), "status": "pending", "currency": "USD", "total": "5.00",
                "line_items": [{"name": "Ring", "quantity": 1, "price": "5.00", "total": "5.00"}]}
    cid = await seed_company(connector_session)
    monkeypatch.setattr(WooCommerceConnector, "_paginate", AsyncMock(return_value=[{**order(8), **odd}, order(9)]))
    result = await WooCommerceConnector().sync_orders(_woo_ctx(str(cid)))
    came = await connector_session.scalars(select(Projection).where(
        Projection.company_id == cid, Projection.entity_type == "doc"))
    assert [doc.state["ref_id"] for doc in came] == ["WOO-9"]
    assert result.ok and [e["label"] for e in result.attention] == ["Order 8"]


@_ODD_ORDERS
@pytest.mark.parametrize("decision", [{"reconciled": True}, {"import_next": "s"}], ids=["reconciled", "import-next"])
async def test_a_persons_decision_stays_while_its_order_cannot_be_compared(monkeypatch, decision, odd):
    _woo_orders(monkeypatch, by_id=[{"id": 7, "number": "7", **odd}])
    decided = {"id": "7", "label": "Order 7", "reason": "Changed", "signature": "s", **decision}
    result = await WooCommerceConnector().sync_orders(_woo_ctx(), since=SINCE, attention=[decided])
    assert result.ok and result.attention == [decided]


@pytest.mark.parametrize("listed", [False, True], ids=["new", "listed"])
@pytest.mark.parametrize("failure", [ConnectionError("gone"), OperationalError("x", {}, Exception("gone"))],
                         ids=["connection", "database"])
async def test_a_failure_that_is_not_the_orders_fails_the_woocommerce_run(monkeypatch, listed, failure):
    entry = {"id": "7", "label": "Order 7", "reason": "Changed", "signature": "s", "import_next": "s"}
    _woo_orders(monkeypatch, written=AsyncMock(side_effect=failure),
                **{"by_id" if listed else "changed": [{"id": 7, "number": "7"}]})
    result = await WooCommerceConnector().sync_orders(_woo_ctx(), since=SINCE, attention=[entry] if listed else None)
    assert not result.ok and result.attention == ([entry] if listed else [])


async def test_a_listed_order_is_not_gone_when_the_store_answers_an_order_without_its_id(monkeypatch):
    gone = AsyncMock(return_value={"id": "7", "label": "Order 7", "reason": "Gone"})
    monkeypatch.setattr("celerp.connectors.upsert.hold_missing_woocommerce_order", gone)
    decided = {"id": "7", "label": "Order 7", "reason": "Held", "signature": "s", "reconciled": True}
    _woo_orders(monkeypatch, by_id=[{"number": "seven"}])
    result = await WooCommerceConnector().sync_orders(_woo_ctx(), since=SINCE, attention=[decided])
    assert result.ok and decided in result.attention
    gone.assert_not_awaited()


@pytest.mark.parametrize("row", [{}, "text"], ids=["no-id", "text"])
async def test_the_daily_check_calls_no_order_gone_on_an_answer_without_an_id(monkeypatch, row):
    gone = AsyncMock(return_value={"id": "7", "label": "Order 7", "reason": "Gone"})
    monkeypatch.setattr("celerp.connectors.upsert.hold_missing_woocommerce_order", gone)
    monkeypatch.setattr("celerp.connectors.upsert.list_imported_woocommerce_order_ids", AsyncMock(return_value=["7"]))
    _woo_orders(monkeypatch, by_id=[row])
    result = await WooCommerceConnector().sync_orders(_woo_ctx(), since=SINCE, reconcile=True)
    assert result.ok and result.attention == []
    gone.assert_not_awaited()


def test_the_card_names_the_record_the_reason_and_what_to_do():
    from fasthtml.common import to_xml
    from ui.routes.settings_connectors import _attention_list

    card = to_xml(_attention_list("shopify", [
        {"id": "1", "label": "Customer 1", "kind": "unwritten", "reason": "The date is locked", "entity": "contacts"},
        {"id": "2", "label": "Shirt", "kind": "stock_unknown", "entity_id": "item:abc", "reason": "No quantity",
         "entity": "products"}]))
    assert "Records needing attention" in card
    assert "Customer 1" in card and "The date is locked" in card
    assert "Correct it in Celerp or Shopify. The next sync tries it again." in card
    assert 'href="/inventory/item:abc"' in card


@pytest.mark.parametrize("name", ["shopify", "quickbooks", "xero"])
async def test_a_customer_whose_contact_was_deleted_in_celerp_counts_as_unchanged(connector_session, monkeypatch, name):
    """The contact stays deleted, nothing is listed, and the customer's order still comes in."""
    import uuid

    from celerp.events.engine import emit_event
    from celerp.models.projections import Projection
    from sqlalchemy import select

    session = connector_session
    cid = await seed_company(session)
    connector, ctx, _, _ = _platform(monkeypatch, name, "sync_contacts")
    ctx.company_id = str(cid)
    assert (await connector.sync_contacts(ctx)).created == 1
    contacts = select(Projection.entity_id, Projection.state).where(
        Projection.company_id == cid, Projection.entity_type == "contact")
    [(contact_id, _state)] = (await session.execute(contacts)).all()
    await emit_event(
        session, company_id=cid, entity_id=contact_id, entity_type="contact", event_type="crm.contact.updated",
        data={"fields_changed": {"deleted": {"new": True}}}, actor_id=None, location_id=None, source="api",
        idempotency_key=str(uuid.uuid4()), metadata_={})
    await session.commit()
    session.expire_all()
    before = (await session.execute(contacts)).all()

    result = await connector.sync_contacts(ctx)
    assert (result.ok, result.skipped, result.updated, result.attention) == (True, 1, 0, [])
    session.expire_all()
    assert (await session.execute(contacts)).all() == before

    connector, ctx, _, _ = _platform(monkeypatch, name, "sync_orders")
    ctx.company_id = str(cid)
    orders = await connector.sync_orders(ctx)
    assert (orders.ok, orders.created, orders.attention) == (True, 1, [])


# -- The first sync's preview, and an answer without its list ------------------------------------

def _split(rows) -> tuple[list[str], list[str]]:
    """What a preview read, and what it names as left out."""
    return ([getattr(r, "sku", None) or r.number for r in rows if not isinstance(r, UnreadRecord)],
            [r.label for r in rows if isinstance(r, UnreadRecord)])


async def test_a_woocommerce_preview_shows_what_was_read_and_names_what_was_not():
    with respx.mock as mock:
        mock.get(f"{WOO}/products").mock(return_value=httpx.Response(200, json=[
            _woo_product(1), _woo_product(2, sku=["odd"]), _woo_product(3, type="variable", name="Shoe")]))
        mock.get(f"{WOO}/products/3/variations").mock(return_value=httpx.Response(500, json={}))
        mock.get(f"{WOO}/orders").mock(return_value=httpx.Response(200, json=[{"id": 9, "number": "9"}, "text"]))
        products = await WooCommerceConnector().preview_products(_woo_ctx())
        orders = await WooCommerceConnector().preview_orders(_woo_ctx(), SINCE)
    read, left_out = _split(products)
    assert read == ["W-1"] and len(left_out) == 2
    assert any("Shoe" in label for label in left_out) and any("Product 2" in label for label in left_out)
    assert _split(orders) == (["9"], ["Order at position 2"])


_VARIATIONS_REFUSED = {
    "404": httpx.Response(404, json={"code": "rest_product_invalid", "message": "Invalid product"}),
    "400": httpx.Response(400, json={"message": "Bad product data"}),
    "not-a-list": httpx.Response(200, json={"message": "notice"}),
    "not-json": httpx.Response(200, text="<p>notice</p>")}


async def _shoe(answer, call: str):
    """A product, and one whose variations are answered with ``answer``."""
    how = {"side_effect": answer} if isinstance(answer, Exception) else {"return_value": answer}
    with respx.mock as mock:
        mock.get(f"{WOO}/products").mock(return_value=httpx.Response(200, json=[
            _woo_product(1), _woo_product(3, type="variable", name="Shoe")]))
        mock.get(f"{WOO}/products/3/variations").mock(**how)
        return await getattr(WooCommerceConnector(), call)(_woo_ctx())


@pytest.mark.parametrize("answer", _VARIATIONS_REFUSED.values(), ids=_VARIATIONS_REFUSED)
async def test_a_product_whose_variations_the_store_refuses_waits_on_the_list(imported, monkeypatch, answer):
    monkeypatch.setattr(WooCommerceConnector, "_reconcile_missing_product_links", AsyncMock(return_value=0))
    result = await _shoe(answer, "sync_products")
    assert (result.ok, list(imported)) == (True, ["W-1"])
    assert [(e["id"], e["label"], e["kind"]) for e in result.attention] == [("3", "Product Shoe variations", "unwritten")]
    [shoe] = [r for r in await _shoe(answer, "preview_products") if isinstance(r, UnreadRecord)]
    assert shoe.entry == result.attention[0]


@pytest.mark.parametrize("status", [401, 403, 408, 429, 500, None])
async def test_variations_the_store_does_not_answer_fail_the_run(imported, monkeypatch, status):
    monkeypatch.setattr("celerp.connectors.http.asyncio.sleep", AsyncMock())
    monkeypatch.setattr(WooCommerceConnector, "_reconcile_missing_product_links", AsyncMock(return_value=0))
    if status is None:
        with pytest.raises(httpx.ConnectError):
            await _shoe(httpx.ConnectError("down"), "sync_products")
        return
    result = await _shoe(httpx.Response(status, json={}), "sync_products")
    assert (result.ok, result.attention) == (False, [])
    [shoe] = [r for r in await _shoe(httpx.Response(status, json={}), "preview_products") if isinstance(r, UnreadRecord)]
    assert shoe.entry["kind"] == "unanswered"


def test_the_preview_says_apart_what_was_left_out_and_what_was_not_answered():
    from fasthtml.common import to_xml

    from ui.routes.settings_connectors_first_sync import _left_out

    shown = to_xml(_left_out("woocommerce", [
        UnreadRecord("2", "Product Hat", "WooCommerce").entry,
        UnreadRecord("3", "Product Shoe variations", "WooCommerce", "HTTP 500", "unanswered").entry], "en"))
    left_out, unanswered = shown.split("</details>")[:2]
    assert "Product Hat" in left_out and "names these on the connector page" in left_out and "Shoe" not in left_out
    assert "Product Shoe variations" in unanswered and "did not answer" in unanswered and "Hat" not in unanswered


async def test_a_shopify_product_without_its_list_of_variants_leaves_the_others_to_be_read():
    card = copy.deepcopy(GQL_PRODUCTS_PAGE_2[0])
    card["variants"]["nodes"][0]["sku"] = "GC"
    broken = {**copy.deepcopy(card), "legacyResourceId": "103", "title": "Odd",
              "variants": {"nodes": None, "pageInfo": {"hasNextPage": False, "endCursor": None}}}
    read, left_out = _split(await _shopify("preview_products", products=[broken, card]))
    assert (read, left_out) == (["GC"], ["Product Odd"])


async def test_a_shopify_preview_shows_what_was_read_and_names_what_was_not():
    card = copy.deepcopy(GQL_PRODUCTS_PAGE_2[0])
    card["variants"]["nodes"][0]["sku"] = "GC"
    broken = {**copy.deepcopy(card), "legacyResourceId": "103", "title": "No variants", "variants": None}
    read, left_out = _split(await _shopify("preview_products", products=[broken, card]))
    assert read == ["GC"] and len(left_out) == 1 and "No variants" in left_out[0]
    with respx.mock as mock:
        mock.post(GRAPHQL).mock(side_effect=_shop(orders=[{**GQL_ORDERS[0], "lineItems": None}, GQL_ORDERS[1]]))
        read, left_out = _split(await ShopifyConnector().preview_orders(_shopify_ctx(), SINCE))
    assert len(read) == 1 and "#1001" in left_out[0]


@pytest.mark.parametrize("platform", ["quickbooks", "xero"])
async def test_an_accounting_preview_shows_what_was_read_and_names_what_was_not(monkeypatch, platform):
    connector, ctx, answer = _accounting(monkeypatch, platform)
    answer(_ROWS[platform]["sync_products"])
    read, left_out = _split(await connector.preview_products(ctx))
    assert read == ["B"] and left_out == ["Item No id", "Item at position 2"]
    answer(_ROWS[platform]["sync_orders"])
    read, left_out = _split(await connector.preview_orders(ctx, SINCE))
    assert read == ["1002"] and left_out == ["Invoice 1001", "Invoice at position 2"]


async def test_the_preview_keeps_the_records_it_could_not_read_apart_from_its_counts(connector_session):
    from datetime import date

    from celerp.connectors.base import RemoteOrder, RemoteProduct
    from celerp.connectors.first_sync import build_preview

    cid = await seed_company(connector_session)
    store = WooCommerceConnector()
    missed = [UnreadRecord("2", "Product 2", "WooCommerce"), UnreadRecord(None, "Order at position 2", "WooCommerce")]
    store.preview_products = AsyncMock(return_value=[
        RemoteProduct(key="1", product_id="1", variation_id=None, sku="W-1", name="One", description=None,
                      price=1.0, modified=None), missed[0]])
    store.preview_orders = AsyncMock(return_value=[
        RemoteOrder(id="9", number="9", status="pending", created=None, total=1.0, currency="USD", posts=False), missed[1]])
    preview = await build_preview(store, _woo_ctx(str(cid)), {"products": "inbound", "orders": "inbound"},
                                  date(2026, 5, 1), SINCE, config_id=1)
    assert [p["sku"] for p in preview.new] == ["W-1"] and [o["number"] for o in preview.orders] == ["9"]
    assert [r["label"] for r in preview.unread] == ["Product 2", "Order at position 2"]
    assert all(r["reason"] for r in preview.unread) and "1 " in preview.order_effect


@pytest.mark.parametrize("platform", ["shopify", "woocommerce", "quickbooks", "xero"])
@pytest.mark.parametrize("answer", ["no-list", "not-an-object"])
async def test_a_success_answer_without_its_list_is_a_failed_read(monkeypatch, platform, answer):
    """It is never an empty list: the run fails and the next one starts from the same place."""
    if platform == "shopify":
        connector, ctx, bodies = ShopifyConnector(), _shopify_ctx(), ({"data": {"customers": {}}}, {"data": {}})
    elif platform == "woocommerce":
        connector, ctx, bodies = WooCommerceConnector(), _woo_ctx(), ({"code": "x"}, "text")
    else:
        ctx = ConnectorContext(company_id="test-co", access_token="t", store_handle="1", extra={"realm_id": "1"})
        connector = QuickBooksConnector() if platform == "quickbooks" else XeroConnector()
        bodies = ({"QueryResponse": {"maxResults": 5}} if platform == "quickbooks" else {"Status": "OK"}), ["odd"]
        monkeypatch.setattr("celerp.connectors.outbound_queue.queued_payloads", AsyncMock(return_value=[]))
    entity = "sync_products" if platform == "woocommerce" else "sync_contacts"
    with respx.mock as mock:
        mock.route().mock(return_value=httpx.Response(200, json=bodies[answer == "not-an-object"]))
        try:
            said = "; ".join((await getattr(connector, entity)(ctx, since=SINCE)).errors or [])
        except ValueError as exc:
            said = str(getattr(exc, "detail", exc))
    assert "list_unreadable" in said and connector.display_name in said


@pytest.mark.parametrize("answer", [
    {"Invoice": None}, {"Invoice": {"Id": "9"}}, {"totalCount": 1}, {"Item": [{"Id": "9"}]}, {"Item": []}])
async def test_a_quickbooks_answer_without_the_list_asked_for_is_a_failed_read(answer):
    from celerp.connectors.quickbooks import _query

    ctx = ConnectorContext(company_id="test-co", access_token="t", store_handle="1234567890")
    with respx.mock as mock:
        mock.route().mock(return_value=httpx.Response(200, json={"QueryResponse": answer}))
        with pytest.raises(ValueError, match="did not send the list"):
            await _query(ctx, "SELECT * FROM Invoice")


@pytest.mark.parametrize("answer", [
    {}, {"totalCount": 0}, {"startPosition": 1, "maxResults": 0}, {"Invoice": [], "maxResults": 0}])
async def test_a_quickbooks_answer_that_states_nothing_was_found_is_empty(answer):
    from celerp.connectors.quickbooks import _query

    ctx = ConnectorContext(company_id="test-co", access_token="t", store_handle="1234567890")
    with respx.mock as mock:
        mock.route().mock(return_value=httpx.Response(200, json={"QueryResponse": answer}))
        assert await _query(ctx, "SELECT * FROM Invoice WHERE Id IN ('9')") == []


@pytest.mark.parametrize("odd", [["Service"], {"value": "Service"}, 7])
async def test_a_quickbooks_item_with_an_odd_type_leaves_the_others_to_come_in(monkeypatch, odd):
    connector, ctx, answer = _accounting(monkeypatch, "quickbooks")
    answer([{"Id": "1", "Name": "Odd", "Sku": "A", "Type": odd}, {"Id": "2", "Name": "Good", "Sku": "B", "Type": "Inventory"}])
    monkeypatch.setattr("celerp.connectors.upsert.upsert_item", AsyncMock(return_value="created"))
    result = await connector.sync_products(ctx)
    assert (result.ok, result.created) == (True, 1)
    assert [(e["id"], e["kind"]) for e in result.attention] == [("1", "unwritten")]
    assert _split(await connector.preview_products(ctx)) == (["B"], ["Item Odd"])


@pytest.mark.parametrize("fields", [{}, {"Type": None}, {"Type": ["ACCREC"]}, {"Type": "SALE"}])
async def test_a_xero_invoice_whose_type_cannot_be_read_stays_listed(monkeypatch, fields):
    connector, ctx, answer = _accounting(monkeypatch, "xero")
    monkeypatch.setattr("celerp.connectors.upsert.invoices_awaiting_issue", AsyncMock(return_value=[]))
    answer([{"InvoiceID": "7", "InvoiceNumber": "INV-7", **fields},
            {"InvoiceID": "8", "InvoiceNumber": "BILL-8", "Type": "ACCPAY"}])
    listed = [{"id": "7", "label": "Invoice INV-7", "kind": "unwritten", "reason": "The date is locked"}]
    result = await connector.sync_orders(ctx, attention=listed)
    assert result.ok and [(e["id"], e["kind"]) for e in result.attention] == [("7", "unwritten")]
    assert _split(await connector.preview_orders(ctx, SINCE)) == ([], ["Invoice INV-7"])


async def test_a_quickbooks_answer_that_found_nothing_is_an_empty_list():
    ctx = ConnectorContext(company_id="test-co", access_token="t", store_handle="1", extra={"realm_id": "1"})
    with respx.mock as mock:
        mock.route().mock(return_value=httpx.Response(200, json={"QueryResponse": {}, "time": "2026-05-01"}))
        result = await QuickBooksConnector().sync_contacts(ctx, since=SINCE)
    assert result.ok and result.attention == []


@pytest.mark.parametrize("platform,rows,named", [
    ("quickbooks", [{"Id": "3", "Name": "Gift set", "Type": "Group"}, {"Id": "4", "Name": "Tools", "Type": "Category"},
                    {"Id": "5", "Type": "Service"}], [("3", "unsupported"), ("5", "no_sku")]),
    ("xero", [{"ItemID": "3", "Name": "Gift set"}], [("3", "no_sku")]),
])
async def test_an_accounting_item_left_out_is_named_with_what_to_do(monkeypatch, platform, rows, named):
    """A QuickBooks category is a folder, not an item, so it is not named."""
    connector, ctx, answer = _accounting(monkeypatch, platform)
    answer(rows)
    result = await connector.sync_products(ctx)
    assert result.ok and [(e["id"], e["kind"]) for e in result.attention] == named
    assert all(e["reason"] for e in result.attention)
    again = await connector.sync_products(ctx, since=SINCE, attention=result.attention)
    assert [e["id"] for e in again.attention] == [key for key, _ in named]
    if platform == "quickbooks":
        assert "Bundle" in str(result.attention[0]["reason"])
        assert [r.label for r in await connector.preview_products(ctx) if isinstance(r, UnreadRecord)] == ["Item Gift set"]
    answer([])  # deleted there, or no longer active
    assert (await connector.sync_products(ctx, since=SINCE, attention=again.attention)).attention == []


# -- An invoice whose figures its accounting system does not give --------------------------------


def _invoice(platform: str, *, lines=((2, 10, 20),), **figures) -> dict:
    """An open invoice of 20 with ``lines`` of (quantity, price, amount), None being a figure the
    system leaves out, and ``figures`` changed the same way."""
    def stated(fields: dict) -> dict:
        return {name: value for name, value in fields.items() if value is not None}

    if platform == "quickbooks":
        figures = {"total": 20, "due": 20, **figures}
        return stated({
            "Id": "2", "DocNumber": "1002", "TxnDate": "2026-05-02", "CurrencyRef": {"value": "USD"},
            "TotalAmt": figures.pop("total"), "Balance": figures.pop("due"), **figures,
            "Line": [stated({"DetailType": "SalesItemLineDetail", "Description": "Ring", "Amount": amount,
                             "SalesItemLineDetail": stated({"Qty": qty, "UnitPrice": price})})
                     for qty, price, amount in lines]})
    figures = {"total": 20, "due": 20, **figures}
    return stated({
        "Type": "ACCREC", "InvoiceID": "2", "InvoiceNumber": "1002", "Status": "AUTHORISED",
        "DateString": "2026-05-02T00:00:00", "CurrencyCode": "USD",
        "Total": figures.pop("total"), "AmountDue": figures.pop("due"), **figures,
        "LineItems": [stated({"Description": "Ring", "Quantity": qty, "UnitAmount": price, "LineAmount": amount})
                      for qty, price, amount in lines]})


@pytest.fixture
async def invoices(connector_session, monkeypatch):
    """``sync(platform, *invoices)`` imports what the system answers; it returns the run's result
    and the stored document of invoice 2, None when there is none."""
    from celerp.models.projections import Projection

    cid = await seed_company(connector_session)

    async def sync(platform: str, *rows: dict, attention=None):
        connector, ctx, answer = _accounting(monkeypatch, platform)
        ctx.company_id = str(cid)
        answer(list(rows))
        result = await connector.sync_orders(ctx, attention=attention)
        connector_session.expire_all()
        row = await connector_session.get(Projection, (cid, f"doc:{platform}:invoice:2"))
        return result, row and copy.deepcopy(row.state)
    return sync


BOTH = pytest.mark.parametrize("platform", ["quickbooks", "xero"])


@BOTH
@pytest.mark.parametrize("gap,named", [
    ({"total": None}, "the total"), ({"total": "n/a"}, "the total"),
    ({"due": None}, "the balance due"), ({"due": "n/a"}, "the balance due"),
    ({"lines": [("two dozen", 10, None)]}, "Ring"),
    ({"lines": [(2, "ask", None)]}, "Ring"), ({"lines": [(2, None, None)]}, "Ring"),
    ({"lines": [(None, 10, None)]}, "Ring"), ({"lines": [(2, 10, "n/a")], "total": None}, "the total"),
], ids=["no-total", "text-total", "no-balance", "text-balance", "text-quantity",
        "text-price", "quantity-alone", "price-alone", "text-amount-no-total"])
async def test_an_invoice_without_a_figure_waits_on_the_list_until_its_system_gives_it(invoices, platform, gap, named):
    other = {**_invoice(platform), "Id": "3", "InvoiceID": "3", "DocNumber": "1003", "InvoiceNumber": "1003"}
    result, doc = await invoices(platform, _invoice(platform, **gap), other)
    assert (result.ok, result.created, doc) == (True, 1, None)
    [entry] = result.attention
    assert (entry["id"], entry["label"], entry["kind"]) == ("2", "Invoice 1002", "unwritten")
    assert named in entry["reason"]["message"] and "save" in entry["reason"]["message"]

    result, doc = await invoices(platform, _invoice(platform), attention=result.attention)
    assert (result.created, result.attention) == (1, [])
    assert (doc["status"], doc["total"], doc["amount_outstanding"]) == ("open", 20.0, 20.0)


@BOTH
async def test_an_imported_invoice_keeps_its_figures_when_a_later_answer_lacks_one(invoices, platform):
    _, before = await invoices(platform, _invoice(platform))
    result, after = await invoices(platform, _invoice(platform, due=None))
    assert after == before
    assert [entry["id"] for entry in result.attention] == ["2"]


@BOTH
@pytest.mark.parametrize("line,stored", [
    ((None, None, None), (1, 0.0, 0.0)), ((None, None, 20), (1, 20.0, 20.0)), ((None, 10, 20), (2, 10.0, 20.0)),
    ((2, None, 20), (2, 10.0, 20.0)), ((2, 10, None), (2, 10.0, 20.0)), ((0, 10, 0), (0, 10.0, 0.0)),
    ((2, 10, 18), (2, 10.0, 18.0)), ((None, 0, 0), (1, 0.0, 0.0)), ((None, 0, None), (1, 0.0, 0.0)),
    ((0, None, 0), (0, 0.0, 0.0)), ((3, None, 100), (3, 33.333, 100.0)), ((30000, None, 100), (30000, 0.003333, 100.0)),
], ids=["description-only", "amount-alone", "no-quantity", "no-price", "no-amount", "zero-quantity", "discounted",
        "free", "free-without-amount", "zero-quantity-without-price", "uneven-price", "price-below-its-decimals"])
async def test_a_line_its_other_figures_settle_is_an_ordinary_line(invoices, platform, line, stored):
    result, doc = await invoices(platform, _invoice(platform, lines=[line]))
    assert (result.ok, result.created, result.attention) == (True, 1, [])
    [kept] = doc["line_items"]
    assert (kept["name"], kept["quantity"], kept["unit_price"], kept["line_total"]) == ("Ring", *stored)


@BOTH
@pytest.mark.parametrize("line", [(None, 7, 20), (None, 10, 18), (None, 0.001, 20), (0, None, 20), ("two dozen", None, 20)],
                         ids=["no-multiple", "fraction", "many-quantities-fit", "zero-quantity", "text-quantity"])
async def test_a_line_whose_amount_does_not_settle_its_quantity_is_one_unit_at_that_amount(invoices, platform, line):
    result, doc = await invoices(platform, _invoice(platform, lines=[line]))
    assert (result.created, result.attention, doc["total"]) == (1, [], 20.0)
    [kept] = doc["line_items"]
    assert (kept["quantity"], kept["unit_price"], kept["line_total"]) == (1, float(line[2]), float(line[2]))


@pytest.mark.parametrize("discount", [{"DiscountRate": 10}, {"DiscountAmount": 2}], ids=["rate", "amount"])
@pytest.mark.parametrize("line", [(None, 10, 18), (2, None, 18), (2, 10, None)], ids=["quantity", "price", "amount"])
async def test_a_figure_left_out_of_a_discounted_xero_line_counts_its_discount(invoices, line, discount):
    invoice = _invoice("xero", lines=[line], total=18, due=18)
    invoice["LineItems"][0].update(discount)
    _, doc = await invoices("xero", invoice)
    [kept] = doc["line_items"]
    assert (kept["quantity"], kept["unit_price"], kept["line_total"]) == (2, 10.0, 18.0)


async def test_a_discounted_xero_quantity_is_found_through_the_rounding_of_its_amount(invoices):
    invoice = _invoice("xero", lines=[(None, 9.99, 26.97)], total=26.97, due=26.97)
    invoice["LineItems"][0]["DiscountRate"] = 10
    _, doc = await invoices("xero", invoice)
    assert doc["line_items"][0]["quantity"] == 3


async def test_a_shopify_line_whose_discount_does_not_divide_evenly_comes_in(connector_session):
    from celerp.connectors.upsert import upsert_order_from_shopify
    from celerp.models.projections import Projection

    cid = await seed_company(connector_session)
    await upsert_order_from_shopify(str(cid), {
        "id": 71, "name": "#71", "created_at": "2026-05-02T10:00:00Z", "currency": "USD", "financial_status": "pending",
        "total_price": "29.00", "line_items": [
            {"title": "Ring", "quantity": 3, "price": "10.00", "discount_allocations": [{"amount": "1.00"}]}]})
    [doc] = [row.state for row in (await connector_session.execute(
        select(Projection).where(Projection.company_id == cid, Projection.entity_type == "doc"))).scalars()]
    [kept] = doc["line_items"]
    assert (doc["total"], kept["quantity"], kept["unit_price"], kept["line_total"]) == (29.0, 3, 9.667, 29.0)


@pytest.mark.parametrize("platform,stated", [
    ("quickbooks", {"TxnTaxDetail": {"TotalTax": 1.4}}),
    ("xero", {"SubTotal": 20, "TotalTax": 1.4}),
])
async def test_a_total_left_out_is_its_lines_and_tax(invoices, platform, stated):
    result, doc = await invoices(platform, _invoice(platform, total=None, due=21.4, **stated))
    assert (result.attention, doc["total"], doc["amount_outstanding"]) == ([], 21.4, 21.4)


async def test_a_quickbooks_total_left_out_is_worked_out_when_its_subtotal_agrees(invoices):
    invoice = _invoice("quickbooks", total=None, due=21.4, TxnTaxDetail={"TotalTax": 1.4})
    invoice["Line"].append({"DetailType": "SubTotalLineDetail", "Amount": 20})
    _, doc = await invoices("quickbooks", invoice)
    assert doc["total"] == 21.4


@pytest.mark.parametrize("unsure", [
    {"GlobalTaxCalculation": "TaxInclusive"},
    {"Line": [{"DetailType": "DiscountLineDetail", "Amount": 2}]},
    {"Line": [{"DetailType": "SubTotalLineDetail", "Amount": 45}]},
    {"Line": [{"DetailType": "SalesItemLineDetail", "Description": "Chain", "SalesItemLineDetail": {}}]},
], ids=["tax-inclusive", "discount", "another-subtotal", "line-without-figures"])
async def test_a_quickbooks_total_its_lines_do_not_settle_is_not_worked_out(invoices, unsure):
    invoice = _invoice("quickbooks", total=None, TxnTaxDetail={"TotalTax": 1.4})
    invoice = {**invoice, **unsure, "Line": invoice["Line"] + unsure.get("Line", [])}
    result, doc = await invoices("quickbooks", invoice)
    assert doc is None and "the total" in result.attention[0]["reason"]["message"]


@pytest.mark.parametrize("stated,due", [
    ({"AmountPaid": 5, "AmountCredited": 3}, 12.0), ({"Status": "PAID"}, 0.0)], ids=["part-paid", "paid"])
async def test_a_xero_balance_left_out_is_what_its_payments_leave(invoices, stated, due):
    result, doc = await invoices("xero", {**_invoice("xero", due=None), **stated})
    assert (result.attention, doc["amount_outstanding"]) == ([], due)


@pytest.mark.parametrize("key, params, told", [
    ("connectors.record_unreadable", {}, False),
    ("connectors.attention_figure_missing", {"figure": "total"}, False),
    ("connectors.attention_reread_refused", {}, False),
    ("connectors.attention_item_type", {"type": "Bundle"}, True),
])
def test_the_card_says_once_what_to_do_about_a_record_that_did_not_come_in(key, params, told):
    from fasthtml.common import to_xml

    from celerp.accounting_roles import catalog_refusal
    from ui.i18n import t
    from ui.routes.settings_connectors import _attention_item

    entry = {"id": "900", "label": "Order 900", "kind": "unwritten",
             "reason": catalog_refusal(key, service="WooCommerce", **params)}
    html = to_xml(_attention_item("woocommerce", entry, "en"))
    assert (t("connectors.attention_retried", "en", service="WooCommerce") in html) is told


# -- Text and values the database cannot keep ----------------------------------------------------

_NUL = "Go\x00od"


def _with_nul(platform: str, entity: str) -> dict:
    """The one record the platform answers, a NUL character in the text a person reads."""
    if platform == "shopify":
        row = copy.deepcopy({"sync_products": GQL_PRODUCTS_PAGE_1[0], "sync_orders": GQL_ORDERS[1],
                             "sync_contacts": GQL_CUSTOMERS[1]}[entity])
        if entity == "sync_products":
            row["title"] = _NUL
            row["media"] = _conn([])
        elif entity == "sync_orders":
            row["lineItems"]["nodes"][0]["title"] = _NUL
        else:
            row["firstName"] = _NUL
        return row
    if platform == "woocommerce":
        return _woo_product(2, name=_NUL)
    if entity == "sync_orders":
        [line] = (row := _invoice(platform)).get("Line") or row["LineItems"]
        line["Description"] = _NUL
        return row
    row = _ROWS[platform][entity][-1]
    return {**row, "DisplayName" if "DisplayName" in row else "Name": _NUL}


def _answers(mock, platform: str, entity: str, row: dict) -> None:
    """The platform's own answer to each read of its list, as it is sent."""
    if platform == "shopify":
        mock.post(GRAPHQL).mock(side_effect=_shop(**{
            {"sync_products": "products", "sync_orders": "orders", "sync_contacts": "customers"}[entity]: [row]}))
    elif platform == "woocommerce":
        mock.get(f"{WOO}/products").mock(return_value=httpx.Response(200, json=[row]))
    elif platform == "quickbooks":
        name = {"sync_products": "Item", "sync_orders": "Invoice", "sync_contacts": "Customer"}[entity]
        mock.get(QBO).mock(return_value=httpx.Response(200, json={"QueryResponse": {name: [row], "maxResults": 1}}))
    else:
        name = {"sync_products": "Items", "sync_orders": "Invoices", "sync_contacts": "Contacts"}[entity]
        mock.get(url__regex=rf".*/{name}(\?.*)?$").mock(return_value=httpx.Response(200, json={name: [row]}))


@pytest.mark.parametrize("since", [None, SINCE], ids=["first", "later"])
@pytest.mark.parametrize("platform,entity", [("woocommerce", "sync_products"), ("shopify", "sync_products"), *_WRITERS])
async def test_a_record_with_a_nul_character_in_its_text_comes_in_without_it(
        connector_session, monkeypatch, platform, entity, since):
    from celerp.models.projections import Projection

    cid = str(await seed_company(connector_session))
    if platform in ("quickbooks", "xero"):
        connector, ctx, _ = _accounting(monkeypatch, platform)
    else:
        connector, ctx = ((ShopifyConnector(), _shopify_ctx()) if platform == "shopify"
                          else (WooCommerceConnector(), _woo_ctx()))
    ctx.company_id = cid
    with respx.mock(assert_all_called=False) as mock:
        _answers(mock, platform, entity, _with_nul(platform, entity))
        result = await getattr(connector, entity)(ctx, since=since)
    assert result.ok and result.created >= 1, (result.errors, result.attention)
    assert not [e for e in result.attention or [] if e.get("kind") == "unwritten"]
    stored = json.dumps([row.state for row in (await connector_session.scalars(
        select(Projection).where(Projection.company_id == ctx.company_id))).all()])
    assert "Good" in stored and "\\u0000" not in stored


async def test_a_nul_character_on_a_later_page_of_an_orders_lines_is_left_out(connector_session):
    order = copy.deepcopy(GQL_ORDERS[1])
    [line] = order["lineItems"]["nodes"]
    order["lineItems"]["pageInfo"] = {"hasNextPage": True, "endCursor": "c0"}

    def answer(request):
        if "orders(" in json.loads(request.content)["query"]:
            return httpx.Response(200, json={"data": {"orders": _conn([order])}})
        return httpx.Response(200, json={"data": {"node": {"lineItems": _conn([{**line, "title": _NUL}])}}})
    ctx = _shopify_ctx(str(await seed_company(connector_session)))
    with respx.mock as mock:
        mock.post(GRAPHQL).mock(side_effect=answer)
        result = await ShopifyConnector().sync_orders(ctx)
    assert (result.ok, result.created, result.attention) == (True, 1, []), (result.errors, result.attention)


def test_text_is_kept_as_it_was_sent_but_for_what_no_database_text_can_hold():
    from celerp.connectors.base import listed

    rows = [{"a\x00": ["x\x00y", {"b": "half \ud83d pair"}], "n": 1, "t": True, "none": None, "name": "Zoë 💎"}]
    assert listed({"rows": rows}, "rows", "Xero") == [
        {"a": ["xy", {"b": "half ? pair"}], "n": 1, "t": True, "none": None, "name": "Zoë 💎"}]


async def _database_error(session, statement: str, **values) -> Exception:
    """What the database driver raises for ``statement``."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    with pytest.raises(DBAPIError) as raised:
        await session.execute(text(statement), values)
    await session.rollback()
    return raised.value


_VALUE_ERRORS = {
    "number-too-large": ("SELECT '99999999999'::int", {}),
    "unreadable-date": ("SELECT '2026-02-31'::date", {}),
    "nul": ("SELECT CAST(:v AS jsonb)", {"v": '"a\\u0000"'}),
    "number-the-driver-refuses": ("SELECT CAST(:v AS int)", {"v": 99999999999}),
}


def _connected(monkeypatch, platform: str, entity: str, writer) -> tuple:
    """The connector and context of a platform that holds one record, handed to ``writer``."""
    if (platform, entity) in _WRITERS:
        monkeypatch.setattr(f"celerp.connectors.upsert.{_WRITERS[platform, entity]}", writer)
        return _platform(monkeypatch, platform, entity)[:2]
    if platform == "shopify":
        monkeypatch.setattr(items, "upsert_external_product", writer)
        product = copy.deepcopy(GQL_PRODUCTS_PAGE_2[0])
        product["variants"]["nodes"][0]["sku"] = "GC"
        monkeypatch.setattr(ShopifyConnector, "_read_all", AsyncMock(return_value=[product]))
        return ShopifyConnector(), _shopify_ctx()
    if entity == "sync_products":
        monkeypatch.setattr(items, "upsert_external_product", writer)
        monkeypatch.setattr(WooCommerceConnector, "_reconcile_missing_product_links", AsyncMock(return_value=0))
        rows = [_woo_product(7)]
    else:
        monkeypatch.setattr("celerp.connectors.upsert.upsert_order_from_woocommerce", writer)
        rows = [{"id": 9, "number": "9"}]
    monkeypatch.setattr(WooCommerceConnector, "_paginate", AsyncMock(return_value=rows))
    return WooCommerceConnector(), _woo_ctx("00000000-0000-0000-0000-000000000001")


_EVERY_LIST = [("woocommerce", "sync_products"), ("woocommerce", "sync_orders"), ("shopify", "sync_products"), *_WRITERS]


@pytest.mark.parametrize("problem", list(_VALUE_ERRORS))
@pytest.mark.parametrize("platform,entity", _EVERY_LIST)
async def test_a_value_the_database_does_not_take_is_its_records_problem(
        connector_session, monkeypatch, platform, entity, problem):
    statement, values = _VALUE_ERRORS[problem]
    writer = AsyncMock(side_effect=await _database_error(connector_session, statement, **values))
    connector, ctx = _connected(monkeypatch, platform, entity, writer)
    listed = None
    for since in (None, SINCE):
        result = await getattr(connector, entity)(ctx, since=since, attention=listed)
        assert result.ok, result.errors
        [entry] = listed = result.attention
        assert (entry["kind"], entry["reason"]["message_key"]) == ("unwritten", "connectors.record_unreadable")
        assert "SELECT" not in json.dumps(entry)


@pytest.mark.parametrize("platform,entity", _EVERY_LIST)
@pytest.mark.parametrize("state", ["55P03", "40P01", "57014", "08006", "53300", None])
async def test_a_failure_of_the_database_itself_still_fails_the_run(monkeypatch, platform, entity, state):
    from sqlalchemy.exc import DBAPIError, InterfaceError

    behind = Exception("connection is closed")
    if state:
        behind.sqlstate = state
    failure = (DBAPIError if state else InterfaceError)("SELECT 1", {}, behind)
    connector, ctx = _connected(monkeypatch, platform, entity, AsyncMock(side_effect=failure))
    result = await getattr(connector, entity)(ctx)
    assert not result.ok and not result.attention
