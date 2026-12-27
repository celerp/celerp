# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Connector configuration ownership."""
from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager

import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.config import ensure_instance_id
from celerp.models.company import Company
from celerp.models.connector_config import ConnectorConfig
from celerp.services.company_lock import lock_company, note, noted
from ui.i18n import t

log = logging.getLogger(__name__)


class ConnectorOwnershipError(RuntimeError):
    """Connector configuration is unavailable for this company."""


class ConnectorOwnershipAmbiguousError(ConnectorOwnershipError):
    """Connector ownership is inconsistent."""


class ConnectorBusyError(ConnectorOwnershipError):
    """Ownership cannot change while connector work holds the shared fence."""


class ConnectorStoreChangedError(ConnectorOwnershipError):
    """The store differs from the one this company's imported records came from."""


class ConnectorStoreReplacedError(RuntimeError):
    """Another store was linked in the store's own admin: the connection starts over with it."""


class ConnectorStoreUncheckedError(ConnectorStoreChangedError):
    """The store could not be asked whether it holds this company's imported records, or
    they changed while it was asked: a later check can still prove it."""


# Connectors that publish catalog products, and so carry an item's external links.
PRODUCT_CHANNEL_PLATFORMS = ("shopify", "woocommerce")
# Connecting one of them, or choosing which items sync with it, writes links on
# Inventory's items (boundary.needs_modules_for).
PRODUCT_CHANNEL_MODULES = {platform: ("celerp-inventory",) for platform in PRODUCT_CHANNEL_PLATFORMS}

# Bounded wait for the exclusive ownership fence. Syncs and webhooks hold the
# fence shared for as long as their remote calls take; an ownership change
# waits this long behind them, then reports busy instead of stalling a request.
OWNER_LOCK_TIMEOUT_MS = 5000
_LOCK_NOT_AVAILABLE = "55P03"


def _service(connector: str) -> str:
    from celerp.connectors.registry import service_name
    return service_name(connector)


def _resolve_connector_owner(
    rows: list[ConnectorConfig], company_id
) -> ConnectorConfig | None:
    """Resolve one configured owner."""
    company_id = str(company_id)
    legacy_id = ensure_instance_id()
    legacy = [row for row in rows if str(row.company_id) == legacy_id]
    owners = {
        str(row.company_id)
        for row in rows
        if str(row.company_id) != legacy_id
    }
    service = _service(rows[0].connector) if rows else ""
    if len(owners) > 1 or (legacy and owners):
        raise ConnectorOwnershipAmbiguousError(t("error.connector_multi_company", service=service))
    if owners:
        owner_id = next(iter(owners))
        if owner_id != company_id:
            raise ConnectorOwnershipError(t("error.connector_not_here", service=service))
        return next(row for row in rows if str(row.company_id) == company_id)
    if legacy:
        raise ConnectorOwnershipAmbiguousError(t("error.connector_multi_company", service=service))
    return None


# Proofs of the fences a transaction holds (company_lock.note), so work that relies on
# one can check it is held instead of taking it out of order.
_FENCE = "connector-fence"
_MAINTENANCE = "connector-maintenance"


def holds_connector_fence(session: AsyncSession, connector: str) -> bool:
    """Whether this transaction holds the connector's ownership fence, or excludes all
    connector work (lock_connector_maintenance)."""
    fences = noted(session, _FENCE)
    return _MAINTENANCE in fences or f"connector-owner:{connector}" in fences


async def lock_connector_runtime(session: AsyncSession) -> None:
    """Join the shared connector-runtime fence for this transaction."""
    if session.get_bind().dialect.name != "sqlite":
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock_shared(hashtextextended(:k, 0))"),
            {"k": "connector-runtime"},
        )
    note(session, _FENCE, "connector-runtime")


async def lock_connector_maintenance(session: AsyncSession) -> None:
    """Wait for connector work to finish and exclude new work."""
    if session.get_bind().dialect.name != "sqlite":
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": "connector-runtime"},
        )
    note(session, _FENCE, _MAINTENANCE)


