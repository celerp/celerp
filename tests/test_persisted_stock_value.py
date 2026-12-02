# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Every physical inventory change keeps what each inventory account carries equal to the stock
recorded on it, measured on the lots as they are persisted after the change: two lots that
each book to the cent merge into one lot the account still carries to the cent."""
from __future__ import annotations

import uuid

import pytest

from stock_books import assert_settled
from test_helpers import merge_items

pytestmark = pytest.mark.asyncio


async def _lot(client, auth, cost: str) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"PSV-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 1, "sell_by": "piece",
        "status": "available", "cost_total": cost})
    assert r.status_code == 200, r.text
    return r.json()["id"]


@pytest.mark.parametrize("cost", ["0.004", "0.005", "450000000000000.06"])
async def test_merge_keeps_each_account_equal_to_its_stock(client, session, auth, cost):
    lots = [await _lot(client, auth, cost), await _lot(client, auth, cost)]
    await assert_settled(client, session, auth)
    r = await merge_items(client, headers=auth["headers"], json={"source_entity_ids": lots, "target_sku_from": lots[0]})
    assert r.status_code == 200, r.text
    await assert_settled(client, session, auth)
