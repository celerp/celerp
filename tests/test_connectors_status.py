# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Tests for the connector live-status helpers: in-progress detection, aggregate status,
the self-re-triggering polling fragment (load delay present only while running / forced),
the per-entity status table, and the latest-run-per-entity DB read."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fasthtml.common import to_xml

from celerp.models.company import Company
from connector_test_support import stand_in_connector, ungated_connector_takes

from test_helpers import as_another_client, remove_company
from ui.routes.settings_connectors import (
    _any_in_progress,
    _connector_status_view,
    _entity_runs,
    _entity_status_table,
    _overall_status,
)


def _r(**kw):
    base = dict(finished_at=datetime.now(timezone.utc), status="success",
                created_count=1, updated_count=0, entity="products", errors=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_any_in_progress():
    assert _any_in_progress({"products": _r(finished_at=None)})
    assert not _any_in_progress({"products": _r()})
    assert not _any_in_progress({})


def test_overall_status_precedence():
    assert _overall_status({"a": _r(status="success"), "b": _r(status="failed")}) == "failed"
    assert _overall_status({"a": _r(status="success"), "b": _r(status="partial")}) == "partial"
    assert _overall_status({"a": _r(status="success")}) == "success"


def test_status_view_polls_only_while_in_progress():
    running = to_xml(_connector_status_view("shopify", {"products": _r(finished_at=None, status="running")}))
    assert "load delay:2s" in running
    assert "/settings/connectors/shopify/status?polling=1" in running
    # terminal -> no trigger, polling stops
    done = to_xml(_connector_status_view("shopify", {"products": _r()}))
    assert "load delay" not in done
    # force_poll re-enables one poll right after kicking off a sync
    forced = to_xml(_connector_status_view("shopify", {"products": _r()}, force_poll=True))
    assert "load delay:2s" in forced


def test_entity_status_table_rows_and_empty():
    assert "Never synced" in to_xml(_entity_status_table("shopify", {}))
    out = to_xml(_entity_status_table("shopify", {"products": _r(created_count=1200, updated_count=3)}))
    assert "Products" in out and "1,200 added, 3 updated" in out


@pytest.mark.asyncio
async def test_entity_runs_returns_latest_per_entity(_db_engine):
    from celerp.db import get_session_ctx
    from celerp.models.sync_run import SyncRun

    cid = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    try:
        async with get_session_ctx() as s:
            s.add_all([
                SyncRun(company_id=cid, connector="shopify", entity="products", started_at=now - timedelta(minutes=5), finished_at=now - timedelta(minutes=5),
                        created_count=1, updated_count=0, skipped_count=0, errors_json=None, status="success"),
                SyncRun(company_id=cid, connector="shopify", entity="products", started_at=now, finished_at=now,
                        created_count=9, updated_count=0, skipped_count=0, errors_json=None, status="success"),
                SyncRun(company_id=cid, connector="shopify", entity="orders", started_at=now, finished_at=now,
                        created_count=2, updated_count=0, skipped_count=0, errors_json=None, status="success"),
            ])
            await s.commit()
        runs = await _entity_runs(cid, "shopify")
        assert set(runs) == {"products", "orders"}
        assert runs["products"].created_count == 9  # latest, not the older run
    finally:
        await remove_company(get_session_ctx, cid)


@pytest.mark.asyncio
async def test_release_connector_ownership_clears_work_and_resets_cursor(_db_engine, monkeypatch):
    from celerp.db import get_session_ctx

    company_uuid = uuid.uuid4()
    cid = str(company_uuid)
    connector = stand_in_connector(monkeypatch, "release")
    async with get_session_ctx() as session:
        session.add(Company(
            id=company_uuid,
            name="Connector Release Co",
            slug=f"connector-release-{company_uuid.hex[:8]}",
            settings={},
        ))
        await session.commit()
    try:
        with ungated_connector_takes("celerp/connectors/") as ungated:
            await _release_and_check(get_session_ctx, cid, connector)
        assert ungated == set()
    finally:
        await remove_company(get_session_ctx, company_uuid)


async def _release_and_check(get_session_ctx, cid: str, connector: str) -> None:
    import sqlalchemy as sa
    from celerp.connectors.ownership import (
        ConnectorOwnershipError,
        claim_connector_ownership,
        lock_connector_operation,
        release_connector_ownership,
    )
    from celerp.models.connector_config import OutboundQueue
    from celerp.models.sync_run import SyncRun

    async with get_session_ctx() as session:
        await claim_connector_ownership(
            session, cid, connector, default_sync_frequency="realtime"
        )
        session.add(OutboundQueue(
            company_id=cid, connector=connector, entity_type="inventory",
            entity_id="10", status="pending", retry_count=0,
        ))
        await session.flush()

        await release_connector_ownership(session, cid, connector)
        await session.flush()

        assert await session.scalar(sa.select(sa.func.count()).select_from(OutboundQueue).where(
            OutboundQueue.company_id == cid,
            OutboundQueue.connector == connector,
        )) == 0
        assert await session.scalar(sa.select(sa.func.count()).select_from(SyncRun).where(
            SyncRun.company_id == cid,
            SyncRun.connector == connector,
            SyncRun.entity == "__connector_reset__",
        )) == 1
        with pytest.raises(ConnectorOwnershipError):
            await lock_connector_operation(session, cid, connector)
        await session.rollback()


def test_entitlement_cta_renders_trial_link():
    """When connecting is blocked by no subscription, the CTA shows a start-trial
    link to the same-origin in-app mint route (not a raw error, and not an extra
    hop through /settings/cloud). The route resolves the destination and mints the
    single-use handoff token server-side at click, so the pre-click URL carries no
    named instance and no celerp.com host."""
    from fasthtml.common import to_xml
    from ui.routes.settings_connectors import _entitlement_cta
    out = to_xml(_entitlement_cta())
    assert "/commercial/checkout" in out
    assert "intent=subscribe" in out
    assert "sku=cloud" in out
    assert 'target="_blank"' in out
    # Fail-closed: no instance_id leaks and no cross-host celerp.com handoff is
    # baked into the pre-click URL.
    assert "instance_id=" not in out
    assert "celerp.com" not in out
    assert "subscription" in out.lower()


# ── H3: broker-supplied OAuth authorize_url validation ────────────────────────

def test_is_safe_authorize_url():
    """Only an https URL with no tag-breakout chars / non-web scheme is safe to
    open/inject (guards connector_oauth_redirect against a hostile broker payload)."""
    from ui.security import is_safe_authorize_url
    assert is_safe_authorize_url("https://shop.myshopify.com/admin/oauth/authorize?client_id=x") is True
    assert is_safe_authorize_url("") is False
    assert is_safe_authorize_url("http://evil.example/oauth") is False        # not https
    assert is_safe_authorize_url("javascript:alert(1)") is False              # non-web scheme
    assert is_safe_authorize_url("data:text/html,evil") is False              # non-web scheme
    assert is_safe_authorize_url("https://x/</script><script>evil()</script>") is False  # tag breakout
    assert is_safe_authorize_url("https://x/\x00abc") is False                # control char


@pytest.mark.asyncio
async def test_get_connector_config_adopts_legacy_instance_row(_db_engine):
    from unittest.mock import patch
    import sqlalchemy as sa

    from celerp.db import get_session_ctx
    from celerp.models.company import Company
    from celerp.models.connector_config import ConnectorConfig
    from ui.routes.settings_connectors import _get_connector_config

    company_uuid = uuid.uuid4()
    company_id = str(company_uuid)
    legacy_id = f"inst-{uuid.uuid4().hex[:10]}"
    try:
        async with get_session_ctx() as session:
            session.add(Company(
                id=company_uuid,
                name="Legacy Connector Co",
                slug=f"legacy-connector-{company_uuid.hex[:8]}",
                settings={},
            ))
            session.add(ConnectorConfig(
                company_id=legacy_id,
                connector="woocommerce",
                sync_frequency="realtime",
            ))
            await session.commit()
        with patch("celerp.config.ensure_instance_id", return_value=legacy_id), \
             patch("celerp.connectors.ownership.ensure_instance_id", return_value=legacy_id):
            with ungated_connector_takes("celerp/connectors/") as ungated:
                cfg = await _get_connector_config(company_id, "woocommerce")
                assert cfg is not None
                assert cfg.company_id == company_id
                assert await _get_connector_config(company_id, "woocommerce") is not None
            # The company's row is taken under its lock; the legacy row is no company's.
            assert ungated == set()
    finally:
        async with get_session_ctx() as session:
            await session.execute(
                sa.delete(ConnectorConfig).where(ConnectorConfig.company_id == legacy_id)
            )
            await session.commit()
        await remove_company(get_session_ctx, company_uuid)


@pytest.mark.asyncio
async def test_connector_in_use_elsewhere_is_refused(_db_engine, monkeypatch):
    from celerp.connectors.ownership import ConnectorOwnershipError, claim_connector_ownership
    from celerp.db import get_session_ctx
    from celerp.models.company import Company
    from celerp.models.connector_config import ConnectorConfig

    first_company_uuid = uuid.uuid4()
    second_company_uuid = uuid.uuid4()
    first_company = str(first_company_uuid)
    second_company = str(second_company_uuid)
    connector = stand_in_connector(monkeypatch, "owner-reject")
    async with get_session_ctx() as session:
        session.add_all([
            Company(
                id=first_company_uuid,
                name="Connector Owner A",
                slug=f"connector-owner-a-{first_company_uuid.hex[:8]}",
                settings={},
            ),
            Company(
                id=second_company_uuid,
                name="Connector Owner B",
                slug=f"connector-owner-b-{second_company_uuid.hex[:8]}",
                settings={},
            ),
            ConnectorConfig(
                company_id=first_company,
                connector=connector,
                entity_directions={},
            ),
        ])
        await session.commit()
    try:
        async with get_session_ctx() as session:
            with pytest.raises(ConnectorOwnershipError):
                await claim_connector_ownership(session, second_company, connector)
        async with get_session_ctx() as session:
            assert await claim_connector_ownership(
                session, first_company, connector
            ) is not None
            await session.rollback()
    finally:
        await _forget([connector], first_company_uuid, second_company_uuid)


@pytest.mark.asyncio
async def test_connector_ownership_merges_legacy_operational_state(_db_engine, monkeypatch):
    import json

    from celerp.db import get_session_ctx
    from celerp.models.connector_config import ConnectorConfig

    company_uuid = uuid.uuid4()
    company_id = str(company_uuid)
    legacy_id = f"inst-{uuid.uuid4().hex[:10]}"
    connector = stand_in_connector(monkeypatch, "ownership-merge")
    async with get_session_ctx() as session:
        session.add_all([
            Company(
                id=company_uuid,
                name="Connector Legacy Merge Co",
                slug=f"connector-legacy-merge-{company_uuid.hex[:8]}",
                settings={},
            ),
            ConnectorConfig(
                company_id=company_id, connector=connector,
                webhook_ids_json=json.dumps(["11"]), webhook_secret=None,
                entity_directions={},
            ),
            ConnectorConfig(
                company_id=legacy_id, connector=connector,
                webhook_ids_json=json.dumps(["12"]), webhook_secret="legacy-secret",
                entity_directions={},
            ),
        ])
        await session.commit()
    try:
        await _merge_and_check(get_session_ctx, company_id, legacy_id, connector)
    finally:
        await _forget([connector], company_uuid)


async def _merge_and_check(get_session_ctx, company_id: str, legacy_id: str, connector: str) -> None:
    from unittest.mock import patch
    import sqlalchemy as sa

    from celerp.connectors.ownership import claim_connector_ownership
    from celerp.models.connector_config import ConnectorConfig

    async with get_session_ctx() as session:
        with patch("celerp.connectors.ownership.ensure_instance_id", return_value=legacy_id):
            row = await claim_connector_ownership(session, company_id, connector)
            await session.flush()
            assert row is not None

        rows = (await session.execute(sa.select(ConnectorConfig).where(
            ConnectorConfig.connector == connector,
            ConnectorConfig.company_id.in_([company_id, legacy_id]),
        ))).scalars().all()
        assert len(rows) == 1
        assert rows[0].company_id == company_id
        assert set(rows[0].webhook_ids) == {"11", "12"}
        assert rows[0].webhook_secret == "legacy-secret"
        await session.rollback()


def test_pending_oauth_connector_exposes_disconnect():
    from types import SimpleNamespace
    from fasthtml.common import to_xml
    from ui.routes.settings_connectors import _connector_card

    card = _connector_card(
        {
            "id": "quickbooks",
            "name": "QuickBooks",
            "category": "accounting",
            "auth_type": "oauth",
            "connected": False,
            "entities": [],
        },
        None,
        "https://relay.example",
        "company-1",
        config=SimpleNamespace(entity_directions={}, sync_frequency="manual", links_holding_store_values=0),
    )
    html = to_xml(card)
    assert '/settings/connectors/quickbooks/oauth-redirect' in html
    assert 'hx-delete="/settings/connectors/quickbooks/disconnect"' in html


def test_pending_apikey_connector_exposes_disconnect():
    from types import SimpleNamespace
    from fasthtml.common import to_xml
    from ui.routes.settings_connectors import _connector_card

    card = _connector_card(
        {
            "id": "woocommerce",
            "name": "WooCommerce",
            "category": "website",
            "auth_type": "api_key",
            "connected": False,
            "entities": [],
        },
        None,
        "https://relay.example",
        "company-1",
        config=SimpleNamespace(entity_directions={}, sync_frequency="realtime", links_holding_store_values=0),
    )
    html = to_xml(card)
    assert '/settings/connectors/woocommerce/connect-apikey' in html
    assert 'hx-delete="/settings/connectors/woocommerce/disconnect"' in html


@pytest.mark.asyncio
async def test_needs_plan_keeps_owned_connector_disconnect_visible():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch
    from fasthtml.common import to_xml
    from ui.routes.settings_connectors import connectors_tab_content

    config = SimpleNamespace(
        connector="quickbooks",
        entity_directions={},
        sync_frequency="manual",
    )
    with patch(
        "ui.routes.settings_connectors._fetch_catalog",
        new=AsyncMock(return_value=([], "plan required", True)),
    ), patch(
        "ui.routes.settings_connectors._owned_connector_configs",
        new=AsyncMock(return_value=[config]),
    ):
        html = to_xml(await connectors_tab_content(
            "en", "token", "accounting", "company-1"
        ))

    assert "quickbooks" in html.lower()
    assert 'hx-delete="/settings/connectors/quickbooks/disconnect"' in html


async def _company(session, label: str):
    cid = uuid.uuid4()
    session.add(Company(id=cid, name=f"{label} Co", slug=f"{label.lower()}-{cid.hex[:8]}", settings={}))
    await session.flush()
    return str(cid)


async def _forget(connectors, *company_ids) -> None:
    """Remove what a test committed for its connectors, rows of no company included, then its
    companies: setup is committed before the ownership work it prepares, as the requests that
    made it were."""
    import sqlalchemy as sa
    from celerp.db import get_session_ctx
    from celerp.models.connector_config import ConnectorConfig, OutboundQueue
    from celerp.models.connector_first_sync import ConnectorFirstSync
    from celerp.models.sync_run import SyncRun

    for model in (OutboundQueue, SyncRun, ConnectorFirstSync, ConnectorConfig):
        async with get_session_ctx() as session:
            await session.execute(sa.delete(model).where(model.connector.in_(list(connectors))))
            await session.commit()
    if company_ids:
        await remove_company(get_session_ctx, list(company_ids))


@pytest.mark.asyncio
async def test_disconnect_while_linked_twice_changes_only_this_company(_db_engine):
    """Disconnecting a connector linked twice changes only this company's own
    link and records the reset for it."""
    import sqlalchemy as sa
    from celerp.connectors.ownership import (
        OWNERSHIP_AMBIGUOUS,
        connector_ownership_state,
        release_connector_ownership,
    )
    from celerp.connectors.sync_runner import CONNECTOR_RESET_ENTITY
    from celerp.db import get_session_ctx
    from celerp.models.connector_config import ConnectorConfig
    from celerp.models.sync_run import SyncRun

    connector = f"amb-{uuid.uuid4().hex[:10]}"
    async with get_session_ctx() as session:
        a = await _company(session, "AmbigA")
        b = await _company(session, "AmbigB")
        session.add_all([
            ConnectorConfig(company_id=a, connector=connector),
            ConnectorConfig(company_id=b, connector=connector),
        ])
        await session.commit()
    try:
        async with get_session_ctx() as session:
            assert await connector_ownership_state(session, a, connector) == OWNERSHIP_AMBIGUOUS

            await release_connector_ownership(session, a, connector)
            await session.flush()

            remaining = (await session.execute(
                sa.select(ConnectorConfig.company_id).where(ConnectorConfig.connector == connector)
            )).scalars().all()
            assert [str(r) for r in remaining] == [b]
            resets = (await session.execute(
                sa.select(SyncRun.company_id).where(
                    SyncRun.connector == connector, SyncRun.entity == CONNECTOR_RESET_ENTITY
                )
            )).scalars().all()
            assert resets == [a]
            await session.rollback()
    finally:
        await _forget([connector], a, b)


@pytest.mark.asyncio
async def test_connector_release_scope_names_what_a_disconnect_may_touch(_db_engine, monkeypatch):
    """A company releases its own row plus any unclaimed legacy row, and a
    company with no row of its own has nothing to release."""
    from celerp.connectors.ownership import ConnectorOwnershipError, connector_release_scope
    from celerp.db import get_session_ctx
    from celerp.models.connector_config import ConnectorConfig

    legacy = f"inst-{uuid.uuid4().hex}"
    monkeypatch.setattr("celerp.connectors.ownership.ensure_instance_id", lambda: legacy)
    shared, legacy_only = (f"scope-{uuid.uuid4().hex[:10]}" for _ in range(2))
    async with get_session_ctx() as session:
        a = await _company(session, "ScopeA")
        b = await _company(session, "ScopeB")
        c = await _company(session, "ScopeC")
        session.add_all([
            ConnectorConfig(company_id=a, connector=shared),
            ConnectorConfig(company_id=b, connector=shared),
            ConnectorConfig(company_id=a, connector=legacy_only),
            ConnectorConfig(company_id=legacy, connector=legacy_only),
        ])
        await session.commit()
    # Each scope is asked in a request of its own, as a disconnect asks it, and takes the
    # rows it names under the company's lock, whoever calls it.
    try:
        with ungated_connector_takes("celerp/connectors/ownership.py") as ungated:
            async with get_session_ctx() as session:
                rows = await connector_release_scope(session, a, shared)
                assert [str(r.company_id) for r in rows] == [a]
            async with get_session_ctx() as session:
                rows = await connector_release_scope(session, a, legacy_only)
                assert sorted(str(r.company_id) for r in rows) == sorted([a, legacy])
            async with get_session_ctx() as session:
                with pytest.raises(ConnectorOwnershipError):
                    await connector_release_scope(session, c, shared)
        assert ungated == set()
    finally:
        await _forget([shared, legacy_only], a, b, c)


def _second_engine():
    import os
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(os.environ["DATABASE_URL"], poolclass=NullPool)
    return engine, async_sessionmaker(bind=engine, expire_on_commit=False)


@pytest.mark.asyncio
async def test_connector_work_shares_the_fence_and_only_ownership_changes_wait(_db_engine, monkeypatch):
    """Connector work holds the per-connector fence shared, so two syncs on one
    connector proceed together; an ownership change takes it exclusive and, while
    work is running, gives up with a busy error instead of stalling, holding no fence."""
    import asyncio
    from celerp.connectors.ownership import ConnectorBusyError, holds_connector_fence, lock_connector_key

    if _db_engine.dialect.name == "sqlite":
        pytest.skip("advisory locks are Postgres-only")
    monkeypatch.setattr("celerp.connectors.ownership.OWNER_LOCK_TIMEOUT_MS", 300)
    connector = f"fence-{uuid.uuid4().hex[:10]}"
    engine, factory = _second_engine()
    try:
        async with factory() as work_a, factory() as work_b, factory() as owner:
            await as_another_client(lock_connector_key(work_a, connector))
            await as_another_client(asyncio.wait_for(lock_connector_key(work_b, connector), timeout=5))
            with pytest.raises(ConnectorBusyError):
                await lock_connector_key(owner, connector, exclusive=True)
            assert holds_connector_fence(work_a, connector) is True
            assert holds_connector_fence(owner, connector) is False
            await owner.rollback()
            await work_a.rollback()
            await work_b.rollback()
            async with factory() as owner_free:
                await asyncio.wait_for(
                    lock_connector_key(owner_free, connector, exclusive=True), timeout=5
                )
                await owner_free.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_orders_from_a_different_store_do_not_mix_with_imported_ones(_db_engine, monkeypatch):
    """A company's imported orders keep the store's own numbers, so a sync
    against a different store stops before it imports anything; a company with
    nothing imported yet may move to a new store."""
    from datetime import datetime, timezone


    from celerp.connectors.base import ConnectorContext, EntityFlow, SyncEntity, SyncResult
    from celerp.connectors.execution import ExecutionRefused
    from celerp.connectors.sync_runner import run_sync
    from celerp.db import get_session_ctx
    from celerp.models.company import Company
    from unittest.mock import AsyncMock

    from celerp.models.projections import Projection
    from connector_test_support import connected

    class _Store:
        name = "woocommerce"
        display_name = "WooCommerce"
        entity_flows = {"orders": EntityFlow(inbound=("orders",))}
        default_directions = {"orders": "inbound"}
        store_scoped_ids = True
        calls = 0

        async def same_store(self, ctx, records):
            return False

        async def sync_orders(self, ctx, since=None):
            type(self).calls += 1
            return SyncResult(entity=SyncEntity.ORDERS, updated=1)

    cid_uuid = uuid.uuid4()
    cid = str(cid_uuid)
    now = datetime.now(timezone.utc)
    async with get_session_ctx() as session:
        session.add(Company(
            id=cid_uuid, name="Store Move", slug=f"store-move-{cid_uuid.hex[:8]}", settings={},
        ))
        await session.commit()
    await connected(cid, "woocommerce", {"orders": "inbound"})

    relay = {"store": None}
    monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", AsyncMock(
        side_effect=lambda *_a, **_k: ConnectorContext(
            company_id=cid, access_token="k:s", store_handle=relay["store"])))

    async def _sync(store):
        relay["store"] = store
        return await run_sync(_Store(), cid, "orders", purpose="manual_sync", use_watermark=False)

    try:
        first = await _sync("https://first.example")
        assert not first.errors
        moved = await _sync("https://second.example")
        assert not moved.errors

        async with get_session_ctx() as session:
            session.add(Projection(
                company_id=cid_uuid, entity_id="doc:woocommerce:order:100", entity_type="doc",
                version=1, created_at=now, updated_at=now, state={"doc_type": "invoice"},
            ))
            await session.commit()

        _Store.calls = 0
        with pytest.raises(ExecutionRefused) as other:
            await _sync("https://third.example")
        assert other.value.reason == "store_changed" and "https://second.example" in other.value.detail["message"]
        assert _Store.calls == 0
        same = await _sync("https://second.example")
        assert not same.errors and _Store.calls == 1
    finally:
        await remove_company(get_session_ctx, cid_uuid)


