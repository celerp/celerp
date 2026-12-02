# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Sync runner - wraps connector sync calls with audit trail recording."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import uuid
from datetime import datetime, timezone

from celerp.json_text import dump_json
from celerp.connectors.base import (
    INBOUND_ENTITIES,
    OUTBOUND_ENTITIES,
    ConnectorBase,
    ConnectorContext,
    ExternalImportRecord,
    FirstSync,
    SyncDirection,
    SyncEntity,
    SyncResult,
    dependency_message,
    entity_allowed,
    waits_message,
)
from celerp.connectors.execution import AdmissionBusy, ExecutionBusy, ExecutionError, ExecutionRefused, LeaseLost
from celerp.connectors.first_sync import orders_start
from celerp.connectors.relay_token import ConnectorUpgradeRequired, ConnectRequired
from celerp.modules.boundary import ModuleBusy, ModuleRefused
from celerp.models.sync_run import SyncRun
from celerp.services.company_lock import lock_company

log = logging.getLogger(__name__)

_SYNC_METHODS = {entity: f"sync_{entity}" for entity in (*INBOUND_ENTITIES, *OUTBOUND_ENTITIES)}
CONNECTOR_RESET_ENTITY = "__connector_reset__"
# The message key for each reason an execution refuses that carries no message of its own.
_EXECUTION_REFUSAL_KEYS = {"direction_off": "connectors.fail_direction", "relay_unavailable": "error.relay_unreachable",
                           "not_connected": "error.connector_not_connected"}


def stop_reason(connector: ConnectorBase, exc: BaseException) -> str:
    """What a person reads about connector work that *exc* refused or stopped, with
    what to do next."""
    from ui.i18n import t

    service = connector.display_name
    if isinstance(exc, asyncio.CancelledError):
        return t("connectors.sync_interrupted", service=service)
    if isinstance(exc, LeaseLost):
        return t("connectors.sync_lease_lost", service=service)
    if isinstance(exc, (ExecutionBusy, AdmissionBusy)):
        return t("connectors.fail_busy")
    if isinstance(exc, ExecutionRefused):
        return _refusal_reason(exc, service)
    return t("connectors.sync_stopped" if isinstance(exc, ExecutionError) else "error.connector_sync_error",
             service=service, detail=str(exc) or type(exc).__name__)


def _refusal_reason(exc: ExecutionRefused, service: str) -> str:
    """Why the connection refused the work: the text the refusal carries, else its reason's."""
    from ui.i18n import t

    return exc.detail or t(_EXECUTION_REFUSAL_KEYS.get(exc.reason, "connectors.err_first_sync_needed"), service=service)


def implements(connector: ConnectorBase, entity: str) -> bool:
    """Whether the connector overrides the sync method for ``entity``."""
    method = _SYNC_METHODS.get(entity)
    if method is None:
        return False
    own = getattr(type(connector), method, None)
    return own is not None and own is not getattr(ConnectorBase, method, None)


def entity_direction(entity: str) -> SyncDirection:
    """The way one sync carries records: pulls are inbound, pushes outbound."""
    return SyncDirection.OUTBOUND if entity in OUTBOUND_ENTITIES else SyncDirection.INBOUND


def sync_plan(connector: ConnectorBase, directions: dict | None) -> list[str]:
    """The syncs these per-record directions run, shared by the first sync, manual,
    webhook and reconciliation paths: every pull first, then every push, each in
    the stable order of INBOUND_ENTITIES and OUTBOUND_ENTITIES."""
    return [
        entity for entity in (*INBOUND_ENTITIES, *OUTBOUND_ENTITIES)
        if entity_allowed(connector, entity, directions)
    ]


def _links_products(connector: ConnectorBase, entity: str, directions: dict,
                    first_sync: FirstSync | None) -> bool:
    """A first sync reads the platform's products to link the ones Celerp already has
    whenever products sync at all, even when they only go out."""
    return (
        first_sync is not None and entity == "products"
        and (directions or {}).get("products", SyncDirection.OFF.value) != SyncDirection.OFF.value
        and "first_sync" in inspect.signature(getattr(connector, _SYNC_METHODS[entity])).parameters
    )


