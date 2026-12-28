# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The one boundary connector work runs in.

`connector_execution(...)` admits the work, checks in one short transaction that the
connection is this company's and that the work may run now (`eligible`), and takes a
lease on the resources it writes. While it runs:

- every database transaction the execution's task uses is fenced at its first
  statement: it holds the lease rows in KEY SHARE and checks they still name this
  holder and generation, so a holder whose lease was taken over can never commit;
- a write outside any Session, or from a task the execution spawned, is refused;
- every call to the store first checks the lease is still alive by the database
  clock, and no store call is made while a fenced transaction is open.

A webhook, schedule tick or queue row that finds the resource held records a rerun on
the heartbeat row. Only an execution that runs the work clears it: the holder takes it
when it releases the resource and runs the resource's sync once more first; one with no
live holder (its holder crashed, or admission was full) is run by the sweeper within a
tick. An elapsed time never ends a lease: a holder that keeps renewing keeps it."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
import weakref
from collections.abc import AsyncIterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlalchemy.pool import Pool

from celerp.accounting_roles import refusal_detail
from celerp.capacity import REQUEST_DB_MAX_OVERFLOW

log = logging.getLogger(__name__)

TTL = timedelta(minutes=5)
RENEW_EVERY = 60.0
RENEW_RETRY = 10.0
# Longer than a connector HTTP call can take, so a call started just before this
# point ends before another holder can take the lease over.
MARGIN = timedelta(seconds=45)
# The request pool's overflow is kept for background work; one overflow connection
# stays free for the relay and sign-in.
EXECUTION_SLOTS = max(1, REQUEST_DB_MAX_OVERFLOW - 1)
# How often the sweeper looks for reruns no live execution holds.
SWEEP_EVERY = 60.0
# Reruns a holder runs before it releases; more recorded meanwhile go to the sweeper.
_RERUN_ROUNDS = 3
# Deferred work that did not complete waits SWEEP_EVERY * 2^attempts before it is tried again, at most this.
_RERUN_BACKOFF_MAX = timedelta(hours=1)
# Queued work whose resource another execution holds is tried again this much later; no attempt is counted.
_BUSY_WAIT = timedelta(seconds=30)
class Paced(NamedTuple):
    """One table of deferred connector work: its attempt count and the time it is tried
    again (_pace is the only writer of both), and whether its rows are written under the
    company's lock, taken first (the heartbeats are lease rows, ranked before that lock)."""
    attempts: str
    retry_at: str
    company_lock: bool


# The deferred connector work Celerp tries again by itself, by table. resume_reruns ends
# every wait of every table here, so a table added here is resumed with the rest.
PACED = {
    "connector_execution_heartbeats": Paced("rerun_attempts", "rerun_retry_at", company_lock=False),
    "connector_first_syncs": Paced("retry_count", "next_attempt_at", company_lock=True),
    "outbound_queue": Paced("retry_count", "next_retry_at", company_lock=True),
}
# The pacing of deferred work refused for each reason an execution is refused with: "drop" when
# the directions no longer call for the work (the person is told where they see the work),
# "park" when only the person can clear the cause (it waits for their own work, a new store
# binding or their try now, recorded where they see it), "retry" when the cause can clear on
# its own (it waits its backoff).
REFUSALS = {
    "direction_off": "drop",
    "first_sync_missing": "park",
    "first_sync_not_started": "park",
    "products_need_attention": "park",
    "store_changed": "park",
    "account_shared": "park",
    "store_sync_refused": "park",
    "first_sync_not_finished": "retry",
    "not_connected": "retry",
    "relay_unavailable": "retry",
    "store_unchecked": "retry",
}
# The refusals a sync records on each entity's sync history, so the person sees why: the
# store is not the one the records came from, or it could not be asked; card payments for
# another company go to the account (relay_token.AccountShared); the relay holds the
# connection but refuses its sync (relay_token.StoreSyncRefused).
SHOWN_REFUSALS = ("store_changed", "store_unchecked", "account_shared", "store_sync_refused")
# The words for each refusal above, with what to do (a test holds every reason in REFUSALS
# to one here): a refusal raised with no keyed detail of its own is stored as this.
REFUSAL_KEYS = {
    "account_shared": "connectors.account_shared",
    "direction_off": "connectors.fail_direction",
    "first_sync_missing": "connectors.fail_first_sync_not_started",
    "first_sync_not_started": "connectors.fail_first_sync_not_started",
    "first_sync_not_finished": "connectors.fail_first_sync_not_finished",
    "not_connected": "connectors.fail_not_connected",
    "products_need_attention": "connectors.fail_products_need_attention",
    "relay_unavailable": "connectors.fail_relay_unavailable",
    "store_changed": "connectors.fail_store_changed",
    "store_unchecked": "connectors.fail_store_unchecked",
    "store_sync_refused": "connectors.fail_store_sync_refused",
}
# Work a person starts that reaches the store: once it has proved the store, the connection's
# deferred work waiting for a retry time or parked is due (resume_reruns).
PERSON_PURPOSES = ("first_sync", "manual_sync", "item_publish")
# A lifecycle transaction never waits longer than this for a lock or a statement.
_INTERNAL_LOCK_TIMEOUT_MS = 5000
_LOCK_NOT_AVAILABLE = "55P03"

PURPOSES = ("first_sync", "manual_sync", "schedule", "webhook", "outbound_queue",
            "item_publish", "item_flags", "undo", "resolve", "webhooks", "rerun")
# Work that changes only Celerp's records: it holds no store credentials, so it runs
# while the relay is unreachable, and any store call inside it is refused.
LOCAL_PURPOSES = ("undo", "resolve", "item_flags")
WEBHOOKS = "webhooks"


class ExecutionError(RuntimeError):
    """Connector work could not run, or must stop."""


class ExecutionBusy(ExecutionError):
    """Another execution holds one of the resources."""


class ExecutionRefused(ExecutionError):
    """The connection is not in a state where this work may run. ``reason`` names why and
    is its text; ``detail``, when given, is the keyed refusal the person is told (a
    ``refusal``, naming what only the place that refused knows); without it the person is
    told the words for ``reason`` (execution_refusal)."""

    def __init__(self, reason: str, detail: dict | None = None) -> None:
        if reason not in REFUSALS:
            raise ValueError(f"unknown execution refusal {reason!r}")
        if detail is not None and not _is_refusal(detail):
            raise TypeError(f"an execution refusal's detail is a keyed refusal, not {detail!r}")
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _is_refusal(detail) -> bool:
    """Whether ``detail`` is a keyed refusal (a ``refusal``)."""
    return isinstance(detail, dict) and bool(detail.get("message_key"))


