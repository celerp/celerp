# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The inventory bulk actions list follows the selected rows: Expire is off, and says why,
while a selected lot cannot expire; an expired lot is not offered Make Available, and
Restore brings it back."""
from __future__ import annotations

import uuid

import pytest
from playwright.sync_api import expect

from .conftest import answer_confirms

pytestmark = pytest.mark.browser

_BLOCKED = "Expire (only for available stock)"


def _option(page, value: str):
    return page.locator(f'#bulk-action-select option[value="{value}"]')


def _toggle(page, item_id: str) -> None:
    page.locator(f'input.row-select[value="{item_id}"]').click()


def test_an_expired_lot_is_offered_restore_and_not_expire(page, ui_server, api):
    tag = uuid.uuid4().hex[:6]
    ids = [api.post("/items", json={"sku": f"BXP-{tag}-{n}", "name": "Lot", "sell_by": "piece",
                                    "quantity": 1}).json()["id"] for n in range(2)]
    gone, stock = ids
    assert api.post("/items/bulk/make-available", json={"entity_ids": ids}).status_code == 200
    assert api.post("/items/bulk/expire", json={"entity_ids": [gone]}).status_code == 200

    answer_confirms(page)
    page.goto(f"{ui_server}/inventory?status=available,expired&q={tag}", wait_until="domcontentloaded")
    page.evaluate("window.CelerpSelection && window.CelerpSelection.clear()")
    expire = _option(page, "expire")

    _toggle(page, stock)
    expect(expire).to_be_enabled()
    expect(expire).to_have_text("Expire")
    _toggle(page, gone)
    expect(expire).to_be_disabled()
    expect(expire).to_have_text(_BLOCKED)
    assert _option(page, "make_available").evaluate("o => o.hidden")
    _toggle(page, gone)
    expect(expire).to_be_enabled()
    expect(expire).to_have_text("Expire")

    page.goto(f"{ui_server}/inventory?status=expired&q={tag}", wait_until="domcontentloaded")
    page.evaluate("window.CelerpSelection && window.CelerpSelection.clear()")
    _toggle(page, gone)
    expect(_option(page, "restore")).to_have_text("Restore")
    page.locator("#bulk-action-select").select_option("restore")
    page.wait_for_timeout(500)
    assert api.get(f"/items/{gone}").json()["status"] == "available"
