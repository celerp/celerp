# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A first sync started from its preview page runs through the app's own requests: the
settings page asks the API to start it, the API saves the choices with an import batch for
the items it may create, and the first sync runs in the background under its execution
lease, renewing it while it works and releasing it when done. An import batch the first
sync left empty is removed, so Import History never lists a batch with nothing to undo.

These run on the real database (each request commits), as the background execution takes
its own connection and waits for the connector-owner key the starting request holds."""
from __future__ import annotations

import asyncio
import re
import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
import sqlalchemy as sa

from company_backup_support import company, owner, token
from connector_test_support import connected
from migration_support import maker, real_client, real_engine  # noqa: F401
from test_helpers import ui_signed_in

pytestmark = pytest.mark.asyncio

PLATFORM = "woocommerce"


async def _settled(tasks: set) -> None:
    while pending := {t for t in tasks if not t.done()}:
        await asyncio.wait(pending)


@pytest_asyncio.fixture
async def store_owner(real_engine, real_client, connector_modules_running):
    """The owner of a company with a store connection, signed in to the settings pages,
    which talk to the real API in process."""
    user = await owner(real_engine)
    cid = await company(real_engine, user, "Store Trading", "store-marker")
    tok = await token(real_engine, user, cid)
    async with ui_signed_in(tok) as ui:
        yield SimpleNamespace(cid=str(cid), tok=tok, ui=ui, api=real_client)


@pytest.fixture
def store_answers(signed_in_to_cloud, monkeypatch):
    """The relay hands out a store token and the store's webhooks need nothing."""
    from celerp.connectors.base import ConnectorContext

    monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", AsyncMock(
        side_effect=lambda cid, *_a, **_k: ConnectorContext(company_id=str(cid), access_token="t")))
    monkeypatch.setattr("celerp.connectors.webhook_reconcile.reconcile_webhooks", AsyncMock())


async def test_starting_the_first_sync_from_its_preview_runs_it_under_a_renewed_lease(
        store_owner, store_answers, real_engine, monkeypatch):
    from celerp.connectors import execution, sync_runner
    from celerp.connectors.base import SyncEntity, SyncResult
    from celerp.models.connector_first_sync import ConnectorFirstSync
    from celerp.models.import_batch import ImportBatch
    from celerp.services import background

    await connected(store_owner.cid, PLATFORM, {"products": "inbound"}, first_sync="pending")

    # The store answers slowly: the lease is renewed at least once while the sync runs.
    renewed = asyncio.Event()
    renew = execution._renew_once

    async def _renewing(ex):
        ok = await renew(ex)
        renewed.set()
        return ok

    async def _store(*_a, **_k):
        await renewed.wait()
        return SyncResult(entity=SyncEntity.PRODUCTS)  # nothing in the store to bring in

    monkeypatch.setattr(execution, "RENEW_EVERY", 0.01)
    monkeypatch.setattr(execution, "_renew_once", _renewing)
    monkeypatch.setattr(sync_runner, "run_sync", _store)

    from celerp.connectors import first_sync

    monkeypatch.setattr(first_sync, "_preview_products", AsyncMock())  # the store has no products
    page = await store_owner.ui.get(f"/settings/connectors/{PLATFORM}/first-sync")
    version = re.search(r'name="preview_version" value="([0-9a-f]{64})"', page.text).group(1)
    before = set(background._BG_TASKS)
    r = await store_owner.ui.post(f"/settings/connectors/{PLATFORM}/first-sync",
                                  data={"match": "keep", "preview_version": version}, headers={"HX-Request": "true"})
    assert r.status_code == 204, r.text
    assert r.headers["HX-Redirect"] == f"/settings/connectors/{PLATFORM}"
    await asyncio.wait_for(_settled(set(background._BG_TASKS) - before), 30)

    assert renewed.is_set()
    async with maker(real_engine)() as s:
        record = await s.get(ConnectorFirstSync, (store_owner.cid, PLATFORM))
        assert record.state == "completed", record.error
        assert record.batch_id is None
        assert (await s.scalars(sa.select(ImportBatch).where(
            ImportBatch.company_id == uuid.UUID(store_owner.cid)))).all() == []
        assert await execution.live_executions(s, store_owner.cid, PLATFORM) == []


