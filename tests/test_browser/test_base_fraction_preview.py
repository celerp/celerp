# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The editor's running totals charge a tax code's rate on its share of the amount
(base_fraction), the same figure the server stores."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.browser

_NAME = "Half base 10"


@pytest.fixture()
def half_code(api):
    """A company tax charging 10% on half the amount, removed again after the test."""
    from celerp.localization.taxcodes import list_fingerprint

    before = api.get("/companies/me/taxes").json()
    rows = [*before, {"name": _NAME, "tax_type": "both", "category": "standard",
                      "versions": [{"rate": 10.0, "base_fraction": 0.5}]}]
    r = api.patch("/companies/me/taxes", json={"taxes": rows, "fingerprint": list_fingerprint(before)})
    assert r.status_code == 200, r.text
    yield next(c for c in api.get("/companies/me/taxes").json() if c["name"] == _NAME)
    now = api.get("/companies/me/taxes").json()
    r = api.patch("/companies/me/taxes", json={"taxes": [c for c in now if c["name"] != _NAME],
                                               "fingerprint": list_fingerprint(now)})
    assert r.status_code == 200, r.text


@pytest.fixture()
def half_draft(api, half_code):
    r = api.post("/docs", json={"doc_type": "invoice", "line_items": [
        {"description": "Half taxed", "quantity": 1, "unit_price": 100.0, "taxes": [{"code_id": half_code["id"]}]}]})
    assert r.status_code == 200, r.text
    yield r.json()["id"]
    r = api.delete(f"/docs/{r.json()['id']}")
    assert r.status_code == 200, r.text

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


def test_a_line_with_only_a_rate_keeps_its_tax_beside_a_code_on_part_of_the_amount(page, ui_server, api, half_code):
    """A $100 line saved with only a 10% rate, $5 shipping and a 10% header discount, while the
    company has a 10% tax on half the amount: the line keeps 10% on all of it, live and stored
    ($9.00 tax, $104.00 total), never becoming the half-amount tax."""
    from .test_doc_discount import _apply_disc, _poll, _total_has

    r = api.post("/docs", json={"doc_type": "invoice", "status": "draft", "shipping": 5.0, "line_items": [
        {"name": "A", "sku": "A1", "quantity": 1, "unit_price": 100.0, "line_total": 100.0, "tax_rate": 10}]})
    assert r.status_code in {200, 201}, r.text
    doc_id = r.json()["id"]
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    page.wait_for_selector("#doc-total", timeout=8000)
    _apply_disc(page, 10, "percentage")
    _total_has(page, "104.00")
    assert _poll(api, doc_id, lambda d: abs(float(d.get("tax") or 0) - 9) < 0.01
                 and abs(float(d.get("total") or 0) - 104) < 0.01), "stored tax/total wrong"