@asynccontextmanager
async def connector_maintenance_guard():
    """Exclude connector work across a multi-transaction maintenance operation.

    The lock is session level, held on an autocommit connection of its own with no
    transaction open: the operation runs schema upgrades, and an index built CONCURRENTLY
    waits for every open transaction to end, this one included."""
    from celerp.db import lifecycle_engine

    async with lifecycle_engine.connect() as conn:
        if conn.dialect.name == "sqlite":
            yield
            return
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        await conn.execute(
            sa.text("SELECT pg_advisory_lock(hashtextextended(:k, 0))"),
            {"k": "connector-runtime"},
        )
        try:
            yield
        finally:
            await conn.execute(
                sa.text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))"),
                {"k": "connector-runtime"},
            )


async def _lock_active_company(
    session: AsyncSession, company_id, connector: str, *, for_update: bool = True
) -> Company:
    try:
        cid = uuid.UUID(str(company_id))
    except (TypeError, ValueError) as exc:
        raise ConnectorOwnershipError(
            t("error.connector_company_invalid", service=_service(connector))
        ) from exc
    if for_update:
        await lock_company(session, cid)
    company = await session.get(Company, cid, populate_existing=True)
    if company is None or not company.is_active:
        raise ConnectorOwnershipError(
            t("error.connector_company_inactive", service=_service(connector))
        )
    return company


async def _connector_rows(session: AsyncSession, connector: str) -> list[ConnectorConfig]:
    """Every company's row of ``connector``, read without a row lock: which company holds it
    changes only under the exclusive connector-owner fence (or a company's own deactivation,
    under its company lock), so a caller locks only the rows it writes (``_locked_row``)."""
    query = sa.select(ConnectorConfig).where(ConnectorConfig.connector == connector)
    return list((await session.execute(query)).scalars().all())


async def _locked_row(session: AsyncSession, owner: str, connector: str) -> ConnectorConfig | None:
    """The row of ``connector`` keyed by ``owner`` (a company the caller holds the lock of,
    or the instance id of a legacy row, which is no company's), FOR UPDATE, named by its key."""
    return await session.scalar(sa.select(ConnectorConfig).where(
        ConnectorConfig.company_id == str(owner), ConnectorConfig.connector == connector,
    ).with_for_update().execution_options(populate_existing=True))


async def lock_connection_row(session: AsyncSession, company_id, connector: str) -> ConnectorConfig | None:
    """The one way to take a company's connection row for a write: the company's lock first,
    as every writer of the company's connector rows takes it, then the row FOR UPDATE. None
    when the company or the row is gone."""
    if not await lock_company(session, uuid.UUID(str(company_id))):
        return None
    return await _locked_row(session, str(company_id), connector)


async def lock_connector_key(
    session: AsyncSession, connector: str, *, exclusive: bool = False
) -> None:
    """Join the per-connector ownership fence for this transaction.

    Connector work (syncs, webhooks, outbound pushes, settings) holds the fence
    SHARED, so it runs concurrently and only excludes ownership changes.
    Connecting and disconnecting hold it EXCLUSIVE behind a bounded wait
    and raise ConnectorBusyError when work is still running."""
    await lock_connector_runtime(session)
    if session.get_bind().dialect.name != "sqlite":
        await _take_connector_key(session, connector, exclusive)
    note(session, _FENCE, f"connector-owner:{connector}")


async def _take_connector_key(session: AsyncSession, connector: str, exclusive: bool) -> None:
    key = {"k": f"connector-owner:{connector}"}
    if not exclusive:
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock_shared(hashtextextended(:k, 0))"), key
        )
        return
    await session.execute(sa.text(f"SET LOCAL lock_timeout = '{OWNER_LOCK_TIMEOUT_MS}ms'"))
    try:
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), key
        )
    except DBAPIError as exc:
        from celerp.db import sqlstate
        if sqlstate(exc) == _LOCK_NOT_AVAILABLE:
            raise ConnectorBusyError(t("error.connector_busy_changing", service=_service(connector))) from exc
        raise
    await session.execute(sa.text("SET LOCAL lock_timeout = DEFAULT"))


