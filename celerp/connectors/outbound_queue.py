# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Durable outbound delivery: website stock levels and accounting invoices."""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

import sqlalchemy as sa

from celerp.json_text import dump_json
from celerp.connectors.base import SyncResult, entity_allowed
from celerp.db import get_session_ctx
from celerp.models.company import Company
from celerp.models.connector_config import ConnectorConfig, OutboundQueue
from celerp.models.projections import Projection
from celerp.services.company_lock import lock_company
from ui.i18n import t


log = logging.getLogger(__name__)


# The push each queued entity type is part of.
_QUEUED_SYNC = {"inventory": "inventory_out", "invoice": "invoices_out"}


def _pushes(config: ConnectorConfig | None, entity_type: str) -> bool:
    """True when this connection is set to send the queued entity type out."""
    from celerp.connectors.registry import get

    return config is not None and entity_allowed(
        get(config.connector), _QUEUED_SYNC[entity_type], config.entity_directions
    )


async def _pushes_outbound(session, company_id: str, connector: str, entity_type: str) -> bool:
    """True when the company's connector is set to send this entity type to the store."""
    config = await session.scalar(
        sa.select(ConnectorConfig).where(
            ConnectorConfig.company_id == company_id,
            ConnectorConfig.connector == connector,
        ).limit(1)
    )
    return _pushes(config, entity_type)


def link_identity(link: dict) -> str:
    product_id = str(link.get("product_id") or "")
    variation_id = link.get("variation_id")
    return product_id + (f":{variation_id}" if variation_id not in (None, "") else "")


async def adopt_legacy_connector_configs() -> None:
    """Adopt legacy connector rows only when ownership is unambiguous."""
    from celerp.config import ensure_instance_id
    from celerp.connectors.ownership import ConnectorOwnershipError, claim_connector_ownership

    legacy_id = ensure_instance_id()
    async with get_session_ctx() as session:
        company_ids = {
            str(value)
            for value in (await session.execute(sa.select(Company.id))).scalars().all()
        }
        legacy_connectors = set((await session.execute(
            sa.select(ConnectorConfig.connector).where(
                ConnectorConfig.company_id == legacy_id
            )
        )).scalars().all())

        for connector in legacy_connectors:
            owner_ids = {
                str(value)
                for value in (await session.execute(
                    sa.select(ConnectorConfig.company_id).where(
                        ConnectorConfig.connector == connector,
                        ConnectorConfig.company_id != legacy_id,
                    )
                )).scalars().all()
            }
            invalid_owners = owner_ids - company_ids
            if invalid_owners:
                log.error(
                    "connector legacy adoption blocked for %s: invalid owner rows %s",
                    connector, sorted(invalid_owners),
                )
                continue
            if len(owner_ids) == 1:
                company_id = next(iter(owner_ids))
            elif not owner_ids and len(company_ids) == 1:
                company_id = next(iter(company_ids))
            else:
                log.warning(
                    "connector legacy adoption deferred for %s: ownership is ambiguous",
                    connector,
                )
                continue
            try:
                await claim_connector_ownership(
                    session, company_id, connector, create=False
                )
            except ConnectorOwnershipError as exc:
                log.error(
                    "connector legacy adoption blocked for %s: %s", connector, exc
                )
        await session.commit()


