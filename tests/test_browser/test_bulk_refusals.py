# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (INV-031): an inventory bulk action a ticked lot cannot take stays in the menu,
disabled, with the reason its own check gives (on the option and in the hint beside the menu),
instead of failing after the confirmation; untick that lot and the action is offered again."""
from __future__ import annotations

import uuid

import pytest
from playwright.sync_api import expect

from .conftest import htmx_idle

pytestmark = pytest.mark.browser


@pytest.fixture(scope="module")
def lots(api):
    """{"available", "expired", "draft"}: a lot of each, all under one search tag."""
    tag = uuid.uuid4().hex[:5].upper()
    ids = {}
    for name in ("available", "expired", "draft"):
        r = api.post("/items", json={"sku": f"REF{tag}-{name}", "name": f"Refusal {name}", "quantity": 1, "sell_by": "piece"})
        assert r.status_code in (200, 201), r.text
        ids[name] = r.json()["id"]
    for name in ("available", "expired"):
        if api.get(f"/items/{ids[name]}").json().get("status") == "draft":
            assert api.post("/items/bulk/make-available", json={"entity_ids": [ids[name]]}).status_code == 200
    assert api.post("/items/bulk/expire", json={"entity_ids": [ids["expired"]]}).status_code == 200
    return tag, ids


def _option(page, value):
    return page.locator(f'#bulk-action-select option[value="{value}"]')


def test_expire_is_disabled_with_its_reason_while_an_expired_lot_is_ticked(page, ui_server, lots):
    tag, ids = lots
    page.goto(f"{ui_server}/inventory?status=all&q=REF{tag}", wait_until="load")
    htmx_idle(page)
    page.locator(f'.row-select[value="{ids["available"]}"]').check()
    expect(_option(page, "expire")).to_be_enabled()
    expect(page.locator("#bulk-action-hint")).to_be_hidden()
    page.locator(f'.row-select[value="{ids["expired"]}"]').check()
    expect(_option(page, "expire")).to_be_disabled()
    reason = _option(page, "expire").get_attribute("title")
    assert reason and "expired" in reason.lower(), reason
    expect(page.locator("#bulk-action-hint")).to_be_visible()
    expect(page.locator("#bulk-action-hint")).to_contain_text(reason)
    page.locator(f'.row-select[value="{ids["expired"]}"]').uncheck()
    expect(_option(page, "expire")).to_be_enabled()
    expect(page.locator("#bulk-action-hint")).to_be_hidden()


def test_make_available_is_disabled_with_its_reason_beside_a_lot_that_is_not_a_draft(page, ui_server, lots):
    tag, ids = lots
    page.goto(f"{ui_server}/inventory?status=all&q=REF{tag}", wait_until="load")
    htmx_idle(page)
    page.locator(f'.row-select[value="{ids["draft"]}"]').check()
    option = _option(page, "make_available")
    assert option.evaluate("o => !o.hidden && !o.disabled")
    page.locator(f'.row-select[value="{ids["expired"]}"]').check()
    assert option.evaluate("o => !o.hidden && o.disabled")
    assert "Expired" in (option.get_attribute("title") or "")
    expect(page.locator("#bulk-action-hint")).to_contain_text(option.get_attribute("title"))
