# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The scan bar on every document with lines: a scan puts its line on the page at once, the
input keeps its size whatever the bar says, the result shows on its own line under the input,
and the price list sits on the bar's row, right aligned, only where a price list prices the lines."""
from __future__ import annotations

import uuid

import pytest

from ui.i18n import t

pytestmark = pytest.mark.browser

# (kind, type): the documents whose scanned line once stayed blank until a reload, the
# production order whose scan failed, and an invoice for reference.
TYPES = [("lists", "quotation"), ("docs", "purchase_order"), ("docs", "debit_note"),
         ("docs", "production_order"), ("docs", "invoice")]


def _open(page, ui_server, api, kind: str, doc_type: str) -> str:
    if kind == "lists":
        rec = api.post("/lists", json={"list_type": doc_type}).json()["id"]
    else:
        rec = api.post("/docs", json={"doc_type": doc_type, "status": "draft"}).json()["id"]
    page.set_viewport_size({"width": 1470, "height": 900})
    page.goto(f"{ui_server}/{kind}/{rec}", wait_until="domcontentloaded")
    page.wait_for_selector("#scan-bar-input", timeout=8000)
    return rec


def _box(page, selector: str) -> dict:
    return page.evaluate("(s) => { const r = document.querySelector(s).getBoundingClientRect();"
                         " return {x: r.x, y: r.y, w: r.width, h: r.height, bottom: r.bottom, right: r.right}; }",
                         selector)


def _scan(page, code: str) -> None:
    page.locator("#scan-bar-input").fill(code)
    page.locator("#scan-bar-add").click()
    page.wait_for_function(
        "() => !document.getElementById('scan-bar-input').disabled"
        " && document.querySelector('#scan-bar-status svg[data-status-icon]') !== null", timeout=8000)


@pytest.mark.parametrize("kind,doc_type", TYPES)
def test_a_scan_shows_its_line_at_once_and_the_input_keeps_its_size(page, ui_server, api, kind, doc_type):
    tag = uuid.uuid4().hex[:6].upper()
    sku = f"SB-{tag}"
    r = api.post("/items", json={"status": "available", "sku": sku, "name": f"Scan bar {tag}",
                                 "sell_by": "piece", "quantity": 0 if doc_type == "production_order" else 5})
    assert r.status_code in {200, 201}, r.text
    _open(page, ui_server, api, kind, doc_type)
    page.evaluate("window.__noReload = 1")
    before, bar_before = _box(page, "#scan-bar-input"), _box(page, ".scan-bar")

    _scan(page, sku)

    status = page.locator("#scan-bar-status").inner_text()
    assert "[object Object]" not in status
    assert page.locator("#scan-bar-status .scan-bar-status--err, #scan-bar-status.scan-bar-status--err").count() == 0, status
    # The line is on the page, filled, without a reload.
    page.wait_for_selector(f'#line-body [data-name="sku"][value="{sku}"]', timeout=8000)
    row = page.locator(f'#line-body tr:has([data-name="sku"][value="{sku}"])')
    assert row.locator('[data-name="description"]').input_value() == f"Scan bar {tag}"
    assert float(row.locator('[data-name="quantity"]').input_value()) == 1.0
    assert page.evaluate("window.__noReload") == 1, "the page reloaded"
    # The input never moves or shrinks for the message, which sits on its own line under it.
    # (Its top is read against the bar's: the page may scroll the new line into view.)
    after, bar_after = _box(page, "#scan-bar-input"), _box(page, ".scan-bar")
    assert (after["x"], after["y"] - bar_after["y"], after["w"], after["h"]) == \
        (before["x"], before["y"] - bar_before["y"], before["w"], before["h"])
    assert _box(page, "#scan-bar-status")["y"] >= after["bottom"]


def test_a_refused_scan_keeps_the_input_size_and_says_why(page, ui_server, api):
    _open(page, ui_server, api, "docs", "invoice")
    before = _box(page, "#scan-bar-input")
    _scan(page, f"NOPE-{uuid.uuid4().hex[:6]}")
    assert "no matching barcode or SKU" in page.locator("#scan-bar-status").inner_text()
    assert _box(page, "#scan-bar-input")["w"] == before["w"]


def test_the_price_list_sits_on_the_scan_bar_row_right_aligned(page, ui_server, api):
    _open(page, ui_server, api, "lists", "quotation")
    bar = _box(page, ".scan-bar")
    pl = _box(page, ".scan-bar .price-list-bar")
    add = _box(page, "#scan-bar-add")
    # One row: the selector is level with the Add button, after it, at the bar's right edge.
    assert abs((pl["y"] + pl["h"] / 2) - (add["y"] + add["h"] / 2)) <= 2
    assert pl["x"] > add["right"] and bar["right"] - pl["right"] <= 16
    # Its label stays on one line.
    label = _box(page, ".scan-bar .price-list-bar .meta-label")
    assert label["h"] <= 20
    assert page.locator(".line-toolbar").count() == 0


