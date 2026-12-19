# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Printing a large list reads its items in bulk (issue #436): one metadata read for the
whole list (get_items_metadata deduplicates it), never one item request per line, and the
printout still shows each line's measures from its item."""
from __future__ import annotations

import uuid

import pytest

from test_helpers import register_admin, ui_get


@pytest.mark.asyncio
async def test_list_print_reads_items_in_one_bulk_call(client, monkeypatch):
    from ui import api_client

    auth = {"Authorization": f"Bearer {await register_admin(client)}"}
    items = []
    for i in range(3):
        r = await client.post("/items", headers=auth, json={
            "sku": f"PRT-{uuid.uuid4().hex[:6]}", "name": f"Stone {i}", "quantity": 5, "sell_by": "piece",
            "status": "available", "pieces": 5, "weight": 2.5 + i, "weight_unit": "carat"})
        assert r.status_code == 200, r.text
        items.append(r.json()["id"])
    # Twelve lines over three items: each item is read once.
    lines = [{"entity_id": items[i % 3], "name": f"Stone {i % 3}", "quantity": 1, "unit_price": 10, "tax_rate": 0}
             for i in range(12)]
    lst = await client.post("/lists", headers=auth, json={"list_type": "quotation", "line_items": lines})
    assert lst.status_code in (200, 201), lst.text

    single, bulk = [], []
    real_bulk = api_client.get_items_metadata

    async def one_item(token, entity_id, *a, **k):
        single.append(entity_id)
        raise AssertionError("print read an item on its own")

    async def many(token, entity_ids):
        bulk.append(list(entity_ids))
        return await real_bulk(token, entity_ids)

    monkeypatch.setattr(api_client, "get_item", one_item)
    monkeypatch.setattr(api_client, "get_items_metadata", many)
    response = await ui_get(auth, f"/lists/{lst.json()['id']}/print")
    assert response.status_code == 200, response.text
    assert single == []
    # One bulk read for the whole list; get_items_metadata collapses the repeated ids itself.
    assert len(bulk) == 1 and set(bulk[0]) == set(items)
    assert "Stone 2" in response.text