async def run_connector_sync(
    connector: ConnectorBase,
    company_id,
    *,
    purpose: str,
    reconcile: bool = False,
    first_sync: FirstSync | None = None,
    resource: str | None = None,
) -> list[SyncResult]:
    """Run every entity the connection's directions sync, in one execution over their
    resources (joined when the caller already runs one). ``reconcile`` marks the
    daily reconciliation pass; ``first_sync`` the first sync, whose product pass
    also runs when products only go out; ``resource`` limits it to the syncs that
    write that resource (a rerun)."""
    from celerp.connectors.execution import plan_resources

    directions = await _directions(company_id, connector.name)
    plan = sync_plan(connector, directions)
    if "products" not in plan and _links_products(connector, "products", directions, first_sync):
        plan.insert(0, "products")
    full = set(plan)
    resources = sorted({_resource_of(entity) for entity in plan} | set(plan_resources(connector, directions)))
    if resource is not None:
        plan = [entity for entity in plan if _resource_of(entity) == resource]
        resources = [resource]
    results: list[SyncResult] = []
    started_at = datetime.now(timezone.utc)
    handled: set[str] = set()
    entered = False
    try:
        async with _sync_execution(connector, company_id, purpose, resources, plan) as ex:
            entered = True
            if any(entity in OUTBOUND_ENTITIES for entity in plan):
                await connector.before_outbound(ex.ctx)
            completed: dict[str, bool] = {}
            phases: dict[str, bool] = {}
            last_of = {_resource_of(entity): entity for entity in plan}
            dependencies = connector.outbound_dependencies
            # A dependency outside a resource-limited plan counts as completed when its own
            # latest run since the connection was made completed. One the directions leave
            # Off never runs (a map saved before validate_directions checked dependencies).
            outside = {dep for entity in plan for dep in dependencies.get(entity, ()) if dep not in plan and dep in full}
            if outside:
                completed.update(await _completed_since_reset(company_id, connector.name, outside))
            for entity in plan:
                phase = _resource_of(entity)
                if first_sync is not None and phase in first_sync.completed:
                    completed[entity] = True
                    handled.add(entity)
                    continue
                # An entity whose dependency did not complete does not run; the rest still do.
                waits_for = sorted(dep for dep in dependencies.get(entity, ()) if completed.get(dep) is not True)
                if waits_for:
                    completed[entity] = False
                    if off := [dep for dep in waits_for if dep not in full]:
                        # Only the person can end this, by sending the dependency or turning
                        # the entity off: a refusal, not work a retry can deliver, recorded on
                        # the entity's sync history so they see why it does not sync.
                        refused = SyncResult(entity=entity, direction=entity_direction(entity),
                                             errors=[dependency_message(connector, entity, off[0])], final=True)
                        await _record_refusal(company_id, connector.name, refused)
                        results.append(refused)
                    elif outside.intersection(waits_for):
                        # Nothing in this run answers for that dependency: the skip itself is
                        # incomplete work, so a rerun stays pending until the dependency completes.
                        results.append(SyncResult(entity=entity, direction=entity_direction(entity),
                                                  errors=[waits_message(connector, entity, waits_for)]))
                else:
                    result = await run_sync(connector, company_id, entity, purpose=purpose,
                                            reconcile=reconcile, first_sync=first_sync)
                    completed[entity] = result.ok
                    results.append(result)
                handled.add(entity)
                phases[phase] = phases.get(phase, True) and completed[entity]
                if first_sync is not None and last_of[phase] == entity:
                    await _record_phase(company_id, connector.name, phase, phases[phase])
    except (Exception, asyncio.CancelledError) as exc:
        # A stop part-way: the entity it broke and every entity not reached say why on
        # their own sync history; the ones that ran keep their own runs.
        if entered:
            await _record_stopped(company_id, connector.name, [e for e in plan if e not in handled],
                                  stop_reason(connector, exc), started_at)
        raise
    return results


async def _completed_since_reset(company_id, connector_name: str, entities) -> dict[str, bool]:
    """Whether each entity's latest run since the connection's last reset completed."""
    import sqlalchemy as sa

    from celerp.db import get_session_ctx

    latest = (sa.select(SyncRun.entity, SyncRun.status,
                        sa.func.row_number().over(partition_by=SyncRun.entity,
                                                  order_by=SyncRun.started_at.desc()).label("n"))
              .where(*_since_reset(str(company_id), connector_name), SyncRun.entity.in_(sorted(entities)))
              .subquery())
    async with get_session_ctx() as session:
        rows = (await session.execute(sa.select(latest.c.entity, latest.c.status).where(latest.c.n == 1))).all()
    return {entity: status == "success" for entity, status in rows}


