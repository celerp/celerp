# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A change to a lot on hand splits at its quantity, for both kinds of lot.

What a lot records (lot_origin.recorded_value) is its cost total whatever it holds, else
its unit cost times its quantity. An edit books the change in that value on the lot's
inventory account: the part a quantity change moves at the cost the lot recorded goes to
stock gains or shrinkage, and the rest, a change to what the held stock cost, goes to
retained earnings and never reaches the profit and loss. An edit sets quantity and cost as
fields, so on a lot that records a cost total a quantity edit moves no value and an edit of
both is a cost correction alone; a count moves the cost with the units, so all it moves is
a gain or shrinkage. The same edit books the same totals typed at once or as a quantity
change followed by a cost change.

Each endpoint case names its start, the steps in order (an edit of fields, or a count), and
what gains, shrinkage and retained earnings move by (each account's net: a credit is
negative).
"""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from celerp.accounting_roles import AccountRole
from celerp.services.lot_origin import cost_corrected
from stock_books import assert_settled
from test_cost_correction_posting import _net_profit, _nets

GAIN, SHRINKAGE = AccountRole.STOCK_GAIN.value, AccountRole.STOCK_SHRINKAGE.value
RETAINED = AccountRole.RETAINED_EARNINGS.value

# Stocked at 10 units costing 100.00: the lot records its cost as a total.
TOTAL = {"quantity": 10, "cost_total": 100.0}
# An empty lot waiting at a unit cost of 10.00: it records a unit cost.
UNIT = {"quantity": 0, "cost_price": 10.0}

CASES = {
    "total-quantity-only": (TOTAL, [{"quantity": 12}], (0.0, 0.0, 0.0)),
    "total-cost-only": (TOTAL, [{"cost_total": 101.0}], (0.0, 0.0, -1.0)),
    "total-both-at-once": (TOTAL, [{"quantity": 12, "cost_total": 101.0}], (0.0, 0.0, -1.0)),
    "total-both-down-at-once": (TOTAL, [{"quantity": 8, "cost_total": 99.0}], (0.0, 0.0, 1.0)),
    "total-many-units-at-once": (TOTAL, [{"quantity": 1000, "cost_total": 101.0}], (0.0, 0.0, -1.0)),
    "total-quantity-then-cost": (TOTAL, [{"quantity": 12}, {"cost_total": 101.0}], (0.0, 0.0, -1.0)),
    "total-cost-then-quantity": (TOTAL, [{"cost_total": 101.0}, {"quantity": 12}], (0.0, 0.0, -1.0)),
    "total-unit-cost-with-quantity": (TOTAL, [{"quantity": 12, "cost_price": 11.0}], (0.0, 0.0, -32.0)),
    "total-cleared-with-quantity": (TOTAL, [{"quantity": 12, "cost_total": None}], (0.0, 0.0, 100.0)),
    "total-quantity-then-cleared": (TOTAL, [{"quantity": 12}, {"cost_total": None}], (0.0, 0.0, 100.0)),
    "total-counted-up": (TOTAL, [12], (-20.0, 0.0, 0.0)),
    "total-counted-down": (TOTAL, [8], (0.0, 20.0, 0.0)),
    "total-counted-then-cost": (TOTAL, [12, {"cost_total": 130.0}], (-20.0, 0.0, -10.0)),
    "unit-quantity-only": (UNIT, [{"quantity": 10}], (-100.0, 0.0, 0.0)),
    "unit-counted": (UNIT, [10], (-100.0, 0.0, 0.0)),
    "unit-both-at-once": (UNIT, [{"quantity": 10, "cost_price": 11.0}], (-100.0, 0.0, -10.0)),
    "unit-quantity-then-cost": (UNIT, [{"quantity": 10}, {"cost_price": 11.0}], (-100.0, 0.0, -10.0)),
    "unit-gains-total-with-quantity": (UNIT, [{"quantity": 10, "cost_total": 130.0}], (-100.0, 0.0, -30.0)),
    "unit-cleared-with-quantity": (UNIT, [{"quantity": 10, "cost_price": None}], (0.0, 0.0, 0.0)),
}


async def _lot(client, auth, start: dict) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"VS-{uuid.uuid4().hex[:6]}", "name": "Lot", "sell_by": "piece", "status": "available", **start})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _step(client, auth, lot: str, step) -> None:
    if isinstance(step, dict):
        r = await client.patch(f"/items/{lot}", headers=auth["headers"], json={
            "fields_changed": {k: {"old": None, "new": v} for k, v in step.items()}, "confirm_value_jump": True})
    else:
        r = await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": step})
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("start, steps, moved", list(CASES.values()), ids=list(CASES))
async def test_a_count_is_gain_or_shrinkage_and_a_cost_change_is_retained_earnings(
        client, session, auth, start, steps, moved):
    lot = await _lot(client, auth, start)
    before = await _nets(session, auth, GAIN, SHRINKAGE, RETAINED)
    profit = await _net_profit(client, auth)

    for step in steps:
        await _step(client, auth, lot, step)

    after = await _nets(session, auth, GAIN, SHRINKAGE, RETAINED)
    gain, shrinkage, retained = moved
    assert {k: round(after[k] - before[k], 2) for k in after} == \
        {GAIN: gain, SHRINKAGE: shrinkage, RETAINED: retained}
    assert await _net_profit(client, auth) == round(profit - gain - shrinkage, 2)
    await assert_settled(client, session, auth)


HELD_TOTAL = {"quantity": 10, "cost_total": 100.0}
HELD_UNIT = {"quantity": 10, "cost_price": 10.0}  # a lot holding units at a unit cost alone


@pytest.mark.parametrize("before, after, event_type, corrected", [
    (HELD_TOTAL, {"quantity": 12, "cost_total": 100.0}, "item.updated", "0"),
    (HELD_TOTAL, {"quantity": 12, "cost_total": 101.0}, "item.updated", "1"),
    (HELD_TOTAL, {"quantity": 1000, "cost_total": 101.0}, "item.patched", "1"),
    (HELD_TOTAL, {"quantity": 12, "cost_price": 9.0}, "item.updated", "8"),
    (HELD_TOTAL, {"quantity": 12, "cost_total": 120.0}, "item.quantity.adjusted", "0"),
    (HELD_TOTAL, {"quantity": 8, "cost_total": 80.0}, "item.consumed", "0"),
    (HELD_UNIT, {"quantity": 12, "cost_price": 10.0}, "item.updated", "0"),
    (HELD_UNIT, {"quantity": 10, "cost_price": 11.0}, "item.updated", "10"),
    (HELD_UNIT, {"quantity": 12, "cost_price": 11.0}, "item.updated", "12"),
    (HELD_UNIT, {"quantity": 12, "cost_price": 10.0, "cost_total": 130.0}, "item.updated", "10"),
    (HELD_UNIT, {"quantity": 12}, "item.updated", "-120"),
], ids=["total-quantity", "total-both", "total-many-units", "total-to-unit-cost", "total-count",
        "total-consumed", "unit-quantity", "unit-cost", "unit-both", "unit-gains-total", "unit-cleared"])
def test_the_cost_part_of_a_change_is_what_the_cost_moves_at_the_new_quantity(before, after, event_type, corrected):
    assert cost_corrected(before, after, event_type, "USD") == Decimal(corrected)
