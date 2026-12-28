# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Removing the items of a large import: what else mentions them is found in one read of the
company, and the import's own row keys are not kept as if a connector knew them."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
import sqlalchemy as sa
from sqlalchemy import event

from celerp.models.company import Company
from celerp.models.projections import Projection
from celerp.services.item_erasure import ERASED_CONNECTOR_ITEMS, depended_on, erase_items

pytestmark = pytest.mark.asyncio


async def _company(session) -> uuid.UUID:
    company_id = uuid.uuid4()
    session.add(Company(id=company_id, name="Large", slug=f"large-{company_id.hex[:8]}", settings={"currency": "USD"}))
    await session.flush()
    return company_id


def _row(company_id, entity_id, kind, state) -> Projection:
    return Projection(company_id=company_id, entity_id=entity_id, entity_type=kind, state=state, version=1,
                      updated_at=datetime.now(timezone.utc))


async def test_what_mentions_the_items_of_a_large_import_is_found_in_one_read(session):
    company_id = await _company(session)
    ids = [f"item:{uuid.uuid4()}" for _ in range(1_000)] + ["item:shop:7"]
    own, line, in_id, plain, other = ids[0], ids[401], ids[999], ids[-1], f"item:{uuid.uuid4()}"
    session.add_all([
        _row(company_id, own, "item", {"name": "Part", "sold_with": ids[5]}),
        _row(company_id, "doc:1", "doc", {"line_items": [{"entity_id": line}]}),
        _row(company_id, f"note:{in_id}", "note", {"text": "x"}),
        _row(company_id, "doc:2", "doc", {"line_items": [{"entity_id": plain}, {"entity_id": other}]}),
        _row(company_id, "doc:3", "doc", {"line_items": [{"entity_id": ids[7]}]}),
    ])
    await session.flush()
    statements: list[str] = []
    connection = (await session.connection()).sync_connection

    @event.listens_for(connection, "before_cursor_execute")
    def seen(_c, _cur, statement, *_):
        if "CAST(" in statement or "::TEXT" in statement.upper():
            statements.append(statement)

    needles = {e: [e] for e in ids}
    assert await depended_on(session, company_id, needles, besides=["doc:3"]) == {line, in_id, plain}
    assert sum("regexp_matches" in s for s in statements) == 2
    assert await depended_on(session, company_id, {line: [line], ids[3]: [ids[3]]}) == {line}


async def test_the_ids_are_listed_once_and_not_again_for_every_other_record(session):
    company_id = await _company(session)
    ids = [f"item:{uuid.uuid4()}" for _ in range(20_000)]
    await session.execute(sa.insert(Projection), [
        {"company_id": company_id, "entity_id": f"note:{uuid.uuid4()}", "entity_type": "note", "version": 1,
         "state": {"text": f"item:{uuid.uuid4()}"}, "updated_at": datetime.now(timezone.utc)} for _ in range(10_000)])
    # Listing 20,000 ids for each of 10,000 records takes far longer than this; once takes well under a second.
    await session.execute(sa.text("SET LOCAL statement_timeout = '4s'"))
    assert await depended_on(session, company_id, {e: [e] for e in ids}) == set()


async def test_only_an_item_a_connector_knows_is_remembered_as_erased(session):
    company_id = await _company(session)
    imported, synced = f"item:{uuid.uuid4()}", "item:shop:7"
    session.add_all([_row(company_id, imported, "item", {"idempotency_key": "import:ab12:row:1"}),
                     _row(company_id, synced, "item", {"idempotency_key": "shop:7"})])
    await session.flush()
    await erase_items(session, company_id, [imported, synced])
    settings = await session.scalar(sa.select(Company.settings).where(Company.id == company_id))
    assert settings[ERASED_CONNECTOR_ITEMS] == ["shop:7"]
