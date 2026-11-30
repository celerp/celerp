# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Exporting a list's lines to CSV reads the list through the lists API (issue #437); a
document's export still reads the document. Each route serves only its own kind of record."""
from __future__ import annotations

import csv
import io

import pytest

from test_helpers import register_admin, ui_get

_LINES = [{"sku": "Q-1", "name": "Ring", "quantity": 2, "unit_price": 10, "tax_rate": 0},
          {"sku": "Q-2", "name": "Chain", "quantity": 1, "unit_price": 5, "tax_rate": 0}]


async def _records(client):
    auth = {"Authorization": f"Bearer {await register_admin(client)}"}
    lst = await client.post("/lists", headers=auth, json={"list_type": "quotation", "line_items": _LINES})
    assert lst.status_code in (200, 201), lst.text
    doc = await client.post("/docs", headers=auth, json={"doc_type": "invoice", "line_items": _LINES})
    assert doc.status_code in (200, 201), doc.text
    return auth, lst.json()["id"], doc.json()["id"]


def _rows(response):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    return [(r[0], r[1], str(int(float(r[2])))) for r in list(csv.reader(io.StringIO(response.text)))[1:]]


@pytest.mark.asyncio
async def test_list_and_document_lines_export_as_the_same_csv(client):
    auth, list_id, doc_id = await _records(client)
    expected = [("Q-1", "Ring", "2"), ("Q-2", "Chain", "1")]
    assert _rows(await ui_get(auth, f"/lists/{list_id}/items/csv")) == expected
    assert _rows(await ui_get(auth, f"/docs/{doc_id}/items/csv")) == expected


@pytest.mark.asyncio
async def test_each_export_route_refuses_the_other_kind_of_record(client):
    auth, list_id, doc_id = await _records(client)
    for path in (f"/lists/{doc_id}/items/csv", f"/docs/{list_id}/items/csv"):
        response = await ui_get(auth, path)
        assert not response.headers.get("content-type", "").startswith("text/csv"), path
