# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Statutory operations: each issue, void, return or delivery sent to a tax authority, kept in
``statutory_operations`` as rows that are only ever added. ``seq`` 1 opens the operation
``pending`` with its idempotency key and its link in the company's record chain of the
series; each change of state adds the next ``seq``, and the newest row is the state. A
``sent`` row commits before every call to the authority, so an operation whose newest row is
``sent`` is queried, never sent again. Callers hold the company lock and commit."""
from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone
from typing import get_args

from sqlalchemy import and_, func, select
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import KeyedRefusal, catalog_refusal
from celerp.compliance import credentials, entries, records
from celerp.compliance.answers import SUBMITTED
from celerp.compliance.contracts import StatutoryOperationState
from celerp.json_text import dump_json
from celerp.models.compliance import StatutoryOperationRow as Row

# The first link of every record chain.
GENESIS = "0" * 64
# Minutes after the first send at which an unanswered operation is queried, then the time
# after which its outcome is unknown until the authority or an admin settles it.
RETRY_MINUTES = (1, 5, 30, 120, 360)
UNKNOWN_AFTER = timedelta(hours=24)
# States in which the authority's answer is still awaited.
OPEN_STATES = ("pending", "sent", "outcome_unknown", "cancel_pending")
RESPONSE_MAX_BYTES = 64 * 1024
STATES = get_args(StatutoryOperationState)


def default_hash_input(record: dict) -> bytes:
    """The canonical bytes of a record: what an operation's submission is frozen as, and what a
    record is chained by when its module declares no ``record_chain``."""
    return json.dumps(record, sort_keys=True, separators=(",", ":"), default=str).encode()


def _capped(response: str | None) -> str | None:
    if response is None:
        return None
    return response.encode()[:RESPONSE_MAX_BYTES].decode(errors="ignore")


def transport_refusal(module: str, kind: str | None = None) -> dict | None:
    """The refusal while ``module`` declares a transport (of ``kind``; with None, any) that is
    not running: what it would send could reach no authority, and settling it here instead
    would issue without the authority. None otherwise."""
    return (catalog_refusal("compliance.issue_transport", module=module)
            if entries.unavailable(module, "authority_transport", kind) else None)


def awaits_transport(module: str, kind: str) -> bool:
    """Whether an operation of ``kind`` opened for ``module`` waits for the scheduler to send
    it: the module itself has a transport of that kind, and a void only when its ``void``
    transport has a ``cancel`` call. Only a module that declares no such transport has the
    operation settled where it is opened; one whose declared transport is not running is
    refused (``transport_refusal``)."""
    if refused := transport_refusal(module, kind):
        raise KeyedRefusal.of(refused)
    transport = entries.handler_of(module, "authority_transport", kind)
    return transport is not None and (kind != "void" or callable(getattr(transport, "cancel", None)))


async def submission_refusal(session: AsyncSession, company_id, module: str, kind: str | None = None) -> dict | None:
    """The refusal holding what ``module`` would send to the authority (an operation of
    ``kind``; with None, anything it has a transport for): for a company whose approval names
    the module, its running package is not the one approved, cleared and authorized
    (``guard.version_refusal``, as for issue); its transport is not running
    (``transport_refusal``); or the company has no credential of the module the scheduler can
    read, so nothing it opened could ever be sent. The one check opening an operation refuses
    on, the scheduler holds a send on and every readiness reads; None otherwise."""
    from celerp.compliance.guard import version_refusal  # guard reads this module

    approval = await records.approved(session, company_id)
    if approval is not None and approval["module"] == module and (
            refused := await version_refusal(session, company_id, module, entries.module_version(module))):
        return refused
    if refused := transport_refusal(module, kind):
        return refused
    sends = awaits_transport(module, kind) if kind else bool(entries.keys_of(module, "authority_transport"))
    if sends and await credentials.readable_handle(session, company_id, module) is None:
        return catalog_refusal("compliance.issue_credential", module=module)
    return None


def _linked():
    """The opening rows that are links of a record chain: the company's own submissions. An
    operation a restored copy carries (``carry_operation``) was never submitted by the copy,
    so it holds no record hash and is no link."""
    return and_(Row.seq == 1, Row.record_hash.is_not(None))


async def _opened(session: AsyncSession, company_id, *, document_id: str, kind: str, number: str, state: str,
                  request: bytes | None, **row) -> str:
    """Add the opening row of a new operation of the company in ``state``, with its idempotency
    key and ``request`` (what it submits, frozen with its digest); its id."""
    earlier = await session.scalar(select(func.count()).select_from(Row).where(
        Row.company_id == company_id, Row.document_id == document_id, Row.kind == kind, Row.seq == 1))
    key = hashlib.sha256(f"{company_id}|{document_id}|{kind}|{number}|{earlier}".encode()).hexdigest()
    operation_id = "op_" + secrets.token_hex(16)
    session.add(Row(company_id=company_id, operation_id=operation_id, seq=1, document_id=document_id, number=number,
                    kind=kind, state=state, idempotency_key=key,
                    request=None if request is None else request.decode(),
                    request_digest=None if request is None else hashlib.sha256(request).hexdigest(), **row))
    await session.flush()
    return operation_id


async def open_operation(session: AsyncSession, company_id, *, document_id: str, kind: str, series: str,
                         number: str, module: str, module_version: str, actor: str | None, submission: dict,
                         hash_input: Callable[[dict], bytes] = default_hash_input,
                         sign: Callable[[bytes], bytes] | None = None) -> str:
    """A new ``pending`` operation, its id. ``submission`` (what the operation carries to the
    authority) is frozen here as its canonical bytes with their digest: every transport call
    sends these (``submission_of``), whatever changes afterwards. The record hash chains the
    previous record of (company, ``series``) with ``hash_input`` of the record holding the
    submission (the module's ``record_chain`` bytes, else ``default_hash_input``); ``sign`` turns
    that hash into the stored signature. An operation the scheduler sends is refused
    (``submission_refusal``) while its transport is not running or the module's credential cannot be
    read, before anything is written."""
    if refused := await submission_refusal(session, company_id, module, kind):
        raise KeyedRefusal.of(refused)
    prev = await session.scalar(select(Row.record_hash).where(
        Row.company_id == company_id, Row.series == series, _linked()).order_by(Row.id.desc()).limit(1)) or GENESIS
    request = default_hash_input(submission)
    body = hash_input({"document_id": document_id, "kind": kind, "series": series, "number": number,
                       "document": json.loads(request)})
    record_hash = hashlib.sha256(bytes.fromhex(prev) + body).hexdigest()
    return await _opened(session, company_id, document_id=document_id, kind=kind, number=number, state="pending",
                         request=request, series=series, prev_hash=prev, record_hash=record_hash,
                         signature=sign(bytes.fromhex(record_hash)).hex() if sign else None,
                         module=module, module_version=module_version, actor=actor)


async def carry_operation(session: AsyncSession, company_id, *, document_id: str, kind: str, series: str,
                          number: str, module: str, module_version: str, submission: dict | None) -> str:
    """The operation a restored copy holds for one its backup left with no answer, its id: the
    source company sent it, and the copy cannot know whether the authority holds it. It opens
    as ``outcome_unknown``, so the scheduler never sends or queries it; the only way out is the
    authority's answer recorded by an admin. ``submission`` is what the backup holds of what
    was sent (None when it holds nothing). The copy never submitted it, so it is no link of
    the record chain (no hashes, no signature)."""
    return await _opened(session, company_id, document_id=document_id, kind=kind, number=number,
                         state="outcome_unknown",
                         request=None if submission is None else default_hash_input(submission),
                         series=series, module=module, module_version=module_version, actor=None)


async def record_operation(session: AsyncSession, company_id, *, document_id: str, kind: str, series: str,
                           number: str, module: str, module_version: str, actor: str | None, state: str,
                           reference: str) -> str:
    """The operation a company records for a submission made outside it, its id: a person
    states the authority's answer (``state``, accepted or rejected) and the ``reference`` the
    authority gave. It opens at that answer, so the scheduler never sends, queries or cancels
    it; nothing was sent from here, so it holds no request and is no link of the record chain
    (no hashes, no signature)."""
    if state not in SUBMITTED:
        raise ValueError(f"a recorded operation opens at the authority's answer: {state!r}")
    return await _opened(session, company_id, document_id=document_id, kind=kind, number=number, state=state,
                         request=None, series=series, module=module, module_version=module_version, actor=actor,
                         authority_ref=dump_json({"reference": reference}))


def answer_refusal(first: Row, newest: Row) -> dict | None:
    """Why a person may not record the tax authority's answer on the operation opened by
    ``first`` (newest row ``newest``) now, None when they may: its answer never came
    (``outcome_unknown``), or it opened at an answer a person stated (``record_operation``),
    which they correct."""
    if newest.state == "outcome_unknown" or (first.state in SUBMITTED and newest.state in SUBMITTED):
        return None
    return catalog_refusal("compliance.outcome_not_unknown")


def submission_of(first: Row) -> dict:
    """What the operation opened by ``first`` submits, as frozen when it opened."""
    return json.loads(first.request)


def _of(company_id, operation_id: str | None):
    """A select of the rows of the company's operation: an operation is reached only through
    its own company, so another company's id finds nothing."""
    return select(Row).where(Row.company_id == company_id, Row.operation_id == operation_id)


async def opening(session: AsyncSession, company_id, operation_id: str | None) -> Row | None:
    """The row that opened the company's operation, None when the company has no such operation."""
    return await session.scalar(_of(company_id, operation_id).where(Row.seq == 1))


async def history(session: AsyncSession, company_id, operation_id: str) -> list[Row]:
    """Every row of the company's operation, oldest first."""
    return list((await session.execute(_of(company_id, operation_id).order_by(Row.seq))).scalars().all())


async def append_state(session: AsyncSession, company_id, operation_id: str, state: str, *,
                       response: str | None = None, authority_ref: str | None = None, actor: str | None = None,
                       at: datetime | None = None) -> Row:
    """Add ``state`` as the newest row of the company's operation, dated ``at`` (the scheduler's
    clock) when given."""
    if state not in STATES:
        raise ValueError(f"Unknown statutory operation state {state!r}")
    rows = await history(session, company_id, operation_id)
    if not rows:
        raise LookupError(f"No statutory operation {operation_id!r} in this company")
    first = rows[0]
    row = Row(company_id=first.company_id, operation_id=operation_id, seq=rows[-1].seq + 1,
              document_id=first.document_id, series=first.series, number=first.number, kind=first.kind, state=state,
              idempotency_key=first.idempotency_key, response=_capped(response), authority_ref=authority_ref,
              module=first.module, module_version=first.module_version, actor=actor)
    if at is not None:
        row.created_at = at
    session.add(row)
    await session.flush()
    return row


def newest_rows():
    """A select of the newest row of every operation (its state)."""
    latest = select(Row.operation_id, func.max(Row.seq).label("seq")).group_by(Row.operation_id).subquery()
    return select(Row).join(latest, and_(Row.operation_id == latest.c.operation_id, Row.seq == latest.c.seq))


async def newest(session: AsyncSession, company_id, operation_id: str) -> Row | None:
    """The newest row of the company's operation, None when the company has no such operation."""
    return await session.scalar(_of(company_id, operation_id).order_by(Row.seq.desc()).limit(1))


async def state(session: AsyncSession, company_id, operation_id: str) -> str | None:
    """The state of the company's operation (its newest row), None when it has no such operation."""
    row = await newest(session, company_id, operation_id)
    return row.state if row else None


async def for_document(session: AsyncSession, company_id, document_id: str) -> list[Row]:
    """The opening row of each operation on the company's document, oldest first."""
    return list((await session.execute(select(Row).where(
        Row.company_id == company_id, Row.document_id == document_id, Row.seq == 1).order_by(Row.id))).scalars().all())


async def any_opened(session: AsyncSession, company_id) -> bool:
    """Whether the company has ever opened a statutory operation."""
    return await session.scalar(select(Row.id).where(Row.company_id == company_id).limit(1)) is not None


async def open_operations(session: AsyncSession, company_id, module: str) -> list[Row]:
    """The newest row of each of the company's ``module`` operations still awaiting the authority,
    oldest first."""
    q = newest_rows().where(Row.company_id == company_id, Row.module == module, Row.state.in_(OPEN_STATES))
    return list((await session.execute(q.order_by(Row.id))).scalars().all())


async def listing(session: AsyncSession, company_id, *, state: str | None = None, start: date | None = None,
                  end: date | None = None) -> list[dict]:
    """The company's operations, newest first, each at its state: ``state`` filters it, ``start``
    and ``end`` the day it opened (UTC, both included)."""
    opened = aliased(Row)
    q = newest_rows().add_columns(opened.created_at).join(
        opened, and_(opened.operation_id == Row.operation_id, opened.seq == 1)).where(Row.company_id == company_id)
    if state:
        q = q.where(Row.state == state)
    if start:
        q = q.where(opened.created_at >= datetime.combine(start, time.min, timezone.utc))
    if end:
        q = q.where(opened.created_at < datetime.combine(end + timedelta(days=1), time.min, timezone.utc))
    return [{"operation_id": row.operation_id, "document_id": row.document_id, "kind": row.kind,
             "series": row.series, "number": row.number, "state": row.state, "message": row.response,
             "authority_ref": json.loads(row.authority_ref) if row.authority_ref else None,
             "module": row.module, "module_version": row.module_version,
             "opened_at": opened_at.isoformat(), "updated_at": row.created_at.isoformat()}
            for row, opened_at in (await session.execute(q.order_by(opened.id.desc()))).all()]


async def chain_breaks(session: AsyncSession, company_id) -> list[dict]:
    """Every record of the company whose previous-record hash is not the record hash before
    it in its series: ``{"series", "seq", "operation_id"}``, ``seq`` its place in the chain."""
    rows = (await session.execute(select(Row.series, Row.operation_id, Row.prev_hash, Row.record_hash).where(
        Row.company_id == company_id, _linked()).order_by(Row.series, Row.id))).all()
    breaks, expected, place, series = [], GENESIS, 0, None
    for row in rows:
        if row.series != series:
            expected, place, series = GENESIS, 0, row.series
        place += 1
        if row.prev_hash != expected:
            breaks.append({"series": row.series, "seq": place, "operation_id": row.operation_id})
        expected = row.record_hash
    return breaks
