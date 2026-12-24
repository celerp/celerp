# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A weight-sold item's weight is sealed against the item as the last writer left it.

The event writer stores a weight-sold item's quantity as its weight in its sell unit
(engine._seal_net_weight). Two writers of one item, one changing its sell unit and one its
quantity, run on real PostgreSQL with a fixed interleaving: the quantity writer has
already read the item when the sell-unit writer commits. The seal still judges the item
as the sell-unit writer left it, so the result is the one doing the two in turn gives.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from celerp.events.engine import emit_event
from celerp.models.company import Company, User
from celerp.models.ledger import LedgerEntry
from celerp.projections.engine import ProjectionEngine
from celerp.services.company_lock import lock_company

pytestmark = pytest.mark.asyncio

_ITEM = "item:stone"


async def _write(s, company_id, user_id, changes: dict) -> None:
    await emit_event(
        s, company_id=company_id, entity_id=_ITEM, entity_type="item", event_type="item.updated",
        data={"fields_changed": {k: {"old": None, "new": v} for k, v in changes.items()}},
        actor_id=user_id, location_id=None, source="test", idempotency_key=str(uuid.uuid4()))


async def _until_blocked(engine, task: asyncio.Task) -> None:
    for _ in range(400):
        assert not task.done(), f"the write did not wait: {task.exception()!r}"
        async with engine.connect() as conn:
            if (await conn.execute(text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock'"))).scalar_one():
                return
        await asyncio.sleep(0.05)
    raise AssertionError("the write never waited")


@pytest.mark.parametrize("first, then, expected", [
    # Sold by the carat until the other writer sold the 3 ct stone as 1 piece: a quantity
    # read while it was sold by the carat no longer becomes its weight, the measured 3 ct stays.
    ({"sell_by": "piece", "quantity": 1}, {"quantity": 2},
     {"sell_by": "piece", "quantity": 2, "weight": 3, "weight_unit": "carat"}),
    # Sold by the piece until the other writer sold it as 3 ct: a weight unit read while it was
    # sold by the piece does not stick, the weight follows the carat quantity.
    ({"sell_by": "carat", "quantity": 3}, {"weight_unit": "gram"},
     {"sell_by": "carat", "quantity": 3, "weight": 3, "weight_unit": "carat"}),
])
async def test_a_write_waiting_for_the_company_seals_the_weight_against_the_committed_item(
        committed_engine, first, then, expected):
    factory = async_sessionmaker(bind=committed_engine, class_=AsyncSession, expire_on_commit=False)
    company_id, user_id = uuid.uuid4(), uuid.uuid4()
    sold_by = "carat" if first["sell_by"] == "piece" else "piece"
    async with factory() as s:
        s.add(User(id=user_id, email=f"a-{user_id.hex[:8]}@example.test", name="A", auth_hash="x", is_active=True))
        await s.flush()
        s.add(Company(id=company_id, name="Seal", slug=f"seal-{company_id.hex[:8]}", settings={}))
        await s.flush()
        await emit_event(
            s, company_id=company_id, entity_id=_ITEM, entity_type="item", event_type="item.created",
            data={"sku": "ST", "name": "Stone", "quantity": 3, "sell_by": sold_by, "weight": 3,
                  "weight_unit": "carat", "status": "available"},
            actor_id=user_id, location_id=None, source="test", idempotency_key=str(uuid.uuid4()))
        await s.commit()

    async with factory() as unit_writer, factory() as other:
        await lock_company(unit_writer, company_id)
        waiting = asyncio.create_task(_write(other, company_id, user_id, then))
        await _until_blocked(committed_engine, waiting)  # it read the item before the lock
        await _write(unit_writer, company_id, user_id, first)
        await unit_writer.commit()
        await asyncio.wait_for(waiting, timeout=30)
        await other.commit()

    async with committed_engine.connect() as conn:
        state = (await conn.execute(text(
            "SELECT state::jsonb FROM projections WHERE company_id = :c AND entity_id = :e"),
            {"c": company_id, "e": _ITEM})).scalar_one()
    assert {k: state.get(k) for k in expected} == expected, state
    # The history holds both writes, the waiting one last, and replays to the committed item.
    async with factory() as s:
        history = (await s.execute(select(LedgerEntry).where(
            LedgerEntry.company_id == company_id, LedgerEntry.entity_id == _ITEM).order_by(LedgerEntry.id))).scalars().all()
    assert [e.event_type for e in history] == ["item.created", "item.updated", "item.updated"]
    assert [set(e.data["fields_changed"]) >= set(w) for e, w in zip(history[1:], (first, then))] == [True, True]
    replayed: dict = {}
    for e in history:
        replayed = ProjectionEngine.replay(replayed, e)
    assert {k: replayed.get(k) for k in expected} == expected, replayed