@pytest.mark.asyncio
async def test_connector_no_company_owns_is_reset_without_choosing_an_owner(_db_engine, monkeypatch):
    """A connector set up before companies had their own connectors, with no
    company assigned, is reported as unassigned. Resetting it removes it and
    its queued changes and records the reset, and no company becomes its
    owner. A connector any company holds is never reset this way."""
    import sqlalchemy as sa
    from celerp.connectors.ownership import (
        OWNERSHIP_UNASSIGNED,
        ConnectorOwnershipError,
        connector_ownership_state,
        lock_unassigned_connector,
        release_unassigned_connector,
    )
    from celerp.connectors.sync_runner import CONNECTOR_RESET_ENTITY
    from celerp.db import get_session_ctx
    from celerp.models.connector_config import ConnectorConfig, OutboundQueue
    from celerp.models.sync_run import SyncRun

    legacy = f"inst-{uuid.uuid4().hex}"
    monkeypatch.setattr("celerp.connectors.ownership.ensure_instance_id", lambda: legacy)
    unassigned, held = (f"unassigned-{uuid.uuid4().hex[:10]}" for _ in range(2))
    async with get_session_ctx() as session:
        a = await _company(session, "UnassignedA")
        session.add_all([
            ConnectorConfig(company_id=legacy, connector=unassigned),
            ConnectorConfig(company_id=legacy, connector=held),
            ConnectorConfig(company_id=a, connector=held),
        ])
        await session.commit()
        session.add(OutboundQueue(company_id=legacy, connector=unassigned, entity_type="inventory",
                                  entity_id="10", status="pending", retry_count=0))
        await session.commit()
    try:
        async with get_session_ctx() as session:
            assert await connector_ownership_state(session, a, unassigned) == OWNERSHIP_UNASSIGNED
            assert await connector_ownership_state(session, a, held) != OWNERSHIP_UNASSIGNED
        # Each refusal is its own request, as a person's reset attempt is.
        for refused in (lock_unassigned_connector, release_unassigned_connector):
            async with get_session_ctx() as session:
                with pytest.raises(ConnectorOwnershipError):
                    await refused(session, held)

        async with get_session_ctx() as session:
            await release_unassigned_connector(session, unassigned)
            await session.flush()

            for model in (ConnectorConfig, OutboundQueue):
                assert await session.scalar(sa.select(sa.func.count()).select_from(model).where(
                    model.connector == unassigned
                )) == 0
            resets = (await session.execute(
                sa.select(SyncRun.company_id).where(
                    SyncRun.connector == unassigned, SyncRun.entity == CONNECTOR_RESET_ENTITY
                )
            )).scalars().all()
            assert resets == [legacy]
            assert await session.scalar(sa.select(sa.func.count()).select_from(ConnectorConfig).where(
                ConnectorConfig.connector == held
            )) == 2
            await session.rollback()
    finally:
        await _forget([unassigned, held], a)


