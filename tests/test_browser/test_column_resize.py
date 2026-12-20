# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Playwright: resizable columns on the inventory and contacts data tables.

Both pages render the shared ``data_table`` (``#data-table``, ``thead
th[data-key]``, drag-to-resize handles saved with the
signed-in user's column setup on the server). These assert that dragging a
column's handle actually widens that column and that the width survives a full
reload — the same properties exercised for the invoice line table in
``test_doc_line_resize.py``.
"""
from __future__ import annotations

import uuid

import pytest

from .conftest import saved_column_layout

pytestmark = pytest.mark.browser


@pytest.fixture(scope="module")
def _seed_inventory(api):
    for _ in range(2):
        r = api.post("/items", json={
            "sku": f"RZ-{uuid.uuid4().hex[:8]}", "name": "Resize Item",
            "quantity": 5, "sell_by": "piece",
        })
        assert r.status_code in {200, 201}, r.text


@pytest.fixture(scope="module")
def _seed_contacts(api):
    for _ in range(2):
        r = api.post("/crm/contacts", json={
            "name": f"Resize Contact {uuid.uuid4().hex[:6]}", "type": "customer",
        })
        assert r.status_code in {200, 201}, r.text


def _col_width(page, sel):
    return page.locator(sel).first.evaluate("el => el.getBoundingClientRect().width")


def _visible_data_keys(page):
    """data-key of every currently-visible resizable header column, in order."""
    return page.evaluate(
        "() => Array.from(document.querySelectorAll('#data-table thead th[data-key]'))"
        ".filter(th => th.offsetParent !== null).map(th => th.dataset.key)"
    )


def _drag_right(page, handle, dx):
    """Press a resize handle and drag it `dx` to the right.

    Hovers the handle instead of moving the mouse to a coordinate measured
    earlier. A resize handle is 5px wide, and the topbar polls on an interval
    (relay-dot-wrap, topbar-company-switcher); when one of those swaps lands it
    reflows the page and shifts the table a few pixels, which is enough to move a
    5px target out from under a coordinate read a moment ago. The press then goes
    to whatever took that spot, no drag starts, and the column never widens.

    hover() waits for the handle to hold still and to be the element that
    actually receives events there before pointing at it, so the press cannot be
    aimed at a stale position. The box is read afterwards, only for the distance.
    """
    handle.scroll_into_view_if_needed()
    handle.hover()
    box = handle.bounding_box()
    assert box is not None, "resize handle has no bounding box"
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] / 2 + dx, box["y"] + box["height"] / 2, steps=12)
    page.mouse.up()


def _drag_handle(page, th_sel, dx):
    _drag_right(page, page.locator(f"{th_sel} .col-resize-handle").first, dx)


def _run_resize_check(page, ui_server, api, path, table):
    # the page fixture forgets saved widths, so this measures from the schema defaults
    # A window the table already overflows: one that fits is stretched to fill it, and every
    # column gives that slack back as soon as the dragged one makes the table overflow.
    page.set_viewport_size({"width": 1000, "height": 800})
    page.goto(f"{ui_server}{path}", wait_until="domcontentloaded")
    page.wait_for_selector("#data-table thead th[data-key] .col-resize-handle", timeout=5000)

    keys = _visible_data_keys(page)
    assert len(keys) >= 2, f"{path}: need >=2 visible resizable columns, got {keys}"
    col = f'#data-table thead th[data-key="{keys[0]}"]'
    neighbor = f'#data-table thead th[data-key="{keys[1]}"]'

    col_before = _col_width(page, col)
    neighbor_before = _col_width(page, neighbor)

    # Drag the first column's handle well to the right. Retried once, and only
    # when the width did not move at all: that is the signature of a press that
    # missed the handle outright (a poll shifted the row mid-gesture), where a
    # second attempt starts from the same state. A drag that did move the column
    # is reported as-is rather than dragged again.
    for _ in range(2):
        _drag_handle(page, col, 250)
        col_after = _col_width(page, col)
        if col_after != col_before:
            break
    neighbor_after = _col_width(page, neighbor)

    assert col_after > col_before + 120, (
        f"{path}: column '{keys[0]}' did not widen on drag: {col_before:.0f} -> {col_after:.0f}"
    )
    assert abs(neighbor_after - neighbor_before) < 3, (
        f"{path}: neighbour '{keys[1]}' changed — resize is not one-sided: "
        f"{neighbor_before:.0f} -> {neighbor_after:.0f}"
    )

    # the width must survive a full reload, once its save has landed
    saved_column_layout(api, table, lambda l: keys[0] in (l.get("widths") or {}))
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector(col, timeout=5000)
    page.wait_for_timeout(250)  # let the requestAnimationFrame width-restore run
    col_reload = _col_width(page, col)
    assert abs(col_reload - col_after) < 6, (
        f"{path}: width did not persist across reload: set {col_after:.0f}, "
        f"after reload {col_reload:.0f}"
    )


def test_inventory_columns_resize_and_persist(page, ui_server, api, _seed_inventory):
    _run_resize_check(page, ui_server, api, "/inventory", "inventory")


def test_contacts_columns_resize_and_persist(page, ui_server, api, _seed_contacts):
    _run_resize_check(page, ui_server, api, "/contacts/customers", "customers")


def test_files_table_columns_resize(page, ui_server, api):
    """The contact files table (`#files-table-<sid>`) has its own drag-to-resize
    (a third, simpler implementation — keys by index, no persistence). Assert a
    column actually widens on drag; there is no reload-persistence to check."""
    r = api.post("/crm/contacts", json={
        "name": f"Files Resize {uuid.uuid4().hex[:6]}", "type": "customer",
    })
    cid = r.json().get("entity_id") or r.json().get("id")
    page.goto(f"{ui_server}/contacts/{cid}", wait_until="domcontentloaded")
    # the files section sits at the bottom of the contact page
    page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
    handle_sel = 'table[id^="files-table-"] thead th .col-resize-handle'
    page.wait_for_selector(handle_sel, timeout=8000)

    th = page.locator('table[id^="files-table-"] thead th:has(.col-resize-handle)').first
    th.scroll_into_view_if_needed()
    w_before = th.evaluate("el => el.getBoundingClientRect().width")

    _drag_right(page, th.locator(".col-resize-handle").first, 200)

    w_after = th.evaluate("el => el.getBoundingClientRect().width")
    assert w_after > w_before + 100, (
        f"files-table column did not widen on drag: {w_before:.0f} -> {w_after:.0f}"
    )