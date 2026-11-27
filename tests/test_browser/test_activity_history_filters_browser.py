# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser tests for the Activity History (/history) filter form."""
from __future__ import annotations

import os
import uuid
from urllib.parse import urlsplit

import psycopg2
import pytest

pytestmark = pytest.mark.browser


def _set_item_ledger_ts(item_id: str, ts_iso: str) -> None:
    parts = urlsplit(os.environ["DATABASE_URL"].replace("+asyncpg", ""))
    conn = psycopg2.connect(
        host=parts.hostname, port=parts.port, user=parts.username,
        password=parts.password, dbname=parts.path.lstrip("/"),
    )
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE ledger SET ts = %s::timestamptz WHERE entity_id = %s", (ts_iso, item_id))
            assert cur.rowcount >= 1
    finally:
        conn.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_history_date_range_can_shift_forward_into_next_month(page, ui_server, fresh_company, width):
    api = fresh_company
    tag = uuid.uuid4().hex[:6].upper()
    oct_sku = f"HIST-OCT-{tag}"
    nov_sku = f"HIST-NOV-{tag}"
    for sku, ts in ((oct_sku, "2026-10-15T12:00:00Z"), (nov_sku, "2026-11-15T12:00:00Z")):
        r = api.post("/items", json={
            "status": "available", "sku": sku, "name": f"History {sku}",
            "sell_by": "piece", "quantity": 1, "cost_total": 10.0,
        })
        assert r.status_code in (200, 201), r.text
        _set_item_ledger_ts(r.json()["id"], ts)

    page.set_viewport_size({"width": width, "height": 800})
    page.goto(f"{ui_server}/history?date_from=2026-10-01&date_to=2026-10-31", wait_until="load")
    content = page.locator(".main-content").inner_text()
    assert oct_sku in content and nov_sku not in content

    page.fill('form.list-filters input[name="date_from"]', "2026-11-01")
    page.fill('form.list-filters input[name="date_to"]', "2026-11-27")
    with page.expect_navigation(wait_until="load", timeout=4000):
        page.click('form.list-filters .filter-actions button[type="submit"]')

    assert "date_from=2026-11-01" in page.url
    assert "date_to=2026-11-27" in page.url
    content = page.locator(".main-content").inner_text()
    assert nov_sku in content and oct_sku not in content
