# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""New Location asks for a name first. A name already used says so under the name, adds
nothing, and leaves what was typed to be changed; Cancel closes the form."""
from __future__ import annotations

import pytest

from ui.i18n import t

from .test_company_backup_browser import _WAIT_MS
from .test_demo_items_link import _seed_demo_items

pytestmark = pytest.mark.browser

_NAME = "#name-first-slot input[name=name]"
_ADD = 'button[hx-get="/settings/locations/new"]'


def _names(api) -> list[str]:
    return [loc["name"] for loc in api.get("/companies/me/locations").json()["items"]]


def test_adding_a_location_twice_says_the_name_is_taken(page, fresh_company):
    _seed_demo_items(fresh_company)
    page.goto("/settings/inventory?tab=locations")
    before = _names(fresh_company)
    page.click(_ADD)
    page.locator(f"{_NAME}:focus").wait_for(timeout=_WAIT_MS)
    page.click("#name-first-slot button[type=button]")
    page.locator(_NAME).wait_for(state="detached", timeout=_WAIT_MS)
    assert _names(fresh_company) == before

    page.click(_ADD)
    page.fill(_NAME, "Annex")
    page.press(_NAME, "Enter")
    # The save answers with HX-Redirect to this tab, which reloads it with the new row.
    page.locator("td", has_text="Annex").first.wait_for(timeout=_WAIT_MS)
    page.wait_for_load_state()
    assert sorted(_names(fresh_company)) == sorted([*before, "Annex"])

    page.click(_ADD)
    page.fill(_NAME, "Annex")
    page.press(_NAME, "Enter")
    message = page.locator("#name-first-result .cell-error")
    message.wait_for(state="visible", timeout=_WAIT_MS)
    assert message.inner_text().strip() == t("company.err_location_name_taken", name="Annex")
    assert page.input_value(_NAME) == "Annex"
    assert sorted(_names(fresh_company)) == sorted([*before, "Annex"])
