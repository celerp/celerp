# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-074: a bulk action bar shows only while at least one row is selected, on every page that
has one, and the bank page's own bar style does not reach the other pages' bars."""
from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from .test_bank_page import _CSV, _bank, _header

pytestmark = pytest.mark.browser

_BARS = "#bulk-toolbar, #contact-bulk-toolbar, .bulk-toolbar, .bulkbar"


def _visible_bars(page: Page) -> int:
    return page.evaluate(
        "(sel) => [...document.querySelectorAll(sel)].filter(e => e.getClientRects().length > 0 "
        "&& getComputedStyle(e).visibility !== 'hidden').length", _BARS)


def test_inventory_bar_follows_the_selection(page: Page, ui_server, api):
    for i in range(3):
        api.post("/items", json={"sku": f"BAR-{i}", "name": f"Bar {i}", "quantity": 1, "sell_by": "piece"})
    page.goto(f"{ui_server}/inventory", wait_until="domcontentloaded")
    page.wait_for_selector("input.row-select")
    assert _visible_bars(page) == 0
    page.locator("input.row-select").first.check()
    expect(page.locator("#bulk-toolbar")).to_be_visible()
    page.locator("input.row-select").first.uncheck()
    expect(page.locator("#bulk-toolbar")).to_be_hidden()


def test_contacts_bar_follows_the_selection(page: Page, ui_server, api):
    for i in range(2):
        r = api.post("/crm/contacts", json={"name": f"Bar Contact {i}"})
        assert r.status_code in {200, 201}, r.text
    page.goto(f"{ui_server}/contacts", wait_until="domcontentloaded")
    page.wait_for_selector("input.row-select")
    assert _visible_bars(page) == 0
    page.locator("input.row-select").first.check()
    expect(page.locator("#contact-bulk-toolbar")).to_be_visible()


def test_bank_bar_shows_only_while_a_line_is_ticked(page: Page, api, tmp_path):
    bank_id = _bank(api)
    page.goto(f"/accounting/reconcile/bank/{bank_id}")
    f = tmp_path / "jan.csv"
    f.write_bytes(_CSV)
    page.locator('input[type="file"]').set_input_files(str(f))
    preview = page.locator("[data-testid=statement-preview]")
    expect(preview).to_be_visible(timeout=15000)
    _header(page, preview, ("0.00", "-347.97", "2026-01-01", "2026-01-31"))
    preview.get_by_role("button", name="Import").click()
    page.get_by_role("button", name="Confirm").click()
    expect(page.get_by_role("button", name="Suggest")).to_be_visible()
    page.goto(f"/accounting/reconcile/bank/{bank_id}?view=all")
    page.wait_for_selector("input[data-role=group]")
    groups = page.locator("input[data-role=group]")
    for i in range(groups.count()):
        groups.nth(i).uncheck()
    assert _visible_bars(page) == 0
    groups.first.check()
    expect(page.locator(".bulk-toolbar")).to_be_visible()
    expect(page.locator(".bulk-toolbar")).to_contain_text("Post ticked")
    groups.first.uncheck()
    expect(page.locator(".bulk-toolbar")).to_be_hidden()
