# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Receiving and returning the selected lines of a bill from its page.

The receipt reloads the bill and the summary of what it did with each line is shown on the
reloaded page. Returning one received line sends only that line's goods back.
"""
from __future__ import annotations

import uuid

import pytest

from .conftest import answer_confirms

pytestmark = pytest.mark.browser


def _bill(api, tag: str) -> str:
    r = api.post("/docs", json={"doc_type": "bill", "line_items": [
        {"sku": f"RRL-{tag}", "name": "Goods", "quantity": 2, "unit_price": 5.0},
        {"name": "Courier fee", "quantity": 1, "unit_price": 25.0, "receive_as": "expense"},
    ]})
    assert r.status_code in {200, 201}, r.text
    doc_id = r.json()["id"]
    assert api.post(f"/docs/{doc_id}/finalize").status_code == 200
    return doc_id


def _select_all_and_act(page, action: str, form_id: str) -> None:
    page.wait_for_selector("#li-select-all", timeout=8000)
    page.check("#li-select-all")
    page.select_option("#li-bulk-select", action)
    page.wait_for_selector(f"#{form_id}:visible", timeout=5000)


def test_receipt_summary_shows_after_the_reload_and_one_line_goes_back(page, ui_server, api):
    tag = uuid.uuid4().hex[:6].upper()
    bill = _bill(api, tag)
    answer_confirms(page)
    page.goto(f"{ui_server}/docs/{bill}", wait_until="domcontentloaded")

    _select_all_and_act(page, "li-fulfill", "li-bulk-fulfill-btn")
    # Only the selected lines' rows are offered, each with its quantity.
    assert page.locator("#li-bulk-fulfill-btn fieldset.receive-row:visible").count() == 2
    page.click("#li-bulk-fulfill-btn button[type=submit]")

    page.wait_for_selector(".toast-container .toast", timeout=10000)
    toast = page.locator(".toast-container .toast").first.inner_text()
    assert "1 line added stock. 1 expense line added no stock." in toast, toast
    doc = api.get(f"/docs/{bill}").json()
    assert doc["status"] == "received", doc["status"]

    _select_all_and_act(page, "li-revert", "li-bulk-revert-btn")
    rows = page.locator("#li-bulk-revert-btn fieldset.receive-row:visible")
    assert rows.count() == 2
    # The expense line has no goods to send back; the stock line offers both units.
    assert rows.nth(0).locator("input.li-qty-input").input_value() == "2"
    assert rows.nth(1).locator("input.li-qty-input").count() == 0
    rows.nth(0).locator("input.li-qty-input").fill("1")
    with page.expect_response(lambda r: r.url.endswith(f"/docs/{bill}/return-goods"), timeout=10000) as resp:
        page.click("#li-bulk-revert-btn button[type=submit]")
    assert resp.value.status == 204, resp.value.headers.get("hx-trigger")

    doc = api.get(f"/docs/{bill}").json()
    assert doc["status"] == "partial_returned", doc["status"]
    assert doc["line_items"][0]["returnable_quantity"] == 1


def test_a_receive_field_refuses_less_than_its_unit_allows(page, ui_server, api):
    """A line counted in pieces cannot receive 0 or half a piece: the field starts at 1 and
    steps by 1, so the browser stops either entry before anything is sent."""
    tag = uuid.uuid4().hex[:6].upper()
    r = api.post("/docs", json={"doc_type": "bill", "line_items": [
        {"sku": f"RRP-{tag}", "name": "Goods", "quantity": 3, "unit": "piece", "unit_price": 5.0}]})
    assert r.status_code in {200, 201}, r.text
    bill = r.json()["id"]
    assert api.post(f"/docs/{bill}/finalize").status_code == 200
    page.goto(f"{ui_server}/docs/{bill}", wait_until="domcontentloaded")
    _select_all_and_act(page, "li-fulfill", "li-bulk-fulfill-btn")
    field = page.locator("#li-bulk-fulfill-btn fieldset.receive-row:visible input.li-qty-input")
    assert (field.get_attribute("min"), field.get_attribute("step")) == ("1", "1")
    for bad in ("0", "0.5"):
        field.fill(bad)
        assert field.evaluate("e => e.checkValidity()") is False, bad
    field.fill("3")
    assert field.evaluate("e => e.checkValidity()") is True


@pytest.mark.parametrize("doc_type", ["bill", "purchase_order"])
def test_goods_are_received_and_returned_from_buttons_on_the_document(page, ui_server, api, doc_type):
    """Receive Goods and Return Goods stand with the document's other buttons. Each picks the
    lines it can act on and opens their quantities; once everything is received only Return
    Goods is left, on a purchase order too."""
    r = api.post("/docs", json={"doc_type": doc_type, "line_items": [
        {"sku": f"RRB-{uuid.uuid4().hex[:6].upper()}", "name": "Goods", "quantity": 10, "unit_price": 5.0}]})
    assert r.status_code in {200, 201}, r.text
    doc_id = r.json()["id"]
    assert api.post(f"/docs/{doc_id}/finalize").status_code == 200
    answer_confirms(page)
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    receive, back = page.locator("button[data-line-action=li-fulfill]"), page.locator("button[data-line-action=li-revert]")
    assert back.count() == 0, "nothing received, nothing to return"

    receive.click()
    assert page.locator("#li-bulk-fulfill-btn fieldset.receive-row:visible input.li-qty-input").input_value() == "10"
    with page.expect_navigation():
        page.click("#li-bulk-fulfill-btn button[type=submit]")
    assert api.get(f"/docs/{doc_id}").json()["status"] == "received"
    assert receive.count() == 0, "everything is received"

    back.click()
    field = page.locator("#li-bulk-revert-btn fieldset.receive-row:visible input.li-qty-input").first
    assert field.input_value() == "10"
    field.fill("3")
    with page.expect_response(lambda r: r.url.endswith(f"/docs/{doc_id}/return-goods"), timeout=10000) as resp:
        page.click("#li-bulk-revert-btn button[type=submit]")
    assert resp.value.status == 204, resp.value.headers.get("hx-trigger")
    assert api.get(f"/docs/{doc_id}").json()["status"] == "partial_returned"
