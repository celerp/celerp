# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A change to what stock on hand cost is a correction, not income.

Correcting the cost of goods the company still holds moves the lot's inventory account
against retained earnings, the account the books already use when existing stock is first
put on them; the profit and loss statement shows nothing for it. A change in how many units
a lot holds is a real gain or loss and stays on stock gains or shrinkage. A change of both
at once is split between them.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from celerp.accounting_roles import LOT_ACCOUNT_FIELD, AccountRole
from celerp.models.projections import Projection
from stock_books import assert_settled
from test_cost_restatement import _item, _set_cost, _state
from test_lot_value_boundary import _role
from test_money_stock_and_contact_invariants import _account_net
from test_receipt_accounting import _doc, _finalize, _receive, _return

pytestmark = pytest.mark.asyncio

GAIN, SHRINKAGE = AccountRole.STOCK_GAIN.value, AccountRole.STOCK_SHRINKAGE.value
RETAINED = AccountRole.RETAINED_EARNINGS.value


async def _nets(session, auth, *roles: str) -> dict[str, float]:
    return {role: await _account_net(session, auth["company_id"], await _role(session, auth, role)) for role in roles}


async def _net_profit(client, auth) -> float:
    r = await client.get("/accounting/pnl", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return round(float(r.json()["net_profit"]), 2)


async def _confirmed_cost(client, auth, lot: str, cost_total: float):
    """Type a cost, confirming a large change wherever the editor asks for it."""
    return await client.patch(f"/items/{lot}", headers=auth["headers"], json={
        "fields_changed": {"cost_total": {"old": None, "new": cost_total}}, "confirm_value_jump": True})


@pytest.mark.parametrize("new_cost, retained", [(160.0, -60.0), (40.0, 60.0)], ids=["up", "down"])
async def test_cost_correction_on_held_stock_books_retained_earnings(client, session, auth, new_cost, retained):
    lot = await _item(client, auth, 100.0)
    before = await _nets(session, auth, GAIN, SHRINKAGE, RETAINED)
    profit = await _net_profit(client, auth)

    r = await _set_cost(client, auth, lot, new_cost)

    assert r.status_code == 200, r.text
    after = await _nets(session, auth, GAIN, SHRINKAGE, RETAINED)
    assert after[RETAINED] - before[RETAINED] == retained
    assert after[GAIN] == before[GAIN] and after[SHRINKAGE] == before[SHRINKAGE]
    assert await _net_profit(client, auth) == profit
    await assert_settled(client, session, auth)


async def test_repeated_thousandfold_corrections_leave_pnl_untouched(client, session, auth):
    """12,250 typed as 12,250,000 and then 12,250,000,000 on the same day: the inventory
    account follows each value and the profit and loss statement shows none of it."""
    lot = await _item(client, auth, 12_250.0)
    before = await _nets(session, auth, GAIN, RETAINED)
    profit = await _net_profit(client, auth)

    for value in (12_250_000.0, 12_250_000_000.0):
        r = await _confirmed_cost(client, auth, lot, value)
        assert r.status_code == 200, r.text

    after = await _nets(session, auth, GAIN, RETAINED)
    assert after[GAIN] == before[GAIN]
    assert after[RETAINED] - before[RETAINED] == -(12_250_000_000.0 - 12_250.0)
    assert await _net_profit(client, auth) == profit
    await assert_settled(client, session, auth)


async def test_quantity_change_still_books_stock_gain_and_shrinkage(client, session, auth):
    """Units found or lost are a real gain or loss: 5 at 10.00 counted up to 8 is a 30.00
    gain, then down to 3 a 50.00 shrinkage; retained earnings never move."""
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"QG-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 5, "sell_by": "piece",
        "status": "available", "cost_price": 10.0})
    assert r.status_code == 200, r.text
    lot = r.json()["id"]
    before = await _nets(session, auth, GAIN, SHRINKAGE, RETAINED)

    r = await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": 8})
    assert r.status_code == 200, r.text
    r = await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": 3})
    assert r.status_code == 200, r.text

    after = await _nets(session, auth, GAIN, SHRINKAGE, RETAINED)
    assert after[GAIN] - before[GAIN] == -30.0
    assert after[SHRINKAGE] - before[SHRINKAGE] == 50.0
    assert after[RETAINED] == before[RETAINED]
    await assert_settled(client, session, auth)


async def test_price_and_quantity_in_one_change_is_a_cost_correction(client, session, auth):
    """5 at 10.00 edited to 8 at 12.00 in one change: the stocked lot records its cost as a
    total, which a quantity edit alone leaves as it is, so the units typed in move no value
    of their own and the whole 46.00 is a correction of what the stock cost, as it is when
    the quantity and the cost are edited one after the other."""
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"QP-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 5, "sell_by": "piece",
        "status": "available", "cost_price": 10.0})
    assert r.status_code == 200, r.text
    lot = r.json()["id"]
    before = await _nets(session, auth, GAIN, SHRINKAGE, RETAINED)

    r = await client.patch(f"/items/{lot}", headers=auth["headers"], json={"fields_changed": {
        "quantity": {"old": 5, "new": 8}, "cost_price": {"old": 10.0, "new": 12.0}}})

    assert r.status_code == 200, r.text
    after = await _nets(session, auth, GAIN, SHRINKAGE, RETAINED)
    assert after[RETAINED] - before[RETAINED] == -46.0
    assert after[GAIN] == before[GAIN]
    assert after[SHRINKAGE] == before[SHRINKAGE]
    await assert_settled(client, session, auth)


