# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Returning a component keeps whether its cost was known: one with no cost entered stays
cost unknown, and so does what is made from it; one that truly cost nothing stays known."""
from __future__ import annotations

import pytest

from celerp_inventory.services import goods_cost_known
from mfg_runs import complete, give_back, issue, product, run
from test_cost_restatement import _item, _state

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("cost, known", [(None, False), (0.0, True), (10.0, True)])
@pytest.mark.parametrize("issued, returned", [(5, [5]), (3, [3]), (5, [2, 3])])
async def test_a_returned_component_keeps_whether_its_cost_was_known(
        client, session, auth, cost, known, issued, returned):
    raw = await _item(client, auth, cost, qty=5)
    made = await product(client, auth, [(raw, 1)])
    assert goods_cost_known(await _state(session, auth, raw)) is known
    order = await run(client, auth, made, issued)
    assert (await issue(client, auth, order)).status_code == 200
    for qty in returned:
        r = await give_back(client, auth, order, [(raw, qty)])
        assert r.status_code == 200, r.text
        state = await _state(session, auth, raw)
        assert goods_cost_known(state) is known
    assert (state["quantity"], state.get("cost_total") or 0) == (5, cost or 0)

    assert (await complete(client, auth, order)).status_code == 200
    lot = (await _state(session, auth, order))["receipts"][0]["lot_item_id"]
    assert goods_cost_known(await _state(session, auth, lot)) is known
