"""A request run by the test client ends its own transaction, as production does.

Production gives each request a session of its own and closes it at the end, so a
request that never commits holds nothing afterwards. The client shares the test's
session with every request; without the request boundary, a preview's company lock
stayed held into the next request and the lock rank recorder judged that request
by locks it never took."""

from __future__ import annotations

import pytest
from sqlalchemy import delete, func, select, text, update

from test_cost_restatement import _item


async def test_a_request_that_never_commits_holds_nothing_after_it(client, session, auth):
    sources = [await _item(client, auth, 100.0), await _item(client, auth, 50.0)]

    r = await client.post("/items/merge/preview", headers=auth["headers"],
                          json={"source_entity_ids": sources, "target_sku_from": sources[0]})

    assert r.status_code == 200, r.text
    assert not session.in_transaction()


async def test_a_request_never_joins_the_transaction_the_test_left_open(client, session, auth):
    sources = [await _item(client, auth, 100.0), await _item(client, auth, 50.0)]
    await session.execute(text("SELECT 1"))

    r = await client.post("/items/merge/preview", headers=auth["headers"],
                          json={"source_entity_ids": sources, "target_sku_from": sources[0]})

    assert r.status_code == 200, r.text
    assert not session.in_transaction()


async def test_a_request_that_answers_an_error_keeps_nothing_it_did_not_commit(client, session, auth):
    """Production closes a failed request's session without committing it: a write the
    handler flushed before refusing is gone."""
    from fastapi import Depends, HTTPException

    from celerp.db import get_session
    from celerp.main import app
    from celerp.models.company import Company

    company_id = auth["company_id"]
    before = await session.scalar(select(Company.name).where(Company.id == company_id))

    async def _flush_then_refuse(db=Depends(get_session)):
        await db.execute(update(Company).where(Company.id == company_id).values(name="Never kept"))
        raise HTTPException(status_code=409, detail="refused")

    app.router.add_api_route("/__test__/flush-then-refuse", _flush_then_refuse, methods=["POST"])
    try:
        r = await client.post("/__test__/flush-then-refuse", headers=auth["headers"])
    finally:
        app.router.routes.pop()

    assert r.status_code == 409, r.text
    assert await session.scalar(select(Company.name).where(Company.id == company_id)) == before


async def test_reading_the_runtime_state_writes_nothing(session):
    """The drain check reads the runtime state on every write request through a session it
    never commits. On an install with no state row yet the read answers the defaults and
    inserts nothing: an insert would be discarded at close, and until then it holds the
    row's key, so every other write request's drain check waits on it."""
    from celerp.models.auth import SystemRuntimeState
    from celerp.services import runtime_state

    await session.execute(delete(SystemRuntimeState))
    runtime_state._drain_cache_bust()

    assert await runtime_state.is_draining(session) is False
    assert not session.new
    assert await session.scalar(select(func.count()).select_from(SystemRuntimeState)) == 0


async def test_a_request_may_wait_on_another_request_in_flight(client, session, auth):
    """Production gives each request a session of its own, so a request that waits on
    another (an AI tool call into the API, a download released by a later one) finishes.
    The shared session takes turns per operation, never per request."""
    import asyncio

    from fastapi import Depends

    from celerp.db import get_session
    from celerp.main import app

    released = asyncio.Event()

    async def _wait(db=Depends(get_session)):
        await db.execute(text("SELECT 1"))
        await released.wait()
        return {}

    async def _release(db=Depends(get_session)):
        await db.execute(text("SELECT 1"))
        released.set()
        return {}

    app.router.add_api_route("/__test__/wait", _wait, methods=["POST"])
    app.router.add_api_route("/__test__/release", _release, methods=["POST"])
    try:
        waiting = asyncio.create_task(client.post("/__test__/wait", headers=auth["headers"]))
        async with asyncio.timeout(10):
            while not session.in_transaction():
                await asyncio.sleep(0.01)
            release = await client.post("/__test__/release", headers=auth["headers"])
            waited = await waiting
    finally:
        del app.router.routes[-2:]

    assert (release.status_code, waited.status_code) == (200, 200), (release.text, waited.text)


async def test_operations_sent_together_on_the_shared_session_take_turns(session):
    """A page that sends its API calls together uses the shared session from several tasks
    at once; each operation waits for the one before it instead of failing on a session
    that allows no concurrent use."""
    import asyncio

    results = await asyncio.gather(*[session.scalar(text(f"SELECT {n} FROM pg_sleep(0.01)")) for n in range(6)])

    assert results == list(range(6))


async def test_a_patched_session_method_reaches_the_shared_session(session, monkeypatch):
    """A test that makes the database refuse a commit patches AsyncSession; the shared
    session's turn taking calls whatever AsyncSession holds at that moment."""
    from sqlalchemy.ext.asyncio import AsyncSession

    async def refused(self):
        raise RuntimeError("the database refused the commit")

    monkeypatch.setattr(AsyncSession, "commit", refused)
    with pytest.raises(RuntimeError, match="refused the commit"):
        await session.commit()


async def _block_held_open_by_another_task():
    """A lifecycle block another task holds open, with its savepoint on the shared
    connection, and the event that ends it."""
    import asyncio

    from celerp import db

    opened, done = asyncio.Event(), asyncio.Event()

    async def _hold():
        async with db.LifecycleSessionLocal() as own:
            await own.execute(text("SELECT 1"))
            opened.set()
            await done.wait()

    task = asyncio.create_task(_hold())
    await opened.wait()
    return task, done


async def test_the_shared_session_never_begins_its_savepoint_inside_another_tasks_block(client, session):
    """Two requests in flight together (a page's two calls) each reach a block: the second
    one's block uses the shared session while the first one's block is open. Its savepoint
    begins once that block has ended, so the block's release never takes it along."""
    import asyncio

    await session.commit()
    holder, done = await _block_held_open_by_another_task()
    reading = asyncio.create_task(session.scalar(text("SELECT 1")))
    await asyncio.sleep(0.05)
    done.set()
    await holder
    assert await reading == 1

    await session.commit()


async def test_the_shared_session_never_ends_its_savepoint_around_another_tasks_block(client, session):
    """A request commits the shared session while a block another task opened inside its
    savepoint is still open: the commit waits for that block, so it never releases the
    block's savepoint along with its own."""
    import asyncio

    await session.scalar(text("SELECT 1"))
    holder, done = await _block_held_open_by_another_task()
    committing = asyncio.create_task(session.commit())
    await asyncio.sleep(0.05)
    done.set()
    await holder
    await committing

    assert await session.scalar(text("SELECT 1")) == 1


async def test_a_job_task_cancelled_mid_statement_leaves_the_test_connection_usable(client, session):
    """An AI job task cancelled while its statement runs (a question ending cancels its
    promoter mid-write) loses only its own connection in production. On the test's one
    shared connection the statement runs to its end and the job task is still cancelled,
    so the requests and sessions after it can use the connection."""
    import asyncio

    from celerp.ai import jobs

    async def _long_statement():
        async with jobs.SessionLocal() as own:
            await own.execute(text("SELECT pg_sleep(0.3)"))
            await asyncio.sleep(5)

    job = asyncio.create_task(_long_statement())
    await asyncio.sleep(0.05)
    job.cancel()
    await asyncio.gather(job, return_exceptions=True)

    assert job.cancelled()
    assert await session.scalar(text("SELECT 1")) == 1
    r = await client.get("/auth/bootstrap-status")
    assert r.status_code == 200, r.text