async def lock_connector_operation(
    session: AsyncSession,
    company_id,
    connector: str,
    *,
    require_owner: bool = False,
    exclusive: bool = False,
) -> ConnectorConfig | None:
    """Resolve the current company's connector row behind the ownership fence.

    Shared (default) for connector work; exclusive for callers that go on to
    change ownership in the same transaction."""
    from celerp.connectors.sync_runner import CONNECTOR_RESET_ENTITY
    from celerp.models.sync_run import SyncRun

    company_id = str(company_id)
    await lock_connector_key(session, connector, exclusive=exclusive)
    await _lock_active_company(session, company_id, connector, for_update=exclusive)
    current = _resolve_connector_owner(await _connector_rows(session, connector), company_id)
    if current is not None:
        return await _locked_row(session, company_id, connector) if exclusive else current
    if require_owner:
        raise ConnectorOwnershipError(t("error.connector_not_here", service=_service(connector)))
    reset_at = await session.scalar(
        sa.select(sa.func.max(SyncRun.started_at)).where(
            SyncRun.company_id == company_id,
            SyncRun.connector == connector,
            SyncRun.entity == CONNECTOR_RESET_ENTITY,
        )
    )
    if reset_at is not None:
        raise ConnectorOwnershipError(t("error.connector_not_here", service=_service(connector)))
    return None


async def claim_connector_ownership(
    session: AsyncSession,
    company_id,
    connector: str,
    *,
    create: bool = True,
    default_sync_frequency: str | None = None,
    report_created: bool = False,
):
    """Connect one connector to one company."""
    company_id = str(company_id)
    legacy_id = ensure_instance_id()
    await lock_connector_key(session, connector, exclusive=True)
    company = await _lock_active_company(session, company_id, connector)
    others = {
        str(row.company_id)
        for row in await _connector_rows(session, connector)
        if str(row.company_id) not in {company_id, legacy_id}
    }
    if others:
        raise ConnectorOwnershipError(t("error.connector_other_company", service=_service(connector)))

    # Two keys of one class, taken in key order as every multi-key take is.
    locked = {o: await _locked_row(session, o, connector) for o in sorted({company_id, legacy_id})}
    current = locked[company_id]
    legacy = locked[legacy_id] if legacy_id != company_id else None
    if current is not None and legacy is not None and current is not legacy:
        if (
            current.webhook_secret
            and legacy.webhook_secret
            and current.webhook_secret != legacy.webhook_secret
        ):
            raise ConnectorOwnershipError(t("error.connector_legacy_conflict", service=_service(connector)))
        current.webhook_hooks = {**legacy.webhook_hooks, **current.webhook_hooks}
        if not current.webhook_secret:
            current.webhook_secret = legacy.webhook_secret
        if (
            legacy.last_daily_sync_at is not None
            and (
                current.last_daily_sync_at is None
                or legacy.last_daily_sync_at > current.last_daily_sync_at
            )
        ):
            current.last_daily_sync_at = legacy.last_daily_sync_at
        await session.delete(legacy)
    elif current is None and legacy is not None:
        legacy.company_id = company_id
        current = legacy

    created = current is None and legacy is None and create
    if current is None and create:
        from celerp.connectors.base import restored_directions
        from celerp.connectors.registry import get as get_connector

        # A company restored from a backup starts with nothing pushed outward
        # until its owner turns outbound sync on for this connector.
        current = ConnectorConfig(
            company_id=company_id,
            connector=connector,
            **(
                {"sync_frequency": default_sync_frequency}
                if default_sync_frequency is not None else {}
            ),
            **(
                {"entity_directions": restored_directions(get_connector(connector))}
                if (company.settings or {}).get("restored_backup") else {}
            ),
        )
        session.add(current)

    if current is not None:
        await session.flush()
        await _ensure_first_sync(session, company_id, legacy_id, connector, current)
    return (current, created) if report_created else current


