# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""INV-010: the item list filters by a quantity range and a price range (the company's base price
list), server-side, together with the other filters, and the valuation totals follow them."""
from __future__ import annotations

import pytest

from test_helpers import default_location_id, register_admin

pytestmark = pytest.mark.asyncio

# sku, quantity, retail price
_ROWS = [("RNG-A", 1, 10.0), ("RNG-B", 5, 20.0), ("RNG-C", 10, 30.0), ("RNG-D", 20, None)]


async def _seed(client):
    tok = await register_admin(client)
    headers = {"Authorization": f"Bearer {tok}"}
    loc = await default_location_id(client, headers)
    for sku, qty, price in _ROWS:
        body = {"sku": sku, "name": sku, "quantity": qty, "location_id": loc, "sell_by": "piece",
                "status": "available", "category": "Ring" if sku != "RNG-C" else "Chain"}
        if price is not None:
            body["retail_price"] = price
        r = await client.post("/items", json=body, headers=headers)
        assert r.status_code == 200, r.text
    return headers


async def _skus(client, headers, **params):
    r = await client.get("/items", params={"limit": 100, "q": "RNG", **params}, headers=headers)
    assert r.status_code == 200, r.text
    return sorted(i["sku"] for i in r.json()["items"])


async def test_quantity_range(client):
    h = await _seed(client)
    assert await _skus(client, h, min_qty=5) == ["RNG-B", "RNG-C", "RNG-D"]
    assert await _skus(client, h, max_qty=5) == ["RNG-A", "RNG-B"]
    assert await _skus(client, h, min_qty=5, max_qty=10) == ["RNG-B", "RNG-C"]


async def test_price_range_skips_unpriced_items(client):
    h = await _seed(client)
    assert await _skus(client, h, min_price=20) == ["RNG-B", "RNG-C"]
    assert await _skus(client, h, max_price=20) == ["RNG-A", "RNG-B"]
    assert await _skus(client, h, min_price=15, max_price=25) == ["RNG-B"]


async def test_ranges_combine_with_other_filters_and_totals_follow(client):
    h = await _seed(client)
    assert await _skus(client, h, category="Ring", min_qty=5) == ["RNG-B", "RNG-D"]
    assert await _skus(client, h, min_price=20, category="Chain") == ["RNG-C"]
    v = await client.get("/items/valuation", params={"q": "RNG", "min_qty": 5, "max_qty": 10}, headers=h)
    assert v.status_code == 200, v.text
    assert v.json()["total_scoped_count"] == 2
    assert v.json()["count_by_status"] == {"available": 2}
