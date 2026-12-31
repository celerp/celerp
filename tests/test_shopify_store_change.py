# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A company whose Shopify connection finds another store linked starts over: the first sync waits for review, the old store's
product links are history, and the next sync reads the whole store. The store can be
unlinked and linked in Shopify Admin alone, so whichever meets the new store first
(a redeemed code, the settings page, a sync) starts it over. The same store linked again
changes nothing.

These run on the real database through the app's own requests; Celerp Connect is mocked."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

from connector_test_support import add_item, connected, item_state
from migration_support import real_client, real_engine  # noqa: F401
from test_first_sync_requests import store_owner  # noqa: F401 - fixture
from test_shopify_link_ownership import (  # noqa: F401 - instance_key is a fixture
    OTHER, SHOP, _cloud, _config, _first_state, _h, _redeem, _relay, _view, instance_key)

pytestmark = pytest.mark.asyncio

ITEM = "item:linked"


async def _watermark(cid: str):
    from celerp.connectors.sync_runner import _last_success_watermark
    return await _last_success_watermark(cid, "shopify", "products")


async def _linked(cid: str) -> bool:
    from celerp.connectors.product_links import external_link_for_state
    from celerp.db import get_session_ctx
    async with get_session_ctx() as session:
        return bool(external_link_for_state(await item_state(session, cid, ITEM), "shopify"))


def _store_token(mock, shop: str) -> None:
    mock.get(f"{_relay()}/tokens/shopify/access-token").mock(return_value=httpx.Response(
        200, json={"platform": "shopify", "access_token": "shpat_x", "store_handle": shop}))


async def _execute(cid: str) -> None:
    """A scheduled sync's admission: the store it would work on is checked, no more."""
    from celerp.connectors.execution import connector_execution
    async with connector_execution(cid, "shopify", "schedule", ["products"]):
        pass


async def _synced_with(mock, cid: str, shop: str) -> None:
    """The connection has completed its first sync with *shop*, holds a product link to it
    and a products cursor, and has synced with it since."""
    import uuid

    from celerp.db import get_session_ctx
    from celerp.models.sync_run import SyncRun

    await connected(cid, "shopify", {"products": "inbound"})
    async with get_session_ctx() as session:
        await add_item(session, uuid.UUID(cid), ITEM, "SKU-1", external_links={"shopify": {
            "product_id": "11", "variant_id": "22", "sync_enabled": True}})
        at = datetime.now(timezone.utc) - timedelta(hours=1)
        session.add(SyncRun(company_id=cid, connector="shopify", entity="products", direction="inbound",
                            started_at=at, finished_at=at, created_count=1, updated_count=0, skipped_count=0,
                            status="success"))
        await session.commit()
    _store_token(mock, shop)
    await _execute(cid)
    assert await _watermark(cid) is not None and await _linked(cid)


async def _started_over(real_engine, cid: str) -> tuple:
    return await _first_state(real_engine, cid), await _watermark(cid), await _linked(cid)


async def test_redeeming_another_stores_code_starts_over(store_owner, real_engine):
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        await _synced_with(mock, store_owner.cid, SHOP)
        r, _ = await _redeem(store_owner.api, store_owner.tok, mock, httpx.Response(200, json=_view(OTHER)))
    assert r.status_code == 200, r.text
    assert await _started_over(real_engine, store_owner.cid) == ("pending", None, False)


async def test_another_store_gets_neither_the_old_stores_queued_work_nor_its_order_start_day(
        store_owner, real_engine):
    """Changes waiting to be sent were for the old store's products, and the day orders are
    imported from was chosen for its history: neither carries over to the store linked now."""
    from datetime import date

    from celerp.connectors.outbound_queue import enqueue_outbound, queued_outbound
    from celerp.db import get_session_ctx
    from celerp.models.connector_config import ConnectorConfig

    cid = store_owner.cid
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        await _synced_with(mock, cid, SHOP)
        async with get_session_ctx() as session:
            config = await session.get(ConnectorConfig, (await _config(real_engine, cid)).id)
            config.orders_from = date(2026, 1, 15)
            config.entity_directions = {**(config.entity_directions or {}), "stock": "outbound"}
            await session.commit()
        await enqueue_outbound(cid, "shopify", "inventory", ITEM)
        assert await queued_outbound(cid, "shopify", "inventory") == [ITEM]
        r, _ = await _redeem(store_owner.api, store_owner.tok, mock, httpx.Response(200, json=_view(OTHER)))
    assert r.status_code == 200, r.text
    assert await queued_outbound(cid, "shopify", "inventory") == []
    assert (await _config(real_engine, cid)).orders_from is None


async def test_redeeming_the_same_stores_code_changes_nothing(store_owner, real_engine):
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        await _synced_with(mock, store_owner.cid, SHOP)
        config, cursor = (await _config(real_engine, store_owner.cid)).id, await _watermark(store_owner.cid)
        r, _ = await _redeem(store_owner.api, store_owner.tok, mock, httpx.Response(200, json=_view(SHOP)))
        await _execute(store_owner.cid)
    assert r.status_code == 200, r.text
    assert await _started_over(real_engine, store_owner.cid) == ("completed", cursor, True)
    assert (await _config(real_engine, store_owner.cid)).id == config


