# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The exact amount survives the whole pipeline: a bill's landed cost is allocated, received,
capitalised and sent back as absolute amounts, and a lot value formed from other figures (a unit
cost times a quantity, the share units keep, what a customer return brings back) is judged exactly
as computed on a live write, while a replay of stored history keeps what it was given."""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from test_bill_money_to_the_cent import _goods
from test_cost_restatement import _item, _state
from test_money_stock_and_contact_invariants import _account_net, _auth_company
from test_receipt_accounting import _doc, _finalize, _receive, _return

_FREIGHT = "450000000000000.06"
_UNSTORABLE = "money.err_total_unstorable"


def _d(v) -> Decimal:
    return Decimal(str(v))


def _refused(r, key: str = _UNSTORABLE) -> None:
    assert r.status_code == 422, r.text
    assert key in r.text, r.text


def test_landed_allocation_is_each_lines_exact_amount():
    from celerp.services.landed_cost import allocate_landed_cost

    out = allocate_landed_cost([{"key": 0, "value": 50.0, "qty": 5.0}], [{"kind": "freight", "amount": _FREIGHT}], "USD")
    assert out == {0: {"freight": Decimal(_FREIGHT)}}


def test_a_formed_lot_value_is_judged_live_and_kept_on_replay():
    from celerp.services.money import live_write, round_basis

    formed = Decimal("450000000000000.06") * 2
    assert round_basis(formed, refuse="live") == float(formed)  # replay keeps history as it was
    with live_write("USD"), pytest.raises(Exception) as refused:
        round_basis(formed, refuse="live")
    assert _UNSTORABLE in str(refused.value.detail)


@pytest.mark.asyncio
async def test_a_live_write_with_no_company_known_judges_by_every_minor_unit(monkeypatch):
    """R33 L1: an event whose company row cannot be read is still a live write, judged against the
    minor unit of every currency, never against a currency guessed for it."""
    from celerp.projections.engine import ProjectionEngine
    from celerp.services import money

    seen = []

    async def _locked(session, entry):
        return None

    async def _write(session, entry, projection):
        seen.append(money._stored_places())
        return None, None

    class _NoCompany:
        async def get(self, model, key):
            return None

    monkeypatch.setattr(ProjectionEngine, "_locked_projection", staticmethod(_locked))
    monkeypatch.setattr(ProjectionEngine, "_refuse_other_kind", staticmethod(lambda entry, projection: None))
    monkeypatch.setattr(ProjectionEngine, "_write", staticmethod(_write))
    await ProjectionEngine.apply_event(_NoCompany(), type("Entry", (), {"company_id": uuid.uuid4()})())
    assert seen == [money._MINOR_UNITS]
    with money.live_write(None), pytest.raises(Exception) as refused:
        money.round_basis(Decimal("83030920993190.389"), refuse="live")  # a float keeps the cent, not the fils
    assert _UNSTORABLE in str(refused.value.detail)
    with money.live_write("USD"):
        assert money.round_basis(Decimal("83030920993190.389"), refuse="live") == 83030920993190.39


@pytest.mark.asyncio
async def test_landed_cost_received_capitalises_the_bill_exactly(client, session, auth):
    """Owner audit P1: freight of 450,000,000,000,000.06 over five units received capitalises
    exactly that, never 450,000,000,000,000.10, and leaves nothing in clearing; sending the goods
    back takes all of it out again."""
    from celerp.services.landed_cost import compute_bill_landed_allocation

    bill = await _doc(client, auth, "bill", [_goods(10.0, 5)], shipping=float(_FREIGHT))
    await _finalize(client, auth, bill)
    state = await _state(session, auth, bill)
    assert await compute_bill_landed_allocation(session, auth["company_id"], state) == {0: {"freight": Decimal(_FREIGHT)}}
    sku = state["line_items"][0]["sku"]
    r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 5})
    assert r.status_code == 200, r.text
    [lot] = (await _state(session, auth, bill))["received_item_ids"]
    assert [_d(v) for v in (await _state(session, auth, lot))["landed_costs"].values()] == [Decimal(_FREIGHT)]
    company = auth["company_id"]
    assert _d(await _account_net(session, company, "1130-FRT")) == 0
    assert _d(await _account_net(session, company, "1130-P")) == Decimal(_FREIGHT) + 50
    r = await _return(client, auth, bill, lot, 5)
    assert r.status_code == 200, r.text
    assert _d(await _account_net(session, company, "1130-P")) == 0
    assert _d(await _account_net(session, company, "1130-FRT")) == 0


@pytest.mark.asyncio
async def test_freight_received_in_fractional_parts_capitalises_the_charge_exactly(client, session, auth):
    """Owner audit P1 (partition invariance): a bill of 0.3 units with freight of
    100,000,000,000,000.10 received as 0.1 then 0.2 capitalises exactly that, never .11, and
    leaves clearing at 0; sending both parts back takes all of it out again."""
    freight = "100000000000000.10"
    bill = await _doc(client, auth, "bill", [_goods(10.0, 0.3)], shipping=float(freight))
    await _finalize(client, auth, bill)
    sku = (await _state(session, auth, bill))["line_items"][0]["sku"]
    company = auth["company_id"]
    for qty in (0.1, 0.2):
        r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": qty})
        assert r.status_code == 200, r.text
    lots = (await _state(session, auth, bill))["received_item_ids"]
    landed = [_d(v) for lot in lots for v in (await _state(session, auth, lot))["landed_costs"].values()]
    assert sum(landed) == Decimal(freight), landed
    assert _d(await _account_net(session, company, "1130-FRT")) == 0
    for lot, qty in zip(lots, (0.1, 0.2)):
        r = await _return(client, auth, bill, lot, qty, key=str(uuid.uuid4()))
        assert r.status_code == 200, r.text
    assert _d(await _account_net(session, company, "1130-P")) == 0
    assert _d(await _account_net(session, company, "1130-FRT")) == 0


@pytest.mark.asyncio
async def test_a_unit_cost_times_quantity_the_books_cannot_keep_is_refused(client, session, auth):
    """Owner audit P2: a unit cost of 450,000,000,000,000.06 for two units is a basis of
    900,000,000,000,000.12, which no stored float keeps to the cent: refused by name, never
    stored as 900,000,000,000,000.10."""
    sku = f"EX-{uuid.uuid4().hex[:6]}"
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": sku, "name": "Lot", "quantity": 2, "sell_by": "piece", "status": "available",
        "cost_price": float(_FREIGHT)})
    _refused(r)


@pytest.mark.asyncio
async def test_a_quantity_cut_keeps_an_exact_share_or_is_refused(client, session, auth):
    """R31 F4: units staying keep their exact share of the lot's cost, which comes back whole
    when they return; a share the books cannot keep is refused, never stored short."""
    lot = await _item(client, auth, 100.0, qty=3)
    for qty, cost in ((1, 100 / 3), (3, 100.0)):
        r = await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": qty})
        assert r.status_code == 200, r.text
        assert (await _state(session, auth, lot))["cost_total"] == pytest.approx(cost, abs=1e-9)
    assert (await _state(session, auth, lot))["cost_total"] == 100.0
    big = await _item(client, auth, 67785345100250.21, qty=3)
    _refused(await client.post(f"/items/{big}/adjust", headers=auth["headers"], json={"new_qty": 2}))
    assert (await _state(session, auth, big))["cost_total"] == 67785345100250.21


@pytest.mark.asyncio
@pytest.mark.parametrize("currency, value, qty, cut, refused", [
    ("VND", "190000004000", 7, 3, False), ("USD", "190000004000", 7, 3, False),
    ("KWD", "7118713689132.607", 3, 2, True)])
async def test_a_cut_is_judged_by_the_minor_unit_of_the_books_currency(client, session, currency, value, qty, cut, refused):
    """R32 L1: a lot's value is kept in the books' currency, so a share is storable when the
    float keeps that currency's minor unit. A VND company cutting a lot of 190,000,004,000 from 7
    units to 3 keeps its share to the dong (a USD one to the cent), though a float does not keep
    it to a fourth decimal place; a KWD share the float does not keep to the fils is refused by
    name and the lot is left as it was."""
    auth = await _auth_company(session, currency)
    lot = await _item(client, auth, float(value), qty=qty)
    r = await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": cut})
    state = await _state(session, auth, lot)
    if refused:
        _refused(r)
        assert (state["quantity"], _d(state["cost_total"])) == (qty, Decimal(value))
    else:
        assert r.status_code == 200, r.text
        assert (state["quantity"], _d(state["cost_total"])) == (cut, _d(float(Decimal(value) * cut / qty)))


@pytest.mark.asyncio
async def test_a_transform_takes_the_parents_absolute_cost(client, session, auth):
    """R31 F3: a parent written with only a unit cost hands the child unit cost x quantity
    judged exactly, never a float rebuilt from it."""
    from celerp.models.projections import Projection

    lot = await _item(client, auth, 1.0, qty=2)
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": lot})
    state = {k: v for k, v in row.state.items() if k not in ("cost_base", "cost_total", "cost_landed")}
    row.state = {**state, "cost_price": float(_FREIGHT)}
    await session.commit()
    r = await client.post(f"/items/{lot}/transform", headers=auth["headers"], json={
        "child_sku": f"TX-{uuid.uuid4().hex[:6]}", "child_quantity": 2, "child_sell_by": "piece",
        "child_category": "General"})
    _refused(r)


@pytest.mark.asyncio
async def test_a_customer_return_comes_back_at_the_exact_cost_the_sale_relieved(client, session, auth):
    """R31 F2: three units costing 100.00 sold and all returned come back at 100.00, not at a
    unit cost of 33.3333333333 times three."""
    from test_bill_money_to_the_cent import _sell

    lot = await _item(client, auth, 100.0, qty=3)
    sku = (await _state(session, auth, lot))["sku"]
    invoice = await _sell(client, auth, lot, 3)
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "credit_note", "original_doc_id": invoice, "total": 150, "subtotal": 150, "tax": 0,
        "line_items": [{"name": "Lot", "sku": sku, "quantity": 3, "unit_price": 50, "sell_by": "piece"}]})
    assert r.status_code == 200, r.text
    note = r.json()["id"]
    await _finalize(client, auth, note)
    r = await client.post(f"/docs/{note}/receive-return", headers=auth["headers"],
                          json={"items": [{"sku": sku, "quantity": 3, "item_id": lot}]})
    assert r.status_code == 200, r.text
    back = r.json()["received_items"][0]["item_id"]
    assert (await _state(session, auth, back))["cost_total"] == 100.0
