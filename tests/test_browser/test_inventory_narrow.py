# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (INV-035): the inventory list on a narrow window. At 1100px a SKU stays on one
line however long the name beside it; at 600px the filters' box lines up with the cards above it
and the table under it."""
from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.browser


@pytest.fixture(scope="module")
def tag(api):
    tag = uuid.uuid4().hex[:5].upper()
    for i in range(2):
        r = api.post("/items", json={"sku": f"NW-F&B-{tag}-{i:03d}", "name": f"Narrow item with a long descriptive name {i}",
                                     "quantity": 1, "sell_by": "piece", "retail_price": 10})
        assert r.status_code in (200, 201), r.text
    return tag


def test_a_sku_stays_on_one_line_at_1100(page, ui_server, tag):
    page.set_viewport_size({"width": 1100, "height": 900})
    page.goto(f"{ui_server}/inventory?q=NW-F%26B-{tag}", wait_until="load")
    lines = page.evaluate("""() => [...document.querySelectorAll('#data-table td[data-col=sku] .cell-text')]
      .map(s => s.getClientRects().length)""")
    assert lines and set(lines) == {1}, lines


def test_the_filters_box_lines_up_with_the_cards_and_the_table_at_600(page, ui_server, tag):
    page.set_viewport_size({"width": 600, "height": 900})
    page.goto(f"{ui_server}/inventory?q=NW-F%26B-{tag}", wait_until="load")
    edges = page.evaluate("""() => ['.status-cards', '.list-toolbar', '#inventory-content .table-scroll-wrap'].map(s => {
      const r = document.querySelector(s).getBoundingClientRect(); return [Math.round(r.left), Math.round(r.right)]; })""")
    assert len({tuple(e) for e in edges}) == 1, edges