async def test_an_order_placed_earlier_today_is_previewed_and_imported_when_no_date_is_chosen(
        store_owner, store_answers, real_engine, monkeypatch):
    """Start with no order date runs from the date the preview showed (the start of today),
    so an order placed earlier today is both in the preview and imported."""
    from datetime import datetime, time, timedelta, timezone

    from celerp import connectors
    from celerp.connectors.base import RemoteOrder, SyncEntity, SyncResult
    from celerp.models.connector_first_sync import ConnectorFirstSync
    from celerp.services import background
    from celerp.services.business_time import company_timezone, company_today

    directions = {"orders": "inbound"}
    await connected(store_owner.cid, PLATFORM, directions, first_sync="pending")
    async with maker(real_engine)() as s:
        today = datetime.combine(await company_today(s, store_owner.cid), time(),
                                 tzinfo=await company_timezone(s, store_owner.cid))
    placed = max(today, datetime.now(timezone.utc) - timedelta(minutes=1))
    order = RemoteOrder(id="7", number="1007", status="processing", created=placed, total=20.0,
                        currency="THB", posts=False)
    imported: list[str] = []

    async def _preview_orders(self, ctx, orders_from):
        return [order] if order.created >= orders_from else []

    async def _sync_orders(self, ctx, since=None, orders_from=None, **_k):
        imported.extend([order.id] if orders_from is None or order.created >= orders_from else [])
        return SyncResult(entity=SyncEntity.ORDERS)

    store = type(connectors.get(PLATFORM))
    monkeypatch.setattr(store, "preview_orders", _preview_orders)
    monkeypatch.setattr(store, "sync_orders", _sync_orders)
    headers = {"Authorization": f"Bearer {store_owner.tok}"}
    seen = (await store_owner.api.get(f"/connectors/{PLATFORM}/first-sync/preview", headers=headers)).json()
    assert [o["id"] for o in seen["orders"]] == ["7"]

    before = set(background._BG_TASKS)
    r = await store_owner.api.post(f"/connectors/{PLATFORM}/first-sync", headers=headers, json={
        "directions": directions, "match": "keep", "preview_version": seen["version"]})
    assert r.status_code == 200, r.text
    await asyncio.wait_for(_settled(set(background._BG_TASKS) - before), 30)
    async with maker(real_engine)() as s:
        record = await s.get(ConnectorFirstSync, (store_owner.cid, PLATFORM))
    assert record.state == "completed", record.error
    assert imported == ["7"]


async def test_the_first_sync_preview_its_summary_and_the_status_poll_read_through_their_requests(
        store_owner, store_answers, monkeypatch):
    """The read pages of a pending first sync, each through its own request: the preview page
    asks the API for the preview, the summary is read from the API, and the settings page polls
    the connection's status. The write observer holds each of them to writing nothing."""
    from celerp.connectors import first_sync

    await connected(store_owner.cid, PLATFORM, {"products": "inbound"}, first_sync="pending")
    monkeypatch.setattr(first_sync, "_preview_products", AsyncMock())  # the store has no products

    r = await store_owner.ui.get(f"/settings/connectors/{PLATFORM}/first-sync")
    assert r.status_code == 200, r.text
    assert f'hx-post="/settings/connectors/{PLATFORM}/first-sync"' in r.text

    r = await store_owner.api.get(f"/connectors/{PLATFORM}/first-sync/summary",
                                  headers={"Authorization": f"Bearer {store_owner.tok}"})
    assert r.status_code == 200, r.text
    assert r.json()["batch"] is None

    r = await store_owner.ui.get(f"/settings/connectors/{PLATFORM}/status")
    assert r.status_code == 200, r.text


