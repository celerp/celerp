# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Sends statutory operations to the tax authority (celerp.compliance.operations). Each due
operation is claimed on its own: a ``sent`` row commits before every transport call, so a
newest ``sent`` row is queried, never sent again. Queries follow the first send at
``RETRY_MINUTES``; past them, ``UNKNOWN_AFTER`` the first send the outcome is unknown. A final
answer is recorded under the company lock with the ``statutory_outcome`` hooks; a hook that
fails rolls the answer back, so the next run queries again."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from functools import partial

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from celerp.compliance import credentials, entries, operations, returns
from celerp.db import get_session_ctx
from celerp.json_text import dump_json
from celerp.models.company import Company
from celerp.models.compliance import StatutoryOperationRow as Row
from celerp.modules.slots import fire_lifecycle
from celerp.services.company_lock import locked_company

log = logging.getLogger(__name__)

# Seconds a transport call may take before it counts as unanswered (the operation stays sent).
TRANSPORT_TIMEOUT = 120
_CHECK_INTERVAL_SECONDS = 30
_running = False


# The newest states an operation is due in: sent first, a cancellation asked for, or awaiting its answer.
_DUE = ("pending", "cancel_pending", "sent")


def held(module: str, kind: str, state: str, settings: dict | None) -> str | None:
    """Why ``module``'s operation of ``kind`` at ``state`` waits without a transport call, or
    None: ``module_off`` while it is due and the company does not use the module that opened
    it, or that module no longer sends ``kind``. No other module's transport ever takes it."""
    if state in _DUE and entries.serving("authority_transport", kind, settings, module) is None:
        return "module_off"
    return None


def _step(rows: list[Row], now: datetime) -> str | None:
    """``send``, ``cancel``, ``query``, ``unknown`` or None (nothing due at ``now``) for an
    operation's rows."""
    if rows[-1].state == "pending":
        return "send"
    if rows[-1].state == "cancel_pending":
        return "cancel"
    if rows[-1].state != "sent":
        return None
    sent = [r for r in rows if r.state == "sent"]
    first = sent[0].created_at
    if now >= first + operations.UNKNOWN_AFTER:
        return "unknown"
    if len(sent) <= len(operations.RETRY_MINUTES):
        return "query" if now >= first + timedelta(minutes=operations.RETRY_MINUTES[len(sent) - 1]) else None
    return None


def _operation(first: Row) -> dict:
    """What a transport receives: the operation, the module version that opened it
    (``module_version``: an updated module answers operations an earlier version sent) and, as
    ``document``, the submission frozen when it opened. A document's is its legal facts with its number and type, its own dates, currency,
    lines, taxes and totals (``contents``), the complete invoice (``invoice``, the EN 16931 UBL
    file; None when the module declares no ``invoice_serializer`` and EN 16931 cannot state the
    document) and each file the module serializes it to (``serialized``, base64 by profile); a return's is its type and period with the figures of
    the filing or amendment that opened it, ``amendment`` saying which, and the return's earlier
    submissions it cites (``previous``, ``accepted``: celerp.compliance.returns._submit)."""
    return {"operation_id": first.operation_id, "idempotency_key": first.idempotency_key, "kind": first.kind,
            "number": first.number, "series": first.series, "company_id": str(first.company_id),
            "module_version": first.module_version,
            "document": operations.submission_of(first)}


async def record_outcome(session, operation_id: str, company_id, state: str, *, authority_ids: dict | None = None,
                         message: str | None = None, actor=None, at: datetime | None = None) -> list:
    """Add the authority's answer ``state`` as the operation's newest row under the caller's
    company lock, keep it on the tax return it answers (``returns.answered``) and run the
    ``statutory_outcome`` hooks; their failures (the caller rolls back on any)."""
    await operations.append_state(
        session, company_id, operation_id, state, at=at, response=message or None, actor=str(actor) if actor else None,
        authority_ref=dump_json(authority_ids) if authority_ids is not None else None)
    await returns.answered(session, await session.get(Company, company_id), operation_id, actor)
    return await fire_lifecycle("statutory_outcome", session=session, operation_id=operation_id,
                                company_id=company_id, actor_id=actor)


async def _settle(operation_id: str, company_id, sent_seq: int, state: str, answer: dict | None,
                  now: datetime) -> None:
    """Record ``state`` under the company lock when the operation still stands at the ``sent``
    row ``sent_seq``; an outcome a lifecycle slot refuses is rolled back."""
    async with get_session_ctx() as session:
        await locked_company(session, company_id)
        newest = await operations.newest(session, company_id, operation_id)
        if newest.seq != sent_seq:
            await session.rollback()
            return
        answer = answer or {}
        if await record_outcome(session, operation_id, company_id, state, authority_ids=answer.get("authority_ids"),
                                message=answer.get("message"), at=now):
            await session.rollback()
        else:
            await session.commit()


async def _attempt(operation_id: str, now: datetime) -> int:
    """Claim, send or query one operation; the number of transport calls made."""
    async with get_session_ctx() as session:
        first = await session.scalar(select(Row).where(Row.operation_id == operation_id, Row.seq == 1)
                                     .with_for_update(skip_locked=True))
        if first is None:
            return 0
        company_id, module, kind = first.company_id, first.module, first.kind
        rows = await operations.history(session, company_id, operation_id)
        step, sent_seq = _step(rows, now), rows[-1].seq
        if step is None:
            await session.rollback()
            return 0
        if step == "unknown":
            await session.rollback()
            await _settle(operation_id, company_id, sent_seq, "outcome_unknown", None, now)
            return 0
        company = await session.get(Company, company_id)
        if held(module, kind, rows[-1].state, company.settings):
            await session.rollback()
            return 0
        handle = await credentials.readable_handle(session, company_id, module)
        if handle is None:
            await session.rollback()
            return 0
        operation, settings = _operation(first), dict(company.settings or {})
        try:
            sent_seq = (await operations.append_state(session, company_id, operation_id, "sent", at=now)).seq
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return 0
        await credentials.load(session, company_id, module)
        await session.commit()
    with credentials.scope(company_id, module):
        try:
            answer = await asyncio.wait_for(asyncio.to_thread(
                partial(entries.ask, "authority_transport", kind, settings, step, operation, handle, module=module)),
                TRANSPORT_TIMEOUT)
        except TimeoutError:
            answer = None
    if isinstance(answer, dict):
        await _settle(operation_id, company_id, sent_seq, answer["state"], answer, now)
    return 1


async def send_due(now: datetime) -> int:
    """Send or query every operation due at ``now``; the number of transport calls made. A
    call while another run of this process is under way returns 0 at once (that run covers
    what is due); runs of separate processes are kept apart by the row lock."""
    global _running
    if _running:
        return 0
    _running = True
    try:
        async with get_session_ctx() as session:
            due = list((await session.execute(operations.newest_rows().where(
                Row.state.in_(_DUE)).order_by(Row.id))).scalars().all())
            ids = [row.operation_id for row in due]
            await session.rollback()
        calls = 0
        for operation_id in ids:
            try:
                calls += await _attempt(operation_id, now)
            except Exception:  # one operation's failure never stops the others
                log.exception("Statutory operation %s failed this run", operation_id)
        return calls
    finally:
        _running = False


async def statutory_loop() -> None:
    """Background loop started from the API lifespan: ``send_due`` every 30 seconds."""
    while True:
        try:
            await send_due(datetime.now(timezone.utc))
        except Exception as exc:
            log.error("statutory: loop error: %s", exc)
        await asyncio.sleep(_CHECK_INTERVAL_SECONDS)
