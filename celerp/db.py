# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

import os
import re
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

from sqlalchemy import ARRAY, any_, event, literal
from sqlalchemy import text as _sql_text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from celerp.capacity import REQUEST_DB_MAX_OVERFLOW, REQUEST_DB_POOL_SIZE
from celerp.config import settings
from celerp.db_url import same_database
from celerp.json_text import dump_json

# The advisory-lock key every supported change to Celerp's PostgreSQL schema holds
# exclusively (core and module migrations, the startup create_all, a module's data
# purge, a whole-database restore), and every operation that needs the schema to stay as it is holds shared
# (a company backup or restore). One key, one source of truth, across every process.
_MIGRATION_LOCK_KEY = 4207320001

# The databases whose migration key this flow of control holds (``migration_key``). A
# context variable, so work the holder hands to a thread (asyncio.to_thread) holds it and
# another thread of the process, which the key does not serialize, does not.
_MIGRATION_KEY_HELD: ContextVar[tuple[str, ...]] = ContextVar("migration_key_held", default=())


def holds_migration_key(db_url: str) -> bool:
    """Whether this flow of control holds the migration key on *db_url*'s database."""
    return any(same_database(held, db_url) for held in _MIGRATION_KEY_HELD.get())


@contextmanager
def migration_key(conn):
    """Hold the migration key exclusively for the block, on *conn*, an autocommit
    connection of its own, waiting for every other holder. The one way a run changes the
    schema under the key: alembic refuses to run without it (``holds_migration_key``)."""
    conn.execute(_sql_text("SELECT pg_advisory_lock(:k)"), {"k": _MIGRATION_LOCK_KEY})
    token = _MIGRATION_KEY_HELD.set((*_MIGRATION_KEY_HELD.get(), str(conn.engine.url)))
    try:
        yield
    finally:
        _MIGRATION_KEY_HELD.reset(token)
        conn.execute(_sql_text("SELECT pg_advisory_unlock(:k)"), {"k": _MIGRATION_LOCK_KEY})


@asynccontextmanager
async def migration_key_async(conn):
    """``migration_key`` on an async autocommit connection."""
    await conn.execute(_sql_text("SELECT pg_advisory_lock(:k)"), {"k": _MIGRATION_LOCK_KEY})
    token = _MIGRATION_KEY_HELD.set((*_MIGRATION_KEY_HELD.get(), str(conn.engine.url)))
    try:
        yield
    finally:
        _MIGRATION_KEY_HELD.reset(token)
        await conn.execute(_sql_text("SELECT pg_advisory_unlock(:k)"), {"k": _MIGRATION_LOCK_KEY})

# Set on the session while a change that must commit whole runs (one_unit), and when
# a full rollback inside it threw away the work done before.
_ONE_UNIT = "one_unit_open"
_UNIT_BROKEN = "one_unit_broken"


@contextmanager
def one_unit(session):
    """Run a change that commits whole or not at all: while it runs, a commit of the
    outer transaction (a step committing part of the change, and releasing the locks
    the rest relies on) is refused, and a full rollback (a step discarding the work
    before it and carrying on) makes leaving the unit raise, so the caller rolls back
    the rest. Savepoints still release and roll back. The caller commits after."""
    open_units = session.info.get(_ONE_UNIT, 0)
    session.info[_ONE_UNIT] = open_units + 1
    failed = False
    try:
        yield
    except BaseException:
        failed = True
        raise
    finally:
        if open_units:
            session.info[_ONE_UNIT] = open_units
            broken = session.info.get(_UNIT_BROKEN)
        else:
            session.info.pop(_ONE_UNIT, None)
            broken = session.info.pop(_UNIT_BROKEN, None)
        if broken and not failed:
            raise RuntimeError("A step rolled back part of a change that commits whole or not at all")


@event.listens_for(Session, "before_commit")
def _a_unit_commits_whole(session: Session) -> None:
    if session.info.get(_ONE_UNIT) and not session.in_nested_transaction():
        raise RuntimeError("A step committed part of a change that commits whole or not at all")