def execution_refusal(exc: ExecutionRefused, connector_name: str) -> dict:
    """The keyed refusal a person is told for ``exc``: its own detail, or the words for its
    reason when it was raised with none."""
    from celerp.accounting_roles import catalog_refusal
    from celerp.connectors.registry import service_name

    return exc.detail or catalog_refusal(REFUSAL_KEYS[exc.reason], service=service_name(connector_name),
                                         companies=catalog_refusal("connectors.another_company"))


def stored_refusal(exc: BaseException, connector_name: str) -> dict | str:
    """What a sync run, a first sync or a queued change keeps of ``exc``, so every reader
    shows the reason and what to do in the reader's own language: a refusal is kept as its
    keyed refusal (code, English, params), an execution refusal as execution_refusal;
    anything else as its text."""
    from celerp.error_body import as_refusal

    if isinstance(exc, ExecutionRefused):
        return execution_refusal(exc, connector_name)
    detail = as_refusal(refusal_detail(exc))
    return detail if _is_refusal(detail) else str(exc)


def stored_line(exc: BaseException, connector_name: str, about: str = "") -> str:
    """One error line a sync or a queued change keeps of ``exc``, after what it was about
    ("SKU A-1"): a refusal as its keyed refusal's JSON (stored_refusal), which the card
    reads back in the reader's own language; anything else as its text."""
    return reason_line(stored_refusal(exc, connector_name), about)


def reason_line(stored: dict | str, about: str = "") -> str:
    """The error line of a reason already kept by stored_refusal."""
    from celerp.json_text import dump_json

    text = dump_json(stored) if isinstance(stored, dict) else stored
    return (f"{about}: {text}" if about else text)[:2000]


class AdmissionBusy(ExecutionError):
    """Every execution slot is in use."""


class LeaseLost(ExecutionError):
    """The lease was taken over or expired; nothing more may be written."""


class NestedExecutionError(ExecutionError):
    """An execution asked for resources its own task does not hold."""


class SpawnedTaskWrite(ExecutionError):
    """A task spawned inside an execution wrote without opening its own."""


class UnfencedWrite(ExecutionError):
    """A write inside an execution ran on a transaction that was never fenced."""


class ExecutionPoolBudget(ExecutionError):
    """An execution checked out a second request connection while holding one."""


class RemoteCallInTransaction(ExecutionError):
    """A store call was made while a fenced transaction was open."""


class RemoteCallOutsideExecution(ExecutionError):
    """A store change with no execution running, or any store call inside Celerp-only work."""


class RerunIncomplete(ExecutionError):
    """The rerun's sync ran and did not complete."""


def execution_resource(kind: str, name: str | None) -> str:
    """The lease resource one piece of connector work writes.

    ``kind`` is "entity" for a sync entity (products and products_out are both
    "products"), "outbound" for an outbound queue type, or "webhooks"."""
    if kind == "entity":
        return str(name).removesuffix("_out")
    if kind == "outbound":
        return {"inventory": "inventory", "invoice": "invoices"}[str(name)]
    if kind == WEBHOOKS:
        return WEBHOOKS
    raise ValueError(f"unknown execution resource kind {kind!r}")


def plan_resources(connector, directions: dict | None) -> list[str]:
    """Every resource the syncs these directions run write."""
    from celerp.connectors.sync_runner import sync_plan

    return sorted({execution_resource("entity", e) for e in sync_plan(connector, directions)})


def _sends(connector, directions: dict | None, resource: str) -> bool:
    """Whether a sync these directions run sends ``resource`` to the store."""
    from celerp.connectors.sync_runner import OUTBOUND_ENTITIES, sync_plan

    return any(entity in OUTBOUND_ENTITIES and execution_resource("entity", entity) == resource
               for entity in sync_plan(connector, directions))


def eligible(connector, config, first_sync, purpose: str, resource: str) -> str | None:
    """Why ``purpose`` may not write ``resource`` of this connection now, or None.

    The single answer manual syncs, schedules, webhooks, the outbound queue, item
    publishing, undo, conflict resolution and the first sync all take."""
    from celerp.models.connector_first_sync import ENDED_STATES

    if purpose not in PURPOSES:
        raise ValueError(f"unknown execution purpose {purpose!r}")
    if config is None:
        return "not_connected"
    if first_sync is None:
        return "first_sync_missing"
    state = first_sync.state
    progress = (first_sync.progress or {}).get(resource) or {}
    if purpose == "first_sync":
        if not connector.reviewed_first_sync or state not in ("starting", "running"):
            return "first_sync_not_started"
        return None
    if purpose in LOCAL_PURPOSES:
        return None if state in ENDED_STATES else "first_sync_not_finished"
    if resource == WEBHOOKS:
        return None if state != "pending" else "first_sync_not_started"
    if purpose == "item_publish":
        if progress.get("state") == "failed" or (state == "failed" and progress.get("state") != "completed"):
            return "products_need_attention"
        if state != "completed" and progress.get("state") != "completed":
            return "first_sync_not_finished"
    elif state != "completed" and not (
            state == "failed" and progress.get("state") == "completed" and purpose != "outbound_queue"
            and not _sends(connector, config.entity_directions, resource)):
        # What came in completely keeps coming in while another part waits to be tried
        # again; nothing is sent to the store before the whole first sync has settled.
        return "first_sync_not_finished"
    if resource not in plan_resources(connector, config.entity_directions):
        return "direction_off"
    return None


async def first_sync_state(session, company_id, connector: str) -> str | None:
    """The connection's first-sync state (FIRST_SYNC_STATES), None without a record."""
    from celerp.models.connector_first_sync import ConnectorFirstSync

    return await session.scalar(sa.select(ConnectorFirstSync.state).where(
        ConnectorFirstSync.company_id == str(company_id), ConnectorFirstSync.connector == connector))