async def _ensure_first_sync(session: AsyncSession, company_id: str, legacy_id: str, connector: str, config) -> None:
    """Give the connection its first-sync record: the legacy one when it was adopted,
    else a new one, ``pending`` until a person reviews it for stores and ``completed``
    for connectors that import without a review."""
    from celerp.connectors.execution import plan_resources
    from celerp.connectors.registry import get as get_connector
    from celerp.models.connector_first_sync import ConnectorFirstSync

    async def _record(owner: str):
        return await session.scalar(sa.select(ConnectorFirstSync).where(
            ConnectorFirstSync.connector == connector, ConnectorFirstSync.company_id == owner,
        ).with_for_update())

    records = {o: await _record(o) for o in sorted({company_id, legacy_id})}
    current = records[company_id]
    legacy = records[legacy_id] if legacy_id != company_id else None
    if legacy is not None and legacy_id != company_id:
        if current is None:
            legacy.company_id = company_id
            current = legacy
        else:
            await session.delete(legacy)
    if current is None:
        spec = get_connector(connector)
        if spec.reviewed_first_sync:
            current = ConnectorFirstSync(company_id=company_id, connector=connector, state="pending", progress={})
        else:
            current = ConnectorFirstSync(
                company_id=company_id, connector=connector, state="completed",
                progress={r: {"state": "completed"} for r in plan_resources(spec, config.entity_directions)},
            )
        session.add(current)
    await session.flush()
    await session.refresh(config, ["first_sync"])


OWNERSHIP_OWNED = "owned"
OWNERSHIP_NONE = "none"
OWNERSHIP_OTHER = "other"
OWNERSHIP_AMBIGUOUS = "ambiguous"
# Set up before companies had their own connectors and not yet assigned to one.
OWNERSHIP_UNASSIGNED = "unassigned"


def _unassigned_only(rows: list[ConnectorConfig]) -> bool:
    legacy_id = ensure_instance_id()
    return bool(rows) and all(str(row.company_id) == legacy_id for row in rows)


async def connector_ownership_state(
    session: AsyncSession, company_id, connector: str
) -> str:
    """Unlocked read of where this connector's configuration stands for one
    company: owned, none, other (another company uses it), ambiguous
    (linked to more than one company) or unassigned (set up before companies
    had their own connectors)."""
    rows = await _connector_rows(session, connector)
    if _unassigned_only(rows):
        return OWNERSHIP_UNASSIGNED
    try:
        current = _resolve_connector_owner(rows, company_id)
    except ConnectorOwnershipAmbiguousError:
        return OWNERSHIP_AMBIGUOUS
    except ConnectorOwnershipError:
        return OWNERSHIP_OTHER
    return OWNERSHIP_OWNED if current is not None else OWNERSHIP_NONE


async def connected_connector_platforms(
    session: AsyncSession, company_id, candidates=PRODUCT_CHANNEL_PLATFORMS
) -> set[str]:
    """The candidate connectors this company currently owns."""
    try:
        return {
            connector
            for connector in candidates
            if await connector_ownership_state(session, company_id, connector)
            == OWNERSHIP_OWNED
        }
    except DBAPIError as exc:
        raise ConnectorOwnershipError(t("error.connector_unreadable")) from exc


async def connector_owned_by_company(
    session: AsyncSession, company_id, connector: str
) -> bool:
    """Check whether a connector configuration belongs to this company."""
    company = await session.get(Company, uuid.UUID(str(company_id)))
    if company is None or not company.is_active:
        return False
    return await connector_ownership_state(session, company_id, connector) == OWNERSHIP_OWNED


RESET_STATUS_DISCONNECTED = "reset"
RESET_STATUS_DEACTIVATED = "deactivated"
# Disconnected although removing the store's webhooks was not confirmed.
RESET_STATUS_FORCED = "forced"


