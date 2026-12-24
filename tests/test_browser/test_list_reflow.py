# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (GEN-115): status cards and a document's summary strip reflow into even rows at
every width (never a lone card on a row of its own), a card label wraps between words and never
inside one, Clear filters keeps a row with the filters at 1100px, and a table wider than its box
shades the edge that has more columns past it."""
from __future__ import annotations

import uuid

import pytest
from playwright.sync_api import expect

from .conftest import css_class

pytestmark = pytest.mark.browser

# The rows a set of boxes falls into: how many boxes share each top.
ROWS = """sel => { const tops = {};
  document.querySelectorAll(sel).forEach(e => { const t = Math.round(e.getBoundingClientRect().top); tops[t] = (tops[t] || 0) + 1; });
  return Object.keys(tops).map(Number).sort((a, b) => a - b).map(t => tops[t]); }"""


def _even(rows: list[int]) -> bool:
    """One row, or rows of the same size give or take one, none of them a lone box."""
    return len(rows) == 1 or (max(rows) - min(rows) <= 1 and min(rows) > 1)


@pytest.fixture(scope="module")
def invoice(api):
    r = api.post("/docs", json={"doc_type": "invoice", "line_items": [
        {"name": "Work", "description": "Work", "quantity": 1, "unit_price": 50, "line_total": 50}]})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


@pytest.fixture(scope="module")
def wide_items(api):
    """Items whose names make the inventory table wider than its box at 1100px."""
    tag = uuid.uuid4().hex[:5].upper()
    for i in range(3):
        r = api.post("/items", json={"sku": f"RF{tag}-{i}", "name": f"Reflow item with a long descriptive name {tag} {i}",
                                     "quantity": 1, "sell_by": "piece", "category": f"Reflow category {tag}",
                                     "retail_price": 10})
        assert r.status_code in (200, 201), r.text
    return tag


@pytest.mark.parametrize("width", [1470, 1280, 1100, 600])
@pytest.mark.parametrize("path", ["/docs?type=invoice", "/docs?type=bill", "/docs?type=purchase_order",
                                  "/docs?type=debit_note", "/inventory"])
def test_status_cards_fall_into_even_rows(page, ui_server, path, width):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{ui_server}{path}", wait_until="load")
    rows = page.evaluate(ROWS, ".status-cards > .status-card")
    assert sum(rows) > 1 and _even(rows), rows
    # The cards of a row are one height.
    heights = page.evaluate("""() => { const by = {};
      document.querySelectorAll('.status-cards > .status-card').forEach(c => { const r = c.getBoundingClientRect();
        (by[Math.round(r.top)] = by[Math.round(r.top)] || new Set()).add(Math.round(r.height)); });
      return Object.values(by).map(s => s.size); }""")
    assert set(heights) == {1}, heights


@pytest.mark.parametrize("width", [1470, 1100, 600])
def test_a_document_summary_strip_falls_into_even_rows(page, ui_server, invoice, width):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{ui_server}/docs/{invoice}", wait_until="load")
    rows = page.evaluate(ROWS, ".doc-summary-strip > .doc-summary-fact")
    assert sum(rows) > 1 and _even(rows), rows


@pytest.mark.parametrize("width", [1470, 1100])
def test_a_card_label_wraps_between_words_in_german(page, browser_context, ui_server, width):
    browser_context.add_cookies([{"name": "celerp_lang", "value": "de", "url": ui_server}])
    try:
        page.set_viewport_size({"width": width, "height": 900})
        page.goto(f"{ui_server}/docs?type=purchase_order", wait_until="load")
        labels = page.evaluate("""() => [...document.querySelectorAll('.status-card-label')].map(l => {
          const s = getComputedStyle(l);
          return {text: l.textContent, wrap: s.overflowWrap, brk: s.wordBreak, hyph: s.hyphens,
                  fits: l.scrollWidth <= l.clientWidth + 1}; })""")
        assert any("ZURÜCKGEGEBEN" in x["text"].upper() for x in labels), labels
        for label in labels:
            assert (label["wrap"], label["brk"], label["hyph"]) == ("normal", "normal", "manual"), label
            assert label["fits"], label
    finally:
        browser_context.add_cookies([{"name": "celerp_lang", "value": "en", "url": ui_server}])


@pytest.mark.parametrize("path", ["/docs?type=invoice", "/docs?type=debit_note", "/inventory", "/contacts/customers"])
def test_clear_filters_keeps_a_row_with_the_filters_at_1100(page, ui_server, path):
    page.set_viewport_size({"width": 1100, "height": 900})
    page.goto(f"{ui_server}{path}", wait_until="load")
    clear = page.locator(".list-toolbar .filter-reset")
    expect(clear).to_be_visible()
    shares = page.evaluate("""() => {
      const c = document.querySelector('.list-toolbar .filter-reset').getBoundingClientRect();
      const others = [...document.querySelectorAll('.list-toolbar .filter-field, .list-toolbar .filter-more, .list-toolbar .column-manager-row')]
        .map(e => e.getBoundingClientRect()).filter(r => r.width > 0);
      return others.some(r => r.top < c.bottom && r.bottom > c.top); }""")
    assert shares


def test_a_table_wider_than_its_box_shades_the_edge_with_more(page, ui_server, wide_items):
    page.set_viewport_size({"width": 1100, "height": 900})
    page.goto(f"{ui_server}/inventory?q=RF{wide_items}", wait_until="load")
    box = page.locator("#inventory-content .table-scroll-wrap").first
    assert box.evaluate("b => b.scrollWidth > b.clientWidth + 1")
    expect(box).to_have_class(css_class("scroll-more-right"))
    # The shade is drawn wide and dark enough to be seen.
    shade = box.evaluate("b => { const s = getComputedStyle(b, '::after'); return [s.backgroundImage, parseFloat(s.width)]; }")
    assert shade[0] != "none" and shade[1] >= 32, shade
    box.evaluate("b => b.scrollLeft = b.scrollWidth")
    expect(box).to_have_class(css_class("scroll-more-left"))
    expect(box).not_to_have_class(css_class("scroll-more-right"))


@pytest.fixture(scope="module")
def many_wide_items(api):
    """Enough wide rows that the inventory table's own box scrolls down as well as across."""
    tag = uuid.uuid4().hex[:5].upper()
    for i in range(40):
        r = api.post("/items", json={"sku": f"RV{tag}-{i:02d}", "name": f"Reflow row with a long descriptive name {tag} {i}",
                                     "quantity": 1, "sell_by": "piece", "category": f"Reflow category {tag}",
                                     "retail_price": 10})
        assert r.status_code in (200, 201), r.text
    return tag


def test_the_shade_stays_in_view_when_the_rows_scroll_down(page, ui_server, many_wide_items):
    page.set_viewport_size({"width": 1100, "height": 800})
    page.goto(f"{ui_server}/inventory?q=RV{many_wide_items}&per_page=100", wait_until="load")
    box = page.locator("#inventory-content .table-scroll-wrap").first
    expect(box).to_have_class(css_class("rows-scroll"))
    expect(box).to_have_class(css_class("scroll-more-right"))
    box.evaluate("b => b.scrollTop = 300")
    page.wait_for_timeout(100)
    # The shade is drawn over the rows in view, wherever the box is scrolled to.
    seen = box.evaluate("""b => { const m = new DOMMatrixReadOnly(getComputedStyle(b, '::after').transform);
      return [b.scrollTop, m.m42]; }""")
    assert seen[0] > 0 and abs(seen[1] - seen[0]) <= 1, seen
