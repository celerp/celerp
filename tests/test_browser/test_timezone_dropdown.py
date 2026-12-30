# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-044: Company Details' time zone box finds Asia/Bangkok by city and by UTC+7, and saving it
sticks."""
import pytest

pytestmark = pytest.mark.browser

_SHOWN = ("[...document.querySelectorAll('td.cell--editing .combobox-option')]"
          ".filter(o => getComputedStyle(o).display !== 'none').map(o => o.dataset.value)")


def test_bangkok_is_found_by_city_and_by_offset_and_saves(page, ui_server, api):
    page.goto(f"{ui_server}/finance/company-details", wait_until="load")
    row = page.locator("tr:has(> :first-child:text-is('Timezone'))")
    row.wait_for()
    row.locator("td").last.dblclick()
    box = page.locator("td.cell--editing .combobox-input")
    box.wait_for()
    box.fill("bangkok")
    assert page.evaluate(_SHOWN) == ["Asia/Bangkok"]
    box.fill("UTC+7")
    shown = page.evaluate(_SHOWN)
    assert {"Asia/Bangkok", "Asia/Saigon", "Asia/Jakarta"} <= set(shown)
    box.fill("bangkok")
    page.locator("td.cell--editing .combobox-option", has_text="Asia/Bangkok").click()
    with page.expect_response(lambda r: r.request.method in ("PATCH", "POST") and r.status < 400):
        page.locator("td.cell--editing .cell-edit-actions .btn--primary").click()
    assert api.get("/companies/me").json()["settings"]["timezone"] == "Asia/Bangkok"