@dataclass(eq=False)
class Execution:
    company_id: str
    connector: str
    purpose: str
    resources: list[str]
    holder: uuid.UUID = field(default_factory=uuid.uuid4)
    generations: dict[str, int] = field(default_factory=dict)
    confirmed_expiry: datetime | None = None
    # database clock minus local clock, measured at the last renewal
    clock_skew: timedelta = timedelta(0)
    lost: bool = False
    ctx: object | None = None
    task: asyncio.Task | None = None
    # connections its own task has checked out of a pool and not yet returned
    pool_connections: int = 0
    _open: "weakref.WeakSet" = field(default_factory=weakref.WeakSet)

    # -- the lease, as the store sees it ---------------------------------------

    def _db_now(self) -> datetime:
        return datetime.now(timezone.utc) + self.clock_skew

    def check_alive(self) -> None:
        """Refuse when the lease may no longer be ours by the time a store call ends."""
        if self.lost or self.confirmed_expiry is None or self._db_now() >= self.confirmed_expiry - MARGIN:
            self.lost = True
            raise LeaseLost(f"{self.connector} lease for {', '.join(self.resources)} is no longer held")

    def require(self, resource: str) -> None:
        if resource not in self.resources:
            raise NestedExecutionError(f"this execution does not hold {resource!r}")

    def has_open_transaction(self) -> bool:
        return any(tx.is_active for tx in list(self._open))

    # -- fence ------------------------------------------------------------------

    def fence(self, conn) -> None:
        """Fence a Core connection's transaction (sync Connection or its run_sync side)."""
        conn = getattr(conn, "sync_connection", conn)
        tx = conn.get_transaction()
        if tx is not None and tx in _FENCED:
            return
        if not self.resources:
            raise LeaseLost("this execution holds no resource any more")
        if self.lost:
            raise LeaseLost("this execution's lease is lost")
        if conn.dialect.name != "sqlite":
            rows = conn.execute(sa.text(
                "SELECT resource, generation, holder FROM connector_execution_leases "
                "WHERE company_id = :c AND connector = :k AND resource IN :r "
                "ORDER BY resource FOR KEY SHARE"
            ).bindparams(sa.bindparam("r", expanding=True)),
                {"c": self.company_id, "k": self.connector, "r": list(self.resources)}).all()
            held = {r.resource: (int(r.generation), uuid.UUID(str(r.holder)) if r.holder else None)
                    for r in rows}
            if any(held.get(res) != (self.generations[res], self.holder) for res in self.resources):
                self.lost = True
                raise LeaseLost(f"{self.connector} lease for {', '.join(self.resources)} was taken over")
        tx = conn.get_transaction()
        _FENCED[tx] = self
        self._open.add(tx)


_CURRENT: ContextVar[Execution | None] = ContextVar("connector_execution", default=None)
# Set while this module runs its own lease transactions, which are never fenced.
_INTERNAL: ContextVar[bool] = ContextVar("connector_execution_internal", default=False)
# Set while work inside an execution only reads before any write (unfenced_reads).
_UNFENCED: ContextVar[bool] = ContextVar("connector_execution_unfenced", default=False)
# Set while a disconnect removes what it registered in the store (store_teardown).
_TEARDOWN: ContextVar[bool] = ContextVar("connector_store_teardown", default=False)
_FENCED: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_SLOTS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


def current() -> Execution | None:
    """The execution the current task runs, if any."""
    ex = _CURRENT.get()
    if ex is None or _INTERNAL.get():
        return None
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return ex if ex.task is task else None


@contextlib.contextmanager
def unfenced_reads():
    """Run the block's transactions without the lease fence, for reads that must take
    locks ranked before the lease rows (a module admission's instance-wide locks). Its
    writes still need the fence, so one is refused as unfenced."""
    token = _UNFENCED.set(True)
    try:
        yield
    finally:
        _UNFENCED.reset(token)


@contextlib.contextmanager
def store_teardown():
    """A disconnect's store cleanup: its caller holds the connection exclusively and
    refused every live execution, so no execution can start meanwhile."""
    token = _TEARDOWN.set(True)
    try:
        yield
    finally:
        _TEARDOWN.reset(token)


@contextlib.contextmanager
def _internal():
    token = _INTERNAL.set(True)
    try:
        yield
    finally:
        _INTERNAL.reset(token)


def _slots() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _SLOTS.get(loop)
    if sem is None:
        sem = _SLOTS[loop] = asyncio.Semaphore(EXECUTION_SLOTS)
    return sem


# -- guards on every session and engine -------------------------------------------

def _fence_session(session: Session) -> None:
    ex = current()
    if ex is None or _UNFENCED.get():
        return
    ex.fence(session.connection())


@event.listens_for(Session, "do_orm_execute")
def _on_orm_execute(state) -> None:
    _fence_session(state.session)


@event.listens_for(Session, "before_flush")
def _on_flush(session, _flush_context, _instances) -> None:
    _fence_session(session)


_READ_PREFIXES = ("SELECT", "WITH", "SHOW", "SET ", "SAVEPOINT", "RELEASE", "ROLLBACK", "BEGIN", "COMMIT")


@event.listens_for(Engine, "before_cursor_execute")
def _on_cursor_execute(conn, _cursor, statement, _params, _context, _executemany) -> None:
    ex = _CURRENT.get()
    if ex is None or _INTERNAL.get():
        return
    if statement.lstrip().upper().startswith(_READ_PREFIXES):
        return
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    if ex.task is not task:
        raise SpawnedTaskWrite(
            f"a task spawned inside a {ex.connector} execution wrote without opening its own")
    if conn.get_transaction() not in _FENCED:
        raise UnfencedWrite(f"a write inside a {ex.connector} execution was not fenced")


@event.listens_for(Pool, "checkout")
def _on_checkout(_dbapi_connection, record, _proxy) -> None:
    """An execution's transactions are sequential, so it holds one connection at a
    time; a second at once is a nested session that could wait on the pool forever."""
    ex = current()
    if ex is None:
        return
    if ex.pool_connections >= 1:
        raise ExecutionPoolBudget(
            f"a {ex.connector} execution opened a second database connection while holding one")
    ex.pool_connections += 1
    record.info["connector_execution"] = ex


@event.listens_for(Pool, "checkin")
@event.listens_for(Pool, "detach")
def _on_checkin(_dbapi_connection, record) -> None:
    ex = record.info.pop("connector_execution", None)
    if ex is not None:
        ex.pool_connections -= 1


def before_remote_call(method: str, *, require_execution: bool = False, reads: bool = False) -> None:
    """Called by the connector HTTP client before every store request. A store client
    (``require_execution``) changes nothing outside an execution, except the store
    teardown of a disconnect, which runs while no execution can start. A GET reads, and
    so does a request its sender marks ``reads`` (a GraphQL query sent as POST)."""
    ex = current()
    if ex is None:
        if require_execution and method.upper() != "GET" and not reads and not _TEARDOWN.get():
            raise RemoteCallOutsideExecution(f"{method} to the store outside a connector execution")
        return
    if ex.purpose in LOCAL_PURPOSES:
        raise RemoteCallOutsideExecution(f"{method} to the store inside {ex.purpose}, which is Celerp-only work")
    if ex.has_open_transaction():
        raise RemoteCallInTransaction(
            f"{method} to the store while a {ex.connector} transaction is open")
    ex.check_alive()