async def company_has_connector_claim(
    session: AsyncSession, company_id, connector: str
) -> bool:
    """Whether this company holds its own configuration row for the connector."""
    return await session.scalar(
        sa.select(sa.exists().where(
            ConnectorConfig.connector == connector,
            ConnectorConfig.company_id == str(company_id),
        ))
    ) is True


async def connectors_awaiting_reconnect(session: AsyncSession, company_id) -> list[str]:
    """Connectors whose latest reset for this company came from a deactivation
    and that have not been reconnected since."""
    from celerp.connectors.sync_runner import CONNECTOR_RESET_ENTITY
    from celerp.models.sync_run import SyncRun

    company_id = str(company_id)
    latest = (
        sa.select(SyncRun.connector, sa.func.max(SyncRun.started_at).label("started_at"))
        .where(
            SyncRun.company_id == company_id,
            SyncRun.entity == CONNECTOR_RESET_ENTITY,
        )
        .group_by(SyncRun.connector)
        .subquery()
    )
    rows = await session.execute(
        sa.select(SyncRun.connector)
        .join(latest, sa.and_(
            SyncRun.connector == latest.c.connector,
            SyncRun.started_at == latest.c.started_at,
        ))
        .where(
            SyncRun.company_id == company_id,
            SyncRun.entity == CONNECTOR_RESET_ENTITY,
            SyncRun.status == RESET_STATUS_DEACTIVATED,
            sa.not_(sa.exists().where(
                ConnectorConfig.connector == SyncRun.connector,
                ConnectorConfig.company_id == company_id,
            )),
        )
        .order_by(SyncRun.connector)
    )
    return sorted({row[0] for row in rows})


def record_connector_reset(
    session: AsyncSession, company_id, connector: str, *,
    status: str = RESET_STATUS_DISCONNECTED,
) -> None:
    """Fence config-less work until this connector is explicitly reconnected.
    The status records why: an explicit disconnect, a forced one, or a company
    deactivation."""
    from datetime import datetime, timezone

    from celerp.connectors.sync_runner import CONNECTOR_RESET_ENTITY
    from celerp.models.sync_run import SyncRun

    now = datetime.now(timezone.utc)
    session.add(SyncRun(
        company_id=str(company_id),
        connector=connector,
        entity=CONNECTOR_RESET_ENTITY,
        direction="inbound",
        started_at=now,
        finished_at=now,
        created_count=0,
        updated_count=0,
        skipped_count=0,
        errors_json=None,
        status=status,
    ))


async def connector_release_scope(
    session: AsyncSession, company_id, connector: str
) -> list[ConnectorConfig]:
    """The rows a disconnect by this company releases: its own row plus any
    legacy row with no company, taken under the company's lock (a retake for a caller
    that holds it). Raises when this company holds no row."""
    company_id = str(company_id)
    legacy_id = ensure_instance_id()
    await lock_company(session, uuid.UUID(company_id))
    owners = {str(row.company_id) for row in await _connector_rows(session, connector)}
    if company_id not in owners:
        raise ConnectorOwnershipError(t("error.connector_not_here", service=_service(connector)))
    return [await _locked_row(session, owner, connector)
            for owner in sorted({company_id, legacy_id}) if owner in owners]


async def release_connector_ownership(
    session: AsyncSession, company_id, connector: str, *,
    status: str = RESET_STATUS_DISCONNECTED,
) -> None:
    """Release one company's connector state: its own row plus any legacy
    row with no company, so a disconnect also works while ownership is ambiguous.
    A product channel's links to the store become history in the same transaction."""
    from celerp.connectors.execution import forget_first_sync, refuse_live_execution
    from celerp.connectors.outbound_queue import release_connector_queue

    company_id = str(company_id)
    legacy_id = ensure_instance_id()
    await lock_connector_key(session, connector, exclusive=True)
    await lock_company(session, uuid.UUID(company_id))
    mine = await connector_release_scope(session, company_id, connector)
    await refuse_live_execution(session, company_id, connector)
    await forget_first_sync(session, {company_id, legacy_id}, connector)
    if connector in PRODUCT_CHANNEL_PLATFORMS:
        from celerp.connectors.product_links import detach_product_links
        await detach_product_links(session, company_id, connector)

    for queue_owner in {company_id, legacy_id}:
        await release_connector_queue(session, queue_owner, connector)
    record_connector_reset(session, company_id, connector, status=status)
    for row in mine:
        await session.delete(row)
    await session.flush()


