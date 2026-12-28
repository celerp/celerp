# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Company-wide write serialization - one primitive for read-check-write sections."""

from __future__ import annotations

import asyncio
import json
import weakref

from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import get_history

from celerp.db import among
from celerp.models.company import Company
from celerp.models.projections import Projection

# The request's authorization (permissions.RequestAuthority), judged again the first time
# each transaction takes its company's lock; the refusal, once raised, blocks the commit.
AUTHORITY = "celerp_request_authority"
_REFUSED = "celerp_authority_refused"
# What the locks taken in this transaction proved or found, by kind and each with the
# (sub)transaction that took it, so a lock looks only at its own kind however many writes an
# import noted: "locked" (lock_company held its row, company id), "loaded" (locked_company,
# company id), "deleting" (lock_company_for_deletion holds its row, company id), "judged" (the
# authority judged again, company id as text), "modules" (the modules judged, (company id as
# text, names)), "held" (hold_company, company id), "wrote" (a flush wrote rows, None) and
# "locked_state" (each document lock_projections locked, as it stood then: (entity id, its
# state as JSON), read back by locked_state). PostgreSQL releases a lock taken in a savepoint
# when that savepoint rolls back, so what it proved goes with it (_proofs_released).
_PROOFS = "celerp_lock_proofs"


def note(session, kind: str, key) -> None:
    """Record *key* under *kind* for as long as the work of the current transaction or
    savepoint lasts: gone when that savepoint rolls back or the transaction ends."""
    sync = getattr(session, "sync_session", session)
    taken_in = sync.get_nested_transaction() or sync.get_transaction()
    session.info.setdefault(_PROOFS, {}).setdefault(kind, []).append((key, taken_in))


def noted(session, kind: str) -> list:
    return [key for key, _ in session.info.get(_PROOFS, {}).get(kind, ())]


async def lock_company(session: AsyncSession, *company_ids) -> bool:
    """Serialize a read-check-write section with every other holder for the company.
    Returns whether the company row was there to lock: a caller with no request
    authority to judge again (background work) must stop on False, as the company is
    gone and nothing may be written for it.

    Two concurrent writers that each check a condition and then write would both
    pass the check. Taking a row lock on the company makes the second writer wait
    for the first to commit, so it reads the committed state instead. The lock is
    held until the caller's transaction commits or rolls back.

    The mode is FOR NO KEY UPDATE, not FOR UPDATE. Every ledger insert takes an
    implicit foreign-key KEY SHARE lock on its company row and holds it to commit,
    so a plain FOR UPDATE here would have to upgrade past that share lock: two
    transactions that have each already emitted an event for the company both hold
    KEY SHARE and then block on each other's row lock, which PostgreSQL breaks by
    aborting one with a deadlock (40P01). FOR NO KEY UPDATE does not conflict with
    KEY SHARE, so the upgrade never happens, while it still conflicts with another
    FOR NO KEY UPDATE.

    It is also the company's chart lock: every change to an account row, and every
    posting's read of the accounts it posts to, is made under it, so a change checks the
    chart the previous one left and a posting's accounts stay as read until it commits.

    Canonical lock order: the module-state boundary when the caller holds it, then
    the company's module settings (judge_module_writes), then this lock, then any
    Projection or account row locks. Never acquire it after SELECT ... FOR UPDATE on a
    Projection.

    Several companies are locked in id order, so two callers taking an overlapping set
    meet in the same order: each company's module settings first, then every company row,
    and only then is the request judged again (its membership row is read under the lock),
    so no company lock is waited on while a membership row is held. Returns whether every
    company row was there.

    A company whose lock this transaction already holds (holds_company_lock: taken here or
    in a savepoint still open under it) is not asked for again: PostgreSQL holds the lock
    until the transaction ends or that savepoint rolls back, which drops the proof with it.
    """
    ids = sorted(set(company_ids), key=str)
    for company_id in ids:
        await judge_module_writes(session, company_id)
    held = [c for c in ids if holds_company_lock(session, c)]
    taken = []
    for company_id in ids:
        if company_id not in held and (await session.execute(
            select(Company.id).where(Company.id == company_id).with_for_update(key_share=True)
        )).first() is not None:
            taken.append(company_id)
    for company_id in taken:
        note(session, "locked", company_id)
    for company_id in ids:
        await _judge_authority_again(session, company_id)
    return len(held) + len(taken) == len(ids)


