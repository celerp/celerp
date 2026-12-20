# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (INV-010): the inventory filter bar (Category, Type, Location, Clear filters)
filters in the URL, alone or combined, survives a reload, and the cards count what it lists."""
from __future__ import annotations

import re
import uuid

import pytest

pytestmark = pytest.mark.browser


@pytest.fixture()
def seeded(api):
    tag = uuid.uuid4().hex[:5].upper()
    a = api.post("/companies/me/locations", json={"name": f"Shelf A {tag}", "type": "warehouse"}).json()["id"]
    b = api.post("/companies/me/locations", json={"name": f"Shelf B {tag}", "type": "warehouse"}).json()["id"]
    rows = [("RING", "stocked", a), ("RING", "component", b), ("CHAIN", "stocked", b)]
    for i, (cat, kind, loc) in enumerate(rows):
        r = api.post("/items", json={"sku": f"F{tag}-{i}", "name": f"F{tag} {i}", "quantity": 1, "sell_by": "piece",
                                     "category": f"{cat}{tag}", "inventory_type": kind, "location_id": loc})
        assert r.status_code in (200, 201), r.text
    return tag, a, b


def _skus(page, tag):
    return sorted(set(re.findall(rf"F{tag}-\d", page.locator("#data-table").inner_text())))


def _pick(page, name, value):
    with page.expect_navigation():
        page.locator(f".inventory-filters select[name='{name}']").select_option(value)
    page.wait_for_selector("#data-table", timeout=10000)


def test_each_filter_alone_and_combined(page, ui_server, api, seeded):
    tag, a, b = seeded
    page.goto(f"{ui_server}/inventory?q=F{tag}", wait_until="domcontentloaded")
    page.wait_for_selector("#data-table", timeout=10000)
    assert _skus(page, tag) == [f"F{tag}-0", f"F{tag}-1", f"F{tag}-2"]

    _pick(page, "category", f"RING{tag}")
    assert _skus(page, tag) == [f"F{tag}-0", f"F{tag}-1"] and f"q=F{tag}" in page.url

    _pick(page, "inventory_type", "stocked")
    assert _skus(page, tag) == [f"F{tag}-0"]

    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#data-table", timeout=10000)
    assert _skus(page, tag) == [f"F{tag}-0"]
    assert page.locator(".inventory-filters select[name='inventory_type']").input_value() == "stocked"

    # Clear filters empties the whole row, the search with it, as on every list.
    with page.expect_navigation():
        page.locator(".inventory-filters a", has_text="Clear filters").click()
    assert not any(k in page.url for k in ("q=", "category=", "inventory_type="))
    page.goto(f"{ui_server}/inventory?q=F{tag}", wait_until="domcontentloaded")
    page.wait_for_selector("#data-table", timeout=10000)

    _pick(page, "location_id", b)
    assert _skus(page, tag) == [f"F{tag}-1", f"F{tag}-2"]
    # The cards count what the list shows.
    counts = [int(x) for x in page.locator(".status-card-count").all_inner_texts()]
    assert counts[0] == 2


@pytest.fixture()
def ranged(api):
    tag = uuid.uuid4().hex[:5].upper()
    for i, (qty, price) in enumerate([(1, 10), (5, 20), (10, 30), (20, 40)]):
        r = api.post("/items", json={"sku": f"R{tag}-{i}", "name": f"R{tag} {i}", "quantity": qty, "sell_by": "piece",
                                     "retail_price": price})
        assert r.status_code in (200, 201), r.text
    return tag


def _fill(page, name, value):
    if not page.locator(".filter-more[open]").count():  # the ranges sit under More filters
        page.locator(".filter-more > summary").click()
    with page.expect_navigation():
        page.locator(f".inventory-filters input[name='{name}']").fill(value)
        page.locator(f".inventory-filters input[name='{name}']").press("Enter")
    page.wait_for_selector("#data-table", timeout=10000)


def test_price_and_quantity_ranges(page, ui_server, api, ranged):
    tag = ranged
    page.goto(f"{ui_server}/inventory?q=R{tag}", wait_until="domcontentloaded")
    page.wait_for_selector("#data-table", timeout=10000)
    every = [f"R{tag}-{i}" for i in range(4)]
    assert sorted(set(re.findall(rf"R{tag}-\d", page.locator("#data-table").inner_text()))) == every

    _fill(page, "min_qty", "5")
    _fill(page, "max_qty", "10")
    got = lambda: sorted(set(re.findall(rf"R{tag}-\d", page.locator("#data-table").inner_text())))
    assert got() == [f"R{tag}-1", f"R{tag}-2"] and f"q=R{tag}" in page.url and "min_qty=5" in page.url
    # The cards and the footer count what the filters list.
    assert int(page.locator(".status-card-count").first.inner_text()) == 2
    assert "2" in page.locator(".list-footer").inner_text()

    _fill(page, "min_price", "25")
    assert got() == [f"R{tag}-2"]
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#data-table", timeout=10000)
    assert got() == [f"R{tag}-2"]
    assert page.locator(".inventory-filters input[name='min_price']").input_value() == "25"

    # Ranges survive a status card click and a search, and Clear filters drops them.
    with page.expect_navigation():
        page.locator(".status-card").first.click()
    page.wait_for_selector("#data-table", timeout=10000)
    assert "min_price=25" in page.url and got() == [f"R{tag}-2"]
    with page.expect_navigation():
        page.locator(".inventory-filters a", has_text="Clear filters").click()
    assert not any(k in page.url for k in ("q=", "min_", "max_"))
