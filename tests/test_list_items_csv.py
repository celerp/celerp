# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""#437: a list's line-items CSV reads (and an import writes) through the lists API. A list is
not a document, so the documents API refuses it; the export and import of a list never touch it."""

from __future__ import annotations

import csv
import io
import os
from unittest.mock import AsyncMock, patch

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from test_helpers import make_test_token
from ui.api_client import APIError

_LIST = {"entity_id": "list:Q-1", "ref_id": "Q-1", "list_type": "quotation", "version": 3,
         "line_items": [{"sku": "RB-1", "description": "Ruby", "quantity": 2, "unit_price": 10.0}]}
# What GET /docs/{id} answers for a list: the documents API reads only documents.
_NOT_A_DOC = AsyncMock(side_effect=APIError(404, "Document not found"))


@pytest_asyncio.fixture
async def ui_client():
    from ui.app import app as ui_app
    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui", follow_redirects=False) as c:
        c.cookies.update({"celerp_token": make_test_token(role="owner")})
        yield c


@pytest.mark.asyncio
async def test_list_csv_export_reads_the_list_and_exports_its_lines(ui_client):
    with patch("ui.api_client.get_doc", new=_NOT_A_DOC), \
         patch("ui.api_client.get_list", new=AsyncMock(return_value=_LIST)):
        r = await ui_client.get("/lists/list:Q-1/items/csv")
    assert r.status_code == 200, r.text
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[1][:5] == ["RB-1", "Ruby", "2", "", "10.0"]
    assert "Q-1_items.csv" in r.headers["content-disposition"]


@pytest.mark.asyncio
async def test_list_csv_import_appends_through_the_list(ui_client):
    patch_list = AsyncMock(return_value={"event_id": "e1"})
    with patch("ui.api_client.get_doc", new=_NOT_A_DOC), \
         patch("ui.api_client.patch_doc", new=AsyncMock(side_effect=AssertionError("documents API"))), \
         patch("ui.api_client.get_list", new=AsyncMock(return_value=_LIST)), \
         patch("ui.api_client.patch_list", new=patch_list), \
         patch("ui.api_client.list_items", new=AsyncMock(return_value={"items": []})):
        r = await ui_client.post("/lists/list:Q-1/items/csv",
                                 files={"file": ("lines.csv", b"description,quantity,unit_price\nPearl,1,5\n")})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "imported": 1}
    entity_id, fields = patch_list.await_args.args[1:3]
    assert entity_id == "list:Q-1" and patch_list.await_args.kwargs["expected_version"] == 3
    assert [li["description"] for li in fields["line_items"]] == ["Ruby", "Pearl"]


@pytest.mark.asyncio
async def test_an_audit_list_imports_a_line_counted_zero(ui_client):
    """An audit list records a real zero count, so a 0 line imports as 0: the sign of a line's
    quantity is the lists API's rule (per list type), never the import's."""
    patch_list = AsyncMock(return_value={"event_id": "e1"})
    with patch("ui.api_client.get_doc", new=_NOT_A_DOC), \
         patch("ui.api_client.get_list", new=AsyncMock(return_value={**_LIST, "list_type": "audit"})), \
         patch("ui.api_client.patch_list", new=patch_list), \
         patch("ui.api_client.list_items", new=AsyncMock(return_value={"items": []})):
        r = await ui_client.post("/lists/list:Q-1/items/csv",
                                 files={"file": ("lines.csv", b"description,quantity,unit_price\nPearl,0,5\n")})
    assert r.status_code == 200, r.text
    assert [li["quantity"] for li in patch_list.await_args.args[2]["line_items"]] == [2, 0]


_DOORS = [("/lists/list:Q-1/items/csv", "get_list", "patch_list"), ("/docs/doc:Q-1/items/csv", "get_doc", "patch_doc")]


@pytest.mark.asyncio
@pytest.mark.parametrize("path, read, write", _DOORS)
@pytest.mark.parametrize("cell", ["abc", "nan", "inf"])
async def test_csv_import_refuses_a_quantity_that_is_not_a_number(ui_client, path, read, write, cell):
    """A list or a document refuses the whole file when a line's quantity is not a number,
    naming the line and the column, and writes nothing."""
    written = AsyncMock(side_effect=AssertionError("nothing is written"))
    with patch(f"ui.api_client.{read}", new=AsyncMock(return_value=_LIST)), \
         patch(f"ui.api_client.{write}", new=written), \
         patch("ui.api_client.list_items", new=AsyncMock(return_value={"items": []})):
        r = await ui_client.post(path, files={"file": (
            "lines.csv", f"description,Quantity,unit_price\nPearl,1,5\nOpal,{cell},5\n".encode())})
    # csv_import.cell_number's refusal: the row, the column's field and the cell as written.
    assert r.status_code == 422, r.text
    error = r.json()["error"]
    assert "2" in error and "quantity" in error and cell in error, error
    written.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("path, read, write", _DOORS)
@pytest.mark.parametrize("cell", ["-2", "0"])
async def test_csv_import_leaves_the_sign_of_a_quantity_to_the_api(ui_client, path, read, write, cell):
    """The import sends the quantity as written and shows the API's own refusal with its status:
    one rule decides whether a line may hold it (a document line of a stocked unit may not, a
    count on an audit list may be 0)."""
    from ui.i18n import refusal_text
    detail = {"message": f"Quantity must be greater than 0 for Opal (got {cell})", "message_key": "error.qty_positive",
              "params": {"label": "Opal"}}
    written = AsyncMock(side_effect=APIError(422, detail["message"], detail))
    with patch(f"ui.api_client.{read}", new=AsyncMock(return_value=_LIST)), \
         patch(f"ui.api_client.{write}", new=written), \
         patch("ui.api_client.list_items", new=AsyncMock(return_value={"items": []})):
        r = await ui_client.post(path, files={"file": ("lines.csv", f"description,Quantity\nOpal,{cell}\n".encode())})
    assert r.status_code == 422, r.text
    assert r.json()["error"] == refusal_text(detail)
    assert written.await_args.args[2]["line_items"][-1]["quantity"] == float(cell)