def holds_company(session, company_id) -> bool:
    """Whether this transaction holds the company's row exclusively: its lock or its
    deletion lock, which every company writer waits for."""
    return any(str(key) == str(company_id) for kind in ("locked", "deleting") for key in noted(session, kind))

async def judge_module_writes(session: AsyncSession, company_id) -> None:
    """Work inside a module was admitted before it ran (modules.boundary.module_use), and
    a module may have been turned off since. Before its first write to the company in a
    transaction, the work holds the company's module settings (share_company_modules,
    which turning a module off waits for and holds through its commit) and judges the
    modules it relies on against them as committed now. A refusal, ModuleBusy when a
    turn-off holds the settings past the request lock timeout, is kept until the
    transaction ends, as an authority refusal is. Nothing outside module work."""
    from celerp.modules.boundary import (
        ModuleBusy, ModuleRefused, modules_in_use, refuse_writes, refused_past_lock_timeout, require_on,
    )
    from celerp.modules.registry import share_company_modules

    names = modules_in_use(company_id)
    if not names:
        return
    done = frozenset().union(*(n for c, n in noted(session, "modules") if c == str(company_id)))
    if names <= done:
        return
    try:
        if not done:
            with refused_past_lock_timeout(lambda: ModuleBusy(min(names))):
                await share_company_modules(session, company_id)
        note(session, "modules", (str(company_id), names - done))
        row = (await session.execute(select(Company.settings).where(Company.id == company_id))).first()
        require_on(None if row is None else dict(row[0] or {}), *sorted(names))
    except ModuleRefused as exc:
        session.info[_REFUSED] = exc
        refuse_writes(exc)
        raise


async def judge_without_company_lock(session: AsyncSession, company_id) -> None:
    """Judge the request again, as the company lock does, for the one write that must not
    wait for that lock: a migration cancel (migrations.request_cancel), saved while the
    runner holds the lock through a batch. Without the company lock the membership is
    read as committed and not held (permissions.read_authority): a role change committed
    first refuses the cancel, and one still in flight is ordered after it."""
    await _judge_authority_again(session, company_id)


async def _judge_authority_again(session: AsyncSession, company_id) -> None:
    """A request was authorized before its handler ran, but a role, membership or
    permission change commits under this same lock, so a write that waited here may wake
    to authority it no longer has. The first lock of each transaction re-reads the
    caller's membership, role and the company settings and judges the request again
    (permissions.RequestAuthority.judge_again); every later gate then reads the fresh
    values. A refusal is kept until the transaction ends, so a caller that catches it and
    carries on still cannot commit what it wrote before or after."""
    authority = session.info.get(AUTHORITY)
    if authority is None or str(authority.company_id) != str(company_id):
        return
    if str(company_id) in noted(session, "judged"):
        return
    note(session, "judged", str(company_id))
    try:
        await authority.judge_again(session)
    except Exception as exc:
        session.info[_REFUSED] = exc
        raise


async def hold_company(session: AsyncSession, company_id) -> bool:
    """Keep the company from being deleted until the caller's transaction ends; False when
    it is already gone.

    For writing what belongs to a company outside the database (stored files, uploads,
    backups). A company reset deletes the company FOR UPDATE, which waits for every holder,
    and runs its file cleanup after it commits: a write made while holding is removed by
    that cleanup, and one that starts after the reset finds the company gone. The mode is
    FOR KEY SHARE, so holders never wait for each other or for ordinary company writers."""
    held = await session.scalar(
        select(Company.id).where(Company.id == company_id).with_for_update(read=True, key_share=True))
    note(session, "held", company_id)
    return held is not None


async def lock_company_for_deletion(session: AsyncSession, company_id) -> bool:
    """Take the company FOR UPDATE ahead of deleting it, waiting for every holder.
    False when the company is no longer there once the lock is free.

    Taken before any other lock on the company: a deleter that first held FOR NO KEY
    UPDATE and then asked for FOR UPDATE would deadlock with a holder (``hold_company``,
    or any ledger insert) that goes on to take ``lock_company`` for its own write."""
    found = (await session.execute(
        select(Company.id).where(Company.id == company_id).with_for_update())).first() is not None
    if found:
        note(session, "deleting", company_id)
    return found