@contextlib.asynccontextmanager
async def identity_lock(key: str) -> AsyncIterator[None]:
    """Serialize the sends of one remote identity across workers, with no transaction
    open in the task: a session-level advisory lock on the boundary's own
    autocommit connection, held across the fresh read, the remote write and the
    result, and released after them."""
    ex = current()
    if ex is not None and ex.has_open_transaction():
        raise RemoteCallInTransaction("an identity lock is taken with no transaction open")
    import celerp.db as db

    with _internal():
        conn = await db.lifecycle_engine.connect()
    try:
        postgres = conn.dialect.name != "sqlite"
        if postgres:
            with _internal():
                conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
                await conn.execute(sa.text("SELECT pg_advisory_lock(hashtextextended(:k, 0))"), {"k": key})
        try:
            yield
        finally:
            if postgres:
                with _internal():
                    await conn.execute(sa.text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))"), {"k": key})
    finally:
        with _internal():
            await conn.close()


# -- lease transactions ---------------------------------------------------------------

def _sessions():
    import celerp.db as db
    return db.SessionLocal


def _lifecycle_sessions():
    import celerp.db as db
    return db.LifecycleSessionLocal


async def _bound(session) -> bool:
    """Bound this lifecycle transaction's waits; False on SQLite, which has none."""
    if session.get_bind().dialect.name == "sqlite":
        return False
    await session.execute(sa.text(f"SET LOCAL lock_timeout = '{_INTERNAL_LOCK_TIMEOUT_MS}ms'"))
    await session.execute(sa.text(f"SET LOCAL statement_timeout = '{2 * _INTERNAL_LOCK_TIMEOUT_MS}ms'"))
    return True


def _key(ex_or_company, connector=None, resources=None) -> dict:
    if isinstance(ex_or_company, Execution):
        ex = ex_or_company
        return {"c": ex.company_id, "k": ex.connector, "r": list(resources or ex.resources)}
    return {"c": str(ex_or_company), "k": connector, "r": list(resources or [])}


_IN = sa.bindparam("r", expanding=True)


async def _ensure_rows(session, key: dict) -> None:
    for table in ("connector_execution_leases", "connector_execution_heartbeats"):
        for resource in key["r"]:
            await session.execute(sa.text(
                f"INSERT INTO {table} (company_id, connector, resource) VALUES (:c, :k, :res) "
                "ON CONFLICT DO NOTHING"), {"c": key["c"], "k": key["k"], "res": resource})


def _is_lock_timeout(exc: DBAPIError) -> bool:
    from celerp.db import sqlstate
    return sqlstate(exc) == _LOCK_NOT_AVAILABLE


async def _acquire(ex: Execution, connector) -> None:
    """The guard and the lease, in one short transaction."""
    from celerp.connectors.ownership import ConnectorBusyError, lock_connector_operation
    from celerp.models.connector_first_sync import ConnectorFirstSync

    async with _sessions()() as s:
        postgres = await _bound(s)
        try:
            config = await lock_connector_operation(s, ex.company_id, ex.connector, require_owner=True)
            first_sync = await s.get(ConnectorFirstSync, (ex.company_id, ex.connector))
            for resource in ex.resources:
                reason = eligible(connector, config, first_sync, ex.purpose, resource)
                if reason is not None:
                    raise ExecutionRefused(reason)
            key = _key(ex)
            await _ensure_rows(s, key)
            nowait = " NOWAIT" if postgres else ""
            lock = " FOR UPDATE" if postgres else ""
            leases = (await s.execute(sa.text(
                "SELECT resource, generation, holder FROM connector_execution_leases "
                "WHERE company_id = :c AND connector = :k AND resource IN :r ORDER BY resource"
                + lock + nowait).bindparams(_IN), key)).all()
            beats = (await s.execute(sa.text(
                "SELECT resource, holder, expires_at, now() AS db_now FROM connector_execution_heartbeats "
                "WHERE company_id = :c AND connector = :k AND resource IN :r ORDER BY resource"
                + lock).bindparams(_IN), key)).all()
        except DBAPIError as exc:
            await s.rollback()
            if _is_lock_timeout(exc):
                raise ExecutionBusy(f"{ex.connector} is busy") from exc
            raise
        except ConnectorBusyError as exc:
            await s.rollback()
            raise ExecutionBusy(refusal_detail(exc)) from exc
        for beat in beats:
            expires = _aware(beat.expires_at)
            if beat.holder is not None and expires is not None and expires > _aware(beat.db_now):
                await s.rollback()
                raise ExecutionBusy(f"{ex.connector} {beat.resource} is being synced")
        ex.generations = {row.resource: int(row.generation) + 1 for row in leases}
        await s.execute(sa.text(
            "UPDATE connector_execution_leases SET generation = generation + 1, holder = :h "
            "WHERE company_id = :c AND connector = :k AND resource IN :r").bindparams(_IN),
            {**key, "h": ex.holder})
        row = (await s.execute(sa.text(
            "UPDATE connector_execution_heartbeats SET holder = :h, expires_at = now() + :ttl "
            "WHERE company_id = :c AND connector = :k AND resource IN :r "
            "RETURNING expires_at, now() AS db_now").bindparams(_IN),
            {**key, "h": ex.holder, "ttl": TTL})).first()
        await s.commit()
    _confirm(ex, row.expires_at, row.db_now)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _confirm(ex: Execution, expires_at, db_now) -> None:
    ex.confirmed_expiry = _aware(expires_at)
    ex.clock_skew = _aware(db_now) - datetime.now(timezone.utc)


async def _renew_once(ex: Execution) -> bool:
    async with _lifecycle_sessions()() as s:
        await _bound(s)
        row = (await s.execute(sa.text(
            "UPDATE connector_execution_heartbeats SET expires_at = now() + :ttl "
            "WHERE company_id = :c AND connector = :k AND resource IN :r "
            "AND holder = :h AND expires_at > now() RETURNING expires_at, now() AS db_now"
        ).bindparams(_IN), {**_key(ex), "h": ex.holder, "ttl": TTL})).all()
        await s.commit()
    if len(row) != len(ex.resources):
        ex.lost = True
        return False
    _confirm(ex, min(r.expires_at for r in row), row[0].db_now)
    return True


