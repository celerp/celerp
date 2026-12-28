# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Sync Now after a first sync that failed in part: what came in completely syncs again,
and what did not is refused with its reason. Through the real routes and the real sync."""
from __future__ import annotations

import uuid

import httpx
import pytest
import sqlalchemy as sa

from company_backup_support import token
from migration_support import real_client, real_engine  # noqa: F401 - fixtures
from test_first_sync_recovery import DIRECTIONS, _execute, _first_sync, _started, store  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("connector_modules_running")]

SYNC = "/connectors/woocommerce/sync"


async def _headers(real_engine, cid) -> dict:
    from celerp.db import get_session_ctx
    from celerp.models.accounting import UserCompany

    async with get_session_ctx() as session:
        uid = await session.scalar(sa.select(UserCompany.user_id).where(UserCompany.company_id == cid))
    return {"Authorization": f"Bearer {await token(real_engine, uid, cid, 'owner')}"}


async def _runs(cid, entity: str) -> int:
    from celerp.db import get_session_ctx
    from celerp.models.sync_run import SyncRun

    async with get_session_ctx() as session:
        return await session.scalar(sa.select(sa.func.count()).select_from(SyncRun).where(
            SyncRun.company_id == str(cid), SyncRun.entity == entity))


async def _orders_failed(name: str, store) -> uuid.UUID:
    cid = await _started(name, DIRECTIONS)
    store.orders.mock(return_value=httpx.Response(500, json={"message": "store down"}))
    await _execute(cid)
    first = await _first_sync(cid)
    assert (first.state, first.progress["products"]["state"]) == ("failed", "completed"), first.progress
    return cid


async def test_sync_now_brings_in_the_kind_that_completed_and_refuses_the_one_that_failed(
        real_engine, real_client, store):
    cid = await _orders_failed("SyncNow", store)
    h = await _headers(real_engine, cid)
    products, orders = await _runs(cid, "products"), await _runs(cid, "orders")
    r = await real_client.post(SYNC, headers=h, json={"entity": "products"})
    assert r.status_code == 200 and r.json()["ok"], r.text
    r = await real_client.post(SYNC, headers=h, json={"entity": "orders"})
    assert r.status_code == 409 and "hasn't finished" in r.text, r.text
    assert (await _runs(cid, "products"), await _runs(cid, "orders")) == (products + 1, orders)


async def test_syncing_everything_now_runs_what_may_go_on(real_engine, real_client, store, monkeypatch):
    from celerp.services import background

    started = []
    monkeypatch.setattr(background, "spawn_background", started.append)
    cid = await _orders_failed("SyncPlan", store)
    products, orders = await _runs(cid, "products"), await _runs(cid, "orders")
    r = await real_client.post(f"{SYNC}-plan", headers=await _headers(real_engine, cid))
    assert r.status_code == 200, r.text
    for work in started:
        await work
    assert (await _runs(cid, "products"), await _runs(cid, "orders")) == (products + 1, orders)


async def test_sync_now_waits_for_a_first_sync_that_brought_nothing_in(real_engine, real_client, store):
    store.products.mock(return_value=httpx.Response(500, json={"message": "store down"}))
    store.orders.mock(return_value=httpx.Response(500, json={"message": "store down"}))
    cid = await _started("Nothing", DIRECTIONS)
    await _execute(cid)
    r = await real_client.post(f"{SYNC}-plan", headers=await _headers(real_engine, cid))
    assert r.status_code == 409 and "hasn't finished" in r.text, r.text