async def enqueue_item_change(session, entry, *, previous_state: dict | None = None) -> bool:
    """Queue every affected enabled Woo identity in the caller's transaction; True
    when any was queued."""
    if entry.entity_type != "item" or entry.source == "connector":
        return False
    company_id = str(entry.company_id)
    if not await _pushes_outbound(session, company_id, "woocommerce", "inventory"):
        return False
    from celerp.connectors.product_links import external_link_for_state

    row = await session.get(
        Projection, {"company_id": entry.company_id, "entity_id": entry.entity_id}
    )
    if row is None or row.entity_type != "item":
        return False

    current_state = dict(row.state or {})
    states = [state for state in (previous_state, current_state) if state]
    anchor_ids = {
        str(state.get("catalog_item_id"))
        for state in states
        if state.get("catalog_item_id")
    }
    direct_linked = any(external_link_for_state(state, "woocommerce") for state in states)
    if direct_linked:
        anchor_ids.add(str(entry.entity_id))

    identities: set[str] = set()
    for state in states:
        link = external_link_for_state(state, "woocommerce")
        if (
            link
            and link.get("sync_enabled") is not False
            and link.get("remote_deleted") is not True
            and link.get("inventory_sync_paused") is not True
        ):
            key = link_identity(link)
            if key:
                identities.add(key)

    for anchor_id in anchor_ids:
        candidate = await session.get(
            Projection,
            {"company_id": entry.company_id, "entity_id": anchor_id},
        )
        if candidate is None or candidate.entity_type != "item":
            continue
        link = external_link_for_state(candidate.state or {}, "woocommerce")
        if (
            link
            and link.get("sync_enabled") is not False
            and link.get("remote_deleted") is not True
            and link.get("inventory_sync_paused") is not True
        ):
            key = link_identity(link)
            if key:
                identities.add(key)

    if not anchor_ids and not direct_linked:
        sku_keys = {
            str(state.get("sku") or "").strip().lower()
            for state in states
            if str(state.get("sku") or "").strip()
        }
        if sku_keys:
            sku_expr = sa.func.lower(Projection.state.op("->>")("sku"))
            linked = (await session.execute(
                sa.select(Projection).where(
                    Projection.company_id == entry.company_id,
                    Projection.entity_type == "item",
                    sku_expr.in_(sku_keys),
                    sa.text(
                        "("
                        "NULLIF(state -> 'external_links' -> 'woocommerce' ->> 'product_id', '') "
                        "IS NOT NULL OR state ->> 'idempotency_key' LIKE 'woocommerce:%'"
                        ")"
                    ),
                )
            )).scalars().all()
            for candidate in linked:
                link = external_link_for_state(candidate.state or {}, "woocommerce")
                if (
                    link
                    and link.get("sync_enabled") is not False
                    and link.get("remote_deleted") is not True
                    and link.get("inventory_sync_paused") is not True
                ):
                    key = link_identity(link)
                    if key:
                        identities.add(key)

    for identity in identities:
        session.add(OutboundQueue(
            company_id=company_id,
            connector="woocommerce",
            entity_type="inventory",
            entity_id=identity,
            status="pending",
        ))
    return bool(identities)


class OutboundRejected(Exception):
    """The platform refused the change outright; retrying cannot succeed."""


class OutboundNeedsReconciliation(Exception):
    """The platform holds a record that conflicts with this change. The work is
    parked until the user resolves it; it is never retried as a new create."""


@dataclass
class OutboundOperation:
    """One queued identity. `state` is what a handler persisted on an earlier
    attempt (for example the frozen request of an external create)."""

    company_id: str
    row_id: int
    identity: str
    state: dict = field(default_factory=dict)

    async def save(self, state: dict) -> None:
        """Commit `state` before the caller contacts the platform, so a crash
        after the call still finds it. Written under the company's lock, as every
        other write of the company's queue rows."""
        async with get_session_ctx() as session:
            if not await _hold_company(session, self.company_id):
                raise RuntimeError("the queued change was removed")
            saved = await session.execute(
                sa.update(OutboundQueue)
                .where(OutboundQueue.company_id == str(self.company_id), OutboundQueue.id == self.row_id)
                .values(payload_json=dump_json(state))
            )
            await session.commit()
        if saved.rowcount != 1:
            raise RuntimeError("the queued change was removed")
        self.state = state


_UNRESOLVED_CREATE = (
    OutboundQueue.connector == "xero",
    OutboundQueue.entity_type == "invoice",
    OutboundQueue.payload_json.is_not(None),
)


def _unresolved(*, gone: bool) -> str:
    """Why a Xero invoice create whose outcome is unknown was parked: the connection is
    gone, or it no longer sends invoices."""
    return t("connectors.err_xero_disconnected_unresolved" if gone
             else "connectors.err_xero_invoices_off_unresolved")


async def _hold_company(session, company_id) -> bool:
    """The company's lock, taken first by every session here that writes the company's queue
    rows, so none of them holds a row while it waits on the next (False: the company is gone,
    and nothing is written for it)."""
    return await lock_company(session, uuid.UUID(str(company_id)))