async def _directions(company_id, connector_name: str) -> dict:
    """The connection's directions; an unconnected company has none (fail closed: the
    execution's guard refuses it)."""
    import sqlalchemy as sa

    from celerp.db import get_session_ctx
    from celerp.models.connector_config import ConnectorConfig

    async with get_session_ctx() as session:
        directions = await session.scalar(sa.select(ConnectorConfig.entity_directions).where(
            ConnectorConfig.company_id == str(company_id), ConnectorConfig.connector == connector_name))
    return dict(directions or {})


async def run_first_sync(connector: ConnectorBase, ctx: ConnectorContext) -> list[SyncResult]:
    """Run a connection's first sync, inside its first-sync execution, with the choices a
    person saved on its preview (ConnectorFirstSync). The items it creates join its
    import batch and the items it links its undo record as each is written, and each
    resource's outcome is saved as it ends, so an attempt after a stop runs only the
    resources that did not complete. The record becomes ``completed`` only when every
    resource completed (an import batch then still empty is removed), else ``failed``
    with the reason."""
    from celerp.connectors.execution import ExecutionRefused, _pace, plan_resources
    from celerp.db import get_session_ctx
    from celerp.models.connector_first_sync import ConnectorFirstSync

    key = (str(ctx.company_id), connector.name)
    async with get_session_ctx() as session:
        row = await _locked_first_sync(session, *key)
        if row is None or row.state not in ("starting", "running"):
            raise ExecutionRefused("first_sync_not_started")
        row.state = "running"
        row.error = None
        await session.flush()
        await _pace(session, ConnectorFirstSync.__tablename__, "clear", *_first_sync_key(*key))
        directions = dict(row.directions or {})
        resources = plan_resources(connector, directions)
        progress = dict(row.progress or {})
        completed = frozenset(r for r in resources if (progress.get(r) or {}).get("state") == "completed")
        row.progress = {r: progress[r] if r in completed else {"state": "running"} for r in resources}
        match, batch_id, operation = row.match or "keep", row.batch_id, row.operation_id
        reviewed = dict(row.reviewed or {})
        await session.commit()
    first_sync = FirstSync(match=match, create=entity_allowed(connector, "products", directions),
                           batch_id=batch_id, record=ExternalImportRecord(first_sync=key), operation=operation,
                           completed=completed, reviewed=reviewed)
    results = await run_connector_sync(connector, ctx.company_id, purpose="first_sync", first_sync=first_sync)

    async with get_session_ctx() as session:
        row = await _locked_first_sync(session, *key)
        if row is None:
            return results
        progress = dict(row.progress or {})
        row.progress = {r: progress.get(r) if (progress.get(r) or {}).get("state") == "completed"
                        else {"state": "failed"} for r in resources}
        done = all(row.progress[r]["state"] == "completed" for r in resources)
        row.state = "completed" if done else "failed"
        row.error = None if done else {
            "detail": "; ".join(e for f in results if not f.ok for e in (f.errors or [])[:1])}
        batch = await _first_sync_batch(session, row) if done else None
        if batch is not None and not batch.entity_ids:
            await session.delete(batch)
            row.batch_id = None
        await session.commit()
    return results


async def _record_phase(company_id, connector_name: str, resource: str, ok: bool) -> None:
    """Save how one resource of a running first sync ended, in a short transaction of its
    own, as the resource ends."""
    from celerp.db import get_session_ctx

    async with get_session_ctx() as session:
        row = await _locked_first_sync(session, str(company_id), connector_name)
        if row is not None and row.state == "running":
            row.progress = {**(row.progress or {}), resource: {"state": "completed" if ok else "failed"}}
        await session.commit()


