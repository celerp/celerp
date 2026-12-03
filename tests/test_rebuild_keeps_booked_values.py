# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Rebuilding records a released Celerp built never changes an amount its books carry.

``fixtures/released_ledgers/v2.10.0.json`` holds a company exactly as v2.10.0 left it
(captured by ``capture.py`` there): lot BIG, 3 at a unit cost of 100,000,000,000,000.10,
which that release worked out as 300,000,000,000,000.25 and booked at that figure. This
build's arithmetic makes the same lot 300,000,000,000,000.30; the amount the ledger booked
stays the one authority, through the upgrade, any later rebuild and the stock moving on."""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

import pre366
from celerp.models.projections import Projection
from stock_books import assert_books_carry_stock
from test_helpers import sell_item

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "released_ledgers" / "v2.10.0.json"
BOOKED = Decimal("300000000000000.25")


async def _value(session, old, sku: str) -> Decimal:
    session.expire_all()
    row = await session.get(Projection, {"company_id": old["company_id"], "entity_id": old["items"][sku]})
    return Decimal(repr(row.state["cost_total"]))


async def _upgraded(session):
    old = await pre366.load(session, "booked", fixture=FIXTURE)
    await pre366.last_started_on_older_release(session, "2.10.0", semantics=3)
    await pre366.start()
    return old


async def test_an_upgrade_and_every_rebuild_keep_the_value_the_release_booked(client, session):
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company

    old = await _upgraded(session)
    assert await _value(session, old, "BIG") == BOOKED
    assert await _value(session, old, "SMALL") == Decimal("30.3")
    await assert_books_carry_stock(session, old["company_id"])
    for _ in range(2):  # a rebuild, and another: the kept value is on the ledger, not a one-off
        await lock_company(session, old["company_id"])
        await ProjectionEngine.rebuild(session, old["company_id"])
        await session.commit()
        assert await _value(session, old, "BIG") == BOOKED
        await assert_books_carry_stock(session, old["company_id"])


async def test_stock_moving_after_the_upgrade_books_from_the_kept_value(client, session):
    old = await _upgraded(session)
    await sell_item(client, old["headers"], old["items"]["BIG"])
    await assert_books_carry_stock(session, old["company_id"])
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company

    before = (await session.get(Projection, {"company_id": old["company_id"], "entity_id": old["items"]["BIG"]})).state
    await lock_company(session, old["company_id"])
    await ProjectionEngine.rebuild(session, old["company_id"])
    await session.commit()
    session.expire_all()
    after = (await session.get(Projection, {"company_id": old["company_id"], "entity_id": old["items"]["BIG"]})).state
    assert after == before
    await assert_books_carry_stock(session, old["company_id"])