async def _release_rows(session, company_id, *where, message: str | None = None) -> None:
    """Drop the company's queued work matching `where`, except a Xero invoice create
    that may have reached Xero: that row is its only record, so it is kept and parked
    until a manual sync settles it."""
    from celerp.connectors.execution import _pace

    where = (OutboundQueue.company_id == str(company_id), *where)
    await session.execute(
        sa.update(OutboundQueue)
        .where(*where, *_UNRESOLVED_CREATE)
        .values(status="blocked", error_message=message or _unresolved(gone=True))
    )
    await _pace(session, OutboundQueue.__tablename__, "clear", *where, *_UNRESOLVED_CREATE)
    await session.execute(
        sa.delete(OutboundQueue).where(*where, sa.not_(sa.and_(*_UNRESOLVED_CREATE)))
    )


async def release_connector_queue(session, company_id, connector: str) -> None:
    """Release a company's queued work for a connector being disconnected."""
    await _release_rows(
        session,
        company_id,
        OutboundQueue.connector == connector,
    )


@dataclass
class OutboundOutcome:
    rows: int = 0
    result: SyncResult | None = None
    error: str | None = None


_OUTBOUND_HANDLERS = {
    ("woocommerce", "inventory"):
        lambda connector, ctx, op: connector.sync_inventory_identity_out(ctx, op.identity),
    ("xero", "invoice"):
        lambda connector, ctx, op: connector.sync_invoice_identity_out(ctx, op),
}


async def enqueue_outbound(
    company_id: str, connector: str, entity_type: str, entity_id: str
) -> None:
    """Queue one identity unless it is already queued. Nothing is queued unless the
    company is there and its connector is set to send changes to the store."""
    async with get_session_ctx() as session:
        if not await _hold_company(session, company_id) or not await _pushes_outbound(
                session, str(company_id), connector, entity_type):
            return
        existing = await session.scalar(
            sa.select(OutboundQueue.id).where(
                OutboundQueue.company_id == company_id,
                OutboundQueue.connector == connector,
                OutboundQueue.entity_type == entity_type,
                OutboundQueue.entity_id == entity_id,
            ).limit(1)
        )
        if existing is None:
            session.add(OutboundQueue(
                company_id=company_id,
                connector=connector,
                entity_type=entity_type,
                entity_id=entity_id,
                status="pending",
            ))
            await session.commit()


async def queued_outbound(company_id: str, connector: str, entity_type: str) -> list[str]:
    """Identities with queued work, parked ones included."""
    async with get_session_ctx() as session:
        return list(dict.fromkeys((await session.execute(
            sa.select(OutboundQueue.entity_id).where(
                OutboundQueue.company_id == company_id,
                OutboundQueue.connector == connector,
                OutboundQueue.entity_type == entity_type,
            ).order_by(OutboundQueue.id)
        )).scalars().all()))


async def queued_payloads(company_id: str, connector: str, entity_type: str) -> list[dict]:
    """The saved state of every queued operation that has one, parked ones included."""
    async with get_session_ctx() as session:
        return [
            json.loads(payload)
            for payload in (await session.execute(
                sa.select(OutboundQueue.payload_json).where(
                    OutboundQueue.company_id == company_id,
                    OutboundQueue.connector == connector,
                    OutboundQueue.entity_type == entity_type,
                    OutboundQueue.payload_json.is_not(None),
                )
            )).scalars().all()
        ]


