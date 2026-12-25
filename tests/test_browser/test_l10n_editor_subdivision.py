# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""End to end: a line added in the document editor for a buyer in another region than the seller
starts with the tax the country's subdivision rule names, on the page and after the save."""
from __future__ import annotations

import uuid

import httpx
import pytest

from .conftest import _API_LIMITS
from .test_from_items_tax_e2e import _editor, _saved

pytestmark = pytest.mark.browser


def _ok(r: httpx.Response) -> dict:
    assert r.status_code in (200, 201), r.text
    return r.json()


def test_editor_default_taxes_follow_subdivision(page, api_server, ui_server, api):
    token = _ok(api.post("/companies", json={"name": f"Regions {uuid.uuid4().hex[:6]}"}))["access_token"]
    with httpx.Client(base_url=api_server, headers={"Authorization": f"Bearer {token}"}, timeout=10,
                      limits=_API_LIMITS) as company:
        _ok(company.patch("/companies/me", json={"settings": {"country": "zzPH"}}))
        preview = _ok(company.post("/settings/taxes/localization/preview"))
        _ok(company.post("/settings/taxes/localization/confirm",
                         json={"binding": preview["fingerprint"], "idempotency_key": uuid.uuid4().hex}))
        _ok(company.post("/companies/me/locations", json={
            "name": "Main", "type": "warehouse", "is_default": True,
            "address": {"country": "PH", "subdivision": "PH-00"}}))
        cid = _ok(company.post("/crm/contacts", json={"name": "Buyer PH-07", "contact_type": "customer"}))["id"]
        _ok(company.post(f"/crm/contacts/{cid}/addresses", json={
            "address_type": "billing", "line1": "1 Main St", "is_default": True,
            "country": "PH", "subdivision": "PH-07"}))
        [inter] = [c for c in _ok(company.get("/companies/me/taxes")) if c.get("component") == "inter"]
        doc_id = _ok(company.post("/docs", json={"doc_type": "invoice", "status": "draft", "contact_id": cid,
                                                 "line_items": []}))["id"]

        ctx, tab = _editor(page, ui_server, token, doc_id)
        try:
            tab.evaluate("celerpAddLine()")
            row = tab.locator("table.doc-lines tbody tr").last
            shown = row.locator('[data-name="tax_select"]').evaluate("s => s.selectedOptions[0].text")
            price = row.locator('[data-name="unit_price"]')
            price.fill("100")
            price.dispatch_event("input")
            price.dispatch_event("blur")
            doc = _saved(company, doc_id, 1)
        finally:
            ctx.close()
    assert shown.rpartition(" (")[0] == inter["name"]
    assert [tax["code_id"] for tax in doc["line_items"][0]["taxes"] or []] == [inter["id"]]
