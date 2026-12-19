# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-070: the inventory status cards' values are each status's rows at cost, given only to a
role that may see costs."""
from __future__ import annotations

import uuid

import pytest

from test_helpers import invite_user, register_admin


@pytest.mark.asyncio
async def test_cost_by_status_follows_cost_visibility(client, session):
    admin = {"Authorization": f"Bearer {await register_admin(client)}"}
    r = await client.post("/items", headers=admin, json={
        "sku": f"CB-{uuid.uuid4().hex[:6]}", "name": "Bead", "quantity": 2, "cost_price": 5.0, "sell_by": "piece"})
    assert r.status_code in (200, 201), r.text

    got = (await client.get("/items/valuation", headers=admin)).json()
    from celerp.services.money import money_total, to_decimal
    from celerp.services.pricing import is_cost_list_name
    cost_total = next(v for k, v in got["price_totals"].items() if is_cost_list_name(k))
    # The cards' values split the stock value at cost by status, to the cent.
    assert money_total(got["cost_by_status"].values()) == to_decimal(cost_total)
    assert to_decimal(got["cost_by_status"]["available"]) >= 10

    await client.patch("/companies/me/role-permissions", headers=admin,
                       json={"perm_key": "view_inventory_costs", "role_key": "viewer", "granted": False})
    viewer = {"Authorization": f"Bearer {await invite_user(client, session, admin, f'v{uuid.uuid4().hex[:5]}@c.test', 'viewer')}"}
    r = await client.get("/items/valuation", headers=viewer)
    assert r.status_code == 200, r.text
    assert "cost_by_status" not in r.json()
