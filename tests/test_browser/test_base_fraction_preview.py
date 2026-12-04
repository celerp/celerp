# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The editor's running totals charge a tax code's rate on its share of the amount
(base_fraction), the same figure the server stores."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.browser

_NAME = "Half base 10"


@pytest.fixture()
def half_draft(api):
    from celerp.localization.taxcodes import list_fingerprint

    before = api.get("/companies/me/taxes").json()
    rows = [*before, {"name": _NAME, "tax_type": "both", "category": "standard",
                      "versions": [{"rate": 10.0, "base_fraction": 0.5}]}]
    r = api.patch("/companies/me/taxes", json={"taxes": rows, "fingerprint": list_fingerprint(before)})
    assert r.status_code == 200, r.text
    code = next(c for c in api.get("/companies/me/taxes").json() if c["name"] == _NAME)
    r = api.post("/docs", json={"doc_type": "invoice", "line_items": [
        {"description": "Half taxed", "quantity": 1, "unit_price": 100.0, "taxes": [{"code_id": code["id"]}]}]})
    assert r.status_code == 200, r.text
    yield r.json()["id"]
    now = api.get("/companies/me/taxes").json()
    api.patch("/companies/me/taxes", json={"taxes": [c for c in now if c["name"] != _NAME],
                                           "fingerprint": list_fingerprint(now)})


def test_preview_tax_is_the_rate_on_the_share_of_the_amount(page, ui_server, api, half_draft):
    assert api.get(f"/docs/{half_draft}").json()["tax"] == 5.0
    page.goto(f"{ui_server}/docs/{half_draft}", wait_until="domcontentloaded")
    qty = page.locator("table.doc-lines tbody tr").first.locator('[data-name="quantity"]')
    qty.wait_for(timeout=8000)
    qty.fill("2")
    qty.dispatch_event("input")
    values = page.locator("#doc-tax-rows .total-value")
    values.first.wait_for(timeout=8000)
    assert [v.strip() for v in values.all_inner_texts()] == ["$10.00"]