async def _renewal(ex: Execution) -> None:
    """Keep the heartbeat ahead of the TTL; mark the lease lost when it cannot be."""
    with _internal():
        loop = asyncio.get_running_loop()
        while not ex.lost and ex.resources:
            deadline = (ex.confirmed_expiry - MARGIN - ex._db_now()).total_seconds()
            timer = loop.call_later(max(deadline, 0), setattr, ex, "lost", True)
            try:
                await asyncio.sleep(RENEW_EVERY)
                while not ex.lost and ex.resources:
                    try:
                        if await _renew_once(ex):
                            break
                        return
                    except Exception as exc:  # retried until the deadline marks it lost
                        log.warning("renewing the %s lease failed: %s", ex.connector, exc)
                        await asyncio.sleep(RENEW_RETRY)
            finally:
                timer.cancel()


async def release(ex: Execution, resource: str) -> None:
    """Release one resource before the execution ends (a first sync releases each
    resource as its phase completes). A rerun recorded meanwhile stays on the
    heartbeat row, and the sweeper runs it."""
    ex.require(resource)
    await _release(ex, [resource])


async def _release(ex: Execution, resources: list[str], connector=None) -> dict[str, int]:
    """Release ``resources`` and return the ones kept, each with the rerun generation the
    holder is to run. With ``connector``, a resource whose pending rerun may run now (past
    any retry time a failed attempt set; for
    the webhooks, also a dirty mark on the config, past the same retry time) is kept for the holder to run before
    it releases it; the request stays pending until that work completes (``_ack_rerun``),
    so a holder that dies first leaves it to the sweeper. A rerun the directions no
    longer call for is acknowledged (dropped). Released resources leave ``ex.resources``
    before any later transaction begins."""
    from celerp.models.connector_config import ConnectorConfig
    from celerp.models.connector_first_sync import ConnectorFirstSync

    taken: dict[str, int] = {}
    with _internal():
        async with _sessions()() as s:
            # Lease rows before heartbeat rows, each in resource order, as _acquire takes them.
            lock = " ORDER BY resource FOR UPDATE" if await _bound(s) else ""
            key = _key(ex, resources=sorted(resources))
            await s.execute(sa.text(
                "SELECT resource FROM connector_execution_leases WHERE company_id = :c "
                "AND connector = :k AND resource IN :r" + lock).bindparams(_IN), key)
            beats = (await s.execute(sa.text(
                "SELECT resource, holder, rerun_requested, rerun_done FROM connector_execution_heartbeats "
                "WHERE company_id = :c AND connector = :k AND resource IN :r "
                "AND (rerun_retry_at IS NULL OR rerun_retry_at <= now())" + lock).bindparams(_IN), key)).all()
            due = {b.resource for b in beats}
            generation = {b.resource: int(b.rerun_requested) for b in beats
                          if b.rerun_requested > b.rerun_done
                          and b.holder is not None and uuid.UUID(str(b.holder)) == ex.holder}
            pending = list(generation)
            config = None
            if connector is not None and not ex.lost and (pending or WEBHOOKS in resources):
                config = await s.scalar(sa.select(ConnectorConfig).where(
                    ConnectorConfig.company_id == ex.company_id, ConnectorConfig.connector == ex.connector))
                if WEBHOOKS in due and WEBHOOKS not in pending and config is not None \
                        and config.webhooks_dirty:
                    pending.append(WEBHOOKS)
            if pending and config is not None:
                first_sync = await s.get(ConnectorFirstSync, (ex.company_id, ex.connector))
                reasons = {r: eligible(connector, config, first_sync, "rerun", r) for r in pending}
                taken = {r: generation.get(r, 0) for r in pending if reasons[r] is None}
                for r in pending:
                    if reasons[r] is not None and refusal_drops_work(reasons[r]):
                        await _ack_rerun(s, ex, r, generation.get(r, 0))
            for resource in resources:
                if resource in taken:
                    continue
                await s.execute(sa.text(
                    "UPDATE connector_execution_leases SET holder = NULL WHERE company_id = :c "
                    "AND connector = :k AND resource = :res AND holder = :h AND generation = :g"),
                    {"c": ex.company_id, "k": ex.connector, "res": resource, "h": ex.holder,
                     "g": ex.generations[resource]})
                await s.execute(sa.text(
                    "UPDATE connector_execution_heartbeats SET holder = NULL, expires_at = NULL "
                    "WHERE company_id = :c AND connector = :k AND resource = :res AND holder = :h"),
                    {"c": ex.company_id, "k": ex.connector, "res": resource, "h": ex.holder})
            await s.commit()
    for resource in resources:
        if resource not in taken:
            ex.resources.remove(resource)
    return taken


async def _ack_rerun(s, ex: Execution, resource: str, generation: int, *, alone: bool = False) -> None:
    """Acknowledge the reruns up to ``generation`` of a resource this holder holds; a
    newer request keeps it pending. With ``alone``, only when no older request is pending:
    a delivery's own sync acknowledges its own request, never an older one that asked for
    the reconciliation pass, which the holder or the sweeper still runs."""
    key = {"c": str(ex.company_id), "k": ex.connector, "res": resource, "h": ex.holder}
    done = await s.execute(sa.text(
        "UPDATE connector_execution_heartbeats SET rerun_done = GREATEST(rerun_done, :g) "
        "WHERE company_id = :c AND connector = :k AND resource = :res AND holder = :h"
        + (" AND rerun_done >= :g - 1" if alone else "")), {**key, "g": generation})
    if done.rowcount:
        await _pace(s, _HEARTBEATS, "clear", sa.text(
            "company_id = :c AND connector = :k AND resource = :res AND holder = :h").bindparams(**key))


async def settle_rerun(ex: Execution, resource: str, generation: int, failed: bool, *,
                       alone: bool = False) -> None:
    """After the holder ran the work of a request: acknowledge it (``alone`` as in
    _ack_rerun), or count the failed attempt and set when the sweeper tries it again."""
    with _internal():
        async with _sessions()() as s:
            await _bound(s)
            if not failed:
                await _ack_rerun(s, ex, resource, generation, alone=alone)
            else:
                await _pace_rerun(s, ex.company_id, ex.connector, resource, "retry", holder=ex.holder)
            await s.commit()


_HEARTBEATS = "connector_execution_heartbeats"