async def process_outbound_identity(
    company_id: str,
    connector_name: str,
    entity_type: str,
    identity: str,
) -> OutboundOutcome:
    """Deliver one queued identity in an outbound execution, serialized across
    every API worker by the identity's lock.

    Called by a sync run, it joins that run's execution and rechecks parked rows
    too. Called by the background queue, it opens its own execution, and an
    execution stopped before the work is paced by REFUSALS (execution._pacing): a
    busy resource or no free slot leaves the rows pending a short while; work no
    longer called for (a direction turned off, a released or ended connection) is
    released with every row of its push, the refusal recorded once on the push's
    sync history; the rest wait
    with the reason, for their backoff, or, when only the person can clear the cause,
    until execution.resume_reruns resumes them (the person's own work, a new store
    binding, or their try now on the connection's page, which counts them).
    """
    from celerp.connectors.execution import (
        ExecutionRefused,
        _pace,
        _pacing,
        connector_execution,
        current,
        execution_resource,
        stored_line,
    )

    identity_rows = (
        OutboundQueue.company_id == company_id,
        OutboundQueue.connector == connector_name,
        OutboundQueue.entity_type == entity_type,
        OutboundQueue.entity_id == identity,
    )
    if current() is not None:
        return await _deliver(company_id, connector_name, entity_type, identity, identity_rows, parked=True)

    try:
        async with connector_execution(company_id, connector_name, "outbound_queue",
                                       [execution_resource("outbound", entity_type)], admission_wait=0):
            return await _deliver(company_id, connector_name, entity_type, identity, identity_rows, parked=False)
    except Exception as exc:
        pacing = _pacing(exc)
        pending = (*identity_rows, OutboundQueue.status == "pending")
        released = False
        async with get_session_ctx() as session:
            if await _hold_company(session, company_id):
                if pacing == "drop":
                    # Every cause of a drop is the connection's, so the push's queued work
                    # goes at once, and its sync history says why once.
                    pushed = (*identity_rows[:3], OutboundQueue.status == "pending")
                    released = bool(await session.scalar(sa.select(sa.func.count()).where(*pushed)))
                    off = isinstance(exc, ExecutionRefused) and exc.reason == "direction_off"
                    await _release_rows(session, company_id, *pushed,
                                        message=_unresolved(gone=False) if off else None)
                else:
                    if pacing is not None:
                        await session.execute(sa.update(OutboundQueue).where(
                            *identity_rows, OutboundQueue.status == "pending").values(
                            error_message=stored_line(exc, connector_name)))
                    await _pace(session, OutboundQueue.__tablename__, pacing or "busy", *pending)
                await session.commit()
        if released:
            from celerp.connectors.sync_runner import record_refused_run

            await record_refused_run(company_id, connector_name, _QUEUED_SYNC[entity_type], exc)
        return OutboundOutcome() if pacing is None else OutboundOutcome(error=stored_line(exc, connector_name))