async def execute_first_sync(company_id, connector_name: str, *, admission_wait: float | None = None) -> None:
    """Run a connection's started first sync to its end, in one execution over every
    resource it writes: the store's webhooks, then run_first_sync, with the choices saved
    when it started. The start and retry requests run it, and the execution sweeper runs a
    first sync no process holds. A failure the first sync did not record leaves it needing
    attention with the reason, as does a store that is not the one the company's records
    came from. An execution stopped before the work is paced by REFUSALS (_pace_first_sync)."""
    import sqlalchemy as sa

    from celerp import connectors
    from celerp.connectors.execution import WEBHOOKS, connector_execution, plan_resources
    from celerp.connectors.webhook_reconcile import reconcile_webhooks
    from celerp.db import get_session_ctx
    from celerp.models.connector_first_sync import ConnectorFirstSync

    connector = connectors.get(connector_name)
    async with get_session_ctx() as session:
        directions = await session.scalar(sa.select(ConnectorFirstSync.directions).where(
            ConnectorFirstSync.company_id == str(company_id), ConnectorFirstSync.connector == connector_name))
    resources = [*plan_resources(connector, directions or {}), WEBHOOKS]
    started = False
    try:
        async with connector_execution(company_id, connector, "first_sync", resources,
                                       admission_wait=admission_wait) as ex:
            started = True
            try:
                await reconcile_webhooks(ex)
                await run_first_sync(connector, ex.ctx)
            except Exception as exc:
                await fail_first_sync(company_id, connector_name, exc)
                raise
    except Exception as exc:
        if not started:
            await _pace_first_sync(company_id, connector_name, exc)
        raise


async def _pace_first_sync(company_id, connector_name: str, exc: Exception) -> None:
    """A started first sync that ``exc`` stopped before its work, paced by REFUSALS
    (execution._pacing): one only the person can clear, or no longer called for, needs
    attention with the reason; one whose cause can clear on its own waits its backoff with
    the reason shown, and the sweeper tries it again; a busy one is left as it was."""
    from celerp.connectors.execution import _pace, _pacing
    from celerp.db import get_session_ctx
    from celerp.models.connector_first_sync import ConnectorFirstSync

    pacing = _pacing(exc)
    if pacing is None:
        return
    if pacing != "retry":
        await fail_first_sync(company_id, connector_name, exc)
        return
    async with get_session_ctx() as session:
        row = await _locked_first_sync(session, str(company_id), connector_name)
        if row is not None and row.state in ("starting", "running"):
            row.error = {"detail": str(exc)}
            await session.flush()
            await _pace(session, ConnectorFirstSync.__tablename__, "retry", *_first_sync_key(company_id, connector_name))
        await session.commit()


def _first_sync_key(company_id, connector_name: str) -> tuple:
    from celerp.models.connector_first_sync import ConnectorFirstSync

    return ConnectorFirstSync.company_id == str(company_id), ConnectorFirstSync.connector == connector_name


async def retry_first_sync(session, company_id, connector_name: str) -> None:
    """Start a failed first sync, or one waiting to be tried again, now, in the caller's
    transaction: it goes back to starting with its reason and wait cleared, keeping its
    import batch, choices, order cutoff, the resources it completed and what it recorded.
    ValueError when it has neither failed nor is waiting."""
    from celerp.connectors.execution import _pace
    from celerp.models.connector_first_sync import ConnectorFirstSync

    row = await _locked_first_sync(session, str(company_id), connector_name)
    if row is None or not (row.state == "failed" or row.next_attempt_at is not None):
        raise ValueError(f"The first sync of {connector_name} has not failed")
    row.state = "starting"
    row.error = None
    await session.flush()
    await _pace(session, ConnectorFirstSync.__tablename__, "clear", *_first_sync_key(company_id, connector_name))


async def _first_sync_batch(session, row):
    """The import batch of a first sync whose record the caller holds, locked; None
    when it has none."""
    from celerp.models.import_batch import ImportBatch

    if row.batch_id is None:
        return None
    return await session.get(ImportBatch, uuid.UUID(row.batch_id), with_for_update=True)


async def _locked_first_sync(session, company_id: str, connector_name: str):
    """A connection's first-sync record under its company's lock, taken first as every
    writer of the company's connector rows does; None when it is gone."""
    from celerp.models.connector_first_sync import ConnectorFirstSync

    await lock_company(session, uuid.UUID(company_id))
    return await session.get(ConnectorFirstSync, (company_id, connector_name), with_for_update=True,
                             populate_existing=True)