async def _pace(s, table: str, pacing: str, *where, carry: dict | None = None) -> None:
    """The one place deferred connector work (a table of PACED) is given its next try, on the
    rows of ``table`` that ``where`` selects, in the caller's transaction. "retry": one more
    attempt, tried again SWEEP_EVERY * 2^attempts later, at most _RERUN_BACKOFF_MAX; "park":
    one more attempt, not tried again until resume_reruns resumes it; "busy": not tried
    (another execution held it), tried again _BUSY_WAIT later; "clear": not waiting, no
    attempt counted; "resume": due now, no attempt counted; "carry": the rows take the most
    attempts and the latest retry time of the rows whose columns match ``carry`` (a value,
    or a list of them)."""
    from celerp.models.base import Base

    rows = Base.metadata.tables[table]
    attempts, retry_at, _ = PACED[table]
    base, cap = float(SWEEP_EVERY), _RERUN_BACKOFF_MAX.total_seconds()
    later = sa.literal_column(f"now() + LEAST({base} * power(2, {attempts}), {cap}) * interval '1 second'")
    if pacing == "carry":
        among = rows.alias()
        furthest = [sa.select(sa.func.max(among.c[column])).where(
            *(among.c[name].in_(value) if isinstance(value, list) else among.c[name] == value
              for name, value in carry.items())).scalar_subquery()
            for column in (attempts, retry_at)]
    values = {
        "retry": (rows.c[attempts] + 1, later),
        "park": (rows.c[attempts] + 1, sa.literal_column("CAST('infinity' AS TIMESTAMPTZ)")),
        "busy": (rows.c[attempts], sa.func.now() + _BUSY_WAIT),
        "clear": (0, None),
        "resume": (0, sa.func.now()),
        "carry": tuple(furthest) if pacing == "carry" else None,
    }[pacing]
    await s.execute(sa.update(rows).where(*where).values({attempts: values[0], retry_at: values[1]}))


async def _pace_rerun(s, company_id, connector: str, resource: str, pacing: str, *, holder=None) -> None:
    """Pace a rerun row (_pace): only the row ``holder`` holds, or without one a row no live
    execution holds; a connection with no row yet (webhooks marked dirty) gets one."""
    key = {"c": str(company_id), "k": connector, "res": resource}
    await s.execute(sa.text(
        f"INSERT INTO {_HEARTBEATS} (company_id, connector, resource) VALUES (:c, :k, :res) "
        "ON CONFLICT (company_id, connector, resource) DO NOTHING"), key)
    held = "holder = :h" if holder is not None else "(holder IS NULL OR expires_at <= now())"
    await _pace(s, _HEARTBEATS, pacing, sa.text(
        f"company_id = :c AND connector = :k AND resource = :res AND {held}").bindparams(
        **key, **({"h": holder} if holder is not None else {})))


def _pacing(exc: Exception) -> str | None:
    """How a rerun attempt that ``exc`` stopped before its work is paced (REFUSALS), None
    when it was not tried (busy). The connection not this company's, or Connect ended or
    needing a newer Celerp, is final, as the directions turned off are (the daily sync
    runs after a renewal); any other failure is retried."""
    from celerp.connectors.ownership import ConnectorOwnershipError
    from celerp.connectors.relay_token import ConnectorUpgradeRequired, ConnectRequired

    if isinstance(exc, (ExecutionBusy, AdmissionBusy)):
        return None
    if isinstance(exc, (ConnectorOwnershipError, ConnectRequired, ConnectorUpgradeRequired)):
        return "drop"
    if isinstance(exc, ExecutionRefused):
        return REFUSALS[exc.reason]
    return "retry"


async def settle_unrun(company_id, connector: str, resource: str, exc: Exception) -> None:
    """After an attempt at a pending rerun (a delivery's own, or the sweeper's) that ``exc``
    stopped before its work: drop it or park it, recording the refusal on the entity's sync
    history in its own words so the person sees why, or set its backoff (_pacing)."""
    from celerp.connectors.sync_runner import record_refused_run
    from celerp.models.base import Base

    pacing = _pacing(exc)
    if pacing is None:
        return
    with _internal():
        async with _sessions()() as s:
            await _bound(s)
            if pacing == "drop":
                unheld = sa.text("company_id = :c AND connector = :k AND resource = :res "
                                 "AND (holder IS NULL OR expires_at <= now())").bindparams(
                    c=str(company_id), k=connector, res=resource)
                await s.execute(sa.update(Base.metadata.tables[_HEARTBEATS]).where(unheld).values(
                    rerun_done=sa.literal_column("rerun_requested")))
                await _pace(s, _HEARTBEATS, "clear", unheld)
            else:
                await _pace_rerun(s, company_id, connector, resource, pacing)
            await s.commit()
    if pacing in ("park", "drop") and resource != WEBHOOKS:
        await record_refused_run(company_id, connector, resource, exc)


async def resume_reruns(company_id, connector: str) -> None:
    """End every wait of the connection's deferred work, in every table of PACED: work
    waiting for a retry time, or parked, is due now, with no attempt counted, and is sent
    as its row then stands, with any change folded into it while it waited. The person's
    own work proved the store, the connection was bound to a store, or the person asked to
    try it now. Each table in a transaction of its own that takes first only what that
    table's writers take first (Paced.company_lock)."""
    from celerp.services.company_lock import lock_company

    for table, paced in PACED.items():
        with _internal():
            async with _sessions()() as s:
                await _bound(s)
                if paced.company_lock and not await lock_company(s, uuid.UUID(str(company_id))):
                    return
                await _pace(s, table, "resume", sa.text(
                    f"company_id = :c AND connector = :k AND {paced.retry_at} IS NOT NULL").bindparams(
                    c=str(company_id), k=connector))
                await s.commit()


async def _run_reruns(ex: Execution, connector) -> None:
    """Before the holder releases: run, once, each rerun pending on its resources, and
    acknowledge it only once its work completed. A failed one stays pending for the
    sweeper after its backoff. A first sync leaves them to the sweeper, which runs them
    once the first sync has completed, and so does a person's change to items, which
    never waits for a sync to answer (Celerp-only work could not run one)."""
    if ex.purpose in ("first_sync", "item_publish") or ex.purpose in LOCAL_PURPOSES:
        return
    for _ in range(_RERUN_ROUNDS):
        if ex.lost or not ex.resources:
            return
        for resource, generation in (await _release(ex, list(ex.resources), connector)).items():
            try:
                await _rerun(connector, ex, resource)
            except Exception as exc:
                log.warning("the %s %s rerun failed: %s", ex.connector, resource, exc)
                await settle_rerun(ex, resource, generation, failed=True)
                return
            await settle_rerun(ex, resource, generation, failed=False)


def refusal_drops_work(reason: str) -> bool:
    """Whether work refused for ``reason`` is dropped, not kept for a retry (REFUSALS)."""
    return REFUSALS[reason] == "drop"


def incomplete(results) -> str | None:
    """Why sync results did not deliver work a retry can still deliver (busy while modules
    change, or a failed or partial run), or None when every one completed or was refused
    for a reason only the company can clear."""
    for result in results:
        if result.busy or not (result.ok or result.final):
            return (result.errors or ["busy"])[0]
    return None


