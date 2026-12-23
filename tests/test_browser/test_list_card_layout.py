# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (GEN-094): on a desktop window a list page's table card fills the window, with
few rows as with many; only the rows scroll, under a header that stays at their top; the footer
is pinned at the card's foot, with Rows per page on the left, the range in the middle and the
page buttons on the right."""
from __future__ import annotations

import re
import uuid

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser

_MAIN_BOTTOM_SPACE = 24  # .main-content's bottom padding: the card ends this far above the page footer


@pytest.fixture(scope="module")
def items(api):
    """{row count: the search that lists exactly that many items}."""
    found = {}
    for count in (6, 60):
        tag = uuid.uuid4().hex[:6]
        for i in range(count):
            r = api.post("/items", json={"sku": f"CARD{tag}-{i:02d}", "name": f"Card {i}", "quantity": 1,
                                         "sell_by": "piece"})
            assert r.status_code in (200, 201), r.text
        found[count] = f"CARD{tag}"
    return found


def _geometry(page) -> dict:
    return page.evaluate("""() => {
      const root = document.querySelector('[data-list-fill]');
      const wrap = root.querySelector('.table-scroll-wrap');
      const foot = root.querySelector('.list-footer');
      const brand = document.querySelector('.brand-footer');
      const r = el => el.getBoundingClientRect();
      const pager = root.querySelector('.pagination');
      const part = sel => r(pager.querySelector(sel));
      return {scrolls: document.documentElement.scrollHeight > innerHeight + 1,
              wrapBottom: r(wrap).bottom, footTop: r(foot).top, footBottom: r(foot).bottom,
              brandTop: r(brand).top, rowsScroll: wrap.classList.contains('rows-scroll'),
              boxScrolls: wrap.scrollHeight > wrap.clientHeight + 1,
              size: part('.per-page-select'), range: part('.page-count'), buttons: part('.page-buttons')};
    }""")


@pytest.mark.parametrize("rows", [6, 60])
@pytest.mark.parametrize("width, height", [(1470, 900), (1280, 800)])
def test_the_card_fills_the_window_and_the_footer_is_pinned(page, ui_server, items, rows, width, height):
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{ui_server}/inventory?q={items[rows]}&per_page=100", wait_until="load")
    expect(page.locator("#data-table tbody tr.data-row")).to_have_count(rows)
    expect(page.locator("#inventory-content .table-scroll-wrap")).to_have_class(re.compile(r"\brows-scroll\b"))
    page.wait_for_timeout(200)
    g = _geometry(page)
    assert not g["scrolls"], g
    # The footer sits right under the rows' box, and the card ends above the page's own bottom space.
    assert abs(g["footTop"] - g["wrapBottom"]) <= 1, g
    assert abs(g["brandTop"] - g["footBottom"] - _MAIN_BOTTOM_SPACE) <= 2, g
    # Only the long list scrolls inside its box.
    assert g["boxScrolls"] is (rows == 60), g
    # Rows per page, then the range, then the buttons, left to right.
    assert g["size"]["right"] < g["range"]["left"] < g["range"]["right"] < g["buttons"]["left"], g
