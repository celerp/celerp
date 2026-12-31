# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A phone typed into a contact's phone cell is saved as typed, or refused with a reason,
whether or not the phone picker script loaded. It is never saved empty."""
from __future__ import annotations

import pytest
from playwright.sync_api import Page

pytestmark = pytest.mark.browser

_CELL = 'td[hx-get$="/field/phone/edit"]'


def _edit_phone(page: Page, contact_id: str, typed: str) -> None:
    page.goto(f"/contacts/{contact_id}")
    page.locator(_CELL).click()
    box = page.locator("#contact-phone-visible")
    box.wait_for(state="visible")
    box.fill("")
    box.press_sequentially(typed)
    with page.expect_response(lambda r: r.request.method == "PATCH" and "/field/phone" in r.url):
        page.locator("td.cell--editing button.btn--primary").click()


def test_a_phone_typed_without_the_picker_is_saved(page: Page, fresh_company):
    page.route("**/vendor/intl-tel-input/**", lambda route: route.abort())
    cid = fresh_company.post("/crm/contacts", json={"name": "No Picker"}).json()["id"]
    _edit_phone(page, cid, "081 234 5678")
    assert fresh_company.get(f"/crm/contacts/{cid}").json()["phone"] == "081 234 5678"


def test_a_partial_phone_is_refused_and_the_saved_one_kept(page: Page, fresh_company):
    cid = fresh_company.post("/crm/contacts", json={"name": "Partial", "phone": "+66812345678"}).json()["id"]
    _edit_phone(page, cid, "12")
    assert fresh_company.get(f"/crm/contacts/{cid}").json()["phone"] == "+66812345678"
    page.wait_for_selector(".toast-container .toast", timeout=10000)
    assert "at least 4 digits" in page.locator(".toast-container .toast").first.inner_text()
    assert "+66812345678" in page.locator(_CELL).inner_text()


def test_a_phone_typed_when_the_picker_fails_to_start_is_saved(page: Page, fresh_company):
    page.route("**/vendor/intl-tel-input/*.js*", lambda route: route.fulfill(
        content_type="application/javascript",
        body="window.intlTelInput = function () { throw new Error('init'); };"))
    cid = fresh_company.post("/crm/contacts", json={"name": "Broken Picker", "phone": "+66811111111"}).json()["id"]
    _edit_phone(page, cid, "081 234 5678")
    assert fresh_company.get(f"/crm/contacts/{cid}").json()["phone"] == "081 234 5678"
