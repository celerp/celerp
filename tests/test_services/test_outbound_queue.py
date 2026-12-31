# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
from __future__ import annotations

import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from celerp.connectors.outbound_queue import (
    enqueue_item_change, enqueue_outbound, process_outbound_queue_once, queued_outbound,
)
from celerp.models.company import Company
from celerp.models.connector_config import ConnectorConfig, OutboundQueue
from celerp.models.connector_first_sync import ConnectorFirstSync
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from connector_test_support import connect, connector_session, stand_in_connector  # noqa: F401
from pacing_guard import seeding_pacing
from test_helpers import remove_company


@pytest.fixture(autouse=True)
def _queue_rows_are_taken_under_their_company_lock():
    """Every queue test is a census of the queue rows it takes: one taken outside its company's
    lock and held while its transaction waits on more (not a leaf) fails the test."""
    with sys.modules["lock_rank"].ungated_takes(("row:outbound_queue",), "celerp/connectors/") as found:
        yield
    assert sorted(found) == [], "queue row takes outside the company lock:\n" + "\n".join(sorted(found))


async def _purge_committed(*companies: uuid.UUID, legacy_key: str | None = None) -> None:
    """Delete what a test committed outside the per-test rollback, so later
    tests on the same worker see only their own companies."""
    from celerp.db import get_session_ctx
    if legacy_key:
        async with get_session_ctx() as cleanup:
            for model in (OutboundQueue, ConnectorConfig, ConnectorFirstSync):
                await cleanup.execute(sa.delete(model).where(model.company_id == legacy_key))
                await cleanup.commit()
    await remove_company(get_session_ctx, list(companies))


@pytest.mark.asyncio
async def test_local_linked_item_change_enqueues_woocommerce_stock(session):
    company_id = uuid.uuid4()
    session.add(Company(
        id=company_id,
        name="Queue Test",
        slug=f"queue-test-{company_id.hex[:8]}",
        settings={},
    ))
    session.add(ConnectorConfig(
        company_id=str(company_id), connector="woocommerce"
    ))
    item_id = "item:q"
    now = datetime.now(timezone.utc)
    session.add(Projection(
        company_id=company_id,
        entity_id=item_id,
        entity_type="item",
        version=1,
        created_at=now,
        updated_at=now,
        state={
            "sku": "Q-1",
            "quantity": 4,
            "status": "available",
            "external_links": {
                "woocommerce": {
                    "product_id": "17",
                    "sync_enabled": True,
                    "manage_stock": True,
                }
            },
        },
    ))
    await session.flush()
    entry = LedgerEntry(
        company_id=company_id,
        entity_id=item_id,
        entity_type="item",
        event_type="item.quantity.adjusted",
        data={"old_quantity": 3, "new_quantity": 4},
        source="ui",
        idempotency_key=f"t-{uuid.uuid4()}",
    )
    await enqueue_item_change(session, entry)
    await session.flush()
    queued = (await session.execute(
        sa.select(OutboundQueue).where(OutboundQueue.company_id == str(company_id))
    )).scalars().all()
    assert len(queued) == 1
    assert queued[0].connector == "woocommerce"
    assert queued[0].entity_id == "17"


@pytest.mark.asyncio
async def test_connector_origin_item_change_does_not_requeue(session):
    company_id = uuid.uuid4()
    entry = LedgerEntry(
        company_id=company_id,
        entity_id="item:x",
        entity_type="item",
        event_type="item.updated",
        data={"fields_changed": {}},
        source="connector",
        idempotency_key=f"t-{uuid.uuid4()}",
    )
    await enqueue_item_change(session, entry)
    queued = (await session.execute(
        sa.select(OutboundQueue).where(OutboundQueue.company_id == str(company_id))
    )).scalars().all()
    assert queued == []


