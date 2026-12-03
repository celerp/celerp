# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BSL-1.1
"""A bill part received on a released Celerp (v2.10.0) is received to the end on this build
off what is left of its freight: the standing entry's charge less what the receipts before
the upgrade capitalised, as they booked it. The last receipt empties the clearing account
exactly, whatever the release's arithmetic took before it.

Initial conditions per test: the released company (tests/fixtures/released_ledgers/v2.10.0.json)
stored as v2.10.0 left it and started on this build: a bill for 3 units at 10.00 with freight
F, finalized, 1 unit received under the release.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from test_money_partition_oracle import _net
from test_receipt_accounting import _receive
from test_rebuild_keeps_booked_values import _upgraded

pytestmark = pytest.mark.asyncio


async def _receive_the_rest(client, session, company: str, freight: Decimal, first: Decimal) -> None:
    """The release's receipt of 1 took ``first`` of ``freight``; the receipt of the other 2
    takes the rest exactly, so 1130-FRT ends at zero and the lots carry all of the freight."""
    old = await _upgraded(session, company)
    cid, bill = old["company_id"], old["runs"]["bill"]
    assert (await _net(session, cid, "1130-FRT"))["1130-FRT"] == freight - first
    r = await _receive(client, {"headers": old["headers"]}, bill,
                       {"po_line_index": 0, "sku": "PART", "name": "Part", "quantity_received": 2})
    assert r.status_code == 200, r.text
    assert (await _net(session, cid, "1130-FRT"))["1130-FRT"] == 0


async def test_a_receipt_that_took_less_than_its_share_leaves_nothing_in_clearing(client, session):
    # The owner's reproduction: 33,333,333,333,333.36 before, so the rest is ...66,666.74, not ...66,666.73.
    await _receive_the_rest(client, session, "part_received", Decimal("100000000000000.10"),
                            Decimal("33333333333333.36"))


async def test_a_receipt_that_took_more_than_its_share_lets_the_last_one_through(client, session):
    # The release took 33,333,333,333,333.36 of a freight whose exact third is ...333.35.
    await _receive_the_rest(client, session, "drawn_ahead", Decimal("100000000000000.06"),
                            Decimal("33333333333333.36"))