@event.listens_for(Session, "after_soft_rollback")
def _a_unit_rolls_back_whole(session: Session, previous_transaction) -> None:
    if session.info.get(_ONE_UNIT) and previous_transaction.parent is None:
        session.info[_UNIT_BROKEN] = True


# Redacts the password in any Postgres URL: "://user:secret@host" -> "://user:***@host".
# One authoritative masker for logs and surfaced errors so a connection string
# never leaks a password.
_DB_CREDENTIALS_RE = re.compile(r"(://[^:]+:)[^@]+(@)")


def mask_db_credentials(text: str) -> str:
    """Return text with any database URL password replaced by ``***``."""
    return _DB_CREDENTIALS_RE.sub(r"\1***\2", text)


def among(column, values):
    """``column`` is one of ``values``, sent as one parameter. ``in_`` sends one a value, and a
    statement carries at most 32,767: any list as long as a file or a company goes through here."""
    return column == any_(literal(list(values), ARRAY(column.type)))


def sqlstate(exc: BaseException) -> str | None:
    """The Postgres SQLSTATE behind a database error, or None when it carries none."""
    orig = getattr(exc, "orig", None)
    for candidate in (orig, getattr(orig, "__cause__", None)):
        code = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
        if code:
            return str(code)
    return None


def is_value_error(exc: BaseException) -> bool:
    """Whether the database, or its driver before sending it, did not take a value it was given
    (a number too large, an unreadable date), as against a failure of the database itself."""
    return isinstance(exc, DBAPIError) and (
        (sqlstate(exc) or "").startswith("22") or isinstance(getattr(exc.orig, "__cause__", None), ValueError))


# Request-connection timeouts (ms). One source of truth: the engine sets them in
# server_settings, and lifecycle_timeouts_disabled restores exactly these values
# after clearing them for startup work.
_REQUEST_LOCK_TIMEOUT_MS = "3000"
_REQUEST_STATEMENT_TIMEOUT_MS = "30000"
# Bound how long any query may wait on a lock or run, so a stuck query is cancelled
# instead of pinning a connection for the full request lifetime. Every request
# connection carries them, the test suite's included, so tests wait as production does.
REQUEST_CONNECT_ARGS = {"server_settings": {
    "lock_timeout": _REQUEST_LOCK_TIMEOUT_MS, "statement_timeout": _REQUEST_STATEMENT_TIMEOUT_MS}}

# Pool budget: the app runs one API worker (both `celerp start` and the Electron
# shell launch uvicorn without --workers), so this single process owns one request
# pool of REQUEST_DB_POOL_SIZE base connections plus REQUEST_DB_MAX_OVERFLOW under
# burst. The base size is also the web UI's interactive connection ceiling, kept in
# lockstep through celerp.capacity so the two never drift. Postgres default
# max_connections=100 leaves ample headroom for migrations, admin tools, and
# background jobs beyond this pool.
if os.environ.get("CELERP_TEST_NULLPOOL"):
    # Test mode: a fresh connection per use that closes on return, so a failed
    # test can't leave a poisoned/locked connection lingering in a pooled
    # connection and block the next test's TRUNCATE. Only ever set by the test
    # harness; no effect in production.
    engine = create_async_engine(settings.database_url, future=True, poolclass=NullPool,
                                 connect_args=REQUEST_CONNECT_ARGS, json_serializer=dump_json)
else:
    engine = create_async_engine(
        settings.database_url,
        future=True,
        json_serializer=dump_json,
        pool_pre_ping=True,
        pool_size=REQUEST_DB_POOL_SIZE,
        max_overflow=REQUEST_DB_MAX_OVERFLOW,
        # The request timeouts (lock_timeout 3s, statement_timeout 30s) are a
        # per-connection default, so they apply to every request AND
        # every pooled background job (connector syncs, the gateway, the daily
        # scheduler) - all of which must stay bounded. Startup reconciliation and
        # the projection rebuild are the only work that legitimately runs longer;
        # they use lifecycle_engine below instead of this pool, and the migration
        # advisory-lock wait self-exempts via lifecycle_timeouts_disabled.
        connect_args=REQUEST_CONNECT_ARGS,
    )
SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