@pytest.mark.asyncio
async def test_legacy_connector_adoption_uses_explicit_owner_in_multi_company_db(_db_engine, monkeypatch):
    from celerp.connectors.outbound_queue import adopt_legacy_connector_configs
    from celerp.db import get_session_ctx

    owner_id = uuid.uuid4()
    other_id = uuid.uuid4()
    legacy_id = f"inst-{uuid.uuid4().hex[:10]}"
    connector = stand_in_connector(monkeypatch, "legacy-owner")
    try:
        async with get_session_ctx() as seed:
            seed.add_all([
                Company(id=owner_id, name="Owner", slug=f"owner-{owner_id.hex[:8]}", settings={}),
                Company(id=other_id, name="Other", slug=f"other-{other_id.hex[:8]}", settings={}),
                ConnectorConfig(
                    company_id=str(owner_id), connector=connector,
                    webhook_ids_json='["1"]', webhook_secret=None,
                ),
                ConnectorConfig(
                    company_id=legacy_id, connector=connector,
                    webhook_ids_json='["2"]', webhook_secret="legacy-secret",
                ),
            ])
            await seed.commit()

        monkeypatch.setattr("celerp.config.ensure_instance_id", lambda: legacy_id)
        monkeypatch.setattr("celerp.connectors.ownership.ensure_instance_id", lambda: legacy_id)
        await adopt_legacy_connector_configs()

        async with get_session_ctx() as check:
            rows = (await check.execute(sa.select(ConnectorConfig).where(
                ConnectorConfig.connector == connector
            ))).scalars().all()
            assert len(rows) == 1
            assert rows[0].company_id == str(owner_id)
            assert set(rows[0].webhook_ids) == {"1", "2"}
            assert rows[0].webhook_secret == "legacy-secret"
    finally:
        await _purge_committed(owner_id, other_id, legacy_key=legacy_id)


@pytest.mark.asyncio
async def test_connector_ui_enable_enqueues_current_woocommerce_identity(session):
    company_id = uuid.uuid4()
    session.add(Company(
        id=company_id,
        name="Queue UI Test",
        slug=f"queue-ui-{company_id.hex[:8]}",
        settings={},
    ))
    session.add(ConnectorConfig(
        company_id=str(company_id), connector="woocommerce"
    ))
    now = datetime.now(timezone.utc)
    session.add(Projection(
        company_id=company_id,
        entity_id="item:ui-link",
        entity_type="item",
        version=1,
        created_at=now,
        updated_at=now,
        state={
            "sku": "UI-1",
            "quantity": 2,
            "status": "available",
            "external_links": {
                "woocommerce": {
                    "product_id": "88",
                    "sync_enabled": True,
                    "manage_stock": True,
                }
            },
        },
    ))
    await session.flush()
    entry = LedgerEntry(
        company_id=company_id,
        entity_id="item:ui-link",
        entity_type="item",
        event_type="item.updated",
        data={"fields_changed": {}},
        source="connector_ui",
        idempotency_key=f"t-{uuid.uuid4()}",
    )
    await enqueue_item_change(
        session,
        entry,
        previous_state={
            "sku": "UI-1",
            "external_links": {
                "woocommerce": {
                    "product_id": "88",
                    "sync_enabled": False,
                }
            },
        },
    )
    await session.flush()
    queued = (await session.execute(
        sa.select(OutboundQueue).where(
            OutboundQueue.company_id == str(company_id),
            OutboundQueue.entity_id == "88",
        )
    )).scalars().all()
    assert len(queued) == 1


