# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A connector plan sync that stops part-way leaves each entity's sync history in that
entity's own words.

An entity that synced in the run keeps its successful run, so the dependency gate of a
later resource-limited rerun still counts it. The entity that broke and every entity the
run did not reach record a failed run with the real reason and a next step that fits it:
a lease lost while the computer slept is not the store failing to answer, and is not
fixed by disconnecting the store. No run is left showing as running once the sync has
ended, whoever started it."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from celerp.connectors.base import ConnectorContext, SyncDirection, SyncResult
from company_backup_support import company, owner, token
from connector_test_support import connected
from migration_support import real_client, real_engine  # noqa: F401
from ui.i18n import t

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def shop(real_engine, connector_modules_running, signed_in_to_cloud, monkeypatch):
    """A company syncing products then orders in from WooCommerce."""
    user = await owner(real_engine)
    cid = str(await company(real_engine, user, "History Trading", "history-marker"))
    tok = await token(real_engine, user, cid)
    await connected(cid, "woocommerce", {"products": "inbound", "orders": "inbound"})
    monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", AsyncMock(
        side_effect=lambda company_id, *_a, **_k: ConnectorContext(
            company_id=str(company_id), access_token="ck_x:cs_x")))
    return cid, tok


def _orders_stop_on(monkeypatch, stop):
    """Products sync three records; the orders sync then stops on ``stop``."""
    from celerp.connectors import execution
    from celerp.connectors.woocommerce import WooCommerceConnector

    async def products(self, ctx, **_kw):
        return SyncResult(entity="products", direction=SyncDirection.INBOUND, created=3)

    async def orders(self, ctx, **_kw):
        if isinstance(stop, execution.LeaseLost):
            # The lease is gone: the fence refuses every further write of this execution.
            execution.current().lost = True
        raise stop

    monkeypatch.setattr(WooCommerceConnector, "sync_products", products)
    monkeypatch.setattr(WooCommerceConnector, "sync_orders", orders)


async def _history(cid) -> list[tuple[str, str, list[str]]]:
    import sqlalchemy as sa

    from celerp.db import get_session_ctx
    from celerp.models.sync_run import SyncRun

    async with get_session_ctx() as session:
        rows = (await session.execute(sa.select(SyncRun.entity, SyncRun.status, SyncRun.errors_json)
                                      .where(SyncRun.company_id == cid, SyncRun.entity != "__reset__")
                                      .order_by(SyncRun.started_at, SyncRun.id))).all()
    return [(entity, status, json.loads(errors or "[]")) for entity, status, errors in rows]


async def _assert_each_entity_says_its_own_outcome(cid, reason):
    from celerp.connectors.sync_runner import _completed_since_reset

    rows = await _history(cid)
    assert all(status != "running" for _, status, _ in rows), rows
    latest = {entity: (status, errors) for entity, status, errors in rows}
    assert latest["products"] == ("success", []), rows
    assert latest["orders"] == ("failed", [reason]), rows
    assert [entity for entity, _, _ in rows].count("orders") == 1, rows
    assert await _completed_since_reset(cid, "woocommerce", {"products", "orders"}) == {
        "products": True, "orders": False}


async def test_sync_now_that_loses_its_lease_keeps_what_synced(shop, real_client, monkeypatch):
    from celerp.connectors import execution
    from celerp.services import background

    cid, tok = shop
    _orders_stop_on(monkeypatch, execution.LeaseLost("taken over"))
    before = set(background._BG_TASKS)
    r = await real_client.post("/connectors/woocommerce/sync-plan", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200 and r.json() == {"ok": True}, r.text
    [task] = background._BG_TASKS - before
    await asyncio.wait_for(task, 30)
    reason = t("connectors.sync_lease_lost", service="WooCommerce")
    assert "disconnect" not in reason.lower()
    await _assert_each_entity_says_its_own_outcome(cid, reason)


@pytest.mark.parametrize("purpose", ["schedule", "manual_sync"])
async def test_any_plan_sync_that_loses_its_lease_keeps_what_synced(shop, monkeypatch, purpose):
    from celerp import connectors
    from celerp.connectors import execution
    from celerp.connectors.sync_runner import run_connector_sync

    cid, _ = shop
    _orders_stop_on(monkeypatch, execution.LeaseLost("taken over"))
    with pytest.raises(execution.LeaseLost):
        await run_connector_sync(connectors.get("woocommerce"), cid, purpose=purpose)
    await _assert_each_entity_says_its_own_outcome(cid, t("connectors.sync_lease_lost", service="WooCommerce"))


async def test_a_plan_sync_cancelled_part_way_leaves_nothing_running(shop, monkeypatch):
    from celerp import connectors
    from celerp.connectors.sync_runner import run_connector_sync

    cid, _ = shop
    _orders_stop_on(monkeypatch, asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await run_connector_sync(connectors.get("woocommerce"), cid, purpose="schedule")
    await _assert_each_entity_says_its_own_outcome(cid, t("connectors.sync_interrupted", service="WooCommerce"))


async def test_a_plan_sync_stopped_before_orders_records_orders_as_not_run(shop, monkeypatch):
    """An entity the run never reached records the stop, in the same words."""
    from celerp import connectors
    from celerp.connectors import execution, sync_runner
    from celerp.connectors.woocommerce import WooCommerceConnector

    cid, _ = shop

    async def products(self, ctx, **_kw):
        return SyncResult(entity="products", direction=SyncDirection.INBOUND, created=3)

    monkeypatch.setattr(WooCommerceConnector, "sync_products", products)
    real_phase = sync_runner.run_sync

    async def run_sync(connector, company_id, entity, **kw):
        result = await real_phase(connector, company_id, entity, **kw)
        if entity == "products":
            execution.current().lost = True
            raise execution.LeaseLost("taken over")
        return result

    monkeypatch.setattr(sync_runner, "run_sync", run_sync)
    with pytest.raises(execution.LeaseLost):
        await sync_runner.run_connector_sync(connectors.get("woocommerce"), cid, purpose="schedule")
    await _assert_each_entity_says_its_own_outcome(cid, t("connectors.sync_lease_lost", service="WooCommerce"))


async def test_one_entity_sync_now_that_loses_its_lease_says_why(shop, real_client, monkeypatch):
    from celerp.connectors import execution

    cid, tok = shop
    _orders_stop_on(monkeypatch, execution.LeaseLost("taken over"))
    r = await real_client.post("/connectors/woocommerce/sync", headers={"Authorization": f"Bearer {tok}"},
                              json={"entity": "orders"})
    reason = t("connectors.sync_lease_lost", service="WooCommerce")
    assert r.status_code == 409 and r.json()["detail"]["message"] == reason, r.text
    rows = await _history(cid)
    assert rows == [("orders", "failed", [reason])], rows
