# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Where a run puts what it made: the product's own location, else the one place its made
stock already is, else the company's default location."""
from __future__ import annotations

import uuid

import pytest

from mfg_runs import complete, product, run
from test_cost_restatement import _item, _sell, _state

pytestmark = pytest.mark.asyncio


async def _location(client, auth, *, default: bool = False) -> str:
    r = await client.post("/companies/me/locations", headers=auth["headers"], json={
        "name": f"Room {uuid.uuid4().hex[:6]}", "type": "warehouse", "is_default": default})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


async def _move(client, auth, item: str, location: str) -> None:
    r = await client.post(f"/items/{item}/transfer", headers=auth["headers"], json={"to_location_id": location})
    assert r.status_code == 200, r.text


async def _make(client, session, auth, item: str) -> str:
    """Make one and return the lot it was received as."""
    order = await run(client, auth, item, 1)
    r = await complete(client, auth, order)
    assert r.status_code == 200, r.text
    return (await _state(session, auth, order))["receipts"][0]["lot_item_id"]


async def _where(session, auth, lot: str) -> str | None:
    return (await _state(session, auth, lot)).get("location_id")


async def test_output_goes_to_the_default_location(client, session, auth):
    main = await _location(client, auth, default=True)
    await _location(client, auth)
    item = await product(client, auth, [(await _item(client, auth, 10.0, qty=10), 1)])
    assert await _where(session, auth, await _make(client, session, auth, item)) == main


async def test_output_goes_to_the_products_own_location(client, session, auth):
    await _location(client, auth, default=True)
    shelf = await _location(client, auth)
    item = await product(client, auth, [(await _item(client, auth, 10.0, qty=10), 1)])
    await _move(client, auth, item, shelf)
    assert await _where(session, auth, await _make(client, session, auth, item)) == shelf


async def test_output_follows_earlier_output_only_while_it_is_in_one_place(client, session, auth):
    main = await _location(client, auth, default=True)
    shelf, store = await _location(client, auth), await _location(client, auth)
    item = await product(client, auth, [(await _item(client, auth, 10.0, qty=10), 1)])
    first = await _make(client, session, auth, item)
    await _move(client, auth, first, shelf)
    second = await _make(client, session, auth, item)
    assert await _where(session, auth, second) == shelf
    await _move(client, auth, second, store)
    assert await _where(session, auth, await _make(client, session, auth, item)) == main


async def test_a_sold_lot_does_not_choose_where_the_next_one_goes(client, session, auth):
    main = await _location(client, auth, default=True)
    dispatch = await _location(client, auth)
    item = await product(client, auth, [(await _item(client, auth, 10.0, qty=10), 1)])
    first = await _make(client, session, auth, item)
    await _move(client, auth, first, dispatch)
    await _sell(client, session, auth, first)
    assert await _where(session, auth, await _make(client, session, auth, item)) == main


async def test_a_sold_lot_elsewhere_does_not_hide_the_one_place_stock_is(client, session, auth):
    await _location(client, auth, default=True)
    dispatch, shelf = await _location(client, auth), await _location(client, auth)
    item = await product(client, auth, [(await _item(client, auth, 10.0, qty=10), 1)])
    first, second = await _make(client, session, auth, item), await _make(client, session, auth, item)
    await _move(client, auth, first, dispatch)
    await _sell(client, session, auth, first)
    await _move(client, auth, second, shelf)
    assert await _where(session, auth, await _make(client, session, auth, item)) == shelf
