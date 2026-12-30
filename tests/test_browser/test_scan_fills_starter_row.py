# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Scanning into a new document fills its empty starter row instead of leaving it blank
above the scanned line. Later scans append below, and the duplicate refusal still holds."""
from __future__ import annotations

import time
import uuid

import pytest

pytestmark = pytest.mark.browser


def _seed(api, tag: str, *, allow_splitting=True) -> str:
    sku = f"STR-{tag}"
    r = api.post("/items", json={"status": "available", "sku": sku, "name": f"Starter {tag}",
                                 "sell_by": "piece", "quantity": 5, "allow_splitting": allow_splitting})
    assert r.status_code in {200, 201}, r.text
    return sku


def _new_invoice(page, ui_server, api) -> str:
    doc_id = api.post("/docs", json={"doc_type": "invoice", "status": "draft"}).json()["id"]
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    page.wait_for_selector("#scan-bar-input", timeout=8000)
    return doc_id


def _scan(page, code: str) -> None:
    page.evaluate("() => { document.querySelector('.scan-bar-status').textContent = ''; }")
    inp = page.locator("#scan-bar-input")
    inp.click()
    inp.fill(code)
    inp.press("Enter")
    page.locator("#scan-bar-add").click()
    page.wait_for_function(
        "() => !document.getElementById('scan-bar-input').disabled"
        " && document.querySelector('.scan-bar-status svg[data-status-icon]') !== null",
        timeout=8000)


def _row_skus(page) -> list[str]:
    return page.evaluate(
        """() => Array.from(document.querySelectorAll('#line-body tr'))"""
        """.map(r => r.querySelector('[data-name="sku"]')?.value || '')""")


def _stored_skus(api, doc_id: str, expected: int) -> list[str]:
    deadline = time.monotonic() + 8
    while True:
        lines = api.get(f"/docs/{doc_id}").json().get("line_items") or []
        if len(lines) >= expected or time.monotonic() > deadline:
            return [ln.get("sku") for ln in lines]
        time.sleep(0.25)


def test_first_scan_fills_the_starter_row_and_the_next_appends(page, ui_server, api):
    tag = uuid.uuid4().hex[:6].upper()
    first, second = _seed(api, f"A{tag}"), _seed(api, f"B{tag}")
    doc_id = _new_invoice(page, ui_server, api)
    assert _row_skus(page) == [""], "a new invoice opens with one empty row"

    _scan(page, first)
    assert _row_skus(page) == [first]
    assert _stored_skus(api, doc_id, 1) == [first]

    _scan(page, second)
    assert _row_skus(page) == [first, second]
    assert _stored_skus(api, doc_id, 2) == [first, second]


def test_a_duplicate_scan_into_the_filled_starter_row_is_still_refused(page, ui_server, api):
    tag = uuid.uuid4().hex[:6].upper()
    sku = _seed(api, f"N{tag}", allow_splitting=False)
    _new_invoice(page, ui_server, api)

    _scan(page, sku)
    assert _row_skus(page) == [sku]
    _scan(page, sku)
    assert page.locator('.scan-bar-status svg[data-status-icon="x"]').count() == 1
    assert _row_skus(page) == [sku]


def test_scan_status_icons_keep_the_response_message(page, ui_server, api):
    sku = _seed(api, uuid.uuid4().hex[:6], allow_splitting=False)
    _new_invoice(page, ui_server, api)
    for result_key, kind in (("added", "check"), ("failed", "x")):
        with page.expect_response(lambda response: response.url.endswith("/scan")) as observed:
            _scan(page, sku)
        result = observed.value.json()[result_key]
        expected = result[0] if kind == "check" else result[0]["label"]
        status = page.locator(".scan-bar-status")
        assert status.locator(f'svg[data-status-icon="{kind}"]').count() == 1
        assert status.inner_text().strip() == expected


def test_long_scan_refusal_fits_phone(page, ui_server, api):
    page.set_viewport_size({"width": 390, "height": 844})
    _new_invoice(page, ui_server, api)
    code = "INDEPENDENT-REVIEW-UNKNOWN"
    _scan(page, code)
    status = page.locator(".scan-bar-status")
    assert code in status.inner_text()
    assert status.locator('svg[data-status-icon="x"]').is_visible()
    assert page.evaluate("document.documentElement.scrollWidth") <= 390


@pytest.mark.parametrize("doc_type, price", [("invoice", "3.50"), ("purchase_order", "0.90")])
def test_a_scanned_line_shows_its_price_and_the_total_without_a_reload(page, ui_server, api, doc_type, price):
    sku = f"TOT-{uuid.uuid4().hex[:6].upper()}"
    r = api.post("/items", json={"status": "available", "sku": sku, "name": "Total", "sell_by": "piece",
                                 "quantity": 5, "cost_price": 0.9, "retail_price": 3.5})
    assert r.status_code in {200, 201}, r.text
    doc_id = api.post("/docs", json={"doc_type": doc_type, "status": "draft"}).json()["id"]
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")

    _scan(page, sku)

    assert _row_skus(page) == [sku]
    assert float(page.locator('#line-body [data-name="unit_price"]').input_value()) == float(price)
    assert price in page.locator("#doc-total").inner_text()


def test_purchase_order_columns_show_their_content(page, ui_server, api):
    """On a 1470px wide screen the SKU, Category and Type of a draft purchase order line, and
    their headers, are not cut off."""
    sku = f"STR-{uuid.uuid4().hex[:8].upper()}"
    r = api.post("/items", json={"status": "available", "sku": sku, "name": "Goods", "sell_by": "piece",
                                 "quantity": 5, "category": "Gemstones"})
    assert r.status_code in {200, 201}, r.text
    doc_id = api.post("/docs", json={"doc_type": "purchase_order", "line_items": [
        {"sku": sku, "item_id": r.json()["id"], "name": "Goods", "category": "Gemstones", "quantity": 2, "unit_price": 5.0}]}).json()["id"]
    page.set_viewport_size({"width": 1470, "height": 900})
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    page.wait_for_selector("#line-body tr")
    assert page.locator("#line-body .col-cat select").first.input_value() == "Gemstones"
    cut = page.evaluate(
        """() => {
          const table = document.querySelector('table.doc-lines');
          const cut = [...table.tHead.rows[0].cells].filter(h => h.scrollWidth > h.clientWidth).map(h => h.innerText);
          const row = document.querySelector('#line-body tr');
          for (const el of row.querySelectorAll('.col-sku input:not([type=hidden]), .col-cat select, .col-type select')) {
            // A select does not report an overflow: measure its chosen text, beside its arrow.
            const style = getComputedStyle(el), pen = document.createElement('canvas').getContext('2d');
            pen.font = style.font;
            const text = el.tagName === 'SELECT' ? el.selectedOptions[0].text : el.value;
            const arrow = el.tagName === 'SELECT' ? 14 : 0;
            const room = el.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight) - arrow;
            if (pen.measureText(text).width > room) cut.push(text + ' ' + room);
          }
          return cut;
        }""")
    assert cut == []
