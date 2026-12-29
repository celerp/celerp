# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""
Tests for celerp/connectors/* - comprehensive coverage.

Covers: base enums, direction filtering, registry, sync_runner with direction,
webhook registration/validation, outbound queue, daily scheduler,
per-platform sync (Shopify, QB, Xero, WC), and HTTP endpoints.
"""
from __future__ import annotations

import os

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import pytest
import respx
import httpx
from connector_test_support import shopify_from_rest, shopify_graphql_url, shopify_search  # noqa: F401
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from celerp.connectors.base import (
    ConnectorContext,
    SyncEntity,
    SyncFrequency,
    ConnectorCategory,
)
from celerp.connectors.execution import ExecutionRefused
from celerp.connectors.shopify import ShopifyConnector
from celerp.connectors.webhooks import WebhookEvent, topic_to_entity, handle_webhook
import celerp.connectors as connector_registry
from connector_test_support import connector_session  # noqa: F401

# A sync reads its connection's directions from the database, so every test here needs its tables.
pytestmark = pytest.mark.usefixtures("_db_engine")



# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
def ctx():
    return ConnectorContext(
        company_id="test-company",
        access_token="shpat_test123",
        store_handle="test-store.myshopify.com",
    )


@pytest.fixture
def shopify():
    return ShopifyConnector()


def test_sync_frequency_values():
    assert SyncFrequency.REALTIME.value == "realtime"
    assert SyncFrequency.MANUAL.value == "manual"
    assert SyncFrequency.DAILY.value == "daily"


def test_connector_category_values():
    assert ConnectorCategory.WEBSITE.value == "website"
    assert ConnectorCategory.ACCOUNTING.value == "accounting"


# ── Registry tests ────────────────────────────────────────────────────────────

def test_registry_get_shopify():
    c = connector_registry.get("shopify")
    assert c.name == "shopify"


def test_registry_get_unknown():
    with pytest.raises(KeyError, match="Unknown connector"):
        connector_registry.get("nonexistent")


def test_all_connectors_returns_list():
    result = connector_registry.all_connectors()
    assert len(result) >= 4
    names = [c.name for c in result]
    assert "shopify" in names
    assert "woocommerce" in names
    assert "quickbooks" in names
    assert "xero" in names


# ── ShopifyConnector metadata ─────────────────────────────────────────────────

def test_shopify_metadata(shopify):
    assert shopify.name == "shopify"
    assert shopify.display_name == "Shopify"
    assert set(shopify.entity_flows) == {"products", "stock", "orders", "customers"}
    assert shopify.category == ConnectorCategory.WEBSITE


# ── Shopify webhook support ──────────────────────────────────────────────────

def test_shopify_validate_webhook(shopify):
    import hmac as _hmac
    import hashlib
    import base64
    secret = "test_secret_123"
    payload = b'{"id": 123}'
    computed = _hmac.new(secret.encode(), payload, hashlib.sha256).digest()
    signature = base64.b64encode(computed).decode()
    assert shopify.validate_webhook(payload, signature, secret)


def test_shopify_validate_webhook_bad_signature(shopify):
    assert not shopify.validate_webhook(b'{"id": 123}', "bad_sig", "secret")


# ── sync_products ─────────────────────────────────────────────────────────────

SHOPIFY_PRODUCTS = {
    "products": [
        {
            "id": 111,
            "title": "Blue Sapphire Ring",
            "variants": [
                {"id": 1001, "sku": "BSR-001", "title": "Default Title", "price": "1200.00", "inventory_quantity": 5},
                {"id": 1002, "sku": "BSR-001-L", "title": "Large", "price": "1250.00", "inventory_quantity": 2},
            ],
        },
        {
            "id": 222,
            "title": "No SKU Product",
            "variants": [{"id": 2001, "sku": "", "title": "Default Title", "price": "99.00", "inventory_quantity": 0}],
        },
    ]
}


@pytest.mark.asyncio
@respx.mock
async def test_sync_products_creates_items(shopify, ctx):
    respx.post(shopify_graphql_url("test-store")).mock(
        side_effect=shopify_from_rest(httpx.Response(200, json=SHOPIFY_PRODUCTS)))
    with patch("celerp_inventory.services.upsert_external_product", new=AsyncMock(return_value=("created", "item:resolved"))):
        result = await shopify.sync_products(ctx)
    assert result.ok
    assert result.created == 2
    assert result.skipped == 1
    assert result.entity == SyncEntity.PRODUCTS


@pytest.mark.asyncio
@respx.mock
async def test_sync_products_skips_duplicate(shopify, ctx):
    respx.post(shopify_graphql_url("test-store")).mock(
        side_effect=shopify_from_rest(httpx.Response(200, json=SHOPIFY_PRODUCTS)))
    with patch("celerp_inventory.services.upsert_external_product", new=AsyncMock(return_value=("noop", "item:resolved"))):
        result = await shopify.sync_products(ctx)
    assert result.created == 0
    assert result.skipped == 3


@pytest.mark.asyncio
@respx.mock
async def test_sync_products_api_error(shopify, ctx):
    respx.post(shopify_graphql_url("test-store")).mock(
        side_effect=shopify_from_rest(httpx.Response(401, json={"errors": "Invalid API key"})))
    with patch("celerp.connectors.relay_token.fetch_context", new=AsyncMock(return_value=ctx)):
        result = await shopify.sync_products(ctx)
    assert not result.ok
    assert "connectors.shopify_reconnect" in result.errors[0]  # no new token: the store must be reconnected


def _refused_once_then(body: dict, tokens: list[str]):
    """A store that refuses its first request and answers *body* after, noting the token
    each request carried."""
    answers = iter([httpx.Response(401, json={"errors": "Invalid API key"})])

    def answer(request):
        tokens.append(request.headers["X-Shopify-Access-Token"])
        return next(answers, None) or shopify_from_rest(httpx.Response(200, json=body))(request)
    return answer


@pytest.mark.asyncio
@respx.mock
async def test_a_renewed_token_for_the_same_store_is_used(shopify, ctx):
    tokens: list[str] = []
    respx.post(shopify_graphql_url("test-store")).mock(side_effect=_refused_once_then(SHOPIFY_PRODUCTS, tokens))
    renewed = ConnectorContext(company_id=ctx.company_id, access_token="shpat_renewed", store_handle="test-store")
    with patch("celerp.connectors.relay_token.fetch_context", new=AsyncMock(return_value=renewed)), \
         patch("celerp_inventory.services.upsert_external_product",
               new=AsyncMock(return_value=("created", "item:resolved"))):
        result = await shopify.sync_products(ctx)
    assert result.ok and result.created == 2
    assert tokens == ["shpat_test123", "shpat_renewed"]


@pytest.mark.asyncio
@respx.mock
async def test_a_renewed_token_for_another_store_is_never_sent(shopify, ctx):
    """The relay now names a different store: its token never reaches this store's
    work, which stops and says the store must be checked again."""
    tokens: list[str] = []
    respx.post(shopify_graphql_url("test-store")).mock(side_effect=_refused_once_then(SHOPIFY_PRODUCTS, tokens))
    respx.post(shopify_graphql_url("other-store")).mock(side_effect=_refused_once_then(SHOPIFY_PRODUCTS, tokens))
    other = ConnectorContext(company_id=ctx.company_id, access_token="shpat_other",
                             store_handle="other-store.myshopify.com")
    with patch("celerp.connectors.relay_token.fetch_context", new=AsyncMock(return_value=other)), \
         pytest.raises(ExecutionRefused) as stopped:
        await shopify.sync_products(ctx)
    assert stopped.value.reason == "store_unchecked"
    assert tokens == ["shpat_test123"]
    assert ctx.access_token == "shpat_test123"


@pytest.mark.asyncio
@pytest.mark.parametrize(("raised", "reason", "pacing"), [
    ("RelayUnavailable", "relay_unavailable", "retry"),
    ("StoreSyncRefused", "store_sync_refused", "park"),
])
@respx.mock
async def test_a_refused_token_meets_the_relays_answer_as_its_refusal(shopify, ctx, raised, reason, pacing):
    """When the store refuses its token, the relay's answer to the renewal stops the work
    as the same refusal it would meet at its start: unreachable is retried, a store that
    must be opened from Shopify Admin waits for the person, told what to do."""
    from celerp.connectors.execution import REFUSALS
    from celerp.connectors import relay_token

    tokens: list[str] = []
    respx.post(shopify_graphql_url("test-store")).mock(side_effect=_refused_once_then(SHOPIFY_PRODUCTS, tokens))
    error = getattr(relay_token, raised)
    error = error("relay returned 503") if raised == "RelayUnavailable" else error("connectors.shopify_reconnect")
    with patch("celerp.connectors.relay_token.fetch_context", new=AsyncMock(side_effect=error)), \
         pytest.raises(ExecutionRefused) as stopped:
        await shopify.sync_products(ctx)
    assert stopped.value.reason == reason and REFUSALS[reason] == pacing
    if raised == "StoreSyncRefused":
        assert stopped.value.detail["message_key"] == "connectors.shopify_reconnect"


@pytest.mark.asyncio
@respx.mock
async def test_sync_products_variant_name_includes_variant_title(shopify, ctx):
    products = {
        "products": [{
            "id": 1, "title": "Ring",
            "variants": [{"id": 1, "sku": "R-L", "title": "Large", "price": "100", "inventory_quantity": 1}],
        }]
    }
    respx.post(shopify_graphql_url("test-store")).mock(
        side_effect=shopify_from_rest(httpx.Response(200, json=products)))
    captured = []

    async def capture_upsert(_company_id, **kwargs):
        captured.append(kwargs)
        return "created", "item:resolved"

    with patch("celerp_inventory.services.upsert_external_product", new=capture_upsert):
        await shopify.sync_products(ctx)
    assert len(captured) == 1
    assert "Large" in captured[0]["name"]


# ── sync_orders ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
@respx.mock
async def test_sync_orders_creates_docs(shopify, ctx):
    orders = {"orders": [{"id": 9001, "name": "#1001", "financial_status": "paid", "line_items": []}]}
    respx.post(shopify_graphql_url("test-store")).mock(
        side_effect=shopify_from_rest(httpx.Response(200, json=orders)))
    with patch("celerp.connectors.upsert.upsert_order_from_shopify", new=AsyncMock(return_value="created")):
        result = await shopify.sync_orders(ctx)
    assert result.ok
    assert result.created == 1


# ── sync_contacts ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
@respx.mock
async def test_sync_contacts(shopify, ctx):
    customers = {"customers": [{"id": 1, "email": "buyer@example.com", "first_name": "Alice", "last_name": "Smith"}]}
    respx.post(shopify_graphql_url("test-store")).mock(
        side_effect=shopify_from_rest(httpx.Response(200, json=customers)))
    with patch("celerp.connectors.upsert.upsert_contact_from_shopify", new=AsyncMock(return_value="created")):
        result = await shopify.sync_contacts(ctx)
    assert result.ok
    assert result.created == 1


# ── store_handle validation ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_sync_products_missing_store_handle(shopify):
    ctx_no_handle = ConnectorContext(company_id="c", access_token="tok", store_handle=None)
    result = await shopify.sync_products(ctx_no_handle)
    assert not result.ok
    assert result.errors


# ── sync_runner with direction filtering ──────────────────────────────────────

# ── Webhook: topic_to_entity ─────────────────────────────────────────────────

def test_topic_to_entity_shopify_products():
    assert topic_to_entity("products/create") == "products"
    assert topic_to_entity("products/update") == "products"
    assert topic_to_entity("products/delete") == "products"


def test_topic_to_entity_shopify_orders():
    assert topic_to_entity("orders/create") == "orders"
    assert topic_to_entity("orders/updated") == "orders"


def test_topic_to_entity_shopify_customers():
    assert topic_to_entity("customers/create") == "contacts"
    assert topic_to_entity("customers/update") == "contacts"


def test_topic_to_entity_wc_product():
    assert topic_to_entity("product.created") == "products"
    assert topic_to_entity("product.updated") == "products"


def test_topic_to_entity_wc_order():
    assert topic_to_entity("order.created") == "orders"


def test_topic_to_entity_wc_customer():
    assert topic_to_entity("customer.created") == "contacts"


def test_topic_to_entity_unknown():
    assert topic_to_entity("refund/created") is None


# ── Webhook: handle_webhook ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_handle_webhook_unknown_topic():
    event = WebhookEvent(platform="shopify", topic="refund/created")
    with patch("celerp.connectors.webhooks.run_sync", new=AsyncMock()) as mock_sync:
        await handle_webhook(event, "test")
        mock_sync.assert_not_called()


@pytest.mark.asyncio
async def test_handle_webhook_unknown_platform():
    event = WebhookEvent(platform="unknown_platform", topic="products/update")
    with patch("celerp.connectors.webhooks.run_sync", new=AsyncMock()) as mock_sync:
        await handle_webhook(event, "test")
        mock_sync.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("products, applied", [("off", False), ("inbound", True)])
async def test_woocommerce_delete_webhook_rechecks_current_direction(
        connector_session, monkeypatch, products, applied):
    """A deletion is applied only while products sync at all; with Products Off the
    execution refuses it."""
    from celerp import connectors
    from connector_test_support import connect, seed_company, stand_in_execution

    cid = await seed_company(connector_session, "DeleteHook")
    await connect(connector_session, cid, "woocommerce", {"products": products, "orders": "inbound"},
                  first_sync="completed")
    ctx = ConnectorContext(company_id=str(cid), access_token="k:s", store_handle="https://shop.test")
    stand_in_execution(monkeypatch, ctx)
    event = WebhookEvent(platform="woocommerce", topic="product.deleted", payload={"id": 10})
    with patch.object(connectors.get("woocommerce"), "handle_product_deleted", new=AsyncMock()) as deleted:
        await handle_webhook(event, cid)

    if applied:
        deleted.assert_awaited_once_with(ctx, {"id": 10})
    else:
        deleted.assert_not_awaited()


# ── ConnectorConfig model ────────────────────────────────────────────────────

# ── /connectors router (HTTP) ─────────────────────────────────────────────────

_FAKE_SESSION_TOKEN = "test-session-token-abc123"


@pytest.fixture(autouse=False)
def patch_session_token():
    import celerp.gateway.state as gw_state
    gw_state.set_session_token(_FAKE_SESSION_TOKEN)
    yield
    gw_state.set_session_token("")


@pytest.mark.asyncio
async def test_connectors_require_session_token(client):
    resp = await client.post("/auth/register", json={
        "email": "connector_gate_test@test.com",
        "password": "testpass123",
        "name": "Test User",
        "company_name": "Gate Test Co",
    })
    assert resp.status_code == 200, resp.text
    headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
    resp = await client.get("/connectors/", headers=headers)
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_list_connectors(client, patch_session_token):
    resp = await client.post("/auth/register", json={
        "email": "connector_http_test@test.com",
        "password": "testpass123",
        "name": "Test User",
        "company_name": "Connector Test Co",
    })
    assert resp.status_code == 200, resp.text
    headers = {
        "Authorization": f"Bearer {resp.json()['access_token']}",
        "X-Session-Token": _FAKE_SESSION_TOKEN,
    }
    resp = await client.get("/connectors/", headers=headers)
    assert resp.status_code == 200
    names = [c["name"] for c in resp.json()]
    assert "shopify" in names


@pytest.mark.asyncio
async def test_sync_unknown_connector(client, patch_session_token):
    resp = await client.post("/auth/register", json={
        "email": "connector_http_test2@test.com",
        "password": "testpass123",
        "name": "Test User",
        "company_name": "Connector Test Co 2",
    })
    headers = {
        "Authorization": f"Bearer {resp.json()['access_token']}",
        "X-Session-Token": _FAKE_SESSION_TOKEN,
    }
    resp = await client.post("/connectors/nonexistent/sync", headers=headers, json={
        "entity": "products",
        "access_token": "tok",
    })
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_sync_unsupported_entity(client, patch_session_token):
    resp = await client.post("/auth/register", json={
        "email": "connector_http_test3@test.com",
        "password": "testpass123",
        "name": "Test User",
        "company_name": "Connector Test Co 3",
    })
    headers = {
        "Authorization": f"Bearer {resp.json()['access_token']}",
        "X-Session-Token": _FAKE_SESSION_TOKEN,
    }
    resp = await client.post("/connectors/shopify/sync", headers=headers, json={
        "entity": "widgets",   # not a valid SyncEntity → rejected at the schema layer
        "access_token": "tok",
    })
    assert resp.status_code == 422



@pytest.mark.asyncio
async def test_sync_asks_for_an_update_when_the_relay_requires_one(
        client, connector_session, patch_session_token, monkeypatch):
    from celerp.connectors.relay_token import ConnectorUpgradeRequired
    from celerp.models.connector_config import ConnectorConfig
    from connector_test_support import stand_in_execution
    from test_helpers import register_admin

    session = connector_session
    stand_in_execution(monkeypatch)

    headers = {"Authorization": f"Bearer {await register_admin(client)}",
               "X-Session-Token": _FAKE_SESSION_TOKEN}
    company_id = (await client.get("/companies/me", headers=headers)).json()["id"]
    from connector_test_support import record_first_sync

    config = ConnectorConfig(company_id=str(company_id), connector="xero")
    session.add(config)
    await session.flush()
    await record_first_sync(session, config, "completed")
    await session.commit()
    with patch("celerp.connectors.relay_token.fetch_context", new=AsyncMock(
            side_effect=ConnectorUpgradeRequired("error.connector_update_needed", service="Xero"))):
        resp = await client.post("/connectors/xero/sync", headers=headers, json={"entity": "contacts"})
    assert resp.status_code == 426
    assert resp.json()["detail"]["message_key"] == "error.connector_update_needed"


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "status", "shown"), [
    (ValueError("Xero refused the contact list."), 400, "Xero refused the contact list."),
    (RuntimeError("socket closed"), 502, "socket closed"),
])
async def test_a_failed_manual_sync_answers_what_went_wrong(
        client, connector_session, patch_session_token, error, status, shown):
    """A refusal the sync raises reaches the person as a refusal (400); anything else as a
    sync error naming the service (502), never an unhandled 500."""
    from celerp.models.connector_config import ConnectorConfig
    from connector_test_support import record_first_sync
    from test_helpers import register_admin
    from ui.i18n import refusal_text

    session = connector_session
    headers = {"Authorization": f"Bearer {await register_admin(client)}",
               "X-Session-Token": _FAKE_SESSION_TOKEN}
    company_id = (await client.get("/companies/me", headers=headers)).json()["id"]
    config = ConnectorConfig(company_id=str(company_id), connector="xero")
    session.add(config)
    await session.flush()
    await record_first_sync(session, config, "completed")
    await session.commit()
    with patch("celerp.connectors.sync_runner.run_sync", new=AsyncMock(side_effect=error)):
        resp = await client.post("/connectors/xero/sync", headers=headers, json={"entity": "contacts"})
    assert resp.status_code == status, resp.text
    message = refusal_text(resp.json()["detail"])
    assert shown in message
    if status == 502:
        assert "Xero" in message


# ── QuickBooks connector tests ────────────────────────────────────────────────

@pytest.fixture
def qb():
    from celerp.connectors.quickbooks import QuickBooksConnector
    return QuickBooksConnector()


@pytest.fixture
def qb_ctx():
    return ConnectorContext(
        company_id="test-company",
        access_token="qb_access_token_test",
        store_handle="1234567890",
    )


def test_registry_get_quickbooks():
    c = connector_registry.get("quickbooks")
    assert c.name == "quickbooks"


@pytest.mark.asyncio
@respx.mock
async def test_quickbooks_sync_products_success(qb, qb_ctx):
    mock_response = {
        "QueryResponse": {
            "Item": [
                {"Id": "1", "Name": "Widget", "Sku": "WGT-001", "Type": "Inventory",
                 "UnitPrice": 25.00, "PurchaseCost": 10.00},
                {"Id": "2", "Name": "Consulting", "Sku": "", "Type": "Service",
                 "UnitPrice": 150.00},
            ]
        }
    }
    respx.get("https://quickbooks.api.intuit.com/v3/company/1234567890/query").mock(
        return_value=httpx.Response(200, json=mock_response)
    )
    with patch("celerp.connectors.upsert.upsert_item", new_callable=AsyncMock) as mock_upsert:
        mock_upsert.return_value = "created"
        result = await qb.sync_products(qb_ctx)
    assert result.created == 2
    assert result.ok


@pytest.mark.asyncio
@respx.mock
async def test_quickbooks_sync_products_api_error(qb, qb_ctx):
    respx.get("https://quickbooks.api.intuit.com/v3/company/1234567890/query").mock(
        return_value=httpx.Response(401, json={"error": "Unauthorized"})
    )
    result = await qb.sync_products(qb_ctx)
    assert not result.ok


@pytest.mark.asyncio
@respx.mock
async def test_quickbooks_sync_orders(qb, qb_ctx):
    mock_response = {
        "QueryResponse": {
            "Invoice": [
                {"Id": "100", "DocNumber": "INV-001",
                 "CustomerRef": {"name": "ACME Corp"},
                 "TotalAmt": 500.00, "Balance": 500.00},
            ]
        }
    }
    respx.get("https://quickbooks.api.intuit.com/v3/company/1234567890/query").mock(
        return_value=httpx.Response(200, json=mock_response)
    )
    with patch("celerp.connectors.upsert.upsert_invoice_from_quickbooks", new_callable=AsyncMock) as mock_up:
        mock_up.return_value = "created"
        result = await qb.sync_orders(qb_ctx)
    assert result.created == 1
    assert result.ok


@pytest.mark.asyncio
@respx.mock
async def test_quickbooks_sync_contacts(qb, qb_ctx):
    mock_response = {
        "QueryResponse": {
            "Customer": [
                {"Id": "200", "DisplayName": "ACME Corp", "PrimaryEmailAddr": {"Address": "acme@example.com"}},
            ]
        }
    }
    respx.get("https://quickbooks.api.intuit.com/v3/company/1234567890/query").mock(
        return_value=httpx.Response(200, json=mock_response)
    )
    with patch("celerp.connectors.upsert.upsert_contact_from_quickbooks", new_callable=AsyncMock) as mock_up:
        mock_up.return_value = "created"
        result = await qb.sync_contacts(qb_ctx)
    assert result.created == 1
    assert result.ok


def test_quickbooks_requires_realm_id(qb):
    from celerp.connectors.quickbooks import _base_url
    ctx_no_realm = ConnectorContext(company_id="c", access_token="tok", store_handle=None)
    with pytest.raises(ValueError, match="realmId"):
        _base_url(ctx_no_realm)


# ── Xero connector tests ──────────────────────────────────────────────────────

@pytest.fixture
def xero():
    from celerp.connectors.xero import XeroConnector
    return XeroConnector()


@pytest.fixture
def xero_ctx():
    return ConnectorContext(
        company_id="test-company",
        access_token="",
        store_handle="tenant-uuid-1234",
    )


def test_registry_get_xero():
    c = connector_registry.get("xero")
    assert c.name == "xero"


def test_all_connectors_includes_all_four():
    names = [c.name for c in connector_registry.all_connectors()]
    assert "quickbooks" in names
    assert "xero" in names
    assert "shopify" in names
    assert "woocommerce" in names


@pytest.mark.asyncio
@respx.mock
async def test_xero_sync_products_success(xero, xero_ctx, xero_relay):
    respx.get(f"{xero_relay}/Items").mock(
        return_value=httpx.Response(200, json={
            "Items": [
                {"ItemID": "aaa-111", "Code": "WIDGET-001", "Name": "Widget",
                 "SalesDetails": {"UnitPrice": 30.00},
                 "PurchaseDetails": {"UnitPrice": 12.00}},
                {"ItemID": "bbb-222", "Code": "", "Name": "No-Code Item"},
            ]
        })
    )
    with patch("celerp.connectors.upsert.upsert_item", new_callable=AsyncMock) as mock_up:
        mock_up.return_value = "created"
        result = await xero.sync_products(xero_ctx)
    assert result.created == 1
    assert result.skipped == 1
    assert result.ok


@pytest.mark.asyncio
@respx.mock
async def test_xero_sync_orders_filters_non_accrec(xero, xero_ctx, xero_relay, _db_engine):
    respx.get(f"{xero_relay}/Invoices").mock(
        return_value=httpx.Response(200, json={
            "Invoices": [
                {"InvoiceID": "inv-1", "Type": "ACCREC", "InvoiceNumber": "INV-001",
                 "Contact": {"Name": "ACME"}, "Total": 100.0},
                {"InvoiceID": "inv-2", "Type": "ACCPAY", "InvoiceNumber": "BILL-001",
                 "Contact": {"Name": "Vendor"}, "Total": 50.0},
            ]
        })
    )
    with patch("celerp.connectors.upsert.upsert_invoice_from_xero", new_callable=AsyncMock) as mock_up:
        mock_up.return_value = "created"
        result = await xero.sync_orders(xero_ctx)
    assert result.created == 1
    assert result.skipped == 1


@pytest.mark.asyncio
@respx.mock
async def test_xero_sync_contacts(xero, xero_ctx, xero_relay):
    respx.get(f"{xero_relay}/Contacts").mock(
        return_value=httpx.Response(200, json={
            "Contacts": [
                {"ContactID": "c-1", "Name": "ACME Corp", "EmailAddress": "acme@example.com"},
            ]
        })
    )
    with patch("celerp.connectors.upsert.upsert_contact_from_xero", new_callable=AsyncMock) as mock_up:
        mock_up.return_value = "created"
        result = await xero.sync_contacts(xero_ctx)
    assert result.created == 1
    assert result.ok


# ── WooCommerce connector tests ──────────────────────────────────────────────

@pytest.fixture
def wc():
    from celerp.connectors.woocommerce import WooCommerceConnector
    return WooCommerceConnector()


@pytest.fixture
def wc_ctx(_db_engine):
    """A WooCommerce context for a company id the module boundary looks up in the
    database, so the schema must exist even when this is a worker's first test."""
    return ConnectorContext(
        company_id="00000000-0000-0000-0000-000000000001",
        access_token="ck_test123:cs_test456",
        store_handle="https://mystore.example.com",
    )


def test_woocommerce_validate_webhook(wc):
    import hmac as _hmac
    import hashlib
    import base64
    secret = "wc_webhook_secret"
    payload = b'{"id": 456}'
    computed = _hmac.new(secret.encode(), payload, hashlib.sha256).digest()
    signature = base64.b64encode(computed).decode()
    assert wc.validate_webhook(payload, signature, secret)


def test_woocommerce_requires_store_handle():
    from celerp.connectors.woocommerce import _base_url
    ctx = ConnectorContext(company_id="c", access_token="k:s", store_handle=None)
    with pytest.raises(ValueError, match="store_handle"):
        _base_url(ctx)


def test_woocommerce_requires_colon_in_token():
    from celerp.connectors.woocommerce import _auth
    ctx = ConnectorContext(company_id="c", access_token="no_colon", store_handle="https://x.com")
    with pytest.raises(ValueError, match="consumer_key:consumer_secret"):
        _auth(ctx)


@pytest.mark.asyncio
@respx.mock
async def test_woocommerce_sync_products(wc, wc_ctx):
    respx.get("https://mystore.example.com/wp-json/wc/v3/products").mock(
        return_value=httpx.Response(200, json=[
            {"id": 1, "sku": "WC-PROD-1", "name": "T-Shirt", "regular_price": "29.99"},
            {"id": 2, "sku": "", "name": "No SKU Item", "regular_price": "10.00"},
        ], headers={"X-WP-TotalPages": "1"})
    )
    reconcile = AsyncMock(return_value=0)
    with patch(
        "celerp_inventory.services.upsert_external_product",
        new=AsyncMock(return_value=("created", "item:test")),
    ), patch("celerp.connectors.woocommerce.pull_store_files", new=AsyncMock()), patch.object(
        wc, "_reconcile_missing_product_links", new=reconcile
    ):
        result = await wc.sync_products(wc_ctx)
    assert result.ok
    # The product with no SKU is not imported; it waits on a person.
    assert result.created == 1
    assert [e["id"] for e in result.attention] == ["2"]
    reconcile.assert_awaited_once()


@pytest.mark.asyncio
@respx.mock
async def test_woocommerce_sync_orders(wc, wc_ctx):
    respx.get("https://mystore.example.com/wp-json/wc/v3/orders").mock(
        return_value=httpx.Response(200, json=[
            {"id": 100, "status": "processing", "line_items": []},
        ], headers={"X-WP-TotalPages": "1"})
    )
    with patch("celerp.connectors.upsert.upsert_order_from_woocommerce", new=AsyncMock(return_value="created")):
        result = await wc.sync_orders(wc_ctx)
    assert result.ok
    assert result.created == 1


@pytest.mark.asyncio
@respx.mock
async def test_woocommerce_sync_products_api_error(wc, wc_ctx):
    respx.get("https://mystore.example.com/wp-json/wc/v3/products").mock(
        return_value=httpx.Response(403, json={"code": "woocommerce_rest_cannot_view"})
    )
    result = await wc.sync_products(wc_ctx)
    assert not result.ok


# ── RateLimitedClient tests ──────────────────────────────────────────────────

@pytest.mark.asyncio
@respx.mock
async def test_rate_limited_client_retries_429():
    from celerp.connectors.http import RateLimitedClient
    route = respx.get("https://api.example.com/test")
    route.side_effect = [
        httpx.Response(429, headers={"Retry-After": "0.01"}),
        httpx.Response(200, json={"ok": True}),
    ]
    async with RateLimitedClient(max_retries=3, backoff_base=0.01) as client:
        resp = await client.get("https://api.example.com/test")
    assert resp.status_code == 200


@pytest.mark.asyncio
@respx.mock
async def test_rate_limited_client_gives_up_after_max_retries():
    from celerp.connectors.http import RateLimitedClient
    respx.get("https://api.example.com/test").mock(
        return_value=httpx.Response(429)
    )
    async with RateLimitedClient(max_retries=1, backoff_base=0.01) as client:
        resp = await client.get("https://api.example.com/test")
    assert resp.status_code == 429


# ── Daily scheduler unit tests ───────────────────────────────────────────────

def test_daily_scheduler_check_interval():
    from celerp.connectors.daily_scheduler import _CHECK_INTERVAL_SECONDS
    assert _CHECK_INTERVAL_SECONDS == 3600


@pytest.mark.asyncio
async def test_reset_of_a_connector_no_company_owns_needs_the_installation_owner(
    client, session, patch_session_token,
):
    """Only the installation owner resets a connector no company owns: it is
    disconnected remotely first, then removed, and no company becomes its owner."""
    from test_helpers import invite_user, register_admin

    owner_h = {"Authorization": f"Bearer {await register_admin(client)}",
               "X-Session-Token": _FAKE_SESSION_TOKEN}
    admin_h = {"Authorization": f"Bearer {await invite_user(client, session, owner_h, 'reset-admin@example.test', 'admin')}",
               "X-Session-Token": _FAKE_SESSION_TOKEN}
    order = []
    lock = AsyncMock(return_value=[SimpleNamespace(webhook_ids=["11"])])
    remote = AsyncMock(side_effect=lambda *a, **k: order.append("remote"))
    release = AsyncMock(side_effect=lambda *a, **k: order.append("release"))
    with patch("celerp.connectors.ownership.lock_unassigned_connector", lock), \
         patch("celerp.connectors.remote_state.revoke_connector_remote_state", remote), \
         patch("celerp.connectors.ownership.release_unassigned_connector", release), \
         patch("celerp.config.ensure_instance_id", return_value="inst-reset"):
        refused = await client.delete("/connectors/woocommerce/unassigned", headers=admin_h)
        assert refused.status_code == 403
        lock.assert_not_awaited()

        r = await client.delete("/connectors/woocommerce/unassigned", headers=owner_h)
        assert r.status_code == 200 and r.json() == {"ok": True}
    remote.assert_awaited_once_with("inst-reset", "woocommerce", webhook_ids=["11"], force=False)
    assert order == ["remote", "release"]


@pytest.mark.asyncio
async def test_reset_keeps_the_connector_when_remote_cleanup_fails(
    client, patch_session_token,
):
    from celerp.connectors.remote_state import ConnectorRemoteCleanupError
    from test_helpers import register_admin

    owner_h = {"Authorization": f"Bearer {await register_admin(client)}",
               "X-Session-Token": _FAKE_SESSION_TOKEN}
    release = AsyncMock()
    with patch("celerp.connectors.ownership.lock_unassigned_connector",
               AsyncMock(return_value=[SimpleNamespace(webhook_ids=[])])), \
         patch("celerp.connectors.remote_state.revoke_connector_remote_state",
               AsyncMock(side_effect=ConnectorRemoteCleanupError("store did not answer"))), \
         patch("celerp.connectors.ownership.release_unassigned_connector", release):
        r = await client.delete("/connectors/woocommerce/unassigned", headers=owner_h)
    assert r.json() == {"ok": False, "error": "relay_error", "detail": "store did not answer"}
    release.assert_not_awaited()
