# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""
Daily sync scheduler for accounting connectors.

Lightweight scheduler that checks on startup and periodically whether
any accounting connector is due for a daily sync. Runs entirely on the
desktop - no relay involvement.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import sqlalchemy as sa

from celerp.connectors.base import SyncFrequency
from celerp.models.connector_config import ConnectorConfig
from celerp.models.connector_first_sync import ENDED_STATES, ConnectorFirstSync

log = logging.getLogger(__name__)

_CHECK_INTERVAL_SECONDS = 3600  # check every hour



def latest_scheduled_run(now: datetime, hour: int) -> datetime:
    """The most recent daily_sync_hour occurrence at or before now (UTC)."""
    today = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    return today if today <= now else today - timedelta(days=1)


def daily_sync_due(last_daily_sync_at: datetime | None, hour: int, now: datetime) -> bool:
    """A connector is due when its latest scheduled occurrence has not run yet.

    The configured hour is when a run is scheduled, not the only hour it may run:
    an instance that was off or asleep at that hour catches up at the next check.
    """
    if last_daily_sync_at is None:
        return True
    return last_daily_sync_at.replace(tzinfo=timezone.utc) < latest_scheduled_run(now, hour)


async def check_and_run_daily_syncs(company_id: str) -> list[str]:
    """Check all connectors with daily frequency and run if due, each in its own
    execution. A connection whose sync is busy records a rerun and stays due.

    Returns list of connector names that were successfully synced.
    """
    from celerp.db import get_session_ctx
    import celerp.connectors as connector_registry
    from celerp.connectors.sync_runner import run_connector_sync

    now = datetime.now(timezone.utc)
    synced: list[str] = []

    async with get_session_ctx() as session:
        # Reconcile every connection once a day, including realtime (webhook) ones,
        # so a daily pass backstops any webhooks missed while the instance or tunnel
        # was offline (idempotency keys make webhook + reconcile converge to a single
        # write). After a first sync that failed in part, the parts that completed go on.
        # A connection whose first sync a person has not started yet, or that
        # is set to sync by hand, is left alone.
        rows = await session.execute(
            sa.select(ConnectorConfig).join(ConnectorFirstSync, sa.and_(
                ConnectorFirstSync.company_id == ConnectorConfig.company_id,
                ConnectorFirstSync.connector == ConnectorConfig.connector,
            )).where(
                ConnectorConfig.company_id == company_id,
                ConnectorFirstSync.state.in_(ENDED_STATES),
                ConnectorConfig.sync_frequency != SyncFrequency.MANUAL.value,
            )
        )
        configs = [row[0] for row in rows]

    for config in configs:
        if not daily_sync_due(config.last_daily_sync_at, config.daily_sync_hour, now):
            continue

        try:
            connector = connector_registry.get(config.connector)
        except KeyError:
            log.warning("daily_scheduler: unknown connector %s", config.connector)
            continue

        log.info("daily_scheduler: running %s", config.connector)

        from celerp.connectors.execution import (
            AdmissionBusy,
            ExecutionBusy,
            ExecutionRefused,
            plan_resources,
            record_rerun,
        )
        from celerp.connectors.relay_token import ConnectorUpgradeRequired, ConnectRequired

        try:
            entity_results = await run_connector_sync(connector, company_id, purpose="schedule", reconcile=True)
        except (ExecutionBusy, AdmissionBusy):
            for resource in plan_resources(connector, config.entity_directions):
                await record_rerun(company_id, config.connector, resource)
            log.info("daily_scheduler: %s busy, rerun recorded", config.connector)
            continue
        except (ExecutionRefused, ConnectorUpgradeRequired, ConnectRequired) as exc:
            # Stays due, so the sync runs at the first check after the update or renewal.
            log.warning("daily_scheduler: %s not synced: %s", config.connector, exc)
            continue
        except Exception as exc:
            log.error("daily_scheduler: sync error %s: %s", config.connector, exc)
            entity_results = []

        # Only mark the connector synced (advancing the daily clock) if at least one
        # entity made progress. On a total failure (e.g. a transient outage) we leave
        # last_daily_sync_at where it was, so the connector stays due and retries at the
        # next hourly check.
        if not any((r.created or r.updated or not r.errors) for r in entity_results):
            log.warning("daily_scheduler: all entities failed for %s — will retry when next due", config.connector)
            continue

        from celerp.connectors.ownership import (
            ConnectorOwnershipError,
            lock_connection_row,
            lock_connector_operation,
        )

        async with get_session_ctx() as session:
            try:
                await lock_connector_operation(
                    session,
                    company_id,
                    config.connector,
                    require_owner=True,
                )
            except ConnectorOwnershipError:
                await session.rollback()
                continue
            current = await lock_connection_row(session, company_id, config.connector)
            if current is None or current.id != config.id:
                await session.rollback()
                continue
            current.last_daily_sync_at = now
            await session.commit()
        synced.append(config.connector)

    return synced


async def scheduler_loop(company_id: str) -> None:
    """Background loop that checks for due daily syncs every hour."""
    while True:
        try:
            synced = await check_and_run_daily_syncs(company_id)
            if synced:
                log.info("daily_scheduler: synced %s", ", ".join(synced))
        except Exception as exc:
            log.error("daily_scheduler: error: %s", exc)
        await asyncio.sleep(_CHECK_INTERVAL_SECONDS)


async def _distinct_company_ids() -> list[str]:
    from celerp.config import ensure_instance_id
    from celerp.db import get_session_ctx

    legacy_id = ensure_instance_id()
    async with get_session_ctx() as session:
        rows = await session.execute(sa.select(ConnectorConfig.company_id).distinct())
        return [str(r[0]) for r in rows if str(r[0]) != legacy_id]


async def scheduler_loop_all() -> None:
    """Reconciliation backstop: hourly, run any due daily syncs for every company
    that has a connector configured. Started from the API lifespan."""
    while True:
        try:
            for company_id in await _distinct_company_ids():
                synced = await check_and_run_daily_syncs(company_id)
                if synced:
                    log.info("daily_scheduler: synced %s for %s", ", ".join(synced), company_id)
        except Exception as exc:
            log.error("daily_scheduler: loop error: %s", exc)
        await asyncio.sleep(_CHECK_INTERVAL_SECONDS)