async def test_the_settings_page_shows_the_review_for_the_store_linked_in_shopify(store_owner, real_engine):
    """The code was redeemed in Shopify Admin, so the page is the first to meet the store."""
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        await _synced_with(mock, store_owner.cid, SHOP)
        _store_token(mock, OTHER)
        mock.get(f"{_relay()}/shopify/link").mock(return_value=httpx.Response(200, json=_view(OTHER)))
        page = await store_owner.ui.get("/settings/connectors/shopify")
        follow = re.search(r'<div[^>]*hx-post="([^"]+/follow)"[^>]*hx-trigger="load"', page.text)
        assert follow, page.text
        r = await store_owner.ui.post(follow[1])
        assert r.headers.get("HX-Refresh") == "true", r.text
        page = await store_owner.ui.get("/settings/connectors/shopify")
        assert "/follow" not in page.text
    assert page.status_code == 200, page.text
    assert await _started_over(real_engine, store_owner.cid) == ("pending", None, False)
    assert "/settings/connectors/shopify/first-sync" in page.text


async def test_a_sync_that_finds_another_store_starts_over_and_does_not_run(store_owner, real_engine):
    from celerp.connectors.execution import ExecutionRefused

    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        await _synced_with(mock, store_owner.cid, SHOP)
        _store_token(mock, OTHER)
        try:
            await _execute(store_owner.cid)
            reason = None
        except ExecutionRefused as refused:
            reason = refused.reason
        # The connection has started over: the page has nothing left to follow.
        mock.get(f"{_relay()}/shopify/link").mock(return_value=httpx.Response(200, json=_view(OTHER)))
        again = await store_owner.api.get("/connectors/shopify/link", headers=_h(store_owner.tok))
    assert await _started_over(real_engine, store_owner.cid) == ("pending", None, False)
    assert reason == "first_sync_not_started"
    assert again.status_code == 200 and again.json()["other_store"] is False


async def test_a_running_sync_keeps_the_store_until_it_ends(store_owner, real_engine):
    """A sync that began with the old store still writes its products, so nothing starts
    over under it; the page follows the store once it has ended."""
    from celerp.connectors.execution import connector_execution

    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        await _synced_with(mock, store_owner.cid, SHOP)
        mock.get(f"{_relay()}/shopify/link").mock(return_value=httpx.Response(200, json=_view(OTHER)))
        running, done = asyncio.Event(), asyncio.Event()

        async def sync() -> None:
            async with connector_execution(store_owner.cid, "shopify", "schedule", ["products"]):
                running.set()
                await done.wait()

        task = asyncio.create_task(sync())
        await asyncio.wait_for(running.wait(), 30)
        during = await store_owner.ui.post("/settings/connectors/shopify/follow")
        state = await _first_state(real_engine, store_owner.cid)
        done.set()
        await task
        after = await store_owner.ui.post("/settings/connectors/shopify/follow")
    assert (during.status_code, state) == (204, "completed")
    assert after.headers.get("HX-Refresh") == "true"
    assert await _started_over(real_engine, store_owner.cid) == ("pending", None, False)


async def test_a_started_first_sync_never_imports_another_store_than_the_one_reviewed(
        store_owner, real_engine, monkeypatch):
    """Celerp stops right after Start. Before it runs again the reviewed store is unlinked
    in Shopify and another one linked: nothing of the other store is imported with the
    choices made for the first, and its own first sync waits for review."""
    from unittest.mock import AsyncMock

    from celerp.connectors import first_sync, sync_runner
    from celerp.connectors.execution import ExecutionRefused
    from celerp.connectors.ownership import bound_store
    from celerp.connectors.sync_runner import execute_first_sync
    from celerp.db import get_session_ctx

    monkeypatch.setattr(first_sync, "_preview_products", AsyncMock())
    monkeypatch.setattr("celerp.connectors.webhook_reconcile.reconcile_webhooks", AsyncMock())
    monkeypatch.setattr("celerp_connectors.routes._spawn_first_sync", lambda *_a: None)
    imported = AsyncMock()
    monkeypatch.setattr(sync_runner, "run_sync", imported)
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        await connected(store_owner.cid, "shopify", {"products": "inbound"}, first_sync="pending")
        _store_token(mock, SHOP)
        page = await store_owner.ui.get("/settings/connectors/shopify/first-sync", params={"fragment": "1"})
        version = re.search(r'name="preview_version" value="([0-9a-f]{64})"', page.text)
        assert version, page.text
        r = await store_owner.ui.post("/settings/connectors/shopify/first-sync", headers={"HX-Request": "true"},
                                      data={"match": "keep", "preview_version": version[1]})
        assert r.status_code == 204, r.text
        async with get_session_ctx() as session:
            reviewed = await bound_store(session, store_owner.cid, "shopify")
        _store_token(mock, OTHER)
        with pytest.raises(ExecutionRefused):
            await execute_first_sync(store_owner.cid, "shopify")
    assert imported.await_count == 0
    assert reviewed == SHOP
    assert await _first_state(real_engine, store_owner.cid) == "pending"