@pytest.mark.asyncio
@pytest.mark.parametrize("claimed", [False, True])
async def test_accounting_tab_lists_stripe_sync_the_relay_catalog_never_names(claimed):
    """Stripe sync runs on the account connected for card payments, so the relay's catalog never
    names it: the Accounting Sync tab lists its card itself, offering Turn on Stripe sync until it
    is on and the way to its page once it is."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch
    from fasthtml.common import Span, to_xml
    from ui.routes.settings_connectors import connectors_tab_content

    quickbooks = {"id": "quickbooks", "name": "QuickBooks", "category": "accounting", "auth_type": "oauth",
                  "connected": False, "entities": []}
    config = SimpleNamespace(connector="stripe", entity_directions={}, sync_frequency="manual",
                             first_sync_state="done", links_holding_store_values=0)
    views = {"stripe_account": (Span("acct_test"), True), "stripe_books": Span(), "stripe_opening": Span()}

    async def config_of(_company_id, platform):
        return config if claimed and platform == "stripe" else None

    with patch("ui.routes.settings_connectors._fetch_catalog", new=AsyncMock(return_value=([quickbooks], "", False))), \
         patch("ui.routes.settings_connectors._get_connector_config", new=config_of), \
         patch("ui.routes.settings_connectors._stripe_views", new=AsyncMock(return_value=views)), \
         patch("ui.routes.settings_connectors._get_last_runs", new=AsyncMock(return_value={})), \
         patch("ui.routes.settings_connectors._attention", new=AsyncMock(return_value=[])), \
         patch("ui.routes.settings_connectors._awaiting_reconnect", new=AsyncMock(return_value=[])), \
         patch("ui.api_client.get_company", new=AsyncMock(return_value={})):
        accounting = to_xml(await connectors_tab_content("en", "token", "accounting", "company-1"))
        website = to_xml(await connectors_tab_content("en", "token", "website", "company-1"))

    assert 'id="connector-card-stripe"' in accounting and "quickbooks" in accounting.lower()
    assert ('hx-post="/settings/connectors/stripe/connect"' in accounting) is not claimed
    assert ('href="/settings/connectors/stripe"' in accounting) is claimed
    assert "connector-card-stripe" not in website
