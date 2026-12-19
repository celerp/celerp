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


async def _receive_the_rest(client, session, company: str, freight: Decimal, first: Decimal) -> dict:
    """The release's receipt of 1 took ``first`` of ``freight``; the receipt of the other 2
    takes the rest exactly, so 1130-FRT ends at zero and the lots carry all of the freight."""
    old = await _upgraded(session, company)
    cid, bill = old["company_id"], old["runs"]["bill"]
    assert (await _net(session, cid, "1130-FRT"))["1130-FRT"] == freight - first
    r = await _receive(client, {"headers": old["headers"]}, bill,
                       {"po_line_index": 0, "sku": "PART", "name": "Part", "quantity_received": 2})
    assert r.status_code == 200, r.text
    assert (await _net(session, cid, "1130-FRT"))["1130-FRT"] == 0
    return old


async def test_a_receipt_that_took_less_than_its_share_leaves_nothing_in_clearing(client, session):
    # The owner's reproduction: 33,333,333,333,333.36 before, so the rest is ...66,666.74, not ...66,666.73.
    await _receive_the_rest(client, session, "part_received", Decimal("100000000000000.10"),
                            Decimal("33333333333333.36"))


async def test_a_receipt_that_took_more_than_its_share_lets_the_last_one_through(client, session):
    # The release took 33,333,333,333,333.36 of a freight whose exact third is ...333.35.
    await _receive_the_rest(client, session, "drawn_ahead", Decimal("100000000000000.06"),
                            Decimal("33333333333333.36"))


async def test_goods_sent_back_take_the_freight_each_receipt_booked(client, session):
    """The 2 units this build received sent back one at a time, then the release's 1: each
    takes its lot's freight as its receipt booked it (half of ...66,666.70 is ...33,333.35,
    never half of a share worked out again, ...33,333.36), and the last takes the rest, so the
    lots give back the whole freight and the books hold no stock."""
    from test_receipt_accounting import _return

    from celerp.models.projections import Projection

    freight = Decimal("100000000000000.06")
    old = await _receive_the_rest(client, session, "drawn_ahead", freight, Decimal("33333333333333.36"))
    cid, bill, auth = old["company_id"], old["runs"]["bill"], {"headers": old["headers"]}
    released, ours = (await session.get(Projection, {"company_id": cid, "entity_id": bill})).state["received_item_ids"]
    for lot, written_off in ((ours, "33333333333333.35"), (ours, "66666666666666.70"), (released, freight)):
        r = await _return(client, auth, bill, lot, 1)
        assert r.status_code == 200, r.text
        assert (await _net(session, cid, "6970"))["6970"] == Decimal(written_off)
    assert (await _net(session, cid, "1130-P"))["1130-P"] == 0


async def test_the_last_receipt_takes_the_whole_remainder_and_a_negative_one_is_refused():
    """landed_received alone: the receipt bringing the last unit of a line takes whatever is
    left of the charge; a remainder below zero (clearing drawn past the charge) is refused by
    name. No released company reaches a negative remainder (a bill whose goods are in stock
    cannot go back to draft, and a finalized bill's freight does not change), so it is
    exercised here directly."""
    from fastapi import HTTPException

    from celerp.services.landed_cost import landed_received

    allocation, lines = {0: {"freight": Decimal("0.30")}}, [{"quantity": 3}]
    last = [(0, Decimal(1), True)]
    assert landed_received(allocation, lines, {0: Decimal(2)}, last, {"freight": Decimal("0.11")}, "USD") \
        == [{"freight": Decimal("0.11")}]
    with pytest.raises(HTTPException) as refused:
        landed_received(allocation, lines, {0: Decimal(2)}, last, {"freight": Decimal("-0.01")}, "USD")
    assert refused.value.detail["message_key"] == "landed.err_clearing_overdrawn", refused.value.detail