@pytest.mark.asyncio
async def test_legacy_sku_change_invalidates_old_and_new_woocommerce_families(session):
    company_id = uuid.uuid4()
    session.add(Company(
        id=company_id,
        name="Queue Legacy SKU Test",
        slug=f"queue-legacy-{company_id.hex[:8]}",
        settings={},
    ))
    session.add(ConnectorConfig(
        company_id=str(company_id), connector="woocommerce"
    ))
    now = datetime.now(timezone.utc)
    session.add_all([
        Projection(
            company_id=company_id,
            entity_id="item:old-anchor",
            entity_type="item",
            version=1,
            created_at=now,
            updated_at=now,
            state={
                "sku": "OLD-SKU",
                "quantity": 0,
                "status": "available",
                "external_links": {
                    "woocommerce": {"product_id": "10", "sync_enabled": True}
                },
            },
        ),
        Projection(
            company_id=company_id,
            entity_id="item:new-anchor",
            entity_type="item",
            version=1,
            created_at=now,
            updated_at=now,
            state={
                "sku": "NEW-SKU",
                "quantity": 0,
                "status": "available",
                "external_links": {
                    "woocommerce": {"product_id": "20", "sync_enabled": True}
                },
            },
        ),
        Projection(
            company_id=company_id,
            entity_id="item:legacy-child",
            entity_type="item",
            version=2,
            created_at=now,
            updated_at=now,
            state={
                "sku": "NEW-SKU",
                "quantity": 2,
                "status": "available",
            },
        ),
    ])
    await session.flush()
    entry = LedgerEntry(
        company_id=company_id,
        entity_id="item:legacy-child",
        entity_type="item",
        event_type="item.updated",
        data={"sku": "NEW-SKU"},
        source="api",
        idempotency_key=f"t-{uuid.uuid4()}",
    )
    await enqueue_item_change(
        session,
        entry,
        previous_state={
            "sku": "OLD-SKU",
            "quantity": 2,
            "status": "available",
        },
    )
    await session.flush()

    identities = set((await session.execute(
        sa.select(OutboundQueue.entity_id).where(
            OutboundQueue.company_id == str(company_id)
        )
    )).scalars().all())
    assert identities == {"10", "20"}


@pytest.mark.asyncio
async def test_explicit_catalog_child_change_enqueues_anchor_identity(session):
    company_id = uuid.uuid4()
    session.add(Company(
        id=company_id,
        name="Queue Family Test",
        slug=f"queue-family-{company_id.hex[:8]}",
        settings={},
    ))
    session.add(ConnectorConfig(
        company_id=str(company_id), connector="woocommerce"
    ))
    now = datetime.now(timezone.utc)
    anchor_id = "item:anchor"
    child_id = "item:child"
    session.add_all([
        Projection(
            company_id=company_id,
            entity_id=anchor_id,
            entity_type="item",
            version=1,
            created_at=now,
            updated_at=now,
            state={
                "sku": "FAMILY",
                "quantity": 0,
                "status": "available",
                "external_links": {
                    "woocommerce": {"product_id": "10", "sync_enabled": True}
                },
            },
        ),
        Projection(
            company_id=company_id,
            entity_id=child_id,
            entity_type="item",
            version=1,
            created_at=now,
            updated_at=now,
            state={
                "sku": "FAMILY",
                "quantity": 2,
                "status": "available",
                "catalog_item_id": anchor_id,
            },
        ),
    ])
    await session.flush()
    entry = LedgerEntry(
        company_id=company_id,
        entity_id=child_id,
        entity_type="item",
        event_type="item.quantity.adjusted",
        data={"new_quantity": 2},
        source="api",
        idempotency_key=f"t-{uuid.uuid4()}",
    )
    await enqueue_item_change(session, entry)
    await session.flush()
    identities = set((await session.execute(
        sa.select(OutboundQueue.entity_id).where(
            OutboundQueue.company_id == str(company_id)
        )
    )).scalars().all())
    assert identities == {"10"}