# Lifecycle/maintenance engine: a separate NullPool engine carrying NO statement
# or lock timeout. Startup reconciliation (create_all, module on_modules_ready
# seed hooks, the develop->release projection rebuild, the one-time status-doc and
# COGS backfills) and the on-demand projection rebuild routes run whole-table
# DELETEs and full-ledger replays that can legitimately exceed the request
# statement_timeout on a mature database. Running them on the bounded request pool
# would cancel them at 30s - permanently blocking boot's upgrade guard and the
# /ledger/rebuild recovery route. They run on this engine instead. NullPool: these
# operations are rare and brief, so no pooled slot is reserved and the request pool
# budget above is unaffected (at most one transient connection per concurrent
# lifecycle op).
lifecycle_engine = create_async_engine(settings.database_url, future=True, poolclass=NullPool,
                                       json_serializer=dump_json)
LifecycleSessionLocal = async_sessionmaker(
    lifecycle_engine, class_=AsyncSession, expire_on_commit=False
)


def _dialect(conn) -> str:
    return (conn.dialect if hasattr(conn, "dialect") else conn.get_bind().dialect).name


async def lock_schema(conn) -> None:
    """Hold the schema key exclusively until *conn*'s transaction ends, waiting for any
    backup or restore using the schema to finish first. A no-op off Postgres."""
    if _dialect(conn) == "postgresql":
        await conn.execute(_sql_text("SELECT pg_advisory_xact_lock(:k)"), {"k": _MIGRATION_LOCK_KEY})


async def share_schema(conn) -> bool:
    """Hold the schema key shared until *conn*'s transaction ends, so the schema stays as
    it is; False at once, holding nothing, while a schema change holds or awaits it.
    Always True off Postgres."""
    if _dialect(conn) != "postgresql":
        return True
    return bool(await conn.scalar(_sql_text("SELECT pg_try_advisory_xact_lock_shared(:k)"),
                                  {"k": _MIGRATION_LOCK_KEY}))


async def create_tables(engine) -> None:
    """Create every table registered on ``Base.metadata`` that the database lacks, in one
    transaction holding the schema key (``lock_schema``)."""
    from celerp.models.base import Base

    async with engine.begin() as conn:
        await lock_schema(conn)
        await conn.run_sync(Base.metadata.create_all)


@asynccontextmanager
async def lifecycle_timeouts_disabled(conn):
    """Clear the request statement/lock timeouts on the migration lock connection.

    The migration advisory-lock wait runs on a connection drawn from the bounded
    request engine (so a single engine serialises boots), but a second worker's
    wait can legitimately exceed the 30s statement_timeout while the first worker
    migrates, and a cancelled wait aborts the boot. This sets both timeouts to 0
    (unbounded) for the block and restores the request defaults on exit, so the
    connection returned to the pool still carries them. Other long-running startup
    work uses lifecycle_engine (no timeout) rather than this in-place exemption.
    Postgres only; a no-op on other dialects, which have no such settings.
    """
    if conn.dialect.name != "postgresql":
        yield
        return
    await conn.execute(_sql_text("SET statement_timeout = 0"))
    await conn.execute(_sql_text("SET lock_timeout = 0"))
    try:
        yield
    finally:
        await conn.execute(_sql_text(f"SET statement_timeout = {_REQUEST_STATEMENT_TIMEOUT_MS}"))
        await conn.execute(_sql_text(f"SET lock_timeout = {_REQUEST_LOCK_TIMEOUT_MS}"))


async def get_session() -> AsyncSession:
    async with SessionLocal() as session:
        yield session


@asynccontextmanager
async def get_session_ctx():
    """Standalone async context manager for use outside FastAPI request handlers."""
    async with SessionLocal() as session:
        yield session


@asynccontextmanager
async def get_lifecycle_session_ctx():
    """Session on the unbounded lifecycle_engine, for known long-running work.

    Use for the projection rebuild and startup backfills: a full rebuild's
    whole-table DELETE and full-ledger replay can exceed the request
    statement_timeout on a mature database, and must not be cancelled. Ordinary
    request and background work uses get_session/get_session_ctx (bounded).
    """
    async with LifecycleSessionLocal() as session:
        yield session