async def lock_unassigned_connector(
    session: AsyncSession, connector: str
) -> list[ConnectorConfig]:
    """Lock a connector that no company owns for a reset. Raises when any
    company holds it, so a reset never removes a company's connection."""
    await lock_connector_key(session, connector, exclusive=True)
    if not _unassigned_only(await _connector_rows(session, connector)):
        raise ConnectorOwnershipError(t("error.connector_nothing_to_reset", service=_service(connector)))
    return [await _locked_row(session, ensure_instance_id(), connector)]


async def release_unassigned_connector(
    session: AsyncSession, connector: str, *,
    status: str = RESET_STATUS_DISCONNECTED,
) -> None:
    """Remove an unassigned connector, release its queued changes, and record
    the reset. No company becomes its owner; one reconnects it to take it over."""
    from celerp.connectors.outbound_queue import release_connector_queue

    legacy_id = ensure_instance_id()
    await lock_unassigned_connector(session, connector)
    await release_connector_queue(session, legacy_id, connector)
    record_connector_reset(session, legacy_id, connector, status=status)
    await session.execute(sa.delete(ConnectorConfig).where(
        ConnectorConfig.company_id == legacy_id, ConnectorConfig.connector == connector,
    ).execution_options(synchronize_session="fetch"))
    await session.flush()


# Imported records a connector reads back from the store to confirm it is the
# store they came from, and how long the store has to answer.
STORE_PROOF_SAMPLE = 20
STORE_PROOF_TIMEOUT_S = 10


async def bound_store(session: AsyncSession, company_id, connector_name: str) -> str | None:
    """The store this company's connection is bound to (its established binding, an unlocked
    read), None when the current connection has bound none yet."""
    from celerp.models.connector_source import ConnectorSource

    key = (str(uuid.UUID(str(company_id))), connector_name)
    source = await session.get(ConnectorSource, key, populate_existing=True)
    config_id = await session.scalar(sa.select(ConnectorConfig.id).where(
        ConnectorConfig.company_id == key[0],
        ConnectorConfig.connector == connector_name,
    ))
    return source.store_handle if source is not None and source.config_id == config_id else None


async def _bound(session: AsyncSession, company_id, connector, store_handle: str) -> bool:
    """Whether this connection is already bound to ``store_handle`` (an unlocked read)."""
    return await bound_store(session, company_id, connector.name) == store_handle


async def _store_samples(session: AsyncSession, company_id, connector) -> tuple[list[tuple[str, dict]], str | None]:
    """The imported records that prove a store, as (entity id, state), and the store the
    connection was last bound to. A read: no lock is taken."""
    from celerp.models.connector_source import ConnectorSource
    from celerp.models.projections import Projection

    cid = uuid.UUID(str(company_id))

    async def sample(*conditions) -> list[tuple[str, dict]]:
        return [tuple(row) for row in (await session.execute(
            sa.select(Projection.entity_id, Projection.state)
            .where(Projection.company_id == cid, *conditions)
            .order_by(Projection.created_at.desc().nulls_last(), Projection.entity_id)
            .limit(STORE_PROOF_SAMPLE)
        )).all()]

    # Orders and invoices prove the store best, then customers, then products.
    prefix = f"{connector.name}:"
    samples = (
        await sample(Projection.entity_id.startswith(f"doc:{prefix}", autoescape=True))
        or await sample(Projection.entity_id.startswith(f"contact:{prefix}", autoescape=True))
        or await sample(
            Projection.entity_type == "item",
            Projection.state["idempotency_key"].as_string().startswith(prefix, autoescape=True),
        )
    )
    source = await session.get(ConnectorSource, (str(cid), connector.name))
    return samples, (source.store_handle if source is not None else None)