@pytest.mark.parametrize("kind,doc_type", [("docs", "purchase_order"), ("docs", "bill"), ("docs", "debit_note"),
                                           ("docs", "consignment_in"), ("docs", "production_order"),
                                           ("lists", "transfer"), ("lists", "writeoff")])
def test_no_price_list_on_purchasing_stock_or_production_documents(page, ui_server, api, kind, doc_type):
    _open(page, ui_server, api, kind, doc_type)
    assert page.locator("#doc-price-list").count() == 0
    assert page.locator(".price-list-bar").count() == 0


@pytest.mark.parametrize("kind,doc_type", [("lists", "quotation"), ("docs", "invoice")])
def test_a_scan_redraws_the_summary_total_and_leaves_the_lines_in_place(page, ui_server, api, kind, doc_type):
    """The total in the summary strip at the top is the totals panel's figure, redrawn with it
    after a scan; the scan's result has its line held in the bar, so the lines under the bar stay
    put and nothing covers their header."""
    tag = uuid.uuid4().hex[:6].upper()
    sku = f"SB-{tag}"
    r = api.post("/items", json={"status": "available", "sku": sku, "name": f"Scan bar {tag}",
                                 "sell_by": "piece", "quantity": 5, "retail_price": 7})
    assert r.status_code in {200, 201}, r.text
    _open(page, ui_server, api, kind, doc_type)
    strip_total = '.doc-summary-strip [data-mirror="doc-total"]'
    panel_before = page.locator("#doc-total").inner_text()
    lines_before = _box(page, "table.doc-lines")["y"] - _box(page, ".scan-bar")["y"]

    _scan(page, sku)

    page.wait_for_selector(f'#line-body [data-name="sku"][value="{sku}"]', timeout=8000)
    assert page.locator("#scan-bar-status").inner_text().strip()
    assert _box(page, "table.doc-lines")["y"] - _box(page, ".scan-bar")["y"] == lines_before
    # The result never lies over the line table's header (select-all, resize handles, the selection bar).
    status, header = _box(page, "#scan-bar-status"), _box(page, "table.doc-lines thead")
    assert status["bottom"] <= header["y"] or status["y"] >= header["bottom"], (status, header)
    page.wait_for_function("() => !document.querySelector('.total-panel--pending')", timeout=8000)
    panel = page.locator("#doc-total").inner_text()
    assert panel != panel_before
    assert page.locator(strip_total).inner_text() == panel


def _item(api, quantity: int = 5) -> str:
    sku = f"SB-{uuid.uuid4().hex[:6].upper()}"
    r = api.post("/items", json={"status": "available", "sku": sku, "name": f"Scan bar {sku}",
                                 "sell_by": "piece", "quantity": quantity})
    assert r.status_code in {200, 201}, r.text
    return sku


@pytest.mark.parametrize("doc_type", ["invoice", "production_order"])
def test_a_scan_result_stays_until_the_next_scan_or_edit(page, ui_server, api, doc_type):
    """SAL-029: one known and one unknown code. The refusal is still there after the new line
    arrives and for as long as the reader leaves the bar alone; typing in the box clears it."""
    sku, unknown = _item(api, 0 if doc_type == "production_order" else 5), f"NOPE-{uuid.uuid4().hex[:6]}"
    _open(page, ui_server, api, "docs", doc_type)
    _scan(page, f"{sku}, {unknown}")
    page.wait_for_selector(f'#line-body [data-name="sku"][value="{sku}"]', timeout=8000)
    status = page.locator("#scan-bar-status")
    page.wait_for_timeout(3600)
    assert "no matching barcode or SKU" in status.inner_text()
    assert "scan-bar-status--err" in status.get_attribute("class")
    assert page.locator("#scan-bar-input").input_value() == unknown

    # A good scan's result stays too.
    _scan(page, _item(api, 0 if doc_type == "production_order" else 5))
    page.wait_for_timeout(3600)
    assert "scan-bar-status--ok" in status.get_attribute("class") and status.inner_text().strip()

    page.locator("#scan-bar-input").press_sequentially("X")
    assert status.inner_text().strip() == ""


