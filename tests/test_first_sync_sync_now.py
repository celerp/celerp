# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Sync Now after a first sync that failed in part: what came in completely syncs again,
and what did not is refused with its reason. Through the real routes and the real sync."""
from __future__ import annotations

import uuid

import httpx
import pytest
import sqlalchemy as sa

from celerp import connectors
from celerp.connectors.sync_runner import attention_entries
from company_backup_support import token
from migration_support import real_client, real_engine  # noqa: F401 - fixtures
from test_first_sync_recovery import DIRECTIONS, PRODUCTS, _execute, _first_sync, _started, store  # noqa: F401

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


OUTBOUND = {"products": "outbound", "stock": "off", "orders": "off", "customers": "off"}
UNREADABLE = {"sku": 5}


async def _outbound_first_sync(name: str, store) -> tuple[uuid.UUID, dict]:
    """A completed first sync of a connection whose products only go out: products 1 and 2 could
    not be read and wait on the list, 3 was read and matches nothing. The store then answers
    ``rows`` as they are now, and a single product by its id."""
    rows = {p["id"]: dict(p) for p in PRODUCTS}
    asked = []

    def answer(request):
        query = dict(request.url.params)
        asked.append(query)
        wanted = query["include"].split(",") if "include" in query else [str(key) for key in rows]
        return httpx.Response(200, json=[rows[int(key)] for key in wanted if int(key) in rows],
                              headers={"X-WP-TotalPages": "1"})

    good = {key: rows[key]["sku"] for key in (1, 2)}
    for key in good:
        rows[key].update(UNREADABLE)
    store.products.mock(side_effect=answer)
    cid = await _started(name, OUTBOUND)
    await _execute(cid)
    assert (await _first_sync(cid)).state == "completed"
    assert [e["id"] for e in await attention_entries(str(cid), "woocommerce", "products")] == ["1", "2"]
    asked.clear()
    return cid, {"rows": rows, "good": good, "asked": asked}


async def _item(cid, entity_id: str) -> dict:
    from celerp.db import get_session_ctx
    from celerp.models.projections import Projection

    async with get_session_ctx() as session:
        return dict((await session.get(Projection, {"company_id": cid, "entity_id": entity_id})).state)


async def _items(cid) -> set:
    from celerp.db import get_session_ctx
    from celerp.models.projections import Projection

    async with get_session_ctx() as session:
        return set(await session.scalars(sa.select(Projection.entity_id).where(
            Projection.company_id == cid, Projection.entity_type == "item")))


async def test_a_corrected_product_is_linked_when_products_only_go_out(real_engine, real_client, store, monkeypatch):
    from celerp.connectors.sync_runner import _last_success_watermark
    from celerp.services import background

    started = []
    monkeypatch.setattr(background, "spawn_background", started.append)
    cid, shop = await _outbound_first_sync("Outbound", store)
    since = await _last_success_watermark(str(cid), "woocommerce", "products")
    before = await _items(cid)
    # The person corrects both in the store; only the first has an item in Celerp.
    for key, sku in shop["good"].items():
        shop["rows"][key]["sku"] = sku
    r = await real_client.post(f"{SYNC}-plan", headers=await _headers(real_engine, cid))
    assert r.status_code == 200, r.text
    for work in started:
        await work
    item = await _item(cid, "item:match")
    assert item["external_links"]["woocommerce"]["product_id"] == "1"
    assert (item["name"], item["sale_price"]) == ("Celerp name", 10.0)
    assert await _items(cid) == before, "a product Celerp does not have is not created"
    assert await attention_entries(str(cid), "woocommerce", "products") == []
    listings = [q for q in shop["asked"] if "include" not in q and "sku" not in q and "page" in q]
    assert listings == [], "only the listed products are read"
    assert not store.image.called
    # Turned to come in later, products are still read from where the last whole read was.
    assert await _last_success_watermark(str(cid), "woocommerce", "products") == since


async def test_a_listed_product_linked_meanwhile_keeps_its_values_and_leaves_the_list(real_engine, store):
    from celerp.connectors.sync_runner import run_connector_sync
    from celerp_inventory.services import upsert_external_product

    cid, shop = await _outbound_first_sync("Meanwhile", store)
    await upsert_external_product(str(cid), platform="woocommerce", product_id="1", variation_id=None,
                                  sku="MATCH-1", name="Store name", sale_price=99.0)
    shop["rows"][1].update(sku="MATCH-1", name="Renamed in the store", regular_price="55.00")
    await run_connector_sync(connectors.get("woocommerce"), cid, purpose="manual_sync")
    item = await _item(cid, "item:match")
    assert (item["name"], item["sale_price"]) == ("Celerp name", 10.0)
    assert [e["id"] for e in await attention_entries(str(cid), "woocommerce", "products")] == ["2"]


async def test_a_listed_product_without_a_sku_stays_listed_until_it_has_one(real_engine, store):
    from celerp.connectors.sync_runner import run_connector_sync

    cid, shop = await _outbound_first_sync("NoSku", store)
    del shop["rows"][2]
    for sku, listed in (("", ["no_sku"]), ("MATCH-1", [])):
        shop["rows"][1]["sku"] = sku
        await run_connector_sync(connectors.get("woocommerce"), cid, purpose="manual_sync")
        entries = await attention_entries(str(cid), "woocommerce", "products")
        assert [e["kind"] for e in entries] == listed
    assert (await _item(cid, "item:match"))["external_links"]["woocommerce"]["product_id"] == "1"


@pytest.mark.parametrize("match,said", [("take", True), ("keep", False)])
async def test_a_refused_product_says_its_celerp_values_are_kept_when_a_later_sync_brings_it_in(
        real_engine, store, match, said):
    from fasthtml.common import to_xml

    from celerp.connectors.sync_runner import run_connector_sync
    from celerp.db import get_session_ctx
    from celerp.events.engine import emit_event
    from ui.i18n import t
    from ui.routes.settings_connectors import _attention_item

    async def shown() -> tuple[bool, str]:
        entry, = await attention_entries(str(cid), "woocommerce", "products")
        html = to_xml(_attention_item("woocommerce", entry, "en"))
        return t("connectors.attention_celerp_values_kept", "en", service="WooCommerce") in html, html

    async def second_item(sku: str) -> None:
        async with get_session_ctx() as session:
            await emit_event(
                session, company_id=cid, entity_id="item:second", entity_type="item",
                event_type="item.created" if sku == "MATCH-1" else "item.updated",
                data={"sku": sku, "name": "Second", "quantity": 0, "sell_by": "piece"} if sku == "MATCH-1" else {
                    "fields_changed": {"sku": {"old": "MATCH-1", "new": sku}}},
                actor_id=None, location_id=None, source="api", idempotency_key=f"second:{sku}", metadata_={})
            await session.commit()

    store.products.mock(side_effect=lambda request: httpx.Response(
        200, json=[p for p in PRODUCTS if str(p["id"]) in request.url.params.get("include", "1,2,3").split(",")],
        headers={"X-WP-TotalPages": "1"}))
    cid = await _started("Refused", DIRECTIONS, match=match)
    await second_item("MATCH-1")  # since the preview, two items have the SKU
    await _execute(cid)
    assert (await _first_sync(cid)).state == "completed"
    assert (await shown())[0] is said, await shown()
    # Still refused by the next sync, it still says so; corrected, it comes in with Celerp's values.
    await run_connector_sync(connectors.get("woocommerce"), cid, purpose="manual_sync")
    assert (await shown())[0] is said, await shown()
    await second_item("SECOND-1")
    await run_connector_sync(connectors.get("woocommerce"), cid, purpose="manual_sync")
    item = await _item(cid, "item:match")
    assert item["external_links"]["woocommerce"]["product_id"] == "1"
    assert (item["name"], item["sale_price"]) == ("Celerp name", 10.0)
    assert await attention_entries(str(cid), "woocommerce", "products") == []
