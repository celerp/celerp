# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A change that moves an item's value by 1,000 times is stopped before it is saved.

Typing 12,250,000 for a lot worth 12,250 is far more often a slip than a real change. Each
editor a person uses (the item edit, the price set, the quantity adjust and the cost cell)
stops such a change, says why, and saves it only when the person confirms it. A first cost
on an item with no value yet, and a smaller change, are saved at once.
"""
from __future__ import annotations

import json
import re
import uuid

import pytest
from sqlalchemy import select

from celerp.models.projections import Projection
from stock_books import assert_settled
from test_cost_restatement import _item, _set_cost, _state
from test_list_old_rule_total_ui import _browser, _token

pytestmark = pytest.mark.asyncio

JUMP = "inventory.confirm_value_jump"


def _stopped(r) -> None:
    """The change was stopped for confirmation, naming the reason."""
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["message_key"] == JUMP, r.text


async def _value_entries(session, auth, lot: str) -> int:
    session.expire_all()
    rows = (await session.execute(select(Projection.entity_id).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry"))).scalars().all()
    return sum(1 for entity_id in rows if f"{lot}:value-changed:" in entity_id)


async def _price(client, auth, lot: str, new_price: float, **extra):
    return await client.post(f"/items/{lot}/price", headers=auth["headers"],
                             json={"price_type": "cost_price", "new_price": new_price, **extra})


async def _counted(client, auth, unit_cost: float = 10.0) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"VJ-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 1, "sell_by": "piece",
        "status": "available", "cost_price": unit_cost})
    assert r.status_code == 200, r.text
    return r.json()["id"]


@pytest.mark.parametrize("door", ["patch", "price"])
async def test_thousandfold_cost_change_is_stopped_until_confirmed(client, session, auth, door):
    lot = await _item(client, auth, 12_250.0)

    r = await (_set_cost(client, auth, lot, 12_250_000.0) if door == "patch" else _price(client, auth, lot, 12_250_000.0))

    _stopped(r)
    assert float((await _state(session, auth, lot))["cost_total"]) == 12_250.0
    assert await _value_entries(session, auth, lot) == 0


async def test_thousandfold_quantity_change_is_stopped_until_confirmed(client, session, auth):
    """One unit at 10.00 counted as 1,000 units moves the item's value 1,000 times."""
    lot = await _counted(client, auth)

    r = await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": 1000})

    _stopped(r)
    assert float((await _state(session, auth, lot))["quantity"]) == 1.0


async def test_thousandfold_decrease_is_stopped(client, session, auth):
    lot = await _item(client, auth, 12_250_000.0)

    r = await _set_cost(client, auth, lot, 12_250.0)

    _stopped(r)
    assert float((await _state(session, auth, lot))["cost_total"]) == 12_250_000.0


@pytest.mark.parametrize("door", ["patch", "price", "adjust"])
async def test_confirmed_change_saves_and_books_once(client, session, auth, door):
    """Confirmed, the stopped change is saved as typed and books one entry."""
    lot = await (_counted(client, auth) if door == "adjust" else _item(client, auth, 10.0))
    send = {
        "patch": lambda **x: client.patch(f"/items/{lot}", headers=auth["headers"], json={
            "fields_changed": {"cost_total": {"old": None, "new": 10_000.0}}, **x}),
        "price": lambda **x: _price(client, auth, lot, 10_000.0, **x),
        "adjust": lambda **x: client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": 1000, **x}),
    }[door]
    _stopped(await send())

    r = await send(confirm_value_jump=True)

    assert r.status_code == 200, r.text
    state = await _state(session, auth, lot)
    assert float(state["quantity"] if door == "adjust" else state["cost_total"]) == (1000.0 if door == "adjust" else 10_000.0)
    assert await _value_entries(session, auth, lot) == 1
    await assert_settled(client, session, auth)


async def test_first_cost_on_valueless_item_is_not_stopped(client, session, auth):
    """An item with no value has nothing to compare with: filling in its cost is saved."""
    lot = await _item(client, auth, None)

    r = await _set_cost(client, auth, lot, 12_250_000.0)

    assert r.status_code == 200, r.text
    assert float((await _state(session, auth, lot))["cost_total"]) == 12_250_000.0


@pytest.mark.parametrize("new_cost", [12_250.0 * 999, 12_250.0 / 999], ids=["up", "down"])
async def test_smaller_change_is_not_stopped(client, session, auth, new_cost):
    lot = await _item(client, auth, 12_250.0)

    r = await _set_cost(client, auth, lot, round(new_cost, 2))

    assert r.status_code == 200, r.text


async def test_cost_cell_shows_warning_with_save_anyway_and_cancel(client, session, auth):
    """The cost cell keeps its editor open with the reason, a Save anyway that resends what was
    typed with the confirmation, and a Cancel; nothing is saved until Save anyway."""
    lot = await _item(client, auth, 12_250.0)

    async with _browser(_token(auth)) as ui:
        r = await ui.patch(f"/api/items/{lot}/field/cost_price_total", data={"value": "12250000"})

        assert r.status_code == 200, r.text[:300]
        assert float((await _state(session, auth, lot))["cost_total"]) == 12_250.0
        assert "cell-error" in r.text and "cell--error" in r.text
        vals = [json.loads(v.replace("&quot;", '"')) for v in re.findall(r'hx-vals="([^"]*)"', r.text)]
        confirm = [v for v in vals if v.get("confirm_value_jump") in (True, "true", "1")]
        assert confirm, r.text[:600]
        assert 'data-cancel' in r.text or 'hx-get="/api/items/' in r.text, r.text[:600]

        r = await ui.patch(f"/api/items/{lot}/field/cost_price_total", data={"value": "12250000", **confirm[0]})

    assert r.status_code == 200, r.text[:300]
    assert float((await _state(session, auth, lot))["cost_total"]) == 12_250_000.0