async def _rerun(connector, ex: Execution, resource: str) -> None:
    """The work a rerun asks for: the resource's syncs with the reconciliation pass,
    or the webhook reconcile. Raises when the work did not complete."""
    from celerp.connectors.sync_runner import run_connector_sync
    from celerp.connectors.webhook_reconcile import reconcile_webhooks

    if resource == WEBHOOKS:
        await reconcile_webhooks(ex)
        return
    results = await run_connector_sync(connector, ex.company_id, purpose="rerun", reconcile=True,
                                       resource=resource)
    if (reason := incomplete(results)) is not None:
        raise RerunIncomplete(reason)


async def sweep_reruns() -> None:
    """Start an execution for each recorded rerun, and each connection whose webhooks
    are marked dirty, that no live execution holds, whose connection may run it and that is past any retry time a failed
    attempt set; the execution runs it as it releases. A busy one waits for the next
    tick; a refused or failed one is paced by settle_unrun. A first sync left starting or running, unchanged for longer than a lease
    lasts and with no live execution on its connection, was abandoned by a stopped
    process: it is run again with the choices saved when it started, and so is one past
    the retry time its last refused attempt set (execute_first_sync paces it). Runs in a task of
    its own, outside any execution."""
    from celerp.connectors.sync_runner import execute_first_sync

    with _internal():
        async with _sessions()() as s:
            abandoned = (await s.execute(sa.text(
                "SELECT f.company_id, f.connector FROM connector_first_syncs f "
                "WHERE f.state IN ('starting', 'running') "
                "AND (f.next_attempt_at <= now() OR f.next_attempt_at IS NULL "
                "AND f.updated_at <= now() - make_interval(secs => :ttl)) "
                "AND NOT EXISTS (SELECT 1 FROM connector_execution_heartbeats h "
                "WHERE h.company_id = f.company_id AND h.connector = f.connector "
                "AND h.holder IS NOT NULL AND h.expires_at > now()) "
                "ORDER BY 1, 2"), {"ttl": TTL.total_seconds()})).all()
            await s.commit()
    for company_id, connector in abandoned:
        try:
            await execute_first_sync(company_id, connector, admission_wait=0)
        except (ExecutionBusy, AdmissionBusy):
            continue
        except Exception as exc:
            log.warning("first sync of %s not resumed: %s", connector, exc)
    with _internal():
        async with _sessions()() as s:
            rows = (await s.execute(sa.text(
                "SELECT h.company_id, h.connector, h.resource FROM connector_execution_heartbeats h "
                "JOIN connector_first_syncs f ON f.company_id = h.company_id AND f.connector = h.connector "
                "WHERE h.rerun_requested > h.rerun_done "
                "AND (h.rerun_retry_at IS NULL OR h.rerun_retry_at <= now()) "
                "AND (h.holder IS NULL OR h.expires_at <= now()) "
                "AND (f.state IN (:done) OR (h.resource = :w AND f.state NOT IN (:new))) "
                "UNION SELECT c.company_id, c.connector, CAST(:w AS VARCHAR) FROM connector_configs c "
                "JOIN connector_first_syncs f ON f.company_id = c.company_id AND f.connector = c.connector "
                "LEFT JOIN connector_execution_heartbeats h ON h.company_id = c.company_id "
                "AND h.connector = c.connector AND h.resource = :w "
                "WHERE c.webhooks_dirty = :dirty AND f.state NOT IN (:new) "
                "AND (h.holder IS NULL OR h.expires_at <= now()) "
                "AND (h.rerun_retry_at IS NULL OR h.rerun_retry_at <= now()) "
                "ORDER BY 1, 2, 3"), {"w": WEBHOOKS, "done": "completed", "new": "pending",
                                      "dirty": True})).all()
            await s.commit()
    for company_id, connector, resource in rows:
        try:
            async with connector_execution(company_id, connector, "rerun", [resource], admission_wait=0):
                pass
        except (ExecutionBusy, AdmissionBusy):
            continue
        except Exception as exc:
            log.info("rerun of %s %s not run: %s", connector, resource, exc)
            try:
                await settle_unrun(company_id, connector, resource, exc)
            except Exception as settle_exc:
                log.warning("rerun of %s %s not paced: %s", connector, resource, settle_exc)


async def rerun_sweeper_loop() -> None:
    """Every SWEEP_EVERY seconds, run the reruns no live execution holds. Started
    from the API lifespan beside the daily scheduler, which stays the backstop."""
    while True:
        try:
            await sweep_reruns()
        except Exception as exc:
            log.error("rerun sweeper: %s", exc)
        await asyncio.sleep(SWEEP_EVERY)


async def record_rerun(company_id, connector: str, resource: str) -> int:
    """Ask the next execution of ``resource`` (or the sweeper) to run its work once
    more, in its own short transaction, and return the request's generation; raises when
    it cannot be saved. A new request takes the next generation and is tried at once,
    whatever an earlier one's backoff; a parked one stays parked for the sweeper (the
    delivery's own attempt still runs)."""
    key = {"c": str(company_id), "k": connector, "res": resource}
    statement = sa.text(
        "INSERT INTO connector_execution_heartbeats (company_id, connector, resource, rerun_requested) "
        "VALUES (:c, :k, :res, 1) ON CONFLICT (company_id, connector, resource) "
        "DO UPDATE SET rerun_requested = connector_execution_heartbeats.rerun_requested + 1 "
        "RETURNING rerun_requested")
    with _internal():
        async with _sessions()() as s:
            await _bound(s)
            generation = int(await s.scalar(statement, key))
            await _pace(s, _HEARTBEATS, "clear", sa.text(
                "company_id = :c AND connector = :k AND resource = :res "
                "AND rerun_retry_at IS DISTINCT FROM CAST('infinity' AS TIMESTAMPTZ)").bindparams(**key))
            await s.commit()
    return generation


async def pending_reruns(session, company_id, connector: str) -> list[str]:
    """The resources of one connection with a rerun not yet completed, in order."""
    with _internal():
        rows = (await session.execute(sa.text(
            "SELECT resource FROM connector_execution_heartbeats WHERE company_id = :c "
            "AND connector = :k AND rerun_requested > rerun_done ORDER BY resource"),
            {"c": str(company_id), "k": connector})).all()
    return [r.resource for r in rows]