@pytest.mark.asyncio
async def test_identity_backoff_applies_to_newer_rows(_db_engine, monkeypatch):
    from unittest.mock import AsyncMock

    from celerp.connectors.base import ConnectorContext
    from celerp.db import get_session_ctx

    monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", AsyncMock(
        side_effect=lambda cid, *_a, **_k: ConnectorContext(company_id=str(cid), access_token="k:s")))
    company_id = uuid.uuid4()
    deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
    try:
        async with get_session_ctx() as seed:
            seed.add(Company(
                id=company_id,
                name="Backoff Co",
                slug=f"backoff-{company_id.hex[:8]}",
                settings={},
            ))
            await seed.flush()
            await connect(seed, company_id, "woocommerce", first_sync="completed")
            async with seeding_pacing(seed):
                seed.add_all([
                    OutboundQueue(
                        company_id=str(company_id),
                        connector="woocommerce",
                        entity_type="inventory",
                        entity_id="77",
                        status="pending",
                        retry_count=3,
                        next_retry_at=deadline,
                    ),
                    OutboundQueue(
                        company_id=str(company_id),
                        connector="woocommerce",
                        entity_type="inventory",
                        entity_id="77",
                        status="pending",
                        retry_count=0,
                        next_retry_at=None,
                    ),
                ])
                await seed.commit()

        await process_outbound_queue_once()

        async with get_session_ctx() as check:
            rows = (await check.execute(
                sa.select(OutboundQueue).where(
                    OutboundQueue.company_id == str(company_id),
                    OutboundQueue.entity_id == "77",
                )
            )).scalars().all()
            assert len(rows) == 1
            assert rows[0].next_retry_at is not None
            assert rows[0].next_retry_at >= deadline
            assert rows[0].retry_count == 3
    finally:
        await _purge_committed(company_id)


@pytest.mark.asyncio
async def test_a_busy_or_failing_identity_waits_under_its_company_lock(_db_engine, monkeypatch):
    """The background queue defers an identity whose resource another execution holds by 30 s,
    and one whose store credentials fail by a minute with the error kept; both writers take the
    queue rows under the company lock, and the test requires that it ran them (the checker
    cannot judge a writer no test ran)."""
    import asyncio
    from unittest.mock import AsyncMock

    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.execution import connector_execution, execution_resource
    from celerp.db import get_session_ctx

    monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", AsyncMock(
        side_effect=lambda cid, *_a, **_k: ConnectorContext(company_id=str(cid), access_token="k:s")))
    company_id = uuid.uuid4()
    try:
        async with get_session_ctx() as seed:
            seed.add(Company(id=company_id, name="Deferred Co", slug=f"deferred-{company_id.hex[:8]}", settings={}))
            await seed.flush()
            await connect(seed, company_id, "woocommerce", first_sync="completed")
            seed.add(OutboundQueue(company_id=str(company_id), connector="woocommerce",
                                   entity_type="inventory", entity_id="88", status="pending"))
            await seed.commit()

        async def row() -> OutboundQueue:
            async with get_session_ctx() as check:
                return await check.scalar(sa.select(OutboundQueue).where(
                    OutboundQueue.company_id == str(company_id), OutboundQueue.entity_id == "88"))

        async def due_again() -> None:
            async with get_session_ctx() as reset, seeding_pacing(reset):
                await reset.execute(sa.update(OutboundQueue).where(
                    OutboundQueue.company_id == str(company_id)).values(next_retry_at=None))
                await reset.commit()

        with sys.modules["lock_rank"].writers_taken("celerp/connectors/outbound_queue.py") as seen:
            # Another task holds the identity's resource (the queue's own execution is a
            # separate task, so it cannot join it).
            held, done = asyncio.Event(), asyncio.Event()

            async def holder() -> None:
                async with connector_execution(company_id, "woocommerce", "manual_sync",
                                               [execution_resource("outbound", "inventory")]):
                    held.set()
                    await done.wait()

            holding = asyncio.create_task(holder())
            await asyncio.wait({holding, asyncio.create_task(held.wait())}, return_when=asyncio.FIRST_COMPLETED)
            assert held.is_set(), holding.exception()
            before = datetime.now(timezone.utc)
            try:
                await process_outbound_queue_once()
            finally:
                done.set()
                await holding
            busy = await row()
            assert busy.status == "pending" and busy.error_message is None
            assert before + timedelta(seconds=25) <= busy.next_retry_at <= before + timedelta(seconds=40)

            await due_again()
            monkeypatch.setattr("celerp.connectors.relay_token.fetch_context",
                                AsyncMock(side_effect=RuntimeError("store credentials unavailable")))
            before = datetime.now(timezone.utc)
            await process_outbound_queue_once()
            failed = await row()
            assert failed.status == "pending" and failed.error_message == "store credentials unavailable"
            assert before + timedelta(seconds=55) <= failed.next_retry_at <= before + timedelta(seconds=70)
        assert "celerp/connectors/outbound_queue.py process_outbound_identity" in seen
    finally:
        await _purge_committed(company_id)