def _resource_of(entity) -> str:
    from celerp.connectors.execution import execution_resource

    return execution_resource("entity", getattr(entity, "value", entity))


async def fail_first_sync(company_id, connector_name: str, exc: BaseException) -> None:
    """Record that a connection's first sync stopped on ``exc``: it needs attention,
    with the store's reason (a locale key for a key the store will not let write, the
    store's own text otherwise)."""
    import httpx

    from celerp.db import get_session_ctx

    from celerp.connectors.execution import _pace
    from celerp.models.connector_first_sync import ConnectorFirstSync

    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    reason = {"key": "connectors.err_read_only_key"} if status in (401, 403) else {"detail": str(exc)}
    async with get_session_ctx() as session:
        row = await _locked_first_sync(session, str(company_id), connector_name)
        if row is not None and row.state in ("starting", "running"):
            row.state = "failed"
            row.error = reason
            await session.flush()
            await _pace(session, ConnectorFirstSync.__tablename__, "clear", *_first_sync_key(company_id, connector_name))
        await session.commit()


def _since_reset(company_id: str, connector: str):
    """Conditions selecting this connector's runs since its last reset: a
    disconnect or reconnect starts the history over."""
    import sqlalchemy as sa

    reset_at = (
        sa.select(sa.func.max(SyncRun.started_at))
        .where(
            SyncRun.company_id == company_id,
            SyncRun.connector == connector,
            SyncRun.entity == CONNECTOR_RESET_ENTITY,
        )
        .scalar_subquery()
    )
    return [
        SyncRun.company_id == company_id,
        SyncRun.connector == connector,
        sa.or_(reset_at.is_(None), SyncRun.started_at > reset_at),
    ]


async def _last_success_watermark(company_id: str, connector: str, entity: str):
    """The start time of the most recent FULLY successful sync for this
    (company, connector, entity), used as the incremental `since`. Returns None on
    the first sync or if it can't be read, which means a full pull.

    Only fully-successful runs advance the cursor: a partial run left some records
    errored, so the next run must re-pull from the last good point to retry them
    rather than skipping past them."""
    import sqlalchemy as sa

    from celerp.db import get_session_ctx

    try:
        async with get_session_ctx() as session:
            return await session.scalar(
                sa.select(sa.func.max(SyncRun.started_at)).where(
                    *_since_reset(company_id, connector),
                    SyncRun.entity == entity,
                    SyncRun.status == "success",
                )
            )
    except Exception as exc:
        # A read failure degrades to a full re-pull (safe, dup-safe via idempotency
        # keys) — but say so rather than silently widening every sync.
        log.warning("Could not read sync watermark for %s.%s: %s — full pull", connector, entity, exc)
        return None


async def _attention_run(
    session, company_id: str, connector: str, entity: str, *, for_update: bool = False
):
    """The run holding the current attention list for one entity: the latest
    finished run since the last reset whose sync returned a list. A run that
    stopped before its sync produced one (a failed fetch, a guard, a crash)
    records none, so it never replaces the list. Locking it takes the company
    first (lock order: companies before sync_runs)."""
    import sqlalchemy as sa

    if for_update:
        await lock_company(session, company_id)
    query = (
        sa.select(SyncRun)
        .where(
            *_since_reset(company_id, connector),
            SyncRun.entity == entity,
            SyncRun.finished_at.is_not(None),
            SyncRun.attention_json.is_not(None),
        )
        .order_by(SyncRun.started_at.desc(), SyncRun.id.desc())
        .limit(1)
    )
    return await session.scalar(query.with_for_update() if for_update else query)


async def attention_entries(
    company_id: str, connector: str, entity: str | None = None
) -> list[dict]:
    """Records still waiting on a person, for one entity or (entity None) the
    whole connector, where each entry also names its ``entity``. Read errors
    propagate: a sync that cannot read the list must fail rather than start an
    empty one."""
    import sqlalchemy as sa

    from celerp.db import get_session_ctx

    async with get_session_ctx() as session:
        entities = [entity] if entity is not None else (await session.scalars(
            sa.select(SyncRun.entity).distinct().where(
                *_since_reset(company_id, connector),
                SyncRun.attention_json.is_not(None),
            )
        )).all()
        entries: list[dict] = []
        for name in entities:
            run = await _attention_run(session, company_id, connector, name)
            if run is not None:
                entries.extend(run.attention if entity is not None
                               else [{**e, "entity": name} for e in run.attention])
        return entries


