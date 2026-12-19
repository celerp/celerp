# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient

from test_helpers import make_test_token


@pytest.mark.asyncio
async def test_payments_panel_and_filtered_rows():
    from ui.app import app

    def invoice(doc_id, reference, method):
        return {"entity_id": f"doc:{doc_id}", "doc_type": "invoice", "contact_name": "Acme",
                "payments": [{"payment_date": "2026-03-15", "reference": reference, "method": method,
                              "amount": 20, "status": "active"}]}

    company = {"name": "Test", "settings": {}, "current_role": "owner", "currency": "USD"}
    docs = {"items": [
        invoice("A", "MATCH-CASH", "cash"),
        invoice("B", "MATCH-CARD", "card"),
        invoice("C", None, "cash"),
    ]}
    with (
        patch("ui.api_client.get_company", new=AsyncMock(return_value=company)),
        patch("ui.api_client.list_docs", new=AsyncMock(return_value=docs)),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://ui") as client:
            client.cookies.set("celerp_token", make_test_token(role="owner"))
            response = await client.get("/payments", params={
                "tab": "received", "q": "match", "contact": "acme", "method": "cash",
                "preset": "custom", "from": "2026-03-01", "to": "2026-03-31",
            })

    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    table = soup.select_one("#payments-table")
    assert "MATCH-CASH" in table.text and "MATCH-CARD" not in table.text
    panel = soup.select_one('form.list-filters[action="/payments"]')
    assert panel is not None
    assert panel.select_one('[name="tab"]')["value"] == "received"
    assert panel.select_one('[name="method"] option[selected]')["value"] == "cash"
    assert panel.select_one('[name="from"]')["value"] == "2026-03-01"
    assert panel.select_one('[name="to"]')["value"] == "2026-03-31"
    assert panel.select_one(".filter-reset")["href"] == "/payments?tab=received"
    assert not panel.select("[style*=width]")


def test_document_price_list_toolbar_uses_css():
    root = Path(__file__).resolve().parents[1]
    documents = (root / "ui/routes/documents.py").read_text()
    assert 'cls="price-list-bar",\n            style=' not in documents
    assert ".price-list-bar {" in (root / "ui/static/app.css").read_text()