@pytest.mark.asyncio
async def test_ambiguous_connector_ownership_fails_closed(session, monkeypatch):
    from celerp.connectors.ownership import (
        ConnectorOwnershipAmbiguousError,
        lock_connector_operation,
    )

    legacy_id = f"inst-{uuid.uuid4().hex}"
    monkeypatch.setattr(
        "celerp.connectors.ownership.ensure_instance_id",
        lambda: legacy_id,
    )
    first_company_uuid = uuid.uuid4()
    second_company_uuid = uuid.uuid4()
    first_company = str(first_company_uuid)
    second_company = str(second_company_uuid)
    connector = f"ambiguous-{uuid.uuid4().hex[:8]}"
    session.add_all([
        Company(
            id=first_company_uuid,
            name="Ambiguous Connector A",
            slug=f"ambiguous-a-{first_company_uuid.hex[:8]}",
            settings={},
        ),
        Company(
            id=second_company_uuid,
            name="Ambiguous Connector B",
            slug=f"ambiguous-b-{second_company_uuid.hex[:8]}",
            settings={},
        ),
        ConnectorConfig(company_id=first_company, connector=connector),
        ConnectorConfig(company_id=second_company, connector=connector),
    ])
    await session.commit()
    with pytest.raises(ConnectorOwnershipAmbiguousError):
        await lock_connector_operation(
            session, first_company, connector, require_owner=True
        )


@pytest.mark.asyncio
async def test_legacy_sku_lookup_is_case_insensitive_in_database(session):
    company_id = uuid.uuid4()
    session.add(Company(
        id=company_id,
        name="Queue Legacy Case Test",
        slug=f"queue-case-{company_id.hex[:8]}",
        settings={},
    ))
    session.add(ConnectorConfig(
        company_id=str(company_id), connector="woocommerce"
    ))
    now = datetime.now(timezone.utc)
    session.add_all([
        Projection(
            company_id=company_id,
            entity_id="item:case-anchor",
            entity_type="item",
            version=1,
            created_at=now,
            updated_at=now,
            state={
                "sku": "MiXeD-SKU",
                "quantity": 0,
                "status": "available",
                "external_links": {
                    "woocommerce": {"product_id": "30", "sync_enabled": True}
                },
            },
        ),
        Projection(
            company_id=company_id,
            entity_id="item:case-child",
            entity_type="item",
            version=1,
            created_at=now,
            updated_at=now,
            state={
                "sku": "MIXED-SKU",
                "barcode": "CASE-CHILD-1",
                "quantity": 1,
                "status": "available",
            },
        ),
    ])
    await session.flush()

    entry = LedgerEntry(
        company_id=company_id,
        entity_id="item:case-child",
        entity_type="item",
        event_type="item.quantity.adjusted",
        data={"new_quantity": 1},
        source="api",
        idempotency_key=f"t-{uuid.uuid4()}",
    )
    await enqueue_item_change(session, entry)
    await session.flush()

    identities = set((await session.execute(
        sa.select(OutboundQueue.entity_id).where(
            OutboundQueue.company_id == str(company_id)
        )
    )).scalars().all())
    assert identities == {"30"}


@pytest.mark.asyncio
async def test_no_stock_is_queued_for_a_company_that_is_gone(connector_session):  # noqa: F811
    """The connection's row can outlive its company for a moment: nothing is queued for it."""
    gone = str(uuid.uuid4())
    await connect(connector_session, gone, "woocommerce", {"stock": "outbound"}, first_sync="completed")
    await enqueue_outbound(gone, "woocommerce", "inventory", "1")
    assert await queued_outbound(gone, "woocommerce", "inventory") == []
