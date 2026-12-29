# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Shopify connector tests."""
from __future__ import annotations

import os
os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch
import pytest
import respx
import httpx
from connector_test_support import shopify_from_rest, shopify_graphql_url, shopify_search  # noqa: F401

from celerp.connectors.shopify import ShopifyConnector
from celerp.connectors.base import SyncEntity

# A sync reads its connection's directions from the database, so every test here needs its tables.
pytestmark = pytest.mark.usefixtures("_db_engine")


@pytest.fixture
def shopify():
    return ShopifyConnector()


@pytest.fixture
def mock_upsert_item():
    with patch("celerp_inventory.services.upsert_external_product", new_callable=AsyncMock, return_value=("created", "item:resolved")) as m:
        yield m


# -- sync_products --

@pytest.mark.asyncio
async def test_sync_products_creates_items(shopify, ctx_shopify, mock_upsert_item):
    with respx.mock:
        respx.post(shopify_graphql_url("test-store")).mock(
            side_effect=shopify_from_rest(httpx.Response(200, json={"products": [
                {"id": 1, "title": "Widget", "variants": [
                    {"id": 10, "sku": "WDG-001", "title": "Default Title", "price": "9.99", "inventory_quantity": 5}
                ]}
            ]})))
        result = await shopify.sync_products(ctx_shopify)
    assert result.created == 1
    assert result.entity == SyncEntity.PRODUCTS
    mock_upsert_item.assert_called_once()


@pytest.mark.asyncio
async def test_sync_products_skips_no_sku(shopify, ctx_shopify, mock_upsert_item):
    with respx.mock:
        respx.post(shopify_graphql_url("test-store")).mock(
            side_effect=shopify_from_rest(httpx.Response(200, json={"products": [
                {"id": 1, "title": "Widget", "variants": [
                    {"id": 10, "sku": "", "title": "Default Title", "price": "9.99"}
                ]}
            ]})))
        result = await shopify.sync_products(ctx_shopify)
    assert result.skipped == 1
    assert result.created == 0
    mock_upsert_item.assert_not_called()


@pytest.mark.asyncio
async def test_sync_products_keeps_zero_price(shopify, ctx_shopify, mock_upsert_item):
    """A real price of 0 must be kept as 0.0, not collapsed to None."""
    with respx.mock:
        respx.post(shopify_graphql_url("test-store")).mock(
            side_effect=shopify_from_rest(httpx.Response(200, json={"products": [
                {"id": 1, "title": "Freebie", "images": [], "variants": [
                    {"id": 10, "sku": "FREE-1", "title": "Default Title", "price": "0.00", "inventory_quantity": 1}
                ]}
            ]})))
        await shopify.sync_products(ctx_shopify)
    assert mock_upsert_item.call_args_list[0].kwargs["sale_price"] == 0.0


@pytest.mark.asyncio
async def test_sync_products_missing_price_is_none(shopify, ctx_shopify, mock_upsert_item):
    """A genuinely-absent price maps to None (not 0)."""
    with respx.mock:
        respx.post(shopify_graphql_url("test-store")).mock(
            side_effect=shopify_from_rest(httpx.Response(200, json={"products": [
                {"id": 1, "title": "Unpriced", "images": [], "variants": [
                    {"id": 10, "sku": "UNP-1", "title": "Default Title", "inventory_quantity": 1}
                ]}
            ]})))
        await shopify.sync_products(ctx_shopify)
    assert mock_upsert_item.call_args_list[0].kwargs["sale_price"] is None


@pytest.mark.asyncio
async def test_sync_products_variant_naming(shopify, ctx_shopify, mock_upsert_item):
    """Default Title variant uses product title only; named variants get appended."""
    with respx.mock:
        respx.post(shopify_graphql_url("test-store")).mock(
            side_effect=shopify_from_rest(httpx.Response(200, json={"products": [
                {"id": 1, "title": "T-Shirt", "variants": [
                    {"id": 10, "sku": "TS-RED", "title": "Red / Large", "price": "25.00"},
                    {"id": 11, "sku": "TS-DEF", "title": "Default Title", "price": "25.00"},
                ]}
            ]})))
        result = await shopify.sync_products(ctx_shopify)
    assert result.created == 2
    calls = mock_upsert_item.call_args_list
    # First variant: has named variant
    assert "Red / Large" in calls[0].kwargs["name"]
    # Second variant: default title, should use product name only
    assert calls[1].kwargs["name"] == "T-Shirt"