async def update_attention_entry(
    session, company_id: str, connector: str, entity: str, record_id: str, update
) -> dict | None:
    """Apply ``update`` to one entry of the current attention list and save the
    list in the caller's transaction. Returns the updated entry, or None when
    the record is not on the list. ``update`` may raise to refuse the change."""
    run = await _attention_run(session, company_id, connector, entity, for_update=True)
    if run is None:
        return None
    entries = run.attention
    entry = next((e for e in entries if str(e.get("id")) == str(record_id)), None)
    if entry is None:
        return None
    update(entry)
    run.attention_json = dump_json(entries)
    return entry


async def remove_attention_entry(
    session, company_id: str, connector: str, entity: str, record_id: str
) -> dict | None:
    """Take one entry off the current attention list in the caller's transaction and
    return it, or None when the record is not on the list."""
    run = await _attention_run(session, company_id, connector, entity, for_update=True)
    if run is None:
        return None
    entries = run.attention
    entry = next((e for e in entries if str(e.get("id")) == str(record_id)), None)
    if entry is None:
        return None
    run.attention_json = dump_json([e for e in entries if e is not entry])
    return entry


async def _begin_run(company_id: str, connector: str, entity: str, direction_str: str, started_at,
                     refused: list[str] | None = None):
    """Insert an in-progress SyncRun (status=running, finished_at=None) so the UI can
    observe an active sync, and return its id; with ``refused`` (its reasons), a run
    already finished as failed. The execution's lease is the concurrency guard; this
    row is only the record."""
    from celerp.db import get_session_ctx

    async with get_session_ctx() as session:
        await lock_company(session, uuid.UUID(str(company_id)))
        run = SyncRun(
            company_id=company_id, connector=connector, entity=entity,
            direction=direction_str, started_at=started_at, finished_at=started_at if refused else None,
            created_count=0, updated_count=0, skipped_count=0,
            errors_json=dump_json(refused) if refused else None, status="failed" if refused else "running",
        )
        session.add(run)
        await session.commit()
        return run.id


async def _end_runs(session, where, status: str, errors: list[str] | None, finished_at,
                   result: SyncResult | None = None) -> None:
    """The one writer that ends a run: every way a run ends (its holder finishing or
    stopping, the next sync taking over a lease its holder lost, the sweeper finding a run
    no live lease holds) writes its status and end here. ``result`` carries the counts
    and direction its holder measured."""
    import sqlalchemy as sa

    values = {"status": status, "finished_at": finished_at, "errors_json": dump_json(errors) if errors else None}
    if result is not None:
        values.update(
            direction=result.direction.value if hasattr(result.direction, "value") else str(result.direction),
            created_count=result.created, updated_count=result.updated, skipped_count=result.skipped,
            attention_json=dump_json(result.attention) if result.attention is not None else None)
    await session.execute(sa.update(SyncRun).where(*where).values(**values))


async def _finish_run(run_id, company_id, result: SyncResult, finished_at, status: str) -> None:
    """End the holder's own run with its outcome, written after a lost lease too so no
    run stays shown as running."""
    from celerp.connectors.execution import unfenced_record
    from celerp.db import get_session_ctx

    try:
        with unfenced_record():
            async with get_session_ctx() as session:
                await lock_company(session, uuid.UUID(str(company_id)))
                await _end_runs(session, [SyncRun.id == run_id], status, result.errors, finished_at, result)
                await session.commit()
    except Exception as exc:
        log.warning("Failed to record SyncRun: %s", exc)