async def test_a_stopped_first_sync_shows_why_and_its_retry_runs_it_to_the_end(
        store_owner, store_answers, real_engine, monkeypatch):
    """A first sync the store stopped shows the reason and Retry on the connection's summary;
    Retry starts it again through the API and it runs in the background to completion. A
    second Retry is refused with the reason on the card, as there is nothing left to retry."""
    from datetime import datetime, timezone

    from celerp.connectors import sync_runner
    from celerp.connectors.base import SyncEntity, SyncResult
    from celerp.models.connector_first_sync import ConnectorFirstSync
    from celerp.services import background

    await connected(store_owner.cid, PLATFORM, {"products": "inbound"}, first_sync="failed")
    async with maker(real_engine)() as s:
        record = await s.get(ConnectorFirstSync, (store_owner.cid, PLATFORM))
        record.directions, record.match = {"products": "inbound"}, "keep"
        record.started_at = record.watermark = datetime.now(timezone.utc)
        record.error = {"key": "connectors.err_read_only_key"}
        await s.commit()
    monkeypatch.setattr(sync_runner, "run_sync", AsyncMock(return_value=SyncResult(entity=SyncEntity.PRODUCTS)))

    r = await store_owner.api.get(f"/connectors/{PLATFORM}/first-sync/summary",
                                  headers={"Authorization": f"Bearer {store_owner.tok}"})
    assert (r.json()["state"], r.json()["error"], r.json()["next_attempt_at"]) == (
        "failed", {"key": "connectors.err_read_only_key"}, None)
    from ui.routes.settings_connectors_first_sync import first_sync_summary_card
    from fasthtml.common import to_xml
    card = to_xml(first_sync_summary_card(PLATFORM, r.json(), "en"))
    assert "This API key is read-only" in card
    assert f'hx-post="/settings/connectors/{PLATFORM}/first-sync/retry"' in card

    before = set(background._BG_TASKS)
    r = await store_owner.ui.post(f"/settings/connectors/{PLATFORM}/first-sync/retry",
                                  headers={"HX-Request": "true"})
    assert r.status_code == 200, r.text
    await asyncio.wait_for(_settled(set(background._BG_TASKS) - before), 30)
    async with maker(real_engine)() as s:
        record = await s.get(ConnectorFirstSync, (store_owner.cid, PLATFORM))
        assert (record.state, record.error) == ("completed", None)

    r = await store_owner.ui.post(f"/settings/connectors/{PLATFORM}/first-sync/retry",
                                  headers={"HX-Request": "true"})
    assert "This first sync has not stopped, so there is nothing to retry." in r.text
    assert "first-sync/retry" not in r.text