async def live_executions(session, company_id=None, connector: str | None = None) -> list[tuple[str, str, str]]:
    """(company, connector, resource) of every live lease, optionally of one company
    and connector; read without a row lock."""
    query = ("SELECT company_id, connector, resource FROM connector_execution_heartbeats "
             "WHERE holder IS NOT NULL AND expires_at > now()")
    params: dict = {}
    if company_id is not None:
        query += " AND company_id = :c"
        params["c"] = str(company_id)
    if connector is not None:
        query += " AND connector = :k"
        params["k"] = connector
    with _internal():
        rows = (await session.execute(sa.text(query + " ORDER BY 1, 2, 3"), params)).all()
    return [tuple(r) for r in rows]


async def refuse_live_execution(session, company_id, connector: str | None = None) -> None:
    """For a person's exclusive operation on a company (disconnect, reset, restore):
    refuse while one of the company's executions is live."""
    from celerp.connectors.ownership import ConnectorBusyError
    from celerp.connectors.registry import service_name
    from ui.i18n import t

    live = await live_executions(session, company_id, connector)
    if live:
        raise ConnectorBusyError(t("error.connector_sync_running_company", service=service_name(live[0][1])))


async def forget_first_sync(session, company_ids, connector: str) -> None:
    """With a connection's config: its first-sync record. Its lease and heartbeat rows
    stay: the caller refused while one was live, a lease row is changed only by an
    acquire, takeover or release (1.4), so no fence ever meets a delete, and a later
    connection's execution takes them over. One statement per owner, in id order, so each
    names one company (a legacy record names the instance id alone)."""
    from celerp.models.connector_first_sync import ConnectorFirstSync

    for company_id in sorted(set(map(str, company_ids))):
        await session.execute(sa.delete(ConnectorFirstSync).where(
            ConnectorFirstSync.connector == connector, ConnectorFirstSync.company_id == company_id))


async def store_context(company_id, connector: str):
    """The store context the relay holds now, fetched with no transaction open: at
    admission (_credentials) and when a running execution asks for its token again, so
    both meet the relay's answers as the same refusals. None when the relay holds no
    connection; not_connected when this install holds no usable relay session."""
    from celerp.connectors import relay_token

    try:
        with _internal():
            return await relay_token.fetch_context(company_id, connector)
    except relay_token.RelaySignedOut as exc:
        raise ExecutionRefused("not_connected") from exc
    except relay_token.RelayUnavailable as exc:
        raise ExecutionRefused("relay_unavailable") from exc
    except relay_token.AccountShared as exc:
        raise ExecutionRefused("account_shared", refusal_detail(exc)) from exc
    except relay_token.StoreSyncRefused as exc:
        raise ExecutionRefused("store_sync_refused", refusal_detail(exc)) from exc


async def _credentials(ex: Execution):
    """The store context an execution is admitted with (store_context)."""
    ctx = await store_context(ex.company_id, ex.connector)
    if ctx is None:  # the relay holds no connection: nothing can reach the store
        raise ExecutionRefused("not_connected")
    return ctx


async def _prove_store(ex: Execution, connector) -> bool:
    """Before any store work: the store in the context is the one the company's records
    came from (ownership.ensure_store_bound); True when it bound the store now. It runs
    as the execution, so its store calls meet the no-open-transaction check every store
    call meets."""
    from celerp.connectors.ownership import (
        ConnectorStoreChangedError, ConnectorStoreUncheckedError, ensure_store_bound,
    )
    from celerp.error_body import as_refusal

    try:
        return await ensure_store_bound(ex.company_id, connector, ex.ctx)
    except ConnectorStoreUncheckedError as exc:
        raise ExecutionRefused("store_unchecked", as_refusal(refusal_detail(exc))) from exc
    except ConnectorStoreChangedError as exc:
        raise ExecutionRefused("store_changed", as_refusal(refusal_detail(exc))) from exc


@contextlib.asynccontextmanager
async def connector_execution(
    company_id, connector, purpose: str, resources: list[str], *,
    admission_wait: float | None = None,
) -> AsyncIterator[Execution]:
    """Run connector work for ``resources`` of one connection (``connector`` is the
    connector or its registered name).

    ``admission_wait`` bounds the wait for a free slot (None waits; 0 only tries);
    AdmissionBusy when none frees. ExecutionBusy when a resource is held,
    ExecutionRefused when `eligible` refuses, LeaseLost when the lease ends early. A
    connection that finds another store linked refuses this work and, once its lease is
    released, starts over with that store (ownership.follow_linked_store)."""
    from celerp import connectors
    from celerp.connectors.ownership import ConnectorStoreReplacedError, follow_linked_store
    from celerp.db import get_session_ctx

    if isinstance(connector, str):
        connector = connectors.get(connector)
    connector_name = connector.name
    company_id = str(company_id)
    resources = sorted(set(resources))
    mine = current()
    if mine is not None:
        if mine.company_id == company_id and mine.connector == connector_name and set(resources) <= set(mine.resources):
            yield mine
            return
        raise NestedExecutionError(
            f"{connector_name} {resources} requested inside an execution holding {mine.resources}")
    slots = _slots()
    try:
        if admission_wait is None:
            await slots.acquire()
        else:
            await asyncio.wait_for(slots.acquire(), timeout=max(admission_wait, 0.001))
    except asyncio.TimeoutError as exc:
        raise AdmissionBusy("every connector execution slot is in use") from exc
    ex = Execution(company_id=company_id, connector=connector_name, purpose=purpose,
                   resources=list(resources), task=asyncio.current_task())
    renewal = None
    try:
        with _internal():
            await _acquire(ex, connector)
        renewal = asyncio.create_task(_renewal(ex))
        try:
            ex.ctx = None if purpose in LOCAL_PURPOSES else await _credentials(ex)
            token = _CURRENT.set(ex)
            try:
                if ex.ctx is not None:
                    # A new binding or the person's own work resumes the connection's waiting work.
                    if await _prove_store(ex, connector) or purpose in PERSON_PURPOSES:
                        await resume_reruns(ex.company_id, ex.connector)
                yield ex
                await _run_reruns(ex, connector)
            finally:
                _CURRENT.reset(token)
        finally:
            renewal.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await renewal
            try:
                await _release_all(ex)
            except Exception as exc:  # the lease expires on its own after TTL
                log.warning("releasing the %s lease failed: %s", connector_name, exc)
    except ConnectorStoreReplacedError as exc:
        async with get_session_ctx() as session:
            await follow_linked_store(session, company_id, connector, ex.ctx.store_handle)
        raise ExecutionRefused("first_sync_not_started") from exc
    finally:
        slots.release()


async def _release_all(ex: Execution) -> None:
    if ex.resources:
        await _release(ex, list(ex.resources))
