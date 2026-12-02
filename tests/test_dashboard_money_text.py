# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The dashboard shows the money the API answers, to the cent, however large.

Fifteen invoices of 9,999,999,999,999.99 are posted and finalized through the real routes;
their receivables total (149,999,999,999,999.85) has 17 significant digits, more than a float
holds, so a card that reads the answer as a float shows another figure."""
from __future__ import annotations

import uuid

import pytest

from ui.routes.dashboard import _kpi_values

pytestmark = pytest.mark.asyncio


async def test_the_receivables_card_shows_the_answer_to_the_cent(client):
    email = f"dash-{uuid.uuid4().hex[:8]}@test.example"
    r = await client.post("/auth/register", json={"company_name": "Big Co", "email": email,
                                                  "name": "Owner", "password": "pwvalid1"})
    assert r.status_code == 200, r.text
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = await client.post("/crm/contacts", headers=headers, json={"name": "Big customer", "contact_type": "customer"})
    assert r.status_code == 200, r.text
    customer = r.json()["id"]
    for _ in range(15):
        r = await client.post("/docs", headers=headers, json={"doc_type": "invoice", "contact_id": customer,
                              "line_items": [{"name": "A", "quantity": 1, "unit_price": "9999999999999.99"}]})
        assert r.status_code == 200, r.text
        r = await client.post(f"/docs/{r.json()['id']}/finalize", headers=headers)
        assert r.status_code == 200, r.text

    kpis = (await client.get("/dashboard/kpis", headers=headers)).json()
    assert kpis["sales"]["ar_outstanding"] == "149999999999999.85"
    values = _kpi_values(kpis, {}, {}, {}, {}, {}, "USD")
    assert "149,999,999,999,999.85" in values["ar_outstanding"]
    assert values["ar_positive"] is True