async def test_the_order_date_is_the_company_business_day_for_the_default_and_a_chosen_date(
        store_owner, store_answers, real_engine, monkeypatch):
    """The first sync's order date is a day in the company's business time zone. With no date
    chosen it is the company's today: at 18:00 on 31 May in Los Angeles (01:00 on 1 June in
    UTC), the preview names 31 May and shows an order placed at 09:00 that morning. Start saves
    the chosen day itself, never an instant to read it back from."""
    import datetime as dt_module
    from datetime import date, datetime, timezone

    from celerp import connectors
    from celerp.connectors.base import RemoteOrder
    from celerp.models.connector_config import ConnectorConfig
    from celerp.services import background, business_time

    now = datetime(2026, 6, 1, 1, 0, tzinfo=timezone.utc)
    placed = datetime(2026, 5, 31, 16, 0, tzinfo=timezone.utc)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)

    async with maker(real_engine)() as s:
        await s.execute(sa.text(
            "UPDATE companies SET settings = (COALESCE(settings::jsonb, '{}'::jsonb) "
            "|| '{\"timezone\": \"America/Los_Angeles\"}'::jsonb)::json WHERE id = :c"), {"c": store_owner.cid})
        await s.commit()
    directions = {"orders": "inbound"}
    await connected(store_owner.cid, PLATFORM, directions, first_sync="pending")
    order = RemoteOrder(id="7", number="1007", status="processing", created=placed, total=20.0,
                        currency="USD", posts=False)

    async def _preview_orders(self, ctx, orders_from):
        return [order] if order.created >= orders_from else []

    monkeypatch.setattr(type(connectors.get(PLATFORM)), "preview_orders", _preview_orders)
    headers = {"Authorization": f"Bearer {store_owner.tok}"}
    with monkeypatch.context() as clock:
        clock.setattr(dt_module, "datetime", _Frozen)
        clock.setattr(business_time, "datetime", _Frozen)
        seen = (await store_owner.api.get(f"/connectors/{PLATFORM}/first-sync/preview", headers=headers)).json()
    assert seen["orders_from"] == "2026-05-31"
    assert [o["id"] for o in seen["orders"]] == ["7"]

    chosen = (await store_owner.api.get(f"/connectors/{PLATFORM}/first-sync/preview",
                                        params={"orders_from": "2026-05-20"}, headers=headers)).json()
    assert chosen["orders_from"] == "2026-05-20"
    before = set(background._BG_TASKS)
    r = await store_owner.api.post(f"/connectors/{PLATFORM}/first-sync", headers=headers, json={
        "directions": directions, "match": "keep", "orders_from": "2026-05-20",
        "preview_version": chosen["version"]})
    assert r.status_code == 200, r.text
    await asyncio.wait_for(_settled(set(background._BG_TASKS) - before), 30)
    async with maker(real_engine)() as s:
        config = (await s.scalars(sa.select(ConnectorConfig).where(
            ConnectorConfig.company_id == store_owner.cid,
            ConnectorConfig.connector == PLATFORM))).one()
    assert config.orders_from == date(2026, 5, 20)


async def test_the_first_import_day_never_falls_on_or_before_the_opening_balance_date(
        store_owner, store_answers, real_engine, monkeypatch):
    """What happened up to the opening balance date (25 May) is in the opening balances, so
    any connector imports from the day after it: a picked 20 May is previewed, saved and
    imported as 26 May, with a line saying why; a picked 28 May stays as picked, with no
    line. With neither an import-from date nor an opening balance date, nothing bounds the
    import. (test_a_later_opening_date_never_moves_an_imported_connections_boundary: the
    imports after the first keep the day saved.)"""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from celerp import connectors
    from celerp.connectors.base import SyncEntity, SyncResult
    from celerp.connectors.first_sync import orders_start_day
    from celerp.models.connector_config import ConnectorConfig
    from celerp.services import background

    await _set_company_zone(real_engine, store_owner.cid, "UTC")
    async with maker(real_engine)() as s:
        assert await orders_start_day(s, store_owner.cid, None, not_before=None) is None
        await s.execute(sa.text(
            "UPDATE companies SET settings = (settings::jsonb "
            "|| '{\"opening_balance_date\": \"2026-05-25\"}'::jsonb)::json WHERE id = :c"), {"c": store_owner.cid})
        await s.commit()
    directions = {"orders": "inbound"}
    await connected(store_owner.cid, PLATFORM, directions, first_sync="pending")
    handed: dict[str, datetime] = {}

    async def _preview_orders(self, ctx, orders_from):
        handed["preview"] = orders_from
        return []

    async def _sync_orders(self, ctx, since=None, orders_from=None, **_kw):
        handed["import"] = orders_from
        return SyncResult(entity=SyncEntity.ORDERS)

    woo = type(connectors.get(PLATFORM))
    monkeypatch.setattr(woo, "preview_orders", _preview_orders)
    monkeypatch.setattr(woo, "sync_orders", _sync_orders)
    headers = {"Authorization": f"Bearer {store_owner.tok}"}
    url = f"/connectors/{PLATFORM}/first-sync/preview"
    later = (await store_owner.api.get(url, params={"orders_from": "2026-05-28"}, headers=headers)).json()
    assert later["orders_from"] == "2026-05-28" and later["start_notice"] == ""
    raised = (await store_owner.api.get(url, params={"orders_from": "2026-05-20"}, headers=headers)).json()
    assert raised["orders_from"] == "2026-05-26"
    assert raised["start_notice"] == ("Your opening balances already cover everything up to 2026-05-25, "
                                      "so the import starts on 2026-05-26.")
    assert handed["preview"] == datetime(2026, 5, 26, tzinfo=ZoneInfo("UTC"))
    page = await store_owner.ui.get(f"/settings/connectors/{PLATFORM}/first-sync", params={"orders_from": "2026-05-20"})
    assert raised["start_notice"] in page.text and 'value="2026-05-26"' in page.text

    before = set(background._BG_TASKS)
    r = await store_owner.api.post(f"/connectors/{PLATFORM}/first-sync", headers=headers, json={
        "directions": directions, "match": "keep", "orders_from": "2026-05-20",
        "preview_version": raised["version"]})
    assert r.status_code == 200, r.text
    await asyncio.wait_for(_settled(set(background._BG_TASKS) - before), 30)
    assert handed["import"] == datetime(2026, 5, 26, tzinfo=ZoneInfo("UTC"))
    async with maker(real_engine)() as s:
        config = (await s.scalars(sa.select(ConnectorConfig).where(
            ConnectorConfig.company_id == store_owner.cid, ConnectorConfig.connector == PLATFORM))).one()
        assert config.orders_from == date(2026, 5, 26)