def test_the_bar_is_busy_until_the_scanned_line_is_on_the_page(page, ui_server, api):
    """SAL-029: with a slow line refresh the bar keeps saying it is scanning, with its box locked;
    "Added" shows only once the line is there."""
    sku = _item(api)
    _open(page, ui_server, api, "docs", "invoice")
    page.evaluate("""() => { const fetchBody = window._celerpFetchLineBody;
      window._celerpFetchLineBody = async (...a) => { window.__refreshing = true;
        await new Promise(r => setTimeout(r, 1500)); const got = await fetchBody(...a);
        window.__refreshing = false; return got; }; }""")
    page.locator("#scan-bar-input").fill(sku)
    page.locator("#scan-bar-add").click()
    page.wait_for_function("() => window.__refreshing === true", timeout=8000)
    busy = page.evaluate("""() => ({text: document.getElementById('scan-bar-status').innerText.trim(),
      icon: !!document.querySelector('#scan-bar-status svg[data-status-icon]'),
      busy: document.getElementById('scan-bar-status').getAttribute('aria-busy'),
      locked: document.getElementById('scan-bar-input').disabled,
      line: !!document.querySelector('#line-body [data-name="sku"][value="%s"]')})""" % sku)
    assert busy["text"] == t("documents.scanning") and not busy["icon"] and busy["busy"] == "true", busy
    assert busy["locked"] and not busy["line"], busy
    page.wait_for_function("() => document.querySelector('#scan-bar-status svg[data-status-icon=check]') !== null",
                           timeout=8000)
    assert page.locator(f'#line-body [data-name="sku"][value="{sku}"]').count() == 1
    assert page.locator("#scan-bar-status").get_attribute("aria-busy") in (None, "false")


def test_a_scan_whose_lines_could_not_be_shown_does_not_say_added(page, ui_server, api):
    """SAL-029 (review): the scan is saved but the line refresh fails. The bar says so, with the
    way out, instead of "Added" over rows that do not hold the line."""
    sku = _item(api)
    _open(page, ui_server, api, "docs", "invoice")
    page.evaluate("window._celerpFetchLineBody = async () => null")
    _scan(page, sku)
    status = page.locator("#scan-bar-status")
    assert "scan-bar-status--err" in status.get_attribute("class")
    assert t("documents.scan_reload_needed") in status.inner_text()
    assert page.locator("#scan-bar-status svg[data-status-icon=check]").count() == 0
    assert page.locator("#scan-bar-input").input_value() == ""


def test_ticking_a_line_leaves_a_refusal_in_place(page, ui_server, api):
    sku = _item(api)
    _open(page, ui_server, api, "docs", "invoice")
    _scan(page, f"{sku}, NOPE-{uuid.uuid4().hex[:6]}")
    page.wait_for_selector(f'#line-body [data-name="sku"][value="{sku}"]', timeout=8000)
    page.locator("#line-body input[type=checkbox]").first.check()
    assert "no matching barcode or SKU" in page.locator("#scan-bar-status").inner_text()


@pytest.mark.parametrize("width", [390, 1280])
def test_try_again_after_a_scan_that_could_not_be_shown_is_on_screen(page, ui_server, api, width):
    """SAL-029 (review): the way out is not cut off by the one-line status, on a phone too, and
    with a refused code in front of it."""
    sku = _item(api)
    _open(page, ui_server, api, "docs", "invoice")
    page.set_viewport_size({"width": width, "height": 900})  # after _open, which sets its own
    assert page.evaluate("innerWidth") == width
    page.evaluate("window._celerpFetchLineBody = async () => null")
    _scan(page, f"{sku}, NOPE-{uuid.uuid4().hex[:6]}, NOPE-{uuid.uuid4().hex[:6]}")
    link = page.locator("#scan-bar-status .try-again")
    assert link.count() == 1
    inside = link.evaluate("""(el) => { const r = el.getBoundingClientRect(),
        s = el.closest('#scan-bar-status').getBoundingClientRect();
        return r.width > 0 && r.left >= s.left - 1 && r.right <= s.right + 1 && r.top >= s.top - 1
            && r.bottom <= s.bottom + 1 && r.right <= innerWidth; }""")
    assert inside, "Try again is cut off"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_a_scan_where_every_code_was_refused_does_not_say_it_was_saved(page, ui_server, api):
    """SAL-029 (review): nothing was added, so the bar does not say a scan was saved. The run is
    still recorded on the record, so the page is behind it: Try again is offered, or the next
    line edit would be refused as someone else's change."""
    _open(page, ui_server, api, "docs", "invoice")
    page.evaluate("window._celerpFetchLineBody = async () => null")
    _scan(page, f"NOPE-{uuid.uuid4().hex[:6]}")
    text = page.locator("#scan-bar-status").inner_text()
    assert "no matching barcode or SKU" in text
    assert t("documents.scan_reload_needed") not in text
    assert t("documents.scan_list_stale") in text
    assert page.locator("#scan-bar-status .try-again").count() == 1