async def end_orphaned_runs(session, *, company_id=None, connector: str | None = None,
                            resources: list[str] | None = None) -> None:
    """End as interrupted every run still shown running that no live holder owns: a
    run is running only while a live holder owns its resource's execution lease. With
    ``resources`` the caller has just taken their lease for ``connector`` of
    ``company_id``, so no run of them has a live holder. Without, a run ends once no
    unexpired lease holds its resource (the sweeper, so a run left by a process that
    stopped ends within the lease's TTL of the app starting again)."""
    import sqlalchemy as sa

    from celerp.connectors.registry import service_name
    from ui.i18n import t

    where = [SyncRun.finished_at.is_(None)]
    if company_id is not None:
        where += [SyncRun.company_id == str(company_id), SyncRun.connector == connector]
    runs = (await session.execute(sa.select(SyncRun.id, SyncRun.company_id, SyncRun.connector, SyncRun.entity)
                                  .where(*where))).all()
    if resources is not None:
        held = {(str(company_id), connector, resource) for resource in resources}
        ended = [run for run in runs if (run.company_id, run.connector, _resource_of(run.entity)) in held]
    else:
        live = {(str(c), k, r) for c, k, r in (await session.execute(sa.text(
            "SELECT company_id, connector, resource FROM connector_execution_heartbeats "
            "WHERE holder IS NOT NULL AND expires_at > now()"))).all()}
        ended = [run for run in runs if (run.company_id, run.connector, _resource_of(run.entity)) not in live]
    by_connector: dict[str, list[int]] = {}
    for run in ended:
        by_connector.setdefault(run.connector, []).append(run.id)
    for name, ids in sorted(by_connector.items()):
        log.warning("%s sync runs %s had no live holder: ended as interrupted", name, ids)
        await _end_runs(session, [SyncRun.id.in_(ids), SyncRun.finished_at.is_(None)], "failed",
                        [t("connectors.sync_app_stopped", service=service_name(name))], datetime.now(timezone.utc))


async def record_refused_run(company_id, connector_name: str, entity: str, exc: Exception) -> None:
    """Record on the store's sync history a run of *entity* that *exc* refused before
    anything was fetched or changed, in the refusal's own words."""
    await _record_refusal(company_id, connector_name, SyncResult(
        entity=entity, direction=entity_direction(entity), errors=[str(exc)], busy=isinstance(exc, ModuleBusy),
        final=not isinstance(exc, ModuleBusy)))


async def record_plan_refused(connector: ConnectorBase, company_id, reason: str, since: datetime) -> None:
    """Record *reason* on the sync history of every entity the connection's directions
    sync that has no run since *since* (the whole sync started then), so a person who
    started it in the background sees why each entity it did not run did not run."""
    await _record_stopped(company_id, connector.name, sync_plan(connector, await _directions(company_id, connector.name)),
                          reason, since)


async def _record_stopped(company_id, connector_name: str, entities: list[str], reason: str, since: datetime) -> None:
    """Record *reason* as a failed run of each of *entities* with no run since *since*:
    the ones a sync started then never ran. Written after a lost lease too; a failure to
    write is logged, so the stop itself reaches the caller."""
    import sqlalchemy as sa

    from celerp.connectors.execution import unfenced_record
    from celerp.db import get_session_ctx

    try:
        with unfenced_record():
            async with get_session_ctx() as session:
                ran = set((await session.scalars(sa.select(SyncRun.entity).where(
                    SyncRun.company_id == str(company_id), SyncRun.connector == connector_name,
                    SyncRun.started_at >= since, SyncRun.entity.in_(entities)))).all())
            for entity in entities:
                if entity not in ran:
                    await _record_refusal(company_id, connector_name, SyncResult(
                        entity=entity, direction=entity_direction(entity), errors=[reason], final=True))
    except Exception as exc:
        log.warning("Failed to record the stopped %s sync: %s", connector_name, exc)


async def _record_refusal(company_id, connector_name: str, result: SyncResult) -> None:
    """Record a refused run (``result``, with its reason) on the entity's sync history,
    finished in the one write."""
    await _begin_run(str(company_id), connector_name, result.entity, result.direction.value,
                     datetime.now(timezone.utc), refused=result.errors)


@contextlib.asynccontextmanager
async def _sync_execution(connector, company_id, purpose: str, resources: list[str], entities: list[str]):
    """The execution a sync runs in. When the store is not the one the company's records
    came from, the refusal is recorded on each entity's sync history in the store check's
    own words, so the person sees why, and reaches the caller."""
    from celerp.connectors.execution import STORE_REFUSALS, ExecutionRefused, connector_execution

    try:
        async with connector_execution(company_id, connector, purpose, resources) as ex:
            yield ex
    except ExecutionRefused as exc:
        if exc.reason in STORE_REFUSALS:
            for entity in entities:
                await record_refused_run(company_id, connector.name, entity, exc)
        raise