async def test_no_import_starts_before_a_company_that_took_card_payments_on_the_account_was_retired(
        store_owner, store_answers, real_engine, monkeypatch):
    """The relay names when a deleted company that took card payments on the account was
    retired (import_not_before, 3 June 20:30 UTC: 4 June in Bangkok). The account held that
    company's money until then, so no import of this company reads from before it: a picked
    20 May is previewed, saved and imported as 5 June, the first whole day after it, with a
    line saying why, even with an earlier opening balance date (25 May). A connection that
    imported from 20 May before the retirement moves to 5 June too; with no retirement it
    keeps its day."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    from celerp import connectors
    from celerp.connectors.base import ConnectorContext, SyncEntity, SyncResult
    from celerp.connectors.first_sync import import_start
    from celerp.connectors.sync_runner import run_sync
    from celerp.models.connector_config import ConnectorConfig
    from celerp.services import background
    from ui.i18n import t

    retired = datetime(2026, 6, 3, 20, 30, tzinfo=timezone.utc)
    monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", AsyncMock(
        side_effect=lambda cid, *_a, **_k: ConnectorContext(company_id=str(cid), access_token="t",
                                                            not_before=retired)))
    bangkok = ZoneInfo("Asia/Bangkok")
    await _set_company_zone(real_engine, store_owner.cid, "Asia/Bangkok")
    async with maker(real_engine)() as s:
        await s.execute(sa.text(
            "UPDATE companies SET settings = (settings::jsonb "
            "|| '{\"opening_balance_date\": \"2026-05-25\"}'::jsonb)::json WHERE id = :c"), {"c": store_owner.cid})
        await s.commit()
    directions = {"orders": "inbound"}
    await connected(store_owner.cid, PLATFORM, directions, first_sync="pending")
    handed: dict[str, datetime] = {}

    async def _preview_orders(self, ctx, orders_from):
        handed["preview"] = orders_from
        return []

    async def _sync_orders(self, ctx, since=None, orders_from=None, **_kw):
        handed["import"] = orders_from
        return SyncResult(entity=SyncEntity.ORDERS)

    connector = connectors.get(PLATFORM)
    monkeypatch.setattr(type(connector), "preview_orders", _preview_orders)
    monkeypatch.setattr(type(connector), "sync_orders", _sync_orders)
    headers = {"Authorization": f"Bearer {store_owner.tok}"}
    url = f"/connectors/{PLATFORM}/first-sync/preview"
    raised = (await store_owner.api.get(url, params={"orders_from": "2026-05-20"}, headers=headers)).json()
    assert raised["orders_from"] == "2026-06-05"
    assert raised["start_notice"] == t("connectors.preview_orders_from_retired",
                                       service=connector.display_name, start="2026-06-05")
    assert handed["preview"] == datetime(2026, 6, 5, tzinfo=bangkok)
    later = (await store_owner.api.get(url, params={"orders_from": "2026-06-09"}, headers=headers)).json()
    assert later["orders_from"] == "2026-06-09" and later["start_notice"] == ""

    before = set(background._BG_TASKS)
    r = await store_owner.api.post(f"/connectors/{PLATFORM}/first-sync", headers=headers, json={
        "directions": directions, "match": "keep", "orders_from": "2026-05-20",
        "preview_version": raised["version"]})
    assert r.status_code == 200, r.text
    await asyncio.wait_for(_settled(set(background._BG_TASKS) - before), 30)
    assert handed["import"] == datetime(2026, 6, 5, tzinfo=bangkok)

    # A connection that already imported from 20 May, before the company was retired.
    async with maker(real_engine)() as s:
        config = (await s.scalars(sa.select(ConnectorConfig).where(
            ConnectorConfig.company_id == store_owner.cid, ConnectorConfig.connector == PLATFORM))).one()
        config.orders_from = date(2026, 5, 20)
        await s.commit()
        await s.refresh(config)
        assert config.first_sync_state != "pending"
        assert await import_start(s, store_owner.cid, config, not_before=None) == datetime(2026, 5, 20, tzinfo=bangkok)
        assert await import_start(s, store_owner.cid, config, not_before=retired) == datetime(2026, 6, 5, tzinfo=bangkok)
    await run_sync(connector, store_owner.cid, "orders", purpose="manual_sync")
    assert handed["import"] == datetime(2026, 6, 5, tzinfo=bangkok)


# How each connector's order-date filter reads in what it asks its platform: the fetch it
# goes through for both the preview and the import, and the filter taken from that call.
_ORDER_DATE_FILTERS = {
    "woocommerce": ("celerp.connectors.woocommerce.WooCommerceConnector._paginate",
                    lambda sql, args, kw: (kw["params"]["after"], kw["params"]["dates_are_gmt"])),
    "shopify": ("celerp.connectors.shopify.ShopifyConnector._paginate",
                lambda sql, args, kw: kw["params"]["created_at_min"]),
    "xero": ("celerp.connectors.xero.XeroConnector._paginate", lambda sql, args, kw: kw["where"]),
    "quickbooks": ("celerp.connectors.quickbooks._query",
                   lambda sql, args, kw: re.search(r"TxnDate >= '[^']*'", sql).group()),
    # Stripe's invoice list (its other lists, credit notes and payments, read no preview).
    "stripe": ("celerp.connectors.stripe.StripeConnector._list",
               lambda sql, args, kw: args[2] if args[1] == "invoices" else None),
}


async def _set_company_zone(engine, cid, zone: str) -> None:
    async with maker(engine)() as s:
        await s.execute(sa.text(
            "UPDATE companies SET settings = (COALESCE(settings::jsonb, '{}'::jsonb) "
            "|| jsonb_build_object('timezone', CAST(:z AS text)))::json WHERE id = :c"), {"c": cid, "z": zone})
        await s.commit()


@pytest.mark.parametrize("zone,later", [
    ("Asia/Bangkok", None), ("America/Los_Angeles", None), ("UTC", None),
    ("UTC", "America/New_York"), ("Asia/Bangkok", "Asia/Kolkata"),
])
async def test_every_connector_filters_the_import_from_the_day_its_preview_showed(
        store_owner, store_answers, real_engine, monkeypatch, zone, later):
    """The person picks 1 June in the company's time zone (UTC+7, UTC-7 or UTC). Each connector
    that previews orders asks its platform for the same orders, with the same filter, in the
    preview and in the import that follows Start. When the company's time zone changes after
    Start, every later import still starts on 1 June, now at midnight in the new zone."""
    import inspect
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from celerp import connectors
    from celerp.connectors.base import ConnectorBase, ConnectorContext, SyncEntity, SyncResult
    from celerp.connectors.sync_runner import run_connector_sync
    from celerp.services import background

    await _set_company_zone(real_engine, store_owner.cid, zone)
    directions = {"orders": "inbound"}
    await connected(store_owner.cid, PLATFORM, directions, first_sync="pending")
    handed: dict[str, datetime] = {}

    async def _preview_orders(self, ctx, orders_from):
        handed["preview"] = orders_from
        return []

    async def _sync_orders(self, ctx, since=None, orders_from=None, **_kw):
        handed["import"] = orders_from
        return SyncResult(entity=SyncEntity.ORDERS)

    woo = type(connectors.get(PLATFORM))
    with monkeypatch.context() as m:
        m.setattr(woo, "preview_orders", _preview_orders)
        m.setattr(woo, "sync_orders", _sync_orders)
        headers = {"Authorization": f"Bearer {store_owner.tok}"}
        chosen = (await store_owner.api.get(f"/connectors/{PLATFORM}/first-sync/preview",
                                            params={"orders_from": "2026-06-01"}, headers=headers)).json()
        before = set(background._BG_TASKS)
        r = await store_owner.api.post(f"/connectors/{PLATFORM}/first-sync", headers=headers, json={
            "directions": directions, "match": "keep", "orders_from": "2026-06-01",
            "preview_version": chosen["version"]})
        assert r.status_code == 200, r.text
        await asyncio.wait_for(_settled(set(background._BG_TASKS) - before), 30)
        assert set(handed) == {"preview", "import"}, handed
        assert handed["preview"] == datetime(2026, 6, 1, tzinfo=ZoneInfo(zone))
        if later:
            await _set_company_zone(real_engine, store_owner.cid, later)
            del handed["import"]
            await run_connector_sync(connectors.get(PLATFORM), store_owner.cid, purpose="manual_sync")
    picked = datetime(2026, 6, 1, tzinfo=ZoneInfo(later or zone))

    previewing = {c.name for c in connectors.all_connectors()
                  if type(c).preview_orders is not ConnectorBase.preview_orders
                  and "orders_from" in inspect.signature(c.sync_orders).parameters}
    assert previewing == set(_ORDER_DATE_FILTERS)
    ctx = ConnectorContext(company_id=store_owner.cid, access_token="t", store_handle="https://store.example.com")
    for name, (fetch, read) in _ORDER_DATE_FILTERS.items():
        connector, sent = connectors.get(name), []

        async def _fetch(*args, **kw):
            got = read(next((a for a in args if isinstance(a, str) and "SELECT" in a), ""), args, kw)
            if got is not None:
                sent.append(got)
            return []

        with monkeypatch.context() as m:
            m.setattr(fetch, _fetch)
            await connector.preview_orders(ctx, picked)
            await connector.sync_orders(ctx, since=None, orders_from=handed["import"])
        assert len(sent) == 2 and sent[0] == sent[1], (name, zone, later, sent)


async def test_a_xero_preview_whose_records_never_settle_names_why(store_owner, store_answers, monkeypatch):
    """A Xero first-sync preview whose invoices are saved through every read answers with the
    named reason and the store's name, as a failed store read does, never a server error."""
    from celerp.connectors.xero import XeroConnector
    from ui.i18n import t

    await connected(store_owner.cid, "xero", {"invoices": "inbound"}, first_sync="pending")
    versions = iter(range(10 ** 6))

    async def busy(self, client, path, key, since, where, paginated=True):  # A saved before every request
        return [{"InvoiceID": "A", "UpdatedDateUTC": f"v{next(versions)}"}]

    monkeypatch.setattr(XeroConnector, "_pages", busy)
    r = await store_owner.api.get("/connectors/xero/first-sync/preview",
                                  headers={"Authorization": f"Bearer {store_owner.tok}"})
    assert r.status_code == 502, (r.status_code, r.text[:300])
    assert t("connectors.err_preview", service="Xero", detail=t("connectors.xero_read_unsettled")) in r.text