async def _confirm_store(connector, ctx, samples: list[tuple[str, dict]], origin: str | None) -> list[str]:
    """Ask the store in ``ctx`` whether it holds the sampled records (a network call;
    the caller holds no lock). The proven record ids, or ConnectorStoreChangedError."""
    if samples:
        try:
            confirmed = await asyncio.wait_for(
                connector.same_store(ctx, [state for _, state in samples]), STORE_PROOF_TIMEOUT_S
            )
        except Exception as exc:
            raise ConnectorStoreUncheckedError(
                t("error.store_unchecked", store=ctx.store_handle, service=connector.display_name)
            ) from exc
        if not confirmed:
            raise ConnectorStoreChangedError(t(
                "error.store_changed_from" if origin else "error.store_changed",
                service=connector.display_name, origin=origin, store=ctx.store_handle,
            ))
    return [entity_id for entity_id, _ in samples]


async def prove_store(session: AsyncSession, company_id, connector, ctx) -> list[str]:
    """Check the store in ``ctx`` against the company's imported records before a
    connection is bound to it: the proof ``bind_connector_store`` takes. ``session``
    holds no lock; the store is asked over the network. A connection already bound to
    the store needs no proof."""
    if not connector.store_scoped_ids or not ctx.store_handle:
        return []
    if await _bound(session, company_id, connector, ctx.store_handle):
        return []
    samples, origin = await _store_samples(session, company_id, connector)
    return await _confirm_store(connector, ctx, samples, origin)


async def ensure_store_bound(company_id, connector, ctx) -> bool:
    """Bind the connection's store before any store work runs (connector_execution).
    A bound connection is only read. Otherwise the samples are read, the store is asked
    with no transaction open, and a short transaction binds it under the company lock,
    making no network call there. True when this call bound it. A connection that follows
    its store (_follows_store) is bound with no proof, and refused when bound to another."""
    from celerp.db import get_session_ctx

    if _follows_store(connector) and ctx.store_handle:
        async with get_session_ctx() as session:
            await _lock_active_company(session, company_id, connector.name)
            bound = await bound_store(session, company_id, connector.name)
            if bound is None:
                await _record_store(session, company_id, connector.name, ctx.store_handle)
                await session.commit()
            elif bound != ctx.store_handle:
                raise ConnectorStoreReplacedError(ctx.store_handle)
        return bound is None
    if not connector.store_scoped_ids or not ctx.store_handle:
        return False
    async with get_session_ctx() as session:
        if await _bound(session, company_id, connector, ctx.store_handle):
            return False
        samples, origin = await _store_samples(session, company_id, connector)
    proven = await _confirm_store(connector, ctx, samples, origin)
    async with get_session_ctx() as session:
        await bind_connector_store(session, company_id, connector, ctx, proven=proven)
        await session.commit()
    return True


def _follows_store(connector) -> bool:
    """Whether the connection's store can be changed in the store's own admin: records are
    not numbered per store, so another store is no error, but its first sync is reviewed."""
    return not connector.store_scoped_ids and connector.reviewed_first_sync


async def bind_reviewed_store(session: AsyncSession, company_id, connector, store_handle: str | None) -> None:
    """Record the store whose first sync the person reviewed as it starts, so a run that
    then finds another store linked starts over (follow_linked_store) and never imports it
    with those choices. The caller holds the connection's lock and commits."""
    if _follows_store(connector) and store_handle:
        await _record_store(session, company_id, connector.name, store_handle)