async def _deliver(company_id, connector_name, entity_type, identity, identity_rows, *, parked: bool) -> OutboundOutcome:
    """One identity's send inside its execution: a fresh read, the remote write with
    no transaction open, then the result, all under the identity's lock. A newer
    queue row inserted meanwhile is not touched by this snapshot and runs
    afterward, so an older write cannot complete after a newer one for the same
    remote record."""
    from celerp.connectors.execution import ExecutionError, _pace, current, identity_lock, stored_line
    from celerp.connectors.registry import get as get_connector

    ex = current()
    statuses = ("pending", "blocked") if parked else ("pending",)
    async with identity_lock(f"outbound:{company_id}:{connector_name}:{entity_type}:{identity}"):
        async with get_session_ctx() as session:
            if not await _hold_company(session, company_id):
                return OutboundOutcome()
            # Every row visible once the identity is ours. A future retry on any
            # generation defers newer rows too.
            locked_rows = (await session.execute(
                sa.select(OutboundQueue)
                .where(*identity_rows, OutboundQueue.status.in_(statuses))
                .order_by(OutboundQueue.id)
            )).scalars().all()
            config = await session.scalar(sa.select(ConnectorConfig).where(
                ConnectorConfig.company_id == company_id, ConnectorConfig.connector == connector_name))
            if locked_rows and not parked and not _pushes(config, entity_type):
                await _release_rows(
                    session, company_id, OutboundQueue.id.in_([row.id for row in locked_rows]),
                    message=_unresolved(gone=config is None),
                )
                await session.commit()
                return OutboundOutcome(rows=len(locked_rows))
            await session.commit()
        if not locked_rows:
            return OutboundOutcome()

        # A row carrying an operation's state is the operation; the others are
        # later requests for the same identity.
        keeper = next((row for row in locked_rows if row.payload_json), locked_rows[-1])
        stale_ids = [row.id for row in locked_rows if row is not keeper]
        ids = [row.id for row in locked_rows]

        async def retain(pacing: str, **changes) -> None:
            # The operation's row carries the identity's pacing (_pace) before the later
            # requests are removed, then takes ``pacing``.
            async with get_session_ctx() as session:
                if not await _hold_company(session, company_id):
                    return
                kept = (*identity_rows, OutboundQueue.id == keeper.id)
                await _pace(session, OutboundQueue.__tablename__, "carry", *kept, carry={"id": ids})
                if stale_ids:
                    await session.execute(sa.delete(OutboundQueue).where(*identity_rows, OutboundQueue.id.in_(stale_ids)))
                await session.execute(sa.update(OutboundQueue).where(
                    *identity_rows, OutboundQueue.id == keeper.id).values(**changes))
                if pacing != "carry":
                    await _pace(session, OutboundQueue.__tablename__, pacing, *kept)
                await session.commit()

        async def clear() -> None:
            async with get_session_ctx() as session:
                if not await _hold_company(session, company_id):
                    return
                await session.execute(sa.delete(OutboundQueue).where(*identity_rows, OutboundQueue.id.in_(ids)))
                await session.commit()

        if not parked:
            retry_now = datetime.now(timezone.utc)
            blocked_until = max(
                (
                    row.next_retry_at
                    for row in locked_rows
                    if row.next_retry_at is not None and row.next_retry_at > retry_now
                ),
                default=None,
            )
            if blocked_until is not None:
                await retain(
                    "carry",
                    error_message=next(
                        (row.error_message for row in reversed(locked_rows) if row.error_message),
                        None,
                    ),
                )
                return OutboundOutcome()

        handler = _OUTBOUND_HANDLERS.get((connector_name, entity_type))
        if handler is None:
            await clear()
            return OutboundOutcome(rows=len(ids))

        operation = OutboundOperation(
            company_id=company_id,
            row_id=keeper.id,
            identity=identity,
            state=json.loads(keeper.payload_json) if keeper.payload_json else {},
        )
        try:
            result = await handler(get_connector(connector_name), ex.ctx, operation)
            if result.errors:
                raise RuntimeError("; ".join(result.errors))
        except OutboundRejected as exc:
            await clear()
            return OutboundOutcome(rows=len(ids), error=stored_line(exc, connector_name))
        except OutboundNeedsReconciliation as exc:
            await retain("clear", status="blocked", error_message=stored_line(exc, connector_name))
            return OutboundOutcome(rows=len(ids), error=stored_line(exc, connector_name))
        except Exception as exc:
            if isinstance(exc, ExecutionError):
                raise
            await retain("retry", error_message=stored_line(exc, connector_name), status="pending")
            return OutboundOutcome(rows=len(ids), error=stored_line(exc, connector_name))
        await clear()
        return OutboundOutcome(rows=len(ids), result=result)


async def process_outbound_queue_once(limit: int = 100) -> int:
    """Process due queued identities; returns the number of rows handled."""
    now = datetime.now(timezone.utc)
    async with get_session_ctx() as session:
        rows = (await session.execute(
            sa.select(OutboundQueue)
            .where(
                OutboundQueue.status == "pending",
                sa.or_(
                    OutboundQueue.next_retry_at.is_(None),
                    OutboundQueue.next_retry_at <= now,
                ),
            )
            .order_by(OutboundQueue.id)
            .limit(limit)
        )).scalars().all()

    identities = list(dict.fromkeys(
        (row.company_id, row.connector, row.entity_type, row.entity_id) for row in rows
    ))
    processed = 0
    for company_id, connector_name, entity_type, identity in identities:
        outcome = await process_outbound_identity(
            company_id, connector_name, entity_type, identity
        )
        processed += outcome.rows
    return processed


async def outbound_queue_loop() -> None:
    """Continuously drain durable outbound work; daily reconciliation remains the backstop."""
    while True:
        try:
            processed = await process_outbound_queue_once()
            await asyncio.sleep(1 if processed else 5)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("outbound queue iteration failed: %s", exc)
            await asyncio.sleep(5)