# Every connector whose sync reads a lower order-date boundary (``orders_from``), from the
# live registry, with the entities whose sync reads it.
def _date_importers() -> dict[str, list[str]]:
    import inspect

    from celerp import connectors
    from celerp.connectors.sync_runner import _SYNC_METHODS, implements

    return {c.name: entities for c in connectors.all_connectors() if (entities := [
        e for e, method in _SYNC_METHODS.items()
        if implements(c, e) and "orders_from" in inspect.signature(getattr(c, method)).parameters])}


async def test_the_date_importers_are_the_connectors_that_filter_orders_by_date():
    assert set(_date_importers()) == set(_ORDER_DATE_FILTERS)


@pytest.mark.parametrize("name", sorted(_ORDER_DATE_FILTERS))
@pytest.mark.parametrize("change", ["settings", "upgrade"])
@pytest.mark.parametrize("imported_from", [date(2026, 5, 1), None])
async def test_a_later_opening_date_never_moves_an_imported_connections_boundary(
        store_owner, store_answers, real_engine, monkeypatch, name, change, imported_from):
    """A connection already imported from 1 May (or, connected before import-from dates
    existed, with no lower bound). The opening balance date is then set to 25 May, in
    Settings or held by an install that upgrades. Every later import still reads from where
    the connection started, so an order it already took (placed 20 May) keeps getting its
    payment, refund or cancellation. A connection whose first import has not started still
    starts on the day after the opening balance date."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from celerp import connectors
    from celerp.connectors.base import SyncResult
    from celerp.connectors.first_sync import import_start
    from celerp.connectors.sync_runner import _SYNC_METHODS, run_sync
    from celerp.models.connector_config import ConnectorConfig

    await _set_company_zone(real_engine, store_owner.cid, "UTC")
    entities = _date_importers()[name]
    connector = connectors.get(name)
    handed: dict[str, datetime | None] = {}
    for entity in entities:
        async def _sync(self, ctx, since=None, orders_from=None, _entity=entity, **_kw):
            handed[_entity] = orders_from
            return SyncResult(entity=_entity)
        monkeypatch.setattr(type(connector), _SYNC_METHODS[entity], _sync)
    await connected(store_owner.cid, name, dict(connector.default_directions), orders_from=imported_from)
    if change == "settings":
        r = await store_owner.api.patch("/companies/me/books", json={"opening_balance_date": "2026-05-25"},
                                        headers={"Authorization": f"Bearer {store_owner.tok}"})
        assert r.status_code == 200, r.text
    else:
        async with maker(real_engine)() as s:
            await s.execute(sa.text(
                "UPDATE companies SET settings = (settings::jsonb "
                "|| '{\"opening_balance_date\": \"2026-05-25\"}'::jsonb)::json WHERE id = :c"), {"c": store_owner.cid})
            await s.commit()
    for entity in entities:
        await run_sync(connector, store_owner.cid, entity, purpose="manual_sync")
    kept = imported_from and datetime.combine(imported_from, datetime.min.time(), tzinfo=ZoneInfo("UTC"))
    assert handed == {e: kept for e in entities}, (name, change, handed)

    async with maker(real_engine)() as s:
        config = (await s.scalars(sa.select(ConnectorConfig).where(
            ConnectorConfig.company_id == store_owner.cid, ConnectorConfig.connector == name))).one()
        await s.execute(sa.text("UPDATE connector_first_syncs SET state = 'pending' "
                                "WHERE company_id = :c AND connector = :n"), {"c": store_owner.cid, "n": name})
        await s.commit()
        await s.refresh(config.first_sync)
        assert await import_start(s, store_owner.cid, config, not_before=None) == datetime(2026, 5, 26, tzinfo=ZoneInfo("UTC"))