async def linked_store_replaced(session: AsyncSession, company_id, connector, store_handle: str | None) -> bool:
    """Whether ``store_handle``, the store linked now, is another than the one the
    connection has synced with (an unlocked read)."""
    if not _follows_store(connector) or not store_handle:
        return False
    return await bound_store(session, company_id, connector.name) not in (None, store_handle)


async def follow_linked_store(session: AsyncSession, company_id, connector, store_handle: str | None) -> None:
    """Start a connection over when another store was linked (linked_store_replaced), its
    settings kept: the first sync waits for review, old product links become history,
    queued work goes and every cursor resets, as a disconnect ends them. The next sync
    binds the store. Runs as ``session``'s own transaction, committed here. While one of
    the connection's syncs runs, or its links cannot become history yet, nothing changes:
    the next sync or page meets the store again."""
    from celerp.connectors.execution import forget_first_sync, refuse_live_execution
    from celerp.connectors.outbound_queue import release_connector_queue
    from celerp.connectors.product_links import detach_product_links
    from celerp.models.connector_source import ConnectorSource
    from celerp.modules.boundary import ModuleRefused

    if not await linked_store_replaced(session, company_id, connector, store_handle):
        return
    company_id, name, legacy_id = str(company_id), connector.name, ensure_instance_id()
    try:
        config = await lock_connector_operation(session, company_id, name, require_owner=True, exclusive=True)
        if not await linked_store_replaced(session, company_id, connector, store_handle):
            return
        await refuse_live_execution(session, company_id, name)
        await forget_first_sync(session, {company_id, legacy_id}, name)
        config.orders_from = None  # the day the old store's first sync was reviewed with
        await _ensure_first_sync(session, company_id, legacy_id, name, config)
        await detach_product_links(session, company_id, name)
        await release_connector_queue(session, company_id, name)
        record_connector_reset(session, company_id, name)
        (await session.get(ConnectorSource, (str(uuid.UUID(company_id)), name))).config_id = None
        await session.commit()
    except (ConnectorOwnershipError, ModuleRefused) as exc:
        log.info("the %s connection keeps its store for now: %s", name, exc)
    finally:
        await session.rollback()


async def bind_connector_store(session: AsyncSession, company_id, connector, ctx, *, proven: list[str]) -> None:
    """Tie a company's imported records from one connector to the store they
    came from. Stores that number orders, customers and products per store
    would overwrite those records, so a store is accepted only when no records
    exist yet or when it still holds a sample of them: ``proven``, the sample
    ``prove_store`` confirmed. Under the company lock the sample is read again and
    must be the same; no network call is made here. Each new connection is
    checked once, even when the store address is unchanged. Caller commits."""
    store_handle = ctx.store_handle
    if not connector.store_scoped_ids or not store_handle:
        return
    await _lock_active_company(session, company_id, connector.name)
    if await _bound(session, company_id, connector, store_handle):
        return
    samples, _ = await _store_samples(session, company_id, connector)
    if [entity_id for entity_id, _ in samples] != list(proven):
        raise ConnectorStoreUncheckedError(
            t("error.store_unchecked", store=store_handle, service=connector.display_name)
        )
    await _record_store(session, company_id, connector.name, store_handle)


async def _record_store(session: AsyncSession, company_id, connector_name: str, store_handle: str) -> None:
    """Make ``store_handle`` the store the company's current connection is bound to."""
    from datetime import datetime, timezone

    from celerp.models.connector_source import ConnectorSource

    key = (str(uuid.UUID(str(company_id))), connector_name)
    source = await session.get(ConnectorSource, key)
    config_id = await session.scalar(sa.select(ConnectorConfig.id).where(
        ConnectorConfig.company_id == key[0],
        ConnectorConfig.connector == connector_name,
    ))

    now = datetime.now(timezone.utc)
    if source is None:
        session.add(ConnectorSource(
            company_id=key[0], connector=key[1], store_handle=store_handle,
            bound_at=now, config_id=config_id,
        ))
    else:
        source.store_handle = store_handle
        source.bound_at = now
        source.config_id = config_id
