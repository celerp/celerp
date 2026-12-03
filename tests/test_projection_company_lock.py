# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Every writer of records takes its company's lock before a record's row lock
(company_lock.lock_company), whatever kind of record it writes. Two writers holding one
company's lock never interleave, so the order in which each takes records orders nothing;
a writer taking records without it could hold the record the other waits on."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from company_backup_support import company, owner
from migration_support import maker, real_engine  # noqa: F401

pytestmark = pytest.mark.asyncio


async def _company_locked(engine, company_id) -> bool:
    async with engine.connect() as probe:
        try:
            await probe.execute(text("SELECT 1 FROM companies WHERE id = :c FOR NO KEY UPDATE NOWAIT"),
                                {"c": company_id})
        except DBAPIError:
            return True
        finally:
            await probe.rollback()
    return False


async def test_an_emit_of_a_document_holds_its_companys_lock(real_engine):
    from celerp.events.engine import emit_event

    cid = await company(real_engine, await owner(real_engine), "Lock Co", "lock")
    async with maker(real_engine)() as s:
        await emit_event(s, company_id=cid, entity_id=f"doc:Q-{uuid.uuid4().hex[:8]}", entity_type="doc",
                         event_type="doc.created",
                         data={"doc_type": "quotation", "status": "draft", "line_items": [], "total": 0.0},
                         actor_id=None, location_id=None, source="test",
                         idempotency_key=str(uuid.uuid4()), metadata_={})
        assert await _company_locked(real_engine, cid)
        await s.rollback()


async def test_a_rebuild_is_refused_without_the_lock_of_every_company_it_replays(real_engine):
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company

    user = await owner(real_engine)
    first = await company(real_engine, user, "Lock One", "one")
    await company(real_engine, user, "Lock Two", "two")
    async with maker(real_engine)() as s:
        await lock_company(s, first)
        with pytest.raises(RuntimeError, match="only under its company lock"):
            await ProjectionEngine.rebuild(s, None)  # the second company is not locked
        await s.rollback()
    async with maker(real_engine)() as s:
        with pytest.raises(RuntimeError, match="only under its company lock"):
            await ProjectionEngine.rebuild(s, first)
        await s.rollback()


async def test_the_upgrade_guard_locks_every_company_before_its_replay(real_engine, monkeypatch):
    from celerp import __version__
    from celerp.migrations._data_reconcile import PROJECTION_VERSION_KEY, set_meta
    from celerp.projections.engine import ProjectionEngine
    from celerp.services import dev_release_guard

    user = await owner(real_engine)
    first = await company(real_engine, user, "Lock One", "one")
    second = await company(real_engine, user, "Lock Two", "two")
    seen = []
    real_rebuild = ProjectionEngine.rebuild

    async def rebuild(session, company_id=None, *, keep_booked=False):
        seen.append((await _company_locked(real_engine, first), await _company_locked(real_engine, second)))
        await real_rebuild(session, company_id, keep_booked=keep_booked)

    monkeypatch.setattr(ProjectionEngine, "rebuild", staticmethod(rebuild))
    monkeypatch.setattr(dev_release_guard, "_should_rebuild", lambda marker, semantics: True)
    async with maker(real_engine)() as s:
        # instance_meta outlives real_engine's truncate, so a marker an earlier start left current
        # would end the guard before its rebuild; this start comes from an older release. The
        # marker must differ from this build's own __version__ (CI pins it to a fixed string via
        # SETUPTOOLS_SCM_PRETEND_VERSION_FOR_CELERP, so a literal sentinel like "0.0.0" can collide
        # with it there and look like a same-version boot instead of an older one).
        conn = await s.connection()
        await conn.run_sync(lambda c: set_meta(c, PROJECTION_VERSION_KEY, f"{__version__}-older"))
        result = await dev_release_guard.run_upgrade_guard(s)
        await s.rollback()
    assert result["rebuilt"], result
    assert seen == [(True, True)]