async def test_remaining_scope_revaluation_books_retained_earnings(client, session, auth):
    """The cost editor's remaining-stock scope sets what the held stock cost; it is the same
    correction and books the same way."""
    lot = await _item(client, auth, 100.0)
    before = await _nets(session, auth, GAIN, RETAINED)

    r = await _set_cost(client, auth, lot, 130.0, scope="remaining")

    assert r.status_code == 200, r.text
    after = await _nets(session, auth, GAIN, RETAINED)
    assert after[RETAINED] - before[RETAINED] == -30.0
    assert after[GAIN] == before[GAIN]
    await assert_settled(client, session, auth)


async def test_transform_cost_override_books_retained_earnings(client, session, auth):
    """A transform that sets a new cost for what it makes corrects what the stock cost."""
    lot = await _item(client, auth, 100.0)
    assert (await _state(session, auth, lot)).get(LOT_ACCOUNT_FIELD)
    before = await _nets(session, auth, GAIN, SHRINKAGE, RETAINED)

    r = await client.post(f"/items/{lot}/transform", headers=auth["headers"], json={
        "child_sku": f"TX-{uuid.uuid4().hex[:6]}", "child_category": "Processed", "child_sell_by": "piece",
        "child_quantity": 1.0, "child_cost_total": 140.0})

    assert r.status_code == 200, r.text
    after = await _nets(session, auth, GAIN, SHRINKAGE, RETAINED)
    assert after[RETAINED] - before[RETAINED] == -40.0
    assert after[GAIN] == before[GAIN] and after[SHRINKAGE] == before[SHRINKAGE]
    await assert_settled(client, session, auth)


async def test_supplier_return_after_cost_correction_reverses_retained_earnings(client, session, auth):
    """4 bought at 12.50 (50.00), their cost corrected to 80.00, then all 4 sent back: the
    supplier credits the 50.00 billed and the 30.00 correction goes back off retained
    earnings, so neither stock gains nor shrinkage carry anything for it."""
    sku = f"RTN-{uuid.uuid4().hex[:6]}"
    po = await _doc(client, auth, "purchase_order", [{"sku": sku, "name": "Beads", "quantity": 4, "unit_price": 12.5}])
    r = await _receive(client, auth, po, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 4})
    assert r.status_code == 200, r.text
    await _finalize(client, auth, po)
    [lot] = (await _state(session, auth, po))["received_item_ids"]
    before = await _nets(session, auth, GAIN, SHRINKAGE, RETAINED)

    r = await _set_cost(client, auth, lot, 80.0)
    assert r.status_code == 200, r.text
    corrected = await _nets(session, auth, RETAINED)

    r = await _return(client, auth, po, lot, 4)

    assert r.status_code == 200, r.text
    after = await _nets(session, auth, GAIN, SHRINKAGE, RETAINED)
    assert after[RETAINED] - corrected[RETAINED] == 30.0
    assert after == before
    await assert_settled(client, session, auth)


async def _value_entries(session, auth, lot: str) -> int:
    session.expire_all()
    ids = (await session.execute(select(Projection.entity_id).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry"))).scalars().all()
    return sum(1 for entity_id in ids if f"{lot}:value-changed:" in entity_id)


@pytest.mark.parametrize("change", [
    {"sell_by": {"old": "piece", "new": "gram"}, "weight": {"old": None, "new": 1}, "weight_unit": {"old": None, "new": "gram"}},
    {"unit": {"old": None, "new": "box"}},
], ids=["sell_by", "unit"])
async def test_a_change_that_moves_no_value_books_nothing(client, session, auth, change):
    """How the lot is sold or counted records no new value: nothing is booked and every
    account stays where it was."""
    lot = await _item(client, auth, 100.0)
    before = await _nets(session, auth, GAIN, SHRINKAGE, RETAINED)

    r = await client.patch(f"/items/{lot}", headers=auth["headers"], json={"fields_changed": change})

    assert r.status_code == 200, r.text
    assert await _value_entries(session, auth, lot) == 0
    assert await _nets(session, auth, GAIN, SHRINKAGE, RETAINED) == before


async def test_clearing_a_cost_never_reaches_the_pnl(client, session, auth):
    """Taking a held lot's cost away is a change to what the stock cost, not a loss: stock
    gains and shrinkage stay where they were and the books still carry the stock."""
    lot = await _item(client, auth, 100.0)
    before = await _nets(session, auth, GAIN, SHRINKAGE)
    profit = await _net_profit(client, auth)

    r = await client.patch(f"/items/{lot}", headers=auth["headers"], json={
        "fields_changed": {"cost_total": {"old": 100.0, "new": None}}})

    assert r.status_code == 200, r.text
    assert await _nets(session, auth, GAIN, SHRINKAGE) == before
    assert await _net_profit(client, auth) == profit
    await assert_settled(client, session, auth)
