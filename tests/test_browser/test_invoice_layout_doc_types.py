# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The invoice line-table design (single-level header, PCS/WEIGHT inline in the
description cell, unit merged into the quantity cell) is shared by the outbound,
item-priced doc types: invoice, "Consignment Out" (memo) and "Lists" (list).

These assert memo + list drafts render with that layout, like invoices do.
"""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from .conftest import saved_column_layout

pytestmark = pytest.mark.browser


def _make_draft(api, doc_type):
    r = api.post("/docs", json={
        "doc_type": doc_type,
        "status": "draft",
        "line_items": [{"name": "Widget", "quantity": 2, "unit_price": 5.0, "line_total": 10.0}],
        "total": 10.0,
    })
    assert r.status_code in {200, 201}, f"create {doc_type} failed: {r.text}"
    return r.json()["id"]


@pytest.mark.parametrize("doc_type", ["invoice", "memo", "list"])
def test_outbound_docs_use_invoice_line_layout(page, ui_server, api, doc_type):
    doc_id = _make_draft(api, doc_type)
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    page.wait_for_selector("table.doc-lines", timeout=5000)

    # the invoice-layout style hook is applied
    assert page.locator("table.doc-lines.doc-lines--invoice").count() == 1, (
        f"{doc_type}: line table is missing the doc-lines--invoice layout class"
    )
    # PCS/WEIGHT live inline in the description cell
    assert page.locator("table.doc-lines .desc-measures").count() >= 1, (
        f"{doc_type}: description cell has no inline .desc-measures"
    )
    # the unit is merged into the quantity cell, so there is no standalone UNIT column -
    # in the HEADER *or* the body rows. A stray body col-unit cell shifts every following
    # column right by one (tax lands under the Total header). Guard both.
    assert page.locator("table.doc-lines thead th.col-unit").count() == 0, (
        f"{doc_type}: a standalone UNIT column is present (unit should merge into qty)"
    )
    assert page.locator("table.doc-lines tbody td.col-unit").count() == 0, (
        f"{doc_type}: body rows have a stray col-unit cell (columns will shift right)"
    )
    # Every body row must have exactly as many cells as the header has columns, so each
    # cell sits under its own header (no shift).
    header_cols = page.locator("table.doc-lines thead th").count()
    body_cells = page.eval_on_selector_all(
        "table.doc-lines tbody tr",
        "rows => rows.map(r => r.querySelectorAll(':scope > td').length)")
    assert all(n == header_cols for n in body_cells), (
        f"{doc_type}: row/column count mismatch - header={header_cols}, rows={body_cells}"
    )
    assert page.locator("table.doc-lines .qty-unit-wrap").count() >= 1, (
        f"{doc_type}: quantity cell is missing the merged .qty-unit-wrap"
    )


@pytest.mark.parametrize("doc_type", ["invoice", "memo"])
def test_print_view_preserves_weight_unit(page, ui_server, api, doc_type):
    """The /print view must show the weight WITH its unit (sourced from the parcel),
    for every invoice-layout doc type — previously only invoices were enriched, so a
    memo printed the weight value with no unit. The line takes the whole parcel: only
    then is the parcel's weight the line's own (a part of a parcel has no known weight)."""
    r = api.post("/items", json={"status": "available", 
        "sku": f"RZ-WU-{doc_type}", "name": "Weighted Widget", "quantity": 5,
        "sell_by": "piece", "weight": 4.5, "weight_unit": "carat",
    })
    item_id = r.json()["id"]
    d = api.post("/docs", json={
        "doc_type": doc_type, "status": "draft",
        "line_items": [{"sku": f"RZ-WU-{doc_type}", "entity_id": item_id,
                        "quantity": 5, "unit_price": 1.0, "line_total": 5.0}],
        "total": 5.0,
    })
    doc_id = d.json()["id"]
    page.goto(f"{ui_server}/docs/{doc_id}/print", wait_until="domcontentloaded")
    body = page.content()
    assert "4.5 carat" in body, (
        f"{doc_type} print dropped the weight unit; expected '4.5 carat' in the print HTML"
    )

def test_doc_lines_columns_scale_proportionally(page, ui_server, api):
    """The line table fills its container (rightmost column pinned to the right edge), column
    widths are percentages, and they rescale when the viewport changes — not fixed pixels.
    Below its readable minimum (a phone) it scrolls instead: test_header_alignment covers that."""
    doc_id = _make_draft(api, "invoice")
    page.set_viewport_size({"width": 1400, "height": 900})
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    table = page.locator("table.doc-lines")
    table.wait_for(state="visible", timeout=5000)
    page.wait_for_function(
        "() => { const t = document.querySelector('table.doc-lines thead th'); "
        "return t && t.style.width.endsWith('%'); }", timeout=5000)

    def table_w():
        return page.evaluate("document.querySelector('table.doc-lines').offsetWidth")

    def container_w():
        return page.evaluate(
            "document.querySelector('.doc-section--lines').clientWidth")

    # Widths are stored/applied as percentages, and the table fills its container at this size.
    th_widths = page.eval_on_selector_all(
        "table.doc-lines thead th", "els => els.map(e => e.style.width)")
    assert all(w.endswith("%") for w in th_widths if w), th_widths
    wide_table, wide_container = table_w(), container_w()
    assert abs(wide_table - wide_container) <= 4, (wide_table, wide_container)

    # Shrink the viewport: the table scales down with the container (proportional, not fixed px).
    page.set_viewport_size({"width": 1240, "height": 900})
    page.wait_for_function(
        "(w) => document.querySelector('table.doc-lines').offsetWidth < w",
        arg=wide_table, timeout=5000)  # poll until the layout settles (no fixed sleep -> no flake)
    narrow_table, narrow_container = table_w(), container_w()
    assert narrow_table < wide_table, (narrow_table, wide_table)        # it actually shrank
    assert abs(narrow_table - narrow_container) <= 4, (narrow_table, narrow_container)  # still fills


def test_doc_lines_resize_persists_as_percent(page, ui_server, api):
    """Dragging a column handle stores percentages (not px) and they restore on reload."""
    doc_id = _make_draft(api, "invoice")
    page.set_viewport_size({"width": 1400, "height": 900})
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    page.wait_for_function(
        "() => { const t = document.querySelector('table.doc-lines thead th'); "
        "return t && t.style.width.endsWith('%'); }", timeout=5000)

    handle = page.locator("table.doc-lines thead th .col-resize-handle").first
    handle.scroll_into_view_if_needed()  # the line table sits below the fold on a long doc page
    box = handle.bounding_box()
    cy = box["y"] + box["height"] / 2
    page.mouse.move(box["x"] + box["width"] / 2, cy)
    page.mouse.down()
    page.mouse.move(box["x"] + 120, cy, steps=6)
    page.mouse.up()

    # Widths are saved per doc type with the user's column setup (see col_resize_script call).
    vals = saved_column_layout(api, "doc_lines_invoice", lambda l: bool(l.get("widths"))).get("widths")
    assert vals and all(isinstance(v, (int, float)) for v in vals.values()), vals  # numeric %, not '120px'


def test_doc_lines_inputs_fill_their_cells(page, ui_server, api):
    """Line inputs (description, qty, unit price, total) fill their cell — no wasted space
    from the old fixed input cap or the reserved (but hidden) measure area."""
    doc_id = _make_draft(api, "invoice")
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    page.wait_for_selector("table.doc-lines tbody tr", timeout=5000)

    def fill_ratio(col):
        return page.evaluate(
            "(c) => { const cell = document.querySelector('td.'+c);"
            "const inp = cell.querySelector('input:not([type=hidden]),select');"
            "return inp ? inp.offsetWidth / cell.clientWidth : 0; }", col)

    # Each input spans essentially the whole cell (only the small cell padding remains).
    for col in ("col-desc", "col-unit-price", "col-total"):
        assert fill_ratio(col) >= 0.9, f"{col} input leaves wasted space: {fill_ratio(col)}"


def test_doc_lines_headers_align_over_their_column_and_qty_inputs_uniform(page, ui_server, api):
    """Headers over figures are right-aligned over them, every other header is centred, and the
    quantity input is the same width on every row (the unit slot is reserved even when a row has
    no unit)."""
    g = api.post("/items", json={"status": "available", "sku": "HQ-G", "name": "Gold", "quantity": 10, "sell_by": "carat",
                                 "weight": 10, "weight_unit": "carat"}).json()["id"]
    r = api.post("/docs", json={"doc_type": "invoice", "status": "draft", "line_items": [
        {"sku": "HQ-G", "entity_id": g, "name": "Gold", "quantity": 2, "unit_price": 500, "line_total": 1000},
        {"name": "Plain", "quantity": 1, "unit_price": 120, "line_total": 120}], "total": 1120})
    doc_id = r.json()["id"]
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    page.wait_for_selector("table.doc-lines tbody tr", timeout=5000)

    figures = ("col-qty", "col-unit-price", "col-disc", "col-tax", "col-total")
    for f in figures:
        head = page.locator(f"table.doc-lines thead th.{f}")
        expect(head).to_have_count(1)
        expect(head).to_have_css("text-align", "right")
    others = page.locator("table.doc-lines thead th" + "".join(f":not(.{f})" for f in figures))
    for i in range(others.count()):
        expect(others.nth(i)).to_have_css("text-align", "center")

    qty_widths = page.eval_on_selector_all(
        "td.col-qty input[data-name=quantity]", "els => els.map(e => Math.round(e.offsetWidth))")
    assert len(qty_widths) == 2 and qty_widths[0] == qty_widths[1], qty_widths  # same width on both rows


def test_doc_lines_quantity_shows_its_unit_in_full(page, ui_server, api):
    """A sent purchase order line ordered by a unit reads in full in the Qty column ('4.25 carat'),
    not cut to '4.25 ...' by a column narrower than a number and its unit."""
    r = api.post("/docs", json={"doc_type": "purchase_order", "status": "draft", "line_items": [
        {"name": "Rough sapphire", "quantity": 4.25, "unit": "carat", "unit_price": 100, "line_total": 425}],
        "total": 425})
    assert r.status_code in {200, 201}, r.text
    doc_id = r.json()["id"]
    assert api.post(f"/docs/{doc_id}/send", json={"sent_via": "manual"}).status_code == 200
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    cell = page.locator("table.doc-lines tbody td.col-qty").first
    expect(cell).to_contain_text("4.25 carat")
    fits = cell.evaluate("c => c.scrollWidth <= c.clientWidth")
    assert fits, cell.evaluate("c => [c.scrollWidth, c.clientWidth]")


def test_doc_lines_unit_reads_in_full_on_a_phone(page, ui_server, api):
    """On a phone the line table sits at its minimum width and scrolls; a draft purchase order's
    Unit column still shows 'piece' whole, not cut to 'pie...'."""
    r = api.post("/docs", json={"doc_type": "purchase_order", "status": "draft", "line_items": [
        {"name": "Ring box", "quantity": 3, "unit": "piece", "unit_price": 10, "line_total": 30}], "total": 30})
    assert r.status_code in {200, 201}, r.text
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{ui_server}/docs/{r.json()['id']}", wait_until="domcontentloaded")
    cell = page.locator("table.doc-lines tbody td.col-unit").first
    expect(cell).to_contain_text("piece")
    assert cell.evaluate("c => c.scrollWidth <= c.clientWidth"), cell.evaluate("c => [c.scrollWidth, c.clientWidth]")
