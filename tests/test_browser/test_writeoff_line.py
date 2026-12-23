# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A draft write-off line asks for one quantity, the one written off, stored filled in from the
selection; a cleared quantity skips its line, and a line with a quantity but no account is marked
on the line before the write-off asks its question."""
from __future__ import annotations

import time
import uuid

import pytest

from .conftest import open_more, answer_confirms

pytestmark = pytest.mark.browser


def _item(api, quantity: float = 5) -> str:
    r = api.post("/items", json={"status": "available", "sku": f"WO-{uuid.uuid4().hex[:8]}", "name": "Spoiled",
                                 "sell_by": "piece", "quantity": quantity})
    assert r.status_code in (200, 201), r.text
    return r.json().get("id") or r.json().get("entity_id")


def _writeoff(api, item_ids: list[str]):
    """A write-off started as the inventory Write off action starts it (ui.api_client.create_writeoff)."""
    r = api.post("/lists/writeoff", json={"entity_ids": item_ids, "quantities_from_selection": True})
    assert r.status_code in (200, 201), r.text
    return r


def _on_hand(api, item_id) -> float:
    return float(api.get(f"/items/{item_id}").json().get("quantity") or 0)


def _status(page, api, list_id, want: str, timeout: float = 10.0) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = api.get(f"/lists/{list_id}").json().get("status")
        if status == want:
            return status
        page.wait_for_timeout(100)
    return status


def _write_off(page) -> None:
    open_more(page)
    page.get_by_role("button", name="Write off stock", exact=True).click()


def _visible_headers(page) -> list[str]:
    return page.evaluate("""() => [...document.querySelectorAll('table.doc-lines thead th')]
        .filter(th => th.offsetWidth > 0).map(th => th.textContent.trim().toLowerCase())""")


def test_a_write_off_line_shows_one_quantity_filled_in_from_the_selection(page, ui_server, api):
    item_id = _item(api, 5)
    list_id = _writeoff(api, [item_id]).json()["id"]
    asked: list = []
    answer_confirms(page, lambda q: asked.append(q) or True)
    page.goto(f"{ui_server}/lists/{list_id}", wait_until="load")
    headers = _visible_headers(page)
    assert "write off qty" in headers
    assert "qty" not in headers and "in stock" not in headers, headers
    assert page.locator("#line-body td.col-qtyout").first.inner_text().strip() == "5"
    _write_off(page)
    assert _status(page, api, list_id, "closed") == "closed"
    assert asked
    assert [li.get("disposed_qty") for li in api.get(f"/lists/{list_id}").json()["line_items"]] == [5]


def test_a_line_without_an_account_is_marked_before_the_question(page, ui_server, api):
    item_id = _item(api, 5)
    r = api.post("/lists", json={"list_type": "writeoff", "status": "draft", "line_items": [
        {"item_id": item_id, "sku": "WO-1", "name": "Spoiled", "description": "Spoiled", "quantity": 2,
         "qty_out": 2}]})
    assert r.status_code in (200, 201), r.text
    list_id = r.json().get("id") or r.json().get("entity_id")
    asked: list = []
    answer_confirms(page, lambda q: asked.append(q) or True)
    page.goto(f"{ui_server}/lists/{list_id}", wait_until="load")
    _write_off(page)
    account = page.locator("#line-body td.col-account").first
    page.wait_for_function("el => el.getAttribute('aria-invalid') === 'true'", arg=account.element_handle(),
                           timeout=5000)
    assert page.locator("#line-body td.col-qtyout").first.get_attribute("aria-invalid") != "true"
    page.wait_for_timeout(500)
    assert not asked
    assert api.get(f"/lists/{list_id}").json()["status"] == "draft"
    assert _on_hand(api, item_id) == 5


def test_a_cleared_quantity_skips_its_line(page, ui_server, api):
    kept, cleared = _item(api, 5), _item(api, 3)
    list_id = _writeoff(api, [kept, cleared]).json()["id"]
    answer_confirms(page)
    page.goto(f"{ui_server}/lists/{list_id}", wait_until="load")
    page.locator("[hx-get$='/qty_out/edit']").nth(1).dblclick()
    editor = page.locator("input[hx-patch$='/qty_out']").first
    editor.wait_for(timeout=5000)
    with page.expect_response(lambda r: "/writeoff-line/" in r.url and r.request.method == "PATCH"):
        editor.fill("")
        page.keyboard.press("Enter")
    stored = {li["item_id"]: li.get("qty_out") for li in api.get(f"/lists/{list_id}").json()["line_items"]}
    assert stored == {kept: 5, cleared: None}
    _write_off(page)
    assert _status(page, api, list_id, "closed") == "closed"
    assert api.get(f"/items/{cleared}").json()["status"] == "available"
    assert _on_hand(api, cleared) == 3