@pytest.mark.asyncio
async def test_sync_products_links_the_variant_and_pulls_images_by_item(shopify, ctx_shopify, mock_upsert_item):
    with respx.mock, patch("celerp.connectors.shopify.pull_store_files", new_callable=AsyncMock) as pull:
        respx.post(shopify_graphql_url("test-store")).mock(
            side_effect=shopify_from_rest(httpx.Response(200, json={"products": [
                {"id": 1, "title": "Widget", "images": [{"src": "https://i.test/a.jpg", "position": 1}], "variants": [
                    {"id": 10, "sku": "WDG-001", "title": "Default Title", "price": "9.99",
                     "inventory_quantity": 5, "inventory_management": "shopify"},
                ]}
            ]})))
        await shopify.sync_products(ctx_shopify)
    kwargs = mock_upsert_item.call_args.kwargs
    assert (kwargs["platform"], kwargs["product_id"], kwargs["variation_id"]) == ("shopify", "1", "10")
    assert kwargs["seed_quantity"] is True
    assert pull.await_args.kwargs["entity_id"] == "item:resolved"


@pytest.mark.asyncio
async def test_sync_products_skips_images_for_a_product_with_sync_turned_off(shopify, ctx_shopify, mock_upsert_item):
    mock_upsert_item.return_value = ("disabled", "item:resolved")
    with respx.mock, patch("celerp.connectors.shopify.pull_store_files", new_callable=AsyncMock) as pull:
        respx.post(shopify_graphql_url("test-store")).mock(
            side_effect=shopify_from_rest(httpx.Response(200, json={"products": [
                {"id": 1, "title": "Widget", "images": [{"src": "https://i.test/a.jpg"}], "variants": [
                    {"id": 10, "sku": "WDG-001", "title": "Default Title", "price": "9.99"},
                ]}
            ]})))
        result = await shopify.sync_products(ctx_shopify)
    assert result.skipped == 1
    pull.assert_not_called()


@pytest.mark.asyncio
async def test_sync_products_api_error(shopify, ctx_shopify):
    with respx.mock:
        respx.post(shopify_graphql_url("test-store")).mock(
            side_effect=shopify_from_rest(httpx.Response(500)))
        result = await shopify.sync_products(ctx_shopify)
    assert result.errors
    assert result.created == 0


@pytest.mark.asyncio
async def test_sync_products_incremental(shopify, ctx_shopify, mock_upsert_item):
    """A since date reads only what changed from then on."""
    since = datetime(2026, 1, 15, tzinfo=timezone.utc)
    with respx.mock:
        route = respx.post(shopify_graphql_url("test-store")).mock(
            side_effect=shopify_from_rest(httpx.Response(200, json={"products": []})))
        await shopify.sync_products(ctx_shopify, since=since)
    assert shopify_search(route) == "updated_at:>='2026-01-15T00:00:00+00:00'"


# -- sync_orders --

@pytest.mark.asyncio
async def test_sync_orders_error_accumulation(shopify, ctx_shopify):
    """All order errors must be captured, not just the first."""
    with respx.mock:
        respx.post(shopify_graphql_url("test-store")).mock(
            side_effect=shopify_from_rest(httpx.Response(200, json={"orders": [
                {"id": 1, "name": "#1001"},
                {"id": 2, "name": "#1002"},
                {"id": 3, "name": "#1003"},
            ]})))
        from unittest.mock import AsyncMock, patch
        with patch("celerp.connectors.upsert.upsert_order_from_shopify", new_callable=AsyncMock, side_effect=ValueError("test error")):
            result = await shopify.sync_orders(ctx_shopify)
    assert result.errors is None
    listed = [entry["id"] for entry in result.attention if entry["kind"] == "unwritten"]
    assert len(listed) == 3, f"Expected 3 listed orders, got {result.attention}"
