# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A void document's page shows its values without offering to edit them, and the Payments page
colours its net total by sign."""
from __future__ import annotations

import re
from unittest.mock import AsyncMock, patch

import pytest
from fasthtml.common import to_xml
from httpx import ASGITransport, AsyncClient

from test_helpers import make_test_token
from ui.routes.documents import _doc_detail

_LINE = {"line_id": "l1", "name": "Row", "description": "Row", "quantity": 1, "unit_price": 1, "line_total": 1}
_EDITS = re.compile(r'hx-(?:get="[^"]*/field/[^"]*/edit"|patch="[^"]*/field/[^"]*")')
_LOCATIONS = [{"id": "loc1", "name": "Main", "address": "1 Road"}]


def _page(doc_type: str, status: str) -> str:
    kind = "list" if doc_type == "list" else "doc"
    doc = {"entity_id": f"{kind}:v1", "id": f"{kind}:v1", "doc_type": doc_type, "status": status, "currency": "USD",
           "line_items": [_LINE], "contact_id": "contact:c1", "contact_name": "Buyer", "reference": "PO-77",
           **({"list_type": "shipping_doc"} if kind == "list" else {})}
    return to_xml(_doc_detail(doc, locations=_LOCATIONS, company_locations=_LOCATIONS))


@pytest.mark.parametrize("doc_type", ["invoice", "bill", "purchase_order", "credit_note", "memo", "list"])
def test_a_void_document_offers_no_edit(doc_type):
    html = _page(doc_type, "void")
    assert _EDITS.findall(html) == []
    assert "PO-77" in html


def test_an_issued_document_still_offers_its_edits():
    assert _EDITS.findall(_page("invoice", "final"))


@pytest.mark.asyncio
@pytest.mark.parametrize("received,sent,alert", [(100, 40, False), (40, 40, False), (40, 100, True)])
async def test_the_net_total_is_red_only_when_negative(received, sent, alert):
    from ui.app import app as ui_app
    docs = [{"entity_id": f"doc:{t}", "doc_type": t, "currency": "USD",
             "payments": [{"amount": amount, "payment_date": "2026-01-02", "status": "active"}]}
            for t, amount in (("invoice", received), ("bill", sent))]
    with patch("ui.api_client.list_docs", new=AsyncMock(return_value={"items": docs})), \
         patch("ui.api_client.get_company", new=AsyncMock(return_value={"currency": "USD", "settings": {}})):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
            c.cookies.update({"celerp_token": make_test_token(role="owner")})
            r = await c.get("/payments?preset=all")
    assert r.status_code == 200
    assert "val-chip" in r.text
    assert ("val-chip--alert" in r.text) is alert