async def run_sync(
    connector: ConnectorBase,
    company_id,
    entity: str,
    *,
    purpose: str,
    since: datetime | None = None,
    use_watermark: bool = True,
    reconcile: bool = False,
    first_sync: FirstSync | None = None,
) -> SyncResult:
    """Run one connector entity sync in an execution over its resource (joined when
    the caller already runs one). ``reconcile`` reaches sync methods that take it:
    the connector decides what its reconciliation pass checks beyond the
    incremental pull. ExecutionError subclasses reach the caller."""
    import sqlalchemy as sa

    from celerp.connectors.execution import ExecutionError
    from celerp.db import get_session_ctx
    from celerp.models.connector_config import ConnectorConfig

    method_name = _SYNC_METHODS.get(entity)
    if method_name is None:
        raise ValueError(f"Unknown entity: {entity}")

    sync_method = getattr(connector, method_name, None)
    if sync_method is None:
        raise ValueError(f"{connector.name} has no method {method_name}")

    company_id = str(company_id)
    effective_direction = entity_direction(entity)
    async with _sync_execution(connector, company_id, purpose, [_resource_of(entity)], [entity]) as ex:
        started_at = datetime.now(timezone.utc)
        run_id = await _begin_run(company_id, connector.name, entity, effective_direction.value, started_at)
        try:
            async with get_session_ctx() as session:
                config = await session.scalar(sa.select(ConnectorConfig).where(
                    ConnectorConfig.company_id == company_id, ConnectorConfig.connector == connector.name))
                directions = dict(config.entity_directions or {})
                orders_from = config.orders_from and await orders_start(session, company_id, config.orders_from)
            if not (entity_allowed(connector, entity, directions)
                    or _links_products(connector, entity, directions, first_sync)):
                try:
                    entity_enum = SyncEntity(entity)
                except ValueError:
                    entity_enum = entity
                result = SyncResult(
                    entity=entity_enum,
                    direction=effective_direction,
                    errors=[f"{entity} sync blocked by direction setting"],
                    final=True,
                )
            else:
                if since is None and entity not in OUTBOUND_ENTITIES and use_watermark:
                    since = await _last_success_watermark(company_id, connector.name, entity)
                if entity in OUTBOUND_ENTITIES:
                    result = await sync_method(ex.ctx)
                else:
                    accepts = inspect.signature(sync_method).parameters
                    options: dict = {}
                    if "attention" in accepts:
                        options["attention"] = await attention_entries(company_id, connector.name, entity)
                    if reconcile and "reconcile" in accepts:
                        options["reconcile"] = True
                    if "orders_from" in accepts:
                        options["orders_from"] = orders_from
                    if first_sync is not None and "first_sync" in accepts:
                        options["first_sync"] = first_sync
                    result = await sync_method(ex.ctx, since=since, **options)
        except (ExecutionError, asyncio.CancelledError) as exc:
            # The run stops here: its row says why, never left running.
            await _finish_run(run_id, company_id, SyncResult(
                entity=entity, direction=effective_direction, errors=[stop_reason(connector, exc)]),
                datetime.now(timezone.utc), "failed")
            raise
        except (ConnectorUpgradeRequired, ConnectRequired, ModuleRefused) as exc:
            result = SyncResult(entity=entity, direction=effective_direction, errors=[str(exc)],
                                busy=isinstance(exc, ModuleBusy), final=not isinstance(exc, ModuleBusy))
        except NotImplementedError:
            result = SyncResult(
                entity=entity,
                direction=effective_direction,
                errors=[f"{connector.name} does not support {entity} sync"],
                final=True,
            )
        except Exception as exc:
            result = SyncResult(
                entity=entity,
                direction=effective_direction,
                errors=[f"Unexpected error: {exc}"],
            )

        finished_at = datetime.now(timezone.utc)

        if result.errors and result.created == 0 and result.updated == 0:
            status = "failed"
        elif result.errors:
            status = "partial"
        else:
            status = "success"

        await _finish_run(run_id, company_id, result, finished_at, status)

        log.info(
            "sync_run %s.%s company=%s status=%s created=%d updated=%d skipped=%d errors=%d",
            connector.name,
            entity,
            company_id,
            status,
            result.created,
            result.updated,
            result.skipped,
            len(result.errors or []),
        )

        return result