async def lock_projections(session: AsyncSession, company_id, entity_ids) -> dict[str, Projection]:
    """Lock the company and its fund ledger, then the given Projection rows in entity-id order.

    The one way to take row locks for a write: company first, then the fund ledger when
    the company has funds turned on (journal_accounts.hold_fund_ledger: the posting that
    follows holds it shared anyway, and it ranks before every projection row), then rows
    sorted by entity id, so two writers sharing rows always meet in the same order. A
    caller locking documents and items takes the documents in one call and the items in
    a later one. populate_existing replaces any stale copy already in the session. Ids
    with no row are absent from the result.
    """
    from celerp.services.journal_accounts import hold_fund_ledger

    await hold_fund_ledger(session, company_id)
    want = sorted({str(e) for e in entity_ids if e})
    if not want:
        return {}
    rows = (await session.execute(
        select(Projection)
        .where(Projection.company_id == company_id, among(Projection.entity_id, want))
        .order_by(Projection.entity_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).scalars().all()
    for r in rows:
        if r.entity_type == "doc":
            note(session, "locked_state", (r.entity_id, json.dumps(r.state or {}, default=str)))
    return {r.entity_id: r for r in rows}


def locked_state(session, entity_id: str) -> dict | None:
    """The state a document had when this transaction first locked it (lock_projections): what
    it stands at again once a refusal rolls the transaction back. None when it was not locked."""
    first = next((state for eid, state in noted(session, "locked_state") if eid == entity_id), None)
    return None if first is None else json.loads(first)


async def locked_company(session: AsyncSession, company_id) -> Company | None:
    """Take the company lock, then load the company as the previous holder committed it.

    For a read-modify-write of the company row itself (its settings in particular):
    reading after the lock means a concurrent writer's change is built on, never
    overwritten by a stale copy.

    Company settings are one JSON value, so this is the only way to change them:
    a flush that changes the settings of a company not loaded here is refused.
    Document numbering keeps its counters in the settings and follows the same rule.
    """
    await lock_company(session, company_id)
    return await held_company(session, company_id)


async def held_company(session: AsyncSession, company_id) -> Company | None:
    """The company as the previous lock holder committed it, for a caller whose transaction
    already holds its lock (holds_company_lock): the event engine, which observes the lock and
    never takes it. A copy the session loaded before the lock is read again. None when the
    company is gone (lock_company found no row to lock)."""
    company = await session.get(Company, company_id, populate_existing=True)
    if company is None:
        return None
    if not holds_company_lock(session, company_id):
        raise RuntimeError(f"company {company_id} is read as locked without its lock")
    note(session, "loaded", company.id)
    return company


async def lock_fund_ledger(session: AsyncSession, company_id, *, shared: bool) -> None:
    """Serialize every fund cap with the postings of the company.

    A cap reads fund balances and then writes (a movement, the funds setting, a fund's
    archive), so it holds the ledger exclusively: the company lock first, then the
    company's fund advisory lock. Every posting in a company with funds holds the same
    advisory lock shared, after the company lock, so no posting is between its check and
    its commit while a cap runs, and postings never wait on each other. Both are held
    until the transaction ends. Lock order: company lock, fund ledger lock, projection
    rows, account share locks. SQLite writes one transaction at a time already."""
    if not shared:
        await lock_company(session, company_id)
    await hold_fund_lock(session, company_id, shared=shared)


async def hold_fund_lock(session: AsyncSession, company_id, *, shared: bool) -> None:
    """The fund advisory lock of lock_fund_ledger alone, for a caller that already holds
    the company lock (the event engine, which observes the company lock and never takes it
    on another writer's behalf)."""
    if session.get_bind().dialect.name == "postgresql":
        verb = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
        await session.execute(text(f"SELECT {verb}(hashtextextended(:k, 0))"), {"k": f"funds:{company_id}"})
    note(session, "funds", (str(company_id), shared))


def holds_fund_ledger(session, company_id) -> bool:
    """True when this transaction holds the company's fund ledger exclusively."""
    return (str(company_id), False) in noted(session, "funds")


def holds_company_lock(session, company_id) -> bool:
    """True when lock_company() found and locked the company in this transaction, judging
    the request's authority again, and PostgreSQL still holds the lock it took."""
    return str(company_id) in {str(c) for c in noted(session, "locked")}


def holds_locked_company(session, company_id) -> bool:
    """True when locked_company() loaded the company in this transaction and its lock still
    holds: the session's copy of the row is as the previous lock holder committed it. A copy
    loaded before a bare lock_company() may be stale."""
    return str(company_id) in {str(c) for c in noted(session, "loaded")}


@event.listens_for(Session, "before_flush")
def _settings_change_needs_the_lock(session: Session, flush_context, instances) -> None:
    for obj in session.dirty:
        if isinstance(obj, Company) and not holds_locked_company(session, obj.id) \
                and get_history(obj, "settings").has_changes():
            raise RuntimeError(
                f"Company {obj.id} settings changed without locked_company(); load the company "
                "with it before reading the settings to change"
            )


@event.listens_for(Session, "before_commit")
def _refused_authority_never_commits(session: Session) -> None:
    refused = session.info.get(_REFUSED)
    # Savepoint releases fire this too; only the outer commit makes anything durable.
    if refused is not None and not session.in_nested_transaction():
        raise refused


# The sessions each task has begun a transaction in, read by holds_transaction: no external
# send may wait on the network while its caller holds a transaction, and with it any lock.
_BEGUN: "weakref.WeakKeyDictionary[asyncio.Task, weakref.WeakSet[Session]]" = weakref.WeakKeyDictionary()


@event.listens_for(Session, "after_begin")
def _transaction_begun(session: Session, transaction, connection) -> None:
    try:
        task = asyncio.current_task()
    except RuntimeError:  # no event loop: a synchronous caller, which sends nothing
        return
    if task is not None:
        _BEGUN.setdefault(task, weakref.WeakSet()).add(session)


def holds_transaction() -> bool:
    """Whether the running task holds a database transaction open in any session, and with it
    every lock the transaction took (the company lock among them) until it ends."""
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return False
    return any(s.in_transaction() for s in _BEGUN.get(task, ()))


def refuse_held_transaction(what: str) -> None:
    """Refuse ``what``, an external send, while the caller holds a transaction: a send waits on
    the network, and every writer of the company would wait on the locks held through it."""
    if holds_transaction():
        raise RuntimeError(f"{what} while a database transaction is open: commit before sending")


def holds_work(session) -> bool:
    """Whether *session*'s transaction wrote (flushed or pending) or holds its company
    (hold_company): ending it would commit a write early or drop a hold its caller still counts
    on. A lock taken only to check (locked_company) is not counted: its proof ends with the
    transaction, so the next writer takes it again."""
    return bool(session.new or session.dirty or session.deleted
                or noted(session, "wrote") or noted(session, "held"))


def _wrote(session: Session) -> None:
    taken_in = session.get_nested_transaction() or session.get_transaction()
    # The open savepoint's note is the last one: an import writes each row in a savepoint of
    # its own, so reading the earlier ones too would cost the square of its rows.
    notes = session.info.get(_PROOFS, {}).get("wrote")
    if not notes or notes[-1][1] is not taken_in:
        note(session, "wrote", None)


@event.listens_for(Session, "after_flush")
def _flushed(session: Session, flush_context) -> None:
    _wrote(session)


@event.listens_for(Session, "do_orm_execute")
def _executed(state) -> None:
    if state.is_insert or state.is_update or state.is_delete:
        _wrote(state.session)


async def end_before_waiting(session: AsyncSession, what: str) -> None:
    """End *session*'s transaction before ``what`` waits on the client, so no lock or pool slot
    is held through the wait (refuse_held_transaction then checks every other session). Only
    reads end here: a transaction that holds_work is refused, as ending it would drop what its
    caller still counts on (a company hold, a write not yet committed)."""
    if holds_work(session):
        raise RuntimeError(f"{what} after the transaction wrote or held its company: wait before writing")
    await session.commit()
    refuse_held_transaction(what)


@event.listens_for(Session, "after_transaction_end")
def _lock_released(session: Session, transaction) -> None:
    if transaction.parent is None:
        session.info.pop(_PROOFS, None)
        session.info.pop(_REFUSED, None)


@event.listens_for(Session, "after_soft_rollback")
def _proofs_released(session: Session, transaction) -> None:
    """A rolled-back savepoint released the locks taken in it and in the savepoints it
    contained, so the next lock judges again. A released savepoint's locks pass to its
    parent, as its proofs do. A refusal stays until the outer transaction ends."""
    boundary = transaction
    while boundary.parent is not None and not boundary.nested:
        boundary = boundary.parent
    proofs = session.info.get(_PROOFS)
    if not proofs:
        return

    def _inside(taken_in) -> bool:
        while taken_in is not None:
            if taken_in is boundary:
                return True
            taken_in = taken_in.parent
        return False

    for taken in proofs.values():
        taken[:] = [p for p in taken if not _inside(p[1])]
